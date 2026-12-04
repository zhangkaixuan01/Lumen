"""Smart-mode batch approval and skip/rejection handlers (`waiting_approval` transitions)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import RunCostTracker
from app.core.events import CanvasEvent
from app.core.pricing import estimate_generation_cost_cny
from app.core.redis import get_arq_pool
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.orchestration.lease import _recompute_task_costs_ssot, _safe_publish


async def approve_run_pending_generations(
    *,
    db: AsyncSession,
    run: AgentRun,
) -> list[str]:
    """Atomically approve `waiting_approval` tasks (honoring user-edited prompts/models/params)."""
    stmt = select(AgentRun).where(AgentRun.id == run.id).execution_options(populate_existing=True)
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    locked_run = await db.scalar(stmt)
    if locked_run is None or locked_run.status != "waiting_approval":
        return []

    state = dict(locked_run.state or {})
    all_pending = list(
        (
            await db.scalars(
                select(TaskItem)
                .where(TaskItem.run_id == locked_run.id, TaskItem.status == "pending")
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    approval_tasks = [pt for pt in all_pending if bool((pt.result_payload or {}).get("awaiting_approval"))]

    if not approval_tasks:
        locked_run.status = "running"
        state["waiting_approval_task_ids"] = []
        locked_run.state = state
        flag_modified(locked_run, "state")
        await db.commit()
        req_uid = (state.get("run_config") or {}).get("requester_user_id")
        try:
            pool = await get_arq_pool()
            await pool.enqueue_job("job_run_reception", locked_run.id, req_uid, "generation_done")
        except Exception:
            pass
        return []

    cost_obj = RunCostTracker.from_dict(state.get("cost"))
    gen_cny, res_cny = await _recompute_task_costs_ssot(db, locked_run.id)
    cost_obj.generation_cny = gen_cny
    cost_obj.reserved_cny = res_cny

    est_total = 0.0
    recomputed_ests: list[float] = []
    target_nodes: list[CanvasNode | None] = []
    for pt in approval_tasks:
        pl = dict(pt.result_payload or {})
        nd = await db.get(CanvasNode, pt.target_node_id) if pt.target_node_id else None
        target_nodes.append(nd)
        if nd is not None:
            ncfg = dict(nd.config or {})
            merged_p = {**dict(pl.get("params") or {}), **dict(ncfg.get("params") or {})}
            eff_model = ncfg.get("model") or pl.get("model_spec")
            est, _ = estimate_generation_cost_cny(nd.node_type, eff_model, merged_p)
        else:
            est = float(pl.get("estimated_cny") or 0.0)
        recomputed_ests.append(est)
        est_total += est

    if not cost_obj.can_spend(est_total):
        rem = cost_obj.remaining_cny or 0.0
        raise ValueError(
            f"当前剩余单次预算（约 ¥{rem:.2f}）不足以执行这批生成（预估约 ¥{est_total:.2f}），"
            "请先在个人设置调高预算上限。"
        )

    done_ids = set(
        (
            await db.scalars(
                select(TaskItem.id).where(
                    TaskItem.run_id == locked_run.id, TaskItem.status == "completed"
                )
            )
        ).all()
    )
    approved_ids: list[str] = []
    root_ids: list[str] = []
    queued_nodes: list[CanvasNode] = []

    for pt, nd, est in zip(approval_tasks, target_nodes, recomputed_ests, strict=False):
        pl = dict(pt.result_payload or {})
        pl["awaiting_approval"] = False
        pl["estimated_cny"] = est
        if nd is not None:
            ncfg = dict(nd.config or {})
            latest_prompt = str(ncfg.get("prompt") or "").strip()
            if latest_prompt:
                pt.instruction = latest_prompt
            if ncfg.get("model"):
                pl["model_spec"] = ncfg["model"]
            if isinstance(ncfg.get("params"), dict):
                pl["params"] = {**dict(pl.get("params") or {}), **dict(ncfg["params"])}
            if nd.status == "needs_review":
                nd.status = "queued"
                queued_nodes.append(nd)
        pt.result_payload = pl
        flag_modified(pt, "result_payload")
        if all(d in done_ids for d in list(pt.depends_on or [])):
            pt.status = "ready"
            root_ids.append(pt.id)
        approved_ids.append(pt.id)

    cost_obj.reserved_cny = round(cost_obj.reserved_cny + est_total, 6)
    state["cost"] = cost_obj.to_dict()
    state["active_generation_task_ids"] = list(
        dict.fromkeys([*list(state.get("active_generation_task_ids") or []), *approved_ids])
    )
    state["waiting_approval_task_ids"] = []
    locked_run.state = state
    locked_run.status = "waiting_generation"
    run.status = "waiting_generation"
    run.state = state
    flag_modified(locked_run, "state")
    await db.commit()

    for nd in queued_nodes:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=nd.id,
                data={"status": "queued", "progress": 5, "message": "已确认，排队生成中"},
            ),
        )
    for pt in approval_tasks:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="task.item.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=pt.target_node_id,
                data={"task_id": pt.id, "status": pt.status, "progress": 5},
            ),
        )
    await _safe_publish(
        locked_run.canvas_id,
        CanvasEvent(
            type="run.cost",
            canvas_id=locked_run.canvas_id,
            run_id=locked_run.id,
            thread_id=locked_run.thread_id,
            data={"run_id": locked_run.id, **cost_obj.to_dict()},
        ),
    )
    await _safe_publish(
        locked_run.canvas_id,
        CanvasEvent(
            type="run.waiting_generation",
            canvas_id=locked_run.canvas_id,
            run_id=locked_run.id,
            thread_id=locked_run.thread_id,
            data={
                "run_id": locked_run.id,
                "thread_id": locked_run.thread_id,
                "pending_task_ids": approved_ids,
                "titles": [pt.title for pt in approval_tasks],
            },
        ),
    )

    try:
        pool = await get_arq_pool()
        for tid in root_ids:
            await pool.enqueue_job("job_execute_generation_task", tid, _job_id=f"gen_{tid}")
    except Exception:
        pass
    return approved_ids


def select_approval_scoped_tasks(tasks: list[TaskItem]) -> list[TaskItem]:
    """Select `awaiting_approval` tasks plus any `pending`/`ready` tasks transitively depending on them."""
    cancel_ids: set[str] = {
        pt.id
        for pt in tasks
        if pt.status in ("pending", "ready")
        and bool((pt.result_payload or {}).get("awaiting_approval"))
    }
    if not cancel_ids:
        return []
    changed = True
    while changed:
        changed = False
        for pt in tasks:
            if (
                pt.id not in cancel_ids
                and pt.status in ("pending", "ready")
                and any(dep in cancel_ids for dep in list(pt.depends_on or []))
            ):
                cancel_ids.add(pt.id)
                changed = True
    return [pt for pt in tasks if pt.id in cancel_ids]


async def reject_run_pending_generations(
    *,
    db: AsyncSession,
    run: AgentRun,
    requester_user_id: str | None = None,
) -> list[str]:
    """Skip/reject `waiting_approval` generation batch, keep prompts intact on idle nodes, and wake Run."""
    stmt = select(AgentRun).where(AgentRun.id == run.id).execution_options(populate_existing=True)
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    locked_run = await db.scalar(stmt)
    if locked_run is None or locked_run.status != "waiting_approval":
        return []

    pending_tasks = list(
        (
            await db.scalars(
                select(TaskItem)
                .where(TaskItem.run_id == locked_run.id, TaskItem.status.in_(("pending", "ready")))
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    scoped_tasks = select_approval_scoped_tasks(pending_tasks)
    rejected_ids: list[str] = []
    reset_nodes: list[CanvasNode] = []
    cancelled_node_ids: set[str] = set()
    for pt in scoped_tasks:
        pt.status = "cancelled"
        rejected_ids.append(pt.id)
        if pt.target_node_id:
            cancelled_node_ids.add(pt.target_node_id)
            nd = await db.get(CanvasNode, pt.target_node_id)
            if nd is not None and nd.status in ("needs_review", "queued"):
                nd.status = (
                    "done"
                    if bool(
                        (nd.output or {}).get("url")
                        or str((nd.output or {}).get("text") or "").strip()
                    )
                    else "idle"
                )
                reset_nodes.append(nd)
    await db.flush()

    rejected_set = set(rejected_ids)
    st = dict(locked_run.state or {})
    st["waiting_approval_task_ids"] = []
    if st.get("active_generation_task_ids") and rejected_set:
        st["active_generation_task_ids"] = [
            tid for tid in list(st.get("active_generation_task_ids") or []) if tid not in rejected_set
        ]
    if (rejected_set or cancelled_node_ids) and st.get("changeset"):
        st["changeset"] = [
            cs
            for cs in list(st.get("changeset") or [])
            if not (
                cs.get("kind") == "generate"
                and (
                    cs.get("task_id") in rejected_set
                    if cs.get("task_id")
                    else cs.get("node_id") in cancelled_node_ids
                )
            )
        ]
    gen_cny, res_cny = await _recompute_task_costs_ssot(db, locked_run.id)
    cost_obj = RunCostTracker.from_dict(st.get("cost"))
    cost_obj.generation_cny = gen_cny
    cost_obj.reserved_cny = res_cny
    st["cost"] = cost_obj.to_dict()
    st["resume_prompt"] = "用户选择跳过本批生图/生视频，请直接基于现有画布总结交付或询问下一步需求。"
    st["pending_wake_reason"] = "approval_rejected"
    locked_run.state = st
    locked_run.status = "running"
    run.status = "running"
    run.state = st
    flag_modified(locked_run, "state")
    await db.commit()

    for pt in scoped_tasks:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="task.item.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=pt.target_node_id,
                data={"task_id": pt.id, "status": "cancelled", "progress": 0},
            ),
        )
    for nd in reset_nodes:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=nd.id,
                data={"status": nd.status, "progress": 0, "message": "已跳过本批自动生成"},
            ),
        )
    req_uid = requester_user_id or (st.get("run_config") or {}).get("requester_user_id")
    try:
        pool = await get_arq_pool()
        await pool.enqueue_job("job_run_reception", locked_run.id, req_uid, "approval_rejected")
    except Exception:
        pass
    return rejected_ids
