"""Subtitle cues and script alignment for timeline operations."""

from __future__ import annotations

import copy
import inspect as py_inspect
import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.batch_rules import _coerce_timeline_bool, _extract_positive_duration_sec, _is_svg_url_or_output
from app.agents.ops.serializers import MODALITY_BADGES
from app.core.canvas_values import _safe_float, _safe_int
from app.models.canvas import CanvasNode


def _normalize_rough_cut_explicit_cues(
    raw_cues: Any,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Validate & normalize `subtitles` / `cues` list on `export_rough_cut`."""
    if raw_cues is None:
        return None, None
    if not isinstance(raw_cues, list):
        return None, 'subtitles/cues 必须是字幕对象列表（如 [{"start": 0.1, "end": 2.5, "text": "台词"}]）'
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


def _extract_script_from_media_spec(sp: dict[str, Any] | None, *, is_video: bool = False) -> str:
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
        from app.orchestration.audio_subtitles import _extract_dialogue_for_subtitle_fallback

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
            accepts_varkw = any(p.kind == py_inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if "media_source" in sig.parameters and "script_text" in sig.parameters:
                direct_kw: dict[str, Any] = {}
                if "fallback_duration_sec" in sig.parameters or accepts_varkw:
                    direct_kw["fallback_duration_sec"] = eff_total
                aligned_raw = align_script_to_audio_pauses_sync(media_path, clean_script, **direct_kw)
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
                    return [{"start_sec": c.start_sec, "end_sec": c.end_sec, "text": c.text} for c in parsed_s]
            elif isinstance(aligned_raw, list) and aligned_raw:
                out_aligned: list[dict[str, Any]] = []
                for item in aligned_raw:
                    if isinstance(item, dict):
                        txt_i = str(
                            item.get("text") if item.get("text") is not None else (item.get("content") or "")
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
    return [{"start_sec": c.start_sec, "end_sec": c.end_sec, "text": c.text} for c in fallback_cues]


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
                        sub_txt = str(sp.get("text") or sp.get("transcript") or sp.get("prompt") or "").strip()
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
        if (isinstance(snap_copy.get("revision"), (int, float)) and not isinstance(snap_copy.get("revision"), bool))
        else 0
    )
    next_rev = max(cur_rev, snap_rev) + 1
    try:
        norm_spec, _ = normalize_timeline_spec(snap_copy)
        restored_dict = spec_to_storage_dict(norm_spec.model_copy(update={"revision": next_rev}, deep=True))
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
        overwritten = base_revision is None or cur_rev is None or int(cur_rev) == int(base_revision)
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


def _format_video_measurements(qc: dict[str, Any]) -> str:
    output = qc.get("video_output")
    if not isinstance(output, dict):
        return ""

    def dimensions(probe: dict[str, Any]) -> str:
        w, h = probe.get("width"), probe.get("height")
        return f"{w}×{h}" if w and h else "尺寸未知"

    def describe(probe: dict[str, Any]) -> str:
        duration = probe.get("duration_sec")
        return dimensions(probe) + (f" {duration:.2f}s" if duration else " 时长未知")

    sources = qc.get("video_sources") or []
    parts = ["文件探测：导出 " + describe(output)]
    for i, source in enumerate(sources[:6], 1):
        info = f"源视频{i} " + describe(source)
        if source.get("in_sec") is not None and source.get("out_sec") is not None:
            info += f"（工程取段 {source['in_sec']:.3f}–{source['out_sec']:.3f}s）"
        parts.append(info)
    if len(sources) > 6:
        parts.append(f"另有 {len(sources) - 6} 段源视频未列出")
    if any(
        s.get("width")
        and s.get("height")
        and output.get("width")
        and output.get("height")
        and dimensions(s) != dimensions(output)
        for s in sources
    ):
        parts.append("源视频与导出像素尺寸有变化")
    if sources:
        parts.append("时长为容器读数，未逐帧验证。按实测差异汇报，勿声称原片完整或规格不变")
    return " · ".join(parts)


def _format_timeline_qc_for_agent(qc: dict[str, Any] | None, report: Any = None) -> str:
    if not isinstance(qc, dict) or not qc:
        return ""
    measurements = _format_video_measurements(qc)
    bits: list[str] = [measurements] if measurements else []
    p_dur = qc.get("planned_duration_sec")
    a_dur = qc.get("actual_duration_sec")
    drift = qc.get("duration_drift_sec")
    if measurements and not qc["video_output"].get("duration_sec"):
        bits.append("导出时长探测失败，任务时长仅供估算")
    elif isinstance(p_dur, (int, float)) and isinstance(a_dur, (int, float)):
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
    bits.append(f"离线素材 {len(offline_list)} 处" + (f"({','.join(offline_list[:6])})" if offline_list else ""))
    silences = [s for s in list(qc.get("unexpected_silences") or []) if isinstance(s, (list, tuple)) and len(s) == 2]
    if silences:
        sil_txt = "、".join(f"{float(s[0]):.2f}-{float(s[1]):.2f}s" for s in silences[:5])
        bits.append(f"⚠️意外静音段(>2s): {sil_txt}")
    elif "unexpected_silences" in qc:
        bits.append("意外静音(>2s) 无")
    clamped = [str(x).strip() for x in list(qc.get("clamped") or []) if str(x or "").strip()]
    if clamped:
        bits.append(f"钳制: {'；'.join(clamped[:4])}")
    qc_warns = [str(x).strip() for x in list(qc.get("warnings") or []) if str(x or "").strip()]
    if qc_warns:
        bits.append(f"提示: {'；'.join(qc_warns[:4])}")
    return "渲染自检（QC）：" + " · ".join(bits)
