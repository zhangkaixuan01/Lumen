"""Add user_mcp_connectors table for personal BYOK remote HTTP MCP connectors.

Revision ID: 0009_user_mcp_connectors
Revises: 0008_performance_indexes
Create Date: 2026-12-14
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from app.models.base import JSONType

revision: str = "0009_user_mcp_connectors"
down_revision: str | None = "0008_performance_indexes"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_mcp_connectors" in inspector.get_table_names():
        return

    op.create_table(
        "user_mcp_connectors",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("slug", sa.String(length=48), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("preset_key", sa.String(length=48), nullable=True),
        sa.Column(
            "transport",
            sa.String(length=24),
            nullable=False,
            server_default="streamable_http",
        ),
        sa.Column("endpoint_url", sa.Text(), nullable=False),
        sa.Column("auth_type", sa.String(length=24), nullable=False, server_default="none"),
        sa.Column("auth_header_name", sa.String(length=64), nullable=True),
        sa.Column("auth_token_encrypted", sa.Text(), nullable=True),
        sa.Column("custom_headers_encrypted", sa.Text(), nullable=True),
        sa.Column(
            "permission_mode",
            sa.String(length=24),
            nullable=False,
            server_default="confirm_writes",
        ),
        sa.Column(
            "is_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("tools_snapshot", JSONType, nullable=False),
        sa.Column("enabled_tool_names", JSONType, nullable=False),
        sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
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
        sa.UniqueConstraint("user_id", "slug", name="uq_user_mcp_connector_slug"),
    )
    op.create_index(
        "ix_user_mcp_connectors_user_id",
        "user_mcp_connectors",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_user_mcp_connectors_user_enabled",
        "user_mcp_connectors",
        ["user_id", "is_enabled"],
        unique=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_mcp_connectors" not in inspector.get_table_names():
        return
    op.drop_index("ix_user_mcp_connectors_user_enabled", table_name="user_mcp_connectors")
    op.drop_index("ix_user_mcp_connectors_user_id", table_name="user_mcp_connectors")
    op.drop_table("user_mcp_connectors")
