"""Add hardening indexes (FKs, composite sort/filter, JSONB asset meta) and case-insensitive unique username.

Revision ID: 0007_hardening_indexes
Revises: 0006_agent_evals
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0007_hardening_indexes"
down_revision: str | None = "0006_agent_evals"
branch_labels: str | None = None
depends_on: str | None = None


def _drop_invalid_pg_index(bind: sa.Connection, idx_name: str) -> None:
    """Drop a leftover INVALID index in the current schema from an aborted CONCURRENTLY build."""
    is_invalid = bind.execute(
        sa.text(
            "SELECT 1 "
            "FROM pg_class c "
            "JOIN pg_index i ON i.indexrelid = c.oid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relname = :idx_name "
            "AND n.nspname = current_schema() "
            "AND i.indisvalid = false "
            "LIMIT 1"
        ),
        {"idx_name": idx_name},
    ).scalar()
    if is_invalid is not None:
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {idx_name}"))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    # 1. Pre-flight case-insensitive username collision check (before any autocommit DDL)
    if "users" in existing_tables:
        dups = bind.execute(
            sa.text(
                "SELECT lower(username) AS uname, count(*) AS cnt "
                "FROM users GROUP BY lower(username) HAVING count(*) > 1"
            )
        ).fetchall()
        if dups:
            collisions = ", ".join(f"{row[0]!r} ({row[1]}x)" for row in dups)
            raise RuntimeError(
                "Cannot create case-insensitive unique index uq_users_lower_username: "
                f"found case-colliding usernames in users table: {collisions}. "
                "Resolve or rename duplicate usernames before re-running Alembic upgrade."
            )

    # Index definitions: (table_name, index_name, is_unique, on_clause, pg_only)
    index_specs: tuple[tuple[str, str, bool, str, bool], ...] = (
        ("users", "uq_users_lower_username", True, "users (lower(username))", False),
        (
            "canvas_edges",
            "ix_canvas_edges_source_node_id",
            False,
            "canvas_edges (source_node_id)",
            False,
        ),
        (
            "canvas_edges",
            "ix_canvas_edges_target_node_id",
            False,
            "canvas_edges (target_node_id)",
            False,
        ),
        ("threads", "ix_threads_bound_node_id", False, "threads (bound_node_id)", False),
        (
            "task_items",
            "ix_task_items_target_node_id",
            False,
            "task_items (target_node_id)",
            False,
        ),
        (
            "messages",
            "ix_messages_thread_created",
            False,
            "messages (thread_id, created_at)",
            False,
        ),
        (
            "agent_runs",
            "ix_agent_runs_canvas_created",
            False,
            "agent_runs (canvas_id, created_at)",
            False,
        ),
        (
            "user_notifications",
            "ix_user_notifications_recipient_read_created",
            False,
            "user_notifications (recipient_user_id, is_read, created_at DESC)",
            False,
        ),
        ("assets", "ix_assets_created_at", False, "assets (created_at)", False),
        (
            "assets",
            "ix_assets_meta_user_created",
            False,
            "assets ((meta->>'user_id'), created_at DESC)",
            True,
        ),
        (
            "assets",
            "ix_assets_meta_team_created",
            False,
            "assets ((meta->>'team_id'), created_at DESC)",
            True,
        ),
    )

    if is_pg:
        with op.get_context().autocommit_block():
            ac_bind = op.get_bind()
            for table_name, idx_name, is_unique, on_clause, _pg_only in index_specs:
                if table_name not in existing_tables:
                    continue
                _drop_invalid_pg_index(ac_bind, idx_name)
                uniq_kw = "UNIQUE " if is_unique else ""
                op.execute(
                    sa.text(
                        f"CREATE {uniq_kw}INDEX CONCURRENTLY IF NOT EXISTS {idx_name} "
                        f"ON {on_clause}"
                    )
                )
    else:
        for table_name, idx_name, is_unique, on_clause, pg_only in index_specs:
            if pg_only or table_name not in existing_tables:
                continue
            uniq_kw = "UNIQUE " if is_unique else ""
            op.execute(
                sa.text(f"CREATE {uniq_kw}INDEX IF NOT EXISTS {idx_name} ON {on_clause}")
            )


def downgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    pg_only_indexes = (
        "ix_assets_meta_team_created",
        "ix_assets_meta_user_created",
    )
    shared_indexes = (
        "ix_assets_created_at",
        "ix_user_notifications_recipient_read_created",
        "ix_agent_runs_canvas_created",
        "ix_messages_thread_created",
        "ix_task_items_target_node_id",
        "ix_threads_bound_node_id",
        "ix_canvas_edges_target_node_id",
        "ix_canvas_edges_source_node_id",
        "uq_users_lower_username",
    )

    if is_pg:
        with op.get_context().autocommit_block():
            for idx_name in (*pg_only_indexes, *shared_indexes):
                op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {idx_name}"))
    else:
        for idx_name in shared_indexes:
            op.execute(sa.text(f"DROP INDEX IF EXISTS {idx_name}"))
