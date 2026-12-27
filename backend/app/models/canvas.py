"""Canvas, CanvasNode, and CanvasEdge ORM models."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, Float, ForeignKey, Index, Integer, String, Text, desc
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.folder import CanvasFolder
    from app.models.team import Team
    from app.models.user import User


class Canvas(TimestampMixin, Base):
    __tablename__ = "canvases"
    __table_args__ = (Index("ix_canvases_user_space_updated", "user_id", "space_type", desc("updated_at")),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: generate_id("cvs"))
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=True
    )
    # personal | team
    space_type: Mapped[str] = mapped_column(String(16), default="personal", index=True, nullable=False)
    team_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("teams.id", ondelete="CASCADE"), index=True, nullable=True
    )
    folder_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("canvas_folders.id", ondelete="CASCADE"), index=True, nullable=True
    )
    title: Mapped[str] = mapped_column(String(200), default="未命名画布", nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    cover_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    viewport: Mapped[dict[str, Any]] = mapped_column(
        JSONType, default=lambda: {"x": 0, "y": 0, "zoom": 1}, nullable=False
    )
    settings: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    nodes: Mapped[list[CanvasNode]] = relationship(
        back_populates="canvas",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )
    edges: Mapped[list[CanvasEdge]] = relationship(
        back_populates="canvas",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="CanvasEdge.created_at, CanvasEdge.id",
    )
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


class CanvasNode(TimestampMixin, Base):
    __tablename__ = "canvas_nodes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: generate_id("nod"))
    canvas_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("canvases.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # text | image | video | audio
    node_type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    # idle (未做) | queued | planning | generating | needs_review | done | failed
    status: Mapped[str] = mapped_column(String(32), default="idle", nullable=False)
    # manual (自己写提示词) | agent (让 Agent 开始)
    execution_mode: Mapped[str] = mapped_column(String(16), default="manual", nullable=False)

    position_x: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    position_y: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    width: Mapped[float | None] = mapped_column(Float, nullable=True)
    height: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Model config, prompt, generation params, etc.
    config: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    # Generated output metadata (text content, asset_id, url, thumbnail_url, duration, etc.)
    output: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)

    canvas: Mapped[Canvas] = relationship(back_populates="nodes", lazy="raise")


class CanvasEdge(TimestampMixin, Base):
    __tablename__ = "canvas_edges"
    __table_args__ = (Index("ix_canvas_edges_canvas_created_id", "canvas_id", "created_at", "id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: generate_id("edg"))
    canvas_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("canvases.id", ondelete="CASCADE"), index=True, nullable=False
    )
    source_node_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("canvas_nodes.id", ondelete="CASCADE"), index=True, nullable=False
    )
    target_node_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("canvas_nodes.id", ondelete="CASCADE"), index=True, nullable=False
    )
    source_handle: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_handle: Mapped[str | None] = mapped_column(String(64), nullable=True)
    edge_meta: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    canvas: Mapped[Canvas] = relationship(back_populates="edges", lazy="raise")
    # Declare FK-backed relationships to `CanvasNode` (non-loading, passive on DB CASCADE)
    # so SQLAlchemy's Unit-Of-Work topological sort ALWAYS inserts `canvas_nodes` BEFORE
    # `canvas_edges` (and deletes `canvas_edges` BEFORE `canvas_nodes`) within a single flush/commit
    # on strict-FK databases like PostgreSQL — even when scalar `source_node_id`/`target_node_id`
    # are assigned without an intermediate `await db.flush()`.
    source_node: Mapped[CanvasNode] = relationship(
        foreign_keys=[source_node_id],
        lazy="raise",
        passive_deletes=True,
    )
    target_node: Mapped[CanvasNode] = relationship(
        foreign_keys=[target_node_id],
        lazy="raise",
        passive_deletes=True,
    )


class CanvasDeletion(TimestampMixin, Base):
    """Short-lived, server-only undo data. Never derive a restored node from a slim bootstrap."""

    __tablename__ = "canvas_deletions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    canvas_id: Mapped[str] = mapped_column(ForeignKey("canvases.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    restored: Mapped[bool] = mapped_column(default=False, nullable=False)
    __table_args__ = (Index("ix_canvas_deletions_created_at", "created_at"),)


class CanvasSyncRequest(TimestampMixin, Base):
    """Commit alongside manual edits. Retain only until a notification succeeds."""

    __tablename__ = "canvas_sync_requests"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: generate_id("sync"))
    canvas_id: Mapped[str] = mapped_column(ForeignKey("canvases.id", ondelete="CASCADE"))
    __table_args__ = (
        Index("ix_canvas_sync_requests_created_at", "created_at"),
        Index("ix_canvas_sync_requests_canvas_created", "canvas_id", "created_at"),
    )


class CanvasEditRevision(Base):
    """Last manual graph edit committed per canvas. No row means revision zero."""

    __tablename__ = "canvas_edit_revisions"

    canvas_id: Mapped[str] = mapped_column(ForeignKey("canvases.id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
