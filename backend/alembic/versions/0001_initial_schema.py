"""Initial baseline schema for Lumen AI-Native Canvas.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-28
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if "users" not in existing:
        op.create_table(
            "users",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("username", sa.String(length=64), nullable=False),
            sa.Column("nickname", sa.String(length=100), nullable=False),
            sa.Column("password_hash", sa.String(length=255), nullable=False),
            sa.Column("email", sa.String(length=255), nullable=True),
            sa.Column("phone", sa.String(length=32), nullable=True),
            sa.Column("avatar_url", sa.Text(), nullable=True),
            sa.Column("preferences", JSONType, nullable=False),
            sa.Column("provider_credentials", JSONType, nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_users_username", "users", ["username"], unique=True)
        op.create_index("ix_users_email", "users", ["email"])
        op.create_index("ix_users_phone", "users", ["phone"])

    if "teams" not in existing:
        op.create_table(
            "teams",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "owner_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.String(length=200), nullable=False),
            sa.Column("is_default", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_teams_owner_id", "teams", ["owner_id"])

    if "canvas_folders" not in existing:
        op.create_table(
            "canvas_folders",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("space_type", sa.String(length=16), nullable=False),
            sa.Column(
                "team_id",
                sa.String(length=64),
                sa.ForeignKey("teams.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("name", sa.String(length=200), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_canvas_folders_user_id", "canvas_folders", ["user_id"])
        op.create_index("ix_canvas_folders_space_type", "canvas_folders", ["space_type"])
        op.create_index("ix_canvas_folders_team_id", "canvas_folders", ["team_id"])

    if "canvases" not in existing:
        op.create_table(
            "canvases",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("space_type", sa.String(length=16), nullable=False),
            sa.Column(
                "team_id",
                sa.String(length=64),
                sa.ForeignKey("teams.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column(
                "folder_id",
                sa.String(length=64),
                sa.ForeignKey("canvas_folders.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("description", sa.Text(), nullable=False),
            sa.Column("cover_url", sa.Text(), nullable=True),
            sa.Column("viewport", JSONType, nullable=False),
            sa.Column("settings", JSONType, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_canvases_user_id", "canvases", ["user_id"])
        op.create_index("ix_canvases_space_type", "canvases", ["space_type"])
        op.create_index("ix_canvases_team_id", "canvases", ["team_id"])
        op.create_index("ix_canvases_folder_id", "canvases", ["folder_id"])

    if "canvas_nodes" not in existing:
        op.create_table(
            "canvas_nodes",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "canvas_id",
                sa.String(length=64),
                sa.ForeignKey("canvases.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("node_type", sa.String(length=32), nullable=False),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("execution_mode", sa.String(length=16), nullable=False),
            sa.Column("position_x", sa.Float(), nullable=False),
            sa.Column("position_y", sa.Float(), nullable=False),
            sa.Column("width", sa.Float(), nullable=True),
            sa.Column("height", sa.Float(), nullable=True),
            sa.Column("config", JSONType, nullable=False),
            sa.Column("output", JSONType, nullable=False),
            sa.Column("summary", sa.Text(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_canvas_nodes_canvas_id", "canvas_nodes", ["canvas_id"])

    if "canvas_edges" not in existing:
        op.create_table(
            "canvas_edges",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "canvas_id",
                sa.String(length=64),
                sa.ForeignKey("canvases.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "source_node_id",
                sa.String(length=64),
                sa.ForeignKey("canvas_nodes.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "target_node_id",
                sa.String(length=64),
                sa.ForeignKey("canvas_nodes.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("source_handle", sa.String(length=64), nullable=True),
            sa.Column("target_handle", sa.String(length=64), nullable=True),
            sa.Column("edge_meta", JSONType, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_canvas_edges_canvas_id", "canvas_edges", ["canvas_id"])

    if "threads" not in existing:
        op.create_table(
            "threads",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "canvas_id",
                sa.String(length=64),
                sa.ForeignKey("canvases.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("role", sa.String(length=32), nullable=False),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column(
                "bound_node_id",
                sa.String(length=64),
                sa.ForeignKey("canvas_nodes.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_threads_canvas_id", "threads", ["canvas_id"])

    if "messages" not in existing:
        op.create_table(
            "messages",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "thread_id",
                sa.String(length=64),
                sa.ForeignKey("threads.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("sender_role", sa.String(length=32), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("attachments", JSONType, nullable=False),
            sa.Column("metadata_json", JSONType, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_messages_thread_id", "messages", ["thread_id"])

    if "agent_runs" not in existing:
        op.create_table(
            "agent_runs",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "canvas_id",
                sa.String(length=64),
                sa.ForeignKey("canvases.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "thread_id",
                sa.String(length=64),
                sa.ForeignKey("threads.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("goal", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("summary", sa.Text(), nullable=False),
            sa.Column("state", JSONType, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_agent_runs_canvas_id", "agent_runs", ["canvas_id"])
        op.create_index("ix_agent_runs_thread_id", "agent_runs", ["thread_id"])
        op.create_index("ix_agent_runs_status", "agent_runs", ["status"])
    else:
        ar_cols = {c["name"] for c in inspector.get_columns("agent_runs")}
        if "state" not in ar_cols:
            default_json = sa.text("'{}'::jsonb") if is_pg else sa.text("'{}'")
            op.add_column(
                "agent_runs",
                sa.Column("state", JSONType, nullable=False, server_default=default_json),
            )
        ar_idx = {ix["name"] for ix in inspector.get_indexes("agent_runs")}
        if "ix_agent_runs_thread_id" not in ar_idx:
            op.create_index("ix_agent_runs_thread_id", "agent_runs", ["thread_id"])
        if "ix_agent_runs_status" not in ar_idx:
            op.create_index("ix_agent_runs_status", "agent_runs", ["status"])

    if "task_items" not in existing:
        op.create_table(
            "task_items",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "run_id",
                sa.String(length=64),
                sa.ForeignKey("agent_runs.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "canvas_id",
                sa.String(length=64),
                sa.ForeignKey("canvases.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "target_node_id",
                sa.String(length=64),
                sa.ForeignKey("canvas_nodes.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("instruction", sa.Text(), nullable=False),
            sa.Column("assigned_agent", sa.String(length=32), nullable=False),
            sa.Column("depends_on", JSONType, nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("progress", sa.Integer(), nullable=False),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("result_payload", JSONType, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_task_items_run_id", "task_items", ["run_id"])
        op.create_index("ix_task_items_canvas_id", "task_items", ["canvas_id"])
        op.create_index("ix_task_items_status", "task_items", ["status"])
    else:
        ti_idx = {ix["name"] for ix in inspector.get_indexes("task_items")}
        if "ix_task_items_status" not in ti_idx:
            op.create_index("ix_task_items_status", "task_items", ["status"])

    if "assets" not in existing:
        op.create_table(
            "assets",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "canvas_id",
                sa.String(length=64),
                sa.ForeignKey("canvases.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("media_type", sa.String(length=32), nullable=False),
            sa.Column("storage_provider", sa.String(length=32), nullable=False),
            sa.Column("object_key", sa.String(length=512), nullable=False),
            sa.Column("public_url", sa.Text(), nullable=False),
            sa.Column("thumbnail_url", sa.Text(), nullable=True),
            sa.Column("mime_type", sa.String(length=128), nullable=False),
            sa.Column("file_size", sa.BigInteger(), nullable=False),
            sa.Column("meta", JSONType, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_assets_canvas_id", "assets", ["canvas_id"])

    if "workflow_templates" not in existing:
        op.create_table(
            "workflow_templates",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=True,
            ),
            sa.Column("space_type", sa.String(length=16), nullable=False),
            sa.Column("name", sa.String(length=200), nullable=False),
            sa.Column("description", sa.Text(), nullable=False),
            sa.Column("cover_url", sa.Text(), nullable=True),
            sa.Column("graph_data", JSONType, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_workflow_templates_user_id", "workflow_templates", ["user_id"])


def downgrade() -> None:
    op.drop_table("workflow_templates")
    op.drop_table("assets")
    op.drop_table("task_items")
    op.drop_table("agent_runs")
    op.drop_table("messages")
    op.drop_table("threads")
    op.drop_table("canvas_edges")
    op.drop_table("canvas_nodes")
    op.drop_table("canvases")
    op.drop_table("canvas_folders")
    op.drop_table("teams")
    op.drop_table("users")
