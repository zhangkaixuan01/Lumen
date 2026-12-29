"""Build a versioned, partial delivery from the user's requested nodes."""

from __future__ import annotations

import zlib
from typing import Any

from sqlalchemy import select

from app.agents.aliases import is_group_node
from app.agents.deps import AgentDeps
from app.agents.execution_scope import current_scope
from app.agents.result_review import edited_result, evidence_for, matches_receipt
from app.core.media_receipt import content_key, derived_ids, output_problem
from app.core.media_versions import effective_version
from app.models.canvas import CanvasNode
from app.models.task import TaskItem


def preview_checksum(node: CanvasNode) -> int:
    """Fast UI change detector only. Downloads always verify the full content key."""
    field = "text" if node.node_type == "text" else "url"
    return zlib.adler32(node.output[field].encode())


def project_revisions(node: CanvasNode, version: int) -> tuple[int | None, int | None]:
    draft = (node.config or {}).get("timeline_spec")
    if node.node_type != "video" or not isinstance(draft, dict):
        return None, None
    item = next(
        (v for v in (node.output or {}).get("versions") or () if isinstance(v, dict) and v.get("version") == version),
        {},
    )
    rendered = item.get("timeline_spec")
    return draft.get("revision"), rendered.get("revision") if isinstance(rendered, dict) else None


async def _expanded_nodes(
    deps: AgentDeps, ids: list[str], limit: int
) -> tuple[list[str], dict[str, CanvasNode], list[str], bool]:
    missing = []
    excluded = current_scope(deps).excluded

    async def fetch(wanted: list[str]) -> dict[str, CanvasNode]:
        allowed = set(wanted) - excluded
        if not allowed:
            return {}
        rows = await deps.db.scalars(
            select(CanvasNode)
            .where(CanvasNode.canvas_id == deps.canvas_id, CanvasNode.id.in_(allowed))
            .execution_options(populate_existing=True)
        )
        return {n.id: n for n in rows}

    nodes = await fetch(ids)
    expanded = []
    for nid in dict.fromkeys(ids):
        node = nodes.get(nid)
        if node is not None and is_group_node(node):
            members = (node.config or {}).get("member_node_ids") or []
            if not members:
                missing.append("空分组")
            expanded.extend(str(mid).strip() for mid in members if str(mid).strip())
        else:
            expanded.append(nid)
    expanded = list(dict.fromkeys(expanded))
    overflow = len(expanded) > limit
    expanded = expanded[:limit]
    nodes.update(await fetch([nid for nid in expanded if nid not in nodes]))
    for n in nodes.values():
        deps.aliases.register_node(n)
    return expanded, nodes, missing, overflow


async def delivery_items(
    deps: AgentDeps, ids: list[str], *, limit: int = 50
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    receipts: dict[str, dict[str, Any]] = {}
    missing = []
    if deps.db is None or not ids:
        return receipts, missing
    expanded, nodes, missing, overflow = await _expanded_nodes(deps, ids, limit)
    if overflow:
        return {}, [f"一次最多交付 {limit} 项，请分批选择"]
    excluded = current_scope(deps).excluded
    latest: dict[str, TaskItem] = {}
    derived: dict[str, str | None] = {}
    if deps.run_id and nodes:
        tasks = await deps.db.scalars(
            select(TaskItem)
            .where(TaskItem.run_id == deps.run_id, TaskItem.canvas_id == deps.canvas_id)
            .order_by(TaskItem.created_at, TaskItem.id)
            .execution_options(populate_existing=True)
        )
        for task in tasks:
            if task.target_node_id in nodes:
                latest[task.target_node_id] = task
                derived.pop(task.target_node_id, None)
            if task.status == "completed":
                payload = task.result_payload or {}
                for child_id in derived_ids(payload.get("output")) & nodes.keys():
                    derived[child_id] = (payload.get("derived_content_keys") or {}).get(child_id)
                    latest.pop(child_id, None)

    for nid in expanded:
        n = nodes.get(nid)
        if not n or is_group_node(n):
            missing.append("已排除" if nid in excluded else "节点不可用")
            continue
        task = latest.get(nid)
        status = evidence_for(deps, n)
        problem = output_problem(n)
        origin = "existing"
        if task:
            if (task.result_payload or {}).get("approval_skipped"):
                problem = "已跳过"
            elif task.status != "completed":
                problem = {"cancelled": "已取消", "failed": "生成失败"}.get(task.status, "尚未完成")
            elif matches_receipt(n, task):
                origin = "generated"
            elif (key := (task.result_payload or {}).get("completed_content_key")) and edited_result(
                deps.changeset, n, key
            ):
                origin = "edited"
            else:
                problem = "与本轮结果版本不一致"
        elif nid in derived:
            if derived[nid] == content_key(n):
                origin = "generated"
            elif derived[nid] and edited_result(deps.changeset, n, derived[nid]):
                origin = "edited"
            else:
                problem = "派生结果版本待核对"
        elif edited_result(deps.changeset, n):
            origin = "edited"
        if status == "媒体不可读":
            problem = status
        if problem:
            missing.append(f"「{n.title}」{problem}")
            continue
        version = effective_version(n.output or {}, n.version)
        assert version is not None
        draft, rendered = project_revisions(n, version)
        receipts[nid] = {
            "version": version,
            "version_id": (n.output or {}).get("active_version_id"),
            "content": content_key(n),
            "preview_checksum": preview_checksum(n),
            "origin": origin,
            "evidence": status or ("已有正文" if n.node_type == "text" else "文件待核实"),
            "draft": draft,
            "rendered": rendered,
        }
    return receipts, missing


def delivery_note(receipts: dict[str, dict[str, Any]], missing: list[str], deps: AgentDeps) -> str:
    lines = []
    for nid, item in receipts.items():
        origin = {"existing": "已有素材", "generated": "本轮生成", "edited": "本轮编辑"}[item["origin"]]
        line = f"{deps.aliases.alias_of(nid)} v{item['version']} · {origin} · {item['evidence']}"
        if item["draft"] is not None:
            if item["rendered"] is None:
                line += " · 文件对应的工程修订未知"
            else:
                line += f" · 预览 r{item['rendered']}，草稿 r{item['draft']}"
        lines.append(line)
    if missing:
        lines.append("未交付：" + "、".join(missing) + "。保留现状，勿自动重做。")
    return "\n".join(lines)


async def candidate_targets(
    deps: AgentDeps,
    resolved_ids: list[str],
    *,
    max_items: int = 6,
) -> tuple[list[str], list[str]]:
    """Expand `group` nodes into `member_node_ids` and verify every target has completed deliverable content."""
    if not resolved_ids:
        return [], []
    if deps.db is None:
        return list(dict.fromkeys(resolved_ids))[:max_items], []

    receipts, missing = await delivery_items(deps, resolved_ids, limit=max_items)
    return list(receipts), missing
