"""UserMcpConnector ORM model for personal BYOK remote HTTP MCP server configurations."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, JSONType, TimestampMixin, generate_id

if TYPE_CHECKING:
    from app.models.user import User


class UserMcpConnector(TimestampMixin, Base):
    __tablename__ = "user_mcp_connectors"
    __table_args__ = (
        UniqueConstraint("user_id", "slug", name="uq_user_mcp_connector_slug"),
        Index("ix_user_mcp_connectors_user_enabled", "user_id", "is_enabled"),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: generate_id("mcp")
    )
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # Agent-callable identifier (`^[a-z][a-z0-9_-]{1,31}$`, e.g. "feishu", "notion", "firecrawl")
    slug: Mapped[str] = mapped_column(String(48), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    preset_key: Mapped[str | None] = mapped_column(String(48), nullable=True)

    # streamable_http | sse
    transport: Mapped[str] = mapped_column(
        String(24), default="streamable_http", nullable=False
    )
    endpoint_url: Mapped[str] = mapped_column(Text, nullable=False)

    # none | bearer | api_key_header
    auth_type: Mapped[str] = mapped_column(String(24), default="none", nullable=False)
    auth_header_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Fernet-encrypted credentials (never returned in plaintext)
    auth_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    custom_headers_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)

    # read_only | confirm_writes | auto
    permission_mode: Mapped[str] = mapped_column(
        String(24), default="confirm_writes", nullable=False
    )
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Sanitized tool definitions discovered during probe/sync:
    # [{name, description, input_schema, access_kind: "read"|"write", schema_sha256}]
    tools_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, default=list, nullable=False
    )
    # User-approved tool allowlist (`list[str]`)
    enabled_tool_names: Mapped[list[str]] = mapped_column(
        JSONType, default=list, nullable=False
    )

    last_tested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped[User] = relationship(
        "User",
        foreign_keys=[user_id],
        lazy="raise",
        passive_deletes=True,
    )
