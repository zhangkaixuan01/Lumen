"""Smart-mode batch approval and skip/rejection handlers (`waiting_approval` transitions)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import RunCostTracker
from app.agents.ops.serializers import (
    is_voice_clone_audio_model,
    normalize_node_model_spec,
    serialize_node_for_sse,
)
from app.core.events import CanvasEvent
from app.core.pricing import estimate_generation_cost_cny
from app.core.redis import get_arq_pool, set_task_cancelled
from app.core.user_credentials import require_user_credentials_for_generation
from app.models.canvas import CanvasEdge, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.orchestration.lease import _recompute_task_costs_ssot, _safe_publish
from app.services.tts_prompt_sanitizer import extract_spoken_script_for_verbatim_tts

if TYPE_CHECKING:
    from app.models.user import User


def _reset_cancelled_node_status(nd: CanvasNode) -> str:
    out = dict(nd.output or {})
    return "done" if bool(out.get("url") or str(out.get("text") or "").strip()) else "idle"


_NON_VERBATIM_SEED_AUDIO_10_PURPOSES = (
    "music",
    "sfx",
    "bgm",
    "sound_effect",
    "separate",
    "split",
    "stem",
    "stems",
    "dubbing",
    "dub",
    "translate_dub",
)


def _is_verbatim_tts_audio_target(
    modality: str,
    norm_model: str | None,
    merged_params: dict[str, Any] | None,
) -> bool:
    if str(modality or "").strip().lower() != "audio" or not norm_model:
        return False
    if is_voice_clone_audio_model(norm_model) or norm_model == "deepseek:deepseek-tts":
        return True
    if norm_model == "volcengine:seed-audio-1.0":
        mp = merged_params if isinstance(merged_params, dict) else {}
        raw_task = str(mp.get("audio_task_type") or "").strip().lower()
        raw_purp = str(mp.get("purpose") or "").strip().lower()
        eff_p = raw_purp if raw_task in ("", "generate") else (raw_task or raw_purp)
        return (
            eff_p not in _NON_VERBATIM_SEED_AUDIO_10_PURPOSES
            and raw_purp not in _NON_VERBATIM_SEED_AUDIO_10_PURPOSES
        )
    return False


def _refresh_changeset_node_timestamps(
    state: dict[str, Any],
    nodes: Iterable[CanvasNode],
) -> None:
    """Refresh `after_updated_at` & `after_version` in changeset after orchestration updates nodes."""
    cs_list = list(state.get("changeset") or [])
    if not cs_list:
        return
    updated_any = False
    for nd in nodes:
        if nd is None:
            continue
        cts = nd.updated_at.isoformat() if nd.updated_at else ""
        cver = int(nd.version or 1)
        for entry in cs_list:
            if not isinstance(entry, dict):
                continue
            if entry.get("node_id") == nd.id:
                if cts:
                    entry["after_updated_at"] = cts
                entry["after_version"] = cver
                updated_any = True
            elif entry.get("kind") == "layout":
                for pos in list(entry.get("before_positions") or []):
                    if isinstance(pos, dict) and pos.get("node_id") == nd.id:
                        if cts:
                            pos["after_updated_at"] = cts
                        pos["after_version"] = cver
                        updated_any = True
    if updated_any:
        state["changeset"] = cs_list


async def _rollback_rejected_auto_edges(
    db: AsyncSession,
    *,
    canvas_id: str,
    state: dict[str, object],
    cancelled_tasks: list[TaskItem],
    cancelled_task_ids: set[str],
    cancelled_node_ids: set[str],
) -> list[str]:
    """Delete auto-created dependency edges belonging to rejected/skipped tasks and prune them from changeset."""
    explicit_edge_ids: set[str] = set()
    for ct in cancelled_tasks:
        for raw_eid in list((ct.result_payload or {}).get("created_edge_ids") or []):
            eid_s = str(raw_eid or "").strip()
            if eid_s:
                explicit_edge_ids.add(eid_s)

    raw_cs = list(state.get("changeset") or [])  # type: ignore[arg-type]
    if not raw_cs and not explicit_edge_ids:
        return []
    removed_edge_ids: list[str] = []
    removed_edge_set: set[str] = set()
    kept_cs: list[object] = []
    for cs in raw_cs:
        if not isinstance(cs, dict) or cs.get("kind") != "create_edge":
            kept_cs.append(cs)
            continue
        eid = str(cs.get("edge_id") or "").strip()
        if not eid:
            kept_cs.append(cs)
            continue
        cs_tid = str(cs.get("task_id") or "").strip()
        is_rejected_auto = bool(
            eid in explicit_edge_ids or (cs_tid and cs_tid in cancelled_task_ids)
        )
        ed: CanvasEdge | None = None
        if not is_rejected_auto and cancelled_node_ids:
            ed = await db.get(CanvasEdge, eid)
            if (
                ed is not None
                and ed.canvas_id == canvas_id
                and ed.target_node_id in cancelled_node_ids
                and (
                    bool((ed.edge_meta or {}).get("auto_dependency"))
                    or bool(cs.get("auto_dependency"))
                )
            ):
                is_rejected_auto = True
        if is_rejected_auto:
            if ed is None:
                ed = await db.get(CanvasEdge, eid)
            if ed is not None and ed.canvas_id == canvas_id:
                await db.delete(ed)
            if eid not in removed_edge_set:
                removed_edge_set.add(eid)
                removed_edge_ids.append(eid)
            continue
        kept_cs.append(cs)
    for extra_eid in explicit_edge_ids:
        if extra_eid in removed_edge_set:
            continue
        extra_ed = await db.get(CanvasEdge, extra_eid)
        if extra_ed is not None and extra_ed.canvas_id == canvas_id:
            await db.delete(extra_ed)
            removed_edge_set.add(extra_eid)
            removed_edge_ids.append(extra_eid)
    if removed_edge_ids and raw_cs:
        state["changeset"] = kept_cs
    return removed_edge_ids


async def approve_run_pending_generations(
    *,
    db: AsyncSession,
    run: AgentRun,
    approved_task_ids: list[str] | None = None,
    skipped_task_ids: list[str] | None = None,
    task_models: dict[str, str] | None = None,
    current_user: User | None = None,
) -> list[str]:
    """Atomically approve selected `waiting_approval` tasks, cascade-skip locked/deselected tasks, & reset quota."""
    stmt = select(AgentRun).where(AgentRun.id == run.id).execution_options(populate_existing=True)
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    locked_run = await db.scalar(stmt)
    if locked_run is None or locked_run.status != "waiting_approval":
        return []

    state = dict(locked_run.state or {})
    all_run_tasks = list(
        (
            await db.scalars(
                select(TaskItem)
                .where(
                    TaskItem.run_id == locked_run.id,
                    TaskItem.status.in_(("pending", "ready", "failed", "cancelled")),
                )
                .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    all_pending = [t for t in all_run_tasks if t.status in ("pending", "ready")]
    upstream_terminal_bad_ids = {t.id for t in all_run_tasks if t.status in ("failed", "cancelled")}
    approval_tasks = [
        pt
        for pt in all_pending
        if pt.status == "pending" and bool((pt.result_payload or {}).get("awaiting_approval"))
    ]

    if not approval_tasks:
        live_active_tasks = list(
            (
                await db.scalars(
                    select(TaskItem)
                    .where(
                        TaskItem.run_id == locked_run.id,
                        TaskItem.status.in_(("pending", "ready", "running")),
                    )
                    .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        state["waiting_approval_task_ids"] = []
        state["approval_plan_note"] = ""
        state["unapproved_spent_cny"] = 0.0
        state["heartbeat_at"] = datetime.now(UTC).isoformat()
        if live_active_tasks:
            live_ids = [t.id for t in live_active_tasks]
            state["active_generation_task_ids"] = list(
                dict.fromkeys([*list(state.get("active_generation_task_ids") or []), *live_ids])
            )
            locked_run.status = "waiting_generation"
            locked_run.state = state
            run.status = "waiting_generation"
            run.state = state
            flag_modified(locked_run, "state")
            await db.commit()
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
                        "pending_task_ids": live_ids,
                        "titles": [t.title for t in live_active_tasks],
                    },
                ),
            )
            return []
        locked_run.status = "running"
        state["pending_wake_reason"] = "generation_done"
        locked_run.state = state
        run.status = "running"
        run.state = state
        flag_modified(locked_run, "state")
        await db.commit()
        req_uid = (state.get("run_config") or {}).get("requester_user_id")
        try:
            pool = await get_arq_pool()
            await pool.enqueue_job("job_run_reception", locked_run.id, req_uid, "generation_done")
        except Exception:
            pass
        return []

    nodes_by_id: dict[str, CanvasNode] = {}
    for pt in all_pending:
        if pt.target_node_id and pt.target_node_id not in nodes_by_id:
            nd_row = await db.get(CanvasNode, pt.target_node_id)
            if nd_row is not None:
                nodes_by_id[pt.target_node_id] = nd_row

    explicit_skip_set = {
        str(tid).strip() for tid in (skipped_task_ids or []) if str(tid or "").strip()
    }
    explicit_approve_set = (
        {str(tid).strip() for tid in approved_task_ids if str(tid or "").strip()}
        if approved_task_ids is not None
        else None
    )

    skipped_set: set[str] = set()
    user_skipped_titles: list[str] = []
    locked_skipped_titles: list[str] = []
    cascaded_skipped_titles: list[str] = []
    skip_reasons: dict[str, str] = {}

    for pt in all_pending:
        nd = nodes_by_id.get(pt.target_node_id or "")
        lbl = (nd.title if nd is not None and nd.title else pt.title) or pt.id
        if nd is not None and bool((nd.config or {}).get("locked")):
            skipped_set.add(pt.id)
            locked_skipped_titles.append(lbl)
            skip_reasons[pt.id] = "节点已上锁，自动跳过生成"
        elif pt.id in explicit_skip_set or (
            explicit_approve_set is not None
            and bool((pt.result_payload or {}).get("awaiting_approval"))
            and pt.id not in explicit_approve_set
        ):
            skipped_set.add(pt.id)
            user_skipped_titles.append(lbl)
            skip_reasons[pt.id] = "已按审批勾选跳过本项生成"

    bad_dep_ids = set(skipped_set) | upstream_terminal_bad_ids
    changed = True
    while changed:
        changed = False
        for pt in all_pending:
            if pt.id not in skipped_set and any(
                dep in bad_dep_ids for dep in list(pt.depends_on or [])
            ):
                skipped_set.add(pt.id)
                bad_dep_ids.add(pt.id)
                nd_c = nodes_by_id.get(pt.target_node_id or "")
                lbl_c = (nd_c.title if nd_c is not None and nd_c.title else pt.title) or pt.id
                cascaded_skipped_titles.append(lbl_c)
                if any(dep in upstream_terminal_bad_ids for dep in list(pt.depends_on or [])):
                    skip_reasons[pt.id] = "前置依赖任务已失败或取消，自动级联取消"
                else:
                    skip_reasons[pt.id] = "前置依赖任务已跳过，自动级联取消"
                changed = True

    to_approve = [pt for pt in approval_tasks if pt.id not in skipped_set]
    to_cancel = [pt for pt in all_pending if pt.id in skipped_set]

    model_patched_nodes: list[CanvasNode] = []
    clean_task_models = {
        str(k).strip(): str(v).strip()
        for k, v in (task_models or {}).items()
        if str(k or "").strip() and str(v or "").strip()
    }
    for pt in to_approve:
        nd_ov = nodes_by_id.get(pt.target_node_id or "")
        eff_mod = (
            nd_ov.node_type
            if nd_ov is not None
            else str((pt.result_payload or {}).get("modality") or "image")
        )
        override_raw = clean_task_models.get(pt.id)
        if override_raw:
            prev_m_raw = (
                str((pt.result_payload or {}).get("model_spec") or "").strip()
                or str(((nd_ov.config or {}) if nd_ov is not None else {}).get("model") or "").strip()
            )
            prev_m = (
                (normalize_node_model_spec(eff_mod, prev_m_raw)[0] or prev_m_raw)
                if prev_m_raw
                else ""
            )
            norm_m, m_err = normalize_node_model_spec(eff_mod, override_raw)
            if m_err is not None or not norm_m:
                raise ValueError(m_err or f"无效的模型规格: {override_raw}")
        else:
            if nd_ov is None:
                continue
            raw_node_m = str((nd_ov.config or {}).get("model") or "").strip()
            if not raw_node_m:
                continue
            norm_node_m = normalize_node_model_spec(eff_mod, raw_node_m)[0] or raw_node_m
            raw_pl_m = str((pt.result_payload or {}).get("model_spec") or "").strip()
            norm_pl_m = (
                (normalize_node_model_spec(eff_mod, raw_pl_m)[0] or raw_pl_m)
                if raw_pl_m
                else ""
            )
            if norm_node_m == norm_pl_m:
                continue
            prev_m = norm_pl_m
            norm_m = norm_node_m

        pl_ov = dict(pt.result_payload or {})
        pl_ov["model_spec"] = norm_m
        if norm_m != prev_m:
            pl_ov["user_overrode_model"] = norm_m
            pl_ov["previous_model_spec"] = prev_m
            if nd_ov is not None:
                locked_models = dict(state.get("approval_user_locked_models") or {})
                locked_models[nd_ov.id] = norm_m
                state["approval_user_locked_models"] = locked_models

        merged_p_ov = {
            **dict(pl_ov.get("params") or {}),
            **dict(((nd_ov.config or {}) if nd_ov is not None else {}).get("params") or {}),
        }
        is_verbatim_audio_target = _is_verbatim_tts_audio_target(eff_mod, norm_m, merged_p_ov)
        pl_extracted_prompt: str | None = None
        if is_verbatim_audio_target:
            if "prompt" in pl_ov and isinstance(pl_ov.get("prompt"), str):
                cleaned_pl_p, pl_was_ext = extract_spoken_script_for_verbatim_tts(
                    pl_ov.get("prompt")
                )
                if pl_was_ext and cleaned_pl_p:
                    pl_ov["prompt"] = cleaned_pl_p
                    pl_extracted_prompt = cleaned_pl_p
            if pt.instruction:
                cleaned_inst, inst_was_ext = extract_spoken_script_for_verbatim_tts(
                    pt.instruction
                )
                if inst_was_ext and cleaned_inst:
                    pt.instruction = cleaned_inst
                    if pl_extracted_prompt is None:
                        pl_extracted_prompt = cleaned_inst

        pt.result_payload = pl_ov
        flag_modified(pt, "result_payload")
        if nd_ov is not None and not bool((nd_ov.config or {}).get("locked")):
            ncfg_ov = dict(nd_ov.config or {})
            cfg_changed = False
            if norm_m != prev_m:
                if ncfg_ov.get("model") != norm_m or ncfg_ov.get("model_source") != "user":
                    ncfg_ov["model"] = norm_m
                    ncfg_ov["model_source"] = "user"
                    cfg_changed = True
            elif ncfg_ov.get("model") != norm_m:
                ncfg_ov["model"] = norm_m
                cfg_changed = True

            if is_verbatim_audio_target:
                raw_nd_p = ncfg_ov.get("prompt")
                if isinstance(raw_nd_p, str) and raw_nd_p.strip():
                    cleaned_nd_p, nd_was_ext = extract_spoken_script_for_verbatim_tts(raw_nd_p)
                    if nd_was_ext and cleaned_nd_p:
                        if ncfg_ov.get("prompt") != cleaned_nd_p:
                            ncfg_ov["prompt"] = cleaned_nd_p
                            cfg_changed = True
                        if "prompt" in pl_ov and pl_ov.get("prompt") != cleaned_nd_p:
                            pl_ov["prompt"] = cleaned_nd_p
                            pt.result_payload = pl_ov
                            flag_modified(pt, "result_payload")
                elif pl_extracted_prompt and ncfg_ov.get("prompt") != pl_extracted_prompt:
                    ncfg_ov["prompt"] = pl_extracted_prompt
                    cfg_changed = True

            if cfg_changed:
                nd_ov.config = ncfg_ov
                flag_modified(nd_ov, "config")
                if nd_ov not in model_patched_nodes:
                    model_patched_nodes.append(nd_ov)

    # Validate user credentials ONLY on the remaining approved tasks!
    if current_user is not None and to_approve:
        for pt in to_approve:
            pl = dict(pt.result_payload or {})
            if not pl.get("allow_sandbox") and pt.target_node_id:
                nd = nodes_by_id.get(pt.target_node_id)
                if nd is not None:
                    eff_m = (nd.config or {}).get("model") or pl.get("model_spec")
                    require_user_credentials_for_generation(
                        current_user, modality=nd.node_type, model_spec=eff_m
                    )

    cost_obj = RunCostTracker.from_dict(state.get("cost"))
    gen_cny, res_cny = await _recompute_task_costs_ssot(db, locked_run.id)
    cost_obj.generation_cny = gen_cny
    cost_obj.reserved_cny = res_cny

    est_approved = 0.0
    recomputed_ests: list[float] = []
    approve_nodes: list[CanvasNode | None] = []
    for pt in to_approve:
        pl = dict(pt.result_payload or {})
        nd = nodes_by_id.get(pt.target_node_id or "")
        approve_nodes.append(nd)
        if nd is not None:
            ncfg = dict(nd.config or {})
            merged_p = {**dict(pl.get("params") or {}), **dict(ncfg.get("params") or {})}
            eff_model = ncfg.get("model") or pl.get("model_spec")
            pricing_p = (
                {
                    **merged_p,
                    "prompt": str(ncfg.get("prompt") or pt.instruction or pl.get("prompt") or ""),
                }
                if nd.node_type == "audio" and "prompt" not in merged_p
                else merged_p
            )
            est, _ = estimate_generation_cost_cny(nd.node_type, eff_model, pricing_p)
        else:
            eff_mod_none = str(pl.get("modality") or "").strip().lower()
            if eff_mod_none and pl.get("user_overrode_model"):
                merged_p_none = dict(pl.get("params") or {})
                pricing_p_none = (
                    {
                        **merged_p_none,
                        "prompt": str(pl.get("prompt") or pt.instruction or ""),
                    }
                    if eff_mod_none == "audio" and "prompt" not in merged_p_none
                    else merged_p_none
                )
                est, _ = estimate_generation_cost_cny(
                    eff_mod_none, pl.get("model_spec"), pricing_p_none
                )
            else:
                est = float(pl.get("estimated_cny") or 0.0)
        recomputed_ests.append(est)
        est_approved += est

    if to_approve and not cost_obj.can_spend(est_approved):
        rem = cost_obj.remaining_cny or 0.0
        raise ValueError(
            f"当前剩余单次预算（约 ¥{rem:.2f}）不足以执行所选生成（预估约 ¥{est_approved:.2f}），"
            "请取消勾选部分高成本任务或在个人设置调高预算上限。"
        )

    # Cancel skipped / locked / cascaded tasks and restore their nodes + changeset
    cancelled_ids_set: set[str] = set()
    cancelled_node_ids: set[str] = set()
    reset_nodes: list[tuple[CanvasNode, str]] = []
    voice_dispatch_refunds = 0
    for pt in to_cancel:
        reason_msg = skip_reasons.get(pt.id, "已跳过生成")
        pt_pl = dict(pt.result_payload or {})
        pt_pl["awaiting_approval"] = False
        if pt_pl.get("counted_turn_audio_voice_dispatch") is True:
            pt_pl["counted_turn_audio_voice_dispatch"] = False
            voice_dispatch_refunds += 1
        pt.result_payload = pt_pl
        flag_modified(pt, "result_payload")
        pt.status = "cancelled"
        pt.error_message = reason_msg
        cancelled_ids_set.add(pt.id)
        if pt.target_node_id:
            cancelled_node_ids.add(pt.target_node_id)
            nd = nodes_by_id.get(pt.target_node_id)
            if nd is not None and nd.status in ("needs_review", "queued"):
                nd.status = _reset_cancelled_node_status(nd)
                reset_nodes.append((nd, reason_msg))
    if voice_dispatch_refunds > 0:
        cur_vd = int(state.get("turn_audio_voice_dispatches") or 0)
        state["turn_audio_voice_dispatches"] = max(0, cur_vd - voice_dispatch_refunds)

    removed_skip_edge_ids: list[str] = []
    if cancelled_ids_set:
        await db.flush()
        _refresh_changeset_node_timestamps(state, (nd for nd, _ in reset_nodes))
        if state.get("active_generation_task_ids"):
            state["active_generation_task_ids"] = [
                tid
                for tid in list(state.get("active_generation_task_ids") or [])
                if tid not in cancelled_ids_set
            ]
        if state.get("changeset"):
            state["changeset"] = [
                cs
                for cs in list(state.get("changeset") or [])
                if not (
                    cs.get("kind") == "generate"
                    and (
                        cs.get("task_id") in cancelled_ids_set
                        if cs.get("task_id")
                        else cs.get("node_id") in cancelled_node_ids
                    )
                )
            ]
        removed_skip_edge_ids = await _rollback_rejected_auto_edges(
            db,
            canvas_id=locked_run.canvas_id,
            state=state,
            cancelled_tasks=to_cancel,
            cancelled_task_ids=cancelled_ids_set,
            cancelled_node_ids=cancelled_node_ids,
        )

    state["unapproved_spent_cny"] = 0.0
    state["waiting_approval_task_ids"] = []

    if not to_approve:
        gen_cny_after, res_cny_after = await _recompute_task_costs_ssot(db, locked_run.id)
        cost_obj.generation_cny = gen_cny_after
        cost_obj.reserved_cny = res_cny_after
        state["cost"] = cost_obj.to_dict()

        remaining_b1_ids = list(state.get("active_generation_task_ids") or [])
        live_b1_titles: list[str] = []
        if remaining_b1_ids:
            live_b1_rows = list(
                (
                    await db.scalars(
                        select(TaskItem)
                        .where(
                            TaskItem.id.in_(remaining_b1_ids),
                            TaskItem.status.in_(("pending", "ready", "running")),
                        )
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            live_b1_titles = [t.title for t in live_b1_rows if t.title]

        detail_bits: list[str] = []
        if user_skipped_titles:
            detail_bits.append("用户手动跳过：" + "、".join(f"「{t}」" for t in user_skipped_titles))
        if locked_skipped_titles:
            detail_bits.append("节点已锁定跳过：" + "、".join(f"「{t}」" for t in locked_skipped_titles))
        if cascaded_skipped_titles:
            detail_bits.append(
                "因前置依赖跳过而级联取消：" + "、".join(f"「{t}」" for t in cascaded_skipped_titles)
            )
        detail_str = "（" + "；".join(detail_bits) + "）" if detail_bits else ""
        b1_note = (
            f"（注意：前序批次仍有 {len(live_b1_titles)} 项生成任务正在后台执行："
            f"{'、'.join(f'「{t}」' for t in live_b1_titles[:6])}，系统将继续跟踪直至完成。）"
            if live_b1_titles
            else ""
        )
        state["resume_prompt"] = (
            f"本次待确认生成均未执行{detail_str}，各节点已填提示词保留在画布上。"
            f"请直接基于现有画布状态向用户总结交付或询问下一步调整需求。{b1_note}"
        )
        state["pending_wake_reason"] = "approval_rejected"
        state["approval_plan_note"] = ""
        state["heartbeat_at"] = datetime.now(UTC).isoformat()
        locked_run.state = state
        locked_run.status = "running"
        run.status = "running"
        run.state = state
        flag_modified(locked_run, "state")
        await db.commit()

        if removed_skip_edge_ids:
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
                        "node_ids": [],
                        "edge_ids": removed_skip_edge_ids,
                    },
                ),
            )

        for pt in to_cancel:
            try:
                await set_task_cancelled(pt.id)
            except Exception:
                pass
            await _safe_publish(
                locked_run.canvas_id,
                CanvasEvent(
                    type="task.item.updated",
                    canvas_id=locked_run.canvas_id,
                    run_id=locked_run.id,
                    node_id=pt.target_node_id,
                    data={
                        "task_id": pt.id,
                        "status": "cancelled",
                        "progress": 0,
                        "error": pt.error_message,
                    },
                ),
            )
        for nd, msg in reset_nodes:
            await _safe_publish(
                locked_run.canvas_id,
                CanvasEvent(
                    type="node.status",
                    canvas_id=locked_run.canvas_id,
                    run_id=locked_run.id,
                    node_id=nd.id,
                    data={"status": nd.status, "progress": 0, "message": msg},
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
        req_uid = (
            current_user.id
            if current_user is not None
            else (state.get("run_config") or {}).get("requester_user_id")
        )
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="run.started",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "run_id": locked_run.id,
                    "thread_id": locked_run.thread_id,
                    "status": "running",
                    "requester_user_id": req_uid,
                    "approval_rejected": True,
                },
            ),
        )
        try:
            pool = await get_arq_pool()
            await pool.enqueue_job("job_run_reception", locked_run.id, req_uid, "approval_rejected")
        except Exception:
            pass
        return []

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

    for pt, nd, est in zip(to_approve, approve_nodes, recomputed_ests, strict=False):
        pl = dict(pt.result_payload or {})
        pl["awaiting_approval"] = False
        pl["estimated_cny"] = est
        if nd is not None:
            ncfg = dict(nd.config or {})
            latest_prompt = str(ncfg.get("prompt") or "").strip()
            if latest_prompt:
                pt.instruction = latest_prompt
            if ncfg.get("model"):
                norm_fin_m, _ = normalize_node_model_spec(nd.node_type, ncfg["model"])
                pl["model_spec"] = norm_fin_m or ncfg["model"]
            if isinstance(ncfg.get("params"), dict):
                clean_ncfg_p = dict(ncfg["params"])
                clean_ncfg_p.pop("mask_url", None)
                clean_ncfg_p.pop("mask_bbox_pct", None)
                pl["params"] = {**dict(pl.get("params") or {}), **clean_ncfg_p}
                if "confirm_overwrite" in ncfg["params"]:
                    persisted_params = dict(ncfg["params"])
                    persisted_params.pop("confirm_overwrite", None)
                    ncfg["params"] = persisted_params
                    nd.config = ncfg
                    flag_modified(nd, "config")
                    if nd not in model_patched_nodes:
                        model_patched_nodes.append(nd)
            if nd.status == "needs_review":
                nd.status = "queued"
                queued_nodes.append(nd)
        pt.result_payload = pl
        flag_modified(pt, "result_payload")
        if all(d in done_ids for d in list(pt.depends_on or [])):
            pt.status = "ready"
            root_ids.append(pt.id)
        approved_ids.append(pt.id)

    await db.flush()
    _refresh_changeset_node_timestamps(state, [*queued_nodes, *model_patched_nodes])
    gen_cny_fin, res_cny_fin = await _recompute_task_costs_ssot(db, locked_run.id)
    cost_obj.generation_cny = gen_cny_fin
    cost_obj.reserved_cny = res_cny_fin
    state["cost"] = cost_obj.to_dict()
    state["active_generation_task_ids"] = list(
        dict.fromkeys([*list(state.get("active_generation_task_ids") or []), *approved_ids])
    )
    state["approval_plan_note"] = ""
    reroll_counts = (
        dict(state.get("node_aesthetic_reroll_counts") or {})
        if isinstance(state.get("node_aesthetic_reroll_counts"), dict)
        else {}
    )
    reroll_updated = False
    for pt in to_approve:
        if pt.target_node_id and bool((pt.result_payload or {}).get("is_aesthetic_reroll")):
            reroll_counts[pt.target_node_id] = int(reroll_counts.get(pt.target_node_id) or 0) + 1
            reroll_updated = True
    if reroll_updated:
        state["node_aesthetic_reroll_counts"] = reroll_counts
    locked_run.state = state
    locked_run.status = "waiting_generation"
    run.status = "waiting_generation"
    run.state = state
    flag_modified(locked_run, "state")
    await db.commit()

    if removed_skip_edge_ids:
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
                    "node_ids": [],
                    "edge_ids": removed_skip_edge_ids,
                },
            ),
        )
    for pt in to_cancel:
        try:
            await set_task_cancelled(pt.id)
        except Exception:
            pass
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="task.item.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=pt.target_node_id,
                data={
                    "task_id": pt.id,
                    "status": "cancelled",
                    "progress": 0,
                    "error": pt.error_message,
                },
            ),
        )
    for nd, msg in reset_nodes:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=nd.id,
                data={"status": nd.status, "progress": 0, "message": msg},
            ),
        )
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
    if model_patched_nodes:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.patch",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "actor": "user",
                    "run_id": locked_run.id,
                    "nodes": [serialize_node_for_sse(n) for n in model_patched_nodes],
                    "edges": [],
                },
            ),
        )
    for pt in to_approve:
        pt_pl = dict(pt.result_payload or {})
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="task.item.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=pt.target_node_id,
                data={
                    "task_id": pt.id,
                    "status": pt.status,
                    "progress": 5,
                    "estimated_cny": float(pt_pl.get("estimated_cny") or 0.0),
                    "model_spec": pt_pl.get("model_spec"),
                },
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
                "titles": [pt.title for pt in to_approve],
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
    scoped_target_nids = list(
        dict.fromkeys(str(pt.target_node_id) for pt in scoped_tasks if pt.target_node_id)
    )
    scoped_nodes_by_id: dict[str, CanvasNode] = {}
    if scoped_target_nids:
        sn_rows = (
            await db.scalars(select(CanvasNode).where(CanvasNode.id.in_(scoped_target_nids)))
        ).all()
        scoped_nodes_by_id = {n.id: n for n in sn_rows}
    rejected_ids: list[str] = []
    reset_nodes: list[CanvasNode] = []
    cancelled_node_ids: set[str] = set()
    voice_dispatch_refunds = 0
    for pt in scoped_tasks:
        pt_pl = dict(pt.result_payload or {})
        pt_pl["awaiting_approval"] = False
        if pt_pl.get("counted_turn_audio_voice_dispatch") is True:
            pt_pl["counted_turn_audio_voice_dispatch"] = False
            voice_dispatch_refunds += 1
        pt.result_payload = pt_pl
        flag_modified(pt, "result_payload")
        pt.status = "cancelled"
        rejected_ids.append(pt.id)
        if pt.target_node_id:
            cancelled_node_ids.add(pt.target_node_id)
            nd = scoped_nodes_by_id.get(str(pt.target_node_id))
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
    if voice_dispatch_refunds > 0:
        cur_vd = int(st.get("turn_audio_voice_dispatches") or 0)
        st["turn_audio_voice_dispatches"] = max(0, cur_vd - voice_dispatch_refunds)
    _refresh_changeset_node_timestamps(st, reset_nodes)
    st["waiting_approval_task_ids"] = []
    # Refund / reset cumulative unapproved spend quota on explicit rejection (matching approve & replace)
    st["unapproved_spent_cny"] = 0.0
    if st.get("active_generation_task_ids") and rejected_set:
        st["active_generation_task_ids"] = [
            tid for tid in list(st.get("active_generation_task_ids") or []) if tid not in rejected_set
        ]
    removed_auto_edge_ids: list[str] = []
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
    if rejected_set or cancelled_node_ids:
        removed_auto_edge_ids = await _rollback_rejected_auto_edges(
            db,
            canvas_id=locked_run.canvas_id,
            state=st,
            cancelled_tasks=scoped_tasks,
            cancelled_task_ids=rejected_set,
            cancelled_node_ids=cancelled_node_ids,
        )
    # Preserve Batch 1 running/pending tasks tracking so earlier dispatched tasks are never abandoned!
    remaining_active_ids = list(st.get("active_generation_task_ids") or [])
    live_b1_rows: list[TaskItem] = []
    if remaining_active_ids:
        live_b1_rows = list(
            (
                await db.scalars(
                    select(TaskItem)
                    .where(
                        TaskItem.id.in_(remaining_active_ids),
                        TaskItem.status.in_(("pending", "ready", "running")),
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
    gen_cny, res_cny = await _recompute_task_costs_ssot(db, locked_run.id)
    cost_obj = RunCostTracker.from_dict(st.get("cost"))
    cost_obj.generation_cny = gen_cny
    cost_obj.reserved_cny = res_cny
    st["cost"] = cost_obj.to_dict()
    b1_suffix = (
        f"（注意：前序批次仍有 {len(live_b1_rows)} 项生成任务正在后台运行："
        f"{'、'.join(f'「{t.title}」' for t in live_b1_rows[:6])}，系统将继续跟踪并在完成后自动唤醒审片。）"
        if live_b1_rows
        else ""
    )
    st["resume_prompt"] = (
        f"用户选择跳过本批生图/生视频，请直接基于现有画布总结交付或询问下一步需求。{b1_suffix}"
    )
    st["approval_plan_note"] = ""
    st["pending_wake_reason"] = "approval_rejected"
    st["heartbeat_at"] = datetime.now(UTC).isoformat()
    locked_run.state = st
    locked_run.status = "running"
    run.status = "running"
    run.state = st
    flag_modified(locked_run, "state")
    await db.commit()

    if removed_auto_edge_ids:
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
                    "node_ids": [],
                    "edge_ids": removed_auto_edge_ids,
                },
            ),
        )
    for pt in scoped_tasks:
        try:
            await set_task_cancelled(pt.id)
        except Exception:
            pass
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
    req_uid = (st.get("run_config") or {}).get("requester_user_id") or requester_user_id
    await _safe_publish(
        locked_run.canvas_id,
        CanvasEvent(
            type="run.started",
            canvas_id=locked_run.canvas_id,
            run_id=locked_run.id,
            thread_id=locked_run.thread_id,
            data={
                "run_id": locked_run.id,
                "thread_id": locked_run.thread_id,
                "status": "running",
                "requester_user_id": req_uid,
                "approval_rejected": True,
            },
        ),
    )
    try:
        pool = await get_arq_pool()
        await pool.enqueue_job("job_run_reception", locked_run.id, req_uid, "approval_rejected")
    except Exception:
        pass
    return rejected_ids
