"""Team and TeamMember ORM models for multi-team workspace isolation & membership."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.user import User


def generate_team_invite_code() -> str:
    """Generate a 128-bit CSPRNG team invite code preserving the `inv_` prefix."""
    return f"inv_{secrets.token_urlsafe(16)}"


class Team(TimestampMixin, Base):
    __tablename__ = "teams"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("tm")
    )
    owner_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    invite_code: Mapped[str | None] = mapped_column(
        String(64),
        unique=True,
        index=True,
        nullable=True,
        default=generate_team_invite_code,
    )

    owner: Mapped[User] = relationship(
        "User",
        foreign_keys=[owner_id],
        lazy="raise",
        passive_deletes=True,
    )


class TeamMember(TimestampMixin, Base):
    __tablename__ = "team_members"
    __table_args__ = (
        UniqueConstraint("team_id", "user_id", name="uq_team_members_team_user"),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("tmb")
    )
    team_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("teams.id", ondelete="CASCADE"), index=True, nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    role: Mapped[str] = mapped_column(String(32), default="member", nullable=False)

    team: Mapped[Team] = relationship(
        "Team",
        foreign_keys=[team_id],
        lazy="raise",
        passive_deletes=True,
    )
    user: Mapped[User] = relationship(
        "User",
        foreign_keys=[user_id],
        lazy="raise",
        passive_deletes=True,
    )
