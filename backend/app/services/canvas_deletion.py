"""Validate the editor's reviewed graph before any cancellation or destructive write."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.model_policy import clamp_video_params_for_model
from app.agents.ops.edge_rules import _is_derived_provenance_edge
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import TaskItem
from app.schemas.canvas import DeletionBaseline
from app.services.canvas_edits import assert_expected_fields

_BUSY = {"queued", "planning", "generating"}
_FRAME_SLOTS = {"first_frame", "last_frame"}


def _active_output(output: dict[str, Any]) -> dict[str, Any]:
    """Match the active result, without returning or comparing hidden version payloads."""
    result = {key: output.get(key) or "" for key in ("url", "asset_id", "text", "transcript")}
    result["thumbnail_url"] = "" if result["url"] or result["asset_id"] else output.get("thumbnail_url") or ""
    versions = output.get("versions")
    return {
        **result,
        "active_version": output.get("active_version"),
        "active_version_id": output.get("active_version_id") or None,
        "versions_count": len(versions) if isinstance(versions, list) else output.get("versions_count") or 0,
    }


def _timeline_ids(value: Any) -> set[str]:
    if not isinstance(value, dict):
        return set()
    sources = [value.get("bgm"), value.get("subtitle")]
    for key in ("video_clips", "voice_clips", "sfx_clips"):
        if isinstance(value.get(key), list):
            sources.extend(value[key])
    return {
        str(item[key]).strip()
        for item in sources
        if isinstance(item, dict)
        for key in ("node_id", "source_node_id")
        if item.get(key)
    }


async def _check_draft_references(db: AsyncSession, canvas: Canvas, ids: set[str]) -> None:
    comments = (canvas.settings or {}).get("comments") or []
    if any(isinstance(c, dict) and str(c.get("node_id")) in ids for c in comments):
        raise HTTPException(409, "草稿已有批注，请重新确认")
    # Timeline sources can have no visible edge. Read just the three possible
    # JSON paths, never the complete version history for every node in a canvas.
    rows = await db.execute(
        select(
            CanvasNode.id,
            CanvasNode.config["timeline_spec"],
            CanvasNode.config[("params", "timeline_spec")],
            CanvasNode.output["timeline_spec"],
        ).where(CanvasNode.canvas_id == canvas.id)
    )
    protected: set[str] = set()
    for nid, *specs in rows:
        for spec in specs:
            if isinstance(spec, dict):
                protected.add(nid)
                protected.update(_timeline_ids(spec))
    if not protected:
        return
    parents: dict[str, list[str]] = defaultdict(list)
    for source, target in await db.execute(
        select(CanvasEdge.source_node_id, CanvasEdge.target_node_id).where(CanvasEdge.canvas_id == canvas.id)
    ):
        parents[target].append(source)
    pending = list(protected)
    while pending:
        nid = pending.pop()
        if nid in ids:
            raise HTTPException(409, "草稿已被时间轴引用，请重新确认")
        for source in parents.get(nid, []):
            if source not in protected:
                protected.add(source)
                pending.append(source)


async def check_deletion(
    db: AsyncSession,
    canvas: Canvas,
    expected: DeletionBaseline,
    targets: list[CanvasNode],
    groups: Sequence[CanvasNode],
    edges: list[CanvasEdge],
) -> None:
    """Called under the canvas and target row locks. Any conflict rejects the whole selection."""
    ids = {n.id for n in targets}
    if ids != set(expected.nodes):
        raise HTTPException(409, "所选节点已删除，请重新确认")
    for node in targets:
        cfg = node.config or {}
        if cfg.get("locked"):
            raise HTTPException(409, "节点已锁定，请重新确认")
        snapshot = dict(expected.nodes[node.id])
        if not cfg.get("is_group"):
            output = node.output or {}
            actual = _active_output(output)
            reviewed = snapshot.pop("output", None)
            # Older copies could retain a slim bootstrap's original count
            # alongside only the active entry. Accommodate that exact receipt.
            if (
                isinstance(reviewed, dict)
                and output.get("versions_trimmed")
                and "versions_count" in output
                and reviewed.get("versions_count") == output.get("versions_count")
                and actual["versions_count"] == 1
            ):
                actual["versions_count"] = output["versions_count"]
            if reviewed != actual:
                raise HTTPException(409, "节点内容已变化，请重新确认")
            if expected.purpose != "delete" and node.status in _BUSY | {"needs_review"}:
                raise HTTPException(409, "节点正在生成或等待审批，无法安全删除")
            # A video create may have normalized the user's options (e.g. a
            # provider-specific resolution). Accept only that known transformation.
            settings = snapshot.get("config")
            if node.node_type == "video" and cfg.get("model") and isinstance(settings, dict):
                params = settings.get("params")
                if isinstance(params, dict) and params != cfg.get("params"):
                    canonical = clamp_video_params_for_model(str(cfg["model"]), dict(params))
                    snapshot["config"] = {**settings, "params": canonical}
        assert_expected_fields(node, snapshot)

    links = {e.id: (e.source_node_id, e.target_node_id, (e.edge_meta or {}).get("slot") or None) for e in edges}
    if links != expected.edges:
        raise HTTPException(409, "所选节点的连线已变化，请重新确认")
    memberships = {}
    for group in [*targets, *groups]:
        cfg = group.config or {}
        if not cfg.get("is_group"):
            continue
        # Legacy groups lack a stored member field. Only they may have been
        # inferred geometrically at load. An explicit empty list is authoritative.
        members = cfg.get("member_node_ids", expected.groups.get(group.id, []))
        if not isinstance(members, list):
            members = []
        if group.id in ids or any(str(mid) in ids for mid in members):
            memberships[group.id] = members
    if memberships != expected.groups:
        raise HTTPException(409, "所选节点的分组已变化，请重新确认")

    if expected.purpose != "delete":
        pending = await db.scalar(
            select(TaskItem.id)
            .where(TaskItem.target_node_id.in_(ids), TaskItem.status.in_(("pending", "ready", "running")))
            .limit(1)
        )
        if pending:
            raise HTTPException(409, "节点已加入生成任务，请重新确认")
    if expected.purpose == "cleanup":
        await _check_draft_references(db, canvas, ids)


async def detach_deleted_frames(
    db: AsyncSession, canvas_id: str, targets: list[CanvasNode], edges: list[CanvasEdge]
) -> tuple[list[CanvasNode], dict[str, dict[str, str]]]:
    """Detach only frame parameters that still match the deleted source."""
    sources = {node.id: node.output or {} for node in targets}
    frames = [
        edge
        for edge in edges
        if edge.source_node_id in sources
        and edge.target_node_id not in sources
        and (edge.edge_meta or {}).get("slot") in _FRAME_SLOTS
        and not _is_derived_provenance_edge(edge)
    ]
    if not frames:
        return [], {}
    videos = {
        n.id: n
        for n in await db.scalars(
            select(CanvasNode)
            .where(
                CanvasNode.canvas_id == canvas_id,
                CanvasNode.id.in_({edge.target_node_id for edge in frames}),
                CanvasNode.node_type == "video",
            )
            .order_by(CanvasNode.id)
            .with_for_update()
        )
    }
    saved: dict[str, dict[str, str]] = {}
    for edge in frames:
        node = videos.get(edge.target_node_id)
        if node is None or node.status in _BUSY or (node.config or {}).get("locked"):
            continue
        params = (node.config or {}).get("params")
        key = edge.edge_meta["slot"] + "_url"
        url = params.get(key) if isinstance(params, dict) else None
        out = sources[edge.source_node_id]
        if (
            isinstance(url, str)
            and url
            and url in (out.get("url"), out.get("last_frame_url"), out.get("thumbnail_url"))
        ):
            saved.setdefault(node.id, {})[key] = url
            node.config = {**node.config, "params": {k: v for k, v in params.items() if k != key}}
    return [videos[nid] for nid in saved], saved
