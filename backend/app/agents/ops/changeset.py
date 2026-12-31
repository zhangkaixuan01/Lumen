"""Changeset summarization, confirmed node deletion, and conflict-aware lossless Run revert."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.event_snapshots import (
    _edge_snapshot,
    _node_snapshot,
    serialize_edge_for_sse,
    serialize_node_for_sse,
)
from app.agents.ops.revert_graph import restore_deleted, undo_edge, undo_generation, undo_layout, undo_node
from app.agents.ops.revert_library import undo_asset, undo_asset_folder, undo_template
from app.agents.ops.revert_plan import RevertBatch, claimed_nodes, entry_key, find_conflicts
from app.agents.ops.revert_settings import _revert_character_cards_diff as _revert_character_cards_diff
from app.agents.ops.revert_settings import undo_cards, undo_settings
from app.agents.ops.serializers import _safe_publish
from app.agents.ops.spatial import _recompute_group_bounds
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.pricing import estimate_tokens_from_text
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message
from app.models.user import User
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.services.canvas_access import resolve_folder_access
from app.services.canvas_lock import begin_sqlite_canvas_write
from app.services.library_ops import (
    can_modify_template,
    get_user_team_ids,
    is_asset_owner,
    soft_delete_asset_in_place,
)
from app.services.post_commit import flush_pending_user_revocations, queue_cancellation
from app.services.run_termination import sync_cancelled_run
from app.storage import get_storage_provider
from app.storage.auth import extract_storage_object_key

logger = logging.getLogger(__name__)


def new_changeset_entry_id() -> str:
    """Return a short unique identifier (`uuid4().hex[:12]`) for changeset entries."""
    return uuid.uuid4().hex[:12]


def ensure_changeset_entry_id(entry: dict[str, Any]) -> dict[str, Any]:
    """Attach a unique `entry_id` if missing while preserving backward compatibility."""
    if not entry.get("entry_id"):
        entry["entry_id"] = new_changeset_entry_id()
    return entry


def summarize_changeset(changeset: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {
        "created": 0,
        "updated": 0,
        "deleted": 0,
        "connected": 0,
        "grouped": 0,
        "layout": 0,
        "generated": 0,
        "total": 0,
    }
    created_ids = {entry.get("node_id") for entry in changeset if entry.get("kind") == "create_node"}
    content_ids: set[str] = set()
    moved: set[str] = set()
    changed: set[str] = set()
    discussions: set[str] = set()
    outside = 0
    for entry in changeset:
        kind = str(entry.get("kind") or "")
        node_id = entry.get("node_id")
        if (
            kind
            in (
                "create_node",
                "update_node",
                "move_node",
                "node_flag",
                "set_version",
                "create_group",
                "update_group",
            )
            and node_id
        ):
            changed.add(node_id)
        elif kind == "generate" and entry.get("completed") and node_id:
            changed.add(node_id)
        elif kind == "layout":
            changed.update(
                p["node_id"] for p in entry.get("before_positions") or [] if p.get("node_id") and not p.get("unchanged")
            )
        elif kind in ("delete_node", "delete_group"):
            changed.discard(node_id)
        elif kind == "comment" and entry.get("action") == "reply" and entry.get("discussion_changed"):
            discussions.add(entry["comment_id"])
        if kind == "create_node" and entry.get("outside_group"):
            outside += 1
        if kind in ("update_node", "set_version") and node_id and node_id not in created_ids:
            content_ids.add(node_id)
        if kind == "create_node":
            counts["created"] += 1
        elif kind == "move_node":
            if node_id and node_id not in created_ids:
                moved.add(node_id)
        elif kind in (
            "update_node",
            "set_version",
            "node_flag",
            "rename_canvas",
            "comment",
            "upsert_character_card",
            "upsert_production_bible",
            "save_template",
            "update_template",
            "create_asset",
            "update_asset",
            "manage_asset_folder",
        ):
            counts["updated"] += 1
        elif kind in (
            "delete_node",
            "delete_asset",
            "delete_template",
            "delete_character_card",
        ):
            counts["deleted"] += 1
        elif kind in ("create_edge", "delete_edge", "update_edge"):
            counts["connected"] += 1
        elif kind in ("create_group", "delete_group", "update_group"):
            counts["grouped"] += 1
        elif kind == "layout":
            counts["layout"] += 1
        elif kind == "generate":
            counts["generated"] += 1
        if kind:
            counts["total"] += 1
    counts["content"] = len(content_ids)
    counts["moved"] = len(moved)
    return {
        **counts,
        "changed_node_ids": sorted(changed),
        "outside_group": outside,
        "discussion_updates": len(discussions),
    }


MCP_CONFIRM_EXECUTING_STALE_SEC = 45.0


def is_mcp_confirm_executing_stale(
    cfm: dict[str, Any],
    *,
    now: datetime | None = None,
    stale_sec: float = MCP_CONFIRM_EXECUTING_STALE_SEC,
) -> bool:
    """Return True if an `executing` confirmation has no valid `executing_started_at` or is >= `stale_sec` old."""
    raw_ts = str(cfm.get("executing_started_at") or "").strip()
    if not raw_ts:
        return True
    try:
        started = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        started = started.replace(tzinfo=UTC) if started.tzinfo is None else started.astimezone(UTC)
    except ValueError:
        return True
    ref_now = now or datetime.now(UTC)
    return (ref_now - started).total_seconds() >= stale_sec


def _rewrite_mcp_confirm_step_in_list(
    raw_steps: Any,
    *,
    label: str | None,
    approved: bool,
) -> tuple[list[Any], bool]:
    if not isinstance(raw_steps, list) or not raw_steps:
        return [], False
    steps_copy = list(raw_steps)
    pending_prefix = "等待确认外部写入："
    clean_lbl = (label or "").strip()
    exact_target = f"{pending_prefix}{clean_lbl}" if clean_lbl else None
    target_idx: int | None = None
    first_pending_idx: int | None = None
    for idx, item in enumerate(steps_copy):
        if not isinstance(item, dict) or item.get("tool") != "mcp_call":
            continue
        s_sum = str(item.get("summary") or "")
        if not s_sum.startswith(pending_prefix):
            continue
        if first_pending_idx is None:
            first_pending_idx = idx
        if exact_target and s_sum == exact_target:
            target_idx = idx
            break
    chosen_idx = target_idx if target_idx is not None else first_pending_idx
    if chosen_idx is None:
        return steps_copy, False
    chosen_step = dict(steps_copy[chosen_idx])
    old_sum = str(chosen_step.get("summary") or "")
    eff_label = old_sum.removeprefix(pending_prefix).strip() or clean_lbl
    resolved_prefix = "已确认调用外部连接器：" if approved else "已取消外部连接器："
    chosen_step["summary"] = f"{resolved_prefix}{eff_label}"
    steps_copy[chosen_idx] = chosen_step
    return steps_copy, True


async def _append_folded_action_log_for_run(
    db: AsyncSession,
    *,
    thread_id: str | None,
    run_id: str,
    entry_text: str,
    has_remaining_pending: bool = False,
    mcp_step_label: str | None = None,
    mcp_step_approved: bool | None = None,
) -> None:
    clean_entry = re.sub(r"[\r\n\t]+", " ", str(entry_text or "")).strip()
    if not thread_id or not clean_entry:
        return
    assistant_msgs = list(
        (
            await db.scalars(
                select(Message)
                .where(
                    Message.thread_id == thread_id,
                    Message.sender_role == "assistant",
                )
                .order_by(Message.created_at.desc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    for am in assistant_msgs:
        mmeta = dict(am.metadata_json or {})
        if mmeta.get("run_id") == run_id:
            if mcp_step_approved is not None:
                updated_steps, changed_step = _rewrite_mcp_confirm_step_in_list(
                    mmeta.get("steps"),
                    label=mcp_step_label,
                    approved=mcp_step_approved,
                )
                if changed_step:
                    mmeta["steps"] = updated_steps
            existing_log = str(mmeta.get("folded_action_log") or "").strip()
            if existing_log and not has_remaining_pending:
                first_seg, sep, rest_segs = existing_log.partition("；")
                if first_seg.startswith("已执行："):
                    sub_items = [x.strip() for x in first_seg.removeprefix("已执行：").split("、") if x.strip()]
                    kept_items = [x for x in sub_items if not x.startswith("等待确认外部写入：")]
                    if len(kept_items) != len(sub_items):
                        if kept_items:
                            rebuilt_first = "已执行：" + "、".join(kept_items)
                            existing_log = f"{rebuilt_first}；{rest_segs}" if sep and rest_segs else rebuilt_first
                        else:
                            existing_log = rest_segs.strip() if sep else ""
            if not existing_log:
                next_log = clean_entry
            elif clean_entry not in existing_log:
                next_log = f"{existing_log}；{clean_entry}"
            else:
                next_log = existing_log
            mmeta["folded_action_log"] = next_log
            mmeta["estimated_tokens"] = estimate_tokens_from_text(f"{am.content or ''}\n{next_log}")
            am.metadata_json = mmeta
            flag_modified(am, "metadata_json")
            break


async def _execute_confirmed_mcp_tool_call(
    *,
    db: AsyncSession,
    locked_run: AgentRun,
    state: dict[str, Any],
    confirmations: list[dict[str, Any]],
    target_cfm: dict[str, Any],
    request_id: str,
    approve: bool,
    clean_actor: str | None,
    req_uid: str | None,
    is_pg: bool,
) -> dict[str, Any]:
    """Three-phase non-locking execution for `kind == 'mcp_tool_call'` HITL confirmations."""
    from sqlalchemy import or_

    from app.agents.tools.search_tools import _escape_external_content
    from app.core.database import release_readonly_tx
    from app.mcp.client import execute_mcp_tool_call
    from app.mcp.security import TOOL_NAME_RE, MCPSecurityError
    from app.models.mcp_connector import UserMcpConnector
    from app.services.usage_audit import audit_scope
    from app.storage import get_storage_provider

    # Fail-closed requester check: even Canvas Owners cannot fire a collaborator's personal MCP credentials
    if not clean_actor or not req_uid or clean_actor != req_uid:
        raise PermissionError("仅发起该外部连接器调用的本人可处理此确认卡片")

    if locked_run.status == "cancelled":
        raise ValueError("该对话任务已停止或已取消，无法继续执行确认操作")

    cur_status = str(target_cfm.get("status") or "pending").strip().lower()
    if cur_status == "executing":
        if not is_mcp_confirm_executing_stale(target_cfm):
            raise ValueError("该外部连接器调用正在执行中，请勿重复提交")
        cur_status = "pending"

    titles_out = list(target_cfm.get("titles") or [])
    cur_summary = summarize_changeset(list(state.get("changeset") or []))
    if cur_status != "pending":
        return {
            "request_id": request_id,
            "kind": "mcp_tool_call",
            "approved": cur_status == "approved",
            "cancelled": cur_status == "cancelled",
            "deleted_count": 0,
            "deleted_ids": [],
            "deleted_node_ids": [],
            "titles": titles_out,
            "result_preview": str(target_cfm.get("result_preview") or ""),
            "media_urls": list(target_cfm.get("media_urls") or []),
            "changeset_summary": cur_summary,
        }

    run_id = locked_run.id
    run_canvas_id = locked_run.canvas_id
    run_thread_id = locked_run.thread_id
    conn_name_disp = str(target_cfm.get("connector_name") or target_cfm.get("connector_slug") or "MCP").strip()
    tool_name = str(target_cfm.get("tool_name") or "").strip()
    title_desc = f"{conn_name_disp} · {tool_name}" if tool_name else conn_name_disp

    if not approve:
        target_cfm["status"] = "rejected"
        target_cfm.pop("executing_started_at", None)
        target_cfm.pop("last_error", None)
        rem_pending_rej = any(
            isinstance(c, dict) and c.get("status") in ("pending", "executing") for c in confirmations
        )
        await _append_folded_action_log_for_run(
            db,
            thread_id=run_thread_id,
            run_id=run_id,
            entry_text=f"用户已取消外部连接器写入「{title_desc}」",
            has_remaining_pending=rem_pending_rej,
            mcp_step_label=title_desc,
            mcp_step_approved=False,
        )
        upd_steps_rej, changed_rej = _rewrite_mcp_confirm_step_in_list(
            state.get("steps"),
            label=title_desc,
            approved=False,
        )
        if changed_rej:
            state["steps"] = upd_steps_rej
        state["pending_confirmations"] = confirmations
        locked_run.state = state
        flag_modified(locked_run, "state")
        await db.commit()

        await _safe_publish(
            run_canvas_id,
            CanvasEvent(
                type="agent.confirm.resolved",
                canvas_id=run_canvas_id,
                run_id=run_id,
                thread_id=run_thread_id,
                data={
                    "run_id": run_id,
                    "thread_id": run_thread_id,
                    "request_id": request_id,
                    "kind": "mcp_tool_call",
                    "requester_user_id": req_uid,
                    "approved": False,
                    "deleted_count": 0,
                    "deleted_ids": [],
                    "deleted_node_ids": [],
                    "titles": titles_out,
                    "changeset_summary": cur_summary,
                },
            ),
        )
        return {
            "request_id": request_id,
            "kind": "mcp_tool_call",
            "approved": False,
            "deleted_count": 0,
            "deleted_ids": [],
            "deleted_node_ids": [],
            "titles": titles_out,
            "changeset_summary": cur_summary,
        }

    # --- Phase 1: Validate connector & claim `executing` under short DB transaction ---
    if not tool_name or not TOOL_NAME_RE.fullmatch(tool_name):
        raise ValueError("目标外部工具名称包含非法字符或为空")

    conn_id = str(target_cfm.get("connector_id") or "").strip()
    conn_slug = str(target_cfm.get("connector_slug") or "").strip().lower()
    conn = await db.scalar(
        select(UserMcpConnector).where(
            UserMcpConnector.user_id == req_uid,
            or_(
                UserMcpConnector.id == conn_id,
                UserMcpConnector.slug == conn_slug,
            ),
        )
    )
    if conn is None or not conn.is_enabled:
        raise ValueError(f"连接器「{conn_name_disp}」已被关闭或删除，请先在「设置 → 连接器」启用后再确认")
    if conn.permission_mode == "read_only":
        raise ValueError(f"连接器「{conn.name}」当前处于只读模式，无法执行写入调用")
    enabled_set = {str(x) for x in list(conn.enabled_tool_names or [])}
    in_snapshot = any(isinstance(t, dict) and t.get("name") == tool_name for t in list(conn.tools_snapshot or []))
    if tool_name not in enabled_set or not in_snapshot:
        raise ValueError(f"工具 `{tool_name}` 已不在连接器「{conn.name}」的启用白名单中")

    raw_args = target_cfm.get("arguments")
    call_args = dict(raw_args) if isinstance(raw_args, dict) else {}

    # Detached ORM value snapshot so releasing the DB transaction cannot expire attributes
    conn_snap = UserMcpConnector(
        id=conn.id,
        user_id=conn.user_id,
        slug=conn.slug,
        name=conn.name,
        preset_key=conn.preset_key,
        transport=conn.transport,
        endpoint_url=conn.endpoint_url,
        auth_type=conn.auth_type,
        auth_header_name=conn.auth_header_name,
        auth_token_encrypted=conn.auth_token_encrypted,
        custom_headers_encrypted=conn.custom_headers_encrypted,
        permission_mode=conn.permission_mode,
        is_enabled=True,
        tools_snapshot=list(conn.tools_snapshot or []),
        enabled_tool_names=list(conn.enabled_tool_names or []),
    )

    target_cfm["status"] = "executing"
    target_cfm["executing_started_at"] = datetime.now(UTC).isoformat()
    target_cfm.pop("last_error", None)
    state["pending_confirmations"] = confirmations
    locked_run.state = state
    flag_modified(locked_run, "state")
    await db.commit()
    await release_readonly_tx(db)

    # --- Phase 2: Lock-free outbound MCP execution (zero PG row locks held!) ---
    exec_res = None
    exec_err_msg: str | None = None
    storage_prov = get_storage_provider()
    try:
        with audit_scope(
            user_id=req_uid,
            canvas_id=run_canvas_id,
            thread_id=run_thread_id,
            run_id=run_id,
        ):
            exec_res = await execute_mcp_tool_call(
                connector=conn_snap,
                tool_name=tool_name,
                arguments=call_args,
                canvas_id=run_canvas_id,
                storage=storage_prov,
            )
            if exec_res.is_error:
                exec_err_msg = exec_res.plain_preview or "远端工具返回执行错误"
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            if db.in_transaction():
                await db.rollback()
            c_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
            if is_pg:
                c_stmt = c_stmt.with_for_update()
            c_run = await db.scalar(c_stmt)
            if c_run is not None:
                c_state = dict(c_run.state or {})
                c_cfms: list[dict[str, Any]] = list(c_state.get("pending_confirmations") or [])
                c_target = next(
                    (c for c in c_cfms if isinstance(c, dict) and c.get("request_id") == request_id),
                    None,
                )
                if c_target is not None and c_target.get("status") == "executing":
                    was_cancelled_or_reverted = bool(c_state.get("reverted") or c_run.status == "cancelled")
                    if was_cancelled_or_reverted:
                        c_target["status"] = "cancelled"
                    else:
                        c_target["status"] = "pending"
                    c_target.pop("executing_started_at", None)
                    c_state["pending_confirmations"] = c_cfms
                    c_run.state = c_state
                    flag_modified(c_run, "state")
                    await db.commit()
                    if not was_cancelled_or_reverted:
                        await _safe_publish(
                            run_canvas_id,
                            CanvasEvent(
                                type="agent.confirm.updated",
                                canvas_id=run_canvas_id,
                                run_id=run_id,
                                thread_id=run_thread_id,
                                data={
                                    "run_id": run_id,
                                    "thread_id": run_thread_id,
                                    "request_id": request_id,
                                    "kind": "mcp_tool_call",
                                    "requester_user_id": req_uid,
                                    "status": "pending",
                                    "last_error": c_target.get("last_error"),
                                },
                            ),
                        )
        raise
    except MCPSecurityError as exc:
        exec_err_msg = str(exc)
    except Exception as exc:
        exec_err_msg = str(exc)[:240] or "外部 MCP 调用异常"

    # --- Phase 3: Re-lock AgentRun in short transaction to finalize state ---
    stmt2 = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
    if is_pg:
        stmt2 = stmt2.with_for_update()
    locked_run2 = await db.scalar(stmt2)
    if locked_run2 is None:
        raise ValueError("未找到对应的对话任务记录")

    state2 = dict(locked_run2.state or {})
    confirmations2: list[dict[str, Any]] = list(state2.get("pending_confirmations") or [])
    target_cfm2 = next((c for c in confirmations2 if c.get("request_id") == request_id), None)
    if target_cfm2 is not None:
        target_cfm2.pop("executing_started_at", None)

    if state2.get("reverted") or locked_run2.status == "cancelled":
        if exec_res is not None and exec_res.materialized_media:
            for m in exec_res.materialized_media:
                obj_k = str(m.get("object_key") or "").strip() if isinstance(m, dict) else ""
                if obj_k:
                    with contextlib.suppress(Exception):
                        await storage_prov.delete(obj_k)
        if target_cfm2 is not None:
            target_cfm2["status"] = "cancelled"
            state2["pending_confirmations"] = confirmations2
            locked_run2.state = state2
            flag_modified(locked_run2, "state")
            await db.commit()
            summary_cancel = summarize_changeset(list(state2.get("changeset") or []))
            await _safe_publish(
                run_canvas_id,
                CanvasEvent(
                    type="agent.confirm.resolved",
                    canvas_id=run_canvas_id,
                    run_id=run_id,
                    thread_id=run_thread_id,
                    data={
                        "run_id": run_id,
                        "thread_id": run_thread_id,
                        "request_id": request_id,
                        "kind": "mcp_tool_call",
                        "requester_user_id": req_uid,
                        "approved": False,
                        "cancelled": True,
                        "deleted_count": 0,
                        "deleted_ids": [],
                        "deleted_node_ids": [],
                        "titles": titles_out,
                        "changeset_summary": summary_cancel,
                    },
                ),
            )
        raise ValueError("该轮操作已撤销或已停止")

    if exec_err_msg is not None or exec_res is None:
        if target_cfm2 is not None:
            # Revert status back to `pending` so the user can retry directly without re-running the LLM
            target_cfm2["status"] = "pending"
            target_cfm2["last_error"] = exec_err_msg[:300] if exec_err_msg else "执行失败"
            state2["pending_confirmations"] = confirmations2
            locked_run2.state = state2
            flag_modified(locked_run2, "state")
            await db.commit()
            await _safe_publish(
                run_canvas_id,
                CanvasEvent(
                    type="agent.confirm.updated",
                    canvas_id=run_canvas_id,
                    run_id=run_id,
                    thread_id=run_thread_id,
                    data={
                        "run_id": run_id,
                        "thread_id": run_thread_id,
                        "request_id": request_id,
                        "kind": "mcp_tool_call",
                        "requester_user_id": req_uid,
                        "status": "pending",
                        "last_error": target_cfm2.get("last_error"),
                    },
                ),
            )
        raise ValueError(f"外部连接器执行失败（可重试）：{exec_err_msg}")

    media_urls = [m["url"] for m in exec_res.materialized_media]
    collapsed_preview = re.sub(r"[\r\n\t]+", " ", str(exec_res.plain_preview or "")).strip()[:200]
    safe_preview = _escape_external_content(collapsed_preview)
    if target_cfm2 is not None:
        target_cfm2["status"] = "approved"
        target_cfm2["result_preview"] = safe_preview
        target_cfm2["media_urls"] = media_urls
        target_cfm2.pop("last_error", None)

    rem_pending_ok = any(isinstance(c, dict) and c.get("status") in ("pending", "executing") for c in confirmations2)
    preview_clause = f" (外部返回不可信摘要: {safe_preview})" if safe_preview else ""
    media_sfx = f"（已转存媒体: {', '.join(media_urls)}）" if media_urls else ""
    entry_ok = f"用户已确认执行外部连接器「{conn_snap.name} · {tool_name}」{preview_clause}{media_sfx}"
    await _append_folded_action_log_for_run(
        db,
        thread_id=run_thread_id,
        run_id=run_id,
        entry_text=entry_ok,
        has_remaining_pending=rem_pending_ok,
        mcp_step_label=title_desc,
        mcp_step_approved=True,
    )
    upd_steps_ok, changed_ok = _rewrite_mcp_confirm_step_in_list(
        state2.get("steps"),
        label=title_desc,
        approved=True,
    )
    if changed_ok:
        state2["steps"] = upd_steps_ok

    state2["pending_confirmations"] = confirmations2
    locked_run2.state = state2
    flag_modified(locked_run2, "state")
    await db.commit()

    summary2 = summarize_changeset(list(state2.get("changeset") or []))
    await _safe_publish(
        run_canvas_id,
        CanvasEvent(
            type="agent.confirm.resolved",
            canvas_id=run_canvas_id,
            run_id=run_id,
            thread_id=run_thread_id,
            data={
                "run_id": run_id,
                "thread_id": run_thread_id,
                "request_id": request_id,
                "kind": "mcp_tool_call",
                "requester_user_id": req_uid,
                "approved": True,
                "deleted_count": 0,
                "deleted_ids": [],
                "deleted_node_ids": [],
                "titles": titles_out,
                "result_preview": safe_preview,
                "media_urls": media_urls,
                "changeset_summary": summary2,
            },
        ),
    )
    return {
        "request_id": request_id,
        "kind": "mcp_tool_call",
        "approved": True,
        "deleted_count": 0,
        "deleted_ids": [],
        "deleted_node_ids": [],
        "titles": titles_out,
        "result_preview": safe_preview,
        "media_urls": media_urls,
        "changeset_summary": summary2,
    }


async def execute_confirmed_delete(
    *,
    db: AsyncSession,
    run: AgentRun,
    request_id: str,
    approve: bool,
    actor_user_id: str | None = None,
) -> dict[str, Any]:
    """Execute (or reject) a pending HITL delete confirmation under canonical PG row locks."""
    import app.agents.canvas_ops as _ops_facade

    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    stmt = select(AgentRun).where(AgentRun.id == run.id).execution_options(populate_existing=True)
    if is_pg:
        stmt = stmt.with_for_update()
    locked_run = (await db.scalar(stmt)) or run

    state = dict(locked_run.state or {})
    if locked_run.status == "cancelled":
        raise ValueError("该对话任务已停止或已取消，无法继续执行确认操作")
    if state.get("reverted"):
        raise ValueError("该轮操作已撤销，无法再执行确认删除")
    confirmations: list[dict[str, Any]] = list(state.get("pending_confirmations") or [])
    target_cfm = next((c for c in confirmations if c.get("request_id") == request_id), None)
    if target_cfm is None:
        raise ValueError("未找到对应的确认请求")

    kind = str(target_cfm.get("kind") or "delete_nodes").strip() or "delete_nodes"
    run_cfg = state.get("run_config") if isinstance(state.get("run_config"), dict) else {}
    req_uid = str(target_cfm.get("requester_user_id") or run_cfg.get("requester_user_id") or "").strip() or None
    clean_actor = str(actor_user_id or "").strip() or None

    # Private library & personal MCP confirmations strictly belong to their requester
    if kind == "mcp_tool_call":
        return await _execute_confirmed_mcp_tool_call(
            db=db,
            locked_run=locked_run,
            state=state,
            confirmations=confirmations,
            target_cfm=target_cfm,
            request_id=request_id,
            approve=approve,
            clean_actor=clean_actor,
            req_uid=req_uid,
            is_pg=is_pg,
        )

    if kind in ("delete_assets", "delete_templates") and clean_actor and req_uid and clean_actor != req_uid:
        raise PermissionError("仅该删除请求的发起人本人可处理此确认卡片")

    if target_cfm.get("status") != "pending":
        cur_summary = summarize_changeset(list(state.get("changeset") or []))
        saved_deleted_ids = list(
            target_cfm.get("deleted_ids")
            if target_cfm.get("deleted_ids") is not None
            else (target_cfm.get("deleted_node_ids") or [])
        )
        saved_deleted_count = int(
            target_cfm.get("deleted_count") if target_cfm.get("deleted_count") is not None else len(saved_deleted_ids)
        )
        return {
            "request_id": request_id,
            "kind": kind,
            "approved": target_cfm.get("status") == "approved",
            "deleted_count": saved_deleted_count,
            "deleted_ids": saved_deleted_ids,
            "deleted_node_ids": list(target_cfm.get("deleted_node_ids") or []),
            "titles": list(target_cfm.get("titles") or []),
            "changeset_summary": cur_summary,
        }

    deleted_ids: list[str] = []
    deleted_node_ids: list[str] = []
    deleted_edge_ids: list[str] = []
    updated_groups: list[CanvasNode] = []
    deleted_asset_ids_by_space: dict[str, list[str]] = {}
    deleted_template_ids_by_space: dict[str, list[str]] = {}
    emit_canvas_cards_updated: list[dict[str, Any]] | None = None
    emit_folder_cards_updated: tuple[str, list[dict[str, Any]], list[str]] | None = None

    changeset: list[dict[str, Any]] = list(state.get("changeset") or [])
    initial_changeset_len = len(changeset)

    # Pre-validate permissions BEFORE mutating `target_cfm["status"]` (never silently destroy `pending`!)
    locked_canvas: Canvas | None = None
    locked_folder: CanvasFolder | None = None
    target_assets: list[Asset] = []
    target_templates: list[WorkflowTemplate] = []

    if kind == "delete_character_cards" and approve:
        card_scope = str(target_cfm.get("scope") or "canvas").strip().lower()
        target_folder_id = str(target_cfm.get("folder_id") or "").strip() or None
        c_stmt = select(Canvas).where(Canvas.id == locked_run.canvas_id).execution_options(populate_existing=True)
        if is_pg:
            c_stmt = c_stmt.with_for_update()
        locked_canvas = await db.scalar(c_stmt)
        if card_scope == "folder" and target_folder_id:
            f_stmt = (
                select(CanvasFolder)
                .where(CanvasFolder.id == target_folder_id)
                .execution_options(populate_existing=True)
            )
            if is_pg:
                f_stmt = f_stmt.with_for_update()
            locked_folder = await db.scalar(f_stmt)
            if locked_folder is not None and clean_actor:
                can_edit_fld, _ = await resolve_folder_access(db, locked_folder, clean_actor)
                if not can_edit_fld:
                    raise PermissionError("无权编辑或删除项目级角色卡")

    elif kind == "delete_assets" and approve:
        eff_actor = clean_actor or req_uid
        if not eff_actor:
            raise PermissionError("缺少有效的操作用户身份，无法删除素材")
        raw_aids = sorted(
            {str(aid).strip() for aid in list(target_cfm.get("asset_ids") or []) if str(aid or "").strip()}
        )
        if raw_aids:
            a_stmt = (
                select(Asset)
                .where(Asset.id.in_(raw_aids))
                .order_by(Asset.id.asc())
                .execution_options(populate_existing=True)
            )
            if is_pg:
                a_stmt = a_stmt.with_for_update()
            target_assets = list((await db.scalars(a_stmt)).all())
            canvas_cache: dict[str, Canvas | None] = {}
            for ast in target_assets:
                if not await is_asset_owner(db, ast, dict(ast.meta or {}), eff_actor, canvas_cache=canvas_cache):
                    raise PermissionError("无权删除他人创建的素材")

    elif kind == "delete_templates" and approve:
        eff_actor = clean_actor or req_uid
        if not eff_actor:
            raise PermissionError("缺少有效的操作用户身份，无法删除模板")
        raw_tids = sorted(
            {str(tid).strip() for tid in list(target_cfm.get("template_ids") or []) if str(tid or "").strip()}
        )
        if raw_tids:
            t_stmt = (
                select(WorkflowTemplate)
                .where(WorkflowTemplate.id.in_(raw_tids))
                .order_by(WorkflowTemplate.id.asc())
                .execution_options(populate_existing=True)
            )
            if is_pg:
                t_stmt = t_stmt.with_for_update()
            target_templates = list((await db.scalars(t_stmt)).all())
            accessible_tids_del = await get_user_team_ids(db, eff_actor)
            for tpl in target_templates:
                if not can_modify_template(tpl, eff_actor, accessible_team_ids=accessible_tids_del):
                    detail = "系统预置模板不可删除" if tpl.space_type == "public" else "仅模板创建者本人可删除"
                    raise PermissionError(detail)

    if approve:
        if kind == "delete_assets":
            raw_del_scope = str(target_cfm.get("delete_scope") or "library").strip().lower()
            eff_del_scope: Literal["library", "history"] = "history" if raw_del_scope == "history" else "library"
            # Preserve requested order while applying already-locked Asset rows
            by_aid = {a.id: a for a in target_assets}
            for aid in list(target_cfm.get("asset_ids") or []):
                ast = by_aid.get(str(aid))
                if ast is None:
                    continue
                cur_meta = dict(ast.meta or {})
                if eff_del_scope == "library" and cur_meta.get("deleted_from_library"):
                    continue
                if eff_del_scope == "history" and cur_meta.get("deleted_from_history"):
                    continue
                before_meta = soft_delete_asset_in_place(ast, scope=eff_del_scope)
                ast.updated_at = datetime.now(UTC)
                await db.flush()
                changeset.append(
                    {
                        "entry_id": new_changeset_entry_id(),
                        "kind": "delete_asset",
                        "asset_id": ast.id,
                        "delete_scope": eff_del_scope,
                        "before_meta": before_meta,
                        "after_updated_at": ast.updated_at.isoformat() if ast.updated_at else "",
                    }
                )
                deleted_ids.append(ast.id)
                ast_sp = "team" if str(before_meta.get("space_type") or "personal") == "team" else "personal"
                deleted_asset_ids_by_space.setdefault(ast_sp, []).append(ast.id)

        elif kind == "delete_character_cards":
            card_scope = str(target_cfm.get("scope") or "canvas").strip().lower()
            del_card_set = {
                str(cid).strip() for cid in list(target_cfm.get("card_ids") or []) if str(cid or "").strip()
            }
            if card_scope == "folder" and locked_folder is not None:
                f_settings = dict(locked_folder.settings or {})
                prev_cards = [
                    copy.deepcopy(dict(c)) for c in list(f_settings.get("character_cards") or []) if isinstance(c, dict)
                ]
                removed_cards = [c for c in prev_cards if str(c.get("id") or "").strip() in del_card_set]
                remaining_cards = [c for c in prev_cards if str(c.get("id") or "").strip() not in del_card_set]
                if removed_cards:
                    f_settings["character_cards"] = remaining_cards
                    locked_folder.settings = f_settings
                    locked_folder.updated_at = datetime.now(UTC)
                    flag_modified(locked_folder, "settings")
                    for rc in removed_cards:
                        rc_id = str(rc.get("id") or "").strip()
                        changeset.append(
                            {
                                "entry_id": new_changeset_entry_id(),
                                "kind": "delete_character_card",
                                "scope": "folder",
                                "folder_id": locked_folder.id,
                                "card_id": rc_id,
                                "before_card": copy.deepcopy(rc),
                                "before_cards": prev_cards,
                            }
                        )
                        if rc_id:
                            deleted_ids.append(rc_id)
                    sibling_cids = list(
                        (await db.scalars(select(Canvas.id).where(Canvas.folder_id == locked_folder.id))).all()
                    )
                    emit_folder_cards_updated = (
                        locked_folder.id,
                        remaining_cards,
                        sibling_cids,
                    )
            elif card_scope != "folder" and locked_canvas is not None:
                c_settings = dict(locked_canvas.settings or {})
                prev_cards = [
                    copy.deepcopy(dict(c)) for c in list(c_settings.get("character_cards") or []) if isinstance(c, dict)
                ]
                removed_cards = [c for c in prev_cards if str(c.get("id") or "").strip() in del_card_set]
                remaining_cards = [c for c in prev_cards if str(c.get("id") or "").strip() not in del_card_set]
                if removed_cards:
                    c_settings["character_cards"] = remaining_cards
                    locked_canvas.settings = c_settings
                    flag_modified(locked_canvas, "settings")
                    for rc in removed_cards:
                        rc_id = str(rc.get("id") or "").strip()
                        changeset.append(
                            {
                                "entry_id": new_changeset_entry_id(),
                                "kind": "delete_character_card",
                                "scope": "canvas",
                                "folder_id": None,
                                "card_id": rc_id,
                                "before_card": copy.deepcopy(rc),
                                "before_cards": prev_cards,
                            }
                        )
                        if rc_id:
                            deleted_ids.append(rc_id)
                    emit_canvas_cards_updated = remaining_cards

        elif kind == "delete_templates":
            by_tid = {t.id: t for t in target_templates}
            for tid in list(target_cfm.get("template_ids") or []):
                tpl = by_tid.get(str(tid))
                if tpl is None:
                    continue
                before_tpl = {
                    "id": tpl.id,
                    "user_id": tpl.user_id,
                    "space_type": tpl.space_type,
                    "name": tpl.name,
                    "description": tpl.description,
                    "cover_url": tpl.cover_url,
                    "graph_data": copy.deepcopy(dict(tpl.graph_data or {})),
                }
                changeset.append(
                    {
                        "entry_id": new_changeset_entry_id(),
                        "kind": "delete_template",
                        "template_id": tpl.id,
                        "before_template": before_tpl,
                    }
                )
                deleted_ids.append(tpl.id)
                tpl_sp = "team" if tpl.space_type == "team" else "personal"
                deleted_template_ids_by_space.setdefault(tpl_sp, []).append(tpl.id)
                await db.delete(tpl)

        else:
            # Default: `delete_nodes`
            all_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(CanvasNode.canvas_id == locked_run.canvas_id)
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            all_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge)
                        .where(CanvasEdge.canvas_id == locked_run.canvas_id)
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            by_id = {n.id: n for n in all_nodes}
            del_set = set(list(target_cfm.get("node_ids") or []))
            recorded_grp_before: set[str] = set()

            ordered_del_nids = sorted(
                list(target_cfm.get("node_ids") or []),
                key=lambda nid: 0 if (nid in by_id and is_group_node(by_id[nid])) else 1,
            )
            for nid in ordered_del_nids:
                nd = by_id.get(nid)
                if nd is None:
                    continue
                if dict(nd.config or {}).get("locked"):
                    continue
                if nd.status in ("generating", "queued") or await _ops_facade.is_node_locked(nd.id):
                    continue
                attached = [e for e in all_edges if e.source_node_id == nd.id or e.target_node_id == nd.id]
                changeset.append(
                    {
                        "entry_id": new_changeset_entry_id(),
                        "kind": "delete_group" if is_group_node(nd) else "delete_node",
                        "node_id": nd.id,
                        "title": nd.title,
                        "before": _node_snapshot(nd),
                        "before_edges": [_edge_snapshot(e) for e in attached],
                    }
                )
                for e in attached:
                    if e.id not in deleted_edge_ids:
                        deleted_edge_ids.append(e.id)
                        await db.delete(e)
                for g in all_nodes:
                    if is_group_node(g) and g.id not in del_set:
                        gcfg = dict(g.config or {})
                        mids = list(gcfg.get("member_node_ids") or [])
                        if nd.id in mids:
                            if g.id not in recorded_grp_before:
                                recorded_grp_before.add(g.id)
                                changeset.append(
                                    {
                                        "entry_id": new_changeset_entry_id(),
                                        "kind": "update_group",
                                        "node_id": g.id,
                                        "title": g.title,
                                        "before": _node_snapshot(g),
                                    }
                                )
                            gcfg["member_node_ids"] = [m for m in mids if m != nd.id]
                            g.config = gcfg
                            flag_modified(g, "config")
                            if g not in updated_groups:
                                updated_groups.append(g)
                deleted_node_ids.append(nd.id)
                by_id.pop(nd.id, None)
                await db.delete(nd)

            for g in updated_groups:
                _recompute_group_bounds(g, by_id, push_apart=False)
            deleted_ids = list(deleted_node_ids)

        target_cfm["status"] = "approved"
        target_cfm["deleted_ids"] = deleted_ids
        target_cfm["deleted_count"] = len(deleted_ids)
        target_cfm["deleted_node_ids"] = deleted_node_ids
        state["changeset"] = changeset
    else:
        target_cfm["status"] = "rejected"
        target_cfm["deleted_ids"] = []
        target_cfm["deleted_count"] = 0
        target_cfm["deleted_node_ids"] = []

    new_summary = summarize_changeset(list(state.get("changeset") or []))

    # Update assistant message metadata (folded_action_log for next-turn context + changeset_summary for Undo!)
    if locked_run.thread_id:
        kind_label = {
            "delete_assets": "素材",
            "delete_character_cards": "角色卡",
            "delete_templates": "工作流模板",
            "delete_nodes": "画布节点",
        }.get(kind, "目标")
        cfm_titles = [str(t).strip() for t in list(target_cfm.get("titles") or []) if str(t or "").strip()]
        titles_preview = "、".join(cfm_titles[:4]) + (f" 等 {len(cfm_titles)} 项" if len(cfm_titles) > 4 else "")
        target_desc = f"{kind_label}「{titles_preview}」" if titles_preview else kind_label
        if approve:
            cfm_log_entry = f"用户已确认删除{target_desc}（实际删除 {len(deleted_ids)} 项）"
        else:
            cfm_log_entry = f"用户已取消删除{target_desc}（目标未删除）"

        has_still_pending = any(isinstance(c, dict) and c.get("status") == "pending" for c in confirmations)
        assistant_msgs = list(
            (
                await db.scalars(
                    select(Message)
                    .where(
                        Message.thread_id == locked_run.thread_id,
                        Message.sender_role == "assistant",
                    )
                    .order_by(Message.created_at.desc())
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        for am in assistant_msgs:
            mmeta = dict(am.metadata_json or {})
            if mmeta.get("run_id") == locked_run.id:
                if approve and len(changeset) > initial_changeset_len:
                    mmeta["changeset_summary"] = new_summary
                existing_log = str(mmeta.get("folded_action_log") or "").strip()
                if not existing_log:
                    next_log = cfm_log_entry
                elif (
                    not has_still_pending
                    and existing_log.startswith("已执行：")
                    and "发起删除" in existing_log
                    and "；" not in existing_log
                    and " · " not in existing_log
                    and "、" not in existing_log
                ):
                    next_log = cfm_log_entry
                elif cfm_log_entry not in existing_log:
                    next_log = f"{existing_log}；{cfm_log_entry}"
                else:
                    next_log = existing_log
                mmeta["folded_action_log"] = next_log
                am.metadata_json = mmeta
                flag_modified(am, "metadata_json")
                break

    state["pending_confirmations"] = confirmations
    locked_run.state = state
    flag_modified(locked_run, "state")
    await db.commit()

    # Update post-commit timestamps on any group changeset entries added above
    if updated_groups and approve:
        changeset_after = list((locked_run.state or {}).get("changeset") or [])
        grp_map = {g.id: g for g in updated_groups}
        changed_ts = False
        for entry in reversed(changeset_after):
            gid = str(entry.get("node_id") or "")
            if entry.get("kind") == "update_group" and gid in grp_map and not entry.get("after_updated_at"):
                g = grp_map[gid]
                entry["after_updated_at"] = g.updated_at.isoformat() if g.updated_at else ""
                entry["after_version"] = int(g.version or 1)
                changed_ts = True
        if changed_ts:
            st2 = dict(locked_run.state or {})
            st2["changeset"] = changeset_after
            locked_run.state = st2
            flag_modified(locked_run, "state")
            await db.commit()

    if deleted_node_ids or deleted_edge_ids:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.remove",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "actor": "agent",
                    "run_id": locked_run.id,
                    "node_ids": deleted_node_ids,
                    "edge_ids": deleted_edge_ids,
                },
            ),
        )
    if updated_groups:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.patch",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "actor": "agent",
                    "run_id": locked_run.id,
                    "nodes": [serialize_node_for_sse(g) for g in updated_groups],
                    "edges": [],
                },
            ),
        )
    ev_req_uid_cfm = clean_actor or req_uid
    for sp, sp_ids in deleted_asset_ids_by_space.items():
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="library.assets.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "action": "delete",
                    "asset_ids": sp_ids,
                    "space_type": sp,
                    "requester_user_id": ev_req_uid_cfm,
                },
            ),
        )
    for sp, sp_ids in deleted_template_ids_by_space.items():
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="library.templates.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "action": "delete",
                    "template_ids": sp_ids,
                    "space_type": sp,
                    "requester_user_id": ev_req_uid_cfm,
                },
            ),
        )
    if emit_canvas_cards_updated is not None:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.character_cards.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={"scope": "canvas", "items": emit_canvas_cards_updated},
            ),
        )
    if emit_folder_cards_updated is not None:
        fld_id_ev, rem_cards_ev, sib_cids_ev = emit_folder_cards_updated
        for target_cid in list(dict.fromkeys([locked_run.canvas_id, *sib_cids_ev])):
            await _safe_publish(
                target_cid,
                CanvasEvent(
                    type="canvas.character_cards.updated",
                    canvas_id=target_cid,
                    run_id=locked_run.id,
                    thread_id=(locked_run.thread_id if target_cid == locked_run.canvas_id else None),
                    data={"scope": "folder", "folder_id": fld_id_ev, "items": rem_cards_ev},
                ),
            )

    titles_out = list(target_cfm.get("titles") or [])
    await _safe_publish(
        locked_run.canvas_id,
        CanvasEvent(
            type="agent.confirm.resolved",
            canvas_id=locked_run.canvas_id,
            run_id=locked_run.id,
            thread_id=locked_run.thread_id,
            data={
                "run_id": locked_run.id,
                "thread_id": locked_run.thread_id,
                "request_id": request_id,
                "kind": kind,
                "requester_user_id": req_uid,
                "approved": approve,
                "deleted_count": len(deleted_ids),
                "deleted_ids": deleted_ids,
                "deleted_node_ids": deleted_node_ids,
                "titles": titles_out,
                "changeset_summary": new_summary,
            },
        ),
    )
    return {
        "request_id": request_id,
        "kind": kind,
        "approved": approve,
        "deleted_count": len(deleted_ids),
        "deleted_ids": deleted_ids,
        "deleted_node_ids": deleted_node_ids,
        "titles": titles_out,
        "changeset_summary": new_summary,
    }


async def _commit_revert(db: AsyncSession, run: AgentRun, *, mark_reverted: bool, cancelled: bool) -> None:
    if mark_reverted and run.thread_id:
        messages = await db.scalars(
            select(Message)
            .where(
                Message.thread_id == run.thread_id,
                Message.sender_role.in_(("assistant", "system_stopped")),
                Message.metadata_json["run_id"].as_string() == run.id,
            )
            .order_by(Message.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        for message in messages:
            message.metadata_json = {
                **message.metadata_json,
                "reverted": True,
                "revert_summary": (run.state or {}).get("revert_summary"),
            }
    cost = await sync_cancelled_run(db, run) if cancelled else None
    await db.commit()
    await flush_pending_user_revocations(db)
    if cost is not None:
        await _safe_publish(
            run.canvas_id,
            CanvasEvent(type="run.cost", canvas_id=run.canvas_id, run_id=run.id, thread_id=run.thread_id, data=cost),
        )


async def revert_run_changeset(
    *,
    db: AsyncSession,
    run: AgentRun,
    actor_user_id: str | None = None,
) -> dict[str, Any]:
    """Conflict-aware lossless revert of an AgentRun's changeset under row lock & emit `run.reverted`."""
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    await begin_sqlite_canvas_write(db, run.canvas_id)
    stmt = select(AgentRun).where(AgentRun.id == run.id).execution_options(populate_existing=True)
    if is_pg:
        stmt = stmt.with_for_update()
    locked_run = (await db.scalar(stmt)) or run

    if locked_run.status in ("planning", "running", "waiting_generation", "waiting_approval"):
        raise RuntimeError("当前任务仍在运行或等待确认中，请先点击停止后再撤销")

    state = dict(locked_run.state or {})
    if state.get("reverted"):
        # A retry may be the client's first acknowledgement. No extra undo
        # took place, but return the original outcome, including any conflicts.
        return {
            "run_id": locked_run.id,
            "reverted": 0,
            "skipped": [],
            "finished": True,
            "revert_summary": state.get("revert_summary"),
        }

    run_cfg_rev = state.get("run_config") if isinstance(state.get("run_config"), dict) else {}
    run_uid_rev = str(run_cfg_rev.get("requester_user_id") or state.get("requester_user_id") or "").strip()
    clean_actor = str(actor_user_id or "").strip() or None
    is_foreign_actor = bool(clean_actor and run_uid_rev and clean_actor != run_uid_rev)

    pending_confirmations_pre: list[dict[str, Any]] = list(state.get("pending_confirmations") or [])
    now_rev = datetime.now(UTC)
    for cfm_pre in pending_confirmations_pre:
        if not isinstance(cfm_pre, dict) or cfm_pre.get("status") != "executing":
            continue
        cfm_pre_kind = str(cfm_pre.get("kind") or "delete_nodes").strip() or "delete_nodes"
        cfm_pre_uid = str(cfm_pre.get("requester_user_id") or run_uid_rev or "").strip() or None
        if (
            cfm_pre_kind in ("delete_assets", "delete_templates", "mcp_tool_call")
            and clean_actor
            and cfm_pre_uid
            and clean_actor != cfm_pre_uid
        ):
            continue
        if not is_mcp_confirm_executing_stale(cfm_pre, now=now_rev):
            raise RuntimeError("当前有外部连接器写入正在执行中，请等待其完成后再撤销")

    # Only the executing worker has the token to release a node lock.
    # Pending tasks hold no lock, and the same node may already have a new owner.
    lingering_tasks = list(
        (
            await db.scalars(
                select(TaskItem)
                .where(
                    TaskItem.run_id == locked_run.id,
                    TaskItem.status.in_(("pending", "ready", "running")),
                )
                .order_by(TaskItem.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    cancelled_task_notifications: list[tuple[str, str | None]] = []
    lingering_node_ids: set[str] = set()
    if lingering_tasks:
        queue_cancellation(db, "run", locked_run.id)
        for lt in lingering_tasks:
            lt.status = "cancelled"
            lt.progress = 0
            lt.error_message = "任务已随撤销取消"
            queue_cancellation(db, "task", lt.id)
            cancelled_task_notifications.append((lt.id, lt.target_node_id))
            if lt.target_node_id:
                lingering_node_ids.add(lt.target_node_id)

    # Cancel any still-pending (or stale `executing`) HITL confirmation cards so zombie cards never linger after revert
    pending_confirmations: list[dict[str, Any]] = list(state.get("pending_confirmations") or [])
    cancelled_confirmations: list[dict[str, Any]] = []
    for cfm in pending_confirmations:
        if isinstance(cfm, dict) and (
            cfm.get("status") == "pending"
            or (cfm.get("status") == "executing" and is_mcp_confirm_executing_stale(cfm, now=now_rev))
        ):
            cfm_kind = str(cfm.get("kind") or "delete_nodes").strip() or "delete_nodes"
            cfm_req_uid = str(cfm.get("requester_user_id") or run_uid_rev or "").strip() or None
            if (
                cfm_kind in ("delete_assets", "delete_templates", "mcp_tool_call")
                and clean_actor
                and cfm_req_uid
                and clean_actor != cfm_req_uid
            ):
                continue
            cfm["status"] = "cancelled"
            cfm.pop("executing_started_at", None)
            cancelled_confirmations.append(
                {
                    "request_id": str(cfm.get("request_id") or ""),
                    "kind": cfm_kind,
                    "requester_user_id": cfm_req_uid,
                    "titles": list(cfm.get("titles") or []),
                }
            )
    has_remaining_pending_confirmations = any(
        isinstance(c, dict) and c.get("status") in ("pending", "executing") for c in pending_confirmations
    )
    if cancelled_confirmations:
        state["pending_confirmations"] = pending_confirmations

    changeset: list[dict[str, Any]] = list(state.get("changeset") or [])
    if not changeset:
        if cancelled_confirmations or lingering_tasks:
            reset_empty_nodes: list[CanvasNode] = []
            if lingering_node_ids:
                lingering_nodes = list(
                    (
                        await db.scalars(
                            select(CanvasNode)
                            .where(
                                CanvasNode.canvas_id == locked_run.canvas_id,
                                CanvasNode.id.in_(list(lingering_node_ids)),
                            )
                            .order_by(CanvasNode.id)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                claimed = await claimed_nodes(db, [node.id for node in lingering_nodes], locked_run.id)
                for lnd in lingering_nodes:
                    if lnd.id not in claimed and lnd.status in ("generating", "queued", "planning", "needs_review"):
                        lnd.status = _reset_cancelled_node_status(lnd)
                        reset_empty_nodes.append(lnd)
            mark_empty_reverted = not has_remaining_pending_confirmations
            if mark_empty_reverted:
                state["reverted"] = True
            locked_run.state = state
            flag_modified(locked_run, "state")
            await _commit_revert(db, locked_run, mark_reverted=mark_empty_reverted, cancelled=bool(lingering_tasks))
            for rnd in reset_empty_nodes:
                await _safe_publish(
                    locked_run.canvas_id,
                    CanvasEvent(
                        type="node.status",
                        canvas_id=locked_run.canvas_id,
                        run_id=locked_run.id,
                        node_id=rnd.id,
                        data={"status": rnd.status, "progress": 0, "message": "任务已随撤销取消"},
                    ),
                )
            for ctid, cnid in cancelled_task_notifications:
                await _safe_publish(
                    locked_run.canvas_id,
                    CanvasEvent(
                        type="task.item.updated",
                        canvas_id=locked_run.canvas_id,
                        run_id=locked_run.id,
                        node_id=cnid,
                        data={"task_id": ctid, "status": "cancelled", "progress": 0},
                    ),
                )
            for c_cfm in cancelled_confirmations:
                if c_cfm["request_id"]:
                    await _safe_publish(
                        locked_run.canvas_id,
                        CanvasEvent(
                            type="agent.confirm.resolved",
                            canvas_id=locked_run.canvas_id,
                            run_id=locked_run.id,
                            thread_id=locked_run.thread_id,
                            data={
                                "run_id": locked_run.id,
                                "thread_id": locked_run.thread_id,
                                "request_id": c_cfm["request_id"],
                                "kind": c_cfm["kind"],
                                "requester_user_id": c_cfm.get("requester_user_id"),
                                "approved": False,
                                "cancelled": True,
                                "deleted_count": 0,
                                "deleted_ids": [],
                                "deleted_node_ids": [],
                                "titles": c_cfm["titles"],
                            },
                        ),
                    )
        return {"run_id": locked_run.id, "reverted": 0, "skipped": []}

    await begin_sqlite_canvas_write(db, locked_run.canvas_id)
    canvas_stmt = select(Canvas).where(Canvas.id == locked_run.canvas_id).execution_options(populate_existing=True)
    canvas_stmt = canvas_stmt.with_for_update()
    canvas = await db.scalar(canvas_stmt)

    # Maintain canonical PG lock order (`AgentRun -> Canvas -> CanvasFolder -> User -> Asset/WorkflowTemplate`)
    if is_pg:
        lock_folder_ids = sorted(
            {
                str(e.get("folder_id") or "").strip()
                for e in changeset
                if e.get("scope") == "folder" and str(e.get("folder_id") or "").strip()
            }
        )
        if lock_folder_ids:
            (
                await db.scalars(
                    select(CanvasFolder)
                    .where(CanvasFolder.id.in_(lock_folder_ids))
                    .order_by(CanvasFolder.id.asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        if not is_foreign_actor:
            lock_user_ids = sorted(
                {
                    uid_cand
                    for e in changeset
                    for uid_cand in (
                        str(e.get("user_id") or "").strip(),
                        str((e.get("before_meta") or {}).get("user_id") or "").strip()
                        if isinstance(e.get("before_meta"), dict)
                        else "",
                        run_uid_rev if (e.get("kind") == "manage_asset_folder" or e.get("created_folder")) else "",
                    )
                    if uid_cand
                }
            )
            if lock_user_ids:
                (
                    await db.scalars(
                        select(User)
                        .where(User.id.in_(lock_user_ids))
                        .order_by(User.id.asc())
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).all()

    reverted_entry_ids_list: list[str] = list(
        dict.fromkeys(str(x).strip() for x in list(state.get("reverted_entry_ids") or []) if str(x or "").strip())
    )
    already_reverted_ids: set[str] = set(reverted_entry_ids_list)

    conflicts = await find_conflicts(db, locked_run, changeset, already_reverted_ids, lingering_node_ids)
    batch = RevertBatch(
        db=db,
        run=locked_run,
        canvas=canvas,
        actor=clean_actor,
        owner=run_uid_rev,
        foreign_actor=is_foreign_actor,
        is_pg=is_pg,
        conflicts=conflicts,
        entry_ids=reverted_entry_ids_list,
        done=already_reverted_ids,
    )
    for orig_idx, entry in reversed(list(enumerate(changeset))):
        key = entry_key(orig_idx, entry)
        if key in batch.done:
            continue
        before_count = batch.reverted_count
        kind = str(entry.get("kind") or "")
        if kind in (
            "create_node",
            "create_group",
            "update_node",
            "move_node",
            "set_version",
            "node_flag",
            "update_group",
        ):
            await undo_node(batch, kind, entry, key)
        elif kind == "generate":
            await undo_generation(batch, kind, entry)
        elif kind in ("delete_node", "delete_group"):
            await restore_deleted(batch, kind, entry)
        elif kind in ("create_edge", "delete_edge", "update_edge"):
            await undo_edge(batch, kind, entry)
        elif kind == "layout":
            await undo_layout(batch, kind, entry)
        elif kind in ("rename_canvas", "comment", "upsert_production_bible"):
            await undo_settings(batch, kind, entry)
        elif kind in ("save_template", "update_template", "delete_template"):
            await undo_template(batch, kind, entry)
        elif kind in ("create_asset", "update_asset", "delete_asset"):
            await undo_asset(batch, kind, entry)
        elif kind == "manage_asset_folder":
            await undo_asset_folder(batch, kind, entry)
        elif kind in ("upsert_character_card", "delete_character_card"):
            await undo_cards(batch, kind, entry)
        if batch.reverted_count > before_count:
            batch.mark(key)

    should_mark_reverted = not batch.has_actor_skipped and not has_remaining_pending_confirmations
    if batch.reverted_ids_changed:
        state["reverted_entry_ids"] = reverted_entry_ids_list
    if should_mark_reverted:
        state["reverted"] = True
        state["revert_summary"] = {
            "restored": len(reverted_entry_ids_list),
            "skipped": len(batch.skipped),
            "retained": [
                {k: str(item.get(k) or "")[:200] for k in ("node_id", "title", "reason")} for item in batch.skipped[:20]
            ],
        }
    if should_mark_reverted or batch.reverted_ids_changed or cancelled_confirmations:
        locked_run.state = state
        flag_modified(locked_run, "state")

    from app.agents.character_cards import merge_production_bible

    sibling_cids_by_folder: dict[str, list[str]] = {}
    sibling_settings_by_cid: dict[str, dict[str, Any]] = {}
    for fld_id in set(batch.reverted_folder_cards.keys()) | set(batch.reverted_folder_bibles.keys()):
        sib_rows = list((await db.execute(select(Canvas.id, Canvas.settings).where(Canvas.folder_id == fld_id))).all())
        sibling_cids_by_folder[fld_id] = [str(r[0]) for r in sib_rows if r[0]]
        for r_cid, r_set in sib_rows:
            if r_cid:
                sibling_settings_by_cid[str(r_cid)] = dict(r_set) if isinstance(r_set, dict) else {}

    effective_pb_events: dict[str, tuple[dict[str, Any] | None, str | None]] = {}
    if batch.has_reverted_bible or batch.reverted_folder_bibles:
        cur_canvas_folder_pb: Any = None
        if canvas is not None and canvas.folder_id:
            if canvas.folder_id in batch.reverted_folder_bibles:
                cur_canvas_folder_pb = batch.reverted_folder_bibles[canvas.folder_id]
            else:
                fld_for_rev = await db.get(CanvasFolder, canvas.folder_id)
                if fld_for_rev is not None and isinstance(fld_for_rev.settings, dict):
                    cur_canvas_folder_pb = fld_for_rev.settings.get("production_bible")

        if batch.has_reverted_bible and locked_run.canvas_id:
            eff_main_pb = merge_production_bible(cur_canvas_folder_pb, batch.reverted_bible_val)
            main_fld_id = (
                canvas.folder_id if (canvas is not None and canvas.folder_id in batch.reverted_folder_bibles) else None
            )
            effective_pb_events[locked_run.canvas_id] = (eff_main_pb, main_fld_id)

        cur_main_canvas_pb = (
            batch.reverted_bible_val
            if batch.has_reverted_bible
            else ((canvas.settings or {}).get("production_bible") if canvas is not None else None)
        )
        for fld_id, f_bible in batch.reverted_folder_bibles.items():
            main_cid_for_fld = (
                [locked_run.canvas_id]
                if (locked_run.canvas_id and canvas is not None and canvas.folder_id == fld_id)
                else []
            )
            targets = list(dict.fromkeys([*main_cid_for_fld, *sibling_cids_by_folder.get(fld_id, [])]))
            for target_cid in targets:
                if not target_cid:
                    continue
                if target_cid == locked_run.canvas_id:
                    eff_c_pb = cur_main_canvas_pb
                    eff_f_pb = (
                        f_bible if (canvas is None or canvas.folder_id in (None, fld_id)) else cur_canvas_folder_pb
                    )
                else:
                    eff_c_pb = sibling_settings_by_cid.get(target_cid, {}).get("production_bible")
                    eff_f_pb = f_bible
                effective_pb_events[target_cid] = (
                    merge_production_bible(eff_f_pb, eff_c_pb),
                    fld_id,
                )

    await _commit_revert(db, locked_run, mark_reverted=should_mark_reverted, cancelled=bool(lingering_tasks))

    if batch.pending_storage_deletes:
        try:
            storage = get_storage_provider()
        except Exception:
            storage = None
        if storage is not None:
            # Pass 1: Run all DB reference-check SELECTs first, then release read-only tx BEFORE storage.delete I/O
            remaining_canvas_nodes = list(
                (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == locked_run.canvas_id))).all()
            )
            referenced_keys: set[str] = set()
            for r_nd in remaining_canvas_nodes:
                r_out = dict(r_nd.output or {})
                if r_out.get("object_key"):
                    referenced_keys.add(str(r_out["object_key"]))
                if r_out.get("thumbnail_url"):
                    th_k = extract_storage_object_key(str(r_out["thumbnail_url"]), storage=storage)
                    if th_k:
                        referenced_keys.add(th_k)
                for r_ver in list(r_out.get("versions") or []):
                    if isinstance(r_ver, dict):
                        if r_ver.get("object_key"):
                            referenced_keys.add(str(r_ver["object_key"]))
                        if r_ver.get("thumbnail_url"):
                            th_vk = extract_storage_object_key(str(r_ver["thumbnail_url"]), storage=storage)
                            if th_vk:
                                referenced_keys.add(th_vk)

            safe_delete_keys: list[str] = []
            for del_key in dict.fromkeys(batch.pending_storage_deletes):
                norm_del_key = extract_storage_object_key(object_key=del_key, storage=storage) or del_key
                if del_key in referenced_keys or norm_del_key in referenced_keys:
                    continue
                other_ast = await db.scalar(select(Asset.id).where(Asset.object_key == del_key).limit(1))
                if other_ast is not None:
                    continue
                encoded_del_key = quote(norm_del_key, safe="/")
                thumb_cond = (
                    or_(
                        Asset.thumbnail_url.contains(norm_del_key),
                        Asset.thumbnail_url.contains(encoded_del_key),
                    )
                    if encoded_del_key != norm_del_key
                    else Asset.thumbnail_url.contains(norm_del_key)
                )
                thumb_candidates = list(
                    (
                        await db.scalars(
                            select(Asset.thumbnail_url).where(
                                Asset.thumbnail_url.is_not(None),
                                thumb_cond,
                            )
                        )
                    ).all()
                )
                if any(
                    extract_storage_object_key(str(cand_url), storage=storage) in (del_key, norm_del_key)
                    for cand_url in thumb_candidates
                    if cand_url
                ):
                    continue
                safe_delete_keys.append(del_key)

            await release_readonly_tx(db)

            # Pass 2: Execute external object-storage deletes outside any DB transaction
            for del_key in safe_delete_keys:
                try:
                    await storage.delete(del_key)
                except Exception:
                    pass

    for ctid, cnid in cancelled_task_notifications:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="task.item.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=cnid,
                data={"task_id": ctid, "status": "cancelled", "progress": 0},
            ),
        )

    for c_cfm in cancelled_confirmations:
        if c_cfm["request_id"]:
            await _safe_publish(
                locked_run.canvas_id,
                CanvasEvent(
                    type="agent.confirm.resolved",
                    canvas_id=locked_run.canvas_id,
                    run_id=locked_run.id,
                    thread_id=locked_run.thread_id,
                    data={
                        "run_id": locked_run.id,
                        "thread_id": locked_run.thread_id,
                        "request_id": c_cfm["request_id"],
                        "kind": c_cfm["kind"],
                        "requester_user_id": c_cfm.get("requester_user_id"),
                        "approved": False,
                        "cancelled": True,
                        "deleted_count": 0,
                        "deleted_ids": [],
                        "deleted_node_ids": [],
                        "titles": c_cfm["titles"],
                    },
                ),
            )

    ev_req_uid_rev = clean_actor or run_uid_rev or None
    if batch.reverted_library_assets:
        for ev_asset_space in sorted(batch.reverted_asset_spaces or {"personal"}):
            await _safe_publish(
                locked_run.canvas_id,
                CanvasEvent(
                    type="library.assets.updated",
                    canvas_id=locked_run.canvas_id,
                    run_id=locked_run.id,
                    thread_id=locked_run.thread_id,
                    data={
                        "action": "revert",
                        "space_type": ev_asset_space,
                        "requester_user_id": ev_req_uid_rev,
                    },
                ),
            )

    if batch.reverted_library_templates:
        for ev_tpl_space in sorted(batch.reverted_template_spaces or {"personal"}):
            await _safe_publish(
                locked_run.canvas_id,
                CanvasEvent(
                    type="library.templates.updated",
                    canvas_id=locked_run.canvas_id,
                    run_id=locked_run.id,
                    thread_id=locked_run.thread_id,
                    data={
                        "action": "revert",
                        "space_type": ev_tpl_space,
                        "requester_user_id": ev_req_uid_rev,
                    },
                ),
            )

    if batch.reverted_comments is not None:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.comments.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={"items": batch.reverted_comments},
            ),
        )

    for target_cid, (eff_pb_val, pb_fld_id) in effective_pb_events.items():
        ev_pb_data: dict[str, Any] = {
            "production_bible": eff_pb_val,
            "settings": {"production_bible": eff_pb_val},
        }
        if pb_fld_id is not None:
            ev_pb_data["scope"] = "folder"
            ev_pb_data["folder_id"] = pb_fld_id
        await _safe_publish(
            target_cid,
            CanvasEvent(
                type="canvas.settings.updated",
                canvas_id=target_cid,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id if target_cid == locked_run.canvas_id else None,
                data=ev_pb_data,
            ),
        )

    if batch.reverted_canvas_cards is not None:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.character_cards.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={"scope": "canvas", "items": batch.reverted_canvas_cards},
            ),
        )

    for fld_id, f_cards in batch.reverted_folder_cards.items():
        main_cid_for_fld = (
            [locked_run.canvas_id]
            if (locked_run.canvas_id and canvas is not None and canvas.folder_id == fld_id)
            else []
        )
        targets = list(dict.fromkeys([*main_cid_for_fld, *sibling_cids_by_folder.get(fld_id, [])]))
        for target_cid in targets:
            if not target_cid:
                continue
            await _safe_publish(
                target_cid,
                CanvasEvent(
                    type="canvas.character_cards.updated",
                    canvas_id=target_cid,
                    run_id=locked_run.id,
                    thread_id=locked_run.thread_id if target_cid == locked_run.canvas_id else None,
                    data={"scope": "folder", "folder_id": fld_id, "items": f_cards},
                ),
            )

    if batch.upserted_nodes or batch.upserted_edges or batch.reverted_canvas_title is not None:
        patch_data: dict[str, Any] = {
            "actor": "agent",
            "run_id": locked_run.id,
            "nodes": [serialize_node_for_sse(n) for n in batch.upserted_nodes.values()],
            "edges": [serialize_edge_for_sse(e) for e in batch.upserted_edges.values()],
        }
        if batch.reverted_canvas_title is not None:
            patch_data["canvas_title"] = batch.reverted_canvas_title
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.patch",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data=patch_data,
            ),
        )
    if batch.removed_node_ids or batch.removed_edge_ids:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.remove",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "actor": "agent",
                    "run_id": locked_run.id,
                    "node_ids": batch.removed_node_ids,
                    "edge_ids": batch.removed_edge_ids,
                },
            ),
        )
    if should_mark_reverted:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="run.reverted",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "run_id": locked_run.id,
                    "thread_id": locked_run.thread_id,
                    "reverted": batch.reverted_count,
                    "skipped": batch.skipped,
                    "revert_summary": state["revert_summary"],
                },
            ),
        )
    return {
        "run_id": locked_run.id,
        "reverted": batch.reverted_count,
        "skipped": batch.skipped,
        "finished": should_mark_reverted,
        "revert_summary": state.get("revert_summary"),
    }
