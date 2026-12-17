"""Split user_voice_clones active SHA partial unique index by provider.

Revision ID: 0011_split_vc_unique_indexes
Revises: 0010_user_voice_clones
Create Date: 2026-12-17
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0011_split_vc_unique_indexes"
down_revision: str | None = "0010_user_voice_clones"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_voice_clones" not in inspector.get_table_names():
        return

    existing_indexes = {ix["name"] for ix in inspector.get_indexes("user_voice_clones")}
    if "uq_user_voice_clones_active_sha" in existing_indexes:
        op.drop_index("uq_user_voice_clones_active_sha", table_name="user_voice_clones")

    if "uq_user_voice_clones_active_sha_ds" not in existing_indexes:
        op.create_index(
            "uq_user_voice_clones_active_sha_ds",
            "user_voice_clones",
            ["user_id", "provider", "target_model", "source_audio_sha256"],
            unique=True,
            postgresql_where=sa.text(
                "status IN ('enrolling', 'ready') AND provider != 'volcengine'"
            ),
            sqlite_where=sa.text(
                "status IN ('enrolling', 'ready') AND provider != 'volcengine'"
            ),
        )

    if "uq_user_voice_clones_active_sha_volc" not in existing_indexes:
        op.create_index(
            "uq_user_voice_clones_active_sha_volc",
            "user_voice_clones",
            ["user_id", "provider", "target_model", "source_audio_sha256", "vendor_voice_id"],
            unique=True,
            postgresql_where=sa.text(
                "status IN ('enrolling', 'ready') AND provider = 'volcengine'"
            ),
            sqlite_where=sa.text(
                "status IN ('enrolling', 'ready') AND provider = 'volcengine'"
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_voice_clones" not in inspector.get_table_names():
        return

    existing_indexes = {ix["name"] for ix in inspector.get_indexes("user_voice_clones")}
    if "uq_user_voice_clones_active_sha_volc" in existing_indexes:
        op.drop_index("uq_user_voice_clones_active_sha_volc", table_name="user_voice_clones")
    if "uq_user_voice_clones_active_sha_ds" in existing_indexes:
        op.drop_index("uq_user_voice_clones_active_sha_ds", table_name="user_voice_clones")
    if "uq_user_voice_clones_active_sha" not in existing_indexes:
        op.create_index(
            "uq_user_voice_clones_active_sha",
            "user_voice_clones",
            ["user_id", "provider", "target_model", "source_audio_sha256"],
            unique=True,
            postgresql_where=sa.text("status IN ('enrolling', 'ready')"),
            sqlite_where=sa.text("status IN ('enrolling', 'ready')"),
        )
