"""Pluggable Object Storage & Media Processing abstract interface.

Swap storage backends (local / Volcengine TOS / S3-R2 / Aliyun OSS) strictly via configuration
without touching business logic, agents, or workers.
"""

from __future__ import annotations

import mimetypes
import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx


@dataclass(frozen=True)
class StoredObject:
    provider: str
    object_key: str
    public_url: str
    thumbnail_url: str | None
    content_type: str
    size: int


class StorageObjectTooLargeError(ValueError):
    """Raised when a storage object exceeds the caller-requested `max_bytes` bound."""

    def __init__(self, message: str = "Storage object exceeds max_bytes limit", *, actual_size: int | None = None) -> None:
        super().__init__(message)
        self.actual_size = actual_size


class StorageProvider(ABC):
    """Abstract interface every object storage vendor adapter must implement."""

    name: str

    def build_object_key(
        self,
        *,
        category: str,
        filename: str | None = None,
        content_type: str = "application/octet-stream",
    ) -> str:
        raw_parts = (category or "").replace("\\", "/").split("/")
        if ".." in raw_parts:
            raise ValueError("Invalid storage category")
        clean_cat = "/".join(seg for seg in raw_parts if seg and seg not in (".", ".."))
        if not clean_cat:
            raise ValueError("Invalid storage category")

        ext = ""
        has_filename_dot = False
        if filename:
            clean_name = Path(filename.replace("\\", "/")).name
            has_filename_dot = "." in clean_name
            ext = Path(clean_name).suffix.lower()
        if not ext and not has_filename_dot:
            clean_ct = (content_type or "application/octet-stream").split(";", 1)[0].strip()
            ext = (mimetypes.guess_extension(clean_ct) or "").lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
            ext = ""

        date_prefix = datetime.now(UTC).strftime("%Y/%m/%d")
        return f"{clean_cat}/{date_prefix}/{uuid.uuid4().hex}{ext}"

    @abstractmethod
    async def put_bytes(
        self,
        data: bytes,
        *,
        object_key: str,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        """Persist raw bytes to object storage."""

    @abstractmethod
    async def delete(self, object_key: str) -> None:
        """Delete an object by key."""

    async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
        """Read raw bytes directly via storage SDK (returns None if missing or unsupported).

        When `max_bytes` is provided and the object exceeds `max_bytes`, implementations should
        raise `StorageObjectTooLargeError` without buffering the full object into memory.
        """
        return None

    @abstractmethod
    def get_public_url(self, object_key: str) -> str:
        """Return canonical public/CDN URL for an object key."""

    def get_thumbnail_url(self, object_key: str, *, width: int = 480) -> str | None:
        """Return provider-optimized image thumbnail URL for fast canvas rendering."""
        return self.get_public_url(object_key)

    async def mirror_from_url(
        self,
        source_url: str,
        *,
        category: str = "generated",
        filename: str | None = None,
        timeout_seconds: float = 120.0,
        max_bytes: int = 150 * 1024 * 1024,
    ) -> StoredObject:
        """Download temporary vendor media (e.g. 24h Ark URL) with bounded streaming and persist permanently."""
        async with httpx.AsyncClient(
            timeout=timeout_seconds, follow_redirects=True, max_redirects=4, trust_env=False
        ) as client:
            async with client.stream("GET", source_url) as resp:
                resp.raise_for_status()
                content_type = resp.headers.get("content-type", "application/octet-stream").split(";")[0]
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"Mirrored media exceeds {max_bytes // (1024 * 1024)}MB safety limit.")
                    chunks.append(chunk)
                body = b"".join(chunks)
        object_key = self.build_object_key(
            category=category,
            filename=filename,
            content_type=content_type,
        )
        return await self.put_bytes(
            body,
            object_key=object_key,
            content_type=content_type,
        )
