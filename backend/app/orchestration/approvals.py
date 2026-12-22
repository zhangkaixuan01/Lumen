"""Smart-mode batch approval and skip/rejection handlers (`waiting_approval` transitions)."""

from __future__ import annotations

import inspect
import math
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.deps import RunCostTracker
from app.agents.ops.serializers import (
    _coerce_param_bool,
    clamp_video_params_for_model,
    is_voice_clone_audio_model,
    normalize_node_model_spec,
    resolve_seed_audio_1_5_task,
    serialize_node_for_sse,
)
from app.core.events import CanvasEvent
from app.core.pricing import (
    HIGH_COST_APPROVAL_THRESHOLD_CNY,
    estimate_generation_cost_cny,
)
from app.core.redis import get_arq_pool, set_task_cancelled
from app.core.user_credentials import (
    assert_registry_can_generate,
    read_user_credentials,
    require_user_credentials_for_generation,
)
from app.models.canvas import CanvasEdge, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.orchestration.lease import _recompute_task_costs_ssot, _safe_publish
from app.orchestration.node_status_utils import (
    reset_cancelled_node_status as _reset_cancelled_node_status,
)
from app.providers.registry import get_registry_for_credentials
from app.services.tts_prompt_sanitizer import extract_spoken_script_for_verbatim_tts

if TYPE_CHECKING:
    from app.models.user import User

_ORIG_REQUIRE_USER_CREDENTIALS_FOR_GENERATION = require_user_credentials_for_generation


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


_MINIMAX_PARALINGUISTIC_TAG_RE = re.compile(
    r"\((?:laughs|sighs|gasps|coughs|chuckle)\)|<#\d+(?:\.\d+)?#>",
    re.IGNORECASE,
)
_VOLC_ONLY_VOICE_PREFIXES = (
    "speaker://",
    "file://",
    "zh_",
    "en_female_",
    "en_male_",
    "multi_",
    "icl_",
    "vcl_",
    "s_",
    "saturn_",
    "uranus_",
    "bv",
)
_MINIMAX_ONLY_VOICE_PREFIXES = (
    "chinese (mandarin)_",
    "chinese (yue)_",
    "cantonese_",
    "english_",
    "japanese_",
    "korean_",
    "male-qn-",
    "female-",
    "presenter_",
    "audiobook_",
)
_MINIMAX_ONLY_VOICE_EXACT = frozenset(
    {
        "clever_boy",
        "cute_boy",
        "lovely_girl",
        "cartoon_pig",
        "bingjiao_dd",
        "junlang_nanyou",
        "chunzhen_xuedi",
        "lengdan_xiongzhang",
        "badao_shaoye",
        "tianxin_xiaoling",
        "qiaopi_mengmei",
        "wumei_yujie",
        "diadia_xuemei",
        "danya_xuejie",
    }
)
_BAILIAN_ONLY_VOICE_PREFIXES = ("cosyvoice-", "qwen-tts-vc-", "qwen3-tts-")

_APPROVAL_WHITELISTED_PARAM_KEYS: frozenset[str] = frozenset(
    {"size", "resolution", "ratio", "duration"}
)
_EXPLICIT_4K_DIM_RE = re.compile(r"^\s*(\d+)\s*[xX*×]\s*(\d+)\s*$")


def sanitize_approval_task_params(
    raw_task_params: dict[str, dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Sanitize per-task approval overrides to whitelisted `size`, `resolution`, `ratio`, `duration`."""
    if not isinstance(raw_task_params, dict):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for raw_tid, raw_map in raw_task_params.items():
        tid = str(raw_tid or "").strip()
        if not tid or not isinstance(raw_map, dict):
            continue
        item_out: dict[str, Any] = {}
        for raw_k, raw_v in raw_map.items():
            k = str(raw_k or "").strip()
            if k not in _APPROVAL_WHITELISTED_PARAM_KEYS or raw_v is None or isinstance(raw_v, bool):
                continue
            if k == "duration":
                try:
                    d_str = (
                        str(raw_v).strip().rstrip("sS")
                        if isinstance(raw_v, str)
                        else raw_v
                    )
                    d_val = float(d_str)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(d_val):
                    continue
                if d_val != -1.0 and d_val <= 0.0:
                    continue
                item_out[k] = int(d_val) if d_val.is_integer() else round(d_val, 2)
            else:
                v_str = str(raw_v).strip()
                if v_str:
                    if k == "ratio":
                        v_str = v_str.replace("：", ":")
                    item_out[k] = v_str
        if item_out:
            cleaned[tid] = item_out
    return cleaned


def normalize_modality_approval_param_patch(
    modality: str | None,
    param_patch: dict[str, Any] | None,
) -> dict[str, Any]:
    """Keep `size` & `resolution` synchronized when overriding image params on approval cards."""
    if not isinstance(param_patch, dict) or not param_patch:
        return {}
    out = dict(param_patch)
    if str(modality or "").strip().lower() == "image":
        if "size" in out and "resolution" not in out:
            out["resolution"] = out["size"]
        elif "resolution" in out and "size" not in out:
            out["size"] = out["resolution"]
    return out


def should_clamp_image_4k_to_2k_for_override(
    target_model: str | None,
    *,
    has_reference_images: bool = False,
) -> bool:
    """Return True if `target_model` is a 2K-max image model (including `wan2.7-image*` with refs)."""
    t_low = str(target_model or "").strip().lower().replace("_", "-")
    if not t_low:
        return False
    if (
        "seedream-5-0-pro" in t_low
        or "seedream-5.0-pro" in t_low
        or "seedream-5-0-flash" in t_low
        or "seedream-5.0-flash" in t_low
        or "qwen-image" in t_low
        or "qwenimage" in t_low
    ):
        return True
    if has_reference_images and (
        "wan2.7-image" in t_low
        or "wan-2.7-image" in t_low
        or "wan2-7-image" in t_low
    ):
        return True
    return False


def clamp_image_4k_params_in_place(params_dict: dict[str, Any]) -> bool:
    """Auto-clamp `size='4K'` / `resolution='4K'` (or >2K `W*H`) down to `'2K'` in place."""
    changed = False
    for key in ("size", "resolution"):
        raw_val = params_dict.get(key)
        if raw_val is None or isinstance(raw_val, bool):
            continue
        val_s = str(raw_val).strip()
        if not val_s:
            continue
        if val_s.upper() == "4K":
            params_dict[key] = "2K"
            changed = True
            continue
        m_dim = _EXPLICIT_4K_DIM_RE.match(val_s)
        if m_dim and int(m_dim.group(1)) * int(m_dim.group(2)) > 4_194_304:
            params_dict[key] = "2K"
            changed = True
    return changed


def stamp_node_skip_reason(
    nd: CanvasNode,
    reason: Literal["skipped", "cancelled"],
) -> bool:
    """Stamp `config.last_skip_reason` on an ungenerated (`idle`) node."""
    if nd.status != "idle":
        return False
    cfg = dict(nd.config or {})
    if cfg.get("last_skip_reason") == reason:
        return False
    cfg["last_skip_reason"] = reason
    nd.config = cfg
    flag_modified(nd, "config")
    return True


def requires_high_cost_approval(estimated_cny: float | int | None) -> bool:
    """Return True when a single generation task exceeds `HIGH_COST_APPROVAL_THRESHOLD_CNY` (¥10.0)."""
    try:
        return float(estimated_cny or 0.0) > float(HIGH_COST_APPROVAL_THRESHOLD_CNY)
    except (TypeError, ValueError):
        return False


def allows_empty_generation_prompt(
    modality: str | None,
    model_spec: str | None,
    params: dict[str, Any] | None = None,
) -> bool:
    """Return True when `(modality, model_spec, params)` permits an empty text prompt."""
    mod = str(modality or "").strip().lower()
    p = dict(params) if isinstance(params, dict) else {}
    m_low = str(model_spec or "").strip().lower().replace("_", "-")
    if mod == "video":
        if str(p.get("draft_task_id") or "").strip():
            return True
        return (
            "wan2.2-s2v" in m_low
            or "wan-2.2-s2v" in m_low
            or "wan2-2-s2v" in m_low
            or "wan22-s2v" in m_low
            or "wan-s2v" in m_low
            or m_low in ("s2v", "dashscope:s2v")
        )
    if mod == "audio":
        if resolve_seed_audio_1_5_task(model_spec, p) in ("dubbing", "separate"):
            return True
        if "music-3" in m_low or m_low.startswith("minimax:music-"):
            return _coerce_param_bool(p.get("is_instrumental")) or bool(
                str(p.get("lyrics") or "").strip()
            )
        return False
    if mod == "image":
        return _coerce_param_bool(p.get("layer_decomposition"))
    return False


def _is_cross_provider_incompatible_voice_id(raw_voice_id: Any, target_model: str | None) -> bool:
    vid = str(raw_voice_id or "").strip()
    tm = str(target_model or "").strip().lower()
    if not vid or not tm:
        return False
    vlow = vid.lower()
    if tm.startswith("minimax:"):
        return vlow.startswith(_VOLC_ONLY_VOICE_PREFIXES) or vlow.startswith(
            _BAILIAN_ONLY_VOICE_PREFIXES
        )
    if tm.startswith("volcengine:"):
        return (
            vlow.startswith(_MINIMAX_ONLY_VOICE_PREFIXES)
            or vlow in _MINIMAX_ONLY_VOICE_EXACT
            or vlow.startswith(_BAILIAN_ONLY_VOICE_PREFIXES)
        )
    if tm.startswith("dashscope:"):
        return (
            vlow.startswith(_VOLC_ONLY_VOICE_PREFIXES)
            or vlow.startswith(_MINIMAX_ONLY_VOICE_PREFIXES)
            or vlow in _MINIMAX_ONLY_VOICE_EXACT
        )
    return False


def _extract_spoken_script_for_target(
    raw_prompt: str | None,
    norm_model: str | None,
) -> tuple[str, bool]:
    """Extract spoken TTS script while preserving or stripping MiniMax paralinguistic tags per engine."""
    is_minimax_speech = bool(
        norm_model and str(norm_model).strip().lower().startswith("minimax:speech-")
    )
    sig = inspect.signature(extract_spoken_script_for_verbatim_tts)
    if "preserve_paralinguistic_tags" in sig.parameters:
        cleaned, was_ext = extract_spoken_script_for_verbatim_tts(
            raw_prompt,
            preserve_paralinguistic_tags=is_minimax_speech,
        )
    else:
        cleaned, was_ext = extract_spoken_script_for_verbatim_tts(raw_prompt)
    if not is_minimax_speech and cleaned:
        stripped = _MINIMAX_PARALINGUISTIC_TAG_RE.sub("", cleaned)
        stripped = re.sub(r"[ \t]{2,}", " ", stripped).strip()
        if stripped and stripped != cleaned:
            return stripped, True
    return cleaned, was_ext


def _is_verbatim_tts_audio_target(
    modality: str,
    norm_model: str | None,
    merged_params: dict[str, Any] | None,
) -> bool:
    if str(modality or "").strip().lower() != "audio" or not norm_model:
        return False
    norm_low = str(norm_model).strip().lower()
    if (
        is_voice_clone_audio_model(norm_model)
        or norm_low == "deepseek:deepseek-tts"
        or norm_low.startswith("minimax:speech-")
    ):
        return True
    if norm_low == "volcengine:seed-audio-1.0":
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
    task_params: dict[str, dict[str, Any]] | None = None,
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

    pending_target_nids = list(
        dict.fromkeys(str(pt.target_node_id) for pt in all_pending if pt.target_node_id)
    )
    nodes_by_id: dict[str, CanvasNode] = {}
    if pending_target_nids:
        nd_rows = (
            await db.scalars(select(CanvasNode).where(CanvasNode.id.in_(pending_target_nids)))
        ).all()
        nodes_by_id = {n.id: n for n in nd_rows}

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
    clean_task_params = sanitize_approval_task_params(task_params)

    # Preload incoming image edges when any approved image task might override/switch to `wan2.7-image*`
    img_override_node_ids = [
        str(pt.target_node_id)
        for pt in to_approve
        if pt.target_node_id
        and (
            (
                nodes_by_id.get(pt.target_node_id).node_type  # type: ignore[union-attr]
                if nodes_by_id.get(pt.target_node_id) is not None
                else str((pt.result_payload or {}).get("modality") or "image")
            )
            == "image"
        )
    ]
    nodes_with_incoming_img_edge: set[str] = set()
    if img_override_node_ids:
        in_edges_img = list(
            (
                await db.scalars(
                    select(CanvasEdge).where(
                        CanvasEdge.canvas_id == locked_run.canvas_id,
                        CanvasEdge.target_node_id.in_(img_override_node_ids),
                    )
                )
            ).all()
        )
        src_ids_img = [
            e.source_node_id
            for e in in_edges_img
            if e.source_node_id
            and str((e.edge_meta or {}).get("relation") or "").strip().lower() != "derived"
        ]
        if src_ids_img:
            src_img_ids = set(
                (
                    await db.scalars(
                        select(CanvasNode.id).where(
                            CanvasNode.id.in_(src_ids_img),
                            CanvasNode.node_type == "image",
                        )
                    )
                ).all()
            )
            for e in in_edges_img:
                if (
                    e.source_node_id in src_img_ids
                    and str((e.edge_meta or {}).get("relation") or "").strip().lower()
                    != "derived"
                ):
                    nodes_with_incoming_img_edge.add(e.target_node_id)

    for pt in to_approve:
        nd_ov = nodes_by_id.get(pt.target_node_id or "")
        eff_mod = (
            nd_ov.node_type
            if nd_ov is not None
            else str((pt.result_payload or {}).get("modality") or "image")
        )
        override_raw = clean_task_models.get(pt.id)
        param_patch_ov = normalize_modality_approval_param_patch(
            eff_mod, clean_task_params.get(pt.id)
        )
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
            raw_node_m = (
                str((nd_ov.config or {}).get("model") or "").strip()
                if nd_ov is not None
                else ""
            )
            norm_node_m, node_m_err = (
                normalize_node_model_spec(eff_mod, raw_node_m)
                if raw_node_m
                else (None, None)
            )
            raw_pl_m = str((pt.result_payload or {}).get("model_spec") or "").strip()
            norm_pl_m = (
                (normalize_node_model_spec(eff_mod, raw_pl_m)[0] or raw_pl_m)
                if raw_pl_m
                else ""
            )
            if param_patch_ov:
                eff_existing_m = (
                    norm_node_m if (norm_node_m and node_m_err is None) else norm_pl_m
                )
                prev_m = norm_pl_m or eff_existing_m
                norm_m = eff_existing_m
            else:
                if nd_ov is None or not raw_node_m or not norm_node_m or node_m_err is not None:
                    continue
                if norm_node_m == norm_pl_m:
                    continue
                prev_m = norm_pl_m
                norm_m = norm_node_m

        pl_ov = dict(pt.result_payload or {})
        if norm_m:
            pl_ov["model_spec"] = norm_m
        if norm_m and norm_m != prev_m:
            pl_ov["user_overrode_model"] = norm_m
            pl_ov["previous_model_spec"] = prev_m
            if nd_ov is not None:
                locked_models = dict(state.get("approval_user_locked_models") or {})
                locked_models[nd_ov.id] = norm_m
                state["approval_user_locked_models"] = locked_models

        if param_patch_ov:
            pl_p_patch = dict(pl_ov.get("params") or {})
            pl_p_patch.update(param_patch_ov)
            pl_ov["params"] = pl_p_patch

        if eff_mod == "audio" and isinstance(pl_ov.get("params"), dict):
            pl_p_ov = dict(pl_ov["params"])
            if _is_cross_provider_incompatible_voice_id(pl_p_ov.get("voice_id"), norm_m):
                pl_p_ov.pop("voice_id", None)
                pl_ov["params"] = pl_p_ov

        nd_existing_params = dict(
            ((nd_ov.config or {}) if nd_ov is not None else {}).get("params") or {}
        )
        if param_patch_ov:
            nd_existing_params.update(param_patch_ov)
        pre_combined_p_ov = {
            **dict(pl_ov.get("params") or {}),
            **nd_existing_params,
        }

        did_clamp_img_4k = False
        if eff_mod == "image" and bool(override_raw or (norm_m and norm_m != prev_m)):
            has_img_refs_pt = bool(
                (nd_ov is not None and nd_ov.id in nodes_with_incoming_img_edge)
                or pre_combined_p_ov.get("reference_images")
                or str(
                    pre_combined_p_ov.get("reference_image_url")
                    or pre_combined_p_ov.get("image_url")
                    or pre_combined_p_ov.get("mask_url")
                    or pre_combined_p_ov.get("annotated_ref_url")
                    or ""
                ).strip()
                or (
                    isinstance(pre_combined_p_ov.get("_ephemeral_inpaint"), dict)
                    and pre_combined_p_ov["_ephemeral_inpaint"].get("mask_url")
                )
                or (
                    isinstance(pl_ov.get("ephemeral_inpaint"), dict)
                    and pl_ov["ephemeral_inpaint"].get("mask_url")
                )
            )
            if should_clamp_image_4k_to_2k_for_override(
                norm_m, has_reference_images=has_img_refs_pt
            ):
                if clamp_image_4k_params_in_place(pre_combined_p_ov):
                    did_clamp_img_4k = True
                pl_p_img = dict(pl_ov.get("params") or {})
                if clamp_image_4k_params_in_place(pl_p_img) or did_clamp_img_4k:
                    for k_sz in ("size", "resolution"):
                        if k_sz in pre_combined_p_ov and pre_combined_p_ov[k_sz] == "2K":
                            if k_sz in pl_p_img or k_sz == "size":
                                pl_p_img[k_sz] = "2K"
                    pl_ov["params"] = pl_p_img

        clamped_combined_p_ov = (
            clamp_video_params_for_model(norm_m, dict(pre_combined_p_ov))
            if (eff_mod == "video" and norm_m)
            else pre_combined_p_ov
        )
        if eff_mod == "video" and (
            isinstance(pl_ov.get("params"), dict) or clamped_combined_p_ov != pre_combined_p_ov
        ):
            pl_p_vid = dict(pl_ov.get("params") or {})
            for rk in set(pre_combined_p_ov) - set(clamped_combined_p_ov):
                pl_p_vid.pop(rk, None)
            for ck, cv in clamped_combined_p_ov.items():
                if ck in pl_p_vid or pre_combined_p_ov.get(ck) != cv:
                    pl_p_vid[ck] = cv
            pl_ov["params"] = pl_p_vid

        merged_p_ov = dict(clamped_combined_p_ov)
        if eff_mod in ("video", "audio") and (bool(override_raw) or norm_m != prev_m):
            nd_prompt_ov = (
                str((nd_ov.config or {}).get("prompt") or "").strip()
                if nd_ov is not None
                else ""
            )
            eff_prompt_ov = str(
                nd_prompt_ov or pt.instruction or pl_ov.get("prompt") or ""
            ).strip()
            if not eff_prompt_ov and not allows_empty_generation_prompt(
                eff_mod, norm_m, merged_p_ov
            ):
                nd_lbl_ov = (
                    (nd_ov.title if nd_ov is not None else "") or pt.title or pt.id
                ).strip()
                raise ValueError(
                    f"节点「{nd_lbl_ov}」当前提示词为空，切换至 {norm_m} 前请先填写生成提示词"
                )

        is_verbatim_audio_target = _is_verbatim_tts_audio_target(eff_mod, norm_m, merged_p_ov)
        pl_extracted_prompt: str | None = None
        if is_verbatim_audio_target:
            if "prompt" in pl_ov and isinstance(pl_ov.get("prompt"), str):
                cleaned_pl_p, pl_was_ext = _extract_spoken_script_for_target(
                    pl_ov.get("prompt"), norm_m
                )
                if pl_was_ext and cleaned_pl_p:
                    pl_ov["prompt"] = cleaned_pl_p
                    pl_extracted_prompt = cleaned_pl_p
            if pt.instruction:
                cleaned_inst, inst_was_ext = _extract_spoken_script_for_target(
                    pt.instruction, norm_m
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
            if norm_m:
                if norm_m != prev_m:
                    if ncfg_ov.get("model") != norm_m or ncfg_ov.get("model_source") != "user":
                        ncfg_ov["model"] = norm_m
                        ncfg_ov["model_source"] = "user"
                        cfg_changed = True
                elif ncfg_ov.get("model") != norm_m:
                    ncfg_ov["model"] = norm_m
                    cfg_changed = True

            if param_patch_ov:
                nd_p_patch = dict(ncfg_ov.get("params") or {})
                before_nd_p_patch = dict(nd_p_patch)
                nd_p_patch.update(param_patch_ov)
                if nd_p_patch != before_nd_p_patch:
                    ncfg_ov["params"] = nd_p_patch
                    cfg_changed = True

            if eff_mod == "image" and did_clamp_img_4k:
                nd_p_img = dict(ncfg_ov.get("params") or {})
                before_nd_p_img = dict(nd_p_img)
                clamp_image_4k_params_in_place(nd_p_img)
                if "size" not in nd_p_img and "resolution" not in nd_p_img:
                    nd_p_img["size"] = "2K"
                if nd_p_img != before_nd_p_img:
                    ncfg_ov["params"] = nd_p_img
                    cfg_changed = True

            if eff_mod == "video" and (
                isinstance(ncfg_ov.get("params"), dict)
                or clamped_combined_p_ov != pre_combined_p_ov
            ):
                nd_p_vid = dict(ncfg_ov.get("params") or {})
                before_nd_p_vid = dict(nd_p_vid)
                for rk in set(pre_combined_p_ov) - set(clamped_combined_p_ov):
                    nd_p_vid.pop(rk, None)
                for ck, cv in clamped_combined_p_ov.items():
                    if ck in nd_p_vid or pre_combined_p_ov.get(ck) != cv:
                        nd_p_vid[ck] = cv
                if nd_p_vid != before_nd_p_vid:
                    ncfg_ov["params"] = nd_p_vid
                    cfg_changed = True

            if eff_mod == "audio" and isinstance(ncfg_ov.get("params"), dict):
                nd_p_ov = dict(ncfg_ov["params"])
                if _is_cross_provider_incompatible_voice_id(nd_p_ov.get("voice_id"), norm_m):
                    nd_p_ov.pop("voice_id", None)
                    ncfg_ov["params"] = nd_p_ov
                    cfg_changed = True

            if is_verbatim_audio_target:
                raw_nd_p = ncfg_ov.get("prompt")
                if isinstance(raw_nd_p, str) and raw_nd_p.strip():
                    cleaned_nd_p, nd_was_ext = _extract_spoken_script_for_target(
                        raw_nd_p, norm_m
                    )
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

    # Validate user credentials ONLY on the remaining approved tasks (single Fernet decrypt pass)!
    if current_user is not None and to_approve:
        is_mocked_cred_check = (
            require_user_credentials_for_generation
            is not _ORIG_REQUIRE_USER_CREDENTIALS_FOR_GENERATION
        )
        hoisted_user_reg = None
        if not is_mocked_cred_check:
            creds = read_user_credentials(current_user)
            hoisted_user_reg = get_registry_for_credentials(
                deepseek_api_key=creds.get("deepseek_api_key", ""),
                ark_api_key=creds.get("volcengine_ark_api_key", ""),
                speech_api_key=creds.get("volcengine_speech_api_key", ""),
                speech_app_id=creds.get("volcengine_speech_app_id", ""),
                speech_access_token=creds.get("volcengine_speech_access_token", ""),
                icl_speaker_id=creds.get("volcengine_icl_speaker_id", ""),
                dashscope_api_key=creds.get("dashscope_api_key", ""),
                dashscope_base_url=creds.get("dashscope_endpoint", ""),
                minimax_api_key=creds.get("minimax_api_key", ""),
                kling_api_key=creds.get("kling_api_key", ""),
                kling_access_key=creds.get("kling_access_key", ""),
                kling_secret_key=creds.get("kling_secret_key", ""),
            )
        checked_cred_pairs: set[tuple[str, str]] = set()
        for pt in to_approve:
            pl = dict(pt.result_payload or {})
            if not pl.get("allow_sandbox"):
                nd = nodes_by_id.get(pt.target_node_id) if pt.target_node_id else None
                if nd is not None:
                    eff_mod_cred = str(nd.node_type or "").strip().lower()
                    eff_m = (nd.config or {}).get("model") or pl.get("model_spec")
                else:
                    eff_mod_cred = str(
                        pl.get("modality")
                        or (pt.assigned_agent or "").removesuffix("_agent")
                        or ""
                    ).strip().lower()
                    eff_m = pl.get("model_spec") if eff_mod_cred else None
                if eff_mod_cred:
                    pair_key = (eff_mod_cred, str(eff_m or "").strip())
                    if pair_key in checked_cred_pairs:
                        continue
                    checked_cred_pairs.add(pair_key)
                    if is_mocked_cred_check or hoisted_user_reg is None:
                        require_user_credentials_for_generation(
                            current_user,
                            modality=eff_mod_cred,
                            model_spec=eff_m,
                        )
                    else:
                        try:
                            assert_registry_can_generate(
                                hoisted_user_reg,
                                modality=eff_mod_cred,
                                model_spec=eff_m,
                            )
                        except RuntimeError as exc:
                            raise HTTPException(status_code=400, detail=str(exc)) from exc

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
                if eff_mod_none and pt.id in clean_task_params:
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
                if nd.status == "idle":
                    stamp_node_skip_reason(nd, "skipped")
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
            skip_rsn = (nd.config or {}).get("last_skip_reason")
            await _safe_publish(
                locked_run.canvas_id,
                CanvasEvent(
                    type="node.status",
                    canvas_id=locked_run.canvas_id,
                    run_id=locked_run.id,
                    node_id=nd.id,
                    data={
                        "status": nd.status,
                        "progress": 0,
                        "message": msg,
                        **({"last_skip_reason": skip_rsn} if skip_rsn else {}),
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
        pl["explicitly_approved"] = True
        pl["high_cost_approved"] = True
        pl["estimated_cny"] = est
        if nd is not None:
            ncfg = dict(nd.config or {})
            has_explicit_cfg_prompt = "prompt" in ncfg and ncfg.get("prompt") is not None
            latest_prompt = str(ncfg.get("prompt") or "").strip()
            eff_fin_m = str(ncfg.get("model") or pl.get("model_spec") or "").strip()
            eff_fin_p = {
                **dict(pl.get("params") or {}),
                **(dict(ncfg["params"]) if isinstance(ncfg.get("params"), dict) else {}),
            }
            if latest_prompt:
                pt.instruction = latest_prompt
            elif has_explicit_cfg_prompt and allows_empty_generation_prompt(
                nd.node_type, eff_fin_m, eff_fin_p
            ):
                pt.instruction = ""
                if "prompt" in pl:
                    pl["prompt"] = ""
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
        part_skip_rsn = (nd.config or {}).get("last_skip_reason")
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=nd.id,
                data={
                    "status": nd.status,
                    "progress": 0,
                    "message": msg,
                    **({"last_skip_reason": part_skip_rsn} if part_skip_rsn else {}),
                },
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
                nd.status = _reset_cancelled_node_status(nd)
                if nd.status == "idle":
                    stamp_node_skip_reason(nd, "skipped")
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
        rej_skip_rsn = (nd.config or {}).get("last_skip_reason")
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="node.status",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                node_id=nd.id,
                data={
                    "status": nd.status,
                    "progress": 0,
                    "message": "已跳过本批自动生成",
                    **({"last_skip_reason": rej_skip_rsn} if rej_skip_rsn else {}),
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
