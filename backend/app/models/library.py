"""ORM model for Workflow Templates."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index, String, Text, desc
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.user import User


class WorkflowTemplate(TimestampMixin, Base):
    __tablename__ = "workflow_templates"
    __table_args__ = (
        Index("ix_workflow_templates_space_created", "space_type", desc("created_at")),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("tpl")
    )
    user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=True
    )
    # personal | team | public
    space_type: Mapped[str] = mapped_column(String(16), default="personal", nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    cover_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # {"nodes": [...], "edges": [...]}
    graph_data: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    user: Mapped[User | None] = relationship(
        "User",
        foreign_keys=[user_id],
        lazy="raise",
        passive_deletes=True,
    )
