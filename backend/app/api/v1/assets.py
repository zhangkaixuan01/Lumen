"""Media upload, Asset Library, History recovery, and Batch ZIP endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import mimetypes
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urljoin
from weakref import WeakValueDictionary

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select, text, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import get_accessible_node, has_canvas_access
from app.core.config import get_settings
from app.core.database import get_db, release_readonly_tx
from app.core.media_receipt import content_key, output_problem
from app.core.media_versions import video_resolution_label
from app.core.redis import get_redis
from app.core.security import create_scoped_token, decode_scoped_token, get_current_user
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.user import User
from app.services.home_import import import_asset_available, import_asset_id
from app.services.library_ops import (
    _is_postgres,
    build_asset_meta_sql_filters,
    delete_user_asset_folder,
    ensure_user_asset_folder,
    get_user_team_ids,
    is_asset_owner,
    is_team_asset_visible,
    json_text_field,
    list_user_asset_folder_names,
    preload_asset_canvases,
    resolve_asset_team_id,
    resolve_team_id_for_asset_write,
    soft_delete_asset_in_place,
)
from app.storage import StorageProvider, get_storage_provider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
)
from app.storage.base import (
    MAX_VIDEO_BYTES,
    StorageObjectTooLargeError,
    cleanup_orphan_storage_keys,
    create_ssrf_safe_async_client,
    is_safe_remote_http_url,
)
from app.storage.local import LocalStorageProvider

router = APIRouter(prefix="/assets", tags=["assets"])

# Per-modality upload size limits
MAX_IMAGE_BYTES = 30 * 1024 * 1024  # 30 MB
MAX_AUDIO_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_DOC_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_BATCH_ZIP_BYTES = 200 * 1024 * 1024  # 200 MB
UPLOAD_READ_CHUNK_BYTES = 1024 * 1024  # 1 MB
UPLOAD_SPOOL_MAX_BYTES = 8 * 1024 * 1024  # 8 MB RAM spool threshold before spilling to disk
_DIRECT_UPLOAD_PROBE_DOWNLOAD_MAX_BYTES = 32 * 1024 * 1024  # 32 MB fallback probe cap
_DOWNLOAD_PROXY_CHUNK_BYTES = 64 * 1024  # 64 KB streaming chunk size
_MEDIA_META_FIELDS = ("width", "height", "duration", "resolution", "fps", "has_audio")
_FFMPEG_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_FFMPEG_VIDEO_DIM_RE = re.compile(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b")
_FFMPEG_VIDEO_FPS_RE = re.compile(r"Video:.*?,\s*(\d+(?:\.\d+)?)\s*fps\b")
_FFMPEG_DISPLAYMATRIX_ROT_RE = re.compile(
    r"display\s*matrix:\s*rotation\s+of\s+(-?\d+(?:\.\d+)?)\s*degrees",
    re.IGNORECASE,
)
_FFMPEG_ROTATE_TAG_RE = re.compile(
    r"^\s*rotate\s*:\s*(-?\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _parse_ffmpeg_media_meta(stderr_txt: str, *, media_type: str) -> dict[str, Any]:
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    fps: float | None = None

    m_dur = _FFMPEG_DURATION_RE.search(stderr_txt)
    if m_dur:
        try:
            d_sec = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
            if d_sec > 0:
                duration = round(d_sec, 3)
        except Exception:
            pass

    if media_type == "video":
        m_dim = _FFMPEG_VIDEO_DIM_RE.search(stderr_txt)
        if m_dim:
            try:
                w_val = int(m_dim.group(1))
                h_val = int(m_dim.group(2))
                if w_val >= 16 and h_val >= 16:
                    width, height = w_val, h_val
            except Exception:
                pass

        if width is not None and height is not None:
            m_rot = _FFMPEG_DISPLAYMATRIX_ROT_RE.search(stderr_txt) or _FFMPEG_ROTATE_TAG_RE.search(stderr_txt)
            if m_rot:
                try:
                    rot_deg = int(round(float(m_rot.group(1)))) % 360
                    if rot_deg in (90, 270):
                        width, height = height, width
                except Exception:
                    pass

        m_fps = _FFMPEG_VIDEO_FPS_RE.search(stderr_txt)
        if m_fps:
            try:
                fps_val = float(m_fps.group(1))
                if 0 < fps_val <= 240:
                    fps = round(fps_val, 3)
            except Exception:
                pass

    return {
        "width": width,
        "height": height,
        "duration": duration,
        "resolution": video_resolution_label(width, height),
        "fps": fps,
    }


def _attach_probed_media_meta(target: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    for key in _MEDIA_META_FIELDS:
        val = source.get(key)
        if val is not None:
            target[key] = val
    return target


def _probe_uploaded_media_meta_sync(
    source: str | Path | Any,
    *,
    media_type: str = "video",
    filename: str | None = None,
    extract_poster: bool = True,
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
    """Unified best-effort media metadata probe for uploaded video & audio (+ 1st-frame video poster)."""
    empty: dict[str, Any] = {
        "poster_bytes": None,
        "width": None,
        "height": None,
        "duration": None,
        "resolution": None,
        "fps": None,
    }
    if media_type not in ("video", "audio"):
        return empty
    try:
        import imageio_ffmpeg

        ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return empty

    is_url = isinstance(source, str) and source.lower().startswith(("http://", "https://"))
    is_path = isinstance(source, Path) or (isinstance(source, str) and not is_url)
    deadline = time.monotonic() + max(1.0, float(timeout_sec))

    def _remaining_timeout() -> float:
        return max(0.5, deadline - time.monotonic())

    try:
        with tempfile.TemporaryDirectory(prefix="lumen_media_probe_") as tmpdir_str:
            tmpdir = Path(tmpdir_str)
            tmp_poster = tmpdir / "poster.jpg"

            if is_url or is_path:
                input_arg = str(source)
            else:
                default_name = "upload.mp4" if media_type == "video" else "upload.mp3"
                ext = Path(Path((filename or default_name).replace("\\", "/")).name).suffix.lower()
                if media_type == "video":
                    if ext not in (".mp4", ".mov", ".webm", ".mkv", ".m4v"):
                        ext = ".mp4"
                else:
                    if ext not in (".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a", ".webm"):
                        ext = ".mp3"
                tmp_src = tmpdir / f"source{ext}"
                source.seek(0)
                with open(tmp_src, "wb") as out_fp:
                    shutil.copyfileobj(source, out_fp, length=1024 * 1024)
                input_arg = str(tmp_src)

            poster_bytes: bytes | None = None
            stderr_txt = ""

            if media_type == "video" and extract_poster:

                def _run_extract(seek_str: str) -> tuple[bytes | None, str]:
                    cmd = [
                        ffmpeg_bin,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "info",
                        "-ss",
                        seek_str,
                        "-i",
                        input_arg,
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale='min(960,iw)':-2",
                        "-q:v",
                        "3",
                        "-y",
                        str(tmp_poster),
                    ]
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="ignore",
                        timeout=_remaining_timeout(),
                        check=False,
                    )
                    err_out = proc.stderr or ""
                    if tmp_poster.is_file() and tmp_poster.stat().st_size > 0:
                        return tmp_poster.read_bytes(), err_out
                    return None, err_out

                poster_bytes, stderr_txt = _run_extract("0.1")
                if not poster_bytes and time.monotonic() < deadline - 0.5:
                    poster_bytes, stderr_fb = _run_extract("0")
                    if not stderr_txt or (
                        _FFMPEG_DURATION_RE.search(stderr_txt) is None
                        and _FFMPEG_DURATION_RE.search(stderr_fb) is not None
                    ):
                        stderr_txt = stderr_fb
            else:
                cmd = [
                    ffmpeg_bin,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "info",
                    "-i",
                    input_arg,
                ]
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=_remaining_timeout(),
                    check=False,
                )
                stderr_txt = proc.stderr or ""

            parsed = _parse_ffmpeg_media_meta(stderr_txt, media_type=media_type)
            if media_type == "video" and re.search(r"Stream #0:\d+.*Video:", stderr_txt):
                parsed["has_audio"] = bool(re.search(r"Stream #0:\d+.*Audio:", stderr_txt))
            return {
                "poster_bytes": poster_bytes,
                **parsed,
            }
    except Exception:
        return empty


def _extract_video_poster_and_meta_sync(
    spool_file: Any,
    *,
    filename: str | None = None,
    timeout_sec: float = 8.0,
) -> tuple[bytes | None, int | None, int | None, float | None]:
    """Legacy 4-tuple wrapper over `_probe_uploaded_media_meta_sync`."""
    res = _probe_uploaded_media_meta_sync(
        spool_file,
        media_type="video",
        filename=filename,
        extract_poster=True,
        timeout_sec=timeout_sec,
    )
    return res["poster_bytes"], res["width"], res["height"], res["duration"]


async def _probe_storage_object_graded(
    storage: StorageProvider,
    *,
    object_key: str,
    media_type: str,
    file_size: int,
    filename: str | None = None,
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
    """Graded zero-full-download media probing for direct uploads (local -> presigned URL -> <=32MB -> skip)."""
    if media_type not in ("video", "audio"):
        return {}

    # Tier 1: LocalStorageProvider reads local file path directly (zero copy)
    if isinstance(storage, LocalStorageProvider) or (
        getattr(storage, "name", "") == "local" and hasattr(storage, "_resolve_safe_path")
    ):
        try:
            local_path = storage._resolve_safe_path(object_key)  # type: ignore[attr-defined]
            if isinstance(local_path, Path) and local_path.is_file():
                return await asyncio.to_thread(
                    _probe_uploaded_media_meta_sync,
                    local_path,
                    media_type=media_type,
                    filename=filename,
                    extract_poster=(media_type == "video"),
                    timeout_sec=timeout_sec,
                )
        except Exception:
            pass

    # Tier 2: Presigned GET URL -> FFmpeg HTTP Range probing (handles non-faststart MP4 without full download)
    presigned_url: str | None = None
    try:
        presigned_url = await storage.create_presigned_get(object_key, expires_seconds=120)
    except Exception:
        presigned_url = None
    if isinstance(presigned_url, str) and presigned_url.strip().lower().startswith(("http://", "https://")):
        url_probe = await asyncio.to_thread(
            _probe_uploaded_media_meta_sync,
            presigned_url.strip(),
            media_type=media_type,
            filename=filename,
            extract_poster=(media_type == "video"),
            timeout_sec=timeout_sec,
        )
        if any(url_probe.get(k) is not None for k in ("duration", "width", "height", "poster_bytes")):
            return url_probe

    # Tier 3: Fallback bounded temp download for <= 32MB objects when URL probing is unavailable
    if 0 < file_size <= _DIRECT_UPLOAD_PROBE_DOWNLOAD_MAX_BYTES:
        ext = (
            Path(object_key).suffix.lower()
            or Path(Path((filename or "").replace("\\", "/")).name).suffix.lower()
            or (".mp4" if media_type == "video" else ".mp3")
        )
        try:
            with tempfile.TemporaryDirectory(prefix="lumen_direct_probe_") as tmpdir_str:
                tmp_file = Path(tmpdir_str) / f"source{ext}"
                written = await storage.download_to_file(
                    object_key,
                    tmp_file,
                    max_bytes=_DIRECT_UPLOAD_PROBE_DOWNLOAD_MAX_BYTES,
                )
                if written and written > 0 and tmp_file.is_file():
                    return await asyncio.to_thread(
                        _probe_uploaded_media_meta_sync,
                        tmp_file,
                        media_type=media_type,
                        filename=filename,
                        extract_poster=(media_type == "video"),
                        timeout_sec=timeout_sec,
                    )
        except (StorageObjectTooLargeError, Exception):
            pass

    # Tier 4: >32MB with URL probing unavailable -> graceful skip (frontend backfills via <video onLoadedMetadata>)
    return {}


ALLOWED_EXT_BY_TYPE: dict[str, set[str]] = {
    "image": {".jpg", ".jpeg", ".png", ".webp", ".gif"},
    "video": {".mp4", ".mov", ".webm"},
    "audio": {".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a"},
    "text": {".txt", ".md", ".csv", ".json"},
}
_LIMIT_BY_TYPE: dict[str, int] = {
    "image": MAX_IMAGE_BYTES,
    "video": MAX_VIDEO_BYTES,
    "audio": MAX_AUDIO_BYTES,
    "text": MAX_DOC_BYTES,
}
_EXT_TO_MODALITY: dict[str, str] = {ext: modality for modality, exts in ALLOWED_EXT_BY_TYPE.items() for ext in exts}
_DISALLOWED_UPLOAD_MIME_TYPES = frozenset(
    {
        "image/svg+xml",
        "text/html",
        "application/xhtml+xml",
        "text/xml",
        "application/xml",
        "text/xsl",
        "application/xslt+xml",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
        "text/ecmascript",
        "application/ecmascript",
        "text/css",
    }
)
_DISALLOWED_UPLOAD_EXTS = frozenset(
    {
        ".svg",
        ".svgz",
        ".html",
        ".htm",
        ".xhtml",
        ".xml",
        ".xsl",
        ".xslt",
        ".js",
        ".mjs",
        ".cjs",
        ".css",
    }
)
_EXT_TO_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
}
# Strict MIME allowlist derived from `_EXT_TO_MIME` plus safe browser aliases:
# maps normalized MIME -> (modality, canonical_mime). Active/executable MIMEs are excluded.
_ALLOWED_UPLOAD_MIME_MAP: dict[str, tuple[str, str]] = {
    "image/jpeg": ("image", "image/jpeg"),
    "image/jpg": ("image", "image/jpeg"),
    "image/pjpeg": ("image", "image/jpeg"),
    "image/png": ("image", "image/png"),
    "image/webp": ("image", "image/webp"),
    "image/gif": ("image", "image/gif"),
    "video/mp4": ("video", "video/mp4"),
    "video/quicktime": ("video", "video/quicktime"),
    "video/webm": ("video", "video/webm"),
    "audio/mpeg": ("audio", "audio/mpeg"),
    "audio/mp3": ("audio", "audio/mpeg"),
    "audio/wav": ("audio", "audio/wav"),
    "audio/x-wav": ("audio", "audio/wav"),
    "audio/wave": ("audio", "audio/wav"),
    "audio/vnd.wave": ("audio", "audio/wav"),
    "audio/flac": ("audio", "audio/flac"),
    "audio/x-flac": ("audio", "audio/flac"),
    "audio/aac": ("audio", "audio/aac"),
    "audio/x-aac": ("audio", "audio/aac"),
    "audio/vnd.dlna.adts": ("audio", "audio/aac"),
    "audio/aacp": ("audio", "audio/aac"),
    "audio/ogg": ("audio", "audio/ogg"),
    "application/ogg": ("audio", "audio/ogg"),
    "audio/webm": ("audio", "audio/webm"),
    "audio/mp4": ("audio", "audio/mp4"),
    "audio/x-m4a": ("audio", "audio/mp4"),
    "audio/m4a": ("audio", "audio/mp4"),
    "text/plain": ("text", "text/plain"),
    "text/markdown": ("text", "text/markdown"),
    "text/x-markdown": ("text", "text/markdown"),
    "text/csv": ("text", "text/csv"),
    "application/json": ("text", "application/json"),
}
DIRECT_UPLOAD_PRESIGN_EXPIRES_SEC = 600
DIRECT_UPLOAD_TOKEN_EXPIRES_SEC = 900
_DIRECT_UPLOAD_TOKEN_PURPOSE = "asset_direct_upload"
_UPLOAD_COMPLETE_LOCAL_LOCKS: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()


def _get_local_upload_complete_lock(object_key: str) -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    k = (loop_id, object_key)
    lock = _UPLOAD_COMPLETE_LOCAL_LOCKS.get(k)
    if lock is None:
        lock = asyncio.Lock()
        _UPLOAD_COMPLETE_LOCAL_LOCKS[k] = lock
    return lock


async def _acquire_upload_complete_redis_lock(
    object_key: str, *, ttl_seconds: int = 30, wait_seconds: float = 2.5
) -> tuple[str, str] | None:
    """Best-effort short distributed lock deduplicating concurrent `/upload-complete` calls."""
    digest = hashlib.sha256(object_key.encode("utf-8")).hexdigest()[:32]
    lock_key = f"lumen:lock:upload_complete:{digest}"
    token = str(uuid.uuid4())
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            acquired = await get_redis().set(lock_key, token, nx=True, ex=ttl_seconds)
        except Exception:
            return None
        if acquired:
            return lock_key, token
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(0.05)


async def _release_upload_complete_redis_lock(lock_info: tuple[str, str] | None) -> None:
    if lock_info is None:
        return
    lock_key, token = lock_info
    try:
        r = get_redis()
        if hasattr(r, "eval"):
            script = """
            if redis.call("get", KEYS[1]) == ARGV[1] then
                return redis.call("del", KEYS[1])
            else
                return 0
            end
            """
            await r.eval(script, 1, lock_key, token)
        else:
            cur = await r.get(lock_key)
            if cur is not None and str(cur) == token:
                await r.delete(lock_key)
    except Exception:
        pass


def _resolve_upload_content_type(filename: str | None, raw_content_type: str | None) -> str:
    ext = Path(Path((filename or "").replace("\\", "/")).name).suffix.lower()
    clean_ct = (raw_content_type or "").split(";", 1)[0].strip().lower()
    if ext == ".webm" and clean_ct == "audio/webm":
        return "audio/webm"
    if ext in _EXT_TO_MIME:
        return _EXT_TO_MIME[ext]
    if clean_ct in _ALLOWED_UPLOAD_MIME_MAP:
        return _ALLOWED_UPLOAD_MIME_MAP[clean_ct][1]
    if clean_ct and clean_ct != "application/octet-stream":
        return clean_ct
    guessed = mimetypes.guess_type(filename or "")[0]
    return (guessed or "application/octet-stream").strip().lower()


ImageOperation = Literal["裁剪", "宫格切分", "重打光", "画笔标注", "调整尺寸", "视频抓帧"]


# Enough room for typical EXIF/ICC segments ahead of the JPEG frame header.
_IMAGE_HEADER_BYTES = 128 * 1024


def _partial_webp_meta(data: bytes) -> dict[str, int]:
    """Pillow needs the whole WebP container. Read the first chunk for large files."""
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return {}
    kind = data[12:16]
    if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[28:30], "little") & 0x3FFF
    elif kind == b"VP8L" and data[20] == 0x2F:
        packed = int.from_bytes(data[21:25], "little")
        width, height = (packed & 0x3FFF) + 1, ((packed >> 14) & 0x3FFF) + 1
    elif kind == b"VP8X" and not data[20] & 0x08:  # EXIF orientation may be beyond the prefix.
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
    else:
        return {}
    return {"width": width, "height": height} if 0 < width <= 16384 and 0 < height <= 16384 else {}


def _image_header_meta(prefix: bytes | None) -> dict[str, Any]:
    """Read dimensions from the already bounded header. Incomplete headers remain unknown."""
    if not prefix:
        return {}
    from io import BytesIO

    from PIL import Image

    if prefix[:4] == b"RIFF" and int.from_bytes(prefix[4:8], "little") + 8 > len(prefix):
        return _partial_webp_meta(prefix)
    try:
        with Image.open(BytesIO(prefix), formats=("PNG", "JPEG", "WEBP", "GIF")) as image:
            width, height = image.size
            if image.info.get("exif") and image.getexif().get(274) in (5, 6, 7, 8):
                width, height = height, width
            return {"width": width, "height": height}
    except Exception:  # Metadata is optional even for a valid but incomplete header.
        return {}


class UploadPresignRequest(BaseModel):
    operation: ImageOperation | None = None
    filename: str = Field(..., min_length=1, max_length=255)
    content_type: str = Field(default="", max_length=128)
    file_size: int = Field(..., ge=0)
    space_type: str = Field(default="personal")
    team_id: str | None = None
    folder: str | None = Field(default=None, max_length=80)
    ephemeral: bool = False
    canvas_id: str | None = Field(default=None, max_length=80)


ImportItemId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class UploadCompleteRequest(BaseModel):
    import_id: ImportItemId | None = None
    upload_token: str = Field(..., min_length=16, max_length=4096)


def _classify_upload_strict(filename: str | None, content_type: str | None) -> tuple[str, int, str]:
    """Strictly validate filename + MIME against allowlist and return `(media_type, max_bytes, canonical_mime)`."""
    raw_name = filename or ""
    if "\x00" in raw_name or ".." in raw_name.replace("\\", "/").split("/"):
        raise HTTPException(status_code=400, detail="文件名包含非法路径字符")
    ext = Path(Path(raw_name.replace("\\", "/")).name).suffix.lower()
    clean_ct = (content_type or "").split(";", 1)[0].strip().lower()
    if clean_ct in _DISALLOWED_UPLOAD_MIME_TYPES or ext in _DISALLOWED_UPLOAD_EXTS:
        raise HTTPException(
            status_code=400,
            detail=(
                "不支持的文件格式（禁止上传 SVG/HTML/XML/脚本；支持 JPG/PNG/WEBP/GIF、"
                "MP4/MOV/WEBM、MP3/WAV/FLAC/AAC/OGG/M4A、TXT/MD/CSV/JSON）"
            ),
        )

    if ext:
        if ext == ".webm" and clean_ct == "audio/webm":
            return "audio", _LIMIT_BY_TYPE["audio"], "audio/webm"
        ext_modality = _EXT_TO_MODALITY.get(ext)
        if ext_modality is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "不支持的文件格式（支持 JPG/PNG/WEBP/GIF、MP4/MOV/WEBM、MP3/WAV/FLAC/AAC/OGG/M4A、TXT/MD/CSV/JSON）"
                ),
            )
        if clean_ct and clean_ct not in ("application/octet-stream", "binary/octet-stream"):
            # Windows browsers occasionally tag `.csv` uploads as `application/vnd.ms-excel`.
            if not (ext == ".csv" and clean_ct == "application/vnd.ms-excel"):
                mime_info = _ALLOWED_UPLOAD_MIME_MAP.get(clean_ct)
                if mime_info is None or mime_info[0] != ext_modality:
                    raise HTTPException(
                        status_code=400,
                        detail="文件 MIME 类型与扩展名不匹配或不受支持",
                    )
        return ext_modality, _LIMIT_BY_TYPE[ext_modality], _EXT_TO_MIME[ext]

    mime_info = _ALLOWED_UPLOAD_MIME_MAP.get(clean_ct)
    if mime_info is not None:
        modality, canonical_ct = mime_info
        return modality, _LIMIT_BY_TYPE[modality], canonical_ct

    raise HTTPException(
        status_code=400,
        detail="不支持的文件格式（支持 JPG/PNG/WEBP/GIF、MP4/MOV/WEBM、MP3/WAV/FLAC/AAC/OGG/M4A、TXT/MD/CSV/JSON）",
    )


def _classify_upload(filename: str | None, content_type: str) -> tuple[str, int]:
    media_type, max_bytes, _ = _classify_upload_strict(filename, content_type)
    return media_type, max_bytes


_ISOBMFF_BOX_TYPES = (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip")


def _is_valid_isobmff_header(raw: bytes) -> bool:
    if len(raw) < 12 or raw[4:8] not in _ISOBMFF_BOX_TYPES:
        return False
    box_size = int.from_bytes(raw[:4], "big")
    # ISO BMFF box size is 0 (to EOF), 1 (64-bit extended size), or >= 8 and within upload cap;
    # rejecting printable ASCII/whitespace sizes blocks text/HTML polyglots like "    ftyp<script>".
    return box_size in (0, 1) or 8 <= box_size <= MAX_VIDEO_BYTES


def _validate_upload_magic_bytes(
    raw: bytes,
    media_type: str,
    ext: str | None = None,
) -> None:
    """Sniff binary magic bytes for image/video/audio uploads and reject disguised HTML/SVG/scripts."""
    if ext and ext.lower() in _DISALLOWED_UPLOAD_EXTS:
        raise HTTPException(
            status_code=400,
            detail="不支持的文件格式，禁止上传 SVG/HTML/XML 或可执行脚本文件",
        )
    if media_type not in ("image", "video", "audio"):
        return

    head_probe = raw[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head_probe.startswith((b"<svg", b"<!doctype html", b"<html", b"<script", b"<?xml")):
        raise HTTPException(
            status_code=400,
            detail="文件内容与声明格式不符，禁止上传 SVG/HTML 或可执行脚本文件",
        )

    matched = False
    invalid_detail = ""
    if media_type == "image":
        is_png = raw.startswith(b"\x89PNG\r\n\x1a\n")
        is_jpeg = raw.startswith(b"\xff\xd8\xff")
        is_webp = len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
        is_gif = raw.startswith((b"GIF87a", b"GIF89a"))
        matched = is_png or is_jpeg or is_webp or is_gif
        invalid_detail = "图片文件内容无效，仅支持有效的 JPG/PNG/WEBP/GIF 图片"
    elif media_type == "video":
        is_isobmff = _is_valid_isobmff_header(raw)
        is_ebml = raw.startswith(b"\x1a\x45\xdf\xa3")
        matched = is_isobmff or is_ebml
        invalid_detail = "视频文件内容无效，仅支持有效的 MP4/MOV/WEBM 视频"
    elif media_type == "audio":
        is_mp3_or_adts = raw.startswith(b"ID3") or (len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0)
        is_adif = raw.startswith(b"ADIF")
        is_wav = len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
        is_ogg = raw.startswith(b"OggS")
        is_flac = raw.startswith(b"fLaC")
        is_m4a = _is_valid_isobmff_header(raw)
        is_webm_audio = raw.startswith(b"\x1a\x45\xdf\xa3")
        matched = is_mp3_or_adts or is_adif or is_wav or is_ogg or is_flac or is_m4a or is_webm_audio
        invalid_detail = "音频文件内容无效，仅支持有效的 MP3/WAV/FLAC/AAC/OGG/M4A 音频"

    if matched:
        return

    if b"<script" in head_probe or b"<svg" in head_probe:
        raise HTTPException(
            status_code=400,
            detail="文件内容与声明格式不符，禁止上传 SVG/HTML 或可执行脚本文件",
        )
    raise HTTPException(status_code=400, detail=invalid_detail)


def _serialize_asset(a: Asset, *, can_delete: bool = True) -> dict[str, Any]:
    meta = dict(a.meta or {})
    data: dict[str, Any] = {
        "id": a.id,
        "canvas_id": a.canvas_id,
        "media_type": a.media_type,
        "url": a.public_url,
        "thumbnail_url": a.thumbnail_url or a.public_url,
        "mime_type": a.mime_type,
        "file_size": a.file_size,
        "title": meta.get("title") or a.object_key.rsplit("/", 1)[-1],
        "prompt": meta.get("prompt") or "",
        "text": meta.get("text") or "",
        "folder": meta.get("folder") or None,
        "space_type": meta.get("space_type") or "personal",
        "team_id": meta.get("team_id") or None,
        "saved": bool(meta.get("saved", False)),
        "can_delete": can_delete,
        "created_at": a.created_at.isoformat(),
    }
    for key in ("source", "entry_kind", "operation", "purpose", "model_id", "track_type", "origin_version"):
        if meta.get(key) is not None:
            data[key] = meta[key]
    if a.canvas_id and meta.get("source_node_id"):
        data["source_node_id"] = meta["source_node_id"]
    if not data.get("entry_kind"):
        if meta.get("operation"):
            data["entry_kind"] = "derived"
        elif meta.get("model_id") or meta.get("generation_provider"):
            data["entry_kind"] = "generated"
        elif meta.get("is_uploaded"):
            data["entry_kind"] = "upload"
            data["source"] = "upload"
    return _attach_probed_media_meta(data, meta)


class SaveFromNodePayload(BaseModel):
    space_type: str = "personal"
    team_id: str | None = None
    folder: str | None = None


class AssetUpdatePayload(BaseModel):
    title: str | None = None
    folder: str | None = None
    space_type: str | None = None
    team_id: str | None = None


class AssetFolderPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    space_type: str = "personal"
    team_id: str | None = None


class BatchZipItem(BaseModel):
    url: str | None = None
    filename: str = "asset"
    text: str | None = Field(default=None, max_length=200000)


class BatchZipRequest(BaseModel):
    node_receipts: dict[str, str] | None = Field(default=None, max_length=50)
    node_ids: list[str] = Field(default_factory=list, max_length=50)
    asset_ids: list[str] = Field(default_factory=list, max_length=50)
    items: list[BatchZipItem] = Field(default_factory=list, max_length=50)


class BatchDeleteAssetsRequest(BaseModel):
    asset_ids: list[str] = Field(default_factory=list, max_length=240)
    scope: Literal["library", "history"] = "library"


@router.get("")
async def list_user_assets(
    media_type: str | None = Query(default=None),
    space_type: str | None = Query(default=None),
    team_id: str | None = Query(default=None),
    folder: str | None = Query(default=None),
    canvas_id: str | None = Query(default=None),
    saved_only: bool = Query(default=False),
    q: str | None = Query(default=None),
    limit: int = Query(default=80, ge=1, le=240),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """List reusable assets or generation history."""
    clean_team_id = (team_id or "").strip() or None
    is_pg = _is_postgres(db)

    if canvas_id:
        target_cvs = await db.get(Canvas, canvas_id)
        if not await has_canvas_access(db, target_cvs, current_user.id):
            return []

    accessible_tids = await get_user_team_ids(db, current_user.id)
    if clean_team_id:
        if clean_team_id not in accessible_tids:
            return []
        effective_tids = {clean_team_id}
    else:
        effective_tids = accessible_tids

    owned_canvas_ids = set(
        (
            await db.scalars(
                select(Canvas.id).where(
                    Canvas.user_id == current_user.id,
                    or_(
                        Canvas.space_type != "team",
                        Canvas.team_id.is_(None),
                        Canvas.team_id.in_(accessible_tids) if accessible_tids else False,
                    ),
                )
            )
        ).all()
    )
    team_canvas_ids: set[str] = set()
    if effective_tids:
        team_canvas_ids = set(
            (
                await db.scalars(
                    select(Canvas.id).where(
                        Canvas.space_type == "team",
                        Canvas.team_id.in_(effective_tids),
                    )
                )
            ).all()
        )

    stmt = select(Asset)
    if media_type:
        stmt = stmt.where(Asset.media_type == media_type)
    if canvas_id:
        stmt = stmt.where(Asset.canvas_id == canvas_id)

    meta_clauses = build_asset_meta_sql_filters(
        is_pg=is_pg,
        saved_only=True if saved_only else None,
        exclude_deleted_library=saved_only,
        exclude_deleted_history=not saved_only,
        space_type=space_type if space_type in ("personal", "team") else None,
        folder=folder,
    )
    if meta_clauses:
        stmt = stmt.where(*meta_clauses)

    meta_uid_expr = json_text_field(Asset.meta, "user_id", is_pg=is_pg)
    meta_tid_expr = json_text_field(Asset.meta, "team_id", is_pg=is_pg)
    uid_empty = or_(meta_uid_expr.is_(None), meta_uid_expr == "")
    tid_empty = or_(meta_tid_expr.is_(None), meta_tid_expr == "")

    fetch_cap = limit * 4

    def _apply_common_filters(s: Any) -> Any:
        if media_type:
            s = s.where(Asset.media_type == media_type)
        if canvas_id:
            s = s.where(Asset.canvas_id == canvas_id)
        if meta_clauses:
            s = s.where(*meta_clauses)
        return s

    if is_pg:
        # Avoid OR across JSONB expression index and canvas_id B-tree by using indexed UNION ALL branches
        branches: list[Any] = []
        base_id = _apply_common_filters(select(Asset.id, Asset.created_at))
        if space_type == "team":
            if not effective_tids:
                return []
            if clean_team_id:
                branches.append(
                    base_id.where(meta_tid_expr == clean_team_id).order_by(Asset.created_at.desc()).limit(fetch_cap)
                )
                if team_canvas_ids:
                    branches.append(
                        base_id.where(tid_empty, Asset.canvas_id.in_(team_canvas_ids))
                        .order_by(Asset.created_at.desc())
                        .limit(fetch_cap)
                    )
            else:
                branches.append(
                    base_id.where(meta_tid_expr.in_(list(effective_tids)))
                    .order_by(Asset.created_at.desc())
                    .limit(fetch_cap)
                )
                branches.append(
                    base_id.where(tid_empty, meta_uid_expr == current_user.id)
                    .order_by(Asset.created_at.desc())
                    .limit(fetch_cap)
                )
                legacy_team_cids = team_canvas_ids | owned_canvas_ids
                if legacy_team_cids:
                    branches.append(
                        base_id.where(tid_empty, Asset.canvas_id.in_(legacy_team_cids))
                        .order_by(Asset.created_at.desc())
                        .limit(fetch_cap)
                    )
        else:
            branches.append(
                base_id.where(meta_uid_expr == current_user.id).order_by(Asset.created_at.desc()).limit(fetch_cap)
            )
            if owned_canvas_ids:
                branches.append(
                    base_id.where(uid_empty, Asset.canvas_id.in_(owned_canvas_ids))
                    .order_by(Asset.created_at.desc())
                    .limit(fetch_cap)
                )

        if len(branches) == 1:
            stmt = (
                _apply_common_filters(select(Asset))
                .where(
                    meta_tid_expr == clean_team_id
                    if (space_type == "team" and clean_team_id)
                    else (
                        meta_tid_expr.in_(list(effective_tids))
                        if space_type == "team"
                        else meta_uid_expr == current_user.id
                    )
                )
                .order_by(Asset.created_at.desc())
                .limit(fetch_cap)
            )
            rows = list((await db.scalars(stmt)).all())
        else:
            u_subq = union_all(*branches).subquery()
            raw_ids = list(
                (await db.scalars(select(u_subq.c.id).order_by(u_subq.c.created_at.desc()).limit(fetch_cap * 2))).all()
            )
            unique_ids = list(dict.fromkeys(str(i) for i in raw_ids if i))[:fetch_cap]
            if unique_ids:
                fetched = list((await db.scalars(select(Asset).where(Asset.id.in_(unique_ids)))).all())
                rank = {aid: idx for idx, aid in enumerate(unique_ids)}
                fetched.sort(key=lambda a: rank.get(a.id, fetch_cap))
                rows = fetched
            else:
                rows = []
    else:
        if space_type == "team":
            if not effective_tids:
                return []
            if clean_team_id:
                team_scope_clauses: list[Any] = [meta_tid_expr == clean_team_id]
                if team_canvas_ids:
                    team_scope_clauses.append(and_(tid_empty, Asset.canvas_id.in_(team_canvas_ids)))
                stmt = stmt.where(or_(*team_scope_clauses))
            else:
                legacy_own_clause: Any = (
                    or_(
                        meta_uid_expr == current_user.id,
                        and_(uid_empty, Asset.canvas_id.in_(owned_canvas_ids)),
                    )
                    if owned_canvas_ids
                    else (meta_uid_expr == current_user.id)
                )
                team_scope_clauses = [
                    meta_tid_expr.in_(list(effective_tids)),
                    and_(tid_empty, legacy_own_clause),
                ]
                if team_canvas_ids:
                    team_scope_clauses.append(and_(tid_empty, Asset.canvas_id.in_(team_canvas_ids)))
                stmt = stmt.where(or_(*team_scope_clauses))
        else:
            if owned_canvas_ids:
                stmt = stmt.where(
                    or_(
                        meta_uid_expr == current_user.id,
                        and_(uid_empty, Asset.canvas_id.in_(owned_canvas_ids)),
                    )
                )
            else:
                stmt = stmt.where(meta_uid_expr == current_user.id)

        stmt = stmt.order_by(Asset.created_at.desc()).limit(fetch_cap)
        rows = list((await db.scalars(stmt)).all())

    kw = q.strip().lower() if q else ""
    out: list[dict[str, Any]] = []
    canvas_cache: dict[str, Canvas | None] = {}
    await preload_asset_canvases(db, rows, canvas_cache)

    for a in rows:
        meta = dict(a.meta or {})
        if saved_only and meta.get("deleted_from_library"):
            continue
        if not saved_only and meta.get("deleted_from_history"):
            continue
        item_space = str(meta.get("space_type") or "personal")
        is_own = await is_asset_owner(
            db,
            a,
            meta,
            current_user.id,
            canvas_cache=canvas_cache,
            accessible_team_ids=accessible_tids,
        )
        if space_type == "team":
            if item_space != "team":
                continue
            resolved_ast_tid = await resolve_asset_team_id(db, a, meta, canvas_cache=canvas_cache)
            if clean_team_id:
                if resolved_ast_tid != clean_team_id:
                    continue
            else:
                if resolved_ast_tid is None:
                    if not is_own:
                        continue
                elif resolved_ast_tid not in effective_tids:
                    continue
            is_team_vis = await is_team_asset_visible(
                db,
                a,
                meta,
                accessible_tids=effective_tids,
                canvas_cache=canvas_cache,
            )
            visible = is_own or is_team_vis
        else:
            visible = is_own

        if not visible:
            continue
        if saved_only and not bool(meta.get("saved")):
            continue
        if space_type and item_space != space_type:
            continue
        if folder is not None:
            item_folder = str(meta.get("folder") or "")
            if item_folder != folder:
                continue
        if kw:
            haystack = f"{meta.get('title', '')} {meta.get('prompt', '')} {meta.get('text', '')}".lower()
            if kw not in haystack:
                continue

        out.append(_serialize_asset(a, can_delete=is_own))
        if len(out) >= limit:
            break
    return out


@router.get("/folders")
async def list_asset_folders(
    space_type: str = Query(default="personal"),
    team_id: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[str]:
    return await list_user_asset_folder_names(
        db,
        current_user.id,
        space_type=space_type,
        team_id=team_id,
    )


@router.post("/folders", status_code=status.HTTP_201_CREATED)
async def create_asset_folder(
    payload: AssetFolderPayload,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[str]:
    eff_space = payload.space_type if payload.space_type in ("personal", "team") else "personal"
    eff_team_id: str | None = None
    if eff_space == "team":
        eff_team_id = await resolve_team_id_for_asset_write(db, current_user.id, payload.team_id, raise_http=True)
    try:
        await ensure_user_asset_folder(
            db,
            current_user.id,
            payload.name,
            space_type=eff_space,
            team_id=eff_team_id,
            commit=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await list_user_asset_folder_names(
        db,
        current_user.id,
        space_type=eff_space,
        team_id=eff_team_id,
    )


@router.delete("/folders")
async def delete_asset_folder(
    name: str = Query(..., min_length=1, max_length=80),
    space_type: str = Query(default="personal"),
    team_id: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[str]:
    try:
        await delete_user_asset_folder(
            db,
            current_user.id,
            name,
            space_type=space_type,
            team_id=team_id,
            commit=True,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await list_user_asset_folder_names(
        db,
        current_user.id,
        space_type=space_type,
        team_id=team_id,
    )


async def _import_receipt(db: AsyncSession, uid: str, asset_id: str) -> dict[str, Any] | None:
    asset = await db.get(Asset, asset_id)
    if asset is None:
        return None
    meta = asset.meta or {}
    if not import_asset_available(asset, uid):
        raise HTTPException(409, "原素材已不可用，请核对画布")
    return _attach_probed_media_meta(
        {
            "id": asset.id,
            "title": meta.get("title"),
            "media_type": asset.media_type,
            "url": asset.public_url,
            "thumbnail_url": asset.thumbnail_url or asset.public_url,
        },
        meta,
    )


@router.get("/import-receipts/{item}")
async def import_receipt(
    item: ImportItemId, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
) -> dict[str, Any] | None:
    return await _import_receipt(db, current_user.id, import_asset_id(current_user.id, item))


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_asset_file(
    file: UploadFile = File(...),
    space_type: str = Form(default="personal"),
    team_id: str | None = Form(default=None),
    folder: str | None = Form(default=None),
    operation: ImageOperation | None = Form(default=None),
    ephemeral: bool = Form(default=False),
    canvas_id: str | None = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    import_id: Annotated[str | None, Form(pattern=r"^[a-f0-9]{32}$")] = None,
) -> dict[str, Any]:
    receipt_id = None
    if import_id:
        if space_type != "personal" or ephemeral or operation or folder or team_id:
            raise HTTPException(400, "仅首页个人素材导入支持续传")
        receipt_id = import_asset_id(receipt_owner := current_user.id, import_id)
        if receipt := await _import_receipt(db, current_user.id, receipt_id):
            return receipt
    media_type, max_bytes, content_type = _classify_upload_strict(file.filename, file.content_type)
    file_ext = Path(Path((file.filename or "").replace("\\", "/")).name).suffix.lower() or None

    eff_space = space_type if space_type in ("personal", "team") else "personal"
    eff_team_id: str | None = None
    clean_ephemeral_cid = (canvas_id or "").strip() if ephemeral else ""
    if ephemeral:
        if clean_ephemeral_cid:
            if any(bad in clean_ephemeral_cid for bad in ("/", "\\", "..", "\x00")):
                raise HTTPException(status_code=400, detail="非法的画布 ID")
            cvs_eph = await db.get(Canvas, clean_ephemeral_cid)
            if not await has_canvas_access(db, cvs_eph, current_user.id):
                raise HTTPException(status_code=403, detail="无权访问该画布")
            assert cvs_eph is not None
            upload_category = f"canvas/{cvs_eph.id}/ephemeral_masks"
        else:
            upload_category = f"users/{current_user.id}/ephemeral_masks"
    else:
        if eff_space == "team":
            eff_team_id = await resolve_team_id_for_asset_write(db, current_user.id, team_id, raise_http=True)
        upload_category = f"users/{current_user.id}"

    # Release idle read-only transaction BEFORE streaming up to 500 MB from client & uploading!
    await release_readonly_tx(db)

    storage = get_storage_provider()
    object_key = storage.build_object_key(
        category=upload_category,
        filename=file.filename,
        content_type=content_type,
    )

    video_poster_url: str | None = None
    probed_meta: dict[str, Any] = {}
    uploaded_keys: list[str] = []

    try:
        with tempfile.SpooledTemporaryFile(max_size=UPLOAD_SPOOL_MAX_BYTES) as spool:
            head_buf = bytearray()
            header_limit = _IMAGE_HEADER_BYTES if media_type == "image" else 512
            total_size = 0
            while True:
                to_read = min(UPLOAD_READ_CHUNK_BYTES, max_bytes - total_size + 1)
                chunk = await file.read(to_read)
                if not chunk:
                    break
                total_size += len(chunk)
                if total_size > max_bytes:
                    max_mb = max_bytes // (1024 * 1024)
                    raise HTTPException(status_code=413, detail=f"{media_type} 文件大小不能超过 {max_mb}MB")
                if len(head_buf) < header_limit:
                    head_buf.extend(chunk[: header_limit - len(head_buf)])
                await asyncio.to_thread(spool.write, chunk)

            if total_size <= 0:
                raise HTTPException(status_code=400, detail="上传文件为空")
            _validate_upload_magic_bytes(bytes(head_buf), media_type=media_type, ext=file_ext)
            if media_type == "image":
                probed_meta = await asyncio.to_thread(_image_header_meta, bytes(head_buf))

            if hasattr(storage, "put_file"):
                await asyncio.to_thread(spool.seek, 0)
                stored = await storage.put_file(
                    spool,
                    object_key=object_key,
                    content_type=content_type,
                    size=total_size,
                )
            else:

                def _read_spool() -> bytes:
                    spool.seek(0)
                    return bytes(spool.read())

                raw_bytes = await asyncio.to_thread(_read_spool)
                stored = await storage.put_bytes(raw_bytes, object_key=object_key, content_type=content_type)
            uploaded_keys.append(stored.object_key)

            probe_media_type: str | None = None
            if media_type == "video" or content_type.lower().startswith("video/"):
                probe_media_type = "video"
            elif media_type == "audio" or content_type.lower().startswith("audio/"):
                probe_media_type = "audio"

            if probe_media_type is not None:
                probe_src: Any = spool
                if isinstance(storage, LocalStorageProvider) or (
                    getattr(storage, "name", "") == "local" and hasattr(storage, "_resolve_safe_path")
                ):
                    with contextlib.suppress(Exception):
                        cand_local = storage._resolve_safe_path(stored.object_key)  # type: ignore[attr-defined]
                        if isinstance(cand_local, Path) and cand_local.is_file():
                            probe_src = cand_local
                probed_meta = await asyncio.to_thread(
                    _probe_uploaded_media_meta_sync,
                    probe_src,
                    media_type=probe_media_type,
                    filename=file.filename,
                    extract_poster=(probe_media_type == "video"),
                    timeout_sec=8.0,
                )
                poster_bytes = probed_meta.get("poster_bytes")
                if probe_media_type == "video" and poster_bytes:
                    try:
                        poster_key = storage.build_object_key(
                            category=f"users/{current_user.id}/posters",
                            filename="poster.jpg",
                            content_type="image/jpeg",
                        )
                        poster_stored = await storage.put_bytes(
                            poster_bytes,
                            object_key=poster_key,
                            content_type="image/jpeg",
                        )
                        uploaded_keys.append(poster_stored.object_key)
                        video_poster_url = poster_stored.public_url
                    except Exception:
                        video_poster_url = None

        effective_thumb_url = video_poster_url or stored.thumbnail_url
        clean_title = file.filename or "上传素材"

        if ephemeral:
            resp_eph: dict[str, Any] = {
                "id": f"eph_{uuid.uuid4().hex[:16]}",
                "media_type": media_type,
                "title": clean_title,
                "url": stored.public_url,
                "thumbnail_url": effective_thumb_url or stored.public_url,
            }
            return _attach_probed_media_meta(resp_eph, probed_meta)

        clean_folder = (folder or "").strip() or None
        meta_dict: dict[str, Any] = {
            "user_id": current_user.id,
            "title": clean_title,
            "source": "upload",
            "entry_kind": "upload",
            **({"entry_kind": "derived", "operation": operation} if media_type == "image" and operation else {}),
            "space_type": eff_space,
            "folder": clean_folder,
            "saved": True,
        }
        if eff_team_id:
            meta_dict["team_id"] = eff_team_id
        _attach_probed_media_meta(meta_dict, probed_meta)

        asset = Asset(
            id=receipt_id,
            canvas_id=None,
            media_type=media_type,
            storage_provider=stored.provider,
            object_key=stored.object_key,
            public_url=stored.public_url,
            thumbnail_url=effective_thumb_url,
            mime_type=stored.content_type,
            file_size=stored.size,
            meta=meta_dict,
        )
        db.add(asset)
        await db.commit()
    except BaseException as exc:
        try:
            await db.rollback()
        except BaseException:
            pass
        if uploaded_keys:
            await cleanup_orphan_storage_keys(storage, uploaded_keys)
        if receipt_id and isinstance(exc, IntegrityError):
            # A second API process may have committed this same item first.
            if receipt := await _import_receipt(db, receipt_owner, receipt_id):
                return receipt
        raise
    await db.refresh(asset)

    resp: dict[str, Any] = {
        "id": asset.id,
        "media_type": media_type,
        "title": clean_title,
        "url": stored.public_url,
        "thumbnail_url": effective_thumb_url or stored.public_url,
    }
    return _attach_probed_media_meta(resp, meta_dict)


@router.post("/upload-presign")
async def create_asset_upload_presign(
    payload: UploadPresignRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Issue a short-lived direct browser PUT URL (e.g. TOS) or signal `mode='proxy'` fallback."""
    media_type, max_bytes, effective_ct = _classify_upload_strict(payload.filename, payload.content_type)

    if payload.file_size <= 0:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if payload.file_size > max_bytes:
        max_mb = max_bytes // (1024 * 1024)
        raise HTTPException(status_code=413, detail=f"{media_type} 文件大小不能超过 {max_mb}MB")

    eff_space = payload.space_type if payload.space_type in ("personal", "team") else "personal"
    eff_team_id: str | None = None
    verified_ephemeral_cid: str | None = None
    if payload.ephemeral:
        raw_cid_p = (payload.canvas_id or "").strip()
        if raw_cid_p:
            if any(bad in raw_cid_p for bad in ("/", "\\", "..", "\x00")):
                raise HTTPException(status_code=400, detail="非法的画布 ID")
            cvs_presign = await db.get(Canvas, raw_cid_p)
            if not await has_canvas_access(db, cvs_presign, current_user.id):
                raise HTTPException(status_code=403, detail="无权访问该画布")
            assert cvs_presign is not None
            verified_ephemeral_cid = cvs_presign.id
            presign_category = f"canvas/{verified_ephemeral_cid}/ephemeral_masks"
        else:
            presign_category = f"users/{current_user.id}/ephemeral_masks"
    else:
        if eff_space == "team":
            eff_team_id = await resolve_team_id_for_asset_write(db, current_user.id, payload.team_id, raise_http=True)
        presign_category = f"users/{current_user.id}"

    await release_readonly_tx(db)

    storage = get_storage_provider()
    object_key = storage.build_object_key(
        category=presign_category,
        filename=payload.filename,
        content_type=effective_ct,
    )
    presigned = await storage.create_presigned_put(
        object_key=object_key,
        content_type=effective_ct,
        content_length=payload.file_size,
        expires_seconds=DIRECT_UPLOAD_PRESIGN_EXPIRES_SEC,
    )
    if presigned is None:
        return {"mode": "proxy"}

    clean_title = (Path(payload.filename.replace("\\", "/")).name or "上传素材")[:255]
    clean_folder = (payload.folder or "").strip()[:80] or None
    token_claims: dict[str, Any] = {
        "object_key": object_key,
        "media_type": media_type,
        "content_type": effective_ct,
        "expected_size": payload.file_size,
        "max_bytes": max_bytes,
        "title": clean_title,
        "space_type": eff_space,
        "team_id": eff_team_id,
        "folder": clean_folder,
        "operation": payload.operation,
        "ephemeral": bool(payload.ephemeral),
        "canvas_id": verified_ephemeral_cid,
    }
    upload_token = create_scoped_token(
        current_user.id,
        purpose=_DIRECT_UPLOAD_TOKEN_PURPOSE,
        expires_minutes=DIRECT_UPLOAD_TOKEN_EXPIRES_SEC / 60,
        extra_claims=token_claims,
    )
    return {
        "mode": "direct",
        "upload_url": presigned.upload_url,
        "method": presigned.method,
        "headers": presigned.headers,
        "expires_seconds": presigned.expires_seconds,
        "upload_token": upload_token,
    }


@router.post("/upload-complete", status_code=status.HTTP_201_CREATED)
async def complete_asset_direct_upload(
    payload: UploadCompleteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Verify a direct-uploaded object via HEAD, probe media metadata, and register it in the Asset Library."""
    claims = decode_scoped_token(
        payload.upload_token,
        expected_purpose=_DIRECT_UPLOAD_TOKEN_PURPOSE,
    )
    if claims is None:
        raise HTTPException(status_code=400, detail="无效或已过期的上传凭证，请重新上传")

    if claims.get("purpose") != _DIRECT_UPLOAD_TOKEN_PURPOSE:
        raise HTTPException(status_code=400, detail="无效的上传凭证类型")
    if claims.get("sub") != current_user.id:
        raise HTTPException(status_code=403, detail="无权确认其他用户的上传凭证")

    object_key = str(claims.get("object_key") or "").strip()
    is_ephemeral = bool(claims.get("ephemeral"))
    claims_cid = str(claims.get("canvas_id") or "").strip() if is_ephemeral else ""
    if is_ephemeral and claims_cid:
        if any(bad in claims_cid for bad in ("/", "\\", "..", "\x00")):
            raise HTTPException(status_code=400, detail="非法的上传对象路径")
        expected_prefix = f"canvas/{claims_cid}/ephemeral_masks/"
    elif is_ephemeral:
        expected_prefix = f"users/{current_user.id}/ephemeral_masks/"
    else:
        expected_prefix = f"users/{current_user.id}/"
    if not object_key or not object_key.startswith(expected_prefix) or ".." in object_key.split("/"):
        raise HTTPException(status_code=400, detail="非法的上传对象路径")
    if is_ephemeral and claims_cid:
        cvs_chk = await db.get(Canvas, claims_cid)
        if not await has_canvas_access(db, cvs_chk, current_user.id):
            raise HTTPException(status_code=403, detail="无权访问该画布")

    media_type = str(claims.get("media_type") or "")
    effective_ct = str(claims.get("content_type") or "application/octet-stream")
    expected_size = int(claims.get("expected_size") or 0)
    max_bytes = int(claims.get("max_bytes") or 0)
    clean_title = str(claims.get("title") or "上传素材")[:255]
    eff_space = str(claims.get("space_type") or "personal")
    eff_team_id = claims.get("team_id")
    clean_folder = claims.get("folder") or None

    if media_type not in ("image", "video", "audio", "text") or max_bytes <= 0:
        raise HTTPException(status_code=400, detail="上传凭证元数据异常")

    receipt_id = None
    if payload.import_id:
        if eff_space != "personal" or is_ephemeral or eff_team_id or clean_folder or claims.get("operation"):
            raise HTTPException(400, "仅首页个人素材导入支持续传")
        receipt_id = import_asset_id(receipt_owner := current_user.id, payload.import_id)
        if receipt := await _import_receipt(db, current_user.id, receipt_id):
            return receipt

    def _existing_asset_response(existing_asset: Asset) -> dict[str, Any]:
        existing_meta = dict(existing_asset.meta or {})
        if existing_meta.get("user_id") != current_user.id:
            raise HTTPException(status_code=403, detail="该对象已归属其他用户")
        resp_ex: dict[str, Any] = {
            "id": existing_asset.id,
            "media_type": existing_asset.media_type,
            "title": str(existing_meta.get("title") or clean_title),
            "url": existing_asset.public_url,
            "thumbnail_url": existing_asset.thumbnail_url or existing_asset.public_url,
        }
        return _attach_probed_media_meta(resp_ex, existing_meta)

    # Release any auth read-only tx BEFORE waiting on per-object_key deduplication locks.
    await release_readonly_tx(db)
    local_lock = _get_local_upload_complete_lock(object_key)
    async with local_lock:
        redis_lock = await _acquire_upload_complete_redis_lock(object_key, ttl_seconds=30)
        try:
            if not is_ephemeral:
                # Idempotent retry support: if this exact object_key was already registered by the user, return it
                existing = await db.scalar(select(Asset).where(Asset.object_key == object_key))
                if existing is not None:
                    return _existing_asset_response(existing)

                eff_space = eff_space if eff_space in ("personal", "team") else "personal"
                if eff_space == "team":
                    eff_team_id = await resolve_team_id_for_asset_write(
                        db,
                        current_user.id,
                        str(eff_team_id) if eff_team_id else None,
                        raise_http=True,
                    )
                else:
                    eff_team_id = None
            else:
                eff_team_id = None

            storage = get_storage_provider()
            await release_readonly_tx(db)
            head = await storage.head_object(object_key)
            if head is None:
                raise HTTPException(status_code=400, detail="文件尚未上传完成或已失效，请重新上传")

            async def _cleanup_bad_upload() -> None:
                try:
                    await storage.delete(object_key)
                except Exception:
                    pass

            if head.size <= 0:
                await _cleanup_bad_upload()
                raise HTTPException(status_code=400, detail="上传文件为空")
            if head.size > max_bytes:
                await _cleanup_bad_upload()
                max_mb = max_bytes // (1024 * 1024)
                raise HTTPException(status_code=413, detail=f"{media_type} 文件大小不能超过 {max_mb}MB")
            if expected_size > 0 and head.size != expected_size:
                await _cleanup_bad_upload()
                raise HTTPException(status_code=400, detail="上传文件大小与签名信息不一致，请重新上传")

            actual_ct = (head.content_type or effective_ct).split(";", 1)[0].strip().lower()
            if actual_ct in _DISALLOWED_UPLOAD_MIME_TYPES:
                await _cleanup_bad_upload()
                raise HTTPException(status_code=400, detail="不支持的文件格式")
            if actual_ct and actual_ct not in ("application/octet-stream", "binary/octet-stream"):
                actual_info = _ALLOWED_UPLOAD_MIME_MAP.get(actual_ct)
                if actual_info is None or actual_info[0] != media_type:
                    await _cleanup_bad_upload()
                    raise HTTPException(status_code=400, detail="不支持的文件格式")

            prefix = None
            # Verify binary magic bytes for direct-uploaded media via range-GET (P1-8 / Contract 1).
            if media_type in ("image", "video", "audio") and hasattr(storage, "get_prefix_bytes"):
                ext = Path(object_key).suffix.lower() or Path(clean_title).suffix.lower() or None
                prefix = await storage.get_prefix_bytes(
                    object_key, max_bytes=_IMAGE_HEADER_BYTES if media_type == "image" else 512
                )
                if prefix is None:
                    supports_prefix = getattr(
                        type(storage), "get_prefix_bytes", None
                    ) is not StorageProvider.get_prefix_bytes or "get_prefix_bytes" in getattr(storage, "__dict__", {})
                    if supports_prefix:
                        raise HTTPException(
                            status_code=503,
                            detail="存储读取暂时不可用，无法校验文件头，请稍后重试",
                        )
                else:
                    try:
                        _validate_upload_magic_bytes(prefix, media_type=media_type, ext=ext)
                    except HTTPException:
                        await _cleanup_bad_upload()
                        raise

            public_url = storage.get_public_url(object_key)
            thumbnail_url = storage.get_thumbnail_url(object_key) if effective_ct.startswith("image/") else None

            image_meta = await asyncio.to_thread(_image_header_meta, prefix) if media_type == "image" else {}
            if is_ephemeral:
                return {
                    "id": f"eph_{uuid.uuid4().hex[:16]}",
                    "media_type": media_type,
                    "title": clean_title,
                    "url": public_url,
                    "thumbnail_url": thumbnail_url or public_url,
                    **image_meta,
                }

            # Graded probing AFTER `release_readonly_tx(db)` and BEFORE `pg_advisory_xact_lock` / DB writes.
            operation = claims.get("operation")
            probed_meta: dict[str, Any] = image_meta
            new_poster_key: str | None = None
            if media_type in ("video", "audio"):
                probed_meta = await _probe_storage_object_graded(
                    storage,
                    object_key=object_key,
                    media_type=media_type,
                    file_size=head.size,
                    filename=clean_title,
                    timeout_sec=8.0,
                )
                poster_bytes = probed_meta.get("poster_bytes")
                if media_type == "video" and poster_bytes:
                    try:
                        poster_key_cand = storage.build_object_key(
                            category=f"users/{current_user.id}/posters",
                            filename="poster.jpg",
                            content_type="image/jpeg",
                        )
                        poster_stored = await storage.put_bytes(
                            poster_bytes,
                            object_key=poster_key_cand,
                            content_type="image/jpeg",
                        )
                        new_poster_key = poster_stored.object_key
                        thumbnail_url = poster_stored.public_url
                    except Exception:
                        new_poster_key = None

            meta_dict: dict[str, Any] = {
                "user_id": current_user.id,
                "title": clean_title,
                "source": "upload",
                "entry_kind": "upload",
                **({"entry_kind": "derived", "operation": operation} if media_type == "image" and operation else {}),
                "space_type": eff_space,
                "folder": clean_folder,
                "saved": True,
            }
            if eff_team_id:
                meta_dict["team_id"] = eff_team_id
            _attach_probed_media_meta(meta_dict, probed_meta)

            try:
                # Serialize concurrent DB registration on PostgreSQL without a UNIQUE constraint on object_key.
                if _is_postgres(db):
                    await db.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                        {"k": f"upload_complete:{object_key}"},
                    )
                existing_after = await db.scalar(select(Asset).where(Asset.object_key == object_key))
                if existing_after is not None:
                    resp_existing = _existing_asset_response(existing_after)
                    await db.rollback()
                    if new_poster_key:
                        await cleanup_orphan_storage_keys(storage, [new_poster_key])
                    return resp_existing

                asset = Asset(
                    id=receipt_id,
                    canvas_id=None,
                    media_type=media_type,
                    storage_provider=storage.name,
                    object_key=object_key,
                    public_url=public_url,
                    thumbnail_url=thumbnail_url,
                    mime_type=effective_ct,
                    file_size=head.size,
                    meta=meta_dict,
                )
                db.add(asset)
                await db.commit()
                await db.refresh(asset)
            except BaseException as exc:
                try:
                    await db.rollback()
                except BaseException:
                    pass
                # Clean up ONLY newly created poster_key; NEVER delete the user's uploaded object_key.
                if new_poster_key:
                    await cleanup_orphan_storage_keys(storage, [new_poster_key])
                if receipt_id and isinstance(exc, IntegrityError):
                    if receipt := await _import_receipt(db, receipt_owner, receipt_id):
                        return receipt
                raise

            resp_done: dict[str, Any] = {
                "id": asset.id,
                "media_type": media_type,
                "title": clean_title,
                "url": public_url,
                "thumbnail_url": thumbnail_url or public_url,
            }
            return _attach_probed_media_meta(resp_done, meta_dict)
        finally:
            await _release_upload_complete_redis_lock(redis_lock)


@router.post("/from-node/{node_id}", status_code=status.HTTP_201_CREATED)
async def save_node_to_assets(
    node_id: str,
    payload: SaveFromNodePayload | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Bookmark/save a node's generated result into the user's or team's Asset Library."""
    node = await get_accessible_node(db, node_id, current_user.id)

    out = dict(node.output or {})
    url = str(out.get("url") or "")
    text_val = str(out.get("text") or "")
    if not url and not text_val:
        raise HTTPException(status_code=400, detail="该节点尚无已生成内容可保存")

    storage = get_storage_provider()
    if not url and text_val:
        raw = text_val.encode("utf-8")
        key = storage.build_object_key(
            category=f"users/{current_user.id}",
            filename=f"{node.id}.md",
            content_type="text/markdown",
        )
        stored = await storage.put_bytes(raw, object_key=key, content_type="text/markdown")
        url = stored.public_url
        mime = "text/markdown"
        size = stored.size
        provider_name = stored.provider
        obj_key = stored.object_key
    else:
        clean_url = url.strip()
        raw_out_obj_key = str(out.get("object_key") or "").strip()
        url_is_internal = is_internal_storage_url(clean_url, storage=storage) or not clean_url.lower().startswith(
            ("http://", "https://")
        )
        obj_key_is_internal = bool(
            raw_out_obj_key
            and (
                is_internal_storage_url(raw_out_obj_key, storage=storage)
                or not raw_out_obj_key.lower().startswith(("http://", "https://"))
            )
        )
        url_key: str | None = None
        explicit_key: str | None = None
        if url_is_internal:
            url_key = extract_storage_object_key(clean_url, object_key=clean_url, storage=storage)
            if url_key is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="无权保存非法的内部存储素材路径",
                )
        if obj_key_is_internal:
            explicit_key = extract_storage_object_key(
                "",
                object_key=raw_out_obj_key,
                storage=storage,
            )
            if explicit_key is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="无权保存非法的内部存储素材键值",
                )
        if url_key is not None and explicit_key is not None and url_key != explicit_key:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="节点素材地址与存储键值不一致",
            )
        for resolved_key in dict.fromkeys(k for k in (url_key, explicit_key) if k is not None):
            if not await is_storage_object_key_authorized(
                resolved_key,
                db=db,
                requester_user_id=current_user.id,
                canvas_id=node.canvas_id,
                allow_unauthenticated_same_canvas=False,
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="无权保存未授权的内部存储素材",
                )

        mime = str(out.get("mime_type") or "application/octet-stream")
        size = 0
        provider_name = str(out.get("storage_provider") or "local")
        obj_key = url_key or explicit_key or clean_url
        url = clean_url

    raw_thumb = str(out.get("thumbnail_url") or "").strip()
    safe_thumb = raw_thumb or url
    if (
        raw_thumb
        and raw_thumb != url
        and (
            is_internal_storage_url(raw_thumb, storage=storage)
            or not raw_thumb.lower().startswith(("http://", "https://"))
        )
    ):
        thumb_key = extract_storage_object_key(raw_thumb, object_key=raw_thumb, storage=storage)
        if not thumb_key or not await is_storage_object_key_authorized(
            thumb_key,
            db=db,
            requester_user_id=current_user.id,
            canvas_id=node.canvas_id,
            allow_unauthenticated_same_canvas=False,
        ):
            safe_thumb = url

    space = payload.space_type if payload and payload.space_type in ("personal", "team") else "personal"
    folder = (payload.folder or "").strip() or None if payload else None
    eff_team_id: str | None = None
    node_cvs = await db.get(Canvas, node.canvas_id)
    if space == "team":
        eff_team_id = await resolve_team_id_for_asset_write(
            db,
            current_user.id,
            payload.team_id if payload else None,
            fallback_canvas=node_cvs,
            raise_http=True,
        )

    meta_dict: dict[str, Any] = {
        "user_id": current_user.id,
        "title": node.title or node.node_type,
        "prompt": str((node.config or {}).get("prompt") or ""),
        "text": text_val[:1000] if text_val else "",
        "space_type": space,
        "folder": folder,
        "saved": True,
    }
    _attach_probed_media_meta(meta_dict, out)
    meta_dict.update(entry_kind="snapshot", origin_version=out.get("active_version"))
    for key in ("source", "model_id", "operation", "track_type", "purpose"):
        if out.get(key):
            meta_dict[key] = out[key]
    if out.get("is_uploaded"):
        meta_dict["source"] = "upload"
    if not meta_dict.get("purpose") and meta_dict.get("source") != "upload":
        meta_dict["purpose"] = ((node.config or {}).get("params") or {}).get("purpose")
    if eff_team_id:
        meta_dict["team_id"] = eff_team_id

    same_space_canvas = (
        node_cvs is not None and space == node_cvs.space_type and (space != "team" or eff_team_id == node_cvs.team_id)
    )
    if same_space_canvas:
        meta_dict["source_node_id"] = node.id
    asset = Asset(
        canvas_id=node.canvas_id if same_space_canvas else None,
        media_type=node.node_type,
        storage_provider=provider_name,
        object_key=obj_key,
        public_url=url,
        thumbnail_url=safe_thumb,
        mime_type=mime,
        file_size=size,
        meta=meta_dict,
    )
    db.add(asset)
    await db.commit()
    await db.refresh(asset)
    return _serialize_asset(asset)


def _safe_zip_name(raw_name: str, fallback_ext: str, used: set[str]) -> str:
    base = re.sub(r'[\\/:*?"<>|]+', "_", raw_name.strip() or "item")
    if "." not in Path(base).name and fallback_ext:
        base = f"{base}{fallback_ext}"
    candidate = base
    idx = 2
    while candidate.lower() in used:
        stem = Path(base).stem
        ext = Path(base).suffix
        candidate = f"{stem}_{idx}{ext}"
        idx += 1
    used.add(candidate.lower())
    return candidate


async def _resolve_url_bytes(
    url: str,
    storage: StorageProvider,
    user_id: str,
    *,
    db: AsyncSession | None = None,
    canvas_id: str | None = None,
    object_key: str | None = None,
    is_preauthorized: bool = False,
) -> tuple[bytes | None, str]:
    max_dl = 50 * 1024 * 1024
    clean_url = (url or "").strip()
    raw_ok_str = str(object_key or "").strip()
    has_internal_key_hint = bool(
        raw_ok_str
        and (
            is_internal_storage_url(raw_ok_str, storage=storage)
            or not raw_ok_str.lower().startswith(("http://", "https://"))
        )
    )
    if is_internal_storage_url(clean_url, storage=storage) or has_internal_key_hint:
        obj_key = extract_storage_object_key(
            clean_url,
            object_key=object_key,
            storage=storage,
        )
        if obj_key is None:
            return None, ""
        if not is_preauthorized and not await is_storage_object_key_authorized(
            obj_key,
            db=db,
            requester_user_id=user_id,
            canvas_id=canvas_id,
            allow_unauthenticated_same_canvas=False,
        ):
            return None, ""
        try:
            data = await storage.get_bytes(obj_key, max_bytes=max_dl)
        except StorageObjectTooLargeError:
            return None, ""
        if data is not None:
            return data, Path(obj_key).suffix or ".bin"
        return None, ""

    if clean_url.startswith(("http://", "https://")):
        try:
            current_url = clean_url
            async with create_ssrf_safe_async_client(timeout=20.0, follow_redirects=False) as client:
                for _hop in range(4):
                    if is_internal_storage_url(current_url, storage=storage):
                        return None, ""
                    if not await is_safe_remote_http_url(current_url):
                        return None, ""
                    async with client.stream("GET", current_url) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("location", "").strip()
                            if not loc:
                                return None, ""
                            current_url = urljoin(current_url, loc)
                            continue
                        if resp.status_code == 200:
                            chunks: list[bytes] = []
                            total = 0
                            async for chunk in resp.aiter_bytes(chunk_size=65536):
                                total += len(chunk)
                                if total > max_dl:
                                    return None, ""
                                chunks.append(chunk)
                            ext = Path(current_url.split("?", 1)[0]).suffix or ".bin"
                            return b"".join(chunks), ext
                        return None, ""
        except Exception:
            return None, ""
    return None, ""


def _build_attachment_content_disposition(raw_filename: str | None, fallback_ext: str = "") -> str:
    base = Path((raw_filename or "").replace("\\", "/")).name
    base = re.sub(r'[\x00-\x1f\x7f\\/:*?"<>|]+', "_", base).strip(" .")
    if not base:
        base = "download"
    clean_fallback = (fallback_ext or "").strip()
    if clean_fallback and not clean_fallback.startswith("."):
        clean_fallback = f".{clean_fallback}"
    if clean_fallback and not re.fullmatch(r"\.[A-Za-z0-9]{1,16}", clean_fallback):
        clean_fallback = ""
    cur_suffix = Path(base).suffix
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,16}", cur_suffix) and clean_fallback:
        base = f"{base}{clean_fallback}"
    p_base = Path(base)
    valid_ext = p_base.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", p_base.suffix) else ""
    if len(base) > 200:
        if valid_ext:
            max_stem_len = max(1, 200 - len(valid_ext))
            stem = p_base.stem[:max_stem_len].rstrip(" .") or "download"
            base = f"{stem}{valid_ext}"
        else:
            base = base[:200].rstrip(" .") or "download"
    p = Path(base)
    ascii_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", p.stem).strip("_-") or "download"
    ascii_suffix = p.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", p.suffix) else ""
    ascii_name = f"{ascii_stem}{ascii_suffix}"
    utf8_quoted = quote(base, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_quoted}"


def _node_output_contains_url(out: Any, target_url: str) -> bool:
    if not isinstance(out, dict):
        return False
    for key in (
        "url",
        "dubbed_video_url",
        "thumbnail_url",
        "last_frame_url",
        "subtitle_srt_url",
        "subtitle_source_srt_url",
    ):
        if str(out.get(key) or "").strip() == target_url:
            return True
    versions = out.get("versions")
    if isinstance(versions, list):
        for v in versions:
            if not isinstance(v, dict):
                continue
            for vkey in ("url", "dubbed_video_url", "thumbnail_url"):
                if str(v.get(vkey) or "").strip() == target_url:
                    return True
    return False


def _safe_download_mime(raw_mime: str | None, ext: str = "") -> str:
    clean = (raw_mime or "").split(";", 1)[0].strip().lower()
    if clean and clean not in _DISALLOWED_UPLOAD_MIME_TYPES:
        return clean
    if ext:
        guessed = _EXT_TO_MIME.get(ext.lower()) or mimetypes.guess_type(f"f{ext}")[0]
        if guessed and guessed.lower() not in _DISALLOWED_UPLOAD_MIME_TYPES:
            return guessed.lower()
    return "application/octet-stream"


@router.get("/download-proxy")
async def download_asset_proxy(
    url: str | None = Query(default=None, max_length=4096),
    asset_id: str | None = Query(default=None, max_length=128),
    filename: str | None = Query(default=None, max_length=255),
    canvas_id: str | None = Query(default=None, max_length=128),
    node_id: str | None = Query(default=None, max_length=128),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    node_receipt: Annotated[str | None, Query(max_length=64)] = None,
) -> Response:
    """Authorized same-origin attachment proxy streaming internal storage or SSRF-safe media bytes."""
    clean_asset_id = (asset_id or "").strip() or None
    clean_url = (url or "").strip() or None
    clean_canvas_id = (canvas_id or "").strip() or None
    clean_node_id = (node_id or "").strip() or None
    if node_receipt is not None:
        if not clean_node_id or clean_asset_id or clean_url:
            raise HTTPException(status_code=400, detail="请按交付记录选择节点")
        node = await db.get(CanvasNode, clean_node_id, populate_existing=True)
        canvas = await db.get(Canvas, node.canvas_id) if node else None
        if not node or not canvas or not await has_canvas_access(db, canvas, current_user.id):
            raise HTTPException(status_code=409, detail="交付内容已不可用，请重新核对")
        if content_key(node) != node_receipt or output_problem(node):
            raise HTTPException(status_code=409, detail="交付版本已变更，请重新核对后下载")
        clean_canvas_id = node.canvas_id
        clean_url = str((node.output or {}).get("url") or "").strip()
    if not clean_asset_id and not clean_url:
        raise HTTPException(status_code=400, detail="请提供 url 或 asset_id")

    storage = get_storage_provider()
    resolved_obj_key: str | None = None
    target_http_url: str | None = None
    fallback_name = (filename or "").strip() or None
    hinted_mime: str | None = None

    if clean_asset_id is not None:
        asset = await db.get(Asset, clean_asset_id)
        if asset is None:
            raise HTTPException(status_code=404, detail="素材不存在")
        meta = dict(asset.meta or {})
        accessible_tids = await get_user_team_ids(db, current_user.id)
        is_own = await is_asset_owner(
            db,
            asset,
            meta,
            current_user.id,
            accessible_team_ids=accessible_tids,
        )
        is_team_vis = (
            True
            if is_own
            else await is_team_asset_visible(
                db,
                asset,
                meta,
                accessible_tids=accessible_tids,
            )
        )
        if not is_own and not is_team_vis:
            raise HTTPException(status_code=404, detail="素材不存在")

        hinted_mime = asset.mime_type
        if not fallback_name:
            fallback_name = str(meta.get("title") or "").strip() or Path(asset.object_key or asset.public_url).name
        cand_key = extract_storage_object_key(
            asset.public_url,
            object_key=asset.object_key,
            storage=storage,
        )
        if cand_key is not None:
            resolved_obj_key = cand_key
        elif (asset.public_url or "").strip().lower().startswith(("http://", "https://")):
            target_http_url = asset.public_url.strip()
        else:
            raise HTTPException(status_code=404, detail="无法定位素材源文件")
    else:
        assert clean_url is not None
        low_u = clean_url.lower()
        if low_u.startswith(("javascript:", "vbscript:", "data:", "file:", "blob:", "ftp:")):
            raise HTTPException(status_code=400, detail="不支持的下载地址")

        is_internal = is_internal_storage_url(clean_url, storage=storage) or clean_url.startswith("/static/storage/")
        if is_internal:
            cand_key = extract_storage_object_key(clean_url, storage=storage)
            if cand_key is None:
                raise HTTPException(status_code=403, detail="无权下载非法的内部存储路径")
            eff_canvas_id: str | None = None
            if clean_canvas_id:
                cvs = await db.get(Canvas, clean_canvas_id)
                if await has_canvas_access(db, cvs, current_user.id):
                    eff_canvas_id = clean_canvas_id
            if not await is_storage_object_key_authorized(
                cand_key,
                db=db,
                requester_user_id=current_user.id,
                canvas_id=eff_canvas_id,
                allow_unauthenticated_same_canvas=False,
            ):
                raise HTTPException(status_code=403, detail="无权下载该存储素材")
            resolved_obj_key = cand_key
            if not fallback_name:
                fallback_name = Path(cand_key).name
        elif low_u.startswith(("http://", "https://")):
            if not await is_safe_remote_http_url(clean_url):
                raise HTTPException(status_code=400, detail="不支持下载该外部地址")
            ext_url_authorized = False
            if clean_canvas_id:
                cvs = await db.get(Canvas, clean_canvas_id)
                if await has_canvas_access(db, cvs, current_user.id):
                    if clean_node_id:
                        target_nd_out = await db.scalar(
                            select(CanvasNode.output).where(
                                CanvasNode.id == clean_node_id,
                                CanvasNode.canvas_id == clean_canvas_id,
                            )
                        )
                        if _node_output_contains_url(target_nd_out, clean_url):
                            ext_url_authorized = True
                    else:
                        cvs_node_outs = (
                            await db.scalars(select(CanvasNode.output).where(CanvasNode.canvas_id == clean_canvas_id))
                        ).all()
                        if any(_node_output_contains_url(o, clean_url) for o in cvs_node_outs):
                            ext_url_authorized = True
                        else:
                            cvs_ast_hit = await db.scalar(
                                select(Asset.id)
                                .where(
                                    Asset.canvas_id == clean_canvas_id,
                                    Asset.public_url == clean_url,
                                )
                                .limit(1)
                            )
                            if cvs_ast_hit is not None:
                                ext_url_authorized = True
            elif clean_node_id:
                target_nd = await db.get(CanvasNode, clean_node_id)
                if target_nd is not None:
                    target_cvs = await db.get(Canvas, target_nd.canvas_id)
                    if await has_canvas_access(db, target_cvs, current_user.id) and _node_output_contains_url(
                        target_nd.output, clean_url
                    ):
                        ext_url_authorized = True
            if not ext_url_authorized:
                cand_assets = list(
                    (await db.scalars(select(Asset).where(Asset.public_url == clean_url).limit(20))).all()
                )
                if cand_assets:
                    accessible_tids = await get_user_team_ids(db, current_user.id)
                    for cand_a in cand_assets:
                        cand_meta = dict(cand_a.meta or {})
                        if await is_asset_owner(
                            db,
                            cand_a,
                            cand_meta,
                            current_user.id,
                            accessible_team_ids=accessible_tids,
                        ) or await is_team_asset_visible(
                            db,
                            cand_a,
                            cand_meta,
                            accessible_tids=accessible_tids,
                        ):
                            ext_url_authorized = True
                            break
            if not ext_url_authorized:
                raise HTTPException(status_code=403, detail="无权代理下载未关联当前账号或画布的外部地址")
            target_http_url = clean_url
            if not fallback_name:
                fallback_name = Path(clean_url.split("?", 1)[0]).name or "download"
        else:
            raise HTTPException(status_code=400, detail="不支持的下载地址")

    # Release DB read transaction strictly BEFORE streaming bytes over disk / network.
    await release_readonly_tx(db)

    base_headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    }

    if resolved_obj_key is not None:
        obj_ext = Path(resolved_obj_key).suffix.lower()
        eff_mime = _safe_download_mime(hinted_mime, obj_ext)
        disp = _build_attachment_content_disposition(filename or fallback_name or Path(resolved_obj_key).name, obj_ext)

        # 1. Local storage -> direct async chunked disk stream
        if isinstance(storage, LocalStorageProvider) or (
            getattr(storage, "name", "") == "local" and hasattr(storage, "_resolve_safe_path")
        ):
            try:
                local_path = storage._resolve_safe_path(resolved_obj_key)  # type: ignore[attr-defined]
            except ValueError as exc:
                raise HTTPException(status_code=403, detail="非法的存储对象路径") from exc
            if not isinstance(local_path, Path) or not local_path.is_file():
                raise HTTPException(status_code=404, detail="素材文件不存在")
            file_size = (await asyncio.to_thread(local_path.stat)).st_size

            async def _local_stream() -> AsyncIterator[bytes]:
                fp = await asyncio.to_thread(open, local_path, "rb")
                try:
                    while True:
                        chunk = await asyncio.to_thread(fp.read, _DOWNLOAD_PROXY_CHUNK_BYTES)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    await asyncio.to_thread(fp.close)

            return StreamingResponse(
                _local_stream(),
                media_type=eff_mime,
                headers={
                    **base_headers,
                    "Content-Disposition": disp,
                    "Content-Length": str(file_size),
                },
            )

        # 2. Cloud storage -> stream via short-lived presigned GET URL (falls back to get_bytes if unsupported)
        presigned_get: str | None = None
        try:
            presigned_get = await storage.create_presigned_get(resolved_obj_key, expires_seconds=300)
        except Exception:
            presigned_get = None

        if isinstance(presigned_get, str) and presigned_get.strip().lower().startswith(("http://", "https://")):
            client = create_ssrf_safe_async_client(
                timeout=httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0),
                follow_redirects=False,
                allow_configured_storage=True,
            )
            try:
                req = client.build_request("GET", presigned_get.strip())
                resp = await client.send(req, stream=True)
            except Exception as exc:
                await client.aclose()
                raise HTTPException(status_code=502, detail="读取存储文件失败") from exc
            if resp.status_code != 200:
                status_c = resp.status_code
                await resp.aclose()
                await client.aclose()
                raise HTTPException(
                    status_code=404 if status_c == 404 else 502,
                    detail="素材文件不存在或暂不可用",
                )
            resp_ct = _safe_download_mime(resp.headers.get("content-type") or eff_mime, obj_ext)
            resp_headers: dict[str, str] = {
                **base_headers,
                "Content-Disposition": disp,
            }
            clen = resp.headers.get("content-length")
            if clen and clen.isdigit():
                resp_headers["Content-Length"] = clen

            async def _cloud_stream() -> AsyncIterator[bytes]:
                try:
                    async for chunk in resp.aiter_bytes(chunk_size=_DOWNLOAD_PROXY_CHUNK_BYTES):
                        yield chunk
                finally:
                    with contextlib.suppress(Exception):
                        await resp.aclose()
                    with contextlib.suppress(Exception):
                        await client.aclose()

            return StreamingResponse(_cloud_stream(), media_type=resp_ct, headers=resp_headers)

        # Fallback: direct SDK `get_bytes` (e.g. mock providers without presigned GET)
        try:
            raw_bytes = await storage.get_bytes(resolved_obj_key, max_bytes=MAX_VIDEO_BYTES)
        except StorageObjectTooLargeError as exc:
            raise HTTPException(status_code=413, detail="文件超过代理下载大小上限") from exc
        if raw_bytes is None:
            raise HTTPException(status_code=404, detail="素材文件不存在")
        return Response(
            content=raw_bytes,
            media_type=eff_mime,
            headers={
                **base_headers,
                "Content-Disposition": disp,
                "Content-Length": str(len(raw_bytes)),
            },
        )

    # 3. External public HTTP(S) URL -> SSRF-safe streaming proxy with redirect validation
    assert target_http_url is not None
    client = create_ssrf_safe_async_client(
        timeout=httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0),
        follow_redirects=False,
    )
    current_url = target_http_url
    resp_ext: httpx.Response | None = None
    try:
        for _hop in range(4):
            if is_internal_storage_url(current_url, storage=storage):
                raise HTTPException(status_code=403, detail="禁止重定向到内部存储地址")
            if not await is_safe_remote_http_url(current_url):
                raise HTTPException(status_code=400, detail="不支持下载该外部地址")
            req = client.build_request("GET", current_url)
            cand_resp = await client.send(req, stream=True)
            if cand_resp.status_code in (301, 302, 303, 307, 308):
                loc = cand_resp.headers.get("location", "").strip()
                await cand_resp.aclose()
                if not loc:
                    raise HTTPException(status_code=502, detail="目标文件重定向异常")
                current_url = urljoin(current_url, loc)
                continue
            resp_ext = cand_resp
            break
    except HTTPException:
        await client.aclose()
        raise
    except Exception as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail="下载远程文件失败") from exc

    if resp_ext is None:
        await client.aclose()
        raise HTTPException(status_code=502, detail="目标文件重定向次数过多")
    if resp_ext.status_code != 200:
        status_c = resp_ext.status_code
        await resp_ext.aclose()
        await client.aclose()
        raise HTTPException(
            status_code=404 if status_c == 404 else 502,
            detail="无法获取目标文件",
        )

    clen_ext = resp_ext.headers.get("content-length")
    if clen_ext and clen_ext.isdigit() and int(clen_ext) > MAX_VIDEO_BYTES:
        await resp_ext.aclose()
        await client.aclose()
        raise HTTPException(status_code=413, detail="文件超过代理下载大小上限")

    ext_suffix = Path(current_url.split("?", 1)[0]).suffix.lower()
    ext_mime = _safe_download_mime(resp_ext.headers.get("content-type") or hinted_mime, ext_suffix)
    disp_ext = _build_attachment_content_disposition(
        filename or fallback_name or Path(current_url.split("?", 1)[0]).name or "download",
        ext_suffix,
    )
    ext_headers: dict[str, str] = {
        **base_headers,
        "Content-Disposition": disp_ext,
    }
    if clen_ext and clen_ext.isdigit():
        ext_headers["Content-Length"] = clen_ext

    async def _remote_stream() -> AsyncIterator[bytes]:
        transferred = 0
        try:
            async for chunk in resp_ext.aiter_bytes(chunk_size=_DOWNLOAD_PROXY_CHUNK_BYTES):
                transferred += len(chunk)
                if transferred > MAX_VIDEO_BYTES:
                    raise RuntimeError("下载文件体积超过限制")
                yield chunk
        finally:
            with contextlib.suppress(Exception):
                await resp_ext.aclose()
            with contextlib.suppress(Exception):
                await client.aclose()

    return StreamingResponse(_remote_stream(), media_type=ext_mime, headers=ext_headers)


@router.post("/batch-zip")
async def batch_download_zip(
    payload: BatchZipRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Package multiple authorized nodes/assets into a single deduplicated .zip archive."""
    _ = get_settings()
    storage = get_storage_provider()

    raw_targets: list[tuple[str | None, str, str | None, str | None, str | None]] = []
    canvas_cache: dict[str, Canvas | None] = {}
    accessible_tids = await get_user_team_ids(db, current_user.id)

    receipts = payload.node_receipts
    if receipts is not None and (
        not receipts or set(receipts) != set(payload.node_ids) or payload.asset_ids or payload.items
    ):
        raise HTTPException(status_code=400, detail="交付清单与所选文件不一致")
    if payload.node_ids:
        nodes = (
            await db.scalars(
                select(CanvasNode).where(CanvasNode.id.in_(payload.node_ids)).execution_options(populate_existing=True)
            )
        ).all()
        if receipts is not None:
            if len(nodes) != len(receipts):
                raise HTTPException(status_code=409, detail="交付内容有变动，请重新核对")
        for nd in nodes:
            if nd.canvas_id not in canvas_cache:
                canvas_cache[nd.canvas_id] = await db.get(Canvas, nd.canvas_id)
            cvs = canvas_cache[nd.canvas_id]
            if not await has_canvas_access(db, cvs, current_user.id):
                if receipts is not None:
                    raise HTTPException(status_code=409, detail="交付内容已不可用，请重新核对")
                continue
            if receipts is not None:
                if content_key(nd) != receipts[nd.id] or output_problem(nd):
                    raise HTTPException(status_code=409, detail="交付版本已变更，请重新核对后下载")
            out = nd.output or {}
            url = str(out.get("url") or "") or None
            obj_key = str(out.get("object_key") or "") or None
            txt = str(out.get("text") or "") or None
            if receipts is not None and nd.node_type == "text":
                # A text edit can retain the original attachment. Deliver the selected body.
                url = obj_key = None
            if url or obj_key or txt:
                raw_targets.append((url, nd.title or nd.id, txt, nd.canvas_id, obj_key))

    if payload.asset_ids:
        assets = (await db.scalars(select(Asset).where(Asset.id.in_(payload.asset_ids)))).all()
        for ast in assets:
            meta = dict(ast.meta or {})
            is_own = await is_asset_owner(
                db,
                ast,
                meta,
                current_user.id,
                canvas_cache=canvas_cache,
                accessible_team_ids=accessible_tids,
            )
            is_team_ok = await is_team_asset_visible(
                db,
                ast,
                meta,
                accessible_tids=accessible_tids,
                canvas_cache=canvas_cache,
            )
            if not is_own and not is_team_ok:
                continue
            raw_targets.append(
                (
                    ast.public_url,
                    str(meta.get("title") or ast.id),
                    str(meta.get("text") or "") or None,
                    ast.canvas_id,
                    ast.object_key,
                )
            )

    for it in payload.items:
        if it.url or it.text:
            raw_targets.append((it.url, it.filename, it.text, None, None))

    # Pre-authorize all internal storage targets per (obj_key, src_canvas_id) while DB tx is open,
    # then release the read-only transaction before external storage / remote HTTP I/O.
    preauth_by_target: dict[tuple[str, str | None], bool] = {}
    targets_with_auth: list[tuple[str | None, str, str | None, str | None, str | None, bool]] = []
    for url, name, txt, src_canvas_id, obj_key in raw_targets:
        target_preauth = False
        if url or obj_key:
            clean_url = (url or "").strip()
            raw_ok_str = str(obj_key or "").strip()
            has_internal_key_hint = bool(
                raw_ok_str
                and (
                    is_internal_storage_url(raw_ok_str, storage=storage)
                    or not raw_ok_str.lower().startswith(("http://", "https://"))
                )
            )
            if is_internal_storage_url(clean_url, storage=storage) or has_internal_key_hint:
                resolved_key = extract_storage_object_key(
                    clean_url,
                    object_key=obj_key,
                    storage=storage,
                )
                if resolved_key is not None:
                    auth_key = (resolved_key, src_canvas_id)
                    if auth_key not in preauth_by_target:
                        preauth_by_target[auth_key] = await is_storage_object_key_authorized(
                            resolved_key,
                            db=db,
                            requester_user_id=current_user.id,
                            canvas_id=src_canvas_id,
                            allow_unauthenticated_same_canvas=False,
                        )
                    target_preauth = preauth_by_target[auth_key]
                if receipts is not None and not target_preauth:
                    raise HTTPException(status_code=409, detail="交付文件已不可用，请重新核对")
        targets_with_auth.append((url, name, txt, src_canvas_id, obj_key, target_preauth))

    await release_readonly_tx(db)

    seen_urls: set[str] = set()
    used_names: set[str] = set()
    buf = io.BytesIO()
    written = 0
    total_uncompressed_bytes = 0

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for url, name, txt, src_canvas_id, obj_key, target_preauth in targets_with_auth:
            if url or obj_key:
                dedup_token = (
                    extract_storage_object_key(url or "", object_key=obj_key, storage=storage) or url or obj_key or ""
                )
                if receipts is None and dedup_token and dedup_token in seen_urls:
                    continue
                if dedup_token:
                    seen_urls.add(dedup_token)
                file_bytes, ext = await _resolve_url_bytes(
                    url or "",
                    storage,
                    current_user.id,
                    db=None,
                    canvas_id=src_canvas_id,
                    object_key=obj_key,
                    is_preauthorized=target_preauth,
                )
                if file_bytes:
                    total_uncompressed_bytes += len(file_bytes)
                    if total_uncompressed_bytes > MAX_BATCH_ZIP_BYTES:
                        raise HTTPException(status_code=413, detail="批量打包文件总大小不能超过 200MB")
                    arcname = _safe_zip_name(name, ext or ".bin", used_names)
                    zf.writestr(arcname, file_bytes)
                    written += 1
                    continue
                if receipts is not None:
                    raise HTTPException(status_code=409, detail="部分交付文件无法读取，未打包，请重新核对")
            if txt:
                txt_bytes = txt.encode("utf-8")
                total_uncompressed_bytes += len(txt_bytes)
                if total_uncompressed_bytes > MAX_BATCH_ZIP_BYTES:
                    raise HTTPException(status_code=413, detail="批量打包文件总大小不能超过 200MB")
                arcname = _safe_zip_name(name, ".md", used_names)
                zf.writestr(arcname, txt_bytes)
                written += 1

    if receipts is not None and written != len(receipts):
        raise HTTPException(status_code=409, detail="交付清单不完整，请重新核对后下载")
    if written == 0:
        raise HTTPException(status_code=400, detail="未找到可打包下载的源文件")

    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="lumen_canvas_assets.zip"',
        },
    )


@router.post("/batch-delete")
async def batch_delete_assets(
    payload: BatchDeleteAssetsRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    """Soft-delete multiple owned assets from the Asset Library or Generation History."""
    clean_ids = list(dict.fromkeys(aid.strip() for aid in payload.asset_ids if aid and aid.strip()))
    if not clean_ids:
        return {"deleted_count": 0, "skipped_count": 0}

    rows = (await db.scalars(select(Asset).where(Asset.id.in_(clean_ids)))).all()
    accessible_tids = await get_user_team_ids(db, current_user.id)
    canvas_cache: dict[str, Canvas | None] = {}
    deleted_count = 0
    skipped_count = 0

    for asset in rows:
        meta = dict(asset.meta or {})
        if not await is_asset_owner(
            db,
            asset,
            meta,
            current_user.id,
            canvas_cache=canvas_cache,
            accessible_team_ids=accessible_tids,
        ):
            skipped_count += 1
            continue
        soft_delete_asset_in_place(asset, scope=payload.scope)
        deleted_count += 1

    if deleted_count > 0:
        await db.commit()

    return {"deleted_count": deleted_count, "skipped_count": skipped_count}


@router.patch("/{asset_id}")
async def update_asset_meta(
    asset_id: str,
    payload: AssetUpdatePayload,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    asset = await db.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="素材不存在")
    meta = dict(asset.meta or {})
    accessible_tids = await get_user_team_ids(db, current_user.id)
    is_owner = await is_asset_owner(
        db,
        asset,
        meta,
        current_user.id,
        accessible_team_ids=accessible_tids,
    )
    if not is_owner:
        if await is_team_asset_visible(
            db,
            asset,
            meta,
            accessible_tids=accessible_tids,
        ):
            raise HTTPException(status_code=403, detail="无权修改或删除他人创建的素材")
        raise HTTPException(status_code=404, detail="素材不存在")
    if meta.get("deleted_from_library"):
        raise HTTPException(status_code=404, detail="素材已从素材库中删除")

    if payload.title is not None:
        meta["title"] = payload.title.strip() or meta.get("title", "素材")
    if payload.folder is not None:
        meta["folder"] = payload.folder.strip() or None
    asset_cvs = await db.get(Canvas, asset.canvas_id) if asset.canvas_id else None
    if payload.space_type in ("personal", "team"):
        meta["space_type"] = payload.space_type
        if payload.space_type == "personal":
            meta.pop("team_id", None)
    eff_space = str(meta.get("space_type") or "personal")
    if eff_space == "team":
        req_or_existing_tid = (payload.team_id or "").strip() or (str(meta.get("team_id") or "").strip() or None)
        eff_tid = await resolve_team_id_for_asset_write(
            db,
            current_user.id,
            req_or_existing_tid,
            fallback_canvas=asset_cvs,
            raise_http=True,
        )
        meta["team_id"] = eff_tid
        if asset_cvs is not None and (asset_cvs.space_type != "team" or asset_cvs.team_id != eff_tid):
            asset.canvas_id = None
    elif asset_cvs is not None and asset_cvs.space_type == "team":
        asset.canvas_id = None
    meta["saved"] = True

    asset.meta = meta
    flag_modified(asset, "meta")
    await db.commit()
    await db.refresh(asset)
    return _serialize_asset(asset)


@router.post("/{asset_id}/duplicate", status_code=status.HTTP_201_CREATED)
async def duplicate_asset(
    asset_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    src = await db.get(Asset, asset_id)
    if src is None:
        raise HTTPException(status_code=404, detail="素材不存在")
    src_meta = dict(src.meta or {})
    if src_meta.get("team_deleted") or (src_meta.get("deleted_from_library") and src_meta.get("deleted_from_history")):
        raise HTTPException(status_code=404, detail="素材不存在")
    accessible_tids = await get_user_team_ids(db, current_user.id)
    is_owner = await is_asset_owner(
        db,
        src,
        src_meta,
        current_user.id,
        accessible_team_ids=accessible_tids,
    )
    if not is_owner:
        if not await is_team_asset_visible(
            db,
            src,
            src_meta,
            accessible_tids=accessible_tids,
        ):
            raise HTTPException(status_code=404, detail="素材不存在")

    copy_meta = {
        **src_meta,
        "user_id": current_user.id,
        "title": f"{src_meta.get('title', '素材')} (副本)",
        "saved": True,
    }
    src_orig_uid = str(src_meta.get("original_user_id") or src_meta.get("user_id") or "").strip()
    if src_orig_uid and src_orig_uid != current_user.id:
        copy_meta["original_user_id"] = src_orig_uid
    copy_meta.pop("deleted_from_library", None)
    copy_meta.pop("deleted_from_history", None)
    src_cvs = await db.get(Canvas, src.canvas_id) if src.canvas_id else None
    if copy_meta.get("space_type") == "team":
        resolved_src_tid = await resolve_asset_team_id(
            db,
            src,
            src_meta,
            canvas_cache={src.canvas_id: src_cvs} if src.canvas_id else None,
        )
        if resolved_src_tid and resolved_src_tid in accessible_tids:
            copy_meta["team_id"] = resolved_src_tid
        else:
            copy_meta["team_id"] = await resolve_team_id_for_asset_write(
                db,
                current_user.id,
                resolved_src_tid,
                fallback_canvas=src_cvs,
                raise_http=True,
            )

    if not is_owner:
        copy_canvas_id: str | None = None
    elif src_cvs is not None and (
        (src_cvs.space_type == "personal" and src_cvs.user_id != current_user.id)
        or not await has_canvas_access(db, src_cvs, current_user.id)
    ):
        copy_canvas_id = None
    else:
        copy_canvas_id = src.canvas_id

    copy_meta["entry_kind"] = "copy"
    copy_row = Asset(
        canvas_id=copy_canvas_id,
        media_type=src.media_type,
        storage_provider=src.storage_provider,
        object_key=src.object_key,
        public_url=src.public_url,
        thumbnail_url=src.thumbnail_url,
        mime_type=src.mime_type,
        file_size=src.file_size,
        meta=copy_meta,
    )
    db.add(copy_row)
    await db.commit()
    await db.refresh(copy_row)
    return _serialize_asset(copy_row)


@router.delete("/{asset_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_asset(
    asset_id: str,
    scope: Literal["library", "history"] = Query(default="library"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    asset = await db.get(Asset, asset_id)
    if asset is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    meta = dict(asset.meta or {})
    accessible_tids = await get_user_team_ids(db, current_user.id)
    if not await is_asset_owner(
        db,
        asset,
        meta,
        current_user.id,
        accessible_team_ids=accessible_tids,
    ):
        raise HTTPException(status_code=403, detail="无权修改或删除他人创建的素材")
    soft_delete_asset_in_place(asset, scope=scope)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
