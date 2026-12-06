from __future__ import annotations
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Any, Callable, Sequence
def compute_prompt_sha256(prompt_messages: Any) -> str | None:
    """Return SHA-256 hex of the canonical prompt JSON, or None if absent."""
    if prompt_messages is None:
        return None
    try:
        canonical = json.dumps(prompt_messages, sort_keys=True, default=str)
    except Exception:
        canonical = str(prompt_messages)
    return hashlib.sha256(canonical.encode()).hexdigest()
def compute_content_sha256(inserted_code: str | None) -> str | None:
    """Return SHA-256 hex of the inserted code, or None if absent."""
    if inserted_code is None:
        return None
    return hashlib.sha256(inserted_code.encode("utf-8", "surrogatepass")).hexdigest()
def compute_record_hash(*, record_uuid: str, workspace_id: str, file_path: str, inserted_code: str | None, model_name: str | None, prompt_sha256: str | None, timestamp_iso: str, prev_hash: str | None,) -> str:
    """Return the SHA-256 chain hash for one provenance record."""
    canonical = json.dumps({"uuid": record_uuid, "workspace_id": workspace_id, "file_path": file_path, "inserted_code": inserted_code or "", "model_name": model_name or "", "prompt_sha256": prompt_sha256 or "", "timestamp_iso": timestamp_iso, "prev_hash": prev_hash or "",}, sort_keys=True,)
    return hashlib.sha256(canonical.encode()).hexdigest()
def _derive_hmac_key() -> bytes:
    """Derive a 32-byte HMAC key from JWT_SECRET_KEY using a dedicated salt."""
    seed = os.environ.get("JWT_SECRET_KEY", "").strip()
    if not seed:
        raise RuntimeError("JWT_SECRET_KEY must be set to enable AI-BOM signing.")
    return hashlib.pbkdf2_hmac("sha256", seed.encode(), b"lineagelens-aibom-signing-v1", iterations=100_000, dklen=32,)
def sign_aibom(payload_json: str) -> str:
    """Return HMAC-SHA256 hex digest over the canonical AI-BOM JSON string."""
    key = _derive_hmac_key()
    return hmac.new(key, payload_json.encode(), hashlib.sha256).hexdigest()
def verify_aibom_signature(payload_json: str, signature: str) -> bool:
    """Constant-time comparison to verify an AI-BOM signature."""
    key = _derive_hmac_key()
    expected = hmac.new(key, payload_json.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
BREAK_LIFECYCLE = "lifecycle_invalid"
BREAK_PROMPT_COMMITMENT = "prompt_commitment_mismatch"
BREAK_CONTENT_COMMITMENT = "content_commitment_mismatch"
BREAK_HASH = "hash_mismatch"
BREAK_LINK = "chain_break"
@dataclass(frozen=True, slots=True)
class ChainRow:
    """The columns /integrity/verify needs — nothing else is ever loaded."""
    uuid: str
    workspace_id: str
    file_path: str
    inserted_code: str | None
    model_name: str | None
    prompt_sha256: str | None
    prompt_messages: Any
    timestamp_iso: str
    prev_hash: str | None
    record_hash: str | None
    lifecycle_state: str = "active"
    content_sha256: str | None = None
@dataclass(frozen=True, slots=True)
class ChainVerdict:
    ok: bool
    records_checked: int
    first_break_index: int | None
    first_break_uuid: str | None
    reason: str | None
    states: dict
    detail: dict
def verify_chain_rows(rows: Sequence[ChainRow], lifecycle_valid: Callable[[ChainRow], bool], *, hash_fn: Callable[..., str] = compute_record_hash, genesis_prev: str | None = None,) -> ChainVerdict:
    """Walk ``rows`` (already in chain order) and return the FIRST break."""
    states = {"active": 0, "validly_redacted": 0, "validly_deleted": 0}
    prev = genesis_prev
    def _break(index: int, row: ChainRow, reason: str, **detail) -> ChainVerdict:
        return ChainVerdict(False, index + 1, index, row.uuid, reason, states, detail)
    for i, row in enumerate(rows):
        state = row.lifecycle_state or "active"
        scrubbed = state in ("redacted", "deleted")
        if scrubbed:
            if not lifecycle_valid(row):
                return _break(i, row, BREAK_LIFECYCLE, lifecycle_state=state)
        else:
            recomputed_prompt = compute_prompt_sha256(row.prompt_messages)
            if (row.prompt_messages is not None and row.prompt_sha256 is not None and recomputed_prompt != row.prompt_sha256):
                return _break(i, row, BREAK_PROMPT_COMMITMENT, expected_prompt_sha256=row.prompt_sha256, recomputed_prompt_sha256=recomputed_prompt,)
        if state != "deleted":
            if (row.content_sha256 is not None and row.inserted_code is not None and compute_content_sha256(row.inserted_code) != row.content_sha256):
                return _break(i, row, BREAK_CONTENT_COMMITMENT, expected_content_sha256=row.content_sha256, recomputed_content_sha256=compute_content_sha256(row.inserted_code),)
            prompt_sha = row.prompt_sha256 or compute_prompt_sha256(row.prompt_messages)
            expected = hash_fn(record_uuid=row.uuid, workspace_id=row.workspace_id, file_path=row.file_path, inserted_code=row.inserted_code, model_name=row.model_name, prompt_sha256=prompt_sha, timestamp_iso=row.timestamp_iso, prev_hash=prev,)
            if expected != row.record_hash:
                return _break(i, row, BREAK_HASH, expected_hash=expected, stored_hash=row.record_hash)
        if row.prev_hash != prev:
            return _break(i, row, BREAK_LINK, expected_prev=prev, stored_prev=row.prev_hash)
        states["validly_deleted" if state == "deleted" else "validly_redacted" if state == "redacted" else "active"] += 1
        prev = row.record_hash
    return ChainVerdict(True, len(rows), None, None, None, states, {})
def chain_lock_key(workspace_id: str) -> int:
    """Stable signed-64-bit advisory-lock key for a workspace's chain."""
    digest = hashlib.sha256(f"lineagelens-chain:{workspace_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)
async def acquire_chain_lock(session, workspace_id: str) -> bool:
    """Serialise hash-chain appends for ``workspace_id`` until the transaction ends."""
    bind = session.get_bind() if hasattr(session, "get_bind") else None
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect != "postgresql":
        return False
    from sqlalchemy import text
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": chain_lock_key(workspace_id)})
    return True
