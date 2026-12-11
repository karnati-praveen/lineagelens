from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import math
import re
import uuid as uuid_pkg
from typing import Any

from sqlalchemy import and_, desc, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer

from app.core.assurance_states import prompt_availability_state
from app.core.config import Settings
from app.core.evidence import classify_record_claims
from app.core.security import AuthContext
from app.db.models import ProvenanceRecord, ProvenanceTag, RecordEncryptionKey, ReviewQueue
from app.db.sql_helpers import dashless, uuid_key
from app.schemas.provenance import SearchRequest, decode_cursor, encode_cursor
from app.services.ast_normalizer import normalize_ast_tokens
from app.services.embedding_service import (
    SEMANTIC_UNAVAILABLE_WARNING,
    generate_embedding,
    semantic_provider_active,
)
from app.services.ingest_normalizer import NormalizedIngestPayload
from app.services.integrity_service import (
    compute_content_sha256,
    compute_prompt_sha256,
    compute_record_hash,
)
from app.services.neo4j_service import Neo4jLineageService
from app.services.record_crypto import (
    RevealedFields,
    apply_revealed,
    reveal_records,
    scrub_provenance_payload,
    seal_fields,
)
from app.services.risk_service import RISK_LEVEL_RANGES, compute_risk_score


logger = logging.getLogger(__name__)

_BG_TASKS: set[asyncio.Task] = set()


async def _backfill_embedding(
    record_id: int,
    embedding_text: str,
    dimensions: int,
    settings: "Settings",
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Compute an embedding and write it back to an already-committed record.

    Called as a background task so the embedding API call (up to 10 s for
    OpenAI) is out of the ingest response critical path.  Search tolerates a
    few seconds of staleness while this runs.
    """
    try:
        vector = await generate_embedding(embedding_text, dimensions, settings)
        if vector is None or all(math.isclose(v, 0.0) for v in vector):
            return
        async with session_factory() as session:
            await session.execute(
                update(ProvenanceRecord)
                .where(ProvenanceRecord.id == record_id)
                .values(embedding_vector=vector)
            )
            await session.commit()
    except Exception as exc:
        logger.warning("Background embedding backfill failed for record %s: %s", record_id, exc)


@dataclass(slots=True)
class IngestOutcome:
    record: ProvenanceRecord
    warnings: list[str]
    stored: bool = True


def infer_language_hint(file_path: str) -> str:
    lowered = (file_path or "").lower()
    if lowered.endswith((".py", ".pyi")):
        return "python"
    if lowered.endswith((".tsx", ".jsx")):
        return "tsx"
    if lowered.endswith((".ts", ".mts", ".cts")):
        return "typescript"
    return "javascript"


def compose_embedding_text(payload: NormalizedIngestPayload) -> str:
    pieces: list[str] = []

    if isinstance(payload.prompt_messages, str):
        pieces.append(payload.prompt_messages)
    elif payload.prompt_messages is not None:
        pieces.append(str(payload.prompt_messages))

    if payload.inserted_text:
        pieces.append(payload.inserted_text)

    if isinstance(payload.surrounding_context, dict):
        before = payload.surrounding_context.get("before")
        after = payload.surrounding_context.get("after")
        if before:
            pieces.append(str(before))
        if after:
            pieces.append(str(after))

    return "\n".join(pieces)


async def ingest_provenance_event(
    session: AsyncSession,
    payload: NormalizedIngestPayload,
    auth: AuthContext,
    settings: Settings,
    neo4j_service: Neo4jLineageService | None,
    app_state: object | None = None,
) -> IngestOutcome:
    warnings = list(payload.warnings)

    existing_record = await find_existing_ingest_record(
        session=session,
        workspace_id=payload.workspace_id or auth.workspace_id,
        record_uuid=payload.record_uuid,
        request_uuid=payload.request_uuid,
    )
    if existing_record is not None:
        warnings.append("Duplicate ingest detected; existing record returned.")
        return IngestOutcome(record=existing_record, warnings=warnings, stored=False)

    timestamp = payload.timestamp_iso
    language_hint = infer_language_hint(payload.file_path)
    ast_tokens = normalize_ast_tokens(payload.inserted_text, language_hint)

    ast_snapshot = dict(payload.ast_snapshot or {})
    ast_snapshot["normalizedTokens"] = ast_tokens
    ast_snapshot.setdefault("languageDetected", language_hint)
    ast_snapshot.setdefault("normalizedTokenCount", len(ast_tokens))

    # The vector is only ever read by _vector_search, which requires
    # VECTOR_SEARCH_ENABLED. Computing (and persisting ~256 floats of JSON) for
    # every record while that is off is pure ingest latency.
    _need_embedding = bool(getattr(settings, "vector_search_enabled", False))
    embedding_text = compose_embedding_text(payload) if _need_embedding else ""
    # For OpenAI embeddings the network round-trip can take up to 10 s; defer to
    # a background task so the ingest response isn't blocked on it.  Hash-based
    # embeddings are instant and stay in the critical path.
    _defer_embedding = (
        _need_embedding
        and getattr(settings, "embedding_provider", "hash") == "openai"
        and bool(getattr(settings, "embedding_api_key", None))
        and app_state is not None
        and hasattr(app_state, "db_session_factory")
    )
    if _defer_embedding or not _need_embedding:
        embedding_vector = None
    else:
        embedding_vector = await generate_embedding(embedding_text, settings.pgvector_dimension, settings)

    embeddings = dict(payload.embeddings or {})
    embeddings.setdefault("vectorDimension", settings.pgvector_dimension)
    embeddings.setdefault("vectorModel", settings.embedding_model_name)

    try:
        stored_user_id = uuid_pkg.UUID(auth.subject)
    except (ValueError, AttributeError):
        stored_user_id = None

    risk_score_value, _risk_reasons, risk_categories = compute_risk_score(
        inserted_code=payload.inserted_text,
        prompt_messages=payload.prompt_messages,
        model_name=payload.model_name,
        file_path=payload.file_path,
    )

    sealed = seal_fields(
        prompt_messages=payload.prompt_messages,
        surrounding_context=payload.surrounding_context,
        context_snapshot=payload.context_snapshot,
        raw_model_response=payload.raw_model_response,
    )
    # The client payload duplicated every sealed field in plaintext; strip those
    # copies so the ciphertext columns are the only place the content lives.
    stored_payload = scrub_provenance_payload(
        payload.provenance_payload,
        sealed_values=(
            payload.prompt_messages,
            payload.surrounding_context,
            payload.context_snapshot,
            payload.raw_model_response,
        ),
        keep=(payload.inserted_text,),
    )
    # agentTool used to be filtered inside the (encrypted) context snapshot, which
    # could never match. Keep just that one short label in plaintext.
    if isinstance(payload.context_snapshot, dict) and isinstance(payload.context_snapshot.get("agentTool"), str):
        stored_payload["agentTool"] = payload.context_snapshot["agentTool"]

    record = ProvenanceRecord(
        uuid=payload.record_uuid,
        workspace_id=payload.workspace_id or auth.workspace_id,
        user_id=stored_user_id,
        request_uuid=payload.request_uuid,
        file_path=payload.file_path,
        file_uri=payload.file_uri,
        cursor_line=payload.cursor_line,
        cursor_column=payload.cursor_column,
        timestamp_iso=timestamp,
        prompt_messages=sealed.prompt_messages,
        model_name=payload.model_name,
        model_parameters=payload.model_parameters,
        raw_model_response=sealed.raw_model_response,
        inserted_code=payload.inserted_text,
        surrounding_context=sealed.surrounding_context,
        context_snapshot=sealed.context_snapshot,
        embeddings=embeddings,
        ast_snapshot=ast_snapshot,
        embedding_vector=embedding_vector,
        embedding_model=settings.embedding_model_name,
        risk_score=risk_score_value,
        provenance_payload=stored_payload,
        routing_decision=payload.routing_decision,
        confidence_breakdown=payload.confidence_breakdown,
        is_encrypted=True,
    )

    key_record = RecordEncryptionKey(
        record_uuid=str(payload.record_uuid),
        encryption_key=sealed.key,
    )

    try:
        session.add(record)
        session.add(key_record)
        await session.flush()

        for slug in risk_categories:
            session.add(ProvenanceTag(
                workspace_id=record.workspace_id,
                record_uuid=str(record.uuid),
                tag=f"ai-category:{slug}",
            ))

        if not settings.is_solo_mode:
            await _attach_hash_chain(session, record)

        lineage_version_id = await _write_lineage_node(
            record=record,
            ast_tokens=ast_tokens,
            timestamp=timestamp,
            neo4j_service=neo4j_service,
            session=session,
            settings=settings,
            warnings=warnings,
        )

        await _commit_with_lineage_cleanup(
            session=session,
            lineage_version_id=lineage_version_id,
            neo4j_service=neo4j_service,
        )

        from app.services.insights_service import invalidate_insights_cache

        invalidate_insights_cache(record.workspace_id)

        if _defer_embedding and record.id is not None:
            _emb_task = asyncio.create_task(
                _backfill_embedding(
                    record_id=record.id,
                    embedding_text=embedding_text,
                    dimensions=settings.pgvector_dimension,
                    settings=settings,
                    session_factory=app_state.db_session_factory,
                )
            )
            _BG_TASKS.add(_emb_task)
            _emb_task.add_done_callback(_BG_TASKS.discard)

        if app_state is not None and record.risk_score is not None:
            try:
                from app.api.routes.webhooks import trigger_webhooks  # local import to avoid circular
                _wh_task = asyncio.create_task(
                    trigger_webhooks(
                        app_state,
                        workspace_id=record.workspace_id,
                        record_uuid=str(record.uuid),
                        risk_score=record.risk_score,
                        file_path=record.file_path,
                    )
                )
                _BG_TASKS.add(_wh_task)
                _wh_task.add_done_callback(_BG_TASKS.discard)
            except Exception as webhook_error:
                logger.debug("Webhook trigger skipped: %s", webhook_error)

    except IntegrityError:
        await session.rollback()

        existing_record = await find_existing_ingest_record(
            session=session,
            workspace_id=record.workspace_id,
            record_uuid=record.uuid,
            request_uuid=record.request_uuid,
        )
        if existing_record is not None:
            warnings.append("Duplicate ingest detected; existing record returned.")
            return IngestOutcome(record=existing_record, warnings=warnings, stored=False)

        raise

    return IngestOutcome(record=record, warnings=warnings)


async def _write_lineage_node(
    *,
    record: ProvenanceRecord,
    ast_tokens: list[str],
    timestamp: Any,
    neo4j_service: Neo4jLineageService | None,
    session: AsyncSession,
    settings: Settings,
    warnings: list[str],
) -> str | None:
    if neo4j_service is None:
        warnings.append("Neo4j lineage is disabled; record stored without graph lineage.")
        return None

    try:
        lineage_version_id = await neo4j_service.create_initial_lineage_version(
            record_uuid=str(record.uuid),
            workspace_id=record.workspace_id,
            file_path=record.file_path,
            code=record.inserted_code,
            ast_tokens=ast_tokens,
            timestamp=timestamp,
        )
        record.lineage_node_id = lineage_version_id
        return lineage_version_id
    except Exception as error:
        if settings.lineage_strict_mode:
            await session.rollback()
            raise
        warnings.append("Neo4j lineage is unavailable; record stored without graph lineage.")
        warnings.append(f"Neo4j lineage creation failed: {error}")
        return None


async def _commit_with_lineage_cleanup(
    *,
    session: AsyncSession,
    lineage_version_id: str | None,
    neo4j_service: Neo4jLineageService | None,
) -> None:
    try:
        await session.commit()
    except Exception:
        # If the Postgres commit fails after a Neo4j node was written, the graph node has no
        # matching provenance record. Clean it up to avoid a zombie node.
        if lineage_version_id is not None and neo4j_service is not None:
            try:
                await neo4j_service.delete_lineage_record(record_uuid=lineage_version_id)
            except Exception as cleanup_error:
                logger.warning(
                    "Neo4j orphan cleanup failed after Postgres commit error: %s", cleanup_error
                )
        raise


async def _attach_hash_chain(
    session: AsyncSession,
    record: ProvenanceRecord,
) -> None:
    """Compute and store record_hash + prev_hash for the new record (Plus/Max only).

    Uses SELECT FOR UPDATE on the previous record to serialise concurrent
    ingests within the same workspace — each ingest waits for the prior one's
    commit before reading prev_hash, keeping the chain append-only.

    SCALABILITY NOTE: The FOR UPDATE lock serialises all ingests per workspace,
    capping workspace ingest throughput at one-at-a-time.  This is intentional
    correctness trade-off for the audit chain.  If you run a single worker
    process this is invisible; if you scale to multiple workers the lock
    contention becomes measurable.  Mitigation if needed: a per-workspace
    in-process asyncio.Lock avoids cross-connection contention while still
    maintaining order within a single worker.
    """
    if record.id is None:
        # No real DB row yet (e.g. stub session in tests) — skip silently.
        return

    prev_stmt = (
        select(ProvenanceRecord.record_hash)
        .where(
            and_(
                ProvenanceRecord.workspace_id == record.workspace_id,
                ProvenanceRecord.id < record.id,
                ProvenanceRecord.record_hash.is_not(None),
            )
        )
        .order_by(desc(ProvenanceRecord.id))
        .limit(1)
        .with_for_update()
    )
    result = await session.execute(prev_stmt)
    prev_hash = result.scalar_one_or_none()

    prompt_sha = compute_prompt_sha256(record.prompt_messages)
    record.prev_hash = prev_hash
    # Commit to the content now so a later redaction/deletion tombstone stays
    # verifiable (the verifier checks the committed digest, not the scrubbed
    # plaintext). See record_lifecycle_service.
    record.prompt_sha256 = prompt_sha
    record.content_sha256 = compute_content_sha256(record.inserted_code)
    record.record_hash = compute_record_hash(
        record_uuid=str(record.uuid),
        workspace_id=record.workspace_id,
        file_path=record.file_path,
        inserted_code=record.inserted_code,
        model_name=record.model_name,
        prompt_sha256=prompt_sha,
        timestamp_iso=record.timestamp_iso.isoformat(),
        prev_hash=prev_hash,
    )


async def find_existing_ingest_record(
    session: AsyncSession,
    *,
    workspace_id: str,
    record_uuid: uuid_pkg.UUID,
    request_uuid: uuid_pkg.UUID | None,
) -> ProvenanceRecord | None:
    lookup_clauses = [ProvenanceRecord.uuid == record_uuid]

    if request_uuid is not None:
        lookup_clauses.append(ProvenanceRecord.request_uuid == request_uuid)

    statement = select(ProvenanceRecord).where(
        and_(
            ProvenanceRecord.workspace_id == workspace_id,
            or_(*lookup_clauses),
        )
    )

    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def get_provenance_by_uuid(
    session: AsyncSession,
    record_uuid: str,
    workspace_id: str,
    access_filters: list[object] | None = None,
) -> ProvenanceRecord | None:
    try:
        parsed_uuid = uuid_pkg.UUID(record_uuid)
    except (ValueError, TypeError):
        return None

    lookup_filters: list[object] = [
        ProvenanceRecord.uuid == parsed_uuid,
        ProvenanceRecord.workspace_id == workspace_id,
    ]
    if access_filters:
        lookup_filters.extend(access_filters)

    statement = select(ProvenanceRecord).where(and_(*lookup_filters))

    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def _vector_search(
    session: AsyncSession,
    query_text: str,
    filters: list[object],
    offset: int,
    limit: int,
    settings: Settings,
) -> tuple[list[tuple[ProvenanceRecord, float | None]], list[str], int | None, str | None]:
    query_embedding = await generate_embedding(query_text, settings.pgvector_dimension, settings)

    # Guard: skip vector path if embedding is None or all-zeros
    if query_embedding is None or all(math.isclose(v, 0.0) for v in query_embedding):
        logger.warning(
            "Vector search skipped: query embedding is null or zero-vector; falling back to keyword search"
        )
        return await _keyword_search(session, query_text, filters, offset, limit)

    distance_expr = ProvenanceRecord.embedding_vector.cosine_distance(query_embedding).label(
        "distance"
    )

    statement = (
        select(ProvenanceRecord, distance_expr)
        .where(and_(*filters))
        .where(ProvenanceRecord.embedding_vector.is_not(None))
        .order_by(distance_expr.asc())
        .offset(offset)
        .limit(limit)
    )

    result = await session.execute(statement)
    rows = result.all()
    return [(row[0], to_similarity(row[1])) for row in rows], [], None, None


async def _keyword_search(
    session: AsyncSession,
    query_text: str,
    filters: list[object],
    offset: int,
    limit: int,
) -> tuple[list[tuple[ProvenanceRecord, float | None]], list[str], int | None, str | None]:
    """Token search over file path, model name and inserted code.

    Prompts are stored encrypted, so they are deliberately *not* searchable here
    (see ``record_crypto``). Candidates are narrowed in SQL, scored from three
    plaintext columns only (no ORM entities, no JSON blobs), and only the
    requested page is hydrated into full records.
    """
    tokens = tokenize_query(query_text)

    db_filters = list(filters)
    if tokens:
        like_conditions: list[object] = []
        for t in tokens[:5]:
            like_conditions.append(func.lower(ProvenanceRecord.file_path).contains(t))
            like_conditions.append(func.lower(ProvenanceRecord.model_name).contains(t))
            like_conditions.append(func.lower(ProvenanceRecord.inserted_code).contains(t))
        db_filters.append(or_(*like_conditions))

    keyword_scan_limit = min((offset + limit) * 10, 2000)
    statement = (
        select(
            ProvenanceRecord.id,
            ProvenanceRecord.file_path,
            ProvenanceRecord.model_name,
            ProvenanceRecord.inserted_code,
            ProvenanceRecord.timestamp_iso,
        )
        .where(and_(*db_filters))
        .order_by(desc(ProvenanceRecord.timestamp_iso))
        .limit(keyword_scan_limit)
    )

    result = await session.execute(statement)
    scored: list[tuple[float, datetime, int]] = []
    for row in result:
        score = score_keyword_fields(row.file_path, row.inserted_code, row.model_name, tokens)
        if score > 0:
            scored.append((score, row.timestamp_iso, row.id))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    page = scored[offset : offset + limit]

    by_id: dict[int, ProvenanceRecord] = {}
    if page:
        hydrate = await session.execute(
            select(ProvenanceRecord)
            .options(defer(ProvenanceRecord.embedding_vector))
            .where(ProvenanceRecord.id.in_([item[2] for item in page]))
        )
        by_id = {record.id: record for record in hydrate.scalars()}

    rows = [(by_id[item[2]], item[0]) for item in page if item[2] in by_id]
    warnings = ["Vector search is disabled; using keyword fallback search."]
    return rows, warnings, len(scored), None


def _apply_cursor_filter(
    cursor: str | None,
    filters: list[object],
    offset: int,
) -> tuple[list[object], int]:
    """Return (cursor_filters, adjusted_offset).

    Decodes the pagination cursor and appends the appropriate SQL filter so the
    query returns only records that come after the cursor position.  If the
    cursor is absent or invalid the original filters and offset are returned
    unchanged.
    """
    cursor_filters = list(filters)
    if not cursor:
        return cursor_filters, offset

    decoded = decode_cursor(cursor)
    if decoded is None:
        return cursor_filters, offset

    cursor_ts_str, cursor_uuid_str = decoded
    try:
        cursor_ts = datetime.fromisoformat(cursor_ts_str.replace("Z", "+00:00"))
        cursor_uuid = uuid_pkg.UUID(cursor_uuid_str)
        # Records strictly older than the cursor timestamp, or same timestamp
        # with a UUID that sorts after the cursor UUID (stable tie-breaking).
        cursor_filters.append(
            or_(
                ProvenanceRecord.timestamp_iso < cursor_ts,
                and_(
                    ProvenanceRecord.timestamp_iso == cursor_ts,
                    ProvenanceRecord.uuid > cursor_uuid,
                ),
            )
        )
        offset = 0  # cursor supersedes offset
    except (ValueError, AttributeError):
        pass  # invalid cursor — fall back to offset

    return cursor_filters, offset


async def _listing_search(
    session: AsyncSession,
    search: SearchRequest,
    filters: list[object],
    offset: int,
    limit: int,
) -> tuple[list[tuple[ProvenanceRecord, float | None]], list[str], int | None, str | None]:
    cursor_filters, offset = _apply_cursor_filter(search.cursor, filters, offset)

    count_statement = select(func.count()).select_from(ProvenanceRecord).where(and_(*filters))
    count_result = await session.execute(count_statement)
    total = count_result.scalar_one()

    statement = (
        select(ProvenanceRecord)
        .options(defer(ProvenanceRecord.embedding_vector))
        .where(and_(*cursor_filters))
        .order_by(desc(ProvenanceRecord.timestamp_iso), ProvenanceRecord.uuid)
        .offset(offset)
        .limit(limit)
    )

    result = await session.execute(statement)
    records = result.scalars().all()

    next_cursor: str | None = None
    if len(records) == limit:
        last = records[-1]
        next_cursor = encode_cursor(last.timestamp_iso.isoformat(), str(last.uuid))

    return [(record, None) for record in records], [], total, next_cursor


async def search_provenance_records(
    session: AsyncSession,
    search: SearchRequest,
    workspace_id: str,
    settings: Settings,
    access_filters: list[object] | None = None,
) -> tuple[list[tuple[ProvenanceRecord, float | None]], list[str], int | None, str | None]:
    query_text = (search.query or search.keywords or "").strip()

    limit = search.top_k or search.limit or settings.search_default_limit
    limit = min(200, max(1, int(limit)))
    offset = max(0, int(search.offset or 0))

    filters = build_workspace_record_filters(search, workspace_id)
    if access_filters:
        filters.extend(access_filters)

    if query_text and settings.vector_search_enabled:
        # PART 3 #18 — only do semantic search with a real semantic provider.
        # With the default "hash" provider, cosine search returns meaningless
        # neighbours; fall back to keyword and say so rather than faking quality.
        if not semantic_provider_active(settings):
            rows, warnings, total, cursor = await _keyword_search(
                session, query_text, filters, offset, limit
            )
            return rows, [SEMANTIC_UNAVAILABLE_WARNING, *warnings], total, cursor
        return await _vector_search(session, query_text, filters, offset, limit, settings)

    if query_text:
        return await _keyword_search(session, query_text, filters, offset, limit)

    return await _listing_search(session, search, filters, offset, limit)


def serialize_provenance_record(
    record: ProvenanceRecord,
    score: float | None = None,
    model_durability: int | None = None,
    revealed: RevealedFields | None = None,
) -> dict[str, Any]:
    # ``revealed`` carries the decrypted prompt/context for callers that have
    # authorized the read (see serialize_provenance_records). Without it an
    # encrypted record is serialized with no sealed content — never ciphertext.
    # DB columns are the source of truth — stored client JSON must never
    # shadow server-computed values (spoofed riskScore/cost/isRedacted fix).
    payload = dict(record.provenance_payload or {})

    payload["id"] = str(record.uuid)
    payload["uuid"] = str(record.uuid)
    payload["workspaceId"] = record.workspace_id
    payload["timestampIso"] = record.timestamp_iso.isoformat()
    payload["filePath"] = record.file_path
    payload["fileUri"] = record.file_uri
    payload["insertedText"] = record.inserted_code
    payload["insertedCode"] = record.inserted_code
    payload["modelName"] = record.model_name
    payload["riskScore"] = record.risk_score
    payload["tokenCount"] = record.token_count
    payload["costUsd"] = record.cost_usd
    payload["isRedacted"] = record.is_redacted
    if revealed is None and not getattr(record, "is_encrypted", False):
        payload["contextSnapshot"] = record.context_snapshot  # legacy plaintext row
    else:
        apply_revealed(payload, revealed)
    payload["astSnapshot"] = record.ast_snapshot
    payload["embeddings"] = record.embeddings
    payload["lineageNodeId"] = record.lineage_node_id

    # Always surface the latest confidence value and breakdown.
    # normalized_event.confidence (full dict) is already inside provenance_payload
    # via normalizedEvent; here we also expose them at the top level so callers
    # don't have to dig into the nested structure.
    if record.confidence_breakdown is not None:
        payload["confidenceBreakdown"] = record.confidence_breakdown
    # Top-level confidence.value for search responses (non-null if breakdown exists).
    _ne_conf = None
    try:
        _ne_conf = payload.get("normalizedEvent", {}).get("confidence", {})
    except Exception:
        pass
    if isinstance(_ne_conf, dict) and "value" in _ne_conf:
        payload.setdefault("confidenceValue", _ne_conf["value"])
        payload.setdefault("confidenceLevel", _ne_conf.get("level"))

    if score is not None:
        payload["score"] = score

    if model_durability is not None:
        payload["modelDurabilityScore"] = model_durability

    # Typed evidence/claim model (PART 1 #7): expose what is observed vs
    # declared vs derived vs unknown so the UI never collapses to one green check.
    payload["claims"] = classify_record_claims(record)
    payload["lifecycleState"] = getattr(record, "lifecycle_state", "active")
    # PART 5 #58 — explicit machine-readable prompt-availability state; missing
    # prompt must never be silently read as "disclosure complete".
    payload["promptState"] = prompt_availability_state(record)

    return payload


async def serialize_provenance_records(
    session: AsyncSession,
    records: list[ProvenanceRecord],
    *,
    scores: list[float | None] | None = None,
    model_durability: int | None = None,
) -> list[dict[str, Any]]:
    """Serialize records for an authorized caller, decrypting sealed fields.

    One batched key lookup for the whole list; deleting a record's key row
    (crypto-shredding) simply makes its content come back empty.
    """
    revealed = await reveal_records(session, records)
    return [
        serialize_provenance_record(
            record,
            score=scores[i] if scores is not None else None,
            model_durability=model_durability,
            revealed=revealed[str(record.uuid)],
        )
        for i, record in enumerate(records)
    ]


def tokenize_query(query_text: str) -> list[str]:
    tokens = re.findall(r"[A-Za-z0-9_@.-]+", query_text.lower())
    return [token for token in tokens if token]


def score_keyword_fields(
    file_path: str | None,
    inserted_code: str | None,
    model_name: str | None,
    tokens: list[str],
) -> float:
    """Relevance in [0, 1] from the plaintext, searchable columns."""
    if not tokens:
        return 0.0

    path = (file_path or "").lower()
    code = (inserted_code or "").lower()
    model = (model_name or "").lower()

    total_score = 0.0
    for token in tokens:
        if token in path:
            total_score += 3.0
        if token in code:
            total_score += 2.0
        if token in model:
            total_score += 2.0

    return round(total_score / (len(tokens) * _MAX_TOKEN_SCORE), 6)


# 3 (path) + 2 (code) + 2 (model): the best a single token can score.
_MAX_TOKEN_SCORE = 7.0


def to_similarity(distance: object) -> float:
    if not isinstance(distance, (int, float)):
        return 0.0

    similarity = 1.0 - float(distance)
    return round(max(-1.0, min(1.0, similarity)), 6)


def build_workspace_record_filters(search: SearchRequest, workspace_id: str) -> list[object]:
    filters: list[object] = [ProvenanceRecord.workspace_id == workspace_id]

    # model name filter (supports both 'model' and 'model_name' fields)
    model_filter = (getattr(search, "model_name", None) or search.model or "").strip().lower()
    if model_filter:
        clean_model = model_filter.replace("%", "").replace("_", "").replace("\\", "")
        if clean_model:
            filters.append(
                func.lower(func.coalesce(ProvenanceRecord.model_name, "")).like(f"%{clean_model}%")
            )

    file_filter = normalize_search_path(search.file_path or search.current_file or "")
    if file_filter:
        normalized_record_path = func.lower(
            func.replace(ProvenanceRecord.file_path, "\\", "/")
        )
        clean_file = file_filter.replace("%", "").replace("_", "").replace("\\", "/")
        if "/" in clean_file and not clean_file.startswith("/"):
            filters.append(
                or_(
                    normalized_record_path == clean_file,
                    normalized_record_path.like(f"%/{clean_file}"),
                )
            )
        else:
            filters.append(normalized_record_path == clean_file)

    if search.date_from:
        filters.append(ProvenanceRecord.timestamp_iso >= search.date_from)

    if search.date_to:
        filters.append(ProvenanceRecord.timestamp_iso <= search.date_to)

    # risk_level mapped to score ranges
    risk_level = getattr(search, "risk_level", None)
    if risk_level:
        level_lower = risk_level.strip().lower()
        if level_lower in RISK_LEVEL_RANGES:
            lo, hi = RISK_LEVEL_RANGES[level_lower]
            filters.append(ProvenanceRecord.risk_score >= lo)
            filters.append(ProvenanceRecord.risk_score <= hi)

    risk_min = getattr(search, "risk_min", None)
    if risk_min is not None:
        filters.append(ProvenanceRecord.risk_score >= risk_min)

    risk_max = getattr(search, "risk_max", None)
    if risk_max is not None:
        filters.append(ProvenanceRecord.risk_score <= risk_max)

    # file extension filter
    file_extension = getattr(search, "file_extension", None)
    if file_extension:
        ext = file_extension.strip().lower().replace("%", "").replace("_", "").replace("\\", "")
        if not ext.startswith("."):
            ext = f".{ext}"
        if ext.strip("."):
            filters.append(
                func.lower(ProvenanceRecord.file_path).like(f"%{ext}")
            )

    # capture_status — stored in context_snapshot->captureStatus or provenance_payload
    capture_status = getattr(search, "capture_status", None)
    if capture_status:
        filters.append(
            ProvenanceRecord.provenance_payload["captureStatus"].as_string() == capture_status
        )

    # agent_tool filter — agentTool is persisted in plaintext at ingest (the
    # context snapshot itself is encrypted and cannot be queried); fallback to
    # context_snapshot for legacy unencrypted rows.
    agent_tool = getattr(search, "agent_tool", None)
    if agent_tool:
        filters.append(
            or_(
                ProvenanceRecord.provenance_payload["agentTool"].as_string() == agent_tool,
                ProvenanceRecord.context_snapshot["agentTool"].as_string() == agent_tool,
            )
        )

    # has_prompt
    has_prompt = getattr(search, "has_prompt", None)
    if has_prompt is True:
        filters.append(ProvenanceRecord.prompt_messages.is_not(None))
    elif has_prompt is False:
        filters.append(ProvenanceRecord.prompt_messages.is_(None))

    # is_redacted filter
    is_redacted = getattr(search, "is_redacted", None)
    if is_redacted is True:
        filters.append(ProvenanceRecord.is_redacted.is_(True))
    elif is_redacted is False:
        filters.append(ProvenanceRecord.is_redacted.is_(False))

    # tags filter — records that have ALL specified tags
    # Strip dashes from both sides so the comparison works on both SQLite (hex
    # UUID storage) and Postgres (native UUID cast-to-text with dashes).
    tags = getattr(search, "tags", None)
    if tags:
        clean_tags = [t.strip().lower() for t in tags if t.strip()]
        for tag_val in clean_tags:
            tag_subq = select(dashless(ProvenanceTag.record_uuid)).where(
                and_(
                    ProvenanceTag.workspace_id == workspace_id,
                    ProvenanceTag.tag == tag_val,
                )
            )
            filters.append(uuid_key(ProvenanceRecord.uuid).in_(tag_subq))

    # reviewStatus filter — unreviewed / pending / reviewed
    #
    # ReviewQueue.record_uuid is dashed text while ProvenanceRecord.uuid is a
    # native Uuid; ``uuid_key``/``dashless`` (app.db.sql_helpers) put both in the
    # same dashless form without hiding the record-side index on SQLite.
    review_status = getattr(search, "review_status", None)
    if review_status:
        record_key = uuid_key(ProvenanceRecord.uuid)
        if review_status == "unreviewed":
            queued_uuids = select(dashless(ReviewQueue.record_uuid)).where(
                ReviewQueue.workspace_id == workspace_id
            )
            filters.append(record_key.not_in(queued_uuids))
        elif review_status == "pending":
            pending_uuids = select(dashless(ReviewQueue.record_uuid)).where(
                ReviewQueue.workspace_id == workspace_id,
                ReviewQueue.status == "pending",
            )
            filters.append(record_key.in_(pending_uuids))
        elif review_status == "reviewed":
            reviewed_uuids = select(dashless(ReviewQueue.record_uuid)).where(
                ReviewQueue.workspace_id == workspace_id,
                ReviewQueue.status.in_(["approved", "rejected", "deferred"]),
            )
            filters.append(record_key.in_(reviewed_uuids))

    # modelFamily filter — case-insensitive prefix match on model_name
    model_family = getattr(search, "model_family", None)
    if model_family:
        # Sanitize: strip LIKE wildcards and backslashes to prevent injection
        clean_family = model_family.replace("%", "").replace("_", "").replace("\\", "")
        if clean_family:
            filters.append(
                func.lower(func.coalesce(ProvenanceRecord.model_name, "")).like(
                    clean_family.lower() + "%"
                )
            )

    # category filter — IN scalar_subquery against ProvenanceTag with ai-category:<slug>
    category = getattr(search, "category", None)
    if category:
        tag_val = f"ai-category:{category}"
        cat_subq = select(dashless(ProvenanceTag.record_uuid)).where(
            ProvenanceTag.workspace_id == workspace_id,
            ProvenanceTag.tag == tag_val,
        )
        filters.append(uuid_key(ProvenanceRecord.uuid).in_(cat_subq))

    return filters


def normalize_search_path(value: str) -> str:
    return (value or "").strip().replace("\\", "/").lower()
