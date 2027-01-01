"""Optimistic source checks across a studio's read, media processing and final write."""

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canvas import CanvasNode
from app.services.canvas_access import READONLY_CANVAS_DETAIL, find_accessible_canvas, resolve_canvas_access


class ExpectedSource(BaseModel):
    active_version: int | None = None
    active_version_id: str | None = None
    asset_id: str | None = None
    object_key: str | None = None

    def check(self, output: dict[str, Any]) -> None:
        if any(output.get(k) != v for k, v in self.model_dump(exclude_unset=True).items()):
            raise HTTPException(409, "来源素材已更新，请核对新版本后重试")


def subtitle_text(node: CanvasNode) -> str:
    return str((node.output or {}).get("text") or (node.config or {}).get("prompt") or "").strip()


def _identity(node: CanvasNode) -> tuple:
    out = node.output or {}
    # Signed URLs can rotate during processing. The stored object key is authoritative.
    return (node.node_type, *(out.get(k) for k in ExpectedSource.model_fields), out.get("object_key") or out.get("url"))


@dataclass(frozen=True)
class StudioSource:
    canvas_id: str
    node_id: str
    identity: tuple
    subtitle: tuple[str, str, tuple] | None

    @classmethod
    def capture(cls, node: CanvasNode, expected: ExpectedSource | None, subtitle: CanvasNode | None = None):
        if expected is not None:
            expected.check(node.output or {})
        track = (subtitle.id, subtitle_text(subtitle), _identity(subtitle)) if subtitle else None
        return cls(node.canvas_id, node.id, _identity(node), track)

    async def refresh(self, db: AsyncSession, user_id: str, *, write: bool, allow_locked: bool = False) -> CanvasNode:
        # Follow the canvas → node lock order. Do not keep locks over storage or FFmpeg.
        canvas = await find_accessible_canvas(db, self.canvas_id, user_id, for_update=write, fresh=True)
        if canvas is None:
            raise HTTPException(404, "画布不存在")
        if write and not (await resolve_canvas_access(db, canvas, user_id))[0]:
            raise HTTPException(403, READONLY_CANVAS_DETAIL)
        ids = [self.node_id]
        if self.subtitle:
            ids.append(self.subtitle[0])
        query = (
            select(CanvasNode)
            .where(CanvasNode.canvas_id == self.canvas_id, CanvasNode.id.in_(ids))
            .order_by(CanvasNode.id)
            .execution_options(populate_existing=True)
        )
        rows = {n.id: n for n in await db.scalars(query.with_for_update() if write else query)}
        source = rows.get(self.node_id)
        if source is None:
            raise HTTPException(404, "来源素材已删除")
        if write and not allow_locked and (source.config or {}).get("locked"):
            raise HTTPException(409, "来源已锁定，请先解锁")
        if _identity(source) != self.identity:
            raise HTTPException(409, "来源素材已更新，请核对新版本后重试")
        if self.subtitle:
            sid, text, identity = self.subtitle
            track = rows.get(sid)
            if track is None or subtitle_text(track) != text or _identity(track) != identity:
                raise HTTPException(409, "字幕已更新，请重新选择")
        return source
