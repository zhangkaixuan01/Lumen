"""Stable asset receipts and final validation for personal home imports."""

from __future__ import annotations

import hashlib
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.media_versions import effective_version
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode


def import_asset_id(user_id: str, item: str) -> str:
    # Distinct item ids preserve an intentional repeated file. A single item
    # always has one asset primary key, even across concurrent API processes.
    return "ast_" + hashlib.sha256(f"{user_id}:{item}".encode()).hexdigest()[:32]


def import_asset_available(asset: Asset, user_id: str) -> bool:
    meta = asset.meta or {}
    return meta.get("user_id") == user_id and meta.get("space_type") == "personal" and bool(meta.get("saved"))


async def verify_home_sources(
    db: AsyncSession,
    canvas: Canvas,
    user_id: str,
    selected: list[str],
    attachments: list[dict[str, Any]],
) -> None:
    """Recheck the complete ordered batch under the same transaction as the message."""
    stale = HTTPException(409, "原画布或导入素材已变化，请核对后重新开始")
    if (
        canvas.user_id != user_id
        or canvas.space_type != "personal"
        or not selected
        or selected != [item.get("node_id") for item in attachments]
    ):
        raise stale
    rows = await db.scalars(
        select(CanvasNode)
        .where(CanvasNode.canvas_id == canvas.id, CanvasNode.id.in_(selected))
        .order_by(CanvasNode.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    nodes = {n.id: n for n in rows}
    expected = {nid: import_asset_id(user_id, nid.removeprefix("nod_")) for nid in selected}
    assets = {
        a.id: a
        for a in await db.scalars(
            select(Asset)
            .where(Asset.id.in_(expected.values()))
            .order_by(Asset.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    for nid, item in zip(selected, attachments, strict=True):
        node, asset = nodes.get(nid), assets.get(expected[nid])
        if node is None or asset is None or not import_asset_available(asset, user_id):
            raise stale
        output = node.output or {}
        # Upload receipts expose the stored public URL. An authorized URL for a
        # different file must not be accepted under this receipt's asset id.
        if (
            item.get("id") != asset.id
            or item.get("media_type") != asset.media_type
            or item.get("url") != asset.public_url
            or item.get("public_url", asset.public_url) != asset.public_url
            or item.get("object_key", asset.object_key) != asset.object_key
            or item.get("thumbnail_url", asset.public_url) not in (asset.public_url, asset.thumbnail_url)
            or output.get("url") != asset.public_url
            or output.get("object_key", asset.object_key) != asset.object_key
            or output.get("asset_id") != asset.id
            or node.node_type != asset.media_type
            or effective_version(output, node.version) != 1
        ):
            raise stale
