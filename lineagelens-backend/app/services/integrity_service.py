from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Any, Callable, Sequence


def compute_prompt_sha256(prompt_messages: Any) -> str | None:
    """Return SHA-256 hex of the canonical prompt JSON, or None if absent.

    Stored in the AI-BOM instead of raw prompt content so the hash chain
    captures a fingerprint without embedding potentially sensitive prompts.
    """
    if prompt_messages is None:
        return None
    try:
        canonical = json.dumps(prompt_messages, sort_keys=True, default=str)
    except Exception:
        canonical = str(prompt_messages)
    return hashlib.sha256(canonical.encode()).hexdigest()


def compute_content_sha256(inserted_code: str | None) -> str | None:
    """Return SHA-256 hex of the inserted code, or None if absent.

    Stored as a content *commitment* at ingest time so the original code can be
    cryptographically attested even after it is scrubbed by a redaction or
    deletion tombstone — the verifier checks the commitment, not the (now
    removed) plaintext, and reports ``validly_redacted`` / ``validly_deleted``
    instead of ``tampered``.
    """
    if inserted_code is None:
        return None
    # "surrogatepass": a lone UTF-16 surrogate (legal in a Python str, e.g. from
    # JSON "\ud83d") made .encode() raise and 500 the whole ingest.
    return hashlib.sha256(inserted_code.encode("utf-8", "surrogatepass")).hexdigest()


def compute_record_hash(
    *,
    record_uuid: str,
    workspace_id: str,
    file_path: str,
    inserted_code: str | None,
    model_name: str | None,
    prompt_sha256: str | None,
    timestamp_iso: str,
    prev_hash: str | None,
) -> str:
    """Return the SHA-256 chain hash for one provenance record.

    Canonical fields are serialised as sorted-key JSON so the hash is
    deterministic and reproducible from the stored column values alone.
    Changing any of these fields in the DB will cause verify_chain() to
    report a break at that record — that is the intended tamper signal.
    """
    canonical = json.dumps(
        {
            "uuid": record_uuid,
            "workspace_id": workspace_id,
            "file_path": file_path,
            "inserted_code": inserted_code or "",
            "model_name": model_name or "",
            "prompt_sha256": prompt_sha256 or "",
            "timestamp_iso": timestamp_iso,
            "prev_hash": prev_hash or "",
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _derive_hmac_key() -> bytes:
    """Derive a 32-byte HMAC key from JWT_SECRET_KEY using a dedicated salt.

    Uses a different salt from encryption.py's Fernet derivation so
    AIBOM signing and field encryption are independent.
    """
    seed = os.environ.get("JWT_SECRET_KEY", "").strip()
    if not seed:
        raise RuntimeError(
            "JWT_SECRET_KEY must be set to enable AI-BOM signing."
        )
    return hashlib.pbkdf2_hmac(
        "sha256",
        seed.encode(),
        b"lineagelens-aibom-signing-v1",
        iterations=100_000,
        dklen=32,
    )


def sign_aibom(payload_json: str) -> str:
    """Return HMAC-SHA256 hex digest over the canonical AI-BOM JSON string."""
    key = _derive_hmac_key()
    return hmac.new(key, payload_json.encode(), hashlib.sha256).hexdigest()


def verify_aibom_signature(payload_json: str, signature: str) -> bool:
    """Constant-time comparison to verify an AI-BOM signature."""
    key = _derive_hmac_key()
    expected = hmac.new(key, payload_json.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


# ── Pure chain verification (shared by /integrity/verify, proofs and bench) ──
#
# The route used to interleave SQL, audit logging and the verification logic,
# so the logic could be neither tested in isolation nor proved. It now lives
# here as a pure function over plain rows. `hash_fn` is injectable so the proofs
# can run the *real* control flow against an abstract (free-term) hash.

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
    lifecycle_state: str = "active"  # active | redacted | deleted
    content_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class ChainVerdict:
    ok: bool
    records_checked: int
    first_break_index: int | None
    first_break_uuid: str | None
    reason: str | None  # one of BREAK_*
    states: dict
    detail: dict


def verify_chain_rows(
    rows: Sequence[ChainRow],
    lifecycle_valid: Callable[[ChainRow], bool],
    *,
    hash_fn: Callable[..., str] = compute_record_hash,
    genesis_prev: str | None = None,
) -> ChainVerdict:
    """Walk ``rows`` (already in chain order) and return the FIRST break.

    Per-row checks, in this order — the first failing check ends the walk:
      1. scrubbed rows (redacted/deleted): ``lifecycle_valid(row)`` must hold;
      2. active rows: a retained plaintext prompt must still match its stored
         commitment;
      3. active AND redacted rows: a retained plaintext inserted_code must still
         match its stored content commitment (a signed lifecycle event later
         commits to that digest, so it must not be forgeable beforehand);
      4. active AND redacted rows: the recomputed chain hash must equal
         ``record_hash`` (redaction keeps inserted_code + the committed prompt
         digest, so the hash stays derivable; only a *deleted* row — whose
         inserted_code is gone — relies on the signed event binding
         ``record_hash`` instead);
      5. ``prev_hash`` must equal the previous row's ``record_hash``.
    """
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
            if (
                row.prompt_messages is not None
                and row.prompt_sha256 is not None
                and recomputed_prompt != row.prompt_sha256
            ):
                return _break(
                    i,
                    row,
                    BREAK_PROMPT_COMMITMENT,
                    expected_prompt_sha256=row.prompt_sha256,
                    recomputed_prompt_sha256=recomputed_prompt,
                )

        if state != "deleted":
            if (
                row.content_sha256 is not None
                and row.inserted_code is not None
                and compute_content_sha256(row.inserted_code) != row.content_sha256
            ):
                return _break(
                    i,
                    row,
                    BREAK_CONTENT_COMMITMENT,
                    expected_content_sha256=row.content_sha256,
                    recomputed_content_sha256=compute_content_sha256(row.inserted_code),
                )
            prompt_sha = row.prompt_sha256 or compute_prompt_sha256(row.prompt_messages)
            expected = hash_fn(
                record_uuid=row.uuid,
                workspace_id=row.workspace_id,
                file_path=row.file_path,
                inserted_code=row.inserted_code,
                model_name=row.model_name,
                prompt_sha256=prompt_sha,
                timestamp_iso=row.timestamp_iso,
                prev_hash=prev,
            )
            if expected != row.record_hash:
                return _break(i, row, BREAK_HASH, expected_hash=expected, stored_hash=row.record_hash)

        if row.prev_hash != prev:
            return _break(i, row, BREAK_LINK, expected_prev=prev, stored_prev=row.prev_hash)

        states["validly_deleted" if state == "deleted" else "validly_redacted" if state == "redacted" else "active"] += 1
        prev = row.record_hash

    return ChainVerdict(True, len(rows), None, None, None, states, {})


# ── Concurrency: serialising chain appends ───────────────────────────────────

def chain_lock_key(workspace_id: str) -> int:
    """Stable signed-64-bit advisory-lock key for a workspace's chain."""
    digest = hashlib.sha256(f"lineagelens-chain:{workspace_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def acquire_chain_lock(session, workspace_id: str) -> bool:
    """Serialise hash-chain appends for ``workspace_id`` until the transaction ends.

    Postgres: ``pg_advisory_xact_lock`` on a per-workspace key. Call it BEFORE
    the new record's INSERT so that id order == lock order == commit order (see
    tests/proofs/PROOFS.md, "concurrent ingest"): locking the *previous row*
    (SELECT ... FOR UPDATE) does not stop two READ COMMITTED writers from both
    reading the same tail and forking the chain.

    SQLite (Lite mode): a no-op returning False — SQLite has a single writer
    and the INSERT already holds the database write lock until commit, so
    appends are serialised for free.
    """
    bind = session.get_bind() if hasattr(session, "get_bind") else None
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect != "postgresql":
        return False
    from sqlalchemy import text

    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": chain_lock_key(workspace_id)})
    return True
