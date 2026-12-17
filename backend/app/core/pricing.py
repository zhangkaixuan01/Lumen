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
        is_happywan = (
            "happywan" in mspec
            or "happy-wan" in mspec
            or mspec.startswith(("dashscope:", "bailian:"))
        )
        has_explicit_dur = p.get("duration") is not None and str(p.get("duration")).strip() != ""
        raw_audio_dur = (
            p.get("audio_drive_duration")
            or p.get("audio_duration")
            or p.get("estimated_duration")
        )
        is_audio_drive = bool(
            _coerce_bool(p.get("audio_drive"))
            or _coerce_bool(p.get("has_slot_audio_drive"))
            or p.get("reference_audios")
            or (raw_audio_dur is not None and str(raw_audio_dur).strip() != "")
        )
        if is_happywan:
            # Official Alibaba Cloud Bailian HappyWan CNY per-second rates (China Beijing):
            # happywan:       480P=0.30, 720P=0.60, 1080P=1.20
            # happywan-prime: 480P=0.45, 720P=0.90, 1080P=1.80
            is_prime = "prime" in mspec
            if has_explicit_dur:
                raw_d_str = str(p.get("duration")).strip()
                dur = 5 if raw_d_str == "-1" else max(2, min(45, _coerce_duration_sec(p.get("duration"), default=5)))
            elif raw_audio_dur is not None and str(raw_audio_dur).strip() != "":
                dur = max(2, min(45, _coerce_duration_sec(raw_audio_dur, default=5)))
            else:
                dur = 5
            if _coerce_bool(p.get("is_draft") if "is_draft" in p else p.get("draft")) or res_str == "480p":
                rate = 0.45 if is_prime else 0.30
            elif res_str in ("1080p", "4k"):
                rate = 1.80 if is_prime else 1.20
            else:
                rate = 0.90 if is_prime else 0.60
            return round(rate * dur, 4), False

        is_flash_vid = "flash" in mspec
        is_seedance_20 = (
            "seedance-2-0" in mspec
            or "seedance-2.0" in mspec
            or "seedance2.0" in mspec
            or "seedance2-0" in mspec
        )
        max_seedance_dur = 15 if is_seedance_20 else 30
        has_draft_upscale = bool(str(p.get("draft_task_id") or "").strip())
        is_draft_flag = _coerce_bool(p.get("is_draft") if "is_draft" in p else p.get("draft"))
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
VOLCENGINE_LLM_CNY_PER_MILLION: dict[str, dict[str, float]] = {
    "pro": {"input": 3.20, "cache_hit": 0.64, "output": 16.00},
    "lite": {"input": 0.60, "cache_hit": 0.12, "output": 3.60},
    "mini": {"input": 0.20, "cache_hit": 0.04, "output": 2.00},
}

SEEDANCE_CNY_PER_MILLION_TOKENS: dict[str, dict[str, float]] = {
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

HAPPYWAN_CNY_PER_SECOND: dict[str, dict[str, float]] = {
    "standard": {"480p": 0.30, "720p": 0.60, "1080p": 1.20},
    "prime": {"480p": 0.45, "720p": 0.90, "1080p": 1.80},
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


def _extract_llm_token_counts(usage: dict[str, Any]) -> tuple[int, int, int, int]:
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
    cache_tok = _safe_int(
        usage.get("cache_read_tokens")
        if usage.get("cache_read_tokens") is not None
        else (
            usage.get("prompt_cache_hit_tokens")
            if usage.get("prompt_cache_hit_tokens") is not None
            else prompt_details.get("cached_tokens")
        )
    )
    comp_details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    if not isinstance(comp_details, dict):
        comp_details = {}
    reason_tok = _safe_int(
        usage.get("reasoning_tokens")
        if usage.get("reasoning_tokens") is not None
        else comp_details.get("reasoning_tokens")
    )
    return in_tok, min(cache_tok, in_tok), out_tok, reason_tok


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
    prov_norm = "volcengine" if prov in ("ark", "doubao") else prov
    if ":" in mid:
        mid_prov, mid_bare = mid.split(":", 1)
        model_spec = (
            f"volcengine:{mid_bare}" if mid_prov.strip() in ("ark", "doubao") else mid
        )
    else:
        model_spec = f"{prov_norm}:{mid}" if prov_norm else mid
    safe_caller_dur = _safe_positive_float(duration_sec)
    safe_media_count = _safe_int(media_count, 0)

    # 1. LLM / Agent / VLM / Polish — bill any consumed tokens even on partial/cancelled runs
    if cat in ("agent_chat", "text_gen", "vlm", "polish"):
        in_tok, cache_tok, out_tok, reason_tok = _extract_llm_token_counts(u)
        is_deepseek_llm = prov == "deepseek" or (not prov and "deepseek" in mid)
        is_volc_llm = prov in ("volcengine", "ark", "doubao") or (
            not prov and any(k in mid for k in ("doubao", "seed-2", "seed-1"))
        )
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
        if not is_deepseek_llm and not is_volc_llm:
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
    # (e.g. Seedance/Seedream/HappyWan/Seed Audio succeeded upstream and only local/TOS persistence failed).
    has_explicit_vendor_usage = any(
        _safe_int(u.get(k), 0) > 0
        for k in (
            "completion_tokens",
            "total_tokens",
            "generated_images",
            "search_calls",
            "count",
            "characters",
            "character_count",
            "text_words",
        )
    ) or any(
        (_safe_float(u.get(k)) or 0.0) > 0.0
        for k in ("duration", "video_duration", "duration_ms", "final_duration_ms", "duration_sec")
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
        if status != "success" and vendor_ws_cnt <= 0:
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
        cost = round(cnt * unit_cny, 6)
        return ActualCostBreakdown(
            cost_cny=cost,
            cost_basis="exact_usage" if cnt > 0 else "zero",
            pricing_detail={"meter": "per_request", "unit_cny": unit_cny, "count": cnt},
            media_count=cnt,
        )

    # 3. Image Generation (Seedream)
    if cat == "image":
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

    # 4. Video Generation (Volcengine Seedance / DashScope HappyWan)
    if cat == "video":
        is_happywan = (
            prov in ("dashscope", "bailian")
            or "happywan" in mid
            or "happy-wan" in mid
        )
        if is_happywan:
            vendor_dur = _safe_positive_float(u.get("duration")) or _safe_positive_float(
                u.get("video_duration")
            )
            if status != "success" and vendor_dur is None:
                return ActualCostBreakdown(
                    cost_cny=0.0,
                    cost_basis="zero",
                    pricing_detail={"reason": status},
                )
            eff_dur = vendor_dur if vendor_dur is not None else safe_caller_dur
            v_cnt = max(1, _safe_int(u.get("video_count"), 1))
            vendor_sr = str(u.get("SR") or u.get("resolution") or "").strip().lower()
            if vendor_sr:
                res_raw = vendor_sr
            elif _coerce_bool(p.get("is_draft") if "is_draft" in p else p.get("draft")):
                res_raw = "480p"
            else:
                res_raw = str(p.get("resolution") or "720p").strip().lower()
            res_bucket = (
                "480p"
                if "480" in res_raw
                else ("1080p" if ("1080" in res_raw or "4k" in res_raw) else "720p")
            )
            tier = "prime" if "prime" in mid else "standard"
            rate = HAPPYWAN_CNY_PER_SECOND[tier][res_bucket]
            if eff_dur and eff_dur > 0:
                cost = round(eff_dur * rate * v_cnt, 6)
                is_exact = vendor_dur is not None
                return ActualCostBreakdown(
                    cost_cny=cost,
                    cost_basis="exact_usage" if is_exact else "estimated",
                    pricing_detail={
                        "meter": "happywan_seconds" if is_exact else "happywan_caller_duration",
                        "tier": tier,
                        "resolution": res_bucket,
                        "rate_cny_per_sec": rate,
                        "duration_sec": eff_dur,
                        "video_count": v_cnt,
                    },
                    media_count=v_cnt,
                    duration_sec=eff_dur,
                )
            est, _ = estimate_generation_cost_cny("video", model_spec, p)
            return ActualCostBreakdown(
                cost_cny=round(est, 6),
                cost_basis="estimated",
                pricing_detail={"meter": "happywan_estimate"},
                media_count=1,
                duration_sec=safe_caller_dur,
            )

        # Volcengine Seedance — officially metered by `usage.completion_tokens`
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
        is_15 = any(k in mid for k in ("seedance-1-5", "seedance-1.5", "seedance1.5", "seedance1-5"))
        is_20 = any(k in mid for k in ("seedance-2-0", "seedance-2.0", "seedance2.0", "seedance2-0"))
        is_fast = any(k in mid for k in ("flash", "fast", "mini", "lite"))
        if is_15:
            tier_key = "1.5-flash" if is_fast else "1.5"
        elif is_20:
            tier_key = "2.0-flash" if is_fast else "2.0"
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

    # 5. Audio Generation (Seed Audio 1.5 / Seed Audio 1.0 / DeepSeek TTS / Voice Cloning TTS)
    if cat == "audio":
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
