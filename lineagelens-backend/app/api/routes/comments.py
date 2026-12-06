from __future__ import annotations
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.routes.request_utils import assert_record_visible, get_client_ip, parse_uuid_or_404, require_owner_or_admin
from app.core.audit import log_audit_event
from app.core.security import AuthContext, ensure_workspace_scope, get_current_auth_context, require_role
from app.db.models import ProvenanceComment
from app.db.session import get_db_session
router = APIRouter(tags=["comments"])
class AddCommentRequest(BaseModel):
    body: str = Field(..., min_length=1, max_length=10000)
    workspace_id: str | None = Field(default=None, alias="workspaceId")
    model_config = ConfigDict(populate_by_name=True, extra="allow")
@router.post("/provenance/{record_uuid}/comments", status_code=status.HTTP_201_CREATED)
async def add_comment(record_uuid: str, payload: AddCommentRequest, request: Request, session: Annotated[AsyncSession, Depends(get_db_session)], auth: Annotated[AuthContext, Depends(require_role("admin", "member", "reviewer"))],) -> dict:
    if payload.workspace_id:
        ensure_workspace_scope(auth, payload.workspace_id)
    await assert_record_visible(session, auth, record_uuid)
    comment = ProvenanceComment(workspace_id=auth.workspace_id, record_uuid=record_uuid, user_id=auth.subject, body=payload.body.strip())
    session.add(comment)
    await log_audit_event(session, workspace_id=auth.workspace_id, user_id=auth.subject, action="comment.add", target_uuid=record_uuid, details={"body_length": len(payload.body)}, ip_address=get_client_ip(request))
    await session.commit()
    await session.refresh(comment)
    return {"id": str(comment.id), "record_uuid": comment.record_uuid, "user_id": comment.user_id, "body": comment.body, "created_at": comment.created_at.isoformat(), "updated_at": comment.updated_at.isoformat()}
@router.get("/provenance/{record_uuid}/comments")
async def list_comments(record_uuid: str, session: Annotated[AsyncSession, Depends(get_db_session)], auth: Annotated[AuthContext, Depends(get_current_auth_context)],) -> dict:
    await assert_record_visible(session, auth, record_uuid)
    comments = (await session.execute(select(ProvenanceComment).where(and_(ProvenanceComment.workspace_id == auth.workspace_id, ProvenanceComment.record_uuid == record_uuid)).order_by(ProvenanceComment.created_at))).scalars().all()
    return {"record_uuid": record_uuid, "comments": [{"id": str(c.id), "user_id": c.user_id, "body": c.body, "created_at": c.created_at.isoformat(), "updated_at": c.updated_at.isoformat()} for c in comments], "total": len(comments),}
@router.delete("/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_comment(comment_id: str, request: Request, session: Annotated[AsyncSession, Depends(get_db_session)], auth: Annotated[AuthContext, Depends(get_current_auth_context)],) -> None:
    parsed_id = parse_uuid_or_404(comment_id, "Comment not found.")
    comment = await session.scalar(select(ProvenanceComment).where(and_(ProvenanceComment.id == parsed_id, ProvenanceComment.workspace_id == auth.workspace_id)))
    if comment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found.")
    await require_owner_or_admin(session, auth, comment.user_id, "You can only delete your own comments.")
    record_uuid = comment.record_uuid
    await session.delete(comment)
    await log_audit_event(session, workspace_id=auth.workspace_id, user_id=auth.subject, action="comment.delete", target_uuid=record_uuid, details={"comment_id": comment_id}, ip_address=get_client_ip(request))
    await session.commit()
