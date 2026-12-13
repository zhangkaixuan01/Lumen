"""CanvasFolder ORM model for organizing canvases across personal and team workspaces."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.team import Team
    from app.models.user import User


class CanvasFolder(TimestampMixin, Base):
    __tablename__ = "canvas_folders"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("fld")
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # personal | team
    space_type: Mapped[str] = mapped_column(
        String(16), default="personal", index=True, nullable=False
    )
    team_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("teams.id", ondelete="CASCADE"), index=True, nullable=True
    )
    name: Mapped[str] = mapped_column(String(200), default="未命名文件夹", nullable=False)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    user: Mapped[User] = relationship(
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
