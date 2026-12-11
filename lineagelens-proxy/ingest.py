"""Backend ingest calls and content redaction for the LineageLens proxy."""
import hashlib
import json
import logging
import re
import uuid
from datetime import UTC, datetime

import httpx

from config import (
    BACKEND_URL,
    INGEST_TOKEN,
    REDACT_PATTERN_PAIRS,
    REDACT_PATTERNS,
    WORKSPACE_ID,
    _backend_url_points_to_proxy,
)

logger = logging.getLogger("lineagelens-proxy")

# Shared client for all backend ingest calls — avoids a TCP+TLS handshake per capture.
_ingest_http_client: httpx.AsyncClient | None = None

_INITIAL_REDACT_PATTERNS = REDACT_PATTERNS
_INITIAL_REDACT_LEN = len(REDACT_PATTERNS)

_COMMENT_STRIP_RE = re.compile(r"//[^\n]*|#[^\n]*|/\*.*?\*/", re.DOTALL)
_WORD_TOKEN_RE = re.compile(r"\w+")
_ASCII_WORD_BYTES_RE = re.compile(rb"[a-z0-9_]+")
_CODE_BLOCK_RE = re.compile(r"```(?:\w+)?\n?(.*?)```", re.DOTALL)


def _get_ingest_client() -> httpx.AsyncClient:
    global _ingest_http_client
    if _ingest_http_client is None:
        _ingest_http_client = httpx.AsyncClient(timeout=10.0)
    return _ingest_http_client


async def close_ingest_client() -> None:
    """Close the shared ingest HTTP client on shutdown."""
    global _ingest_http_client
    if _ingest_http_client is not None:
        await _ingest_http_client.aclose()
        _ingest_http_client = None


def _redact(text: str) -> str:
    """Apply REDACT_PATTERNS to text before it is sent to the ingest backend."""
    if not text:
        return text
    if REDACT_PATTERNS is _INITIAL_REDACT_PATTERNS and len(REDACT_PATTERNS) == _INITIAL_REDACT_LEN:
        for anchor, pattern in REDACT_PATTERN_PAIRS:
            if anchor is None or anchor in text:
                text = pattern.sub("[REDACTED]", text)
        return text
    for pattern in REDACT_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def _redact_value(value):
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}
    return value


_LICENSE_SHINGLE_K = 5
_LICENSE_SCAN_MAX_CHARS = 50_000  # hard cap — never fingerprint huge blobs


def _compute_shingles(code: str, k: int = _LICENSE_SHINGLE_K) -> list[int]:
    """Compute k-gram shingle hashes for *code* (same algorithm as the backend).

    Returns a list of 64-bit hashes suitable for JSON serialisation.
    Returns [] on any error so callers can safely skip the field.
    Uses stable SHA-256-derived hashes (not Python's hash()) for cross-process
    reproducibility, truncated to big-endian 64 bits.
    """
    try:
        cleaned = _COMMENT_STRIP_RE.sub(" ", code) if ("/" in code or "#" in code) else code
        if cleaned.isascii():
            btokens = _ASCII_WORD_BYTES_RE.findall(cleaned.lower().encode("ascii"))
        else:
            tokens = _WORD_TOKEN_RE.findall(cleaned.lower())
            btokens = [t.encode("utf-8") for t in tokens]
        if not btokens:
            return []
        sha256 = hashlib.sha256
        from_bytes = int.from_bytes
        if len(btokens) < k:
            return [from_bytes(sha256(b" ".join(btokens)).digest()[:8], "big")]
        if k == 5:
            grams = set(zip(btokens, btokens[1:], btokens[2:], btokens[3:], btokens[4:]))
        else:
            grams = {tuple(btokens[i : i + k]) for i in range(len(btokens) - k + 1)}
        return list({from_bytes(sha256(b" ".join(g)).digest()[:8], "big") for g in grams})
    except Exception:
        return []


def _license_scan(code: str) -> dict | None:
    """Build a licenseScan payload for the backend, or None on error / empty code."""
    try:
        if not code or len(code) > _LICENSE_SCAN_MAX_CHARS:
            return None
        shingles = _compute_shingles(code)
        if not shingles:
            return None
        return {"shingles": shingles, "k": _LICENSE_SHINGLE_K}
    except Exception:
        return None


# Bumped if the commitment construction changes so a verifier can branch on it.
_COMMITMENT_VERSION = "1"


def _sha256_text(value: str | None) -> str | None:
    if value is None:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _prompt_commitment(prompt_messages) -> str | None:
    """SHA-256 over the canonical prompt JSON, matching the backend's
    integrity_service.compute_prompt_sha256 so the two can be compared."""
    if prompt_messages is None:
        return None
    try:
        canonical = json.dumps(prompt_messages, sort_keys=True, default=str)
    except Exception:
        canonical = str(prompt_messages)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _build_commitments(*, inserted_text: str | None, prompt_messages=None) -> dict:
    """Client-side (proxy) commitment to what was captured BEFORE it reaches the backend."""
    return {
        "version": _COMMITMENT_VERSION,
        "algorithm": "sha256",
        "committedBy": "lineagelens-proxy",
        "insertedTextSha256": _sha256_text(inserted_text),
        "promptSha256": _prompt_commitment(prompt_messages),
    }


def _extract_code(text: str) -> str:
    """Pull out fenced code blocks; fall back to full text if none found."""
    if "```" in text:
        blocks = _CODE_BLOCK_RE.findall(text)
        non_empty = [b.strip() for b in blocks if b.strip()]
        if non_empty:
            return "\n\n".join(non_empty)
    return text.strip()


def _can_ingest(context_label: str) -> bool:
    """Return True if backend ingest is configured and safe from proxy loops."""
    if _backend_url_points_to_proxy():
        logger.error(
            "BACKEND_URL points at the proxy itself — skipping %s to avoid loop.",
            context_label,
        )
        return False
    if not INGEST_TOKEN:
        logger.debug("BACKEND_INGEST_TOKEN not configured — skipping %s", context_label)
        return False
    return True


async def _post_to_backend(endpoint: str, payload: dict, context_label: str) -> bool:
    """POST *payload* to the backend ingest endpoint; fail-open on errors."""
    try:
        resp = await _get_ingest_client().post(
            f"{BACKEND_URL}/{endpoint}",
            json=payload,
            headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.error(
            "Failed to deliver %s to backend: %s %s",
            context_label, type(exc).__name__, exc,
        )
        return False


def _attach_routing_provenance(provenance: dict, routing_info: dict | None) -> None:
    """Ensure provenance carries both original and routed model names when routed."""
    if not routing_info:
        return
    routed_model = routing_info.get("routedModel") or ""
    original_model = routing_info.get("originalModel") or ""
    if routed_model:
        provenance["modelName"] = routed_model
        provenance["routedModel"] = routed_model
    if original_model:
        provenance["originalModel"] = original_model


async def _ingest_edit(
    edit: dict,
    session_key: str,
    status: str,
    error_message: str,
    provider: str,
) -> None:
    """Send a resolved structured edit to the backend."""
    if not _can_ingest("edit capture"):
        return

    new_string = _redact(edit.get("new_string") or "")
    old_string = _redact(edit.get("old_string") or "")
    if not new_string and not old_string:
        return

    redacted_messages = _redact_value(edit.get("_messages", []) or [])
    redacted_system = _redact_value(edit.get("_system", "") or "")
    routing_info = edit.get("_routing")

    provenance = _redact_value({
        "source": "lineagelens-universal-proxy",
        "provider": provider,
        "toolUseId": edit.get("tool_use_id", ""),
        "toolName": edit.get("tool_name", ""),
        "editIndex": edit.get("edit_index", 0),
        "oldString": old_string,
        "verb": edit.get("verb", ""),
        "movedTo": edit.get("moved_to", ""),
        "status": status,
        "errorMessage": error_message,
        "sessionKey": session_key,
        "modelName": edit.get("_model", "") or "",
    })
    _attach_routing_provenance(provenance, routing_info)

    payload = {
        "id": str(uuid.uuid4()),
        "timestampIso": datetime.now(tz=UTC).isoformat(),
        "filePath": edit.get("file_path", "proxy-capture") or "proxy-capture",
        "insertedText": new_string,
        "workspaceId": WORKSPACE_ID,
        "promptMessages": redacted_messages,
        "systemPrompt": redacted_system,
        "provenance": provenance,
        "commitments": _build_commitments(
            inserted_text=new_string, prompt_messages=redacted_messages
        ),
    }
    if routing_info:
        payload["routing"] = routing_info
    scan = _license_scan(new_string)
    if scan:
        payload["licenseScan"] = scan

    if await _post_to_backend("ingest", payload, "edit"):
        logger.info(
            "edit captured: tool=%s file=%s status=%s",
            edit.get("tool_name"), edit.get("file_path"), status,
        )


async def _ingest_agent_actions(
    actions: list[dict],
    session_key: str,
    prompt_context_id: str,
) -> None:
    """Send captured agent actions to the backend action ledger (fail-open)."""
    if not actions or not _can_ingest("agent action capture"):
        return

    payload = {
        "workspaceId": WORKSPACE_ID,
        "sessionKey": session_key,
        "promptContextId": prompt_context_id or None,
        "actions": actions,
    }
    if await _post_to_backend("agent-actions", payload, "agent actions"):
        logger.info(
            "agent actions captured: %d action(s) for session %s",
            len(actions),
            session_key[:8],
        )


async def _ingest(
    text: str,
    upstream_path: str,
    provider: str = "unknown",
    file_path: str = "proxy-capture",
    upstream_method: str = "POST",
    upstream_status: int = 200,
    routing_info: dict | None = None,
    model_name: str = "",
) -> None:
    if not text.strip() or not _can_ingest("capture"):
        return

    code = _redact(_extract_code(text))
    if not code:
        return

    provenance: dict = {
        "source": "lineagelens-universal-proxy",
        "upstreamPath": upstream_path,
        "upstreamMethod": upstream_method,
        "upstreamStatus": upstream_status,
        "provider": provider,
    }
    if model_name:
        provenance["modelName"] = model_name
    _attach_routing_provenance(provenance, routing_info)

    payload: dict = {
        "id": str(uuid.uuid4()),
        "timestampIso": datetime.now(tz=UTC).isoformat(),
        "filePath": file_path,
        "insertedText": code,
        "workspaceId": WORKSPACE_ID,
        "provenance": provenance,
        "commitments": _build_commitments(inserted_text=code),
    }
    if routing_info:
        payload["routing"] = routing_info
    scan = _license_scan(code)
    if scan:
        payload["licenseScan"] = scan

    if await _post_to_backend("ingest", payload, "ingest"):
        logger.info("captured %d chars -> backend (provider=%s)", len(code), provider)
