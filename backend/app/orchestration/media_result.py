"""Mirror generated assets without taking ownership of the caller's transaction."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasNode
from app.orchestration.media_processing import _b64decode_async
from app.storage import StorageProvider
from app.storage.media import upload_media_bytes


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
    max_mirror_bytes: int | None = None,
    pending_assets: list[Asset] | None = None,
    local_copy_path: Path | None = None,
) -> dict[str, Any]:
    """Always mirror vendor/generated media into our configured StorageProvider so URLs never expire."""
    if media_url and media_url.startswith("data:"):
        header, _, b64_payload = media_url.partition(",")
        data_mime = mime_type
        if ";" in header and header.startswith("data:"):
            parsed_m = header[5:].split(";", 1)[0].strip()
            if parsed_m:
                data_mime = parsed_m
        raw_data = await _b64decode_async(b64_payload)
        key = storage.build_object_key(
            category=f"canvas/{node.canvas_id}",
            content_type=data_mime,
        )
        stored = await upload_media_bytes(storage, raw_data, object_key=key, content_type=data_mime)
    elif media_url:
        mirror_kwargs: dict[str, Any] = {
            "category": f"canvas/{node.canvas_id}",
            "fallback_content_type": (mime_type if mime_type and mime_type != "application/octet-stream" else None),
        }
        if max_mirror_bytes is not None:
            mirror_kwargs["max_bytes"] = max_mirror_bytes
        if local_copy_path is not None:
            mirror_sig = inspect.signature(storage.mirror_from_url).parameters
            if "local_copy_path" in mirror_sig or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in mirror_sig.values()
            ):
                mirror_kwargs["local_copy_path"] = local_copy_path
        stored = await storage.mirror_from_url(media_url, **mirror_kwargs)
    elif media_bytes is not None:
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

    eff_media_type = (media_type_override or node.node_type or "image").strip()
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
        "asset_id": asset_id,
    }
