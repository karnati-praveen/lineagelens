"""Squashed initial schema for LineageLens backend (Postgres & SQLite).

Revision ID: 202612040001
Revises:
Create Date: 2026-12-04
"""

from __future__ import annotations

from alembic import op
from app.db import models  # noqa: F401
from app.db.base import Base

revision = "202612040001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    Base.metadata.create_all(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind, checkfirst=True)
