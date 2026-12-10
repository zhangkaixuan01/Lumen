"""Aliyun OSS StorageProvider adapter (configurable via OSS_* env vars)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from app.core.config import Settings
from app.storage.base import StorageObjectTooLargeError, StorageProvider, StoredObject


class AliyunOSSProvider(StorageProvider):
    name = "oss"

    def __init__(self, settings: Settings) -> None:
        self.access_key_id = settings.oss_access_key_id
        self.access_key_secret = settings.oss_access_key_secret
        self.endpoint = re.sub(
            r"^https?://", "", (settings.oss_endpoint or "").strip(), flags=re.IGNORECASE
        ).rstrip("/")
        self.bucket_name = settings.oss_bucket
        self.cdn_domain = (settings.oss_cdn_domain or "").strip().rstrip("/")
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
        bucket = self._get_bucket()
        await asyncio.to_thread(
            bucket.put_object,
            object_key,
            data,
            headers={"Content-Type": content_type},
        )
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
        bucket = self._get_bucket()
        await asyncio.to_thread(bucket.delete_object, object_key)

    async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
        clean_key = (object_key or "").lstrip("/")
        if not clean_key:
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
                    chunks: list[bytes] = []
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
                        chunks.append(bytes(chunk))
                    return b"".join(chunks)
                finally:
                    close_fn = getattr(out, "close", None)
                    if callable(close_fn):
                        close_fn()

            return await asyncio.to_thread(_read_sync)
        except StorageObjectTooLargeError:
            raise
        except Exception:
            return None

    def get_public_url(self, object_key: str) -> str:
        clean_key = object_key.lstrip("/")
        if self.cdn_domain:
            return f"{self.cdn_domain}/{clean_key}"
        return f"https://{self.bucket_name}.{self.endpoint}/{clean_key}"

    def get_thumbnail_url(self, object_key: str, *, width: int = 480) -> str | None:
        base = self.get_public_url(object_key)
        return f"{base}?x-oss-process=image/resize,w_{width}/format,webp"
