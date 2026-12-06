from __future__ import annotations
import json
from datetime import UTC, datetime
from typing import Any
from sqlalchemy import and_, asc, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.attestation import get_public_key_hex, sign_detached, verify_detached
from app.db.models import ProvenanceRecord
from app.services.integrity_service import (ChainRow, compute_prompt_sha256, sign_aibom, verify_aibom_signature, verify_chain_rows,)
from app.services.record_lifecycle_service import build_lifecycle_validator
AIBOM_SCHEMA_VERSION = "1.1"
async def generate_aibom(session: AsyncSession, workspace_id: str, date_from: datetime | None = None, date_to: datetime | None = None,) -> dict[str, Any]:
    """Generate a signed AI Bill of Materials for the given workspace."""
    filters: list[Any] = [ProvenanceRecord.workspace_id == workspace_id]
    if date_from:
        filters.append(ProvenanceRecord.timestamp_iso >= date_from)
    if date_to:
        filters.append(ProvenanceRecord.timestamp_iso <= date_to)
    stmt = (select(ProvenanceRecord).where(and_(*filters)).order_by(asc(ProvenanceRecord.id)))
    result = await session.execute(stmt)
    records = result.scalars().all()
    entries: list[dict[str, Any]] = []
    model_counts: dict[str, int] = {}
    disclosed_count = 0
    for record in records:
        model = record.model_name or "unknown"
        model_counts[model] = model_counts.get(model, 0) + 1
        prompt_sha = getattr(record, "prompt_sha256", None) or compute_prompt_sha256(record.prompt_messages)
        if prompt_sha is not None:
            disclosed_count += 1
        risk_reasons: list[str] = []
        pp = record.provenance_payload or {}
        stored_risk = (pp.get("metadata", {}).get("riskAssessment") if isinstance(pp.get("metadata"), dict) else None)
        if isinstance(stored_risk, dict):
            risk_reasons = (stored_risk.get("reasons") or [])[:3]
        entries.append(
            {
                "uuid": str(record.uuid),
                "file_path": record.file_path,
                "model_name": record.model_name,
                "prompt_sha256": prompt_sha,
                "risk_score": record.risk_score,
                "risk_reasons": risk_reasons,
                "timestamp_iso": record.timestamp_iso.isoformat(),
                "is_redacted": record.is_redacted,
                "lifecycle_state": getattr(record, "lifecycle_state", "active"),
                "record_hash": record.record_hash,
                "prev_hash": record.prev_hash,
            }
        )
    chained = [r for r in records if r.record_hash is not None]
    chain_rows = [
        ChainRow(
            uuid=str(r.uuid),
            workspace_id=r.workspace_id,
            file_path=r.file_path,
            inserted_code=r.inserted_code,
            model_name=r.model_name,
            prompt_sha256=r.prompt_sha256,
            prompt_messages=r.prompt_messages,
            timestamp_iso=r.timestamp_iso.isoformat(),
            prev_hash=r.prev_hash,
            record_hash=r.record_hash,
            lifecycle_state=getattr(r, "lifecycle_state", None) or "active",
            content_sha256=getattr(r, "content_sha256", None),
        )
        for r in chained
    ]
    is_segment = bool(date_from or date_to)
    lifecycle_valid = await build_lifecycle_validator(session, workspace_id, chain_rows)
    verdict = verify_chain_rows(chain_rows, lifecycle_valid, genesis_prev=chain_rows[0].prev_hash if (is_segment and chain_rows) else None,)
    chain_ok = verdict.ok
    chain_break_uuid = verdict.first_break_uuid
    total = len(records)
    disclosure_pct = round(disclosed_count / total * 100, 1) if total > 0 else 0.0
    summary: dict[str, Any] = {"total_records": total, "ai_authored_pct": 100.0, "by_model": model_counts, "disclosure_coverage_pct": disclosure_pct, "chain_verified": chain_ok, "chain_break_uuid": chain_break_uuid, "chain_scope": "segment" if is_segment else "full",}
    payload: dict[str, Any] = {"schema_version": AIBOM_SCHEMA_VERSION, "generated_at": datetime.now(UTC).isoformat(), "workspace_id": workspace_id, "filter": {"date_from": date_from.isoformat() if date_from else None, "date_to": date_to.isoformat() if date_to else None,}, "summary": summary, "records": entries,}
    canonical = json.dumps(payload, sort_keys=True, default=str)
    ed25519_sig, public_key_id = sign_detached(canonical.encode())
    payload["signature"] = {"algorithm": "hmac-sha256", "value": sign_aibom(canonical), "ed25519": {"algorithm": "ed25519", "value": ed25519_sig, "publicKeyId": public_key_id, "publicKeyHex": get_public_key_hex(),},}
    return payload
def verify_aibom(payload: dict[str, Any]) -> dict[str, bool]:
    """Verify both signatures on a generated AI-BOM payload."""
    sig_block = payload.get("signature") or {}
    body = {k: v for k, v in payload.items() if k != "signature"}
    canonical = json.dumps(body, sort_keys=True, default=str)
    hmac_ok = bool(sig_block.get("value")) and verify_aibom_signature(canonical, sig_block["value"])
    ed = sig_block.get("ed25519") or {}
    ed_ok = bool(ed.get("value")) and verify_detached(canonical.encode(), ed["value"], ed.get("publicKeyId") or "<missing>")
    return {"hmac": hmac_ok, "ed25519": ed_ok}
