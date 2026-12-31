"""Transactional canvas operations: comments. The caller owns commit and publication."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.comment_review import discussion_changed, verify_resolution
from app.agents.ops.batch_context import BatchContext
from app.core.canvas_values import _safe_float
from app.models.base import generate_id


def dispatch_add_comment(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    comment_text = str(raw_op.get("text") or "").strip()
    if not comment_text:
        batch.results_lines.append(f"#{idx + 1} add_comment 失败: 批注内容不能为空")
        return
    target = batch.resolve_node(str(raw_op.get("target") or "")) if raw_op.get("target") else None
    cx = (
        _safe_float(raw_op["x"], 220.0)
        if raw_op.get("x") is not None
        else (target.position_x + 20.0 if target else 220.0)
    )
    cy = (
        _safe_float(raw_op["y"], 180.0)
        if raw_op.get("y") is not None
        else (target.position_y - 24.0 if target else 180.0)
    )
    c_settings = dict(batch.canvas.settings or {})
    comments = [dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)]
    cid = generate_id("cmt")
    comment_obj = {
        "id": cid,
        "x": round(cx, 1),
        "y": round(cy, 1),
        "text": comment_text[:500],
        "node_id": target.id if target else None,
        "resolved": False,
        "author": "Lumen Agent",
        "author_id": None,
        "replies": [],
        "created_at": datetime.now(UTC).isoformat(),
    }
    comments.append(comment_obj)
    comments = comments[-100:]
    c_settings["comments"] = comments
    batch.canvas.settings = c_settings
    flag_modified(batch.canvas, "settings")
    batch.enqueue_comments_sse(comments)
    batch.new_changeset_entries.append({"kind": "comment", "comment_id": cid, "action": "add"})
    batch.results_lines.append(f"#{idx + 1} 已添加画布批注 ({cid})")
    batch.summary_tags.append("添加批注")


def dispatch_resolve_comment(batch: BatchContext, idx: int, raw_op: dict[str, Any], op_name: str) -> None:
    cid = str(raw_op.get("comment_id") or "").strip()
    want_resolved = False if op_name == "reopen_comment" else raw_op.get("resolved", True)
    if not isinstance(want_resolved, bool):
        batch.results_lines.append(f"#{idx + 1} 拒绝: resolved 必须为布尔值")
        return
    c_settings = dict(batch.canvas.settings or {})
    comments = [dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)]
    found = False
    before_res = False
    for c in comments:
        if c.get("id") == cid:
            if want_resolved and (problem := verify_resolution(batch, c, raw_op)):
                if discussion_changed(batch, c):
                    batch.changed_discussions.add(cid)
                batch.results_lines.append(f"#{idx + 1} 拒绝: 未关闭批注。{problem}。可回复进展。")
                return
            before_res = bool(c.get("resolved", False))
            c["resolved"] = want_resolved
            found = True
            break
    if not found:
        batch.results_lines.append(f"#{idx + 1} {op_name} 失败: 未找到批注 {cid}")
        return
    c_settings["comments"] = comments
    batch.canvas.settings = c_settings
    flag_modified(batch.canvas, "settings")
    batch.enqueue_comments_sse(comments)
    batch.new_changeset_entries.append(
        {
            "kind": "comment",
            "comment_id": cid,
            "action": "resolve" if want_resolved else "reopen",
            "before_resolved": before_res,
        }
    )
    if want_resolved:
        batch.results_lines.append(f"#{idx + 1} 已标记批注 {cid} 为已解决")
        batch.summary_tags.append("解决批注")
    else:
        batch.results_lines.append(f"#{idx + 1} 已重新打开批注 {cid}")
        batch.summary_tags.append("重开批注")


def dispatch_reply_comment(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    cid = str(raw_op.get("comment_id") or "").strip()
    reply_text = str(raw_op.get("text") or raw_op.get("reply") or raw_op.get("content") or "").strip()
    if not cid or not reply_text:
        batch.results_lines.append(f"#{idx + 1} reply_comment 失败: comment_id 与回复内容不能为空")
        return
    resolve_flag = raw_op.get("resolve") is True
    c_settings = dict(batch.canvas.settings or {})
    comments = [copy.deepcopy(dict(c)) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)]
    target_cmt: dict[str, Any] | None = None
    for c in comments:
        if str(c.get("id") or "") == cid:
            target_cmt = c
            break
    if target_cmt is None:
        batch.results_lines.append(f"#{idx + 1} reply_comment 失败: 未找到批注 {cid}")
        return

    if batch.deps.assigned_comment_ids and target_cmt.get("resolved"):
        batch.results_lines.append(f"#{idx + 1} 拒绝: 批注已经解决，未追加回复")
        return
    if resolve_flag and (problem := verify_resolution(batch, target_cmt, raw_op)):
        batch.results_lines.append(f"#{idx + 1} 未关闭批注。{problem}。已记录进展。")
        reply_text = f"待复核。{problem}。原批注保持打开。"
        resolve_flag = False
    if discussion_changed(batch, target_cmt):
        batch.changed_discussions.add(cid)
    before_resolved = bool(target_cmt.get("resolved", False))
    reply_id = generate_id("rpl")
    replies = [dict(r) for r in list(target_cmt.get("replies") or []) if isinstance(r, dict)]
    replies.append(
        {
            "id": reply_id,
            "author": "Lumen Agent",
            "author_id": None,
            "text": reply_text[:1000],
            "created_at": datetime.now(UTC).isoformat(),
        }
    )
    target_cmt["replies"] = replies
    if resolve_flag:
        target_cmt["resolved"] = True

    c_settings["comments"] = comments
    batch.canvas.settings = c_settings
    flag_modified(batch.canvas, "settings")
    batch.enqueue_comments_sse(comments)
    batch.new_changeset_entries.append(
        {
            "kind": "comment",
            "action": "reply",
            "comment_id": cid,
            "reply_id": reply_id,
            "before_resolved": before_resolved,
        }
    )
    res_suffix = "（并已结单）" if resolve_flag else ""
    batch.results_lines.append(f"#{idx + 1} 已回复批注 {cid}{res_suffix}")
    batch.summary_tags.append("回复批注")
