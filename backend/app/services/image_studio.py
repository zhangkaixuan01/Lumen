"""Deterministic lock-free Image & Video Frame Studio operations with SSRF & decompression-bomb guards."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextvars
import io
import ipaddress
import math
import mimetypes
import re
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
import imageio_ffmpeg
from PIL import Image, ImageChops, ImageEnhance, ImageOps

from app.core.config import get_settings
from app.storage import StorageProvider, get_storage_provider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    normalize_storage_object_key,
)
from app.storage.base import StorageObjectTooLargeError, create_ssrf_safe_sync_client
from app.storage.local import resolve_safe_local_path

MAX_STUDIO_IMAGE_PIXELS = 64_000_000
STUDIO_MAX_MEDIA_BYTES = 150 * 1024 * 1024
Image.MAX_IMAGE_PIXELS = MAX_STUDIO_IMAGE_PIXELS

_GRID_RE = re.compile(r"^\s*(\d+)\s*[xX×*]\s*(\d+)\s*$")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_CLOUD_IMDS_IPS = frozenset({"169.254.169.254", "100.100.100.200", "fd00:ec2::254"})


class SubprocessCancelToken:
    """Thread-safe tracker for child `Popen` processes so Stage B timeouts kill & reap FFmpeg before tempdir cleanup."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._procs: list[subprocess.Popen[Any]] = []

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def has_active_procs(self) -> bool:
        with self._lock:
            return bool(self._procs)

    def register(self, proc: subprocess.Popen[Any]) -> None:
        kill_now = False
        with self._lock:
            if self._cancelled:
                kill_now = True
            else:
                self._procs.append(proc)
        if kill_now:
            try:
                proc.kill()
            except Exception:
                pass

    def unregister(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            if proc in self._procs:
                self._procs.remove(proc)

    def cancel_and_kill_all(self, wait_timeout_sec: float = 3.0) -> None:
        with self._lock:
            self._cancelled = True
            procs = list(self._procs)
            self._procs.clear()
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        deadline = time.monotonic() + max(0.2, wait_timeout_sec)
        for proc in procs:
            if proc.poll() is None:
                rem = max(0.05, deadline - time.monotonic())
                try:
                    proc.wait(timeout=min(0.6, rem))
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=max(0.1, deadline - time.monotonic()))
                    except Exception:
                        pass


_ACTIVE_CANCEL_TOKEN: contextvars.ContextVar[SubprocessCancelToken | None] = contextvars.ContextVar(
    "studio_subprocess_cancel_token", default=None
)


def activate_subprocess_cancel_token(
    token: SubprocessCancelToken,
) -> contextvars.Token[SubprocessCancelToken | None]:
    return _ACTIVE_CANCEL_TOKEN.set(token)


def reset_subprocess_cancel_token(
    ctx_token: contextvars.Token[SubprocessCancelToken | None],
) -> None:
    _ACTIVE_CANCEL_TOKEN.reset(ctx_token)


def run_ffmpeg_killable(
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout: float = 180.0,
    text: bool = True,
    cancel_token: SubprocessCancelToken | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Execute `cmd` via tracked `Popen` so outer `asyncio.wait_for` timeouts terminate/kill FFmpeg cleanly."""
    token = cancel_token if cancel_token is not None else _ACTIVE_CANCEL_TOKEN.get()
    if token is not None and token.cancelled:
        raise subprocess.TimeoutExpired(cmd, timeout)

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=text,
        encoding="utf-8" if text else None,
        errors="replace" if text else None,
    )
    if token is not None:
        token.register(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=3.0)
        except Exception:
            pass
        raise
    finally:
        if token is not None:
            token.unregister(proc)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def parse_grid_spec(grid: str) -> tuple[int, int]:
    """Parse grid spec like `'2x2'`, `'3x3'`, `'4x4'`, `'2x3'` into `(rows, cols)` (`<= 16` tiles)."""
    m = _GRID_RE.match(str(grid or "2x2"))
    if not m:
        raise ValueError(f"无效的宫格规格 '{grid}'，请使用如 2x2、3x3、4x4 格式")
    rows, cols = int(m.group(1)), int(m.group(2))
    if rows < 1 or cols < 1 or rows > 4 or cols > 4 or (rows * cols) > 16 or (rows * cols) < 2:
        raise ValueError(f"宫格切图规格 '{grid}' 超出允许范围（单边 1~4，总格数 2~16）")
    return rows, cols


def _is_disallowed_ip(ip_str: str) -> bool:
    """Return True if `ip_str` is non-global (e.g. 100.64.0.0/10), loopback, link-local, private, or reserved."""
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(
        not addr.is_global
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_private
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _append_endpoint_storage_origins(raw_values: list[str], raw_endpoint: str, bucket: str) -> None:
    clean_bucket = str(bucket or "").strip().strip("/")
    ep = str(raw_endpoint or "").strip().rstrip("/")
    if not clean_bucket or not ep:
        return
    ep_url = ep if ep.startswith(("http://", "https://")) else f"https://{ep}"
    try:
        ep_p = urlparse(ep_url)
    except ValueError:
        return
    host = (ep_p.hostname or "").strip().rstrip(".").lower()
    if not host:
        return
    scheme = (ep_p.scheme or "https").lower()
    if scheme not in ("http", "https"):
        scheme = "https"
    ep_path = (ep_p.path or "").rstrip("/")
    raw_values.append(f"{scheme}://{ep_p.netloc}{ep_path}/{clean_bucket}")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        is_ip = True
    except ValueError:
        is_ip = False
    if not is_ip:
        raw_values.append(f"{scheme}://{clean_bucket}.{ep_p.netloc}")


def _configured_public_storage_origins(storage: StorageProvider | None = None) -> list[str]:
    """Collect configured external object-storage base URLs allowed for internal bucket fetches."""
    raw_values: list[str] = []
    if storage is not None:
        for attr in ("public_base_url", "cdn_domain"):
            val = str(getattr(storage, attr, "") or "").strip()
            if val:
                raw_values.append(val)
        inst_bucket = str(getattr(storage, "bucket", "") or getattr(storage, "bucket_name", "") or "").strip()
        for ep_attr in ("endpoint_url", "endpoint"):
            ep_val = str(getattr(storage, ep_attr, "") or "").strip()
            if ep_val and inst_bucket:
                _append_endpoint_storage_origins(raw_values, ep_val, inst_bucket)
        try:
            probe = storage.get_public_url("__lumen_probe__")
            if probe and probe.endswith("/__lumen_probe__"):
                raw_values.append(probe[: -len("/__lumen_probe__")])
        except Exception:
            pass
    try:
        s = get_settings()
    except Exception:
        s = None
    if s is not None:
        for raw in (
            getattr(s, "storage_public_base_url", ""),
            getattr(s, "s3_public_base_url", ""),
            getattr(s, "tos_cdn_domain", ""),
            getattr(s, "s3_cdn_domain", ""),
            getattr(s, "oss_cdn_domain", ""),
        ):
            raw_values.append(str(raw or ""))
        _append_endpoint_storage_origins(
            raw_values,
            str(getattr(s, "tos_endpoint", "") or ""),
            str(getattr(s, "tos_bucket", "") or ""),
        )
        _append_endpoint_storage_origins(
            raw_values,
            str(getattr(s, "oss_endpoint", "") or ""),
            str(getattr(s, "oss_bucket", "") or ""),
        )
        s3_bucket = str(getattr(s, "s3_bucket", "") or "").strip().strip("/")
        _append_endpoint_storage_origins(
            raw_values,
            str(getattr(s, "s3_endpoint_url", "") or ""),
            s3_bucket,
        )
        s3_region = str(getattr(s, "s3_region", "") or "").strip()
        if s3_bucket and s3_region:
            raw_values.append(f"https://{s3_bucket}.s3.{s3_region}.amazonaws.com")

    candidates: list[str] = []
    for raw in raw_values:
        val = str(raw or "").strip().rstrip("/")
        if not val or val.startswith("/"):
            continue
        if not val.startswith(("http://", "https://")):
            val = f"https://{val}"
        parsed = urlparse(val)
        host = (parsed.hostname or "").strip().lower()
        if not host or host in ("localhost", "127.0.0.1", "::1", "0.0.0.0", *_CLOUD_IMDS_IPS):
            continue
        try:
            ip_obj = ipaddress.ip_address(host.split("%", 1)[0])
            eff_ip = ip_obj.ipv4_mapped if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped else ip_obj
            if (
                eff_ip.is_loopback
                or eff_ip.is_link_local
                or eff_ip.is_unspecified
                or eff_ip.is_multicast
                or str(eff_ip) in _CLOUD_IMDS_IPS
                or str(ip_obj) in _CLOUD_IMDS_IPS
            ):
                continue
        except ValueError:
            pass
        if val not in candidates:
            candidates.append(val)
    return candidates


def _matches_configured_storage_origin(
    url: str,
    *,
    allowed_public_bases: list[str] | None = None,
    storage: StorageProvider | None = None,
) -> bool:
    clean = str(url or "").strip()
    if not clean:
        return False
    clean_no_q = clean.split("?", 1)[0].split("#", 1)[0].lower()
    bases = (
        allowed_public_bases
        if allowed_public_bases is not None
        else _configured_public_storage_origins(storage=storage)
    )
    for base in bases:
        if not base:
            continue
        base_low = str(base).strip().rstrip("/").lower()
        if clean_no_q == base_low or clean_no_q.startswith(f"{base_low}/"):
            return True
    return False


def validate_safe_studio_url(
    url: str,
    *,
    allowed_public_bases: list[str] | None = None,
    storage: StorageProvider | None = None,
    allow_configured_storage: bool = False,
) -> str:
    """Validate an external `http(s)://` URL against SSRF (rejecting `file://`, loopback, metadata, RFC1918)."""
    clean = str(url or "").strip()
    if not clean:
        raise ValueError("媒体 URL 不能为空")

    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"拒绝不安全的媒体协议 '{scheme or 'unknown'}'（仅支持内部存储或 HTTP/HTTPS）")

    hostname = (parsed.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        raise ValueError("媒体 URL 缺少有效主机名")

    if hostname in ("localhost", "localhost.localdomain", "metadata.google.internal", "0.0.0.0") or hostname.endswith(
        ".localhost"
    ):
        raise ValueError("拒绝访问本地回环或元数据主机")

    matches_configured_storage = bool(
        allow_configured_storage
        and _matches_configured_storage_origin(
            clean,
            allowed_public_bases=allowed_public_bases,
            storage=storage,
        )
    )

    try:
        raw_port = parsed.port
    except ValueError as exc:
        raise ValueError("媒体 URL 端口号无效") from exc
    if not matches_configured_storage and raw_port not in (None, 80, 443):
        raise ValueError(f"拒绝访问非标准 HTTP/HTTPS 端口 ({raw_port})")

    # Check literal IP first
    try:
        ip_lit = ipaddress.ip_address(hostname)
        if _is_disallowed_ip(str(ip_lit)):
            # Never allow cloud metadata or loopback even if misconfigured
            check_ip = (
                ip_lit.ipv4_mapped if isinstance(ip_lit, ipaddress.IPv6Address) and ip_lit.ipv4_mapped else ip_lit
            )
            if (
                check_ip.is_loopback
                or check_ip.is_link_local
                or check_ip.is_unspecified
                or str(check_ip) in _CLOUD_IMDS_IPS
                or not matches_configured_storage
            ):
                raise ValueError(f"拒绝访问受限内网或本地地址 ({hostname})")
        return clean
    except ValueError as exc:
        if "拒绝访问" in str(exc):
            raise

    # Resolve DNS and verify EVERY returned IP
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"无法解析媒体主机名 '{hostname}'") from exc

    if not infos:
        raise ValueError(f"无法解析媒体主机名 '{hostname}'")

    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0])
        if _is_disallowed_ip(ip_str):
            ip_obj = ipaddress.ip_address(ip_str)
            eff_ip = ip_obj.ipv4_mapped if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped else ip_obj
            if (
                eff_ip.is_loopback
                or eff_ip.is_link_local
                or eff_ip.is_unspecified
                or str(eff_ip) in _CLOUD_IMDS_IPS
                or not matches_configured_storage
            ):
                raise ValueError(f"拒绝访问解析至内网或受限地址的媒体链接 ({hostname} -> {ip_str})")

    return clean


def resolve_internal_storage_path(
    url: str = "",
    *,
    storage: StorageProvider | None = None,
    object_key: str | None = None,
    authorized_internal: bool = False,
) -> Path | None:
    """If backed by `LocalStorageProvider`, safely resolve to a verified file inside `storage.root`.

    Fail-closed by default: callers MUST explicitly authorize the storage object key (via
    `app.storage.auth.is_storage_object_key_authorized`) and pass `authorized_internal=True`
    before resolving any internal storage URL or object key.
    """
    store = storage or get_storage_provider()
    clean_url = str(url or "").strip()
    raw_obj_key = str(object_key or "").strip() if object_key is not None else ""
    is_internal_url = bool(clean_url and is_internal_storage_url(clean_url, storage=store))

    if not authorized_internal:
        if is_internal_url or raw_obj_key:
            raise ValueError("拒绝未授权访问内部存储媒体资源")
        return None

    rel_candidates: list[str] = []
    if raw_obj_key:
        norm_ok = extract_storage_object_key(object_key=raw_obj_key, storage=store)
        if norm_ok is None:
            raise ValueError("拒绝越界或非法存储路径访问")
        rel_candidates.append(norm_ok)

    if is_internal_url:
        url_key = extract_storage_object_key(clean_url, storage=store)
        if url_key is None:
            raise ValueError("拒绝越界或非法内部存储链接")
        rel_candidates.append(url_key)

    local_root: Path | None = getattr(store, "root", None)
    legacy_root: Path | None = None
    if local_root is None:
        cand_legacy = getattr(store, "_legacy_local_root", None)
        if isinstance(cand_legacy, Path) and cand_legacy.is_dir():
            legacy_root = cand_legacy

    effective_root = local_root if local_root is not None else legacy_root
    if effective_root is None:
        return None

    for rel in dict.fromkeys(rel_candidates):
        norm_rel = normalize_storage_object_key(rel)
        if norm_rel is None:
            raise ValueError("拒绝越界存储路径访问")
        if local_root is not None and hasattr(store, "_resolve_safe_path"):
            try:
                cand = store._resolve_safe_path(norm_rel)  # type: ignore[attr-defined]
            except ValueError:
                raise ValueError("拒绝越界存储路径访问") from None
        else:
            try:
                cand = resolve_safe_local_path(effective_root, norm_rel)
            except ValueError:
                raise ValueError("拒绝越界存储路径访问") from None
        if cand.is_file():
            return cand
    return None


def _read_non_local_storage_bytes_sync(
    store: StorageProvider,
    object_key: str,
    *,
    max_bytes: int,
    timeout_sec: float,
    event_loop: asyncio.AbstractEventLoop | None = None,
) -> bytes | None:
    """Read an authorized object from non-local storage (`tos`/`s3`/`oss`) via authenticated SDK."""

    async def _fetch() -> bytes | None:
        return await asyncio.wait_for(
            store.get_bytes(object_key, max_bytes=max_bytes),
            timeout=timeout_sec,
        )

    try:
        if event_loop is not None and event_loop.is_running():
            try:
                cur_loop = asyncio.get_running_loop()
            except RuntimeError:
                cur_loop = None
            if cur_loop is not event_loop:
                fut = asyncio.run_coroutine_threadsafe(
                    store.get_bytes(object_key, max_bytes=max_bytes),
                    event_loop,
                )
                try:
                    return fut.result(timeout=timeout_sec)
                except BaseException:
                    fut.cancel()
                    raise

        try:
            asyncio.get_running_loop()
            has_running_loop = True
        except RuntimeError:
            has_running_loop = False

        if not has_running_loop:
            return asyncio.run(_fetch())

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(asyncio.run, _fetch())
        try:
            return fut.result(timeout=timeout_sec)
        except BaseException:
            fut.cancel()
            raise
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    except StorageObjectTooLargeError as exc:
        raise ValueError(f"媒体文件大小超出上限 ({max_bytes // (1024 * 1024)}MB)") from exc


def load_studio_media_bytes_sync(
    url: str,
    *,
    storage: StorageProvider | None = None,
    object_key: str | None = None,
    max_bytes: int = STUDIO_MAX_MEDIA_BYTES,
    timeout_sec: float = 45.0,
    authorized_internal: bool = False,
    event_loop: asyncio.AbstractEventLoop | None = None,
    _skip_sdk_fetch: bool = False,
) -> tuple[bytes, str]:
    """Synchronously load media `(bytes, mime_type)` via authorized internal storage or pinned SSRF-safe HTTP(S)."""
    store = storage or get_storage_provider()
    local_file = resolve_internal_storage_path(
        url,
        storage=store,
        object_key=object_key,
        authorized_internal=authorized_internal,
    )
    if local_file is not None:
        sz = local_file.stat().st_size
        if sz > max_bytes:
            raise ValueError(f"媒体文件大小超出上限 ({max_bytes // (1024 * 1024)}MB)")
        mime = mimetypes.guess_type(local_file.name)[0] or "application/octet-stream"
        return local_file.read_bytes(), mime

    clean_url = str(url or "").strip()
    raw_obj_key = str(object_key or "").strip() if object_key is not None else ""
    orig_was_internal = bool(clean_url and is_internal_storage_url(clean_url, storage=store))
    orig_key = (
        extract_storage_object_key(
            clean_url,
            object_key=raw_obj_key or None,
            storage=store,
        )
        if (orig_was_internal or raw_obj_key)
        else None
    )
    if orig_was_internal or raw_obj_key:
        if not authorized_internal:
            raise ValueError("拒绝未授权访问内部存储媒体资源")
        if orig_key is None:
            raise ValueError("拒绝越界或非法内部存储链接")
        if getattr(store, "root", None) is not None:
            raise ValueError("内部存储媒体文件不存在")
        if not _skip_sdk_fetch:
            sdk_bytes = _read_non_local_storage_bytes_sync(
                store,
                orig_key,
                max_bytes=max_bytes,
                timeout_sec=timeout_sec,
                event_loop=event_loop,
            )
            if sdk_bytes is not None:
                mime = mimetypes.guess_type(orig_key)[0] or "application/octet-stream"
                return sdk_bytes, mime
        if not clean_url.startswith(("http://", "https://")):
            raise ValueError("内部存储媒体文件不存在")

    if clean_url.startswith("data:"):
        header, _, b64_part = clean_url.partition(",")
        if ";base64" not in header or not b64_part:
            raise ValueError("不支持的 data URI 格式")
        max_b64_len = ((max_bytes + 2) // 3) * 4 + 1024
        if len(b64_part) > max_b64_len:
            raise ValueError(f"内联媒体大小超出上限 ({max_bytes // (1024 * 1024)}MB)")
        mime = header[5:].split(";", 1)[0].strip() or "application/octet-stream"
        try:
            raw = base64.b64decode(b64_part, validate=False)
        except Exception as exc:
            raise ValueError("无效的 base64 内联媒体数据") from exc
        if len(raw) > max_bytes:
            raise ValueError(f"内联媒体大小超出上限 ({max_bytes // (1024 * 1024)}MB)")
        return raw, mime

    current_url = validate_safe_studio_url(
        clean_url,
        storage=store,
        allow_configured_storage=authorized_internal,
    )
    with create_ssrf_safe_sync_client(
        timeout=timeout_sec,
        follow_redirects=False,
        allow_configured_storage=authorized_internal,
    ) as client:
        for _hop in range(4):
            with client.stream("GET", current_url) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location") or ""
                    if not loc:
                        raise ValueError("媒体重定向缺少目标地址")
                    next_url = str(httpx.URL(current_url).join(loc))
                    next_is_storage = is_internal_storage_url(
                        next_url, storage=store
                    ) or _matches_configured_storage_origin(next_url, storage=store)
                    if next_is_storage:
                        next_key = extract_storage_object_key(next_url, storage=store)
                        if (
                            not authorized_internal
                            or not orig_was_internal
                            or orig_key is None
                            or next_key is None
                            or next_key != orig_key
                        ):
                            raise ValueError("拒绝重定向至未授权内部存储地址")
                    current_url = validate_safe_studio_url(
                        next_url,
                        storage=store,
                        allow_configured_storage=bool(authorized_internal and orig_was_internal),
                    )
                    continue
                resp.raise_for_status()
                clen_raw = (resp.headers.get("content-length") or "").strip()
                if clen_raw.isdigit() and int(clen_raw) > max_bytes:
                    raise ValueError(f"下载媒体超过大小上限 ({max_bytes // (1024 * 1024)}MB)")
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"下载媒体超过大小上限 ({max_bytes // (1024 * 1024)}MB)")
                    chunks.append(chunk)
                ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip()
                mime = ctype or mimetypes.guess_type(urlparse(current_url).path)[0] or "application/octet-stream"
                return b"".join(chunks), mime

    raise ValueError("媒体链接重定向次数过多")


def load_studio_media_to_path_sync(
    url: str,
    dest_dir: Path,
    *,
    filename_prefix: str = "studio_src",
    default_ext: str = ".bin",
    storage: StorageProvider | None = None,
    object_key: str | None = None,
    max_bytes: int = STUDIO_MAX_MEDIA_BYTES,
    timeout_sec: float = 60.0,
    authorized_internal: bool = False,
    event_loop: asyncio.AbstractEventLoop | None = None,
) -> Path:
    """Resolve media to a local `Path` (reusing `LocalStorageProvider` file directly when authorized)."""
    local_file = resolve_internal_storage_path(
        url,
        storage=storage,
        object_key=object_key,
        authorized_internal=authorized_internal,
    )
    if local_file is not None:
        if local_file.stat().st_size > max_bytes:
            raise ValueError(f"媒体文件大小超出上限 ({max_bytes // (1024 * 1024)}MB)")
        return local_file

    data, mime = load_studio_media_bytes_sync(
        url,
        storage=storage,
        object_key=object_key,
        max_bytes=max_bytes,
        timeout_sec=timeout_sec,
        authorized_internal=authorized_internal,
        event_loop=event_loop,
    )
    ext = mimetypes.guess_extension(mime) or default_ext
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_path = dest_dir / f"{filename_prefix}{ext}"
    out_path.write_bytes(data)
    return out_path


async def load_studio_media_bytes(
    url: str,
    *,
    storage: StorageProvider | None = None,
    object_key: str | None = None,
    max_bytes: int = STUDIO_MAX_MEDIA_BYTES,
    timeout_sec: float = 45.0,
    authorized_internal: bool = False,
) -> tuple[bytes, str]:
    """Asynchronously load media `(bytes, mime_type)` via local path, authenticated SDK, or SSRF-safe HTTP."""
    store = storage or get_storage_provider()
    local_file = resolve_internal_storage_path(
        url,
        storage=store,
        object_key=object_key,
        authorized_internal=authorized_internal,
    )
    if local_file is not None:
        sz = (await asyncio.to_thread(local_file.stat)).st_size
        if sz > max_bytes:
            raise ValueError(f"媒体文件大小超出上限 ({max_bytes // (1024 * 1024)}MB)")
        mime = mimetypes.guess_type(local_file.name)[0] or "application/octet-stream"
        return await asyncio.to_thread(local_file.read_bytes), mime

    clean_url = str(url or "").strip()
    raw_obj_key = str(object_key or "").strip() if object_key is not None else ""
    orig_was_internal = bool(clean_url and is_internal_storage_url(clean_url, storage=store))
    orig_key = (
        extract_storage_object_key(
            clean_url,
            object_key=raw_obj_key or None,
            storage=store,
        )
        if (orig_was_internal or raw_obj_key)
        else None
    )
    if orig_was_internal or raw_obj_key:
        if not authorized_internal:
            raise ValueError("拒绝未授权访问内部存储媒体资源")
        if orig_key is None:
            raise ValueError("拒绝越界或非法内部存储链接")
        if getattr(store, "root", None) is not None:
            raise ValueError("内部存储媒体文件不存在")
        try:
            sdk_bytes = await asyncio.wait_for(
                store.get_bytes(orig_key, max_bytes=max_bytes),
                timeout=timeout_sec,
            )
        except StorageObjectTooLargeError as exc:
            raise ValueError(f"媒体文件大小超出上限 ({max_bytes // (1024 * 1024)}MB)") from exc
        if sdk_bytes is not None:
            mime = mimetypes.guess_type(orig_key)[0] or "application/octet-stream"
            return sdk_bytes, mime
        if not clean_url.startswith(("http://", "https://")):
            raise ValueError("内部存储媒体文件不存在")

    loop = asyncio.get_running_loop()
    return await asyncio.to_thread(
        load_studio_media_bytes_sync,
        url,
        storage=store,
        object_key=object_key,
        max_bytes=max_bytes,
        timeout_sec=timeout_sec,
        authorized_internal=authorized_internal,
        event_loop=loop,
        _skip_sdk_fetch=True,
    )


async def load_studio_media_to_path(
    url: str,
    dest_dir: Path,
    *,
    filename_prefix: str = "studio_src",
    default_ext: str = ".bin",
    storage: StorageProvider | None = None,
    object_key: str | None = None,
    max_bytes: int = STUDIO_MAX_MEDIA_BYTES,
    timeout_sec: float = 60.0,
    authorized_internal: bool = False,
) -> Path:
    """Asynchronously resolve media to a local `Path` (reusing authorized local file or loading via SDK/HTTP)."""
    store = storage or get_storage_provider()
    local_file = resolve_internal_storage_path(
        url,
        storage=store,
        object_key=object_key,
        authorized_internal=authorized_internal,
    )
    if local_file is not None:
        sz = (await asyncio.to_thread(local_file.stat)).st_size
        if sz > max_bytes:
            raise ValueError(f"媒体文件大小超出上限 ({max_bytes // (1024 * 1024)}MB)")
        return local_file

    # The internal path check above validates authorization and object-key syntax first.
    # Preserve the existing SDK/HTTP fallback for providers without disk streaming.
    if (
        authorized_internal
        and object_key
        and getattr(store, "root", None) is None
        and getattr(type(store), "download_to_file", None) not in (None, StorageProvider.download_to_file)
    ):
        key = extract_storage_object_key(url, object_key=object_key, storage=store)
        if not key:
            raise ValueError("拒绝越界或非法内部存储链接")
        suffix = Path(key).suffix.lower()
        ext = suffix if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix) else default_ext
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = dest_dir / f"{filename_prefix}{ext}"
        try:
            written = await asyncio.wait_for(
                store.download_to_file(key, target, max_bytes=max_bytes), timeout=timeout_sec
            )
        except StorageObjectTooLargeError as exc:
            raise ValueError(f"媒体文件大小超出上限 ({max_bytes // (1024 * 1024)}MB)") from exc
        if written is not None:
            if not 0 < written <= max_bytes or target.stat().st_size != written:
                target.unlink(missing_ok=True)
                raise ValueError("下载媒体文件大小异常")
            return target

    data, mime = await load_studio_media_bytes(
        url,
        storage=store,
        object_key=object_key,
        max_bytes=max_bytes,
        timeout_sec=timeout_sec,
        authorized_internal=authorized_internal,
    )
    ext = mimetypes.guess_extension(mime) or default_ext
    out_path = dest_dir / f"{filename_prefix}{ext}"

    def _write_out() -> None:
        dest_dir.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)

    await asyncio.to_thread(_write_out)
    return out_path


def _encode_pil_image(img: Image.Image) -> tuple[bytes, int, int, str]:
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    normalized = img.convert("RGBA") if has_alpha else img.convert("RGB")
    buf = io.BytesIO()
    normalized.save(buf, format="PNG", optimize=False)
    return buf.getvalue(), normalized.width, normalized.height, "image/png"


def _opt_float(val: Any, default: float) -> float:
    if val is None or val == "" or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _require_finite_float(val: Any, name: str) -> float:
    if isinstance(val, bool):
        raise ValueError(f"无效的数值参数 {name}")
    try:
        f = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"无效的数值参数 {name}: {val!r}") from exc
    if not math.isfinite(f):
        raise ValueError(f"参数 {name} 必须为有限数值")
    return f


def _require_finite_int(val: Any, name: str) -> int:
    f = _require_finite_float(val, name)
    return int(round(f))


def _apply_2d_relight_sync(img: Image.Image, opts: dict[str, Any] | None) -> Image.Image:
    """Apply deterministic 2D studio spotlight, warmth, brightness & rim-light via Pillow."""
    o = opts or {}
    raw_lx = o["light_x"] if "light_x" in o else o.get("lightX")
    raw_ly = o["light_y"] if "light_y" in o else o.get("lightY")
    raw_rim = o["rim_light"] if "rim_light" in o else o.get("rimLight")
    light_x = max(0.0, min(1.0, _opt_float(raw_lx, 0.3)))
    light_y = max(0.0, min(1.0, _opt_float(raw_ly, 0.25)))
    brightness = max(0.4, min(1.8, _opt_float(o.get("brightness"), 1.08)))
    warmth = max(-100.0, min(100.0, _opt_float(o.get("warmth"), 25.0)))
    rim_light = max(0.0, min(100.0, _opt_float(raw_rim, 35.0)))

    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    alpha_band = img.convert("RGBA").getchannel("A") if has_alpha else None
    base_rgb = img.convert("RGB")
    base_rgb = ImageEnhance.Brightness(base_rgb).enhance(brightness)
    if rim_light > 1.0:
        base_rgb = ImageEnhance.Contrast(base_rgb).enhance(1.0 + rim_light * 0.0018)

    w, h = base_rgb.size
    # Build low-res radial light gradient (128px max side) and upscale smoothly for fast execution
    gw = max(32, min(128, w))
    gh = max(32, min(128, round(gw * h / max(1, w))))
    lx = light_x * gw
    ly = light_y * gh
    radius = max(1.0, (gw**2 + gh**2) ** 0.5 * 0.88)

    warm_r = 255.0 if warmth >= 0 else max(180.0, 255.0 + warmth * 0.6)
    warm_g = max(180.0, 240.0 - warmth * 0.25) if warmth >= 0 else max(190.0, 245.0 + warmth * 0.15)
    warm_b = max(110.0, 210.0 - warmth * 0.9) if warmth >= 0 else 255.0

    light_map = Image.new("RGB", (gw, gh))
    px = light_map.load()
    assert px is not None
    for y in range(gh):
        dy2 = (y - ly) ** 2
        for x in range(gw):
            dist = ((x - lx) ** 2 + dy2) ** 0.5
            t = min(1.0, dist / radius)
            # Smooth highlight near light source -> gentle vignette falloff at far edge
            gain = 1.18 * (1.0 - t) ** 1.3 + 0.72 * t
            r_v = int(max(0, min(255, round(warm_r * gain))))
            g_v = int(max(0, min(255, round(warm_g * gain))))
            b_v = int(max(0, min(255, round(warm_b * gain))))
            px[x, y] = (r_v, g_v, b_v)
    light_full = light_map.resize((w, h), Image.Resampling.BILINEAR)
    relit = ImageChops.multiply(base_rgb, light_full)
    # Blend with base so shadows remain natural and crisp
    relit = Image.blend(base_rgb, relit, 0.52)
    if alpha_band is not None:
        rgba = relit.convert("RGBA")
        rgba.putalpha(alpha_band)
        return rgba
    return relit


def process_image_studio_sync(
    image_bytes: bytes,
    *,
    mode: Literal["split_grid", "crop", "resize", "relight"],
    grid: str = "2x2",
    crop_pct: dict[str, float] | None = None,
    target_size: dict[str, int] | None = None,
    relight_opts: dict[str, Any] | None = None,
) -> list[tuple[bytes, int, int, str]]:
    """Run deterministic Pillow Studio operations (`split_grid`, `crop`, `resize`, `relight`) with 64MP bomb guard.

    Returns `list[(encoded_bytes, width, height, mime_type)]`.
    """
    Image.MAX_IMAGE_PIXELS = MAX_STUDIO_IMAGE_PIXELS
    if not image_bytes:
        raise ValueError("输入图像数据为空")

    with Image.open(io.BytesIO(image_bytes)) as raw_img:
        if raw_img.width * raw_img.height > MAX_STUDIO_IMAGE_PIXELS:
            raise ValueError(f"图像分辨率过大 ({raw_img.width}x{raw_img.height})，超出 64MP 安全上限")
        img = ImageOps.exif_transpose(raw_img)
        img.load()

    orig_w, orig_h = img.width, img.height
    if orig_w < 2 or orig_h < 2:
        raise ValueError("图像尺寸过小，无法处理")

    if mode == "split_grid":
        rows, cols = parse_grid_spec(grid)
        if orig_w < cols * 4 or orig_h < rows * 4:
            raise ValueError(f"原图尺寸 ({orig_w}x{orig_h}) 过小，无法切分为 {rows}x{cols} 宫格")
        tiles: list[tuple[bytes, int, int, str]] = []
        for r in range(rows):
            y0 = round(r * orig_h / rows)
            y1 = round((r + 1) * orig_h / rows)
            for c in range(cols):
                x0 = round(c * orig_w / cols)
                x1 = round((c + 1) * orig_w / cols)
                tile = img.crop((x0, y0, max(x0 + 1, x1), max(y0 + 1, y1)))
                tiles.append(_encode_pil_image(tile))
        return tiles

    if mode == "crop":
        spec = crop_pct or {}
        raw_x_in = spec.get("x", spec.get("left"))
        raw_y_in = spec.get("y", spec.get("top"))
        raw_x = 0.0 if raw_x_in in (None, "") else _require_finite_float(raw_x_in, "crop_pct.x")
        raw_y = 0.0 if raw_y_in in (None, "") else _require_finite_float(raw_y_in, "crop_pct.y")
        raw_w_val = spec.get("w", spec.get("width"))
        raw_h_val = spec.get("h", spec.get("height"))
        parsed_w = _require_finite_float(raw_w_val, "crop_pct.w") if raw_w_val not in (None, "") else None
        parsed_h = _require_finite_float(raw_h_val, "crop_pct.h") if raw_h_val not in (None, "") else None
        present_vals = [raw_x, raw_y]
        if parsed_w is not None:
            present_vals.append(parsed_w)
        if parsed_h is not None:
            present_vals.append(parsed_h)
        # Auto-detect `0..1` normalized coordinates (e.g. `{x:0.1, y:0.1, w:0.8, h:0.8}`) vs `0..100` pct,
        # requiring at least one strictly fractional `(0, 1)` coordinate so `{w:1, h:1}` means 1%, NOT 100%!
        scale = (
            100.0
            if (any(0.0 < v < 1.0 for v in present_vals) and min(present_vals) >= 0.0 and max(present_vals) <= 1.0)
            else 1.0
        )
        px = max(0.0, min(99.0, raw_x * scale))
        py = max(0.0, min(99.0, raw_y * scale))
        pw = max(
            1.0,
            min(
                100.0 - px,
                parsed_w * scale if parsed_w is not None else (100.0 - px),
            ),
        )
        ph = max(
            1.0,
            min(
                100.0 - py,
                parsed_h * scale if parsed_h is not None else (100.0 - py),
            ),
        )

        x0 = max(0, min(orig_w - 1, round(orig_w * px / 100.0)))
        y0 = max(0, min(orig_h - 1, round(orig_h * py / 100.0)))
        x1 = max(x0 + 1, min(orig_w, round(orig_w * (px + pw) / 100.0)))
        y1 = max(y0 + 1, min(orig_h, round(orig_h * (py + ph) / 100.0)))
        cropped = img.crop((x0, y0, x1, y1))
        return [_encode_pil_image(cropped)]

    if mode == "resize":
        ts = target_size or {}
        raw_tw = ts.get("w", ts.get("width"))
        raw_th = ts.get("h", ts.get("height"))
        if raw_tw in (None, "") and raw_th in (None, ""):
            raise ValueError("resize 模式需要提供 target_size={'w': ..., 'h': ...}")
        if raw_tw not in (None, "") and raw_th not in (None, ""):
            tw = _require_finite_int(raw_tw, "target_size.w")
            th = _require_finite_int(raw_th, "target_size.h")
        elif raw_tw not in (None, ""):
            tw = _require_finite_int(raw_tw, "target_size.w")
            th = round(tw * orig_h / orig_w)
        else:
            th = _require_finite_int(raw_th, "target_size.h")
            tw = round(th * orig_w / orig_h)
        tw = max(16, min(4096, tw))
        th = max(16, min(4096, th))
        resized = img.resize((tw, th), Image.Resampling.LANCZOS)
        return [_encode_pil_image(resized)]

    if mode == "relight":
        relit = _apply_2d_relight_sync(img, relight_opts)
        return [_encode_pil_image(relit)]

    raise ValueError(f"不支持的图像处理模式: {mode}")


def extract_video_frame_sync(
    video_path: Path,
    *,
    which: Literal["first", "last", "timestamp"] = "last",
    timestamp_sec: float | None = None,
) -> tuple[bytes, int, int]:
    """Extract a crisp native-resolution PNG frame (`first`, `last`, or `timestamp`) via FFmpeg."""
    if not video_path.is_file():
        raise ValueError("视频源文件不存在，无法抽帧")

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    probe_proc = run_ffmpeg_killable(
        [ffmpeg_exe, "-hide_banner", "-i", str(video_path)],
        timeout=30,
    )
    duration = 0.0
    m_dur = _DURATION_RE.search(probe_proc.stderr or "")
    if m_dur:
        duration = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))

    attempts: list[list[str]] = []
    if which == "first":
        attempts.append(["-ss", "0.000", "-i", str(video_path.resolve())])
    elif which == "timestamp" or (timestamp_sec is not None and which != "last"):
        ts = max(0.0, _opt_float(timestamp_sec, 0.0))
        if duration > 0.0:
            ts = min(ts, max(0.0, duration - 0.05))
        attempts.append(["-ss", f"{ts:.3f}", "-i", str(video_path.resolve())])
        attempts.append(["-sseof", "-0.1", "-i", str(video_path.resolve())])
    else:
        if duration > 0.0:
            seek_last = max(0.0, duration - 0.08)
            attempts.append(["-ss", f"{seek_last:.3f}", "-i", str(video_path.resolve())])
        attempts.append(["-sseof", "-0.1", "-i", str(video_path.resolve())])
        if duration > 0.25:
            attempts.append(["-ss", f"{max(0.0, duration - 0.25):.3f}", "-i", str(video_path.resolve())])
        attempts.append(["-ss", "0.000", "-i", str(video_path.resolve())])

    last_err = ""
    with tempfile.TemporaryDirectory(prefix="lumen_vframe_") as tmp_str:
        tmp_dir = Path(tmp_str)
        for a_idx, input_args in enumerate(attempts):
            out_png = tmp_dir / f"frame_{a_idx}.png"
            cmd = [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                *input_args,
                "-frames:v",
                "1",
                "-f",
                "image2",
                "-vcodec",
                "png",
                str(out_png.resolve()),
            ]
            proc = run_ffmpeg_killable(
                cmd,
                timeout=45,
            )
            if proc.returncode == 0 and out_png.is_file() and out_png.stat().st_size > 0:
                png_bytes = out_png.read_bytes()
                Image.MAX_IMAGE_PIXELS = MAX_STUDIO_IMAGE_PIXELS
                with Image.open(io.BytesIO(png_bytes)) as im:
                    w, h = im.width, im.height
                return png_bytes, w, h
            last_err = (proc.stderr or "").strip()[-280:]

    raise RuntimeError(f"FFmpeg 视频抽帧失败 ({which})：{last_err or '未生成有效图像帧'}")
