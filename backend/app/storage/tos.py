"""Volcengine TOS StorageProvider adapter (configurable via TOS_* env vars)."""

from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.storage.auth import normalize_storage_object_key
from app.storage.base import (
    ObjectHead,
    PresignedUpload,
    StorageObjectTooLargeError,
    StorageProvider,
    StoredObject,
    normalize_cdn_domain,
)
from app.storage.local import read_legacy_local_bytes, resolve_local_storage_root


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
        self.cdn_domain = normalize_cdn_domain(settings.tos_cdn_domain)
        raw_local_root = (settings.storage_local_root or "").strip()
        self._legacy_local_root = (
            resolve_local_storage_root(raw_local_root) if raw_local_root else None
        )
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
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        client = self._get_client()
        await asyncio.to_thread(
            client.put_object,
            self.bucket,
            clean_key,
            content=data,
            content_type=content_type,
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
        client = self._get_client()
        await asyncio.to_thread(client.delete_object, self.bucket, clean_key)

    async def create_presigned_put(
        self,
        *,
        object_key: str,
        content_type: str,
        content_length: int,
        expires_seconds: int = 600,
    ) -> PresignedUpload | None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        if content_length <= 0:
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
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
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
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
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
                    buf = bytearray()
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
            return await read_legacy_local_bytes(
                self._legacy_local_root, clean_key, max_bytes=max_bytes
            )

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
            client = self._get_client()

            def _stream_sync() -> int | None:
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
                    total = 0
                    with open(dest_path, "wb") as fp:
                        while True:
                            chunk = out.read(65536)
                            if not chunk:
                                break
                            total += len(chunk)
                            if max_bytes is not None and total > max_bytes:
                                raise StorageObjectTooLargeError(
                                    f"TOS object {clean_key} exceeds limit ({max_bytes} bytes).",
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
            if self._legacy_local_root is None:
                return None

            def _copy_legacy_sync() -> int | None:
                root = self._legacy_local_root.resolve()
                cand = (root / clean_key).resolve()
                try:
                    cand.relative_to(root)
                except ValueError:
                    return None
                if not cand.is_file():
                    return None
                size = cand.stat().st_size
                if max_bytes is not None and size > max_bytes:
                    raise StorageObjectTooLargeError(
                        f"Legacy local object {clean_key} ({size} bytes) exceeds limit ({max_bytes} bytes).",
                        actual_size=size,
                    )
                shutil.copyfile(cand, dest_path)
                return size

            return await asyncio.to_thread(_copy_legacy_sync)

    def get_public_url(self, object_key: str) -> str:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        if self.cdn_domain:
            return f"{self.cdn_domain}/{clean_key}"
        return f"https://{self.bucket}.{self.endpoint}/{clean_key}"

    def get_thumbnail_url(self, object_key: str, *, width: int = 480) -> str | None:
        # Volcengine TOS native image processing query parameter
        base = self.get_public_url(object_key)
        return f"{base}?x-tos-process=image/resize,w_{width}/format,webp"
