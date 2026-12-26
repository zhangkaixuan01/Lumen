"""Select generation defaults using explicit intent, capabilities and the requested tier."""

from __future__ import annotations

import re
from typing import Any

from app.agents.model_hints import (
    _ANCHOR_ASSET_KEYWORDS,
    _CANDIDATE_EXPLORATION_KEYWORDS,
    _EXPLICIT_BARE_AUDIO_1_0_RE,
    _IMAGE_CUSTOM_SIZE_RE,
    _NEGATED_AUDIO_1_0_RE,
    _NEGATED_AUDIO_1_5_RE,
    _NEGATED_ECONOMY_RE,
    _NEGATED_HAPPYWAN_RE,
    _NEGATED_SPOKEN_DIALOGUE_RE,
    _NEGATED_VOICE_CLONE_MODEL_RE,
    _PURE_MUSIC_SFX_NODE_KEYWORDS,
    _QUOTED_DIALOGUE_RE,
    _SEEDREAM_5_0_MAX_PIXELS,
    _SPOKEN_DIALOGUE_CUES,
    _USER_ECONOMY_KEYWORDS,
    _USER_QUALITY_KEYWORDS,
    _VIDEO_AUDIO_SYNC_KEYWORDS,
    _extract_audio_duration_hint_sec,
    _extract_duration_int,
    _extract_latest_turn_text,
)
from app.agents.model_policy import can_downgrade_image_model, can_downgrade_video_model
from app.core.canvas_values import _as_str_list, _safe_int
from app.core.model_catalog import (
    AUTO_FLAGSHIP_VIDEO_MODEL,
    DEFAULT_NODE_MODELS,
    ECONOMY_NODE_MODELS,
    QUALITY_NODE_MODELS,
    get_voice_preset_provider,
    normalize_media_tier,
    normalize_node_model_spec,
)
from app.core.model_params import is_enabled_param as _coerce_param_bool

_POSTER_TYPOGRAPHY_CUES: tuple[str, ...] = (
    "海报",
    "排版",
    "文字",
    "字体",
    "标题",
    "封面",
    "名片",
    "宣传单",
    "信息图",
    "菜单",
    "标语",
    "banner",
    "poster",
    "typography",
    "infographic",
    "logo",
)
_VOCAL_SONG_LYRICS_CUES: tuple[str, ...] = (
    "歌词",
    "[verse",
    "[chorus",
    "[主歌",
    "[副歌",
    "演唱",
    "人声歌曲",
    "唱一首",
    "主题曲",
    "片尾曲",
    "插曲",
)


def resolve_smart_default_node_model(
    modality: str,
    *,
    media_tier: str | None = "auto",
    user_text: str = "",
    title: str = "",
    prompt: str = "",
    params: dict[str, Any] | None = None,
    batch_modality_count: int = 1,
    batch_has_video: bool = False,
    has_inpaint_mask: bool = False,
    upstream_image_ref_count: int = 0,
    upstream_video_ref_count: int = 0,
    upstream_audio_ref_count: int = 0,
    has_multimodal_video_ref: bool = False,
    has_explicit_characters: bool = False,
    is_refining_existing_output: bool = False,
    remaining_budget_cny: float | None = None,
    dashscope_enabled: bool | None = None,
    dashscope_audio_enabled: bool | None = None,
    dashscope_key_enabled: bool = False,
    ark_enabled: bool | None = None,
    speech_enabled: bool | None = None,
    volcengine_icl_enabled: bool | None = None,
    minimax_enabled: bool = False,
    kling_enabled: bool = False,
    deepseek_enabled: bool | None = None,
) -> str:
    """Resolve the optimal default `<provider>:<model_id>` when a node has no user-pinned model."""
    from app.core.pricing import estimate_generation_cost_cny

    mod = str(modality or "").strip().lower()
    p = dict(params) if isinstance(params, dict) else {}
    u_low = _extract_latest_turn_text(user_text).lower()
    tier = normalize_media_tier(media_tier)
    eff_ds_key = bool(dashscope_key_enabled or dashscope_audio_enabled or dashscope_enabled)

    if mod == "text":
        if any(k in u_low for k in ("doubao-seed-evolving", "seed-evolving", "seed evolving")):
            return "volcengine:doubao-seed-evolving"
        if any(k in u_low for k in ("qwen3.8", "qwen 3.8", "omni-flash", "qwen-omni")):
            return "dashscope:qwen3.8-omni-flash"
        if any(k in u_low for k in ("minimax-m4", "minimax m4")):
            return "minimax:MiniMax-M4"
        if deepseek_enabled is False:
            if ark_enabled:
                return "volcengine:doubao-seed-2-1-pro-260915"
            if eff_ds_key:
                return "dashscope:qwen3.8-omni-flash"
            if minimax_enabled:
                return "minimax:MiniMax-M4"
        return DEFAULT_NODE_MODELS["text"]

    if mod == "audio":
        raw_purpose = str(p.get("purpose") or "").strip().lower()
        raw_task_a = str(p.get("audio_task_type") or "").strip().lower()
        purpose_a = raw_task_a or raw_purpose
        u_aud_10 = _NEGATED_AUDIO_1_0_RE.sub("", u_low)
        u_aud_15 = _NEGATED_AUDIO_1_5_RE.sub("", u_low)
        u_vc_clean = _NEGATED_VOICE_CLONE_MODEL_RE.sub("", u_low)

        ref_img_items = list(
            dict.fromkeys(
                [
                    *_as_str_list(p.get("reference_images")),
                    *_as_str_list(p.get("reference_image_url")),
                    *_as_str_list(p.get("image_url")),
                ]
            )
        )
        eff_img_ref_cnt = max(int(upstream_image_ref_count or 0), len(ref_img_items))

        ref_vid_items = list(
            dict.fromkeys(
                [
                    *_as_str_list(p.get("reference_videos")),
                    *_as_str_list(p.get("reference_video_url")),
                ]
            )
        )
        eff_vid_ref_cnt = max(int(upstream_video_ref_count or 0), len(ref_vid_items))

        ref_aud_items = list(
            dict.fromkeys(
                [
                    *_as_str_list(p.get("reference_audios")),
                    *_as_str_list(p.get("reference_audio_url")),
                    *_as_str_list(p.get("reference_audio_urls")),
                ]
            )
        )
        if ref_aud_items:
            param_aud_cnt = len(ref_aud_items)
        elif str(p.get("voice_reference_audio_url") or "").strip():
            param_aud_cnt = 1
        else:
            param_aud_cnt = 0
        eff_aud_ref_cnt = max(int(upstream_audio_ref_count or 0), param_aud_cnt)

        uri_candidates = [
            *(
                str(p.get(k) or "").strip()
                for k in (
                    "voice_id",
                    "speaker_id",
                    "voice_type",
                    "speaker",
                    "voice",
                    "voice_reference_audio_url",
                )
            ),
            *ref_aud_items,
        ]
        has_1_5_exclusive_uri = any(u.lower().startswith(("speaker://", "file://")) for u in uri_candidates if u)
        dub_cfg = p.get("dubbing_config")
        has_non_empty_dub_cfg = (
            (isinstance(dub_cfg, dict) and len(dub_cfg) > 0)
            or (isinstance(dub_cfg, str) and bool(dub_cfg.strip()))
            or (bool(dub_cfg) and not isinstance(dub_cfg, (dict, str)))
        )
        has_explicit_voice_purpose = purpose_a in (
            "voice",
            "tts",
            "speech",
            "narration",
            "dialogue",
        ) or raw_purpose in ("voice", "tts", "speech", "narration", "dialogue")

        node_requires_1_5 = (
            purpose_a in ("separate", "split", "stem", "stems", "dubbing", "dub", "translate_dub")
            or raw_purpose in ("separate", "split", "stem", "stems", "dubbing", "dub", "translate_dub")
            or has_multimodal_video_ref
            or eff_vid_ref_cnt > 0
            or eff_aud_ref_cnt > 3
            or has_1_5_exclusive_uri
            or (eff_img_ref_cnt > 0 and has_explicit_voice_purpose)
            or (has_non_empty_dub_cfg and raw_task_a != "generate")
        )
        if node_requires_1_5:
            return "volcengine:doubao-seed-audio-1-5-261128"

        has_quoted_dialogue = bool(_QUOTED_DIALOGUE_RE.search(prompt or ""))
        has_audio_ref = bool(
            ref_aud_items
            or p.get("reference_audio_url")
            or p.get("reference_audio_urls")
            or p.get("reference_audios")
            or str(p.get("voice_reference_audio_url") or "").strip()
            or str(p.get("voice_clone_id") or "").strip()
            or str(p.get("voice_id") or "").strip()
            or str(p.get("speaker_id") or "").strip()
            or str(p.get("voice_type") or "").strip()
            or str(p.get("speaker") or "").strip()
            or eff_aud_ref_cnt > 0
        )
        node_tp_low = f"{title or ''} {prompt or ''}".strip().lower()
        node_tp_dialogue_clean = _NEGATED_SPOKEN_DIALOGUE_RE.sub("", node_tp_low)
        has_lyrics_param = bool(str(p.get("lyrics") or "").strip())
        is_explicit_instrumental = _coerce_param_bool(p.get("is_instrumental"))
        has_vocal_song_cue = has_lyrics_param or (
            not is_explicit_instrumental
            and any(k in node_tp_low or k in u_low for k in _VOCAL_SONG_LYRICS_CUES)
            and not any(nk in node_tp_low for nk in ("纯音乐", "无人声", "无歌词", "纯伴奏", "instrumental"))
        )
        is_pure_bgm_or_sfx_node = raw_purpose in ("music", "bgm", "sfx", "sound_effect") or (
            purpose_a in ("", "generate")
            and not has_audio_ref
            and not has_quoted_dialogue
            and bool(node_tp_low)
            and any(k in node_tp_low for k in _PURE_MUSIC_SFX_NODE_KEYWORDS)
            and not any(k in node_tp_dialogue_clean for k in _SPOKEN_DIALOGUE_CUES)
        )

        node_dur_hint = _extract_audio_duration_hint_sec(p, f"{title or ''} {prompt or ''}")
        dur_hint_a = node_dur_hint if node_dur_hint > 0 else _extract_audio_duration_hint_sec(p, u_low)
        if dur_hint_a > 120.0:
            if (
                ark_enabled is False
                and minimax_enabled
                and raw_purpose not in ("sfx", "sound_effect")
                and (
                    raw_purpose in ("music", "bgm") or has_lyrics_param or has_vocal_song_cue or is_pure_bgm_or_sfx_node
                )
            ):
                return "minimax:music-3.0"
            return "volcengine:doubao-seed-audio-1-5-261128"

        explicit_1_0 = any(
            k in u_aud_10
            for k in (
                "seed-audio-1.0",
                "seed-audio-1-0",
                "seedaudio1.0",
                "seed audio 1.0",
                "音频1.0",
                "音频 1.0",
                "audio 1.0",
                "audio-1.0",
            )
        ) or bool(_EXPLICIT_BARE_AUDIO_1_0_RE.search(u_aud_10))
        explicit_1_5 = any(
            k in u_aud_15
            for k in (
                "seed-audio-1.5",
                "seed-audio-1-5",
                "seedaudio1.5",
                "seed audio 1.5",
                "音频1.5",
                "音频 1.5",
                "doubao-seed-audio-1-5",
                "doubao-seed-audio-1.5",
                "1-5-261128",
            )
        )

        if any(k in u_low for k in ("music-3.0", "music 3.0", "minimax music", "海螺音乐")):
            return "minimax:music-3.0"
        if any(k in u_low for k in ("speech-2.8-turbo", "speech 2.8 turbo")):
            return "minimax:speech-2.8-turbo"
        if any(k in u_low for k in ("speech-2.8", "speech 2.8", "minimax配音", "minimax tts")):
            return "minimax:speech-2.8-turbo" if tier == "economy" else "minimax:speech-2.8-hd"

        raw_vid_preset = str(p.get("voice_id") or "").strip()
        if get_voice_preset_provider(raw_vid_preset) == "minimax" and (
            minimax_enabled or (ark_enabled is not True and speech_enabled is not True)
        ):
            return "minimax:speech-2.8-turbo" if tier == "economy" else "minimax:speech-2.8-hd"

        if (
            minimax_enabled
            and ark_enabled is False
            and speech_enabled is False
            and (raw_purpose in ("music", "bgm") or has_lyrics_param)
            and has_vocal_song_cue
            and eff_img_ref_cnt == 0
            and eff_vid_ref_cnt == 0
            and eff_aud_ref_cnt == 0
            and not explicit_1_0
            and not explicit_1_5
        ):
            return "minimax:music-3.0"

        # When Speech Key is available (or unspecified) and user didn't pick 1.5, keep <=120s pure
        # BGM/SFX nodes on Seed Audio 1.0 for lower cost (or 1.5 when Ark-only without Speech Key).
        if is_pure_bgm_or_sfx_node and not (
            raw_purpose in ("music", "bgm", "sfx", "sound_effect") and has_quoted_dialogue
        ):
            if ark_enabled is False and speech_enabled is False:
                if minimax_enabled and raw_purpose not in ("sfx", "sound_effect"):
                    return "minimax:music-3.0"
            if (explicit_1_5 and not explicit_1_0) or (
                ark_enabled is True and speech_enabled is False and not explicit_1_0
            ):
                return "volcengine:doubao-seed-audio-1-5-261128"
            return "volcengine:seed-audio-1.0"

        raw_vid_tok = str(p.get("voice_id") or "").strip()
        raw_spk_tok = str(p.get("speaker_id") or "").strip()
        s_slot_prefixed = str(p.get("speaker_id") or p.get("voice_id") or "").strip().startswith(
            "S_"
        ) or raw_vid_tok.startswith("S_")
        has_vc_binding = bool(
            str(p.get("voice_clone_id") or "").strip()
            or str(p.get("voice_id") or p.get("speaker_id") or "")
            .strip()
            .startswith(("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-", "S_"))
            or raw_spk_tok.startswith(("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-", "S_"))
        )

        _sep_dub_strict_kws = (
            "音频分轨",
            "人声分离",
            "分轨",
            "拆轨",
            "分离人声",
            "提取伴奏",
            "视频翻配",
            "多语种翻配",
            "翻配",
            "转英文配音",
            "视频翻译配音",
        )
        _has_turn_vc_kw = "cosyvoice" in u_vc_clean or any(
            k in u_vc_clean
            for k in (
                "qwen3-tts",
                "qwen-tts",
                "qwen3_tts",
                "qwen_tts",
                "qwen-vc",
                "seed-icl",
                "seed_icl",
                "icl 2.0",
                "icl-2.0",
                "icl2.0",
            )
        )
        if (
            purpose_a in ("", "generate")
            and raw_purpose in ("", "generate")
            and not has_explicit_voice_purpose
            and not has_vc_binding
            and not explicit_1_0
        ):
            node_targets_sep_or_dub = bool(node_tp_low) and (
                any(k in node_tp_low for k in _sep_dub_strict_kws)
                or ("视频配音" in node_tp_low and not has_quoted_dialogue)
            )
            user_targets_sep_or_dub = (not node_tp_low or not has_quoted_dialogue) and (
                (any(k in u_low for k in _sep_dub_strict_kws) and not (bool(node_tp_low) and _has_turn_vc_kw))
                or ("视频配音" in u_low and not _has_turn_vc_kw and eff_aud_ref_cnt == 0)
            )
            if node_targets_sep_or_dub or user_targets_sep_or_dub:
                return "volcengine:doubao-seed-audio-1-5-261128"

        can_use_turn_vc_model = (
            (not is_pure_bgm_or_sfx_node) and eff_img_ref_cnt == 0 and eff_vid_ref_cnt == 0 and eff_aud_ref_cnt <= 1
        )
        if can_use_turn_vc_model:
            if "cosyvoice" in u_vc_clean:
                if "plus" in u_vc_clean:
                    return "dashscope:cosyvoice-v3-plus"
                return "dashscope:cosyvoice-v3-flash"

            if any(
                k in u_vc_clean
                for k in (
                    "qwen3-tts",
                    "qwen-tts",
                    "qwen3_tts",
                    "qwen_tts",
                    "qwen-vc",
                )
            ):
                return "dashscope:qwen3-tts-vc-realtime-2026-01-15"

            if any(
                k in u_vc_clean
                for k in (
                    "seed-icl",
                    "seed_icl",
                    "icl 2.0",
                    "icl-2.0",
                    "icl2.0",
                )
            ):
                return "volcengine:seed-icl-2.0"

        if explicit_1_0:
            return "volcengine:seed-audio-1.0"

        if explicit_1_5:
            return "volcengine:doubao-seed-audio-1-5-261128"

        is_single_ref_voice_clone = (
            (not is_pure_bgm_or_sfx_node)
            and purpose_a in ("", "generate", "voice", "tts", "speech", "narration", "dialogue")
            and eff_img_ref_cnt == 0
            and eff_vid_ref_cnt == 0
            and not has_multimodal_video_ref
            and ((eff_aud_ref_cnt == 1) or (eff_aud_ref_cnt == 0 and has_vc_binding))
        )
        if is_single_ref_voice_clone:
            negated_bailian = bool(_NEGATED_HAPPYWAN_RE.search(u_low)) or any(
                k in u_low
                for k in (
                    "不要cosyvoice",
                    "不用cosyvoice",
                    "别用cosyvoice",
                    "不要百炼",
                    "不用百炼",
                    "别用百炼",
                )
            )
            if eff_ds_key and not negated_bailian and not s_slot_prefixed:
                return "dashscope:cosyvoice-v3-flash"
            if volcengine_icl_enabled is True and (s_slot_prefixed or (not eff_ds_key) or negated_bailian):
                return "volcengine:seed-icl-2.0"

        if ark_enabled is False and speech_enabled is False:
            if minimax_enabled:
                if raw_purpose in ("music", "bgm") or has_lyrics_param:
                    return "minimax:music-3.0"
                return "minimax:speech-2.8-turbo" if tier == "economy" else "minimax:speech-2.8-hd"
            if eff_ds_key and (eff_aud_ref_cnt >= 1 or has_vc_binding):
                return "dashscope:cosyvoice-v3-flash"
            if not deepseek_enabled and bool(dashscope_audio_enabled or dashscope_key_enabled):
                return "dashscope:cosyvoice-v3-flash"

        if ark_enabled is True and speech_enabled is False:
            return "volcengine:doubao-seed-audio-1-5-261128"

        return DEFAULT_NODE_MODELS["audio"]

    if mod not in ("image", "video"):
        return DEFAULT_NODE_MODELS.get(mod, DEFAULT_NODE_MODELS["image"])

    # Parse intent strictly against the latest user turn (never stale concatenated history!)
    u_clean = _NEGATED_ECONOMY_RE.sub("", u_low)
    u_hw_clean = _NEGATED_HAPPYWAN_RE.sub("", u_low)
    tp_low = f"{title or ''} {prompt or ''}".strip().lower()
    tp_clean = _NEGATED_ECONOMY_RE.sub("", tp_low)

    # Capability hard-requirement: layer decomposition requires Seedream 5.5
    if mod == "image" and bool(p.get("layer_decomposition")):
        return QUALITY_NODE_MODELS["image"]
    img_check_params = {**p, "prompt": prompt or str(p.get("prompt") or "")}
    if mod == "image":
        if any(k in u_hw_clean for k in ("qwen-image", "qwenimage", "千问生图")):
            return "dashscope:qwen-image-3.0-pro"
        if any(k in u_hw_clean for k in ("wan2.7", "wan 2.7", "wan-2.7", "万相2.7", "万相生图")):
            return "dashscope:wan2.7-image-pro"
        opt_prompt_cfg = p.get("optimize_prompt_options")
        opt_mode_val = (
            str(opt_prompt_cfg.get("mode") or "").strip().lower()
            if isinstance(opt_prompt_cfg, dict)
            else str(p.get("optimize_prompt_mode") or "").strip().lower()
        )
        if ark_enabled is not False and opt_mode_val == "fast":
            ok_50_pro, _ = can_downgrade_image_model(
                "volcengine:doubao-seedream-5-0-pro",
                ref_image_count=upstream_image_ref_count,
                params=img_check_params,
            )
            if ok_50_pro:
                return "volcengine:doubao-seedream-5-0-pro"
        if ark_enabled is False and eff_ds_key:
            p_img_refs = list(
                dict.fromkeys(
                    [
                        *_as_str_list(p.get("reference_images")),
                        *_as_str_list(p.get("reference_image_url")),
                        *_as_str_list(p.get("image_url")),
                    ]
                )
            )
            eff_ds_img_cnt = max(int(upstream_image_ref_count or 0), len(p_img_refs))
            ds_size_up = str(p.get("size") or p.get("resolution") or "2K").strip().upper()
            ds_seq_opt = p.get("sequential_image_generation_options")
            ds_seq_cnt = (
                _safe_int(ds_seq_opt.get("max_images"), 1)
                if isinstance(ds_seq_opt, dict)
                else _safe_int(p.get("sequential_count"), 1)
            )
            is_ds_4k = "4K" in ds_size_up or (
                bool(_IMAGE_CUSTOM_SIZE_RE.match(ds_size_up))
                and (
                    int(_IMAGE_CUSTOM_SIZE_RE.match(ds_size_up).group(1))  # type: ignore[union-attr]
                    * int(_IMAGE_CUSTOM_SIZE_RE.match(ds_size_up).group(2))  # type: ignore[union-attr]
                )
                > _SEEDREAM_5_0_MAX_PIXELS
            )
            if is_ds_4k or eff_ds_img_cnt > 3 or ds_seq_cnt > 1:
                return "dashscope:wan2.7-image-pro"
            if any(k in tp_low or k in u_low for k in _POSTER_TYPOGRAPHY_CUES) or tier == "quality":
                return "dashscope:qwen-image-3.0-pro"
            return "dashscope:wan2.7-image-pro"

    is_video_draft_task = mod == "video" and (
        _coerce_param_bool(p.get("is_draft") if "is_draft" in p else p.get("draft"))
        or bool(str(p.get("draft_task_id") or "").strip())
    )
    if mod == "video":
        dur_val = _extract_duration_int(p.get("duration"))
        vmode_for_route = str(p.get("omni_reference_task_type") or p.get("video_mode") or "").strip().lower()
        p_v_imgs = p.get("reference_images")
        p_v_vids = p.get("reference_videos")
        p_v_auds = p.get("reference_audios")
        has_ff_route = bool(str(p.get("first_frame_url") or p.get("first_frame") or "").strip())
        has_lf_route = bool(str(p.get("last_frame_url") or p.get("last_frame") or "").strip())
        eff_v_img_cnt = max(
            int(upstream_image_ref_count or 0),
            len(p_v_imgs) if isinstance(p_v_imgs, list) else (1 if has_ff_route else 0),
        )
        eff_v_vid_cnt = max(
            int(upstream_video_ref_count or 0),
            len(p_v_vids) if isinstance(p_v_vids, list) else 0,
        )
        eff_v_aud_cnt = max(
            int(upstream_audio_ref_count or 0),
            len(p_v_auds) if isinstance(p_v_auds, list) else 0,
        )

        if any(k in u_hw_clean for k in ("wan2.2-s2v", "wan-2.2-s2v", "wan 2.2", "数字人口型")) or (
            re.search(r"(?<![a-z0-9])s2v(?![a-z0-9])", u_hw_clean) is not None
        ):
            return "dashscope:wan2.2-s2v"
        if any(
            k in u_hw_clean
            for k in ("wan3.0-video-prime", "wan3.0-prime", "wan 3.0 prime", "万相3.0优速", "万相 3.0 优速")
        ):
            return "dashscope:wan3.0-video-prime"
        if any(k in u_hw_clean for k in ("wan3.0", "wan 3.0", "wan-3.0", "万相3.0", "万相 3.0")):
            return "dashscope:wan3.0-video"
        if any(
            k in u_hw_clean
            for k in (
                "happywan-prime",
                "happywan prime",
                "happy-wan-prime",
                "happywanprime",
                "happywan优速",
                "happywan 优速",
                "百炼优速",
            )
        ):
            return "dashscope:happywan-prime"
        if any(k in u_hw_clean for k in ("happywan", "happy-wan", "阿里云百炼", "百炼")):
            return "dashscope:happywan"
        if any(k in u_low for k in ("kling-4.5", "kling 4.5", "kling4.5", "可灵4.5", "可灵 4.5")):
            return "kling:kling-4.5-preview"
        if any(k in u_low for k in ("kling-v3-omni", "kling omni", "kling 3.0 omni", "可灵omni", "可灵 omni")):
            return "kling:kling-v3-omni"
        if any(k in u_low for k in ("kling", "可灵")):
            if eff_v_vid_cnt > 0 or eff_v_img_cnt > 2:
                return "kling:kling-v3-omni"
            return "kling:kling-v3"
        if any(k in u_low for k in ("minimax-h3", "minimax h3", "hailuo-h3", "海螺h3", "海螺 h3")):
            return "minimax:MiniMax-H3"
        if any(k in u_low for k in ("hailuo-2.3-fast", "hailuo 2.3 fast", "海螺fast")):
            return "minimax:MiniMax-Hailuo-2.3-Fast"
        if any(k in u_low for k in ("hailuo", "海螺", "minimax")):
            if (
                (tier == "quality" and "2.3" not in u_low and "2-3" not in u_low)
                or eff_v_vid_cnt > 0
                or eff_v_aud_cnt > 0
                or eff_v_img_cnt > 1
                or has_lf_route
                or dur_val > 10
            ):
                return "minimax:MiniMax-H3"
            if tier == "economy" and (eff_v_img_cnt >= 1 or has_ff_route):
                return "minimax:MiniMax-Hailuo-2.3-Fast"
            return "minimax:MiniMax-Hailuo-2.3"
        if any(k in u_low for k in ("seedance 2.6", "seedance-2.6", "seedance2.6", "doubao-seedance-2-6")):
            return "volcengine:doubao-seedance-2-6-261215"
        if any(k in u_low for k in ("seedance 2.5", "seedance-2.5", "seedance2.5", "doubao-seedance-2-5")):
            if "flash" not in u_low:
                return AUTO_FLAGSHIP_VIDEO_MODEL
        if any(k in u_low for k in ("seedance 2.0", "seedance-2.0", "seedance2.0", "doubao-seedance-2-0")):
            return "volcengine:doubao-seedance-2-0"

        if dashscope_enabled is True:
            negated_hw = bool(_NEGATED_HAPPYWAN_RE.search(u_low))
            if not negated_hw and dur_val > 30 and not (kling_enabled and ark_enabled is False):
                return "dashscope:happywan"

        # Partial-BYOK Cascade when Volcengine Ark is NOT configured (`ark_enabled is False`)
        if ark_enabled is False:
            negated_hw = bool(_NEGATED_HAPPYWAN_RE.search(u_low))
            if (
                eff_ds_key
                and not negated_hw
                and eff_v_vid_cnt == 0
                and eff_v_img_cnt == 1
                and eff_v_aud_cnt == 1
                and not has_lf_route
                and vmode_for_route not in ("edit", "extend")
                and (dur_val <= 20)
            ):
                return "dashscope:wan2.2-s2v"
            if dashscope_enabled is True and not negated_hw:
                if vmode_for_route in ("edit", "extend") and dur_val <= 30:
                    return "dashscope:wan3.0-video-prime" if tier == "quality" else "dashscope:wan3.0-video"
                return "dashscope:happywan-prime" if tier == "quality" else "dashscope:happywan"
            elif eff_ds_key and not negated_hw and dur_val <= 30:
                return "dashscope:wan3.0-video-prime" if tier == "quality" else "dashscope:wan3.0-video"
            if kling_enabled:
                if (
                    dur_val > 15
                    and eff_v_vid_cnt == 0
                    and (
                        eff_v_img_cnt <= 1
                        or (eff_v_img_cnt == 2 and (vmode_for_route == "first_last" or has_ff_route or has_lf_route))
                    )
                ):
                    return "kling:kling-4.5-preview"
                if (
                    eff_v_vid_cnt > 0
                    or eff_v_img_cnt > 2
                    or (eff_v_img_cnt >= 2 and vmode_for_route != "first_last" and not (has_ff_route or has_lf_route))
                ):
                    return "kling:kling-v3-omni"
                return "kling:kling-v3"
            if minimax_enabled:
                if (
                    tier == "quality"
                    or eff_v_vid_cnt > 0
                    or eff_v_aud_cnt > 0
                    or eff_v_img_cnt > 1
                    or has_lf_route
                    or dur_val > 10
                ):
                    return "minimax:MiniMax-H3"
                if tier == "economy" and (eff_v_img_cnt >= 1 or has_ff_route):
                    return "minimax:MiniMax-Hailuo-2.3-Fast"
                return "minimax:MiniMax-Hailuo-2.3"
            if eff_ds_key and not negated_hw:
                return "dashscope:wan3.0-video-prime" if tier == "quality" else "dashscope:wan3.0-video"

    flash_allowed = True
    if mod == "image":
        flash_allowed, _ = can_downgrade_image_model(
            ECONOMY_NODE_MODELS["image"],
            ref_image_count=upstream_image_ref_count,
            params=img_check_params,
        )
    elif mod == "video":
        flash_allowed, _ = can_downgrade_video_model(
            ECONOMY_NODE_MODELS["video"],
            ref_image_count=upstream_image_ref_count,
            ref_video_count=upstream_video_ref_count,
            ref_audio_count=upstream_audio_ref_count,
            params=p,
        )

    quality_target = AUTO_FLAGSHIP_VIDEO_MODEL if (mod == "video" and is_video_draft_task) else QUALITY_NODE_MODELS[mod]

    # Explicit user prompt intent on the latest turn overrides ambient tier preference
    if u_low:
        negated_flash = any(neg in u_low for neg in ("不要flash", "不用flash", "非flash", "别用flash"))
        if not negated_flash and any(k in u_clean for k in _USER_ECONOMY_KEYWORDS):
            if flash_allowed:
                return ECONOMY_NODE_MODELS[mod]
            return AUTO_FLAGSHIP_VIDEO_MODEL if mod == "video" else QUALITY_NODE_MODELS[mod]
        if any(k in u_low for k in _USER_QUALITY_KEYWORDS) or (
            ("精修" in u_low or "高清" in u_low) and "草稿" not in u_clean
        ):
            return quality_target

    if tier == "economy":
        if flash_allowed:
            return ECONOMY_NODE_MODELS[mod]
        return AUTO_FLAGSHIP_VIDEO_MODEL if mod == "video" else QUALITY_NODE_MODELS[mod]
    if tier == "quality":
        return quality_target

    # --- `tier == "auto"` (Stage-Aware Smart Tiering; keeps Seedance 2.5 / 2.5 Flash draft workflow) ---
    auto_flagship = AUTO_FLAGSHIP_VIDEO_MODEL if mod == "video" else QUALITY_NODE_MODELS["image"]
    chosen: str
    if mod == "image":
        size_up = str(p.get("size") or p.get("resolution") or "2K").strip().upper()
        bg_low = str(p.get("background") or "").strip().lower()
        seq_opt = p.get("sequential_image_generation_options")
        seq_cnt = (
            _safe_int(seq_opt.get("max_images"), 1)
            if isinstance(seq_opt, dict)
            else _safe_int(p.get("sequential_count"), 1)
        )
        if (
            not flash_allowed
            or _coerce_param_bool(p.get("transparent_bg"))
            or "4K" in size_up
            or bg_low == "transparent"
            or has_inpaint_mask
            or upstream_image_ref_count >= 2
            or has_explicit_characters
            or is_refining_existing_output
            or any(k in tp_low for k in _ANCHOR_ASSET_KEYWORDS)
        ):
            chosen = QUALITY_NODE_MODELS["image"]
        elif (
            batch_modality_count >= 3
            or (batch_modality_count >= 2 and batch_has_video)
            or seq_cnt >= 3
            or "1K" in size_up
            or any(k in tp_clean for k in _CANDIDATE_EXPLORATION_KEYWORDS)
        ):
            chosen = ECONOMY_NODE_MODELS["image"]
        else:
            chosen = QUALITY_NODE_MODELS["image"]
    else:
        # `mod == "video"`
        res_low = str(p.get("resolution") or "720p").strip().lower()
        vmode_low = str(p.get("video_mode") or "").strip().lower()
        if is_video_draft_task or not flash_allowed:
            chosen = AUTO_FLAGSHIP_VIDEO_MODEL
        elif res_low == "480p":
            chosen = ECONOMY_NODE_MODELS["video"]
        else:
            ref_imgs_p = p.get("reference_images")
            ref_vids_p = p.get("reference_videos")
            ref_auds_p = p.get("reference_audios")
            has_rich_omni_ref = (
                has_multimodal_video_ref
                or vmode_low in ("edit", "extend")
                or (vmode_low != "first_last" and upstream_image_ref_count >= 2)
                or (isinstance(ref_imgs_p, list) and len(ref_imgs_p) >= 2)
                or (isinstance(ref_vids_p, list) and len(ref_vids_p) > 0)
                or (isinstance(ref_auds_p, list) and len(ref_auds_p) > 0)
            )
            if (
                has_rich_omni_ref
                or res_low in ("1080p", "4k")
                or (has_explicit_characters and vmode_low != "first_last")
                or any(k in tp_low or k in u_low for k in _VIDEO_AUDIO_SYNC_KEYWORDS)
                or (is_refining_existing_output and batch_modality_count == 1)
            ):
                chosen = AUTO_FLAGSHIP_VIDEO_MODEL
            else:
                # Batch storyboard clips or first-pass motion trials default to Seedance 2.5 Flash
                chosen = ECONOMY_NODE_MODELS["video"]

    # Budget-aware graceful downshift in `auto` mode: if budget cannot afford Flagship but can afford Flash
    if remaining_budget_cny is not None and chosen == auto_flagship and flash_allowed:
        flagship_cost, _ = estimate_generation_cost_cny(mod, auto_flagship, p)
        flash_cost, _ = estimate_generation_cost_cny(mod, ECONOMY_NODE_MODELS[mod], p)
        if remaining_budget_cny + 1e-6 < flagship_cost and remaining_budget_cny + 1e-6 >= flash_cost:
            return ECONOMY_NODE_MODELS[mod]

    return chosen


def resolve_audio_smart_default_with_cards(
    *,
    media_tier: str | None = "auto",
    user_text: str = "",
    title: str = "",
    prompt: str = "",
    params: dict[str, Any] | None = None,
    batch_modality_count: int = 1,
    batch_has_video: bool = False,
    has_inpaint_mask: bool = False,
    upstream_image_ref_count: int = 0,
    upstream_video_ref_count: int = 0,
    upstream_audio_ref_count: int = 0,
    has_multimodal_video_ref: bool = False,
    has_explicit_characters: bool = False,
    is_refining_existing_output: bool = False,
    remaining_budget_cny: float | None = None,
    dashscope_enabled: bool | None = None,
    dashscope_audio_enabled: bool | None = None,
    dashscope_key_enabled: bool = False,
    ark_enabled: bool | None = None,
    speech_enabled: bool | None = None,
    volcengine_icl_enabled: bool | None = None,
    minimax_enabled: bool = False,
    kling_enabled: bool = False,
    deepseek_enabled: bool | None = None,
    character_cards: list[dict[str, Any]] | None = None,
    explicit_character_ids: list[str] | None = None,
) -> str:
    """Resolve smart default audio model including 0-ref Character-Card voice-clone / multi-speaker routing."""
    from app.agents.character_cards import match_character_cards_in_prompt
    from app.providers.volcengine.audio import is_seed_audio_1_5_model

    p = dict(params) if isinstance(params, dict) else {}
    raw_purpose = str(p.get("purpose") or "").strip().lower()
    raw_task_a = str(p.get("audio_task_type") or "").strip().lower()
    purpose_a = raw_task_a or raw_purpose
    non_voice_p = (
        "music",
        "sfx",
        "bgm",
        "sound_effect",
        "separate",
        "split",
        "stem",
        "stems",
        "dubbing",
        "dub",
        "translate_dub",
    )

    ref_img_items = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_images")),
                *_as_str_list(p.get("reference_image_url")),
                *_as_str_list(p.get("image_url")),
            ]
        )
    )
    eff_img_cnt = max(int(upstream_image_ref_count or 0), len(ref_img_items))
    ref_vid_items = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_videos")),
                *_as_str_list(p.get("reference_video_url")),
            ]
        )
    )
    eff_vid_cnt = max(int(upstream_video_ref_count or 0), len(ref_vid_items))
    ref_aud_items = list(
        dict.fromkeys(
            [
                *_as_str_list(p.get("reference_audios")),
                *_as_str_list(p.get("reference_audio_url")),
                *_as_str_list(p.get("reference_audio_urls")),
            ]
        )
    )
    param_aud_cnt = (
        len(ref_aud_items) if ref_aud_items else (1 if str(p.get("voice_reference_audio_url") or "").strip() else 0)
    )
    eff_aud_cnt = max(int(upstream_audio_ref_count or 0), param_aud_cnt)

    node_tp_low = f"{title or ''} {prompt or ''}".strip().lower()
    node_tp_dialogue_clean = _NEGATED_SPOKEN_DIALOGUE_RE.sub("", node_tp_low)
    has_quoted_dialogue = bool(_QUOTED_DIALOGUE_RE.search(prompt or ""))
    is_pure_bgm_or_sfx = raw_purpose in ("music", "sfx", "bgm", "sound_effect") or (
        purpose_a in ("", "generate")
        and eff_aud_cnt == 0
        and not has_quoted_dialogue
        and bool(node_tp_low)
        and any(k in node_tp_low for k in _PURE_MUSIC_SFX_NODE_KEYWORDS)
        and not any(k in node_tp_dialogue_clean for k in _SPOKEN_DIALOGUE_CUES)
    )

    eff_params_for_routing = p
    eff_aud_cnt_for_routing = upstream_audio_ref_count
    eff_icl_enabled = volcengine_icl_enabled

    if (
        character_cards
        and raw_purpose not in non_voice_p
        and raw_task_a not in non_voice_p
        and not is_pure_bgm_or_sfx
        and eff_img_cnt == 0
        and eff_vid_cnt == 0
        and eff_aud_cnt == 0
        and not has_multimodal_video_ref
        and not str(p.get("voice_clone_id") or "").strip()
        and not str(p.get("speaker_id") or "").strip()
    ):
        matched_cards = match_character_cards_in_prompt(
            prompt or "",
            character_cards,
            explicit_ids=explicit_character_ids or None,
            order_by_appearance=True,
        )
        seen_card_keys: set[str] = set()
        voice_bound_cards: list[dict[str, Any]] = []
        vc_bound_cards: list[dict[str, Any]] = []
        for mc in matched_cards:
            if not isinstance(mc, dict):
                continue
            cid_k = str(mc.get("id") or "").strip()
            cname_k = str(mc.get("name") or "").strip().lstrip("@").strip().lower()
            dedup_k = cid_k or cname_k
            if not dedup_k or dedup_k in seen_card_keys:
                continue
            seen_card_keys.add(dedup_k)

            c_vcl = str(mc.get("voice_clone_id") or "").strip()
            c_vref = str(mc.get("voice_reference_audio_url") or "").strip()
            c_vms = str(mc.get("voice_model_spec") or "").strip()
            c_vid = str(mc.get("voice_id") or "").strip()
            has_vc = bool(
                c_vcl or c_vref or c_vid.startswith(("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-", "S_"))
            )
            norm_vms_chk, vms_chk_err = normalize_node_model_spec("audio", c_vms) if c_vms else (None, None)
            has_mm_preset = bool(
                (norm_vms_chk and vms_chk_err is None and norm_vms_chk.startswith("minimax:speech-"))
                or get_voice_preset_provider(c_vid) == "minimax"
            )
            has_any_v = bool(has_vc or has_mm_preset or (c_vid and c_vid.lower() != "auto"))
            if has_any_v:
                voice_bound_cards.append(mc)
            if has_vc:
                vc_bound_cards.append(mc)

        raw_param_vid = str(
            p.get("voice_id") or p.get("voice_type") or p.get("speaker") or p.get("voice") or ""
        ).strip()
        has_param_vid = bool(raw_param_vid and raw_param_vid.lower() != "auto")

        u_low = _extract_latest_turn_text(user_text).lower()
        u_aud_10 = _NEGATED_AUDIO_1_0_RE.sub("", u_low)
        u_aud_15 = _NEGATED_AUDIO_1_5_RE.sub("", u_low)
        u_vc_clean = _NEGATED_VOICE_CLONE_MODEL_RE.sub("", u_low)
        explicit_1_0 = any(
            k in u_aud_10
            for k in (
                "seed-audio-1.0",
                "seed-audio-1-0",
                "seedaudio1.0",
                "seed audio 1.0",
                "音频1.0",
                "音频 1.0",
                "audio 1.0",
                "audio-1.0",
            )
        ) or bool(_EXPLICIT_BARE_AUDIO_1_0_RE.search(u_aud_10))
        explicit_1_5 = any(
            k in u_aud_15
            for k in (
                "seed-audio-1.5",
                "seed-audio-1-5",
                "seedaudio1.5",
                "seed audio 1.5",
                "音频1.5",
                "音频 1.5",
                "doubao-seed-audio-1-5",
                "doubao-seed-audio-1.5",
                "1-5-261128",
            )
        )
        explicit_turn_vc = "cosyvoice" in u_vc_clean or any(
            k in u_vc_clean
            for k in (
                "qwen3-tts",
                "qwen-tts",
                "qwen3_tts",
                "qwen_tts",
                "qwen-vc",
                "seed-icl",
                "seed_icl",
                "icl 2.0",
                "icl-2.0",
                "icl2.0",
            )
        )

        if len(voice_bound_cards) >= 2 and not has_param_vid:
            eff_aud_cnt_for_routing = max(2, len(voice_bound_cards))
            if ark_enabled is True and not (explicit_1_0 and eff_aud_cnt_for_routing <= 3):
                return "volcengine:doubao-seed-audio-1-5-261128"
        elif len(voice_bound_cards) == 1 and len(vc_bound_cards) == 1:
            card = vc_bound_cards[0]
            c_vcl = str(card.get("voice_clone_id") or "").strip()
            c_vref = str(card.get("voice_reference_audio_url") or "").strip()
            c_vid = str(card.get("voice_id") or "").strip()
            c_vms_raw = str(card.get("voice_model_spec") or "").strip()
            allowed_vids = {v for v in (c_vid, c_vcl) if v}
            if not has_param_vid or raw_param_vid in allowed_vids:
                norm_c_vms, c_vms_err = normalize_node_model_spec("audio", c_vms_raw) if c_vms_raw else (None, None)
                node_dur_hint = _extract_audio_duration_hint_sec(p, f"{title or ''} {prompt or ''}")
                dur_hint_a = node_dur_hint if node_dur_hint > 0 else _extract_audio_duration_hint_sec(p, u_low)
                negated_bailian = bool(_NEGATED_HAPPYWAN_RE.search(u_low)) or any(
                    k in u_low
                    for k in (
                        "不要cosyvoice",
                        "不用cosyvoice",
                        "别用cosyvoice",
                        "不要百炼",
                        "不用百炼",
                        "别用百炼",
                    )
                )
                card_has_s_slot = (
                    c_vid.startswith("S_")
                    or c_vcl.startswith("S_")
                    or (
                        c_vcl.lower().startswith("vcl_") and (not norm_c_vms or norm_c_vms == "volcengine:seed-icl-2.0")
                    )
                )
                card_icl_ok = bool(volcengine_icl_enabled is True or (speech_enabled is True and card_has_s_slot))
                if norm_c_vms and c_vms_err is None:
                    eff_ds_audio_ok = bool(dashscope_audio_enabled or dashscope_key_enabled or dashscope_enabled)
                    vms_provider_ok = (
                        (norm_c_vms.startswith("dashscope:") and eff_ds_audio_ok and not negated_bailian)
                        or (norm_c_vms == "volcengine:seed-icl-2.0" and card_icl_ok)
                        or (is_seed_audio_1_5_model(norm_c_vms) and ark_enabled is True)
                        or (norm_c_vms.startswith("minimax:speech-") and minimax_enabled)
                    )
                    if (
                        vms_provider_ok
                        and dur_hint_a <= 120.0
                        and not explicit_1_0
                        and not explicit_1_5
                        and not explicit_turn_vc
                    ):
                        return norm_c_vms

                params_copy = dict(p)
                if c_vcl:
                    params_copy.setdefault("voice_clone_id", c_vcl)
                if c_vref:
                    params_copy.setdefault("voice_reference_audio_url", c_vref)
                if c_vid.startswith("S_") or c_vcl.startswith("S_"):
                    s_slot_val = c_vid if c_vid.startswith("S_") else c_vcl
                    params_copy.setdefault("speaker_id", s_slot_val)
                    params_copy.setdefault("voice_id", s_slot_val)
                elif c_vid.startswith(("vcl_", "cosyvoice-", "qwen-tts-vc-", "qwen3-tts-vc-")):
                    params_copy.setdefault("voice_id", c_vid)
                eff_params_for_routing = params_copy
                if card_icl_ok and eff_icl_enabled is not True:
                    eff_icl_enabled = True
        elif len(voice_bound_cards) == 1 and len(vc_bound_cards) == 0:
            card_p = voice_bound_cards[0]
            cp_vid = str(card_p.get("voice_id") or "").strip()
            cp_vms_raw = str(card_p.get("voice_model_spec") or "").strip()
            norm_cp_vms, cp_vms_err = normalize_node_model_spec("audio", cp_vms_raw) if cp_vms_raw else (None, None)
            is_cp_minimax = bool(
                (norm_cp_vms and cp_vms_err is None and norm_cp_vms.startswith("minimax:speech-"))
                or get_voice_preset_provider(cp_vid) == "minimax"
            )
            if (
                is_cp_minimax
                and minimax_enabled
                and (not has_param_vid or raw_param_vid == cp_vid)
                and not explicit_1_0
                and not explicit_1_5
                and not explicit_turn_vc
            ):
                if norm_cp_vms and cp_vms_err is None and norm_cp_vms.startswith("minimax:speech-"):
                    if normalize_media_tier(media_tier) == "economy" and "hd" in norm_cp_vms:
                        return "minimax:speech-2.8-turbo"
                    return norm_cp_vms
                return (
                    "minimax:speech-2.8-turbo"
                    if normalize_media_tier(media_tier) == "economy"
                    else "minimax:speech-2.8-hd"
                )

    return resolve_smart_default_node_model(
        "audio",
        media_tier=media_tier,
        user_text=user_text,
        title=title,
        prompt=prompt,
        params=eff_params_for_routing,
        batch_modality_count=batch_modality_count,
        batch_has_video=batch_has_video,
        has_inpaint_mask=has_inpaint_mask,
        upstream_image_ref_count=upstream_image_ref_count,
        upstream_video_ref_count=upstream_video_ref_count,
        upstream_audio_ref_count=eff_aud_cnt_for_routing,
        has_multimodal_video_ref=has_multimodal_video_ref,
        has_explicit_characters=has_explicit_characters,
        is_refining_existing_output=is_refining_existing_output,
        remaining_budget_cny=remaining_budget_cny,
        dashscope_enabled=dashscope_enabled,
        dashscope_audio_enabled=dashscope_audio_enabled,
        dashscope_key_enabled=dashscope_key_enabled,
        ark_enabled=ark_enabled,
        speech_enabled=speech_enabled,
        volcengine_icl_enabled=eff_icl_enabled,
        minimax_enabled=minimax_enabled,
        kling_enabled=kling_enabled,
        deepseek_enabled=deepseek_enabled,
    )
