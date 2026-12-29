"""Bind a generation to the reviewed inputs, without storing media links or extra copies of prompts."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.models.task import AgentRun, TaskItem
from app.orchestration.input_references import _is_derived_provenance_edge
from app.orchestration.upstream_text import context_line


def _digest(data: Any) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


_MEDIA_PARAMS = (
    "first_frame_url",
    "first_frame",
    "last_frame_url",
    "last_frame",
    "reference_image_url",
    "reference_images",
    "reference_video_url",
    "reference_videos",
    "reference_audios",
    "reference_audio_url",
    "voice_reference_audio_url",
    "mask_url",
    "_ephemeral_inpaint",
    "draft_task_id",
)


def media_parameters(params: dict[str, Any]) -> dict[str, Any]:
    return {key: params[key] for key in _MEDIA_PARAMS if params.get(key)}


def content_key(n: CanvasNode) -> str:
    out = n.output or {}
    return _digest(
        [
            n.id,
            n.node_type,
            out.get("active_version") or n.version,
            out.get("active_version_id"),
            out.get("object_key"),
            out.get("url"),
            out.get("asset_id"),
            out.get("first_frame_url"),
            out.get("text"),
            out.get("transcript"),
            out.get("duration"),
            out.get("last_frame_url"),
            (n.config or {}).get("timeline_spec"),
        ]
    )


def dispatch_key(task: TaskItem, node: CanvasNode) -> str:
    cfg = node.config or {}
    pl = task.result_payload or {}
    return _digest(
        [
            node.id,
            node.node_type,
            content_key(node),
            cfg.get("prompt"),
            cfg.get("model"),
            cfg.get("params"),
            task.instruction,
            pl.get("model_spec"),
            pl.get("params"),
            pl.get("character_ids"),
            pl.get("ephemeral_inpaint"),
        ]
    )


async def _visual_context(
    db: AsyncSession,
    canvas_id: str,
    tasks: Sequence[TaskItem],
    nodes: dict[str, CanvasNode],
    excluded: set[str] | None,
    text_only: bool,
) -> dict[str, str]:
    """Include implicit character references and effective project style, not unrelated canvas state."""
    from app.agents.character_cards import (
        classify_image_studio_char_card_policy,
        match_character_cards_in_prompt,
        merge_character_cards,
        merge_production_bible,
    )

    visual = [t for t in tasks if t.target_node_id in nodes and nodes[t.target_node_id].node_type in ("image", "video")]
    if not visual:
        return {}
    row = (
        await db.execute(
            select(Canvas.settings, CanvasFolder.settings)
            .outerjoin(CanvasFolder, CanvasFolder.id == Canvas.folder_id)
            .where(Canvas.id == canvas_id)
        )
    ).first()
    if not row:
        raise ValueError("画布已移除。")
    canvas, folder = row[0] or {}, row[1] or {}
    cards = merge_character_cards(folder.get("character_cards") or [], canvas.get("character_cards") or [])
    bible = merge_production_bible(folder.get("production_bible"), canvas.get("production_bible")) or {}
    style = [bible.get("visual_style"), bible.get("negative_constraints")]
    resolved = {}
    all_ids: set[str] = set()
    for task in visual:
        target = nodes[task.target_node_id]
        cfg, pl = target.config or {}, task.result_payload or {}
        prompt = str(cfg.get("prompt") or task.instruction or "")
        params = {**(pl.get("params") or {}), **(cfg.get("params") or {})}
        skip, require_at = (
            classify_image_studio_char_card_policy(prompt, params, pl.get("ephemeral_inpaint"))
            if target.node_type == "image"
            else (False, False)
        )
        matched = (
            []
            if skip
            else match_character_cards_in_prompt(
                prompt, cards, None if require_at else pl.get("character_ids"), require_at_prefix=require_at
            )
        )
        ids = {str(s) for c in matched for s in c.get("source_node_ids") or []}
        if excluded and ids & excluded:
            raise ValueError("匹配的角色卡含已排除的来源，请核对角色参考。")
        if text_only and (
            ids
            or media_parameters(params)
            or any(c.get("ark_asset_id") or c.get("reference_image_urls") for c in matched)
        ):
            raise ValueError("只参考文字时不能自动附加角色图或媒体输入。")
        all_ids.update(ids)
        fields = (
            "id",
            "name",
            "aliases",
            "description",
            "appearance",
            "reference_image_urls",
            "source_node_ids",
            "ark_asset_id",
        )
        resolved[task.id] = ([[c.get(k) for k in fields] for c in matched], ids)
    if missing := all_ids - nodes.keys():
        for n in await db.scalars(
            select(CanvasNode)
            .where(CanvasNode.canvas_id == canvas_id, CanvasNode.id.in_(missing))
            .execution_options(populate_existing=True)
        ):
            nodes[n.id] = n
    return {
        task_id: _digest(
            [style, matched, [(nid, content_key(nodes[nid]) if nid in nodes else None) for nid in sorted(ids)]]
        )
        for task_id, (matched, ids) in resolved.items()
    }


async def _inputs(
    db: AsyncSession,
    canvas_id: str,
    tasks: Sequence[TaskItem],
    *,
    expected_keys: dict[str, str] | None = None,
    expected_edges: set[str] | None = None,
    excluded: set[str] | None = None,
    text_only: bool = False,
) -> dict[str, dict[str, Any]]:
    """Batch query actual incoming edges. A pending prerequisite binds by task, not by old bytes."""
    target_ids = [t.target_node_id for t in tasks if t.target_node_id]
    edges = [
        e
        for e in await db.scalars(
            select(CanvasEdge)
            .where(CanvasEdge.canvas_id == canvas_id, CanvasEdge.target_node_id.in_(target_ids))
            .order_by(CanvasEdge.created_at, CanvasEdge.id)
            .execution_options(populate_existing=True)
        )
        if not _is_derived_provenance_edge(e)
    ]
    if excluded and any(e.source_node_id in excluded for e in edges):
        raise ValueError("生成来源含本轮排除项，请重新确认。")
    if expected_edges is not None and expected_edges != {
        _digest([e.source_node_id, e.target_node_id, e.edge_meta]) for e in edges
    }:
        raise ValueError("生成预检期间输入连线发生变化，请重新检查。")
    incoming = defaultdict(list)
    for e in edges:
        incoming[e.target_node_id].append(e)
    ids = set(target_ids) | {e.source_node_id for e in edges} | set(expected_keys or {})
    nodes = {
        n.id: n
        for n in await db.scalars(
            select(CanvasNode)
            .where(CanvasNode.canvas_id == canvas_id, CanvasNode.id.in_(ids))
            .execution_options(populate_existing=True)
        )
    }
    if expected_keys and any(nid not in nodes or content_key(nodes[nid]) != key for nid, key in expected_keys.items()):
        raise ValueError("生成预检期间目标或来源已换版，请重新检查。")
    contexts = await _visual_context(db, canvas_id, tasks, nodes, excluded, text_only)
    dependencies = {dep for t in tasks for dep in (t.depends_on or [])}
    upstream = (
        {
            t.id: t
            for t in await db.scalars(
                select(TaskItem).where(TaskItem.canvas_id == canvas_id, TaskItem.id.in_(dependencies))
            )
        }
        if dependencies
        else {}
    )
    result = {}
    for task in tasks:
        bindings = {upstream[d].target_node_id: upstream[d] for d in task.depends_on or () if d in upstream}
        target = nodes.get(task.target_node_id)
        sources = []
        for edge in incoming[task.target_node_id]:
            source = nodes.get(edge.source_node_id)
            if not source:
                raise ValueError("生成引用已移除，请重新选择。")
            if text_only and source.node_type != "text":
                raise ValueError("只参考文字时不能附加媒体连线。")
            dependency = bindings.get(source.id)
            if dependency:
                # This is an explicitly planned upstream result. It must still
                # be the version delivered by that task when a child is claimed.
                output_key = (dependency.result_payload or {}).get("completed_content_key")
                if dependency.status == "completed" and output_key and content_key(source) != output_key:
                    raise ValueError("前置任务的结果已被换版，请重新核对生成来源。")
                token = "task:" + dependency.id
            else:
                include_line = target is not None and (
                    target.node_type == "text" or (source.node_type == "text" and target.node_type != "audio")
                )
                token = _digest(
                    [content_key(source), (source.title or "").strip(), context_line(source) if include_line else ""]
                )
            sources.append(_digest([edge.source_node_id, edge.edge_meta, token]))
        if target is None:
            raise ValueError("生成目标已移除，请重新选择。")
        params = {**((task.result_payload or {}).get("params") or {}), **((target.config or {}).get("params") or {})}
        edit = (task.result_payload or {}).get("ephemeral_inpaint") or {}
        result[task.id] = {
            **({"edit": _digest(edit)} if edit.get("edit_source") else {}),
            "target": content_key(target),
            "inputs": sources,
            "references": _digest(media_parameters(params)),
            "context": contexts.get(task.id),
        }
    return result


async def bind_generation_inputs(
    db: AsyncSession,
    canvas_id: str,
    tasks: Sequence[TaskItem],
    excluded: set[str],
    *,
    expected_keys: dict[str, str] | None = None,
    expected_edges: Sequence[CanvasEdge] | None = None,
    text_only: bool = False,
) -> None:
    if not tasks:
        return
    # Include edges created by generate(depends_on=...) in the same transaction.
    await db.flush()
    targets = {t.target_node_id for t in tasks}
    expected = (
        {
            _digest([e.source_node_id, e.target_node_id, e.edge_meta])
            for e in expected_edges
            if e.target_node_id in targets and not _is_derived_provenance_edge(e)
        }
        if expected_edges is not None
        else None
    )
    values = await _inputs(
        db,
        canvas_id,
        tasks,
        expected_keys=expected_keys,
        expected_edges=expected,
        excluded=excluded,
        text_only=text_only,
    )
    for task in tasks:
        task.result_payload = {**(task.result_payload or {}), "generation_inputs": values[task.id]}


async def verify_generation_inputs(db: AsyncSession, canvas_id: str, tasks: Sequence[TaskItem]) -> None:
    # Existing databases may contain jobs created before these bindings were recorded.
    bound = [t for t in tasks if (t.result_payload or {}).get("generation_inputs") is not None]
    if not bound:
        return
    now = await _inputs(db, canvas_id, bound)
    if any(t.result_payload["generation_inputs"] != now[t.id] for t in bound):
        raise ValueError("目标、连线或引用版本已变化。请跳过受影响的项并按当前来源重新申请生成。")


def pending_generation_hold(run: AgentRun, kind: str) -> bool:
    """Check both queued and drained-but-not-yet-checkpointed instructions."""
    from app.agents.execution_scope import instruction_scope
    from app.agents.model_hints import append_user_turn_text

    state = run.state or {}
    messages = [
        str(item.get("content") or "")
        for key in ("in_flight_steers", "queued_steers")
        for item in state.get(key) or ()
        if isinstance(item, dict)
    ]
    if not messages:
        return False
    scope = instruction_scope(append_user_turn_text("", *messages))
    return scope.read_only or scope.no_generation or scope.frame_only or kind in scope.forbidden


async def verify_agent_submission(
    db: AsyncSession, task_id: str, node_id: str, canvas_id: str, expected_config: str
) -> None:
    """Recheck after asynchronous media preparation, just before a new vendor request."""
    from app.agents.tool_lease import can_edit_canvas_now
    from app.orchestration.direct_dispatch import ExecutionCancelledError
    from app.services.direct_jobs import config_key

    task = await db.get(TaskItem, task_id, populate_existing=True)
    if task is None or task.canvas_id != canvas_id or task.target_node_id != node_id or task.status != "running":
        raise ExecutionCancelledError("任务已不再持有目标节点。")
    payload = task.result_payload or {}
    if not payload.get("generation_inputs"):
        return  # Legacy requests have no reviewed snapshot.
    run = await db.get(AgentRun, task.run_id, populate_existing=True)
    node = await db.get(CanvasNode, node_id, populate_existing=True)
    if not run or run.canvas_id != canvas_id or not node or node.canvas_id != canvas_id:
        raise ExecutionCancelledError("生成目标已移除或所属画布已变化。")
    if run.status == "cancelled" or payload.get("stop_after_land") or pending_generation_hold(run, node.node_type):
        raise ExecutionCancelledError("已按用户最新要求停止生成。")
    if uid := payload.get("requester_user_id"):
        if not await can_edit_canvas_now(db, canvas_id, uid):
            raise ExecutionCancelledError("生成发起人已失去画布编辑权限。")
    await verify_generation_inputs(db, canvas_id, [task])
    cfg = node.config or {}
    if cfg.get("locked") or cfg.get("is_group") or config_key(cfg) != expected_config:
        raise ValueError("节点已锁定或生成内容已变更，本项未派发，请重新确认。")
