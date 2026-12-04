"""Add settings JSON column to canvas_folders for project-scoped memories.

Revision ID: 0002_add_folder_settings
Revises: 0001_initial_schema
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0002_add_folder_settings"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | None = None
depends_on: str | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    if "canvas_folders" not in existing:
        return

    cols = {c["name"] for c in inspector.get_columns("canvas_folders")}
    if "settings" not in cols:
        is_pg = bind.dialect.name == "postgresql"
        default_json = sa.text("'{}'::jsonb") if is_pg else sa.text("'{}'")
        op.add_column(
            "canvas_folders",
            sa.Column("settings", JSONType, nullable=False, server_default=default_json),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    if "canvas_folders" not in existing:
        return

    cols = {c["name"] for c in inspector.get_columns("canvas_folders")}
    if "settings" in cols:
        op.drop_column("canvas_folders", "settings")
