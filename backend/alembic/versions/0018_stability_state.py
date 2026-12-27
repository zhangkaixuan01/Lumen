"""Keep new evals reproducible and record when an Agent run actually failed."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import context, op

revision = "0018_stability_state"
down_revision = "0017_canvas_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = None if context.is_offline_mode() else sa.inspect(op.get_bind())
    if inspector is None or all(c["name"] != "case_snapshot_json" for c in inspector.get_columns("eval_runs")):
        op.add_column("eval_runs", sa.Column("case_snapshot_json", sa.JSON().with_variant(JSONB(), "postgresql")))
    # Leave old rows null. Their timestamps can be later than the actual failure.
    if inspector is None or all(c["name"] != "failed_at" for c in inspector.get_columns("agent_runs")):
        op.add_column("agent_runs", sa.Column("failed_at", sa.DateTime(timezone=True)))
    op.create_index("ix_agent_runs_failed_at", "agent_runs", ["failed_at"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index("ix_agent_runs_failed_at", table_name="agent_runs")
    op.drop_column("agent_runs", "failed_at")
    op.drop_column("eval_runs", "case_snapshot_json")
