"""Append-only UsageAuditLog ORM model for model invocation auditing, billing, and vendor reconciliation."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.canvas import Canvas
    from app.models.evals import AgentSpecVersion
    from app.models.folder import CanvasFolder
    from app.models.team import Team
    from app.models.user import User


class UsageAuditLog(TimestampMixin, Base):
    __tablename__ = "usage_audit_logs"
    __table_args__ = (
        Index("ix_audit_user_started", "user_id", "started_at"),
        Index("ix_audit_team_started", "team_id", "started_at"),
        Index("ix_audit_canvas_started", "canvas_id", "started_at"),
        Index("ix_audit_cat_started", "category", "started_at"),
        # Historical note: despite the "_desc" name, this index was created ASC in migration 0005
        # and is intentionally kept ASC here to preserve Alembic migration compatibility.
        Index("ix_audit_started_desc", "started_at"),
        Index("ix_audit_vendor_task_id", "vendor_task_id"),
        Index("ix_audit_vendor_req_id", "vendor_request_id"),
        Index("ix_audit_client_ip", "client_ip", "started_at"),
        Index("ix_audit_run_id", "run_id"),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("aud")
    )
    # running | success | failed | cancelled
    status: Mapped[str] = mapped_column(String(24), default="running", nullable=False)

    # Actor & network origin
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    username_snapshot: Mapped[str | None] = mapped_column(String(100), nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Workspace / project (folder) / canvas / node / run snapshots (survive cascade deletes)
    space_type: Mapped[str] = mapped_column(String(16), default="personal", nullable=False)
    team_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("teams.id", ondelete="SET NULL"), nullable=True
    )
    team_name_snapshot: Mapped[str | None] = mapped_column(String(200), nullable=True)
    folder_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("canvas_folders.id", ondelete="SET NULL"), nullable=True
    )
    folder_name_snapshot: Mapped[str | None] = mapped_column(String(200), nullable=True)
    canvas_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("canvases.id", ondelete="SET NULL"), nullable=True
    )
    canvas_title_snapshot: Mapped[str | None] = mapped_column(String(200), nullable=True)
    node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    node_title_snapshot: Mapped[str | None] = mapped_column(String(200), nullable=True)
    thread_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_item_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_spec_version_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("agent_spec_versions.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )

    # Invocation classification & model identity
    # agent_chat | text_gen | vlm | image | video | audio | asr | web_search | polish
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)

    # Third-party platform reconciliation IDs
    vendor_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    vendor_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    parent_vendor_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # Sanitized inputs, parameters, outputs, and errors
    input_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    output_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Key attribution, raw vendor usage meters, and exact/estimated CNY cost
    # platform | byok
    key_source: Mapped[str] = mapped_column(String(16), default="platform", nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reasoning_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    billing_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    media_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    duration_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    vendor_usage: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), default=Decimal("0.000000"), nullable=False
    )
    # exact_usage | estimated | zero
    cost_basis: Mapped[str] = mapped_column(String(24), default="zero", nullable=False)
    pricing_detail: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    # Timestamps & latency
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_token_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    user: Mapped[User | None] = relationship(
        "User",
        foreign_keys=[user_id],
        lazy="raise",
        passive_deletes=True,
    )
    team: Mapped[Team | None] = relationship(
        "Team",
        foreign_keys=[team_id],
        lazy="raise",
        passive_deletes=True,
    )
    folder: Mapped[CanvasFolder | None] = relationship(
        "CanvasFolder",
        foreign_keys=[folder_id],
        lazy="raise",
        passive_deletes=True,
    )
    canvas: Mapped[Canvas | None] = relationship(
        "Canvas",
        foreign_keys=[canvas_id],
        lazy="raise",
        passive_deletes=True,
    )
    agent_spec_version: Mapped[AgentSpecVersion | None] = relationship(
        "AgentSpecVersion",
        foreign_keys=[agent_spec_version_id],
        lazy="raise",
        passive_deletes=True,
    )
