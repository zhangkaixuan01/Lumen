"""Prepare audio references, enroll voices, synthesize and convert stems and subtitles."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from dataclasses import dataclass
from typing import Any

from sqlalchemy import or_, select

from app.agents.character_cards import (
    VOICE_PRESET_MAP,
    resolve_voice_preset,
)
from app.agents.model_policy import is_voice_clone_audio_model
from app.agents.perception import _is_local_storage_backed
from app.core.audio_limits import audio_text_limit
from app.core.database import release_readonly_tx
from app.core.user_credentials import assert_registry_can_generate
from app.models.asset import Asset
from app.models.canvas import CanvasNode
from app.models.voice_clone import UserVoiceClone
from app.orchestration.audio_subtitles import (
    _SA15_QUOTED_DIALOGUE_RE,
    _compact_audio_subtitle_payload,
    _infer_audio_purpose_when_empty,
    _maybe_offload_large_srt,
)
from app.orchestration.direct_dispatch import Dispatch, ExecutionCancelledError, GenerationIO
from app.orchestration.direct_inputs import CardReferences, GenerationInput
from app.orchestration.direct_result import AudioOutput, Candidate, VoiceResolution
from app.orchestration.generation_rules import (
    _SEED_AUDIO_1_5_LOCAL_VIDEO_ERROR,
    _SEED_AUDIO_1_5_MAX_VIDEO_PIXELS,
    _SEED_AUDIO_1_5_SEPARATE_MAX_BYTES,
    _SEED_AUDIO_1_5_TA2A_MAX_BYTES,
    _SEED_AUDIO_1_5_TASK_GATE_ERROR,
    _SEED_AUDIO_1_5_TI2A_MAX_BYTES,
    MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5,
    MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE,
    MAX_TOTAL_INLINE_BYTES_SEEDANCE,
    MAX_VIDEO_MIRROR_BYTES,
    _coerce_bool,
    _enforce_inline_payload_budget,
    _extract_card_clean_aliases,
    _filter_voice_id_for_audio_provider,
    _guess_audio_ext_for_vc,
    _InlinePayloadBudget,
    _is_volcengine_preset_voice,
    _safe_num,
    _sanitize_verbatim_tts_for_engine,
    _strip_leading_verbatim_speaker_tag,
)
from app.orchestration.input_references import (
    _dedup_labeled_urls,
    _substitute_at_tokens_in_place,
)
from app.orchestration.media_processing import (
    _ensure_sa15_supported_audio_url,
    _load_media_bytes_for_processing,
    _maybe_extract_video_poster,
    _resolve_audio_duration_seconds,
    _resolve_audio_duration_with_source,
)
from app.orchestration.upstream_media import (
    _encode_url_for_cloud_provider,
    _resolve_ref_tokens_to_provider_urls,
    _resolve_ref_tokens_with_labels,
    _SlottedUpstreamContext,
)
from app.providers import (
    AudioGenerationRequest,
    AudioProvider,
    MediaGenerationResult,
)
from app.providers.dashscope.audio import is_dashscope_voice_clone_model
from app.providers.volcengine.audio import (
    SEED_ICL_2_0_MODEL_ID,
    format_seed_audio_1_5_voice_uri,
    is_seed_audio_1_5_model,
    is_seed_icl_2_0_model,
)
from app.services.usage_audit import AuditHandle
from app.services.voice_clone_prep import (
    VoiceCloneOverwriteConfirmRequiredError,
    resolve_or_enroll_voice_clone,
)
from app.storage.auth import is_internal_storage_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, kw_only=True)
class _AudioPlan:
    provider: AudioProvider
    request: AudioGenerationRequest
    audit: dict[str, Any]
    voice: VoiceResolution | None
    voice_clone_cache_hit: bool | None
    purpose: str
    config_purpose: str | None
    is_verbatim_voice_tts: bool
    is_voice_purpose: bool
    suppress_fallback: bool


async def generate_audio(
    io: GenerationIO,
    inputs: GenerationInput,
    dispatch: Dispatch,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    cards: CardReferences,
    inline_budget: _InlinePayloadBudget | None,
    has_real_key_for_node: bool,
    eff_audio_task_pre: str,
    confirm_overwrite_flag: bool,
) -> Candidate:
    plan = await _prepare_audio(
        io,
        inputs,
        dispatch,
        slotted_ctx=slotted_ctx,
        cards=cards,
        inline_budget=inline_budget,
        has_real_key_for_node=has_real_key_for_node,
        eff_audio_task_pre=eff_audio_task_pre,
        confirm_overwrite_flag=confirm_overwrite_flag,
    )
    async with dispatch.audit(io.db, **plan.audit) as audit:
        with dispatch.submit(audit):
            res = await plan.provider.generate_audio(plan.request, on_progress=dispatch.progress)
        return await _convert_audio(io, inputs, plan, res, audit)


async def _prepare_audio(
    io: GenerationIO,
    inputs: GenerationInput,
    dispatch: Dispatch,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    cards: CardReferences,
    inline_budget: _InlinePayloadBudget | None,
    has_real_key_for_node: bool,
    eff_audio_task_pre: str,
    confirm_overwrite_flag: bool,
) -> _AudioPlan:
    db = io.db
    node = io.node
    storage = io.storage
    models = io.models
    owner_user_id = inputs.owner_user_id
    model_spec = inputs.model_spec
    prompt = inputs.prompt
    watermark = inputs.watermark
    all_cards = cards.all_cards
    matched_cards = cards.matched

    params = dict(inputs.params)
    if not has_real_key_for_node:
        assert_registry_can_generate(models, modality="audio", model_spec=model_spec)
        raise RuntimeError(
            "未配置可用的音频生成 API Key，请先在「个人设置 → 模型服务」中配置"
            "火山方舟、豆包语音、阿里云百炼或 MiniMax API Key"
        )

    provider, model_id = models.resolve_audio(model_spec)
    generated_provider_name = getattr(provider, "provider_name", None)
    aud_prov_name = str(generated_provider_name or "").strip().lower()
    is_minimax_audio = aud_prov_name == "minimax"
    is_minimax_music = is_minimax_audio and "music" in model_id.lower()
    is_minimax_speech = is_minimax_audio and not is_minimax_music
    is_sa15 = is_seed_audio_1_5_model(model_id)
    is_vc_dashscope = aud_prov_name == "dashscope" and is_dashscope_voice_clone_model(model_id)
    is_vc_icl2 = aud_prov_name == "volcengine" and is_seed_icl_2_0_model(model_id)
    is_vc_model = is_vc_dashscope or is_vc_icl2 or is_voice_clone_audio_model(provider, model_id)
    audio_task_type: Any = eff_audio_task_pre
    if not is_sa15 and audio_task_type in ("separate", "dubbing"):
        raise ValueError(_SEED_AUDIO_1_5_TASK_GATE_ERROR)
    if not is_sa15:
        audio_task_type = "generate"

    default_aud_fmt = "mp3" if is_minimax_audio else "wav"
    raw_fmt = str(params.get("format") or params.get("audio_format") or default_aud_fmt).strip().lower()
    allowed_aud_fmts = ("wav", "mp3", "flac", "pcm") if is_minimax_audio else ("wav", "mp3", "pcm", "ogg_opus")
    audio_fmt: Any = raw_fmt if raw_fmt in allowed_aud_fmts else default_aud_fmt
    sample_rate_val = int(round(_safe_num(params.get("sample_rate"), 44100.0)))

    if params.get("speed_ratio") is not None or params.get("speed") is not None:
        speed_ratio = _safe_num(params.get("speed_ratio", params.get("speed", 1.0)), 1.0)
        raw_speech_rate = int(round((speed_ratio - 1.0) * 100))
    elif params.get("speech_rate") is not None:
        raw_speech_rate = int(round(_safe_num(params.get("speech_rate"), 0.0)))
    else:
        raw_speech_rate = 0
    speech_rate = max(-50, min(100, raw_speech_rate))

    if params.get("volume_ratio") is not None or params.get("volume") is not None:
        volume_ratio = _safe_num(params.get("volume_ratio", params.get("volume", 1.0)), 1.0)
        raw_loudness_rate = int(round((volume_ratio - 1.0) * 100))
    elif params.get("loudness_rate") is not None:
        raw_loudness_rate = int(round(_safe_num(params.get("loudness_rate"), 0.0)))
    else:
        raw_loudness_rate = 0
    loudness_rate = max(-50, min(100, raw_loudness_rate))

    if params.get("pitch") is not None:
        raw_pitch_rate = int(round(_safe_num(params.get("pitch"), 0.0)))
    elif params.get("pitch_rate") is not None:
        raw_pitch_rate = int(round(_safe_num(params.get("pitch_rate"), 0.0)))
    else:
        raw_pitch_rate = 0
    pitch_rate = max(-12, min(12, raw_pitch_rate))

    enable_subtitle = _coerce_bool(params.get("subtitles"), default=False)
    watermark_cfg = params.get("watermark") if isinstance(params.get("watermark"), dict) else {}

    sources = await _audio_sources(
        io,
        inputs,
        slotted_ctx=slotted_ctx,
        inline_budget=inline_budget,
        is_sa15=is_sa15,
        audio_task_type=audio_task_type,
    )
    merged_audio_ref_imgs = sources.images
    ref_video_for_audio = sources.video
    sa15_aud_max_bytes = sources.audio_limit
    base_audio_ref_entries = sources.audio_entries
    raw_explicit_purpose = str(params.get("purpose") or "").strip().lower()
    has_quoted_dialogue_pre = bool(_SA15_QUOTED_DIALOGUE_RE.search(prompt or "") or "{" in (prompt or ""))
    is_pure_music_or_sfx_pre = raw_explicit_purpose in ("music", "sfx") and not has_quoted_dialogue_pre
    aud_mid_low = str(model_id or "").strip().lower().replace("_", "-")
    is_spoken_only_tts = (
        aud_prov_name == "deepseek"
        or "deepseek-tts" in aud_mid_low
        or is_minimax_speech
        or aud_mid_low.startswith("speech-2.8")
    )
    if is_vc_model and is_pure_music_or_sfx_pre:
        raise ValueError(
            "当前声音复刻模型仅支持人声配音（voice），不支持生成纯音乐或音效，"
            "请切换为火山 Seed Audio 1.5 / 1.0 或 minimax:music-3.0"
        )
    if is_spoken_only_tts and is_pure_music_or_sfx_pre:
        raise ValueError(
            f"当前语音合成模型（{aud_prov_name}:{model_id}）仅支持人声朗读配音，"
            "不支持纯音乐（BGM）或音效（SFX）生成（否则会把提示词当作台词朗读）；"
            "请切换至火山 Seed Audio 1.5 / 1.0 或 MiniMax Music 3.0（minimax:music-3.0）"
        )

    raw_voice = (
        None
        if (is_pure_music_or_sfx_pre and not is_vc_model)
        else (params.get("voice_id") or params.get("voice_type") or params.get("speaker") or params.get("voice"))
    )
    explicit_voice_id = resolve_voice_preset(raw_voice)
    if explicit_voice_id:
        explicit_voice_id = VOICE_PRESET_MAP.get(explicit_voice_id, explicit_voice_id)
    if explicit_voice_id and explicit_voice_id.strip().lower().startswith("vcl_"):
        explicit_voice_id = None
    if is_vc_model and _is_volcengine_preset_voice(explicit_voice_id):
        explicit_voice_id = None
    explicit_voice_id = _filter_voice_id_for_audio_provider(
        explicit_voice_id,
        aud_prov_name,
        is_voice_clone_model=is_vc_model,
    )

    # TI2A guard: when an upstream/explicit image is connected and the user did NOT
    # manually pick a `voice_id`, do NOT let auto-matched character cards clobber TI2A!
    is_ti2a_image_connected = (
        bool(merged_audio_ref_imgs)
        and not base_audio_ref_entries
        and not ref_video_for_audio
        and audio_task_type not in ("separate", "dubbing")
        and not is_vc_model
    )
    voice_id_val: str | None = explicit_voice_id
    voice_id_char_labels: list[str] = []
    audio_char_aliases_by_name_low: dict[str, list[str]] = {}
    audio_ref_entries = list(base_audio_ref_entries)
    card_voice_clone_id = ""
    card_voice_ref_audio_url: str = ""
    card_icl_speaker_id: str = ""

    if (
        audio_task_type not in ("separate", "dubbing")
        and matched_cards
        and (is_vc_model or not is_pure_music_or_sfx_pre)
        and not (is_ti2a_image_connected and not explicit_voice_id)
    ):
        char_voices: list[tuple[str, str]] = []
        bound_vc_card = False
        for mc in matched_cards:
            if is_vc_model:
                if not bound_vc_card:
                    c_vcl = str(mc.get("voice_clone_id") or "").strip()
                    c_vref = str(mc.get("voice_reference_audio_url") or "").strip()
                    c_raw_vid = str(mc.get("voice_id") or "").strip()
                    c_icl_spk = (
                        c_raw_vid
                        if (c_raw_vid and c_raw_vid.startswith("S_") and not _is_volcengine_preset_voice(c_raw_vid))
                        else ""
                    )
                    if c_vcl or c_vref or c_icl_spk:
                        card_voice_clone_id = c_vcl
                        card_voice_ref_audio_url = c_vref
                        card_icl_speaker_id = c_icl_spk if is_vc_icl2 else ""
                        bound_vc_card = True
                continue
            c_vcl_non_vc = str(mc.get("voice_clone_id") or "").strip()
            c_vmodel_non_vc = str(mc.get("voice_model_spec") or "").strip()
            c_raw_vid_non_vc = str(mc.get("voice_id") or "").strip()
            is_card_cloned_voice = bool(
                c_vcl_non_vc
                or (c_vmodel_non_vc and is_voice_clone_audio_model(c_vmodel_non_vc))
                or c_raw_vid_non_vc.startswith(("qwen-tts-vc-", "cosyvoice-", "vcl_", "S_"))
            )
            if is_card_cloned_voice:
                if is_sa15:
                    c_vref_non_vc = str(mc.get("voice_reference_audio_url") or "").strip()
                    if c_vref_non_vc and not c_vref_non_vc.startswith(("speaker://", "file://", "asset://", "tos://")):
                        try:
                            enc_c_vref = await _encode_url_for_cloud_provider(
                                c_vref_non_vc,
                                db=db,
                                node=node,
                                storage=storage,
                                requester_user_id=owner_user_id,
                                allow_ark_asset=False,
                                allow_tos_uri=False,
                                max_inline_bytes=sa15_aud_max_bytes,
                                raise_on_too_large=False,
                                inline_budget=inline_budget,
                            )
                        except Exception:
                            enc_c_vref = None
                        if enc_c_vref:
                            cname_vc = str(mc.get("name") or "").strip().lstrip("@").strip()
                            c_aliases_vc = _extract_card_clean_aliases(mc)
                            if cname_vc and c_aliases_vc:
                                bucket_aud = audio_char_aliases_by_name_low.setdefault(cname_vc.lower(), [])
                                seen_ab_low = {a.lower() for a in bucket_aud}
                                for al in c_aliases_vc:
                                    if al.lower() not in seen_ab_low:
                                        seen_ab_low.add(al.lower())
                                        bucket_aud.append(al)
                            audio_ref_entries.append((enc_c_vref, None, cname_vc or None))
                continue
            cand_v = resolve_voice_preset(mc.get("voice_id"))
            if not cand_v:
                continue
            mapped_v = _filter_voice_id_for_audio_provider(
                VOICE_PRESET_MAP.get(cand_v, cand_v),
                aud_prov_name,
                is_voice_clone_model=is_vc_model,
            )
            if not mapped_v:
                continue
            cname = str(mc.get("name") or "").strip().lstrip("@").strip()
            c_aliases = _extract_card_clean_aliases(mc)
            if cname and c_aliases:
                bucket_aud = audio_char_aliases_by_name_low.setdefault(cname.lower(), [])
                seen_ab_low = {a.lower() for a in bucket_aud}
                for al in c_aliases:
                    if al.lower() not in seen_ab_low:
                        seen_ab_low.add(al.lower())
                        bucket_aud.append(al)
            char_voices.append((cname, mapped_v))

        if char_voices:
            if not is_sa15:
                if not voice_id_val:
                    voice_id_val = char_voices[0][1]
            else:
                if explicit_voice_id:
                    exp_uri = format_seed_audio_1_5_voice_uri(explicit_voice_id)
                    for cname, mv in char_voices:
                        mv_uri = format_seed_audio_1_5_voice_uri(mv)
                        if mv_uri == exp_uri:
                            if cname and cname not in voice_id_char_labels:
                                voice_id_char_labels.append(cname)
                        elif mv_uri:
                            audio_ref_entries.append((mv_uri, None, cname or None))
                elif len(char_voices) == 1:
                    voice_id_val = char_voices[0][1]
                    if char_voices[0][0]:
                        voice_id_char_labels.append(char_voices[0][0])
                else:
                    # Collect ALL matched character voices in appearance order (up to 6 on 1.5)!
                    voice_id_val = None
                    for cname, mv in char_voices:
                        mv_uri = format_seed_audio_1_5_voice_uri(mv)
                        if mv_uri:
                            audio_ref_entries.append((mv_uri, None, cname or None))

    if audio_task_type in ("separate", "dubbing"):
        voice_id_val = None
    elif not is_vc_model and voice_id_val and voice_id_val.strip().lower().startswith("vcl_"):
        voice_id_val = None

    deduped_audio_ref_entries = _dedup_labeled_urls(audio_ref_entries)
    if is_sa15 and audio_task_type == "generate":
        if voice_id_val:
            v_uri_cap = format_seed_audio_1_5_voice_uri(voice_id_val)
            if v_uri_cap and v_uri_cap not in [u for u, _, _ in deduped_audio_ref_entries[:6]]:
                deduped_audio_ref_entries = deduped_audio_ref_entries[:5]
            else:
                deduped_audio_ref_entries = deduped_audio_ref_entries[:6]
        else:
            deduped_audio_ref_entries = deduped_audio_ref_entries[:6]
    elif is_sa15 and audio_task_type == "separate":
        deduped_audio_ref_entries = deduped_audio_ref_entries[:1]
    if is_sa15 and deduped_audio_ref_entries:
        await release_readonly_tx(db)
        converted_aud_entries: list[tuple[str, list[str], list[str]]] = []
        for raw_au, ntitles, cnames in deduped_audio_ref_entries:
            norm_au = await _ensure_sa15_supported_audio_url(raw_au, max_inline_bytes=sa15_aud_max_bytes)
            converted_aud_entries.append((norm_au, ntitles, cnames))
        deduped_audio_ref_entries = converted_aud_entries
    merged_audio_refs = [u for u, _, _ in deduped_audio_ref_entries]

    had_voice_before_clear = bool(voice_id_val)
    if not is_sa15 and not is_vc_model and not is_minimax_speech and merged_audio_refs and voice_id_val:
        voice_id_val = None

    voice = None
    voice_clone_cache_hit = None
    if is_vc_model:
        # Fail before any billable voice enrollment, after resolving real speaker labels.
        if clone_limit := audio_text_limit(f"{aud_prov_name}:{model_id}"):
            spoken = _sanitize_verbatim_tts_for_engine(prompt, preserve_paralinguistic_tags=False)
            clone_limit.check(_strip_leading_verbatim_speaker_tag(spoken, matched_cards))
        card = _CardVoice(card_voice_clone_id, card_voice_ref_audio_url, card_icl_speaker_id)
        voice_id_val, voice, voice_clone_cache_hit = await _resolve_voice_clone(
            io,
            inputs,
            dispatch,
            sources=sources,
            card=card,
            merged_audio_refs=merged_audio_refs,
            slotted_ctx=slotted_ctx,
            provider=provider,
            model_id=model_id,
            voice_id_val=voice_id_val,
            is_vc_dashscope=is_vc_dashscope,
            is_vc_icl2=is_vc_icl2,
            confirm_overwrite_flag=confirm_overwrite_flag,
        )
    raw_purpose_param = str(params.get("purpose") or "").strip().lower()
    if is_vc_model:
        purpose_val = "voice"
    elif is_minimax_music:
        purpose_val = raw_purpose_param if raw_purpose_param in ("music", "bgm", "song") else "music"
    elif is_minimax_speech:
        purpose_val = (
            raw_purpose_param if raw_purpose_param in ("voice", "tts", "speech", "narration", "dialogue") else "voice"
        )
    elif raw_purpose_param:
        purpose_val = raw_purpose_param
    elif is_sa15:
        purpose_val = _infer_audio_purpose_when_empty(
            node_title=node.title,
            prompt_text=prompt,
            has_voice_signal=bool(voice_id_val or merged_audio_refs or enable_subtitle or has_quoted_dialogue_pre),
        )
    else:
        purpose_val = _infer_audio_purpose_when_empty(
            node_title=node.title,
            prompt_text=prompt,
            has_voice_signal=bool(
                voice_id_val
                or had_voice_before_clear
                or merged_audio_refs
                or enable_subtitle
                or has_quoted_dialogue_pre
                or aud_prov_name == "deepseek"
            ),
        )
    if audio_task_type in ("separate", "dubbing"):
        purpose_val = audio_task_type
    elif not raw_purpose_param:
        params["purpose"] = purpose_val
    is_voice_purpose = purpose_val in (
        "voice",
        "tts",
        "speech",
        "narration",
        "dialogue",
    )

    is_verbatim_voice_tts = is_vc_model or (not is_sa15 and is_voice_purpose)
    has_explicit_lyrics = bool(str(params.get("lyrics") or "").strip())
    is_explicit_vocal = params.get("is_instrumental") is False or (
        isinstance(params.get("is_instrumental"), str)
        and params["is_instrumental"].strip().lower() in ("false", "0", "no")
    )
    if is_verbatim_voice_tts:
        tts_text = _sanitize_verbatim_tts_for_engine(
            prompt,
            preserve_paralinguistic_tags=is_minimax_speech,
        )
        if matched_cards:
            tts_text = _strip_leading_verbatim_speaker_tag(tts_text, matched_cards)
    elif (
        not is_sa15
        and not is_vc_model
        and aud_prov_name not in ("deepseek", "minimax")
        and not has_explicit_lyrics
        and not is_explicit_vocal
        and purpose_val == "music"
        and not voice_id_val
        and "音乐" not in prompt
        and "配乐" not in prompt
    ):
        tts_text = f"[纯音乐氛围配乐] {prompt}"
    else:
        tts_text = prompt
    # On Seed Audio 1.5 ONLY: deterministic in-place `@<title>` / `@<character>` -> `@音频N`
    # strictly mirroring `audio.py` (`reference_audio_urls` first 1..K, `voice_id` at K+1, cap 6;
    # `separate` uses slot 1). NEVER mutate Seed Audio 1.0 `tts_text` or quoted dialogue!
    if is_sa15 and audio_task_type in ("generate", "separate") and "@" in tts_text:
        mirrored_slots: list[tuple[str, list[str], list[str]]] = list(deduped_audio_ref_entries)
        if voice_id_val and audio_task_type == "generate":
            v_uri_mirror = format_seed_audio_1_5_voice_uri(voice_id_val)
            if v_uri_mirror:
                existing_slot = next((item for item in mirrored_slots if item[0] == v_uri_mirror), None)
                if existing_slot is not None:
                    for cl in voice_id_char_labels:
                        if cl not in existing_slot[2]:
                            existing_slot[2].append(cl)
                else:
                    mirrored_slots.append((v_uri_mirror, [], list(voice_id_char_labels)))
        mirrored_slots = mirrored_slots[:1] if audio_task_type == "separate" else mirrored_slots[:6]
        audio_token_map: dict[str, str] = {}
        audio_char_tokens: set[str] = set()
        seen_aud_keys_low: set[str] = set()
        for idx_a, (_u, ntitles, cnames) in enumerate(mirrored_slots, start=1):
            for nt in ntitles:
                nt_low = nt.lower()
                if nt_low not in seen_aud_keys_low:
                    seen_aud_keys_low.add(nt_low)
                    audio_token_map[nt] = f"@音频{idx_a}"
            for cn in cnames:
                cn_low = cn.lower()
                audio_char_tokens.add(cn)
                if cn_low not in seen_aud_keys_low:
                    seen_aud_keys_low.add(cn_low)
                    audio_token_map[cn] = f"@音频{idx_a}"
        # Register bound card aliases after primary names & node titles so primary names win
        for idx_a, (_u, _ntitles, cnames) in enumerate(mirrored_slots, start=1):
            for cn in cnames:
                for al in audio_char_aliases_by_name_low.get(cn.lower(), ()):
                    al_low = al.lower()
                    if al_low not in seen_aud_keys_low:
                        seen_aud_keys_low.add(al_low)
                        audio_token_map[al] = f"@音频{idx_a}"
                        audio_char_tokens.add(al)
        if audio_token_map:
            preserve_aud_tokens = [
                *slotted_ctx.upstream_node_titles,
                *(str(c.get("name") or "").strip() for c in all_cards if isinstance(c, dict)),
                *(al for c in all_cards if isinstance(c, dict) for al in _extract_card_clean_aliases(c)),
            ]
            tts_text = _substitute_at_tokens_in_place(
                tts_text,
                audio_token_map,
                preserve_tokens=preserve_aud_tokens,
                skip_quotes=True,
                character_tokens=audio_char_tokens,
                prevent_numeric_adhesion=True,
            )

    dubbing_cfg: dict[str, Any] | None = None
    if is_sa15 and audio_task_type == "dubbing":
        dubbing_cfg = dict(params["dubbing_config"]) if isinstance(params.get("dubbing_config"), dict) else {}
        if isinstance(dubbing_cfg.get("custom_subtitle"), str):
            cs_nested = dubbing_cfg["custom_subtitle"].strip()
            if cs_nested:
                dubbing_cfg["custom_subtitle"] = {"format": "srt", "url": cs_nested}
            else:
                dubbing_cfg.pop("custom_subtitle", None)
        if params.get("target_language") is not None and str(params.get("target_language")).strip():
            dubbing_cfg["target_language"] = str(params["target_language"]).strip()
        if params.get("dialogue_enhancement") is not None and str(params.get("dialogue_enhancement")).strip():
            dubbing_cfg["dialogue_enhancement"] = str(params["dialogue_enhancement"]).strip()
        top_nonempty_glossaries = (
            "glossaries" in params and isinstance(params.get("glossaries"), list) and len(params["glossaries"]) > 0
        )
        top_nonempty_custom_sub = False
        if "glossaries" in params and isinstance(params.get("glossaries"), list):
            dubbing_cfg["glossaries"] = list(params["glossaries"])
        if "custom_subtitle" in params and params.get("custom_subtitle") is not None:
            raw_top_cs = params["custom_subtitle"]
            if isinstance(raw_top_cs, str):
                cs_s = raw_top_cs.strip()
                if cs_s:
                    dubbing_cfg["custom_subtitle"] = {"format": "srt", "url": cs_s}
                    top_nonempty_custom_sub = True
                else:
                    dubbing_cfg.pop("custom_subtitle", None)
            elif isinstance(raw_top_cs, dict):
                cs_u = str(raw_top_cs.get("url") or "").strip()
                if cs_u:
                    dubbing_cfg["custom_subtitle"] = {
                        **raw_top_cs,
                        "format": str(raw_top_cs.get("format") or "srt").strip().lower() or "srt",
                        "url": cs_u,
                    }
                    top_nonempty_custom_sub = True
                else:
                    dubbing_cfg.pop("custom_subtitle", None)
        if top_nonempty_custom_sub:
            dubbing_cfg.pop("glossaries", None)
        elif top_nonempty_glossaries:
            dubbing_cfg.pop("custom_subtitle", None)
        dubbing_cfg.setdefault("target_language", "en")

    has_dubbing_custom_sub = bool(
        isinstance(dubbing_cfg, dict)
        and isinstance(dubbing_cfg.get("custom_subtitle"), dict)
        and str(dubbing_cfg["custom_subtitle"].get("url") or "").strip()
    )
    has_quoted_dialogue = bool(_SA15_QUOTED_DIALOGUE_RE.search(prompt or "") or "{" in (prompt or ""))
    is_pure_music_or_sfx = purpose_val in ("music", "sfx") and not has_quoted_dialogue
    suppress_subtitle_req = audio_task_type == "separate" or (audio_task_type == "dubbing" and has_dubbing_custom_sub)
    suppress_audio_subtitle_fallback = (
        suppress_subtitle_req or (is_sa15 and audio_task_type == "dubbing") or is_pure_music_or_sfx
    )
    effective_enable_subtitle = False if suppress_subtitle_req else enable_subtitle

    include_video_flag = (
        _coerce_bool(params.get("include_video"), audio_task_type == "dubbing")
        if is_sa15 and (audio_task_type == "dubbing" or ref_video_for_audio)
        else False
    )
    final_audio_ref_image = (
        None
        if (
            merged_audio_refs
            or voice_id_val
            or (is_sa15 and ref_video_for_audio)
            or audio_task_type in ("separate", "dubbing")
        )
        else (merged_audio_ref_imgs[0] if merged_audio_ref_imgs else None)
    )
    _enforce_inline_payload_budget(
        [*merged_audio_refs, ref_video_for_audio, final_audio_ref_image],
        limit_bytes=(
            MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5_SEPARATE
            if (is_sa15 and audio_task_type == "separate")
            else MAX_TOTAL_INLINE_BYTES_SEED_AUDIO_1_5
            if is_sa15
            else MAX_TOTAL_INLINE_BYTES_SEEDANCE
        ),
    )
    audio_req_params: dict[str, Any] = {"watermark": watermark_cfg}
    if is_vc_model and params.get("language_type"):
        audio_req_params["language_type"] = str(params.get("language_type")).strip()
    for aud_extra_k in (
        "lyrics",
        "is_instrumental",
        "emotion",
        "language_boost",
        "bitrate",
        "instruction",
    ):
        if params.get(aud_extra_k) is not None:
            audio_req_params[aud_extra_k] = params[aud_extra_k]
    if audio_task_type != "dubbing" and (limit := audio_text_limit(f"{aud_prov_name}:{model_id}")):
        limit.check(tts_text)
    audio_req = AudioGenerationRequest(
        model_id=model_id,
        text=tts_text,
        voice_id=voice_id_val,
        reference_audio_urls=merged_audio_refs,
        reference_image_url=final_audio_ref_image,
        reference_video_url=ref_video_for_audio if is_sa15 else None,
        audio_task_type=audio_task_type if is_sa15 else None,
        dubbing_config=dubbing_cfg,
        include_video=include_video_flag,
        audio_format=audio_fmt,
        sample_rate=sample_rate_val,
        speech_rate=speech_rate,
        loudness_rate=loudness_rate,
        pitch_rate=pitch_rate,
        enable_subtitle=effective_enable_subtitle,
        watermark=watermark,
        params=audio_req_params,
    )
    if is_sa15 and audio_task_type == "dubbing":
        aud_action = "tts_dub"
    elif is_sa15 and audio_task_type == "separate":
        aud_action = "audio_separate"
    elif is_voice_purpose:
        aud_action = "tts_generate"
    else:
        aud_action = f"audio_{purpose_val or 'generate'}"
    details = dict(
        category="audio",
        provider=getattr(provider, "provider_name", None),
        model_id=model_id,
        action=aud_action,
        input_summary=prompt or purpose_val,
        input_payload={
            "prompt": tts_text,
            "refs": {
                "audios": merged_audio_refs,
                "video": ref_video_for_audio if is_sa15 else None,
                "image": final_audio_ref_image,
            },
        },
        params={
            "audio_task_type": audio_task_type if is_sa15 else None,
            "purpose": purpose_val,
            "voice_id": voice_id_val,
            "audio_format": audio_fmt,
            "sample_rate": sample_rate_val,
            "enable_subtitle": effective_enable_subtitle,
            "include_video": include_video_flag,
            "dubbing_config": dubbing_cfg,
            "watermark": watermark,
        },
    )

    return _AudioPlan(
        provider=provider,
        request=audio_req,
        audit=details,
        voice=voice,
        voice_clone_cache_hit=voice_clone_cache_hit,
        purpose=purpose_val,
        config_purpose=params.get("purpose"),
        is_verbatim_voice_tts=is_verbatim_voice_tts,
        is_voice_purpose=is_voice_purpose,
        suppress_fallback=suppress_audio_subtitle_fallback,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class _AudioSources:
    audio_limit: int | None
    explicit_audio: list[tuple[str, str | None]]
    explicit_videos: list[str]
    audio_entries: list[tuple[str, str | None, str | None]]
    video: str | None
    images: list[str]


async def _audio_sources(
    io: GenerationIO,
    inputs: GenerationInput,
    *,
    slotted_ctx: _SlottedUpstreamContext,
    inline_budget: _InlinePayloadBudget | None,
    is_sa15: bool,
    audio_task_type: str,
) -> _AudioSources:
    params = inputs.params
    db = io.db
    node = io.node
    storage = io.storage
    canvas_id = io.node.canvas_id
    owner_user_id = inputs.owner_user_id
    upstream_images = slotted_ctx.all_edge_images
    upstream_videos = slotted_ctx.upstream_videos
    raw_aref_auds = params.get("reference_audios")
    sa15_aud_max_bytes = (
        _SEED_AUDIO_1_5_SEPARATE_MAX_BYTES
        if (is_sa15 and audio_task_type == "separate")
        else _SEED_AUDIO_1_5_TA2A_MAX_BYTES
        if is_sa15
        else None
    )
    explicit_aref_aud_pairs = (
        await _resolve_ref_tokens_with_labels(
            raw_aref_auds,
            db=db,
            canvas_id=canvas_id,
            context_node=node,
            storage=storage,
            requester_user_id=owner_user_id,
            allow_ark_asset=False,
            allow_tos_uri=False,
            max_inline_bytes=sa15_aud_max_bytes,
            raise_on_too_large=is_sa15,
            inline_budget=inline_budget,
        )
        if isinstance(raw_aref_auds, list) and raw_aref_auds
        else []
    )
    base_audio_ref_entries: list[tuple[str, str | None, str | None]] = [
        *((u, lbl, None) for u, lbl in explicit_aref_aud_pairs),
        *((u, lbl, None) for lbl, u in slotted_ctx.edge_audio_entries),
    ]

    raw_ref_vid_single = str(params.get("reference_video_url") or "").strip()
    raw_aref_vids = (
        [raw_ref_vid_single]
        if raw_ref_vid_single
        else (
            [v for v in params.get("reference_videos") if str(v or "").strip()]
            if isinstance(params.get("reference_videos"), list)
            else []
        )
    )
    explicit_aref_vids = (
        await _resolve_ref_tokens_to_provider_urls(
            raw_aref_vids,
            db=db,
            canvas_id=canvas_id,
            context_node=node,
            storage=storage,
            requester_user_id=owner_user_id,
            allow_base64=not is_sa15,
            allow_ark_asset=False,
            allow_tos_uri=is_sa15,
            disallowed_base64_error=(_SEED_AUDIO_1_5_LOCAL_VIDEO_ERROR if is_sa15 else None),
            inline_budget=inline_budget,
        )
        if raw_aref_vids
        else []
    )
    merged_audio_ref_vids = list(dict.fromkeys([*explicit_aref_vids, *upstream_videos]))
    if is_sa15 and slotted_ctx.dropped_local_video_urls:
        if not merged_audio_ref_vids or (
            not explicit_aref_vids
            and slotted_ctx.raw_upstream_video_urls
            and slotted_ctx.raw_upstream_video_urls[0] in slotted_ctx.dropped_local_video_urls
        ):
            raise ValueError(_SEED_AUDIO_1_5_LOCAL_VIDEO_ERROR)
    ref_video_for_audio = merged_audio_ref_vids[0] if merged_audio_ref_vids else None

    # P1-4 Seed Audio 1.5 upstream video preflight limits
    # (`360p-1080p`, pixels <= 2,086,876, duration 4-360s)
    if is_sa15 and ref_video_for_audio:
        matched_vmeta = next(
            (
                vm
                for vm in slotted_ctx.upstream_video_meta
                if vm.get("url") == ref_video_for_audio or vm.get("raw_url") == ref_video_for_audio
            ),
            None,
        )
        if matched_vmeta is not None:
            v_res_str = str(matched_vmeta.get("resolution") or "").strip().lower()
            v_w = _safe_num(matched_vmeta.get("width"), 0.0)
            v_h = _safe_num(matched_vmeta.get("height"), 0.0)
            v_px = int(v_w * v_h) if (v_w > 0 and v_h > 0) else 0
            v_dur_raw = matched_vmeta.get("duration")
            v_dur_f: float | None = None
            if v_dur_raw is not None and not isinstance(v_dur_raw, bool):
                cand_vd = _safe_num(v_dur_raw, -1.0)
                if cand_vd > 0.0:
                    v_dur_f = cand_vd / 1000.0 if cand_vd > 3600.0 else cand_vd
            if v_res_str in ("4k", "2160p") or (v_px > _SEED_AUDIO_1_5_MAX_VIDEO_PIXELS):
                raise ValueError(
                    "Seed Audio 1.5 参考视频/翻配仅支持 360p–1080p 分辨率"
                    f"（总像素不超过 {_SEED_AUDIO_1_5_MAX_VIDEO_PIXELS:,}），"
                    "当前上游视频超出分辨率上限（如 4K），请先转为 1080p 或以下视频后重试"
                )
            if v_dur_f is not None and (v_dur_f < 3.95 or v_dur_f > 360.05):
                raise ValueError(
                    f"Seed Audio 1.5 参考视频/翻配要求视频时长在 4–360 秒之间"
                    f"（当前上游视频为 {v_dur_f:.1f}s），请调整视频时长后重试"
                )

    raw_aref_img_single = str(params.get("reference_image_url") or "").strip()
    raw_aref_imgs = (
        [raw_aref_img_single]
        if raw_aref_img_single
        else (
            [img for img in params.get("reference_images") if str(img or "").strip()]
            if isinstance(params.get("reference_images"), list)
            else []
        )
    )
    explicit_aref_imgs = (
        await _resolve_ref_tokens_to_provider_urls(
            raw_aref_imgs,
            db=db,
            canvas_id=canvas_id,
            context_node=node,
            storage=storage,
            requester_user_id=owner_user_id,
            allow_ark_asset=False,
            allow_tos_uri=False,
            max_inline_bytes=(_SEED_AUDIO_1_5_TI2A_MAX_BYTES if is_sa15 else None),
            raise_on_too_large=is_sa15,
            inline_budget=inline_budget,
        )
        if raw_aref_imgs
        else []
    )
    merged_audio_ref_imgs = list(dict.fromkeys([*explicit_aref_imgs, *upstream_images]))

    return _AudioSources(
        audio_limit=sa15_aud_max_bytes,
        explicit_audio=explicit_aref_aud_pairs,
        explicit_videos=explicit_aref_vids,
        audio_entries=base_audio_ref_entries,
        video=ref_video_for_audio,
        images=merged_audio_ref_imgs,
    )


@dataclass(frozen=True, slots=True)
class _CardVoice:
    clone_id: str
    url: str
    speaker_id: str


async def _resolve_voice_clone(
    io: GenerationIO,
    inputs: GenerationInput,
    dispatch: Dispatch,
    *,
    sources: _AudioSources,
    card: _CardVoice,
    merged_audio_refs: list[str],
    slotted_ctx: _SlottedUpstreamContext,
    provider: AudioProvider,
    model_id: str,
    voice_id_val: str | None,
    is_vc_dashscope: bool,
    is_vc_icl2: bool,
    confirm_overwrite_flag: bool,
) -> tuple[str | None, VoiceResolution | None, bool | None]:
    """Resolve a requester-owned clone or guard and enroll the selected reference."""
    params = inputs.params
    card_voice_clone_id, card_voice_ref_audio_url, card_icl_speaker_id = card.clone_id, card.url, card.speaker_id
    explicit_aref_aud_pairs, explicit_aref_vids = sources.explicit_audio, sources.explicit_videos
    ref_video_for_audio = sources.video
    raw_aref_auds = params.get("reference_audios")
    db = io.db
    node = io.node
    storage = io.storage
    canvas_id = io.node.canvas_id
    node_id = io.node.id
    models = io.models
    owner_user_id = inputs.owner_user_id
    settings = io.models.settings
    resolved_vc_row: UserVoiceClone | None = None
    resolved_vc_source_url = ""
    resolved_vc_model_spec = ""
    resolved_voice_clone_id = None
    voice_clone_cache_hit: bool | None = None
    migrated_own_clone = False
    mismatched_own_ds_voice = False
    explicit_param_vcl = str(params.get("voice_clone_id") or "").strip()
    eff_clone_id = explicit_param_vcl or card_voice_clone_id
    owned_clone: UserVoiceClone | None = None
    cand_vc: UserVoiceClone | None = None
    own_mismatched_clone_ref_url = ""
    if eff_clone_id and owner_user_id:
        cand_vc = await db.scalar(
            select(UserVoiceClone)
            .where(
                UserVoiceClone.id == eff_clone_id,
                UserVoiceClone.user_id == owner_user_id,
                UserVoiceClone.status == "ready",
            )
            .execution_options(populate_existing=True)
        )
        if (
            cand_vc is not None
            and cand_vc.provider == provider.provider_name
            and cand_vc.target_model == model_id
            and (cand_vc.vendor_voice_id or "").strip()
        ):
            owned_clone = cand_vc
        elif cand_vc is not None:
            own_mismatched_clone_ref_url = (cand_vc.source_audio_url or "").strip()

    # P0-3: Strict Team BYOK isolation — if `eff_clone_id` is non-empty and not owned
    # by `owner_user_id` (or wrong provider/model), discard ALL shared vendor IDs
    # derived from that unowned clone so we never leak/hijack another member's slot.
    unowned_clone_ref = bool(eff_clone_id and owned_clone is None)
    if unowned_clone_ref:
        voice_id_val = None
        card_icl_speaker_id = ""
    elif voice_id_val and voice_id_val.strip().startswith("vcl_"):
        voice_id_val = None

    if is_vc_dashscope and owned_clone is None and voice_id_val:
        ds_vid_clean = voice_id_val.strip()
        if ds_vid_clean.startswith(("vcl_", "S_")):
            voice_id_val = None
        elif owner_user_id:
            own_ds_row = await db.scalar(
                select(UserVoiceClone)
                .where(
                    UserVoiceClone.provider == "dashscope",
                    UserVoiceClone.vendor_voice_id == ds_vid_clean,
                    UserVoiceClone.user_id == owner_user_id,
                    UserVoiceClone.status.in_(["ready", "enrolling"]),
                )
                .limit(1)
            )
            if own_ds_row is not None:
                if own_ds_row.target_model and own_ds_row.target_model != model_id:
                    # DashScope voice IDs are bound to their enrolled target_model;
                    # fall back to re-enrolling from the owner's recorded source audio.
                    voice_id_val = None
                    mismatched_own_ds_voice = True
                    if not own_mismatched_clone_ref_url:
                        own_mismatched_clone_ref_url = (own_ds_row.source_audio_url or "").strip()
            else:
                foreign_ds_row = await db.scalar(
                    select(UserVoiceClone.id)
                    .where(
                        UserVoiceClone.provider == "dashscope",
                        UserVoiceClone.vendor_voice_id == ds_vid_clean,
                        UserVoiceClone.user_id != owner_user_id,
                        UserVoiceClone.status.in_(["ready", "enrolling"]),
                    )
                    .limit(1)
                )
                if foreign_ds_row is not None:
                    voice_id_val = None

    migrated_own_clone = bool((cand_vc is not None and owned_clone is None) or mismatched_own_ds_voice)

    explicit_icl_spk = ""
    if is_vc_icl2:
        if not unowned_clone_ref:
            cand_icl_spk = (
                str(params.get("speaker_id") or "").strip() or (voice_id_val or "").strip() or card_icl_speaker_id
            )
            if cand_icl_spk and not cand_icl_spk.startswith("vcl_") and cand_icl_spk.startswith("S_"):
                explicit_icl_spk = cand_icl_spk
        if explicit_icl_spk and owner_user_id:
            own_spk_row = await db.scalar(
                select(UserVoiceClone.id)
                .where(
                    UserVoiceClone.provider == "volcengine",
                    UserVoiceClone.vendor_voice_id == explicit_icl_spk,
                    UserVoiceClone.user_id == owner_user_id,
                    UserVoiceClone.status.in_(["ready", "enrolling"]),
                )
                .limit(1)
            )
            if own_spk_row is None:
                foreign_spk_row = await db.scalar(
                    select(UserVoiceClone.id)
                    .where(
                        UserVoiceClone.provider == "volcengine",
                        UserVoiceClone.vendor_voice_id == explicit_icl_spk,
                        UserVoiceClone.user_id != owner_user_id,
                        UserVoiceClone.status.in_(["ready", "enrolling"]),
                    )
                    .limit(1)
                )
                if foreign_spk_row is not None:
                    logger.info(
                        "Discarding foreign Volcengine ICL speaker_id %s "
                        "for requester %s; falling back to default slot",
                        explicit_icl_spk,
                        owner_user_id,
                    )
                    explicit_icl_spk = ""

    # P2-7: Release DB readonly transaction after UserVoiceClone lookups and before ref HTTP download
    await release_readonly_tx(db)

    param_ref_audio_url = str(params.get("voice_reference_audio_url") or "").strip()
    explicit_raw_audio_url = ""
    if isinstance(raw_aref_auds, list) and raw_aref_auds:
        first_aref_tok = str(raw_aref_auds[0] or "").strip()
        if first_aref_tok.startswith(("http://", "https://", "/static/")):
            explicit_raw_audio_url = first_aref_tok
        elif first_aref_tok and not first_aref_tok.startswith(("data:", "asset://", "speaker://", "tos://", "file://")):
            clean_aref_tok = first_aref_tok.lstrip("@").strip("[]「」【】").strip()
            if clean_aref_tok.startswith("node://"):
                clean_aref_tok = clean_aref_tok[7:].strip()
            if clean_aref_tok:
                cand_aref_nd = await db.scalar(
                    select(CanvasNode).where(
                        CanvasNode.canvas_id == canvas_id,
                        or_(
                            CanvasNode.id == clean_aref_tok,
                            CanvasNode.title == clean_aref_tok,
                        ),
                    )
                )
                if cand_aref_nd is not None:
                    cand_aref_u = str((cand_aref_nd.output or {}).get("url") or "").strip()
                    if cand_aref_u and not cand_aref_u.startswith("data:"):
                        explicit_raw_audio_url = cand_aref_u
                await release_readonly_tx(db)
    upstream_raw_audio_url = (
        str(slotted_ctx.upstream_audio_meta[0].get("raw_url") or "").strip() if slotted_ctx.upstream_audio_meta else ""
    )
    first_merged_raw_audio_url = explicit_raw_audio_url if explicit_aref_aud_pairs else upstream_raw_audio_url
    upstream_raw_video_url = (
        str(slotted_ctx.raw_upstream_video_urls[0] or "").strip() if slotted_ctx.raw_upstream_video_urls else ""
    )
    upstream_video_node_vc = slotted_ctx.upstream_video_nodes[0] if slotted_ctx.upstream_video_nodes else None
    upstream_title_vc = (
        str(slotted_ctx.upstream_audio_meta[0].get("title") or "").strip()
        if slotted_ctx.upstream_audio_meta
        else ((upstream_video_node_vc.title or "").strip() if upstream_video_node_vc is not None else "")
    )
    connected_video_ref_vc = (
        (ref_video_for_audio or "") if explicit_aref_vids else (upstream_raw_video_url or ref_video_for_audio or "")
    )
    connected_ref_audio = merged_audio_refs[0] if merged_audio_refs else connected_video_ref_vc
    fallback_ref_audio = (
        (param_ref_audio_url or own_mismatched_clone_ref_url or card_voice_ref_audio_url)
        if (explicit_param_vcl or mismatched_own_ds_voice)
        else (param_ref_audio_url or card_voice_ref_audio_url or own_mismatched_clone_ref_url)
    )

    async def _load_first_vc_ref_bytes(
        candidates: list[str],
    ) -> tuple[bytes, str, str | None, str]:
        for ref_u in candidates:
            if not ref_u:
                continue
            is_upstream_vid_ref = bool(
                not merged_audio_refs
                and upstream_raw_video_url
                and ref_u == upstream_raw_video_url
                and upstream_video_node_vc is not None
            )
            ctx_node_vc = (
                upstream_video_node_vc if (is_upstream_vid_ref and upstream_video_node_vc is not None) else node
            )
            raw_b = await _load_media_bytes_for_processing(
                ref_u,
                db=db,
                node=ctx_node_vc,
                storage=storage,
                requester_user_id=owner_user_id,
            )
            if raw_b:
                default_ext = (
                    ".mp4"
                    if (
                        is_upstream_vid_ref
                        or (not merged_audio_refs and bool(connected_video_ref_vc) and ref_u == connected_video_ref_vc)
                    )
                    else ".wav"
                )
                src_ext = _guess_audio_ext_for_vc(ref_u, fallback=default_ext)
                rec_url = (
                    first_merged_raw_audio_url
                    if (merged_audio_refs and ref_u == merged_audio_refs[0] and first_merged_raw_audio_url)
                    else (None if ref_u.startswith("data:") else ref_u)
                )
                return raw_b, src_ext, rec_url, ref_u
        raise ValueError("无法读取声音复刻所需的参考音频，请确认参考音频节点或链接有效且有权访问")

    if is_vc_dashscope:
        # Priority (a): explicit/card `voice_clone_id` owned by requester & matching provider/model
        # (unless it only came from an implicit `@角色` card match while an upstream ref is wired)
        if owned_clone is not None and not (connected_ref_audio and not explicit_param_vcl):
            voice_id_val = owned_clone.vendor_voice_id.strip()
            resolved_voice_clone_id = owned_clone.id
            resolved_vc_row = owned_clone
            resolved_vc_source_url = (owned_clone.source_audio_url or "").strip()
            resolved_vc_model_spec = f"{owned_clone.provider}:{owned_clone.target_model}"
            voice_clone_cache_hit = True
        else:
            # Priority (b): fallback cleanly to `voice_reference_audio_url` / `connected_ref_audio`
            # and enroll under `requester_user_id`'s own BYOK DashScope account
            ref_cands = (
                [connected_ref_audio, fallback_ref_audio]
                if (
                    connected_ref_audio
                    and not explicit_param_vcl
                    and not param_ref_audio_url
                    and not mismatched_own_ds_voice
                )
                else [fallback_ref_audio, connected_ref_audio]
            )
            ref_cands = [u for u in dict.fromkeys(ref_cands) if u]
            if ref_cands:
                if not owner_user_id:
                    raise ValueError("声音复刻需要有效的用户身份以隔离个人音色缓存")
                await dispatch.progress(20, "正在预处理参考音频并检查个人复刻音色缓存...")
                await release_readonly_tx(db)
                ref_b, ref_ext, rec_url, chosen_ref_u = await _load_first_vc_ref_bytes(ref_cands)
                if chosen_ref_u == connected_ref_audio and connected_ref_audio != own_mismatched_clone_ref_url:
                    migrated_own_clone = False
                is_video_ref_vc = ref_ext in (".mp4", ".mov", ".mkv", ".webm")
                enrolled_vc, hit_vc = await resolve_or_enroll_voice_clone(
                    db=db,
                    before_enroll=dispatch.before_enroll,
                    requester_user_id=owner_user_id,
                    models=models,
                    provider_name="dashscope",
                    target_model=model_id,
                    raw_audio_bytes=ref_b,
                    source_audio_ext=ref_ext,
                    name=upstream_title_vc or (node.title or "复刻音色"),
                    source_audio_url=None if is_video_ref_vc else rec_url,
                    canvas_id=canvas_id,
                    node_id=node_id,
                    storage=storage if is_video_ref_vc else None,
                    persist_clean_wav_category=(f"canvas/{canvas_id}/voice_clones" if is_video_ref_vc else None),
                )
                voice_id_val = enrolled_vc.vendor_voice_id.strip()
                resolved_voice_clone_id = enrolled_vc.id
                resolved_vc_row = enrolled_vc
                resolved_vc_source_url = (enrolled_vc.source_audio_url or "").strip()
                resolved_vc_model_spec = f"{enrolled_vc.provider}:{enrolled_vc.target_model}"
                voice_clone_cache_hit = hit_vc
            elif not voice_id_val:
                raise ValueError(
                    "使用阿里云百炼声音复刻模型需要选择已复刻的「我的音色」，或连接 1 段 3~20 秒清晰人声参考音频节点"
                )
    elif is_vc_icl2:
        eff_icl_speaker = (
            explicit_icl_spk
            or (owned_clone.vendor_voice_id.strip() if owned_clone is not None else "")
            or (settings.volcengine_icl_speaker_id or "").strip()
        )
        # Priority (a): owned clone & no new connected ref audio -> direct reuse
        if owned_clone is not None and not connected_ref_audio:
            voice_id_val = owned_clone.vendor_voice_id.strip()
            resolved_voice_clone_id = owned_clone.id
            resolved_vc_row = owned_clone
            resolved_vc_source_url = (owned_clone.source_audio_url or "").strip()
            resolved_vc_model_spec = f"{owned_clone.provider}:{owned_clone.target_model}"
            voice_clone_cache_hit = True
        else:
            icl_ref_cands = [
                u
                for u in dict.fromkeys(
                    [
                        connected_ref_audio,
                        fallback_ref_audio if owned_clone is None else "",
                    ]
                )
                if u
            ]
            if icl_ref_cands:
                if not owner_user_id:
                    raise ValueError("火山 ICL 2.0 声音复刻需要有效的用户身份")
                await dispatch.progress(20, "正在校验参考音频并检查火山 ICL 2.0 槽位缓存...")
                await release_readonly_tx(db)
                ref_b, ref_ext, rec_url, chosen_ref_u = await _load_first_vc_ref_bytes(icl_ref_cands)
                if chosen_ref_u == connected_ref_audio and connected_ref_audio != own_mismatched_clone_ref_url:
                    migrated_own_clone = False
                is_video_ref_vc = ref_ext in (".mp4", ".mov", ".mkv", ".webm")
                try:
                    enrolled_vc, hit_vc = await resolve_or_enroll_voice_clone(
                        db=db,
                        before_enroll=dispatch.before_enroll,
                        requester_user_id=owner_user_id,
                        models=models,
                        provider_name="volcengine",
                        target_model=SEED_ICL_2_0_MODEL_ID,
                        raw_audio_bytes=ref_b,
                        source_audio_ext=ref_ext,
                        name=upstream_title_vc or (node.title or "ICL 2.0 音色"),
                        source_audio_url=None if is_video_ref_vc else rec_url,
                        speaker_id=eff_icl_speaker,
                        require_overwrite_confirm=True,
                        confirm_overwrite=confirm_overwrite_flag,
                        canvas_id=canvas_id,
                        node_id=node_id,
                        storage=storage if is_video_ref_vc else None,
                        persist_clean_wav_category=(f"canvas/{canvas_id}/voice_clones" if is_video_ref_vc else None),
                    )
                except VoiceCloneOverwriteConfirmRequiredError as ow_exc:
                    existing_part = f"（当前音色「{ow_exc.existing_name}」）" if ow_exc.existing_name else ""
                    raise ValueError(
                        f"火山 ICL 2.0 音色槽位 `{ow_exc.speaker_id}`{existing_part} 已训练过"
                        f"（已用 {ow_exc.train_count}/{ow_exc.max_train_count} 次，"
                        f"剩余 {ow_exc.remaining_train_count} 次覆写额度）。"
                        "使用新参考音频将覆写该槽位原音色并消耗 1 次训练额度，"
                        "请在节点参数或审批确认中勾选「确认覆写槽位」（`confirm_overwrite=true`）后重试，"
                        "或切换至其他空闲 `S_...` 槽位。"
                    ) from ow_exc
                voice_id_val = enrolled_vc.vendor_voice_id.strip()
                resolved_voice_clone_id = enrolled_vc.id
                resolved_vc_row = enrolled_vc
                resolved_vc_source_url = (enrolled_vc.source_audio_url or "").strip()
                resolved_vc_model_spec = f"{enrolled_vc.provider}:{enrolled_vc.target_model}"
                voice_clone_cache_hit = hit_vc
            elif eff_icl_speaker:
                # Mode A: explicit S_... speaker ID with no new ref audio -> direct synthesis
                voice_id_val = eff_icl_speaker
            else:
                raise ValueError(
                    "使用火山语音 ICL 2.0 需要指定已开通的音色槽位 ID（`S_...`），"
                    "或在「个人设置 → 模型服务」中配置默认 ICL Speaker ID"
                )

    voice = None
    if resolved_voice_clone_id:
        voice = VoiceResolution(
            clone_id=resolved_voice_clone_id,
            row=resolved_vc_row,
            source_url=resolved_vc_source_url,
            model_spec=resolved_vc_model_spec,
            upstream_url=upstream_raw_audio_url,
            explicit_url=explicit_raw_audio_url,
            param_url=param_ref_audio_url,
            upstream_title=upstream_title_vc,
            migrated=migrated_own_clone,
            mismatched=mismatched_own_ds_voice,
            dashscope=is_vc_dashscope,
            from_card=bool(card_voice_clone_id),
            connected=bool(connected_ref_audio),
        )

    return voice_id_val, voice, voice_clone_cache_hit


async def _convert_audio(
    io: GenerationIO,
    inputs: GenerationInput,
    plan: _AudioPlan,
    res: MediaGenerationResult,
    aud_audit: AuditHandle,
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

    audio_fmt = plan.request.audio_format
    audio_task_type = plan.request.audio_task_type or "generate"
    dubbing_cfg = plan.request.dubbing_config
    tts_text = plan.request.text
    purpose_val = plan.purpose
    is_voice_purpose = plan.is_voice_purpose
    is_verbatim_voice_tts = plan.is_verbatim_voice_tts
    resolved_voice_clone_id = plan.voice.clone_id if plan.voice else None
    voice_clone_cache_hit = plan.voice_clone_cache_hit
    extra_audio_stem_entries: list[dict[str, Any]] = []
    dubbed_video_entry: dict[str, Any] | None = None
    dubbed_video_title_suffix: str = ""
    raw_audio_subtitle_srt: str | None = None
    res_meta = dict(res.metadata or {})
    aud_usage = res_meta.get("usage") if isinstance(res_meta.get("usage"), dict) else None
    aud_vtid = getattr(res, "vendor_task_id", None) or res_meta.get("vendor_task_id") or res_meta.get("id")
    aud_req_id = getattr(res, "vendor_request_id", None) or res_meta.get("request_id") or res_meta.get("log_id")
    raw_audio_subtitle = res_meta.get("subtitle")
    srt_tgt = str(res_meta.get("subtitle_srt") or "").strip()
    srt_src = str(res_meta.get("subtitle_source_srt") or "").strip()
    if srt_tgt and srt_src:
        raw_audio_subtitle_srt = f"# 翻配双语字幕 (SRT)\n\n## 目标语言字幕\n\n{srt_tgt}\n\n## 源语言字幕\n\n{srt_src}\n"
    elif srt_tgt:
        raw_audio_subtitle_srt = f"# 音频字幕 (SRT 时间轴)\n\n{srt_tgt}\n"
    elif srt_src:
        raw_audio_subtitle_srt = f"# 音频源语言字幕 (SRT 时间轴)\n\n{srt_src}\n"
    vendor_audio_duration = res_meta.get("duration")
    aud_media_count = 1 + len(list(getattr(res, "extra_media_urls", None) or []))
    vendor_dur_for_audit: float | None = None
    for raw_ad_pre in (
        res_meta.get("duration"),
        res_meta.get("original_duration"),
    ):
        if raw_ad_pre is not None and not isinstance(raw_ad_pre, bool):
            try:
                afv_pre = float(raw_ad_pre)
                if math.isfinite(afv_pre) and afv_pre > 0:
                    vendor_dur_for_audit = round(afv_pre / 1000.0, 2) if afv_pre > 3600.0 else round(afv_pre, 2)
                    break
            except (TypeError, ValueError):
                pass
    aud_dur_for_audit: float | None = vendor_dur_for_audit
    eff_aud_usage: dict[str, Any] | None = aud_usage
    if not eff_aud_usage and vendor_dur_for_audit is not None and vendor_dur_for_audit > 0:
        eff_aud_usage = {"duration": vendor_dur_for_audit}
    try:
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
        )
        vendor_transcript = str(res_meta.get("transcript") or "").strip()
        if is_voice_purpose:
            result_entry["transcript"] = vendor_transcript or (tts_text if is_verbatim_voice_tts else prompt)
        result_entry["purpose"] = purpose_val
        result_entry["watermark"] = watermark
        result_entry["model_id"] = res.model_id or model_id
        if resolved_voice_clone_id:
            result_entry["voice_clone_id"] = resolved_voice_clone_id
        if voice_clone_cache_hit is not None:
            result_entry["voice_clone_cache_hit"] = voice_clone_cache_hit
        if srt_tgt:
            srt_tgt_stored, srt_tgt_url = await _maybe_offload_large_srt(
                srt_tgt,
                storage=storage,
                canvas_id=node.canvas_id,
                node_id=node.id,
                suffix="subtitle",
            )
            result_entry["subtitle_srt"] = srt_tgt_stored
            if srt_tgt_url:
                result_entry["subtitle_srt_url"] = srt_tgt_url
        if srt_src:
            srt_src_stored, srt_src_url = await _maybe_offload_large_srt(
                srt_src,
                storage=storage,
                canvas_id=node.canvas_id,
                node_id=node.id,
                suffix="source_subtitle",
            )
            result_entry["subtitle_source_srt"] = srt_src_stored
            if srt_src_url:
                result_entry["subtitle_source_srt_url"] = srt_src_url
        compact_sub = _compact_audio_subtitle_payload(raw_audio_subtitle)
        if compact_sub:
            result_entry["subtitle"] = compact_sub
        if res_meta.get("track_type"):
            result_entry["track_type"] = res_meta["track_type"]
        if res_meta.get("track_description"):
            result_entry["track_description"] = res_meta["track_description"]
        main_aud_preauth = {str(result_entry["object_key"])} if result_entry.get("object_key") else None
        await release_readonly_tx(db)
        aud_dur_sec, aud_dur_source = await _resolve_audio_duration_with_source(
            vendor_audio_duration,
            audio_bytes=res.media_bytes,
            audio_url=result_entry.get("url") or res.media_url,
            mime_type=res.mime_type or f"audio/{audio_fmt}",
            prompt=tts_text if is_verbatim_voice_tts else prompt,
            db=None if main_aud_preauth else db,
            node=node,
            storage=storage,
            owner_user_id=owner_user_id,
            preauthorized_keys=main_aud_preauth,
        )
        raw_audio_duration = aud_dur_sec
        result_entry["duration"] = aud_dur_sec
        if (
            aud_dur_for_audit is None
            and aud_dur_source in ("vendor", "probed")
            and aud_dur_sec is not None
            and not isinstance(aud_dur_sec, bool)
        ):
            try:
                afv_res = float(aud_dur_sec)
                if math.isfinite(afv_res) and afv_res > 0:
                    aud_dur_for_audit = round(afv_res / 1000.0, 2) if afv_res > 3600.0 else round(afv_res, 2)
            except (TypeError, ValueError):
                pass

        # Mirror extra separated audio stems (#2..#6) from Seed Audio 1.5
        await release_readonly_tx(db)
        stem_purpose_map = {
            "speaker": "voice",
            "bgm": "music",
            "sfx": "sfx",
        }
        partial_stem_errors: list[str] = []
        for stem_idx_raw, stem_item in enumerate(list(res_meta.get("extra_audios") or [])[:5], start=2):
            if not isinstance(stem_item, dict):
                continue
            s_url = str(stem_item.get("url") or "").strip()
            if not s_url:
                continue
            try:
                s_entry = await io.persist(
                    db,
                    node,
                    storage,
                    s_url,
                    None,
                    res.mime_type,
                    owner_user_id=owner_user_id,
                    prompt=prompt,
                    pending_assets=pending_assets,
                )
                s_track_type = str(stem_item.get("type") or "").strip()
                s_entry["purpose"] = stem_purpose_map.get(s_track_type.lower(), "voice")
                s_entry["audio_task_type"] = "generate"
                s_entry["model_id"] = res.model_id or model_id
                s_entry["watermark"] = watermark
                s_entry["track_type"] = s_track_type
                s_entry["track_description"] = str(stem_item.get("description") or "").strip()

                stem_dur = aud_dur_sec
                s_persisted_url = str(s_entry.get("url") or "").strip()
                if s_persisted_url and (
                    s_persisted_url.startswith("data:")
                    or _is_local_storage_backed(s_entry, s_persisted_url, storage)
                    or is_internal_storage_url(s_persisted_url, storage=storage)
                    or bool(s_entry.get("object_key"))
                ):
                    s_preauth = {str(s_entry["object_key"])} if s_entry.get("object_key") else None
                    stem_bytes = await _load_media_bytes_for_processing(
                        s_persisted_url,
                        db=None if s_preauth else db,
                        node=node,
                        storage=storage,
                        requester_user_id=owner_user_id,
                        preauthorized_keys=s_preauth,
                    )
                    if stem_bytes:
                        stem_dur = await _resolve_audio_duration_seconds(
                            None,
                            audio_bytes=stem_bytes,
                            audio_url=None,
                            mime_type=str(s_entry.get("mime_type") or res.mime_type or f"audio/{audio_fmt}"),
                            prompt="",
                            db=None,
                            node=node,
                            storage=storage,
                            owner_user_id=owner_user_id,
                            fallback_duration=aud_dur_sec,
                        )
                s_entry["duration"] = stem_dur
                extra_audio_stem_entries.append(s_entry)
            except Exception as stem_exc:
                logger.warning(
                    "Failed to mirror Seed Audio 1.5 extra stem #%d for node %s: %s",
                    stem_idx_raw,
                    node_id,
                    stem_exc,
                )
                partial_stem_errors.append(f"分轨 #{stem_idx_raw} 转存失败: {stem_exc}")
        if partial_stem_errors:
            result_entry["partial_stem_errors"] = partial_stem_errors

        # Mirror dubbed / re-voiced output video from Seed Audio 1.5 (dubbing / TV2A / TAV2A)
        out_dub_vid_url = str(res_meta.get("video_url") or "").strip()
        if out_dub_vid_url:
            try:
                clean_vid_path = out_dub_vid_url.split("?", 1)[0].strip().lower()
                dub_vid_mime = "video/quicktime" if clean_vid_path.endswith(".mov") else "video/mp4"
                dub_vid_prompt = prompt or f"翻配视频 ({(dubbing_cfg or {}).get('target_language', '')})"
                dubbed_video_entry = await io.persist(
                    db,
                    node,
                    storage,
                    out_dub_vid_url,
                    None,
                    dub_vid_mime,
                    owner_user_id=owner_user_id,
                    prompt=dub_vid_prompt,
                    media_type_override="video",
                    max_mirror_bytes=512 * 1024 * 1024,
                    pending_assets=pending_assets,
                )
                await _maybe_extract_video_poster(
                    dubbed_video_entry,
                    storage=storage,
                    canvas_id=node.canvas_id,
                    node_id=node.id,
                    pending_assets=pending_assets,
                )
                dubbed_video_entry["model_id"] = res.model_id or model_id
                dubbed_video_entry["duration"] = aud_dur_sec
                dubbed_video_entry["watermark"] = watermark
                if audio_task_type == "dubbing" and dubbing_cfg:
                    dubbed_video_title_suffix = f"翻配视频 ({dubbing_cfg.get('target_language', 'en')})"
                else:
                    dubbed_video_title_suffix = "配音视频"
            except Exception as vid_exc:
                logger.warning(
                    "Failed to mirror Seed Audio 1.5 dubbed video for node %s: %s",
                    node_id,
                    vid_exc,
                )
                dubbed_video_entry = None
                result_entry["dubbed_video_error"] = f"翻配/配音视频转存失败: {vid_exc}"
        await aud_audit.finish(
            status="success",
            usage=eff_aud_usage,
            vendor_task_id=str(aud_vtid) if aud_vtid else None,
            vendor_request_id=str(aud_req_id) if aud_req_id else None,
            media_count=aud_media_count,
            duration_sec=aud_dur_for_audit,
            output_summary=result_entry.get("url") or (prompt or purpose_val)[:120],
            output_payload={
                "url": result_entry.get("url"),
                "duration": aud_dur_sec,
                "extra_stems": len(extra_audio_stem_entries),
                "dubbed_video_url": (dubbed_video_entry.get("url") if dubbed_video_entry is not None else None),
            },
        )
    except BaseException as post_exc:
        is_cancel = isinstance(post_exc, (ExecutionCancelledError, asyncio.CancelledError))
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await aud_audit.finish(
                status="cancelled" if is_cancel else "failed",
                usage=eff_aud_usage,
                vendor_task_id=str(aud_vtid) if aud_vtid else None,
                vendor_request_id=str(aud_req_id) if aud_req_id else None,
                media_count=aud_media_count,
                duration_sec=aud_dur_for_audit,
                error=post_exc,
            )
        raise
    summary = f"音频 v{next_ver}: {(prompt or purpose_val)[:80]}"

    return Candidate(
        entry=result_entry,
        summary=summary,
        provider_name=getattr(plan.provider, "provider_name", None),
        pending_assets=pending_assets,
        audio=AudioOutput(
            duration=raw_audio_duration,
            subtitle=raw_audio_subtitle,
            srt=raw_audio_subtitle_srt,
            suppress_fallback=plan.suppress_fallback,
            purpose=plan.config_purpose,
            voice=plan.voice,
            stems=extra_audio_stem_entries,
            dubbed_video=dubbed_video_entry,
            title_suffix=dubbed_video_title_suffix,
        ),
    )
