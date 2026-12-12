"""Volcengine TOS StorageProvider adapter (configurable via TOS_* env vars)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.storage.base import (
    ObjectHead,
    PresignedUpload,
    StorageObjectTooLargeError,
    StorageProvider,
    StoredObject,
)
from app.storage.local import read_legacy_local_bytes


class VolcengineTOSProvider(StorageProvider):
    """Adapter for Volcengine Object Storage (TOS) with native CDN thumbnail transform."""

    name = "tos"

    def __init__(self, settings: Settings) -> None:
        self.access_key = settings.tos_access_key
        self.secret_key = settings.tos_secret_key
        self.endpoint = re.sub(
            r"^https?://", "", (settings.tos_endpoint or "").strip(), flags=re.IGNORECASE
        ).rstrip("/")
        self.region = settings.tos_region
        self.bucket = settings.tos_bucket
        self.cdn_domain = (settings.tos_cdn_domain or "").strip().rstrip("/")
        raw_local_root = (settings.storage_local_root or "").strip()
        self._legacy_local_root = Path(raw_local_root).resolve() if raw_local_root else None
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import tos  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "Volcengine TOS SDK not installed. Run: uv sync --extra volcengine"
                ) from exc
            self._client = tos.TosClientV2(
                ak=self.access_key,
                sk=self.secret_key,
                endpoint=self.endpoint,
                region=self.region,
            )
        return self._client

    async def put_bytes(
        self,
        data: bytes,
        *,
        object_key: str,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        client = self._get_client()
        await asyncio.to_thread(
            client.put_object,
            self.bucket,
            object_key,
            content=data,
            content_type=content_type,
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
        client = self._get_client()
        await asyncio.to_thread(client.delete_object, self.bucket, object_key)

    async def create_presigned_put(
        self,
        *,
        object_key: str,
        content_type: str,
        content_length: int,
        expires_seconds: int = 600,
    ) -> PresignedUpload | None:
        clean_key = (object_key or "").lstrip("/")
        if not clean_key or content_length <= 0:
            return None
        clean_ct = (content_type or "application/octet-stream").split(";", 1)[0].strip() or "application/octet-stream"
        client = self._get_client()

        def _sign_sync() -> PresignedUpload:
            import tos  # type: ignore[import-not-found]

            # Sign BOTH Content-Type and Content-Length into X-Tos-SignedHeaders so TOS edge
            # rejects MIME spoofing (e.g. XSS HTML/SVG) and size tampering before storing bytes.
            # Browser automatically attaches Content-Length for File/Blob PUT bodies; only
            # Content-Type is returned for JS to set on the PUT request.
            out = client.pre_signed_url(
                tos.HttpMethodType.Http_Method_Put,
                bucket=self.bucket,
                key=clean_key,
                expires=int(expires_seconds),
                header={
                    "Content-Type": clean_ct,
                    "Content-Length": str(int(content_length)),
                },
                is_signed_all_headers=True,
            )
            return PresignedUpload(
                upload_url=str(out.signed_url),
                method="PUT",
                headers={"Content-Type": clean_ct},
                expires_seconds=int(expires_seconds),
            )

        return await asyncio.to_thread(_sign_sync)

    async def head_object(self, object_key: str) -> ObjectHead | None:
        clean_key = (object_key or "").lstrip("/")
        if not clean_key:
            return None
        client = self._get_client()

        def _head_sync() -> ObjectHead | None:
            out = client.head_object(self.bucket, clean_key)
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

        try:
            return await asyncio.to_thread(_head_sync)
        except Exception:
            return None

    async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
        clean_key = (object_key or "").lstrip("/")
        if not clean_key:
            return None
        try:
            client = self._get_client()

            def _read_sync() -> bytes | None:
                out = client.get_object(self.bucket, clean_key)
                try:
                    raw_len = getattr(out, "content_length", None)
                    if max_bytes is not None and raw_len is not None:
                        try:
                            cl = int(raw_len)
                        except (TypeError, ValueError):
                            cl = None
                        if cl is not None and cl > max_bytes:
                            raise StorageObjectTooLargeError(
                                f"TOS object {clean_key} ({cl} bytes) exceeds limit ({max_bytes} bytes).",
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
                                f"TOS object {clean_key} exceeds limit ({max_bytes} bytes).",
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
            return await read_legacy_local_bytes(
                self._legacy_local_root, clean_key, max_bytes=max_bytes
            )

    def get_public_url(self, object_key: str) -> str:
        clean_key = object_key.lstrip("/")
        if self.cdn_domain:
            return f"{self.cdn_domain}/{clean_key}"
        return f"https://{self.bucket}.{self.endpoint}/{clean_key}"

    def get_thumbnail_url(self, object_key: str, *, width: int = 480) -> str | None:
        # Volcengine TOS native image processing query parameter
        base = self.get_public_url(object_key)
        return f"{base}?x-tos-process=image/resize,w_{width}/format,webp"
