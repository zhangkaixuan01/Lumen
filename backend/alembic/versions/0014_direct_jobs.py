"""Durable receipts and exclusive active ownership for manual generation."""

import sqlalchemy as sa

from alembic import op

revision = "0014_direct_jobs"
down_revision = "0013_canvas_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "direct_jobs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("node_id", sa.String(64), sa.ForeignKey("canvas_nodes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("request_id", sa.String(96), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("result_hash", sa.String(64)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "request_id", name="uq_direct_jobs_request"),
    )
    op.create_index("ix_direct_jobs_node_id", "direct_jobs", ["node_id"])
    op.create_index("ix_direct_jobs_deadline", "direct_jobs", ["status", "deadline"])
    active = sa.text("status IN ('queued','running')")
    op.create_index(
        "uq_direct_jobs_active", "direct_jobs", ["node_id"], unique=True, postgresql_where=active, sqlite_where=active
    )


def downgrade() -> None:
    op.drop_table("direct_jobs")
