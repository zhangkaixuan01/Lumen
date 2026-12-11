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
        elif "4K" in size:
            unit = GENERATION_ESTIMATE_CNY["image:4k"]
        elif "1K" in size:
            unit = 0.18
        else:
            unit = GENERATION_ESTIMATE_CNY["image"]
        seq_opt = p.get("sequential_image_generation_options") or p.get("sequential_count")
        mult = 1
        if isinstance(seq_opt, dict) and seq_opt.get("max_images"):
            mult = max(1, min(10, int(seq_opt["max_images"])))
        elif isinstance(seq_opt, int):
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
        if "generate_audio" in p and not _coerce_bool(p.get("generate_audio")):
            base *= 0.85
        if is_audio_drive:
            base *= 1.15
        return round(base, 4), False
    if mod == "audio":
        from app.providers.volcengine.audio import is_seed_audio_1_5_model

        is_sa15 = is_seed_audio_1_5_model(model_spec)
        base_unit = 0.12 if is_sa15 else GENERATION_ESTIMATE_CNY["audio"]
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
            base_unit *= 2.5
        raw_aud_dur = p.get("duration") or p.get("estimated_duration")
        if raw_aud_dur is not None and str(raw_aud_dur).strip() != "":
            aud_dur = _coerce_duration_sec(raw_aud_dur, default=0)
            if aud_dur > 30:
                return round(base_unit * (aud_dur / 30.0), 4), False
        return round(base_unit, 4), False
    return 0.0, True


def estimate_tokens_from_text(text: str) -> int:
    if not text:
        return 0
    cjk = 0
    cjk_punct = 0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff":
            cjk += 1
        elif "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef":
            cjk_punct += 1
    other = len(text) - cjk - cjk_punct
    return max(1, int(cjk * 0.72 + cjk_punct * 0.95 + other * 0.30))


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
