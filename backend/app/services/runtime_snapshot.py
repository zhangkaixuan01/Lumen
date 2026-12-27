"""Canvas Runtime Snapshot assembly service (strictly read-only)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.character_cards import merge_production_bible
from app.agents.context import (
    get_zone1_token_estimates,
    project_thread_context_tokens,
    resolve_compact_spec,
)
from app.agents.ops.changeset import is_mcp_confirm_executing_stale
from app.models.canvas import Canvas
from app.models.direct_job import DirectJob
from app.models.folder import CanvasFolder
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.schemas.canvas import MessageRead, ThreadRead


def _is_confirm_visible_to_user(
    cfm: dict[str, Any],
    *,
    run_requester_user_id: str | None,
    current_user_id: str | None,
) -> bool:
    """Enforce requester privacy isolation on pending confirmation cards in shared team canvases."""
    if not current_user_id:
        return True
    kind = str(cfm.get("kind") or "delete_nodes").strip().lower()
    explicit_req_uid = str(cfm.get("requester_user_id") or "").strip() or None
    if explicit_req_uid is not None:
        return explicit_req_uid == current_user_id
    if kind in ("delete_assets", "delete_templates", "mcp_tool_call"):
        fallback_req_uid = str(run_requester_user_id or "").strip() or None
        return bool(fallback_req_uid and fallback_req_uid == current_user_id)
    return True


def _project_snapshot_confirm_item(
    c: dict[str, Any],
    *,
    run_id: str,
    thread_id: str | None,
) -> dict[str, Any]:
    """Read-only projection resetting stale (`>= 45s`) `executing` cards to `pending` on snapshot."""
    if c.get("status") == "executing" and is_mcp_confirm_executing_stale(c):
        return {**c, "status": "pending", "run_id": run_id, "thread_id": thread_id}
    return {**c, "run_id": run_id, "thread_id": thread_id}


@dataclass(slots=True)
class _RunSummaryRow:
    id: str
    thread_id: str | None
    status: str
    goal: str
    summary: str | None
    reverted: bool
    pending_confirmations: list[Any]
    requester_user_id: str | None
    active_state: dict[str, Any] | None = None


async def build_canvas_runtime_snapshot(
    db: AsyncSession,
    canvas: Canvas,
    current_user_id: str | None = None,
    *,
    preloaded_threads: Sequence[Thread] | None = None,
    preloaded_perm_meta: dict[str, Any] | None = None,
    graph_preloaded: bool = False,
    as_models: bool = False,
    messages_limit: int | None = None,
    pre_captured_stream_id: str | None = None,
) -> dict[str, Any]:
    """Hydrate threads, messages, active/recent AgentRuns, pending confirmations & stream cursor atomically."""
    from app.core import redis as redis_events
    from app.models.collaboration import EditPermissionRequest
    from app.services.access_metadata import resolve_canvas_permission_metadata
    from app.services.canvas_access import (
        get_cached_folder,
        resolve_folder_access,
    )

    canvas_id = canvas.id
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    # Capture Redis Stream cursor BEFORE querying DB so zero events published mid-query are missed!
    latest_stream_id = (
        pre_captured_stream_id if pre_captured_stream_id else await redis_events.get_latest_stream_id(canvas_id)
    )

    threads = (
        list(preloaded_threads)
        if preloaded_threads is not None
        else list(
            (
                await db.scalars(select(Thread).where(Thread.canvas_id == canvas_id).order_by(Thread.created_at.asc()))
            ).all()
        )
    )
    thread_ids = [t.id for t in threads]
    messages_by_thread: dict[str, list[Any]] = {tid: [] for tid in thread_ids}
    messages_has_more_by_thread: dict[str, bool] = {tid: False for tid in thread_ids}
    messages_oldest_id_by_thread: dict[str, str | None] = {tid: None for tid in thread_ids}
    if thread_ids:
        if messages_limit is not None and messages_limit > 0:
            rn = (
                func.row_number()
                .over(
                    partition_by=Message.thread_id,
                    order_by=(Message.created_at.desc(), Message.id.desc()),
                )
                .label("_rn")
            )
            ranked_subq = select(Message.id.label("_mid"), rn).where(Message.thread_id.in_(thread_ids)).subquery()
            msgs_desc = (
                await db.scalars(
                    select(Message)
                    .join(ranked_subq, Message.id == ranked_subq.c._mid)
                    .where(ranked_subq.c._rn <= messages_limit + 1)
                    .order_by(
                        Message.thread_id.asc(),
                        Message.created_at.desc(),
                        Message.id.desc(),
                    )
                )
            ).all()
            grouped_desc: dict[str, list[Message]] = {tid: [] for tid in thread_ids}
            for m in msgs_desc:
                grouped_desc.setdefault(m.thread_id, []).append(m)
            for tid, bucket in grouped_desc.items():
                if len(bucket) > messages_limit:
                    messages_has_more_by_thread[tid] = True
                    bucket = bucket[:messages_limit]
                bucket.reverse()
                if bucket:
                    messages_oldest_id_by_thread[tid] = bucket[0].id
                messages_by_thread[tid] = [
                    MessageRead.model_validate(m)
                    if as_models
                    else MessageRead.model_validate(m).model_dump(mode="json")
                    for m in bucket
                ]
        else:
            msgs = (
                await db.scalars(
                    select(Message)
                    .where(Message.thread_id.in_(thread_ids))
                    .order_by(Message.created_at.asc(), Message.id.asc())
                )
            ).all()
            for m in msgs:
                if messages_oldest_id_by_thread.get(m.thread_id) is None:
                    messages_oldest_id_by_thread[m.thread_id] = m.id
                m_val = MessageRead.model_validate(m)
                messages_by_thread.setdefault(m.thread_id, []).append(
                    m_val if as_models else m_val.model_dump(mode="json")
                )

    active_statuses = ("planning", "running", "waiting_generation", "waiting_approval")
    recent_run_rows: list[_RunSummaryRow] = []
    if is_pg:
        pg_summary_cols = (
            AgentRun.id,
            AgentRun.thread_id,
            AgentRun.status,
            AgentRun.goal,
            AgentRun.summary,
            AgentRun.state["reverted"].label("st_reverted"),
            AgentRun.state["pending_confirmations"].label("st_pending_confirmations"),
            AgentRun.state.op("->")("run_config").op("->>")("requester_user_id").label("st_req_uid"),
        )
        pg_rows = list(
            (
                await db.execute(
                    select(*pg_summary_cols)
                    .where(AgentRun.canvas_id == canvas_id)
                    .order_by(AgentRun.created_at.desc())
                    .limit(15)
                )
            ).all()
        )
        seen_pg_ids = [str(row.id) for row in pg_rows]
        extra_pg_stmt = (
            select(*pg_summary_cols)
            .where(
                AgentRun.canvas_id == canvas_id,
                AgentRun.status.in_(active_statuses),
            )
            .order_by(AgentRun.created_at.desc())
        )
        if seen_pg_ids:
            extra_pg_stmt = extra_pg_stmt.where(AgentRun.id.notin_(seen_pg_ids))
        extra_pg_rows = list((await db.execute(extra_pg_stmt)).all())
        if extra_pg_rows:
            pg_rows.extend(extra_pg_rows)
        active_ids = [str(row.id) for row in pg_rows if row.status in active_statuses]
        active_state_map: dict[str, dict[str, Any]] = {}
        if active_ids:
            active_proj_rows = (
                await db.execute(
                    select(
                        AgentRun.id,
                        AgentRun.state["steps"].label("st_steps"),
                        AgentRun.state["pending_confirmations"].label("st_pending_confirmations"),
                        AgentRun.state["cost"].label("st_cost"),
                        AgentRun.state["queued_steers"].label("st_queued_steers"),
                        AgentRun.state["client_actions"].label("st_client_actions"),
                        AgentRun.state["suggestions"].label("st_suggestions"),
                        AgentRun.state.op("->>")("partial_thinking").label("st_partial_thinking"),
                        AgentRun.state.op("->>")("partial_text").label("st_partial_text"),
                        AgentRun.state.op("->>")("approval_plan_note").label("st_approval_plan_note"),
                        AgentRun.state["run_config"].label("st_run_config"),
                    ).where(AgentRun.id.in_(active_ids))
                )
            ).all()
            for arow in active_proj_rows:
                active_state_map[str(arow.id)] = {
                    "steps": arow.st_steps if isinstance(arow.st_steps, list) else [],
                    "pending_confirmations": (
                        arow.st_pending_confirmations if isinstance(arow.st_pending_confirmations, list) else []
                    ),
                    "cost": arow.st_cost,
                    "queued_steers": (arow.st_queued_steers if isinstance(arow.st_queued_steers, list) else []),
                    "client_actions": (arow.st_client_actions if isinstance(arow.st_client_actions, list) else []),
                    "suggestions": (arow.st_suggestions if isinstance(arow.st_suggestions, list) else []),
                    "partial_thinking": str(arow.st_partial_thinking or ""),
                    "partial_text": str(arow.st_partial_text or ""),
                    "approval_plan_note": str(getattr(arow, "st_approval_plan_note", None) or ""),
                    "run_config": (arow.st_run_config if isinstance(arow.st_run_config, dict) else {}),
                }
        for row in pg_rows:
            rid = str(row.id)
            pc = row.st_pending_confirmations
            recent_run_rows.append(
                _RunSummaryRow(
                    id=rid,
                    thread_id=row.thread_id,
                    status=row.status,
                    goal=row.goal,
                    summary=row.summary,
                    reverted=bool(row.st_reverted),
                    pending_confirmations=list(pc) if isinstance(pc, list) else [],
                    requester_user_id=str(row.st_req_uid or "").strip() or None,
                    active_state=active_state_map.get(rid),
                )
            )
    else:
        recent_runs = list(
            (
                await db.scalars(
                    select(AgentRun)
                    .where(AgentRun.canvas_id == canvas_id)
                    .order_by(AgentRun.created_at.desc())
                    .limit(15)
                )
            ).all()
        )
        seen_run_ids = [r.id for r in recent_runs]
        extra_active_stmt = (
            select(AgentRun)
            .where(
                AgentRun.canvas_id == canvas_id,
                AgentRun.status.in_(active_statuses),
            )
            .order_by(AgentRun.created_at.desc())
        )
        if seen_run_ids:
            extra_active_stmt = extra_active_stmt.where(AgentRun.id.notin_(seen_run_ids))
        extra_active_runs = list((await db.scalars(extra_active_stmt)).all())
        if extra_active_runs:
            recent_runs.extend(extra_active_runs)
        for r in recent_runs:
            rst = dict(r.state or {})
            r_run_cfg = rst.get("run_config") if isinstance(rst.get("run_config"), dict) else {}
            pc = rst.get("pending_confirmations")
            recent_run_rows.append(
                _RunSummaryRow(
                    id=r.id,
                    thread_id=r.thread_id,
                    status=r.status,
                    goal=r.goal,
                    summary=r.summary,
                    reverted=bool(rst.get("reverted", False)),
                    pending_confirmations=list(pc) if isinstance(pc, list) else [],
                    requester_user_id=str(r_run_cfg.get("requester_user_id") or "").strip() or None,
                    active_state=rst if r.status in active_statuses else None,
                )
            )

    # Read-only snapshot: never mutate Run/Task/Node state on GET /bootstrap or GET /runtime!
    # Orphan cleanup is exclusively owned by leader-locked `cron_recover_orphaned_work`.

    run_thread_map = {r.id: r.thread_id for r in recent_run_rows}
    latest_run = recent_run_rows[0] if recent_run_rows else None
    active_runs = [
        r for r in recent_run_rows if r.status in ("planning", "running", "waiting_generation", "waiting_approval")
    ]
    run_ids_for_tasks = {r.id for r in active_runs}
    if latest_run is not None:
        run_ids_for_tasks.add(latest_run.id)

    tasks_out: list[dict[str, Any]] = []
    task_cond = and_(TaskItem.canvas_id == canvas_id, TaskItem.status.in_(("running", "ready")))
    if run_ids_for_tasks:
        task_cond = or_(TaskItem.run_id.in_(list(run_ids_for_tasks)), task_cond)
    raw_t_items = (
        await db.scalars(select(TaskItem).where(task_cond).order_by(TaskItem.created_at.asc(), TaskItem.id.asc()))
    ).all()
    t_items = [
        ti
        for ti in raw_t_items
        if (
            ti.run_id in run_ids_for_tasks
            or ti.status == "running"
            or (
                ti.status == "ready"
                and isinstance(ti.result_payload, dict)
                and bool(ti.result_payload.get("stop_after_land"))
                and bool(ti.result_payload.get("provider_task_id"))
            )
        )
    ]
    missing_rids = list(
        dict.fromkeys(
            ti.run_id
            for ti in t_items
            if ti.run_id
            and ti.run_id not in run_thread_map
            and not (isinstance(ti.result_payload, dict) and ti.result_payload.get("thread_id"))
        )
    )
    if missing_rids:
        extra_run_rows = (
            await db.execute(select(AgentRun.id, AgentRun.thread_id).where(AgentRun.id.in_(missing_rids)))
        ).all()
        for er_id, er_tid in extra_run_rows:
            run_thread_map[str(er_id)] = er_tid
    for ti in t_items:
        meta = dict(ti.result_payload or {})
        live_fields = {}
        if ti.status in ("ready", "running"):
            # Same projection as task.item.updated. Never start the clock at
            # task creation: it may have waited for user approval for hours.
            for field in ("started_at", "stage", "status_message"):
                value = meta.get(field)
                if isinstance(value, str) and value.strip():
                    live_fields[field] = value.strip()
        tasks_out.append(
            {
                "id": ti.id,
                "run_id": ti.run_id,
                "thread_id": meta.get("thread_id") or run_thread_map.get(ti.run_id),
                "title": ti.title,
                "assigned_agent": ti.assigned_agent,
                "agent_name": meta.get("agent_name", "Agent"),
                "agent_color": meta.get("agent_color", "#5E63F0"),
                "agent_role": meta.get("agent_role", ""),
                "target_node_id": ti.target_node_id,
                "status": ti.status,
                "progress": ti.progress,
                **live_fields,
                "error": ti.error_message,
                "awaiting_approval": ti.status == "pending" and bool(meta.get("awaiting_approval")),
                "superseded_unapproved": bool(meta.get("superseded_unapproved")),
                "graceful_landing": bool(meta.get("stop_after_land"))
                and (ti.status == "running" or (ti.status == "ready" and bool(meta.get("provider_task_id")))),
                "estimated_cny": float(meta.get("estimated_cny") or 0.0),
                "modality": meta.get("modality") or (ti.assigned_agent or "").removesuffix("_agent") or None,
                "model_spec": meta.get("model_spec"),
                "params": meta.get("params") if isinstance(meta.get("params"), dict) else None,
                "depends_on": list(ti.depends_on or []),
            }
        )

    # Manual generation has no TaskItem. Only bootstrap needs the reservation
    # time for active cards. Do not load the graph on runtime-only requests.
    direct_starts: dict[str, str] = {}
    if graph_preloaded:
        active_ids = {n.id for n in canvas.nodes if n.status in ("queued", "generating")}
        active_ids.difference_update(t.target_node_id for t in t_items if t.status in ("ready", "running"))
        if active_ids:
            rows = await db.execute(
                select(DirectJob.node_id, DirectJob.created_at).where(
                    DirectJob.node_id.in_(active_ids), DirectJob.status.in_(("queued", "running"))
                )
            )
            for node_id, created in rows:
                if node_id:
                    direct_starts[node_id] = (created if created.tzinfo else created.replace(tzinfo=UTC)).isoformat()

    active_runs_payload: list[dict[str, Any]] = []
    for ar in active_runs:
        ar_state = dict(ar.active_state or {})
        pending_items = [
            ti for ti in tasks_out if ti.get("run_id") == ar.id and ti.get("status") in ("pending", "ready", "running")
        ]
        if ar.status == "waiting_approval":
            scoped_items = [ti for ti in pending_items if ti.get("awaiting_approval")] or [
                ti for ti in pending_items if ti.get("status") in ("pending", "ready")
            ]
        else:
            scoped_items = pending_items
        p_titles = [ti["title"] for ti in scoped_items]
        p_ids = [ti["id"] for ti in scoped_items]
        ar_req_uid = ar.requester_user_id
        ar_cfms = [
            _project_snapshot_confirm_item(c, run_id=ar.id, thread_id=ar.thread_id)
            for c in list(ar_state.get("pending_confirmations") or [])
            if isinstance(c, dict)
            and c.get("status") in ("pending", "executing")
            and _is_confirm_visible_to_user(
                c,
                run_requester_user_id=ar_req_uid,
                current_user_id=current_user_id,
            )
        ]
        ar_steers = [
            {
                **s,
                "run_id": s.get("run_id") or ar.id,
                "thread_id": s.get("thread_id") or ar.thread_id,
            }
            for s in list(ar_state.get("queued_steers") or [])
            if isinstance(s, dict)
        ]
        run_entry: dict[str, Any] = {
            "id": ar.id,
            "thread_id": ar.thread_id,
            "goal": ar.goal,
            "summary": ar.summary,
            "status": ar.status,
            "steps": list(ar_state.get("steps") or []),
            "pending_confirmations": ar_cfms,
            "cost": ar_state.get("cost"),
            "queued_steers": ar_steers,
            "waiting_titles": p_titles,
            "pending_titles": p_titles,
            "pending_task_ids": p_ids,
            "client_actions": list(ar_state.get("client_actions") or []),
            "suggestions": list(ar_state.get("suggestions") or []),
            "partial_thinking": str(ar_state.get("partial_thinking") or ""),
            "partial_text": str(ar_state.get("partial_text") or ""),
        }
        if ar.status == "waiting_approval":
            run_entry["approval_plan_note"] = str(ar_state.get("approval_plan_note") or "")
            run_entry["estimated_cny"] = round(
                sum(float(ti.get("estimated_cny") or 0.0) for ti in scoped_items),
                4,
            )
            run_entry["tasks"] = scoped_items
        active_runs_payload.append(run_entry)

    # Collect unresolved (`status in ("pending", "executing")`) confirmations across ALL recent runs
    all_pending_confirmations: list[dict[str, Any]] = []
    seen_cfm_ids: set[str] = set()
    for r in recent_run_rows:
        if r.reverted or r.status == "cancelled":
            continue
        r_req_uid = r.requester_user_id
        for c in r.pending_confirmations:
            if not isinstance(c, dict):
                continue
            req_id = str(c.get("request_id") or "")
            if (
                c.get("status") in ("pending", "executing")
                and req_id
                and req_id not in seen_cfm_ids
                and _is_confirm_visible_to_user(
                    c,
                    run_requester_user_id=r_req_uid,
                    current_user_id=current_user_id,
                )
            ):
                seen_cfm_ids.add(req_id)
                all_pending_confirmations.append(_project_snapshot_confirm_item(c, run_id=r.id, thread_id=r.thread_id))

    compact_spec = resolve_compact_spec(None)
    sys_tokens, tools_tokens = get_zone1_token_estimates()
    summaries_map = dict((canvas.settings or {}).get("thread_summaries") or {})
    thread_context_usage: dict[str, dict[str, Any]] = {}
    for tid in thread_ids:
        entry = dict(summaries_map.get(tid) or {})
        msg_toks = int(entry.get("last_tokens") or 0)
        has_msgs = bool(messages_has_more_by_thread.get(tid)) or any(
            (m.sender_role if isinstance(m, MessageRead) else m.get("sender_role")) in ("user", "assistant")
            for m in messages_by_thread.get(tid, [])
        )
        proj_toks, _, _ = project_thread_context_tokens(msg_toks, entry, has_messages=has_msgs)
        if proj_toks == 0 and int(entry.get("last_input_tokens") or 0) > 0:
            proj_toks = int(entry["last_input_tokens"])
        thread_context_usage[tid] = {
            "tokens": proj_toks,
            "limit_tokens": compact_spec["hard_tokens"],
            "precompact_tokens": compact_spec["precompact_tokens"],
            "keep_recent_tokens": compact_spec["keep_recent_tokens"],
            "context_window": compact_spec["context_window"],
            "system_tokens": sys_tokens,
            "tools_tokens": tools_tokens,
            "message_tokens": msg_toks,
            "summary_preview": str(entry.get("summary") or "")[:1200],
            "cache_hit_rate": entry.get("last_cache_hit_rate"),
            "compacted_count": int(entry.get("compacted_count") or 0),
        }

    folder: CanvasFolder | None = None
    if canvas.folder_id:
        folder = await get_cached_folder(db, canvas.folder_id)

    perm_meta = (
        preloaded_perm_meta
        if preloaded_perm_meta is not None
        else await resolve_canvas_permission_metadata(db, canvas, current_user_id)
    )
    folder_can_edit: bool | None = None
    folder_access_role: str | None = None
    folder_pending_request_id: str | None = None
    if folder is not None:
        if current_user_id:
            folder_can_edit, folder_access_role = await resolve_folder_access(db, folder, current_user_id)
            if not folder_can_edit and folder.space_type == "team":
                folder_pending_request_id = await db.scalar(
                    select(EditPermissionRequest.id)
                    .where(
                        EditPermissionRequest.resource_type == "folder",
                        EditPermissionRequest.resource_id == folder.id,
                        EditPermissionRequest.requester_user_id == current_user_id,
                        EditPermissionRequest.status == "pending",
                    )
                    .order_by(EditPermissionRequest.created_at.desc())
                    .limit(1)
                )
        else:
            folder_can_edit = False
            folder_access_role = "viewer"

    return {
        "latest_stream_id": latest_stream_id,
        "owner_id": perm_meta["owner_id"],
        "owner_name": perm_meta["owner_name"],
        "can_edit": perm_meta["can_edit"],
        "access_role": perm_meta["access_role"],
        "pending_request_id": perm_meta["pending_request_id"],
        "folder_id": canvas.folder_id,
        "folder_name": folder.name if folder else None,
        "folder_can_edit": folder_can_edit,
        "folder_access_role": folder_access_role,
        "folder_pending_request_id": folder_pending_request_id,
        "folder_memories": list((folder.settings or {}).get("memories") or []) if folder else [],
        "folder_character_cards": (list((folder.settings or {}).get("character_cards") or []) if folder else []),
        "canvas_character_cards": list((canvas.settings or {}).get("character_cards") or []),
        "production_bible": merge_production_bible(
            (folder.settings or {}).get("production_bible") if folder else None,
            (canvas.settings or {}).get("production_bible"),
        ),
        "comments": list((canvas.settings or {}).get("comments") or []),
        "threads": [
            ThreadRead.model_validate(t) if as_models else ThreadRead.model_validate(t).model_dump(mode="json")
            for t in threads
        ],
        "messages_by_thread": messages_by_thread,
        "messages_has_more_by_thread": messages_has_more_by_thread,
        "messages_oldest_id_by_thread": messages_oldest_id_by_thread,
        "latest_run": (
            {
                "id": latest_run.id,
                "thread_id": latest_run.thread_id,
                "status": latest_run.status,
                "goal": latest_run.goal,
                "summary": latest_run.summary,
                "reverted": latest_run.reverted,
            }
            if latest_run
            else None
        ),
        "active_run": active_runs_payload[0] if active_runs_payload else None,
        "active_runs": active_runs_payload,
        "pending_confirmations": all_pending_confirmations,
        "thread_context_usage": thread_context_usage,
        "tasks": tasks_out,
        **({"direct_started_at_by_node": direct_starts} if direct_starts else {}),
    }
