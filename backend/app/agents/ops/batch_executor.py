"""Three-stage lock-free media pre-staging + single-transaction atomic batch executor for Canvas Agent ops."""

from __future__ import annotations

import asyncio
import copy
import difflib
import heapq
import inspect as py_inspect
import io
import math
import mimetypes
import re
import subprocess
import sys
import tempfile
from collections import defaultdict, deque
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg
from PIL import Image
from sqlalchemy import String, and_, cast, or_, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry, is_group_node
from app.agents.character_cards import (
    match_character_cards_in_prompt,
    strip_dangling_voice_clone_model_spec,
)
from app.agents.deps import AgentDeps
from app.agents.ops.changeset import new_changeset_entry_id
from app.agents.ops.connection_validator import validate_agent_connection
from app.agents.ops.library_handlers import (
    HITL_PENDING_DELETE_GUARDRAIL,
    _authorize_media_url,
    _enqueue_library_event,
    _infer_attachment_media_type,
    _is_forbidden_active_media_url,
    _is_non_image_media_url,
    _normalize_template_tags,
    _parse_attachment_index,
    _validate_attachment_media,
    dedupe_deferred_sse_events,
    handle_delete_assets,
    handle_delete_character_card,
    handle_delete_templates,
    handle_manage_asset_folder,
    handle_save_to_assets,
    handle_update_asset,
    handle_update_template,
    handle_upsert_character_card,
)
from app.agents.ops.ops_catalog import (
    CANVAS_SETTINGS_OPS,
    FOLDER_SETTINGS_OPS,
    IMAGE_STUDIO_PROMPT_MODES,
    MEDIA_STUDIO_OPS,
    VALID_IMAGE_PROCESS_MODES,
)
from app.agents.ops.serializers import (
    MODALITY_BADGES,
    VALID_GROUP_COLORS,
    VALID_MODALITIES,
    VALID_PIN_COLORS,
    VERSIONED_MEDIA_OUTPUT_KEYS,
    _as_str_list,
    _check_node_writable,
    _coerce_param_bool,
    _edge_snapshot,
    _is_asset_authorized,
    _is_derived_provenance_edge,
    _is_template_authorized,
    _node_has_content,
    _node_snapshot,
    _safe_float,
    _safe_int,
    _safe_publish,
    clamp_video_params_for_model,
    enforce_economy_tier_model_guard,
    format_node_model_label,
    get_default_node_model_spec,
    normalize_edge_slot,
    normalize_node_model_spec,
    normalize_pin_colors,
    resolve_audio_smart_default_with_cards,
    resolve_smart_default_node_model,
    scrub_cross_user_character_cards,
    scrub_cross_user_output,
    scrub_cross_user_params,
    serialize_edge_for_sse,
    serialize_node_for_sse,
    sync_video_mode_params,
)
from app.agents.ops.spatial import (
    DEFAULT_NODE_H,
    DEFAULT_NODE_W,
    GAP_X,
    GAP_Y,
    GROUP_GUTTER,
    GROUP_PAD_BOTTOM,
    GROUP_PAD_TOP,
    GROUP_PAD_X,
    _boxes_overlap_tuples,
    _compute_semantic_position,
    _estimate_node_dimensions,
    _find_containing_group,
    _find_non_overlapping_pos,
    _infer_ratio_bucket,
    _recompute_group_bounds,
    apply_auto_layout,
    compute_downstream_stage_x,
    get_node_dimensions,
)
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.user_credentials import assert_registry_can_generate
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.library import WorkflowTemplate
from app.models.task import TaskItem
from app.providers.volcengine.audio import is_seed_audio_1_5_model
from app.services.usage_audit import audit_scope
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import is_safe_remote_http_url

MAX_CANVAS_OPS_PER_BATCH = 100
STAGE_B_OP_TIMEOUT_SEC = 90.0
_DAG_COL_GAP_X = max(GAP_X, 96.0)
_NODE_HEADER_CLEARANCE_H = 36.0


def _is_spec_upload_sourced(
    node_type: str,
    status: str,
    cfg: dict[str, Any],
    out: dict[str, Any],
    *,
    version: int | None = 1,
) -> bool:
    """Return True if a node or Stage A virtual spec represents a user-uploaded external asset."""
    params = dict(cfg.get("params") or {})
    vers_list = list(out.get("versions") or [])
    active_ver_entry: dict[str, Any] = {}
    if vers_list:
        act_v_num = out.get("active_version") or version
        for v_it in vers_list:
            if isinstance(v_it, dict) and v_it.get("version") == act_v_num:
                active_ver_entry = v_it
                break
        if not active_ver_entry and isinstance(vers_list[-1], dict):
            active_ver_entry = vers_list[-1]

    gen_provider_v = str(
        active_ver_entry.get("generation_provider") or out.get("generation_provider") or ""
    ).strip().lower()
    vendor_task_id_v = str(
        active_ver_entry.get("vendor_task_id") or out.get("vendor_task_id") or ""
    ).strip()
    out_source_v = str(
        active_ver_entry.get("source") or out.get("source") or ""
    ).strip().lower()
    if out_source_v == "generated" or gen_provider_v or vendor_task_id_v:
        return False

    cfg_source_v = str(cfg.get("source") or params.get("source") or "").strip().lower()
    explicit_upload = bool(
        out_source_v == "upload"
        or cfg_source_v == "upload"
        or bool(out.get("is_uploaded"))
        or bool(active_ver_entry.get("is_uploaded"))
        or bool(cfg.get("is_uploaded"))
        or bool(params.get("is_uploaded"))
    )
    if explicit_upload:
        return True

    raw_cfg_prompt = str(cfg.get("prompt") or "").strip()
    return bool(
        str(node_type or "").strip().lower() in ("image", "video", "audio")
        and str(status or "").strip().lower() == "done"
        and str(out.get("url") or "").strip()
        and not str(active_ver_entry.get("model_id") or out.get("model_id") or "").strip()
        and raw_cfg_prompt.startswith(("本地上传", "上传素材", "Uploaded", "uploaded:"))
    )


def _is_node_upload_sourced(nd: CanvasNode) -> bool:
    """Return True if `nd` represents a user-uploaded external asset (not model-generated)."""
    return _is_spec_upload_sourced(
        str(nd.node_type or ""),
        str(nd.status or ""),
        dict(nd.config or {}),
        dict(nd.output or {}),
        version=int(nd.version or 1),
    )


def _has_non_scratch_media_or_asset(out: dict[str, Any]) -> bool:
    """Return True if `out` carries an imported `asset_id` or a non-empty media URL."""
    if str(out.get("asset_id") or "").strip() or str(out.get("url") or "").strip():
        return True
    for v_it in list(out.get("versions") or []):
        if isinstance(v_it, dict) and (
            str(v_it.get("asset_id") or "").strip() or str(v_it.get("url") or "").strip()
        ):
            return True
    return False


def _collect_character_card_source_node_ids(
    canvas: Canvas | None,
    folder_cards: list[dict[str, Any]] | None = None,
) -> set[str]:
    """Return every node ID referenced by canvas- or folder-scoped Character Cards."""
    ref_ids: set[str] = set()
    all_cards: list[Any] = []
    if canvas is not None:
        all_cards.extend(list((canvas.settings or {}).get("character_cards") or []))
    if folder_cards:
        all_cards.extend(folder_cards)
    for card in all_cards:
        if not isinstance(card, dict):
            continue
        for sid in list(card.get("source_node_ids") or []):
            s_val = str(sid or "").strip()
            if s_val:
                ref_ids.add(s_val)
    return ref_ids


def _parse_extract_audio_time_range(
    raw_op: dict[str, Any],
) -> tuple[float, float | None, str | None]:
    """Strictly validate `start_sec`/`end_sec` for `extract_audio` so invalid values never silently extract all."""
    raw_start = raw_op.get("start_sec")
    start_f = 0.0
    if raw_start is not None:
        if isinstance(raw_start, bool):
            return 0.0, None, "extract_audio 参数 start_sec 必须是有效非负数字"
        try:
            start_f = float(raw_start)
        except (TypeError, ValueError):
            return 0.0, None, "extract_audio 参数 start_sec 必须是有效非负数字"
        if not math.isfinite(start_f) or start_f < 0.0:
            return 0.0, None, "extract_audio 参数 start_sec 必须大于等于 0"

    raw_end = raw_op.get("end_sec")
    if raw_end is None:
        return start_f, None, None
    if isinstance(raw_end, bool):
        return start_f, None, "extract_audio 参数 end_sec 必须是有效数字"
    try:
        end_f = float(raw_end)
    except (TypeError, ValueError):
        return start_f, None, "extract_audio 参数 end_sec 必须是有效数字"
    if not math.isfinite(end_f) or end_f <= 0.0:
        return start_f, None, "extract_audio 参数 end_sec 必须大于 0"
    if end_f <= start_f:
        return (
            start_f,
            None,
            f"extract_audio 参数 end_sec ({end_f:g}s) 必须大于 start_sec ({start_f:g}s)",
        )
    return start_f, end_f, None


def _stamp_upload_provenance(
    cfg: dict[str, Any],
    out: dict[str, Any],
    ver_entries: list[dict[str, Any]] | None = None,
    *,
    clear_model: bool = False,
) -> None:
    """Inherit external upload provenance onto a derived/clipped node so it never masquerades as native."""
    out["source"] = "upload"
    out.pop("generation_provider", None)
    out.pop("vendor_task_id", None)
    params = dict(cfg.get("params") or {})
    params["is_uploaded"] = True
    params["source"] = "upload"
    cfg["params"] = params
    cfg["is_uploaded"] = True
    cfg["source"] = "upload"
    if clear_model:
        cfg["model"] = None
    for v_item in ver_entries or []:
        if isinstance(v_item, dict):
            v_item["source"] = "upload"
            v_item.pop("generation_provider", None)
            v_item.pop("vendor_task_id", None)


_STEP_TITLE_STRIP_TRAILING = " _-·—:：、，,（(["


def _short_step_title(raw_title: str, max_chars: int = 14) -> str:
    """Cleanly truncate a node title for step summary tags without ugly trailing punctuation."""
    clean = str(raw_title or "").strip()
    if len(clean) <= max_chars:
        return clean
    clipped = clean[:max_chars].rstrip(_STEP_TITLE_STRIP_TRAILING)
    return f"{clipped}…" if clipped else f"{clean[:max_chars]}…"


_LEGACY_SPOKEN_TITLE_START_RE = re.compile(
    r"^\s*(?:【[^】]*】\s*)?(?:配音|旁白|独白|台词|对白|人声)"
)


def _heal_legacy_audio_purpose(raw_purpose: str, title: str | None) -> str:
    p = str(raw_purpose or "").strip().lower()
    if p == "music" and bool(_LEGACY_SPOKEN_TITLE_START_RE.match(str(title or ""))):
        return "voice"
    return p


def _extract_audio_purpose_from_spec(sp: dict[str, Any] | None) -> str:
    if not isinstance(sp, dict):
        return ""
    cfg_p = ((sp.get("config") or {}).get("params") or {}) if isinstance(sp.get("config"), dict) else {}
    out_d = sp.get("output") if isinstance(sp.get("output"), dict) else {}
    raw_p = str((cfg_p or {}).get("purpose") or (out_d or {}).get("purpose") or "").strip().lower()
    return _heal_legacy_audio_purpose(raw_p, str(sp.get("title") or ""))


def _extract_audio_purpose_from_node(nd: CanvasNode | None) -> str:
    if nd is None:
        return ""
    cfg_d = nd.config if isinstance(nd.config, dict) else {}
    cfg_p = cfg_d.get("params") if isinstance(cfg_d.get("params"), dict) else {}
    out_d = nd.output if isinstance(nd.output, dict) else {}
    raw_p = str((cfg_p or {}).get("purpose") or (out_d or {}).get("purpose") or "").strip().lower()
    return _heal_legacy_audio_purpose(raw_p, nd.title)


def _infer_audio_node_purpose_from_text(
    title: str | None,
    prompt: str | None,
    params: dict[str, Any],
    *,
    model_spec: str | None = None,
    has_audio_ref: bool = False,
    has_char_cards: bool = False,
) -> str:
    raw_task = str(params.get("audio_task_type") or "").strip().lower()
    if raw_task in ("separate", "dubbing"):
        return raw_task
    m_low = str(model_spec or "").strip().lower()
    if m_low.startswith("minimax:music-") or "music-3" in m_low:
        return "music"
    if (
        m_low.startswith("minimax:speech-")
        or m_low == "deepseek:deepseek-tts"
        or any(
            k in m_low
            for k in ("cosyvoice", "qwen3-tts-vc", "qwen-tts-vc", "seed-icl")
        )
    ):
        return "voice"
    has_voice_param = bool(
        str(
            params.get("voice_id")
            or params.get("voice_clone_id")
            or params.get("speaker_id")
            or params.get("voice_reference_audio_url")
            or ""
        ).strip()
        or params.get("reference_audios")
        or params.get("reference_audio_url")
        or params.get("reference_audio_urls")
        or _coerce_param_bool(params.get("subtitles"))
    )
    has_quote = bool(re.search(r"“[^”]+”|\"[^\"]+\"|「[^」]+」|『[^』]+』", prompt or ""))
    combined_tp = f"{title or ''}\n{prompt or ''}"
    clean_spoken_tp = re.sub(
        r"(?:无|不含|不要|没有|禁|零)\s*(?:人声|配音|旁白|独白|台词|对白|说话|念白|口播)",
        "",
        combined_tp,
    )
    has_spoken_cue = bool(
        re.search(
            r"(?:配音|旁白|独白|台词|对白|人声|口播|念白|朗读|说道|轻声说|低声说)",
            clean_spoken_tp,
        )
    )
    if has_voice_param or has_audio_ref or has_char_cards or has_quote or has_spoken_cue:
        return "voice"
    clean_bgm_tp = re.sub(
        r"(?:无|不含|不要|没有|禁|零)\s*(?:配乐|bgm|纯音乐|音乐|伴奏|旋律)",
        "",
        combined_tp,
        flags=re.IGNORECASE,
    )
    has_sfx_cue = bool(
        re.search(
            r"(?:音效|拟音|环境音|雨声|雷声|脚步|刺啦|爆炸|风声|水滴|滴答|电流声|呼啸|\bsfx\b|\bfoley\b|\bambience\b)",
            combined_tp,
            flags=re.IGNORECASE,
        )
    )
    has_bgm_cue = (
        bool(
            re.search(
                r"(?:配乐|\bbgm\b|纯音乐|纯器乐|背景音乐|底乐|伴奏|旋律|主题曲|钢琴|弦乐|提琴|吉他|管弦|合成器|鼓点|曲风|\bmusic\b|\binstrumental\b|\bscore\b)",
                clean_bgm_tp,
                flags=re.IGNORECASE,
            )
        )
        or bool(str(params.get("lyrics") or "").strip())
        or params.get("is_instrumental") is not None
    )
    if has_sfx_cue and not has_bgm_cue:
        return "sfx"
    if has_bgm_cue:
        return "music"
    if not (title or "").strip() and not (prompt or "").strip():
        return ""
    return "music"


def _normalize_rough_cut_explicit_cues(
    raw_cues: Any,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Validate & normalize `subtitles` / `cues` list on `export_rough_cut`."""
    if raw_cues is None:
        return None, None
    if not isinstance(raw_cues, list):
        return None, "subtitles/cues 必须是字幕对象列表（如 [{\"start\": 0.1, \"end\": 2.5, \"text\": \"台词\"}]）"
    normalized: list[dict[str, Any]] = []
    for idx_c, item in enumerate(raw_cues):
        if not isinstance(item, dict):
            return None, f"subtitles 第 {idx_c + 1} 项必须是对象"
        raw_txt = item.get("text") if item.get("text") is not None else item.get("content")
        txt = str(raw_txt or "").strip()
        if not txt:
            continue
        raw_st = item.get("start_sec") if item.get("start_sec") is not None else item.get("start")
        raw_ed = item.get("end_sec") if item.get("end_sec") is not None else item.get("end")
        if raw_st is None or raw_ed is None or isinstance(raw_st, bool) or isinstance(raw_ed, bool):
            return None, f"subtitles 第 {idx_c + 1} 项缺少 start_sec/start 或 end_sec/end 时间戳"
        try:
            st_f = float(str(raw_st).strip().rstrip("sS")) if isinstance(raw_st, str) else float(raw_st)
            ed_f = float(str(raw_ed).strip().rstrip("sS")) if isinstance(raw_ed, str) else float(raw_ed)
        except (TypeError, ValueError):
            return None, f"subtitles 第 {idx_c + 1} 项时间戳必须是数字"
        if not (math.isfinite(st_f) and math.isfinite(ed_f)) or st_f < 0.0 or ed_f < st_f:
            return None, f"subtitles 第 {idx_c + 1} 项时间区间无效 ({raw_st} ~ {raw_ed})"
        if ed_f < st_f + 0.05:
            ed_f = st_f + 0.2
        cue_d: dict[str, Any] = {
            "start_sec": round(st_f, 3),
            "end_sec": round(ed_f, 3),
            "text": txt,
        }
        if item.get("id"):
            cue_d["id"] = str(item["id"]).strip()[:64]
        if item.get("anchor_clip_id"):
            cue_d["anchor_clip_id"] = str(item["anchor_clip_id"]).strip()
        if item.get("anchor_offset_sec") is not None and not isinstance(item.get("anchor_offset_sec"), bool):
            try:
                off_f = float(item["anchor_offset_sec"])
                if math.isfinite(off_f):
                    cue_d["anchor_offset_sec"] = round(off_f, 3)
            except (TypeError, ValueError):
                pass
        normalized.append(cue_d)
    return normalized, None


def _infer_rough_cut_default_sub_style(
    ratio_req: str,
    ratio_hints: Sequence[str],
    dim_hints: Sequence[tuple[int, int]],
) -> str:
    r_clean = str(ratio_req or "auto").strip()
    if r_clean == "9:16":
        return "bold_short_white"
    if r_clean in ("", "auto"):
        if ratio_hints and str(ratio_hints[0]).strip() == "9:16":
            return "bold_short_white"
        if not ratio_hints and dim_hints:
            w0, h0 = dim_hints[0]
            if h0 > w0 > 0:
                return "bold_short_white"
    return "cinema_clean"


def _extract_script_from_media_spec(
    sp: dict[str, Any] | None, *, is_video: bool = False
) -> str:
    if not isinstance(sp, dict):
        return ""
    out_d = sp.get("output") if isinstance(sp.get("output"), dict) else {}
    cfg_d = sp.get("config") if isinstance(sp.get("config"), dict) else {}
    for key in ("transcript", "text", "subtitle_srt"):
        val = str((out_d or {}).get(key) or sp.get(key) or "").strip()
        if val:
            return val
    prompt_v = str((cfg_d or {}).get("prompt") or sp.get("prompt") or "").strip()
    if not prompt_v or prompt_v.startswith(("本地上传", "上传素材", "Uploaded", "uploaded:")):
        return ""
    if prompt_v == str(sp.get("title") or "").strip():
        return ""
    if is_video:
        braced = [m.strip() for m in re.findall(r"\{([^{}\r\n]{1,200})\}", prompt_v) if m.strip()]
        if braced:
            return "\n".join(braced)
        quoted = [m.strip() for m in re.findall(r"[“\"]([^”\"\r\n]{2,200})[”\"]", prompt_v) if m.strip()]
        return "\n".join(quoted) if quoted else ""
    try:
        from app.orchestration.direct_runner import _extract_dialogue_for_subtitle_fallback

        extracted = str(_extract_dialogue_for_subtitle_fallback(prompt_v) or "").strip()
        if extracted:
            return extracted
    except Exception:
        pass
    return prompt_v


def _align_script_cues_sync(
    script_text: str,
    media_path: Path | None,
    total_duration_sec: float,
    ffmpeg_exe: str,
) -> list[dict[str, Any]]:
    """Align plain script text against actual audio/video pauses (`<200ms`), falling back to `parse_srt_to_cues`."""
    from app.services.timeline_spec import parse_srt_to_cues

    clean_script = (script_text or "").strip()
    if not clean_script:
        return []
    eff_total = max(0.4, float(total_duration_sec or 0.0))

    if media_path is not None and media_path.is_file():
        try:
            from app.services.audio_clip import (  # type: ignore[attr-defined]
                align_script_to_audio_pauses_sync,
            )

            sig = py_inspect.signature(align_script_to_audio_pauses_sync)
            accepts_varkw = any(
                p.kind == py_inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if "media_source" in sig.parameters and "script_text" in sig.parameters:
                direct_kw: dict[str, Any] = {}
                if "fallback_duration_sec" in sig.parameters or accepts_varkw:
                    direct_kw["fallback_duration_sec"] = eff_total
                aligned_raw = align_script_to_audio_pauses_sync(
                    media_path, clean_script, **direct_kw
                )
            else:
                pos_args: list[Any] = []
                kw_args: dict[str, Any] = {}
                for pname, param in sig.parameters.items():
                    plow = pname.lower()
                    val: Any = None
                    matched = False
                    if plow in (
                        "media_source",
                        "audio_path",
                        "media_path",
                        "path",
                        "in_path",
                        "file_path",
                    ):
                        val, matched = media_path, True
                    elif plow.endswith("_bytes"):
                        val, matched = media_path.read_bytes(), True
                    elif plow in (
                        "script_text",
                        "script",
                        "text",
                        "dialogue",
                        "transcript",
                        "raw_text",
                    ):
                        val, matched = clean_script, True
                    elif plow in (
                        "fallback_duration_sec",
                        "total_duration_sec",
                        "duration_sec",
                        "total_sec",
                        "duration",
                    ):
                        val, matched = eff_total, True
                    elif plow == "ffmpeg_exe":
                        val, matched = ffmpeg_exe, True
                    if not matched:
                        continue
                    if param.kind == py_inspect.Parameter.POSITIONAL_ONLY:
                        pos_args.append(val)
                    elif param.kind in (
                        py_inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        py_inspect.Parameter.KEYWORD_ONLY,
                    ):
                        kw_args[pname] = val
                if not pos_args and not kw_args:
                    if accepts_varkw:
                        aligned_raw = align_script_to_audio_pauses_sync(
                            media_path, clean_script, fallback_duration_sec=eff_total
                        )
                    else:
                        aligned_raw = align_script_to_audio_pauses_sync(media_path, clean_script)
                else:
                    aligned_raw = align_script_to_audio_pauses_sync(*pos_args, **kw_args)

            if isinstance(aligned_raw, str) and aligned_raw.strip():
                parsed_s = parse_srt_to_cues(aligned_raw, eff_total)
                if parsed_s:
                    return [
                        {"start_sec": c.start_sec, "end_sec": c.end_sec, "text": c.text}
                        for c in parsed_s
                    ]
            elif isinstance(aligned_raw, list) and aligned_raw:
                out_aligned: list[dict[str, Any]] = []
                for item in aligned_raw:
                    if isinstance(item, dict):
                        txt_i = str(
                            item.get("text")
                            if item.get("text") is not None
                            else (item.get("content") or "")
                        ).strip()
                        st_i = item.get("start_sec") if item.get("start_sec") is not None else item.get("start")
                        ed_i = item.get("end_sec") if item.get("end_sec") is not None else item.get("end")
                        if txt_i and st_i is not None and ed_i is not None:
                            out_aligned.append(
                                {
                                    "start_sec": round(max(0.0, float(st_i)), 3),
                                    "end_sec": round(max(float(st_i) + 0.05, float(ed_i)), 3),
                                    "text": txt_i,
                                }
                            )
                    elif hasattr(item, "start_sec") and hasattr(item, "end_sec") and hasattr(item, "text"):
                        txt_o = str(getattr(item, "text", "") or "").strip()
                        if txt_o:
                            out_aligned.append(
                                {
                                    "start_sec": round(max(0.0, float(item.start_sec)), 3),
                                    "end_sec": round(max(float(item.start_sec) + 0.05, float(item.end_sec)), 3),
                                    "text": txt_o,
                                }
                            )
                    elif isinstance(item, (tuple, list)) and len(item) >= 3:
                        txt_t = str(item[2] or "").strip()
                        if txt_t:
                            st_t, ed_t = float(item[0]), float(item[1])
                            out_aligned.append(
                                {
                                    "start_sec": round(max(0.0, st_t), 3),
                                    "end_sec": round(max(st_t + 0.05, ed_t), 3),
                                    "text": txt_t,
                                }
                            )
                if out_aligned:
                    return out_aligned
        except Exception:
            pass

    fallback_cues = parse_srt_to_cues(clean_script, eff_total)
    return [
        {"start_sec": c.start_sec, "end_sec": c.end_sec, "text": c.text}
        for c in fallback_cues
    ]


def _build_header_aware_obstacle_boxes(
    nodes: list[CanvasNode],
    *,
    ignore_ids: set[str] | None = None,
    target_group_id: str | None = None,
) -> list[tuple[float, float, float, float]]:
    """Build obstacle bounding boxes including floating header clearance above non-group cards."""
    ign = ignore_ids or set()
    boxes: list[tuple[float, float, float, float]] = []
    for nd in nodes:
        if nd.id in ign:
            continue
        if target_group_id and nd.id == target_group_id and is_group_node(nd):
            continue
        nw, nh = get_node_dimensions(nd)
        nx, ny = float(nd.position_x), float(nd.position_y)
        if is_group_node(nd):
            boxes.append((nx, ny, nw, nh))
        else:
            boxes.append((nx, ny - _NODE_HEADER_CLEARANCE_H, nw, nh + _NODE_HEADER_CLEARANCE_H))
    return boxes


def _find_header_aware_pos(
    desired_x: float,
    desired_y: float,
    nodes: list[CanvasNode],
    *,
    w: float = DEFAULT_NODE_W,
    h: float = DEFAULT_NODE_H,
    ignore_ids: set[str] | None = None,
    target_group_id: str | None = None,
    prefer_axis: str = "column",
    precomputed_boxes: list[tuple[float, float, float, float]] | None = None,
) -> tuple[float, float]:
    """Find a non-overlapping `(x, y)` with symmetric floating header clearance above the candidate card."""
    obs = (
        precomputed_boxes
        if precomputed_boxes is not None
        else _build_header_aware_obstacle_boxes(
            nodes, ignore_ids=ignore_ids, target_group_id=target_group_id
        )
    )
    found_x, found_top_y = _find_non_overlapping_pos(
        desired_x,
        desired_y - _NODE_HEADER_CLEARANCE_H,
        nodes,
        w=w,
        h=h + _NODE_HEADER_CLEARANCE_H,
        ignore_ids=ignore_ids,
        target_group_id=target_group_id,
        prefer_axis=prefer_axis,
        precomputed_boxes=obs,
    )
    return round(found_x, 1), round(found_top_y + _NODE_HEADER_CLEARANCE_H, 1)


def _compute_header_aware_semantic_position(
    *,
    placement: str | None,
    anchor_node: CanvasNode | None,
    nodes: list[CanvasNode],
    selected_ids: list[str],
    point_anchor: dict[str, float] | None,
    viewport_rect: dict[str, float] | None,
    node_w: float = DEFAULT_NODE_W,
    node_h: float = DEFAULT_NODE_H,
    modality: str | None = None,
    upstream_nodes: list[CanvasNode] | None = None,
) -> tuple[float, float]:
    """Compute semantic placement and enforce symmetric floating-header clearance above & below."""
    sem_x, sem_y = _compute_semantic_position(
        placement=placement,
        anchor_node=anchor_node,
        nodes=nodes,
        selected_ids=selected_ids,
        point_anchor=point_anchor,
        viewport_rect=viewport_rect,
        node_w=node_w,
        node_h=node_h,
        modality=modality,
        upstream_nodes=upstream_nodes,
    )
    mode = (placement or "").strip().lower()
    tgt_grp_id: str | None = None
    if anchor_node is None and not mode and upstream_nodes:
        up_media = [u for u in upstream_nodes if not is_group_node(u)]
        if up_media:
            up_grps = [_find_containing_group(u.id, nodes) for u in up_media]
            if (
                up_grps
                and up_grps[0] is not None
                and all(g is not None and g.id == up_grps[0].id for g in up_grps)
            ):
                tgt_grp_id = up_grps[0].id
    elif anchor_node is not None and mode != "outside_group":
        anchor_grp = (
            anchor_node
            if is_group_node(anchor_node)
            else _find_containing_group(anchor_node.id, nodes)
        )
        tgt_grp_id = anchor_grp.id if anchor_grp is not None else None

    hdr_obs = _build_header_aware_obstacle_boxes(nodes, target_group_id=tgt_grp_id)
    cand_top = sem_y - _NODE_HEADER_CLEARANCE_H
    cand_h = node_h + _NODE_HEADER_CLEARANCE_H
    if not _boxes_overlap_tuples(sem_x, cand_top, node_w, cand_h, hdr_obs):
        return sem_x, sem_y

    pad = 24.0
    hits = [
        box
        for box in hdr_obs
        if not (
            sem_x + node_w + pad <= box[0]
            or box[0] + box[2] + pad <= sem_x
            or cand_top + cand_h + pad <= box[1]
            or box[1] + box[3] + pad <= cand_top
        )
    ]
    if hits:
        if mode == "above":
            nudged_y = round(min(b[1] for b in hits) - node_h - pad, 1)
            if not _boxes_overlap_tuples(
                sem_x, nudged_y - _NODE_HEADER_CLEARANCE_H, node_w, cand_h, hdr_obs
            ):
                return sem_x, nudged_y
        else:
            nudged_y = round(
                max(b[1] + b[3] for b in hits) + _NODE_HEADER_CLEARANCE_H + pad, 1
            )
            if 0.0 < nudged_y - sem_y <= _NODE_HEADER_CLEARANCE_H + pad and not _boxes_overlap_tuples(
                sem_x, nudged_y - _NODE_HEADER_CLEARANCE_H, node_w, cand_h, hdr_obs
            ):
                return sem_x, nudged_y

    return _find_header_aware_pos(
        sem_x,
        sem_y,
        nodes,
        w=node_w,
        h=node_h,
        target_group_id=tgt_grp_id,
        prefer_axis="row" if mode in ("below", "above") else "column",
        precomputed_boxes=hdr_obs,
    )


def _collect_active_timeline_ref_ids(
    all_nodes: list[CanvasNode],
    *,
    removed_node_ids: set[str],
    exclude_node_id: str | None = None,
) -> set[str]:
    """Return every node_id referenced inside `config.timeline_spec` on any active sibling node."""
    from app.services.timeline_spec import collect_timeline_media_refs, normalize_timeline_spec

    ref_ids: set[str] = set()
    for other in all_nodes:
        if other.id in removed_node_ids or (exclude_node_id and other.id == exclude_node_id):
            continue
        if is_group_node(other):
            continue
        raw_tl = (other.config or {}).get("timeline_spec") if isinstance(other.config, dict) else None
        if not isinstance(raw_tl, dict):
            continue
        try:
            tl_spec, _ = normalize_timeline_spec(raw_tl)
            for mref in collect_timeline_media_refs(tl_spec):
                if mref.node_id:
                    ref_ids.add(str(mref.node_id))
            if tl_spec.subtitle and tl_spec.subtitle.source_node_id:
                ref_ids.add(str(tl_spec.subtitle.source_node_id))
        except Exception:
            for list_key in ("video_clips", "voice_clips", "sfx_clips"):
                for item in list(raw_tl.get(list_key) or []):
                    if isinstance(item, dict) and item.get("node_id"):
                        ref_ids.add(str(item["node_id"]))
            bgm_d = raw_tl.get("bgm")
            if isinstance(bgm_d, dict) and bgm_d.get("node_id"):
                ref_ids.add(str(bgm_d["node_id"]))
            sub_d = raw_tl.get("subtitle")
            if isinstance(sub_d, dict) and sub_d.get("source_node_id"):
                ref_ids.add(str(sub_d["source_node_id"]))
    return ref_ids

_EXTEND_BACKWARD_ALIASES = frozenset(
    {"backward", "prepend", "before", "head", "start", "向前", "向前延长", "片头"}
)
_EXTEND_FORWARD_ALIASES = frozenset(
    {"forward", "append", "after", "tail", "end", "向后", "向后延长", "片尾"}
)
_VIDEO_EXT_TO_MIME: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".flv": "video/x-flv",
    ".ogv": "video/ogg",
    ".3gp": "video/3gpp",
    ".m4v": "video/mp4",
}
_EXT_BOUNDARY_TAG_RE = re.compile(
    r"<\s*/?\s*(?:external_content|memory-guidance)\b[^>]*>?",
    re.IGNORECASE,
)


def _escape_external_content(text: str) -> str:
    return _EXT_BOUNDARY_TAG_RE.sub(
        lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        text or "",
    )


_CREATE_NODE_URL_KEYS: tuple[str, ...] = (
    "url",
    "media_url",
    "image_url",
    "video_url",
    "audio_url",
)
_FORBIDDEN_DIRECT_URL_SCHEMES: tuple[str, ...] = (
    "javascript:",
    "vbscript:",
    "data:",
    "file:",
    "blob:",
)
_IMAGE_MEDIA_EXTS: tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".avif",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
)
_VIDEO_MEDIA_EXTS: tuple[str, ...] = (
    ".mp4",
    ".mov",
    ".webm",
    ".mkv",
    ".avi",
    ".m4v",
    ".flv",
    ".ogv",
    ".3gp",
    ".mpeg",
    ".mpg",
)
_AUDIO_MEDIA_EXTS: tuple[str, ...] = (
    ".mp3",
    ".wav",
    ".ogg",
    ".oga",
    ".m4a",
    ".flac",
    ".aac",
    ".opus",
    ".wma",
    ".pcm",
)
_DOC_OR_TEXT_EXTS: tuple[str, ...] = (
    ".txt",
    ".md",
    ".json",
    ".csv",
    ".pdf",
    ".xml",
    ".yaml",
    ".yml",
)


def _extract_create_node_raw_url(raw_op: dict[str, Any]) -> Any:
    return (
        raw_op.get("url")
        or raw_op.get("media_url")
        or raw_op.get("image_url")
        or raw_op.get("video_url")
        or raw_op.get("audio_url")
    )


def _is_forbidden_create_node_url(raw_url: str | None) -> bool:
    clean = str(raw_url or "").strip()
    if not clean or any(ch in clean for ch in ("\x00", "\r", "\n")):
        return True
    low = clean.lower()
    if low.startswith(_FORBIDDEN_DIRECT_URL_SCHEMES):
        return True
    return _is_forbidden_active_media_url(clean)


def _is_create_node_url_modality_mismatch(raw_url: str, modality: str) -> bool:
    path_only = raw_url.strip().lower().split("#", 1)[0].split("?", 1)[0]
    if modality == "image":
        return _is_non_image_media_url(raw_url) or path_only.endswith(
            _VIDEO_MEDIA_EXTS + _AUDIO_MEDIA_EXTS + _DOC_OR_TEXT_EXTS
        )
    if modality == "video":
        return path_only.endswith(_IMAGE_MEDIA_EXTS + _AUDIO_MEDIA_EXTS + _DOC_OR_TEXT_EXTS)
    if modality == "audio":
        return path_only.endswith(_IMAGE_MEDIA_EXTS + _VIDEO_MEDIA_EXTS + _DOC_OR_TEXT_EXTS)
    return True


_DEFAULT_DIRECT_MIME_BY_MODALITY: dict[str, str] = {
    "image": "image/png",
    "video": "video/mp4",
    "audio": "audio/mpeg",
}


def _infer_direct_url_mime_type(raw_url: str, modality: str) -> str:
    url_no_q = (raw_url or "").strip().split("#", 1)[0].split("?", 1)[0]
    if modality == "video":
        ext = Path(url_no_q).suffix.lower() if url_no_q else ""
        if ext in _VIDEO_EXT_TO_MIME:
            return _VIDEO_EXT_TO_MIME[ext]
    guessed = (mimetypes.guess_type(url_no_q)[0] or "").strip().lower() if url_no_q else ""
    if guessed and guessed.startswith(f"{modality}/"):
        return guessed
    return _DEFAULT_DIRECT_MIME_BY_MODALITY.get(modality, "application/octet-stream")


def _is_eval_offline_stub_active() -> bool:
    sb = sys.modules.get("app.evals.sandbox_context")
    if sb is None:
        return False
    mcp_var = getattr(sb, "eval_mcp_stub", None)
    search_var = getattr(sb, "eval_search_stub", None)
    return bool(
        (mcp_var is not None and mcp_var.get() is not None)
        or (search_var is not None and search_var.get() is not None)
    )


async def _check_safe_remote_url(clean_url: str, *, allow_mock: bool) -> bool:
    try:
        coro = is_safe_remote_http_url(clean_url, allow_unresolvable_mock=allow_mock)
    except TypeError:
        coro = is_safe_remote_http_url(clean_url)  # type: ignore[call-arg]
    try:
        return bool(await asyncio.wait_for(coro, timeout=5.0))
    except TimeoutError:
        return False
    except Exception:
        return False


async def _validate_create_node_direct_url(
    raw_op: dict[str, Any],
    *,
    modality: str,
    deps: AgentDeps,
    db: AsyncSession,
    preflight_remote_urls: dict[str, bool] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Validate & authorize `create_node(url=...)` returning `(clean_url, obj_key, error_reason)`."""
    raw_url = _extract_create_node_raw_url(raw_op)
    if raw_url is None:
        for k in _CREATE_NODE_URL_KEYS:
            val = raw_op.get(k)
            if val is not None and not isinstance(val, str):
                return None, None, "url 参数必须是有效字符串"
        return None, None, None
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None, None, "url 参数必须是有效字符串"
    clean_url = raw_url.strip()
    if modality not in ("image", "video", "audio"):
        return None, None, f"url 仅支持 image/video/audio 媒体节点（当前为 {modality}）"
    if raw_op.get("attachment_index") is not None or str(raw_op.get("asset_id") or "").strip():
        return None, None, "url 不能与 attachment_index 或 asset_id 同时使用"
    if _is_forbidden_create_node_url(clean_url):
        return None, None, "不允许引用 SVG/HTML 或非安全协议媒体地址"
    if _is_create_node_url_modality_mismatch(clean_url, modality):
        return None, None, f"url 媒体扩展名与目标节点类型 ({modality}) 不匹配"

    if is_internal_storage_url(clean_url, storage=deps.storage) or not clean_url.lower().startswith(
        ("http://", "https://")
    ):
        obj_key = extract_storage_object_key(clean_url, storage=deps.storage)
        if not obj_key or _is_forbidden_create_node_url(obj_key):
            return None, None, "无权引用该内部媒体地址"
        if _is_create_node_url_modality_mismatch(obj_key, modality):
            return None, None, f"url 媒体扩展名与目标节点类型 ({modality}) 不匹配"
        authorized = await is_storage_object_key_authorized(
            obj_key,
            db=db,
            requester_user_id=deps.requester_user_id,
            canvas_id=deps.canvas_id,
            allow_unauthenticated_same_canvas=False,
        )
        if not authorized:
            return None, None, "无权引用该内部媒体地址"
        return clean_url, obj_key, None

    if preflight_remote_urls is not None:
        is_safe = bool(preflight_remote_urls.get(clean_url, False))
    else:
        is_safe = await _check_safe_remote_url(
            clean_url, allow_mock=_is_eval_offline_stub_active()
        )
    if not is_safe:
        return None, None, "不允许引用内网或不可达的外部媒体地址"
    return clean_url, None, None


def _collect_unresolved_virt_ids(
    spec_obj: Any, raw_dict: dict[str, Any] | None = None
) -> list[str]:
    from app.services.timeline_spec import collect_timeline_media_refs

    found: list[str] = []
    if spec_obj is not None:
        for mref in collect_timeline_media_refs(spec_obj):
            if (
                mref.node_id
                and str(mref.node_id).startswith("virt_")
                and str(mref.node_id) not in found
            ):
                found.append(str(mref.node_id))
        sub_obj = getattr(spec_obj, "subtitle", None)
        sub_nid = getattr(sub_obj, "source_node_id", None) if sub_obj is not None else None
        if sub_nid and str(sub_nid).startswith("virt_") and str(sub_nid) not in found:
            found.append(str(sub_nid))
    if isinstance(raw_dict, dict):
        for list_k in ("video_clips", "voice_clips", "sfx_clips"):
            for item_d in list(raw_dict.get(list_k) or []):
                if isinstance(item_d, dict):
                    nid_s = str(item_d.get("node_id") or "")
                    if nid_s.startswith("virt_") and nid_s not in found:
                        found.append(nid_s)
        bgm_d = raw_dict.get("bgm")
        if isinstance(bgm_d, dict):
            bnid = str(bgm_d.get("node_id") or "")
            if bnid.startswith("virt_") and bnid not in found:
                found.append(bnid)
        sub_d = raw_dict.get("subtitle")
        if isinstance(sub_d, dict):
            snid = str(sub_d.get("source_node_id") or "")
            if snid.startswith("virt_") and snid not in found:
                found.append(snid)
    return found


async def _delete_or_expunge(db: AsyncSession, obj: Any) -> None:
    """Safely remove an ORM object whether already flushed (persistent), unflushed (pending), or detached."""
    st = sa_inspect(obj)
    if st.persistent:
        await db.delete(obj)
    elif st.pending:
        db.expunge(obj)


def _normalize_extend_direction(raw_direction: Any) -> Literal["forward", "backward"]:
    val = str(raw_direction or "forward").strip().lower()
    if val in _EXTEND_BACKWARD_ALIASES:
        return "backward"
    if val in _EXTEND_FORWARD_ALIASES:
        return "forward"
    return "forward"


def _infer_video_mime_type(
    explicit_mime: Any, url: str, local_path: Path | None = None
) -> str:
    url_clean = (url or "").split("?", 1)[0].split("#", 1)[0].strip()
    url_ext = Path(url_clean).suffix.lower() if url_clean else ""
    path_ext = local_path.suffix.lower() if local_path is not None else ""
    raw_mime = str(explicit_mime or "").split(";", 1)[0].strip().lower()
    if raw_mime and raw_mime != "application/octet-stream":
        return raw_mime
    for ext in (url_ext, path_ext):
        if ext in _VIDEO_EXT_TO_MIME:
            return _VIDEO_EXT_TO_MIME[ext]
        if ext:
            guessed = (mimetypes.guess_type(f"clip{ext}")[0] or "").strip().lower()
            if guessed.startswith("video/"):
                return guessed
    return "video/mp4"


def _coerce_timeline_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off", ""):
        return False
    return default


def _coerce_optional_revision(val: Any) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError("expected_revision 必须是整数")
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not val.is_integer():
            raise ValueError("expected_revision 必须是整数")
        return int(val)
    s = str(val).strip()
    if s.lower().startswith("r") and s[1:].isdigit():
        return int(s[1:])
    try:
        return int(s)
    except ValueError:
        raise ValueError("expected_revision 必须是整数") from None


def _is_svg_url_or_output(url: str, out_d: dict[str, Any]) -> bool:
    u_low = (url or "").strip().lower()
    m_low = str(out_d.get("mime_type") or "").strip().lower()
    return u_low.startswith("data:image/svg+xml") or u_low.endswith(".svg") or m_low == "image/svg+xml"


def _extract_positive_duration_sec(out_d: dict[str, Any], cfg_d: dict[str, Any]) -> float | None:
    raw_dur = out_d.get("duration")
    if raw_dur is None and isinstance(cfg_d.get("params"), dict):
        raw_dur = cfg_d["params"].get("duration")
    if raw_dur is None or isinstance(raw_dur, bool):
        return None
    val = _safe_float(raw_dur, 0.0)
    if val <= 0:
        return None
    return val / 1000.0 if val > 3600.0 else val


def _vspec_to_media_ref_info(sp: dict[str, Any]) -> Any:
    from app.services.timeline_spec import MediaRefInfo

    out_d = dict(sp.get("output") or {})
    cfg_d = dict(sp.get("config") or {})
    orm_nd = sp.get("orm_node")
    ntype = str(sp.get("node_type") or "")
    url_s = str(sp.get("url") or "").strip()
    has_media = bool(
        not sp.get("is_group")
        and (url_s or sp.get("from_stage_b_ref"))
        and not (ntype in ("video", "image") and url_s and _is_svg_url_or_output(url_s, out_d))
    )
    act_ver: int | None = None
    if has_media:
        default_v = int(orm_nd.version) if (orm_nd is not None and orm_nd.version is not None) else 1
        act_ver = _safe_int(out_d.get("active_version"), default_v)
    return MediaRefInfo(
        node_id=str(sp["id"]),
        node_type=ntype,
        active_version=act_ver,
        duration_sec=_extract_positive_duration_sec(out_d, cfg_d),
        has_media=has_media,
        title=str(sp.get("title") or ""),
    )


def _orm_node_to_media_ref_info(nd: CanvasNode) -> Any:
    from app.services.timeline_spec import MediaRefInfo

    out_d = dict(nd.output or {})
    cfg_d = dict(nd.config or {})
    url_s = str(out_d.get("url") or "").strip()
    has_media = bool(
        not is_group_node(nd)
        and url_s
        and not (nd.node_type in ("video", "image") and _is_svg_url_or_output(url_s, out_d))
    )
    act_ver = _safe_int(out_d.get("active_version"), int(nd.version or 1)) if has_media else None
    return MediaRefInfo(
        node_id=nd.id,
        node_type=nd.node_type,
        active_version=act_ver,
        duration_sec=_extract_positive_duration_sec(out_d, cfg_d),
        has_media=has_media,
        title=str(nd.title or ""),
    )


def _make_sfx_resolver() -> Any:
    from app.services.sfx_catalog import resolve_sfx, to_sfx_ref_info

    def _resolve(ref: str) -> Any:
        entry = resolve_sfx(ref)
        return to_sfx_ref_info(entry) if entry is not None else None

    return _resolve


def _enrich_timeline_ops_for_sim(
    raw_ops: list[dict[str, Any]],
    resolve_fn: Any,
) -> list[dict[str, Any]]:
    enriched_ops: list[dict[str, Any]] = []
    for item in raw_ops:
        op_d = dict(item)
        if str(op_d.get("type") or op_d.get("op") or "").strip() == "set_subtitle":
            raw_sub_ref = op_d.get("source_node_id") or op_d.get("target")
            if isinstance(raw_sub_ref, str) and raw_sub_ref.strip():
                tok = raw_sub_ref.strip()
                sp = resolve_fn(tok) or resolve_fn(tok.lstrip("@").strip())
                if sp is not None and not sp.get("is_group"):
                    op_d["source_node_id"] = str(sp["id"])
                    if (
                        "srt" not in op_d
                        and "text" not in op_d
                        and "cues" not in op_d
                        and not _coerce_timeline_bool(op_d.get("clear"), False)
                    ):
                        sub_txt = str(
                            sp.get("text") or sp.get("transcript") or sp.get("prompt") or ""
                        ).strip()
                        if sub_txt:
                            op_d["srt"] = sub_txt
        enriched_ops.append(op_d)
    return enriched_ops


def _restore_version_timeline_snapshot(
    cur_cfg: dict[str, Any],
    chosen_ver: dict[str, Any],
) -> dict[str, Any] | None:
    snap_raw = chosen_ver.get("timeline_spec")
    if not isinstance(snap_raw, dict):
        return None
    from app.services.timeline_spec import normalize_timeline_spec, spec_to_storage_dict

    cur_tl = cur_cfg.get("timeline_spec")
    cur_rev = (
        int(cur_tl["revision"])
        if (
            isinstance(cur_tl, dict)
            and isinstance(cur_tl.get("revision"), (int, float))
            and not isinstance(cur_tl.get("revision"), bool)
        )
        else 0
    )
    snap_copy = copy.deepcopy(snap_raw)
    snap_rev = (
        int(snap_copy["revision"])
        if (
            isinstance(snap_copy.get("revision"), (int, float))
            and not isinstance(snap_copy.get("revision"), bool)
        )
        else 0
    )
    next_rev = max(cur_rev, snap_rev) + 1
    try:
        norm_spec, _ = normalize_timeline_spec(snap_copy)
        restored_dict = spec_to_storage_dict(
            norm_spec.model_copy(update={"revision": next_rev}, deep=True)
        )
    except Exception:
        snap_copy["revision"] = next_rev
        restored_dict = snap_copy
    next_cfg = copy.deepcopy(dict(cur_cfg))
    next_cfg["timeline_spec"] = restored_dict
    return next_cfg


def _build_timeline_node_config_compat(
    spec: Any,
    *,
    ratio: str,
    resolution: str,
    duration_sec: float,
    prompt_desc: str,
) -> dict[str, Any]:
    badge_vid = MODALITY_BADGES["video"]
    try:
        from app.services.rough_cut import build_timeline_node_config

        cfg = dict(
            build_timeline_node_config(
                spec,
                ratio=ratio,
                resolution=resolution,
                duration_sec=duration_sec,
                prompt_desc=prompt_desc,
            )
        )
    except ImportError:
        from app.services.timeline_spec import spec_to_storage_dict

        cfg = {
            "prompt": prompt_desc,
            "params": {
                "ratio": ratio,
                "resolution": resolution,
                "duration": max(4, round(float(duration_sec))),
            },
            "locked": False,
            "timeline_spec": spec_to_storage_dict(spec),
        }
    cfg.setdefault("locked", False)
    cfg.setdefault("agent_name", badge_vid["name"])
    cfg.setdefault("agent_color", badge_vid["color"])
    cfg.setdefault("agent_role", badge_vid["role_label"])
    return cfg


def _apply_timeline_render_version_compat(
    node: CanvasNode,
    *,
    entry: dict[str, Any],
    spec: Any,
    base_revision: int | None,
    prompt_desc: str,
    max_versions: int = 20,
) -> bool:
    try:
        from app.services.rough_cut import apply_timeline_render_version

        return bool(
            apply_timeline_render_version(
                node,
                entry=entry,
                spec=spec,
                base_revision=base_revision,
                prompt_desc=prompt_desc,
                max_versions=max_versions,
            )
        )
    except ImportError:
        from app.services.timeline_spec import spec_to_storage_dict

        cfg = copy.deepcopy(dict(node.config or {}))
        cur_tl = cfg.get("timeline_spec")
        cur_rev = (
            int(cur_tl["revision"])
            if (
                isinstance(cur_tl, dict)
                and isinstance(cur_tl.get("revision"), (int, float))
                and not isinstance(cur_tl.get("revision"), bool)
            )
            else None
        )
        overwritten = (
            base_revision is None or cur_rev is None or int(cur_rev) == int(base_revision)
        )
        if overwritten:
            next_rev = (int(cur_rev) if cur_rev is not None else int(spec.revision)) + 1
            persisted_spec = spec.model_copy(update={"revision": next_rev}, deep=True)
            snap_dict = spec_to_storage_dict(persisted_spec)
            cfg["timeline_spec"] = copy.deepcopy(snap_dict)
            cfg["prompt"] = prompt_desc
            params = dict(cfg.get("params") or {})
            if entry.get("ratio"):
                params["ratio"] = entry["ratio"]
            if entry.get("resolution"):
                params["resolution"] = entry["resolution"]
            if entry.get("duration") is not None:
                params["duration"] = max(4, round(_safe_float(entry["duration"], 4.0)))
            cfg["params"] = params
            node.config = cfg
            flag_modified(node, "config")
        else:
            snap_dict = spec_to_storage_dict(spec)

        out = copy.deepcopy(dict(node.output or {}))
        versions = list(out.get("versions") or [])
        next_ver = (
            max(
                int(node.version or 0),
                *(_safe_int(v.get("version"), 0) for v in versions if isinstance(v, dict)),
                0,
            )
            + 1
        )
        ver_item = {
            "version": next_ver,
            "prompt": prompt_desc,
            "created_at": datetime.now(UTC).isoformat(),
            **entry,
            "timeline_spec": copy.deepcopy(snap_dict),
        }
        versions.append(ver_item)
        if max_versions > 0 and len(versions) > max_versions:
            versions = versions[-max_versions:]
        out.update(
            {
                **entry,
                "active_version": next_ver,
                "versions": versions,
                "error": None,
            }
        )
        out.pop("media_caption", None)
        out.pop("media_caption_url", None)
        out.pop("media_caption_source", None)
        node.output = out
        node.version = next_ver
        node.status = "done"
        flag_modified(node, "output")
        return overwritten


def _format_timeline_qc_for_agent(qc: dict[str, Any] | None, report: Any = None) -> str:
    if not isinstance(qc, dict) or not qc:
        return ""
    bits: list[str] = []
    p_dur = qc.get("planned_duration_sec")
    a_dur = qc.get("actual_duration_sec")
    drift = qc.get("duration_drift_sec")
    if isinstance(p_dur, (int, float)) and isinstance(a_dur, (int, float)):
        drift_val = float(drift) if isinstance(drift, (int, float)) else (float(a_dur) - float(p_dur))
        bits.append(f"计划 {float(p_dur):.2f}s / 实际 {float(a_dur):.2f}s（偏差 {drift_val:+.2f}s）")
    elif isinstance(a_dur, (int, float)):
        bits.append(f"实际时长 {float(a_dur):.2f}s")
    peak_db = qc.get("peak_db_pre_limiter")
    if isinstance(peak_db, (int, float)):
        bits.append(f"限幅前峰值 {float(peak_db):.1f}dB")
    clipped = qc.get("clip_count_clipped")
    if isinstance(clipped, (int, float)):
        bits.append(f"削波 {int(clipped)} 次")
    offline_list = list(getattr(report, "offline", None) or [])
    bits.append(
        f"离线素材 {len(offline_list)} 处" + (f"({','.join(offline_list[:6])})" if offline_list else "")
    )
    silences = [
        s
        for s in list(qc.get("unexpected_silences") or [])
        if isinstance(s, (list, tuple)) and len(s) == 2
    ]
    if silences:
        sil_txt = "、".join(f"{float(s[0]):.2f}-{float(s[1]):.2f}s" for s in silences[:5])
        bits.append(f"⚠️意外静音段(>2s): {sil_txt}")
    else:
        bits.append("意外静音(>2s) 无")
    clamped = [str(x).strip() for x in list(qc.get("clamped") or []) if str(x or "").strip()]
    if clamped:
        bits.append(f"钳制: {'；'.join(clamped[:4])}")
    qc_warns = [str(x).strip() for x in list(qc.get("warnings") or []) if str(x or "").strip()]
    if qc_warns:
        bits.append(f"提示: {'；'.join(qc_warns[:4])}")
    return "渲染自检（QC）：" + " · ".join(bits)

EPHEMERAL_TEMPLATE_PARAM_KEYS = (
    "first_frame_url",
    "last_frame_url",
    "mask_url",
    "mask_bbox_pct",
    "crop_url",
    "annotated_ref_url",
    "reference_image_urls",
    "reference_audio_urls",
    "reference_video_urls",
    "character_refs",
    "draft_task_id",
    "vendor_task_id",
    "_ephemeral_inpaint",
    "_explicit_character_ids",
)
VALID_BIBLE_RATIOS = frozenset(
    {"16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "2:3", "3:2", "4:5"}
)


async def _refresh_active_node_ids(deps: AgentDeps) -> None:
    """Refresh `deps.active_node_ids` from live Redis collaborator presence without clobbering unit-test fixtures."""
    try:
        from app.core.redis import get_canvas_presence_entries

        entries = await get_canvas_presence_entries(deps.canvas_id)
        if entries:
            fresh: set[str] = set()
            for p in entries:
                if not isinstance(p, dict):
                    continue
                for nid in _as_str_list(p.get("active_node_ids")):
                    fresh.add(nid)
                ed_nid = str(p.get("editing_node_id") or "").strip()
                if ed_nid:
                    fresh.add(ed_nid)
            deps.active_node_ids = fresh
            deps._presence_hydrated = True
        elif getattr(deps, "_presence_hydrated", False):
            deps.active_node_ids = set()
    except Exception:
        pass


async def _cleanup_uploaded_keys(deps: AgentDeps, keys: list[str]) -> None:
    for key in dict.fromkeys(k for k in keys if k):
        try:
            await deps.storage.delete(key)
        except Exception:
            pass


def _format_missing_node_hint(
    token: str | None,
    nodes: Sequence[CanvasNode],
    removed_ids: set[str],
    aliases: AliasRegistry,
    *,
    want_group: bool | None = None,
) -> str:
    """Return top-3 fuzzy `[alias]「title」` candidates for a missing node/group token."""
    tok_low = str(token or "").strip().lower()
    scored: list[tuple[float, str, str]] = []
    for nd in nodes:
        if nd.id in removed_ids:
            continue
        is_grp = is_group_node(nd)
        if want_group is True and not is_grp:
            continue
        if want_group is False and is_grp:
            continue
        al = aliases.alias_of(nd.id)
        title = str(nd.title or "").strip()
        t_low = title.lower()
        a_low = al.lower()
        score = max(
            difflib.SequenceMatcher(None, tok_low, t_low).ratio() if (tok_low and t_low) else 0.0,
            difflib.SequenceMatcher(None, tok_low, a_low).ratio() if tok_low else 0.0,
        )
        if tok_low and t_low and (tok_low in t_low or t_low in tok_low):
            score += 0.35
        scored.append((score, al, title))
    if not scored:
        return ""
    scored.sort(key=lambda item: (-item[0], item[1]))
    top = [f"[{al}]「{ti}」" if ti else f"[{al}]" for _, al, ti in scored[:3]]
    return f"（相近候选：{'、'.join(top)}）"


_STUDIO_CANONICAL_RATIO_BUCKETS: tuple[tuple[str, float], ...] = (
    ("1:1", 1.0),
    ("16:9", 16.0 / 9.0),
    ("9:16", 9.0 / 16.0),
    ("4:3", 4.0 / 3.0),
    ("3:4", 3.0 / 4.0),
    ("4:5", 4.0 / 5.0),
    ("3:2", 3.0 / 2.0),
    ("2:3", 2.0 / 3.0),
    ("21:9", 21.0 / 9.0),
)


def _infer_studio_source_ratio(width: Any, height: Any) -> str:
    w_f = _safe_float(width, 0.0)
    h_f = _safe_float(height, 0.0)
    if not (math.isfinite(w_f) and math.isfinite(h_f)) or w_f <= 0.0 or h_f <= 0.0:
        return ""
    ar = w_f / h_f
    best_lbl = "1:1"
    best_dist = float("inf")
    for lbl, target_ar in _STUDIO_CANONICAL_RATIO_BUCKETS:
        dist = abs(math.log(ar / target_ar))
        if dist < best_dist:
            best_dist = dist
            best_lbl = lbl
    return best_lbl


def _build_image_studio_prompt_spec(
    mode: str,
    target: CanvasNode,
    raw_op: dict[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    """Build `(node_title, prompt, params_patch)` for studio `multi_angle`/`relight`/`erase`/`cutout`/`outpaint`."""
    base_title = str(target.title or "图片").strip()[:120]
    base_prompt = str((target.config or {}).get("prompt") or base_title).strip()
    extra = str(raw_op.get("prompt") or raw_op.get("extra_prompt") or "").strip()
    t_out = dict(target.output or {})
    t_params = dict((target.config or {}).get("params") or {})
    explicit_op_ratio = (
        str(
            raw_op.get("ratio")
            or raw_op.get("target_ratio")
            or (
                (raw_op.get("params") or {}).get("ratio")
                if isinstance(raw_op.get("params"), dict)
                else ""
            )
        )
        .strip()
        .replace("：", ":")
    )
    canonical_studio_ratios = {lbl for lbl, _ in _STUDIO_CANONICAL_RATIO_BUCKETS}
    t_out_ratio_raw = str(t_out.get("ratio") or "").strip().replace("：", ":")
    t_out_ratio_canon = t_out_ratio_raw if t_out_ratio_raw in canonical_studio_ratios else ""
    inherited_ratio = (
        explicit_op_ratio
        if mode == "outpaint"
        else (
            explicit_op_ratio
            or t_out_ratio_canon
            or _infer_studio_source_ratio(t_out.get("width"), t_out.get("height"))
            or t_out_ratio_raw
            or str(t_params.get("ratio") or t_params.get("aspect_ratio") or "")
            .strip()
            .replace("：", ":")
        )
    )
    params_patch: dict[str, Any] = {"studio_mode": mode}
    if mode == "relight":
        params_patch["studio_action"] = "relight"
    if inherited_ratio:
        params_patch["ratio"] = inherited_ratio
    if isinstance(raw_op.get("params"), dict):
        params_patch.update(dict(raw_op["params"]))
        params_patch.setdefault("studio_mode", mode)
        if mode == "relight":
            params_patch.setdefault("studio_action", "relight")

    if mode == "multi_angle":
        angle_explicit = str(raw_op.get("angle") or raw_op.get("camera_angle") or "").strip()
        has_explicit_yaw = raw_op.get("yaw_deg") is not None or raw_op.get("yaw") is not None
        raw_pitch = raw_op.get("pitch_deg", raw_op.get("pitch"))
        scale_map = {
            "extreme_close_up": "极特写",
            "ecu": "极特写",
            "close_up": "特写",
            "cu": "特写",
            "medium_close_up": "近景",
            "mcu": "近景",
            "medium": "中景",
            "ms": "中景",
            "wide": "广角全景",
            "full": "全景",
            "long_shot": "远景",
        }
        raw_scale = str(raw_op.get("shot_scale") or raw_op.get("shot_zoom") or "中景").strip()
        scale_lbl = scale_map.get(raw_scale.lower(), raw_scale or "中景")
        extra_s = f"，{extra}" if extra else ""

        if angle_explicit and not has_explicit_yaw and raw_pitch is None:
            title = str(raw_op.get("title") or f"{base_title} · {angle_explicit}")[:200]
            prompt = (
                f"{base_prompt} · [多角度重拍：{angle_explicit}，{scale_lbl}景别，"
                f"严格保持参考图人物五官、服装、材质与光影风格完全一致{extra_s}]"
            )
            return title, prompt, params_patch

        yaw = _safe_float(raw_op.get("yaw_deg", raw_op.get("yaw")), 35.0)
        yaw = max(-180.0, min(180.0, yaw))
        if abs(yaw) < 1.0:
            yaw_lbl = "正面 0°"
        elif abs(abs(yaw) - 180.0) < 5.0:
            yaw_lbl = "背面 180°"
        elif yaw > 0:
            yaw_lbl = f"向右旋转 {int(round(yaw))}°"
        else:
            yaw_lbl = f"向左旋转 {int(round(abs(yaw)))}°"

        pitch_map = {
            "high": "俯拍",
            "high_angle": "俯拍",
            "bird_eye": "鸟瞰俯拍",
            "low": "仰拍",
            "low_angle": "仰拍",
            "eye": "平视",
            "eye_level": "平视",
            "俯拍": "俯拍",
            "平视": "平视",
            "仰拍": "仰拍",
        }
        if isinstance(raw_pitch, str) and raw_pitch.strip().lower() in pitch_map:
            pitch_lbl = pitch_map[raw_pitch.strip().lower()]
        elif raw_pitch is not None:
            p_deg = max(-90.0, min(90.0, _safe_float(raw_pitch, 0.0)))
            if p_deg >= 15.0:
                pitch_lbl = f"俯拍 +{int(round(p_deg))}°"
            elif p_deg <= -15.0:
                pitch_lbl = f"仰拍 {int(round(p_deg))}°"
            else:
                pitch_lbl = "平视 0°"
        else:
            pitch_lbl = "平视"

        angle_note = f"{angle_explicit}，" if angle_explicit else ""
        title = str(raw_op.get("title") or f"{base_title} · {yaw_lbl}{pitch_lbl}")[:200]
        prompt = (
            f"{base_prompt} · [多角度重拍：{angle_note}机位水平{yaw_lbl}，{pitch_lbl}视角，{scale_lbl}景别，"
            f"严格保持参考图人物五官、服装、材质与光影风格完全一致{extra_s}]"
        )
        return title, prompt, params_patch

    if mode == "relight":
        lighting_alias = str(raw_op.get("lighting") or raw_op.get("light_style") or "").strip()
        has_explicit_coords = (
            raw_op.get("light_x") is not None
            or raw_op.get("lightX") is not None
            or raw_op.get("light_y") is not None
            or raw_op.get("lightY") is not None
        )
        lx = max(0.0, min(1.0, _safe_float(raw_op.get("light_x", raw_op.get("lightX")), 0.3)))
        ly = max(0.0, min(1.0, _safe_float(raw_op.get("light_y", raw_op.get("lightY")), 0.25)))
        warmth = max(-100.0, min(100.0, _safe_float(raw_op.get("warmth"), 25.0)))
        rim = max(0.0, min(100.0, _safe_float(raw_op.get("rim_light", raw_op.get("rimLight")), 35.0)))
        dir_explicit = str(raw_op.get("direction") or raw_op.get("light_direction") or "").strip()
        dir_desc = dir_explicit or (
            f"{'左侧' if lx < 0.4 else ('右侧' if lx > 0.6 else '正面')}"
            f"{'顶光' if ly < 0.4 else ('底光' if ly > 0.7 else '柔光')}"
        )
        temp_desc = (
            lighting_alias
            or ("暖金色调" if warmth > 15 else ("清冷蓝调" if warmth < -15 else "自然中性色温"))
        )
        title = str(raw_op.get("title") or f"{base_title} · AI重打光")[:200]
        extra_s = f"，{extra}" if extra else ""
        if lighting_alias and not dir_explicit and not has_explicit_coords:
            light_spec = f"{lighting_alias}"
            if raw_op.get("rim_light") is not None or raw_op.get("rimLight") is not None:
                light_spec += f"，轮廓光强度 {int(round(rim))}%"
        else:
            light_spec = f"{dir_desc}，{temp_desc}，轮廓光强度 {int(round(rim))}%"
        prompt = (
            f"{base_prompt} · [AI 重新打光：{light_spec}，"
            f"保留参考图构图、人物五官与主体材质结构不变，仅重塑画面光影层次与明暗反射{extra_s}]"
        )
        return title, prompt, params_patch

    if mode == "erase":
        erase_desc = (
            str(raw_op.get("erase_target") or raw_op.get("description") or extra or "").strip()
            or "涂抹/指定区域的多余元素"
        )
        title = str(raw_op.get("title") or f"{base_title} · 智能擦除")[:200]
        prompt = (
            f"{base_prompt} · [智能擦除：精准移除{erase_desc}，并用周围背景环境纹理自然无缝修补，"
            "严格保持画面其余主体与构图细节完全不变]"
        )
        if str(raw_op.get("mask_url") or "").strip():
            params_patch["mask_url"] = str(raw_op["mask_url"]).strip()
        if isinstance(raw_op.get("mask_bbox_pct"), dict):
            params_patch["mask_bbox_pct"] = dict(raw_op["mask_bbox_pct"])
        elif raw_op.get("region_norm") is not None:
            rn = raw_op.get("region_norm")
            if isinstance(rn, dict):
                if "w" in rn or "h" in rn:
                    bx = _safe_float(rn.get("x"), 0.0)
                    by = _safe_float(rn.get("y"), 0.0)
                    bw = _safe_float(rn.get("w"), 0.0)
                    bh = _safe_float(rn.get("h"), 0.0)
                    scale = 100.0 if max(bx, by, bw, bh) <= 1.0 else 1.0
                    params_patch["mask_bbox_pct"] = {
                        "x": round(max(0.0, min(100.0, bx * scale)), 2),
                        "y": round(max(0.0, min(100.0, by * scale)), 2),
                        "w": round(max(0.0, min(100.0, bw * scale)), 2),
                        "h": round(max(0.0, min(100.0, bh * scale)), 2),
                    }
                elif ("x0" in rn and "x1" in rn) or ("x1" in rn and "x2" in rn):
                    if "x2" in rn:
                        rx0, ry0 = _safe_float(rn.get("x1"), 0.0), _safe_float(rn.get("y1"), 0.0)
                        rx1, ry1 = _safe_float(rn.get("x2"), 1.0), _safe_float(rn.get("y2"), 1.0)
                    else:
                        rx0, ry0 = _safe_float(rn.get("x0"), 0.0), _safe_float(rn.get("y0"), 0.0)
                        rx1, ry1 = _safe_float(rn.get("x1"), 1.0), _safe_float(rn.get("y1"), 1.0)
                    scale = 100.0 if max(rx0, ry0, rx1, ry1) <= 1.0 else 1.0
                    x0_p = round(max(0.0, min(100.0, rx0 * scale)), 2)
                    y0_p = round(max(0.0, min(100.0, ry0 * scale)), 2)
                    x1_p = round(max(x0_p, min(100.0, rx1 * scale)), 2)
                    y1_p = round(max(y0_p, min(100.0, ry1 * scale)), 2)
                    params_patch["mask_bbox_pct"] = {
                        "x": x0_p,
                        "y": y0_p,
                        "w": round(x1_p - x0_p, 2),
                        "h": round(y1_p - y0_p, 2),
                    }
            elif isinstance(rn, (list, tuple)) and len(rn) == 4:
                a, b, c, d = (_safe_float(v, 0.0) for v in rn)
                scale = 100.0 if max(a, b, c, d) <= 1.0 else 1.0
                x0_p = round(max(0.0, min(100.0, a * scale)), 2)
                y0_p = round(max(0.0, min(100.0, b * scale)), 2)
                x1_p = round(max(x0_p, min(100.0, c * scale)), 2)
                y1_p = round(max(y0_p, min(100.0, d * scale)), 2)
                params_patch["mask_bbox_pct"] = {
                    "x": x0_p,
                    "y": y0_p,
                    "w": round(x1_p - x0_p, 2),
                    "h": round(y1_p - y0_p, 2),
                }
        return title, prompt, params_patch

    if mode == "outpaint":
        eff_outpaint_ratio = str(params_patch.get("ratio") or explicit_op_ratio or "16:9").strip()
        params_patch["ratio"] = eff_outpaint_ratio
        if str(raw_op.get("mask_url") or "").strip():
            params_patch["mask_url"] = str(raw_op["mask_url"]).strip()
        if isinstance(raw_op.get("mask_bbox_pct"), dict):
            params_patch["mask_bbox_pct"] = dict(raw_op["mask_bbox_pct"])
        title = str(raw_op.get("title") or f"{base_title} · 扩图 {eff_outpaint_ratio}")[:200]
        extra_s = f"，{extra}" if extra else ""
        prompt = (
            f"{base_prompt} · [智能扩图：保持原图主体、人物五官与核心构图细节不变，"
            f"向四周自然延展补全至 {eff_outpaint_ratio} 画幅背景环境，边缘透视、光影与画风无缝衔接{extra_s}]"
        )
        return title, prompt, params_patch

    # `cutout`
    title = str(raw_op.get("title") or f"{base_title} · 透明抠图")[:200]
    prompt = extra or "保留参考图主体完整轮廓、细节与发丝边缘，精准去除背景输出纯透明底 PNG"
    params_patch["transparent_bg"] = True
    params_patch["background"] = "transparent"
    params_patch["cutout"] = True
    return title, prompt, params_patch


def _sanitize_production_bible_merge(
    prev_bible: dict[str, Any] | None,
    raw_op: dict[str, Any],
    *,
    preset_fields: dict[str, str] | None = None,
    new_preset_style_id: str | None = None,
    new_preset_format_id: str | None = None,
    overwrite_preset: bool = False,
) -> dict[str, Any]:
    """Merge & sanitize canvas/project `ProductionBible` via `sanitize_production_bible` \
(normalizing synonyms before merge and cleanly rotating preset-derived fields)."""
    from app.agents.character_cards import sanitize_production_bible

    prev_sanitized = sanitize_production_bible(prev_bible) if isinstance(prev_bible, dict) else None
    candidate: dict[str, Any] = copy.deepcopy(prev_sanitized) if isinstance(prev_sanitized, dict) else {}

    prev_managed: set[str] = {
        str(k).strip()
        for k in list((prev_sanitized or {}).get("preset_managed_keys") or [])
        if str(k or "").strip()
    }
    has_new_preset = bool(
        preset_fields is not None
        or new_preset_style_id is not None
        or new_preset_format_id is not None
    )
    if has_new_preset and prev_managed:
        for stale_k in prev_managed:
            if stale_k == "default_ratio":
                candidate[stale_k] = None
            elif stale_k in ("visual_style", "negative_constraints", "audio_pacing"):
                candidate[stale_k] = ""
            else:
                candidate.pop(stale_k, None)

    new_managed: set[str] = set() if has_new_preset else set(prev_managed)
    if preset_fields:
        for pk, pv in preset_fields.items():
            if not pv:
                continue
            existing_val = candidate.get(pk)
            if overwrite_preset or existing_val in (None, "", [], {}):
                candidate[pk] = pv
                new_managed.add(pk)

    if new_preset_style_id is not None:
        if new_preset_style_id:
            candidate["preset_style_id"] = new_preset_style_id
        else:
            candidate.pop("preset_style_id", None)
    if new_preset_format_id is not None:
        if new_preset_format_id:
            candidate["preset_format_id"] = new_preset_format_id
        else:
            candidate.pop("preset_format_id", None)

    # Normalize ALL synonym keys in `raw_op` to canonical keys BEFORE merging so updates via
    # synonym keys (`style`, `art_style`, `negative_prompt`, `forbidden`, `taboos`, `sound`,
    # `music_style`, `ratio`, `aspect_ratio`) cleanly override stale canonical values!
    _SYNONYM_TO_CANONICAL: dict[str, str] = {
        "ratio": "default_ratio",
        "aspect_ratio": "default_ratio",
        "art_style": "visual_style",
        "style": "visual_style",
        "negative_prompt": "negative_constraints",
        "forbidden": "negative_constraints",
        "taboos": "negative_constraints",
        "sound": "audio_pacing",
        "music_style": "audio_pacing",
    }
    _OP_CONTROL_KEYS = {
        "op",
        "type",
        "scope",
        "style_id",
        "format_id",
        "overwrite_preset",
        "preset_style_id",
        "preset_format_id",
        "preset_managed_keys",
    }
    normalized_updates: dict[str, Any] = {}
    for k, v in raw_op.items():
        if k in _OP_CONTROL_KEYS or v is None:
            continue
        k_low = str(k).strip().lower()
        if k_low in _OP_CONTROL_KEYS:
            continue
        canonical_k = _SYNONYM_TO_CANONICAL.get(k_low)
        if canonical_k is not None:
            # Explicit canonical key in `raw_op` wins over a synonym in the same op
            if raw_op.get(canonical_k) is not None:
                continue
            target_k = canonical_k
        else:
            target_k = k
        if target_k == "negative_constraints" and isinstance(v, (list, tuple)):
            normalized_updates[target_k] = "；".join(
                str(x).strip() for x in v if str(x or "").strip()
            )
        else:
            normalized_updates[target_k] = v

    for k, v in normalized_updates.items():
        candidate[k] = v
        # Explicit caller/user field is no longer auto-managed by preset rotation
        k_clean_low = str(k).strip().lower()
        new_managed.discard(k_clean_low)
        new_managed.discard(str(k).strip())
        if k_clean_low == "default_ratio":
            new_managed.discard("fallback_default_ratio")

    if new_managed:
        candidate["preset_managed_keys"] = sorted(new_managed)
    else:
        candidate.pop("preset_managed_keys", None)

    now_iso = datetime.now(UTC).isoformat()
    candidate["updated_at"] = now_iso
    sanitized = sanitize_production_bible(candidate)
    if sanitized is None:
        return {
            "default_ratio": "16:9",
            "visual_style": "",
            "negative_constraints": "",
            "audio_pacing": "",
            "preset_managed_keys": ["default_ratio", "fallback_default_ratio"],
            "updated_at": now_iso,
        }
    had_ratio_before_fallback = bool(sanitized.get("default_ratio"))
    if not had_ratio_before_fallback:
        sanitized["default_ratio"] = "16:9"
        cur_managed = {
            str(mk).strip()
            for mk in list(sanitized.get("preset_managed_keys") or [])
            if str(mk or "").strip()
        }
        cur_managed.update(("default_ratio", "fallback_default_ratio"))
        sanitized["preset_managed_keys"] = sorted(cur_managed)
    sanitized["updated_at"] = now_iso
    return sanitized


def _sort_storyboard_video_nodes(
    vnodes: list[CanvasNode],
    all_edges: list[CanvasEdge],
    removed_edge_ids: set[str] | None = None,
) -> list[CanvasNode]:
    """Order storyboard video clips by connected DAG topological precedence + row-major `(round(y / 80), x)`."""
    if len(vnodes) <= 1:
        return list(vnodes)
    rem_e = removed_edge_ids or set()
    vid_set = {v.id for v in vnodes}
    vid_by_id = {v.id: v for v in vnodes}

    raw_adj: dict[str, list[str]] = defaultdict(list)
    for e in all_edges:
        if e.id in rem_e or e.source_node_id == e.target_node_id:
            continue
        raw_adj[e.source_node_id].append(e.target_node_id)

    # Bounded BFS reachability (catches both direct `v1 -> v2` and 2-hop `v1 -> frame_img -> v2` chains!)
    vid_adj: dict[str, set[str]] = defaultdict(set)
    indeg: dict[str, int] = {v.id: 0 for v in vnodes}
    for v in vnodes:
        q: deque[tuple[str, int]] = deque([(nxt, 1) for nxt in raw_adj.get(v.id, [])])
        seen_hop: set[str] = {v.id}
        while q:
            cur_id, depth = q.popleft()
            if cur_id in seen_hop or depth > 4:
                continue
            seen_hop.add(cur_id)
            if cur_id in vid_set:
                if cur_id not in vid_adj[v.id]:
                    vid_adj[v.id].add(cur_id)
                    indeg[cur_id] += 1
                continue
            for nxt in raw_adj.get(cur_id, []):
                if nxt not in seen_hop:
                    q.append((nxt, depth + 1))

    def _row_major_key(nd: CanvasNode) -> tuple[int, float, str]:
        return (round(float(nd.position_y) / 80.0), float(nd.position_x), nd.id)

    heap: list[tuple[tuple[int, float, str], str]] = [
        (_row_major_key(v), v.id) for v in vnodes if indeg[v.id] == 0
    ]
    heapq.heapify(heap)
    ordered: list[CanvasNode] = []
    visited: set[str] = set()

    while heap:
        _, vid = heapq.heappop(heap)
        if vid in visited:
            continue
        visited.add(vid)
        ordered.append(vid_by_id[vid])
        for nxt_vid in vid_adj[vid]:
            indeg[nxt_vid] -= 1
            if indeg[nxt_vid] == 0 and nxt_vid not in visited:
                heapq.heappush(heap, (_row_major_key(vid_by_id[nxt_vid]), nxt_vid))

    if len(ordered) < len(vnodes):
        rem_nodes = [v for v in vnodes if v.id not in visited]
        rem_nodes.sort(key=_row_major_key)
        ordered.extend(rem_nodes)
    return ordered


def _resolve_split_grid_refs(
    ref: str | None,
    refs: list[str],
    group_ref: str | None,
) -> tuple[list[str | None], str | None]:
    """Resolve consistent `(tile_refs, eff_group_ref)` across Stage A, Stage B, and Stage C for `split_grid`."""
    clean_ref = (ref or "").strip() or None
    clean_grp_ref = (group_ref or "").strip() or None
    if refs:
        eff_grp = clean_grp_ref if clean_grp_ref is not None else clean_ref
        return list(refs), eff_grp
    tile_refs: list[str | None] = [clean_ref] if clean_ref is not None else []
    return tile_refs, clean_grp_ref


def _sort_storyboard_video_specs(
    vspecs: list[dict[str, Any]],
    sim_edges: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Order Stage A virtual/DB video clip specs by DAG reachability + row-major `(round(y / 80), x)`."""
    if len(vspecs) <= 1:
        return list(vspecs)
    vid_set = {str(v["id"]) for v in vspecs}
    vid_by_id = {str(v["id"]): v for v in vspecs}

    raw_adj: dict[str, list[str]] = defaultdict(list)
    for e in sim_edges:
        u = str(e.get("source_node_id") or "")
        v = str(e.get("target_node_id") or "")
        if u and v and u != v:
            raw_adj[u].append(v)

    vid_adj: dict[str, set[str]] = defaultdict(set)
    indeg: dict[str, int] = {str(v["id"]): 0 for v in vspecs}
    for v in vspecs:
        vid0 = str(v["id"])
        q: deque[tuple[str, int]] = deque([(nxt, 1) for nxt in raw_adj.get(vid0, [])])
        seen_hop: set[str] = {vid0}
        while q:
            cur_id, depth = q.popleft()
            if cur_id in seen_hop or depth > 4:
                continue
            seen_hop.add(cur_id)
            if cur_id in vid_set:
                if cur_id not in vid_adj[vid0]:
                    vid_adj[vid0].add(cur_id)
                    indeg[cur_id] += 1
                continue
            for nxt in raw_adj.get(cur_id, []):
                if nxt not in seen_hop:
                    q.append((nxt, depth + 1))

    def _row_major_spec_key(sp: dict[str, Any]) -> tuple[int, float, str]:
        return (
            round(_safe_float(sp.get("position_y"), 0.0) / 80.0),
            _safe_float(sp.get("position_x"), 0.0),
            str(sp["id"]),
        )

    heap: list[tuple[tuple[int, float, str], str]] = [
        (_row_major_spec_key(v), str(v["id"])) for v in vspecs if indeg[str(v["id"])] == 0
    ]
    heapq.heapify(heap)
    ordered: list[dict[str, Any]] = []
    visited: set[str] = set()

    while heap:
        _, vid = heapq.heappop(heap)
        if vid in visited:
            continue
        visited.add(vid)
        ordered.append(vid_by_id[vid])
        for nxt_vid in vid_adj[vid]:
            indeg[nxt_vid] -= 1
            if indeg[nxt_vid] == 0 and nxt_vid not in visited:
                heapq.heappush(heap, (_row_major_spec_key(vid_by_id[nxt_vid]), nxt_vid))

    if len(ordered) < len(vspecs):
        rem_specs = [v for v in vspecs if str(v["id"]) not in visited]
        rem_specs.sort(key=_row_major_spec_key)
        ordered.extend(rem_specs)
    return ordered


async def _stage_a_and_b_prepare_media(
    *,
    deps: AgentDeps,
    executable_ops: list[dict[str, Any]],
    was_in_tx_at_entry: bool,
    preflight_remote_urls: dict[str, bool] | None = None,
) -> tuple[dict[int, dict[str, Any]], list[str]]:
    """Run Stage A (short read pre-flight, releasing DB read tx) + Stage B (lock-free worker-thread media I/O)."""
    from app.api.deps import has_canvas_access
    from app.api.v1.teams import get_user_accessible_team_ids
    from app.core.user_credentials import resolve_user_registry
    from app.services.audio_clip import (
        _run_audio_concat_sync,
        _run_audio_process_sync,
        _run_extract_audio_from_video_sync,
        probe_audio_duration_sync,
    )
    from app.services.image_studio import (
        MAX_STUDIO_IMAGE_PIXELS,
        SubprocessCancelToken,
        activate_subprocess_cancel_token,
        load_studio_media_bytes_sync,
        load_studio_media_to_path_sync,
        parse_grid_spec,
        process_image_studio_sync,
        reset_subprocess_cancel_token,
    )
    from app.services.rough_cut import _is_svg_output, render_rough_cut_media_sync
    from app.services.video_clip import (
        _run_video_clips_pipeline_sync,
        extract_video_frame_sync,
        is_svg_video_output,
        probe_video_stream_sync,
    )

    _ = was_in_tx_at_entry
    db = deps.db
    staged_media: dict[int, dict[str, Any]] = {}
    all_uploaded_keys: list[str] = []

    async def _release_clean_read_tx() -> None:
        await release_readonly_tx(db)

    # ---------------- STAGE A: Short Read Pre-Flight ----------------
    canvas = await db.scalar(select(Canvas).where(Canvas.id == deps.canvas_id))
    if canvas is None:
        await _release_clean_read_tx()
        return {}, []

    stage_a_nodes = list(
        (
            await db.scalars(
                select(CanvasNode)
                .where(CanvasNode.canvas_id == deps.canvas_id)
                .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
            )
        ).all()
    )
    stage_a_edges = list(
        (await db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == deps.canvas_id))).all()
    )

    sim_aliases = AliasRegistry()
    sim_aliases.restore(copy.deepcopy(deps.aliases.snapshot()))
    for nd in stage_a_nodes:
        sim_aliases.register_node(nd)

    # Lightweight read-only views of nodes & edges in Stage A; only `_clone_vspec` copies nodes actually
    # referenced/mutated by ops (avoiding O(N_canvas) deep copies of multi-version `output` arrays!).
    virtual_nodes: dict[str, dict[str, Any]] = {}
    for nd in stage_a_nodes:
        out_d = nd.output if isinstance(nd.output, dict) else {}
        cfg_d = nd.config if isinstance(nd.config, dict) else {}
        virtual_nodes[nd.id] = {
            "id": nd.id,
            "ref": None,
            "from_stage_b_ref": None,
            "from_stage_b_tl_ref": None,
            "source_op_idx": None,
            "source_sub_idx": 0,
            "node_type": nd.node_type,
            "status": str(nd.status or "idle"),
            "title": nd.title or nd.node_type,
            "is_group": is_group_node(nd),
            "position_x": float(nd.position_x),
            "position_y": float(nd.position_y),
            "url": str(out_d.get("url") or "").strip(),
            "object_key": str(out_d.get("object_key") or "").strip() or None,
            "mime_type": str(out_d.get("mime_type") or "").strip(),
            "last_frame_url": str(out_d.get("last_frame_url") or "").strip(),
            "text": str(out_d.get("text") or "").strip(),
            "transcript": str(out_d.get("transcript") or "").strip(),
            "prompt": str(cfg_d.get("prompt") or "").strip(),
            "output": out_d,
            "config": cfg_d,
            "orm_node": nd,
            "auth_orm_node": nd,
        }

    sim_edges: list[dict[str, Any]] = [
        {
            "id": e.id,
            "source_node_id": e.source_node_id,
            "target_node_id": e.target_node_id,
            "edge_meta": dict(e.edge_meta or {}),
        }
        for e in stage_a_edges
    ]
    sim_removed_ids: set[str] = set()
    stage_a_jobs: dict[int, dict[str, Any]] = {}

    stage_a_accessible_tids: set[str] | None = None
    has_loaded_tids = False
    cached_asr_models: Any = None
    has_loaded_asr_models = False

    async def _get_stage_a_accessible_tids() -> set[str] | None:
        nonlocal stage_a_accessible_tids, has_loaded_tids
        if not has_loaded_tids:
            has_loaded_tids = True
            if deps.requester_user_id:
                stage_a_accessible_tids = await get_user_accessible_team_ids(
                    db, deps.requester_user_id
                )
        return stage_a_accessible_tids

    def _clone_vspec(sp: dict[str, Any]) -> dict[str, Any]:
        cloned = dict(sp)
        raw_out = dict(sp.get("output") or {})
        raw_vers = raw_out.pop("versions", None)
        cloned_out = copy.deepcopy(raw_out)
        if raw_vers is not None:
            cloned_out["versions"] = raw_vers
        cloned["output"] = cloned_out
        cloned["config"] = copy.deepcopy(dict(sp.get("config") or {}))
        return cloned

    def _register_virtual_spec(vspec: dict[str, Any], *, ref: str | None = None) -> None:
        vid = str(vspec["id"])
        virtual_nodes[vid] = vspec
        if vid not in sim_aliases.id_to_alias:
            sim_aliases.id_to_alias[vid] = vid
            sim_aliases.alias_to_id[vid] = vid
        if vid not in sim_aliases.node_order:
            sim_aliases.node_order.append(vid)
        sim_aliases.id_to_title[vid] = str(vspec.get("title") or vspec.get("node_type") or "").strip()
        if ref and ref.strip():
            r_clean = ref.strip()
            vspec["ref"] = r_clean
            sim_aliases.bind_ref(r_clean, vid)
            virtual_nodes[r_clean] = vspec

    def _sim_resolve_spec(token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        tok = str(token).strip()
        if tok in virtual_nodes:
            sp = virtual_nodes[tok]
            return None if str(sp.get("id") or "") in sim_removed_ids else sp
        nid = sim_aliases.resolve(tok, preferred_ids=deps.selected_node_ids or None)
        if nid and nid not in sim_removed_ids and nid in virtual_nodes:
            return virtual_nodes[nid]
        return None

    def _sim_spec_has_content(sp: dict[str, Any]) -> bool:
        if sp.get("is_group"):
            return False
        if sp.get("url") or sp.get("text") or sp.get("from_stage_b_ref"):
            return True
        if list((sp.get("output") or {}).get("versions") or []):
            return True
        return False

    def _sim_remove_node_id(rid: str) -> None:
        nonlocal sim_edges
        sim_removed_ids.add(rid)
        removed_sp = virtual_nodes.pop(rid, None)
        if removed_sp is not None and removed_sp.get("ref"):
            ref_k = str(removed_sp["ref"])
            if virtual_nodes.get(ref_k) is removed_sp:
                virtual_nodes.pop(ref_k, None)
        if hasattr(sim_aliases, "unregister_node"):
            sim_aliases.unregister_node(rid)
        for gk, gv in list(virtual_nodes.items()):
            if gv.get("is_group") and gk == str(gv.get("id") or ""):
                mids_g = [str(m) for m in list((gv.get("config") or {}).get("member_node_ids") or [])]
                if rid in mids_g:
                    upd_gv = _clone_vspec(gv)
                    upd_gv["config"]["member_node_ids"] = [m for m in mids_g if m != rid]
                    virtual_nodes[gk] = upd_gv
                    if upd_gv.get("ref"):
                        virtual_nodes[str(upd_gv["ref"])] = upd_gv
        sim_edges = [
            e
            for e in sim_edges
            if e["source_node_id"] != rid and e["target_node_id"] != rid
        ]

    async def _verify_stage_a_url_or_key_authorized(
        url: str,
        object_key: str | None,
        auth_node: Any,
    ) -> str | None:
        _ = auth_node
        clean_u = str(url or "").strip()
        raw_ok = str(object_key or "").strip() if object_key is not None else ""
        is_int_u = bool(clean_u and is_internal_storage_url(clean_u, storage=deps.storage))
        if not raw_ok and not is_int_u:
            return None

        cands: list[str] = []
        if raw_ok:
            norm_ok = extract_storage_object_key(object_key=raw_ok, storage=deps.storage)
            if norm_ok is None:
                return "拒绝越界或非法存储路径访问"
            cands.append(norm_ok)
        if is_int_u:
            norm_u = extract_storage_object_key(clean_u, storage=deps.storage)
            if norm_u is None:
                return "拒绝越界或非法内部存储链接"
            cands.append(norm_u)

        local_root: Path | None = getattr(deps.storage, "root", None)
        root_resolved = local_root.resolve() if local_root is not None else None
        is_unowned_canvas = bool(not canvas.user_id and not canvas.team_id)
        allow_anon_same = bool(deps.requester_user_id is None or is_unowned_canvas)
        for cand_key in dict.fromkeys(cands):
            if normalize_storage_object_key(cand_key) is None:
                return "拒绝越界存储路径访问"
            if root_resolved is not None:
                if hasattr(deps.storage, "_resolve_safe_path"):
                    try:
                        deps.storage._resolve_safe_path(cand_key)  # type: ignore[attr-defined]
                    except ValueError:
                        return "拒绝越界存储路径访问"
                else:
                    try:
                        (root_resolved / cand_key).resolve().relative_to(root_resolved)
                    except ValueError:
                        return "拒绝越界存储路径访问"
            eff_req_uid = (
                None
                if (
                    cand_key.lower().startswith(f"canvas/{deps.canvas_id.lower()}/")
                    and is_unowned_canvas
                )
                else deps.requester_user_id
            )
            allowed = await is_storage_object_key_authorized(
                cand_key,
                db=db,
                requester_user_id=eff_req_uid,
                canvas_id=deps.canvas_id,
                allow_unauthenticated_same_canvas=allow_anon_same,
            )
            if not allowed:
                return "无权访问目标节点的本地媒体文件"
        return None

    async def _verify_stage_a_spec_authorized(
        sp: dict[str, Any],
        *,
        check_last_frame: bool = False,
    ) -> str | None:
        if sp.get("from_stage_b_ref"):
            return None
        auth_nd = sp.get("auth_orm_node") or sp.get("orm_node")
        err = await _verify_stage_a_url_or_key_authorized(
            str(sp.get("url") or ""),
            sp.get("object_key"),
            auth_nd,
        )
        if err:
            return err
        if check_last_frame and sp.get("last_frame_url"):
            lf_err = await _verify_stage_a_url_or_key_authorized(
                str(sp.get("last_frame_url") or ""),
                None,
                auth_nd,
            )
            if lf_err:
                return lf_err
        return None

    for idx, raw_op in enumerate(executable_ops):
        if not isinstance(raw_op, dict):
            continue
        op_name = str(raw_op.get("op") or raw_op.get("type") or "").strip().lower()

        if op_name == "create_node":
            ref = str(raw_op.get("ref") or "").strip() or None
            mod = str(raw_op.get("node_type") or raw_op.get("modality") or "text").strip().lower()
            if mod not in VALID_MODALITIES:
                continue
            v_url = ""
            v_key = None
            v_mime = ""
            v_asset_id = ""
            v_is_uploaded = False
            v_text = str(raw_op.get("text") or raw_op.get("content") or "").strip()
            direct_url_a, direct_key_a, direct_err_a = await _validate_create_node_direct_url(
                raw_op,
                modality=mod,
                deps=deps,
                db=db,
                preflight_remote_urls=preflight_remote_urls,
            )
            if direct_err_a is not None:
                continue
            if direct_url_a:
                v_url = direct_url_a
                v_key = direct_key_a
                v_mime = _infer_direct_url_mime_type(direct_url_a, mod)
                v_is_uploaded = True
            att_idx = raw_op.get("attachment_index")
            if att_idx is not None and not v_url:
                if isinstance(att_idx, bool):
                    continue
                try:
                    att_idx_int = int(att_idx)
                    if att_idx_int < 0 or att_idx_int >= len(deps.attachments):
                        continue
                    att = deps.attachments[att_idx_int]
                    v_url = str(att.get("url") or att.get("public_url") or "").strip()
                    v_asset_id = str(att.get("asset_id") or "").strip()
                    att_is_gen_a = bool(
                        str(att.get("source") or "").strip().lower() == "generated"
                        or str(att.get("generation_provider") or "").strip()
                        or str(att.get("vendor_task_id") or "").strip()
                        or bool(att.get("is_generated"))
                    )
                    if not att_is_gen_a:
                        v_is_uploaded = True
                except (ValueError, IndexError, TypeError):
                    continue
            ast_id = str(raw_op.get("asset_id") or "").strip()
            if ast_id and not v_url:
                ast = await db.get(Asset, ast_id)
                ast_canvas = (
                    await db.get(Canvas, ast.canvas_id)
                    if (ast is not None and ast.canvas_id and ast.canvas_id != canvas.id)
                    else (canvas if (ast is not None and ast.canvas_id == canvas.id) else None)
                )
                authorized_cids: set[str] = set()
                if (
                    ast_canvas is not None
                    and ast_canvas.id != canvas.id
                    and deps.requester_user_id
                    and await has_canvas_access(db, ast_canvas, deps.requester_user_id)
                ):
                    authorized_cids.add(ast_canvas.id)
                acc_tids = await _get_stage_a_accessible_tids()
                if ast is None or not _is_asset_authorized(
                    ast,
                    canvas=canvas,
                    requester_user_id=deps.requester_user_id,
                    asset_canvas=ast_canvas,
                    authorized_canvas_ids=authorized_cids,
                    accessible_team_ids=acc_tids,
                ):
                    continue
                ast_mod_a = str(ast.media_type or "").strip().lower()
                if ast_mod_a in VALID_MODALITIES and ast_mod_a != mod:
                    continue
                if not str(ast.public_url or "").startswith("node://"):
                    v_url = str(ast.public_url or "").strip()
                    v_key = str(ast.object_key or "").strip() or None
                v_asset_id = ast.id
                ast_meta = dict(ast.meta or {})
                if not v_text and ast_meta.get("text"):
                    v_text = str(ast_meta.get("text") or "").strip()
            v_out_a: dict[str, Any] = {
                "url": v_url,
                "object_key": v_key,
                "text": v_text,
                **({"mime_type": v_mime} if v_mime else {}),
                **({"asset_id": v_asset_id} if v_asset_id else {}),
            }
            v_cfg_a: dict[str, Any] = {
                "prompt": str(raw_op.get("prompt") or "").strip(),
                "params": dict(raw_op["params"])
                if isinstance(raw_op.get("params"), dict)
                else {},
            }
            if v_is_uploaded:
                _stamp_upload_provenance(v_cfg_a, v_out_a)
            vspec_new = {
                "id": f"virt_{idx}",
                "ref": ref,
                "from_stage_b_ref": None,
                "from_stage_b_tl_ref": None,
                "source_op_idx": idx,
                "source_sub_idx": 0,
                "node_type": mod,
                "status": "done" if (v_url or (mod == "text" and v_text)) else "idle",
                "title": str(raw_op.get("title") or mod),
                "is_group": False,
                "position_x": 180.0 + idx * 40.0,
                "position_y": 180.0,
                "url": v_url,
                "object_key": v_key,
                "mime_type": v_mime,
                "last_frame_url": "",
                "text": v_text,
                "transcript": "",
                "prompt": str(raw_op.get("prompt") or "").strip(),
                "output": v_out_a,
                "config": v_cfg_a,
                "orm_node": None,
                "auth_orm_node": None,
            }
            _register_virtual_spec(vspec_new, ref=ref)
            continue

        if op_name == "duplicate_node":
            src_sp = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if src_sp is not None and not src_sp["is_group"]:
                ref = str(raw_op.get("ref") or "").strip() or None
                dup_sp = _clone_vspec(src_sp)
                dup_sp["id"] = f"virt_{idx}"
                dup_sp["source_op_idx"] = idx
                dup_sp["source_sub_idx"] = 0
                dup_sp["title"] = str(raw_op.get("title") or f"{src_sp['title']} 副本")[:200]
                dup_sp["orm_node"] = None
                dup_sp["config"]["locked"] = False
                _register_virtual_spec(dup_sp, ref=ref)
            continue

        if op_name == "split_version":
            src_sp = _sim_resolve_spec(str(raw_op.get("target") or ""))
            ver_num = _safe_int(raw_op.get("version"), 1)
            if src_sp is not None and not src_sp["is_group"]:
                versions_sv = list((src_sp.get("output") or {}).get("versions") or [])
                chosen_sv = next(
                    (v for v in versions_sv if _safe_int(v.get("version"), 0) == ver_num),
                    None,
                )
                if isinstance(chosen_sv, dict):
                    ref = str(raw_op.get("ref") or "").strip() or None
                    sv_top_chosen = {
                        k: v for k, v in copy.deepcopy(chosen_sv).items() if k != "timeline_spec"
                    }
                    sv_out = {
                        **sv_top_chosen,
                        "active_version": 1,
                        "versions": [{**copy.deepcopy(chosen_sv), "version": 1}],
                    }
                    sv_cfg = {
                        **copy.deepcopy(dict(src_sp.get("config") or {})),
                        "prompt": str(chosen_sv.get("prompt") or ""),
                        "locked": False,
                    }
                    if isinstance(chosen_sv.get("timeline_spec"), dict):
                        sv_cfg["timeline_spec"] = {
                            **copy.deepcopy(chosen_sv["timeline_spec"]),
                            "revision": 1,
                        }
                    else:
                        sv_cfg.pop("timeline_spec", None)
                    sv_sp = {
                        "id": f"virt_{idx}",
                        "ref": ref,
                        "from_stage_b_ref": None,
                        "from_stage_b_tl_ref": None,
                        "source_op_idx": idx,
                        "source_sub_idx": 0,
                        "node_type": src_sp["node_type"],
                        "title": str(raw_op.get("title") or f"{src_sp['title']} v{ver_num}")[:200],
                        "is_group": False,
                        "position_x": _safe_float(src_sp.get("position_x"), 180.0) + 64.0,
                        "position_y": _safe_float(src_sp.get("position_y"), 180.0),
                        "url": str(chosen_sv.get("url") or "").strip(),
                        "object_key": str(chosen_sv.get("object_key") or "").strip() or None,
                        "mime_type": str(chosen_sv.get("mime_type") or "").strip(),
                        "last_frame_url": str(chosen_sv.get("last_frame_url") or "").strip(),
                        "text": str(chosen_sv.get("text") or "").strip(),
                        "transcript": str(chosen_sv.get("transcript") or "").strip(),
                        "prompt": str(chosen_sv.get("prompt") or "").strip(),
                        "output": sv_out,
                        "config": sv_cfg,
                        "orm_node": None,
                        "auth_orm_node": src_sp.get("auth_orm_node") or src_sp.get("orm_node"),
                    }
                    _register_virtual_spec(sv_sp, ref=ref)
            continue

        if op_name == "set_active_version":
            tsp_v = _sim_resolve_spec(str(raw_op.get("target") or ""))
            ver_num = _safe_int(raw_op.get("version"), 1)
            if tsp_v is not None and not tsp_v["is_group"]:
                if tsp_v.get("orm_node") is not None and (
                    await _check_node_writable(tsp_v["orm_node"], deps) is not None
                ):
                    continue
                versions_av = list((tsp_v.get("output") or {}).get("versions") or [])
                chosen_av = next(
                    (v for v in versions_av if _safe_int(v.get("version"), 0) == ver_num),
                    None,
                )
                if isinstance(chosen_av, dict):
                    upd_av = _clone_vspec(tsp_v)
                    out_av = upd_av["output"]
                    for k in VERSIONED_MEDIA_OUTPUT_KEYS:
                        if k in chosen_av:
                            out_av[k] = chosen_av[k]
                        else:
                            out_av.pop(k, None)
                    out_av["active_version"] = ver_num
                    upd_av["from_stage_b_ref"] = None
                    upd_av["from_stage_b_tl_ref"] = None
                    upd_av["url"] = str(out_av.get("url") or "").strip()
                    upd_av["object_key"] = str(out_av.get("object_key") or "").strip() or None
                    upd_av["mime_type"] = str(out_av.get("mime_type") or "").strip()
                    upd_av["last_frame_url"] = str(out_av.get("last_frame_url") or "").strip()
                    upd_av["text"] = str(out_av.get("text") or "").strip()
                    upd_av["transcript"] = str(out_av.get("transcript") or "").strip()
                    if str(chosen_av.get("prompt") or "").strip():
                        upd_av["config"]["prompt"] = str(chosen_av["prompt"])
                        upd_av["prompt"] = str(chosen_av["prompt"]).strip()
                    restored_tl_cfg = _restore_version_timeline_snapshot(
                        upd_av["config"], chosen_av
                    )
                    if restored_tl_cfg is not None:
                        upd_av["config"] = restored_tl_cfg
                    virtual_nodes[upd_av["id"]] = upd_av
                    if upd_av.get("ref"):
                        virtual_nodes[str(upd_av["ref"])] = upd_av
            continue

        if op_name == "update_node":
            tsp_u = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tsp_u is not None and not tsp_u["is_group"]:
                if tsp_u.get("orm_node") is not None and (
                    await _check_node_writable(tsp_u["orm_node"], deps) is not None
                ):
                    continue
                upd_u = _clone_vspec(tsp_u)
                if raw_op.get("title") is not None:
                    upd_u["title"] = str(raw_op["title"]).strip()[:200] or upd_u["title"]
                    sim_aliases.id_to_title[upd_u["id"]] = upd_u["title"]
                if raw_op.get("prompt") is not None:
                    upd_u["config"]["prompt"] = str(raw_op["prompt"])
                    upd_u["prompt"] = str(raw_op["prompt"]).strip()
                if isinstance(raw_op.get("params"), dict):
                    upd_u["config"]["params"] = {
                        **dict(upd_u["config"].get("params") or {}),
                        **dict(raw_op["params"]),
                    }
                new_txt_u = (
                    raw_op.get("text")
                    if raw_op.get("text") is not None
                    else raw_op.get("content")
                )
                if new_txt_u is not None and upd_u["node_type"] == "text":
                    upd_u["text"] = str(new_txt_u)
                    upd_u["output"]["text"] = str(new_txt_u)
                    upd_u["from_stage_b_ref"] = None
                virtual_nodes[upd_u["id"]] = upd_u
                if upd_u.get("ref"):
                    virtual_nodes[str(upd_u["ref"])] = upd_u
            continue

        if op_name == "group":
            raw_mems = _as_str_list(
                raw_op.get("members") if "members" in raw_op else raw_op.get("targets")
            )
            regroup_sim = bool(raw_op.get("regroup", False))
            grouped_owner: dict[str, str] = {}
            for v_nd in list(virtual_nodes.values()):
                if v_nd.get("is_group"):
                    for mid in list((v_nd.get("config") or {}).get("member_node_ids") or []):
                        grouped_owner[str(mid)] = str(v_nd["id"])
            sim_mids: list[str] = []
            for mtok in raw_mems:
                msp = _sim_resolve_spec(mtok)
                if msp is None or msp["is_group"]:
                    continue
                mid_s = str(msp["id"])
                old_gid = grouped_owner.get(mid_s)
                if old_gid is not None:
                    if not regroup_sim:
                        continue
                    old_gsp = virtual_nodes.get(old_gid)
                    if old_gsp is not None:
                        if old_gsp.get("orm_node") is not None and (
                            await _check_node_writable(old_gsp["orm_node"], deps) is not None
                        ):
                            continue
                        upd_og = _clone_vspec(old_gsp)
                        upd_og["config"]["member_node_ids"] = [
                            m
                            for m in list(upd_og["config"].get("member_node_ids") or [])
                            if str(m) != mid_s
                        ]
                        virtual_nodes[old_gid] = upd_og
                if mid_s not in sim_mids:
                    sim_mids.append(mid_s)
            if sim_mids:
                ref = str(raw_op.get("ref") or "").strip() or None
                g_title_sim = str(raw_op.get("title") or "新建组").strip()[:120]
                grp_sp = {
                    "id": f"virt_grp_{idx}",
                    "ref": ref,
                    "from_stage_b_ref": None,
                    "node_type": "text",
                    "title": g_title_sim,
                    "is_group": True,
                    "position_x": 0.0,
                    "position_y": 0.0,
                    "url": "",
                    "object_key": None,
                    "mime_type": "",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": {},
                    "config": {"is_group": True, "member_node_ids": sim_mids},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(grp_sp, ref=ref)
            continue

        if op_name == "update_group":
            gsp = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if gsp is not None and gsp["is_group"]:
                if gsp.get("orm_node") is not None and (
                    await _check_node_writable(gsp["orm_node"], deps) is not None
                ):
                    continue
                upd_g = _clone_vspec(gsp)
                cur_mids = [str(m) for m in list(upd_g["config"].get("member_node_ids") or [])]
                if raw_op.get("title") is not None:
                    upd_g["title"] = str(raw_op["title"]).strip()[:120]
                    sim_aliases.id_to_title[upd_g["id"]] = upd_g["title"]
                for tok in _as_str_list(raw_op.get("add_members")):
                    msp = _sim_resolve_spec(tok)
                    if msp and not msp["is_group"] and str(msp["id"]) not in cur_mids:
                        cur_mids.append(str(msp["id"]))
                rm_set = {
                    str(msp["id"])
                    for tok in _as_str_list(raw_op.get("remove_members"))
                    if (msp := _sim_resolve_spec(tok)) is not None
                }
                if rm_set:
                    cur_mids = [m for m in cur_mids if m not in rm_set]
                upd_g["config"]["member_node_ids"] = cur_mids
                virtual_nodes[upd_g["id"]] = upd_g
                if upd_g.get("ref"):
                    virtual_nodes[str(upd_g["ref"])] = upd_g
            continue

        if op_name == "ungroup":
            gsp = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if gsp is not None and gsp["is_group"]:
                if gsp.get("orm_node") is not None and (
                    await _check_node_writable(gsp["orm_node"], deps) is not None
                ):
                    continue
                _sim_remove_node_id(str(gsp["id"]))
            continue

        if op_name == "delete_nodes":
            raw_del_toks = _as_str_list(
                raw_op.get("targets") if "targets" in raw_op else raw_op.get("target")
            )
            del_members_sim = bool(raw_op.get("delete_members", False))
            resolved_del_specs: list[dict[str, Any]] = []
            seen_del_res: set[str] = set()
            for dtok in raw_del_toks:
                dsp = _sim_resolve_spec(dtok)
                if dsp is not None and str(dsp["id"]) not in seen_del_res:
                    seen_del_res.add(str(dsp["id"]))
                    resolved_del_specs.append(dsp)
            resolved_del_specs.sort(key=lambda sp_item: 0 if sp_item.get("is_group") else 1)

            # Mirror Stage C same-run scratch silent-delete predicate so `virtual_nodes`/`sim_edges` stay aligned!
            run_created_ids_sim: set[str] = {
                str(e.get("node_id") or "").strip()
                for e in list(deps.changeset or [])
                if isinstance(e, dict)
                and e.get("kind") == "create_node"
                and str(e.get("node_id") or "").strip()
            }
            for vk_sim, vsp_sim in virtual_nodes.items():
                vid_sim = str(vsp_sim.get("id") or "")
                if vid_sim and vk_sim == vid_sim and vid_sim.startswith("virt_"):
                    run_created_ids_sim.add(vid_sim)
            run_generated_ids_sim: set[str] = {
                str(e.get("node_id") or "").strip()
                for e in list(deps.changeset or [])
                if isinstance(e, dict)
                and e.get("kind") == "generate"
                and str(e.get("node_id") or "").strip()
            }
            last_agent_ver_sim: dict[str, int] = {}
            last_agent_ts_sim: dict[str, str] = {}
            for cs_e_sim in list(deps.changeset or []):
                if not isinstance(cs_e_sim, dict):
                    continue
                cnid_s = str(cs_e_sim.get("node_id") or "").strip()
                if not cnid_s:
                    continue
                if cs_e_sim.get("after_version") is not None:
                    last_agent_ver_sim[cnid_s] = _safe_int(cs_e_sim.get("after_version"), 1)
                if cs_e_sim.get("after_updated_at"):
                    last_agent_ts_sim[cnid_s] = str(cs_e_sim["after_updated_at"])

            writable_sim_map: dict[str, dict[str, Any]] = {}
            cand_scratch_db_ids_sim: set[str] = set()
            for dsp in resolved_del_specs:
                did = str(dsp["id"])
                if did in sim_removed_ids:
                    continue
                if dsp.get("orm_node") is not None and (
                    await _check_node_writable(dsp["orm_node"], deps) is not None
                ):
                    continue
                writable_sim_map[did] = dsp
                if dsp.get("is_group"):
                    if del_members_sim:
                        for mid in list((dsp.get("config") or {}).get("member_node_ids") or []):
                            msp = _sim_resolve_spec(str(mid))
                            if msp is None:
                                continue
                            mid_s = str(msp["id"])
                            if msp.get("orm_node") is not None and (
                                await _check_node_writable(msp["orm_node"], deps) is not None
                            ):
                                continue
                            writable_sim_map[mid_s] = msp
                            if mid_s in run_created_ids_sim and not mid_s.startswith("virt_"):
                                cand_scratch_db_ids_sim.add(mid_s)
                elif did in run_created_ids_sim and not did.startswith("virt_"):
                    cand_scratch_db_ids_sim.add(did)

            completed_task_nids_sim: set[str] = set()
            card_source_nids_sim: set[str] = set()
            if cand_scratch_db_ids_sim or any(
                k.startswith("virt_") for k in writable_sim_map
            ):
                if cand_scratch_db_ids_sim:
                    completed_task_nids_sim = {
                        str(nid_t)
                        for nid_t in (
                            await db.scalars(
                                select(TaskItem.target_node_id).where(
                                    TaskItem.canvas_id == deps.canvas_id,
                                    TaskItem.target_node_id.in_(list(cand_scratch_db_ids_sim)),
                                    TaskItem.status == "completed",
                                )
                            )
                        ).all()
                        if nid_t
                    }
                fld_cards_sim: list[dict[str, Any]] = []
                if canvas.folder_id:
                    from app.models.folder import CanvasFolder

                    fld_sim = await db.get(CanvasFolder, canvas.folder_id)
                    if fld_sim is not None:
                        fld_cards_sim = list((fld_sim.settings or {}).get("character_cards") or [])
                card_source_nids_sim = _collect_character_card_source_node_ids(
                    canvas, fld_cards_sim
                )

            def _sim_collect_active_tl_refs(exclude_id: str) -> set[str]:
                from app.services.timeline_spec import (
                    collect_timeline_media_refs,
                    normalize_timeline_spec,
                )

                refs_out: set[str] = set()
                seen_v: set[str] = set()
                for vk, vsp in virtual_nodes.items():
                    vid_k = str(vsp.get("id") or "")
                    if (
                        not vid_k
                        or vk != vid_k
                        or vid_k in seen_v
                        or vid_k in sim_removed_ids
                        or vid_k == exclude_id
                        or vsp.get("is_group")
                    ):
                        continue
                    seen_v.add(vid_k)
                    raw_tl = (vsp.get("config") or {}).get("timeline_spec")
                    if not isinstance(raw_tl, dict):
                        continue
                    try:
                        tl_sp, _ = normalize_timeline_spec(raw_tl)
                        for mr in collect_timeline_media_refs(tl_sp):
                            if mr.node_id:
                                refs_out.add(str(mr.node_id))
                        if tl_sp.subtitle and tl_sp.subtitle.source_node_id:
                            refs_out.add(str(tl_sp.subtitle.source_node_id))
                    except Exception:
                        for lk in ("video_clips", "voice_clips", "sfx_clips"):
                            for it in list(raw_tl.get(lk) or []):
                                if isinstance(it, dict) and it.get("node_id"):
                                    refs_out.add(str(it["node_id"]))
                        bgm_d = raw_tl.get("bgm")
                        if isinstance(bgm_d, dict) and bgm_d.get("node_id"):
                            refs_out.add(str(bgm_d["node_id"]))
                        sub_d = raw_tl.get("subtitle")
                        if isinstance(sub_d, dict) and sub_d.get("source_node_id"):
                            refs_out.add(str(sub_d["source_node_id"]))
                return refs_out

            def _sim_passes_non_edge_scratch_guards(
                sp_chk: dict[str, Any],
                _created_sim: set[str] = run_created_ids_sim,
                _gen_sim: set[str] = run_generated_ids_sim,
                _done_sim: set[str] = completed_task_nids_sim,
                _ver_sim: dict[str, int] = last_agent_ver_sim,
                _ts_sim: dict[str, str] = last_agent_ts_sim,
                _card_sim: set[str] = card_source_nids_sim,
            ) -> bool:
                sid = str(sp_chk["id"])
                if sid not in _created_sim:
                    return False
                if sid in _gen_sim or sid in _done_sim:
                    return False
                out_c = dict(sp_chk.get("output") or {})
                cfg_c = dict(sp_chk.get("config") or {})
                if str(out_c.get("vendor_task_id") or "").strip() or str(
                    out_c.get("generation_provider") or ""
                ).strip():
                    return False
                for v_it in list(out_c.get("versions") or []):
                    if isinstance(v_it, dict) and (
                        str(v_it.get("vendor_task_id") or "").strip()
                        or str(v_it.get("generation_provider") or "").strip()
                    ):
                        return False
                if bool(cfg_c.get("locked")):
                    return False
                orm_c = sp_chk.get("orm_node")
                if orm_c is not None and not sid.startswith("virt_"):
                    if orm_c.execution_mode == "manual" or sid in (deps.active_node_ids or set()):
                        return False
                    exp_v = _ver_sim.get(sid)
                    if exp_v is not None and int(orm_c.version or 1) != exp_v:
                        return False
                    exp_ts = _ts_sim.get(sid)
                    if exp_ts and orm_c.updated_at is not None:
                        try:
                            cur_dt = orm_c.updated_at
                            if cur_dt.tzinfo is None:
                                cur_dt = cur_dt.replace(tzinfo=UTC)
                            exp_dt = datetime.fromisoformat(exp_ts.replace("Z", "+00:00"))
                            if exp_dt.tzinfo is None:
                                exp_dt = exp_dt.replace(tzinfo=UTC)
                            if (cur_dt - exp_dt).total_seconds() > 0.05:
                                return False
                        except ValueError:
                            if orm_c.updated_at.isoformat() > exp_ts:
                                return False
                if _is_spec_upload_sourced(
                    str(sp_chk.get("node_type") or ""),
                    str(sp_chk.get("status") or ""),
                    cfg_c,
                    out_c,
                    version=int(orm_c.version or 1) if orm_c is not None else 1,
                ):
                    return False
                if sp_chk.get("from_stage_b_ref") or _has_non_scratch_media_or_asset(out_c):
                    return False
                if sid in _card_sim or sid in _sim_collect_active_tl_refs(sid):
                    return False
                return True

            empty_target_ids_sim: set[str] = set()
            scratch_cand_ids_sim: set[str] = set()
            for sid_w, sp_w in writable_sim_map.items():
                if sp_w.get("is_group"):
                    continue
                if _sim_spec_has_content(sp_w):
                    if _sim_passes_non_edge_scratch_guards(sp_w):
                        scratch_cand_ids_sim.add(sid_w)
                else:
                    empty_target_ids_sim.add(sid_w)

            changed_sim_fp = True
            while changed_sim_fp:
                changed_sim_fp = False
                for dsp in resolved_del_specs:
                    if dsp.get("is_group") and del_members_sim and str(dsp["id"]) in writable_sim_map:
                        g_mids = [
                            str(mid)
                            for mid in list((dsp.get("config") or {}).get("member_node_ids") or [])
                            if str(mid) in writable_sim_map
                        ]
                        if any(
                            _sim_spec_has_content(writable_sim_map[m_id])
                            and m_id not in scratch_cand_ids_sim
                            for m_id in g_mids
                        ):
                            for m_id in g_mids:
                                if m_id in scratch_cand_ids_sim:
                                    scratch_cand_ids_sim.discard(m_id)
                                    changed_sim_fp = True
                                if m_id in empty_target_ids_sim:
                                    empty_target_ids_sim.discard(m_id)
                                    changed_sim_fp = True
                allowed_sim_nb = run_created_ids_sim & (
                    empty_target_ids_sim | scratch_cand_ids_sim
                )
                for sc_id in list(scratch_cand_ids_sim):
                    has_ext_e = False
                    for e_sim in sim_edges:
                        src_e = str(e_sim.get("source_node_id") or "")
                        dst_e = str(e_sim.get("target_node_id") or "")
                        if src_e == sc_id:
                            oth_id = dst_e
                        elif dst_e == sc_id:
                            oth_id = src_e
                        else:
                            continue
                        if not oth_id or oth_id == sc_id or oth_id in sim_removed_ids:
                            continue
                        if oth_id not in allowed_sim_nb:
                            has_ext_e = True
                            break
                    if has_ext_e:
                        scratch_cand_ids_sim.discard(sc_id)
                        changed_sim_fp = True

            seen_del_sim: set[str] = set()
            imm_del_ids: list[str] = []
            for dsp in resolved_del_specs:
                did = str(dsp["id"])
                if did in seen_del_sim or did in sim_removed_ids or did not in writable_sim_map:
                    continue
                if dsp.get("is_group"):
                    seen_del_sim.add(did)
                    if del_members_sim:
                        has_confirm_mem = False
                        imm_mems: list[str] = []
                        for mid in list((dsp.get("config") or {}).get("member_node_ids") or []):
                            msp = _sim_resolve_spec(str(mid))
                            if msp is None or str(msp["id"]) in seen_del_sim:
                                continue
                            mid_s = str(msp["id"])
                            if mid_s not in writable_sim_map:
                                continue
                            seen_del_sim.add(mid_s)
                            if _sim_spec_has_content(msp):
                                if mid_s in scratch_cand_ids_sim:
                                    imm_mems.append(mid_s)
                                else:
                                    has_confirm_mem = True
                            else:
                                imm_mems.append(mid_s)
                        if not has_confirm_mem:
                            imm_del_ids.append(did)
                            imm_del_ids.extend(imm_mems)
                    else:
                        imm_del_ids.append(did)
                else:
                    seen_del_sim.add(did)
                    if not _sim_spec_has_content(dsp) or did in scratch_cand_ids_sim:
                        imm_del_ids.append(did)

            for rid in imm_del_ids:
                _sim_remove_node_id(rid)
            continue

        if op_name == "move_nodes":
            mv_pl = str(raw_op.get("placement") or "").strip().lower()
            mv_anc_tok = raw_op.get("anchor") or raw_op.get("anchor_ref") or raw_op.get("group")
            mv_anc_sp = _sim_resolve_spec(str(mv_anc_tok)) if mv_anc_tok else None
            raw_mv_toks = _as_str_list(
                raw_op.get("targets") if "targets" in raw_op else raw_op.get("target")
            )
            mv_ids = [
                str(msp["id"])
                for tok in raw_mv_toks
                if (msp := _sim_resolve_spec(tok)) is not None and not msp["is_group"]
            ]
            if mv_ids and mv_pl == "in_group" and mv_anc_sp is not None and mv_anc_sp.get("is_group"):
                tgt_gid = str(mv_anc_sp["id"])
                mv_id_set = set(mv_ids)
                for gk, gv in list(virtual_nodes.items()):
                    if gv.get("is_group") and gk == str(gv["id"]) and gk != tgt_gid:
                        mids_g = [
                            str(m)
                            for m in list((gv.get("config") or {}).get("member_node_ids") or [])
                        ]
                        if any(m in mv_id_set for m in mids_g):
                            upd_gv = _clone_vspec(gv)
                            upd_gv["config"]["member_node_ids"] = [
                                m for m in mids_g if m not in mv_id_set
                            ]
                            virtual_nodes[gk] = upd_gv
                            if upd_gv.get("ref"):
                                virtual_nodes[str(upd_gv["ref"])] = upd_gv
                upd_tgt = _clone_vspec(virtual_nodes[tgt_gid])
                cur_t_mids = [
                    str(m) for m in list((upd_tgt.get("config") or {}).get("member_node_ids") or [])
                ]
                for mid_a in mv_ids:
                    if mid_a not in cur_t_mids:
                        cur_t_mids.append(mid_a)
                upd_tgt["config"]["member_node_ids"] = cur_t_mids
                virtual_nodes[tgt_gid] = upd_tgt
                if upd_tgt.get("ref"):
                    virtual_nodes[str(upd_tgt["ref"])] = upd_tgt
            elif mv_ids and (mv_pl == "outside_group" or mv_anc_sp is not None):
                anc_gid: str | None = None
                if mv_anc_sp is not None:
                    if mv_anc_sp.get("is_group"):
                        anc_gid = str(mv_anc_sp["id"])
                    else:
                        for gk, gv in virtual_nodes.items():
                            if gv.get("is_group") and gk == str(gv["id"]):
                                if str(mv_anc_sp["id"]) in [
                                    str(m)
                                    for m in list((gv.get("config") or {}).get("member_node_ids") or [])
                                ]:
                                    anc_gid = gk
                                    break
                detach_ids = set(mv_ids)
                for gk, gv in list(virtual_nodes.items()):
                    if gv.get("is_group") and gk == str(gv["id"]):
                        if mv_pl != "outside_group" and anc_gid is not None and gk == anc_gid:
                            continue
                        mids_g = [
                            str(m)
                            for m in list((gv.get("config") or {}).get("member_node_ids") or [])
                        ]
                        if any(m in detach_ids for m in mids_g):
                            upd_gv = _clone_vspec(gv)
                            upd_gv["config"]["member_node_ids"] = [
                                m for m in mids_g if m not in detach_ids
                            ]
                            virtual_nodes[gk] = upd_gv
                            if upd_gv.get("ref"):
                                virtual_nodes[str(upd_gv["ref"])] = upd_gv
            continue

        if op_name == "connect":
            src_c = _sim_resolve_spec(str(raw_op.get("source") or ""))
            dst_c = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if (
                src_c is not None
                and dst_c is not None
                and not src_c["is_group"]
                and not dst_c["is_group"]
                and src_c["id"] != dst_c["id"]
            ):
                slot_c, slot_c_err = normalize_edge_slot(raw_op.get("slot"))
                if not slot_c_err:
                    dup_e = next(
                        (
                            e
                            for e in sim_edges
                            if e["source_node_id"] == src_c["id"]
                            and e["target_node_id"] == dst_c["id"]
                        ),
                        None,
                    )
                    if dup_e is not None:
                        if "slot" in raw_op:
                            if slot_c:
                                dup_e["edge_meta"]["slot"] = slot_c
                            else:
                                dup_e["edge_meta"].pop("slot", None)
                    else:
                        sim_edges.append(
                            {
                                "id": f"virt_edg_{idx}",
                                "source_node_id": src_c["id"],
                                "target_node_id": dst_c["id"],
                                "edge_meta": {"slot": slot_c} if slot_c else {},
                            }
                        )
            continue

        if op_name == "disconnect":
            eid_d = str(raw_op.get("edge_id") or "").strip()
            if eid_d:
                sim_edges = [e for e in sim_edges if e["id"] != eid_d]
            else:
                src_d = _sim_resolve_spec(str(raw_op.get("source") or ""))
                dst_d = _sim_resolve_spec(str(raw_op.get("target") or ""))
                if src_d is not None and dst_d is not None:
                    sim_edges = [
                        e
                        for e in sim_edges
                        if not (
                            e["source_node_id"] == src_d["id"]
                            and e["target_node_id"] == dst_d["id"]
                        )
                    ]
            continue

        if op_name in ("image_studio_prompt", "multi_angle", "relight", "erase", "cutout"):
            _isp_mode = (
                str(raw_op.get("mode") or "multi_angle").strip().lower()
                if op_name == "image_studio_prompt"
                else op_name
            )
            _m_set_isp = getattr(getattr(deps, "models", None), "settings", None)
            if (
                _isp_mode == "cutout"
                and not deps.allow_sandbox
                and _m_set_isp is not None
                and not bool(getattr(_m_set_isp, "volcengine_ark_api_key", ""))
            ):
                continue
            ref_isp = str(raw_op.get("ref") or "").strip() or None
            if ref_isp:
                v_isp = {
                    "id": f"virt_{idx}_{ref_isp}",
                    "ref": ref_isp,
                    "from_stage_b_ref": None,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": "image",
                    "status": "idle",
                    "title": str(raw_op.get("title") or op_name),
                    "is_group": False,
                    "position_x": 240.0 + idx * 40.0,
                    "position_y": 180.0,
                    "url": "",
                    "object_key": None,
                    "mime_type": "image/png",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": str(raw_op.get("prompt") or ""),
                    "output": {},
                    "config": {},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_isp, ref=ref_isp)
            continue

        if op_name not in MEDIA_STUDIO_OPS:
            continue

        if op_name == "video_clip":
            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
                staged_media[idx] = {"ok": False, "error": "未找到目标视频节点"}
                continue
            mode = str(raw_op.get("mode") or "trim").strip().lower()
            if mode not in ("trim", "split", "burn_subtitles", "extract_audio"):
                staged_media[idx] = {"ok": False, "error": f"不支持的 video_clip 模式: {mode}"}
                continue
            save_as_new = (
                True
                if mode in ("split", "extract_audio")
                else bool(raw_op.get("save_as_new", False))
            )
            if not save_as_new and tspec["orm_node"] is not None:
                w_err = await _check_node_writable(tspec["orm_node"], deps)
                if w_err:
                    staged_media[idx] = {"ok": False, "error": w_err, "refused": True}
                    continue
            if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(
                tspec["output"]
            ):
                staged_media[idx] = {"ok": False, "error": "目标视频节点尚未生成真实视频文件"}
                continue
            auth_err = await _verify_stage_a_spec_authorized(tspec)
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue

            sub_text = str(raw_op.get("subtitle_srt") or "").strip()
            sub_nid: str | None = None
            sub_stage_b_ref: str | None = None
            sub_tok = str(raw_op.get("subtitle_target") or raw_op.get("subtitle_node_id") or "").strip()
            if sub_tok and not sub_text:
                sspec = _sim_resolve_spec(sub_tok)
                if sspec is None or sspec["is_group"]:
                    staged_media[idx] = {"ok": False, "error": f"未找到字幕节点 ({sub_tok})"}
                    continue
                sub_text = sspec["text"] or sspec["transcript"] or sspec["prompt"]
                sub_stage_b_ref = sspec.get("from_stage_b_ref")
                sub_nid = sspec["id"] if not str(sspec["id"]).startswith("virt_") else None
            if mode == "burn_subtitles" and not sub_text.strip() and not sub_stage_b_ref:
                staged_media[idx] = {"ok": False, "error": "burn_subtitles 需要提供字幕节点或 subtitle_srt"}
                continue

            vc_out_fmt_raw = str(raw_op.get("output_format") or "wav").strip().lower()
            vc_out_fmt: Literal["mp3", "wav"] = "mp3" if vc_out_fmt_raw == "mp3" else "wav"
            vc_vol_gain = max(
                -20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0))
            )
            vc_norm_loud = bool(raw_op.get("normalize_loudness", False))

            if mode == "extract_audio":
                vc_start_sec, vc_end_sec, vc_range_err = _parse_extract_audio_time_range(raw_op)
                if vc_range_err:
                    staged_media[idx] = {"ok": False, "error": vc_range_err}
                    continue
            else:
                vc_start_sec = max(0.0, _safe_float(raw_op.get("start_sec"), 0.0))
                vc_end_sec = (
                    _safe_float(raw_op.get("end_sec"), -1.0)
                    if raw_op.get("end_sec") is not None
                    else None
                )

            job_tspec = _clone_vspec(tspec)
            ref_vc_a = str(raw_op.get("ref") or "").strip() or None
            refs_vc_a = _as_str_list(raw_op.get("refs"))
            inplace_ref_vc = f"__inplace_{idx}" if not save_as_new else None
            stage_a_jobs[idx] = {
                "op": "video_clip",
                "mode": mode,
                "save_as_new": save_as_new,
                "inplace_ref": inplace_ref_vc,
                "target_spec": job_tspec,
                "start_sec": vc_start_sec,
                "end_sec": vc_end_sec,
                "split_count": max(2, min(8, _safe_int(raw_op.get("split_count"), 3))),
                "segments": raw_op.get("segments") if isinstance(raw_op.get("segments"), list) else None,
                "sub_text": sub_text,
                "sub_stage_b_ref": sub_stage_b_ref,
                "sub_node_id": sub_nid,
                "volume_gain_db": vc_vol_gain,
                "normalize_loudness": vc_norm_loud,
                "output_format": vc_out_fmt,
                "ref": ref_vc_a,
                "refs": refs_vc_a,
            }
            if not save_as_new and inplace_ref_vc:
                upd_inp = _clone_vspec(tspec)
                upd_inp["from_stage_b_ref"] = inplace_ref_vc
                upd_inp["url"] = ""
                upd_inp["object_key"] = None
                upd_inp["last_frame_url"] = ""
                upd_inp["output"].pop("last_frame_url", None)
                virtual_nodes[upd_inp["id"]] = upd_inp
                if upd_inp.get("ref"):
                    virtual_nodes[str(upd_inp["ref"])] = upd_inp
                if ref_vc_a:
                    sim_aliases.bind_ref(ref_vc_a, str(upd_inp["id"]))
                    virtual_nodes[ref_vc_a] = upd_inp
            else:
                seg_primary_refs: list[str | None] = (
                    list(refs_vc_a) if refs_vc_a else ([ref_vc_a] if ref_vc_a else [])
                )
                seg0_vspec: dict[str, Any] | None = None
                is_vc_extract_aud = mode == "extract_audio"
                virt_ntype = "audio" if is_vc_extract_aud else "video"
                virt_mime = (
                    ("audio/mpeg" if vc_out_fmt == "mp3" else "audio/wav")
                    if is_vc_extract_aud
                    else "video/mp4"
                )
                virt_title = (
                    str(raw_op.get("title") or "").strip()[:200] or f"{tspec['title']} · 提取音轨"
                    if is_vc_extract_aud
                    else tspec["title"]
                )
                for seg_i, r_tok in enumerate(seg_primary_refs):
                    if r_tok:
                        v_seg = {
                            "id": f"virt_{idx}_{r_tok}",
                            "ref": r_tok,
                            "from_stage_b_ref": r_tok,
                            "source_op_idx": idx,
                            "source_sub_idx": seg_i,
                            "node_type": virt_ntype,
                            "status": "done",
                            "title": virt_title,
                            "is_group": False,
                            "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                            "position_y": _safe_float(tspec.get("position_y"), 180.0),
                            "url": "",
                            "object_key": None,
                            "mime_type": virt_mime,
                            "last_frame_url": "",
                            "text": "",
                            "transcript": "",
                            "prompt": "",
                            "output": {},
                            "config": (
                                {"params": {"purpose": "voice"}} if is_vc_extract_aud else {}
                            ),
                            "orm_node": None,
                            "auth_orm_node": None,
                        }
                        _register_virtual_spec(v_seg, ref=r_tok)
                        if seg_i == 0:
                            seg0_vspec = v_seg
                if (
                    ref_vc_a
                    and seg0_vspec is not None
                    and ref_vc_a != seg0_vspec.get("ref")
                ):
                    sim_aliases.bind_ref(ref_vc_a, str(seg0_vspec["id"]))
                    virtual_nodes[ref_vc_a] = seg0_vspec

        elif op_name == "extract_video_frame":
            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
                staged_media[idx] = {"ok": False, "error": "未找到目标视频节点"}
                continue
            if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(
                tspec["output"]
            ):
                staged_media[idx] = {"ok": False, "error": "目标视频节点尚未生成真实视频文件"}
                continue
            ts_sec = (
                max(0.0, _safe_float(raw_op.get("timestamp_sec"), 0.0))
                if raw_op.get("timestamp_sec") is not None
                else None
            )
            raw_which_val = raw_op.get("which")
            has_explicit_which = raw_which_val is not None and bool(str(raw_which_val).strip())
            if not has_explicit_which and ts_sec is not None:
                which_raw = "timestamp"
            else:
                which_raw = str(raw_which_val or "last").strip().lower()
            which: Literal["first", "last", "timestamp"] = (
                "first"
                if which_raw == "first"
                else ("timestamp" if which_raw == "timestamp" else "last")
            )
            exact = bool(raw_op.get("exact", False))
            smart_sharp = False if exact else bool(raw_op.get("smart_sharp", True))
            auth_err = await _verify_stage_a_spec_authorized(
                tspec,
                check_last_frame=(
                    which == "last" and ts_sec is None and (exact or not smart_sharp)
                ),
            )
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue
            ref = str(raw_op.get("ref") or "").strip() or None
            stage_a_jobs[idx] = {
                "op": "extract_video_frame",
                "target_spec": _clone_vspec(tspec),
                "which": which,
                "timestamp_sec": ts_sec,
                "exact": exact,
                "smart_sharp": smart_sharp,
                "ref": ref,
            }
            if ref:
                v_frm = {
                    "id": f"virt_{idx}_{ref}",
                    "ref": ref,
                    "from_stage_b_ref": ref,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": "image",
                    "status": "done",
                    "title": str(raw_op.get("title") or f"{tspec['title']} · 帧"),
                    "is_group": False,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                    "position_y": _safe_float(tspec.get("position_y"), 180.0),
                    "url": "",
                    "object_key": None,
                    "mime_type": "image/png",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": {},
                    "config": {},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_frm, ref=ref)

        elif op_name == "extend_video":
            ev_mode = str(raw_op.get("mode") or "last_frame").strip().lower()
            if ev_mode not in ("native", "last_frame"):
                staged_media[idx] = {
                    "ok": False,
                    "error": f"不支持的 extend_video 模式: {ev_mode}（可选 native | last_frame）",
                }
                continue
            ev_direction = _normalize_extend_direction(raw_op.get("direction"))

            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
                staged_media[idx] = {"ok": False, "error": "未找到目标视频节点"}
                continue
            if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(
                tspec["output"]
            ):
                staged_media[idx] = {
                    "ok": False,
                    "error": "目标视频节点尚未生成真实视频文件（若仍在生成中请先调用 await_generations()）",
                }
                continue
            ev_degraded_from_native = False
            if ev_mode == "native":
                _m_set_eva = getattr(getattr(deps, "models", None), "settings", None)
                _ark_ok_eva = (
                    True
                    if (deps.allow_sandbox or _m_set_eva is None)
                    else bool(getattr(_m_set_eva, "volcengine_ark_api_key", ""))
                )
                _ds_key_ok_eva = (
                    True
                    if (deps.allow_sandbox or _m_set_eva is None)
                    else bool(getattr(_m_set_eva, "dashscope_api_key", ""))
                )
                _raw_ev_ma = raw_op.get("model") or ((tspec.get("config") or {}).get("model"))
                _norm_ev_ma, _ = normalize_node_model_spec("video", _raw_ev_ma)
                _is_wan30_ev = bool(_norm_ev_ma and "wan3.0-video" in _norm_ev_ma.lower())
                if not _ark_ok_eva and not (
                    _ds_key_ok_eva and (_is_wan30_ev or not _raw_ev_ma)
                ):
                    ev_mode = "last_frame"
                    ev_degraded_from_native = True
            auth_err = await _verify_stage_a_spec_authorized(
                tspec, check_last_frame=(ev_mode == "last_frame")
            )
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue
            ref_ev = str(raw_op.get("ref") or "").strip() or None
            frame_ref_ev = str(raw_op.get("frame_ref") or "").strip() or None
            if ev_mode == "native":
                # Skip Stage B FFmpeg last-frame extraction; Stage C wires `video_ref` directly!
                staged_media[idx] = {
                    "ok": True,
                    "mode": "native",
                    "direction": ev_direction,
                }
                if ref_ev:
                    dir_x_delta = -420.0 if ev_direction == "backward" else 420.0
                    dir_lbl = "向前延长" if ev_direction == "backward" else "向后延长"
                    v_ev_vid = {
                        "id": f"virt_{idx}_{ref_ev}",
                        "ref": ref_ev,
                        "from_stage_b_ref": None,
                        "source_op_idx": idx,
                        "source_sub_idx": 0,
                        "node_type": "video",
                        "status": "idle",
                        "title": str(raw_op.get("title") or f"{tspec['title']} · {dir_lbl}"),
                        "is_group": False,
                        "position_x": _safe_float(tspec.get("position_x"), 180.0) + dir_x_delta,
                        "position_y": _safe_float(tspec.get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": "video/mp4",
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": str(raw_op.get("prompt") or ""),
                        "output": {},
                        "config": {
                            "params": {
                                "video_mode": "extend",
                                "omni_reference_task_type": "extend",
                                "output_format": "mp4",
                                "ratio": "adaptive",
                            }
                        },
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_ev_vid, ref=ref_ev)
                continue

            stage_a_jobs[idx] = {
                "op": "extend_video",
                "mode": "last_frame",
                "degraded_from_native": ev_degraded_from_native,
                "target_spec": _clone_vspec(tspec),
                "ref": ref_ev,
                "frame_ref": frame_ref_ev,
            }
            if frame_ref_ev:
                v_ev_frm = {
                    "id": f"virt_{idx}_{frame_ref_ev}",
                    "ref": frame_ref_ev,
                    "from_stage_b_ref": frame_ref_ev,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": "image",
                    "status": "done",
                    "title": str(raw_op.get("frame_title") or f"{tspec['title']} · 尾帧"),
                    "is_group": False,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                    "position_y": _safe_float(tspec.get("position_y"), 180.0),
                    "url": "",
                    "object_key": None,
                    "mime_type": "image/png",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": {},
                    "config": {},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_ev_frm, ref=frame_ref_ev)
            if ref_ev:
                v_ev_vid = {
                    "id": f"virt_{idx}_{ref_ev}",
                    "ref": ref_ev,
                    "from_stage_b_ref": None,
                    "source_op_idx": idx,
                    "source_sub_idx": 1,
                    "node_type": "video",
                    "status": "idle",
                    "title": str(raw_op.get("title") or f"{tspec['title']} · 续拍"),
                    "is_group": False,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0) + 420.0,
                    "position_y": _safe_float(tspec.get("position_y"), 180.0),
                    "url": "",
                    "object_key": None,
                    "mime_type": "video/mp4",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": str(raw_op.get("prompt") or ""),
                    "output": {},
                    "config": {"params": {"video_mode": "first_last"}},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_ev_vid, ref=ref_ev)

        elif op_name == "audio_clip":
            mode = str(raw_op.get("mode") or "process").strip().lower()
            if mode not in ("process", "extract_subtitles", "concat", "extract_audio"):
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"不支持的 audio_clip 模式: {mode}"
                        "（可选 process / concat / extract_audio / extract_subtitles）"
                    ),
                }
                continue
            ac_common_keys = {
                "op",
                "type",
                "mode",
                "target",
                "ref",
                "title",
                "placement",
                "output_format",
                "save_as_new",
            }
            if mode == "process":
                ac_allowed_keys = ac_common_keys | {
                    "start_sec",
                    "end_sec",
                    "fade_in_sec",
                    "fade_out_sec",
                    "volume_gain_db",
                    "normalize_loudness",
                    "pitch_semitones",
                    "pitch",
                    "pitch_shift",
                    "speed",
                    "tempo",
                    "speed_ratio",
                }
            elif mode == "concat":
                ac_allowed_keys = ac_common_keys | {
                    "targets",
                    "gap_sec",
                    "volume_gain_db",
                    "normalize_loudness",
                }
            elif mode == "extract_audio":
                ac_allowed_keys = ac_common_keys | {
                    "start_sec",
                    "end_sec",
                    "volume_gain_db",
                    "normalize_loudness",
                }
            else:
                ac_allowed_keys = ac_common_keys | {"dialogue_hint"}
            ac_unknown_keys = sorted(
                str(k) for k, v in raw_op.items() if k not in ac_allowed_keys and v is not None
            )
            if ac_unknown_keys:
                if mode == "process":
                    ac_hint = (
                        "start_sec / end_sec / pitch_semitones(-12~+12) / speed(0.5~2.0) / "
                        "volume_gain_db(-20~+20) / normalize_loudness / fade_in_sec / fade_out_sec / "
                        "output_format / save_as_new / title / placement / ref"
                    )
                elif mode == "concat":
                    ac_hint = (
                        "targets / target / gap_sec(0~3) / volume_gain_db(-20~+20) / "
                        "normalize_loudness / output_format / title / placement / ref"
                    )
                elif mode == "extract_audio":
                    ac_hint = (
                        "target(视频节点) / start_sec / end_sec / volume_gain_db(-20~+20) / "
                        "normalize_loudness / output_format(wav|mp3) / save_as_new / title / placement / ref"
                    )
                else:
                    ac_hint = "target / dialogue_hint / title / placement / ref"
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"audio_clip(mode='{mode}') 不支持参数: {', '.join(ac_unknown_keys)}。"
                        f"当前支持的参数为：{ac_hint}。"
                        "如需变调或变速，请使用 pitch_semitones(-12~+12) / speed(0.5~2.0)；"
                        "如需大幅改变声线质感或情绪，请在配音节点重新生成。"
                    ),
                }
                continue
            out_fmt_raw = str(raw_op.get("output_format") or "wav").strip().lower()
            out_fmt: Literal["mp3", "wav"] = "mp3" if out_fmt_raw == "mp3" else "wav"
            ref = str(raw_op.get("ref") or "").strip() or None

            if mode == "extract_audio":
                tspec_ea = _sim_resolve_spec(str(raw_op.get("target") or ""))
                if tspec_ea is None or tspec_ea["is_group"] or tspec_ea["node_type"] != "video":
                    staged_media[idx] = {
                        "ok": False,
                        "error": "audio_clip(mode='extract_audio') 需要指定一个视频节点作为 target",
                    }
                    continue
                if (
                    not tspec_ea["url"] and not tspec_ea.get("from_stage_b_ref")
                ) or is_svg_video_output(tspec_ea["output"]):
                    staged_media[idx] = {
                        "ok": False,
                        "error": "目标视频节点尚未生成真实视频文件，无法提取音轨",
                    }
                    continue
                auth_ea_err = await _verify_stage_a_spec_authorized(tspec_ea)
                if auth_ea_err:
                    staged_media[idx] = {"ok": False, "error": auth_ea_err, "refused": True}
                    continue
                ea_start_sec, ea_end_sec, ea_range_err = _parse_extract_audio_time_range(raw_op)
                if ea_range_err:
                    staged_media[idx] = {"ok": False, "error": ea_range_err}
                    continue
                ea_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
                stage_a_jobs[idx] = {
                    "op": "audio_clip",
                    "mode": "extract_audio",
                    "save_as_new": True,
                    "inplace_ref": None,
                    "target_spec": _clone_vspec(tspec_ea),
                    "start_sec": ea_start_sec,
                    "end_sec": ea_end_sec,
                    "volume_gain_db": max(
                        -20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0))
                    ),
                    "normalize_loudness": bool(raw_op.get("normalize_loudness", False)),
                    "output_format": out_fmt,
                    "ref": ref,
                }
                if ref:
                    v_aud_ea = {
                        "id": f"virt_{idx}_{ref}",
                        "ref": ref,
                        "from_stage_b_ref": ref,
                        "source_op_idx": idx,
                        "source_sub_idx": 0,
                        "node_type": "audio",
                        "status": "done",
                        "title": str(raw_op.get("title") or "").strip()[:200]
                        or f"{tspec_ea['title']} · 提取音轨",
                        "is_group": False,
                        "position_x": _safe_float(tspec_ea.get("position_x"), 180.0) + 360.0,
                        "position_y": _safe_float(tspec_ea.get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": ea_mime,
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": "",
                        "output": {},
                        "config": {"params": {"purpose": "voice"}},
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_aud_ea, ref=ref)
                continue

            if mode == "concat":
                raw_concat_toks: list[str] = []
                for raw_t in _as_str_list(raw_op.get("targets")):
                    if raw_t:
                        raw_concat_toks.append(raw_t)
                single_tgt = str(raw_op.get("target") or "").strip()
                if single_tgt and single_tgt not in raw_concat_toks:
                    raw_concat_toks.insert(0, single_tgt)
                if len(raw_concat_toks) < 2:
                    staged_media[idx] = {
                        "ok": False,
                        "error": "audio_clip(mode='concat') 至少需要传入 2 个音频节点（targets:[...]）",
                    }
                    continue
                if len(raw_concat_toks) > 10:
                    staged_media[idx] = {
                        "ok": False,
                        "error": "audio_clip(mode='concat') 单次最多拼接 10 段音频",
                    }
                    continue
                concat_specs: list[dict[str, Any]] = []
                concat_err: str | None = None
                concat_refused = False
                for tok_c in raw_concat_toks:
                    cspec = _sim_resolve_spec(tok_c)
                    if cspec is None or cspec["is_group"] or cspec["node_type"] != "audio":
                        concat_err = f"未找到待拼接的音频节点: {tok_c}"
                        break
                    if not cspec["url"] and not cspec.get("from_stage_b_ref"):
                        concat_err = f"待拼接音频节点「{cspec['title']}」尚未生成音频文件"
                        break
                    auth_c_err = await _verify_stage_a_spec_authorized(cspec)
                    if auth_c_err:
                        concat_err = auth_c_err
                        concat_refused = True
                        break
                    concat_specs.append(_clone_vspec(cspec))
                if concat_err:
                    staged_media[idx] = {
                        "ok": False,
                        "error": concat_err,
                        **({"refused": True} if concat_refused else {}),
                    }
                    continue
                inherited_cat_purpose = next(
                    (
                        p
                        for cs in concat_specs
                        if (p := _extract_audio_purpose_from_spec(cs))
                    ),
                    "",
                )
                stage_a_jobs[idx] = {
                    "op": "audio_clip",
                    "mode": "concat",
                    "save_as_new": True,
                    "inplace_ref": None,
                    "target_spec": concat_specs[0],
                    "target_specs": concat_specs,
                    "target_tokens": raw_concat_toks,
                    "gap_sec": max(0.0, min(3.0, _safe_float(raw_op.get("gap_sec"), 0.3))),
                    "volume_gain_db": max(
                        -20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0))
                    ),
                    "normalize_loudness": bool(raw_op.get("normalize_loudness", False)),
                    "output_format": out_fmt,
                    "inherited_purpose": inherited_cat_purpose,
                    "ref": ref,
                }
                if ref:
                    v_aud_cat = {
                        "id": f"virt_{idx}_{ref}",
                        "ref": ref,
                        "from_stage_b_ref": ref,
                        "source_op_idx": idx,
                        "source_sub_idx": 0,
                        "node_type": "audio",
                        "status": "done",
                        "title": str(raw_op.get("title") or "").strip()[:200]
                        or f"{concat_specs[0]['title']} 等{len(concat_specs)}段合并参考音",
                        "is_group": False,
                        "position_x": max(
                            _safe_float(cs.get("position_x"), 180.0) for cs in concat_specs
                        )
                        + 360.0,
                        "position_y": _safe_float(concat_specs[0].get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": f"audio/{out_fmt}",
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": "",
                        "output": (
                            {"purpose": inherited_cat_purpose}
                            if inherited_cat_purpose
                            else {}
                        ),
                        "config": (
                            {"params": {"purpose": inherited_cat_purpose}}
                            if inherited_cat_purpose
                            else {}
                        ),
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_aud_cat, ref=ref)
                continue

            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "audio":
                staged_media[idx] = {"ok": False, "error": "未找到目标音频节点"}
                continue
            if not tspec["url"] and not tspec.get("from_stage_b_ref"):
                staged_media[idx] = {"ok": False, "error": "目标音频节点尚未生成音频文件"}
                continue
            save_as_new = True if mode == "extract_subtitles" else bool(raw_op.get("save_as_new", False))
            if mode == "process" and not save_as_new and tspec["orm_node"] is not None:
                w_err = await _check_node_writable(tspec["orm_node"], deps)
                if w_err:
                    staged_media[idx] = {"ok": False, "error": w_err, "refused": True}
                    continue
            auth_err = await _verify_stage_a_spec_authorized(tspec)
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue

            eff_uid_asr = str(deps.requester_user_id or canvas.user_id or "").strip()
            user_models_asr: Any = None
            if mode == "extract_subtitles" and eff_uid_asr:
                if not has_loaded_asr_models:
                    has_loaded_asr_models = True
                    try:
                        cand_reg = await resolve_user_registry(db, eff_uid_asr)
                        if cand_reg.settings.volcengine_ark_api_key:
                            cached_asr_models = cand_reg
                    except Exception:
                        cached_asr_models = None
                user_models_asr = cached_asr_models

            ac_start_sec = max(0.0, _safe_float(raw_op.get("start_sec"), 0.0))
            ac_end_sec = (
                _safe_float(raw_op.get("end_sec"), -1.0)
                if raw_op.get("end_sec") is not None
                else None
            )
            ac_fade_in = max(0.0, min(15.0, _safe_float(raw_op.get("fade_in_sec"), 0.0)))
            ac_fade_out = max(0.0, min(15.0, _safe_float(raw_op.get("fade_out_sec"), 0.0)))
            ac_vol_gain = max(
                -20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0))
            )
            ac_norm_loud = bool(raw_op.get("normalize_loudness", False))
            ac_pitch_semi = 0.0
            ac_speed = 1.0
            ac_applied_ops: list[str] = []

            if mode == "process":
                raw_pitch: Any = None
                for p_key in ("pitch_semitones", "pitch", "pitch_shift"):
                    if raw_op.get(p_key) is not None:
                        raw_pitch = raw_op.get(p_key)
                        break
                if raw_pitch is not None:
                    try:
                        ac_pitch_semi = float(raw_pitch)
                        if not math.isfinite(ac_pitch_semi):
                            raise ValueError("non-finite")
                    except (TypeError, ValueError):
                        staged_media[idx] = {
                            "ok": False,
                            "error": f"pitch_semitones 必须为有效数字（范围 -12 ~ +12 半音），收到: {raw_pitch!r}",
                        }
                        continue
                    if ac_pitch_semi < -12.0 or ac_pitch_semi > 12.0:
                        staged_media[idx] = {
                            "ok": False,
                            "error": (
                                f"pitch_semitones={ac_pitch_semi:g} 超出有效范围（-12 ~ +12 半音）；"
                                "超过 ±12 半音会严重失真，请控制在 -12 ~ +12 之间（人声压低推荐 -2 ~ -6 半音）。"
                            ),
                        }
                        continue

                raw_speed: Any = None
                for s_key in ("speed", "tempo", "speed_ratio"):
                    if raw_op.get(s_key) is not None:
                        raw_speed = raw_op.get(s_key)
                        break
                if raw_speed is not None:
                    try:
                        ac_speed = float(raw_speed)
                        if not math.isfinite(ac_speed):
                            raise ValueError("non-finite")
                    except (TypeError, ValueError):
                        staged_media[idx] = {
                            "ok": False,
                            "error": f"speed 必须为有效数字（范围 0.5 ~ 2.0），收到: {raw_speed!r}",
                        }
                        continue
                    if ac_speed < 0.5 or ac_speed > 2.0:
                        staged_media[idx] = {
                            "ok": False,
                            "error": f"speed={ac_speed:g} 超出有效范围（0.5 ~ 2.0，1.0 为原速）。",
                        }
                        continue

                if ac_start_sec > 0.0 or (ac_end_sec is not None and ac_end_sec > 0.0):
                    if ac_end_sec is not None and ac_end_sec > 0.0:
                        ac_applied_ops.append(f"裁剪 {ac_start_sec:g}s~{ac_end_sec:g}s")
                    else:
                        ac_applied_ops.append(f"从 {ac_start_sec:g}s 起裁剪")
                if abs(ac_pitch_semi) >= 0.05:
                    ac_applied_ops.append(
                        f"降调 {ac_pitch_semi:+.1f} 半音"
                        if ac_pitch_semi < 0
                        else f"升调 +{ac_pitch_semi:.1f} 半音"
                    )
                if abs(ac_speed - 1.0) >= 0.01:
                    ac_applied_ops.append(f"变速 {ac_speed:.2f}x")
                if abs(ac_vol_gain) >= 0.05:
                    ac_applied_ops.append(f"音量 {ac_vol_gain:+.1f}dB")
                if ac_norm_loud:
                    ac_applied_ops.append("响度均衡")
                if ac_fade_in > 0.02:
                    ac_applied_ops.append(f"淡入 {ac_fade_in:g}s")
                if ac_fade_out > 0.02:
                    ac_applied_ops.append(f"淡出 {ac_fade_out:g}s")
                if raw_op.get("output_format") is not None and not ac_applied_ops:
                    ac_applied_ops.append(f"转码 {out_fmt.upper()}")
                if not ac_applied_ops:
                    staged_media[idx] = {
                        "ok": False,
                        "error": (
                            "audio_clip(mode='process') 未指定任何有效音频处理参数（至少提供一项："
                            "start_sec/end_sec、pitch_semitones(-12~+12)、speed(0.5~2.0)、"
                            "volume_gain_db(-20~+20)、normalize_loudness、fade_in_sec/fade_out_sec 或 output_format）。"
                        ),
                    }
                    continue

            inplace_ref_ac = f"__inplace_{idx}" if (mode == "process" and not save_as_new) else None
            job_tspec_ac = _clone_vspec(tspec)
            stage_a_jobs[idx] = {
                "op": "audio_clip",
                "mode": mode,
                "save_as_new": save_as_new,
                "inplace_ref": inplace_ref_ac,
                "target_spec": job_tspec_ac,
                "start_sec": ac_start_sec,
                "end_sec": ac_end_sec,
                "fade_in_sec": ac_fade_in,
                "fade_out_sec": ac_fade_out,
                "volume_gain_db": ac_vol_gain,
                "normalize_loudness": ac_norm_loud,
                "pitch_semitones": ac_pitch_semi,
                "speed": ac_speed,
                "applied_ops": ac_applied_ops,
                "output_format": out_fmt,
                "dialogue_hint": str(raw_op.get("dialogue_hint") or "").strip(),
                "eff_uid": eff_uid_asr,
                "user_models": user_models_asr,
                "ref": ref,
            }
            if mode == "process" and not save_as_new and inplace_ref_ac:
                upd_ac = _clone_vspec(tspec)
                upd_ac["from_stage_b_ref"] = inplace_ref_ac
                upd_ac["url"] = ""
                upd_ac["object_key"] = None
                virtual_nodes[upd_ac["id"]] = upd_ac
                if upd_ac.get("ref"):
                    virtual_nodes[str(upd_ac["ref"])] = upd_ac
                if ref:
                    sim_aliases.bind_ref(ref, str(upd_ac["id"]))
                    virtual_nodes[ref] = upd_ac
            elif ref:
                inherited_proc_purpose = (
                    _extract_audio_purpose_from_spec(tspec) if mode == "process" else ""
                )
                v_aud = {
                    "id": f"virt_{idx}_{ref}",
                    "ref": ref,
                    "from_stage_b_ref": ref,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": "text" if mode == "extract_subtitles" else "audio",
                    "status": "done",
                    "title": tspec["title"],
                    "is_group": False,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0),
                    "position_y": _safe_float(tspec.get("position_y"), 180.0) + 64.0,
                    "url": "",
                    "object_key": None,
                    "mime_type": "text/srt" if mode == "extract_subtitles" else f"audio/{out_fmt}",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": (
                        {"purpose": inherited_proc_purpose}
                        if inherited_proc_purpose
                        else {}
                    ),
                    "config": (
                        {"params": {"purpose": inherited_proc_purpose}}
                        if inherited_proc_purpose
                        else {}
                    ),
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_aud, ref=ref)

        elif op_name == "image_process":
            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "image":
                staged_media[idx] = {"ok": False, "error": "未找到目标图片节点"}
                continue
            mode_raw = str(raw_op.get("mode") or "split_grid").strip().lower()
            if mode_raw not in VALID_IMAGE_PROCESS_MODES:
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"不支持的 image_process 模式: {mode_raw}；"
                        "有效模式为: split_grid（宫格切图）、crop（裁剪）、resize（缩放）、"
                        "relight（2D/AI重打光）、multi_angle（多角度重拍）、erase（智能擦除）、"
                        "cutout（透明抠图）、outpaint（智能扩图）。"
                        "如需风格迁移或大幅改图，请使用 create_node + connect(slot='reference') + generate。"
                    ),
                }
                continue
            is_prompt_studio_mode = (
                mode_raw in ("multi_angle", "erase", "cutout", "outpaint")
                or (
                    mode_raw == "relight"
                    and bool(raw_op.get("ai_relight", not bool(raw_op.get("deterministic", False))))
                )
            )
            if is_prompt_studio_mode:
                _m_set_ip = getattr(getattr(deps, "models", None), "settings", None)
                if (
                    mode_raw == "cutout"
                    and not deps.allow_sandbox
                    and _m_set_ip is not None
                    and not bool(getattr(_m_set_ip, "volcengine_ark_api_key", ""))
                ):
                    staged_media[idx] = {
                        "ok": False,
                        "error": (
                            "透明抠图（cutout）依赖火山方舟 Seedream 5.5 专属透明通道能力，"
                            "当前未配置火山方舟 API Key；请提示用户在「个人设置 → 模型服务配置」中补充火山方舟 Key"
                        ),
                    }
                    continue
                ref_ps = str(raw_op.get("ref") or "").strip() or None
                staged_media[idx] = {
                    "ok": True,
                    "mode": mode_raw,
                    "is_prompt_studio": True,
                    "uploaded_keys": [],
                }
                if ref_ps:
                    v_ps = {
                        "id": f"virt_{idx}_{ref_ps}",
                        "ref": ref_ps,
                        "from_stage_b_ref": None,
                        "source_op_idx": idx,
                        "source_sub_idx": 0,
                        "node_type": "image",
                        "status": "idle",
                        "title": str(raw_op.get("title") or f"{tspec['title']} · {mode_raw}"),
                        "is_group": False,
                        "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                        "position_y": _safe_float(tspec.get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": "image/png",
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": str(raw_op.get("prompt") or ""),
                        "output": {},
                        "config": {},
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_ps, ref=ref_ps)
                continue
            if not tspec["url"] and not tspec.get("from_stage_b_ref"):
                staged_media[idx] = {"ok": False, "error": "目标图片节点尚未生成图片文件"}
                continue
            save_as_new = True if mode_raw in ("split_grid", "relight") else bool(raw_op.get("save_as_new", False))
            if not save_as_new and tspec["orm_node"] is not None:
                w_err = await _check_node_writable(tspec["orm_node"], deps)
                if w_err:
                    staged_media[idx] = {"ok": False, "error": w_err, "refused": True}
                    continue
            auth_err = await _verify_stage_a_spec_authorized(tspec)
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue
            grid_str = str(raw_op.get("grid") or "2x2").strip()
            rows_sg, cols_sg = 1, 1
            if mode_raw == "split_grid":
                try:
                    rows_sg, cols_sg = parse_grid_spec(grid_str)
                except ValueError as exc:
                    staged_media[idx] = {"ok": False, "error": str(exc)}
                    continue
            ref = str(raw_op.get("ref") or "").strip() or None
            refs = _as_str_list(raw_op.get("refs"))
            group_ref = str(raw_op.get("group_ref") or "").strip() or None
            tile_refs_sg, eff_group_ref_sg = (
                _resolve_split_grid_refs(ref, refs, group_ref)
                if mode_raw == "split_grid"
                else ([], None)
            )
            inplace_ref_ip = f"__inplace_{idx}" if not save_as_new else None
            job_tspec_ip = _clone_vspec(tspec)
            relight_opts_a = (
                {
                    "light_x": raw_op.get("light_x", raw_op.get("lightX", 0.3)),
                    "light_y": raw_op.get("light_y", raw_op.get("lightY", 0.25)),
                    "brightness": raw_op.get("brightness", 1.08),
                    "warmth": raw_op.get("warmth", 25.0),
                    "rim_light": raw_op.get("rim_light", raw_op.get("rimLight", 35.0)),
                }
                if mode_raw == "relight"
                else None
            )
            stage_a_jobs[idx] = {
                "op": "image_process",
                "mode": mode_raw,
                "grid": grid_str,
                "crop_pct": dict(raw_op["crop_pct"])
                if isinstance(raw_op.get("crop_pct"), dict)
                else None,
                "target_size": dict(raw_op["target_size"])
                if isinstance(raw_op.get("target_size"), dict)
                else None,
                "relight_opts": relight_opts_a,
                "save_as_new": save_as_new,
                "inplace_ref": inplace_ref_ip,
                "target_spec": job_tspec_ip,
                "ref": ref,
                "refs": refs,
                "group_ref": group_ref,
                "tile_refs": tile_refs_sg,
                "eff_group_ref": eff_group_ref_sg,
            }
            if mode_raw == "split_grid":
                total_sg_tiles = rows_sg * cols_sg
                virt_tile_ids: list[str] = []
                for t_i in range(total_sg_tiles):
                    t_ref_tok = tile_refs_sg[t_i] if t_i < len(tile_refs_sg) else None
                    stage_b_key = t_ref_tok or f"__sgtile_{idx}_{t_i}"
                    v_tid = f"virt_{idx}_tile_{t_i}"
                    virt_tile_ids.append(v_tid)
                    r_i, c_i = divmod(t_i, cols_sg)
                    v_tile = {
                        "id": v_tid,
                        "ref": t_ref_tok,
                        "from_stage_b_ref": stage_b_key,
                        "node_type": "image",
                        "title": f"{tspec['title']} · 分镜 #{t_i + 1}",
                        "is_group": False,
                        "position_x": _safe_float(tspec.get("position_x"), 180.0) + 360.0 + c_i * 340.0,
                        "position_y": _safe_float(tspec.get("position_y"), 180.0) + r_i * 280.0,
                        "url": "",
                        "object_key": None,
                        "mime_type": "image/png",
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": "",
                        "output": {},
                        "config": {},
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_tile, ref=t_ref_tok)
                v_sg_grp = {
                    "id": f"virt_grp_sg_{idx}",
                    "ref": eff_group_ref_sg,
                    "from_stage_b_ref": None,
                    "node_type": "text",
                    "title": str(raw_op.get("group_title") or f"{tspec['title']} · {grid_str} 切分镜组"),
                    "is_group": True,
                    "position_x": 0.0,
                    "position_y": 0.0,
                    "url": "",
                    "object_key": None,
                    "mime_type": "",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": {},
                    "config": {"is_group": True, "member_node_ids": virt_tile_ids},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_sg_grp, ref=eff_group_ref_sg)
            elif not save_as_new and inplace_ref_ip:
                upd_ip = _clone_vspec(tspec)
                upd_ip["from_stage_b_ref"] = inplace_ref_ip
                upd_ip["url"] = ""
                upd_ip["object_key"] = None
                virtual_nodes[upd_ip["id"]] = upd_ip
                if upd_ip.get("ref"):
                    virtual_nodes[str(upd_ip["ref"])] = upd_ip
                eff_ip_ref = ref or (refs[0] if refs else None)
                if eff_ip_ref:
                    sim_aliases.bind_ref(eff_ip_ref, str(upd_ip["id"]))
                    virtual_nodes[eff_ip_ref] = upd_ip
            else:
                eff_ip_ref = ref or (refs[0] if refs else None)
                if eff_ip_ref:
                    v_img = {
                        "id": f"virt_{idx}_{eff_ip_ref}",
                        "ref": eff_ip_ref,
                        "from_stage_b_ref": eff_ip_ref,
                        "node_type": "image",
                        "title": tspec["title"],
                        "is_group": False,
                        "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                        "position_y": _safe_float(tspec.get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": "image/png",
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": "",
                        "output": {},
                        "config": {},
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_img, ref=eff_ip_ref)

        elif op_name == "export_rough_cut":
            raw_vid_tokens = _as_str_list(
                raw_op.get("video_targets")
                if "video_targets" in raw_op
                else raw_op.get("targets")
            )
            if not raw_vid_tokens and raw_op.get("group"):
                raw_vid_tokens = _as_str_list(raw_op.get("group"))

            clip_specs: list[dict[str, Any]] = []
            seen_vids: set[str] = set()
            explicit_in_flight_vids: list[str] = []
            group_in_flight_vids: list[str] = []
            unresolved_rc_tokens: list[str] = []
            dropped_unready_targets: list[str] = []
            for vtok in raw_vid_tokens:
                vspec = _sim_resolve_spec(vtok)
                if vspec is None:
                    unresolved_rc_tokens.append(str(vtok))
                    continue
                if vspec["is_group"]:
                    grp_ready_vids: list[dict[str, Any]] = []
                    grp_inflight_vids: list[str] = []
                    grp_ready_imgs: list[dict[str, Any]] = []
                    grp_inflight_imgs: list[str] = []
                    for mid in list((vspec.get("config") or {}).get("member_node_ids") or []):
                        msp = _sim_resolve_spec(str(mid))
                        if msp is None or msp["is_group"] or msp["node_type"] not in ("video", "image"):
                            continue
                        m_ready = bool(
                            (msp["url"] or msp.get("from_stage_b_ref"))
                            and not _is_svg_output(dict(msp.get("output") or {}))
                        )
                        m_inflight = str(msp.get("status") or "").lower() in (
                            "pending",
                            "queued",
                            "generating",
                            "needs_review",
                        )
                        if msp["node_type"] == "video":
                            if m_ready:
                                grp_ready_vids.append(msp)
                            elif m_inflight:
                                m_al = sim_aliases.alias_of(str(msp["id"]))
                                grp_inflight_vids.append(
                                    f"{m_al}「{msp.get('title', '')}」({msp.get('status')})"
                                )
                        else:
                            if m_ready:
                                grp_ready_imgs.append(msp)
                            elif m_inflight:
                                m_al = sim_aliases.alias_of(str(msp["id"]))
                                grp_inflight_imgs.append(
                                    f"{m_al}「{msp.get('title', '')}」({msp.get('status')})"
                                )
                    # In storyboard groups with ANY video members (ready or in-flight), exclude
                    # keyframe images so static keyframes never interleave before animated clips!
                    if grp_ready_vids or grp_inflight_vids:
                        grp_vspecs = _sort_storyboard_video_specs(grp_ready_vids, sim_edges)
                        group_in_flight_vids.extend(grp_inflight_vids)
                    else:
                        grp_vspecs = _sort_storyboard_video_specs(grp_ready_imgs, sim_edges)
                        group_in_flight_vids.extend(grp_inflight_imgs)
                    for gm in grp_vspecs:
                        gid_m = str(gm["id"])
                        if gid_m not in seen_vids:
                            seen_vids.add(gid_m)
                            clip_specs.append(_clone_vspec(gm))
                elif vspec["node_type"] in ("video", "image"):
                    if str(vspec["id"]) in seen_vids:
                        continue
                    if (vspec["url"] or vspec.get("from_stage_b_ref")) and not _is_svg_output(
                        vspec["output"]
                    ):
                        seen_vids.add(str(vspec["id"]))
                        clip_specs.append(_clone_vspec(vspec))
                    elif str(vspec.get("status") or "").lower() in (
                        "pending",
                        "queued",
                        "generating",
                        "needs_review",
                    ):
                        v_al = sim_aliases.alias_of(str(vspec["id"]))
                        explicit_in_flight_vids.append(
                            f"{v_al}「{vspec.get('title', '')}」({vspec.get('status')})"
                        )
                    else:
                        v_al = sim_aliases.alias_of(str(vspec["id"]))
                        dropped_unready_targets.append(
                            f"{v_al}「{vspec.get('title', '')}」({vspec.get('status') or '无文件'})"
                        )
                else:
                    v_al = sim_aliases.alias_of(str(vspec["id"]))
                    unresolved_rc_tokens.append(
                        f"{v_al}「{vspec.get('title', '')}」(类型:{vspec.get('node_type')})"
                    )

            if explicit_in_flight_vids:
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"目标视频/图片仍在生成中（{'、'.join(explicit_in_flight_vids[:6])}），"
                        "请先调用 await_generations() 等待生成完成后再执行 export_rough_cut"
                    ),
                }
                continue

            in_flight_vids = [*explicit_in_flight_vids, *group_in_flight_vids]
            if not clip_specs:
                if in_flight_vids:
                    err_rc = (
                        f"目标视频/图片仍在生成中（{'、'.join(in_flight_vids[:6])}），"
                        "请先调用 await_generations() 等待生成完成后再执行 export_rough_cut"
                    )
                else:
                    err_rc = "未找到可合成的已生成视频或图片分镜节点"
                staged_media[idx] = {
                    "ok": False,
                    "error": err_rc,
                }
                continue

            rc_warnings: list[str] = []
            if unresolved_rc_tokens:
                rc_warnings.append(
                    f"已忽略无法解析或非视频/图片目标（{len(unresolved_rc_tokens)} 项）："
                    f"{'、'.join(unresolved_rc_tokens[:6])}"
                )
            if dropped_unready_targets:
                rc_warnings.append(
                    f"已忽略无可用媒体的目标（{len(dropped_unready_targets)} 项）："
                    f"{'、'.join(dropped_unready_targets[:6])}"
                )
            if group_in_flight_vids:
                rc_warnings.append(
                    f"已跳过仍在生成中的分组镜头（{len(group_in_flight_vids)} 项）："
                    f"{'、'.join(group_in_flight_vids[:6])}"
                )
            if len(clip_specs) > 24:
                rc_warnings.append(
                    f"共解析到 {len(clip_specs)} 个镜头，已按单次粗剪上限截断为前 24 项"
                    f"（已忽略后 {len(clip_specs) - 24} 项）"
                )

            clip_auth_err: str | None = None
            for cspec_chk in clip_specs[:24]:
                clip_auth_err = await _verify_stage_a_spec_authorized(cspec_chk)
                if clip_auth_err:
                    break
            if clip_auth_err:
                staged_media[idx] = {"ok": False, "error": clip_auth_err, "refused": True}
                continue

            aud_tok = str(raw_op.get("audio_target") or "").strip()
            aud_spec: dict[str, Any] | None = None
            if aud_tok:
                aud_resolved = _sim_resolve_spec(aud_tok)
                if aud_resolved is None or aud_resolved["node_type"] != "audio":
                    staged_media[idx] = {
                        "ok": False,
                        "error": f"未找到有效的配音音频节点 ({aud_tok})",
                    }
                    continue
                aud_auth_err = await _verify_stage_a_spec_authorized(aud_resolved)
                if aud_auth_err:
                    staged_media[idx] = {"ok": False, "error": aud_auth_err, "refused": True}
                    continue
                aud_spec = _clone_vspec(aud_resolved)

            bgm_tok = str(raw_op.get("bgm_target") or raw_op.get("bgm_node_id") or "").strip()
            bgm_spec: dict[str, Any] | None = None
            if bgm_tok:
                bgm_resolved = _sim_resolve_spec(bgm_tok)
                if bgm_resolved is None or bgm_resolved["node_type"] != "audio":
                    staged_media[idx] = {
                        "ok": False,
                        "error": f"未找到有效的 BGM 音频节点 ({bgm_tok})",
                    }
                    continue
                bgm_auth_err = await _verify_stage_a_spec_authorized(bgm_resolved)
                if bgm_auth_err:
                    staged_media[idx] = {"ok": False, "error": bgm_auth_err, "refused": True}
                    continue
                bgm_spec = _clone_vspec(bgm_resolved)
            bgm_url = str(raw_op.get("bgm_url") or "").strip() or None
            if bgm_url:
                bgm_url_err = await _verify_stage_a_url_or_key_authorized(bgm_url, None, None)
                if bgm_url_err:
                    staged_media[idx] = {"ok": False, "error": bgm_url_err, "refused": True}
                    continue

            # Pair per-shot TTS audio nodes when no global `audio_target` (skip `audio_drive` & `music`/`sfx`)
            per_clip_vo_specs: list[dict[str, Any] | None] = []
            bgm_id_excl = bgm_spec["id"] if bgm_spec else None
            for cspec in clip_specs[:24]:
                paired: dict[str, Any] | None = None
                if aud_spec is None:
                    cid = str(cspec["id"])
                    for e in sim_edges:
                        e_meta = e.get("edge_meta") or {}
                        if str(e_meta.get("relation") or "").strip().lower() == "derived":
                            continue
                        e_slot, _ = normalize_edge_slot(e_meta.get("slot"))
                        if e_slot == "audio_drive":
                            continue
                        nb_id = (
                            e["source_node_id"]
                            if e["target_node_id"] == cid
                            else (e["target_node_id"] if e["source_node_id"] == cid else None)
                        )
                        if nb_id and nb_id != bgm_id_excl:
                            nb_sp = _sim_resolve_spec(str(nb_id))
                            if (
                                nb_sp is not None
                                and not nb_sp["is_group"]
                                and nb_sp["node_type"] == "audio"
                                and (nb_sp["url"] or nb_sp.get("from_stage_b_ref"))
                            ):
                                nb_purpose = (
                                    str(
                                        ((nb_sp.get("config") or {}).get("params") or {}).get(
                                            "purpose"
                                        )
                                        or ""
                                    )
                                    .strip()
                                    .lower()
                                )
                                if nb_purpose in ("music", "sfx"):
                                    continue
                                if await _verify_stage_a_spec_authorized(nb_sp) is None:
                                    paired = _clone_vspec(nb_sp)
                                    break
                per_clip_vo_specs.append(paired)

            sub_tok = str(raw_op.get("subtitle_target") or "").strip()
            sub_spec: dict[str, Any] | None = None
            sub_text = str(raw_op.get("subtitle_srt") or "").strip()
            if sub_tok:
                sub_resolved = _sim_resolve_spec(sub_tok)
                if sub_resolved is None or sub_resolved["is_group"]:
                    staged_media[idx] = {
                        "ok": False,
                        "error": f"未找到有效的字幕节点 ({sub_tok})",
                    }
                    continue
                sub_spec = _clone_vspec(sub_resolved)
                if not sub_text:
                    sub_text = sub_spec["text"] or sub_spec["transcript"] or sub_spec["prompt"]

            res_str = str(raw_op.get("resolution") or "720p").strip().lower()
            cut_res: Literal["720p", "1080p"] = "1080p" if res_str == "1080p" else "720p"
            cam_raw = str(raw_op.get("clip_audio_mode") or "duck").strip().lower()
            clip_aud_mode: Literal["keep", "duck", "mute"] = (
                "keep" if cam_raw == "keep" else ("mute" if cam_raw == "mute" else "duck")
            )
            cut_ratio_req = str(raw_op.get("ratio") or "auto").strip() or "auto"
            bgm_vol_req = _safe_float(raw_op.get("bgm_volume_db"), -12.0)
            ref = str(raw_op.get("ref") or "").strip() or None

            from app.services.sfx_catalog import resolve_sfx_path
            from app.services.timeline_spec import (
                ALL_TRANSITIONS,
                SUBTITLE_PRESETS,
                XFADE_TRANSITIONS,
                apply_timeline_ops,
                build_initial_timeline_spec,
                collect_timeline_media_refs,
                normalize_transition_type,
                spec_to_storage_dict,
            )

            raw_trans_val = raw_op.get("transition") if raw_op.get("transition") is not None else "cut"
            trans_dur_req: Any = None
            if isinstance(raw_trans_val, dict):
                norm_trans = normalize_transition_type(raw_trans_val.get("type"))
                trans_dur_req = raw_trans_val.get("duration_sec")
            else:
                norm_trans = normalize_transition_type(raw_trans_val)
                trans_dur_req = (
                    raw_op.get("transition_duration_sec")
                    if raw_op.get("transition_duration_sec") is not None
                    else raw_op.get("transition_sec")
                )
            if norm_trans not in ALL_TRANSITIONS:
                staged_media[idx] = {
                    "ok": False,
                    "error": f"不支持的转场类型「{raw_trans_val}」（可选：{'/'.join(sorted(ALL_TRANSITIONS))}）",
                }
                continue

            raw_explicit_cues = (
                raw_op.get("subtitles")
                if raw_op.get("subtitles") is not None
                else raw_op.get("cues")
            )
            explicit_cues_rc, explicit_cues_err = _normalize_rough_cut_explicit_cues(
                raw_explicit_cues
            )
            if explicit_cues_err:
                staged_media[idx] = {"ok": False, "error": explicit_cues_err}
                continue
            auto_align_subs_rc = bool(raw_op.get("auto_align_subtitles", False))

            raw_sub_style = str(
                raw_op.get("subtitle_style") or raw_op.get("style_preset") or ""
            ).strip()
            if raw_sub_style and raw_sub_style not in SUBTITLE_PRESETS:
                staged_media[idx] = {
                    "ok": False,
                    "error": f"不支持的字幕样式「{raw_sub_style}」（可选：{'/'.join(sorted(SUBTITLE_PRESETS))}）",
                }
                continue

            stage_a_ratio_hints: list[str] = []
            stage_a_dim_hints: list[tuple[int, int]] = []
            for cs_a in clip_specs[:24]:
                cs_a_out = dict(cs_a.get("output") or {})
                cs_a_params = dict(((cs_a.get("config") or {}).get("params")) or {})
                r_a = str(cs_a_out.get("ratio") or cs_a_params.get("ratio") or "").strip()
                if r_a:
                    stage_a_ratio_hints.append(r_a)
                ow_a = _safe_float(cs_a_out.get("width"), 0.0)
                oh_a = _safe_float(cs_a_out.get("height"), 0.0)
                if ow_a > 0 and oh_a > 0:
                    stage_a_dim_hints.append((int(round(ow_a)), int(round(oh_a))))
            eff_sub_style_a = raw_sub_style or _infer_rough_cut_default_sub_style(
                cut_ratio_req, stage_a_ratio_hints, stage_a_dim_hints
            )

            raw_sfx_items = raw_op.get("sfx_items")
            sfx_ops_rc: list[dict[str, Any]] = []
            if raw_sfx_items is not None:
                if not isinstance(raw_sfx_items, list) or any(
                    not isinstance(it, dict) for it in raw_sfx_items
                ):
                    staged_media[idx] = {
                        "ok": False,
                        "error": (
                            "sfx_items 必须是音效对象列表"
                            '（如 [{"sfx_id": "sfx://whoosh_fast_01", "anchor_clip_id": "v_02"}]）'
                        ),
                    }
                    continue
                for sfx_it in raw_sfx_items:
                    it_type = str(sfx_it.get("type") or sfx_it.get("op") or "").strip()
                    if bgm_spec is None and not bgm_url and it_type != "add_transition_sfx":
                        raw_cand_tok = str(
                            sfx_it.get("node_id")
                            or sfx_it.get("target")
                            or sfx_it.get("sfx_id")
                            or ""
                        ).strip()
                        if raw_cand_tok and not raw_cand_tok.lower().startswith("sfx://"):
                            cand_sp = _sim_resolve_spec(raw_cand_tok) or (
                                _sim_resolve_spec(raw_cand_tok.lstrip("@").strip())
                                if raw_cand_tok.startswith("@")
                                else None
                            )
                            if (
                                cand_sp is not None
                                and not cand_sp.get("is_group")
                                and cand_sp.get("node_type") == "audio"
                            ):
                                cand_purpose = _extract_audio_purpose_from_spec(cand_sp)
                                cand_title = str(cand_sp.get("title") or "").strip()
                                is_music_cand = (cand_purpose == "music") or bool(
                                    re.match(
                                        r"^\s*(?:【[^】]*】\s*)?(?:配乐|bgm)",
                                        cand_title,
                                        re.IGNORECASE,
                                    )
                                )
                                raw_st_it = sfx_it.get("start_sec")
                                st_is_zero = raw_st_it in (None, 0, 0.0) or (
                                    isinstance(raw_st_it, (int, float))
                                    and not isinstance(raw_st_it, bool)
                                    and float(raw_st_it) == 0.0
                                )
                                raw_anc_it = sfx_it.get("anchor_clip_id")
                                anc_is_t0 = raw_anc_it in (None, "", "v_01") or (
                                    isinstance(raw_anc_it, str)
                                    and raw_anc_it.strip() in ("", "v_01")
                                )
                                raw_off_it = sfx_it.get("anchor_offset_sec")
                                off_is_zero = raw_off_it in (None, 0, 0.0) or (
                                    isinstance(raw_off_it, (int, float))
                                    and not isinstance(raw_off_it, bool)
                                    and float(raw_off_it) == 0.0
                                )
                                if (
                                    is_music_cand
                                    and st_is_zero
                                    and anc_is_t0
                                    and off_is_zero
                                    and await _verify_stage_a_spec_authorized(cand_sp) is None
                                ):
                                    bgm_spec = _clone_vspec(cand_sp)
                                    if (
                                        "bgm_volume_db" not in raw_op
                                        and sfx_it.get("volume_db") is not None
                                    ):
                                        bgm_vol_req = _safe_float(
                                            sfx_it.get("volume_db"), bgm_vol_req
                                        )
                                    per_clip_vo_specs = [
                                        (None if (vs and vs.get("id") == bgm_spec["id"]) else vs)
                                        for vs in per_clip_vo_specs
                                    ]
                                    continue
                    if it_type in ("add_sfx", "add_transition_sfx"):
                        sfx_ops_rc.append(dict(sfx_it))
                    else:
                        sfx_ops_rc.append({"type": "add_sfx", **sfx_it})

            post_init_ops_rc: list[dict[str, Any]] = []
            if trans_dur_req is not None and len(clip_specs[:24]) > 1 and norm_trans != "none":
                post_init_ops_rc.append(
                    {
                        "type": "set_transition",
                        "all": True,
                        "transition": norm_trans,
                        "duration_sec": trans_dur_req,
                    }
                )
            if explicit_cues_rc is not None:
                post_init_ops_rc.append(
                    {
                        "op": "set_subtitle",
                        "enabled": True,
                        "style_preset": eff_sub_style_a,
                        "cues": explicit_cues_rc,
                    }
                )
            elif raw_sub_style or sub_text:
                post_init_ops_rc.append(
                    {"op": "set_subtitle", "style_preset": eff_sub_style_a}
                )
            post_init_ops_rc.extend(sfx_ops_rc)

            def _rc_sim_node_resolver(ref_tok: str) -> Any:
                tok_s = str(ref_tok or "").strip()
                if not tok_s:
                    return None
                sp_r = _sim_resolve_spec(tok_s)
                if sp_r is None and tok_s.startswith("@"):
                    sp_r = _sim_resolve_spec(tok_s.lstrip("@").strip())
                if sp_r is None or sp_r.get("is_group"):
                    return None
                return _vspec_to_media_ref_info(sp_r)

            try:
                prelim_spec = build_initial_timeline_spec(
                    video=[_vspec_to_media_ref_info(cs) for cs in clip_specs[:24]],
                    per_clip_voice=[
                        (_vspec_to_media_ref_info(vs) if vs else None)
                        for vs in per_clip_vo_specs[:24]
                    ],
                    global_voice=_vspec_to_media_ref_info(aud_spec) if aud_spec else None,
                    bgm=_vspec_to_media_ref_info(bgm_spec) if bgm_spec else None,
                    bgm_volume_db=bgm_vol_req,
                    subtitle_text="" if explicit_cues_rc is not None else sub_text,
                    subtitle_node_id=str(sub_spec["id"]) if sub_spec else None,
                    transition=norm_trans,
                    resolution=cut_res,
                    ratio=cut_ratio_req,
                    clip_audio_mode=clip_aud_mode,
                )
                if post_init_ops_rc:
                    prelim_ops_res = apply_timeline_ops(
                        prelim_spec,
                        post_init_ops_rc,
                        node_resolver=_rc_sim_node_resolver,
                        sfx_resolver=_make_sfx_resolver(),
                    )
                    prelim_spec = prelim_ops_res.spec
            except ValueError as exc:
                staged_media[idx] = {"ok": False, "error": str(exc)}
                continue

            sfx_node_specs_rc: dict[str, dict[str, Any]] = {}
            sfx_auth_err_rc: str | None = None
            missing_builtin_sfx_rc: str | None = None
            known_rc_nids = {
                *(str(cs["id"]) for cs in clip_specs[:24]),
                *(str(vs["id"]) for vs in per_clip_vo_specs[:24] if vs),
                *([str(aud_spec["id"])] if aud_spec else []),
                *([str(bgm_spec["id"])] if bgm_spec else []),
            }
            for mref in collect_timeline_media_refs(prelim_spec):
                if mref.sfx_id:
                    if resolve_sfx_path(mref.sfx_id) is None:
                        missing_builtin_sfx_rc = mref.sfx_id
                        break
                elif mref.node_id and mref.node_id not in known_rc_nids:
                    sfx_sp = _sim_resolve_spec(mref.node_id)
                    if sfx_sp is None or sfx_sp.get("is_group"):
                        sfx_auth_err_rc = f"未找到音效节点 ({mref.node_id})"
                        break
                    sfx_auth_err_rc = await _verify_stage_a_spec_authorized(sfx_sp)
                    if sfx_auth_err_rc:
                        break
                    sfx_node_specs_rc[mref.node_id] = _clone_vspec(sfx_sp)
            if missing_builtin_sfx_rc:
                staged_media[idx] = {
                    "ok": False,
                    "error": f"内置音效文件不存在：{missing_builtin_sfx_rc}",
                }
                continue
            if sfx_auth_err_rc:
                staged_media[idx] = {"ok": False, "error": sfx_auth_err_rc, "refused": True}
                continue

            sim_aliases._rebuild_title_index()
            rc_resolver_snapshot = {
                nid_k: _vspec_to_media_ref_info(vsp_k)
                for nid_k, vsp_k in virtual_nodes.items()
                if not vsp_k.get("is_group")
            }
            for al_k, nid_target in sim_aliases.alias_to_id.items():
                if nid_target in rc_resolver_snapshot:
                    rc_resolver_snapshot[al_k] = rc_resolver_snapshot[nid_target]
            for ref_k, nid_target in sim_aliases.ref_to_id.items():
                if nid_target in rc_resolver_snapshot:
                    rc_resolver_snapshot[ref_k] = rc_resolver_snapshot[nid_target]
            for title_k, nids_t in sim_aliases.title_to_ids.items():
                if len(nids_t) == 1 and nids_t[0] in rc_resolver_snapshot:
                    rc_resolver_snapshot[title_k] = rc_resolver_snapshot[nids_t[0]]

            prelim_spec_v1 = prelim_spec.model_copy(update={"revision": 1}, deep=True)
            eff_rc_b_ref = ref or f"__rc_{idx}"
            stage_a_jobs[idx] = {
                "op": "export_rough_cut",
                "clip_specs": clip_specs[:24],
                "per_clip_vo_specs": per_clip_vo_specs[:24],
                "aud_spec": aud_spec,
                "bgm_spec": bgm_spec,
                "bgm_url": bgm_url,
                "bgm_volume_db": bgm_vol_req,
                "sub_spec": sub_spec,
                "sub_text": sub_text,
                "explicit_cues": explicit_cues_rc,
                "auto_align_subtitles": auto_align_subs_rc,
                "raw_sub_style": raw_sub_style,
                "resolution": cut_res,
                "ratio": cut_ratio_req,
                "transition": "fade" if norm_trans == "fade_black" else "cut",
                "norm_transition": norm_trans,
                "post_init_ops": post_init_ops_rc,
                "sfx_node_specs": sfx_node_specs_rc,
                "resolver_snapshot": rc_resolver_snapshot,
                "clip_audio_mode": clip_aud_mode,
                "rc_warnings": rc_warnings,
                "ref": ref,
                "stage_b_ref": eff_rc_b_ref,
            }
            if ref:
                v_rc = {
                    "id": f"virt_{idx}_{ref}",
                    "ref": ref,
                    "from_stage_b_ref": eff_rc_b_ref,
                    "from_stage_b_tl_ref": eff_rc_b_ref,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": "video",
                    "status": "done",
                    "title": str(raw_op.get("title") or "分镜粗剪成片"),
                    "is_group": False,
                    "position_x": 360.0,
                    "position_y": 180.0,
                    "url": "",
                    "object_key": None,
                    "mime_type": "video/mp4",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": {},
                    "config": {"timeline_spec": spec_to_storage_dict(prelim_spec_v1)},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_rc, ref=ref)

        elif op_name == "edit_timeline":
            from app.services.sfx_catalog import resolve_sfx_path
            from app.services.timeline_spec import (
                TimelineOpsResult,
                apply_timeline_ops,
                bump_revision,
                collect_timeline_media_refs,
                normalize_timeline_spec,
                spec_to_storage_dict,
                validate_media_refs,
            )

            raw_tl_target = str(raw_op.get("target") or "").strip()
            tspec_tl = _sim_resolve_spec(raw_tl_target)
            if tspec_tl is None and raw_tl_target.startswith("@"):
                tspec_tl = _sim_resolve_spec(raw_tl_target.lstrip("@").strip())
            if tspec_tl is None or tspec_tl["is_group"]:
                staged_media[idx] = {
                    "ok": False,
                    "error": f"未找到目标成片节点 ({raw_tl_target or '未提供 target'})",
                }
                continue
            if tspec_tl["node_type"] != "video" or not isinstance(
                (tspec_tl.get("config") or {}).get("timeline_spec"), dict
            ):
                staged_media[idx] = {
                    "ok": False,
                    "error": "目标节点不是成片时间轴工程（缺少 timeline_spec）；新建成片请使用 export_rough_cut",
                }
                continue
            if tspec_tl.get("orm_node") is not None:
                err_tl_w = await _check_node_writable(tspec_tl["orm_node"], deps)
                if err_tl_w:
                    staged_media[idx] = {"ok": False, "error": err_tl_w, "refused": True}
                    continue

            try:
                expected_rev = _coerce_optional_revision(raw_op.get("expected_revision"))
            except ValueError as exc:
                staged_media[idx] = {"ok": False, "error": str(exc)}
                continue

            try:
                base_tl_spec, norm_tl_warns = normalize_timeline_spec(
                    (tspec_tl["config"])["timeline_spec"]
                )
            except ValueError as exc:
                staged_media[idx] = {"ok": False, "error": f"原时间轴数据异常：{exc}"}
                continue

            if expected_rev is not None and int(base_tl_spec.revision) != int(expected_rev):
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"时间轴版本冲突：expected_revision={expected_rev}，当前为 r{base_tl_spec.revision}；"
                        "请先调用 inspect(detail=\"timeline\") 读取最新时间轴后再增量编辑"
                    ),
                }
                continue

            render_tl = _coerce_timeline_bool(raw_op.get("render"), default=False)
            quality_raw = str(raw_op.get("quality") or "final").strip().lower()
            quality_tl: Literal["final", "proxy"] = "proxy" if quality_raw == "proxy" else "final"

            raw_tl_ops = (
                raw_op.get("timeline_ops") if "timeline_ops" in raw_op else raw_op.get("ops")
            )
            if raw_tl_ops is None:
                tl_ops_raw_list: list[dict[str, Any]] = []
            elif not isinstance(raw_tl_ops, list) or any(
                not isinstance(it, dict) for it in raw_tl_ops
            ):
                staged_media[idx] = {
                    "ok": False,
                    "error": "timeline_ops 必须是操作对象列表（如 [{\"type\": \"add_sfx\", ...}]）",
                }
                continue
            else:
                tl_ops_raw_list = [dict(it) for it in raw_tl_ops]

            if not tl_ops_raw_list and not render_tl:
                staged_media[idx] = {
                    "ok": False,
                    "error": "timeline_ops 不能为空（如需直接渲染当前草稿请设置 render=true）",
                }
                continue

            tl_ops_list = _enrich_timeline_ops_for_sim(tl_ops_raw_list, _sim_resolve_spec)

            def _tl_sim_node_resolver(ref_tok: str) -> Any:
                tok_s = str(ref_tok or "").strip()
                if not tok_s:
                    return None
                sp_r = _sim_resolve_spec(tok_s)
                if sp_r is None and tok_s.startswith("@"):
                    sp_r = _sim_resolve_spec(tok_s.lstrip("@").strip())
                if sp_r is None or sp_r.get("is_group"):
                    return None
                return _vspec_to_media_ref_info(sp_r)

            needs_anchors_tl = any(
                str(op_i.get("type") or op_i.get("op") or "").strip() == "snap_to_anchors"
                for op_i in tl_ops_list
            )
            try:
                if tl_ops_list:
                    stage_a_tl_res = apply_timeline_ops(
                        base_tl_spec,
                        tl_ops_list,
                        node_resolver=_tl_sim_node_resolver,
                        sfx_resolver=_make_sfx_resolver(),
                        anchor_provider=(lambda _s: []) if needs_anchors_tl else None,
                    )
                else:
                    stage_a_tl_res = TimelineOpsResult(
                        spec=base_tl_spec.model_copy(deep=True),
                        change_summary=["保持当前时间轴草稿并执行渲染"],
                        warnings=[],
                    )
            except ValueError as exc:
                staged_media[idx] = {"ok": False, "error": str(exc)}
                continue

            # Collect referenced canvas nodes & builtin SFX for validation and pre-authorization
            candidate_nids: set[str] = set()
            for mref in collect_timeline_media_refs(base_tl_spec):
                if mref.node_id:
                    candidate_nids.add(mref.node_id)
            for mref in collect_timeline_media_refs(stage_a_tl_res.spec):
                if mref.node_id:
                    candidate_nids.add(mref.node_id)
            if stage_a_tl_res.spec.subtitle and stage_a_tl_res.spec.subtitle.source_node_id:
                candidate_nids.add(stage_a_tl_res.spec.subtitle.source_node_id)

            media_vspecs_tl: dict[str, dict[str, Any]] = {}
            refs_info_tl: dict[str, Any] = {}
            virt_ref_map_tl: dict[str, tuple[str, tuple[int, int] | None]] = {}
            resolved_nid_remap_tl: dict[str, str] = {}
            tl_auth_err: str | None = None
            for cand_nid in candidate_nids:
                sp_m = _sim_resolve_spec(cand_nid)
                if sp_m is None or sp_m.get("is_group"):
                    continue
                real_sim_id = str(sp_m["id"])
                if real_sim_id != cand_nid:
                    resolved_nid_remap_tl[cand_nid] = real_sim_id
                cloned_m = _clone_vspec(sp_m)
                media_vspecs_tl[real_sim_id] = cloned_m
                info_m = _vspec_to_media_ref_info(cloned_m)
                refs_info_tl[real_sim_id] = info_m
                refs_info_tl[cand_nid] = info_m
                if real_sim_id.startswith("virt_"):
                    tok_v = str(cloned_m.get("ref") or cloned_m.get("from_stage_b_ref") or "")
                    if tok_v.startswith("__"):
                        tok_v = str(cloned_m.get("ref") or "")
                    op_i_v = cloned_m.get("source_op_idx")
                    sub_i_v = int(cloned_m.get("source_sub_idx") or 0)
                    virt_ref_map_tl[real_sim_id] = (
                        tok_v,
                        (int(op_i_v), sub_i_v) if op_i_v is not None else None,
                    )
                if cloned_m.get("node_type") in ("video", "audio", "image") and (
                    cloned_m.get("url") or cloned_m.get("from_stage_b_ref")
                ):
                    tl_auth_err = await _verify_stage_a_spec_authorized(cloned_m)
                    if tl_auth_err:
                        break
            if tl_auth_err:
                staged_media[idx] = {"ok": False, "error": tl_auth_err, "refused": True}
                continue

            tl_ref_report = validate_media_refs(stage_a_tl_res.spec, refs_info_tl)
            if render_tl and tl_ref_report.offline:
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"以下片段素材离线：{'、'.join(tl_ref_report.offline)}"
                        + (f"（{'；'.join(tl_ref_report.warnings[:3])}）" if tl_ref_report.warnings else "")
                    ),
                }
                continue

            missing_sfx_tl: str | None = None
            for mref in collect_timeline_media_refs(stage_a_tl_res.spec):
                if mref.sfx_id and resolve_sfx_path(mref.sfx_id) is None:
                    missing_sfx_tl = mref.sfx_id
                    break
            if render_tl and missing_sfx_tl:
                staged_media[idx] = {
                    "ok": False,
                    "error": f"内置音效文件不存在：{missing_sfx_tl}",
                }
                continue

            # Update virtual target node in Stage A so subsequent ops in same batch chain cleanly
            upd_tl_v = _clone_vspec(tspec_tl)
            sim_bumped_tl = bump_revision(
                stage_a_tl_res.spec.model_copy(
                    update={"revision": int(base_tl_spec.revision)}, deep=True
                )
            )
            upd_tl_v["config"]["timeline_spec"] = spec_to_storage_dict(sim_bumped_tl)
            if raw_op.get("title") is not None and str(raw_op["title"]).strip():
                upd_tl_v["title"] = str(raw_op["title"]).strip()[:200]
                sim_aliases.id_to_title[upd_tl_v["id"]] = upd_tl_v["title"]
            target_tl_ref_in = str(tspec_tl.get("from_stage_b_tl_ref") or "").strip() or None
            runs_in_stage_b_tl = bool(render_tl or needs_anchors_tl or target_tl_ref_in)
            is_final_render_tl = bool(render_tl and quality_tl == "final")
            eff_tl_spec_ref = f"__tl_spec_{idx}" if runs_in_stage_b_tl else None
            eff_tl_media_b_ref = (
                (str(upd_tl_v.get("ref") or "").strip() or f"__tl_{idx}")
                if is_final_render_tl
                else None
            )
            upd_tl_v["from_stage_b_tl_ref"] = eff_tl_spec_ref
            if is_final_render_tl:
                upd_tl_v["from_stage_b_ref"] = eff_tl_media_b_ref
            virtual_nodes[upd_tl_v["id"]] = upd_tl_v
            if upd_tl_v.get("ref"):
                virtual_nodes[str(upd_tl_v["ref"])] = upd_tl_v

            target_op_idx_tl = tspec_tl.get("source_op_idx")
            target_op_ref_tl = (
                (int(target_op_idx_tl), int(tspec_tl.get("source_sub_idx") or 0))
                if target_op_idx_tl is not None
                else None
            )
            sim_aliases._rebuild_title_index()
            sim_resolver_snapshot = {
                nid_k: _vspec_to_media_ref_info(vsp_k)
                for nid_k, vsp_k in virtual_nodes.items()
                if not vsp_k.get("is_group")
            }
            for al_k, nid_Target in sim_aliases.alias_to_id.items():
                if nid_Target in sim_resolver_snapshot:
                    sim_resolver_snapshot[al_k] = sim_resolver_snapshot[nid_Target]
            for ref_k, nid_Target in sim_aliases.ref_to_id.items():
                if nid_Target in sim_resolver_snapshot:
                    sim_resolver_snapshot[ref_k] = sim_resolver_snapshot[nid_Target]
            for title_k, nids_t in sim_aliases.title_to_ids.items():
                if len(nids_t) == 1 and nids_t[0] in sim_resolver_snapshot:
                    sim_resolver_snapshot[title_k] = sim_resolver_snapshot[nids_t[0]]

            if runs_in_stage_b_tl:
                stage_a_jobs[idx] = {
                    "op": "edit_timeline",
                    "target_spec": _clone_vspec(tspec_tl),
                    "target_from_stage_b_tl_ref": target_tl_ref_in,
                    "out_stage_b_tl_ref": eff_tl_spec_ref,
                    "out_stage_b_ref": eff_tl_media_b_ref,
                    "target_op_ref": target_op_ref_tl,
                    "base_spec": base_tl_spec,
                    "base_revision": int(base_tl_spec.revision),
                    "expected_revision": expected_rev,
                    "norm_warnings": norm_tl_warns,
                    "tl_ops_list": tl_ops_list,
                    "needs_anchors": needs_anchors_tl,
                    "render": render_tl,
                    "quality": quality_tl,
                    "media_vspecs": media_vspecs_tl,
                    "resolver_snapshot": sim_resolver_snapshot,
                    "virt_ref_map": virt_ref_map_tl,
                    "resolved_nid_remap": resolved_nid_remap_tl,
                }
            else:
                staged_media[idx] = {
                    "ok": True,
                    "rendered": False,
                    "spec": stage_a_tl_res.spec,
                    "base_revision": int(base_tl_spec.revision),
                    "expected_revision": expected_rev,
                    "target_op_ref": target_op_ref_tl,
                    "change_summary": list(stage_a_tl_res.change_summary),
                    "warnings": [*norm_tl_warns, *stage_a_tl_res.warnings],
                    "virt_ref_map": virt_ref_map_tl,
                    "resolved_nid_remap": resolved_nid_remap_tl,
                    "uploaded_keys": [],
                }

        elif op_name == "video_breakdown":
            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
                staged_media[idx] = {"ok": False, "error": "未找到目标视频节点"}
                continue
            if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(
                dict(tspec.get("output") or {})
            ):
                staged_media[idx] = {"ok": False, "error": "目标视频节点尚未生成或上传真实视频文件"}
                continue
            auth_err = await _verify_stage_a_spec_authorized(tspec)
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue
            sens_raw = str(raw_op.get("sensitivity") or "auto").strip().lower()
            sens_val: Literal["auto", "fine", "coarse"] = (
                "fine" if sens_raw == "fine" else ("coarse" if sens_raw == "coarse" else "auto")
            )
            max_shots_vb = max(2, min(16, _safe_int(raw_op.get("max_shots"), 8)))
            ref = str(raw_op.get("ref") or "").strip() or None
            stage_a_jobs[idx] = {
                "op": "video_breakdown",
                "target_spec": _clone_vspec(tspec),
                "max_shots": max_shots_vb,
                "sensitivity": sens_val,
                "adaptation_hint": str(raw_op.get("adaptation_hint") or "").strip()[:600] or None,
                "ref": ref,
            }
            if ref:
                v_vb_grp = {
                    "id": f"virt_grp_vb_{idx}",
                    "ref": ref,
                    "from_stage_b_ref": None,
                    "from_stage_b_tl_ref": None,
                    "node_type": "text",
                    "title": str(raw_op.get("group_title") or f"分镜拉片 · {tspec['title']}"),
                    "is_group": True,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0) + 420.0,
                    "position_y": _safe_float(tspec.get("position_y"), 180.0),
                    "url": "",
                    "object_key": None,
                    "mime_type": "",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": {},
                    "config": {"is_group": True, "member_node_ids": []},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_vb_grp, ref=ref)

    # Always close clean PostgreSQL/SQLite read transaction BEFORE Stage B runs FFmpeg/Pillow/HTTP!
    await _release_clean_read_tx()

    if not stage_a_jobs:
        return staged_media, all_uploaded_keys

    # ---------------- STAGE B: Lock-Free Worker Thread Media Stage ----------------
    staged_ref_outputs: dict[str, dict[str, Any]] = {}
    staged_tl_specs: dict[str, dict[str, Any]] = {}

    def _hydrate_from_staged_ref(spec: dict[str, Any]) -> dict[str, Any]:
        b_ref = spec.get("from_stage_b_ref")
        if b_ref and b_ref in staged_ref_outputs:
            merged = dict(spec)
            merged.update(staged_ref_outputs[b_ref])
            return merged
        return spec

    def _is_stage_b_internal_authorized(
        src_url: str | None,
        src_obj_key: str | None = None,
    ) -> bool:
        return bool(
            is_internal_storage_url(str(src_url or ""), deps.storage)
            or str(src_obj_key or "").strip()
        )

    stage_b_loop = asyncio.get_running_loop()

    for idx in sorted(stage_a_jobs.keys()):
        job = stage_a_jobs[idx]
        op_type = job["op"]
        op_uploaded_keys: list[str] = []
        cancel_token = SubprocessCancelToken()
        ctx_tok = activate_subprocess_cancel_token(cancel_token)

        try:
            with tempfile.TemporaryDirectory(prefix=f"lumen_stageb_{op_type}_") as tmp_str:
                tmp_dir = Path(tmp_str)
                try:
                    if op_type == "video_clip":
                        tspec = _hydrate_from_staged_ref(job["target_spec"])
                        if job["mode"] == "extract_audio":
                            out_fmt_vc = job.get("output_format", "wav")

                            def _do_video_extract_audio(
                                tspec: dict[str, Any] = tspec,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                                out_fmt_vc: Literal["mp3", "wav"] = out_fmt_vc,
                            ) -> tuple[bytes, float]:
                                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                src_path = load_studio_media_to_path_sync(
                                    tspec["url"],
                                    tmp_dir,
                                    filename_prefix="src_vid_aud",
                                    default_ext=".mp4",
                                    storage=deps.storage,
                                    object_key=tspec.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        tspec["url"], tspec.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                ed_raw = job.get("end_sec")
                                eff_ed = float(ed_raw) if (ed_raw is not None and float(ed_raw) > 0) else None
                                return _run_extract_audio_from_video_sync(
                                    ffmpeg_exe=ffmpeg_exe,
                                    in_path=src_path,
                                    start_sec=float(job.get("start_sec") or 0.0),
                                    eff_end=eff_ed,
                                    volume_gain_db=float(job.get("volume_gain_db") or 0.0),
                                    normalize_loudness=bool(job.get("normalize_loudness", False)),
                                    output_format=out_fmt_vc,
                                    work_dir=tmp_dir,
                                )

                            aud_bytes_vc, aud_dur_vc = await asyncio.wait_for(
                                asyncio.to_thread(_do_video_extract_audio),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            a_mime_vc = "audio/mpeg" if out_fmt_vc == "mp3" else "audio/wav"
                            a_key_vc = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/audio_clips",
                                filename=f"extracted_audio.{out_fmt_vc}",
                                content_type=a_mime_vc,
                            )
                            stored_a_vc = await deps.storage.put_bytes(
                                aud_bytes_vc, object_key=a_key_vc, content_type=a_mime_vc
                            )
                            op_uploaded_keys.append(stored_a_vc.object_key)
                            all_uploaded_keys.append(stored_a_vc.object_key)
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "extract_audio",
                                "save_as_new": True,
                                "stored": stored_a_vc,
                                "mime_type": a_mime_vc,
                                "output_format": out_fmt_vc,
                                "duration": round(aud_dur_vc, 2),
                                "uploaded_keys": op_uploaded_keys,
                            }
                            a_payload_vc = {
                                "url": stored_a_vc.public_url,
                                "object_key": stored_a_vc.object_key,
                            }
                            if job.get("ref"):
                                staged_ref_outputs[str(job["ref"])] = a_payload_vc
                            for r_name in job.get("refs") or []:
                                if r_name:
                                    staged_ref_outputs[str(r_name)] = a_payload_vc
                            continue

                        sub_ref_name = job.get("sub_stage_b_ref")
                        sub_text_eff = job["sub_text"]
                        if not sub_text_eff and sub_ref_name and sub_ref_name in staged_ref_outputs:
                            sub_text_eff = str(staged_ref_outputs[sub_ref_name].get("text") or "")

                        def _do_video_clip(
                            tspec: dict[str, Any] = tspec,
                            tmp_dir: Path = tmp_dir,
                            job: dict[str, Any] = job,
                            sub_text_eff: str = sub_text_eff,
                        ) -> list[tuple[str, bytes, bytes | None, float]]:
                            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                            src_path = load_studio_media_to_path_sync(
                                tspec["url"],
                                tmp_dir,
                                filename_prefix="src_vid",
                                default_ext=".mp4",
                                storage=deps.storage,
                                object_key=tspec.get("object_key"),
                                authorized_internal=_is_stage_b_internal_authorized(
                                    tspec["url"], tspec.get("object_key")
                                ),
                                event_loop=stage_b_loop,
                            )
                            has_audio, total_dur = probe_video_stream_sync(ffmpeg_exe, src_path)
                            eff_total = total_dur if total_dur > 0 else 5.0
                            mode = job["mode"]
                            clip_specs_run: list[tuple[float, float, str]] = []
                            if mode == "split":
                                raw_segs = job.get("segments")
                                if raw_segs:
                                    for s_i, seg in enumerate(raw_segs[:8]):
                                        if isinstance(seg, dict):
                                            st = max(0.0, _safe_float(seg.get("start_sec"), 0.0))
                                            ed = _safe_float(seg.get("end_sec"), eff_total)
                                            if ed > st + 0.1:
                                                stitle = (
                                                    str(seg.get("title") or "").strip()[:200]
                                                    or f"{tspec['title']} · 片段 {s_i + 1}"
                                                )
                                                clip_specs_run.append((st, min(eff_total, ed), stitle))
                                if not clip_specs_run:
                                    sc = job["split_count"]
                                    seg_len = max(0.25, eff_total / sc)
                                    for s_i in range(sc):
                                        st = round(s_i * seg_len, 3)
                                        ed = eff_total if s_i == sc - 1 else round((s_i + 1) * seg_len, 3)
                                        clip_specs_run.append(
                                            (st, max(st + 0.2, ed), f"{tspec['title']} · 片段 {s_i + 1}")
                                        )
                            elif mode == "burn_subtitles":
                                st = min(job["start_sec"], max(0.0, eff_total - 0.2))
                                ed_raw = job["end_sec"]
                                ed = (
                                    min(eff_total, max(st + 0.2, float(ed_raw)))
                                    if (ed_raw is not None and ed_raw > 0)
                                    else eff_total
                                )
                                clip_specs_run.append((st, ed, f"{tspec['title']} · 字幕版"))
                            else:
                                st = min(job["start_sec"], max(0.0, eff_total - 0.2))
                                ed_raw = job["end_sec"]
                                ed = (
                                    min(eff_total, max(st + 0.2, float(ed_raw)))
                                    if (ed_raw is not None and ed_raw > 0)
                                    else eff_total
                                )
                                clip_specs_run.append((st, ed, f"{tspec['title']} · 裁剪"))

                            return _run_video_clips_pipeline_sync(
                                ffmpeg_exe=ffmpeg_exe,
                                src_video_path=src_path,
                                has_audio=has_audio,
                                clip_specs=clip_specs_run,
                                raw_subtitle_text=sub_text_eff if mode == "burn_subtitles" else (sub_text_eff or ""),
                                work_dir=tmp_dir,
                            )

                        raw_clips = await asyncio.wait_for(
                            asyncio.to_thread(_do_video_clip),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        uploaded_segments: list[dict[str, Any]] = []
                        for seg_idx, (seg_title, mp4_bytes, thumb_bytes, seg_dur) in enumerate(raw_clips):
                            v_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/video_clips",
                                filename=f"clip_{seg_idx + 1}.mp4",
                                content_type="video/mp4",
                            )
                            stored_v = await deps.storage.put_bytes(
                                mp4_bytes, object_key=v_key, content_type="video/mp4"
                            )
                            op_uploaded_keys.append(stored_v.object_key)
                            all_uploaded_keys.append(stored_v.object_key)
                            thumb_url = stored_v.public_url
                            thumb_object_key: str | None = None
                            if thumb_bytes:
                                t_key = deps.storage.build_object_key(
                                    category=f"canvas/{deps.canvas_id}/video_clips",
                                    filename=f"clip_{seg_idx + 1}_thumb.png",
                                    content_type="image/png",
                                )
                                stored_t = await deps.storage.put_bytes(
                                    thumb_bytes, object_key=t_key, content_type="image/png"
                                )
                                op_uploaded_keys.append(stored_t.object_key)
                                all_uploaded_keys.append(stored_t.object_key)
                                thumb_url = stored_t.public_url
                                thumb_object_key = stored_t.object_key
                            uploaded_segments.append(
                                {
                                    "title": seg_title,
                                    "stored": stored_v,
                                    "thumbnail_url": thumb_url,
                                    "thumbnail_object_key": thumb_object_key,
                                    "duration": seg_dur,
                                }
                            )

                        staged_media[idx] = {
                            "ok": True,
                            "mode": job["mode"],
                            "save_as_new": job["save_as_new"],
                            "segments": uploaded_segments,
                            "sub_node_id": job["sub_node_id"],
                            "uploaded_keys": op_uploaded_keys,
                        }
                        if uploaded_segments:
                            s0 = uploaded_segments[0]["stored"]
                            s0_payload = {
                                "url": s0.public_url,
                                "object_key": s0.object_key,
                                "last_frame_url": "",
                            }
                            if job.get("inplace_ref"):
                                staged_ref_outputs[str(job["inplace_ref"])] = s0_payload
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = s0_payload
                        for r_i, r_name in enumerate(job["refs"]):
                            if r_i < len(uploaded_segments):
                                si = uploaded_segments[r_i]["stored"]
                                staged_ref_outputs[r_name] = {
                                    "url": si.public_url,
                                    "object_key": si.object_key,
                                    "last_frame_url": "",
                                }

                    elif op_type in ("extract_video_frame", "extend_video"):
                        tspec = _hydrate_from_staged_ref(job["target_spec"])
                        which = "last" if op_type == "extend_video" else job["which"]
                        ts_sec = None if op_type == "extend_video" else job["timestamp_sec"]
                        if op_type == "extend_video":
                            job_exact = True
                            job_smart_sharp = False
                        else:
                            job_exact = bool(job.get("exact", False))
                            job_smart_sharp = bool(job.get("smart_sharp", not job_exact))
                        fast_last_url = (
                            tspec.get("last_frame_url") or ""
                            if (
                                which == "last"
                                and ts_sec is None
                                and (op_type == "extend_video" or job_exact or not job_smart_sharp)
                            )
                            else ""
                        )

                        def _do_extract_frame(
                            fast_last_url: str = fast_last_url,
                            tspec: dict[str, Any] = tspec,
                            tmp_dir: Path = tmp_dir,
                            which: str = which,
                            ts_sec: float | None = ts_sec,
                            job_exact: bool = job_exact,
                            job_smart_sharp: bool = job_smart_sharp,
                        ) -> tuple[bytes, int, int, str]:
                            if fast_last_url:
                                try:
                                    img_bytes, mime = load_studio_media_bytes_sync(
                                        fast_last_url,
                                        storage=deps.storage,
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            fast_last_url
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    Image.MAX_IMAGE_PIXELS = MAX_STUDIO_IMAGE_PIXELS
                                    with Image.open(io.BytesIO(img_bytes)) as im:
                                        w, h = im.width, im.height
                                    norm_mime = mime if mime.startswith("image/") else "image/png"
                                    return img_bytes, w, h, norm_mime
                                except Exception:
                                    pass
                            src_path = load_studio_media_to_path_sync(
                                tspec["url"],
                                tmp_dir,
                                filename_prefix="src_vid",
                                default_ext=".mp4",
                                storage=deps.storage,
                                object_key=tspec.get("object_key"),
                                authorized_internal=_is_stage_b_internal_authorized(
                                    tspec["url"], tspec.get("object_key")
                                ),
                                event_loop=stage_b_loop,
                            )
                            png_bytes, w, h = extract_video_frame_sync(
                                src_path,
                                which=which,
                                timestamp_sec=ts_sec,
                                exact=job_exact,
                                smart_sharp=job_smart_sharp,
                            )
                            return png_bytes, w, h, "image/png"

                        frame_bytes, fw, fh, fmime = await asyncio.wait_for(
                            asyncio.to_thread(_do_extract_frame),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        ext = ".jpg" if fmime == "image/jpeg" else ".png"
                        f_key = deps.storage.build_object_key(
                            category=f"canvas/{deps.canvas_id}/frames",
                            filename=f"frame_{which}{ext}",
                            content_type=fmime,
                        )
                        stored_f = await deps.storage.put_bytes(
                            frame_bytes, object_key=f_key, content_type=fmime
                        )
                        op_uploaded_keys.append(stored_f.object_key)
                        all_uploaded_keys.append(stored_f.object_key)
                        staged_media[idx] = {
                            "ok": True,
                            "mode": "last_frame" if op_type == "extend_video" else None,
                            "degraded_from_native": bool(job.get("degraded_from_native", False)),
                            "stored": stored_f,
                            "width": fw,
                            "height": fh,
                            "mime_type": fmime,
                            "which": which,
                            "timestamp_sec": ts_sec,
                            "uploaded_keys": op_uploaded_keys,
                        }
                        frame_ref_b = (
                            job.get("frame_ref") if op_type == "extend_video" else job.get("ref")
                        )
                        if frame_ref_b:
                            staged_ref_outputs[str(frame_ref_b)] = {
                                "url": stored_f.public_url,
                                "object_key": stored_f.object_key,
                            }

                    elif op_type == "audio_clip":
                        if job["mode"] == "concat":
                            out_fmt = job["output_format"]
                            hydrated_specs = [
                                _hydrate_from_staged_ref(cs)
                                for cs in list(job.get("target_specs") or [])
                            ]

                            def _do_audio_concat(
                                specs_in: list[dict[str, Any]] = hydrated_specs,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                                out_fmt: str = out_fmt,
                            ) -> tuple[bytes, float]:
                                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                in_paths: list[Path] = []
                                for ci, cs in enumerate(specs_in):
                                    c_path = load_studio_media_to_path_sync(
                                        cs["url"],
                                        tmp_dir,
                                        filename_prefix=f"src_cat_{ci}",
                                        default_ext=".wav",
                                        storage=deps.storage,
                                        object_key=cs.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            cs["url"], cs.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    in_paths.append(c_path)
                                return _run_audio_concat_sync(
                                    ffmpeg_exe=ffmpeg_exe,
                                    in_paths=in_paths,
                                    gap_sec=float(job.get("gap_sec", 0.3)),
                                    volume_gain_db=float(job.get("volume_gain_db", 0.0)),
                                    normalize_loudness=bool(job.get("normalize_loudness", False)),
                                    output_format=out_fmt,
                                    work_dir=tmp_dir,
                                )

                            aud_bytes, aud_dur = await asyncio.wait_for(
                                asyncio.to_thread(_do_audio_concat),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            a_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
                            a_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/audio_clips",
                                filename=f"audio_concat.{out_fmt}",
                                content_type=a_mime,
                            )
                            stored_a = await deps.storage.put_bytes(
                                aud_bytes, object_key=a_key, content_type=a_mime
                            )
                            op_uploaded_keys.append(stored_a.object_key)
                            all_uploaded_keys.append(stored_a.object_key)
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "concat",
                                "save_as_new": True,
                                "stored": stored_a,
                                "mime_type": a_mime,
                                "duration": round(aud_dur, 2),
                                "target_tokens": list(job.get("target_tokens") or []),
                                "uploaded_keys": op_uploaded_keys,
                            }
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = {
                                    "url": stored_a.public_url,
                                    "object_key": stored_a.object_key,
                                }
                            continue

                        tspec = _hydrate_from_staged_ref(job["target_spec"])
                        if job["mode"] == "extract_audio":
                            out_fmt = job["output_format"]

                            def _do_audio_extract_from_video(
                                tspec: dict[str, Any] = tspec,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                                out_fmt: Literal["mp3", "wav"] = out_fmt,
                            ) -> tuple[bytes, float]:
                                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                in_path = load_studio_media_to_path_sync(
                                    tspec["url"],
                                    tmp_dir,
                                    filename_prefix="src_vid_ea",
                                    default_ext=".mp4",
                                    storage=deps.storage,
                                    object_key=tspec.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        tspec["url"], tspec.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                ed_raw = job.get("end_sec")
                                eff_ed = float(ed_raw) if (ed_raw is not None and float(ed_raw) > 0) else None
                                return _run_extract_audio_from_video_sync(
                                    ffmpeg_exe=ffmpeg_exe,
                                    in_path=in_path,
                                    start_sec=float(job.get("start_sec") or 0.0),
                                    eff_end=eff_ed,
                                    volume_gain_db=float(job.get("volume_gain_db") or 0.0),
                                    normalize_loudness=bool(job.get("normalize_loudness", False)),
                                    output_format=out_fmt,
                                    work_dir=tmp_dir,
                                )

                            aud_bytes, aud_dur = await asyncio.wait_for(
                                asyncio.to_thread(_do_audio_extract_from_video),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            a_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
                            a_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/audio_clips",
                                filename=f"extracted_audio.{out_fmt}",
                                content_type=a_mime,
                            )
                            stored_a = await deps.storage.put_bytes(
                                aud_bytes, object_key=a_key, content_type=a_mime
                            )
                            op_uploaded_keys.append(stored_a.object_key)
                            all_uploaded_keys.append(stored_a.object_key)
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "extract_audio",
                                "save_as_new": True,
                                "stored": stored_a,
                                "mime_type": a_mime,
                                "output_format": out_fmt,
                                "duration": round(aud_dur, 2),
                                "uploaded_keys": op_uploaded_keys,
                            }
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = {
                                    "url": stored_a.public_url,
                                    "object_key": stored_a.object_key,
                                }
                            continue

                        if job["mode"] == "process":
                            out_fmt = job["output_format"]

                            def _do_audio_proc(
                                tspec: dict[str, Any] = tspec,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                                out_fmt: str = out_fmt,
                            ) -> tuple[bytes, float]:
                                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                in_path = load_studio_media_to_path_sync(
                                    tspec["url"],
                                    tmp_dir,
                                    filename_prefix="src_aud",
                                    default_ext=".wav",
                                    storage=deps.storage,
                                    object_key=tspec.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        tspec["url"], tspec.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                dur = probe_audio_duration_sync(ffmpeg_exe, in_path)
                                eff_total = dur if dur > 0 else 10.0
                                st = min(job["start_sec"], max(0.0, eff_total - 0.2))
                                ed_raw = job["end_sec"]
                                ed = (
                                    min(eff_total, max(st + 0.2, float(ed_raw)))
                                    if (ed_raw is not None and ed_raw > 0)
                                    else eff_total
                                )
                                return _run_audio_process_sync(
                                    ffmpeg_exe=ffmpeg_exe,
                                    in_path=in_path,
                                    start_sec=st,
                                    eff_end=ed,
                                    fade_in_sec=job["fade_in_sec"],
                                    fade_out_sec=job["fade_out_sec"],
                                    volume_gain_db=job["volume_gain_db"],
                                    normalize_loudness=job["normalize_loudness"],
                                    pitch_semitones=float(job.get("pitch_semitones") or 0.0),
                                    speed=float(job.get("speed") or 1.0),
                                    output_format=out_fmt,
                                    work_dir=tmp_dir,
                                )

                            aud_bytes, aud_dur = await asyncio.wait_for(
                                asyncio.to_thread(_do_audio_proc),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            a_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
                            a_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/audio_clips",
                                filename=f"audio_clip.{out_fmt}",
                                content_type=a_mime,
                            )
                            stored_a = await deps.storage.put_bytes(
                                aud_bytes, object_key=a_key, content_type=a_mime
                            )
                            op_uploaded_keys.append(stored_a.object_key)
                            all_uploaded_keys.append(stored_a.object_key)
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "process",
                                "save_as_new": job["save_as_new"],
                                "stored": stored_a,
                                "mime_type": a_mime,
                                "duration": round(aud_dur, 2),
                                "applied_ops": list(job.get("applied_ops") or []),
                                "uploaded_keys": op_uploaded_keys,
                            }
                            a_payload = {
                                "url": stored_a.public_url,
                                "object_key": stored_a.object_key,
                            }
                            if job.get("inplace_ref"):
                                staged_ref_outputs[str(job["inplace_ref"])] = a_payload
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = a_payload
                        else:
                            # `extract_subtitles` (lock-free Stage B delegating to shared 3-tier Ark waterfall!)
                            async def _run_sub_extract_stage_b(
                                tspec: dict[str, Any] = tspec,
                                tmp_dir: Path = tmp_dir,
                                job: dict[str, Any] = job,
                            ) -> tuple[str, float, float]:
                                from types import SimpleNamespace

                                from app.services.audio_clip import (
                                    extract_subtitles_via_ark_waterfall,
                                )

                                a_out_spec = dict(tspec.get("output") or {})
                                a_cfg_spec = dict(tspec.get("config") or {})

                                def _load_and_probe_aud() -> tuple[Path, float]:
                                    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                                    in_path = load_studio_media_to_path_sync(
                                        tspec["url"],
                                        tmp_dir,
                                        filename_prefix="src_aud_sub",
                                        default_ext=".wav",
                                        storage=deps.storage,
                                        object_key=tspec.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            tspec["url"], tspec.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    dur = probe_audio_duration_sync(ffmpeg_exe, in_path)
                                    fallback_d = _safe_float(a_out_spec.get("duration"), 5.0)
                                    if fallback_d > 3600.0:
                                        fallback_d /= 1000.0
                                    eff_d = dur if dur > 0 else max(3.0, fallback_d)
                                    return in_path, eff_d

                                existing_srt_tgt = str(a_out_spec.get("subtitle_srt") or "").strip()
                                existing_srt_src = str(
                                    a_out_spec.get("subtitle_source_srt") or ""
                                ).strip()
                                in_path: Path | None = None
                                if (existing_srt_tgt or existing_srt_src) and not job["dialogue_hint"]:
                                    eff_dur = max(0.0, _safe_float(a_out_spec.get("duration"), 0.0))
                                    if eff_dur > 3600.0:
                                        eff_dur /= 1000.0
                                    if eff_dur <= 0.0:
                                        in_path, eff_dur = await asyncio.to_thread(
                                            _load_and_probe_aud
                                        )
                                else:
                                    in_path, eff_dur = await asyncio.to_thread(
                                        _load_and_probe_aud
                                    )

                                node_proxy = SimpleNamespace(
                                    id=str(tspec.get("id") or ""),
                                    title=str(tspec.get("title") or "音频"),
                                    node_type="audio",
                                    output=a_out_spec,
                                    config=a_cfg_spec,
                                )
                                eff_models = job.get("user_models") or deps.models
                                srt_md, _dialogue_txt = await extract_subtitles_via_ark_waterfall(
                                    models=eff_models,
                                    storage=deps.storage,
                                    node=node_proxy,
                                    audio_url=str(tspec.get("url") or ""),
                                    dialogue_hint=job["dialogue_hint"],
                                    probed_duration=eff_dur,
                                    local_fallback_path=in_path,
                                )
                                if not (srt_md or "").strip():
                                    raise ValueError(
                                        "未能从音频识别出人声台词（若为纯器乐或未配置语音识别密钥，"
                                        "可通过 dialogue_hint 传入台词文本生成时间轴 SRT）"
                                    )
                                return srt_md, eff_dur, 0.0

                            srt_text, sub_dur, sub_llm_cost = await asyncio.wait_for(
                                _run_sub_extract_stage_b(),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            staged_media[idx] = {
                                "ok": True,
                                "mode": "extract_subtitles",
                                "srt_text": srt_text,
                                "duration": round(sub_dur, 2),
                                "llm_cost_cny": sub_llm_cost,
                                "uploaded_keys": [],
                            }
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = {"text": srt_text}

                    elif op_type == "image_process":
                        tspec = _hydrate_from_staged_ref(job["target_spec"])
                        im_mode = job["mode"]

                        def _do_img_proc(
                            tspec: dict[str, Any] = tspec,
                            im_mode: str = im_mode,
                            job: dict[str, Any] = job,
                        ) -> list[tuple[bytes, int, int, str]]:
                            img_bytes, _ = load_studio_media_bytes_sync(
                                tspec["url"],
                                storage=deps.storage,
                                object_key=tspec.get("object_key"),
                                authorized_internal=_is_stage_b_internal_authorized(
                                    tspec["url"], tspec.get("object_key")
                                ),
                                event_loop=stage_b_loop,
                            )
                            return process_image_studio_sync(
                                img_bytes,
                                mode=im_mode,
                                grid=job["grid"],
                                crop_pct=job["crop_pct"],
                                target_size=job["target_size"],
                                relight_opts=job.get("relight_opts"),
                            )

                        tiles = await asyncio.wait_for(
                            asyncio.to_thread(_do_img_proc),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        uploaded_tiles: list[dict[str, Any]] = []
                        for t_i, (t_bytes, tw, th, tmime) in enumerate(tiles):
                            t_key = deps.storage.build_object_key(
                                category=f"canvas/{deps.canvas_id}/image_studio",
                                filename=f"{im_mode}_{t_i + 1}.png",
                                content_type=tmime,
                            )
                            stored_tile = await deps.storage.put_bytes(
                                t_bytes, object_key=t_key, content_type=tmime
                            )
                            op_uploaded_keys.append(stored_tile.object_key)
                            all_uploaded_keys.append(stored_tile.object_key)
                            uploaded_tiles.append(
                                {
                                    "stored": stored_tile,
                                    "width": tw,
                                    "height": th,
                                    "mime_type": tmime,
                                }
                            )
                        staged_media[idx] = {
                            "ok": True,
                            "mode": im_mode,
                            "grid": job["grid"],
                            "save_as_new": job["save_as_new"],
                            "tiles": uploaded_tiles,
                            "uploaded_keys": op_uploaded_keys,
                        }
                        if im_mode == "split_grid":
                            tile_refs_b: list[str | None] = list(job.get("tile_refs") or [])
                            for t_i, ut in enumerate(uploaded_tiles):
                                sti = ut["stored"]
                                t_payload = {
                                    "url": sti.public_url,
                                    "object_key": sti.object_key,
                                }
                                staged_ref_outputs[f"__sgtile_{idx}_{t_i}"] = t_payload
                                if t_i < len(tile_refs_b) and tile_refs_b[t_i]:
                                    staged_ref_outputs[str(tile_refs_b[t_i])] = t_payload
                        elif uploaded_tiles:
                            st0 = uploaded_tiles[0]["stored"]
                            st0_payload = {
                                "url": st0.public_url,
                                "object_key": st0.object_key,
                            }
                            if job.get("inplace_ref"):
                                staged_ref_outputs[str(job["inplace_ref"])] = st0_payload
                            if job["ref"]:
                                staged_ref_outputs[job["ref"]] = st0_payload
                            for r_i, r_name in enumerate(job["refs"]):
                                if r_i < len(uploaded_tiles):
                                    sti = uploaded_tiles[r_i]["stored"]
                                    staged_ref_outputs[r_name] = {
                                        "url": sti.public_url,
                                        "object_key": sti.object_key,
                                    }

                    elif op_type == "export_rough_cut":
                        from app.services.sfx_catalog import resolve_sfx_path
                        from app.services.timeline_spec import (
                            XFADE_TRANSITIONS,
                            apply_timeline_ops,
                            build_initial_timeline_spec,
                            collect_timeline_media_refs,
                            compute_timeline_layout,
                            spec_to_storage_dict,
                        )

                        hydrated_clips = [_hydrate_from_staged_ref(cs) for cs in job["clip_specs"]]
                        hydrated_aud = (
                            _hydrate_from_staged_ref(job["aud_spec"]) if job["aud_spec"] else None
                        )
                        hydrated_bgm = (
                            _hydrate_from_staged_ref(job["bgm_spec"]) if job["bgm_spec"] else None
                        )
                        hydrated_per_vo = [
                            (_hydrate_from_staged_ref(vs) if vs else None)
                            for vs in job["per_clip_vo_specs"]
                        ]
                        hydrated_sfx_nodes: dict[str, dict[str, Any]] = {
                            sn_k: _hydrate_from_staged_ref(sn_sp)
                            for sn_k, sn_sp in dict(job.get("sfx_node_specs") or {}).items()
                        }
                        sub_txt_rc = job["sub_text"]
                        if not sub_txt_rc and job["sub_spec"]:
                            hs = _hydrate_from_staged_ref(job["sub_spec"])
                            sub_txt_rc = str(hs.get("text") or "")

                        rc_ratio_hints: list[str] = []
                        rc_dim_hints: list[tuple[int, int]] = []
                        rc_dim_hints_by_nid: dict[str, tuple[int, int]] = {}
                        for h_cs in hydrated_clips:
                            h_out = dict(h_cs.get("output") or {})
                            h_params = dict(((h_cs.get("config") or {}).get("params")) or {})
                            r_h = str(h_out.get("ratio") or h_params.get("ratio") or "").strip()
                            if r_h:
                                rc_ratio_hints.append(r_h)
                            ow_h = _safe_float(h_out.get("width"), 0.0)
                            oh_h = _safe_float(h_out.get("height"), 0.0)
                            if ow_h > 0 and oh_h > 0:
                                dims_hw = (int(round(ow_h)), int(round(oh_h)))
                                rc_dim_hints.append(dims_hw)
                                rc_dim_hints_by_nid[str(h_cs["id"])] = dims_hw

                        def _do_rough_cut(
                            hydrated_clips: list[dict[str, Any]] = hydrated_clips,
                            hydrated_per_vo: list[dict[str, Any] | None] = hydrated_per_vo,
                            hydrated_aud: dict[str, Any] | None = hydrated_aud,
                            hydrated_bgm: dict[str, Any] | None = hydrated_bgm,
                            hydrated_sfx_nodes: dict[str, dict[str, Any]] = hydrated_sfx_nodes,
                            sub_txt_rc: str = sub_txt_rc,
                            tmp_dir: Path = tmp_dir,
                            job: dict[str, Any] = job,
                            rc_ratio_hints: list[str] = rc_ratio_hints,
                            rc_dim_hints: list[tuple[int, int]] = rc_dim_hints,
                            rc_dim_hints_by_nid: dict[str, tuple[int, int]] = rc_dim_hints_by_nid,
                            cancel_token: Any = cancel_token,
                        ) -> tuple[bytes, float, int, int, str, dict[str, Any] | None, dict[str, Any]]:
                            ffmpeg_exe_rc = imageio_ffmpeg.get_ffmpeg_exe()
                            c_paths: list[Path] = []
                            clip_infos_b: list[Any] = []
                            for c_i, cs in enumerate(hydrated_clips):
                                is_img_c = cs.get("node_type") == "image"
                                cp = load_studio_media_to_path_sync(
                                    cs["url"],
                                    tmp_dir,
                                    filename_prefix=f"rc_clip_{c_i:02d}",
                                    default_ext=".png" if is_img_c else ".mp4",
                                    storage=deps.storage,
                                    object_key=cs.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        cs["url"], cs.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                c_paths.append(cp)
                                c_info = _vspec_to_media_ref_info(cs)
                                if not is_img_c and c_info.duration_sec is None:
                                    _, p_dur = probe_video_stream_sync(ffmpeg_exe_rc, cp)
                                    if p_dur > 0:
                                        c_info.duration_sec = round(p_dur, 3)
                                clip_infos_b.append(c_info)

                            vo_paths: list[Path | None] = []
                            per_vo_infos_b: list[Any] = []
                            for c_i, vs in enumerate(hydrated_per_vo):
                                if vs and vs.get("url"):
                                    vp = load_studio_media_to_path_sync(
                                        vs["url"],
                                        tmp_dir,
                                        filename_prefix=f"rc_cvo_{c_i:02d}",
                                        default_ext=".wav",
                                        storage=deps.storage,
                                        object_key=vs.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            vs["url"], vs.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    vo_paths.append(vp)
                                    v_info = _vspec_to_media_ref_info(vs)
                                    if v_info.duration_sec is None:
                                        vd = probe_audio_duration_sync(ffmpeg_exe_rc, vp)
                                        if vd > 0:
                                            v_info.duration_sec = round(vd, 3)
                                    per_vo_infos_b.append(v_info)
                                else:
                                    vo_paths.append(None)
                                    per_vo_infos_b.append(None)

                            a_path: Path | None = None
                            aud_info_b: Any = None
                            if hydrated_aud and hydrated_aud.get("url"):
                                a_path = load_studio_media_to_path_sync(
                                    hydrated_aud["url"],
                                    tmp_dir,
                                    filename_prefix="rc_global_vo",
                                    default_ext=".wav",
                                    storage=deps.storage,
                                    object_key=hydrated_aud.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        hydrated_aud["url"], hydrated_aud.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                aud_info_b = _vspec_to_media_ref_info(hydrated_aud)
                                if aud_info_b.duration_sec is None:
                                    ad = probe_audio_duration_sync(ffmpeg_exe_rc, a_path)
                                    if ad > 0:
                                        aud_info_b.duration_sec = round(ad, 3)

                            b_path: Path | None = None
                            bgm_info_b: Any = None
                            if hydrated_bgm and hydrated_bgm.get("url"):
                                b_path = load_studio_media_to_path_sync(
                                    hydrated_bgm["url"],
                                    tmp_dir,
                                    filename_prefix="rc_bgm_node",
                                    default_ext=".mp3",
                                    storage=deps.storage,
                                    object_key=hydrated_bgm.get("object_key"),
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        hydrated_bgm["url"], hydrated_bgm.get("object_key")
                                    ),
                                    event_loop=stage_b_loop,
                                )
                                bgm_info_b = _vspec_to_media_ref_info(hydrated_bgm)
                                if bgm_info_b.duration_sec is None:
                                    bd = probe_audio_duration_sync(ffmpeg_exe_rc, b_path)
                                    if bd > 0:
                                        bgm_info_b.duration_sec = round(bd, 3)
                            elif job["bgm_url"]:
                                b_path = load_studio_media_to_path_sync(
                                    job["bgm_url"],
                                    tmp_dir,
                                    filename_prefix="rc_bgm_url",
                                    default_ext=".mp3",
                                    storage=deps.storage,
                                    authorized_internal=_is_stage_b_internal_authorized(
                                        job["bgm_url"]
                                    ),
                                    event_loop=stage_b_loop,
                                )

                            sfx_node_paths: dict[str, Path] = {}
                            sfx_node_infos: dict[str, Any] = {}
                            for s_i, (sn_id, sn_sp) in enumerate(hydrated_sfx_nodes.items()):
                                if sn_sp.get("url"):
                                    sp_path = load_studio_media_to_path_sync(
                                        sn_sp["url"],
                                        tmp_dir,
                                        filename_prefix=f"rc_sfx_{s_i:02d}",
                                        default_ext=".mp3",
                                        storage=deps.storage,
                                        object_key=sn_sp.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            sn_sp["url"], sn_sp.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    sfx_node_paths[sn_id] = sp_path
                                    sn_info = _vspec_to_media_ref_info(sn_sp)
                                    if sn_info.duration_sec is None:
                                        sd = probe_audio_duration_sync(ffmpeg_exe_rc, sp_path)
                                        if sd > 0:
                                            sn_info.duration_sec = round(sd, 3)
                                    sfx_node_infos[sn_id] = sn_info

                            info_by_key: dict[str, Any] = {
                                **{ci.node_id: ci for ci in clip_infos_b},
                                **{vi.node_id: vi for vi in per_vo_infos_b if vi is not None},
                                **(
                                    {aud_info_b.node_id: aud_info_b}
                                    if aud_info_b is not None
                                    else {}
                                ),
                                **(
                                    {bgm_info_b.node_id: bgm_info_b}
                                    if bgm_info_b is not None
                                    else {}
                                ),
                                **sfx_node_infos,
                            }
                            for tok_snap, snap_info in dict(
                                job.get("resolver_snapshot") or {}
                            ).items():
                                snap_nid = getattr(snap_info, "node_id", None)
                                if snap_nid and snap_nid in info_by_key:
                                    info_by_key.setdefault(tok_snap, info_by_key[snap_nid])
                                else:
                                    info_by_key.setdefault(tok_snap, snap_info)
                            for sn_id, sn_sp in hydrated_sfx_nodes.items():
                                if sn_sp.get("ref") and sn_id in info_by_key:
                                    info_by_key[str(sn_sp["ref"])] = info_by_key[sn_id]

                            has_explicit_cues_b = job.get("explicit_cues") is not None
                            auto_align_req_b = bool(job.get("auto_align_subtitles", False))
                            is_srt_sub_txt = bool(sub_txt_rc and "-->" in sub_txt_rc)
                            eff_sub_style_b = str(job.get("raw_sub_style") or "").strip() or (
                                _infer_rough_cut_default_sub_style(
                                    job["ratio"], rc_ratio_hints, rc_dim_hints
                                )
                            )

                            built_spec = build_initial_timeline_spec(
                                video=clip_infos_b,
                                per_clip_voice=per_vo_infos_b,
                                global_voice=aud_info_b,
                                bgm=bgm_info_b,
                                bgm_volume_db=job["bgm_volume_db"],
                                subtitle_text=(
                                    sub_txt_rc
                                    if (not has_explicit_cues_b and is_srt_sub_txt)
                                    else ""
                                ),
                                subtitle_node_id=(
                                    str(job["sub_spec"]["id"]) if job["sub_spec"] else None
                                ),
                                transition=job["norm_transition"],
                                resolution=job["resolution"],
                                ratio=job["ratio"],
                                clip_audio_mode=job.get("clip_audio_mode", "duck"),
                            )

                            eff_post_ops_b: list[dict[str, Any]] = [
                                dict(op_it) for op_it in list(job.get("post_init_ops") or [])
                            ]
                            if has_explicit_cues_b:
                                for op_it in eff_post_ops_b:
                                    if (
                                        str(op_it.get("op") or op_it.get("type") or "")
                                        == "set_subtitle"
                                    ):
                                        op_it["style_preset"] = eff_sub_style_b
                            elif (sub_txt_rc and not is_srt_sub_txt) or (
                                auto_align_req_b and not is_srt_sub_txt
                            ):
                                script_for_align = sub_txt_rc.strip()
                                if not script_for_align and auto_align_req_b:
                                    script_for_align = _extract_script_from_media_spec(
                                        hydrated_aud, is_video=False
                                    )
                                    if (
                                        not script_for_align
                                        and len(hydrated_per_vo) == 1
                                        and hydrated_per_vo[0]
                                    ):
                                        script_for_align = _extract_script_from_media_spec(
                                            hydrated_per_vo[0], is_video=False
                                        )
                                    if not script_for_align and len(hydrated_clips) == 1:
                                        script_for_align = _extract_script_from_media_spec(
                                            hydrated_clips[0],
                                            is_video=(
                                                hydrated_clips[0].get("node_type") == "video"
                                            ),
                                        )
                                if script_for_align:
                                    tl_total_dur_b = compute_timeline_layout(
                                        built_spec
                                    ).total_duration_sec
                                    align_media_p: Path | None = a_path
                                    if align_media_p is None and len(vo_paths) == 1:
                                        align_media_p = vo_paths[0]
                                    if (
                                        align_media_p is None
                                        and c_paths
                                        and hydrated_clips[0].get("node_type") == "video"
                                    ):
                                        align_media_p = c_paths[0]
                                    aligned_cues_b = _align_script_cues_sync(
                                        script_for_align,
                                        align_media_p,
                                        tl_total_dur_b,
                                        ffmpeg_exe_rc,
                                    )
                                    if aligned_cues_b:
                                        eff_post_ops_b = [
                                            op_it
                                            for op_it in eff_post_ops_b
                                            if str(op_it.get("op") or op_it.get("type") or "")
                                            != "set_subtitle"
                                        ]
                                        eff_post_ops_b.insert(
                                            0,
                                            {
                                                "op": "set_subtitle",
                                                "enabled": True,
                                                "style_preset": eff_sub_style_b,
                                                "cues": aligned_cues_b,
                                                **(
                                                    {"source_node_id": str(job["sub_spec"]["id"])}
                                                    if job.get("sub_spec")
                                                    else {}
                                                ),
                                            },
                                        )
                            elif is_srt_sub_txt:
                                has_sub_op = False
                                for op_it in eff_post_ops_b:
                                    if (
                                        str(op_it.get("op") or op_it.get("type") or "")
                                        == "set_subtitle"
                                    ):
                                        op_it["style_preset"] = eff_sub_style_b
                                        op_it.setdefault("enabled", True)
                                        has_sub_op = True
                                if not has_sub_op:
                                    eff_post_ops_b.insert(
                                        0,
                                        {
                                            "op": "set_subtitle",
                                            "enabled": True,
                                            "style_preset": eff_sub_style_b,
                                        },
                                    )

                            if eff_post_ops_b:
                                post_res = apply_timeline_ops(
                                    built_spec,
                                    eff_post_ops_b,
                                    node_resolver=lambda tok: (
                                        info_by_key.get(str(tok).strip())
                                        or info_by_key.get(str(tok).strip().lstrip("@").strip())
                                    ),
                                    sfx_resolver=_make_sfx_resolver(),
                                )
                                built_spec = post_res.spec
                            built_spec = built_spec.model_copy(update={"revision": 1}, deep=True)
                            built_spec_dict = spec_to_storage_dict(built_spec)

                            has_image_clips = any(
                                cs.get("node_type") == "image" for cs in hydrated_clips
                            )
                            has_any_subtitles = bool(
                                sub_txt_rc
                                or has_explicit_cues_b
                                or auto_align_req_b
                                or (
                                    built_spec.subtitle is not None
                                    and built_spec.subtitle.enabled
                                    and bool(built_spec.subtitle.cues)
                                )
                            )
                            needs_tl_renderer = bool(
                                has_image_clips
                                or has_any_subtitles
                                or eff_post_ops_b
                                or job["norm_transition"] in XFADE_TRANSITIONS
                            )
                            if needs_tl_renderer:
                                from app.services.timeline_renderer import render_timeline_media_sync
                                from app.services.timeline_spec import TimelineBgmSpec

                                media_paths_rc: dict[str, Path] = {}
                                for cs, cp in zip(hydrated_clips, c_paths, strict=True):
                                    media_paths_rc[str(cs["id"])] = cp
                                for vs, vp in zip(hydrated_per_vo, vo_paths, strict=True):
                                    if vs and vp is not None:
                                        media_paths_rc[str(vs["id"])] = vp
                                if hydrated_aud and a_path is not None:
                                    media_paths_rc[str(hydrated_aud["id"])] = a_path
                                render_spec = built_spec
                                if hydrated_bgm and b_path is not None:
                                    media_paths_rc[str(hydrated_bgm["id"])] = b_path
                                elif b_path is not None:
                                    render_spec = built_spec.model_copy(deep=True)
                                    render_spec.bgm = TimelineBgmSpec(
                                        source_type="canvas_node",
                                        node_id="__legacy_bgm_url__",
                                        title="配乐",
                                        volume_db=max(
                                            -36.0, min(0.0, float(job["bgm_volume_db"]))
                                        ),
                                        fade_in_sec=0.0,
                                    )
                                    media_paths_rc["__legacy_bgm_url__"] = b_path
                                media_paths_rc.update(sfx_node_paths)
                                for mref in collect_timeline_media_refs(built_spec):
                                    if mref.sfx_id and mref.key not in media_paths_rc:
                                        sfx_p = resolve_sfx_path(mref.sfx_id)
                                        if sfx_p is None:
                                            raise RuntimeError(f"内置音效文件不存在：{mref.sfx_id}")
                                        media_paths_rc[mref.key] = sfx_p

                                tl_res = render_timeline_media_sync(
                                    spec=render_spec,
                                    media_paths=media_paths_rc,
                                    work_dir=tmp_dir,
                                    quality="final",
                                    cancel_token=cancel_token,
                                    node_dim_hints=rc_dim_hints_by_nid or None,
                                )
                                return (
                                    tl_res.path.read_bytes(),
                                    float(tl_res.duration_sec),
                                    int(tl_res.width),
                                    int(tl_res.height),
                                    str(tl_res.ratio),
                                    dict(tl_res.qc or {}),
                                    built_spec_dict,
                                )

                            out_b, out_dur, out_w, out_h, out_ratio = render_rough_cut_media_sync(
                                clip_paths=c_paths,
                                audio_path=a_path,
                                bgm_path=b_path,
                                bgm_volume_db=job["bgm_volume_db"],
                                raw_subtitle_text=sub_txt_rc,
                                resolution=job["resolution"],
                                ratio=job["ratio"],
                                transition=job["transition"],
                                work_dir=tmp_dir,
                                clip_audio_mode=job.get("clip_audio_mode", "duck"),
                                clip_voiceover_paths=vo_paths,
                                node_ratio_hints=rc_ratio_hints,
                                node_dim_hints=rc_dim_hints,
                            )
                            return out_b, out_dur, out_w, out_h, out_ratio, None, built_spec_dict

                        (
                            rc_bytes,
                            rc_dur,
                            rc_w,
                            rc_h,
                            rc_ratio,
                            rc_qc,
                            rc_spec_dict,
                        ) = await asyncio.wait_for(
                            asyncio.to_thread(_do_rough_cut),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        rc_key = deps.storage.build_object_key(
                            category=f"canvas/{deps.canvas_id}/rough_cuts",
                            filename="rough_cut.mp4",
                            content_type="video/mp4",
                        )
                        stored_rc = await deps.storage.put_bytes(
                            rc_bytes, object_key=rc_key, content_type="video/mp4"
                        )
                        op_uploaded_keys.append(stored_rc.object_key)
                        all_uploaded_keys.append(stored_rc.object_key)

                        def _spec_stage_c_ref(sp_obj: dict[str, Any] | None) -> tuple[str, tuple[int, int] | None]:
                            if not sp_obj:
                                return "", None
                            sp_id = str(sp_obj.get("id") or "")
                            if not sp_id.startswith("virt_"):
                                return sp_id, None
                            tok_c = str(sp_obj.get("ref") or sp_obj.get("from_stage_b_ref") or "")
                            if tok_c.startswith("__"):
                                tok_c = str(sp_obj.get("ref") or "")
                            op_idx_s = sp_obj.get("source_op_idx")
                            sub_idx_s = int(sp_obj.get("source_sub_idx") or 0)
                            op_ref = (int(op_idx_s), sub_idx_s) if op_idx_s is not None else None
                            return tok_c, op_ref

                        clip_tokens_rc: list[str] = []
                        clip_op_refs_rc: list[tuple[int, int] | None] = []
                        virt_ref_map_rc: dict[str, tuple[str, tuple[int, int] | None]] = {}
                        for cs in hydrated_clips:
                            ct_val, cop_val = _spec_stage_c_ref(cs)
                            clip_tokens_rc.append(ct_val)
                            clip_op_refs_rc.append(cop_val)
                            if str(cs.get("id") or "").startswith("virt_"):
                                virt_ref_map_rc[str(cs["id"])] = (ct_val, cop_val)
                        for vs in hydrated_per_vo:
                            if vs and str(vs.get("id") or "").startswith("virt_"):
                                virt_ref_map_rc[str(vs["id"])] = _spec_stage_c_ref(vs)
                        aud_tok_rc, aud_op_ref_rc = _spec_stage_c_ref(hydrated_aud)
                        if hydrated_aud and str(hydrated_aud.get("id") or "").startswith("virt_"):
                            virt_ref_map_rc[str(hydrated_aud["id"])] = (aud_tok_rc, aud_op_ref_rc)
                        bgm_tok_rc, bgm_op_ref_rc = _spec_stage_c_ref(hydrated_bgm)
                        if hydrated_bgm and str(hydrated_bgm.get("id") or "").startswith("virt_"):
                            virt_ref_map_rc[str(hydrated_bgm["id"])] = (bgm_tok_rc, bgm_op_ref_rc)
                        sub_tok_rc, sub_op_ref_rc = _spec_stage_c_ref(job["sub_spec"])
                        if job["sub_spec"] and str(job["sub_spec"].get("id") or "").startswith("virt_"):
                            virt_ref_map_rc[str(job["sub_spec"]["id"])] = (sub_tok_rc, sub_op_ref_rc)
                        sfx_stage_c_refs: list[tuple[str, tuple[int, int] | None]] = []
                        for sn_id, sn_sp in hydrated_sfx_nodes.items():
                            sn_ref_pair = _spec_stage_c_ref(sn_sp)
                            sfx_stage_c_refs.append(sn_ref_pair)
                            if sn_id.startswith("virt_"):
                                virt_ref_map_rc[sn_id] = sn_ref_pair

                        staged_media[idx] = {
                            "ok": True,
                            "stored": stored_rc,
                            "duration": round(rc_dur, 2),
                            "width": rc_w,
                            "height": rc_h,
                            "ratio": rc_ratio,
                            "resolution": job["resolution"],
                            "qc": rc_qc,
                            "rc_warnings": list(job.get("rc_warnings") or []),
                            "timeline_spec_dict": rc_spec_dict,
                            "virt_ref_map": virt_ref_map_rc,
                            "sfx_stage_c_refs": sfx_stage_c_refs,
                            "clip_ids": [
                                cs["id"]
                                for cs in hydrated_clips
                                if not str(cs["id"]).startswith("virt_")
                            ],
                            "clip_tokens": clip_tokens_rc,
                            "clip_op_refs": clip_op_refs_rc,
                            "clip_count": len(hydrated_clips),
                            "first_thumb": str(
                                hydrated_clips[0]["output"].get("thumbnail_url")
                                or (
                                    hydrated_clips[0].get("url")
                                    if hydrated_clips[0].get("node_type") == "image"
                                    else ""
                                )
                                or stored_rc.public_url
                            ),
                            "aud_node_id": aud_tok_rc or None,
                            "aud_op_ref": aud_op_ref_rc,
                            "bgm_node_id": bgm_tok_rc or None,
                            "bgm_op_ref": bgm_op_ref_rc,
                            "sub_node_id": sub_tok_rc or None,
                            "sub_op_ref": sub_op_ref_rc,
                            "uploaded_keys": op_uploaded_keys,
                        }
                        b_ref_key = job.get("stage_b_ref") or job["ref"]
                        if b_ref_key:
                            staged_ref_outputs[str(b_ref_key)] = {
                                "url": stored_rc.public_url,
                                "object_key": stored_rc.object_key,
                                "timeline_spec": copy.deepcopy(rc_spec_dict),
                            }
                            staged_tl_specs[str(b_ref_key)] = copy.deepcopy(rc_spec_dict)
                        if job["ref"] and job["ref"] != b_ref_key:
                            staged_ref_outputs[job["ref"]] = {
                                "url": stored_rc.public_url,
                                "object_key": stored_rc.object_key,
                                "timeline_spec": copy.deepcopy(rc_spec_dict),
                            }
                            staged_tl_specs[job["ref"]] = copy.deepcopy(rc_spec_dict)

                    elif op_type == "video_breakdown":
                        from app.services.video_breakdown import (
                            VideoBreakdownAnalyzeRequest,
                            run_video_breakdown_pipeline_lockfree,
                        )

                        tspec_vb = _hydrate_from_staged_ref(job["target_spec"])
                        async def _do_video_breakdown(
                            tspec_vb: dict[str, Any] = tspec_vb,
                            tmp_dir: Path = tmp_dir,
                            job: dict[str, Any] = job,
                            op_uploaded_keys: list[str] = op_uploaded_keys,
                        ) -> dict[str, Any]:
                            src_path_vb = await asyncio.to_thread(
                                load_studio_media_to_path_sync,
                                tspec_vb["url"],
                                tmp_dir,
                                filename_prefix="src_vb",
                                default_ext=".mp4",
                                storage=deps.storage,
                                object_key=tspec_vb.get("object_key"),
                                authorized_internal=_is_stage_b_internal_authorized(
                                    tspec_vb["url"], tspec_vb.get("object_key")
                                ),
                                event_loop=stage_b_loop,
                            )
                            vout_vb = dict(tspec_vb.get("output") or {})
                            fb_ratio_vb = str(
                                vout_vb.get("ratio")
                                or ((tspec_vb.get("config") or {}).get("params") or {}).get("ratio")
                                or "16:9"
                            )
                            vb_req = VideoBreakdownAnalyzeRequest(
                                max_shots=job["max_shots"],
                                sensitivity=job["sensitivity"],
                                adaptation_hint=job["adaptation_hint"],
                            )
                            with audit_scope(node_id=tspec_vb.get("id")):
                                return await run_video_breakdown_pipeline_lockfree(
                                    canvas_id=deps.canvas_id,
                                    raw_url=str(tspec_vb["url"] or ""),
                                    vout=vout_vb,
                                    fallback_ratio=fb_ratio_vb,
                                    src_video_path=src_path_vb,
                                    src_mime_type=_infer_video_mime_type(
                                        tspec_vb.get("mime_type"),
                                        str(tspec_vb.get("url") or ""),
                                        src_path_vb,
                                    ),
                                    src_video_bytes=None,
                                    payload=vb_req,
                                    models=deps.models,
                                    store=deps.storage,
                                    work_dir=tmp_dir,
                                    uploaded_keys_out=op_uploaded_keys,
                                    total_budget_sec=STAGE_B_OP_TIMEOUT_SEC - 6.0,
                                )

                        vb_res = await asyncio.wait_for(
                            _do_video_breakdown(),
                            timeout=STAGE_B_OP_TIMEOUT_SEC,
                        )
                        all_uploaded_keys.extend(op_uploaded_keys)
                        staged_media[idx] = {
                            "ok": True,
                            **vb_res,
                            "uploaded_keys": op_uploaded_keys,
                        }

                    elif op_type == "edit_timeline":
                        from app.services.media_anchors import get_media_anchors_for_path
                        from app.services.sfx_catalog import resolve_sfx_path
                        from app.services.timeline_spec import (
                            TimelineOpsResult,
                            apply_timeline_ops,
                            bump_revision,
                            clamp_to_media,
                            collect_timeline_media_refs,
                            map_source_anchors_to_timeline,
                            normalize_timeline_spec,
                            spec_to_storage_dict,
                        )

                        hydrated_media_tl: dict[str, dict[str, Any]] = {
                            m_nid: _hydrate_from_staged_ref(m_sp)
                            for m_nid, m_sp in dict(job["media_vspecs"]).items()
                        }
                        resolver_map_b = dict(job["resolver_snapshot"])
                        for m_nid, m_sp in hydrated_media_tl.items():
                            resolver_map_b[m_nid] = _vspec_to_media_ref_info(m_sp)
                            if m_sp.get("ref"):
                                resolver_map_b[str(m_sp["ref"])] = resolver_map_b[m_nid]

                        base_spec_b = job["base_spec"]
                        in_tl_ref = job.get("target_from_stage_b_tl_ref")
                        if in_tl_ref:
                            upstream_tl_dict = staged_tl_specs.get(in_tl_ref)
                            if upstream_tl_dict is None and in_tl_ref in staged_ref_outputs:
                                upstream_tl_dict = staged_ref_outputs[in_tl_ref].get("timeline_spec")
                            if not isinstance(upstream_tl_dict, dict):
                                raise RuntimeError("前置时间轴操作未成功完成，无法继续后续时间轴编辑")
                            base_spec_b, _ = normalize_timeline_spec(upstream_tl_dict)

                        def _b_node_resolver(
                            ref_tok: str,
                            _rmap: dict[str, Any] = resolver_map_b,
                        ) -> Any:
                            tok_s = str(ref_tok or "").strip()
                            return _rmap.get(tok_s) or _rmap.get(
                                tok_s.lstrip("@").strip()
                            )

                        media_paths_tl: dict[str, Path] = {}
                        dim_hints_tl: dict[str, tuple[int, int]] = {}
                        for m_nid, m_sp in hydrated_media_tl.items():
                            m_out = dict(m_sp.get("output") or {})
                            mw = _safe_float(m_out.get("width"), 0.0)
                            mh = _safe_float(m_out.get("height"), 0.0)
                            if mw > 0 and mh > 0:
                                dim_hints_tl[m_nid] = (int(round(mw)), int(round(mh)))

                        if job["needs_anchors"] or job["render"]:
                            def _load_tl_media_sync(
                                hydrated_media_tl: dict[str, dict[str, Any]] = hydrated_media_tl,
                                tmp_dir: Path = tmp_dir,
                            ) -> dict[str, Path]:
                                loaded: dict[str, Path] = {}
                                for m_i, (m_nid, m_sp) in enumerate(hydrated_media_tl.items()):
                                    m_ntype = m_sp.get("node_type")
                                    if m_ntype not in ("video", "audio", "image") or not m_sp.get("url"):
                                        continue
                                    ext = (
                                        ".mp4"
                                        if m_ntype == "video"
                                        else (".png" if m_ntype == "image" else ".mp3")
                                    )
                                    p_local = load_studio_media_to_path_sync(
                                        m_sp["url"],
                                        tmp_dir,
                                        filename_prefix=f"tl_media_{m_i:02d}",
                                        default_ext=ext,
                                        storage=deps.storage,
                                        object_key=m_sp.get("object_key"),
                                        authorized_internal=_is_stage_b_internal_authorized(
                                            m_sp["url"], m_sp.get("object_key")
                                        ),
                                        event_loop=stage_b_loop,
                                    )
                                    loaded[m_nid] = p_local
                                return loaded

                            node_paths_loaded = await asyncio.wait_for(
                                asyncio.to_thread(_load_tl_media_sync),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            media_paths_tl.update(node_paths_loaded)
                            for orig_k, sim_k in dict(job.get("resolved_nid_remap") or {}).items():
                                if sim_k in media_paths_tl:
                                    media_paths_tl[orig_k] = media_paths_tl[sim_k]

                        anchors_by_key_tl: dict[str, dict[str, Any]] = {}
                        if job["needs_anchors"]:
                            for m_nid, p_loc in list(media_paths_tl.items()):
                                m_sp = hydrated_media_tl.get(m_nid)
                                if m_sp is None or m_sp.get("node_type") not in ("video", "audio"):
                                    continue
                                kind_a: Literal["video", "audio"] = (
                                    "video" if m_sp.get("node_type") == "video" else "audio"
                                )
                                cache_src = str(m_sp.get("object_key") or m_sp.get("url") or m_nid)
                                try:
                                    anc = await get_media_anchors_for_path(
                                        p_loc, kind=kind_a, cache_key_src=cache_src
                                    )
                                    anchors_by_key_tl[m_nid] = anc
                                except Exception:
                                    pass
                            for orig_k, sim_k in dict(job.get("resolved_nid_remap") or {}).items():
                                if sim_k in anchors_by_key_tl:
                                    anchors_by_key_tl[orig_k] = anchors_by_key_tl[sim_k]
                            from app.services.sfx_catalog import resolve_sfx
                            from app.services.timeline_spec import normalize_sfx_uri

                            builtin_sfx_for_anc: set[str] = set()
                            for mref_a in collect_timeline_media_refs(base_spec_b):
                                if mref_a.sfx_id:
                                    builtin_sfx_for_anc.add(mref_a.sfx_id)
                            for op_a in job["tl_ops_list"]:
                                raw_sfx_a = str(op_a.get("sfx_id") or "").strip()
                                if raw_sfx_a:
                                    sfx_ent = resolve_sfx(raw_sfx_a)
                                    norm_u = (
                                        sfx_ent.uri
                                        if sfx_ent is not None
                                        else normalize_sfx_uri(raw_sfx_a)
                                    )
                                    if norm_u:
                                        builtin_sfx_for_anc.add(norm_u)
                            for sfx_uri_a in sorted(builtin_sfx_for_anc):
                                if sfx_uri_a in anchors_by_key_tl:
                                    continue
                                sfx_p_a = resolve_sfx_path(sfx_uri_a)
                                if sfx_p_a is not None:
                                    try:
                                        anchors_by_key_tl[sfx_uri_a] = await get_media_anchors_for_path(
                                            sfx_p_a, kind="audio", cache_key_src=sfx_uri_a
                                        )
                                    except Exception:
                                        pass

                        if job["tl_ops_list"]:
                            ops_res_b = apply_timeline_ops(
                                base_spec_b,
                                job["tl_ops_list"],
                                node_resolver=_b_node_resolver,
                                sfx_resolver=_make_sfx_resolver(),
                                anchor_provider=(
                                    (
                                        lambda cur_s, _anc=anchors_by_key_tl: map_source_anchors_to_timeline(
                                            cur_s, _anc
                                        )
                                    )
                                    if job["needs_anchors"]
                                    else None
                                ),
                            )
                        else:
                            ops_res_b = TimelineOpsResult(
                                spec=base_spec_b.model_copy(deep=True),
                                change_summary=["保持当前时间轴草稿并执行渲染"],
                                warnings=[],
                            )

                        eff_spec_b = ops_res_b.spec
                        all_tl_warns = [*job["norm_warnings"], *ops_res_b.warnings]

                        if job["render"]:
                            from app.services.timeline_renderer import render_timeline_media_sync

                            for mref in collect_timeline_media_refs(eff_spec_b):
                                if mref.sfx_id and mref.key not in media_paths_tl:
                                    sfx_p = resolve_sfx_path(mref.sfx_id)
                                    if sfx_p is None:
                                        raise RuntimeError(f"内置音效文件不存在：{mref.sfx_id}")
                                    media_paths_tl[mref.key] = sfx_p

                            eff_spec_b, clamp_warns = clamp_to_media(eff_spec_b, resolver_map_b)
                            all_tl_warns.extend(clamp_warns)

                            def _do_render_timeline(
                                eff_spec_b: Any = eff_spec_b,
                                media_paths_tl: dict[str, Path] = media_paths_tl,
                                tmp_dir: Path = tmp_dir,
                                quality_val: Literal["final", "proxy"] = job["quality"],
                                cancel_token: Any = cancel_token,
                                dim_hints_tl: dict[str, tuple[int, int]] = dim_hints_tl,
                            ) -> tuple[bytes, Any]:
                                r_res = render_timeline_media_sync(
                                    spec=eff_spec_b,
                                    media_paths=media_paths_tl,
                                    work_dir=tmp_dir,
                                    quality=quality_val,
                                    cancel_token=cancel_token,
                                    node_dim_hints=dim_hints_tl or None,
                                )
                                return r_res.path.read_bytes(), r_res

                            tl_mp4_bytes, tl_render_res = await asyncio.wait_for(
                                asyncio.to_thread(_do_render_timeline),
                                timeout=STAGE_B_OP_TIMEOUT_SEC,
                            )
                            tl_cat = (
                                f"previews/canvas/{deps.canvas_id}/timeline"
                                if job["quality"] == "proxy"
                                else f"canvas/{deps.canvas_id}/rough_cuts"
                            )
                            tl_obj_key = deps.storage.build_object_key(
                                category=tl_cat,
                                filename="timeline_render.mp4",
                                content_type="video/mp4",
                            )
                            stored_tl = await deps.storage.put_bytes(
                                tl_mp4_bytes, object_key=tl_obj_key, content_type="video/mp4"
                            )
                            op_uploaded_keys.append(stored_tl.object_key)
                            all_uploaded_keys.append(stored_tl.object_key)
                            first_v_nid = eff_spec_b.video_clips[0].node_id
                            first_v_sp = hydrated_media_tl.get(first_v_nid) or {}
                            first_thumb_tl = str(
                                (first_v_sp.get("output") or {}).get("thumbnail_url")
                                or (
                                    first_v_sp.get("url")
                                    if first_v_sp.get("node_type") == "image"
                                    else ""
                                )
                                or stored_tl.public_url
                            )
                            staged_media[idx] = {
                                "ok": True,
                                "rendered": True,
                                "quality": job["quality"],
                                "stored": stored_tl,
                                "duration": round(float(tl_render_res.duration_sec), 2),
                                "width": int(tl_render_res.width),
                                "height": int(tl_render_res.height),
                                "ratio": str(tl_render_res.ratio),
                                "qc": dict(tl_render_res.qc or {}),
                                "first_thumb": first_thumb_tl,
                                "spec": eff_spec_b,
                                "base_revision": int(base_spec_b.revision),
                                "expected_revision": job["expected_revision"],
                                "target_op_ref": job["target_op_ref"],
                                "change_summary": list(ops_res_b.change_summary),
                                "warnings": list(dict.fromkeys(all_tl_warns)),
                                "virt_ref_map": job["virt_ref_map"],
                                "resolved_nid_remap": job.get("resolved_nid_remap") or {},
                                "uploaded_keys": op_uploaded_keys,
                            }
                            out_tl_ref = job.get("out_stage_b_tl_ref")
                            bumped_for_ref_dict: dict[str, Any] | None = None
                            if out_tl_ref or job.get("out_stage_b_ref"):
                                bumped_for_ref = bump_revision(
                                    eff_spec_b.model_copy(
                                        update={"revision": int(base_spec_b.revision)}, deep=True
                                    )
                                )
                                bumped_for_ref_dict = spec_to_storage_dict(bumped_for_ref)
                            if out_tl_ref and bumped_for_ref_dict is not None:
                                staged_tl_specs[str(out_tl_ref)] = bumped_for_ref_dict
                            out_b_ref = job.get("out_stage_b_ref")
                            if (
                                out_b_ref
                                and job["quality"] == "final"
                                and bumped_for_ref_dict is not None
                            ):
                                staged_ref_outputs[str(out_b_ref)] = {
                                    "url": stored_tl.public_url,
                                    "object_key": stored_tl.object_key,
                                    "timeline_spec": copy.deepcopy(bumped_for_ref_dict),
                                }
                        else:
                            staged_media[idx] = {
                                "ok": True,
                                "rendered": False,
                                "spec": eff_spec_b,
                                "base_revision": int(base_spec_b.revision),
                                "expected_revision": job["expected_revision"],
                                "target_op_ref": job["target_op_ref"],
                                "change_summary": list(ops_res_b.change_summary),
                                "warnings": list(dict.fromkeys(all_tl_warns)),
                                "virt_ref_map": job["virt_ref_map"],
                                "resolved_nid_remap": job.get("resolved_nid_remap") or {},
                                "uploaded_keys": [],
                            }
                            out_tl_ref = job.get("out_stage_b_tl_ref")
                            if out_tl_ref:
                                bumped_for_ref = bump_revision(
                                    eff_spec_b.model_copy(
                                        update={"revision": int(base_spec_b.revision)}, deep=True
                                    )
                                )
                                staged_tl_specs[str(out_tl_ref)] = spec_to_storage_dict(
                                    bumped_for_ref
                                )
                finally:
                    # Kill & reap any timed-out child `ffmpeg` processes BEFORE `TemporaryDirectory` cleanup!
                    if cancel_token.has_active_procs():
                        try:
                            await asyncio.shield(
                                asyncio.to_thread(cancel_token.cancel_and_kill_all, 3.0)
                            )
                        except BaseException:
                            cancel_token.cancel_and_kill_all(0.2)
                    else:
                        cancel_token.cancel_and_kill_all(0.2)

        except asyncio.CancelledError:
            cancel_token.cancel_and_kill_all(0.2)
            try:
                await asyncio.shield(
                    asyncio.wait_for(
                        _cleanup_uploaded_keys(deps, [*all_uploaded_keys, *op_uploaded_keys]),
                        timeout=5.0,
                    )
                )
            except BaseException:
                pass
            raise
        except (TimeoutError, subprocess.TimeoutExpired):
            await _cleanup_uploaded_keys(deps, op_uploaded_keys)
            staged_media[idx] = {
                "ok": False,
                "error": f"媒体后期运算超时（>{int(STAGE_B_OP_TIMEOUT_SEC)}s），请缩小片段或分辨率后重试",
            }
        except Exception as exc:
            await _cleanup_uploaded_keys(deps, op_uploaded_keys)
            staged_media[idx] = {"ok": False, "error": str(exc)}
        finally:
            reset_subprocess_cancel_token(ctx_tok)

    return staged_media, all_uploaded_keys


async def execute_canvas_ops_batch(
    *,
    deps: AgentDeps,
    ops: list[dict[str, Any]],
    tool_call_id: str | None = None,
) -> dict[str, Any]:
    """Validate & execute up to 100 canvas operations in ONE atomic DB commit + consolidated SSE patch."""
    if tool_call_id and tool_call_id in deps.executed_tool_calls:
        cached_txt = deps.executed_tool_calls[tool_call_id]
        return {
            "ok": True,
            "idempotent_replay": True,
            "summary": "画布操作（幂等重放）",
            "node_ids": [],
            "cursor_pos": None,
            "results_text": cached_txt,
        }

    raw_ops_all = list(ops or [])
    executable_ops = raw_ops_all[:MAX_CANVAS_OPS_PER_BATCH]
    overflow_ops = raw_ops_all[MAX_CANVAS_OPS_PER_BATCH:]

    await _refresh_active_node_ids(deps)

    db = deps.db
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    was_in_tx_at_entry = db.in_transaction()

    op_names_in_batch = {
        str(item.get("op") or item.get("type") or "").strip().lower()
        for item in executable_ops
        if isinstance(item, dict)
    }
    has_media_ops = bool(op_names_in_batch & MEDIA_STUDIO_OPS)
    has_settings_ops = bool(op_names_in_batch & CANVAS_SETTINGS_OPS)
    has_folder_settings_ops = bool(op_names_in_batch & FOLDER_SETTINGS_OPS)
    has_user_folder_ops = any(
        isinstance(item, dict)
        and (
            str(item.get("op") or item.get("type") or "").strip().lower()
            == "manage_asset_folder"
            or (
                str(item.get("op") or item.get("type") or "").strip().lower()
                in ("save_to_assets", "update_asset")
                and bool(
                    str(
                        item.get("folder")
                        or item.get("folder_name")
                        or item.get("category")
                        or ""
                    ).strip()
                )
            )
        )
        for item in executable_ops
    )

    candidate_external_urls: list[str] = []
    seen_external_urls: set[str] = set()
    for item in executable_ops:
        if not isinstance(item, dict):
            continue
        item_op = str(item.get("op") or item.get("type") or "").strip().lower()
        if item_op != "create_node":
            continue
        raw_ext_u = _extract_create_node_raw_url(item)
        if not isinstance(raw_ext_u, str) or not raw_ext_u.strip():
            continue
        clean_ext_u = raw_ext_u.strip()
        if not clean_ext_u.lower().startswith(("http://", "https://")):
            continue
        if is_internal_storage_url(clean_ext_u, storage=deps.storage):
            continue
        if _is_forbidden_create_node_url(clean_ext_u):
            continue
        if clean_ext_u not in seen_external_urls:
            seen_external_urls.add(clean_ext_u)
            candidate_external_urls.append(clean_ext_u)

    preflight_remote_urls: dict[str, bool] = {}
    if candidate_external_urls:
        if not was_in_tx_at_entry:
            await release_readonly_tx(db)
        allow_mock_ext = _is_eval_offline_stub_active()
        probed_results = await asyncio.gather(
            *(
                _check_safe_remote_url(ext_u, allow_mock=allow_mock_ext)
                for ext_u in candidate_external_urls
            )
        )
        preflight_remote_urls = dict(zip(candidate_external_urls, probed_results, strict=False))

    staged_media: dict[int, dict[str, Any]] = {}
    stage_b_uploaded_keys: list[str] = []
    if has_media_ops:
        staged_media, stage_b_uploaded_keys = await _stage_a_and_b_prepare_media(
            deps=deps,
            executable_ops=executable_ops,
            was_in_tx_at_entry=was_in_tx_at_entry,
            preflight_remote_urls=preflight_remote_urls,
        )

    alias_snap = deps.aliases.snapshot()
    try:
        if has_media_ops:
            await _refresh_active_node_ids(deps)

        # ---------------- STAGE C: Fast Single Atomic Commit ----------------
        # Enforce canonical PG lock order: Canvas -> CanvasFolder -> User -> Asset
        canvas_stmt = (
            select(Canvas).where(Canvas.id == deps.canvas_id).execution_options(populate_existing=True)
        )
        if is_pg and (has_settings_ops or has_folder_settings_ops or has_user_folder_ops):
            canvas_stmt = canvas_stmt.with_for_update()
        canvas = await db.scalar(canvas_stmt)
        if canvas is None:
            await db.rollback()
            await _cleanup_uploaded_keys(deps, stage_b_uploaded_keys)
            return {"ok": False, "error": "画布不存在"}

        if is_pg:
            if canvas.folder_id and has_folder_settings_ops:
                from app.models.folder import CanvasFolder

                await db.scalar(
                    select(CanvasFolder)
                    .where(CanvasFolder.id == canvas.folder_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            if deps.requester_user_id and has_user_folder_ops:
                from app.models.user import User

                await db.scalar(
                    select(User)
                    .where(User.id == deps.requester_user_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )

        all_nodes = list(
            (
                await db.scalars(
                    select(CanvasNode)
                    .where(CanvasNode.canvas_id == deps.canvas_id)
                    .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        all_edges = list(
            (
                await db.scalars(
                    select(CanvasEdge)
                    .where(CanvasEdge.canvas_id == deps.canvas_id)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )

        by_id: dict[str, CanvasNode] = {n.id: n for n in all_nodes}
        edge_by_id: dict[str, CanvasEdge] = {e.id: e for e in all_edges}
        for nd in all_nodes:
            deps.aliases.register_node(nd)
        alias_snap = deps.aliases.snapshot()

        upserted_nodes: dict[str, CanvasNode] = {}
        upserted_edges: dict[str, CanvasEdge] = {}
        removed_node_ids: set[str] = set()
        removed_edge_ids: set[str] = set()
        touched_node_ids: list[str] = []
        results_lines: list[str] = []
        new_confirmations: list[dict[str, Any]] = []
        new_changeset_entries: list[dict[str, Any]] = []
        recorded_group_snapshots: set[str] = set()
        recorded_push_node_snapshots: set[str] = set()
        summary_tags: list[str] = []
        renamed_canvas_title: str | None = None
        deferred_sse_events: list[tuple[str, CanvasEvent]] = []
        deferred_preview_zadd_keys: list[str] = []
        unused_stage_b_keys: list[str] = []
        stage_c_created_ids_by_op: dict[int, list[str]] = defaultdict(list)
        touched_character_cards = False
        folder_bible_pb_loaded = False
        folder_bible_pb_cache: dict[str, Any] | None = None
        folder_char_cards_loaded = False
        folder_char_cards_cache: list[dict[str, Any]] = []

        def _record_op_node(op_idx: int, nid: str) -> None:
            if nid not in stage_c_created_ids_by_op[op_idx]:
                stage_c_created_ids_by_op[op_idx].append(nid)

        async def _get_stage_c_character_cards() -> list[dict[str, Any]]:
            nonlocal folder_char_cards_loaded, folder_char_cards_cache
            from app.agents.character_cards import merge_character_cards

            fallback_cc = [
                dict(c)
                for c in list(getattr(deps, "character_cards", None) or [])
                if isinstance(c, dict)
            ]
            if canvas.folder_id and (not folder_char_cards_loaded or touched_character_cards):
                folder_char_cards_loaded = True
                from app.models.folder import CanvasFolder

                fld_cc = await db.get(CanvasFolder, canvas.folder_id)
                folder_char_cards_cache = (
                    [
                        dict(c)
                        for c in list((fld_cc.settings or {}).get("character_cards") or [])
                        if isinstance(c, dict)
                    ]
                    if fld_cc is not None
                    else []
                )
            canvas_cc = [
                dict(c)
                for c in list((canvas.settings or {}).get("character_cards") or [])
                if isinstance(c, dict)
            ]
            merged_cc = merge_character_cards(
                folder_char_cards_cache, canvas_cc, include_scope=True
            )
            if (
                not merged_cc
                and fallback_cc
                and not touched_character_cards
                and "character_cards" not in (canvas.settings or {})
                and not folder_char_cards_cache
            ):
                return fallback_cc
            return merged_cc

        def _normalize_explicit_character_ids_tokens(
            raw_tokens: list[str],
            cards_list: list[dict[str, Any]],
        ) -> list[str]:
            cards_by_id_m: dict[str, dict[str, Any]] = {}
            cards_by_name_m: dict[str, str] = {}
            alias_owners_m: dict[str, set[str]] = {}
            for c_it in cards_list:
                if not isinstance(c_it, dict):
                    continue
                cid_s = str(c_it.get("id") or "").strip()
                cn_low = str(c_it.get("name") or "").strip().lstrip("@").strip().lower()
                if cid_s:
                    cards_by_id_m[cid_s] = c_it
                if cid_s and cn_low and cn_low not in cards_by_name_m:
                    cards_by_name_m[cn_low] = cid_s
                raw_al = c_it.get("aliases")
                if cid_s and isinstance(raw_al, (list, tuple)):
                    for ra in raw_al:
                        al_l = re.sub(r"\s+", " ", str(ra or "").strip()).lstrip("@").strip().lower()
                        if al_l and al_l not in cards_by_name_m:
                            alias_owners_m.setdefault(al_l, set()).add(cid_s)
            for al_l, owners in alias_owners_m.items():
                if len(owners) == 1:
                    cards_by_name_m[al_l] = next(iter(owners))

            def _norm_cid(tok_s: str) -> str:
                cl = re.sub(r"\s+", " ", tok_s.strip()).lstrip("@").strip()
                if cl in cards_by_id_m:
                    return cl
                return cards_by_name_m.get(cl.lower(), cl)

            return list(
                dict.fromkeys(_norm_cid(t) for t in raw_tokens if str(t or "").strip())
            )

        def _resolve_audio_op_character_ids(
            raw_op_d: dict[str, Any],
            params_d: dict[str, Any],
            prompt_s: str,
            cards_list: list[dict[str, Any]],
            *,
            multi_audio_batch: bool = False,
        ) -> list[str]:
            op_exp = _normalize_explicit_character_ids_tokens(
                _as_str_list(raw_op_d.get("character_ids"))
                + _as_str_list(params_d.get("character_ids"))
                + _as_str_list(params_d.get("_explicit_character_ids")),
                cards_list,
            )
            turn_exp = _normalize_explicit_character_ids_tokens(
                [str(c) for c in list(getattr(deps, "explicit_character_ids", None) or []) if str(c or "").strip()],
                cards_list,
            )
            aud_purp = str(params_d.get("purpose") or "").strip().lower()
            if aud_purp in ("music", "sfx", "bgm", "sound_effect"):
                return op_exp
            if not multi_audio_batch:
                return list(dict.fromkeys([*op_exp, *turn_exp]))
            if not turn_exp:
                return op_exp
            matched_ids_p = {
                str(c.get("id") or "").strip()
                for c in match_character_cards_in_prompt(prompt_s or "", cards_list, explicit_ids=[])
                if isinstance(c, dict) and str(c.get("id") or "").strip()
            }
            out_cids = list(op_exp)
            for tc in turn_exp:
                if tc not in out_cids and tc in matched_ids_p:
                    out_cids.append(tc)
            return out_cids

        async def _get_bible_default_ratio() -> str | None:
            nonlocal folder_bible_pb_loaded, folder_bible_pb_cache
            from app.agents.character_cards import merge_production_bible

            c_pb = (canvas.settings or {}).get("production_bible")
            if canvas.folder_id and not folder_bible_pb_loaded:
                folder_bible_pb_loaded = True
                from app.models.folder import CanvasFolder

                fld_pb = await db.get(CanvasFolder, canvas.folder_id)
                if fld_pb is not None:
                    raw_f_pb = (fld_pb.settings or {}).get("production_bible")
                    folder_bible_pb_cache = (
                        copy.deepcopy(raw_f_pb) if isinstance(raw_f_pb, dict) else None
                    )
            eff_pb = merge_production_bible(
                folder_bible_pb_cache if canvas.folder_id else None,
                c_pb if isinstance(c_pb, dict) else None,
            )
            if isinstance(eff_pb, dict):
                r_eff = str(eff_pb.get("default_ratio") or "").strip()
                return r_eff or None
            return None

        def _touch(nid: str) -> None:
            if nid not in touched_node_ids:
                touched_node_ids.append(nid)

        def _resolve_node(token: str | None) -> CanvasNode | None:
            nid = deps.aliases.resolve(token, preferred_ids=deps.selected_node_ids or None)
            if not nid or nid in removed_node_ids:
                return None
            return by_id.get(nid)

        def _record_group_before_once(grp: CanvasNode) -> None:
            if grp.id not in recorded_group_snapshots:
                recorded_group_snapshots.add(grp.id)
                new_changeset_entries.append(
                    {
                        "kind": "update_group",
                        "node_id": grp.id,
                        "title": grp.title,
                        "before": _node_snapshot(grp),
                    }
                )

        def _record_pushed_entity_before_once(pnd: CanvasNode) -> None:
            if is_group_node(pnd):
                _record_group_before_once(pnd)
            elif pnd.id not in recorded_push_node_snapshots:
                recorded_push_node_snapshots.add(pnd.id)
                new_changeset_entries.append(
                    {
                        "kind": "move_node",
                        "node_id": pnd.id,
                        "title": pnd.title,
                        "before": _node_snapshot(pnd),
                    }
                )

        def _sync_group_bounds(grp: CanvasNode, *, push_apart: bool = True) -> None:
            _record_group_before_once(grp)
            pushed = _recompute_group_bounds(
                grp,
                by_id,
                push_apart=push_apart,
                removed_ids=removed_node_ids,
                on_before_push=_record_pushed_entity_before_once,
            )
            upserted_nodes[grp.id] = grp
            for pnd in pushed:
                upserted_nodes[pnd.id] = pnd

        def _auto_enroll_derived_node(
            anchor_src: CanvasNode | None,
            derived_nd: CanvasNode,
            placement: str | None,
        ) -> None:
            """Auto-enroll branched/derived node into `anchor_src`'s group unless `placement == 'outside_group'`."""
            pl = (placement or "").strip().lower()
            if pl == "outside_group" or anchor_src is None or is_group_node(derived_nd):
                return
            parent_grp: CanvasNode | None = None
            if is_group_node(anchor_src):
                if pl in ("in_group", ""):
                    parent_grp = anchor_src
            elif pl in ("", "right_of", "below", "left_of", "above"):
                parent_grp = _find_containing_group(anchor_src.id, all_nodes, removed_node_ids)

            if parent_grp is not None and parent_grp.id not in removed_node_ids:
                if (parent_grp.config or {}).get("locked"):
                    return
                _record_group_before_once(parent_grp)
                gcfg = dict(parent_grp.config or {})
                mids = list(gcfg.get("member_node_ids") or [])
                if derived_nd.id not in mids:
                    mids.append(derived_nd.id)
                    gcfg["member_node_ids"] = mids
                    parent_grp.config = gcfg
                    flag_modified(parent_grp, "config")
                    _sync_group_bounds(parent_grp, push_apart=True)

        def _enqueue_comments_sse(comments: list[dict[str, Any]]) -> None:
            nonlocal deferred_sse_events
            deferred_sse_events = [
                ev_pair
                for ev_pair in deferred_sse_events
                if ev_pair[1].type != "canvas.comments.updated"
            ]
            deferred_sse_events.append(
                (
                    deps.canvas_id,
                    CanvasEvent(
                        type="canvas.comments.updated",
                        canvas_id=deps.canvas_id,
                        run_id=deps.run_id or None,
                        thread_id=deps.thread_id,
                        data={"items": comments},
                    ),
                )
            )

        def _create_edge_internal(
            src_id: str,
            dst_id: str,
            *,
            edge_meta: dict[str, Any] | None = None,
        ) -> CanvasEdge | None:
            if src_id == dst_id:
                return None
            dup = next(
                (
                    e
                    for e in all_edges
                    if e.id not in removed_edge_ids
                    and e.source_node_id == src_id
                    and e.target_node_id == dst_id
                ),
                None,
            )
            if dup is not None:
                return dup
            ed = CanvasEdge(
                id=generate_id("edg"),
                canvas_id=deps.canvas_id,
                source_node_id=src_id,
                target_node_id=dst_id,
                edge_meta=dict(edge_meta or {}),
            )
            db.add(ed)
            all_edges.append(ed)
            edge_by_id[ed.id] = ed
            upserted_edges[ed.id] = ed
            new_changeset_entries.append({"kind": "create_edge", "edge_id": ed.id})
            return ed

        stage_c_accessible_tids: set[str] | None = None
        stage_c_loaded_tids = False

        async def _get_stage_c_accessible_tids() -> set[str] | None:
            nonlocal stage_c_accessible_tids, stage_c_loaded_tids
            if not stage_c_loaded_tids:
                stage_c_loaded_tids = True
                if deps.requester_user_id:
                    from app.api.v1.teams import get_user_accessible_team_ids

                    stage_c_accessible_tids = await get_user_accessible_team_ids(
                        db, deps.requester_user_id
                    )
            return stage_c_accessible_tids

        async def _clear_stale_slot_frame_url_if_matching(
            src_nd: CanvasNode,
            dst_nd: CanvasNode,
            removed_slot: str | None,
        ) -> None:
            if removed_slot not in ("first_frame", "last_frame"):
                return
            if await _check_node_writable(dst_nd, deps) is not None:
                return
            src_out = dict(src_nd.output or {})
            cand_urls: set[str] = set()
            for k_u in ("url", "last_frame_url", "thumbnail_url"):
                u_val = str(src_out.get(k_u) or "").strip()
                if u_val:
                    cand_urls.add(u_val)
            for v_item in list(src_out.get("versions") or []):
                if isinstance(v_item, dict):
                    for k_u in ("url", "last_frame_url", "thumbnail_url"):
                        u_val = str(v_item.get(k_u) or "").strip()
                        if u_val:
                            cand_urls.add(u_val)
            if not cand_urls:
                return
            dcfg = dict(dst_nd.config or {})
            dparams = dict(dcfg.get("params") or {})
            pkey = "first_frame_url" if removed_slot == "first_frame" else "last_frame_url"
            cur_val = str(dparams.get(pkey) or "").strip()
            if not cur_val or cur_val not in cand_urls:
                return
            dst_before = _node_snapshot(dst_nd)
            dparams.pop(pkey, None)
            dcfg["params"] = dparams
            dst_nd.config = dcfg
            flag_modified(dst_nd, "config")
            upserted_nodes[dst_nd.id] = dst_nd
            _touch(dst_nd.id)
            new_changeset_entries.append(
                {
                    "kind": "update_node",
                    "node_id": dst_nd.id,
                    "title": dst_nd.title,
                    "before": dst_before,
                }
            )

        def normalize_node_ref_token(raw_tok: str | None) -> str:
            if not raw_tok:
                return ""
            raw_clean = str(raw_tok).strip()
            return (
                raw_clean.strip("[]「」【】\"'“”‘’")
                .lstrip("@")
                .strip("[]「」【】\"'“”‘’")
                .strip()
            )

        batch_create_counts: dict[str, int] = defaultdict(int)
        batch_incoming_sources_by_target: dict[str, list[tuple[int, str]]] = defaultdict(list)
        batch_planned_modality_by_ref: dict[str, str] = {}
        explicitly_positioned_nids: set[str] = set()
        batch_created_nids: set[str] = set()

        def _index_planned_ref(raw_ref_val: Any, mod_val: str) -> None:
            norm_r = normalize_node_ref_token(str(raw_ref_val or ""))
            if norm_r and mod_val in VALID_MODALITIES:
                batch_planned_modality_by_ref[norm_r] = mod_val

        for pre_idx, pre_op in enumerate(executable_ops):
            if not isinstance(pre_op, dict):
                continue
            pre_name = str(pre_op.get("op") or pre_op.get("type") or "").strip().lower()
            s_pre = staged_media.get(pre_idx)
            s_pre_failed = isinstance(s_pre, dict) and s_pre.get("ok") is False
            if pre_name == "create_node":
                pre_mod = (
                    str(pre_op.get("node_type") or pre_op.get("modality") or "text")
                    .strip()
                    .lower()
                )
                if pre_mod in VALID_MODALITIES:
                    _index_planned_ref(pre_op.get("ref"), pre_mod)
                    if (
                        pre_op.get("attachment_index") is None
                        and not _extract_create_node_raw_url(pre_op)
                    ):
                        batch_create_counts[pre_mod] += 1
            elif pre_name == "audio_clip" and not s_pre_failed:
                mode_ac_pre = (
                    str((s_pre or {}).get("mode") or pre_op.get("mode") or "").strip().lower()
                )
                _index_planned_ref(
                    pre_op.get("ref"),
                    "text" if mode_ac_pre == "extract_subtitles" else "audio",
                )
            elif pre_name == "video_clip" and not s_pre_failed:
                mode_vc_pre = (
                    str((s_pre or {}).get("mode") or pre_op.get("mode") or "").strip().lower()
                )
                vc_mod_pre = "audio" if mode_vc_pre == "extract_audio" else "video"
                _index_planned_ref(pre_op.get("ref"), vc_mod_pre)
                for r_vc_pre in _as_str_list(pre_op.get("refs")):
                    _index_planned_ref(r_vc_pre, vc_mod_pre)
            elif pre_name == "extract_video_frame" and not s_pre_failed:
                _index_planned_ref(pre_op.get("ref"), "image")
            elif (
                pre_name
                in (
                    "image_process",
                    "image_studio_prompt",
                    "multi_angle",
                    "relight",
                    "erase",
                    "cutout",
                )
                and not s_pre_failed
            ):
                im_mode_pre = (
                    str((s_pre or {}).get("mode") or pre_op.get("mode") or "").strip().lower()
                )
                if pre_name == "image_process" and im_mode_pre == "split_grid":
                    tile_refs_pre, _ = _resolve_split_grid_refs(
                        str(pre_op.get("ref") or "").strip() or None,
                        _as_str_list(pre_op.get("refs")),
                        str(pre_op.get("group_ref") or "").strip() or None,
                    )
                    for tr_pre in tile_refs_pre:
                        if tr_pre:
                            _index_planned_ref(tr_pre, "image")
                else:
                    _index_planned_ref(pre_op.get("ref"), "image")
                    for r_ip_pre in _as_str_list(pre_op.get("refs")):
                        _index_planned_ref(r_ip_pre, "image")
            elif pre_name == "extend_video" and not s_pre_failed:
                _index_planned_ref(pre_op.get("ref"), "video")
                _index_planned_ref(pre_op.get("frame_ref"), "image")
            elif pre_name == "export_rough_cut" and not s_pre_failed:
                _index_planned_ref(pre_op.get("ref"), "video")
            elif pre_name == "connect":
                raw_pre_src = str(pre_op.get("source") or "")
                raw_pre_dst = str(pre_op.get("target") or "")
                norm_src = normalize_node_ref_token(raw_pre_src) or raw_pre_src.strip()
                norm_dst = normalize_node_ref_token(raw_pre_dst) or raw_pre_dst.strip()
                if norm_src and norm_dst and norm_src != norm_dst:
                    batch_incoming_sources_by_target[norm_dst].append((pre_idx, norm_src))
        batch_create_has_video = batch_create_counts.get("video", 0) > 0

        def _build_unconfigured_model_warning(
            mod_name: str,
            resolved_model_spec: str | None,
            is_auto_m: bool,
        ) -> str:
            if deps.allow_sandbox or is_auto_m or not resolved_model_spec:
                return ""
            if mod_name not in ("image", "video", "audio"):
                return ""
            m_set_chk = getattr(getattr(deps, "models", None), "settings", None)
            if m_set_chk is None:
                return ""
            has_any_media_key = bool(
                getattr(m_set_chk, "volcengine_ark_api_key", "")
                or getattr(m_set_chk, "dashscope_api_key", "")
                or getattr(m_set_chk, "minimax_api_key", "")
                or getattr(m_set_chk, "kling_api_key", "")
                or (
                    getattr(m_set_chk, "kling_access_key", "")
                    and getattr(m_set_chk, "kling_secret_key", "")
                )
                or getattr(m_set_chk, "volcengine_speech_api_key", "")
                or (
                    getattr(m_set_chk, "volcengine_speech_app_id", "")
                    and getattr(m_set_chk, "volcengine_speech_access_token", "")
                )
            )
            if not has_any_media_key:
                return ""
            try:
                assert_registry_can_generate(
                    deps.models,
                    modality=mod_name,
                    requires_agent=False,
                    model_spec=resolved_model_spec,
                )
            except RuntimeError as exc:
                return (
                    f"（⚠️ 注意：{exc}；当前账号无法直接执行该模型生成，"
                    "请改用已配置引擎或仅通过 suggest_replies 提示用户配置）"
                )
            return ""

        for idx, raw_op in enumerate(executable_ops):
            if not isinstance(raw_op, dict):
                results_lines.append(f"#{idx + 1} 失败: 操作必须是对象")
                continue
            op_name = str(raw_op.get("op") or raw_op.get("type") or "").strip().lower()

            if op_name == "create_node":
                modality = (
                    str(raw_op.get("node_type") or raw_op.get("modality") or "text")
                    .strip()
                    .lower()
                )
                if modality not in VALID_MODALITIES:
                    results_lines.append(f"#{idx + 1} create_node 失败: 不支持的节点类型 {modality}")
                    continue
                direct_url, direct_obj_key, direct_url_err = await _validate_create_node_direct_url(
                    raw_op,
                    modality=modality,
                    deps=deps,
                    db=db,
                    preflight_remote_urls=preflight_remote_urls,
                )
                if direct_url_err is not None:
                    results_lines.append(f"#{idx + 1} create_node 失败: {direct_url_err}")
                    continue
                ref = str(raw_op.get("ref") or "").strip() or None
                title = str(raw_op.get("title") or "").strip()[:200] or {
                    "text": "文本",
                    "image": "图片",
                    "video": "视频",
                    "audio": "音频",
                }[modality]
                placement = str(raw_op.get("placement") or "").strip().lower() or None
                anchor_tok = (
                    raw_op.get("anchor")
                    or raw_op.get("anchor_ref")
                    or raw_op.get("right_of")
                    or raw_op.get("below")
                    or raw_op.get("group")
                )
                if not placement:
                    if raw_op.get("right_of"):
                        placement = "right_of"
                    elif raw_op.get("below"):
                        placement = "below"
                    elif raw_op.get("group"):
                        placement = "in_group"
                anchor_nd = _resolve_node(str(anchor_tok)) if anchor_tok else None

                badge = MODALITY_BADGES[modality]
                prompt_str = str(raw_op.get("prompt") or "").strip()
                text_str = str(raw_op.get("text") or raw_op.get("content") or "").strip()
                raw_params = raw_op.get("params")
                params_dict = dict(raw_params) if isinstance(raw_params, dict) else {}
                raw_model_in = raw_op.get("model")
                model_str, model_err = normalize_node_model_spec(modality, raw_model_in)
                if model_err is not None:
                    results_lines.append(f"#{idx + 1} create_node 失败: {model_err}")
                    continue
                is_auto_model = False
                if modality == "video":
                    sync_video_mode_params(params_dict, params_dict)
                batch_ref_upstreams: list[CanvasNode] = []
                planned_up_modalities: list[str] = []
                if ref:
                    norm_ref = normalize_node_ref_token(ref) or ref
                    seen_up_ids: set[str] = set()
                    seen_planned_refs: set[str] = set()
                    for pre_idx, src_tok_pre in batch_incoming_sources_by_target.get(norm_ref, ()):
                        if pre_idx <= idx:
                            continue
                        cand_up = _resolve_node(src_tok_pre)
                        if (
                            cand_up is not None
                            and cand_up.id not in removed_node_ids
                            and not is_group_node(cand_up)
                        ):
                            if cand_up.id not in seen_up_ids:
                                seen_up_ids.add(cand_up.id)
                                batch_ref_upstreams.append(cand_up)
                        elif (
                            cand_up is None
                            and src_tok_pre not in seen_planned_refs
                            and src_tok_pre in batch_planned_modality_by_ref
                        ):
                            seen_planned_refs.add(src_tok_pre)
                            planned_up_modalities.append(batch_planned_modality_by_ref[src_tok_pre])
                inferred_upstreams: list[CanvasNode] = (
                    list(batch_ref_upstreams) if (not placement and anchor_nd is None) else []
                )
                if model_str is not None and modality in ("image", "video", "audio"):
                    _cr_img_cnt = sum(
                        1 for u in batch_ref_upstreams if u.node_type == "image"
                    ) + sum(1 for m in planned_up_modalities if m == "image")
                    _cr_vid_cnt = sum(
                        1 for u in batch_ref_upstreams if u.node_type == "video"
                    ) + sum(1 for m in planned_up_modalities if m == "video")
                    _cr_aud_cnt = sum(
                        1 for u in batch_ref_upstreams if u.node_type == "audio"
                    ) + sum(1 for m in planned_up_modalities if m == "audio")
                    _cr_has_img_refs = bool(
                        _cr_img_cnt > 0
                        or str(
                            params_dict.get("first_frame_url")
                            or params_dict.get("first_frame")
                            or ""
                        ).strip()
                        or str(
                            params_dict.get("last_frame_url")
                            or params_dict.get("last_frame")
                            or ""
                        ).strip()
                        or (
                            isinstance(params_dict.get("reference_images"), list)
                            and len(params_dict["reference_images"]) > 0
                        )
                    )
                    model_str, was_guarded = enforce_economy_tier_model_guard(
                        modality,
                        model_str,
                        media_tier=getattr(deps, "media_tier", "auto"),
                        user_text=deps.latest_user_text or deps.goal,
                        params=params_dict,
                        prompt=prompt_str,
                        ref_image_count=_cr_img_cnt,
                        ref_video_count=_cr_vid_cnt,
                        ref_audio_count=_cr_aud_cnt,
                        has_image_refs=_cr_has_img_refs,
                    )
                    if was_guarded:
                        is_auto_model = True

                _cids_cn: list[str] = []
                if (
                    model_str is None
                    and modality in ("image", "video", "audio", "text")
                    and raw_op.get("attachment_index") is None
                    and not direct_url
                    and not (modality == "text" and text_str)
                ):
                    _m_set = getattr(getattr(deps, "models", None), "settings", None)
                    _has_speech_c = (
                        bool(
                            _m_set.volcengine_speech_api_key
                            or (
                                _m_set.volcengine_speech_app_id
                                and _m_set.volcengine_speech_access_token
                            )
                        )
                        if _m_set is not None
                        else None
                    )
                    _has_dashscope_audio_c = (
                        bool(_m_set.dashscope_api_key) if _m_set is not None else None
                    )
                    _has_dashscope_key_c = bool(_m_set and _m_set.dashscope_api_key)
                    _has_minimax_c = bool(_m_set and getattr(_m_set, "minimax_api_key", ""))
                    _has_kling_c = bool(
                        _m_set
                        and (
                            getattr(_m_set, "kling_api_key", "")
                            or (
                                getattr(_m_set, "kling_access_key", "")
                                and getattr(_m_set, "kling_secret_key", "")
                            )
                        )
                    )
                    _has_deepseek_c = (
                        bool(_m_set.deepseek_api_key) if _m_set is not None else None
                    )
                    _has_volc_icl_c = (
                        bool(
                            _has_speech_c
                            and getattr(_m_set, "volcengine_icl_speaker_id", None)
                        )
                        if _m_set is not None
                        else None
                    )
                    _aud_up_img = sum(1 for u in batch_ref_upstreams if u.node_type == "image") + sum(
                        1 for pm in planned_up_modalities if pm == "image"
                    )
                    _aud_up_vid = sum(1 for u in batch_ref_upstreams if u.node_type == "video") + sum(
                        1 for pm in planned_up_modalities if pm == "video"
                    )
                    _aud_up_aud = sum(1 for u in batch_ref_upstreams if u.node_type == "audio") + sum(
                        1 for pm in planned_up_modalities if pm == "audio"
                    )
                    if modality == "audio":
                        _cards_cn = await _get_stage_c_character_cards()
                        _cids_cn = _resolve_audio_op_character_ids(
                            raw_op,
                            params_dict,
                            prompt_str,
                            _cards_cn,
                            multi_audio_batch=batch_create_counts.get("audio", 1) > 1,
                        )
                        model_str = resolve_audio_smart_default_with_cards(
                            media_tier=getattr(deps, "media_tier", "auto"),
                            user_text=deps.latest_user_text or deps.goal,
                            title=title,
                            prompt=prompt_str,
                            params=params_dict,
                            batch_modality_count=max(1, batch_create_counts.get(modality, 1)),
                            batch_has_video=batch_create_has_video,
                            upstream_image_ref_count=_aud_up_img,
                            upstream_video_ref_count=_aud_up_vid,
                            upstream_audio_ref_count=_aud_up_aud,
                            has_multimodal_video_ref=(_aud_up_vid > 0),
                            has_explicit_characters=bool(_cids_cn),
                            remaining_budget_cny=deps.cost.remaining_cny,
                            dashscope_enabled=(
                                bool(_m_set.dashscope_api_key and _m_set.dashscope_base_url)
                                if _m_set is not None
                                else None
                            ),
                            dashscope_audio_enabled=_has_dashscope_audio_c,
                            dashscope_key_enabled=_has_dashscope_key_c,
                            ark_enabled=(
                                bool(_m_set.volcengine_ark_api_key) if _m_set is not None else None
                            ),
                            speech_enabled=_has_speech_c,
                            volcengine_icl_enabled=_has_volc_icl_c,
                            minimax_enabled=_has_minimax_c,
                            kling_enabled=_has_kling_c,
                            deepseek_enabled=(
                                bool(_m_set.deepseek_api_key) if _m_set is not None else None
                            ),
                            character_cards=_cards_cn,
                            explicit_character_ids=_cids_cn,
                        )
                    else:
                        model_str = resolve_smart_default_node_model(
                            modality,
                            media_tier=getattr(deps, "media_tier", "auto"),
                            user_text=deps.latest_user_text or deps.goal,
                            title=title,
                            prompt=prompt_str,
                            params=params_dict,
                            batch_modality_count=max(1, batch_create_counts.get(modality, 1)),
                            batch_has_video=batch_create_has_video,
                            upstream_image_ref_count=_aud_up_img,
                            upstream_video_ref_count=_aud_up_vid,
                            upstream_audio_ref_count=_aud_up_aud,
                            has_multimodal_video_ref=bool(
                                modality == "video" and (_aud_up_vid > 0 or _aud_up_aud > 0)
                            ),
                            has_explicit_characters=bool(
                                getattr(deps, "explicit_character_ids", None)
                            ),
                            remaining_budget_cny=deps.cost.remaining_cny,
                            dashscope_enabled=(
                                bool(_m_set.dashscope_api_key and _m_set.dashscope_base_url)
                                if _m_set is not None
                                else None
                            ),
                            dashscope_audio_enabled=_has_dashscope_audio_c,
                            dashscope_key_enabled=_has_dashscope_key_c,
                            ark_enabled=(
                                bool(_m_set.volcengine_ark_api_key) if _m_set is not None else None
                            ),
                            speech_enabled=_has_speech_c,
                            volcengine_icl_enabled=_has_volc_icl_c,
                            minimax_enabled=_has_minimax_c,
                            kling_enabled=_has_kling_c,
                            deepseek_enabled=_has_deepseek_c,
                        )
                    is_auto_model = True
                if raw_op.get("character_ids") is not None or "character_ids" in params_dict:
                    raw_cn_cid_toks = _as_str_list(raw_op.get("character_ids")) + _as_str_list(
                        params_dict.get("character_ids")
                    )
                    if raw_cn_cid_toks:
                        if not _cids_cn:
                            _cards_cn_exp = await _get_stage_c_character_cards()
                            _cids_cn = _resolve_audio_op_character_ids(
                                raw_op,
                                params_dict,
                                prompt_str,
                                _cards_cn_exp,
                                multi_audio_batch=batch_create_counts.get(modality, 1) > 1,
                            )
                        if _cids_cn:
                            params_dict["_explicit_character_ids"] = list(_cids_cn)
                    else:
                        params_dict.pop("_explicit_character_ids", None)
                if (
                    modality == "audio"
                    and not str(params_dict.get("purpose") or "").strip()
                    and raw_op.get("attachment_index") is None
                    and not direct_url
                ):
                    _has_aud_ref_cn = bool(
                        any(u.node_type == "audio" for u in batch_ref_upstreams)
                        or any(pm == "audio" for pm in planned_up_modalities)
                    )
                    inferred_aud_purpose = _infer_audio_node_purpose_from_text(
                        title,
                        prompt_str,
                        params_dict,
                        model_spec=model_str,
                        has_audio_ref=_has_aud_ref_cn,
                        has_char_cards=bool(_cids_cn),
                    )
                    if inferred_aud_purpose:
                        params_dict["purpose"] = inferred_aud_purpose
                if modality == "video" and model_str:
                    clamp_video_params_for_model(model_str, params_dict)
                card_color = raw_op.get("card_color") or raw_op.get("color")
                raw_pin = (
                    raw_op.get("pin_colors")
                    if "pin_colors" in raw_op
                    else raw_op.get("pin_color")
                )
                bible_ratio_cn: str | None = None
                if (
                    modality in ("image", "video")
                    and not str(params_dict.get("ratio") or params_dict.get("aspect_ratio") or "").strip()
                    and not _coerce_param_bool(params_dict.get("ignore_production_bible"))
                ):
                    bible_ratio_cn = await _get_bible_default_ratio()
                est_w, est_h = _estimate_node_dimensions(
                    modality, params_dict, text_str, default_ratio=bible_ratio_cn
                )

                active_nodes_now = [n for n in all_nodes if n.id not in removed_node_ids]
                if inferred_upstreams and not placement and anchor_nd is None:
                    up_media_c = [u for u in inferred_upstreams if not is_group_node(u)]
                    if up_media_c:
                        up_min_y_c = min(float(u.position_y) for u in up_media_c)
                        up_max_b_c = max(
                            float(u.position_y) + get_node_dimensions(u)[1]
                            for u in up_media_c
                        )
                        center_y_c = max(
                            up_min_y_c, (up_min_y_c + up_max_b_c) / 2.0 - est_h / 2.0
                        )
                        up_grps_c = [
                            _find_containing_group(u.id, active_nodes_now) for u in up_media_c
                        ]
                        up_tgt_grp_c = (
                            up_grps_c[0].id
                            if (
                                up_grps_c
                                and up_grps_c[0] is not None
                                and all(
                                    g is not None and g.id == up_grps_c[0].id
                                    for g in up_grps_c
                                )
                            )
                            else None
                        )
                        rx_c = compute_downstream_stage_x(
                            up_media_c,
                            active_nodes_now,
                            gap_x=_DAG_COL_GAP_X,
                            target_group_id=up_tgt_grp_c,
                        )
                        hdr_obs_c = _build_header_aware_obstacle_boxes(
                            active_nodes_now, target_group_id=up_tgt_grp_c
                        )
                        px, py = _find_header_aware_pos(
                            rx_c,
                            center_y_c,
                            active_nodes_now,
                            w=est_w,
                            h=est_h,
                            target_group_id=up_tgt_grp_c,
                            prefer_axis="column",
                            precomputed_boxes=hdr_obs_c,
                        )
                    else:
                        px, py = _compute_header_aware_semantic_position(
                            placement=placement,
                            anchor_node=anchor_nd,
                            nodes=active_nodes_now,
                            selected_ids=deps.selected_node_ids,
                            point_anchor=deps.point_anchor,
                            viewport_rect=deps.viewport_rect,
                            node_w=est_w,
                            node_h=est_h,
                            modality=modality,
                            upstream_nodes=None,
                        )
                else:
                    px, py = _compute_header_aware_semantic_position(
                        placement=placement,
                        anchor_node=anchor_nd,
                        nodes=active_nodes_now,
                        selected_ids=deps.selected_node_ids,
                        point_anchor=deps.point_anchor,
                        viewport_rect=deps.viewport_rect,
                        node_w=est_w,
                        node_h=est_h,
                        modality=modality,
                        upstream_nodes=inferred_upstreams or None,
                    )

                cfg: dict[str, Any] = {
                    "prompt": prompt_str,
                    "params": params_dict,
                    "model": model_str,
                    "locked": False,
                    "card_color": str(card_color) if card_color else None,
                    "agent_name": badge["name"],
                    "agent_color": badge["color"],
                    "agent_role": badge["role_label"],
                }
                if is_auto_model:
                    cfg["model_source"] = "auto"
                elif raw_model_in is not None and str(raw_model_in).strip() and model_str:
                    cfg["model_source"] = "agent"
                if raw_pin is not None:
                    norm_pins, _ = normalize_pin_colors(raw_pin)
                    if norm_pins:
                        cfg["pin_color"] = norm_pins[0]
                        cfg["pin_colors"] = norm_pins

                out: dict[str, Any] = {}
                status_val = "idle"
                summary_val = ""
                version_val = 1

                if direct_url:
                    now_iso = datetime.now(UTC).isoformat()
                    direct_mime = _infer_direct_url_mime_type(direct_url, modality)
                    ver_item: dict[str, Any] = {
                        "version": 1,
                        "url": direct_url,
                        "mime_type": direct_mime,
                        **({"thumbnail_url": direct_url} if modality == "image" else {}),
                        **({"object_key": direct_obj_key} if direct_obj_key else {}),
                        "prompt": prompt_str or "外部导入媒体",
                        "created_at": now_iso,
                    }
                    out = {
                        "url": direct_url,
                        "mime_type": direct_mime,
                        **({"thumbnail_url": direct_url} if modality == "image" else {}),
                        **({"object_key": direct_obj_key} if direct_obj_key else {}),
                        "active_version": 1,
                        "versions": [ver_item],
                    }
                    _stamp_upload_provenance(cfg, out, [ver_item])
                    status_val = "done"
                    summary_val = f"外部导入媒体: {title}"

                att_idx = raw_op.get("attachment_index")
                if att_idx is not None and not out:
                    parsed_att_idx, idx_err = _parse_attachment_index(att_idx, deps.attachments)
                    if idx_err is not None or parsed_att_idx is None:
                        results_lines.append(f"#{idx + 1} create_node 失败: {idx_err}")
                        continue
                    att = deps.attachments[parsed_att_idx]
                    validated_att, val_err = await _validate_attachment_media(
                        att, deps=deps, db=db
                    )
                    if val_err is not None or validated_att is None:
                        results_lines.append(f"#{idx + 1} create_node {val_err}")
                        continue
                    att_url = str(validated_att["url"] or "").strip()
                    att_thumb = str(validated_att["thumbnail_url"] or att_url).strip()
                    att_obj_key = validated_att.get("object_key")
                    default_att_mime = {
                        "video": "video/mp4",
                        "audio": "audio/mpeg",
                        "image": "image/png",
                        "text": "text/plain",
                    }.get(modality, "image/png")
                    raw_att_mime = str(validated_att.get("mime_type") or "").strip()
                    if not raw_att_mime or raw_att_mime.lower() == "application/octet-stream":
                        url_path_clean = att_url.split("#", 1)[0].split("?", 1)[0]
                        guessed_mime = (mimetypes.guess_type(url_path_clean)[0] or "").strip()
                        if guessed_mime:
                            raw_att_mime = guessed_mime
                        elif raw_att_mime.lower() == "application/octet-stream":
                            raw_att_mime = ""
                    att_mime = raw_att_mime or default_att_mime
                    att_media_type = _infer_attachment_media_type(att, att_mime)
                    if (
                        att_media_type in ("image", "video", "audio", "text")
                        and att_media_type != modality
                    ) or (att_media_type == "file" and modality in ("image", "video", "audio")):
                        results_lines.append(
                            f"#{idx + 1} create_node 失败: 附件类型 ({att_media_type}) "
                            f"与目标节点类型 ({modality}) 不匹配"
                        )
                        continue

                    att_asset_id: str | None = None
                    matched_att_ast: Asset | None = None
                    raw_att_aid = str(att.get("asset_id") or att.get("id") or "").strip()
                    if raw_att_aid:
                        cand_att_ast = await db.get(Asset, raw_att_aid)
                        if cand_att_ast is not None:
                            cand_att_canvas = (
                                await db.get(Canvas, cand_att_ast.canvas_id)
                                if (cand_att_ast.canvas_id and cand_att_ast.canvas_id != canvas.id)
                                else (canvas if cand_att_ast.canvas_id == canvas.id else None)
                            )
                            cand_auth_cids: set[str] = set()
                            if (
                                cand_att_canvas is not None
                                and cand_att_canvas.id != canvas.id
                                and deps.requester_user_id
                            ):
                                from app.api.deps import has_canvas_access

                                if await has_canvas_access(
                                    db, cand_att_canvas, deps.requester_user_id
                                ):
                                    cand_auth_cids.add(cand_att_canvas.id)
                            acc_tids_att = await _get_stage_c_accessible_tids()
                            if _is_asset_authorized(
                                cand_att_ast,
                                canvas=canvas,
                                requester_user_id=deps.requester_user_id,
                                asset_canvas=cand_att_canvas,
                                authorized_canvas_ids=cand_auth_cids,
                                accessible_team_ids=acc_tids_att,
                            ):
                                key_match = bool(
                                    att_obj_key
                                    and cand_att_ast.object_key
                                    and str(cand_att_ast.object_key).strip().lower()
                                    == str(att_obj_key).lower()
                                )
                                url_match = bool(
                                    not att_obj_key
                                    and att_url
                                    and str(cand_att_ast.public_url or "").strip() == att_url
                                )
                                if key_match or url_match:
                                    att_asset_id = cand_att_ast.id
                                    matched_att_ast = cand_att_ast

                    ver_entry: dict[str, Any] = {
                        "version": 1,
                        "url": att_url,
                        "thumbnail_url": att_thumb,
                        "mime_type": att_mime,
                        "prompt": title,
                        "created_at": datetime.now(UTC).isoformat(),
                    }
                    if att_obj_key:
                        ver_entry["object_key"] = att_obj_key
                    if att_asset_id:
                        ver_entry["asset_id"] = att_asset_id

                    out = {
                        "url": att_url,
                        "thumbnail_url": att_thumb,
                        "mime_type": att_mime,
                        "active_version": 1,
                        "versions": [ver_entry],
                    }
                    if att_obj_key:
                        out["object_key"] = att_obj_key
                    if att_asset_id:
                        out["asset_id"] = att_asset_id
                    matched_att_meta = (
                        dict(matched_att_ast.meta or {}) if matched_att_ast is not None else {}
                    )
                    att_is_generated = bool(
                        str(att.get("source") or "").strip().lower() == "generated"
                        or str(att.get("generation_provider") or "").strip()
                        or str(att.get("vendor_task_id") or "").strip()
                        or bool(att.get("is_generated"))
                        or str(matched_att_meta.get("source") or "").strip().lower() == "generated"
                        or str(matched_att_meta.get("generation_provider") or "").strip()
                        or str(matched_att_meta.get("vendor_task_id") or "").strip()
                    )
                    if not att_is_generated:
                        _stamp_upload_provenance(cfg, out, [ver_entry])
                    status_val = "done"
                    summary_val = f"来自附件: {title}"

                asset_id = str(raw_op.get("asset_id") or "").strip()
                if asset_id and not out:
                    from app.api.deps import has_canvas_access

                    ast = await db.get(Asset, asset_id)
                    ast_canvas = (
                        await db.get(Canvas, ast.canvas_id)
                        if (ast is not None and ast.canvas_id and ast.canvas_id != canvas.id)
                        else (canvas if (ast is not None and ast.canvas_id == canvas.id) else None)
                    )
                    authorized_cids: set[str] = set()
                    if (
                        ast_canvas is not None
                        and ast_canvas.id != canvas.id
                        and deps.requester_user_id
                        and await has_canvas_access(db, ast_canvas, deps.requester_user_id)
                    ):
                        authorized_cids.add(ast_canvas.id)
                    acc_tids_c = await _get_stage_c_accessible_tids()
                    if ast is None or not _is_asset_authorized(
                        ast,
                        canvas=canvas,
                        requester_user_id=deps.requester_user_id,
                        asset_canvas=ast_canvas,
                        authorized_canvas_ids=authorized_cids,
                        accessible_team_ids=acc_tids_c,
                    ):
                        results_lines.append(
                            f"#{idx + 1} create_node 失败: 素材不存在或无权访问 ({asset_id})"
                        )
                        continue
                    ast_media_type = str(ast.media_type or "").strip().lower()
                    if ast_media_type in ("image", "video", "audio", "text") and ast_media_type != modality:
                        results_lines.append(
                            f"#{idx + 1} create_node 失败: 素材类型 ({ast_media_type}) "
                            f"与目标节点类型 ({modality}) 不匹配 ({asset_id})"
                        )
                        continue
                    ast_meta = dict(ast.meta or {})
                    ast_text = str(ast_meta.get("text") or "").strip()
                    ast_url = ast.public_url if not ast.public_url.startswith("node://") else ""
                    out = {
                        "url": ast_url,
                        "thumbnail_url": ast.thumbnail_url or ast.public_url,
                        "asset_id": ast.id,
                        "object_key": ast.object_key,
                        "mime_type": ast.mime_type,
                        "active_version": 1,
                        "versions": [
                            {
                                "version": 1,
                                "url": ast_url,
                                **({"text": ast_text} if ast_text else {}),
                                "prompt": title,
                                "created_at": datetime.now(UTC).isoformat(),
                            }
                        ],
                    }
                    if ast_text:
                        out["text"] = ast_text
                    status_val = "done"
                    summary_val = ast_text[:110] if ast_text else f"素材库引用: {title}"

                if modality == "text" and text_str and not out:
                    out = {
                        "text": text_str,
                        "mime_type": "text/markdown",
                        "active_version": 1,
                        "versions": [
                            {
                                "version": 1,
                                "text": text_str,
                                "prompt": prompt_str or title,
                                "created_at": datetime.now(UTC).isoformat(),
                            }
                        ],
                    }
                    status_val = "done"
                    summary_val = text_str.replace("\n", " ")[:110]

                new_node = CanvasNode(
                    id=generate_id("nod"),
                    canvas_id=deps.canvas_id,
                    node_type=modality,
                    title=title,
                    status=status_val,
                    execution_mode="agent",
                    position_x=px,
                    position_y=py,
                    width=est_w,
                    height=est_h,
                    config=cfg,
                    output=out,
                    summary=summary_val,
                    version=version_val,
                )
                db.add(new_node)
                all_nodes.append(new_node)
                by_id[new_node.id] = new_node
                batch_created_nids.add(new_node.id)
                if placement or anchor_tok:
                    explicitly_positioned_nids.add(new_node.id)
                _record_op_node(idx, new_node.id)
                alias = deps.aliases.register_node(new_node, ref=ref)
                upserted_nodes[new_node.id] = new_node
                _touch(new_node.id)

                eff_enroll_anchor = anchor_nd
                if eff_enroll_anchor is None and inferred_upstreams:
                    inferred_grps = [
                        _find_containing_group(u.id, all_nodes, removed_node_ids)
                        for u in inferred_upstreams
                    ]
                    if inferred_grps[0] is not None and all(
                        g is not None and g.id == inferred_grps[0].id for g in inferred_grps
                    ):
                        eff_enroll_anchor = inferred_upstreams[0]
                _auto_enroll_derived_node(eff_enroll_anchor, new_node, placement)

                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": new_node.id, "title": new_node.title}
                )
                model_note = (
                    f" [模型:{format_node_model_label(model_str)}]" if model_str else ""
                )
                key_warn_note = _build_unconfigured_model_warning(
                    modality, model_str, is_auto_model
                )
                results_lines.append(
                    f"#{idx + 1} 已创建 {modality} 节点 {alias}「{title}」"
                    f"@({int(px)},{int(py)}){model_note}{key_warn_note}"
                )
                summary_tags.append(f"新建{_short_step_title(title)}")

            elif op_name == "update_node":
                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target):
                    hint = _format_missing_node_hint(
                        raw_op.get("target"),
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=False,
                    )
                    results_lines.append(f"#{idx + 1} update_node 失败: 未找到目标节点{hint}")
                    continue
                err = await _check_node_writable(target, deps)
                if err:
                    results_lines.append(f"#{idx + 1} update_node 拒绝: {err}")
                    continue

                before = _node_snapshot(target)
                if raw_op.get("title") is not None:
                    target.title = str(raw_op["title"]).strip()[:200] or target.title

                cfg = dict(target.config or {})
                raw_params_patch = (
                    dict(raw_op["params"]) if isinstance(raw_op.get("params"), dict) else None
                )
                base_upd_p = dict(cfg.get("params") or {})
                persisted_upd_cids = _as_str_list(base_upd_p.get("_explicit_character_ids"))
                has_explicit_upd_cids = (raw_op.get("character_ids") is not None) or (
                    isinstance(raw_params_patch, dict) and "character_ids" in raw_params_patch
                )
                if has_explicit_upd_cids:
                    if isinstance(raw_params_patch, dict):
                        raw_params_patch.pop("_explicit_character_ids", None)
                    raw_upd_cid_toks = _as_str_list(raw_op.get("character_ids")) + (
                        _as_str_list(raw_params_patch.get("character_ids"))
                        if isinstance(raw_params_patch, dict)
                        else []
                    )
                    if raw_upd_cid_toks:
                        _cards_upd_exp = await _get_stage_c_character_cards()
                        norm_upd_cids = _normalize_explicit_character_ids_tokens(
                            raw_upd_cid_toks, _cards_upd_exp
                        )
                        if norm_upd_cids:
                            base_upd_p["_explicit_character_ids"] = norm_upd_cids
                        else:
                            base_upd_p.pop("_explicit_character_ids", None)
                    else:
                        base_upd_p.pop("_explicit_character_ids", None)
                    cfg["params"] = base_upd_p
                elif "prompt" in raw_op and raw_op.get("prompt") is not None and persisted_upd_cids:
                    _cards_upd_p = await _get_stage_c_character_cards()
                    prompt_matched_u = [
                        str(c.get("id") or "").strip()
                        for c in match_character_cards_in_prompt(
                            str(raw_op["prompt"]), _cards_upd_p, explicit_ids=None
                        )
                        if isinstance(c, dict) and str(c.get("id") or "").strip()
                    ]
                    if prompt_matched_u:
                        base_upd_p["_explicit_character_ids"] = prompt_matched_u
                    else:
                        base_upd_p["_explicit_character_ids"] = list(persisted_upd_cids)
                    cfg["params"] = base_upd_p
                model_switch_note = ""
                if "model" in raw_op:
                    upd_ref_img_cnt = 0
                    upd_frame_img_cnt = 0
                    upd_has_lf_edge = False
                    upd_ref_vid_cnt = 0
                    upd_ref_aud_cnt = 0
                    upd_has_mm_vid_ref = False
                    for ce in all_edges:
                        if (
                            ce.id in removed_edge_ids
                            or ce.target_node_id != target.id
                            or _is_derived_provenance_edge(ce)
                        ):
                            continue
                        if ce.source_node_id in removed_node_ids:
                            continue
                        src_nd = by_id.get(ce.source_node_id)
                        if src_nd is None:
                            continue
                        ce_meta = (
                            ce.edge_meta if isinstance(getattr(ce, "edge_meta", None), dict) else {}
                        )
                        ce_slot, _ = normalize_edge_slot(ce_meta.get("slot"))
                        if ce_slot in ("first_frame", "last_frame"):
                            if src_nd.node_type == "image":
                                upd_frame_img_cnt += 1
                            if ce_slot == "last_frame":
                                upd_has_lf_edge = True
                            continue
                        if ce_slot in ("audio_drive", "video_ref"):
                            upd_has_mm_vid_ref = True
                        if src_nd.node_type == "image":
                            upd_ref_img_cnt += 1
                        elif src_nd.node_type == "video":
                            upd_ref_vid_cnt += 1
                            if target.node_type in ("video", "audio"):
                                upd_has_mm_vid_ref = True
                        elif src_nd.node_type == "audio":
                            upd_ref_aud_cnt += 1
                            if target.node_type == "video":
                                upd_has_mm_vid_ref = True

                    raw_upd_m = raw_op.get("model")
                    locked_models_u = getattr(deps, "approval_user_locked_models", None) or {}
                    raw_locked_user_m = (
                        str(locked_models_u.get(target.id) or "").strip()
                        if target.id in locked_models_u
                        else ""
                    )
                    norm_locked_user_m, _ = (
                        normalize_node_model_spec(target.node_type, raw_locked_user_m)
                        if raw_locked_user_m
                        else (None, None)
                    )
                    locked_user_m = norm_locked_user_m or raw_locked_user_m

                    if raw_upd_m is None or str(raw_upd_m).strip().lower() in ("", "none", "null", "default", "auto"):
                        if locked_user_m:
                            cfg["model"] = locked_user_m
                            cfg["model_source"] = "user"
                            model_switch_note = (
                                f", 已保留用户在审批卡手动选定的模型 {format_node_model_label(locked_user_m)}"
                                "（同轮勿擅自改回原模型）"
                            )
                        else:
                            upd_prompt_s = str(
                                raw_op.get("prompt")
                                if raw_op.get("prompt") is not None
                                else cfg.get("prompt") or ""
                            )
                            upd_params_d = {
                                **dict(cfg.get("params") or {}),
                                **(dict(raw_op["params"]) if isinstance(raw_op.get("params"), dict) else {}),
                            }
                            if target.node_type == "video" and isinstance(raw_op.get("params"), dict):
                                sync_video_mode_params(upd_params_d, raw_op["params"])
                            _m_set_u = getattr(getattr(deps, "models", None), "settings", None)
                            _has_speech_u = (
                                bool(
                                    _m_set_u.volcengine_speech_api_key
                                    or (
                                        _m_set_u.volcengine_speech_app_id
                                        and _m_set_u.volcengine_speech_access_token
                                    )
                                )
                                if _m_set_u is not None
                                else None
                            )
                            _has_dashscope_audio_u = (
                                bool(_m_set_u.dashscope_api_key) if _m_set_u is not None else None
                            )
                            _has_ds_key_u = bool(_m_set_u and _m_set_u.dashscope_api_key)
                            _has_mm_u = bool(_m_set_u and getattr(_m_set_u, "minimax_api_key", ""))
                            _has_kl_u = bool(
                                _m_set_u
                                and (
                                    getattr(_m_set_u, "kling_api_key", "")
                                    or (
                                        getattr(_m_set_u, "kling_access_key", "")
                                        and getattr(_m_set_u, "kling_secret_key", "")
                                    )
                                )
                            )
                            _has_deepseek_u = (
                                bool(_m_set_u.deepseek_api_key) if _m_set_u is not None else None
                            )
                            _has_volc_icl_u = (
                                bool(
                                    _has_speech_u
                                    and getattr(_m_set_u, "volcengine_icl_speaker_id", None)
                                )
                                if _m_set_u is not None
                                else None
                            )
                            if target.node_type == "audio":
                                _cards_u = await _get_stage_c_character_cards()
                                _cids_u = _resolve_audio_op_character_ids(
                                    raw_op,
                                    upd_params_d,
                                    upd_prompt_s,
                                    _cards_u,
                                    multi_audio_batch=False,
                                )
                                def_m = resolve_audio_smart_default_with_cards(
                                    media_tier=getattr(deps, "media_tier", "auto"),
                                    user_text=deps.latest_user_text or deps.goal,
                                    title=target.title or "",
                                    prompt=upd_prompt_s,
                                    params=upd_params_d,
                                    upstream_image_ref_count=upd_ref_img_cnt,
                                    upstream_video_ref_count=upd_ref_vid_cnt,
                                    upstream_audio_ref_count=upd_ref_aud_cnt,
                                    has_multimodal_video_ref=upd_has_mm_vid_ref,
                                    has_explicit_characters=bool(_cids_u),
                                    is_refining_existing_output=_node_has_content(target),
                                    remaining_budget_cny=deps.cost.remaining_cny,
                                    dashscope_enabled=(
                                        bool(
                                            _m_set_u.dashscope_api_key
                                            and _m_set_u.dashscope_base_url
                                        )
                                        if _m_set_u is not None
                                        else None
                                    ),
                                    dashscope_audio_enabled=_has_dashscope_audio_u,
                                    dashscope_key_enabled=_has_ds_key_u,
                                    ark_enabled=(
                                        bool(_m_set_u.volcengine_ark_api_key)
                                        if _m_set_u is not None
                                        else None
                                    ),
                                    speech_enabled=_has_speech_u,
                                    volcengine_icl_enabled=_has_volc_icl_u,
                                    minimax_enabled=_has_mm_u,
                                    kling_enabled=_has_kl_u,
                                    deepseek_enabled=(
                                        bool(_m_set_u.deepseek_api_key)
                                        if _m_set_u is not None
                                        else None
                                    ),
                                    character_cards=_cards_u,
                                    explicit_character_ids=_cids_u,
                                )
                            elif target.node_type in ("image", "video", "text"):
                                def_m = resolve_smart_default_node_model(
                                    target.node_type,
                                    media_tier=getattr(deps, "media_tier", "auto"),
                                    user_text=deps.latest_user_text or deps.goal,
                                    title=target.title or "",
                                    prompt=upd_prompt_s,
                                    params=upd_params_d,
                                    upstream_image_ref_count=upd_ref_img_cnt,
                                    upstream_video_ref_count=upd_ref_vid_cnt,
                                    upstream_audio_ref_count=upd_ref_aud_cnt,
                                    has_multimodal_video_ref=upd_has_mm_vid_ref,
                                    has_explicit_characters=bool(
                                        getattr(deps, "explicit_character_ids", None)
                                    ),
                                    is_refining_existing_output=_node_has_content(target),
                                    remaining_budget_cny=deps.cost.remaining_cny,
                                    dashscope_enabled=(
                                        bool(
                                            _m_set_u.dashscope_api_key
                                            and _m_set_u.dashscope_base_url
                                        )
                                        if _m_set_u is not None
                                        else None
                                    ),
                                    dashscope_audio_enabled=_has_dashscope_audio_u,
                                    dashscope_key_enabled=_has_ds_key_u,
                                    ark_enabled=(
                                        bool(_m_set_u.volcengine_ark_api_key)
                                        if _m_set_u is not None
                                        else None
                                    ),
                                    speech_enabled=_has_speech_u,
                                    volcengine_icl_enabled=_has_volc_icl_u,
                                    minimax_enabled=_has_mm_u,
                                    kling_enabled=_has_kl_u,
                                    deepseek_enabled=_has_deepseek_u,
                                )
                            else:
                                def_m = get_default_node_model_spec(target.node_type)
                            cfg["model"] = def_m
                            cfg["model_source"] = "auto"
                            model_switch_note = f", 模型→{format_node_model_label(def_m)}"
                    else:
                        norm_upd_m, upd_m_err = normalize_node_model_spec(
                            target.node_type, raw_upd_m
                        )
                        if upd_m_err is not None:
                            results_lines.append(f"#{idx + 1} update_node 失败: {upd_m_err}")
                            continue
                        if locked_user_m:
                            cfg["model"] = locked_user_m
                            cfg["model_source"] = "user"
                            if norm_upd_m is None or norm_upd_m != locked_user_m:
                                model_switch_note = (
                                    f", 已保留用户在审批卡手动选定的模型 {format_node_model_label(locked_user_m)}"
                                    "（同轮勿擅自改回原模型）"
                                )
                            else:
                                model_switch_note = f", 模型→{format_node_model_label(locked_user_m)}"
                        else:
                            was_upd_guarded = False
                            eff_upd_params = {
                                **dict(cfg.get("params") or {}),
                                **(dict(raw_op["params"]) if isinstance(raw_op.get("params"), dict) else {}),
                            }
                            if target.node_type == "video" and isinstance(raw_op.get("params"), dict):
                                sync_video_mode_params(eff_upd_params, raw_op["params"])
                            if norm_upd_m is not None and target.node_type in ("image", "video", "audio"):
                                eff_upd_prompt = str(
                                    raw_op["prompt"]
                                    if raw_op.get("prompt") is not None
                                    else (cfg.get("prompt") or "")
                                )
                                eff_upd_guard_imgs = (
                                    max(upd_ref_img_cnt + upd_frame_img_cnt, 0)
                                    if target.node_type == "video"
                                    else upd_ref_img_cnt
                                )
                                eff_upd_guard_p = (
                                    {**eff_upd_params, "last_frame_url": "__connected_last_frame__"}
                                    if (
                                        target.node_type == "video"
                                        and upd_has_lf_edge
                                        and not eff_upd_params.get("last_frame_url")
                                    )
                                    else eff_upd_params
                                )
                                eff_upd_has_imgs = bool(
                                    eff_upd_guard_imgs > 0
                                    or str(
                                        eff_upd_params.get("first_frame_url")
                                        or eff_upd_params.get("first_frame")
                                        or ""
                                    ).strip()
                                    or str(
                                        eff_upd_params.get("last_frame_url")
                                        or eff_upd_params.get("last_frame")
                                        or ""
                                    ).strip()
                                    or (
                                        isinstance(eff_upd_params.get("reference_images"), list)
                                        and len(eff_upd_params["reference_images"]) > 0
                                    )
                                )
                                norm_upd_m, was_upd_guarded = enforce_economy_tier_model_guard(
                                    target.node_type,
                                    norm_upd_m,
                                    media_tier=getattr(deps, "media_tier", "auto"),
                                    user_text=deps.latest_user_text or deps.goal,
                                    params=eff_upd_guard_p,
                                    prompt=eff_upd_prompt,
                                    ref_image_count=eff_upd_guard_imgs,
                                    ref_video_count=upd_ref_vid_cnt,
                                    ref_audio_count=upd_ref_aud_cnt,
                                    has_image_refs=eff_upd_has_imgs,
                                )
                            cfg["model"] = norm_upd_m
                            if was_upd_guarded:
                                cfg["model_source"] = "auto"
                            else:
                                cfg["model_source"] = "agent"
                            if norm_upd_m:
                                upd_key_warn = _build_unconfigured_model_warning(
                                    target.node_type, norm_upd_m, was_upd_guarded
                                )
                                model_switch_note = (
                                    f", 模型→{format_node_model_label(norm_upd_m)}{upd_key_warn}"
                                )
                if raw_op.get("prompt") is not None:
                    cfg["prompt"] = str(raw_op["prompt"])
                if raw_params_patch is not None:
                    merged_upd_p = {**dict(cfg.get("params") or {}), **raw_params_patch}
                    if target.node_type == "video":
                        clamp_upd_vid_m = (
                            None
                            if (
                                "model" not in raw_op
                                and str(cfg.get("model_source") or "").strip().lower() == "auto"
                                and not bool(cfg.get("locked"))
                            )
                            else str(cfg.get("model") or "")
                        )
                        sync_video_mode_params(
                            merged_upd_p, raw_params_patch, model_spec=clamp_upd_vid_m
                        )
                    cfg["params"] = merged_upd_p
                elif target.node_type == "video" and "model" in raw_op and cfg.get("model"):
                    merged_upd_p = dict(cfg.get("params") or {})
                    clamp_video_params_for_model(str(cfg.get("model") or ""), merged_upd_p)
                    cfg["params"] = merged_upd_p
                if target.node_type == "audio":
                    aud_params = dict(cfg.get("params") or {})
                    aud_params_changed = False
                    if raw_params_patch is not None:
                        patched_purpose = str(raw_params_patch.get("purpose") or "").strip().lower()
                        has_explicit_task_type = bool(
                            str(raw_params_patch.get("audio_task_type") or "").strip()
                        )
                        if patched_purpose in ("voice", "music", "sfx") and not has_explicit_task_type:
                            aud_params["audio_task_type"] = "generate"
                            for stale_k in (
                                "dubbing_config",
                                "target_language",
                                "dialogue_enhancement",
                                "glossaries",
                                "custom_subtitle",
                            ):
                                aud_params.pop(stale_k, None)
                            aud_params_changed = True
                        elif (
                            patched_purpose in ("separate", "split", "stem", "stems")
                            and not has_explicit_task_type
                        ):
                            aud_params["audio_task_type"] = "separate"
                            for stale_k in (
                                "dubbing_config",
                                "target_language",
                                "dialogue_enhancement",
                                "glossaries",
                                "custom_subtitle",
                            ):
                                aud_params.pop(stale_k, None)
                            aud_params_changed = True
                        elif (
                            patched_purpose in ("dubbing", "dub", "translate_dub")
                            and not has_explicit_task_type
                        ):
                            aud_params["audio_task_type"] = "dubbing"
                            aud_params_changed = True
                    if "model" in raw_op:
                        eff_aud_m = str(cfg.get("model") or "").strip()
                        if eff_aud_m and not is_seed_audio_1_5_model(eff_aud_m):
                            for stale_k in (
                                "audio_task_type",
                                "dubbing_config",
                                "target_language",
                                "dialogue_enhancement",
                                "glossaries",
                                "custom_subtitle",
                                "include_video",
                            ):
                                if stale_k in aud_params:
                                    aud_params.pop(stale_k, None)
                                    aud_params_changed = True
                            cur_purpose = str(aud_params.get("purpose") or "").strip().lower()
                            if cur_purpose in (
                                "separate",
                                "split",
                                "stem",
                                "stems",
                                "dubbing",
                                "dub",
                                "translate_dub",
                            ):
                                aud_params["purpose"] = "voice"
                                aud_params_changed = True
                    if aud_params_changed:
                        cfg["params"] = aud_params
                    if (
                        "model" not in raw_op
                        and target.status == "idle"
                        and not _node_has_content(target)
                        and cfg.get("model_source") == "auto"
                        and target.id not in (getattr(deps, "approval_user_locked_models", None) or {})
                        and (raw_op.get("prompt") is not None or raw_params_patch is not None)
                    ):
                        auto_u_img = 0
                        auto_u_vid = 0
                        auto_u_aud = 0
                        for ce_au in all_edges:
                            if (
                                ce_au.id in removed_edge_ids
                                or ce_au.target_node_id != target.id
                                or ce_au.source_node_id in removed_node_ids
                                or _is_derived_provenance_edge(ce_au)
                            ):
                                continue
                            sn_au = by_id.get(ce_au.source_node_id)
                            if sn_au is None or is_group_node(sn_au):
                                continue
                            if sn_au.node_type == "image":
                                auto_u_img += 1
                            elif sn_au.node_type == "video":
                                auto_u_vid += 1
                            elif sn_au.node_type == "audio":
                                auto_u_aud += 1
                        _m_set_au = getattr(getattr(deps, "models", None), "settings", None)
                        _has_speech_au = (
                            bool(
                                _m_set_au.volcengine_speech_api_key
                                or (
                                    _m_set_au.volcengine_speech_app_id
                                    and _m_set_au.volcengine_speech_access_token
                                )
                            )
                            if _m_set_au is not None
                            else None
                        )
                        _cards_au = await _get_stage_c_character_cards()
                        _prompt_au = str(cfg.get("prompt") or "")
                        _params_au = dict(cfg.get("params") or {})
                        _cids_au = _resolve_audio_op_character_ids(
                            raw_op,
                            _params_au,
                            _prompt_au,
                            _cards_au,
                            multi_audio_batch=False,
                        )
                        refreshed_au_m = resolve_audio_smart_default_with_cards(
                            media_tier=getattr(deps, "media_tier", "auto"),
                            user_text=deps.latest_user_text or deps.goal,
                            title=target.title or "",
                            prompt=_prompt_au,
                            params=_params_au,
                            upstream_image_ref_count=auto_u_img,
                            upstream_video_ref_count=auto_u_vid,
                            upstream_audio_ref_count=auto_u_aud,
                            has_multimodal_video_ref=(auto_u_vid > 0),
                            has_explicit_characters=bool(_cids_au),
                            remaining_budget_cny=deps.cost.remaining_cny,
                            dashscope_enabled=(
                                bool(_m_set_au.dashscope_api_key and _m_set_au.dashscope_base_url)
                                if _m_set_au is not None
                                else None
                            ),
                            dashscope_audio_enabled=(
                                bool(_m_set_au.dashscope_api_key) if _m_set_au is not None else None
                            ),
                            dashscope_key_enabled=bool(_m_set_au and _m_set_au.dashscope_api_key),
                            ark_enabled=(
                                bool(_m_set_au.volcengine_ark_api_key)
                                if _m_set_au is not None
                                else None
                            ),
                            speech_enabled=_has_speech_au,
                            volcengine_icl_enabled=(
                                bool(
                                    _has_speech_au
                                    and getattr(_m_set_au, "volcengine_icl_speaker_id", None)
                                )
                                if _m_set_au is not None
                                else None
                            ),
                            minimax_enabled=bool(
                                _m_set_au and getattr(_m_set_au, "minimax_api_key", "")
                            ),
                            kling_enabled=bool(
                                _m_set_au
                                and (
                                    getattr(_m_set_au, "kling_api_key", "")
                                    or (
                                        getattr(_m_set_au, "kling_access_key", "")
                                        and getattr(_m_set_au, "kling_secret_key", "")
                                    )
                                )
                            ),
                            deepseek_enabled=(
                                bool(_m_set_au.deepseek_api_key)
                                if _m_set_au is not None
                                else None
                            ),
                            character_cards=_cards_au,
                            explicit_character_ids=_cids_au,
                        )
                        if refreshed_au_m and refreshed_au_m != cfg.get("model"):
                            cfg["model"] = refreshed_au_m
                            model_switch_note = f", 模型→{format_node_model_label(refreshed_au_m)}"
                if "card_color" in raw_op or "color" in raw_op:
                    cfg["card_color"] = raw_op.get("card_color") or raw_op.get("color")
                target.config = cfg
                flag_modified(target, "config")

                new_text = (
                    raw_op.get("text")
                    if raw_op.get("text") is not None
                    else raw_op.get("content")
                )
                if new_text is not None and target.node_type == "text":
                    new_text_str = str(new_text)
                    out = dict(target.output or {})
                    prev_versions = list(out.get("versions") or [])
                    has_prior_text = bool(prev_versions or out.get("text") or out.get("url"))
                    next_ver = (
                        max(
                            int(target.version or 0) if has_prior_text else 0,
                            *(int(v.get("version") or 0) for v in prev_versions),
                            0,
                        )
                        + 1
                    )
                    prev_versions.append(
                        {
                            "version": next_ver,
                            "text": new_text_str,
                            "prompt": str(cfg.get("prompt") or target.title),
                            "created_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    out.update(
                        {
                            "text": new_text_str,
                            "active_version": next_ver,
                            "versions": prev_versions,
                            "error": None,
                        }
                    )
                    target.output = out
                    target.version = next_ver
                    target.status = "done"
                    target.summary = new_text_str.replace("\n", " ")[:110]
                    flag_modified(target, "output")

                deps.aliases.register_node(target)
                upserted_nodes[target.id] = target
                _touch(target.id)
                new_changeset_entries.append(
                    {
                        "kind": "update_node",
                        "node_id": target.id,
                        "title": target.title,
                        "before": before,
                    }
                )
                al_t = deps.aliases.alias_of(target.id)
                results_lines.append(
                    f"#{idx + 1} 已更新节点 {al_t}「{target.title}」(v{target.version}{model_switch_note})"
                )
                summary_tags.append("更新节点")

            elif op_name == "duplicate_node":
                src = _resolve_node(str(raw_op.get("target") or ""))
                if src is None or is_group_node(src):
                    hint = _format_missing_node_hint(
                        raw_op.get("target"),
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=False,
                    )
                    results_lines.append(f"#{idx + 1} duplicate_node 失败: 未找到目标节点{hint}")
                    continue
                ref = str(raw_op.get("ref") or "").strip() or None
                placement_dup = str(raw_op.get("placement") or "right_of").strip().lower()
                dup_w, dup_h = get_node_dimensions(src)
                px, py = _compute_semantic_position(
                    placement=placement_dup,
                    anchor_node=src,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=deps.selected_node_ids,
                    point_anchor=deps.point_anchor,
                    viewport_rect=deps.viewport_rect,
                    node_w=dup_w,
                    node_h=dup_h,
                )
                dup_cfg = {
                    **copy.deepcopy(dict(src.config or {})),
                    "locked": False,
                    "cloned_from_node_id": src.id,
                }
                if isinstance(dup_cfg.get("params"), dict):
                    clean_p = dict(dup_cfg["params"])
                    clean_p.pop("mask_url", None)
                    clean_p.pop("mask_bbox_pct", None)
                    dup_cfg["params"] = clean_p
                dup = CanvasNode(
                    id=generate_id("nod"),
                    canvas_id=deps.canvas_id,
                    node_type=src.node_type,
                    title=str(raw_op.get("title") or f"{src.title} 副本")[:200],
                    status="done" if src.status == "done" else "idle",
                    execution_mode=src.execution_mode,
                    position_x=px,
                    position_y=py,
                    width=dup_w,
                    height=dup_h,
                    config=dup_cfg,
                    output=copy.deepcopy(dict(src.output or {})),
                    summary=src.summary,
                    version=src.version,
                )
                db.add(dup)
                all_nodes.append(dup)
                by_id[dup.id] = dup
                batch_created_nids.add(dup.id)
                _record_op_node(idx, dup.id)
                alias = deps.aliases.register_node(dup, ref=ref)
                upserted_nodes[dup.id] = dup
                _touch(dup.id)
                _auto_enroll_derived_node(src, dup, placement_dup)
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": dup.id, "title": dup.title}
                )
                results_lines.append(f"#{idx + 1} 已复制节点为 {alias}「{dup.title}」")
                summary_tags.append("复制节点")

            elif op_name == "move_nodes":
                raw_targets = _as_str_list(
                    raw_op.get("targets") if "targets" in raw_op else raw_op.get("target")
                )
                seen_mv: set[str] = set()
                valid_targets: list[CanvasNode] = []
                for t in raw_targets:
                    nd = _resolve_node(t)
                    if nd is not None and nd.id not in seen_mv:
                        seen_mv.add(nd.id)
                        valid_targets.append(nd)
                if not valid_targets:
                    hint = _format_missing_node_hint(
                        raw_targets[0] if raw_targets else None,
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=None,
                    )
                    results_lines.append(f"#{idx + 1} move_nodes 失败: 未找到目标节点{hint}")
                    continue
                placement = str(raw_op.get("placement") or "").strip().lower() or None
                anchor_tok = (
                    raw_op.get("anchor") or raw_op.get("anchor_ref") or raw_op.get("group")
                )
                if not placement and raw_op.get("group"):
                    placement = "in_group"
                anchor_nd = _resolve_node(str(anchor_tok)) if anchor_tok else None
                dx = _safe_float(raw_op.get("dx"), 0.0)
                dy = _safe_float(raw_op.get("dy"), 0.0)

                moved_count = 0
                affected_groups: set[str] = set()
                for t_idx, nd in enumerate(valid_targets):
                    err = await _check_node_writable(nd, deps)
                    if err:
                        results_lines.append(f"#{idx + 1} move_nodes 跳过: {err}")
                        continue
                    old_x, old_y = nd.position_x, nd.position_y
                    before = _node_snapshot(nd)
                    mw, mh = get_node_dimensions(nd)
                    if placement:
                        if (
                            placement == "in_group"
                            and anchor_nd is not None
                            and is_group_node(anchor_nd)
                        ):
                            eff_anchor = anchor_nd
                        else:
                            eff_anchor = anchor_nd if t_idx == 0 else valid_targets[t_idx - 1]
                        if (
                            placement == "outside_group"
                            and eff_anchor is None
                            and not is_group_node(nd)
                        ):
                            eff_anchor = _find_containing_group(
                                nd.id, all_nodes, removed_node_ids
                            )
                        nx, ny = _compute_semantic_position(
                            placement=placement,
                            anchor_node=eff_anchor,
                            nodes=[
                                n
                                for n in all_nodes
                                if n.id not in removed_node_ids and n.id != nd.id
                            ],
                            selected_ids=deps.selected_node_ids,
                            point_anchor=deps.point_anchor,
                            viewport_rect=deps.viewport_rect,
                            node_w=mw,
                            node_h=mh,
                        )
                        nd.position_x, nd.position_y = nx, ny
                    else:
                        nd.position_x = round(nd.position_x + dx, 1)
                        nd.position_y = round(nd.position_y + dy, 1)

                    step_dx = nd.position_x - old_x
                    step_dy = nd.position_y - old_y
                    explicitly_positioned_nids.add(nd.id)
                    upserted_nodes[nd.id] = nd
                    _touch(nd.id)
                    moved_count += 1
                    new_changeset_entries.append(
                        {"kind": "move_node", "node_id": nd.id, "title": nd.title, "before": before}
                    )

                    if is_group_node(nd):
                        for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                            mnd = by_id.get(mid)
                            if mnd and mnd.id not in removed_node_ids and mnd.id not in seen_mv:
                                if await _check_node_writable(mnd, deps) is None:
                                    mbefore = _node_snapshot(mnd)
                                    mnd.position_x = round(mnd.position_x + step_dx, 1)
                                    mnd.position_y = round(mnd.position_y + step_dy, 1)
                                    explicitly_positioned_nids.add(mnd.id)
                                    upserted_nodes[mnd.id] = mnd
                                    new_changeset_entries.append(
                                        {
                                            "kind": "move_node",
                                            "node_id": mnd.id,
                                            "title": mnd.title,
                                            "before": mbefore,
                                        }
                                    )
                    elif (
                        placement == "in_group"
                        and anchor_nd is not None
                        and is_group_node(anchor_nd)
                    ):
                        old_grp_mv = _find_containing_group(nd.id, all_nodes, removed_node_ids)
                        if (
                            old_grp_mv is not None
                            and old_grp_mv.id != anchor_nd.id
                            and await _check_node_writable(old_grp_mv, deps) is None
                        ):
                            _record_group_before_once(old_grp_mv)
                            og_cfg_mv = dict(old_grp_mv.config or {})
                            og_cfg_mv["member_node_ids"] = [
                                m for m in list(og_cfg_mv.get("member_node_ids") or []) if m != nd.id
                            ]
                            old_grp_mv.config = og_cfg_mv
                            flag_modified(old_grp_mv, "config")
                            upserted_nodes[old_grp_mv.id] = old_grp_mv
                            affected_groups.add(old_grp_mv.id)
                        if await _check_node_writable(anchor_nd, deps) is None:
                            _record_group_before_once(anchor_nd)
                            tg_cfg_mv = dict(anchor_nd.config or {})
                            tg_mids = list(tg_cfg_mv.get("member_node_ids") or [])
                            if nd.id not in tg_mids:
                                tg_mids.append(nd.id)
                                tg_cfg_mv["member_node_ids"] = tg_mids
                                anchor_nd.config = tg_cfg_mv
                                flag_modified(anchor_nd, "config")
                            upserted_nodes[anchor_nd.id] = anchor_nd
                            affected_groups.add(anchor_nd.id)
                    else:
                        old_grp_mv = _find_containing_group(nd.id, all_nodes, removed_node_ids)
                        should_detach = False
                        if old_grp_mv is not None:
                            if placement == "outside_group":
                                should_detach = True
                            elif anchor_nd is not None:
                                if is_group_node(anchor_nd):
                                    # Anchoring relative to another group or outside its own group detaches it
                                    if anchor_nd.id != old_grp_mv.id or placement in (
                                        "right_of",
                                        "left_of",
                                        "above",
                                        "below",
                                        "outside_group",
                                    ):
                                        should_detach = True
                                else:
                                    anchor_grp = _find_containing_group(
                                        anchor_nd.id, all_nodes, removed_node_ids
                                    )
                                    if anchor_grp is None or anchor_grp.id != old_grp_mv.id:
                                        should_detach = True
                        if should_detach and old_grp_mv is not None:
                            if await _check_node_writable(old_grp_mv, deps) is None:
                                _record_group_before_once(old_grp_mv)
                                gcfg_mv = dict(old_grp_mv.config or {})
                                gcfg_mv["member_node_ids"] = [
                                    m
                                    for m in list(gcfg_mv.get("member_node_ids") or [])
                                    if m != nd.id
                                ]
                                old_grp_mv.config = gcfg_mv
                                flag_modified(old_grp_mv, "config")
                                upserted_nodes[old_grp_mv.id] = old_grp_mv
                                affected_groups.add(old_grp_mv.id)
                        elif old_grp_mv is not None:
                            affected_groups.add(old_grp_mv.id)

                for gid in affected_groups:
                    grp = by_id.get(gid)
                    if grp is not None and grp.id not in removed_node_ids:
                        _sync_group_bounds(grp, push_apart=True)
                results_lines.append(f"#{idx + 1} 已移动 {moved_count} 个节点")
                summary_tags.append("移动节点")

            elif op_name == "delete_nodes":
                raw_targets = _as_str_list(
                    raw_op.get("targets") if "targets" in raw_op else raw_op.get("target")
                )
                delete_members = bool(raw_op.get("delete_members", False))
                immediate_nodes: list[CanvasNode] = []
                confirm_nodes: list[CanvasNode] = []
                seen_del: set[str] = set()

                resolved_del_nodes: list[CanvasNode] = []
                seen_resolve_del: set[str] = set()
                for tok in raw_targets:
                    nd = _resolve_node(tok)
                    if nd is None or nd.id in seen_resolve_del:
                        continue
                    seen_resolve_del.add(nd.id)
                    resolved_del_nodes.append(nd)
                # Process group nodes BEFORE member nodes so `delete_members=True` cannot be bypassed
                # by member-first ordering and Revert restores group membership cleanly!
                resolved_del_nodes.sort(key=lambda n: 0 if is_group_node(n) else 1)

                # 4-Guard Same-Run Silent Scratch Delete derivation from persistent `deps.changeset`
                all_run_cs_del = [*list(deps.changeset or []), *new_changeset_entries]
                run_created_ids_del: set[str] = {
                    str(e.get("node_id") or "").strip()
                    for e in all_run_cs_del
                    if isinstance(e, dict)
                    and e.get("kind") == "create_node"
                    and str(e.get("node_id") or "").strip()
                }
                run_generated_ids_del: set[str] = {
                    str(e.get("node_id") or "").strip()
                    for e in all_run_cs_del
                    if isinstance(e, dict)
                    and e.get("kind") == "generate"
                    and str(e.get("node_id") or "").strip()
                }
                last_agent_ver_del: dict[str, int] = {}
                last_agent_ts_del: dict[str, str] = {}
                for cs_e in list(deps.changeset or []):
                    if not isinstance(cs_e, dict):
                        continue
                    cnid = str(cs_e.get("node_id") or "").strip()
                    if not cnid:
                        continue
                    if cs_e.get("after_version") is not None:
                        last_agent_ver_del[cnid] = _safe_int(cs_e.get("after_version"), 1)
                    if cs_e.get("after_updated_at"):
                        last_agent_ts_del[cnid] = str(cs_e["after_updated_at"])

                cand_scratch_nids: set[str] = set()
                for nd_c in resolved_del_nodes:
                    if is_group_node(nd_c):
                        if delete_members:
                            for mid_c in list(dict(nd_c.config or {}).get("member_node_ids") or []):
                                if mid_c in run_created_ids_del:
                                    cand_scratch_nids.add(str(mid_c))
                    elif nd_c.id in run_created_ids_del:
                        cand_scratch_nids.add(nd_c.id)

                completed_task_nids_del: set[str] = set()
                card_source_nids_del: set[str] = set()
                if cand_scratch_nids:
                    completed_task_nids_del = {
                        str(nid_t)
                        for nid_t in (
                            await db.scalars(
                                select(TaskItem.target_node_id).where(
                                    TaskItem.canvas_id == deps.canvas_id,
                                    TaskItem.target_node_id.in_(list(cand_scratch_nids)),
                                    TaskItem.status == "completed",
                                )
                            )
                        ).all()
                        if nid_t
                    }
                    fld_cards_del: list[dict[str, Any]] = []
                    if canvas.folder_id:
                        from app.models.folder import CanvasFolder

                        fld_del = await db.get(CanvasFolder, canvas.folder_id)
                        if fld_del is not None:
                            fld_cards_del = list(
                                (fld_del.settings or {}).get("character_cards") or []
                            )
                    card_source_nids_del = _collect_character_card_source_node_ids(
                        canvas, fld_cards_del
                    )

                def _has_paid_generation_provenance(nd_chk: CanvasNode) -> bool:
                    out_chk = dict(nd_chk.output or {})
                    if str(out_chk.get("vendor_task_id") or "").strip() or str(
                        out_chk.get("generation_provider") or ""
                    ).strip():
                        return True
                    for v_it in list(out_chk.get("versions") or []):
                        if isinstance(v_it, dict) and (
                            str(v_it.get("vendor_task_id") or "").strip()
                            or str(v_it.get("generation_provider") or "").strip()
                        ):
                            return True
                    return False

                def _was_manually_edited_after_agent(
                    nd_chk: CanvasNode,
                    _ver_map: dict[str, int] = last_agent_ver_del,
                    _ts_map: dict[str, str] = last_agent_ts_del,
                ) -> bool:
                    if nd_chk.id in batch_created_nids:
                        return False
                    if nd_chk.execution_mode == "manual":
                        return True
                    if nd_chk.id in (deps.active_node_ids or set()):
                        return True
                    exp_ver = _ver_map.get(nd_chk.id)
                    if exp_ver is not None and int(nd_chk.version or 1) != exp_ver:
                        return True
                    exp_ts = _ts_map.get(nd_chk.id)
                    if exp_ts and nd_chk.updated_at is not None:
                        try:
                            cur_dt = nd_chk.updated_at
                            if cur_dt.tzinfo is None:
                                cur_dt = cur_dt.replace(tzinfo=UTC)
                            exp_dt = datetime.fromisoformat(exp_ts.replace("Z", "+00:00"))
                            if exp_dt.tzinfo is None:
                                exp_dt = exp_dt.replace(tzinfo=UTC)
                            if (cur_dt - exp_dt).total_seconds() > 0.05:
                                return True
                        except ValueError:
                            if nd_chk.updated_at.isoformat() > exp_ts:
                                return True
                    return False

                def _passes_non_edge_scratch_guards(
                    nd_chk: CanvasNode,
                    _created_ids: set[str] = run_created_ids_del,
                    _gen_ids: set[str] = run_generated_ids_del,
                    _done_task_ids: set[str] = completed_task_nids_del,
                    _card_src_ids: set[str] = card_source_nids_del,
                ) -> bool:
                    # Guard 1: Created in this Run (via persistent `deps.changeset` or this batch)
                    if nd_chk.id not in _created_ids:
                        return False
                    # Guard 2: Zero paid generation (no `generate` changeset, no completed TaskItem, no vendor task)
                    if (
                        nd_chk.id in _gen_ids
                        or nd_chk.id in _done_task_ids
                        or _has_paid_generation_provenance(nd_chk)
                    ):
                        return False
                    # Guard 3: Not locked and not manually edited by user
                    if bool((nd_chk.config or {}).get("locked")) or _was_manually_edited_after_agent(
                        nd_chk
                    ):
                        return False
                    # Guard 4: Not uploaded, no imported asset_id, no external attachment / media URL
                    if _is_node_upload_sourced(nd_chk) or _has_non_scratch_media_or_asset(
                        dict(nd_chk.output or {})
                    ):
                        return False
                    # Guard 5: Not referenced by any active timeline or Character Card `source_node_ids`
                    if nd_chk.id in _card_src_ids:
                        return False
                    active_tl_refs = _collect_active_timeline_ref_ids(
                        all_nodes,
                        removed_node_ids=removed_node_ids,
                        exclude_node_id=nd_chk.id,
                    )
                    if nd_chk.id in active_tl_refs:
                        return False
                    return True

                # Pre-check writability and run fixed-point edge guard across this delete_nodes op
                writable_del_err_cache: dict[str, str | None] = {}
                writable_target_map_del: dict[str, CanvasNode] = {}
                for nd_w in resolved_del_nodes:
                    w_err_d = await _check_node_writable(nd_w, deps)
                    writable_del_err_cache[nd_w.id] = w_err_d
                    if w_err_d is None:
                        writable_target_map_del[nd_w.id] = nd_w
                        if is_group_node(nd_w) and delete_members:
                            for mid_w in list(dict(nd_w.config or {}).get("member_node_ids") or []):
                                mnd_w = by_id.get(mid_w)
                                if mnd_w is None or mnd_w.id in removed_node_ids:
                                    continue
                                if mnd_w.id not in writable_del_err_cache:
                                    writable_del_err_cache[mnd_w.id] = await _check_node_writable(
                                        mnd_w, deps
                                    )
                                if writable_del_err_cache[mnd_w.id] is None:
                                    writable_target_map_del[mnd_w.id] = mnd_w

                empty_target_ids_del: set[str] = set()
                scratch_cand_ids_del: set[str] = set()
                for w_nid, w_nd in writable_target_map_del.items():
                    if is_group_node(w_nd):
                        continue
                    if _node_has_content(w_nd):
                        if _passes_non_edge_scratch_guards(w_nd):
                            scratch_cand_ids_del.add(w_nid)
                    else:
                        empty_target_ids_del.add(w_nid)

                active_edges_del = [e for e in all_edges if e.id not in removed_edge_ids]
                changed_del_fp = True
                while changed_del_fp:
                    changed_del_fp = False
                    for g_nd in resolved_del_nodes:
                        if is_group_node(g_nd) and delete_members and g_nd.id in writable_target_map_del:
                            g_mids = [
                                str(mid_g)
                                for mid_g in list(dict(g_nd.config or {}).get("member_node_ids") or [])
                                if str(mid_g) in writable_target_map_del
                            ]
                            if any(
                                _node_has_content(writable_target_map_del[m_id])
                                and m_id not in scratch_cand_ids_del
                                for m_id in g_mids
                            ):
                                for m_id in g_mids:
                                    if m_id in scratch_cand_ids_del:
                                        scratch_cand_ids_del.discard(m_id)
                                        changed_del_fp = True
                                    if m_id in empty_target_ids_del:
                                        empty_target_ids_del.discard(m_id)
                                        changed_del_fp = True
                    allowed_nb_del = run_created_ids_del & (
                        empty_target_ids_del | scratch_cand_ids_del
                    )
                    for sc_id in list(scratch_cand_ids_del):
                        has_external_edge = False
                        for e_chk in active_edges_del:
                            if e_chk.source_node_id == sc_id:
                                other_id = e_chk.target_node_id
                            elif e_chk.target_node_id == sc_id:
                                other_id = e_chk.source_node_id
                            else:
                                continue
                            if other_id == sc_id or other_id in removed_node_ids:
                                continue
                            if other_id not in allowed_nb_del:
                                has_external_edge = True
                                break
                        if has_external_edge:
                            scratch_cand_ids_del.discard(sc_id)
                            changed_del_fp = True

                def _can_silently_delete_same_run_scratch(
                    nd_chk: CanvasNode,
                    _eligible_ids: set[str] = scratch_cand_ids_del,
                ) -> bool:
                    return nd_chk.id in _eligible_ids

                scratch_silent_count = 0
                for nd in resolved_del_nodes:
                    if nd.id in seen_del:
                        continue
                    err = writable_del_err_cache.get(nd.id)
                    if err:
                        results_lines.append(f"#{idx + 1} delete_nodes 拒绝: {err}")
                        continue
                    if is_group_node(nd):
                        seen_del.add(nd.id)
                        if delete_members:
                            grp_confirm_members: list[CanvasNode] = []
                            grp_empty_members: list[CanvasNode] = []
                            grp_scratch_members_cnt = 0
                            for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                                mnd = by_id.get(mid)
                                if mnd is None or mnd.id in seen_del or mnd.id in removed_node_ids:
                                    continue
                                merr = writable_del_err_cache.get(mnd.id)
                                if merr is None and mnd.id not in writable_del_err_cache:
                                    merr = await _check_node_writable(mnd, deps)
                                if merr:
                                    results_lines.append(f"#{idx + 1} 跳过成员删除: {merr}")
                                    continue
                                seen_del.add(mnd.id)
                                if _node_has_content(mnd):
                                    if _can_silently_delete_same_run_scratch(mnd):
                                        grp_empty_members.append(mnd)
                                        grp_scratch_members_cnt += 1
                                    else:
                                        grp_confirm_members.append(mnd)
                                else:
                                    grp_empty_members.append(mnd)
                            if grp_confirm_members:
                                # Keep outer group AND all its members intact until the user confirms!
                                confirm_nodes.append(nd)
                                confirm_nodes.extend(grp_confirm_members)
                                confirm_nodes.extend(grp_empty_members)
                            else:
                                immediate_nodes.append(nd)
                                immediate_nodes.extend(grp_empty_members)
                                scratch_silent_count += grp_scratch_members_cnt
                        else:
                            immediate_nodes.append(nd)
                    else:
                        seen_del.add(nd.id)
                        if _node_has_content(nd):
                            if _can_silently_delete_same_run_scratch(nd):
                                immediate_nodes.append(nd)
                                scratch_silent_count += 1
                            else:
                                confirm_nodes.append(nd)
                        else:
                            immediate_nodes.append(nd)

                immediate_node_ids = {n.id for n in immediate_nodes}
                affected_groups_del: set[str] = set()
                for nd in immediate_nodes:
                    attached_edges = [
                        e
                        for e in all_edges
                        if e.id not in removed_edge_ids
                        and (e.source_node_id == nd.id or e.target_node_id == nd.id)
                    ]
                    new_changeset_entries.append(
                        {
                            "kind": "delete_group" if is_group_node(nd) else "delete_node",
                            "node_id": nd.id,
                            "title": nd.title,
                            "before": _node_snapshot(nd),
                            "before_edges": [_edge_snapshot(e) for e in attached_edges],
                        }
                    )
                    for e in attached_edges:
                        removed_edge_ids.add(e.id)
                        upserted_edges.pop(e.id, None)
                        await _delete_or_expunge(db, e)
                    grp = _find_containing_group(nd.id, all_nodes, removed_node_ids)
                    if grp is not None and grp.id not in immediate_node_ids and grp.id not in removed_node_ids:
                        _record_group_before_once(grp)
                        gcfg = dict(grp.config or {})
                        gcfg["member_node_ids"] = [
                            m for m in list(gcfg.get("member_node_ids") or []) if m != nd.id
                        ]
                        grp.config = gcfg
                        flag_modified(grp, "config")
                        affected_groups_del.add(grp.id)
                    removed_node_ids.add(nd.id)
                    upserted_nodes.pop(nd.id, None)
                    if hasattr(deps.aliases, "unregister_node"):
                        deps.aliases.unregister_node(nd.id)
                    await _delete_or_expunge(db, nd)

                for gid in affected_groups_del:
                    grp = by_id.get(gid)
                    if grp is not None and grp.id not in removed_node_ids:
                        _recompute_group_bounds(grp, by_id, push_apart=False, removed_ids=removed_node_ids)
                        upserted_nodes[grp.id] = grp

                if immediate_nodes:
                    imm_label = (
                        "个本轮草稿/空节点" if scratch_silent_count > 0 else "个空节点/空分组"
                    )
                    results_lines.append(
                        f"#{idx + 1} 已直接删除 {len(immediate_nodes)} {imm_label}（支持一键撤销）"
                    )
                    summary_tags.append("清理本轮草稿" if scratch_silent_count > 0 else "删除空节点")

                if confirm_nodes:
                    req_id = generate_id("cfm")
                    titles = [c.title or c.node_type for c in confirm_nodes]
                    c_ids = [c.id for c in confirm_nodes]
                    joined_titles = "、".join(titles)
                    confirm_item = {
                        "run_id": deps.run_id,
                        "thread_id": deps.thread_id,
                        "request_id": req_id,
                        "kind": "delete_nodes",
                        "requester_user_id": deps.requester_user_id,
                        "node_ids": c_ids,
                        "titles": titles,
                        "message": f"Agent 请求删除 {len(confirm_nodes)} 个包含内容的节点：{joined_titles}",
                        "status": "pending",
                        "created_at": datetime.now(UTC).isoformat(),
                    }
                    new_confirmations.append(confirm_item)
                    results_lines.append(
                        f"#{idx + 1} 已向用户弹出删除确认卡片"
                        f"（{len(confirm_nodes)} 个有内容节点：{joined_titles}），用户点击确认后会自动删除。"
                        f"{HITL_PENDING_DELETE_GUARDRAIL}"
                    )
                    summary_tags.append("发起删除确认")

            elif op_name == "connect":
                src = _resolve_node(str(raw_op.get("source") or ""))
                dst = _resolve_node(str(raw_op.get("target") or ""))
                if src is None or dst is None or is_group_node(src) or is_group_node(dst):
                    missing_tok = (
                        str(raw_op.get("source") or "")
                        if (src is None or is_group_node(src))
                        else str(raw_op.get("target") or "")
                    )
                    hint = _format_missing_node_hint(
                        missing_tok, all_nodes, removed_node_ids, deps.aliases, want_group=False
                    )
                    results_lines.append(
                        f"#{idx + 1} connect 失败: 源或目标节点不存在或为分组{hint}"
                    )
                    continue
                if src.id == dst.id:
                    results_lines.append(f"#{idx + 1} connect 失败: 禁止节点自环连线")
                    continue

                has_slot_key = "slot" in raw_op
                slot_val, slot_err = normalize_edge_slot(raw_op.get("slot"))
                if slot_err:
                    results_lines.append(f"#{idx + 1} connect 失败: {slot_err}")
                    continue

                dup_edge = next(
                    (
                        e
                        for e in all_edges
                        if e.id not in removed_edge_ids
                        and e.source_node_id == src.id
                        and e.target_node_id == dst.id
                    ),
                    None,
                )
                if dup_edge is not None and not has_slot_key:
                    results_lines.append(f"#{idx + 1} 连线已存在，跳过重复连接")
                    continue

                _m_set_val = getattr(getattr(deps, "models", None), "settings", None)
                val_res = validate_agent_connection(
                    source=src,
                    target=dst,
                    all_nodes=all_nodes,
                    all_edges=all_edges,
                    requested_slot=slot_val,
                    exclude_edge_id=dup_edge.id if dup_edge is not None else None,
                    removed_node_ids=removed_node_ids,
                    removed_edge_ids=removed_edge_ids,
                    ark_enabled=(
                        bool(_m_set_val.volcengine_ark_api_key)
                        if _m_set_val is not None
                        else None
                    ),
                    dashscope_key_enabled=(
                        bool(_m_set_val.dashscope_api_key) if _m_set_val is not None else None
                    ),
                    kling_enabled=(
                        bool(
                            getattr(_m_set_val, "kling_api_key", "")
                            or (
                                getattr(_m_set_val, "kling_access_key", "")
                                and getattr(_m_set_val, "kling_secret_key", "")
                            )
                        )
                        if _m_set_val is not None
                        else None
                    ),
                    minimax_enabled=(
                        bool(getattr(_m_set_val, "minimax_api_key", ""))
                        if _m_set_val is not None
                        else None
                    ),
                    deepseek_enabled=(
                        bool(getattr(_m_set_val, "deepseek_api_key", ""))
                        if _m_set_val is not None
                        else None
                    ),
                )
                if not val_res.ok:
                    results_lines.append(f"#{idx + 1} connect 失败: {val_res.reason}")
                    continue

                # Replace any superseded unique-slot (`first_frame` / `last_frame`) edge cleanly
                for rep_eid in val_res.replace_edge_ids:
                    rep_edge = edge_by_id.get(rep_eid)
                    if rep_edge is None or rep_edge.id in removed_edge_ids:
                        continue
                    rep_slot, _ = normalize_edge_slot((rep_edge.edge_meta or {}).get("slot"))
                    rep_src = by_id.get(rep_edge.source_node_id)
                    new_changeset_entries.append(
                        {"kind": "delete_edge", "before": _edge_snapshot(rep_edge)}
                    )
                    removed_edge_ids.add(rep_edge.id)
                    upserted_edges.pop(rep_edge.id, None)
                    await _delete_or_expunge(db, rep_edge)
                    if rep_slot in ("first_frame", "last_frame") and rep_src is not None:
                        await _clear_stale_slot_frame_url_if_matching(rep_src, dst, rep_slot)

                # Auto-upgrade downstream model and/or merge params patch on multimodal input
                # (e.g. text -> Seed 2.1 Pro, audio 1.0 -> 1.5 + purpose="voice", or 0-ref -> 1-ref CosyVoice)
                params_patch = dict(getattr(val_res, "target_params_patch", None) or {})
                is_connecting_derived = dup_edge is not None and _is_derived_provenance_edge(
                    dup_edge
                )
                refreshed_conn_audio_m: str | None = None
                if (
                    not is_connecting_derived
                    and not val_res.upgrade_target_model
                    and dst.status == "idle"
                    and dst.node_type == "audio"
                    and (dst.config or {}).get("model_source") == "auto"
                    and dst.id not in (getattr(deps, "approval_user_locked_models", None) or {})
                ):
                    conn_in_sources: list[CanvasNode] = []
                    seen_conn_src_ids: set[str] = set()
                    for ce_in in all_edges:
                        if (
                            ce_in.id in removed_edge_ids
                            or (dup_edge is not None and ce_in.id == dup_edge.id)
                            or ce_in.target_node_id != dst.id
                            or ce_in.source_node_id in removed_node_ids
                            or _is_derived_provenance_edge(ce_in)
                        ):
                            continue
                        sn_in = by_id.get(ce_in.source_node_id)
                        if (
                            sn_in is not None
                            and not is_group_node(sn_in)
                            and sn_in.id not in seen_conn_src_ids
                        ):
                            seen_conn_src_ids.add(sn_in.id)
                            conn_in_sources.append(sn_in)
                    if src.id not in seen_conn_src_ids and not is_group_node(src):
                        seen_conn_src_ids.add(src.id)
                        conn_in_sources.append(src)
                    conn_img_cnt = sum(1 for sn in conn_in_sources if sn.node_type == "image")
                    conn_vid_cnt = sum(1 for sn in conn_in_sources if sn.node_type == "video")
                    conn_aud_cnt = sum(1 for sn in conn_in_sources if sn.node_type == "audio")
                    cand_d_cfg = dict(dst.config or {})
                    cand_d_params = dict(cand_d_cfg.get("params") or {})
                    for pk, pv in params_patch.items():
                        if pv is None:
                            cand_d_params.pop(pk, None)
                        else:
                            cand_d_params[pk] = pv
                    _m_set_cn = getattr(getattr(deps, "models", None), "settings", None)
                    _has_speech_cn = (
                        bool(
                            _m_set_cn.volcengine_speech_api_key
                            or (
                                _m_set_cn.volcengine_speech_app_id
                                and _m_set_cn.volcengine_speech_access_token
                            )
                        )
                        if _m_set_cn is not None
                        else None
                    )
                    _cards_conn = await _get_stage_c_character_cards()
                    _prompt_conn = str(cand_d_cfg.get("prompt") or "")
                    _cids_conn = _resolve_audio_op_character_ids(
                        {},
                        cand_d_params,
                        _prompt_conn,
                        _cards_conn,
                        multi_audio_batch=False,
                    )
                    cand_auto_m = resolve_audio_smart_default_with_cards(
                        media_tier=getattr(deps, "media_tier", "auto"),
                        user_text=deps.latest_user_text or deps.goal,
                        title=dst.title or "",
                        prompt=_prompt_conn,
                        params=cand_d_params,
                        upstream_image_ref_count=conn_img_cnt,
                        upstream_video_ref_count=conn_vid_cnt,
                        upstream_audio_ref_count=conn_aud_cnt,
                        has_multimodal_video_ref=(conn_vid_cnt > 0),
                        has_explicit_characters=bool(_cids_conn),
                        remaining_budget_cny=deps.cost.remaining_cny,
                        dashscope_enabled=(
                            bool(_m_set_cn.dashscope_api_key and _m_set_cn.dashscope_base_url)
                            if _m_set_cn is not None
                            else None
                        ),
                        dashscope_audio_enabled=(
                            bool(_m_set_cn.dashscope_api_key) if _m_set_cn is not None else None
                        ),
                        dashscope_key_enabled=bool(_m_set_cn and _m_set_cn.dashscope_api_key),
                        ark_enabled=(
                            bool(_m_set_cn.volcengine_ark_api_key)
                            if _m_set_cn is not None
                            else None
                        ),
                        speech_enabled=_has_speech_cn,
                        volcengine_icl_enabled=(
                            bool(
                                _has_speech_cn
                                and getattr(_m_set_cn, "volcengine_icl_speaker_id", None)
                            )
                            if _m_set_cn is not None
                            else None
                        ),
                        minimax_enabled=bool(
                            _m_set_cn and getattr(_m_set_cn, "minimax_api_key", "")
                        ),
                        kling_enabled=bool(
                            _m_set_cn
                            and (
                                getattr(_m_set_cn, "kling_api_key", "")
                                or (
                                    getattr(_m_set_cn, "kling_access_key", "")
                                    and getattr(_m_set_cn, "kling_secret_key", "")
                                )
                            )
                        ),
                        deepseek_enabled=(
                            bool(_m_set_cn.deepseek_api_key) if _m_set_cn is not None else None
                        ),
                        character_cards=_cards_conn,
                        explicit_character_ids=_cids_conn,
                    )
                    if cand_auto_m and cand_auto_m != cand_d_cfg.get("model"):
                        refreshed_conn_audio_m = cand_auto_m

                refreshed_conn_video_m: str | None = None
                if (
                    not is_connecting_derived
                    and not val_res.upgrade_target_model
                    and dst.status == "idle"
                    and dst.node_type == "video"
                    and (dst.config or {}).get("model_source") == "auto"
                    and dst.id not in (getattr(deps, "approval_user_locked_models", None) or {})
                ):
                    conn_v_edges: list[tuple[CanvasNode, str | None]] = []
                    seen_v_src_ids: set[str] = set()
                    for ce_v in all_edges:
                        if (
                            ce_v.id in removed_edge_ids
                            or (dup_edge is not None and ce_v.id == dup_edge.id)
                            or ce_v.target_node_id != dst.id
                            or ce_v.source_node_id in removed_node_ids
                            or _is_derived_provenance_edge(ce_v)
                        ):
                            continue
                        sn_v = by_id.get(ce_v.source_node_id)
                        if (
                            sn_v is not None
                            and not is_group_node(sn_v)
                            and sn_v.id not in seen_v_src_ids
                        ):
                            seen_v_src_ids.add(sn_v.id)
                            sl_v, _ = normalize_edge_slot((ce_v.edge_meta or {}).get("slot"))
                            conn_v_edges.append((sn_v, sl_v))
                    if src.id not in seen_v_src_ids and not is_group_node(src):
                        seen_v_src_ids.add(src.id)
                        conn_v_edges.append((src, val_res.resolved_slot))

                    v_ref_imgs = sum(
                        1
                        for sn_v, sl_v in conn_v_edges
                        if sn_v.node_type == "image" and sl_v not in ("first_frame", "last_frame")
                    )
                    v_frame_imgs = sum(
                        1
                        for sn_v, sl_v in conn_v_edges
                        if sn_v.node_type == "image" and sl_v in ("first_frame", "last_frame")
                    )
                    v_has_ff_e = any(sl_v == "first_frame" for _, sl_v in conn_v_edges)
                    v_has_lf_e = any(sl_v == "last_frame" for _, sl_v in conn_v_edges)
                    v_ref_vids = sum(
                        1
                        for sn_v, sl_v in conn_v_edges
                        if sn_v.node_type == "video" and sl_v not in ("first_frame", "last_frame")
                    )
                    v_ref_auds = sum(1 for sn_v, _ in conn_v_edges if sn_v.node_type == "audio")
                    v_has_mm = bool(
                        v_ref_vids > 0
                        or v_ref_auds > 0
                        or any(sl_v in ("audio_drive", "video_ref") for _, sl_v in conn_v_edges)
                    )
                    cand_v_cfg = dict(dst.config or {})
                    cand_v_params = dict(cand_v_cfg.get("params") or {})
                    for pk, pv in params_patch.items():
                        if pv is None:
                            cand_v_params.pop(pk, None)
                        else:
                            cand_v_params[pk] = pv
                    route_v_params = dict(cand_v_params)
                    if v_has_ff_e and not route_v_params.get("first_frame_url"):
                        route_v_params["first_frame_url"] = "__connected_frame__"
                    if v_has_lf_e and not route_v_params.get("last_frame_url"):
                        route_v_params["last_frame_url"] = "__connected_last_frame__"
                    _m_set_cv = getattr(getattr(deps, "models", None), "settings", None)
                    cand_vid_auto_m = resolve_smart_default_node_model(
                        "video",
                        media_tier=getattr(deps, "media_tier", "auto"),
                        user_text=deps.latest_user_text or deps.goal,
                        title=dst.title or "",
                        prompt=str(cand_v_cfg.get("prompt") or ""),
                        params=route_v_params,
                        upstream_image_ref_count=max(v_ref_imgs, v_frame_imgs),
                        upstream_video_ref_count=v_ref_vids,
                        upstream_audio_ref_count=v_ref_auds,
                        has_multimodal_video_ref=v_has_mm,
                        has_explicit_characters=bool(
                            getattr(deps, "explicit_character_ids", None)
                        ),
                        remaining_budget_cny=deps.cost.remaining_cny,
                        dashscope_enabled=(
                            bool(_m_set_cv.dashscope_api_key and _m_set_cv.dashscope_base_url)
                            if _m_set_cv is not None
                            else None
                        ),
                        dashscope_audio_enabled=(
                            bool(_m_set_cv.dashscope_api_key) if _m_set_cv is not None else None
                        ),
                        dashscope_key_enabled=bool(_m_set_cv and _m_set_cv.dashscope_api_key),
                        ark_enabled=(
                            bool(_m_set_cv.volcengine_ark_api_key)
                            if _m_set_cv is not None
                            else None
                        ),
                        minimax_enabled=bool(
                            _m_set_cv and getattr(_m_set_cv, "minimax_api_key", "")
                        ),
                        kling_enabled=bool(
                            _m_set_cv
                            and (
                                getattr(_m_set_cv, "kling_api_key", "")
                                or (
                                    getattr(_m_set_cv, "kling_access_key", "")
                                    and getattr(_m_set_cv, "kling_secret_key", "")
                                )
                            )
                        ),
                        deepseek_enabled=(
                            bool(getattr(_m_set_cv, "deepseek_api_key", ""))
                            if _m_set_cv is not None
                            else None
                        ),
                    )
                    if cand_vid_auto_m and cand_vid_auto_m != cand_v_cfg.get("model"):
                        refreshed_conn_video_m = cand_vid_auto_m

                eff_target_model_upgrade = (
                    val_res.upgrade_target_model
                    or refreshed_conn_audio_m
                    or refreshed_conn_video_m
                )
                if eff_target_model_upgrade or params_patch:
                    if await _check_node_writable(dst, deps) is None:
                        dst_before_up = _node_snapshot(dst)
                        dcfg_up = dict(dst.config or {})
                        prev_dst_model_low = str(dcfg_up.get("model") or "").strip().lower()
                        if eff_target_model_upgrade:
                            dcfg_up["model"] = eff_target_model_upgrade
                            dcfg_up["model_source"] = "auto"
                        d_params_up = dict(dcfg_up.get("params") or {})
                        if params_patch:
                            for pk, pv in params_patch.items():
                                if pv is None:
                                    d_params_up.pop(pk, None)
                                else:
                                    d_params_up[pk] = pv
                        if dst.node_type == "video" and eff_target_model_upgrade:
                            clamp_video_params_for_model(eff_target_model_upgrade, d_params_up)
                            if (
                                "wan2.2-s2v" in prev_dst_model_low
                                and "wan3.0-video" in eff_target_model_upgrade.lower()
                                and d_params_up.get("video_mode") == "reference"
                            ):
                                d_params_up.pop("first_frame_url", None)
                                d_params_up.pop("last_frame_url", None)
                                for ce_fix in all_edges:
                                    if (
                                        ce_fix.id not in removed_edge_ids
                                        and ce_fix.target_node_id == dst.id
                                        and not _is_derived_provenance_edge(ce_fix)
                                    ):
                                        em_fix = dict(ce_fix.edge_meta or {})
                                        sl_fix, _ = normalize_edge_slot(em_fix.get("slot"))
                                        if sl_fix == "first_frame":
                                            em_fix["slot"] = "reference"
                                            ce_fix.edge_meta = em_fix
                                            flag_modified(ce_fix, "edge_meta")
                                            upserted_edges[ce_fix.id] = ce_fix
                        if params_patch or (dst.node_type == "video" and eff_target_model_upgrade):
                            dcfg_up["params"] = d_params_up
                        dst.config = dcfg_up
                        flag_modified(dst, "config")
                        upserted_nodes[dst.id] = dst
                        _touch(dst.id)
                        new_changeset_entries.append(
                            {
                                "kind": "update_node",
                                "node_id": dst.id,
                                "title": dst.title,
                                "before": dst_before_up,
                            }
                        )

                notice_suffix = f"（{val_res.notice}）" if val_res.notice else ""

                if dup_edge is not None:
                    before_meta = copy.deepcopy(dict(dup_edge.edge_meta or {}))
                    prev_slot_dup, _ = normalize_edge_slot(before_meta.get("slot"))
                    updated_meta = dict(before_meta)
                    if slot_val:
                        updated_meta["slot"] = slot_val
                    else:
                        updated_meta.pop("slot", None)
                    dup_edge.edge_meta = updated_meta
                    flag_modified(dup_edge, "edge_meta")
                    upserted_edges[dup_edge.id] = dup_edge
                    _touch(src.id)
                    _touch(dst.id)
                    new_changeset_entries.append(
                        {
                            "kind": "update_edge",
                            "edge_id": dup_edge.id,
                            "before_edge_meta": before_meta,
                        }
                    )
                    if prev_slot_dup in ("first_frame", "last_frame") and slot_val != prev_slot_dup:
                        await _clear_stale_slot_frame_url_if_matching(src, dst, prev_slot_dup)
                    slot_note = f"（槽位已更新为 {slot_val}）" if slot_val else "（已清除槽位）"
                    src_al = deps.aliases.alias_of(src.id)
                    dst_al = deps.aliases.alias_of(dst.id)
                    results_lines.append(
                        f"#{idx + 1} 已更新连线 {src_al} -> {dst_al}{slot_note}{notice_suffix}"
                    )
                    summary_tags.append("更新连线槽位")
                    continue

                eff_slot = slot_val or val_res.resolved_slot
                edge_meta_new = {"slot": eff_slot} if eff_slot else {}
                edge = CanvasEdge(
                    id=generate_id("edg"),
                    canvas_id=deps.canvas_id,
                    source_node_id=src.id,
                    target_node_id=dst.id,
                    edge_meta=edge_meta_new,
                )
                db.add(edge)
                all_edges.append(edge)
                edge_by_id[edge.id] = edge
                upserted_edges[edge.id] = edge
                _touch(src.id)
                _touch(dst.id)
                new_changeset_entries.append({"kind": "create_edge", "edge_id": edge.id})

                # Anti-inversion guard: if `dst` is an Agent-created `idle` empty leaf node
                # that landed to the left of (or overlapping) its upstream sources because it was
                # created before `connect` ran, smoothly shift it to the right workflow column.
                reposition_note = ""
                if (
                    not is_group_node(dst)
                    and dst.execution_mode == "agent"
                    and dst.status == "idle"
                    and not _node_has_content(dst)
                    and dst.id not in explicitly_positioned_nids
                    and await _check_node_writable(dst, deps) is None
                    and not any(
                        e_out.id not in removed_edge_ids and e_out.source_node_id == dst.id
                        for e_out in all_edges
                    )
                ):
                    up_nodes_dst = [
                        by_id[e_in.source_node_id]
                        for e_in in all_edges
                        if e_in.id not in removed_edge_ids
                        and e_in.target_node_id == dst.id
                        and e_in.source_node_id in by_id
                        and e_in.source_node_id not in removed_node_ids
                        and not is_group_node(by_id[e_in.source_node_id])
                    ]
                    if up_nodes_dst:
                        dst_grp = _find_containing_group(dst.id, all_nodes, removed_node_ids)
                        dst_grp_mids = (
                            set(dict(dst_grp.config or {}).get("member_node_ids") or [])
                            if dst_grp is not None
                            else set()
                        )
                        align_ups = (
                            [u for u in up_nodes_dst if u.id in dst_grp_mids]
                            if dst_grp is not None
                            else up_nodes_dst
                        )
                        if align_ups:
                            dw, dh = get_node_dimensions(dst)
                            other_nodes_dst = [
                                n
                                for n in all_nodes
                                if n.id not in removed_node_ids and n.id != dst.id
                            ]
                            dst_grp_id_c = dst_grp.id if dst_grp is not None else None
                            desired_stage_x = compute_downstream_stage_x(
                                align_ups,
                                other_nodes_dst,
                                gap_x=_DAG_COL_GAP_X,
                                target_group_id=dst_grp_id_c,
                            )
                            up_min_y = min(u.position_y for u in align_ups)
                            up_max_b = max(
                                u.position_y + get_node_dimensions(u)[1] for u in align_ups
                            )
                            target_y = max(up_min_y, (up_min_y + up_max_b) / 2.0 - dh / 2.0)
                            if dst.position_x < desired_stage_x - 8.0 or (
                                dst.id in batch_created_nids
                                and len(align_ups) >= 2
                                and abs(dst.position_y - target_y) > 24.0
                            ):
                                hdr_obs_dst = _build_header_aware_obstacle_boxes(
                                    other_nodes_dst, target_group_id=dst_grp_id_c
                                )
                                nx_dst, ny_dst = _find_header_aware_pos(
                                    max(dst.position_x, desired_stage_x),
                                    target_y,
                                    other_nodes_dst,
                                    w=dw,
                                    h=dh,
                                    target_group_id=dst_grp_id_c,
                                    prefer_axis="column",
                                    precomputed_boxes=hdr_obs_dst,
                                )
                                if (nx_dst, ny_dst) != (dst.position_x, dst.position_y):
                                    if dst.id not in batch_created_nids and not any(
                                        cs.get("kind") == "move_node"
                                        and cs.get("node_id") == dst.id
                                        for cs in new_changeset_entries
                                    ):
                                        new_changeset_entries.append(
                                            {
                                                "kind": "move_node",
                                                "node_id": dst.id,
                                                "title": dst.title,
                                                "before": _node_snapshot(dst),
                                            }
                                        )
                                    dst.position_x, dst.position_y = nx_dst, ny_dst
                                    upserted_nodes[dst.id] = dst
                                    if dst_grp is not None:
                                        _sync_group_bounds(dst_grp, push_apart=True)
                                    reposition_note = f"（下游节点已自动右移对齐 @({int(nx_dst)},{int(ny_dst)})）"

                slot_suffix = f" [slot={eff_slot}]" if eff_slot else ""
                results_lines.append(
                    f"#{idx + 1} 已连接 {deps.aliases.alias_of(src.id)} -> "
                    f"{deps.aliases.alias_of(dst.id)}{slot_suffix}{notice_suffix}{reposition_note}"
                )
                summary_tags.append("连线")

            elif op_name == "disconnect":
                eid = str(raw_op.get("edge_id") or "").strip()
                target_edge: CanvasEdge | None = edge_by_id.get(eid) if eid else None
                if target_edge is None:
                    src = _resolve_node(str(raw_op.get("source") or ""))
                    dst = _resolve_node(str(raw_op.get("target") or ""))
                    if src and dst:
                        target_edge = next(
                            (
                                e
                                for e in all_edges
                                if e.id not in removed_edge_ids
                                and e.source_node_id == src.id
                                and e.target_node_id == dst.id
                            ),
                            None,
                        )
                if target_edge is None or target_edge.id in removed_edge_ids:
                    results_lines.append(f"#{idx + 1} disconnect 失败: 未找到对应连线")
                    continue
                prev_slot_disc, _ = normalize_edge_slot((target_edge.edge_meta or {}).get("slot"))
                src_disc = by_id.get(target_edge.source_node_id)
                dst_disc = by_id.get(target_edge.target_node_id)
                new_changeset_entries.append(
                    {"kind": "delete_edge", "before": _edge_snapshot(target_edge)}
                )
                removed_edge_ids.add(target_edge.id)
                upserted_edges.pop(target_edge.id, None)
                await _delete_or_expunge(db, target_edge)
                if (
                    prev_slot_disc in ("first_frame", "last_frame")
                    and src_disc is not None
                    and dst_disc is not None
                    and dst_disc.id not in removed_node_ids
                ):
                    await _clear_stale_slot_frame_url_if_matching(
                        src_disc, dst_disc, prev_slot_disc
                    )
                results_lines.append(f"#{idx + 1} 已断开连线")
                summary_tags.append("断线")

            elif op_name == "group":
                raw_members = _as_str_list(
                    raw_op.get("members") if "members" in raw_op else raw_op.get("targets")
                )
                regroup = bool(raw_op.get("regroup", False))
                already_grouped_map: dict[str, CanvasNode] = {}
                for nd in all_nodes:
                    if nd.id not in removed_node_ids and is_group_node(nd):
                        for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                            already_grouped_map[str(mid)] = nd

                member_nodes: list[CanvasNode] = []
                detached_old_groups: list[CanvasNode] = []
                old_grp_snaps: dict[str, dict[str, Any]] = {}
                for tok in raw_members:
                    nd = _resolve_node(tok)
                    if nd is None or is_group_node(nd):
                        continue
                    old_grp = already_grouped_map.get(nd.id)
                    if old_grp is not None:
                        if not regroup:
                            results_lines.append(
                                f"#{idx + 1} 跳过已在其他组内的节点「{nd.title}」（如需跨组重组，请传 regroup=true）"
                            )
                            continue
                        if await _check_node_writable(old_grp, deps) is not None:
                            results_lines.append(f"#{idx + 1} 跳过锁定组内的节点「{nd.title}」")
                            continue
                        if old_grp.id not in old_grp_snaps:
                            old_grp_snaps[old_grp.id] = _node_snapshot(old_grp)
                        og_cfg = dict(old_grp.config or {})
                        og_cfg["member_node_ids"] = [
                            m for m in list(og_cfg.get("member_node_ids") or []) if m != nd.id
                        ]
                        old_grp.config = og_cfg
                        flag_modified(old_grp, "config")
                        if old_grp not in detached_old_groups:
                            detached_old_groups.append(old_grp)
                    if nd not in member_nodes:
                        member_nodes.append(nd)

                if not member_nodes:
                    results_lines.append(
                        f"#{idx + 1} group 失败: 没有可编入新组的有效节点（分组不可嵌套）"
                    )
                    continue

                for old_g in detached_old_groups:
                    rem_mids = [
                        m
                        for m in list(dict(old_g.config or {}).get("member_node_ids") or [])
                        if m in by_id and m not in removed_node_ids
                    ]
                    if not rem_mids:
                        new_changeset_entries.append(
                            {
                                "kind": "delete_group",
                                "node_id": old_g.id,
                                "title": old_g.title,
                                "before": old_grp_snaps[old_g.id],
                            }
                        )
                        removed_node_ids.add(old_g.id)
                        upserted_nodes.pop(old_g.id, None)
                        if hasattr(deps.aliases, "unregister_node"):
                            deps.aliases.unregister_node(old_g.id)
                        await _delete_or_expunge(db, old_g)
                    else:
                        if old_g.id not in recorded_group_snapshots:
                            recorded_group_snapshots.add(old_g.id)
                            new_changeset_entries.append(
                                {
                                    "kind": "update_group",
                                    "node_id": old_g.id,
                                    "title": old_g.title,
                                    "before": old_grp_snaps[old_g.id],
                                }
                            )
                        _recompute_group_bounds(
                            old_g, by_id, push_apart=False, removed_ids=removed_node_ids
                        )
                        upserted_nodes[old_g.id] = old_g

                ref = str(raw_op.get("ref") or "").strip() or None
                g_title = str(raw_op.get("title") or "新建组").strip()[:120]
                g_color = str(raw_op.get("color") or "slate").strip().lower()
                if g_color not in VALID_GROUP_COLORS:
                    g_color = "slate"

                grp = CanvasNode(
                    id=generate_id("nod_grp"),
                    canvas_id=deps.canvas_id,
                    node_type="text",
                    title=g_title,
                    status="idle",
                    execution_mode="agent",
                    position_x=0.0,
                    position_y=0.0,
                    width=420.0,
                    height=320.0,
                    config={
                        "is_group": True,
                        "group_color": g_color,
                        "member_node_ids": [m.id for m in member_nodes],
                    },
                    output={},
                    summary="",
                    version=1,
                )
                db.add(grp)
                all_nodes.append(grp)
                by_id[grp.id] = grp
                batch_created_nids.add(grp.id)
                alias = deps.aliases.register_node(grp, ref=ref)
                pushed_from_grp = _recompute_group_bounds(
                    grp,
                    by_id,
                    push_apart=True,
                    removed_ids=removed_node_ids,
                    on_before_push=_record_pushed_entity_before_once,
                    is_new_group=True,
                )
                upserted_nodes[grp.id] = grp
                for pnd in pushed_from_grp:
                    upserted_nodes[pnd.id] = pnd
                _touch(grp.id)
                new_changeset_entries.append(
                    {"kind": "create_group", "node_id": grp.id, "title": g_title}
                )
                results_lines.append(
                    f"#{idx + 1} 已创建分组 {alias}「{g_title}」（含 {len(member_nodes)} 个节点）"
                )
                summary_tags.append("打组")

            elif op_name == "ungroup":
                grp = _resolve_node(str(raw_op.get("target") or ""))
                if grp is None or not is_group_node(grp):
                    hint = _format_missing_node_hint(
                        raw_op.get("target"),
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=True,
                    )
                    results_lines.append(f"#{idx + 1} ungroup 失败: 未找到目标分组{hint}")
                    continue
                err = await _check_node_writable(grp, deps)
                if err:
                    results_lines.append(f"#{idx + 1} ungroup 拒绝: {err}")
                    continue
                new_changeset_entries.append(
                    {
                        "kind": "delete_group",
                        "node_id": grp.id,
                        "title": grp.title,
                        "before": _node_snapshot(grp),
                    }
                )
                removed_node_ids.add(grp.id)
                upserted_nodes.pop(grp.id, None)
                if hasattr(deps.aliases, "unregister_node"):
                    deps.aliases.unregister_node(grp.id)
                await _delete_or_expunge(db, grp)
                results_lines.append(f"#{idx + 1} 已解组「{grp.title}」（成员节点已保留）")
                summary_tags.append("解组")

            elif op_name == "update_group":
                grp = _resolve_node(str(raw_op.get("target") or ""))
                if grp is None or not is_group_node(grp):
                    hint = _format_missing_node_hint(
                        raw_op.get("target"),
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=True,
                    )
                    results_lines.append(f"#{idx + 1} update_group 失败: 未找到目标分组{hint}")
                    continue
                err = await _check_node_writable(grp, deps)
                if err:
                    results_lines.append(f"#{idx + 1} update_group 拒绝: {err}")
                    continue
                grp_before_snap = _node_snapshot(grp)
                grp_before_title = grp.title
                gcfg = dict(grp.config or {})
                members = [
                    m for m in list(gcfg.get("member_node_ids") or []) if m not in removed_node_ids
                ]
                if raw_op.get("title") is not None:
                    grp.title = str(raw_op["title"]).strip()[:120]
                if raw_op.get("color") is not None and str(raw_op["color"]) in VALID_GROUP_COLORS:
                    gcfg["group_color"] = str(raw_op["color"])

                regroup_ug = bool(raw_op.get("regroup", False))
                other_grouped_map: dict[str, CanvasNode] = {}
                for nd in all_nodes:
                    if nd.id not in removed_node_ids and nd.id != grp.id and is_group_node(nd):
                        for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                            other_grouped_map[str(mid)] = nd

                skipped_grouped_titles: list[str] = []
                touched_old_groups: list[CanvasNode] = []
                old_grp_snaps_ug: dict[str, dict[str, Any]] = {}
                for tok in _as_str_list(raw_op.get("add_members")):
                    m = _resolve_node(tok)
                    if not m or is_group_node(m) or m.id in members:
                        continue
                    old_g = other_grouped_map.get(m.id)
                    if old_g is not None:
                        if not regroup_ug:
                            skipped_grouped_titles.append(f"{deps.aliases.alias_of(m.id)}「{m.title}」")
                            continue
                        if await _check_node_writable(old_g, deps) is not None:
                            skipped_grouped_titles.append(
                                f"{deps.aliases.alias_of(m.id)}「{m.title}」(原组锁定)"
                            )
                            continue
                        if old_g.id not in old_grp_snaps_ug:
                            old_grp_snaps_ug[old_g.id] = _node_snapshot(old_g)
                        og_cfg = dict(old_g.config or {})
                        og_cfg["member_node_ids"] = [
                            x for x in list(og_cfg.get("member_node_ids") or []) if x != m.id
                        ]
                        old_g.config = og_cfg
                        flag_modified(old_g, "config")
                        if old_g not in touched_old_groups:
                            touched_old_groups.append(old_g)
                    members.append(m.id)

                deleted_any_donor_group = False
                for og_nd in touched_old_groups:
                    if og_nd.id in removed_node_ids:
                        continue
                    rem_mids = [
                        x
                        for x in list(dict(og_nd.config or {}).get("member_node_ids") or [])
                        if x in by_id and x not in removed_node_ids
                    ]
                    if not rem_mids:
                        new_changeset_entries.append(
                            {
                                "kind": "delete_group",
                                "node_id": og_nd.id,
                                "title": og_nd.title,
                                "before": old_grp_snaps_ug[og_nd.id],
                            }
                        )
                        deleted_any_donor_group = True
                        removed_node_ids.add(og_nd.id)
                        upserted_nodes.pop(og_nd.id, None)
                        if hasattr(deps.aliases, "unregister_node"):
                            deps.aliases.unregister_node(og_nd.id)
                        await _delete_or_expunge(db, og_nd)
                    else:
                        if og_nd.id not in recorded_group_snapshots:
                            recorded_group_snapshots.add(og_nd.id)
                            new_changeset_entries.append(
                                {
                                    "kind": "update_group",
                                    "node_id": og_nd.id,
                                    "title": og_nd.title,
                                    "before": old_grp_snaps_ug[og_nd.id],
                                }
                            )
                        _recompute_group_bounds(
                            og_nd, by_id, push_apart=False, removed_ids=removed_node_ids
                        )
                        upserted_nodes[og_nd.id] = og_nd

                if grp.id not in recorded_group_snapshots or deleted_any_donor_group:
                    recorded_group_snapshots.add(grp.id)
                    new_changeset_entries.append(
                        {
                            "kind": "update_group",
                            "node_id": grp.id,
                            "title": grp_before_title,
                            "before": grp_before_snap,
                        }
                    )

                rm_ids = {
                    nid
                    for tok in _as_str_list(raw_op.get("remove_members"))
                    if (nid := deps.aliases.resolve(tok, preferred_ids=deps.selected_node_ids or None))
                }
                if rm_ids:
                    members = [m for m in members if m not in rm_ids]
                gcfg["member_node_ids"] = members
                grp.config = gcfg
                flag_modified(grp, "config")
                _sync_group_bounds(grp, push_apart=True)
                deps.aliases.register_node(grp)
                _touch(grp.id)
                skip_warn = (
                    f"；⚠️ 以下节点已在其他组内被跳过：{'、'.join(skipped_grouped_titles)}"
                    "（如需跨组移入，请传 regroup=true）"
                    if skipped_grouped_titles
                    else ""
                )
                results_lines.append(
                    f"#{idx + 1} 已更新分组「{grp.title}」（现含 {len(members)} 个节点）{skip_warn}"
                )
                summary_tags.append("更新分组")

            elif op_name == "auto_layout":
                raw_mode_val = raw_op.get("style") or raw_op.get("mode")
                mode = str(raw_mode_val or "flow").strip().lower()
                grp_tok = raw_op.get("group")
                raw_targets = _as_str_list(raw_op.get("targets"))
                target_nodes: list[CanvasNode] = []
                seen_lt: set[str] = set()
                origin_x, origin_y = 180.0, 180.0
                grp: CanvasNode | None = None

                if grp_tok:
                    grp = _resolve_node(str(grp_tok))
                    if grp and is_group_node(grp):
                        mids = list(dict(grp.config or {}).get("member_node_ids") or [])
                        for m in mids:
                            if (
                                m in by_id
                                and m not in removed_node_ids
                                and m not in seen_lt
                                and not is_group_node(by_id[m])
                            ):
                                seen_lt.add(m)
                                target_nodes.append(by_id[m])
                        origin_x = grp.position_x + GROUP_PAD_X
                        origin_y = grp.position_y + GROUP_PAD_TOP
                elif raw_targets:
                    target_grps_lt: list[CanvasNode] = []
                    for tok in raw_targets:
                        nd = _resolve_node(tok)
                        if nd is None:
                            continue
                        if is_group_node(nd):
                            if nd not in target_grps_lt:
                                target_grps_lt.append(nd)
                            for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                                mnd = by_id.get(str(mid))
                                if (
                                    mnd is not None
                                    and mnd.id not in removed_node_ids
                                    and not is_group_node(mnd)
                                    and mnd.id not in seen_lt
                                ):
                                    seen_lt.add(mnd.id)
                                    target_nodes.append(mnd)
                        elif nd.id not in seen_lt:
                            seen_lt.add(nd.id)
                            target_nodes.append(nd)
                    if len(target_grps_lt) == 1 and len(raw_targets) == 1:
                        grp = target_grps_lt[0]
                        origin_x = grp.position_x + GROUP_PAD_X
                        origin_y = grp.position_y + GROUP_PAD_TOP
                    elif target_nodes:
                        origin_x = min(n.position_x for n in target_nodes)
                        origin_y = min(n.position_y for n in target_nodes)
                else:
                    for n in all_nodes:
                        if (
                            n.id not in removed_node_ids
                            and not is_group_node(n)
                            and n.id not in seen_lt
                        ):
                            seen_lt.add(n.id)
                            target_nodes.append(n)
                    if target_nodes:
                        origin_x = min(n.position_x for n in target_nodes)
                        origin_y = min(n.position_y for n in target_nodes)

                movable: list[CanvasNode] = []
                for nd in target_nodes:
                    if await _check_node_writable(nd, deps) is None:
                        movable.append(nd)

                if not movable:
                    results_lines.append(f"#{idx + 1} auto_layout 跳过: 无可排版的未锁定节点")
                    continue

                m_set = {n.id for n in movable}
                existing_canvas_groups = [
                    g
                    for g in all_nodes
                    if g.id not in removed_node_ids
                    and is_group_node(g)
                    and (set(dict(g.config or {}).get("member_node_ids") or []) & m_set)
                ]
                affected_group_ids = {g.id for g in existing_canvas_groups}
                layout_obstacles: list[CanvasNode] = [
                    n
                    for n in all_nodes
                    if n.id not in removed_node_ids
                    and n.id not in m_set
                    and n.id not in affected_group_ids
                ]
                layout_grp_id = grp.id if (grp and is_group_node(grp)) else None

                # Default to `"scenes"` macro layout when whole-canvas `auto_layout` runs with existing groups!
                use_scenes_macro = mode == "scenes" or (
                    bool(existing_canvas_groups)
                    and layout_grp_id is None
                    and not raw_targets
                    and mode in ("flow", "dag", "scenes", "")
                )
                eff_mode_report = "scenes" if use_scenes_macro else mode

                before_positions = apply_auto_layout(
                    mode="scenes" if use_scenes_macro else mode,
                    movable=movable,
                    all_edges=all_edges,
                    removed_edge_ids=removed_edge_ids,
                    by_id=by_id,
                    origin_x=origin_x,
                    origin_y=origin_y,
                    layout_obstacles=layout_obstacles,
                    layout_grp_id=layout_grp_id,
                    groups_in_scope=existing_canvas_groups if use_scenes_macro else None,
                    on_before_group_mutate=_record_group_before_once,
                )
                for nd in movable:
                    upserted_nodes[nd.id] = nd
                    _touch(nd.id)

                for g in existing_canvas_groups:
                    _record_group_before_once(g)
                    pushed_lt = _recompute_group_bounds(
                        g,
                        by_id,
                        push_apart=not use_scenes_macro,
                        removed_ids=removed_node_ids,
                        on_before_push=_record_pushed_entity_before_once,
                    )
                    upserted_nodes[g.id] = g
                    for pnd in pushed_lt:
                        upserted_nodes[pnd.id] = pnd

                new_changeset_entries.append(
                    {"kind": "layout", "before_positions": before_positions}
                )
                results_lines.append(
                    f"#{idx + 1} 已按 {eff_mode_report} 模式排版 {len(movable)} 个节点"
                )
                summary_tags.append("自动排版")

            elif op_name == "set_active_version":
                target = _resolve_node(str(raw_op.get("target") or ""))
                ver_num = _safe_int(raw_op.get("version"), 1)
                if target is None or is_group_node(target):
                    hint = _format_missing_node_hint(
                        raw_op.get("target"),
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=False,
                    )
                    results_lines.append(
                        f"#{idx + 1} set_active_version 失败: 未找到目标节点{hint}"
                    )
                    continue
                err = await _check_node_writable(target, deps)
                if err:
                    results_lines.append(f"#{idx + 1} set_active_version 拒绝: {err}")
                    continue
                out = dict(target.output or {})
                versions = list(out.get("versions") or [])
                chosen = next(
                    (v for v in versions if _safe_int(v.get("version"), 0) == ver_num), None
                )
                if chosen is None:
                    results_lines.append(
                        f"#{idx + 1} set_active_version 失败: 节点无 v{ver_num} 版本"
                    )
                    continue
                before = copy.deepcopy(_node_snapshot(target))
                old_url = out.get("url")
                for k in VERSIONED_MEDIA_OUTPUT_KEYS:
                    if k in chosen:
                        out[k] = chosen[k]
                    else:
                        out.pop(k, None)
                out["active_version"] = ver_num
                out["error"] = None
                if out.get("url") != old_url:
                    out.pop("media_caption", None)
                    out.pop("media_caption_url", None)
                    out.pop("media_caption_source", None)
                cfg_sv = copy.deepcopy(dict(target.config or {}))
                cfg_dirty_sv = False
                if str(chosen.get("prompt") or "").strip():
                    cfg_sv["prompt"] = str(chosen["prompt"])
                    cfg_dirty_sv = True
                restored_tl_sv = _restore_version_timeline_snapshot(cfg_sv, chosen)
                if restored_tl_sv is not None:
                    cfg_sv = restored_tl_sv
                    cfg_dirty_sv = True
                if cfg_dirty_sv:
                    target.config = cfg_sv
                    flag_modified(target, "config")
                target.output = out
                target.version = ver_num
                target.status = "done"
                if target.node_type == "text" and chosen.get("text"):
                    target.summary = str(chosen["text"]).replace("\n", " ")[:110]
                elif chosen.get("prompt"):
                    target.summary = str(chosen["prompt"]).replace("\n", " ")[:110]
                flag_modified(target, "output")
                upserted_nodes[target.id] = target
                _touch(target.id)
                new_changeset_entries.append(
                    {
                        "kind": "set_version",
                        "node_id": target.id,
                        "title": target.title,
                        "before": before,
                    }
                )
                results_lines.append(f"#{idx + 1} 已将「{target.title}」切换至 v{ver_num}")
                summary_tags.append("切换版本")

            elif op_name == "split_version":
                target = _resolve_node(str(raw_op.get("target") or ""))
                ver_num = _safe_int(raw_op.get("version"), 1)
                if target is None or is_group_node(target):
                    hint = _format_missing_node_hint(
                        raw_op.get("target"),
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=False,
                    )
                    results_lines.append(f"#{idx + 1} split_version 失败: 未找到目标节点{hint}")
                    continue
                versions = list(dict(target.output or {}).get("versions") or [])
                chosen = next(
                    (v for v in versions if _safe_int(v.get("version"), 0) == ver_num), None
                )
                if chosen is None:
                    results_lines.append(f"#{idx + 1} split_version 失败: 未找到 v{ver_num}")
                    continue
                ref = str(raw_op.get("ref") or "").strip() or None
                placement_sv = str(raw_op.get("placement") or "right_of").strip().lower()
                sv_w, sv_h = get_node_dimensions(target)
                px, py = _compute_semantic_position(
                    placement=placement_sv,
                    anchor_node=target,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=[],
                    point_anchor=None,
                    viewport_rect=deps.viewport_rect,
                    node_w=sv_w,
                    node_h=sv_h,
                )
                sv_new_cfg = {
                    **copy.deepcopy(dict(target.config or {})),
                    "prompt": str(chosen.get("prompt") or ""),
                    "locked": False,
                }
                if isinstance(chosen.get("timeline_spec"), dict):
                    sv_new_cfg["timeline_spec"] = {
                        **copy.deepcopy(chosen["timeline_spec"]),
                        "revision": 1,
                    }
                else:
                    sv_new_cfg.pop("timeline_spec", None)
                sv_top_out = {
                    k: v for k, v in copy.deepcopy(chosen).items() if k != "timeline_spec"
                }
                new_nd = CanvasNode(
                    id=generate_id("nod"),
                    canvas_id=deps.canvas_id,
                    node_type=target.node_type,
                    title=str(raw_op.get("title") or f"{target.title} v{ver_num}")[:200],
                    status="done",
                    execution_mode="agent",
                    position_x=px,
                    position_y=py,
                    width=sv_w,
                    height=sv_h,
                    config=sv_new_cfg,
                    output={
                        **sv_top_out,
                        "active_version": 1,
                        "versions": [{**copy.deepcopy(chosen), "version": 1}],
                    },
                    summary=f"拆分自 {target.title} v{ver_num}",
                    version=1,
                )
                db.add(new_nd)
                all_nodes.append(new_nd)
                by_id[new_nd.id] = new_nd
                batch_created_nids.add(new_nd.id)
                _record_op_node(idx, new_nd.id)
                alias = deps.aliases.register_node(new_nd, ref=ref)
                upserted_nodes[new_nd.id] = new_nd
                _touch(new_nd.id)
                _auto_enroll_derived_node(target, new_nd, placement_sv)
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": new_nd.id, "title": new_nd.title}
                )
                results_lines.append(
                    f"#{idx + 1} 已将 v{ver_num} 拆分为独立节点 {alias}「{new_nd.title}」"
                )
                summary_tags.append("拆分版本")

            elif op_name in ("lock", "unlock"):
                want_lock = (op_name == "lock") and (raw_op.get("locked") is not False)
                raw_targets = _as_str_list(
                    raw_op.get("targets") if "targets" in raw_op else raw_op.get("target")
                )
                if not want_lock:
                    results_lines.append(
                        f"#{idx + 1} unlock 拒绝: 用户锁定的节点需由用户在节点右键菜单中手动解锁"
                        "（Agent 无权解锁，严禁在回复或 suggest_replies 中提议帮用户解锁，可改用新建派生节点方案）"
                    )
                    continue
                changed_n = 0
                for tok in raw_targets:
                    nd = _resolve_node(tok)
                    if nd is None or is_group_node(nd):
                        continue
                    err = await _check_node_writable(nd, deps)
                    if err:
                        results_lines.append(f"#{idx + 1} lock 跳过: {err}")
                        continue
                    before = _node_snapshot(nd)
                    cfg = dict(nd.config or {})
                    cfg["locked"] = True
                    nd.config = cfg
                    flag_modified(nd, "config")
                    upserted_nodes[nd.id] = nd
                    _touch(nd.id)
                    changed_n += 1
                    new_changeset_entries.append(
                        {"kind": "node_flag", "node_id": nd.id, "title": nd.title, "before": before}
                    )
                results_lines.append(f"#{idx + 1} 已锁定 {changed_n} 个节点")
                summary_tags.append("锁定")

            elif op_name == "pin":
                raw_targets = _as_str_list(
                    raw_op.get("targets") if "targets" in raw_op else raw_op.get("target")
                )
                pin_nodes: list[CanvasNode] = []
                for tok in raw_targets:
                    nd = _resolve_node(tok)
                    if nd is not None and not is_group_node(nd) and nd not in pin_nodes:
                        pin_nodes.append(nd)
                if not pin_nodes:
                    hint = _format_missing_node_hint(
                        raw_targets[0] if raw_targets else None,
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=False,
                    )
                    results_lines.append(f"#{idx + 1} pin 失败: 未找到目标节点{hint}")
                    continue

                raw_color_input = (
                    raw_op.get("pin_colors")
                    if "pin_colors" in raw_op
                    else (
                        raw_op.get("colors")
                        if "colors" in raw_op
                        else (
                            raw_op.get("pin_color")
                            if "pin_color" in raw_op
                            else raw_op.get("color")
                        )
                    )
                )
                clean_colors, invalid_colors = normalize_pin_colors(raw_color_input)
                if invalid_colors:
                    results_lines.append(
                        f"#{idx + 1} pin 失败: 不支持的图钉颜色 {invalid_colors}，"
                        f"合法颜色为: {', '.join(VALID_PIN_COLORS)}"
                    )
                    continue

                updated_pins = 0
                for target in pin_nodes:
                    err = await _check_node_writable(target, deps)
                    if err:
                        results_lines.append(f"#{idx + 1} pin 拒绝: {err}")
                        continue
                    before = _node_snapshot(target)
                    cfg = dict(target.config or {})
                    cfg["pin_colors"] = list(clean_colors)
                    cfg["pin_color"] = clean_colors[0] if clean_colors else None
                    target.config = cfg
                    flag_modified(target, "config")
                    upserted_nodes[target.id] = target
                    _record_op_node(idx, target.id)
                    _touch(target.id)
                    updated_pins += 1
                    new_changeset_entries.append(
                        {
                            "kind": "node_flag",
                            "node_id": target.id,
                            "title": target.title,
                            "before": before,
                        }
                    )
                if updated_pins:
                    label_c = ",".join(clean_colors) if clean_colors else "清空"
                    results_lines.append(
                        f"#{idx + 1} 已更新 {updated_pins} 个节点的图钉标记 ({label_c})"
                    )
                    summary_tags.append("图钉标记")

            elif op_name == "add_comment":
                comment_text = str(raw_op.get("text") or "").strip()
                if not comment_text:
                    results_lines.append(f"#{idx + 1} add_comment 失败: 批注内容不能为空")
                    continue
                target = (
                    _resolve_node(str(raw_op.get("target") or "")) if raw_op.get("target") else None
                )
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
                c_settings = dict(canvas.settings or {})
                comments = [
                    dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)
                ]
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
                canvas.settings = c_settings
                flag_modified(canvas, "settings")
                _enqueue_comments_sse(comments)
                new_changeset_entries.append({"kind": "comment", "comment_id": cid, "action": "add"})
                results_lines.append(f"#{idx + 1} 已添加画布批注 ({cid})")
                summary_tags.append("添加批注")

            elif op_name in ("resolve_comment", "reopen_comment"):
                cid = str(raw_op.get("comment_id") or "").strip()
                want_resolved = (
                    False
                    if op_name == "reopen_comment"
                    else bool(raw_op.get("resolved", True))
                )
                c_settings = dict(canvas.settings or {})
                comments = [
                    dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)
                ]
                found = False
                before_res = False
                for c in comments:
                    if c.get("id") == cid:
                        before_res = bool(c.get("resolved", False))
                        c["resolved"] = want_resolved
                        found = True
                        break
                if not found:
                    results_lines.append(f"#{idx + 1} {op_name} 失败: 未找到批注 {cid}")
                    continue
                c_settings["comments"] = comments
                canvas.settings = c_settings
                flag_modified(canvas, "settings")
                _enqueue_comments_sse(comments)
                new_changeset_entries.append(
                    {
                        "kind": "comment",
                        "comment_id": cid,
                        "action": "resolve" if want_resolved else "reopen",
                        "before_resolved": before_res,
                    }
                )
                if want_resolved:
                    results_lines.append(f"#{idx + 1} 已标记批注 {cid} 为已解决")
                    summary_tags.append("解决批注")
                else:
                    results_lines.append(f"#{idx + 1} 已重新打开批注 {cid}")
                    summary_tags.append("重开批注")

            elif op_name == "reply_comment":
                cid = str(raw_op.get("comment_id") or "").strip()
                reply_text = str(
                    raw_op.get("text") or raw_op.get("reply") or raw_op.get("content") or ""
                ).strip()
                if not cid or not reply_text:
                    results_lines.append(
                        f"#{idx + 1} reply_comment 失败: comment_id 与回复内容不能为空"
                    )
                    continue
                resolve_flag = bool(raw_op.get("resolve", False))
                c_settings = dict(canvas.settings or {})
                comments = [
                    copy.deepcopy(dict(c))
                    for c in list(c_settings.get("comments") or [])
                    if isinstance(c, dict)
                ]
                target_cmt: dict[str, Any] | None = None
                for c in comments:
                    if str(c.get("id") or "") == cid:
                        target_cmt = c
                        break
                if target_cmt is None:
                    results_lines.append(f"#{idx + 1} reply_comment 失败: 未找到批注 {cid}")
                    continue

                before_resolved = bool(target_cmt.get("resolved", False))
                reply_id = generate_id("rpl")
                replies = [
                    dict(r) for r in list(target_cmt.get("replies") or []) if isinstance(r, dict)
                ]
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
                canvas.settings = c_settings
                flag_modified(canvas, "settings")
                _enqueue_comments_sse(comments)
                new_changeset_entries.append(
                    {
                        "kind": "comment",
                        "action": "reply",
                        "comment_id": cid,
                        "reply_id": reply_id,
                        "before_resolved": before_resolved,
                    }
                )
                res_suffix = "（并已结单）" if resolve_flag else ""
                results_lines.append(f"#{idx + 1} 已回复批注 {cid}{res_suffix}")
                summary_tags.append("回复批注")

            elif op_name == "save_to_assets":
                await handle_save_to_assets(
                    idx=idx,
                    raw_op=raw_op,
                    deps=deps,
                    db=db,
                    canvas=canvas,
                    resolve_node=_resolve_node,
                    format_missing_hint=lambda tok: _format_missing_node_hint(
                        tok, all_nodes, removed_node_ids, deps.aliases, want_group=False
                    ),
                    results_lines=results_lines,
                    summary_tags=summary_tags,
                    new_changeset_entries=new_changeset_entries,
                    deferred_sse_events=deferred_sse_events,
                    stage_b_uploaded_keys=stage_b_uploaded_keys,
                )

            elif op_name == "update_asset":
                await handle_update_asset(
                    idx=idx,
                    raw_op=raw_op,
                    deps=deps,
                    db=db,
                    canvas=canvas,
                    results_lines=results_lines,
                    summary_tags=summary_tags,
                    new_changeset_entries=new_changeset_entries,
                    deferred_sse_events=deferred_sse_events,
                )

            elif op_name == "manage_asset_folder":
                await handle_manage_asset_folder(
                    idx=idx,
                    raw_op=raw_op,
                    deps=deps,
                    db=db,
                    canvas=canvas,
                    results_lines=results_lines,
                    summary_tags=summary_tags,
                    new_changeset_entries=new_changeset_entries,
                    deferred_sse_events=deferred_sse_events,
                )

            elif op_name == "delete_assets":
                await handle_delete_assets(
                    idx=idx,
                    raw_op=raw_op,
                    deps=deps,
                    db=db,
                    results_lines=results_lines,
                    summary_tags=summary_tags,
                    new_confirmations=new_confirmations,
                )

            elif op_name == "delete_character_card":
                await handle_delete_character_card(
                    idx=idx,
                    raw_op=raw_op,
                    deps=deps,
                    db=db,
                    canvas=canvas,
                    results_lines=results_lines,
                    summary_tags=summary_tags,
                    new_confirmations=new_confirmations,
                )

            elif op_name == "update_template":
                await handle_update_template(
                    idx=idx,
                    raw_op=raw_op,
                    deps=deps,
                    db=db,
                    results_lines=results_lines,
                    summary_tags=summary_tags,
                    new_changeset_entries=new_changeset_entries,
                    deferred_sse_events=deferred_sse_events,
                )

            elif op_name == "delete_templates":
                await handle_delete_templates(
                    idx=idx,
                    raw_op=raw_op,
                    deps=deps,
                    db=db,
                    results_lines=results_lines,
                    summary_tags=summary_tags,
                    new_confirmations=new_confirmations,
                )

            elif op_name == "save_template":
                from app.agents.character_cards import (
                    merge_character_cards,
                    resolve_character_card_live_urls,
                )
                from app.models.folder import CanvasFolder
                from app.services.library_ops import (
                    can_modify_template,
                    get_user_team_ids,
                    resolve_team_id_for_asset_write,
                )

                overwrite_tpl_id = str(
                    raw_op.get("overwrite_template_id") or raw_op.get("template_id") or ""
                ).strip()
                existing_tpl: WorkflowTemplate | None = None
                before_tpl_snap: dict[str, Any] | None = None
                if overwrite_tpl_id:
                    existing_tpl = await db.get(WorkflowTemplate, overwrite_tpl_id)
                    if existing_tpl is None:
                        results_lines.append(
                            f"#{idx + 1} save_template 失败: 未找到要覆写的模板 ({overwrite_tpl_id})"
                        )
                        continue
                    accessible_tids_tpl = (
                        await get_user_team_ids(db, deps.requester_user_id)
                        if deps.requester_user_id
                        else set()
                    )
                    if not can_modify_template(
                        existing_tpl,
                        deps.requester_user_id,
                        accessible_team_ids=accessible_tids_tpl,
                    ):
                        reason_ov = (
                            "系统预置模板不可覆写"
                            if existing_tpl.space_type == "public"
                            else "仅模板创建者本人可覆写"
                        )
                        results_lines.append(
                            f"#{idx + 1} save_template 拒绝: {reason_ov} ({overwrite_tpl_id})"
                        )
                        continue
                    before_tpl_snap = {
                        "id": existing_tpl.id,
                        "user_id": existing_tpl.user_id,
                        "space_type": existing_tpl.space_type,
                        "name": existing_tpl.name,
                        "description": existing_tpl.description,
                        "cover_url": existing_tpl.cover_url,
                        "graph_data": copy.deepcopy(dict(existing_tpl.graph_data or {})),
                    }

                raw_tpl_name = str(raw_op.get("name") or raw_op.get("title") or "").strip()[:120]
                tpl_name = raw_tpl_name or (existing_tpl.name if existing_tpl is not None else "")
                if not tpl_name:
                    results_lines.append(f"#{idx + 1} save_template 失败: 模板名称不能为空")
                    continue
                desc_key = next(
                    (
                        k
                        for k in ("description", "desc")
                        if k in raw_op and raw_op.get(k) is not None
                    ),
                    None,
                )
                if existing_tpl is not None and desc_key is None:
                    tpl_desc = existing_tpl.description
                else:
                    tpl_desc = str(raw_op.get(desc_key) if desc_key is not None else "").strip()[:500]

                if "tags" in raw_op:
                    tpl_tags = _normalize_template_tags(raw_op.get("tags"))
                elif existing_tpl is not None:
                    tpl_tags = _normalize_template_tags((existing_tpl.graph_data or {}).get("tags"))
                else:
                    tpl_tags = []

                space_key = next(
                    (
                        k
                        for k in ("space_type", "space")
                        if k in raw_op and raw_op.get(k) is not None
                    ),
                    None,
                )
                has_explicit_space = space_key is not None
                req_tpl_team_id = str(raw_op.get("team_id") or "").strip() or None
                eff_tpl_team_id: str | None = None
                if existing_tpl is not None and not has_explicit_space:
                    eff_space_type = existing_tpl.space_type
                    if eff_space_type == "team":
                        if req_tpl_team_id:
                            if deps.requester_user_id:
                                try:
                                    eff_tpl_team_id = await resolve_team_id_for_asset_write(
                                        db,
                                        deps.requester_user_id,
                                        req_tpl_team_id,
                                        fallback_canvas=canvas,
                                        raise_http=False,
                                    )
                                except ValueError as exc:
                                    results_lines.append(f"#{idx + 1} save_template 失败: {exc}")
                                    continue
                            else:
                                eff_tpl_team_id = req_tpl_team_id
                        else:
                            eff_tpl_team_id = (
                                str((existing_tpl.graph_data or {}).get("team_id") or "").strip()
                                or (canvas.team_id if canvas.space_type == "team" else None)
                            )
                else:
                    req_space = str(
                        raw_op.get(space_key) if space_key is not None else "personal"
                    ).strip().lower()
                    if req_space and req_space not in ("personal", "team"):
                        results_lines.append(
                            f"#{idx + 1} save_template 失败: "
                            f"不支持的 space_type '{req_space}'（仅支持 personal 或 team）"
                        )
                        continue
                    if req_space == "team":
                        if deps.requester_user_id:
                            try:
                                eff_tpl_team_id = await resolve_team_id_for_asset_write(
                                    db,
                                    deps.requester_user_id,
                                    req_tpl_team_id
                                    or (
                                        str(
                                            (existing_tpl.graph_data or {}).get("team_id") or ""
                                        ).strip()
                                        or None
                                        if existing_tpl is not None
                                        else None
                                    ),
                                    fallback_canvas=canvas,
                                    raise_http=False,
                                )
                            except ValueError as exc:
                                results_lines.append(f"#{idx + 1} save_template 失败: {exc}")
                                continue
                        elif canvas.space_type == "team" and canvas.team_id:
                            eff_tpl_team_id = canvas.team_id
                        else:
                            results_lines.append(
                                f"#{idx + 1} save_template 失败: 保存团队模板必须指定有效的所属团队"
                            )
                            continue
                        eff_space_type = "team"
                    else:
                        eff_space_type = "personal"

                raw_targets = _as_str_list(raw_op.get("targets"))
                if not raw_targets:
                    raw_targets = _as_str_list(raw_op.get("target") or raw_op.get("group"))
                if not raw_targets and len(deps.selected_node_ids) >= 2:
                    raw_targets = list(deps.selected_node_ids)

                collected_nodes: list[CanvasNode] = []
                collected_ids: set[str] = set()
                for tok in raw_targets:
                    nd = _resolve_node(tok)
                    if nd is None or nd.id in collected_ids:
                        continue
                    collected_ids.add(nd.id)
                    collected_nodes.append(nd)
                    if is_group_node(nd):
                        for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                            mnd = by_id.get(str(mid))
                            if mnd is not None and mnd.id not in removed_node_ids and mnd.id not in collected_ids:
                                collected_ids.add(mnd.id)
                                collected_nodes.append(mnd)

                if not collected_nodes:
                    # Fallback to whole canvas if no targets provided
                    for nd in all_nodes:
                        if nd.id not in removed_node_ids:
                            collected_ids.add(nd.id)
                            collected_nodes.append(nd)

                media_subset = [n for n in collected_nodes if not is_group_node(n)]
                if not media_subset:
                    results_lines.append(f"#{idx + 1} save_template 失败: 至少需要包含一个有效功能节点")
                    continue

                min_x = min(float(n.position_x) for n in collected_nodes)
                min_y = min(float(n.position_y) for n in collected_nodes)

                cover_url: str | None = None
                tpl_nodes_data: list[dict[str, Any]] = []
                combined_prompts: list[str] = []

                for nd in collected_nodes:
                    is_grp = is_group_node(nd)
                    ncfg = copy.deepcopy(dict(nd.config or {}))
                    nout = dict(nd.output or {})
                    if not is_grp and cover_url is None and nd.node_type in ("image", "video"):
                        raw_nd_u = str(nout.get("url") or "").strip()
                        cand_cover_urls = (
                            [str(nout.get("thumbnail_url") or "").strip(), raw_nd_u]
                            if nd.node_type == "image"
                            else [
                                str(nout.get("thumbnail_url") or "").strip(),
                                str(nout.get("last_frame_url") or "").strip(),
                            ]
                        )
                        for cand_u in cand_cover_urls:
                            if (
                                cand_u
                                and not _is_forbidden_active_media_url(cand_u)
                                and not _is_non_image_media_url(cand_u)
                                and (nd.node_type != "video" or cand_u != raw_nd_u)
                            ):
                                cover_url = cand_u
                                break

                    ncfg.pop("cloned_from_node_id", None)
                    ncfg["locked"] = False
                    if is_grp:
                        ncfg["member_node_ids"] = [
                            m for m in list(ncfg.get("member_node_ids") or []) if m in collected_ids
                        ]
                        nw, nh = get_node_dimensions(nd)
                        tpl_nodes_data.append(
                            {
                                "id": nd.id,
                                "node_type": "text",
                                "title": nd.title,
                                "dx": round(float(nd.position_x) - min_x, 1),
                                "dy": round(float(nd.position_y) - min_y, 1),
                                "width": nw,
                                "height": nh,
                                "is_group": True,
                                "config": ncfg,
                            }
                        )
                    else:
                        ncfg.pop("ark_asset_id", None)
                        if isinstance(ncfg.get("stacked_node_ids"), list):
                            ncfg["stacked_node_ids"] = [
                                str(x) for x in ncfg["stacked_node_ids"] if str(x) in collected_ids
                            ]
                        if isinstance(ncfg.get("playlist_clips"), list):
                            cleaned_tpl_clips: list[Any] = []
                            for clip in ncfg["playlist_clips"]:
                                if isinstance(clip, dict):
                                    clip_copy = dict(clip)
                                    if str(clip_copy.get("source_node_id") or "") not in collected_ids:
                                        clip_copy.pop("source_node_id", None)
                                    cleaned_tpl_clips.append(clip_copy)
                                else:
                                    cleaned_tpl_clips.append(clip)
                            ncfg["playlist_clips"] = cleaned_tpl_clips
                        nparams = scrub_cross_user_params(
                            dict(ncfg.get("params") or {}),
                            strip_personal_voice_clone_urls=(eff_space_type != "personal"),
                        )
                        for ek in EPHEMERAL_TEMPLATE_PARAM_KEYS:
                            nparams.pop(ek, None)
                        ncfg["params"] = nparams
                        prompt_s = str(ncfg.get("prompt") or "")
                        if prompt_s:
                            combined_prompts.append(prompt_s)

                        clean_out: dict[str, Any] = {}
                        if nd.node_type == "text" and str(nout.get("text") or "").strip():
                            txt_val = str(nout["text"])
                            clean_out["text"] = txt_val
                            clean_out["mime_type"] = str(nout.get("mime_type") or "text/markdown")
                            combined_prompts.append(txt_val)

                        nw, nh = get_node_dimensions(nd)
                        tpl_nodes_data.append(
                            {
                                "id": nd.id,
                                "node_type": nd.node_type,
                                "title": nd.title,
                                "dx": round(float(nd.position_x) - min_x, 1),
                                "dy": round(float(nd.position_y) - min_y, 1),
                                "width": nw,
                                "height": nh,
                                "prompt": prompt_s,
                                "model": ncfg.get("model"),
                                "params": nparams,
                                "config": ncfg,
                                **({"output": clean_out} if clean_out else {}),
                            }
                        )

                tpl_edges_data: list[dict[str, Any]] = []
                for e in all_edges:
                    if (
                        e.id not in removed_edge_ids
                        and e.source_node_id in collected_ids
                        and e.target_node_id in collected_ids
                    ):
                        tpl_edges_data.append(
                            {
                                "source": e.source_node_id,
                                "target": e.target_node_id,
                                "source_handle": e.source_handle,
                                "target_handle": e.target_handle,
                                "edge_meta": copy.deepcopy(dict(e.edge_meta or {})),
                            }
                        )

                # Snapshot referenced `@Character` cards into `graph_data["character_cards"]`
                folder_cards: list[dict[str, Any]] = []
                if canvas.folder_id:
                    fld = await db.get(CanvasFolder, canvas.folder_id)
                    if fld is not None:
                        folder_cards = list((fld.settings or {}).get("character_cards") or [])
                canvas_cards = list((canvas.settings or {}).get("character_cards") or [])
                all_avail_cards = merge_character_cards(folder_cards, canvas_cards)
                full_prompt_blob = "\n".join(combined_prompts)
                bundled_cards: list[dict[str, Any]] = []
                if all_avail_cards and full_prompt_blob:
                    matched = match_character_cards_in_prompt(full_prompt_blob, all_avail_cards)
                    matched_ids = {str(c.get("id") or "") for c in matched}
                    for card in all_avail_cards:
                        cname = str(card.get("name") or "").strip()
                        if str(card.get("id") or "") in matched_ids or (
                            cname and f"@{cname}" in full_prompt_blob
                        ):
                            card_copy = {
                                k: v
                                for k, v in copy.deepcopy(card).items()
                                if not str(k).startswith("_")
                            }
                            live_urls = await resolve_character_card_live_urls(
                                db, canvas.id, card_copy
                            )
                            if live_urls:
                                card_copy["reference_image_urls"] = live_urls
                                if not card_copy.get("avatar_url"):
                                    card_copy["avatar_url"] = live_urls[0]
                            card_copy["source_node_ids"] = []
                            if eff_space_type != "personal":
                                card_copy = scrub_cross_user_character_cards(
                                    [card_copy],
                                    strip_personal_voice_clone_urls=True,
                                )[0]
                            bundled_cards.append(card_copy)

                graph_data: dict[str, Any] = {
                    "nodes": tpl_nodes_data,
                    "edges": tpl_edges_data,
                    "source_canvas_id": deps.canvas_id,
                }
                if eff_space_type == "team" and eff_tpl_team_id:
                    graph_data["team_id"] = eff_tpl_team_id
                if tpl_tags:
                    graph_data["tags"] = tpl_tags
                if bundled_cards:
                    graph_data["character_cards"] = bundled_cards

                char_note = f"，打包角色卡 {len(bundled_cards)} 张" if bundled_cards else ""
                tag_note = f"，标签：{'、'.join(tpl_tags)}" if tpl_tags else ""
                if existing_tpl is not None and before_tpl_snap is not None:
                    existing_tpl.name = tpl_name
                    existing_tpl.description = tpl_desc
                    existing_tpl.space_type = eff_space_type
                    if cover_url is not None:
                        existing_tpl.cover_url = cover_url
                    existing_tpl.graph_data = graph_data
                    flag_modified(existing_tpl, "graph_data")
                    existing_tpl.updated_at = datetime.now(UTC)
                    new_changeset_entries.append(
                        {
                            "kind": "update_template",
                            "template_id": existing_tpl.id,
                            "before_template": before_tpl_snap,
                            "after_updated_at": (
                                existing_tpl.updated_at.isoformat()
                                if existing_tpl.updated_at
                                else ""
                            ),
                        }
                    )
                    _enqueue_library_event(
                        deferred_sse_events,
                        event_type="library.templates.updated",
                        deps=deps,
                        space_type=eff_space_type,
                        data={"action": "update", "template_id": existing_tpl.id},
                    )
                    results_lines.append(
                        f"#{idx + 1} 已覆写更新工作流模板「{tpl_name}」({existing_tpl.id}，"
                        f"节点 {len(media_subset)} 个、连线 {len(tpl_edges_data)} 条{char_note}{tag_note})"
                    )
                    summary_tags.append("更新模板")
                else:
                    new_tpl = WorkflowTemplate(
                        id=generate_id("tpl"),
                        user_id=deps.requester_user_id or canvas.user_id,
                        space_type=eff_space_type,
                        name=tpl_name,
                        description=tpl_desc,
                        cover_url=cover_url,
                        graph_data=graph_data,
                    )
                    db.add(new_tpl)
                    new_changeset_entries.append(
                        {
                            "kind": "save_template",
                            "template_id": new_tpl.id,
                            "name": tpl_name,
                        }
                    )
                    _enqueue_library_event(
                        deferred_sse_events,
                        event_type="library.templates.updated",
                        deps=deps,
                        space_type=eff_space_type,
                        data={"action": "create", "template_id": new_tpl.id},
                    )
                    results_lines.append(
                        f"#{idx + 1} 已保存工作流模板「{tpl_name}」({new_tpl.id}，"
                        f"节点 {len(media_subset)} 个、连线 {len(tpl_edges_data)} 条{char_note}{tag_note})"
                    )
                    summary_tags.append("保存模板")

            elif op_name == "apply_template":
                from app.agents.character_cards import (
                    MAX_CHARACTER_CARDS,
                    sanitize_character_cards,
                )
                from app.agents.context import score_search_relevance

                tpl_id = str(raw_op.get("template_id") or "").strip()
                tpl_query = str(raw_op.get("query") or "").strip()
                accessible_tids = await _get_stage_c_accessible_tids()
                tpl: WorkflowTemplate | None = None
                if tpl_id:
                    cand = await db.get(WorkflowTemplate, tpl_id)
                    if cand is not None and _is_template_authorized(
                        cand,
                        canvas=canvas,
                        requester_user_id=deps.requester_user_id,
                        accessible_team_ids=accessible_tids,
                    ):
                        tpl = cand
                if tpl is None and tpl_query:
                    req_uid_tpl = str(deps.requester_user_id or "").strip()
                    tpl_clauses: list[Any] = [WorkflowTemplate.space_type == "public"]
                    if req_uid_tpl:
                        tpl_clauses.append(WorkflowTemplate.user_id == req_uid_tpl)
                    elif canvas.user_id:
                        tpl_clauses.append(WorkflowTemplate.user_id == canvas.user_id)
                    eff_tids_tpl = set(accessible_tids or ())
                    if canvas.space_type == "team" and canvas.team_id:
                        eff_tids_tpl.add(str(canvas.team_id))
                    if eff_tids_tpl:
                        tid_strs = [str(tid) for tid in eff_tids_tpl if tid]
                        if is_pg:
                            tpl_clauses.append(
                                and_(
                                    WorkflowTemplate.space_type == "team",
                                    or_(
                                        WorkflowTemplate.graph_data.op("->>")("team_id").is_(None),
                                        WorkflowTemplate.graph_data.op("->>")("team_id").in_(
                                            tid_strs
                                        ),
                                    ),
                                )
                            )
                        else:
                            sq_team_sub = [
                                ~cast(WorkflowTemplate.graph_data, String).contains('"team_id"'),
                                cast(WorkflowTemplate.graph_data, String).contains('"team_id": null'),
                                cast(WorkflowTemplate.graph_data, String).contains('"team_id":null'),
                                *[
                                    cast(WorkflowTemplate.graph_data, String).contains(t_s)
                                    for t_s in tid_strs
                                ],
                            ]
                            tpl_clauses.append(
                                and_(WorkflowTemplate.space_type == "team", or_(*sq_team_sub))
                            )
                    elif canvas.space_type == "team" and not canvas.team_id and canvas.user_id:
                        tpl_clauses.append(
                            and_(
                                WorkflowTemplate.space_type == "team",
                                WorkflowTemplate.user_id == canvas.user_id,
                            )
                        )
                    candidates = list(
                        (
                            await db.scalars(
                                select(WorkflowTemplate)
                                .where(or_(*tpl_clauses))
                                .order_by(WorkflowTemplate.created_at.desc())
                                .limit(100)
                            )
                        ).all()
                    )
                    best_tpl_score = 0
                    for cand_t in candidates:
                        if not _is_template_authorized(
                            cand_t,
                            canvas=canvas,
                            requester_user_id=deps.requester_user_id,
                            accessible_team_ids=accessible_tids,
                        ):
                            continue
                        cand_gdata = (
                            dict(cand_t.graph_data or {})
                            if isinstance(cand_t.graph_data, dict)
                            else {}
                        )
                        tpl_node_prompts = " ".join(
                            f"{nd_i.get('title', '')} {nd_i.get('prompt', '')} "
                            + (
                                str((nd_i.get("config") or {}).get("prompt", ""))
                                if isinstance(nd_i.get("config"), dict)
                                else ""
                            )
                            for nd_i in list(cand_gdata.get("nodes") or [])
                            if isinstance(nd_i, dict)
                        )
                        tpl_blob = (
                            f"{cand_t.name or ''} {cand_t.description or ''} {tpl_node_prompts}"
                        )
                        rel_sc = score_search_relevance(
                            tpl_query, tpl_blob, title_text=cand_t.name or ""
                        )
                        if rel_sc > best_tpl_score:
                            best_tpl_score = rel_sc
                            tpl = cand_t
                if tpl is None:
                    results_lines.append(
                        f"#{idx + 1} apply_template 失败: 未找到匹配的可用工作流模板"
                    )
                    continue
                gdata = dict(tpl.graph_data or {})
                raw_tpl_nodes = [n for n in list(gdata.get("nodes") or []) if isinstance(n, dict)]
                tpl_bible_default_ratio = await _get_bible_default_ratio()
                span_boxes: list[tuple[float, float, float, float]] = []
                for stn in raw_tpl_nodes:
                    stcfg = dict(stn.get("config") or {})
                    s_is_grp = bool(stcfg.get("is_group") or stn.get("is_group"))
                    s_mod = (
                        str(stn.get("node_type") or stn.get("modality") or "text")
                        .strip()
                        .lower()
                    )
                    if s_mod not in VALID_MODALITIES:
                        s_mod = "text"
                    sdx = _safe_float(
                        stn.get("dx") if stn.get("dx") is not None else stn.get("position_x", 0.0),
                        0.0,
                    )
                    sdy = _safe_float(
                        stn.get("dy") if stn.get("dy") is not None else stn.get("position_y", 0.0),
                        0.0,
                    )
                    if s_is_grp:
                        sw = (
                            _safe_float(stn.get("width"), 420.0)
                            if stn.get("width") is not None
                            else 420.0
                        )
                        sh = (
                            _safe_float(stn.get("height"), 320.0)
                            if stn.get("height") is not None
                            else 320.0
                        )
                    else:
                        s_params = dict(stcfg.get("params") or {})
                        if isinstance(stn.get("params"), dict):
                            s_params.update(stn["params"])
                        s_out = stn.get("output") if isinstance(stn.get("output"), dict) else {}
                        s_text = str(stn.get("text") or s_out.get("text") or "")
                        sew, seh = _estimate_node_dimensions(
                            s_mod, s_params, s_text, default_ratio=tpl_bible_default_ratio
                        )
                        sw = (
                            _safe_float(stn.get("width"), sew)
                            if stn.get("width") is not None
                            else sew
                        )
                        sh = (
                            _safe_float(stn.get("height"), seh)
                            if stn.get("height") is not None
                            else seh
                        )
                    span_boxes.append((sdx, sdy, sw, sh))

                if span_boxes:
                    min_dx = min(b[0] for b in span_boxes)
                    min_dy = min(b[1] for b in span_boxes)
                    max_rx = max(b[0] + b[2] for b in span_boxes)
                    max_by = max(b[1] + b[3] for b in span_boxes)
                    tpl_span_w = max(DEFAULT_NODE_W, max_rx - min_dx)
                    tpl_span_h = max(DEFAULT_NODE_H, max_by - min_dy)
                else:
                    min_dx, min_dy = 0.0, 0.0
                    tpl_span_w, tpl_span_h = DEFAULT_NODE_W, DEFAULT_NODE_H

                ox, oy = _compute_semantic_position(
                    placement="in_view",
                    anchor_node=None,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=deps.selected_node_ids,
                    point_anchor=deps.point_anchor,
                    viewport_rect=deps.viewport_rect,
                    node_w=tpl_span_w,
                    node_h=tpl_span_h,
                )
                tpl_id_map: dict[str, CanvasNode] = {}
                tpl_groups: list[CanvasNode] = []
                created_nodes: list[CanvasNode] = []
                created_media_nodes: list[CanvasNode] = []
                created_alias_pairs: list[str] = []

                is_cross_user_or_team_tpl = bool(
                    tpl.space_type in ("team", "public")
                    or not deps.requester_user_id
                    or not tpl.user_id
                    or str(tpl.user_id) != str(deps.requester_user_id)
                )
                should_strip_tpl_personal_vc_urls = bool(
                    is_cross_user_or_team_tpl
                    or getattr(canvas, "space_type", "personal") != "personal"
                )

                for tn in raw_tpl_nodes:
                    tcfg = dict(tn.get("config") or {})
                    tcfg.pop("cloned_from_node_id", None)
                    if should_strip_tpl_personal_vc_urls:
                        tcfg.pop("ark_asset_id", None)
                    is_grp = bool(tcfg.get("is_group") or tn.get("is_group"))
                    mod = str(tn.get("node_type") or tn.get("modality") or "text").strip().lower()
                    if mod not in VALID_MODALITIES:
                        mod = "text"
                    badge = MODALITY_BADGES[mod]
                    if is_grp:
                        raw_gcolor = (
                            str(
                                tn.get("group_color")
                                if tn.get("group_color") is not None
                                else (tcfg.get("group_color") or "slate")
                            )
                            .strip()
                            .lower()
                        )
                        if raw_gcolor not in VALID_GROUP_COLORS:
                            raw_gcolor = "slate"
                        nd_cfg: dict[str, Any] = {
                            **tcfg,
                            "is_group": True,
                            "group_color": raw_gcolor,
                            "locked": False,
                        }
                    else:
                        merged_params = dict(tcfg.get("params") or {})
                        if isinstance(tn.get("params"), dict):
                            merged_params.update(tn["params"])
                        # Strip stale source-canvas ephemeral URLs & cross-user private bindings (`#21` / `[P0-8]`)
                        for ek in EPHEMERAL_TEMPLATE_PARAM_KEYS:
                            merged_params.pop(ek, None)
                        if should_strip_tpl_personal_vc_urls:
                            merged_params = scrub_cross_user_params(
                                merged_params,
                                strip_personal_voice_clone_urls=should_strip_tpl_personal_vc_urls,
                            )
                        prompt_val = (
                            str(tn["prompt"])
                            if tn.get("prompt") is not None
                            else str(tcfg.get("prompt") or "")
                        )
                        card_color_val = (
                            tn.get("card_color")
                            if tn.get("card_color") is not None
                            else tcfg.get("card_color")
                        )
                        model_val = (
                            tn.get("model") if tn.get("model") is not None else tcfg.get("model")
                        )
                        nd_cfg = {
                            **tcfg,
                            "prompt": prompt_val,
                            "params": merged_params,
                            "card_color": str(card_color_val) if card_color_val else None,
                            "locked": False,
                            "agent_name": tcfg.get("agent_name") or badge["name"],
                            "agent_color": tcfg.get("agent_color") or badge["color"],
                            "agent_role": tcfg.get("agent_role") or badge["role_label"],
                        }
                        if model_val is not None:
                            nd_cfg["model"] = str(model_val) or None

                    nd_out: dict[str, Any] = (
                        (
                            scrub_cross_user_output(dict(tn.get("output") or {}))
                            if should_strip_tpl_personal_vc_urls
                            else dict(tn.get("output") or {})
                        )
                        if not is_grp
                        else {}
                    )
                    if not is_grp:
                        for stale_out_k in (
                            "url",
                            "thumbnail_url",
                            "object_key",
                            "asset_id",
                            "first_frame_url",
                            "last_frame_url",
                            "spawned_subtitle_node_id",
                            "spawned_layer_node_ids",
                            "spawned_layer_edge_ids",
                            "spawned_audio_derived_node_ids",
                            "spawned_audio_derived_edge_ids",
                            "dubbed_video_url",
                            "dubbed_video_error",
                            "partial_stem_errors",
                            "versions",
                            "active_version",
                            "media_caption",
                            "media_caption_url",
                            "media_caption_source",
                        ):
                            nd_out.pop(stale_out_k, None)
                    top_url = str(tn.get("url") or "").strip()
                    top_text = str(tn.get("text") or "").strip()
                    if not is_grp:
                        if top_url and not str(nd_out.get("url") or "").strip():
                            from app.storage.base import _is_public_http_url

                            top_url_allowed = False
                            if is_internal_storage_url(top_url, deps.storage):
                                top_key = extract_storage_object_key(top_url, storage=deps.storage)
                                if top_key:
                                    top_url_allowed = await is_storage_object_key_authorized(
                                        top_key,
                                        db=db,
                                        requester_user_id=deps.requester_user_id,
                                        canvas_id=deps.canvas_id,
                                        allow_unauthenticated_same_canvas=(
                                            deps.requester_user_id is None
                                        ),
                                    )
                            elif _is_public_http_url(top_url):
                                top_url_allowed = True
                            if top_url_allowed:
                                nd_out["url"] = top_url
                                raw_top_thumb = str(tn.get("thumbnail_url") or "").strip()
                                thumb_ok = False
                                if raw_top_thumb:
                                    if is_internal_storage_url(raw_top_thumb, deps.storage):
                                        tk = extract_storage_object_key(
                                            raw_top_thumb, storage=deps.storage
                                        )
                                        if tk:
                                            thumb_ok = await is_storage_object_key_authorized(
                                                tk,
                                                db=db,
                                                requester_user_id=deps.requester_user_id,
                                                canvas_id=deps.canvas_id,
                                                allow_unauthenticated_same_canvas=(
                                                    deps.requester_user_id is None
                                                ),
                                            )
                                    elif _is_public_http_url(raw_top_thumb):
                                        thumb_ok = True
                                nd_out.setdefault(
                                    "thumbnail_url", raw_top_thumb if thumb_ok else top_url
                                )
                        if top_text and not str(nd_out.get("text") or "").strip():
                            nd_out["text"] = top_text
                            if mod == "text":
                                nd_out.setdefault("mime_type", "text/markdown")
                    has_seed_output = bool(
                        not is_grp
                        and (
                            str(nd_out.get("url") or "").strip()
                            or str(nd_out.get("text") or "").strip()
                        )
                    )
                    if has_seed_output and not nd_out.get("versions"):
                        ver_entry: dict[str, Any] = {
                            "version": 1,
                            "prompt": str(nd_cfg.get("prompt") or tn.get("title") or mod),
                            "created_at": datetime.now(UTC).isoformat(),
                        }
                        if nd_out.get("url"):
                            ver_entry["url"] = nd_out["url"]
                        if nd_out.get("text"):
                            ver_entry["text"] = nd_out["text"]
                        nd_out["active_version"] = 1
                        nd_out["versions"] = [ver_entry]
                    nd_status = "done" if has_seed_output else "idle"
                    nd_summary = str(tn.get("summary") or "")
                    if not is_grp and not nd_summary and has_seed_output:
                        if nd_out.get("text"):
                            nd_summary = str(nd_out["text"]).replace("\n", " ")[:110]
                        elif nd_cfg.get("prompt"):
                            nd_summary = str(nd_cfg["prompt"]).replace("\n", " ")[:110]

                    dx_raw = (
                        tn.get("dx") if tn.get("dx") is not None else tn.get("position_x", 0.0)
                    )
                    dy_raw = (
                        tn.get("dy") if tn.get("dy") is not None else tn.get("position_y", 0.0)
                    )
                    if is_grp:
                        nd_w = (
                            _safe_float(tn.get("width"), 420.0)
                            if tn.get("width") is not None
                            else 420.0
                        )
                        nd_h = (
                            _safe_float(tn.get("height"), 320.0)
                            if tn.get("height") is not None
                            else 320.0
                        )
                    else:
                        est_w, est_h = _estimate_node_dimensions(
                            mod,
                            nd_cfg.get("params") if isinstance(nd_cfg.get("params"), dict) else None,
                            str(nd_out.get("text") or ""),
                            default_ratio=tpl_bible_default_ratio,
                        )
                        nd_w = (
                            _safe_float(tn.get("width"), est_w)
                            if tn.get("width") is not None
                            else est_w
                        )
                        nd_h = (
                            _safe_float(tn.get("height"), est_h)
                            if tn.get("height") is not None
                            else est_h
                        )
                    nd = CanvasNode(
                        id=generate_id("nod_grp" if is_grp else "nod"),
                        canvas_id=deps.canvas_id,
                        node_type=mod,
                        title=str(tn.get("title") or ("新建组" if is_grp else mod)),
                        status=nd_status,
                        execution_mode="agent",
                        position_x=round(ox + (_safe_float(dx_raw, 0.0) - min_dx), 1),
                        position_y=round(oy + (_safe_float(dy_raw, 0.0) - min_dy), 1),
                        width=nd_w,
                        height=nd_h,
                        config=nd_cfg,
                        output=nd_out,
                        summary=nd_summary,
                        version=1,
                    )
                    db.add(nd)
                    all_nodes.append(nd)
                    by_id[nd.id] = nd
                    batch_created_nids.add(nd.id)
                    al = deps.aliases.register_node(nd)
                    upserted_nodes[nd.id] = nd
                    _touch(nd.id)
                    created_nodes.append(nd)
                    if is_grp:
                        tpl_groups.append(nd)
                    else:
                        created_media_nodes.append(nd)
                        created_alias_pairs.append(f"{al} ->「{nd.title}」")
                    old_id = str(tn.get("key") or tn.get("id") or "")
                    if old_id:
                        tpl_id_map[old_id] = nd
                    new_changeset_entries.append(
                        {
                            "kind": "create_group" if is_grp else "create_node",
                            "node_id": nd.id,
                            "title": nd.title,
                        }
                    )

                if created_nodes:
                    from app.services.timeline_spec import remap_timeline_node_ids

                    tpl_str_id_map = {
                        str(old_k): mapped_nd.id for old_k, mapped_nd in tpl_id_map.items()
                    }
                    for c_nd in created_nodes:
                        c_cfg = dict(c_nd.config or {})
                        cfg_mutated = False
                        if isinstance(c_cfg.get("timeline_spec"), dict):
                            c_cfg["timeline_spec"] = remap_timeline_node_ids(
                                c_cfg["timeline_spec"], tpl_str_id_map
                            )
                            cfg_mutated = True
                        if isinstance(c_cfg.get("stacked_node_ids"), list):
                            c_cfg["stacked_node_ids"] = [
                                tpl_str_id_map[str(x)]
                                for x in c_cfg["stacked_node_ids"]
                                if str(x) in tpl_str_id_map
                            ]
                            cfg_mutated = True
                        if isinstance(c_cfg.get("playlist_clips"), list):
                            remapped_tpl_clips: list[Any] = []
                            for clip in c_cfg["playlist_clips"]:
                                if isinstance(clip, dict):
                                    clip_copy = dict(clip)
                                    raw_clip_snid = str(
                                        clip_copy.get("source_node_id") or ""
                                    ).strip()
                                    if raw_clip_snid and raw_clip_snid in tpl_str_id_map:
                                        clip_copy["source_node_id"] = tpl_str_id_map[
                                            raw_clip_snid
                                        ]
                                    else:
                                        clip_copy.pop("source_node_id", None)
                                    remapped_tpl_clips.append(clip_copy)
                                else:
                                    remapped_tpl_clips.append(clip)
                            c_cfg["playlist_clips"] = remapped_tpl_clips
                            cfg_mutated = True
                        if cfg_mutated:
                            c_nd.config = c_cfg
                            flag_modified(c_nd, "config")

                for grp_nd in tpl_groups:
                    gcfg = dict(grp_nd.config or {})
                    old_mids = list(gcfg.get("member_node_ids") or [])
                    gcfg["member_node_ids"] = [
                        tpl_id_map[m].id for m in old_mids if m in tpl_id_map
                    ]
                    grp_nd.config = gcfg
                    flag_modified(grp_nd, "config")
                    pushed_tpl = _recompute_group_bounds(
                        grp_nd,
                        by_id,
                        push_apart=True,
                        removed_ids=removed_node_ids,
                        on_before_push=_record_pushed_entity_before_once,
                        is_new_group=True,
                    )
                    for pnd in pushed_tpl:
                        upserted_nodes[pnd.id] = pnd

                raw_grp_title = (
                    str(gdata.get("group_title") or tpl.name or "新建组").strip()[:120]
                    if gdata.get("wrap_group") is not False
                    else ""
                )
                wrap_grp: CanvasNode | None = None
                if raw_grp_title and not tpl_groups and created_media_nodes:
                    g_color = str(gdata.get("group_color") or "slate").strip().lower()
                    if g_color not in VALID_GROUP_COLORS:
                        g_color = "slate"
                    wrap_grp = CanvasNode(
                        id=generate_id("nod_grp"),
                        canvas_id=deps.canvas_id,
                        node_type="text",
                        title=raw_grp_title,
                        status="idle",
                        execution_mode="agent",
                        position_x=0.0,
                        position_y=0.0,
                        width=420.0,
                        height=320.0,
                        config={
                            "is_group": True,
                            "group_color": g_color,
                            "member_node_ids": [m.id for m in created_media_nodes],
                        },
                        output={},
                        summary="",
                        version=1,
                    )
                    db.add(wrap_grp)
                    all_nodes.append(wrap_grp)
                    by_id[wrap_grp.id] = wrap_grp
                    batch_created_nids.add(wrap_grp.id)
                    w_al = deps.aliases.register_node(wrap_grp)
                    pushed_w = _recompute_group_bounds(
                        wrap_grp,
                        by_id,
                        push_apart=True,
                        removed_ids=removed_node_ids,
                        on_before_push=_record_pushed_entity_before_once,
                        is_new_group=True,
                    )
                    upserted_nodes[wrap_grp.id] = wrap_grp
                    for pnd in pushed_w:
                        upserted_nodes[pnd.id] = pnd
                    _touch(wrap_grp.id)
                    created_alias_pairs.insert(0, f"{w_al} ->「{wrap_grp.title}」(分组)")
                    new_changeset_entries.append(
                        {"kind": "create_group", "node_id": wrap_grp.id, "title": wrap_grp.title}
                    )

                for te in list(gdata.get("edges") or []):
                    if not isinstance(te, dict):
                        continue
                    s_nd = tpl_id_map.get(str(te.get("source") or te.get("source_node_id") or ""))
                    d_nd = tpl_id_map.get(str(te.get("target") or te.get("target_node_id") or ""))
                    if s_nd and d_nd and s_nd.id != d_nd.id:
                        te_meta = dict(te.get("edge_meta") or {})
                        raw_te_slot = te.get("slot") or te_meta.get("slot")
                        norm_te_slot, _ = normalize_edge_slot(raw_te_slot)
                        if norm_te_slot:
                            te_meta["slot"] = norm_te_slot
                        ed = CanvasEdge(
                            id=generate_id("edg"),
                            canvas_id=deps.canvas_id,
                            source_node_id=s_nd.id,
                            target_node_id=d_nd.id,
                            edge_meta=te_meta,
                        )
                        db.add(ed)
                        all_edges.append(ed)
                        edge_by_id[ed.id] = ed
                        upserted_edges[ed.id] = ed
                        new_changeset_entries.append({"kind": "create_edge", "edge_id": ed.id})

                # Merge bundled `@Character` cards if missing on current canvas (`#21`)
                raw_bundled_cards = list(gdata.get("character_cards") or [])
                merged_bundled_count = 0
                skipped_bundled_cap = 0
                if raw_bundled_cards:
                    from app.api.deps import has_canvas_access

                    c_settings = dict(canvas.settings or {})
                    cur_cards = [
                        copy.deepcopy(dict(c))
                        for c in list(c_settings.get("character_cards") or [])
                        if isinstance(c, dict)
                    ]
                    existing_names = {
                        re.sub(r"\s+", " ", str(c.get("name") or "").strip())
                        .lstrip("@")
                        .strip()[:48]
                        .lower()
                        for c in cur_cards
                    }
                    strip_foreign_ark = bool(
                        not deps.requester_user_id
                        or not tpl.user_id
                        or str(tpl.user_id) != str(deps.requester_user_id)
                    )
                    auth_tpl_src_cid: str | None = None
                    src_cid_tpl = str(gdata.get("source_canvas_id") or "").strip() or None
                    if src_cid_tpl and src_cid_tpl != deps.canvas_id and deps.requester_user_id:
                        src_cvs_tpl = await db.get(Canvas, src_cid_tpl)
                        if src_cvs_tpl is not None and await has_canvas_access(
                            db, src_cvs_tpl, deps.requester_user_id
                        ):
                            auth_tpl_src_cid = src_cid_tpl

                    async def _authorize_bundled_card_url(
                        cand_u: str,
                        _src_cid: str | None = auth_tpl_src_cid,
                    ) -> bool:
                        if not cand_u or _is_non_image_media_url(cand_u):
                            return False
                        ok_u, _ = await _authorize_media_url(
                            cand_u,
                            deps=deps,
                            db=db,
                            allow_unauthenticated_same_canvas=(deps.requester_user_id is None),
                        )
                        if ok_u:
                            return True
                        if _src_cid:
                            ok_src, _ = await _authorize_media_url(
                                cand_u,
                                deps=deps,
                                db=db,
                                allow_unauthenticated_same_canvas=False,
                                canvas_id_override=_src_cid,
                            )
                            return ok_src
                        return False

                    cards_to_add: list[dict[str, Any]] = []
                    for bc in raw_bundled_cards:
                        if not isinstance(bc, dict):
                            continue
                        bname = (
                            re.sub(r"\s+", " ", str(bc.get("name") or "").strip())
                            .lstrip("@")
                            .strip()[:48]
                        )
                        if bname and bname.lower() not in existing_names:
                            bc_copy = {
                                k: v
                                for k, v in copy.deepcopy(bc).items()
                                if not str(k).startswith("_")
                            }
                            bc_copy["id"] = generate_id("chr")
                            bc_copy["updated_at"] = datetime.now(UTC).isoformat()
                            bc_copy["source_node_ids"] = []
                            if strip_foreign_ark or should_strip_tpl_personal_vc_urls:
                                bc_copy = scrub_cross_user_character_cards(
                                    [bc_copy],
                                    strip_personal_voice_clone_urls=should_strip_tpl_personal_vc_urls,
                                )[0]
                            valid_refs: list[str] = []
                            for ru in _as_str_list(bc_copy.get("reference_image_urls")):
                                clean_ru = ru.strip()
                                if (
                                    clean_ru
                                    and clean_ru not in valid_refs
                                    and await _authorize_bundled_card_url(clean_ru)
                                ):
                                    valid_refs.append(clean_ru)
                            bc_copy["reference_image_urls"] = valid_refs
                            raw_av = str(bc_copy.get("avatar_url") or "").strip()
                            valid_av = (
                                raw_av
                                if (raw_av and await _authorize_bundled_card_url(raw_av))
                                else None
                            )
                            bc_copy["avatar_url"] = valid_av or (
                                valid_refs[0] if valid_refs else None
                            )
                            raw_vref_bc = str(bc_copy.get("voice_reference_audio_url") or "").strip()
                            if raw_vref_bc:
                                ok_vref, _ = await _authorize_media_url(
                                    raw_vref_bc,
                                    deps=deps,
                                    db=db,
                                    allow_unauthenticated_same_canvas=(deps.requester_user_id is None),
                                )
                                if not ok_vref and auth_tpl_src_cid:
                                    ok_vref, _ = await _authorize_media_url(
                                        raw_vref_bc,
                                        deps=deps,
                                        db=db,
                                        allow_unauthenticated_same_canvas=False,
                                        canvas_id_override=auth_tpl_src_cid,
                                    )
                                if not ok_vref:
                                    bc_copy.pop("voice_reference_audio_url", None)
                            strip_dangling_voice_clone_model_spec(bc_copy)
                            bc_copy["updated_at"] = datetime.now(UTC).isoformat()
                            cards_to_add.append(bc_copy)
                            existing_names.add(bname.lower())

                    remaining_cap = max(0, MAX_CHARACTER_CARDS - len(cur_cards))
                    if len(cards_to_add) > remaining_cap:
                        skipped_bundled_cap = len(cards_to_add) - remaining_cap
                        cards_to_add = cards_to_add[:remaining_cap]

                    if cards_to_add:
                        prev_snap = copy.deepcopy(cur_cards)
                        sanitized_tpl_cards = sanitize_character_cards(
                            [*cur_cards, *cards_to_add], max_items=MAX_CHARACTER_CARDS
                        )
                        c_settings["character_cards"] = sanitized_tpl_cards
                        canvas.settings = c_settings
                        flag_modified(canvas, "settings")
                        merged_bundled_count = len(cards_to_add)
                        touched_character_cards = True
                        for added_c in cards_to_add:
                            added_cid = str(added_c.get("id") or "").strip()
                            added_norm_name = (
                                re.sub(r"\s+", " ", str(added_c.get("name") or "").strip())
                                .lstrip("@")
                                .strip()[:48]
                                .lower()
                            )
                            added_saved = (
                                next(
                                    (
                                        sc
                                        for sc in sanitized_tpl_cards
                                        if added_cid and str(sc.get("id") or "").strip() == added_cid
                                    ),
                                    None,
                                )
                                or next(
                                    (
                                        sc
                                        for sc in sanitized_tpl_cards
                                        if str(sc.get("name") or "").strip().lower()
                                        == added_norm_name
                                    ),
                                    added_c,
                                )
                            )
                            new_changeset_entries.append(
                                {
                                    "kind": "upsert_character_card",
                                    "scope": "canvas",
                                    "folder_id": None,
                                    "card_id": str(added_saved.get("id") or ""),
                                    "before_card": None,
                                    "before_cards": prev_snap,
                                    "after_updated_at": str(added_saved.get("updated_at") or ""),
                                }
                            )
                        deferred_sse_events.append(
                            (
                                deps.canvas_id,
                                CanvasEvent(
                                    type="canvas.character_cards.updated",
                                    canvas_id=deps.canvas_id,
                                    run_id=deps.run_id or None,
                                    thread_id=deps.thread_id,
                                    data={"scope": "canvas", "items": sanitized_tpl_cards},
                                ),
                            )
                        )

                grp_note = f"，含分组「{wrap_grp.title}」" if wrap_grp is not None else ""
                card_note = f"，导入角色卡 {merged_bundled_count} 张" if merged_bundled_count else ""
                cap_warn = (
                    f"；注意：画布角色卡已达 {MAX_CHARACTER_CARDS} 张上限，"
                    f"另有 {skipped_bundled_cap} 张模板角色卡未导入"
                    if skipped_bundled_cap > 0
                    else ""
                )
                mapping_str = "；新建节点: " + ", ".join(created_alias_pairs) if created_alias_pairs else ""
                results_lines.append(
                    f"#{idx + 1} 已套用模板「{tpl.name}」"
                    f"（新建 {len(created_nodes)} 项{grp_note}{card_note}）{mapping_str}{cap_warn}"
                )
                summary_tags.append("套用模板")

            elif op_name == "rename_canvas":
                new_title = str(raw_op.get("title") or "").strip()[:200]
                if not new_title:
                    results_lines.append(f"#{idx + 1} rename_canvas 失败: 画布标题不能为空")
                    continue
                prev_title = canvas.title
                canvas.title = new_title
                renamed_canvas_title = new_title
                new_changeset_entries.append(
                    {"kind": "rename_canvas", "before_title": prev_title, "after_title": new_title}
                )
                results_lines.append(f"#{idx + 1} 已将画布重命名为「{new_title}」")
                summary_tags.append("重命名画布")

            elif op_name == "upsert_production_bible":
                from app.api.deps import resolve_folder_access
                from app.models.folder import CanvasFolder

                raw_pb_scope = str(raw_op.get("scope") or "").strip().lower()
                if raw_pb_scope not in ("", "canvas", "project", "folder"):
                    results_lines.append(
                        f"#{idx + 1} upsert_production_bible 失败: "
                        f"不支持的 scope '{raw_pb_scope}'（仅支持 canvas 或 project/folder）"
                    )
                    continue
                req_pb_scope = raw_pb_scope or "canvas"
                pb_is_folder = False
                pb_folder: CanvasFolder | None = None
                if req_pb_scope in ("project", "folder"):
                    if not canvas.folder_id:
                        results_lines.append(
                            f"#{idx + 1} upsert_production_bible 失败: 当前画布未归属项目文件夹，无法写入项目级创作圣经"
                        )
                        continue
                    fld_pb_stmt = (
                        select(CanvasFolder)
                        .where(CanvasFolder.id == canvas.folder_id)
                        .execution_options(populate_existing=True)
                    )
                    if is_pg:
                        fld_pb_stmt = fld_pb_stmt.with_for_update()
                    fld_pb_cand = await db.scalar(fld_pb_stmt)
                    if fld_pb_cand is None:
                        results_lines.append(
                            f"#{idx + 1} upsert_production_bible 失败: 项目文件夹不存在，无法写入项目级创作圣经"
                        )
                        continue
                    if deps.requester_user_id:
                        can_edit_pb_fld, _ = await resolve_folder_access(
                            db, fld_pb_cand, deps.requester_user_id
                        )
                    else:
                        can_edit_pb_fld = True
                    if not can_edit_pb_fld:
                        results_lines.append(
                            f"#{idx + 1} upsert_production_bible 拒绝: 无权编辑项目创作圣经"
                        )
                        continue
                    pb_is_folder = True
                    pb_folder = fld_pb_cand

                if pb_is_folder and pb_folder is not None:
                    f_pb_settings = dict(pb_folder.settings or {})
                    raw_prev_bible = f_pb_settings.get("production_bible")
                else:
                    c_settings = dict(canvas.settings or {})
                    raw_prev_bible = c_settings.get("production_bible")
                prev_bible = (
                    copy.deepcopy(raw_prev_bible)
                    if isinstance(raw_prev_bible, dict)
                    else None
                )
                pb_only_tid = (
                    canvas.team_id
                    if (canvas.space_type == "team" and canvas.team_id)
                    else None
                )

                raw_style_id_arg = raw_op.get("style_id")
                raw_format_id_arg = raw_op.get("format_id")
                pb_overwrite_preset = bool(raw_op.get("overwrite_preset"))
                pb_preset_fields: dict[str, str] | None = None
                pb_new_style_id: str | None = None
                pb_new_format_id: str | None = None
                if raw_style_id_arg is not None or raw_format_id_arg is not None:
                    from app.agents.knowledge.catalog import build_production_bible_preset
                    from app.services.style_library import resolve_style_card_by_id

                    resolved_style_c = None
                    resolved_format_c = None
                    if raw_style_id_arg is not None:
                        clean_sid_pb = str(raw_style_id_arg or "").strip()
                        if clean_sid_pb:
                            resolved_style_c = await resolve_style_card_by_id(
                                db,
                                clean_sid_pb,
                                requester_user_id=deps.requester_user_id,
                                only_team_id=pb_only_tid,
                            )
                            if resolved_style_c is None:
                                results_lines.append(
                                    f"#{idx + 1} upsert_production_bible 失败: "
                                    f"未找到或无权访问风格预设 '{clean_sid_pb}'"
                                )
                                continue
                            pb_new_style_id = resolved_style_c.style_id
                        else:
                            pb_new_style_id = ""

                    if raw_format_id_arg is not None:
                        clean_fid_pb = str(raw_format_id_arg or "").strip()
                        if clean_fid_pb:
                            resolved_format_c = await resolve_style_card_by_id(
                                db,
                                clean_fid_pb,
                                requester_user_id=deps.requester_user_id,
                                only_team_id=pb_only_tid,
                            )
                            if resolved_format_c is None:
                                results_lines.append(
                                    f"#{idx + 1} upsert_production_bible 失败: "
                                    f"未找到或无权访问媒介体裁预设 '{clean_fid_pb}'"
                                )
                                continue
                            pb_new_format_id = resolved_format_c.style_id
                        else:
                            pb_new_format_id = ""

                    # Symmetric `kind` validation & auto-routing
                    if (
                        resolved_style_c is not None
                        and resolved_format_c is not None
                        and resolved_style_c.kind == "format"
                        and resolved_format_c.kind == "style"
                    ):
                        resolved_style_c, resolved_format_c = (
                            resolved_format_c,
                            resolved_style_c,
                        )
                        pb_new_style_id = resolved_style_c.style_id
                        pb_new_format_id = resolved_format_c.style_id
                    elif resolved_style_c is not None and resolved_style_c.kind == "format":
                        if raw_format_id_arg is None:
                            resolved_format_c = resolved_style_c
                            resolved_style_c = None
                            pb_new_format_id = resolved_format_c.style_id
                            pb_new_style_id = None
                        else:
                            results_lines.append(
                                f"#{idx + 1} upsert_production_bible 失败: "
                                "风格槽位 style_id 传入了媒介体裁卡，请分别传入一风格一体裁"
                            )
                            continue
                    elif resolved_format_c is not None and resolved_format_c.kind == "style":
                        if raw_style_id_arg is None:
                            resolved_style_c = resolved_format_c
                            resolved_format_c = None
                            pb_new_style_id = resolved_style_c.style_id
                            pb_new_format_id = None
                        else:
                            results_lines.append(
                                f"#{idx + 1} upsert_production_bible 失败: "
                                "媒介体裁槽位 format_id 传入了美学流派卡，请分别传入一风格一体裁"
                            )
                            continue

                    # Retain omitted axis (strictly when None, never when explicitly cleared with "")
                    preserve_unresolvable_style = False
                    preserve_unresolvable_format = False
                    if (
                        pb_new_style_id is None
                        and isinstance(prev_bible, dict)
                        and prev_bible.get("preset_style_id")
                    ):
                        prev_sid_pb = str(prev_bible.get("preset_style_id") or "").strip()
                        if prev_sid_pb:
                            prev_sc = await resolve_style_card_by_id(
                                db,
                                prev_sid_pb,
                                requester_user_id=deps.requester_user_id,
                                only_team_id=pb_only_tid,
                            )
                            if prev_sc is not None and prev_sc.kind == "style":
                                resolved_style_c = prev_sc
                                pb_new_style_id = prev_sc.style_id
                            elif prev_sc is None:
                                preserve_unresolvable_style = True
                            else:
                                pb_new_style_id = ""

                    if (
                        pb_new_format_id is None
                        and isinstance(prev_bible, dict)
                        and prev_bible.get("preset_format_id")
                    ):
                        prev_fid_pb = str(prev_bible.get("preset_format_id") or "").strip()
                        if prev_fid_pb:
                            prev_fc = await resolve_style_card_by_id(
                                db,
                                prev_fid_pb,
                                requester_user_id=deps.requester_user_id,
                                only_team_id=pb_only_tid,
                            )
                            if prev_fc is not None and prev_fc.kind == "format":
                                resolved_format_c = prev_fc
                                pb_new_format_id = prev_fc.style_id
                            elif prev_fc is None:
                                preserve_unresolvable_format = True
                            else:
                                pb_new_format_id = ""

                    pb_preset_fields = build_production_bible_preset(
                        style_card=resolved_style_c,
                        format_card=resolved_format_c,
                    )
                    if (
                        preserve_unresolvable_style or preserve_unresolvable_format
                    ) and isinstance(prev_bible, dict):
                        from app.agents.character_cards import sanitize_production_bible

                        prev_san_pb = sanitize_production_bible(prev_bible) or {}
                        raw_prev_mk = {
                            str(mk).strip()
                            for mk in list(prev_san_pb.get("preset_managed_keys") or [])
                            if str(mk or "").strip()
                        }
                        prev_had_fallback_ratio = (
                            "fallback_default_ratio" in raw_prev_mk
                        ) or (
                            not prev_san_pb.get("preset_style_id")
                            and not prev_san_pb.get("preset_format_id")
                            and raw_prev_mk == {"default_ratio"}
                            and prev_san_pb.get("default_ratio") == "16:9"
                        )
                        eff_prev_mk = raw_prev_mk or {
                            "visual_style",
                            "color_palette",
                            "camera_language",
                            "default_ratio",
                            "safe_zones",
                            "lighting",
                            "audio_pacing",
                        }

                        preserved_prev_vals: dict[str, str] = {
                            fk_p: str(prev_san_pb.get(fk_p) or "").strip()
                            for fk_p in eff_prev_mk
                            if not (fk_p == "default_ratio" and prev_had_fallback_ratio)
                            and str(prev_san_pb.get(fk_p) or "").strip()
                        }

                        if preserve_unresolvable_style:
                            for sk in ("visual_style", "color_palette", "camera_language"):
                                sv = preserved_prev_vals.get(sk, "")
                                if sv:
                                    pb_preset_fields[sk] = sv
                            cleared_prev_format = bool(
                                pb_new_format_id == "" and prev_san_pb.get("preset_format_id")
                            )
                            for fk in ("default_ratio", "safe_zones", "lighting", "audio_pacing"):
                                if cleared_prev_format and fk in ("default_ratio", "safe_zones"):
                                    continue
                                if not pb_preset_fields.get(fk):
                                    fv = preserved_prev_vals.get(fk, "")
                                    if fv:
                                        pb_preset_fields[fk] = fv

                        if preserve_unresolvable_format:
                            for fk in ("default_ratio", "safe_zones"):
                                fv = preserved_prev_vals.get(fk, "")
                                if fv:
                                    pb_preset_fields[fk] = fv
                            cleared_prev_style = bool(
                                pb_new_style_id == "" and prev_san_pb.get("preset_style_id")
                            )
                            for sk in (
                                "visual_style",
                                "color_palette",
                                "camera_language",
                                "lighting",
                                "audio_pacing",
                            ):
                                if cleared_prev_style and sk in (
                                    "visual_style",
                                    "color_palette",
                                    "camera_language",
                                ):
                                    continue
                                if not pb_preset_fields.get(sk):
                                    sv = preserved_prev_vals.get(sk, "")
                                    if sv:
                                        pb_preset_fields[sk] = sv

                if pb_is_folder and pb_folder is not None:
                    merged_bible = _sanitize_production_bible_merge(
                        prev_bible,
                        raw_op,
                        preset_fields=pb_preset_fields,
                        new_preset_style_id=pb_new_style_id,
                        new_preset_format_id=pb_new_format_id,
                        overwrite_preset=pb_overwrite_preset,
                    )
                    f_pb_settings["production_bible"] = merged_bible
                    pb_folder.settings = f_pb_settings
                    pb_folder.updated_at = datetime.now(UTC)
                    flag_modified(pb_folder, "settings")
                    folder_bible_pb_loaded = True
                    folder_bible_pb_cache = copy.deepcopy(merged_bible)
                    sibling_pb_rows = list(
                        (
                            await db.execute(
                                select(Canvas.id, Canvas.settings).where(
                                    Canvas.folder_id == pb_folder.id
                                )
                            )
                        ).all()
                    )
                    sibling_pb_settings_by_cid: dict[str, Any] = {
                        str(r[0]): r[1] for r in sibling_pb_rows if r[0]
                    }
                    from app.agents.character_cards import merge_production_bible

                    cur_canvas_pb = (canvas.settings or {}).get("production_bible")
                    for cid_pb in list(
                        dict.fromkeys([deps.canvas_id, *sibling_pb_settings_by_cid.keys()])
                    ):
                        sib_settings = sibling_pb_settings_by_cid.get(cid_pb)
                        sib_canvas_pb = (
                            cur_canvas_pb
                            if cid_pb == deps.canvas_id
                            else (
                                sib_settings.get("production_bible")
                                if isinstance(sib_settings, dict)
                                else None
                            )
                        )
                        eff_pb_payload = merge_production_bible(
                            merged_bible, sib_canvas_pb
                        )
                        deferred_sse_events.append(
                            (
                                cid_pb,
                                CanvasEvent(
                                    type="canvas.settings.updated",
                                    canvas_id=cid_pb,
                                    run_id=deps.run_id or None,
                                    thread_id=deps.thread_id if cid_pb == deps.canvas_id else None,
                                    data={
                                        "scope": "folder",
                                        "folder_id": pb_folder.id,
                                        "production_bible": eff_pb_payload,
                                        "settings": {"production_bible": eff_pb_payload},
                                    },
                                ),
                            )
                        )
                    new_changeset_entries.append(
                        {
                            "kind": "upsert_production_bible",
                            "scope": "folder",
                            "folder_id": pb_folder.id,
                            "before_bible": prev_bible,
                            "after_updated_at": str(merged_bible.get("updated_at") or ""),
                        }
                    )
                    results_lines.append(
                        f"#{idx + 1} 已更新项目级制片圣经"
                        f"（默认画幅 {merged_bible.get('default_ratio')}）"
                    )
                    summary_tags.append("更新创作圣经")
                else:
                    merged_bible = _sanitize_production_bible_merge(
                        prev_bible,
                        raw_op,
                        preset_fields=pb_preset_fields,
                        new_preset_style_id=pb_new_style_id,
                        new_preset_format_id=pb_new_format_id,
                        overwrite_preset=pb_overwrite_preset,
                    )
                    c_settings["production_bible"] = merged_bible
                    canvas.settings = c_settings
                    flag_modified(canvas, "settings")
                    deferred_sse_events = [
                        ev_pair
                        for ev_pair in deferred_sse_events
                        if not (
                            ev_pair[0] == deps.canvas_id
                            and ev_pair[1].type == "canvas.settings.updated"
                            and (ev_pair[1].data or {}).get("scope") != "folder"
                        )
                    ]
                    from app.agents.character_cards import merge_production_bible

                    eff_canvas_pb = merged_bible
                    if canvas.folder_id:
                        if not folder_bible_pb_loaded:
                            folder_bible_pb_loaded = True
                            fld_for_pb = await db.get(CanvasFolder, canvas.folder_id)
                            if fld_for_pb is not None:
                                raw_f_pb_c = (fld_for_pb.settings or {}).get("production_bible")
                                folder_bible_pb_cache = (
                                    copy.deepcopy(raw_f_pb_c)
                                    if isinstance(raw_f_pb_c, dict)
                                    else None
                                )
                        eff_canvas_pb = (
                            merge_production_bible(
                                folder_bible_pb_cache,
                                merged_bible,
                            )
                            or merged_bible
                        )
                    deferred_sse_events.append(
                        (
                            deps.canvas_id,
                            CanvasEvent(
                                type="canvas.settings.updated",
                                canvas_id=deps.canvas_id,
                                run_id=deps.run_id or None,
                                thread_id=deps.thread_id,
                                data={
                                    "production_bible": eff_canvas_pb,
                                    "settings": {"production_bible": eff_canvas_pb},
                                },
                            ),
                        )
                    )
                    new_changeset_entries.append(
                        {
                            "kind": "upsert_production_bible",
                            "scope": "canvas",
                            "folder_id": None,
                            "before_bible": prev_bible,
                            "after_updated_at": str(merged_bible.get("updated_at") or ""),
                        }
                    )
                    results_lines.append(
                        f"#{idx + 1} 已更新画布制片圣经"
                        f"（默认画幅 {eff_canvas_pb.get('default_ratio') or merged_bible.get('default_ratio')}）"
                    )
                    summary_tags.append("更新创作圣经")

            elif op_name == "upsert_character_card":
                prev_cs_len_ucc = len(new_changeset_entries)
                did_touch_cards = await handle_upsert_character_card(
                    idx=idx,
                    raw_op=raw_op,
                    deps=deps,
                    db=db,
                    canvas=canvas,
                    is_pg=is_pg,
                    resolve_node=_resolve_node,
                    touch_node=_touch,
                    get_accessible_tids=_get_stage_c_accessible_tids,
                    results_lines=results_lines,
                    summary_tags=summary_tags,
                    new_changeset_entries=new_changeset_entries,
                    deferred_sse_events=deferred_sse_events,
                )
                if did_touch_cards:
                    touched_character_cards = True
                    if len(new_changeset_entries) > prev_cs_len_ucc:
                        cc_entry = new_changeset_entries[-1]
                        cc_id = str(cc_entry.get("card_id") or "").strip()
                        if cc_entry.get("kind") == "upsert_character_card" and cc_id:
                            now_cc_iso = datetime.now(UTC).isoformat()
                            cc_container: Any = canvas
                            if cc_entry.get("scope") == "folder" and cc_entry.get("folder_id"):
                                from app.models.folder import CanvasFolder

                                cc_container = await db.get(
                                    CanvasFolder, str(cc_entry["folder_id"])
                                )
                            if cc_container is not None:
                                cc_settings = dict(cc_container.settings or {})
                                cc_items = [
                                    dict(c) if isinstance(c, dict) else c
                                    for c in list(cc_settings.get("character_cards") or [])
                                ]
                                stamped_ts = ""
                                for c_item in cc_items:
                                    if (
                                        isinstance(c_item, dict)
                                        and str(c_item.get("id") or "").strip() == cc_id
                                    ):
                                        c_item["updated_at"] = now_cc_iso
                                        stamped_ts = now_cc_iso
                                        break
                                if stamped_ts:
                                    cc_settings["character_cards"] = cc_items
                                    cc_container.settings = cc_settings
                                    flag_modified(cc_container, "settings")
                                    cc_entry["after_updated_at"] = stamped_ts
                                    for ev_i in range(len(deferred_sse_events) - 1, -1, -1):
                                        _, ev_obj = deferred_sse_events[ev_i]
                                        if (
                                            ev_obj.type == "canvas.character_cards.updated"
                                            and isinstance(ev_obj.data, dict)
                                        ):
                                            ev_scope = str(ev_obj.data.get("scope") or "canvas")
                                            if ev_scope == cc_entry.get("scope"):
                                                ev_obj.data["items"] = cc_items
                                                if ev_scope == "canvas":
                                                    break

            elif op_name == "video_clip":
                s_res = staged_media.get(idx)
                if not s_res or not s_res.get("ok"):
                    err_msg = (s_res or {}).get("error") or "未完成视频后期预处理"
                    tag = "拒绝" if (s_res or {}).get("refused") else "失败"
                    results_lines.append(f"#{idx + 1} video_clip {tag}: {err_msg}")
                    continue

                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target) or target.node_type != "video":
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(f"#{idx + 1} video_clip 失败: 目标视频节点已被删除")
                    continue

                mode_vc = s_res["mode"]
                ref_vc = str(raw_op.get("ref") or "").strip() or None
                refs_vc = _as_str_list(raw_op.get("refs"))
                placement_vc = str(raw_op.get("placement") or "right_of").strip().lower()
                src_is_uploaded_vc = _is_node_upload_sourced(target)

                if mode_vc == "extract_audio":
                    stored_a_vc = s_res["stored"]
                    a_mime_vc = str(s_res["mime_type"])
                    a_dur_vc = float(s_res["duration"])
                    out_fmt_lbl_vc = str(s_res.get("output_format") or "wav").upper()
                    aw_vc, ah_vc = _estimate_node_dimensions("audio")
                    px_vc, py_vc = _compute_header_aware_semantic_position(
                        placement=placement_vc,
                        anchor_node=target,
                        nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                        selected_ids=[],
                        point_anchor=None,
                        viewport_rect=deps.viewport_rect,
                        node_w=aw_vc,
                        node_h=ah_vc,
                    )
                    new_aid_vc = generate_id("nod")
                    a_title_vc = (
                        str(raw_op.get("title") or "").strip()[:200]
                        or f"{target.title} · 提取音轨"
                    )
                    ast_vc = Asset(
                        id=generate_id("ast"),
                        canvas_id=deps.canvas_id,
                        media_type="audio",
                        storage_provider=stored_a_vc.provider,
                        object_key=stored_a_vc.object_key,
                        public_url=stored_a_vc.public_url,
                        thumbnail_url=None,
                        mime_type=a_mime_vc,
                        file_size=stored_a_vc.size,
                        meta={
                            "user_id": deps.requester_user_id or canvas.user_id,
                            "source_node_id": new_aid_vc,
                            "title": a_title_vc,
                            "saved": False,
                            **(
                                {"source": "upload", "is_uploaded": True}
                                if src_is_uploaded_vc
                                else {}
                            ),
                        },
                    )
                    db.add(ast_vc)
                    now_iso_vc = datetime.now(UTC).isoformat()
                    badge_aud_vc = MODALITY_BADGES["audio"]
                    base_out_vc: dict[str, Any] = {
                        "url": stored_a_vc.public_url,
                        "object_key": stored_a_vc.object_key,
                        "asset_id": ast_vc.id,
                        "mime_type": a_mime_vc,
                        "size_bytes": stored_a_vc.size,
                        "duration": a_dur_vc,
                    }
                    aud_cfg_vc: dict[str, Any] = {
                        "prompt": a_title_vc,
                        "params": {"purpose": "voice"},
                        "model": None,
                        "locked": False,
                        "agent_name": badge_aud_vc["name"],
                        "agent_color": badge_aud_vc["color"],
                        "agent_role": badge_aud_vc["role_label"],
                    }
                    aud_ver_vc: dict[str, Any] = {
                        "version": 1,
                        "prompt": a_title_vc,
                        "created_at": now_iso_vc,
                        **base_out_vc,
                    }
                    aud_out_vc: dict[str, Any] = {
                        **base_out_vc,
                        "active_version": 1,
                        "versions": [aud_ver_vc],
                        "error": None,
                    }
                    if src_is_uploaded_vc:
                        _stamp_upload_provenance(
                            aud_cfg_vc, aud_out_vc, [aud_ver_vc], clear_model=True
                        )
                    aud_nd_vc = CanvasNode(
                        id=new_aid_vc,
                        canvas_id=deps.canvas_id,
                        node_type="audio",
                        title=a_title_vc,
                        status="done",
                        execution_mode="agent",
                        position_x=px_vc,
                        position_y=py_vc,
                        width=aw_vc,
                        height=ah_vc,
                        config=aud_cfg_vc,
                        output=aud_out_vc,
                        summary=f"提取自「{target.title}」纯音轨 ({a_dur_vc}s · {out_fmt_lbl_vc})"[:110],
                        version=1,
                    )
                    db.add(aud_nd_vc)
                    all_nodes.append(aud_nd_vc)
                    by_id[aud_nd_vc.id] = aud_nd_vc
                    batch_created_nids.add(aud_nd_vc.id)
                    _record_op_node(idx, aud_nd_vc.id)
                    eff_ea_ref_vc = ref_vc or (refs_vc[0] if refs_vc else None)
                    al_ea_vc = deps.aliases.register_node(aud_nd_vc, ref=eff_ea_ref_vc)
                    if ref_vc:
                        deps.aliases.bind_ref(ref_vc, aud_nd_vc.id)
                    for r_extra in refs_vc:
                        if r_extra and r_extra != ref_vc:
                            deps.aliases.bind_ref(r_extra, aud_nd_vc.id)
                    upserted_nodes[aud_nd_vc.id] = aud_nd_vc
                    _touch(aud_nd_vc.id)
                    _create_edge_internal(
                        target.id, aud_nd_vc.id, edge_meta={"relation": "derived"}
                    )
                    _auto_enroll_derived_node(target, aud_nd_vc, placement_vc)
                    new_changeset_entries.append(
                        {
                            "kind": "create_asset",
                            "asset_id": ast_vc.id,
                            "linked_node_id": aud_nd_vc.id,
                            "created_storage_object": True,
                        }
                    )
                    new_changeset_entries.append(
                        {"kind": "create_node", "node_id": aud_nd_vc.id, "title": aud_nd_vc.title}
                    )
                    results_lines.append(
                        f"#{idx + 1} 已从视频提取纯音频节点 {al_ea_vc}「{a_title_vc}」"
                        f"({a_dur_vc}s · {out_fmt_lbl_vc}，可直接作为参考音连入声音复刻/配音节点)"
                    )
                    summary_tags.append("提取音轨")
                    continue

                save_as_new_vc = bool(s_res["save_as_new"])
                segments_vc = list(s_res["segments"])
                sub_nid_vc = s_res.get("sub_node_id")

                if not save_as_new_vc:
                    err = await _check_node_writable(target, deps)
                    if err:
                        unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                        results_lines.append(f"#{idx + 1} video_clip 拒绝: {err}")
                        continue
                    seg0 = segments_vc[0]
                    stored_v = seg0["stored"]
                    before_snap = _node_snapshot(target)
                    before_out_copy = copy.deepcopy(dict(target.output or {}))
                    before_ver_num = int(target.version or 1)

                    ast = Asset(
                        id=generate_id("ast"),
                        canvas_id=deps.canvas_id,
                        media_type="video",
                        storage_provider=stored_v.provider,
                        object_key=stored_v.object_key,
                        public_url=stored_v.public_url,
                        thumbnail_url=seg0["thumbnail_url"],
                        mime_type="video/mp4",
                        file_size=stored_v.size,
                        meta={
                            "user_id": deps.requester_user_id or canvas.user_id,
                            "source_node_id": target.id,
                            "title": seg0["title"],
                            "saved": False,
                        },
                    )
                    db.add(ast)

                    out = dict(target.output or {})
                    versions = list(out.get("versions") or [])
                    next_ver = (
                        max(
                            int(target.version or 0),
                            *(_safe_int(v.get("version"), 0) for v in versions),
                            0,
                        )
                        + 1
                    )
                    ver_item = {
                        "version": next_ver,
                        "url": stored_v.public_url,
                        "thumbnail_url": seg0["thumbnail_url"],
                        "object_key": stored_v.object_key,
                        "asset_id": ast.id,
                        "mime_type": "video/mp4",
                        "size_bytes": stored_v.size,
                        "duration": seg0["duration"],
                        "prompt": seg0["title"],
                        "created_at": datetime.now(UTC).isoformat(),
                    }
                    versions.append(ver_item)
                    out.update(
                        {
                            "url": stored_v.public_url,
                            "thumbnail_url": seg0["thumbnail_url"],
                            "object_key": stored_v.object_key,
                            "asset_id": ast.id,
                            "mime_type": "video/mp4",
                            "size_bytes": stored_v.size,
                            "duration": seg0["duration"],
                            "active_version": next_ver,
                            "versions": versions,
                            "error": None,
                        }
                    )
                    out.pop("last_frame_url", None)
                    out.pop("media_caption", None)
                    out.pop("media_caption_url", None)
                    out.pop("media_caption_source", None)
                    if src_is_uploaded_vc:
                        t_cfg_vc = dict(target.config or {})
                        _stamp_upload_provenance(t_cfg_vc, out, [ver_item], clear_model=False)
                        target.config = t_cfg_vc
                        flag_modified(target, "config")
                    target.output = out
                    target.version = next_ver
                    target.status = "done"
                    target.summary = f"{seg0['title']} ({seg0['duration']}s)"[:110]
                    flag_modified(target, "output")
                    if ref_vc:
                        deps.aliases.bind_ref(ref_vc, target.id)
                    if sub_nid_vc and sub_nid_vc in by_id and sub_nid_vc not in removed_node_ids:
                        _create_edge_internal(sub_nid_vc, target.id)
                    upserted_nodes[target.id] = target
                    _record_op_node(idx, target.id)
                    _touch(target.id)
                    vc_inplace_keys = [stored_v.object_key]
                    if seg0.get("thumbnail_object_key"):
                        vc_inplace_keys.append(str(seg0["thumbnail_object_key"]))
                    new_changeset_entries.append(
                        {
                            "kind": "create_asset",
                            "asset_id": ast.id,
                            "linked_node_id": target.id,
                            "created_storage_object": True,
                            "created_object_keys": vc_inplace_keys,
                        }
                    )
                    new_changeset_entries.append(
                        {
                            "kind": "update_node",
                            "node_id": target.id,
                            "title": target.title,
                            "before": before_snap,
                            "before_output": before_out_copy,
                            "before_version": before_ver_num,
                        }
                    )
                    al = deps.aliases.alias_of(target.id)
                    results_lines.append(
                        f"#{idx + 1} 已完成视频 {mode_vc} 更新 {al}「{target.title}」"
                        f"(v{next_ver} · {seg0['duration']}s)"
                    )
                else:
                    tw_card, th_card = get_node_dimensions(target)
                    prev_anchor = target
                    created_seg_aliases: list[str] = []
                    for s_i, seg in enumerate(segments_vc):
                        stored_v = seg["stored"]
                        seg_nid = generate_id("nod")
                        seg_title = (
                            str(raw_op.get("title") or "").strip()[:200]
                            if len(segments_vc) == 1 and raw_op.get("title")
                            else seg["title"]
                        )
                        ast = Asset(
                            id=generate_id("ast"),
                            canvas_id=deps.canvas_id,
                            media_type="video",
                            storage_provider=stored_v.provider,
                            object_key=stored_v.object_key,
                            public_url=stored_v.public_url,
                            thumbnail_url=seg["thumbnail_url"],
                            mime_type="video/mp4",
                            file_size=stored_v.size,
                            meta={
                                "user_id": deps.requester_user_id or canvas.user_id,
                                "source_node_id": seg_nid,
                                "title": seg_title,
                                "saved": False,
                            },
                        )
                        db.add(ast)
                        px, py = _compute_semantic_position(
                            placement=placement_vc if s_i == 0 else "right_of",
                            anchor_node=prev_anchor,
                            nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                            selected_ids=[],
                            point_anchor=None,
                            viewport_rect=deps.viewport_rect,
                            node_w=tw_card,
                            node_h=th_card,
                        )
                        now_iso = datetime.now(UTC).isoformat()
                        base_out = {
                            "url": stored_v.public_url,
                            "thumbnail_url": seg["thumbnail_url"],
                            "object_key": stored_v.object_key,
                            "asset_id": ast.id,
                            "mime_type": "video/mp4",
                            "size_bytes": stored_v.size,
                            "duration": seg["duration"],
                            "ratio": str((target.output or {}).get("ratio") or "16:9"),
                        }
                        seg_cfg_vc = {
                            **copy.deepcopy(dict(target.config or {})),
                            "prompt": seg_title,
                            "locked": False,
                        }
                        seg_ver_vc = {
                            "version": 1,
                            "prompt": seg_title,
                            "created_at": now_iso,
                            **base_out,
                        }
                        seg_out_vc = {
                            **base_out,
                            "active_version": 1,
                            "versions": [seg_ver_vc],
                            "error": None,
                        }
                        if src_is_uploaded_vc:
                            _stamp_upload_provenance(
                                seg_cfg_vc, seg_out_vc, [seg_ver_vc], clear_model=True
                            )
                        seg_nd = CanvasNode(
                            id=seg_nid,
                            canvas_id=deps.canvas_id,
                            node_type="video",
                            title=seg_title,
                            status="done",
                            execution_mode="agent",
                            position_x=px,
                            position_y=py,
                            width=tw_card,
                            height=th_card,
                            config=seg_cfg_vc,
                            output=seg_out_vc,
                            summary=f"{seg_title} ({seg['duration']}s)"[:110],
                            version=1,
                        )
                        db.add(seg_nd)
                        all_nodes.append(seg_nd)
                        by_id[seg_nd.id] = seg_nd
                        batch_created_nids.add(seg_nd.id)
                        _record_op_node(idx, seg_nd.id)
                        seg_ref = (
                            refs_vc[s_i]
                            if s_i < len(refs_vc)
                            else (ref_vc if s_i == 0 else None)
                        )
                        al_seg = deps.aliases.register_node(seg_nd, ref=seg_ref)
                        if seg_ref:
                            deps.aliases.bind_ref(seg_ref, seg_nd.id)
                        if s_i == 0 and ref_vc and ref_vc != seg_ref:
                            deps.aliases.bind_ref(ref_vc, seg_nd.id)
                        upserted_nodes[seg_nd.id] = seg_nd
                        _touch(seg_nd.id)
                        _create_edge_internal(target.id, seg_nd.id)
                        if sub_nid_vc and sub_nid_vc in by_id and sub_nid_vc not in removed_node_ids:
                            _create_edge_internal(sub_nid_vc, seg_nd.id)
                        _auto_enroll_derived_node(target, seg_nd, placement_vc)
                        seg_created_keys = [stored_v.object_key]
                        if seg.get("thumbnail_object_key"):
                            seg_created_keys.append(str(seg["thumbnail_object_key"]))
                        new_changeset_entries.append(
                            {
                                "kind": "create_asset",
                                "asset_id": ast.id,
                                "linked_node_id": seg_nd.id,
                                "created_storage_object": True,
                                "created_object_keys": seg_created_keys,
                            }
                        )
                        new_changeset_entries.append(
                            {"kind": "create_node", "node_id": seg_nd.id, "title": seg_nd.title}
                        )
                        created_seg_aliases.append(f"{al_seg}「{seg_nd.title}」({seg['duration']}s)")
                        prev_anchor = seg_nd
                    results_lines.append(
                        f"#{idx + 1} 已完成视频 {mode_vc} 派生: {', '.join(created_seg_aliases)}"
                    )
                summary_tags.append("视频剪辑")

            elif op_name == "extract_video_frame":
                s_res = staged_media.get(idx)
                if not s_res or not s_res.get("ok"):
                    err_msg = (s_res or {}).get("error") or "视频抽帧预处理失败"
                    results_lines.append(f"#{idx + 1} extract_video_frame 失败: {err_msg}")
                    continue

                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target) or target.node_type != "video":
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(f"#{idx + 1} extract_video_frame 失败: 目标视频节点不存在")
                    continue

                stored_f = s_res["stored"]
                fw, fh = int(s_res["width"]), int(s_res["height"])
                fmime = str(s_res["mime_type"])
                which_f = str(s_res["which"])
                ts_f = s_res.get("timestamp_sec")
                ref_f = str(raw_op.get("ref") or "").strip() or None
                placement_f = str(raw_op.get("placement") or "right_of").strip().lower()

                which_label = (
                    "首帧"
                    if which_f == "first"
                    else (f"{ts_f:.1f}s帧" if (which_f == "timestamp" and ts_f is not None) else "尾帧")
                )
                frame_title = (
                    str(raw_op.get("title") or "").strip()[:200]
                    or f"{target.title} · {which_label}"
                )
                frame_ratio = _infer_ratio_bucket(fw, fh)
                card_w, card_h = _estimate_node_dimensions("image", {"ratio": frame_ratio})
                px, py = _compute_semantic_position(
                    placement=placement_f,
                    anchor_node=target,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=[],
                    point_anchor=None,
                    viewport_rect=deps.viewport_rect,
                    node_w=card_w,
                    node_h=card_h,
                )

                frame_nid = generate_id("nod")
                ast = Asset(
                    id=generate_id("ast"),
                    canvas_id=deps.canvas_id,
                    media_type="image",
                    storage_provider=stored_f.provider,
                    object_key=stored_f.object_key,
                    public_url=stored_f.public_url,
                    thumbnail_url=stored_f.public_url,
                    mime_type=fmime,
                    file_size=stored_f.size,
                    meta={
                        "user_id": deps.requester_user_id or canvas.user_id,
                        "source_node_id": frame_nid,
                        "title": frame_title,
                        "saved": False,
                    },
                )
                db.add(ast)

                badge_img = MODALITY_BADGES["image"]
                now_iso = datetime.now(UTC).isoformat()
                base_out = {
                    "url": stored_f.public_url,
                    "thumbnail_url": stored_f.public_url,
                    "object_key": stored_f.object_key,
                    "asset_id": ast.id,
                    "mime_type": fmime,
                    "size_bytes": stored_f.size,
                    "width": fw,
                    "height": fh,
                    "ratio": frame_ratio,
                }
                frame_cfg: dict[str, Any] = {
                    "prompt": frame_title,
                    "params": {"ratio": frame_ratio},
                    "model": None,
                    "locked": False,
                    "agent_name": badge_img["name"],
                    "agent_color": badge_img["color"],
                    "agent_role": badge_img["role_label"],
                }
                frame_ver: dict[str, Any] = {
                    "version": 1,
                    "prompt": frame_title,
                    "created_at": now_iso,
                    **base_out,
                }
                frame_out: dict[str, Any] = {
                    **base_out,
                    "active_version": 1,
                    "versions": [frame_ver],
                    "error": None,
                }
                if _is_node_upload_sourced(target):
                    _stamp_upload_provenance(frame_cfg, frame_out, [frame_ver], clear_model=True)
                frame_nd = CanvasNode(
                    id=frame_nid,
                    canvas_id=deps.canvas_id,
                    node_type="image",
                    title=frame_title,
                    status="done",
                    execution_mode="agent",
                    position_x=px,
                    position_y=py,
                    width=card_w,
                    height=card_h,
                    config=frame_cfg,
                    output=frame_out,
                    summary=f"抽取自「{target.title}」{which_label} ({fw}x{fh})"[:110],
                    version=1,
                )
                db.add(frame_nd)
                all_nodes.append(frame_nd)
                by_id[frame_nd.id] = frame_nd
                batch_created_nids.add(frame_nd.id)
                _record_op_node(idx, frame_nd.id)
                al_f = deps.aliases.register_node(frame_nd, ref=ref_f)
                if ref_f:
                    deps.aliases.bind_ref(ref_f, frame_nd.id)
                upserted_nodes[frame_nd.id] = frame_nd
                _touch(frame_nd.id)
                _create_edge_internal(
                    target.id, frame_nd.id, edge_meta={"relation": "derived"}
                )
                _auto_enroll_derived_node(target, frame_nd, placement_f)
                new_changeset_entries.append(
                    {
                        "kind": "create_asset",
                        "asset_id": ast.id,
                        "linked_node_id": frame_nd.id,
                        "created_storage_object": True,
                    }
                )
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": frame_nd.id, "title": frame_nd.title}
                )
                results_lines.append(
                    f"#{idx + 1} 已提取视频{which_label}为图片节点 {al_f}「{frame_title}」({fw}x{fh})"
                )
                summary_tags.append("视频抽帧")

            elif op_name == "extend_video":
                s_res = staged_media.get(idx)
                if not s_res or not s_res.get("ok"):
                    err_msg = (s_res or {}).get("error") or "视频续拍尾帧预处理失败"
                    results_lines.append(f"#{idx + 1} extend_video 失败: {err_msg}")
                    continue

                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target) or target.node_type != "video":
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    hint = _format_missing_node_hint(
                        raw_op.get("target"),
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=False,
                    )
                    results_lines.append(f"#{idx + 1} extend_video 失败: 目标视频节点不存在{hint}")
                    continue

                ev_mode = str(s_res.get("mode") or raw_op.get("mode") or "last_frame").strip().lower()
                if ev_mode == "native":
                    ev_direction = _normalize_extend_direction(
                        s_res.get("direction") or raw_op.get("direction") or "forward"
                    )
                    dir_label = "向前延长" if ev_direction == "backward" else "向后延长"
                    default_pl = "left_of" if ev_direction == "backward" else "right_of"
                    placement_ev = str(raw_op.get("placement") or default_pl).strip().lower()
                    ref_ev = str(raw_op.get("ref") or "").strip() or None

                    t_out_ev = dict(target.output or {})
                    t_params_ev = dict((target.config or {}).get("params") or {})
                    vid_title = (
                        str(raw_op.get("title") or "").strip()[:200]
                        or f"{target.title} · {dir_label}"
                    )
                    raw_prompt_ev = str(raw_op.get("prompt") or "").strip()
                    has_explicit_native_extend_hdr = (
                        "@视频1" in raw_prompt_ev and dir_label in raw_prompt_ev
                    )
                    if not raw_prompt_ev:
                        vid_prompt = (
                            f"向前延长@视频1。在原视频开始之前，自然补全「{target.title}」的前情画面、动作与同期声，"
                            "延长片段的最后一个画面自然衔接@视频1首帧，同一主体保持单一连续实例，不复制分裂，"
                            "后续角色、道具与特效不得提前出现。"
                            if ev_direction == "backward"
                            else f"向后延长@视频1。延长片段的第一个画面直接承接@视频1尾帧，"
                            f"自然延续「{target.title}」的画面动作、运镜节奏与同期声，"
                            "同一主体保持单一连续实例，不复制分裂。"
                        )
                    elif not has_explicit_native_extend_hdr:
                        prefix_ev = (
                            "向前延长@视频1。延长片段的最后一个画面自然衔接@视频1首帧，"
                            if ev_direction == "backward"
                            else "向后延长@视频1。延长片段的第一个画面直接承接@视频1尾帧，"
                        )
                        vid_prompt = f"{prefix_ev}{raw_prompt_ev}"
                    else:
                        vid_prompt = raw_prompt_ev

                    vid_params = (
                        dict(raw_op.get("params") or {})
                        if isinstance(raw_op.get("params"), dict)
                        else {}
                    )
                    vid_params.pop("first_frame_url", None)
                    vid_params.pop("last_frame_url", None)
                    if t_params_ev.get("resolution") and "resolution" not in vid_params:
                        vid_params["resolution"] = t_params_ev["resolution"]
                    raw_dur_val = raw_op.get("duration")
                    if raw_dur_val is None:
                        raw_dur_val = vid_params.get("duration")
                    eff_dur = 5
                    if raw_dur_val is not None and not isinstance(raw_dur_val, bool):
                        if isinstance(raw_dur_val, (int, float)):
                            iv_dur = int(raw_dur_val)
                            eff_dur = -1 if iv_dur == -1 else max(1, iv_dur)
                        else:
                            s_dur = str(raw_dur_val).strip().lower()
                            if s_dur in ("-1", "-1s", "auto", "adaptive"):
                                eff_dur = -1
                            else:
                                m_dur = re.search(r"-?\d+", s_dur)
                                if m_dur:
                                    iv_dur = int(m_dur.group(0))
                                    eff_dur = -1 if iv_dur == -1 else max(1, iv_dur)
                    vid_params["duration"] = eff_dur
                    vid_params["video_mode"] = "extend"
                    vid_params["omni_reference_task_type"] = "extend"
                    raw_out_fmt = str(vid_params.get("output_format") or "mp4").strip().lower()
                    vid_params["output_format"] = raw_out_fmt if raw_out_fmt in ("mp4", "mov") else "mp4"
                    vid_params["ratio"] = "adaptive"

                    raw_ev_m = raw_op.get("model") or (target.config or {}).get("model")
                    vid_model, vid_m_err = normalize_node_model_spec("video", raw_ev_m)
                    if vid_m_err is not None:
                        vid_model = None
                    if vid_model is not None:
                        _vm_chk = vid_model.strip().lower().replace("_", "-")
                        if (
                            "happywan" in _vm_chk
                            or "happy-wan" in _vm_chk
                            or "wan2.2-s2v" in _vm_chk
                            or _vm_chk.startswith(("minimax:", "kling:"))
                        ):
                            # Only Seedance & Wan 3.0 support native `extend`; re-route unsupported targets!
                            vid_model = None
                    ev_is_auto = False
                    if vid_model is not None:
                        vid_model, ev_guarded = enforce_economy_tier_model_guard(
                            "video",
                            vid_model,
                            media_tier=getattr(deps, "media_tier", "auto"),
                            user_text=deps.latest_user_text or deps.goal,
                            params=vid_params,
                            ref_video_count=1,
                            has_image_refs=False,
                        )
                        if ev_guarded:
                            ev_is_auto = True
                    if vid_model is None:
                        _m_set_ev = getattr(getattr(deps, "models", None), "settings", None)
                        vid_model = resolve_smart_default_node_model(
                            "video",
                            media_tier=getattr(deps, "media_tier", "auto"),
                            user_text=deps.latest_user_text or deps.goal,
                            title=vid_title,
                            prompt=vid_prompt,
                            params=vid_params,
                            has_multimodal_video_ref=True,
                            has_explicit_characters=bool(
                                getattr(deps, "explicit_character_ids", None)
                            ),
                            remaining_budget_cny=deps.cost.remaining_cny,
                            dashscope_enabled=(
                                bool(_m_set_ev.dashscope_api_key and _m_set_ev.dashscope_base_url)
                                if _m_set_ev is not None
                                else None
                            ),
                            dashscope_key_enabled=bool(_m_set_ev and _m_set_ev.dashscope_api_key),
                            ark_enabled=(
                                bool(_m_set_ev.volcengine_ark_api_key)
                                if _m_set_ev is not None
                                else None
                            ),
                            minimax_enabled=bool(
                                _m_set_ev and getattr(_m_set_ev, "minimax_api_key", "")
                            ),
                            kling_enabled=bool(
                                _m_set_ev
                                and (
                                    getattr(_m_set_ev, "kling_api_key", "")
                                    or (
                                        getattr(_m_set_ev, "kling_access_key", "")
                                        and getattr(_m_set_ev, "kling_secret_key", "")
                                    )
                                )
                            ),
                        )
                        ev_is_auto = True
                    _m_set_ev_post = getattr(getattr(deps, "models", None), "settings", None)
                    _ark_ok_post = (
                        True
                        if (deps.allow_sandbox or _m_set_ev_post is None)
                        else bool(getattr(_m_set_ev_post, "volcengine_ark_api_key", ""))
                    )
                    _ds_key_ok_post = bool(
                        _m_set_ev_post and getattr(_m_set_ev_post, "dashscope_api_key", "")
                    )
                    _vm_post = str(vid_model or "").strip().lower().replace("_", "-")
                    if (
                        "happywan" in _vm_post
                        or "happy-wan" in _vm_post
                        or "wan2.2-s2v" in _vm_post
                        or _vm_post.startswith(("minimax:", "kling:"))
                        or (
                            not _ark_ok_post
                            and _ds_key_ok_post
                            and _vm_post.startswith("volcengine:")
                        )
                    ):
                        vid_model = (
                            "dashscope:wan3.0-video"
                            if (not _ark_ok_post and _ds_key_ok_post)
                            else "volcengine:doubao-seedance-2-5-260628"
                        )
                        _vm_post = vid_model.lower()
                    if "wan3.0-video" in _vm_post:
                        vid_prompt = vid_prompt.replace("@视频1", "视频1")

                    # Model-aware duration, protocol & resolution clamping AFTER resolving `vid_model`.
                    vm_ev_low = str(vid_model or "").strip().lower().replace("_", "-")
                    is_wan30_ev_post = "wan3.0-video" in vm_ev_low
                    is_20_ev = (
                        "seedance-2-0" in vm_ev_low
                        or "seedance-2.0" in vm_ev_low
                        or "seedance2.0" in vm_ev_low
                        or "seedance2-0" in vm_ev_low
                    )
                    is_flash_ev = (not is_20_ev) and (not is_wan30_ev_post) and ("flash" in vm_ev_low)
                    min_ev_dur, max_ev_dur = (
                        (2, 30)
                        if is_wan30_ev_post
                        else ((4, 15) if is_20_ev else (4, 30))
                    )
                    if eff_dur != -1:
                        eff_dur = max(min_ev_dur, min(max_ev_dur, eff_dur))
                    vid_params["duration"] = eff_dur
                    res_ev_low = str(vid_params.get("resolution") or "").strip().lower()
                    if is_wan30_ev_post:
                        vid_params["output_format"] = "mp4"
                        if res_ev_low in ("2k", "4k"):
                            vid_params["resolution"] = "1080p"
                    elif is_20_ev:
                        vid_params.pop("omni_reference_task_type", None)
                        vid_params["output_format"] = "mp4"
                        if ("fast" in vm_ev_low or "mini" in vm_ev_low) and res_ev_low in ("1080p", "4k"):
                            vid_params["resolution"] = "720p"
                    elif is_flash_ev:
                        if res_ev_low in ("1080p", "4k"):
                            vid_params["resolution"] = "720p"

                    card_ratio_hint = str(
                        t_out_ev.get("ratio") or t_params_ev.get("ratio") or "16:9"
                    ).strip()
                    v_cw, v_ch = _estimate_node_dimensions("video", {"ratio": card_ratio_hint})
                    vpx, vpy = _compute_semantic_position(
                        placement=placement_ev,
                        anchor_node=target,
                        nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                        selected_ids=[],
                        point_anchor=None,
                        viewport_rect=deps.viewport_rect,
                        node_w=v_cw,
                        node_h=v_ch,
                    )
                    badge_vid = MODALITY_BADGES["video"]
                    vid_cfg: dict[str, Any] = {
                        "prompt": vid_prompt,
                        "params": vid_params,
                        "model": vid_model,
                        "locked": False,
                        "agent_name": badge_vid["name"],
                        "agent_color": badge_vid["color"],
                        "agent_role": badge_vid["role_label"],
                    }
                    if ev_is_auto:
                        vid_cfg["model_source"] = "auto"

                    vid_nd = CanvasNode(
                        id=generate_id("nod"),
                        canvas_id=deps.canvas_id,
                        node_type="video",
                        title=vid_title,
                        status="idle",
                        execution_mode="agent",
                        position_x=vpx,
                        position_y=vpy,
                        width=v_cw,
                        height=v_ch,
                        config=vid_cfg,
                        output={},
                        summary="",
                        version=1,
                    )
                    db.add(vid_nd)
                    all_nodes.append(vid_nd)
                    by_id[vid_nd.id] = vid_nd
                    batch_created_nids.add(vid_nd.id)
                    _record_op_node(idx, vid_nd.id)
                    al_ev = deps.aliases.register_node(vid_nd, ref=ref_ev)
                    if ref_ev:
                        deps.aliases.bind_ref(ref_ev, vid_nd.id)
                    upserted_nodes[vid_nd.id] = vid_nd
                    _touch(vid_nd.id)
                    _create_edge_internal(
                        target.id, vid_nd.id, edge_meta={"slot": "video_ref"}
                    )
                    _auto_enroll_derived_node(target, vid_nd, placement_ev)
                    new_changeset_entries.append(
                        {"kind": "create_node", "node_id": vid_nd.id, "title": vid_nd.title}
                    )
                    al_src_ev = deps.aliases.alias_of(target.id)
                    results_lines.append(
                        f"#{idx + 1} 已搭建原生视频延长链路（{dir_label}）：原视频 {al_src_ev}"
                        f" --[video_ref]--> 延长视频 {al_ev}「{vid_title}」"
                        f"（可立即调用 generate(target='{al_ev}') 启动原生续拍生成）"
                    )
                    summary_tags.append("原生视频延长")
                    continue

                stored_f = s_res["stored"]
                fw, fh = int(s_res["width"]), int(s_res["height"])
                fmime = str(s_res["mime_type"])
                ref_ev = str(raw_op.get("ref") or "").strip() or None
                frame_ref_ev = str(raw_op.get("frame_ref") or "").strip() or None
                placement_ev = str(raw_op.get("placement") or "right_of").strip().lower()

                frame_title = (
                    str(raw_op.get("frame_title") or "").strip()[:200]
                    or f"{target.title} · 续拍尾帧"
                )
                frame_ratio = _infer_ratio_bucket(fw, fh)
                t_out_ev = dict(target.output or {})
                t_params_ev = dict((target.config or {}).get("params") or {})
                vid_ratio = str(
                    raw_op.get("ratio")
                    or (
                        (raw_op.get("params") or {}).get("ratio")
                        if isinstance(raw_op.get("params"), dict)
                        else ""
                    )
                ).strip() or str(t_out_ev.get("ratio") or t_params_ev.get("ratio") or frame_ratio)

                f_cw, f_ch = _estimate_node_dimensions("image", {"ratio": frame_ratio})
                fpx, fpy = _compute_semantic_position(
                    placement=placement_ev,
                    anchor_node=target,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=[],
                    point_anchor=None,
                    viewport_rect=deps.viewport_rect,
                    node_w=f_cw,
                    node_h=f_ch,
                )
                frame_nid = generate_id("nod")
                ast_ev = Asset(
                    id=generate_id("ast"),
                    canvas_id=deps.canvas_id,
                    media_type="image",
                    storage_provider=stored_f.provider,
                    object_key=stored_f.object_key,
                    public_url=stored_f.public_url,
                    thumbnail_url=stored_f.public_url,
                    mime_type=fmime,
                    file_size=stored_f.size,
                    meta={
                        "user_id": deps.requester_user_id or canvas.user_id,
                        "source_node_id": frame_nid,
                        "title": frame_title,
                        "saved": False,
                    },
                )
                db.add(ast_ev)

                badge_img = MODALITY_BADGES["image"]
                now_iso = datetime.now(UTC).isoformat()
                base_f_out = {
                    "url": stored_f.public_url,
                    "thumbnail_url": stored_f.public_url,
                    "object_key": stored_f.object_key,
                    "asset_id": ast_ev.id,
                    "mime_type": fmime,
                    "size_bytes": stored_f.size,
                    "width": fw,
                    "height": fh,
                    "ratio": frame_ratio,
                }
                frame_nd = CanvasNode(
                    id=frame_nid,
                    canvas_id=deps.canvas_id,
                    node_type="image",
                    title=frame_title,
                    status="done",
                    execution_mode="agent",
                    position_x=fpx,
                    position_y=fpy,
                    width=f_cw,
                    height=f_ch,
                    config={
                        "prompt": frame_title,
                        "params": {"ratio": frame_ratio},
                        "model": None,
                        "locked": False,
                        "agent_name": badge_img["name"],
                        "agent_color": badge_img["color"],
                        "agent_role": badge_img["role_label"],
                    },
                    output={
                        **base_f_out,
                        "active_version": 1,
                        "versions": [
                            {
                                "version": 1,
                                "prompt": frame_title,
                                "created_at": now_iso,
                                **base_f_out,
                            }
                        ],
                        "error": None,
                    },
                    summary=f"续拍尾帧 ({fw}x{fh})"[:110],
                    version=1,
                )
                db.add(frame_nd)
                all_nodes.append(frame_nd)
                by_id[frame_nd.id] = frame_nd
                batch_created_nids.add(frame_nd.id)
                _record_op_node(idx, frame_nd.id)
                al_ef = deps.aliases.register_node(frame_nd, ref=frame_ref_ev)
                if frame_ref_ev:
                    deps.aliases.bind_ref(frame_ref_ev, frame_nd.id)
                upserted_nodes[frame_nd.id] = frame_nd
                _touch(frame_nd.id)
                _create_edge_internal(target.id, frame_nd.id)
                _auto_enroll_derived_node(target, frame_nd, placement_ev)
                new_changeset_entries.append(
                    {
                        "kind": "create_asset",
                        "asset_id": ast_ev.id,
                        "linked_node_id": frame_nd.id,
                        "created_storage_object": True,
                    }
                )
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": frame_nd.id, "title": frame_nd.title}
                )

                # Create downstream video node wired via `slot="first_frame"`
                vid_title = (
                    str(raw_op.get("title") or "").strip()[:200]
                    or f"{target.title} · 续拍"
                )
                vid_prompt = (
                    str(raw_op.get("prompt") or "").strip()
                    or f"无缝承接「{target.title}」尾帧画面继续推进动作与镜头"
                )
                vid_params = dict(raw_op.get("params") or {}) if isinstance(raw_op.get("params"), dict) else {}
                vid_params.setdefault("ratio", vid_ratio)
                if t_params_ev.get("resolution") and "resolution" not in vid_params:
                    vid_params["resolution"] = t_params_ev["resolution"]
                if raw_op.get("duration") is not None and "duration" not in vid_params:
                    vid_params["duration"] = raw_op.get("duration")
                vid_params["video_mode"] = "first_last"
                vid_params["first_frame_url"] = stored_f.public_url

                _m_set_ev = getattr(getattr(deps, "models", None), "settings", None)
                raw_ev_m = raw_op.get("model") or (target.config or {}).get("model")
                vid_model, vid_m_err = normalize_node_model_spec("video", raw_ev_m)
                if vid_m_err is not None:
                    vid_model = None
                if vid_model is not None and not raw_op.get("model"):
                    if "wan2.2-s2v" in vid_model.lower():
                        vid_model = None
                    elif not deps.allow_sandbox and _m_set_ev is not None:
                        try:
                            assert_registry_can_generate(
                                deps.models,
                                modality="video",
                                requires_agent=False,
                                model_spec=vid_model,
                            )
                        except RuntimeError:
                            vid_model = None
                ev_is_auto = False
                if vid_model is not None:
                    vid_model, ev_guarded = enforce_economy_tier_model_guard(
                        "video",
                        vid_model,
                        media_tier=getattr(deps, "media_tier", "auto"),
                        user_text=deps.latest_user_text or deps.goal,
                        params=vid_params,
                        ref_image_count=1,
                        has_image_refs=True,
                    )
                    if ev_guarded:
                        ev_is_auto = True
                if vid_model is None:
                    vid_model = resolve_smart_default_node_model(
                        "video",
                        media_tier=getattr(deps, "media_tier", "auto"),
                        user_text=deps.latest_user_text or deps.goal,
                        title=vid_title,
                        prompt=vid_prompt,
                        params=vid_params,
                        upstream_image_ref_count=1,
                        has_explicit_characters=bool(getattr(deps, "explicit_character_ids", None)),
                        remaining_budget_cny=deps.cost.remaining_cny,
                        dashscope_enabled=(
                            bool(_m_set_ev.dashscope_api_key and _m_set_ev.dashscope_base_url)
                            if _m_set_ev is not None
                            else None
                        ),
                        dashscope_key_enabled=bool(_m_set_ev and _m_set_ev.dashscope_api_key),
                        ark_enabled=(
                            bool(_m_set_ev.volcengine_ark_api_key)
                            if _m_set_ev is not None
                            else None
                        ),
                        minimax_enabled=bool(
                            _m_set_ev and getattr(_m_set_ev, "minimax_api_key", "")
                        ),
                        kling_enabled=bool(
                            _m_set_ev
                            and (
                                getattr(_m_set_ev, "kling_api_key", "")
                                or (
                                    getattr(_m_set_ev, "kling_access_key", "")
                                    and getattr(_m_set_ev, "kling_secret_key", "")
                                )
                            )
                        ),
                    )
                    ev_is_auto = True
                if vid_model:
                    clamp_video_params_for_model(vid_model, vid_params)

                v_cw, v_ch = _estimate_node_dimensions("video", vid_params)
                vpx, vpy = _compute_semantic_position(
                    placement="right_of",
                    anchor_node=frame_nd,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=[],
                    point_anchor=None,
                    viewport_rect=deps.viewport_rect,
                    node_w=v_cw,
                    node_h=v_ch,
                )
                badge_vid = MODALITY_BADGES["video"]
                vid_cfg: dict[str, Any] = {
                    "prompt": vid_prompt,
                    "params": vid_params,
                    "model": vid_model,
                    "locked": False,
                    "agent_name": badge_vid["name"],
                    "agent_color": badge_vid["color"],
                    "agent_role": badge_vid["role_label"],
                }
                if ev_is_auto:
                    vid_cfg["model_source"] = "auto"

                vid_nd = CanvasNode(
                    id=generate_id("nod"),
                    canvas_id=deps.canvas_id,
                    node_type="video",
                    title=vid_title,
                    status="idle",
                    execution_mode="agent",
                    position_x=vpx,
                    position_y=vpy,
                    width=v_cw,
                    height=v_ch,
                    config=vid_cfg,
                    output={},
                    summary="",
                    version=1,
                )
                db.add(vid_nd)
                all_nodes.append(vid_nd)
                by_id[vid_nd.id] = vid_nd
                batch_created_nids.add(vid_nd.id)
                _record_op_node(idx, vid_nd.id)
                al_ev = deps.aliases.register_node(vid_nd, ref=ref_ev)
                if ref_ev:
                    deps.aliases.bind_ref(ref_ev, vid_nd.id)
                upserted_nodes[vid_nd.id] = vid_nd
                _touch(vid_nd.id)
                _create_edge_internal(
                    frame_nd.id, vid_nd.id, edge_meta={"slot": "first_frame"}
                )
                _auto_enroll_derived_node(frame_nd, vid_nd, placement_ev)
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": vid_nd.id, "title": vid_nd.title}
                )
                degrade_ev_note = (
                    "（当前未配置支持原生延长的引擎，已自动降级为尾帧接续模式）"
                    if bool(s_res.get("degraded_from_native"))
                    else ""
                )
                results_lines.append(
                    f"#{idx + 1} 已搭建视频续拍链路{degrade_ev_note}：尾帧 {al_ef}「{frame_title}」"
                    f" --[first_frame]--> 续拍视频 {al_ev}「{vid_title}」"
                    f"（可立即调用 generate(target='{al_ev}') 启动续拍生成）"
                )
                summary_tags.append("视频续拍")

            elif op_name == "audio_clip":
                s_res = staged_media.get(idx)
                if not s_res or not s_res.get("ok"):
                    err_msg = (s_res or {}).get("error") or "音频后期预处理失败"
                    tag = "拒绝" if (s_res or {}).get("refused") else "失败"
                    results_lines.append(f"#{idx + 1} audio_clip {tag}: {err_msg}")
                    continue

                ref_ac = str(raw_op.get("ref") or "").strip() or None
                placement_ac = str(raw_op.get("placement") or "right_of").strip().lower()

                if s_res["mode"] == "concat":
                    src_nodes_cat: list[CanvasNode] = []
                    for tok_cat in list(s_res.get("target_tokens") or []):
                        cand_c = _resolve_node(str(tok_cat))
                        if (
                            cand_c is not None
                            and not is_group_node(cand_c)
                            and cand_c.node_type == "audio"
                        ):
                            src_nodes_cat.append(cand_c)
                    if not src_nodes_cat:
                        unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                        results_lines.append(f"#{idx + 1} audio_clip 失败: 待拼接音频节点不存在")
                        continue
                    anchor_cat = src_nodes_cat[0]
                    stored_cat = s_res["stored"]
                    cat_mime = str(s_res["mime_type"])
                    cat_dur = float(s_res["duration"])
                    aw_card, ah_card = get_node_dimensions(anchor_cat)
                    px, py = _compute_semantic_position(
                        placement=None if not raw_op.get("placement") else placement_ac,
                        anchor_node=anchor_cat if raw_op.get("placement") else None,
                        nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                        selected_ids=[],
                        point_anchor=None,
                        viewport_rect=deps.viewport_rect,
                        node_w=aw_card,
                        node_h=ah_card,
                        modality="audio",
                        upstream_nodes=src_nodes_cat,
                    )
                    new_aid = generate_id("nod")
                    a_title = (
                        str(raw_op.get("title") or "").strip()[:200]
                        or f"{anchor_cat.title} 等{len(src_nodes_cat)}段合并参考音"
                    )
                    ast = Asset(
                        id=generate_id("ast"),
                        canvas_id=deps.canvas_id,
                        media_type="audio",
                        storage_provider=stored_cat.provider,
                        object_key=stored_cat.object_key,
                        public_url=stored_cat.public_url,
                        thumbnail_url=None,
                        mime_type=cat_mime,
                        file_size=stored_cat.size,
                        meta={
                            "user_id": deps.requester_user_id or canvas.user_id,
                            "source_node_id": new_aid,
                            "title": a_title,
                            "saved": False,
                        },
                    )
                    db.add(ast)
                    now_iso = datetime.now(UTC).isoformat()
                    inherited_cat_purpose_c = next(
                        (
                            p
                            for s_nd in src_nodes_cat
                            if (p := _extract_audio_purpose_from_node(s_nd))
                        ),
                        "",
                    )
                    base_out = {
                        "url": stored_cat.public_url,
                        "object_key": stored_cat.object_key,
                        "asset_id": ast.id,
                        "mime_type": cat_mime,
                        "size_bytes": stored_cat.size,
                        "duration": cat_dur,
                        **(
                            {"purpose": inherited_cat_purpose_c}
                            if inherited_cat_purpose_c
                            else {}
                        ),
                    }
                    badge_aud = MODALITY_BADGES["audio"]
                    aud_nd = CanvasNode(
                        id=new_aid,
                        canvas_id=deps.canvas_id,
                        node_type="audio",
                        title=a_title,
                        status="done",
                        execution_mode="agent",
                        position_x=px,
                        position_y=py,
                        width=aw_card,
                        height=ah_card,
                        config={
                            "prompt": a_title,
                            "params": (
                                {"purpose": inherited_cat_purpose_c}
                                if inherited_cat_purpose_c
                                else {}
                            ),
                            "model": None,
                            "locked": False,
                            "agent_name": badge_aud["name"],
                            "agent_color": badge_aud["color"],
                            "agent_role": badge_aud["role_label"],
                        },
                        output={
                            **base_out,
                            "active_version": 1,
                            "versions": [
                                {
                                    "version": 1,
                                    "prompt": a_title,
                                    "created_at": now_iso,
                                    **base_out,
                                }
                            ],
                            "error": None,
                        },
                        summary=f"{a_title} ({cat_dur}s)"[:110],
                        version=1,
                    )
                    db.add(aud_nd)
                    all_nodes.append(aud_nd)
                    by_id[aud_nd.id] = aud_nd
                    batch_created_nids.add(aud_nd.id)
                    _record_op_node(idx, aud_nd.id)
                    al_new_a = deps.aliases.register_node(aud_nd, ref=ref_ac)
                    if ref_ac:
                        deps.aliases.bind_ref(ref_ac, aud_nd.id)
                    upserted_nodes[aud_nd.id] = aud_nd
                    _touch(aud_nd.id)
                    seen_src_cat_ids: set[str] = set()
                    for src_c in src_nodes_cat:
                        if src_c.id not in seen_src_cat_ids:
                            seen_src_cat_ids.add(src_c.id)
                            _create_edge_internal(
                                src_c.id, aud_nd.id, edge_meta={"relation": "derived"}
                            )
                    src_cat_grps = [
                        _find_containing_group(u.id, all_nodes, removed_node_ids)
                        for u in src_nodes_cat
                    ]
                    if (
                        src_cat_grps
                        and src_cat_grps[0] is not None
                        and all(g is not None and g.id == src_cat_grps[0].id for g in src_cat_grps)
                    ):
                        _auto_enroll_derived_node(anchor_cat, aud_nd, placement_ac)
                    new_changeset_entries.append(
                        {
                            "kind": "create_asset",
                            "asset_id": ast.id,
                            "linked_node_id": aud_nd.id,
                            "created_storage_object": True,
                        }
                    )
                    new_changeset_entries.append(
                        {"kind": "create_node", "node_id": aud_nd.id, "title": aud_nd.title}
                    )
                    results_lines.append(
                        f"#{idx + 1} 已拼接 {len(src_nodes_cat)} 段音频为新节点 "
                        f"{al_new_a}「{a_title}」({cat_dur}s，可直接作为单一参考音连入配音节点)"
                    )
                    summary_tags.append("拼接音频")
                    continue

                target = _resolve_node(str(raw_op.get("target") or ""))
                expected_ac_src_type = "video" if s_res["mode"] == "extract_audio" else "audio"
                if (
                    target is None
                    or is_group_node(target)
                    or target.node_type != expected_ac_src_type
                ):
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    err_src_lbl = "视频" if expected_ac_src_type == "video" else "音频"
                    results_lines.append(
                        f"#{idx + 1} audio_clip 失败: 目标{err_src_lbl}节点不存在"
                    )
                    continue

                if s_res["mode"] == "extract_audio":
                    stored_ea = s_res["stored"]
                    ea_mime = str(s_res["mime_type"])
                    ea_dur = float(s_res["duration"])
                    ea_fmt_lbl = str(s_res.get("output_format") or "wav").upper()
                    src_is_uploaded_ea = _is_node_upload_sourced(target)
                    aw_ea, ah_ea = _estimate_node_dimensions("audio")
                    px_ea, py_ea = _compute_header_aware_semantic_position(
                        placement=placement_ac,
                        anchor_node=target,
                        nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                        selected_ids=[],
                        point_anchor=None,
                        viewport_rect=deps.viewport_rect,
                        node_w=aw_ea,
                        node_h=ah_ea,
                    )
                    new_ea_id = generate_id("nod")
                    ea_title = (
                        str(raw_op.get("title") or "").strip()[:200]
                        or f"{target.title} · 提取音轨"
                    )
                    ast_ea = Asset(
                        id=generate_id("ast"),
                        canvas_id=deps.canvas_id,
                        media_type="audio",
                        storage_provider=stored_ea.provider,
                        object_key=stored_ea.object_key,
                        public_url=stored_ea.public_url,
                        thumbnail_url=None,
                        mime_type=ea_mime,
                        file_size=stored_ea.size,
                        meta={
                            "user_id": deps.requester_user_id or canvas.user_id,
                            "source_node_id": new_ea_id,
                            "title": ea_title,
                            "saved": False,
                            **(
                                {"source": "upload", "is_uploaded": True}
                                if src_is_uploaded_ea
                                else {}
                            ),
                        },
                    )
                    db.add(ast_ea)
                    now_iso_ea = datetime.now(UTC).isoformat()
                    badge_aud_ea = MODALITY_BADGES["audio"]
                    base_out_ea: dict[str, Any] = {
                        "url": stored_ea.public_url,
                        "object_key": stored_ea.object_key,
                        "asset_id": ast_ea.id,
                        "mime_type": ea_mime,
                        "size_bytes": stored_ea.size,
                        "duration": ea_dur,
                    }
                    aud_cfg_ea: dict[str, Any] = {
                        "prompt": ea_title,
                        "params": {"purpose": "voice"},
                        "model": None,
                        "locked": False,
                        "agent_name": badge_aud_ea["name"],
                        "agent_color": badge_aud_ea["color"],
                        "agent_role": badge_aud_ea["role_label"],
                    }
                    aud_ver_ea: dict[str, Any] = {
                        "version": 1,
                        "prompt": ea_title,
                        "created_at": now_iso_ea,
                        **base_out_ea,
                    }
                    aud_out_ea: dict[str, Any] = {
                        **base_out_ea,
                        "active_version": 1,
                        "versions": [aud_ver_ea],
                        "error": None,
                    }
                    if src_is_uploaded_ea:
                        _stamp_upload_provenance(
                            aud_cfg_ea, aud_out_ea, [aud_ver_ea], clear_model=True
                        )
                    aud_nd_ea = CanvasNode(
                        id=new_ea_id,
                        canvas_id=deps.canvas_id,
                        node_type="audio",
                        title=ea_title,
                        status="done",
                        execution_mode="agent",
                        position_x=px_ea,
                        position_y=py_ea,
                        width=aw_ea,
                        height=ah_ea,
                        config=aud_cfg_ea,
                        output=aud_out_ea,
                        summary=f"提取自「{target.title}」纯音轨 ({ea_dur}s · {ea_fmt_lbl})"[:110],
                        version=1,
                    )
                    db.add(aud_nd_ea)
                    all_nodes.append(aud_nd_ea)
                    by_id[aud_nd_ea.id] = aud_nd_ea
                    batch_created_nids.add(aud_nd_ea.id)
                    _record_op_node(idx, aud_nd_ea.id)
                    al_ea = deps.aliases.register_node(aud_nd_ea, ref=ref_ac)
                    if ref_ac:
                        deps.aliases.bind_ref(ref_ac, aud_nd_ea.id)
                    upserted_nodes[aud_nd_ea.id] = aud_nd_ea
                    _touch(aud_nd_ea.id)
                    _create_edge_internal(
                        target.id, aud_nd_ea.id, edge_meta={"relation": "derived"}
                    )
                    _auto_enroll_derived_node(target, aud_nd_ea, placement_ac)
                    new_changeset_entries.append(
                        {
                            "kind": "create_asset",
                            "asset_id": ast_ea.id,
                            "linked_node_id": aud_nd_ea.id,
                            "created_storage_object": True,
                        }
                    )
                    new_changeset_entries.append(
                        {"kind": "create_node", "node_id": aud_nd_ea.id, "title": aud_nd_ea.title}
                    )
                    results_lines.append(
                        f"#{idx + 1} 已从视频提取纯音频节点 {al_ea}「{ea_title}」"
                        f"({ea_dur}s · {ea_fmt_lbl}，可直接作为参考音连入声音复刻/配音节点)"
                    )
                    summary_tags.append("提取音轨")
                    continue

                if s_res["mode"] == "extract_subtitles":
                    srt_text = str(s_res["srt_text"])
                    sub_dur = float(s_res["duration"])
                    sub_title = (
                        str(raw_op.get("title") or "").strip()[:200]
                        or f"{target.title} · 字幕"
                    )
                    sub_w, sub_h = _estimate_node_dimensions("text", None, srt_text)
                    px, py = _compute_semantic_position(
                        placement=str(raw_op.get("placement") or "below").strip().lower(),
                        anchor_node=target,
                        nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                        selected_ids=[],
                        point_anchor=None,
                        viewport_rect=deps.viewport_rect,
                        node_w=sub_w,
                        node_h=sub_h,
                    )
                    badge_txt = MODALITY_BADGES["text"]
                    now_iso = datetime.now(UTC).isoformat()
                    sub_nd = CanvasNode(
                        id=generate_id("nod"),
                        canvas_id=deps.canvas_id,
                        node_type="text",
                        title=sub_title,
                        status="done",
                        execution_mode="agent",
                        position_x=px,
                        position_y=py,
                        width=sub_w,
                        height=sub_h,
                        config={
                            "prompt": sub_title,
                            "params": {},
                            "model": None,
                            "locked": False,
                            "agent_name": badge_txt["name"],
                            "agent_color": badge_txt["color"],
                            "agent_role": badge_txt["role_label"],
                        },
                        output={
                            "text": srt_text,
                            "mime_type": "text/srt",
                            "duration": sub_dur,
                            "active_version": 1,
                            "versions": [
                                {
                                    "version": 1,
                                    "text": srt_text,
                                    "prompt": sub_title,
                                    "created_at": now_iso,
                                }
                            ],
                            "error": None,
                        },
                        summary=srt_text.replace("\n", " ")[:110],
                        version=1,
                    )
                    db.add(sub_nd)
                    all_nodes.append(sub_nd)
                    by_id[sub_nd.id] = sub_nd
                    batch_created_nids.add(sub_nd.id)
                    _record_op_node(idx, sub_nd.id)
                    al_sub = deps.aliases.register_node(sub_nd, ref=ref_ac)
                    if ref_ac:
                        deps.aliases.bind_ref(ref_ac, sub_nd.id)
                    upserted_nodes[sub_nd.id] = sub_nd
                    _touch(sub_nd.id)
                    _create_edge_internal(target.id, sub_nd.id)
                    _auto_enroll_derived_node(
                        target,
                        sub_nd,
                        str(raw_op.get("placement") or "below").strip().lower(),
                    )
                    new_changeset_entries.append(
                        {"kind": "create_node", "node_id": sub_nd.id, "title": sub_nd.title}
                    )
                    results_lines.append(
                        f"#{idx + 1} 已提取字幕节点 {al_sub}「{sub_title}」（时长 {sub_dur}s）"
                    )
                    summary_tags.append("提取字幕")
                else:
                    stored_a = s_res["stored"]
                    a_mime = str(s_res["mime_type"])
                    a_dur = float(s_res["duration"])
                    save_new_ac = bool(s_res["save_as_new"])
                    applied_ops_ac = [str(x) for x in (s_res.get("applied_ops") or []) if str(x)]
                    applied_suffix_ac = (
                        f"，已应用：{' / '.join(applied_ops_ac)}" if applied_ops_ac else ""
                    )

                    if not save_new_ac:
                        err = await _check_node_writable(target, deps)
                        if err:
                            unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                            results_lines.append(f"#{idx + 1} audio_clip 拒绝: {err}")
                            continue
                        before_snap = _node_snapshot(target)
                        before_out_copy = copy.deepcopy(dict(target.output or {}))
                        before_ver_num = int(target.version or 1)

                        ast = Asset(
                            id=generate_id("ast"),
                            canvas_id=deps.canvas_id,
                            media_type="audio",
                            storage_provider=stored_a.provider,
                            object_key=stored_a.object_key,
                            public_url=stored_a.public_url,
                            thumbnail_url=None,
                            mime_type=a_mime,
                            file_size=stored_a.size,
                            meta={
                                "user_id": deps.requester_user_id or canvas.user_id,
                                "source_node_id": target.id,
                                "title": target.title,
                                "saved": False,
                            },
                        )
                        db.add(ast)

                        out = dict(target.output or {})
                        versions = list(out.get("versions") or [])
                        next_ver = (
                            max(
                                int(target.version or 0),
                                *(_safe_int(v.get("version"), 0) for v in versions),
                                0,
                            )
                            + 1
                        )
                        ver_item = {
                            "version": next_ver,
                            "url": stored_a.public_url,
                            "object_key": stored_a.object_key,
                            "asset_id": ast.id,
                            "mime_type": a_mime,
                            "size_bytes": stored_a.size,
                            "duration": a_dur,
                            "prompt": str((target.config or {}).get("prompt") or target.title),
                            "created_at": datetime.now(UTC).isoformat(),
                        }
                        versions.append(ver_item)
                        out.update(
                            {
                                "url": stored_a.public_url,
                                "object_key": stored_a.object_key,
                                "asset_id": ast.id,
                                "mime_type": a_mime,
                                "size_bytes": stored_a.size,
                                "duration": a_dur,
                                "active_version": next_ver,
                                "versions": versions,
                                "error": None,
                            }
                        )
                        out.pop("media_caption", None)
                        out.pop("media_caption_url", None)
                        out.pop("media_caption_source", None)
                        if _is_node_upload_sourced(target):
                            t_cfg_ac = dict(target.config or {})
                            _stamp_upload_provenance(t_cfg_ac, out, [ver_item], clear_model=False)
                            target.config = t_cfg_ac
                            flag_modified(target, "config")
                        target.output = out
                        target.version = next_ver
                        target.status = "done"
                        target.summary = f"{target.title} · 精修 ({a_dur}s)"[:110]
                        flag_modified(target, "output")
                        if ref_ac:
                            deps.aliases.bind_ref(ref_ac, target.id)
                        _record_op_node(idx, target.id)
                        upserted_nodes[target.id] = target
                        _touch(target.id)
                        new_changeset_entries.append(
                            {
                                "kind": "create_asset",
                                "asset_id": ast.id,
                                "linked_node_id": target.id,
                                "created_storage_object": True,
                            }
                        )
                        new_changeset_entries.append(
                            {
                                "kind": "update_node",
                                "node_id": target.id,
                                "title": target.title,
                                "before": before_snap,
                                "before_output": before_out_copy,
                                "before_version": before_ver_num,
                            }
                        )
                        al_a = deps.aliases.alias_of(target.id)
                        results_lines.append(
                            f"#{idx + 1} 已完成音频精修 {al_a}「{target.title}」"
                            f"(v{next_ver} · {a_dur}s{applied_suffix_ac})"
                        )
                    else:
                        aw_card, ah_card = get_node_dimensions(target)
                        px, py = _compute_semantic_position(
                            placement=placement_ac,
                            anchor_node=target,
                            nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                            selected_ids=[],
                            point_anchor=None,
                            viewport_rect=deps.viewport_rect,
                            node_w=aw_card,
                            node_h=ah_card,
                        )
                        new_aid = generate_id("nod")
                        a_title = (
                            str(raw_op.get("title") or "").strip()[:200]
                            or f"{target.title} · 剪辑"
                        )
                        ast = Asset(
                            id=generate_id("ast"),
                            canvas_id=deps.canvas_id,
                            media_type="audio",
                            storage_provider=stored_a.provider,
                            object_key=stored_a.object_key,
                            public_url=stored_a.public_url,
                            thumbnail_url=None,
                            mime_type=a_mime,
                            file_size=stored_a.size,
                            meta={
                                "user_id": deps.requester_user_id or canvas.user_id,
                                "source_node_id": new_aid,
                                "title": a_title,
                                "saved": False,
                            },
                        )
                        db.add(ast)
                        now_iso = datetime.now(UTC).isoformat()
                        inherited_proc_purpose_c = _heal_legacy_audio_purpose(
                            _extract_audio_purpose_from_node(target),
                            a_title,
                        )
                        base_out = {
                            "url": stored_a.public_url,
                            "object_key": stored_a.object_key,
                            "asset_id": ast.id,
                            "mime_type": a_mime,
                            "size_bytes": stored_a.size,
                            "duration": a_dur,
                            **(
                                {"purpose": inherited_proc_purpose_c}
                                if inherited_proc_purpose_c
                                else {}
                            ),
                        }
                        aud_cfg_new: dict[str, Any] = {
                            **copy.deepcopy(dict(target.config or {})),
                            "prompt": a_title,
                            "locked": False,
                        }
                        new_cfg_params = dict(aud_cfg_new.get("params") or {})
                        if inherited_proc_purpose_c:
                            new_cfg_params["purpose"] = inherited_proc_purpose_c
                        aud_cfg_new["params"] = new_cfg_params
                        aud_ver_new: dict[str, Any] = {
                            "version": 1,
                            "prompt": a_title,
                            "created_at": now_iso,
                            **base_out,
                        }
                        aud_out_new: dict[str, Any] = {
                            **base_out,
                            "active_version": 1,
                            "versions": [aud_ver_new],
                            "error": None,
                        }
                        if _is_node_upload_sourced(target):
                            _stamp_upload_provenance(
                                aud_cfg_new, aud_out_new, [aud_ver_new], clear_model=True
                            )
                        aud_nd = CanvasNode(
                            id=new_aid,
                            canvas_id=deps.canvas_id,
                            node_type="audio",
                            title=a_title,
                            status="done",
                            execution_mode="agent",
                            position_x=px,
                            position_y=py,
                            width=aw_card,
                            height=ah_card,
                            config=aud_cfg_new,
                            output=aud_out_new,
                            summary=f"{a_title} ({a_dur}s)"[:110],
                            version=1,
                        )
                        db.add(aud_nd)
                        all_nodes.append(aud_nd)
                        by_id[aud_nd.id] = aud_nd
                        batch_created_nids.add(aud_nd.id)
                        _record_op_node(idx, aud_nd.id)
                        al_new_a = deps.aliases.register_node(aud_nd, ref=ref_ac)
                        if ref_ac:
                            deps.aliases.bind_ref(ref_ac, aud_nd.id)
                        upserted_nodes[aud_nd.id] = aud_nd
                        _touch(aud_nd.id)
                        _create_edge_internal(
                            target.id, aud_nd.id, edge_meta={"relation": "derived"}
                        )
                        _auto_enroll_derived_node(target, aud_nd, placement_ac)
                        new_changeset_entries.append(
                            {
                                "kind": "create_asset",
                                "asset_id": ast.id,
                                "linked_node_id": aud_nd.id,
                                "created_storage_object": True,
                            }
                        )
                        new_changeset_entries.append(
                            {"kind": "create_node", "node_id": aud_nd.id, "title": aud_nd.title}
                        )
                        results_lines.append(
                            f"#{idx + 1} 已派生音频剪辑节点 {al_new_a}「{a_title}」({a_dur}s{applied_suffix_ac})"
                        )
                    summary_tags.append("音频剪辑")

            elif op_name in ("image_studio_prompt", "multi_angle", "relight", "erase", "cutout") or (
                op_name == "image_process"
                and isinstance(staged_media.get(idx), dict)
                and bool(staged_media[idx].get("is_prompt_studio"))
            ):
                if op_name == "image_studio_prompt":
                    eff_ps_mode = str(raw_op.get("mode") or "multi_angle").strip().lower()
                elif op_name == "image_process":
                    eff_ps_mode = str((staged_media.get(idx) or {}).get("mode") or "multi_angle").strip().lower()
                else:
                    eff_ps_mode = op_name
                if eff_ps_mode not in IMAGE_STUDIO_PROMPT_MODES:
                    results_lines.append(
                        f"#{idx + 1} {op_name} 失败: 不支持的图像工坊提示模式 {eff_ps_mode}，"
                        f"合法模式为: {', '.join(sorted(IMAGE_STUDIO_PROMPT_MODES))}"
                    )
                    continue
                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target) or target.node_type != "image":
                    hint = _format_missing_node_hint(
                        raw_op.get("target"),
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=False,
                    )
                    results_lines.append(f"#{idx + 1} {op_name} 失败: 未找到目标图片节点{hint}")
                    continue

                studio_title, studio_prompt, studio_params = _build_image_studio_prompt_spec(
                    eff_ps_mode, target, raw_op
                )
                ref_ps = str(raw_op.get("ref") or "").strip() or None
                placement_ps = str(raw_op.get("placement") or "right_of").strip().lower()

                raw_ps_m = raw_op.get("model")
                ps_model, ps_m_err = normalize_node_model_spec("image", raw_ps_m)
                if ps_m_err is not None:
                    results_lines.append(f"#{idx + 1} {op_name} 失败: {ps_m_err}")
                    continue
                ps_is_auto = False
                _m_set_ps = getattr(getattr(deps, "models", None), "settings", None)
                if eff_ps_mode == "cutout":
                    if (
                        not deps.allow_sandbox
                        and _m_set_ps is not None
                        and not bool(getattr(_m_set_ps, "volcengine_ark_api_key", ""))
                    ):
                        results_lines.append(
                            f"#{idx + 1} {op_name} 失败: 透明抠图（cutout）依赖火山方舟 Seedream 5.5 "
                            "专属透明通道能力，当前未配置火山方舟 API Key；"
                            "请提示用户在「个人设置 → 模型服务配置」中补充火山方舟 Key"
                        )
                        continue
                    # Seedream 5.0 Pro/Flash do NOT support RGB cutout; always route cutout to Seedream 5.5!
                    ps_model = "volcengine:doubao-seedream-5-5-261028"
                    ps_is_auto = False
                if ps_model is not None and eff_ps_mode != "cutout":
                    ps_model, ps_guarded = enforce_economy_tier_model_guard(
                        "image",
                        ps_model,
                        media_tier=getattr(deps, "media_tier", "auto"),
                        user_text=deps.latest_user_text or deps.goal,
                        params=studio_params,
                        prompt=studio_prompt,
                    )
                    if ps_guarded:
                        ps_is_auto = True
                if ps_model is None:
                    ps_model = resolve_smart_default_node_model(
                        "image",
                        media_tier=getattr(deps, "media_tier", "auto"),
                        user_text=deps.latest_user_text or deps.goal,
                        title=studio_title,
                        prompt=studio_prompt,
                        params=studio_params,
                        upstream_image_ref_count=1,
                        has_explicit_characters=bool(getattr(deps, "explicit_character_ids", None)),
                        is_refining_existing_output=True,
                        remaining_budget_cny=deps.cost.remaining_cny,
                        dashscope_enabled=(
                            bool(_m_set_ps.dashscope_api_key and _m_set_ps.dashscope_base_url)
                            if _m_set_ps is not None
                            else None
                        ),
                        dashscope_audio_enabled=(
                            bool(_m_set_ps.dashscope_api_key) if _m_set_ps is not None else None
                        ),
                        dashscope_key_enabled=bool(_m_set_ps and _m_set_ps.dashscope_api_key),
                        ark_enabled=(
                            bool(_m_set_ps.volcengine_ark_api_key)
                            if _m_set_ps is not None
                            else None
                        ),
                        minimax_enabled=bool(
                            _m_set_ps and getattr(_m_set_ps, "minimax_api_key", "")
                        ),
                        kling_enabled=bool(
                            _m_set_ps
                            and (
                                getattr(_m_set_ps, "kling_api_key", "")
                                or (
                                    getattr(_m_set_ps, "kling_access_key", "")
                                    and getattr(_m_set_ps, "kling_secret_key", "")
                                )
                            )
                        ),
                    )
                    ps_is_auto = True

                # Studio image edits inherit source image aspect ratio and never get hijacked by global bible ratio
                ps_w, ps_h = _estimate_node_dimensions(
                    "image",
                    studio_params,
                    default_ratio="16:9" if eff_ps_mode == "outpaint" else None,
                )
                px_ps, py_ps = _compute_semantic_position(
                    placement=placement_ps,
                    anchor_node=target,
                    nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                    selected_ids=[],
                    point_anchor=None,
                    viewport_rect=deps.viewport_rect,
                    node_w=ps_w,
                    node_h=ps_h,
                )
                badge_img = MODALITY_BADGES["image"]
                ps_cfg: dict[str, Any] = {
                    "prompt": studio_prompt,
                    "params": studio_params,
                    "model": ps_model,
                    "locked": False,
                    "agent_name": badge_img["name"],
                    "agent_color": badge_img["color"],
                    "agent_role": badge_img["role_label"],
                }
                if ps_is_auto:
                    ps_cfg["model_source"] = "auto"

                ps_nd = CanvasNode(
                    id=generate_id("nod"),
                    canvas_id=deps.canvas_id,
                    node_type="image",
                    title=studio_title,
                    status="idle",
                    execution_mode="agent",
                    position_x=px_ps,
                    position_y=py_ps,
                    width=ps_w,
                    height=ps_h,
                    config=ps_cfg,
                    output={},
                    summary="",
                    version=1,
                )
                db.add(ps_nd)
                all_nodes.append(ps_nd)
                by_id[ps_nd.id] = ps_nd
                batch_created_nids.add(ps_nd.id)
                _record_op_node(idx, ps_nd.id)
                al_ps = deps.aliases.register_node(ps_nd, ref=ref_ps)
                if ref_ps:
                    deps.aliases.bind_ref(ref_ps, ps_nd.id)
                upserted_nodes[ps_nd.id] = ps_nd
                _touch(ps_nd.id)
                _create_edge_internal(target.id, ps_nd.id, edge_meta={"slot": "reference"})
                _auto_enroll_derived_node(target, ps_nd, placement_ps)
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": ps_nd.id, "title": ps_nd.title}
                )
                mode_cn = {
                    "multi_angle": "多角度重拍",
                    "relight": "AI 重打光",
                    "erase": "智能擦除",
                    "cutout": "透明抠图",
                    "outpaint": "智能扩图",
                }.get(eff_ps_mode, eff_ps_mode)
                results_lines.append(
                    f"#{idx + 1} 已创建图像工坊[{mode_cn}]节点 {al_ps}「{studio_title}」"
                    f"并关联原图参考线（可立即调用 generate(target='{al_ps}') 执行生成）"
                )
                summary_tags.append(mode_cn)

            elif op_name == "image_process":
                from app.services.image_studio import parse_grid_spec

                s_res = staged_media.get(idx)
                if not s_res or not s_res.get("ok"):
                    err_msg = (s_res or {}).get("error") or "图像工坊预处理失败"
                    tag = "拒绝" if (s_res or {}).get("refused") else "失败"
                    results_lines.append(f"#{idx + 1} image_process {tag}: {err_msg}")
                    continue

                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target) or target.node_type != "image":
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(f"#{idx + 1} image_process 失败: 目标图片节点不存在")
                    continue

                im_mode = str(s_res["mode"])
                tiles = list(s_res["tiles"])
                ref_ip = str(raw_op.get("ref") or "").strip() or None
                refs_ip = _as_str_list(raw_op.get("refs"))
                group_ref_ip = str(raw_op.get("group_ref") or "").strip() or None
                save_new_ip = bool(s_res["save_as_new"])
                src_is_uploaded_ip = _is_node_upload_sourced(target)

                if im_mode == "split_grid":
                    tile_refs_c, eff_group_ref_c = _resolve_split_grid_refs(
                        ref_ip, refs_ip, group_ref_ip
                    )
                    rows_g, cols_g = parse_grid_spec(str(s_res["grid"]))
                    t0_ratio = _infer_ratio_bucket(tiles[0]["width"], tiles[0]["height"])
                    tile_cw, tile_ch = _estimate_node_dimensions("image", {"ratio": t0_ratio})
                    grid_span_w = cols_g * tile_cw + max(0, cols_g - 1) * GAP_X + GROUP_PAD_X * 2
                    grid_span_h = (
                        rows_g * tile_ch
                        + max(0, rows_g - 1) * GAP_Y
                        + GROUP_PAD_TOP
                        + GROUP_PAD_BOTTOM
                    )

                    # Place outside parent group if `target` already belongs to a group (groups cannot nest!)
                    target_parent_grp = _find_containing_group(
                        target.id, all_nodes, removed_node_ids
                    )
                    anchor_for_grid = target_parent_grp if target_parent_grp is not None else target
                    ax_g, ay_g, aw_g, _ = (
                        (
                            float(anchor_for_grid.position_x),
                            float(anchor_for_grid.position_y),
                            *get_node_dimensions(anchor_for_grid),
                        )
                    )
                    desired_gx = ax_g + aw_g + (GROUP_GUTTER if target_parent_grp else GAP_X)
                    gx0, gy0 = _find_non_overlapping_pos(
                        desired_gx,
                        ay_g,
                        [n for n in all_nodes if n.id not in removed_node_ids],
                        w=grid_span_w,
                        h=grid_span_h,
                        prefer_axis="column",
                    )

                    badge_img = MODALITY_BADGES["image"]
                    tile_nodes: list[CanvasNode] = []
                    tile_alias_labels: list[str] = []
                    for t_i, t_info in enumerate(tiles):
                        r_idx, c_idx = divmod(t_i, cols_g)
                        stored_t = t_info["stored"]
                        tw_px, th_px = int(t_info["width"]), int(t_info["height"])
                        tmime = str(t_info["mime_type"])
                        t_ratio = _infer_ratio_bucket(tw_px, th_px)
                        t_nid = generate_id("nod")
                        t_title = f"{target.title} · 分镜 #{t_i + 1}"

                        ast = Asset(
                            id=generate_id("ast"),
                            canvas_id=deps.canvas_id,
                            media_type="image",
                            storage_provider=stored_t.provider,
                            object_key=stored_t.object_key,
                            public_url=stored_t.public_url,
                            thumbnail_url=stored_t.public_url,
                            mime_type=tmime,
                            file_size=stored_t.size,
                            meta={
                                "user_id": deps.requester_user_id or canvas.user_id,
                                "source_node_id": t_nid,
                                "title": t_title,
                                "saved": False,
                            },
                        )
                        db.add(ast)
                        now_iso = datetime.now(UTC).isoformat()
                        base_out = {
                            "url": stored_t.public_url,
                            "thumbnail_url": stored_t.public_url,
                            "object_key": stored_t.object_key,
                            "asset_id": ast.id,
                            "mime_type": tmime,
                            "size_bytes": stored_t.size,
                            "width": tw_px,
                            "height": th_px,
                            "ratio": t_ratio,
                        }
                        t_cfg_sg: dict[str, Any] = {
                            "prompt": t_title,
                            "params": {"ratio": t_ratio},
                            "model": None,
                            "locked": False,
                            "agent_name": badge_img["name"],
                            "agent_color": badge_img["color"],
                            "agent_role": badge_img["role_label"],
                        }
                        t_ver_sg: dict[str, Any] = {
                            "version": 1,
                            "prompt": t_title,
                            "created_at": now_iso,
                            **base_out,
                        }
                        t_out_sg: dict[str, Any] = {
                            **base_out,
                            "active_version": 1,
                            "versions": [t_ver_sg],
                            "error": None,
                        }
                        if src_is_uploaded_ip:
                            _stamp_upload_provenance(
                                t_cfg_sg, t_out_sg, [t_ver_sg], clear_model=True
                            )
                        t_nd = CanvasNode(
                            id=t_nid,
                            canvas_id=deps.canvas_id,
                            node_type="image",
                            title=t_title,
                            status="done",
                            execution_mode="agent",
                            position_x=round(gx0 + GROUP_PAD_X + c_idx * (tile_cw + GAP_X), 1),
                            position_y=round(gy0 + GROUP_PAD_TOP + r_idx * (tile_ch + GAP_Y), 1),
                            width=tile_cw,
                            height=tile_ch,
                            config=t_cfg_sg,
                            output=t_out_sg,
                            summary=f"宫格切分 {s_res['grid']} #{t_i + 1} ({tw_px}x{th_px})"[:110],
                            version=1,
                        )
                        db.add(t_nd)
                        all_nodes.append(t_nd)
                        by_id[t_nd.id] = t_nd
                        batch_created_nids.add(t_nd.id)
                        _record_op_node(idx, t_nd.id)
                        t_ref = tile_refs_c[t_i] if t_i < len(tile_refs_c) else None
                        al_t = deps.aliases.register_node(t_nd, ref=t_ref)
                        if t_ref:
                            deps.aliases.bind_ref(t_ref, t_nd.id)
                        upserted_nodes[t_nd.id] = t_nd
                        _touch(t_nd.id)
                        _create_edge_internal(target.id, t_nd.id)
                        tile_nodes.append(t_nd)
                        tile_alias_labels.append(al_t)
                        new_changeset_entries.append(
                            {
                                "kind": "create_asset",
                                "asset_id": ast.id,
                                "linked_node_id": t_nd.id,
                                "created_storage_object": True,
                            }
                        )
                        new_changeset_entries.append(
                            {"kind": "create_node", "node_id": t_nd.id, "title": t_nd.title}
                        )

                    # Wrap split tiles in a clean dedicated group!
                    grp_title_sg = (
                        str(raw_op.get("group_title") or "").strip()[:120]
                        or f"{target.title} · {s_res['grid']} 切分镜组"
                    )
                    sg_grp = CanvasNode(
                        id=generate_id("nod_grp"),
                        canvas_id=deps.canvas_id,
                        node_type="text",
                        title=grp_title_sg,
                        status="idle",
                        execution_mode="agent",
                        position_x=0.0,
                        position_y=0.0,
                        width=420.0,
                        height=320.0,
                        config={
                            "is_group": True,
                            "group_color": "blue",
                            "member_node_ids": [tn.id for tn in tile_nodes],
                        },
                        output={},
                        summary="",
                        version=1,
                    )
                    db.add(sg_grp)
                    all_nodes.append(sg_grp)
                    by_id[sg_grp.id] = sg_grp
                    batch_created_nids.add(sg_grp.id)
                    al_sg_grp = deps.aliases.register_node(sg_grp, ref=eff_group_ref_c)
                    if eff_group_ref_c:
                        deps.aliases.bind_ref(eff_group_ref_c, sg_grp.id)
                    pushed_sg = _recompute_group_bounds(
                        sg_grp,
                        by_id,
                        push_apart=True,
                        removed_ids=removed_node_ids,
                        on_before_push=_record_pushed_entity_before_once,
                        is_new_group=True,
                    )
                    upserted_nodes[sg_grp.id] = sg_grp
                    for pnd in pushed_sg:
                        upserted_nodes[pnd.id] = pnd
                    new_changeset_entries.append(
                        {"kind": "create_group", "node_id": sg_grp.id, "title": sg_grp.title}
                    )
                    results_lines.append(
                        f"#{idx + 1} 已按 {s_res['grid']} 宫格切分为 {len(tile_nodes)} 个图片节点"
                        f"（{', '.join(tile_alias_labels)}）并打组 {al_sg_grp}「{grp_title_sg}」"
                    )
                    summary_tags.append("宫格切图")
                else:
                    # `crop` or `resize`
                    t0 = tiles[0]
                    stored_img = t0["stored"]
                    iw_px, ih_px = int(t0["width"]), int(t0["height"])
                    imime = str(t0["mime_type"])
                    i_ratio = _infer_ratio_bucket(iw_px, ih_px)
                    card_w, card_h = _estimate_node_dimensions("image", {"ratio": i_ratio})
                    eff_ref = ref_ip or (refs_ip[0] if refs_ip else None)
                    placement_ip = str(raw_op.get("placement") or "right_of").strip().lower()

                    if not save_new_ip:
                        err = await _check_node_writable(target, deps)
                        if err:
                            unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                            results_lines.append(f"#{idx + 1} image_process 拒绝: {err}")
                            continue
                        before_snap = _node_snapshot(target)
                        before_out_copy = copy.deepcopy(dict(target.output or {}))
                        before_ver_num = int(target.version or 1)

                        ast = Asset(
                            id=generate_id("ast"),
                            canvas_id=deps.canvas_id,
                            media_type="image",
                            storage_provider=stored_img.provider,
                            object_key=stored_img.object_key,
                            public_url=stored_img.public_url,
                            thumbnail_url=stored_img.public_url,
                            mime_type=imime,
                            file_size=stored_img.size,
                            meta={
                                "user_id": deps.requester_user_id or canvas.user_id,
                                "source_node_id": target.id,
                                "title": target.title,
                                "saved": False,
                            },
                        )
                        db.add(ast)

                        out = dict(target.output or {})
                        versions = list(out.get("versions") or [])
                        next_ver = (
                            max(
                                int(target.version or 0),
                                *(_safe_int(v.get("version"), 0) for v in versions),
                                0,
                            )
                            + 1
                        )
                        ver_item = {
                            "version": next_ver,
                            "url": stored_img.public_url,
                            "thumbnail_url": stored_img.public_url,
                            "object_key": stored_img.object_key,
                            "asset_id": ast.id,
                            "mime_type": imime,
                            "size_bytes": stored_img.size,
                            "width": iw_px,
                            "height": ih_px,
                            "ratio": i_ratio,
                            "prompt": f"{target.title} ({im_mode})",
                            "created_at": datetime.now(UTC).isoformat(),
                        }
                        versions.append(ver_item)
                        out.update(
                            {
                                "url": stored_img.public_url,
                                "thumbnail_url": stored_img.public_url,
                                "object_key": stored_img.object_key,
                                "asset_id": ast.id,
                                "mime_type": imime,
                                "size_bytes": stored_img.size,
                                "width": iw_px,
                                "height": ih_px,
                                "ratio": i_ratio,
                                "active_version": next_ver,
                                "versions": versions,
                                "error": None,
                            }
                        )
                        out.pop("media_caption", None)
                        out.pop("media_caption_url", None)
                        out.pop("media_caption_source", None)
                        if src_is_uploaded_ip:
                            t_cfg_ip = dict(target.config or {})
                            _stamp_upload_provenance(t_cfg_ip, out, [ver_item], clear_model=False)
                            target.config = t_cfg_ip
                            flag_modified(target, "config")
                        target.output = out
                        target.width = card_w
                        target.height = card_h
                        target.version = next_ver
                        target.status = "done"
                        flag_modified(target, "output")
                        if eff_ref:
                            deps.aliases.bind_ref(eff_ref, target.id)
                        _record_op_node(idx, target.id)
                        upserted_nodes[target.id] = target
                        _touch(target.id)
                        parent_g = _find_containing_group(target.id, all_nodes, removed_node_ids)
                        if parent_g is not None:
                            _sync_group_bounds(parent_g, push_apart=True)
                        new_changeset_entries.append(
                            {
                                "kind": "create_asset",
                                "asset_id": ast.id,
                                "linked_node_id": target.id,
                                "created_storage_object": True,
                            }
                        )
                        new_changeset_entries.append(
                            {
                                "kind": "update_node",
                                "node_id": target.id,
                                "title": target.title,
                                "before": before_snap,
                                "before_output": before_out_copy,
                                "before_version": before_ver_num,
                            }
                        )
                        al_im = deps.aliases.alias_of(target.id)
                        results_lines.append(
                            f"#{idx + 1} 已完成图片 {im_mode} 更新 {al_im}「{target.title}」"
                            f"(v{next_ver} · {iw_px}x{ih_px})"
                        )
                    else:
                        px, py = _compute_semantic_position(
                            placement=placement_ip,
                            anchor_node=target,
                            nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                            selected_ids=[],
                            point_anchor=None,
                            viewport_rect=deps.viewport_rect,
                            node_w=card_w,
                            node_h=card_h,
                        )
                        new_iid = generate_id("nod")
                        mode_title_suffix = {
                            "crop": "裁切",
                            "resize": "缩放",
                            "relight": "重打光",
                        }.get(im_mode, im_mode)
                        new_ititle = (
                            str(raw_op.get("title") or "").strip()[:200]
                            or f"{target.title} · {mode_title_suffix}"
                        )
                        ast = Asset(
                            id=generate_id("ast"),
                            canvas_id=deps.canvas_id,
                            media_type="image",
                            storage_provider=stored_img.provider,
                            object_key=stored_img.object_key,
                            public_url=stored_img.public_url,
                            thumbnail_url=stored_img.public_url,
                            mime_type=imime,
                            file_size=stored_img.size,
                            meta={
                                "user_id": deps.requester_user_id or canvas.user_id,
                                "source_node_id": new_iid,
                                "title": new_ititle,
                                "saved": False,
                            },
                        )
                        db.add(ast)
                        now_iso = datetime.now(UTC).isoformat()
                        base_out = {
                            "url": stored_img.public_url,
                            "thumbnail_url": stored_img.public_url,
                            "object_key": stored_img.object_key,
                            "asset_id": ast.id,
                            "mime_type": imime,
                            "size_bytes": stored_img.size,
                            "width": iw_px,
                            "height": ih_px,
                            "ratio": i_ratio,
                        }
                        img_cfg_new: dict[str, Any] = {
                            **copy.deepcopy(dict(target.config or {})),
                            "prompt": new_ititle,
                            "params": {
                                **dict((target.config or {}).get("params") or {}),
                                "ratio": i_ratio,
                            },
                            "locked": False,
                        }
                        img_ver_new: dict[str, Any] = {
                            "version": 1,
                            "prompt": new_ititle,
                            "created_at": now_iso,
                            **base_out,
                        }
                        img_out_new: dict[str, Any] = {
                            **base_out,
                            "active_version": 1,
                            "versions": [img_ver_new],
                            "error": None,
                        }
                        if src_is_uploaded_ip:
                            _stamp_upload_provenance(
                                img_cfg_new, img_out_new, [img_ver_new], clear_model=True
                            )
                        img_nd = CanvasNode(
                            id=new_iid,
                            canvas_id=deps.canvas_id,
                            node_type="image",
                            title=new_ititle,
                            status="done",
                            execution_mode="agent",
                            position_x=px,
                            position_y=py,
                            width=card_w,
                            height=card_h,
                            config=img_cfg_new,
                            output=img_out_new,
                            summary=f"{new_ititle} ({iw_px}x{ih_px})"[:110],
                            version=1,
                        )
                        db.add(img_nd)
                        all_nodes.append(img_nd)
                        by_id[img_nd.id] = img_nd
                        batch_created_nids.add(img_nd.id)
                        _record_op_node(idx, img_nd.id)
                        al_new_i = deps.aliases.register_node(img_nd, ref=eff_ref)
                        if eff_ref:
                            deps.aliases.bind_ref(eff_ref, img_nd.id)
                        upserted_nodes[img_nd.id] = img_nd
                        _touch(img_nd.id)
                        _create_edge_internal(target.id, img_nd.id)
                        _auto_enroll_derived_node(target, img_nd, placement_ip)
                        new_changeset_entries.append(
                            {
                                "kind": "create_asset",
                                "asset_id": ast.id,
                                "linked_node_id": img_nd.id,
                                "created_storage_object": True,
                            }
                        )
                        new_changeset_entries.append(
                            {"kind": "create_node", "node_id": img_nd.id, "title": img_nd.title}
                        )
                        results_lines.append(
                            f"#{idx + 1} 已派生图片 {im_mode} 节点 {al_new_i}「{new_ititle}」({iw_px}x{ih_px})"
                        )
                    summary_tags.append("图像精修")

            elif op_name == "export_rough_cut":
                s_res = staged_media.get(idx)
                if not s_res or not s_res.get("ok"):
                    err_msg = (s_res or {}).get("error") or "分镜粗剪预处理失败"
                    results_lines.append(f"#{idx + 1} export_rough_cut 失败: {err_msg}")
                    continue

                stored_rc = s_res["stored"]
                rc_dur = float(s_res["duration"])
                rc_w, rc_h = int(s_res["width"]), int(s_res["height"])
                rc_ratio = str(s_res["ratio"])
                rc_res = str(s_res["resolution"])
                rc_clip_cnt = int(s_res["clip_count"])
                ref_rc = str(raw_op.get("ref") or "").strip() or None
                cut_title = (
                    str(raw_op.get("title") or "分镜粗剪成片").strip()[:200] or "分镜粗剪成片"
                )

                valid_clip_nodes: list[CanvasNode] = []
                seen_valid_clip_ids: set[str] = set()
                raw_clip_tokens = list(
                    s_res.get("clip_tokens")
                    if s_res.get("clip_tokens") is not None
                    else (s_res.get("clip_ids") or [])
                )
                clip_op_refs = list(s_res.get("clip_op_refs") or [])

                def _resolve_stage_c_media_ref(
                    tok: str | None, op_ref: tuple[int, int] | None
                ) -> CanvasNode | None:
                    tok_s = str(tok or "").strip()
                    nd_found: CanvasNode | None = None
                    if tok_s:
                        nd_found = (
                            by_id.get(tok_s)
                            if (tok_s in by_id and tok_s not in removed_node_ids)
                            else _resolve_node(tok_s)
                        )
                    if nd_found is None and op_ref is not None:
                        src_op_i, src_sub_i = op_ref
                        created_ids_i = stage_c_created_ids_by_op.get(src_op_i) or []
                        if 0 <= src_sub_i < len(created_ids_i):
                            cand_nid = created_ids_i[src_sub_i]
                            if cand_nid not in removed_node_ids:
                                nd_found = by_id.get(cand_nid)
                    return nd_found

                for i_ct, ctok in enumerate(raw_clip_tokens):
                    op_ref_i = clip_op_refs[i_ct] if i_ct < len(clip_op_refs) else None
                    cnd = _resolve_stage_c_media_ref(str(ctok or ""), op_ref_i)
                    if (
                        cnd is not None
                        and cnd.id not in removed_node_ids
                        and cnd.id not in seen_valid_clip_ids
                        and not is_group_node(cnd)
                        and cnd.node_type in ("video", "image")
                        and str((cnd.output or {}).get("url") or "").strip()
                    ):
                        seen_valid_clip_ids.add(cnd.id)
                        valid_clip_nodes.append(cnd)

                # Fallback: if clips came from a virtual/Stage-C group whose members had no explicit `ref`
                if len(valid_clip_nodes) < max(1, int(s_res.get("clip_count") or 1)):
                    grp_cands_rc: list[str] = []
                    if raw_op.get("group"):
                        grp_cands_rc.append(str(raw_op.get("group")))
                    grp_cands_rc.extend(
                        _as_str_list(
                            raw_op.get("video_targets")
                            if "video_targets" in raw_op
                            else raw_op.get("targets")
                        )
                    )
                    for gtok_rc in grp_cands_rc:
                        gnd_rc = _resolve_node(gtok_rc)
                        if gnd_rc is not None and is_group_node(gnd_rc):
                            m_vids: list[CanvasNode] = []
                            for mid_rc in list(dict(gnd_rc.config or {}).get("member_node_ids") or []):
                                mnd_rc = by_id.get(str(mid_rc))
                                if (
                                    mnd_rc is not None
                                    and mnd_rc.id not in removed_node_ids
                                    and mnd_rc.id not in seen_valid_clip_ids
                                    and not is_group_node(mnd_rc)
                                    and mnd_rc.node_type in ("video", "image")
                                    and str((mnd_rc.output or {}).get("url") or "").strip()
                                ):
                                    m_vids.append(mnd_rc)
                            for mnd_rc in _sort_storyboard_video_nodes(
                                m_vids, all_edges, removed_edge_ids
                            ):
                                seen_valid_clip_ids.add(mnd_rc.id)
                                valid_clip_nodes.append(mnd_rc)

                if len(valid_clip_nodes) < max(1, int(s_res.get("clip_count") or 1)):
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(
                        f"#{idx + 1} export_rough_cut 失败: 部分源视频分镜节点不存在或无权访问"
                    )
                    continue
                card_w, card_h = _estimate_node_dimensions("video", {"ratio": rc_ratio})
                if valid_clip_nodes:
                    desired_x = (
                        max(
                            float(v.position_x) + get_node_dimensions(v)[0]
                            for v in valid_clip_nodes
                        )
                        + GROUP_GUTTER
                    )
                    desired_y = sum(float(v.position_y) for v in valid_clip_nodes) / len(
                        valid_clip_nodes
                    )
                    pos_x, pos_y = _find_non_overlapping_pos(
                        desired_x,
                        desired_y,
                        [n for n in all_nodes if n.id not in removed_node_ids],
                        w=card_w,
                        h=card_h,
                        prefer_axis="column",
                    )
                else:
                    pos_x, pos_y = _compute_semantic_position(
                        placement="in_view",
                        anchor_node=None,
                        nodes=[n for n in all_nodes if n.id not in removed_node_ids],
                        selected_ids=deps.selected_node_ids,
                        point_anchor=deps.point_anchor,
                        viewport_rect=deps.viewport_rect,
                        node_w=card_w,
                        node_h=card_h,
                    )

                from app.services.timeline_spec import (
                    normalize_timeline_spec,
                    remap_timeline_node_ids,
                    spec_to_storage_dict,
                )

                raw_rc_tl_dict = copy.deepcopy(dict(s_res.get("timeline_spec_dict") or {}))
                virt_map_rc_c: dict[str, str] = {}
                for v_id_k, (v_tok_k, v_op_ref_k) in dict(s_res.get("virt_ref_map") or {}).items():
                    resolved_v_nd = _resolve_stage_c_media_ref(v_tok_k, v_op_ref_k)
                    if resolved_v_nd is not None and resolved_v_nd.id not in removed_node_ids:
                        virt_map_rc_c[str(v_id_k)] = resolved_v_nd.id
                if virt_map_rc_c and raw_rc_tl_dict:
                    raw_rc_tl_dict = remap_timeline_node_ids(raw_rc_tl_dict, virt_map_rc_c)

                rc_tl_spec_obj = None
                if raw_rc_tl_dict:
                    try:
                        norm_rc_spec, _ = normalize_timeline_spec(raw_rc_tl_dict)
                        rc_tl_spec_obj = norm_rc_spec.model_copy(update={"revision": 1}, deep=True)
                        raw_rc_tl_dict = spec_to_storage_dict(rc_tl_spec_obj)
                    except Exception:
                        raw_rc_tl_dict["revision"] = 1

                unresolved_rc_virts = _collect_unresolved_virt_ids(rc_tl_spec_obj, raw_rc_tl_dict)
                if unresolved_rc_virts:
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(
                        f"#{idx + 1} export_rough_cut 失败: 前置临时节点未成功创建，无法写入时间轴"
                    )
                    continue

                cut_nid = generate_id("nod")
                prompt_desc = f"分镜粗剪合成（共 {rc_clip_cnt} 镜 · {rc_ratio}）"
                thumb_url = str(s_res.get("first_thumb") or stored_rc.public_url)
                ast = Asset(
                    id=generate_id("ast"),
                    canvas_id=deps.canvas_id,
                    media_type="video",
                    storage_provider=stored_rc.provider,
                    object_key=stored_rc.object_key,
                    public_url=stored_rc.public_url,
                    thumbnail_url=thumb_url,
                    mime_type="video/mp4",
                    file_size=stored_rc.size,
                    meta={
                        "user_id": deps.requester_user_id or canvas.user_id,
                        "source_node_id": cut_nid,
                        "title": cut_title,
                        "prompt": prompt_desc,
                        "saved": False,
                    },
                )
                db.add(ast)

                now_iso = datetime.now(UTC).isoformat()
                dur_rounded = round(rc_dur, 1)
                base_entry = {
                    "url": stored_rc.public_url,
                    "thumbnail_url": thumb_url,
                    "object_key": stored_rc.object_key,
                    "mime_type": "video/mp4",
                    "size_bytes": stored_rc.size,
                    "asset_id": ast.id,
                    "duration": dur_rounded,
                    "ratio": rc_ratio,
                    "resolution": rc_res,
                    "width": rc_w,
                    "height": rc_h,
                }

                if rc_tl_spec_obj is not None:
                    cut_cfg = _build_timeline_node_config_compat(
                        rc_tl_spec_obj,
                        ratio=rc_ratio,
                        resolution=rc_res,
                        duration_sec=rc_dur,
                        prompt_desc=prompt_desc,
                    )
                else:
                    badge_vid = MODALITY_BADGES["video"]
                    cut_cfg = {
                        "prompt": prompt_desc,
                        "params": {
                            "ratio": rc_ratio,
                            "resolution": rc_res,
                            "duration": max(4, round(rc_dur)),
                        },
                        "locked": False,
                        "agent_name": badge_vid["name"],
                        "agent_color": badge_vid["color"],
                        "agent_role": badge_vid["role_label"],
                        **({"timeline_spec": raw_rc_tl_dict} if raw_rc_tl_dict else {}),
                    }

                ver_1_entry: dict[str, Any] = {
                    "version": 1,
                    "prompt": prompt_desc,
                    "created_at": now_iso,
                    **base_entry,
                }
                if raw_rc_tl_dict:
                    ver_1_entry["timeline_spec"] = copy.deepcopy(raw_rc_tl_dict)

                cut_node = CanvasNode(
                    id=cut_nid,
                    canvas_id=deps.canvas_id,
                    node_type="video",
                    title=cut_title,
                    status="done",
                    execution_mode="manual",
                    position_x=pos_x,
                    position_y=pos_y,
                    width=card_w,
                    height=card_h,
                    config=cut_cfg,
                    output={
                        **base_entry,
                        "active_version": 1,
                        "versions": [ver_1_entry],
                        "error": None,
                    },
                    summary=f"粗剪成片 ({rc_clip_cnt} 镜 · {rc_ratio} · {dur_rounded}s)",
                    version=1,
                )
                db.add(cut_node)

                all_nodes.append(cut_node)
                by_id[cut_node.id] = cut_node
                batch_created_nids.add(cut_node.id)
                _record_op_node(idx, cut_node.id)
                al = deps.aliases.register_node(cut_node, ref=ref_rc)
                if ref_rc:
                    deps.aliases.bind_ref(ref_rc, cut_node.id)
                upserted_nodes[cut_node.id] = cut_node
                _touch(cut_node.id)
                new_changeset_entries.append(
                    {
                        "kind": "create_asset",
                        "asset_id": ast.id,
                        "linked_node_id": cut_node.id,
                        "created_storage_object": True,
                    }
                )
                new_changeset_entries.append(
                    {"kind": "create_node", "node_id": cut_node.id, "title": cut_node.title}
                )

                src_edge_ids = [v.id for v in valid_clip_nodes]
                for extra_key, extra_op_key in (
                    ("aud_node_id", "aud_op_ref"),
                    ("bgm_node_id", "bgm_op_ref"),
                    ("sub_node_id", "sub_op_ref"),
                ):
                    ex_nd = _resolve_stage_c_media_ref(
                        s_res.get(extra_key), s_res.get(extra_op_key)
                    )
                    if (
                        ex_nd is not None
                        and ex_nd.id not in removed_node_ids
                        and ex_nd.id not in src_edge_ids
                    ):
                        src_edge_ids.append(ex_nd.id)
                for sfx_tok_c, sfx_op_ref_c in list(s_res.get("sfx_stage_c_refs") or []):
                    sfx_nd_c = _resolve_stage_c_media_ref(sfx_tok_c, sfx_op_ref_c)
                    if (
                        sfx_nd_c is not None
                        and sfx_nd_c.id not in removed_node_ids
                        and sfx_nd_c.id not in src_edge_ids
                    ):
                        src_edge_ids.append(sfx_nd_c.id)
                for src_id in src_edge_ids:
                    _create_edge_internal(src_id, cut_node.id)

                from app.services.timeline_spec import subtitle_preset_display_color

                rc_msg_lines = [
                    f"#{idx + 1} 已合成粗剪成片 {al}「{cut_title}」"
                    f"（{rc_clip_cnt} 镜 · {rc_ratio} · {rc_dur}s · 成片时间轴 r1）"
                ]
                clip_titles_rc = [
                    f"{'图片' if c_nd.node_type == 'image' else '视频'}「{c_nd.title}」"
                    for c_nd in valid_clip_nodes[:12]
                ]
                if len(valid_clip_nodes) > 12:
                    clip_titles_rc.append(f"等共 {len(valid_clip_nodes)} 项")
                if clip_titles_rc:
                    rc_msg_lines.append(
                        "  画面轨道：" + _escape_external_content(" -> ".join(clip_titles_rc))
                    )
                if (
                    rc_tl_spec_obj is not None
                    and rc_tl_spec_obj.subtitle
                    and rc_tl_spec_obj.subtitle.enabled
                ):
                    sub_preset_rc = rc_tl_spec_obj.subtitle.style_preset
                    sub_color_rc = subtitle_preset_display_color(sub_preset_rc)
                    rc_msg_lines.append(
                        f"  字幕样式：{sub_preset_rc}（实际视觉色值：{sub_color_rc}，"
                        f"共 {len(rc_tl_spec_obj.subtitle.cues)} 条字幕）"
                    )
                if isinstance(s_res.get("qc"), dict) and s_res["qc"]:
                    rc_msg_lines.append("  " + _format_timeline_qc_for_agent(s_res["qc"]))
                rc_warns_c = [
                    str(w) for w in list(s_res.get("rc_warnings") or []) if str(w).strip()
                ]
                if rc_warns_c:
                    rc_msg_lines.append(
                        "  ⚠️ 注意：" + _escape_external_content("；".join(rc_warns_c))
                    )
                results_lines.append("\n".join(rc_msg_lines))
                summary_tags.append("合成粗剪成片")

            elif op_name == "video_breakdown":
                from app.services.video_breakdown import (
                    VideoBreakdownApplyRequest,
                    VideoBreakdownShotApplyItem,
                    apply_video_breakdown_to_canvas,
                )

                s_res = staged_media.get(idx)
                if not s_res or not s_res.get("ok"):
                    err_msg = (s_res or {}).get("error") or "分镜拉片预处理失败"
                    tag = "拒绝" if (s_res or {}).get("refused") else "失败"
                    results_lines.append(f"#{idx + 1} video_breakdown {tag}: {err_msg}")
                    continue

                target = _resolve_node(str(raw_op.get("target") or ""))
                if target is None or is_group_node(target) or target.node_type != "video":
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(f"#{idx + 1} video_breakdown 失败: 目标视频节点不存在")
                    continue

                eff_uid_vb_c = str(deps.requester_user_id or canvas.user_id or "")
                apply_shots: list[VideoBreakdownShotApplyItem] = []
                for st_item in list(s_res.get("staged_shots") or []):
                    stored_img = st_item["stored_img"]
                    stored_thumb = st_item["stored_thumb"]
                    s_idx = int(st_item["index"])
                    s_title = str(st_item["title"])
                    ast = Asset(
                        id=generate_id("ast"),
                        canvas_id=deps.canvas_id,
                        media_type="image",
                        storage_provider=stored_img.provider,
                        object_key=stored_img.object_key,
                        public_url=stored_img.public_url,
                        thumbnail_url=stored_thumb.public_url,
                        mime_type="image/jpeg",
                        file_size=stored_img.size,
                        meta={
                            "user_id": eff_uid_vb_c,
                            "source_node_id": target.id,
                            "title": f"镜{s_idx:02d} · {s_title} (原片首帧)",
                            "saved": False,
                        },
                    )
                    db.add(ast)
                    vb_obj_keys = [stored_img.object_key]
                    if stored_thumb.object_key and stored_thumb.object_key != stored_img.object_key:
                        vb_obj_keys.append(stored_thumb.object_key)
                    new_changeset_entries.append(
                        {
                            "kind": "create_asset",
                            "asset_id": ast.id,
                            "linked_node_id": None,
                            "created_storage_object": True,
                            "created_object_keys": vb_obj_keys,
                        }
                    )
                    apply_shots.append(
                        VideoBreakdownShotApplyItem(
                            index=s_idx,
                            title=s_title,
                            start_sec=float(st_item["start_sec"]),
                            end_sec=float(st_item["end_sec"]),
                            first_frame_url=stored_img.public_url,
                            thumbnail_url=stored_thumb.public_url,
                            first_frame_object_key=stored_img.object_key,
                            first_frame_asset_id=ast.id,
                            shot_scale=st_item["shot_scale"],
                            camera_angle=st_item["camera_angle"],
                            camera_movement=st_item["camera_movement"],
                            action_desc=st_item["action_desc"],
                            audio_dialogue=st_item["audio_dialogue"],
                            image_prompt=st_item["image_prompt"],
                            video_prompt=st_item["video_prompt"],
                        )
                    )

                def _flag_bool(val: Any, default: bool) -> bool:
                    if val is None:
                        return default
                    if isinstance(val, bool):
                        return val
                    if isinstance(val, str):
                        return val.strip().lower() not in ("false", "0", "no", "off", "")
                    return bool(val)

                inc_rep = _flag_bool(raw_op.get("include_replication_skeleton"), True)
                inc_sum = _flag_bool(raw_op.get("include_summary_card"), True)
                conn_orig = _flag_bool(raw_op.get("connect_original_frame_to_replica"), False)
                grp_title_vb = str(raw_op.get("group_title") or "").strip()[:160] or None
                ref_vb = str(raw_op.get("ref") or "").strip() or None

                orm_out = await apply_video_breakdown_to_canvas(
                    db=db,
                    node=target,
                    requester_user_id=eff_uid_vb_c,
                    payload=VideoBreakdownApplyRequest(
                        group_title=grp_title_vb,
                        include_summary_card=inc_sum,
                        include_replication_skeleton=inc_rep,
                        connect_original_frame_to_replica=conn_orig,
                        extract_shot_clips=False,
                        aspect_ratio=str(s_res.get("aspect_ratio") or "16:9"),
                        summary=s_res.get("summary"),
                        shots=apply_shots,
                    ),
                    storage=deps.storage,
                    publish_sse=False,
                    commit=False,
                    existing_nodes_override=[n for n in all_nodes if n.id not in removed_node_ids],
                    return_orm=True,
                )

                vb_grp: CanvasNode = orm_out["group_node"]
                vb_members: list[CanvasNode] = list(orm_out["member_nodes"])
                vb_edges: list[CanvasEdge] = list(orm_out["orm_edges"])

                for m_nd in vb_members:
                    all_nodes.append(m_nd)
                    by_id[m_nd.id] = m_nd
                    deps.aliases.register_node(m_nd)
                    upserted_nodes[m_nd.id] = m_nd
                    _touch(m_nd.id)
                    new_changeset_entries.append(
                        {"kind": "create_node", "node_id": m_nd.id, "title": m_nd.title}
                    )

                all_nodes.append(vb_grp)
                by_id[vb_grp.id] = vb_grp
                al_vb_grp = deps.aliases.register_node(vb_grp, ref=ref_vb)
                if ref_vb:
                    deps.aliases.bind_ref(ref_vb, vb_grp.id)
                upserted_nodes[vb_grp.id] = vb_grp
                _touch(vb_grp.id)
                new_changeset_entries.append(
                    {"kind": "create_group", "node_id": vb_grp.id, "title": vb_grp.title}
                )

                for ed_vb in vb_edges:
                    all_edges.append(ed_vb)
                    edge_by_id[ed_vb.id] = ed_vb
                    upserted_edges[ed_vb.id] = ed_vb
                    new_changeset_entries.append({"kind": "create_edge", "edge_id": ed_vb.id})

                rep_aliases = [
                    deps.aliases.alias_of(m.id)
                    for m in vb_members
                    if m.status == "idle"
                ]
                rep_note = (
                    f"，待生成复刻骨架：{', '.join(rep_aliases)}"
                    if rep_aliases
                    else ""
                )
                results_lines.append(
                    f"#{idx + 1} 已完成视频分镜拉片并铺入分组 {al_vb_grp}「{vb_grp.title}」"
                    f"（共 {len(apply_shots)} 镜 · 画幅 {s_res.get('aspect_ratio')}{rep_note}）"
                )
                summary_tags.append("视频分镜拉片")

            elif op_name == "edit_timeline":
                from app.services.timeline_spec import (
                    bump_revision,
                    collect_timeline_media_refs,
                    compute_timeline_layout,
                    normalize_timeline_spec,
                    remap_timeline_node_ids,
                    spec_to_storage_dict,
                    summarize_timeline_for_agent,
                    validate_media_refs,
                )

                s_res = staged_media.get(idx)
                if not s_res or not s_res.get("ok"):
                    err_msg = (s_res or {}).get("error") or "时间轴编辑预处理失败"
                    tag = "拒绝" if (s_res or {}).get("refused") else "失败"
                    results_lines.append(f"#{idx + 1} edit_timeline {tag}: {err_msg}")
                    continue

                raw_tgt_tok = str(raw_op.get("target") or "").strip()
                target = _resolve_node(raw_tgt_tok)
                if target is None and raw_tgt_tok.startswith("@"):
                    target = _resolve_node(raw_tgt_tok.lstrip("@").strip())
                if target is None and s_res.get("target_op_ref") is not None:
                    src_op_i, src_sub_i = s_res["target_op_ref"]
                    created_ids_i = stage_c_created_ids_by_op.get(src_op_i) or []
                    if 0 <= src_sub_i < len(created_ids_i):
                        cand_nid = created_ids_i[src_sub_i]
                        if cand_nid not in removed_node_ids:
                            target = by_id.get(cand_nid)

                if target is None or is_group_node(target) or target.node_type != "video":
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    hint = _format_missing_node_hint(
                        raw_tgt_tok,
                        all_nodes,
                        removed_node_ids,
                        deps.aliases,
                        want_group=False,
                    )
                    results_lines.append(
                        f"#{idx + 1} edit_timeline 失败: 未找到目标成片视频节点{hint}"
                    )
                    continue

                err_w_c = await _check_node_writable(target, deps)
                if err_w_c:
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(f"#{idx + 1} edit_timeline 拒绝: {err_w_c}")
                    continue

                live_tl_raw = (target.config or {}).get("timeline_spec")
                if not isinstance(live_tl_raw, dict):
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(
                        f"#{idx + 1} edit_timeline 失败: 目标节点缺少 timeline_spec；新建成片请使用 export_rough_cut"
                    )
                    continue

                try:
                    live_tl_spec, _ = normalize_timeline_spec(live_tl_raw)
                except ValueError as exc:
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(f"#{idx + 1} edit_timeline 失败: 原时间轴数据异常（{exc}）")
                    continue

                exp_rev_c = s_res.get("expected_revision")
                if exp_rev_c is not None and int(live_tl_spec.revision) != int(exp_rev_c):
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(
                        f"#{idx + 1} edit_timeline 失败: 时间轴版本冲突"
                        f"（expected_revision={exp_rev_c}，当前为 r{live_tl_spec.revision}），"
                        "请先调用 inspect(detail=\"timeline\") 读取最新时间轴"
                    )
                    continue

                def _resolve_tl_virt_ref(
                    tok_v: str | None, op_ref_v: tuple[int, int] | None
                ) -> CanvasNode | None:
                    tok_clean = str(tok_v or "").strip()
                    nd_v: CanvasNode | None = None
                    if tok_clean:
                        nd_v = (
                            by_id.get(tok_clean)
                            if (tok_clean in by_id and tok_clean not in removed_node_ids)
                            else _resolve_node(tok_clean)
                        )
                    if nd_v is None and op_ref_v is not None:
                        s_op_i, s_sub_i = op_ref_v
                        c_ids = stage_c_created_ids_by_op.get(s_op_i) or []
                        if 0 <= s_sub_i < len(c_ids):
                            c_nid = c_ids[s_sub_i]
                            if c_nid not in removed_node_ids:
                                nd_v = by_id.get(c_nid)
                    return nd_v

                eff_tl_spec = s_res["spec"]
                id_remap_c: dict[str, str] = {}
                for orig_k, sim_k in dict(s_res.get("resolved_nid_remap") or {}).items():
                    if sim_k in by_id and sim_k not in removed_node_ids:
                        id_remap_c[str(orig_k)] = str(sim_k)
                for v_id_k, (v_tok_k, v_op_ref_k) in dict(s_res.get("virt_ref_map") or {}).items():
                    resolved_v_nd = _resolve_tl_virt_ref(v_tok_k, v_op_ref_k)
                    if resolved_v_nd is not None and resolved_v_nd.id not in removed_node_ids:
                        id_remap_c[str(v_id_k)] = resolved_v_nd.id
                if id_remap_c:
                    remapped_d = remap_timeline_node_ids(
                        spec_to_storage_dict(eff_tl_spec), id_remap_c
                    )
                    eff_tl_spec, _ = normalize_timeline_spec(remapped_d)

                unresolved_tl_virts = _collect_unresolved_virt_ids(eff_tl_spec)
                if unresolved_tl_virts:
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(
                        f"#{idx + 1} edit_timeline 失败: 前置临时节点未成功创建，无法写入时间轴"
                    )
                    continue

                change_summary_tl = list(s_res.get("change_summary") or [])
                warnings_tl = list(s_res.get("warnings") or [])
                is_rendered_tl = bool(s_res.get("rendered"))
                quality_tl_c = str(s_res.get("quality") or "final")
                raw_base_rev_c = s_res.get("base_revision")
                base_rev_c = (
                    int(raw_base_rev_c)
                    if isinstance(raw_base_rev_c, (int, float))
                    and not isinstance(raw_base_rev_c, bool)
                    else None
                )
                base_rev_mismatch = (
                    base_rev_c is not None and int(live_tl_spec.revision) != base_rev_c
                )

                if not is_rendered_tl and base_rev_mismatch:
                    unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                    results_lines.append(
                        f"#{idx + 1} edit_timeline 失败: 时间轴版本冲突"
                        f"（基于 r{base_rev_c}，当前为 r{live_tl_spec.revision}），"
                        "请先调用 inspect(detail=\"timeline\") 读取最新时间轴"
                    )
                    continue

                before_snap_tl = copy.deepcopy(_node_snapshot(target))
                before_out_tl = copy.deepcopy(dict(target.output or {}))
                before_ver_tl = int(target.version or 1)
                target_mutated_tl = False

                if is_rendered_tl and quality_tl_c == "proxy":
                    stored_proxy = s_res["stored"]
                    if stored_proxy.object_key:
                        deferred_preview_zadd_keys.append(str(stored_proxy.object_key))
                    if base_rev_mismatch:
                        warnings_tl.append(
                            f"480P 代理预览基于 r{base_rev_c} 生成，"
                            f"当前草稿（r{live_tl_spec.revision}）已被更新，未覆盖当前草稿"
                        )
                        persisted_spec_for_summary = live_tl_spec
                    else:
                        if raw_op.get("title") is not None and str(raw_op["title"]).strip():
                            target.title = str(raw_op["title"]).strip()[:200]
                        bumped_tl_spec = bump_revision(
                            eff_tl_spec.model_copy(
                                update={"revision": int(live_tl_spec.revision)}, deep=True
                            )
                        )
                        cfg_tl = copy.deepcopy(dict(target.config or {}))
                        cfg_tl["timeline_spec"] = spec_to_storage_dict(bumped_tl_spec)
                        target.config = cfg_tl
                        flag_modified(target, "config")
                        persisted_spec_for_summary = bumped_tl_spec
                        target_mutated_tl = True
                        new_changeset_entries.append(
                            {
                                "kind": "update_node",
                                "node_id": target.id,
                                "title": target.title,
                                "before": before_snap_tl,
                                "after": copy.deepcopy(_node_snapshot(target)),
                                "bumped_media_version": False,
                            }
                        )
                elif is_rendered_tl:
                    if raw_op.get("title") is not None and str(raw_op["title"]).strip():
                        target.title = str(raw_op["title"]).strip()[:200]
                    target_mutated_tl = True
                    stored_tl_c = s_res["stored"]
                    tl_dur_c = float(s_res["duration"])
                    tl_w_c = int(s_res["width"])
                    tl_h_c = int(s_res["height"])
                    tl_ratio_c = str(s_res["ratio"])
                    tl_res_c = str(eff_tl_spec.resolution)
                    tl_clip_cnt_c = len(eff_tl_spec.video_clips)
                    prompt_desc_tl = f"时间轴精剪成片（共 {tl_clip_cnt_c} 镜 · {tl_ratio_c}）"
                    thumb_tl_c = str(s_res.get("first_thumb") or stored_tl_c.public_url)
                    ast_tl = Asset(
                        id=generate_id("ast"),
                        canvas_id=deps.canvas_id,
                        media_type="video",
                        storage_provider=stored_tl_c.provider,
                        object_key=stored_tl_c.object_key,
                        public_url=stored_tl_c.public_url,
                        thumbnail_url=thumb_tl_c,
                        mime_type="video/mp4",
                        file_size=stored_tl_c.size,
                        meta={
                            "user_id": deps.requester_user_id or canvas.user_id,
                            "source_node_id": target.id,
                            "title": target.title,
                            "prompt": prompt_desc_tl,
                            "saved": False,
                        },
                    )
                    db.add(ast_tl)

                    dur_rounded_tl = round(tl_dur_c, 1)
                    tl_entry = {
                        "url": stored_tl_c.public_url,
                        "thumbnail_url": thumb_tl_c,
                        "object_key": stored_tl_c.object_key,
                        "mime_type": "video/mp4",
                        "size_bytes": stored_tl_c.size,
                        "asset_id": ast_tl.id,
                        "duration": dur_rounded_tl,
                        "ratio": tl_ratio_c,
                        "resolution": tl_res_c,
                        "width": tl_w_c,
                        "height": tl_h_c,
                    }
                    base_rev_c = int(s_res.get("base_revision", live_tl_spec.revision))
                    overwritten_tl = _apply_timeline_render_version_compat(
                        target,
                        entry=tl_entry,
                        spec=eff_tl_spec.model_copy(
                            update={"revision": base_rev_c}, deep=True
                        ),
                        base_revision=base_rev_c,
                        prompt_desc=prompt_desc_tl,
                    )
                    target.summary = f"成片工程 ({tl_clip_cnt_c} 镜 · {tl_ratio_c} · {dur_rounded_tl}s)"
                    card_w_tl, card_h_tl = _estimate_node_dimensions("video", {"ratio": tl_ratio_c})
                    target.width = card_w_tl
                    target.height = card_h_tl
                    if not overwritten_tl:
                        warnings_tl.append(
                            f"成片基于 r{base_rev_c} 生成并已追加新版本，当前草稿（r{live_tl_spec.revision}）未被覆盖"
                        )
                    after_tl_raw = (target.config or {}).get("timeline_spec")
                    persisted_spec_for_summary = (
                        normalize_timeline_spec(after_tl_raw)[0]
                        if isinstance(after_tl_raw, dict)
                        else eff_tl_spec
                    )
                    new_changeset_entries.append(
                        {
                            "kind": "create_asset",
                            "asset_id": ast_tl.id,
                            "linked_node_id": target.id,
                            "created_storage_object": True,
                        }
                    )
                    new_changeset_entries.append(
                        {
                            "kind": "update_node",
                            "node_id": target.id,
                            "title": target.title,
                            "before": before_snap_tl,
                            "after": copy.deepcopy(_node_snapshot(target)),
                            "before_output": before_out_tl,
                            "before_version": before_ver_tl,
                            "bumped_media_version": True,
                        }
                    )
                else:
                    if raw_op.get("title") is not None and str(raw_op["title"]).strip():
                        target.title = str(raw_op["title"]).strip()[:200]
                    target_mutated_tl = True
                    bumped_tl_spec = bump_revision(
                        eff_tl_spec.model_copy(
                            update={"revision": int(live_tl_spec.revision)}, deep=True
                        )
                    )
                    cfg_tl = copy.deepcopy(dict(target.config or {}))
                    cfg_tl["timeline_spec"] = spec_to_storage_dict(bumped_tl_spec)
                    target.config = cfg_tl
                    flag_modified(target, "config")
                    if target.status == "idle" and not str((target.output or {}).get("url") or "").strip():
                        tl_lay = compute_timeline_layout(bumped_tl_spec)
                        target.summary = (
                            f"时间轴草稿 r{bumped_tl_spec.revision} "
                            f"({len(bumped_tl_spec.video_clips)} 镜 · {tl_lay.total_duration_sec:.1f}s)"
                        )
                    persisted_spec_for_summary = bumped_tl_spec
                    new_changeset_entries.append(
                        {
                            "kind": "update_node",
                            "node_id": target.id,
                            "title": target.title,
                            "before": before_snap_tl,
                            "after": copy.deepcopy(_node_snapshot(target)),
                            "bumped_media_version": False,
                        }
                    )

                # Ensure incoming edges from any NEWLY referenced canvas nodes added on the timeline
                before_ref_nids: set[str] = {
                    mref_b.node_id
                    for mref_b in collect_timeline_media_refs(live_tl_spec)
                    if mref_b.node_id
                }
                if live_tl_spec.subtitle and live_tl_spec.subtitle.source_node_id:
                    before_ref_nids.add(live_tl_spec.subtitle.source_node_id)
                if id_remap_c:
                    before_ref_nids |= {id_remap_c.get(nid, nid) for nid in before_ref_nids}

                edge_ref_nids: list[str] = []
                for mref_c in collect_timeline_media_refs(persisted_spec_for_summary):
                    if (
                        mref_c.node_id
                        and mref_c.node_id not in before_ref_nids
                        and mref_c.node_id in by_id
                        and mref_c.node_id not in removed_node_ids
                        and mref_c.node_id != target.id
                        and mref_c.node_id not in edge_ref_nids
                    ):
                        edge_ref_nids.append(mref_c.node_id)
                if (
                    persisted_spec_for_summary.subtitle
                    and persisted_spec_for_summary.subtitle.source_node_id
                ):
                    sub_src_c = persisted_spec_for_summary.subtitle.source_node_id
                    if (
                        sub_src_c not in before_ref_nids
                        and sub_src_c in by_id
                        and sub_src_c not in removed_node_ids
                        and sub_src_c != target.id
                        and sub_src_c not in edge_ref_nids
                    ):
                        edge_ref_nids.append(sub_src_c)
                for ref_src_nid in edge_ref_nids:
                    _create_edge_internal(ref_src_nid, target.id)

                if target_mutated_tl:
                    upserted_nodes[target.id] = target
                _record_op_node(idx, target.id)
                _touch(target.id)
                al_tl = deps.aliases.alias_of(target.id)

                live_refs_map_c: dict[str, Any] = {}
                for mref_c in collect_timeline_media_refs(persisted_spec_for_summary):
                    if mref_c.node_id:
                        ref_nd_c = by_id.get(mref_c.node_id)
                        if ref_nd_c is None:
                            ref_nd_c = _resolve_node(mref_c.node_id)
                        if ref_nd_c is not None and ref_nd_c.id not in removed_node_ids:
                            live_refs_map_c[mref_c.node_id] = _orm_node_to_media_ref_info(ref_nd_c)
                live_report_c = validate_media_refs(persisted_spec_for_summary, live_refs_map_c)
                combined_warns_c = list(dict.fromkeys([*warnings_tl, *live_report_c.warnings]))

                if is_rendered_tl and quality_tl_c == "proxy":
                    if base_rev_mismatch:
                        head_line = (
                            f"#{idx + 1} 已生成 480p 代理预览 {al_tl}「{target.title}」"
                            f"（当前草稿 r{persisted_spec_for_summary.revision} · "
                            f"预览链接: {s_res['stored'].public_url}）"
                        )
                    else:
                        head_line = (
                            f"#{idx + 1} 已更新并生成 480p 代理预览 {al_tl}「{target.title}」"
                            f"（r{persisted_spec_for_summary.revision} · 预览链接: {s_res['stored'].public_url}）"
                        )
                elif is_rendered_tl:
                    head_line = (
                        f"#{idx + 1} 已更新并渲染成片时间轴 {al_tl}「{target.title}」"
                        f"（v{target.version} · r{persisted_spec_for_summary.revision} · {s_res['duration']}s）"
                    )
                else:
                    head_line = (
                        f"#{idx + 1} 已更新时间轴草稿 {al_tl}「{target.title}」"
                        f"（r{persisted_spec_for_summary.revision}，未触发重渲染）"
                    )

                from app.services.timeline_spec import subtitle_preset_display_color

                tl_out_lines = [head_line]
                v_clip_labels_c: list[str] = []
                for vc_it in persisted_spec_for_summary.video_clips[:12]:
                    vc_ref_nd = by_id.get(vc_it.node_id)
                    vc_title_disp = (
                        (vc_ref_nd.title if vc_ref_nd is not None else "")
                        or vc_it.title
                        or vc_it.node_id
                    )
                    vc_kind_lbl = "图片" if vc_it.media_type == "image" else "视频"
                    vc_motion_lbl = (
                        f"·动效:{vc_it.motion}" if vc_it.media_type == "image" else ""
                    )
                    v_clip_labels_c.append(
                        f"{vc_it.clip_id}({vc_kind_lbl}「{vc_title_disp}」{vc_motion_lbl})"
                    )
                if len(persisted_spec_for_summary.video_clips) > 12:
                    v_clip_labels_c.append(
                        f"等共 {len(persisted_spec_for_summary.video_clips)} 项"
                    )
                if v_clip_labels_c:
                    tl_out_lines.append(
                        "  画面轨道：" + _escape_external_content(" -> ".join(v_clip_labels_c))
                    )
                if (
                    persisted_spec_for_summary.subtitle
                    and persisted_spec_for_summary.subtitle.enabled
                ):
                    sub_preset_tl = persisted_spec_for_summary.subtitle.style_preset
                    sub_color_tl = subtitle_preset_display_color(sub_preset_tl)
                    tl_out_lines.append(
                        f"  字幕样式：{sub_preset_tl}（实际视觉色值：{sub_color_tl}，"
                        f"共 {len(persisted_spec_for_summary.subtitle.cues)} 条字幕）"
                    )
                if change_summary_tl:
                    tl_out_lines.append(
                        "  变更摘要：" + _escape_external_content("；".join(change_summary_tl))
                    )
                if combined_warns_c:
                    tl_out_lines.append(
                        "  ⚠️ 告警：" + _escape_external_content("；".join(combined_warns_c))
                    )
                if is_rendered_tl and isinstance(s_res.get("qc"), dict):
                    qc_line = _format_timeline_qc_for_agent(s_res["qc"], live_report_c)
                    if qc_line:
                        tl_out_lines.append("  " + _escape_external_content(qc_line))
                tl_table = _escape_external_content(
                    summarize_timeline_for_agent(
                        persisted_spec_for_summary, report=live_report_c
                    )
                )
                tl_out_lines.append(
                    "\n".join("  " + ln for ln in tl_table.splitlines())
                )
                results_lines.append("\n".join(tl_out_lines))
                summary_tags.append("时间轴渲染" if is_rendered_tl else "编辑时间轴")

            else:
                results_lines.append(f"#{idx + 1} 未知操作类型: {op_name}")

        if overflow_ops:
            preview_items: list[str] = []
            for ov_offset, ov_op in enumerate(overflow_ops[:8]):
                ov_idx = MAX_CANVAS_OPS_PER_BATCH + ov_offset + 1
                ov_name = (
                    str(ov_op.get("op") or ov_op.get("type") or "unknown").strip()
                    if isinstance(ov_op, dict)
                    else "invalid"
                )
                preview_items.append(f"#{ov_idx}:{ov_name}")
            if len(overflow_ops) > 8:
                preview_items.append(f"...共 {len(overflow_ops)} 项")
            results_lines.append(
                f"⚠️ 超出单批上限：第 {MAX_CANVAS_OPS_PER_BATCH + 1}~{len(raw_ops_all)} 项"
                f"（{', '.join(preview_items)}）尚未执行，请紧接发起下一批 canvas_ops 调用补齐。"
            )

        refreshed_cards: list[dict[str, Any]] | None = None
        if touched_character_cards:
            try:
                from app.agents.character_cards import merge_character_cards
                from app.models.folder import CanvasFolder

                await db.flush()
                refreshed_folder_cards: list[dict[str, Any]] = []
                if canvas.folder_id:
                    rfld = await db.scalar(
                        select(CanvasFolder)
                        .where(CanvasFolder.id == canvas.folder_id)
                        .execution_options(populate_existing=True)
                    )
                    if rfld is not None:
                        refreshed_folder_cards = [
                            dict(c)
                            for c in list((rfld.settings or {}).get("character_cards") or [])
                            if isinstance(c, dict)
                        ]
                refreshed_canvas_cards = [
                    dict(c)
                    for c in list((canvas.settings or {}).get("character_cards") or [])
                    if isinstance(c, dict)
                ]
                refreshed_cards = merge_character_cards(
                    refreshed_folder_cards, refreshed_canvas_cards, include_scope=True
                )
            except Exception:
                refreshed_cards = None

        canvas.updated_at = datetime.now(UTC)
        await db.commit()
    except asyncio.CancelledError:
        deps.aliases.restore(alias_snap)

        async def _rollback_and_cleanup_on_cancel() -> None:
            try:
                await db.rollback()
            except Exception:
                pass
            await _cleanup_uploaded_keys(deps, stage_b_uploaded_keys)

        try:
            await asyncio.shield(
                asyncio.wait_for(_rollback_and_cleanup_on_cancel(), timeout=5.0)
            )
        except BaseException:
            pass
        raise
    except Exception as exc:
        await db.rollback()
        deps.aliases.restore(alias_snap)
        await _cleanup_uploaded_keys(deps, stage_b_uploaded_keys)
        return {"ok": False, "error": f"批量画布操作异常已安全回滚: {exc}"}

    if unused_stage_b_keys:
        await _cleanup_uploaded_keys(deps, unused_stage_b_keys)

    if deferred_preview_zadd_keys:
        try:
            import time as _time_mod

            from app.core.redis import get_redis

            now_ts_prev = _time_mod.time()
            zadd_map = {k: now_ts_prev for k in dict.fromkeys(deferred_preview_zadd_keys) if k}
            if zadd_map:
                await asyncio.wait_for(
                    get_redis().zadd("timeline:previews", zadd_map),
                    timeout=1.5,
                )
        except Exception:
            pass

    if touched_character_cards and refreshed_cards is not None:
        deps.character_cards = refreshed_cards

    if any(float((sm or {}).get("llm_cost_cny") or 0.0) > 0 for sm in staged_media.values()):
        from app.agents.tools.common import _emit_cost

        await _emit_cost(deps)

    for sse_cid, sse_ev in dedupe_deferred_sse_events(deferred_sse_events):
        await _safe_publish(sse_cid, sse_ev)

    # Record unique `entry_id` + post-commit `updated_at` & `version` on ALL touched changeset entries
    for entry in new_changeset_entries:
        if not entry.get("entry_id"):
            entry["entry_id"] = new_changeset_entry_id()
        nid = entry.get("node_id")
        if nid and nid in by_id and nid not in removed_node_ids:
            nd = by_id[nid]
            entry["after_updated_at"] = nd.updated_at.isoformat() if nd.updated_at else ""
            entry["after_version"] = int(nd.version or 1)
            tl_after = (nd.config or {}).get("timeline_spec") if isinstance(nd.config, dict) else None
            if (
                isinstance(tl_after, dict)
                and isinstance(tl_after.get("revision"), (int, float))
                and not isinstance(tl_after.get("revision"), bool)
            ):
                entry["after_timeline_revision"] = int(tl_after["revision"])
        elif entry.get("kind") == "layout":
            for pos in list(entry.get("before_positions") or []):
                lnid = str(pos.get("node_id") or "")
                if lnid and lnid in by_id and lnid not in removed_node_ids:
                    nd = by_id[lnid]
                    pos["after_updated_at"] = nd.updated_at.isoformat() if nd.updated_at else ""
                    pos["after_version"] = int(nd.version or 1)
        if tool_call_id:
            entry["tool_call_id"] = tool_call_id
    deps.changeset.extend(new_changeset_entries)

    if new_confirmations:
        deps.pending_confirmations.extend(new_confirmations)
    compact_summary = " · ".join(dict.fromkeys(summary_tags)) or "画布操作"
    joined_result = "\n".join(results_lines) if results_lines else "无操作执行"
    if tool_call_id:
        deps.executed_tool_calls[tool_call_id] = joined_result
    if deps.run_id:
        from app.orchestration.lease import _coerce_lease_epoch, _persist_run_state

        await _persist_run_state(
            deps.run_id,
            deps,
            lease_epoch=_coerce_lease_epoch(deps),
        )

    if upserted_nodes or upserted_edges or renamed_canvas_title is not None:
        patch_data: dict[str, Any] = {
            "actor": "agent",
            "run_id": deps.run_id,
            "nodes": [serialize_node_for_sse(n) for n in upserted_nodes.values()],
            "edges": [serialize_edge_for_sse(e) for e in upserted_edges.values()],
        }
        if renamed_canvas_title is not None:
            patch_data["canvas_title"] = renamed_canvas_title
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="canvas.patch",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=patch_data,
            ),
        )

    if removed_node_ids or removed_edge_ids:
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="canvas.remove",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data={
                    "actor": "agent",
                    "run_id": deps.run_id,
                    "node_ids": list(removed_node_ids),
                    "edge_ids": list(removed_edge_ids),
                },
            ),
        )

    for cfm in new_confirmations:
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.confirm.request",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=cfm,
            ),
        )

    cursor_pos = None
    if touched_node_ids:
        first_nd = by_id.get(touched_node_ids[0])
        if first_nd is not None:
            cursor_pos = {"x": float(first_nd.position_x), "y": float(first_nd.position_y)}

    succeeded_count = 0
    failed_count = 0
    first_error = ""
    for op_i in range(len(executable_ops)):
        prefix = f"#{op_i + 1} "
        op_lines = [ln for ln in results_lines if ln.startswith(prefix)]
        has_ok_line = any(
            ln.startswith(f"{prefix}已") or ln.startswith(f"{prefix}连线已存在")
            for ln in op_lines
        )
        err_lines = [
            ln
            for ln in op_lines
            if ("失败:" in ln or "拒绝:" in ln or "未知操作类型:" in ln)
        ]
        if has_ok_line:
            succeeded_count += 1
        elif err_lines:
            failed_count += 1
            if not first_error:
                first_error = err_lines[0]

    all_failed = succeeded_count == 0 and failed_count > 0
    return {
        "ok": not all_failed,
        **({"error": first_error} if all_failed else {}),
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
        "summary": compact_summary,
        "node_ids": touched_node_ids,
        "cursor_pos": cursor_pos,
        "results_text": joined_result,
    }
