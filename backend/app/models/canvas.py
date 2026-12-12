"""Canvas, CanvasNode, and CanvasEdge ORM models."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id


class Canvas(TimestampMixin, Base):
    __tablename__ = "canvases"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("cvs")
    )
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=True
    )
    # personal | team
    space_type: Mapped[str] = mapped_column(
        String(16), default="personal", index=True, nullable=False
    )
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
        back_populates="canvas", cascade="all, delete-orphan"
    )
    edges: Mapped[list[CanvasEdge]] = relationship(
        back_populates="canvas",
        cascade="all, delete-orphan",
        order_by="CanvasEdge.created_at, CanvasEdge.id",
    )


class CanvasNode(TimestampMixin, Base):
    __tablename__ = "canvas_nodes"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("nod")
    )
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

    canvas: Mapped[Canvas] = relationship(back_populates="nodes")


class CanvasEdge(TimestampMixin, Base):
    __tablename__ = "canvas_edges"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("edg")
    )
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

    canvas: Mapped[Canvas] = relationship(back_populates="edges")
