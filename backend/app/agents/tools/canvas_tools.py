"""Canvas graph manipulation, deep node inspection, and lightweight client UI action tools."""

from __future__ import annotations

import asyncio
import base64
import difflib
import inspect as py_inspect
import logging
import math
import re
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import BinaryContent, RunContext, ToolReturn
from sqlalchemy import or_, select

from app.agents.aliases import is_group_node
from app.agents.audio_evidence import ASR_PERMISSION_NOTICE, probe_audio_signal, transcript_caution
from app.agents.canvas_ops import _as_str_list, execute_canvas_ops_batch
from app.agents.character_cards import (
    merge_character_cards,
    resolve_character_card_live_urls,
)
from app.agents.context import (
    _has_valid_media_caption,
    extract_node_pin_colors,
    format_edge_slot_badge,
)
from app.agents.deps import AgentDeps
from app.agents.perception import (
    DEEPSEEK_SUPPORTED_IMAGE_MIMES,
    MAX_DEEPSEEK_VISION_BYTES,
    MAX_FLASH_INLINE_IMAGES,
    MAX_MEDIA_INLINE_BYTES,
    VIDEO_KEYFRAMES_PROMPT,
    VIDEO_PERCEPTION_PROMPT,
    LoadedMedia,
    _audited_vlm_generate_text,
    _extract_storage_object_key,
    _infer_media_temp_suffix,
    _is_local_storage_backed,
    _is_safe_download_url,
    _normalize_image_for_deepseek_vision,
    _perceive_single_node,
    _run_ark_video_stream_understanding,
    _stream_transcribe_pcm_with_audit,
    answer_visual_question_with_vlm,
    batch_hydrate_character_cards,
    build_video_keyframes_sheet,
    is_vision_capable_agent_model,
    load_node_media,
    perceive_media_nodes_for_agent,
    probe_node_media_timeline,
    resolve_node_version_url,
)
from app.agents.tool_lease import STALE_TURN, current_turn
from app.agents.tools.common import (
    _check_loop_breaker,
    _drain_steers_suffix,
    _safe_publish,
    check_mid_turn_probe_write_block,
    emit_step,
)
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.services.canvas_access import has_canvas_access
from app.storage.auth import is_storage_object_key_authorized, normalize_storage_object_key

_CLOSING_EXT_TAG_RE = re.compile(
    r"<\s*/?\s*(?:external_content|memory-guidance)\b[^>]*>?",
    re.IGNORECASE,
)
_SRT_CUE_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})")
_UI_ACTION_STEP_PREFIX = "正在准备界面快捷操作"
_VIDEO_ASR_TIMEOUT_SEC = 15.0
_VIDEO_ASR_MAX_SEC = 90
logger = logging.getLogger(__name__)


class SpecOptionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str
    description: str = ""


class SpecQuestionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    header: str
    question: str = ""
    multi_select: bool = False
    options: list[SpecOptionItem] = Field(default_factory=list)


def _escape_external_content(text: str) -> str:
    return _CLOSING_EXT_TAG_RE.sub(
        lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        text or "",
    )


def _coerce_version_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _extract_node_timeline_spec_dict(
    nd: CanvasNode,
    version: int | None = None,
) -> dict[str, Any] | None:
    cfg_tl = (nd.config or {}).get("timeline_spec") if isinstance(nd.config, dict) else None
    if version is not None:
        target_ver = _coerce_version_int(version)
        if target_ver is None:
            return None
        out_d = dict(nd.output or {})
        for v_item in reversed(list(out_d.get("versions") or [])):
            if not isinstance(v_item, dict):
                continue
            if _coerce_version_int(v_item.get("version")) == target_ver:
                v_tl = v_item.get("timeline_spec")
                if isinstance(v_tl, dict):
                    return v_tl
                break
        raw_act = _coerce_version_int(out_d.get("active_version"))
        nd_ver = _coerce_version_int(nd.version)
        active_ver = (
            raw_act if (raw_act is not None and raw_act > 0) else (nd_ver if (nd_ver is not None and nd_ver > 0) else 1)
        )
        if active_ver == target_ver and isinstance(cfg_tl, dict):
            return cfg_tl
        return None
    return cfg_tl if isinstance(cfg_tl, dict) else None


def _canvas_node_to_media_ref_info(nd: CanvasNode) -> Any:
    from app.services.timeline_spec import MediaRefInfo

    out_d = dict(nd.output or {})
    cfg_d = dict(nd.config or {})
    url_s = str(out_d.get("url") or "").strip()
    is_svg = nd.node_type == "video" and (
        url_s.lower().startswith("data:image/svg+xml")
        or str(out_d.get("mime_type") or "").strip().lower() == "image/svg+xml"
    )
    has_media = bool(not is_group_node(nd) and url_s and not is_svg)
    raw_dur = out_d.get("duration")
    if raw_dur is None and isinstance(cfg_d.get("params"), dict):
        raw_dur = cfg_d["params"].get("duration")
    dur_sec: float | None = None
    if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) and float(raw_dur) > 0:
        d_f = float(raw_dur)
        dur_sec = d_f / 1000.0 if d_f > 3600.0 else d_f
    act_ver = int(out_d.get("active_version") or nd.version or 1) if has_media else None
    return MediaRefInfo(
        node_id=nd.id,
        node_type=nd.node_type,
        active_version=act_ver,
        duration_sec=dur_sec,
        has_media=has_media,
        title=nd.title or "",
    )


async def _extract_node_media_anchors(
    node: CanvasNode,
    storage: Any,
    *,
    target_url: str,
    requester_user_id: str | None,
    preauthorized_keys: set[str],
    version_meta: dict[str, Any] | None = None,
    is_historical: bool = False,
) -> dict[str, Any] | None:
    from app.services.media_anchors import get_media_anchors_for_path

    media = await load_node_media(
        node,
        storage,
        target_url=target_url,
        max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
        db=None,
        requester_user_id=requester_user_id,
        preauthorized_keys=preauthorized_keys,
        allow_temp_file=True,
    )
    if media is None or (media.local_path is None and not media.data):
        if media is not None:
            media.cleanup()
        return None
    kind: Literal["audio", "video"] = "video" if node.node_type == "video" else "audio"
    if is_historical:
        obj_key = _extract_storage_object_key({}, target_url, storage)
        if not obj_key and isinstance(version_meta, dict) and version_meta.get("object_key"):
            cand_v_key = str(version_meta["object_key"]).strip()
            active_key = str((node.output or {}).get("object_key") or "").strip()
            active_url = str((node.output or {}).get("url") or "").strip()
            if cand_v_key and (cand_v_key != active_key or target_url == active_url):
                obj_key = _extract_storage_object_key({"object_key": cand_v_key}, target_url, storage) or cand_v_key
    else:
        eff_meta = dict(version_meta) if isinstance(version_meta, dict) else dict(node.output or {})
        obj_key = (
            _extract_storage_object_key(eff_meta, target_url, storage) or str(eff_meta.get("object_key") or "").strip()
        )
    norm_obj_key = normalize_storage_object_key(obj_key) if obj_key else None
    cache_src = str(norm_obj_key or target_url)
    try:
        if media.local_path is not None and media.local_path.is_file():
            return await get_media_anchors_for_path(media.local_path, kind=kind, cache_key_src=cache_src)
        if media.data:
            ext = ".mp4" if kind == "video" else ".mp3"
            with tempfile.TemporaryDirectory(prefix="lumen_anchors_") as td:
                p = Path(td) / f"media{ext}"
                p.write_bytes(media.data)
                return await get_media_anchors_for_path(p, kind=kind, cache_key_src=cache_src)
    except Exception:
        return None
    finally:
        media.cleanup()
    return None


def _format_timeline_mapped_anchors_for_agent(
    spec: Any,
    mapped: list[dict[str, Any]],
    anchors_by_key: dict[str, dict[str, Any]],
    *,
    max_chars: int = 520,
) -> str:
    from app.services.timeline_spec import XFADE_TRANSITIONS, compute_timeline_layout

    layout = compute_timeline_layout(spec)
    cut_items: list[str] = []
    for cl in layout.clips[1:]:
        cut_t = cl.start_sec + (cl.transition_sec / 2.0 if cl.transition_type in XFADE_TRANSITIONS else 0.0)
        cut_items.append(f"{cut_t:.2f}s@{cl.clip_id}")

    bgm_bpm: float | None = None
    if spec.bgm is not None:
        bgm_k = spec.bgm.sfx_id if spec.bgm.source_type == "builtin_sfx" else spec.bgm.node_id
        bgm_anc = anchors_by_key.get(bgm_k or "")
        if isinstance(bgm_anc, dict) and isinstance(bgm_anc.get("estimated_bpm"), (int, float)):
            bgm_bpm = float(bgm_anc["estimated_bpm"])

    def _pick_top(items: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
        if len(items) <= n:
            return sorted(items, key=lambda x: float(x.get("t") or 0.0))
        by_str = sorted(
            items,
            key=lambda x: (
                -float(x["strength"]) if isinstance(x.get("strength"), (int, float)) else 0.0,
                float(x.get("t") or 0.0),
            ),
        )[:n]
        return sorted(by_str, key=lambda x: float(x.get("t") or 0.0))

    vid_anchors = [m for m in mapped if m.get("role") == "video"]
    vo_anchors = [m for m in mapped if m.get("role") == "voice"]
    bgm_beats = [m for m in mapped if m.get("role") == "bgm" and m.get("kind") == "beat"]
    bgm_onsets = [m for m in mapped if m.get("role") == "bgm" and m.get("kind") == "onset"]
    sfx_anchors = [m for m in mapped if m.get("role") == "sfx"]

    kind_cn = {
        "scene_cut": "切镜",
        "motion": "动作",
        "onset": "重音",
        "beat": "节拍",
        "silence_start": "气口起",
        "silence_end": "气口止",
    }

    def _build(n: int) -> str:
        lines = [
            f"成片时间轴坐标（r{spec.revision} · 总长 {layout.total_duration_sec:.2f}s，"
            "已按入出点/倍速/定格/循环换算）："
        ]
        if cut_items:
            lines.append("  - 镜头切点: " + ", ".join(cut_items[: max(2, n)]))
        if vid_anchors and n > 0:
            picked = _pick_top(vid_anchors, n)
            lines.append(
                "  - 画面锚点: "
                + ", ".join(
                    f"{float(x['t']):.2f}s@{x.get('clip_id') or '?'}({kind_cn.get(str(x.get('kind')), x.get('kind'))})"
                    for x in picked
                )
            )
        if vo_anchors and n > 0:
            picked = _pick_top(vo_anchors, n)
            lines.append(
                "  - 配音锚点: "
                + ", ".join(
                    f"{float(x['t']):.2f}s@{x.get('clip_id') or '?'}({kind_cn.get(str(x.get('kind')), x.get('kind'))})"
                    for x in picked
                )
            )
        if (bgm_beats or bgm_onsets) and n > 0:
            bpm_lbl = f"(BPM≈{bgm_bpm:.0f}估计)" if bgm_bpm else ""
            src_bgm = bgm_beats if bgm_beats else bgm_onsets
            picked = _pick_top(src_bgm, max(2, n + 2))
            lines.append(f"  - 配乐节拍{bpm_lbl}: " + ", ".join(f"{float(x['t']):.2f}s@bgm" for x in picked))
        if sfx_anchors and n > 0:
            picked = _pick_top(sfx_anchors, max(1, n // 2))
            lines.append(
                "  - 音效峰值: " + ", ".join(f"{float(x['t']):.2f}s@{x.get('clip_id') or 'sfx'}" for x in picked)
            )
        if len(lines) == 1 or (len(lines) == 2 and cut_items and not mapped):
            lines.append("  - 源素材锚点: 无明显瞬态/切镜峰值")
        return "\n".join(lines)

    for cap_n in (10, 8, 6, 4, 3, 2, 1):
        txt = _build(cap_n)
        if len(txt) <= max_chars:
            return txt
    txt = _build(1)
    return txt[: max(0, max_chars - 1)] + "…" if len(txt) > max_chars else txt


def _format_node_color_meta(cfg: dict[str, Any], node_type: str = "") -> str:
    from app.core.model_catalog import get_default_node_model_spec, normalize_node_model_spec

    pins = extract_node_pin_colors(cfg)
    card_c = str(cfg.get("card_color") or "").strip()
    raw_m = str(cfg.get("model") or "").strip()
    bits: list[str] = []
    if node_type in ("image", "video", "audio") or raw_m:
        norm_m, _ = normalize_node_model_spec(node_type, raw_m) if raw_m else (None, None)
        eff_m = (
            norm_m
            or raw_m
            or (get_default_node_model_spec(node_type) if node_type in ("image", "video", "audio") else "")
        )
        if eff_m:
            bits.append(f"model={eff_m}")
    if pins:
        bits.append(f"pin_colors=[{','.join(pins)}]")
    if card_c and card_c.lower() not in ("default", "none"):
        bits.append(f"card_color={card_c}")
    return f" ({', '.join(bits)})" if bits else ""


def _parse_srt_cues(text: str) -> list[tuple[float, float]]:
    cues: list[tuple[float, float]] = []
    for m in _SRT_CUE_RE.finditer(text or ""):
        ms1 = m.group(4).ljust(3, "0")[:3]
        ms2 = m.group(8).ljust(3, "0")[:3]
        t_start = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(ms1) / 1000.0
        t_end = int(m.group(5)) * 3600 + int(m.group(6)) * 60 + int(m.group(7)) + int(ms2) / 1000.0
        cues.append((round(t_start, 3), round(t_end, 3)))
    return cues


async def _hydrate_character_cards_live_urls(
    db: Any,
    *,
    canvas_id: str,
    cards: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not cards or db is None or not canvas_id:
        return cards
    sig_rc = py_inspect.signature(resolve_character_card_live_urls)
    if "cards" in sig_rc.parameters:
        res = await resolve_character_card_live_urls(  # type: ignore[call-arg]
            db, canvas_id=canvas_id, cards=cards
        )
        if isinstance(res, list) and all(isinstance(x, dict) for x in res):
            return res
    return await batch_hydrate_character_cards(db, canvas_id, cards)


async def _preauthorize_inspect_storage_keys(
    db: Any,
    *,
    storage: Any,
    canvas_id: str | None,
    requester_user_id: str | None,
    url_items: Sequence[tuple[CanvasNode | None, str, dict[str, Any], bool]],
    cards: Sequence[dict[str, Any]] = (),
) -> tuple[dict[str, set[str]], set[str]]:
    """Pre-authorize storage keys sequentially (cached by prefix) so parallel inspect runs safely with `db=None`."""
    preauth_by_node: dict[str, set[str]] = {}
    shared_preauth: set[str] = set()
    if storage is None:
        return preauth_by_node, shared_preauth

    canvas_prefix_cache: dict[str, bool] = {}
    exact_key_cache: dict[tuple[str, str], bool] = {}

    async def _check_norm_key(norm_key: str, scope_cid: str | None) -> bool:
        parts = norm_key.split("/")
        prefix = parts[0].lower() if parts else ""
        if prefix in ("users", "avatars") and len(parts) >= 3 and requester_user_id and parts[1] == requester_user_id:
            return True
        if prefix == "canvas" and len(parts) >= 2 and parts[1]:
            tcid = parts[1]
            if requester_user_id is None and scope_cid and tcid == scope_cid:
                return True
            if requester_user_id and db is not None:
                if tcid not in canvas_prefix_cache:
                    t_cvs = await db.get(Canvas, tcid)
                    canvas_prefix_cache[tcid] = await has_canvas_access(db, t_cvs, requester_user_id)
                if canvas_prefix_cache[tcid]:
                    return True
        ck = (norm_key, scope_cid or "")
        if ck in exact_key_cache:
            return exact_key_cache[ck]
        ok = await is_storage_object_key_authorized(
            norm_key,
            db=db,
            requester_user_id=requester_user_id,
            canvas_id=scope_cid,
            allow_unauthenticated_same_canvas=(requester_user_id is None),
        )
        exact_key_cache[ck] = ok
        return ok

    for nd, url, meta, is_hist in url_items:
        clean_u = (url or "").strip()
        if not clean_u or clean_u.startswith("data:"):
            continue
        scope_cid = (nd.canvas_id if nd is not None else None) or canvas_id
        obj_key = _extract_storage_object_key(meta if not is_hist else {}, clean_u, storage)
        norm_k = normalize_storage_object_key(obj_key) if obj_key else None
        if norm_k and await _check_norm_key(norm_k, scope_cid):
            if nd is not None:
                preauth_by_node.setdefault(nd.id, set()).add(norm_k)
            else:
                shared_preauth.add(norm_k)

    for cc in cards:
        if not isinstance(cc, dict):
            continue
        for raw_u in [*list(cc.get("reference_image_urls") or []), cc.get("avatar_url")]:
            cu = str(raw_u or "").strip()
            if not cu or cu.startswith("data:"):
                continue
            ckey = _extract_storage_object_key({}, cu, storage)
            norm_ck = normalize_storage_object_key(ckey) if ckey else None
            if norm_ck and norm_ck not in shared_preauth:
                if await _check_norm_key(norm_ck, canvas_id):
                    shared_preauth.add(norm_ck)

    return preauth_by_node, shared_preauth


async def canvas_ops(ctx: RunContext[AgentDeps], ops: list[dict[str, Any]]) -> str:
    """批量执行画布操作(≤100项,每项含op):
- create_node:{ref?,node_type:"text"|"image"|"video"|"audio",title,text?,prompt?,model?,params?,\
placement?:"right_of"|"left_of"|"below"|"above"|"in_group"|"near_selection"|"at_anchor"|"in_view",\
anchor?,url?,attachment_index?,asset_id?,card_color?,pin_color?}
- update_node/duplicate_node/move_nodes:{target,title?,text?,prompt?,model?,params?,card_color?}/\
{target,ref?,title?,placement?}/{targets:[],placement?,anchor?,dx?,dy?}
- delete_nodes:{targets:[],delete_members?:false}
- connect/disconnect:{source,target,slot?}
- group/ungroup/update_group:{ref?,title,color?,members:[]}/{target}/\
{target,title?,color?,add_members?:[],remove_members?:[]}
- auto_layout:{mode:"flow"|"grid"|"row"|"storyboard"|"ab_compare"|"moodboard"|"scenes",targets?:[],group?}
- set_active_version/split_version:{target,version,ref?,title?}
- lock/pin:{targets:[],locked?:bool}/{target,color|colors}
- add_comment/reply_comment/resolve_comment:{text,target?}/{comment_id,text,resolve?}/{comment_id}
- 素材库:save_to_assets({target?|attachment_index?,title?,folder?,space_type?})|\
update_asset({asset_id,title?,folder?,space_type?})|delete_assets({asset_ids:[],scope?})|\
manage_asset_folder({action:"create"|"delete",name,space_type?})
- 模板库:save_template({name,description?,tags?:[],targets?:[],group?,overwrite_template_id?})|\
apply_template({template_id?,query?})|update_template({template_id,name?,description?,tags?:[]})|\
delete_templates({template_ids:[]})
- 角色卡/圣经:upsert_character_card({card_id?,name?,aliases?:[],scope?,role_tag?,description?,\
negative_prompt?,voice_id?,voice_node?,ark_asset_id?,source_nodes?:[],attachment_index?,asset_id?,\
add_source_nodes?,remove_source_nodes?,copy_from_card_id?})|delete_character_card({card_id?,name?,scope?})|\
upsert_production_bible({...})
- export_rough_cut:{ref?,video_targets?:[],group?,audio_target?,bgm_target?,subtitle_target?,\
subtitle_srt?,subtitles?:[{start,end,text}],auto_align_subtitles?:bool,subtitle_style?,sfx_items?:[],\
clip_audio_mode?,ratio?,transition?,resolution?,title?}(支持**重点词**)
- edit_timeline:{target,expected_revision?,render?:false,quality?,timeline_ops:[{type:...}]}\
(含set_subtitle cues:[{start_sec,end_sec,text}]与视频scale)
- 工坊:video_breakdown|video_clip|extract_video_frame|extend_video|audio_clip|image_process|\
image_studio_prompt|rename_canvas(详参load_skill)"""
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    probe_block = check_mid_turn_probe_write_block(deps)
    if probe_block:
        return probe_block
    deps.canvas_ops_in_flight += 1
    deps.canvas_ops_idle_event.clear()
    try:
        async with deps.op_lock:
            from app.agents.execution_scope import current_scope
            from app.agents.rework import instruction_key, stop_after_local_failure

            if (
                deps.failed_edit_instruction
                and deps.failed_edit_instruction == instruction_key(current_scope(deps).text)
                and not all(
                    isinstance(op, dict) and op.get("op") == "reply_comment" and not op.get("resolve") for op in ops
                )
            ):
                return "已按用户要求停止。请说明失败原因和保留版本，不要继续修改。"
            breaker = _check_loop_breaker(deps, "canvas_ops", ops)
            if deps.loop_breaker_triggered and breaker:
                return breaker
            breaker_suffix = f"\n\n{breaker}" if breaker else ""
            res = await execute_canvas_ops_batch(
                deps=deps,
                ops=ops,
                tool_call_id=tc_id,
            )
            stop_after_local_failure(deps, ops, res)
            if not res.get("ok"):
                err_preview = str(res.get("error") or res.get("results_text") or "")[:36]
                await emit_step(
                    deps,
                    tool="canvas_ops",
                    summary=f"画布操作未生效：{err_preview}",
                    status="error",
                    tool_call_id=tc_id,
                )
                steer = await _drain_steers_suffix(deps)
                err_body = str(res.get("results_text") or "").strip() or f"画布操作失败：{res.get('error', '未知错误')}"
                return err_body + steer + breaker_suffix
            step_status = "warning" if int(res.get("failed_count") or 0) > 0 else "done"
            await emit_step(
                deps,
                tool="canvas_ops",
                summary=str(res.get("summary") or "画布操作"),
                node_ids=list(res.get("node_ids") or []),
                status=step_status,
                cursor_pos=res.get("cursor_pos"),
                tool_call_id=tc_id,
            )
            steer = await _drain_steers_suffix(deps)
            return str(res.get("results_text") or "") + steer + breaker_suffix
    finally:
        deps.canvas_ops_in_flight = max(0, deps.canvas_ops_in_flight - 1)
        if deps.canvas_ops_in_flight == 0:
            deps.canvas_ops_idle_event.set()


def _has_volcengine_speech_creds(settings: Any) -> bool:
    return bool(
        getattr(settings, "volcengine_speech_api_key", None)
        or (
            getattr(settings, "volcengine_speech_app_id", None)
            and getattr(settings, "volcengine_speech_access_token", None)
        )
    )


def _format_asr_ts(sec: float) -> str:
    s = max(0.0, float(sec))
    mins = int(s // 60)
    rem = s - mins * 60
    return f"{mins:02d}:{rem:05.2f}" if mins > 0 else f"{rem:.2f}s"


def _extract_pcm_16k_from_video_sync(
    video_path: Path,
    pcm_path: Path,
    max_sec: int = _VIDEO_ASR_MAX_SEC,
    *,
    cancel_token: Any = None,
) -> bool:
    import imageio_ffmpeg

    from app.services.image_studio import run_ffmpeg_killable

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-i",
        str(video_path.resolve()),
        "-t",
        str(max_sec),
        "-vn",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        str(pcm_path.resolve()),
    ]
    proc = run_ffmpeg_killable(cmd, cwd=str(pcm_path.parent), timeout=12, cancel_token=cancel_token)
    return proc.returncode == 0 and pcm_path.is_file() and pcm_path.stat().st_size > 0


DASHSCOPE_INLINE_RAW_MAX_BYTES = 7 * 1024 * 1024


def _extract_mp3_16k_from_video_sync(
    video_path: Path,
    mp3_path: Path,
    max_sec: int = _VIDEO_ASR_MAX_SEC,
    *,
    bitrate: str = "64k",
    cancel_token: Any = None,
) -> bool:
    import imageio_ffmpeg

    from app.services.image_studio import run_ffmpeg_killable

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-i",
        str(video_path.resolve()),
        "-t",
        str(max_sec),
        "-vn",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        bitrate,
        str(mp3_path.resolve()),
    ]
    proc = run_ffmpeg_killable(cmd, cwd=str(mp3_path.parent), timeout=12, cancel_token=cancel_token)
    return proc.returncode == 0 and mp3_path.is_file() and mp3_path.stat().st_size > 0


async def _run_video_audio_asr_extract(
    *,
    deps: AgentDeps,
    video_media: LoadedMedia | None,
    has_audio_track: bool | None = None,
    node: CanvasNode | None = None,
) -> str:
    """Extract timestamped spoken dialogue from a pre-loaded local video file (SAUC 2.0 first, Ark lite fallback).

    Strictly lock-free & DB-free so it can run safely inside `asyncio.gather` alongside VLM review.
    """
    if has_audio_track is False:
        return ""
    if video_media is None or (video_media.local_path is None and not video_media.data):
        return ""

    settings = getattr(deps.models, "settings", None)
    has_speech = _has_volcengine_speech_creds(settings)
    has_ark = bool(getattr(settings, "volcengine_ark_api_key", None))
    has_dashscope = bool(getattr(settings, "dashscope_api_key", None))
    if not has_speech and not has_ark and not has_dashscope:
        return ""

    from app.services.image_studio import (
        SubprocessCancelToken,
        activate_subprocess_cancel_token,
        reset_subprocess_cancel_token,
    )

    cancel_token = SubprocessCancelToken()

    def _extract_audio_bytes_sync(kind: Literal["pcm", "mp3", "mp3_compact"]) -> bytes | None:
        ctx_tok = activate_subprocess_cancel_token(cancel_token)
        try:
            with tempfile.TemporaryDirectory(prefix="lumen_va_asr_", ignore_cleanup_errors=True) as td_str:
                td = Path(td_str)
                src_video_path: Path | None = None
                if video_media.local_path is not None and video_media.local_path.is_file():
                    src_video_path = video_media.local_path
                elif video_media.data:
                    src_video_path = td / f"input_media{_infer_media_temp_suffix(video_media)}"
                    src_video_path.write_bytes(video_media.data)
                if src_video_path is None or not src_video_path.is_file():
                    return None
                if kind == "pcm":
                    out_p = td / "track_16k.pcm"
                    ok = _extract_pcm_16k_from_video_sync(src_video_path, out_p, cancel_token=cancel_token)
                else:
                    out_p = td / "track_16k.mp3"
                    ok = _extract_mp3_16k_from_video_sync(
                        src_video_path,
                        out_p,
                        bitrate="24k" if kind == "mp3_compact" else "64k",
                        cancel_token=cancel_token,
                    )
                if not ok:
                    return None
                return out_p.read_bytes()
        finally:
            reset_subprocess_cancel_token(ctx_tok)

    async def _run_inner() -> str:
        denied = ""
        # Path 1: Preferred SAUC 2.0 WebSocket ASR via speech API key or app_id + access_token
        if has_speech:
            try:
                pcm_bytes = await asyncio.to_thread(_extract_audio_bytes_sync, "pcm")
                if pcm_bytes:
                    aud_prov, _ = deps.models.resolve_audio("volcengine:seed-audio-1.0")
                    if hasattr(aud_prov, "stream_transcribe"):
                        sauc_txt = await _stream_transcribe_pcm_with_audit(
                            deps.models,
                            aud_prov,
                            pcm_bytes,
                            format_ts_fn=_format_asr_ts,
                            max_sec=_VIDEO_ASR_MAX_SEC,
                            node=node,
                            audit_deps=deps,
                            operation="inspect_media_asr",
                        )
                        if sauc_txt:
                            return "【专用听写 · SAUC】\n" + sauc_txt
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from app.providers.volcengine.audio import asr_permission_denied

                if asr_permission_denied(exc):
                    denied = ASR_PERMISSION_NOTICE
                logger.warning("video_audio SAUC unavailable: %s", denied or type(exc).__name__)

        # Path 2: Fallback audio-only transcription via Ark `doubao-seed-2-1-lite` or DashScope `qwen3.8-omni-flash`
        mp3_bytes: bytes | None = None
        asr_prompt = (
            "请逐句精准听写这段音频中的真实人声台词（包括高音调的人类幼崽/萌宝奶音/童声、卡通音与激动喊叫对白；"
            "不要猜测或脑补，不要描述画面），"
            "每句一行按 `[开始秒s–结束秒s] 原话台词` 输出（例如 `[1.20s–4.50s] 我不想上班`）；"
            "若纯音乐/纯环境音确无词句，只输出空字符串。"
        )
        if has_ark or has_dashscope:
            mp3_bytes = await asyncio.to_thread(_extract_audio_bytes_sync, "mp3")
            if not mp3_bytes or len(mp3_bytes) > 18 * 1024 * 1024:
                return denied
            data_uri = "data:audio/mpeg;base64," + base64.b64encode(mp3_bytes).decode("ascii")

            if has_ark:
                try:
                    from app.providers import TextGenerationRequest

                    aud_spec = deps.models.default_spec("audio_understanding")
                    if not aud_spec.startswith("volcengine:"):
                        aud_spec = "volcengine:doubao-seed-2-1-lite-260915"
                    llm_prov, llm_id = deps.models.resolve_llm(aud_spec)
                    res = await _audited_vlm_generate_text(
                        llm_prov,
                        TextGenerationRequest(
                            model_id=llm_id,
                            prompt=asr_prompt,
                            audio_urls=[data_uri],
                            thinking_enabled=False,
                            params={"max_tokens": 800, "temperature": 0.0},
                        ),
                        action="vlm_audio_asr_fallback",
                        node=node,
                        canvas_id=deps.canvas_id,
                        user_id=deps.requester_user_id,
                    )
                    raw_ans = str(getattr(res, "text", "") or "").strip()
                    if raw_ans and raw_ans not in ('""', "''", "无", "无人声", "无台词"):
                        return f"【{denied}备用听写 · 方舟，时码与逐字内容需复核】\n" + raw_ans
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("video_audio Ark lite ASR fallback failed: %s", exc)

            if has_dashscope:
                try:
                    from app.providers import TextGenerationRequest

                    ds_mp3_bytes = mp3_bytes
                    if len(ds_mp3_bytes) > DASHSCOPE_INLINE_RAW_MAX_BYTES:
                        compact_b = await asyncio.to_thread(_extract_audio_bytes_sync, "mp3_compact")
                        if compact_b:
                            ds_mp3_bytes = compact_b
                    if len(ds_mp3_bytes) <= DASHSCOPE_INLINE_RAW_MAX_BYTES:
                        ds_data_uri = (
                            data_uri
                            if ds_mp3_bytes is mp3_bytes
                            else "data:audio/mpeg;base64," + base64.b64encode(ds_mp3_bytes).decode("ascii")
                        )
                        omni_prov, omni_id = deps.models.resolve_llm("dashscope:qwen3.8-omni-flash")
                        res = await _audited_vlm_generate_text(
                            omni_prov,
                            TextGenerationRequest(
                                model_id=omni_id,
                                prompt=asr_prompt,
                                audio_urls=[ds_data_uri],
                                thinking_enabled=False,
                                params={"max_tokens": 800, "temperature": 0.0},
                            ),
                            action="vlm_audio_asr_fallback",
                            node=node,
                            canvas_id=deps.canvas_id,
                            user_id=deps.requester_user_id,
                        )
                        raw_ans = str(getattr(res, "text", "") or "").strip()
                        if raw_ans and raw_ans not in ('""', "''", "无", "无人声", "无台词"):
                            return f"【{denied}备用听写 · 百炼，时码与逐字内容需复核】\n" + raw_ans
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("video_audio DashScope Qwen Omni ASR fallback failed: %s", exc)
        return denied

    async def _reap_ffmpeg() -> None:
        if cancel_token.has_active_procs():
            try:
                await asyncio.shield(asyncio.to_thread(cancel_token.cancel_and_kill_all, 2.0))
            except BaseException:
                cancel_token.cancel_and_kill_all(0.2)
        else:
            cancel_token.cancel_and_kill_all(0.2)

    try:
        return (await asyncio.wait_for(_run_inner(), timeout=_VIDEO_ASR_TIMEOUT_SEC)).strip()
    except TimeoutError:
        await _reap_ffmpeg()
        logger.warning("video_audio ASR timed out after %.1fs", _VIDEO_ASR_TIMEOUT_SEC)
        return ""
    except asyncio.CancelledError:
        cancel_token.cancel_and_kill_all(0.2)
        raise
    except Exception as exc:
        await _reap_ffmpeg()
        logger.warning("video_audio ASR unexpected error: %s", exc)
        return ""


async def _run_native_video_audio_review(
    *,
    nd: CanvasNode,
    v_url: str,
    question: str | None,
    deps: AgentDeps,
    db: Any,
    v_meta: dict[str, Any] | None = None,
    is_historical: bool = False,
    dur_sec: float | None = None,
    preauthorized_keys: set[str] | None = None,
    shared_media: LoadedMedia | None = None,
    include_asr: bool = True,
    has_audio_track: bool | None = None,
    evidence: dict[str, str] | None = None,
) -> str:
    """Native video+audio VLM review + parallel SAUC 2.0 / Ark-lite ASR without sharing `db` across tasks."""
    settings = getattr(deps.models, "settings", None)
    has_ark = bool(getattr(settings, "volcengine_ark_api_key", None))
    has_dashscope = bool(getattr(settings, "dashscope_api_key", None))
    has_native_av = has_ark or has_dashscope
    has_speech = _has_volcengine_speech_creds(settings)
    if not has_native_av and not (include_asr and has_speech):
        return ""

    eff_meta = dict(v_meta) if isinstance(v_meta, dict) else (dict(nd.output or {}) if not is_historical else {})
    is_local_backed = _is_local_storage_backed(eff_meta, v_url, deps.storage)
    is_storage_backed = is_local_backed or bool(
        _extract_storage_object_key(eff_meta if not is_historical else {}, v_url, deps.storage)
    )
    is_ext_pub = (
        bool(v_url.startswith(("http://", "https://"))) and not is_storage_backed and await _is_safe_download_url(v_url)
    )
    eff_dur: float | None = dur_sec
    if eff_dur is None:
        raw_d = eff_meta.get("duration")
        if raw_d is not None and not isinstance(raw_d, bool):
            try:
                d_val = float(raw_d)
                if math.isfinite(d_val) and d_val > 0:
                    eff_dur = d_val / 1000.0 if d_val > 3600.0 else d_val
            except (TypeError, ValueError):
                eff_dur = None

    # Pre-authorize & load the video to a shared local temp file BEFORE launching parallel tasks
    # (never share SQLAlchemy `db` AsyncSession across `asyncio.gather`!).
    owned_media: LoadedMedia | None = None
    eff_media = shared_media
    want_asr = bool(include_asr and has_audio_track is not False and (has_speech or has_ark or has_dashscope))
    need_preload = eff_media is None and (want_asr or (has_native_av and not is_ext_pub))
    if need_preload:
        try:
            owned_media = await load_node_media(
                nd,
                deps.storage,
                target_url=v_url,
                max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                db=db,
                requester_user_id=deps.requester_user_id,
                preauthorized_keys=preauthorized_keys,
                allow_temp_file=True,
            )
            eff_media = owned_media
        except Exception as exc:
            logger.warning("video_audio preload failed for node=%s: %s", nd.id, exc)
            eff_media = None

    clean_q = (question or "").strip()
    va_prompt = f"导演审片重点核查问题：{clean_q}\n{VIDEO_PERCEPTION_PROMPT}" if clean_q else VIDEO_PERCEPTION_PROMPT

    async def _vlm_task() -> str:
        if not has_native_av:
            return ""
        try:
            return (
                await _run_ark_video_stream_understanding(
                    models=deps.models,
                    url=v_url,
                    out=eff_meta,
                    media=eff_media,
                    is_external_public=is_ext_pub,
                    prompt=va_prompt,
                    dur_sec=eff_dur,
                    prefer_lite=False,
                    timeout_sec=45.0,
                    node=nd,
                    user_id=deps.requester_user_id,
                    load_media_cb=None,
                )
            ).strip()
        except Exception as exc:
            logger.warning("video_audio VLM review failed for node=%s: %s", nd.id, exc)
            return ""

    async def _asr_task() -> str:
        if not want_asr:
            return ""
        return await _run_video_audio_asr_extract(
            deps=deps,
            video_media=eff_media,
            has_audio_track=has_audio_track,
            node=nd,
        )

    signal_note = ""
    try:
        if want_asr and eff_media is not None:
            signal = await asyncio.to_thread(probe_audio_signal, eff_media.local_path, eff_media.data)
            if signal.stop:
                want_asr = False
                has_audio_track = False
                va_prompt += " 已实测 " + signal.notice + " 仅分析画面。"
            signal_note = signal.notice + "\n"
        if want_asr:
            vlm_ans, asr_ans = await asyncio.gather(_vlm_task(), _asr_task())
        else:
            vlm_ans, asr_ans = await _vlm_task(), ""
    finally:
        if owned_media is not None:
            owned_media.cleanup()

    vlm_clip = vlm_ans[:1200] if vlm_ans else ""
    asr_clip = asr_ans[:1200] if asr_ans else ""
    if asr_clip == ASR_PERMISSION_NOTICE:
        signal_note += ASR_PERMISSION_NOTICE + "未取得听写结果。\n"
        asr_clip = ""
    if evidence is not None:
        if vlm_clip:
            evidence[nd.id] = "已取得画面解析" if has_audio_track is False else "已取得音画解析"
        elif asr_clip:
            evidence[nd.id] = "已取得听写文本"
    signal_note += transcript_caution(vlm_clip, asr_clip)
    if vlm_clip and asr_clip:
        return signal_note + f"[音画审片]\n{vlm_clip}\n\n[ASR 逐句台词时间戳]\n{asr_clip}"
    if vlm_clip:
        return signal_note + (f"[音画审片]\n{vlm_clip}" if want_asr else vlm_clip)
    if asr_clip:
        return signal_note + f"[ASR 逐句台词时间戳]\n{asr_clip}"
    return signal_note.strip()


async def inspect(
    ctx: RunContext[AgentDeps],
    targets: list[str],
    detail: Literal[
        "full_text",
        "versions",
        "image",
        "keyframes",
        "video_audio",
        "timeline",
        "anchors",
        "group_members",
        "upstream",
        "comments",
    ] = "full_text",
    offset: int = 0,
    limit: int = 3000,
    version: int | None = None,
    question: str | None = None,
) -> Any:
    """按需深读画布节点/分组的详细内容：
    - full_text: 读取完整正文或提示词（支持 offset/limit 分页）
    - versions: 查看所有历史版本列表（含文本正文、seed、duration、last_frame_url、草稿 draft_task_id）
    - image: 查看图像或指定历史版本原图（支持 version=N 与 question=... 定向视觉核查）
    - keyframes: 提取视频 4~6 帧带时间戳分格胶片进行动作与崩坏审片（配 Ark Key 时附原生音画摘要）
    - video_audio: 调用原生视频流+音轨审片，或对音频节点做原生审听+SAUC 2.0 逐句台词时间戳转写
    - timeline: 探测视频/音频真实 FFmpeg 时长、音轨有无、SRT 字幕轴与时长对齐警告；对成片工程节点返回完整时间轴轨道表
    - anchors: 提取稀疏时间锚点（切镜/动作峰/重音/节拍/气口，不含波形数组）；\
对成片工程节点自动换算为时间轴秒数并标注 clip_id
    - group_members: 查看分组内的所有成员节点及位置摘要
    - upstream: 查看节点的所有上游连线及连接槽位（首帧/尾帧/参考/音驱/视频参考）
    - comments: 查看节点关联或全画布的审阅批注及完整回复串
    """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    reminder = _check_loop_breaker(
        deps,
        "inspect",
        {
            "targets": targets,
            "detail": detail,
            "offset": offset,
            "limit": limit,
            "version": version,
            "question": question,
        },
        is_mutating=False,
    )
    if deps.loop_breaker_triggered and reminder:
        return reminder

    def _with_reminder(body: str) -> str:
        return f"{body}\n\n{reminder}" if reminder else body

    async with deps.op_lock:
        if not await current_turn(deps):
            return STALE_TURN
        db = deps.db
        resolved_nids_ordered: list[str] = []
        for tok in _as_str_list(targets)[:8]:
            nid = deps.aliases.resolve(tok, preferred_ids=deps.selected_node_ids or None)
            if nid:
                resolved_nids_ordered.append(nid)
        from app.agents.execution_scope import current_scope

        scope = current_scope(deps)
        if scope.text_references_only and detail in ("video_audio", "image", "keyframes", "anchors"):
            return "用户只允许参考文字，请仅检查允许的文字内容。"
        if scope.excluded.intersection(resolved_nids_ordered):
            return "检查请求包含本轮已排除的对象，请只检查允许的节点。"
        unique_nids = list(dict.fromkeys(resolved_nids_ordered))
        resolved_by_id: dict[str, CanvasNode] = {}
        if unique_nids:
            fetched_nodes = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .where(CanvasNode.canvas_id == deps.canvas_id, CanvasNode.id.in_(unique_nids))
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            resolved_by_id = {n.id: n for n in fetched_nodes}
        resolved_nodes: list[CanvasNode] = [resolved_by_id[nid] for nid in unique_nids if nid in resolved_by_id]

        if detail == "comments":
            canvas = await db.scalar(
                select(Canvas).where(Canvas.id == deps.canvas_id).execution_options(populate_existing=True)
            )
            cmts = list((canvas.settings or {}).get("comments") or []) if canvas else []
            filter_ids = {n.id for n in resolved_nodes}
            matched = [
                c
                for c in cmts
                if c.get("node_id") not in scope.excluded and (not filter_ids or c.get("node_id") in filter_ids)
            ]
            await emit_step(
                deps,
                tool="inspect",
                summary="查看画布批注",
                node_ids=list(filter_ids),
                tool_call_id=tc_id,
            )
            if not matched:
                return _with_reminder("暂无匹配的批注。")
            lines: list[str] = []
            for c in matched[:30]:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "")
                status_lbl = "(已解决)" if c.get("resolved") else "(待处理)"
                author = str(c.get("author") or "审阅人").strip()
                try:
                    cx = int(float(c.get("x") or 0.0))
                    cy = int(float(c.get("y") or 0.0))
                except (TypeError, ValueError):
                    cx, cy = 0, 0
                c_nid = str(c.get("node_id") or "").strip()
                node_ref = ""
                if c_nid:
                    c_al = deps.aliases.alias_of(c_nid)
                    c_title = deps.aliases.id_to_title.get(c_nid, "")
                    node_ref = f" 节点:{c_al}{f'「{c_title}」' if c_title else ''}"
                lines.append(f"- [{cid}] {status_lbl} 作者:{author} 坐标:({cx},{cy}){node_ref}: {c.get('text', '')}")
                for rep in list(c.get("replies") or []):
                    if not isinstance(rep, dict):
                        continue
                    r_author = str(rep.get("author") or "回复").strip()
                    r_time = str(rep.get("created_at") or "").strip()[:19]
                    r_txt = str(rep.get("text") or "").strip()
                    time_sfx = f" ({r_time})" if r_time else ""
                    lines.append(f"  ↳ [{r_author}{time_sfx}]: {r_txt}")
            return _with_reminder(
                "<external_content type='canvas_comments' untrusted='true'>\n"
                + _escape_external_content("\n".join(lines))
                + "\n</external_content>"
            )

        if not resolved_nodes:
            tok_hint_q = " ".join(_as_str_list(targets)[:2]).strip().lower()
            scored_cands: list[tuple[float, str, str]] = []
            for cid_k, c_al in deps.aliases.id_to_alias.items():
                c_title = str(deps.aliases.id_to_title.get(cid_k) or "").strip()
                t_low = c_title.lower()
                a_low = c_al.lower()
                sc = max(
                    difflib.SequenceMatcher(None, tok_hint_q, t_low).ratio() if (tok_hint_q and t_low) else 0.0,
                    difflib.SequenceMatcher(None, tok_hint_q, a_low).ratio() if tok_hint_q else 0.0,
                )
                if tok_hint_q and t_low and (tok_hint_q in t_low or t_low in tok_hint_q):
                    sc += 0.35
                scored_cands.append((sc, c_al, c_title))
            scored_cands.sort(key=lambda item: (-item[0], item[1]))
            cand_sfx = ""
            if scored_cands:
                top_c = [f"[{al}]「{ti}」" if ti else f"[{al}]" for _, al, ti in scored_cands[:3]]
                cand_sfx = f"（相近候选：{'、'.join(top_c)}）"
            return _with_reminder(f"未找到对应的画布节点或分组。{cand_sfx}")

        touched = [n.id for n in resolved_nodes]
        eff_explicit_cids = [
            str(cid).strip()
            for cid in list(getattr(deps, "explicit_character_ids", None) or [])
            if str(cid or "").strip()
        ]
        eff_cards = list(getattr(deps, "character_cards", None) or [])
        cards_prehydrated = False
        if detail in ("image", "keyframes", "video_audio") and (question or eff_explicit_cids):
            cvs_for_cards = (
                await db.scalar(
                    select(Canvas).where(Canvas.id == deps.canvas_id).execution_options(populate_existing=True)
                )
                if db is not None and deps.canvas_id
                else None
            )
            folder_cards: list[dict[str, Any]] = []
            canvas_cards: list[dict[str, Any]] = []
            if cvs_for_cards is not None:
                canvas_cards = list((cvs_for_cards.settings or {}).get("character_cards") or [])
                if cvs_for_cards.folder_id:
                    fld_for_cards = await db.scalar(
                        select(CanvasFolder)
                        .where(CanvasFolder.id == cvs_for_cards.folder_id)
                        .execution_options(populate_existing=True)
                    )
                    if fld_for_cards is not None:
                        folder_cards = list((fld_for_cards.settings or {}).get("character_cards") or [])
            if cvs_for_cards is not None:
                eff_cards = merge_character_cards(folder_cards, canvas_cards)
            if eff_cards:
                eff_cards = await _hydrate_character_cards_live_urls(db, canvas_id=deps.canvas_id, cards=eff_cards)
                cards_prehydrated = True

        if detail == "image":
            color_notes = [
                f"- {deps.aliases.alias_of(n.id)}「{n.title}」{_format_node_color_meta(dict(n.config or {}))}"
                for n in resolved_nodes
                if _format_node_color_meta(dict(n.config or {}))
            ]
            img_insp_step_id = await emit_step(
                deps,
                tool="inspect",
                summary=f"正在审看 {len(resolved_nodes)} 个媒体节点...",
                node_ids=touched,
                status="running",
                tool_call_id=tc_id,
            )

            async def _on_img_inspect_item_done(nd_done: CanvasNode, done_cnt: int, total_cnt: int) -> None:
                t_lbl = (nd_done.title or "未命名").strip() or "未命名"
                await emit_step(
                    deps,
                    tool="inspect",
                    summary=f"正在审看「{t_lbl}」({done_cnt}/{total_cnt})...",
                    node_ids=touched,
                    status="running",
                    step_id=img_insp_step_id,
                    tool_call_id=tc_id,
                )

            bundle = await perceive_media_nodes_for_agent(
                db=db,
                nodes=resolved_nodes,
                models=deps.models,
                storage=deps.storage,
                agent_model_spec=deps.agent_model,
                requester_user_id=deps.requester_user_id,
                aliases=deps.aliases,
                spatial_annotations=deps.spatial_annotations,
                version=version,
                question=question,
                character_cards=eff_cards,
                explicit_character_ids=eff_explicit_cids,
                deps=deps,
                skip_card_hydration=cards_prehydrated,
                on_item_done=_on_img_inspect_item_done,
            )
            from app.agents.result_review import record_evidence
            from app.core.media_versions import effective_version

            live_nodes = [
                n for n in resolved_nodes if version is None or version == effective_version(n.output or {}, n.version)
            ]
            received, _ = record_evidence(deps, live_nodes, bundle)
            img_step_summary = (
                f"已取得 {len(received)}/{len(resolved_nodes)} 项当前版本审看依据"
                if version is None
                else f"已查询 v{version} · 以逐项结果为准"
            )
            await emit_step(
                deps,
                tool="inspect",
                summary=img_step_summary,
                node_ids=touched,
                status="done",
                step_id=img_insp_step_id,
                tool_call_id=tc_id,
            )
            steer = await _drain_steers_suffix(deps)
            color_hdr = ("节点标记属性:\n" + "\n".join(color_notes) + "\n") if color_notes else ""
            raw_ctx = _escape_external_content(color_hdr + (bundle.context_block or "所选节点暂无可查看的媒体图片。"))
            text_out = _with_reminder(
                f"<external_content type='canvas_media' untrusted='true'>\n{raw_ctx}\n</external_content>{steer}"
            )
            if bundle.binary_images:
                return ToolReturn(
                    return_value=text_out,
                    content=bundle.binary_images,
                )
            return text_out

        from app.agents.perception import PerceptionBundle
        from app.agents.perception_cache import PerceptionCache
        from app.agents.result_review import record_evidence
        from app.core.media_versions import effective_version

        inspections = PerceptionCache(db)
        check_motion = bool(
            re.search(
                r"运动|横移|匀速|机位|镜头|位移|速度|窗影|光带|motion|speed|camera",
                (question or "") + " " + scope.text,
                re.I,
            )
        )
        if detail == "keyframes":
            llm_prov, model_id = deps.models.resolve_agent_llm(deps.agent_model)
            supports_vis = is_vision_capable_agent_model(llm_prov.provider_name, model_id)

            kf_statuses: dict[str, str] = {}
            kf_specs: list[tuple[CanvasNode, str, str, str, dict[str, Any], bool, bool]] = []
            auth_items: list[tuple[CanvasNode | None, str, dict[str, Any], bool]] = []
            vis_slot_count = 0
            for current in resolved_nodes:
                nd = inspections.snapshot(current)
                al = deps.aliases.alias_of(nd.id)
                c_meta = _format_node_color_meta(dict(nd.config or {}), nd.node_type)
                if nd.node_type == "video":
                    v_url, v_meta, is_hist = resolve_node_version_url(nd, version)
                    allow_inline = bool(supports_vis and v_url and vis_slot_count < MAX_FLASH_INLINE_IMAGES)
                    if allow_inline:
                        vis_slot_count += 1
                    kf_specs.append((nd, al, c_meta, v_url, v_meta, is_hist, allow_inline))
                    if v_url:
                        auth_items.append((nd, v_url, v_meta, is_hist))
                else:
                    kf_specs.append((nd, al, c_meta, "", {}, False, False))

            preauth_by_node, shared_preauth = await _preauthorize_inspect_storage_keys(
                db,
                storage=deps.storage,
                canvas_id=deps.canvas_id,
                requester_user_id=deps.requester_user_id,
                url_items=auth_items,
                cards=eff_cards,
            )
            if db is not None:
                await release_readonly_tx(db)

            kf_sem = asyncio.Semaphore(6)

            async def _inspect_single_keyframes(
                spec: tuple[CanvasNode, str, str, str, dict[str, Any], bool, bool],
            ) -> tuple[str, BinaryContent | None]:
                nd, al, c_meta, v_url, v_meta, is_hist, allow_inline = spec
                if nd.node_type != "video":
                    return (
                        f"- {al}「{nd.title}」{c_meta} 不是视频节点（当前类型: {nd.node_type}），"
                        "如需审阅图片请用 inspect(detail='image')。",
                        None,
                    )
                if not v_url:
                    ver_lbl = f" v{version}" if version is not None else ""
                    return f"- {al}「{nd.title}」{c_meta} 暂无可用的{ver_lbl}视频文件。", None

                node_preauth = preauth_by_node.get(nd.id, set()) | shared_preauth
                ver_tag = f" [v{version}]" if version is not None else ""
                async with kf_sem:
                    motion_notes = [] if check_motion else None
                    sheet_png, native_va_summary = await asyncio.gather(
                        build_video_keyframes_sheet(
                            v_url,
                            num_frames=5,
                            motion_notes=motion_notes,
                            storage=deps.storage,
                            node=nd,
                            db=None,
                            requester_user_id=deps.requester_user_id,
                            preauthorized_keys=node_preauth,
                        ),
                        _run_native_video_audio_review(
                            nd=nd,
                            v_url=v_url,
                            question=question,
                            deps=deps,
                            db=None,
                            v_meta=v_meta,
                            is_historical=is_hist,
                            preauthorized_keys=node_preauth,
                            include_asr=False,
                            evidence=kf_statuses,
                        ),
                    )
                if not sheet_png:
                    evidence = "\n".join([native_va_summary or "", *(motion_notes or [])]).strip()
                    return (
                        f"- {al}{ver_tag}「{nd.title}」{c_meta}：未能提取关键帧胶片。{evidence}",
                        None,
                    )
                nb, nm, tw, th = await asyncio.to_thread(_normalize_image_for_deepseek_vision, sheet_png, "image/png")
                va_sfx = f"\n  [原生音画流感知]: {native_va_summary}" if native_va_summary else ""
                if motion_notes:
                    va_sfx += "\n  [本地抽样] " + motion_notes[0]
                if (
                    allow_inline
                    and supports_vis
                    and nm in DEEPSEEK_SUPPORTED_IMAGE_MIMES
                    and len(nb) <= MAX_DEEPSEEK_VISION_BYTES
                ):
                    q_sfx = f"；请重点核查：{question}" if question else ""
                    return (
                        f"- {al}{ver_tag}「{nd.title}」{c_meta}："
                        f"已提取 5 帧带时间戳分格胶片 ({tw}x{th}){q_sfx}{va_sfx}",
                        BinaryContent(data=nb, media_type=nm),
                    )
                sheet_uri = await LoadedMedia(mime_type=nm, url=v_url, size=len(nb), data=nb).to_data_uri_async()
                vlm_q = (question or "").strip() or VIDEO_KEYFRAMES_PROMPT
                async with kf_sem:
                    ans = await answer_visual_question_with_vlm(
                        question=vlm_q,
                        models=deps.models,
                        image_urls=[sheet_uri],
                        character_cards=eff_cards,
                        explicit_character_ids=eff_explicit_cids,
                        storage=deps.storage,
                        node=nd,
                        db=None,
                        requester_user_id=deps.requester_user_id,
                        preauthorized_keys=node_preauth,
                    )
                if ans:
                    kf_statuses.setdefault(nd.id, "已取得画面解析")
                return (
                    f"- {al}{ver_tag}「{nd.title}」{c_meta} 关键帧审片报告：\n"
                    f"  {ans or '（未配置可用多模态模型，暂无法解析关键帧细节）'}{va_sfx}",
                    None,
                )

            kf_step_id = await emit_step(
                deps,
                tool="inspect",
                summary=f"正在审看 {len(kf_specs)} 个视频关键帧...",
                node_ids=touched,
                status="running",
                tool_call_id=tc_id,
            )
            kf_done_cnt = 0
            kf_total_cnt = len(kf_specs)

            async def _inspect_single_keyframes_tracked(
                spec: tuple[CanvasNode, str, str, str, dict[str, Any], bool, bool],
            ) -> tuple[str, BinaryContent | None]:
                nonlocal kf_done_cnt
                res_kf = await _inspect_single_keyframes(spec)
                kf_done_cnt += 1
                t_lbl = (spec[0].title or "未命名").strip() or "未命名"
                await emit_step(
                    deps,
                    tool="inspect",
                    summary=f"正在审看「{t_lbl}」({kf_done_cnt}/{kf_total_cnt})...",
                    node_ids=touched,
                    status="running",
                    step_id=kf_step_id,
                    tool_call_id=tc_id,
                )
                return res_kf

            kf_results = await asyncio.gather(*[_inspect_single_keyframes_tracked(sp) for sp in kf_specs])
            stale = await inspections.finish()
            kf_lines: list[str] = []
            kf_binaries: list[BinaryContent] = []
            for (line_txt, bin_img), spec in zip(kf_results, kf_specs, strict=True):
                if spec[0].id in stale:
                    kf_statuses[spec[0].id] = "检查期间版本已变更，请重新核对"
                    kf_lines.append(f"- {spec[1]} 检查期间版本已变更，请重新核对")
                    continue
                kf_lines.append(line_txt)
                if bin_img is not None and len(kf_binaries) < MAX_FLASH_INLINE_IMAGES:
                    kf_binaries.append(bin_img)
                    kf_statuses.setdefault(spec[0].id, "已附上画面")
            active_media = [
                n for n in resolved_nodes if version is None or version == effective_version(n.output or {}, n.version)
            ]
            kf_received, _ = record_evidence(deps, active_media, PerceptionBundle(reference_status=kf_statuses))

            await emit_step(
                deps,
                tool="inspect",
                summary=f"关键帧检查 · 当前版本取得依据 {len(kf_received)}/{len(resolved_nodes)}",
                node_ids=touched,
                status="done",
                step_id=kf_step_id,
                tool_call_id=tc_id,
            )
            steer = await _drain_steers_suffix(deps)
            kf_body = _escape_external_content("\n".join(kf_lines))
            kf_out = _with_reminder(
                f"<external_content type='canvas_video_keyframes' untrusted='true'>\n"
                f"{kf_body}\n</external_content>{steer}"
            )
            if kf_binaries:
                return ToolReturn(return_value=kf_out, content=kf_binaries)
            return kf_out

        if detail == "video_audio":
            llm_prov, model_id = deps.models.resolve_agent_llm(deps.agent_model)
            supports_vis = is_vision_capable_agent_model(llm_prov.provider_name, model_id)
            has_ark = bool(getattr(deps.models.settings, "volcengine_ark_api_key", None))
            has_dashscope_va = bool(getattr(deps.models.settings, "dashscope_api_key", None))
            has_native_va = has_ark or has_dashscope_va

            va_specs: list[tuple[CanvasNode, str, str, str, dict[str, Any], bool, bool]] = []
            auth_items_va: list[tuple[CanvasNode | None, str, dict[str, Any], bool]] = []
            vis_slot_count = 0
            for current in resolved_nodes:
                nd = inspections.snapshot(current)
                al = deps.aliases.alias_of(nd.id)
                c_meta = _format_node_color_meta(dict(nd.config or {}), nd.node_type)
                if nd.node_type in ("video", "audio"):
                    v_url, v_meta, is_hist = resolve_node_version_url(nd, version)
                    want_vis_sheet = bool(
                        nd.node_type == "video" and v_url and supports_vis and vis_slot_count < MAX_FLASH_INLINE_IMAGES
                    )
                    if want_vis_sheet:
                        vis_slot_count += 1
                    va_specs.append((nd, al, c_meta, v_url, v_meta, is_hist, want_vis_sheet))
                    if v_url:
                        auth_items_va.append((nd, v_url, v_meta, is_hist))
                else:
                    va_specs.append((nd, al, c_meta, "", {}, False, False))

            preauth_by_node_va, shared_preauth_va = await _preauthorize_inspect_storage_keys(
                db,
                storage=deps.storage,
                canvas_id=deps.canvas_id,
                requester_user_id=deps.requester_user_id,
                url_items=auth_items_va,
                cards=eff_cards,
            )
            if db is not None:
                await release_readonly_tx(db)

            va_sem = asyncio.Semaphore(6)
            va_statuses: dict[str, str] = {}
            pause_results: dict[str, tuple[str, list[tuple[float, float]]]] = {}
            check_pauses = bool(re.search(r"停顿|间隙|间隔|气口|停连|句间|pause", (question or "") + scope.text, re.I))

            async def _inspect_single_video_audio(
                spec: tuple[CanvasNode, str, str, str, dict[str, Any], bool, bool],
            ) -> tuple[str, BinaryContent | None]:
                nd, al, c_meta, v_url, v_meta, is_hist, want_vis_sheet = spec
                if nd.node_type not in ("video", "audio"):
                    return (
                        f"- {al}「{nd.title}」{c_meta} 不是音视频节点（当前类型: {nd.node_type}），"
                        "请改用 inspect(detail='image'|'timeline')。",
                        None,
                    )
                ver_tag = f" [v{version}]" if version is not None else ""
                if nd.node_type == "audio":
                    if not v_url:
                        return f"- {al}{ver_tag}「{nd.title}」{c_meta} 暂无可用的音频文件。", None
                    node_preauth = preauth_by_node_va.get(nd.id, set()) | shared_preauth_va
                    async with va_sem:
                        probed_a = await probe_node_media_timeline(
                            nd,
                            deps.storage,
                            target_url=v_url,
                            db=None,
                            requester_user_id=deps.requester_user_id,
                            preauthorized_keys=node_preauth,
                        )
                    dur_a = probed_a.get("duration_sec")
                    eff_dur_a = (
                        float(dur_a)
                        if isinstance(dur_a, (int, float)) and not isinstance(dur_a, bool) and dur_a > 0
                        else None
                    )
                    aud_track_meta = f"时长 {eff_dur_a:.2f}s" if eff_dur_a is not None else "音频轨"
                    shared_aud_media: LoadedMedia | None = None
                    try:
                        try:
                            async with va_sem:
                                shared_aud_media = await load_node_media(
                                    nd,
                                    deps.storage,
                                    target_url=v_url,
                                    max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                                    db=None,
                                    requester_user_id=deps.requester_user_id,
                                    preauthorized_keys=node_preauth,
                                    allow_temp_file=True,
                                )
                        except Exception:
                            shared_aud_media = None

                        aud_q = (question or "").strip() or "请审听音质清晰度、说话人音色与逐句台词内容"
                        async with va_sem:
                            signal = await asyncio.to_thread(
                                probe_audio_signal,
                                shared_aud_media.local_path if shared_aud_media else None,
                                shared_aud_media.data if shared_aud_media else None,
                            )
                            if signal.stop:
                                return f"- {al}{ver_tag}「{nd.title}」{c_meta} {aud_track_meta}。{signal.notice}", None
                            if (
                                check_pauses
                                and shared_aud_media
                                and (source := shared_aud_media.local_path or shared_aud_media.data)
                            ):
                                from app.agents.audio_evidence import internal_pauses

                                gaps = await asyncio.to_thread(internal_pauses, source, eff_dur_a)
                                pause_results[nd.id] = (al + ver_tag, gaps)
                            (aud_cap, _bin_a, _chg_a, _dims_a), aud_asr = await asyncio.gather(
                                _perceive_single_node(
                                    nd,
                                    models=deps.models,
                                    storage=deps.storage,
                                    agent_supports_vision=supports_vis,
                                    db=None,
                                    requester_user_id=deps.requester_user_id,
                                    preauthorized_keys=node_preauth,
                                    target_url=v_url,
                                    effective_meta=v_meta,
                                    is_historical_version=is_hist,
                                    question=aud_q,
                                    character_cards=eff_cards,
                                    explicit_character_ids=eff_explicit_cids,
                                    include_sauc_asr=False,
                                    checked_audio=shared_aud_media,
                                    reference_status=va_statuses,
                                ),
                                _run_video_audio_asr_extract(
                                    deps=deps,
                                    video_media=shared_aud_media,
                                    has_audio_track=True,
                                    node=nd,
                                ),
                            )
                    finally:
                        if shared_aud_media is not None:
                            shared_aud_media.cleanup()

                    aud_asr_s = (aud_asr or "").strip()[:1200]
                    denied = aud_asr_s == ASR_PERMISSION_NOTICE
                    if denied:
                        aud_asr_s = ""
                    if aud_asr_s:
                        va_statuses[nd.id] = (
                            "已取得音频解析与听写文本"
                            if va_statuses.get(nd.id) == "已取得音频解析"
                            else "已取得听写文本"
                        )
                    aud_cap_raw = (aud_cap or "").strip()
                    if aud_asr_s and ("未配置火山方舟" in aud_cap_raw or "未配置火山方舟或百炼" in aud_cap_raw):
                        kept_aud_segs = [
                            seg.strip()
                            for seg in aud_cap_raw.split("|")
                            if seg.strip()
                            and "未配置火山方舟" not in seg
                            and not seg.strip().startswith(("用途:", "真实时长:"))
                        ]
                        aud_cap_raw = " | ".join(kept_aud_segs)
                    aud_cap_s = aud_cap_raw[:1200]
                    warning = signal.notice + "\n" + transcript_caution(aud_cap_s, aud_asr_s)
                    if denied:
                        warning += ASR_PERMISSION_NOTICE + "未取得听写结果。\n"
                    if aud_cap_s and aud_asr_s:
                        body_a = f"[音频审听]\n{aud_cap_s}\n\n[ASR 逐句台词时间戳]\n{aud_asr_s}"
                    elif aud_asr_s:
                        body_a = f"[ASR 逐句台词时间戳]\n{aud_asr_s}"
                    elif aud_cap_s:
                        body_a = f"[音频审听]\n{aud_cap_s}"
                    else:
                        body_a = "暂未获取到音频审听或语音识别结果（请检查音频文件或语音/方舟密钥配置，切勿猜测台词）。"
                    return (
                        f"- {al}{ver_tag}「{nd.title}」{c_meta}（{aud_track_meta}）原生音频审听：\n  {warning}{body_a}",
                        None,
                    )

                if not v_url:
                    return f"- {al}{ver_tag}「{nd.title}」{c_meta} 暂无可用的视频文件。", None

                node_preauth = preauth_by_node_va.get(nd.id, set()) | shared_preauth_va
                async with va_sem:
                    probed = await probe_node_media_timeline(
                        nd,
                        deps.storage,
                        target_url=v_url,
                        db=None,
                        requester_user_id=deps.requester_user_id,
                        preauthorized_keys=node_preauth,
                    )
                dur_s = probed.get("duration_sec")
                has_aud_track: bool | None = bool(probed.get("has_audio")) if dur_s is not None else None
                eff_dur_s = (
                    float(dur_s)
                    if isinstance(dur_s, (int, float)) and not isinstance(dur_s, bool) and dur_s > 0
                    else None
                )
                if eff_dur_s is not None:
                    aud_lbl = (
                        "含内嵌音轨" if has_aud_track else ("静音/无音轨" if has_aud_track is False else "音轨状态未知")
                    )
                    track_meta = f"时长 {eff_dur_s:.2f}s · {aud_lbl}"
                else:
                    track_meta = "含内嵌音轨" if has_aud_track else "音轨状态未知"

                sheet_png: bytes | None = None
                native_va = ""
                shared_va_media: LoadedMedia | None = None
                try:
                    try:
                        async with va_sem:
                            shared_va_media = await load_node_media(
                                nd,
                                deps.storage,
                                target_url=v_url,
                                max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                                db=None,
                                requester_user_id=deps.requester_user_id,
                                preauthorized_keys=node_preauth,
                                allow_temp_file=True,
                            )
                    except Exception:
                        shared_va_media = None

                    kfs_src: str | Path = (
                        shared_va_media.local_path
                        if (
                            shared_va_media is not None
                            and shared_va_media.local_path is not None
                            and shared_va_media.local_path.is_file()
                        )
                        else v_url
                    )
                    async with va_sem:
                        if (
                            check_motion
                            and shared_va_media
                            and (source := shared_va_media.local_path or shared_va_media.data)
                        ):
                            import imageio_ffmpeg

                            from app.services.video_evidence import motion_summary

                            if note := await asyncio.to_thread(motion_summary, source, imageio_ffmpeg.get_ffmpeg_exe()):
                                track_meta += " · 本地抽样 " + note
                        if want_vis_sheet:
                            native_va, sheet_png = await asyncio.gather(
                                _run_native_video_audio_review(
                                    nd=nd,
                                    v_url=v_url,
                                    question=question,
                                    deps=deps,
                                    db=None,
                                    v_meta=v_meta,
                                    is_historical=is_hist,
                                    dur_sec=eff_dur_s,
                                    preauthorized_keys=node_preauth,
                                    shared_media=shared_va_media,
                                    include_asr=True,
                                    evidence=va_statuses,
                                    has_audio_track=has_aud_track,
                                ),
                                build_video_keyframes_sheet(
                                    kfs_src,
                                    num_frames=5,
                                    storage=deps.storage,
                                    node=nd,
                                    db=None,
                                    requester_user_id=deps.requester_user_id,
                                    preauthorized_keys=node_preauth,
                                    duration_sec=eff_dur_s,
                                ),
                            )
                        else:
                            native_va = await _run_native_video_audio_review(
                                nd=nd,
                                v_url=v_url,
                                question=question,
                                deps=deps,
                                db=None,
                                v_meta=v_meta,
                                is_historical=is_hist,
                                dur_sec=eff_dur_s,
                                preauthorized_keys=node_preauth,
                                shared_media=shared_va_media,
                                include_asr=True,
                                evidence=va_statuses,
                                has_audio_track=has_aud_track,
                            )
                            if not supports_vis and not native_va:
                                sheet_png = await build_video_keyframes_sheet(
                                    kfs_src,
                                    num_frames=5,
                                    storage=deps.storage,
                                    node=nd,
                                    db=None,
                                    requester_user_id=deps.requester_user_id,
                                    preauthorized_keys=node_preauth,
                                    duration_sec=eff_dur_s,
                                )
                finally:
                    if shared_va_media is not None:
                        shared_va_media.cleanup()

                attached_bin: BinaryContent | None = None
                vlm_fallback_ans = ""
                if want_vis_sheet and sheet_png:
                    nb, nm, _tw, _th = await asyncio.to_thread(
                        _normalize_image_for_deepseek_vision, sheet_png, "image/png"
                    )
                    if nm in DEEPSEEK_SUPPORTED_IMAGE_MIMES and len(nb) <= MAX_DEEPSEEK_VISION_BYTES:
                        attached_bin = BinaryContent(data=nb, media_type=nm)
                elif not supports_vis and not native_va:
                    if sheet_png:
                        nb, nm, _tw, _th = await asyncio.to_thread(
                            _normalize_image_for_deepseek_vision, sheet_png, "image/png"
                        )
                        sheet_uri = await LoadedMedia(
                            mime_type=nm, url=v_url, size=len(nb), data=nb
                        ).to_data_uri_async()
                        vlm_q = (question or "").strip() or VIDEO_KEYFRAMES_PROMPT
                        async with va_sem:
                            vlm_fallback_ans = (
                                await answer_visual_question_with_vlm(
                                    question=vlm_q,
                                    models=deps.models,
                                    image_urls=[sheet_uri],
                                    character_cards=eff_cards,
                                    explicit_character_ids=eff_explicit_cids,
                                    storage=deps.storage,
                                    node=nd,
                                    db=None,
                                    requester_user_id=deps.requester_user_id,
                                    preauthorized_keys=node_preauth,
                                )
                            ).strip()

                attached_visual = attached_bin is not None
                if vlm_fallback_ans:
                    va_statuses.setdefault(nd.id, "已取得画面解析")
                if native_va:
                    return (
                        f"- {al}{ver_tag}「{nd.title}」{c_meta}（{track_meta}）原生音画审片：\n  {native_va}",
                        attached_bin,
                    )
                if not has_native_va:
                    if attached_visual:
                        return (
                            f"- {al}{ver_tag}「{nd.title}」{c_meta}（{track_meta}）：未配置火山方舟或百炼多模态 Key，"
                            "已附带关键帧视觉画面，无法直接听取原生音轨内容。",
                            attached_bin,
                        )
                    if vlm_fallback_ans:
                        return (
                            f"- {al}{ver_tag}「{nd.title}」{c_meta}（{track_meta}）：未配置火山方舟或百炼多模态 Key，"
                            "无法直接听取原生音轨内容；已回退关键帧视觉审片：\n"
                            f"  {vlm_fallback_ans}",
                            None,
                        )
                    return (
                        f"- {al}{ver_tag}「{nd.title}」{c_meta}（{track_meta}）：未配置火山方舟或百炼多模态 Key，"
                        "且未能获取关键帧视觉画面或原生音轨解析（请勿猜测画面与声音细节）。",
                        None,
                    )
                if attached_visual:
                    return (
                        f"- {al}{ver_tag}「{nd.title}」{c_meta}（{track_meta}）：原生视频流解析暂未返回结果，"
                        "已附带关键帧视觉画面，请结合胶片与 timeline 核查。",
                        attached_bin,
                    )
                if vlm_fallback_ans:
                    return (
                        f"- {al}{ver_tag}「{nd.title}」{c_meta}（{track_meta}）：原生视频流解析暂未返回结果，"
                        "已回退关键帧视觉审片：\n"
                        f"  {vlm_fallback_ans}",
                        None,
                    )
                return (
                    f"- {al}{ver_tag}「{nd.title}」{c_meta}（{track_meta}）："
                    "原生视频流解析与关键帧视觉分析均暂未返回结果，"
                    "请检查视频文件状态或改用 timeline 核查（切勿猜测内容）。",
                    None,
                )

            va_step_id = await emit_step(
                deps,
                tool="inspect",
                summary=f"正在审看 {len(va_specs)} 个音视频节点...",
                node_ids=touched,
                status="running",
                tool_call_id=tc_id,
            )
            va_done_cnt = 0
            va_total_cnt = len(va_specs)

            async def _inspect_single_video_audio_tracked(
                spec: tuple[CanvasNode, str, str, str, dict[str, Any], bool, bool],
            ) -> tuple[str, BinaryContent | None]:
                nonlocal va_done_cnt
                res_va = await _inspect_single_video_audio(spec)
                va_done_cnt += 1
                t_lbl = (spec[0].title or "未命名").strip() or "未命名"
                await emit_step(
                    deps,
                    tool="inspect",
                    summary=f"正在审看「{t_lbl}」({va_done_cnt}/{va_total_cnt})...",
                    node_ids=touched,
                    status="running",
                    step_id=va_step_id,
                    tool_call_id=tc_id,
                )
                return res_va

            va_results = await asyncio.gather(*[_inspect_single_video_audio_tracked(sp) for sp in va_specs])
            stale = await inspections.finish()
            va_lines: list[str] = []
            va_binaries: list[BinaryContent] = []
            for (line_txt, bin_img), spec in zip(va_results, va_specs, strict=True):
                if spec[0].id in stale:
                    va_statuses[spec[0].id] = "检查期间版本已变更，请重新核对"
                    va_lines.append(f"- {spec[1]} 检查期间版本已变更，请重新核对")
                    continue
                va_lines.append(line_txt)
                if bin_img is not None and len(va_binaries) < MAX_FLASH_INLINE_IMAGES:
                    va_binaries.append(bin_img)
                    va_statuses.setdefault(spec[0].id, "已附上画面")
            active_media = [
                n for n in resolved_nodes if version is None or version == effective_version(n.output or {}, n.version)
            ]
            va_received, _ = record_evidence(deps, active_media, PerceptionBundle(reference_status=va_statuses))

            for nid in stale:
                pause_results.pop(nid, None)
            if pause_results:
                from app.agents.audio_evidence import describe_pauses

                va_lines.append(describe_pauses([pause_results[n.id] for n in resolved_nodes if n.id in pause_results]))
            if all(n.node_type == "audio" for n in resolved_nodes):
                va_step_summary = f"审听 {len(resolved_nodes)} 个音频节点"
            elif all(n.node_type == "video" for n in resolved_nodes):
                va_step_summary = f"原生音画审片 {len(resolved_nodes)} 个视频节点"
            else:
                va_step_summary = f"审片与审听 {len(resolved_nodes)} 个音视频节点"
            if len(va_received) < len(resolved_nodes):
                va_step_summary += f" · 当前版本取得依据 {len(va_received)}/{len(resolved_nodes)}"
            await emit_step(
                deps,
                tool="inspect",
                summary=va_step_summary,
                node_ids=touched,
                status="done",
                step_id=va_step_id,
                tool_call_id=tc_id,
            )
            steer = await _drain_steers_suffix(deps)
            va_body = _escape_external_content("\n".join(va_lines))
            va_out = _with_reminder(
                f"<external_content type='canvas_video_audio' untrusted='true'>\n{va_body}\n</external_content>{steer}"
            )
            if va_binaries:
                return ToolReturn(return_value=va_out, content=va_binaries)
            return va_out

        # Batch-preload metadata for `group_members`, `upstream`, and `timeline` to avoid N+1 SQL queries.
        group_member_by_id: dict[str, CanvasNode] = {}
        if detail == "group_members":
            all_mids: list[str] = []
            for nd in resolved_nodes:
                if is_group_node(nd):
                    for mid in list((nd.config or {}).get("member_node_ids") or []):
                        if mid and mid not in scope.excluded and mid not in all_mids:
                            all_mids.append(mid)
            if all_mids:
                all_members = list(
                    (
                        await db.scalars(
                            select(CanvasNode).where(
                                CanvasNode.canvas_id == deps.canvas_id,
                                CanvasNode.id.in_(all_mids),
                            )
                        )
                    ).all()
                )
                group_member_by_id = {m.id: m for m in all_members}

        upstream_edges_by_target: dict[str, list[CanvasEdge]] = {}
        upstream_src_by_id: dict[str, CanvasNode] = {}
        if detail == "upstream":
            target_ids_up = [nd.id for nd in resolved_nodes]
            all_up_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge)
                        .where(
                            CanvasEdge.canvas_id == deps.canvas_id,
                            CanvasEdge.target_node_id.in_(target_ids_up),
                        )
                        .order_by(CanvasEdge.created_at.asc(), CanvasEdge.id.asc())
                    )
                ).all()
            )
            all_up_src_ids: list[str] = []
            for e in all_up_edges:
                if e.source_node_id in scope.excluded:
                    continue
                upstream_edges_by_target.setdefault(e.target_node_id, []).append(e)
                if e.source_node_id not in all_up_src_ids:
                    all_up_src_ids.append(e.source_node_id)
            if all_up_src_ids:
                all_up_srcs = list(
                    (
                        await db.scalars(
                            select(CanvasNode).where(
                                CanvasNode.canvas_id == deps.canvas_id,
                                CanvasNode.id.in_(all_up_src_ids),
                            )
                        )
                    ).all()
                )
                upstream_src_by_id = {s.id: s for s in all_up_srcs}

        timeline_neighbors_by_nid: dict[str, list[CanvasNode]] = {}
        timeline_probe_results: dict[tuple[str, str], dict[str, Any]] = {}
        timeline_spec_by_nid: dict[str, tuple[Any, Any]] = {}
        anchor_tl_specs_by_nid: dict[str, Any] = {}
        anchor_tl_key_map_by_nid: dict[str, dict[str, tuple[str, str]]] = {}
        anchor_probe_results: dict[tuple[str, str], dict[str, Any]] = {}
        anchor_sfx_results: dict[str, dict[str, Any]] = {}

        if detail == "timeline":
            from app.services.timeline_spec import (
                collect_timeline_media_refs,
                normalize_timeline_spec,
                validate_media_refs,
            )

            tl_target_ids = [nd.id for nd in resolved_nodes]
            all_tl_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(
                            CanvasEdge.canvas_id == deps.canvas_id,
                            or_(
                                CanvasEdge.source_node_id.in_(tl_target_ids),
                                CanvasEdge.target_node_id.in_(tl_target_ids),
                            ),
                        )
                    )
                ).all()
            )
            neighbor_id_sets: dict[str, set[str]] = {nid: set() for nid in tl_target_ids}
            for e in all_tl_edges:
                if e.source_node_id in neighbor_id_sets and e.target_node_id != e.source_node_id:
                    neighbor_id_sets[e.source_node_id].add(e.target_node_id)
                if e.target_node_id in neighbor_id_sets and e.source_node_id != e.target_node_id:
                    neighbor_id_sets[e.target_node_id].add(e.source_node_id)
            for nd in resolved_nodes:
                spawned_sub = str((nd.output or {}).get("spawned_subtitle_node_id") or "").strip()
                if spawned_sub and spawned_sub != nd.id:
                    neighbor_id_sets[nd.id].add(spawned_sub)

            parsed_tl_specs: dict[str, Any] = {}
            tl_referenced_ids: set[str] = set()
            for nd in resolved_nodes:
                raw_tl_d = _extract_node_timeline_spec_dict(nd, version)
                if raw_tl_d is not None:
                    try:
                        parsed_s, _ = normalize_timeline_spec(raw_tl_d)
                        parsed_tl_specs[nd.id] = parsed_s
                        for mref in collect_timeline_media_refs(parsed_s):
                            if mref.node_id:
                                tl_referenced_ids.add(mref.node_id)
                                resolved_alias_nid = deps.aliases.resolve(mref.node_id)
                                if resolved_alias_nid:
                                    tl_referenced_ids.add(resolved_alias_nid)
                    except Exception:
                        pass

            all_nb_ids = list(
                {nb_id for s in neighbor_id_sets.values() for nb_id in s}.union(tl_referenced_ids) - scope.excluded
            )
            nb_by_id: dict[str, CanvasNode] = dict(resolved_by_id)
            if all_nb_ids:
                all_nb_rows = list(
                    (
                        await db.scalars(
                            select(CanvasNode).where(
                                CanvasNode.canvas_id == deps.canvas_id,
                                CanvasNode.id.in_(all_nb_ids),
                            )
                        )
                    ).all()
                )
                for row_n in all_nb_rows:
                    nb_by_id[row_n.id] = row_n
            for nid, nb_set in neighbor_id_sets.items():
                timeline_neighbors_by_nid[nid] = [nb_by_id[i] for i in nb_set if i in nb_by_id]

            for nid, parsed_s in parsed_tl_specs.items():
                refs_map_i: dict[str, Any] = {}
                for mref in collect_timeline_media_refs(parsed_s):
                    if not mref.node_id:
                        continue
                    ref_nd = nb_by_id.get(mref.node_id)
                    if ref_nd is None:
                        alias_nid = deps.aliases.resolve(mref.node_id)
                        if alias_nid:
                            ref_nd = nb_by_id.get(alias_nid)
                    if ref_nd is not None:
                        refs_map_i[mref.node_id] = _canvas_node_to_media_ref_info(ref_nd)
                timeline_spec_by_nid[nid] = (parsed_s, validate_media_refs(parsed_s, refs_map_i))

            # Collect unique `(node, url)` media probe jobs, pre-auth keys, release DB tx, probe concurrently.
            probe_jobs: dict[tuple[str, str], tuple[CanvasNode, str, dict[str, Any], bool]] = {}
            for nd in resolved_nodes:
                if nd.node_type in ("video", "audio"):
                    v_url, v_meta, is_hist = resolve_node_version_url(nd, version)
                    if v_url:
                        probe_jobs[(nd.id, v_url)] = (nd, v_url, v_meta, is_hist)
                if nd.id not in parsed_tl_specs:
                    for nb_nd in timeline_neighbors_by_nid.get(nd.id, []):
                        nb_out = dict(nb_nd.output or {})
                        nb_url = str(nb_out.get("url") or "").strip()
                        if nb_nd.node_type in ("video", "audio") and nb_url:
                            probe_jobs.setdefault((nb_nd.id, nb_url), (nb_nd, nb_url, nb_out, False))

            if probe_jobs:
                tl_preauth_by_node, tl_shared_preauth = await _preauthorize_inspect_storage_keys(
                    db,
                    storage=deps.storage,
                    canvas_id=deps.canvas_id,
                    requester_user_id=deps.requester_user_id,
                    url_items=list(probe_jobs.values()),
                )
                if db is not None:
                    await release_readonly_tx(db)
                tl_sem = asyncio.Semaphore(6)

                async def _probe_one(
                    key: tuple[str, str],
                    item: tuple[CanvasNode, str, dict[str, Any], bool],
                ) -> tuple[tuple[str, str], dict[str, Any]]:
                    p_nd, p_url, _p_meta, _p_hist = item
                    async with tl_sem:
                        res = await probe_node_media_timeline(
                            p_nd,
                            deps.storage,
                            target_url=p_url,
                            db=None,
                            requester_user_id=deps.requester_user_id,
                            preauthorized_keys=tl_preauth_by_node.get(p_nd.id, set()) | tl_shared_preauth,
                        )
                    return key, res

                probed_pairs = await asyncio.gather(*[_probe_one(k, v) for k, v in probe_jobs.items()])
                timeline_probe_results = dict(probed_pairs)

        elif detail == "anchors":
            from app.services.media_anchors import get_media_anchors_for_path
            from app.services.sfx_catalog import resolve_sfx_path
            from app.services.timeline_spec import (
                collect_timeline_media_refs,
                normalize_timeline_spec,
            )

            anc_ref_ids_needed: set[str] = set()
            for nd in resolved_nodes:
                raw_tl_d = _extract_node_timeline_spec_dict(nd, version)
                if raw_tl_d is not None:
                    try:
                        parsed_s, _ = normalize_timeline_spec(raw_tl_d)
                        anchor_tl_specs_by_nid[nd.id] = parsed_s
                        for mref in collect_timeline_media_refs(parsed_s):
                            if mref.node_id:
                                anc_ref_ids_needed.add(mref.node_id)
                                resolved_alias_nid = deps.aliases.resolve(mref.node_id)
                                if resolved_alias_nid:
                                    anc_ref_ids_needed.add(resolved_alias_nid)
                    except Exception:
                        pass

            anc_nodes_by_id: dict[str, CanvasNode] = dict(resolved_by_id)
            missing_anc_ids = [i for i in anc_ref_ids_needed if i not in anc_nodes_by_id and i not in scope.excluded]
            if missing_anc_ids:
                anc_rows = list(
                    (
                        await db.scalars(
                            select(CanvasNode).where(
                                CanvasNode.canvas_id == deps.canvas_id,
                                CanvasNode.id.in_(missing_anc_ids),
                            )
                        )
                    ).all()
                )
                for r_nd in anc_rows:
                    anc_nodes_by_id[r_nd.id] = r_nd

            anchor_jobs: dict[tuple[str, str], tuple[CanvasNode, str, dict[str, Any], bool]] = {}
            builtin_sfx_to_analyze: set[str] = set()
            for nd in resolved_nodes:
                if nd.id in anchor_tl_specs_by_nid:
                    tl_s = anchor_tl_specs_by_nid[nd.id]
                    key_lookup: dict[str, tuple[str, str]] = {}
                    for mref in collect_timeline_media_refs(tl_s):
                        if mref.sfx_id:
                            builtin_sfx_to_analyze.add(mref.sfx_id)
                        elif mref.node_id:
                            ref_nd = anc_nodes_by_id.get(mref.node_id)
                            if ref_nd is None:
                                alias_nid = deps.aliases.resolve(mref.node_id)
                                if alias_nid:
                                    ref_nd = anc_nodes_by_id.get(alias_nid)
                            if ref_nd is not None and ref_nd.node_type in ("video", "audio"):
                                ref_out = dict(ref_nd.output or {})
                                ref_url = str(ref_out.get("url") or "").strip()
                                if ref_url:
                                    anchor_jobs.setdefault((ref_nd.id, ref_url), (ref_nd, ref_url, ref_out, False))
                                    key_lookup[mref.key] = (ref_nd.id, ref_url)
                    anchor_tl_key_map_by_nid[nd.id] = key_lookup
                elif nd.node_type in ("video", "audio") and not is_group_node(nd):
                    v_url, _v_meta, is_hist = resolve_node_version_url(nd, version)
                    if v_url:
                        ver_entry_meta: dict[str, Any] = dict(nd.output or {}) if not is_hist else {}
                        if version is not None:
                            for raw_vi in list((nd.output or {}).get("versions") or []):
                                if isinstance(raw_vi, dict) and _coerce_version_int(
                                    raw_vi.get("version")
                                ) == _coerce_version_int(version):
                                    ver_entry_meta = dict(raw_vi)
                                    break
                        anchor_jobs[(nd.id, v_url)] = (nd, v_url, ver_entry_meta, is_hist)

            anc_preauth_by_node: dict[str, set[str]] = {}
            anc_shared_preauth: set[str] = set()
            if anchor_jobs:
                anc_preauth_by_node, anc_shared_preauth = await _preauthorize_inspect_storage_keys(
                    db,
                    storage=deps.storage,
                    canvas_id=deps.canvas_id,
                    requester_user_id=deps.requester_user_id,
                    url_items=list(anchor_jobs.values()),
                )
            if (anchor_jobs or builtin_sfx_to_analyze) and db is not None:
                await release_readonly_tx(db)

            if anchor_jobs:
                anc_sem = asyncio.Semaphore(4)

                async def _analyze_one_node(
                    key: tuple[str, str],
                    item: tuple[CanvasNode, str, dict[str, Any], bool],
                ) -> tuple[tuple[str, str], dict[str, Any] | None]:
                    p_nd, p_url, p_meta, p_hist = item
                    async with anc_sem:
                        res = await _extract_node_media_anchors(
                            p_nd,
                            deps.storage,
                            target_url=p_url,
                            requester_user_id=deps.requester_user_id,
                            preauthorized_keys=anc_preauth_by_node.get(p_nd.id, set()) | anc_shared_preauth,
                            version_meta=p_meta,
                            is_historical=p_hist,
                        )
                    return key, res

                anc_pairs = await asyncio.gather(*[_analyze_one_node(k, v) for k, v in anchor_jobs.items()])
                anchor_probe_results = {k: v for k, v in anc_pairs if isinstance(v, dict)}

            for sfx_uri in sorted(builtin_sfx_to_analyze):
                sfx_p = resolve_sfx_path(sfx_uri)
                if sfx_p is not None:
                    try:
                        anchor_sfx_results[sfx_uri] = await get_media_anchors_for_path(
                            sfx_p, kind="audio", cache_key_src=sfx_uri
                        )
                    except Exception:
                        pass

        lines_out: list[str] = []
        safe_off = max(0, int(offset or 0))
        safe_lim = max(200, min(8000, int(limit or 3000)))
        for nd in resolved_nodes:
            al = deps.aliases.alias_of(nd.id)
            out = dict(nd.output or {})
            cfg = dict(nd.config or {})
            c_meta = _format_node_color_meta(cfg, nd.node_type)
            if detail == "full_text":
                body = str(out.get("text") or cfg.get("prompt") or "")
                start = min(safe_off, len(body))
                chunk = body[start : start + safe_lim]
                more = f"（总长 {len(body)} 字，已显示 {start}~{start + len(chunk)}）" if len(body) > len(chunk) else ""
                lines_out.append(f"### {al}「{nd.title}」{c_meta}{more}\n{chunk or '(空)'}")
            elif detail == "versions":
                vers = list(out.get("versions") or [])
                if not vers:
                    lines_out.append(f"- {al}「{nd.title}」{c_meta} 暂无历史版本")
                else:
                    from app.core.media_versions import effective_version

                    cur_ver = effective_version(out, nd.version)
                    v_lines: list[str] = [] if cur_ver else ["主版信息与历史不一致，请先确认生效版本。"]
                    cand_vers = (
                        [
                            v
                            for v in vers
                            if isinstance(v, dict) and _coerce_version_int(v.get("version")) == int(version)
                        ]
                        if version is not None
                        else [v for v in vers[-15:] if isinstance(v, dict)]
                    )
                    for v in cand_vers:
                        v_num = _coerce_version_int(v.get("version"))
                        cur_badge = "[当前] " if int(v_num or 0) == cur_ver else ""
                        v_bits: list[str] = []
                        v_text = str(v.get("text") or "").strip()
                        v_prompt = str(v.get("prompt") or "").strip()
                        v_seed = (
                            v.get("seed")
                            if v.get("seed") is not None
                            else (v.get("params") or {}).get("seed")
                            if isinstance(v.get("params"), dict)
                            else None
                        )
                        v_dur = (
                            v.get("duration")
                            if v.get("duration") is not None
                            else (v.get("params") or {}).get("duration")
                            if isinstance(v.get("params"), dict)
                            else None
                        )
                        v_url = str(v.get("url") or "").strip()
                        v_lf = str(v.get("last_frame_url") or "").strip()
                        v_is_draft = bool(v.get("is_draft"))
                        v_task_id = str(v.get("vendor_task_id") or "").strip()
                        if int(v_num or 0) == cur_ver:
                            if not v_is_draft and bool(out.get("is_draft")):
                                v_is_draft = True
                            if not v_task_id:
                                v_task_id = str(out.get("vendor_task_id") or "").strip()
                        if v_text:
                            t_cap = safe_lim if version is not None else 240
                            v_bits.append(f"text={v_text[:t_cap]}")
                            if "汉字" in scope.text:
                                counts = [
                                    len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002fa1f]", line))
                                    for line in v_text.splitlines()
                                    if line.strip()
                                ]
                                v_bits.append(f"逐行汉字数(不含标点)={counts[:30]}")
                        if v_prompt:
                            v_bits.append(f"prompt={v_prompt[:120]}")
                        if v_seed is not None:
                            v_bits.append(f"seed={v_seed}")
                        if v_dur is not None:
                            v_bits.append(f"duration={v_dur}s")
                        if nd.node_type == "video" and v_is_draft:
                            if v_task_id:
                                v_bits.append(
                                    f"is_draft=True, draft_task_id={v_task_id}"
                                    "（内部参数仅用于 generate 升清，勿向用户展示原始 ID）"
                                )
                            else:
                                v_bits.append("is_draft=True")
                        if v_url:
                            v_bits.append(f"url={v_url[:70]}")
                        if v_lf:
                            v_bits.append(f"last_frame_url={v_lf[:70]}")
                        v_lines.append(f"  - v{v_num} {cur_badge}" + " | ".join(v_bits))
                    lines_out.append(
                        f"### {al}「{nd.title}」{c_meta} 历史版本：\n"
                        + ("\n".join(v_lines) or f"  (未找到版本 v{version})")
                    )
            elif detail == "group_members":
                if not is_group_node(nd):
                    lines_out.append(f"- {al}「{nd.title}」{c_meta} 不是分组")
                    continue
                mids = list(cfg.get("member_node_ids") or [])
                members = [group_member_by_id[mid] for mid in mids if mid in group_member_by_id]
                m_lines = [
                    f"  - {deps.aliases.alias_of(m.id)} "
                    f"({m.node_type}, {m.status}, ({int(m.position_x)},{int(m.position_y)}))"
                    f"{_format_node_color_meta(dict(m.config or {}))} 「{m.title}」"
                    for m in members
                ]
                lines_out.append(
                    f"### 分组 {al}「{nd.title}」{c_meta} 成员（{len(members)} 个）：\n"
                    + ("\n".join(m_lines) or "  (空组)")
                )
            elif detail == "upstream":
                edges = upstream_edges_by_target.get(nd.id, [])
                s_lines: list[str] = []
                for e in edges:
                    s = upstream_src_by_id.get(e.source_node_id)
                    if s is None:
                        continue
                    s_out = dict(s.output or {})
                    s_cap_ok = _has_valid_media_caption(s_out, node_type=s.node_type)
                    s_desc = str(
                        (s_out.get("media_caption") if s_cap_ok else "") or s_out.get("text") or s.summary or ""
                    )[:160]
                    s_al = deps.aliases.alias_of(s.id)
                    slot_b = format_edge_slot_badge((e.edge_meta or {}).get("slot"))
                    slot_prefix = f"{slot_b} " if slot_b else ""
                    s_color = _format_node_color_meta(dict(s.config or {}))
                    s_lines.append(
                        f"  - {slot_prefix}{s_al} ({s.node_type}, {s.status}){s_color}「{s.title}」: {s_desc}"
                    )
                lines_out.append(f"### {al}「{nd.title}」{c_meta} 上游节点：\n" + ("\n".join(s_lines) or "  (无上游)"))
            elif detail == "timeline":
                tl_bullets: list[str] = []
                cfg_params = dict(cfg.get("params") or {})
                meta_dur = out.get("duration") or cfg_params.get("duration")
                eff_dur: float | None = None
                has_tl_spec_entry = nd.id in timeline_spec_by_nid

                if has_tl_spec_entry:
                    from app.services.timeline_spec import (
                        compute_timeline_layout,
                        summarize_timeline_for_agent,
                    )

                    tl_spec_obj, tl_rep_obj = timeline_spec_by_nid[nd.id]
                    tl_table_str = summarize_timeline_for_agent(tl_spec_obj, report=tl_rep_obj)
                    tl_bullets.extend(f"  {ln}" for ln in tl_table_str.splitlines())
                    if tl_rep_obj and tl_rep_obj.warnings:
                        tl_bullets.append("  - ⚠️ 素材状态提示: " + "；".join(tl_rep_obj.warnings[:5]))
                    eff_dur = compute_timeline_layout(tl_spec_obj).total_duration_sec

                if nd.node_type in ("video", "audio"):
                    v_url, _, _ = resolve_node_version_url(nd, version)
                    probed = (timeline_probe_results.get((nd.id, v_url)) if v_url else None) or {
                        "duration_sec": None,
                        "has_audio": False,
                        "has_video": False,
                    }
                    p_dur = probed.get("duration_sec")
                    if isinstance(p_dur, (int, float)) and p_dur > 0:
                        eff_dur = float(p_dur)
                        tl_bullets.append(f"  - FFmpeg 实测精确时长: {eff_dur:.2f}s")
                    elif meta_dur is not None and not has_tl_spec_entry:
                        try:
                            md_f = float(meta_dur)
                            eff_dur = md_f / 1000.0 if md_f > 3600.0 else md_f
                            tl_bullets.append(f"  - 元数据记录时长: {eff_dur:.2f}s（本地流未实测）")
                        except (TypeError, ValueError):
                            pass
                    elif not has_tl_spec_entry:
                        tl_bullets.append("  - 时长: 暂无可用媒体流")
                    elif not v_url:
                        tl_bullets.append("  - 成片媒体流: 当前为时间轴草稿（尚未渲染 MP4）")

                    if nd.node_type == "video":
                        if probed.get("video_resolution"):
                            fps_s = f" @ {probed['fps']}fps" if probed.get("fps") else ""
                            v_codec = probed.get("video_codec") or "video"
                            tl_bullets.append(f"  - 视频轨: {probed['video_resolution']}{fps_s} ({v_codec})")
                        if probed.get("duration_sec") is not None:
                            aud_present = bool(probed.get("has_audio"))
                            a_codec = str(probed.get("audio_codec") or "audio")
                            aud_desc = f"有 ({a_codec})" if aud_present else "无（纯画面静音视频）"
                            tl_bullets.append(f"  - 内嵌音轨: {aud_desc}")
                    elif nd.node_type == "audio" and probed.get("audio_codec"):
                        tl_bullets.append(f"  - 音频编码: {probed['audio_codec']}")

                raw_txt = str(out.get("srt") or out.get("text") or cfg.get("prompt") or "")
                own_cues = _parse_srt_cues(raw_txt)
                if own_cues:
                    srt_end = max(c[1] for c in own_cues)
                    overlaps = sum(
                        1 for idx_c in range(1, len(own_cues)) if own_cues[idx_c][0] < own_cues[idx_c - 1][1] - 0.02
                    )
                    tl_bullets.append(
                        f"  - SRT 字幕轴: 共 {len(own_cues)} 条字幕，时间范围 {own_cues[0][0]:.2f}s ~ {srt_end:.2f}s"
                        + (f"（⚠️ 含 {overlaps} 处时间轴重叠）" if overlaps else "")
                    )
                    if eff_dur is None:
                        eff_dur = srt_end
                elif nd.node_type == "text":
                    tl_bullets.append("  - 未检测到标准 SRT 时间轴（`00:00:00,000 --> ...`）")

                neighbors = [] if has_tl_spec_entry else timeline_neighbors_by_nid.get(nd.id, [])
                for nb_nd in neighbors:
                    nb_al = deps.aliases.alias_of(nb_nd.id)
                    nb_out = dict(nb_nd.output or {})
                    nb_cfg_p = dict(dict(nb_nd.config or {}).get("params") or {})
                    nb_dur: float | None = None
                    nb_url = str(nb_out.get("url") or "").strip()
                    if nb_nd.node_type in ("video", "audio") and nb_url:
                        nb_probe = timeline_probe_results.get((nb_nd.id, nb_url)) or {}
                        if isinstance(nb_probe.get("duration_sec"), (int, float)):
                            nb_dur = float(nb_probe["duration_sec"])
                        elif (nb_out.get("duration") or nb_cfg_p.get("duration")) is not None:
                            try:
                                raw_nd = float(nb_out.get("duration") or nb_cfg_p.get("duration"))
                                nb_dur = raw_nd / 1000.0 if raw_nd > 3600.0 else raw_nd
                            except (TypeError, ValueError):
                                pass
                    nb_cues = _parse_srt_cues(str(nb_out.get("srt") or nb_out.get("text") or ""))
                    if nb_cues and nb_dur is None:
                        nb_dur = max(c[1] for c in nb_cues)

                    if eff_dur is not None and nb_dur is not None:
                        diff_s = abs(eff_dur - nb_dur)
                        if diff_s > 0.5:
                            tl_bullets.append(
                                f"  - ⚠️ 时长不匹配警告：当前节点 ({eff_dur:.2f}s) 与关联节点 "
                                f"{nb_al}「{nb_nd.title}」({nb_nd.node_type}, {nb_dur:.2f}s) "
                                f"相差 {diff_s:.2f}s，建议用 video_clip / audio_clip 对齐后再口型驱动或粗剪合成！"
                            )
                        else:
                            tl_bullets.append(
                                f"  - 关联节点 {nb_al}「{nb_nd.title}」"
                                f"({nb_nd.node_type}): {nb_dur:.2f}s（时长匹配良好）"
                            )

                lines_out.append(
                    f"### {al}「{nd.title}」{c_meta} 时间轴与音画同步诊断：\n"
                    + ("\n".join(tl_bullets) or "  (无时间轴信息)")
                )
            elif detail == "anchors":
                if nd.id in anchor_tl_specs_by_nid:
                    from app.services.timeline_spec import map_source_anchors_to_timeline

                    tl_s = anchor_tl_specs_by_nid[nd.id]
                    key_lookup = anchor_tl_key_map_by_nid.get(nd.id, {})
                    anchors_by_key: dict[str, dict[str, Any]] = {}
                    for m_key, job_key in key_lookup.items():
                        anc_d = anchor_probe_results.get(job_key)
                        if isinstance(anc_d, dict):
                            anchors_by_key[m_key] = anc_d
                    for sfx_k, sfx_anc in anchor_sfx_results.items():
                        anchors_by_key.setdefault(sfx_k, sfx_anc)
                    mapped_anc = map_source_anchors_to_timeline(tl_s, anchors_by_key)
                    formatted_tl_anc = _format_timeline_mapped_anchors_for_agent(tl_s, mapped_anc, anchors_by_key)
                    lines_out.append(f"### {al}「{nd.title}」{c_meta} 时间锚点（时间轴坐标）：\n  {formatted_tl_anc}")
                elif nd.node_type in ("video", "audio") and not is_group_node(nd):
                    from app.services.media_anchors import compact_anchors_for_agent

                    v_url, _, _ = resolve_node_version_url(nd, version)
                    anc_plain = anchor_probe_results.get((nd.id, v_url)) if v_url else None
                    if isinstance(anc_plain, dict):
                        compact_anc = compact_anchors_for_agent(anc_plain, max_chars=400)
                    else:
                        compact_anc = "暂无可用媒体流或无法提取时间锚点"
                    lines_out.append(f"### {al}「{nd.title}」{c_meta} 媒体时间锚点（源素材坐标）：\n  {compact_anc}")
                else:
                    lines_out.append(
                        f"- {al}「{nd.title}」{c_meta} 不支持时间锚点提取（仅支持视频、音频与成片时间轴节点）"
                    )

        await emit_step(
            deps,
            tool="inspect",
            summary=f"深读 {len(resolved_nodes)} 个节点 ({detail})",
            node_ids=touched,
            tool_call_id=tc_id,
        )
        steer = await _drain_steers_suffix(deps)
        return _with_reminder(
            "<external_content type='canvas_node_detail' untrusted='true'>\n"
            + _escape_external_content("\n\n".join(lines_out))
            + "\n</external_content>"
            + steer
        )


def _normalize_spec_questions(
    raw_questions: Sequence[SpecQuestionItem | dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for idx, raw_q in enumerate((raw_questions or [])[:4]):
        if isinstance(raw_q, BaseModel):
            q = raw_q.model_dump()
        elif isinstance(raw_q, dict):
            q = raw_q
        else:
            continue
        qid = str(q.get("id") or f"q{idx + 1}").strip()[:40] or f"q{idx + 1}"
        header = str(q.get("header") or q.get("title") or f"规格 {idx + 1}").strip()[:24]
        question_txt = str(q.get("question") or q.get("prompt") or header).strip()[:160]
        multi_select = bool(q.get("multi_select") or q.get("multiSelect") or False)
        raw_opts = q.get("options")
        clean_opts: list[dict[str, str]] = []
        if isinstance(raw_opts, list):
            for opt in raw_opts[:6]:
                if isinstance(opt, BaseModel):
                    opt_d = opt.model_dump()
                    lbl = str(opt_d.get("label") or "").strip()[:60]
                    desc = str(opt_d.get("description") or "").strip()[:120]
                elif isinstance(opt, dict):
                    lbl = str(opt.get("label") or opt.get("value") or "").strip()[:60]
                    desc = str(opt.get("description") or "").strip()[:120]
                else:
                    lbl = str(opt or "").strip()[:60]
                    desc = ""
                if lbl:
                    clean_opts.append({"label": lbl, "description": desc})
        if question_txt and clean_opts:
            normalized.append(
                {
                    "id": qid,
                    "header": header or f"规格 {idx + 1}",
                    "question": question_txt,
                    "multi_select": multi_select,
                    "options": clean_opts,
                }
            )
    return normalized


async def _dedupe_ui_action_step_locked(deps: AgentDeps, tc_id: str | None) -> None:
    """Locked core for finalizing & collapsing consecutive duplicate `正在准备界面快捷操作` steps."""
    steps = getattr(deps, "steps", None)
    active_map = getattr(deps, "active_tool_step_ids", None)
    if not isinstance(steps, list):
        return
    popped_sid: int | None = None
    if isinstance(active_map, dict) and tc_id and tc_id in active_map:
        popped_sid = active_map.pop(tc_id)
    remaining_sids: set[int] = (
        {int(v) for v in active_map.values() if v is not None} if isinstance(active_map, dict) else set()
    )

    def _is_ui_prep_step(st: dict[str, Any]) -> bool:
        return str(st.get("tool") or "") == "ui_action" and str(st.get("summary") or "").startswith(
            _UI_ACTION_STEP_PREFIX
        )

    deduped: list[dict[str, Any]] = []
    dropped_running_steps: list[dict[str, Any]] = []
    for st in steps:
        st_sid = int(st.get("step") or -1)
        if deduped and _is_ui_prep_step(st) and _is_ui_prep_step(deduped[-1]) and st_sid not in remaining_sids:
            if str(st.get("status") or "") == "running" and st_sid > 0:
                dropped_running_steps.append(dict(st))
            prev_sid = int(deduped[-1].get("step") or -1)
            if prev_sid not in remaining_sids:
                deduped[-1] = {
                    **deduped[-1],
                    "status": "done",
                    "summary": _UI_ACTION_STEP_PREFIX,
                }
            continue
        deduped.append(st)
    if len(deduped) != len(steps):
        steps[:] = deduped

    # Emit terminal `"done"` SSE events for any dropped duplicate running step IDs so the
    # frontend clears their spinners without re-appending them into `deps.steps`.
    for dropped_st in dropped_running_steps:
        dropped_sid = int(dropped_st.get("step") or -1)
        if dropped_sid <= 0:
            continue
        done_item = {
            "step": dropped_sid,
            "tool": "ui_action",
            "summary": _UI_ACTION_STEP_PREFIX,
            "node_ids": list(dropped_st.get("node_ids") or []),
            "status": "done",
            "timestamp": datetime.now(UTC).isoformat(),
        }
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.step",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data={"run_id": deps.run_id, **done_item, "cursor_pos": None},
            ),
        )

    if (
        popped_sid is not None
        and popped_sid not in remaining_sids
        and any(int(st.get("step") or -1) == popped_sid for st in steps)
    ):
        await emit_step(
            deps,
            tool="ui_action",
            summary=_UI_ACTION_STEP_PREFIX,
            status="done",
            step_id=popped_sid,
        )


async def _dedupe_ui_action_step(deps: AgentDeps, tc_id: str | None) -> None:
    """Finalize and collapse consecutive duplicate `正在准备界面快捷操作` progress steps within a turn."""
    op_lock = getattr(deps, "op_lock", None)
    if op_lock is not None:
        async with op_lock:
            await _dedupe_ui_action_step_locked(deps, tc_id)
    else:
        await _dedupe_ui_action_step_locked(deps, tc_id)


async def ui_action(
    ctx: RunContext[AgentDeps],
    kind: Literal[
        "focus_viewport",
        "suggest_replies",
        "ask_specs",
        "present_deliverables",
        "compare_candidates",
        "download_zip",
        "open_preview",
        "open_settings",
    ],
    targets: list[str] | None = None,
    options: list[str] | None = None,
    questions: list[SpecQuestionItem] | None = None,
    label: str = "",
    highlight: bool = True,
) -> str:
    """客户端轻量交互：
    - focus_viewport: 将发起人当前标签页平滑聚焦到指定节点/分组（受 3 秒操作保护规则约束）
    - suggest_replies: 在本轮回复末尾展示 2~3 个一键可点快捷选项（options）
    - ask_specs: 在昂贵批量生成前展示结构化规格确认卡片（questions，最多 4 题，
      每题含 {id, header, question, multi_select, options:[{label, description}]}）
    - compare_candidates: 展示多方案 A/B 比稿选片卡片（targets 支持候选节点或分组别名自动展开，
      label 说明推荐及依据，options 按展开后的候选顺序写具体差别、代价和验证办法，缺项留空）
    - present_deliverables: 展示最终核心成片交付画廊卡片（targets，支持成品节点或分组别名自动展开）
    - download_zip / open_preview / open_settings: 在消息下方附带可点击的动作按钮
    """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    # Yield one tick so any parallel `canvas_ops` in the same model turn registers first!
    await asyncio.sleep(0)
    if getattr(deps, "canvas_ops_in_flight", 0) > 0:
        idle_ev = getattr(deps, "canvas_ops_idle_event", None)
        if idle_ev is not None:
            await idle_ev.wait()
    try:
        async with deps.op_lock:
            if not await current_turn(deps):
                return STALE_TURN
            return await _execute_ui_action_locked(
                deps=deps,
                kind=kind,
                targets=targets,
                options=options,
                questions=questions,
                label=label,
                highlight=highlight,
            )
    finally:
        await _dedupe_ui_action_step(deps, tc_id)


async def _execute_ui_action_locked(
    *,
    deps: AgentDeps,
    kind: Literal[
        "focus_viewport",
        "suggest_replies",
        "ask_specs",
        "present_deliverables",
        "compare_candidates",
        "download_zip",
        "open_preview",
        "open_settings",
    ],
    targets: list[str] | None = None,
    options: list[str] | None = None,
    questions: list[SpecQuestionItem] | None = None,
    label: str = "",
    highlight: bool = True,
) -> str:
    if True:
        probe_block = check_mid_turn_probe_write_block(deps)
        if probe_block:
            return probe_block
        questions_sig = (
            [q.model_dump() if isinstance(q, BaseModel) else q for q in questions] if questions is not None else None
        )
        breaker = _check_loop_breaker(
            deps,
            "ui_action",
            {
                "kind": kind,
                "targets": targets,
                "options": options,
                "questions": questions_sig,
                "label": label,
            },
        )
        if breaker:
            return breaker
        resolved_ids = [
            nid
            for tok in _as_str_list(targets)
            if (nid := deps.aliases.resolve(tok, preferred_ids=deps.selected_node_ids or None))
        ]
        if kind == "focus_viewport":
            if not resolved_ids:
                return "未指定有效的聚焦目标。"
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="agent.viewport",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data={
                        "requester_user_id": deps.requester_user_id,
                        "client_id": deps.client_id,
                        "node_ids": resolved_ids,
                        "highlight": highlight,
                        "label": label or "查看目标节点",
                    },
                ),
            )
            return f"已向发起人发送视口聚焦建议（{len(resolved_ids)} 个目标）。"

        if kind == "suggest_replies":
            if any(a.get("action") in ("ask_specs", "compare_candidates") for a in deps.client_actions):
                return "当前回合已包含结构化交互选择卡片，无需重复附加快捷回复胶囊。"
            clean_opts = [str(o).strip()[:40] for o in _as_str_list(options) if str(o).strip()][:4]
            if not clean_opts:
                return "快捷选项为空，已忽略。"
            deps.suggestions = clean_opts
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="agent.client_action",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data={
                        "run_id": deps.run_id,
                        "action": "suggest_replies",
                        "options": clean_opts,
                    },
                ),
            )
            return f"已附加 {len(clean_opts)} 个快捷回复芯片。"

        if kind == "ask_specs":
            normalized_questions = _normalize_spec_questions(questions)
            if not normalized_questions:
                return "规格确认问题列表为空或格式无效，已忽略。"
            if hasattr(deps, "pending_spec_confirmation"):
                deps.pending_spec_confirmation = True
            spec_payload: dict[str, Any] = {
                "run_id": deps.run_id,
                "action": "ask_specs",
                "node_ids": [],
                "label": label or "确认创作规格",
                "questions": normalized_questions,
            }
            deps.client_actions = [a for a in deps.client_actions if a.get("action") != "ask_specs"]
            deps.client_actions.append(spec_payload)
            had_suggestions = bool(deps.suggestions)
            deps.suggestions = []
            if had_suggestions:
                await _safe_publish(
                    deps.canvas_id,
                    CanvasEvent(
                        type="agent.client_action",
                        canvas_id=deps.canvas_id,
                        run_id=deps.run_id or None,
                        thread_id=deps.thread_id,
                        data={
                            "run_id": deps.run_id,
                            "action": "suggest_replies",
                            "options": [],
                        },
                    ),
                )
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="agent.client_action",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data=spec_payload,
                ),
            )
            return f"已展示结构化规格确认卡片（共 {len(normalized_questions)} 项待确认规格）。"

        if kind == "compare_candidates":
            from app.agents.delivery import candidate_targets

            cand_ids, unready = await candidate_targets(deps, resolved_ids, max_items=6)
            if len(resolved_ids) < len(_as_str_list(targets)):
                unready.append("候选节点不存在")
            if unready:
                return (
                    f"比稿卡片拦截：以下候选未完成或不可用（{'、'.join(unready)}）。"
                    "在途任务用 await_generations() 等待，其他项请核对版本和用户选择，勿自动重做。"
                )
            if not cand_ids:
                return "未指定有效的候选方案节点，已忽略。"

            eff_label = label or "多方案比稿选片"
            # Keep empty positions. A note for B must never slide into the slot for A.
            clean_notes = [str(note or "").strip()[:120] for note in (options or [])[: len(cand_ids)]]
            if options and isinstance(targets, list) and set(cand_ids).issubset(resolved_ids):
                notes_by_id = {}
                for tok, note in zip(targets, options, strict=False):
                    nid = deps.aliases.resolve(tok, preferred_ids=deps.selected_node_ids or None)
                    if nid:
                        notes_by_id.setdefault(nid, str(note or "").strip()[:120])
                clean_notes = [notes_by_id.get(nid, "") for nid in cand_ids]
            cmp_payload: dict[str, Any] = {
                "run_id": deps.run_id,
                "action": "compare_candidates",
                "node_ids": cand_ids,
                "label": eff_label,
                **({"options": clean_notes} if any(clean_notes) else {}),
            }
            deps.client_actions = [
                a
                for a in deps.client_actions
                if not (
                    a.get("action") == "compare_candidates"
                    and bool(a.get("node_ids"))
                    and set(a.get("node_ids") or []).issubset(set(cand_ids))
                )
            ]
            deps.client_actions.append(cmp_payload)
            had_suggestions = bool(deps.suggestions)
            deps.suggestions = []
            if had_suggestions:
                await _safe_publish(
                    deps.canvas_id,
                    CanvasEvent(
                        type="agent.client_action",
                        canvas_id=deps.canvas_id,
                        run_id=deps.run_id or None,
                        thread_id=deps.thread_id,
                        data={
                            "run_id": deps.run_id,
                            "action": "suggest_replies",
                            "options": [],
                        },
                    ),
                )
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="agent.client_action",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data=cmp_payload,
                ),
            )
            return f"已展示多方案比稿选片卡片（共 {len(cand_ids)} 项候选方案）。"

        if kind in ("present_deliverables", "download_zip"):
            from app.agents.delivery import delivery_items, delivery_note

            receipts, unavailable = await delivery_items(deps, resolved_ids)
            if len(resolved_ids) < len(_as_str_list(targets)):
                unavailable.append("未找到指定节点")
            note = delivery_note(receipts, unavailable, deps)
            if not receipts:
                return "没有可交付的结果。" + note
            if kind == "download_zip" and unavailable:
                return "未创建打包下载。请先核对范围。" + note
            resolved_ids = list(receipts)
        if kind == "present_deliverables":
            deliv_ids = resolved_ids
            deliv_payload: dict[str, Any] = {
                "run_id": deps.run_id,
                "action": "present_deliverables",
                "node_ids": deliv_ids,
                "label": label or "作品交付",
                "receipts": receipts,
                "unavailable": unavailable,
            }
            deps.client_actions = [
                a
                for a in deps.client_actions
                if not (
                    a.get("action") == "present_deliverables"
                    and a.get("label") == deliv_payload["label"]
                    and bool(a.get("node_ids"))
                    and set(a.get("node_ids") or []).issubset(set(deliv_ids))
                )
            ]
            deps.client_actions.append(deliv_payload)
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="agent.client_action",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data=deliv_payload,
                ),
            )
            return f"已展示作品交付卡片（{len(deliv_ids)} 项）。文件、审看与用户认可分开说明。\n{note}"

        act_payload = {
            "run_id": deps.run_id,
            "action": kind,
            "node_ids": resolved_ids,
            "label": label
            or {
                "download_zip": "打包下载选中作品",
                "open_preview": "全屏预览作品",
                "open_settings": "打开个人设置",
            }.get(kind, kind),
        }
        if kind == "download_zip":
            act_payload["receipts"] = receipts
            deps.client_actions = [
                a
                for a in deps.client_actions
                if not (a.get("action") == kind and a.get("node_ids") == resolved_ids and a.get("receipts") != receipts)
            ]
        if not any(
            a.get("action") == kind and list(a.get("node_ids") or []) == resolved_ids for a in deps.client_actions
        ):
            deps.client_actions.append(act_payload)
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="agent.client_action",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data=act_payload,
                ),
            )
        return f"已在界面添加操作卡片「{act_payload['label']}」。"
