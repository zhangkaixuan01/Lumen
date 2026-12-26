"""Select one effective model and sandbox policy for preflight and dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.agents.model_selection import resolve_smart_default_node_model
from app.core.model_catalog import normalize_node_model_spec
from app.core.user_credentials import assert_registry_can_generate
from app.orchestration.generation_rules import (
    _SEED_AUDIO_1_5_TASK_GATE_ERROR,
    _infer_video_provider_name,
    _is_happywan_model,
    _normalize_audio_task_token,
)
from app.providers import ModelRegistry
from app.providers.dashscope.audio import is_dashscope_voice_clone_model
from app.providers.volcengine.audio import (
    is_seed_audio_1_5_model,
    is_seed_icl_2_0_model,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class DirectModel:
    spec: str | None
    sandbox: bool
    configured: bool
    video_provider: str
    seedance: bool
    seed_audio: bool
    audio_task: str
    skip_av_encoding: bool


def resolve_direct_model(
    *,
    models: ModelRegistry,
    node_type: str,
    title: str | None,
    config: dict[str, Any],
    model_spec: str | None,
    params: dict[str, Any],
    allow_sandbox: bool,
) -> DirectModel:
    raw_model_spec = (model_spec or "").strip() if isinstance(model_spec, str) else ""
    cfg_model_spec = str((config or {}).get("model") or "").strip()
    if raw_model_spec.lower() == "auto":
        raw_model_spec = ""
    if cfg_model_spec.lower() == "auto":
        cfg_model_spec = ""
    model_spec = raw_model_spec or cfg_model_spec or None
    if model_spec:
        norm_ms, norm_ms_err = normalize_node_model_spec(node_type, model_spec)
        if norm_ms and norm_ms_err is None:
            model_spec = norm_ms

    settings = models.settings
    has_volc_speech = bool(
        settings.volcengine_speech_api_key
        or (settings.volcengine_speech_app_id and settings.volcengine_speech_access_token)
    )
    has_kling_creds = bool(
        getattr(settings, "kling_api_key", None)
        or (getattr(settings, "kling_access_key", None) and getattr(settings, "kling_secret_key", None))
    )
    has_ark_cred = bool(settings.volcengine_ark_api_key)
    has_ds_key_cred = bool(settings.dashscope_api_key)
    has_ds_full_cred = bool(has_ds_key_cred and settings.dashscope_base_url)
    has_mm_cred = bool(getattr(settings, "minimax_api_key", None))
    has_deepseek_cred = bool(settings.deepseek_api_key)

    if model_spec is None:
        needs_smart_vendor_fallback = (
            (node_type == "image" and not has_ark_cred and has_ds_key_cred)
            or (node_type == "video" and not has_ark_cred and (has_ds_key_cred or has_mm_cred or has_kling_creds))
            or (
                node_type == "audio"
                and not has_volc_speech
                and not (has_deepseek_cred and not allow_sandbox)
                and (has_ark_cred or has_mm_cred or has_ds_key_cred)
            )
            or (node_type == "text" and not has_ark_cred and not has_deepseek_cred and (has_ds_key_cred or has_mm_cred))
        )
        if needs_smart_vendor_fallback:
            ncfg_init = dict(config or {})
            nparams_init = dict(ncfg_init["params"]) if isinstance(ncfg_init.get("params"), dict) else {}
            cand_smart_spec = resolve_smart_default_node_model(
                node_type,
                title=str(title or ""),
                prompt=str(ncfg_init.get("prompt") or ""),
                params=nparams_init,
                dashscope_enabled=has_ds_full_cred,
                dashscope_audio_enabled=has_ds_key_cred,
                dashscope_key_enabled=has_ds_key_cred,
                ark_enabled=has_ark_cred,
                speech_enabled=has_volc_speech,
                volcengine_icl_enabled=bool(has_volc_speech and getattr(settings, "volcengine_icl_speaker_id", "")),
                minimax_enabled=has_mm_cred,
                kling_enabled=has_kling_creds,
                deepseek_enabled=has_deepseek_cred,
            )
            if (
                node_type == "video"
                and cand_smart_spec.startswith("dashscope:happywan")
                and not has_ds_full_cred
                and has_ds_key_cred
            ):
                cand_smart_spec = "dashscope:wan3.0-video"
            elif node_type == "audio" and cand_smart_spec.startswith("volcengine:"):
                if is_seed_audio_1_5_model(cand_smart_spec) and not has_ark_cred:
                    if has_mm_cred:
                        cand_smart_spec = "minimax:speech-2.8-hd"
                    elif has_ds_key_cred:
                        cand_smart_spec = "dashscope:cosyvoice-v3-flash"
                elif not is_seed_audio_1_5_model(cand_smart_spec) and not has_volc_speech:
                    if has_ark_cred:
                        cand_smart_spec = "volcengine:doubao-seed-audio-1-5-261128"
                    elif has_mm_cred:
                        cand_smart_spec = "minimax:speech-2.8-hd"
                    elif has_ds_key_cred:
                        cand_smart_spec = "dashscope:cosyvoice-v3-flash"
            model_spec = cand_smart_spec

    if not allow_sandbox:
        assert_registry_can_generate(models, modality=node_type, model_spec=model_spec)

    # Restrict direct LLM provider to authorized user-key providers
    if node_type == "text" and model_spec and not allow_sandbox:
        prov_prefix = model_spec.split(":", 1)[0].strip().lower() if ":" in model_spec else ""
        if prov_prefix and prov_prefix not in (
            "volcengine",
            "deepseek",
            "dashscope",
            "bailian",
            "minimax",
            "openai",
        ):
            raise ValueError(f"不支持的模型提供方: {prov_prefix}")
    explicit_ds_audio = bool(model_spec and model_spec.strip().lower().startswith("deepseek:"))
    eff_audio_spec_pre = (model_spec or models.default_spec("audio") or "").strip() if node_type == "audio" else ""
    eff_audio_spec_low = eff_audio_spec_pre.lower()
    is_ark_audio_15 = node_type == "audio" and is_seed_audio_1_5_model(eff_audio_spec_pre)
    is_dashscope_audio = node_type == "audio" and is_dashscope_voice_clone_model(eff_audio_spec_pre)
    is_icl_2_0_audio = node_type == "audio" and is_seed_icl_2_0_model(eff_audio_spec_pre)
    is_minimax_audio_pre = node_type == "audio" and (
        eff_audio_spec_low.startswith("minimax:") or eff_audio_spec_low.startswith(("speech-2", "speech-0", "music-"))
    )
    eff_video_spec_pre = (
        (model_spec or models.default_spec("video") or "").strip().lower() if node_type == "video" else ""
    )
    vid_prov_pre = _infer_video_provider_name(eff_video_spec_pre) if node_type == "video" else ""
    is_volc_seedance_video = node_type == "video" and vid_prov_pre == "volcengine"
    eff_image_spec_pre = (
        (model_spec or models.default_spec("image") or "").strip().lower() if node_type == "image" else ""
    )
    is_dashscope_image_pre = node_type == "image" and (
        eff_image_spec_pre.startswith(("dashscope:", "bailian:"))
        or any(k in eff_image_spec_pre for k in ("qwen-image", "wan2.7-image", "wan-2.7-image", "wanx", "z-image"))
    )
    eff_text_spec_low = (model_spec or "").strip().lower() if node_type == "text" else ""
    if node_type == "text":
        if eff_text_spec_low.startswith(("dashscope:", "bailian:")) or eff_text_spec_low.startswith("qwen"):
            has_real_key_for_node = bool(settings.dashscope_api_key)
        elif eff_text_spec_low.startswith("minimax:") or "minimax" in eff_text_spec_low:
            has_real_key_for_node = bool(getattr(settings, "minimax_api_key", None))
        elif eff_text_spec_low.startswith(("volcengine:", "ark:")) or eff_text_spec_low.startswith(("doubao", "seed-")):
            has_real_key_for_node = bool(settings.volcengine_ark_api_key)
        elif eff_text_spec_low.startswith("deepseek:") or "deepseek" in eff_text_spec_low:
            has_real_key_for_node = bool(settings.deepseek_api_key)
        elif eff_text_spec_low.startswith("openai:"):
            has_real_key_for_node = bool(settings.openai_api_key)
        else:
            has_real_key_for_node = bool(
                settings.volcengine_ark_api_key
                or settings.deepseek_api_key
                or settings.dashscope_api_key
                or getattr(settings, "minimax_api_key", None)
            )
    elif node_type == "audio":
        if is_ark_audio_15:
            has_real_key_for_node = bool(settings.volcengine_ark_api_key)
        elif is_dashscope_audio:
            has_real_key_for_node = bool(settings.dashscope_api_key)
        elif is_icl_2_0_audio:
            has_real_key_for_node = bool(has_volc_speech)
        elif is_minimax_audio_pre:
            has_real_key_for_node = bool(getattr(settings, "minimax_api_key", None))
        elif explicit_ds_audio:
            has_real_key_for_node = bool(settings.deepseek_api_key)
        else:
            has_real_key_for_node = bool(
                has_volc_speech or (settings.deepseek_api_key and (not allow_sandbox or explicit_ds_audio))
            )
    elif node_type == "video":
        if vid_prov_pre == "kling":
            has_real_key_for_node = has_kling_creds
        elif vid_prov_pre == "minimax":
            has_real_key_for_node = bool(getattr(settings, "minimax_api_key", None))
        elif vid_prov_pre == "dashscope":
            if _is_happywan_model(eff_video_spec_pre):
                has_real_key_for_node = bool(settings.dashscope_api_key and settings.dashscope_base_url)
            else:
                has_real_key_for_node = bool(settings.dashscope_api_key)
        else:
            has_real_key_for_node = bool(settings.volcengine_ark_api_key)
    elif node_type == "image":
        if is_dashscope_image_pre:
            has_real_key_for_node = bool(settings.dashscope_api_key)
        elif eff_image_spec_pre.startswith("openai:"):
            has_real_key_for_node = bool(settings.openai_api_key)
        else:
            has_real_key_for_node = bool(settings.volcengine_ark_api_key)
    else:
        has_real_key_for_node = bool(settings.volcengine_ark_api_key)
    use_sandbox = allow_sandbox and not has_real_key_for_node

    eff_audio_task_pre = "generate"
    if node_type == "audio":
        _raw_p = str(params.get("purpose") or "").strip().lower()
        _raw_t = str(params.get("audio_task_type") or "").strip().lower()
        _norm_p_task = _normalize_audio_task_token(_raw_p)
        _norm_t_task = _normalize_audio_task_token(_raw_t)
        if not is_ark_audio_15:
            if _norm_p_task in ("separate", "dubbing") or (
                _norm_t_task in ("separate", "dubbing") and (not _raw_p or _norm_p_task in ("separate", "dubbing"))
            ):
                raise ValueError(_SEED_AUDIO_1_5_TASK_GATE_ERROR)
            eff_audio_task_pre = "generate"
        else:
            if _raw_t:
                eff_audio_task_pre = _norm_t_task or _raw_t
            elif _norm_p_task in ("separate", "dubbing"):
                eff_audio_task_pre = _norm_p_task
            else:
                eff_audio_task_pre = "generate"

    is_explicit_non_ds_text = bool(eff_text_spec_low and not eff_text_spec_low.startswith("deepseek"))
    is_deepseek_text_node = node_type == "text" and (
        eff_text_spec_low.startswith("deepseek")
        or (not is_explicit_non_ds_text and not settings.volcengine_ark_api_key and bool(settings.deepseek_api_key))
    )
    is_minimax_m4_text_node = node_type == "text" and (
        eff_text_spec_low.startswith("minimax") or "minimax-m4" in eff_text_spec_low
    )

    return DirectModel(
        spec=model_spec,
        sandbox=use_sandbox,
        configured=has_real_key_for_node,
        video_provider=vid_prov_pre,
        seedance=is_volc_seedance_video,
        seed_audio=is_ark_audio_15,
        audio_task=eff_audio_task_pre,
        skip_av_encoding=is_deepseek_text_node or is_minimax_m4_text_node,
    )
