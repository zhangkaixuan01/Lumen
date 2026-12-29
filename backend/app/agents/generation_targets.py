"""Recheck Agent targets in a short transaction after media preflight."""

import copy
import re
from collections import Counter
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deps import AgentDeps
from app.agents.execution_scope import ExecutionScope
from app.core.canvas_values import _as_str_list, _safe_int
from app.models.canvas import CanvasEdge, CanvasNode
from app.models.direct_job import DirectJob
from app.models.task import TaskItem
from app.orchestration.generation_contract import bind_generation_inputs, content_key, dispatch_key, media_parameters
from app.orchestration.input_references import _is_derived_provenance_edge
from app.services.canvas_lock import begin_sqlite_canvas_write

BUSY_TARGET_STATUSES = ("generating", "queued", "planning", "needs_review")
TargetSnapshot = tuple[str, str, int, dict[str, Any], str]


def generation_snapshot(node: CanvasNode) -> TargetSnapshot:
    return node.node_type, node.status, node.version, copy.deepcopy(node.config or {}), content_key(node)


async def lock_generation_targets(db: AsyncSession, canvas_id: str, expected: dict[str, TargetSnapshot]) -> None:
    """Match direct-job locking. A busy or changed target invalidates the entire prepared batch."""
    ids = list(expected)
    await begin_sqlite_canvas_write(db, canvas_id)
    rows = await db.scalars(
        select(CanvasNode)
        .where(CanvasNode.canvas_id == canvas_id, CanvasNode.id.in_(ids))
        .order_by(CanvasNode.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    nodes = {node.id: node for node in rows}
    if nodes.keys() != expected.keys() or any(
        node.status in BUSY_TARGET_STATUSES or generation_snapshot(node) != expected[node.id] for node in nodes.values()
    ):
        raise ValueError("目标节点已变更或正在排队、等待确认，请刷新画布后重新核对")
    occupied = await db.scalar(
        select(TaskItem.id)
        .where(TaskItem.target_node_id.in_(ids), TaskItem.status.in_(("pending", "ready", "running")))
        .limit(1)
    )
    if occupied or await db.scalar(
        select(DirectJob.id).where(DirectJob.node_id.in_(ids), DirectJob.status.in_(("queued", "running"))).limit(1)
    ):
        raise ValueError("目标节点已有待确认或正在执行的任务，请等待完成或先取消原任务")


def requested_units(kind: str, params: dict[str, Any]) -> int:
    """Count output slots, including a multi-image task represented by one card."""
    if kind != "image":
        return 1
    options = params.get("sequential_image_generation_options")
    limits = [params.get(k) for k in ("n", "image_count", "sequential_count")]
    if isinstance(options, dict):
        limits.append(options.get("max_images"))
    return max([1, *(_safe_int(v, 1) for v in limits if not isinstance(v, bool))])


async def check_requested_outputs(
    deps: AgentDeps,
    scope: ExecutionScope,
    items: list[tuple[dict[str, Any], CanvasNode]],
    incoming: dict[str, set[str]],
    nodes: dict[str, CanvasNode],
) -> str | None:
    try:
        TopologicalSorter(incoming).prepare()
    except CycleError:
        return "检测到 depends_on 循环依赖，请调整节点间的先后依赖关系。"
    counts: Counter[str] = Counter()
    for raw, node in items:
        kind = node.node_type
        if kind in scope.forbidden:
            return "用户明确排除了这类生成，请仅处理仍获允许的部分。"
        params = dict((node.config or {}).get("params") or {})
        if isinstance(raw.get("params"), dict):
            params.update(raw["params"])
        counts[kind] += requested_units(kind, params)
        if scope.local_edit and kind == "image" and not re.search("重画整|整[张幅图]重|重新构图", scope.text):
            sources = incoming.get(node.id, set())
            base = {
                sid
                for sid in sources
                if sid in nodes
                and nodes[sid].node_type == "image"
                and ((nodes[sid].output or {}).get("url") or (nodes[sid].output or {}).get("object_key"))
            }
            if not base:
                return "局部修改必须引用用户要改的那一版图片作为底图。请连接该图后编辑，不能直接文生图重画。"
            target_id = scope.edit_base or (next(iter(scope.focused)) if len(scope.focused) == 1 else None)
            if target_id and target_id not in base:
                target = await deps.db.get(CanvasNode, target_id)
                if (
                    target
                    and target.canvas_id == deps.canvas_id
                    and target.node_type == "image"
                    and (target.output or {}).get("url")
                ):
                    return "局部修改没有引用当前选中的底图，请先核对版本。需要从原始参考重做时请用户确认。"

    if not scope.limits:
        return None
    # A second tool call must not turn a single-image request into a batch.
    if deps.run_id:
        prior = await deps.db.scalars(
            select(TaskItem).where(
                TaskItem.canvas_id == deps.canvas_id,
                TaskItem.run_id == deps.run_id,
                TaskItem.status.in_(("pending", "ready", "running", "completed")),
            )
        )
        for task in prior:
            pl = task.result_payload or {}
            kind = pl.get("modality") or (task.assigned_agent or "").removesuffix("_agent")
            counts[kind] += requested_units(kind, pl.get("params") or {})
    for kind, limit in scope.limits.items():
        if (sum(counts.values()) if kind == "total" else counts[kind]) > limit:
            return f"本轮只允许 {limit} 项 {kind} 输出，已含在途与完成项。请缩减到指定数量，不要代选或分批追加。"
    return None


@dataclass(slots=True)
class GenerationGraph:
    edges: list[CanvasEdge]
    upstream: dict[str, set[str]]
    slots: dict[str, list[tuple[str, str]]]
    planned: dict[str, set[str]]
    node_types: dict[str, str]
    nodes: dict[str, CanvasNode]
    keys: dict[str, str]


async def _validate_reference_params(
    deps: AgentDeps, scope: ExecutionScope, items: list[tuple[dict[str, Any], CanvasNode]]
) -> None:
    if not (scope.text_references_only or scope.excluded):
        return
    refs = []
    for raw, node in items:
        params = dict((node.config or {}).get("params") or {})
        if isinstance(raw.get("params"), dict):
            params.update(raw["params"])
        refs.extend(media_parameters(params).values())
    if not refs:
        return
    if scope.text_references_only:
        raise ValueError("本轮仅参考文字，生成参数仍含媒体输入，请清除后再试。")

    def strings(value: Any):
        if isinstance(value, str):
            yield value.strip()
        elif isinstance(value, (list, dict)):
            for element in value if isinstance(value, list) else value.values():
                yield from strings(element)

    tokens = set(strings(refs))
    if tokens.intersection(scope.excluded):
        raise ValueError("生成参数仍引用已排除的对象，请先清除对应输入。")
    blocked = await deps.db.scalars(
        select(CanvasNode).where(CanvasNode.canvas_id == deps.canvas_id, CanvasNode.id.in_(scope.excluded))
    )
    for node in blocked:
        out = node.output or {}
        if tokens.intersection(
            {out.get("url"), out.get("object_key"), out.get("first_frame_url"), out.get("last_frame_url")}
        ):
            raise ValueError("生成参数含已排除的媒体地址，请先清除输入或使用明确允许的节点连线。")


async def generation_graph(
    deps: AgentDeps,
    scope: ExecutionScope,
    items: list[tuple[dict[str, Any], CanvasNode]],
    nodes_by_id: dict[str, CanvasNode],
) -> GenerationGraph:
    """One snapshot for counting inputs, model selection, pricing and the final write fence."""
    await _validate_reference_params(deps, scope, items)
    edges = list(await deps.db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == deps.canvas_id)))
    upstream: dict[str, set[str]] = {}
    slots: dict[str, list[tuple[str, str]]] = {}
    for edge in edges:
        if _is_derived_provenance_edge(edge):
            continue
        upstream.setdefault(edge.target_node_id, set()).add(edge.source_node_id)
        meta = edge.edge_meta if isinstance(edge.edge_meta, dict) else {}
        slots.setdefault(edge.target_node_id, []).append(
            (edge.source_node_id, str(meta.get("slot") or "").strip().lower())
        )

    planned = {nd.id: set(upstream.get(nd.id, ())) for _, nd in items}
    for item, node in items:
        for token in _as_str_list(item.get("depends_on")):
            nid = deps.aliases.resolve(token, preferred_ids=deps.selected_node_ids or None)
            if nid:
                planned[node.id].add(nid)
    sources = set().union(*planned.values())
    if sources.intersection(scope.excluded):
        raise ValueError("实际引用包含用户已排除的对象，请先清除对应输入或改用新草稿。")
    nodes = dict(nodes_by_id)
    kinds = {}
    if sources:
        rows = await deps.db.scalars(
            select(CanvasNode).where(CanvasNode.canvas_id == deps.canvas_id, CanvasNode.id.in_(sources))
        )
        for node in rows:
            if scope.text_references_only and node.node_type != "text":
                raise ValueError("本轮仅参考文字，请先移除媒体输入。")
            kinds[node.id] = node.node_type
            nodes[node.id] = node

    keys = {}
    for nid in sources | planned.keys():
        if nid in nodes:
            scope.verify_current(nodes[nid])
            keys[nid] = content_key(nodes[nid])
    return GenerationGraph(edges, upstream, slots, planned, kinds, nodes, keys)


async def prepare_generation_receipts(
    deps: AgentDeps,
    scope: ExecutionScope,
    graph: GenerationGraph,
    tasks: list[TaskItem],
    created_edges: list[CanvasEdge],
    *,
    needs_approval: bool,
) -> None:
    await bind_generation_inputs(
        deps.db,
        deps.canvas_id,
        tasks,
        scope.excluded,
        expected_keys=graph.keys,
        expected_edges=[*graph.edges, *created_edges],
        text_only=scope.text_references_only,
    )
    for task in tasks:
        target = graph.nodes[task.target_node_id]
        payload = dict(task.result_payload or {})
        if not needs_approval:
            payload["dispatch_key"] = dispatch_key(task, target)
        if scope.limits.get(target.node_type) or scope.limits.get("total"):
            payload["max_approved_units"] = requested_units(target.node_type, payload.get("params") or {})
        task.result_payload = payload
