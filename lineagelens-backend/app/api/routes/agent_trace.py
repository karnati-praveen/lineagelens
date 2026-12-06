"""Agent Trace import — POST /import/agent-trace."""
from __future__ import annotations
import json
import logging
import re
import uuid as uuid_module
from datetime import UTC, datetime
from typing import Annotated
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.security import AuthContext, get_current_auth_context, require_role
from app.db.models import ProvenanceRecord
from app.db.session import get_db_session
from app.schemas.agent_trace import AgentTraceDocument, SPEC_VERSION
from app.services.agent_trace_service import agent_trace_to_provenance_payload, compute_import_hash
logger = logging.getLogger(__name__)
router = APIRouter(tags=["agent-trace"])
_MAX_IMPORT_BYTES = 50 * 1024 * 1024
_MAX_IMPORT_LINES = 50_000
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
def _record_uuid_for(doc_id: str, file_idx: int, conv_idx: int) -> str:
    """Stable UUID for a (document, file, conversation) triple."""
    if file_idx == 0 and conv_idx == 0:
        return doc_id
    return str(uuid_module.uuid5(uuid_module.NAMESPACE_OID, f"{doc_id}|{file_idx}|{conv_idx}",))
@router.post("/import/agent-trace", status_code=status.HTTP_200_OK, dependencies=[Depends(require_role("admin"))],)
async def import_agent_trace(file: Annotated[UploadFile, File(description="JSONL file with Agent Trace documents")], session: Annotated[AsyncSession, Depends(get_db_session)], auth: Annotated[AuthContext, Depends(get_current_auth_context)],) -> dict:
    """Import Agent Trace documents from a JSONL file into this workspace."""
    raw = await file.read(_MAX_IMPORT_BYTES + 1)
    if len(raw) > _MAX_IMPORT_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=f"File exceeds the {_MAX_IMPORT_BYTES // (1024 * 1024)} MB limit.",)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="File must be UTF-8 encoded.")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) > _MAX_IMPORT_LINES:
        raise HTTPException(status_code=400, detail=f"File contains more than {_MAX_IMPORT_LINES:,} records. Split it into smaller batches.",)
    existing_stmt = select(ProvenanceRecord.uuid).where(ProvenanceRecord.workspace_id == auth.workspace_id)
    existing_result = await session.execute(existing_stmt)
    existing_uuids: set[str] = {str(row) for row in existing_result.scalars()}
    imported = 0
    skipped = 0
    errors: list[dict] = []
    prev_import_hash: str | None = None
    now_utc = datetime.now(tz=UTC)
    for line_num, line in enumerate(lines, start=1):
        try:
            raw_obj = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append({"line": line_num, "error": f"JSON parse error: {exc}"})
            continue
        spec_ver = raw_obj.get("version", "")
        legacy_ver = raw_obj.get("schemaVersion") or raw_obj.get("schema_version", "")
        if spec_ver:
            if not _SEMVER_RE.match(str(spec_ver)):
                errors.append({"line": line_num, "error": f"Invalid spec version '{spec_ver}'; expected semver like '{SPEC_VERSION}'.",})
                continue
        elif legacy_ver:
            errors.append({"line": line_num, "error": (f"Legacy LineageLens format (schemaVersion='{legacy_ver}') is no longer supported. " "Re-export with GET /export/agent-trace to get the cursor/agent-trace 0.1.0 format."),})
            continue
        try:
            doc = AgentTraceDocument.model_validate(raw_obj)
        except ValidationError as exc:
            errors.append({"line": line_num, "error": f"Validation error: {exc.error_count()} field(s) invalid",})
            continue
        for fi, afile in enumerate(doc.files):
            for ci, conv in enumerate(afile.conversations):
                rec_uuid_str = _record_uuid_for(doc.id, fi, ci)
                if rec_uuid_str in existing_uuids:
                    skipped += 1
                    continue
                try:
                    ts = datetime.fromisoformat(doc.timestamp.replace("Z", "+00:00"))
                except (ValueError, AttributeError):
                    ts = now_utc
                try:
                    record_uuid = uuid_module.UUID(rec_uuid_str)
                except ValueError:
                    errors.append({"line": line_num, "error": f"Invalid UUID '{rec_uuid_str}' for file[{fi}] conv[{ci}]",})
                    continue
                narrow = AgentTraceDocument(version=doc.version, id=rec_uuid_str, timestamp=doc.timestamp, vcs=doc.vcs, tool=doc.tool, files=[afile], metadata=doc.metadata,)
                from app.schemas.agent_trace import AgentTraceFile as _ATF
                narrow_file = _ATF(path=afile.path, conversations=[conv])
                narrow = AgentTraceDocument(version=doc.version, id=rec_uuid_str, timestamp=doc.timestamp, vcs=doc.vcs, tool=doc.tool, files=[narrow_file], metadata=doc.metadata,)
                provenance_payload = agent_trace_to_provenance_payload(narrow, auth.workspace_id, now_utc.isoformat())
                _prompt_sha256, record_hash = compute_import_hash(narrow, prev_hash=prev_import_hash)
                contributor = conv.contributor
                model_name = contributor.model_id if contributor else None
                ll_meta = doc.metadata or {}
                inserted_code = ll_meta.get("lineagelens.insertedCodePreview") or "[imported]"
                is_redacted = "lineagelens.insertedCodePreview" not in ll_meta
                record = ProvenanceRecord(uuid=record_uuid, workspace_id=auth.workspace_id, file_path=afile.path, timestamp_iso=ts, inserted_code=inserted_code, model_name=model_name, is_redacted=is_redacted, provenance_payload=provenance_payload, record_hash=record_hash, prev_hash=prev_import_hash,)
                prev_import_hash = record_hash
                session.add(record)
                existing_uuids.add(rec_uuid_str)
                imported += 1
                if imported % 500 == 0:
                    await session.flush()
    await session.commit()
    logger.info("AGENT_TRACE_IMPORT workspace=%s imported=%d skipped=%d errors=%d", auth.workspace_id, imported, skipped, len(errors),)
    return {"imported": imported, "skipped": skipped, "errors": errors[:50], "totalLines": len(lines), "workspaceId": auth.workspace_id,}
