"""Generic S3-compatible StorageProvider (AWS S3 / Cloudflare R2 / MinIO)."""

from __future__ import annotations

from app.core.config import Settings
from app.storage.base import StorageObjectTooLargeError, StorageProvider, StoredObject


class S3CompatibleStorageProvider(StorageProvider):
    name = "s3"

    def __init__(self, settings: Settings) -> None:
        self.access_key = settings.s3_access_key
        self.secret_key = settings.s3_secret_key
        self.endpoint_url = settings.s3_endpoint_url or None
        self.region = settings.s3_region
        self.bucket = settings.s3_bucket
        self.cdn_domain = settings.s3_cdn_domain.rstrip("/")

    def _session(self):
        try:
            import aioboto3  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "aioboto3 not installed. Run: uv sync --extra s3"
            ) from exc
        return aioboto3.Session(
            aws_access_key_id=self.access_key,
            aws_secret_access_key=self.secret_key,
            region_name=self.region,
        )

    async def put_bytes(
        self,
        data: bytes,
        *,
        object_key: str,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        async with self._session().client("s3", endpoint_url=self.endpoint_url) as client:
            await client.put_object(
                Bucket=self.bucket,
                Key=object_key,
                Body=data,
                ContentType=content_type,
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
        async with self._session().client("s3", endpoint_url=self.endpoint_url) as client:
            await client.delete_object(Bucket=self.bucket, Key=object_key)

    async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
        clean_key = (object_key or "").lstrip("/")
        if not clean_key:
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
                chunks: list[bytes] = []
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
                    chunks.append(chunk)
                return b"".join(chunks)
        except StorageObjectTooLargeError:
            raise
        except Exception:
            return None

    def get_public_url(self, object_key: str) -> str:
        clean_key = object_key.lstrip("/")
        if self.cdn_domain:
            return f"{self.cdn_domain}/{clean_key}"
        if self.endpoint_url:
            return f"{self.endpoint_url.rstrip('/')}/{self.bucket}/{clean_key}"
        return f"https://{self.bucket}.s3.{self.region}.amazonaws.com/{clean_key}"
