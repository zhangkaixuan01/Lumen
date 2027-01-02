"""Bounded byte conversion, frame extraction and media inspection."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import io
import logging
import subprocess
import tempfile
import wave
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageChops, ImageFilter
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.character_cards import (
    _is_video_url_or_same_as_video,
)
from app.agents.perception import (
    MAX_MEDIA_INLINE_BYTES,
    load_node_media,
)
from app.core.database import release_readonly_tx
from app.models.asset import Asset
from app.models.canvas import CanvasNode
from app.orchestration.generation_rules import (
    _SA15_SUPPORTED_AUDIO_MIMES,
    _SA15_UNSUPPORTED_REMOTE_AUDIO_EXTS,
    _safe_num,
)
from app.services.image_studio import SubprocessCancelToken, run_ffmpeg_killable
from app.storage import StorageProvider
from app.storage.auth import (
    is_internal_storage_url,
)
from app.storage.media import upload_media_bytes

logger = logging.getLogger(__name__)
_B64_THREAD_THRESHOLD = 256 * 1024
_SUBTITLE_SRT_INLINE_LIMIT_BYTES = 100 * 1024
_SUBTITLE_SRT_EXCERPT_CHARS = 16384


async def _b64encode_async(data: bytes) -> str:
    if len(data) > _B64_THREAD_THRESHOLD:
        return await asyncio.to_thread(lambda b: base64.b64encode(b).decode("ascii"), data)
    return base64.b64encode(data).decode("ascii")


async def _b64decode_async(payload: str, *, validate: bool = False) -> bytes:
    if len(payload) > _B64_THREAD_THRESHOLD:
        return await asyncio.to_thread(base64.b64decode, payload, validate=validate)
    return base64.b64decode(payload, validate=validate)


def _extract_video_poster_jpeg_sync(
    video_path: Path,
    out_path: Path,
    *,
    cancel_token: SubprocessCancelToken | None = None,
) -> bytes | None:
    """Extract a fast 1st-frame JPEG poster via ffmpeg (`-ss 0.1 -frames:v 1`, 8s timeout)."""
    try:
        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None
    for seek_ts in ("0.1", "0"):
        try:
            proc = run_ffmpeg_killable(
                [
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    seek_ts,
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "4",
                    "-vf",
                    "scale='min(960,iw)':-2",
                    str(out_path),
                ],
                timeout=8.0,
                cancel_token=cancel_token,
            )
            if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                return out_path.read_bytes()
        except Exception:
            break
    return None


def _extract_video_last_frame_sync(
    video_path: str | Path,
    *,
    cancel_token: SubprocessCancelToken | None = None,
) -> bytes | None:
    """Extract a full-resolution tail-frame JPEG via ffmpeg (`-sseof -0.1` -> `-0.5` -> `-ss 0.1`)."""
    try:
        import imageio_ffmpeg

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None
    src_str = str(video_path or "").strip()
    if not src_str or not Path(src_str).is_file():
        return None
    seek_attempts: tuple[tuple[str, str], ...] = (
        ("-sseof", "-0.1"),
        ("-sseof", "-0.5"),
        ("-ss", "0.1"),
        ("-ss", "0"),
    )
    with tempfile.TemporaryDirectory(prefix="lumen_vid_last_frame_", ignore_cleanup_errors=True) as td:
        out_jpg = Path(td) / "last_frame.jpg"
        for seek_flag, seek_val in seek_attempts:
            try:
                if out_jpg.exists():
                    out_jpg.unlink(missing_ok=True)
                proc = run_ffmpeg_killable(
                    [
                        ffmpeg_exe,
                        "-y",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        seek_flag,
                        seek_val,
                        "-i",
                        src_str,
                        "-frames:v",
                        "1",
                        "-q:v",
                        "2",
                        str(out_jpg),
                    ],
                    timeout=10.0,
                    cancel_token=cancel_token,
                )
                if proc.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 0:
                    return out_jpg.read_bytes()
            except subprocess.TimeoutExpired:
                break
            except Exception:
                continue
    return None


async def _run_ffmpeg_with_cancel_check(
    fn: Callable[..., bytes | None],
    *args: Any,
    cancel_check: Callable[[], Awaitable[bool]] | None = None,
) -> bytes | None:
    token = SubprocessCancelToken()
    if cancel_check is None:
        try:
            return await asyncio.to_thread(fn, *args, cancel_token=token)
        finally:
            token.cancel_and_kill_all()
    if await cancel_check():
        token.cancel_and_kill_all()
        return None
    done_ev = asyncio.Event()

    async def _watch_cancel() -> None:
        while not done_ev.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(done_ev.wait(), timeout=0.5)
            if done_ev.is_set():
                return
            try:
                if await cancel_check():
                    token.cancel_and_kill_all()
                    return
            except Exception:
                pass

    watcher = asyncio.create_task(_watch_cancel())
    try:
        return await asyncio.to_thread(fn, *args, cancel_token=token)
    finally:
        done_ev.set()
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await watcher
        token.cancel_and_kill_all()


def _sync_pending_asset_thumbnail(pending_assets: list[Asset], asset_id: Any, thumbnail_url: str) -> None:
    if not asset_id or not thumbnail_url:
        return
    aid_s = str(asset_id)
    for pa in pending_assets:
        if pa.id == aid_s:
            pa.thumbnail_url = thumbnail_url
            return


async def _maybe_extract_video_last_frame(
    entry: dict[str, Any],
    *,
    storage: StorageProvider,
    canvas_id: str,
    node_id: str,
    video_bytes: bytes | None = None,
    local_video_path: Path | None = None,
    cancel_check: Callable[[], Awaitable[bool]] | None = None,
    db: AsyncSession | None = None,
    node: CanvasNode | None = None,
    requester_user_id: str | None = None,
    pending_assets: list[Asset] | None = None,
) -> None:
    """Extract a full-resolution tail frame (`last_frame_url`) when vendor did not return one."""
    if str(entry.get("last_frame_url") or "").strip():
        return
    vid_url = str(entry.get("url") or "").strip()
    obj_key = str(entry.get("object_key") or "").strip()
    has_local_video = (
        local_video_path is not None and local_video_path.is_file() and local_video_path.stat().st_size > 0
    )
    if not has_local_video and not video_bytes and not obj_key and not vid_url:
        return
    try:
        with tempfile.TemporaryDirectory(prefix="lumen_vid_lf_", ignore_cleanup_errors=True) as td:
            td_path = Path(td)
            src_path: Path | None = local_video_path if has_local_video else None
            if src_path is None and video_bytes:
                src_path = td_path / "input.mp4"
                await asyncio.to_thread(src_path.write_bytes, video_bytes)
            elif src_path is None and obj_key:
                resolve_local = getattr(storage, "_resolve_safe_path", None)
                if callable(resolve_local):
                    try:
                        cand_local = resolve_local(obj_key)
                        if isinstance(cand_local, Path) and cand_local.is_file():
                            src_path = cand_local
                    except Exception:
                        src_path = None
                if src_path is None:
                    dl_fn = getattr(storage, "download_to_file", None)
                    if callable(dl_fn):
                        dl_path = td_path / "input.mp4"
                        n_written = await dl_fn(obj_key, dl_path, max_bytes=350 * 1024 * 1024)
                        if n_written and n_written > 0:
                            src_path = dl_path
            if src_path is None and vid_url and db is not None and node is not None:
                loaded_v_bytes = await _load_media_bytes_for_processing(
                    vid_url,
                    db=db,
                    node=node,
                    storage=storage,
                    requester_user_id=requester_user_id,
                )
                await release_readonly_tx(db)
                if loaded_v_bytes:
                    src_path = td_path / "input.mp4"
                    await asyncio.to_thread(src_path.write_bytes, loaded_v_bytes)
            if src_path is None:
                return
            lf_bytes = await _run_ffmpeg_with_cancel_check(
                _extract_video_last_frame_sync,
                str(src_path),
                cancel_check=cancel_check,
            )
            if not lf_bytes:
                return
            lf_key = storage.build_object_key(
                category=f"canvas/{canvas_id}/frames",
                filename=f"{node_id}_last_frame.jpg",
                content_type="image/jpeg",
            )
            stored_lf = await upload_media_bytes(storage, lf_bytes, object_key=lf_key, content_type="image/jpeg")
            entry["last_frame_url"] = stored_lf.public_url
            cur_thumb = str(entry.get("thumbnail_url") or "").strip()
            if not cur_thumb or _is_video_url_or_same_as_video(cur_thumb, vid_url):
                entry["thumbnail_url"] = stored_lf.public_url
                if pending_assets is not None:
                    _sync_pending_asset_thumbnail(pending_assets, entry.get("asset_id"), stored_lf.public_url)
    except Exception as lf_exc:
        logger.debug("Best-effort video last-frame extraction skipped for node %s: %s", node_id, lf_exc)


async def _maybe_extract_video_poster(
    entry: dict[str, Any],
    *,
    storage: StorageProvider,
    canvas_id: str,
    node_id: str,
    video_bytes: bytes | None = None,
    local_video_path: Path | None = None,
    cancel_check: Callable[[], Awaitable[bool]] | None = None,
    pending_assets: list[Asset] | None = None,
) -> None:
    """Best-effort fast 1st-frame JPEG poster extraction when video lacks a real image thumbnail."""
    vid_url = str(entry.get("url") or "").strip()
    cur_thumb = str(entry.get("thumbnail_url") or "").strip()
    if cur_thumb and not _is_video_url_or_same_as_video(cur_thumb, vid_url):
        return
    obj_key = str(entry.get("object_key") or "").strip()
    has_local_video = (
        local_video_path is not None and local_video_path.is_file() and local_video_path.stat().st_size > 0
    )
    if not has_local_video and not video_bytes and not obj_key:
        return
    try:
        with tempfile.TemporaryDirectory(prefix="lumen_vid_poster_", ignore_cleanup_errors=True) as td:
            td_path = Path(td)
            out_jpg = td_path / "poster.jpg"
            src_path: Path | None = local_video_path if has_local_video else None
            if src_path is None and video_bytes:
                src_path = td_path / "input.mp4"
                await asyncio.to_thread(src_path.write_bytes, video_bytes)
            elif src_path is None and obj_key:
                resolve_local = getattr(storage, "_resolve_safe_path", None)
                if callable(resolve_local):
                    try:
                        cand_local = resolve_local(obj_key)
                        if isinstance(cand_local, Path) and cand_local.is_file():
                            src_path = cand_local
                    except Exception:
                        src_path = None
                if src_path is None:
                    dl_path = td_path / "input.mp4"
                    n_written = await storage.download_to_file(obj_key, dl_path, max_bytes=350 * 1024 * 1024)
                    if n_written and n_written > 0:
                        src_path = dl_path
            if src_path is None:
                return
            poster_bytes = await _run_ffmpeg_with_cancel_check(
                _extract_video_poster_jpeg_sync,
                src_path,
                out_jpg,
                cancel_check=cancel_check,
            )
            if not poster_bytes:
                return
            p_key = storage.build_object_key(
                category=f"canvas/{canvas_id}/posters",
                filename=f"{node_id}_poster.jpg",
                content_type="image/jpeg",
            )
            stored_poster = await upload_media_bytes(storage, poster_bytes, object_key=p_key, content_type="image/jpeg")
            entry["thumbnail_url"] = stored_poster.public_url
            if pending_assets is not None:
                _sync_pending_asset_thumbnail(pending_assets, entry.get("asset_id"), stored_poster.public_url)
    except Exception as poster_exc:
        logger.debug("Best-effort video poster extraction skipped for node %s: %s", node_id, poster_exc)


async def _load_media_bytes_for_processing(
    url_or_data: str | None,
    *,
    db: AsyncSession | None,
    node: CanvasNode,
    storage: StorageProvider,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
) -> bytes | None:
    s = (url_or_data or "").strip()
    if not s:
        return None
    if s.startswith("data:"):
        _, _, b64_payload = s.partition(",")
        if not b64_payload:
            return None
        try:
            return await _b64decode_async(b64_payload)
        except Exception:
            return None
    try:
        eff_db = (
            db if (db is not None and not preauthorized_keys and is_internal_storage_url(s, storage=storage)) else None
        )
        media = await load_node_media(
            node,
            storage,
            target_url=s,
            max_inline_bytes=MAX_MEDIA_INLINE_BYTES * 3,
            db=eff_db,
            requester_user_id=requester_user_id,
            preauthorized_keys=preauthorized_keys,
        )
        if media and media.data:
            return media.data
    except Exception:
        return None
    return None


def _run_pillow_inpaint_composite(
    orig_bytes: bytes,
    gen_bytes: bytes,
    mask_bytes: bytes,
    *,
    transparent_bg: bool = False,
) -> tuple[bytes, str] | None:
    """Resolution-aligned Gaussian-feathered alpha composite locking 0% drift on unmasked pixels."""
    try:
        with (
            Image.open(io.BytesIO(orig_bytes)) as o_im,
            Image.open(io.BytesIO(gen_bytes)) as g_im,
            Image.open(io.BytesIO(mask_bytes)) as m_im,
        ):
            ow, oh = o_im.size
            gw, gh = g_im.size
            if ow <= 0 or oh <= 0 or gw <= 0 or gh <= 0:
                return None
            if abs((gw / gh) - (ow / oh)) > 0.03:
                return None
            target_mode = "RGBA" if transparent_bg else "RGB"
            gen_img = g_im.convert(target_mode)
            orig_resized = o_im.convert(target_mode).resize((gw, gh), Image.Resampling.LANCZOS)
            if m_im.mode == "RGBA":
                _, _, _, a_ch = m_im.split()
                mask_l = ImageChops.multiply(m_im.convert("L"), a_ch)
            else:
                mask_l = m_im.convert("L")
            mask_resized = mask_l.resize((gw, gh), Image.Resampling.BILINEAR)
            blur_radius = max(4, round(min(gw, gh) * 0.006))
            feathered_mask = mask_resized.filter(ImageFilter.GaussianBlur(radius=blur_radius))
            composited = Image.composite(gen_img, orig_resized, feathered_mask)
            out_buf = io.BytesIO()
            composited.save(out_buf, format="PNG")
            return out_buf.getvalue(), "image/png"
    except Exception:
        return None


def _prepare_layer_decomp_image_sync(raw_bytes: bytes, mime_type: str) -> tuple[bytes, str, tuple[int, int] | None]:
    """Validate pixel bounds `[512x512, 6000x6000]` and losslessly convert
    non-PNG/JPEG to PNG for layer decomposition.
    """
    mime_low = (mime_type or "").split(";", 1)[0].strip().lower()
    is_declared_png_or_jpeg = mime_low in ("image/png", "image/jpeg", "image/jpg")
    fmt = ""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            w, h = im.size
            fmt = (im.format or "").upper()
            if w > 0 and h > 0:
                total_px = w * h
                if total_px < 512 * 512 or total_px > 6000 * 6000:
                    raise ValueError(
                        f"图层拆解输入图片像素总量（{w}×{h}={total_px:,}）超出允许范围 [512×512, 6000×6000]，"
                        "请调整图片分辨率后重试"
                    )
                if fmt not in ("PNG", "JPEG") or mime_low not in ("image/png", "image/jpeg"):
                    target_im = (
                        im
                        if im.mode in ("RGB", "RGBA", "L", "LA", "1", "P")
                        else im.convert("RGBA" if "A" in im.getbands() else "RGB")
                    )
                    out_buf = io.BytesIO()
                    target_im.save(out_buf, format="PNG")
                    return out_buf.getvalue(), "image/png", (int(w), int(h))
                out_mime = "image/jpeg" if fmt == "JPEG" else "image/png"
                return raw_bytes, out_mime, (int(w), int(h))
    except ValueError:
        raise
    except Exception as exc:
        if (fmt and fmt not in ("PNG", "JPEG")) or not is_declared_png_or_jpeg:
            raise ValueError("图层拆解仅支持 PNG/JPEG 图片，且当前图片格式转换失败，请转为 PNG/JPEG 后重试。") from exc
    return raw_bytes, (mime_type or "image/png"), None


def _synthesize_bbox_mask_bytes_sync(
    width: int,
    height: int,
    x0_pct: float,
    y0_pct: float,
    x1_pct: float,
    y1_pct: float,
) -> bytes:
    """Synthesize a crisp rectangular B/W PNG mask purely for post-processing feathered Pillow composite."""
    from PIL import ImageDraw as _PILImageDraw

    mw = max(16, int(width))
    mh = max(16, int(height))
    mask_img = Image.new("RGB", (mw, mh), (0, 0, 0))
    draw = _PILImageDraw.Draw(mask_img)
    px0 = max(0, min(mw - 1, int(round(mw * (x0_pct / 100.0)))))
    py0 = max(0, min(mh - 1, int(round(mh * (y0_pct / 100.0)))))
    px1 = max(px0 + 1, min(mw, int(round(mw * (x1_pct / 100.0)))))
    py1 = max(py0 + 1, min(mh, int(round(mh * (y1_pct / 100.0)))))
    draw.rectangle([px0, py0, px1 - 1, py1 - 1], fill=(255, 255, 255))
    buf = io.BytesIO()
    mask_img.save(buf, format="PNG")
    return buf.getvalue()


def _convert_audio_bytes_to_wav_sync(raw_bytes: bytes, mime_type: str) -> bytes:
    """Convert non-WAV/MP3 local audio bytes (ogg/m4a/flac/webm) into PCM WAV for Seed Audio 1.5."""
    import imageio_ffmpeg

    low_m = (mime_type or "").split(";", 1)[0].strip().lower()
    suffix_map = {
        "audio/ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/flac": ".flac",
        "audio/webm": ".webm",
        "audio/x-m4a": ".m4a",
        "audio/m4a": ".m4a",
        "audio/mp4": ".m4a",
        "audio/aac": ".aac",
    }
    in_ext = suffix_map.get(low_m, ".audio")
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory(prefix="lumen_sa15_wav_") as td:
        in_p = Path(td) / f"in{in_ext}"
        out_p = Path(td) / "out.wav"
        in_p.write_bytes(raw_bytes)
        try:
            proc = subprocess.run(
                [
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(in_p),
                    "-vn",
                    "-c:a",
                    "pcm_s16le",
                    str(out_p),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError(
                f"Seed Audio 1.5 音频格式（{low_m or in_ext}）自动转码 WAV 超时（音频可能损坏或过长），"
                "请手动转为 WAV/MP3 后重试"
            ) from exc
        if proc.returncode != 0 or not out_p.is_file() or out_p.stat().st_size == 0:
            raise ValueError(
                f"Seed Audio 1.5 音频格式（{low_m or in_ext}）自动转码 WAV 失败，请手动转为 WAV/MP3 后重试"
            )
        return out_p.read_bytes()


async def _ensure_sa15_supported_audio_url(
    url: str,
    *,
    max_inline_bytes: int | None = None,
) -> str:
    """Ensure Seed Audio 1.5 audio ref is WAV/MP3
    (auto-converting local data URIs, rejecting unsupported remote URLs).
    """
    s = (url or "").strip()
    if not s or s.startswith(("speaker://", "file://")):
        return s
    if s.startswith("data:"):
        hdr, _, b64_part = s.partition(",")
        mime = hdr[5:].split(";", 1)[0].strip().lower() if hdr.startswith("data:") else ""
        if mime in _SA15_SUPPORTED_AUDIO_MIMES or not mime:
            return s
        b64_clean = "".join(b64_part.split())
        try:
            raw_b = await _b64decode_async(b64_clean, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError(
                "Seed Audio 1.5 参考音频的 Base64 数据已损坏或格式无效，请重新上传标准 WAV/MP3 音频后重试"
            ) from exc
        if not raw_b:
            raise ValueError("Seed Audio 1.5 参考音频的 Base64 数据为空，请重新上传标准 WAV/MP3 音频后重试")
        wav_b = await asyncio.to_thread(_convert_audio_bytes_to_wav_sync, raw_b, mime)
        if max_inline_bytes is not None and len(wav_b) > max_inline_bytes:
            limit_mb = max(1, max_inline_bytes // (1024 * 1024))
            actual_mb = round(len(wav_b) / (1024 * 1024), 1)
            raise ValueError(
                f"音频转码 WAV 后体积（{actual_mb} MB）超出 Seed Audio 1.5 上限（{limit_mb} MB），"
                "请缩短音频后上传 MP3 或 WAV，或请管理员配置对象存储后重新上传"
            )
        return "data:audio/wav;base64," + await _b64encode_async(wav_b)
    if s.startswith(("http://", "https://")):
        ext = Path(s.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
        if ext in _SA15_UNSUPPORTED_REMOTE_AUDIO_EXTS:
            raise ValueError(
                f"Seed Audio 1.5 参考/分轨音频仅支持 WAV/MP3 格式，检测到不支持的远端格式（{ext}），"
                "请转换为 WAV 或 MP3 后重试"
            )
    return s


def _probe_image_dimensions_sync(img_bytes: bytes | None) -> tuple[int, int] | None:
    if not img_bytes:
        return None
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            w, h = im.size
            if w > 0 and h > 0:
                return int(w), int(h)
    except Exception:
        return None
    return None


def _ratio_to_aspect_float(ratio: str) -> float:
    parts = str(ratio or "16:9").strip().replace("：", ":").split(":")
    if len(parts) == 2:
        rw = _safe_num(parts[0], 16.0)
        rh = _safe_num(parts[1], 9.0)
        if rw > 0 and rh > 0:
            return rw / rh
    return 16.0 / 9.0


def _probe_audio_bytes_duration_sync(audio_bytes: bytes, suffix: str = ".wav") -> float | None:
    import imageio_ffmpeg

    from app.services.audio_clip import probe_audio_duration_sync

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir) / f"probe{suffix}"
        tmp_path.write_bytes(audio_bytes)
        try:
            dur = probe_audio_duration_sync(imageio_ffmpeg.get_ffmpeg_exe(), tmp_path)
        except Exception:
            dur = None
        if dur is not None and _safe_num(dur, 0.0) > 0.0:
            return round(float(dur), 2)

    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            if rate > 0 and frames > 0:
                return round(frames / float(rate), 2)
    except Exception:
        pass
    return None


async def _resolve_audio_duration_with_source(
    raw_duration: Any,
    *,
    audio_bytes: bytes | None,
    audio_url: str | None,
    mime_type: str,
    prompt: str,
    db: AsyncSession | None,
    node: CanvasNode,
    storage: StorageProvider,
    owner_user_id: str | None,
    fallback_duration: float | None = None,
    preauthorized_keys: set[str] | None = None,
) -> tuple[float, Literal["vendor", "probed", "fallback", "heuristic"]]:
    dur_val = _safe_num(raw_duration, 0.0)
    if dur_val > 3600.0:
        return round(dur_val / 1000.0, 2), "vendor"
    if dur_val > 0.0:
        return round(dur_val, 2), "vendor"

    data_bytes = audio_bytes
    if not data_bytes and audio_url:
        data_bytes = await _load_media_bytes_for_processing(
            audio_url,
            db=db,
            node=node,
            storage=storage,
            requester_user_id=owner_user_id,
            preauthorized_keys=preauthorized_keys,
        )
    if data_bytes:
        low_m = (mime_type or "").lower()
        suffix = (
            ".mp3"
            if "mp3" in low_m or "mpeg" in low_m
            else ".ogg"
            if "ogg" in low_m or "opus" in low_m
            else ".pcm"
            if "pcm" in low_m
            else ".wav"
        )
        probed = await asyncio.to_thread(_probe_audio_bytes_duration_sync, data_bytes, suffix)
        if probed is not None and probed > 0.0:
            return probed, "probed"
    if fallback_duration is not None and _safe_num(fallback_duration, 0.0) > 0.0:
        return round(float(fallback_duration), 2), "fallback"
    return round(max(1.0, len((prompt or "").strip()) * 0.25), 2), "heuristic"


async def _resolve_audio_duration_seconds(
    raw_duration: Any,
    *,
    audio_bytes: bytes | None,
    audio_url: str | None,
    mime_type: str,
    prompt: str,
    db: AsyncSession | None,
    node: CanvasNode,
    storage: StorageProvider,
    owner_user_id: str | None,
    fallback_duration: float | None = None,
    preauthorized_keys: set[str] | None = None,
) -> float:
    dur, _ = await _resolve_audio_duration_with_source(
        raw_duration,
        audio_bytes=audio_bytes,
        audio_url=audio_url,
        mime_type=mime_type,
        prompt=prompt,
        db=db,
        node=node,
        storage=storage,
        owner_user_id=owner_user_id,
        fallback_duration=fallback_duration,
        preauthorized_keys=preauthorized_keys,
    )
    return dur
