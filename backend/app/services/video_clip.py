"""Real FFmpeg video trim, multi-segment split, and UTF-8 SRT subtitle burn service (`imageio-ffmpeg`)."""

from __future__ import annotations

import asyncio
import mimetypes
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import is_group_node
from app.agents.canvas_ops import serialize_edge_for_sse, serialize_node_for_sse
from app.agents.perception import (
    _extract_storage_object_key,
    _is_local_object_key_authorized,
    load_node_media,
)
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode
from app.services.image_studio import (
    SubprocessCancelToken,
    activate_subprocess_cancel_token,
    reset_subprocess_cancel_token,
    run_ffmpeg_killable,
)
from app.storage import StorageProvider, get_storage_provider
from app.storage.auth import normalize_storage_object_key
from app.storage.base import cleanup_orphan_storage_keys

VIDEO_CLIP_MAX_BYTES = 150 * 1024 * 1024
UNGENERATED_CLIP_VIDEO_DETAIL = (
    "所选视频节点尚未生成真实视频文件（MP4/MOV/WEBM），请先生成视频后再执行剪辑或压制字幕"
)
SUBTITLE_FORCE_STYLE = (
    "subtitles=subs.srt:charenc=UTF-8:force_style="
    "'Fontsize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H80000000,"
    "BorderStyle=3,Outline=1,Shadow=0,MarginV=22'"
)

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_HMS_DOT_RE = re.compile(r"(\d{2}:\d{2}:\d{2})[.,](\d{1,3})")
_MS_ARROW_RE = re.compile(
    r"(?<![:\d])(\d{2}:\d{2})[.,](\d{1,3})(\s*-->\s*)(?:(\d{2}:\d{2}:\d{2})|(\d{2}:\d{2}))[.,](\d{1,3})"
)
_SRT_TIMELINE_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


class VideoClipSegmentSpec(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    start_sec: float = Field(..., ge=0.0)
    end_sec: float = Field(..., gt=0.0)
    title: str | None = Field(default=None, max_length=200)


class NodeVideoClipRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    mode: Literal["trim", "split", "burn_subtitles"] = "trim"
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float | None = Field(default=None, gt=0.0)
    split_count: int = Field(default=3, ge=2, le=8)
    segments: list[VideoClipSegmentSpec] | None = Field(default=None, max_length=16)
    subtitle_node_id: str | None = None
    subtitle_srt: str | None = Field(default=None, max_length=50000)
    save_to_canvas: bool = True


def is_svg_video_output(out: dict[str, Any]) -> bool:
    url = str(out.get("url") or "").strip().lower()
    mime = str(out.get("mime_type") or "").strip().lower()
    if mime == "image/svg+xml":
        return True
    clean_path = url.split("?", 1)[0]
    return clean_path.endswith(".svg") or url.startswith("data:image/svg+xml")


def probe_video_stream_sync(ffmpeg_exe: str, clip_path: Path) -> tuple[bool, float]:
    """Return `(has_audio_stream, duration_seconds)` by inspecting `ffmpeg -i` stderr."""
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
    txt = (raw_text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    txt = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", txt)
    txt = re.sub(r"\s*```$", "", txt).strip()
    if not txt:
        return ""

    # Bilingual dubbing subtitle markdown contains both target & source SRT sections with identical
    # timestamps; extract only the target-language section so burned captions never overlap!
    tgt_section_match = re.search(
        r"(?:^|\n)##\s*目标语言字幕\s*\n(.*?)(?=\n##\s+|$)",
        txt,
        flags=re.DOTALL,
    )
    if tgt_section_match is not None:
        extracted_tgt = tgt_section_match.group(1).strip()
        extracted_tgt = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", extracted_tgt)
        extracted_tgt = re.sub(r"\s*```$", "", extracted_tgt).strip()
        if extracted_tgt:
            txt = extracted_tgt

    if "-->" in txt:
        raw_lines = txt.splitlines()
        cleaned_lines: list[str] = []
        seen_cue = False
        for ln in raw_lines:
            stripped = ln.strip()
            if not seen_cue and stripped.startswith("#"):
                continue
            if "-->" in stripped or stripped.isdigit():
                seen_cue = True
            cleaned_lines.append(ln)
        joined = "\n".join(cleaned_lines).strip()

        def _fix_short_arrow(match: re.Match[str]) -> str:
            s_mmss, s_ms, arrow, e_hms, e_mmss, e_ms = match.groups()
            s_full = f"00:{s_mmss},{s_ms.ljust(3, '0')[:3]}"
            e_base = e_hms or f"00:{e_mmss}"
            e_full = f"{e_base},{e_ms.ljust(3, '0')[:3]}"
            return f"{s_full}{arrow}{e_full}"

        joined = _MS_ARROW_RE.sub(_fix_short_arrow, joined)
        joined = _HMS_DOT_RE.sub(
            lambda m: f"{m.group(1)},{m.group(2).ljust(3, '0')[:3]}",
            joined,
        )
        blocks = [b.strip() for b in re.split(r"\n\s*\n", joined) if b.strip()]
        normalized_blocks: list[str] = []
        has_window = clip_start_sec > 0.0 or clip_end_sec is not None
        win_st = max(0.0, float(clip_start_sec or 0.0))
        win_ed = (
            float(clip_end_sec)
            if clip_end_sec is not None
            else (win_st + max(0.2, float(total_duration or 0.0)))
        )
        win_dur = max(0.2, win_ed - win_st)
        cue_idx = 1
        for blk in blocks:
            b_lines = [x.strip() for x in blk.splitlines() if x.strip()]
            if not b_lines:
                continue
            arrow_pos = next((i for i, l_str in enumerate(b_lines) if "-->" in l_str), -1)
            if arrow_pos == -1:
                continue
            ts_line = b_lines[arrow_pos]
            body_lines = b_lines[arrow_pos + 1 :]
            if not body_lines:
                continue
            if has_window:
                tm = _SRT_TIMELINE_RE.search(ts_line)
                if tm is not None:
                    ms1 = tm.group(4).ljust(3, "0")[:3]
                    ms2 = tm.group(8).ljust(3, "0")[:3]
                    c_start = (
                        int(tm.group(1)) * 3600
                        + int(tm.group(2)) * 60
                        + int(tm.group(3))
                        + int(ms1) / 1000.0
                    )
                    c_end = (
                        int(tm.group(5)) * 3600
                        + int(tm.group(6)) * 60
                        + int(tm.group(7))
                        + int(ms2) / 1000.0
                    )
                    if c_end <= win_st + 1e-3 or c_start >= win_ed - 1e-3:
                        continue
                    shifted_st = max(0.0, c_start - win_st)
                    shifted_ed = min(win_dur, c_end - win_st)
                    if shifted_ed <= shifted_st + 0.02:
                        continue
                    ts_line = f"{_format_srt_timestamp(shifted_st)} --> {_format_srt_timestamp(shifted_ed)}"
            normalized_blocks.append("\n".join([str(cue_idx), ts_line, *body_lines]))
            cue_idx += 1
        if normalized_blocks:
            return "\n\n".join(normalized_blocks) + "\n"
        if has_window:
            # All timed cues fell outside `[win_st, win_ed]`; return empty SRT rather than re-segmenting!
            return ""

    # Plain prose / dialogue lines -> auto-segment across `total_duration`
    raw_clauses = [
        ln.lstrip("#*- ").strip()
        for ln in txt.splitlines()
        if ln.strip() and not ln.strip().startswith("# ")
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

    clauses = [c for c in clauses if c][:60]
    if not clauses:
        return ""

    dur_budget = max(0.4, float(total_duration or 4.0))
    weights = [max(1, len(c)) for c in clauses]
    weight_sum = sum(weights)
    cues: list[str] = []
    cursor = 0.0
    for idx, (clause, w) in enumerate(zip(clauses, weights, strict=False), start=1):
        if idx == len(clauses):
            end_t = dur_budget
        else:
            seg = dur_budget * (w / weight_sum)
            end_t = min(dur_budget, max(cursor + 0.15, cursor + seg))
        cues.append(
            f"{idx}\n{_format_srt_timestamp(cursor)} --> {_format_srt_timestamp(end_t)}\n{clause}"
        )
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
        s_out = dict(sub_node.output or {})
        s_cfg = dict(sub_node.config or {})
        node_txt = str(s_out.get("text") or s_cfg.get("prompt") or "").strip()
        return node_txt, sub_node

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
) -> list[tuple[str, bytes, bytes | None, float]]:
    """Execute FFmpeg trim/split/subtitle-burn jobs inside `work_dir` (`cwd=work_dir`)."""
    outputs: list[tuple[str, bytes, bytes | None, float]] = []
    for idx, (st_sec, ed_sec, seg_title) in enumerate(clip_specs):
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
                vf_parts.append(SUBTITLE_FORCE_STYLE)
                has_subtitles = True

        out_mp4 = seg_dir / f"clip_{idx:02d}.mp4"
        if has_subtitles:
            # Frame-accurate trim + PTS reset BEFORE burning `subs.srt` avoids `-ss` before `-i` keyframe drift!
            v_trim_prefix = (
                f"trim=start={st_sec:.3f}:duration={seg_dur:.3f},setpts=PTS-STARTPTS"
                if st_sec > 0.001
                else f"trim=duration={seg_dur:.3f},setpts=PTS-STARTPTS"
            )
            if has_audio:
                a_trim_expr = (
                    f"atrim=start={st_sec:.3f}:duration={seg_dur:.3f},asetpts=PTS-STARTPTS"
                    if st_sec > 0.001
                    else f"atrim=duration={seg_dur:.3f},asetpts=PTS-STARTPTS"
                )
                fc_sub = (
                    f"[0:v]{v_trim_prefix},{','.join(vf_parts)}[vout];"
                    f"[0:a]{a_trim_expr}[aout]"
                )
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
                "-t",
                f"{seg_dur:.3f}",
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
        _, probed_dur = probe_video_stream_sync(ffmpeg_exe, out_mp4)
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
    """Run lossless/clean H.264 FFmpeg `trim`, `split`, or `burn_subtitles` on a video CanvasNode."""
    if node.node_type != "video":
        raise HTTPException(status_code=400, detail="仅视频节点支持剪辑、拆条或字幕压制")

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
    src_ratio = str(vout.get("ratio") or (node.config or {}).get("params", {}).get("ratio") or "16:9")
    src_res = str(
        vout.get("resolution") or (node.config or {}).get("params", {}).get("resolution") or "720p"
    )
    fallback_thumb = str(vout.get("thumbnail_url") or "")

    raw_sub_text, sub_node = await resolve_subtitle_text_and_node(
        db,
        canvas_id=canvas_id,
        subtitle_node_id=payload.subtitle_node_id,
        subtitle_srt=payload.subtitle_srt,
    )
    sub_node_id = sub_node.id if sub_node is not None else None
    if payload.mode == "burn_subtitles" and not raw_sub_text.strip():
        raise HTTPException(
            status_code=400,
            detail="字幕压制模式需要提供非空的字幕文本或选择包含正文的字幕节点",
        )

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
                    has_audio, probed_total_dur = await asyncio.to_thread(
                        probe_video_stream_sync, ffmpeg_exe, src_path
                    )
                    total_dur = (
                        probed_total_dur
                        if probed_total_dur > 0
                        else max(1.0, float(vout.get("duration") or 5.0))
                    )

                    clip_specs: list[tuple[float, float, str]] = []
                    if payload.mode in ("trim", "burn_subtitles"):
                        st = max(0.0, float(payload.start_sec or 0.0))
                        ed = float(payload.end_sec) if payload.end_sec is not None else total_dur
                        if probed_total_dur > 0:
                            ed = min(ed, probed_total_dur)
                        if ed - st < 0.2:
                            raise HTTPException(
                                status_code=400,
                                detail="裁剪片段有效时长不能少于 0.2 秒，请检查起止时间范围",
                            )
                        suffix = "字幕成片" if payload.mode == "burn_subtitles" else "截取片段"
                        clip_specs.append((st, ed, f"{base_node_title} · {suffix}"[:200]))
                    else:
                        if payload.segments:
                            for idx, seg in enumerate(payload.segments):
                                st = max(0.0, float(seg.start_sec))
                                ed = float(seg.end_sec)
                                if probed_total_dur > 0:
                                    ed = min(ed, probed_total_dur)
                                if ed - st < 0.2:
                                    raise HTTPException(
                                        status_code=400,
                                        detail=f"第 {idx + 1} 段起止时间无效（有效时长至少 0.2 秒）",
                                    )
                                seg_t = (
                                    (seg.title or "").strip()[:200]
                                    or f"{base_node_title} · 片段 {idx + 1}"
                                )
                                clip_specs.append((st, ed, seg_t[:200]))
                        else:
                            n_parts = int(payload.split_count)
                            if total_dur < n_parts * 0.2:
                                raise HTTPException(
                                    status_code=400,
                                    detail="原视频时长过短，无法拆分为指定段数",
                                )
                            step = total_dur / n_parts
                            for idx in range(n_parts):
                                st = round(idx * step, 3)
                                ed = round(
                                    total_dur if idx == n_parts - 1 else (idx + 1) * step, 3
                                )
                                clip_specs.append(
                                    (st, ed, f"{base_node_title} · 片段 {idx + 1}"[:200])
                                )

                    rendered_clips = await asyncio.to_thread(
                        _run_video_clips_pipeline_sync,
                        ffmpeg_exe=ffmpeg_exe,
                        src_video_path=src_path,
                        has_audio=has_audio,
                        clip_specs=clip_specs,
                        raw_subtitle_text=raw_sub_text,
                        work_dir=tmpdir,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise HTTPException(
                        status_code=504, detail="视频剪辑处理超时，请缩短片段后重试"
                    ) from exc
                except RuntimeError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                if cancel_token.has_active_procs():
                    await asyncio.to_thread(cancel_token.cancel_and_kill_all, 3.0)
                else:
                    cancel_token.cancel_and_kill_all(0.2)
    finally:
        reset_subprocess_cancel_token(ctx_tok)

    created_nodes: list[CanvasNode] = []
    created_edges: list[CanvasEdge] = []
    response_items: list[dict[str, Any]] = []
    now_iso = datetime.now(UTC).isoformat()

    is_personal_export = (not payload.save_to_canvas) and bool(requester_user_id)
    clip_category = (
        f"users/{requester_user_id}/exports/video_clips"
        if is_personal_export
        else f"canvas/{canvas_id}/video_clips"
    )
    thumb_category = (
        f"users/{requester_user_id}/exports/video_clips/thumbs"
        if is_personal_export
        else f"canvas/{canvas_id}/video_clips/thumbs"
    )

    uploaded_keys: list[str] = []
    db_persisted = False
    try:
        uploaded_clips: list[tuple[str, Any, str, float]] = []
        for idx, (seg_title, mp4_bytes, thumb_bytes, dur_sec) in enumerate(rendered_clips):
            mp4_key = store.build_object_key(
                category=clip_category,
                filename=f"clip_{idx + 1}.mp4",
                content_type="video/mp4",
            )
            stored_mp4 = await store.put_bytes(
                mp4_bytes, object_key=mp4_key, content_type="video/mp4"
            )
            uploaded_keys.append(stored_mp4.object_key)

            thumb_url = fallback_thumb or stored_mp4.public_url
            if thumb_bytes:
                thumb_key = store.build_object_key(
                    category=thumb_category,
                    filename=f"clip_{idx + 1}.png",
                    content_type="image/png",
                )
                stored_thumb = await store.put_bytes(
                    thumb_bytes, object_key=thumb_key, content_type="image/png"
                )
                uploaded_keys.append(stored_thumb.object_key)
                thumb_url = stored_thumb.public_url

            uploaded_clips.append((seg_title, stored_mp4, thumb_url, dur_sec))

        live_node = await db.get(CanvasNode, node_id)
        if live_node is not None:
            node_pos_x = float(live_node.position_x)
            node_pos_y = float(live_node.position_y)
            node_width = float(live_node.width or 336.0)
            node_height = float(live_node.height or 189.0)
        live_sub_node = (
            await db.get(CanvasNode, sub_node_id) if sub_node_id is not None else None
        )

        for idx, (seg_title, stored_mp4, thumb_url, dur_sec) in enumerate(uploaded_clips):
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
                    **({"export_only": True} if is_personal_export else {}),
                },
            )
            db.add(asset)
            await db.flush()

            if payload.save_to_canvas and new_nid is not None:
                pos_x = round(node_pos_x + 360.0, 1)
                pos_y = round(node_pos_y + idx * 240.0, 1)
                base_entry: dict[str, Any] = {
                    "url": stored_mp4.public_url,
                    "thumbnail_url": thumb_url,
                    "object_key": stored_mp4.object_key,
                    "mime_type": "video/mp4",
                    "size_bytes": stored_mp4.size,
                    "asset_id": asset.id,
                    "duration": dur_sec,
                    "ratio": src_ratio,
                    "resolution": src_res,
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
                            "ratio": src_ratio,
                            "resolution": src_res,
                            "duration": max(4, round(dur_sec)),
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
            import app.api.v1.canvases as _canvases_api

            await _canvases_api.publish_canvas_event(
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
