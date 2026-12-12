"""Aliyun OSS StorageProvider adapter (configurable via OSS_* env vars)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.storage.auth import normalize_storage_object_key
from app.storage.base import (
    ObjectHead,
    StorageObjectTooLargeError,
    StorageProvider,
    StoredObject,
    normalize_cdn_domain,
)


class AliyunOSSProvider(StorageProvider):
    name = "oss"

    def __init__(self, settings: Settings) -> None:
        self.access_key_id = settings.oss_access_key_id
        self.access_key_secret = settings.oss_access_key_secret
        self.endpoint = re.sub(
            r"^https?://", "", (settings.oss_endpoint or "").strip(), flags=re.IGNORECASE
        ).rstrip("/")
        self.bucket_name = settings.oss_bucket
        self.cdn_domain = normalize_cdn_domain(settings.oss_cdn_domain)
        self._bucket: Any = None

    def _get_bucket(self) -> Any:
        if self._bucket is None:
            try:
                import oss2  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError("oss2 not installed. Run: uv sync --extra oss") from exc
            auth = oss2.Auth(self.access_key_id, self.access_key_secret)
            self._bucket = oss2.Bucket(auth, self.endpoint, self.bucket_name)
        return self._bucket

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
        bucket = self._get_bucket()
        await asyncio.to_thread(
            bucket.put_object,
            clean_key,
            data,
            headers={"Content-Type": content_type},
        )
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

    async def delete(self, object_key: str) -> None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        bucket = self._get_bucket()
        await asyncio.to_thread(bucket.delete_object, clean_key)

    async def head_object(self, object_key: str) -> ObjectHead | None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            return None
        try:
            bucket = self._get_bucket()
            out = await asyncio.to_thread(bucket.head_object, clean_key)
            raw_len = getattr(out, "content_length", None)
            if raw_len is None:
                return None
            try:
                size = int(raw_len)
            except (TypeError, ValueError):
                return None
            ct = str(getattr(out, "content_type", "") or "application/octet-stream")
            etag = getattr(out, "etag", None)
            return ObjectHead(size=size, content_type=ct, etag=str(etag) if etag else None)
        except Exception:
            return None

    async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            return None
        try:
            bucket = self._get_bucket()

            def _read_sync() -> bytes | None:
                out = bucket.get_object(clean_key)
                try:
                    raw_len = getattr(out, "content_length", None)
                    if max_bytes is not None and raw_len is not None:
                        try:
                            cl = int(raw_len)
                        except (TypeError, ValueError):
                            cl = None
                        if cl is not None and cl > max_bytes:
                            raise StorageObjectTooLargeError(
                                f"OSS object {clean_key} ({cl} bytes) exceeds limit ({max_bytes} bytes).",
                                actual_size=cl,
                            )
                    if max_bytes is None:
                        return bytes(out.read())
                    buf = bytearray()
                    total = 0
                    while True:
                        chunk = out.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise StorageObjectTooLargeError(
                                f"OSS object {clean_key} exceeds limit ({max_bytes} bytes).",
                                actual_size=total,
                            )
                        buf.extend(chunk)
                    return bytes(buf)
                finally:
                    close_fn = getattr(out, "close", None)
                    if callable(close_fn):
                        close_fn()

            return await asyncio.to_thread(_read_sync)
        except StorageObjectTooLargeError:
            raise
        except Exception:
            return None

    async def download_to_file(
        self,
        object_key: str,
        dest_path: Path,
        *,
        max_bytes: int | None = None,
    ) -> int | None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            return None
        try:
            bucket = self._get_bucket()

            def _stream_sync() -> int | None:
                out = bucket.get_object(clean_key)
                try:
                    raw_len = getattr(out, "content_length", None)
                    if max_bytes is not None and raw_len is not None:
                        try:
                            cl = int(raw_len)
                        except (TypeError, ValueError):
                            cl = None
                        if cl is not None and cl > max_bytes:
                            raise StorageObjectTooLargeError(
                                f"OSS object {clean_key} ({cl} bytes) exceeds limit ({max_bytes} bytes).",
                                actual_size=cl,
                            )
                    total = 0
                    with open(dest_path, "wb") as fp:
                        while True:
                            chunk = out.read(65536)
                            if not chunk:
                                break
                            total += len(chunk)
                            if max_bytes is not None and total > max_bytes:
                                raise StorageObjectTooLargeError(
                                    f"OSS object {clean_key} exceeds limit ({max_bytes} bytes).",
                                    actual_size=total,
                                )
                            fp.write(chunk)
                    return total
                except Exception:
                    dest_path.unlink(missing_ok=True)
                    raise
                finally:
                    close_fn = getattr(out, "close", None)
                    if callable(close_fn):
                        close_fn()

            return await asyncio.to_thread(_stream_sync)
        except StorageObjectTooLargeError:
            raise
        except Exception:
            return None

    def get_public_url(self, object_key: str) -> str:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        if self.cdn_domain:
            return f"{self.cdn_domain}/{clean_key}"
        return f"https://{self.bucket_name}.{self.endpoint}/{clean_key}"

    def get_thumbnail_url(self, object_key: str, *, width: int = 480) -> str | None:
        base = self.get_public_url(object_key)
        return f"{base}?x-oss-process=image/resize,w_{width}/format,webp"
