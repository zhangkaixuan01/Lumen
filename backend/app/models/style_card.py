"""UserStyleCard ORM model for personal & team-shared Director/Art/Media Style Cards."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.team import Team
    from app.models.user import User


class UserStyleCard(TimestampMixin, Base):
    """Multi-tenant private or team-shared style / media-format knowledge card."""

    __tablename__ = "user_style_cards"
    __table_args__ = (
        CheckConstraint(
            "(space_type = 'personal' AND team_id IS NULL) "
            "OR (space_type = 'team' AND team_id IS NOT NULL)",
            name="ck_user_style_cards_space_team",
        ),
        CheckConstraint(
            "kind IN ('style', 'format')",
            name="ck_user_style_cards_kind",
        ),
        Index(
            "ix_user_style_cards_user_space_updated",
            "user_id",
            "space_type",
            "updated_at",
        ),
        Index(
            "ix_user_style_cards_team_updated",
            "team_id",
            "updated_at",
        ),
        Index(
            "ix_user_style_cards_category",
            "category",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("stl")
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    team_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("teams.id", ondelete="CASCADE"), nullable=True
    )
    # "personal" | "team"
    space_type: Mapped[str] = mapped_column(String(24), default="personal", nullable=False)
    # "style" | "format"
    kind: Mapped[str] = mapped_column(String(24), default="style", nullable=False)
    category: Mapped[str] = mapped_column(String(48), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    aliases: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)
    tags: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)
    summary_l0: Mapped[str] = mapped_column(String(320), default="", nullable=False)
    card_payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    preview_image_urls: Mapped[list[str]] = mapped_column(JSONType, default=list, nullable=False)
    forked_from_style_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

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
