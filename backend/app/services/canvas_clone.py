"""Copy authorized internal objects and remap canvas-local references."""

from __future__ import annotations

import asyncio
import mimetypes
import weakref
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas
from app.storage.base import MAX_VIDEO_BYTES, StorageObjectTooLargeError, StorageProvider, StoredObject

_COPY_WIDTH = 2
_copy_limits: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()
CopySpec = tuple[str, str | None, str]
CopiedMedia = tuple[StoredObject, str, str, str]


async def public_team_asset_keys(db: AsyncSession, canvas_id: str, team_id: str | None, keys: list[str]) -> set[str]:
    """Public team shares grant access to canvas-bound and saved same-team assets only."""
    allowed: set[str] = set()
    for i in range(0, len(keys), 250):
        chunk = keys[i : i + 250]
        rows = await db.execute(
            select(Asset.object_key, Asset.canvas_id, Asset.meta, Canvas.space_type, Canvas.team_id)
            .outerjoin(Canvas, Canvas.id == Asset.canvas_id)
            .where(or_(Asset.object_key.in_(chunk), func.lower(Asset.object_key).in_([k.lower() for k in chunk])))
        )
        for key, owner_canvas, meta, space, owning_team in rows:
            info = meta or {}
            if owner_canvas == canvas_id:
                allowed.add(key.lower())
            elif (
                team_id
                and info.get("space_type") == "team"
                and info.get("saved")
                and not info.get("deleted_from_library")
            ):
                asset_team = str(info.get("team_id") or "").strip() or (owning_team if space == "team" else None)
                if asset_team == team_id:
                    allowed.add(key.lower())
    return allowed


async def copy_canvas_media(
    storage: StorageProvider, canvas_id: str, authorized: dict[str, CopySpec], uploaded: list[str]
) -> dict[str, CopiedMedia]:
    """At most two temporary files per event loop. No open DB transaction.

    Finish in-flight writes before the caller cleans up, including when the
    client disconnects while an SDK is uploading from a worker thread.
    """
    limit = _copy_limits.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(_COPY_WIDTH))

    async def copy_one(key: str) -> CopiedMedia:
        modality, mime_hint, title = authorized[key]
        name = Path(key).name
        mime = (
            (mime_hint or "").split(";", 1)[0].strip().lower()
            or mimetypes.guess_type(key)[0]
            or "application/octet-stream"
        )
        async with limit:
            try:
                destination = storage.build_object_key(
                    category=f"canvas/{canvas_id}/cloned", filename=name, content_type=mime
                )
                uploaded.append(destination)
                stored = await storage.copy_object(
                    key, object_key=destination, content_type=mime, max_bytes=MAX_VIDEO_BYTES
                )
                if stored is None:
                    # Some providers report a failed read and a missing object alike.
                    raise HTTPException(409, "源素材不存在或暂时不可读取，未创建副本，请检查源画布后重试")
                if stored.object_key != destination:
                    uploaded.append(stored.object_key)
            except StorageObjectTooLargeError as exc:
                raise HTTPException(413, "单个源素材超过 500 MiB，无法完整复制画布") from exc
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(502, "复制源素材失败，未创建副本，请稍后重试") from exc
        kind = modality if modality in ("image", "video", "audio", "text") else "image"
        return stored, generate_id("ast"), kind, title or name

    copied: dict[str, CopiedMedia] = {}
    keys = list(authorized)
    for start in range(0, len(keys), _COPY_WIDTH):
        batch = keys[start : start + _COPY_WIDTH]
        work = asyncio.gather(*(copy_one(key) for key in batch), return_exceptions=True)
        try:
            results = await asyncio.shield(work)
        except asyncio.CancelledError:
            await work
            raise
        for key, result in zip(batch, results, strict=True):
            if isinstance(result, BaseException):
                raise result
            copied[key] = result
    return copied


def remap_media_sources(output: dict[str, Any], nodes: dict[str, str]) -> None:
    # Clones and public reads may share nested JSON with the source ORM object.
    versions = output.get("versions")
    if isinstance(versions, list):
        output["versions"] = [dict(v) if isinstance(v, dict) else v for v in versions]
    for media in [output, *(output["versions"] if isinstance(versions, list) else [])]:
        if not isinstance(media, dict):
            continue
        for prefix in ("origin", "ancestor"):
            field = f"{prefix}_node_id"
            source = str(media.pop(field, "") or "")
            if source in nodes:
                media[field] = nodes[source]
                media.pop(f"{prefix}_unavailable", None)
            elif source:
                media.pop(f"{prefix}_version", None)
                media[f"{prefix}_unavailable"] = True


def remap_derived_links(
    output: dict[str, Any], nodes: dict[str, str], edges: dict[str, str], *, include_sources: bool = True
) -> None:
    if include_sources:
        remap_media_sources(output, nodes)
    subtitle_edge = str(output.pop("spawned_subtitle_edge_id", "") or "")
    if subtitle_edge in edges:
        output["spawned_subtitle_edge_id"] = edges[subtitle_edge]
    for name in (
        "derived_dubbed_video_node_id",
        "updated_dubbed_video_node_id",
        "derived_from_audio_node_id",
        "spawned_subtitle_node_id",
        "updated_subtitle_group_id",
        "updated_layer_group_id",
        "updated_audio_derived_group_id",
    ):
        old = str(output.pop(name, "") or "")
        if old in nodes:
            output[name] = nodes[old]
    for prefix in ("spawned_layer", "spawned_audio_derived"):
        for suffix, mapping in (("node_ids", nodes), ("edge_ids", edges)):
            field = f"{prefix}_{suffix}"
            if field in output:
                items = output.pop(field)
                if isinstance(items, list):
                    output[field] = [mapping[str(x)] for x in items if str(x) in mapping]
