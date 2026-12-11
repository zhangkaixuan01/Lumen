"""Canvas Runtime Snapshot assembly service (strictly read-only)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.character_cards import merge_production_bible
from app.agents.context import (
    get_zone1_token_estimates,
    project_thread_context_tokens,
    resolve_compact_spec,
)
from app.models.canvas import Canvas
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
    if kind in ("delete_assets", "delete_templates"):
        fallback_req_uid = str(run_requester_user_id or "").strip() or None
        return bool(fallback_req_uid and fallback_req_uid == current_user_id)
    return True


async def build_canvas_runtime_snapshot(
    db: AsyncSession,
    canvas: Canvas,
    current_user_id: str | None = None,
    *,
    preloaded_threads: Sequence[Thread] | None = None,
    preloaded_perm_meta: dict[str, Any] | None = None,
    graph_preloaded: bool = False,
) -> dict[str, Any]:
    """Hydrate threads, messages, active/recent AgentRuns, pending confirmations & stream cursor atomically."""
    import app.api.v1.canvases as _canvases_api
    from app.api.deps import resolve_canvas_permission_metadata, resolve_folder_access
    from app.models.collaboration import EditPermissionRequest

    canvas_id = canvas.id
    # Capture Redis Stream cursor BEFORE querying DB so zero events published mid-query are missed!
    latest_stream_id = await _canvases_api.get_latest_stream_id(canvas_id)

    threads = (
        list(preloaded_threads)
        if preloaded_threads is not None
        else list(
            (
                await db.scalars(
                    select(Thread)
                    .where(Thread.canvas_id == canvas_id)
                    .order_by(Thread.created_at.asc())
                )
            ).all()
        )
    )
    thread_ids = [t.id for t in threads]
    messages_by_thread: dict[str, list[dict[str, Any]]] = {tid: [] for tid in thread_ids}
    if thread_ids:
        msgs = (
            await db.scalars(
                select(Message)
                .where(Message.thread_id.in_(thread_ids))
                .order_by(Message.created_at.asc())
            )
        ).all()
        for m in msgs:
            messages_by_thread.setdefault(m.thread_id, []).append(
                MessageRead.model_validate(m).model_dump(mode="json")
            )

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
    # Read-only snapshot: never mutate Run/Task/Node state on GET /bootstrap or GET /runtime!
    # Orphan cleanup is exclusively owned by leader-locked `cron_recover_orphaned_work`.
    _ = graph_preloaded

    run_thread_map = {r.id: r.thread_id for r in recent_runs}
    latest_run = recent_runs[0] if recent_runs else None
    active_runs = [
        r
        for r in recent_runs
        if r.status in ("planning", "running", "waiting_generation", "waiting_approval")
    ]
    run_ids_for_tasks = {r.id for r in active_runs}
    if latest_run is not None:
        run_ids_for_tasks.add(latest_run.id)

    tasks_out: list[dict[str, Any]] = []
    if run_ids_for_tasks:
        t_items = (
            await db.scalars(
                select(TaskItem)
                .where(TaskItem.run_id.in_(list(run_ids_for_tasks)))
                .order_by(TaskItem.created_at.asc())
            )
        ).all()
        for ti in t_items:
            meta = dict(ti.result_payload or {})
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
                    "error": ti.error_message,
                    "awaiting_approval": bool(meta.get("awaiting_approval")),
                    "estimated_cny": float(meta.get("estimated_cny") or 0.0),
                    "modality": meta.get("modality")
                    or (ti.assigned_agent or "").removesuffix("_agent")
                    or None,
                    "model_spec": meta.get("model_spec"),
                    "params": meta.get("params") if isinstance(meta.get("params"), dict) else None,
                    "depends_on": list(ti.depends_on or []),
                }
            )

    active_runs_payload: list[dict[str, Any]] = []
    for ar in active_runs:
        ar_state = dict(ar.state or {})
        pending_items = [
            ti
            for ti in tasks_out
            if ti.get("run_id") == ar.id and ti.get("status") in ("pending", "ready", "running")
        ]
        if ar.status == "waiting_approval":
            scoped_items = [ti for ti in pending_items if ti.get("awaiting_approval")] or pending_items
        else:
            scoped_items = pending_items
        p_titles = [ti["title"] for ti in scoped_items]
        p_ids = [ti["id"] for ti in scoped_items]
        ar_run_cfg = ar_state.get("run_config") if isinstance(ar_state.get("run_config"), dict) else {}
        ar_req_uid = str(ar_run_cfg.get("requester_user_id") or "").strip() or None
        ar_cfms = [
            {**c, "run_id": ar.id, "thread_id": ar.thread_id}
            for c in list(ar_state.get("pending_confirmations") or [])
            if isinstance(c, dict)
            and c.get("status") == "pending"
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
            run_entry["estimated_cny"] = round(
                sum(float(ti.get("estimated_cny") or 0.0) for ti in scoped_items),
                4,
            )
            run_entry["tasks"] = scoped_items
        active_runs_payload.append(run_entry)

    # Collect unresolved (`status == "pending"`) confirmations across ALL recent runs
    all_pending_confirmations: list[dict[str, Any]] = []
    seen_cfm_ids: set[str] = set()
    for r in recent_runs:
        rst = dict(r.state or {})
        if rst.get("reverted"):
            continue
        r_run_cfg = rst.get("run_config") if isinstance(rst.get("run_config"), dict) else {}
        r_req_uid = str(r_run_cfg.get("requester_user_id") or "").strip() or None
        for c in list(rst.get("pending_confirmations") or []):
            if not isinstance(c, dict):
                continue
            req_id = str(c.get("request_id") or "")
            if (
                c.get("status") == "pending"
                and req_id
                and req_id not in seen_cfm_ids
                and _is_confirm_visible_to_user(
                    c,
                    run_requester_user_id=r_req_uid,
                    current_user_id=current_user_id,
                )
            ):
                seen_cfm_ids.add(req_id)
                all_pending_confirmations.append({**c, "run_id": r.id, "thread_id": r.thread_id})

    compact_spec = resolve_compact_spec(None)
    sys_tokens, tools_tokens = get_zone1_token_estimates()
    summaries_map = dict((canvas.settings or {}).get("thread_summaries") or {})
    thread_context_usage: dict[str, dict[str, Any]] = {}
    for tid in thread_ids:
        entry = dict(summaries_map.get(tid) or {})
        msg_toks = int(entry.get("last_tokens") or 0)
        has_msgs = any(
            m.get("sender_role") in ("user", "assistant")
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
        folder = await db.get(CanvasFolder, canvas.folder_id)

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
            folder_can_edit, folder_access_role = await resolve_folder_access(
                db, folder, current_user_id
            )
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
        "folder_character_cards": (
            list((folder.settings or {}).get("character_cards") or []) if folder else []
        ),
        "canvas_character_cards": list((canvas.settings or {}).get("character_cards") or []),
        "production_bible": merge_production_bible(
            (folder.settings or {}).get("production_bible") if folder else None,
            (canvas.settings or {}).get("production_bible"),
        ),
        "comments": list((canvas.settings or {}).get("comments") or []),
        "threads": [ThreadRead.model_validate(t).model_dump(mode="json") for t in threads],
        "messages_by_thread": messages_by_thread,
        "latest_run": (
            {
                "id": latest_run.id,
                "thread_id": latest_run.thread_id,
                "status": latest_run.status,
                "goal": latest_run.goal,
                "summary": latest_run.summary,
                "reverted": bool(dict(latest_run.state or {}).get("reverted", False)),
            }
            if latest_run
            else None
        ),
        "active_run": active_runs_payload[0] if active_runs_payload else None,
        "active_runs": active_runs_payload,
        "pending_confirmations": all_pending_confirmations,
        "thread_context_usage": thread_context_usage,
        "tasks": tasks_out,
    }
