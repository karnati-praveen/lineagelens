from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import log_audit_event
from app.core.config import Settings
from app.core.mode_guard import require_non_solo
from app.core.security import (
    AuthContext,
    build_record_visibility_clause,
    ensure_workspace_scope,
    get_current_auth_context,
    get_verified_user_role,
)
from app.db.models import ProvenanceRecord, ProvenanceTag
from app.db.session import get_db_session
from app.db.sql_helpers import dashless, uuid_key
from app.schemas.provenance import SearchRequest, SearchResponse, SearchResultItem
from app.services.provenance_service import search_provenance_records, serialize_provenance_records
from app.services.risk_service import RISK_LEVEL_FLOORS


router = APIRouter(tags=["search"])

_VALID_REVIEW_STATUSES = {"unreviewed", "pending", "reviewed"}


@router.post("/search", dependencies=[Depends(require_non_solo)])
async def search_provenance(
    payload: SearchRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    auth: Annotated[AuthContext, Depends(get_current_auth_context)],
) -> SearchResponse:
    ensure_workspace_scope(auth, payload.workspace_id)

    if payload.review_status is not None and payload.review_status not in _VALID_REVIEW_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"reviewStatus must be one of {sorted(_VALID_REVIEW_STATUSES)}",
        )

    settings: Settings = request.app.state.settings
    role = await get_verified_user_role(session, auth)
    access_clause = build_record_visibility_clause(
        ProvenanceRecord.uuid,
        workspace_id=auth.workspace_id,
        user_id=auth.subject,
        is_admin=role == "admin",
    )

    await log_audit_event(
        session,
        workspace_id=auth.workspace_id,
        user_id=auth.subject,
        action="search.execute",
        details={"query": payload.query or payload.keywords or "", "offset": payload.offset},
    )
    await session.commit()

    rows, warnings, total, next_cursor = await search_provenance_records(
        session=session,
        search=payload,
        workspace_id=auth.workspace_id,
        settings=settings,
        access_filters=[access_clause],
    )

    serialized_records = await serialize_provenance_records(
        session,
        [record for record, _ in rows],
        scores=[score for _, score in rows],
    )
    items: list[SearchResultItem] = []
    for (record, score), serialized in zip(rows, serialized_records):
        timestamp_iso = serialized.get("timestampIso") or record.timestamp_iso.isoformat()
        file_path = serialized.get("filePath") or record.file_path
        model_name = serialized.get("modelName") or record.model_name
        snippet = (
            serialized.get("insertedCode")
            or serialized.get("normalizedEvent", {}).get("diff", {}).get("insertedText")
            or record.inserted_code
            or ""
        )[:700]
        items.append(
            SearchResultItem(
                uuid=str(serialized.get("uuid") or record.uuid),
                score=serialized.get("score", score),
                model=model_name,
                timestampIso=timestamp_iso,
                filePath=file_path,
                snippet=snippet,
                record=serialized,
            )
        )

    effective_limit = payload.top_k or payload.limit or settings.search_default_limit

    return SearchResponse(
        results=items,
        count=len(items),
        total=total,
        offset=payload.offset,
        limit=effective_limit,
        has_more=(total is not None and (payload.offset + len(items)) < total),
        next_cursor=next_cursor,
        warnings=warnings,
    )


@router.get("/search/facets", dependencies=[Depends(require_non_solo)])
async def get_search_facets(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    auth: Annotated[AuthContext, Depends(get_current_auth_context)],
) -> dict:
    """Return aggregated facet counts for filter UI: models, risk levels, file extensions, capture status."""
    ensure_workspace_scope(auth, auth.workspace_id)
    role = await get_verified_user_role(session, auth)
    access_clause = build_record_visibility_clause(
        ProvenanceRecord.uuid,
        workspace_id=auth.workspace_id,
        user_id=auth.subject,
        is_admin=role == "admin",
    )
    ws = and_(ProvenanceRecord.workspace_id == auth.workspace_id, access_clause)

    # Model name facets (top 20)
    model_rows = await session.execute(
        select(ProvenanceRecord.model_name, func.count(ProvenanceRecord.id).label("cnt"))
        .where(ws, ProvenanceRecord.model_name.isnot(None))
        .group_by(ProvenanceRecord.model_name)
        .order_by(func.count(ProvenanceRecord.id).desc())
        .limit(20)
    )
    model_facets = [{"value": r.model_name, "count": r.cnt} for r in model_rows]

    # Risk level facets (bucketed from risk_score)
    risk_rows = await session.execute(
        select(
            case(
                (ProvenanceRecord.risk_score.is_(None), "unknown"),
                *[(ProvenanceRecord.risk_score >= floor, level) for level, floor in RISK_LEVEL_FLOORS[:-1]],
                else_=RISK_LEVEL_FLOORS[-1][0],
            ).label("risk_level"),
            func.count(ProvenanceRecord.id).label("cnt"),
        )
        .where(ws)
        .group_by("risk_level")
        .order_by(func.count(ProvenanceRecord.id).desc())
    )
    risk_facets = [{"value": r.risk_level, "count": r.cnt} for r in risk_rows]

    # Capture status facets
    capture_rows = await session.execute(
        select(
            case(
                (ProvenanceRecord.prompt_messages.isnot(None), "captured"),
                else_="uncaptured",
            ).label("capture_status"),
            func.count(ProvenanceRecord.id).label("cnt"),
        )
        .where(ws)
        .group_by("capture_status")
    )
    capture_facets = [{"value": r.capture_status, "count": r.cnt} for r in capture_rows]

    # File extension: fetch grouped file paths and process in Python to avoid DB-specific regex
    fp_rows = await session.execute(
        select(ProvenanceRecord.file_path, func.count(ProvenanceRecord.id).label("cnt"))
        .where(ws)
        .group_by(ProvenanceRecord.file_path)
        .limit(2000)
    )
    ext_counts: dict[str, int] = {}
    for row in fp_rows:
        if row.file_path and "." in row.file_path:
            base = row.file_path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            if "." in base:
                ext = "." + base.rsplit(".", 1)[-1].lower()
                ext_counts[ext] = ext_counts.get(ext, 0) + row.cnt
    ext_facets = sorted(
        [{"value": k, "count": v} for k, v in ext_counts.items()],
        key=lambda x: -x["count"],
    )[:20]

    # ai_category facet — count records per ai-category:* tag, restricted by access clause
    cat_rows = await session.execute(
        select(ProvenanceTag.tag, func.count(ProvenanceTag.id).label("cnt"))
        .join(
            ProvenanceRecord,
            and_(
                uuid_key(ProvenanceRecord.uuid) == dashless(ProvenanceTag.record_uuid),
                ws,
            ),
        )
        .where(
            ProvenanceTag.workspace_id == auth.workspace_id,
            ProvenanceTag.tag.like("ai-category:%"),
        )
        .group_by(ProvenanceTag.tag)
        .order_by(func.count(ProvenanceTag.id).desc())
    )
    ai_category_facets = [
        {"value": r.tag[len("ai-category:"):], "count": r.cnt}
        for r in cat_rows
    ]

    return {
        "model_name": model_facets,
        "risk_level": risk_facets,
        "capture_status": capture_facets,
        "file_extension": ext_facets,
        "ai_category": ai_category_facets,
    }


def _escape_like(value: str) -> str:
    """Escape user input for use inside a LIKE pattern (backslash is the escape char)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/search/suggest", dependencies=[Depends(require_non_solo)])
async def get_search_suggestions(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    auth: Annotated[AuthContext, Depends(get_current_auth_context)],
    q: str = Query(min_length=1, max_length=200),
    limit: int = Query(default=10, ge=1, le=50),
) -> dict:
    """Prefix/substring autocomplete over indexed file paths and model names.

    Powers omnibox-style find-as-you-type UX without running a full search.
    Both the query and the limit are bounded; LIKE wildcards in `q` are
    escaped so users can search literal `%`/`_` characters.
    """
    ensure_workspace_scope(auth, auth.workspace_id)
    role = await get_verified_user_role(session, auth)
    access_clause = build_record_visibility_clause(
        ProvenanceRecord.uuid,
        workspace_id=auth.workspace_id,
        user_id=auth.subject,
        is_admin=role == "admin",
    )
    ws = and_(ProvenanceRecord.workspace_id == auth.workspace_id, access_clause)
    pattern = f"%{_escape_like(q)}%"

    fp_rows = await session.execute(
        select(ProvenanceRecord.file_path, func.count(ProvenanceRecord.id).label("cnt"))
        .where(ws, ProvenanceRecord.file_path.isnot(None), ProvenanceRecord.file_path.like(pattern, escape="\\"))
        .group_by(ProvenanceRecord.file_path)
        .order_by(func.count(ProvenanceRecord.id).desc())
        .limit(limit)
    )
    model_rows = await session.execute(
        select(ProvenanceRecord.model_name, func.count(ProvenanceRecord.id).label("cnt"))
        .where(ws, ProvenanceRecord.model_name.isnot(None), ProvenanceRecord.model_name.like(pattern, escape="\\"))
        .group_by(ProvenanceRecord.model_name)
        .order_by(func.count(ProvenanceRecord.id).desc())
        .limit(limit)
    )

    return {
        "query": q,
        "file_paths": [{"value": r.file_path, "count": r.cnt} for r in fp_rows],
        "models": [{"value": r.model_name, "count": r.cnt} for r in model_rows],
    }
