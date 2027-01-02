"""Real FFmpeg video trim, multi-segment split, and UTF-8 SRT subtitle burn service (`imageio-ffmpeg`)."""

from __future__ import annotations

import asyncio
import io
import math
import mimetypes
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg
from fastapi import HTTPException
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import is_group_node
from app.agents.canvas_ops import (
    _compute_semantic_position,
    serialize_edge_for_sse,
    serialize_node_for_sse,
)
from app.agents.perception import (
    _extract_storage_object_key,
    _is_local_object_key_authorized,
    load_node_media,
)
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.core.media_versions import video_resolution_label
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode
from app.services.clip_range import valid_clip_span
from app.services.image_studio import (
    MAX_STUDIO_IMAGE_PIXELS,
    SubprocessCancelToken,
    activate_subprocess_cancel_token,
    reset_subprocess_cancel_token,
    run_ffmpeg_killable,
)
from app.services.studio_source import ExpectedSource, StudioSource, subtitle_text
from app.services.subtitle_preview import render_subtitle_frame
from app.services.subtitle_timing import SubtitleTimingError, has_timing, slice_timed_track, target_subtitles
from app.storage import StorageProvider, get_storage_provider
from app.storage.auth import normalize_storage_object_key
from app.storage.base import cleanup_orphan_storage_keys

VIDEO_CLIP_MAX_BYTES = 150 * 1024 * 1024
Image.MAX_IMAGE_PIXELS = MAX_STUDIO_IMAGE_PIXELS
UNGENERATED_CLIP_VIDEO_DETAIL = "所选视频节点尚未生成真实视频文件（MP4/MOV/WEBM），请先生成视频后再执行剪辑或压制字幕"
SUBTITLE_FORCE_STYLE = (
    "subtitles=subs.srt:charenc=UTF-8:force_style="
    "'Fontsize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H80000000,"
    "BorderStyle=3,Outline=1,Shadow=0,MarginV=22'"
)

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_STREAM_RE = re.compile(r"Stream #\d+:\d+[^:]*:\s*Video:([^\n]*)")
_VIDEO_DIM_RE = re.compile(r"\b(\d{2,5})x(\d{2,5})\b")
_DISPLAYMATRIX_ROT_RE = re.compile(r"displaymatrix:\s*rotation\s+of\s+(-?\d+(?:\.\d+)?)\s*degrees", re.IGNORECASE)
_ROTATE_TAG_RE = re.compile(r"\brotate\s*:\s*(-?\d+)\b", re.IGNORECASE)


class VideoClipSegmentSpec(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    start_sec: float = Field(..., ge=0.0)
    end_sec: float = Field(..., gt=0.0)
    title: str | None = Field(default=None, max_length=200)


class NodeVideoClipRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    mode: Literal["trim", "split", "burn_subtitles", "extract_audio"] = "trim"
    remove_audio: bool = Field(default=False, strict=True)
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float | None = Field(default=None, gt=0.0)
    split_count: int = Field(default=3, ge=2, le=8)
    segments: list[VideoClipSegmentSpec] | None = Field(default=None, max_length=16)
    preview_only: bool = False
    preview_frame_sec: float | None = Field(default=None, ge=0.0)
    subtitle_position: Literal["bottom", "top"] = "bottom"
    expected_subtitle_text: str | None = Field(default=None, max_length=50000)
    subtitle_node_id: str | None = None
    subtitle_srt: str | None = Field(default=None, max_length=50000)
    output_format: Literal["wav", "mp3"] = "wav"
    volume_gain_db: float = Field(default=0.0, ge=-20.0, le=20.0)
    normalize_loudness: bool = False
    save_to_canvas: bool = True
    expected_source: ExpectedSource | None = None


def is_svg_video_output(out: dict[str, Any]) -> bool:
    url = str(out.get("url") or "").strip().lower()
    mime = str(out.get("mime_type") or "").strip().lower()
    if mime == "image/svg+xml":
        return True
    clean_path = url.split("?", 1)[0]
    return clean_path.endswith(".svg") or url.startswith("data:image/svg+xml")


def _probe_video_details_sync(
    ffmpeg_exe: str, clip_path: Path
) -> tuple[bool, float, int | None, int | None, float | None]:
    """Return `(has_audio_stream, duration_seconds, width, height, fps)` (rotation-aware) via `ffmpeg -i`."""
    proc = run_ffmpeg_killable(
        [ffmpeg_exe, "-hide_banner", "-i", str(clip_path)],
        timeout=30,
    )
    stderr = proc.stderr or ""
    has_audio = bool(re.search(r"Stream #\d+:\d+.*Audio:", stderr))
    fps: float | None = None
    dur = 0.0
    m = _DURATION_RE.search(stderr)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    vw: int | None = None
    vh: int | None = None
    for rest in _VIDEO_STREAM_RE.findall(stderr):
        if "attached pic" in rest:
            continue
        dm = _VIDEO_DIM_RE.search(rest)
        if dm:
            w_val, h_val = int(dm.group(1)), int(dm.group(2))
            if w_val > 0 and h_val > 0:
                vw, vh = w_val, h_val
                rate = re.search(r",\s*(\d+(?:\.\d+)?)\s*fps\b", rest)
                if rate and 0 < float(rate.group(1)) <= 240:
                    fps = round(float(rate.group(1)), 3)
                break
    if vw and vh:
        rot_deg: float | None = None
        m_dm = _DISPLAYMATRIX_ROT_RE.search(stderr)
        if m_dm:
            try:
                rot_deg = float(m_dm.group(1))
            except ValueError:
                rot_deg = None
        if rot_deg is None:
            m_rt = _ROTATE_TAG_RE.search(stderr)
            if m_rt:
                try:
                    rot_deg = float(m_rt.group(1))
                except ValueError:
                    rot_deg = None
        if rot_deg is not None and int(round(abs(rot_deg))) % 180 == 90:
            vw, vh = vh, vw
    return has_audio, dur, vw, vh, fps


def _infer_ratio_from_dims(width: int | None, height: int | None) -> str | None:
    if not width or not height or width <= 0 or height <= 0:
        return None
    ar = float(width) / float(height)
    buckets = (
        ("16:9", 16.0 / 9.0),
        ("9:16", 9.0 / 16.0),
        ("1:1", 1.0),
        ("4:3", 4.0 / 3.0),
        ("3:4", 3.0 / 4.0),
        ("21:9", 21.0 / 9.0),
    )
    return min(buckets, key=lambda b: abs(b[1] - ar))[0]


def probe_video_stream_sync(ffmpeg_exe: str, clip_path: Path) -> tuple[bool, float]:
    """Return `(has_audio_stream, duration_seconds)` by inspecting `ffmpeg -i` stderr."""
    has_audio, dur, _, _, _ = _probe_video_details_sync(ffmpeg_exe, clip_path)
    return has_audio, dur


def _format_srt_timestamp(sec: float) -> str:
    clamped = max(0.0, float(sec))
    total_ms = int(round(clamped * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def build_normalized_srt(
    raw_text: str,
    total_duration: float,
    *,
    clip_start_sec: float = 0.0,
    clip_end_sec: float | None = None,
) -> str:
    """Normalize existing SRT timestamps (shifting by `-clip_start_sec` and dropping out-of-window cues
    when trimming) or auto-convert plain dialogue lines into UTF-8 SRT.
    """
    txt = target_subtitles(raw_text or "")
    if not txt:
        return ""
    if has_timing(txt):
        try:
            return slice_timed_track(
                txt,
                start=max(0.0, clip_start_sec),
                end=clip_end_sec,
                duration=clip_end_sec or total_duration,
                validate_duration=False,  # A trim window is shorter than the original track.
            )
        except SubtitleTimingError as exc:
            raise ValueError(str(exc)) from exc

    # Plain prose / dialogue lines -> auto-segment across `total_duration`
    raw_clauses = [
        ln.lstrip("#*- ").strip() for ln in txt.splitlines() if ln.strip() and not ln.strip().startswith("# ")
    ]
    if not raw_clauses:
        raw_clauses = [txt.lstrip("# ").strip()]

    clauses: list[str] = []
    for line in raw_clauses:
        if len(line) > 18 and len(raw_clauses) == 1:
            parts = [p.strip() for p in re.split(r"[。！？!?；;]+", line) if p.strip()]
            clauses.extend(parts or [line])
        else:
            clauses.append(line)

    clauses = [c for c in clauses if c]
    if not clauses:
        return ""

    dur_budget = max(0.2, float(total_duration or 4.0))
    weights = [max(1, len(c)) for c in clauses]
    weight_sum = sum(weights)
    cues: list[str] = []
    cursor = 0.0
    for idx, (clause, w) in enumerate(zip(clauses, weights, strict=False), start=1):
        if idx == len(clauses):
            end_t = dur_budget
        else:
            seg = dur_budget * (w / weight_sum)
            minimum = min(0.15, dur_budget / len(clauses))
            end_t = min(dur_budget - (len(clauses) - idx) * minimum, cursor + max(seg, minimum))
        cues.append(f"{idx}\n{_format_srt_timestamp(cursor)} --> {_format_srt_timestamp(end_t)}\n{clause}")
        cursor = end_t
    return "\n\n".join(cues) + "\n"


async def resolve_subtitle_text_and_node(
    db: AsyncSession,
    *,
    canvas_id: str,
    subtitle_node_id: str | None,
    subtitle_srt: str | None,
) -> tuple[str, CanvasNode | None]:
    """Resolve optional `subtitle_node_id` on `canvas_id` and return `(raw_subtitle_text, sub_node)`."""
    sub_node: CanvasNode | None = None
    if subtitle_node_id and subtitle_node_id.strip():
        sid = subtitle_node_id.strip()
        sub_node = await db.get(CanvasNode, sid)
        if sub_node is None or sub_node.canvas_id != canvas_id or is_group_node(sub_node):
            raise HTTPException(status_code=400, detail="所选字幕节点不存在或不在当前画布")

    explicit_srt = (subtitle_srt or "").strip()
    if explicit_srt:
        return explicit_srt, sub_node

    if sub_node is not None:
        return subtitle_text(sub_node), sub_node

    return "", None


def _extract_thumbnail_png_sync(ffmpeg_exe: str, video_path: Path, out_png: Path) -> bytes | None:
    for seek_ts in ("0.08", "0.00"):
        res = run_ffmpeg_killable(
            [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-ss",
                seek_ts,
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:-2",
                str(out_png),
            ],
            text=False,
            timeout=20,
        )
        if res.returncode == 0 and out_png.is_file() and out_png.stat().st_size > 0:
            return out_png.read_bytes()
    return None


def _run_video_clips_pipeline_sync(
    *,
    ffmpeg_exe: str,
    src_video_path: Path,
    has_audio: bool,
    clip_specs: list[tuple[float, float, str]],
    raw_subtitle_text: str,
    work_dir: Path,
    require_subtitles: bool = False,
    subtitle_position: str = "bottom",
    preview: dict[str, Any] | None = None,
    preview_frame_sec: float | None = None,
    through_eof: bool = False,
    output_meta: list[dict[str, Any]] | None = None,
) -> list[tuple[str, bytes, bytes | None, float]]:
    """Execute FFmpeg trim/split/subtitle-burn jobs inside `work_dir` (`cwd=work_dir`)."""
    outputs: list[tuple[str, bytes, bytes | None, float]] = []
    for idx, (st_sec, ed_sec, seg_title) in enumerate(clip_specs):
        st_sec, ed_sec = round(st_sec, 3), round(ed_sec, 3)
        seg_dur = max(0.2, ed_sec - st_sec)
        seg_dir = work_dir / f"seg_{idx:02d}"
        seg_dir.mkdir(parents=True, exist_ok=True)

        vf_parts = ["scale=trunc(iw/2)*2:trunc(ih/2)*2"]
        has_subtitles = False
        if raw_subtitle_text.strip():
            srt_body = build_normalized_srt(
                raw_subtitle_text,
                seg_dur,
                clip_start_sec=st_sec,
                clip_end_sec=ed_sec,
            )
            if srt_body.strip():
                (seg_dir / "subs.srt").write_text(srt_body, encoding="utf-8")
                # libass force_style uses legacy SSA alignment (6 = top center).
                vf_parts.append(
                    SUBTITLE_FORCE_STYLE.replace("MarginV=", "Alignment=6,MarginV=")
                    if subtitle_position == "top"
                    else SUBTITLE_FORCE_STYLE
                )
                has_subtitles = True

        if require_subtitles and not has_subtitles:
            raise ValueError("选段内没有可烧录的有效字幕。请检查字幕时间码或调整选段。")
        open_tail = through_eof and idx == len(clip_specs) - 1
        out_mp4 = seg_dir / f"clip_{idx:02d}.mp4"
        if has_subtitles:
            # Frame-accurate trim + PTS reset BEFORE burning `subs.srt` avoids `-ss` before `-i` keyframe drift!
            trim = f"trim=start={st_sec:.3f}" + ("" if open_tail else f":duration={seg_dur:.3f}")
            v_trim_prefix = f"{trim},setpts=PTS-STARTPTS"
            if preview is not None:
                preview["preview_bytes"], preview["frame_sec"] = render_subtitle_frame(
                    ffmpeg_exe,
                    src_video_path,
                    seg_dir,
                    trim,
                    vf_parts[0],
                    vf_parts[1],
                    st_sec,
                    seg_dur,
                    srt_body,
                    preview_frame_sec,
                )
                return []
            if has_audio:
                a_trim_expr = f"a{trim},asetpts=PTS-STARTPTS"
                fc_sub = f"[0:v]{v_trim_prefix},{','.join(vf_parts)}[vout];[0:a]{a_trim_expr}[aout]"
                cmd = [
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(src_video_path.resolve()),
                    "-filter_complex",
                    fc_sub,
                    "-map",
                    "[vout]",
                    "-map",
                    "[aout]",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "21",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-movflags",
                    "+faststart",
                    str(out_mp4.resolve()),
                ]
            else:
                cmd = [
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(src_video_path.resolve()),
                    "-vf",
                    f"{v_trim_prefix},{','.join(vf_parts)}",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "21",
                    "-pix_fmt",
                    "yuv420p",
                    "-an",
                    "-movflags",
                    "+faststart",
                    str(out_mp4.resolve()),
                ]
        else:
            cmd = [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-ss",
                f"{st_sec:.3f}",
                *([] if open_tail else ["-t", f"{seg_dur:.3f}"]),
                "-i",
                str(src_video_path.resolve()),
                "-vf",
                ",".join(vf_parts),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "21",
                "-pix_fmt",
                "yuv420p",
                *(["-c:a", "aac", "-b:a", "128k"] if has_audio else ["-an"]),
                "-movflags",
                "+faststart",
                str(out_mp4.resolve()),
            ]
        proc = run_ffmpeg_killable(
            cmd,
            cwd=str(seg_dir),
            timeout=180,
        )
        if proc.returncode != 0 or not out_mp4.is_file():
            err_tail = (proc.stderr or "").strip()[-320:]
            raise RuntimeError(f"FFmpeg 视频处理失败（片段 {idx + 1}）：{err_tail}")

        thumb_bytes = _extract_thumbnail_png_sync(ffmpeg_exe, out_mp4, seg_dir / "thumb.png")
        audio, probed_dur, width, height, fps = _probe_video_details_sync(ffmpeg_exe, out_mp4)
        if output_meta is not None:
            facts: dict[str, Any] = {"has_audio": audio}
            if has_subtitles:
                facts["subtitle_position"] = subtitle_position
            if width and height:
                facts.update(width=width, height=height, resolution=video_resolution_label(width, height))
            if fps:
                facts["fps"] = fps
            output_meta.append(facts)
        eff_dur = round(probed_dur if probed_dur > 0 else seg_dur, 2)
        outputs.append((seg_title, out_mp4.read_bytes(), thumb_bytes, eff_dur))

    return outputs


async def execute_node_video_clip(
    *,
    db: AsyncSession,
    node: CanvasNode,
    payload: NodeVideoClipRequest,
    requester_user_id: str,
    storage: StorageProvider | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Run lossless/clean H.264 FFmpeg `trim`, `split`, `burn_subtitles`, or `extract_audio` on a video CanvasNode."""
    if node.node_type != "video":
        raise HTTPException(status_code=400, detail="仅视频节点支持剪辑、拆条、字幕压制或提取音轨")
    if payload.remove_audio and (payload.mode != "trim" or payload.preview_only):
        raise HTTPException(status_code=400, detail="请在修剪中导出无音轨副本")

    vout = dict(node.output or {})
    if not str(vout.get("url") or "").strip() or is_svg_video_output(vout):
        raise HTTPException(status_code=400, detail=UNGENERATED_CLIP_VIDEO_DETAIL)

    node_id = node.id
    canvas_id = node.canvas_id
    base_node_title = (node.title or "视频").strip()[:140]
    node_pos_x = float(node.position_x)
    node_pos_y = float(node.position_y)
    node_width = float(node.width or 336.0)
    node_height = float(node.height or 189.0)
    vcfg = dict(node.config or {})
    vparams = dict(vcfg.get("params") or {}) if isinstance(vcfg.get("params"), dict) else {}
    vout_source_low = str(vout.get("source") or "").strip().lower()
    src_is_uploaded = bool(
        vout_source_low != "generated"
        and (
            vout.get("is_uploaded")
            or vout_source_low == "upload"
            or vcfg.get("is_uploaded")
            or str(vcfg.get("source") or "").strip().lower() == "upload"
            or vparams.get("is_uploaded")
            or str(vparams.get("source") or "").strip().lower() == "upload"
        )
    )
    src_explicit_ratio = str(vout.get("ratio") or vparams.get("ratio") or "").strip()
    src_explicit_res = str(vout.get("resolution") or vparams.get("resolution") or "").strip()
    src_ratio = src_explicit_ratio or "16:9"
    src_res = src_explicit_res or "720p"
    fallback_thumb = str(vout.get("thumbnail_url") or "")

    if payload.preview_only and (payload.save_to_canvas or payload.mode not in ("trim", "burn_subtitles")):
        raise HTTPException(422, "字幕预览仅适用于不写回的视频选段")
    preview: dict[str, Any] | None = {} if payload.preview_only else None
    raw_sub_text = ""
    sub_node = None
    sub_node_id: str | None = None
    if payload.mode != "extract_audio":
        raw_sub_text, sub_node = await resolve_subtitle_text_and_node(
            db,
            canvas_id=canvas_id,
            subtitle_node_id=payload.subtitle_node_id,
            subtitle_srt=payload.subtitle_srt,
        )
        sub_node_id = sub_node.id if sub_node is not None else None
        if payload.expected_subtitle_text is not None and payload.expected_subtitle_text != raw_sub_text:
            raise HTTPException(409, "字幕已更新，请重新选择")
        if (payload.preview_only or sub_node or payload.mode == "burn_subtitles") and not raw_sub_text.strip():
            raise HTTPException(
                status_code=400,
                detail="字幕压制模式需要提供非空的字幕文本或选择包含正文的字幕节点",
            )

    source = StudioSource.capture(node, payload.expected_source, sub_node)
    store = storage or get_storage_provider()
    # Pre-authorize storage object key BEFORE releasing read-only DB transaction
    preauth_keys: set[str] = set()
    raw_video_url = str(vout.get("url") or "").strip()
    if raw_video_url and not raw_video_url.startswith("data:"):
        obj_key = _extract_storage_object_key(vout, raw_video_url, store)
        norm_key = normalize_storage_object_key(obj_key) if obj_key else None
        if norm_key and await _is_local_object_key_authorized(
            norm_key,
            node=node,
            db=db,
            requester_user_id=requester_user_id,
        ):
            preauth_keys.add(norm_key)

    # Release idle read-only transaction before media download, FFmpeg & object storage upload
    # (commit preserves expire_on_commit=False for caller-held ORM instances)
    if commit:
        await release_readonly_tx(db)

    media = await load_node_media(
        node,
        store,
        max_inline_bytes=VIDEO_CLIP_MAX_BYTES,
        db=None,
        requester_user_id=requester_user_id,
        preauthorized_keys=preauth_keys,
    )
    if media is None or (media.local_path is None and not media.data):
        raise HTTPException(
            status_code=400,
            detail=f"无法读取视频节点「{base_node_title or node_id}」的视频文件",
        )
    if media.mime_type == "image/svg+xml":
        raise HTTPException(status_code=400, detail=UNGENERATED_CLIP_VIDEO_DETAIL)

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    extracted_audio_bytes: bytes = b""
    extracted_audio_dur: float = 0.0
    output_meta: list[dict[str, Any]] = []
    rendered_clips: list[tuple[str, bytes, bytes | None, float]] = []
    probed_src_w: int | None = None
    probed_src_h: int | None = None

    cancel_token = SubprocessCancelToken()
    ctx_tok = activate_subprocess_cancel_token(cancel_token)
    try:
        with tempfile.TemporaryDirectory(prefix="lumen_video_clip_") as tmpdir_str:
            try:
                tmpdir = Path(tmpdir_str)
                if media.local_path is not None and media.local_path.is_file():
                    src_path = media.local_path
                else:
                    assert media.data is not None
                    ext = mimetypes.guess_extension(media.mime_type) or ".mp4"
                    src_path = tmpdir / f"source{ext}"
                    await asyncio.to_thread(src_path.write_bytes, media.data)

                try:
                    if payload.mode == "extract_audio":
                        from app.services.audio_clip import _run_extract_audio_from_video_sync

                        extracted_audio_bytes, extracted_audio_dur = await asyncio.to_thread(
                            _run_extract_audio_from_video_sync,
                            ffmpeg_exe=ffmpeg_exe,
                            in_path=src_path,
                            start_sec=float(payload.start_sec or 0.0),
                            eff_end=float(payload.end_sec) if payload.end_sec is not None else None,
                            volume_gain_db=float(payload.volume_gain_db or 0.0),
                            normalize_loudness=bool(payload.normalize_loudness),
                            output_format=payload.output_format,
                            sample_rate=24000,
                            channels=1,
                            work_dir=tmpdir,
                        )
                    else:
                        has_audio, probed_total_dur, probed_src_w, probed_src_h, _ = await asyncio.to_thread(
                            _probe_video_details_sync, ffmpeg_exe, src_path
                        )
                        total_dur = (
                            probed_total_dur if probed_total_dur > 0 else max(1.0, float(vout.get("duration") or 5.0))
                        )

                        clip_specs: list[tuple[float, float, str]] = []
                        if payload.mode in ("trim", "burn_subtitles"):
                            st = max(0.0, float(payload.start_sec or 0.0))
                            ed = float(payload.end_sec) if payload.end_sec is not None else total_dur
                            if probed_total_dur > 0:
                                ed = min(ed, probed_total_dur)
                            if not valid_clip_span(st, ed):
                                raise HTTPException(
                                    status_code=400,
                                    detail="裁剪片段有效时长不能少于 0.2 秒，请检查起止时间范围",
                                )
                            suffix = "字幕成片" if payload.mode == "burn_subtitles" else "截取片段"
                            if payload.remove_audio:
                                suffix = "无音轨副本"
                            clip_specs.append((st, ed, f"{base_node_title} · {suffix}"[:200]))
                        else:
                            if payload.segments:
                                for idx, seg in enumerate(payload.segments):
                                    st = max(0.0, float(seg.start_sec))
                                    ed = float(seg.end_sec)
                                    if probed_total_dur > 0:
                                        ed = min(ed, probed_total_dur)
                                    if not valid_clip_span(st, ed):
                                        raise HTTPException(
                                            status_code=400,
                                            detail=f"第 {idx + 1} 段起止时间无效（有效时长至少 0.2 秒）",
                                        )
                                    seg_t = (seg.title or "").strip()[:200] or f"{base_node_title} · 片段 {idx + 1}"
                                    clip_specs.append((st, ed, seg_t[:200]))
                            else:
                                n_parts = int(payload.split_count)
                                if not valid_clip_span(0, total_dur, count=n_parts):
                                    raise HTTPException(
                                        status_code=400,
                                        detail="原视频时长过短，无法拆分为指定段数",
                                    )
                                step = total_dur / n_parts
                                for idx in range(n_parts):
                                    st = round(idx * step, 3)
                                    ed = round(total_dur if idx == n_parts - 1 else (idx + 1) * step, 3)
                                    clip_specs.append((st, ed, f"{base_node_title} · 片段 {idx + 1}"[:200]))

                        rendered_clips = await asyncio.to_thread(
                            _run_video_clips_pipeline_sync,
                            ffmpeg_exe=ffmpeg_exe,
                            src_video_path=src_path,
                            has_audio=has_audio and not payload.remove_audio,
                            clip_specs=clip_specs,
                            raw_subtitle_text=raw_sub_text,
                            require_subtitles=payload.preview_only
                            or payload.mode == "burn_subtitles"
                            or (payload.mode == "trim" and bool(raw_sub_text)),
                            subtitle_position=payload.subtitle_position,
                            preview=preview,
                            preview_frame_sec=payload.preview_frame_sec,
                            output_meta=output_meta,
                            through_eof=payload.end_sec is None and not payload.segments,
                            work_dir=tmpdir,
                        )
                except subprocess.TimeoutExpired as exc:
                    timeout_msg = (
                        "视频音轨提取超时，请缩短片段后重试"
                        if payload.mode == "extract_audio"
                        else "视频剪辑处理超时，请缩短片段后重试"
                    )
                    raise HTTPException(status_code=504, detail=timeout_msg) from exc
                except (RuntimeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                if cancel_token.has_active_procs():
                    await asyncio.to_thread(cancel_token.cancel_and_kill_all, 3.0)
                else:
                    cancel_token.cancel_and_kill_all(0.2)
    finally:
        reset_subprocess_cancel_token(ctx_tok)

    if preview is not None:
        if commit:
            await source.refresh(db, requester_user_id, write=False)
        return preview

    created_nodes: list[CanvasNode] = []
    created_edges: list[CanvasEdge] = []
    response_items: list[dict[str, Any]] = []
    now_iso = datetime.now(UTC).isoformat()

    is_personal_export = (not payload.save_to_canvas) and bool(requester_user_id)

    if payload.mode == "extract_audio":
        out_fmt = "mp3" if payload.output_format == "mp3" else "wav"
        out_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
        out_ext = f".{out_fmt}"
        audio_category = (
            f"users/{requester_user_id}/exports/audio_clips"
            if is_personal_export
            else f"canvas/{canvas_id}/audio_clips"
        )
        audio_title = f"{base_node_title} · 提取音轨"[:200]
        dur_round = round(extracted_audio_dur, 2)
        uploaded_keys: list[str] = []
        db_persisted = False
        new_audio_nid: str | None = None
        try:
            audio_key = store.build_object_key(
                category=audio_category,
                filename=f"extracted_audio{out_ext}",
                content_type=out_mime,
            )
            stored_audio = await store.put_bytes(extracted_audio_bytes, object_key=audio_key, content_type=out_mime)
            uploaded_keys.append(stored_audio.object_key)

            live_node = (
                await source.refresh(
                    db, requester_user_id, write=payload.save_to_canvas, allow_locked=payload.mode == "extract_audio"
                )
                if commit
                else await db.get(CanvasNode, node_id)
            )
            if live_node is not None:
                node_pos_x = float(live_node.position_x)
                node_pos_y = float(live_node.position_y)

            new_audio_nid = generate_id("nod") if payload.save_to_canvas else None
            asset = Asset(
                canvas_id=None if is_personal_export else canvas_id,
                media_type="audio",
                storage_provider=stored_audio.provider,
                object_key=stored_audio.object_key,
                public_url=stored_audio.public_url,
                thumbnail_url=stored_audio.public_url,
                mime_type=out_mime,
                file_size=stored_audio.size,
                meta={
                    "user_id": requester_user_id,
                    "source_node_id": None if is_personal_export else (new_audio_nid or node_id),
                    "extracted_from_node_id": node_id,
                    "operation": "提取音轨",
                    "origin_version": vout.get("active_version"),
                    "origin_node_id": node_id,
                    "title": audio_title,
                    "prompt": "视频音轨提取 (extract_audio)",
                    "purpose": "unknown",
                    **({"source": "upload", "is_uploaded": True} if src_is_uploaded else {}),
                    "duration": dur_round,
                    "saved": False,
                    **({"export_only": True} if is_personal_export else {}),
                },
            )
            db.add(asset)
            await db.flush()

            if payload.save_to_canvas and new_audio_nid is not None:
                all_cvs_nodes = list(
                    (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == canvas_id))).all()
                )
                if live_node is not None:
                    aud_pos_x, aud_pos_y = _compute_semantic_position(
                        placement="right_of",
                        anchor_node=live_node,
                        nodes=all_cvs_nodes,
                        selected_ids=[],
                        point_anchor=None,
                        viewport_rect=None,
                        node_w=300.0,
                        node_h=200.0,
                        modality="audio",
                    )
                else:
                    aud_pos_x = round(node_pos_x + 360.0, 1)
                    aud_pos_y = round(node_pos_y, 1)
                audio_entry: dict[str, Any] = {
                    "url": stored_audio.public_url,
                    "thumbnail_url": stored_audio.public_url,
                    "object_key": stored_audio.object_key,
                    "mime_type": out_mime,
                    "size_bytes": stored_audio.size,
                    "asset_id": asset.id,
                    "duration": dur_round,
                    "purpose": "unknown",
                    "source": "extract_audio",
                    "extracted_from_node_id": node_id,
                    "operation": "提取音轨",
                    "origin_version": vout.get("active_version"),
                    "origin_node_id": node_id,
                    **({"is_uploaded": True} if src_is_uploaded else {}),
                }
                audio_ver = {
                    "version": 1,
                    "prompt": audio_title,
                    "created_at": now_iso,
                    **audio_entry,
                }
                new_audio_nd = CanvasNode(
                    id=new_audio_nid,
                    canvas_id=canvas_id,
                    node_type="audio",
                    title=audio_title,
                    status="done",
                    execution_mode="manual",
                    position_x=aud_pos_x,
                    position_y=aud_pos_y,
                    width=300.0,
                    height=200.0,
                    config={
                        "prompt": audio_title,
                        "params": {
                            "format": out_fmt,
                            "purpose": "unknown",
                            "duration": max(1, round(extracted_audio_dur)),
                            **({"is_uploaded": True, "source": "upload"} if src_is_uploaded else {}),
                        },
                    },
                    output={
                        **audio_entry,
                        "active_version": 1,
                        "versions": [audio_ver],
                        "error": None,
                    },
                    summary=f"{audio_title} ({dur_round}s)",
                    version=1,
                )
                db.add(new_audio_nd)
                all_cvs_nodes.append(new_audio_nd)
                created_nodes.append(new_audio_nd)

                if live_node is not None:
                    ed = CanvasEdge(
                        id=generate_id("edg"),
                        canvas_id=canvas_id,
                        source_node_id=live_node.id,
                        target_node_id=new_audio_nid,
                        edge_meta={"relation": "derived"},
                    )
                    db.add(ed)
                    created_edges.append(ed)

            item_dict: dict[str, Any] = {
                "url": stored_audio.public_url,
                "thumbnail_url": stored_audio.public_url,
                "node_id": new_audio_nid,
                "node_type": "audio",
                "title": audio_title,
                "duration_seconds": dur_round,
                "size_bytes": stored_audio.size,
                "mime_type": out_mime,
            }
            response_items.append(item_dict)

            if commit:
                await db.commit()
            else:
                await db.flush()
            db_persisted = True
        except BaseException:
            if not db_persisted:
                await cleanup_orphan_storage_keys(store, uploaded_keys)
            raise

        if commit and created_nodes:
            try:
                from app.core.redis import publish_canvas_event

                await publish_canvas_event(
                    canvas_id,
                    CanvasEvent(
                        type="canvas.patch",
                        canvas_id=canvas_id,
                        data={
                            "actor": "user",
                            "nodes": [serialize_node_for_sse(n) for n in created_nodes],
                            "edges": [serialize_edge_for_sse(e) for e in created_edges],
                        },
                    ),
                )
            except Exception:
                pass

        return {
            "items": response_items,
            "node_id": new_audio_nid,
            "node_type": "audio",
            "url": stored_audio.public_url,
            "title": audio_title,
            "duration_seconds": dur_round,
            "size_bytes": stored_audio.size,
            "mime_type": out_mime,
        }

    clip_category = (
        f"users/{requester_user_id}/exports/video_clips" if is_personal_export else f"canvas/{canvas_id}/video_clips"
    )
    thumb_category = (
        f"users/{requester_user_id}/exports/video_clips/thumbs"
        if is_personal_export
        else f"canvas/{canvas_id}/video_clips/thumbs"
    )

    eff_out_w: int | None = (
        (probed_src_w // 2) * 2
        if probed_src_w and probed_src_w >= 2
        else (int(vout["width"]) if isinstance(vout.get("width"), int | float) and vout["width"] > 0 else None)
    )
    eff_out_h: int | None = (
        (probed_src_h // 2) * 2
        if probed_src_h and probed_src_h >= 2
        else (int(vout["height"]) if isinstance(vout.get("height"), int | float) and vout["height"] > 0 else None)
    )

    uploaded_keys = []
    db_persisted = False
    try:
        uploaded_clips: list[tuple[str, Any, str, float]] = []
        for idx, (seg_title, mp4_bytes, thumb_bytes, dur_sec) in enumerate(rendered_clips):
            mp4_key = store.build_object_key(
                category=clip_category,
                filename=f"clip_{idx + 1}.mp4",
                content_type="video/mp4",
            )
            stored_mp4 = await store.put_bytes(mp4_bytes, object_key=mp4_key, content_type="video/mp4")
            uploaded_keys.append(stored_mp4.object_key)

            thumb_url = fallback_thumb or stored_mp4.public_url
            if thumb_bytes:
                thumb_key = store.build_object_key(
                    category=thumb_category,
                    filename=f"clip_{idx + 1}.png",
                    content_type="image/png",
                )
                stored_thumb = await store.put_bytes(thumb_bytes, object_key=thumb_key, content_type="image/png")
                uploaded_keys.append(stored_thumb.object_key)
                thumb_url = stored_thumb.public_url

            uploaded_clips.append((seg_title, stored_mp4, thumb_url, dur_sec))

        live_node = (
            await source.refresh(
                db, requester_user_id, write=payload.save_to_canvas, allow_locked=payload.mode == "extract_audio"
            )
            if commit
            else await db.get(CanvasNode, node_id)
        )
        if live_node is not None:
            node_pos_x = float(live_node.position_x)
            node_pos_y = float(live_node.position_y)
            node_width = float(live_node.width or 336.0)
            node_height = float(live_node.height or 189.0)
        live_sub_node = await db.get(CanvasNode, sub_node_id) if sub_node_id is not None else None
        all_cvs_nodes_clip: list[CanvasNode] = (
            list((await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == canvas_id))).all())
            if payload.save_to_canvas
            else []
        )

        for idx, (seg_title, stored_mp4, thumb_url, dur_sec) in enumerate(uploaded_clips):
            media = output_meta[idx]
            width, height = media.get("width", eff_out_w), media.get("height", eff_out_h)
            eff_res = video_resolution_label(width, height) or src_res
            eff_ratio = _infer_ratio_from_dims(width, height) or src_ratio
            clip_meta = {
                "operation": "无音轨副本"
                if payload.remove_audio
                else {"split": "视频切分", "burn_subtitles": "字幕成片"}.get(payload.mode, "视频修剪"),
                "origin_node_id": node_id,
                "origin_version": vout.get("active_version"),
                "resolution": eff_res,
                "duration": dur_sec,
                **({"width": width, "height": height} if width and height else {}),
                **({"source": "upload", "is_uploaded": True} if src_is_uploaded else {}),
                **media,
            }
            new_nid = generate_id("nod") if payload.save_to_canvas else None
            asset = Asset(
                canvas_id=None if is_personal_export else canvas_id,
                media_type="video",
                storage_provider=stored_mp4.provider,
                object_key=stored_mp4.object_key,
                public_url=stored_mp4.public_url,
                thumbnail_url=thumb_url,
                mime_type="video/mp4",
                file_size=stored_mp4.size,
                meta={
                    "user_id": requester_user_id,
                    "source_node_id": None if is_personal_export else (new_nid or node_id),
                    "title": seg_title,
                    "prompt": f"视频剪辑 ({payload.mode})",
                    "saved": False,
                    **clip_meta,
                    **({"export_only": True} if is_personal_export else {}),
                },
            )
            db.add(asset)
            await db.flush()

            if payload.save_to_canvas and new_nid is not None:
                if live_node is not None:
                    pos_x, pos_y = _compute_semantic_position(
                        placement="right_of",
                        anchor_node=live_node,
                        nodes=all_cvs_nodes_clip,
                        selected_ids=[],
                        point_anchor=None,
                        viewport_rect=None,
                        node_w=node_width,
                        node_h=node_height,
                        modality="video",
                    )
                else:
                    pos_x = round(node_pos_x + 360.0, 1)
                    pos_y = round(node_pos_y + idx * 240.0, 1)
                base_entry: dict[str, Any] = {
                    "url": stored_mp4.public_url,
                    "thumbnail_url": thumb_url,
                    "object_key": stored_mp4.object_key,
                    "mime_type": "video/mp4",
                    "size_bytes": stored_mp4.size,
                    "asset_id": asset.id,
                    "ratio": eff_ratio,
                    **clip_meta,
                }
                ver_item = {
                    "version": 1,
                    "prompt": seg_title,
                    "created_at": now_iso,
                    **base_entry,
                }
                new_nd = CanvasNode(
                    id=new_nid,
                    canvas_id=canvas_id,
                    node_type="video",
                    title=seg_title,
                    status="done",
                    execution_mode="manual",
                    position_x=pos_x,
                    position_y=pos_y,
                    width=node_width,
                    height=node_height,
                    config={
                        "prompt": seg_title,
                        "params": {
                            "ratio": eff_ratio,
                            "resolution": eff_res,
                            "duration": max(4, round(dur_sec)),
                            **({"source": "upload", "is_uploaded": True} if src_is_uploaded else {}),
                        },
                    },
                    output={
                        **base_entry,
                        "active_version": 1,
                        "versions": [ver_item],
                        "error": None,
                    },
                    summary=f"{seg_title} ({dur_sec}s)",
                    version=1,
                )
                db.add(new_nd)
                all_cvs_nodes_clip.append(new_nd)
                created_nodes.append(new_nd)

                edge_src_ids: list[str] = []
                if live_node is not None:
                    edge_src_ids.append(live_node.id)
                if (
                    live_sub_node is not None
                    and live_sub_node.canvas_id == canvas_id
                    and live_sub_node.id not in edge_src_ids
                ):
                    edge_src_ids.append(live_sub_node.id)
                for s_id in edge_src_ids:
                    ed = CanvasEdge(
                        id=generate_id("edg"),
                        canvas_id=canvas_id,
                        source_node_id=s_id,
                        target_node_id=new_nid,
                    )
                    db.add(ed)
                    created_edges.append(ed)

            response_items.append(
                {
                    "url": stored_mp4.public_url,
                    "thumbnail_url": thumb_url,
                    "node_id": new_nid,
                    "title": seg_title,
                    "duration_seconds": dur_sec,
                    "size_bytes": stored_mp4.size,
                }
            )

        if commit:
            await db.commit()
        else:
            await db.flush()
        db_persisted = True
    except BaseException:
        if not db_persisted:
            await cleanup_orphan_storage_keys(store, uploaded_keys)
        raise

    if commit and created_nodes:
        try:
            from app.core.redis import publish_canvas_event

            await publish_canvas_event(
                canvas_id,
                CanvasEvent(
                    type="canvas.patch",
                    canvas_id=canvas_id,
                    data={
                        "actor": "user",
                        "nodes": [serialize_node_for_sse(n) for n in created_nodes],
                        "edges": [serialize_edge_for_sse(e) for e in created_edges],
                    },
                ),
            )
        except Exception:
            pass

    return {"items": response_items}


def _score_gray_thumbnail_sharpness(mv: memoryview, width: int, height: int) -> float:
    """Compute edge gradient sharpness with center-luma sanity penalty against black/flash frames."""
    gx = 0
    gy = 0
    nx = 0
    ny = 0
    for r in range(0, height, 2):
        row_off = r * width
        for c in range(0, width - 1, 2):
            idx = row_off + c
            gx += abs(mv[idx + 1] - mv[idx])
            nx += 1
    for r in range(0, height - 1, 2):
        row_off = r * width
        next_off = (r + 1) * width
        for c in range(0, width, 2):
            gy += abs(mv[next_off + c] - mv[row_off + c])
            ny += 1
    mean_grad = 0.5 * ((gx / max(1, nx)) + (gy / max(1, ny)))

    r0, r1 = height // 4, (3 * height) // 4
    c0, c1 = width // 4, (3 * width) // 4
    c_sum = 0
    c_cnt = 0
    for r in range(r0, r1, 2):
        row_off = r * width
        for c in range(c0, c1, 2):
            c_sum += mv[row_off + c]
            c_cnt += 1
    center_luma = c_sum / max(1, c_cnt)

    if center_luma < 10.0 or center_luma > 245.0:
        return mean_grad * 0.05 - 50.0
    if center_luma < 22.0 or center_luma > 234.0:
        return mean_grad * 0.55
    return mean_grad


def select_sharpest_frame_timestamp_sync(
    video_path: str | Path,
    target_sec: float,
    *,
    duration_sec: float | None = None,
    window_sec: float = 0.8,
    samples: int = 5,
) -> float:
    """Sample `samples` 160px-wide grayscale thumbnails around `target_sec` via a single fast FFmpeg
    `rawvideo` `gray` pipe and return the sharpest non-black/non-flash timestamp."""
    raw_t = float(target_sec if target_sec is not None else 0.0)
    safe_target = max(0.0, raw_t if math.isfinite(raw_t) else 0.0)
    try:
        vpath = Path(video_path)
        if not vpath.is_file():
            return safe_target
        n_samples = int(samples) if samples is not None else 5
        win = float(window_sec) if window_sec is not None else 0.8
        if n_samples <= 1 or not math.isfinite(win) or win <= 0.02:
            return safe_target
        n_samples = min(16, max(2, n_samples))

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        if duration_sec is not None and math.isfinite(float(duration_sec)) and float(duration_sec) > 0:
            dur = float(duration_sec)
        else:
            _, dur = probe_video_stream_sync(ffmpeg_exe, vpath)

        half = win * 0.5
        lo = max(0.0, safe_target - half)
        if dur > 0.05:
            hi = min(max(0.0, dur - 0.05), safe_target + half)
        else:
            hi = safe_target + half
        if hi <= lo + 0.015:
            return round(max(0.0, min(hi, safe_target)) if hi >= 0 else safe_target, 3)

        cands = [lo + (hi - lo) * i / (n_samples - 1) for i in range(n_samples)]
        step = (hi - lo) / (n_samples - 1)
        eff_fps = 1.0 / step
        thumb_w, thumb_h = 160, 90
        frame_bytes = thumb_w * thumb_h
        vf = (
            f"fps={eff_fps:.6f}:start_time={-0.5 * step:.6f}:round=near,"
            f"scale={thumb_w}:{thumb_h}:flags=fast_bilinear,format=gray"
        )
        proc = run_ffmpeg_killable(
            [
                ffmpeg_exe,
                "-hide_banner",
                "-nostats",
                "-an",
                "-threads",
                "2",
                "-ss",
                f"{lo:.4f}",
                "-t",
                f"{(hi - lo) + step * 0.65:.4f}",
                "-i",
                str(vpath),
                "-vf",
                vf,
                "-frames:v",
                str(n_samples),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            text=False,
            timeout=15,
        )
        raw_out = proc.stdout if isinstance(proc.stdout, bytes | bytearray) else b""
        got = min(n_samples, len(raw_out) // frame_bytes)
        if got <= 0:
            return safe_target

        best_ts = safe_target
        best_score = float("-inf")
        mv_all = memoryview(raw_out)
        for idx in range(got):
            frame_mv = mv_all[idx * frame_bytes : (idx + 1) * frame_bytes]
            cand_ts = cands[idx]
            score = _score_gray_thumbnail_sharpness(frame_mv, thumb_w, thumb_h) - (0.02 * abs(cand_ts - safe_target))
            if score > best_score:
                best_score = score
                best_ts = cand_ts
        return round(best_ts, 3)
    except Exception:
        return safe_target


def extract_video_frame_sync(
    video_path: str | Path,
    *,
    which: Literal["first", "last", "timestamp", "before"] = "last",
    timestamp_sec: float | None = None,
    smart_sharp: bool = True,
    exact: bool = False,
    window_sec: float = 0.8,
    samples: int = 5,
    sample_info: dict | None = None,
) -> tuple[bytes, int, int]:
    """Extract a crisp native-resolution PNG frame (`first`, `last`, or `timestamp`) via FFmpeg,
    optionally refining the timestamp via `select_sharpest_frame_timestamp_sync` when `smart_sharp`
    is enabled and `exact` is False."""
    vpath = Path(video_path)
    if not vpath.is_file():
        raise ValueError("视频源文件不存在，无法抽帧")

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    _, duration = probe_video_stream_sync(ffmpeg_exe, vpath)
    if exact or which == "before":
        from app.services.video_evidence import extract_presented_frame

        if which not in ("first", "last", "timestamp", "before") or (which in ("timestamp", "before")) != (
            timestamp_sec is not None
        ):
            raise ValueError("精确取帧位置缺失或冲突。")
        if timestamp_sec is not None and (
            isinstance(timestamp_sec, bool)
            or not isinstance(timestamp_sec, (int, float))
            or not math.isfinite(timestamp_sec)
            or timestamp_sec < 0
            or (duration > 0 and timestamp_sec >= duration)
        ):
            raise ValueError("取帧时间缺失或超出视频时长。")
        with tempfile.TemporaryDirectory(prefix="lumen_exact_") as tmp:
            out = Path(tmp) / "frame.png"
            info = extract_presented_frame(ffmpeg_exe, vpath, which, timestamp_sec, duration, out)
            raw = out.read_bytes()
            Image.MAX_IMAGE_PIXELS = MAX_STUDIO_IMAGE_PIXELS
            with Image.open(io.BytesIO(raw)) as im:
                if im.width * im.height > MAX_STUDIO_IMAGE_PIXELS:
                    raise ValueError("源帧尺寸超过可处理上限。")
                im.verify()
                if sample_info is not None:
                    sample_info.update(info)
                return raw, im.width, im.height
    use_smart = bool(smart_sharp)

    attempts: list[list[str]] = []
    resolved = str(vpath.resolve())
    if which == "first":
        base_ts = 0.0
        if use_smart and duration > 0.15:
            best_ts = select_sharpest_frame_timestamp_sync(
                vpath,
                base_ts,
                duration_sec=duration,
                window_sec=window_sec,
                samples=samples,
            )
            attempts.append(["-ss", f"{best_ts:.3f}", "-i", resolved])
        if not attempts or abs(best_ts) > 1e-4:
            attempts.append(["-ss", "0.000", "-i", resolved])
    elif which == "timestamp" or (timestamp_sec is not None and which != "last"):
        raw_ts = float(timestamp_sec) if (timestamp_sec is not None and math.isfinite(float(timestamp_sec))) else 0.0
        ts = max(0.0, raw_ts)
        if duration > 0.0:
            ts = min(ts, max(0.0, duration - 0.05))
        eff_ts = (
            select_sharpest_frame_timestamp_sync(
                vpath,
                ts,
                duration_sec=duration,
                window_sec=window_sec,
                samples=samples,
            )
            if (use_smart and duration > 0.15)
            else ts
        )
        attempts.append(["-ss", f"{eff_ts:.3f}", "-i", resolved])
        if abs(eff_ts - ts) > 1e-3:
            attempts.append(["-ss", f"{ts:.3f}", "-i", resolved])
        attempts.append(["-sseof", "-0.1", "-i", resolved])
    else:
        if duration > 0.0:
            seek_last = max(0.0, duration - 0.08)
            eff_last = (
                select_sharpest_frame_timestamp_sync(
                    vpath,
                    seek_last,
                    duration_sec=duration,
                    window_sec=window_sec,
                    samples=samples,
                )
                if (use_smart and duration > 0.15)
                else seek_last
            )
            attempts.append(["-ss", f"{eff_last:.3f}", "-i", resolved])
            if abs(eff_last - seek_last) > 1e-3:
                attempts.append(["-ss", f"{seek_last:.3f}", "-i", resolved])
        attempts.append(["-sseof", "-0.1", "-i", resolved])
        if duration > 0.25:
            attempts.append(["-ss", f"{max(0.0, duration - 0.25):.3f}", "-i", resolved])
        attempts.append(["-ss", "0.000", "-i", resolved])

    last_err = ""
    with tempfile.TemporaryDirectory(prefix="lumen_vframe_") as tmp_str:
        tmp_dir = Path(tmp_str)
        for a_idx, input_args in enumerate(attempts):
            out_png = tmp_dir / f"frame_{a_idx}.png"
            proc = run_ffmpeg_killable(
                [
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    *input_args,
                    "-frames:v",
                    "1",
                    "-f",
                    "image2",
                    "-vcodec",
                    "png",
                    str(out_png.resolve()),
                ],
                timeout=45,
            )
            if proc.returncode == 0 and out_png.is_file() and out_png.stat().st_size > 0:
                png_bytes = out_png.read_bytes()
                Image.MAX_IMAGE_PIXELS = MAX_STUDIO_IMAGE_PIXELS
                with Image.open(io.BytesIO(png_bytes)) as im:
                    w, h = im.width, im.height
                return png_bytes, w, h
            last_err = (proc.stderr or "").strip()[-280:]

    raise RuntimeError(f"FFmpeg 视频抽帧失败 ({which})：{last_err or '未生成有效图像帧'}")
