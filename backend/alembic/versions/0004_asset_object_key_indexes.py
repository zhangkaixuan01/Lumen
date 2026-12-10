"""Add B-tree and PostgreSQL case-insensitive expression indexes on assets.object_key.

Revision ID: 0004_asset_object_key_indexes
Revises: 0003_team_collab_perms
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0004_asset_object_key_indexes"
down_revision: str | None = "0003_team_collab_perms"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    if "assets" not in existing:
        return

    asset_indexes = {idx["name"] for idx in inspector.get_indexes("assets")}
    if "ix_assets_object_key" not in asset_indexes:
        op.create_index("ix_assets_object_key", "assets", ["object_key"])

    if bind.dialect.name == "postgresql":
        op.execute(
            sa.text(
                "CREATE INDEX IF NOT EXISTS ix_assets_lower_object_key "
                "ON assets (lower(object_key))"
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    if "assets" not in existing:
        return

    if bind.dialect.name == "postgresql":
        op.execute(sa.text("DROP INDEX IF EXISTS ix_assets_lower_object_key"))

    asset_indexes = {idx["name"] for idx in inspector.get_indexes("assets")}
    if "ix_assets_object_key" in asset_indexes:
        op.drop_index("ix_assets_object_key", table_name="assets")
