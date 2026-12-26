"""Replace an unapproved batch only when the same parked turn still owns it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import RunCostTracker, normalize_generation_mode
from app.core.events import CanvasEvent
from app.core.redis import get_arq_pool, set_task_cancelled
from app.models.base import generate_id
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message
from app.orchestration.approvals import (
    _refresh_changeset_node_timestamps,
    select_approval_scoped_tasks,
)
from app.orchestration.lease import _fresh_db_scope, _recompute_task_costs_ssot, _safe_publish
from app.orchestration.session_completion import _set_run_status_clean, _thread_still_exists


async def replace_approval_if_steered(db: AsyncSession, run: AgentRun, lease_epoch: int, req_uid: str | None) -> str:
    run_id = run.id
    is_pg = db.bind is not None and db.bind.dialect.name == "postgresql"
    # Re-check DB steers AFTER releasing lease so steers arrived before OR during commit->release
    # cancel the unapproved batch cleanly and wake immediately instead of sleeping!
    woke_wa_steer = False
    wa_cancelled_tasks: list[TaskItem] = []
    wa_reset_nodes: list[CanvasNode] = []
    wa_removed_auto_edge_ids: list[str] = []
    wa_cost_payload: dict[str, Any] = {}
    wa_replaced_msg_id = ""
    wa_replaced_msg_text = ""
    wa_first_steer_mid = ""
    async with _fresh_db_scope(db) as sdb:
        wa_stmt = select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
        if is_pg:
            wa_stmt = wa_stmt.with_for_update()
        wa_run = await sdb.scalar(wa_stmt)
        if wa_run is None or int((wa_run.state or {}).get("lease_epoch") or 0) != lease_epoch:
            return "lease_superseded"
        if wa_run.status != "waiting_approval":
            return str(wa_run.status)
        if (wa_run.state or {}).get("queued_steers"):
            wa_pending = list(
                (
                    await sdb.scalars(
                        select(TaskItem)
                        .where(
                            TaskItem.run_id == run_id,
                            TaskItem.status.in_(("pending", "ready")),
                        )
                        .order_by(TaskItem.created_at, TaskItem.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            wa_scoped = select_approval_scoped_tasks(wa_pending)
            wa_target_nids = list(dict.fromkeys(str(pt.target_node_id) for pt in wa_scoped if pt.target_node_id))
            wa_nodes_by_id: dict[str, CanvasNode] = {}
            if wa_target_nids:
                wa_node_rows = (
                    await sdb.scalars(
                        select(CanvasNode)
                        .where(CanvasNode.canvas_id == wa_run.canvas_id, CanvasNode.id.in_(wa_target_nids))
                        .order_by(CanvasNode.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).all()
                wa_nodes_by_id = {n.id: n for n in wa_node_rows}
            for pt in wa_scoped:
                pt_pl_wa = dict(pt.result_payload or {})
                pt_pl_wa["superseded_unapproved"] = True
                pt_pl_wa["awaiting_approval"] = False
                pt.result_payload = pt_pl_wa
                flag_modified(pt, "result_payload")
                pt.status = "cancelled"
                wa_cancelled_tasks.append(pt)
                if pt.target_node_id:
                    nd_r = wa_nodes_by_id.get(str(pt.target_node_id))
                    if nd_r is not None and nd_r.status in ("needs_review", "queued"):
                        out_r = dict(nd_r.output or {})
                        nd_r.status = (
                            "done" if bool(out_r.get("url") or str(out_r.get("text") or "").strip()) else "idle"
                        )
                        wa_reset_nodes.append(nd_r)
            await sdb.flush()
            from app.orchestration.approvals import _rollback_rejected_auto_edges

            wa_st = dict(wa_run.state or {})
            _refresh_changeset_node_timestamps(wa_st, wa_reset_nodes)
            wa_steers_list = list(wa_st.get("queued_steers") or [])
            first_steer: dict[str, Any] = (
                dict(wa_steers_list.pop(0)) if (wa_steers_list and isinstance(wa_steers_list[0], dict)) else {}
            )
            wa_st["queued_steers"] = wa_steers_list
            wa_first_steer_mid = str(first_steer.get("message_id") or "").strip()
            first_steer_text = str(first_steer.get("content") or first_steer.get("message") or "").strip()
            if first_steer_text:
                wa_run.goal = first_steer_text

            first_steer_msg: Message | None = None
            if wa_first_steer_mid:
                first_steer_msg = await sdb.get(Message, wa_first_steer_mid)
            first_steer_meta: dict[str, Any] = (
                dict(first_steer_msg.metadata_json or {}) if first_steer_msg is not None else {}
            )
            wa_rcfg = dict(wa_st.get("run_config") or {})
            if wa_first_steer_mid:
                wa_rcfg["trigger_message_id"] = wa_first_steer_mid
            fs_req_uid = str(first_steer.get("requester_user_id") or "").strip()
            if fs_req_uid:
                wa_rcfg["requester_user_id"] = fs_req_uid
                req_uid = fs_req_uid
            elif str(first_steer.get("user_id") or "").strip():
                req_uid = str(first_steer["user_id"]).strip()
                wa_rcfg["requester_user_id"] = req_uid
            fs_model = first_steer.get("model") if "model" in first_steer else first_steer_meta.get("model")
            if fs_model:
                wa_rcfg["model"] = str(fs_model).strip()
            fs_effort = (
                first_steer.get("thinking_effort")
                if "thinking_effort" in first_steer
                else first_steer_meta.get("thinking_effort")
            )
            if fs_effort:
                wa_rcfg["thinking_effort"] = str(fs_effort).strip()
            fs_ws = first_steer.get("web_search") if "web_search" in first_steer else first_steer_meta.get("web_search")
            if fs_ws is not None:
                wa_rcfg["web_search"] = bool(fs_ws)
            if "mcp_connector_ids" in first_steer or "mcp_connector_ids" in first_steer_meta:
                raw_fs_mcp = (
                    first_steer.get("mcp_connector_ids")
                    if "mcp_connector_ids" in first_steer
                    else first_steer_meta.get("mcp_connector_ids")
                )
                if raw_fs_mcp is not None:
                    wa_rcfg["mcp_connector_ids"] = (
                        [str(x).strip() for x in raw_fs_mcp if str(x or "").strip()]
                        if isinstance(raw_fs_mcp, list)
                        else []
                    )
                    wa_st.pop("mcp_connector_ids", None)
            fs_gmode = (
                first_steer.get("generation_mode")
                if "generation_mode" in first_steer
                else first_steer_meta.get("generation_mode")
            )
            if fs_gmode:
                wa_rcfg["generation_mode"] = normalize_generation_mode(str(fs_gmode))
            fs_mtier = (
                first_steer.get("media_tier") if "media_tier" in first_steer else first_steer_meta.get("media_tier")
            )
            if fs_mtier:
                wa_rcfg["media_tier"] = str(fs_mtier).strip()
            for _list_key in (
                "selected_node_ids",
                "focused_node_ids",
                "character_ids",
                "comment_ids",
                "attachments",
                "annotations",
            ):
                if _list_key in first_steer and isinstance(first_steer.get(_list_key), list):
                    wa_rcfg[_list_key] = list(first_steer[_list_key])
            if "focused_node_ids" in first_steer:
                wa_st.pop("focused_node_ids", None)
            if isinstance(first_steer.get("style_card_ids"), list) and first_steer["style_card_ids"]:
                wa_rcfg["style_card_ids"] = list(first_steer["style_card_ids"])
                wa_st.pop("explicit_style_card_ids", None)
            if "point_anchor" in first_steer:
                wa_rcfg["point_anchor"] = first_steer.get("point_anchor")
            if first_steer.get("viewport_rect") is not None:
                wa_rcfg["viewport_rect"] = first_steer["viewport_rect"]
            fs_cid = first_steer.get("client_id") if "client_id" in first_steer else first_steer_meta.get("client_id")
            if fs_cid:
                wa_rcfg["client_id"] = str(fs_cid).strip()
            wa_st["run_config"] = wa_rcfg

            wa_st["waiting_approval_task_ids"] = []
            wa_st["approval_plan_note"] = ""
            wa_st["unapproved_spent_cny"] = 0.0
            wa_st["approval_user_locked_models"] = {}
            wa_st["turn_audio_voice_dispatches"] = 0
            wa_st["partial_text"] = ""
            wa_st["partial_thinking"] = ""
            wa_st["throttler_emitted"] = False
            wa_st["throttler_thinking_sec"] = 0.0
            wa_st.pop("resume_prompt", None)
            wa_st["pending_wake_reason"] = "approval_replaced"
            wa_st["heartbeat_at"] = datetime.now(UTC).isoformat()

            def _norm_wa_utc(val: datetime | str | None) -> datetime | None:
                if val is None:
                    return None
                if isinstance(val, str):
                    try:
                        val = datetime.fromisoformat(val)
                    except ValueError:
                        return None
                if not isinstance(val, datetime):
                    return None
                return val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)

            if run.thread_id and await _thread_still_exists(sdb, run.thread_id):
                wa_replaced_msg_id = f"msg_rep_{wa_first_steer_mid}"[:64] if wa_first_steer_mid else generate_id("msg")
                steer_msg_ts = (
                    _norm_wa_utc(first_steer_msg.created_at) if first_steer_msg is not None else None
                ) or datetime.now(UTC)
                prev_max_conds = [
                    Message.thread_id == run.thread_id,
                    Message.id != wa_replaced_msg_id,
                ]
                if wa_first_steer_mid:
                    prev_max_conds.append(Message.id != wa_first_steer_mid)
                prev_max_ts = _norm_wa_utc(
                    await sdb.scalar(select(func.max(Message.created_at)).where(*prev_max_conds))
                )
                if prev_max_ts is not None and steer_msg_ts <= prev_max_ts + timedelta(milliseconds=2):
                    steer_msg_ts = prev_max_ts + timedelta(milliseconds=4)
                    if first_steer_msg is not None:
                        first_steer_msg.created_at = steer_msg_ts
                rep_created_at = steer_msg_ts - timedelta(milliseconds=2)
                wa_replaced_msg_text = (
                    f"已取消上一版 {len(wa_cancelled_tasks)} 项待确认生成，按新指令重新调整"
                    if wa_cancelled_tasks
                    else "已取消上一版待确认生成，按新指令重新调整"
                )
                existing_rep = await sdb.get(Message, wa_replaced_msg_id)
                if existing_rep is None:
                    sdb.add(
                        Message(
                            id=wa_replaced_msg_id,
                            thread_id=run.thread_id,
                            sender_role="system_stopped",
                            content=wa_replaced_msg_text,
                            metadata_json={"run_id": run_id, "approval_replaced": True},
                            created_at=rep_created_at,
                        )
                    )
            c_tids = {pt.id for pt in wa_cancelled_tasks}
            c_nids = {str(pt.target_node_id) for pt in wa_cancelled_tasks if pt.target_node_id}
            if c_tids and wa_st.get("active_generation_task_ids"):
                wa_st["active_generation_task_ids"] = [
                    tid for tid in list(wa_st.get("active_generation_task_ids") or []) if tid not in c_tids
                ]
            if c_tids and wa_st.get("changeset"):
                wa_st["changeset"] = [
                    cs
                    for cs in list(wa_st.get("changeset") or [])
                    if not (
                        cs.get("kind") == "generate"
                        and (cs.get("task_id") in c_tids if cs.get("task_id") else cs.get("node_id") in c_nids)
                    )
                ]
            if c_tids or c_nids:
                wa_removed_auto_edge_ids = await _rollback_rejected_auto_edges(
                    sdb,
                    canvas_id=run.canvas_id,
                    state=wa_st,
                    cancelled_tasks=wa_cancelled_tasks,
                    cancelled_task_ids=c_tids,
                    cancelled_node_ids=c_nids,
                )
            gen_wa, res_wa = await _recompute_task_costs_ssot(sdb, run_id)
            cost_wa = RunCostTracker.from_dict(wa_st.get("cost"))
            cost_wa.generation_cny = gen_wa
            cost_wa.reserved_cny = res_wa
            wa_cost_payload = cost_wa.to_dict()
            wa_st["cost"] = wa_cost_payload
            wa_run.status = "running"
            wa_run.state = wa_st
            flag_modified(wa_run, "state")
            await sdb.commit()
            woke_wa_steer = True
    if woke_wa_steer:
        _set_run_status_clean(run, "running")
        if wa_removed_auto_edge_ids:
            await _safe_publish(
                run.canvas_id,
                CanvasEvent(
                    type="canvas.remove",
                    canvas_id=run.canvas_id,
                    run_id=run_id,
                    thread_id=run.thread_id,
                    data={
                        "actor": "agent",
                        "run_id": run_id,
                        "node_ids": [],
                        "edge_ids": wa_removed_auto_edge_ids,
                    },
                ),
            )
        for pt in wa_cancelled_tasks:
            try:
                await set_task_cancelled(pt.id)
            except Exception:
                pass
            await _safe_publish(
                run.canvas_id,
                CanvasEvent(
                    type="task.item.updated",
                    canvas_id=run.canvas_id,
                    run_id=run_id,
                    node_id=pt.target_node_id,
                    data={
                        "task_id": pt.id,
                        "status": "cancelled",
                        "progress": 0,
                        "superseded_unapproved": True,
                    },
                ),
            )
        for nd_r in wa_reset_nodes:
            await _safe_publish(
                run.canvas_id,
                CanvasEvent(
                    type="node.status",
                    canvas_id=run.canvas_id,
                    run_id=run_id,
                    node_id=nd_r.id,
                    data={"status": nd_r.status, "progress": 0},
                ),
            )
        await _safe_publish(
            run.canvas_id,
            CanvasEvent(
                type="run.cost",
                canvas_id=run.canvas_id,
                run_id=run_id,
                thread_id=run.thread_id,
                data={"run_id": run_id, **wa_cost_payload},
            ),
        )
        if wa_first_steer_mid:
            await _safe_publish(
                run.canvas_id,
                CanvasEvent(
                    type="run.steer.removed",
                    canvas_id=run.canvas_id,
                    run_id=run_id,
                    thread_id=run.thread_id,
                    data={
                        "run_id": run_id,
                        "thread_id": run.thread_id,
                        "message_id": wa_first_steer_mid,
                    },
                ),
            )
        await _safe_publish(
            run.canvas_id,
            CanvasEvent(
                type="run.started",
                canvas_id=run.canvas_id,
                run_id=run_id,
                thread_id=run.thread_id,
                data={
                    "run_id": run_id,
                    "thread_id": run.thread_id,
                    "requester_user_id": req_uid,
                    "approval_replaced": True,
                    **(
                        {
                            "replaced_message_id": wa_replaced_msg_id,
                            "replaced_message_text": wa_replaced_msg_text,
                        }
                        if wa_replaced_msg_id
                        else {}
                    ),
                    **({"before_user_message_id": wa_first_steer_mid} if wa_first_steer_mid else {}),
                },
            ),
        )
        try:
            pool = await get_arq_pool()
            await pool.enqueue_job("job_run_reception", run_id, req_uid, "approval_replaced")
        except Exception:
            pass

        return "running"
    return "waiting_approval"
