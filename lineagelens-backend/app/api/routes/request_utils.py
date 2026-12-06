"""Shared request utilities used by route modules."""
from __future__ import annotations
import uuid as uuid_pkg
from typing import TYPE_CHECKING
from fastapi import HTTPException, Request, status
from sqlalchemy import and_, select
from app.core.security import AuthContext, build_record_visibility_clause, get_verified_user_role
if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
def get_client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None
def parse_uuid_or_404(raw_id: str, detail: str = "Resource not found.") -> uuid_pkg.UUID:
    try:
        return uuid_pkg.UUID(raw_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
async def assert_record_exists(session: "AsyncSession", record_uuid: str, workspace_id: str, access_filters: list[object] | None = None,) -> None:
    from app.db.models import ProvenanceRecord
    parsed_uuid = parse_uuid_or_404(record_uuid, "Provenance record not found for this workspace.")
    result = await session.execute(select(ProvenanceRecord.uuid).where(and_(ProvenanceRecord.uuid == parsed_uuid, ProvenanceRecord.workspace_id == workspace_id, *([] if access_filters is None else access_filters),)))
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provenance record not found for this workspace.")
async def assert_record_visible(session: "AsyncSession", auth: AuthContext, record_uuid: str) -> None:
    from app.db.models import ProvenanceRecord
    role = await get_verified_user_role(session, auth)
    access_clause = build_record_visibility_clause(ProvenanceRecord.uuid, workspace_id=auth.workspace_id, user_id=auth.subject, is_admin=role == "admin",)
    await assert_record_exists(session, record_uuid, auth.workspace_id, [access_clause])
async def require_owner_or_admin(session: "AsyncSession", auth: AuthContext, owner_id: str, detail: str) -> None:
    from app.db.models import UserAccount
    try:
        user_uuid = uuid_pkg.UUID(auth.subject)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token subject.")
    current_role = await session.scalar(select(UserAccount.role).where(UserAccount.id == user_uuid)) or "member"
    if owner_id != auth.subject and current_role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
