"""Simulate one generation using the same resolved inputs and video plan."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any

from app.agents.character_cards import resolve_voice_preset
from app.models.asset import Asset
from app.orchestration.audio_subtitles import (
    _SA15_QUOTED_DIALOGUE_RE,
    _infer_audio_purpose_when_empty,
)
from app.orchestration.direct_dispatch import GenerationIO
from app.orchestration.direct_inputs import GenerationInput
from app.orchestration.direct_result import AudioOutput, Candidate, ImageOutput
from app.orchestration.generation_rules import _coerce_bool
from app.orchestration.media_processing import _resolve_audio_duration_seconds
from app.orchestration.sandbox import (
    synthesize_sandbox_svg,
    synthesize_sandbox_wav,
)
from app.orchestration.upstream_media import _SlottedUpstreamContext
from app.orchestration.video_plan import VideoPlan


async def generate_sandbox(
    io: GenerationIO,
    inputs: GenerationInput,
    *,
    upstream_text: str,
    video_plan: VideoPlan,
    transparent_bg: bool,
    draft_task_id_param: str | None,
    eff_audio_task_pre: str,
    slotted_ctx: _SlottedUpstreamContext,
    synthesize_text: Callable[[str, str], str],
) -> Candidate:
    db = io.db
    node = io.node
    storage = io.storage
    owner_user_id = inputs.owner_user_id
    model_spec = inputs.model_spec
    next_ver = inputs.next_version
    prev_output = inputs.prev_output
    prompt = inputs.prompt
    watermark = inputs.watermark

    params = dict(inputs.params)
    ratio = video_plan.ratio
    pending_assets: list[Asset] = []
    extra_layer_entries: list[dict[str, Any]] = []
    raw_audio_duration = None
    suppress_audio_subtitle_fallback = False
    if node.node_type == "text":
        thinking_effort = str(params.get("thinking_effort") or "fast")
        txt = synthesize_text(prompt, upstream_text)
        mode_label = "专家深度推理" if thinking_effort == "expert" else "快速思考"
        sandbox_reasoning = (
            f"已按「{mode_label}」模式分析提示词与上游上下文并整理结构化回复。" if thinking_effort != "off" else None
        )
        result_entry = {
            "text": txt,
            "reasoning": sandbox_reasoning,
            "provider": "sandbox",
            "model_id": model_spec or "sandbox:doubao-seed-2-1-preview",
        }
        summary = txt.splitlines()[0].lstrip("# ").strip()[:100]

    elif node.node_type in ("image", "video"):
        tag_prompt = f"[Draft 480P] {prompt}" if (node.node_type == "video" and video_plan.draft) else prompt
        svg_bytes = synthesize_sandbox_svg(
            tag_prompt,
            kind=node.node_type,
            ratio=ratio,
            version=next_ver,
            watermark=watermark,
            transparent_bg=transparent_bg,
        )
        result_entry = await io.persist(
            db,
            node,
            storage,
            None,
            svg_bytes,
            "image/svg+xml",
            sandbox_video_preview=node.node_type == "video",
            owner_user_id=owner_user_id,
            prompt=prompt,
            pending_assets=pending_assets,
        )
        result_entry["model_id"] = model_spec or (
            "sandbox:seedream-5.5" if node.node_type == "image" else "sandbox:seedance-2.5"
        )
        result_entry["ratio"] = ratio
        result_entry["watermark"] = watermark
        if node.node_type == "video":
            result_entry["is_draft"] = bool(video_plan.draft)
            result_entry["resolution"] = video_plan.resolution
            result_entry["output_format"] = video_plan.output_format
            if draft_task_id_param:
                result_entry["draft_task_id"] = draft_task_id_param
                result_entry["ratio"] = (
                    str(params.get("ratio") or params.get("aspect_ratio") or "").strip()
                    or str(prev_output.get("ratio") or "").strip()
                    or "16:9"
                )
                sb_dur = 0
                prev_dur_raw_sb = prev_output.get("duration")
                if prev_dur_raw_sb is not None and not isinstance(prev_dur_raw_sb, bool):
                    try:
                        parsed_prev_sb = int(round(float(prev_dur_raw_sb)))
                        if parsed_prev_sb > 0:
                            sb_dur = parsed_prev_sb
                    except (TypeError, ValueError):
                        sb_dur = 0
                result_entry["duration"] = sb_dur if sb_dur > 0 else 5
            else:
                min_vid_dur_sb, max_vid_dur_sb = (
                    (2, 45) if video_plan.is_happywan_provider else (4, 15) if video_plan.is_seedance_2_0 else (4, 30)
                )
                has_exp_dur_sb = (
                    "duration" in params
                    and params.get("duration") is not None
                    and str(params.get("duration")).strip() != ""
                )
                if not has_exp_dur_sb and slotted_ctx.max_audio_drive_duration_sec > 0:
                    sb_dur = max(
                        min_vid_dur_sb,
                        min(
                            max_vid_dur_sb,
                            int(math.ceil(slotted_ctx.max_audio_drive_duration_sec)),
                        ),
                    )
                else:
                    raw_d_val_sb = params.get("duration")
                    raw_d_str_sb = str(raw_d_val_sb if raw_d_val_sb is not None else "5").strip().lower()
                    if raw_d_str_sb in ("-1", "-1s", "auto", "adaptive") or (
                        isinstance(raw_d_val_sb, (int, float))
                        and not isinstance(raw_d_val_sb, bool)
                        and int(raw_d_val_sb) == -1
                    ):
                        sb_dur = 5
                    else:
                        dur_m_sb = re.search(r"-?\d+", raw_d_str_sb)
                        parsed_d_sb = int(dur_m_sb.group(0)) if dur_m_sb else 5
                        sb_dur = 5 if parsed_d_sb <= 0 else max(min_vid_dur_sb, min(max_vid_dur_sb, parsed_d_sb))
                result_entry["duration"] = sb_dur
        elif node.node_type == "image" and _coerce_bool(params.get("layer_decomposition"), False):
            for l_idx, l_label in enumerate(("主体前景层", "环境背景层"), start=1):
                layer_svg = synthesize_sandbox_svg(
                    f"{prompt} · {l_label}",
                    kind="image",
                    ratio=ratio,
                    version=next_ver,
                    watermark=watermark,
                    transparent_bg=True,
                )
                l_entry = await io.persist(
                    db,
                    node,
                    storage,
                    None,
                    layer_svg,
                    "image/svg+xml",
                    owner_user_id=owner_user_id,
                    prompt=f"{prompt} (图层 #{l_idx} · {l_label})",
                    pending_assets=pending_assets,
                )
                l_entry["model_id"] = model_spec or "sandbox:seedream-5.5"
                l_entry["ratio"] = ratio
                l_entry["watermark"] = watermark
                extra_layer_entries.append(l_entry)
        summary = f"{'图像' if node.node_type == 'image' else '视频'} v{next_ver}: {prompt[:72]}"

    elif node.node_type == "audio":
        wav_bytes = synthesize_sandbox_wav(prompt)
        result_entry = await io.persist(
            db,
            node,
            storage,
            None,
            wav_bytes,
            "audio/wav",
            owner_user_id=owner_user_id,
            prompt=prompt,
            pending_assets=pending_assets,
        )
        sb_voice = resolve_voice_preset(
            params.get("voice_id") or params.get("voice_type") or params.get("speaker") or params.get("voice")
        )
        sb_enable_sub = _coerce_bool(params.get("subtitles"), default=False)
        sb_raw_purpose = str(params.get("purpose") or "").strip().lower()
        sb_has_audio_refs = bool(
            slotted_ctx.edge_audio_entries
            or params.get("reference_audios")
            or params.get("reference_audio_url")
            or params.get("reference_audio_urls")
            or params.get("voice_reference_audio_url")
        )
        sb_has_quoted = bool(_SA15_QUOTED_DIALOGUE_RE.search(prompt or ""))
        sb_purpose = (
            sb_raw_purpose
            if sb_raw_purpose
            else _infer_audio_purpose_when_empty(
                node_title=node.title,
                prompt_text=prompt,
                has_voice_signal=bool(sb_voice or sb_has_audio_refs or sb_enable_sub or sb_has_quoted),
            )
        )
        if eff_audio_task_pre in ("separate", "dubbing"):
            sb_purpose = eff_audio_task_pre
            if eff_audio_task_pre == "separate" or (
                eff_audio_task_pre == "dubbing"
                and bool(
                    params.get("custom_subtitle")
                    or (
                        isinstance(params.get("dubbing_config"), dict)
                        and params["dubbing_config"].get("custom_subtitle")
                    )
                )
            ):
                suppress_audio_subtitle_fallback = True
        elif not sb_raw_purpose:
            params["purpose"] = sb_purpose
        if sb_purpose in ("music", "sfx") and not (
            _SA15_QUOTED_DIALOGUE_RE.search(prompt or "") or "{" in (prompt or "")
        ):
            suppress_audio_subtitle_fallback = True
        if sb_purpose in ("voice", "tts", "speech", "narration", "dialogue"):
            result_entry["transcript"] = prompt
        result_entry["purpose"] = sb_purpose
        result_entry["watermark"] = watermark
        result_entry["model_id"] = model_spec or "sandbox:seed-audio-1.0"
        sb_dur = await _resolve_audio_duration_seconds(
            None,
            audio_bytes=wav_bytes,
            audio_url=result_entry.get("url"),
            mime_type="audio/wav",
            prompt=prompt,
            db=db,
            node=node,
            storage=storage,
            owner_user_id=owner_user_id,
        )
        raw_audio_duration = sb_dur
        result_entry["duration"] = sb_dur
        summary = f"音频 v{next_ver}: {prompt[:72]}"
    else:
        raise ValueError(f"Unsupported node_type: {node.node_type}")

    return Candidate(
        entry=result_entry,
        summary=summary,
        provider_name="sandbox",
        pending_assets=pending_assets,
        image=ImageOutput(extra_layer_entries, ratio, transparent_bg) if node.node_type == "image" else None,
        audio=AudioOutput(
            duration=raw_audio_duration,
            suppress_fallback=suppress_audio_subtitle_fallback,
            purpose=params.get("purpose"),
        )
        if node.node_type == "audio"
        else None,
    )
