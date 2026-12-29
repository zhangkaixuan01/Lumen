"""Result facts shared by immediate waits, resumed runs, comments and delivery."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select

from app.agents.deps import AgentDeps
from app.agents.execution_scope import current_scope
from app.core.media_receipt import content_key, derived_ids, output_problem, snapshot_key
from app.models.canvas import CanvasNode
from app.models.task import TaskItem

# These are inputs for a decision, never the decision itself. A reference
# description, script, original prompt or an error message is insufficient.
DIRECT_EVIDENCE = frozenset(
    {
        "已附上画面",
        "已取得音画解析",
        "已取得画面解析",
        "已取得听写文本",
        "已取得音频解析",
        "已取得音频解析与听写文本",
        "已验证数字静音",
    }
)


def review_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "failed_edit_instruction": str(state.get("failed_edit_instruction") or ""),
        "result_evidence": dict(state.get("result_evidence") or {}),
        "comment_baselines": dict(state.get("comment_baselines") or {}),
    }


def matches_receipt(node: CanvasNode, task: TaskItem) -> bool:
    if task.status != "completed" or task.target_node_id != node.id or task.canvas_id != node.canvas_id:
        return False
    payload = task.result_payload or {}
    if key := payload.get("completed_content_key"):
        return content_key(node) == key
    # Older tasks only have the landed output. An empty receipt proves nothing.
    result = payload.get("output")
    if not isinstance(result, dict):
        return False
    out = node.output or {}
    field = "text" if node.node_type == "text" else "object_key" if result.get("object_key") else "url"
    return (
        bool(result.get(field))
        and result[field] == out.get(field)
        and all(
            not result.get(key) or result.get(key) == out.get(key) for key in ("active_version", "active_version_id")
        )
    )


def record_output_edit(entry: dict[str, Any], node: CanvasNode) -> None:
    if entry.get("kind") == "create_node":
        entry["after_content_key"] = content_key(node)
    elif entry.get("kind") == "update_node" and (before := entry.get("before")):
        if "before_output" in entry or node.node_type == "text":
            source = snapshot_key(before)
            result = content_key(node)
            if source != result:
                entry.update(before_content_key=source, after_content_key=result)


def edited_result(changes: Sequence[dict[str, Any]], node: CanvasNode, source: str | None = None) -> bool:
    """Only follow the chain of local edits made by this run, never a version switch."""
    result = content_key(node)
    for entry in reversed(changes):
        if entry.get("node_id") != node.id or entry.get("after_content_key") != result:
            continue
        if source is None:
            return True
        if not (result := entry.get("before_content_key")):
            return False
        if source == result:
            return True
    return False


async def active_rows(deps: AgentDeps) -> list[TaskItem]:
    return list(
        await deps.db.scalars(
            select(TaskItem)
            .where(
                TaskItem.id.in_(deps.active_generation_task_ids),
                TaskItem.run_id == deps.run_id,
                TaskItem.canvas_id == deps.canvas_id,
            )
            .order_by(TaskItem.created_at, TaskItem.id)
            .execution_options(populate_existing=True)
        )
    )


def batch_summary(deps: AgentDeps, rows: Sequence[TaskItem]) -> str:
    total = len(set(deps.active_generation_task_ids))
    count = sum(t.status == "completed" for t in rows)
    summary = f"生成任务 {count}/{total} 项成功"
    if total > len(rows):
        summary += f"，{total - len(rows)} 项缺少回执"
    return summary


def cost_note(deps: AgentDeps) -> str:
    cost = deps.cost
    if not cost.spent_cny and (cost.reserved_cny or cost.has_unpriced):
        return "本轮有待结算或未定价项目，尚无法确认费用"
    note = f"本轮累计约 ¥{cost.displayed_spend}，含对话和工具调用，非供应商账单"
    if cost.generation_cny:
        note += f"，其中生成约 ¥{cost.generation_cny:.6f}，审批估价不能作实付"
    if cost.reserved_cny or cost.has_unpriced:
        note += "，另有待结算或未定价项目"
    return note


def review_key(deps: AgentDeps, node: CanvasNode) -> str:
    # Per-run evidence is only descriptive. Re-evaluate after a steer, a script,
    # target, permission scope, annotation or model change.
    from app.agents.perception import caption_key

    values = [
        deps.canvas_id,
        deps.requester_user_id,
        deps.run_id,
        caption_key(node, deps.requester_user_id, False, deps.models),
        deps.agent_model,
        deps.latest_user_text or deps.goal,
        sorted(current_scope(deps).excluded),
        deps.spatial_annotations,
        (node.config or {}).get("prompt"),
        (node.config or {}).get("params"),
    ]
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def record_evidence(deps: AgentDeps, nodes: Sequence[CanvasNode], perception: Any) -> tuple[set[str], list[str]]:
    statuses = getattr(perception, "reference_status", {}) or {}
    received: set[str] = set()
    notes = []
    for node in nodes:
        status = statuses.get(node.id, "未取得可核实内容")
        if status in DIRECT_EVIDENCE:
            received.add(node.id)
        deps.result_evidence[node.id] = {"content": review_key(deps, node), "status": status}
        notes.append(f"- {deps.aliases.alias_of(node.id)}「{node.title}」{status}")
    if nodes:
        notes.append(
            "仅上述证据可用于本次复核。抽帧不能证明全片，听写不能证明音色，台词原文不能证明实读。"
            "按用户指定规格判断，未要求的分辨率或音轨只陈述事实。不能确定时请用户复核，不自动重做。"
        )
    return received, notes


def evidence_for(deps: AgentDeps, node: CanvasNode) -> str:
    entry = deps.result_evidence.get(node.id) or {}
    if entry.get("content") == review_key(deps, node):
        return str(entry.get("status") or "")
    return ""


async def review_nodes(deps: AgentDeps, rows: Sequence[TaskItem]) -> dict[str, CanvasNode]:
    targets = {task.target_node_id for task in rows if task.target_node_id}
    for task in rows:
        targets.update(derived_ids((task.result_payload or {}).get("output")))
    targets.difference_update(current_scope(deps).excluded)
    if not targets:
        return {}
    nodes = await deps.db.scalars(
        select(CanvasNode)
        .where(CanvasNode.canvas_id == deps.canvas_id, CanvasNode.id.in_(targets))
        .execution_options(populate_existing=True)
    )
    return {node.id: node for node in nodes}


async def reviewed_targets(deps: AgentDeps, rows: Sequence[TaskItem]) -> set[str]:
    """An inspect step alone cannot certify a missing or superseded result."""
    completed = [t for t in rows if t.status == "completed" and t.target_node_id in deps.result_evidence]
    if not completed:
        return set()
    nodes = await review_nodes(deps, completed)
    return {
        t.target_node_id
        for t in completed
        if (node := nodes.get(t.target_node_id)) is not None
        and not output_problem(node)
        and matches_receipt(node, t)
        and evidence_for(deps, node) in DIRECT_EVIDENCE
    }
