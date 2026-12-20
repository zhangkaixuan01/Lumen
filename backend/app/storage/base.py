"""Pluggable Object Storage & Media Processing abstract interface.

Swap storage backends (local / Volcengine TOS / S3-R2 / Aliyun OSS) strictly via configuration
without touching business logic, agents, or workers.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import mimetypes
import re
import shutil
import socket
import tempfile
import uuid
import weakref
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpcore
import httpx

_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_ORIG_HTTPX_CLIENT = httpx.Client
_LOCAL_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_CLOUD_IMDS_IPS = frozenset({"169.254.169.254", "100.100.100.200", "fd00:ec2::254"})
_MIME_EXT_FALLBACKS: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/pcm": ".pcm",
}


def normalize_cdn_domain(raw: str | None) -> str:
    """Normalize an optional CDN base URL: prepend https:// if scheme missing and strip trailing slash."""
    val = (raw or "").strip()
    if not val:
        return ""
    if val.startswith("//"):
        val = f"https:{val}"
    elif not re.match(r"^https?://", val, flags=re.IGNORECASE):
        val = f"https://{val}"
    val = val.rstrip("/")
    try:
        parsed = urlparse(val)
    except ValueError:
        return ""
    if not parsed.netloc:
        return ""
    return val


def _strip_url_scheme_host(raw: str) -> str:
    val = (raw or "").strip().rstrip("/")
    if not val:
        return ""
    if not val.startswith(("http://", "https://")):
        val = f"https://{val}"
    try:
        parsed = urlparse(val)
    except ValueError:
        return ""
    return (parsed.hostname or "").strip().rstrip(".").lower()


def _configured_storage_hosts() -> set[str]:
    """Collect configured storage/CDN hostnames (never allowing loopback/unspecified/cloud IMDS)."""
    try:
        from app.core.config import get_settings

        s = get_settings()
    except Exception:
        return set()

    hosts: set[str] = set()
    active_provider = str(getattr(s, "storage_provider", "") or "").strip().lower()
    raw_values: list[str] = [
        getattr(s, "storage_public_base_url", ""),
        getattr(s, "tos_cdn_domain", ""),
        getattr(s, "s3_cdn_domain", ""),
        getattr(s, "oss_cdn_domain", ""),
    ]
    tos_bucket = str(getattr(s, "tos_bucket", "") or "").strip()
    tos_ep_raw = str(getattr(s, "tos_endpoint", "") or "").strip()
    tos_ep_host = _strip_url_scheme_host(tos_ep_raw)
    if tos_ep_host and (
        tos_bucket
        or (active_provider == "tos" and tos_ep_host != "tos-cn-beijing.volces.com")
    ):
        raw_values.append(tos_ep_raw)
        if tos_bucket:
            raw_values.append(f"{tos_bucket}.{tos_ep_host}")

    s3_bucket = str(getattr(s, "s3_bucket", "") or "").strip()
    s3_ep_raw = str(getattr(s, "s3_endpoint_url", "") or "").strip()
    s3_ep_host = _strip_url_scheme_host(s3_ep_raw)
    if s3_ep_host and (s3_bucket or active_provider == "s3"):
        raw_values.append(s3_ep_raw)
        if s3_bucket:
            try:
                ipaddress.ip_address(s3_ep_host.split("%", 1)[0])
            except ValueError:
                raw_values.append(f"{s3_bucket}.{s3_ep_host}")

    oss_bucket = str(getattr(s, "oss_bucket", "") or "").strip()
    oss_ep_raw = str(getattr(s, "oss_endpoint", "") or "").strip()
    oss_ep_host = _strip_url_scheme_host(oss_ep_raw)
    if oss_ep_host and (oss_bucket or active_provider == "oss"):
        raw_values.append(oss_ep_raw)
        if oss_bucket:
            raw_values.append(f"{oss_bucket}.{oss_ep_host}")

    blocked_literals = {"localhost", "localhost.localdomain", "127.0.0.1", "::1", "0.0.0.0", "metadata.google.internal"}
    for raw in raw_values:
        host = _strip_url_scheme_host(raw)
        if not host or host in blocked_literals or host in _CLOUD_IMDS_IPS:
            continue
        try:
            ip_obj = ipaddress.ip_address(host.split("%", 1)[0])
            mapped = getattr(ip_obj, "ipv4_mapped", None)
            eff = mapped if mapped is not None else ip_obj
            if (
                eff.is_loopback
                or eff.is_link_local
                or eff.is_unspecified
                or eff.is_multicast
                or str(eff) in _CLOUD_IMDS_IPS
                or str(ip_obj) in _CLOUD_IMDS_IPS
            ):
                continue
        except ValueError:
            pass
        hosts.add(host)
    return hosts


def _is_global_public_ip(raw_ip: str) -> bool:
    """Strict allowlist: unwrap IPv4-mapped IPv6 and require `ip.is_global`."""
    try:
        ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    if str(ip) in _CLOUD_IMDS_IPS:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
        if str(ip) in _CLOUD_IMDS_IPS:
            return False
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


def _is_dev_tun_fake_ip(raw_ip: str) -> bool:
    """Return True if `raw_ip` is in RFC 2544 TUN fake-IP range 198.18.0.0/15."""
    try:
        ip_obj = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped
    return bool(ip_obj.version == 4 and ip_obj in _LOCAL_TUN_FAKE_IP_NET)


def _allow_dev_tun_for_host(host: str) -> bool:
    """Allow RFC 2544 TUN proxy fake-IP ONLY for domain names in non-production/non-staging envs."""
    try:
        from app.core.config import get_settings

        if get_settings().app_env in ("production", "staging"):
            return False
    except Exception:
        return False
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return False
    except ValueError:
        return True


def _is_ip_allowed_for_host(
    raw_ip: str,
    *,
    host: str,
    allow_configured_storage: bool = False,
) -> bool:
    """Check whether a resolved IP is safe to connect to for `host`."""
    clean_ip = raw_ip.split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(clean_ip)
    except ValueError:
        return False
    if str(ip_obj) in _CLOUD_IMDS_IPS:
        return False
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    eff_ip = mapped if mapped is not None else ip_obj
    if (
        eff_ip.is_loopback
        or eff_ip.is_link_local
        or eff_ip.is_unspecified
        or eff_ip.is_multicast
        or str(eff_ip) in _CLOUD_IMDS_IPS
    ):
        return False
    if _is_global_public_ip(clean_ip):
        return True
    if _allow_dev_tun_for_host(host) and _is_dev_tun_fake_ip(clean_ip):
        return True
    if allow_configured_storage:
        clean_host = (host or "").strip().strip("[]").rstrip(".").lower()
        if clean_host and clean_host in _configured_storage_hosts():
            return True
    return False


def _resolve_and_validate_ips_sync(
    host: str,
    port: int,
    *,
    allow_configured_storage: bool = False,
) -> list[str]:
    """Resolve `host` once, verify EVERY resolved IP is safe, and return deduplicated pinned IPs."""
    clean_host = (host or "").strip().strip("[]").rstrip(".")
    lower_host = clean_host.lower()
    if (
        not lower_host
        or lower_host in ("localhost", "localhost.localdomain", "0.0.0.0", "metadata.google.internal")
        or lower_host.endswith(".localhost")
        or lower_host.isdigit()
        or lower_host.startswith("0x")
    ):
        raise ValueError(f"Refusing to connect to unsafe host: {host}")

    configured_hosts = _configured_storage_hosts() if allow_configured_storage else set()
    if lower_host.endswith((".local", ".internal")) and lower_host not in configured_hosts:
        raise ValueError(f"Refusing to connect to internal host: {host}")

    # Direct IP literal check (no DNS needed)
    try:
        lit_ip = ipaddress.ip_address(clean_host.split("%", 1)[0])
        if not _is_ip_allowed_for_host(
            str(lit_ip),
            host=lower_host,
            allow_configured_storage=allow_configured_storage,
        ):
            raise ValueError(f"Refusing to connect to unsafe IP address: {host}")
        return [str(lit_ip)]
    except ValueError as exc:
        if "Refusing to connect" in str(exc):
            raise

    if "." not in lower_host and lower_host not in configured_hosts:
        raise ValueError(f"Refusing to connect to unqualified host: {host}")

    try:
        infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise httpcore.ConnectError(f"DNS resolution failed for host: {clean_host}") from exc

    if not infos:
        raise httpcore.ConnectError(f"No IP addresses resolved for host: {clean_host}")

    validated_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0])
        if not _is_ip_allowed_for_host(
            raw_ip,
            host=lower_host,
            allow_configured_storage=allow_configured_storage,
        ):
            raise ValueError(
                f"Refusing to connect to unsafe resolved IP {raw_ip} for host {clean_host}"
            )
        pinned = raw_ip.split("%", 1)[0]
        if pinned not in seen:
            seen.add(pinned)
            validated_ips.append(pinned)

    if not validated_ips:
        raise httpcore.ConnectError(f"No valid IP addresses resolved for host: {clean_host}")
    return validated_ips


class SSRFSafeAsyncNetworkBackend(httpcore.AnyIOBackend):
    """Async network backend that resolves DNS once, validates every IP, and pins TCP connect to the verified IP."""

    def __init__(self, *, allow_configured_storage: bool = False) -> None:
        super().__init__()
        self.allow_configured_storage = allow_configured_storage

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        pinned_ips = await asyncio.to_thread(
            _resolve_and_validate_ips_sync,
            host,
            port,
            allow_configured_storage=self.allow_configured_storage,
        )
        last_exc: Exception | None = None
        for pinned_ip in pinned_ips:
            try:
                return await super().connect_tcp(
                    pinned_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise ValueError("Refusing to connect to Unix domain socket on SSRF-safe backend")


class SSRFSafeSyncNetworkBackend(httpcore.SyncBackend):
    """Sync network backend that resolves DNS once, validates every IP, and pins TCP connect to the verified IP."""

    def __init__(self, *, allow_configured_storage: bool = False) -> None:
        super().__init__()
        self.allow_configured_storage = allow_configured_storage

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        pinned_ips = _resolve_and_validate_ips_sync(
            host,
            port,
            allow_configured_storage=self.allow_configured_storage,
        )
        last_exc: Exception | None = None
        for pinned_ip in pinned_ips:
            try:
                return super().connect_tcp(
                    pinned_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        raise ValueError("Refusing to connect to Unix domain socket on SSRF-safe backend")


class _SSRFSafeAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """`httpx.AsyncHTTPTransport` backed by `SSRFSafeAsyncNetworkBackend` (preserves HTTP Host & TLS SNI)."""

    def __init__(
        self,
        *,
        allow_configured_storage: bool = False,
        verify: Any = True,
        cert: Any = None,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits | None = None,
        local_address: str | None = None,
        retries: int = 0,
        socket_options: Iterable[Any] | None = None,
    ) -> None:
        eff_limits = limits or httpx.Limits(
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
        )
        ssl_context = httpx.create_ssl_context(verify=verify, cert=cert, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=eff_limits.max_connections,
            max_keepalive_connections=eff_limits.max_keepalive_connections,
            keepalive_expiry=eff_limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            local_address=local_address,
            retries=retries,
            socket_options=socket_options,
            network_backend=SSRFSafeAsyncNetworkBackend(
                allow_configured_storage=allow_configured_storage
            ),
        )


class _SSRFSafeSyncHTTPTransport(httpx.HTTPTransport):
    """`httpx.HTTPTransport` backed by `SSRFSafeSyncNetworkBackend` (preserves HTTP Host & TLS SNI)."""

    def __init__(
        self,
        *,
        allow_configured_storage: bool = False,
        verify: Any = True,
        cert: Any = None,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits | None = None,
        local_address: str | None = None,
        retries: int = 0,
        socket_options: Iterable[Any] | None = None,
    ) -> None:
        eff_limits = limits or httpx.Limits(
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
        )
        ssl_context = httpx.create_ssl_context(verify=verify, cert=cert, trust_env=False)
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            max_connections=eff_limits.max_connections,
            max_keepalive_connections=eff_limits.max_keepalive_connections,
            keepalive_expiry=eff_limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            local_address=local_address,
            retries=retries,
            socket_options=socket_options,
            network_backend=SSRFSafeSyncNetworkBackend(
                allow_configured_storage=allow_configured_storage
            ),
        )


_FORBIDDEN_SSRF_CLIENT_KWARGS = ("proxy", "proxies", "mounts", "transport")
_MIRROR_SPOOL_MEMORY_LIMIT = 8 * 1024 * 1024  # 8 MiB in-RAM threshold before spilling to disk
_MIRROR_HTTP_CLIENTS_BY_LOOP: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, httpx.AsyncClient
] = weakref.WeakKeyDictionary()


async def aclose_shared_mirror_http_client() -> None:
    """Close the pooled SSRF-safe mirror HTTP client bound to the current running event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    client = _MIRROR_HTTP_CLIENTS_BY_LOOP.pop(loop, None)
    if client is not None and not client.is_closed:
        with contextlib.suppress(Exception):
            await client.aclose()


@contextlib.asynccontextmanager
async def _borrow_mirror_http_client(timeout_seconds: float) -> AsyncIterator[httpx.AsyncClient]:
    """Borrow a pooled SSRF-safe AsyncClient (falling back to ephemeral client when mocked in tests)."""
    if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
        async with create_ssrf_safe_async_client(
            timeout=timeout_seconds, follow_redirects=False
        ) as temp_client:
            yield temp_client
        return
    loop = asyncio.get_running_loop()
    client = _MIRROR_HTTP_CLIENTS_BY_LOOP.get(loop)
    if client is None or client.is_closed:
        client = create_ssrf_safe_async_client(
            timeout=httpx.Timeout(120.0, connect=20.0),
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=64,
                max_keepalive_connections=16,
                keepalive_expiry=30.0,
            ),
        )
        _MIRROR_HTTP_CLIENTS_BY_LOOP[loop] = client
    yield client


def create_ssrf_safe_async_client(
    *,
    timeout: float | httpx.Timeout | None = 30.0,
    follow_redirects: bool = False,
    allow_configured_storage: bool = False,
    **kwargs: Any,
) -> httpx.AsyncClient:
    """Create an `httpx.AsyncClient` pinned against DNS rebinding TOCTOU SSRF.

    If tests monkeypatch `httpx.AsyncClient`, cleanly delegates to the patched class.
    """
    for forbidden in _FORBIDDEN_SSRF_CLIENT_KWARGS:
        if forbidden in kwargs:
            raise ValueError(
                f"Overriding '{forbidden}' is forbidden on SSRF-safe HTTP clients"
            )
    kwargs["trust_env"] = False
    if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
        return httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=follow_redirects,
            **kwargs,
        )
    verify = kwargs.pop("verify", True)
    cert = kwargs.pop("cert", None)
    http1 = kwargs.pop("http1", True)
    http2 = kwargs.pop("http2", False)
    limits = kwargs.pop("limits", None)
    retries = kwargs.pop("retries", 0)
    kwargs["transport"] = _SSRFSafeAsyncHTTPTransport(
        allow_configured_storage=allow_configured_storage,
        verify=verify,
        cert=cert,
        http1=http1,
        http2=http2,
        limits=limits,
        retries=retries,
    )
    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=follow_redirects,
        **kwargs,
    )


def create_ssrf_safe_sync_client(
    *,
    timeout: float | httpx.Timeout | None = 30.0,
    follow_redirects: bool = False,
    allow_configured_storage: bool = False,
    **kwargs: Any,
) -> httpx.Client:
    """Create a synchronous `httpx.Client` pinned against DNS rebinding TOCTOU SSRF.

    If tests monkeypatch `httpx.Client`, cleanly delegates to the patched class.
    """
    for forbidden in _FORBIDDEN_SSRF_CLIENT_KWARGS:
        if forbidden in kwargs:
            raise ValueError(
                f"Overriding '{forbidden}' is forbidden on SSRF-safe HTTP clients"
            )
    kwargs["trust_env"] = False
    if httpx.Client is not _ORIG_HTTPX_CLIENT:
        return httpx.Client(
            timeout=timeout,
            follow_redirects=follow_redirects,
            **kwargs,
        )
    verify = kwargs.pop("verify", True)
    cert = kwargs.pop("cert", None)
    http1 = kwargs.pop("http1", True)
    http2 = kwargs.pop("http2", False)
    limits = kwargs.pop("limits", None)
    retries = kwargs.pop("retries", 0)
    kwargs["transport"] = _SSRFSafeSyncHTTPTransport(
        allow_configured_storage=allow_configured_storage,
        verify=verify,
        cert=cert,
        http1=http1,
        http2=http2,
        limits=limits,
        retries=retries,
    )
    return httpx.Client(
        timeout=timeout,
        follow_redirects=follow_redirects,
        **kwargs,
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


@dataclass(slots=True)
class PresignedUpload:
    """Short-lived direct browser upload instruction (e.g. Volcengine TOS Presigned PUT)."""

    upload_url: str
    method: str
    headers: dict[str, str]
    expires_seconds: int


@dataclass(slots=True)
class ObjectHead:
    """Metadata returned by `head_object` after a direct browser upload completes."""

    size: int
    content_type: str
    etag: str | None = None


class StorageObjectTooLargeError(ValueError):
    """Raised when a storage object exceeds the caller-requested `max_bytes` bound."""

    def __init__(
        self,
        message: str = "Storage object exceeds max_bytes limit",
        *,
        actual_size: int | None = None,
    ) -> None:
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

    async def put_file(
        self,
        file_obj: Any,
        *,
        object_key: str,
        content_type: str = "application/octet-stream",
        size: int | None = None,
    ) -> StoredObject:
        """Persist a binary file-like object to object storage.

        Backends with native streaming/multipart uploads override this to avoid buffering
        large payloads in RAM; others fall back cleanly to `put_bytes`.
        """
        _ = size

        def _read_all() -> bytes:
            file_obj.seek(0)
            return bytes(file_obj.read())

        data = await asyncio.to_thread(_read_all)
        return await self.put_bytes(
            data,
            object_key=object_key,
            content_type=content_type,
        )

    async def aclose(self) -> None:
        """Release any pooled SDK/HTTP client resources held by this provider."""
        return None

    @abstractmethod
    async def delete(self, object_key: str) -> None:
        """Delete an object by key."""

    async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
        """Read raw bytes directly via storage SDK (returns None if missing or unsupported).

        When `max_bytes` is provided and the object exceeds `max_bytes`, implementations should
        raise `StorageObjectTooLargeError` without buffering the full object into memory.
        """
        return None

    async def get_prefix_bytes(self, object_key: str, *, max_bytes: int = 512) -> bytes | None:
        """Read up to the first `max_bytes` bytes of an object (e.g. magic-byte sniffing).

        Returns at most `max_bytes` bytes (`b""` for a 0-byte object), or `None` if missing
        or unsupported. Never raises `StorageObjectTooLargeError` for larger objects.
        """
        return None

    async def download_to_file(
        self,
        object_key: str,
        dest_path: Path,
        *,
        max_bytes: int | None = None,
    ) -> int | None:
        """Stream object bytes directly to `dest_path` without buffering large payloads in RAM.

        Returns the number of bytes written, or `None` if the object is missing/unsupported.
        Raises `StorageObjectTooLargeError` when the object exceeds `max_bytes`.
        """
        data = await self.get_bytes(object_key, max_bytes=max_bytes)
        if data is None:
            return None
        await asyncio.to_thread(dest_path.write_bytes, data)
        return len(data)

    async def create_presigned_put(
        self,
        *,
        object_key: str,
        content_type: str,
        content_length: int,
        expires_seconds: int = 600,
    ) -> PresignedUpload | None:
        """Issue a short-lived direct browser PUT URL if supported by this storage backend.

        Returns `None` when the backend does not support direct browser upload (caller falls back to proxy).
        """
        return None

    async def create_presigned_get(
        self, object_key: str, *, expires_seconds: int = 900
    ) -> str | None:
        """Issue a short-lived presigned GET URL for private-read object storage, or `None` if unsupported."""
        return None

    async def head_object(self, object_key: str) -> ObjectHead | None:
        """Return object size and content_type via HEAD request, or `None` if missing/unsupported."""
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
        local_copy_path: Path | None = None,
    ) -> StoredObject:
        """Download temporary vendor media (e.g. 24h Ark URL) via SpooledTemporaryFile and persist permanently."""
        current_url = (source_url or "").strip()
        is_mocked_http = httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT
        content_type = "application/octet-stream"
        total = 0
        spool = tempfile.SpooledTemporaryFile(
            max_size=_MIRROR_SPOOL_MEMORY_LIMIT,
            mode="w+b",
        )
        try:
            async with _borrow_mirror_http_client(timeout_seconds) as client:
                is_mocked_client = is_mocked_http or not isinstance(
                    client, _ORIG_HTTPX_ASYNC_CLIENT
                )
                completed = False
                for _hop in range(5):
                    if not await is_safe_remote_http_url(
                        current_url, allow_unresolvable_mock=is_mocked_client
                    ):
                        raise ValueError(f"Refusing to mirror media from unsafe URL: {current_url}")
                    stream_ctx = (
                        client.stream("GET", current_url, timeout=timeout_seconds)
                        if isinstance(client, _ORIG_HTTPX_ASYNC_CLIENT)
                        else client.stream("GET", current_url)
                    )
                    async with stream_ctx as resp:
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
                        total = 0
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            total += len(chunk)
                            if total > max_bytes:
                                raise ValueError(
                                    f"Mirrored media exceeds {max_bytes // (1024 * 1024)}MB safety limit."
                                )
                            if total > _MIRROR_SPOOL_MEMORY_LIMIT or getattr(spool, "_rolled", False):
                                await asyncio.to_thread(spool.write, chunk)
                            else:
                                spool.write(chunk)
                        completed = True
                        break
                if not completed:
                    raise ValueError("Mirrored media failed to resolve after redirects.")

            if local_copy_path is not None:
                def _copy_spool_to_local() -> None:
                    local_copy_path.parent.mkdir(parents=True, exist_ok=True)
                    spool.seek(0)
                    with local_copy_path.open("wb") as dst:
                        shutil.copyfileobj(spool, dst, length=1024 * 1024)
                    spool.seek(0)

                await asyncio.to_thread(_copy_spool_to_local)
            elif getattr(spool, "_rolled", True):
                await asyncio.to_thread(spool.seek, 0)
            else:
                spool.seek(0)
            object_key = self.build_object_key(
                category=category,
                filename=filename,
                content_type=content_type,
            )
            return await self.put_file(
                spool,
                object_key=object_key,
                content_type=content_type,
                size=total,
            )
        finally:
            if getattr(spool, "_rolled", True):
                await asyncio.to_thread(spool.close)
            else:
                spool.close()


async def cleanup_orphan_storage_keys(
    store: StorageProvider,
    keys: Iterable[str],
    *,
    timeout_sec: float = 5.0,
) -> None:
    """Best-effort bounded concurrent deletion of orphan uploaded storage keys."""
    unique_keys = list(dict.fromkeys(k for k in keys if k))
    if not unique_keys:
        return

    async def _delete_all() -> None:
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    *(store.delete(k) for k in unique_keys),
                    return_exceptions=True,
                ),
                timeout=timeout_sec,
            )
        except Exception:
            pass

    try:
        await asyncio.shield(_delete_all())
    except BaseException:
        pass
