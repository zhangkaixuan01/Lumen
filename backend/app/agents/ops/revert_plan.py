"""Read conflict baselines under row locks before replaying the inverse operations."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ops.event_snapshots import _edge_snapshot
from app.agents.ops.serializers import _parse_iso_utc_ts
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.direct_job import DirectJob
from app.models.library import WorkflowTemplate
from app.models.task import AgentRun, TaskItem

logger = logging.getLogger(__name__)


def entry_key(orig_idx: int, ent: dict[str, Any]) -> str:
    eid = str(ent.get("entry_id") or "").strip()
    return eid if eid else f"__idx_{orig_idx}"


@dataclass(slots=True)
class RevertConflicts:
    nodes: set[str] = field(default_factory=set)
    timelines: dict[str, tuple[int, int | None]] = field(default_factory=dict)
    assets: set[str] = field(default_factory=set)
    templates: set[str] = field(default_factory=set)
    active_jobs: set[str] = field(default_factory=set)
    changed_edges: set[str] = field(default_factory=set)
    created_edges: set[str] = field(default_factory=set)
    skipped_creations: set[str] = field(default_factory=set)


async def _modified_since(
    db: AsyncSession, model: type[Asset] | type[WorkflowTemplate], expected: dict[str, float]
) -> set[str]:
    ids = sorted(k for k, v in expected.items() if v > 0)
    conflicts = set()
    for start in range(0, len(ids), 256):
        stmt = (
            select(model)
            .where(model.id.in_(ids[start : start + 256]))
            .order_by(model.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        for obj in await db.scalars(stmt):
            if _parse_iso_utc_ts(obj.updated_at) > expected[obj.id] + 0.5:
                conflicts.add(obj.id)
    return conflicts


async def claimed_nodes(db: AsyncSession, node_ids: list[str], run_id: str) -> set[str]:
    """Check live owners after locking the nodes, including claims without a version change."""
    if not node_ids:
        return set()
    manual = select(DirectJob.node_id).where(
        DirectJob.node_id.in_(node_ids), DirectJob.status.in_(("queued", "running"))
    )
    agent = select(TaskItem.target_node_id).where(
        TaskItem.target_node_id.in_(node_ids),
        TaskItem.run_id != run_id,
        TaskItem.status.in_(("pending", "ready", "running")),
    )
    return set(await db.scalars(manual.union_all(agent)))


async def find_conflicts(
    db: AsyncSession,
    run: AgentRun,
    changeset: list[dict[str, Any]],
    already_reverted_ids: set[str],
    lingering_node_ids: set[str],
) -> RevertConflicts:
    result = RevertConflicts()
    touched: set[str] = set()
    # Pre-compute conflicted nodes ONCE upfront BEFORE any revert mutation triggers ORM `onupdate`!
    latest_expected: dict[str, tuple[int | None, float]] = {}
    latest_expected_tl_rev: dict[str, int] = {}
    expected_edges: dict[str, dict[str, Any] | None] = {}
    for orig_idx, entry in enumerate(changeset):
        if entry_key(orig_idx, entry) in already_reverted_ids:
            continue
        eid = entry.get("edge_id")
        if eid and entry.get("kind") == "create_edge":
            result.created_edges.add(eid)
        if eid and entry.get("kind") in ("create_edge", "update_edge"):
            expected_edges[eid] = entry.get("after_edge")
        nid = str(entry.get("node_id") or "")
        if nid:
            touched.add(nid)
        if nid and (entry.get("after_updated_at") or entry.get("after_version") is not None):
            latest_expected[nid] = (
                entry.get("after_version"),
                _parse_iso_utc_ts(entry.get("after_updated_at")),
            )
        if (
            nid
            and entry.get("after_timeline_revision") is not None
            and not isinstance(entry.get("after_timeline_revision"), bool)
        ):
            try:
                latest_expected_tl_rev[nid] = int(entry["after_timeline_revision"])
            except (TypeError, ValueError):
                pass
        if entry.get("kind") == "layout":
            for pos in list(entry.get("before_positions") or []):
                lnid = str(pos.get("node_id") or "")
                if lnid:
                    touched.add(lnid)
                if lnid and (pos.get("after_updated_at") or pos.get("after_version") is not None):
                    latest_expected[lnid] = (
                        pos.get("after_version"),
                        _parse_iso_utc_ts(pos.get("after_updated_at")),
                    )

    # Compare the last committed shape once. Earlier inverse entries for the
    # same edge must not treat our own changes during replay as user edits.
    edge_ids = sorted(expected_edges)
    for start in range(0, len(edge_ids), 256):
        edges = await db.scalars(
            select(CanvasEdge)
            .where(CanvasEdge.canvas_id == run.canvas_id, CanvasEdge.id.in_(edge_ids[start : start + 256]))
            .execution_options(populate_existing=True)
        )
        for edge in edges:
            expected = expected_edges[edge.id]
            if expected is None:
                # Older journals have no shape. Protect edits demonstrably newer than the run.
                if (
                    _parse_iso_utc_ts(edge.created_at)
                    <= _parse_iso_utc_ts(run.updated_at)
                    < _parse_iso_utc_ts(edge.updated_at)
                ):
                    result.changed_edges.add(edge.id)
            elif _edge_snapshot(edge) != expected:
                result.changed_edges.add(edge.id)

    # A manual job may have claimed an unchanged version inside the timestamp
    # tolerance. Serialize with reserve() and keep its node and receipt intact.
    node_ids = sorted(touched)
    for start in range(0, len(node_ids), 256):
        stmt = (
            select(CanvasNode)
            .where(CanvasNode.canvas_id == run.canvas_id, CanvasNode.id.in_(node_ids[start : start + 256]))
            .order_by(CanvasNode.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        current = list(await db.scalars(stmt))
        result.active_jobs.update(await claimed_nodes(db, [n.id for n in current], run.id))
        for nd in current:
            nid = nd.id
            if nid in result.active_jobs:
                result.nodes.add(nid)
                continue
            if nid in lingering_node_ids:
                continue
            live_tl = (nd.config or {}).get("timeline_spec") if isinstance(nd.config, dict) else None
            live_tl_rev = (
                int(live_tl["revision"])
                if (
                    isinstance(live_tl, dict)
                    and isinstance(live_tl.get("revision"), (int, float))
                    and not isinstance(live_tl.get("revision"), bool)
                )
                else None
            )
            exp_tl_rev = latest_expected_tl_rev.get(nid)
            has_tl_rev_mismatch = exp_tl_rev is not None and live_tl_rev != exp_tl_rev
            if has_tl_rev_mismatch and exp_tl_rev is not None:
                result.timelines[nid] = (exp_tl_rev, live_tl_rev)

            expected_ver, expected_ts = latest_expected.get(nid, (None, 0.0))
            is_conflict = False
            if expected_ver is not None and int(nd.version or 1) != int(expected_ver):
                is_conflict = True
            elif expected_ts > 0.0 and not has_tl_rev_mismatch:
                cur_ts = _parse_iso_utc_ts(nd.updated_at)
                # 0.5s tolerance handles sub-second commit clock rounding while catching manual edits
                if cur_ts > (expected_ts + 0.5):
                    is_conflict = True
            if is_conflict:
                result.nodes.add(nid)
    latest_asset_expected: dict[str, float] = {}
    latest_tpl_expected: dict[str, float] = {}
    for orig_idx, entry in enumerate(changeset):
        if entry_key(orig_idx, entry) in already_reverted_ids:
            continue
        ekind = str(entry.get("kind") or "")
        if ekind in ("update_asset", "delete_asset"):
            aid = str(entry.get("asset_id") or "").strip()
            if aid and entry.get("after_updated_at"):
                latest_asset_expected[aid] = max(
                    latest_asset_expected.get(aid, 0.0),
                    _parse_iso_utc_ts(entry.get("after_updated_at")),
                )
        elif ekind == "manage_asset_folder" and str(entry.get("action") or "").strip().lower() == "delete":
            aff_ts_map = entry.get("affected_after_updated_at")
            if isinstance(aff_ts_map, dict):
                for raw_aid, raw_ts in aff_ts_map.items():
                    aid = str(raw_aid or "").strip()
                    if aid and raw_ts:
                        latest_asset_expected[aid] = max(
                            latest_asset_expected.get(aid, 0.0),
                            _parse_iso_utc_ts(raw_ts),
                        )
        elif ekind == "update_template":
            tid = str(entry.get("template_id") or "").strip()
            if tid and entry.get("after_updated_at"):
                latest_tpl_expected[tid] = max(
                    latest_tpl_expected.get(tid, 0.0),
                    _parse_iso_utc_ts(entry.get("after_updated_at")),
                )

    result.assets = await _modified_since(db, Asset, latest_asset_expected)
    result.templates = await _modified_since(db, WorkflowTemplate, latest_tpl_expected)
    for orig_idx, entry in enumerate(changeset):
        if entry_key(orig_idx, entry) in already_reverted_ids:
            continue
        if str(entry.get("kind") or "") in ("create_node", "create_group"):
            cnid = str(entry.get("node_id") or "").strip()
            if cnid and (cnid in result.nodes or cnid in result.timelines):
                result.skipped_creations.add(cnid)

    return result


@dataclass(kw_only=True, slots=True)
class RevertBatch:
    """Per-request effects, including conflicts and the event payloads to publish after commit."""

    db: AsyncSession
    run: AgentRun
    canvas: Canvas | None
    actor: str | None
    owner: str
    foreign_actor: bool
    is_pg: bool
    conflicts: RevertConflicts
    entry_ids: list[str]
    done: set[str]
    reverted_count: int = 0
    skipped: list[dict[str, str]] = field(default_factory=list)
    upserted_nodes: dict[str, CanvasNode] = field(default_factory=dict)
    upserted_edges: dict[str, CanvasEdge] = field(default_factory=dict)
    removed_node_ids: list[str] = field(default_factory=list)
    removed_edge_ids: list[str] = field(default_factory=list)

    reverted_ids_changed: bool = False
    skipped_recorded: set[str] = field(default_factory=set)
    reverted_canvas_title: str | None = None
    reverted_comments: list[dict[str, Any]] | None = None
    has_reverted_bible: bool = False
    reverted_bible_val: dict[str, Any] | None = None
    reverted_folder_bibles: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    reverted_canvas_cards: list[dict[str, Any]] | None = None
    reverted_folder_cards: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    reverted_library_assets: bool = False
    reverted_library_templates: bool = False
    reverted_asset_spaces: set[str] = field(default_factory=set)
    reverted_template_spaces: set[str] = field(default_factory=set)
    pending_storage_deletes: list[str] = field(default_factory=list)
    has_actor_skipped: bool = False
    preserved_media_version_nids: set[str] = field(default_factory=set)

    def mark(self, key: str) -> None:
        if key not in self.done:
            self.done.add(key)
            self.entry_ids.append(key)
            self.reverted_ids_changed = True

    def skip_edge(self, edge: CanvasEdge) -> None:
        key = f"edge:{edge.id}"
        if key not in self.skipped_recorded:
            self.skipped_recorded.add(key)
            self.skipped.append(
                {
                    "node_id": edge.target_node_id,
                    "title": "连线",
                    "reason": "连线或首尾帧槽位已被后续修改，已跳过",
                }
            )

    def record_skip(self, nd: CanvasNode) -> None:
        if nd.id not in self.skipped_recorded:
            self.skipped_recorded.add(nd.id)
            if nd.id in self.conflicts.timelines:
                exp_r, live_r = self.conflicts.timelines[nd.id]
                live_lbl = f"r{live_r}" if live_r is not None else "无"
                reason = f"时间轴与版本已被后续修改（当前 {live_lbl} ≠ 记录 r{exp_r}），已跳过"
            elif nd.id in self.conflicts.active_jobs:
                reason = "节点已有其他生成任务，已跳过"
            else:
                reason = "之后被手动修改过，已跳过"
            self.skipped.append({"node_id": nd.id, "title": nd.title or nd.id, "reason": reason})

    def record_timeline_skip(self, nd: CanvasNode) -> None:
        tl_key = f"timeline:{nd.id}"
        if tl_key not in self.skipped_recorded and nd.id not in self.skipped_recorded:
            self.skipped_recorded.add(tl_key)
            exp_r, live_r = self.conflicts.timelines.get(nd.id, (0, None))
            live_lbl = f"r{live_r}" if live_r is not None else "无"
            msg = f"时间轴已被后续修改（当前 {live_lbl} ≠ 记录 r{exp_r}），已跳过 timeline_spec 恢复"
            logger.warning("revert_run_changeset: node %s (%s) %s", nd.id, nd.title, msg)
            self.skipped.append({"node_id": nd.id, "title": nd.title or nd.id, "reason": msg})
