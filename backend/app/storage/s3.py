"""Generic S3-compatible StorageProvider (AWS S3 / Cloudflare R2 / MinIO)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import threading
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


def _current_loop_id() -> int | None:
    try:
        return id(asyncio.get_running_loop())
    except RuntimeError:
        return None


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
        self._client: Any = None
        self._client_cm: Any = None
        self._client_loop_id: int | None = None
        self._client_lock: asyncio.Lock | None = None
        self._client_lock_loop_id: int | None = None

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

    @staticmethod
    def _is_client_closed(client: Any) -> bool:
        if client is None:
            return True
        if getattr(client, "closed", False):
            return True
        endpoint = getattr(client, "_endpoint", None)
        http_session = getattr(endpoint, "http_session", None)
        if http_session is None:
            return False
        if getattr(http_session, "closed", False) or getattr(http_session, "_closed", False):
            return True
        inner_session = getattr(http_session, "_session", None)
        if inner_session is not None and getattr(inner_session, "closed", False):
            return True
        inner_sessions = getattr(http_session, "_sessions", None)
        if isinstance(inner_sessions, dict) and any(
            getattr(s, "closed", False) for s in inner_sessions.values()
        ):
            return True
        return False

    def _get_lock_for_loop(self, loop_id: int | None) -> asyncio.Lock:
        if self._client_lock is None or self._client_lock_loop_id != loop_id:
            self._client_lock = asyncio.Lock()
            self._client_lock_loop_id = loop_id
        return self._client_lock

    async def _get_client(self) -> Any:
        """Lazily initialize and reuse a persistent pooled aioboto3 S3 client per event loop."""
        loop_id = _current_loop_id()
        if (
            self._client is not None
            and (self._client_loop_id == loop_id or loop_id is None)
            and not self._is_client_closed(self._client)
        ):
            return self._client
        lock = self._get_lock_for_loop(loop_id)
        async with lock:
            if (
                self._client is not None
                and (self._client_loop_id == loop_id or loop_id is None)
                and not self._is_client_closed(self._client)
            ):
                return self._client
            old_cm = self._client_cm
            old_loop_id = self._client_loop_id
            self._client = None
            self._client_cm = None
            self._client_loop_id = None
            if old_cm is not None and (old_loop_id == loop_id or loop_id is None):
                with contextlib.suppress(Exception):
                    await old_cm.__aexit__(None, None, None)

            client_kwargs: dict[str, Any] = {"endpoint_url": self.endpoint_url}
            try:
                from botocore.config import Config  # type: ignore[import-not-found]

                client_kwargs["config"] = Config(max_pool_connections=64, signature_version="s3v4")
            except ImportError:
                pass

            cm = self._session().client("s3", **client_kwargs)
            client = await cm.__aenter__()
            self._client_cm = cm
            self._client = client
            self._client_loop_id = loop_id
            return client

    async def aclose(self) -> None:
        """Close the persistent pooled aioboto3 S3 client cleanly."""
        loop_id = _current_loop_id()
        lock = self._get_lock_for_loop(loop_id)
        async with lock:
            cm = self._client_cm
            old_loop_id = self._client_loop_id
            self._client = None
            self._client_cm = None
            self._client_loop_id = None
            if cm is not None and (
                old_loop_id == loop_id or loop_id is None or old_loop_id is None
            ):
                with contextlib.suppress(Exception):
                    await cm.__aexit__(None, None, None)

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
        client = await self._get_client()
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

    async def put_file(
        self,
        file_obj: Any,
        *,
        object_key: str,
        content_type: str = "application/octet-stream",
        size: int | None = None,
    ) -> StoredObject:
        """Stream a file-like object directly to S3 via multipart upload without buffering in RAM."""
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")

        def _prepare_stream() -> int:
            file_obj.seek(0, 2)
            measured = int(file_obj.tell())
            file_obj.seek(0)
            return measured

        if size is None:
            eff_size = await asyncio.to_thread(_prepare_stream)
        else:
            await asyncio.to_thread(file_obj.seek, 0)
            eff_size = int(size)

        client = await self._get_client()
        await client.upload_fileobj(
            file_obj,
            self.bucket,
            clean_key,
            ExtraArgs={"ContentType": content_type},
        )
        public_url = self.get_public_url(clean_key)
        thumb = self.get_thumbnail_url(clean_key) if content_type.startswith("image/") else None
        return StoredObject(
            provider=self.name,
            object_key=clean_key,
            public_url=public_url,
            thumbnail_url=thumb,
            content_type=content_type,
            size=eff_size,
        )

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
        clean_ct = (
            (content_type or "application/octet-stream").split(";", 1)[0].strip()
            or "application/octet-stream"
        )
        client = await self._get_client()
        signed_url = await client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": self.bucket,
                "Key": clean_key,
                "ContentType": clean_ct,
                "ContentLength": int(content_length),
            },
            ExpiresIn=int(expires_seconds),
            HttpMethod="PUT",
        )
        return PresignedUpload(
            upload_url=str(signed_url),
            method="PUT",
            headers={"Content-Type": clean_ct},
            expires_seconds=int(expires_seconds),
        )

    async def create_presigned_get(
        self, object_key: str, *, expires_seconds: int = 900
    ) -> str | None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            return None
        eff_expires = max(60, int(expires_seconds))
        client = await self._get_client()
        raw_url = client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": clean_key},
            ExpiresIn=eff_expires,
            HttpMethod="GET",
        )
        signed_url = await raw_url if inspect.isawaitable(raw_url) else raw_url
        return str(signed_url) if signed_url else None

    async def delete(self, object_key: str) -> None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            raise ValueError(f"Invalid storage object key: {object_key!r}")
        client = await self._get_client()
        await client.delete_object(Bucket=self.bucket, Key=clean_key)

    async def head_object(self, object_key: str) -> ObjectHead | None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            return None
        try:
            client = await self._get_client()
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
            client = await self._get_client()
            resp = await client.get_object(Bucket=self.bucket, Key=clean_key)
            body = resp.get("Body")
            try:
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
            finally:
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        close_fn()
        except StorageObjectTooLargeError:
            raise
        except Exception:
            return None

    async def get_prefix_bytes(self, object_key: str, *, max_bytes: int = 512) -> bytes | None:
        clean_key = normalize_storage_object_key(object_key)
        if clean_key is None:
            return None
        eff_max = max(0, int(max_bytes))
        if eff_max == 0:
            return b"" if await self.head_object(clean_key) is not None else None
        range_end = eff_max - 1
        try:
            client = await self._get_client()
            resp = await client.get_object(
                Bucket=self.bucket,
                Key=clean_key,
                Range=f"bytes=0-{range_end}",
            )
            body = resp.get("Body")
            try:
                if body is None:
                    return None
                buf = bytearray()
                while len(buf) < eff_max:
                    chunk = await body.read(eff_max - len(buf))
                    if not chunk:
                        break
                    buf.extend(chunk)
                return bytes(buf[:eff_max])
            finally:
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        close_fn()
        except Exception as exc:
            err_resp = getattr(exc, "response", None)
            if isinstance(err_resp, dict):
                err_code = str((err_resp.get("Error") or {}).get("Code") or "")
                http_status = (err_resp.get("ResponseMetadata") or {}).get("HTTPStatusCode")
                if err_code == "InvalidRange" or http_status == 416:
                    return b""
            if (
                getattr(exc, "status_code", None) == 416
                or str(getattr(exc, "code", "") or "") == "InvalidRange"
            ):
                return b""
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
            client = await self._get_client()
            resp = await client.get_object(Bucket=self.bucket, Key=clean_key)
            body = resp.get("Body")
            fp: Any = None
            try:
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
                if fp is not None and not fp.closed:
                    try:
                        fp.close()
                    except Exception:
                        pass
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        close_fn()
        except StorageObjectTooLargeError:
            raise
        except Exception:
            with contextlib.suppress(OSError):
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
