"""Asset Library ORM model for reusable media stored via pluggable StorageProvider."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.canvas import Canvas


class Asset(TimestampMixin, Base):
    __tablename__ = "assets"
    __table_args__ = (Index("ix_assets_created_at", "created_at"),)

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("ast")
    )
    canvas_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("canvases.id", ondelete="SET NULL"), index=True, nullable=True
    )
    # image | video | audio | text | file
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    storage_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    object_key: Mapped[str] = mapped_column(String(512), index=True, nullable=False)
    public_url: Mapped[str] = mapped_column(Text, nullable=False)
    thumbnail_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    mime_type: Mapped[str] = mapped_column(String(128), default="application/octet-stream")
    file_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    meta: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    canvas: Mapped[Canvas | None] = relationship(
        "Canvas",
        foreign_keys=[canvas_id],
        lazy="raise",
        passive_deletes=True,
    )
