"""Per-record encryption: seal on ingest, reveal on authorized reads.

Design (documented trade-off — see SECURITY_NOTES.md "Per-record encryption"):

* At ingest every record gets its own AES-256-GCM key (``RecordEncryptionKey``).
  ``prompt_messages``, ``surrounding_context``, ``context_snapshot`` and
  ``raw_model_response`` are stored only as ciphertext envelopes
  (``{"_ciphertext": "<b64>"}`` / base64 string).
* The client payload that is kept in ``provenance_payload`` used to contain
  plaintext copies of all of those (``prompt.fullMessages``,
  ``correlation.fullPromptMessages``, ``normalizedEvent.prompt.body`` ...), which
  made the encryption decorative. :func:`scrub_provenance_payload` removes them
  before the payload is stored.
* Authorized read paths call :func:`reveal_records` (one batched key lookup per
  response, never per row) and hand the result to ``serialize_provenance_record``.
  Deleting the key row (crypto-shredding, see record_lifecycle_service) makes the
  content unrecoverable and :func:`reveal_records` then simply yields nothing.
* Because the server only holds ciphertext, prompts are NOT searchable in SQL.
  Keyword search covers file path, model name and inserted code (plaintext
  columns); prompt-text matching is done only where it is explicitly requested
  and bounded (recall campaigns ``promptPatternRegex``), by decrypting the
  already-narrowed candidate set in memory.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ProvenanceRecord, RecordEncryptionKey
from app.services.encryption_service import decrypt_payload, encrypt_payload, generate_key

logger = logging.getLogger(__name__)

CIPHERTEXT_FIELD = "_ciphertext"

# Keys that hold a plaintext duplicate of a sealed column wherever they occur
# inside the stored provenance_payload (the client payload, the normalized
# event, ``rawData.detectionPayload`` ...).
_SENSITIVE_ANYWHERE = frozenset(
    {
        "fullMessages",
        "fullPromptMessages",
        "promptMessages",
        "prompt_messages",
        "rawModelResponse",
        "raw_model_response",
        "rawModelResponseBase64",
        "raw_model_response_base64",
        "surroundingContext",
        "surrounding_context",
        "contextSnapshot",
        "context_snapshot",
    }
)
# (parent key, child key) pairs that are only sensitive in that position.
_SENSITIVE_UNDER = frozenset(
    {
        (None, "messages"),
        ("prompt", "body"),
        ("prompt", "messages"),
        ("prompt", "system"),
        ("provenance", "fullPromptMessages"),
        ("provenance", "rawModelResponse"),
        ("provenance", "rawModelResponseBase64"),
        ("response", "body"),
        ("response", "bodyBase64"),
        ("context", "snapshot"),
        ("context", "before"),
        ("context", "after"),
        ("correlation", "systemPrompt"),
        ("proxyRequest", "messages"),
        ("proxyRequest", "body"),
        ("proxyResponse", "body"),
        ("detectionPayload", "messages"),
        ("rawPayload", "messages"),
    }
)
_MIN_VALUE_SCRUB_LEN = 12


@dataclass(slots=True)
class SealedFields:
    """The encrypted column values for one record plus the key that opens them."""

    key: str
    prompt_messages: dict | None
    surrounding_context: dict | None
    context_snapshot: dict | None
    raw_model_response: str | None


def seal_fields(
    *,
    prompt_messages: Any,
    surrounding_context: Any,
    context_snapshot: Any,
    raw_model_response: Any,
) -> SealedFields:
    key = generate_key()

    def _env(value: Any) -> dict | None:
        return None if value is None else {CIPHERTEXT_FIELD: encrypt_payload(key, value)}

    return SealedFields(
        key=key,
        prompt_messages=_env(prompt_messages),
        surrounding_context=_env(surrounding_context),
        context_snapshot=_env(context_snapshot),
        raw_model_response=None if raw_model_response is None else encrypt_payload(key, raw_model_response),
    )


def _string_leaves(value: Any, out: set[str]) -> None:
    if isinstance(value, str):
        if len(value) >= _MIN_VALUE_SCRUB_LEN:
            out.add(value)
    elif isinstance(value, dict):
        for v in value.values():
            _string_leaves(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _string_leaves(v, out)


def scrub_provenance_payload(
    payload: Any,
    *,
    sealed_values: Iterable[Any] = (),
    keep: Iterable[str] = (),
) -> Any:
    """Return a copy of ``payload`` without plaintext copies of the sealed content.

    Two passes in one walk: (1) keys known to duplicate a sealed column are set to
    ``None``; (2) any other string leaf that is *exactly equal* to a string found
    inside ``sealed_values`` (prompt messages, raw response, editor context) is
    also blanked, which catches copies under client-chosen keys (e.g. a proxied
    request's ``messages[].content``). Strings in ``keep`` (the inserted code,
    which stays plaintext on purpose) are never blanked.
    """
    secret: set[str] = set()
    for v in sealed_values:
        _string_leaves(v, secret)
    secret.difference_update(keep)

    def walk(node: Any, parent: str | None) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if k in _SENSITIVE_ANYWHERE or (parent, k) in _SENSITIVE_UNDER:
                    out[k] = None
                else:
                    out[k] = walk(v, k)
            return out
        if isinstance(node, list):
            return [walk(item, parent) for item in node]
        if isinstance(node, str) and node in secret:
            return None
        return node

    return walk(payload, None)


def apply_revealed(payload: dict[str, Any], revealed: "RevealedFields | None") -> None:
    """Put decrypted content back into the conventional response locations."""
    if revealed is None or not revealed.available:
        payload["contextSnapshot"] = None
        if "promptMessages" in payload:
            payload["promptMessages"] = None
        if "surroundingContext" in payload:
            payload["surroundingContext"] = None
        if "rawModelResponse" in payload:
            payload["rawModelResponse"] = None
        return
    payload["contextSnapshot"] = revealed.context_snapshot
    if revealed.prompt_messages is not None:
        payload["promptMessages"] = revealed.prompt_messages
    if revealed.surrounding_context is not None and "surroundingContext" in payload:
        payload["surroundingContext"] = revealed.surrounding_context
    if revealed.raw_model_response is not None and "rawModelResponse" in payload:
        payload["rawModelResponse"] = revealed.raw_model_response
    prompt = payload.get("prompt")
    if isinstance(prompt, dict):
        prompt["fullMessages"] = revealed.prompt_messages
        prompt["rawModelResponse"] = revealed.raw_model_response
        if "messages" in prompt:
            prompt["messages"] = revealed.prompt_messages
    correlation = payload.get("correlation")
    if isinstance(correlation, dict):
        correlation["fullPromptMessages"] = revealed.prompt_messages
        correlation["rawModelResponse"] = revealed.raw_model_response
    insertion = payload.get("insertion")
    if isinstance(insertion, dict) and revealed.surrounding_context is not None:
        insertion["surroundingContext"] = revealed.surrounding_context
    ne = payload.get("normalizedEvent")
    if isinstance(ne, dict):
        ne_prompt = ne.get("prompt")
        if isinstance(ne_prompt, dict):
            ne_prompt["body"] = revealed.prompt_messages
        ne_resp = ne.get("response")
        if isinstance(ne_resp, dict):
            ne_resp["body"] = revealed.raw_model_response
        ne_ctx = ne.get("context")
        if isinstance(ne_ctx, dict):
            ne_ctx["snapshot"] = revealed.context_snapshot
            if isinstance(revealed.surrounding_context, dict):
                ne_ctx["before"] = revealed.surrounding_context.get("before")
                ne_ctx["after"] = revealed.surrounding_context.get("after")


def _open(key: str, value: Any) -> Any:
    """Decrypt an envelope/ciphertext; legacy plaintext values pass through."""
    if isinstance(value, dict) and CIPHERTEXT_FIELD in value:
        return decrypt_payload(key, value[CIPHERTEXT_FIELD])
    if isinstance(value, str):
        # raw_model_response is a bare base64 ciphertext string when encrypted.
        return decrypt_payload(key, value)
    return value


@dataclass(slots=True)
class RevealedFields:
    prompt_messages: Any = None
    surrounding_context: Any = None
    context_snapshot: Any = None
    raw_model_response: Any = None
    available: bool = False  # False => key gone (crypto-shredded) or ciphertext unreadable


def reveal_record(record: ProvenanceRecord, key: str | None) -> RevealedFields:
    """Decrypt one record's sealed columns. Never raises; failures yield ``available=False``."""
    if not getattr(record, "is_encrypted", False):
        # Legacy / imported row: columns hold plaintext as stored.
        return RevealedFields(
            prompt_messages=record.prompt_messages,
            surrounding_context=record.surrounding_context,
            context_snapshot=record.context_snapshot,
            raw_model_response=record.raw_model_response,
            available=True,
        )
    if key is None:
        return RevealedFields(available=False)
    try:
        return RevealedFields(
            prompt_messages=_open(key, record.prompt_messages) if record.prompt_messages is not None else None,
            surrounding_context=_open(key, record.surrounding_context)
            if record.surrounding_context is not None
            else None,
            context_snapshot=_open(key, record.context_snapshot) if record.context_snapshot is not None else None,
            raw_model_response=_open(key, record.raw_model_response)
            if record.raw_model_response is not None
            else None,
            available=True,
        )
    except Exception as exc:  # wrong/rotated key or corrupted ciphertext
        logger.warning("Could not decrypt record %s: %s", record.uuid, exc)
        return RevealedFields(available=False)


async def load_record_keys(session: AsyncSession, record_uuids: Iterable[str]) -> dict[str, str]:
    """Batched key lookup (one query, chunked) — never one query per record."""
    ids = sorted({str(u) for u in record_uuids})
    keys: dict[str, str] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        result = await session.execute(
            select(RecordEncryptionKey.record_uuid, RecordEncryptionKey.encryption_key).where(
                RecordEncryptionKey.record_uuid.in_(chunk)
            )
        )
        keys.update({row[0]: row[1] for row in result})
    return keys


async def reveal_records(
    session: AsyncSession, records: Iterable[ProvenanceRecord]
) -> dict[str, RevealedFields]:
    """Decrypt sealed fields for ``records`` (callers must already have authorized the read)."""
    records = list(records)
    encrypted = [str(r.uuid) for r in records if getattr(r, "is_encrypted", False)]
    keys = await load_record_keys(session, encrypted) if encrypted else {}
    return {str(r.uuid): reveal_record(r, keys.get(str(r.uuid))) for r in records}
