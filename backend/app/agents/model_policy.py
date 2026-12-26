"""Video parameter compatibility, voice binding and modality downgrade decisions."""

from __future__ import annotations

from typing import Any

from app.agents.model_hints import (
    _IMAGE_CUSTOM_SIZE_RE,
    _IMAGE_CUTOUT_HINT_KEYWORDS,
    _SEEDREAM_5_0_MAX_PIXELS,
    _extract_duration_int,
    _extract_latest_turn_text,
    user_explicitly_named_flagship_model,
)
from app.core.canvas_values import _as_str_list
from app.core.model_catalog import (
    _KLING_RATIO_CLAMP_MAP,
    ECONOMY_NODE_MODELS,
    KLING_ALLOWED_VIDEO_RATIOS,
    format_node_model_label,
    normalize_media_tier,
    normalize_node_model_spec,
)
from app.core.model_params import is_enabled_param as _coerce_param_bool


def clamp_video_params_for_model(
    model_spec: str | None,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Normalize Kling `mode` (`std`/`pro` -> `kling_mode`) and clamp per-model resolution/duration/ratio."""
    if not isinstance(params, dict):
        return params
    raw_mode_tok = str(params.get("mode") or "").strip().lower()
    if raw_mode_tok in ("std", "pro"):
        if str(params.get("kling_mode") or "").strip().lower() not in ("std", "pro"):
            params["kling_mode"] = raw_mode_tok
        params.pop("mode", None)

    raw_m = str(model_spec or "").strip()
    if not raw_m:
        return params
    norm_m, _ = normalize_node_model_spec("video", raw_m)
    m_low = (norm_m or raw_m).strip().lower().replace("_", "-")

    raw_res = str(params.get("resolution") or "").strip().lower()
    if raw_res in ("1440p", "1440"):
        raw_res = "2k"
        params["resolution"] = "2k"
    elif raw_res in ("2160p", "2160"):
        raw_res = "4k"
        params["resolution"] = "4k"
    elif raw_res in ("480", "720", "768", "1080"):
        raw_res = f"{raw_res}p"
        params["resolution"] = raw_res

    if "seedance-2-6" in m_low or "seedance-2.6" in m_low or "seedance2.6" in m_low:
        if raw_res == "480p":
            params["resolution"] = "720p"
        params.pop("is_draft", None)
        params.pop("draft", None)
    elif "wan2.2-s2v" in m_low or "wan-2.2-s2v" in m_low:
        if raw_res in ("1080p", "2k", "4k", "768p"):
            params["resolution"] = "720p"
    elif "hailuo-2.3" in m_low or "hailuo-2-3" in m_low:
        if raw_res in ("480p", "720p"):
            raw_res = "768p"
            params["resolution"] = "768p"
        elif raw_res in ("2k", "4k"):
            raw_res = "1080p"
            params["resolution"] = "1080p"
        if raw_res == "1080p":
            params["duration"] = 6
        elif "duration" in params and params.get("duration") is not None:
            dur_i = _extract_duration_int(params.get("duration"))
            if dur_i != 0:
                params["duration"] = 10 if dur_i >= 8 else 6
    elif "minimax-h3" in m_low or "hailuo-h3" in m_low:
        if raw_res == "720p":
            params["resolution"] = "768p"
        elif raw_res in ("1080p", "4k"):
            params["resolution"] = "2k"
    elif m_low.startswith("kling:") or "kling" in m_low:
        raw_ratio = str(params.get("ratio") or "").strip().lower().replace("：", ":")
        if raw_ratio and raw_ratio not in KLING_ALLOWED_VIDEO_RATIOS:
            params["ratio"] = _KLING_RATIO_CLAMP_MAP.get(raw_ratio, "16:9")
        if "kling-4.5" in m_low or "kling-4-5" in m_low:
            is_draft_k45 = _coerce_param_bool(params.get("is_draft") if "is_draft" in params else params.get("draft"))
            if is_draft_k45 and raw_res in ("", "480p", "720p"):
                params["resolution"] = "480p"
            elif not raw_res:
                params["resolution"] = "1080p"
            elif raw_res in ("720p", "768p", "2k", "4k"):
                params["resolution"] = "1080p"
            params.pop("is_draft", None)
            params.pop("draft", None)
        else:
            if raw_res == "480p":
                params["resolution"] = "720p"
            elif raw_res in ("768p", "2k", "4k"):
                params["resolution"] = "1080p"

    is_keyframe_only_m = (
        "hailuo-2.3" in m_low
        or "hailuo-2-3" in m_low
        or "kling-4.5" in m_low
        or "kling-4-5" in m_low
        or ((m_low.startswith("kling:") or "kling" in m_low) and "omni" not in m_low)
    )
    if is_keyframe_only_m:
        if str(params.get("video_mode") or "").strip().lower() not in ("", "first_last"):
            params["video_mode"] = "first_last"
            params.pop("omni_reference_task_type", None)
        elif str(params.get("omni_reference_task_type") or "").strip().lower() not in (
            "",
            "first_last",
        ):
            params.pop("omni_reference_task_type", None)

    if (
        "hailuo-2.3" not in m_low
        and "hailuo-2-3" not in m_low
        and "duration" in params
        and params.get("duration") is not None
        and not isinstance(params.get("duration"), bool)
    ):
        raw_dur_val = params.get("duration")
        raw_dur_tok = str(raw_dur_val).strip().lower()
        if raw_dur_val != -1 and raw_dur_tok not in ("-1", "auto", "adaptive"):
            dur_i = _extract_duration_int(raw_dur_val)
            if dur_i > 0:
                dur_bounds: tuple[int, int] | None = None
                if "wan2.2-s2v" in m_low or "wan-2.2-s2v" in m_low:
                    dur_bounds = (2, 20)
                elif "happywan" in m_low or "happy-wan" in m_low:
                    dur_bounds = (2, 45)
                elif "wan3.0" in m_low or "wan-3.0" in m_low or "wan3-0" in m_low:
                    dur_bounds = (2, 30)
                elif "minimax-h3" in m_low or "hailuo-h3" in m_low:
                    dur_bounds = (4, 15)
                elif "kling-4.5" in m_low or "kling-4-5" in m_low:
                    dur_bounds = (3, 45)
                elif m_low.startswith("kling:") or "kling" in m_low:
                    dur_bounds = (3, 15)
                elif (
                    "seedance-2-0" in m_low
                    or "seedance-2.0" in m_low
                    or "seedance2.0" in m_low
                    or "seedance2-0" in m_low
                ):
                    dur_bounds = (4, 15)
                elif (
                    "seedance-2-5" in m_low
                    or "seedance-2.5" in m_low
                    or "seedance2.5" in m_low
                    or "seedance-2-6" in m_low
                    or "seedance-2.6" in m_low
                    or "seedance2.6" in m_low
                ):
                    dur_bounds = (4, 30)
                if dur_bounds is not None:
                    params["duration"] = max(dur_bounds[0], min(dur_bounds[1], dur_i))
    return params


def sync_video_mode_params(
    merged_params: dict[str, Any],
    incoming_patch: dict[str, Any] | None,
    *,
    model_spec: str | None = None,
) -> dict[str, Any]:
    """Keep `video_mode`, `omni_reference_task_type`, `kling_mode`, and frame params synchronized."""
    for src_dict in (incoming_patch, merged_params):
        if isinstance(src_dict, dict) and "mode" in src_dict:
            raw_m_val = str(src_dict.get("mode") or "").strip().lower()
            if raw_m_val in ("std", "pro"):
                has_explicit_kling_mode = (
                    isinstance(incoming_patch, dict)
                    and "kling_mode" in incoming_patch
                    and str(incoming_patch.get("kling_mode") or "").strip().lower() in ("std", "pro")
                )
                if not has_explicit_kling_mode:
                    merged_params["kling_mode"] = raw_m_val
                merged_params.pop("mode", None)
                break

    if not isinstance(incoming_patch, dict):
        if model_spec:
            clamp_video_params_for_model(model_spec, merged_params)
        return merged_params
    has_explicit_omni = (
        "omni_reference_task_type" in incoming_patch
        and incoming_patch.get("omni_reference_task_type") is not None
        and str(incoming_patch.get("omni_reference_task_type") or "").strip() != ""
    )
    if has_explicit_omni:
        omni_val = str(incoming_patch.get("omni_reference_task_type") or "").strip().lower()
        if "video_mode" not in incoming_patch and omni_val in ("edit", "extend", "reference", "auto"):
            merged_params["video_mode"] = "reference" if omni_val == "auto" else omni_val
    elif "omni_reference_task_type" in incoming_patch:
        merged_params.pop("omni_reference_task_type", None)
        if "video_mode" not in incoming_patch and str(merged_params.get("video_mode") or "").strip().lower() in (
            "edit",
            "extend",
        ):
            merged_params["video_mode"] = "reference"

    if "video_mode" in incoming_patch and not has_explicit_omni:
        vm = str(incoming_patch.get("video_mode") or "").strip().lower()
        if vm in ("edit", "extend"):
            merged_params["omni_reference_task_type"] = vm
        elif vm in ("first_last", "reference"):
            merged_params.pop("omni_reference_task_type", None)

    eff_vm = str(merged_params.get("omni_reference_task_type") or merged_params.get("video_mode") or "").strip().lower()
    if eff_vm in ("reference", "edit", "extend", "auto"):
        for fk in ("first_frame_url", "last_frame_url", "first_frame", "last_frame"):
            incoming_val = incoming_patch.get(fk)
            has_truthy_incoming = (
                fk in incoming_patch
                and incoming_val is not None
                and (bool(str(incoming_val).strip()) if isinstance(incoming_val, str) else bool(incoming_val))
            )
            if not has_truthy_incoming:
                merged_params.pop(fk, None)

    if model_spec:
        clamp_video_params_for_model(model_spec, merged_params)
    return merged_params


def can_downgrade_video_model(
    target_model: str | None,
    *,
    ref_image_count: int = 0,
    ref_video_count: int = 0,
    ref_audio_count: int = 0,
    params: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Validate whether a video task/node can safely switch/downgrade to `target_model`.

    Checks Seedance 2.5 Flash & Seedance 2.0 hard protocol limits (reference counts, resolution,
    duration, output format, draft / draft_task_id, and Seedance 2.0 pure-audio prohibition).
    Returns `(allowed, chinese_reason_or_None)`.
    """
    p = dict(params) if isinstance(params, dict) else {}
    raw_t = str(target_model or "").strip()
    norm_t, _ = normalize_node_model_spec("video", raw_t) if raw_t else (None, None)
    t_low = (norm_t or raw_t).strip().lower().replace("_", "-")
    if not t_low:
        return True, None

    p_imgs = p.get("reference_images")
    p_vids = p.get("reference_videos")
    p_auds = p.get("reference_audios")
    eff_img = max(int(ref_image_count or 0), len(p_imgs) if isinstance(p_imgs, list) else 0)
    eff_vid = max(int(ref_video_count or 0), len(p_vids) if isinstance(p_vids, list) else 0)
    eff_aud = max(int(ref_audio_count or 0), len(p_auds) if isinstance(p_auds, list) else 0)
    raw_mode = str(p.get("omni_reference_task_type") or p.get("video_mode") or "").strip().lower()
    has_param_frames = raw_mode not in ("reference", "edit", "extend") and bool(
        str(p.get("first_frame_url") or "").strip()
        or str(p.get("last_frame_url") or "").strip()
        or str(p.get("first_frame") or "").strip()
        or str(p.get("last_frame") or "").strip()
    )

    res_low = str(p.get("resolution") or "").strip().lower()
    out_fmt = str(p.get("output_format") or "").strip().lower()
    is_draft = _coerce_param_bool(p.get("is_draft") if "is_draft" in p else p.get("draft"))
    draft_task_id = str(p.get("draft_task_id") or "").strip()
    dur_val = _extract_duration_int(p.get("duration"))

    is_wan22_s2v = (
        "wan2.2-s2v" in t_low
        or "wan-2.2-s2v" in t_low
        or "wan2-2-s2v" in t_low
        or "wan22-s2v" in t_low
        or "wan-s2v" in t_low
        or t_low in ("s2v", "dashscope:s2v")
    )
    if is_wan22_s2v:
        reasons_s2v: list[str] = []
        if draft_task_id or is_draft:
            reasons_s2v.append("万相 Wan 2.2 数字人口型不支持样片模式或样片升清")
        if raw_mode in ("edit", "extend"):
            reasons_s2v.append("万相 Wan 2.2 数字人口型不支持原生视频编辑或延长")
        if res_low in ("2k", "4k"):
            reasons_s2v.append(f"万相 Wan 2.2 数字人口型仅支持 480p / 720p，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_s2v.append("万相 Wan 2.2 数字人口型不支持 mov 封装")
        if dur_val > 20:
            reasons_s2v.append(f"万相 Wan 2.2 数字人口型最长支持 20 秒（当前 {dur_val} 秒）")
        if str(p.get("last_frame_url") or p.get("last_frame") or "").strip():
            reasons_s2v.append("万相 Wan 2.2 数字人口型不支持尾帧 (last_frame)")
        has_ff_s2v = bool(str(p.get("first_frame_url") or p.get("first_frame") or "").strip())
        eff_img_s2v = max(eff_img, 1 if has_ff_s2v else 0)
        if eff_vid > 0 or eff_img > 1 or eff_aud > 1:
            reasons_s2v.append(
                "万相 Wan 2.2 数字人口型仅支持 1 张人像图 + 1 段人声"
                f"（当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        elif eff_img_s2v < 1 or eff_aud < 1:
            reasons_s2v.append(
                f"万相 Wan 2.2 数字人口型需接入 1 张人像图 + 1 段人声（当前 {eff_img_s2v} 图 / {eff_aud} 音）"
            )
        if reasons_s2v:
            return False, "；".join(reasons_s2v)
        return True, None

    is_wan30 = "wan3.0" in t_low or "wan-3.0" in t_low or "wan3-0" in t_low or "wan30" in t_low
    if is_wan30:
        lbl_w3 = "万相 Wan 3.0 Prime" if "prime" in t_low else "万相 Wan 3.0"
        reasons_w3: list[str] = []
        if draft_task_id or is_draft:
            reasons_w3.append(f"{lbl_w3} 不支持样片模式或样片升清")
        if res_low in ("2k", "4k"):
            reasons_w3.append(f"{lbl_w3} 最高支持 1080p，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_w3.append(f"{lbl_w3} 不支持 mov 封装")
        if dur_val > 30:
            reasons_w3.append(f"{lbl_w3} 最长支持 30 秒视频（当前 {dur_val} 秒）")
        if eff_img > 10 or eff_vid > 5 or eff_aud > 5 or (eff_img + eff_vid + eff_aud) > 20:
            reasons_w3.append(
                f"参考素材超出 {lbl_w3} 上限（最多 10 图 / 5 视 / 5 音、总计 ≤20，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_w3:
            return False, "；".join(reasons_w3)
        return True, None

    is_happywan = "happywan" in t_low or "happy-wan" in t_low
    if is_happywan:
        reasons_hw: list[str] = []
        if draft_task_id:
            reasons_hw.append("HappyWan 不支持 Seedance 2.5 样片升清（draft_task），请保持 Seedance 2.5 旗舰版")
        if is_draft:
            reasons_hw.append("HappyWan 不支持 Seedance 2.5 样片模式（is_draft），请保持 Seedance 2.5 旗舰版")
        if raw_mode in ("edit", "extend"):
            reasons_hw.append("HappyWan 不支持原生视频编辑或延长")
        if res_low in ("2k", "4k"):
            reasons_hw.append(f"HappyWan 最高仅支持 1080p 分辨率，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_hw.append("HappyWan 仅支持 mp4 封装，不支持 mov 格式")
        if dur_val > 45:
            reasons_hw.append(f"HappyWan 最长仅支持 45 秒视频（当前 {dur_val} 秒）")
        if eff_img > 50 or eff_vid > 10 or eff_aud > 10 or (eff_img + eff_vid + eff_aud) > 70:
            reasons_hw.append(
                "参考素材超出 HappyWan 上限（最多 50 图 / 10 视 / 10 音、总计 ≤70，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_hw:
            return False, "；".join(reasons_hw)
        return True, None

    if "minimax-h3" in t_low or "hailuo-h3" in t_low or t_low in ("h3", "minimax:h3"):
        reasons_h3: list[str] = []
        if draft_task_id or is_draft:
            reasons_h3.append("海螺 MiniMax H3 不支持样片模式或样片升清")
        if raw_mode in ("edit", "extend"):
            reasons_h3.append("海螺 MiniMax H3 不支持原生视频编辑或延长")
        if res_low == "4k":
            reasons_h3.append("海螺 MiniMax H3 最高支持 2K，不支持 4K")
        if out_fmt == "mov":
            reasons_h3.append("海螺 MiniMax H3 不支持 mov 封装")
        if dur_val > 15:
            reasons_h3.append(f"海螺 MiniMax H3 最长支持 15 秒视频（当前 {dur_val} 秒）")
        if eff_img > 4 or eff_vid > 1 or eff_aud > 1 or (eff_img + eff_vid + eff_aud) > 6:
            reasons_h3.append(
                "参考素材超出 海螺 MiniMax H3 上限（最多 4 图 / 1 视 / 1 音、总计 ≤6，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_h3:
            return False, "；".join(reasons_h3)
        return True, None

    if "hailuo-2.3" in t_low or "hailuo-2-3" in t_low or "hailuo2.3" in t_low or "hailuo23" in t_low:
        lbl_hl = "海螺 Hailuo 2.3 Fast" if "fast" in t_low else "海螺 Hailuo 2.3"
        reasons_hl: list[str] = []
        has_ff_hl = raw_mode not in ("reference", "edit", "extend") and bool(
            str(p.get("first_frame_url") or p.get("first_frame") or "").strip()
        )
        has_last_frame_hl = raw_mode not in ("reference", "edit", "extend") and bool(
            str(p.get("last_frame_url") or p.get("last_frame") or "").strip()
        )
        eff_imgs_hl = max(
            eff_img,
            (1 if has_ff_hl else 0) + (1 if has_last_frame_hl else 0),
        )
        if draft_task_id or is_draft:
            reasons_hl.append(f"{lbl_hl} 不支持样片模式或样片升清")
        if raw_mode in ("edit", "extend"):
            reasons_hl.append(f"{lbl_hl} 不支持原生视频编辑或延长")
        if res_low in ("2k", "4k"):
            reasons_hl.append(f"{lbl_hl} 最高支持 1080p，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_hl.append(f"{lbl_hl} 不支持 mov 封装")
        if dur_val > 10:
            reasons_hl.append(f"{lbl_hl} 最长支持 10 秒视频（当前 {dur_val} 秒）")
        if eff_vid > 0 or eff_aud > 0:
            reasons_hl.append(
                f"参考素材超出 {lbl_hl} 上限（不支持参考视频/音频，当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if eff_imgs_hl > 1 or has_last_frame_hl:
            reasons_hl.append("海螺 Hailuo 2.3 系列仅支持单张首帧图生视频，首尾帧或多参考图请切换至 MiniMax-H3")
        elif "fast" in t_low and eff_imgs_hl == 0:
            reasons_hl.append(
                "海螺 Hailuo 2.3 Fast 仅支持首帧图生视频，无参考图纯文生视频请使用 Hailuo 2.3 标准版或 MiniMax-H3"
            )
        if reasons_hl:
            return False, "；".join(reasons_hl)
        return True, None

    if t_low.startswith("kling:") or "kling" in t_low:
        is_k45 = "4.5" in t_low or "4-5" in t_low or "kling45" in t_low
        is_komni = (not is_k45) and "omni" in t_low
        lbl_kl = "可灵 Kling 4.5 Preview" if is_k45 else ("可灵 Kling 3.0 Omni" if is_komni else "可灵 Kling 3.0")
        max_k_dur = 45 if is_k45 else 15
        max_k_img = 7 if is_komni else 2
        max_k_vid = 1 if is_komni else 0
        max_k_tot = 8 if is_komni else 2
        reasons_kl: list[str] = []
        if draft_task_id or is_draft:
            reasons_kl.append(f"{lbl_kl} 不支持样片模式或样片升清")
        if raw_mode in ("edit", "extend"):
            reasons_kl.append(f"{lbl_kl} 不支持原生视频编辑或延长")
        if res_low in ("2k", "4k"):
            reasons_kl.append(f"{lbl_kl} 最高支持 1080p，不支持 {res_low}")
        if out_fmt == "mov":
            reasons_kl.append(f"{lbl_kl} 不支持 mov 封装")
        if dur_val > max_k_dur:
            reasons_kl.append(f"{lbl_kl} 最长支持 {max_k_dur} 秒视频（当前 {dur_val} 秒）")
        if eff_img > max_k_img or eff_vid > max_k_vid or eff_aud > 0 or (eff_img + eff_vid) > max_k_tot:
            reasons_kl.append(
                f"参考素材超出 {lbl_kl} 上限（最多 {max_k_img} 图 / {max_k_vid} 视 / 0 音，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_kl:
            return False, "；".join(reasons_kl)
        return True, None

    if "seedance-2-6" in t_low or "seedance-2.6" in t_low or "seedance2.6" in t_low or "seedance26" in t_low:
        reasons_26: list[str] = []
        if draft_task_id:
            reasons_26.append("Seedance 2.6 不支持样片升清（draft_task），请保持 Seedance 2.5 旗舰版")
        if is_draft:
            reasons_26.append("Seedance 2.6 不支持样片模式（is_draft），请保持 Seedance 2.5 旗舰版")
        if dur_val > 30:
            reasons_26.append(f"Seedance 2.6 最长仅支持 30 秒视频（当前 {dur_val} 秒）")
        if eff_img > 30 or eff_vid > 10 or eff_aud > 10 or (eff_img + eff_vid + eff_aud) > 50:
            reasons_26.append(
                "参考素材超出 Seedance 2.6 上限（最多 30 图 / 10 视 / 10 音、总计 ≤50，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_26:
            return False, "；".join(reasons_26)
        return True, None

    is_2_0 = "seedance-2-0" in t_low or "seedance-2.0" in t_low or "seedance2.0" in t_low or "seedance2-0" in t_low
    if is_2_0:
        reasons: list[str] = []
        if draft_task_id:
            reasons.append("Seedance 2.0 不支持样片升清（draft_task），请保持 Seedance 2.5 旗舰版")
        if is_draft:
            reasons.append("Seedance 2.0 不支持样片模式（is_draft），请保持 Seedance 2.5 旗舰版")
        if out_fmt == "mov":
            reasons.append("Seedance 2.0 仅支持 mp4 封装，不支持 mov 格式")
        if dur_val > 15:
            reasons.append(f"Seedance 2.0 最长仅支持 15 秒视频（当前 {dur_val} 秒）")
        if ("fast" in t_low or "mini" in t_low) and res_low in ("1080p", "4k"):
            reasons.append(f"当前 Seedance 2.0 轻量版不支持 {res_low} 分辨率（最高 720p）")
        if eff_img > 9 or eff_vid > 3 or eff_aud > 3 or (eff_img + eff_vid + eff_aud) > 15:
            reasons.append(
                "参考素材超出 Seedance 2.0 上限（最多 9 图 / 3 视 / 3 音、总计 ≤15，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if eff_aud > 0 and eff_img == 0 and eff_vid == 0 and not has_param_frames:
            reasons.append("Seedance 2.0 不支持纯音频参考（须至少包含 1 张参考图或 1 段参考视频），请保持 Seedance 2.5")
        if reasons:
            return False, "；".join(reasons)
        return True, None

    is_2_5_flash = "flash" in t_low
    if is_2_5_flash:
        reasons_f: list[str] = []
        if draft_task_id:
            reasons_f.append("Seedance 2.5 Flash 不支持样片升清（draft_task），请保持 Seedance 2.5 旗舰版")
        if is_draft:
            reasons_f.append("Seedance 2.5 Flash 不支持样片模式（is_draft），请保持 Seedance 2.5 旗舰版")
        if dur_val > 30:
            reasons_f.append(f"Seedance 2.5 Flash 最长仅支持 30 秒视频（当前 {dur_val} 秒）")
        if res_low in ("1080p", "4k"):
            reasons_f.append(f"Seedance 2.5 Flash 仅支持 480p / 720p 分辨率，不支持 {res_low}")
        if eff_img > 10 or eff_vid > 5 or eff_aud > 5 or (eff_img + eff_vid + eff_aud) > 20:
            reasons_f.append(
                "参考素材超出 Seedance 2.5 Flash 上限（最多 10 图 / 5 视 / 5 音、总计 ≤20，"
                f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
            )
        if reasons_f:
            return False, "；".join(reasons_f)
        return True, None

    reasons_25: list[str] = []
    if dur_val > 30:
        reasons_25.append(f"Seedance 2.5 旗舰版最长仅支持 30 秒视频（当前 {dur_val} 秒）")
    if eff_img > 30 or eff_vid > 10 or eff_aud > 10 or (eff_img + eff_vid + eff_aud) > 50:
        reasons_25.append(
            "参考素材超出 Seedance 2.5 旗舰版上限（最多 30 图 / 10 视 / 10 音、总计 ≤50，"
            f"当前 {eff_img} 图 / {eff_vid} 视 / {eff_aud} 音）"
        )
    if reasons_25:
        return False, "；".join(reasons_25)
    return True, None


def can_downgrade_audio_model(
    target_model: str | None,
    *,
    ref_image_count: int = 0,
    ref_video_count: int = 0,
    ref_audio_count: int = 0,
    params: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Validate whether an audio task/node can safely switch/downgrade to `target_model`.

    Blocks downgrading Seed Audio 1.5 exclusive features (separate/dubbing, reference video,
    >3 reference audios, `speaker://`/`file://` URIs, and voice+image TI2A) to Seed Audio 1.0
    or DeepSeek TTS. Returns `(allowed, chinese_reason_or_None)`.
    """
    from app.providers.volcengine.audio import is_seed_audio_1_5_model

    p = dict(params) if isinstance(params, dict) else {}
    raw_t = str(target_model or "").strip()
    if not raw_t:
        return True, None
    norm_t, _ = normalize_node_model_spec("audio", raw_t)
    eff_t = (norm_t or raw_t).strip()
    if is_seed_audio_1_5_model(eff_t):
        return True, None

    target_label = format_node_model_label(eff_t) or eff_t
    reasons: list[str] = []

    raw_task = str(p.get("audio_task_type") or "").strip().lower()
    raw_purpose = str(p.get("purpose") or "").strip().lower()
    sep_tokens = ("separate", "split", "stem", "stems")
    dub_tokens = ("dubbing", "dub", "translate_dub")
    dub_cfg = p.get("dubbing_config")
    has_non_empty_dub_cfg = (
        (isinstance(dub_cfg, dict) and len(dub_cfg) > 0)
        or (isinstance(dub_cfg, str) and bool(dub_cfg.strip()))
        or (bool(dub_cfg) and not isinstance(dub_cfg, (dict, str)))
    )
    if raw_task in sep_tokens or raw_purpose in sep_tokens:
        reasons.append(f"{target_label} 不支持音频分轨（separate），请保持 Seed Audio 1.5")
    if raw_task in dub_tokens or raw_purpose in dub_tokens or (has_non_empty_dub_cfg and raw_task != "generate"):
        reasons.append(f"{target_label} 不支持视频翻配（dubbing），请保持 Seed Audio 1.5")

    p_vids = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_videos")),
                *_as_str_list(p.get("reference_video_url")),
            ]
        )
    )
    eff_vid = max(int(ref_video_count or 0), len(p_vids))
    if eff_vid > 0:
        reasons.append(f"{target_label} 不支持参考视频配音（TV2A/TAV2A），请保持 Seed Audio 1.5")

    p_auds = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_audios")),
                *_as_str_list(p.get("reference_audio_url")),
                *_as_str_list(p.get("reference_audio_urls")),
                *_as_str_list(p.get("voice_reference_audio_url")),
            ]
        )
    )
    eff_aud = max(int(ref_audio_count or 0), len(p_auds))
    eff_t_low = eff_t.lower().replace("_", "-")
    is_mm_speech = eff_t_low.startswith("minimax:speech-") or eff_t_low.startswith("speech-2.8")
    is_mm_music = eff_t_low.startswith("minimax:music-") or eff_t_low.startswith("music-3.0")
    is_target_vc = is_voice_clone_audio_model(eff_t)
    if is_mm_speech:
        if raw_purpose in ("music", "bgm", "sfx", "sound_effect"):
            reasons.append(f"{target_label} 仅支持人声配音（voice），不支持音乐/音效生成")
        if eff_aud > 0:
            reasons.append(f"{target_label} 不支持接入参考音频（声音复刻请选用 CosyVoice v3 / Qwen3-TTS）")
    elif is_mm_music:
        if raw_purpose in ("voice", "tts", "speech", "narration", "dialogue", "sfx", "sound_effect"):
            reasons.append(f"{target_label} 仅支持歌曲/配乐生成（music），不支持配音或拟音音效")
        if eff_aud > 0:
            reasons.append(f"{target_label} 不支持接入参考音频")
    elif is_target_vc:
        if raw_purpose in ("music", "bgm", "sfx", "sound_effect"):
            reasons.append(f"{target_label} 仅支持人声声音复刻（voice），不支持纯音乐/音效生成")
        if eff_aud > 1:
            reasons.append(f"{target_label} 每次仅支持 1 段参考音频（当前 {eff_aud} 段），请保留最清晰的 1 段人声")
        elif eff_aud == 0:
            raw_vcl_vc = str(p.get("voice_clone_id") or "").strip()
            raw_spk_vc = str(p.get("speaker_id") or "").strip()
            raw_vid_vc = str(p.get("voice_id") or "").strip()
            any_vcl_vc = any(tok.lower().startswith("vcl_") for tok in (raw_vcl_vc, raw_vid_vc, raw_spk_vc) if tok)
            is_volc_icl_t = eff_t_low.startswith("volcengine:") or "icl" in eff_t_low
            if is_volc_icl_t:
                if "_vcl_db_compatible" in p and any_vcl_vc:
                    vcl_ok_icl = bool(p.get("_vcl_db_compatible"))
                else:
                    vcl_ok_icl = any_vcl_vc
                has_compat_vc_id = bool(
                    vcl_ok_icl
                    or any(tok.startswith("S_") for tok in (raw_spk_vc, raw_vid_vc, raw_vcl_vc) if tok)
                    or bool(p.get("_has_default_volc_icl_slot"))
                )
            else:
                is_qwen_vc_t = "qwen" in eff_t_low
                is_plus_vc_t = (not is_qwen_vc_t) and ("plus" in eff_t_low)
                if is_qwen_vc_t:
                    mismatch_ds_prefixes: tuple[str, ...] = ("cosyvoice-",)
                elif is_plus_vc_t:
                    mismatch_ds_prefixes = (
                        "qwen-tts-vc-",
                        "qwen3-tts-vc-",
                        "cosyvoice-v3-flash-",
                    )
                else:
                    mismatch_ds_prefixes = (
                        "qwen-tts-vc-",
                        "qwen3-tts-vc-",
                        "cosyvoice-v3-plus-",
                    )
                has_mismatch_ds = any(
                    tok.lower().startswith(mismatch_ds_prefixes) for tok in (raw_vcl_vc, raw_vid_vc, raw_spk_vc) if tok
                )
                if "_vcl_db_compatible" in p and any_vcl_vc and not bool(p.get("_vcl_db_compatible")):
                    has_compat_vc_id = not has_mismatch_ds and any(
                        tok.lower().startswith(("cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-"))
                        for tok in (raw_vid_vc, raw_spk_vc)
                        if tok
                    )
                else:
                    has_compat_vc_id = not has_mismatch_ds and (
                        (bool(raw_vcl_vc) and not raw_vcl_vc.startswith("S_"))
                        or any(
                            tok.lower().startswith(("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-"))
                            for tok in (raw_vid_vc, raw_spk_vc)
                            if tok
                        )
                    )
            if not has_compat_vc_id:
                if is_volc_icl_t:
                    reasons.append(
                        f"{target_label} 需接入 1 段参考人声音频或绑定已注册的火山 S_ 复刻音色槽位（当前 0 段参考音频）"
                    )
                else:
                    reasons.append(
                        f"{target_label} 需接入 1 段参考人声音频或绑定兼容的百炼复刻音色 ID（当前 0 段参考音频）"
                    )
    elif eff_aud > 3:
        reasons.append(f"参考音频数量超出 {target_label} 上限（最多 3 段，当前 {eff_aud} 段），请保持 Seed Audio 1.5")

    uri_candidates: list[str] = [
        *(str(p.get(k) or "").strip() for k in ("voice_id", "voice_type", "speaker", "voice")),
        *p_auds,
    ]
    if any(u.lower().startswith(("speaker://", "file://")) for u in uri_candidates if u):
        reasons.append(f"{target_label} 不支持 speaker:// 或 file:// 专属音色/资产引用，请保持 Seed Audio 1.5")

    p_imgs = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_images")),
                *_as_str_list(p.get("reference_image_url")),
                *_as_str_list(p.get("image_url")),
            ]
        )
    )
    eff_img = max(int(ref_image_count or 0), len(p_imgs))
    if (is_target_vc or is_mm_speech or is_mm_music) and eff_img > 0:
        reasons.append(f"{target_label} 不支持参考图片输入")
    elif raw_purpose not in ("music", "sfx") and eff_img > 0:
        reasons.append(
            f"{target_label} 不支持看图配音（TI2A，voice + 参考图），请保持 Seed Audio 1.5 或将用途切为 music"
        )

    if reasons:
        return False, "；".join(reasons)
    return True, None


def can_downgrade_image_model(
    target_model: str | None,
    *,
    ref_image_count: int = 0,
    params: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Validate whether an image task/node can safely switch/downgrade to `target_model`.

    Blocks switching Seedream 5.5 exclusive capabilities (4K / >4,624,220 px, T2RGBA or multi-ref
    or single-image RGB cutout transparent background, 5.5 `layer_decomposition_options`) to
    Seedream 5.0 Pro/Flash, and blocks 5.0 Pro exclusive `optimize_prompt_options.mode='fast'`
    on non-5.0-Pro targets. Returns `(allowed, chinese_reason_or_None)`.
    """
    p = dict(params) if isinstance(params, dict) else {}
    raw_t = str(target_model or "").strip()
    if not raw_t:
        return True, None
    norm_t, _ = normalize_node_model_spec("image", raw_t)
    eff_t = (norm_t or raw_t).strip()
    t_low = eff_t.lower().replace("_", "-")
    target_label = format_node_model_label(eff_t) or eff_t

    is_qwen_img = "qwen-image" in t_low or "qwenimage" in t_low
    is_wan27_img = "wan2.7-image" in t_low or "wan-2.7-image" in t_low or "wan2-7-image" in t_low
    is_dashscope_img = is_qwen_img or is_wan27_img or t_low.startswith(("dashscope:", "bailian:"))
    is_5_5 = (not is_dashscope_img) and ("5-5" in t_low or "5.5" in t_low)
    is_5_0_pro = (not is_dashscope_img) and (not is_5_5) and ("5-0-pro" in t_low or "5.0-pro" in t_low)
    supports_4k = is_5_5 or is_wan27_img
    max_img_refs = 3 if is_qwen_img else (4 if is_wan27_img else 10)

    p_imgs = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_images")),
                *_as_str_list(p.get("reference_image_url")),
                *_as_str_list(p.get("image_url")),
            ]
        )
    )
    eff_img = max(int(ref_image_count or 0), len(p_imgs))

    reasons: list[str] = []
    if eff_img > max_img_refs:
        reasons.append(f"已接入 {eff_img} 张参考图，超出 {target_label} 上限（最多 {max_img_refs} 张）")

    if is_dashscope_img and _coerce_param_bool(p.get("layer_decomposition")):
        reasons.append(f"{target_label} 不支持图层拆分（仅火山 Seedream 系列支持）")

    if not supports_4k:
        for size_key in ("size", "resolution"):
            raw_sz = str(p.get(size_key) or "").strip()
            if not raw_sz:
                continue
            if "4K" in raw_sz.upper():
                reasons.append(
                    f"{target_label} 最高仅支持 2K 分辨率，不支持 4K，请选用 Seedream 5.5 或 Wan 2.7 Image Pro"
                )
                break
            m_wh = _IMAGE_CUSTOM_SIZE_RE.match(raw_sz)
            if m_wh:
                w_px, h_px = int(m_wh.group(1)), int(m_wh.group(2))
                if w_px * h_px > _SEEDREAM_5_0_MAX_PIXELS:
                    reasons.append(
                        f"{target_label} 总像素上限为 2K（≤4,624,220 像素），"
                        f"当前 {w_px}x{h_px} 超限，请保持 Seedream 5.5"
                    )
                    break

    if not is_5_5:
        bg_low = str(p.get("background") or "").strip().lower()
        is_transparent = _coerce_param_bool(p.get("transparent_bg")) or bg_low == "transparent"
        if is_transparent:
            if is_dashscope_img:
                reasons.append(f"{target_label} 不支持透明背景生成（仅火山 Seedream 5.5 支持）")
            elif eff_img != 1:
                reasons.append(
                    f"{target_label} 不支持文生透明底 RGBA 或多图透明抠图（仅 Seedream 5.5 支持），请保持 Seedream 5.5"
                )
            else:
                src_mime = str(p.get("source_mime_type") or p.get("mime_type") or "").strip().lower()
                studio_mode = str(p.get("studio_mode") or p.get("mode") or "").strip().lower()
                prompt_hint = str(p.get("prompt") or "").strip().lower()
                has_cutout_hint = (
                    _coerce_param_bool(p.get("cutout"))
                    or studio_mode == "cutout"
                    or any(k in prompt_hint for k in _IMAGE_CUTOUT_HINT_KEYWORDS)
                )
                is_confirmed_alpha_png = (
                    p.get("source_has_alpha") is True
                    and (not src_mime or src_mime == "image/png")
                    and not has_cutout_hint
                )
                if not is_confirmed_alpha_png:
                    reasons.append(
                        f"{target_label} 仅支持单张已带透明通道 PNG，不支持普通 RGB 抠图，请保持 Seedream 5.5"
                    )

        if (not is_dashscope_img) and _coerce_param_bool(p.get("layer_decomposition")):
            ld_opts = p.get("layer_decomposition_options")
            has_55_ld_opts = (
                (
                    isinstance(ld_opts, dict)
                    and (ld_opts.get("max_images") is not None or ld_opts.get("text_recognition") is not None)
                )
                or p.get("max_images") is not None
                or p.get("text_recognition") is not None
            )
            if has_55_ld_opts:
                reasons.append(
                    f"{target_label} 不支持图层拆解高级选项"
                    "（max_images / text_recognition 仅 Seedream 5.5 支持），请保持 Seedream 5.5"
                )

    opt_prompt = p.get("optimize_prompt_options")
    opt_mode = (
        str(opt_prompt.get("mode") or "").strip().lower()
        if isinstance(opt_prompt, dict)
        else str(p.get("optimize_prompt_mode") or "").strip().lower()
    )
    if opt_mode == "fast" and not is_5_0_pro:
        reasons.append(f"{target_label} 不支持 optimize_prompt_options.mode='fast'（仅 Seedream 5.0 Pro 支持）")

    if reasons:
        return False, "；".join(reasons)
    return True, None


def enforce_economy_tier_model_guard(
    modality: str,
    explicit_model: str | None,
    *,
    media_tier: str | None,
    user_text: str = "",
    params: dict[str, Any] | None = None,
    prompt: str = "",
    ref_image_count: int = 0,
    ref_video_count: int = 0,
    ref_audio_count: int = 0,
    has_image_refs: bool | None = None,
) -> tuple[str | None, bool]:
    """When user selected `media_tier == 'economy'`, downshift strictly within the same vendor
    unless the latest user turn explicitly named that flagship model or a hard capability requires it.

    Returns `(effective_model, was_downshifted)`.
    """
    if not explicit_model:
        return explicit_model, False
    mod = str(modality or "").strip().lower()
    if mod not in ("image", "video", "audio"):
        return explicit_model, False
    if normalize_media_tier(media_tier) != "economy":
        return explicit_model, False
    p = dict(params) if isinstance(params, dict) else {}
    norm_m, _ = normalize_node_model_spec(mod, explicit_model)
    eff_m = norm_m or explicit_model
    eff_low = eff_m.lower()
    u_turn = _extract_latest_turn_text(user_text).lower()

    if mod == "image":
        if eff_low.startswith("dashscope:"):
            return explicit_model, False
        if bool(p.get("layer_decomposition")) or "flash" in eff_low:
            return explicit_model, False
        if user_explicitly_named_flagship_model("image", user_text):
            return explicit_model, False
        ok_img_down, _ = can_downgrade_image_model(
            ECONOMY_NODE_MODELS["image"],
            ref_image_count=ref_image_count,
            params={**p, "prompt": prompt or str(p.get("prompt") or "")},
        )
        if not ok_img_down:
            return explicit_model, False
        return ECONOMY_NODE_MODELS["image"], True

    if mod == "video":
        if eff_low.startswith("dashscope:"):
            if "wan2.2-s2v" in eff_low or "wan-2.2-s2v" in eff_low:
                return explicit_model, False
            if "wan3.0-video-prime" in eff_low:
                if any(k in u_turn for k in ("prime", "优速")):
                    return explicit_model, False
                return "dashscope:wan3.0-video", True
            if "happywan-prime" in eff_low:
                if any(
                    k in u_turn
                    for k in (
                        "happywan-prime",
                        "happywan prime",
                        "happy-wan-prime",
                        "happywanprime",
                        "happywan优速",
                        "happywan 优速",
                        "优速版",
                        "prime",
                    )
                ):
                    return explicit_model, False
                return "dashscope:happywan", True
            return explicit_model, False

        if eff_low.startswith("kling:"):
            return explicit_model, False

        if eff_low.startswith("minimax:"):
            if "fast" in eff_low:
                return explicit_model, False
            if "minimax-h3" in eff_low and "h3" in u_turn:
                return explicit_model, False
            if ("hailuo-2.3" in u_turn or "hailuo 2.3" in u_turn) and "fast" not in u_turn:
                return explicit_model, False
            has_ff_p = bool(str(p.get("first_frame_url") or p.get("first_frame") or "").strip())
            has_lf_p = bool(str(p.get("last_frame_url") or p.get("last_frame") or "").strip())
            p_ref_imgs = p.get("reference_images")
            inferred_has_imgs = bool(
                ref_image_count > 0 or has_ff_p or has_lf_p or (isinstance(p_ref_imgs, list) and len(p_ref_imgs) > 0)
            )
            if has_image_refs is False and not inferred_has_imgs:
                if "hailuo-2.3" in eff_low or "hailuo-2-3" in eff_low:
                    return explicit_model, False
                ok_mm_std, _ = can_downgrade_video_model(
                    "minimax:MiniMax-Hailuo-2.3",
                    ref_image_count=0,
                    ref_video_count=ref_video_count,
                    ref_audio_count=ref_audio_count,
                    params=p,
                )
                if not ok_mm_std:
                    return explicit_model, False
                return "minimax:MiniMax-Hailuo-2.3", True
            eff_mm_img_cnt = ref_image_count if (ref_image_count > 0 or has_ff_p or has_lf_p) else 1
            ok_mm_down, _ = can_downgrade_video_model(
                "minimax:MiniMax-Hailuo-2.3-Fast",
                ref_image_count=eff_mm_img_cnt,
                ref_video_count=ref_video_count,
                ref_audio_count=ref_audio_count,
                params=p,
            )
            if not ok_mm_down:
                return explicit_model, False
            return "minimax:MiniMax-Hailuo-2.3-Fast", True

        if "flash" in eff_low or user_explicitly_named_flagship_model("video", user_text):
            return explicit_model, False
        ok_down, _ = can_downgrade_video_model(
            ECONOMY_NODE_MODELS["video"],
            ref_image_count=ref_image_count,
            ref_video_count=ref_video_count,
            ref_audio_count=ref_audio_count,
            params=p,
        )
        if not ok_down:
            return explicit_model, False
        return ECONOMY_NODE_MODELS["video"], True

    # `mod == "audio"` — strict same-vendor economy downshift only
    if eff_low == "minimax:speech-2.8-hd":
        if "hd" in u_turn:
            return explicit_model, False
        return "minimax:speech-2.8-turbo", True
    if eff_low == "dashscope:cosyvoice-v3-plus":
        if "plus" in u_turn:
            return explicit_model, False
        return "dashscope:cosyvoice-v3-flash", True
    return explicit_model, False


def is_voice_clone_audio_model(
    model_spec_or_provider: Any,
    model_id: str | None = None,
) -> bool:
    """Return True if the audio model/provider pair is a dedicated professional voice-cloning engine.

    Accepts either a single canonical/shorthand spec (`"dashscope:qwen3-tts-vc-realtime-2026-01-15"`,
    `"volcengine:seed-icl-2.0"`, `"cosyvoice-v3-flash"`) or `(provider_or_name, model_id)`.
    """
    from app.providers.dashscope.audio import is_dashscope_voice_clone_model
    from app.providers.volcengine.audio import is_seed_icl_2_0_model

    if model_id is not None:
        prov_name = str(getattr(model_spec_or_provider, "provider_name", model_spec_or_provider) or "").strip().lower()
        mid = str(model_id or "").strip()
        if not mid:
            return False
        spec = f"{prov_name}:{mid}" if (prov_name and ":" not in mid) else mid
        return is_dashscope_voice_clone_model(spec) or is_seed_icl_2_0_model(spec)

    spec = str(model_spec_or_provider or "").strip()
    if not spec:
        return False
    return is_dashscope_voice_clone_model(spec) or is_seed_icl_2_0_model(spec)


def vcl_row_matches_target_audio_model(row: Any, target_model_spec: str | None) -> bool:
    """Return True if a `UserVoiceClone` row can serve `target_model_spec` directly or via `source_audio_url`."""
    if row is None:
        return False
    raw_t = str(target_model_spec or "").strip()
    if not raw_t:
        return False
    norm_t, _ = normalize_node_model_spec("audio", raw_t)
    eff_t = (norm_t or raw_t).strip()
    if not is_voice_clone_audio_model(eff_t):
        return False
    if bool(str(getattr(row, "source_audio_url", "") or "").strip()):
        return True
    if not bool(str(getattr(row, "vendor_voice_id", "") or "").strip()):
        return False
    row_prov = str(getattr(row, "provider", "") or "").strip().lower()
    row_tm = str(getattr(row, "target_model", "") or "").strip().lower().replace("_", "-")
    eff_low = eff_t.lower().replace("_", "-")
    if eff_low.startswith("volcengine:") or "icl" in eff_low:
        return row_prov == "volcengine"
    if row_prov != "dashscope":
        return False
    if "qwen" in eff_low:
        return "qwen" in row_tm
    if "plus" in eff_low:
        return "plus" in row_tm
    return "cosyvoice" in row_tm and "plus" not in row_tm


def resolve_seed_audio_1_5_task(
    model_spec: Any,
    params: dict[str, Any] | None = None,
) -> str | None:
    """Return effective Seed Audio 1.5 task (`'generate' | 'separate' | 'dubbing'`) or `None` for non-1.5."""
    from app.providers.volcengine.audio import is_seed_audio_1_5_model

    raw_m = str(model_spec or "").strip()
    norm_m, _ = normalize_node_model_spec("audio", raw_m) if raw_m else (None, None)
    if not is_seed_audio_1_5_model(norm_m or raw_m):
        return None
    p = params if isinstance(params, dict) else {}
    raw_task = str(p.get("audio_task_type") or "").strip().lower()
    if raw_task in ("separate", "split", "stem", "stems"):
        return "separate"
    if raw_task in ("dubbing", "dub", "translate_dub"):
        return "dubbing"
    if raw_task in ("generate", "tts", "voice", "music", "sfx"):
        return "generate"
    raw_purpose = str(p.get("purpose") or "").strip().lower()
    if raw_purpose in ("separate", "split", "stem", "stems"):
        return "separate"
    if raw_purpose in ("dubbing", "dub", "translate_dub"):
        return "dubbing"
    return "generate"
