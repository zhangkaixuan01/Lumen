"""Thread (默认主对话 / 独立对话线程) and Message ORM models."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.canvas import Canvas, CanvasNode


class Thread(TimestampMixin, Base):
    __tablename__ = "threads"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("thd")
    )
    canvas_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("canvases.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # reception_desk (默认主对话) | general (独立新对话线程)
    role: Mapped[str] = mapped_column(String(32), default="general", nullable=False)
    title: Mapped[str] = mapped_column(String(200), default="主对话", nullable=False)
    bound_node_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("canvas_nodes.id", ondelete="SET NULL"), index=True, nullable=True
    )

    messages: Mapped[list[Message]] = relationship(
        back_populates="thread",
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
    bound_node: Mapped[CanvasNode | None] = relationship(
        "CanvasNode",
        foreign_keys=[bound_node_id],
        lazy="raise",
        passive_deletes=True,
    )


class Message(TimestampMixin, Base):
    __tablename__ = "messages"
    __table_args__ = (Index("ix_messages_thread_created", "thread_id", "created_at"),)

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("msg")
    )
    thread_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("threads.id", ondelete="CASCADE"), nullable=False
    )
    # user | assistant | system | tool
    sender_role: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    thread: Mapped[Thread] = relationship(back_populates="messages", lazy="raise")
