"""Storyboard Rough-Cut MP4 stitching, adaptive aspect ratio, narration freeze-pad & BGM ducking service."""

from __future__ import annotations

import asyncio
import logging
import math
import mimetypes
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.canvas_ops import serialize_edge_for_sse, serialize_node_for_sse
from app.agents.ops.spatial import _estimate_node_dimensions
from app.agents.perception import (
    _extract_storage_object_key,
    _is_local_object_key_authorized,
    load_node_media,
)
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.services.audio_clip import probe_audio_duration_sync
from app.services.canvas_delivery import acknowledge_sync, reserve_sync
from app.services.image_studio import (
    SubprocessCancelToken,
    activate_subprocess_cancel_token,
    load_studio_media_to_path,
    reset_subprocess_cancel_token,
    run_ffmpeg_killable,
)
from app.services.timeline_spec import (
    MediaRefInfo,
    TimelineBgmSpec,
    TimelineSpec,
    build_timeline_spec_from_legacy_request,
    bump_revision,
    collect_timeline_media_refs,
    spec_to_storage_dict,
)
from app.services.video_clip import (
    SUBTITLE_FORCE_STYLE,
    build_normalized_srt,
    resolve_subtitle_text_and_node,
)
from app.storage import StorageProvider, get_storage_provider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import cleanup_orphan_storage_keys
from app.storage.media import track_render, upload_media_file

ROUGH_CUT_MAX_BYTES = 150 * 1024 * 1024
UNGENERATED_VIDEO_DETAIL = "所选视频节点尚未生成真实视频文件（MP4/MOV/WEBM），请先生成视频后再导出粗剪成片"
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_DIM_RE = re.compile(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b")

SUPPORTED_ROUGH_CUT_RATIOS = ("16:9", "9:16", "1:1", "4:3", "3:4", "21:9")
_RATIO_FLOAT_MAP: dict[str, float] = {
    "16:9": 16.0 / 9.0,
    "9:16": 9.0 / 16.0,
    "1:1": 1.0,
    "4:3": 4.0 / 3.0,
    "3:4": 3.0 / 4.0,
    "21:9": 21.0 / 9.0,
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


class RoughCutAudioSpec(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    node_id: str | None = None
    url: str | None = Field(default=None, max_length=2048)
    volume_db: float = -12.0


class RoughCutExportRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    video_node_ids: list[str] = Field(..., min_length=1, max_length=24)
    audio_node_id: str | None = None
    bgm_node_id: str | None = None
    bgm_url: str | None = Field(default=None, max_length=2048)
    bgm_clip: RoughCutAudioSpec | None = None
    bgm_volume_db: float = -12.0
    subtitle_node_id: str | None = None
    subtitle_srt: str | None = Field(default=None, max_length=50000)
    resolution: Literal["720p", "1080p"] = "720p"
    ratio: str = "auto"
    transition: Literal["cut", "fade"] = "cut"
    clip_audio_mode: Literal["keep", "duck", "mute"] = "duck"
    save_to_canvas: bool = True
    save_mode: Literal["update_node", "new_node", "export_only"] | None = None
    target_node_id: str | None = Field(default=None, max_length=128)
    title: str = Field(default="分镜粗剪成片", max_length=200)

    @property
    def effective_save_mode(self) -> Literal["update_node", "new_node", "export_only"]:
        if self.save_mode is not None:
            return self.save_mode
        return "new_node" if self.save_to_canvas else "export_only"


def _safe_finite_float(val: Any, default: float) -> float:
    if val is None or val == "" or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _is_svg_output(out: dict[str, Any]) -> bool:
    url = str(out.get("url") or "").strip().lower()
    mime = str(out.get("mime_type") or "").strip().lower()
    if mime == "image/svg+xml":
        return True
    clean_path = url.split("?", 1)[0]
    return clean_path.endswith(".svg") or url.startswith("data:image/svg+xml")


def _probe_clip_details_sync(ffmpeg_exe: str, clip_path: Path) -> tuple[bool, float, int, int]:
    """Return `(has_audio_stream, duration_seconds, width, height)` by inspecting `ffmpeg -i` stderr."""
    proc = run_ffmpeg_killable(
        [ffmpeg_exe, "-hide_banner", "-i", str(clip_path)],
        timeout=30,
    )
    stderr = proc.stderr or ""
    has_audio = "Audio:" in stderr
    dur = 0.0
    m = _DURATION_RE.search(stderr)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    vw, vh = 0, 0
    dm = _VIDEO_DIM_RE.search(stderr)
    if dm:
        vw, vh = int(dm.group(1)), int(dm.group(2))
    return has_audio, dur, vw, vh


def measured_video_spec(width: int, height: int, duration_sec: float) -> dict[str, int | float | None]:
    """File measurements only. Never substitute a project setting or a planned duration."""
    return {
        "width": width if width > 0 else None,
        "height": height if height > 0 else None,
        "duration_sec": duration_sec if duration_sec > 0 else None,
    }


def _probe_clip_info_sync(ffmpeg_exe: str, clip_path: Path) -> tuple[bool, float]:
    """Return `(has_audio_stream, duration_seconds)` (backward-compatible helper)."""
    has_audio, dur, _, _ = _probe_clip_details_sync(ffmpeg_exe, clip_path)
    return has_audio, dur


def _classify_aspect_ratio(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "16:9"
    ar = width / height
    return min(
        SUPPORTED_ROUGH_CUT_RATIOS,
        key=lambda r: abs(math.log(ar / _RATIO_FLOAT_MAP[r])),
    )


def resolve_rough_cut_canvas_size(
    ratio: str,
    resolution: str,
    clip_dims: list[tuple[int, int]],
) -> tuple[int, int, str]:
    """Determine `(target_w, target_h, canonical_ratio)` from explicit `ratio` or dominant clip ratio."""
    res_key = "1080p" if str(resolution).strip().lower() == "1080p" else "720p"
    clean_ratio = str(ratio or "auto").strip()
    if clean_ratio in SUPPORTED_ROUGH_CUT_RATIOS:
        chosen_ratio = clean_ratio
    else:
        buckets: list[str] = [_classify_aspect_ratio(w, h) for w, h in clip_dims if w > 0 and h > 0]
        if buckets:
            counts = Counter(buckets)
            first_seen: dict[str, int] = {}
            for idx, b in enumerate(buckets):
                first_seen.setdefault(b, idx)
            chosen_ratio = max(counts.keys(), key=lambda b: (counts[b], -first_seen[b]))
        else:
            chosen_ratio = "16:9"

    target_w, target_h = _RESOLUTION_TABLE.get((chosen_ratio, res_key), (1280, 720))
    return target_w, target_h, chosen_ratio


def _run_ffmpeg_pipeline_sync(
    *,
    ffmpeg_exe: str,
    clip_paths: list[Path],
    audio_path: Path | None,
    width: int,
    height: int,
    work_dir: Path,
    bgm_path: Path | None = None,
    bgm_volume_db: float = -12.0,
    transition: Literal["cut", "fade"] = "cut",
    clip_audio_mode: Literal["keep", "duck", "mute"] = "duck",
    clip_voiceover_paths: list[Path | None] | None = None,
    qc: dict[str, Any] | None = None,
) -> tuple[Path, float]:
    """Normalize clips (with freeze-frame narration protection), concat, and mix VO + ducked BGM."""
    base_vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
        "setsar=1,fps=24,format=yuv420p"
    )

    probed_clips: list[tuple[bool, float]] = []
    per_clip_vo: list[tuple[Path | None, float]] = []
    has_any_clip_vo = False

    for idx, clip_path in enumerate(clip_paths):
        has_audio, clip_dur, _, _ = _probe_clip_details_sync(ffmpeg_exe, clip_path)
        eff_clip_dur = clip_dur if clip_dur > 0 else 4.0
        probed_clips.append((has_audio, eff_clip_dur))

        c_vo_path = clip_voiceover_paths[idx] if (clip_voiceover_paths and idx < len(clip_voiceover_paths)) else None
        c_vo_dur = 0.0
        if c_vo_path is not None and c_vo_path.is_file():
            c_vo_dur = probe_audio_duration_sync(ffmpeg_exe, c_vo_path)
            if c_vo_dur > 0:
                has_any_clip_vo = True
        per_clip_vo.append((c_vo_path if c_vo_dur > 0 else None, c_vo_dur))

    # Probe global voiceover duration so we NEVER chop narration if VO > total video duration (`#13/#15`)
    global_vo_dur = 0.0
    if audio_path is not None and audio_path.is_file():
        global_vo_dur = probe_audio_duration_sync(ffmpeg_exe, audio_path)

    planned_clip_durs: list[float] = []
    pad_durations: list[float] = []
    for idx, (_, c_dur) in enumerate(probed_clips):
        _, c_vo_dur = per_clip_vo[idx]
        if c_vo_dur > c_dur + 0.15:
            pad_s = round(c_vo_dur - c_dur, 3)
            pad_durations.append(pad_s)
            planned_clip_durs.append(c_dur + pad_s)
        else:
            pad_durations.append(0.0)
            planned_clip_durs.append(c_dur)

    sum_planned = sum(planned_clip_durs)
    if global_vo_dur > sum_planned + 0.15 and pad_durations:
        extra_tail = round(global_vo_dur - sum_planned, 3)
        pad_durations[-1] = round(pad_durations[-1] + extra_tail, 3)
        planned_clip_durs[-1] = round(planned_clip_durs[-1] + extra_tail, 3)

    norm_paths: list[Path] = []
    fallback_dur_sum = 0.0
    has_vo_track = audio_path is not None and audio_path.is_file()
    has_bgm_track = bgm_path is not None and bgm_path.is_file()

    for idx, clip_path in enumerate(clip_paths):
        has_audio, _ = probed_clips[idx]
        target_seg_dur = planned_clip_durs[idx]
        pad_sec = pad_durations[idx]
        c_vo_path, _ = per_clip_vo[idx]
        fallback_dur_sum += target_seg_dur

        vf_parts = [base_vf]
        if pad_sec > 0.05:
            vf_parts.append(f"tpad=stop_mode=clone:stop_duration={pad_sec:.3f}")
        if transition == "fade" and len(clip_paths) > 1 and target_seg_dur >= 0.8:
            fade_d = min(0.25, target_seg_dur * 0.2)
            if idx > 0:
                vf_parts.append(f"fade=t=in:st=0:d={fade_d:.3f}")
            if idx < len(clip_paths) - 1:
                vf_parts.append(f"fade=t=out:st={max(0.0, target_seg_dur - fade_d):.3f}:d={fade_d:.3f}")
        vf_full = ",".join(vf_parts)

        norm_path = work_dir / f"norm_{idx:03d}.mp4"
        if c_vo_path is not None:
            # Mix or attach per-shot voiceover directly onto this clip (padded cleanly to `target_seg_dur`)
            if has_audio and clip_audio_mode != "mute":
                clip_vol_filter = "volume=-14dB," if clip_audio_mode == "duck" else ""
                fc = (
                    f"[0:a]{clip_vol_filter}apad=whole_dur={target_seg_dur:.3f}[ca];"
                    f"[1:a]apad=whole_dur={target_seg_dur:.3f}[va];"
                    f"[ca][va]amix=inputs=2:duration=first:dropout_transition=2:normalize=0,"
                    f"atrim=0:{target_seg_dur:.3f},asetpts=PTS-STARTPTS[aout]"
                )
                cmd = [
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(clip_path),
                    "-i",
                    str(c_vo_path),
                    "-filter_complex",
                    fc,
                    "-map",
                    "0:v:0",
                    "-map",
                    "[aout]",
                    "-vf",
                    vf_full,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-c:a",
                    "aac",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                    "-b:a",
                    "128k",
                    str(norm_path),
                ]
            else:
                fc = f"[1:a]apad=whole_dur={target_seg_dur:.3f},atrim=0:{target_seg_dur:.3f},asetpts=PTS-STARTPTS[aout]"
                cmd = [
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(clip_path),
                    "-i",
                    str(c_vo_path),
                    "-filter_complex",
                    fc,
                    "-map",
                    "0:v:0",
                    "-map",
                    "[aout]",
                    "-vf",
                    vf_full,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-c:a",
                    "aac",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                    "-b:a",
                    "128k",
                    str(norm_path),
                ]
        elif has_audio and clip_audio_mode != "mute":
            af_parts: list[str] = []
            if clip_audio_mode == "duck" and has_bgm_track and not has_vo_track:
                af_parts.append("volume=-14dB")
            if pad_sec > 0.05:
                af_parts.append(f"apad=whole_dur={target_seg_dur:.3f},atrim=0:{target_seg_dur:.3f}")
            af_args = ["-af", ",".join(af_parts)] if af_parts else []
            cmd = [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-i",
                str(clip_path),
                "-vf",
                vf_full,
                *af_args,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-b:a",
                "128k",
                str(norm_path),
            ]
        else:
            cmd = [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-i",
                str(clip_path),
                "-shortest",
                "-map",
                "1:v:0",
                "-map",
                "0:a:0",
                "-vf",
                vf_full,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-b:a",
                "128k",
                str(norm_path),
            ]

        res = run_ffmpeg_killable(
            cmd,
            timeout=180,
        )
        if res.returncode != 0 or not norm_path.is_file():
            err_tail = (res.stderr or "").strip()[-300:]
            raise RuntimeError(f"视频分镜转码失败（第 {idx + 1} 镜）：{err_tail}")
        norm_paths.append(norm_path)

    concat_list_path = work_dir / "concat_list.txt"
    concat_lines = [
        f"file '{p.resolve().as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for p in norm_paths
    ]
    concat_list_path.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    final_path = work_dir / "final.mp4"

    if not has_vo_track and not has_bgm_track:
        concat_cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(final_path),
        ]
        cres = run_ffmpeg_killable(
            concat_cmd,
            timeout=180,
        )
        if cres.returncode != 0 or not final_path.is_file():
            err_tail = (cres.stderr or "").strip()[-300:]
            raise RuntimeError(f"分镜拼接失败：{err_tail}")
    else:
        joined_path = work_dir / "joined.mp4"
        concat_cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list_path),
            "-c",
            "copy",
            str(joined_path),
        ]
        cres = run_ffmpeg_killable(
            concat_cmd,
            timeout=180,
        )
        if cres.returncode != 0 or not joined_path.is_file():
            err_tail = (cres.stderr or "").strip()[-300:]
            raise RuntimeError(f"分镜拼接失败：{err_tail}")

        _, joined_dur = _probe_clip_info_sync(ffmpeg_exe, joined_path)
        timeline_dur = max(1.0, joined_dur if joined_dur > 0 else fallback_dur_sum, global_vo_dur)
        fade_out_d = min(1.2, max(0.2, timeline_dur * 0.15))
        fade_out_st = max(0.0, timeline_dur - fade_out_d)
        clamped_bgm_db = max(-36.0, min(0.0, _safe_finite_float(bgm_volume_db, -12.0)))

        if has_vo_track and not has_bgm_track:
            assert audio_path is not None
            if clip_audio_mode == "mute":
                vo_only_fc = (
                    f"[1:a]apad=whole_dur={timeline_dur:.3f},atrim=0:{timeline_dur:.3f},asetpts=PTS-STARTPTS[aout]"
                )
            elif clip_audio_mode == "duck":
                vo_only_fc = (
                    "[0:a]volume=-14dB[ca];"
                    "[ca][1:a]amix=inputs=2:duration=longest:dropout_transition=2:normalize=0[aout]"
                )
            else:
                vo_only_fc = "[0:a][1:a]amix=inputs=2:duration=longest:dropout_transition=2:normalize=0[aout]"
            mix_cmd = [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-i",
                str(joined_path),
                "-i",
                str(audio_path),
                "-filter_complex",
                vo_only_fc,
                "-map",
                "0:v:0",
                "-map",
                "[aout]",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-movflags",
                "+faststart",
                str(final_path),
            ]
            mres = run_ffmpeg_killable(
                mix_cmd,
                timeout=180,
            )
            if mres.returncode != 0 or not final_path.is_file():
                err_tail = (mres.stderr or "").strip()[-300:]
                raise RuntimeError(f"音轨混音合成失败：{err_tail}")
        elif not has_vo_track and has_bgm_track:
            assert bgm_path is not None
            bgm_prep = (
                f"[1:a]atrim=0:{timeline_dur:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=out:st={fade_out_st:.2f}:d={fade_out_d:.2f}"
            )
            if clip_audio_mode == "mute" and not has_any_clip_vo:
                pure_bgm_fc = f"{bgm_prep},volume={clamped_bgm_db:.1f}dB[aout]"
                mres = run_ffmpeg_killable(
                    [
                        ffmpeg_exe,
                        "-y",
                        "-hide_banner",
                        "-i",
                        str(joined_path),
                        "-stream_loop",
                        "-1",
                        "-i",
                        str(bgm_path),
                        "-filter_complex",
                        pure_bgm_fc,
                        "-map",
                        "0:v:0",
                        "-map",
                        "[aout]",
                        "-c:v",
                        "copy",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "160k",
                        "-movflags",
                        "+faststart",
                        str(final_path),
                    ],
                    timeout=180,
                )
                if mres.returncode != 0 or not final_path.is_file():
                    err_tail = (mres.stderr or "").strip()[-300:]
                    raise RuntimeError(f"BGM 混音合成失败：{err_tail}")
            else:
                mix_succeeded = False
                should_sidechain_bgm = has_any_clip_vo or (
                    clip_audio_mode == "keep" and any(ha for ha, _ in probed_clips)
                )
                if should_sidechain_bgm:
                    base_trim_db = min(-3.0, clamped_bgm_db + 6.0)
                    duck_fc = (
                        f"{bgm_prep},volume={base_trim_db:.1f}dB[bgm_pre];"
                        f"[0:a]apad=whole_dur={timeline_dur:.3f},atrim=0:{timeline_dur:.3f},asetpts=PTS-STARTPTS,asplit=2[vo_sc][vo_fg];"
                        "[bgm_pre][vo_sc]sidechaincompress=threshold=0.03:ratio=6:attack=35:release=350[bgm_duck];"
                        "[vo_fg][bgm_duck]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
                    )
                    sc_res = run_ffmpeg_killable(
                        [
                            ffmpeg_exe,
                            "-y",
                            "-hide_banner",
                            "-i",
                            str(joined_path),
                            "-stream_loop",
                            "-1",
                            "-i",
                            str(bgm_path),
                            "-filter_complex",
                            duck_fc,
                            "-map",
                            "0:v:0",
                            "-map",
                            "[aout]",
                            "-c:v",
                            "copy",
                            "-c:a",
                            "aac",
                            "-b:a",
                            "160k",
                            "-movflags",
                            "+faststart",
                            str(final_path),
                        ],
                        timeout=180,
                    )
                    mix_succeeded = sc_res.returncode == 0 and final_path.is_file()

                if not mix_succeeded:
                    fallback_fc = (
                        f"{bgm_prep},volume={clamped_bgm_db:.1f}dB[bgm];"
                        "[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
                    )
                    mres = run_ffmpeg_killable(
                        [
                            ffmpeg_exe,
                            "-y",
                            "-hide_banner",
                            "-i",
                            str(joined_path),
                            "-stream_loop",
                            "-1",
                            "-i",
                            str(bgm_path),
                            "-filter_complex",
                            fallback_fc,
                            "-map",
                            "0:v:0",
                            "-map",
                            "[aout]",
                            "-c:v",
                            "copy",
                            "-c:a",
                            "aac",
                            "-b:a",
                            "160k",
                            "-movflags",
                            "+faststart",
                            str(final_path),
                        ],
                        timeout=180,
                    )
                    if mres.returncode != 0 or not final_path.is_file():
                        err_tail = (mres.stderr or "").strip()[-300:]
                        raise RuntimeError(f"BGM 混音合成失败：{err_tail}")
        else:
            # Dual-Track Voiceover (`[1:a]`) + Loop/Fade BGM (`[2:a]`) with automatic ducking!
            assert audio_path is not None and bgm_path is not None
            bgm_prep = (
                f"[2:a]atrim=0:{timeline_dur:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=out:st={fade_out_st:.2f}:d={fade_out_d:.2f}"
            )
            base_trim_db = min(-4.0, clamped_bgm_db + 5.0)
            if clip_audio_mode == "mute":
                fg_stage = (
                    f"[1:a]apad=whole_dur={timeline_dur:.3f},atrim=0:{timeline_dur:.3f},"
                    "asetpts=PTS-STARTPTS,asplit=2[vo_sc][fg];"
                )
                fallback_mix_expr = "[1:a][bgm]amix=inputs=2:duration=longest:dropout_transition=2:normalize=0[aout]"
            elif clip_audio_mode == "duck":
                fg_stage = (
                    f"[1:a]apad=whole_dur={timeline_dur:.3f},atrim=0:{timeline_dur:.3f},"
                    "asetpts=PTS-STARTPTS,asplit=2[vo_sc][vo_main];"
                    "[0:a]volume=-14dB[ca];"
                    "[ca][vo_main]amix=inputs=2:duration=longest:dropout_transition=2:normalize=0[fg];"
                )
                fallback_mix_expr = (
                    "[0:a]volume=-14dB[ca];"
                    "[ca][1:a][bgm]amix=inputs=3:duration=longest:dropout_transition=2:normalize=0[aout]"
                )
            else:
                fg_stage = (
                    f"[1:a]apad=whole_dur={timeline_dur:.3f},atrim=0:{timeline_dur:.3f},"
                    "asetpts=PTS-STARTPTS,asplit=2[vo_sc][vo_main];"
                    "[0:a][vo_main]amix=inputs=2:duration=longest:dropout_transition=2:normalize=0[fg];"
                )
                fallback_mix_expr = (
                    "[0:a][1:a][bgm]amix=inputs=3:duration=longest:dropout_transition=2:normalize=0[aout]"
                )
            duck_fc = (
                f"{fg_stage}"
                f"{bgm_prep},volume={base_trim_db:.1f}dB[bgm_pre];"
                "[bgm_pre][vo_sc]sidechaincompress=threshold=0.03:ratio=6:attack=35:release=350[bgm_duck];"
                "[fg][bgm_duck]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
            )
            sc_res = run_ffmpeg_killable(
                [
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(joined_path),
                    "-i",
                    str(audio_path),
                    "-stream_loop",
                    "-1",
                    "-i",
                    str(bgm_path),
                    "-filter_complex",
                    duck_fc,
                    "-map",
                    "0:v:0",
                    "-map",
                    "[aout]",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "160k",
                    "-movflags",
                    "+faststart",
                    str(final_path),
                ],
                timeout=180,
            )
            if sc_res.returncode != 0 or not final_path.is_file():
                fallback_fc = f"{bgm_prep},volume={clamped_bgm_db:.1f}dB[bgm];{fallback_mix_expr}"
                mres = run_ffmpeg_killable(
                    [
                        ffmpeg_exe,
                        "-y",
                        "-hide_banner",
                        "-i",
                        str(joined_path),
                        "-i",
                        str(audio_path),
                        "-stream_loop",
                        "-1",
                        "-i",
                        str(bgm_path),
                        "-filter_complex",
                        fallback_fc,
                        "-map",
                        "0:v:0",
                        "-map",
                        "[aout]",
                        "-c:v",
                        "copy",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "160k",
                        "-movflags",
                        "+faststart",
                        str(final_path),
                    ],
                    timeout=180,
                )
                if mres.returncode != 0 or not final_path.is_file():
                    err_tail = (mres.stderr or "").strip()[-300:]
                    raise RuntimeError(f"双轨闪避混音合成失败：{err_tail}")

    _, final_dur, final_w, final_h = _probe_clip_details_sync(ffmpeg_exe, final_path)
    if qc is not None:
        qc["video_output"] = measured_video_spec(final_w, final_h, final_dur)
    total_dur = final_dur if final_dur > 0 else max(1.0, fallback_dur_sum, global_vo_dur)
    return final_path, total_dur


def _burn_subtitles_on_rough_cut_sync(
    *,
    ffmpeg_exe: str,
    src_mp4: Path,
    total_dur: float,
    raw_subtitle_text: str,
    work_dir: Path,
) -> Path:
    """Write normalized UTF-8 `subs.srt` into `work_dir` and burn subtitles onto `src_mp4`."""
    srt_body = build_normalized_srt(raw_subtitle_text, total_dur)
    if not srt_body.strip():
        return src_mp4
    (work_dir / "subs.srt").write_text(srt_body, encoding="utf-8")
    out_subbed = work_dir / "final_subbed.mp4"
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-i",
        str(src_mp4.resolve()),
        "-vf",
        SUBTITLE_FORCE_STYLE,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "21",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        str(out_subbed.resolve()),
    ]
    res = run_ffmpeg_killable(
        cmd,
        cwd=str(work_dir),
        timeout=180,
    )
    if res.returncode != 0 or not out_subbed.is_file():
        err_tail = (res.stderr or "").strip()[-300:]
        raise RuntimeError(f"粗剪成片字幕压制失败：{err_tail}")
    return out_subbed


def render_rough_cut_media_sync(
    *,
    clip_paths: list[Path],
    audio_path: Path | None,
    bgm_path: Path | None,
    bgm_volume_db: float,
    raw_subtitle_text: str,
    resolution: Literal["720p", "1080p"],
    ratio: str,
    transition: Literal["cut", "fade"],
    work_dir: Path,
    clip_audio_mode: Literal["keep", "duck", "mute"] = "duck",
    clip_voiceover_paths: list[Path | None] | None = None,
    node_ratio_hints: list[str] | None = None,
    node_dim_hints: list[tuple[int, int]] | None = None,
    return_path: bool = False,
    qc: dict[str, Any] | None = None,
) -> tuple[bytes | Path, float, int, int, str]:
    """Lock-free synchronous worker pipeline returning `(mp4_bytes, total_dur, w, h, resolved_ratio)`."""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    clip_dims: list[tuple[int, int]] = []
    if qc is not None:
        qc["video_sources"] = []
    for cp in clip_paths:
        _, source_dur, vw, vh = _probe_clip_details_sync(ffmpeg_exe, cp)
        if qc is not None:
            qc["video_sources"].append(measured_video_spec(vw, vh, source_dur))
        if vw > 0 and vh > 0:
            clip_dims.append((vw, vh))

    eff_ratio = ratio
    if str(eff_ratio or "auto").strip() not in SUPPORTED_ROUGH_CUT_RATIOS and node_ratio_hints:
        valid_hints = [r for r in node_ratio_hints if r in SUPPORTED_ROUGH_CUT_RATIOS]
        if valid_hints:
            counts = Counter(valid_hints)
            eff_ratio = max(counts.keys(), key=lambda r: counts[r])

    dims_for_ratio = clip_dims or [d for d in (node_dim_hints or []) if d[0] > 0 and d[1] > 0]
    target_w, target_h, resolved_ratio = resolve_rough_cut_canvas_size(
        ratio=eff_ratio,
        resolution=resolution,
        clip_dims=dims_for_ratio,
    )
    final_path, total_dur = _run_ffmpeg_pipeline_sync(
        ffmpeg_exe=ffmpeg_exe,
        clip_paths=clip_paths,
        audio_path=audio_path,
        width=target_w,
        height=target_h,
        work_dir=work_dir,
        bgm_path=bgm_path,
        bgm_volume_db=bgm_volume_db,
        transition=transition,
        clip_audio_mode=clip_audio_mode,
        clip_voiceover_paths=clip_voiceover_paths,
        qc=qc,
    )
    if raw_subtitle_text.strip():
        final_path = _burn_subtitles_on_rough_cut_sync(
            ffmpeg_exe=ffmpeg_exe,
            src_mp4=work_dir / "final.mp4",
            total_dur=total_dur,
            raw_subtitle_text=raw_subtitle_text,
            work_dir=work_dir,
        )
        if qc is not None:
            _, final_dur, final_w, final_h = _probe_clip_details_sync(ffmpeg_exe, final_path)
            qc["video_output"] = measured_video_spec(final_w, final_h, final_dur)
    return (final_path if return_path else final_path.read_bytes()), total_dur, target_w, target_h, resolved_ratio


def _extract_node_active_version(output: Mapping[str, Any] | None) -> int | None:
    if not isinstance(output, Mapping):
        return None
    av = output.get("active_version")
    if isinstance(av, int) and not isinstance(av, bool):
        return av
    if isinstance(av, str) and av.strip().isdigit():
        return int(av.strip())
    return None


def _extract_node_timeline_revision(config: Mapping[str, Any] | None) -> int | None:
    if not isinstance(config, Mapping):
        return None
    ts = config.get("timeline_spec")
    if not isinstance(ts, Mapping):
        return None
    rev = ts.get("revision")
    if isinstance(rev, int) and not isinstance(rev, bool):
        return max(0, rev)
    return 0


def build_timeline_node_config(
    spec: TimelineSpec,
    *,
    ratio: str,
    resolution: str,
    duration_sec: float,
    prompt_desc: str,
) -> dict[str, Any]:
    """Build `CanvasNode.config` dict for a rendered timeline video node."""
    return {
        "prompt": prompt_desc,
        "params": {
            "ratio": ratio,
            "resolution": resolution,
            "duration": max(4, round(float(duration_sec))),
        },
        "timeline_spec": spec_to_storage_dict(spec),
    }


def apply_timeline_render_version(
    node: CanvasNode,
    *,
    entry: dict[str, Any],
    spec: TimelineSpec,
    base_revision: int | None,
    prompt_desc: str,
    max_versions: int = 20,
) -> bool:
    """Append a rendered version (with server-only `timeline_spec` snapshot) onto `node`.

    Overwrites `node.config["timeline_spec"]` (with bumped revision) ONLY when `base_revision`
    is `None` or matches the node's current `config.timeline_spec.revision`. Returns True when
    `config.timeline_spec` was overwritten, False when preserved due to concurrent draft edits.
    """
    cur_cfg = dict(node.config or {})
    cur_rev = _extract_node_timeline_revision(cur_cfg)
    if base_revision is None:
        should_overwrite = True
    elif cur_rev is None:
        should_overwrite = int(base_revision) == 0
    else:
        should_overwrite = cur_rev == int(base_revision)

    if should_overwrite:
        next_rev = max(int(spec.revision), cur_rev if cur_rev is not None else 0) + 1
        eff_spec = spec.model_copy(update={"revision": next_rev}, deep=True)
    else:
        eff_spec = spec

    snapshot_dict = spec_to_storage_dict(eff_spec)

    cur_out = dict(node.output or {})
    existing_versions = [dict(v) for v in list(cur_out.get("versions") or []) if isinstance(v, dict)]
    max_ver = max(
        (
            int(v["version"])
            for v in existing_versions
            if isinstance(v.get("version"), int) and not isinstance(v.get("version"), bool)
        ),
        default=len(existing_versions),
    )
    next_ver = max_ver + 1
    now_iso = datetime.now(UTC).isoformat()
    clean_entry = {k: v for k, v in entry.items() if k != "timeline_spec"}

    version_item: dict[str, Any] = {
        "version": next_ver,
        "prompt": prompt_desc,
        "created_at": now_iso,
        **clean_entry,
        "timeline_spec": snapshot_dict,
    }
    trimmed_versions = [*existing_versions, version_item][-max(1, int(max_versions)) :]

    next_out: dict[str, Any] = {
        **cur_out,
        **clean_entry,
        "active_version": next_ver,
        "versions": trimmed_versions,
        "error": None,
    }
    for stale_key in (
        "versions_trimmed",
        "versions_count",
        "versions_max_version",
        "media_caption",
        "media_caption_url",
        "media_caption_source",
    ):
        next_out.pop(stale_key, None)
    ver_id = str(clean_entry.get("id") or "").strip()
    if ver_id:
        next_out["active_version_id"] = ver_id
    else:
        next_out.pop("active_version_id", None)

    node.output = next_out
    node.status = "done"
    node.version = int(node.version or 1) + 1
    node.updated_at = datetime.now(UTC)
    flag_modified(node, "output")

    if should_overwrite:
        ratio = str(clean_entry.get("ratio") or eff_spec.canvas_ratio or "16:9")
        resolution = str(clean_entry.get("resolution") or eff_spec.resolution or "720p")
        dur_val = _safe_finite_float(clean_entry.get("duration"), 4.0)
        new_cfg = {
            **cur_cfg,
            **build_timeline_node_config(
                eff_spec,
                ratio=ratio,
                resolution=resolution,
                duration_sec=dur_val,
                prompt_desc=prompt_desc,
            ),
        }
        # A render owns the new media, not the editor's live prompt or unrelated model options.
        if "prompt" in cur_cfg:
            new_cfg["prompt"] = cur_cfg["prompt"]
        if isinstance(cur_cfg.get("params"), dict):
            new_cfg["params"] = {**new_cfg["params"], **cur_cfg["params"]}
        node.config = new_cfg
        flag_modified(node, "config")

    return should_overwrite


async def persist_timeline_render_result(
    *,
    db: AsyncSession,
    canvas_id: str,
    requester_user_id: str,
    mp4_bytes: bytes | Path,
    duration_sec: float,
    width: int,
    height: int,
    ratio: str,
    spec: TimelineSpec,
    save_mode: Literal["update_node", "new_node", "export_only"] = "new_node",
    target_node_id: str | None = None,
    base_revision: int | None = None,
    title: str = "分镜粗剪成片",
    prompt_desc: str | None = None,
    thumbnail_url_hint: str = "",
    fallback_pos: tuple[float, float] | None = None,
    object_category_suffix: str = "rough_cuts",
    filename: str = "rough_cut.mp4",
    summary_prefix: str = "粗剪成片",
    update_existing_title: bool = False,
    expected_title: str | None = None,
    storage: StorageProvider | None = None,
    commit: bool = True,
    publish_sse: bool = True,
    before_commit: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Upload rendered MP4, persist `Asset` + `CanvasNode` (`update_node` / `new_node` / `export_only`),
    handle deleted target node fallback and `base_revision` optimistic concurrency, and emit `canvas.patch`.
    """
    store = storage or get_storage_provider()
    is_export_only = save_mode == "export_only"
    is_personal_export = is_export_only and bool(requester_user_id)
    export_category = (
        f"users/{requester_user_id}/exports/{object_category_suffix}"
        if is_personal_export
        else f"canvas/{canvas_id}/{object_category_suffix}"
    )
    obj_key = store.build_object_key(
        category=export_category,
        filename=filename,
        content_type="video/mp4",
    )

    clean_title = (title or "").strip()[:200] or "分镜粗剪成片"
    eff_prompt_desc = prompt_desc or f"分镜成片合成（共 {len(spec.video_clips)} 镜 · {ratio}）"

    uploaded_keys: list[str] = []
    committing = False
    persisted_node: CanvasNode | None = None
    created_edges: list[CanvasEdge] = []
    spec_overwritten = False
    target_deleted_fallback = False

    if commit:
        await track_render(store, obj_key)
    try:
        stored = (
            await upload_media_file(store, mp4_bytes, object_key=obj_key, content_type="video/mp4")
            if isinstance(mp4_bytes, Path)
            else await store.put_bytes(mp4_bytes, object_key=obj_key, content_type="video/mp4")
        )
        uploaded_keys.append(stored.object_key)

        # Match the lock order of draft saves, edits and deletes, after storage I/O.
        from app.services.canvas_access import READONLY_CANVAS_DETAIL, find_accessible_canvas, resolve_canvas_access

        canvas_row = await find_accessible_canvas(
            db,
            canvas_id,
            requester_user_id,
            for_update=not is_personal_export,
            fresh=True,
        )
        if canvas_row is None:
            raise HTTPException(404, "画布不存在")
        if is_personal_export:
            canvas_row = None
        elif not (await resolve_canvas_access(db, canvas_row, requester_user_id))[0]:
            raise HTTPException(403, READONLY_CANVAS_DETAIL)
        actual_mode = save_mode
        target_node: CanvasNode | None = None
        if save_mode == "update_node":
            clean_tid = (target_node_id or "").strip()
            if clean_tid:
                target_node = await db.scalar(
                    select(CanvasNode)
                    .where(
                        CanvasNode.id == clean_tid,
                        CanvasNode.canvas_id == canvas_id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            if target_node is None or target_node.node_type != "video":
                actual_mode = "new_node"
                target_deleted_fallback = True

        candidate_src_ids: list[str] = []
        video_src_ids: list[str] = []
        for vc in spec.video_clips:
            if vc.node_id and vc.node_id not in video_src_ids:
                video_src_ids.append(vc.node_id)
            if vc.node_id and vc.node_id not in candidate_src_ids:
                candidate_src_ids.append(vc.node_id)
        for mref in collect_timeline_media_refs(spec):
            if mref.node_id and mref.node_id not in candidate_src_ids:
                candidate_src_ids.append(mref.node_id)
        if (
            spec.subtitle is not None
            and spec.subtitle.source_node_id
            and spec.subtitle.source_node_id not in candidate_src_ids
        ):
            candidate_src_ids.append(spec.subtitle.source_node_id)

        live_by_id: dict[str, CanvasNode] = {}
        if not is_export_only and candidate_src_ids:
            live_src_rows = list(
                (
                    await db.scalars(
                        select(CanvasNode).where(
                            CanvasNode.canvas_id == canvas_id,
                            CanvasNode.id.in_(candidate_src_ids),
                        )
                    )
                ).all()
            )
            live_by_id = {n.id: n for n in live_src_rows}

        eff_thumb = thumbnail_url_hint
        if not eff_thumb:
            for vid in video_src_ids:
                vn = live_by_id.get(vid)
                if vn is not None:
                    v_out = vn.output or {}
                    cand_thumb = str(
                        v_out.get("thumbnail_url") or (v_out.get("url") if vn.node_type == "image" else "") or ""
                    ).strip()
                    if cand_thumb:
                        eff_thumb = cand_thumb
                        break
        thumb_url = eff_thumb or stored.public_url

        new_node_id: str | None = None
        if actual_mode == "new_node":
            new_node_id = generate_id("nod")
            source_nid_for_asset: str | None = new_node_id
        elif actual_mode == "update_node" and target_node is not None:
            source_nid_for_asset = target_node.id
        else:
            source_nid_for_asset = None

        asset = Asset(
            canvas_id=None if is_personal_export else canvas_id,
            media_type="video",
            storage_provider=stored.provider,
            object_key=stored.object_key,
            public_url=stored.public_url,
            thumbnail_url=thumb_url,
            mime_type="video/mp4",
            file_size=stored.size,
            meta={
                "user_id": requester_user_id,
                "source_node_id": source_nid_for_asset,
                "title": clean_title,
                "prompt": eff_prompt_desc,
                "saved": False,
                **({"export_only": True} if is_personal_export else {}),
            },
        )
        db.add(asset)
        await db.flush()

        dur_rounded = round(float(duration_sec), 1)
        base_entry: dict[str, Any] = {
            "url": stored.public_url,
            "thumbnail_url": thumb_url,
            "object_key": stored.object_key,
            "mime_type": "video/mp4",
            "size_bytes": stored.size,
            "asset_id": asset.id,
            "duration": dur_rounded,
            "ratio": ratio,
            "resolution": spec.resolution,
            "width": width,
            "height": height,
        }

        if actual_mode == "update_node" and target_node is not None:
            spec_overwritten = apply_timeline_render_version(
                target_node,
                entry=base_entry,
                spec=spec,
                base_revision=base_revision,
                prompt_desc=eff_prompt_desc,
            )
            if update_existing_title and (title or "").strip() and (target_node.title or "") == expected_title:
                target_node.title = clean_title
            target_node.summary = f"{summary_prefix} ({len(spec.video_clips)} 镜 · {ratio} · {dur_rounded}s)"
            persisted_node = target_node

            existing_src_ids = set(
                (
                    await db.scalars(
                        select(CanvasEdge.source_node_id).where(
                            CanvasEdge.canvas_id == canvas_id,
                            CanvasEdge.target_node_id == target_node.id,
                        )
                    )
                ).all()
            )
            for src_id in candidate_src_ids:
                if src_id == target_node.id or src_id not in live_by_id or src_id in existing_src_ids:
                    continue
                edge = CanvasEdge(
                    id=generate_id("edg"),
                    canvas_id=canvas_id,
                    source_node_id=src_id,
                    target_node_id=target_node.id,
                )
                db.add(edge)
                created_edges.append(edge)

        elif actual_mode == "new_node" and new_node_id is not None:
            live_videos = [live_by_id[vid] for vid in video_src_ids if vid in live_by_id]
            if live_videos:
                pos_x = max(float(v.position_x) + float(v.width or 336.0) for v in live_videos) + 120.0
                pos_y = sum(float(v.position_y) for v in live_videos) / len(live_videos)
            elif fallback_pos is not None:
                pos_x, pos_y = float(fallback_pos[0]), float(fallback_pos[1])
            else:
                pos_x, pos_y = 420.0, 220.0

            now_iso = datetime.now(UTC).isoformat()
            card_w, card_h = _estimate_node_dimensions("video", {"ratio": ratio})
            bumped_spec = bump_revision(spec) if int(spec.revision) == 0 else bump_revision(spec)
            snap_dict = spec_to_storage_dict(bumped_spec)
            version_item = {
                "version": 1,
                "prompt": eff_prompt_desc,
                "created_at": now_iso,
                **base_entry,
                "timeline_spec": snap_dict,
            }
            new_node = CanvasNode(
                id=new_node_id,
                canvas_id=canvas_id,
                node_type="video",
                title=clean_title,
                status="done",
                execution_mode="manual",
                position_x=pos_x,
                position_y=pos_y,
                width=card_w,
                height=card_h,
                config=build_timeline_node_config(
                    bumped_spec,
                    ratio=ratio,
                    resolution=spec.resolution,
                    duration_sec=duration_sec,
                    prompt_desc=eff_prompt_desc,
                ),
                output={
                    **base_entry,
                    "active_version": 1,
                    "versions": [version_item],
                    "error": None,
                },
                summary=f"{summary_prefix} ({len(spec.video_clips)} 镜 · {ratio} · {dur_rounded}s)",
                version=1,
            )
            db.add(new_node)
            persisted_node = new_node
            spec_overwritten = True

            for src_id in candidate_src_ids:
                if src_id not in live_by_id or src_id == new_node_id:
                    continue
                edge = CanvasEdge(
                    id=generate_id("edg"),
                    canvas_id=canvas_id,
                    source_node_id=src_id,
                    target_node_id=new_node_id,
                )
                db.add(edge)
                created_edges.append(edge)

        if persisted_node is not None and canvas_row is not None:
            canvas_row.updated_at = datetime.now(UTC)

        pending = reserve_sync(db, canvas_id) if commit and publish_sse and persisted_node is not None else None
        if commit:
            if before_commit is not None:
                await before_commit()
            # Once commit has started, its outcome may be unknown on disconnect.
            committing = True
            await db.commit()
            await track_render(store, obj_key, committed=True)
        else:
            await db.flush()
    except BaseException:
        if not committing:
            await cleanup_orphan_storage_keys(store, uploaded_keys)
        raise

    if pending is not None and persisted_node is not None:
        try:
            from app.core import redis as redis_events

            await redis_events.publish_canvas_event(
                canvas_id,
                CanvasEvent(
                    type="canvas.patch",
                    canvas_id=canvas_id,
                    data={
                        "actor": "user",
                        "nodes": [serialize_node_for_sse(persisted_node)],
                        "edges": [serialize_edge_for_sse(e) for e in created_edges],
                    },
                ),
            )
            await acknowledge_sync(db, pending)
        except Exception:
            logging.getLogger(__name__).exception("Failed to publish rendered canvas %s", canvas_id)

    live_rev = _extract_node_timeline_revision(persisted_node.config) if persisted_node is not None else None
    return {
        "url": stored.public_url,
        "object_key": stored.object_key,
        "size_bytes": stored.size,
        "node": persisted_node,
        "node_id": persisted_node.id if persisted_node is not None else None,
        "edges": created_edges,
        "spec_overwritten": spec_overwritten,
        "target_deleted_fallback": target_deleted_fallback,
        "revision": live_rev,
    }


async def export_storyboard_rough_cut(
    *,
    db: AsyncSession,
    canvas: Canvas,
    payload: RoughCutExportRequest,
    requester_user_id: str,
    storage: StorageProvider | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Validate selected storyboard video/audio/BGM/subtitle nodes, stitch via FFmpeg, store MP4, and
    create/update node."""
    canvas_id = canvas.id
    store = storage or get_storage_provider()
    eff_save_mode = payload.effective_save_mode
    target_nid = (payload.target_node_id or "").strip() or None
    target_revision = None
    if eff_save_mode == "update_node":
        if not target_nid:
            raise HTTPException(status_code=400, detail="update_node 模式需要指定 target_node_id")
        target_existing = await db.get(CanvasNode, target_nid)
        if target_existing is None or target_existing.canvas_id != canvas_id:
            raise HTTPException(status_code=404, detail="目标成片节点不存在")
        target_revision = _extract_node_timeline_revision(target_existing.config) or 0
        if target_existing.node_type != "video":
            raise HTTPException(status_code=400, detail="目标节点不是视频节点")

    clean_vids = [str(vid).strip() for vid in payload.video_node_ids if str(vid).strip()]
    if not clean_vids:
        raise HTTPException(status_code=400, detail="请至少选择一个视频分镜节点")

    rows = list(
        (
            await db.scalars(
                select(CanvasNode).where(
                    CanvasNode.canvas_id == canvas_id,
                    CanvasNode.id.in_(list(dict.fromkeys(clean_vids))),
                )
            )
        ).all()
    )
    by_id = {n.id: n for n in rows}

    video_nodes: list[CanvasNode] = []
    for vid in clean_vids:
        vnode = by_id.get(vid)
        if vnode is None or vnode.node_type not in ("video", "image"):
            raise HTTPException(status_code=400, detail="所选节点不存在或不是当前画布的视频或图片节点")
        vout = dict(vnode.output or {})
        if not str(vout.get("url") or "").strip() or _is_svg_output(vout):
            raise HTTPException(status_code=400, detail=UNGENERATED_VIDEO_DETAIL)
        video_nodes.append(vnode)

    audio_node: CanvasNode | None = None
    if payload.audio_node_id and payload.audio_node_id.strip():
        aid = payload.audio_node_id.strip()
        audio_node = await db.get(CanvasNode, aid)
        if audio_node is None or audio_node.canvas_id != canvas_id or audio_node.node_type != "audio":
            raise HTTPException(status_code=400, detail="所选配音/配乐节点不存在或不是音频节点")
        if not str((audio_node.output or {}).get("url") or "").strip():
            raise HTTPException(status_code=400, detail="所选音频节点尚未生成音频文件")

    bgm_node: CanvasNode | None = None
    eff_bgm_node_id = payload.bgm_node_id or (payload.bgm_clip.node_id if payload.bgm_clip is not None else None)
    eff_bgm_url = payload.bgm_url or (payload.bgm_clip.url if payload.bgm_clip is not None else None)
    eff_bgm_vol_db = (
        payload.bgm_clip.volume_db
        if (payload.bgm_clip is not None and payload.bgm_volume_db == -12.0)
        else payload.bgm_volume_db
    )
    if eff_bgm_node_id and eff_bgm_node_id.strip():
        bid = eff_bgm_node_id.strip()
        bgm_node = await db.get(CanvasNode, bid)
        if bgm_node is None or bgm_node.canvas_id != canvas_id or bgm_node.node_type != "audio":
            raise HTTPException(status_code=400, detail="所选 BGM 节点不存在或不是音频节点")
        if not str((bgm_node.output or {}).get("url") or "").strip():
            raise HTTPException(status_code=400, detail="所选 BGM 节点尚未生成音频文件")

    raw_sub_text, subtitle_node = await resolve_subtitle_text_and_node(
        db,
        canvas_id=canvas_id,
        subtitle_node_id=payload.subtitle_node_id,
        subtitle_srt=payload.subtitle_srt,
    )

    # Snapshot plain node attributes before loading media & releasing idle read transaction
    video_node_ids_ordered = [vn.id for vn in video_nodes]
    video_meta_snapshots: list[tuple[str, str, str, int | None, float | None]] = [
        (
            vn.id,
            vn.node_type,
            vn.title or "",
            _extract_node_active_version(vn.output),
            None if vn.node_type == "image" else (_safe_finite_float((vn.output or {}).get("duration"), 0.0) or None),
        )
        for vn in video_nodes
    ]
    audio_meta_snapshot: tuple[str, str, int | None, float | None] | None = (
        (
            audio_node.id,
            audio_node.title or "",
            _extract_node_active_version(audio_node.output),
            _safe_finite_float((audio_node.output or {}).get("duration"), 0.0) or None,
        )
        if audio_node is not None
        else None
    )
    bgm_meta_snapshot: tuple[str, str, int | None, float | None] | None = (
        (
            bgm_node.id,
            bgm_node.title or "",
            _extract_node_active_version(bgm_node.output),
            _safe_finite_float((bgm_node.output or {}).get("duration"), 0.0) or None,
        )
        if bgm_node is not None
        else None
    )
    subtitle_node_id_ref = subtitle_node.id if subtitle_node is not None else None
    first_v_out = video_nodes[0].output or {}
    first_thumb_url = str(
        first_v_out.get("thumbnail_url")
        or (first_v_out.get("url") if video_nodes[0].node_type == "image" else "")
        or ""
    )
    fallback_pos_x = max(float(v.position_x) + float(v.width or 336.0) for v in video_nodes) + 120.0
    fallback_pos_y = sum(float(v.position_y) for v in video_nodes) / len(video_nodes)
    node_ratio_hints: list[str] = []
    node_dim_hints: list[tuple[int, int]] = []
    dim_hints_map: dict[str, tuple[int, int]] = {}
    for vn in video_nodes:
        v_out = dict(vn.output or {})
        v_params = dict((vn.config or {}).get("params") or {})
        r_hint = str(v_out.get("ratio") or v_params.get("ratio") or "").strip()
        if r_hint:
            node_ratio_hints.append(r_hint)
        ow = _safe_finite_float(v_out.get("width"), 0.0)
        oh = _safe_finite_float(v_out.get("height"), 0.0)
        if ow > 0 and oh > 0:
            dim_pair = (int(round(ow)), int(round(oh)))
            node_dim_hints.append(dim_pair)
            dim_hints_map[vn.id] = dim_pair

    bgm_url_clean = str(eff_bgm_url).strip() if (bgm_node is None and eff_bgm_url and str(eff_bgm_url).strip()) else ""
    bgm_authorized_internal = False
    if bgm_url_clean and is_internal_storage_url(bgm_url_clean, storage=store):
        bgm_obj_key = extract_storage_object_key(bgm_url_clean, storage=store)
        if not bgm_obj_key or not await is_storage_object_key_authorized(
            bgm_obj_key,
            db=db,
            requester_user_id=requester_user_id,
            canvas_id=canvas_id,
        ):
            raise HTTPException(status_code=403, detail="无权访问该内部存储 BGM 音频文件")
        bgm_authorized_internal = True

    # Pre-authorize all clip/audio/bgm storage object keys BEFORE releasing DB tx (BE-P0-1)
    preauth_keys: set[str] = set()
    checked_keys: dict[str, bool] = {}
    for media_nd in (
        *video_nodes,
        *([audio_node] if audio_node is not None else []),
        *([bgm_node] if bgm_node is not None else []),
    ):
        m_out = dict(media_nd.output or {})
        m_url = str(m_out.get("url") or "").strip()
        if not m_url or m_url.startswith("data:"):
            continue
        obj_key = _extract_storage_object_key(m_out, m_url, store)
        norm_key = normalize_storage_object_key(obj_key) if obj_key else None
        if not norm_key:
            continue
        if norm_key not in checked_keys:
            checked_keys[norm_key] = await _is_local_object_key_authorized(
                norm_key,
                node=media_nd,
                db=db,
                requester_user_id=requester_user_id,
            )
        if checked_keys[norm_key]:
            preauth_keys.add(norm_key)

    # Release idle read-only transaction BEFORE downloading up to 24 clips / FFmpeg / upload!
    if commit:
        await release_readonly_tx(db)

    cancel_token = SubprocessCancelToken()
    ctx_tok = activate_subprocess_cancel_token(cancel_token)
    try:
        with tempfile.TemporaryDirectory(prefix="lumen_rough_cut_") as tmpdir_str, ExitStack() as sources:

            async def load_source(source: CanvasNode):
                inline = str((source.output or {}).get("url") or "").strip().startswith("data:")
                media = await load_node_media(
                    source,
                    store,
                    max_inline_bytes=ROUGH_CUT_MAX_BYTES if inline else 1024 * 1024,
                    db=None,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=preauth_keys,
                    allow_temp_file=not inline,
                )
                if media is not None:
                    if media.is_temp_file:
                        sources.callback(media.cleanup)
                    if media.size > ROUGH_CUT_MAX_BYTES:
                        raise HTTPException(400, "媒体文件大小超出上限")
                return media

            try:
                tmpdir = Path(tmpdir_str)
                clip_paths: list[Path] = []

                for idx, vnode in enumerate(video_nodes):
                    media = await load_source(vnode)
                    if media is None or (media.local_path is None and not media.data):
                        raise HTTPException(
                            status_code=400,
                            detail=f"无法读取视频节点「{vnode.title or vnode.id}」的媒体文件",
                        )
                    if media.mime_type == "image/svg+xml":
                        raise HTTPException(status_code=400, detail=UNGENERATED_VIDEO_DETAIL)

                    if media.local_path is not None and media.local_path.is_file():
                        clip_paths.append(media.local_path)
                    else:
                        assert media.data is not None
                        fallback_ext = ".png" if vnode.node_type == "image" else ".mp4"
                        ext = mimetypes.guess_extension(media.mime_type) or fallback_ext
                        tmp_clip = tmpdir / f"src_clip_{idx:03d}{ext}"
                        await asyncio.to_thread(tmp_clip.write_bytes, media.data)
                        clip_paths.append(tmp_clip)

                audio_path: Path | None = None
                if audio_node is not None:
                    amedia = await load_source(audio_node)
                    if amedia is None or (amedia.local_path is None and not amedia.data):
                        raise HTTPException(
                            status_code=400,
                            detail=f"无法读取音频节点「{audio_node.title or audio_node.id}」的音频文件",
                        )
                    if amedia.local_path is not None and amedia.local_path.is_file():
                        audio_path = amedia.local_path
                    else:
                        assert amedia.data is not None
                        a_ext = mimetypes.guess_extension(amedia.mime_type) or ".wav"
                        tmp_aud = tmpdir / f"src_audio{a_ext}"
                        await asyncio.to_thread(tmp_aud.write_bytes, amedia.data)
                        audio_path = tmp_aud

                bgm_path: Path | None = None
                if bgm_node is not None:
                    bmedia = await load_source(bgm_node)
                    if bmedia is None or (bmedia.local_path is None and not bmedia.data):
                        raise HTTPException(
                            status_code=400,
                            detail=f"无法读取 BGM 节点「{bgm_node.title or bgm_node.id}」的音频文件",
                        )
                    if bmedia.local_path is not None and bmedia.local_path.is_file():
                        bgm_path = bmedia.local_path
                    else:
                        assert bmedia.data is not None
                        b_ext = mimetypes.guess_extension(bmedia.mime_type) or ".mp3"
                        tmp_bgm = tmpdir / f"src_bgm{b_ext}"
                        await asyncio.to_thread(tmp_bgm.write_bytes, bmedia.data)
                        bgm_path = tmp_bgm

                if bgm_path is None and bgm_url_clean:
                    try:
                        bgm_path = await load_studio_media_to_path(
                            bgm_url_clean,
                            tmpdir,
                            filename_prefix="src_bgm_url",
                            default_ext=".mp3",
                            storage=store,
                            max_bytes=ROUGH_CUT_MAX_BYTES,
                            authorized_internal=bgm_authorized_internal,
                        )
                    except Exception as exc:
                        raise HTTPException(status_code=400, detail=f"无法加载 BGM 链接：{exc}") from exc

                def _render_and_build_legacy_spec() -> tuple[bytes | Path, float, int, int, str, TimelineSpec]:
                    ff_exe = imageio_ffmpeg.get_ffmpeg_exe()
                    v_infos: list[MediaRefInfo] = []
                    has_image_clips = False
                    for (vid, vtype, vtitle, vver, vdur_hint), cp in zip(video_meta_snapshots, clip_paths, strict=True):
                        if vtype == "image":
                            has_image_clips = True
                            v_infos.append(
                                MediaRefInfo(
                                    node_id=vid,
                                    node_type="image",
                                    active_version=vver,
                                    duration_sec=None,
                                    has_media=True,
                                    title=vtitle,
                                )
                            )
                        else:
                            _, probed_d = _probe_clip_info_sync(ff_exe, cp)
                            eff_d = probed_d if probed_d > 0 else vdur_hint
                            v_infos.append(
                                MediaRefInfo(
                                    node_id=vid,
                                    node_type="video",
                                    active_version=vver,
                                    duration_sec=eff_d,
                                    has_media=True,
                                    title=vtitle,
                                )
                            )
                    a_info: MediaRefInfo | None = None
                    if audio_meta_snapshot is not None and audio_path is not None:
                        aid, atitle, aver, adur_hint = audio_meta_snapshot
                        probed_ad = probe_audio_duration_sync(ff_exe, audio_path)
                        a_info = MediaRefInfo(
                            node_id=aid,
                            node_type="audio",
                            active_version=aver,
                            duration_sec=probed_ad if probed_ad > 0 else adur_hint,
                            has_media=True,
                            title=atitle,
                        )
                    b_info: MediaRefInfo | None = None
                    if bgm_meta_snapshot is not None and bgm_path is not None:
                        bid, btitle, bver, bdur_hint = bgm_meta_snapshot
                        probed_bd = probe_audio_duration_sync(ff_exe, bgm_path)
                        b_info = MediaRefInfo(
                            node_id=bid,
                            node_type="audio",
                            active_version=bver,
                            duration_sec=probed_bd if probed_bd > 0 else bdur_hint,
                            has_media=True,
                            title=btitle,
                        )
                    built_spec = build_timeline_spec_from_legacy_request(
                        payload,
                        video_infos=v_infos,
                        audio_info=a_info,
                        bgm_info=b_info,
                        subtitle_text=raw_sub_text,
                        subtitle_node_id=subtitle_node_id_ref,
                    )
                    if has_image_clips:
                        from app.services.timeline_renderer import render_timeline_media_sync

                        media_paths_map: dict[str, Path] = {}
                        for (vid, _vtype, _vt, _vv, _vd), cp in zip(video_meta_snapshots, clip_paths, strict=True):
                            media_paths_map[vid] = cp
                        if a_info is not None and audio_path is not None:
                            media_paths_map[a_info.node_id] = audio_path
                        render_spec = built_spec
                        if b_info is not None and bgm_path is not None:
                            media_paths_map[b_info.node_id] = bgm_path
                        elif bgm_path is not None:
                            render_spec = built_spec.model_copy(deep=True)
                            render_spec.bgm = TimelineBgmSpec(
                                source_type="canvas_node",
                                node_id="__legacy_bgm_url__",
                                title="配乐",
                                volume_db=max(-36.0, min(0.0, float(eff_bgm_vol_db))),
                                fade_in_sec=0.0,
                            )
                            media_paths_map["__legacy_bgm_url__"] = bgm_path
                        tl_res = render_timeline_media_sync(
                            spec=render_spec,
                            media_paths=media_paths_map,
                            work_dir=tmpdir / "tl_work",
                            quality="final",
                            cancel_token=cancel_token,
                            node_dim_hints=dim_hints_map,
                        )
                        return (
                            tl_res.path,
                            tl_res.duration_sec,
                            tl_res.width,
                            tl_res.height,
                            tl_res.ratio,
                            built_spec,
                        )

                    mp4_b, tot_d, tw, th, res_ratio = render_rough_cut_media_sync(
                        return_path=True,
                        clip_paths=clip_paths,
                        audio_path=audio_path,
                        bgm_path=bgm_path,
                        bgm_volume_db=eff_bgm_vol_db,
                        raw_subtitle_text=raw_sub_text,
                        resolution=payload.resolution,
                        ratio=payload.ratio,
                        transition=payload.transition,
                        work_dir=tmpdir,
                        clip_audio_mode=payload.clip_audio_mode,
                        node_ratio_hints=node_ratio_hints,
                        node_dim_hints=node_dim_hints,
                    )
                    return mp4_b, tot_d, tw, th, res_ratio, built_spec

                try:
                    (
                        final_bytes,
                        total_dur,
                        target_w,
                        target_h,
                        resolved_ratio,
                        legacy_spec,
                    ) = await asyncio.to_thread(_render_and_build_legacy_spec)
                except subprocess.TimeoutExpired as exc:
                    raise HTTPException(status_code=504, detail="分镜粗剪合成超时，请减少片段数后重试") from exc
                except (RuntimeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                if cancel_token.has_active_procs():
                    await asyncio.to_thread(cancel_token.cancel_and_kill_all, 3.0)
                else:
                    cancel_token.cancel_and_kill_all(0.2)
            clean_title = (payload.title or "").strip()[:200] or "分镜粗剪成片"
            prompt_desc = f"分镜粗剪合成（共 {len(video_node_ids_ordered)} 镜 · {resolved_ratio}）"
            persisted = await persist_timeline_render_result(
                db=db,
                canvas_id=canvas_id,
                requester_user_id=requester_user_id,
                mp4_bytes=final_bytes,
                duration_sec=total_dur,
                width=target_w,
                height=target_h,
                ratio=resolved_ratio,
                spec=legacy_spec,
                save_mode=eff_save_mode,
                target_node_id=target_nid,
                base_revision=target_revision,
                title=clean_title,
                prompt_desc=prompt_desc,
                thumbnail_url_hint=first_thumb_url,
                fallback_pos=(fallback_pos_x, fallback_pos_y),
                object_category_suffix="rough_cuts",
                filename="rough_cut.mp4",
                summary_prefix="粗剪成片",
                storage=store,
                commit=commit,
                publish_sse=commit,
            )

    finally:
        reset_subprocess_cancel_token(ctx_tok)

    return {
        "url": persisted["url"],
        "node_id": persisted["node_id"],
        "clip_count": len(video_node_ids_ordered),
        "duration_seconds": round(total_dur, 2),
        "ratio": resolved_ratio,
        "width": target_w,
        "height": target_h,
        "size_bytes": persisted["size_bytes"],
    }
