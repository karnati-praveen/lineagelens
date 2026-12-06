from __future__ import annotations
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.routes.request_utils import assert_record_visible, get_client_ip
from app.core.audit import log_audit_event
from app.core.security import AuthContext, ensure_workspace_scope, get_current_auth_context, require_role
from app.db.models import ProvenanceTag
from app.db.session import get_db_session
router = APIRouter(tags=["tags"])
class AddTagsRequest(BaseModel):
    tags: list[Annotated[str, Field(max_length=128)]] = Field(..., min_length=1, max_length=50)
    workspace_id: str | None = Field(default=None, alias="workspaceId")
    model_config = ConfigDict(populate_by_name=True, extra="allow")
@router.post("/provenance/{record_uuid}/tags", status_code=status.HTTP_201_CREATED)
async def add_tags(record_uuid: str, payload: AddTagsRequest, request: Request, session: Annotated[AsyncSession, Depends(get_db_session)], auth: Annotated[AuthContext, Depends(require_role("admin", "member", "reviewer"))],) -> dict:
    if payload.workspace_id:
        ensure_workspace_scope(auth, payload.workspace_id)
    await assert_record_visible(session, auth, record_uuid)
    added: list[str] = []
    for raw_tag in payload.tags:
        tag_val = raw_tag.strip().lower()
        if not tag_val:
            continue
        exists = await session.scalar(select(ProvenanceTag.id).where(and_(ProvenanceTag.workspace_id == auth.workspace_id, ProvenanceTag.record_uuid == record_uuid, ProvenanceTag.tag == tag_val)))
        if exists is None:
            session.add(ProvenanceTag(workspace_id=auth.workspace_id, record_uuid=record_uuid, tag=tag_val, created_by=auth.subject))
            added.append(tag_val)
    if added:
        await log_audit_event(session, workspace_id=auth.workspace_id, user_id=auth.subject, action="tag.add", target_uuid=record_uuid, details={"tags": added}, ip_address=get_client_ip(request))
    await session.commit()
    return {"record_uuid": record_uuid, "added": added}
@router.delete("/provenance/{record_uuid}/tags/{tag}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def remove_tag(record_uuid: str, tag: str, request: Request, session: Annotated[AsyncSession, Depends(get_db_session)], auth: Annotated[AuthContext, Depends(require_role("admin", "member", "reviewer"))],) -> None:
    await assert_record_visible(session, auth, record_uuid)
    tag_val = tag.strip().lower()
    existing = await session.scalar(select(ProvenanceTag).where(and_(ProvenanceTag.workspace_id == auth.workspace_id, ProvenanceTag.record_uuid == record_uuid, ProvenanceTag.tag == tag_val)))
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Tag '{tag_val}' not found on this record.")
    await session.delete(existing)
    await log_audit_event(session, workspace_id=auth.workspace_id, user_id=auth.subject, action="tag.remove", target_uuid=record_uuid, details={"tag": tag_val}, ip_address=get_client_ip(request))
    await session.commit()
@router.get("/provenance/{record_uuid}/tags")
async def list_record_tags(record_uuid: str, session: Annotated[AsyncSession, Depends(get_db_session)], auth: Annotated[AuthContext, Depends(get_current_auth_context)],) -> dict:
    await assert_record_visible(session, auth, record_uuid)
    rows = (await session.execute(select(ProvenanceTag).where(and_(ProvenanceTag.workspace_id == auth.workspace_id, ProvenanceTag.record_uuid == record_uuid)).order_by(ProvenanceTag.tag))).scalars().all()
    return {"record_uuid": record_uuid, "tags": [{"tag": t.tag, "created_by": t.created_by, "created_at": t.created_at.isoformat()} for t in rows]}
@router.get("/tags")
async def list_workspace_tags(session: Annotated[AsyncSession, Depends(get_db_session)], auth: Annotated[AuthContext, Depends(get_current_auth_context)],) -> dict:
    rows = (await session.execute(select(ProvenanceTag.tag, func.count(ProvenanceTag.id).label("count")).where(ProvenanceTag.workspace_id == auth.workspace_id).group_by(ProvenanceTag.tag).order_by(desc("count"), ProvenanceTag.tag))).all()
    return {"tags": [{"tag": r.tag, "count": r.count} for r in rows], "total": len(rows)}
