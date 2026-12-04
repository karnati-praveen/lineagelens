"""Shared state and utilities for all provider adapters."""
import asyncio
import hashlib
import json
import logging
import sys
import time

logger = logging.getLogger("lineagelens-proxy")

# SSE protocol markers shared across all provider parsers.
_SSE_DATA_PREFIX = "data:"
_SSE_DONE_MARKER = "[DONE]"

# Explicit phrases that signal a *user* (not system) rejection of a proposed
# edit. A bare "user " substring is intentionally NOT used here: benign error
# text like "another user connected" or "user token expired" would otherwise be
# misclassified as a rejected edit (CODE-02).
_REJECTION_PHRASES = (
    "user rejected",
    "user denied",
    "user declined",
    "user cancelled",
    "user canceled",
    "rejected by user",
    "denied by user",
    "permission denied",
    "operation not permitted",
    "edit was rejected",
    "change was rejected",
)

_TOOL_ERROR_SUBSTRINGS = (
    "failed",
    "could not",
    "no such file",
    "not found",
    "did not match",
)


def _looks_like_rejection(lower_content: str) -> bool:
    """Return True iff *lower_content* (already lowercased) reads as a user rejection.

    Matches explicit rejection phrases instead of broad single-word substrings so
    that ordinary error messages containing the word "user" are not misread as
    rejections.
    """
    return any(phrase in lower_content for phrase in _REJECTION_PHRASES)


def _looks_like_tool_error(lower_content: str) -> bool:
    """Return True iff *lower_content* (already lowercased) indicates tool execution error."""
    return lower_content.startswith("error") or any(
        sub in lower_content for sub in _TOOL_ERROR_SUBSTRINGS
    )


def _ensure_dict(body: bytes | str | dict) -> dict | None:
    """Return *body* as a dict, decoding JSON only when not already parsed."""
    if isinstance(body, dict):
        return body
    try:
        data = json.loads(body)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _extract_auth_prefix(headers: dict, *, include_goog: bool = False) -> str:
    """Extract the first 24 chars of the request auth header for session hashing."""
    if not headers:
        return ""
    if include_goog:
        v = headers.get("x-goog-api-key") or headers.get("X-Goog-Api-Key")
        if v:
            return v[:24]
    v = headers.get("authorization") or headers.get("Authorization")
    if v:
        return v[:24]
    v = headers.get("x-api-key") or headers.get("X-Api-Key")
    if v:
        return v[:24]
    lowered = {k.lower(): val for k, val in headers.items()}
    order = (
        ("x-goog-api-key", "authorization", "x-api-key")
        if include_goog
        else ("authorization", "x-api-key")
    )
    for name in order:
        val = lowered.get(name)
        if val:
            return val[:24]
    return ""


def _hash_session_key(
    prefix: str,
    system_text: str,
    headers: dict,
    *,
    include_goog: bool = False,
) -> str:
    """Return a deterministic 16-hex-char session key without raw auth leakage."""
    auth = _extract_auth_prefix(headers, include_goog=include_goog)
    raw = f"{prefix}{system_text[:4096]}|{auth}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


# Background tasks set — shared between proxy.py (lifespan cleanup) and all adapters.
_background_tasks: set[asyncio.Task] = set()

# Pending edits store: keyed by (session_key, tool_use_id).
_pending_edits: dict[tuple[str, str], list[dict]] = {}
_pending_edits_lock = asyncio.Lock()
_PENDING_EDITS_TTL_SECONDS = 3600   # drop unresolved proposals after 1 hour
_PENDING_EDITS_MAX = 5000            # hard cap to prevent unbounded growth


def _get_ingest_fn():
    """Return _ingest_edit, preferring the proxy module's attribute for test monkeypatching.

    Tests patch proxy._ingest_edit = fake after importing proxy. Because
    _resolve_pending_edits (and its codex/gemini variants) live in sub-modules,
    they must resolve _ingest_edit dynamically at call time via sys.modules so
    the test patch propagates without circular imports.
    """
    proxy_mod = sys.modules.get("proxy")
    if proxy_mod is not None:
        fn = getattr(proxy_mod, "_ingest_edit", None)
        if fn is not None:
            return fn
    from ingest import _ingest_edit  # direct import fallback
    return _ingest_edit


def _annotate_edits(
    edits: list[dict],
    ctx: dict,
    routing_info: dict | None,
    proposed_at: float,
) -> None:
    """Annotate a list of edit dicts with context metadata in-place."""
    model = (routing_info.get("routedModel") if routing_info else "") or ctx.get("model", "")
    system = ctx.get("system", "")
    messages = ctx.get("messages", [])
    for edit in edits:
        edit["_proposed_at"] = proposed_at
        edit["_model"] = model
        edit["_system"] = system
        edit["_messages"] = messages
        if routing_info:
            edit["_routing"] = routing_info


def _evict_oldest_pending_locked() -> None:
    """Evict oldest pending entries until below _PENDING_EDITS_MAX (caller holds lock)."""
    while len(_pending_edits) >= _PENDING_EDITS_MAX:
        _pending_edits.pop(next(iter(_pending_edits)), None)


async def _store_pending_edits_batch(
    session_key: str,
    items: list[dict],
    parse_fn,
    id_fn,
    prompt_context: dict | None = None,
    routing_info: dict | None = None,
) -> int:
    """Parse tool/function items into edits and store them under _pending_edits_lock."""
    now = time.time()
    ctx = prompt_context or {}
    stored = 0
    async with _pending_edits_lock:
        for item in items:
            edits = parse_fn(item)
            if not edits:
                continue
            item_id = id_fn(item, edits)
            if not item_id:
                continue
            key = (session_key, item_id)
            if key not in _pending_edits:
                _evict_oldest_pending_locked()
            _annotate_edits(edits, ctx, routing_info, now)
            _pending_edits[key] = edits
            stored += 1
    return stored


def _dispatch_resolved_edits(
    resolved: list[tuple[dict, str, str]],
    session_key: str,
    provider: str,
) -> None:
    """Schedule background ingest tasks for resolved edits."""
    if not resolved:
        return
    ingest_fn = _get_ingest_fn()
    for edit, status, error_message in resolved:
        task = asyncio.create_task(
            ingest_fn(edit, session_key, status, error_message, provider)
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


async def _resolve_pending_edits_by_id(
    session_key: str,
    items: list[dict],
    id_key: str,
    classify_fn,
    provider: str,
) -> None:
    """Match result items by *id_key* to pending edits and flush resolved edits."""
    resolved: list[tuple[dict, str, str]] = []
    async with _pending_edits_lock:
        for item in items:
            item_id = item.get(id_key, "")
            if not item_id:
                continue
            edits = _pending_edits.pop((session_key, item_id), None)
            if edits is None:
                continue
            status, error_message = classify_fn(item)
            for edit in edits:
                resolved.append((edit, status, error_message))
    _dispatch_resolved_edits(resolved, session_key, provider)


async def _evict_expired_pending_edits(now: float | None = None) -> int:
    """Evict pending edits older than _PENDING_EDITS_TTL_SECONDS; return count evicted."""
    ts = time.time() if now is None else now
    async with _pending_edits_lock:
        expired = [
            key for key, edits in _pending_edits.items()
            if edits and (ts - edits[0].get("_proposed_at", ts)) > _PENDING_EDITS_TTL_SECONDS
        ]
        for key in expired:
            _pending_edits.pop(key, None)
    return len(expired)


async def _cleanup_pending_edits_loop() -> None:
    """Background task: evict pending edits older than the TTL."""
    while True:
        try:
            await asyncio.sleep(300)
            count = await _evict_expired_pending_edits()
            if count:
                logger.info("evicted %d expired pending edits", count)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("pending edits cleanup loop error")


# ── SSE / response-body text extraction helpers ───────────────────────────────

def _iter_sse_json_events(chunks: list[bytes]):
    """Yield parsed JSON dict events from an SSE byte-chunk sequence."""
    if not chunks:
        return
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    for line in raw.splitlines():
        if not line.startswith(_SSE_DATA_PREFIX):
            continue
        payload = line[5:].strip()
        if not payload or payload == _SSE_DONE_MARKER:
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def _delta_from_sse_dict(data: dict, provider: str = "unknown") -> str:
    """Extract the text delta from a parsed SSE JSON object."""
    def _try_anthropic(d: dict) -> str:
        if d.get("type") == "content_block_delta":
            return d.get("delta", {}).get("text", "") or ""
        return ""

    def _try_openai(d: dict) -> str:
        try:
            return d["choices"][0]["delta"].get("content") or ""
        except (KeyError, IndexError, TypeError):
            return ""

    def _try_gemini(d: dict) -> str:
        try:
            return d["candidates"][0]["content"]["parts"][0]["text"] or ""
        except (KeyError, IndexError, TypeError):
            return ""

    if provider == "anthropic":
        return _try_anthropic(data)
    if provider == "openai":
        return _try_openai(data)
    if provider == "gemini":
        return _try_gemini(data)
    return _try_anthropic(data) or _try_openai(data) or _try_gemini(data)


def _delta_from_sse_payload(payload: str, provider: str = "unknown") -> str:
    """Extract the text delta from a single raw SSE data payload string."""
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict):
        return ""
    return _delta_from_sse_dict(data, provider)


def _text_from_sse(chunks: list[bytes], provider: str = "unknown") -> str:
    """Reconstruct assistant text from a stream of SSE chunks."""
    parts: list[str] = []
    for event in _iter_sse_json_events(chunks):
        delta = _delta_from_sse_dict(event, provider)
        if delta:
            parts.append(delta)
    return "".join(parts)


def _text_from_body(body: bytes, provider: str = "unknown") -> str:
    """Extract assistant text from a complete (non-streaming) JSON response."""
    data = _ensure_dict(body)
    if data is None:
        return ""

    def _try_openai(d: dict) -> str:
        try:
            return d["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            return ""

    def _try_anthropic(d: dict) -> str:
        try:
            parts = d["content"]
            if isinstance(parts, list):
                return "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")
        except (KeyError, TypeError):
            pass
        return ""

    def _try_gemini(d: dict) -> str:
        try:
            return d["candidates"][0]["content"]["parts"][0]["text"] or ""
        except (KeyError, IndexError, TypeError):
            return ""

    if provider == "openai":
        return _try_openai(data)
    if provider == "anthropic":
        return _try_anthropic(data)
    if provider == "gemini":
        return _try_gemini(data)
    return _try_openai(data) or _try_anthropic(data) or _try_gemini(data)
