"""Keep complete undo snapshots and durable manual edit notification requests."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0013_canvas_recovery"
down_revision = "0012_user_style_cards"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("canvas_deletions", "canvas_sync_requests"):
        fields = []
        if name == "canvas_deletions":
            fields.extend(
                [
                    sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
                    sa.Column("snapshot", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
                    sa.Column("restored", sa.Boolean(), nullable=False),
                ]
            )
        op.create_table(
            name,
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("canvas_id", sa.String(64), sa.ForeignKey("canvases.id", ondelete="CASCADE"), nullable=False),
            *fields,
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index(f"ix_{name}_created_at", name, ["created_at"])
    op.create_index("ix_canvas_deletions_canvas_id", "canvas_deletions", ["canvas_id"])


def downgrade() -> None:
    op.drop_table("canvas_sync_requests")
    op.drop_table("canvas_deletions")
