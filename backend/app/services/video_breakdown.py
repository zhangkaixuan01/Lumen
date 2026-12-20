"""Hybrid AI + FFmpeg Video Shot Breakdown & One-Click Replication Blueprint Service.

Architecture:
1. Physical Pre-Scan (`FFmpeg scdet` at 320px width, <0.4s): probes exact duration, aspect ratio,
   and physical pixel scene-change candidate timestamps `(time_sec, score)`.
2. Semantic Director Breakdown (`Doubao Seed 2.1 Pro` primary, `DeepSeek Flash Vision` fallback):
   watches the full video (`fps=1.0..2.0`) with physical candidates as reference anchors, filters out
   false-positive subtitle/strobe flashes, adds soft dissolve/camera-beat cuts, and outputs structured
   per-shot cinematography analysis + reverse-engineered Seedream (image) & Seedance (video) prompts.
3. Magnetic Cut Snapping & Anti-Black-Frame Crisp Keyframe Extraction: snaps model timestamps within
   `+-0.55s` to frame-accurate FFmpeg hard cuts, offsets past transition blur, skips black fade-in
   frames via luminance check, and persists crisp first-frame assets.
4. Atomic Canvas Materialization: spawns an organized Storyboard Group with Summary Card, Original
   First Frames, Structured Shot Scripts, and optional pre-wired `idle` Replication Skeleton nodes.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import math
import mimetypes
import re
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg
from fastapi import HTTPException
from PIL import Image, ImageStat
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import is_group_node
from app.agents.ops.serializers import (
    MODALITY_BADGES,
    _is_asset_authorized,
    clamp_video_params_for_model,
    resolve_smart_default_node_model,
    serialize_edge_for_sse,
    serialize_node_for_sse,
)
from app.agents.ops.spatial import _find_non_overlapping_pos
from app.agents.perception import (
    _extract_storage_object_key,
    _is_local_object_key_authorized,
    _is_local_storage_backed,
    _is_safe_download_url,
    load_node_media,
)
from app.api.deps import has_canvas_access
from app.api.v1.teams import get_user_accessible_team_ids
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.user_credentials import resolve_user_registry
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.user import User
from app.providers import ModelRegistry, TextGenerationRequest
from app.services.image_studio import (
    SubprocessCancelToken,
    activate_subprocess_cancel_token,
    reset_subprocess_cancel_token,
    run_ffmpeg_killable,
)
from app.services.usage_audit import audit_scope, begin_audit
from app.services.video_clip import (
    VIDEO_CLIP_MAX_BYTES,
    _run_video_clips_pipeline_sync,
    is_svg_video_output,
    probe_video_stream_sync,
)
from app.storage import StorageProvider, get_storage_provider
from app.storage.auth import is_internal_storage_url, normalize_storage_object_key
from app.storage.base import StorageObjectTooLargeError, cleanup_orphan_storage_keys
from app.storage.local import resolve_safe_local_path

logger = logging.getLogger(__name__)

ARK_VIDEO_PUBLIC_URL_MAX_BYTES = 50 * 1024 * 1024
ARK_VIDEO_INLINE_BASE64_MAX_BYTES = 18 * 1024 * 1024
DASHSCOPE_INLINE_RAW_MAX_BYTES = 7 * 1024 * 1024
_ARK_VIDEO_SUPPORTED_EXTS = frozenset({".mp4", ".mov", ".avi"})
_ARK_VIDEO_UNSUPPORTED_EXTS = frozenset({".webm", ".mkv", ".flv", ".ogv", ".3gp", ".ts", ".wmv"})
_ARK_VIDEO_SUPPORTED_MIMES = frozenset(
    {"video/mp4", "video/quicktime", "video/x-msvideo", "video/avi"}
)


def _should_retry_without_json_schema(exc: Exception) -> bool:
    """Only retry without `json_schema` on schema/format/parameter incompatibility, never auth/quota/safety."""
    msg = str(exc)
    resp = getattr(exc, "response", None)
    resp_text = ""
    if resp is not None:
        try:
            raw_t = getattr(resp, "text", "")
            if isinstance(raw_t, str):
                resp_text = raw_t[:1000]
        except Exception:
            resp_text = ""
    low = f"{msg} {resp_text}".lower()
    status_code = getattr(exc, "status_code", None)
    if status_code is None and resp is not None:
        status_code = getattr(resp, "status_code", None)
    if isinstance(status_code, int) and status_code in (401, 402, 403, 404, 412, 413, 429):
        return False
    non_schema_blockers = (
        "401",
        "402",
        "403",
        "429",
        "unauthorized",
        "invalidapikey",
        "authentication",
        "forbidden",
        "quota",
        "rate limit",
        "ratelimit",
        "setlimitexceeded",
        "sensitivecontentdetected",
        "policyviolation",
        "inputcontentblocked",
        "content_filter",
        "moderation",
        "安全审核",
        "合规限制",
        "额度",
        "余额",
        "配额",
        "限流",
        "api key",
        "未开通",
    )
    if any(k in low for k in non_schema_blockers):
        return False
    schema_hints = (
        "json_schema",
        "response_format",
        "text.format",
        "structured output",
        "schema",
        "unsupportedparameter",
        "invalidparameter",
        "invalid_request_error",
        "invalid argument",
        "additionalproperties",
        "strict",
        "unsupported",
        "不支持",
        "400",
    )
    return any(k in low for k in schema_hints)

_VIDEO_BREAKDOWN_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "shots"],
    "properties": {
        "summary": {
            "type": "object",
            "additionalProperties": False,
            "required": ["pacing", "visual_style", "audio_bgm", "full_dialogue"],
            "properties": {
                "pacing": {"type": "string"},
                "visual_style": {"type": "string"},
                "audio_bgm": {"type": "string"},
                "full_dialogue": {"type": "string"},
            },
        },
        "shots": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "index",
                    "title",
                    "start_sec",
                    "end_sec",
                    "cut_type",
                    "shot_scale",
                    "camera_angle",
                    "camera_movement",
                    "action_desc",
                    "audio_dialogue",
                    "image_prompt",
                    "video_prompt",
                ],
                "properties": {
                    "index": {"type": "integer"},
                    "title": {"type": "string"},
                    "start_sec": {"type": "number"},
                    "end_sec": {"type": "number"},
                    "cut_type": {"type": "string", "enum": ["hard", "soft"]},
                    "shot_scale": {"type": "string"},
                    "camera_angle": {"type": "string"},
                    "camera_movement": {"type": "string"},
                    "action_desc": {"type": "string"},
                    "audio_dialogue": {"type": "string"},
                    "image_prompt": {"type": "string"},
                    "video_prompt": {"type": "string"},
                },
            },
        },
    },
}

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_DIM_RE = re.compile(r"Stream\s+#\d+:\d+.*Video:.*?\b(\d{2,5})x(\d{2,5})\b")
_SCDET_RE = re.compile(
    r"lavfi\.scd\.score:\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*lavfi\.scd\.time:\s*([0-9]+(?:\.[0-9]+)?)"
)

CANONICAL_RATIOS: tuple[tuple[str, float, tuple[float, float], tuple[float, float]], ...] = (
    # (ratio_str, numeric_aspect, image_card_wh, video_card_wh)
    ("16:9", 16.0 / 9.0, (320.0, 180.0), (336.0, 189.0)),
    ("9:16", 9.0 / 16.0, (198.0, 352.0), (208.0, 370.0)),
    ("1:1", 1.0, (256.0, 256.0), (256.0, 256.0)),
    ("4:3", 4.0 / 3.0, (284.0, 213.0), (288.0, 216.0)),
    ("3:4", 3.0 / 4.0, (216.0, 288.0), (224.0, 299.0)),
    ("21:9", 21.0 / 9.0, (364.0, 156.0), (378.0, 162.0)),
)


class VideoBreakdownAnalyzeRequest(BaseModel):
    max_shots: int = Field(default=8, ge=2, le=16)
    sensitivity: Literal["auto", "fine", "coarse"] = "auto"
    adaptation_hint: str | None = Field(default=None, max_length=600)


class VideoBreakdownSummary(BaseModel):
    pacing: str = ""
    visual_style: str = ""
    audio_bgm: str = ""
    full_dialogue: str = ""


class VideoBreakdownShotItem(BaseModel):
    index: int
    title: str
    start_sec: float
    end_sec: float
    duration_sec: float
    cut_type: Literal["hard", "soft"] = "hard"
    first_frame_url: str
    thumbnail_url: str
    first_frame_object_key: str = ""
    thumbnail_object_key: str = ""
    first_frame_asset_id: str | None = None
    shot_scale: str = "中景"
    camera_angle: str = "平视"
    camera_movement: str = "固定机位"
    action_desc: str = ""
    audio_dialogue: str = ""
    image_prompt: str = ""
    video_prompt: str = ""


class VideoBreakdownAnalyzeResponse(BaseModel):
    source_node_id: str
    source_title: str
    duration_seconds: float
    aspect_ratio: str
    engine: Literal[
        "seed_2_1_hybrid",
        "qwen_omni_hybrid",
        "deepseek_vision_hybrid",
        "ffmpeg_heuristic",
    ]
    summary: VideoBreakdownSummary
    shots: list[VideoBreakdownShotItem]


class VideoBreakdownShotApplyItem(BaseModel):
    index: int
    title: str = Field(..., max_length=160)
    start_sec: float = Field(..., ge=0.0)
    end_sec: float = Field(..., gt=0.0)
    first_frame_url: str
    thumbnail_url: str | None = None
    first_frame_object_key: str | None = None
    thumbnail_object_key: str | None = None
    first_frame_asset_id: str | None = None
    shot_scale: str = "中景"
    camera_angle: str = "平视"
    camera_movement: str = "固定机位"
    action_desc: str = ""
    audio_dialogue: str = ""
    image_prompt: str = ""
    video_prompt: str = ""

    @model_validator(mode="after")
    def _validate_interval(self) -> VideoBreakdownShotApplyItem:
        if not (math.isfinite(self.start_sec) and math.isfinite(self.end_sec)):
            raise ValueError("镜头起止时间必须为合法有限数值")
        if self.end_sec < self.start_sec + 0.15:
            raise ValueError("镜头结束时间必须大于起始时间至少 0.15 秒")
        return self


class VideoBreakdownApplyRequest(BaseModel):
    group_title: str | None = Field(default=None, max_length=160)
    include_summary_card: bool = True
    include_replication_skeleton: bool = True
    connect_original_frame_to_replica: bool = False
    extract_shot_clips: bool = False
    aspect_ratio: str = "16:9"
    summary: VideoBreakdownSummary | None = None
    shots: list[VideoBreakdownShotApplyItem] = Field(..., min_length=1, max_length=16)


def _match_canonical_ratio(width: int, height: int, fallback: str = "16:9") -> str:
    if width <= 0 or height <= 0:
        for r_str, _, _, _ in CANONICAL_RATIOS:
            if r_str == fallback:
                return r_str
        return "16:9"
    aspect = float(width) / float(height)
    best_r = "16:9"
    best_diff = 999.0
    for r_str, r_val, _, _ in CANONICAL_RATIOS:
        diff = abs(aspect - r_val)
        if diff < best_diff:
            best_diff = diff
            best_r = r_str
    return best_r


def _card_dims_for_ratio(ratio: str) -> tuple[tuple[float, float], tuple[float, float]]:
    for r_str, _, img_wh, vid_wh in CANONICAL_RATIOS:
        if r_str == ratio:
            return img_wh, vid_wh
    return (320.0, 180.0), (336.0, 189.0)


def _format_mmss(sec: float) -> str:
    s = max(0.0, float(sec))
    mins = int(s // 60)
    rem = s - mins * 60
    return f"{mins:02d}:{rem:04.1f}"


def _probe_and_scan_cuts_sync(
    ffmpeg_exe: str,
    video_path: Path,
    *,
    sensitivity: Literal["auto", "fine", "coarse"] = "auto",
    fallback_ratio: str = "16:9",
) -> tuple[float, str, bool, list[tuple[float, float]]]:
    """Probe `(duration_sec, canonical_ratio, has_audio, physical_cuts[(time_sec, score)])`."""
    th = 7.5 if sensitivity == "fine" else (14.0 if sensitivity == "coarse" else 10.0)
    proc = run_ffmpeg_killable(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-i",
            str(video_path),
            "-vf",
            f"scale=320:-2,format=rgb24,scdet=threshold={th}",
            "-an",
            "-f",
            "null",
            "-",
        ],
        text=True,
        timeout=60.0,
    )
    stderr = proc.stderr or ""
    has_audio = "Audio:" in stderr

    dur = 0.0
    m_dur = _DURATION_RE.search(stderr)
    if m_dur:
        dur = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))

    w, h = 0, 0
    m_dim = _VIDEO_DIM_RE.search(stderr)
    if m_dim:
        w, h = int(m_dim.group(1)), int(m_dim.group(2))
    ratio = _match_canonical_ratio(w, h, fallback=fallback_ratio)

    raw_cuts: list[tuple[float, float]] = []
    for m_sc in _SCDET_RE.finditer(stderr):
        score = float(m_sc.group(1))
        t_sec = float(m_sc.group(2))
        if dur > 0 and (t_sec < 0.55 or t_sec > dur - 0.45):
            continue
        raw_cuts.append((round(t_sec, 3), round(score, 2)))

    raw_cuts.sort(key=lambda x: x[0])
    merged_cuts: list[tuple[float, float]] = []
    for t_sec, score in raw_cuts:
        if merged_cuts and (t_sec - merged_cuts[-1][0]) < 0.55:
            if score > merged_cuts[-1][1]:
                merged_cuts[-1] = (t_sec, score)
        else:
            merged_cuts.append((t_sec, score))

    return dur, ratio, has_audio, merged_cuts


def _build_heuristic_intervals(
    total_duration: float,
    physical_cuts: list[tuple[float, float]],
    max_shots: int,
) -> list[tuple[float, float, Literal["hard", "soft"]]]:
    """Build baseline shot intervals `[start_sec, end_sec, cut_type]` when no VLM video stream is used."""
    dur = max(0.5, round(total_duration, 2))
    if physical_cuts:
        # Keep top `max_shots - 1` cuts by scene change score, then sort chronologically
        ranked = sorted(physical_cuts, key=lambda x: x[1], reverse=True)[: max(1, max_shots - 1)]
        chosen_times = sorted(t for t, _ in ranked)
        intervals: list[tuple[float, float, Literal["hard", "soft"]]] = []
        cursor = 0.0
        for idx, ct in enumerate(chosen_times):
            if ct - cursor < 0.7:
                continue
            intervals.append((round(cursor, 2), round(ct, 2), "hard" if idx > 0 else "hard"))
            cursor = ct
        if dur - cursor >= 0.5:
            intervals.append((round(cursor, 2), dur, "hard"))
        elif intervals:
            prev_s, _, prev_k = intervals[-1]
            intervals[-1] = (prev_s, dur, prev_k)
        if intervals:
            return intervals[:max_shots]

    # Single-take / smooth dissolve video without hard cuts: split into narrative beats if > 5.5s
    if dur <= 5.5 or max_shots <= 1:
        return [(0.0, dur, "hard")]
    target_beats = min(max_shots, max(2, round(dur / 4.2)))
    step = dur / target_beats
    beats: list[tuple[float, float, Literal["hard", "soft"]]] = []
    for i in range(target_beats):
        s_t = round(i * step, 2)
        e_t = dur if i == target_beats - 1 else round((i + 1) * step, 2)
        beats.append((s_t, e_t, "hard" if i == 0 else "soft"))
    return beats


def _extract_single_frame_jpeg_bytes_sync(
    ffmpeg_exe: str,
    video_path: Path,
    timestamp_sec: float,
    out_path: Path,
    *,
    max_edge: int = 1280,
) -> tuple[bytes | None, float]:
    """Extract 1 frame at `timestamp_sec`, returning `(jpeg_bytes, mean_luminance)`."""
    scale_expr = (
        f"scale='if(gt(iw,ih),min({max_edge},iw),-2)':'if(gt(iw,ih),-2,min({max_edge},ih))'"
    )
    proc = run_ffmpeg_killable(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-ss",
            f"{max(0.0, timestamp_sec):.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            scale_expr,
            "-q:v",
            "2",
            str(out_path),
        ],
        text=False,
        timeout=20.0,
    )
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        return None, 128.0
    raw = out_path.read_bytes()
    lum = 128.0
    try:
        with Image.open(io.BytesIO(raw)) as im:
            lum = float(ImageStat.Stat(im.convert("L")).mean[0])
    except Exception:
        lum = 128.0
    return raw, lum


def _extract_clean_shot_keyframes_sync(
    ffmpeg_exe: str,
    video_path: Path,
    shots_timing: list[tuple[float, float, Literal["hard", "soft"]]],
    work_dir: Path,
) -> list[tuple[bytes, bytes]]:
    """Extract `(full_jpeg_bytes, thumb_jpeg_bytes)` per shot with transition offset & anti-black-frame guard."""
    results: list[tuple[bytes, bytes]] = []
    for idx, (st_sec, ed_sec, cut_type) in enumerate(shots_timing):
        seg_dur = max(0.2, ed_sec - st_sec)
        if idx == 0 and st_sec <= 0.05:
            offset = min(0.16, seg_dur * 0.20)
        elif cut_type == "soft":
            offset = min(0.45, seg_dur * 0.30)
        else:
            offset = min(0.20, seg_dur * 0.22)
        sample_ts = min(max(0.0, ed_sec - 0.04), st_sec + offset)

        out_full = work_dir / f"shot_{idx:02d}_full.jpg"
        raw_bytes, lum = _extract_single_frame_jpeg_bytes_sync(
            ffmpeg_exe, video_path, sample_ts, out_full, max_edge=1280
        )
        # Anti-black-frame guard: if fade-in black frame (`lum < 14`), step forward into the shot
        if (raw_bytes is None or lum < 14.0) and seg_dur > 0.65:
            alt_ts = min(max(0.0, ed_sec - 0.05), st_sec + min(0.85, seg_dur * 0.45))
            alt_bytes, alt_lum = _extract_single_frame_jpeg_bytes_sync(
                ffmpeg_exe, video_path, alt_ts, out_full, max_edge=1280
            )
            if alt_bytes and (raw_bytes is None or alt_lum > lum):
                raw_bytes = alt_bytes

        if raw_bytes is None:
            # Final fallback at 0.0s
            raw_bytes, _ = _extract_single_frame_jpeg_bytes_sync(
                ffmpeg_exe, video_path, 0.0, out_full, max_edge=1280
            )
        if raw_bytes is None:
            # Synthesize 1x1 neutral placeholder only if video stream completely unreadable
            buf = io.BytesIO()
            Image.new("RGB", (640, 360), (24, 26, 32)).save(buf, format="JPEG", quality=85)
            raw_bytes = buf.getvalue()

        # Generate lightweight 480px thumbnail
        thumb_bytes = raw_bytes
        try:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((480, 480), Image.Resampling.LANCZOS)
                tbuf = io.BytesIO()
                rgb.save(tbuf, format="JPEG", quality=84)
                thumb_bytes = tbuf.getvalue()
        except Exception:
            thumb_bytes = raw_bytes

        results.append((raw_bytes, thumb_bytes))
    return results


def _parse_json_object_loose(raw_text: str) -> dict[str, Any] | None:
    txt = (raw_text or "").strip()
    if not txt:
        return None
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*```$", "", txt).strip()
    try:
        parsed = json.loads(txt)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start = txt.find("{")
    end = txt.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(txt[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
    return None


def _normalize_and_snap_model_shots(
    raw_shots: list[Any],
    *,
    total_duration: float,
    physical_cuts: list[tuple[float, float]],
    max_shots: int,
) -> list[dict[str, Any]]:
    """Validate VLM shot intervals and magnetically snap boundaries within `+-0.55s` to FFmpeg hard cuts."""
    dur = round(max(0.25, float(total_duration)), 2)
    cleaned: list[dict[str, Any]] = []
    for item in raw_shots:
        if not isinstance(item, dict):
            continue
        try:
            st = max(0.0, float(item.get("start_sec", 0.0)))
            ed = min(dur, float(item.get("end_sec", dur)))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(st) and math.isfinite(ed)) or ed <= st + 0.20:
            continue
        cleaned.append({**item, "start_sec": st, "end_sec": ed})

    if not cleaned:
        return []

    cleaned.sort(key=lambda s: (float(s["start_sec"]), float(s["end_sec"])))
    max_fit = min(max_shots, max(1, int(dur // 0.55)))
    cleaned = cleaned[:max_fit]

    if dur < 1.0 or len(cleaned) <= 1:
        cleaned[0]["start_sec"] = 0.0
        cleaned[0]["end_sec"] = dur
        return [cleaned[0]]

    # Force first shot to start at 0.0 and make contiguous clean intervals without exceeding `dur`
    cleaned[0]["start_sec"] = 0.0
    valid_count = len(cleaned)
    for i in range(1, len(cleaned)):
        prev = cleaned[i - 1]
        cur = cleaned[i]
        min_b = round(float(prev["start_sec"]) + 0.55, 2)
        max_b = round(dur - 0.45 * (len(cleaned) - i), 2)
        if min_b > max_b:
            prev["end_sec"] = dur
            valid_count = i
            break

        boundary = float(cur["start_sec"])
        best_cut: float | None = None
        best_dist = 0.56
        for cut_t, _score in physical_cuts:
            dist = abs(cut_t - boundary)
            if dist <= best_dist:
                best_dist = dist
                best_cut = cut_t

        snapped = best_cut is not None
        eff_b = round(best_cut if best_cut is not None else boundary, 2)
        if min_b <= eff_b <= max_b:
            prev["end_sec"] = eff_b
            cur["start_sec"] = eff_b
            cur["cut_type"] = "hard" if snapped else (
                "soft" if str(cur.get("cut_type") or "").lower() == "soft" else "hard"
            )
        else:
            fallback_b = round(max(min_b, min(max_b, float(prev["end_sec"]))), 2)
            prev["end_sec"] = fallback_b
            cur["start_sec"] = fallback_b

    cleaned = cleaned[:valid_count]
    cleaned[-1]["end_sec"] = dur
    filtered = [
        s
        for s in cleaned
        if 0.0 <= float(s["start_sec"]) < float(s["end_sec"]) <= dur
        and (float(s["end_sec"]) - float(s["start_sec"])) >= 0.30
    ]
    if not filtered:
        return [{**cleaned[0], "start_sec": 0.0, "end_sec": dur}]
    filtered[0]["start_sec"] = 0.0
    filtered[-1]["end_sec"] = dur
    return filtered


def _build_director_breakdown_prompt(
    *,
    total_duration: float,
    aspect_ratio: str,
    max_shots: int,
    physical_cuts: list[tuple[float, float]],
    adaptation_hint: str | None,
    from_frames_only: bool = False,
) -> str:
    cut_hint_str = (
        ", ".join(f"{t:.2f}s" for t, _ in physical_cuts[:28])
        if physical_cuts
        else "未检测到明显像素硬切（可能包含平滑叠化或一镜到底运镜）"
    )
    adapt_clause = ""
    if adaptation_hint and adaptation_hint.strip():
        adapt_clause = (
            f"\n【用户复刻改编要求】：{adaptation_hint.strip()}\n"
            "⚠️ 编写每镜的 `image_prompt` 和 `video_prompt` 时，必须在保留原镜头的构图景别、光影色调与运镜调度的前提下，"
            "直接按上述改编要求替换主体/场景，并**原封不动保留用户填写的所有 `@名称` 引用标记**！\n"
        )
    else:
        adapt_clause = (
            "\n编写每镜的 `image_prompt` 和 `video_prompt` 时，请将原片主体进行可直接复刻的清晰具象化描述"
            "（去除原片水印、字幕花字与平台贴纸干扰），方便创作者一键复刻同款构图光影与运镜节奏。\n"
        )

    mode_intro = (
        "请根据提供的按时间顺序抽取的分镜关键帧画面，为每一镜撰写专业导演拉片分析与复刻提示词。"
        if from_frames_only
        else (
            f"请仔细观看整段参考视频（总时长 {total_duration:.2f} 秒，画幅 {aspect_ratio}），"
            "完成专业导演级「分镜拉片拆解」。\n"
            f"FFmpeg 预扫描到的物理画面突变候选时间点：[{cut_hint_str}]。\n"
            "切镜决策规则（由你掌握最终语义决定权）：\n"
            "1. 过滤伪切点：若某候选点仅因弹出花字字幕、闪白卡点特效或主体短暂遮挡产生，"
            "仍属同一机位镜头，请忽略不切！\n"
            "2. 采纳真硬切：若候选点确为机位/场景切换，请直接采纳该精确秒数，并将 `cut_type` 设为 `\"hard\"`。\n"
            "3. 补齐软转场与长镜头节拍：若存在渐变叠化转场或一镜到底中明显的景别推进/叙事转折，"
            "请自主补充切点并将 `cut_type` 设为 `\"soft\"`。\n"
            f"4. 全片镜头总数控制在 1 ~ {max_shots} 镜之间，所有镜头首尾相连覆盖 `0.0` ~ `{total_duration:.2f}` 秒。"
        )
    )

    return (
        f"你是 Lumen 影视工作室的首席分镜拉片导演。\n{mode_intro}\n{adapt_clause}\n"
        "请严格只输出一个合法 JSON 对象（不要输出 Markdown 代码块或额外解释），格式如下：\n"
        "{\n"
        '  "summary": {\n'
        '    "pacing": "剪辑节奏与叙事钩子总结（如：快切卡点/前3秒特写强钩子，50字内）",\n'
        '    "visual_style": "全片色调、光影质感与美术风格配方（80字内）",\n'
        '    "audio_bgm": "配乐曲风节拍、环境音效与人声情绪特征（60字内）",\n'
        '    "full_dialogue": "提取出的全片旁白或台词全文（无台词填 \\"\\"）"\n'
        "  },\n"
        '  "shots": [\n'
        "    {\n"
        '      "index": 1,\n'
        '      "title": "4~10字镜头短标题",\n'
        '      "start_sec": 0.0,\n'
        '      "end_sec": 2.5,\n'
        '      "cut_type": "hard",\n'
        '      "shot_scale": "特写/近景/中景/全景/远景",\n'
        '      "camera_angle": "平视/低机位仰拍/高机位俯拍/过肩/顶拍",\n'
        '      "camera_movement": "单一主导运镜（固定机位/缓慢推镜/拉镜/横摇/跟拍/环绕/手持微晃，每镜仅选其一）",\n'
        '      "action_desc": "原片该镜画面主体、构图与动作变化拆解（60字内）",\n'
        '      "audio_dialogue": "该镜对应的台词、旁白或重音卡点音效'
        '（有台词按「角色台词（情绪）：“内容”」，旁白按「角色（V.O.）说：“内容”」，无则填 \\"\\"）",\n'
        '      "image_prompt": "用于 Seedream 生成该镜复刻首帧的高质量生图提示词'
        '（写清主体外观、景别构图、光影色温与材质细节，不含任何花字水印，80~160字）",\n'
        '      "video_prompt": "用于 Seedance 生成该镜动态画面的导演运镜提示词'
        '（写清起幅构图、主体连贯动作轨迹、2~4处可观察微表情与肢体细节、单一主导运镜、光影声效，以及清晰的落幅结束状态以便衔接下一镜；'
        '小众专业摄影术语请转译为可感知的物理运动与焦段光影描述；有对白须按「语种/口音+说话人+{台词}」或「角色台词（情绪）：“内容”」'
        '或旁白「角色（V.O.）说：“内容”，人物嘴唇闭合」，正文严禁使用【】避免画面字幕泄露，80~240字）"\n'
        "    }\n"
        "  ]\n"
        "}"
    )


def format_shot_script_markdown(
    shot: VideoBreakdownShotItem | VideoBreakdownShotApplyItem,
    duration_sec: float,
) -> str:
    """Render structured, human-readable & copy-ready Markdown for each Shot Script Text Node."""
    time_badge = f"{_format_mmss(shot.start_sec)} – {_format_mmss(shot.end_sec)} ({duration_sec:.1f}s)"
    lines = [
        f"### 镜 {shot.index:02d} · {shot.title}",
        f"- **时间码**：`{time_badge}`",
        f"- **视听参数**：{shot.shot_scale} · {shot.camera_angle} · {shot.camera_movement}",
    ]
    if shot.action_desc.strip():
        lines.append(f"- **画面拆解**：{shot.action_desc.strip()}")
    if shot.audio_dialogue.strip():
        lines.append(f"- **同期声 / 台词**：{shot.audio_dialogue.strip()}")
    if shot.image_prompt.strip():
        lines.extend(["", "**【复刻首帧生图词】**", shot.image_prompt.strip()])
    if shot.video_prompt.strip():
        lines.extend(["", "**【复刻动态运镜词】**", shot.video_prompt.strip()])
    return "\n".join(lines)


def format_summary_card_markdown(
    source_title: str,
    duration_seconds: float,
    aspect_ratio: str,
    shot_count: int,
    summary: VideoBreakdownSummary,
) -> str:
    avg_dur = round(duration_seconds / max(1, shot_count), 1)
    lines = [
        f"## 🎬 分镜拉片总纲 · {source_title}",
        (
            f"- **原片规格**：总长 `{duration_seconds:.1f}s` · 画幅 `{aspect_ratio}` · "
            f"共 `{shot_count}` 镜（平均镜长 `{avg_dur}s`）"
        ),
    ]
    if summary.pacing.strip():
        lines.append(f"- **剪辑与叙事节奏**：{summary.pacing.strip()}")
    if summary.visual_style.strip():
        lines.append(f"- **视觉色调与光影配方**：{summary.visual_style.strip()}")
    if summary.audio_bgm.strip():
        lines.append(f"- **声音与配乐设计**：{summary.audio_bgm.strip()}")
    if summary.full_dialogue.strip():
        lines.extend(["", "### 旁白 / 台词提取", summary.full_dialogue.strip()])
    return "\n".join(lines)


def _transcode_video_to_ark_mp4_sync(ffmpeg_exe: str, src_path: Path, work_dir: Path) -> Path:
    out_mp4 = work_dir / "ark_breakdown_input.mp4"
    proc = run_ffmpeg_killable(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-i",
            str(src_path.resolve()),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "25",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            str(out_mp4.resolve()),
        ],
        cwd=str(work_dir),
        timeout=90.0,
    )
    if proc.returncode != 0 or not out_mp4.is_file() or out_mp4.stat().st_size == 0:
        err_tail = (proc.stderr or "").strip()[-240:]
        raise RuntimeError(f"FFmpeg 视频转码 MP4 失败：{err_tail}")
    return out_mp4


def _transcode_video_to_dashscope_compact_mp4_sync(
    ffmpeg_exe: str, src_path: Path, work_dir: Path
) -> Path:
    out_mp4 = work_dir / "ds_omni_breakdown_compact.mp4"
    proc = run_ffmpeg_killable(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-i",
            str(src_path.resolve()),
            "-vf",
            "scale='min(720,iw)':-2",
            "-r",
            "8",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "31",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "48k",
            "-movflags",
            "+faststart",
            str(out_mp4.resolve()),
        ],
        cwd=str(work_dir),
        timeout=90.0,
    )
    if proc.returncode != 0 or not out_mp4.is_file() or out_mp4.stat().st_size == 0:
        err_tail = (proc.stderr or "").strip()[-240:]
        raise RuntimeError(f"FFmpeg 视频轻量压缩 MP4 失败：{err_tail}")
    return out_mp4


async def _audited_breakdown_generate_text(
    prov: Any,
    req: TextGenerationRequest,
    *,
    canvas_id: str,
    engine_tag: str,
    params_meta: dict[str, Any],
    timeout_sec: float | None = None,
) -> Any:
    audit = await begin_audit(
        category="vlm",
        provider=getattr(prov, "provider_name", None),
        model_id=req.model_id,
        action="video_breakdown",
        input_summary=f"视频分镜拉片 ({engine_tag})",
        input_payload={
            "engine": engine_tag,
            "image_count": len(req.image_urls or ()),
            "video_count": len(req.video_urls or ()),
            "file_count": len(req.file_ids or ()),
        },
        params=params_meta,
        canvas_id=canvas_id,
    )
    try:
        with audit.bind():
            coro = prov.generate_text(req)
            res = (
                await asyncio.wait_for(coro, timeout=timeout_sec)
                if timeout_sec is not None
                else await coro
            )
    except BaseException as exc:
        st = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await audit.finish(status=st, error=exc)
        raise
    await audit.finish(
        status="success",
        usage=getattr(res, "usage", None),
        vendor_request_id=getattr(res, "vendor_request_id", None),
        output_summary=getattr(res, "text", None),
        output_payload={"engine": engine_tag, "text_length": len(getattr(res, "text", "") or "")},
    )
    return res


async def run_video_breakdown_pipeline_lockfree(
    *,
    canvas_id: str,
    raw_url: str,
    vout: dict[str, Any],
    fallback_ratio: str,
    src_video_path: Path,
    src_mime_type: str,
    src_video_bytes: bytes | None,
    payload: VideoBreakdownAnalyzeRequest,
    models: ModelRegistry,
    store: StorageProvider,
    work_dir: Path,
    uploaded_keys_out: list[str] | None = None,
    total_budget_sec: float = 82.0,
) -> dict[str, Any]:
    """Run lock-free FFmpeg physical cut scan + VLM semantic breakdown + keyframe uploads (NO DB session held)."""
    started_mono = time.monotonic()
    has_ark = bool(models.settings.volcengine_ark_api_key)
    has_dashscope = bool(getattr(models.settings, "dashscope_api_key", None))
    has_ds = bool(models.settings.deepseek_api_key)
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    engine_used: Literal[
        "seed_2_1_hybrid",
        "qwen_omni_hybrid",
        "deepseek_vision_hybrid",
        "ffmpeg_heuristic",
    ] = "ffmpeg_heuristic"
    summary_obj = VideoBreakdownSummary()
    finalized_shots_meta: list[dict[str, Any]] = []
    keyframe_binaries: list[tuple[bytes, bytes]] = []

    probed_dur, aspect_ratio, _has_audio, physical_cuts = await asyncio.to_thread(
        _probe_and_scan_cuts_sync,
        ffmpeg_exe,
        src_video_path,
        sensitivity=payload.sensitivity,
        fallback_ratio=fallback_ratio,
    )
    total_duration = round(
        max(0.25, probed_dur if probed_dur > 0.2 else float(vout.get("duration") or 5.0)),
        2,
    )

    # 1) Primary Path: Volcengine Ark Doubao Seed 2.1 Pro native video + audio stream understanding!
    rem_for_ark = total_budget_sec - (time.monotonic() - started_mono) - 10.0
    if has_ark and rem_for_ark >= 12.0:
        try:
            ark_timeout_budget = min(62.0, rem_for_ark)
            ark_deadline = time.monotonic() + ark_timeout_budget

            async def _run_ark_vlm() -> Any:
                vlm_prov, vlm_mid = models.resolve_vlm()
                if payload.sensitivity == "fine":
                    base_fps = (
                        4.0
                        if total_duration <= 12.0
                        else (3.0 if total_duration <= 20.0 else (2.0 if total_duration <= 45.0 else 1.5))
                    )
                elif payload.sensitivity == "coarse":
                    base_fps = 1.0 if total_duration <= 30.0 else (0.75 if total_duration <= 90.0 else 0.5)
                else:
                    base_fps = 2.0 if total_duration <= 25.0 else (1.5 if total_duration <= 55.0 else 1.0)
                max_fps_for_budget = 180.0 / max(1.0, total_duration)
                fps = round(max(0.2, min(5.0, min(base_fps, max_fps_for_budget))), 2)

                video_urls_arg: list[str] = []
                file_ids_arg: list[dict[str, Any]] = []

                clean_mime = (src_mime_type or "").split(";", 1)[0].strip().lower()
                src_ext = src_video_path.suffix.lower()
                url_ext = (
                    Path(raw_url.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
                    if raw_url
                    else ""
                )
                has_explicit_unsupported_container = (
                    src_ext in _ARK_VIDEO_UNSUPPORTED_EXTS
                    or url_ext in _ARK_VIDEO_UNSUPPORTED_EXTS
                    or (
                        clean_mime.startswith("video/")
                        and clean_mime not in _ARK_VIDEO_SUPPORTED_MIMES
                    )
                )
                if has_explicit_unsupported_container:
                    is_ark_supported_fmt = False
                else:
                    is_ark_supported_fmt = (
                        clean_mime in _ARK_VIDEO_SUPPORTED_MIMES
                        or src_ext in _ARK_VIDEO_SUPPORTED_EXTS
                        or url_ext in _ARK_VIDEO_SUPPORTED_EXTS
                    )
                file_size = src_video_path.stat().st_size

                is_protected_internal = bool(
                    _is_local_storage_backed(vout, raw_url, store)
                    or is_internal_storage_url(raw_url, storage=store)
                    or _extract_storage_object_key(vout, raw_url, store)
                )
                if (
                    is_ark_supported_fmt
                    and file_size <= ARK_VIDEO_PUBLIC_URL_MAX_BYTES
                    and raw_url.startswith(("http://", "https://"))
                    and not is_protected_internal
                    and await _is_safe_download_url(raw_url)
                ):
                    video_urls_arg = [raw_url]
                else:
                    eff_vid_path = src_video_path
                    eff_mime = clean_mime if clean_mime in _ARK_VIDEO_SUPPORTED_MIMES else "video/mp4"
                    eff_vbytes = src_video_bytes
                    if not is_ark_supported_fmt:
                        eff_vid_path = await asyncio.to_thread(
                            _transcode_video_to_ark_mp4_sync, ffmpeg_exe, src_video_path, work_dir
                        )
                        eff_mime = "video/mp4"
                        eff_vbytes = None
                    eff_size = eff_vid_path.stat().st_size
                    if eff_size <= ARK_VIDEO_INLINE_BASE64_MAX_BYTES:
                        raw_vbytes = (
                            eff_vbytes
                            if eff_vbytes is not None
                            else await asyncio.to_thread(eff_vid_path.read_bytes)
                        )
                        b64_v = base64.b64encode(raw_vbytes).decode("ascii")
                        video_urls_arg = [f"data:{eff_mime};base64,{b64_v}"]
                    elif hasattr(vlm_prov, "upload_media_file"):
                        fid = await vlm_prov.upload_media_file(  # type: ignore[attr-defined]
                            eff_vid_path,
                            video_model_id=vlm_mid,
                            video_fps=fps,
                        )
                        file_ids_arg = [{"type": "input_video", "file_id": fid}]

                if not (video_urls_arg or file_ids_arg):
                    return None
                prompt_txt = _build_director_breakdown_prompt(
                    total_duration=total_duration,
                    aspect_ratio=aspect_ratio,
                    max_shots=payload.max_shots,
                    physical_cuts=physical_cuts,
                    adaptation_hint=payload.adaptation_hint,
                    from_frames_only=False,
                )
                max_out_tokens = (
                    8192 if payload.max_shots >= 12 else (7168 if payload.max_shots >= 8 else 6144)
                )
                base_params: dict[str, Any] = {
                    "temperature": 0.2,
                    "max_output_tokens": max_out_tokens,
                    "stream": True,
                }
                schema_params: dict[str, Any] = {
                    **base_params,
                    "text": {
                        "format": {
                            "type": "json_schema",
                            "name": "video_breakdown_result",
                            "strict": True,
                            "schema": _VIDEO_BREAKDOWN_JSON_SCHEMA,
                        }
                    },
                }
                rem_ark = ark_deadline - time.monotonic()
                if rem_ark < 5.0:
                    raise TimeoutError("Remaining Ark video breakdown budget too low")
                try:
                    return await _audited_breakdown_generate_text(
                        vlm_prov,
                        TextGenerationRequest(
                            model_id=vlm_mid,
                            prompt=prompt_txt,
                            video_urls=video_urls_arg,
                            file_ids=file_ids_arg,
                            video_fps=fps if video_urls_arg else None,
                            thinking_enabled=False,
                            params=schema_params,
                        ),
                        canvas_id=canvas_id,
                        engine_tag="seed_2_1_hybrid",
                        params_meta={
                            "max_shots": payload.max_shots,
                            "sensitivity": payload.sensitivity,
                            "fps": fps,
                            "structured_schema": True,
                            "duration_sec": total_duration,
                        },
                        timeout_sec=rem_ark,
                    )
                except Exception as schema_exc:
                    if not _should_retry_without_json_schema(schema_exc):
                        raise
                    logger.warning(
                        "Ark VLM video breakdown json_schema call failed, retrying without json_schema: %s",
                        schema_exc,
                    )
                    rem_ark = ark_deadline - time.monotonic()
                    if rem_ark < 5.0:
                        raise TimeoutError(
                            "Remaining Ark video breakdown budget too low"
                        ) from schema_exc
                    return await _audited_breakdown_generate_text(
                        vlm_prov,
                        TextGenerationRequest(
                            model_id=vlm_mid,
                            prompt=prompt_txt,
                            video_urls=video_urls_arg,
                            file_ids=file_ids_arg,
                            video_fps=fps if video_urls_arg else None,
                            thinking_enabled=False,
                            params=base_params,
                        ),
                        canvas_id=canvas_id,
                        engine_tag="seed_2_1_hybrid_fallback",
                        params_meta={
                            "max_shots": payload.max_shots,
                            "sensitivity": payload.sensitivity,
                            "fps": fps,
                            "structured_schema": False,
                            "duration_sec": total_duration,
                        },
                        timeout_sec=rem_ark,
                    )

            vlm_res = await asyncio.wait_for(_run_ark_vlm(), timeout=ark_timeout_budget + 3.0)
            if vlm_res is not None:
                parsed = _parse_json_object_loose(vlm_res.text)
                if isinstance(parsed, dict) and isinstance(parsed.get("shots"), list):
                    snapped_shots = _normalize_and_snap_model_shots(
                        parsed["shots"],
                        total_duration=total_duration,
                        physical_cuts=physical_cuts,
                        max_shots=payload.max_shots,
                    )
                    if snapped_shots:
                        engine_used = "seed_2_1_hybrid"
                        raw_sum = parsed.get("summary")
                        if isinstance(raw_sum, dict):
                            summary_obj = VideoBreakdownSummary(
                                pacing=str(raw_sum.get("pacing") or "").strip()[:240],
                                visual_style=str(raw_sum.get("visual_style") or "").strip()[:300],
                                audio_bgm=str(raw_sum.get("audio_bgm") or "").strip()[:240],
                                full_dialogue=str(raw_sum.get("full_dialogue") or "").strip()[:1200],
                            )
                        finalized_shots_meta = snapped_shots
        except Exception as exc:
            logger.warning(
                "Ark VLM video breakdown failed (falling back to DashScope/DeepSeek/heuristic): %s",
                exc,
            )
            finalized_shots_meta = []

    # 1B) Secondary Native Stream Path: Bailian `dashscope:qwen3.8-omni-flash` video stream breakdown!
    rem_for_omni = total_budget_sec - (time.monotonic() - started_mono) - 10.0
    if not finalized_shots_meta and has_dashscope and rem_for_omni >= 12.0:
        try:
            omni_timeout_budget = min(56.0, rem_for_omni)
            omni_prov, omni_mid = models.resolve_llm("dashscope:qwen3.8-omni-flash")
            clean_mime_o = (src_mime_type or "").split(";", 1)[0].strip().lower()
            src_ext_o = src_video_path.suffix.lower()
            url_ext_o = (
                Path(raw_url.split("?", 1)[0].split("#", 1)[0]).suffix.lower() if raw_url else ""
            )
            is_omni_supported_fmt = (
                not (
                    src_ext_o in _ARK_VIDEO_UNSUPPORTED_EXTS
                    or url_ext_o in _ARK_VIDEO_UNSUPPORTED_EXTS
                    or (
                        clean_mime_o.startswith("video/")
                        and clean_mime_o not in _ARK_VIDEO_SUPPORTED_MIMES
                    )
                )
                and (
                    clean_mime_o in _ARK_VIDEO_SUPPORTED_MIMES
                    or src_ext_o in _ARK_VIDEO_SUPPORTED_EXTS
                    or url_ext_o in _ARK_VIDEO_SUPPORTED_EXTS
                )
            )
            file_size_o = src_video_path.stat().st_size
            is_protected_o = bool(
                _is_local_storage_backed(vout, raw_url, store)
                or is_internal_storage_url(raw_url, storage=store)
                or _extract_storage_object_key(vout, raw_url, store)
            )
            omni_video_urls: list[str] = []
            if (
                is_omni_supported_fmt
                and file_size_o <= ARK_VIDEO_PUBLIC_URL_MAX_BYTES
                and raw_url.startswith(("http://", "https://"))
                and not is_protected_o
                and await _is_safe_download_url(raw_url)
            ):
                omni_video_urls = [raw_url]
            else:
                eff_vpath_o = src_video_path
                eff_mime_o = (
                    clean_mime_o if clean_mime_o in _ARK_VIDEO_SUPPORTED_MIMES else "video/mp4"
                )
                eff_vbytes_o = src_video_bytes
                if (
                    not is_omni_supported_fmt
                    or eff_vpath_o.stat().st_size > DASHSCOPE_INLINE_RAW_MAX_BYTES
                ):
                    eff_vpath_o = await asyncio.to_thread(
                        _transcode_video_to_ark_mp4_sync, ffmpeg_exe, src_video_path, work_dir
                    )
                    eff_mime_o = "video/mp4"
                    eff_vbytes_o = None
                    if eff_vpath_o.stat().st_size > DASHSCOPE_INLINE_RAW_MAX_BYTES:
                        eff_vpath_o = await asyncio.to_thread(
                            _transcode_video_to_dashscope_compact_mp4_sync,
                            ffmpeg_exe,
                            src_video_path,
                            work_dir,
                        )
                if eff_vpath_o.stat().st_size <= DASHSCOPE_INLINE_RAW_MAX_BYTES:
                    raw_vb_o = (
                        eff_vbytes_o
                        if (
                            eff_vbytes_o is not None
                            and len(eff_vbytes_o) <= DASHSCOPE_INLINE_RAW_MAX_BYTES
                        )
                        else await asyncio.to_thread(eff_vpath_o.read_bytes)
                    )
                    b64_vo = base64.b64encode(raw_vb_o).decode("ascii")
                    omni_video_urls = [f"data:{eff_mime_o};base64,{b64_vo}"]

            if omni_video_urls:
                prompt_txt_o = _build_director_breakdown_prompt(
                    total_duration=total_duration,
                    aspect_ratio=aspect_ratio,
                    max_shots=payload.max_shots,
                    physical_cuts=physical_cuts,
                    adaptation_hint=payload.adaptation_hint,
                    from_frames_only=False,
                )
                max_tok_o = (
                    8192 if payload.max_shots >= 12 else (7168 if payload.max_shots >= 8 else 6144)
                )
                omni_res = await _audited_breakdown_generate_text(
                    omni_prov,
                    TextGenerationRequest(
                        model_id=omni_mid,
                        prompt=prompt_txt_o,
                        video_urls=omni_video_urls,
                        thinking_enabled=False,
                        params={"temperature": 0.2, "max_tokens": max_tok_o},
                    ),
                    canvas_id=canvas_id,
                    engine_tag="qwen_omni_hybrid",
                    params_meta={
                        "max_shots": payload.max_shots,
                        "sensitivity": payload.sensitivity,
                        "duration_sec": total_duration,
                    },
                    timeout_sec=omni_timeout_budget,
                )
                parsed_omni = _parse_json_object_loose(omni_res.text)
                if isinstance(parsed_omni, dict) and isinstance(parsed_omni.get("shots"), list):
                    snapped_omni = _normalize_and_snap_model_shots(
                        parsed_omni["shots"],
                        total_duration=total_duration,
                        physical_cuts=physical_cuts,
                        max_shots=payload.max_shots,
                    )
                    if snapped_omni:
                        engine_used = "qwen_omni_hybrid"
                        raw_sum_o = parsed_omni.get("summary")
                        if isinstance(raw_sum_o, dict):
                            summary_obj = VideoBreakdownSummary(
                                pacing=str(raw_sum_o.get("pacing") or "").strip()[:240],
                                visual_style=str(raw_sum_o.get("visual_style") or "").strip()[:300],
                                audio_bgm=str(raw_sum_o.get("audio_bgm") or "").strip()[:240],
                                full_dialogue=str(raw_sum_o.get("full_dialogue") or "").strip()[:1200],
                            )
                        finalized_shots_meta = snapped_omni
        except Exception as exc:
            logger.warning(
                "DashScope Qwen Omni video breakdown failed (falling back to keyframes/heuristic): %s",
                exc,
            )
            finalized_shots_meta = []

    # 2) Fallback Path: FFmpeg physical/beat intervals + clean keyframes (+ DeepSeek Flash Vision if budget allows)
    if not finalized_shots_meta:
        base_intervals = _build_heuristic_intervals(total_duration, physical_cuts, payload.max_shots)
        keyframe_binaries = await asyncio.to_thread(
            _extract_clean_shot_keyframes_sync,
            ffmpeg_exe,
            src_video_path,
            base_intervals,
            work_dir,
        )
        rem_for_ds = total_budget_sec - (time.monotonic() - started_mono) - 6.0
        if (has_ds or has_dashscope) and rem_for_ds >= 14.0:
            try:
                use_ds_flash = has_ds
                if use_ds_flash:
                    ds_prov, ds_mid = models.resolve_agent_llm("deepseek:deepseek-flash")
                    kf_req_params: dict[str, Any] = {
                        "thinking_effort": "none",
                        "max_output_tokens": 3600,
                    }
                    kf_engine_tag: Literal["deepseek_vision_hybrid", "qwen_omni_hybrid"] = (
                        "deepseek_vision_hybrid"
                    )
                else:
                    ds_prov, ds_mid = models.resolve_llm("dashscope:qwen3.8-omni-flash")
                    kf_req_params = {"temperature": 0.2, "max_tokens": 3600}
                    kf_engine_tag = "qwen_omni_hybrid"
                inline_uris = [
                    f"data:image/jpeg;base64,{base64.b64encode(tb).decode('ascii')}"
                    for _, tb in keyframe_binaries[:16]
                ]
                shot_windows_desc = "\n".join(
                    f"- 镜头 {i + 1}: {st:.2f}s ~ {ed:.2f}s (时长 {ed - st:.1f}s)"
                    for i, (st, ed, _) in enumerate(base_intervals)
                )
                ds_prompt = (
                    _build_director_breakdown_prompt(
                        total_duration=total_duration,
                        aspect_ratio=aspect_ratio,
                        max_shots=len(base_intervals),
                        physical_cuts=physical_cuts,
                        adaptation_hint=payload.adaptation_hint,
                        from_frames_only=True,
                    )
                    + f"\n已锁定的分镜时间区间如下（请按完全一致的镜头数量与顺序输出）：\n{shot_windows_desc}"
                )
                ds_res = await _audited_breakdown_generate_text(
                    ds_prov,
                    TextGenerationRequest(
                        model_id=ds_mid,
                        prompt=ds_prompt,
                        image_urls=inline_uris,
                        thinking_enabled=False,
                        params=kf_req_params,
                    ),
                    canvas_id=canvas_id,
                    engine_tag=kf_engine_tag,
                    params_meta={
                        "max_shots": len(base_intervals),
                        "sensitivity": payload.sensitivity,
                        "keyframe_count": len(inline_uris),
                        "duration_sec": total_duration,
                    },
                    timeout_sec=min(42.0, rem_for_ds),
                )
                parsed_ds = _parse_json_object_loose(ds_res.text)
                ds_shots = list(parsed_ds.get("shots") or []) if isinstance(parsed_ds, dict) else []
                if isinstance(parsed_ds, dict) and ds_shots:
                    engine_used = kf_engine_tag
                    raw_sum = parsed_ds.get("summary")
                    if isinstance(raw_sum, dict):
                        summary_obj = VideoBreakdownSummary(
                            pacing=str(raw_sum.get("pacing") or "").strip()[:240],
                            visual_style=str(raw_sum.get("visual_style") or "").strip()[:300],
                            audio_bgm=str(raw_sum.get("audio_bgm") or "").strip()[:240],
                            full_dialogue=str(raw_sum.get("full_dialogue") or "").strip()[:1200],
                        )
                    for idx, (st, ed, ctype) in enumerate(base_intervals):
                        fallback_row = {
                            "title": f"分镜 {idx + 1:02d}",
                            "shot_scale": "中景",
                            "camera_angle": "平视",
                            "camera_movement": "平稳运镜",
                            "action_desc": f"原片 {_format_mmss(st)} - {_format_mmss(ed)} 镜头画面",
                            "image_prompt": f"电影级画质，延续参考首帧构图与光影色调，{aspect_ratio} 画幅",
                            "video_prompt": "承接首帧构图，主体动作自然流畅，电影感平稳推进运镜",
                        }
                        m_item = (
                            ds_shots[idx]
                            if idx < len(ds_shots) and isinstance(ds_shots[idx], dict)
                            else {}
                        )
                        finalized_shots_meta.append(
                            {
                                **fallback_row,
                                **{k: v for k, v in m_item.items() if v not in (None, "")},
                                "start_sec": st,
                                "end_sec": ed,
                                "cut_type": ctype,
                            }
                        )
            except Exception:
                finalized_shots_meta = []

        if not finalized_shots_meta:
            for idx, (st, ed, ctype) in enumerate(base_intervals):
                finalized_shots_meta.append(
                    {
                        "title": f"分镜 {idx + 1:02d}",
                        "start_sec": st,
                        "end_sec": ed,
                        "cut_type": ctype,
                        "shot_scale": "中景",
                        "camera_angle": "平视",
                        "camera_movement": "平稳运镜",
                        "action_desc": f"原片 {_format_mmss(st)} - {_format_mmss(ed)} 镜头画面",
                        "image_prompt": f"电影级画质，延续参考首帧构图与光影色调，{aspect_ratio} 画幅",
                        "video_prompt": "承接首帧构图，主体动作自然流畅，电影感平稳推进运镜",
                    }
                )
    else:
        timings_for_extract: list[tuple[float, float, Literal["hard", "soft"]]] = [
            (
                float(s["start_sec"]),
                float(s["end_sec"]),
                "soft" if str(s.get("cut_type") or "").lower() == "soft" else "hard",
            )
            for s in finalized_shots_meta
        ]
        keyframe_binaries = await asyncio.to_thread(
            _extract_clean_shot_keyframes_sync,
            ffmpeg_exe,
            src_video_path,
            timings_for_extract,
            work_dir,
        )

    staged_shots: list[dict[str, Any]] = []
    for idx, (s_meta, (full_jpg, thumb_jpg)) in enumerate(
        zip(finalized_shots_meta, keyframe_binaries, strict=False),
        start=1,
    ):
        st_sec = round(float(s_meta.get("start_sec", 0.0)), 2)
        ed_sec = round(float(s_meta.get("end_sec", st_sec + 2.0)), 2)
        dur_sec = round(max(0.3, ed_sec - st_sec), 2)
        raw_title = str(s_meta.get("title") or f"镜头 {idx:02d}").strip()[:48] or f"镜头 {idx:02d}"
        cut_t: Literal["hard", "soft"] = (
            "soft" if str(s_meta.get("cut_type") or "").lower() == "soft" else "hard"
        )

        img_key = store.build_object_key(
            category=f"canvas/{canvas_id}/video_breakdown",
            filename=f"shot_{idx:02d}_first_frame.jpg",
            content_type="image/jpeg",
        )
        stored_img = await store.put_bytes(full_jpg, object_key=img_key, content_type="image/jpeg")
        if uploaded_keys_out is not None:
            uploaded_keys_out.append(stored_img.object_key)

        thumb_key = store.build_object_key(
            category=f"canvas/{canvas_id}/video_breakdown/thumbs",
            filename=f"shot_{idx:02d}_thumb.jpg",
            content_type="image/jpeg",
        )
        stored_thumb = await store.put_bytes(
            thumb_jpg, object_key=thumb_key, content_type="image/jpeg"
        )
        if uploaded_keys_out is not None:
            uploaded_keys_out.append(stored_thumb.object_key)

        act_desc = str(s_meta.get("action_desc") or "").strip()[:320]
        img_p = str(s_meta.get("image_prompt") or act_desc or raw_title).strip()[:800]
        vid_p = str(s_meta.get("video_prompt") or act_desc or raw_title).strip()[:800]

        staged_shots.append(
            {
                "index": idx,
                "title": raw_title,
                "start_sec": st_sec,
                "end_sec": ed_sec,
                "duration_sec": dur_sec,
                "cut_type": cut_t,
                "stored_img": stored_img,
                "stored_thumb": stored_thumb,
                "shot_scale": str(s_meta.get("shot_scale") or "中景").strip()[:32] or "中景",
                "camera_angle": str(s_meta.get("camera_angle") or "平视").strip()[:32] or "平视",
                "camera_movement": str(s_meta.get("camera_movement") or "固定机位").strip()[:40]
                or "固定机位",
                "action_desc": act_desc,
                "audio_dialogue": str(s_meta.get("audio_dialogue") or "").strip()[:320],
                "image_prompt": img_p,
                "video_prompt": vid_p,
            }
        )

    return {
        "total_duration": total_duration,
        "aspect_ratio": aspect_ratio,
        "engine": engine_used,
        "summary": summary_obj,
        "staged_shots": staged_shots,
    }


async def analyze_node_video_breakdown(
    db: AsyncSession,
    *,
    node: CanvasNode,
    requester_user_id: str,
    payload: VideoBreakdownAnalyzeRequest,
    storage: StorageProvider | None = None,
    models_override: ModelRegistry | None = None,
) -> VideoBreakdownAnalyzeResponse:
    """Run hybrid AI + FFmpeg shot breakdown on `node` and persist extracted clean first-frame assets."""
    if is_group_node(node) or node.node_type != "video":
        raise HTTPException(status_code=400, detail="仅视频节点支持分镜拉片拆解")

    vout = dict(node.output or {})
    raw_url = str(vout.get("url") or "").strip()
    if not raw_url or is_svg_video_output(vout):
        raise HTTPException(
            status_code=400,
            detail="该视频节点尚未生成或上传真实视频文件（MP4/MOV/WEBM），请先准备视频后再执行分镜拉片",
        )

    store = storage or get_storage_provider()
    models = models_override or await resolve_user_registry(db, requester_user_id)
    has_ark = bool(models.settings.volcengine_ark_api_key)
    has_dashscope = bool(getattr(models.settings, "dashscope_api_key", None))
    has_ds = bool(models.settings.deepseek_api_key)
    if not has_ark and not has_dashscope and not has_ds:
        raise HTTPException(
            status_code=400,
            detail="请先在「个人设置 → 模型服务」配置火山方舟（推荐，支持原生视频拉片）、阿里云百炼或 DeepSeek API Key",
        )

    node_id = node.id
    canvas_id = node.canvas_id
    source_title = (node.title or "参考视频").strip()
    fallback_ratio = str(
        vout.get("ratio") or ((node.config or {}).get("params") or {}).get("ratio") or "16:9"
    )

    preauth_keys: set[str] = set()
    if not raw_url.startswith("data:"):
        for cand_out in ({}, vout):
            obj_key = _extract_storage_object_key(cand_out, raw_url, store)
            norm_key = normalize_storage_object_key(obj_key) if obj_key else None
            if (
                norm_key
                and norm_key not in preauth_keys
                and await _is_local_object_key_authorized(
                    norm_key,
                    node=node,
                    db=db,
                    requester_user_id=requester_user_id,
                )
            ):
                preauth_keys.add(norm_key)

    # Release idle read-only DB transaction BEFORE media download, FFmpeg subprocess & cloud VLM calls!
    await release_readonly_tx(db)

    loaded = await load_node_media(
        node,
        store,
        target_url=raw_url,
        max_inline_bytes=VIDEO_CLIP_MAX_BYTES,
        db=None,
        requester_user_id=requester_user_id,
        preauthorized_keys=preauth_keys,
    )
    if loaded is None or (not loaded.data and loaded.local_path is None):
        raise HTTPException(status_code=400, detail="无法读取视频文件内容（文件不存在或超过 150MB 上限）")

    uploaded_keys: list[str] = []
    cancel_token = SubprocessCancelToken()
    ctx_tok = activate_subprocess_cancel_token(cancel_token)
    try:
        with tempfile.TemporaryDirectory(prefix="lumen_vbreakdown_") as tmp_dir_str:
            try:
                work_dir = Path(tmp_dir_str)
                loaded_mime_clean = (loaded.mime_type or "").split(";", 1)[0].strip().lower()
                raw_url_ext = (
                    Path(raw_url.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
                    if raw_url
                    else ""
                )
                guessed_ext = (
                    (mimetypes.guess_extension(loaded_mime_clean) or "")
                    if loaded_mime_clean and loaded_mime_clean != "application/octet-stream"
                    else ""
                )
                ext = guessed_ext or raw_url_ext or ".bin"
                if not ext.startswith(".") or len(ext) > 10:
                    ext = ".bin"

                if loaded.local_path is not None and loaded.local_path.is_file():
                    src_video_path = loaded.local_path
                else:
                    src_video_path = work_dir / f"source{ext}"
                    assert loaded.data is not None
                    await asyncio.to_thread(src_video_path.write_bytes, loaded.data)

                with audit_scope(
                    user_id=requester_user_id,
                    canvas_id=canvas_id,
                    node_id=node_id,
                ):
                    try:
                        res = await run_video_breakdown_pipeline_lockfree(
                            canvas_id=canvas_id,
                            raw_url=raw_url,
                            vout=vout,
                            fallback_ratio=fallback_ratio,
                            src_video_path=src_video_path,
                            src_mime_type=loaded.mime_type or "",
                            src_video_bytes=loaded.data,
                            payload=payload,
                            models=models,
                            store=store,
                            work_dir=work_dir,
                            uploaded_keys_out=uploaded_keys,
                            total_budget_sec=105.0,
                        )
                    except subprocess.TimeoutExpired as exc:
                        raise HTTPException(
                            status_code=504,
                            detail="视频拉片 FFmpeg 扫描或抽帧超时，请缩短视频长度后重试",
                        ) from exc
                    except RuntimeError as exc:
                        raise HTTPException(
                            status_code=400,
                            detail=f"视频拉片处理失败：{exc}",
                        ) from exc
            finally:
                await asyncio.to_thread(
                    cancel_token.cancel_and_kill_all,
                    3.0 if cancel_token.has_active_procs() else 0.2,
                )
    except BaseException:
        await cleanup_orphan_storage_keys(store, uploaded_keys)
        raise
    finally:
        reset_subprocess_cancel_token(ctx_tok)

    # Do NOT persist `Asset` rows during preview (`analyze`) — Asset rows are created only on `apply`
    # so discarded previews never clutter Generation History or Agent `search_workspace`!
    shot_items: list[VideoBreakdownShotItem] = []
    for st_item in res["staged_shots"]:
        stored_img = st_item["stored_img"]
        stored_thumb = st_item["stored_thumb"]
        idx = int(st_item["index"])
        raw_title = str(st_item["title"])
        st_sec = float(st_item["start_sec"])

        shot_items.append(
            VideoBreakdownShotItem(
                index=idx,
                title=raw_title,
                start_sec=st_sec,
                end_sec=float(st_item["end_sec"]),
                duration_sec=float(st_item["duration_sec"]),
                cut_type=st_item["cut_type"],
                first_frame_url=stored_img.public_url,
                thumbnail_url=stored_thumb.public_url,
                first_frame_object_key=stored_img.object_key,
                thumbnail_object_key=stored_thumb.object_key,
                first_frame_asset_id=None,
                shot_scale=st_item["shot_scale"],
                camera_angle=st_item["camera_angle"],
                camera_movement=st_item["camera_movement"],
                action_desc=st_item["action_desc"],
                audio_dialogue=st_item["audio_dialogue"],
                image_prompt=st_item["image_prompt"],
                video_prompt=st_item["video_prompt"],
            )
        )

    return VideoBreakdownAnalyzeResponse(
        source_node_id=node_id,
        source_title=source_title,
        duration_seconds=res["total_duration"],
        aspect_ratio=res["aspect_ratio"],
        engine=res["engine"],
        summary=res["summary"],
        shots=shot_items,
    )


def _find_clean_group_origin(
    anchor_node: CanvasNode,
    existing_nodes: list[CanvasNode],
    group_w: float,
    group_h: float,
) -> tuple[float, float]:
    """Place the new storyboard breakdown group cleanly to the right of `anchor_node` (outside any parent group)."""
    parent_grp = next(
        (
            g
            for g in existing_nodes
            if is_group_node(g)
            and anchor_node.id in list((g.config or {}).get("member_node_ids") or [])
        ),
        None,
    )
    eff_anchor = parent_grp if parent_grp is not None else anchor_node
    anchor_w = float(eff_anchor.width or (560.0 if is_group_node(eff_anchor) else 336.0))
    cand_x = round(float(eff_anchor.position_x) + anchor_w + 96.0, 1)
    cand_y = round(float(eff_anchor.position_y) - (0.0 if parent_grp is not None else 24.0), 1)
    return _find_non_overlapping_pos(
        cand_x,
        cand_y,
        existing_nodes,
        w=group_w,
        h=group_h,
        prefer_axis="column",
    )


def _normalize_canvas_breakdown_key(raw_key: str | None, canvas_id: str) -> str | None:
    """Strictly verify `raw_key` belongs to `canvas/{canvas_id}/video_breakdown/` without traversal."""
    if not raw_key or not str(raw_key).strip():
        return None
    canonical = normalize_storage_object_key(str(raw_key).strip())
    if canonical is None:
        raise HTTPException(status_code=400, detail="非法的媒体存储路径")
    expected_prefix = f"canvas/{canvas_id}/video_breakdown/"
    if not canonical.startswith(expected_prefix):
        raise HTTPException(status_code=403, detail="无权绑定跨画布或非拉片生成的本地存储对象")
    return canonical


async def _probe_case2_shot_frame(norm_key: str, store: StorageProvider) -> int:
    """Verify staged breakdown frame existence & size in storage without holding any DB write tx."""
    local_root: Path | None = getattr(store, "root", None)
    file_sz = 0
    if local_root is not None:
        try:
            resolved_p = resolve_safe_local_path(local_root, norm_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="拒绝越界存储路径访问") from exc
        if not resolved_p.is_file():
            raise HTTPException(status_code=400, detail="首帧图像文件不存在或已过期，请重新拉片")
        return resolved_p.stat().st_size

    head = await store.head_object(norm_key)
    exists = head is not None
    if head is not None:
        file_sz = max(0, int(head.size or 0))
    elif type(store).head_object is StorageProvider.head_object:
        try:
            raw = await store.get_bytes(norm_key, max_bytes=VIDEO_CLIP_MAX_BYTES)
        except StorageObjectTooLargeError as exc:
            exists = True
            file_sz = max(0, int(exc.actual_size or 0))
        else:
            if raw is not None:
                exists = True
                file_sz = len(raw)
    if not exists:
        legacy_root = getattr(store, "_legacy_local_root", None)
        legacy_ok = False
        if isinstance(legacy_root, Path) and legacy_root.is_dir():
            try:
                legacy_p = resolve_safe_local_path(legacy_root, norm_key)
                if legacy_p.is_file():
                    file_sz = legacy_p.stat().st_size
                    legacy_ok = True
            except ValueError:
                pass
        if not legacy_ok:
            raise HTTPException(
                status_code=400,
                detail="首帧图像文件不存在或已过期，请重新拉片",
            )
    return file_sz


async def _validate_case3_shot_frame_urls(
    shot: VideoBreakdownShotApplyItem, store: StorageProvider
) -> tuple[str, str]:
    """Validate pure external HTTP/HTTPS shot frame URLs (blocking internal TOS/S3/OSS & unsafe IPs)."""
    raw_u = str(shot.first_frame_url or "").strip()
    if (
        not raw_u.startswith(("http://", "https://"))
        or is_internal_storage_url(raw_u, storage=store)
        or bool(_extract_storage_object_key({}, raw_u, store))
        or not await _is_safe_download_url(raw_u)
    ):
        raise HTTPException(status_code=400, detail="首帧图像地址不合法或受安全策略限制")

    raw_th = str(shot.thumbnail_url or "").strip()
    if raw_th and raw_th != raw_u:
        if (
            not raw_th.startswith(("http://", "https://"))
            or is_internal_storage_url(raw_th, storage=store)
            or bool(_extract_storage_object_key({}, raw_th, store))
            or not await _is_safe_download_url(raw_th)
        ):
            raw_th = raw_u
    else:
        raw_th = raw_u
    return raw_u, raw_th


async def _authorize_and_resolve_shot_frame(
    db: AsyncSession,
    *,
    canvas: Canvas | None,
    canvas_id: str,
    requester_user_id: str,
    accessible_team_ids: set[str] | None,
    shot: VideoBreakdownShotApplyItem,
    ff_node_id: str,
    tag_num: str,
    time_label: str,
    store: StorageProvider,
    prevalidated_case2_sizes: dict[str, int] | None = None,
    prevalidated_case3: tuple[str, str] | None = None,
) -> tuple[str, str, str | None, str | None]:
    """Server-side authorize & canonicalize `(url, thumb_url, object_key, asset_id)` for an applied shot."""
    # Case 1: Existing `Asset` ID supplied (e.g. from Stage C batch_executor or authorized asset)
    if shot.first_frame_asset_id and str(shot.first_frame_asset_id).strip():
        ast_id = str(shot.first_frame_asset_id).strip()
        ast = await db.get(Asset, ast_id)
        if ast is None or ast.media_type != "image":
            raise HTTPException(status_code=403, detail="关联的首帧资产不存在或类型非法")
        authorized = ast.canvas_id == canvas_id
        if not authorized and canvas is not None:
            ast_canvas = await db.get(Canvas, ast.canvas_id) if ast.canvas_id else None
            auth_cids: set[str] = set()
            if (
                ast_canvas is not None
                and requester_user_id
                and await has_canvas_access(db, ast_canvas, requester_user_id)
            ):
                auth_cids.add(ast_canvas.id)
            authorized = _is_asset_authorized(
                ast,
                canvas=canvas,
                requester_user_id=requester_user_id or None,
                asset_canvas=ast_canvas,
                authorized_canvas_ids=auth_cids,
                accessible_team_ids=accessible_team_ids,
            )
        if not authorized or not str(ast.public_url or "").strip():
            raise HTTPException(status_code=403, detail="无权引用该首帧资产")
        pub_u = str(ast.public_url).strip()
        th_u = str(ast.thumbnail_url or pub_u).strip()
        obj_k = str(ast.object_key or "").strip() or None
        return pub_u, th_u, obj_k, ast.id

    # Case 2: Breakdown-staged `first_frame_object_key` under `canvas/{canvas_id}/video_breakdown/`
    norm_key = _normalize_canvas_breakdown_key(shot.first_frame_object_key, canvas_id)
    if norm_key is not None:
        if prevalidated_case2_sizes is not None and norm_key in prevalidated_case2_sizes:
            file_sz = prevalidated_case2_sizes[norm_key]
        else:
            file_sz = await _probe_case2_shot_frame(norm_key, store)

        pub_u = store.get_public_url(norm_key)
        norm_th_key = _normalize_canvas_breakdown_key(shot.thumbnail_object_key, canvas_id)
        th_u = store.get_public_url(norm_th_key) if norm_th_key else pub_u

        new_ast = Asset(
            canvas_id=canvas_id,
            media_type="image",
            storage_provider=getattr(store, "name", "local"),
            object_key=norm_key,
            public_url=pub_u,
            thumbnail_url=th_u,
            mime_type="image/jpeg",
            file_size=file_sz,
            meta={
                "user_id": requester_user_id,
                "source_node_id": ff_node_id,
                "title": f"{tag_num} · {shot.title} (原片首帧)",
                "prompt": f"拉片抽帧: {tag_num} [{time_label}]",
                "saved": False,
            },
        )
        db.add(new_ast)
        await db.flush()
        return pub_u, th_u, norm_key, new_ast.id

    # Case 3: Pure external HTTPS/HTTP URL (must NOT point to internal storage, private IP, or non-HTTP scheme!)
    if prevalidated_case3 is not None:
        raw_u, raw_th = prevalidated_case3
    else:
        raw_u, raw_th = await _validate_case3_shot_frame_urls(shot, store)
    return raw_u, raw_th, None, None


async def apply_video_breakdown_to_canvas(
    db: AsyncSession,
    *,
    node: CanvasNode,
    requester_user_id: str,
    payload: VideoBreakdownApplyRequest,
    storage: StorageProvider | None = None,
    publish_sse: bool = True,
    commit: bool = True,
    existing_nodes_override: list[CanvasNode] | None = None,
    return_orm: bool = False,
) -> dict[str, Any]:
    """Atomically materialize the shot breakdown storyboard group & optional replication pipeline on canvas."""
    if is_group_node(node) or node.node_type != "video":
        raise HTTPException(status_code=400, detail="仅视频节点支持铺入分镜拉片")

    canvas_id = node.canvas_id
    source_title = (node.title or "参考视频").strip()
    store = storage or get_storage_provider()
    now_iso = datetime.now(UTC).isoformat()

    user_row = await db.get(User, requester_user_id) if requester_user_id else None
    prefs = dict(user_row.preferences or {}) if user_row is not None else {}
    media_tier = str(prefs.get("media_tier") or prefs.get("media_quality_tier") or "auto")
    batch_cnt = len(payload.shots)

    vb_ark_ok: bool | None = None
    vb_ds_ws_ok: bool | None = None
    vb_ds_key_ok = False
    vb_mm_ok = False
    vb_kl_ok = False
    vb_deepseek_ok: bool | None = None
    if requester_user_id:
        try:
            models_vb = await resolve_user_registry(db, requester_user_id)
            m_set_vb = getattr(models_vb, "settings", None)
            if m_set_vb is not None:
                vb_ark_ok = bool(getattr(m_set_vb, "volcengine_ark_api_key", ""))
                vb_ds_key_ok = bool(getattr(m_set_vb, "dashscope_api_key", ""))
                vb_ds_ws_ok = bool(vb_ds_key_ok and getattr(m_set_vb, "dashscope_base_url", ""))
                vb_mm_ok = bool(getattr(m_set_vb, "minimax_api_key", ""))
                vb_kl_ok = bool(
                    getattr(m_set_vb, "kling_api_key", "")
                    or (
                        getattr(m_set_vb, "kling_access_key", "")
                        and getattr(m_set_vb, "kling_secret_key", "")
                    )
                )
                vb_deepseek_ok = bool(getattr(m_set_vb, "deepseek_api_key", ""))
        except Exception as exc:
            logger.warning(
                "Failed to resolve user registry in apply_video_breakdown_to_canvas: %s", exc
            )

    vendor_route_kw: dict[str, Any] = {
        "ark_enabled": vb_ark_ok,
        "dashscope_enabled": vb_ds_ws_ok,
        "dashscope_audio_enabled": vb_ds_key_ok if vb_ark_ok is not None else None,
        "dashscope_key_enabled": vb_ds_key_ok,
        "minimax_enabled": vb_mm_ok,
        "kling_enabled": vb_kl_ok,
        "deepseek_enabled": vb_deepseek_ok,
    }
    default_img_model = resolve_smart_default_node_model(
        "image",
        media_tier=media_tier,
        batch_modality_count=batch_cnt,
        upstream_image_ref_count=1 if payload.connect_original_frame_to_replica else 0,
        **vendor_route_kw,
    )
    default_vid_model = resolve_smart_default_node_model(
        "video",
        media_tier=media_tier,
        batch_modality_count=batch_cnt,
        upstream_image_ref_count=1,
        **vendor_route_kw,
    )
    default_txt_model = resolve_smart_default_node_model(
        "text",
        media_tier=media_tier,
        **vendor_route_kw,
    )
    summary_txt_model = (
        "volcengine:doubao-seed-2-1-pro-260915"
        if vb_ark_ok is not False
        else ("dashscope:qwen3.8-omni-flash" if vb_ds_key_ok else default_txt_model)
    )

    ratio = _match_canonical_ratio(0, 0, fallback=payload.aspect_ratio)
    img_wh, vid_wh = _card_dims_for_ratio(ratio)
    script_w, script_h = 288.0, 272.0
    col_gap = 68.0
    row_gap = 48.0

    # Optional: slice per-shot MP4 sub-clips via FFmpeg before opening write transaction
    sliced_clips: list[tuple[str, str, str, int, float]] = []
    clip_uploaded_keys: list[str] = []
    db_persisted = False
    try:
        if payload.extract_shot_clips:
            vout = dict(node.output or {})
            raw_url = str(vout.get("url") or "").strip()
            if raw_url and not is_svg_video_output(vout):
                preauth_keys: set[str] = set()
                if not raw_url.startswith("data:"):
                    obj_key = _extract_storage_object_key({}, raw_url, store)
                    norm_key = normalize_storage_object_key(obj_key) if obj_key else None
                    if norm_key and await _is_local_object_key_authorized(
                        norm_key,
                        node=node,
                        db=db,
                        requester_user_id=requester_user_id,
                    ):
                        preauth_keys.add(norm_key)
                if commit:
                    await release_readonly_tx(db)
                loaded = await load_node_media(
                    node,
                    store,
                    target_url=raw_url,
                    max_inline_bytes=VIDEO_CLIP_MAX_BYTES,
                    db=None,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=preauth_keys,
                )
                if loaded is not None and (loaded.data or loaded.local_path):
                    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                    clip_cancel_token = SubprocessCancelToken()
                    clip_ctx_tok = activate_subprocess_cancel_token(clip_cancel_token)
                    try:
                        with tempfile.TemporaryDirectory(prefix="lumen_vb_clips_") as tmp_c:
                            try:
                                c_dir = Path(tmp_c)
                                src_p = (
                                    loaded.local_path
                                    if (loaded.local_path is not None and loaded.local_path.is_file())
                                    else (c_dir / "src.mp4")
                                )
                                if not src_p.is_file() and loaded.data:
                                    await asyncio.to_thread(src_p.write_bytes, loaded.data)
                                has_aud_c, probed_dur_c = await asyncio.to_thread(
                                    probe_video_stream_sync, ffmpeg_exe, src_p
                                )
                                max_dur_c = probed_dur_c if probed_dur_c > 0.2 else 600.0
                                clip_specs = [
                                    (
                                        max(0.0, min(s.start_sec, max_dur_c - 0.15)),
                                        max(
                                            min(s.start_sec, max_dur_c - 0.15) + 0.15,
                                            min(s.end_sec, max_dur_c),
                                        ),
                                        f"镜{s.index:02d} · 原片片段",
                                    )
                                    for s in payload.shots
                                ]
                                raw_clips = await asyncio.to_thread(
                                    _run_video_clips_pipeline_sync,
                                    ffmpeg_exe=ffmpeg_exe,
                                    src_video_path=src_p,
                                    has_audio=has_aud_c,
                                    clip_specs=clip_specs,
                                    raw_subtitle_text="",
                                    work_dir=c_dir,
                                )
                                for c_idx, (_ctitle, mp4_b, _th_b, c_dur) in enumerate(raw_clips, start=1):
                                    ck = store.build_object_key(
                                        category=f"canvas/{canvas_id}/video_breakdown/clips",
                                        filename=f"shot_{c_idx:02d}_clip.mp4",
                                        content_type="video/mp4",
                                    )
                                    st_mp4 = await store.put_bytes(
                                        mp4_b, object_key=ck, content_type="video/mp4"
                                    )
                                    clip_uploaded_keys.append(st_mp4.object_key)
                                    sliced_clips.append(
                                        (
                                            st_mp4.public_url,
                                            st_mp4.object_key,
                                            st_mp4.provider,
                                            st_mp4.size,
                                            c_dur,
                                        )
                                    )
                            finally:
                                if clip_cancel_token.has_active_procs():
                                    await asyncio.to_thread(
                                        clip_cancel_token.cancel_and_kill_all, 3.0
                                    )
                                else:
                                    clip_cancel_token.cancel_and_kill_all(0.2)
                    except subprocess.TimeoutExpired as exc:
                        raise HTTPException(
                            status_code=504, detail="切分原片视频片段超时，请关闭切片开关后重试"
                        ) from exc
                    except RuntimeError as exc:
                        raise HTTPException(
                            status_code=400, detail=f"切分原片视频片段失败：{exc}"
                        ) from exc
                    finally:
                        reset_subprocess_cancel_token(clip_ctx_tok)

        # Pre-validate Case-2 storage `head_object` & Case-3 external URL SSRF checks BEFORE
        # opening any DB read/write transaction so no PG write tx is held across external I/O.
        if commit:
            await release_readonly_tx(db)
        prevalidated_case2_sizes: dict[str, int] = {}
        prevalidated_case3_map: dict[int, tuple[str, str]] = {}
        for pre_idx, pre_shot in enumerate(payload.shots):
            if pre_shot.first_frame_asset_id and str(pre_shot.first_frame_asset_id).strip():
                continue
            pre_norm_key = _normalize_canvas_breakdown_key(
                pre_shot.first_frame_object_key, canvas_id
            )
            if pre_norm_key is not None:
                if pre_norm_key not in prevalidated_case2_sizes:
                    prevalidated_case2_sizes[pre_norm_key] = await _probe_case2_shot_frame(
                        pre_norm_key, store
                    )
            else:
                prevalidated_case3_map[pre_idx] = await _validate_case3_shot_frame_urls(
                    pre_shot, store
                )

        # Re-fetch live nodes in fresh transaction to compute clean non-overlapping placement
        existing_nodes = (
            list(existing_nodes_override)
            if existing_nodes_override is not None
            else list(
                (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == canvas_id))).all()
            )
        )
        live_anchor = next((n for n in existing_nodes if n.id == node.id), node)

        # Compute column X offsets inside the group
        pad_x, pad_top, pad_bottom = 28.0, 52.0, 28.0
        col_widths: list[float] = [img_wh[0]]
        if sliced_clips:
            col_widths.append(vid_wh[0])
        col_widths.append(script_w)
        if payload.include_replication_skeleton:
            col_widths.extend([img_wh[0], vid_wh[0]])

        total_inner_w = sum(col_widths) + col_gap * max(0, len(col_widths) - 1)
        summary_w, summary_h = max(540.0, min(total_inner_w, 720.0)), 224.0
        row_h = max(img_wh[1], vid_wh[1], script_h)
        has_sum = bool(payload.include_summary_card and payload.summary is not None)
        header_block_h = (summary_h + row_gap) if has_sum else 0.0

        group_w = round(max(total_inner_w, summary_w if has_sum else 0.0) + pad_x * 2, 1)
        group_h = round(
            pad_top
            + header_block_h
            + len(payload.shots) * row_h
            + max(0, len(payload.shots) - 1) * row_gap
            + pad_bottom,
            1,
        )
        gx, gy = _find_clean_group_origin(live_anchor, existing_nodes, group_w, group_h)

        canvas_row = await db.get(Canvas, canvas_id)
        accessible_tids = (
            await get_user_accessible_team_ids(db, requester_user_id)
            if requester_user_id
            else None
        )
        exec_mode = "agent" if return_orm else "manual"

        def _agent_badge_fields(mod: str) -> dict[str, Any]:
            if not return_orm:
                return {}
            b = MODALITY_BADGES.get(mod, MODALITY_BADGES["text"])
            return {
                "agent_name": b["name"],
                "agent_color": b["color"],
                "agent_role": b["role_label"],
            }

        created_nodes: list[CanvasNode] = []
        created_edges: list[CanvasEdge] = []
        member_ids: list[str] = []

        # 1. Optional Top Summary Card
        if has_sum and payload.summary is not None:
            sum_id = generate_id("nod")
            sum_md = format_summary_card_markdown(
                source_title=source_title,
                duration_seconds=sum(max(0.3, s.end_sec - s.start_sec) for s in payload.shots),
                aspect_ratio=ratio,
                shot_count=len(payload.shots),
                summary=payload.summary,
            )
            sum_ver = {
                "version": 1,
                "text": sum_md,
                "prompt": f"拉片总纲: {source_title}",
                "created_at": now_iso,
            }
            sum_node = CanvasNode(
                id=sum_id,
                canvas_id=canvas_id,
                node_type="text",
                title=f"拉片总纲 · {source_title[:24]}",
                status="done",
                execution_mode=exec_mode,
                position_x=round(gx + pad_x, 1),
                position_y=round(gy + pad_top, 1),
                width=summary_w,
                height=summary_h,
                config={
                    "model": summary_txt_model,
                    "prompt": "",
                    "card_color": "violet",
                    "params": {},
                    **_agent_badge_fields("text"),
                },
                output={
                    "text": sum_md,
                    "active_version": 1,
                    "versions": [sum_ver],
                    "error": None,
                },
                summary=sum_md.replace("\n", " ")[:110],
                version=1,
            )
            db.add(sum_node)
            created_nodes.append(sum_node)
            member_ids.append(sum_id)

            ed_sum = CanvasEdge(
                id=generate_id("edg"),
                canvas_id=canvas_id,
                source_node_id=live_anchor.id,
                target_node_id=sum_id,
                edge_meta={"slot": "video_ref"},
            )
            db.add(ed_sum)
            created_edges.append(ed_sum)

        # 2. Per-Shot Rows
        for row_idx, shot in enumerate(payload.shots):
            row_y = round(gy + pad_top + header_block_h + row_idx * (row_h + row_gap), 1)
            cur_x = round(gx + pad_x, 1)
            dur_sec = round(max(0.3, shot.end_sec - shot.start_sec), 1)
            tag_num = f"镜{shot.index:02d}"
            time_label = f"{_format_mmss(shot.start_sec)}-{_format_mmss(shot.end_sec)}"

            # Col 1: Extracted Original First-Frame Image Node (`is_uploaded: True` -> static reference source)
            ff_id = generate_id("nod")
            eff_ff_url, ff_thumb, eff_ff_key, eff_ff_ast_id = await _authorize_and_resolve_shot_frame(
                db,
                canvas=canvas_row,
                canvas_id=canvas_id,
                requester_user_id=requester_user_id,
                accessible_team_ids=accessible_tids,
                shot=shot,
                ff_node_id=ff_id,
                tag_num=tag_num,
                time_label=time_label,
                store=store,
                prevalidated_case2_sizes=prevalidated_case2_sizes,
                prevalidated_case3=prevalidated_case3_map.get(row_idx),
            )
            ff_base = {
                "url": eff_ff_url,
                "thumbnail_url": ff_thumb,
                **({"object_key": eff_ff_key} if eff_ff_key else {}),
                **({"asset_id": eff_ff_ast_id} if eff_ff_ast_id else {}),
                "mime_type": "image/jpeg",
                "ratio": ratio,
            }
            ff_ver = {
                "version": 1,
                "prompt": f"本地上传: {tag_num}原片首帧 ({time_label})",
                "created_at": now_iso,
                **ff_base,
            }
            ff_node = CanvasNode(
                id=ff_id,
                canvas_id=canvas_id,
                node_type="image",
                title=f"{tag_num} · 原片首帧 ({time_label})",
                status="done",
                execution_mode="manual",
                position_x=cur_x,
                position_y=row_y,
                width=img_wh[0],
                height=img_wh[1],
                config={
                    "prompt": "",
                    "model": default_img_model,
                    "params": {"ratio": ratio, "is_uploaded": True},
                    **_agent_badge_fields("image"),
                },
                output={
                    **ff_base,
                    "active_version": 1,
                    "versions": [ff_ver],
                    "error": None,
                },
                summary=f"{tag_num} 原片首帧 [{time_label}]",
                version=1,
            )
            db.add(ff_node)
            created_nodes.append(ff_node)
            member_ids.append(ff_id)
            cur_x = round(cur_x + img_wh[0] + col_gap, 1)

            # Optional Col 1b: Sliced Original Shot Video Sub-Clip
            if row_idx < len(sliced_clips):
                c_url, c_key, c_prov, c_size, c_dur = sliced_clips[row_idx]
                clip_nid = generate_id("nod")
                c_asset = Asset(
                    canvas_id=canvas_id,
                    media_type="video",
                    storage_provider=c_prov,
                    object_key=c_key,
                    public_url=c_url,
                    thumbnail_url=ff_thumb,
                    mime_type="video/mp4",
                    file_size=c_size,
                    meta={
                        "user_id": requester_user_id,
                        "source_node_id": clip_nid,
                        "title": f"{tag_num} · 原片片段",
                        "prompt": f"拉片切片: {time_label}",
                        "saved": False,
                    },
                )
                db.add(c_asset)
                await db.flush()
                c_base = {
                    "url": c_url,
                    "thumbnail_url": ff_thumb,
                    "object_key": c_key,
                    "asset_id": c_asset.id,
                    "mime_type": "video/mp4",
                    "duration": c_dur,
                    "ratio": ratio,
                }
                clip_node = CanvasNode(
                    id=clip_nid,
                    canvas_id=canvas_id,
                    node_type="video",
                    title=f"{tag_num} · 原片片段 ({c_dur:.1f}s)",
                    status="done",
                    execution_mode="manual",
                    position_x=cur_x,
                    position_y=row_y,
                    width=vid_wh[0],
                    height=vid_wh[1],
                    config={
                        "prompt": "",
                        "model": default_vid_model,
                        "params": {"ratio": ratio, "is_uploaded": True},
                    },
                    output={
                        **c_base,
                        "active_version": 1,
                        "versions": [
                            {
                                **c_base,
                                "version": 1,
                                "prompt": f"本地上传: {tag_num}切片",
                                "created_at": now_iso,
                            }
                        ],
                        "error": None,
                    },
                    summary=f"{tag_num} 原片切片 ({c_dur:.1f}s)",
                    version=1,
                )
                db.add(clip_node)
                created_nodes.append(clip_node)
                member_ids.append(clip_nid)
                cur_x = round(cur_x + vid_wh[0] + col_gap, 1)

            # Col 2: Structured Shot Script & Reverse-Engineered Prompts Text Node
            sc_id = generate_id("nod")
            sc_md = format_shot_script_markdown(shot, dur_sec)
            sc_ver = {
                "version": 1,
                "text": sc_md,
                "prompt": f"{tag_num} 拉片脚本",
                "created_at": now_iso,
            }
            sc_node = CanvasNode(
                id=sc_id,
                canvas_id=canvas_id,
                node_type="text",
                title=f"{tag_num} · {shot.title} ({dur_sec:.1f}s)",
                status="done",
                execution_mode=exec_mode,
                position_x=cur_x,
                position_y=row_y,
                width=script_w,
                height=script_h,
                config={
                    "model": default_txt_model,
                    "prompt": "",
                    "card_color": "default",
                    "params": {},
                    **_agent_badge_fields("text"),
                },
                output={
                    "text": sc_md,
                    "active_version": 1,
                    "versions": [sc_ver],
                    "error": None,
                },
                summary=f"{shot.shot_scale}·{shot.camera_movement}: {shot.action_desc[:72]}",
                version=1,
            )
            db.add(sc_node)
            created_nodes.append(sc_node)
            member_ids.append(sc_id)
            cur_x = round(cur_x + script_w + col_gap, 1)

            ed_ff_sc = CanvasEdge(
                id=generate_id("edg"),
                canvas_id=canvas_id,
                source_node_id=ff_id,
                target_node_id=sc_id,
                edge_meta={"slot": "reference"},
            )
            db.add(ed_ff_sc)
            created_edges.append(ed_ff_sc)

            # Optional Cols 3 & 4: Ready-to-Generate Replication Skeleton (`复刻首帧 -> 复刻镜头`)
            if payload.include_replication_skeleton:
                rep_img_id = generate_id("nod")
                rep_img_prompt = (
                    shot.image_prompt.strip()
                    or shot.action_desc.strip()
                    or f"{shot.shot_scale}，{shot.title}"
                )
                rep_img_node = CanvasNode(
                    id=rep_img_id,
                    canvas_id=canvas_id,
                    node_type="image",
                    title=f"{tag_num} · 复刻首帧",
                    status="idle",
                    execution_mode=exec_mode,
                    position_x=cur_x,
                    position_y=row_y,
                    width=img_wh[0],
                    height=img_wh[1],
                    config={
                        "prompt": rep_img_prompt,
                        "model": default_img_model,
                        "model_source": "auto",
                        "params": {"ratio": ratio, "size": "2K", "resolution": "2K"},
                        **_agent_badge_fields("image"),
                    },
                    output={},
                    summary="",
                    version=1,
                )
                db.add(rep_img_node)
                created_nodes.append(rep_img_node)
                member_ids.append(rep_img_id)
                cur_x = round(cur_x + img_wh[0] + col_gap, 1)

                if payload.connect_original_frame_to_replica:
                    ed_orig_rep = CanvasEdge(
                        id=generate_id("edg"),
                        canvas_id=canvas_id,
                        source_node_id=ff_id,
                        target_node_id=rep_img_id,
                        edge_meta={"slot": "reference"},
                    )
                    db.add(ed_orig_rep)
                    created_edges.append(ed_orig_rep)

                rep_vid_id = generate_id("nod")
                rep_vid_model_low = (default_vid_model or "").strip().lower().replace("_", "-")
                raw_shot_dur = max(1, int(round(dur_sec)))
                base_vid_dur = (
                    max(2, min(45, raw_shot_dur))
                    if rep_vid_model_low.startswith("dashscope:")
                    else (
                        max(3, min(45, raw_shot_dur))
                        if ("kling-4.5" in rep_vid_model_low or "kling-4-5" in rep_vid_model_low)
                        else (
                            max(3, min(15, raw_shot_dur))
                            if rep_vid_model_low.startswith("kling:")
                            else max(4, min(30, raw_shot_dur))
                        )
                    )
                )
                rep_vid_prompt = (
                    shot.video_prompt.strip()
                    or f"{shot.camera_movement}，{shot.action_desc.strip() or shot.title}"
                )
                is_seedance_25_rep = rep_vid_model_low.startswith("volcengine:") and (
                    "seedance-2-0" not in rep_vid_model_low
                    and "seedance-2.0" not in rep_vid_model_low
                )
                rep_vid_params: dict[str, Any] = {
                    "ratio": "adaptive" if is_seedance_25_rep else ratio,
                    "resolution": "720p",
                    "duration": base_vid_dur,
                    "video_mode": "first_last",
                    "generate_audio": True,
                }
                clamp_video_params_for_model(default_vid_model, rep_vid_params)
                eff_rep_dur = rep_vid_params.get("duration", base_vid_dur)
                rep_vid_node = CanvasNode(
                    id=rep_vid_id,
                    canvas_id=canvas_id,
                    node_type="video",
                    title=f"{tag_num} · 复刻镜头 ({eff_rep_dur}s)",
                    status="idle",
                    execution_mode=exec_mode,
                    position_x=cur_x,
                    position_y=row_y,
                    width=vid_wh[0],
                    height=vid_wh[1],
                    config={
                        "prompt": rep_vid_prompt,
                        "model": default_vid_model,
                        "model_source": "auto",
                        "params": rep_vid_params,
                        **_agent_badge_fields("video"),
                    },
                    output={},
                    summary="",
                    version=1,
                )
                db.add(rep_vid_node)
                created_nodes.append(rep_vid_node)
                member_ids.append(rep_vid_id)

                ed_rep_ff = CanvasEdge(
                    id=generate_id("edg"),
                    canvas_id=canvas_id,
                    source_node_id=rep_img_id,
                    target_node_id=rep_vid_id,
                    edge_meta={"slot": "first_frame"},
                )
                db.add(ed_rep_ff)
                created_edges.append(ed_rep_ff)

        # 3. Group Container enclosing the entire breakdown & replication pipeline
        grp_id = generate_id("nod_grp")
        grp_title = (
            (payload.group_title or "").strip()
            or f"分镜拉片 · {source_title[:24]} (共 {len(payload.shots)} 镜)"
        )
        grp_node = CanvasNode(
            id=grp_id,
            canvas_id=canvas_id,
            node_type="text",
            title=grp_title,
            status="idle",
            execution_mode="manual",
            position_x=gx,
            position_y=gy,
            width=group_w,
            height=group_h,
            config={
                "is_group": True,
                "group_color": "violet",
                "member_node_ids": member_ids,
            },
            output={},
            summary="",
            version=1,
        )
        db.add(grp_node)
        all_persisted_nodes = [grp_node, *created_nodes]

        if commit:
            if canvas_row is not None:
                canvas_row.updated_at = datetime.now(UTC)
            await db.commit()
        else:
            await db.flush()
        db_persisted = True
    except BaseException:
        if not db_persisted and clip_uploaded_keys:
            await cleanup_orphan_storage_keys(store, clip_uploaded_keys)
        raise

    if return_orm:
        return {
            "group_node": grp_node,
            "member_nodes": created_nodes,
            "orm_edges": created_edges,
        }

    serialized_nodes = [serialize_node_for_sse(n) for n in all_persisted_nodes]
    serialized_edges = [serialize_edge_for_sse(e) for e in created_edges]

    if publish_sse:
        try:
            import app.api.v1.canvases as _canvases_api

            await _canvases_api.publish_canvas_event(
                canvas_id,
                CanvasEvent(
                    type="canvas.patch",
                    canvas_id=canvas_id,
                    data={
                        "actor": "user",
                        "nodes": serialized_nodes,
                        "edges": serialized_edges,
                    },
                ),
            )
        except Exception:
            pass

    return {
        "group_id": grp_id,
        "created_node_ids": [n.id for n in all_persisted_nodes],
        "nodes": serialized_nodes,
        "edges": serialized_edges,
    }
