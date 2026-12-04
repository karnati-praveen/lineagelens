"""Shared seed helpers for the trust-core regression / proof tests."""
from __future__ import annotations

import sys
import uuid as _uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Prefer the sibling lineagelens-verifier checkout over any globally installed copy.
_VERIFIER_DIR = Path(__file__).resolve().parents[3] / "lineagelens-verifier"
if _VERIFIER_DIR.is_dir():
    _verifier_str = str(_VERIFIER_DIR)
    if _verifier_str not in sys.path:
        sys.path.insert(0, _verifier_str)

from app.db.models import ProvenanceRecord
from app.services.integrity_service import (
    compute_content_sha256,
    compute_prompt_sha256,
    compute_record_hash,
)


def seed_chain(
    db_query, workspace_id: str, n: int = 3, *, prompts: bool = True, ages_days: list[float] | None = None
) -> list[dict]:
    """Insert ``n`` hash-chained records (oldest first). Returns [{uuid, hash}].

    ``ages_days`` (len n, oldest first) places each record that many days in the past."""

    async def _run(session):
        out: list[dict] = []
        prev: str | None = None
        base = datetime.now(UTC) - timedelta(minutes=n + 1)
        for i in range(n):
            rid = _uuid.uuid4()
            code = f"x = {i}"
            prompt = [{"role": "user", "content": f"prompt {i}"}] if prompts else None
            rec = ProvenanceRecord(
                uuid=rid,
                workspace_id=workspace_id,
                file_path=f"f{i}.py",
                timestamp_iso=(datetime.now(UTC) - timedelta(days=ages_days[i])) if ages_days else base + timedelta(minutes=i),
                inserted_code=code,
                provenance_payload={"k": i},
                prompt_messages=prompt,
                model_name="m",
            )
            session.add(rec)
            await session.flush()
            await session.refresh(rec)
            psha = compute_prompt_sha256(prompt)
            rec.prompt_sha256 = psha
            rec.content_sha256 = compute_content_sha256(code)
            rec.prev_hash = prev
            rec.record_hash = compute_record_hash(
                record_uuid=str(rid),
                workspace_id=workspace_id,
                file_path=rec.file_path,
                inserted_code=code,
                model_name="m",
                prompt_sha256=psha,
                timestamp_iso=rec.timestamp_iso.isoformat(),
                prev_hash=prev,
            )
            prev = rec.record_hash
            out.append({"uuid": str(rid), "hash": rec.record_hash})
        await session.commit()
        return out

    return db_query(_run)


def verify(client, user) -> dict:
    resp = client.get(
        "/integrity/verify", params={"workspace_id": user.workspace_id}, headers=user.auth_headers
    )
    assert resp.status_code == 200, resp.text
    return resp.json()
