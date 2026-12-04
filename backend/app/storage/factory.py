"""StorageProvider registry & configuration-driven factory."""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache

from app.core.config import Settings, get_settings
from app.storage.base import StorageProvider
from app.storage.local import LocalStorageProvider
from app.storage.oss import AliyunOSSProvider
from app.storage.s3 import S3CompatibleStorageProvider
from app.storage.tos import VolcengineTOSProvider

StorageBuilder = Callable[[Settings], StorageProvider]

_STORAGE_REGISTRY: dict[str, StorageBuilder] = {
    "local": LocalStorageProvider,
    "tos": VolcengineTOSProvider,
    "s3": S3CompatibleStorageProvider,
    "oss": AliyunOSSProvider,
}


def list_storage_providers() -> list[str]:
    return sorted(_STORAGE_REGISTRY.keys())


@lru_cache(maxsize=1)
def get_storage_provider() -> StorageProvider:
    settings = get_settings()
    builder = _STORAGE_REGISTRY.get(settings.storage_provider)
    if builder is None:
        raise ValueError(
            f"Unsupported STORAGE_PROVIDER={settings.storage_provider!r}. "
            f"Available: {list_storage_providers()}"
        )
    return builder(settings)
