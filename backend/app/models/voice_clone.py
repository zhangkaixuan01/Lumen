"""UserVoiceClone ORM model for personal BYOK voice cloning cache & cloud quota management."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.user import User


class UserVoiceClone(TimestampMixin, Base):
    """Per-user enrolled voice clone cache (strictly isolated by `user_id` for Team BYOK)."""

    __tablename__ = "user_voice_clones"
    __table_args__ = (
        Index("ix_user_voice_clones_user_status", "user_id", "status"),
        Index(
            "ix_user_voice_clones_user_vendor_voice",
            "user_id",
            "provider",
            "vendor_voice_id",
        ),
        Index(
            "uq_user_voice_clones_active_sha_ds",
            "user_id",
            "provider",
            "target_model",
            "source_audio_sha256",
            unique=True,
            postgresql_where=text("status IN ('enrolling', 'ready') AND provider != 'volcengine'"),
            sqlite_where=text("status IN ('enrolling', 'ready') AND provider != 'volcengine'"),
        ),
        Index(
            "uq_user_voice_clones_active_sha_volc",
            "user_id",
            "provider",
            "target_model",
            "source_audio_sha256",
            "vendor_voice_id",
            unique=True,
            postgresql_where=text("status IN ('enrolling', 'ready') AND provider = 'volcengine'"),
            sqlite_where=text("status IN ('enrolling', 'ready') AND provider = 'volcengine'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: generate_id("vcl"))
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # "dashscope" | "volcengine"
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    # Canonical bare target model ID, e.g. "cosyvoice-v3-flash", "qwen3-tts-vc-realtime-2026-01-15", "seed-icl-2.0"
    target_model: Mapped[str] = mapped_column(String(128), nullable=False)
    # Enrolled vendor voice / speaker ID (e.g. DashScope voice ID or Volcengine "S_...")
    vendor_voice_id: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    name: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    # SHA-256 hex digest of preprocessed 24kHz mono 16-bit PCM WAV sample
    source_audio_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_asset_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_audio_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_duration_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    # "enrolling" | "ready" | "failed" | "deleting" | "delete_pending" | "deleted"
    status: Mapped[str] = mapped_column(String(24), default="enrolling", nullable=False)
    train_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    meta: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)

    user: Mapped[User] = relationship(
        "User",
        foreign_keys=[user_id],
        lazy="raise",
        passive_deletes=True,
    )
