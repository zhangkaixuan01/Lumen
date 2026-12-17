"""Add user_voice_clones table for personal BYOK voice clone enrollment cache.

Revision ID: 0010_user_voice_clones
Revises: 0009_user_mcp_connectors
Create Date: 2026-12-16
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from app.models.base import JSONType

revision: str = "0010_user_voice_clones"
down_revision: str | None = "0009_user_mcp_connectors"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_voice_clones" in inspector.get_table_names():
        return

    op.create_table(
        "user_voice_clones",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("target_model", sa.String(length=128), nullable=False),
        sa.Column("vendor_voice_id", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("name", sa.String(length=120), nullable=False, server_default=""),
        sa.Column("source_audio_sha256", sa.String(length=64), nullable=False),
        sa.Column("source_asset_id", sa.String(length=64), nullable=True),
        sa.Column("source_audio_url", sa.Text(), nullable=True),
        sa.Column("source_duration_sec", sa.Float(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="enrolling"),
        sa.Column("train_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("meta", JSONType, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_user_voice_clones_user_id",
        "user_voice_clones",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_user_voice_clones_user_status",
        "user_voice_clones",
        ["user_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_user_voice_clones_user_vendor_voice",
        "user_voice_clones",
        ["user_id", "provider", "vendor_voice_id"],
        unique=False,
    )
    op.create_index(
        "uq_user_voice_clones_active_sha",
        "user_voice_clones",
        ["user_id", "provider", "target_model", "source_audio_sha256"],
        unique=True,
        postgresql_where=sa.text("status IN ('enrolling', 'ready')"),
        sqlite_where=sa.text("status IN ('enrolling', 'ready')"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_voice_clones" not in inspector.get_table_names():
        return
    op.drop_index("uq_user_voice_clones_active_sha", table_name="user_voice_clones")
    op.drop_index("ix_user_voice_clones_user_vendor_voice", table_name="user_voice_clones")
    op.drop_index("ix_user_voice_clones_user_status", table_name="user_voice_clones")
    op.drop_index("ix_user_voice_clones_user_id", table_name="user_voice_clones")
    op.drop_table("user_voice_clones")
