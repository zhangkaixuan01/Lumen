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

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.serializers import (
    VERSIONED_MEDIA_OUTPUT_KEYS,
    _edge_snapshot,
    _node_snapshot,
    _parse_iso_utc_ts,
    _safe_int,
    _safe_publish,
    serialize_edge_for_sse,
    serialize_node_for_sse,
)
from app.agents.ops.spatial import _recompute_group_bounds
from app.api.deps import has_canvas_access, is_team_member_or_owner, resolve_folder_access
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.pricing import estimate_tokens_from_text
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.models.task import AgentRun, TaskItem
from app.models.team import Team
from app.models.thread import Message
from app.models.user import User
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.services.library_ops import (
    _sqlite_json_text_match_clause,
    can_modify_template,
    ensure_user_asset_folder,
    get_user_team_ids,
    is_asset_owner,
    is_team_asset_visible,
    normalize_template_tags,
    resolve_asset_team_id,
    soft_delete_asset_in_place,
)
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


_CANVAS_LOCK_KINDS = frozenset(
    {
        "rename_canvas",
        "comment",
        "upsert_character_card",
        "delete_character_card",
        "upsert_production_bible",
    }
)


def summarize_changeset(changeset: list[dict[str, Any]]) -> dict[str, int]:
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
    for entry in changeset:
        kind = str(entry.get("kind") or "")
        if kind == "create_node":
            counts["created"] += 1
        elif kind in (
            "update_node",
            "move_node",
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
    return counts


def _revert_character_cards_diff(
    current_cards: list[dict[str, Any]],
    entry: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    """Perform ID-scoped diff rollback when `card_id` is recorded, preserving concurrent additions.

    Returns `(updated_cards, conflicted)`. Matches strictly by `c_id == card_id` first and refuses
    to clobber or duplicate a different card (`other_id != card_id`) that currently holds the same
    name as `before_card`.
    """
    card_id = str(entry.get("card_id") or "").strip()
    if not card_id:
        return (
            [
                copy.deepcopy(dict(c))
                for c in list(entry.get("before_cards") or [])
                if isinstance(c, dict)
            ],
            False,
        )

    before_card = entry.get("before_card")
    if isinstance(before_card, dict):
        restored_card = copy.deepcopy(before_card)
        orig_name_low = (
            str(restored_card.get("name") or "").strip().lstrip("@").strip().lower()
        )
        # If a DIFFERENT card currently holds `orig_name`, treat as conflicted to avoid
        # clobbering that card or creating duplicate IDs / duplicate names.
        if orig_name_low:
            for c in current_cards:
                c_id = str(c.get("id") or "").strip()
                c_name_low = str(c.get("name") or "").strip().lstrip("@").strip().lower()
                if c_id != card_id and c_name_low == orig_name_low:
                    return ([copy.deepcopy(dict(x)) for x in current_cards], True)

        updated: list[dict[str, Any]] = []
        replaced = False
        for c in current_cards:
            c_id = str(c.get("id") or "").strip()
            if not replaced and c_id == card_id:
                updated.append(restored_card)
                replaced = True
            else:
                updated.append(copy.deepcopy(dict(c)))
        if not replaced:
            updated.append(restored_card)
        return updated, False

    # `before_card is None` -> card was newly inserted by this op; delete ONLY `card_id`!
    return (
        [
            copy.deepcopy(dict(c))
            for c in current_cards
            if str(c.get("id") or "").strip() != card_id
        ],
        False,
    )


def _asset_folder_pref_key(space_type: str, team_id: str | None = None) -> str:
    eff_space = space_type if space_type in ("personal", "team") else "personal"
    clean_tid = str(team_id or "").strip()
    if eff_space == "team" and clean_tid:
        return f"team:{clean_tid}"
    return eff_space


async def _cleanup_created_folder_if_empty(
    db: AsyncSession,
    *,
    user_id: str,
    folder_name: str,
    space_type: str,
    is_pg: bool,
    team_id: str | None = None,
) -> bool:
    """Remove `folder_name` from `User.preferences['asset_folders'][key]` when no active asset uses it."""
    clean = str(folder_name or "").strip()
    uid = str(user_id or "").strip()
    if not clean or not uid:
        return False
    eff_space = space_type if space_type in ("personal", "team") else "personal"
    clean_tid = str(team_id or "").strip() or None
    pref_key = _asset_folder_pref_key(eff_space, clean_tid)

    user_stmt = (
        select(User).where(User.id == uid).execution_options(populate_existing=True)
    )
    if is_pg:
        user_stmt = user_stmt.with_for_update()
    user = await db.scalar(user_stmt)
    if user is None:
        return False

    prefs = dict(user.preferences or {})
    by_space = dict(prefs.get("asset_folders") or {})
    target_key = pref_key
    existing_folders = list(by_space.get(target_key) or [])
    if clean not in existing_folders and target_key != eff_space:
        legacy_folders = list(by_space.get(eff_space) or [])
        if clean in legacy_folders:
            target_key = eff_space
            existing_folders = legacy_folders
    if clean not in existing_folders:
        return False

    # Check whether any non-deleted visible/owned asset still references this folder in `eff_space`
    accessible_tids = await get_user_team_ids(db, uid) if eff_space == "team" else set()
    effective_tids = (
        ({clean_tid} if clean_tid in accessible_tids else set())
        if (eff_space == "team" and clean_tid)
        else accessible_tids
    )
    canvas_cache: dict[str, Canvas | None] = {}

    stmt = select(Asset)
    if is_pg:
        stmt = stmt.where(Asset.meta.op("->>")("folder") == clean)
        if eff_space == "team":
            stmt = stmt.where(Asset.meta.op("->>")("space_type") == "team")
        else:
            stmt = stmt.where(
                or_(
                    Asset.meta.op("->>")("space_type").is_(None),
                    Asset.meta.op("->>")("space_type") == "personal",
                )
            )
    else:
        stmt = stmt.where(_sqlite_json_text_match_clause(Asset.meta, clean))
        if eff_space == "team":
            stmt = stmt.where(cast(Asset.meta, String).contains('"team"'))

    owned_canvas_ids = set(
        (await db.scalars(select(Canvas.id).where(Canvas.user_id == uid))).all()
    )
    user_meta_clause = (
        Asset.meta.op("->>")("user_id") == uid
        if is_pg
        else cast(Asset.meta, String).contains(uid)
    )
    if eff_space == "team":
        team_canvas_ids: set[str] = set()
        if effective_tids:
            team_canvas_ids = set(
                (
                    await db.scalars(
                        select(Canvas.id).where(
                            Canvas.space_type == "team",
                            Canvas.team_id.in_(effective_tids),
                        )
                    )
                ).all()
            )
        tenant_clauses: list[Any] = [user_meta_clause]
        all_cand_cids = team_canvas_ids | owned_canvas_ids
        if all_cand_cids:
            tenant_clauses.append(Asset.canvas_id.in_(all_cand_cids))
        if effective_tids:
            if is_pg:
                tenant_clauses.append(
                    Asset.meta.op("->>")("team_id").in_(list(effective_tids))
                )
            elif len(effective_tids) <= 40:
                tenant_clauses.extend(
                    cast(Asset.meta, String).contains(tid) for tid in effective_tids
                )
        if is_pg or len(effective_tids) <= 40:
            stmt = stmt.where(or_(*tenant_clauses))
    else:
        if owned_canvas_ids:
            stmt = stmt.where(
                or_(Asset.canvas_id.in_(owned_canvas_ids), user_meta_clause)
            )
        else:
            stmt = stmt.where(user_meta_clause)

    rows = (await db.scalars(stmt.limit(500))).all()
    for ast in rows:
        m = dict(ast.meta or {})
        if m.get("deleted_from_library"):
            continue
        item_space = str(m.get("space_type") or "personal")
        if item_space != eff_space or str(m.get("folder") or "") != clean:
            continue
        if eff_space == "team" and clean_tid:
            resolved_tid = await resolve_asset_team_id(
                db, ast, m, canvas_cache=canvas_cache
            )
            if resolved_tid is not None and resolved_tid != clean_tid:
                continue
        if await is_asset_owner(db, ast, m, uid, canvas_cache=canvas_cache):
            return False
        if eff_space == "team" and await is_team_asset_visible(
            db,
            ast,
            m,
            accessible_tids=effective_tids,
            canvas_cache=canvas_cache,
        ):
            return False

    by_space[target_key] = [f for f in existing_folders if f != clean]
    prefs["asset_folders"] = by_space
    user.preferences = prefs
    flag_modified(user, "preferences")
    return True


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
                    sub_items = [
                        x.strip()
                        for x in first_seg.removeprefix("已执行：").split("、")
                        if x.strip()
                    ]
                    kept_items = [
                        x for x in sub_items if not x.startswith("等待确认外部写入：")
                    ]
                    if len(kept_items) != len(sub_items):
                        if kept_items:
                            rebuilt_first = "已执行：" + "、".join(kept_items)
                            existing_log = (
                                f"{rebuilt_first}；{rest_segs}" if sep and rest_segs else rebuilt_first
                            )
                        else:
                            existing_log = rest_segs.strip() if sep else ""
            if not existing_log:
                next_log = clean_entry
            elif clean_entry not in existing_log:
                next_log = f"{existing_log}；{clean_entry}"
            else:
                next_log = existing_log
            mmeta["folded_action_log"] = next_log
            mmeta["estimated_tokens"] = estimate_tokens_from_text(
                f"{am.content or ''}\n{next_log}"
            )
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
    conn_name_disp = str(
        target_cfm.get("connector_name") or target_cfm.get("connector_slug") or "MCP"
    ).strip()
    tool_name = str(target_cfm.get("tool_name") or "").strip()
    title_desc = f"{conn_name_disp} · {tool_name}" if tool_name else conn_name_disp

    if not approve:
        target_cfm["status"] = "rejected"
        target_cfm.pop("executing_started_at", None)
        target_cfm.pop("last_error", None)
        rem_pending_rej = any(
            isinstance(c, dict) and c.get("status") in ("pending", "executing")
            for c in confirmations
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
        raise ValueError(
            f"连接器「{conn_name_disp}」已被关闭或删除，请先在「设置 → 连接器」启用后再确认"
        )
    if conn.permission_mode == "read_only":
        raise ValueError(f"连接器「{conn.name}」当前处于只读模式，无法执行写入调用")
    enabled_set = {str(x) for x in list(conn.enabled_tool_names or [])}
    in_snapshot = any(
        isinstance(t, dict) and t.get("name") == tool_name
        for t in list(conn.tools_snapshot or [])
    )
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
            c_stmt = (
                select(AgentRun)
                .where(AgentRun.id == run_id)
                .execution_options(populate_existing=True)
            )
            if is_pg:
                c_stmt = c_stmt.with_for_update()
            c_run = await db.scalar(c_stmt)
            if c_run is not None:
                c_state = dict(c_run.state or {})
                c_cfms: list[dict[str, Any]] = list(c_state.get("pending_confirmations") or [])
                c_target = next(
                    (
                        c
                        for c in c_cfms
                        if isinstance(c, dict) and c.get("request_id") == request_id
                    ),
                    None,
                )
                if c_target is not None and c_target.get("status") == "executing":
                    was_cancelled_or_reverted = bool(
                        c_state.get("reverted") or c_run.status == "cancelled"
                    )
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

    rem_pending_ok = any(
        isinstance(c, dict) and c.get("status") in ("pending", "executing")
        for c in confirmations2
    )
    preview_clause = f" (外部返回不可信摘要: {safe_preview})" if safe_preview else ""
    media_sfx = f"（已转存媒体: {', '.join(media_urls)}）" if media_urls else ""
    entry_ok = (
        f"用户已确认执行外部连接器「{conn_snap.name} · {tool_name}」"
        f"{preview_clause}{media_sfx}"
    )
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
    req_uid = (
        str(
            target_cfm.get("requester_user_id")
            or run_cfg.get("requester_user_id")
            or ""
        ).strip()
        or None
    )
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
            target_cfm.get("deleted_count")
            if target_cfm.get("deleted_count") is not None
            else len(saved_deleted_ids)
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
        c_stmt = (
            select(Canvas)
            .where(Canvas.id == locked_run.canvas_id)
            .execution_options(populate_existing=True)
        )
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
            {
                str(aid).strip()
                for aid in list(target_cfm.get("asset_ids") or [])
                if str(aid or "").strip()
            }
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
                if not await is_asset_owner(
                    db, ast, dict(ast.meta or {}), eff_actor, canvas_cache=canvas_cache
                ):
                    raise PermissionError("无权删除他人创建的素材")

    elif kind == "delete_templates" and approve:
        eff_actor = clean_actor or req_uid
        if not eff_actor:
            raise PermissionError("缺少有效的操作用户身份，无法删除模板")
        raw_tids = sorted(
            {
                str(tid).strip()
                for tid in list(target_cfm.get("template_ids") or [])
                if str(tid or "").strip()
            }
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
                if not can_modify_template(
                    tpl, eff_actor, accessible_team_ids=accessible_tids_del
                ):
                    detail = (
                        "系统预置模板不可删除"
                        if tpl.space_type == "public"
                        else "仅模板创建者本人可删除"
                    )
                    raise PermissionError(detail)

    if approve:
        if kind == "delete_assets":
            raw_del_scope = str(target_cfm.get("delete_scope") or "library").strip().lower()
            eff_del_scope: Literal["library", "history"] = (
                "history" if raw_del_scope == "history" else "library"
            )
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
                ast_sp = (
                    "team"
                    if str(before_meta.get("space_type") or "personal") == "team"
                    else "personal"
                )
                deleted_asset_ids_by_space.setdefault(ast_sp, []).append(ast.id)

        elif kind == "delete_character_cards":
            card_scope = str(target_cfm.get("scope") or "canvas").strip().lower()
            del_card_set = {
                str(cid).strip()
                for cid in list(target_cfm.get("card_ids") or [])
                if str(cid or "").strip()
            }
            if card_scope == "folder" and locked_folder is not None:
                f_settings = dict(locked_folder.settings or {})
                prev_cards = [
                    copy.deepcopy(dict(c))
                    for c in list(f_settings.get("character_cards") or [])
                    if isinstance(c, dict)
                ]
                removed_cards = [
                    c for c in prev_cards if str(c.get("id") or "").strip() in del_card_set
                ]
                remaining_cards = [
                    c for c in prev_cards if str(c.get("id") or "").strip() not in del_card_set
                ]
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
                        (
                            await db.scalars(
                                select(Canvas.id).where(Canvas.folder_id == locked_folder.id)
                            )
                        ).all()
                    )
                    emit_folder_cards_updated = (
                        locked_folder.id,
                        remaining_cards,
                        sibling_cids,
                    )
            elif card_scope != "folder" and locked_canvas is not None:
                c_settings = dict(locked_canvas.settings or {})
                prev_cards = [
                    copy.deepcopy(dict(c))
                    for c in list(c_settings.get("character_cards") or [])
                    if isinstance(c, dict)
                ]
                removed_cards = [
                    c for c in prev_cards if str(c.get("id") or "").strip() in del_card_set
                ]
                remaining_cards = [
                    c for c in prev_cards if str(c.get("id") or "").strip() not in del_card_set
                ]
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
                attached = [
                    e for e in all_edges if e.source_node_id == nd.id or e.target_node_id == nd.id
                ]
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
        cfm_titles = [
            str(t).strip()
            for t in list(target_cfm.get("titles") or [])
            if str(t or "").strip()
        ]
        titles_preview = "、".join(cfm_titles[:4]) + (
            f" 等 {len(cfm_titles)} 项" if len(cfm_titles) > 4 else ""
        )
        target_desc = f"{kind_label}「{titles_preview}」" if titles_preview else kind_label
        if approve:
            cfm_log_entry = f"用户已确认删除{target_desc}（实际删除 {len(deleted_ids)} 项）"
        else:
            cfm_log_entry = f"用户已取消删除{target_desc}（目标未删除）"

        has_still_pending = any(
            isinstance(c, dict) and c.get("status") == "pending"
            for c in confirmations
        )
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
            if (
                entry.get("kind") == "update_group"
                and gid in grp_map
                and not entry.get("after_updated_at")
            ):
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
                    thread_id=(
                        locked_run.thread_id if target_cid == locked_run.canvas_id else None
                    ),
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


async def revert_run_changeset(
    *,
    db: AsyncSession,
    run: AgentRun,
    actor_user_id: str | None = None,
) -> dict[str, Any]:
    """Conflict-aware lossless revert of an AgentRun's changeset under row lock & emit `run.reverted`."""
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    stmt = select(AgentRun).where(AgentRun.id == run.id).execution_options(populate_existing=True)
    if is_pg:
        stmt = stmt.with_for_update()
    locked_run = (await db.scalar(stmt)) or run

    if locked_run.status in ("planning", "running", "waiting_generation", "waiting_approval"):
        raise RuntimeError("当前任务仍在运行或等待确认中，请先点击停止后再撤销")

    state = dict(locked_run.state or {})
    if state.get("reverted"):
        return {"run_id": locked_run.id, "reverted": 0, "skipped": []}

    run_cfg_rev = state.get("run_config") if isinstance(state.get("run_config"), dict) else {}
    run_uid_rev = str(
        run_cfg_rev.get("requester_user_id") or state.get("requester_user_id") or ""
    ).strip()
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

    # Cancel any lingering non-terminal TaskItems for this run & release their Redis node locks BEFORE reverting!
    lingering_tasks = list(
        (
            await db.scalars(
                select(TaskItem)
                .where(
                    TaskItem.run_id == locked_run.id,
                    TaskItem.status.in_(("pending", "ready", "running")),
                )
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    cancelled_task_notifications: list[tuple[str, str | None]] = []
    lingering_node_ids: set[str] = set()
    if lingering_tasks:
        from app.core.redis import get_redis, node_lock_key, set_run_cancelled, set_task_cancelled

        try:
            await set_run_cancelled(locked_run.id)
        except Exception:
            pass

        for lt in lingering_tasks:
            was_running = lt.status == "running"
            lt.status = "cancelled"
            lt.progress = 0
            lt.error_message = "任务已随撤销取消"
            try:
                await set_task_cancelled(lt.id)
            except Exception:
                pass
            cancelled_task_notifications.append((lt.id, lt.target_node_id))
            if lt.target_node_id:
                lingering_node_ids.add(lt.target_node_id)
                # Keep active `running` node locks intact until the in-flight worker sees cancellation
                # and exits cleanly; only clear queued/pending locks immediately.
                if not was_running:
                    try:
                        await get_redis().delete(node_lock_key(lt.target_node_id))
                    except Exception:
                        pass

    # Cancel any still-pending (or stale `executing`) HITL confirmation cards so zombie cards never linger after revert
    pending_confirmations: list[dict[str, Any]] = list(state.get("pending_confirmations") or [])
    cancelled_confirmations: list[dict[str, Any]] = []
    for cfm in pending_confirmations:
        if isinstance(cfm, dict) and (
            cfm.get("status") == "pending"
            or (
                cfm.get("status") == "executing"
                and is_mcp_confirm_executing_stale(cfm, now=now_rev)
            )
        ):
            cfm_kind = str(cfm.get("kind") or "delete_nodes").strip() or "delete_nodes"
            cfm_req_uid = (
                str(cfm.get("requester_user_id") or run_uid_rev or "").strip() or None
            )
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
        isinstance(c, dict) and c.get("status") in ("pending", "executing")
        for c in pending_confirmations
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
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                for lnd in lingering_nodes:
                    if lnd.status in ("generating", "queued", "planning", "needs_review"):
                        lnd.status = _reset_cancelled_node_status(lnd)
                        reset_empty_nodes.append(lnd)
            mark_empty_reverted = not has_remaining_pending_confirmations
            if mark_empty_reverted:
                state["reverted"] = True
            locked_run.state = state
            flag_modified(locked_run, "state")
            if mark_empty_reverted and cancelled_confirmations and locked_run.thread_id:
                thread_msgs_empty = list(
                    (
                        await db.scalars(
                            select(Message).where(
                                Message.thread_id == locked_run.thread_id,
                                Message.sender_role == "assistant",
                            )
                        )
                    ).all()
                )
                for tm in thread_msgs_empty:
                    mmeta = dict(tm.metadata_json or {})
                    if mmeta.get("run_id") == locked_run.id:
                        mmeta["reverted"] = True
                        tm.metadata_json = mmeta
                        flag_modified(tm, "metadata_json")
            await db.commit()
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

    touches_canvas_settings = any(
        str(e.get("kind") or "") in _CANVAS_LOCK_KINDS for e in changeset
    )
    canvas_stmt = (
        select(Canvas)
        .where(Canvas.id == locked_run.canvas_id)
        .execution_options(populate_existing=True)
    )
    if is_pg and touches_canvas_settings:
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
                        run_uid_rev
                        if (
                            e.get("kind") == "manage_asset_folder"
                            or e.get("created_folder")
                        )
                        else "",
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

    reverted_count = 0
    skipped: list[dict[str, str]] = []
    upserted_nodes: dict[str, CanvasNode] = {}
    upserted_edges: dict[str, CanvasEdge] = {}
    removed_node_ids: list[str] = []
    removed_edge_ids: list[str] = []

    reverted_entry_ids_list: list[str] = list(
        dict.fromkeys(
            str(x).strip()
            for x in list(state.get("reverted_entry_ids") or [])
            if str(x or "").strip()
        )
    )
    already_reverted_ids: set[str] = set(reverted_entry_ids_list)
    reverted_ids_changed = False

    def _entry_key(orig_idx: int, ent: dict[str, Any]) -> str:
        eid = str(ent.get("entry_id") or "").strip()
        return eid if eid else f"__idx_{orig_idx}"

    # Pre-compute conflicted nodes ONCE upfront BEFORE any revert mutation triggers ORM `onupdate`!
    latest_expected: dict[str, tuple[int | None, float]] = {}
    latest_expected_tl_rev: dict[str, int] = {}
    for orig_idx, entry in enumerate(changeset):
        if _entry_key(orig_idx, entry) in already_reverted_ids:
            continue
        nid = str(entry.get("node_id") or "")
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
                if lnid and (pos.get("after_updated_at") or pos.get("after_version") is not None):
                    latest_expected[lnid] = (
                        pos.get("after_version"),
                        _parse_iso_utc_ts(pos.get("after_updated_at")),
                    )

    conflicted_node_ids: set[str] = set()
    conflicted_timeline_revs: dict[str, tuple[int, int | None]] = {}
    skipped_recorded: set[str] = set()
    for nid in sorted(set(latest_expected.keys()) | set(latest_expected_tl_rev.keys())):
        if nid in lingering_node_ids:
            # Node timestamp/status changed because this run's own lingering task entered `generating`
            continue
        nd = await db.scalar(
            select(CanvasNode).where(CanvasNode.id == nid).execution_options(populate_existing=True)
        )
        if nd is None:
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
            conflicted_timeline_revs[nid] = (exp_tl_rev, live_tl_rev)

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
            conflicted_node_ids.add(nid)

    def _record_skip(nd: CanvasNode) -> None:
        if nd.id not in skipped_recorded:
            skipped_recorded.add(nd.id)
            if nd.id in conflicted_timeline_revs:
                exp_r, live_r = conflicted_timeline_revs[nd.id]
                live_lbl = f"r{live_r}" if live_r is not None else "无"
                reason = f"时间轴与版本已被后续修改（当前 {live_lbl} ≠ 记录 r{exp_r}），已跳过"
            else:
                reason = "之后被手动修改过，已跳过"
            skipped.append({"node_id": nd.id, "title": nd.title or nd.id, "reason": reason})

    def _record_timeline_skip(nd: CanvasNode) -> None:
        tl_key = f"timeline:{nd.id}"
        if tl_key not in skipped_recorded and nd.id not in skipped_recorded:
            skipped_recorded.add(tl_key)
            exp_r, live_r = conflicted_timeline_revs.get(nd.id, (0, None))
            live_lbl = f"r{live_r}" if live_r is not None else "无"
            msg = f"时间轴已被后续修改（当前 {live_lbl} ≠ 记录 r{exp_r}），已跳过 timeline_spec 恢复"
            logger.warning("revert_run_changeset: node %s (%s) %s", nd.id, nd.title, msg)
            skipped.append({"node_id": nd.id, "title": nd.title or nd.id, "reason": msg})

    conflicted_asset_ids: set[str] = set()
    latest_asset_expected: dict[str, float] = {}
    conflicted_template_ids: set[str] = set()
    latest_tpl_expected: dict[str, float] = {}
    for orig_idx, entry in enumerate(changeset):
        if _entry_key(orig_idx, entry) in already_reverted_ids:
            continue
        ekind = str(entry.get("kind") or "")
        if ekind in ("update_asset", "delete_asset"):
            aid = str(entry.get("asset_id") or "").strip()
            if aid and entry.get("after_updated_at"):
                latest_asset_expected[aid] = max(
                    latest_asset_expected.get(aid, 0.0),
                    _parse_iso_utc_ts(entry.get("after_updated_at")),
                )
        elif (
            ekind == "manage_asset_folder"
            and str(entry.get("action") or "").strip().lower() == "delete"
        ):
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

    for aid, exp_ts in latest_asset_expected.items():
        if exp_ts <= 0.0:
            continue
        ast_chk = await db.scalar(
            select(Asset).where(Asset.id == aid).execution_options(populate_existing=True)
        )
        if ast_chk is not None and _parse_iso_utc_ts(ast_chk.updated_at) > (exp_ts + 0.5):
            conflicted_asset_ids.add(aid)

    for tid, exp_ts in latest_tpl_expected.items():
        if exp_ts <= 0.0:
            continue
        tpl_chk = await db.scalar(
            select(WorkflowTemplate)
            .where(WorkflowTemplate.id == tid)
            .execution_options(populate_existing=True)
        )
        if tpl_chk is not None and _parse_iso_utc_ts(tpl_chk.updated_at) > (exp_ts + 0.5):
            conflicted_template_ids.add(tid)

    reverted_canvas_title: str | None = None
    reverted_comments: list[dict[str, Any]] | None = None
    has_reverted_bible = False
    reverted_bible_val: dict[str, Any] | None = None
    reverted_folder_bibles: dict[str, dict[str, Any] | None] = {}
    reverted_canvas_cards: list[dict[str, Any]] | None = None
    reverted_folder_cards: dict[str, list[dict[str, Any]]] = {}
    reverted_library_assets = False
    reverted_library_templates = False
    reverted_asset_spaces: set[str] = set()
    reverted_template_spaces: set[str] = set()
    pending_storage_deletes: list[str] = []
    has_actor_skipped = False
    preserved_media_version_nids: set[str] = set()
    skipped_created_node_ids: set[str] = set()
    for orig_idx, entry in enumerate(changeset):
        if _entry_key(orig_idx, entry) in already_reverted_ids:
            continue
        if str(entry.get("kind") or "") in ("create_node", "create_group"):
            cnid = str(entry.get("node_id") or "").strip()
            if cnid and (cnid in conflicted_node_ids or cnid in conflicted_timeline_revs):
                skipped_created_node_ids.add(cnid)

    def _is_asset_referenced_by_node_output(
        ast_obj: Asset,
        nd_obj: CanvasNode | None,
        *,
        check_object_key: bool = True,
    ) -> bool:
        if nd_obj is None or nd_obj.id in removed_node_ids or nd_obj in db.deleted:
            return False
        out_d = dict(nd_obj.output or {})
        aid_s = str(ast_obj.id or "").strip()
        okey_s = str(ast_obj.object_key or "").strip() if check_object_key else ""
        if aid_s and str(out_d.get("asset_id") or "").strip() == aid_s:
            return True
        if okey_s and str(out_d.get("object_key") or "").strip() == okey_s:
            return True
        for ver_item in list(out_d.get("versions") or []):
            if not isinstance(ver_item, dict):
                continue
            if aid_s and str(ver_item.get("asset_id") or "").strip() == aid_s:
                return True
            if okey_s and str(ver_item.get("object_key") or "").strip() == okey_s:
                return True
        return False

    def _is_node_referenced_in_raw_timeline_spec(
        raw_tl: dict[str, Any], target_nid: str
    ) -> bool:
        if not target_nid:
            return False
        try:
            from app.services.timeline_spec import (
                collect_timeline_media_refs,
                normalize_timeline_spec,
            )

            parsed_tl, _ = normalize_timeline_spec(raw_tl)
            if any(mref.node_id == target_nid for mref in collect_timeline_media_refs(parsed_tl)):
                return True
            if parsed_tl.subtitle and parsed_tl.subtitle.source_node_id == target_nid:
                return True
        except Exception:
            pass
        for track_key in ("video_clips", "voice_clips", "sfx_clips"):
            for clip_d in list(raw_tl.get(track_key) or []):
                if isinstance(clip_d, dict) and str(clip_d.get("node_id") or "") == target_nid:
                    return True
        bgm_d = raw_tl.get("bgm")
        if isinstance(bgm_d, dict) and str(bgm_d.get("node_id") or "") == target_nid:
            return True
        sub_d = raw_tl.get("subtitle")
        if isinstance(sub_d, dict) and str(sub_d.get("source_node_id") or "") == target_nid:
            return True
        return False

    for orig_idx, entry in reversed(list(enumerate(changeset))):
        ekey = _entry_key(orig_idx, entry)
        if ekey in already_reverted_ids:
            continue
        prev_reverted_count = reverted_count
        kind = str(entry.get("kind") or "")

        if kind in ("create_node", "create_group"):
            nid = str(entry.get("node_id") or "")
            nd = await db.get(CanvasNode, nid) if nid else None
            if nd is None:
                continue
            if nd.id in conflicted_node_ids:
                skipped_created_node_ids.add(nd.id)
                _record_skip(nd)
                continue
            if nd.id in conflicted_timeline_revs:
                skipped_created_node_ids.add(nd.id)
                _record_timeline_skip(nd)
                continue
            attached = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(
                            (CanvasEdge.source_node_id == nd.id)
                            | (CanvasEdge.target_node_id == nd.id)
                        )
                    )
                ).all()
            )
            for e in attached:
                if e.id not in removed_edge_ids:
                    removed_edge_ids.append(e.id)
                    upserted_edges.pop(e.id, None)
                    await db.delete(e)
            if kind == "create_node":
                rem_groups = list(
                    (
                        await db.scalars(
                            select(CanvasNode).where(CanvasNode.canvas_id == locked_run.canvas_id)
                        )
                    ).all()
                )
                for g in rem_groups:
                    if is_group_node(g) and g.id != nd.id and g.id not in removed_node_ids:
                        gcfg = dict(g.config or {})
                        mids = list(gcfg.get("member_node_ids") or [])
                        if nd.id in mids:
                            gcfg["member_node_ids"] = [m for m in mids if m != nd.id]
                            g.config = gcfg
                            flag_modified(g, "config")
                            upserted_nodes[g.id] = g
            removed_node_ids.append(nd.id)
            upserted_nodes.pop(nd.id, None)
            await db.delete(nd)
            reverted_count += 1

        elif kind in ("update_node", "move_node", "set_version", "node_flag", "update_group"):
            nid = str(entry.get("node_id") or "")
            before = dict(entry.get("before") or {})
            has_before_output = isinstance(entry.get("before_output"), dict)
            nd = await db.get(CanvasNode, nid) if nid else None
            if nd is None or (not before and not has_before_output):
                continue
            if nd.id in conflicted_node_ids:
                _record_skip(nd)
                continue
            tl_conflict_here = nd.id in conflicted_timeline_revs
            if tl_conflict_here:
                _record_timeline_skip(nd)
                live_cfg_before_revert = copy.deepcopy(dict(nd.config or {}))
                live_has_tl = "timeline_spec" in live_cfg_before_revert
                live_tl_val = copy.deepcopy(live_cfg_before_revert.get("timeline_spec"))
                prev_scalar_state = (
                    nd.title,
                    nd.status,
                    float(nd.position_x),
                    float(nd.position_y),
                    nd.width,
                    nd.height,
                    {k: v for k, v in live_cfg_before_revert.items() if k != "timeline_spec"},
                    copy.deepcopy(dict(nd.output or {})),
                    str(nd.summary or ""),
                    int(nd.version or 1),
                )
                after_snap = entry.get("after") if isinstance(entry.get("after"), dict) else None
                before_ver_chk = (
                    entry.get("before_version")
                    if entry.get("before_version") is not None
                    else before.get("version")
                )
                after_ver_chk = (
                    entry.get("after_version")
                    if entry.get("after_version") is not None
                    else (after_snap.get("version") if after_snap is not None else None)
                )
                did_bump_media_ver = bool(entry.get("bumped_media_version")) or (
                    before_ver_chk is not None
                    and after_ver_chk is not None
                    and int(before_ver_chk) != int(after_ver_chk)
                )
                if did_bump_media_ver:
                    preserved_media_version_nids.add(nd.id)
                preserve_live_media = (
                    did_bump_media_ver
                    or (nd.id in preserved_media_version_nids)
                    or kind in ("move_node", "node_flag")
                )
                if before:
                    if "title" in before and before["title"] is not None:
                        if (
                            after_snap is None
                            or "title" not in after_snap
                            or nd.title == after_snap.get("title")
                        ):
                            nd.title = str(before["title"])
                    if before.get("position_x") is not None:
                        after_px = after_snap.get("position_x") if after_snap is not None else None
                        if after_px is None or abs(float(nd.position_x) - float(after_px)) < 1e-4:
                            nd.position_x = float(before["position_x"])
                    if before.get("position_y") is not None:
                        after_py = after_snap.get("position_y") if after_snap is not None else None
                        if after_py is None or abs(float(nd.position_y) - float(after_py)) < 1e-4:
                            nd.position_y = float(before["position_y"])
                    before_cfg_u = copy.deepcopy(dict(before.get("config") or {}))
                    if after_snap is not None and isinstance(after_snap.get("config"), dict):
                        after_cfg_u = dict(after_snap["config"])
                        restored_cfg_u = copy.deepcopy(live_cfg_before_revert)
                        render_coupled_keys = (
                            {"prompt", "params", "agent_name", "agent_color", "agent_role"}
                            if did_bump_media_ver
                            else set()
                        )
                        _missing_sentinel = object()
                        for cfg_k in (set(before_cfg_u.keys()) | set(after_cfg_u.keys())) - {
                            "timeline_spec"
                        }:
                            if cfg_k in render_coupled_keys:
                                continue
                            live_kv = live_cfg_before_revert.get(cfg_k, _missing_sentinel)
                            after_kv = after_cfg_u.get(cfg_k, _missing_sentinel)
                            if live_kv == after_kv:
                                if cfg_k in before_cfg_u:
                                    restored_cfg_u[cfg_k] = copy.deepcopy(before_cfg_u[cfg_k])
                                else:
                                    restored_cfg_u.pop(cfg_k, None)
                    else:
                        restored_cfg_u = before_cfg_u
                        if preserve_live_media:
                            for rck in ("prompt", "params", "agent_name", "agent_color", "agent_role"):
                                if rck in live_cfg_before_revert:
                                    restored_cfg_u[rck] = copy.deepcopy(live_cfg_before_revert[rck])
                    if live_has_tl:
                        restored_cfg_u["timeline_spec"] = live_tl_val
                    else:
                        restored_cfg_u.pop("timeline_spec", None)
                    nd.config = restored_cfg_u
                    flag_modified(nd, "config")
                    if not preserve_live_media:
                        if after_snap is not None:
                            if nd.status == after_snap.get("status"):
                                nd.status = str(before.get("status") or nd.status)
                            if nd.width == after_snap.get("width"):
                                nd.width = before.get("width")
                            if nd.height == after_snap.get("height"):
                                nd.height = before.get("height")
                            if dict(nd.output or {}) == dict(after_snap.get("output") or {}):
                                nd.output = copy.deepcopy(dict(before.get("output") or {}))
                                flag_modified(nd, "output")
                            after_sum_s = str(after_snap.get("summary") or "")
                            if (
                                not after_sum_s.startswith("时间轴草稿 r")
                                and str(nd.summary or "") == after_sum_s
                            ):
                                nd.summary = str(before.get("summary") or "")
                            if int(nd.version or 1) == int(after_snap.get("version") or 1):
                                nd.version = int(before.get("version") or 1)
                        else:
                            nd.status = str(before.get("status") or nd.status)
                            nd.width = before.get("width")
                            nd.height = before.get("height")
                            nd.output = copy.deepcopy(dict(before.get("output") or {}))
                            nd.summary = str(before.get("summary") or "")
                            nd.version = int(before.get("version") or 1)
                            flag_modified(nd, "output")
                elif not preserve_live_media:
                    nd.output = copy.deepcopy(dict(entry["before_output"]))
                    if entry.get("before_version") is not None:
                        nd.version = int(entry["before_version"])
                    flag_modified(nd, "output")

                new_scalar_state = (
                    nd.title,
                    nd.status,
                    float(nd.position_x),
                    float(nd.position_y),
                    nd.width,
                    nd.height,
                    {k: v for k, v in dict(nd.config or {}).items() if k != "timeline_spec"},
                    dict(nd.output or {}),
                    str(nd.summary or ""),
                    int(nd.version or 1),
                )
                if new_scalar_state == prev_scalar_state:
                    if ekey not in already_reverted_ids:
                        already_reverted_ids.add(ekey)
                        reverted_entry_ids_list.append(ekey)
                        reverted_ids_changed = True
                    continue
            elif before:
                if "title" in before and before["title"] is not None:
                    nd.title = str(before["title"])
                nd.status = str(before.get("status") or nd.status)
                if before.get("position_x") is not None:
                    nd.position_x = float(before["position_x"])
                if before.get("position_y") is not None:
                    nd.position_y = float(before["position_y"])
                nd.width = before.get("width")
                nd.height = before.get("height")
                nd.config = copy.deepcopy(dict(before.get("config") or {}))
                nd.output = copy.deepcopy(dict(before.get("output") or {}))
                nd.summary = str(before.get("summary") or "")
                nd.version = int(before.get("version") or 1)
                flag_modified(nd, "config")
                flag_modified(nd, "output")
            else:
                nd.output = copy.deepcopy(dict(entry["before_output"]))
                if entry.get("before_version") is not None:
                    nd.version = int(entry["before_version"])
                flag_modified(nd, "output")
            upserted_nodes[nd.id] = nd
            reverted_count += 1

        elif kind == "generate":
            nid = str(entry.get("node_id") or "")
            prev_ver = entry.get("before_version")
            nd = await db.get(CanvasNode, nid) if nid else None
            if nd is None:
                continue
            if nd.id in conflicted_node_ids:
                _record_skip(nd)
                continue
            restored_any = False
            before_cfg = entry.get("before_config")
            if isinstance(before_cfg, dict):
                nd.config = copy.deepcopy(before_cfg)
                flag_modified(nd, "config")
                restored_any = True

            out = dict(nd.output or {})
            versions = list(out.get("versions") or [])
            before_vlen = entry.get("before_versions_len")
            if before_vlen is not None:
                try:
                    vlen_int = max(0, int(before_vlen))
                    if len(versions) > vlen_int:
                        versions = versions[:vlen_int]
                        out["versions"] = versions
                except (TypeError, ValueError):
                    pass

            before_status_val = str(entry.get("before_status") or "").strip().lower()
            if prev_ver is not None and _safe_int(prev_ver, 0) > 0:
                prev_ver_int = _safe_int(prev_ver, 0)
                chosen = next(
                    (v for v in versions if _safe_int(v.get("version"), 0) == prev_ver_int),
                    None,
                )
                if chosen is not None:
                    old_url = out.get("url")
                    for k in VERSIONED_MEDIA_OUTPUT_KEYS:
                        if k in chosen:
                            out[k] = chosen[k]
                        else:
                            out.pop(k, None)
                    out["versions"] = versions
                    out["active_version"] = prev_ver_int
                    out["error"] = (
                        entry.get("before_error") if before_status_val == "failed" else None
                    )
                    if out.get("url") != old_url:
                        out.pop("media_caption", None)
                        out.pop("media_caption_url", None)
                        out.pop("media_caption_source", None)
                    nd.output = out
                    nd.version = prev_ver_int
                    nd.status = "failed" if before_status_val == "failed" else "done"
                    if before_status_val == "failed" and entry.get("before_summary") is not None:
                        nd.summary = str(entry.get("before_summary") or "")
                    flag_modified(nd, "output")
                    restored_any = True
                elif before_status_val == "failed":
                    nd.status = "failed"
                    nd.version = max(1, prev_ver_int)
                    out["active_version"] = 0
                    out["versions"] = versions if before_vlen is not None else []
                    for k in VERSIONED_MEDIA_OUTPUT_KEYS:
                        out.pop(k, None)
                    out.pop("media_caption", None)
                    out.pop("media_caption_url", None)
                    out.pop("media_caption_source", None)
                    if entry.get("before_error") is not None:
                        out["error"] = entry.get("before_error")
                    else:
                        out.pop("error", None)
                    nd.output = out
                    nd.summary = str(entry.get("before_summary") or "")
                    flag_modified(nd, "output")
                    restored_any = True
            elif before_status_val in ("idle", "failed"):
                nd.status = before_status_val
                nd.version = 1
                out["active_version"] = 0
                out["versions"] = versions if before_vlen is not None else []
                for k in VERSIONED_MEDIA_OUTPUT_KEYS:
                    out.pop(k, None)
                out.pop("media_caption", None)
                out.pop("media_caption_url", None)
                out.pop("media_caption_source", None)
                if before_status_val == "failed" and entry.get("before_error") is not None:
                    out["error"] = entry.get("before_error")
                else:
                    out.pop("error", None)
                nd.output = out
                nd.summary = (
                    str(entry.get("before_summary") or "") if before_status_val == "failed" else ""
                )
                flag_modified(nd, "output")
                restored_any = True
            if restored_any:
                upserted_nodes[nd.id] = nd
                reverted_count += 1

        elif kind in ("delete_node", "delete_group"):
            before = dict(entry.get("before") or {})
            nid = str(before.get("id") or "")
            if not nid:
                continue
            existing = await db.get(CanvasNode, nid)
            if existing is None:
                restored_cfg = dict(before.get("config") or {})
                if kind == "delete_group":
                    cur_nodes = list(
                        (
                            await db.scalars(
                                select(CanvasNode).where(
                                    CanvasNode.canvas_id == locked_run.canvas_id
                                )
                            )
                        ).all()
                    )
                    cur_by_id = {n.id: n for n in cur_nodes}
                    taken_ids: set[str] = set()
                    for g in cur_nodes:
                        if is_group_node(g):
                            taken_ids.update(list(dict(g.config or {}).get("member_node_ids") or []))
                    restored_cfg["member_node_ids"] = [
                        m
                        for m in list(restored_cfg.get("member_node_ids") or [])
                        if m in cur_by_id and m not in taken_ids
                    ]
                pos_x = (
                    float(before["position_x"])
                    if before.get("position_x") is not None
                    else 180.0
                )
                pos_y = (
                    float(before["position_y"])
                    if before.get("position_y") is not None
                    else 180.0
                )
                restored = CanvasNode(
                    id=nid,
                    canvas_id=locked_run.canvas_id,
                    node_type=str(before.get("node_type") or "text"),
                    title=str(before.get("title") or ""),
                    status=str(before.get("status") or "idle"),
                    execution_mode=str(before.get("execution_mode") or "agent"),
                    position_x=pos_x,
                    position_y=pos_y,
                    width=before.get("width"),
                    height=before.get("height"),
                    config=restored_cfg,
                    output=dict(before.get("output") or {}),
                    summary=str(before.get("summary") or ""),
                    version=int(before.get("version") or 1),
                )
                db.add(restored)
                await db.flush()
                upserted_nodes[restored.id] = restored
                reverted_count += 1
            for be in list(entry.get("before_edges") or []):
                eid = str(be.get("id") or "")
                if eid and await db.get(CanvasEdge, eid) is None:
                    if await db.get(CanvasNode, be["source_node_id"]) and await db.get(
                        CanvasNode, be["target_node_id"]
                    ):
                        ed = CanvasEdge(
                            id=eid,
                            canvas_id=locked_run.canvas_id,
                            source_node_id=be["source_node_id"],
                            target_node_id=be["target_node_id"],
                            source_handle=be.get("source_handle"),
                            target_handle=be.get("target_handle"),
                            edge_meta=dict(be.get("edge_meta") or {}),
                        )
                        db.add(ed)
                        await db.flush()
                        upserted_edges[ed.id] = ed

        elif kind == "create_edge":
            eid = str(entry.get("edge_id") or "")
            ed = await db.get(CanvasEdge, eid) if eid else None
            if ed is not None:
                if (
                    ed.source_node_id in skipped_created_node_ids
                    or ed.target_node_id in skipped_created_node_ids
                ):
                    continue
                if (
                    ed.target_node_id in conflicted_timeline_revs
                    and ed.target_node_id not in removed_node_ids
                ):
                    tgt_nd_e = await db.get(CanvasNode, ed.target_node_id)
                    if (
                        tgt_nd_e is not None
                        and tgt_nd_e not in db.deleted
                        and isinstance(tgt_nd_e.config, dict)
                    ):
                        live_tl_e = tgt_nd_e.config.get("timeline_spec")
                        if isinstance(live_tl_e, dict) and _is_node_referenced_in_raw_timeline_spec(
                            live_tl_e, ed.source_node_id
                        ):
                            continue
                if ed.id not in removed_edge_ids:
                    removed_edge_ids.append(ed.id)
                upserted_edges.pop(ed.id, None)
                await db.delete(ed)
                reverted_count += 1

        elif kind == "delete_edge":
            be = dict(entry.get("before") or {})
            eid = str(be.get("id") or "")
            if eid and await db.get(CanvasEdge, eid) is None:
                if await db.get(CanvasNode, be["source_node_id"]) and await db.get(
                    CanvasNode, be["target_node_id"]
                ):
                    ed = CanvasEdge(
                        id=eid,
                        canvas_id=locked_run.canvas_id,
                        source_node_id=be["source_node_id"],
                        target_node_id=be["target_node_id"],
                        source_handle=be.get("source_handle"),
                        target_handle=be.get("target_handle"),
                        edge_meta=dict(be.get("edge_meta") or {}),
                    )
                    db.add(ed)
                    await db.flush()
                    upserted_edges[ed.id] = ed
                    reverted_count += 1

        elif kind == "update_edge":
            eid = str(entry.get("edge_id") or "")
            ed = await db.get(CanvasEdge, eid) if eid else None
            if ed is not None and ed.id not in removed_edge_ids:
                ed.edge_meta = copy.deepcopy(dict(entry.get("before_edge_meta") or {}))
                flag_modified(ed, "edge_meta")
                upserted_edges[ed.id] = ed
                reverted_count += 1

        elif kind == "layout":
            moved_back_any = False
            for pos in list(entry.get("before_positions") or []):
                nid = str(pos.get("node_id") or "")
                nd = await db.get(CanvasNode, nid) if nid else None
                if nd is None:
                    continue
                if nid in conflicted_node_ids:
                    _record_skip(nd)
                    continue
                if pos.get("x") is not None:
                    nd.position_x = float(pos["x"])
                if pos.get("y") is not None:
                    nd.position_y = float(pos["y"])
                upserted_nodes[nd.id] = nd
                moved_back_any = True
            if moved_back_any:
                reverted_count += 1

        elif kind == "rename_canvas" and canvas is not None:
            prev_title = str(entry.get("before_title") or "")
            expected_after = str(entry.get("after_title") or "")
            if prev_title and (not expected_after or canvas.title == expected_after):
                canvas.title = prev_title
                reverted_canvas_title = prev_title
                reverted_count += 1

        elif kind == "comment" and canvas is not None:
            cid = str(entry.get("comment_id") or "")
            action = str(entry.get("action") or "")
            c_settings = dict(canvas.settings or {})
            comments = [
                copy.deepcopy(dict(c))
                for c in list(c_settings.get("comments") or [])
                if isinstance(c, dict)
            ]
            if action == "add":
                comments = [c for c in comments if c.get("id") != cid]
            elif action in ("resolve", "reopen"):
                default_before = True if action == "reopen" else False
                for c in comments:
                    if c.get("id") == cid:
                        c["resolved"] = bool(entry.get("before_resolved", default_before))
            elif action == "reply":
                reply_id = str(entry.get("reply_id") or "")
                for c in comments:
                    if c.get("id") == cid:
                        if reply_id:
                            c["replies"] = [
                                r
                                for r in list(c.get("replies") or [])
                                if isinstance(r, dict) and str(r.get("id") or "") != reply_id
                            ]
                        c["resolved"] = bool(
                            entry.get("before_resolved", c.get("resolved", False))
                        )
            c_settings["comments"] = comments
            canvas.settings = c_settings
            flag_modified(canvas, "settings")
            reverted_comments = comments
            reverted_count += 1

        elif kind == "upsert_production_bible":
            expected_after_ts = str(entry.get("after_updated_at") or "").strip()
            before_bible = entry.get("before_bible")
            if entry.get("scope") == "folder" and entry.get("folder_id"):
                fld_id = str(entry["folder_id"])
                fld_stmt = (
                    select(CanvasFolder)
                    .where(CanvasFolder.id == fld_id)
                    .execution_options(populate_existing=True)
                )
                if is_pg:
                    fld_stmt = fld_stmt.with_for_update()
                fld = await db.scalar(fld_stmt)
                if fld is not None:
                    if clean_actor:
                        can_edit_fld, _ = await resolve_folder_access(db, fld, clean_actor)
                        if not can_edit_fld:
                            skip_key = f"production_bible:{fld.id}"
                            if skip_key not in skipped_recorded:
                                skipped_recorded.add(skip_key)
                                skipped.append(
                                    {
                                        "node_id": skip_key,
                                        "title": "项目制片圣经",
                                        "reason": "当前无该项目文件夹编辑权限，已跳过",
                                    }
                                )
                            has_actor_skipped = True
                            continue
                    f_settings = dict(fld.settings or {})
                    cur_f_bible = f_settings.get("production_bible")
                    if before_bible is None and cur_f_bible is None:
                        continue
                    cur_f_ts = (
                        str(cur_f_bible.get("updated_at") or "").strip()
                        if isinstance(cur_f_bible, dict)
                        else ""
                    )
                    if expected_after_ts and cur_f_ts != expected_after_ts:
                        skip_key = f"production_bible:{fld.id}"
                        if skip_key not in skipped_recorded:
                            skipped_recorded.add(skip_key)
                            skipped.append(
                                {
                                    "node_id": skip_key,
                                    "title": "项目制片圣经",
                                    "reason": "之后被手动修改过，已跳过",
                                }
                            )
                        continue
                    if isinstance(before_bible, dict):
                        restored_f_bible = copy.deepcopy(before_bible)
                        f_settings["production_bible"] = restored_f_bible
                        reverted_folder_bibles[fld.id] = restored_f_bible
                    else:
                        f_settings.pop("production_bible", None)
                        reverted_folder_bibles[fld.id] = None
                    fld.settings = f_settings
                    flag_modified(fld, "settings")
                    reverted_count += 1
            elif canvas is not None:
                c_settings = dict(canvas.settings or {})
                cur_c_bible = c_settings.get("production_bible")
                if before_bible is None and cur_c_bible is None:
                    continue
                cur_c_ts = (
                    str(cur_c_bible.get("updated_at") or "").strip()
                    if isinstance(cur_c_bible, dict)
                    else ""
                )
                if expected_after_ts and cur_c_ts != expected_after_ts:
                    skip_key = f"production_bible:{canvas.id}"
                    if skip_key not in skipped_recorded:
                        skipped_recorded.add(skip_key)
                        skipped.append(
                            {
                                "node_id": skip_key,
                                "title": "画布制片圣经",
                                "reason": "之后被手动修改过，已跳过",
                            }
                        )
                    continue
                if isinstance(before_bible, dict):
                    restored_bible = copy.deepcopy(before_bible)
                    c_settings["production_bible"] = restored_bible
                    reverted_bible_val = restored_bible
                else:
                    c_settings.pop("production_bible", None)
                    reverted_bible_val = None
                canvas.settings = c_settings
                flag_modified(canvas, "settings")
                has_reverted_bible = True
                reverted_count += 1

        elif kind == "save_template":
            tpl_id = str(entry.get("template_id") or "")
            tpl = await db.get(WorkflowTemplate, tpl_id) if tpl_id else None
            if tpl is not None:
                tpl_foreign = is_foreign_actor or bool(
                    clean_actor and tpl.user_id and clean_actor != tpl.user_id
                )
                if tpl_foreign and tpl.space_type != "team":
                    skip_key = f"template:{tpl.id}"
                    if skip_key not in skipped_recorded:
                        skipped_recorded.add(skip_key)
                        skipped.append(
                            {
                                "node_id": skip_key,
                                "title": "发起人个人模板",
                                "reason": "仅发起人本人可撤销个人模板变更，已跳过",
                            }
                        )
                    has_actor_skipped = True
                    continue
                src_cid = str((tpl.graph_data or {}).get("source_canvas_id") or "")
                owns_tpl = (
                    src_cid == locked_run.canvas_id
                    or (canvas is not None and canvas.user_id and tpl.user_id == canvas.user_id)
                    or (run_uid_rev and tpl.user_id == run_uid_rev)
                    or tpl.user_id is None
                )
                if owns_tpl:
                    reverted_template_spaces.add(
                        "team" if tpl.space_type == "team" else "personal"
                    )
                    await db.delete(tpl)
                    reverted_library_templates = True
                    reverted_count += 1

        elif kind == "update_template":
            tpl_id = str(entry.get("template_id") or "").strip()
            before_tpl = entry.get("before_template")
            has_before_tags = "before_tags" in entry
            tpl = await db.get(WorkflowTemplate, tpl_id) if tpl_id else None
            if tpl is None or (not isinstance(before_tpl, dict) and not has_before_tags):
                continue
            if is_foreign_actor or bool(
                clean_actor and tpl.user_id and clean_actor != tpl.user_id
            ):
                skip_key = f"template:{tpl.id}"
                if skip_key not in skipped_recorded:
                    skipped_recorded.add(skip_key)
                    skipped.append(
                        {
                            "node_id": skip_key,
                            "title": "发起人模板",
                            "reason": "仅发起人本人可撤销模板修改，已跳过",
                        }
                    )
                has_actor_skipped = True
                continue
            if tpl.id in conflicted_template_ids:
                skip_key = f"template:{tpl.id}"
                if skip_key not in skipped_recorded:
                    skipped_recorded.add(skip_key)
                    skipped.append(
                        {
                            "node_id": skip_key,
                            "title": tpl.name or tpl.id,
                            "reason": "之后被手动修改过，已跳过",
                        }
                    )
                continue
            reverted_template_spaces.add(
                "team" if tpl.space_type == "team" else "personal"
            )
            if isinstance(before_tpl, dict):
                tpl.name = str(before_tpl.get("name") or tpl.name)
                tpl.description = str(before_tpl.get("description") or "")
                tpl.space_type = str(before_tpl.get("space_type") or tpl.space_type)
                tpl.cover_url = before_tpl.get("cover_url")
                next_gdata = (
                    copy.deepcopy(dict(before_tpl.get("graph_data") or {}))
                    if "graph_data" in before_tpl
                    else copy.deepcopy(dict(tpl.graph_data or {}))
                )
            else:
                next_gdata = copy.deepcopy(dict(tpl.graph_data or {}))
            if has_before_tags:
                raw_before_tags = entry.get("before_tags")
                if raw_before_tags is None:
                    next_gdata.pop("tags", None)
                else:
                    next_gdata["tags"] = normalize_template_tags(raw_before_tags)
            tpl.graph_data = next_gdata
            flag_modified(tpl, "graph_data")
            reverted_template_spaces.add(
                "team" if tpl.space_type == "team" else "personal"
            )
            reverted_library_templates = True
            reverted_count += 1

        elif kind == "delete_template":
            before_tpl = entry.get("before_template")
            tpl_id = str(
                (before_tpl.get("id") if isinstance(before_tpl, dict) else None)
                or entry.get("template_id")
                or ""
            ).strip()
            if not tpl_id or not isinstance(before_tpl, dict):
                continue
            before_tpl_uid = str(before_tpl.get("user_id") or "").strip()
            if is_foreign_actor or bool(
                clean_actor and before_tpl_uid and clean_actor != before_tpl_uid
            ):
                skip_key = f"template:{tpl_id}"
                if skip_key not in skipped_recorded:
                    skipped_recorded.add(skip_key)
                    skipped.append(
                        {
                            "node_id": skip_key,
                            "title": "发起人模板",
                            "reason": "仅发起人本人可撤销模板删除，已跳过",
                        }
                    )
                has_actor_skipped = True
                continue
            if await db.get(WorkflowTemplate, tpl_id) is None:
                restored_sp = str(before_tpl.get("space_type") or "personal")
                restored_tpl = WorkflowTemplate(
                    id=tpl_id,
                    user_id=before_tpl.get("user_id"),
                    space_type=restored_sp,
                    name=str(before_tpl.get("name") or "未命名模板"),
                    description=str(before_tpl.get("description") or ""),
                    cover_url=before_tpl.get("cover_url"),
                    graph_data=copy.deepcopy(dict(before_tpl.get("graph_data") or {})),
                )
                db.add(restored_tpl)
                await db.flush()
                reverted_template_spaces.add(
                    "team" if restored_sp == "team" else "personal"
                )
                reverted_library_templates = True
                reverted_count += 1

        elif kind == "create_asset":
            linked_nid = str(entry.get("linked_node_id") or "").strip()
            if linked_nid and (
                linked_nid in conflicted_node_ids
                or linked_nid in conflicted_timeline_revs
                or linked_nid in skipped_created_node_ids
            ):
                continue
            ast_id = str(entry.get("asset_id") or "").strip()
            ast = await db.get(Asset, ast_id) if ast_id else None
            if ast is not None:
                if linked_nid and linked_nid not in removed_node_ids:
                    live_linked_nd = await db.get(CanvasNode, linked_nid)
                    if _is_asset_referenced_by_node_output(
                        ast, live_linked_nd, check_object_key=True
                    ):
                        continue
                elif not linked_nid and skipped_created_node_ids:
                    still_ref_skipped = False
                    for snid in skipped_created_node_ids:
                        if snid not in removed_node_ids:
                            s_nd = await db.get(CanvasNode, snid)
                            if _is_asset_referenced_by_node_output(
                                ast, s_nd, check_object_key=False
                            ):
                                still_ref_skipped = True
                                break
                    if still_ref_skipped:
                        continue
                ast_meta_c = dict(ast.meta or {})
                ast_uid = str(ast_meta_c.get("user_id") or "").strip()
                ast_foreign = is_foreign_actor or bool(
                    clean_actor and ast_uid and clean_actor != ast_uid
                )
                is_personal_or_detached_lib = not linked_nid and (
                    str(ast_meta_c.get("space_type") or "personal") != "team"
                    or ast.canvas_id != locked_run.canvas_id
                )
                if ast_foreign and is_personal_or_detached_lib:
                    skip_key = f"asset:{ast.id}"
                    if skip_key not in skipped_recorded:
                        skipped_recorded.add(skip_key)
                        skipped.append(
                            {
                                "node_id": skip_key,
                                "title": "发起人个人素材",
                                "reason": "仅发起人本人可撤销个人素材库变更，已跳过",
                            }
                        )
                    has_actor_skipped = True
                    continue
                owns_ast = (
                    ast.canvas_id == locked_run.canvas_id
                    or (run_uid_rev and ast_uid == run_uid_rev)
                    or (canvas is not None and canvas.user_id and ast_uid == canvas.user_id)
                )
                if owns_ast:
                    ast_sp_c = (
                        "team"
                        if str(ast_meta_c.get("space_type") or "personal") == "team"
                        else "personal"
                    )
                    if entry.get("created_storage_object"):
                        if ast.object_key and not str(ast.object_key).startswith("node/"):
                            pending_storage_deletes.append(str(ast.object_key))
                        for extra_key in list(entry.get("created_object_keys") or []):
                            ek = str(extra_key or "").strip()
                            if ek and not ek.startswith("node/"):
                                pending_storage_deletes.append(ek)
                    await db.delete(ast)
                    await db.flush()
                    if (
                        not ast_foreign
                        and entry.get("created_folder")
                        and entry.get("folder_name")
                    ):
                        fld_sp_c = str(entry.get("folder_space_type") or "personal")
                        fld_tid_c = (
                            str(entry.get("team_id") or ast_meta_c.get("team_id") or "").strip()
                            or None
                        )
                        await _cleanup_created_folder_if_empty(
                            db,
                            user_id=ast_uid or run_uid_rev,
                            folder_name=str(entry.get("folder_name") or ""),
                            space_type=fld_sp_c,
                            is_pg=is_pg,
                            team_id=fld_tid_c,
                        )
                        reverted_asset_spaces.add(
                            "team" if fld_sp_c == "team" else "personal"
                        )
                    reverted_asset_spaces.add(ast_sp_c)
                    reverted_library_assets = True
                    reverted_count += 1

        elif kind == "update_asset":
            ast_id = str(entry.get("asset_id") or "").strip()
            ast = await db.get(Asset, ast_id) if ast_id else None
            if ast is None:
                continue
            cur_ast_meta = dict(ast.meta or {})
            ast_uid_upd = str(cur_ast_meta.get("user_id") or "").strip()
            if is_foreign_actor or bool(
                clean_actor and ast_uid_upd and clean_actor != ast_uid_upd
            ):
                skip_key = f"asset:{ast.id}"
                if skip_key not in skipped_recorded:
                    skipped_recorded.add(skip_key)
                    skipped.append(
                        {
                            "node_id": skip_key,
                            "title": "发起人素材",
                            "reason": "仅发起人本人可撤销素材修改，已跳过",
                        }
                    )
                has_actor_skipped = True
                continue
            if ast.id in conflicted_asset_ids:
                skip_key = f"asset:{ast.id}"
                if skip_key not in skipped_recorded:
                    skipped_recorded.add(skip_key)
                    skipped.append(
                        {
                            "node_id": skip_key,
                            "title": str(cur_ast_meta.get("title") or ast.id),
                            "reason": "之后被手动修改过，已跳过",
                        }
                    )
                continue
            eff_uid_upd = clean_actor or ast_uid_upd or run_uid_rev
            before_meta = entry.get("before_meta")
            restored_meta = (
                copy.deepcopy(before_meta) if isinstance(before_meta, dict) else None
            )
            revoked_team_upd = False
            if (
                restored_meta is not None
                and str(restored_meta.get("space_type") or "personal") == "team"
            ):
                before_tid = str(restored_meta.get("team_id") or "").strip() or None
                if before_tid:
                    still_in_team = (
                        await is_team_member_or_owner(db, before_tid, eff_uid_upd)
                        if eff_uid_upd
                        else (await db.get(Team, before_tid)) is not None
                    )
                    if not still_in_team:
                        restored_meta["space_type"] = "personal"
                        restored_meta.pop("team_id", None)
                        revoked_team_upd = True
            if "before_canvas_id" in entry:
                before_cid = str(entry.get("before_canvas_id") or "").strip() or None
                if revoked_team_upd or not before_cid:
                    ast.canvas_id = None
                else:
                    before_cvs = await db.get(Canvas, before_cid)
                    if before_cvs is not None and (
                        not eff_uid_upd
                        or await has_canvas_access(db, before_cvs, eff_uid_upd)
                    ):
                        ast.canvas_id = before_cvs.id
                    else:
                        ast.canvas_id = None
                        if (
                            restored_meta is not None
                            and str(restored_meta.get("space_type") or "personal")
                            == "team"
                            and not restored_meta.get("team_id")
                            and (before_cvs is None or before_cvs.space_type == "team")
                        ):
                            restored_meta["space_type"] = "personal"
            elif revoked_team_upd:
                ast.canvas_id = None
            elif ast.canvas_id:
                cur_cvs_upd = await db.get(Canvas, ast.canvas_id)
                if cur_cvs_upd is None or (
                    eff_uid_upd
                    and not await has_canvas_access(db, cur_cvs_upd, eff_uid_upd)
                ):
                    ast.canvas_id = None
            if restored_meta is not None:
                ast.meta = restored_meta
                flag_modified(ast, "meta")
            await db.flush()
            if entry.get("created_folder") and entry.get("folder_name"):
                uid_for_fld = (
                    str(before_meta.get("user_id") or "").strip()
                    if isinstance(before_meta, dict)
                    else ""
                ) or run_uid_rev
                fld_sp_u = str(entry.get("folder_space_type") or "personal")
                fld_tid_u = (
                    str(entry.get("team_id") or cur_ast_meta.get("team_id") or "").strip() or None
                )
                await _cleanup_created_folder_if_empty(
                    db,
                    user_id=uid_for_fld,
                    folder_name=str(entry.get("folder_name") or ""),
                    space_type=fld_sp_u,
                    is_pg=is_pg,
                    team_id=fld_tid_u,
                )
                reverted_asset_spaces.add("team" if fld_sp_u == "team" else "personal")
            reverted_asset_spaces.add(
                "team"
                if str(cur_ast_meta.get("space_type") or "personal").strip().lower() == "team"
                else "personal"
            )
            if restored_meta is not None:
                reverted_asset_spaces.add(
                    "team"
                    if str(restored_meta.get("space_type") or "personal").strip().lower() == "team"
                    else "personal"
                )
            reverted_library_assets = True
            reverted_count += 1

        elif kind == "delete_asset":
            ast_id = str(entry.get("asset_id") or "").strip()
            ast = await db.get(Asset, ast_id) if ast_id else None
            if ast is None:
                continue
            cur_del_meta = dict(ast.meta or {})
            ast_uid_del = str(cur_del_meta.get("user_id") or "").strip()
            if is_foreign_actor or bool(
                clean_actor and ast_uid_del and clean_actor != ast_uid_del
            ):
                skip_key = f"asset:{ast.id}"
                if skip_key not in skipped_recorded:
                    skipped_recorded.add(skip_key)
                    skipped.append(
                        {
                            "node_id": skip_key,
                            "title": "发起人素材",
                            "reason": "仅发起人本人可撤销素材删除，已跳过",
                        }
                    )
                has_actor_skipped = True
                continue
            if ast.id in conflicted_asset_ids:
                skip_key = f"asset:{ast.id}"
                if skip_key not in skipped_recorded:
                    skipped_recorded.add(skip_key)
                    skipped.append(
                        {
                            "node_id": skip_key,
                            "title": str(cur_del_meta.get("title") or ast.id),
                            "reason": "之后被手动修改过，已跳过",
                        }
                    )
                continue
            eff_uid_del = clean_actor or ast_uid_del or run_uid_rev
            before_meta = entry.get("before_meta")
            if isinstance(before_meta, dict):
                restored_del_meta = copy.deepcopy(before_meta)
                revoked_team_del = False
                if str(restored_del_meta.get("space_type") or "personal") == "team":
                    before_tid_d = (
                        str(restored_del_meta.get("team_id") or "").strip() or None
                    )
                    if before_tid_d:
                        still_in_team_d = (
                            await is_team_member_or_owner(db, before_tid_d, eff_uid_del)
                            if eff_uid_del
                            else (await db.get(Team, before_tid_d)) is not None
                        )
                        if not still_in_team_d:
                            restored_del_meta["space_type"] = "personal"
                            restored_del_meta.pop("team_id", None)
                            revoked_team_del = True
                if "before_canvas_id" in entry:
                    before_cid_d = (
                        str(entry.get("before_canvas_id") or "").strip() or None
                    )
                    if revoked_team_del or not before_cid_d:
                        ast.canvas_id = None
                    else:
                        before_cvs_d = await db.get(Canvas, before_cid_d)
                        if before_cvs_d is not None and (
                            not eff_uid_del
                            or await has_canvas_access(db, before_cvs_d, eff_uid_del)
                        ):
                            ast.canvas_id = before_cvs_d.id
                        else:
                            ast.canvas_id = None
                            if (
                                str(restored_del_meta.get("space_type") or "personal")
                                == "team"
                                and not restored_del_meta.get("team_id")
                                and (
                                    before_cvs_d is None
                                    or before_cvs_d.space_type == "team"
                                )
                            ):
                                restored_del_meta["space_type"] = "personal"
                elif revoked_team_del:
                    ast.canvas_id = None
                elif ast.canvas_id:
                    cur_cvs_d = await db.get(Canvas, ast.canvas_id)
                    if cur_cvs_d is None or (
                        eff_uid_del
                        and not await has_canvas_access(db, cur_cvs_d, eff_uid_del)
                    ):
                        ast.canvas_id = None
                        if (
                            str(restored_del_meta.get("space_type") or "personal")
                            == "team"
                            and not restored_del_meta.get("team_id")
                        ):
                            restored_del_meta["space_type"] = "personal"
                ast.meta = restored_del_meta
                flag_modified(ast, "meta")
                await db.flush()
                reverted_asset_spaces.add(
                    "team"
                    if str(restored_del_meta.get("space_type") or "personal") == "team"
                    else "personal"
                )
                reverted_library_assets = True
                reverted_count += 1

        elif kind == "manage_asset_folder":
            action_f = str(entry.get("action") or "").strip().lower()
            uid_f = str(entry.get("user_id") or run_uid_rev or "").strip()
            folder_name_f = str(entry.get("folder_name") or "").strip()
            raw_sp_f = str(entry.get("space_type") or "personal").strip().lower()
            eff_sp_f = raw_sp_f if raw_sp_f in ("personal", "team") else "personal"
            if is_foreign_actor or bool(
                clean_actor and uid_f and clean_actor != uid_f
            ):
                skip_key = f"folder:{eff_sp_f}"
                if skip_key not in skipped_recorded:
                    skipped_recorded.add(skip_key)
                    skipped.append(
                        {
                            "node_id": skip_key,
                            "title": "发起人素材目录",
                            "reason": "仅发起人本人可撤销素材目录变更，已跳过",
                        }
                    )
                has_actor_skipped = True
                continue
            tid_f = str(entry.get("team_id") or "").strip() or None
            if action_f == "create":
                if entry.get("created_new", True) and uid_f and folder_name_f:
                    removed_empty = await _cleanup_created_folder_if_empty(
                        db,
                        user_id=uid_f,
                        folder_name=folder_name_f,
                        space_type=eff_sp_f,
                        is_pg=is_pg,
                        team_id=tid_f,
                    )
                    if removed_empty:
                        reverted_asset_spaces.add(eff_sp_f)
                        reverted_library_assets = True
                        reverted_count += 1
            elif action_f == "delete" and folder_name_f:
                restored_folder_any = False
                if entry.get("had_pref_entry") and uid_f:
                    import inspect as _inspect

                    ensure_params = _inspect.signature(ensure_user_asset_folder).parameters
                    if "team_id" in ensure_params:
                        try:
                            _, created_back = await ensure_user_asset_folder(
                                db,
                                uid_f,
                                folder_name_f,
                                space_type=eff_sp_f,
                                team_id=tid_f,
                                commit=False,
                            )
                            if created_back:
                                restored_folder_any = True
                        except ValueError:
                            pass
                    else:
                        u_stmt = (
                            select(User)
                            .where(User.id == uid_f)
                            .execution_options(populate_existing=True)
                        )
                        if is_pg:
                            u_stmt = u_stmt.with_for_update()
                        u_row = await db.scalar(u_stmt)
                        if u_row is not None:
                            prefs = dict(u_row.preferences or {})
                            by_space = dict(prefs.get("asset_folders") or {})
                            pref_key = _asset_folder_pref_key(eff_sp_f, tid_f)
                            cur_f = list(by_space.get(pref_key) or [])
                            if folder_name_f not in cur_f:
                                cur_f.append(folder_name_f)
                                by_space[pref_key] = cur_f
                                prefs["asset_folders"] = by_space
                                u_row.preferences = prefs
                                flag_modified(u_row, "preferences")
                                restored_folder_any = True
                for aff_aid in list(entry.get("affected_asset_ids") or []):
                    aff_ast = await db.get(Asset, str(aff_aid))
                    if aff_ast is not None:
                        ameta = dict(aff_ast.meta or {})
                        if aff_ast.id in conflicted_asset_ids:
                            skip_key = f"asset:{aff_ast.id}"
                            if skip_key not in skipped_recorded:
                                skipped_recorded.add(skip_key)
                                skipped.append(
                                    {
                                        "node_id": skip_key,
                                        "title": str(ameta.get("title") or aff_ast.id),
                                        "reason": "之后被手动修改过，已跳过",
                                    }
                                )
                            continue
                        if (
                            ameta.get("folder") is None
                            and str(ameta.get("space_type") or "personal") == eff_sp_f
                            and not ameta.get("deleted_from_library")
                        ):
                            ameta["folder"] = folder_name_f
                            aff_ast.meta = ameta
                            flag_modified(aff_ast, "meta")
                            restored_folder_any = True
                if restored_folder_any or entry.get("had_pref_entry"):
                    reverted_asset_spaces.add(eff_sp_f)
                    reverted_library_assets = True
                    reverted_count += 1

        elif kind in ("upsert_character_card", "delete_character_card"):
            if entry.get("scope") == "folder" and entry.get("folder_id"):
                fld_id = str(entry["folder_id"])
                fld_stmt = (
                    select(CanvasFolder)
                    .where(CanvasFolder.id == fld_id)
                    .execution_options(populate_existing=True)
                )
                if is_pg:
                    fld_stmt = fld_stmt.with_for_update()
                fld = await db.scalar(fld_stmt)
                if fld is not None:
                    if clean_actor:
                        can_edit_fld, _ = await resolve_folder_access(db, fld, clean_actor)
                        if not can_edit_fld:
                            skip_key = f"character_cards:{fld.id}:{entry.get('card_id') or ''}"
                            if skip_key not in skipped_recorded:
                                skipped_recorded.add(skip_key)
                                skipped.append(
                                    {
                                        "node_id": skip_key,
                                        "title": "项目角色卡",
                                        "reason": "当前无该项目文件夹编辑权限，已跳过",
                                    }
                                )
                            has_actor_skipped = True
                            continue
                    f_settings = dict(fld.settings or {})
                    cur_f_cards = [
                        dict(c)
                        for c in list(f_settings.get("character_cards") or [])
                        if isinstance(c, dict)
                    ]
                    expected_card_ts_f = str(entry.get("after_updated_at") or "").strip()
                    card_id_f = str(entry.get("card_id") or "").strip()
                    if kind == "upsert_character_card" and expected_card_ts_f and card_id_f:
                        cur_match_f = next(
                            (
                                c
                                for c in cur_f_cards
                                if str(c.get("id") or "").strip() == card_id_f
                            ),
                            None,
                        )
                        if entry.get("before_card") is None and cur_match_f is None:
                            continue
                        cur_ts_f = (
                            str(cur_match_f.get("updated_at") or "").strip()
                            if isinstance(cur_match_f, dict)
                            else ""
                        )
                        if (
                            cur_match_f is None and isinstance(entry.get("before_card"), dict)
                        ) or (cur_match_f is not None and cur_ts_f != expected_card_ts_f):
                            card_title = str(
                                (cur_match_f or {}).get("name")
                                or (entry.get("before_card") or {}).get("name")
                                or card_id_f
                                or "角色卡"
                            )
                            skip_key = f"character_card:{fld.id}:{card_id_f}"
                            if skip_key not in skipped_recorded:
                                skipped_recorded.add(skip_key)
                                skipped.append(
                                    {
                                        "node_id": skip_key,
                                        "title": f"角色卡「{card_title}」",
                                        "reason": "之后被手动修改过，已跳过",
                                    }
                                )
                            continue
                    updated_f_cards, conflicted_f_card = _revert_character_cards_diff(
                        cur_f_cards, entry
                    )
                    if conflicted_f_card:
                        card_title = str(
                            (entry.get("before_card") or {}).get("name")
                            or entry.get("card_id")
                            or "角色卡"
                        )
                        skip_key = f"character_card:{fld.id}:{entry.get('card_id') or card_title}"
                        if skip_key not in skipped_recorded:
                            skipped_recorded.add(skip_key)
                            skipped.append(
                                {
                                    "node_id": skip_key,
                                    "title": f"角色卡「{card_title}」",
                                    "reason": "原角色名已被其他角色卡占用，已跳过",
                                }
                            )
                        continue
                    f_settings["character_cards"] = updated_f_cards
                    fld.settings = f_settings
                    flag_modified(fld, "settings")
                    reverted_folder_cards[fld.id] = updated_f_cards
                    reverted_count += 1
            elif canvas is not None:
                c_settings = dict(canvas.settings or {})
                cur_c_cards = [
                    dict(c)
                    for c in list(c_settings.get("character_cards") or [])
                    if isinstance(c, dict)
                ]
                expected_card_ts_c = str(entry.get("after_updated_at") or "").strip()
                card_id_c = str(entry.get("card_id") or "").strip()
                if kind == "upsert_character_card" and expected_card_ts_c and card_id_c:
                    cur_match_c = next(
                        (
                            c
                            for c in cur_c_cards
                            if str(c.get("id") or "").strip() == card_id_c
                        ),
                        None,
                    )
                    if entry.get("before_card") is None and cur_match_c is None:
                        continue
                    cur_ts_c = (
                        str(cur_match_c.get("updated_at") or "").strip()
                        if isinstance(cur_match_c, dict)
                        else ""
                    )
                    if (
                        cur_match_c is None and isinstance(entry.get("before_card"), dict)
                    ) or (cur_match_c is not None and cur_ts_c != expected_card_ts_c):
                        card_title = str(
                            (cur_match_c or {}).get("name")
                            or (entry.get("before_card") or {}).get("name")
                            or card_id_c
                            or "角色卡"
                        )
                        skip_key = f"character_card:{canvas.id}:{card_id_c}"
                        if skip_key not in skipped_recorded:
                            skipped_recorded.add(skip_key)
                            skipped.append(
                                {
                                    "node_id": skip_key,
                                    "title": f"角色卡「{card_title}」",
                                    "reason": "之后被手动修改过，已跳过",
                                }
                            )
                        continue
                updated_c_cards, conflicted_c_card = _revert_character_cards_diff(
                    cur_c_cards, entry
                )
                if conflicted_c_card:
                    card_title = str(
                        (entry.get("before_card") or {}).get("name")
                        or entry.get("card_id")
                        or "角色卡"
                    )
                    skip_key = f"character_card:{canvas.id}:{entry.get('card_id') or card_title}"
                    if skip_key not in skipped_recorded:
                        skipped_recorded.add(skip_key)
                        skipped.append(
                            {
                                "node_id": skip_key,
                                "title": f"角色卡「{card_title}」",
                                "reason": "原角色名已被其他角色卡占用，已跳过",
                            }
                        )
                    continue
                c_settings["character_cards"] = updated_c_cards
                canvas.settings = c_settings
                flag_modified(canvas, "settings")
                reverted_canvas_cards = updated_c_cards
                reverted_count += 1

        if reverted_count > prev_reverted_count and ekey not in already_reverted_ids:
            already_reverted_ids.add(ekey)
            reverted_entry_ids_list.append(ekey)
            reverted_ids_changed = True

    should_mark_reverted = (
        not has_actor_skipped and not has_remaining_pending_confirmations
    )
    if reverted_ids_changed:
        state["reverted_entry_ids"] = reverted_entry_ids_list
    if should_mark_reverted:
        state["reverted"] = True
    if should_mark_reverted or reverted_ids_changed or cancelled_confirmations:
        locked_run.state = state
        flag_modified(locked_run, "state")

    if should_mark_reverted:
        # Persist `reverted: True` on assistant Message(s) belonging to this Run
        if locked_run.thread_id:
            thread_msgs = list(
                (
                    await db.scalars(
                        select(Message).where(
                            Message.thread_id == locked_run.thread_id,
                            Message.sender_role == "assistant",
                        )
                    )
                ).all()
            )
            for tm in thread_msgs:
                mmeta = dict(tm.metadata_json or {})
                if mmeta.get("run_id") == locked_run.id:
                    mmeta["reverted"] = True
                    tm.metadata_json = mmeta
                    flag_modified(tm, "metadata_json")

    from app.agents.character_cards import merge_production_bible

    sibling_cids_by_folder: dict[str, list[str]] = {}
    sibling_settings_by_cid: dict[str, dict[str, Any]] = {}
    for fld_id in set(reverted_folder_cards.keys()) | set(reverted_folder_bibles.keys()):
        sib_rows = list(
            (
                await db.execute(
                    select(Canvas.id, Canvas.settings).where(Canvas.folder_id == fld_id)
                )
            ).all()
        )
        sibling_cids_by_folder[fld_id] = [str(r[0]) for r in sib_rows if r[0]]
        for r_cid, r_set in sib_rows:
            if r_cid:
                sibling_settings_by_cid[str(r_cid)] = (
                    dict(r_set) if isinstance(r_set, dict) else {}
                )

    effective_pb_events: dict[str, tuple[dict[str, Any] | None, str | None]] = {}
    if has_reverted_bible or reverted_folder_bibles:
        cur_canvas_folder_pb: Any = None
        if canvas is not None and canvas.folder_id:
            if canvas.folder_id in reverted_folder_bibles:
                cur_canvas_folder_pb = reverted_folder_bibles[canvas.folder_id]
            else:
                fld_for_rev = await db.get(CanvasFolder, canvas.folder_id)
                if fld_for_rev is not None and isinstance(fld_for_rev.settings, dict):
                    cur_canvas_folder_pb = fld_for_rev.settings.get("production_bible")

        if has_reverted_bible and locked_run.canvas_id:
            eff_main_pb = merge_production_bible(cur_canvas_folder_pb, reverted_bible_val)
            main_fld_id = (
                canvas.folder_id
                if (canvas is not None and canvas.folder_id in reverted_folder_bibles)
                else None
            )
            effective_pb_events[locked_run.canvas_id] = (eff_main_pb, main_fld_id)

        cur_main_canvas_pb = (
            reverted_bible_val
            if has_reverted_bible
            else (
                (canvas.settings or {}).get("production_bible")
                if canvas is not None
                else None
            )
        )
        for fld_id, f_bible in reverted_folder_bibles.items():
            main_cid_for_fld = (
                [locked_run.canvas_id]
                if (locked_run.canvas_id and canvas is not None and canvas.folder_id == fld_id)
                else []
            )
            targets = list(
                dict.fromkeys([*main_cid_for_fld, *sibling_cids_by_folder.get(fld_id, [])])
            )
            for target_cid in targets:
                if not target_cid:
                    continue
                if target_cid == locked_run.canvas_id:
                    eff_c_pb = cur_main_canvas_pb
                    eff_f_pb = (
                        f_bible
                        if (canvas is None or canvas.folder_id in (None, fld_id))
                        else cur_canvas_folder_pb
                    )
                else:
                    eff_c_pb = sibling_settings_by_cid.get(target_cid, {}).get(
                        "production_bible"
                    )
                    eff_f_pb = f_bible
                effective_pb_events[target_cid] = (
                    merge_production_bible(eff_f_pb, eff_c_pb),
                    fld_id,
                )

    await db.commit()

    if pending_storage_deletes:
        try:
            storage = get_storage_provider()
        except Exception:
            storage = None
        if storage is not None:
            # Pass 1: Run all DB reference-check SELECTs first, then release read-only tx BEFORE storage.delete I/O
            remaining_canvas_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode).where(CanvasNode.canvas_id == locked_run.canvas_id)
                    )
                ).all()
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
                            th_vk = extract_storage_object_key(
                                str(r_ver["thumbnail_url"]), storage=storage
                            )
                            if th_vk:
                                referenced_keys.add(th_vk)

            safe_delete_keys: list[str] = []
            for del_key in dict.fromkeys(pending_storage_deletes):
                norm_del_key = (
                    extract_storage_object_key(object_key=del_key, storage=storage) or del_key
                )
                if del_key in referenced_keys or norm_del_key in referenced_keys:
                    continue
                other_ast = await db.scalar(
                    select(Asset.id).where(Asset.object_key == del_key).limit(1)
                )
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
                    extract_storage_object_key(str(cand_url), storage=storage)
                    in (del_key, norm_del_key)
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
    if reverted_library_assets:
        for ev_asset_space in sorted(reverted_asset_spaces or {"personal"}):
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

    if reverted_library_templates:
        for ev_tpl_space in sorted(reverted_template_spaces or {"personal"}):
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

    if reverted_comments is not None:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.comments.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={"items": reverted_comments},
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

    if reverted_canvas_cards is not None:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.character_cards.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={"scope": "canvas", "items": reverted_canvas_cards},
            ),
        )

    for fld_id, f_cards in reverted_folder_cards.items():
        main_cid_for_fld = (
            [locked_run.canvas_id]
            if (locked_run.canvas_id and canvas is not None and canvas.folder_id == fld_id)
            else []
        )
        targets = list(
            dict.fromkeys([*main_cid_for_fld, *sibling_cids_by_folder.get(fld_id, [])])
        )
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

    if upserted_nodes or upserted_edges or reverted_canvas_title is not None:
        patch_data: dict[str, Any] = {
            "actor": "agent",
            "run_id": locked_run.id,
            "nodes": [serialize_node_for_sse(n) for n in upserted_nodes.values()],
            "edges": [serialize_edge_for_sse(e) for e in upserted_edges.values()],
        }
        if reverted_canvas_title is not None:
            patch_data["canvas_title"] = reverted_canvas_title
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
    if removed_node_ids or removed_edge_ids:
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
                    "node_ids": removed_node_ids,
                    "edge_ids": removed_edge_ids,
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
                    "reverted": reverted_count,
                    "skipped": skipped,
                },
            ),
        )
    return {"run_id": locked_run.id, "reverted": reverted_count, "skipped": skipped}
