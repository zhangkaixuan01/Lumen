"""Keep slow media analysis off the live ORM objects until the input is revalidated."""

from __future__ import annotations

from sqlalchemy import inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core.canvas_values import utc_timestamp
from app.core.database import release_readonly_tx
from app.models.canvas import CanvasNode


def _same_media(before: CanvasNode, current: CanvasNode) -> bool:
    def media(node: CanvasNode) -> dict:
        return {k: v for k, v in (node.output or {}).items() if not k.startswith("media_caption")}

    return (
        before.canvas_id == current.canvas_id
        and before.node_type == current.node_type
        and before.version == current.version
        and before.status == current.status
        and before.config == current.config
        and media(before) == media(current)
    )


class PerceptionCache:
    def __init__(self, db: AsyncSession | None):
        self.db = db
        self.saved: set[str] = set()
        self.pending: dict[str, tuple[CanvasNode, CanvasNode]] = {}

    def snapshot(self, node: CanvasNode) -> CanvasNode:
        if not isinstance(self.db, AsyncSession) or not isinstance(node, CanvasNode):
            return node
        state = inspect(node)
        if not state.persistent or state.session is not self.db.sync_session:
            return node  # ephemeral chat attachment
        values = {a.key: state.dict[a.key] for a in state.mapper.column_attrs if a.key in state.dict}
        copy = CanvasNode(**values)
        copy.output = dict(node.output or {})
        self.pending[node.id] = node, copy
        return copy

    async def finish(self) -> set[str]:
        db = self.db
        if db is None or not self.pending:
            return set()
        # A question or direct visual attachment may yield evidence without writing a caption.
        rows = await db.execute(
            select(CanvasNode.id, CanvasNode.version, CanvasNode.updated_at).where(CanvasNode.id.in_(self.pending))
        )
        current = {nid: (v, utc_timestamp(stamp)) for nid, v, stamp in rows}
        stale = set()
        wrote = False
        for nid, (node, copy) in sorted(self.pending.items()):
            if current.get(nid) != (copy.version, utc_timestamp(copy.updated_at)):
                stale.add(nid)
                continue
            if copy.output == node.output and copy.summary == node.summary:
                continue
            # Protect the read/write gap too. Cache fills must not advance the user's undo timestamp.
            result = await db.execute(
                update(CanvasNode)
                .where(
                    CanvasNode.id == nid,
                    CanvasNode.canvas_id == copy.canvas_id,
                    CanvasNode.version == copy.version,
                    CanvasNode.updated_at == copy.updated_at,
                    CanvasNode.output == node.output,
                )
                .values(output=copy.output, summary=copy.summary, updated_at=CanvasNode.updated_at)
                .execution_options(synchronize_session=False)
            )
            wrote = True
            if result.rowcount != 1:
                stale.add(nid)
                continue
            self.saved.add(nid)
            set_committed_value(node, "output", copy.output)
            set_committed_value(node, "summary", copy.summary)
        # Losing a cache race or moving a card does not invalidate the underlying
        # media. Keep the evidence, but never overwrite the competing edit.
        if stale:
            conflicts = await db.scalars(
                select(CanvasNode).where(CanvasNode.id.in_(stale)).execution_options(populate_existing=True)
            )
            for current_node in conflicts:
                if _same_media(self.pending[current_node.id][1], current_node):
                    stale.discard(current_node.id)
        if wrote:
            await db.commit()
        else:
            await release_readonly_tx(db)
        return stale
