"""FFmpeg lossless audio trim, fade, gain/loudness studio & SRT subtitle extraction (`imageio-ffmpeg`)."""

from __future__ import annotations

import asyncio
import mimetypes
import re
import subprocess
import tempfile
import wave
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import imageio_ffmpeg
from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.canvas_ops import (
    _compute_semantic_position,
    _find_containing_group,
    _recompute_group_bounds,
    serialize_edge_for_sse,
    serialize_node_for_sse,
)
from app.agents.perception import (
    _is_local_storage_backed,
    _is_public_http_url,
    load_node_media,
)
from app.core.events import CanvasEvent
from app.core.user_credentials import resolve_user_registry
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode
from app.orchestration.direct_runner import _build_subtitle_markdown
from app.providers import TextGenerationRequest
from app.storage import StorageProvider, get_storage_provider

AUDIO_CLIP_MAX_BYTES = 100 * 1024 * 1024
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_GENERIC_UPLOAD_PREFIXES = ("本地上传", "上传素材", "Uploaded", "uploaded:")


class NodeAudioClipRequest(BaseModel):
    mode: Literal["process", "extract_subtitles"] = "process"
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float | None = Field(default=None, gt=0.0)
    fade_in_sec: float = Field(default=0.0, ge=0.0, le=15.0)
    fade_out_sec: float = Field(default=0.0, ge=0.0, le=15.0)
    volume_gain_db: float = Field(default=0.0, ge=-20.0, le=20.0)
    normalize_loudness: bool = False
    output_format: Literal["mp3", "wav"] = "wav"
    dialogue_hint: str | None = Field(default=None, max_length=10000)
    save_to_canvas: bool = True


def _is_generic_upload_prompt(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    return s.startswith(_GENERIC_UPLOAD_PREFIXES)


def probe_audio_duration_sync(ffmpeg_exe: str, audio_path: Path) -> float:
    """Probe audio duration in seconds via `ffmpeg -i` stderr (with `.wav` header fallback)."""
    proc = subprocess.run(
        [ffmpeg_exe, "-hide_banner", "-i", str(audio_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    stderr = proc.stderr or ""
    m = _DURATION_RE.search(stderr)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        if dur > 0:
            return dur
    if audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                rate = wf.getframerate()
                if rate > 0:
                    return wf.getnframes() / float(rate)
        except Exception:
            pass
    return 0.0


def _run_audio_process_sync(
    *,
    ffmpeg_exe: str,
    in_path: Path,
    start_sec: float,
    eff_end: float,
    fade_in_sec: float,
    fade_out_sec: float,
    volume_gain_db: float,
    normalize_loudness: bool,
    output_format: Literal["mp3", "wav"],
    work_dir: Path,
) -> tuple[bytes, float]:
    """Execute lossless WAV / 192k MP3 trim + gain + loudness normalization + fades in `work_dir`."""
    clip_dur = max(0.2, eff_end - start_sec)
    af_parts: list[str] = []
    if abs(volume_gain_db) >= 0.05:
        af_parts.append(f"volume={volume_gain_db:.2f}dB")
    if normalize_loudness:
        af_parts.append("dynaudnorm=f=150:g=15")
    if fade_in_sec > 0.02:
        d_in = min(fade_in_sec, clip_dur)
        af_parts.append(f"afade=t=in:st=0:d={d_in:.2f}")
    if fade_out_sec > 0.02:
        d_out = min(fade_out_sec, clip_dur)
        st_out = max(0.0, clip_dur - d_out)
        af_parts.append(f"afade=t=out:st={st_out:.2f}:d={d_out:.2f}")

    out_ext = ".mp3" if output_format == "mp3" else ".wav"
    out_path = work_dir / f"processed{out_ext}"

    cmd: list[str] = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-ss",
        f"{start_sec:.3f}",
        "-to",
        f"{eff_end:.3f}",
        "-i",
        str(in_path.resolve()),
        "-vn",
    ]
    if af_parts:
        cmd.extend(["-af", ",".join(af_parts)])
    if output_format == "mp3":
        cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k"])
    else:
        cmd.extend(["-c:a", "pcm_s16le"])
    cmd.append(str(out_path.resolve()))

    proc = subprocess.run(
        cmd,
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        err_tail = (proc.stderr or "").strip()[-320:]
        raise RuntimeError(f"FFmpeg 音频处理失败：{err_tail}")

    probed = probe_audio_duration_sync(ffmpeg_exe, out_path)
    actual_dur = probed if probed > 0 else clip_dur
    return out_path.read_bytes(), actual_dur


async def _transcribe_via_volcengine_if_configured(
    *,
    db: AsyncSession,
    requester_user_id: str,
    audio_url: str,
    aout: dict[str, Any],
    media: Any,
    storage: StorageProvider,
) -> str:
    """Optional Volcengine Ark multimodal audio transcription when user has `volcengine_ark_api_key`."""
    if not requester_user_id:
        return ""
    try:
        models = await resolve_user_registry(db, requester_user_id)
    except Exception:
        return ""
    if not models.settings.volcengine_ark_api_key:
        return ""

    try:
        aud_llm, aud_id = models.resolve_llm(models.default_spec("audio_understanding"))
        is_external_public = _is_public_http_url(audio_url) and not _is_local_storage_backed(
            aout, audio_url, storage
        )
        audio_urls: list[str] = []
        file_ids: list[dict[str, str]] = []
        if is_external_public:
            audio_urls = [audio_url]
        elif media is not None and media.data and str(media.mime_type).startswith("audio/"):
            audio_urls = [media.to_data_uri()]
        elif media is not None and media.local_path and hasattr(aud_llm, "upload_media_file"):
            fid = await aud_llm.upload_media_file(media.local_path)  # type: ignore[attr-defined]
            file_ids = [{"type": "input_audio", "file_id": fid}]

        if not audio_urls and not file_ids:
            return ""

        res = await aud_llm.generate_text(
            TextGenerationRequest(
                model_id=aud_id,
                prompt=(
                    "请逐句准确提取并转写这段音频中的全部人声台词或歌词，每句一行，只输出纯台词文本；"
                    "若音频为纯音乐且无人声台词，请仅输出空字符串，不要输出任何解释或旁注。"
                ),
                audio_urls=audio_urls,
                file_ids=file_ids,
                thinking_enabled=False,
            )
        )
        cleaned = (res.text or "").strip()
        if cleaned in ("无", "无人声", "（无人声）", "(无人声)", "空"):
            return ""
        return cleaned
    except Exception:
        return ""


async def execute_node_audio_clip(
    *,
    db: AsyncSession,
    node: CanvasNode,
    payload: NodeAudioClipRequest,
    requester_user_id: str,
    storage: StorageProvider | None = None,
) -> dict[str, Any]:
    """Run lossless FFmpeg audio studio processing (`process`) or SRT extraction (`extract_subtitles`)."""
    if node.node_type != "audio":
        raise HTTPException(status_code=400, detail="仅音频节点支持无损裁剪、调音与字幕提取")

    aout = dict(node.output or {})
    audio_url = str(aout.get("url") or "").strip()
    if not audio_url:
        raise HTTPException(
            status_code=400,
            detail="所选音频节点尚未生成或上传音频文件，请先生成音频后再处理",
        )

    store = storage or get_storage_provider()
    media = await load_node_media(
        node,
        store,
        max_inline_bytes=AUDIO_CLIP_MAX_BYTES,
        db=db,
        requester_user_id=requester_user_id,
    )
    if media is None or (media.local_path is None and not media.data) or media.mime_type == "image/svg+xml":
        raise HTTPException(
            status_code=400,
            detail=f"无法读取音频节点「{node.title or node.id}」的音频文件",
        )

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    canvas_id = node.canvas_id
    base_title = (node.title or "音频").strip()[:140]
    now_iso = datetime.now(UTC).isoformat()

    with tempfile.TemporaryDirectory(prefix="lumen_audio_clip_") as tmpdir_str:
        tmpdir = Path(tmpdir_str)
        if media.local_path is not None and media.local_path.is_file():
            src_path = media.local_path
        else:
            assert media.data is not None
            ext = mimetypes.guess_extension(media.mime_type) or ".wav"
            src_path = tmpdir / f"source{ext}"
            await asyncio.to_thread(src_path.write_bytes, media.data)

        probed_dur = await asyncio.to_thread(probe_audio_duration_sync, ffmpeg_exe, src_path)
        fallback_dur = max(0.5, float(aout.get("duration") or 2.4))
        eff_probed_dur = probed_dur if probed_dur > 0 else fallback_dur

        if payload.mode == "process":
            start_sec = max(0.0, float(payload.start_sec or 0.0))
            eff_end = float(payload.end_sec) if payload.end_sec is not None else eff_probed_dur
            if probed_dur > 0:
                eff_end = min(eff_end, probed_dur)
            if eff_end - start_sec < 0.2:
                raise HTTPException(
                    status_code=400,
                    detail="音频裁剪片段有效时长不能少于 0.2 秒，请检查起止时间范围",
                )

            try:
                out_bytes, actual_dur = await asyncio.to_thread(
                    _run_audio_process_sync,
                    ffmpeg_exe=ffmpeg_exe,
                    in_path=src_path,
                    start_sec=start_sec,
                    eff_end=eff_end,
                    fade_in_sec=float(payload.fade_in_sec or 0.0),
                    fade_out_sec=float(payload.fade_out_sec or 0.0),
                    volume_gain_db=float(payload.volume_gain_db or 0.0),
                    normalize_loudness=bool(payload.normalize_loudness),
                    output_format=payload.output_format,
                    work_dir=tmpdir,
                )
            except subprocess.TimeoutExpired as exc:
                raise HTTPException(status_code=504, detail="音频处理超时，请缩短片段后重试") from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            out_mime = "audio/mpeg" if payload.output_format == "mp3" else "audio/wav"
            out_ext = ".mp3" if payload.output_format == "mp3" else ".wav"
            obj_key = store.build_object_key(
                category=f"canvas/{canvas_id}/audio_clips",
                filename=f"audio_clip{out_ext}",
                content_type=out_mime,
            )
            stored = await store.put_bytes(out_bytes, object_key=obj_key, content_type=out_mime)

            new_nid = generate_id("nod") if payload.save_to_canvas else None
            new_title = f"{base_title} · 音频精修"[:200]
            asset = Asset(
                canvas_id=canvas_id,
                media_type="audio",
                storage_provider=stored.provider,
                object_key=stored.object_key,
                public_url=stored.public_url,
                thumbnail_url=stored.public_url,
                mime_type=out_mime,
                file_size=stored.size,
                meta={
                    "user_id": requester_user_id,
                    "source_node_id": new_nid or node.id,
                    "title": new_title,
                    "prompt": "FFmpeg 音频精修",
                    "saved": False,
                },
            )
            db.add(asset)
            await db.flush()

            new_node: CanvasNode | None = None
            new_edge: CanvasEdge | None = None
            updated_grp: CanvasNode | None = None
            if payload.save_to_canvas and new_nid is not None:
                all_cvs_nodes = list(
                    (
                        await db.scalars(
                            select(CanvasNode).where(CanvasNode.canvas_id == canvas_id)
                        )
                    ).all()
                )
                dur_round = round(actual_dur, 2)
                carried_text = str(aout.get("text") or "").strip()
                base_entry: dict[str, Any] = {
                    "url": stored.public_url,
                    "thumbnail_url": stored.public_url,
                    "object_key": stored.object_key,
                    "mime_type": out_mime,
                    "size_bytes": stored.size,
                    "asset_id": asset.id,
                    "duration": dur_round,
                    "purpose": str(
                        aout.get("purpose")
                        or (node.config or {}).get("params", {}).get("purpose")
                        or "voice"
                    ),
                    **({"text": carried_text} if carried_text else {}),
                }
                ver_item = {
                    "version": 1,
                    "prompt": new_title,
                    "created_at": now_iso,
                    **base_entry,
                }
                new_node = CanvasNode(
                    id=new_nid,
                    canvas_id=canvas_id,
                    node_type="audio",
                    title=new_title,
                    status="done",
                    execution_mode="manual",
                    position_x=round(float(node.position_x) + 360.0, 1),
                    position_y=round(float(node.position_y), 1),
                    width=float(node.width or 300.0),
                    height=float(node.height or 200.0),
                    config={
                        "prompt": carried_text or new_title,
                        "params": {
                            "format": payload.output_format,
                            "duration": max(1, round(actual_dur)),
                        },
                    },
                    output={
                        **base_entry,
                        "active_version": 1,
                        "versions": [ver_item],
                        "error": None,
                    },
                    summary=f"{new_title} ({dur_round}s)",
                    version=1,
                )
                new_edge = CanvasEdge(
                    id=generate_id("edg"),
                    canvas_id=canvas_id,
                    source_node_id=node.id,
                    target_node_id=new_nid,
                )
                db.add(new_node)
                db.add(new_edge)
                await db.flush()

                parent_grp = _find_containing_group(node.id, all_cvs_nodes)
                if parent_grp is not None:
                    gcfg = dict(parent_grp.config or {})
                    mids = list(gcfg.get("member_node_ids") or [])
                    if new_nid not in mids:
                        mids.append(new_nid)
                        gcfg["member_node_ids"] = mids
                        parent_grp.config = gcfg
                        flag_modified(parent_grp, "config")
                        by_id_map = {cn.id: cn for cn in [*all_cvs_nodes, new_node]}
                        _recompute_group_bounds(parent_grp, by_id_map)
                        updated_grp = parent_grp

            await db.commit()

            if new_node is not None:
                try:
                    import app.api.v1.canvases as _canvases_api

                    patch_nodes = [serialize_node_for_sse(new_node)]
                    if updated_grp is not None:
                        patch_nodes.append(serialize_node_for_sse(updated_grp))
                    await _canvases_api.publish_canvas_event(
                        canvas_id,
                        CanvasEvent(
                            type="canvas.patch",
                            canvas_id=canvas_id,
                            data={
                                "actor": "user",
                                "nodes": patch_nodes,
                                "edges": (
                                    [serialize_edge_for_sse(new_edge)]
                                    if new_edge is not None
                                    else []
                                ),
                            },
                        ),
                    )
                except Exception:
                    pass

            return {
                "url": stored.public_url,
                "node_id": new_node.id if new_node is not None else None,
                "subtitle_text": None,
                "duration_seconds": round(actual_dur, 2),
                "size_bytes": stored.size,
            }

        # mode == "extract_subtitles"
        hint_txt = (payload.dialogue_hint or "").strip()
        out_txt = str(aout.get("text") or "").strip()
        cfg_prompt = str((node.config or {}).get("prompt") or "").strip()

        dialogue_text = ""
        if hint_txt:
            dialogue_text = hint_txt
        elif out_txt and not _is_generic_upload_prompt(out_txt):
            dialogue_text = out_txt
        elif cfg_prompt and not _is_generic_upload_prompt(cfg_prompt):
            dialogue_text = cfg_prompt
        else:
            dialogue_text = await _transcribe_via_volcengine_if_configured(
                db=db,
                requester_user_id=requester_user_id,
                audio_url=audio_url,
                aout=aout,
                media=media,
                storage=store,
            )

        if not dialogue_text:
            raise HTTPException(
                status_code=400,
                detail="未检测到可切轴的配音台词，请在输入框补充台词文本后再提取 SRT 字幕",
            )

        raw_sub = aout.get("subtitle") if not hint_txt else None
        srt_md = _build_subtitle_markdown(
            dialogue_text,
            raw_subtitle=raw_sub,
            total_duration=eff_probed_dur,
        )

        sub_node: CanvasNode | None = None
        sub_edge: CanvasEdge | None = None
        updated_sub_grp: CanvasNode | None = None

        if payload.save_to_canvas:
            out_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(
                            CanvasEdge.canvas_id == canvas_id,
                            CanvasEdge.source_node_id == node.id,
                        )
                    )
                ).all()
            )
            existing_sub: CanvasNode | None = None
            for oe in out_edges:
                cand_nd = await db.get(CanvasNode, oe.target_node_id)
                if (
                    cand_nd is not None
                    and cand_nd.node_type == "text"
                    and "音频字幕" in (cand_nd.title or "")
                    and not bool((cand_nd.config or {}).get("locked"))
                ):
                    existing_sub = cand_nd
                    break

            if existing_sub is not None:
                sub_ver = int(existing_sub.version or 1) + 1
                sub_out = dict(existing_sub.output or {})
                sub_vers = list(sub_out.get("versions") or [])
                sub_vers.append(
                    {
                        "version": sub_ver,
                        "prompt": "音频字幕提取",
                        "created_at": now_iso,
                        "text": srt_md,
                    }
                )
                sub_out.update(
                    {
                        "text": srt_md,
                        "mime_type": "text/markdown",
                        "active_version": sub_ver,
                        "versions": sub_vers,
                        "error": None,
                    }
                )
                existing_sub.output = sub_out
                existing_sub.version = sub_ver
                existing_sub.status = "done"
                existing_sub.summary = f"音频字幕: {dialogue_text[:60]}"
                flag_modified(existing_sub, "output")
                sub_node = existing_sub
            else:
                all_cvs_nodes = list(
                    (
                        await db.scalars(
                            select(CanvasNode).where(CanvasNode.canvas_id == canvas_id)
                        )
                    ).all()
                )
                sub_x, sub_y = _compute_semantic_position(
                    placement="right_of",
                    anchor_node=node,
                    nodes=all_cvs_nodes,
                    selected_ids=[],
                    point_anchor=None,
                    viewport_rect=None,
                )
                sub_id = generate_id("nod")
                sub_node = CanvasNode(
                    id=sub_id,
                    canvas_id=canvas_id,
                    node_type="text",
                    title=f"{node.title or '音频'} · 音频字幕"[:200],
                    status="done",
                    execution_mode="manual",
                    position_x=sub_x,
                    position_y=sub_y,
                    width=300.0,
                    height=260.0,
                    config={
                        "prompt": f"字幕: {dialogue_text[:60]}",
                        "card_color": "amber",
                    },
                    output={
                        "text": srt_md,
                        "mime_type": "text/markdown",
                        "active_version": 1,
                        "versions": [
                            {
                                "version": 1,
                                "prompt": "音频字幕提取",
                                "created_at": now_iso,
                                "text": srt_md,
                            }
                        ],
                        "error": None,
                    },
                    summary=f"音频字幕: {dialogue_text[:60]}",
                    version=1,
                )
                sub_edge = CanvasEdge(
                    id=generate_id("edg"),
                    canvas_id=canvas_id,
                    source_node_id=node.id,
                    target_node_id=sub_id,
                )
                db.add(sub_node)
                db.add(sub_edge)
                await db.flush()

                parent_grp = _find_containing_group(node.id, all_cvs_nodes)
                if parent_grp is not None:
                    gcfg = dict(parent_grp.config or {})
                    mids = list(gcfg.get("member_node_ids") or [])
                    if sub_id not in mids:
                        mids.append(sub_id)
                        gcfg["member_node_ids"] = mids
                        parent_grp.config = gcfg
                        flag_modified(parent_grp, "config")
                        by_id_map = {cn.id: cn for cn in [*all_cvs_nodes, sub_node]}
                        _recompute_group_bounds(parent_grp, by_id_map)
                        updated_sub_grp = parent_grp

            await db.commit()

            if sub_node is not None:
                try:
                    import app.api.v1.canvases as _canvases_api

                    patch_nodes = [serialize_node_for_sse(sub_node)]
                    if updated_sub_grp is not None:
                        patch_nodes.append(serialize_node_for_sse(updated_sub_grp))
                    await _canvases_api.publish_canvas_event(
                        canvas_id,
                        CanvasEvent(
                            type="canvas.patch",
                            canvas_id=canvas_id,
                            data={
                                "actor": "user",
                                "nodes": patch_nodes,
                                "edges": (
                                    [serialize_edge_for_sse(sub_edge)]
                                    if sub_edge is not None
                                    else []
                                ),
                            },
                        ),
                    )
                except Exception:
                    pass

        return {
            "url": None,
            "node_id": sub_node.id if sub_node is not None else None,
            "subtitle_text": srt_md,
            "duration_seconds": round(eff_probed_dur, 2),
            "size_bytes": len(srt_md.encode("utf-8")),
        }
