"""Add team invite_code, team_members, edit permissions, and user_notifications tables.

Revision ID: 0003_team_collab_perms
Revises: 0002_add_folder_settings
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0003_team_collab_perms"
down_revision: str | None = "0002_add_folder_settings"
branch_labels: str | None = None
depends_on: str | None = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if "teams" in existing:
        team_cols = {c["name"] for c in inspector.get_columns("teams")}
        if "invite_code" not in team_cols:
            op.add_column("teams", sa.Column("invite_code", sa.String(length=64), nullable=True))
        team_indexes = {idx["name"] for idx in inspector.get_indexes("teams")}
        if "ix_teams_invite_code" not in team_indexes:
            op.create_index("ix_teams_invite_code", "teams", ["invite_code"], unique=True)

    if "team_members" not in existing:
        op.create_table(
            "team_members",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "team_id",
                sa.String(length=64),
                sa.ForeignKey("teams.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("role", sa.String(length=32), nullable=False, server_default="member"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("team_id", "user_id", name="uq_team_members_team_user"),
        )
        op.create_index("ix_team_members_team_id", "team_members", ["team_id"])
        op.create_index("ix_team_members_user_id", "team_members", ["user_id"])

    if "edit_permission_grants" not in existing:
        op.create_table(
            "edit_permission_grants",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("resource_type", sa.String(length=16), nullable=False),
            sa.Column("resource_id", sa.String(length=64), nullable=False),
            sa.Column(
                "grantee_user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "granted_by_user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint(
                "resource_type",
                "resource_id",
                "grantee_user_id",
                name="uq_edit_grant_target_user",
            ),
        )
        op.create_index(
            "ix_edit_permission_grants_resource_type",
            "edit_permission_grants",
            ["resource_type"],
        )
        op.create_index(
            "ix_edit_permission_grants_resource_id",
            "edit_permission_grants",
            ["resource_id"],
        )
        op.create_index(
            "ix_edit_permission_grants_grantee_user_id",
            "edit_permission_grants",
            ["grantee_user_id"],
        )

    if "edit_permission_requests" not in existing:
        op.create_table(
            "edit_permission_requests",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column("resource_type", sa.String(length=16), nullable=False),
            sa.Column("resource_id", sa.String(length=64), nullable=False),
            sa.Column(
                "requester_user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "owner_user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("message", sa.Text(), nullable=False, server_default=""),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="pending"),
            sa.Column("resolved_scope", sa.String(length=16), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index(
            "ix_edit_permission_requests_resource_type",
            "edit_permission_requests",
            ["resource_type"],
        )
        op.create_index(
            "ix_edit_permission_requests_resource_id",
            "edit_permission_requests",
            ["resource_id"],
        )
        op.create_index(
            "ix_edit_permission_requests_requester_user_id",
            "edit_permission_requests",
            ["requester_user_id"],
        )
        op.create_index(
            "ix_edit_permission_requests_owner_user_id",
            "edit_permission_requests",
            ["owner_user_id"],
        )
        op.create_index(
            "ix_edit_permission_requests_status",
            "edit_permission_requests",
            ["status"],
        )

    if "user_notifications" not in existing:
        default_json = sa.text("'{}'::jsonb") if is_pg else sa.text("'{}'")
        default_false = sa.text("false") if is_pg else sa.text("0")
        op.create_table(
            "user_notifications",
            sa.Column("id", sa.String(length=64), primary_key=True),
            sa.Column(
                "recipient_user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "actor_user_id",
                sa.String(length=64),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("kind", sa.String(length=48), nullable=False),
            sa.Column("title", sa.String(length=240), nullable=False),
            sa.Column("body", sa.Text(), nullable=False, server_default=""),
            sa.Column("payload", JSONType, nullable=False, server_default=default_json),
            sa.Column("is_read", sa.Boolean(), nullable=False, server_default=default_false),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index(
            "ix_user_notifications_recipient_user_id",
            "user_notifications",
            ["recipient_user_id"],
        )
        op.create_index("ix_user_notifications_kind", "user_notifications", ["kind"])
        op.create_index("ix_user_notifications_is_read", "user_notifications", ["is_read"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    for tbl in (
        "user_notifications",
        "edit_permission_requests",
        "edit_permission_grants",
        "team_members",
    ):
        if tbl in existing:
            op.drop_table(tbl)

    if "teams" in existing:
        team_indexes = {idx["name"] for idx in inspector.get_indexes("teams")}
        if "ix_teams_invite_code" in team_indexes:
            op.drop_index("ix_teams_invite_code", table_name="teams")
        team_cols = {c["name"] for c in inspector.get_columns("teams")}
        if "invite_code" in team_cols:
            op.drop_column("teams", "invite_code")
