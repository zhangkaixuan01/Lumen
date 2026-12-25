"""PostgreSQL indexes also installed by migrations 0004 through 0008."""

from sqlalchemy import Index, MetaData, func, literal_column, text


def register_pg_indexes(metadata: MetaData) -> None:
    def index(table, name, *expressions, where=None, unique=False, sqlite_where=None):
        target = metadata.tables[table]
        Index(
            name,
            *expressions,
            _table=target,
            unique=unique,
            info={"postgresql_only": sqlite_where is None},
            sqlite_where=text(sqlite_where) if sqlite_where else None,
            postgresql_where=text(where) if where else None,
        ).ddl_if(dialect="postgresql" if sqlite_where is None else ("postgresql", "sqlite"))

    tables = metadata.tables

    def desc(table, name):
        return tables[table].c[name].desc()

    index(
        "canvases",
        "ix_canvases_team_space_updated",
        "team_id",
        "space_type",
        desc("canvases", "updated_at"),
        where="team_id IS NOT NULL",
    )
    index(
        "canvases",
        "ix_canvases_folder_updated_id",
        "folder_id",
        desc("canvases", "updated_at"),
        desc("canvases", "id"),
        where="folder_id IS NOT NULL",
    )
    index("canvas_nodes", "ix_canvas_nodes_generating_partial", "updated_at", where="status = 'generating'")
    index("users", "uq_users_lower_username", func.lower(tables["users"].c.username), unique=True)
    index(
        "agent_runs",
        "ix_agent_runs_active_partial",
        "status",
        "canvas_id",
        desc("agent_runs", "updated_at"),
        where="status IN ('planning','running','waiting_generation','waiting_approval','queued')",
    )
    index(
        "task_items",
        "ix_task_items_active_partial",
        "status",
        "assigned_agent",
        "updated_at",
        where="status IN ('pending','ready','running')",
    )
    index(
        "task_items",
        "ix_task_items_running_requester_agent",
        text("(result_payload ->> 'requester_user_id')"),
        "assigned_agent",
        where="status = 'running'",
    )
    index("assets", "ix_assets_lower_object_key", func.lower(tables["assets"].c.object_key))
    for kind in ("team", "user"):
        index("assets", f"ix_assets_meta_{kind}_created", text(f"(meta ->> '{kind}_id')"), desc("assets", "created_at"))
    index(
        "workflow_templates",
        "ix_workflow_templates_team_created",
        text("(graph_data ->> 'team_id')"),
        desc("workflow_templates", "created_at"),
        where="space_type = 'team'",
    )
    index("usage_audit_logs", "ix_usage_audit_logs_running_partial", "started_at", where="status = 'running'")
    index(
        "usage_audit_logs",
        "ix_usage_audit_logs_folder_started",
        "folder_id",
        desc("usage_audit_logs", "started_at"),
        desc("usage_audit_logs", "id"),
        where="folder_id IS NOT NULL",
    )
    index(
        "edit_permission_requests",
        "ix_edit_perm_req_pending_lookup",
        "requester_user_id",
        "resource_type",
        "resource_id",
        desc("edit_permission_requests", "created_at"),
        where="status = 'pending'",
    )
    index(
        "user_notifications",
        "ix_user_notifications_edit_req_id",
        text("(payload ->> 'request_id')"),
        where="kind = 'edit_request'",
    )
    index(
        "agent_spec_versions",
        "uq_agent_spec_single_baseline",
        literal_column("(1)"),
        unique=True,
        where="is_baseline IS TRUE",
        sqlite_where="is_baseline = 1",
    )
    index(
        "eval_cases",
        "uq_eval_cases_source_audit_id",
        "source_audit_id",
        unique=True,
        where="source_audit_id IS NOT NULL",
        sqlite_where="source_audit_id IS NOT NULL",
    )
    index(
        "eval_runs",
        "uq_eval_runs_single_active",
        literal_column("(1)"),
        unique=True,
        where="status IN ('queued','running','cancelling')",
        sqlite_where="status IN ('queued','running','cancelling')",
    )
