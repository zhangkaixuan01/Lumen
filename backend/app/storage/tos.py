"""Volcengine TOS StorageProvider adapter (configurable via TOS_* env vars)."""

from __future__ import annotations

import asyncio
from typing import Any

from app.core.config import Settings
from app.storage.base import StorageProvider, StoredObject


class VolcengineTOSProvider(StorageProvider):
    """Adapter for Volcengine Object Storage (TOS) with native CDN thumbnail transform."""

    name = "tos"

    def __init__(self, settings: Settings) -> None:
        self.access_key = settings.tos_access_key
        self.secret_key = settings.tos_secret_key
        self.endpoint = settings.tos_endpoint
        self.region = settings.tos_region
        self.bucket = settings.tos_bucket
        self.cdn_domain = settings.tos_cdn_domain.rstrip("/")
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

    def get_public_url(self, object_key: str) -> str:
        clean_key = object_key.lstrip("/")
        if self.cdn_domain:
            return f"{self.cdn_domain}/{clean_key}"
        return f"https://{self.bucket}.{self.endpoint}/{clean_key}"

    def get_thumbnail_url(self, object_key: str, *, width: int = 480) -> str | None:
        # Volcengine TOS native image processing query parameter
        base = self.get_public_url(object_key)
        return f"{base}?x-tos-process=image/resize,w_{width}/format,webp"
