from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid as uuid_pkg
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.core.audit import log_audit_event
from app.db.models import ProvenanceRecord, RecallCampaign
from app.services.record_crypto import reveal_records

logger = logging.getLogger(__name__)

# Cap on descendants returned per blast-radius query. Hitting the cap means the
# graph was reachable and queried but the result was truncated — that must be
# reported as blast_radius_partial, never silently folded into "checked" as if
# the full descendant set were returned (PART 5 #58).
_MAX_BLAST_RADIUS_RESULTS = 5000


@dataclass
class BlastRadiusResult:
    """Descendant set plus an explicit coverage state (PART 2 #14).

    A missing Neo4j must not look like "zero descendants". coverage_status:
      checked                — graph was queried and returned descendants.
      checked_empty          — graph was queried; there genuinely are none.
      blast_radius_partial   — graph was queried but the result was truncated
                               at _MAX_BLAST_RADIUS_RESULTS; more may exist.
      unavailable            — no graph configured; descendants were NOT checked.
      failed                 — the graph query errored; descendants are unknown.
    """
    descendant_uuids: list[str]
    coverage_status: str
    sources_checked: list[str] = field(default_factory=list)
    graph_checkpoint: str | None = None
    limitations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "descendantUuids": self.descendant_uuids,
            "coverageStatus": self.coverage_status,
            "sourcesChecked": self.sources_checked,
            "graphCheckpoint": self.graph_checkpoint,
            "limitations": self.limitations,
        }


def compute_member_digest(member_uuids: list[str]) -> str:
    """Stable SHA-256 over the sorted frozen membership set."""
    canonical = json.dumps(sorted(member_uuids), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def find_affected_records(
    session: AsyncSession,
    workspace_id: str,
    *,
    model: str | None = None,
    model_version: str | None = None,
    prompt_pattern_regex: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    record_uuid: str | None = None,
    limit: int = 1000,
) -> list[ProvenanceRecord]:
    """Return provenance records matching the given criteria, workspace-scoped.

    All DB filters are parameterized. prompt_pattern_regex is applied in Python
    after the DB fetch to avoid dialect-specific regex SQL.
    """
    filters: list[Any] = [ProvenanceRecord.workspace_id == workspace_id]

    if record_uuid is not None:
        try:
            parsed = uuid_pkg.UUID(record_uuid)
        except ValueError:
            return []
        filters.append(ProvenanceRecord.uuid == parsed)

    if model is not None and model.strip():
        from sqlalchemy import func
        clean = model.strip().lower().replace("%", "").replace("_", "").replace("\\", "")
        if clean:
            filters.append(
                func.lower(func.coalesce(ProvenanceRecord.model_name, "")).like(f"%{clean}%")
            )

    if model_version is not None and model_version.strip():
        from sqlalchemy import func
        clean = model_version.strip().lower().replace("%", "").replace("_", "").replace("\\", "")
        if clean:
            filters.append(
                func.lower(func.coalesce(ProvenanceRecord.model_name, "")).like(f"%{clean}%")
            )

    if date_from is not None:
        filters.append(ProvenanceRecord.timestamp_iso >= date_from)

    if date_to is not None:
        filters.append(ProvenanceRecord.timestamp_iso <= date_to)

    stmt = (
        select(ProvenanceRecord)
        .options(defer(ProvenanceRecord.embedding_vector))
        .where(and_(*filters))
        .order_by(ProvenanceRecord.timestamp_iso.desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    records = list(result.scalars().all())

    if prompt_pattern_regex:
        try:
            compiled = re.compile(prompt_pattern_regex, re.IGNORECASE)
        except re.error:
            return []
        if records:
            # Prompts are stored encrypted at rest; decrypt only the bounded,
            # SQL-narrowed candidate set in memory via one batched key lookup.
            revealed_map = await reveal_records(session, records)
            matched: list[ProvenanceRecord] = []
            for r in records:
                rev = revealed_map.get(str(r.uuid))
                prompt_val = rev.prompt_messages if (rev is not None and rev.available) else None
                if prompt_val is not None and compiled.search(str(prompt_val)):
                    matched.append(r)
            records = matched

    return records


async def compute_blast_radius(
    neo4j_service: Any | None,
    record_uuids: list[str],
    workspace_id: str,
    session: AsyncSession | None = None,
    use_sql_fallback: bool = False,
) -> BlastRadiusResult:
    """Return descendant record UUIDs (via EVOLVED_FROM lineage) with coverage.

    PART 2 #14 & #26: never collapse "graph unavailable" or "query failed" into an
    empty descendant list that reads as "zero descendants". The coverage_status
    distinguishes checked / checked_empty / unavailable / failed.
    When neo4j_service is None and use_sql_fallback is True (with session provided),
    executes an honest SQL canonical graph fallback matching block lineage and
    chronological file evolution.
    """
    checkpoint = datetime.now(UTC).isoformat()
    if neo4j_service is None:
        if not use_sql_fallback or session is None:
            return BlastRadiusResult(
                descendant_uuids=[],
                coverage_status="unavailable",
                sources_checked=[],
                limitations=["neo4j_disabled — descendant lineage was not checked"],
            )
        # SQL canonical graph fallback
        if not record_uuids:
            return BlastRadiusResult(
                descendant_uuids=[],
                coverage_status="checked_empty",
                sources_checked=["sql_canonical"],
                graph_checkpoint=checkpoint,
            )
        parsed_uuids = []
        for u in record_uuids:
            try:
                parsed_uuids.append(uuid_pkg.UUID(str(u)))
            except (ValueError, AttributeError):
                pass
        if not parsed_uuids:
            return BlastRadiusResult(
                descendant_uuids=[],
                coverage_status="checked_empty",
                sources_checked=["sql_canonical"],
                graph_checkpoint=checkpoint,
            )

        seed_stmt = select(
            ProvenanceRecord.uuid,
            ProvenanceRecord.lineage_node_id,
            ProvenanceRecord.file_path,
            ProvenanceRecord.timestamp_iso,
        ).where(
            ProvenanceRecord.workspace_id == workspace_id,
            ProvenanceRecord.uuid.in_(parsed_uuids),
        )
        seed_rows = (await session.execute(seed_stmt)).all()
        if not seed_rows:
            return BlastRadiusResult(
                descendant_uuids=[],
                coverage_status="checked_empty",
                sources_checked=["sql_canonical"],
                graph_checkpoint=checkpoint,
            )

        seed_id_set = {str(r.uuid) for r in seed_rows}
        lineage_node_ids = {r.lineage_node_id for r in seed_rows if r.lineage_node_id}
        file_time_conditions = []
        for r in seed_rows:
            if r.file_path and r.timestamp_iso:
                file_time_conditions.append(
                    and_(
                        ProvenanceRecord.file_path == r.file_path,
                        ProvenanceRecord.timestamp_iso > r.timestamp_iso,
                    )
                )

        or_clauses = []
        if lineage_node_ids:
            or_clauses.append(ProvenanceRecord.lineage_node_id.in_(lineage_node_ids))
        if file_time_conditions:
            or_clauses.extend(file_time_conditions)

        if not or_clauses:
            return BlastRadiusResult(
                descendant_uuids=[],
                coverage_status="checked_empty",
                sources_checked=["sql_canonical"],
                graph_checkpoint=checkpoint,
            )

        desc_stmt = (
            select(ProvenanceRecord.uuid)
            .where(
                ProvenanceRecord.workspace_id == workspace_id,
                ProvenanceRecord.uuid.notin_(parsed_uuids),
                or_(*or_clauses),
            )
            .order_by(ProvenanceRecord.timestamp_iso.asc())
            .limit(_MAX_BLAST_RADIUS_RESULTS + 1)
        )
        desc_rows = (await session.execute(desc_stmt)).scalars().all()
        descendants = [str(uid) for uid in desc_rows if str(uid) not in seed_id_set]

        truncated = len(descendants) > _MAX_BLAST_RADIUS_RESULTS
        if truncated:
            descendants = descendants[:_MAX_BLAST_RADIUS_RESULTS]

        coverage_status = (
            "blast_radius_partial"
            if truncated
            else ("checked" if descendants else "checked_empty")
        )

        return BlastRadiusResult(
            descendant_uuids=descendants,
            coverage_status=coverage_status,
            sources_checked=["sql_canonical"],
            graph_checkpoint=checkpoint,
            limitations=(
                ["sql_graph_fallback: neo4j_disabled, computed lineage via canonical SQL store"]
                + ([f"result truncated at {_MAX_BLAST_RADIUS_RESULTS} descendants"] if truncated else [])
            ),
        )

    if not record_uuids:
        return BlastRadiusResult(
            descendant_uuids=[],
            coverage_status="checked_empty",
            sources_checked=["neo4j"],
            graph_checkpoint=checkpoint,
        )

    query = """
    MATCH (seed:ProvenanceBlockVersion)
    WHERE seed.versionId IN $seedIds
    MATCH (desc:ProvenanceBlockVersion)-[:EVOLVED_FROM*1..]->(seed)
    WHERE desc.workspaceId = $workspaceId
      AND NOT desc.versionId IN $seedIds
    RETURN DISTINCT desc.versionId AS versionId
    LIMIT $limit
    """
    try:
        async with neo4j_service._driver.session(database=neo4j_service._database) as neo_session:
            result = await neo_session.run(
                query,
                {
                    "seedIds": list(record_uuids),
                    "workspaceId": workspace_id,
                    # Ask for one more than the cap so a full page can be told
                    # apart from a truncated one.
                    "limit": _MAX_BLAST_RADIUS_RESULTS + 1,
                },
            )
            rows = await result.data()
        descendants = [r["versionId"] for r in rows if r.get("versionId")]
        truncated = len(descendants) > _MAX_BLAST_RADIUS_RESULTS
        if truncated:
            descendants = descendants[:_MAX_BLAST_RADIUS_RESULTS]
        if truncated:
            coverage_status = "blast_radius_partial"
        elif descendants:
            coverage_status = "checked"
        else:
            coverage_status = "checked_empty"
        return BlastRadiusResult(
            descendant_uuids=descendants,
            coverage_status=coverage_status,
            sources_checked=["neo4j"],
            graph_checkpoint=checkpoint,
            limitations=(
                [f"result truncated at {_MAX_BLAST_RADIUS_RESULTS} descendants"]
                if truncated else []
            ),
        )
    except Exception as exc:
        logger.error(f"Neo4j compute_blast_radius failed: {exc}. Falling back to SQL graph.")
        # Fallback to SQL Canonical Graph on failure
        return await compute_blast_radius(
            neo4j_service=None,
            record_uuids=record_uuids,
            workspace_id=workspace_id,
            session=session,
            use_sql_fallback=True
        )


async def open_recall(
    session: AsyncSession,
    workspace_id: str,
    created_by: str,
    criteria_json: dict,
    matched_count: int,
    *,
    member_uuids: list[str] | None = None,
    blast: BlastRadiusResult | None = None,
    criteria_version: str = "1",
) -> RecallCampaign:
    """Open a recall campaign, freezing a signed membership snapshot (PART 2 #13)."""
    members = list(member_uuids or [])
    member_digest = compute_member_digest(members) if members else None

    # Sign the frozen digest so the membership cannot be silently re-scoped later.
    member_signature: str | None = None
    member_public_key_id: str | None = None
    if member_digest is not None:
        try:
            from app.core.attestation import sign_detached
            member_signature, member_public_key_id = sign_detached(member_digest.encode())
        except Exception:  # signing is best-effort; digest still freezes the set
            member_signature = None

    campaign = RecallCampaign(
        workspace_id=workspace_id,
        created_by=created_by,
        criteria_json=criteria_json,
        status="open",
        matched_count=matched_count,
        criteria_version=criteria_version,
        member_uuids=members,
        member_digest=member_digest,
        member_signature=member_signature,
        member_public_key_id=member_public_key_id,
        blast_uuids=list(blast.descendant_uuids) if blast else [],
        blast_coverage_status=blast.coverage_status if blast else None,
        graph_checkpoint=blast.graph_checkpoint if blast else None,
    )
    session.add(campaign)
    await session.flush()
    await log_audit_event(
        session,
        workspace_id=workspace_id,
        user_id=created_by,
        action="recall.open",
        target_uuid=str(campaign.id),
        details={
            "matched_count": matched_count,
            "member_digest": member_digest,
            "blast_coverage": campaign.blast_coverage_status,
            "criteria": criteria_json,
        },
    )
    await session.commit()
    await session.refresh(campaign)
    try:
        from app.services.insights_service import invalidate_insights_cache
        invalidate_insights_cache(workspace_id)
    except Exception:
        pass
    return campaign


async def _flag_records(
    session: AsyncSession,
    workspace_id: str,
    user_id: str,
    record_uuids: list[str],
    campaign_id: int,
) -> int:
    """Set quarantine_status=flagged on matching records. Returns affected count."""
    if not record_uuids:
        return 0

    parsed_uuids: list[uuid_pkg.UUID] = []
    for uid in record_uuids:
        try:
            parsed_uuids.append(uuid_pkg.UUID(uid))
        except ValueError:
            continue

    if not parsed_uuids:
        return 0

    stmt = (
        update(ProvenanceRecord)
        .where(
            ProvenanceRecord.workspace_id == workspace_id,
            ProvenanceRecord.uuid.in_(parsed_uuids),
        )
        .values(
            quarantine_status="flagged",
            quarantine_recall_id=campaign_id,
        )
    )
    result = await session.execute(stmt)
    await log_audit_event(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        action="recall.flag",
        target_uuid=str(campaign_id),
        details={"flagged_count": result.rowcount},
    )
    return result.rowcount


async def quarantine_records(
    session: AsyncSession,
    workspace_id: str,
    user_id: str,
    campaign_id: int,
    record_uuids: list[str],
    blast_uuids: list[str],
) -> int:
    """Set quarantine_status=quarantined for all matched + blast-radius records."""
    all_uuids = list(dict.fromkeys(record_uuids + blast_uuids))
    if not all_uuids:
        return 0

    parsed: list[uuid_pkg.UUID] = []
    for uid in all_uuids:
        try:
            parsed.append(uuid_pkg.UUID(uid))
        except ValueError:
            continue

    if not parsed:
        return 0

    now = datetime.now(UTC)
    stmt = (
        update(ProvenanceRecord)
        .where(
            ProvenanceRecord.workspace_id == workspace_id,
            ProvenanceRecord.uuid.in_(parsed),
        )
        .values(
            quarantine_status="quarantined",
            quarantine_recall_id=campaign_id,
            quarantined_at=now,
        )
    )
    result = await session.execute(stmt)
    await log_audit_event(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        action="recall.quarantine",
        target_uuid=str(campaign_id),
        details={
            "quarantined_count": result.rowcount,
            "blast_count": len(blast_uuids),
        },
    )
    await session.commit()
    try:
        from app.services.insights_service import invalidate_insights_cache
        invalidate_insights_cache(workspace_id)
    except Exception:
        pass
    return result.rowcount


async def clear_records(
    session: AsyncSession,
    workspace_id: str,
    user_id: str,
    campaign_id: int,
) -> int:
    """Set quarantine_status=cleared for all records belonging to this campaign."""
    stmt = (
        update(ProvenanceRecord)
        .where(
            ProvenanceRecord.workspace_id == workspace_id,
            ProvenanceRecord.quarantine_recall_id == campaign_id,
        )
        .values(quarantine_status="cleared")
    )
    result = await session.execute(stmt)
    await log_audit_event(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        action="recall.clear",
        target_uuid=str(campaign_id),
        details={"cleared_count": result.rowcount},
    )
    await session.commit()
    try:
        from app.services.insights_service import invalidate_insights_cache
        invalidate_insights_cache(workspace_id)
    except Exception:
        pass
    return result.rowcount


async def close_recall(
    session: AsyncSession,
    workspace_id: str,
    user_id: str,
    campaign: RecallCampaign,
) -> RecallCampaign:
    campaign.status = "closed"
    campaign.closed_at = datetime.now(UTC)
    await log_audit_event(
        session,
        workspace_id=workspace_id,
        user_id=user_id,
        action="recall.close",
        target_uuid=str(campaign.id),
        details={"matched_count": campaign.matched_count},
    )
    await session.commit()
    await session.refresh(campaign)
    try:
        from app.services.insights_service import invalidate_insights_cache
        invalidate_insights_cache(workspace_id)
    except Exception:
        pass
    return campaign


async def list_campaigns_for_workspace(session: AsyncSession, workspace_id: str) -> list[dict]:
    """All recall campaigns for a workspace, serialized. Used by the evidence
    capsule (PART 5 #51)."""
    from sqlalchemy import desc

    result = await session.execute(
        select(RecallCampaign)
        .where(RecallCampaign.workspace_id == workspace_id)
        .order_by(desc(RecallCampaign.created_at))
    )
    return [_campaign_to_dict(c) for c in result.scalars().all()]


def _campaign_to_dict(c: RecallCampaign) -> dict:
    return {
        "id": c.id,
        "workspaceId": c.workspace_id,
        "createdBy": c.created_by,
        "criteriaJson": c.criteria_json,
        "criteriaVersion": c.criteria_version,
        "status": c.status,
        "matchedCount": c.matched_count,
        # Frozen, signed membership snapshot (PART 2 #13).
        "memberUuids": c.member_uuids,
        "memberDigest": c.member_digest,
        "memberSignature": c.member_signature,
        "memberPublicKeyId": c.member_public_key_id,
        "blastUuids": c.blast_uuids,
        "blastCoverageStatus": c.blast_coverage_status,
        "graphCheckpoint": c.graph_checkpoint,
        "createdAt": c.created_at.isoformat(),
        "closedAt": c.closed_at.isoformat() if c.closed_at else None,
    }
