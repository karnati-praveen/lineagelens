from __future__ import annotations

import logging
from datetime import datetime
from types import SimpleNamespace
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, asc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.assurance_states import ChainState
from app.core.audit import log_audit_event
from app.core.mode_guard import require_non_solo, require_plan
from app.core.security import (
    AuthContext,
    ensure_workspace_scope,
    get_current_auth_context,
)
from app.core.attestation import load_registry_from_db
from app.db.models import ProvenanceRecord, RecordLifecycleEvent
from app.db.session import get_db_session
from app.services.integrity_service import (
    BREAK_HASH,
    BREAK_LIFECYCLE,
    BREAK_LINK,
    BREAK_PROMPT_COMMITMENT,
    ChainRow,
    ChainVerdict,
    verify_chain_rows,
)
from app.services.record_lifecycle_service import event_binds_record, verify_event_signature


router = APIRouter(prefix="/integrity", tags=["integrity"])
logger = logging.getLogger(__name__)

_EVENT_CHUNK = 500


def _message(verdict: ChainVerdict, row_uuid: str, lifecycle_state: str | None) -> str:
    if verdict.reason == BREAK_LIFECYCLE:
        expected_type = "deletion" if lifecycle_state == "deleted" else "redaction"
        return (
            f"Record {row_uuid} has scrubbed content but no valid signed "
            f"{expected_type} event — possible tampering."
        )
    if verdict.reason == BREAK_PROMPT_COMMITMENT:
        return (
            f"Prompt commitment mismatch at record {row_uuid}: stored prompt_sha256 "
            "does not match prompt_messages — record may have been tampered with."
        )
    if verdict.reason == BREAK_HASH:
        return (
            f"Hash mismatch at record {row_uuid}: stored hash does not match "
            "recomputed value — record may have been tampered with."
        )
    return (
        f"Chain break at record {row_uuid}: prev_hash does not link "
        "to the preceding record."
    )


_AUDIT_ACTION = {
    BREAK_LIFECYCLE: "integrity_verify_hash_break",
    BREAK_PROMPT_COMMITMENT: "integrity_verify_hash_break",
    BREAK_HASH: "integrity_verify_hash_break",
    BREAK_LINK: "integrity_verify_chain_break",
}


def _audit_details(verdict: ChainVerdict) -> dict:
    d = verdict.detail
    if verdict.reason == BREAK_LIFECYCLE:
        return {"lifecycle_state": d.get("lifecycle_state"), "reason": "missing_or_invalid_lifecycle_event"}
    if verdict.reason == BREAK_PROMPT_COMMITMENT:
        return {**d, "reason": "prompt_commitment_mismatch"}
    if verdict.reason == BREAK_HASH:
        return {"expected_hash": d.get("expected_hash"), "stored_hash": d.get("stored_hash")}
    return {"expected_prev": d.get("expected_prev"), "stored_prev": d.get("stored_prev")}


async def _latest_events(session: AsyncSession, workspace_id: str, uuids: list[str]) -> dict[str, RecordLifecycleEvent]:
    """Latest lifecycle event per record uuid, fetched in chunked IN-queries
    (one query per 500 scrubbed records instead of one per record)."""
    latest: dict[str, RecordLifecycleEvent] = {}
    for i in range(0, len(uuids), _EVENT_CHUNK):
        chunk = uuids[i : i + _EVENT_CHUNK]
        res = await session.execute(
            select(RecordLifecycleEvent)
            .where(
                RecordLifecycleEvent.workspace_id == workspace_id,
                RecordLifecycleEvent.record_uuid.in_(chunk),
            )
            .order_by(RecordLifecycleEvent.id.asc())
        )
        for ev in res.scalars().all():
            latest[ev.record_uuid] = ev  # ascending id: the last write wins == latest
    return latest


@router.get("/verify", dependencies=[Depends(require_non_solo), Depends(require_plan("plus"))])
async def verify_chain(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    auth: Annotated[AuthContext, Depends(get_current_auth_context)],
    workspace_id: str = Query(...),
) -> dict:
    """Walk the hash chain for a workspace and report the FIRST tampered record.

    Only records that have a record_hash are verified — records written before
    the chain was enabled (Lite upgrades, pre-migration rows) are silently skipped.

    Plus/Max only.
    """
    ensure_workspace_scope(auth, workspace_id)

    # Only the columns verification reads — loading whole ORM rows (embeddings,
    # provenance_payload, surrounding_context...) for 100k records is the cost.
    P = ProvenanceRecord
    stmt = (
        select(
            P.uuid,
            P.workspace_id,
            P.file_path,
            P.inserted_code,
            P.model_name,
            P.prompt_sha256,
            P.content_sha256,
            P.prompt_messages,
            P.timestamp_iso,
            P.prev_hash,
            P.record_hash,
            P.lifecycle_state,
        )
        .where(and_(P.workspace_id == workspace_id, P.record_hash.is_not(None)))
        .order_by(asc(P.id))
    )
    result = await session.execute(stmt)
    db_rows = result.all()

    if not db_rows:
        return {
            "ok": True,
            "records_checked": 0,
            "first_break_uuid": None,
            "chainState": ChainState.UNVERIFIABLE.value,
            "message": (
                "No hash-chained records found. Records written before the chain "
                "was enabled are skipped."
            ),
        }

    rows = [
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
            lifecycle_state=r.lifecycle_state or "active",
        )
        for r in db_rows
    ]
    content_sha = {str(r.uuid): r.content_sha256 for r in db_rows}

    scrubbed = [r.uuid for r in rows if r.lifecycle_state in ("redacted", "deleted")]
    events = await _latest_events(session, workspace_id, scrubbed) if scrubbed else {}
    registry = await load_registry_from_db(session) if scrubbed else None

    def _lifecycle_valid(row: ChainRow) -> bool:
        event = events.get(row.uuid)
        if event is None or not verify_event_signature(event, registry=registry):
            return False
        expected_type = "deletion" if row.lifecycle_state == "deleted" else "redaction"
        record_view = SimpleNamespace(
            uuid=row.uuid,
            workspace_id=row.workspace_id,
            record_hash=row.record_hash,
            prompt_sha256=row.prompt_sha256,
            content_sha256=content_sha[row.uuid],
        )
        return event_binds_record(event, record_view, expected_type)

    verdict = verify_chain_rows(rows, _lifecycle_valid)

    if not verdict.ok:
        broken = rows[verdict.first_break_index]
        await log_audit_event(
            session,
            workspace_id=workspace_id,
            user_id=auth.subject,
            action=_AUDIT_ACTION[verdict.reason],
            target_uuid=broken.uuid,
            details=_audit_details(verdict),
        )
        return {
            "ok": False,
            "records_checked": verdict.records_checked,
            "first_break_uuid": broken.uuid,
            "states": verdict.states,
            "chainState": ChainState.TAMPERED.value,
            "message": _message(verdict, broken.uuid, broken.lifecycle_state),
        }

    states = verdict.states
    records_checked = verdict.records_checked
    # A chain that is entirely active records has no scrubbed content to
    # distinguish; a chain containing redacted/deleted records is intact but
    # only "tamper-evident" in the general sense described in the README —
    # never claim more than that (PART 1 #8 / PART 5 #58).
    chain_state = (
        ChainState.FULLY_AVAILABLE.value
        if states["validly_redacted"] == 0 and states["validly_deleted"] == 0
        else ChainState.LOCALLY_TAMPER_EVIDENT.value
    )

    return {
        "ok": True,
        "records_checked": records_checked,
        "first_break_uuid": None,
        "states": states,
        "chainState": chain_state,
        "message": (
            f"Chain verified across {records_checked} record(s) — no tampering detected "
            f"({states['active']} active, {states['validly_redacted']} validly redacted, "
            f"{states['validly_deleted']} validly deleted)."
        ),
    }


@router.post("/aibom", dependencies=[Depends(require_non_solo), Depends(require_plan("plus"))])
async def export_aibom(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    auth: Annotated[AuthContext, Depends(get_current_auth_context)],
    workspace_id: str = Query(...),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
) -> dict:
    """Generate and return a signed AI Bill of Materials for the workspace.

    The response includes a summary (% AI-authored, per-model breakdown,
    disclosure coverage, chain verified) and a per-record entry list signed
    with HMAC-SHA256 so recipients can verify the document was not modified
    after generation.

    Plus/Max only.
    """
    ensure_workspace_scope(auth, workspace_id)

    from app.services.aibom_service import generate_aibom

    aibom = await generate_aibom(
        session=session,
        workspace_id=workspace_id,
        date_from=date_from,
        date_to=date_to,
    )

    await log_audit_event(
        session,
        workspace_id=workspace_id,
        user_id=auth.subject,
        action="aibom_export",
        details={
            "total_records": aibom["summary"]["total_records"],
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None,
        },
    )

    return aibom
