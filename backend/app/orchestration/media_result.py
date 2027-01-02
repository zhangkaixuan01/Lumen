"""Mirror generated assets without taking ownership of the caller's transaction."""

from __future__ import annotations

import asyncio
import inspect
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote_to_bytes

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasNode
from app.orchestration.media_facts import delivered_facts
from app.orchestration.media_processing import _b64decode_async
from app.storage import StorageProvider
from app.storage.media import upload_media_bytes
from app.storage.mirror import validate_generated_media


def _check_size(size: int, limit: int | None) -> None:
    if limit is not None and size > limit:
        raise ValueError("生成结果超过媒体大小限制")


async def decode_generated_data_uri(
    url: str, fallback: str, expected: str, max_bytes: int | None = None
) -> tuple[bytes, str]:
    """Apply the same checks to inline results and generated sidecars."""
    header, sep, payload = url.partition(",")
    if not sep or not payload:
        raise ValueError("生成结果缺少媒体数据")
    mime, *params = header[5:].lower().split(";")
    mime = mime.strip() or fallback
    if "base64" in params:
        if "%" in payload:
            payload = unquote_to_bytes(payload).decode("ascii")
        if not payload.isascii() or any(ch in payload for ch in " \n\r\t"):
            payload = "".join(payload.split())
        if max_bytes is not None:
            _check_size(len(payload), 4 * ((max_bytes + 2) // 3))
        raw = await _b64decode_async(payload, validate=True)
    else:
        raw = unquote_to_bytes(payload)
    _check_size(len(raw), max_bytes)
    validate_generated_media(raw, mime, expected)
    return raw, mime


async def persist_media_result(
    db: AsyncSession,
    node: CanvasNode,
    storage: StorageProvider,
    media_url: str | None,
    media_bytes: bytes | None,
    mime_type: str,
    *,
    owner_user_id: str | None = None,
    prompt: str = "",
    media_type_override: str | None = None,
    sandbox_video_preview: bool = False,
    max_mirror_bytes: int | None = None,
    pending_assets: list[Asset] | None = None,
    local_copy_path: Path | None = None,
) -> dict[str, Any]:
    """Always mirror vendor/generated media into our configured StorageProvider so URLs never expire."""
    expected = (media_type_override or node.node_type or "image").strip()
    original = media_bytes if not media_url else None
    facts: dict[str, Any] = {}
    if media_url and media_url.startswith("data:"):
        raw_data, data_mime = await decode_generated_data_uri(media_url, mime_type, expected, max_mirror_bytes)
        key = storage.build_object_key(
            category=f"canvas/{node.canvas_id}",
            content_type=data_mime,
        )
        original = raw_data
        stored = await upload_media_bytes(storage, raw_data, object_key=key, content_type=data_mime)
    elif media_url:
        mirror_kwargs: dict[str, Any] = {
            "category": f"canvas/{node.canvas_id}",
            "fallback_content_type": (mime_type if mime_type and mime_type != "application/octet-stream" else None),
        }
        if max_mirror_bytes is not None:
            mirror_kwargs["max_bytes"] = max_mirror_bytes
        mirror_sig = inspect.signature(storage.mirror_from_url).parameters
        kwargs_ok = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in mirror_sig.values())
        if "expected_media_type" in mirror_sig or kwargs_ok:
            mirror_kwargs["expected_media_type"] = expected
        if local_copy_path is not None and ("local_copy_path" in mirror_sig or kwargs_ok):
            mirror_kwargs["local_copy_path"] = local_copy_path
        if (
            expected in {"image", "video"}
            and local_copy_path is None
            and not callable(getattr(storage, "_resolve_safe_path", None))
            and ("local_copy_path" in mirror_sig or kwargs_ok)
        ):
            with tempfile.TemporaryDirectory(prefix="lumen_probe_", ignore_cleanup_errors=True) as scratch:
                copy = Path(scratch) / "original"
                stored = await storage.mirror_from_url(media_url, local_copy_path=copy, **mirror_kwargs)
                facts = await asyncio.to_thread(delivered_facts, expected, None, copy)
        else:
            stored = await storage.mirror_from_url(media_url, **mirror_kwargs)
    elif media_bytes is not None:
        _check_size(len(media_bytes), max_mirror_bytes)
        # The offline video simulator creates a local SVG card. Never allow
        # this exception for a provider URL, data URI or real generation.
        preview = sandbox_video_preview and expected == "video" and mime_type == "image/svg+xml"
        validate_generated_media(media_bytes, mime_type, "image" if preview else expected)
        ext = ".svg" if mime_type == "image/svg+xml" else ".wav" if mime_type == "audio/wav" else None
        filename = f"{node.id}{ext}" if ext else None
        key = storage.build_object_key(
            category=f"canvas/{node.canvas_id}",
            filename=filename,
            content_type=mime_type,
        )
        stored = await upload_media_bytes(storage, media_bytes, object_key=key, content_type=mime_type)
    else:
        raise RuntimeError("Provider returned neither media_url nor media_bytes.")

    if not facts and expected in {"image", "video"} and stored.content_type != "image/svg+xml":
        local_path = local_copy_path
        if not original and not local_path and callable(getattr(storage, "_resolve_safe_path", None)):
            try:
                local_path = storage._resolve_safe_path(stored.object_key)
            except (ValueError, OSError):
                local_path = None
        if original or local_path:
            facts = await asyncio.to_thread(delivered_facts, expected, original, local_path)
    eff_media_type = expected
    asset_id = generate_id("ast")
    asset = Asset(
        id=asset_id,
        canvas_id=node.canvas_id,
        media_type=eff_media_type,
        storage_provider=stored.provider,
        object_key=stored.object_key,
        public_url=stored.public_url,
        thumbnail_url=stored.thumbnail_url or stored.public_url,
        mime_type=stored.content_type,
        file_size=stored.size,
        meta={
            "user_id": owner_user_id,
            "source_node_id": node.id,
            "title": node.title or eff_media_type,
            "prompt": prompt[:500],
            "saved": False,
            **facts,
        },
    )
    if pending_assets is not None:
        # Defer `db.add` until the final commit transaction AFTER `fresh_node is None` check
        # so zero PG transactions remain open during vendor downloads/mirroring.
        pending_assets.append(asset)
    else:
        db.add(asset)
        await db.flush()
    return {
        "url": stored.public_url,
        "thumbnail_url": stored.thumbnail_url or stored.public_url,
        "object_key": stored.object_key,
        "mime_type": stored.content_type,
        "size_bytes": stored.size,
        **facts,
        "asset_id": asset_id,
    }
