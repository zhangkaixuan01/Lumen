"""Order concurrent manual edits without rewriting existing canvas rows."""

import sqlalchemy as sa

from alembic import context, op

revision = "0017_canvas_revision"
down_revision = "0016_poll_snapshot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode() or not sa.inspect(op.get_bind()).has_table("canvas_edit_revisions"):
        op.create_table(
            "canvas_edit_revisions",
            sa.Column("canvas_id", sa.String(64), sa.ForeignKey("canvases.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("revision", sa.BigInteger(), nullable=False),
        )
    op.create_index(
        "ix_canvas_sync_requests_canvas_created",
        "canvas_sync_requests",
        ["canvas_id", "created_at"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_canvas_sync_requests_canvas_created", table_name="canvas_sync_requests")
    op.drop_table("canvas_edit_revisions")
