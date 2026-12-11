#!/usr/bin/env python3
"""
LineageLens Universal LLM Proxy

Transparently forwards requests to any LLM API (Anthropic, OpenAI, or any
compatible endpoint) and captures AI-generated code into the LineageLens backend.

Works with: Claude Code (Anthropic /v1/messages), Codex CLI (OpenAI Responses
API), Gemini CLI, and every tool that speaks OpenAI /v1/chat/completions —
Aider, Cline, Continue, Copilot CLI, Goose, Windsurf, and OpenAI-compatible
backends (together / groq / fireworks / mistral / Azure OpenAI). Both tool-call
edits and text-based edits (Aider SEARCH/REPLACE, unified diffs, fenced code)
are structurally captured. Any CLI/IDE with a configurable base URL is supported.

Setup:
    export ANTHROPIC_BASE_URL=http://localhost:8788   # Claude Code / Anthropic SDK
    export OPENAI_BASE_URL=http://localhost:8788       # OpenAI SDK / compatible tools
"""
import asyncio
from functools import lru_cache
import json
import logging
import os
import posixpath
import re
import urllib.parse
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse

from classifier import classify_request
from pricing import estimate_savings
from routing_cache import (
    cancel_refresh_loop,
    close_routing_client,
    get_policy,
    init_routing_cache,
)

# ── Sub-module imports (also re-exported as proxy.* attributes for tests) ──────

# These four URL vars are defined here (not in config.py) so that
# importlib.reload(proxy) re-reads them from the environment — used by tests.
UPSTREAM_URL            = os.environ.get("UPSTREAM_URL", "https://api.anthropic.com").rstrip("/")
_ANTHROPIC_UPSTREAM_URL = os.environ.get("ANTHROPIC_UPSTREAM_URL", "").rstrip("/")
_OPENAI_UPSTREAM_URL    = os.environ.get("OPENAI_UPSTREAM_URL",    "").rstrip("/")
_GEMINI_UPSTREAM_URL    = os.environ.get("GEMINI_UPSTREAM_URL",    "").rstrip("/")

from config import (  # noqa: E402
    BACKEND_URL,
    INGEST_TOKEN,
    WORKSPACE_ID,
    PROXY_PORT,
    PROXY_HOST,
    MAX_BODY_BYTES,
    REDACT_PATTERNS,
    PROXY_CONNECT_PORT,
    PROXY_CA_CERT_PATH,
    PROXY_CA_KEY_PATH,
    PROXY_CONNECT_TOKEN,
    _BLOCKED_CONNECT_HOSTS,
    _KNOWN_LLM_DOMAINS,
    MAX_RESPONSE_BODY_BYTES,
    _backend_url_points_to_proxy,
    _DEFAULT_REDACT_PATTERN_STRINGS,
)

from ingest import (  # noqa: E402
    _ingest,
    _ingest_edit,
    _ingest_agent_actions,
    _redact,
    _redact_value,
    close_ingest_client,
)

from adapters.common import (  # noqa: E402
    _pending_edits,
    _pending_edits_lock,
    _PENDING_EDITS_TTL_SECONDS,
    _PENDING_EDITS_MAX,
    _SSE_DATA_PREFIX,
    _SSE_DONE_MARKER,
    _background_tasks,
    _cleanup_pending_edits_loop,
    _annotate_edits,
    _delta_from_sse_payload,
    _text_from_body,
    _text_from_sse,
)

from adapters.anthropic import (  # noqa: E402
    CAPABILITY as _ANTHROPIC_CAPABILITY,
    _FILE_MUTATING_TOOLS,
    _session_key,
    _parse_anthropic_tool_use_to_edits,
    _extract_anthropic_tool_uses_from_body,
    _extract_anthropic_tool_uses_from_sse,
    _extract_anthropic_tool_results,
    _extract_anthropic_prompt_context,
    _classify_tool_result,
    _store_pending_edits,
    _resolve_pending_edits,
    _extract_anthropic_agent_actions,
    _classify_agent_action_type,
    _compute_prompt_context_id,
)

from adapters.codex import (  # noqa: E402
    CAPABILITY as _CODEX_CAPABILITY,
    _is_codex_responses_path,
    _codex_session_key,
    _parse_apply_patch_dsl,
    _parse_codex_function_call_to_edits,
    _extract_codex_function_calls_from_body,
    _extract_codex_function_calls_from_sse,
    _extract_codex_function_call_outputs,
    _classify_codex_function_call_output,
    _extract_codex_prompt_context,
    _store_codex_pending_edits,
    _resolve_codex_pending_edits,
)

from adapters.openai_chat import (  # noqa: E402
    CAPABILITY as _OPENAI_CHAT_CAPABILITY,
    _is_openai_chat_path,
    _openai_chat_session_key,
    _extract_openai_chat_prompt_context,
    _parse_openai_tool_call_to_edits,
    _parse_text_content_to_edits,
    _parse_aider_search_replace,
    _parse_unified_diff,
    _parse_fenced_code_blocks,
    _extract_openai_choices_from_body,
    _extract_openai_choices_from_sse,
    _extract_openai_tool_results,
    _classify_openai_tool_result,
    _store_openai_pending_edits,
    _ingest_openai_text_edits,
    _capture_openai_chat_from_body,
    _capture_openai_chat_from_sse,
    _resolve_openai_pending_edits,
)

from adapters.gemini import (  # noqa: E402
    CAPABILITY as _GEMINI_CAPABILITY,
    _GEMINI_FILE_MUTATING_TOOLS,
    _gemini_session_key,
    _parse_gemini_function_call_to_edits,
    _extract_gemini_function_calls_from_body,
    _extract_gemini_function_calls_from_sse,
    _extract_gemini_function_responses,
    _extract_gemini_prompt_context,
    _classify_gemini_function_response,
    _store_gemini_pending_edits,
    _resolve_gemini_pending_edits,
)

from connect_tunnel import _open_relay_problem, _run_connect_server  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("lineagelens-proxy")

_DROP_REQ = frozenset({
    "host", "content-length", "transfer-encoding", "connection",
    "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "upgrade",
})
_DROP_RESP = frozenset({"content-encoding", "transfer-encoding", "connection", "content-length"})
_SENSITIVE_HEADERS = frozenset({"authorization", "x-api-key", "x-goog-api-key", "cookie"})
_OPENAI_COMPAT_HOSTS = (
    "api.together.xyz", "api.groq.com", "api.fireworks.ai", "api.mistral.ai",
)
_FILE_PATH_PROMPT_RE = re.compile(r"(?:File|file|path):\s*([^\n\r]+)")


# ── Provider detection ────────────────────────────────────────────────────────

def _detect_provider_and_format_lower(url: str, header_keys: set[str] | dict[str, str]) -> str:
    url_lower = url.lower()

    if "anthropic.com" in url_lower or "anthropic-version" in header_keys:
        return "anthropic"
    if "googleapis.com" in url_lower:
        return "gemini"
    if "openai.com" in url_lower or "openai.azure.com" in url_lower:
        return "openai"
    for host in _OPENAI_COMPAT_HOSTS:
        if host in url_lower:
            return "openai"
    path = urllib.parse.urlparse(url).path
    if "/v1/messages" in path:
        return "anthropic"
    if "/v1/chat/completions" in path:
        return "openai"
    return "unknown"


def detect_provider_and_format(url: str, headers: dict) -> str:
    """Detect which LLM provider this request targets."""
    return _detect_provider_and_format_lower(url, {k.lower() for k in headers})


def _detect_provider_from_inbound_lower(path: str, lower_headers: dict[str, str]) -> str:
    path_lower = path.lower()

    if (
        "anthropic-version" in lower_headers
        or lower_headers.get("x-api-key-provider", "").lower() == "anthropic"
    ):
        return "anthropic"

    if (
        "/v1beta/" in path_lower
        or ":generatecontent" in path_lower
        or ":streamgeneratecontent" in path_lower
        or "gemini" in path_lower
    ):
        return "gemini"

    if (
        "/v1/chat/completions" in path_lower
        or "/v1/responses" in path_lower
        or "/v1/embeddings" in path_lower
        or "/v1/completions" in path_lower
        or ("/deployments/" in path_lower and "/chat/completions" in path_lower)
    ):
        return "openai"

    if "/v1/messages" in path_lower:
        return "anthropic"

    auth = lower_headers.get("authorization", "")
    if (
        auth.lower().startswith("bearer ya29.")
        or "x-goog-api-key" in lower_headers
        or any(k == "x-goog" or k.startswith("x-goog-") for k in lower_headers)
    ):
        return "gemini"

    return "unknown"


def detect_provider_from_inbound(path: str, headers: dict) -> str:
    """Detect the target LLM provider from the RAW inbound request path and headers."""
    return _detect_provider_from_inbound_lower(path, {k.lower(): v for k, v in headers.items()})


def _get_provider_upstream_base(provider: str) -> str:
    """Return the upstream base URL for a detected provider."""
    if provider == "anthropic" and _ANTHROPIC_UPSTREAM_URL:
        return _ANTHROPIC_UPSTREAM_URL
    if provider == "openai" and _OPENAI_UPSTREAM_URL:
        return _OPENAI_UPSTREAM_URL
    if provider == "gemini" and _GEMINI_UPSTREAM_URL:
        return _GEMINI_UPSTREAM_URL
    return UPSTREAM_URL


@lru_cache(maxsize=16)
def _parse_base_url(base: str) -> tuple[str, str, str]:
    parsed = urllib.parse.urlparse(base)
    return parsed.scheme, parsed.netloc, parsed.path.rstrip("/")


def _build_upstream_url_for_provider(provider: str, safe_path: str, raw_query: str) -> str:
    """Build the upstream URL using the provider-specific base URL."""
    base = _get_provider_upstream_base(provider)
    scheme, netloc, base_path = _parse_base_url(base)
    upstream_path = f"{base_path}/{safe_path}" if safe_path else (base_path or "")
    if raw_query:
        return f"{scheme}://{netloc}{upstream_path}?{raw_query}"
    return f"{scheme}://{netloc}{upstream_path}"


def _extract_file_path_lower(lower_headers: dict[str, str], request_body: "dict | None") -> str:
    if "x-file-path" in lower_headers:
        return lower_headers["x-file-path"].strip()
    if "x-lineage-file" in lower_headers:
        return lower_headers["x-lineage-file"].strip()

    if request_body:
        system = request_body.get("system", "") or ""
        if isinstance(system, str):
            m = _FILE_PATH_PROMPT_RE.search(system)
            if m:
                return m.group(1).strip()

    return "proxy-capture"


def extract_file_path(request_headers: dict, request_body: "dict | None") -> str:
    """Resolve a meaningful file path from request metadata."""
    return _extract_file_path_lower({k.lower(): v for k, v in request_headers.items()}, request_body)


_PATH_SAFE_CHARS = "/:@!$&'()*+,;=-._~"


def _sanitize_path(path: str) -> str:
    """Normalise a proxy path for use in the upstream URL.

    ``normpath`` removes ``..`` segments so a request cannot climb above the
    provider's base path. Re-encoding matters because Starlette hands us the
    *decoded* path: without it, ``%3F`` / ``%23`` would become a real ``?`` /
    ``#`` and rewrite the upstream query or fragment. ``:`` stays literal for
    Gemini's ``models/x:streamGenerateContent``.
    """
    normalized = posixpath.normpath("/" + path).lstrip("/")
    return urllib.parse.quote(normalized, safe=_PATH_SAFE_CHARS)


def _fwd_headers(h) -> dict:
    forwarded = {k: v for k, v in h.items() if k.lower() not in _DROP_REQ}
    if logger.isEnabledFor(logging.DEBUG) and any(k.lower() == "authorization" for k in forwarded):
        logger.debug("Forwarding Authorization header to upstream — ensure client API keys are intended for the configured upstream URL")
    return forwarded


def _resp_headers(h) -> dict:
    return {k: v for k, v in h.items() if k.lower() not in _DROP_RESP}


def _is_streaming(url: str, body: bytes, *, parsed_body: "dict | None" = None) -> bool:
    path = url.partition("?")[0].lower()
    if ":streamgeneratecontent" in path or "/responses/stream" in path or path.endswith("/stream"):
        return True

    if parsed_body is not None:
        return bool(parsed_body.get("stream", False))

    try:
        parsed = json.loads(body)
    except Exception:
        return False

    return bool(isinstance(parsed, dict) and parsed.get("stream", False))


# ── FastAPI lifespan / app ─────────────────────────────────────────────────────

@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Startup/shutdown context for FastAPI (replaces deprecated on_event)."""
    task = asyncio.create_task(_cleanup_pending_edits_loop())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    try:
        await init_routing_cache()
    except Exception as _rc_err:
        logger.warning("routing cache init failed (routing disabled until next refresh): %s", _rc_err)
    app.state.proxy_http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(10.0, read=300.0),
        limits=httpx.Limits(max_keepalive_connections=20, max_connections=100),
    )
    try:
        yield
    finally:
        cancel_refresh_loop()
        for t in list(_background_tasks):
            t.cancel()
        await app.state.proxy_http_client.aclose()
        await close_ingest_client()
        await close_routing_client()


app = FastAPI(
    title="LineageLens Universal Proxy",
    docs_url=None,
    redoc_url=None,
    lifespan=_lifespan,
)


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/proxy-health")
async def proxy_health() -> dict:
    return {"status": "ok"}


def _should_skip_capture(upstream_headers) -> bool:
    resp_content_length = upstream_headers.get("content-length")
    if resp_content_length:
        try:
            if int(resp_content_length) > MAX_RESPONSE_BODY_BYTES:
                logger.warning(
                    "Response body too large to capture (%d bytes); proxying without storage",
                    int(resp_content_length),
                )
                return True
        except ValueError:
            pass
    return False


async def _capture_response(
    *,
    is_streaming: bool,
    payload: "list[bytes] | bytes",
    adapter_kind: str,
    session_key: str,
    prompt_context: dict | None,
    routing_info: dict | None,
    provider: str,
    safe_path: str,
    file_path: str,
    method: str,
    status_code: int,
) -> None:
    """Extract structured edits or text fallback from an upstream response and schedule ingest."""
    structured_captured = False
    if adapter_kind == "anthropic" and session_key:
        tool_uses = (
            _extract_anthropic_tool_uses_from_sse(payload)
            if is_streaming
            else _extract_anthropic_tool_uses_from_body(payload)
        )
        if tool_uses:
            await _store_pending_edits(session_key, tool_uses, prompt_context, routing_info)
            structured_captured = True
    elif adapter_kind == "codex" and session_key:
        function_calls = (
            _extract_codex_function_calls_from_sse(payload)
            if is_streaming
            else _extract_codex_function_calls_from_body(payload)
        )
        if function_calls:
            await _store_codex_pending_edits(session_key, function_calls, prompt_context, routing_info)
            structured_captured = True
    elif adapter_kind == "gemini" and session_key:
        function_calls = (
            _extract_gemini_function_calls_from_sse(payload)
            if is_streaming
            else _extract_gemini_function_calls_from_body(payload)
        )
        if function_calls:
            await _store_gemini_pending_edits(session_key, function_calls, prompt_context, routing_info)
            structured_captured = True
    elif adapter_kind == "openai_chat" and session_key:
        if is_streaming:
            structured_captured = await _capture_openai_chat_from_sse(
                session_key, payload, prompt_context, routing_info, provider,
            )
        else:
            structured_captured = await _capture_openai_chat_from_body(
                session_key, payload, prompt_context, routing_info, provider,
            )

    if not structured_captured:
        text = _text_from_sse(payload, provider) if is_streaming else _text_from_body(payload, provider=provider)
        if text:
            model_name = (prompt_context or {}).get("model", "")
            _task = asyncio.create_task(
                _ingest(
                    text, f"/{safe_path}", provider=provider, file_path=file_path,
                    upstream_method=method, upstream_status=status_code,
                    routing_info=routing_info, model_name=model_name,
                )
            )
            _background_tasks.add(_task)
            _task.add_done_callback(_background_tasks.discard)


async def _handle_streaming(
    method: str,
    url: str,
    headers: dict,
    body: bytes,
    safe_path: str,
    *,
    provider: str = "unknown",
    file_path: str = "proxy-capture",
    adapter_kind: str = "none",
    session_key: str = "",
    prompt_context: dict | None = None,
    routing_info: dict | None = None,
    http_client: "httpx.AsyncClient | None" = None,
) -> Response:
    _own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=300.0))
    try:
        upstream = await client.send(
            client.build_request(method, url, headers=headers, content=body),
            stream=True,
        )
    except Exception as exc:
        if _own_client:
            await client.aclose()
        logger.exception("upstream error: %s", exc)
        return Response(content="Bad gateway", status_code=502)

    skip_capture = _should_skip_capture(upstream.headers)
    collected: list[bytes] = []
    _collected_bytes = 0
    _capture_overflow = False
    capturing = not skip_capture

    async def stream_gen():
        nonlocal _collected_bytes, _capture_overflow, capturing
        try:
            async for chunk in upstream.aiter_bytes():
                if capturing:
                    _collected_bytes += len(chunk)
                    if _collected_bytes > MAX_BODY_BYTES:
                        _capture_overflow = True
                        capturing = False
                    else:
                        collected.append(chunk)
                yield chunk
        finally:
            await upstream.aclose()
            if _own_client:
                await client.aclose()
            if skip_capture:
                pass
            elif upstream.status_code >= 400:
                logger.debug("skipping capture: upstream status %d", upstream.status_code)
            elif not _capture_overflow:
                await _capture_response(
                    is_streaming=True,
                    payload=collected,
                    adapter_kind=adapter_kind,
                    session_key=session_key,
                    prompt_context=prompt_context,
                    routing_info=routing_info,
                    provider=provider,
                    safe_path=safe_path,
                    file_path=file_path,
                    method=method,
                    status_code=upstream.status_code,
                )
            else:
                logger.warning("streaming response too large, skipping capture")

    return StreamingResponse(
        stream_gen(),
        status_code=upstream.status_code,
        headers=_resp_headers(upstream.headers),
        media_type=upstream.headers.get("content-type", "text/event-stream"),
    )


async def _handle_non_streaming(
    method: str,
    url: str,
    headers: dict,
    body: bytes,
    safe_path: str,
    *,
    provider: str = "unknown",
    file_path: str = "proxy-capture",
    adapter_kind: str = "none",
    session_key: str = "",
    prompt_context: dict | None = None,
    routing_info: dict | None = None,
    http_client: "httpx.AsyncClient | None" = None,
) -> Response:
    _own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=120.0))
    try:
        upstream = await client.request(method, url, headers=headers, content=body)
    except Exception as exc:
        if _own_client:
            await client.aclose()
        logger.exception("upstream error: %s", exc)
        return Response(content="Bad gateway", status_code=502)
    if _own_client:
        await client.aclose()

    skip_capture = _should_skip_capture(upstream.headers)

    if not skip_capture and upstream.status_code < 400:
        if len(upstream.content) <= MAX_BODY_BYTES:
            if routing_info and routing_info.get("savings_estimate_usd") == 0.0:
                try:
                    resp_json = upstream.json()
                    usage = resp_json.get("usage") or {}
                    input_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                    output_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                    if input_tokens or output_tokens:
                        routing_info["savings_estimate_usd"] = estimate_savings(
                            routing_info["originalModel"],
                            routing_info["routedModel"],
                            input_tokens,
                            output_tokens,
                        )
                except Exception:
                    pass

            await _capture_response(
                is_streaming=False,
                payload=upstream.content,
                adapter_kind=adapter_kind,
                session_key=session_key,
                prompt_context=prompt_context,
                routing_info=routing_info,
                provider=provider,
                safe_path=safe_path,
                file_path=file_path,
                method=method,
                status_code=upstream.status_code,
            )
        else:
            logger.warning(
                "upstream response too large (%d bytes), skipping capture",
                len(upstream.content),
            )

    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=_resp_headers(upstream.headers),
        media_type=upstream.headers.get("content-type"),
    )


async def _read_request_body(request: Request) -> "Response | bytes":
    """Read and size-limit the request body."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            cl = int(content_length)
        except ValueError:
            return Response(content="Invalid Content-Length header", status_code=400)
        if cl > MAX_BODY_BYTES:
            return Response(content="Request body too large", status_code=413)
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return Response(content="Request body too large", status_code=413)
        return body

    body_parts: list[bytes] = []
    seen_bytes = 0
    async for chunk in request.stream():
        seen_bytes += len(chunk)
        if seen_bytes > MAX_BODY_BYTES:
            return Response(content="Request body too large", status_code=413)
        body_parts.append(chunk)
    return b"".join(body_parts)


@app.api_route(
    "/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def proxy_request(request: Request, path: str) -> Response:
    safe_path = _sanitize_path(path)

    body_or_error = await _read_request_body(request)
    if isinstance(body_or_error, Response):
        return body_or_error
    body: bytes = body_or_error

    headers: dict[str, str] = {}
    lower_headers: dict[str, str] = {}
    for k, v in request.headers.items():
        kl = k.lower()
        lower_headers[kl] = v
        if kl not in _DROP_REQ:
            headers[k] = v

    if logger.isEnabledFor(logging.DEBUG) and "authorization" in lower_headers:
        logger.debug("Forwarding Authorization header to upstream — ensure client API keys are intended for the configured upstream URL")

    provider = _detect_provider_from_inbound_lower("/" + safe_path, lower_headers)

    if provider == "unknown":
        # Never forward client credentials when the provider is unrecognized — fail closed.
        headers = {k: v for k, v in headers.items() if k.lower() not in _SENSITIVE_HEADERS}
        return Response(
            content=(
                f"LineageLens proxy: unknown provider for path /{safe_path}. "
                "Point OpenAI-compatible clients at http://<proxy>:8788/v1 "
                "(not the bare host), Anthropic clients at http://<proxy>:8788, "
                "and Gemini clients at http://<proxy>:8788 with their /v1beta paths."
            ),
            status_code=400,
        )

    url = _build_upstream_url_for_provider(provider, safe_path, request.url.query)

    logger.debug("provider routing: inbound=/%s -> provider=%s upstream=%s", safe_path, provider, url)

    try:
        req_body_dict: dict | None = json.loads(body) if body else None
        if not isinstance(req_body_dict, dict):
            req_body_dict = None
    except Exception:
        req_body_dict = None

    adapter_kind = "none"
    session_key = ""
    prompt_context: dict = {}

    if req_body_dict is not None:
        if provider == "anthropic":
            adapter_kind = "anthropic"
            try:
                session_key = _session_key(req_body_dict, lower_headers)
                prompt_context = _extract_anthropic_prompt_context(req_body_dict)
                tool_results = _extract_anthropic_tool_results(req_body_dict)
                if tool_results:
                    await _resolve_pending_edits(session_key, tool_results, provider)
            except Exception:
                logger.debug("anthropic adapter: request body parse failed", exc_info=True)
        elif provider == "openai" and _is_codex_responses_path(url):
            adapter_kind = "codex"
            try:
                session_key = _codex_session_key(req_body_dict, lower_headers)
                prompt_context = _extract_codex_prompt_context(req_body_dict)
                fc_outputs = _extract_codex_function_call_outputs(req_body_dict)
                if fc_outputs:
                    await _resolve_codex_pending_edits(session_key, fc_outputs, provider)
            except Exception:
                logger.debug("codex adapter: request body parse failed", exc_info=True)
        elif provider == "openai" and _is_openai_chat_path(url):
            adapter_kind = "openai_chat"
            try:
                session_key = _openai_chat_session_key(req_body_dict, lower_headers)
                prompt_context = _extract_openai_chat_prompt_context(req_body_dict)
                oai_tool_results = _extract_openai_tool_results(req_body_dict)
                if oai_tool_results:
                    await _resolve_openai_pending_edits(session_key, oai_tool_results, provider)
            except Exception:
                logger.debug("openai chat adapter: request body parse failed", exc_info=True)
        elif provider == "gemini":
            adapter_kind = "gemini"
            try:
                session_key = _gemini_session_key(req_body_dict, lower_headers)
                prompt_context = _extract_gemini_prompt_context(req_body_dict, url)
                fn_responses = _extract_gemini_function_responses(req_body_dict)
                if fn_responses:
                    await _resolve_gemini_pending_edits(session_key, fn_responses, provider)
            except Exception:
                logger.debug("gemini adapter: request body parse failed", exc_info=True)

    file_path = _extract_file_path_lower(lower_headers, req_body_dict)

    routing_info: dict | None = None
    try:
        if req_body_dict and provider in ("anthropic", "openai", "gemini"):
            tier = classify_request(req_body_dict)
            policy = await get_policy(WORKSPACE_ID, provider)
            if policy:
                target_model = policy.get("mappings", {}).get(tier)
                current_model = req_body_dict.get("model", "")
                if target_model and target_model != current_model and current_model:
                    req_body_dict["model"] = target_model
                    body = json.dumps(req_body_dict).encode()
                    prompt_context["model"] = target_model
                    routing_info = {
                        "originalModel": current_model,
                        "routedModel": target_model,
                        "tier": tier,
                        "policyId": str(policy.get("id", "")),
                        "savings_estimate_usd": 0.0,
                    }
                    logger.info(
                        "routing: %s -> %s (tier=%s workspace=%s)",
                        current_model, target_model, tier, WORKSPACE_ID,
                    )
    except Exception as _routing_err:
        logger.warning("routing error (request forwarded unchanged): %s", _routing_err)

    _shared_client: httpx.AsyncClient | None = getattr(request.app.state, "proxy_http_client", None)

    if _is_streaming(url, body, parsed_body=req_body_dict):
        return await _handle_streaming(
            request.method, url, headers, body, safe_path,
            provider=provider, file_path=file_path,
            adapter_kind=adapter_kind,
            session_key=session_key,
            prompt_context=prompt_context,
            routing_info=routing_info,
            http_client=_shared_client,
        )
    return await _handle_non_streaming(
        request.method, url, headers, body, safe_path,
        provider=provider, file_path=file_path,
        adapter_kind=adapter_kind,
        session_key=session_key,
        prompt_context=prompt_context,
        routing_info=routing_info,
        http_client=_shared_client,
    )


# ── Entry point ───────────────────────────────────────────────────────────────

def _warn_if_unusual_upstream(url: str, var_name: str) -> None:
    """Log a warning when an upstream URL points to an unrecognized host."""
    if not url:
        return
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if not host:
            return
        if not any(host == d or host.endswith("." + d) for d in _KNOWN_LLM_DOMAINS):
            logger.warning(
                "%s points to an unrecognized host (%s). "
                "Client API keys (Authorization/x-api-key) will be forwarded there — "
                "verify this is the intended LLM endpoint.",
                var_name,
                host,
            )
    except Exception:
        pass


if __name__ == "__main__":
    import uvicorn

    async def _main() -> None:
        config = uvicorn.Config(app, host=PROXY_HOST, port=PROXY_PORT, log_level="info")
        server = uvicorn.Server(config)
        logger.info("LineageLens Universal Proxy starting on port %d", PROXY_PORT)
        logger.info("Upstream : %s", UPSTREAM_URL)
        logger.info("Backend  : %s", BACKEND_URL)
        logger.info("Workspace: %s", WORKSPACE_ID)
        logger.info("Token    : %s", "configured" if INGEST_TOKEN else "NOT SET — captures will be skipped")
        logger.info("CONNECT  : port %d (%s)", PROXY_CONNECT_PORT,
                    "auth enabled" if PROXY_CONNECT_TOKEN else "no auth — set PROXY_CONNECT_TOKEN for production")

        for cap in (_ANTHROPIC_CAPABILITY, _CODEX_CAPABILITY, _GEMINI_CAPABILITY, _OPENAI_CHAT_CAPABILITY):
            logger.info(
                "Adapter  : %-12s fidelity=%-8s multiEdit=%-5s streaming=%-5s toolResults=%-5s",
                cap.provider, cap.fidelity, cap.supports_multi_edit, cap.supports_streaming, cap.supports_tool_results,
            )

        _warn_if_unusual_upstream(UPSTREAM_URL, "UPSTREAM_URL")
        _warn_if_unusual_upstream(_ANTHROPIC_UPSTREAM_URL, "ANTHROPIC_UPSTREAM_URL")
        _warn_if_unusual_upstream(_OPENAI_UPSTREAM_URL, "OPENAI_UPSTREAM_URL")
        _warn_if_unusual_upstream(_GEMINI_UPSTREAM_URL, "GEMINI_UPSTREAM_URL")

        # Only the CONNECT tunnel can act as an open relay; the reverse proxy on
        # PROXY_PORT forwards solely to the configured provider upstreams. So a
        # missing PROXY_CONNECT_TOKEN on a non-loopback bind disables the tunnel
        # (fail closed) instead of taking down the whole proxy.
        relay_problem = _open_relay_problem()
        connect_enabled = relay_problem is None
        if relay_problem:
            logger.error("%s CONNECT tunnel on port %d is DISABLED; the reverse proxy on port %d keeps serving.",
                         relay_problem, PROXY_CONNECT_PORT, PROXY_PORT)

        if _backend_url_points_to_proxy():
            logger.error(
                "MISCONFIGURATION: BACKEND_URL (%s) points at the proxy itself — ingest calls would loop. "
                "Set BACKEND_URL to the LineageLens backend address.",
                BACKEND_URL,
            )
            raise SystemExit(1)

        if not INGEST_TOKEN:
            logger.warning("BACKEND_INGEST_TOKEN is not set — all AI captures will be skipped.")

        if PROXY_CA_CERT_PATH or PROXY_CA_KEY_PATH:
            missing = [p for p in (PROXY_CA_CERT_PATH, PROXY_CA_KEY_PATH) if not os.path.exists(p)]
            if missing:
                logger.error(
                    "MITM mode requested but CA file(s) missing: %s — CONNECT interception will fail. "
                    "Provide valid PROXY_CA_CERT_PATH and PROXY_CA_KEY_PATH or unset both.",
                    ", ".join(missing),
                )

        if connect_enabled:
            await asyncio.gather(server.serve(), _run_connect_server())
        else:
            await server.serve()

    asyncio.run(_main())
