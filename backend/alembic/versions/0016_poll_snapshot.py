"""Remember only the poll metadata for a submitted manual video."""

import sqlalchemy as sa

from alembic import context, op

revision = "0016_poll_snapshot"
down_revision = "0015_detach_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not context.is_offline_mode():
        if any(c["name"] == "poll_snapshot" for c in sa.inspect(op.get_bind()).get_columns("direct_jobs")):
            return
    op.add_column("direct_jobs", sa.Column("poll_snapshot", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("direct_jobs", "poll_snapshot")
