"""Storyboard Rough-Cut MP4 stitching & audio mixing service (`imageio-ffmpeg`)."""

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
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.canvas_ops import serialize_edge_for_sse, serialize_node_for_sse
from app.agents.perception import load_node_media
from app.core.events import CanvasEvent
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.services.video_clip import (
    SUBTITLE_FORCE_STYLE,
    build_normalized_srt,
    resolve_subtitle_text_and_node,
)
from app.storage import StorageProvider, get_storage_provider

ROUGH_CUT_MAX_BYTES = 150 * 1024 * 1024
UNGENERATED_VIDEO_DETAIL = (
    "所选视频节点尚未生成真实视频文件（MP4/MOV/WEBM），请先生成视频后再导出粗剪成片"
)
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


class RoughCutExportRequest(BaseModel):
    video_node_ids: list[str] = Field(..., min_length=1, max_length=24)
    audio_node_id: str | None = None
    subtitle_node_id: str | None = None
    subtitle_srt: str | None = Field(default=None, max_length=50000)
    resolution: Literal["720p", "1080p"] = "720p"
    save_to_canvas: bool = True
    title: str = Field(default="分镜粗剪成片", max_length=200)


def _is_svg_output(out: dict[str, Any]) -> bool:
    url = str(out.get("url") or "").strip().lower()
    mime = str(out.get("mime_type") or "").strip().lower()
    if mime == "image/svg+xml":
        return True
    clean_path = url.split("?", 1)[0]
    return clean_path.endswith(".svg") or url.startswith("data:image/svg+xml")


def _probe_clip_info_sync(ffmpeg_exe: str, clip_path: Path) -> tuple[bool, float]:
    """Return `(has_audio_stream, duration_seconds)` by inspecting `ffmpeg -i` stderr."""
    proc = subprocess.run(
        [ffmpeg_exe, "-hide_banner", "-i", str(clip_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    stderr = proc.stderr or ""
    has_audio = "Audio:" in stderr
    dur = 0.0
    m = _DURATION_RE.search(stderr)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return has_audio, dur


def _run_ffmpeg_pipeline_sync(
    *,
    ffmpeg_exe: str,
    clip_paths: list[Path],
    audio_path: Path | None,
    width: int,
    height: int,
    work_dir: Path,
) -> tuple[bytes, float]:
    """Normalize all clips (injecting silent stereo track when missing), concat, and optionally mix BGM/VO."""
    vf_expr = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
        "setsar=1,fps=24,format=yuv420p"
    )
    norm_paths: list[Path] = []
    fallback_dur_sum = 0.0

    for idx, clip_path in enumerate(clip_paths):
        has_audio, clip_dur = _probe_clip_info_sync(ffmpeg_exe, clip_path)
        fallback_dur_sum += clip_dur if clip_dur > 0 else 4.0
        norm_path = work_dir / f"norm_{idx:03d}.mp4"
        if has_audio:
            cmd = [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-i",
                str(clip_path),
                "-vf",
                vf_expr,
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
                vf_expr,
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

        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if res.returncode != 0 or not norm_path.is_file():
            err_tail = (res.stderr or "").strip()[-300:]
            raise RuntimeError(f"视频分镜转码失败（第 {idx + 1} 镜）：{err_tail}")
        norm_paths.append(norm_path)

    concat_list_path = work_dir / "concat_list.txt"
    concat_lines = [
        f"file '{p.resolve().as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'"
        for p in norm_paths
    ]
    concat_list_path.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    final_path = work_dir / "final.mp4"
    if audio_path is None:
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
        cres = subprocess.run(
            concat_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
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
        cres = subprocess.run(
            concat_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if cres.returncode != 0 or not joined_path.is_file():
            err_tail = (cres.stderr or "").strip()[-300:]
            raise RuntimeError(f"分镜拼接失败：{err_tail}")

        mix_cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-i",
            str(joined_path),
            "-i",
            str(audio_path),
            "-filter_complex",
            "[0:a][1:a]amix=inputs=2:duration=first:dropout_transition=2[aout]",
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
        mres = subprocess.run(
            mix_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if mres.returncode != 0 or not final_path.is_file():
            err_tail = (mres.stderr or "").strip()[-300:]
            raise RuntimeError(f"音轨混音合成失败：{err_tail}")

    _, final_dur = _probe_clip_info_sync(ffmpeg_exe, final_path)
    total_dur = final_dur if final_dur > 0 else max(1.0, fallback_dur_sum)
    return final_path.read_bytes(), total_dur


def _burn_subtitles_on_rough_cut_sync(
    *,
    ffmpeg_exe: str,
    src_mp4: Path,
    total_dur: float,
    raw_subtitle_text: str,
    work_dir: Path,
) -> bytes:
    """Write normalized UTF-8 `subs.srt` into `work_dir` and burn subtitles onto `src_mp4`."""
    srt_body = build_normalized_srt(raw_subtitle_text, total_dur)
    if not srt_body.strip():
        return src_mp4.read_bytes()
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
    res = subprocess.run(
        cmd,
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    if res.returncode != 0 or not out_subbed.is_file():
        err_tail = (res.stderr or "").strip()[-300:]
        raise RuntimeError(f"粗剪成片字幕压制失败：{err_tail}")
    return out_subbed.read_bytes()


async def export_storyboard_rough_cut(
    *,
    db: AsyncSession,
    canvas: Canvas,
    payload: RoughCutExportRequest,
    requester_user_id: str,
    storage: StorageProvider | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Validate selected storyboard video/audio/subtitle nodes, stitch via FFmpeg, store MP4, and create node."""
    canvas_id = canvas.id
    store = storage or get_storage_provider()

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
        if vnode is None or vnode.node_type != "video":
            raise HTTPException(status_code=400, detail="所选节点不存在或不是当前画布的视频节点")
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

    raw_sub_text, subtitle_node = await resolve_subtitle_text_and_node(
        db,
        canvas_id=canvas_id,
        subtitle_node_id=payload.subtitle_node_id,
        subtitle_srt=payload.subtitle_srt,
    )

    target_w, target_h = (1920, 1080) if payload.resolution == "1080p" else (1280, 720)
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    with tempfile.TemporaryDirectory(prefix="lumen_rough_cut_") as tmpdir_str:
        tmpdir = Path(tmpdir_str)
        clip_paths: list[Path] = []

        for idx, vnode in enumerate(video_nodes):
            media = await load_node_media(
                vnode,
                store,
                max_inline_bytes=ROUGH_CUT_MAX_BYTES,
                db=db,
                requester_user_id=requester_user_id,
            )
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
                ext = mimetypes.guess_extension(media.mime_type) or ".mp4"
                tmp_clip = tmpdir / f"src_clip_{idx:03d}{ext}"
                await asyncio.to_thread(tmp_clip.write_bytes, media.data)
                clip_paths.append(tmp_clip)

        audio_path: Path | None = None
        if audio_node is not None:
            amedia = await load_node_media(
                audio_node,
                store,
                max_inline_bytes=ROUGH_CUT_MAX_BYTES,
                db=db,
                requester_user_id=requester_user_id,
            )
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

        try:
            final_bytes, total_dur = await asyncio.to_thread(
                _run_ffmpeg_pipeline_sync,
                ffmpeg_exe=ffmpeg_exe,
                clip_paths=clip_paths,
                audio_path=audio_path,
                width=target_w,
                height=target_h,
                work_dir=tmpdir,
            )
            if raw_sub_text.strip():
                final_bytes = await asyncio.to_thread(
                    _burn_subtitles_on_rough_cut_sync,
                    ffmpeg_exe=ffmpeg_exe,
                    src_mp4=tmpdir / "final.mp4",
                    total_dur=total_dur,
                    raw_subtitle_text=raw_sub_text,
                    work_dir=tmpdir,
                )
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(status_code=504, detail="分镜粗剪合成超时，请减少片段数后重试") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    obj_key = store.build_object_key(
        category=f"canvas/{canvas_id}/rough_cuts",
        filename="rough_cut.mp4",
        content_type="video/mp4",
    )
    stored = await store.put_bytes(final_bytes, object_key=obj_key, content_type="video/mp4")

    clean_title = (payload.title or "").strip()[:200] or "分镜粗剪成片"
    prompt_desc = f"分镜粗剪合成（共 {len(video_nodes)} 镜）"
    first_out = dict(video_nodes[0].output or {})
    thumb_url = str(first_out.get("thumbnail_url") or stored.public_url)
    new_node_id = generate_id("nod") if payload.save_to_canvas else None

    asset = Asset(
        canvas_id=canvas_id,
        media_type="video",
        storage_provider=stored.provider,
        object_key=stored.object_key,
        public_url=stored.public_url,
        thumbnail_url=thumb_url,
        mime_type="video/mp4",
        file_size=stored.size,
        meta={
            "user_id": requester_user_id,
            "source_node_id": new_node_id,
            "title": clean_title,
            "prompt": prompt_desc,
            "saved": False,
        },
    )
    db.add(asset)
    await db.flush()

    new_node: CanvasNode | None = None
    created_edges: list[CanvasEdge] = []

    if payload.save_to_canvas and new_node_id is not None:
        pos_x = max(float(v.position_x) + float(v.width or 336.0) for v in video_nodes) + 120.0
        pos_y = sum(float(v.position_y) for v in video_nodes) / len(video_nodes)
        now_iso = datetime.now(UTC).isoformat()
        dur_rounded = round(total_dur, 1)

        base_entry: dict[str, Any] = {
            "url": stored.public_url,
            "thumbnail_url": thumb_url,
            "object_key": stored.object_key,
            "mime_type": "video/mp4",
            "size_bytes": stored.size,
            "asset_id": asset.id,
            "duration": dur_rounded,
            "ratio": "16:9",
            "resolution": payload.resolution,
        }
        version_item = {
            "version": 1,
            "prompt": prompt_desc,
            "created_at": now_iso,
            **base_entry,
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
            width=336.0,
            height=189.0,
            config={
                "prompt": prompt_desc,
                "params": {
                    "ratio": "16:9",
                    "resolution": payload.resolution,
                    "duration": max(4, round(total_dur)),
                },
            },
            output={
                **base_entry,
                "active_version": 1,
                "versions": [version_item],
                "error": None,
            },
            summary=f"粗剪成片 ({len(video_nodes)} 镜 · {dur_rounded}s)",
            version=1,
        )
        db.add(new_node)

        source_ids = list(dict.fromkeys(v.id for v in video_nodes))
        if audio_node is not None and audio_node.id not in source_ids:
            source_ids.append(audio_node.id)
        if subtitle_node is not None and subtitle_node.id not in source_ids:
            source_ids.append(subtitle_node.id)
        for src_id in source_ids:
            edge = CanvasEdge(
                id=generate_id("edg"),
                canvas_id=canvas_id,
                source_node_id=src_id,
                target_node_id=new_node_id,
            )
            db.add(edge)
            created_edges.append(edge)

    if commit:
        await db.commit()
    else:
        await db.flush()

    if commit and new_node is not None:
        try:
            import app.api.v1.canvases as _canvases_api

            await _canvases_api.publish_canvas_event(
                canvas_id,
                CanvasEvent(
                    type="canvas.patch",
                    canvas_id=canvas_id,
                    data={
                        "actor": "user",
                        "nodes": [serialize_node_for_sse(new_node)],
                        "edges": [serialize_edge_for_sse(e) for e in created_edges],
                    },
                ),
            )
        except Exception:
            pass

    return {
        "url": stored.public_url,
        "node_id": new_node.id if new_node is not None else None,
        "clip_count": len(video_nodes),
        "duration_seconds": round(total_dur, 2),
        "size_bytes": stored.size,
    }
