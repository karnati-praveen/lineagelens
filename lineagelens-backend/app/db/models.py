from __future__ import annotations

import uuid as uuid_pkg
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, Index, Integer, String, Text, UniqueConstraint, Uuid, func
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import get_settings
from app.db.base import Base

# pgvector is optional — only available when Postgres + pgvector extension are used.
try:
    from pgvector.sqlalchemy import Vector as _Vector
except ImportError:
    _Vector = None

_JSON_TYPE = JSON().with_variant(postgresql.JSONB(astext_type=Text()), "postgresql")

# Only use the Vector primary type when VECTOR_SEARCH_ENABLED=true is explicitly set.
# If the pgvector Python package is installed but the DB extension is not, emitting
# vector(256) DDL would crash startup.  Defaulting to JSON is safe everywhere.
# Single source of truth: Settings (reads .env + real env vars, env vars take precedence).
_vector_search_active = (
    _Vector is not None
    and get_settings().vector_search_enabled
)
if _vector_search_active:
    # Vector is the primary type so its Comparator (cosine_distance etc.) works on PG.
    _EMBEDDING_VECTOR_TYPE = _Vector(256).with_variant(JSON(), "sqlite")
else:
    _EMBEDDING_VECTOR_TYPE = JSON()


class ProvenanceRecord(Base):
    __tablename__ = "provenance_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    uuid: Mapped[uuid_pkg.UUID] = mapped_column(
        Uuid(),
        unique=True,
        index=True,
        nullable=False,
    )
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    user_id: Mapped[uuid_pkg.UUID | None] = mapped_column(Uuid(), nullable=True, index=True)

    request_uuid: Mapped[uuid_pkg.UUID | None] = mapped_column(Uuid(), nullable=True)

    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    file_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    cursor_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cursor_column: Mapped[int | None] = mapped_column(Integer, nullable=True)

    timestamp_iso: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)

    prompt_messages: Mapped[dict | list | None] = mapped_column(_JSON_TYPE, nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(256), index=True, nullable=True)
    model_parameters: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)
    raw_model_response: Mapped[str | None] = mapped_column(Text, nullable=True)

    inserted_code: Mapped[str] = mapped_column(Text, nullable=False)
    surrounding_context: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)
    context_snapshot: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)
    embeddings: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)
    ast_snapshot: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)

    # Stored as Vector on Postgres+pgvector, JSON array on SQLite.
    embedding_vector: Mapped[list[float] | None] = mapped_column(
        _EMBEDDING_VECTOR_TYPE,
        nullable=True,
    )
    embedding_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    risk_score: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    token_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_redacted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default="false")
    is_encrypted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default="false")

    lineage_node_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # Populated by the proxy when dynamic model routing overrides the requested model.
    # Schema: {originalModel, routedModel, tier, policyId, savings_estimate_usd}
    routing_decision: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)

    # Confidence breakdown: list of EvidenceItem dicts produced by confidence_service.
    # NULL for records ingested before the confidence engine was introduced.
    # Schema: [{signal, value, weight, contribution, rationale}, ...]
    confidence_breakdown: Mapped[list | None] = mapped_column(_JSON_TYPE, nullable=True)

    # F2: quarantine state — set by recall campaigns.
    # Values: active | flagged | quarantined | cleared (default active).
    quarantine_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="active", server_default="active", index=True
    )
    quarantine_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    quarantine_recall_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    quarantined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Tamper-evident hash chain (Plus/Max only — NULL on Lite and pre-migration rows).
    # record_hash = SHA-256 of canonical fields; prev_hash links to predecessor in workspace.
    record_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Content commitments captured at hash-chain time. These let a redaction or
    # deletion tombstone scrub the plaintext (prompt / inserted_code) while the
    # verifier can still confirm the original content via its committed digest —
    # so privacy operations report `validly_redacted`/`validly_deleted` rather
    # than a false `tampered`. NULL on Lite / pre-migration / non-chained rows.
    prompt_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Privacy lifecycle state: active | redacted | deleted.
    #   active   — full content present.
    #   redacted — sensitive prompt/response/context scrubbed; inserted_code kept.
    #   deleted  — tombstone: all content scrubbed, row + hash-chain link retained.
    # A redacted/deleted row MUST have a matching signed RecordLifecycleEvent;
    # content missing without one is what the verifier treats as tampering.
    lifecycle_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active", index=True
    )

    # F5 license-contamination fields — populated by license_match_service.scan_and_record.
    # NULL means not yet scanned (surfaced as not_scanned). Values: not_configured |
    # insufficient_corpus | clean_within_corpus | review | match | scan_error.
    license_status: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    license_match_license: Mapped[str | None] = mapped_column(String(128), nullable=True)
    license_similarity: Mapped[float | None] = mapped_column(Float, nullable=True)

    provenance_payload: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_provenance_workspace_timestamp", "workspace_id", "timestamp_iso"),
        Index("ix_provenance_workspace_model", "workspace_id", "model_name"),
        Index("ix_provenance_workspace_risk", "workspace_id", "risk_score"),
        Index("ix_provenance_workspace_user", "workspace_id", "user_id"),
        Index("ix_provenance_workspace_id_id", "workspace_id", "id"),
    )


class UserAccount(Base):
    __tablename__ = "user_accounts"

    id: Mapped[uuid_pkg.UUID] = mapped_column(
        Uuid(),
        primary_key=True,
        default=uuid_pkg.uuid4,
        nullable=False,
    )
    username: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(512), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="member", server_default="member")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    refresh_token_jti: Mapped[str | None] = mapped_column(String(64), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target_uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    details: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True, nullable=False
    )


class SavedQuery(Base):
    __tablename__ = "saved_queries"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    query: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_saved_query_workspace_user", "workspace_id", "user_id"),
        Index("ix_saved_query_workspace_created", "workspace_id", "created_at"),
    )


class ProvenanceTag(Base):
    __tablename__ = "provenance_tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    record_uuid: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    tag: Mapped[str] = mapped_column(String(128), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_tag_record_tag", "record_uuid", "tag"),
        Index("ix_tag_workspace_created", "workspace_id", "created_at"),
        Index("ix_tag_workspace_tag_record", "workspace_id", "tag", "record_uuid"),
    )


class ProvenanceComment(Base):
    __tablename__ = "provenance_comments"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    record_uuid: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_comment_record_created", "workspace_id", "record_uuid", "created_at"),
    )


class RetentionPolicy(Base):
    __tablename__ = "retention_policies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    retain_days: Mapped[int] = mapped_column(Integer, nullable=False, default=365)
    redact_after_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class RetentionPolicyVersion(Base):
    __tablename__ = "retention_policy_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    policy_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    change_type: Mapped[str] = mapped_column(String(16), nullable=False)
    retain_days: Mapped[int] = mapped_column(Integer, nullable=False)
    redact_after_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_retention_policy_version_policy", "policy_id", "version"),
        UniqueConstraint("policy_id", "version", name="uq_retention_policy_version"),
    )


class Policy(Base):
    __tablename__ = "policies"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    policy_type: Mapped[str] = mapped_column(String(64), nullable=False)
    config: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Pointer to the current immutable PolicyVersion. Every edit appends a new
    # version (never an in-place patch) so a past decision can be reproduced
    # against the exact policy text that produced it (PART 2 #12).
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    current_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Soft-archive flag — delete is non-destructive so version history survives.
    archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class PolicyVersion(Base):
    """Immutable, append-only snapshot of a Policy at one point in time.

    Editing or deleting a policy used to mutate/remove the row in place, so a
    decision made under an old policy could no longer be reproduced (PART 2 #12).
    Each create/update/archive now appends one of these frozen versions, carrying
    a content digest and the evaluator version, and decisions reference the
    digest of the version that produced them.
    """

    __tablename__ = "policy_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    policy_id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), index=True, nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # create | update | archive
    change_type: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    policy_type: Mapped[str] = mapped_column(String(64), nullable=False)
    config: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # SHA-256 of the canonical (name, description, policy_type, config, action).
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    evaluator_version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # Set when a newer version supersedes this one (the row itself stays immutable).
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_policy_version_policy", "policy_id", "version"),
        UniqueConstraint("policy_id", "version", name="uq_policy_version"),
    )


class ResourcePermission(Base):
    __tablename__ = "resource_permissions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    record_uuid: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    can_view: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    can_edit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_delete: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    granted_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (Index("ix_resource_perm_record_user", "record_uuid", "user_id"),)


class ReviewQueue(Base):
    __tablename__ = "review_queue"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    record_uuid: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    assigned_to: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", server_default="pending")
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_review_queue_workspace_status_record", "workspace_id", "status", "record_uuid"),
        Index("ix_review_queue_workspace_record", "workspace_id", "record_uuid"),
    )


class AlertConfig(Base):
    __tablename__ = "alert_configs"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    config: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False)
    trigger_on: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    scopes: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PairingCode(Base):
    __tablename__ = "pairing_codes"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    client: Mapped[str] = mapped_column(String(32), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    label: Mapped[str | None] = mapped_column(String(256), nullable=True)
    scopes: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    max_uses: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    use_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_redeemed_label: Mapped[str | None] = mapped_column(String(256), nullable=True)


class GithubIntegration(Base):
    __tablename__ = "github_integrations"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    token: Mapped[str | None] = mapped_column(String(512), nullable=True)
    webhook_secret: Mapped[str | None] = mapped_column(String(256), nullable=True)
    risk_threshold: Mapped[int] = mapped_column(Integer, nullable=False, default=70)
    block_on_high_risk: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    allowed_repos: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class ScheduledReport(Base):
    __tablename__ = "scheduled_reports"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    report_type: Mapped[str] = mapped_column(String(64), nullable=False)
    frequency: Mapped[str] = mapped_column(String(32), nullable=False, default="weekly")
    recipients: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    config: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class OidcProvider(Base):
    __tablename__ = "oidc_providers"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    issuer: Mapped[str] = mapped_column(String(512), nullable=False)
    client_id: Mapped[str] = mapped_column(String(256), nullable=False)
    client_secret: Mapped[str] = mapped_column(String(512), nullable=False)
    scopes: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    default_role: Mapped[str] = mapped_column(String(32), nullable=False, default="member")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    owner_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    settings: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Incident(Base):
    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    uuid: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), unique=True, index=True, nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    affected_files: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    external_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    external_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_by: Mapped[uuid_pkg.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_incident_workspace_started", "workspace_id", "started_at"),
    )


class IncidentIntegration(Base):
    """Per-workspace webhook configuration for incident intake."""

    __tablename__ = "incident_integrations"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    webhook_secret: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class RecallCampaign(Base):
    __tablename__ = "recall_campaigns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    criteria_json: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", server_default="open")
    matched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # PART 2 #13 — frozen, signed membership snapshot taken at open time. Without
    # this, quarantine re-ran the criteria and the matched set could drift.
    criteria_version: Mapped[str] = mapped_column(String(16), nullable=False, default="1", server_default="1")
    member_uuids: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    member_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    member_signature: Mapped[str | None] = mapped_column(String(256), nullable=True)
    member_public_key_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Frozen blast-radius descendants + the coverage state of that computation.
    blast_uuids: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    blast_coverage_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    graph_checkpoint: Mapped[str | None] = mapped_column(String(64), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_recall_campaign_workspace", "workspace_id"),
    )


class RecordOutcome(Base):
    __tablename__ = "record_outcomes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    record_uuid: Mapped[str] = mapped_column(String(64), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(128), nullable=False)
    outcome_type: Mapped[str] = mapped_column(String(32), nullable=False)
    detail_json: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_record_outcome_workspace_uuid", "workspace_id", "record_uuid"),
        Index("ix_record_outcome_workspace_type", "workspace_id", "outcome_type"),
    )


class RoutingPolicy(Base):
    """Per-workspace, per-provider dynamic model routing policy.

    Stored as one row per (workspace_id, provider) combination.  The proxy
    reads these via GET /policies/routing/internal and routes simple/standard
    requests to cheaper models according to the mappings dict.

    Example mappings value:
        {
            "simple":   "claude-haiku-4-5-20251001",
            "standard": "claude-sonnet-4-6",
            "complex":  "claude-opus-4-7"
        }
    """

    __tablename__ = "routing_policies"

    id: Mapped[uuid_pkg.UUID] = mapped_column(
        Uuid(), primary_key=True, default=uuid_pkg.uuid4, nullable=False
    )
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    mappings: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default="false"
    )
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "provider", name="uq_routing_policy_workspace_provider"),
        Index("ix_routing_policy_workspace", "workspace_id"),
    )


class RoutingPolicyVersion(Base):
    __tablename__ = "routing_policy_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    policy_id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), index=True, nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    change_type: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    mappings: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_routing_policy_version_policy", "policy_id", "version"),
        UniqueConstraint("policy_id", "version", name="uq_routing_policy_version"),
    )


class Attestation(Base):
    """Cryptographically signed attestation statement anchored to the hash chain.

    subject_type: record | certificate | review | recall

    public_ref is the externally-visible identifier used by the public verify
    endpoint.  Using a UUID makes ids non-enumerable so an unauthenticated
    caller cannot iterate over every attestation across all workspaces.
    """

    __tablename__ = "attestations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Non-enumerable public identifier — used by the unauthenticated verify endpoint.
    public_ref: Mapped[uuid_pkg.UUID] = mapped_column(
        Uuid(),
        unique=True,
        index=True,
        nullable=False,
        default=uuid_pkg.uuid4,
    )
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    subject_type: Mapped[str] = mapped_column(String(32), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(256), nullable=False)
    statement_json: Mapped[str] = mapped_column(Text, nullable=False)
    signature: Mapped[str] = mapped_column(String(256), nullable=False)
    public_key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_attestation_workspace_subject", "workspace_id", "subject_type", "subject_id"),
    )


class RecordLifecycleEvent(Base):
    """Signed, append-only record of a privacy operation on a provenance record.

    Redaction and deletion no longer silently mutate a record (which made the
    hash chain report a false `tampered` and broke chain linkage when rows were
    physically removed).  Instead each operation:

      * commits to the original content (prompt_sha256 / content_sha256),
      * is signed with the Ed25519 attestation key, and
      * leaves the original row in place as a tombstone (chain link preserved).

    The offline verifier uses these events to report `validly_redacted` /
    `validly_deleted` instead of `tampered`.
    """

    __tablename__ = "record_lifecycle_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Non-enumerable public identifier for any future public verify endpoint.
    public_ref: Mapped[uuid_pkg.UUID] = mapped_column(
        Uuid(), unique=True, index=True, nullable=False, default=uuid_pkg.uuid4
    )
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    record_uuid: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    # event_type: redaction | deletion
    event_type: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Free-form reference to the policy / legal basis that authorised the operation.
    policy_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    authorized_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Commitment to the removed content: {prompt_sha256, content_sha256, fields_removed}
    content_commitment: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False, default=dict)
    # Signed attestation statement + signature (Ed25519, verifiable offline).
    statement_json: Mapped[str] = mapped_column(Text, nullable=False)
    signature: Mapped[str] = mapped_column(String(256), nullable=False)
    public_key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Links the event to the record_hash of the version it acted on.
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_lifecycle_event_workspace_record", "workspace_id", "record_uuid"),
    )


class HumanReviewAttestation(Base):
    """Signed attestation that a human reviewed AI-generated lines in a change.

    scope_ref: a provenance record UUID or a PR reference (e.g. 'pr/42' or 'pr/main').
    depth_signal: computed from time-on-diff + comment count + lines reviewed.
      shallow  — implausibly fast or negligible engagement.
      adequate — genuine review at normal reading pace.
      deep     — thorough review with comments and broad coverage.
    attestation_id: FK to the Attestation row holding the Ed25519-signed statement.
    """

    __tablename__ = "human_review_attestations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    scope_ref: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    reviewer_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    lines_reviewed: Mapped[int] = mapped_column(Integer, nullable=False)
    seconds_on_diff: Mapped[int] = mapped_column(Integer, nullable=False)
    comment_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    depth_signal: Mapped[str] = mapped_column(String(16), nullable=False)  # shallow | adequate | deep
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)  # approved | changes_requested
    attestation_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_human_review_workspace_scope", "workspace_id", "scope_ref"),
        Index("ix_human_review_workspace_reviewer", "workspace_id", "reviewer_user_id"),
    )


class IndemnityPolicy(Base):
    """Per-workspace coverage policy that governs indemnity certificate eligibility."""

    __tablename__ = "indemnity_policies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    # Eligibility thresholds: max_risk_score, require_license_clean, require_human_review,
    # allowed_models (list[str] or []), unknown_review_pass (bool), cert_ttl_days (int).
    rules_json: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AgentAction(Base):
    """Tamper-evident ledger of every autonomous agent action within a session.

    Records shell commands, file mutations, dependency installs, and network
    calls emitted by the AI agent, bound to the prompt/session that authorized
    them.  The prev_hash column anchors each row into the workspace's hash chain
    so any retrospective modification is detectable via verify_action_chain().
    """

    __tablename__ = "agent_actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    session_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # SHA-256 prefix of the originating prompt context — links action → prompt → code
    prompt_context_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # shell | file_write | file_delete | dependency_install | network | other
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    # Redacted, size-bounded JSON dict of tool arguments
    arguments_json: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)
    # Risky pattern flags: {"patterns": [...], "riskLevel": "high|medium|low"}
    risk_flags_json: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)

    # PART 2 #16 — authority context. The ledger recorded *effects* but not
    # *authority*: who/what was permitted to act. These capture the agent's
    # identity, the human principal who delegated, the governing mandate, the
    # capability exercised, and whether the action was authorised at execution
    # time. authority_state defaults to "unmandated" (NOT "allowed") when no
    # mandate is supplied — absence of a mandate is not authorisation.
    agent_identity: Mapped[str | None] = mapped_column(String(256), nullable=True)
    human_principal: Mapped[str | None] = mapped_column(String(256), nullable=True)
    mandate_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    capability: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # unmandated | mandated | expired | exceeded | unknown
    authority_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unmandated", server_default="unmandated"
    )

    # Tamper-evident chain: SHA-256 of this record; prev_hash links to predecessor
    record_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_agent_action_workspace_session_time", "workspace_id", "session_key", "occurred_at"),
        Index("ix_agent_action_workspace_time", "workspace_id", "occurred_at"),
    )


class IndemnityCertificate(Base):
    """Signed indemnity certificate issued against a provenance scope."""

    __tablename__ = "indemnity_certificates"

    id: Mapped[uuid_pkg.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid_pkg.uuid4)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    # scope: record | pr | release
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    scope_ref: Mapped[str] = mapped_column(String(256), nullable=False)
    # eligibility: eligible | ineligible
    eligibility: Mapped[str] = mapped_column(String(16), nullable=False)
    reasons_json: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    attestation_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_indemnity_cert_workspace_scope", "workspace_id", "scope", "scope_ref"),
    )


class Lead(Base):
    """User-provided email captured from the VS Code extension for product updates.

    PII: email is user-provided and optional. Purpose: product update emails only.
    """

    __tablename__ = "leads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Normalized (lowercased) email; unique so upsert on re-submission is safe.
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True, nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="unknown", server_default="unknown")
    extension_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)  # abuse tracking only; not surfaced in API
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AttestationKey(Base):
    """DB-backed attestation key registry (PART 5 #57).

    core.attestation's env-based registry (ATTESTATION_KEY_REGISTRY) requires a
    redeploy to revoke a compromised key. This table is the mutable source of
    truth: an admin can revoke a key at runtime via POST /admin/keys/{id}/revoke
    without restarting the process. Env entries remain supported for back-compat
    and air-gapped deployments with no admin API access.
    """

    __tablename__ = "attestation_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    public_key_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    public_key_hex: Mapped[str] = mapped_column(String(64), nullable=False)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    compromised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # active | retired | compromised
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    revocation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_attestation_keys_status", "status"),
    )


class EvidenceCapsule(Base):
    """Record of a built Evidence Capsule (PART 5 #51).

    The capsule zip itself is stored on disk (storage_ref), not in the DB —
    this row is the auditable index: who built what scope, when, and its
    signed content digest, so a capsule build is itself part of the evidence
    trail rather than a bare file download.
    """

    __tablename__ = "evidence_capsules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    public_ref: Mapped[uuid_pkg.UUID] = mapped_column(
        Uuid(), unique=True, index=True, nullable=False, default=uuid_pkg.uuid4
    )
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    variant: Mapped[str] = mapped_column(String(32), nullable=False, default="full_internal")
    capsule_digest: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    manifest_json: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False)
    signature: Mapped[str] = mapped_column(String(256), nullable=False)
    public_key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    record_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    date_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    date_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Path to the stored zip bytes (local disk by default; no paid object store required).
    storage_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_evidence_capsules_workspace", "workspace_id"),
    )


class ContinuityDrill(Base):
    """Signed result of a provenance continuity drill run (PART 5 #55).

    Each row is itself a piece of evidence: proof that on this date, capsule
    export/verify/key-rotation/embedding-fallback/vendor-fallback (and graph
    rebuild, when Neo4j was configured) were actually exercised — not just
    assumed to work because the config exists.
    """

    __tablename__ = "continuity_drills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    public_ref: Mapped[uuid_pkg.UUID] = mapped_column(
        Uuid(), unique=True, index=True, nullable=False, default=uuid_pkg.uuid4
    )
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    # green | amber | red
    overall_status: Mapped[str] = mapped_column(String(16), nullable=False)
    steps_json: Mapped[list] = mapped_column(_JSON_TYPE, nullable=False, default=list)
    signature: Mapped[str | None] = mapped_column(String(256), nullable=True)
    public_key_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_continuity_drills_workspace", "workspace_id"),
    )


class WitnessReceipt(Base):
    """One external-witness publish attempt for a periodic chain root (PART 5 #53).

    Every backend's receipt is stored, including `not_configured` ones, so a
    caller can see exactly which anchors are and aren't active for this
    workspace — never a silently-omitted backend.
    """

    __tablename__ = "witness_receipts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    root_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    backend: Mapped[str] = mapped_column(String(32), nullable=False)
    # witnessed | not_configured | failed
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    external_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_witness_receipts_workspace_root", "workspace_id", "root_hash"),
    )


class RecordEncryptionKey(Base):
    """Stores the ephemeral AES-256-GCM key used to encrypt the payload of a specific ProvenanceRecord.
    Deleting this key (Crypto-Shredding) permanently removes access to the plaintext without mutating the main table.
    """
    __tablename__ = "record_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    record_uuid: Mapped[str] = mapped_column(String(64), index=True, unique=True, nullable=False)
    encryption_key: Mapped[str] = mapped_column(Text, nullable=False) # Stored as hex/base64 encoded AES key
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class EpochNotarization(Base):
    """Stores RFC 3161 Time Stamping Authority receipts proving a Merkle root existed at a specific time."""
    __tablename__ = "epoch_notarizations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    merkle_root: Mapped[str] = mapped_column(String(64), nullable=False)
    start_record_uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    end_record_uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tsa_token: Mapped[str] = mapped_column(Text, nullable=False) # ASN.1 or base64 encoded RFC3161 token
    tsa_provider: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_epoch_notarization_workspace_root", "workspace_id", "merkle_root"),
    )

