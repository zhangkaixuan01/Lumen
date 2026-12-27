"""Download a finished generation, without retrying creation or storage writes."""

from __future__ import annotations

import asyncio
import re
from typing import BinaryIO
from urllib.parse import urljoin

import httpx

from app.storage import base
from app.storage.generation import check_download_active
from app.storage.media import _retryable

_GENERIC = {"", "application/octet-stream", "binary/octet-stream", "application/binary"}
_CATEGORIES = {"audio", "image", "video"}


def _signature(raw: bytes) -> str:
    if raw.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")):
        return "image"
    if raw.startswith(b"RIFF"):
        return {b"WAVE": "audio", b"WEBP": "image", b"AVI ": "video"}.get(raw[8:12], "")
    if raw.startswith((b"ID3", b"fLaC")):
        return "audio"
    if raw[4:8] == b"ftyp":
        # MP4 and Ogg can carry either audio or video. Avoid guessing ambiguous tracks.
        return {b"avif": "image", b"heic": "image", b"M4A ": "audio", b"qt  ": "video"}.get(raw[8:12], "av")
    if raw.startswith((b"OggS", b"\x1aE\xdf\xa3")):
        return "av"
    head = raw.lstrip(b"\xef\xbb\xbf \r\n\t").lower()
    head = re.sub(rb"^(?:<\?xml[^>]*>\s*|<!--.*?-->\s*)+", b"", head, flags=re.S)
    if head.startswith(b"<svg"):
        return "image"
    if head.startswith((b"<!doctype html", b"<html", b"<body", b"<head", b"<script", b"<error")) or re.match(
        rb'^(?:\{\s*"|\[\s*\{|\[\s*"|\[\s*\]|\{\s*\})', head
    ):
        return "error"
    return ""


def validate_generated_media(raw: bytes, content_type: str, expected: str) -> None:
    """Reject positive mismatches. Unknown codecs, PCM and genuine SVG remain valid."""
    if expected not in _CATEGORIES:
        return
    declared = content_type.lower().split(";")[0].strip()
    group = declared.partition("/")[0]
    invalid = group in _CATEGORIES and group != expected
    invalid |= declared in ("application/xhtml+xml", "application/json")
    invalid |= declared.endswith("+json")
    invalid |= group == "text" and declared != "text/xml"
    signature = _signature(raw[:1024])
    invalid |= declared in ("application/xml", "text/xml") and signature != "image"
    if invalid or (signature and signature != expected and not (signature == "av" and expected in ("audio", "video"))):
        raise ValueError("生成结果的文件内容与媒体类型不符，请检查供应商返回的文件")


async def download_source(
    store: base.StorageProvider,
    spool: BinaryIO,
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    fallback: str | None,
    expected: str | None,
) -> tuple[int, str]:
    """Retry only the source GET. Restart at the original URL in case signed redirects changed."""
    async with asyncio.timeout(timeout):
        for attempt in range(3):
            await check_download_active(store)
            try:
                return await _download_once(store, spool, url, timeout, max_bytes, fallback, expected)
            except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                if attempt == 2 or not _retryable(exc):
                    raise
                await check_download_active(store)
                await asyncio.sleep(0.25 * 2**attempt)
                await asyncio.to_thread(spool.seek, 0)
                await asyncio.to_thread(spool.truncate, 0)
    raise AssertionError("unreachable")


async def _download_once(
    store: base.StorageProvider,
    spool: BinaryIO,
    url: str,
    timeout: float,
    max_bytes: int,
    fallback: str | None,
    expected: str | None,
) -> tuple[int, str]:
    async with base._borrow_mirror_http_client(timeout) as client:
        real = isinstance(client, base._ORIG_HTTPX_ASYNC_CLIENT)
        mocked = not real or httpx.AsyncClient is not base._ORIG_HTTPX_ASYNC_CLIENT
        for _ in range(5):
            if not await base.is_safe_remote_http_url(url, allow_unresolvable_mock=mocked):
                raise ValueError("Refusing to mirror media from unsafe URL")
            async with client.stream("GET", url, **({"timeout": timeout} if real else {})) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location", "").strip()
                    if not location:
                        raise ValueError("Mirrored media redirect missed Location header.")
                    url = urljoin(url, location)
                    continue
                resp.raise_for_status()
                mime = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if mime in _GENERIC:
                    mime = (fallback or "application/octet-stream").split(";")[0].strip().lower()
                length = resp.headers.get("content-length", "")
                too_large = f"Mirrored media exceeds {max_bytes // (1024 * 1024)}MB safety limit."
                if length.isdigit() and int(length) > max_bytes:
                    raise ValueError(too_large)
                total = 0
                head = bytearray()
                next_check = asyncio.get_running_loop().time() + 1.0
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(too_large)
                    if len(head) < 1024:
                        head.extend(chunk[: 1024 - len(head)])
                    if asyncio.get_running_loop().time() >= next_check:
                        await check_download_active(store)
                        next_check = asyncio.get_running_loop().time() + 1.0
                    if total > base._MIRROR_SPOOL_MEMORY_LIMIT or getattr(spool, "_rolled", False):
                        await asyncio.to_thread(spool.write, chunk)
                    else:
                        spool.write(chunk)
                validate_generated_media(bytes(head), mime, expected or (fallback or "").partition("/")[0])
                await check_download_active(store)
                return total, mime
        raise ValueError("Mirrored media exceeded maximum redirects.")
