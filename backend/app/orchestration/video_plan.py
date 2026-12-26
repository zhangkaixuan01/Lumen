"""Select one model and output policy for both simulated and live video generation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.orchestration.generation_rules import (
    _KLING_VIDEO_RATIO_MAP,
    _SEEDANCE_SUPPORTED_VIDEO_RATIOS,
    _SEEDANCE_VIDEO_RATIO_FALLBACKS,
    _coerce_bool,
    _infer_video_provider_name,
    _is_happywan_model,
    _is_kling_45_model,
    _is_kling_omni_model,
    _is_minimax_h3_model,
    _is_seedance_2_0_model,
    _is_seedance_2_5_flash_model,
    _is_seedance_2_6_model,
    _is_wan3_video_model,
    _is_wan22_s2v_model,
)
from app.providers import ModelRegistry, VideoGenProvider


@dataclass(frozen=True, slots=True)
class VideoPlan:
    provider: VideoGenProvider | None
    model_id: str
    provider_name: str
    ratio: str
    draft: bool
    resolution: str
    output_format: str
    is_happywan_provider: bool
    is_wan3_video: bool
    is_wan22_s2v: bool
    is_minimax_h3: bool
    is_minimax_hailuo_23: bool
    is_kling_omni: bool
    is_kling_45: bool
    is_kling_v3_std: bool
    is_seedance_2_0: bool
    is_seedance_2_5_flash: bool
    is_seedance_2_5_any: bool


def resolve_video_plan(
    *,
    models: ModelRegistry,
    model_spec: str | None,
    node_type: str,
    params: dict[str, Any],
    vid_prov_pre: str,
    draft_task_id_param: str | None,
    ratio: str,
    use_sandbox: bool,
) -> VideoPlan:
    is_draft = (
        False
        if draft_task_id_param
        else _coerce_bool(
            params.get("is_draft") if "is_draft" in params else params.get("draft"),
            False,
        )
    )
    # Resolve video model & compute model-aware `vid_prov_name`, `eff_is_draft`, `eff_resolution`,
    # `ratio`, and `video_output_format` BEFORE `if use_sandbox:` so sandbox and cloud stay in parity.
    vid_provider: VideoGenProvider | None = None
    vid_model_id: str = ""
    vid_prov_name = vid_prov_pre or "volcengine"
    is_seedance_provider = node_type == "video" and vid_prov_name == "volcengine"
    is_happywan_provider = False
    is_wan3_video = False
    is_wan22_s2v = False
    is_minimax_h3 = False
    is_minimax_hailuo_23 = False
    is_kling_omni = False
    is_kling_45 = False
    is_kling_v3_std = False
    is_seedance_2_0 = False
    is_seedance_2_5_flash = False
    is_seedance_2_6 = False
    is_seedance_2_5_any = False
    if node_type == "video":
        try:
            vid_provider, vid_model_id = models.resolve_video(model_spec)
            vid_prov_name = (
                str(getattr(vid_provider, "provider_name", "") or _infer_video_provider_name(vid_model_id))
                .strip()
                .lower()
            )
        except Exception:
            if not use_sandbox:
                raise
            vid_model_id = (model_spec or models.default_spec("video") or "").strip()
            vid_prov_name = _infer_video_provider_name(vid_model_id)
        vid_full_spec = f"{vid_prov_name}:{vid_model_id}" if vid_prov_name else vid_model_id
        is_seedance_provider = vid_prov_name == "volcengine"
        is_seedance_2_0 = is_seedance_provider and _is_seedance_2_0_model(vid_full_spec)
        is_seedance_2_5_flash = is_seedance_provider and _is_seedance_2_5_flash_model(vid_full_spec)
        is_seedance_2_6 = is_seedance_provider and _is_seedance_2_6_model(vid_full_spec)
        is_seedance_2_5_any = is_seedance_provider and not is_seedance_2_0 and not is_seedance_2_6
        is_wan3_video = vid_prov_name == "dashscope" and _is_wan3_video_model(vid_full_spec)
        is_wan22_s2v = vid_prov_name == "dashscope" and _is_wan22_s2v_model(vid_full_spec)
        is_happywan_provider = vid_prov_name == "dashscope" and not is_wan3_video and not is_wan22_s2v
        is_minimax_h3 = vid_prov_name == "minimax" and _is_minimax_h3_model(vid_full_spec)
        is_minimax_hailuo_23 = vid_prov_name == "minimax" and not is_minimax_h3
        is_kling_omni = vid_prov_name == "kling" and _is_kling_omni_model(vid_full_spec)
        is_kling_45 = vid_prov_name == "kling" and _is_kling_45_model(vid_full_spec)
        is_kling_v3_std = vid_prov_name == "kling" and not is_kling_omni and not is_kling_45

        if is_seedance_provider:
            ratio = _SEEDANCE_VIDEO_RATIO_FALLBACKS.get(ratio, ratio)
            if ratio not in _SEEDANCE_SUPPORTED_VIDEO_RATIOS:
                ratio = "16:9"
        elif vid_prov_name == "kling":
            ratio = _KLING_VIDEO_RATIO_MAP.get(ratio.lower(), _KLING_VIDEO_RATIO_MAP.get(ratio, "16:9"))
        elif vid_prov_name == "dashscope" and ratio.lower() == "adaptive":
            ratio = "adaptive"
        else:
            ratio = _SEEDANCE_VIDEO_RATIO_FALLBACKS.get(ratio, ratio)
            if ratio not in _SEEDANCE_SUPPORTED_VIDEO_RATIOS:
                ratio = "16:9"

    raw_param_res = str(params.get("resolution") or "720p").strip() or "720p"
    raw_res_low = raw_param_res.lower()
    raw_out_fmt = str(params.get("output_format") or "mp4").strip().lower()
    eff_is_draft = False
    eff_resolution = raw_param_res
    video_output_format: str = "mp4"
    if node_type == "video":
        if is_seedance_2_0:
            eff_is_draft = False
            eff_resolution = raw_param_res
            if ("fast" in vid_model_id.lower() or "mini" in vid_model_id.lower()) and eff_resolution.lower() in (
                "1080p",
                "4k",
            ):
                eff_resolution = "720p"
            video_output_format = "mp4"
        elif is_seedance_2_5_flash:
            eff_is_draft = False
            eff_resolution = "480p" if is_draft else raw_param_res
            if eff_resolution.lower() in ("1080p", "4k"):
                eff_resolution = "720p"
            video_output_format = "mov" if raw_out_fmt == "mov" else "mp4"
        elif is_seedance_2_6:
            # Seedance 2.6 has NO 480p and NO draft mode: clamp 480p -> 720p and force eff_is_draft = False!
            eff_is_draft = False
            eff_resolution = "720p" if raw_res_low == "480p" else raw_param_res
            video_output_format = "mov" if raw_out_fmt == "mov" else "mp4"
        elif is_wan22_s2v:
            eff_is_draft = False
            eff_resolution = "480p" if (is_draft or raw_res_low == "480p") else "720p"
            video_output_format = "mp4"
        elif vid_prov_name == "dashscope":
            eff_is_draft = False
            eff_resolution = "480p" if is_draft else raw_param_res
            if eff_resolution.lower() == "4k":
                eff_resolution = "1080p"
            video_output_format = "mp4"
        elif is_minimax_h3:
            eff_is_draft = False
            if is_draft or raw_res_low == "480p":
                eff_resolution = "480p"
            elif raw_res_low in ("1080p", "2k", "4k"):
                eff_resolution = "2k"
            else:
                eff_resolution = "768p"
            video_output_format = "mp4"
        elif is_minimax_hailuo_23:
            eff_is_draft = False
            eff_resolution = "1080p" if raw_res_low in ("1080p", "2k", "4k") else "768p"
            video_output_format = "mp4"
        elif is_kling_45:
            eff_is_draft = False
            eff_resolution = "480p" if (is_draft or raw_res_low == "480p") else "1080p"
            video_output_format = "mp4"
        elif vid_prov_name == "kling":
            eff_is_draft = False
            eff_resolution = "1080p" if raw_res_low in ("1080p", "2k", "4k") else "720p"
            video_output_format = "mp4"
        else:
            eff_is_draft = bool(is_draft and not draft_task_id_param)
            if draft_task_id_param:
                raw_dt_res = str(params.get("resolution") or "1080p").strip().lower()
                eff_resolution = raw_dt_res if raw_dt_res in ("1080p", "4k") else "1080p"
            elif eff_is_draft:
                eff_resolution = "480p"
            else:
                eff_resolution = raw_param_res
            video_output_format = (
                "mov" if (is_seedance_2_5_any and raw_out_fmt == "mov" and not eff_is_draft) else "mp4"
            )
        if eff_resolution.lower() == "480p":
            eff_resolution = "480p"

    return VideoPlan(
        provider=vid_provider,
        model_id=vid_model_id,
        provider_name=vid_prov_name,
        ratio=ratio,
        draft=eff_is_draft,
        resolution=eff_resolution,
        output_format=video_output_format,
        is_happywan_provider=is_happywan_provider,
        is_wan3_video=is_wan3_video,
        is_wan22_s2v=is_wan22_s2v,
        is_minimax_h3=is_minimax_h3,
        is_minimax_hailuo_23=is_minimax_hailuo_23,
        is_kling_omni=is_kling_omni,
        is_kling_45=is_kling_45,
        is_kling_v3_std=is_kling_v3_std,
        is_seedance_2_0=is_seedance_2_0,
        is_seedance_2_5_flash=is_seedance_2_5_flash,
        is_seedance_2_5_any=is_seedance_2_5_any,
    )


def validate_draft_upscale(video_plan: VideoPlan, vid_full_spec_exec: str, is_seedance_provider: bool) -> None:
    if _is_happywan_model(vid_full_spec_exec):
        raise ValueError("HappyWan 不支持 Seedance 2.5 两步法样片升清 (draft_task_id)，请使用 Seedance 2.5 旗舰版")
    if not (is_seedance_provider and video_plan.is_seedance_2_5_any and not video_plan.is_seedance_2_5_flash):
        raise ValueError(
            "两步法样片升清 (draft_task_id) 仅火山方舟 Seedance 2.5 旗舰版支持，请切换至 Seedance 2.5 旗舰版"
        )
