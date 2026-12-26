"""Retain manual request keys even when their node is deleted and restored."""

import sqlalchemy as sa

from alembic import op

revision = "0015_detach_receipts"
down_revision = "0014_direct_jobs"
branch_labels = None
depends_on = None

# PostgreSQL's implicit name. Supply the same name when reflecting SQLite's
# anonymous 0014 constraint so batch mode can replace it without losing rows.
_FK = "direct_jobs_node_id_fkey"


def _replace_link(*, detach: bool) -> None:
    with op.batch_alter_table("direct_jobs", naming_convention={"fk": _FK}) as batch:
        batch.drop_constraint(_FK, type_="foreignkey")
        batch.alter_column("node_id", existing_type=sa.String(64), nullable=detach)
        batch.create_foreign_key(_FK, "canvas_nodes", ["node_id"], ["id"], ondelete="SET NULL" if detach else "CASCADE")


def upgrade() -> None:
    _replace_link(detach=True)


def downgrade() -> None:
    # 0014 requires a live parent and cannot represent invalidated requests.
    op.execute("DELETE FROM direct_jobs WHERE node_id IS NULL")
    _replace_link(detach=False)
