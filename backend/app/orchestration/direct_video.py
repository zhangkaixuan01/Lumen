"""Video request planning, resumable submission and conversion of the accepted result."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.agents.character_cards import normalize_ark_asset_id
from app.core.database import release_readonly_tx
from app.models.asset import Asset
from app.models.canvas import CanvasNode
from app.orchestration.direct_dispatch import Dispatch, ExecutionCancelledError, GenerationIO
from app.orchestration.direct_inputs import CardReferences, GenerationInput, VisualContext
from app.orchestration.direct_result import Candidate
from app.orchestration.generation_rules import (
    _KLING_LOCAL_VIDEO_ERROR,
    _MINIMAX_LOCAL_AUDIO_ERROR,
    _MINIMAX_LOCAL_VIDEO_ERROR,
    _RAW_ARK_ASSET_LEAK_RE,
    _SEEDANCE_CONTROL_BOILERPLATE_RE,
    _SEEDANCE_LOCAL_VIDEO_ERROR,
    MAX_TOTAL_INLINE_BYTES_SEEDANCE,
    MAX_VIDEO_MIRROR_BYTES,
    _assemble_budgeted_media_prompt,
    _coerce_bool,
    _coerce_seed_int,
    _enforce_inline_payload_budget,
    _extract_card_clean_aliases,
    _infer_video_provider_name,
    _InlinePayloadBudget,
    _safe_num,
    _sub_outside_quotes,
    _video_model_ref_limits,
    _video_vendor_prompt_max_chars,
)
from app.orchestration.input_references import (
    _dedup_labeled_urls,
    _substitute_at_tokens_in_place,
)
from app.orchestration.media_processing import (
    _b64decode_async,
    _maybe_extract_video_last_frame,
    _maybe_extract_video_poster,
    _sync_pending_asset_thumbnail,
)
from app.orchestration.provider_call import video_audit_duration, video_call_options
from app.orchestration.upstream_media import (
    _is_uploaded_media_node,
    _resolve_ref_tokens_to_provider_urls,
    _resolve_ref_tokens_with_labels,
    _SlottedUpstreamContext,
)
from app.orchestration.video_plan import VideoPlan, validate_draft_upscale
from app.providers import (
    MediaGenerationResult,
    VideoGenerationRequest,
    VideoGenProvider,
)
from app.services.usage_audit import AuditHandle
from app.storage.auth import extract_storage_object_key

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, kw_only=True)
class _VideoSubmission:
    provider: VideoGenProvider
    request: VideoGenerationRequest
    audit: dict[str, Any]
    video: VideoPlan
    seed: int | None
    draft_id: str | None


async def generate_video(
    io: GenerationIO,
    inputs: GenerationInput,
    dispatch: Dispatch,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    visual: VisualContext,
    inline_budget: _InlinePayloadBudget | None,
    video_plan: VideoPlan,
    draft_task_id_param: str | None,
    resume_provider_task_id: str | None,
    on_provider_task_created: Callable[[str], Awaitable[None]] | None,
) -> Candidate:
    plan = await _prepare_video(
        io,
        inputs,
        slotted_ctx=slotted_ctx,
        visual=visual,
        inline_budget=inline_budget,
        video_plan=video_plan,
        draft_task_id_param=draft_task_id_param,
    )
    async with dispatch.audit(io.db, resume_id=resume_provider_task_id, **plan.audit) as audit:

        async def task_created(task_id: str) -> None:
            dispatch.dispatched = True
            await audit.attach_vendor_ids(vendor_task_id=task_id)
            if on_provider_task_created is not None:
                await on_provider_task_created(task_id)

        options = video_call_options(
            plan.provider.generate_video, dispatch.progress, dispatch.cancelled, task_created, resume_provider_task_id
        )
        wait_for_task_id = not resume_provider_task_id and "on_task_created" in options
        with dispatch.submit(audit, wait_for_task_id=wait_for_task_id):
            res = await plan.provider.generate_video(plan.request, **options)
        return await _convert_video(io, inputs, plan, res, audit, dispatch)


async def _prepare_video(
    io: GenerationIO,
    inputs: GenerationInput,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    visual: VisualContext,
    inline_budget: _InlinePayloadBudget | None,
    video_plan: VideoPlan,
    draft_task_id_param: str | None,
) -> _VideoSubmission:
    models = io.models
    model_spec = inputs.model_spec
    params = inputs.params
    prompt = inputs.prompt
    watermark = inputs.watermark
    ratio = video_plan.ratio
    if video_plan.provider is not None:
        provider, model_id = video_plan.provider, video_plan.model_id
    else:
        provider, model_id = models.resolve_video(model_spec)
    vid_prov_name = (
        str(getattr(provider, "provider_name", "") or video_plan.provider_name or _infer_video_provider_name(model_id))
        .strip()
        .lower()
    )
    vid_full_spec_exec = f"{vid_prov_name}:{model_id}" if vid_prov_name else model_id
    is_seedance_provider = vid_prov_name == "volcengine"
    coerced_vid_seed = _coerce_seed_int(params.get("seed"))

    if draft_task_id_param:
        validate_draft_upscale(video_plan, vid_full_spec_exec, is_seedance_provider)
        # Step 2 two-step draft upscale (`draft_task`): allow empty prompt, no extra refs/params!
        first_frame: str | None = None
        last_frame: str | None = None
        ref_images: list[str] = []
        ref_videos: list[str] = []
        ref_audios: list[str] = []
        omni_task_type: Any = None
        duration_sec = 0
        gen_audio = _coerce_bool(
            params.get("generate_audio") if params.get("generate_audio") is not None else params.get("with_audio"),
            default=True,
        )
        want_last_frame = _coerce_bool(params.get("return_last_frame"), True)
        enable_web_search = False
        video_extra_params: dict[str, Any] = {}
        effective_prompt = (prompt or "").strip()
    else:
        refs = await _video_references(
            io,
            inputs,
            slotted_ctx=slotted_ctx,
            cards=visual.cards,
            inline_budget=inline_budget,
            video_plan=video_plan,
            vid_prov_name=vid_prov_name,
            vid_full_spec_exec=vid_full_spec_exec,
        )
        first_frame, last_frame = refs.first, refs.last
        ref_images, ref_videos, ref_audios = refs.images, refs.videos, refs.audios
        omni_task_type, raw_mode, use_frame_roles = refs.omni_task, refs.mode, refs.frame_roles

        if video_plan.is_wan22_s2v:
            min_vid_dur, max_vid_dur = (1, 20)
        elif video_plan.is_wan3_video:
            min_vid_dur, max_vid_dur = (2, 30)
        elif video_plan.is_happywan_provider:
            min_vid_dur, max_vid_dur = (2, 45)
        elif video_plan.is_minimax_h3:
            min_vid_dur, max_vid_dur = (4, 15)
        elif video_plan.is_minimax_hailuo_23:
            min_vid_dur, max_vid_dur = (6, 10)
        elif video_plan.is_kling_45:
            min_vid_dur, max_vid_dur = (3, 45)
        elif vid_prov_name == "kling":
            min_vid_dur, max_vid_dur = (3, 15)
        elif video_plan.is_seedance_2_0:
            min_vid_dur, max_vid_dur = (4, 15)
        else:
            min_vid_dur, max_vid_dur = (4, 30)

        has_explicit_duration = (
            "duration" in params and params.get("duration") is not None and str(params.get("duration")).strip() != ""
        )
        if video_plan.is_wan22_s2v:
            if slotted_ctx.max_audio_drive_duration_sec > 0:
                duration_sec = max(
                    1,
                    min(20, int(math.ceil(slotted_ctx.max_audio_drive_duration_sec))),
                )
            else:
                duration_sec = 5
        elif not has_explicit_duration and not use_frame_roles and slotted_ctx.max_audio_drive_duration_sec > 0:
            duration_sec = max(
                min_vid_dur,
                min(max_vid_dur, int(math.ceil(slotted_ctx.max_audio_drive_duration_sec))),
            )
        else:
            raw_dur_val = params.get("duration")
            raw_dur_str = str(raw_dur_val if raw_dur_val is not None else "5").strip().lower()
            is_auto_dur_req = raw_dur_str in ("-1", "-1s", "auto", "adaptive") or (
                isinstance(raw_dur_val, (int, float)) and not isinstance(raw_dur_val, bool) and int(raw_dur_val) == -1
            )
            if is_auto_dur_req:
                duration_sec = -1 if is_seedance_provider else 5
            else:
                dur_m = re.search(r"-?\d+", raw_dur_str)
                parsed_d = int(dur_m.group(0)) if dur_m else 5
                if parsed_d == -1:
                    duration_sec = -1 if is_seedance_provider else 5
                else:
                    duration_sec = max(min_vid_dur, min(max_vid_dur, parsed_d))
        if video_plan.is_minimax_hailuo_23:
            if video_plan.resolution.lower() == "1080p":
                duration_sec = 6
            else:
                duration_sec = 10 if duration_sec >= 8 else 6

        gen_audio = _coerce_bool(
            params.get("generate_audio") if params.get("generate_audio") is not None else params.get("with_audio"),
            default=True,
        )
        want_last_frame = _coerce_bool(params.get("return_last_frame"), True)
        is_pure_t2v = not (first_frame or last_frame or ref_images or ref_videos or ref_audios)
        enable_web_search = bool(is_seedance_provider and is_pure_t2v and _coerce_bool(params.get("web_search"), False))

        video_extra_params = {}
        if vid_prov_name == "dashscope":
            if coerced_vid_seed is not None:
                video_extra_params["seed"] = coerced_vid_seed
            for ds_vid_k in ("prompt_extend", "negative_prompt", "shot_type"):
                if params.get(ds_vid_k) is not None:
                    video_extra_params[ds_vid_k] = params[ds_vid_k]
        elif vid_prov_name == "minimax":
            for mm_vid_k in ("prompt_optimizer", "fast_pretreatment"):
                if params.get(mm_vid_k) is not None:
                    video_extra_params[mm_vid_k] = params[mm_vid_k]
        elif vid_prov_name == "kling":
            if params.get("kling_mode") is not None:
                video_extra_params["kling_mode"] = params["kling_mode"]
            raw_kmode = str(params.get("mode") or "").strip().lower()
            if raw_kmode in ("std", "pro"):
                video_extra_params["mode"] = raw_kmode
            for kl_vid_k in (
                "sound",
                "negative_prompt",
                "cfg_scale",
                "camera_control",
            ):
                if params.get(kl_vid_k) is not None:
                    video_extra_params[kl_vid_k] = params[kl_vid_k]
        else:
            # Strip legacy/unsupported params (`camera_fixed`, `seed`, `frames`, `prompt_extend`,
            # non-"default" `service_tier`) from Volcengine Seedance requests.
            raw_stier = str(params.get("service_tier") or "").strip().lower()
            if raw_stier == "default":
                video_extra_params["service_tier"] = "default"

        _enforce_inline_payload_budget(
            [first_frame, last_frame, *ref_images, *ref_videos, *ref_audios],
            limit_bytes=MAX_TOTAL_INLINE_BYTES_SEEDANCE,
        )

        # Wan 3.0 reference video duration sum preflight (`sum <= 15s` and `sum + out_dur <= 30s`)
        if video_plan.is_wan3_video and ref_videos:
            wan3_vmeta_by_url = {str(m.get("url") or ""): m for m in slotted_ctx.upstream_video_meta}
            total_wan3_ref_vid_dur = 0.0
            for rv_u in ref_videos:
                vm_w3 = wan3_vmeta_by_url.get(rv_u)
                if not vm_w3 or vm_w3.get("duration") is None:
                    continue
                vd_w3 = _safe_num(vm_w3.get("duration"), 0.0)
                if vd_w3 > 3600.0:
                    vd_w3 /= 1000.0
                if vd_w3 > 0.0:
                    total_wan3_ref_vid_dur += vd_w3
            if total_wan3_ref_vid_dur > 15.05:
                raise ValueError(
                    f"万相 Wan 3.0 参考视频累计时长（{total_wan3_ref_vid_dur:.1f}s）超出 15 秒上限，"
                    "请裁剪或减少参考视频后重试"
                )
            if total_wan3_ref_vid_dur > 0.0 and (total_wan3_ref_vid_dur + max(2, duration_sec)) > 30.05:
                raise ValueError(
                    f"万相 Wan 3.0 参考视频累计时长（{total_wan3_ref_vid_dur:.1f}s）与输出时长"
                    f"（{duration_sec}s）之和超出 30 秒上限，请缩短生成时长或裁剪参考视频"
                )

        # Seedance preflight duration validation for known upstream video/audio durations
        if is_seedance_provider and not use_frame_roles:
            max_ref_dur_cap = 15.0 if video_plan.is_seedance_2_0 else 30.0
            vid_meta_by_url = {str(m.get("url") or ""): m for m in slotted_ctx.upstream_video_meta}
            aud_meta_by_url = {str(m.get("url") or ""): m for m in slotted_ctx.upstream_audio_meta}
            total_ref_vid_dur = 0.0
            for rv_u in ref_videos:
                vm = vid_meta_by_url.get(rv_u)
                if not vm or vm.get("duration") is None:
                    continue
                vd = _safe_num(vm.get("duration"), 0.0)
                if vd > 3600.0:
                    vd /= 1000.0
                if vd > 0.0:
                    if raw_mode == "edit" and not video_plan.is_seedance_2_0 and vd < 4.0:
                        raise ValueError(
                            f"Seedance 2.5 视频编辑模式要求参考视频时长不少于 4 秒"
                            f"（当前「{vm.get('title') or '参考视频'}」为 {vd:.1f}s），"
                            "请更换视频或改用参考生成模式"
                        )
                    total_ref_vid_dur += vd
            if total_ref_vid_dur > max_ref_dur_cap + 0.05:
                raise ValueError(
                    f"Seedance 参考视频累计时长（{total_ref_vid_dur:.1f}s）超出模型上限"
                    f"（{int(max_ref_dur_cap)}s），请裁剪或减少参考视频后重试"
                )
            total_ref_aud_dur = 0.0
            for ra_u in ref_audios:
                am = aud_meta_by_url.get(ra_u)
                if not am or am.get("duration") is None:
                    continue
                ad = _safe_num(am.get("duration"), 0.0)
                if ad > 3600.0:
                    ad /= 1000.0
                if ad > 0.0:
                    total_ref_aud_dur += ad
            if total_ref_aud_dur > max_ref_dur_cap + 0.05:
                raise ValueError(
                    f"Seedance 参考音频累计时长（{total_ref_aud_dur:.1f}s）超出模型上限"
                    f"（{int(max_ref_dur_cap)}s），请裁剪或减少参考音频后重试"
                )

        effective_prompt = await _video_prompt(
            io,
            inputs,
            visual=visual,
            slotted_ctx=slotted_ctx,
            refs=refs,
            video_plan=video_plan,
            vid_prov_name=vid_prov_name,
            model_id=model_id,
        )

    vid_req_kwargs: dict[str, Any] = {
        "model_id": model_id,
        "prompt": effective_prompt,
        "first_frame_url": first_frame,
        "last_frame_url": last_frame,
        "reference_image_urls": ref_images,
        "reference_video_urls": ref_videos,
        "reference_audio_urls": ref_audios,
        "ratio": ratio,
        "duration_seconds": duration_sec,
        "resolution": video_plan.resolution,
        "output_format": video_plan.output_format,
        "omni_reference_task_type": omni_task_type,
        "generate_audio": gen_audio,
        "return_last_frame": want_last_frame,
        "draft": video_plan.draft,
        "watermark": watermark,
        "params": video_extra_params,
    }
    _vreq_fields = getattr(VideoGenerationRequest, "__dataclass_fields__", {})
    if "draft_task_id" in _vreq_fields:
        vid_req_kwargs["draft_task_id"] = draft_task_id_param
    elif draft_task_id_param:
        video_extra_params["draft_task_id"] = draft_task_id_param
    if "web_search" in _vreq_fields:
        vid_req_kwargs["web_search"] = enable_web_search
    elif enable_web_search:
        video_extra_params["web_search"] = True

    if draft_task_id_param:
        vid_action = "video_draft_upscale"
    elif video_plan.draft:
        vid_action = "video_draft"
    elif omni_task_type in ("edit", "extend", "reference"):
        vid_action = f"video_{omni_task_type}"
    elif first_frame or last_frame:
        vid_action = "video_i2v"
    else:
        vid_action = "video_t2v"
    vid_audit_kwargs: dict[str, Any] = {
        "category": "video",
        "provider": getattr(provider, "provider_name", None),
        "model_id": model_id,
        "action": vid_action,
        "input_summary": prompt or (f"样片升清({video_plan.resolution})" if draft_task_id_param else ""),
        "input_payload": {
            "prompt": effective_prompt,
            "refs": {
                "first_frame": first_frame,
                "last_frame": last_frame,
                "images": ref_images,
                "videos": ref_videos,
                "audios": ref_audios,
            },
            "draft_task_id": draft_task_id_param,
        },
        "params": {
            "ratio": ratio,
            "duration": duration_sec,
            "resolution": video_plan.resolution,
            "output_format": video_plan.output_format,
            "omni_reference_task_type": omni_task_type,
            "generate_audio": gen_audio,
            "draft": video_plan.draft,
            "web_search": enable_web_search,
            "watermark": watermark,
            "video_input": bool(ref_videos),
            **video_extra_params,
        },
        "parent_vendor_task_id": draft_task_id_param,
    }

    return _VideoSubmission(
        provider=provider,
        request=VideoGenerationRequest(**vid_req_kwargs),
        audit=vid_audit_kwargs,
        video=video_plan,
        seed=coerced_vid_seed,
        draft_id=draft_task_id_param,
    )


type _LabeledMedia = tuple[str, list[str], list[str]]


@dataclass(frozen=True, slots=True, kw_only=True)
class _VideoReferences:
    mode: str
    frame_roles: bool
    first: str | None
    last: str | None
    omni_task: str | None
    image_entries: list[_LabeledMedia]
    video_entries: list[_LabeledMedia]
    audio_entries: list[_LabeledMedia]
    raw_images: list[Any]
    explicit_images: list[tuple[str, str | None]]

    @property
    def images(self) -> list[str]:
        return [url for url, _, _ in self.image_entries]

    @property
    def videos(self) -> list[str]:
        return [url for url, _, _ in self.video_entries]

    @property
    def audios(self) -> list[str]:
        return [url for url, _, _ in self.audio_entries]


async def _video_references(
    io: GenerationIO,
    inputs: GenerationInput,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    cards: CardReferences,
    inline_budget: _InlinePayloadBudget | None,
    video_plan: VideoPlan,
    vid_prov_name: str,
    vid_full_spec_exec: str,
) -> _VideoReferences:
    db = io.db
    node = io.node
    canvas_id = io.node.canvas_id
    storage = io.storage
    owner_user_id = inputs.owner_user_id
    params = inputs.params
    character_ref_entries_standard = cards.standard
    ark_only_unusable_card_names = cards.ark_only
    character_ref_entries_seedance = cards.seedance
    character_ref_images = cards.images
    is_seedance_provider = vid_prov_name == "volcengine"
    max_vid_imgs, max_vid_vids, max_vid_auds = _video_model_ref_limits(vid_full_spec_exec)
    disallow_vid_b64_exec = vid_prov_name in ("volcengine", "kling", "minimax")
    disallowed_vid_b64_err = (
        _SEEDANCE_LOCAL_VIDEO_ERROR
        if is_seedance_provider
        else (
            _KLING_LOCAL_VIDEO_ERROR
            if vid_prov_name == "kling"
            else (_MINIMAX_LOCAL_VIDEO_ERROR if vid_prov_name == "minimax" else None)
        )
    )
    if slotted_ctx.dropped_local_video_urls and max_vid_vids > 0:
        if is_seedance_provider:
            raise ValueError(_SEEDANCE_LOCAL_VIDEO_ERROR)
        if vid_prov_name == "kling":
            raise ValueError(_KLING_LOCAL_VIDEO_ERROR)
        if vid_prov_name == "minimax":
            raise ValueError(_MINIMAX_LOCAL_VIDEO_ERROR)
    if not is_seedance_provider:
        for raw_param_seq in (
            params.get("reference_images"),
            params.get("reference_videos"),
            params.get("reference_audios"),
            [
                params.get("first_frame_url"),
                params.get("first_frame"),
                params.get("last_frame_url"),
                params.get("last_frame"),
            ],
        ):
            if isinstance(raw_param_seq, (list, tuple)):
                for raw_ptok in raw_param_seq:
                    ptok_s = str(raw_ptok or "").strip()
                    if ptok_s.startswith(("asset://", "asset-")):
                        raise ValueError(
                            "asset:// 数字人资产仅火山方舟 Seedance 支持，"
                            "当前视频平台无法解析 asset://，请改传普通参考图片或切换至 Seedance 模型"
                        )
    if slotted_ctx.dropped_media_refs:
        bad_titles = "、".join(dict.fromkeys(item[0] for item in slotted_ctx.dropped_media_refs[:3]))
        raise RuntimeError(
            f"上游参考素材节点「{bad_titles}」读取或编码失败，已中止生成以防退化为纯文生视频，"
            "请检查原素材是否已失效、格式异常或超出体积上限"
        )

    explicit_mode_val = params.get("omni_reference_task_type") or params.get("video_mode")
    raw_mode = str(explicit_mode_val or "").strip().lower()
    if raw_mode in ("edit", "extend") and not (is_seedance_provider or video_plan.is_wan3_video):
        mode_cn = "原生视频编辑（edit）" if raw_mode == "edit" else "原生视频延长（extend）"
        raise ValueError(
            f"当前视频模型（{vid_full_spec_exec}）不支持{mode_cn}；"
            "请切换至火山方舟 Seedance（2.0 / 2.5 / 2.5 Flash / 2.6）"
            "或阿里云百炼万相 Wan 3.0（dashscope:wan3.0-video），或改用尾帧续接模式"
        )
    raw_vref_imgs = params.get("reference_images")
    raw_vref_imgs_list: list[Any] = (
        list(raw_vref_imgs)
        if isinstance(raw_vref_imgs, list)
        else ([raw_vref_imgs] if isinstance(raw_vref_imgs, str) and raw_vref_imgs.strip() else [])
    )
    for single_vrk in ("reference_image_url", "image_url"):
        single_vrv = str(params.get(single_vrk) or "").strip()
        if single_vrv and single_vrv not in raw_vref_imgs_list:
            raw_vref_imgs_list.append(single_vrv)
    explicit_vref_img_pairs = (
        await _resolve_ref_tokens_with_labels(
            raw_vref_imgs_list,
            db=db,
            canvas_id=canvas_id,
            context_node=node,
            storage=storage,
            requester_user_id=owner_user_id,
            allow_ark_asset=is_seedance_provider,
            allow_tos_uri=False,
            inline_budget=inline_budget,
        )
        if raw_vref_imgs_list
        else []
    )
    explicit_vref_imgs = [u for u, _ in explicit_vref_img_pairs]
    slot_first_frame = slotted_ctx.slot_first_frame
    slot_last_frame = slotted_ctx.slot_last_frame
    unslotted_edge_images = slotted_ctx.unslotted_edge_images
    slotted_ref_images = slotted_ctx.slotted_ref_images

    raw_vref_vids = params.get("reference_videos")
    has_nonempty_raw_vref_vids = isinstance(raw_vref_vids, list) and any(str(v or "").strip() for v in raw_vref_vids)
    if max_vid_vids == 0 and (bool(slotted_ctx.raw_upstream_video_urls) or has_nonempty_raw_vref_vids):
        raise ValueError(
            f"当前视频模型（{vid_full_spec_exec}）不支持参考视频输入；"
            "请断开参考视频连线，或切换至支持参考视频的多模态模型"
            "（如 Seedance、Wan 3.0 / HappyWan、kling:kling-v3-omni 或 minimax:MiniMax-H3）"
        )
    if slotted_ctx.dropped_local_video_urls and disallowed_vid_b64_err:
        raise ValueError(disallowed_vid_b64_err)
    explicit_vref_vid_pairs = (
        await _resolve_ref_tokens_with_labels(
            raw_vref_vids,
            db=db,
            canvas_id=canvas_id,
            context_node=node,
            storage=storage,
            requester_user_id=owner_user_id,
            allow_base64=not disallow_vid_b64_exec,
            allow_ark_asset=is_seedance_provider,
            allow_tos_uri=False,
            disallowed_base64_error=disallowed_vid_b64_err,
            inline_budget=inline_budget,
        )
        if isinstance(raw_vref_vids, list) and raw_vref_vids
        else []
    )
    merged_vref_vid_entries = _dedup_labeled_urls(
        [
            *((u, lbl, None) for u, lbl in explicit_vref_vid_pairs),
            *((u, lbl, None) for lbl, u in slotted_ctx.edge_video_entries),
        ]
    )
    if max_vid_vids == 0 and merged_vref_vid_entries:
        raise ValueError(
            f"当前视频模型（{vid_full_spec_exec}）不支持参考视频输入；"
            "请断开参考视频连线，或切换至支持参考视频的多模态模型"
            "（如 Seedance、Wan 3.0 / HappyWan、kling:kling-v3-omni 或 minimax:MiniMax-H3）"
        )
    merged_vref_vids = [u for u, _, _ in merged_vref_vid_entries]

    raw_vref_auds = params.get("reference_audios")
    explicit_vref_aud_pairs = (
        await _resolve_ref_tokens_with_labels(
            raw_vref_auds,
            db=db,
            canvas_id=canvas_id,
            context_node=node,
            storage=storage,
            requester_user_id=owner_user_id,
            allow_ark_asset=is_seedance_provider,
            allow_tos_uri=False,
            inline_budget=inline_budget,
        )
        if isinstance(raw_vref_auds, list) and raw_vref_auds
        else []
    )
    merged_vref_aud_entries = _dedup_labeled_urls(
        [
            *((u, lbl, None) for u, lbl in explicit_vref_aud_pairs),
            *((u, lbl, None) for lbl, u in slotted_ctx.edge_audio_entries),
        ]
    )
    if max_vid_auds == 0 and merged_vref_aud_entries:
        raise ValueError(
            f"当前视频模型（{vid_full_spec_exec}）不支持参考音频输入；"
            "请断开参考音频连线，或切换至支持音频驱动的视频模型"
            "（如 Seedance、Wan 3.0 / HappyWan、Wan 2.2 数字人口型或 minimax:MiniMax-H3）"
        )
    merged_vref_auds = [u for u, _, _ in merged_vref_aud_entries]

    # NEVER promote `asset://` URLs into `first_frame` or `last_frame`!
    raw_safe_ff = await _resolve_ref_tokens_to_provider_urls(
        [params.get("first_frame_url") or params.get("first_frame")],
        db=db,
        canvas_id=canvas_id,
        context_node=node,
        storage=storage,
        requester_user_id=owner_user_id,
        allow_ark_asset=False,
        allow_tos_uri=False,
        inline_budget=inline_budget,
    )
    raw_safe_lf = await _resolve_ref_tokens_to_provider_urls(
        [params.get("last_frame_url") or params.get("last_frame")],
        db=db,
        canvas_id=canvas_id,
        context_node=node,
        storage=storage,
        requester_user_id=owner_user_id,
        allow_ark_asset=False,
        allow_tos_uri=False,
        inline_budget=inline_budget,
    )
    safe_ff = [
        u
        for u in raw_safe_ff
        if not u.startswith("asset://")
        and u not in slotted_ref_images
        and (not slot_last_frame or u != slot_last_frame)
    ]
    safe_lf = [
        u
        for u in raw_safe_lf
        if not u.startswith("asset://")
        and u not in slotted_ref_images
        and (not slot_first_frame or u != slot_first_frame)
    ]

    if video_plan.is_minimax_hailuo_23:
        non_card_hailuo_imgs = list(
            dict.fromkeys(
                [
                    *([slot_first_frame] if slot_first_frame else []),
                    *safe_ff,
                    *explicit_vref_imgs,
                    *[u for u in slotted_ctx.all_edge_images if not u.startswith("asset://")],
                ]
            )
        )
        has_any_hailuo_lf = bool(
            slot_last_frame or safe_lf or str(params.get("last_frame_url") or params.get("last_frame") or "").strip()
        )
        if has_any_hailuo_lf or len(non_card_hailuo_imgs) > 1:
            raise ValueError(
                "海螺 MiniMax-Hailuo-2.3 系列仅支持首帧图生视频，不支持尾帧约束；首尾帧过渡请切换至 minimax:MiniMax-H3"
            )

    is_edit_or_extend = raw_mode in ("edit", "extend")
    is_explicit_reference = raw_mode == "reference"
    is_first_last_mode = raw_mode == "first_last"
    has_explicit_frame_urls = bool(safe_ff or safe_lf)
    has_frame_slots = bool(slot_first_frame or slot_last_frame)
    has_omni_drive_slots = bool(slotted_ctx.has_slot_audio_drive or slotted_ctx.has_slot_video_ref)

    # Route `reference` or `audio_drive`/`video_ref` slots to omni-reference cleanly.
    non_asset_char_imgs = [u for u in character_ref_images if not u.startswith("asset://")]
    has_standalone_char_first_frame = (
        is_first_last_mode
        and not has_explicit_frame_urls
        and not has_frame_slots
        and not unslotted_edge_images
        and not explicit_vref_imgs
        and not slotted_ref_images
        and not merged_vref_vids
        and not merged_vref_auds
        and bool(non_asset_char_imgs)
    )
    if is_edit_or_extend or is_explicit_reference:
        use_frame_roles = False
    elif has_omni_drive_slots and not (is_first_last_mode and has_frame_slots):
        use_frame_roles = False
    else:
        use_frame_roles = (
            has_frame_slots
            or has_explicit_frame_urls
            or (is_first_last_mode and bool(unslotted_edge_images))
            or has_standalone_char_first_frame
        )

    first_frame = None
    last_frame = None
    if use_frame_roles:
        # Live edge `slot_first_frame` / `slot_last_frame` ALWAYS take priority over
        # static `params.first_frame_url` / `params.last_frame_url` (`R-07`).
        if slot_first_frame and not slot_first_frame.startswith("asset://"):
            first_frame = slot_first_frame
        elif safe_ff:
            first_frame = safe_ff[0]
        elif unslotted_edge_images:
            first_frame = next(
                (u for u in unslotted_edge_images if not u.startswith("asset://")),
                None,
            )
        elif has_standalone_char_first_frame:
            first_frame = non_asset_char_imgs[0]

        manual_unslotted_images = [u for u in slotted_ctx.manual_unslotted_edge_images if not u.startswith("asset://")]
        if slot_last_frame and not slot_last_frame.startswith("asset://"):
            last_frame = slot_last_frame
        elif safe_lf:
            last_frame = safe_lf[0]
        elif is_first_last_mode:
            if not slot_first_frame and not safe_ff and len(manual_unslotted_images) > 1:
                last_frame = manual_unslotted_images[1]
            elif (
                (slot_first_frame or safe_ff) and manual_unslotted_images and manual_unslotted_images[0] != first_frame
            ):
                last_frame = manual_unslotted_images[0]

        if first_frame is None and last_frame is None:
            use_frame_roles = False

    # Preserve natural deterministic edge order; NEVER inject stale `first_frame_url` in edit/extend!
    char_entries_for_vid = character_ref_entries_seedance if is_seedance_provider else character_ref_entries_standard
    merged_omni_img_entries = _dedup_labeled_urls(
        [
            *((u, lbl, None) for u, lbl in explicit_vref_img_pairs),
            *((u, lbl, None) for lbl, u in slotted_ctx.edge_image_entries),
            *char_entries_for_vid,
        ]
    )
    if not is_seedance_provider:
        merged_omni_img_entries = [
            (u, nts, cns) for u, nts, cns in merged_omni_img_entries if not u.startswith("asset://")
        ]
        if ark_only_unusable_card_names and not first_frame and not last_frame and not merged_omni_img_entries:
            bad_ark_cards = "、".join(dict.fromkeys(ark_only_unusable_card_names))
            raise ValueError(
                f"角色卡「{bad_ark_cards}」仅绑定了火山方舟专属资产（asset://），"
                "当前视频平台无法使用 asset://，"
                "请先为角色卡补充画布参考图片或切换至火山方舟 Seedance 模型"
            )

    # Single-image I2V `@角色` / `reference` promotion on non-omni I2V models
    # (`kling-v3`, `kling-4.5-preview`, `MiniMax-Hailuo-2.3*`, `wan2.2-s2v`)!
    is_non_omni_single_i2v = (
        video_plan.is_kling_v3_std
        or video_plan.is_kling_45
        or video_plan.is_minimax_hailuo_23
        or video_plan.is_wan22_s2v
    )
    if video_plan.is_wan22_s2v or video_plan.is_minimax_hailuo_23:
        last_frame = None
    if is_non_omni_single_i2v and first_frame is None and merged_omni_img_entries:
        promo_imgs = [
            u
            for u, _, _ in merged_omni_img_entries
            if not u.startswith("asset://") and (not last_frame or u != last_frame)
        ]
        if promo_imgs:
            first_frame = promo_imgs[0]
            if (
                last_frame is None
                and not video_plan.is_wan22_s2v
                and not video_plan.is_minimax_hailuo_23
                and len(promo_imgs) > 1
            ):
                last_frame = promo_imgs[1]
            use_frame_roles = True
    if (video_plan.is_kling_v3_std or video_plan.is_kling_45) and last_frame and not first_frame:
        raise ValueError(
            "可灵 Kling 3.0 / 4.5 使用尾帧（last_frame）时必须同时绑定首帧画面（first_frame），"
            "请补充首帧或改连至首帧槽位"
        )

    # Model-aware reference caps across all 4 platforms
    final_img_entries = [] if use_frame_roles else merged_omni_img_entries[:max_vid_imgs]
    final_vid_entries = [] if use_frame_roles else merged_vref_vid_entries[:max_vid_vids]
    final_aud_entries = (
        merged_vref_aud_entries[:max_vid_auds] if (video_plan.is_wan22_s2v or not use_frame_roles) else []
    )

    ref_images = [u for u, _, _ in final_img_entries]
    ref_videos = [u for u, _, _ in final_vid_entries]
    ref_audios = [u for u, _, _ in final_aud_entries]
    if vid_prov_name == "minimax" and any(str(au or "").strip().lower().startswith("data:") for au in ref_audios):
        raise ValueError(_MINIMAX_LOCAL_AUDIO_ERROR)

    # Wan 2.2 S2V preflight: MUST have 1 image + 1 audio, audio duration <= 20.0s!
    if video_plan.is_wan22_s2v:
        has_s2v_img = bool(first_frame or ref_images)
        has_s2v_aud = bool(ref_audios)
        if not has_s2v_img or not has_s2v_aud:
            raise ValueError("万相 Wan 2.2 数字人口型需要同时连接 1 张人像图片与 1 段人声音频")
        s2v_aud_meta_by_url = {str(m.get("url") or ""): m for m in slotted_ctx.upstream_audio_meta}
        known_s2v_aud_dur = 0.0
        for ra_u in ref_audios:
            am_s2v = s2v_aud_meta_by_url.get(ra_u)
            if am_s2v and am_s2v.get("duration") is not None:
                ad_s2v = _safe_num(am_s2v.get("duration"), 0.0)
                if ad_s2v > 3600.0:
                    ad_s2v /= 1000.0
                known_s2v_aud_dur = max(known_s2v_aud_dur, ad_s2v)
        if known_s2v_aud_dur <= 0.0 and slotted_ctx.max_audio_drive_duration_sec > 0:
            known_s2v_aud_dur = float(slotted_ctx.max_audio_drive_duration_sec)
        if known_s2v_aud_dur > 20.2:
            raise ValueError(
                "万相 Wan 2.2 数字人口型单段驱动音频需 ≤ 20 秒，请先用音频剪辑切分或改用 Wan 3.0 / HappyWan"
            )

    has_any_omni_refs = bool(ref_images or ref_videos or ref_audios)
    if use_frame_roles:
        omni_task_type = None
    elif raw_mode in ("auto", "edit", "extend"):
        omni_task_type = raw_mode
    elif raw_mode == "reference":
        omni_task_type = "reference" if has_any_omni_refs else None
    elif slotted_ctx.has_slot_video_ref and ref_videos:
        omni_task_type = "reference"
    elif has_any_omni_refs and (raw_mode in ("", "reference", "first_last") or slotted_ctx.has_slot_audio_drive):
        omni_task_type = "reference"
    else:
        omni_task_type = None

    return _VideoReferences(
        mode=raw_mode,
        frame_roles=use_frame_roles,
        first=first_frame,
        last=last_frame,
        omni_task=omni_task_type,
        image_entries=final_img_entries,
        video_entries=final_vid_entries,
        audio_entries=final_aud_entries,
        raw_images=raw_vref_imgs_list,
        explicit_images=explicit_vref_img_pairs,
    )


async def _video_prompt(
    io: GenerationIO,
    inputs: GenerationInput,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    visual: VisualContext,
    refs: _VideoReferences,
    video_plan: VideoPlan,
    vid_prov_name: str,
    model_id: str,
) -> str:
    cards = visual.cards
    production_bible = visual.production_bible
    capped_upstream_text = visual.upstream
    inject_upstream_text = visual.inject_upstream
    raw_mode, use_frame_roles = refs.mode, refs.frame_roles
    first_frame, last_frame = refs.first, refs.last
    final_img_entries, final_vid_entries, final_aud_entries = refs.image_entries, refs.video_entries, refs.audio_entries
    ref_images, ref_videos, ref_audios = refs.images, refs.videos, refs.audios
    raw_vref_imgs_list, explicit_vref_img_pairs = refs.raw_images, refs.explicit_images
    db = io.db
    node = io.node
    canvas_id = io.node.canvas_id
    storage = io.storage
    owner_user_id = inputs.owner_user_id
    params = inputs.params
    prompt = inputs.prompt
    all_cards = cards.all_cards
    matched_cards = cards.matched
    char_aliases_by_name_low = cards.aliases
    character_ref_entries_standard = cards.standard
    character_ref_entries_seedance = cards.seedance
    is_seedance_provider = vid_prov_name == "volcengine"
    # Cross-Vendor Video Prompt Dialect Compiler:
    # - Volcengine Seedance: `@图片1` / `@视频1` / `@音频1`
    # - Kling 3.0 Omni: `角色（<<<image_N>>>）` / `<<<image_N>>>` / `<<<video_N>>>`
    # - Bailian Wan 3.0 & HappyWan: `图N` / `视频N` / `音频N` (without `@`)
    # - Non-omni I2V & MiniMax-H3: clean character name + brief visual anchor (no `@图片1`)
    raw_vid_prompt = prompt or ""
    if not is_seedance_provider and raw_vid_prompt:
        raw_vid_prompt = _SEEDANCE_CONTROL_BOILERPLATE_RE.sub("", raw_vid_prompt).strip()

    is_dashscope_omni_dialect = vid_prov_name == "dashscope" and not video_plan.is_wan22_s2v and not use_frame_roles
    is_kling_omni_dialect = video_plan.is_kling_omni and not use_frame_roles

    def _fmt_vid_img_tag(idx_n: int) -> str:
        if is_kling_omni_dialect:
            return f"<<<image_{idx_n}>>>"
        if is_dashscope_omni_dialect:
            return f"图{idx_n}"
        return f"@图片{idx_n}"

    def _fmt_vid_vid_tag(idx_n: int) -> str:
        if is_kling_omni_dialect:
            return f"<<<video_{idx_n}>>>"
        if is_dashscope_omni_dialect:
            return f"视频{idx_n}"
        return f"@视频{idx_n}"

    def _fmt_vid_aud_tag(idx_n: int) -> str:
        if is_dashscope_omni_dialect:
            return f"音频{idx_n}"
        return f"@音频{idx_n}"

    char_first_img_idx: dict[str, int] = {}
    vid_token_map: dict[str, str] = {}
    vid_char_tokens: set[str] = set()
    seen_vid_keys_low: set[str] = set()
    for idx_i, (_u, ntitles, cnames) in enumerate(final_img_entries, start=1):
        img_tag_i = _fmt_vid_img_tag(idx_i)
        for nt in ntitles:
            nt_low = nt.lower()
            if nt_low not in seen_vid_keys_low:
                seen_vid_keys_low.add(nt_low)
                vid_token_map[nt] = img_tag_i
        for cn in cnames:
            cn_low = cn.lower()
            char_first_img_idx.setdefault(cn_low, idx_i)
            vid_char_tokens.add(cn)
            if cn_low not in seen_vid_keys_low:
                seen_vid_keys_low.add(cn_low)
                vid_token_map[cn] = img_tag_i
    for idx_v, (_u, ntitles, _cnames) in enumerate(final_vid_entries, start=1):
        vid_tag_v = _fmt_vid_vid_tag(idx_v)
        for nt in ntitles:
            nt_low = nt.lower()
            if nt_low not in seen_vid_keys_low:
                seen_vid_keys_low.add(nt_low)
                vid_token_map[nt] = vid_tag_v
    if not is_kling_omni_dialect:
        for idx_a, (_u, ntitles, _cnames) in enumerate(final_aud_entries, start=1):
            aud_tag_a = _fmt_vid_aud_tag(idx_a)
            for nt in ntitles:
                nt_low = nt.lower()
                if nt_low not in seen_vid_keys_low:
                    seen_vid_keys_low.add(nt_low)
                    vid_token_map[nt] = aud_tag_a
    # Register bound card aliases after primary names & node titles so primary names win
    for idx_i, (_u, _ntitles, cnames) in enumerate(final_img_entries, start=1):
        img_tag_i = _fmt_vid_img_tag(idx_i)
        for cn in cnames:
            for al in char_aliases_by_name_low.get(cn.lower(), ()):
                al_low = al.lower()
                if al_low not in seen_vid_keys_low:
                    seen_vid_keys_low.add(al_low)
                    vid_token_map[al] = img_tag_i
                    vid_char_tokens.add(al)

    preserve_vid_tokens = [
        *slotted_ctx.upstream_node_titles,
        *(str(c.get("name") or "").strip() for c in all_cards if isinstance(c, dict)),
        *(al for c in all_cards if isinstance(c, dict) for al in _extract_card_clean_aliases(c)),
    ]
    if (is_seedance_provider or is_kling_omni_dialect or is_dashscope_omni_dialect) and not use_frame_roles:
        vid_prompt_body = (
            _substitute_at_tokens_in_place(
                raw_vid_prompt,
                vid_token_map,
                preserve_tokens=preserve_vid_tokens,
                skip_quotes=True,
                character_tokens=vid_char_tokens,
                prevent_numeric_adhesion=not is_kling_omni_dialect,
            )
            if vid_token_map
            else raw_vid_prompt
        )
        if is_kling_omni_dialect and vid_prompt_body:
            n_ref_imgs_kl = len(ref_images)
            n_ref_vids_kl = len(ref_videos)

            def _repl_kling_img(m: re.Match[str]) -> str:
                idx_val = int(m.group(1) or m.group(2) or m.group(3) or "0")
                return f"<<<image_{idx_val}>>>" if 1 <= idx_val <= n_ref_imgs_kl else ""

            def _repl_kling_vid(m: re.Match[str]) -> str:
                idx_val = int(m.group(1) or m.group(2) or m.group(3) or "0")
                return f"<<<video_{idx_val}>>>" if 1 <= idx_val <= n_ref_vids_kl else ""

            vid_prompt_body = _sub_outside_quotes(r"@音频\s*\d+", "", vid_prompt_body)
            vid_prompt_body = _sub_outside_quotes(
                r"<<<image_(\d+)>>>|@?图片\s*(\d+)|(?:(?<=^)|(?<=[\s，,。；;：:！!？?（(【\[、参考见如与和]))图\s*(\d+)",
                _repl_kling_img,
                vid_prompt_body,
            )
            vid_prompt_body = _sub_outside_quotes(
                r"<<<video_(\d+)>>>|@视频\s*(\d+)|(?:(?<=^)|(?<=[\s，,。；;：:！!？?（(【\[、参考见如与和]))视频\s*(\d+)",
                _repl_kling_vid,
                vid_prompt_body,
            )
            vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
            vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()
        elif is_dashscope_omni_dialect and vid_prompt_body:
            n_ref_imgs_ds = len(ref_images)
            n_ref_vids_ds = len(ref_videos)
            vid_prompt_body = _sub_outside_quotes(
                r"<<<image_(\d+)>>>",
                lambda m: f"图{int(m.group(1))}" if 1 <= int(m.group(1)) <= n_ref_imgs_ds else "",
                vid_prompt_body,
            )
            vid_prompt_body = _sub_outside_quotes(
                r"<<<video_(\d+)>>>",
                lambda m: f"视频{int(m.group(1))}" if 1 <= int(m.group(1)) <= n_ref_vids_ds else "",
                vid_prompt_body,
            )
            vid_prompt_body = _sub_outside_quotes(r"@图片\s*(\d+)", r"图\1", vid_prompt_body)
            vid_prompt_body = _sub_outside_quotes(r"@视频\s*(\d+)", r"视频\1", vid_prompt_body)
            vid_prompt_body = _sub_outside_quotes(r"@音频\s*(\d+)", r"音频\1", vid_prompt_body)
            vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
            vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()
        elif is_seedance_provider and vid_prompt_body and "<<<" in vid_prompt_body:
            n_ref_imgs_sd = len(ref_images)
            n_ref_vids_sd = len(ref_videos)

            def _repl_sd_img(m: re.Match[str]) -> str:
                idx_n = int(m.group(1))
                if not (1 <= idx_n <= n_ref_imgs_sd):
                    return ""
                nxt = m.string[m.end() : m.end() + 1]
                return f"@图片{idx_n} " if (nxt and nxt.isascii() and nxt.isdigit()) else f"@图片{idx_n}"

            def _repl_sd_vid(m: re.Match[str]) -> str:
                idx_n = int(m.group(1))
                if not (1 <= idx_n <= n_ref_vids_sd):
                    return ""
                nxt = m.string[m.end() : m.end() + 1]
                return f"@视频{idx_n} " if (nxt and nxt.isascii() and nxt.isdigit()) else f"@视频{idx_n}"

            vid_prompt_body = _sub_outside_quotes(
                r"<<<image_(\d+)>>>",
                _repl_sd_img,
                vid_prompt_body,
            )
            vid_prompt_body = _sub_outside_quotes(
                r"<<<video_(\d+)>>>",
                _repl_sd_vid,
                vid_prompt_body,
            )
            vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
            vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()
    elif not is_seedance_provider and raw_vid_prompt:
        # Non-Seedance I2V & MiniMax-H3: rewrite `@角色` -> clean name (no `@图片1` or `<<<image_1>>>`)
        clean_name_map: dict[str, str] = {}
        for mc in matched_cards or ():
            if not isinstance(mc, dict):
                continue
            cn_clean = str(mc.get("name") or "").strip().lstrip("@").strip()
            if cn_clean:
                clean_name_map[cn_clean] = cn_clean
                for al in _extract_card_clean_aliases(mc):
                    clean_name_map.setdefault(al, cn_clean)
        for nt_up in slotted_ctx.upstream_node_titles:
            nt_c = str(nt_up or "").strip().lstrip("@").strip()
            if nt_c:
                clean_name_map.setdefault(nt_c, nt_c)
        vid_prompt_body = (
            _substitute_at_tokens_in_place(
                raw_vid_prompt,
                clean_name_map,
                preserve_tokens=preserve_vid_tokens,
                skip_quotes=True,
            )
            if clean_name_map
            else raw_vid_prompt
        )
        vid_prompt_body = _sub_outside_quotes(
            r"[（(]\s*(?:参考|见)?\s*(?:@?(?:图片?|视频|音频)\s*\d+|<<<(?:image|video)_\d+>>>)\s*[）)]",
            "",
            vid_prompt_body,
        )
        vid_prompt_body = _sub_outside_quotes(
            r"<<<(?:image|video)_\d+>>>"
            r"|@(?:图片?|视频|音频)\s*\d+"
            r"|(?:图片|视频|音频)\s*\d+(?![0-9pPkK]|fps)"
            r"|(?:(?<=^)|(?<=[\s，,。；;：:！!？?（(【\[、参考见如与和在从按照像把将由对跟向]))图\s*\d+(?![0-9a-zA-Z])",
            "",
            vid_prompt_body,
        )
        vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
        vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()
    else:
        clean_name_map_c: dict[str, str] = {}
        if raw_vid_prompt:
            for mc in matched_cards or ():
                if not isinstance(mc, dict):
                    continue
                cn_clean = str(mc.get("name") or "").strip().lstrip("@").strip()
                if cn_clean:
                    clean_name_map_c[cn_clean] = cn_clean
                    for al in _extract_card_clean_aliases(mc):
                        clean_name_map_c.setdefault(al, cn_clean)
            for nt_up in slotted_ctx.upstream_node_titles:
                nt_c = str(nt_up or "").strip().lstrip("@").strip()
                if nt_c:
                    clean_name_map_c.setdefault(nt_c, nt_c)
        vid_prompt_body = (
            _substitute_at_tokens_in_place(
                raw_vid_prompt,
                clean_name_map_c,
                preserve_tokens=preserve_vid_tokens,
                skip_quotes=True,
            )
            if (raw_vid_prompt and clean_name_map_c)
            else raw_vid_prompt
        )
        if vid_prompt_body:
            vid_prompt_body = _sub_outside_quotes(
                r"[（(]\s*(?:参考|见)?\s*<<<(?:image|video)_\d+>>>\s*[）)]",
                "",
                vid_prompt_body,
            )
            vid_prompt_body = _sub_outside_quotes(
                r"<<<(?:image|video)_\d+>>>",
                "",
                vid_prompt_body,
            )
            if not ref_images:
                vid_prompt_body = _sub_outside_quotes(
                    r"[（(]\s*(?:参考|见)?\s*@?图片?\s*\d+\s*[）)]",
                    "",
                    vid_prompt_body,
                )
                vid_prompt_body = _sub_outside_quotes(
                    r"@图片?\s*\d+|图片\s*\d+(?![0-9pPkK]|fps)"
                    r"|(?:(?<=^)|(?<=[\s，,。；;：:！!？?（(【\[、参考见如与和在从按照像把将由对跟向]))图\s*\d+(?![0-9a-zA-Z])",
                    "",
                    vid_prompt_body,
                )
            if not ref_videos:
                vid_prompt_body = _sub_outside_quotes(
                    r"[（(]\s*(?:参考|见)?\s*@?视频\s*\d+\s*[）)]",
                    "",
                    vid_prompt_body,
                )
                vid_prompt_body = _sub_outside_quotes(
                    r"@视频\s*\d+|视频\s*\d+(?![0-9pPkK]|fps)",
                    "",
                    vid_prompt_body,
                )
            if not ref_audios:
                vid_prompt_body = _sub_outside_quotes(
                    r"[（(]\s*(?:参考|见)?\s*@?音频\s*\d+\s*[）)]",
                    "",
                    vid_prompt_body,
                )
                vid_prompt_body = _sub_outside_quotes(
                    r"@音频\s*\d+",
                    "",
                    vid_prompt_body,
                )
            vid_prompt_body = _sub_outside_quotes(r"[（(]\s*(?:参考|见)?\s*[）)]", "", vid_prompt_body)
            vid_prompt_body = re.sub(r"[ \t]{2,}", " ", vid_prompt_body).strip()

    is_video_edit_or_extend = raw_mode in ("edit", "extend")
    suppress_extra_vid_anchors = video_plan.is_wan22_s2v and not vid_prompt_body.strip()
    anchor_specs_vid: list[tuple[str, str, str, str]] = []
    if matched_cards and not suppress_extra_vid_anchors:
        allow_seedance_img_hint = is_seedance_provider and not use_frame_roles and not is_video_edit_or_extend
        for mc in matched_cards:
            cname = str(mc.get("name") or "").strip().lstrip("@").strip()
            cdesc = _RAW_ARK_ASSET_LEAK_RE.sub("", str(mc.get("description") or "").strip()).strip()
            cneg = _RAW_ARK_ASSET_LEAK_RE.sub("", str(mc.get("negative_prompt") or "").strip()).strip()
            if not cname or not (cdesc or cneg):
                continue
            c_idx = char_first_img_idx.get(cname.lower())
            if allow_seedance_img_hint and c_idx is not None:
                already_explicit_img_ref = bool(
                    re.search(
                        rf"@?图片\s*{c_idx}(?!\d)|<<<image_{c_idx}>>>",
                        raw_vid_prompt,
                        re.IGNORECASE,
                    )
                )
                head = (
                    f"角色设定锚点 · {cname}" if already_explicit_img_ref else f"角色设定锚点 · {cname}，见@图片{c_idx}"
                )
            elif is_kling_omni_dialect and c_idx is not None:
                head = (
                    f"角色设定锚点 · {cname}"
                    if f"<<<image_{c_idx}>>>" in vid_prompt_body
                    else f"角色设定锚点 · {cname}（<<<image_{c_idx}>>>）"
                )
            elif is_dashscope_omni_dialect and c_idx is not None:
                head = (
                    f"角色设定锚点 · {cname}"
                    if re.search(rf"图\s*{c_idx}(?!\d)", vid_prompt_body)
                    else f"角色设定锚点 · {cname}（见图{c_idx}）"
                )
            else:
                head = f"角色设定锚点 · {cname}"
            anchor_specs_vid.append((head, cdesc, "", cneg))

    _is_seedance_25_26 = is_seedance_provider and any(
        tok in (model_id or "").lower() for tok in ("2-5", "2.5", "2-6", "2.6")
    )
    _vid_allow_bible = bool(
        production_bible
        and not _coerce_bool(params.get("ignore_production_bible"), False)
        and not is_video_edit_or_extend
        and not suppress_extra_vid_anchors
    )
    _vid_base_master_lock = bool(
        first_frame or last_frame or ref_videos or (slotted_ctx.has_slot_audio_drive and ref_images)
    )
    _vid_uploaded_ref_lock = False
    if _vid_allow_bible and not _vid_base_master_lock and ref_images:
        uploaded_prov_by_url: dict[str, bool] = {}
        for m_up in slotted_ctx.upstream_image_meta:
            is_up_m = bool(m_up.get("is_uploaded"))
            for uk_m in (m_up.get("url"), m_up.get("raw_url")):
                uk_s = str(uk_m or "").strip()
                if uk_s:
                    uploaded_prov_by_url[uk_s] = is_up_m

        need_canvas_prov_scan = any(u not in uploaded_prov_by_url for u in ref_images) or bool(matched_cards)
        canvas_media_nodes_v: list[CanvasNode] = []
        if need_canvas_prov_scan:
            canvas_media_nodes_v = list(
                (
                    await db.scalars(
                        select(CanvasNode).where(
                            CanvasNode.canvas_id == canvas_id,
                            CanvasNode.node_type.in_(("image", "video")),
                        )
                    )
                ).all()
            )
            await release_readonly_tx(db)

        canvas_media_by_id_v = {cn.id: cn for cn in canvas_media_nodes_v}
        canvas_uploaded_by_url: dict[str, bool] = {}
        canvas_uploaded_by_obj_key: dict[str, bool] = {}
        canvas_uploaded_by_title_low: dict[str, bool] = {}
        for cn_v in canvas_media_nodes_v:
            cn_is_up = _is_uploaded_media_node(cn_v)
            cn_out = dict(cn_v.output or {})
            cn_title_s = str(cn_v.title or "").strip().lstrip("@").strip()
            if cn_title_s:
                canvas_uploaded_by_title_low.setdefault(cn_title_s.lower(), cn_is_up)
            for out_uk in ("url", "last_frame_url", "thumbnail_url"):
                raw_cu = str(cn_out.get(out_uk) or "").strip()
                if not raw_cu:
                    continue
                canvas_uploaded_by_url[raw_cu] = cn_is_up
                uploaded_prov_by_url.setdefault(raw_cu, cn_is_up)
                obj_k = extract_storage_object_key(raw_cu, storage=storage)
                if obj_k:
                    canvas_uploaded_by_obj_key[obj_k] = cn_is_up

        def _raw_token_is_uploaded(raw_tok_v: Any) -> bool | None:
            ts = str(raw_tok_v or "").strip()
            if not ts:
                return None
            if ts in uploaded_prov_by_url:
                return uploaded_prov_by_url[ts]
            if ts in canvas_uploaded_by_url:
                return canvas_uploaded_by_url[ts]
            obj_kv = extract_storage_object_key(ts, storage=storage)
            if obj_kv and obj_kv in canvas_uploaded_by_obj_key:
                return canvas_uploaded_by_obj_key[obj_kv]
            clean_ts = ts.lstrip("@").strip("[]「」【】").strip()
            if clean_ts in canvas_media_by_id_v:
                return _is_uploaded_media_node(canvas_media_by_id_v[clean_ts])
            if clean_ts.lower() in canvas_uploaded_by_title_low:
                return canvas_uploaded_by_title_low[clean_ts.lower()]
            return None

        if raw_vref_imgs_list and explicit_vref_img_pairs:
            if len(raw_vref_imgs_list) == len(explicit_vref_img_pairs):
                for r_tok_v, (enc_v, lbl_v) in zip(raw_vref_imgs_list, explicit_vref_img_pairs, strict=True):
                    if enc_v not in uploaded_prov_by_url:
                        det_up = _raw_token_is_uploaded(r_tok_v)
                        if det_up is None and lbl_v:
                            det_up = _raw_token_is_uploaded(lbl_v)
                        if det_up is not None:
                            uploaded_prov_by_url[enc_v] = det_up
            else:
                for r_tok_v in raw_vref_imgs_list:
                    det_up = _raw_token_is_uploaded(r_tok_v)
                    if det_up is None:
                        continue
                    res_one = await _resolve_ref_tokens_to_provider_urls(
                        [r_tok_v],
                        db=db,
                        canvas_id=canvas_id,
                        context_node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                        allow_ark_asset=is_seedance_provider,
                        allow_tos_uri=False,
                    )
                    await release_readonly_tx(db)
                    if res_one:
                        uploaded_prov_by_url.setdefault(res_one[0], det_up)

        has_non_uploaded_visual_char_card = False
        char_entries_active = character_ref_entries_seedance if is_seedance_provider else character_ref_entries_standard
        card_status_by_name_low: dict[str, bool] = {}
        for mc_v in matched_cards or ():
            if not isinstance(mc_v, dict):
                continue
            mc_name_low = str(mc_v.get("name") or "").strip().lstrip("@").strip().lower()
            mc_sids = [str(s or "").strip() for s in list(mc_v.get("source_node_ids") or []) if str(s or "").strip()]
            mc_rurls = [
                str(u or "").strip() for u in list(mc_v.get("reference_image_urls") or []) if str(u or "").strip()
            ]
            mc_ark = normalize_ark_asset_id(mc_v.get("ark_asset_id"))
            has_visual_anchor = bool(
                mc_sids
                or [u for u in mc_rurls if is_seedance_provider or not u.startswith(("asset://", "asset-"))]
                or (is_seedance_provider and mc_ark)
            )
            if not has_visual_anchor:
                continue
            src_flags: list[bool] = []
            for sid_v in mc_sids:
                snd_v = canvas_media_by_id_v.get(sid_v)
                if snd_v is not None:
                    src_flags.append(_is_uploaded_media_node(snd_v))
            for ru_v in mc_rurls:
                det_ru = _raw_token_is_uploaded(ru_v)
                if det_ru is not None:
                    src_flags.append(det_ru)
            card_is_uploaded = (
                bool(src_flags) and all(src_flags) and not (is_seedance_provider and mc_ark and not src_flags)
            )
            if mc_name_low:
                card_status_by_name_low[mc_name_low] = card_is_uploaded
            if not card_is_uploaded:
                has_non_uploaded_visual_char_card = True

        for cu_v, _cnt_v, cc_name_v in char_entries_active:
            cc_low = str(cc_name_v or "").strip().lstrip("@").strip().lower()
            if cc_low and cc_low in card_status_by_name_low:
                uploaded_prov_by_url.setdefault(cu_v, card_status_by_name_low[cc_low])

        active_ref_uploaded_flags = [bool(uploaded_prov_by_url.get(u, False)) for u in ref_images]
        _vid_uploaded_ref_lock = bool(
            any(active_ref_uploaded_flags)
            and (
                all(active_ref_uploaded_flags)
                or (active_ref_uploaded_flags[0] and not has_non_uploaded_visual_char_card)
            )
        )

    _vid_has_master_visual_lock = bool(_vid_base_master_lock or _vid_uploaded_ref_lock)
    vid_bible_style = (
        str(production_bible.get("visual_style") or "").strip()
        if (_vid_allow_bible and not _vid_has_master_visual_lock)
        else ""
    )
    vid_bible_neg = (
        str(production_bible.get("negative_constraints") or "").strip()
        if (_vid_allow_bible and not _is_seedance_25_26)
        else ""
    )
    effective_prompt = _assemble_budgeted_media_prompt(
        body=vid_prompt_body,
        max_chars=_video_vendor_prompt_max_chars(vid_prov_name, model_id),
        upstream_context=(
            capped_upstream_text
            if (
                inject_upstream_text
                and capped_upstream_text
                and not is_video_edit_or_extend
                and not suppress_extra_vid_anchors
            )
            else ""
        ),
        anchor_specs=anchor_specs_vid,
        bible_style=vid_bible_style,
        bible_neg=vid_bible_neg,
    )

    return effective_prompt


async def _convert_video(
    io: GenerationIO,
    inputs: GenerationInput,
    plan: _VideoSubmission,
    res: MediaGenerationResult,
    vid_audit: AuditHandle,
    dispatch: Dispatch,
) -> Candidate:
    pending_assets: list[Asset] = []
    model_id = plan.request.model_id
    db = io.db
    node = io.node
    storage = io.storage
    node_id = io.node.id
    owner_user_id = inputs.owner_user_id
    prompt = inputs.prompt
    next_ver = inputs.next_version
    watermark = inputs.watermark
    prev_output = inputs.prev_output
    params = inputs.params

    video_plan = plan.video
    ratio = plan.request.ratio
    duration_sec = plan.request.duration_seconds
    want_last_frame = plan.request.return_last_frame
    omni_task_type = plan.request.omni_reference_task_type
    draft_task_id_param = plan.draft_id
    coerced_vid_seed = plan.seed
    vid_meta = dict(res.metadata or {})
    vid_usage_pre = vid_meta.get("usage") if isinstance(vid_meta.get("usage"), dict) else None
    vid_req_id = getattr(res, "vendor_request_id", None) or vid_meta.get("request_id")
    vid_vtid_pre = (
        getattr(res, "vendor_task_id", None)
        or vid_meta.get("vendor_task_id")
        or vid_meta.get("task_id")
        or vid_meta.get("id")
    )
    vid_vtid = vid_vtid_pre
    vid_dur_for_audit = video_audit_duration(vid_meta, duration_sec if duration_sec > 0 else None)
    try:
        with contextlib.ExitStack() as vid_mirror_stack:
            shared_local_video_path: Path | None = None
            if (
                res.media_url
                and not str(res.media_url).startswith("data:")
                and not res.media_bytes
                and not callable(getattr(storage, "_resolve_safe_path", None))
                and not vid_meta.get("last_frame_url")
            ):
                shared_td = vid_mirror_stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="lumen_vid_mirror_", ignore_cleanup_errors=True)
                )
                shared_local_video_path = Path(shared_td) / "mirrored_video.mp4"

            result_entry = await io.persist(
                db,
                node,
                storage,
                res.media_url,
                res.media_bytes,
                res.mime_type,
                owner_user_id=owner_user_id,
                prompt=prompt,
                max_mirror_bytes=MAX_VIDEO_MIRROR_BYTES,
                pending_assets=pending_assets,
                local_copy_path=shared_local_video_path,
            )
            lf_vendor_url = vid_meta.get("last_frame_url")
            if isinstance(lf_vendor_url, str) and lf_vendor_url:
                last_lf_exc: Exception | None = None
                for _lf_attempt in range(2):
                    try:
                        if lf_vendor_url.startswith("data:"):
                            hdr_f, _, b64_f = lf_vendor_url.partition(",")
                            f_mime = "image/png"
                            if ";" in hdr_f and hdr_f.startswith("data:"):
                                parsed_fm = hdr_f[5:].split(";", 1)[0].strip()
                                if parsed_fm:
                                    f_mime = parsed_fm
                            f_key = storage.build_object_key(
                                category=f"canvas/{node.canvas_id}/frames",
                                content_type=f_mime,
                            )
                            stored_frame = await storage.put_bytes(
                                await _b64decode_async(b64_f),
                                object_key=f_key,
                                content_type=f_mime,
                            )
                        else:
                            stored_frame = await storage.mirror_from_url(
                                lf_vendor_url, category=f"canvas/{node.canvas_id}/frames"
                            )
                        result_entry["thumbnail_url"] = stored_frame.public_url
                        result_entry["last_frame_url"] = stored_frame.public_url
                        _sync_pending_asset_thumbnail(
                            pending_assets,
                            result_entry.get("asset_id"),
                            stored_frame.public_url,
                        )
                        last_lf_exc = None
                        break
                    except Exception as lf_exc:
                        last_lf_exc = lf_exc
                        if _lf_attempt == 0 and not lf_vendor_url.startswith("data:"):
                            await asyncio.sleep(1.0)
                if last_lf_exc is not None:
                    logger.warning(
                        "Failed to mirror video last_frame_url for node %s after retry: %s",
                        node_id,
                        last_lf_exc,
                    )
            if want_last_frame and not result_entry.get("last_frame_url"):
                await _maybe_extract_video_last_frame(
                    result_entry,
                    storage=storage,
                    canvas_id=node.canvas_id,
                    node_id=node.id,
                    video_bytes=res.media_bytes,
                    local_video_path=shared_local_video_path,
                    cancel_check=dispatch.cancelled,
                    db=db,
                    node=node,
                    requester_user_id=owner_user_id,
                    pending_assets=pending_assets,
                )
            # Real Video Poster (FE-C-P0-4): extract a fast 1st-frame JPEG poster if no
            # real image `last_frame_url` / thumbnail exists so cards avoid loading `.mp4`!
            await _maybe_extract_video_poster(
                result_entry,
                storage=storage,
                canvas_id=node.canvas_id,
                node_id=node.id,
                video_bytes=res.media_bytes,
                local_video_path=shared_local_video_path,
                cancel_check=dispatch.cancelled,
                pending_assets=pending_assets,
            )
        if vid_meta.get("seed") is not None:
            meta_vid_seed = _coerce_seed_int(vid_meta["seed"])
            result_entry["seed"] = meta_vid_seed if meta_vid_seed is not None else vid_meta["seed"]
        elif video_plan.is_happywan_provider and coerced_vid_seed is not None:
            result_entry["seed"] = coerced_vid_seed
        vid_vtid = (
            vid_meta.get("vendor_task_id")
            or vid_meta.get("task_id")
            or vid_meta.get("id")
            or getattr(res, "vendor_task_id", None)
        )
        if vid_vtid:
            result_entry["vendor_task_id"] = str(vid_vtid)
        result_entry["model_id"] = model_id
        reported_ratio = str(vid_meta.get("ratio") or "").strip()
        if draft_task_id_param:
            result_entry["ratio"] = (
                reported_ratio
                or str(params.get("ratio") or params.get("aspect_ratio") or "").strip()
                or str(prev_output.get("ratio") or "").strip()
                or "16:9"
            )
        else:
            result_entry["ratio"] = reported_ratio or ratio
        result_entry["output_format"] = video_plan.output_format
        if draft_task_id_param:
            result_entry["draft_task_id"] = draft_task_id_param
        usage_obj = vid_meta.get("usage") if isinstance(vid_meta.get("usage"), dict) else {}
        tool_usage_obj = usage_obj.get("tool_usage") if isinstance(usage_obj.get("tool_usage"), dict) else {}
        raw_ws_calls = vid_meta.get("web_search_calls")
        if raw_ws_calls is None:
            raw_ws_calls = tool_usage_obj.get("web_search")
        if raw_ws_calls is not None and not isinstance(raw_ws_calls, bool):
            try:
                ws_calls_int = int(raw_ws_calls)
                if ws_calls_int >= 0:
                    result_entry["web_search_calls"] = ws_calls_int
            except (TypeError, ValueError):
                pass
        reported_dur_raw = (
            usage_obj.get("output_video_duration")
            or usage_obj.get("video_duration")
            or usage_obj.get("duration")
            or vid_meta.get("duration")
        )
        reported_dur_int = 0
        if reported_dur_raw is not None and not isinstance(reported_dur_raw, bool):
            try:
                parsed_rep = int(round(float(reported_dur_raw)))
                if parsed_rep > 0:
                    reported_dur_int = parsed_rep
            except (TypeError, ValueError):
                reported_dur_int = 0
        eff_result_dur = duration_sec
        if reported_dur_int > 0 and (
            draft_task_id_param or eff_result_dur <= 0 or omni_task_type in ("edit", "auto") or video_plan.is_wan22_s2v
        ):
            eff_result_dur = reported_dur_int
        if eff_result_dur <= 0 and draft_task_id_param:
            prev_dur_raw = prev_output.get("duration")
            if prev_dur_raw is not None and not isinstance(prev_dur_raw, bool):
                try:
                    parsed_prev = int(round(float(prev_dur_raw)))
                    if parsed_prev > 0:
                        eff_result_dur = parsed_prev
                except (TypeError, ValueError):
                    pass
        if eff_result_dur <= 0:
            eff_result_dur = 5
        result_entry["duration"] = eff_result_dur
        result_entry["is_draft"] = bool(video_plan.draft)
        served_res_out = str(usage_obj.get("resolution") or "").strip().lower()
        result_entry["resolution"] = served_res_out or video_plan.resolution
        result_entry["watermark"] = watermark
        vid_dur_for_audit = video_audit_duration(vid_meta, eff_result_dur)
        await vid_audit.finish(
            status="success",
            usage=usage_obj or None,
            vendor_task_id=str(vid_vtid) if vid_vtid else None,
            vendor_request_id=str(vid_req_id) if vid_req_id else None,
            parent_vendor_task_id=draft_task_id_param,
            media_count=1,
            duration_sec=vid_dur_for_audit,
            output_summary=result_entry.get("url") or (prompt or f"样片升清({video_plan.resolution})")[:120],
            output_payload={
                "url": result_entry.get("url"),
                "thumbnail_url": result_entry.get("thumbnail_url"),
                "last_frame_url": result_entry.get("last_frame_url"),
                "duration": eff_result_dur,
                "resolution": video_plan.resolution,
                "ratio": result_entry.get("ratio"),
                "is_draft": bool(video_plan.draft),
            },
        )
    except BaseException as post_exc:
        is_cancel = isinstance(post_exc, (ExecutionCancelledError, asyncio.CancelledError))
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await vid_audit.finish(
                status="cancelled" if is_cancel else "failed",
                usage=vid_usage_pre,
                vendor_task_id=str(vid_vtid or vid_vtid_pre) if (vid_vtid or vid_vtid_pre) else None,
                vendor_request_id=str(vid_req_id) if vid_req_id else None,
                parent_vendor_task_id=draft_task_id_param,
                media_count=1,
                duration_sec=vid_dur_for_audit,
                error=post_exc,
            )
        raise
    summary = f"视频 v{next_ver}: {(prompt or f'样片升清({video_plan.resolution})')[:80]}"

    return Candidate(
        entry=result_entry,
        summary=summary,
        provider_name=getattr(plan.provider, "provider_name", None),
        pending_assets=pending_assets,
    )
