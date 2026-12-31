"""Scope and result checks for explicitly delegated comments."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from app.agents.deps import AgentDeps
from app.agents.execution_scope import current_scope
from app.agents.result_review import DIRECT_EVIDENCE, edited_result, evidence_for, matches_receipt, record_output_edit
from app.core.media_receipt import content_key, output_problem
from app.core.media_versions import effective_version
from app.models.canvas import CanvasNode
from app.models.task import TaskItem

if TYPE_CHECKING:
    from app.agents.ops.batch_context import BatchContext


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _discussion(comment: dict, own_replies: set[str]) -> str:
    replies = [r for r in comment.get("replies") or [] if isinstance(r, dict) and r.get("id") not in own_replies]
    return _fingerprint({**comment, "replies": replies})


def _edit_key(node: CanvasNode) -> str:
    cfg = node.config or {}
    return _fingerprint(
        [
            content_key(node),
            node.title,
            float(node.position_x or 0),
            float(node.position_y or 0),
            cfg.get("prompt"),
            cfg.get("params"),
            cfg.get("timeline_spec"),
            (node.output or {}).get("text"),
        ]
    )


def capture_assignments(deps: AgentDeps, comments: list[Any], nodes: list[CanvasNode]) -> None:
    if not deps.assigned_comment_ids:
        return
    by_id = {node.id: node for node in nodes}
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        cid = comment.get("id")
        if cid not in deps.assigned_comment_ids or cid in deps.comment_baselines:
            continue
        source = by_id.get(comment.get("node_id"))
        deps.comment_baselines[cid] = {
            "discussion": _discussion(comment, set()),
            "source": content_key(source) if source else None,
            "source_id": comment.get("node_id"),
            "edit": _edit_key(source) if source else None,
            "changes": len(deps.changeset),
        }


def remember_edits(batch: BatchContext) -> None:
    """Compare actual edits, ignoring timezone normalization and caption writeback."""
    for entry in batch.new_changeset_entries:
        if entry.get("kind") in ("update_node", "move_node", "create_node"):
            if node := batch.by_id.get(entry.get("node_id")):
                record_output_edit(entry, node)
                if batch.deps.assigned_comment_ids:
                    entry["comment_edit_key"] = _edit_key(node)
        elif batch.deps.assigned_comment_ids and entry.get("kind") == "layout":
            for pos in entry.get("before_positions") or []:
                if node := batch.by_id.get(pos.get("node_id")):
                    pos["comment_edit_key"] = _edit_key(node)


async def comment_tasks(deps: AgentDeps) -> dict[str, TaskItem]:
    from app.agents.tool_lease import can_edit_canvas_now

    if deps.requester_user_id and not await can_edit_canvas_now(deps.db, deps.canvas_id, deps.requester_user_id):
        raise ValueError("当前没有处理画布批注的写权限")
    if not deps.run_id:
        return {}
    rows = await deps.db.scalars(
        select(TaskItem)
        .where(TaskItem.canvas_id == deps.canvas_id, TaskItem.run_id == deps.run_id)
        .order_by(TaskItem.created_at, TaskItem.id)
        .execution_options(populate_existing=True)
    )
    return {t.target_node_id: t for t in rows if t.target_node_id}


def _node_edits(changes: list[dict], node_id: str) -> list[dict]:
    edits = []
    for change in changes:
        if change.get("kind") in ("update_node", "move_node") and change.get("node_id") == node_id:
            edits.append(change)
        elif change.get("kind") == "layout":
            edits.extend(p for p in change.get("before_positions") or [] if p.get("node_id") == node_id)
    return edits


def verify_assignment_input(batch: BatchContext, node: CanvasNode) -> None:
    """Inside the write lock, allow only the delegated input or our own last result."""
    deps = batch.deps
    for cid in deps.assigned_comment_ids:
        base = deps.comment_baselines.get(cid)
        if not base or base.get("source_id") != node.id:
            continue
        edits = _node_edits(deps.changeset[base["changes"] :], node.id)
        expected = edits[-1].get("comment_edit_key") if edits else base["edit"]
        if _edit_key(node) == expected:
            continue
        task = batch.comment_tasks.get(node.id)
        receipt = (task.result_payload or {}) if task else {}
        if (
            task
            and cid in receipt.get("assigned_comment_ids", ())
            and receipt.get("comment_source_key") == base["source"]
            and matches_receipt(node, task)
        ):
            continue
        raise ValueError("批注原件已变更，请重新核对后再修改")


def discussion_changed(batch: BatchContext, comment: dict) -> bool:
    cid = comment.get("id")
    base = batch.deps.comment_baselines.get(cid)
    if not base or cid not in batch.deps.assigned_comment_ids:
        return False
    changes = batch.deps.changeset[base["changes"] :] + batch.new_changeset_entries
    own = {e["reply_id"] for e in changes if e.get("comment_id") == cid and e.get("reply_id")}
    return _discussion(comment, own) != base["discussion"]


def verify_resolution(batch: BatchContext, comment: dict, op: dict) -> str:
    deps = batch.deps
    if not deps.assigned_comment_ids:
        return ""
    if op.get("verified") is False:
        return "复核尚未通过"
    cid = comment["id"]
    base = deps.comment_baselines.get(cid)
    if not base or comment.get("resolved"):
        return "未取得委派时的未解决批注，请重新确认"
    changes = deps.changeset[base["changes"] :] + batch.new_changeset_entries
    if discussion_changed(batch, comment):
        return "批注或回复已变化，请重新确认处理范围"
    source = batch.by_id.get(comment.get("node_id"))
    if comment.get("node_id") and (
        not source
        or not base["source"]
        or source.id in batch.removed_node_ids
        or source.id in current_scope(deps).excluded
    ):
        return "批注原件不可用"
    target = str(op.get("result_target") or "").strip()
    node = batch.resolve_node(target) if target else source
    if not node or node.id in batch.removed_node_ids or node.id in current_scope(deps).excluded:
        return "没有找到修改结果，请指定 result_target"
    if source and source.id != node.id:
        if content_key(source) != base["source"]:
            return "批注原件已换版，请先重新核对"
        out = node.output or {}
        edit = out.get("image_revision")
        derived = out.get("origin_node_id") == source.id
        revision = isinstance(edit, dict) and edit.get("id") == source.id
        version = effective_version(source.output or {}, source.version)
        if (
            version is None
            or (derived and out.get("origin_version") not in (None, version))
            or (
                revision
                and (
                    edit.get("version") not in (None, version)
                    or edit.get("version_id") not in (None, (source.output or {}).get("active_version_id"))
                )
            )
        ):
            return "修改依据的原件版本不一致"
        linked = any(
            e.source_node_id == source.id and e.target_node_id == node.id and e.id not in batch.removed_edge_ids
            for e in batch.edge_by_id.values()
        )
        if not (linked or derived or revision):
            return "修改结果与批注原件没有关联"
    task = batch.comment_tasks.get(node.id)
    if task:
        if node is source and content_key(node) == base["source"]:
            return "没有核实到本次委派后的新版本"
        if node is source and (task.result_payload or {}).get("comment_source_key") != base["source"]:
            return "生成前批注目标已经换版，请重新核对"
        key = (task.result_payload or {}).get("completed_content_key")
        post_edit = task.status == "completed" and key and edited_result(changes, node, key)
        if (not matches_receipt(node, task) and not post_edit) or output_problem(node):
            return "没有与当前版本对应的成功回执"
        if cid not in (task.result_payload or {}).get("assigned_comment_ids", []):
            return "此成果不属于该次委派"
    elif node is source:
        edits = _node_edits(changes, node.id)
        if not edits or _edit_key(node) == base["edit"]:
            return "没有核实到针对该批注的实际修改"
        edit = edits[-1]
        if edit.get("after_version") and edit.get("comment_edit_key") != _edit_key(node):
            return "修改后目标再次变化，请先重新核对"
        before = next((e["before"] for e in edits if e.get("before")), {})
        request = str(comment.get("text") or "")
        if re.search("排版|排列|对齐|移动|位置|布局", request) and any(
            e.get("kind") == "move_node" or "kind" not in e for e in edits
        ):
            return ""
        if (
            "output" in before
            and node.node_type == "text"
            and (node.output or {}).get("text") != (before.get("output") or {}).get("text")
        ):
            return ""
        if "title" in before and re.search("标题|改名|重命名", request) and node.title != before.get("title"):
            return ""
        if "config" in before and re.search("参数|提示词|草稿", request) and node.config != before.get("config"):
            return ""
        if content_key(node) == base["source"]:
            return "仅修改了设置，没有核实到新作品"
    elif not any(e.get("node_id") == node.id and e.get("kind") == "create_node" for e in changes):
        return "未核实到本次委派的新结果"
    status = evidence_for(deps, node)
    if output_problem(node) or status not in DIRECT_EVIDENCE or status == "已验证数字静音":
        return "未取得当前修改结果的有效审看依据"
    request = str(comment.get("text") or "")
    if node.node_type == "video" and status == "已取得听写文本":
        return "仅取得听写，无法核实视频画面"
    if status == "已取得听写文本" and re.search("音色|声音|静音|音量|音质|语气|语速|节奏|底噪|配乐", request):
        return "听写只能辅助核对台词，需另行审听"
    if (
        node.node_type == "video"
        and status in {"已附上画面", "已取得画面解析"}
        and re.search("声音|音轨|旁白|静音|台词|音乐|配乐|音量|音效|配音", request)
    ):
        return "画面检查无法核对声音，请另行审听"
    verification = op.get("verification")
    if op.get("verified") is not True or not isinstance(verification, str) or not verification.strip():
        return "请复核目标和保留项，达标后传 verified=true 及 verification 说明"
    if re.search(
        r"未达标|未能核实|不能确认|无法(?:核实|确认)|待复核|未通过|not verified|cannot confirm", verification, re.I
    ):
        return "复核结论仍有未确认项，请保留批注"
    return ""
