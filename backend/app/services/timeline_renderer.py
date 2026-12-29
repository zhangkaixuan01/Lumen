"""Multi-track FFmpeg renderer for Timeline Studio (`TimelineSpec v1`).

Pure synchronous core shared by the ARQ background worker (`render_timeline_job`) and
Agent Stage-B inline `edit_timeline(render=true)` execution.

Pipeline stages:
1. CFR per-clip normalize: video trim (`in_sec..out_sec`), `speed` (`setpts` + `atempo`),
   `hold_sec` freeze-frame pad (`tpad=stop_mode=clone` + `apad`), OR still-image Ken Burns /
   pan / shake motion via 2x-oversampled `zoompan` (without `-loop 1`), `anullsrc` stereo
   44.1 kHz fallback for silent/image clips, `scale+pad+setsar=1,fps={fps},format=yuv420p`,
   per-clip `volume_db` / `muted`, and per-side `fade_black` fades.
2. Stitching & transitions: lossless `concat -c copy` when no `xfade` transitions exist;
   otherwise probe actual normalized clip durations on disk, collapse zero-overlap runs,
   and run `xfade` + `acrossfade` in groups of <= 6 segments.
3. Multi-bus audio mix: native track (`keep` / `duck` / `mute`), voice bus (`atrim` /
   `afade` / `volume`, `adelay={ms}|{ms}` only when `ms > 0`), SFX bus pre-mixed in
   batches of <= 12 to intermediate float WAVs, BGM bus matching W1 loop semantics
   (`[in_sec, dur)` first pass, then full `[0, dur)` repeats, fades, optional
   `sidechaincompress` ducking keyed by voice bus or native audio), pre-limiter peak/clip
   inspection, master `alimiter=limit=0.95` (+ optional `loudnorm=I=-14:TP=-1.5:LRA=11`),
   and post-limiter `silencedetect` (>2s).
4. Subtitles: `libass` burn-in of proportionally-scaled UTF-8 `subs.ass` (`PlayResX`/`PlayResY`
   matching target frame, OS-aware CJK font, ASS escape safety & CJK punctuation/semantic wrapping)
   across 5 presets (`cinema_clean`, `classic_box`, `bold_short`, `bold_short_white`, `top_caption`).
"""

from __future__ import annotations

import functools
import math
import os
import re
import subprocess
import sys
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg

from app.services.image_studio import SubprocessCancelToken, run_ffmpeg_killable
from app.services.rough_cut import measured_video_spec, resolve_rough_cut_canvas_size
from app.services.subtitle_timing import validate_caption_body
from app.services.timeline_audio import native_duck_filter, tail_warnings
from app.services.timeline_spec import (
    MIN_CLIP_SEC,
    MIN_XFADE_SEC,
    XFADE_RATIO,
    XFADE_TRANSITIONS,
    MediaRefInfo,
    SubtitlePreset,
    TimelineSfxClip,
    TimelineSpec,
    TimelineSubtitleCue,
    TimelineVideoClip,
    TimelineVoiceClip,
    clamp_to_media,
    compute_timeline_layout,
    normalize_timeline_spec,
    resolve_timeline_anchors,
    serialize_cues_to_srt,
    validate_media_refs,
)

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_STREAM_RE = re.compile(r"Stream #\d+:\d+[^:]*:\s*(Audio|Video):([^\n]*)")
_VIDEO_DIM_RE = re.compile(r"\b(\d{2,5})x(\d{2,5})\b")
_DISPLAYMATRIX_ROT_RE = re.compile(
    r"display\s*matrix:\s*rotation\s+of\s+(-?\d+(?:\.\d+)?)\s*degrees",
    re.IGNORECASE,
)
_ROTATE_TAG_RE = re.compile(
    r"^\s*rotate\s*:\s*(-?\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_SIL_START_RE = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SIL_END_RE = re.compile(r"silence_end:\s*(-?[\d.]+)")
_PEAK_META_RE = re.compile(r"lavfi\.astats\.Overall\.Peak_level=(-?[\d.eE+-]+|inf|-inf|nan)", re.IGNORECASE)

_XFADE_FFMPEG_MAP: dict[str, str] = {
    "dissolve": "fade",
    "fadewhite": "fadewhite",
    "wipeleft": "wipeleft",
    "slideleft": "slideleft",
    "circleopen": "circleopen",
}

SUBTITLE_PRESET_STYLES: dict[SubtitlePreset, str] = {
    "cinema_clean": (
        "Fontsize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H40000000,"
        "BackColour=&H80000000,BorderStyle=1,Outline=1.6,Shadow=0.8,Alignment=2,MarginV=24"
    ),
    "classic_box": (
        "Fontsize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H80000000,"
        "BackColour=&H80000000,BorderStyle=3,Outline=1.2,Shadow=0,Alignment=2,MarginV=22"
    ),
    "bold_short": (
        "Fontsize=24,Bold=1,PrimaryColour=&H0038F0FF,OutlineColour=&H00000000,"
        "BackColour=&H60000000,BorderStyle=1,Outline=2.4,Shadow=1.0,Alignment=2,MarginV=36"
    ),
    "bold_short_white": (
        "Fontsize=24,Bold=1,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
        "BackColour=&H60000000,BorderStyle=1,Outline=2.4,Shadow=1.0,Alignment=2,MarginV=36"
    ),
    "top_caption": (
        "Fontsize=19,PrimaryColour=&H00FFFFFF,OutlineColour=&H30000000,"
        "BackColour=&H80000000,BorderStyle=1,Outline=1.5,Shadow=0.6,Alignment=8,MarginV=22"
    ),
}


@dataclass(frozen=True)
class _AssPresetSpec:
    base_font_size: float  # pixel height when min(target_w, target_h) == 1080
    bold: int  # ASS V4+ Styles: -1 = bold, 0 = normal
    primary_colour: str
    outline_colour: str
    back_colour: str
    border_style: int
    base_outline: float
    base_shadow: float
    alignment: int
    margin_v_ratio: float


_ASS_PRESETS: dict[SubtitlePreset, _AssPresetSpec] = {
    "cinema_clean": _AssPresetSpec(
        base_font_size=52.0,
        bold=0,
        primary_colour="&H00FFFFFF",
        outline_colour="&H40000000",
        back_colour="&H80000000",
        border_style=1,
        base_outline=3.2,
        base_shadow=1.6,
        alignment=2,
        margin_v_ratio=0.068,
    ),
    "classic_box": _AssPresetSpec(
        base_font_size=50.0,
        bold=0,
        primary_colour="&H00FFFFFF",
        outline_colour="&H80000000",
        back_colour="&H80000000",
        border_style=3,
        base_outline=6.0,
        base_shadow=0.0,
        alignment=2,
        margin_v_ratio=0.065,
    ),
    "bold_short": _AssPresetSpec(
        base_font_size=64.0,
        bold=-1,
        primary_colour="&H0038F0FF",
        outline_colour="&H00000000",
        back_colour="&H60000000",
        border_style=1,
        base_outline=5.2,
        base_shadow=2.2,
        alignment=2,
        margin_v_ratio=0.11,
    ),
    "bold_short_white": _AssPresetSpec(
        base_font_size=64.0,
        bold=-1,
        primary_colour="&H00FFFFFF",
        outline_colour="&H00000000",
        back_colour="&H60000000",
        border_style=1,
        base_outline=5.2,
        base_shadow=2.2,
        alignment=2,
        margin_v_ratio=0.11,
    ),
    "top_caption": _AssPresetSpec(
        base_font_size=48.0,
        bold=0,
        primary_colour="&H00FFFFFF",
        outline_colour="&H30000000",
        back_colour="&H80000000",
        border_style=1,
        base_outline=3.0,
        base_shadow=1.4,
        alignment=8,
        margin_v_ratio=0.065,
    ),
}

_CJK_CLOSING_PUNCT = frozenset("，。！？；：、）》」』”’.,!?;:)]}%~…—")
_CJK_OPENING_PUNCT = frozenset("（《「『“‘([{#")
_CLAUSE_MAJOR_PUNCT = frozenset("。！？!?；;")
_CLAUSE_MINOR_PUNCT = frozenset("，,、：:…—")
_CJK_BREAK_AFTER = frozenset("的了着过吗呢吧啊呀哦啦嘛哇和与跟把被给让在从向到为")
_CJK_BREAK_BEFORE = frozenset("但可而并却就才也都还再把被给让在从向到为和与跟")
_LATIN_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9_'-]")
_ASS_HIGHLIGHT_RE = re.compile(r"\*\*([^\*\r\n]{1,200}?)\*\*")
_IMAGE_OVERSAMPLE_MAX_DIM = 2560

_MAX_XFADE_GROUP = 6
_MAX_AUDIO_MIX_BATCH = 12
_UNEXPECTED_SILENCE_MIN_SEC = 2.0
_DB_FLOOR = -90.0


@functools.lru_cache(maxsize=1)
def _select_cjk_subtitle_font() -> str:
    """Detect an installed OS-appropriate CJK font family name for `libass`."""
    if sys.platform == "win32":
        fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        win_candidates = (
            ("Microsoft YaHei", ("msyh.ttc", "msyh.ttf", "msyhbd.ttc")),
            ("SimHei", ("simhei.ttf",)),
            ("SimSun", ("simsun.ttc", "simsun.ttf")),
        )
        for family, files in win_candidates:
            if any((fonts_dir / fn).is_file() for fn in files):
                return family
        return "Microsoft YaHei"

    if sys.platform == "darwin":
        mac_dirs = (Path("/System/Library/Fonts"), Path("/Library/Fonts"))
        if any((d / "PingFang.ttc").is_file() for d in mac_dirs):
            return "PingFang SC"
        return "Hiragino Sans GB"

    # Linux / Unix: query fontconfig first when available
    linux_priority = (
        "Noto Sans CJK SC",
        "Noto Sans SC",
        "Source Han Sans SC",
        "WenQuanYi Micro Hei",
        "WenQuanYi Zen Hei",
        "Droid Sans Fallback",
        "DejaVu Sans",
    )
    try:
        proc = subprocess.run(
            ["fc-list", ":", "family"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            installed: set[str] = set()
            for ln in proc.stdout.splitlines():
                for fam in ln.split(","):
                    clean = fam.strip()
                    if clean:
                        installed.add(clean)
            for cand in linux_priority:
                if cand in installed:
                    return cand
    except Exception:
        pass
    return "Noto Sans CJK SC"


def _char_visual_width(ch: str) -> float:
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 1.0
    if ch == " ":
        return 0.35
    if ch in ".,!?;:'\"()[]-_/|":
        return 0.4
    if ch.isupper() or ch.isdigit():
        return 0.62
    return 0.55


def _text_visual_width(s: str) -> float:
    cleaned = _ASS_HIGHLIGHT_RE.sub(r"\1", s) if "**" in s else s
    return sum(_char_visual_width(ch) for ch in cleaned)


def _is_cjk_ideograph(ch: str) -> bool:
    code = ord(ch)
    return (0x4E00 <= code <= 0x9FFF) or (0x3400 <= code <= 0x4DBF)


def _is_latin_word_char(ch: str) -> bool:
    return bool(_LATIN_WORD_CHAR_RE.match(ch))


def _wrap_single_cjk_line(line: str, max_visual_units: float) -> list[str]:
    """Break one paragraph line into visually balanced lines <= `max_visual_units` without splitting
    2-char Chinese words or overflowing long Latin tokens."""
    para = line.strip()
    if not para:
        return []
    max_w = max(4.0, float(max_visual_units))
    out_lines: list[str] = []
    remaining = para

    for _ in range(64):
        remaining = remaining.strip()
        if "****" in remaining:
            remaining = remaining.replace("****", "").strip()
        if not remaining:
            break
        n = len(remaining)
        hi_delim_idxs: set[int] = set()
        hi_spans: list[tuple[int, int]] = []
        if "**" in remaining:
            for hm in _ASS_HIGHLIGHT_RE.finditer(remaining):
                ms, me = hm.start(), hm.end()
                hi_delim_idxs.update((ms, ms + 1, me - 2, me - 1))
                hi_spans.append((ms, me))
        pw: list[float] = [0.0] * (n + 1)
        for i, ch in enumerate(remaining):
            w_ch = 0.0 if i in hi_delim_idxs else _char_visual_width(ch)
            pw[i + 1] = pw[i] + w_ch
        tot = pw[n]
        if tot <= max_w + 1e-6 or n <= 1:
            out_lines.append(remaining)
            break

        n_lines = max(2, math.ceil(tot / max_w))
        target_w = min(max_w, tot / n_lines)

        # Collect candidate split indices `k` where `remaining[:k]` fits within `max_w`
        best_k: int | None = None
        best_score = -1e9
        max_fit_k = 1
        for k in range(1, n):
            if pw[k] <= max_w + 1e-6:
                max_fit_k = k
            else:
                break

        for k in range(1, max_fit_k + 1):
            # Never split inside a `**` delimiter token or right between `**` and its inner text
            if hi_spans and any(k in (ms + 1, ms + 2, me - 2, me - 1) for ms, me in hi_spans):
                continue
            if hi_spans and any(
                ms + 2 < k < me - 2 and (not remaining[ms + 2 : k].strip() or not remaining[k : me - 2].strip())
                for ms, me in hi_spans
            ):
                continue

            li = k - 1
            while li >= 0 and li in hi_delim_idxs:
                li -= 1
            ri = k
            while ri < n and ri in hi_delim_idxs:
                ri += 1
            if li < 0 or ri >= n:
                continue
            left_ch = remaining[li]
            right_ch = remaining[ri]

            # Never split inside an ASCII/Latin word when scoring normal breaks
            if _is_latin_word_char(left_ch) and _is_latin_word_char(right_ch):
                continue
            # Avoid starting a line with closing punctuation or ending with opening bracket
            if right_ch in _CJK_CLOSING_PUNCT:
                continue
            if left_ch in _CJK_OPENING_PUNCT:
                continue

            left_w = pw[k]
            right_w = tot - left_w
            score = -abs(left_w - target_w) * 1.4
            if any(ms + 2 < k < me - 2 for ms, me in hi_spans):
                score -= 22.0

            # Strongly prefer keeping a 2-line sentence on 2 lines instead of spilling into 3
            if n_lines == 2 and right_w > max_w + 1e-6:
                score -= 20.0

            # Avoid single-character orphans at line start or tail
            if left_w < 1.8:
                score -= 12.0
            if right_w < 1.8:
                score -= 15.0

            if left_ch in _CLAUSE_MAJOR_PUNCT:
                score += 14.0
            elif left_ch in _CLAUSE_MINOR_PUNCT:
                score += 11.0
            elif left_ch.isspace() or right_ch.isspace():
                score += 9.0
            elif _is_cjk_ideograph(left_ch) != _is_cjk_ideograph(right_ch):
                score += 4.5
            else:
                if left_ch in _CJK_BREAK_AFTER and ri <= n - 2:
                    score += 3.5
                if right_ch in _CJK_BREAK_BEFORE and li >= 1:
                    score += 3.5
                if _is_cjk_ideograph(left_ch) and _is_cjk_ideograph(right_ch):
                    # Respect 2-char Chinese word rhythm within contiguous CJK spans
                    run_left = 0
                    j = li
                    while j >= 0 and _is_cjk_ideograph(remaining[j]):
                        run_left += 1
                        j -= 1
                    run_right = 0
                    j = ri
                    while j < n and _is_cjk_ideograph(remaining[j]):
                        run_right += 1
                        j += 1
                    if run_left == 1 or run_right == 1:
                        score -= 8.0
                    elif run_left % 2 == 0:
                        score += 2.5

            if score > best_score:
                best_score = score
                best_k = k

        # Fallback: ultra-long Latin word or punctuation-bound run -> hard break cleanly at `max_fit_k`
        if best_k is None or (pw[best_k] < max_w * 0.25 and max_fit_k > best_k and best_score < -8.0):
            best_k = max(1, max_fit_k)

        # Ensure `best_k` (including from hard-break fallback) never lands inside `**` or on empty inner edge
        for ms, me in hi_spans:
            if best_k in (ms + 1, ms + 2):
                if ms >= 1:
                    best_k = ms
                else:
                    best_k = min(n - 1, ms + 3)
            if best_k in (me - 2, me - 1):
                if me < n and pw[me] <= max_w + 1e-6:
                    best_k = me
                elif me - 3 > ms + 2:
                    best_k = me - 3
                elif ms >= 1:
                    best_k = ms

        active_span = next(
            ((ms, me) for ms, me in hi_spans if ms + 2 < best_k < me - 2),
            None,
        )
        if active_span is not None:
            ms, me = active_span
            inner_left = remaining[ms + 2 : best_k].strip()
            inner_right = remaining[best_k : me - 2].strip()
            if inner_left and inner_right:
                left_part = f"{remaining[:best_k].rstrip()}**"
                right_part = f"**{remaining[best_k:].lstrip()}"
            elif not inner_left and inner_right:
                left_part = remaining[:ms].rstrip()
                right_part = f"**{remaining[best_k:].lstrip()}"
            elif inner_left and not inner_right:
                left_part = f"{remaining[:best_k].rstrip()}**"
                right_part = remaining[me:].lstrip()
            else:
                left_part = remaining[:ms].rstrip()
                right_part = remaining[me:].lstrip()
        else:
            left_part = remaining[:best_k].rstrip()
            right_part = remaining[best_k:].lstrip()

        left_part = left_part.replace("****", "").strip()
        right_part = right_part.replace("****", "").strip()
        if not left_part:
            if right_part:
                out_lines.append(right_part)
            break
        out_lines.append(left_part)
        remaining = right_part

    return out_lines


def _wrap_cjk_subtitle_text(text: str, max_visual_units: float) -> str:
    """Wrap subtitle text cleanly for CJK & mixed Latin lines without splitting 2-char words."""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    wrapped_all: list[str] = []
    for para in raw.split("\n"):
        cleaned = para.strip()
        if not cleaned:
            continue
        wrapped_all.extend(_wrap_single_cjk_line(cleaned, max_visual_units))
    return "\n".join(wrapped_all)


def _escape_ass_text(text: str) -> str:
    """Escape ASS override control characters (`\\`, `{`, `}`) and turn newlines into `\\N`."""
    escaped = text.replace("\\", "\\\u2060").replace("{", r"\{").replace("}", r"\}")
    return escaped.replace("\n", r"\N")


def _format_ass_text_with_highlights(
    raw_text: str,
    style_preset: str = "cinema_clean",
) -> str:
    """Escape ASS text and convert inline `**重点词**` spans into primary-color ASS overrides."""
    if not raw_text:
        return ""
    if "****" in raw_text:
        raw_text = raw_text.replace("****", "")
    preset_key = str(style_preset or "cinema_clean").strip().lower()
    style = _ASS_PRESETS.get(preset_key, _ASS_PRESETS["cinema_clean"])  # type: ignore[arg-type]
    base_primary = style.primary_colour if style.primary_colour.endswith("&") else f"{style.primary_colour}&"
    hi_color = "&H00FFFFFF&" if preset_key == "bold_short" else "&H004DE1FF&"
    parts: list[str] = []
    last_idx = 0
    for m in _ASS_HIGHLIGHT_RE.finditer(raw_text):
        if m.start() > last_idx:
            parts.append(_escape_ass_text(raw_text[last_idx : m.start()]))
        inner_escaped = _escape_ass_text(m.group(1))
        parts.append(f"{{\\1c{hi_color}}}{inner_escaped}{{\\1c{base_primary}}}")
        last_idx = m.end()
    if last_idx < len(raw_text):
        parts.append(_escape_ass_text(raw_text[last_idx:]))
    return "".join(parts)


_escape_ass_text_with_highlights = _format_ass_text_with_highlights


def _format_ass_ts(sec: float) -> str:
    total_cs = max(0, int(round(max(0.0, float(sec)) * 100)))
    hours, rem = divmod(total_cs, 360_000)
    minutes, rem = divmod(rem, 6_000)
    seconds, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{cs:02d}"


def _build_ass_subtitle_file(
    cues: Iterable[TimelineSubtitleCue],
    *,
    preset: SubtitlePreset,
    target_w: int,
    target_h: int,
    font_name: str | None = None,
) -> str:
    """Generate a proportionally-scaled UTF-8 ASS v4+ script matching `(target_w, target_h)`."""
    style = _ASS_PRESETS.get(preset, _ASS_PRESETS["cinema_clean"])
    eff_w = max(64, int(target_w))
    eff_h = max(64, int(target_h))
    short_side = float(min(eff_w, eff_h))
    scale = short_side / 1080.0

    raw_font_size = max(14.0, style.base_font_size * scale)
    font_size = max(14, int(round(raw_font_size)))
    outline = round(max(0.0, style.base_outline * scale), 2)
    shadow = round(max(0.0, style.base_shadow * scale), 2)
    margin_lr = max(16, int(round(eff_w * 0.045)))
    margin_v = max(12, int(round(eff_h * style.margin_v_ratio)))
    eff_font = (font_name or "").strip() or _select_cjk_subtitle_font()

    usable_w = max(float(raw_font_size * 6.0), float(eff_w - 2 * margin_lr))
    max_visual_units = min(22.0, max(8.0, (usable_w / raw_font_size) * 0.92))

    header_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {eff_w}",
        f"PlayResY: {eff_h}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
            "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
            "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
        ),
        (
            f"Style: Default,{eff_font},{font_size},{style.primary_colour},&H000000FF,"
            f"{style.outline_colour},{style.back_colour},{style.bold},0,0,0,100,100,0,0,"
            f"{style.border_style},{outline:g},{shadow:g},{style.alignment},"
            f"{margin_lr},{margin_lr},{margin_v},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    sorted_cues = sorted(cues, key=lambda c: (c.start_sec, c.end_sec))
    event_lines: list[str] = []
    for cue in sorted_cues:
        raw_txt = (cue.text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not raw_txt:
            continue
        start_ts = _format_ass_ts(cue.start_sec)
        end_ts = _format_ass_ts(max(cue.end_sec, cue.start_sec + 0.05))

        # Keep single short sentences (up to ~15% over width, no internal clause punctuation) on one
        # clean line with a slight proportional font shrink instead of an awkward orphan wrap.
        shrink_prefix = ""
        if "\n" not in raw_txt:
            raw_w = _text_visual_width(raw_txt)
            has_inner_punct = any(ch in _CLAUSE_MAJOR_PUNCT or ch in _CLAUSE_MINOR_PUNCT for ch in raw_txt[:-1])
            if max_visual_units < raw_w <= max_visual_units * 1.15 and not has_inner_punct:
                shrunk_px = max(12, int(round(font_size * (max_visual_units / raw_w))))
                shrink_prefix = f"{{\\fs{shrunk_px}}}"
                wrapped = raw_txt
            else:
                wrapped = _wrap_cjk_subtitle_text(raw_txt, max_visual_units)
        else:
            wrapped = _wrap_cjk_subtitle_text(raw_txt, max_visual_units)

        if not wrapped:
            continue
        ass_txt = shrink_prefix + _format_ass_text_with_highlights(wrapped, preset)
        event_lines.append(f"Dialogue: 0,{start_ts},{end_ts},Default,,0,0,0,,{ass_txt}")

    return "\n".join([*header_lines, *event_lines]) + "\n"


class TimelineRenderCancelled(Exception):
    """Raised when `cancel_token` is cancelled before or during FFmpeg execution."""


@dataclass
class TimelineRenderResult:
    path: Path
    duration_sec: float
    width: int
    height: int
    ratio: str
    qc: dict[str, Any]


@dataclass
class _ProbedMedia:
    has_audio: bool
    has_video: bool
    duration_sec: float
    width: int
    height: int


def _check_cancel(cancel_token: SubprocessCancelToken | None) -> None:
    if cancel_token is not None and cancel_token.cancelled:
        raise TimelineRenderCancelled("时间轴渲染已取消")


def _emit_progress(
    progress_cb: Callable[[int, str], None] | None,
    pct: int,
    stage: str,
) -> None:
    if progress_cb is None:
        return
    try:
        progress_cb(max(0, min(100, int(pct))), stage)
    except Exception:
        pass


def _run_ffmpeg_checked(
    cmd: list[str],
    *,
    stage_label: str,
    cancel_token: SubprocessCancelToken | None,
    cwd: str | None = None,
    timeout: float = 240.0,
    allow_nonzero: bool = False,
) -> subprocess.CompletedProcess[Any]:
    _check_cancel(cancel_token)
    try:
        proc = run_ffmpeg_killable(
            cmd,
            cwd=cwd,
            timeout=timeout,
            cancel_token=cancel_token,
        )
    except subprocess.TimeoutExpired as exc:
        if cancel_token is not None and cancel_token.cancelled:
            raise TimelineRenderCancelled("时间轴渲染已取消") from exc
        raise RuntimeError(f"{stage_label}超时，请减少片段数量或时长后重试") from exc
    _check_cancel(cancel_token)
    if not allow_nonzero and proc.returncode != 0:
        err_tail = (proc.stderr or "").strip()[-320:]
        raise RuntimeError(f"{stage_label}失败：{err_tail}")
    return proc


def _probe_media_sync(
    ffmpeg_exe: str,
    path: Path,
    cancel_token: SubprocessCancelToken | None,
) -> _ProbedMedia:
    proc = _run_ffmpeg_checked(
        [ffmpeg_exe, "-hide_banner", "-i", str(path)],
        stage_label="探测媒体信息",
        cancel_token=cancel_token,
        timeout=30.0,
        allow_nonzero=True,
    )
    stderr = proc.stderr or ""
    dur = 0.0
    m = _DURATION_RE.search(stderr)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    has_audio = False
    has_video = False
    vw, vh = 0, 0
    for kind, rest in _STREAM_RE.findall(stderr):
        if kind == "Audio":
            has_audio = True
        elif "attached pic" not in rest:
            has_video = True
            if vw == 0 and vh == 0:
                dm = _VIDEO_DIM_RE.search(rest)
                if dm:
                    vw, vh = int(dm.group(1)), int(dm.group(2))
    if vw > 0 and vh > 0:
        m_rot = _DISPLAYMATRIX_ROT_RE.search(stderr) or _ROTATE_TAG_RE.search(stderr)
        if m_rot:
            try:
                rot_deg = int(round(float(m_rot.group(1)))) % 360
                if rot_deg in (90, 270):
                    vw, vh = vh, vw
            except Exception:
                pass
    return _ProbedMedia(
        has_audio=has_audio,
        has_video=has_video,
        duration_sec=max(0.0, dur),
        width=vw,
        height=vh,
    )


def _compute_proxy_dimensions(full_w: int, full_h: int) -> tuple[int, int]:
    """Scale `(full_w, full_h)` so the short side is ~480 px with strictly even dimensions."""
    short_side = max(2, min(full_w, full_h))
    scale = 480.0 / float(short_side)
    pw = max(2, int(round(full_w * scale / 2.0)) * 2)
    ph = max(2, int(round(full_h * scale / 2.0)) * 2)
    return pw, ph


def _compute_image_oversample_dims(
    target_w: int,
    target_h: int,
    max_dim: int = _IMAGE_OVERSAMPLE_MAX_DIM,
) -> tuple[int, int]:
    """Compute even 2x oversample dims capped at `max_dim` for smooth `zoompan` without OOM."""
    ow = target_w * 2
    oh = target_h * 2
    longest = max(ow, oh)
    if longest > max_dim:
        scale = max_dim / float(longest)
        ow = int(round(ow * scale))
        oh = int(round(oh * scale))
    ow = max(target_w, (ow // 2) * 2)
    oh = max(target_h, (oh // 2) * 2)
    return ow, oh


def _build_image_zoompan_filter(
    *,
    motion: str,
    n_frames: int,
    target_w: int,
    target_h: int,
    fps: int,
    scale: float = 1.0,
    pos_x: float = 0.0,
    pos_y: float = 0.0,
) -> str:
    """Build smooth FFmpeg `zoompan` filter string for still-image Ken Burns / pan / shake motions."""
    denom = max(1, int(n_frames) - 1)
    m = str(motion or "ken_burns_in").strip().lower()
    raw_scale = float(scale) if (scale is not None and math.isfinite(float(scale))) else 1.0
    base_scale = max(1.0, min(2.5, float(raw_scale or 1.0)))
    raw_px = float(pos_x) if (pos_x is not None and math.isfinite(float(pos_x))) else 0.0
    raw_py = float(pos_y) if (pos_y is not None and math.isfinite(float(pos_y))) else 0.0
    fx = max(0.0, min(1.0, 0.5 * (1.0 + max(-1.0, min(1.0, raw_px)))))
    fy = max(0.0, min(1.0, 0.5 * (1.0 + max(-1.0, min(1.0, raw_py)))))

    if m == "none":
        if base_scale <= 1.001:
            z_expr = "1"
            x_expr = "0"
            y_expr = "0"
        else:
            z_expr = f"{base_scale:.4f}"
            x_expr = f"(iw-iw/zoom)*{fx:.4f}"
            y_expr = f"(ih-ih/zoom)*{fy:.4f}"
    elif m == "ken_burns_out":
        z_lo = base_scale
        z_hi = min(2.6, max(z_lo + 0.08, round(base_scale * 1.12, 4)))
        dz = round(z_hi - z_lo, 4)
        z_expr = f"{z_hi:.4f}-{dz:.4f}*on/{denom}"
        x_expr = f"(iw-iw/zoom)*{fx:.4f}"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}"
    elif m == "pan_left":
        eff_z = max(1.12, base_scale)
        z_expr = f"{eff_z:.4f}"
        x_expr = f"(iw-iw/zoom)*(1-on/{denom})"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}"
    elif m == "pan_right":
        eff_z = max(1.12, base_scale)
        z_expr = f"{eff_z:.4f}"
        x_expr = f"(iw-iw/zoom)*(on/{denom})"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}"
    elif m == "shake":
        eff_z = max(1.06, base_scale)
        z_expr = f"{eff_z:.4f}"
        x_expr = f"(iw-iw/zoom)*{fx:.4f}+sin(on*0.85)*iw*0.012"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}+cos(on*1.15)*ih*0.012"
    else:
        # Default: `ken_burns_in`
        z_lo = base_scale
        z_hi = min(2.6, max(z_lo + 0.08, round(base_scale * 1.12, 4)))
        dz = round(z_hi - z_lo, 4)
        z_expr = f"{z_lo:.4f}+{dz:.4f}*on/{denom}"
        x_expr = f"(iw-iw/zoom)*{fx:.4f}"
        y_expr = f"(ih-ih/zoom)*{fy:.4f}"
    return f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={max(1, int(n_frames))}:s={target_w}x{target_h}:fps={fps}"


def _build_video_clip_visual_filter(
    vclip: Any,
    target_w: int,
    target_h: int,
    clip_dur: float,
) -> str:
    """Build native-FPS visual filter chain for `media_type == 'video'` (crop-zoom + camera motion)."""
    base_geom = (
        f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )
    base_scale = max(1.0, min(2.5, float(getattr(vclip, "scale", 1.0) or 1.0)))
    px = max(-1.0, min(1.0, float(getattr(vclip, "pos_x", 0.0) or 0.0)))
    py = max(-1.0, min(1.0, float(getattr(vclip, "pos_y", 0.0) or 0.0)))
    motion = str(getattr(vclip, "motion", "none") or "none").strip().lower()
    if motion not in ("none", "ken_burns_in", "ken_burns_out", "pan_left", "pan_right", "shake"):
        motion = "none"

    # Case A: default unzoomed static framing (zero extra filter cost)
    if motion == "none" and base_scale <= 1.001:
        return base_geom

    # Case B: static jump-cut punch-in / framing offset (integer scale + crop, zero expression escaping)
    if motion == "none":
        sw = max(target_w + 2, int(round(target_w * base_scale)) // 2 * 2)
        sh = max(target_h + 2, int(round(target_h * base_scale)) // 2 * 2)
        mx = sw - target_w
        my = sh - target_h
        cx = max(0, min(mx, int(round(mx * 0.5 * (1.0 + px)))))
        cy = max(0, min(my, int(round(my * 0.5 * (1.0 + py)))))
        return f"{base_geom},scale={sw}:{sh},crop={target_w}:{target_h}:{cx}:{cy}"

    # Case C: smooth native-FPS video motion (ken_burns_in / ken_burns_out / pan_left / pan_right / shake)
    dur = max(0.2, float(clip_dur))
    fx = max(0.0, min(1.0, 0.5 * (1.0 + px)))
    fy = max(0.0, min(1.0, 0.5 * (1.0 + py)))

    if motion in ("ken_burns_in", "ken_burns_out"):
        z_lo = base_scale
        z_hi = min(2.6, max(z_lo + 0.12, round(base_scale * 1.16, 4)))
        dz = z_hi - z_lo
        if motion == "ken_burns_in":
            z_expr = f"{z_lo:.4f}+{dz:.4f}*min(1,max(0,t/{dur:.4f}))"
        else:
            z_expr = f"{z_hi:.4f}-{dz:.4f}*min(1,max(0,t/{dur:.4f}))"
        w_expr = f"max({target_w},trunc({target_w}*({z_expr})/2)*2)"
        h_expr = f"max({target_h},trunc({target_h}*({z_expr})/2)*2)"
        return (
            f"{base_geom},"
            f"scale=w='{w_expr}':h='{h_expr}':eval=frame,"
            f"crop={target_w}:{target_h}:x='(({w_expr})-{target_w})*{fx:.4f}':y='(({h_expr})-{target_h})*{fy:.4f}'"
        )

    if motion in ("pan_left", "pan_right"):
        eff_s = max(base_scale, 1.16)
        sw = max(target_w + 4, int(round(target_w * eff_s)) // 2 * 2)
        sh = max(target_h + 4, int(round(target_h * eff_s)) // 2 * 2)
        cy_bias = max(0, min(sh - target_h, int(round((sh - target_h) * fy))))
        if motion == "pan_left":
            x_expr = f"(iw-ow)*(1-min(1,max(0,t/{dur:.4f})))"
        else:
            x_expr = f"(iw-ow)*min(1,max(0,t/{dur:.4f}))"
        return f"{base_geom},scale={sw}:{sh},crop={target_w}:{target_h}:x='{x_expr}':y='{cy_bias}'"

    # motion == "shake": gentle damped/clamped high-frequency camera shake
    eff_s = max(base_scale, 1.08)
    sw = max(target_w + 4, int(round(target_w * eff_s)) // 2 * 2)
    sh = max(target_h + 4, int(round(target_h * eff_s)) // 2 * 2)
    mx = sw - target_w
    my = sh - target_h
    cx_bias = max(0, min(mx, int(round(mx * fx))))
    cy_bias = max(0, min(my, int(round(my * fy))))
    amp_x = max(1.5, min(mx * 0.42, target_w * 0.012))
    amp_y = max(1.5, min(my * 0.42, target_h * 0.012))
    return (
        f"{base_geom},scale={sw}:{sh},"
        f"crop={target_w}:{target_h}"
        f":x='min(iw-ow,max(0,{cx_bias}+{amp_x:.2f}*sin(t*22)))'"
        f":y='min(ih-oh,max(0,{cy_bias}+{amp_y:.2f}*cos(t*17)))'"
    )


def _build_stage1_normalize_cmd(
    *,
    ffmpeg_exe: str,
    src_path: Path,
    norm_path: Path,
    vclip: TimelineVideoClip,
    in_s: float,
    out_s: float,
    speed: float,
    target_d: float,
    target_w: int,
    target_h: int,
    fps: int,
    fade_in_black: float,
    fade_out_black: float,
    use_clip_audio: bool,
    preset: str,
    crf: str,
    audio_bitrate: str,
) -> list[str]:
    # End both streams on the same frame grid. Intermediate ALAC avoids the encoder
    # delay of a separate AAC stream per clip (1024 samples can move a cut by a frame).
    # The final mix still uses the selected AAC bitrate.
    n_frames = max(1, round(target_d * fps))
    samples = n_frames * 44100 // fps
    if vclip.media_type == "image":
        # CRITICAL: NEVER pass `-loop 1` before `-i` with `zoompan` (causes infinite CPU hang)!
        # Prepend `trim=end_frame=1` so multi-frame GIF/WebP/mislabelled videos feed strictly 1 frame,
        # and pre-crop to target aspect ratio in input coordinates BEFORE scaling so tall/wide comic
        # strips cannot OOM during `scale`.
        ow, oh = _compute_image_oversample_dims(target_w, target_h)
        ar = ow / float(oh)
        vf_chain: list[str] = [
            "trim=end_frame=1",
            f"crop='min(iw,ih*{ar:.8f})':'min(ih,iw/{ar:.8f})'",
            f"scale={ow}:{oh}",
            "setsar=1",
            _build_image_zoompan_filter(
                motion=vclip.motion,
                n_frames=n_frames,
                target_w=target_w,
                target_h=target_h,
                fps=fps,
                scale=getattr(vclip, "scale", 1.0),
                pos_x=getattr(vclip, "pos_x", 0.0),
                pos_y=getattr(vclip, "pos_y", 0.0),
            ),
            "setsar=1",
            "format=yuv420p",
            f"trim=end_frame={n_frames}",
            "setpts=PTS-STARTPTS",
        ]
        if fade_in_black > 0.01:
            vf_chain.append(f"fade=t=in:st=0:d={fade_in_black:.4f}:color=black")
        if fade_out_black > 0.01:
            fo_st = max(0.0, target_d - fade_out_black)
            vf_chain.append(f"fade=t=out:st={fo_st:.4f}:d={fade_out_black:.4f}:color=black")
        fc = (
            f"[0:v:0]{','.join(vf_chain)}[vout];"
            f"anullsrc=channel_layout=stereo:sample_rate=44100,"
            f"aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
            f"atrim=end_sample={samples},asetpts=PTS-STARTPTS[aout]"
        )
        return [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-i",
            str(src_path),
            "-filter_complex",
            fc,
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            crf,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "alac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-movie_timescale",
            str(1000 * fps),
            str(norm_path),
        ]

    # The project stores milliseconds. Recover frame boundaries rounded by a roll edit
    # before trimming so that e.g. 0.417s at 24 fps includes source frame 10.
    if abs(in_s - round(in_s * fps) / fps) <= 0.000501:
        in_s = round(in_s * fps) / fps
    if abs(out_s - round(out_s * fps) / fps) <= 0.000501:
        out_s = round(out_s * fps) / fps
    play_dur = max(0.0, out_s - in_s) / speed
    pad_hold = max(float(vclip.hold_sec), max(0.0, target_d - play_dur))
    clip_motion = str(getattr(vclip, "motion", "none") or "none").strip().lower()
    has_video_motion = clip_motion not in ("", "none")
    vf_chain: list[str] = [
        f"trim=start={in_s:.7f}:end={out_s:.7f}",
        f"setpts=(PTS-STARTPTS)/{speed:.6f}",
    ]
    if pad_hold > 0.005 and has_video_motion:
        vf_chain.append(f"tpad=stop_mode=clone:stop_duration={pad_hold:.4f}")
        vf_chain.append(_build_video_clip_visual_filter(vclip, target_w, target_h, target_d))
    else:
        vf_chain.append(_build_video_clip_visual_filter(vclip, target_w, target_h, max(0.2, play_dur)))
        if pad_hold > 0.005:
            vf_chain.append(f"tpad=stop_mode=clone:stop_duration={pad_hold:.4f}")
    vf_chain.extend(
        [
            "setsar=1",
            f"fps={fps}",
            f"tpad=stop_mode=clone:stop={n_frames}",
            "format=yuv420p",
            f"trim=end_frame={n_frames}",
            "setpts=PTS-STARTPTS",
        ]
    )
    if fade_in_black > 0.01:
        vf_chain.append(f"fade=t=in:st=0:d={fade_in_black:.4f}:color=black")
    if fade_out_black > 0.01:
        fo_st = max(0.0, target_d - fade_out_black)
        vf_chain.append(f"fade=t=out:st={fo_st:.4f}:d={fade_out_black:.4f}:color=black")

    if use_clip_audio:
        af_chain: list[str] = [
            f"atrim=start={in_s:.4f}:end={out_s:.4f}",
            "asetpts=PTS-STARTPTS",
        ]
        if abs(speed - 1.0) > 1e-4:
            af_chain.append(f"atempo={speed:.6f}")
        af_chain.extend(
            [
                "aresample=44100:async=1:first_pts=0",
                "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo",
                f"apad=whole_len={samples}",
                f"atrim=end_sample={samples}",
                "asetpts=PTS-STARTPTS",
            ]
        )
        if abs(float(vclip.volume_db)) > 1e-4:
            af_chain.append(f"volume={float(vclip.volume_db):.2f}dB")
        if fade_in_black > 0.01:
            af_chain.append(f"afade=t=in:st=0:d={fade_in_black:.4f}")
        if fade_out_black > 0.01:
            fo_st = max(0.0, target_d - fade_out_black)
            af_chain.append(f"afade=t=out:st={fo_st:.4f}:d={fade_out_black:.4f}")

        fc = f"[0:v:0]{','.join(vf_chain)}[vout];[0:a:0]{','.join(af_chain)}[aout]"
    else:
        fc = (
            f"[0:v:0]{','.join(vf_chain)}[vout];"
            f"anullsrc=channel_layout=stereo:sample_rate=44100,"
            f"aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
            f"atrim=end_sample={samples},asetpts=PTS-STARTPTS[aout]"
        )
    return [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-i",
        str(src_path),
        "-filter_complex",
        fc,
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        crf,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "alac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-movie_timescale",
        str(1000 * fps),
        str(norm_path),
    ]


def _write_concat_list(list_path: Path, files: list[Path]) -> None:
    lines = [f"file '{p.resolve().as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for p in files]
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _concat_copy_segments(
    *,
    ffmpeg_exe: str,
    segments: list[Path],
    out_path: Path,
    work_dir: Path,
    tag: str,
    cancel_token: SubprocessCancelToken | None,
    faststart: bool = False,
) -> Path:
    if len(segments) == 1 and not faststart:
        return segments[0]
    list_path = work_dir / f"concat_{tag}.txt"
    _write_concat_list(list_path, segments)
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_path),
        "-c",
        "copy",
    ]
    if faststart:
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(out_path))
    _run_ffmpeg_checked(
        cmd,
        stage_label="分镜无损拼接",
        cancel_token=cancel_token,
        timeout=180.0,
    )
    if not out_path.is_file():
        raise RuntimeError("分镜拼接失败：未生成拼接文件")
    return out_path


def _xfade_group_sync(
    *,
    ffmpeg_exe: str,
    seg_paths: list[Path],
    seg_durs: list[float],
    transitions: list[tuple[str, float]],
    fps: int,
    preset: str,
    crf: str,
    audio_bitrate: str,
    out_path: Path,
    cancel_token: SubprocessCancelToken | None,
) -> tuple[Path, float]:
    """Merge `2 <= len(seg_paths) <= 6` CFR segments via chained `xfade` + `acrossfade`."""
    n = len(seg_paths)
    assert n >= 2 and len(transitions) == n - 1
    inputs_cmd: list[str] = []
    fc_parts: list[str] = []
    for i, sp in enumerate(seg_paths):
        inputs_cmd.extend(["-i", str(sp)])
        fc_parts.append(f"[{i}:v:0]settb=AVTB,fps={fps}[v_in_{i}]")
        fc_parts.append(f"[{i}:a:0]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a_in_{i}]")

    cum_dur = max(MIN_CLIP_SEC, seg_durs[0])
    v_prev = "[v_in_0]"
    a_prev = "[a_in_0]"

    for step in range(1, n):
        raw_type, req_dt = transitions[step - 1]
        ff_tr = _XFADE_FFMPEG_MAP.get(raw_type, "fade")
        next_dur = max(MIN_CLIP_SEC, seg_durs[step])
        max_safe = max(MIN_XFADE_SEC, min(cum_dur, next_dur) - 0.04)
        dt = max(MIN_XFADE_SEC, min(req_dt, max_safe))
        offset = max(0.0, cum_dur - dt)
        v_out = f"[vx_{step}]"
        a_out = f"[ax_{step}]"
        fc_parts.append(f"{v_prev}[v_in_{step}]xfade=transition={ff_tr}:duration={dt:.4f}:offset={offset:.4f}{v_out}")
        fc_parts.append(f"{a_prev}[a_in_{step}]acrossfade=d={dt:.4f}:c1=tri:c2=tri{a_out}")
        cum_dur = offset + next_dur
        v_prev = v_out
        a_prev = a_out

    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        *inputs_cmd,
        "-filter_complex",
        ";".join(fc_parts),
        "-map",
        v_prev,
        "-map",
        a_prev,
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        crf,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        audio_bitrate,
        str(out_path),
    ]
    _run_ffmpeg_checked(
        cmd,
        stage_label="叠化转场合成",
        cancel_token=cancel_token,
        timeout=300.0,
    )
    if not out_path.is_file():
        raise RuntimeError("叠化转场合成失败：未生成输出视频")
    probed = _probe_media_sync(ffmpeg_exe, out_path, cancel_token)
    actual = probed.duration_sec if probed.duration_sec > 0 else cum_dur
    return out_path, actual


def _premix_positioned_audio_bus_sync(
    *,
    ffmpeg_exe: str,
    items: list[TimelineVoiceClip] | list[TimelineSfxClip],
    item_paths: list[Path],
    timeline_dur: float,
    work_dir: Path,
    bus_name: str,
    cancel_token: SubprocessCancelToken | None,
) -> Path:
    """Pre-mix positioned voice or SFX clips in batches of <= 12 into a 32-bit float WAV bus."""
    assert len(items) == len(item_paths) and len(items) > 0
    batch_wavs: list[Path] = []
    for b_idx, start in enumerate(range(0, len(items), _MAX_AUDIO_MIX_BATCH)):
        batch_items = items[start : start + _MAX_AUDIO_MIX_BATCH]
        batch_paths = item_paths[start : start + _MAX_AUDIO_MIX_BATCH]
        inputs_cmd: list[str] = []
        fc_parts: list[str] = []
        out_labels: list[str] = []

        for idx, (item, src_path) in enumerate(zip(batch_items, batch_paths, strict=True)):
            inputs_cmd.extend(["-i", str(src_path)])
            in_s = max(0.0, float(item.in_sec))
            raw_span = max(0.05, float(item.out_sec) - in_s)
            avail = max(0.05, timeline_dur - max(0.0, float(item.start_sec)))
            span = min(raw_span, avail)
            out_s = in_s + span

            chain: list[str] = [
                f"atrim=start={in_s:.4f}:end={out_s:.4f}",
                "asetpts=PTS-STARTPTS",
                "aresample=44100:async=1:first_pts=0",
                "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo",
            ]
            if item.fade_in_sec > 0.005:
                fi = min(float(item.fade_in_sec), span)
                chain.append(f"afade=t=in:st=0:d={fi:.4f}")
            if item.fade_out_sec > 0.005:
                fo = min(float(item.fade_out_sec), span)
                chain.append(f"afade=t=out:st={max(0.0, span - fo):.4f}:d={fo:.4f}")
            if abs(float(item.volume_db)) > 1e-4:
                chain.append(f"volume={float(item.volume_db):.2f}dB")

            delay_ms = int(round(max(0.0, float(item.start_sec)) * 1000))
            if delay_ms > 0:
                chain.append(f"adelay={delay_ms}|{delay_ms}")

            chain.extend(
                [
                    f"apad=whole_dur={timeline_dur:.4f}",
                    f"atrim=0:{timeline_dur:.4f}",
                    "asetpts=PTS-STARTPTS",
                ]
            )
            lbl = f"[bi_{idx}]"
            fc_parts.append(f"[{idx}:a:0]" + ",".join(chain) + lbl)
            out_labels.append(lbl)

        if len(out_labels) == 1:
            final_lbl = out_labels[0]
        else:
            final_lbl = "[bmix]"
            fc_parts.append(
                "".join(out_labels)
                + f"amix=inputs={len(out_labels)}:duration=first:dropout_transition=0:normalize=0,"
                + f"atrim=0:{timeline_dur:.4f},asetpts=PTS-STARTPTS{final_lbl}"
            )

        batch_wav = work_dir / f"{bus_name}_batch_{b_idx:02d}.wav"
        cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            *inputs_cmd,
            "-filter_complex",
            ";".join(fc_parts),
            "-map",
            final_lbl,
            "-c:a",
            "pcm_f32le",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(batch_wav),
        ]
        _run_ffmpeg_checked(
            cmd,
            stage_label=f"{bus_name} 音轨预混",
            cancel_token=cancel_token,
            timeout=180.0,
        )
        if not batch_wav.is_file():
            raise RuntimeError(f"{bus_name} 音轨预混失败：未生成中间音频")
        batch_wavs.append(batch_wav)

    if len(batch_wavs) == 1:
        return batch_wavs[0]

    inputs_cmd = []
    labels = []
    for i, bw in enumerate(batch_wavs):
        inputs_cmd.extend(["-i", str(bw)])
        labels.append(f"[{i}:a:0]")
    bus_wav = work_dir / f"{bus_name}_bus.wav"
    fc = (
        "".join(labels)
        + f"amix=inputs={len(batch_wavs)}:duration=first:dropout_transition=0:normalize=0,"
        + f"atrim=0:{timeline_dur:.4f},asetpts=PTS-STARTPTS[bout]"
    )
    _run_ffmpeg_checked(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            *inputs_cmd,
            "-filter_complex",
            fc,
            "-map",
            "[bout]",
            "-c:a",
            "pcm_f32le",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(bus_wav),
        ],
        stage_label=f"{bus_name} 总线合并",
        cancel_token=cancel_token,
        timeout=180.0,
    )
    if not bus_wav.is_file():
        raise RuntimeError(f"{bus_name} 总线合并失败")
    return bus_wav


def _parse_pre_limiter_peaks(peaks_file: Path) -> tuple[float, int]:
    """Return `(peak_db_pre_limiter, clip_count_clipped)` from 20ms float `astats` windows."""
    if not peaks_file.is_file():
        return _DB_FLOOR, 0
    max_db = _DB_FLOOR
    clipped_windows = 0
    text = peaks_file.read_text(encoding="utf-8", errors="replace")
    for m in _PEAK_META_RE.finditer(text):
        raw = m.group(1).strip().lower()
        if raw in ("-inf", "nan"):
            continue
        if raw == "inf":
            val = 24.0
        else:
            try:
                val = float(raw)
            except ValueError:
                continue
            if not math.isfinite(val):
                continue
        if val > max_db:
            max_db = val
        if val > 0.0:
            clipped_windows += 1
    return round(max(_DB_FLOOR, max_db), 2), clipped_windows


def _parse_silences(stderr: str, total_dur: float) -> list[list[float]]:
    silences: list[list[float]] = []
    pending: float | None = None
    for line in (stderr or "").splitlines():
        ms = _SIL_START_RE.search(line)
        if ms:
            try:
                pending = max(0.0, float(ms.group(1)))
            except ValueError:
                pending = 0.0
            continue
        me = _SIL_END_RE.search(line)
        if me and pending is not None:
            try:
                end = min(total_dur, float(me.group(1)))
            except ValueError:
                end = pending
            if end - pending >= _UNEXPECTED_SILENCE_MIN_SEC - 0.02:
                silences.append([round(pending, 2), round(end, 2)])
            pending = None
    if pending is not None and total_dur - pending >= _UNEXPECTED_SILENCE_MIN_SEC - 0.02:
        silences.append([round(pending, 2), round(total_dur, 2)])
    return silences


def render_timeline_media_sync(
    *,
    spec: TimelineSpec,
    media_paths: Mapping[str, Path],
    work_dir: Path,
    quality: Literal["final", "proxy"] = "final",
    progress_cb: Callable[[int, str], None] | None = None,
    cancel_token: SubprocessCancelToken | None = None,
    node_dim_hints: Mapping[str, tuple[int, int]] | None = None,
) -> TimelineRenderResult:
    """Render a `TimelineSpec` into an MP4 inside `work_dir` and return `TimelineRenderResult`."""
    _check_cancel(cancel_token)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    is_proxy = quality == "proxy"
    preset = "ultrafast" if is_proxy else "veryfast"
    crf = "30" if is_proxy else "21"
    audio_bitrate = "64k" if is_proxy else "160k"

    _emit_progress(progress_cb, 2, "准备与校验素材")
    try:
        norm_spec, norm_warnings = normalize_timeline_spec(spec)
        resolved_spec, anchor_warnings = resolve_timeline_anchors(norm_spec)
        if resolved_spec.subtitle and resolved_spec.subtitle.enabled:
            for cue in resolved_spec.subtitle.cues:
                validate_caption_body(cue.text)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc

    warnings_acc: list[str] = [*norm_warnings, *anchor_warnings]

    # Probe all referenced files and build MediaRefInfo map to detect/clamp duration overruns
    probed_by_key: dict[str, _ProbedMedia] = {}

    def _require_path(key: str | None, label: str) -> Path:
        if not key or key not in media_paths:
            raise RuntimeError(f"缺少{label}素材文件：{key or '?'}")
        p = Path(media_paths[key])
        if not p.is_file():
            raise RuntimeError(f"{label}素材文件不存在：{key}")
        return p

    for vclip in resolved_spec.video_clips:
        vp = _require_path(vclip.node_id, f"视频片段 {vclip.clip_id} ")
        if vclip.node_id not in probed_by_key:
            pm = _probe_media_sync(ffmpeg_exe, vp, cancel_token)
            if not pm.has_video:
                raise RuntimeError(f"视频片段 {vclip.clip_id} 文件不包含有效视频流")
            probed_by_key[vclip.node_id] = pm

    for voclip in resolved_spec.voice_clips:
        if voclip.muted:
            continue
        ap = _require_path(voclip.node_id, f"配音片段 {voclip.clip_id} ")
        if voclip.node_id not in probed_by_key:
            pm = _probe_media_sync(ffmpeg_exe, ap, cancel_token)
            if not pm.has_audio:
                raise RuntimeError(f"配音片段 {voclip.clip_id} 文件不包含有效音频流")
            probed_by_key[voclip.node_id] = pm

    for sclip in resolved_spec.sfx_clips:
        if sclip.muted:
            continue
        skey = sclip.sfx_id if sclip.source_type == "builtin_sfx" else sclip.node_id
        sp = _require_path(skey, f"音效片段 {sclip.clip_id} ")
        assert skey is not None
        if skey not in probed_by_key:
            pm = _probe_media_sync(ffmpeg_exe, sp, cancel_token)
            if not pm.has_audio:
                raise RuntimeError(f"音效片段 {sclip.clip_id} 文件不包含有效音频流")
            probed_by_key[skey] = pm

    if resolved_spec.bgm is not None and not resolved_spec.bgm.muted:
        bkey = resolved_spec.bgm.sfx_id if resolved_spec.bgm.source_type == "builtin_sfx" else resolved_spec.bgm.node_id
        bp = _require_path(bkey, "配乐")
        assert bkey is not None
        if bkey not in probed_by_key:
            pm = _probe_media_sync(ffmpeg_exe, bp, cancel_token)
            if not pm.has_audio:
                raise RuntimeError("配乐文件不包含有效音频流")
            probed_by_key[bkey] = pm

    # Build MediaRefInfo for probed keys so out_sec overruns get clamped & recorded in qc
    # (image clips are explicitly marked `node_type="image"` with `duration_sec=None` so they are
    # never truncated against FFmpeg image2's synthetic `0.04s` duration!).
    image_node_ids = {c.node_id for c in resolved_spec.video_clips if c.media_type == "image"}
    _VIDEO_CONTAINER_SUFFIXES = frozenset({".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"})
    _IMAGE_FILE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
    ref_infos: dict[str, MediaRefInfo] = {}
    for key, pm in probed_by_key.items():
        src_p = media_paths.get(key)
        src_suffix = Path(src_p).suffix.lower() if src_p is not None else ""
        is_video_file = bool(pm.has_audio or src_suffix in _VIDEO_CONTAINER_SUFFIXES)
        is_image_file = not is_video_file and src_suffix in _IMAGE_FILE_SUFFIXES
        if (key in image_node_ids and not is_video_file) or is_image_file:
            ref_infos[key] = MediaRefInfo(
                node_id=key,
                node_type="image",
                active_version=None,
                duration_sec=None,
                has_media=True,
            )
        elif pm.duration_sec > 0.02:
            ntype = "video" if pm.has_video else "audio"
            ref_infos[key] = MediaRefInfo(
                node_id=key,
                node_type=ntype,
                active_version=None,
                duration_sec=pm.duration_sec,
                has_media=True,
            )
    ref_report = validate_media_refs(resolved_spec, ref_infos)
    clamped_ids = list(dict.fromkeys(ref_report.clamped))
    if ref_infos:
        before_spans = {
            cid: (getattr(it, "in_sec", None), getattr(it, "out_sec", None))
            for cid, it in (
                [(c.clip_id, c) for c in resolved_spec.video_clips]
                + [(c.clip_id, c) for c in resolved_spec.voice_clips]
                + [(c.clip_id, c) for c in resolved_spec.sfx_clips]
                + ([("bgm", resolved_spec.bgm)] if resolved_spec.bgm is not None else [])
            )
        }
        resolved_spec, clamp_warnings = clamp_to_media(resolved_spec, ref_infos)
        warnings_acc.extend(clamp_warnings)
        for cid, it in (
            [(c.clip_id, c) for c in resolved_spec.video_clips]
            + [(c.clip_id, c) for c in resolved_spec.voice_clips]
            + [(c.clip_id, c) for c in resolved_spec.sfx_clips]
            + ([("bgm", resolved_spec.bgm)] if resolved_spec.bgm is not None else [])
        ):
            if before_spans.get(cid) != (getattr(it, "in_sec", None), getattr(it, "out_sec", None)):
                if cid not in clamped_ids:
                    clamped_ids.append(cid)

    layout = compute_timeline_layout(resolved_spec)
    planned_dur = layout.total_duration_sec
    warnings_acc.extend(tail_warnings(resolved_spec, planned_dur))
    used_ranges: dict[str, tuple[float, float]] = {}
    fps = int(resolved_spec.fps)

    # Resolve target canvas aspect ratio & dimensions
    clip_dims: list[tuple[int, int]] = []
    for vclip in resolved_spec.video_clips:
        pm = probed_by_key[vclip.node_id]
        if pm.width > 0 and pm.height > 0:
            clip_dims.append((pm.width, pm.height))
        elif node_dim_hints and vclip.node_id in node_dim_hints:
            hw, hh = node_dim_hints[vclip.node_id]
            if hw > 0 and hh > 0:
                clip_dims.append((int(hw), int(hh)))

    full_w, full_h, resolved_ratio = resolve_rough_cut_canvas_size(
        ratio=resolved_spec.canvas_ratio,
        resolution=resolved_spec.resolution,
        clip_dims=clip_dims,
    )
    target_w, target_h = _compute_proxy_dimensions(full_w, full_h) if is_proxy else (full_w, full_h)

    # -----------------------------------------------------------------------
    # Stage 1: CFR per-clip normalize
    # -----------------------------------------------------------------------
    norm_paths: list[Path] = []
    n_vids = len(resolved_spec.video_clips)
    for idx, (vclip, cl) in enumerate(zip(resolved_spec.video_clips, layout.clips, strict=True)):
        pct = 5 + int(round(45 * idx / max(1, n_vids)))
        _emit_progress(progress_cb, pct, f"转码分镜 ({idx + 1}/{n_vids})")

        src_path = Path(media_paths[vclip.node_id])
        pm = probed_by_key[vclip.node_id]

        in_s = max(0.0, float(vclip.in_sec))
        out_s = max(in_s + 0.1, float(vclip.out_sec))
        speed = float(vclip.speed)
        # Quantize cumulative boundaries, not each duration in isolation.
        target_d = (round(cl.end_sec * fps) - round(cl.start_sec * fps)) / fps

        fade_in_black = cl.transition_sec if cl.transition_type == "fade_black" else 0.0
        nxt_cl = layout.clips[idx + 1] if idx + 1 < n_vids else None
        fade_out_black = (
            nxt_cl.transition_sec if (nxt_cl is not None and nxt_cl.transition_type == "fade_black") else 0.0
        )

        norm_path = work_dir / f"norm_{idx:03d}.mp4"
        is_image_clip = vclip.media_type == "image"
        use_clip_audio = (
            (not is_image_clip) and pm.has_audio and (not vclip.muted) and (resolved_spec.clip_audio_mode != "mute")
        )

        stage1_label = (
            f"图片动效转码（第 {idx + 1} 镜 {vclip.clip_id}）"
            if is_image_clip
            else f"视频分镜转码（第 {idx + 1} 镜 {vclip.clip_id}）"
        )
        proc1 = _run_ffmpeg_checked(
            _build_stage1_normalize_cmd(
                ffmpeg_exe=ffmpeg_exe,
                src_path=src_path,
                norm_path=norm_path,
                vclip=vclip,
                in_s=in_s,
                out_s=out_s,
                speed=speed,
                target_d=target_d,
                target_w=target_w,
                target_h=target_h,
                fps=fps,
                fade_in_black=fade_in_black,
                fade_out_black=fade_out_black,
                use_clip_audio=use_clip_audio,
                preset=preset,
                crf=crf,
                audio_bitrate=audio_bitrate,
            ),
            stage_label=stage1_label,
            cancel_token=cancel_token,
            timeout=240.0,
            allow_nonzero=True,
        )
        norm_probe = (
            _probe_media_sync(ffmpeg_exe, norm_path, cancel_token)
            if (proc1.returncode == 0 and norm_path.is_file())
            else None
        )
        if norm_probe is None or not norm_probe.has_video:
            if is_image_clip:
                err_tail = (proc1.stderr or "").strip()[-320:]
                raise RuntimeError(f"{stage1_label}失败：{err_tail or '图片无法生成有效视频帧'}")
            retry_in_s = max(0.0, min(in_s, max(0.0, pm.duration_sec - 0.35)))
            retry_out_s = max(retry_in_s + 0.1, pm.duration_sec)
            if norm_probe is not None or retry_in_s < in_s - 1e-4:
                if norm_path.is_file():
                    norm_path.unlink(missing_ok=True)
                proc2 = _run_ffmpeg_checked(
                    _build_stage1_normalize_cmd(
                        ffmpeg_exe=ffmpeg_exe,
                        src_path=src_path,
                        norm_path=norm_path,
                        vclip=vclip,
                        in_s=retry_in_s,
                        out_s=retry_out_s,
                        speed=speed,
                        target_d=target_d,
                        target_w=target_w,
                        target_h=target_h,
                        fps=fps,
                        fade_in_black=fade_in_black,
                        fade_out_black=fade_out_black,
                        use_clip_audio=use_clip_audio,
                        preset=preset,
                        crf=crf,
                        audio_bitrate=audio_bitrate,
                    ),
                    stage_label=stage1_label,
                    cancel_token=cancel_token,
                    timeout=240.0,
                    allow_nonzero=True,
                )
                norm_probe2 = (
                    _probe_media_sync(ffmpeg_exe, norm_path, cancel_token)
                    if (proc2.returncode == 0 and norm_path.is_file())
                    else None
                )
                if norm_probe2 is None or not norm_probe2.has_video:
                    raise RuntimeError(f"视频片段 {vclip.clip_id} 不包含可解码的视频帧")
                warnings_acc.append(f"{vclip.clip_id} 裁剪区间落入尾部无画面音频段，已自动回退入点至 {retry_in_s:.2f}s")
                if vclip.clip_id not in clamped_ids:
                    clamped_ids.append(vclip.clip_id)
            else:
                err_tail = (proc1.stderr or "").strip()[-320:]
                raise RuntimeError(f"{stage1_label}失败：{err_tail or '源视频不包含可解码的视频帧'}")
            in_s, out_s = retry_in_s, retry_out_s
        used_ranges[vclip.clip_id] = (in_s, out_s)
        norm_paths.append(norm_path)

    # -----------------------------------------------------------------------
    # Stage 2: Stitch & xfade transitions (groups <= 6)
    # -----------------------------------------------------------------------
    _emit_progress(progress_cb, 52, "拼接镜头与合成转场")
    has_any_xfade = any(
        cl.transition_type in XFADE_TRANSITIONS and cl.transition_sec >= MIN_XFADE_SEC for cl in layout.clips[1:]
    )

    if not has_any_xfade:
        stage2_path = _concat_copy_segments(
            ffmpeg_exe=ffmpeg_exe,
            segments=norm_paths,
            out_path=work_dir / "stage2_joined.mp4",
            work_dir=work_dir,
            tag="all",
            cancel_token=cancel_token,
        )
        stage2_probe = _probe_media_sync(ffmpeg_exe, stage2_path, cancel_token)
        stage2_dur = stage2_probe.duration_sec if stage2_probe.duration_sec > 0 else planned_dur
    else:
        # Collapse contiguous non-xfade runs via lossless `concat -c copy`, then run xfade in groups <= 6
        runs: list[list[Path]] = [[norm_paths[0]]]
        xfade_edges: list[tuple[str, float]] = []
        for idx in range(1, n_vids):
            cl = layout.clips[idx]
            if cl.transition_type in XFADE_TRANSITIONS and cl.transition_sec >= MIN_XFADE_SEC:
                xfade_edges.append((cl.transition_type, cl.transition_sec))
                runs.append([norm_paths[idx]])
            else:
                runs[-1].append(norm_paths[idx])

        seg_paths: list[Path] = []
        seg_durs: list[float] = []
        for r_idx, run_files in enumerate(runs):
            sp = _concat_copy_segments(
                ffmpeg_exe=ffmpeg_exe,
                segments=run_files,
                out_path=work_dir / f"run_{r_idx:02d}.mp4",
                work_dir=work_dir,
                tag=f"run_{r_idx:02d}",
                cancel_token=cancel_token,
            )
            pm = _probe_media_sync(ffmpeg_exe, sp, cancel_token)
            seg_paths.append(sp)
            seg_durs.append(pm.duration_sec if pm.duration_sec > 0 else MIN_CLIP_SEC)

        # Re-clamp transition durations against actual disk segment durations
        cur_edges: list[tuple[str, float]] = []
        for e_idx, (ttype, req_dt) in enumerate(xfade_edges):
            clamped_dt = min(req_dt, XFADE_RATIO * min(seg_durs[e_idx], seg_durs[e_idx + 1]))
            cur_edges.append((ttype, max(MIN_XFADE_SEC, clamped_dt)))

        pass_num = 0
        while len(seg_paths) > 1:
            if len(seg_paths) <= _MAX_XFADE_GROUP:
                stage2_path, stage2_dur = _xfade_group_sync(
                    ffmpeg_exe=ffmpeg_exe,
                    seg_paths=seg_paths,
                    seg_durs=seg_durs,
                    transitions=cur_edges,
                    fps=fps,
                    preset=preset,
                    crf=crf,
                    audio_bitrate=audio_bitrate,
                    out_path=work_dir / "stage2_xfade.mp4",
                    cancel_token=cancel_token,
                )
                seg_paths = [stage2_path]
                seg_durs = [stage2_dur]
                cur_edges = []
                break

            next_paths: list[Path] = []
            next_durs: list[float] = []
            next_edges: list[tuple[str, float]] = []
            pos = 0
            chunk_idx = 0
            while pos < len(seg_paths):
                end = min(len(seg_paths), pos + _MAX_XFADE_GROUP)
                # Avoid leaving a trailing singleton unless unavoidable; still harmless if singleton
                chunk_p = seg_paths[pos:end]
                chunk_d = seg_durs[pos:end]
                if len(chunk_p) == 1:
                    next_paths.append(chunk_p[0])
                    next_durs.append(chunk_d[0])
                else:
                    internal_edges = cur_edges[pos : end - 1]
                    merged_p, merged_d = _xfade_group_sync(
                        ffmpeg_exe=ffmpeg_exe,
                        seg_paths=chunk_p,
                        seg_durs=chunk_d,
                        transitions=internal_edges,
                        fps=fps,
                        preset=preset,
                        crf=crf,
                        audio_bitrate=audio_bitrate,
                        out_path=work_dir / f"xf_p{pass_num}_c{chunk_idx:02d}.mp4",
                        cancel_token=cancel_token,
                    )
                    next_paths.append(merged_p)
                    next_durs.append(merged_d)
                if end < len(seg_paths):
                    next_edges.append(cur_edges[end - 1])
                pos = end
                chunk_idx += 1

            seg_paths = next_paths
            seg_durs = next_durs
            cur_edges = next_edges
            pass_num += 1

        stage2_path = seg_paths[0]
        stage2_dur = seg_durs[0]

    timeline_dur = max(MIN_CLIP_SEC, stage2_dur if stage2_dur > 0 else planned_dur)

    # -----------------------------------------------------------------------
    # Stage 3: Multi-bus audio mixing + limiter/loudnorm + QC telemetry
    # -----------------------------------------------------------------------
    _emit_progress(progress_cb, 72, "多轨混音与响度处理")

    has_active_native = (resolved_spec.clip_audio_mode != "mute") and any(
        (c.media_type != "image") and probed_by_key[c.node_id].has_audio and (not c.muted)
        for c in resolved_spec.video_clips
    )

    active_voices = [v for v in resolved_spec.voice_clips if (not v.muted) and float(v.start_sec) < timeline_dur - 0.01]
    voice_bus_wav: Path | None = None
    if active_voices:
        voice_bus_wav = _premix_positioned_audio_bus_sync(
            ffmpeg_exe=ffmpeg_exe,
            items=active_voices,
            item_paths=[Path(media_paths[v.node_id]) for v in active_voices],
            timeline_dur=timeline_dur,
            work_dir=work_dir,
            bus_name="voice",
            cancel_token=cancel_token,
        )

    active_sfx = [s for s in resolved_spec.sfx_clips if (not s.muted) and float(s.start_sec) < timeline_dur - 0.01]
    sfx_bus_wav: Path | None = None
    if active_sfx:
        sfx_paths = [
            Path(media_paths[(s.sfx_id if s.source_type == "builtin_sfx" else s.node_id) or ""]) for s in active_sfx
        ]
        sfx_bus_wav = _premix_positioned_audio_bus_sync(
            ffmpeg_exe=ffmpeg_exe,
            items=active_sfx,
            item_paths=sfx_paths,
            timeline_dur=timeline_dur,
            work_dir=work_dir,
            bus_name="sfx",
            cancel_token=cancel_token,
        )

    bgm = resolved_spec.bgm
    has_active_bgm = bgm is not None and (not bgm.muted)
    bgm_path: Path | None = None
    bgm_src_dur = 0.0
    if has_active_bgm and bgm is not None:
        bkey = bgm.sfx_id if bgm.source_type == "builtin_sfx" else bgm.node_id
        assert bkey is not None
        bgm_path = Path(media_paths[bkey])
        bgm_src_dur = probed_by_key[bkey].duration_sec or float(bgm.source_duration_sec or 0.0)

    has_subtitles_to_burn = False
    srt_body = ""
    if resolved_spec.subtitle is not None and resolved_spec.subtitle.enabled and resolved_spec.subtitle.cues:
        srt_body = serialize_cues_to_srt(resolved_spec.subtitle.cues)
        has_subtitles_to_burn = bool(srt_body.strip())

    # Build Stage 3 master mix filtergraph
    mix_inputs_cmd: list[str] = ["-i", str(stage2_path)]
    next_in_idx = 1
    voice_in_idx: int | None = None
    sfx_in_idx: int | None = None
    bgm_in_idx: int | None = None

    if voice_bus_wav is not None:
        voice_in_idx = next_in_idx
        mix_inputs_cmd.extend(["-i", str(voice_bus_wav)])
        next_in_idx += 1
    if sfx_bus_wav is not None:
        sfx_in_idx = next_in_idx
        mix_inputs_cmd.extend(["-i", str(sfx_bus_wav)])
        next_in_idx += 1
    if has_active_bgm and bgm is not None and bgm_path is not None:
        bgm_in_idx = next_in_idx
        if bgm.loop:
            mix_inputs_cmd.extend(["-stream_loop", "-1"])
        mix_inputs_cmd.extend(["-i", str(bgm_path)])
        next_in_idx += 1

    fc_mix: list[str] = []
    bus_labels: list[str] = []
    sc_key_label: str | None = None

    # 1. Native track
    if has_active_native:
        nat_chain = [
            "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo",
            f"apad=whole_dur={timeline_dur:.4f}",
            f"atrim=0:{timeline_dur:.4f}",
            "asetpts=PTS-STARTPTS",
        ]
        if resolved_spec.clip_audio_mode == "duck":
            duck_filter = native_duck_filter(active_voices, timeline_dur)
            if duck_filter:
                nat_chain.append(duck_filter)
        need_nat_sc = has_active_bgm and bgm is not None and bgm.ducking and voice_in_idx is None
        if need_nat_sc:
            fc_mix.append(f"[0:a:0]{','.join(nat_chain)},asplit=2[bus_nat][sc_key]")
            sc_key_label = "[sc_key]"
        else:
            fc_mix.append(f"[0:a:0]{','.join(nat_chain)}[bus_nat]")
        bus_labels.append("[bus_nat]")

    # 2. Voice bus
    if voice_in_idx is not None:
        vo_chain = (
            f"[{voice_in_idx}:a:0]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
            f"apad=whole_dur={timeline_dur:.4f},atrim=0:{timeline_dur:.4f},asetpts=PTS-STARTPTS"
        )
        if has_active_bgm and bgm is not None and bgm.ducking:
            fc_mix.append(f"{vo_chain},asplit=2[bus_vo][sc_key]")
            sc_key_label = "[sc_key]"
        else:
            fc_mix.append(f"{vo_chain}[bus_vo]")
        bus_labels.append("[bus_vo]")

    # 3. SFX bus
    if sfx_in_idx is not None:
        fc_mix.append(
            f"[{sfx_in_idx}:a:0]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
            f"apad=whole_dur={timeline_dur:.4f},atrim=0:{timeline_dur:.4f},asetpts=PTS-STARTPTS[bus_sfx]"
        )
        bus_labels.append("[bus_sfx]")

    # 4. BGM bus (`-stream_loop -1` + `atrim=start=in_sec:end=in_sec+timeline_dur` -> `[in_sec, dur)` then `[0, dur)`!)
    if bgm_in_idx is not None and bgm is not None:
        bgm_in_s = max(0.0, float(bgm.in_sec))
        if bgm_src_dur > 0.1 and bgm_in_s >= bgm_src_dur - 0.05:
            bgm_in_s = 0.0
        if (not bgm.loop) and bgm_src_dur > bgm_in_s + 0.05:
            eff_bgm_span = min(timeline_dur, bgm_src_dur - bgm_in_s)
        else:
            eff_bgm_span = timeline_dur

        bgm_chain: list[str] = [
            f"atrim=start={bgm_in_s:.4f}:end={bgm_in_s + eff_bgm_span:.4f}",
            "asetpts=PTS-STARTPTS",
            "aresample=44100:async=1:first_pts=0",
            "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo",
        ]
        if bgm.fade_in_sec > 0.005:
            fi = min(float(bgm.fade_in_sec), eff_bgm_span)
            bgm_chain.append(f"afade=t=in:st=0:d={fi:.4f}")
        if bgm.fade_out_sec > 0.005:
            fo = min(float(bgm.fade_out_sec), eff_bgm_span)
            bgm_chain.append(f"afade=t=out:st={max(0.0, eff_bgm_span - fo):.4f}:d={fo:.4f}")
        bgm_chain.extend(
            [
                f"volume={float(bgm.volume_db):.2f}dB",
                f"apad=whole_dur={timeline_dur:.4f}",
                f"atrim=0:{timeline_dur:.4f}",
                "asetpts=PTS-STARTPTS",
            ]
        )
        if bgm.ducking and sc_key_label is not None:
            fc_mix.append(f"[{bgm_in_idx}:a:0]{','.join(bgm_chain)}[bgm_pre]")
            fc_mix.append(
                f"[bgm_pre]{sc_key_label}sidechaincompress=threshold=0.025:ratio=6:attack=35:release=350[bus_bgm]"
            )
        else:
            fc_mix.append(f"[{bgm_in_idx}:a:0]{','.join(bgm_chain)}[bus_bgm]")
        bus_labels.append("[bus_bgm]")

    has_any_active_audio = len(bus_labels) > 0
    if not bus_labels:
        # Feed Stage 2's normalized stereo audio stream silenced via `volume=0` so FFmpeg 9.x
        # `choose_input()` always sees >=1 external filtergraph input alongside `anullsink`.
        fc_mix.append(
            f"[0:a:0]volume=0,"
            f"aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
            f"apad=whole_dur={timeline_dur:.4f},"
            f"atrim=0:{timeline_dur:.4f},asetpts=PTS-STARTPTS[master_raw]"
        )
    elif len(bus_labels) == 1:
        fc_mix.append(f"{bus_labels[0]}anull[master_raw]")
    else:
        fc_mix.append(
            "".join(bus_labels)
            + f"amix=inputs={len(bus_labels)}:duration=first:dropout_transition=0:normalize=0,"
            + f"atrim=0:{timeline_dur:.4f},asetpts=PTS-STARTPTS[master_raw]"
        )

    fc_mix.append("[master_raw]asplit=2[pre_meter][lim_in]")
    fc_mix.append(
        "[pre_meter]asetnsamples=n=882:p=0,"
        "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=Peak_level,"
        "ametadata=mode=print:file=pre_lim.txt,anullsink"
    )
    if resolved_spec.loudness_normalize and has_any_active_audio:
        # `loudnorm` upsamples internally to 192 kHz; resample back to 44.1 kHz before `alimiter` + AAC
        fc_mix.append(
            "[lim_in]loudnorm=I=-14:TP=-1.5:LRA=11,"
            "aresample=44100,"
            "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
            "alimiter=limit=0.95:level=false[lim_out]"
        )
    else:
        fc_mix.append("[lim_in]alimiter=limit=0.95:level=false[lim_out]")

    fc_mix.append(
        f"[lim_out]silencedetect=noise=-45dB:d={_UNEXPECTED_SILENCE_MIN_SEC:.1f},"
        f"atrim=0:{timeline_dur:.4f},asetpts=PTS-STARTPTS[aout]"
    )

    stage3_out = work_dir / ("stage3_mixed.mp4" if has_subtitles_to_burn else "timeline_out.mp4")
    stage3_cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        *mix_inputs_cmd,
        "-filter_complex",
        ";".join(fc_mix),
        "-map",
        "0:v:0",
        "-map",
        "[aout]",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        audio_bitrate,
    ]
    if not has_subtitles_to_burn:
        stage3_cmd.extend(["-movflags", "+faststart"])
    stage3_cmd.append(str(stage3_out))

    stage3_proc = _run_ffmpeg_checked(
        stage3_cmd,
        stage_label="多轨混音合成",
        cancel_token=cancel_token,
        cwd=str(work_dir),
        timeout=300.0,
    )
    if not stage3_out.is_file():
        raise RuntimeError("多轨混音合成失败：未生成输出文件")

    peak_db_pre_lim, clip_count_clipped = _parse_pre_limiter_peaks(work_dir / "pre_lim.txt")

    # Determine whether silence is unexpected: if user explicitly muted everything (`clip_audio_mode == "mute"`
    # or every clip is `muted=True` / still `image` with no native audio, and zero active voice/SFX/BGM),
    # silence is intentional.
    intentionally_silent = (
        (
            resolved_spec.clip_audio_mode == "mute"
            or all(c.muted or c.media_type == "image" for c in resolved_spec.video_clips)
        )
        and not active_voices
        and not active_sfx
        and not has_active_bgm
    )
    unexpected_silences = [] if intentionally_silent else _parse_silences(stage3_proc.stderr or "", timeline_dur)

    # -----------------------------------------------------------------------
    # Stage 4: Subtitles (`libass` proportionally scaled UTF-8 `subs.ass`)
    # -----------------------------------------------------------------------
    final_path = stage3_out
    if has_subtitles_to_burn and resolved_spec.subtitle is not None:
        _emit_progress(progress_cb, 90, "压制字幕")
        (work_dir / "subs.srt").write_text(srt_body, encoding="utf-8")
        preset_key: SubtitlePreset = resolved_spec.subtitle.style_preset
        ass_body = _build_ass_subtitle_file(
            resolved_spec.subtitle.cues,
            preset=preset_key,
            target_w=target_w,
            target_h=target_h,
        )
        (work_dir / "subs.ass").write_text(ass_body, encoding="utf-8")
        vf_sub = "ass=subs.ass"
        sub_out = work_dir / "timeline_out.mp4"
        sub_cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-i",
            str(stage3_out.resolve()),
            "-vf",
            vf_sub,
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            crf,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(sub_out.resolve()),
        ]
        _run_ffmpeg_checked(
            sub_cmd,
            stage_label="字幕压制",
            cancel_token=cancel_token,
            cwd=str(work_dir),
            timeout=300.0,
        )
        if not sub_out.is_file():
            raise RuntimeError("字幕压制失败：未生成输出视频")
        final_path = sub_out

    final_probe = _probe_media_sync(ffmpeg_exe, final_path, cancel_token)
    actual_dur = round(final_probe.duration_sec if final_probe.duration_sec > 0 else timeline_dur, 3)
    planned_rounded = round(planned_dur, 3)
    drift = round(actual_dur - planned_rounded, 3)

    if clip_count_clipped > 0:
        warnings_acc.append(
            f"限幅前音频峰值达 {peak_db_pre_lim:+.1f}dB（共 {clip_count_clipped} 个窗口超 0dBFS，已由限幅器保护）"
        )

    # Compare the files, not just the requested project duration against the result.
    video_sources = []
    requested = spec if isinstance(spec, TimelineSpec) else norm_spec
    for idx, clip in enumerate(resolved_spec.video_clips):
        if clip.media_type == "image":
            continue
        source = probed_by_key[clip.node_id]
        video_sources.append(
            {
                **measured_video_spec(source.width, source.height, source.duration_sec),
                "clip_id": clip.clip_id,
                "title": clip.title,
                "requested_in_sec": requested.video_clips[idx].in_sec,
                "requested_out_sec": requested.video_clips[idx].out_sec,
                "in_sec": used_ranges[clip.clip_id][0],
                "out_sec": used_ranges[clip.clip_id][1],
            }
        )
    qc: dict[str, Any] = {
        "video_sources": video_sources,
        "video_output": measured_video_spec(final_probe.width, final_probe.height, final_probe.duration_sec),
        "planned_duration_sec": planned_rounded,
        "actual_duration_sec": actual_dur,
        "duration_drift_sec": drift,
        "peak_db_pre_limiter": peak_db_pre_lim,
        "clip_count_clipped": clip_count_clipped,
        "unexpected_silences": unexpected_silences,
        "clamped": clamped_ids,
        "warnings": list(dict.fromkeys(warnings_acc)),
    }

    _emit_progress(progress_cb, 100, "渲染完成")
    return TimelineRenderResult(
        path=final_path,
        duration_sec=actual_dur,
        width=target_w,
        height=target_h,
        ratio=resolved_ratio,
        qc=qc,
    )


__all__ = [
    "SUBTITLE_PRESET_STYLES",
    "TimelineRenderCancelled",
    "TimelineRenderResult",
    "render_timeline_media_sync",
]
