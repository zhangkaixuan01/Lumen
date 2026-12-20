"""Official DeepSeek CNY peak/off-peak pricing & Volcengine generation cost estimator.

DeepSeek V4 official CNY rates per 1M tokens (flat across full 1M context):
- Peak UTC windows: Mon-Fri 01:00-04:00 & 06:00-10:00 UTC (off-peak otherwise = 50% off).
- `deepseek-flash`: cache_hit 0.02 / 0.04, cache_miss 1.00 / 2.00, output 4.00 / 8.00
- `deepseek-v4-pro`: cache_hit 0.15 / 0.30, cache_miss 4.50 / 9.00, output 13.50 / 27.00
- DeepSeek Search / Fetch APIs: ¥0.005 per successful non-empty request.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# --- DeepSeek V4.1 Official Vision Token Grid Constants ---
PATCH_SIZE = 14
DOWNSAMPLE_RATIO = 3
CELL_SIZE = PATCH_SIZE * DOWNSAMPLE_RATIO
MAX_IMAGE_TOKENS = 1024
MIN_PIXELS = 544 * 544
REQUEST_IMAGE_MAX_DIMENSION = 4096

DEEPSEEK_CNY_PER_MILLION: dict[str, dict[str, tuple[float, float]]] = {
    "deepseek-flash": {
        "cache_hit": (0.02, 0.04),
        "cache_miss": (1.00, 2.00),
        "output": (4.00, 8.00),
    },
    "deepseek-v4-pro": {
        "cache_hit": (0.15, 0.30),
        "cache_miss": (4.50, 9.00),
        "output": (13.50, 27.00),
    },
}

DEEPSEEK_TOOL_REQUEST_CNY = 0.005
VOLCENGINE_WEB_SEARCH_CNY_PER_CALL = 0.03

# Plan v4 Chapter 6: Single-task pre-run estimate threshold triggering explicit cost warning & confirm gate
HIGH_COST_APPROVAL_THRESHOLD_CNY: float = 10.0

_WXH_DIM_RE = re.compile(r"(\d+)\s*[xX*×]\s*(\d+)")
_SEEDREAM_2K_MAX_PIXELS = 4_624_220


def _is_4k_image_size(size_raw: Any) -> bool:
    """Detect 4K image output from tier label or WxH pixel dimensions (> 4,624,220 px)."""
    size_str = str(size_raw or "").strip().upper()
    if not size_str:
        return False
    if "4K" in size_str:
        return True
    m = _WXH_DIM_RE.search(size_str)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        return (w * h) > _SEEDREAM_2K_MAX_PIXELS
    return "3840" in size_str or "4096" in size_str

GENERATION_ESTIMATE_CNY: dict[str, float] = {
    "text": 0.02,
    "image": 0.25,
    "image:4k": 0.35,
    "video:draft": 1.00,
    "video:5s": 2.50,
    "video:10s": 4.80,
    "audio": 0.08,
}


def is_deepseek_peak_utc(now: datetime | None = None) -> bool:
    if now is None:
        dt = datetime.now(UTC)
    elif now.tzinfo is None:
        dt = now.replace(tzinfo=UTC)
    else:
        dt = now.astimezone(UTC)
    if dt.weekday() >= 5:
        return False
    return (1 <= dt.hour < 4) or (6 <= dt.hour < 10)


def normalize_deepseek_model_name(model_id: str | None) -> str:
    raw = (model_id or "deepseek-flash").strip().lower()
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    if "pro" in raw:
        return "deepseek-v4-pro"
    return "deepseek-flash"


def calculate_deepseek_cost_cny(
    model_id: str | None,
    *,
    input_tokens: int = 0,
    cache_read_tokens: int = 0,
    output_tokens: int = 0,
    now: datetime | None = None,
) -> float:
    key = normalize_deepseek_model_name(model_id)
    rates = DEEPSEEK_CNY_PER_MILLION.get(key)
    if not rates:
        return 0.0
    idx = 1 if is_deepseek_peak_utc(now) else 0
    cached = max(0, min(cache_read_tokens, input_tokens))
    uncached = max(0, input_tokens - cached)
    out_tok = max(0, output_tokens)
    cost = (
        (cached / 1_000_000.0) * rates["cache_hit"][idx]
        + (uncached / 1_000_000.0) * rates["cache_miss"][idx]
        + (out_tok / 1_000_000.0) * rates["output"][idx]
    )
    return round(cost, 6)


def _coerce_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def _coerce_duration_sec(
    val: Any,
    default: int = 5,
    *,
    auto_duration: int | None = None,
) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        if not math.isfinite(val):
            return default
        iv = int(val)
        if iv == -1:
            return auto_duration if auto_duration is not None else default
        return max(1, iv)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("-1", "-1s", "auto", "adaptive"):
            return auto_duration if auto_duration is not None else default
        m = re.search(r"-?\d+", s)
        if m:
            iv = int(m.group(0))
            if iv == -1:
                return auto_duration if auto_duration is not None else default
            return max(1, iv)
    return default


def _resolve_kling_v3_mode(params: dict[str, Any], res_str: str, usage: dict[str, Any] | None = None) -> str:
    u = usage if isinstance(usage, dict) else {}
    raw_mode = str(
        u.get("kling_mode")
        or u.get("mode")
        or params.get("kling_mode")
        or params.get("mode")
        or ""
    ).strip().lower()
    if raw_mode == "pro":
        return "pro"
    if raw_mode == "std":
        return "std"
    res_low = str(u.get("resolution") or res_str or "720p").strip().lower()
    if any(k in res_low for k in ("1080", "2k", "4k")):
        return "pro"
    return "std"


def _resolve_kling_sound_on(params: dict[str, Any], usage: dict[str, Any] | None = None) -> bool:
    u = usage if isinstance(usage, dict) else {}
    if u.get("sound") is not None and str(u.get("sound")).strip() != "":
        return str(u.get("sound")).strip().lower() in ("on", "true", "1", "yes", "native")
    if params.get("sound") is not None and str(params.get("sound")).strip() != "":
        return str(params.get("sound")).strip().lower() in ("on", "true", "1", "yes", "native")
    if u.get("generate_audio") is not None and str(u.get("generate_audio")).strip() != "":
        return _coerce_bool(u.get("generate_audio"))
    if params.get("generate_audio") is not None and str(params.get("generate_audio")).strip() != "":
        return _coerce_bool(params.get("generate_audio"))
    return True


def _coerce_bounded_seconds(
    val: Any,
    *,
    min_sec: int,
    max_sec: int,
    default_sec: int,
) -> int:
    if val is None or isinstance(val, bool) or str(val).strip() == "":
        return default_sec
    s = str(val).strip().lower()
    if s in ("-1", "-1s", "auto", "adaptive"):
        return default_sec
    parsed = _coerce_duration_sec(val, default=default_sec, auto_duration=default_sec)
    return max(min_sec, min(max_sec, parsed))


def estimate_generation_cost_cny(
    modality: str,
    model_spec: str | None = None,
    params: dict[str, Any] | None = None,
) -> tuple[float, bool]:
    p = dict(params) if isinstance(params, dict) else {}
    mod = (modality or "").strip().lower()
    mspec = (model_spec or "").strip().lower()
    if mod == "text":
        return GENERATION_ESTIMATE_CNY["text"], False
    if mod == "image":
        is_dashscope_img = mspec.startswith(("dashscope:", "bailian:")) or any(
            k in mspec for k in ("qwen-image", "wan2.7-image", "wan-2.7-image", "wanx", "z-image")
        )
        if is_dashscope_img:
            bare_img = mspec.split(":", 1)[-1].strip() if ":" in mspec else mspec
            unit_ds = DASHSCOPE_IMAGE_CNY_PER_IMAGE.get(
                bare_img, DASHSCOPE_IMAGE_CNY_PER_IMAGE["default"]
            )
            norm_bare_img = bare_img.replace("_", "-")
            if norm_bare_img.startswith("qwen-image"):
                mult_ds = 1
            else:
                enable_seq_ds = _coerce_bool(p.get("enable_sequential")) or (
                    str(p.get("sequential_image_generation") or "").strip().lower()
                    in ("auto", "true", "enabled")
                )
                raw_cnt_ds: Any = p.get("n")
                if raw_cnt_ds is None:
                    raw_cnt_ds = p.get("image_count")
                if raw_cnt_ds is None:
                    raw_cnt_ds = p.get("sequential_count")
                if raw_cnt_ds is None and isinstance(
                    p.get("sequential_image_generation_options"), dict
                ):
                    raw_cnt_ds = p["sequential_image_generation_options"].get("max_images")
                parsed_cnt_ds = 1
                if raw_cnt_ds is not None and not isinstance(raw_cnt_ds, bool):
                    parsed_cnt_ds = max(1, min(8, _safe_int(raw_cnt_ds, 1)))
                if parsed_cnt_ds > 1 and (
                    enable_seq_ds
                    or "sequential_count" in p
                    or "sequential_image_generation_options" in p
                ):
                    enable_seq_ds = True
                if enable_seq_ds:
                    mult_ds = max(2, min(8, parsed_cnt_ds)) if parsed_cnt_ds > 1 else 4
                elif parsed_cnt_ds > 1:
                    mult_ds = min(4, parsed_cnt_ds)
                else:
                    mult_ds = 1
            return round(unit_ds * mult_ds, 4), False

        size = str(p.get("size") or p.get("resolution") or "2K").upper()
        if "flash" in mspec:
            unit = 0.16
        elif _is_4k_image_size(size):
            unit = GENERATION_ESTIMATE_CNY["image:4k"]
        elif "1K" in size:
            unit = 0.18
        else:
            unit = GENERATION_ESTIMATE_CNY["image"]
        seq_opt = p.get("sequential_image_generation_options") or p.get("sequential_count")
        mult = 1
        if isinstance(seq_opt, dict) and seq_opt.get("max_images") is not None:
            parsed_seq = _safe_int(seq_opt.get("max_images"), 1)
            mult = max(1, min(10, parsed_seq or 1))
        elif isinstance(seq_opt, int) and not isinstance(seq_opt, bool):
            mult = max(1, min(10, seq_opt))
        if _coerce_bool(p.get("layer_decomposition")):
            is_sr50 = (
                "seedream-5-0" in mspec
                or "seedream-5.0" in mspec
                or "seedream5.0" in mspec
                or "seedream5-0" in mspec
                or "5-0-pro" in mspec
                or "5-0-flash" in mspec
            )
            if is_sr50:
                # Seedream 5.0 Pro/Flash ignores `layer_decomposition_options.max_images` (fixed 17 ceiling).
                layer_mult = 17
            else:
                ld_opt = p.get("layer_decomposition_options")
                raw_ld_max = (
                    ld_opt.get("max_images")
                    if isinstance(ld_opt, dict) and ld_opt.get("max_images") is not None
                    else (
                        p.get("layer_max_images")
                        if p.get("layer_max_images") is not None
                        else p.get("max_images")
                    )
                )
                ld_est: int | None = None
                if raw_ld_max is not None and not isinstance(raw_ld_max, bool):
                    try:
                        parsed_ld_f = float(raw_ld_max)
                        if math.isfinite(parsed_ld_f):
                            parsed_ld = int(parsed_ld_f)
                            if parsed_ld >= 2:
                                ld_est = max(2, min(100, parsed_ld))
                    except (TypeError, ValueError, OverflowError):
                        ld_est = None
                # Seedream 5.5 supports 2..100 layers when explicitly configured, defaulting to 10 when unset.
                layer_mult = ld_est if ld_est is not None else 10
            mult = max(mult, layer_mult)
        return round(unit * mult, 4), False
    if mod == "video":
        res_str = str(p.get("resolution") or "720p").strip().lower()
        has_explicit_dur = p.get("duration") is not None and str(p.get("duration")).strip() != ""
        raw_audio_dur = (
            p.get("audio_drive_duration")
            or p.get("duration_sec")
            or p.get("audio_duration")
            or p.get("estimated_duration")
        )
        is_audio_drive = bool(
            _coerce_bool(p.get("audio_drive"))
            or _coerce_bool(p.get("has_slot_audio_drive"))
            or p.get("reference_audios")
            or (raw_audio_dur is not None and str(raw_audio_dur).strip() != "")
        )

        # 1. Kuaishou Kling (`kling-v3`, `kling-v3-omni`, `kling-4.5-preview`)
        if mspec.startswith("kling:") or mspec.startswith("kling"):
            dur_src_k = p.get("duration") if has_explicit_dur else raw_audio_dur
            if "4.5" in mspec or "4-5" in mspec:
                dur_k45 = _coerce_bounded_seconds(dur_src_k, min_sec=3, max_sec=45, default_sec=5)
                mode_k45 = str(p.get("kling_mode") or p.get("mode") or "").strip().lower()
                is_draft_k45 = _coerce_bool(p.get("is_draft") if "is_draft" in p else p.get("draft"))
                if is_draft_k45 or "480" in res_str or mode_k45 == "draft":
                    rate_k45 = KLING_45_PREVIEW_CNY_PER_SECOND["480p"]
                elif mode_k45 == "std":
                    rate_k45 = KLING_45_PREVIEW_CNY_PER_SECOND["720p"]
                else:
                    rate_k45 = KLING_45_PREVIEW_CNY_PER_SECOND["1080p"]
                return round(rate_k45 * dur_k45, 4), False

            dur_kv3 = _coerce_bounded_seconds(dur_src_k, min_sec=3, max_sec=15, default_sec=5)
            variant_kv3 = "v3_omni" if "omni" in mspec else "v3"
            mode_kv3 = _resolve_kling_v3_mode(p, res_str)
            sound_kv3 = _resolve_kling_sound_on(p)
            rates_kv3 = KLING_V3_CNY_PER_SECOND[variant_kv3]
            rate_kv3 = rates_kv3[mode_kv3] + (
                rates_kv3[f"{mode_kv3}_audio_add"] if sound_kv3 else 0.0
            )
            return round(rate_kv3 * dur_kv3, 4), False

        # 2. MiniMax (`MiniMax-H3`, `MiniMax-Hailuo-2.3`, `MiniMax-Hailuo-2.3-Fast`)
        if mspec.startswith("minimax:") or any(
            k in mspec for k in ("minimax-h3", "hailuo", "minimax-hailuo")
        ):
            dur_src_mm = p.get("duration") if has_explicit_dur else raw_audio_dur
            if any(k in mspec for k in ("hailuo-2.3", "hailuo-2-3", "hailuo2.3")):
                tier_h23 = "fast" if "fast" in mspec else "standard"
                res_h23 = (
                    "1080p" if any(k in res_str for k in ("1080", "2k", "4k")) else "768p"
                )
                if res_h23 == "1080p":
                    dur_h23 = 6
                else:
                    raw_d_h23 = _coerce_bounded_seconds(
                        dur_src_mm, min_sec=6, max_sec=10, default_sec=6
                    )
                    dur_h23 = 10 if raw_d_h23 >= 8 else 6
                return round(MINIMAX_HAILUO_23_CNY_PER_CLIP[tier_h23][res_h23][dur_h23], 4), False

            dur_h3 = _coerce_bounded_seconds(dur_src_mm, min_sec=4, max_sec=15, default_sec=6)
            if "480" in res_str or _coerce_bool(
                p.get("is_draft") if "is_draft" in p else p.get("draft")
            ):
                res_h3 = "480p"
            elif any(k in res_str for k in ("2k", "1080", "4k")):
                res_h3 = "2k"
            else:
                res_h3 = "768p"
            return round(MINIMAX_H3_CNY_PER_SECOND[res_h3] * dur_h3, 4), False

        # 3. Alibaba Cloud Bailian (`wan2.2-s2v`, `wan3.0-video`, `wan3.0-video-prime`, `happywan`, `happywan-prime`)
        is_dashscope_vid = (
            "happywan" in mspec
            or "happy-wan" in mspec
            or mspec.startswith(("dashscope:", "bailian:"))
            or any(k in mspec for k in ("wan3", "wan-3", "wan2.2-s2v", "wan-2.2-s2v"))
        )
        if is_dashscope_vid:
            if any(k in mspec for k in ("s2v", "wan2.2", "wan-2.2")):
                raw_s2v_dur = (
                    p.get("audio_drive_duration")
                    or p.get("duration_sec")
                    or p.get("audio_duration")
                    or p.get("estimated_duration")
                    or p.get("duration")
                )
                dur_s2v_f: float | None = None
                if raw_s2v_dur is not None and not isinstance(raw_s2v_dur, bool):
                    s_raw = str(raw_s2v_dur).strip().lower()
                    if s_raw and s_raw not in ("-1", "-1s", "auto", "adaptive"):
                        fv_s2v = _safe_positive_float(raw_s2v_dur)
                        if fv_s2v is not None:
                            dur_s2v_f = max(1.0, min(20.0, fv_s2v))
                        else:
                            dur_s2v_f = float(
                                _coerce_bounded_seconds(
                                    raw_s2v_dur, min_sec=1, max_sec=20, default_sec=5
                                )
                            )
                eff_s2v_dur = dur_s2v_f if dur_s2v_f is not None else 5.0
                res_s2v = (
                    "480p"
                    if (
                        _coerce_bool(p.get("is_draft") if "is_draft" in p else p.get("draft"))
                        or "480" in res_str
                    )
                    else "720p"
                )
                return round(WAN22_S2V_CNY_PER_SECOND[res_s2v] * eff_s2v_dur, 4), False

            # Official Alibaba Cloud Bailian HappyWan & Wan 3.0 CNY per-second rates:
            # standard (`happywan` / `wan3.0-video`):             480P=0.30, 720P=0.60, 1080P=1.20
            # prime    (`happywan-prime` / `wan3.0-video-prime`): 480P=0.45, 720P=0.90, 1080P=1.80
            is_prime = "prime" in mspec
            max_wan_dur = 30 if ("wan3" in mspec or "wan-3" in mspec) else 45
            if has_explicit_dur:
                raw_d_str = str(p.get("duration")).strip()
                dur = (
                    5
                    if raw_d_str == "-1"
                    else max(
                        2,
                        min(max_wan_dur, _coerce_duration_sec(p.get("duration"), default=5)),
                    )
                )
            elif raw_audio_dur is not None and str(raw_audio_dur).strip() != "":
                dur = max(
                    2,
                    min(max_wan_dur, _coerce_duration_sec(raw_audio_dur, default=5)),
                )
            else:
                dur = 5
            tier_wan = "prime" if is_prime else "standard"
            if (
                _coerce_bool(p.get("is_draft") if "is_draft" in p else p.get("draft"))
                or res_str == "480p"
            ):
                rate = WAN3_VIDEO_CNY_PER_SECOND[tier_wan]["480p"]
            elif res_str in ("1080p", "4k"):
                rate = WAN3_VIDEO_CNY_PER_SECOND[tier_wan]["1080p"]
            else:
                rate = WAN3_VIDEO_CNY_PER_SECOND[tier_wan]["720p"]
            return round(rate * dur, 4), False

        is_flash_vid = "flash" in mspec
        is_seedance_20 = (
            "seedance-2-0" in mspec
            or "seedance-2.0" in mspec
            or "seedance2.0" in mspec
            or "seedance2-0" in mspec
        )
        is_seedance_26 = (
            "seedance-2-6" in mspec
            or "seedance-2.6" in mspec
            or "seedance2.6" in mspec
            or "seedance2-6" in mspec
        )
        if is_seedance_26 and res_str == "480p":
            res_str = "720p"
        max_seedance_dur = 15 if is_seedance_20 else 30
        has_draft_upscale = bool(str(p.get("draft_task_id") or "").strip())
        is_draft_flag = (not is_seedance_26) and _coerce_bool(
            p.get("is_draft") if "is_draft" in p else p.get("draft")
        )
        if has_explicit_dur:
            dur = max(
                4,
                min(
                    max_seedance_dur,
                    _coerce_duration_sec(p.get("duration"), default=5, auto_duration=10),
                ),
            )
        elif raw_audio_dur is not None and str(raw_audio_dur).strip() != "":
            dur = max(
                4,
                min(
                    max_seedance_dur,
                    _coerce_duration_sec(raw_audio_dur, default=5, auto_duration=10),
                ),
            )
        else:
            dur = 5

        if not has_draft_upscale and ((is_draft_flag and not is_seedance_20) or res_str == "480p"):
            # Scale 480p / draft linearly at ¥0.20/s (5s = ¥1.0, 10s = ¥2.0, 30s = ¥6.0)
            draft_base = GENERATION_ESTIMATE_CNY["video:draft"] * (dur / 5.0)
            if is_audio_drive:
                draft_base *= 1.15
            return round(draft_base * 0.6 if is_flash_vid else draft_base, 4), False

        if has_draft_upscale and res_str not in ("1080p", "4k"):
            res_str = "1080p"

        if is_flash_vid:
            # Linear ¥0.30/s (5s = ¥1.5, 10s = ¥3.0, 30s = ¥9.0); Flash max resolution is 720p
            base = 0.30 * dur
        elif dur >= 8:
            # Linear ¥0.48/s (10s = ¥4.8, 15s = ¥7.2, 30s = ¥14.4)
            base = GENERATION_ESTIMATE_CNY["video:10s"] * (dur / 10.0)
        else:
            # Linear ¥0.50/s (4s = ¥2.0, 5s = ¥2.5, 6s = ¥3.0, 7s = ¥3.5)
            base = GENERATION_ESTIMATE_CNY["video:5s"] * (dur / 5.0)

        if not is_flash_vid:
            if res_str == "4k":
                base *= 2.0
            elif res_str == "1080p":
                base *= 1.25
        if p.get("generate_audio") is not None and not _coerce_bool(p.get("generate_audio")):
            base *= 0.85
        if is_audio_drive:
            base *= 1.15
        return round(base, 4), False
    if mod == "audio":
        if (
            "music-3" in mspec
            or "music_3" in mspec
            or (mspec.startswith("minimax:") and "music" in mspec)
            or mspec.startswith("music-")
        ):
            return round(MINIMAX_MUSIC_CNY_PER_SONG, 4), False

        if (mspec.startswith("minimax:") and "speech" in mspec) or any(
            k in mspec for k in ("speech-2.8", "speech-2-", "speech-02")
        ):
            sp_tier = "speech-2.8-turbo" if "turbo" in mspec else "speech-2.8-hd"
            rate_1k = MINIMAX_SPEECH_CNY_PER_1K_CHARS[sp_tier]
            text_mm = str(p.get("text") or p.get("prompt") or "").strip()
            if text_mm:
                return round(max(0.0001, (len(text_mm) / 1000.0) * rate_1k), 4), False
            return round(MINIMAX_SPEECH_ESTIMATE_FLOOR_CNY, 4), False

        from app.providers.dashscope.audio import (
            COSYVOICE_V3_FLASH_MODEL_ID,
            COSYVOICE_V3_PLUS_MODEL_ID,
            QWEN_TTS_VC_MODEL_ID,
            is_dashscope_voice_clone_model,
            is_qwen_tts_vc_model,
            normalize_dashscope_audio_model_id,
        )
        from app.providers.volcengine.audio import (
            SEED_ICL_2_0_MODEL_ID,
            is_seed_audio_1_5_model,
            is_seed_icl_2_0_model,
        )

        if is_dashscope_voice_clone_model(model_spec) or is_seed_icl_2_0_model(model_spec):
            vc_key = (
                SEED_ICL_2_0_MODEL_ID
                if is_seed_icl_2_0_model(model_spec)
                else normalize_dashscope_audio_model_id(model_spec)
            )
            rate_10k = VOICE_CLONE_TTS_CNY_PER_10K_CHARS.get(
                vc_key, VOICE_CLONE_TTS_CNY_PER_10K_CHARS[QWEN_TTS_VC_MODEL_ID]
            )
            text_sample = str(p.get("text") or p.get("prompt") or "").strip()
            raw_aud_dur_vc = p.get("duration") or p.get("estimated_duration")
            if text_sample:
                est_chars = max(20, len(text_sample))
            elif raw_aud_dur_vc is not None and str(raw_aud_dur_vc).strip() != "":
                est_chars = max(50, _coerce_duration_sec(raw_aud_dur_vc, default=15) * 5)
            else:
                est_chars = 150
            synth_cost = max(0.01, (est_chars / 10_000.0) * rate_10k)
            enroll_extra = 0.0
            if is_qwen_tts_vc_model(vc_key) and not str(p.get("voice_clone_id") or "").strip():
                enroll_extra = VOICE_ENROLL_CNY_PER_CALL["qwen-voice-enrollment"]
            elif vc_key in (COSYVOICE_V3_PLUS_MODEL_ID, COSYVOICE_V3_FLASH_MODEL_ID):
                enroll_extra = VOICE_ENROLL_CNY_PER_CALL["voice-enrollment"]
            return round(synth_cost + enroll_extra, 4), False

        sa_spec = model_spec
        if mspec.startswith(("ark:", "doubao:")):
            sa_spec = f"volcengine:{mspec.split(':', 1)[1]}"
        is_sa15 = is_seed_audio_1_5_model(sa_spec)
        # Align 30s estimate unit directly with SEED_AUDIO_CNY_PER_MINUTE settlement rates:
        # - Seed Audio 1.5 standard: ¥1.00/min -> ¥0.50 / 30s
        # - Seed Audio 1.5 dubbing:  ¥1.50/min -> ¥0.75 / 30s
        # - Seed Audio 1.0 / TTS:    ¥0.16/min -> ¥0.08 / 30s
        base_unit = (
            SEED_AUDIO_CNY_PER_MINUTE["seed_audio_1_5"] * 0.5
            if is_sa15
            else GENERATION_ESTIMATE_CNY["audio"]
        )
        purpose_a = str(p.get("audio_task_type") or p.get("purpose") or "").strip().lower()
        has_dubbing_cfg = isinstance(p.get("dubbing_config"), dict) and bool(p.get("dubbing_config"))
        if is_sa15 and purpose_a in ("separate", "split", "stem", "stems"):
            raw_stems = p.get("stem_count") or p.get("estimated_stems") or p.get("stems")
            est_stems = 3
            if raw_stems is not None and not isinstance(raw_stems, bool):
                try:
                    parsed_stems_f = float(raw_stems)
                    if math.isfinite(parsed_stems_f):
                        parsed_stems = int(parsed_stems_f)
                        if parsed_stems >= 1:
                            est_stems = max(1, min(6, parsed_stems))
                except (TypeError, ValueError, OverflowError):
                    est_stems = 3
            raw_sep_dur = (
                p.get("input_duration")
                or p.get("upstream_duration")
                or p.get("duration")
                or p.get("estimated_duration")
            )
            sep_dur_sec = 30.0
            if raw_sep_dur is not None and str(raw_sep_dur).strip() != "":
                parsed_d = _coerce_duration_sec(raw_sep_dur, default=0)
                if parsed_d > 0:
                    sep_dur_sec = float(parsed_d)
            elif p.get("duration_ms") is not None and not isinstance(p.get("duration_ms"), bool):
                try:
                    ms_f = float(p["duration_ms"])
                    if math.isfinite(ms_f) and ms_f > 0:
                        sep_dur_sec = ms_f / 1000.0
                except (TypeError, ValueError):
                    pass
            dur_factor = max(0.5, sep_dur_sec / 30.0)
            return round(base_unit * est_stems * dur_factor, 4), False
        elif is_sa15 and (
            purpose_a in ("dubbing", "dub", "translate_dub") or (not purpose_a and has_dubbing_cfg)
        ):
            base_unit = SEED_AUDIO_CNY_PER_MINUTE["seed_audio_1_5_dubbing"] * 0.5
        raw_aud_dur = p.get("duration") or p.get("estimated_duration")
        if raw_aud_dur is not None and str(raw_aud_dur).strip() != "":
            aud_dur = _coerce_duration_sec(raw_aud_dur, default=0)
            if aud_dur > 30:
                return round(base_unit * (aud_dur / 30.0), 4), False
        return round(base_unit, 4), False
    return 0.0, True


def estimate_tokens_from_text(text: str | None) -> int:
    if not text:
        return 0
    ascii_cnt = len(text.encode("ascii", "ignore"))
    non_ascii = len(text) - ascii_cnt
    return max(1, int(non_ascii * 0.74 + ascii_cnt * 0.30))


@dataclass(frozen=True)
class _GridResize:
    grid_height: int
    grid_width: int
    best_height: int
    best_width: int
    num_tokens: int


def _int_div(value: int, divisor: int) -> int:
    return value // divisor


def _ceil_div(value: int, divisor: int) -> int:
    return (value + divisor - 1) // divisor


def _js_round(val: float) -> int:
    return math.floor(val + 0.5)


def _grid_tokens(grid_height: int, grid_width: int) -> int:
    return grid_height * (grid_width + 1) + 2


def _grid_cells(padded_length: int) -> int:
    return _ceil_div(_int_div(padded_length, PATCH_SIZE), DOWNSAMPLE_RATIO)


def _long_edge_dimensions(width: int, height: int, long_edge: int) -> tuple[int, int]:
    if long_edge >= max(width, height):
        return width, height
    if width >= height:
        return long_edge, max(1, _js_round(long_edge * height / width))
    return max(1, _js_round(long_edge * width / height)), long_edge


def _solve_resize_ratio(height: int, width: int, budget: int) -> _GridResize:
    aspect = height / width
    ideal_grid_width = math.sqrt((budget - 2) / aspect + 0.25) - 0.5
    ideal_grid_height = ideal_grid_width * aspect
    if ideal_grid_width < 1:
        solved_gw = 1
        solved_gh = _int_div(budget - 2, solved_gw + 1)
        best_width = solved_gw * CELL_SIZE
        best_height = solved_gh * CELL_SIZE
    elif ideal_grid_height < 1:
        solved_gh = 1
        solved_gw = _int_div(budget - 2, solved_gh) - 1
        best_width = solved_gw * CELL_SIZE
        best_height = solved_gh * CELL_SIZE
    else:
        solved_gw = math.trunc(ideal_grid_width)
        solved_gh = math.trunc(ideal_grid_height)
        scale = min(solved_gw * CELL_SIZE / width, solved_gh * CELL_SIZE / height)
        best_width = math.trunc(width * scale / PATCH_SIZE) * PATCH_SIZE
        best_height = math.trunc(height * scale / PATCH_SIZE) * PATCH_SIZE
    gh = _grid_cells(best_height)
    gw = _grid_cells(best_width)
    return _GridResize(
        grid_height=gh,
        grid_width=gw,
        best_height=best_height,
        best_width=best_width,
        num_tokens=_grid_tokens(gh, gw),
    )


def _safe_resize(height: int, width: int, padded_height: int, padded_width: int) -> _GridResize:
    gh = _grid_cells(padded_height)
    gw = _grid_cells(padded_width)
    nt = _grid_tokens(gh, gw)
    if nt <= MAX_IMAGE_TOKENS:
        return _GridResize(
            grid_height=gh,
            grid_width=gw,
            best_height=padded_height,
            best_width=padded_width,
            num_tokens=nt,
        )
    solved = _solve_resize_ratio(height, width, MAX_IMAGE_TOKENS)
    if solved.num_tokens > MAX_IMAGE_TOKENS:
        raise ValueError(f"deepseek image tokens: no grid fits token budget for {width}x{height}")
    return solved


def _resize_once(width: int, height: int) -> _GridResize:
    scaled_w = width
    scaled_h = height
    pixels = scaled_w * scaled_h
    if 0 < pixels < MIN_PIXELS:
        scale = math.sqrt(MIN_PIXELS / pixels)
        scaled_w = math.trunc(scaled_w * scale)
        scaled_h = math.trunc(scaled_h * scale)
    padded_w = _ceil_div(scaled_w, PATCH_SIZE) * PATCH_SIZE
    padded_h = _ceil_div(scaled_h, PATCH_SIZE) * PATCH_SIZE
    return _safe_resize(scaled_h, scaled_w, padded_h, padded_w)


def deepseek_request_image_dimensions(width: int, height: int) -> tuple[int, int]:
    """Compute aspect-preserving request image dimensions for DeepSeek V4.1 (`<= 4096` edge & `<= 1024` tokens).
    Small images are never enlarged.
    """
    w = max(1, int(width))
    h = max(1, int(height))
    if max(w, h) > REQUEST_IMAGE_MAX_DIMENSION:
        w, h = _long_edge_dimensions(w, h, REQUEST_IMAGE_MAX_DIMENSION)
    padded_w = _ceil_div(w, PATCH_SIZE) * PATCH_SIZE
    padded_h = _ceil_div(h, PATCH_SIZE) * PATCH_SIZE
    if _grid_tokens(_grid_cells(padded_h), _grid_cells(padded_w)) <= MAX_IMAGE_TOKENS:
        return w, h
    solved = _solve_resize_ratio(h, w, MAX_IMAGE_TOKENS)
    target_long = min(
        REQUEST_IMAGE_MAX_DIMENSION,
        solved.best_width if w >= h else solved.best_height,
    )
    return _long_edge_dimensions(w, h, target_long)


def deepseek_image_tokens(width: int, height: int) -> int:
    """Exact vision token count DeepSeek V4.1 charges for a request image of `(width, height)` (`<= 1024`)."""
    w = max(1, int(width))
    h = max(1, int(height))
    result = _resize_once(w, h)
    for _ in range(1, 10):
        nxt = _resize_once(result.best_width, result.best_height)
        if nxt == result:
            return result.num_tokens
        result = nxt
    return result.num_tokens


# --- Post-Completion Exact Settlement Rates (CNY) ---
# Pricing calibrated: 2026-12
VOLCENGINE_LLM_CNY_PER_MILLION: dict[str, dict[str, float]] = {
    "pro": {"input": 3.20, "cache_hit": 0.64, "output": 16.00},
    "lite": {"input": 0.60, "cache_hit": 0.12, "output": 3.60},
    "mini": {"input": 0.20, "cache_hit": 0.04, "output": 2.00},
}

# Pricing calibrated: 2026-12 (`volcengine:doubao-seed-evolving`)
DOUBAO_SEED_EVOLVING_CNY_PER_MILLION: dict[str, float] = {
    "input": 3.00,
    "audio_input": 45.00,
    "cache_hit": 0.15,
    "audio_cache_hit": 2.25,
    "output": 15.00,
}

# Pricing calibrated: 2026-12 (`dashscope:qwen3.8-omni-flash`)
DASHSCOPE_LLM_CNY_PER_MILLION: dict[str, dict[str, float]] = {
    "qwen3.8-omni-flash": {
        "input": 0.80,
        "multimodal_input": 6.00,
        "cache_hit": 0.16,
        "output": 2.40,
    },
    "default": {
        "input": 0.80,
        "multimodal_input": 6.00,
        "cache_hit": 0.16,
        "output": 2.40,
    },
}

# Pricing calibrated: 2026-12 (`minimax:MiniMax-M4`)
MINIMAX_LLM_CNY_PER_MILLION: dict[str, dict[str, float]] = {
    "minimax-m4": {
        "input": 5.00,
        "cache_hit": 0.30,
        "output": 20.00,
    },
    "default": {
        "input": 5.00,
        "cache_hit": 0.30,
        "output": 20.00,
    },
}

# Pricing calibrated: 2026-12 (Seedance 2.6 shares Ark flagship completion_tokens tariff)
SEEDANCE_CNY_PER_MILLION_TOKENS: dict[str, dict[str, float]] = {
    "2.6": {"no_video": 70.0, "with_video": 42.0},
    "2.5": {"no_video": 70.0, "with_video": 42.0},
    "2.5-flash": {"no_video": 37.0, "with_video": 22.0},
    "2.0": {"no_video": 46.0, "with_video": 28.0},
    "2.0-flash": {"no_video": 28.0, "with_video": 18.0},
    "1.5": {"no_video": 16.0, "with_video": 16.0, "no_audio": 8.0},
    "1.5-flash": {"no_video": 10.0, "with_video": 10.0, "no_audio": 5.0},
}

SEEDREAM_CNY_PER_IMAGE: dict[str, tuple[float, float]] = {
    # (standard <=2K rate, 4K rate)
    "5.5": (0.28, 0.35),
    "5.0-pro": (0.30, 0.38),
    "5.0-lite": (0.22, 0.30),
    "flash": (0.12, 0.18),
    "default": (0.25, 0.35),
}

# Pricing calibrated: 2026-12 (`dashscope:qwen-image-3.0-pro`, `dashscope:wan2.7-image-pro`)
DASHSCOPE_IMAGE_CNY_PER_IMAGE: dict[str, float] = {
    "qwen-image-3.0-pro": 0.50,
    "wan2.7-image-pro": 0.50,
    "default": 0.50,
}

HAPPYWAN_CNY_PER_SECOND: dict[str, dict[str, float]] = {
    "standard": {"480p": 0.30, "720p": 0.60, "1080p": 1.20},
    "prime": {"480p": 0.45, "720p": 0.90, "1080p": 1.80},
}

# Pricing calibrated: 2026-12 (`dashscope:wan3.0-video`, `dashscope:wan3.0-video-prime`, `dashscope:wan2.2-s2v`)
WAN3_VIDEO_CNY_PER_SECOND: dict[str, dict[str, float]] = HAPPYWAN_CNY_PER_SECOND
WAN22_S2V_CNY_PER_SECOND: dict[str, float] = {
    "480p": 0.52,
    "720p": 0.93,
}

# Pricing calibrated: 2026-12 (MiniMax Speech 2.8, Music 3.0, H3 & Hailuo 2.3)
MINIMAX_SPEECH_CNY_PER_1K_CHARS: dict[str, float] = {
    "speech-2.8-hd": 0.70,
    "speech-2.8-turbo": 0.40,
}
MINIMAX_SPEECH_ESTIMATE_FLOOR_CNY: float = 0.05
MINIMAX_MUSIC_CNY_PER_SONG: float = 0.80

MINIMAX_H3_CNY_PER_SECOND: dict[str, float] = {
    "480p": 0.35,
    "768p": 0.70,
    "720p": 0.70,
    "1080p": 1.40,
    "2k": 1.40,
}

MINIMAX_HAILUO_23_CNY_PER_CLIP: dict[str, dict[str, dict[int, float]]] = {
    "standard": {
        "768p": {6: 2.00, 10: 3.30},
        "1080p": {6: 3.50},
    },
    "fast": {
        "768p": {6: 1.40, 10: 2.30},
        "1080p": {6: 2.40},
    },
}

# Pricing calibrated: 2026-12 (Kling 3.0, Kling 3.0 Omni, Kling 4.5 Preview)
KLING_V3_CNY_PER_SECOND: dict[str, dict[str, float]] = {
    "v3": {
        "std": 0.48,
        "std_audio_add": 0.12,
        "pro": 0.80,
        "pro_audio_add": 0.15,
    },
    "v3_omni": {
        "std": 0.60,
        "std_audio_add": 0.12,
        "pro": 0.95,
        "pro_audio_add": 0.15,
    },
}

KLING_45_PREVIEW_CNY_PER_SECOND: dict[str, float] = {
    "480p": 0.11,
    "720p": 0.35,
    "1080p": 0.57,
}

SEED_AUDIO_CNY_PER_MINUTE: dict[str, float] = {
    "seed_audio_1_5": 1.00,
    "seed_audio_1_5_dubbing": 1.50,
    "seed_audio_1_0": 0.16,  # Aligns with estimate_generation_cost_cny (¥0.08 / 30s)
    "deepseek_tts": 0.16,    # Aligns with estimate_generation_cost_cny (¥0.08 / 30s)
    "default": 0.16,
    "dubbing": 1.50,
}

# Official Bailian & Volcengine ICL 2.0 Voice Cloning tariffs (CNY)
VOICE_ENROLL_CNY_PER_CALL: dict[str, float] = {
    "qwen-voice-enrollment": 0.01,  # ¥0.01 / enrollment call (cache hit = ¥0)
    "voice-enrollment": 0.0,
    "seed-icl-2.0": 0.0,
}

VOICE_CLONE_TTS_CNY_PER_10K_CHARS: dict[str, float] = {
    "cosyvoice-v3-flash": 1.00,                # ¥1.00 / 10k chars
    "cosyvoice-v3-plus": 2.00,                 # ¥2.00 / 10k chars
    "qwen3-tts-vc-realtime-2026-01-15": 1.60,  # ¥1.60 / 10k chars
    "qwen3-tts-vc-2026-01-22": 1.60,           # ¥1.60 / 10k chars (legacy alias)
    "seed-icl-2.0": 4.50,                      # ¥4.50 / 10k chars
}

VOICE_CLONE_TTS_CNY_PER_MINUTE: dict[str, float] = {
    "cosyvoice-v3-flash": 0.15,
    "cosyvoice-v3-plus": 0.30,
    "qwen3-tts-vc-realtime-2026-01-15": 0.24,
    "qwen3-tts-vc-2026-01-22": 0.24,
    "seed-icl-2.0": 0.45,
}

ASR_CNY_PER_SECOND = 1.80 / 3600.0  # ¥1.80 / hour


@dataclass(frozen=True)
class ActualCostBreakdown:
    cost_cny: float
    cost_basis: str  # exact_usage | estimated | zero | unknown
    pricing_detail: dict[str, Any]
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    billing_tokens: int = 0
    media_count: int = 0
    duration_sec: float | None = None


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return max(0, int(float(val)))
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
        return fv if math.isfinite(fv) and fv >= 0.0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_positive_float(val: Any) -> float | None:
    fv = _safe_float(val)
    return fv if (fv is not None and fv > 0.0) else None


def _first_positive_int(*vals: Any) -> int:
    for val in vals:
        iv = _safe_int(val, 0)
        if iv > 0:
            return iv
    return 0


def _extract_llm_token_counts(usage: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
    """Extract `(input_tokens, cache_read_tokens, output_tokens, reasoning_tokens, audio_in, audio_cache)`.

    Ensures `audio_input_tokens` (`prompt_tokens_details.audio_tokens`, `input_audio_tokens`,
    or `details.audio_tokens`) is subsetted out of `input_tokens` without double-billing!
    """
    in_tok = _safe_int(
        usage.get("input_tokens")
        if usage.get("input_tokens") is not None
        else usage.get("prompt_tokens")
    )
    out_tok = _safe_int(
        usage.get("output_tokens")
        if usage.get("output_tokens") is not None
        else usage.get("completion_tokens")
    )
    prompt_details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    details = usage.get("details") if isinstance(usage.get("details"), dict) else {}
    raw_audio_tok = _first_positive_int(
        usage.get("audio_input_tokens"),
        usage.get("input_audio_tokens"),
        usage.get("audio_tokens"),
        prompt_details.get("audio_tokens"),
        details.get("audio_tokens"),
        details.get("input_audio_tokens"),
    )
    if in_tok == 0 and raw_audio_tok > 0:
        in_tok = raw_audio_tok
    elif (
        0 < in_tok < raw_audio_tok
        and prompt_details.get("audio_tokens") is None
        and details.get("audio_tokens") is None
        and usage.get("input_audio_tokens") is None
    ):
        in_tok = in_tok + raw_audio_tok
    audio_in_tok = min(raw_audio_tok, in_tok)

    cache_tok = _first_positive_int(
        usage.get("cache_read_tokens"),
        usage.get("prompt_cache_hit_tokens"),
        prompt_details.get("cached_tokens"),
        details.get("cached_tokens"),
        details.get("cache_read_tokens"),
    )
    cached_details = prompt_details.get("cached_tokens_details")
    if not isinstance(cached_details, dict):
        cached_details = {}
    raw_audio_cache = _first_positive_int(
        usage.get("audio_cache_read_tokens"),
        usage.get("cache_audio_read_tokens"),
        prompt_details.get("cached_audio_tokens"),
        prompt_details.get("audio_cached_tokens"),
        cached_details.get("audio_tokens"),
        details.get("cached_audio_tokens"),
        details.get("audio_cached_tokens"),
        details.get("cache_audio_read_tokens"),
    )
    audio_cache_tok = min(raw_audio_cache, audio_in_tok)
    if cache_tok < audio_cache_tok:
        cache_tok = min(in_tok, audio_cache_tok)
    cache_tok = min(cache_tok, in_tok)

    comp_details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    if not isinstance(comp_details, dict):
        comp_details = {}
    reason_tok = _first_positive_int(
        usage.get("reasoning_tokens"),
        usage.get("output_reasoning_tokens"),
        comp_details.get("reasoning_tokens"),
        details.get("reasoning_tokens"),
        details.get("output_reasoning_tokens"),
    )
    return in_tok, cache_tok, out_tok, reason_tok, audio_in_tok, audio_cache_tok


def _extract_llm_video_input_tokens(usage: dict[str, Any], max_remaining: int) -> int:
    prompt_details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    details = usage.get("details") if isinstance(usage.get("details"), dict) else {}
    raw_vid_tok = _first_positive_int(
        usage.get("video_input_tokens"),
        usage.get("input_video_tokens"),
        usage.get("video_tokens"),
        prompt_details.get("video_tokens"),
        details.get("video_tokens"),
        details.get("input_video_tokens"),
    )
    return min(max(0, max_remaining), raw_vid_tok)


def _extract_llm_video_cache_tokens(usage: dict[str, Any], max_vid_tokens: int) -> int:
    prompt_details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    cached_details = prompt_details.get("cached_tokens_details")
    if not isinstance(cached_details, dict):
        cached_details = {}
    details = usage.get("details") if isinstance(usage.get("details"), dict) else {}
    raw_vid_cache = _first_positive_int(
        usage.get("video_cache_read_tokens"),
        usage.get("cache_video_read_tokens"),
        prompt_details.get("cached_video_tokens"),
        prompt_details.get("video_cached_tokens"),
        cached_details.get("video_tokens"),
        details.get("cached_video_tokens"),
        details.get("video_cached_tokens"),
    )
    return min(max(0, max_vid_tokens), raw_vid_cache)


def calculate_actual_cost_cny(
    *,
    category: str,
    provider: str,
    model_id: str,
    usage: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    status: str = "success",
    media_count: int = 0,
    duration_sec: float | None = None,
    now: datetime | None = None,
) -> ActualCostBreakdown:
    """Settle post-completion cost in CNY using exact vendor `usage` meters when available."""
    u = dict(usage) if isinstance(usage, dict) else {}
    p = dict(params) if isinstance(params, dict) else {}
    cat = (category or "").strip().lower()
    prov = (provider or "").strip().lower()
    mid = (model_id or "").strip().lower()
    prov_norm = (
        "volcengine"
        if prov in ("ark", "doubao")
        else ("dashscope" if prov == "bailian" else prov)
    )
    if ":" in mid:
        mid_prov, mid_bare = mid.split(":", 1)
        mid_prov_clean = mid_prov.strip()
        if not prov_norm:
            prov_norm = (
                "volcengine"
                if mid_prov_clean in ("ark", "doubao")
                else ("dashscope" if mid_prov_clean == "bailian" else mid_prov_clean)
            )
        model_spec = (
            f"volcengine:{mid_bare}"
            if mid_prov_clean in ("ark", "doubao")
            else (f"dashscope:{mid_bare}" if mid_prov_clean == "bailian" else mid)
        )
    else:
        model_spec = f"{prov_norm}:{mid}" if prov_norm else mid
    safe_caller_dur = _safe_positive_float(duration_sec)
    safe_media_count = _safe_int(media_count, 0)

    # 1. LLM / Agent / VLM / Polish — bill any consumed tokens even on partial/cancelled runs
    if cat in ("agent_chat", "text_gen", "vlm", "polish"):
        in_tok, cache_tok, out_tok, reason_tok, audio_in_tok, audio_cache_tok = (
            _extract_llm_token_counts(u)
        )
        is_deepseek_llm = prov_norm == "deepseek" or (not prov_norm and "deepseek" in mid)
        is_volc_llm = prov_norm == "volcengine" or (
            not prov_norm and any(k in mid for k in ("doubao", "seed-2", "seed-1", "seed-evolving"))
        )
        is_dashscope_llm = prov_norm == "dashscope" or (not prov_norm and "qwen" in mid)
        is_minimax_llm = prov_norm == "minimax" or (not prov_norm and "minimax" in mid)
        if in_tok > 0 or out_tok > 0:
            if is_deepseek_llm:
                peak = is_deepseek_peak_utc(now)
                key = normalize_deepseek_model_name(model_spec)
                rates = DEEPSEEK_CNY_PER_MILLION[key]
                idx = 1 if peak else 0
                uncached = max(0, in_tok - cache_tok)
                cost = calculate_deepseek_cost_cny(
                    model_spec,
                    input_tokens=in_tok,
                    cache_read_tokens=cache_tok,
                    output_tokens=out_tok,
                    now=now,
                )
                return ActualCostBreakdown(
                    cost_cny=cost,
                    cost_basis="exact_usage",
                    pricing_detail={
                        "meter": "deepseek_tokens",
                        "model_tier": key,
                        "window": "peak" if peak else "off_peak",
                        "cache_hit_rate_per_1m": rates["cache_hit"][idx],
                        "cache_miss_rate_per_1m": rates["cache_miss"][idx],
                        "output_rate_per_1m": rates["output"][idx],
                        "uncached_input_tokens": uncached,
                        "cache_read_tokens": cache_tok,
                        "output_tokens": out_tok,
                    },
                    input_tokens=in_tok,
                    cache_read_tokens=cache_tok,
                    output_tokens=out_tok,
                    reasoning_tokens=reason_tok,
                )

            if is_volc_llm and ("seed-evolving" in mid or "seed_evolving" in mid):
                non_audio_in = max(0, in_tok - audio_in_tok)
                eff_audio_cache = min(audio_in_tok, max(audio_cache_tok, cache_tok - non_audio_in))
                non_audio_cache = max(0, min(non_audio_in, cache_tok - eff_audio_cache))
                uncached_non_audio = max(0, non_audio_in - non_audio_cache)
                uncached_audio = max(0, audio_in_tok - eff_audio_cache)
                rates_se = DOUBAO_SEED_EVOLVING_CNY_PER_MILLION
                cost_se = round(
                    (uncached_non_audio / 1_000_000.0) * rates_se["input"]
                    + (non_audio_cache / 1_000_000.0) * rates_se["cache_hit"]
                    + (uncached_audio / 1_000_000.0) * rates_se["audio_input"]
                    + (eff_audio_cache / 1_000_000.0) * rates_se["audio_cache_hit"]
                    + (out_tok / 1_000_000.0) * rates_se["output"],
                    6,
                )
                return ActualCostBreakdown(
                    cost_cny=cost_se,
                    cost_basis="exact_usage",
                    pricing_detail={
                        "meter": "volcengine_seed_evolving_tokens",
                        "model_tier": "doubao-seed-evolving",
                        "input_rate_per_1m": rates_se["input"],
                        "audio_input_rate_per_1m": rates_se["audio_input"],
                        "cache_hit_rate_per_1m": rates_se["cache_hit"],
                        "audio_cache_hit_rate_per_1m": rates_se["audio_cache_hit"],
                        "output_rate_per_1m": rates_se["output"],
                        "uncached_input_tokens": uncached_non_audio,
                        "audio_input_tokens": uncached_audio,
                        "cache_read_tokens": non_audio_cache,
                        "audio_cache_read_tokens": eff_audio_cache,
                        "output_tokens": out_tok,
                    },
                    input_tokens=in_tok,
                    cache_read_tokens=non_audio_cache + eff_audio_cache,
                    output_tokens=out_tok,
                    reasoning_tokens=reason_tok,
                )

            if is_dashscope_llm:
                bare_ds_llm = mid.split(":", 1)[-1].strip() if ":" in mid else mid
                rates_ds = DASHSCOPE_LLM_CNY_PER_MILLION.get(
                    bare_ds_llm, DASHSCOPE_LLM_CNY_PER_MILLION["default"]
                )
                vid_in_tok = _extract_llm_video_input_tokens(u, max(0, in_tok - audio_in_tok))
                vid_cache_tok = _extract_llm_video_cache_tokens(u, vid_in_tok)
                mm_in_tok = min(in_tok, audio_in_tok + vid_in_tok)
                non_mm_in = max(0, in_tok - mm_in_tok)
                mm_cache = min(
                    mm_in_tok,
                    max(audio_cache_tok + vid_cache_tok, cache_tok - non_mm_in),
                )
                non_mm_cache = max(0, min(non_mm_in, cache_tok - mm_cache))
                uncached_mm = max(0, mm_in_tok - mm_cache)
                uncached_non_mm = max(0, non_mm_in - non_mm_cache)
                eff_cache_ds = mm_cache + non_mm_cache
                cost_ds = round(
                    (eff_cache_ds / 1_000_000.0) * rates_ds["cache_hit"]
                    + (uncached_non_mm / 1_000_000.0) * rates_ds["input"]
                    + (uncached_mm / 1_000_000.0) * rates_ds["multimodal_input"]
                    + (out_tok / 1_000_000.0) * rates_ds["output"],
                    6,
                )
                return ActualCostBreakdown(
                    cost_cny=cost_ds,
                    cost_basis="exact_usage",
                    pricing_detail={
                        "meter": "dashscope_tokens",
                        "rate_basis": "official_token_rate",
                        "model_tier": bare_ds_llm or "qwen3.8-omni-flash",
                        "input_rate_per_1m": rates_ds["input"],
                        "multimodal_input_rate_per_1m": rates_ds["multimodal_input"],
                        "cache_hit_rate_per_1m": rates_ds["cache_hit"],
                        "output_rate_per_1m": rates_ds["output"],
                        "uncached_input_tokens": uncached_non_mm,
                        "multimodal_input_tokens": uncached_mm,
                        "cache_read_tokens": eff_cache_ds,
                        "multimodal_cache_read_tokens": mm_cache,
                        "output_tokens": out_tok,
                    },
                    input_tokens=in_tok,
                    cache_read_tokens=eff_cache_ds,
                    output_tokens=out_tok,
                    reasoning_tokens=reason_tok,
                )

            if is_minimax_llm:
                bare_mm_llm = mid.split(":", 1)[-1].strip() if ":" in mid else mid
                rates_mm = MINIMAX_LLM_CNY_PER_MILLION.get(
                    bare_mm_llm, MINIMAX_LLM_CNY_PER_MILLION["default"]
                )
                uncached_mm_llm = max(0, in_tok - cache_tok)
                cost_mm = round(
                    (cache_tok / 1_000_000.0) * rates_mm["cache_hit"]
                    + (uncached_mm_llm / 1_000_000.0) * rates_mm["input"]
                    + (out_tok / 1_000_000.0) * rates_mm["output"],
                    6,
                )
                return ActualCostBreakdown(
                    cost_cny=cost_mm,
                    cost_basis="exact_usage",
                    pricing_detail={
                        "meter": "minimax_tokens",
                        "rate_basis": "official_token_rate",
                        "model_tier": bare_mm_llm or "MiniMax-M4",
                        "input_rate_per_1m": rates_mm["input"],
                        "cache_hit_rate_per_1m": rates_mm["cache_hit"],
                        "output_rate_per_1m": rates_mm["output"],
                        "uncached_input_tokens": uncached_mm_llm,
                        "cache_read_tokens": cache_tok,
                        "output_tokens": out_tok,
                    },
                    input_tokens=in_tok,
                    cache_read_tokens=cache_tok,
                    output_tokens=out_tok,
                    reasoning_tokens=reason_tok,
                )

            uncached = max(0, in_tok - cache_tok)
            if not is_volc_llm:
                # External / OpenAI-compatible LLMs have no exact official CNY tariff table;
                # preserve token counts without fabricating Volcengine Doubao charges.
                return ActualCostBreakdown(
                    cost_cny=0.0,
                    cost_basis="unknown",
                    pricing_detail={
                        "meter": f"{prov or 'external'}_tokens",
                        "note": "no_exact_pricing_table",
                        "uncached_input_tokens": uncached,
                        "cache_read_tokens": cache_tok,
                        "output_tokens": out_tok,
                    },
                    input_tokens=in_tok,
                    cache_read_tokens=cache_tok,
                    output_tokens=out_tok,
                    reasoning_tokens=reason_tok,
                )

            tier = (
                "mini"
                if any(k in mid for k in ("mini", "flash"))
                else ("lite" if "lite" in mid else "pro")
            )
            rates_v = VOLCENGINE_LLM_CNY_PER_MILLION[tier]
            cost = round(
                (cache_tok / 1_000_000.0) * rates_v["cache_hit"]
                + (uncached / 1_000_000.0) * rates_v["input"]
                + (out_tok / 1_000_000.0) * rates_v["output"],
                6,
            )
            return ActualCostBreakdown(
                cost_cny=cost,
                cost_basis="exact_usage",
                pricing_detail={
                    "meter": f"{prov or 'volcengine'}_tokens",
                    "model_tier": tier,
                    "input_rate_per_1m": rates_v["input"],
                    "cache_hit_rate_per_1m": rates_v["cache_hit"],
                    "output_rate_per_1m": rates_v["output"],
                    "uncached_input_tokens": uncached,
                    "cache_read_tokens": cache_tok,
                    "output_tokens": out_tok,
                },
                input_tokens=in_tok,
                cache_read_tokens=cache_tok,
                output_tokens=out_tok,
                reasoning_tokens=reason_tok,
            )
        if status != "success":
            return ActualCostBreakdown(cost_cny=0.0, cost_basis="zero", pricing_detail={"reason": status})
        if not (is_deepseek_llm or is_volc_llm or is_dashscope_llm or is_minimax_llm):
            return ActualCostBreakdown(
                cost_cny=0.0,
                cost_basis="unknown",
                pricing_detail={
                    "meter": f"{prov or 'external'}_tokens",
                    "note": "no_exact_pricing_table",
                },
            )
        est, _ = estimate_generation_cost_cny("text", model_spec, p)
        return ActualCostBreakdown(
            cost_cny=round(est, 6),
            cost_basis="estimated",
            pricing_detail={"meter": "text_estimate"},
        )

    # Non-LLM failed/cancelled calls incur zero cost UNLESS vendor explicitly returned billed usage
    # (e.g. Seedance/Seedream/HappyWan/MiniMax/Kling succeeded upstream and only storage persistence failed).
    extra_info_u = u.get("extra_info") if isinstance(u.get("extra_info"), dict) else {}
    has_explicit_vendor_usage = (
        any(
            _safe_int(u.get(k), 0) > 0
            for k in (
                "input_tokens",
                "output_tokens",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "generated_images",
                "image_count",
                "search_calls",
                "count",
                "characters",
                "usage_characters",
                "character_count",
                "text_words",
                "songs",
                "song_count",
            )
        )
        or _safe_int(extra_info_u.get("usage_characters") or extra_info_u.get("word_count"), 0) > 0
        or (_safe_float(extra_info_u.get("audio_length")) or 0.0) > 0.0
        or any(
            (_safe_float(u.get(k)) or 0.0) > 0.0
            for k in (
                "output_video_duration",
                "duration",
                "video_duration",
                "duration_ms",
                "final_duration_ms",
                "duration_sec",
                "audio_length",
            )
        )
    )
    if status != "success" and not has_explicit_vendor_usage:
        return ActualCostBreakdown(cost_cny=0.0, cost_basis="zero", pricing_detail={"reason": status})

    # 2. Web Search / Fetch & External BYOK MCP Connectors
    if cat == "mcp_tool":
        return ActualCostBreakdown(
            cost_cny=0.0,
            cost_basis="zero",
            pricing_detail={"meter": "external_mcp_byok"},
            media_count=safe_media_count,
        )

    if cat == "web_search":
        vendor_ws_cnt = _safe_int(u.get("search_calls") or u.get("count"), 0)
        ws_in_tok, _, ws_out_tok, _, _, _ = _extract_llm_token_counts(u)
        has_volc_ws_tokens = prov in ("volcengine", "ark") and (
            _safe_int(u.get("input_tokens"), 0) > 0
            or _safe_int(u.get("output_tokens"), 0) > 0
            or ws_in_tok > 0
            or ws_out_tok > 0
        )
        if status != "success" and vendor_ws_cnt <= 0 and not has_volc_ws_tokens:
            return ActualCostBreakdown(
                cost_cny=0.0,
                cost_basis="zero",
                pricing_detail={"reason": status},
                media_count=0,
            )
        cnt = vendor_ws_cnt if status != "success" else max(0, safe_media_count or vendor_ws_cnt)
        unit_cny = (
            VOLCENGINE_WEB_SEARCH_CNY_PER_CALL
            if prov in ("volcengine", "ark")
            else DEEPSEEK_TOOL_REQUEST_CNY
        )
        search_cost = round(cnt * unit_cny, 6)
        cost = search_cost
        ws_detail: dict[str, Any] = {
            "meter": "per_request",
            "unit_cny": unit_cny,
            "count": cnt,
        }
        if has_volc_ws_tokens:
            tok_bd = calculate_actual_cost_cny(
                category="text_gen",
                provider=provider,
                model_id=model_id,
                usage=u,
                status=status,
                now=now,
            )
            tok_cost = round(float(tok_bd.cost_cny or 0.0), 6)
            cost = round(cost + tok_cost, 6)
            ws_detail["search_cost_cny"] = search_cost
            ws_detail["token_cost_cny"] = tok_cost
            ws_detail["token_pricing"] = tok_bd.pricing_detail
            return ActualCostBreakdown(
                cost_cny=cost,
                cost_basis=(
                    "exact_usage"
                    if (cnt > 0 or tok_bd.cost_basis == "exact_usage")
                    else "zero"
                ),
                pricing_detail=ws_detail,
                input_tokens=tok_bd.input_tokens,
                cache_read_tokens=tok_bd.cache_read_tokens,
                output_tokens=tok_bd.output_tokens,
                reasoning_tokens=tok_bd.reasoning_tokens,
                billing_tokens=tok_bd.billing_tokens,
                media_count=cnt,
            )
        return ActualCostBreakdown(
            cost_cny=cost,
            cost_basis="exact_usage" if cnt > 0 else "zero",
            pricing_detail=ws_detail,
            media_count=cnt,
        )

    # 3. Image Generation (Volcengine Seedream / Alibaba Cloud Bailian Qwen-Image & Wan 2.7 Image)
    if cat == "image":
        is_dashscope_img = prov_norm == "dashscope" or any(
            k in mid for k in ("qwen-image", "wan2.7-image", "wan-2.7-image", "wanx", "z-image")
        )
        if is_dashscope_img:
            gen_imgs_ds = _safe_int(
                u.get("generated_images")
                if u.get("generated_images") is not None
                else (u.get("image_count") if u.get("image_count") is not None else u.get("count")),
                0,
            )
            out_tok_ds = _safe_int(u.get("output_tokens") or u.get("total_tokens"), 0)
            if status != "success" and gen_imgs_ds == 0:
                return ActualCostBreakdown(
                    cost_cny=0.0,
                    cost_basis="zero",
                    pricing_detail={"reason": status, "generated_images": 0},
                    billing_tokens=out_tok_ds,
                    media_count=0,
                )
            param_cnt_ds = max(1, _safe_int(p.get("image_count") or p.get("n"), 1))
            eff_count_ds = (
                gen_imgs_ds
                if gen_imgs_ds > 0
                else (safe_media_count if safe_media_count > 0 else param_cnt_ds)
            )
            bare_mid_ds = mid.split(":", 1)[-1].strip() if ":" in mid else mid
            unit_ds = DASHSCOPE_IMAGE_CNY_PER_IMAGE.get(
                bare_mid_ds, DASHSCOPE_IMAGE_CNY_PER_IMAGE["default"]
            )
            cost_ds_img = round(eff_count_ds * unit_ds, 6)
            return ActualCostBreakdown(
                cost_cny=cost_ds_img,
                cost_basis="exact_usage" if gen_imgs_ds > 0 else "estimated",
                pricing_detail={
                    "meter": "dashscope_images" if gen_imgs_ds > 0 else "dashscope_media_count",
                    "model_tier": bare_mid_ds or "dashscope_image",
                    "unit_cny_per_image": unit_ds,
                    "images": eff_count_ds,
                },
                billing_tokens=out_tok_ds,
                media_count=eff_count_ds,
            )

        gen_imgs = _safe_int(u.get("generated_images"), 0)
        out_tok = _safe_int(u.get("output_tokens") or u.get("total_tokens"), 0)
        if status != "success" and gen_imgs == 0:
            return ActualCostBreakdown(
                cost_cny=0.0,
                cost_basis="zero",
                pricing_detail={"reason": status, "generated_images": 0},
                billing_tokens=out_tok,
                media_count=0,
            )
        eff_count = gen_imgs if gen_imgs > 0 else max(1, safe_media_count)
        is_4k = _is_4k_image_size(p.get("size") or p.get("resolution") or "2K")
        if "flash" in mid:
            tier = "flash"
        elif "5-5" in mid or "5.5" in mid:
            tier = "5.5"
        elif "5-0-pro" in mid or "5.0-pro" in mid:
            tier = "5.0-pro"
        elif "5-0" in mid or "5.0" in mid:
            tier = "5.0-lite"
        else:
            tier = "default"
        unit = SEEDREAM_CNY_PER_IMAGE[tier][1 if is_4k else 0]
        cost = round(eff_count * unit, 6)
        return ActualCostBreakdown(
            cost_cny=cost,
            cost_basis="exact_usage" if gen_imgs > 0 else "estimated",
            pricing_detail={
                "meter": "generated_images" if gen_imgs > 0 else "media_count",
                "model_tier": tier,
                "resolution_4k": is_4k,
                "unit_cny_per_image": unit,
                "images": eff_count,
            },
            billing_tokens=out_tok,
            media_count=eff_count,
        )

    # 4. Video Generation (Kling / MiniMax / DashScope HappyWan & Wan 3.0 & Wan 2.2 S2V / Volcengine Seedance)
    if cat == "video":
        vendor_vid_dur = (
            _safe_positive_float(u.get("output_video_duration"))
            or _safe_positive_float(u.get("duration"))
            or _safe_positive_float(u.get("video_duration"))
            or _safe_positive_float(u.get("duration_sec"))
        )

        # 4a. Kuaishou Kling (`kling-v3`, `kling-v3-omni`, `kling-4.5-preview`)
        if prov_norm == "kling" or mid.startswith("kling"):
            if status != "success" and vendor_vid_dur is None:
                return ActualCostBreakdown(
                    cost_cny=0.0,
                    cost_basis="zero",
                    pricing_detail={"reason": status},
                )
            eff_dur_k = vendor_vid_dur if vendor_vid_dur is not None else safe_caller_dur
            v_cnt_k = max(1, _safe_int(u.get("video_count") or u.get("count"), 1))
            u_res_k = str(u.get("resolution") or "").strip().lower()
            p_res_k = str(p.get("resolution") or "720p").strip().lower()
            res_raw_k = u_res_k or p_res_k
            if "4.5" in mid or "4-5" in mid:
                mode_k45 = str(
                    u.get("kling_mode")
                    or u.get("mode")
                    or p.get("kling_mode")
                    or p.get("mode")
                    or ""
                ).strip().lower()
                is_draft_k45 = _coerce_bool(p.get("is_draft") if "is_draft" in p else p.get("draft"))
                if "480" in u_res_k:
                    res_bucket_k45 = "480p"
                elif any(k in u_res_k for k in ("1080", "2k", "4k")):
                    res_bucket_k45 = "1080p"
                elif "720" in u_res_k:
                    res_bucket_k45 = "720p"
                elif is_draft_k45 or "480" in p_res_k or mode_k45 == "draft":
                    res_bucket_k45 = "480p"
                elif mode_k45 == "std":
                    res_bucket_k45 = "720p"
                else:
                    res_bucket_k45 = "1080p"
                rate_k45 = KLING_45_PREVIEW_CNY_PER_SECOND[res_bucket_k45]
                if eff_dur_k and eff_dur_k > 0:
                    cost_k45 = round(eff_dur_k * rate_k45 * v_cnt_k, 6)
                    return ActualCostBreakdown(
                        cost_cny=cost_k45,
                        cost_basis="exact_usage" if vendor_vid_dur is not None else "estimated",
                        pricing_detail={
                            "meter": "kling_45_seconds"
                            if vendor_vid_dur is not None
                            else "kling_45_caller_duration",
                            "resolution": res_bucket_k45,
                            "rate_cny_per_sec": rate_k45,
                            "duration_sec": eff_dur_k,
                            "video_count": v_cnt_k,
                        },
                        media_count=v_cnt_k,
                        duration_sec=eff_dur_k,
                    )
                est_k45, _ = estimate_generation_cost_cny("video", model_spec, p)
                return ActualCostBreakdown(
                    cost_cny=round(est_k45, 6),
                    cost_basis="estimated",
                    pricing_detail={"meter": "kling_45_estimate"},
                    media_count=v_cnt_k,
                    duration_sec=safe_caller_dur,
                )

            variant_kv3 = "v3_omni" if "omni" in mid else "v3"
            mode_kv3 = _resolve_kling_v3_mode(p, res_raw_k, usage=u)
            sound_kv3 = _resolve_kling_sound_on(p, usage=u)
            rates_kv3 = KLING_V3_CNY_PER_SECOND[variant_kv3]
            rate_kv3 = rates_kv3[mode_kv3] + (
                rates_kv3[f"{mode_kv3}_audio_add"] if sound_kv3 else 0.0
            )
            if eff_dur_k and eff_dur_k > 0:
                cost_kv3 = round(eff_dur_k * rate_kv3 * v_cnt_k, 6)
                return ActualCostBreakdown(
                    cost_cny=cost_kv3,
                    cost_basis="exact_usage" if vendor_vid_dur is not None else "estimated",
                    pricing_detail={
                        "meter": "kling_v3_seconds"
                        if vendor_vid_dur is not None
                        else "kling_v3_caller_duration",
                        "variant": variant_kv3,
                        "mode": mode_kv3,
                        "sound_on": sound_kv3,
                        "rate_cny_per_sec": round(rate_kv3, 4),
                        "duration_sec": eff_dur_k,
                        "video_count": v_cnt_k,
                    },
                    media_count=v_cnt_k,
                    duration_sec=eff_dur_k,
                )
            est_kv3, _ = estimate_generation_cost_cny("video", model_spec, p)
            return ActualCostBreakdown(
                cost_cny=round(est_kv3, 6),
                cost_basis="estimated",
                pricing_detail={"meter": "kling_v3_estimate"},
                media_count=v_cnt_k,
                duration_sec=safe_caller_dur,
            )

        # 4b. MiniMax (`MiniMax-H3`, `MiniMax-Hailuo-2.3`, `MiniMax-Hailuo-2.3-Fast`)
        if prov_norm == "minimax" or any(
            k in mid for k in ("minimax-h3", "hailuo", "minimax-hailuo")
        ):
            if status != "success" and vendor_vid_dur is None:
                return ActualCostBreakdown(
                    cost_cny=0.0,
                    cost_basis="zero",
                    pricing_detail={"reason": status},
                )
            u_mm_meta = u.get("metadata") if isinstance(u.get("metadata"), dict) else {}
            eff_mm_mid = str(
                u.get("served_model") or u_mm_meta.get("served_model") or mid
            ).strip().lower()
            eff_dur_mm = vendor_vid_dur if vendor_vid_dur is not None else safe_caller_dur
            v_cnt_mm = max(1, _safe_int(u.get("video_count") or u.get("count"), 1))
            res_raw_mm = str(u.get("resolution") or p.get("resolution") or "768p").strip().lower()
            is_mm_h3 = "h3" in eff_mm_mid
            if not is_mm_h3 and any(
                k in eff_mm_mid for k in ("hailuo-2.3", "hailuo-2-3", "hailuo2.3")
            ):
                tier_h23 = "fast" if "fast" in eff_mm_mid else "standard"
                res_h23 = (
                    "1080p" if any(k in res_raw_mm for k in ("1080", "2k", "4k")) else "768p"
                )
                raw_sec_h23 = (
                    eff_dur_mm
                    if (eff_dur_mm is not None and eff_dur_mm > 0)
                    else float(_coerce_bounded_seconds(p.get("duration"), min_sec=6, max_sec=10, default_sec=6))
                )
                dur_h23 = 6 if res_h23 == "1080p" else (10 if raw_sec_h23 >= 8.0 else 6)
                clip_cny = MINIMAX_HAILUO_23_CNY_PER_CLIP[tier_h23][res_h23][dur_h23]
                return ActualCostBreakdown(
                    cost_cny=round(clip_cny * v_cnt_mm, 6),
                    cost_basis="exact_usage" if vendor_vid_dur is not None else "estimated",
                    pricing_detail={
                        "meter": "hailuo_23_clip",
                        "tier": tier_h23,
                        "resolution": res_h23,
                        "duration_bucket_sec": dur_h23,
                        "unit_cny_per_clip": clip_cny,
                        "video_count": v_cnt_mm,
                    },
                    media_count=v_cnt_mm,
                    duration_sec=eff_dur_mm or float(dur_h23),
                )

            if "480" in res_raw_mm or _coerce_bool(
                p.get("is_draft") if "is_draft" in p else p.get("draft")
            ):
                res_h3 = "480p"
            elif any(k in res_raw_mm for k in ("2k", "1080", "4k")):
                res_h3 = "2k"
            else:
                res_h3 = "768p"
            rate_h3 = MINIMAX_H3_CNY_PER_SECOND[res_h3]
            if eff_dur_mm and eff_dur_mm > 0:
                cost_h3 = round(eff_dur_mm * rate_h3 * v_cnt_mm, 6)
                return ActualCostBreakdown(
                    cost_cny=cost_h3,
                    cost_basis="exact_usage" if vendor_vid_dur is not None else "estimated",
                    pricing_detail={
                        "meter": "minimax_h3_seconds"
                        if vendor_vid_dur is not None
                        else "minimax_h3_caller_duration",
                        "resolution": res_h3,
                        "rate_cny_per_sec": rate_h3,
                        "duration_sec": eff_dur_mm,
                        "video_count": v_cnt_mm,
                    },
                    media_count=v_cnt_mm,
                    duration_sec=eff_dur_mm,
                )
            est_h3, _ = estimate_generation_cost_cny("video", model_spec, p)
            return ActualCostBreakdown(
                cost_cny=round(est_h3, 6),
                cost_basis="estimated",
                pricing_detail={"meter": "minimax_h3_estimate"},
                media_count=v_cnt_mm,
                duration_sec=safe_caller_dur,
            )

        # 4c. Alibaba Cloud Bailian (`wan2.2-s2v`, `wan3.0-video`, `wan3.0-video-prime`, `happywan`, `happywan-prime`)
        is_dashscope_vid = (
            prov_norm == "dashscope"
            or "happywan" in mid
            or "happy-wan" in mid
            or any(k in mid for k in ("wan3", "wan-3", "wan2.2-s2v", "wan-2.2-s2v"))
        )
        if is_dashscope_vid:
            if status != "success" and vendor_vid_dur is None:
                return ActualCostBreakdown(
                    cost_cny=0.0,
                    cost_basis="zero",
                    pricing_detail={"reason": status},
                )
            eff_dur = vendor_vid_dur if vendor_vid_dur is not None else safe_caller_dur
            v_cnt = max(1, _safe_int(u.get("video_count"), 1))
            vendor_sr = str(u.get("SR") or u.get("resolution") or "").strip().lower()
            if vendor_sr:
                res_raw = vendor_sr
            elif _coerce_bool(p.get("is_draft") if "is_draft" in p else p.get("draft")):
                res_raw = "480p"
            else:
                res_raw = str(p.get("resolution") or "720p").strip().lower()

            if any(k in mid for k in ("s2v", "wan2.2", "wan-2.2")):
                res_s2v = "480p" if "480" in res_raw else "720p"
                rate_s2v = WAN22_S2V_CNY_PER_SECOND[res_s2v]
                if eff_dur and eff_dur > 0:
                    cost_s2v = round(eff_dur * rate_s2v * v_cnt, 6)
                    is_exact_s2v = vendor_vid_dur is not None
                    return ActualCostBreakdown(
                        cost_cny=cost_s2v,
                        cost_basis="exact_usage" if is_exact_s2v else "estimated",
                        pricing_detail={
                            "meter": "wan22_s2v_seconds"
                            if is_exact_s2v
                            else "wan22_s2v_caller_duration",
                            "resolution": res_s2v,
                            "rate_cny_per_sec": rate_s2v,
                            "duration_sec": eff_dur,
                            "video_count": v_cnt,
                        },
                        media_count=v_cnt,
                        duration_sec=eff_dur,
                    )
                est_s2v, _ = estimate_generation_cost_cny("video", model_spec, p)
                return ActualCostBreakdown(
                    cost_cny=round(est_s2v, 6),
                    cost_basis="estimated",
                    pricing_detail={"meter": "wan22_s2v_estimate"},
                    media_count=1,
                    duration_sec=safe_caller_dur,
                )

            res_bucket = (
                "480p"
                if "480" in res_raw
                else ("1080p" if ("1080" in res_raw or "4k" in res_raw) else "720p")
            )
            u_meta = u.get("metadata") if isinstance(u.get("metadata"), dict) else {}
            p_meta = p.get("metadata") if isinstance(p.get("metadata"), dict) else {}
            served_model = str(
                u.get("served_model")
                or u_meta.get("served_model")
                or p.get("served_model")
                or p_meta.get("served_model")
                or ""
            ).strip().lower()
            requested_tier = "prime" if "prime" in mid else "standard"
            if served_model:
                tier = "prime" if "prime" in served_model else "standard"
            else:
                tier = requested_tier
            rate = WAN3_VIDEO_CNY_PER_SECOND[tier][res_bucket]
            is_wan3_family = "wan3" in mid or "wan-3" in mid
            meter_prefix = "wan3" if is_wan3_family else "happywan"
            if eff_dur and eff_dur > 0:
                cost = round(eff_dur * rate * v_cnt, 6)
                is_exact = vendor_vid_dur is not None
                detail_wan: dict[str, Any] = {
                    "meter": f"{meter_prefix}_seconds"
                    if is_exact
                    else f"{meter_prefix}_caller_duration",
                    "tier": tier,
                    "resolution": res_bucket,
                    "rate_cny_per_sec": rate,
                    "duration_sec": eff_dur,
                    "video_count": v_cnt,
                }
                if served_model:
                    detail_wan["served_model"] = served_model
                    detail_wan["requested_tier"] = requested_tier
                return ActualCostBreakdown(
                    cost_cny=cost,
                    cost_basis="exact_usage" if is_exact else "estimated",
                    pricing_detail=detail_wan,
                    media_count=v_cnt,
                    duration_sec=eff_dur,
                )
            est, _ = estimate_generation_cost_cny("video", model_spec, p)
            return ActualCostBreakdown(
                cost_cny=round(est, 6),
                cost_basis="estimated",
                pricing_detail={"meter": f"{meter_prefix}_estimate"},
                media_count=1,
                duration_sec=safe_caller_dur,
            )

        # 4d. Volcengine Seedance — officially metered by `usage.completion_tokens`
        comp_tok = _safe_int(u.get("completion_tokens") or u.get("total_tokens"), 0)
        if status != "success" and comp_tok <= 0:
            return ActualCostBreakdown(
                cost_cny=0.0,
                cost_basis="zero",
                pricing_detail={"reason": status},
            )
        tool_u = u.get("tool_usage") if isinstance(u.get("tool_usage"), dict) else {}
        ws_calls = _safe_int(tool_u.get("web_search") or u.get("web_search_calls"), 0)
        eff_dur = _safe_positive_float(u.get("duration")) or safe_caller_dur
        has_video_in = bool(
            p.get("reference_videos")
            or p.get("reference_video_urls")
            or _coerce_bool(p.get("video_input"))
            or str(p.get("omni_reference_task_type") or "").lower() in ("edit", "extend")
        )
        u_volc_meta = u.get("metadata") if isinstance(u.get("metadata"), dict) else {}
        eff_volc_mid = str(
            u.get("served_model") or u_volc_meta.get("served_model") or mid
        ).strip().lower()
        is_15 = any(
            k in eff_volc_mid for k in ("seedance-1-5", "seedance-1.5", "seedance1.5", "seedance1-5")
        )
        is_20 = any(
            k in eff_volc_mid for k in ("seedance-2-0", "seedance-2.0", "seedance2.0", "seedance2-0")
        )
        is_26 = any(
            k in eff_volc_mid for k in ("seedance-2-6", "seedance-2.6", "seedance2.6", "seedance2-6")
        )
        is_fast = any(k in eff_volc_mid for k in ("flash", "fast", "mini", "lite"))
        if is_15:
            tier_key = "1.5-flash" if is_fast else "1.5"
        elif is_20:
            tier_key = "2.0-flash" if is_fast else "2.0"
        elif is_26:
            tier_key = "2.6"
        else:
            tier_key = "2.5-flash" if is_fast else "2.5"
        tier_rates = SEEDANCE_CNY_PER_MILLION_TOKENS[tier_key]
        if is_15 and p.get("generate_audio") is not None and not _coerce_bool(p.get("generate_audio")):
            rate_per_1m = tier_rates["no_audio"]
        else:
            rate_per_1m = tier_rates["with_video" if has_video_in else "no_video"]
        if comp_tok > 0:
            tok_cost = (comp_tok / 1_000_000.0) * rate_per_1m
            ws_cost = ws_calls * VOLCENGINE_WEB_SEARCH_CNY_PER_CALL
            cost = round(tok_cost + ws_cost, 6)
            return ActualCostBreakdown(
                cost_cny=cost,
                cost_basis="exact_usage",
                pricing_detail={
                    "meter": "seedance_completion_tokens",
                    "model_tier": tier_key,
                    "has_video_input": has_video_in,
                    "rate_cny_per_1m_tokens": rate_per_1m,
                    "completion_tokens": comp_tok,
                    "web_search_calls": ws_calls,
                    "web_search_unit_cny": VOLCENGINE_WEB_SEARCH_CNY_PER_CALL,
                    "web_search_cost_cny": round(ws_cost, 6),
                },
                billing_tokens=comp_tok,
                media_count=max(1, safe_media_count),
                duration_sec=eff_dur,
            )
        est, _ = estimate_generation_cost_cny("video", model_spec, p)
        return ActualCostBreakdown(
            cost_cny=round(est, 6),
            cost_basis="estimated",
            pricing_detail={"meter": "seedance_estimate"},
            media_count=max(1, safe_media_count),
            duration_sec=eff_dur,
        )

    # 5a. Voice Cloning Enrollment (DashScope qwen-voice-enrollment / voice-enrollment / Volcengine ICL 2.0)
    if cat == "voice_enroll":
        if status != "success":
            return ActualCostBreakdown(
                cost_cny=0.0,
                cost_basis="zero",
                pricing_detail={"reason": status},
            )
        bare_enroll_mid = mid.split(":", 1)[-1] if ":" in mid else mid
        if "qwen-voice-enrollment" in bare_enroll_mid or "qwen3-tts" in bare_enroll_mid:
            enroll_key = "qwen-voice-enrollment"
        elif "voice-enrollment" in bare_enroll_mid or "cosyvoice" in bare_enroll_mid:
            enroll_key = "voice-enrollment"
        elif "seed-icl" in bare_enroll_mid:
            enroll_key = "seed-icl-2.0"
        else:
            enroll_key = bare_enroll_mid
        unit_cny = VOICE_ENROLL_CNY_PER_CALL.get(enroll_key, 0.0)
        return ActualCostBreakdown(
            cost_cny=round(unit_cny, 6),
            cost_basis="exact_usage" if enroll_key in VOICE_ENROLL_CNY_PER_CALL else "zero",
            pricing_detail={
                "meter": "voice_enroll_call",
                "model": enroll_key,
                "unit_cny": unit_cny,
            },
            media_count=max(1, safe_media_count),
            duration_sec=safe_caller_dur,
        )

    # 5. Audio Generation (MiniMax Speech & Music / Seed Audio 1.5 & 1.0 / DeepSeek TTS / Voice Cloning)
    if cat == "audio":
        extra_mm_aud = u.get("extra_info") if isinstance(u.get("extra_info"), dict) else {}
        raw_mm_len_ms = _safe_positive_float(u.get("audio_length")) or _safe_positive_float(
            extra_mm_aud.get("audio_length")
        )
        vendor_mm_dur = (
            _safe_positive_float(u.get("duration_sec"))
            or _safe_positive_float(u.get("duration"))
            or (
                round(_safe_positive_float(u.get("duration_ms")) / 1000.0, 3)  # type: ignore[operator]
                if _safe_positive_float(u.get("duration_ms")) is not None
                else None
            )
            or (round(raw_mm_len_ms / 1000.0, 3) if raw_mm_len_ms is not None else None)
        )
        eff_mm_dur = vendor_mm_dur if vendor_mm_dur is not None else safe_caller_dur

        if (
            "music-3" in mid
            or "music_3" in mid
            or (prov_norm == "minimax" and "music" in mid)
            or mid.startswith("music-")
        ):
            vendor_songs = _safe_int(
                u.get("songs") or u.get("song_count") or u.get("count"), 0
            )
            has_vendor_song_usage = vendor_songs > 0 or vendor_mm_dur is not None
            if status != "success" and not has_vendor_song_usage:
                return ActualCostBreakdown(
                    cost_cny=0.0,
                    cost_basis="zero",
                    pricing_detail={"reason": status},
                )
            eff_songs = vendor_songs if vendor_songs > 0 else max(1, safe_media_count)
            cost_music = round(eff_songs * MINIMAX_MUSIC_CNY_PER_SONG, 6)
            return ActualCostBreakdown(
                cost_cny=cost_music,
                cost_basis="exact_usage"
                if (has_vendor_song_usage or safe_media_count > 0)
                else "estimated",
                pricing_detail={
                    "meter": "minimax_music_songs",
                    "model_tier": "music-3.0",
                    "unit_cny_per_song": MINIMAX_MUSIC_CNY_PER_SONG,
                    "songs": eff_songs,
                },
                media_count=eff_songs,
                duration_sec=eff_mm_dur,
            )

        if (prov_norm == "minimax" and ("speech" in mid or not mid)) or any(
            k in mid for k in ("speech-2.8", "speech-2-", "speech-02")
        ):
            sp_tier = "speech-2.8-turbo" if "turbo" in mid else "speech-2.8-hd"
            rate_1k = MINIMAX_SPEECH_CNY_PER_1K_CHARS[sp_tier]
            vendor_mm_chars = _safe_int(
                u.get("characters")
                if u.get("characters") is not None
                else (
                    u.get("usage_characters")
                    if u.get("usage_characters") is not None
                    else (
                        u.get("character_count")
                        if u.get("character_count") is not None
                        else (
                            extra_mm_aud.get("usage_characters")
                            if extra_mm_aud.get("usage_characters") is not None
                            else extra_mm_aud.get("word_count")
                        )
                    )
                ),
                0,
            )
            if status != "success" and vendor_mm_chars <= 0:
                return ActualCostBreakdown(
                    cost_cny=0.0,
                    cost_basis="zero",
                    pricing_detail={"reason": status},
                )
            if vendor_mm_chars > 0:
                cost_sp = round((vendor_mm_chars / 1000.0) * rate_1k, 6)
                return ActualCostBreakdown(
                    cost_cny=cost_sp,
                    cost_basis="exact_usage",
                    pricing_detail={
                        "meter": "minimax_speech_characters",
                        "model_tier": sp_tier,
                        "characters": vendor_mm_chars,
                        "rate_cny_per_1k_chars": rate_1k,
                    },
                    media_count=max(1, safe_media_count),
                    duration_sec=eff_mm_dur,
                )
            text_mm_p = str(p.get("text") or p.get("prompt") or "").strip()
            if text_mm_p:
                cost_sp_est = round((len(text_mm_p) / 1000.0) * rate_1k, 6)
                return ActualCostBreakdown(
                    cost_cny=cost_sp_est,
                    cost_basis="estimated",
                    pricing_detail={
                        "meter": "minimax_speech_text_length",
                        "model_tier": sp_tier,
                        "characters": len(text_mm_p),
                        "rate_cny_per_1k_chars": rate_1k,
                    },
                    media_count=max(1, safe_media_count),
                    duration_sec=eff_mm_dur,
                )
            return ActualCostBreakdown(
                cost_cny=round(MINIMAX_SPEECH_ESTIMATE_FLOOR_CNY, 6),
                cost_basis="estimated",
                pricing_detail={
                    "meter": "minimax_speech_floor",
                    "model_tier": sp_tier,
                    "rate_cny_per_1k_chars": rate_1k,
                },
                media_count=max(1, safe_media_count),
                duration_sec=eff_mm_dur,
            )

        from app.providers.dashscope.audio import (
            is_dashscope_voice_clone_model,
            normalize_dashscope_audio_model_id,
        )
        from app.providers.volcengine.audio import (
            SEED_ICL_2_0_MODEL_ID,
            is_seed_audio_1_5_model,
            is_seed_icl_2_0_model,
        )

        is_vc_dashscope = is_dashscope_voice_clone_model(model_spec)
        is_vc_icl2 = is_seed_icl_2_0_model(model_spec)
        if is_vc_dashscope or is_vc_icl2:
            vc_tier = (
                SEED_ICL_2_0_MODEL_ID
                if is_vc_icl2
                else normalize_dashscope_audio_model_id(model_spec)
            )
            vendor_chars = _safe_int(
                u.get("characters")
                if u.get("characters") is not None
                else (
                    u.get("character_count")
                    if u.get("character_count") is not None
                    else u.get("text_words")
                ),
                0,
            )
            vendor_dur_sec_vc = (
                _safe_positive_float(u.get("duration_sec"))
                or _safe_positive_float(u.get("duration"))
                or (
                    round(_safe_positive_float(u.get("duration_ms")) / 1000.0, 3)  # type: ignore[operator]
                    if _safe_positive_float(u.get("duration_ms")) is not None
                    else None
                )
            )
            eff_dur_vc = vendor_dur_sec_vc if vendor_dur_sec_vc is not None else safe_caller_dur
            if status != "success" and vendor_chars <= 0 and vendor_dur_sec_vc is None:
                return ActualCostBreakdown(
                    cost_cny=0.0,
                    cost_basis="zero",
                    pricing_detail={"reason": status},
                )
            rate_10k = VOICE_CLONE_TTS_CNY_PER_10K_CHARS.get(vc_tier, 1.60)
            if vendor_chars > 0:
                cost_vc = round((vendor_chars / 10_000.0) * rate_10k, 6)
                return ActualCostBreakdown(
                    cost_cny=cost_vc,
                    cost_basis="exact_usage",
                    pricing_detail={
                        "meter": "voice_clone_characters",
                        "model_tier": vc_tier,
                        "characters": vendor_chars,
                        "rate_cny_per_10k_chars": rate_10k,
                    },
                    media_count=max(1, safe_media_count),
                    duration_sec=eff_dur_vc,
                )
            if eff_dur_vc and eff_dur_vc > 0:
                rate_min = VOICE_CLONE_TTS_CNY_PER_MINUTE.get(vc_tier, 0.24)
                cost_vc = round((eff_dur_vc / 60.0) * rate_min, 6)
                return ActualCostBreakdown(
                    cost_cny=cost_vc,
                    cost_basis="exact_usage" if vendor_dur_sec_vc is not None else "estimated",
                    pricing_detail={
                        "meter": "voice_clone_duration",
                        "model_tier": vc_tier,
                        "rate_cny_per_min": rate_min,
                        "duration_sec": eff_dur_vc,
                    },
                    media_count=max(1, safe_media_count),
                    duration_sec=eff_dur_vc,
                )
            est_vc, _ = estimate_generation_cost_cny("audio", model_spec, p)
            return ActualCostBreakdown(
                cost_cny=round(est_vc, 6),
                cost_basis="estimated",
                pricing_detail={"meter": "voice_clone_estimate", "model_tier": vc_tier},
                media_count=max(1, safe_media_count),
                duration_sec=eff_dur_vc,
            )

        is_sa15 = is_seed_audio_1_5_model(model_spec)
        vendor_dur_ms = _safe_positive_float(u.get("final_duration_ms")) or _safe_positive_float(
            u.get("duration_ms")
        )
        vendor_dur_sec = _safe_positive_float(u.get("duration_sec")) or _safe_positive_float(
            u.get("duration")
        )
        has_vendor_dur = vendor_dur_ms is not None or vendor_dur_sec is not None
        if status != "success" and not has_vendor_dur:
            return ActualCostBreakdown(
                cost_cny=0.0,
                cost_basis="zero",
                pricing_detail={"reason": status},
            )
        if vendor_dur_ms is not None:
            eff_dur: float | None = round(vendor_dur_ms / 1000.0, 3)
            meter_name = "audio_duration_ms"
        elif vendor_dur_sec is not None:
            eff_dur = round(vendor_dur_sec, 3)
            meter_name = "audio_duration_sec"
        else:
            eff_dur = safe_caller_dur
            meter_name = "audio_caller_duration"

        if eff_dur and eff_dur > 0:
            task_type = str(p.get("audio_task_type") or p.get("purpose") or "").strip().lower()
            has_dubbing_cfg = isinstance(p.get("dubbing_config"), dict) and bool(p.get("dubbing_config"))
            is_dub = is_sa15 and (
                task_type in ("dubbing", "dub", "translate_dub")
                or (not task_type and has_dubbing_cfg)
            )
            if is_sa15:
                audio_tier = "seed_audio_1_5"
                per_min = SEED_AUDIO_CNY_PER_MINUTE[
                    "seed_audio_1_5_dubbing" if is_dub else "seed_audio_1_5"
                ]
            elif prov == "deepseek" or (not prov and "deepseek" in mid):
                audio_tier = "deepseek_tts"
                per_min = SEED_AUDIO_CNY_PER_MINUTE["deepseek_tts"]
            else:
                audio_tier = "seed_audio_1_0"
                per_min = SEED_AUDIO_CNY_PER_MINUTE["seed_audio_1_0"]
            cost = round((eff_dur / 60.0) * per_min, 6)
            return ActualCostBreakdown(
                cost_cny=cost,
                cost_basis="exact_usage" if has_vendor_dur else "estimated",
                pricing_detail={
                    "meter": meter_name,
                    "model_tier": audio_tier,
                    "rate_cny_per_min": per_min,
                    "duration_sec": eff_dur,
                    "task_type": task_type or ("dubbing" if is_dub else "generate"),
                },
                media_count=max(1, safe_media_count),
                duration_sec=eff_dur,
            )
        est, _ = estimate_generation_cost_cny("audio", model_spec, p)
        return ActualCostBreakdown(
            cost_cny=round(est, 6),
            cost_basis="estimated",
            pricing_detail={"meter": "audio_estimate"},
            media_count=max(1, safe_media_count),
            duration_sec=eff_dur,
        )

    # 6. ASR (Speech Recognition)
    if cat == "asr":
        vendor_dur = _safe_positive_float(u.get("duration_sec"))
        if vendor_dur is None:
            ms_v = _safe_positive_float(u.get("duration_ms"))
            if ms_v is not None:
                vendor_dur = round(ms_v / 1000.0, 3)
        if vendor_dur is None:
            vendor_dur = _safe_positive_float(u.get("duration"))
        if status != "success" and vendor_dur is None:
            return ActualCostBreakdown(
                cost_cny=0.0,
                cost_basis="zero",
                pricing_detail={"reason": status},
            )
        eff_dur_asr = vendor_dur if vendor_dur is not None else (safe_caller_dur or 0.0)
        cost = round(eff_dur_asr * ASR_CNY_PER_SECOND, 6)
        basis = (
            "exact_usage"
            if (vendor_dur is not None and eff_dur_asr > 0)
            else ("estimated" if eff_dur_asr > 0 else "zero")
        )
        return ActualCostBreakdown(
            cost_cny=cost,
            cost_basis=basis,
            pricing_detail={
                "meter": "asr_seconds",
                "rate_cny_per_sec": round(ASR_CNY_PER_SECOND, 6),
                "duration_sec": eff_dur_asr,
            },
            duration_sec=eff_dur_asr if eff_dur_asr > 0 else None,
        )

    return ActualCostBreakdown(cost_cny=0.0, cost_basis="zero", pricing_detail={"meter": "unknown"})
