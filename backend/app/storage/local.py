"""Local filesystem StorageProvider for zero-dependency development."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from pathlib import Path
from typing import Any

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
    clean_key = normalize_storage_object_key(object_key)
    if clean_key is None:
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


async def read_legacy_local_prefix_bytes(
    root: Path | None,
    object_key: str,
    *,
    max_bytes: int = 512,
) -> bytes | None:
    """Read-only prefix fallback into `storage_local_root` for pre-migration files."""
    if root is None or not root.is_dir():
        return None
    eff_max = max(0, int(max_bytes))
    try:
        target = resolve_safe_local_path(root, object_key)
    except ValueError:
        return None

    def _read_prefix() -> bytes | None:
        if not target.is_file():
            return None
        if eff_max == 0:
            return b""
        try:
            with open(target, "rb") as fp:
                return fp.read(eff_max)
        except (FileNotFoundError, IsADirectoryError):
            return None

    return await asyncio.to_thread(_read_prefix)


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
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        target = self._resolve_safe_path(clean_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, data)
        public_url = self.get_public_url(clean_key)
        thumb = self.get_thumbnail_url(clean_key) if content_type.startswith("image/") else None
        return StoredObject(
            provider=self.name,
            object_key=clean_key,
            public_url=public_url,
            thumbnail_url=thumb,
            content_type=content_type,
            size=len(data),
        )

    async def put_file(
        self,
        file_obj: Any,
        *,
        object_key: str,
        content_type: str = "application/octet-stream",
        size: int | None = None,
    ) -> StoredObject:
        """Stream a file-like object directly to local disk in chunks without RAM buffering."""
        _ = size
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        target = self._resolve_safe_path(clean_key)

        def _write_stream_sync() -> int:
            target.parent.mkdir(parents=True, exist_ok=True)
            file_obj.seek(0)
            written = 0
            try:
                with open(target, "wb") as dst:
                    while True:
                        chunk = file_obj.read(65536)
                        if not chunk:
                            break
                        dst.write(chunk)
                        written += len(chunk)
                return written
            except BaseException:
                with contextlib.suppress(OSError):
                    target.unlink(missing_ok=True)
                raise

        written = await asyncio.to_thread(_write_stream_sync)
        public_url = self.get_public_url(clean_key)
        thumb = self.get_thumbnail_url(clean_key) if content_type.startswith("image/") else None
        return StoredObject(
            provider=self.name,
            object_key=clean_key,
            public_url=public_url,
            thumbnail_url=thumb,
            content_type=content_type,
            size=written,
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

    async def get_prefix_bytes(self, object_key: str, *, max_bytes: int = 512) -> bytes | None:
        eff_max = max(0, int(max_bytes))
        try:
            target = self._resolve_safe_path(object_key)
        except ValueError:
            return None

        def _read_prefix() -> bytes | None:
            if not target.is_file():
                return None
            if eff_max == 0:
                return b""
            try:
                with open(target, "rb") as fp:
                    return fp.read(eff_max)
            except (FileNotFoundError, IsADirectoryError):
                return None

        return await asyncio.to_thread(_read_prefix)

    async def download_to_file(
        self,
        object_key: str,
        dest_path: Path,
        *,
        max_bytes: int | None = None,
    ) -> int | None:
        try:
            target = self._resolve_safe_path(object_key)
        except ValueError:
            return None

        def _copy_sync() -> int | None:
            if not target.is_file():
                return None
            try:
                size = target.stat().st_size
            except FileNotFoundError:
                return None
            if max_bytes is not None and size > max_bytes:
                raise StorageObjectTooLargeError(
                    f"Local object {object_key} ({size} bytes) exceeds limit ({max_bytes} bytes).",
                    actual_size=size,
                )
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            if target.resolve() != dest_path.resolve():
                try:
                    shutil.copyfile(target, dest_path)
                except BaseException:
                    with contextlib.suppress(OSError):
                        dest_path.unlink(missing_ok=True)
                    raise
            return size

        return await asyncio.to_thread(_copy_sync)

    async def copy_object(
        self, source: str, *, object_key: str, content_type: str, max_bytes: int
    ) -> StoredObject | None:
        """Copy directly to the destination instead of staging a second local file."""
        destination = self._resolve_safe_path(object_key)
        size = await self.download_to_file(source, destination, max_bytes=max_bytes)
        if size is None:
            return None
        if destination.stat().st_size != size:
            raise OSError("Incomplete local media copy")
        return StoredObject(
            provider=self.name,
            object_key=object_key,
            public_url=self.get_public_url(object_key),
            thumbnail_url=self.get_thumbnail_url(object_key) if content_type.startswith("image/") else None,
            content_type=content_type,
            size=size,
        )

    def get_public_url(self, object_key: str) -> str:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        return f"{self.public_base_url}/{clean_key}"
