"""Add human_review_attestations table and search/facet performance indexes.

Revision ID: 202612040001
Revises: 202609090001
Create Date: 2026-12-04
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "202612040001"
down_revision = "202609090001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "human_review_attestations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.String(128), nullable=False),
        sa.Column("scope_ref", sa.String(256), nullable=False),
        sa.Column("reviewer_user_id", sa.String(128), nullable=False),
        sa.Column("lines_reviewed", sa.Integer(), nullable=False),
        sa.Column("seconds_on_diff", sa.Integer(), nullable=False),
        sa.Column("comment_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("depth_signal", sa.String(16), nullable=False),
        sa.Column("verdict", sa.String(32), nullable=False),
        sa.Column("attestation_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_human_review_attestations_workspace_id",
        "human_review_attestations",
        ["workspace_id"],
    )
    op.create_index(
        "ix_human_review_attestations_scope_ref",
        "human_review_attestations",
        ["scope_ref"],
    )
    op.create_index(
        "ix_human_review_attestations_attestation_id",
        "human_review_attestations",
        ["attestation_id"],
    )
    op.create_index(
        "ix_human_review_workspace_scope",
        "human_review_attestations",
        ["workspace_id", "scope_ref"],
    )
    op.create_index(
        "ix_human_review_workspace_reviewer",
        "human_review_attestations",
        ["workspace_id", "reviewer_user_id"],
    )

    op.create_index(
        "ix_provenance_workspace_user",
        "provenance_records",
        ["workspace_id", "user_id"],
    )
    op.create_index(
        "ix_provenance_workspace_id_id",
        "provenance_records",
        ["workspace_id", "id"],
    )
    op.create_index(
        "ix_tag_workspace_tag_record",
        "provenance_tags",
        ["workspace_id", "tag", "record_uuid"],
    )
    op.create_index(
        "ix_review_queue_workspace_status_record",
        "review_queue",
        ["workspace_id", "status", "record_uuid"],
    )
    op.create_index(
        "ix_review_queue_workspace_record",
        "review_queue",
        ["workspace_id", "record_uuid"],
    )


def downgrade() -> None:
    op.drop_index("ix_review_queue_workspace_record", table_name="review_queue")
    op.drop_index("ix_review_queue_workspace_status_record", table_name="review_queue")
    op.drop_index("ix_tag_workspace_tag_record", table_name="provenance_tags")
    op.drop_index("ix_provenance_workspace_id_id", table_name="provenance_records")
    op.drop_index("ix_provenance_workspace_user", table_name="provenance_records")

    op.drop_index("ix_human_review_workspace_reviewer", table_name="human_review_attestations")
    op.drop_index("ix_human_review_workspace_scope", table_name="human_review_attestations")
    op.drop_index("ix_human_review_attestations_attestation_id", table_name="human_review_attestations")
    op.drop_index("ix_human_review_attestations_scope_ref", table_name="human_review_attestations")
    op.drop_index("ix_human_review_attestations_workspace_id", table_name="human_review_attestations")
    op.drop_table("human_review_attestations")
