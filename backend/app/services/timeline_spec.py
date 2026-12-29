"""Timeline Studio core: `TimelineSpec v1` models, layout math, magnetic anchors, edit-op engine & exports.

Pure Python (no DB, no FFmpeg). Shared by the timeline API, the ARQ renderer, the agent `edit_timeline`
op and the legacy `/rough-cut` endpoint. User-facing error / warning messages are Chinese.
"""

from __future__ import annotations

import copy
import json
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from app.services.subtitle_timing import validate_caption_body
from app.services.timeline_audio import music_segments

if TYPE_CHECKING:  # pragma: no cover - typing only (avoid importing heavy rough_cut at runtime)
    from app.services.rough_cut import RoughCutExportRequest

# ---------------------------------------------------------------------------
# Constants & limits
# ---------------------------------------------------------------------------

TransitionType = Literal["none", "fade_black", "dissolve", "fadewhite", "wipeleft", "slideleft", "circleopen"]
XFADE_TRANSITIONS: frozenset[str] = frozenset({"dissolve", "fadewhite", "wipeleft", "slideleft", "circleopen"})
ALL_TRANSITIONS: frozenset[str] = frozenset({"none", "fade_black", *XFADE_TRANSITIONS})
SubtitlePreset = Literal["cinema_clean", "classic_box", "bold_short", "bold_short_white", "top_caption"]
SUBTITLE_PRESETS: frozenset[str] = frozenset(
    {"cinema_clean", "classic_box", "bold_short", "bold_short_white", "top_caption"}
)
TimelineImageMotion = Literal["none", "ken_burns_in", "ken_burns_out", "pan_left", "pan_right", "shake"]
IMAGE_MOTIONS: frozenset[str] = frozenset({"none", "ken_burns_in", "ken_burns_out", "pan_left", "pan_right", "shake"})
IMAGE_CLIP_DUR: tuple[float, float] = (0.4, 30.0)
DEFAULT_IMAGE_CLIP_SEC = 3.0

_SUBTITLE_PRESET_DISPLAY_COLORS: dict[str, str] = {
    "cinema_clean": "白字柔描边 (#FFFFFF)",
    "classic_box": "白字半透明黑底框 (#FFFFFF)",
    "bold_short": "黄字黑边 (#FFF038)",
    "bold_short_white": "白字黑边 (#FFFFFF)",
    "top_caption": "顶部白字描边 (#FFFFFF)",
}


def subtitle_preset_display_color(preset: str) -> str:
    """Return honest Chinese color & style description for a `SubtitlePreset` (prevents Agent color hallucinations)."""
    key = str(preset or "").strip().lower()
    return _SUBTITLE_PRESET_DISPLAY_COLORS.get(key, _SUBTITLE_PRESET_DISPLAY_COLORS["cinema_clean"])


MAX_VIDEO_CLIPS = 24
MAX_VOICE_CLIPS = 24
MAX_SFX_CLIPS = 48
MAX_SUB_CUES = 200
MAX_TOTAL_SEC = 600.0
MAX_SPEC_BYTES = 65536
SPEED: tuple[float, float] = (0.5, 2.0)
VIDEO_SCALE: tuple[float, float] = (1.0, 2.5)
VIDEO_PAN: tuple[float, float] = (-1.0, 1.0)
VOLUME_DB: tuple[float, float] = (-48.0, 12.0)
FADE: tuple[float, float] = (0.0, 10.0)
HOLD: tuple[float, float] = (0.0, 10.0)
FPS_ALLOWED: frozenset[int] = frozenset({24, 25, 30})
SFX_LANES = 4
LIMITS: dict[str, Any] = {
    "MAX_VIDEO_CLIPS": MAX_VIDEO_CLIPS,
    "MAX_VOICE_CLIPS": MAX_VOICE_CLIPS,
    "MAX_SFX_CLIPS": MAX_SFX_CLIPS,
    "MAX_SUB_CUES": MAX_SUB_CUES,
    "MAX_TOTAL_SEC": MAX_TOTAL_SEC,
    "MAX_SPEC_BYTES": MAX_SPEC_BYTES,
    "SPEED": SPEED,
    "VOLUME_DB": VOLUME_DB,
    "FADE": FADE,
    "HOLD": HOLD,
    "FPS_ALLOWED": FPS_ALLOWED,
    "SFX_LANES": SFX_LANES,
}

MIN_CLIP_SEC = 0.2  # minimum effective duration of a video clip
MIN_SOURCE_SPAN = 0.1  # out_sec must be >= in_sec + 0.1
MAX_XFADE_SEC = 1.5
XFADE_RATIO = 0.35
MIN_XFADE_SEC = 0.04  # below one frame an xfade degenerates into a plain cut
DEFAULT_XFADE_SEC = 0.5
DEFAULT_FADE_BLACK_SEC = 0.25
MAX_FADE_BLACK_SEC = 1.0
MAX_TIMELINE_OPS = 64
DEFAULT_TRANSITION_SFX = "sfx://whoosh_fast_01"
TRANSITION_SFX_RESTRAINT_SEC = 0.3
SUPPORTED_CANVAS_RATIOS: tuple[str, ...] = ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9")
_RATIO_FLOAT: dict[str, float] = {
    "16:9": 16 / 9,
    "9:16": 9 / 16,
    "1:1": 1.0,
    "4:3": 4 / 3,
    "3:4": 3 / 4,
    "21:9": 21 / 9,
}
_RESOLUTION_TABLE: dict[tuple[str, str], tuple[int, int]] = {
    ("16:9", "1080p"): (1920, 1080),
    ("9:16", "1080p"): (1080, 1920),
    ("1:1", "1080p"): (1080, 1080),
    ("4:3", "1080p"): (1440, 1080),
    ("3:4", "1080p"): (1080, 1440),
    ("21:9", "1080p"): (1920, 822),
    ("16:9", "720p"): (1280, 720),
    ("9:16", "720p"): (720, 1280),
    ("1:1", "720p"): (720, 720),
    ("4:3", "720p"): (960, 720),
    ("3:4", "720p"): (720, 960),
    ("21:9", "720p"): (1280, 548),
}
_SFX_ID_RE = re.compile(r"^[a-z0-9_]{2,48}$")
_SRT_TS_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})")
_XML_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ID_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_BLANK_LINES_RE = re.compile(r"\n(?:[ \t]*\n)+")
_TRANSITION_ALIASES: dict[str, str] = {
    "": "none",
    "cut": "none",
    "hard_cut": "none",
    "fade": "fade_black",
    "fadeblack": "fade_black",
    "fade_to_black": "fade_black",
    "black": "fade_black",
    "crossfade": "dissolve",
    "cross_dissolve": "dissolve",
    "xfade": "dissolve",
    "fade_white": "fadewhite",
    "wipe_left": "wipeleft",
    "wipe": "wipeleft",
    "slide_left": "slideleft",
    "slide": "slideleft",
    "circle_open": "circleopen",
    "circle": "circleopen",
}


def normalize_transition_type(value: Any) -> str:
    """Map legacy / alias transition names (`cut`, `fade`, `crossfade`...) onto `TransitionType`."""
    s = str(value if value is not None else "none").strip().lower().replace("-", "_")
    return _TRANSITION_ALIASES.get(s, s)


def normalize_sfx_uri(value: Any) -> str | None:
    """Return canonical `sfx://<id>` (strict `^[a-z0-9_]{2,48}$`) or None when invalid."""
    if value is None:
        return None
    s = str(value).strip()
    if s.lower().startswith("sfx://"):
        s = s[6:]
    s = s.strip().lower()
    if not _SFX_ID_RE.match(s):
        return None
    return f"sfx://{s}"


def _clean_str(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    return _XML_CTRL_CHARS_RE.sub("", str(value)).strip()[:max_len]


def _normalize_cue_text(value: Any) -> str:
    if value is None:
        return ""
    s = _XML_CTRL_CHARS_RE.sub("", str(value))
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _BLANK_LINES_RE.sub("\n", s)
    s = s.strip()
    if len(s) > 500:
        raise ValueError(f"字幕正文有 {len(s)} 字，单条上限 500 字，请分段后重试")
    return s


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class _TLModel(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="ignore")

    @field_validator("title", mode="before", check_fields=False)
    @classmethod
    def _v_title(cls, v: Any) -> str:
        return _clean_str(v, 200)

    @field_validator("clip_id", "node_id", "anchor_clip_id", mode="before", check_fields=False)
    @classmethod
    def _v_ids(cls, v: Any) -> Any:
        if v is None:
            return None
        s = _ID_CTRL_CHARS_RE.sub("", str(v)).strip()
        return s or None


class TimelineTransition(_TLModel):
    type: TransitionType = "none"
    duration_sec: float = 0.0

    @field_validator("type", mode="before")
    @classmethod
    def _v_type(cls, v: Any) -> str:
        return normalize_transition_type(v)


class TimelineVideoClip(_TLModel):
    clip_id: str = Field(..., min_length=1, max_length=64)
    node_id: str = Field(..., min_length=1, max_length=128)
    media_type: Literal["video", "image"] = "video"
    motion: TimelineImageMotion = "none"
    scale: float = Field(default=1.0, ge=1.0, le=2.5)
    pos_x: float = Field(default=0.0, ge=-1.0, le=1.0)
    pos_y: float = Field(default=0.0, ge=-1.0, le=1.0)
    source_version: int | None = None
    source_duration_sec: float | None = None
    title: str = ""
    in_sec: float = 0.0
    out_sec: float
    speed: float = 1.0
    hold_sec: float = 0.0
    volume_db: float = 0.0
    muted: bool = False
    transition_in: TimelineTransition = Field(default_factory=TimelineTransition)

    @model_validator(mode="before")
    @classmethod
    def _v_clip_aliases(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        out = dict(data)
        if ("scale" not in out or out.get("scale") is None) and out.get("zoom") is not None:
            out["scale"] = out.get("zoom")
        raw_mt = str(out.get("media_type") or "video").strip().lower()
        is_img = raw_mt == "image"
        if "motion" in out:
            raw_m = str(out.get("motion") or "").strip().lower()
            if raw_m not in IMAGE_MOTIONS:
                out["motion"] = "ken_burns_in" if is_img else "none"
        return out

    @field_validator("media_type", mode="before")
    @classmethod
    def _v_media_type(cls, v: Any) -> str:
        s = str(v or "video").strip().lower()
        return "image" if s == "image" else "video"

    @field_validator("motion", mode="before")
    @classmethod
    def _v_motion(cls, v: Any) -> str:
        if v is None:
            return "none"
        s = str(v).strip().lower()
        return s if s in IMAGE_MOTIONS else "none"

    @field_validator("scale", mode="before")
    @classmethod
    def _v_scale(cls, v: Any) -> Any:
        if v is None:
            return 1.0
        if isinstance(v, str) and v.strip():
            try:
                num = float(v.strip().rstrip("xX"))
            except ValueError:
                return v
            if math.isfinite(num):
                return _r3(_clamp(num, *VIDEO_SCALE))
            return v
        if _is_finite_number(v):
            return _r3(_clamp(float(v), *VIDEO_SCALE))
        return v

    @field_validator("pos_x", "pos_y", mode="before")
    @classmethod
    def _v_pan_pos(cls, v: Any) -> Any:
        if v is None:
            return 0.0
        if isinstance(v, str) and v.strip():
            try:
                num = float(v.strip())
            except ValueError:
                return v
            if math.isfinite(num):
                return _r3(_clamp(num, *VIDEO_PAN))
            return v
        if _is_finite_number(v):
            return _r3(_clamp(float(v), *VIDEO_PAN))
        return v

    @model_validator(mode="after")
    def _v_default_image_motion(self) -> TimelineVideoClip:
        if self.media_type == "image" and "motion" not in self.model_fields_set:
            self.motion = "ken_burns_in"
        return self

    @field_validator("transition_in", mode="before")
    @classmethod
    def _v_tr(cls, v: Any) -> Any:
        if v is None:
            return {}
        if isinstance(v, str):
            return {"type": v}
        return v


class TimelineVoiceClip(_TLModel):
    clip_id: str = Field(..., min_length=1, max_length=64)
    node_id: str = Field(..., min_length=1, max_length=128)
    source_version: int | None = None
    source_duration_sec: float | None = None
    title: str = ""
    start_sec: float = 0.0
    anchor_clip_id: str | None = None
    anchor_offset_sec: float = 0.0
    in_sec: float = 0.0
    out_sec: float
    volume_db: float = 0.0
    fade_in_sec: float = 0.0
    fade_out_sec: float = 0.0
    muted: bool = False


class TimelineSfxClip(_TLModel):
    clip_id: str = Field(..., min_length=1, max_length=64)
    source_type: Literal["builtin_sfx", "canvas_node"] = "builtin_sfx"
    sfx_id: str | None = None
    node_id: str | None = None
    source_version: int | None = None
    source_duration_sec: float | None = None
    title: str = ""
    lane: int = 0
    start_sec: float = 0.0
    anchor_clip_id: str | None = None
    anchor_offset_sec: float = 0.0
    in_sec: float = 0.0
    out_sec: float
    volume_db: float = -6.0
    fade_in_sec: float = 0.0
    fade_out_sec: float = 0.0
    muted: bool = False

    @model_validator(mode="after")
    def _v_source(self) -> TimelineSfxClip:
        if self.source_type == "builtin_sfx":
            uri = normalize_sfx_uri(self.sfx_id)
            if uri is None:
                raise ValueError(f"内置音效片段 {self.clip_id} 的 sfx_id 无效")
            self.sfx_id = uri
        elif not self.node_id:
            raise ValueError(f"音效片段 {self.clip_id} 缺少 node_id")
        return self


class TimelineBgmSpec(_TLModel):
    source_type: Literal["canvas_node", "builtin_sfx"] = "canvas_node"
    node_id: str | None = None
    sfx_id: str | None = None
    source_version: int | None = None
    source_duration_sec: float | None = None  # additive (optional) — used for loop / anchor math
    title: str = ""
    in_sec: float = 0.0
    volume_db: float = -14.0
    ducking: bool = True
    loop: bool = True
    fade_in_sec: float = 0.5
    fade_out_sec: float = 1.2
    muted: bool = False

    @model_validator(mode="after")
    def _v_source(self) -> TimelineBgmSpec:
        if self.source_type == "builtin_sfx":
            uri = normalize_sfx_uri(self.sfx_id)
            if uri is None:
                raise ValueError("配乐的 sfx_id 无效")
            self.sfx_id = uri
        elif not self.node_id:
            raise ValueError("配乐缺少 node_id")
        return self


class TimelineSubtitleCue(_TLModel):
    id: str = Field(..., min_length=1, max_length=64)
    start_sec: float
    end_sec: float
    text: str = ""
    anchor_clip_id: str | None = None
    anchor_offset_sec: float = 0.0

    @field_validator("text", mode="before")
    @classmethod
    def _v_text(cls, v: Any) -> str:
        return _normalize_cue_text(v)

    @field_validator("id", mode="before")
    @classmethod
    def _v_cue_id(cls, v: Any) -> Any:
        if v is None:
            return v
        return _ID_CTRL_CHARS_RE.sub("", str(v)).strip()


class TimelineSubtitleSpec(_TLModel):
    enabled: bool = True
    source_node_id: str | None = None
    style_preset: SubtitlePreset = "cinema_clean"
    cues: list[TimelineSubtitleCue] = Field(default_factory=list)

    @field_validator("style_preset", mode="before")
    @classmethod
    def _v_preset(cls, v: Any) -> str:
        s = str(v or "").strip().lower()
        return s if s in SUBTITLE_PRESETS else "cinema_clean"


class TimelineSpec(_TLModel):
    schema_version: Literal[1] = 1
    revision: int = 0
    canvas_ratio: str = "auto"
    resolution: Literal["720p", "1080p"] = "720p"
    fps: int = 24
    clip_audio_mode: Literal["keep", "duck", "mute"] = "duck"
    loudness_normalize: bool = False
    video_clips: list[TimelineVideoClip] = Field(..., min_length=1)
    voice_clips: list[TimelineVoiceClip] = Field(default_factory=list)
    sfx_clips: list[TimelineSfxClip] = Field(default_factory=list)
    bgm: TimelineBgmSpec | None = None
    subtitle: TimelineSubtitleSpec | None = None


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class ClipLayout:
    clip_id: str
    start_sec: float
    end_sec: float
    effective_duration_sec: float
    transition_type: str
    transition_sec: float


@dataclass
class TimelineLayout:
    clips: list[ClipLayout]
    total_duration_sec: float
    by_id: dict[str, ClipLayout]


@dataclass
class MediaRefInfo:
    node_id: str
    node_type: str
    active_version: int | None
    duration_sec: float | None
    has_media: bool
    title: str = ""


@dataclass
class SfxRefInfo:
    sfx_id: str  # "sfx://x"
    title: str
    duration_sec: float


@dataclass
class MediaRef:
    key: str  # node_id or "sfx://x"
    node_id: str | None
    sfx_id: str | None
    role: Literal["video", "voice", "sfx", "bgm"]
    node_type: str | None = None


@dataclass
class MediaRefReport:
    offline: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    clamped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class TimelineOpsResult:
    spec: TimelineSpec
    change_summary: list[str]
    warnings: list[str]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _r3(x: float) -> float:
    return round(float(x) + 0.0, 3) + 0.0


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _is_finite_number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(float(v))


def _positive_or_none(v: Any) -> float | None:
    if _is_finite_number(v) and float(v) > 0:
        return float(v)
    return None


def clip_play_duration(clip: TimelineVideoClip) -> float:
    speed = clip.speed if clip.speed > 0 else 1.0
    return max(0.0, clip.out_sec - clip.in_sec) / speed


def clip_effective_duration(clip: TimelineVideoClip) -> float:
    """d_i = (out - in) / speed + hold (>= 0.2s)."""
    return max(MIN_CLIP_SEC, clip_play_duration(clip) + max(0.0, clip.hold_sec))


def _audio_len(item: TimelineVoiceClip | TimelineSfxClip) -> float:
    return max(0.0, item.out_sec - item.in_sec)


def _all_ids(spec: TimelineSpec) -> set[str]:
    ids: set[str] = set()
    ids.update(c.clip_id for c in spec.video_clips)
    ids.update(c.clip_id for c in spec.voice_clips)
    ids.update(c.clip_id for c in spec.sfx_clips)
    if spec.subtitle is not None:
        ids.update(c.id for c in spec.subtitle.cues)
    return ids


def _next_id(prefix: str, existing: Iterable[str]) -> str:
    existing_set = set(existing)
    pat = re.compile(rf"^{re.escape(prefix)}_(\d+)$")
    mx = 0
    for e in existing_set:
        m = pat.match(e)
        if m:
            mx = max(mx, int(m.group(1)))
    n = mx + 1
    while True:
        cand = f"{prefix}_{n:02d}"
        if cand not in existing_set:
            return cand
        n += 1


def _coerce_spec(spec: TimelineSpec | Mapping[str, Any]) -> TimelineSpec:
    if isinstance(spec, TimelineSpec):
        return spec
    if isinstance(spec, Mapping):
        return TimelineSpec.model_validate(dict(spec))
    raise ValueError("时间轴数据格式无效：需要 JSON 对象")


def _format_validation_error(exc: ValidationError) -> str:
    errs = exc.errors()
    if not errs:
        return "时间轴数据格式无效"
    first = errs[0]
    loc = ".".join(str(p) for p in first.get("loc", ()))
    msg = str(first.get("msg") or "")
    more = f"（另有 {len(errs) - 1} 处问题）" if len(errs) > 1 else ""
    return f"时间轴数据格式无效：{loc} {msg}{more}".strip()


def _dedupe(seq: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for s in seq:
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _spec_json_bytes(spec: TimelineSpec) -> int:
    return len(json.dumps(spec_to_storage_dict(spec), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


# ---------------------------------------------------------------------------
# Layout & anchors
# ---------------------------------------------------------------------------


def compute_timeline_layout(spec: TimelineSpec) -> TimelineLayout:
    """Lay out V1: xfade transitions overlap (clamped), `none` / `fade_black` butt-join; first clip at 0."""
    clips: list[ClipLayout] = []
    prev_end = 0.0
    prev_d = 0.0
    for idx, clip in enumerate(spec.video_clips):
        d = clip_effective_duration(clip)
        ttype = clip.transition_in.type if idx > 0 else "none"
        req = max(0.0, float(clip.transition_in.duration_sec or 0.0))
        t = 0.0
        if idx == 0:
            start = 0.0
        elif ttype in XFADE_TRANSITIONS:
            t = min(req, MAX_XFADE_SEC, XFADE_RATIO * min(prev_d, d))
            if t < MIN_XFADE_SEC:
                ttype, t = "none", 0.0
            start = prev_end - t
        else:
            start = prev_end
            if ttype == "fade_black":
                base = req if req > 0 else DEFAULT_FADE_BLACK_SEC
                t = min(base, MAX_FADE_BLACK_SEC, 0.2 * min(prev_d, d))
            else:
                ttype = "none"
        end = start + d
        clips.append(
            ClipLayout(
                clip_id=clip.clip_id,
                start_sec=round(start, 4),
                end_sec=round(end, 4),
                effective_duration_sec=round(d, 4),
                transition_type=ttype,
                transition_sec=round(t, 4),
            )
        )
        prev_end, prev_d = end, d
    total = round(max((c.end_sec for c in clips), default=0.0), 4)
    return TimelineLayout(clips=clips, total_duration_sec=total, by_id={c.clip_id: c for c in clips})


def _clip_at(layout: TimelineLayout, t: float) -> ClipLayout:
    """Clip whose span contains `t` (the later clip wins inside an xfade overlap)."""
    chosen = layout.clips[0]
    for cl in layout.clips:
        if cl.start_sec <= t + 1e-6:
            chosen = cl
        else:
            break
    return chosen


def resolve_timeline_anchors(spec: TimelineSpec) -> tuple[TimelineSpec, list[str]]:
    """Recompute `start_sec = max(0, clip_start + offset)` for anchored voice/SFX/subtitle cues.

    Dangling anchors (clip removed) are detached keeping the current absolute time, with a warning.
    Subtitle cues keep their duration (end shifts with start).
    """
    new = spec.model_copy(deep=True)
    layout = compute_timeline_layout(new)
    warnings: list[str] = []
    for label, items in (("配音", new.voice_clips), ("音效", new.sfx_clips)):
        for item in items:
            aid = item.anchor_clip_id
            if not aid:
                item.anchor_clip_id = None
                continue
            cl = layout.by_id.get(aid)
            if cl is None:
                warnings.append(
                    f"{label} {item.clip_id} 的锚定镜头 {aid} 已不存在，已解除锚定并保留绝对时间 {item.start_sec:.2f}s"
                )
                item.anchor_clip_id = None
                item.anchor_offset_sec = 0.0
                continue
            item.start_sec = _r3(max(0.0, cl.start_sec + item.anchor_offset_sec))
    if new.subtitle is not None:
        dangling = 0
        for cue in new.subtitle.cues:
            dur = max(0.05, cue.end_sec - cue.start_sec)
            aid = cue.anchor_clip_id
            if not aid:
                cue.anchor_clip_id = None
                continue
            cl = layout.by_id.get(aid)
            if cl is None:
                dangling += 1
                cue.anchor_clip_id = None
                cue.anchor_offset_sec = 0.0
                continue
            cue.start_sec = _r3(max(0.0, cl.start_sec + cue.anchor_offset_sec))
            cue.end_sec = _r3(cue.start_sec + dur)
        if dangling:
            warnings.append(f"{dangling} 条字幕的锚定镜头已不存在，已解除锚定并保留绝对时间")
    return new, warnings


def _auto_anchor_cues(layout: TimelineLayout, cues: list[TimelineSubtitleCue]) -> None:
    for cue in cues:
        if cue.anchor_clip_id and cue.anchor_clip_id in layout.by_id:
            cl = layout.by_id[cue.anchor_clip_id]
            cue.anchor_offset_sec = _r3(cue.start_sec - cl.start_sec)
            continue
        cl = _clip_at(layout, cue.start_sec)
        cue.anchor_clip_id = cl.clip_id
        cue.anchor_offset_sec = _r3(cue.start_sec - cl.start_sec)


def split_video_clip(
    spec: TimelineSpec,
    clip_id: str,
    at_timeline_sec: float,
    new_clip_id: str | None = None,
) -> tuple[TimelineSpec, list[str]]:
    """Split a video clip at a timeline time; anchored audio / cues re-anchor to the half containing
    their absolute start."""
    resolved, warnings = resolve_timeline_anchors(spec)
    idx = next((i for i, c in enumerate(resolved.video_clips) if c.clip_id == clip_id), None)
    if idx is None:
        raise ValueError(f"找不到视频片段 {clip_id}")
    if not _is_finite_number(at_timeline_sec):
        raise ValueError("切分时间必须是有限数字")
    if len(resolved.video_clips) >= MAX_VIDEO_CLIPS:
        raise ValueError(f"视频片段数量已达上限（{MAX_VIDEO_CLIPS}），无法继续切分")
    at = float(at_timeline_sec)
    layout = compute_timeline_layout(resolved)
    cl = layout.by_id[clip_id]
    clip = resolved.video_clips[idx]
    local = at - cl.start_sec
    if local <= 1e-6 or local >= cl.effective_duration_sec - 1e-6:
        raise ValueError(f"切分点 {at:.2f}s 不在片段 {clip_id} 的时间范围内（{cl.start_sec:.2f}-{cl.end_sec:.2f}s）")
    play = clip_play_duration(clip)
    if local >= play - 1e-6:
        raise ValueError(f"切分点 {at:.2f}s 位于片段 {clip_id} 的尾帧定格段，无法切分")
    existing = _all_ids(resolved)
    if new_clip_id:
        new_id = str(new_clip_id).strip()
        if not new_id or new_id in existing:
            raise ValueError(f"新片段 ID {new_clip_id} 已存在或无效")
    else:
        new_id = _next_id("v", existing)
    if clip.media_type == "image":
        first_dur = local
        second_dur = play - local
        if first_dur < IMAGE_CLIP_DUR[0] - 1e-6 or second_dur < IMAGE_CLIP_DUR[0] - 1e-6:
            raise ValueError(f"切分点 {at:.2f}s 距离图片片段 {clip_id} 的边界过近（每段需 ≥{IMAGE_CLIP_DUR[0]:g}s）")
        first = clip.model_copy(update={"in_sec": 0.0, "out_sec": _r3(first_dur), "hold_sec": 0.0}, deep=True)
        second = clip.model_copy(
            update={
                "clip_id": new_id,
                "in_sec": 0.0,
                "out_sec": _r3(second_dur),
                "hold_sec": clip.hold_sec,
                "transition_in": TimelineTransition(),
                "title": _clean_str(f"{clip.title or clip_id}·后段", 200),
            },
            deep=True,
        )
    else:
        src = _r3(clip.in_sec + local * clip.speed)
        if src < clip.in_sec + MIN_SOURCE_SPAN - 1e-6 or src > clip.out_sec - MIN_SOURCE_SPAN + 1e-6:
            raise ValueError(f"切分点 {at:.2f}s 距离片段 {clip_id} 的边界过近（需 ≥0.1s 素材）")
        left_play = (src - clip.in_sec) / clip.speed
        right_play = (clip.out_sec - src) / clip.speed + clip.hold_sec
        if min(left_play, right_play) < MIN_CLIP_SEC - 1e-6:
            raise ValueError("切分点距离边界过近，每段播放时长至少为 0.2 秒")
        first = clip.model_copy(update={"out_sec": _r3(src), "hold_sec": 0.0}, deep=True)
        second = clip.model_copy(
            update={
                "clip_id": new_id,
                "in_sec": _r3(src),
                "hold_sec": clip.hold_sec,
                "transition_in": TimelineTransition(),
                "title": _clean_str(f"{clip.title or clip_id}·后段", 200),
            },
            deep=True,
        )
    resolved.video_clips[idx] = first
    resolved.video_clips.insert(idx + 1, second)
    for item in [*resolved.voice_clips, *resolved.sfx_clips]:
        if item.anchor_clip_id == clip_id:
            old_off = item.start_sec - cl.start_sec
            if old_off >= local - 1e-6:
                item.anchor_clip_id = new_id
                item.anchor_offset_sec = _r3(old_off - local)
    if resolved.subtitle is not None:
        for cue in resolved.subtitle.cues:
            if cue.anchor_clip_id == clip_id:
                old_off = cue.start_sec - cl.start_sec
                if old_off >= local - 1e-6:
                    cue.anchor_clip_id = new_id
                    cue.anchor_offset_sec = _r3(old_off - local)
    out, w2 = resolve_timeline_anchors(resolved)
    return out, _dedupe([*warnings, *w2])


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


def _check_count(items: Any, limit: int, label: str) -> None:
    if isinstance(items, list) and len(items) > limit:
        raise ValueError(f"{label}数量 {len(items)} 超过上限（{limit}）")


def _clamp_field(obj: Any, attr: str, lo: float, hi: float, label: str, warnings: list[str]) -> None:
    v = float(getattr(obj, attr))
    nv = _clamp(v, lo, hi)
    if abs(nv - v) > 1e-9:
        warnings.append(f"{label} 的 {attr}={v:g} 超出范围 [{lo:g}, {hi:g}]，已钳制为 {nv:g}")
    setattr(obj, attr, nv)


def _clamp_source_span(obj: Any, label: str, warnings: list[str]) -> None:
    if getattr(obj, "media_type", "video") == "image":
        if obj.in_sec < 0:
            warnings.append(f"{label} 入点为负数，已改为 0")
            obj.in_sec = 0.0
        span = float(obj.out_sec) - float(obj.in_sec)
        if span < IMAGE_CLIP_DUR[0] - 1e-6:
            warnings.append(f"{label} 图片停留时长过短，已调整为至少 {IMAGE_CLIP_DUR[0]:g}s")
            obj.out_sec = obj.in_sec + IMAGE_CLIP_DUR[0]
        elif span > IMAGE_CLIP_DUR[1] + 1e-6:
            warnings.append(f"{label} 图片停留时长超过 {IMAGE_CLIP_DUR[1]:g}s，已截断")
            obj.out_sec = obj.in_sec + IMAGE_CLIP_DUR[1]
        obj.in_sec = _r3(obj.in_sec)
        obj.out_sec = _r3(obj.out_sec)
        return
    src_dur = _positive_or_none(obj.source_duration_sec)
    if obj.in_sec < 0:
        warnings.append(f"{label} 入点为负数，已改为 0")
        obj.in_sec = 0.0
    if src_dur is not None and obj.out_sec > src_dur + 1e-3:
        warnings.append(f"{label} 出点 {obj.out_sec:.2f}s 超过素材时长 {src_dur:.2f}s，已截断")
        obj.out_sec = src_dur
    if obj.out_sec < obj.in_sec + MIN_SOURCE_SPAN - 1e-6:
        new_out = obj.in_sec + MIN_SOURCE_SPAN
        if src_dur is not None and new_out > src_dur + 1e-6:
            obj.in_sec = max(0.0, src_dur - MIN_SOURCE_SPAN)
            new_out = obj.in_sec + MIN_SOURCE_SPAN
        warnings.append(f"{label} 入出点间隔过短，已调整为至少 {MIN_SOURCE_SPAN:g}s")
        obj.out_sec = new_out
    obj.in_sec = _r3(obj.in_sec)
    obj.out_sec = _r3(obj.out_sec)


def _clamp_audio_item(item: TimelineVoiceClip | TimelineSfxClip, label: str, warnings: list[str]) -> None:
    _clamp_source_span(item, label, warnings)
    _clamp_field(item, "volume_db", *VOLUME_DB, label, warnings)
    _clamp_field(item, "fade_in_sec", *FADE, label, warnings)
    _clamp_field(item, "fade_out_sec", *FADE, label, warnings)
    length = _audio_len(item)
    item.fade_in_sec = _r3(min(item.fade_in_sec, length))
    item.fade_out_sec = _r3(min(item.fade_out_sec, length))
    if item.start_sec < 0:
        item.start_sec = 0.0
    item.start_sec = _r3(item.start_sec)
    item.anchor_offset_sec = _r3(_clamp(item.anchor_offset_sec, -MAX_TOTAL_SEC, MAX_TOTAL_SEC))
    if not item.anchor_clip_id:
        item.anchor_clip_id = None


def normalize_timeline_spec(raw: dict | TimelineSpec) -> tuple[TimelineSpec, list[str]]:
    """Validate + clamp a timeline spec. Raises ValueError (Chinese) on hard violations:
    empty video track, count limits, > 600s total, > 64KB serialized, NaN/Inf or malformed data."""
    if isinstance(raw, TimelineSpec):
        data: dict[str, Any] = raw.model_dump(mode="python")
    elif isinstance(raw, Mapping):
        data = copy.deepcopy(dict(raw))
    else:
        raise ValueError("时间轴数据格式无效：需要 JSON 对象")
    warnings: list[str] = []
    vids = data.get("video_clips")
    if not isinstance(vids, list) or not vids:
        raise ValueError("时间轴至少需要一个视频片段")
    _check_count(vids, MAX_VIDEO_CLIPS, "视频片段")
    for idx_v, raw_vc in enumerate(vids):
        if not isinstance(raw_vc, Mapping):
            continue
        vc_mut = dict(raw_vc)
        cid_hint = str(vc_mut.get("clip_id") or f"v_{idx_v + 1:02d}").strip()
        is_img_hint = str(vc_mut.get("media_type") or "video").strip().lower() == "image"
        lbl_hint = f"图片片段 {cid_hint}" if is_img_hint else f"视频片段 {cid_hint}"
        if ("scale" not in vc_mut or vc_mut.get("scale") is None) and vc_mut.get("zoom") is not None:
            vc_mut["scale"] = vc_mut.get("zoom")
        for attr_k, (lo_b, hi_b) in (
            ("scale", VIDEO_SCALE),
            ("pos_x", VIDEO_PAN),
            ("pos_y", VIDEO_PAN),
        ):
            rv = vc_mut.get(attr_k)
            if _is_finite_number(rv):
                fv = float(rv)
                nv = _clamp(fv, lo_b, hi_b)
                if abs(nv - fv) > 1e-9:
                    warnings.append(f"{lbl_hint} 的 {attr_k}={fv:g} 超出范围 [{lo_b:g}, {hi_b:g}]，已钳制为 {nv:g}")
                vc_mut[attr_k] = _r3(nv)
        vids[idx_v] = vc_mut
    _check_count(data.get("voice_clips"), MAX_VOICE_CLIPS, "配音片段")
    _check_count(data.get("sfx_clips"), MAX_SFX_CLIPS, "音效片段")
    sub_raw = data.get("subtitle")
    if isinstance(sub_raw, Mapping):
        _check_count(sub_raw.get("cues"), MAX_SUB_CUES, "字幕条")
    fps_raw = data.get("fps", 24)
    fps_val = 24
    if _is_finite_number(fps_raw):
        fps_val = int(round(float(fps_raw)))
    elif isinstance(fps_raw, str) and fps_raw.strip().isdigit():
        fps_val = int(fps_raw.strip())
    elif fps_raw is not None:
        warnings.append("fps 无效，已改为 24")
    if fps_val not in FPS_ALLOWED:
        nearest = min(sorted(FPS_ALLOWED), key=lambda f: abs(f - fps_val))
        warnings.append(f"fps={fps_val} 不受支持，已改为 {nearest}")
        fps_val = nearest
    data["fps"] = fps_val
    if data.get("schema_version") is None:
        data["schema_version"] = 1
    try:
        spec = TimelineSpec.model_validate(data)
    except ValidationError as exc:
        raise ValueError(_format_validation_error(exc)) from None

    spec.revision = max(0, int(spec.revision))
    ratio = str(spec.canvas_ratio or "auto").strip()
    if ratio not in ("auto", *SUPPORTED_CANVAS_RATIOS):
        warnings.append(f"画幅 {ratio} 不受支持，已改为 auto")
        ratio = "auto"
    spec.canvas_ratio = ratio

    all_ids = _all_ids(spec)
    seen: set[str] = set()

    def _uniq(cid: str, prefix: str) -> str:
        if cid in seen:
            new_id = _next_id(prefix, seen | all_ids)
            warnings.append(f"片段 ID {cid} 重复，已重命名为 {new_id}")
            cid = new_id
        seen.add(cid)
        all_ids.add(cid)
        return cid

    for idx, clip in enumerate(spec.video_clips):
        clip.clip_id = _uniq(clip.clip_id, "v")
        label = f"图片片段 {clip.clip_id}" if clip.media_type == "image" else f"视频片段 {clip.clip_id}"
        if clip.media_type == "image":
            if abs(float(clip.speed) - 1.0) > 1e-6:
                warnings.append(f"{label} 为图片素材，倍速已保持为 1x")
            clip.speed = 1.0
        else:
            _clamp_field(clip, "speed", *SPEED, label, warnings)
        _clamp_field(clip, "scale", *VIDEO_SCALE, label, warnings)
        _clamp_field(clip, "pos_x", *VIDEO_PAN, label, warnings)
        _clamp_field(clip, "pos_y", *VIDEO_PAN, label, warnings)
        clip.scale = _r3(clip.scale)
        clip.pos_x = _r3(clip.pos_x)
        clip.pos_y = _r3(clip.pos_y)
        _clamp_field(clip, "volume_db", *VOLUME_DB, label, warnings)
        _clamp_field(clip, "hold_sec", *HOLD, label, warnings)
        clip.hold_sec = _r3(clip.hold_sec)
        _clamp_source_span(clip, label, warnings)
        tr = clip.transition_in
        if idx == 0:
            if tr.type != "none":
                warnings.append(f"首镜 {clip.clip_id} 不支持入场转场，已忽略")
            tr.type, tr.duration_sec = "none", 0.0
        elif tr.type == "none":
            tr.duration_sec = 0.0
        else:
            tr.duration_sec = _r3(_clamp(tr.duration_sec, 0.0, MAX_XFADE_SEC))
            if tr.duration_sec <= 0:
                tr.duration_sec = DEFAULT_XFADE_SEC if tr.type in XFADE_TRANSITIONS else DEFAULT_FADE_BLACK_SEC
    for item in spec.voice_clips:
        item.clip_id = _uniq(item.clip_id, "vo")
        _clamp_audio_item(item, f"配音 {item.clip_id}", warnings)
    for item in spec.sfx_clips:
        item.clip_id = _uniq(item.clip_id, "sfx")
        label = f"音效 {item.clip_id}"
        _clamp_audio_item(item, label, warnings)
        if not 0 <= item.lane < SFX_LANES:
            nl = int(_clamp(item.lane, 0, SFX_LANES - 1))
            warnings.append(f"{label} 的泳道 {item.lane} 超出范围，已改为 {nl}")
            item.lane = nl
    if spec.bgm is not None:
        bgm = spec.bgm
        if bgm.in_sec < 0:
            bgm.in_sec = 0.0
        bdur = _positive_or_none(bgm.source_duration_sec)
        if bdur is not None and bgm.in_sec >= bdur - 0.1:
            warnings.append("配乐入点超过素材时长，已改为 0")
            bgm.in_sec = 0.0
        bgm.in_sec = _r3(bgm.in_sec)
        _clamp_field(bgm, "volume_db", *VOLUME_DB, "配乐", warnings)
        _clamp_field(bgm, "fade_in_sec", *FADE, "配乐", warnings)
        _clamp_field(bgm, "fade_out_sec", *FADE, "配乐", warnings)
    if spec.subtitle is not None:
        kept: list[TimelineSubtitleCue] = []
        dropped = 0
        max_cue_end = MAX_TOTAL_SEC + 60.0
        for cue in spec.subtitle.cues:
            if not cue.text.strip():
                dropped += 1
                continue
            cue.id = _uniq(cue.id, "sub")
            if cue.start_sec > MAX_TOTAL_SEC:
                warnings.append(f"字幕 {cue.id} 开始时间超过上限 {MAX_TOTAL_SEC:g}s，已钳制")
            cue.start_sec = _r3(_clamp(cue.start_sec, 0.0, MAX_TOTAL_SEC))
            if cue.end_sec < cue.start_sec + 0.05 - 1e-6:
                warnings.append(f"字幕 {cue.id} 结束时间早于开始时间，已改为持续 0.5s")
                cue.end_sec = cue.start_sec + 0.5
            if cue.end_sec > max_cue_end:
                warnings.append(f"字幕 {cue.id} 结束时间超过上限 {max_cue_end:g}s，已钳制")
                cue.end_sec = max_cue_end
            cue.end_sec = _r3(max(cue.start_sec + 0.05, cue.end_sec))
            cue.anchor_offset_sec = _r3(_clamp(cue.anchor_offset_sec, -MAX_TOTAL_SEC, MAX_TOTAL_SEC))
            if not cue.anchor_clip_id:
                cue.anchor_clip_id = None
            kept.append(cue)
        if dropped:
            warnings.append(f"已移除 {dropped} 条空白字幕")
        kept.sort(key=lambda c: (c.start_sec, c.end_sec))
        spec.subtitle.cues = kept

    layout = compute_timeline_layout(spec)
    if layout.total_duration_sec > MAX_TOTAL_SEC + 1e-6:
        raise ValueError(
            f"时间轴总时长 {layout.total_duration_sec:.1f}s 超过上限 {MAX_TOTAL_SEC:.0f}s，请裁剪或删除部分镜头"
        )
    size = _spec_json_bytes(spec)
    if size > MAX_SPEC_BYTES:
        raise ValueError(f"时间轴数据过大（{size // 1024}KB，上限 {MAX_SPEC_BYTES // 1024}KB），请减少片段或字幕条数")
    return spec, _dedupe(warnings)


# ---------------------------------------------------------------------------
# Media integrity
# ---------------------------------------------------------------------------

_ROLE_EXPECTED_TYPES: dict[str, frozenset[str]] = {
    "video": frozenset({"video", "image"}),
    "voice": frozenset({"audio"}),
    "sfx": frozenset({"audio"}),
    "bgm": frozenset({"audio"}),
}


def _iter_media_items(spec: TimelineSpec) -> list[tuple[str, str, Any]]:
    """[(label_id, role, item)] for node-backed items (incl. builtin SFX keyed by sfx uri)."""
    out: list[tuple[str, str, Any]] = []
    out.extend((c.clip_id, "video", c) for c in spec.video_clips)
    out.extend((c.clip_id, "voice", c) for c in spec.voice_clips)
    out.extend((c.clip_id, "sfx", c) for c in spec.sfx_clips)
    if spec.bgm is not None:
        out.append(("bgm", "bgm", spec.bgm))
    return out


def _item_key(item: Any) -> str | None:
    if getattr(item, "source_type", "canvas_node") == "builtin_sfx":
        return getattr(item, "sfx_id", None)
    return getattr(item, "node_id", None)


def validate_media_refs(spec: TimelineSpec, refs: Mapping[str, MediaRefInfo]) -> MediaRefReport:
    """Classify referenced media as offline / updated / would-be-clamped. Does NOT mutate `spec`.

    `refs` is keyed by node_id (and optionally by "sfx://id" for builtin SFX). Builtin SFX without an
    entry in `refs` are not flagged (they are validated through the SFX catalog instead).
    """
    report = MediaRefReport()
    for label_id, role, item in _iter_media_items(spec):
        key = _item_key(item)
        is_builtin = getattr(item, "source_type", "canvas_node") == "builtin_sfx"
        info = refs.get(key) if key else None
        if info is None:
            if is_builtin:
                continue
            report.offline.append(label_id)
            report.warnings.append(f"{label_id} 引用的素材 {key or '?'} 已不存在或不属于当前画布")
            continue
        if not info.has_media:
            report.offline.append(label_id)
            report.warnings.append(f"{label_id} 引用的素材「{info.title or key}」没有可用媒体")
            continue
        expected = _ROLE_EXPECTED_TYPES[role]
        if not is_builtin and info.node_type and info.node_type not in expected:
            report.offline.append(label_id)
            report.warnings.append(f"{label_id} 引用的节点类型为 {info.node_type}，与轨道类型不符")
            continue
        if role == "video":
            if info.node_type:
                is_image_clip = info.node_type == "image"
            else:
                is_image_clip = getattr(item, "media_type", "video") == "image"
        else:
            is_image_clip = False
        src_ver = getattr(item, "source_version", None)
        if info.active_version is not None and src_ver is not None and info.active_version != src_ver:
            report.updated.append(label_id)
        if is_image_clip:
            # Image clips have synthetic display durations (0.4~30s); never clamp against image2 0.04s probe!
            continue
        dur = _positive_or_none(info.duration_sec)
        out_sec = getattr(item, "out_sec", None)
        if dur is not None and out_sec is not None and out_sec > dur + 0.05:
            report.clamped.append(label_id)
            report.warnings.append(f"{label_id} 出点 {out_sec:.2f}s 超过素材当前时长 {dur:.2f}s，渲染时将自动截断")
        if role == "bgm" and dur is not None and item.in_sec >= dur:
            report.clamped.append(label_id)
    return report


def clamp_to_media(
    spec: TimelineSpec,
    refs: Mapping[str, MediaRefInfo],
    *,
    refresh_snapshot: bool = False,
) -> tuple[TimelineSpec, list[str]]:
    """Clamp `out_sec` (and `in_sec`) to the current media duration. With `refresh_snapshot=True` also
    update `source_version` / `source_duration_sec` ("重新对齐")."""
    new = spec.model_copy(deep=True)
    warnings: list[str] = []
    for label_id, role, item in _iter_media_items(new):
        key = _item_key(item)
        info = refs.get(key) if key else None
        if info is None or not info.has_media:
            continue
        if role == "video":
            if info.node_type:
                is_image_clip = info.node_type == "image"
            else:
                is_image_clip = getattr(item, "media_type", "video") == "image"
        else:
            is_image_clip = False
        if is_image_clip:
            if getattr(item, "media_type", "video") != "image":
                item.media_type = "image"
                if item.motion == "none":
                    item.motion = "ken_burns_in"
            if item.in_sec < 0:
                item.in_sec = 0.0
            span = float(item.out_sec) - float(item.in_sec)
            if span < IMAGE_CLIP_DUR[0] - 1e-6:
                warnings.append(f"{label_id} 图片停留时长过短，已调整为 {IMAGE_CLIP_DUR[0]:g}s")
                item.out_sec = _r3(item.in_sec + IMAGE_CLIP_DUR[0])
            elif span > IMAGE_CLIP_DUR[1] + 1e-6:
                warnings.append(f"{label_id} 图片停留时长超过 {IMAGE_CLIP_DUR[1]:g}s，已截断")
                item.out_sec = _r3(item.in_sec + IMAGE_CLIP_DUR[1])
            item.in_sec = _r3(item.in_sec)
            item.out_sec = _r3(item.out_sec)
            if refresh_snapshot and info.active_version is not None:
                item.source_version = info.active_version
            continue
        if role == "video" and info.node_type == "video" and getattr(item, "media_type", "video") != "video":
            item.media_type = "video"
        dur = _positive_or_none(info.duration_sec)
        if label_id == "bgm":
            if dur is not None and item.in_sec >= dur - 0.1:
                item.in_sec = 0.0
                warnings.append("配乐入点超过素材新时长，已改为 0")
        elif dur is not None:
            if item.out_sec > dur + 1e-3:
                warnings.append(f"{label_id} 出点 {item.out_sec:.2f}s 已截断到素材时长 {dur:.2f}s")
                item.out_sec = _r3(dur)
            if item.out_sec < item.in_sec + MIN_SOURCE_SPAN:
                item.in_sec = _r3(max(0.0, item.out_sec - MIN_SOURCE_SPAN))
                if item.out_sec < item.in_sec + MIN_SOURCE_SPAN:
                    item.out_sec = _r3(item.in_sec + MIN_SOURCE_SPAN)
        if refresh_snapshot:
            if hasattr(item, "source_duration_sec") and dur is not None:
                item.source_duration_sec = dur
            if info.active_version is not None:
                item.source_version = info.active_version
    resolved, w2 = resolve_timeline_anchors(new)
    return resolved, _dedupe([*warnings, *w2])


def collect_timeline_media_refs(spec: TimelineSpec) -> list[MediaRef]:
    """Deduped media references (muted items included). Builtin SFX keys are `sfx://id`."""
    out: list[MediaRef] = []
    seen: set[str] = set()

    def _add(
        key: str | None,
        node_id: str | None,
        sfx_id: str | None,
        role: Any,
        node_type: str | None = None,
    ) -> None:
        if not key or key in seen:
            return
        seen.add(key)
        out.append(MediaRef(key=key, node_id=node_id, sfx_id=sfx_id, role=role, node_type=node_type))

    for c in spec.video_clips:
        _add(c.node_id, c.node_id, None, "video", "image" if c.media_type == "image" else "video")
    for c in spec.voice_clips:
        _add(c.node_id, c.node_id, None, "voice", "audio")
    for c in spec.sfx_clips:
        if c.source_type == "builtin_sfx":
            _add(c.sfx_id, None, c.sfx_id, "sfx", "audio")
        else:
            _add(c.node_id, c.node_id, None, "sfx", "audio")
    if spec.bgm is not None:
        b = spec.bgm
        if b.source_type == "builtin_sfx":
            _add(b.sfx_id, None, b.sfx_id, "bgm", "audio")
        else:
            _add(b.node_id, b.node_id, None, "bgm", "audio")
    return out


def remap_timeline_node_ids(spec_dict: dict, id_map: Mapping[str, str]) -> dict:
    """Return a copy of a raw spec dict with node ids remapped (clone canvas / template apply).
    Tolerant of malformed input: non-dict input is returned unchanged."""
    if not isinstance(spec_dict, dict):
        return spec_dict
    try:
        out = copy.deepcopy(spec_dict)
    except Exception:  # pragma: no cover - extremely defensive
        return spec_dict
    if not isinstance(id_map, Mapping):
        return out
    mapping = {str(k): str(v) for k, v in id_map.items() if k and v}
    if not mapping:
        return out

    def _remap(d: Any, key: str) -> None:
        if isinstance(d, dict):
            v = d.get(key)
            if isinstance(v, str) and v in mapping:
                d[key] = mapping[v]

    for list_key in ("video_clips", "voice_clips", "sfx_clips"):
        lst = out.get(list_key)
        if isinstance(lst, list):
            for it in lst:
                _remap(it, "node_id")
    _remap(out.get("bgm"), "node_id")
    _remap(out.get("subtitle"), "source_node_id")
    return out


def strip_timeline_snapshots(output: dict) -> dict:
    """Return a copy of a node `output` with `versions[*].timeline_spec` replaced by `has_timeline_spec`."""
    if not isinstance(output, dict):
        return output
    out = dict(output)
    versions = out.get("versions")
    if isinstance(versions, list):
        new_versions: list[Any] = []
        for v in versions:
            if isinstance(v, dict):
                snap = v.get("timeline_spec")
                has_valid_snap = isinstance(snap, dict) and bool(snap)
                if "timeline_spec" in v or "has_timeline_spec" in v or "rendered_revision" in v:
                    nv = {k: val for k, val in v.items() if k != "timeline_spec"}
                    nv.pop("rendered_revision", None)
                    if has_valid_snap:
                        nv["has_timeline_spec"] = True
                        if type(snap.get("revision")) is int and snap["revision"] >= 0:
                            nv["rendered_revision"] = snap["revision"]
                    else:
                        nv.pop("has_timeline_spec", None)
                    new_versions.append(nv)
                else:
                    new_versions.append(v)
            else:
                new_versions.append(v)
        out["versions"] = new_versions
    return out


def bump_revision(spec: TimelineSpec) -> TimelineSpec:
    return spec.model_copy(update={"revision": int(spec.revision) + 1}, deep=True)


def spec_to_storage_dict(spec: TimelineSpec) -> dict:
    return spec.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Edit-op engine (agent `edit_timeline`)
# ---------------------------------------------------------------------------

NodeResolver = Callable[[str], MediaRefInfo | None]
SfxResolver = Callable[[str], SfxRefInfo | None]
AnchorProvider = Callable[[TimelineSpec], list[dict]]


@dataclass
class _OpCtx:
    spec: TimelineSpec
    node_resolver: NodeResolver
    sfx_resolver: SfxResolver
    anchor_provider: AnchorProvider | None
    summary: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _op_num(op: Mapping[str, Any], *keys: str, default: float | None = None) -> float | None:
    for k in keys:
        if k in op and op[k] is not None:
            v = op[k]
            if isinstance(v, str):
                try:
                    v = float(v.strip().rstrip("sS"))
                except ValueError:
                    raise ValueError(f"参数 {k} 必须是数字") from None
            if not _is_finite_number(v):
                raise ValueError(f"参数 {k} 必须是有限数字")
            return float(v)
    return default


def _op_str(op: Mapping[str, Any], *keys: str) -> str | None:
    for k in keys:
        v = op.get(k)
        if v is not None and not isinstance(v, bool | dict | list) and str(v).strip():
            return str(v).strip()
    return None


def _op_bool(op: Mapping[str, Any], key: str) -> bool | None:
    if key not in op or op[key] is None:
        return None
    v = op[key]
    if isinstance(v, bool):
        return v
    if isinstance(v, int | float):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"参数 {key} 必须是布尔值")


def _safe_call(fn: Callable[[str], Any] | None, arg: str) -> Any:
    if fn is None:
        return None
    try:
        return fn(arg)
    except Exception:
        return None


def _match_ref(
    ctx: _OpCtx,
    value: Any,
    items: list[Any],
    label: str,
    *,
    match_sfx: bool = False,
) -> int:
    s = str(value if value is not None else "").strip()
    if not s:
        raise ValueError(f"缺少{label}引用（clip_id 或 target）")
    for i, it in enumerate(items):
        if it.clip_id == s:
            return i
    cands = [i for i, it in enumerate(items) if getattr(it, "node_id", None) == s]
    if not cands and match_sfx:
        uri = normalize_sfx_uri(s)
        if uri:
            cands = [i for i, it in enumerate(items) if getattr(it, "sfx_id", None) == uri]
    if not cands:
        info = _safe_call(ctx.node_resolver, s)
        if isinstance(info, MediaRefInfo) and info.node_id:
            cands = [i for i, it in enumerate(items) if getattr(it, "node_id", None) == info.node_id]
    if not cands:
        avail = "、".join(it.clip_id for it in items[:30]) or "无"
        raise ValueError(f"找不到{label}「{s}」（可用 clip_id：{avail}）")
    if len(cands) > 1:
        ids = "、".join(items[i].clip_id for i in cands)
        raise ValueError(f"「{s}」对应多个{label}（{ids}），请改用 clip_id 指定")
    return cands[0]


def _video_idx(ctx: _OpCtx, value: Any) -> int:
    return _match_ref(ctx, value, ctx.spec.video_clips, "视频片段")


def _op_video_ref(op: Mapping[str, Any]) -> Any:
    return op.get("clip_id") or op.get("target")


def _resolve_node(ctx: _OpCtx, ref: str, expect: str) -> MediaRefInfo:
    info = _safe_call(ctx.node_resolver, ref)
    if not isinstance(info, MediaRefInfo):
        raise ValueError(f"找不到画布节点「{ref}」")
    allowed = _ROLE_EXPECTED_TYPES.get(expect, frozenset({expect}))
    if info.node_type and info.node_type not in allowed:
        expect_label = "视频节点（或图片节点）" if expect == "video" else "音频节点"
        raise ValueError(f"节点「{info.title or ref}」类型为 {info.node_type}，需要{expect_label}")
    if not info.has_media:
        raise ValueError(f"节点「{info.title or ref}」尚未生成可用媒体")
    return info


def _resolve_sfx(ctx: _OpCtx, ref: str) -> SfxRefInfo:
    if normalize_sfx_uri(ref) is None:
        raise ValueError(f"音效 ID「{ref}」格式无效（需为 sfx://小写字母数字下划线）")
    info = _safe_call(ctx.sfx_resolver, ref)
    if not isinstance(info, SfxRefInfo):
        raise ValueError(f'找不到内置音效「{ref}」，请先用 search_workspace(scope="sfx") 检索')
    return info


def _parse_transition(value: Any, duration: float | None) -> TimelineTransition:
    if isinstance(value, Mapping):
        ttype = normalize_transition_type(value.get("type"))
        dur = value.get("duration_sec", duration)
    else:
        ttype = normalize_transition_type(value)
        dur = duration
    if ttype not in ALL_TRANSITIONS:
        raise ValueError(f"不支持的转场类型「{value}」（可选：{'/'.join(sorted(ALL_TRANSITIONS))}）")
    if dur is not None and not _is_finite_number(dur):
        raise ValueError("转场时长必须是有限数字")
    if ttype == "none":
        d = 0.0
    elif dur is None or float(dur) <= 0:
        d = DEFAULT_XFADE_SEC if ttype in XFADE_TRANSITIONS else DEFAULT_FADE_BLACK_SEC
    else:
        d = float(dur)
    return TimelineTransition(type=ttype, duration_sec=d)  # type: ignore[arg-type]


def _insert_index(ctx: _OpCtx, op: Mapping[str, Any], n: int) -> int:
    after = _op_str(op, "after_clip_id", "after")
    before = _op_str(op, "before_clip_id", "before")
    if after:
        return _video_idx(ctx, after) + 1
    if before:
        return _video_idx(ctx, before)
    idx = _op_num(op, "index")
    if idx is not None:
        return int(_clamp(int(idx), 0, n))
    pos = _op_num(op, "position")
    if pos is not None:
        return int(_clamp(int(pos) - 1, 0, n))
    return n


def _new_clip_id(ctx: _OpCtx, op: Mapping[str, Any], prefix: str) -> str:
    existing = _all_ids(ctx.spec)
    want = _op_str(op, "new_clip_id", "clip_id_new")
    if want:
        if want in existing:
            raise ValueError(f"片段 ID {want} 已存在")
        return want[:64]
    return _next_id(prefix, existing)


def _placement(ctx: _OpCtx, op: Mapping[str, Any]) -> tuple[float, str | None, float]:
    layout = compute_timeline_layout(ctx.spec)
    anchor_val = op.get("anchor_clip_id") or op.get("anchor_to") or op.get("anchor_target")
    if anchor_val:
        idx = _video_idx(ctx, anchor_val)
        cl = layout.clips[idx]
        off = _op_num(op, "anchor_offset_sec", "offset_sec")
        if off is None:
            st = _op_num(op, "start_sec", "at_sec")
            off = (st - cl.start_sec) if st is not None else 0.0
        return _r3(max(0.0, cl.start_sec + off)), cl.clip_id, _r3(off)
    st = _op_num(op, "start_sec", "at_sec", default=0.0) or 0.0
    st = max(0.0, st)
    if _op_bool(op, "anchor") is False:
        return _r3(st), None, 0.0
    cl = _clip_at(layout, st)
    return _r3(st), cl.clip_id, _r3(st - cl.start_sec)


def _auto_lane(spec: TimelineSpec, start: float, length: float, exclude: str | None = None) -> int:
    end = start + length
    for lane in range(SFX_LANES):
        busy = any(
            s.lane == lane
            and s.clip_id != exclude
            and s.start_sec < end - 1e-6
            and s.start_sec + _audio_len(s) > start + 1e-6
            for s in spec.sfx_clips
        )
        if not busy:
            return lane
    return 0


def _fmt_anchor(anchor: str | None, off: float) -> str:
    return f"，锚定 {anchor}{off:+.2f}s" if anchor else "（未锚定）"


# --- video ops -------------------------------------------------------------


def _clamp_video_framing_from_op(
    ctx: _OpCtx,
    op: Mapping[str, Any],
    clip_id: str,
    *,
    default_scale: float = 1.0,
    default_pos_x: float = 0.0,
    default_pos_y: float = 0.0,
) -> tuple[float, float, float, bool]:
    raw_scale = _op_num(op, "scale", "zoom")
    raw_px = _op_num(op, "pos_x")
    raw_py = _op_num(op, "pos_y")
    touched = raw_scale is not None or raw_px is not None or raw_py is not None
    eff_scale = default_scale
    eff_px = default_pos_x
    eff_py = default_pos_y
    if raw_scale is not None:
        eff_scale = _clamp(raw_scale, *VIDEO_SCALE)
        if abs(eff_scale - raw_scale) > 1e-9:
            ctx.warnings.append(
                f"{clip_id} 的 scale={raw_scale:g} 超出范围 "
                f"[{VIDEO_SCALE[0]:g}, {VIDEO_SCALE[1]:g}]，已钳制为 {eff_scale:g}"
            )
    if raw_px is not None:
        eff_px = _clamp(raw_px, *VIDEO_PAN)
        if abs(eff_px - raw_px) > 1e-9:
            ctx.warnings.append(
                f"{clip_id} 的 pos_x={raw_px:g} 超出范围 [{VIDEO_PAN[0]:g}, {VIDEO_PAN[1]:g}]，已钳制为 {eff_px:g}"
            )
    if raw_py is not None:
        eff_py = _clamp(raw_py, *VIDEO_PAN)
        if abs(eff_py - raw_py) > 1e-9:
            ctx.warnings.append(
                f"{clip_id} 的 pos_y={raw_py:g} 超出范围 [{VIDEO_PAN[0]:g}, {VIDEO_PAN[1]:g}]，已钳制为 {eff_py:g}"
            )
    return _r3(eff_scale), _r3(eff_px), _r3(eff_py), touched


def _op_add_video(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    ref = _op_str(op, "node_id", "target")
    if not ref:
        raise ValueError("add_video 需要 node_id 或 target")
    if len(ctx.spec.video_clips) >= MAX_VIDEO_CLIPS:
        raise ValueError(f"视频片段数量已达上限（{MAX_VIDEO_CLIPS}）")
    info = _resolve_node(ctx, ref, "video")
    tr = _parse_transition(op.get("transition"), _op_num(op, "transition_sec", "transition_duration_sec"))
    cid = _new_clip_id(ctx, op, "v")
    idx = _insert_index(ctx, op, len(ctx.spec.video_clips))
    title = _op_str(op, "title") or info.title or f"镜头 {idx + 1}"
    eff_scale, eff_px, eff_py, _ = _clamp_video_framing_from_op(ctx, op, cid)
    raw_motion = _op_str(op, "motion")
    if raw_motion is not None and raw_motion not in IMAGE_MOTIONS:
        raise ValueError(f"不支持的镜头动效「{raw_motion}」（可选：{'/'.join(sorted(IMAGE_MOTIONS))}）")
    if info.node_type == "image":
        motion: TimelineImageMotion = raw_motion or "ken_burns_in"  # type: ignore[assignment]
        req_dur = _op_num(op, "duration_sec", "out_sec", default=DEFAULT_IMAGE_CLIP_SEC)
        eff_dur = _clamp(
            float(req_dur if req_dur is not None else DEFAULT_IMAGE_CLIP_SEC),
            *IMAGE_CLIP_DUR,
        )
        if req_dur is not None and abs(eff_dur - float(req_dur)) > 1e-6:
            lo_d, hi_d = IMAGE_CLIP_DUR
            ctx.warnings.append(
                f"图片片段 {cid} 停留时长 {float(req_dur):g}s 超出范围 [{lo_d:g}, {hi_d:g}]，已钳制为 {eff_dur:g}s"
            )
        clip = TimelineVideoClip(
            clip_id=cid,
            node_id=info.node_id,
            media_type="image",
            motion=motion,
            scale=eff_scale,
            pos_x=eff_px,
            pos_y=eff_py,
            source_version=info.active_version,
            source_duration_sec=None,
            title=title,
            in_sec=0.0,
            out_sec=_r3(eff_dur),
            speed=1.0,
            hold_sec=_op_num(op, "hold_sec", default=0.0) or 0.0,
            volume_db=0.0,
            muted=True,
            transition_in=tr,
        )
        ctx.spec.video_clips.insert(idx, clip)
        ctx.summary.append(f"新增图片片段 {cid}（{clip.title} · {eff_dur:g}s · 动效 {motion}）于第 {idx + 1} 位")
        return

    v_motion: TimelineImageMotion = raw_motion or "none"  # type: ignore[assignment]
    dur = _positive_or_none(info.duration_sec)
    if dur is None:
        ctx.warnings.append(f"视频节点「{info.title or ref}」时长未知，按 4.0s 估算")
    in_s = _op_num(op, "in_sec", default=0.0) or 0.0
    out_s = _op_num(op, "out_sec", default=dur if dur is not None else 4.0)
    clip = TimelineVideoClip(
        clip_id=cid,
        node_id=info.node_id,
        motion=v_motion,
        scale=eff_scale,
        pos_x=eff_px,
        pos_y=eff_py,
        source_version=info.active_version,
        source_duration_sec=dur,
        title=title,
        in_sec=in_s,
        out_sec=float(out_s if out_s is not None else 4.0),
        speed=_op_num(op, "speed", default=1.0) or 1.0,
        hold_sec=_op_num(op, "hold_sec", default=0.0) or 0.0,
        volume_db=_op_num(op, "volume_db", default=0.0) or 0.0,
        muted=bool(_op_bool(op, "muted")),
        transition_in=tr,
    )
    ctx.spec.video_clips.insert(idx, clip)
    ctx.summary.append(f"新增视频片段 {cid}（{clip.title}）于第 {idx + 1} 位")


def _op_remove_video(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    idx = _video_idx(ctx, _op_video_ref(op))
    if len(ctx.spec.video_clips) <= 1:
        raise ValueError("不能删除最后一个视频片段")
    clip = ctx.spec.video_clips.pop(idx)
    ctx.summary.append(f"删除视频片段 {clip.clip_id}（{clip.title or clip.node_id}）")


def _op_reorder_videos(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    clips = ctx.spec.video_clips
    order = op.get("order") or op.get("clip_ids")
    if isinstance(order, list) and order:
        idxs = [_video_idx(ctx, v) for v in order]
        if len(set(idxs)) != len(idxs):
            raise ValueError("reorder_videos 的顺序列表中有重复片段")
        if len(idxs) != len(clips):
            missing = [c.clip_id for i, c in enumerate(clips) if i not in set(idxs)]
            raise ValueError(f"reorder_videos 需要列出全部视频片段，缺少：{'、'.join(missing)}")
        ctx.spec.video_clips = [clips[i] for i in idxs]
    else:
        ref = _op_video_ref(op)
        if not ref:
            raise ValueError("reorder_videos 需要 order（全部 clip_id 顺序）或 clip_id + to_index")
        idx = _video_idx(ctx, ref)
        to_idx = _op_num(op, "to_index")
        if to_idx is None:
            pos = _op_num(op, "to_position")
            if pos is None:
                raise ValueError("reorder_videos 需要 to_index 或 to_position")
            to_idx = pos - 1
        target = int(_clamp(int(to_idx), 0, len(clips) - 1))
        clip = clips.pop(idx)
        clips.insert(target, clip)
    ctx.summary.append("调整视频顺序：" + " → ".join(c.clip_id for c in ctx.spec.video_clips))


def _op_shift_cut_frames(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    from app.services.timeline_cuts import shift_cut_frames

    clip_id = op.get("clip_id")
    if not isinstance(clip_id, str) or clip_id not in {clip.clip_id for clip in ctx.spec.video_clips}:
        raise ValueError("移动硬切点需要右侧片段的准确 clip_id。")
    idx = _video_idx(ctx, clip_id)
    ctx.spec, summary = shift_cut_frames(ctx.spec, idx, op.get("frames"), ctx.node_resolver)
    ctx.summary.append(summary)


def _op_trim_video(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    idx = _video_idx(ctx, _op_video_ref(op))
    clip = ctx.spec.video_clips[idx]
    before = (clip.in_sec, clip.out_sec, clip.hold_sec, clip.motion, clip.scale, clip.pos_x, clip.pos_y)
    in_s = _op_num(op, "in_sec")
    out_s = _op_num(op, "out_sec")
    dur = _op_num(op, "duration_sec")
    hold = _op_num(op, "hold_sec")
    raw_motion = _op_str(op, "motion")
    eff_scale, eff_px, eff_py, framing_touched = _clamp_video_framing_from_op(
        ctx,
        op,
        clip.clip_id,
        default_scale=clip.scale,
        default_pos_x=clip.pos_x,
        default_pos_y=clip.pos_y,
    )
    if in_s is None and out_s is None and dur is None and hold is None and raw_motion is None and not framing_touched:
        raise ValueError(
            "trim_video 需要 in_sec / out_sec / duration_sec / hold_sec / motion / scale / pos_x / pos_y 之一"
        )
    if raw_motion is not None:
        if raw_motion not in IMAGE_MOTIONS:
            raise ValueError(f"不支持的镜头动效「{raw_motion}」（可选：{'/'.join(sorted(IMAGE_MOTIONS))}）")
        clip.motion = raw_motion  # type: ignore[assignment]
    if framing_touched:
        clip.scale = eff_scale
        clip.pos_x = eff_px
        clip.pos_y = eff_py
    if clip.media_type == "image":
        if in_s is not None:
            clip.in_sec = max(0.0, in_s)
        if dur is not None:
            target_dur = _clamp(dur, *IMAGE_CLIP_DUR)
            if abs(target_dur - dur) > 1e-6:
                lo_d, hi_d = IMAGE_CLIP_DUR
                ctx.warnings.append(
                    f"{clip.clip_id} 图片停留时长 {dur:g}s 超出范围 [{lo_d:g}, {hi_d:g}]，已钳制为 {target_dur:g}s"
                )
            clip.out_sec = _r3(clip.in_sec + target_dur)
        elif out_s is not None:
            req_span = out_s - clip.in_sec
            target_dur = _clamp(req_span, *IMAGE_CLIP_DUR)
            if abs(target_dur - req_span) > 1e-6:
                lo_d, hi_d = IMAGE_CLIP_DUR
                ctx.warnings.append(
                    f"{clip.clip_id} 图片停留时长超出范围 [{lo_d:g}, {hi_d:g}]，已钳制为 {target_dur:g}s"
                )
            clip.out_sec = _r3(clip.in_sec + target_dur)
        if hold is not None:
            clip.hold_sec = hold
    else:
        if in_s is not None:
            clip.in_sec = max(0.0, in_s)
        if out_s is not None:
            clip.out_sec = out_s
        elif dur is not None:
            clip.out_sec = clip.in_sec + max(MIN_SOURCE_SPAN, dur) * clip.speed
        if hold is not None:
            clip.hold_sec = hold
        src_dur = _positive_or_none(clip.source_duration_sec)
        if src_dur is not None and clip.out_sec > src_dur + 1e-3:
            ctx.warnings.append(f"{clip.clip_id} 出点超过素材时长 {src_dur:.2f}s，已截断")
            clip.out_sec = src_dur
        if clip.out_sec < clip.in_sec + MIN_SOURCE_SPAN:
            raise ValueError(f"{clip.clip_id} 出点必须比入点至少晚 {MIN_SOURCE_SPAN:g}s")
    parts = []
    if abs(before[0] - clip.in_sec) > 1e-6 or abs(before[1] - clip.out_sec) > 1e-6:
        parts.append(f"入出点 {before[0]:.2f}-{before[1]:.2f}s → {clip.in_sec:.2f}-{clip.out_sec:.2f}s")
    if abs(before[2] - clip.hold_sec) > 1e-6:
        parts.append(f"定格 {before[2]:.2f}→{clip.hold_sec:.2f}s")
    if before[3] != clip.motion:
        parts.append(f"动效 {before[3]}→{clip.motion}")
    if abs(before[4] - clip.scale) > 1e-6:
        parts.append(f"缩放 {before[4]:g}x→{clip.scale:g}x")
    if abs(before[5] - clip.pos_x) > 1e-6 or abs(before[6] - clip.pos_y) > 1e-6:
        parts.append(f"构图偏移 ({clip.pos_x:+.2f}, {clip.pos_y:+.2f})")
    ctx.summary.append(f"裁剪 {clip.clip_id}：" + ("；".join(parts) or "无变化"))


def _op_set_video_speed(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    idx = _video_idx(ctx, _op_video_ref(op))
    clip = ctx.spec.video_clips[idx]
    speed = _op_num(op, "speed")
    if speed is None:
        raise ValueError("set_video_speed 需要 speed")
    ns = _clamp(speed, *SPEED)
    if abs(ns - speed) > 1e-9:
        ctx.warnings.append(f"倍速 {speed:g} 超出范围 [{SPEED[0]:g}, {SPEED[1]:g}]，已钳制为 {ns:g}")
    old = clip.speed
    clip.speed = ns
    ctx.summary.append(f"{clip.clip_id} 倍速 {old:g}x → {ns:g}x")


def _op_set_video_audio(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    done = False
    mode = _op_str(op, "clip_audio_mode")
    if mode:
        if mode not in ("keep", "duck", "mute"):
            raise ValueError("clip_audio_mode 只能是 keep / duck / mute")
        ctx.spec.clip_audio_mode = mode  # type: ignore[assignment]
        ctx.summary.append(f"原声模式设为 {mode}")
        done = True
    refs: list[Any] = []
    if isinstance(op.get("clip_ids"), list):
        refs = list(op["clip_ids"])
    elif _op_video_ref(op):
        refs = [_op_video_ref(op)]
    vol = _op_num(op, "volume_db")
    muted = _op_bool(op, "muted")
    for ref in refs:
        clip = ctx.spec.video_clips[_video_idx(ctx, ref)]
        parts = []
        if vol is not None:
            nv = _clamp(vol, *VOLUME_DB)
            if abs(nv - vol) > 1e-9:
                ctx.warnings.append(f"音量 {vol:g}dB 超出范围，已钳制为 {nv:g}dB")
            clip.volume_db = nv
            parts.append(f"音量 {nv:g}dB")
        if muted is not None:
            clip.muted = muted
            parts.append("静音" if muted else "取消静音")
        if parts:
            ctx.summary.append(f"{clip.clip_id} 原声：" + "、".join(parts))
            done = True
    if not done:
        raise ValueError("set_video_audio 需要 clip_id + volume_db/muted，或 clip_audio_mode")


def _op_set_transition(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    ttype = op.get("transition", op.get("transition_type", op.get("kind")))
    if ttype is None:
        raise ValueError("set_transition 需要 transition（转场类型）")
    tr = _parse_transition(ttype, _op_num(op, "duration_sec", "transition_sec"))
    clips = ctx.spec.video_clips
    if _op_bool(op, "all"):
        idxs = list(range(1, len(clips)))
    elif isinstance(op.get("clip_ids"), list):
        idxs = [_video_idx(ctx, v) for v in op["clip_ids"]]
    else:
        idxs = [_video_idx(ctx, _op_video_ref(op))]
    changed: list[str] = []
    for idx in idxs:
        if idx == 0:
            ctx.warnings.append(f"首镜 {clips[0].clip_id} 没有入场切点，转场已忽略")
            continue
        clips[idx].transition_in = tr.model_copy()
        changed.append(clips[idx].clip_id)
    if changed:
        dur_txt = f" {tr.duration_sec:g}s" if tr.type != "none" else ""
        ctx.summary.append(f"设置转场 {tr.type}{dur_txt}：{'、'.join(changed)}（转场作用于该片段入场）")
        if tr.type in XFADE_TRANSITIONS:
            layout = compute_timeline_layout(ctx.spec)
            for cid in changed:
                cl = layout.by_id[cid]
                if cl.transition_sec + 1e-6 < tr.duration_sec:
                    ctx.warnings.append(f"{cid} 转场时长受相邻片段长度限制，实际为 {cl.transition_sec:.2f}s")


def _op_split_video(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    idx = _video_idx(ctx, _op_video_ref(op))
    at = _op_num(op, "at_sec", "at_timeline_sec", "at")
    if at is None:
        raise ValueError("split_video 需要 at_sec（时间轴秒数）")
    cid = ctx.spec.video_clips[idx].clip_id
    before = {c.clip_id for c in ctx.spec.video_clips}
    new_spec, warns = split_video_clip(ctx.spec, cid, at, _op_str(op, "new_clip_id"))
    ctx.spec = new_spec
    ctx.warnings.extend(warns)
    new_clip = next((c for c in new_spec.video_clips if c.clip_id not in before), None)
    new_id = new_clip.clip_id if new_clip is not None else "?"
    if new_clip is not None:
        eff_scale, eff_px, eff_py, touched = _clamp_video_framing_from_op(
            ctx,
            op,
            new_id,
            default_scale=new_clip.scale,
            default_pos_x=new_clip.pos_x,
            default_pos_y=new_clip.pos_y,
        )
        if touched:
            new_clip.scale = eff_scale
            new_clip.pos_x = eff_px
            new_clip.pos_y = eff_py
    ctx.summary.append(f"在 {at:.2f}s 切分 {cid} → {cid} + {new_id}")


_op_add_clip = _op_add_video
_op_update_clip = _op_trim_video
_op_split_clip = _op_split_video


# --- audio ops -------------------------------------------------------------


def _find_audio(ctx: _OpCtx, value: Any, kind: Literal["voice", "sfx", "any"]) -> tuple[str, int]:
    s = str(value if value is not None else "").strip()
    if not s:
        raise ValueError("缺少音频片段引用（clip_id 或 target）")
    if kind in ("voice", "any"):
        for i, it in enumerate(ctx.spec.voice_clips):
            if it.clip_id == s:
                return "voice", i
    if kind in ("sfx", "any"):
        for i, it in enumerate(ctx.spec.sfx_clips):
            if it.clip_id == s:
                return "sfx", i
    if kind == "voice":
        return "voice", _match_ref(ctx, s, ctx.spec.voice_clips, "配音片段")
    if kind == "sfx":
        return "sfx", _match_ref(ctx, s, ctx.spec.sfx_clips, "音效片段", match_sfx=True)
    errors: list[str] = []
    found: list[tuple[str, int]] = []
    for k, items, label in (
        ("voice", ctx.spec.voice_clips, "配音片段"),
        ("sfx", ctx.spec.sfx_clips, "音效片段"),
    ):
        try:
            found.append((k, _match_ref(ctx, s, items, label, match_sfx=(k == "sfx"))))
        except ValueError as exc:
            errors.append(str(exc))
            if "多个" in str(exc):
                raise
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        raise ValueError(f"「{s}」同时匹配配音和音效片段，请改用 clip_id 指定")
    raise ValueError(f"找不到音频片段「{s}」")


def _audio_refs(op: Mapping[str, Any]) -> list[Any]:
    if isinstance(op.get("clip_ids"), list) and op["clip_ids"]:
        return list(op["clip_ids"])
    ref = op.get("clip_id") or op.get("target")
    if not ref:
        raise ValueError("需要 clip_id、target 或 clip_ids")
    return [ref]


def _op_add_voice(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    ref = _op_str(op, "node_id", "target")
    if not ref:
        raise ValueError("add_voice 需要 node_id 或 target（音频节点）")
    if len(ctx.spec.voice_clips) >= MAX_VOICE_CLIPS:
        raise ValueError(f"配音片段数量已达上限（{MAX_VOICE_CLIPS}）")
    info = _resolve_node(ctx, ref, "audio")
    dur = _positive_or_none(info.duration_sec)
    out_s = _op_num(op, "out_sec")
    if out_s is None:
        if dur is None:
            ctx.warnings.append(f"音频节点「{info.title or ref}」时长未知，按 5.0s 估算")
        out_s = dur if dur is not None else 5.0
    start, anchor, off = _placement(ctx, op)
    cid = _new_clip_id(ctx, op, "vo")
    item = TimelineVoiceClip(
        clip_id=cid,
        node_id=info.node_id,
        source_version=info.active_version,
        source_duration_sec=dur,
        title=_op_str(op, "title") or info.title or "配音",
        start_sec=start,
        anchor_clip_id=anchor,
        anchor_offset_sec=off,
        in_sec=_op_num(op, "in_sec", default=0.0) or 0.0,
        out_sec=out_s,
        volume_db=_op_num(op, "volume_db", default=0.0) or 0.0,
        fade_in_sec=_op_num(op, "fade_in_sec", default=0.0) or 0.0,
        fade_out_sec=_op_num(op, "fade_out_sec", default=0.0) or 0.0,
        muted=bool(_op_bool(op, "muted")),
    )
    ctx.spec.voice_clips.append(item)
    ctx.summary.append(f"新增配音 {cid}（{item.title}）于 {start:.2f}s{_fmt_anchor(anchor, off)}")


def _op_add_sfx(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    if len(ctx.spec.sfx_clips) >= MAX_SFX_CLIPS:
        raise ValueError(f"音效片段数量已达上限（{MAX_SFX_CLIPS}）")
    sfx_ref = _op_str(op, "sfx_id")
    node_ref = _op_str(op, "node_id", "target")
    if not sfx_ref and node_ref and node_ref.lower().startswith("sfx://"):
        sfx_ref, node_ref = node_ref, None
    source_type: Literal["builtin_sfx", "canvas_node"]
    if sfx_ref:
        sinfo = _resolve_sfx(ctx, sfx_ref)
        source_type, sfx_id, node_id = "builtin_sfx", normalize_sfx_uri(sinfo.sfx_id) or sinfo.sfx_id, None
        dur, title, src_ver = _positive_or_none(sinfo.duration_sec), sinfo.title, None
    elif node_ref:
        ninfo = _resolve_node(ctx, node_ref, "audio")
        source_type, sfx_id, node_id = "canvas_node", None, ninfo.node_id
        dur, title, src_ver = _positive_or_none(ninfo.duration_sec), ninfo.title, ninfo.active_version
    else:
        raise ValueError("add_sfx 需要 sfx_id（内置音效）或 node_id（画布音频节点）")
    out_s = _op_num(op, "out_sec")
    if out_s is None:
        out_s = dur if dur is not None else 1.0
    in_s = _op_num(op, "in_sec", default=0.0) or 0.0
    start, anchor, off = _placement(ctx, op)
    lane_v = _op_num(op, "lane")
    lane = (
        int(_clamp(int(lane_v), 0, SFX_LANES - 1))
        if lane_v is not None
        else _auto_lane(ctx.spec, start, max(0.0, out_s - in_s))
    )
    cid = _new_clip_id(ctx, op, "sfx")
    item = TimelineSfxClip(
        clip_id=cid,
        source_type=source_type,
        sfx_id=sfx_id,
        node_id=node_id,
        source_version=src_ver,
        source_duration_sec=dur,
        title=_op_str(op, "title") or title or "音效",
        lane=lane,
        start_sec=start,
        anchor_clip_id=anchor,
        anchor_offset_sec=off,
        in_sec=in_s,
        out_sec=out_s,
        volume_db=_op_num(op, "volume_db", default=-6.0),
        fade_in_sec=_op_num(op, "fade_in_sec", default=0.0) or 0.0,
        fade_out_sec=_op_num(op, "fade_out_sec", default=0.0) or 0.0,
        muted=bool(_op_bool(op, "muted")),
    )
    ctx.spec.sfx_clips.append(item)
    src_txt = sfx_id or node_id
    ctx.summary.append(
        f"新增音效 {cid}（{item.title} · {src_txt}）于 {start:.2f}s，泳道 {lane}{_fmt_anchor(anchor, off)}"
    )


def _update_audio_item(
    ctx: _OpCtx, item: TimelineVoiceClip | TimelineSfxClip, op: Mapping[str, Any], label: str
) -> None:
    layout = compute_timeline_layout(ctx.spec)
    changes: list[str] = []
    anchor_keys = [k for k in ("anchor_clip_id", "anchor_to", "anchor_target") if k in op]
    start = _op_num(op, "start_sec")
    if anchor_keys:
        val = op.get(anchor_keys[0])
        if val in (None, "", False):
            if start is not None:
                item.start_sec = max(0.0, start)
            item.anchor_clip_id = None
            item.anchor_offset_sec = 0.0
            changes.append(f"解除锚定（保持 {item.start_sec:.2f}s）")
        else:
            cl = layout.clips[_video_idx(ctx, val)]
            off = _op_num(op, "anchor_offset_sec", "offset_sec")
            if off is None:
                base = start if start is not None else item.start_sec
                off = base - cl.start_sec
            item.anchor_clip_id = cl.clip_id
            item.anchor_offset_sec = _r3(off)
            item.start_sec = _r3(max(0.0, cl.start_sec + off))
            changes.append(f"锚定 {cl.clip_id}{off:+.2f}s")
    else:
        off = _op_num(op, "anchor_offset_sec", "offset_sec")
        if off is not None:
            if not item.anchor_clip_id:
                raise ValueError(f"{item.clip_id} 未锚定，请改用 start_sec 或先设置 anchor_clip_id")
            item.anchor_offset_sec = _r3(off)
            changes.append(f"锚定偏移 {off:+.2f}s")
        elif start is not None:
            start = max(0.0, start)
            old = item.start_sec
            item.start_sec = _r3(start)
            if item.anchor_clip_id and item.anchor_clip_id in layout.by_id:
                item.anchor_offset_sec = _r3(start - layout.by_id[item.anchor_clip_id].start_sec)
            changes.append(f"起点 {old:.2f}→{start:.2f}s")
    shift = _op_num(op, "shift_sec")
    if shift is not None:
        if item.anchor_clip_id:
            item.anchor_offset_sec = _r3(item.anchor_offset_sec + shift)
        item.start_sec = _r3(max(0.0, item.start_sec + shift))
        changes.append(f"平移 {shift:+.2f}s")
    for key, fmt in (
        ("in_sec", "入点 {:.2f}s"),
        ("out_sec", "出点 {:.2f}s"),
        ("volume_db", "音量 {:g}dB"),
        ("fade_in_sec", "淡入 {:.2f}s"),
        ("fade_out_sec", "淡出 {:.2f}s"),
    ):
        v = _op_num(op, key)
        if v is not None:
            setattr(item, key, v)
            changes.append(fmt.format(v))
    if isinstance(item, TimelineSfxClip):
        lane = _op_num(op, "lane")
        if lane is not None:
            item.lane = int(_clamp(int(lane), 0, SFX_LANES - 1))
            changes.append(f"泳道 {item.lane}")
    muted = _op_bool(op, "muted")
    if muted is not None:
        item.muted = muted
        changes.append("静音" if muted else "取消静音")
    title = _op_str(op, "title")
    if title:
        item.title = _clean_str(title, 200)
        changes.append(f"标题「{item.title}」")
    if item.out_sec < item.in_sec + MIN_SOURCE_SPAN:
        raise ValueError(f"{item.clip_id} 出点必须比入点至少晚 {MIN_SOURCE_SPAN:g}s")
    if not changes:
        raise ValueError(f"未提供要修改的{label}字段")
    ctx.summary.append(f"更新{label} {item.clip_id}：" + "、".join(changes))


def _op_update_voice(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    _, idx = _find_audio(ctx, op.get("clip_id") or op.get("target"), "voice")
    _update_audio_item(ctx, ctx.spec.voice_clips[idx], op, "配音")


def _op_update_sfx(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    _, idx = _find_audio(ctx, op.get("clip_id") or op.get("target"), "sfx")
    _update_audio_item(ctx, ctx.spec.sfx_clips[idx], op, "音效")


def _op_remove_voice(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    ids = {ctx.spec.voice_clips[_find_audio(ctx, r, "voice")[1]].clip_id for r in _audio_refs(op)}
    ctx.spec.voice_clips = [c for c in ctx.spec.voice_clips if c.clip_id not in ids]
    ctx.summary.append(f"删除配音 {'、'.join(sorted(ids))}")


def _op_remove_sfx(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    ids = {ctx.spec.sfx_clips[_find_audio(ctx, r, "sfx")[1]].clip_id for r in _audio_refs(op)}
    ctx.spec.sfx_clips = [c for c in ctx.spec.sfx_clips if c.clip_id not in ids]
    ctx.summary.append(f"删除音效 {'、'.join(sorted(ids))}")


def _op_add_transition_sfx(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    sfx_ref = _op_str(op, "sfx_id") or DEFAULT_TRANSITION_SFX
    sinfo = _resolve_sfx(ctx, sfx_ref)
    uri = normalize_sfx_uri(sinfo.sfx_id) or normalize_sfx_uri(sfx_ref)
    offset = _op_num(op, "offset_sec", "anchor_offset_sec", default=-0.15)
    assert offset is not None
    volume = _op_num(op, "volume_db", default=-6.0)
    lane_v = _op_num(op, "lane")
    dur = _positive_or_none(sinfo.duration_sec) or 1.0
    clips = ctx.spec.video_clips
    cuts_val = op.get("cuts") or op.get("clip_ids")
    if isinstance(cuts_val, list) and cuts_val:
        idxs: list[int] = []
        for v in cuts_val:
            i = _video_idx(ctx, v)
            if i == 0:
                ctx.warnings.append(f"首镜 {clips[0].clip_id} 前没有切点，已跳过")
                continue
            if i not in idxs:
                idxs.append(i)
    else:
        idxs = list(range(1, len(clips)))
    if not idxs:
        ctx.warnings.append("没有可添加转场音效的切点（时间轴只有一个镜头）")
        return
    added: list[str] = []
    skipped: list[str] = []
    for i in idxs:
        layout = compute_timeline_layout(ctx.spec)
        cl = layout.clips[i]
        cut_t = cl.start_sec + (cl.transition_sec / 2 if cl.transition_type in XFADE_TRANSITIONS else 0.0)
        new_start = max(0.0, cut_t + offset)
        crowded = any(
            abs(s.start_sec - cut_t) <= TRANSITION_SFX_RESTRAINT_SEC + 1e-6
            or abs(s.start_sec - new_start) <= TRANSITION_SFX_RESTRAINT_SEC + 1e-6
            for s in ctx.spec.sfx_clips
        )
        if crowded:
            skipped.append(cl.clip_id)
            continue
        if len(ctx.spec.sfx_clips) >= MAX_SFX_CLIPS:
            ctx.warnings.append(f"音效数量已达上限（{MAX_SFX_CLIPS}），其余切点未添加")
            break
        lane = (
            int(_clamp(int(lane_v), 0, SFX_LANES - 1)) if lane_v is not None else _auto_lane(ctx.spec, new_start, dur)
        )
        cid = _next_id("sfx", _all_ids(ctx.spec))
        ctx.spec.sfx_clips.append(
            TimelineSfxClip(
                clip_id=cid,
                source_type="builtin_sfx",
                sfx_id=uri,
                title=sinfo.title or "转场音效",
                lane=lane,
                start_sec=_r3(new_start),
                anchor_clip_id=cl.clip_id,
                anchor_offset_sec=_r3(new_start - cl.start_sec),
                in_sec=0.0,
                out_sec=dur,
                source_duration_sec=dur,
                volume_db=volume if volume is not None else -6.0,
                fade_in_sec=0.0,
                fade_out_sec=_r3(min(0.12, dur / 3)),
            )
        )
        added.append(f"{cid}@{cl.clip_id}")
    if added:
        ctx.summary.append(f"在 {len(added)} 个切点添加转场音效「{sinfo.title or uri}」：{'、'.join(added)}")
    if skipped:
        ctx.summary.append(
            f"跳过 {len(skipped)} 个已有音效的切点（±{TRANSITION_SFX_RESTRAINT_SEC:g}s 内）：{'、'.join(skipped)}"
        )
    if not added:
        ctx.warnings.append("未新增任何转场音效（所有切点附近已有音效）")


def _op_fit_video_to_voice(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    mode = str(op.get("mode") or "hold").strip().lower()
    if mode not in ("hold", "speed"):
        raise ValueError("fit_video_to_voice 的 mode 只能是 hold 或 speed")
    padding = _clamp(_op_num(op, "padding_sec", default=0.0) or 0.0, 0.0, 2.0)
    allow_speedup = bool(_op_bool(op, "allow_speedup"))
    clips = ctx.spec.video_clips
    explicit = True
    voice_ref = op.get("voice_clip_id") or op.get("voice")
    if voice_ref:
        _, vidx = _find_audio(ctx, voice_ref, "voice")
        voice = ctx.spec.voice_clips[vidx]
        if not voice.anchor_clip_id:
            raise ValueError(f"配音 {voice.clip_id} 未锚定到镜头，无法适配")
        idxs = [_video_idx(ctx, voice.anchor_clip_id)]
    elif isinstance(op.get("clip_ids"), list) and op["clip_ids"]:
        idxs = [_video_idx(ctx, v) for v in op["clip_ids"]]
    elif _op_video_ref(op):
        idxs = [_video_idx(ctx, _op_video_ref(op))]
    else:
        explicit = False
        idxs = list(range(len(clips)))
    touched = 0
    for idx in idxs:
        clip = clips[idx]
        voices = [v for v in ctx.spec.voice_clips if v.anchor_clip_id == clip.clip_id and not v.muted]
        if not voices:
            if explicit:
                ctx.warnings.append(f"{clip.clip_id} 没有锚定的配音，已跳过")
            continue
        required = max(v.anchor_offset_sec + _audio_len(v) for v in voices) + padding
        required = max(required, MIN_CLIP_SEC)
        if clip.media_type == "image":
            old_dur = max(0.0, clip.out_sec - clip.in_sec)
            want_dur = _clamp(required, *IMAGE_CLIP_DUR)
            if required > IMAGE_CLIP_DUR[1] + 1e-6:
                ctx.warnings.append(
                    f"{clip.clip_id} 图片停留时长所需 {required:.2f}s 超过上限 {IMAGE_CLIP_DUR[1]:g}s，已钳制"
                )
            clip.in_sec = 0.0
            clip.out_sec = _r3(want_dur)
            clip.hold_sec = 0.0
            diff_txt = (
                f"停留时长 {old_dur:.2f}→{want_dur:.2f}s" if abs(old_dur - want_dur) > 1e-6 else "已满足，无需调整"
            )
            ctx.summary.append(f"{clip.clip_id} 图片适配配音时长 {required:.2f}s：{diff_txt}")
            touched += 1
            continue
        src_span = clip.out_sec - clip.in_sec
        old_speed, old_hold = clip.speed, clip.hold_sec
        if mode == "speed":
            play = src_span / clip.speed
            if required > play + 1e-3 or (allow_speedup and required < play - 1e-3):
                want = src_span / required
                new_speed = _clamp(want, *SPEED)
                if abs(new_speed - want) > 1e-6:
                    ctx.warnings.append(f"{clip.clip_id} 所需倍速 {want:.2f}x 超出范围，已钳制为 {new_speed:g}x")
                clip.speed = round(new_speed, 4)
        play = src_span / clip.speed
        need_hold = max(0.0, required - play)
        if need_hold > HOLD[1] + 1e-6:
            ctx.warnings.append(f"{clip.clip_id} 需要定格 {need_hold:.2f}s，超过上限 {HOLD[1]:g}s，配音尾部会超出镜头")
        clip.hold_sec = _r3(_clamp(need_hold, *HOLD))
        parts = []
        if abs(old_speed - clip.speed) > 1e-6:
            parts.append(f"倍速 {old_speed:g}→{clip.speed:g}x")
        if abs(old_hold - clip.hold_sec) > 1e-6:
            parts.append(f"定格 {old_hold:.2f}→{clip.hold_sec:.2f}s")
        ctx.summary.append(f"{clip.clip_id} 适配配音时长 {required:.2f}s：" + ("、".join(parts) or "已满足，无需调整"))
        touched += 1
    if not touched:
        ctx.warnings.append("没有找到锚定了配音的镜头，fit_video_to_voice 未做修改")


def _op_snap_to_anchors(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    if ctx.anchor_provider is None:
        raise ValueError("当前无法获取素材锚点，snap_to_anchors 不可用")
    refs = _audio_refs(op)
    max_shift = _clamp(_op_num(op, "max_shift_sec", default=0.5) or 0.5, 0.01, 5.0)
    kinds_raw = op.get("kinds") if op.get("kinds") is not None else op.get("kind")
    kinds: set[str] | None = None
    if isinstance(kinds_raw, str) and kinds_raw.strip():
        kinds = {kinds_raw.strip()}
    elif isinstance(kinds_raw, list) and kinds_raw:
        kinds = {str(k).strip() for k in kinds_raw if str(k).strip()}
    try:
        anchors = ctx.anchor_provider(ctx.spec) or []
    except Exception as exc:
        raise ValueError(f"获取素材锚点失败：{exc}") from None
    for ref in refs:
        kind, idx = _find_audio(ctx, ref, "any")
        item = ctx.spec.voice_clips[idx] if kind == "voice" else ctx.spec.sfx_clips[idx]
        best: tuple[float, dict] | None = None
        for a in anchors:
            if not isinstance(a, Mapping):
                continue
            t = a.get("t")
            if not _is_finite_number(t):
                continue
            if kinds is not None and str(a.get("kind")) not in kinds:
                continue
            if a.get("clip_id") == item.clip_id:
                continue
            dist = abs(float(t) - item.start_sec)
            if best is None or dist < best[0]:
                best = (dist, dict(a))
        if best is None or best[0] > max_shift + 1e-6:
            ctx.warnings.append(f"{item.clip_id} 在 ±{max_shift:g}s 内没有可吸附的锚点，未移动")
            continue
        new_t = _r3(max(0.0, float(best[1]["t"])))
        delta = new_t - item.start_sec
        item.start_sec = new_t
        if item.anchor_clip_id:
            layout = compute_timeline_layout(ctx.spec)
            cl = layout.by_id.get(item.anchor_clip_id)
            if cl is not None:
                item.anchor_offset_sec = _r3(new_t - cl.start_sec)
        ctx.summary.append(f"{item.clip_id} 吸附到 {best[1].get('kind', '锚点')} {new_t:.2f}s（{delta:+.2f}s）")


# --- global ops ------------------------------------------------------------


def _op_set_bgm(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    sfx_ref = _op_str(op, "sfx_id")
    node_ref = _op_str(op, "node_id", "target")
    if not sfx_ref and node_ref and node_ref.lower().startswith("sfx://"):
        sfx_ref, node_ref = node_ref, None
    old = ctx.spec.bgm
    inherit: dict[str, Any] = {}
    if old is not None:
        inherit = {k: getattr(old, k) for k in ("volume_db", "ducking", "loop", "fade_in_sec", "fade_out_sec", "muted")}
    if sfx_ref:
        sinfo = _resolve_sfx(ctx, sfx_ref)
        bgm = TimelineBgmSpec(
            source_type="builtin_sfx",
            sfx_id=sinfo.sfx_id,
            title=sinfo.title,
            source_duration_sec=_positive_or_none(sinfo.duration_sec),
            **inherit,
        )
        verb = "设置配乐"
    elif node_ref:
        ninfo = _resolve_node(ctx, node_ref, "audio")
        bgm = TimelineBgmSpec(
            source_type="canvas_node",
            node_id=ninfo.node_id,
            source_version=ninfo.active_version,
            title=ninfo.title,
            source_duration_sec=_positive_or_none(ninfo.duration_sec),
            **inherit,
        )
        verb = "设置配乐"
    elif old is not None:
        bgm = old.model_copy(deep=True)
        verb = "更新配乐"
    else:
        raise ValueError("当前没有配乐，set_bgm 需要 node_id 或 sfx_id")
    parts: list[str] = []
    for key in ("volume_db", "in_sec", "fade_in_sec", "fade_out_sec"):
        v = _op_num(op, key)
        if v is not None:
            setattr(bgm, key, v)
            parts.append(f"{key}={v:g}")
    for key in ("ducking", "loop", "muted"):
        b = _op_bool(op, key)
        if b is not None:
            setattr(bgm, key, b)
            parts.append(f"{key}={'开' if b else '关'}")
    title = _op_str(op, "title")
    if title:
        bgm.title = _clean_str(title, 200)
    if not (sfx_ref or node_ref) and not parts and not title:
        raise ValueError("set_bgm 未提供任何要修改的字段")
    if bgm.volume_db > -10 and not bgm.muted:
        ctx.warnings.append(f"配乐音量 {bgm.volume_db:g}dB 偏高，有对白时建议 -14 到 -18dB")
    ctx.spec.bgm = bgm
    src = bgm.sfx_id or bgm.node_id
    ctx.summary.append(f"{verb}「{bgm.title or src}」" + (f"（{'、'.join(parts)}）" if parts else ""))


def _op_clear_bgm(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    if ctx.spec.bgm is None:
        ctx.warnings.append("当前没有配乐，无需清除")
        return
    ctx.spec.bgm = None
    ctx.summary.append("移除配乐")


def _op_shift_subtitle(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    from app.services.timeline_cuts import shift_subtitle

    ctx.summary.append(shift_subtitle(ctx.spec, op))


def _op_set_subtitle(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    sub = ctx.spec.subtitle.model_copy(deep=True) if ctx.spec.subtitle is not None else TimelineSubtitleSpec()
    parts: list[str] = []
    enabled = _op_bool(op, "enabled")
    if enabled is not None:
        sub.enabled = enabled
        parts.append("启用" if enabled else "关闭")
    preset = _op_str(op, "style_preset", "style")
    if preset:
        if preset not in SUBTITLE_PRESETS:
            raise ValueError(f"不支持的字幕样式「{preset}」（可选：{'/'.join(sorted(SUBTITLE_PRESETS))}）")
        sub.style_preset = preset  # type: ignore[assignment]
        parts.append(f"样式 {preset}（{subtitle_preset_display_color(preset)}）")
    if "source_node_id" in op:
        sub.source_node_id = _op_str(op, "source_node_id")
    layout = compute_timeline_layout(ctx.spec)
    auto_anchor = _op_bool(op, "anchor") is not False
    new_cues: list[TimelineSubtitleCue] | None = None
    raw_cues_list = (
        op.get("cues")
        if ("cues" in op and op.get("cues") is not None)
        else (op.get("subtitles") if isinstance(op.get("subtitles"), list) else None)
    )
    if _op_bool(op, "clear"):
        new_cues = []
    elif _op_str(op, "srt", "text"):
        text = _op_str(op, "srt", "text") or ""
        new_cues = parse_srt_to_cues(text, layout.total_duration_sec, strict=True)
        if not new_cues:
            raise ValueError("没有可上轨的字幕，请检查时间码和成片时长")
    elif isinstance(raw_cues_list, list):
        new_cues = []
        used: set[str] = set()
        for raw in raw_cues_list[: MAX_SUB_CUES + 1]:
            if not isinstance(raw, Mapping):
                raise ValueError("cues 中的每一项都必须是对象")
            cid = _op_str(raw, "id") or _next_id("sub", used)
            if cid in used:
                cid = _next_id("sub", used)
            used.add(cid)
            start = _op_num(raw, "start_sec", "start", "from", "from_sec")
            end = _op_num(raw, "end_sec", "end", "to", "to_sec")
            if start is None or end is None:
                raise ValueError("字幕条需要 start_sec 与 end_sec")
            raw_cue_text = raw.get("text")
            if raw_cue_text is None or (isinstance(raw_cue_text, str) and not raw_cue_text.strip()):
                for alias_key in ("content", "line"):
                    cand_txt = raw.get(alias_key)
                    if cand_txt is not None and str(cand_txt).strip():
                        raw_cue_text = cand_txt
                        break
            cue = TimelineSubtitleCue(
                id=cid,
                start_sec=start,
                end_sec=end,
                text=raw_cue_text if raw_cue_text is not None else "",
                anchor_clip_id=_op_str(raw, "anchor_clip_id"),
                anchor_offset_sec=_op_num(raw, "anchor_offset_sec", default=0.0) or 0.0,
            )
            if cue.anchor_clip_id and cue.anchor_clip_id not in layout.by_id:
                cue.anchor_clip_id = layout.clips[_video_idx(ctx, cue.anchor_clip_id)].clip_id
            if cue.anchor_clip_id and "anchor_offset_sec" in raw:
                cl = layout.by_id[cue.anchor_clip_id]
                cue.start_sec = _r3(max(0.0, cl.start_sec + cue.anchor_offset_sec))
                cue.end_sec = _r3(cue.start_sec + max(0.05, end - start))
            new_cues.append(cue)
    if new_cues is not None:
        if len(new_cues) > MAX_SUB_CUES:
            raise ValueError(f"字幕条数量超过上限（{MAX_SUB_CUES}）")
        for item in new_cues:
            validate_caption_body(item.text)
        if auto_anchor:
            _auto_anchor_cues(layout, new_cues)
        else:
            for c in new_cues:
                if c.anchor_clip_id is None:
                    c.anchor_offset_sec = 0.0
        sub.cues = new_cues
        parts.append(f"字幕条 {len(new_cues)} 条")
    if not parts and "source_node_id" not in op:
        raise ValueError("set_subtitle 未提供任何要修改的字段")
    ctx.spec.subtitle = sub
    ctx.summary.append("更新字幕：" + ("、".join(parts) or "来源节点"))


def _op_set_canvas_format(ctx: _OpCtx, op: Mapping[str, Any]) -> None:
    parts: list[str] = []
    ratio = _op_str(op, "canvas_ratio", "ratio")
    if ratio:
        if ratio not in ("auto", *SUPPORTED_CANVAS_RATIOS):
            raise ValueError(f"不支持的画幅「{ratio}」（可选：auto/{'/'.join(SUPPORTED_CANVAS_RATIOS)}）")
        ctx.spec.canvas_ratio = ratio
        parts.append(f"画幅 {ratio}")
    res = _op_str(op, "resolution")
    if res:
        if res not in ("720p", "1080p"):
            raise ValueError("分辨率只能是 720p 或 1080p")
        ctx.spec.resolution = res  # type: ignore[assignment]
        parts.append(f"分辨率 {res}")
    fps = _op_num(op, "fps")
    if fps is not None:
        if int(fps) not in FPS_ALLOWED or abs(fps - int(fps)) > 1e-9:
            raise ValueError("fps 只能是 24 / 25 / 30")
        ctx.spec.fps = int(fps)
        parts.append(f"{int(fps)}fps")
    mode = _op_str(op, "clip_audio_mode")
    if mode:
        if mode not in ("keep", "duck", "mute"):
            raise ValueError("clip_audio_mode 只能是 keep / duck / mute")
        ctx.spec.clip_audio_mode = mode  # type: ignore[assignment]
        parts.append(f"原声 {mode}")
    ln = _op_bool(op, "loudness_normalize")
    if ln is not None:
        ctx.spec.loudness_normalize = ln
        parts.append(f"响度标准化{'开' if ln else '关'}")
    if not parts:
        raise ValueError("set_canvas_format 未提供任何要修改的字段")
    ctx.summary.append("成片格式：" + "、".join(parts))


_OP_HANDLERS: dict[str, Callable[[_OpCtx, Mapping[str, Any]], None]] = {
    "add_video": _op_add_video,
    "remove_video": _op_remove_video,
    "reorder_videos": _op_reorder_videos,
    "trim_video": _op_trim_video,
    "shift_cut_frames": _op_shift_cut_frames,
    "set_video_speed": _op_set_video_speed,
    "set_video_audio": _op_set_video_audio,
    "set_transition": _op_set_transition,
    "add_voice": _op_add_voice,
    "update_voice": _op_update_voice,
    "remove_voice": _op_remove_voice,
    "add_sfx": _op_add_sfx,
    "update_sfx": _op_update_sfx,
    "remove_sfx": _op_remove_sfx,
    "add_transition_sfx": _op_add_transition_sfx,
    "fit_video_to_voice": _op_fit_video_to_voice,
    "snap_to_anchors": _op_snap_to_anchors,
    "set_bgm": _op_set_bgm,
    "clear_bgm": _op_clear_bgm,
    "set_subtitle": _op_set_subtitle,
    "shift_subtitle": _op_shift_subtitle,
    "set_canvas_format": _op_set_canvas_format,
    "split_video": _op_split_video,
}
TIMELINE_OP_TYPES: frozenset[str] = frozenset(_OP_HANDLERS)


_OP_TYPE_ALIASES: dict[str, str] = {
    "add_clip": "add_video",
    "update_clip": "trim_video",
    "update_video": "trim_video",
    "split_clip": "split_video",
    "remove_clip": "remove_video",
}


def apply_timeline_ops(
    spec: TimelineSpec,
    ops: list[dict],
    *,
    node_resolver: NodeResolver,
    sfx_resolver: SfxResolver,
    anchor_provider: AnchorProvider | None = None,
) -> TimelineOpsResult:
    """Apply incremental edit ops (all-or-nothing). Raises ValueError (Chinese) on invalid / ambiguous
    ops. Returns a normalized, anchor-resolved spec plus change summary and warnings. Does not bump
    `revision` (callers do that when persisting)."""
    if not isinstance(ops, list) or not ops:
        raise ValueError("timeline_ops 不能为空")
    if len(ops) > MAX_TIMELINE_OPS:
        raise ValueError(f"单次最多 {MAX_TIMELINE_OPS} 个时间轴操作")
    base, base_warn = normalize_timeline_spec(spec)
    resolved, anchor_warn = resolve_timeline_anchors(base)
    ctx = _OpCtx(
        spec=resolved,
        node_resolver=node_resolver,
        sfx_resolver=sfx_resolver,
        anchor_provider=anchor_provider,
        warnings=[*base_warn, *anchor_warn],
    )
    for i, op in enumerate(ops, start=1):
        if not isinstance(op, Mapping):
            raise ValueError(f"第 {i} 个时间轴操作格式无效（需要对象）")
        raw_op_type = str(op.get("type") or op.get("op") or "").strip()
        op_type = _OP_TYPE_ALIASES.get(raw_op_type, raw_op_type)
        handler = _OP_HANDLERS.get(op_type)
        if handler is None:
            raise ValueError(
                f"第 {i} 个时间轴操作类型「{op_type or '?'}」不受支持（可选：{'/'.join(sorted(_OP_HANDLERS))}）"
            )
        try:
            handler(ctx, op)
        except ValidationError as exc:
            raise ValueError(f"第 {i} 个操作（{op_type}）参数无效：{_format_validation_error(exc)}") from None
        except ValueError as exc:
            raise ValueError(f"第 {i} 个操作（{op_type}）：{exc}") from None
        ctx.spec, w = resolve_timeline_anchors(ctx.spec)
        ctx.warnings.extend(w)
    final, norm_warn = normalize_timeline_spec(ctx.spec)
    final, w_last = resolve_timeline_anchors(final)
    return TimelineOpsResult(
        spec=final,
        change_summary=ctx.summary,
        warnings=_dedupe([*ctx.warnings, *norm_warn, *w_last]),
    )


# ---------------------------------------------------------------------------
# Source anchors -> timeline time
# ---------------------------------------------------------------------------


def _iter_points(raw: Any) -> list[tuple[float, float | None]]:
    out: list[tuple[float, float | None]] = []
    if not isinstance(raw, list | tuple):
        return out
    for p in raw:
        t: Any = None
        strength: Any = None
        if isinstance(p, Mapping):
            t = p.get("t", p.get("time", p.get("sec")))
            strength = p.get("strength")
        elif isinstance(p, list | tuple) and p:
            t = p[0]
            strength = p[1] if len(p) > 1 else None
        else:
            t = p
        if not _is_finite_number(t) or float(t) < 0:
            continue
        s = round(float(strength), 3) if _is_finite_number(strength) else None
        out.append((float(t), s))
    return out


def _iter_silences(raw: Any) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    if not isinstance(raw, list | tuple):
        return out
    for r in raw:
        s: Any
        e: Any
        if isinstance(r, Mapping):
            s, e = r.get("start", r.get("s")), r.get("end", r.get("e"))
        elif isinstance(r, list | tuple) and len(r) >= 2:
            s, e = r[0], r[1]
        else:
            continue
        if _is_finite_number(s) and _is_finite_number(e) and float(e) >= float(s) >= 0:
            out.append((float(s), float(e)))
    return out


_POINT_FIELDS: tuple[tuple[str, str], ...] = (
    ("scene_cuts_sec", "scene_cut"),
    ("motion_peaks_sec", "motion"),
    ("onset_peaks_sec", "onset"),
    ("beat_peaks_sec", "beat"),
)
MAX_MAPPED_ANCHORS = 2000


def _source_events(anchors: Mapping[str, Any]) -> list[tuple[float, str, float | None]]:
    events: list[tuple[float, str, float | None]] = []
    for key, kind in _POINT_FIELDS:
        for t, s in _iter_points(anchors.get(key)):
            events.append((t, kind, s))
    for s, e in _iter_silences(anchors.get("silence_ranges")):
        events.append((s, "silence_start", None))
        events.append((e, "silence_end", None))
    return events


def map_source_anchors_to_timeline(spec: TimelineSpec, anchors_by_key: Mapping[str, dict]) -> list[dict]:
    """Convert source-media anchors (keyed by MediaRef.key) into timeline seconds.

    Video: points inside [in, out] map to `start + (t - in) / speed`. Voice / SFX: `start + (t - in)`.
    BGM: first pass maps `t - in_sec` for t >= in_sec; when looping, later passes replay the whole source
    (`(dur - in_sec) + (k - 1) * dur + t`). Points outside [0, total] are dropped.
    """
    spec = _coerce_spec(spec)
    layout = compute_timeline_layout(spec)
    total = layout.total_duration_sec
    out: list[dict] = []
    eps = 1e-6

    def _emit(t: float, kind: str, clip_id: str | None, role: str, strength: float | None) -> None:
        if t < -eps or t > total + eps:
            return
        out.append(
            {
                "t": round(max(0.0, t), 2),
                "kind": kind,
                "clip_id": clip_id,
                "role": role,
                "strength": strength,
            }
        )

    for clip in spec.video_clips:
        anchors = anchors_by_key.get(clip.node_id)
        if not isinstance(anchors, Mapping):
            continue
        cl = layout.by_id[clip.clip_id]
        for t, kind, s in _source_events(anchors):
            if clip.in_sec - eps <= t <= clip.out_sec + eps:
                _emit(cl.start_sec + (t - clip.in_sec) / clip.speed, kind, clip.clip_id, "video", s)
    for role, items in (("voice", spec.voice_clips), ("sfx", spec.sfx_clips)):
        for item in items:
            key = _item_key(item)
            anchors = anchors_by_key.get(key) if key else None
            if not isinstance(anchors, Mapping):
                continue
            for t, kind, s in _source_events(anchors):
                if item.in_sec - eps <= t <= item.out_sec + eps:
                    _emit(item.start_sec + (t - item.in_sec), kind, item.clip_id, role, s)
    bgm = spec.bgm
    if bgm is not None:
        key = _item_key(bgm)
        anchors = anchors_by_key.get(key) if key else None
        if isinstance(anchors, Mapping):
            dur = _positive_or_none(anchors.get("duration_sec")) or _positive_or_none(bgm.source_duration_sec)
            events = _source_events(anchors)
            for t, kind, s in events:
                if t >= bgm.in_sec - eps and (dur is None or t <= dur + eps):
                    _emit(t - bgm.in_sec, kind, None, "bgm", s)
            if bgm.loop and dur is not None and dur >= 0.5 and dur > bgm.in_sec:
                first_len = dur - bgm.in_sec
                k = 1
                while first_len + (k - 1) * dur < total and k <= 1200:
                    base = first_len + (k - 1) * dur
                    for t, kind, s in events:
                        if t < dur - eps:
                            _emit(base + t, kind, None, "bgm", s)
                    k += 1
    out.sort(key=lambda a: (a["t"], a["role"], a["kind"]))
    return out[:MAX_MAPPED_ANCHORS]


# ---------------------------------------------------------------------------
# SRT
# ---------------------------------------------------------------------------


def _fmt_srt_ts(sec: float) -> str:
    total_ms = int(round(max(0.0, float(sec)) * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def serialize_cues_to_srt(cues: Iterable[TimelineSubtitleCue | Mapping[str, Any]]) -> str:
    items: list[TimelineSubtitleCue] = []
    for c in cues or []:
        if isinstance(c, TimelineSubtitleCue):
            items.append(c)
        elif isinstance(c, Mapping):
            try:
                items.append(TimelineSubtitleCue.model_validate(dict(c)))
            except ValidationError:
                continue
    items.sort(key=lambda c: (c.start_sec, c.end_sec))
    blocks: list[str] = []
    for c in items:
        text = _normalize_cue_text(c.text)
        if not text:
            continue
        end = max(c.end_sec, c.start_sec + 0.05)
        blocks.append(f"{len(blocks) + 1}\n{_fmt_srt_ts(c.start_sec)} --> {_fmt_srt_ts(end)}\n{text}")
    return "\n\n".join(blocks) + "\n" if blocks else ""


def parse_srt_to_cues(text: str, total_duration_sec: float, *, strict: bool = False) -> list[TimelineSubtitleCue]:
    """Parse SRT (or plain dialogue lines, auto-timed across the duration) into unanchored cues.
    Reuses `video_clip.build_normalized_srt` for normalization."""
    from app.services.video_clip import build_normalized_srt  # lazy: avoid heavy import cycle

    total = float(total_duration_sec) if _is_finite_number(total_duration_sec) else 0.0
    total = total if total > 0.0 else 0.4
    norm = build_normalized_srt(text or "", total)
    cues: list[TimelineSubtitleCue] = []
    for blk in re.split(r"\n\s*\n", norm.strip()):
        lines = [ln for ln in blk.splitlines() if ln.strip()]
        pos = next((i for i, ln in enumerate(lines) if "-->" in ln), -1)
        if pos < 0:
            continue
        m = _SRT_TS_RE.search(lines[pos])
        body = "\n".join(ln.strip() for ln in lines[pos + 1 :]).strip()
        if m is None or not body:
            continue
        g = m.groups()
        st = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3].ljust(3, "0")[:3]) / 1000
        ed = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7].ljust(3, "0")[:3]) / 1000
        if strict and (ed > total + 0.0005 or ed - st < 0.05 - 1e-6):
            raise ValueError(f"字幕超出成片或不足 50 毫秒，请调整时间后再上轨：{body[:70]}")
        if st > total - 0.05 + 1e-6:
            continue
        ed = max(st + 0.05, min(ed, total))
        cues.append(TimelineSubtitleCue(id=f"sub_{len(cues) + 1:02d}", start_sec=_r3(st), end_sec=_r3(ed), text=body))
        if len(cues) > MAX_SUB_CUES:
            raise ValueError(f"有效字幕超过 {MAX_SUB_CUES} 条，请分段或精简后再导入")
    return cues


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def build_initial_timeline_spec(
    *,
    video: list[MediaRefInfo],
    per_clip_voice: list[MediaRefInfo | None],
    global_voice: MediaRefInfo | None,
    bgm: MediaRefInfo | None,
    bgm_volume_db: float = -12.0,
    subtitle_text: str = "",
    subtitle_node_id: str | None = None,
    transition: str = "none",
    resolution: str = "720p",
    ratio: str = "auto",
    clip_audio_mode: str = "duck",
) -> TimelineSpec:
    """Smart initial timeline (legacy rough-cut parity): per-clip voice anchored at offset 0 with
    `hold_sec` covering longer voice (freeze-pad); global voice anchored to the first clip and the last
    clip's hold extended to cover it; legacy `fade` -> `fade_black`, `cut` -> `none`."""
    if not video:
        raise ValueError("时间轴至少需要一个视频片段")
    if len(video) > MAX_VIDEO_CLIPS:
        raise ValueError(f"视频片段数量 {len(video)} 超过上限（{MAX_VIDEO_CLIPS}）")
    tr = _parse_transition(transition or "none", None)
    clips: list[TimelineVideoClip] = []
    for i, info in enumerate(video):
        if info.node_type == "image":
            dur = _positive_or_none(info.duration_sec)
            eff_img_dur = _clamp(dur if dur is not None else DEFAULT_IMAGE_CLIP_SEC, *IMAGE_CLIP_DUR)
            clips.append(
                TimelineVideoClip(
                    clip_id=f"v_{i + 1:02d}",
                    node_id=info.node_id,
                    media_type="image",
                    motion="ken_burns_in",
                    source_version=info.active_version,
                    source_duration_sec=None,
                    title=info.title or f"画面 {i + 1}",
                    in_sec=0.0,
                    out_sec=_r3(eff_img_dur),
                    speed=1.0,
                    muted=True,
                    transition_in=tr.model_copy() if i > 0 else TimelineTransition(),
                )
            )
        else:
            dur = _positive_or_none(info.duration_sec)
            clips.append(
                TimelineVideoClip(
                    clip_id=f"v_{i + 1:02d}",
                    node_id=info.node_id,
                    source_version=info.active_version,
                    source_duration_sec=dur,
                    title=info.title or f"镜头 {i + 1}",
                    in_sec=0.0,
                    out_sec=max(MIN_SOURCE_SPAN, dur if dur is not None else 4.0),
                    transition_in=tr.model_copy() if i > 0 else TimelineTransition(),
                )
            )
    voices: list[TimelineVoiceClip] = []
    vo_n = 0
    for i, clip in enumerate(clips):
        vinfo = per_clip_voice[i] if per_clip_voice and i < len(per_clip_voice) else None
        if vinfo is None or not vinfo.node_id:
            continue
        vdur = _positive_or_none(vinfo.duration_sec)
        play = clip_play_duration(clip)
        vo_n += 1
        voices.append(
            TimelineVoiceClip(
                clip_id=f"vo_{vo_n:02d}",
                node_id=vinfo.node_id,
                source_version=vinfo.active_version,
                source_duration_sec=vdur,
                title=vinfo.title or f"配音 {i + 1}",
                start_sec=0.0,
                anchor_clip_id=clip.clip_id,
                anchor_offset_sec=0.0,
                in_sec=0.0,
                out_sec=max(MIN_SOURCE_SPAN, vdur if vdur is not None else play),
            )
        )
        if vdur is not None and vdur > play:
            if clip.media_type == "image":
                clip.out_sec = _r3(min(IMAGE_CLIP_DUR[1], vdur))
                if vdur > IMAGE_CLIP_DUR[1]:
                    clip.hold_sec = _r3(min(HOLD[1], vdur - IMAGE_CLIP_DUR[1]))
            else:
                clip.hold_sec = _r3(min(HOLD[1], vdur - play))
    if global_voice is not None and global_voice.node_id:
        gdur = _positive_or_none(global_voice.duration_sec)
        vo_n += 1
        tmp = TimelineSpec(video_clips=clips)
        total = compute_timeline_layout(tmp).total_duration_sec
        voices.append(
            TimelineVoiceClip(
                clip_id=f"vo_{vo_n:02d}",
                node_id=global_voice.node_id,
                source_version=global_voice.active_version,
                source_duration_sec=gdur,
                title=global_voice.title or "旁白",
                start_sec=0.0,
                anchor_clip_id=clips[0].clip_id,
                anchor_offset_sec=0.0,
                in_sec=0.0,
                out_sec=max(MIN_SOURCE_SPAN, gdur if gdur is not None else total),
            )
        )
        if gdur is not None and gdur > total + 1e-3:
            last = clips[-1]
            delta = gdur - total
            if last.media_type == "image":
                cur_span = max(0.0, last.out_sec - last.in_sec)
                new_span = min(IMAGE_CLIP_DUR[1], cur_span + delta)
                last.out_sec = _r3(last.in_sec + new_span)
                rem_delta = delta - (new_span - cur_span)
                if rem_delta > 1e-3:
                    last.hold_sec = _r3(min(HOLD[1], last.hold_sec + rem_delta))
            else:
                last.hold_sec = _r3(min(HOLD[1], last.hold_sec + delta))
    bgm_spec: TimelineBgmSpec | None = None
    if bgm is not None and bgm.node_id:
        vol = bgm_volume_db if _is_finite_number(bgm_volume_db) else -12.0
        bgm_spec = TimelineBgmSpec(
            source_type="canvas_node",
            node_id=bgm.node_id,
            source_version=bgm.active_version,
            source_duration_sec=_positive_or_none(bgm.duration_sec),
            title=bgm.title or "配乐",
            volume_db=_clamp(float(vol), -36.0, 0.0),
        )
    spec = TimelineSpec(
        canvas_ratio=ratio if ratio in SUPPORTED_CANVAS_RATIOS else "auto",
        resolution="1080p" if str(resolution).strip().lower() == "1080p" else "720p",
        clip_audio_mode=clip_audio_mode if clip_audio_mode in ("keep", "duck", "mute") else "duck",  # type: ignore[arg-type]
        video_clips=clips,
        voice_clips=voices,
        bgm=bgm_spec,
    )
    if subtitle_text and subtitle_text.strip():
        layout = compute_timeline_layout(spec)
        cues = parse_srt_to_cues(subtitle_text, layout.total_duration_sec, strict=True)
        if cues:
            _auto_anchor_cues(layout, cues)
            spec.subtitle = TimelineSubtitleSpec(source_node_id=subtitle_node_id, cues=cues)
    normalized, _ = normalize_timeline_spec(spec)
    resolved, _ = resolve_timeline_anchors(normalized)
    return resolved


def build_timeline_spec_from_legacy_request(
    req: RoughCutExportRequest,
    *,
    video_infos: list[MediaRefInfo],
    audio_info: MediaRefInfo | None = None,
    bgm_info: MediaRefInfo | None = None,
    subtitle_text: str = "",
    subtitle_node_id: str | None = None,
    per_clip_voice: list[MediaRefInfo | None] | None = None,
) -> TimelineSpec:
    """Thin wrapper mapping a legacy `RoughCutExportRequest` onto `build_initial_timeline_spec`.

    Mirrors legacy semantics: effective BGM volume (`bgm_clip.volume_db` when `bgm_volume_db` is the
    default -12), `fade` -> `fade_black`, no BGM fade-in (legacy only faded out)."""
    bgm_vol = float(getattr(req, "bgm_volume_db", -12.0))
    bgm_clip = getattr(req, "bgm_clip", None)
    if bgm_clip is not None and bgm_vol == -12.0:
        bgm_vol = float(getattr(bgm_clip, "volume_db", -12.0))
    spec = build_initial_timeline_spec(
        video=video_infos,
        per_clip_voice=list(per_clip_voice or []),
        global_voice=audio_info,
        bgm=bgm_info,
        bgm_volume_db=bgm_vol,
        subtitle_text=subtitle_text or "",
        subtitle_node_id=subtitle_node_id or getattr(req, "subtitle_node_id", None),
        transition=str(getattr(req, "transition", "cut") or "cut"),
        resolution=str(getattr(req, "resolution", "720p") or "720p"),
        ratio=str(getattr(req, "ratio", "auto") or "auto"),
        clip_audio_mode=str(getattr(req, "clip_audio_mode", "duck") or "duck"),
    )
    if spec.bgm is not None:
        spec.bgm.fade_in_sec = 0.0
    return spec


# ---------------------------------------------------------------------------
# FCPXML export
# ---------------------------------------------------------------------------


def _classify_ratio(w: Any, h: Any) -> str | None:
    if not (_is_finite_number(w) and _is_finite_number(h)) or float(w) <= 0 or float(h) <= 0:
        return None
    ar = float(w) / float(h)
    return min(SUPPORTED_CANVAS_RATIOS, key=lambda r: abs(math.log(ar / _RATIO_FLOAT[r])))


def _canvas_dims(spec: TimelineSpec, media: Mapping[str, Mapping[str, Any]]) -> tuple[int, int]:
    ratio = spec.canvas_ratio if spec.canvas_ratio in SUPPORTED_CANVAS_RATIOS else None
    if ratio is None:
        for c in spec.video_clips:
            m = media.get(c.node_id)
            if isinstance(m, Mapping):
                ratio = _classify_ratio(m.get("width"), m.get("height"))
                if ratio:
                    break
    return _RESOLUTION_TABLE.get((ratio or "16:9", spec.resolution), (1280, 720))


@dataclass
class _SpineItem:
    el: ET.Element
    seg_start: float
    seg_end: float
    local_start: float


def export_timeline_to_fcpxml(
    spec: TimelineSpec,
    media: Mapping[str, dict],
    *,
    project_name: str = "Lumen 成片工程",
) -> str:
    """Export FCPXML 1.10 (Final Cut Pro / DaVinci Resolve). `media[key] = {rel_path, duration_sec,
    width, height, has_audio}` keyed by MediaRef.key. Times are rational frames (`N/fps s`).

    Video clips go on the spine (xfade overlaps become `<transition>` elements centred on the overlap;
    speed / hold become `<timeMap>`); voice / SFX / BGM are connected clips on lanes -1..-6.
    Clips whose media is missing become `<gap>` (video) or are skipped (audio)."""
    spec = _coerce_spec(spec)
    fps = int(spec.fps) if spec.fps in FPS_ALLOWED else 24
    layout = compute_timeline_layout(spec)
    total = layout.total_duration_sec

    def rt(sec: float) -> str:
        frames = int(round(max(0.0, sec) * fps))
        return "0s" if frames == 0 else f"{frames}/{fps}s"

    def q(sec: float) -> float:  # quantize to frame grid
        return round(max(0.0, sec) * fps) / fps

    w, h = _canvas_dims(spec, media)
    root = ET.Element("fcpxml", {"version": "1.10"})
    resources = ET.SubElement(root, "resources")
    ET.SubElement(
        resources,
        "format",
        {
            "id": "r1",
            "name": f"FFVideoFormat{h}p{fps}",
            "frameDuration": f"1/{fps}s",
            "width": str(w),
            "height": str(h),
            "colorSpace": "1-1-1 (Rec. 709)",
        },
    )
    asset_ids: dict[str, str] = {}
    image_node_ids = {c.node_id for c in spec.video_clips if c.media_type == "image"}
    next_r = 2
    for ref in collect_timeline_media_refs(spec):
        m = media.get(ref.key)
        if not isinstance(m, Mapping) or not str(m.get("rel_path") or "").strip():
            continue
        rid = f"r{next_r}"
        next_r += 1
        is_video = ref.role == "video"
        is_image = is_video and (
            ref.key in image_node_ids
            or ref.node_type == "image"
            or str(m.get("media_type") or m.get("node_type") or "").strip().lower() == "image"
        )
        if is_image:
            attrs = {
                "id": rid,
                "name": _clean_str(m.get("name") or str(m.get("rel_path")).rsplit("/", 1)[-1], 200) or rid,
                "start": "0s",
                "duration": "0s",
                "hasVideo": "1",
                "hasAudio": "0",
                "format": "r1",
                "videoSources": "1",
            }
        else:
            dur = _positive_or_none(m.get("duration_sec")) or total
            has_audio = bool(m.get("has_audio", True)) if is_video else True
            attrs = {
                "id": rid,
                "name": _clean_str(m.get("name") or str(m.get("rel_path")).rsplit("/", 1)[-1], 200) or rid,
                "start": "0s",
                "duration": rt(dur),
                "hasVideo": "1" if is_video else "0",
                "hasAudio": "1" if has_audio else "0",
            }
            if is_video:
                attrs["format"] = "r1"
                attrs["videoSources"] = "1"
            if has_audio:
                attrs.update({"audioSources": "1", "audioChannels": "2", "audioRate": "48000"})
        asset = ET.SubElement(resources, "asset", attrs)
        ET.SubElement(asset, "media-rep", {"kind": "original-media", "src": str(m["rel_path"])})
        asset_ids[ref.key] = rid

    library = ET.SubElement(root, "library")
    event = ET.SubElement(library, "event", {"name": "Lumen Timeline"})
    project = ET.SubElement(event, "project", {"name": _clean_str(project_name, 200) or "Lumen"})
    sequence = ET.SubElement(
        project,
        "sequence",
        {
            "format": "r1",
            "duration": rt(total),
            "tcStart": "0s",
            "tcFormat": "NDF",
            "audioLayout": "stereo",
            "audioRate": "48k",
        },
    )
    spine = ET.SubElement(sequence, "spine")
    spine_items: list[_SpineItem] = []
    n = len(spec.video_clips)
    for i, (clip, cl) in enumerate(zip(spec.video_clips, layout.clips, strict=True)):
        t_in = cl.transition_sec if cl.transition_type in XFADE_TRANSITIONS else 0.0
        nxt = layout.clips[i + 1] if i + 1 < n else None
        t_out = nxt.transition_sec if (nxt and nxt.transition_type in XFADE_TRANSITIONS) else 0.0
        seg_start = q(cl.start_sec + t_in / 2)
        seg_end = q(cl.end_sec - t_out / 2)
        if seg_end <= seg_start:
            seg_end = seg_start + 1 / fps
        if t_in > 0:
            ET.SubElement(
                spine,
                "transition",
                {
                    "name": "Cross Dissolve" if cl.transition_type == "dissolve" else cl.transition_type,
                    "offset": rt(cl.start_sec),
                    "duration": rt(t_in),
                },
            )
        rid = asset_ids.get(clip.node_id)
        title = clip.title or clip.clip_id
        if rid is None:
            el = ET.SubElement(
                spine,
                "gap",
                {
                    "name": f"{title}（素材离线）",
                    "offset": rt(seg_start),
                    "start": "0s",
                    "duration": rt(seg_end - seg_start),
                },
            )
            spine_items.append(_SpineItem(el, seg_start, seg_end, 0.0))
            continue
        if clip.media_type == "image":
            local_start = 0.0
            el = ET.SubElement(
                spine,
                "asset-clip",
                {
                    "ref": rid,
                    "name": title,
                    "offset": rt(seg_start),
                    "start": "0s",
                    "duration": rt(seg_end - seg_start),
                    "tcFormat": "NDF",
                },
            )
            spine_items.append(_SpineItem(el, seg_start, seg_end, local_start))
            continue
        local_start = q(clip.in_sec / clip.speed + (seg_start - cl.start_sec))
        el = ET.SubElement(
            spine,
            "asset-clip",
            {
                "ref": rid,
                "name": title,
                "offset": rt(seg_start),
                "start": rt(local_start),
                "duration": rt(seg_end - seg_start),
                "tcFormat": "NDF",
            },
        )
        if abs(clip.speed - 1.0) > 1e-6 or clip.hold_sec > 1e-6:
            tm = ET.SubElement(el, "timeMap")
            ET.SubElement(tm, "timept", {"time": "0s", "value": "0s", "interp": "linear"})
            play_end_local = clip.out_sec / clip.speed
            ET.SubElement(tm, "timept", {"time": rt(play_end_local), "value": rt(clip.out_sec), "interp": "linear"})
            if clip.hold_sec > 1e-6:
                ET.SubElement(
                    tm,
                    "timept",
                    {"time": rt(play_end_local + clip.hold_sec), "value": rt(clip.out_sec), "interp": "linear"},
                )
        if clip.muted or spec.clip_audio_mode == "mute":
            ET.SubElement(el, "adjust-volume", {"amount": "-96dB"})
        elif abs(clip.volume_db) > 1e-6:
            ET.SubElement(el, "adjust-volume", {"amount": f"{clip.volume_db:.1f}dB"})
        spine_items.append(_SpineItem(el, seg_start, seg_end, local_start))

    def _attach(
        t_start: float,
        dur: float,
        key: str | None,
        src_in: float,
        lane: int,
        name: str,
        role: str,
        volume_db: float,
        muted: bool,
    ) -> None:
        rid = asset_ids.get(key or "")
        if rid is None or not spine_items:
            return
        t_start = q(t_start)
        dur = q(min(total, t_start + dur)) - t_start
        if dur < 1 / fps - 1e-6:
            return
        parent = spine_items[-1]
        for sp in spine_items:
            if sp.seg_start - 1e-6 <= t_start < sp.seg_end - 1e-6:
                parent = sp
                break
        offset = parent.local_start + (t_start - parent.seg_start)
        el = ET.SubElement(
            parent.el,
            "asset-clip",
            {
                "ref": rid,
                "lane": str(lane),
                "offset": rt(offset),
                "name": name,
                "start": rt(src_in),
                "duration": rt(dur),
                "audioRole": role,
            },
        )
        if muted:
            el.set("enabled", "0")
        if abs(volume_db) > 1e-6:
            ET.SubElement(el, "adjust-volume", {"amount": f"{volume_db:.1f}dB"})

    for v in spec.voice_clips:
        _attach(
            v.start_sec, _audio_len(v), v.node_id, v.in_sec, -1, v.title or v.clip_id, "dialogue", v.volume_db, v.muted
        )
    for s in spec.sfx_clips:
        _attach(
            s.start_sec,
            _audio_len(s),
            _item_key(s),
            s.in_sec,
            -(2 + s.lane),
            s.title or s.clip_id,
            "effects",
            s.volume_db,
            s.muted,
        )
    if spec.bgm is not None:
        b = spec.bgm
        key = _item_key(b)
        m = media.get(key or "")
        bdur = (_positive_or_none(m.get("duration_sec")) if isinstance(m, Mapping) else None) or _positive_or_none(
            b.source_duration_sec
        )
        lane = -(2 + SFX_LANES)
        name = b.title or "BGM"
        if bdur is None or bdur <= b.in_sec:
            _attach(0.0, total, key, b.in_sec, lane, name, "music", b.volume_db, b.muted)
        else:
            for cursor, length, src_in in music_segments(total, bdur, b.in_sec, fps, b.loop):
                _attach(cursor, length, key, src_in, lane, name, "music", b.volume_db, b.muted)
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + body + "\n"


# ---------------------------------------------------------------------------
# Agent-facing summaries
# ---------------------------------------------------------------------------


def _short(s: str, n: int) -> str:
    s = (s or "").replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def summarize_timeline_for_agent(
    spec: TimelineSpec | Mapping[str, Any],
    *,
    report: MediaRefReport | None = None,
    max_chars: int = 2500,
) -> str:
    """Compact, deterministic timeline table for the agent (clip ids, times, anchors, status)."""
    spec = _coerce_spec(spec)
    layout = compute_timeline_layout(spec)
    offline = set(report.offline) if report else set()
    updated = set(report.updated) if report else set()

    def flags(cid: str) -> str:
        f = ""
        if cid in offline:
            f += " [离线]"
        if cid in updated:
            f += " [已更新]"
        return f

    lines = [
        f"成片工程 r{spec.revision} · {spec.resolution} · 画幅 {spec.canvas_ratio} · {spec.fps}fps · "
        f"原声 {spec.clip_audio_mode} · 总长 {layout.total_duration_sec:.2f}s",
        f"视频轨（{len(spec.video_clips)} 镜）clip_id | 标题 | 时间轴 | 源入出 | 倍速 | 定格 | 入场转场",
    ]
    for c, cl in zip(spec.video_clips, layout.clips, strict=True):
        tr = f"{cl.transition_type} {cl.transition_sec:.2f}s" if cl.transition_type != "none" else "无"
        if c.media_type == "image":
            img_tag = f" [图:{c.motion}]"
            audio = ""
        else:
            img_tag = ""
            audio = " 静音" if c.muted else (f" 原声{c.volume_db:+g}dB" if c.volume_db else "")
        lines.append(
            f"{c.clip_id} | {_short(c.title, 16)} | {cl.start_sec:.2f}-{cl.end_sec:.2f} | "
            f"{c.in_sec:.2f}-{c.out_sec:.2f} | {c.speed:g}x | {c.hold_sec:.2f} | {tr}{img_tag}{audio}{flags(c.clip_id)}"
        )
    if spec.voice_clips:
        lines.append(f"配音轨（{len(spec.voice_clips)}）clip_id | 标题 | 时间轴 | 锚定 | 源入出 | 音量")
        for v in spec.voice_clips:
            anchor = f"{v.anchor_clip_id}{v.anchor_offset_sec:+.2f}" if v.anchor_clip_id else "绝对"
            lines.append(
                f"{v.clip_id} | {_short(v.title, 14)} | {v.start_sec:.2f}-{v.start_sec + _audio_len(v):.2f} | "
                f"{anchor} | {v.in_sec:.2f}-{v.out_sec:.2f} | {v.volume_db:g}dB"
                f"{' 静音' if v.muted else ''}{flags(v.clip_id)}"
            )
    if spec.sfx_clips:
        lines.append(f"音效轨（{len(spec.sfx_clips)}）clip_id | 音效 | 泳道 | 时间轴 | 锚定 | 音量")
        for s in sorted(spec.sfx_clips, key=lambda x: x.start_sec):
            anchor = f"{s.anchor_clip_id}{s.anchor_offset_sec:+.2f}" if s.anchor_clip_id else "绝对"
            src = s.sfx_id or s.node_id
            lines.append(
                f"{s.clip_id} | {_short(s.title, 12)}({src}) | L{s.lane} | "
                f"{s.start_sec:.2f}-{s.start_sec + _audio_len(s):.2f} | {anchor} | {s.volume_db:g}dB"
                f"{' 静音' if s.muted else ''}{flags(s.clip_id)}"
            )
    if spec.bgm is not None:
        b = spec.bgm
        lines.append(
            f"配乐：{_short(b.title, 16) or '-'}（{b.sfx_id or b.node_id}）入点 {b.in_sec:.2f}s · {b.volume_db:g}dB · "
            f"闪避{'开' if b.ducking else '关'} · 循环{'开' if b.loop else '关'}"
            f"{' · 静音' if b.muted else ''}{flags('bgm')}"
        )
    else:
        lines.append("配乐：无")
    if report is not None and (report.offline or report.updated):
        lines.append(f"素材状态：离线 {len(report.offline)} 处，已更新 {len(report.updated)} 处")
    if spec.subtitle is not None and spec.subtitle.cues:
        sub = spec.subtitle
        lines.append(
            f"字幕：{len(sub.cues)} 条 · {sub.style_preset}（{subtitle_preset_display_color(sub.style_preset)}） · "
            f"{'启用' if sub.enabled else '关闭'} · 单句平移用 shift_subtitle(cue_id,delta_sec)，提前用负数，勿替换整轨"
        )
        for index, cue in enumerate(sub.cues, 1):
            anchor = f"{cue.anchor_clip_id}{cue.anchor_offset_sec:+.3f}" if cue.anchor_clip_id else "绝对"
            lines.append(
                f"  第{index}句 cue_id={cue.id} | {cue.start_sec:.3f}-{cue.end_sec:.3f}s"
                f" | {anchor} | {_short(cue.text, 32)}"
            )
    else:
        lines.append("字幕：无")
    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    kept: list[str] = []
    budget = max(0, max_chars - 24)
    used = 0
    for ln in lines:
        add = len(ln) + (1 if kept else 0)
        if used + add > budget:
            break
        kept.append(ln)
        used += add
    omitted = len(lines) - len(kept)
    result = "\n".join(kept) + f"\n…（已截断，省略 {omitted} 行）"
    return result[:max_chars]


def timeline_brief_marker(spec: TimelineSpec | Mapping[str, Any], report: MediaRefReport | None = None) -> str:
    """One-line marker: "成片工程 r7 · 6 镜 · 32.5s · SFX 4 · 2 处素材已更新"."""
    try:
        s = _coerce_spec(spec)
    except Exception:
        return "成片工程（时间轴数据异常）"
    layout = compute_timeline_layout(s)
    parts = [f"成片工程 r{s.revision}", f"{len(s.video_clips)} 镜", f"{layout.total_duration_sec:.1f}s"]
    if s.sfx_clips:
        parts.append(f"SFX {len(s.sfx_clips)}")
    if report is not None:
        if report.updated:
            parts.append(f"{len(report.updated)} 处素材已更新")
        if report.offline:
            parts.append(f"{len(report.offline)} 处素材离线")
    return " · ".join(parts)


__all__ = [
    "ALL_TRANSITIONS",
    "FADE",
    "FPS_ALLOWED",
    "HOLD",
    "IMAGE_CLIP_DUR",
    "IMAGE_MOTIONS",
    "LIMITS",
    "MAX_SFX_CLIPS",
    "MAX_SPEC_BYTES",
    "MAX_SUB_CUES",
    "MAX_TOTAL_SEC",
    "MAX_VIDEO_CLIPS",
    "MAX_VOICE_CLIPS",
    "SFX_LANES",
    "SPEED",
    "SUBTITLE_PRESETS",
    "SUPPORTED_CANVAS_RATIOS",
    "TIMELINE_OP_TYPES",
    "VOLUME_DB",
    "XFADE_TRANSITIONS",
    "ClipLayout",
    "MediaRef",
    "MediaRefInfo",
    "MediaRefReport",
    "SfxRefInfo",
    "SubtitlePreset",
    "TimelineBgmSpec",
    "TimelineImageMotion",
    "TimelineLayout",
    "TimelineOpsResult",
    "TimelineSfxClip",
    "TimelineSpec",
    "TimelineSubtitleCue",
    "TimelineSubtitleSpec",
    "TimelineTransition",
    "TimelineVideoClip",
    "TimelineVoiceClip",
    "TransitionType",
    "apply_timeline_ops",
    "build_initial_timeline_spec",
    "build_timeline_spec_from_legacy_request",
    "bump_revision",
    "clamp_to_media",
    "clip_effective_duration",
    "clip_play_duration",
    "collect_timeline_media_refs",
    "compute_timeline_layout",
    "export_timeline_to_fcpxml",
    "map_source_anchors_to_timeline",
    "normalize_sfx_uri",
    "normalize_timeline_spec",
    "normalize_transition_type",
    "parse_srt_to_cues",
    "remap_timeline_node_ids",
    "resolve_timeline_anchors",
    "serialize_cues_to_srt",
    "spec_to_storage_dict",
    "split_video_clip",
    "strip_timeline_snapshots",
    "subtitle_preset_display_color",
    "summarize_timeline_for_agent",
    "timeline_brief_marker",
    "validate_media_refs",
]
