"""Small durable receipts for manual generation. Never store prompts or credentials here."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, generate_id


class DirectJob(TimestampMixin, Base):
    __tablename__ = "direct_jobs"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id", name="uq_direct_jobs_request"),
        Index(
            "uq_direct_jobs_active",
            "node_id",
            unique=True,
            postgresql_where=text("status IN ('queued','running')"),
            sqlite_where=text("status IN ('queued','running')"),
        ),
        Index("ix_direct_jobs_deadline", "status", "deadline"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: generate_id("ndir"))
    # A deleted node invalidates ownership forever, including after undo.
    node_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("canvas_nodes.id", ondelete="SET NULL"), index=True
    )
    user_id: Mapped[str] = mapped_column(String(64))
    request_id: Mapped[str] = mapped_column(String(96))
    payload_hash: Mapped[str] = mapped_column(String(64))
    input_hash: Mapped[str] = mapped_column(String(64))
    result_hash: Mapped[str | None] = mapped_column(String(64))
    poll_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16))
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
