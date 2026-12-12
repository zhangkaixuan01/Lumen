"""ORM models for Canvas/Folder edit permission grants, requests, and user notifications."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Boolean, ForeignKey, Index, String, Text, UniqueConstraint, desc
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, JSONType, TimestampMixin, generate_id


class EditPermissionGrant(TimestampMixin, Base):
    __tablename__ = "edit_permission_grants"
    __table_args__ = (
        UniqueConstraint(
            "resource_type",
            "resource_id",
            "grantee_user_id",
            name="uq_edit_grant_target_user",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("epg")
    )
    # "canvas" | "folder"
    resource_type: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    grantee_user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    granted_by_user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )


class EditPermissionRequest(TimestampMixin, Base):
    __tablename__ = "edit_permission_requests"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("epr")
    )
    # "canvas" | "folder"
    resource_type: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    requester_user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    owner_user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # "pending" | "approved" | "rejected"
    status: Mapped[str] = mapped_column(
        String(24), default="pending", index=True, nullable=False
    )
    resolved_scope: Mapped[str | None] = mapped_column(String(16), nullable=True)


class UserNotification(TimestampMixin, Base):
    __tablename__ = "user_notifications"
    __table_args__ = (
        Index(
            "ix_user_notifications_recipient_read_created",
            "recipient_user_id",
            "is_read",
            desc("created_at"),
        ),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("ntf")
    )
    recipient_user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    actor_user_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # "edit_request" | "edit_request_approved" | "edit_request_rejected" | "edit_permission_revoked" | "team_invited"
    kind: Mapped[str] = mapped_column(String(48), index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    body: Mapped[str] = mapped_column(Text, default="", nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
