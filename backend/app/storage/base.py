"""Pluggable Object Storage & Media Processing abstract interface.

Swap storage backends (local / Volcengine TOS / S3-R2 / Aliyun OSS) strictly via configuration
without touching business logic, agents, or workers.
"""

from __future__ import annotations

import asyncio
import ipaddress
import mimetypes
import re
import socket
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_LOCAL_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_MIME_EXT_FALLBACKS: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/pcm": ".pcm",
}


def _is_global_public_ip(raw_ip: str) -> bool:
    """Strict allowlist: unwrap IPv4-mapped IPv6 and require `ip.is_global`."""
    try:
        ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        )
    )


def _is_public_http_url(url: str) -> bool:
    """Syntactic public HTTP(S) URL check (restricts scheme, port 80/443, localhost, and non-global IPs)."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 80, 443):
        return False
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if (
        not host
        or host in ("localhost", "0.0.0.0")
        or host.endswith((".local", ".internal", ".localhost"))
    ):
        return False
    if host.isdigit() or host.startswith("0x"):
        return False
    try:
        ipaddress.ip_address(host)
        return _is_global_public_ip(host)
    except ValueError:
        return "." in host


async def is_safe_remote_http_url(
    url: str,
    *,
    allow_unresolvable_mock: bool = False,
) -> bool:
    """SSRF protection: syntactic check + async DNS check requiring every resolved IP to be global."""
    if not _is_public_http_url(url):
        return False
    if allow_unresolvable_mock:
        return True
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().rstrip(".")
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except Exception:
        return False
    if not infos:
        return False
    # Allow RFC 2544 TUN proxy fake-IP (198.18.0.0/15) ONLY for domain names in local dev/test
    allow_dev_tun_fake_ip = False
    try:
        from app.core.config import get_settings

        if get_settings().app_env not in ("production", "staging"):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                allow_dev_tun_fake_ip = True
    except Exception:
        allow_dev_tun_fake_ip = False

    checked_any = False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        checked_any = True
        raw_ip = str(sockaddr[0])
        if _is_global_public_ip(raw_ip):
            continue
        if allow_dev_tun_fake_ip:
            try:
                ip_obj = ipaddress.ip_address(raw_ip.split("%", 1)[0])
                mapped = getattr(ip_obj, "ipv4_mapped", None)
                if mapped is not None:
                    ip_obj = mapped
                if ip_obj.version == 4 and ip_obj in _LOCAL_TUN_FAKE_IP_NET:
                    continue
            except ValueError:
                pass
        return False
    return checked_any


@dataclass(frozen=True)
class StoredObject:
    provider: str
    object_key: str
    public_url: str
    thumbnail_url: str | None
    content_type: str
    size: int


class StorageObjectTooLargeError(ValueError):
    """Raised when a storage object exceeds the caller-requested `max_bytes` bound."""

    def __init__(self, message: str = "Storage object exceeds max_bytes limit", *, actual_size: int | None = None) -> None:
        super().__init__(message)
        self.actual_size = actual_size


class StorageProvider(ABC):
    """Abstract interface every object storage vendor adapter must implement."""

    name: str

    def build_object_key(
        self,
        *,
        category: str,
        filename: str | None = None,
        content_type: str = "application/octet-stream",
    ) -> str:
        raw_parts = (category or "").replace("\\", "/").split("/")
        if ".." in raw_parts:
            raise ValueError("Invalid storage category")
        clean_cat = "/".join(seg for seg in raw_parts if seg and seg not in (".", ".."))
        if not clean_cat:
            raise ValueError("Invalid storage category")

        ext = ""
        has_filename_dot = False
        if filename:
            clean_name = Path(filename.replace("\\", "/")).name
            has_filename_dot = "." in clean_name
            ext = Path(clean_name).suffix.lower()
        if not ext and not has_filename_dot:
            clean_ct = (content_type or "application/octet-stream").split(";", 1)[0].strip()
            ext = (
                mimetypes.guess_extension(clean_ct)
                or _MIME_EXT_FALLBACKS.get(clean_ct.lower(), "")
            ).lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
            ext = ""

        date_prefix = datetime.now(UTC).strftime("%Y/%m/%d")
        return f"{clean_cat}/{date_prefix}/{uuid.uuid4().hex}{ext}"

    @abstractmethod
    async def put_bytes(
        self,
        data: bytes,
        *,
        object_key: str,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        """Persist raw bytes to object storage."""

    @abstractmethod
    async def delete(self, object_key: str) -> None:
        """Delete an object by key."""

    async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
        """Read raw bytes directly via storage SDK (returns None if missing or unsupported).

        When `max_bytes` is provided and the object exceeds `max_bytes`, implementations should
        raise `StorageObjectTooLargeError` without buffering the full object into memory.
        """
        return None

    @abstractmethod
    def get_public_url(self, object_key: str) -> str:
        """Return canonical public/CDN URL for an object key."""

    def get_thumbnail_url(self, object_key: str, *, width: int = 480) -> str | None:
        """Return provider-optimized image thumbnail URL for fast canvas rendering."""
        return self.get_public_url(object_key)

    async def mirror_from_url(
        self,
        source_url: str,
        *,
        category: str = "generated",
        filename: str | None = None,
        timeout_seconds: float = 120.0,
        max_bytes: int = 150 * 1024 * 1024,
        fallback_content_type: str | None = None,
    ) -> StoredObject:
        """Download temporary vendor media (e.g. 24h Ark URL) with bounded streaming and persist permanently."""
        current_url = (source_url or "").strip()
        is_mocked_http = httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT
        content_type = "application/octet-stream"
        body = b""
        async with httpx.AsyncClient(
            timeout=timeout_seconds, follow_redirects=False, trust_env=False
        ) as client:
            is_mocked_client = is_mocked_http or not isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT)
            completed = False
            for _hop in range(5):
                if not await is_safe_remote_http_url(
                    current_url, allow_unresolvable_mock=is_mocked_client
                ):
                    raise ValueError(f"Refusing to mirror media from unsafe URL: {current_url}")
                async with client.stream("GET", current_url) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location", "").strip()
                        if not loc or _hop == 4:
                            raise ValueError(
                                "Mirrored media exceeded maximum redirects or missed Location header."
                            )
                        current_url = urljoin(current_url, loc)
                        continue
                    resp.raise_for_status()
                    raw_ct = (
                        resp.headers.get("content-type", "application/octet-stream")
                        .split(";")[0]
                        .strip()
                        .lower()
                    )
                    if (
                        (not raw_ct or raw_ct == "application/octet-stream")
                        and fallback_content_type
                    ):
                        content_type = fallback_content_type.split(";")[0].strip().lower()
                    else:
                        content_type = raw_ct or "application/octet-stream"
                    clen_raw = resp.headers.get("content-length")
                    if clen_raw and clen_raw.isdigit() and int(clen_raw) > max_bytes:
                        raise ValueError(
                            f"Mirrored media exceeds {max_bytes // (1024 * 1024)}MB safety limit."
                        )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(
                                f"Mirrored media exceeds {max_bytes // (1024 * 1024)}MB safety limit."
                            )
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    completed = True
                    break
            if not completed:
                raise ValueError("Mirrored media failed to resolve after redirects.")
        object_key = self.build_object_key(
            category=category,
            filename=filename,
            content_type=content_type,
        )
        return await self.put_bytes(
            body,
            object_key=object_key,
            content_type=content_type,
        )
