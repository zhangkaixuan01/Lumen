"""Read-only media smoke check and an explicit, isolated storage round trip."""

from __future__ import annotations

import asyncio
import base64
import secrets
import subprocess
from contextlib import suppress

from app.core.config import Settings
from app.storage.base import StorageProvider


def media_check() -> str:
    """Feed generated video, audio and in-memory subtitles to the actual renderer binary."""
    import imageio_ffmpeg

    from app.services.timeline_renderer import _select_cjk_subtitle_font

    text = base64.b64encode("1\n00:00:00,000 --> 00:00:01,000\n测试\n\n".encode()).decode()
    font = _select_cjk_subtitle_font()
    filters = f"crop=300:170,subtitles=filename='data\\:text/plain;base64,{text}':force_style='Fontname={font}'"
    cmd = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-nostdin",
        "-hide_banner",
        "-f",
        "lavfi",
        "-i",
        "color=size=320x180:duration=0.2",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=duration=0.2",
        "-vf",
        filters,
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        "-f",
        "null",
        "-",
    ]
    process = subprocess.run(cmd, timeout=8, capture_output=True)
    if process.returncode:
        return "ffmpeg_failed"
    logs = process.stderr.lower()
    if (
        b"fontselect:" not in logs
        or b"failed to find any fallback" in logs
        or b"glyph 0x" in logs
        and b"not found" in logs
        and logs.count(b"fontselect:") < 2
    ):
        return "font_unverified"
    return "encoded"


async def probe_storage(provider: StorageProvider, settings: Settings, timeout: float) -> tuple[str, str | None]:
    """Only ever touch this random object. Never list a bucket or follow a signed URL."""
    key = f"lumen-check/{secrets.token_hex(20)}.bin"
    data = secrets.token_bytes(1024)
    stage = "write"
    result = "verified"
    cleanup = None
    try:
        async with asyncio.timeout(timeout):
            await provider.put_bytes(data, object_key=key, content_type="application/octet-stream")
            stage = "read"
            if (await provider.get_bytes(key, max_bytes=len(data))) != data:
                result = "read_mismatch"
            if settings.storage_provider != "local" and settings.storage_private_bucket:
                stage = "sign"
                if not await provider.create_presigned_get(key, expires_seconds=90):
                    result = "sign_failed"
    except TimeoutError:
        result = stage + "_timeout"
        # A synchronous SDK may complete a background write after coroutine cancellation.
        if stage == "write":
            cleanup = key
    except Exception:
        result = stage + "_failed"
    finally:
        try:
            async with asyncio.timeout(timeout):
                await provider.delete(key)
                if await provider.head_object(key) is not None:
                    cleanup = key
        except Exception:
            cleanup = key
        if close := getattr(provider, "aclose", None):
            with suppress(Exception):
                async with asyncio.timeout(2):
                    await close()
    return result, cleanup
