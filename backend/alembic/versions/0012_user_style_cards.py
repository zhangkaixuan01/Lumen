"""Add user_style_cards table for personal & team-shared Director/Art/Media Style Cards.

Revision ID: 0012_user_style_cards
Revises: 0011_split_vc_unique_indexes
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import context, op
from app.models.base import JSONType

revision: str = "0012_user_style_cards"
down_revision: str | None = "0011_split_vc_unique_indexes"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    if not context.is_offline_mode():
        bind = op.get_bind()
        inspector = sa.inspect(bind)
        if "user_style_cards" in inspector.get_table_names():
            return

    op.create_table(
        "user_style_cards",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("team_id", sa.String(length=64), nullable=True),
        sa.Column("space_type", sa.String(length=24), nullable=False, server_default="personal"),
        sa.Column("kind", sa.String(length=24), nullable=False, server_default="style"),
        sa.Column("category", sa.String(length=48), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("aliases", JSONType, nullable=False),
        sa.Column("tags", JSONType, nullable=False),
        sa.Column("summary_l0", sa.String(length=320), nullable=False, server_default=""),
        sa.Column("card_payload", JSONType, nullable=False),
        sa.Column("preview_image_urls", JSONType, nullable=False),
        sa.Column("forked_from_style_id", sa.String(length=64), nullable=True),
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
        sa.CheckConstraint(
            "(space_type = 'personal' AND team_id IS NULL) "
            "OR (space_type = 'team' AND team_id IS NOT NULL)",
            name="ck_user_style_cards_space_team",
        ),
        sa.CheckConstraint(
            "kind IN ('style', 'format')",
            name="ck_user_style_cards_kind",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_user_style_cards_user_space_updated",
        "user_style_cards",
        ["user_id", "space_type", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_user_style_cards_team_updated",
        "user_style_cards",
        ["team_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_user_style_cards_category",
        "user_style_cards",
        ["category"],
        unique=False,
    )


def downgrade() -> None:
    target_indexes = (
        "ix_user_style_cards_category",
        "ix_user_style_cards_team_updated",
        "ix_user_style_cards_user_space_updated",
    )
    if not context.is_offline_mode():
        bind = op.get_bind()
        inspector = sa.inspect(bind)
        if "user_style_cards" not in inspector.get_table_names():
            return
        existing_ix = {ix["name"] for ix in inspector.get_indexes("user_style_cards")}
        for ix_name in target_indexes:
            if ix_name in existing_ix:
                op.drop_index(ix_name, table_name="user_style_cards")
    else:
        for ix_name in target_indexes:
            op.drop_index(ix_name, table_name="user_style_cards")
    op.drop_table("user_style_cards")
