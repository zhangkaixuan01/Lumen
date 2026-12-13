"""Add performance indexes (partial active/sweep, composite sort/filter, JSONB expression) and drop redundant indexes.

Revision ID: 0008_performance_indexes
Revises: 0007_hardening_indexes
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0008_performance_indexes"
down_revision: str | None = "0007_hardening_indexes"
branch_labels: str | None = None
depends_on: str | None = None

# Index definitions: (table_name, index_name, on_clause, pg_only)
_NEW_INDEX_SPECS: tuple[tuple[str, str, str, bool], ...] = (
    (
        "canvas_nodes",
        "ix_canvas_nodes_generating_partial",
        "canvas_nodes (updated_at) WHERE status = 'generating'",
        True,
    ),
    (
        "usage_audit_logs",
        "ix_usage_audit_logs_running_partial",
        "usage_audit_logs (started_at) WHERE status = 'running'",
        True,
    ),
    (
        "usage_audit_logs",
        "ix_usage_audit_logs_folder_started",
        "usage_audit_logs (folder_id, started_at DESC, id DESC) WHERE folder_id IS NOT NULL",
        True,
    ),
    (
        "agent_runs",
        "ix_agent_runs_active_partial",
        "agent_runs (status, canvas_id, updated_at DESC) "
        "WHERE status IN ('planning','running','waiting_generation','waiting_approval','queued')",
        True,
    ),
    (
        "agent_runs",
        "ix_agent_runs_thread_status_created",
        "agent_runs (thread_id, status, created_at DESC)",
        False,
    ),
    (
        "task_items",
        "ix_task_items_active_partial",
        "task_items (status, assigned_agent, updated_at) WHERE status IN ('pending','ready','running')",
        True,
    ),
    (
        "task_items",
        "ix_task_items_run_created",
        "task_items (run_id, created_at)",
        False,
    ),
    (
        "task_items",
        "ix_task_items_running_requester_agent",
        "task_items ((result_payload->>'requester_user_id'), assigned_agent) WHERE status = 'running'",
        True,
    ),
    (
        "canvases",
        "ix_canvases_user_space_updated",
        "canvases (user_id, space_type, updated_at DESC)",
        False,
    ),
    (
        "canvases",
        "ix_canvases_team_space_updated",
        "canvases (team_id, space_type, updated_at DESC) WHERE team_id IS NOT NULL",
        True,
    ),
    (
        "canvases",
        "ix_canvases_folder_updated_id",
        "canvases (folder_id, updated_at DESC, id DESC) WHERE folder_id IS NOT NULL",
        True,
    ),
    (
        "canvas_edges",
        "ix_canvas_edges_canvas_created_id",
        "canvas_edges (canvas_id, created_at, id)",
        False,
    ),
    (
        "edit_permission_requests",
        "ix_edit_perm_req_pending_lookup",
        "edit_permission_requests (requester_user_id, resource_type, resource_id, created_at DESC) "
        "WHERE status = 'pending'",
        True,
    ),
    (
        "user_notifications",
        "ix_user_notifications_recipient_created",
        "user_notifications (recipient_user_id, created_at DESC)",
        False,
    ),
    (
        "user_notifications",
        "ix_user_notifications_edit_req_id",
        "user_notifications ((payload->>'request_id')) WHERE kind = 'edit_request'",
        True,
    ),
    (
        "workflow_templates",
        "ix_workflow_templates_team_created",
        "workflow_templates ((graph_data->>'team_id'), created_at DESC) WHERE space_type = 'team'",
        True,
    ),
    (
        "workflow_templates",
        "ix_workflow_templates_space_created",
        "workflow_templates (space_type, created_at DESC)",
        False,
    ),
)

# Redundant single-column indexes superseded by composite/partial indexes: (table_name, index_name, on_clause)
_REDUNDANT_INDEX_SPECS: tuple[tuple[str, str, str], ...] = (
    ("agent_runs", "ix_agent_runs_canvas_id", "agent_runs (canvas_id)"),
    ("agent_runs", "ix_agent_runs_status", "agent_runs (status)"),
    ("task_items", "ix_task_items_run_id", "task_items (run_id)"),
    ("task_items", "ix_task_items_status", "task_items (status)"),
    ("messages", "ix_messages_thread_id", "messages (thread_id)"),
)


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

    if is_pg:
        with op.get_context().autocommit_block():
            ac_bind = op.get_bind()
            # 1. Create replacement & new indexes first so queries stay indexed throughout rollout
            for table_name, idx_name, on_clause, _pg_only in _NEW_INDEX_SPECS:
                if table_name not in existing_tables:
                    continue
                _drop_invalid_pg_index(ac_bind, idx_name)
                op.execute(sa.text(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {idx_name} ON {on_clause}"))
            # 2. Drop redundant single-column indexes
            for _table_name, idx_name, _on_clause in _REDUNDANT_INDEX_SPECS:
                op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {idx_name}"))
    else:
        for table_name, idx_name, on_clause, pg_only in _NEW_INDEX_SPECS:
            if pg_only or table_name not in existing_tables:
                continue
            op.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {on_clause}"))
        for _table_name, idx_name, _on_clause in _REDUNDANT_INDEX_SPECS:
            op.execute(sa.text(f"DROP INDEX IF EXISTS {idx_name}"))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if is_pg:
        with op.get_context().autocommit_block():
            ac_bind = op.get_bind()
            # 1. Restore previously dropped single-column indexes before removing replacements
            for table_name, idx_name, on_clause in _REDUNDANT_INDEX_SPECS:
                if table_name not in existing_tables:
                    continue
                _drop_invalid_pg_index(ac_bind, idx_name)
                op.execute(sa.text(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {idx_name} ON {on_clause}"))
            # 2. Drop all new 0008 indexes
            for _table_name, idx_name, _on_clause, _pg_only in reversed(_NEW_INDEX_SPECS):
                op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {idx_name}"))
    else:
        for table_name, idx_name, on_clause in _REDUNDANT_INDEX_SPECS:
            if table_name not in existing_tables:
                continue
            op.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {on_clause}"))
        for _table_name, idx_name, _on_clause, pg_only in reversed(_NEW_INDEX_SPECS):
            if pg_only:
                continue
            op.execute(sa.text(f"DROP INDEX IF EXISTS {idx_name}"))
