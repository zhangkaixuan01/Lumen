"""ORM model for Workflow Templates."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, JSONType, TimestampMixin, generate_id


class WorkflowTemplate(TimestampMixin, Base):
    __tablename__ = "workflow_templates"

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
