"""Add users.is_admin (promoting existing admin) and usage_audit_logs table with indexes.

Revision ID: 0005_usage_audit_logs
Revises: 0004_asset_object_key_indexes
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0005_usage_audit_logs"
down_revision: str | None = "0004_asset_object_key_indexes"
branch_labels: str | None = None
depends_on: str | None = None


def _json_type() -> sa.JSON:
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 1. Add users.is_admin & users.must_change_password, and promote existing 'admin' account
    if "users" in existing_tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "is_admin" not in user_cols:
            op.add_column(
                "users",
                sa.Column(
                    "is_admin",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                ),
            )
            op.execute(
                sa.text(
                    "UPDATE users SET is_admin = :flag "
                    "WHERE lower(username) = 'admin' "
                    "AND NOT EXISTS (SELECT 1 FROM users WHERE is_admin = :flag)"
                ).bindparams(flag=True)
            )
        if "must_change_password" not in user_cols:
            op.add_column(
                "users",
                sa.Column(
                    "must_change_password",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                ),
            )

    # 2. Create usage_audit_logs table
    if "usage_audit_logs" not in existing_tables:
        op.create_table(
            "usage_audit_logs",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="running"),
            sa.Column(
                "user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("username_snapshot", sa.String(length=100), nullable=True),
            sa.Column("client_ip", sa.String(length=64), nullable=True),
            sa.Column("space_type", sa.String(length=16), nullable=False, server_default="personal"),
            sa.Column(
                "team_id",
                sa.String(length=64),
                sa.ForeignKey("teams.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("team_name_snapshot", sa.String(length=200), nullable=True),
            sa.Column(
                "folder_id",
                sa.String(length=64),
                sa.ForeignKey("canvas_folders.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("folder_name_snapshot", sa.String(length=200), nullable=True),
            sa.Column(
                "canvas_id",
                sa.String(length=64),
                sa.ForeignKey("canvases.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("canvas_title_snapshot", sa.String(length=200), nullable=True),
            sa.Column("node_id", sa.String(length=64), nullable=True),
            sa.Column("node_title_snapshot", sa.String(length=200), nullable=True),
            sa.Column("thread_id", sa.String(length=64), nullable=True),
            sa.Column("run_id", sa.String(length=64), nullable=True),
            sa.Column("task_item_id", sa.String(length=64), nullable=True),
            sa.Column("category", sa.String(length=32), nullable=False),
            sa.Column("action", sa.String(length=64), nullable=True),
            sa.Column("provider", sa.String(length=32), nullable=False),
            sa.Column("model_id", sa.String(length=128), nullable=False),
            sa.Column("vendor_task_id", sa.String(length=128), nullable=True),
            sa.Column("vendor_request_id", sa.String(length=128), nullable=True),
            sa.Column("parent_vendor_task_id", sa.String(length=128), nullable=True),
            sa.Column("input_summary", sa.Text(), nullable=True),
            sa.Column("input_payload", _json_type(), nullable=False),
            sa.Column("params", _json_type(), nullable=False),
            sa.Column("output_summary", sa.Text(), nullable=True),
            sa.Column("output_payload", _json_type(), nullable=False),
            sa.Column("error_code", sa.String(length=64), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("key_source", sa.String(length=16), nullable=False, server_default="platform"),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("reasoning_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("billing_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("media_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("duration_sec", sa.Float(), nullable=True),
            sa.Column("vendor_usage", _json_type(), nullable=False),
            sa.Column("cost_cny", sa.Numeric(12, 6), nullable=False, server_default="0.000000"),
            sa.Column("cost_basis", sa.String(length=24), nullable=False, server_default="zero"),
            sa.Column("pricing_detail", _json_type(), nullable=False),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("latency_ms", sa.Integer(), nullable=True),
            sa.Column("first_token_ms", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    existing_indexes = {idx["name"] for idx in inspector.get_indexes("usage_audit_logs")}
    for name, cols in (
        ("ix_audit_user_started", ["user_id", "started_at"]),
        ("ix_audit_team_started", ["team_id", "started_at"]),
        ("ix_audit_canvas_started", ["canvas_id", "started_at"]),
        ("ix_audit_cat_started", ["category", "started_at"]),
        ("ix_audit_started_desc", ["started_at"]),
        ("ix_audit_vendor_task_id", ["vendor_task_id"]),
        ("ix_audit_vendor_req_id", ["vendor_request_id"]),
        ("ix_audit_client_ip", ["client_ip", "started_at"]),
        ("ix_audit_run_id", ["run_id"]),
    ):
        if name not in existing_indexes:
            op.create_index(name, "usage_audit_logs", cols)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "usage_audit_logs" in existing_tables:
        op.drop_table("usage_audit_logs")

    if "users" in existing_tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "must_change_password" in user_cols:
            op.drop_column("users", "must_change_password")
        if "is_admin" in user_cols:
            op.drop_column("users", "is_admin")
