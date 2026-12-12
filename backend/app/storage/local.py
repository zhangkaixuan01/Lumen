"""Local filesystem StorageProvider for zero-dependency development."""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.core.config import Settings
from app.storage.auth import normalize_storage_object_key
from app.storage.base import StorageObjectTooLargeError, StorageProvider, StoredObject

_BACKEND_DIR = Path(__file__).resolve().parents[2]


def resolve_local_storage_root(raw_root: str | None) -> Path:
    """Resolve local storage root consistently (relative paths anchor to `backend/` regardless of CWD)."""
    cleaned = (raw_root or "").strip() or "./data/storage"
    candidate = Path(cleaned)
    if candidate.is_absolute():
        return candidate.resolve()
    return (_BACKEND_DIR / candidate).resolve()


def resolve_safe_local_path(root: Path, object_key: str) -> Path:
    if (
        not object_key
        or "\\" in object_key
        or "\x00" in object_key
        or ":" in object_key
        or object_key.startswith("//")
    ):
        raise ValueError("Invalid storage object key")
    clean_key = object_key[1:] if object_key.startswith("/") else object_key
    parts = clean_key.split("/")
    if not clean_key or any(p in ("", ".", "..") for p in parts):
        raise ValueError("Invalid storage object key")
    root_resolved = root.resolve()
    target = (root_resolved / clean_key).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError("Invalid storage object key") from exc
    if target == root_resolved:
        raise ValueError("Invalid storage object key")
    return target


async def read_legacy_local_bytes(
    root: Path | None,
    object_key: str,
    *,
    max_bytes: int | None = None,
) -> bytes | None:
    """Read-only fallback into `storage_local_root` for pre-migration `/static/storage/...` files."""
    if root is None or not root.is_dir():
        return None
    try:
        target = resolve_safe_local_path(root, object_key)
    except ValueError:
        return None
    if not target.is_file():
        return None
    if max_bytes is not None:
        size = (await asyncio.to_thread(target.stat)).st_size
        if size > max_bytes:
            raise StorageObjectTooLargeError(
                f"Local object {object_key} ({size} bytes) exceeds limit ({max_bytes} bytes).",
                actual_size=size,
            )
    return await asyncio.to_thread(target.read_bytes)


class LocalStorageProvider(StorageProvider):
    name = "local"

    def __init__(self, settings: Settings) -> None:
        self.root = resolve_local_storage_root(settings.storage_local_root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.public_base_url = settings.storage_public_base_url.rstrip("/")

    def _resolve_safe_path(self, object_key: str) -> Path:
        return resolve_safe_local_path(self.root, object_key)

    async def put_bytes(
        self,
        data: bytes,
        *,
        object_key: str,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        target = self._resolve_safe_path(object_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, data)
        public_url = self.get_public_url(object_key)
        thumb = self.get_thumbnail_url(object_key) if content_type.startswith("image/") else None
        return StoredObject(
            provider=self.name,
            object_key=object_key,
            public_url=public_url,
            thumbnail_url=thumb,
            content_type=content_type,
            size=len(data),
        )

    async def delete(self, object_key: str) -> None:
        target = self._resolve_safe_path(object_key)
        if target.is_file():
            await asyncio.to_thread(target.unlink)

    async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
        try:
            target = self._resolve_safe_path(object_key)
        except ValueError:
            return None
        if not target.is_file():
            return None
        if max_bytes is not None:
            size = (await asyncio.to_thread(target.stat)).st_size
            if size > max_bytes:
                raise StorageObjectTooLargeError(
                    f"Local object {object_key} ({size} bytes) exceeds limit ({max_bytes} bytes).",
                    actual_size=size,
                )
        return await asyncio.to_thread(target.read_bytes)

    def get_public_url(self, object_key: str) -> str:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        return f"{self.public_base_url}/{clean_key}"
