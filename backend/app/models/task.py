"""AgentRun & TaskItem ORM models — the Single Source of Truth (SSOT) for the Unified Canvas Agent."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, desc, event, inspect
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.canvas import Canvas, CanvasNode
    from app.models.evals import AgentSpecVersion
    from app.models.thread import Thread


class AgentRun(TimestampMixin, Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        Index("ix_agent_runs_canvas_created", "canvas_id", "created_at"),
        Index("ix_agent_runs_thread_status_created", "thread_id", "status", desc("created_at")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: generate_id("run"))
    canvas_id: Mapped[str] = mapped_column(String(64), ForeignKey("canvases.id", ondelete="CASCADE"), nullable=False)
    thread_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("threads.id", ondelete="SET NULL"), index=True, nullable=True
    )
    agent_spec_version_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("agent_spec_versions.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    # planning | running | waiting_generation | waiting_approval | completed | failed | cancelled
    status: Mapped[str] = mapped_column(String(32), default="planning", nullable=False)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True, nullable=True)
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    state: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    tasks: Mapped[list[TaskItem]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )
    canvas: Mapped[Canvas] = relationship(
        "Canvas",
        foreign_keys=[canvas_id],
        lazy="raise",
        passive_deletes=True,
    )
    thread: Mapped[Thread | None] = relationship(
        "Thread",
        foreign_keys=[thread_id],
        lazy="raise",
        passive_deletes=True,
    )
    agent_spec_version: Mapped[AgentSpecVersion | None] = relationship(
        "AgentSpecVersion",
        foreign_keys=[agent_spec_version_id],
        lazy="raise",
        passive_deletes=True,
    )


@event.listens_for(AgentRun, "before_insert")
@event.listens_for(AgentRun, "before_update")
def _record_failure_time(_mapper: Any, _connection: Any, run: AgentRun) -> None:
    """Do not count late billing, editing or review updates as new failures."""
    if inspect(run).attrs.status.history.has_changes():
        run.failed_at = datetime.now(UTC) if run.status == "failed" else None


class TaskItem(TimestampMixin, Base):
    __tablename__ = "task_items"
    __table_args__ = (Index("ix_task_items_run_created", "run_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: generate_id("tsk"))
    run_id: Mapped[str] = mapped_column(String(64), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False)
    canvas_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("canvases.id", ondelete="CASCADE"), index=True, nullable=False
    )
    target_node_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("canvas_nodes.id", ondelete="SET NULL"), index=True, nullable=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    instruction: Mapped[str] = mapped_column(Text, nullable=False)
    # text_agent | image_agent | video_agent | audio_agent
    assigned_agent: Mapped[str] = mapped_column(String(32), nullable=False)
    depends_on: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)

    # pending | ready | running | completed | failed | cancelled
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    progress: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    run: Mapped[AgentRun] = relationship(back_populates="tasks", lazy="raise")
    canvas: Mapped[Canvas] = relationship(
        "Canvas",
        foreign_keys=[canvas_id],
        lazy="raise",
        passive_deletes=True,
    )
    target_node: Mapped[CanvasNode | None] = relationship(
        "CanvasNode",
        foreign_keys=[target_node_id],
        lazy="raise",
        passive_deletes=True,
    )
