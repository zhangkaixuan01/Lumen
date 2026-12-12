"""Generic S3-compatible StorageProvider (AWS S3 / Cloudflare R2 / MinIO)."""

from __future__ import annotations

import asyncio
import threading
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


class S3CompatibleStorageProvider(StorageProvider):
    name = "s3"

    def __init__(self, settings: Settings) -> None:
        self.access_key = settings.s3_access_key
        self.secret_key = settings.s3_secret_key
        self.endpoint_url = settings.s3_endpoint_url or None
        self.region = settings.s3_region
        self.bucket = settings.s3_bucket
        self.cdn_domain = normalize_cdn_domain(settings.s3_cdn_domain)
        self._thread_local = threading.local()

    def _session(self) -> Any:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            try:
                import aioboto3  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "aioboto3 not installed. Run: uv sync --extra s3"
                ) from exc
            session = aioboto3.Session(
                aws_access_key_id=self.access_key,
                aws_secret_access_key=self.secret_key,
                region_name=self.region,
            )
            self._thread_local.session = session
        return session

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
        async with self._session().client("s3", endpoint_url=self.endpoint_url) as client:
            await client.put_object(
                Bucket=self.bucket,
                Key=clean_key,
                Body=data,
                ContentType=content_type,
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
        async with self._session().client("s3", endpoint_url=self.endpoint_url) as client:
            await client.delete_object(Bucket=self.bucket, Key=clean_key)

    async def head_object(self, object_key: str) -> ObjectHead | None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            return None
        try:
            async with self._session().client("s3", endpoint_url=self.endpoint_url) as client:
                resp = await client.head_object(Bucket=self.bucket, Key=clean_key)
            raw_len = resp.get("ContentLength")
            if raw_len is None:
                return None
            try:
                size = int(raw_len)
            except (TypeError, ValueError):
                return None
            ct = str(resp.get("ContentType") or "application/octet-stream")
            etag = resp.get("ETag")
            return ObjectHead(size=size, content_type=ct, etag=str(etag) if etag else None)
        except Exception:
            return None

    async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            return None
        try:
            async with self._session().client("s3", endpoint_url=self.endpoint_url) as client:
                resp = await client.get_object(Bucket=self.bucket, Key=clean_key)
                raw_len = resp.get("ContentLength")
                if max_bytes is not None and raw_len is not None:
                    try:
                        cl = int(raw_len)
                    except (TypeError, ValueError):
                        cl = None
                    if cl is not None and cl > max_bytes:
                        raise StorageObjectTooLargeError(
                            f"S3 object {clean_key} ({cl} bytes) exceeds limit ({max_bytes} bytes).",
                            actual_size=cl,
                        )
                body = resp.get("Body")
                if body is None:
                    return None
                if max_bytes is None:
                    return bytes(await body.read())
                buf = bytearray()
                total = 0
                while True:
                    chunk = await body.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise StorageObjectTooLargeError(
                            f"S3 object {clean_key} exceeds limit ({max_bytes} bytes).",
                            actual_size=total,
                        )
                    buf.extend(chunk)
                return bytes(buf)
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
            async with self._session().client("s3", endpoint_url=self.endpoint_url) as client:
                resp = await client.get_object(Bucket=self.bucket, Key=clean_key)
                raw_len = resp.get("ContentLength")
                if max_bytes is not None and raw_len is not None:
                    try:
                        cl = int(raw_len)
                    except (TypeError, ValueError):
                        cl = None
                    if cl is not None and cl > max_bytes:
                        raise StorageObjectTooLargeError(
                            f"S3 object {clean_key} ({cl} bytes) exceeds limit ({max_bytes} bytes).",
                            actual_size=cl,
                        )
                body = resp.get("Body")
                if body is None:
                    return None
                total = 0
                fp = await asyncio.to_thread(open, dest_path, "wb")
                try:
                    while True:
                        chunk = await body.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if max_bytes is not None and total > max_bytes:
                            raise StorageObjectTooLargeError(
                                f"S3 object {clean_key} exceeds limit ({max_bytes} bytes).",
                                actual_size=total,
                            )
                        await asyncio.to_thread(fp.write, chunk)
                    await asyncio.to_thread(fp.close)
                    return total
                except BaseException:
                    try:
                        if not fp.closed:
                            fp.close()
                    except Exception:
                        pass
                    try:
                        dest_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                finally:
                    if not fp.closed:
                        try:
                            fp.close()
                        except Exception:
                            pass
        except StorageObjectTooLargeError:
            raise
        except Exception:
            dest_path.unlink(missing_ok=True)
            return None

    def get_public_url(self, object_key: str) -> str:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        if self.cdn_domain:
            return f"{self.cdn_domain}/{clean_key}"
        if self.endpoint_url:
            return f"{self.endpoint_url.rstrip('/')}/{self.bucket}/{clean_key}"
        return f"https://{self.bucket}.s3.{self.region}.amazonaws.com/{clean_key}"
