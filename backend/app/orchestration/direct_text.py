"""Plan text references, submit once and convert the provider response."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from app.orchestration.direct_dispatch import Dispatch, GenerationIO
from app.orchestration.direct_inputs import GenerationInput
from app.orchestration.direct_result import Candidate
from app.orchestration.media_processing import _b64encode_async
from app.orchestration.upstream_media import (
    _has_valid_media_caption,
    _SlottedUpstreamContext,
)
from app.providers import (
    LLMProvider,
    TextGenerationRequest,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _TextPlan:
    provider: LLMProvider
    request: TextGenerationRequest
    audit: dict[str, Any]


async def generate_text(
    io: GenerationIO,
    inputs: GenerationInput,
    dispatch: Dispatch,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    effective_prompt: str,
    all_ref_images: list[str],
) -> Candidate:
    plan = await _prepare_text(io, inputs, slotted_ctx, effective_prompt, all_ref_images)
    async with dispatch.audit(io.db, **plan.audit) as text_audit:
        with dispatch.submit(text_audit):
            res = await plan.provider.generate_text(plan.request)
        reason = str(getattr(res, "finish_reason", None) or "").strip().lower()
        truncated = reason in {"length", "max_tokens", "max_output_tokens", "incomplete"}
        empty = not (res.text or "").strip()
        problem = None
        if empty:
            message = (
                "生成已达到输出长度限制，未返回正文，请提高输出上限或缩短请求"
                if truncated
                else "模型未返回有效正文，请检查输入或模型设置"
            )
            problem = ValueError(message)
        await text_audit.finish(
            status="failed" if problem else "success",
            error=problem,
            usage=getattr(res, "usage", None),
            vendor_request_id=getattr(res, "vendor_request_id", None),
            output_summary=res.text,
            output_payload={
                "text_length": len(res.text or ""),
                "has_reasoning": bool(res.reasoning),
                "finish_reason": reason or None,
            },
        )
        if problem:
            raise problem
        result_entry = {
            **({"incomplete": True, "finish_reason": reason} if truncated else {}),
            "text": res.text,
            "reasoning": res.reasoning,
            "provider": res.provider,
            "model_id": res.model_id,
        }

        return Candidate(entry=result_entry, summary=res.text[:120], provider_name=res.provider)


async def _prepare_text(
    io: GenerationIO,
    inputs: GenerationInput,
    slotted_ctx: _SlottedUpstreamContext,
    effective_prompt: str,
    all_ref_images: list[str],
) -> _TextPlan:
    db = io.db
    node_id = io.node.id
    owner_user_id = inputs.owner_user_id
    params = inputs.params
    prompt = inputs.prompt
    models = io.models
    model_spec = inputs.model_spec
    storage = io.storage
    settings = io.models.settings
    upstream_videos = slotted_ctx.upstream_videos
    upstream_audios = slotted_ctx.upstream_audios
    spec_low_txt = (model_spec or "").strip().lower()
    use_deepseek_llm = bool(
        spec_low_txt.startswith("deepseek")
        or (not spec_low_txt and not settings.volcengine_ark_api_key and bool(settings.deepseek_api_key))
    )
    if use_deepseek_llm:
        provider, model_id = models.resolve_agent_llm(model_spec or "deepseek:deepseek-flash")
    else:
        provider, model_id = models.resolve_llm(model_spec)
    generated_provider_name = getattr(provider, "provider_name", None)
    is_pure_text_minimax_llm = (
        str(generated_provider_name or "").strip().lower() == "minimax" or "minimax-m4" in model_id.lower()
    )
    thinking_effort = str(params.get("thinking_effort") or "fast")
    thinking_enabled: bool | None = False if thinking_effort in ("off", "none") else True
    llm_extra_params: dict[str, Any] = {}
    for allowed_key in ("temperature", "top_p", "max_output_tokens", "max_tokens"):
        if params.get(allowed_key) is not None:
            llm_extra_params[allowed_key] = params[allowed_key]
    if use_deepseek_llm:
        llm_extra_params["thinking_effort"] = thinking_effort
    elif (
        thinking_enabled
        and thinking_effort
        and thinking_effort.lower() != "auto"
        and ("doubao-seed-2" in model_id or "doubao-seed-evolving" in model_id)
    ):
        llm_extra_params["reasoning_effort"] = thinking_effort
    text_prompt_for_llm = effective_prompt
    text_img_urls = list(all_ref_images)
    text_vid_urls = list(upstream_videos)
    text_aud_urls = list(upstream_audios)
    if is_pure_text_minimax_llm:
        mm_media_notes: list[str] = []
        for im_m in slotted_ctx.upstream_image_meta[:6]:
            im_t = str(im_m.get("title") or "图片").strip()
            im_c = str(im_m.get("caption") or im_m.get("summary") or "").strip()
            if im_c and im_c[:40] not in text_prompt_for_llm:
                mm_media_notes.append(f"[{im_t} 图片内容摘要]: {im_c[:600]}")
        for vn in slotted_ctx.upstream_video_nodes[:3]:
            vout_n = dict(vn.output or {})
            v_title = (vn.title or "视频").strip()
            cap_v = (
                str(vout_n["media_caption"]).strip()
                if _has_valid_media_caption(vout_n)
                else str(vn.summary or "").strip()
            )
            if cap_v and cap_v[:40] not in text_prompt_for_llm:
                mm_media_notes.append(f"[{v_title} 视频内容解析]: {cap_v[:700]}")
        for an in slotted_ctx.upstream_audio_nodes[:4]:
            aout_n = dict(an.output or {})
            a_title = (an.title or "音频").strip()
            cap_a = (
                str(aout_n["media_caption"]).strip()
                if _has_valid_media_caption(aout_n)
                else str(aout_n.get("transcript") or aout_n.get("text") or an.summary or "").strip()
            )
            if cap_a and cap_a[:40] not in text_prompt_for_llm:
                mm_media_notes.append(f"[{a_title} 音频内容/台词]: {cap_a[:600]}")
        if mm_media_notes:
            text_prompt_for_llm = f"{text_prompt_for_llm}\n\n上游多媒体上下文摘要:\n" + "\n".join(mm_media_notes)
        text_img_urls = []
        text_vid_urls = []
        text_aud_urls = []
    elif use_deepseek_llm and (
        slotted_ctx.upstream_video_nodes or slotted_ctx.upstream_audio_nodes or upstream_videos or upstream_audios
    ):
        from app.agents.perception import (
            _normalize_image_for_deepseek_vision,
            build_video_keyframes_sheet,
        )

        ds_media_notes: list[str] = []
        for vn in slotted_ctx.upstream_video_nodes[:3]:
            vout_n = dict(vn.output or {})
            v_title = (vn.title or "视频").strip()
            if _has_valid_media_caption(vout_n):
                cap_v = str(vout_n["media_caption"]).strip()
                if cap_v[:40] not in text_prompt_for_llm:
                    ds_media_notes.append(f"[{v_title} 视频内容解析]: {cap_v[:700]}")
            v_raw_u = str(vout_n.get("url") or "").strip()
            if v_raw_u:
                try:
                    sheet_b = await build_video_keyframes_sheet(
                        v_raw_u,
                        num_frames=3,
                        storage=storage,
                        node=vn,
                        db=db,
                        requester_user_id=owner_user_id,
                    )
                    if sheet_b:
                        nb, nm, _, _ = await asyncio.to_thread(
                            _normalize_image_for_deepseek_vision,
                            sheet_b,
                            "image/png",
                        )
                        data_u = f"data:{nm};base64,{await _b64encode_async(nb)}"
                        if data_u not in text_img_urls:
                            text_img_urls.append(data_u)
                            ds_media_notes.append(f"[{v_title} 首/中/尾三帧胶片预览已附于参考图]")
                except Exception as sheet_exc:
                    logger.warning(
                        "Failed extracting 3-frame strip for DeepSeek text node %s from video %s: %s",
                        node_id,
                        vn.id,
                        sheet_exc,
                    )
        for an in slotted_ctx.upstream_audio_nodes[:4]:
            aout_n = dict(an.output or {})
            a_title = (an.title or "音频").strip()
            if _has_valid_media_caption(aout_n):
                cap_a = str(aout_n["media_caption"]).strip()
                if cap_a[:40] not in text_prompt_for_llm:
                    ds_media_notes.append(f"[{a_title} 音频内容解析]: {cap_a[:700]}")
            else:
                aud_txt = str(aout_n.get("transcript") or aout_n.get("text") or "").strip()
                if aud_txt and aud_txt[:40] not in text_prompt_for_llm:
                    ds_media_notes.append(f"[{a_title} 音频台词/文本]: {aud_txt[:600]}")
        if ds_media_notes:
            text_prompt_for_llm = f"{text_prompt_for_llm}\n\n上游音视频上下文:\n" + "\n".join(ds_media_notes)
        text_vid_urls = []
        text_aud_urls = []

    details = dict(
        category="text_gen",
        provider=getattr(provider, "provider_name", None),
        model_id=model_id,
        action="direct_text_gen",
        input_summary=prompt,
        input_payload={
            "prompt": prompt,
            "refs": {
                "images": len(text_img_urls),
                "videos": len(text_vid_urls),
                "audios": len(text_aud_urls),
            },
        },
        params={
            "thinking_effort": thinking_effort,
            "thinking_enabled": thinking_enabled,
            **llm_extra_params,
        },
    )
    request = TextGenerationRequest(
        model_id=model_id,
        prompt=text_prompt_for_llm,
        system_prompt=(str(params["system_prompt"])[:4000] if params.get("system_prompt") else None),
        image_urls=text_img_urls,
        video_urls=text_vid_urls,
        audio_urls=text_aud_urls,
        thinking_enabled=thinking_enabled,
        params=llm_extra_params,
    )
    return _TextPlan(provider, request, details)
