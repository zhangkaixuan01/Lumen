"""Multimodal Perception Bridge & Node-Level Cache (`output.media_caption`) for DeepSeek Agents.

Security & reliability guarantees:
- Strict global-IP allowlist (`ip.is_global`, unwrapping IPv4-mapped IPv6 `::ffff:...`) blocking RFC1918,
  loopback, link-local, and CGNAT / Alibaba Cloud IMDS (`100.64.0.0/10`, `100.100.100.200`).
- Async DNS verification on both direct provider URL forwarding and local HTTP downloads (up to 3
  validated redirects, ports restricted to 80/443, `trust_env=False`, streamed byte cap preventing OOM).
- Strict tenant check on `node.output["object_key"]` preventing cross-user local storage file reads.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import logging
import math
import mimetypes
import re
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic_ai import BinaryContent, ImageUrl
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry
from app.api.deps import has_canvas_access
from app.core.database import release_readonly_tx
from app.core.pricing import deepseek_image_tokens, deepseek_request_image_dimensions
from app.models.canvas import Canvas, CanvasNode
from app.providers import ModelRegistry, TextGenerationRequest
from app.services.usage_audit import begin_audit, record_completed_audit
from app.storage import StorageProvider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import (
    StorageObjectTooLargeError,
    create_ssrf_safe_async_client,
    is_safe_remote_http_url,
)
from app.storage.base import (
    _is_global_public_ip as _is_global_public_ip,
)
from app.storage.base import (
    _is_public_http_url as _is_public_http_url,
)
from app.storage.local import LocalStorageProvider

logger = logging.getLogger(__name__)

DEEPSEEK_SUPPORTED_IMAGE_MIMES = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)
ARK_VIDEO_PUBLIC_URL_MAX_BYTES = 50 * 1024 * 1024
ARK_VIDEO_BASE64_MAX_BYTES = 18 * 1024 * 1024
ARK_AUDIO_PUBLIC_URL_MAX_BYTES = 25 * 1024 * 1024
ARK_AUDIO_BASE64_MAX_BYTES = 20 * 1024 * 1024
DASHSCOPE_INLINE_RAW_MAX_BYTES = 7 * 1024 * 1024
DASHSCOPE_INLINE_WAV_RAW_MAX_BYTES = 2 * 1024 * 1024
ARK_AUDIO_MAX_DURATION_SEC = 7200.0
ARK_MULTIMODAL_TIMEOUT_SEC = 45.0
_ARK_VIDEO_SUPPORTED_MIMES = frozenset(
    {"video/mp4", "video/quicktime", "video/x-msvideo", "video/avi"}
)
_ARK_VIDEO_SUPPORTED_EXTS = frozenset({".mp4", ".mov", ".avi"})
_ARK_AUDIO_SUPPORTED_MIMES = frozenset(
    {
        "audio/mpeg",
        "audio/mp3",
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/aac",
        "audio/x-m4a",
        "audio/m4a",
    }
)
_ARK_AUDIO_SUPPORTED_EXTS = frozenset({".mp3", ".wav", ".aac", ".m4a"})
_XHIGH_DETAIL_KEYWORDS: tuple[str, ...] = (
    "文字",
    "字幕",
    "字体",
    "标牌",
    "logo",
    "水印",
    "错别字",
    "ocr",
    "排版",
    "文案",
    "英文",
    "细节",
    "手部",
    "手指",
    "五官",
    "人脸",
    "穿模",
    "崩坏",
    "瑕疵",
    "微距",
    "纹理",
    "材质",
    "多格",
    "多帧",
    "胶片",
    "宫格",
    "对比",
    "逐帧",
    "高清",
    "放大",
    "局部",
    "圈选",
    "text",
    "detail",
    "hand",
    "finger",
    "face",
    "frame",
    "grid",
    "zoom",
)

DEFAULT_GENERIC_TITLES = frozenset(
    {
        "图片",
        "文本",
        "视频",
        "音频",
        "新建图片",
        "新建文本",
        "新建视频",
        "新建音频",
        "未命名",
        "image",
        "text",
        "video",
        "audio",
    }
)

MAX_IMAGE_INLINE_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_MEDIA_INLINE_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_MEDIA_DISK_BYTES = 200 * 1024 * 1024  # 200 MB streaming temp-file cap for large videos
MAX_DEEPSEEK_VISION_BYTES = 2 * 1024 * 1024  # 2 MiB target per normalized vision image
MAX_FLASH_INLINE_IMAGES = 8
MEDIA_UNREADABLE_NOTICE = "[媒体加载失败或当前格式不支持直接视觉审看，无法查看画面细节，请勿猜测]"

IMAGE_PERCEPTION_PROMPT = (
    "请客观、详尽地解析这张参考图，供后续导演/设计 Agent 使用，包含：\n"
    "1. 核心主体与人物/物体外观细节；\n"
    "2. 构图景别、机位角度与空间层次；\n"
    "3. 色彩搭配、光影质感与艺术风格；\n"
    "4. 画面中出现的全部可见文字（如有）。\n"
    "请控制在 250 字以内，直接输出描述正文。"
)

VIDEO_PERCEPTION_PROMPT = (
    "请客观、详尽地解析这段参考视频，供后续分镜与视频 Agent 使用，包含：\n"
    "1. 画面主体、场景环境与关键动作变化（含是否存在闪烁、卡顿、穿模或崩坏瑕疵）；\n"
    "2. 镜头运动方式（推拉摇移跟/升降/固定）与剪辑节奏；\n"
    "3. 光影色调、视觉风格与画面内文字/字幕（如有）；\n"
    "4. 视频内嵌音频：人声台词/旁白原文、说话人语气情绪、环境音效与背景配乐（如完全静音请明确注明）。\n"
    "请控制在 360 字以内，直接输出描述正文。"
)

AUDIO_PERCEPTION_PROMPT = (
    "请按以下 5 个维度客观、精准地解析这段音频，供后续导演、分轨与剪辑 Agent 使用：\n"
    "1. 物理声学属性：音质清晰度、声场空间（干声/室内混响/户外）、信噪比及底噪情况；\n"
    "2. 说话人音色特征：性别年龄感、音色质感、语速语调与情绪起伏；\n"
    "3. 带时间戳分角色台词原话：按 `[spk1][起-止] 原文` 格式逐句忠实转录人声台词或歌词"
    "（⚠️重要：高音调的人类幼崽/萌宝奶音/童声、卡通角色音、激动喊叫或夸张语气对白均属于有效人类语音，"
    "只要存在中英文词句就必须逐字仔细辨听转录，严禁将高音调童声/萌宝奶音误判为「没有清晰的人类说话内容」或单纯咿呀学语；"
    "仅在纯音乐/纯环境音确无台词时明确注明「无人声台词」，最长约 500 字）；\n"
    "4. 环境与关键音效事件：出现的具体环境声、拟音及起止节点；\n"
    "5. 背景配乐信息：乐器编配、曲风、节拍律动与情绪氛围（无配乐请注明）。\n"
    "请直接输出结构化解析正文，切勿编造音频中不存在的内容。"
)


_B64_THREAD_THRESHOLD_BYTES = 256 * 1024


def _b64encode_sync(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64decode_sync(payload: str) -> bytes:
    return base64.b64decode(payload, validate=False)


async def _b64encode_async(data: bytes) -> str:
    if len(data) > _B64_THREAD_THRESHOLD_BYTES:
        return await asyncio.to_thread(_b64encode_sync, data)
    return _b64encode_sync(data)


async def _b64decode_async(payload: str) -> bytes:
    if len(payload) > _B64_THREAD_THRESHOLD_BYTES:
        return await asyncio.to_thread(_b64decode_sync, payload)
    return _b64decode_sync(payload)


@dataclass
class LoadedMedia:
    mime_type: str
    url: str
    size: int
    data: bytes | None = None
    local_path: Path | None = None
    is_temp_file: bool = False

    def to_data_uri(self) -> str:
        if not self.data:
            raise ValueError("Media bytes are not loaded in memory.")
        norm_mime = (self.mime_type or "application/octet-stream").split(";", 1)[0].strip().lower()
        if norm_mime == "image/jpg":
            norm_mime = "image/jpeg"
        encoded = _b64encode_sync(self.data)
        return f"data:{norm_mime};base64,{encoded}"

    async def to_data_uri_async(self) -> str:
        if not self.data:
            raise ValueError("Media bytes are not loaded in memory.")
        norm_mime = (self.mime_type or "application/octet-stream").split(";", 1)[0].strip().lower()
        if norm_mime == "image/jpg":
            norm_mime = "image/jpeg"
        encoded = await _b64encode_async(self.data)
        return f"data:{norm_mime};base64,{encoded}"

    def cleanup(self) -> None:
        if self.is_temp_file and self.local_path is not None:
            try:
                self.local_path.unlink(missing_ok=True)
            except Exception:
                pass
            self.local_path = None
            self.is_temp_file = False


@dataclass
class PerceptionBundle:
    context_block: str = ""
    binary_images: list[BinaryContent | ImageUrl] = field(default_factory=list)
    mutated_nodes: list[CanvasNode] = field(default_factory=list)


def _detect_mime_type(data: bytes | None, *, hint_mime: str = "", url: str = "") -> str:
    if data:
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        head_strip = data[:256].lstrip()
        if head_strip.startswith((b"<svg", b"<?xml")) and b"<svg" in data[:512]:
            return "image/svg+xml"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            return "audio/wav"
        if data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
            return "audio/mpeg"
        if data.startswith(b"fLaC"):
            return "audio/flac"
        if data.startswith(b"OggS"):
            return "audio/ogg"
        if data.startswith(b"\x1a\x45\xdf\xa3"):
            head_low = data[:64].lower()
            clean_hint_early = hint_mime.split(";", 1)[0].strip().lower()
            if clean_hint_early == "audio/webm":
                return "audio/webm"
            if b"matroska" in head_low and b"webm" not in head_low:
                return "video/x-matroska"
            return "video/webm"
        if len(data) >= 12 and data[4:8] == b"ftyp":
            brand = data[8:12]
            if brand == b"qt  ":
                return "video/quicktime"
            if brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1"):
                return "image/heic"
            if brand in (b"M4A ", b"M4B ", b"M4P "):
                return "audio/x-m4a"
            if (
                brand
                in (
                    b"isom",
                    b"iso2",
                    b"mp41",
                    b"mp42",
                    b"avc1",
                    b"M4V ",
                    b"dash",
                    b"f4v ",
                    b"MSNV",
                    b"mp71",
                )
                or b"mp4" in data[8:32].lower()
            ):
                return "video/mp4"

    clean_hint = hint_mime.split(";", 1)[0].strip().lower()
    if clean_hint == "image/jpg":
        clean_hint = "image/jpeg"
    if clean_hint == "audio/mp4" and url.split("?", 1)[0].lower().endswith(".m4a"):
        clean_hint = "audio/x-m4a"
    if clean_hint and clean_hint != "application/octet-stream":
        return clean_hint

    clean_url = url.split("?", 1)[0]
    if clean_url.lower().endswith(".m4a"):
        return "audio/x-m4a"
    if clean_url.lower().endswith((".heic", ".heif")):
        return "image/heic"
    guessed, _ = mimetypes.guess_type(clean_url)
    if guessed == "image/jpg":
        return "image/jpeg"
    return guessed or "application/octet-stream"


def _is_generic_upload_summary(node: CanvasNode) -> bool:
    summary = (getattr(node, "summary", None) or "").strip()
    if not summary:
        return True
    return summary.startswith(("上传素材", "本地上传", "Uploaded"))


async def _is_safe_download_url(url: str) -> bool:
    """SSRF protection: syntactic check + async DNS resolution requiring EVERY resolved IP to be global."""
    return await is_safe_remote_http_url(url)


def _extract_local_object_key(
    out: dict[str, Any],
    url: str,
    storage: StorageProvider | None = None,
) -> str:
    clean_u = (url or "").strip()
    # If URL itself targets internal storage, extract strictly from URL (never let a mismatched explicit key override)
    if clean_u and is_internal_storage_url(clean_u, storage=storage):
        return extract_storage_object_key(clean_u, storage=storage) or ""
    explicit = str(out.get("object_key") or "").strip()
    if explicit:
        return extract_storage_object_key("", object_key=explicit, storage=storage) or ""
    return extract_storage_object_key(clean_u, storage=storage) or ""


def _extract_storage_object_key(
    out: dict[str, Any],
    url: str,
    storage: StorageProvider | None = None,
) -> str:
    """Extract a strictly normalized object key belonging to `storage` (local OR private S3/TOS/OSS bucket)."""
    if storage is None:
        return ""
    if isinstance(storage, LocalStorageProvider):
        return _extract_local_object_key(out, url, storage)

    clean_u = (url or "").strip()
    if clean_u and is_internal_storage_url(clean_u, storage=storage):
        norm_internal = extract_storage_object_key(clean_u, storage=storage)
        if norm_internal:
            return norm_internal
    clean_no_q = clean_u.split("?", 1)[0]
    candidate_prefixes: list[str] = []
    for attr in ("cdn_domain", "public_base_url"):
        val = str(getattr(storage, attr, "") or "").strip().rstrip("/")
        if val:
            candidate_prefixes.append(val + "/")

    endpoint_url = str(getattr(storage, "endpoint_url", "") or "").strip().rstrip("/")
    bucket = str(getattr(storage, "bucket", "") or getattr(storage, "bucket_name", "") or "").strip()
    raw_endpoint = str(getattr(storage, "endpoint", "") or "").strip()
    endpoint = re.sub(r"^https?://", "", raw_endpoint, flags=re.IGNORECASE).rstrip("/")
    region = str(getattr(storage, "region", "") or "").strip()
    if endpoint_url and bucket:
        candidate_prefixes.append(f"{endpoint_url}/{bucket}/")
    if bucket and endpoint:
        candidate_prefixes.append(f"https://{bucket}.{endpoint}/")
        candidate_prefixes.append(f"http://{bucket}.{endpoint}/")
    if bucket and region:
        candidate_prefixes.append(f"https://{bucket}.s3.{region}.amazonaws.com/")

    for prefix in candidate_prefixes:
        if clean_no_q.startswith(prefix):
            rel = normalize_storage_object_key(clean_no_q[len(prefix) :])
            if rel:
                return rel

    explicit = str(out.get("object_key") or "").strip()
    norm_explicit = normalize_storage_object_key(explicit) if explicit else None
    if norm_explicit:
        try:
            pub_u = storage.get_public_url(norm_explicit).split("?", 1)[0]
            if not clean_no_q or clean_no_q == pub_u or clean_no_q.endswith("/" + norm_explicit):
                return norm_explicit
        except Exception:
            if not clean_no_q:
                return norm_explicit
    return ""


def _is_local_storage_backed(
    out: dict[str, Any],
    url: str,
    storage: StorageProvider | None,
) -> bool:
    """True when `storage` is `LocalStorageProvider` and `url`/`out` targets local storage."""
    if not isinstance(storage, LocalStorageProvider):
        return False
    return bool(is_internal_storage_url(url, storage=storage) or _extract_local_object_key(out, url, storage))


async def _is_local_object_key_authorized(
    obj_key: str,
    *,
    node: CanvasNode,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
) -> bool:
    """Fail-closed multi-tenant check for internal storage keys (delegates to `app.storage.auth`)."""
    return await is_storage_object_key_authorized(
        obj_key,
        db=db,
        requester_user_id=requester_user_id,
        canvas_id=getattr(node, "canvas_id", None),
        allow_unauthenticated_same_canvas=(requester_user_id is None),
    )


def _guess_temp_suffix(mime: str, url: str) -> str:
    clean_path = url.split("?", 1)[0]
    ext = Path(clean_path).suffix.lower()
    if ext and re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        return ext
    guessed = mimetypes.guess_extension((mime or "").split(";", 1)[0].strip().lower()) or ".bin"
    return guessed if re.fullmatch(r"\.[a-z0-9]{1,8}", guessed) else ".bin"


def _write_bytes_to_temp_file_sync(raw: bytes, suffix: str) -> Path:
    tf = tempfile.NamedTemporaryFile(prefix="lumen_media_", suffix=suffix, delete=False)
    try:
        tf.write(raw)
        tf.flush()
    finally:
        tf.close()
    return Path(tf.name)


async def _safe_fetch_http_media(
    url: str,
    *,
    hint_mime: str,
    max_inline_bytes: int,
    allow_temp_file: bool = False,
    max_disk_bytes: int = MAX_MEDIA_DISK_BYTES,
    storage: StorageProvider | None = None,
) -> LoadedMedia | None:
    """Stream-download HTTP(S) media with DNS-pinned SSRF protection on every redirect and bounded RAM/disk."""
    current_url = url
    async with create_ssrf_safe_async_client(timeout=25.0, follow_redirects=False) as client:
        for _hop in range(4):
            if is_internal_storage_url(current_url, storage=storage):
                return None
            if not await _is_safe_download_url(current_url):
                return None
            async with client.stream("GET", current_url) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location", "").strip()
                    if not loc:
                        return None
                    current_url = urljoin(current_url, loc)
                    continue
                resp.raise_for_status()
                ctype = resp.headers.get("content-type", hint_mime)
                clen_raw = resp.headers.get("content-length")
                clen = int(clen_raw) if (clen_raw and clen_raw.isdigit()) else None

                if clen is not None and clen > max_inline_bytes:
                    mime = _detect_mime_type(None, hint_mime=ctype, url=current_url)
                    if not allow_temp_file or clen > max_disk_bytes:
                        return LoadedMedia(mime_type=mime, url=current_url, size=clen, data=None)
                    suffix = _guess_temp_suffix(mime, current_url)
                    tf = tempfile.NamedTemporaryFile(
                        prefix="lumen_media_", suffix=suffix, delete=False
                    )
                    tmp_path = Path(tf.name)
                    total_disk = 0
                    head_bytes = b""
                    try:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            if not head_bytes:
                                head_bytes = chunk[:512]
                            total_disk += len(chunk)
                            if total_disk > max_disk_bytes:
                                tf.close()
                                with contextlib.suppress(OSError):
                                    tmp_path.unlink(missing_ok=True)
                                return LoadedMedia(
                                    mime_type=mime, url=current_url, size=total_disk, data=None
                                )
                            await asyncio.to_thread(tf.write, chunk)
                        tf.close()
                        det_mime = _detect_mime_type(head_bytes or None, hint_mime=ctype, url=current_url)
                        return LoadedMedia(
                            mime_type=det_mime,
                            url=current_url,
                            size=total_disk,
                            data=None,
                            local_path=tmp_path,
                            is_temp_file=True,
                        )
                    except BaseException as exc:
                        try:
                            tf.close()
                        except Exception:
                            pass
                        with contextlib.suppress(OSError):
                            tmp_path.unlink(missing_ok=True)
                        if not isinstance(exc, Exception):
                            raise
                        return None

                chunks: list[bytes] = []
                total = 0
                exceeded = False
                tmp_fp: Any = None
                tmp_path_spill: Path | None = None
                head_sample = b""
                try:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        if not head_sample:
                            head_sample = chunk[:512]
                        total += len(chunk)
                        if tmp_fp is not None:
                            if total > max_disk_bytes:
                                tmp_fp.close()
                                tmp_fp = None
                                if tmp_path_spill is not None:
                                    with contextlib.suppress(OSError):
                                        tmp_path_spill.unlink(missing_ok=True)
                                    tmp_path_spill = None
                                exceeded = True
                                break
                            await asyncio.to_thread(tmp_fp.write, chunk)
                            continue
                        if total > max_inline_bytes:
                            if allow_temp_file and total <= max_disk_bytes:
                                mime_hint = _detect_mime_type(
                                    head_sample or None, hint_mime=ctype, url=current_url
                                )
                                suffix = _guess_temp_suffix(mime_hint, current_url)
                                tmp_fp = tempfile.NamedTemporaryFile(
                                    prefix="lumen_media_", suffix=suffix, delete=False
                                )
                                tmp_path_spill = Path(tmp_fp.name)
                                buffered = b"".join(chunks) + chunk
                                chunks.clear()
                                await asyncio.to_thread(tmp_fp.write, buffered)
                                continue
                            exceeded = True
                            break
                        chunks.append(chunk)
                except BaseException:
                    if tmp_fp is not None:
                        try:
                            tmp_fp.close()
                        except Exception:
                            pass
                    if tmp_path_spill is not None:
                        with contextlib.suppress(OSError):
                            tmp_path_spill.unlink(missing_ok=True)
                    raise

                if tmp_fp is not None and tmp_path_spill is not None:
                    tmp_fp.close()
                    mime = _detect_mime_type(head_sample or None, hint_mime=ctype, url=current_url)
                    return LoadedMedia(
                        mime_type=mime,
                        url=current_url,
                        size=total,
                        data=None,
                        local_path=tmp_path_spill,
                        is_temp_file=True,
                    )

                if exceeded:
                    mime = _detect_mime_type(head_sample or None, hint_mime=ctype, url=current_url)
                    return LoadedMedia(mime_type=mime, url=current_url, size=total, data=None)

                raw = b"".join(chunks)
                mime = _detect_mime_type(raw, hint_mime=ctype, url=current_url)
                return LoadedMedia(mime_type=mime, url=current_url, size=len(raw), data=raw)
    return None


def _decode_data_uri_media(
    uri: str,
    *,
    max_inline_bytes: int = MAX_IMAGE_INLINE_BYTES,
) -> LoadedMedia | None:
    if not uri.startswith("data:") or "," not in uri:
        return None
    header, payload = uri.split(",", 1)
    if ";base64" not in header.lower():
        return None
    hint_mime = header[5:].split(";", 1)[0].strip().lower() or "application/octet-stream"
    if len(payload) > (max_inline_bytes * 4) // 3 + 4096:
        return None
    try:
        raw = _b64decode_sync(payload)
    except Exception:
        return None
    if not raw or len(raw) > max_inline_bytes:
        return None
    mime = _detect_mime_type(raw, hint_mime=hint_mime)
    return LoadedMedia(mime_type=mime, url="data:inline", size=len(raw), data=raw)


async def _decode_data_uri_media_async(
    uri: str,
    *,
    max_inline_bytes: int = MAX_IMAGE_INLINE_BYTES,
) -> LoadedMedia | None:
    if not uri.startswith("data:") or "," not in uri:
        return None
    header, payload = uri.split(",", 1)
    if ";base64" not in header.lower():
        return None
    hint_mime = header[5:].split(";", 1)[0].strip().lower() or "application/octet-stream"
    if len(payload) > (max_inline_bytes * 4) // 3 + 4096:
        return None
    try:
        raw = await _b64decode_async(payload)
    except Exception:
        return None
    if not raw or len(raw) > max_inline_bytes:
        return None
    mime = _detect_mime_type(raw, hint_mime=hint_mime)
    return LoadedMedia(mime_type=mime, url="data:inline", size=len(raw), data=raw)


def resolve_node_version_url(
    node: CanvasNode,
    version: int | None = None,
) -> tuple[str, dict[str, Any], bool]:
    """Resolve `(url, effective_meta, is_historical)` for active output or historical `version=N`."""
    out = dict(node.output or {})
    cur_url = str(out.get("url") or "").strip()
    cur_ver = int(node.version or 1)
    if version is None:
        return cur_url, out, False
    target_v = int(version)
    for v_item in list(out.get("versions") or []):
        if isinstance(v_item, dict) and int(v_item.get("version") or -1) == target_v:
            v_url = str(v_item.get("url") or "").strip()
            merged = {**out, **v_item}
            is_hist = (target_v != cur_ver) or (bool(v_url) and v_url != cur_url)
            return v_url, merged, is_hist
    if target_v == cur_ver:
        return cur_url, out, False
    return "", out, True


async def load_node_media(
    node: CanvasNode,
    storage: StorageProvider,
    *,
    target_url: str | None = None,
    max_inline_bytes: int = MAX_MEDIA_INLINE_BYTES,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
    allow_temp_file: bool = False,
) -> LoadedMedia | None:
    """Load media bytes (or local file handle for large videos) from data URI, StorageProvider SDK, or HTTP."""
    out = dict(node.output or {})
    url = (target_url or str(out.get("url") or "")).strip()
    if not url:
        return None
    if url.startswith("data:"):
        return await _decode_data_uri_media_async(url, max_inline_bytes=max_inline_bytes)
    hint_mime = str(out.get("mime_type") or "")
    is_internal = is_internal_storage_url(url, storage=storage)

    if isinstance(storage, LocalStorageProvider):
        obj_key = _extract_local_object_key(out if target_url is None else {}, url, storage)
        if is_internal and not obj_key:
            return None
        if obj_key:
            norm_key = normalize_storage_object_key(obj_key)
            if norm_key is None:
                return None
            is_preauth = preauthorized_keys is not None and norm_key in preauthorized_keys
            if not is_preauth and not await _is_local_object_key_authorized(
                norm_key, node=node, db=db, requester_user_id=requester_user_id
            ):
                return None
            candidate = (storage.root / norm_key).resolve()
            try:
                candidate.relative_to(storage.root)
            except ValueError:
                candidate = None  # type: ignore[assignment]
            if candidate is not None and candidate.is_file():
                size = candidate.stat().st_size
                if size <= max_inline_bytes:
                    raw = await asyncio.to_thread(candidate.read_bytes)
                    mime = _detect_mime_type(raw, hint_mime=hint_mime, url=url)
                    return LoadedMedia(
                        mime_type=mime,
                        url=url,
                        size=size,
                        data=raw,
                        local_path=candidate,
                    )
                mime = _detect_mime_type(None, hint_mime=hint_mime, url=url)
                return LoadedMedia(
                    mime_type=mime,
                    url=url,
                    size=size,
                    data=None,
                    local_path=candidate,
                )
            if is_internal:
                return None
    elif storage is not None:
        obj_key = _extract_storage_object_key(out if target_url is None else {}, url, storage)
        if is_internal and not obj_key:
            return None
        if obj_key:
            norm_key = normalize_storage_object_key(obj_key)
            if norm_key is None:
                return None
            is_preauth = preauthorized_keys is not None and norm_key in preauthorized_keys
            if not is_preauth and not await _is_local_object_key_authorized(
                norm_key, node=node, db=db, requester_user_id=requester_user_id
            ):
                return None
            loaded_cloud = await _load_cloud_object_media(
                storage,
                norm_key,
                url=url,
                hint_mime=hint_mime,
                max_inline_bytes=max_inline_bytes,
                allow_temp_file=allow_temp_file,
            )
            if loaded_cloud is not None:
                return loaded_cloud
            if is_internal:
                return None

    if is_internal:
        return None

    if url.startswith(("http://", "https://")):
        try:
            return await _safe_fetch_http_media(
                url,
                hint_mime=hint_mime,
                max_inline_bytes=max_inline_bytes,
                allow_temp_file=allow_temp_file,
                storage=storage,
            )
        except Exception:
            return None

    return None


def _alloc_temp_media_path_sync(suffix: str) -> Path:
    with tempfile.NamedTemporaryFile(prefix="lumen_media_", suffix=suffix or ".bin", delete=False) as tf:
        return Path(tf.name)


def _read_head_bytes_sync(path: Path, n: int = 512) -> bytes:
    with open(path, "rb") as fp:
        return fp.read(n)


async def _load_cloud_object_media(
    storage: StorageProvider,
    norm_key: str,
    *,
    url: str,
    hint_mime: str = "",
    max_inline_bytes: int = MAX_IMAGE_INLINE_BYTES,
    allow_temp_file: bool = False,
) -> LoadedMedia | None:
    """Load an already-authorized object from cloud storage without buffering 200MB payloads in RAM."""
    eff_hint = hint_mime
    sdk_limit = MAX_MEDIA_DISK_BYTES if allow_temp_file else max_inline_bytes
    use_disk_stream = (
        allow_temp_file
        and type(storage).download_to_file is not StorageProvider.download_to_file
    )
    found_in_cloud = False
    if use_disk_stream:
        head = None
        try:
            head = await storage.head_object(norm_key)
        except Exception:
            head = None
        if head is not None:
            found_in_cloud = True
            if head.content_type and (
                not eff_hint or eff_hint.strip().lower() == "application/octet-stream"
            ):
                eff_hint = head.content_type
            if head.size > sdk_limit:
                return LoadedMedia(
                    mime_type=_detect_mime_type(None, hint_mime=eff_hint, url=url),
                    url=url,
                    size=head.size,
                    data=None,
                )
            if head.size <= max_inline_bytes:
                use_disk_stream = False

    if use_disk_stream:
        suffix = _guess_temp_suffix(eff_hint, url)
        tmp_path = await asyncio.to_thread(_alloc_temp_media_path_sync, suffix)
        keep_temp = False
        try:
            try:
                written = await storage.download_to_file(norm_key, tmp_path, max_bytes=sdk_limit)
            except StorageObjectTooLargeError as exc:
                return LoadedMedia(
                    mime_type=_detect_mime_type(None, hint_mime=eff_hint, url=url),
                    url=url,
                    size=int(exc.actual_size or (sdk_limit + 1)),
                    data=None,
                )
            except Exception:
                written = 0
            if written and written > 0:
                try:
                    head_bytes = await asyncio.to_thread(_read_head_bytes_sync, tmp_path, 512)
                    mime = _detect_mime_type(head_bytes, hint_mime=eff_hint, url=url)
                    if written <= max_inline_bytes:
                        raw_small = await asyncio.to_thread(tmp_path.read_bytes)
                        return LoadedMedia(mime_type=mime, url=url, size=written, data=raw_small)
                    keep_temp = True
                    return LoadedMedia(
                        mime_type=mime,
                        url=url,
                        size=written,
                        data=None,
                        local_path=tmp_path,
                        is_temp_file=True,
                    )
                except Exception:
                    keep_temp = False
        finally:
            if not keep_temp:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
        if found_in_cloud:
            return None
    else:
        try:
            try:
                raw_sdk = await storage.get_bytes(norm_key, max_bytes=sdk_limit)
            except TypeError:
                raw_sdk = await storage.get_bytes(norm_key)
        except StorageObjectTooLargeError as exc:
            mime = _detect_mime_type(None, hint_mime=eff_hint, url=url)
            return LoadedMedia(
                mime_type=mime,
                url=url,
                size=int(exc.actual_size or (sdk_limit + 1)),
                data=None,
            )
        except Exception:
            raw_sdk = None
        if raw_sdk:
            size = len(raw_sdk)
            mime = _detect_mime_type(raw_sdk[:512], hint_mime=eff_hint, url=url)
            if size <= max_inline_bytes:
                return LoadedMedia(mime_type=mime, url=url, size=size, data=raw_sdk)
            if allow_temp_file and size <= MAX_MEDIA_DISK_BYTES:
                suffix = _guess_temp_suffix(mime, url)
                tmp_path = await asyncio.to_thread(_write_bytes_to_temp_file_sync, raw_sdk, suffix)
                return LoadedMedia(
                    mime_type=mime,
                    url=url,
                    size=size,
                    data=None,
                    local_path=tmp_path,
                    is_temp_file=True,
                )
            return LoadedMedia(mime_type=mime, url=url, size=size, data=None)
        if found_in_cloud:
            return None

    legacy_root = getattr(storage, "_legacy_local_root", None)
    if isinstance(legacy_root, Path):
        try:
            root_r = legacy_root.resolve()
            cand = (root_r / norm_key).resolve()
            cand.relative_to(root_r)
        except Exception:
            cand = None
        if cand is not None and cand.is_file():
            sz = cand.stat().st_size
            if sz <= max_inline_bytes:
                raw_legacy = await asyncio.to_thread(cand.read_bytes)
                mime_legacy = _detect_mime_type(raw_legacy[:512], hint_mime=eff_hint, url=url)
                return LoadedMedia(
                    mime_type=mime_legacy,
                    url=url,
                    size=sz,
                    data=raw_legacy,
                    local_path=cand,
                )
            mime_legacy = _detect_mime_type(None, hint_mime=eff_hint, url=url)
            return LoadedMedia(
                mime_type=mime_legacy,
                url=url,
                size=sz,
                data=None,
                local_path=cand,
            )
    return None


async def _load_Standalone_url_media(
    url: str,
    storage: StorageProvider | None,
    *,
    node: CanvasNode | None = None,
    canvas_id: str | None = None,
    max_inline_bytes: int = MAX_IMAGE_INLINE_BYTES,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
    allow_temp_file: bool = False,
) -> LoadedMedia | None:
    """Load an image/media URL (from `crop_url` or `@Character` ref) supporting data URIs, storage SDK & safe HTTP."""
    clean_u = (url or "").strip()
    if not clean_u:
        return None
    if clean_u.startswith("data:"):
        return await _decode_data_uri_media_async(clean_u, max_inline_bytes=max_inline_bytes)
    if node is not None and storage is not None:
        return await load_node_media(
            node,
            storage,
            target_url=clean_u,
            max_inline_bytes=max_inline_bytes,
            db=db,
            requester_user_id=requester_user_id,
            preauthorized_keys=preauthorized_keys,
            allow_temp_file=allow_temp_file,
        )
    eff_canvas_id = canvas_id or (getattr(node, "canvas_id", None) if node is not None else None)
    is_internal = is_internal_storage_url(clean_u, storage=storage)
    if storage is not None:
        obj_key = _extract_storage_object_key({}, clean_u, storage)
        if is_internal and not obj_key:
            return None
        if obj_key:
            norm_k = normalize_storage_object_key(obj_key)
            if norm_k is None:
                return None
            is_preauth = preauthorized_keys is not None and norm_k in preauthorized_keys
            if not is_preauth and not await is_storage_object_key_authorized(
                norm_k,
                db=db,
                requester_user_id=requester_user_id,
                canvas_id=eff_canvas_id,
                allow_unauthenticated_same_canvas=(requester_user_id is None),
            ):
                return None
            if isinstance(storage, LocalStorageProvider):
                cand = (storage.root / norm_k).resolve()
                try:
                    cand.relative_to(storage.root)
                except ValueError:
                    cand = None  # type: ignore[assignment]
                if cand is not None and cand.is_file():
                    sz = cand.stat().st_size
                    if sz <= max_inline_bytes:
                        raw_b = await asyncio.to_thread(cand.read_bytes)
                        return LoadedMedia(
                            mime_type=_detect_mime_type(raw_b, url=clean_u),
                            url=clean_u,
                            size=sz,
                            data=raw_b,
                            local_path=cand,
                        )
                    return LoadedMedia(
                        mime_type=_detect_mime_type(None, url=clean_u),
                        url=clean_u,
                        size=sz,
                        data=None,
                        local_path=cand,
                    )
                if is_internal:
                    return None
            else:
                loaded_cloud = await _load_cloud_object_media(
                    storage,
                    norm_k,
                    url=clean_u,
                    hint_mime="",
                    max_inline_bytes=max_inline_bytes,
                    allow_temp_file=allow_temp_file,
                )
                if loaded_cloud is not None:
                    return loaded_cloud
                if is_internal:
                    return None
    if is_internal:
        return None
    if clean_u.startswith(("http://", "https://")):
        try:
            return await _safe_fetch_http_media(
                clean_u,
                hint_mime="",
                max_inline_bytes=max_inline_bytes,
                allow_temp_file=allow_temp_file,
                storage=storage,
            )
        except Exception:
            return None
    return None


def extract_mentioned_character_ref_urls(
    text: str,
    character_cards: Sequence[dict[str, Any]] | None,
    *,
    explicit_character_ids: Sequence[str] | None = None,
) -> list[str]:
    """Extract `@Character` reference image URLs mentioned in `text` or `explicit_character_ids`."""
    if not character_cards:
        return []
    explicit_list = [
        str(cid).strip() for cid in (explicit_character_ids or ()) if str(cid or "").strip()
    ]
    if not text and not explicit_list:
        return []
    from app.agents.character_cards import match_character_cards_in_prompt

    matched_cards = match_character_cards_in_prompt(
        text or "",
        character_cards,
        explicit_ids=explicit_list or None,
    )
    ref_urls: list[str] = []
    for card in matched_cards:
        for u in list(card.get("reference_image_urls") or []):
            us = str(u or "").strip()
            if us and us not in ref_urls:
                ref_urls.append(us)
        av = str(card.get("avatar_url") or "").strip()
        if av and av not in ref_urls:
            ref_urls.append(av)
    return ref_urls[:4]


def _question_needs_xhigh_detail(question: str, image_count: int = 1) -> bool:
    if image_count > 1:
        return True
    low = (question or "").strip().lower()
    return any(kw in low for kw in _XHIGH_DETAIL_KEYWORDS)


def _build_text_gen_request(
    *,
    model_id: str,
    prompt: str,
    image_urls: list[str] | None = None,
    video_urls: list[str] | None = None,
    audio_urls: list[str] | None = None,
    file_ids: list[dict[str, str]] | None = None,
    thinking_enabled: bool | None = None,
    video_fps: float | None = None,
    image_detail: str | None = None,
    params: dict[str, Any] | None = None,
) -> TextGenerationRequest:
    req_params = dict(params or {})
    kwargs: dict[str, Any] = {
        "model_id": model_id,
        "prompt": prompt,
        "image_urls": list(image_urls or ()),
        "video_urls": list(video_urls or ()),
        "audio_urls": list(audio_urls or ()),
        "file_ids": list(file_ids or ()),
        "thinking_enabled": thinking_enabled,
        "video_fps": video_fps,
        "params": req_params,
    }
    if image_detail:
        treq_fields = getattr(TextGenerationRequest, "__dataclass_fields__", {})
        if "image_detail" in treq_fields:
            kwargs["image_detail"] = image_detail
        else:
            req_params["image_detail"] = image_detail
    return TextGenerationRequest(**kwargs)


def _transcode_audio_for_ark_sync(
    src_path: Path, out_dir: Path, ffmpeg_exe: str | None = None
) -> Path:
    exe = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
    out_mp3 = out_dir / "ark_audio_16k.mp3"
    proc = subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-i",
            str(src_path.resolve()),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "64k",
            str(out_mp3.resolve()),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    if proc.returncode != 0 or not out_mp3.is_file() or out_mp3.stat().st_size == 0:
        raise RuntimeError(f"FFmpeg audio conversion failed: {(proc.stderr or '')[-200:]}")
    return out_mp3


def _transcode_video_for_ark_sync(
    src_path: Path, out_dir: Path, ffmpeg_exe: str | None = None
) -> Path:
    exe = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
    out_mp4 = out_dir / "ark_video.mp4"
    proc = subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-i",
            str(src_path.resolve()),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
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
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    if proc.returncode != 0 or not out_mp4.is_file() or out_mp4.stat().st_size == 0:
        raise RuntimeError(f"FFmpeg video conversion failed: {(proc.stderr or '')[-200:]}")
    return out_mp4


def _transcode_video_for_dashscope_compact_sync(
    src_path: Path, out_dir: Path, ffmpeg_exe: str | None = None
) -> Path:
    """Compact downscaled MP4 transcoder ensuring Bailian inline video stays < `DASHSCOPE_INLINE_RAW_MAX_BYTES`."""
    exe = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
    out_mp4 = out_dir / "ds_omni_compact.mp4"
    proc = subprocess.run(
        [
            exe,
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
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    if proc.returncode != 0 or not out_mp4.is_file() or out_mp4.stat().st_size == 0:
        raise RuntimeError(
            f"FFmpeg compact video conversion failed: {(proc.stderr or '')[-200:]}"
        )
    return out_mp4


def _transcode_audio_for_dashscope_lowbitrate_sync(
    src_path: Path, out_dir: Path, ffmpeg_exe: str | None = None
) -> Path:
    """24kbps mono 16kHz MP3 transcoder for long audio exceeding 7 MB at 64kbps."""
    exe = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
    out_mp3 = out_dir / "ds_audio_24k.mp3"
    proc = subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-i",
            str(src_path.resolve()),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "24k",
            str(out_mp3.resolve()),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    if proc.returncode != 0 or not out_mp3.is_file() or out_mp3.stat().st_size == 0:
        raise RuntimeError(
            f"FFmpeg compact audio conversion failed: {(proc.stderr or '')[-200:]}"
        )
    return out_mp3


async def _audited_vlm_generate_text(
    provider: Any,
    req: TextGenerationRequest,
    *,
    action: str,
    node: CanvasNode | None = None,
    canvas_id: str | None = None,
    user_id: str | None = None,
    timeout_sec: float | None = None,
) -> Any:
    eff_nid = getattr(node, "id", None) if node is not None else None
    eff_cid = canvas_id or (getattr(node, "canvas_id", None) if node is not None else None)
    audit = await begin_audit(
        category="vlm",
        provider=getattr(provider, "provider_name", None),
        model_id=req.model_id,
        action=action,
        input_summary=req.prompt,
        input_payload={
            "prompt": req.prompt,
            "image_count": len(req.image_urls or ()),
            "video_count": len(req.video_urls or ()),
            "audio_count": len(req.audio_urls or ()),
            "file_count": len(req.file_ids or ()),
        },
        params={
            "thinking_enabled": req.thinking_enabled,
            "video_fps": req.video_fps,
            "image_detail": req.image_detail,
            **dict(req.params or {}),
        },
        user_id=user_id,
        canvas_id=eff_cid,
        node_id=eff_nid,
    )
    try:
        with audit.bind():
            coro = provider.generate_text(req)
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
        output_payload={"text_length": len(getattr(res, "text", "") or "")},
    )
    return res


def is_vision_capable_agent_model(provider_name: str | None, model_id: str | None) -> bool:
    """Return True when the Agent brain LLM accepts direct inline `BinaryContent` vision frames."""
    prov = (provider_name or "").strip().lower()
    mid = (model_id or "").strip().lower()
    if ":" in mid:
        p_prefix, mid = mid.split(":", 1)
        mid = mid.strip()
        if not prov:
            prov = p_prefix.strip()
    return (
        (prov == "deepseek" and mid == "deepseek-flash")
        or (
            prov == "volcengine"
            and (
                "doubao-seed-evolving" in mid
                or "doubao-seed-2-1-" in mid
                or "doubao-seed-2.1-" in mid
            )
        )
        or (prov == "dashscope" and ("omni" in mid or "vl" in mid or "qwen3.8" in mid))
    )


async def _run_dashscope_video_stream_understanding(
    *,
    models: ModelRegistry,
    url: str,
    out: dict[str, Any],
    media: LoadedMedia | None,
    is_external_public: bool,
    prompt: str,
    timeout_sec: float = ARK_MULTIMODAL_TIMEOUT_SEC,
    node: CanvasNode | None = None,
    user_id: str | None = None,
) -> str:
    """3rd-tier Bailian `dashscope:qwen3.8-omni-flash` video stream understanding fallback."""
    if not getattr(models.settings, "dashscope_api_key", None):
        return ""
    try:
        omni_provider, omni_id = models.resolve_llm("dashscope:qwen3.8-omni-flash")
        url_ext = Path(url.split("?", 1)[0].split("#", 1)[0]).suffix.lower() if url else ""
        hint_mime = (
            (media.mime_type if media is not None else "") or str(out.get("mime_type") or "")
        ).split(";", 1)[0].strip().lower()
        known_size = int(
            (media.size if media is not None and media.size else 0)
            or out.get("size_bytes")
            or 0
        )
        is_supported_fmt = (
            hint_mime in _ARK_VIDEO_SUPPORTED_MIMES or url_ext in _ARK_VIDEO_SUPPORTED_EXTS
        )
        video_urls: list[str] = []
        if (
            is_external_public
            and is_supported_fmt
            and (known_size <= 0 or known_size <= ARK_VIDEO_PUBLIC_URL_MAX_BYTES)
        ):
            video_urls = [url]
        elif media is not None and (media.local_path is not None or media.data):
            eff_mime = (media.mime_type or "").split(";", 1)[0].strip().lower()
            src_ext = media.local_path.suffix.lower() if media.local_path else url_ext
            eff_supported = (
                eff_mime in _ARK_VIDEO_SUPPORTED_MIMES or src_ext in _ARK_VIDEO_SUPPORTED_EXTS
            )
            if (
                eff_supported
                and media.data
                and len(media.data) <= DASHSCOPE_INLINE_RAW_MAX_BYTES
                and eff_mime.startswith("video/")
            ):
                video_urls = [await media.to_data_uri_async()]
            else:
                with tempfile.TemporaryDirectory(prefix="lumen_ds_vid_") as td:
                    td_path = Path(td)
                    src_p: Path | None = (
                        media.local_path
                        if (media.local_path is not None and media.local_path.is_file())
                        else None
                    )
                    if src_p is None and media.data:
                        src_p = td_path / f"src{src_ext or '.mp4'}"
                        await asyncio.to_thread(src_p.write_bytes, media.data)
                    if src_p is not None:
                        target_p = (
                            src_p
                            if (
                                eff_supported
                                and src_p.stat().st_size <= DASHSCOPE_INLINE_RAW_MAX_BYTES
                            )
                            else await asyncio.to_thread(
                                _transcode_video_for_ark_sync, src_p, td_path
                            )
                        )
                        if target_p.stat().st_size > DASHSCOPE_INLINE_RAW_MAX_BYTES:
                            target_p = await asyncio.to_thread(
                                _transcode_video_for_dashscope_compact_sync,
                                src_p,
                                td_path,
                            )
                        if target_p.stat().st_size <= DASHSCOPE_INLINE_RAW_MAX_BYTES:
                            conv_b = await asyncio.to_thread(target_p.read_bytes)
                            mime_u = (
                                eff_mime
                                if (target_p == src_p and eff_mime.startswith("video/"))
                                else "video/mp4"
                            )
                            video_urls = [f"data:{mime_u};base64," + await _b64encode_async(conv_b)]
        if not video_urls:
            return ""
        res = await _audited_vlm_generate_text(
            omni_provider,
            TextGenerationRequest(
                model_id=omni_id,
                prompt=prompt,
                video_urls=video_urls,
                thinking_enabled=False,
            ),
            action="vlm_video_understand",
            node=node,
            user_id=user_id,
            timeout_sec=timeout_sec,
        )
        return (res.text or "").strip()
    except TimeoutError:
        logger.warning(
            "DashScope Qwen Omni video stream understanding timed out after %.1fs",
            timeout_sec,
        )
        return ""
    except Exception as exc:
        logger.warning("DashScope Qwen Omni video stream understanding failed: %s", exc)
        return ""


async def _run_ark_video_stream_understanding(
    *,
    models: ModelRegistry,
    url: str,
    out: dict[str, Any],
    media: LoadedMedia | None,
    is_external_public: bool,
    prompt: str,
    dur_sec: float | None,
    prefer_lite: bool = True,
    load_media_cb: Any = None,
    timeout_sec: float = ARK_MULTIMODAL_TIMEOUT_SEC,
    node: CanvasNode | None = None,
    user_id: str | None = None,
) -> str:
    """Native Volcengine Ark video+audio stream understanding with DashScope Qwen Omni 3rd-tier fallback."""
    has_ark = bool(models.settings.volcengine_ark_api_key)
    has_dashscope = bool(getattr(models.settings, "dashscope_api_key", None))
    if not has_ark and not has_dashscope:
        return ""
    owned_media: LoadedMedia | None = None
    eff_media = media
    try:
        if has_ark:
            try:
                if prefer_lite:
                    aud_spec = models.default_spec("audio_understanding")
                    if aud_spec.startswith("volcengine:"):
                        vlm_provider, vlm_id = models.resolve_llm(aud_spec)
                    else:
                        vlm_provider, vlm_id = models.resolve_llm(
                            "volcengine:doubao-seed-2-1-lite-260915"
                        )
                else:
                    vlm_provider, vlm_id = models.resolve_llm(models.default_spec("vlm"))

                if dur_sec is not None and dur_sec > 0:
                    if dur_sec <= 10.0:
                        ark_fps = 1.0
                    elif dur_sec <= 30.0:
                        ark_fps = 0.5
                    else:
                        ark_fps = max(0.2, min(0.5, round(15.0 / dur_sec, 2)))
                else:
                    ark_fps = 0.5
                ark_fps = max(0.2, min(1.0, ark_fps))

                url_ext = Path(url.split("?", 1)[0].split("#", 1)[0]).suffix.lower() if url else ""
                hint_mime = (
                    (eff_media.mime_type if eff_media is not None else "")
                    or str(out.get("mime_type") or "")
                ).split(";", 1)[0].strip().lower()
                known_size = int(
                    (eff_media.size if eff_media is not None and eff_media.size else 0)
                    or out.get("size_bytes")
                    or 0
                )
                is_supported_fmt = (
                    hint_mime in _ARK_VIDEO_SUPPORTED_MIMES or url_ext in _ARK_VIDEO_SUPPORTED_EXTS
                )

                video_urls: list[str] = []
                file_ids: list[dict[str, str]] = []

                if (
                    is_external_public
                    and is_supported_fmt
                    and (known_size <= 0 or known_size <= ARK_VIDEO_PUBLIC_URL_MAX_BYTES)
                ):
                    video_urls = [url]
                else:
                    if eff_media is None and callable(load_media_cb):
                        owned_media = await load_media_cb()
                        eff_media = owned_media
                    if eff_media is not None and (
                        eff_media.local_path is not None or eff_media.data
                    ):
                        eff_mime = (eff_media.mime_type or "").split(";", 1)[0].strip().lower()
                        src_ext = (
                            eff_media.local_path.suffix.lower()
                            if eff_media.local_path
                            else url_ext
                        )
                        eff_supported = (
                            eff_mime in _ARK_VIDEO_SUPPORTED_MIMES
                            or src_ext in _ARK_VIDEO_SUPPORTED_EXTS
                        )
                        with tempfile.TemporaryDirectory(prefix="lumen_ark_vid_") as td:
                            td_path = Path(td)
                            src_p: Path | None = (
                                eff_media.local_path
                                if (
                                    eff_media.local_path is not None
                                    and eff_media.local_path.is_file()
                                )
                                else None
                            )
                            if not eff_supported:
                                if src_p is None and eff_media.data:
                                    src_p = td_path / f"src{src_ext or '.webm'}"
                                    await asyncio.to_thread(src_p.write_bytes, eff_media.data)
                                if src_p is not None:
                                    conv_mp4 = await asyncio.to_thread(
                                        _transcode_video_for_ark_sync, src_p, td_path
                                    )
                                    conv_sz = conv_mp4.stat().st_size
                                    if conv_sz <= ARK_VIDEO_BASE64_MAX_BYTES:
                                        conv_b = await asyncio.to_thread(conv_mp4.read_bytes)
                                        video_urls = [
                                            "data:video/mp4;base64,"
                                            + await _b64encode_async(conv_b)
                                        ]
                                    elif hasattr(vlm_provider, "upload_media_file"):
                                        fid = await asyncio.wait_for(
                                            vlm_provider.upload_media_file(  # type: ignore[attr-defined]
                                                conv_mp4, video_model_id=vlm_id, video_fps=ark_fps
                                            ),
                                            timeout=timeout_sec,
                                        )
                                        file_ids = [{"type": "input_video", "file_id": fid}]
                            else:
                                if (
                                    eff_media.data
                                    and len(eff_media.data) <= ARK_VIDEO_BASE64_MAX_BYTES
                                    and eff_mime.startswith("video/")
                                ):
                                    video_urls = [await eff_media.to_data_uri_async()]
                                else:
                                    if src_p is None and eff_media.data:
                                        src_p = td_path / f"upload{src_ext or '.mp4'}"
                                        await asyncio.to_thread(src_p.write_bytes, eff_media.data)
                                    if src_p is not None and hasattr(
                                        vlm_provider, "upload_media_file"
                                    ):
                                        fid = await asyncio.wait_for(
                                            vlm_provider.upload_media_file(  # type: ignore[attr-defined]
                                                src_p, video_model_id=vlm_id, video_fps=ark_fps
                                            ),
                                            timeout=timeout_sec,
                                        )
                                        file_ids = [{"type": "input_video", "file_id": fid}]

                if video_urls or file_ids:
                    res = await _audited_vlm_generate_text(
                        vlm_provider,
                        _build_text_gen_request(
                            model_id=vlm_id,
                            prompt=prompt,
                            video_urls=video_urls,
                            file_ids=file_ids,
                            video_fps=ark_fps if video_urls else None,
                            thinking_enabled=False,
                        ),
                        action="vlm_video_understand",
                        node=node,
                        user_id=user_id,
                        timeout_sec=timeout_sec,
                    )
                    ans = (res.text or "").strip()
                    if ans:
                        return ans
            except TimeoutError:
                logger.warning(
                    "Volcengine Ark video stream understanding timed out after %.1fs",
                    timeout_sec,
                )
            except Exception as exc:
                logger.warning("Volcengine Ark video stream understanding failed: %s", exc)

        if has_dashscope:
            if not is_external_public and eff_media is None and callable(load_media_cb):
                owned_media = await load_media_cb()
                eff_media = owned_media
            return await _run_dashscope_video_stream_understanding(
                models=models,
                url=url,
                out=out,
                media=eff_media,
                is_external_public=is_external_public,
                prompt=prompt,
                timeout_sec=timeout_sec,
                node=node,
                user_id=user_id,
            )
        return ""
    finally:
        if owned_media is not None:
            owned_media.cleanup()


async def answer_visual_question_with_vlm(
    *,
    question: str,
    models: ModelRegistry,
    image_urls: Sequence[str] = (),
    reference_image_urls: Sequence[str] = (),
    video_urls: Sequence[str] = (),
    character_cards: Sequence[dict[str, Any]] | None = None,
    explicit_character_ids: Sequence[str] | None = None,
    storage: StorageProvider | None = None,
    node: CanvasNode | None = None,
    canvas_id: str | None = None,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
) -> str:
    """Targeted VLM Q&A helper supporting `question` + optional `@Character` reference anchor comparison."""
    clean_q = (question or "").strip() or IMAGE_PERCEPTION_PROMPT
    eff_canvas_id = canvas_id or (getattr(node, "canvas_id", None) if node is not None else None)
    merged_refs: list[str] = list(dict.fromkeys(str(u).strip() for u in reference_image_urls if str(u).strip()))
    for auto_u in extract_mentioned_character_ref_urls(
        clean_q, character_cards, explicit_character_ids=explicit_character_ids
    ):
        if auto_u not in merged_refs:
            merged_refs.append(auto_u)

    has_ds_key = bool(models.settings.deepseek_api_key)

    # Pre-authorize internal storage keys sequentially before parallel downloads so `db=None` is safe in gather.
    eff_preauth: set[str] = set(preauthorized_keys or ())
    if db is not None and storage is not None:
        for cand_u in (*list(image_urls)[:4], *merged_refs[:3]):
            cu = str(cand_u or "").strip()
            if not cu or cu.startswith("data:"):
                continue
            ckey = _extract_storage_object_key({}, cu, storage)
            norm_ck = normalize_storage_object_key(ckey) if ckey else None
            if norm_ck and norm_ck not in eff_preauth:
                if await is_storage_object_key_authorized(
                    norm_ck,
                    db=db,
                    requester_user_id=requester_user_id,
                    canvas_id=eff_canvas_id,
                    allow_unauthenticated_same_canvas=(requester_user_id is None),
                ):
                    eff_preauth.add(norm_ck)

    vlm_sem = asyncio.Semaphore(6)

    async def _prepare_vlm_image_pair(
        raw_u: str, *, use_node: CanvasNode | None = None
    ) -> tuple[str | None, str | None, bool]:
        """Return `(deepseek_uri, ark_fullres_uri, is_heic)`."""
        u = raw_u.strip()
        if not u:
            return None, None, False
        if u.startswith("data:image/"):
            low_u = u[:64].lower()
            is_heic = low_u.startswith(("data:image/heic", "data:image/heif"))
            return (None if is_heic else u), u, is_heic
        async with vlm_sem:
            loaded = await _load_Standalone_url_media(
                u,
                storage,
                node=use_node,
                canvas_id=eff_canvas_id,
                max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
                db=None,
                requester_user_id=requester_user_id,
                preauthorized_keys=eff_preauth,
            )
        if loaded and loaded.data and (
            loaded.mime_type in DEEPSEEK_SUPPORTED_IMAGE_MIMES
            or (loaded.mime_type.startswith("image/") and loaded.mime_type != "image/svg+xml")
        ):
            is_heic = loaded.mime_type in ("image/heic", "image/heif")
            ark_uri = await loaded.to_data_uri_async()
            ds_uri: str | None = None
            if not is_heic and has_ds_key:
                nb, nm, _, _ = await asyncio.to_thread(
                    _normalize_image_for_deepseek_vision, loaded.data, loaded.mime_type
                )
                if nm in DEEPSEEK_SUPPORTED_IMAGE_MIMES and len(nb) <= MAX_DEEPSEEK_VISION_BYTES:
                    ds_uri = await LoadedMedia(
                        mime_type=nm, url=u, size=len(nb), data=nb
                    ).to_data_uri_async()
            return ds_uri, ark_uri, is_heic
        return None, None, False

    main_urls = list(image_urls)[:4]
    ref_urls = merged_refs[:3]
    pair_results = await asyncio.gather(
        *[_prepare_vlm_image_pair(u, use_node=node) for u in main_urls],
        *[_prepare_vlm_image_pair(ru, use_node=None) for ru in ref_urls],
    )
    main_results = pair_results[: len(main_urls)]
    ref_results = pair_results[len(main_urls) :]

    ds_main: list[str] = []
    ark_main: list[str] = []
    any_heic = False
    for ds_u, ark_u, is_h in main_results:
        if is_h:
            any_heic = True
        if ds_u:
            ds_main.append(ds_u)
        if ark_u:
            ark_main.append(ark_u)

    ds_refs: list[str] = []
    ark_refs: list[str] = []
    for ds_u, ark_u, is_h in ref_results:
        if is_h:
            any_heic = True
        if ds_u:
            ds_refs.append(ds_u)
        if ark_u:
            ark_refs.append(ark_u)

    eff_main_count = len(ark_main or ds_main)
    eff_ref_count = len(ark_refs or ds_refs)
    if eff_ref_count:
        qa_prompt = (
            f"导演审片提问：{clean_q}\n"
            f"输入说明：前 {eff_main_count} 张为待审阅目标画面，"
            f"后 {eff_ref_count} 张为 @角色/资产 标准参考锚点图。\n"
            "请严格逐项对比人物五官脸型、发型服饰、关键道具、构图光影及文字/手部细节，"
            "客观指出一致之处与具体偏差瑕疵，切勿敷衍或猜测。控制在 320 字以内。"
        )
    else:
        qa_prompt = (
            f"导演审片提问：{clean_q}\n"
            "请仔细观察画面细节（主体特征、局部圈选细节、五官手部、文字、构图光影与崩坏瑕疵），"
            "针对上述问题给出准确、客观的回答，切勿凭空猜测。控制在 300 字以内。"
        )

    ds_all_imgs = [*ds_main, *ds_refs]
    ark_all_imgs = [*ark_main, *ark_refs]
    if ds_main and not video_urls and has_ds_key and not any_heic:
        try:
            flash_llm, flash_id = models.resolve_agent_llm("deepseek:deepseek-flash")
            res = await _audited_vlm_generate_text(
                flash_llm,
                TextGenerationRequest(
                    model_id=flash_id,
                    prompt=qa_prompt,
                    image_urls=ds_all_imgs,
                    params={"reasoning_effort": "low"},
                ),
                action="vlm_visual_qa",
                node=node,
                canvas_id=eff_canvas_id,
                user_id=requester_user_id,
            )
            if res.text.strip():
                return res.text.strip()
        except Exception as exc:
            logger.warning("DeepSeek VLM Q&A failed (falling back to Ark VLM if available): %s", exc)

    if (ark_all_imgs or video_urls) and models.settings.volcengine_ark_api_key:
        try:
            vlm_provider, vlm_id = models.resolve_llm(models.default_spec("vlm"))
            use_xhigh = _question_needs_xhigh_detail(clean_q, len(ark_all_imgs))
            res = await _audited_vlm_generate_text(
                vlm_provider,
                _build_text_gen_request(
                    model_id=vlm_id,
                    prompt=qa_prompt,
                    image_urls=ark_all_imgs,
                    video_urls=list(video_urls)[:1],
                    video_fps=1.0,
                    thinking_enabled=False,
                    image_detail="xhigh" if use_xhigh else None,
                ),
                action="vlm_visual_qa",
                node=node,
                canvas_id=eff_canvas_id,
                user_id=requester_user_id,
            )
            if res.text.strip():
                return res.text.strip()
        except Exception as exc:
            logger.warning("Volcengine Ark VLM Q&A failed: %s", exc)

    if (
        (ark_all_imgs or video_urls)
        and getattr(models.settings, "dashscope_api_key", None)
        and not any_heic
    ):
        try:
            omni_provider, omni_id = models.resolve_llm("dashscope:qwen3.8-omni-flash")
            res = await _audited_vlm_generate_text(
                omni_provider,
                TextGenerationRequest(
                    model_id=omni_id,
                    prompt=qa_prompt,
                    image_urls=ark_all_imgs,
                    video_urls=list(video_urls)[:1],
                    thinking_enabled=False,
                ),
                action="vlm_visual_qa",
                node=node,
                canvas_id=eff_canvas_id,
                user_id=requester_user_id,
            )
            if res.text.strip():
                return res.text.strip()
        except Exception as exc:
            logger.warning("DashScope Qwen Omni VLM Q&A failed: %s", exc)

    return ""


def _image_has_alpha(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA"):
        alpha = img.getchannel("A")
        extrema = alpha.getextrema()
        return bool(extrema and extrema[0] < 255)
    if img.mode == "P" and "transparency" in img.info:
        return True
    return False


def _normalize_image_for_deepseek_vision(
    data: bytes, mime_type: str
) -> tuple[bytes, str, int, int]:
    """Normalize image bytes to fit DeepSeek V4.1's `<= 1024` vision token grid & `<= 2 MiB` budget.
    Fails open returning `(data, mime_type, 0, 0)` if Pillow cannot decode synthetic/corrupt test bytes.
    """
    try:
        with Image.open(io.BytesIO(data)) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            w, h = img.size
            if w <= 0 or h <= 0:
                return data, mime_type, 0, 0
            tw, th = deepseek_request_image_dimensions(w, h)
            needs_resize = (tw, th) != (w, h)
            needs_reencode = (
                needs_resize
                or len(data) > MAX_DEEPSEEK_VISION_BYTES
                or mime_type not in DEEPSEEK_SUPPORTED_IMAGE_MIMES
            )
            if not needs_reencode:
                return data, mime_type, w, h

            has_alpha = _image_has_alpha(img)
            if needs_resize:
                img = img.resize((tw, th), Image.Resampling.LANCZOS)

            if has_alpha:
                rgba = img.convert("RGBA")
                best_bytes = data
                for q in (82, 68, 55):
                    buf = io.BytesIO()
                    rgba.save(buf, format="WEBP", quality=q, method=0)
                    best_bytes = buf.getvalue()
                    if len(best_bytes) <= MAX_DEEPSEEK_VISION_BYTES:
                        break
                return best_bytes, "image/webp", tw, th

            rgb = img.convert("RGB")
            best_bytes = data
            for q in (85, 75, 60):
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=q)
                best_bytes = buf.getvalue()
                if len(best_bytes) <= MAX_DEEPSEEK_VISION_BYTES:
                    break
            return best_bytes, "image/jpeg", tw, th
    except Exception:
        return data, mime_type, 0, 0


def _save_caption_on_node(
    node: CanvasNode,
    url: str,
    caption: str,
    *,
    source: str | None = None,
) -> None:
    cleaned = caption.strip()
    if not cleaned:
        return
    out = dict(node.output or {})
    out["media_caption"] = cleaned
    out["media_caption_url"] = url
    if source:
        out["media_caption_source"] = source
    elif "media_caption_source" in out:
        out.pop("media_caption_source", None)
    node.output = out
    flag_modified(node, "output")
    if _is_generic_upload_summary(node):
        node.summary = cleaned.replace("\n", " ")[:110]


def _has_volcengine_speech_creds(settings: Any) -> bool:
    return bool(
        getattr(settings, "volcengine_speech_api_key", None)
        or (
            getattr(settings, "volcengine_speech_app_id", None)
            and getattr(settings, "volcengine_speech_access_token", None)
        )
    )


def _format_sauc_asr_ts(sec: float) -> str:
    s = max(0.0, float(sec))
    mins = int(s // 60)
    rem = s - mins * 60
    return f"{mins:02d}:{rem:05.2f}" if mins > 0 else f"{rem:.2f}s"


def _infer_media_temp_suffix(media: LoadedMedia) -> str:
    mime_low = (media.mime_type or "").split(";", 1)[0].strip().lower()
    mime_map = {
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/wave": ".wav",
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/mp4": ".m4a",
        "audio/x-m4a": ".m4a",
        "audio/m4a": ".m4a",
        "audio/aac": ".aac",
        "audio/ogg": ".ogg",
        "audio/flac": ".flac",
        "audio/webm": ".webm",
        "video/quicktime": ".mov",
        "video/webm": ".webm",
        "video/mp4": ".mp4",
    }
    if mime_low in mime_map:
        return mime_map[mime_low]
    url_ext = Path((media.url or "").split("?", 1)[0].split("#", 1)[0]).suffix.lower()
    if url_ext in (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".webm", ".mov", ".mp4"):
        return url_ext
    return ".wav" if mime_low.startswith("audio/") else ".mp4"


async def _stream_transcribe_pcm_with_audit(
    models: ModelRegistry,
    aud_prov: Any,
    pcm_bytes: bytes,
    *,
    format_ts_fn: Any = _format_sauc_asr_ts,
    max_sec: int = 90,
    node: CanvasNode | None = None,
    canvas_id: str | None = None,
    user_id: str | None = None,
    audit_deps: Any = None,
    operation: str = "agent_media_asr",
) -> str:
    if not pcm_bytes or not hasattr(aud_prov, "stream_transcribe"):
        return ""
    eff_uid = user_id or (
        getattr(audit_deps, "requester_user_id", None) if audit_deps is not None else None
    )
    eff_cid = (
        canvas_id
        or (getattr(audit_deps, "canvas_id", None) if audit_deps is not None else None)
        or (getattr(node, "canvas_id", None) if node is not None else None)
    )
    eff_nid = getattr(node, "id", None) if node is not None else None
    eff_tid = getattr(audit_deps, "thread_id", None) if audit_deps is not None else None
    eff_rid = getattr(audit_deps, "run_id", None) if audit_deps is not None else None

    step = 6400  # 200ms @ 16kHz 16-bit mono PCM
    chunk_count = math.ceil(len(pcm_bytes) / step)
    pcm_duration_sec = round(len(pcm_bytes) / 32000.0, 3)
    asr_provider_name = str(getattr(aud_prov, "provider_name", "") or "volcengine")
    settings_obj = getattr(models, "settings", None)
    eff_asr_model_id = (
        "deepseek-asr"
        if asr_provider_name == "deepseek"
        else (
            str(getattr(settings_obj, "volcengine_asr_resource_id", "") or "").strip()
            or "volcengine-asr"
        )
    )

    async def _pcm_iter(raw: bytes = pcm_bytes) -> AsyncIterator[bytes]:
        for off in range(0, len(raw), step):
            yield raw[off : off + step]

    started_at = datetime.now(UTC)
    started_mono = time.monotonic()
    final_text = ""
    latest_utterances: list[dict[str, Any]] = []
    last_log_id: str | None = None
    asr_status = "success"
    asr_error: BaseException | None = None
    transcript_out = ""
    try:
        async for chunk in aud_prov.stream_transcribe(
            _pcm_iter(),
            audio_format="pcm",
            sample_rate=16000,
        ):
            if getattr(chunk, "text", None):
                final_text = str(chunk.text).strip()
            utts = getattr(chunk, "utterances", None)
            if isinstance(utts, list) and utts:
                latest_utterances = [u for u in utts if isinstance(u, dict)]
            if getattr(chunk, "log_id", None):
                last_log_id = str(chunk.log_id)

        lines_out: list[str] = []
        for utt in latest_utterances:
            u_txt = str(utt.get("text") or "").strip()
            if not u_txt:
                continue
            raw_st = utt.get("start_time")
            raw_et = utt.get("end_time")
            try:
                st_s = float(raw_st) / 1000.0 if raw_st is not None else None
                et_s = float(raw_et) / 1000.0 if raw_et is not None else None
            except (TypeError, ValueError):
                st_s, et_s = None, None
            if st_s is not None and et_s is not None and et_s > st_s:
                lines_out.append(f"[{format_ts_fn(st_s)}–{format_ts_fn(et_s)}] {u_txt}")
            else:
                lines_out.append(u_txt)
        transcript_out = "\n".join(lines_out) if lines_out else final_text
        return transcript_out
    except asyncio.CancelledError as c_exc:
        asr_status = "cancelled"
        asr_error = c_exc
        raise
    except Exception as exc:
        asr_status = "failed"
        asr_error = exc
        raise
    finally:
        latency_ms = max(0, int((time.monotonic() - started_mono) * 1000))
        vendor_processed = (
            asr_status == "success"
            or last_log_id is not None
            or bool(final_text)
            or bool(latest_utterances)
        )
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await record_completed_audit(
                category="asr",
                provider=asr_provider_name,
                model_id=eff_asr_model_id,
                action=operation,
                status=asr_status,
                input_summary=f"媒体音轨识别 (pcm, 16000Hz, {len(pcm_bytes)}B)",
                input_payload={
                    "audio_format": "pcm",
                    "sample_rate": 16000,
                    "audio_bytes": len(pcm_bytes),
                    "chunk_count": chunk_count,
                },
                params={
                    "audio_format": "pcm",
                    "sample_rate": 16000,
                    "max_sec": max_sec,
                },
                output_summary=(transcript_out or final_text or None),
                output_payload={
                    "transcript": transcript_out or final_text,
                    "log_id": last_log_id,
                },
                usage=(
                    {
                        "duration_sec": pcm_duration_sec,
                        "audio_bytes": len(pcm_bytes),
                    }
                    if vendor_processed
                    else None
                ),
                vendor_request_id=last_log_id,
                duration_sec=pcm_duration_sec if vendor_processed else None,
                latency_ms=latency_ms,
                started_at=started_at,
                error=asr_error,
                user_id=eff_uid,
                canvas_id=eff_cid,
                node_id=eff_nid,
                thread_id=eff_tid,
                run_id=eff_rid,
                preloaded_node=node,
            )


async def run_sauc_timestamped_asr_for_media(
    models: ModelRegistry,
    media: LoadedMedia | None,
    *,
    timeout_sec: float = 12.0,
    max_sec: int = 90,
    node: CanvasNode | None = None,
    canvas_id: str | None = None,
    user_id: str | None = None,
    audit_deps: Any = None,
    operation: str = "agent_media_asr",
) -> str:
    """Non-fatal, lock-free SAUC 2.0 timestamped ASR helper for parallel perception & audio inspect."""
    if media is None or (media.local_path is None and not media.data):
        return ""
    if not _has_volcengine_speech_creds(getattr(models, "settings", None)):
        return ""

    from app.services.image_studio import (
        SubprocessCancelToken,
        activate_subprocess_cancel_token,
        reset_subprocess_cancel_token,
        run_ffmpeg_killable,
    )

    cancel_token = SubprocessCancelToken()

    def _extract_pcm_16k_sync() -> bytes | None:
        ctx_tok = activate_subprocess_cancel_token(cancel_token)
        try:
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            with tempfile.TemporaryDirectory(
                prefix="lumen_sauc_asr_", ignore_cleanup_errors=True
            ) as td_str:
                td = Path(td_str)
                src_p: Path | None = None
                if media.local_path is not None and media.local_path.is_file():
                    src_p = media.local_path
                elif media.data:
                    src_p = td / f"input{_infer_media_temp_suffix(media)}"
                    src_p.write_bytes(media.data)
                if src_p is None or not src_p.is_file():
                    return None
                pcm_p = td / "track_16k.pcm"
                cmd = [
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(src_p.resolve()),
                    "-t",
                    str(max_sec),
                    "-vn",
                    "-map",
                    "0:a:0",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-f",
                    "s16le",
                    "-acodec",
                    "pcm_s16le",
                    str(pcm_p.resolve()),
                ]
                proc = run_ffmpeg_killable(
                    cmd, cwd=str(td), timeout=10, cancel_token=cancel_token
                )
                if proc.returncode != 0 or not pcm_p.is_file() or pcm_p.stat().st_size <= 0:
                    return None
                return pcm_p.read_bytes()
        finally:
            reset_subprocess_cancel_token(ctx_tok)

    async def _run_sauc_inner() -> str:
        aud_prov, _ = models.resolve_audio("volcengine:seed-audio-1.0")
        if not hasattr(aud_prov, "stream_transcribe"):
            return ""
        pcm_bytes = await asyncio.to_thread(_extract_pcm_16k_sync)
        if not pcm_bytes:
            return ""
        return await _stream_transcribe_pcm_with_audit(
            models,
            aud_prov,
            pcm_bytes,
            format_ts_fn=_format_sauc_asr_ts,
            max_sec=max_sec,
            node=node,
            canvas_id=canvas_id,
            user_id=user_id,
            audit_deps=audit_deps,
            operation=operation,
        )

    async def _reap_proc() -> None:
        if cancel_token.has_active_procs():
            try:
                await asyncio.shield(
                    asyncio.to_thread(cancel_token.cancel_and_kill_all, 1.5)
                )
            except BaseException:
                cancel_token.cancel_and_kill_all(0.2)
        else:
            cancel_token.cancel_and_kill_all(0.2)

    try:
        return (await asyncio.wait_for(_run_sauc_inner(), timeout=timeout_sec)).strip()
    except TimeoutError:
        await _reap_proc()
        logger.debug("Parallel SAUC 2.0 ASR timed out after %.1fs (non-fatal)", timeout_sec)
        return ""
    except asyncio.CancelledError:
        cancel_token.cancel_and_kill_all(0.2)
        raise
    except Exception as exc:
        await _reap_proc()
        logger.debug("Parallel SAUC 2.0 ASR failed (non-fatal): %s", exc)
        return ""


def _append_sauc_asr_to_caption(caption: str | None, asr_text: str) -> str | None:
    clean_asr = " / ".join(
        ln.strip() for ln in (asr_text or "").splitlines() if ln.strip()
    ).strip()
    if not clean_asr:
        return caption
    asr_line = (
        "\n  - [ASR 逐句台词时间戳（可直接用于 export_rough_cut subtitles 打轴，无需再调 inspect）]: "
        f"{clean_asr[:1000]}"
    )
    if caption:
        return f"{caption}{asr_line}"
    return asr_line.lstrip("\n")


async def _perceive_single_node(
    node: CanvasNode,
    *,
    models: ModelRegistry,
    storage: StorageProvider,
    agent_supports_vision: bool,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
    target_url: str | None = None,
    effective_meta: dict[str, Any] | None = None,
    is_historical_version: bool = False,
    question: str | None = None,
    character_cards: Sequence[dict[str, Any]] | None = None,
    explicit_character_ids: Sequence[str] | None = None,
    include_sauc_asr: bool = True,
) -> tuple[str | None, BinaryContent | ImageUrl | None, bool, tuple[int, int]]:
    """Analyze a single media node if needed. Returns `(caption, image_part, mutated, dims)`."""
    out = dict(effective_meta if effective_meta is not None else (node.output or {}))
    cfg = dict(node.config or {})
    cfg_params = dict(cfg.get("params") or {})
    url = str(target_url if target_url is not None else (out.get("url") or "")).strip()
    if not url:
        return None, None, False, (0, 0)

    clean_question = (question or "").strip()
    bypass_cache = bool(clean_question)
    can_persist_caption = (not is_historical_version) and (not bypass_cache)

    is_local_backed = _is_local_storage_backed(out, url, storage)
    is_storage_backed = is_local_backed or bool(
        _extract_storage_object_key(out if target_url is None else {}, url, storage)
    )
    is_external_public = (
        bool(url.startswith(("http://", "https://")))
        and not is_storage_backed
        and await _is_safe_download_url(url)
    )

    raw_orig_out = dict(node.output or {})
    cached_caption = (
        str(raw_orig_out.get("media_caption") or "").strip()
        if (
            not bypass_cache
            and raw_orig_out.get("media_caption_url") == url
            and raw_orig_out.get("media_caption")
        )
        else ""
    )

    # 1. Image Node
    if node.node_type == "image":
        if bypass_cache and not agent_supports_vision:
            vlm_ans = await answer_visual_question_with_vlm(
                question=clean_question,
                models=models,
                image_urls=[url],
                character_cards=character_cards,
                explicit_character_ids=explicit_character_ids,
                storage=storage,
                node=node,
                db=db,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_keys,
            )
            if vlm_ans:
                return f"针对「{clean_question[:80]}」的画面核查：{vlm_ans}", None, False, (0, 0)

        if not agent_supports_vision and cached_caption and not bypass_cache:
            return cached_caption, None, False, (0, 0)

        media = await load_node_media(
            node,
            storage,
            target_url=url,
            max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
            db=db,
            requester_user_id=requester_user_id,
            preauthorized_keys=preauthorized_keys,
        )
        binary_img: BinaryContent | ImageUrl | None = None
        img_dims = (0, 0)
        if media and media.data and (
            media.mime_type in DEEPSEEK_SUPPORTED_IMAGE_MIMES
            or (media.mime_type.startswith("image/") and media.mime_type != "image/svg+xml")
        ):
            norm_bytes, norm_mime, tw, th = await asyncio.to_thread(
                _normalize_image_for_deepseek_vision, media.data, media.mime_type
            )
            if (
                norm_mime in DEEPSEEK_SUPPORTED_IMAGE_MIMES
                and len(norm_bytes) <= MAX_DEEPSEEK_VISION_BYTES
            ):
                media = LoadedMedia(
                    mime_type=norm_mime,
                    url=media.url,
                    size=len(norm_bytes),
                    data=norm_bytes,
                    local_path=media.local_path,
                )
                binary_img = BinaryContent(data=norm_bytes, media_type=norm_mime)
                img_dims = (tw, th)

        if agent_supports_vision:
            if binary_img is None:
                if (
                    media is not None
                    and media.data
                    and media.mime_type.startswith("image/")
                    and media.mime_type != "image/svg+xml"
                ):
                    is_heic_vis = media.mime_type in ("image/heic", "image/heif")
                    fb_prompt = (
                        f"导演审片提问：{clean_question}\n{IMAGE_PERCEPTION_PROMPT}"
                        if bypass_cache
                        else IMAGE_PERCEPTION_PROMPT
                    )
                    if models.settings.volcengine_ark_api_key:
                        try:
                            vlm_provider, vlm_id = models.resolve_llm(models.default_spec("vlm"))
                            use_xhigh = bypass_cache and _question_needs_xhigh_detail(
                                clean_question, 1
                            )
                            res = await _audited_vlm_generate_text(
                                vlm_provider,
                                _build_text_gen_request(
                                    model_id=vlm_id,
                                    prompt=fb_prompt,
                                    image_urls=[await media.to_data_uri_async()],
                                    thinking_enabled=False,
                                    image_detail="xhigh" if use_xhigh else None,
                                ),
                                action="vlm_image_caption",
                                node=node,
                                user_id=requester_user_id,
                            )
                            if res.text.strip():
                                cap_h = res.text.strip()
                                if can_persist_caption:
                                    _save_caption_on_node(node, url, cap_h)
                                return cap_h, None, can_persist_caption, (0, 0)
                        except Exception as exc:
                            logger.warning(
                                "Ark VLM fallback for image node %s failed: %s", node.id, exc
                            )
                    if not is_heic_vis and getattr(models.settings, "dashscope_api_key", None):
                        try:
                            omni_prov, omni_id = models.resolve_llm(
                                "dashscope:qwen3.8-omni-flash"
                            )
                            res = await _audited_vlm_generate_text(
                                omni_prov,
                                TextGenerationRequest(
                                    model_id=omni_id,
                                    prompt=fb_prompt,
                                    image_urls=[await media.to_data_uri_async()],
                                    thinking_enabled=False,
                                ),
                                action="vlm_image_caption",
                                node=node,
                                user_id=requester_user_id,
                            )
                            if res.text.strip():
                                cap_ds = res.text.strip()
                                if can_persist_caption:
                                    _save_caption_on_node(node, url, cap_ds)
                                return cap_ds, None, can_persist_caption, (0, 0)
                        except Exception as exc:
                            logger.warning(
                                "DashScope Omni fallback for image node %s failed: %s",
                                node.id,
                                exc,
                            )
                if cached_caption and not bypass_cache:
                    return (
                        f"{MEDIA_UNREADABLE_NOTICE}（历史摘要仅供参考：{cached_caption}）",
                        None,
                        False,
                        (0, 0),
                    )
                return MEDIA_UNREADABLE_NOTICE, None, False, (0, 0)
            q_note = (
                f"请直接结合高清原图核查问题：{clean_question}"
                if bypass_cache
                else (cached_caption or None)
            )
            return q_note, binary_img, False, img_dims

        is_valid_non_svg_image = bool(
            media
            and media.data
            and (
                media.mime_type in DEEPSEEK_SUPPORTED_IMAGE_MIMES
                or (
                    media.mime_type.startswith("image/")
                    and media.mime_type != "image/svg+xml"
                )
            )
        )
        is_heic_img = bool(
            media and media.mime_type in ("image/heic", "image/heif")
        )

        # Tier 1: DeepSeek Flash Vision (non-HEIC <= 2 MiB)
        if (
            is_valid_non_svg_image
            and media is not None
            and media.data is not None
            and not is_heic_img
            and media.mime_type in DEEPSEEK_SUPPORTED_IMAGE_MIMES
            and len(media.data) <= MAX_DEEPSEEK_VISION_BYTES
            and models.settings.deepseek_api_key
        ):
            try:
                flash_llm, flash_id = models.resolve_agent_llm("deepseek:deepseek-flash")
                res = await _audited_vlm_generate_text(
                    flash_llm,
                    TextGenerationRequest(
                        model_id=flash_id,
                        prompt=IMAGE_PERCEPTION_PROMPT,
                        image_urls=[await media.to_data_uri_async()],
                        params={"reasoning_effort": "low"},
                    ),
                    action="vlm_image_caption",
                    node=node,
                    user_id=requester_user_id,
                )
                if res.text.strip():
                    if can_persist_caption:
                        _save_caption_on_node(node, url, res.text)
                    return res.text.strip(), None, can_persist_caption, (0, 0)
            except Exception as exc:
                logger.warning("DeepSeek VLM caption for image node %s failed: %s", node.id, exc)

        # Tier 2: Volcengine Ark VLM (`doubao-seed-2-1-pro` / `doubao-seed-evolving`) for HEIC AND PNG/JPG/WEBP
        if is_valid_non_svg_image and media is not None and models.settings.volcengine_ark_api_key:
            try:
                vlm_provider, vlm_id = models.resolve_llm(models.default_spec("vlm"))
                res = await _audited_vlm_generate_text(
                    vlm_provider,
                    _build_text_gen_request(
                        model_id=vlm_id,
                        prompt=IMAGE_PERCEPTION_PROMPT,
                        image_urls=[await media.to_data_uri_async()],
                        thinking_enabled=False,
                    ),
                    action="vlm_image_caption",
                    node=node,
                    user_id=requester_user_id,
                )
                if res.text.strip():
                    if can_persist_caption:
                        _save_caption_on_node(node, url, res.text)
                    return res.text.strip(), None, can_persist_caption, (0, 0)
            except Exception as exc:
                logger.warning("Ark VLM perception for image node %s failed: %s", node.id, exc)

        # Tier 3: Bailian `dashscope:qwen3.8-omni-flash` VLM fallback
        if (
            is_valid_non_svg_image
            and media is not None
            and not is_heic_img
            and getattr(models.settings, "dashscope_api_key", None)
        ):
            try:
                omni_provider, omni_id = models.resolve_llm("dashscope:qwen3.8-omni-flash")
                res = await _audited_vlm_generate_text(
                    omni_provider,
                    TextGenerationRequest(
                        model_id=omni_id,
                        prompt=IMAGE_PERCEPTION_PROMPT,
                        image_urls=[await media.to_data_uri_async()],
                        thinking_enabled=False,
                    ),
                    action="vlm_image_caption",
                    node=node,
                    user_id=requester_user_id,
                )
                if res.text.strip():
                    if can_persist_caption:
                        _save_caption_on_node(node, url, res.text)
                    return res.text.strip(), None, can_persist_caption, (0, 0)
            except Exception as exc:
                logger.warning(
                    "DashScope Qwen Omni perception for image node %s failed: %s", node.id, exc
                )

        return MEDIA_UNREADABLE_NOTICE, None, False, (0, 0)

    # 2. Video Node
    if node.node_type == "video":
        # Vision-capable Agent (`deepseek-flash`): extract real FFmpeg 3-frame contact sheet
        # AND concurrently run Ark native video+audio stream understanding when Ark key is configured!
        if agent_supports_vision:
            v_media_vis = await load_node_media(
                node,
                storage,
                target_url=url,
                max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                db=db,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_keys,
                allow_temp_file=True,
            )
            try:
                probed_dur: float | None = None
                has_audio_track = False
                ffmpeg_exe: str | None = None
                has_usable_media = bool(
                    v_media_vis is not None
                    and v_media_vis.mime_type != "image/svg+xml"
                    and (v_media_vis.local_path is not None or v_media_vis.data)
                )
                if has_usable_media and v_media_vis is not None:
                    try:
                        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                        if v_media_vis.local_path is not None and v_media_vis.local_path.is_file():
                            tl_info = await asyncio.to_thread(
                                probe_media_timeline_sync, v_media_vis.local_path, ffmpeg_exe
                            )
                            probed_dur = tl_info.get("duration_sec")
                            has_audio_track = bool(tl_info.get("has_audio"))
                        elif v_media_vis.data:
                            raw_vid_probe = v_media_vis.data

                            def _probe_vis_tl() -> dict[str, Any]:
                                with tempfile.TemporaryDirectory(prefix="lumen_vtl_") as td:
                                    vp = Path(td) / "clip.mp4"
                                    vp.write_bytes(raw_vid_probe)
                                    return probe_media_timeline_sync(vp, ffmpeg_exe)

                            tl_info = await asyncio.to_thread(_probe_vis_tl)
                            probed_dur = tl_info.get("duration_sec")
                            has_audio_track = bool(tl_info.get("has_audio"))
                    except Exception as exc:
                        logger.warning("Video timeline probe failed for node %s: %s", node.id, exc)

                eff_dur_raw = probed_dur or out.get("duration") or cfg_params.get("duration")
                eff_dur_f: float | None = None
                if eff_dur_raw is not None and not isinstance(eff_dur_raw, bool):
                    try:
                        cand_d = float(eff_dur_raw)
                        if math.isfinite(cand_d) and cand_d > 0:
                            eff_dur_f = cand_d
                    except (TypeError, ValueError):
                        eff_dur_f = None

                async def _extract_vis_sheet() -> bytes | None:
                    if not has_usable_media or v_media_vis is None or not ffmpeg_exe:
                        return None
                    try:
                        if v_media_vis.local_path is not None and v_media_vis.local_path.is_file():
                            return await asyncio.to_thread(
                                _build_video_contact_sheet_sync,
                                v_media_vis.local_path,
                                ffmpeg_exe,
                                duration_sec=eff_dur_f,
                            )
                        if v_media_vis.data:
                            raw_vid_b = v_media_vis.data

                            def _extract_from_bytes() -> bytes | None:
                                with tempfile.TemporaryDirectory(prefix="lumen_vcs_") as td:
                                    vp = Path(td) / "clip.mp4"
                                    vp.write_bytes(raw_vid_b)
                                    return _build_video_contact_sheet_sync(
                                        vp, ffmpeg_exe, duration_sec=eff_dur_f
                                    )

                            return await asyncio.to_thread(_extract_from_bytes)
                    except Exception as exc:
                        logger.warning(
                            "3-frame contact sheet extraction failed for node %s: %s", node.id, exc
                        )
                    return None

                already_has_ark_av = bool(
                    cached_caption
                    and str(
                        raw_orig_out.get("media_caption_source")
                        or out.get("media_caption_source")
                        or ""
                    )
                    == "ark_av"
                )
                # Non-blocking initial video TTFT: only invoke 45s Ark video stream when an explicit
                # `question` is set (`bypass_cache`). On initial TTFT, inject fast Contact Sheet +
                # cached caption immediately and let the Agent call `inspect(detail="video_audio")` on demand.
                should_run_ark_av = bool(
                    (
                        models.settings.volcengine_ark_api_key
                        or getattr(models.settings, "dashscope_api_key", None)
                    )
                    and bypass_cache
                )
                should_run_sauc_vis = bool(
                    include_sauc_asr
                    and bypass_cache
                    and has_usable_media
                    and has_audio_track
                    and _has_volcengine_speech_creds(models.settings)
                )
                ark_av_prompt = (
                    f"导演审片核查问题：{clean_question}\n{VIDEO_PERCEPTION_PROMPT}"
                    if bypass_cache
                    else VIDEO_PERCEPTION_PROMPT
                )

                async def _noop_str() -> str:
                    return ""

                vis_sheet_bytes: bytes | None = None
                ark_av_caption = ""
                sauc_asr_vis = ""
                if should_run_ark_av or should_run_sauc_vis:
                    vis_sheet_bytes, ark_av_caption, sauc_asr_vis = await asyncio.gather(
                        _extract_vis_sheet(),
                        (
                            _run_ark_video_stream_understanding(
                                models=models,
                                url=url,
                                out=out,
                                media=v_media_vis,
                                is_external_public=is_external_public,
                                prompt=ark_av_prompt,
                                dur_sec=eff_dur_f,
                                prefer_lite=True,
                                node=node,
                                user_id=requester_user_id,
                            )
                            if should_run_ark_av
                            else _noop_str()
                        ),
                        (
                            run_sauc_timestamped_asr_for_media(
                                models,
                                v_media_vis,
                                timeout_sec=12.0,
                                node=node,
                                user_id=requester_user_id,
                            )
                            if should_run_sauc_vis
                            else _noop_str()
                        ),
                    )
                else:
                    vis_sheet_bytes = await _extract_vis_sheet()

                mutated_av = False
                if ark_av_caption and can_persist_caption:
                    _save_caption_on_node(node, url, ark_av_caption, source="ark_av")
                    out["media_caption"] = ark_av_caption
                    out["media_caption_source"] = "ark_av"
                    mutated_av = True

                if vis_sheet_bytes:
                    norm_b, norm_m, tw, th = await asyncio.to_thread(
                        _normalize_image_for_deepseek_vision, vis_sheet_bytes, "image/png"
                    )
                    if (
                        norm_m in DEEPSEEK_SUPPORTED_IMAGE_MIMES
                        and len(norm_b) <= MAX_DEEPSEEK_VISION_BYTES
                    ):
                        dur_tag = f"时长:{eff_dur_raw}s · " if eff_dur_raw else ""
                        audio_hint = (
                            "；含内嵌音轨，如需听写对白或细粒度动作可调 inspect(detail='video_audio')"
                            if (
                                has_audio_track
                                and not already_has_ark_av
                                and not ark_av_caption
                                and not sauc_asr_vis
                            )
                            else ""
                        )
                        if ark_av_caption:
                            if bypass_cache:
                                meta_note = (
                                    f"（{dur_tag}已提取视频首/中/尾三帧胶片条 + 原生音视频流解析，"
                                    f"请核查：{clean_question}）\n"
                                    f"{ark_av_caption}"
                                )
                            else:
                                meta_note = (
                                    f"（{dur_tag}视频首/中/尾三帧胶片条 + 原生音视频流解析）\n"
                                    f"{ark_av_caption}"
                                )
                        elif bypass_cache:
                            meta_note = f"（{dur_tag}已提取视频首/中/尾三帧胶片条，请核查：{clean_question}）"
                        elif cached_caption:
                            meta_note = f"（{dur_tag}视频首/中/尾三帧胶片条{audio_hint}）{cached_caption}"
                        else:
                            meta_note = f"（{dur_tag}已提取视频首/中/尾三帧胶片条供视觉审片{audio_hint}）"
                        return (
                            _append_sauc_asr_to_caption(meta_note, sauc_asr_vis),
                            BinaryContent(data=norm_b, media_type=norm_m),
                            mutated_av,
                            (tw, th),
                        )
                elif ark_av_caption or sauc_asr_vis:
                    return (
                        _append_sauc_asr_to_caption(ark_av_caption or None, sauc_asr_vis),
                        None,
                        mutated_av,
                        (0, 0),
                    )
            finally:
                if v_media_vis is not None:
                    v_media_vis.cleanup()

        if bypass_cache and not agent_supports_vision:
            want_sauc_nv = bool(
                include_sauc_asr and _has_volcengine_speech_creds(models.settings)
            )
            v_media_nv: LoadedMedia | None = None
            if want_sauc_nv:
                v_media_nv = await load_node_media(
                    node,
                    storage,
                    target_url=url,
                    max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                    db=db,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=preauthorized_keys,
                    allow_temp_file=True,
                )
            try:
                async def _noop_sauc_nv() -> str:
                    return ""

                if models.settings.volcengine_ark_api_key or getattr(
                    models.settings, "dashscope_api_key", None
                ):
                    ark_qa_ans, sauc_asr_nv = await asyncio.gather(
                        _run_ark_video_stream_understanding(
                            models=models,
                            url=url,
                            out=out,
                            media=v_media_nv,
                            is_external_public=is_external_public,
                            prompt=f"导演审片提问：{clean_question}\n{VIDEO_PERCEPTION_PROMPT}",
                            dur_sec=(
                                float(out["duration"])
                                if isinstance(out.get("duration"), (int, float))
                                else None
                            ),
                            prefer_lite=True,
                            node=node,
                            user_id=requester_user_id,
                            load_media_cb=(
                                None
                                if v_media_nv is not None
                                else lambda: load_node_media(
                                    node,
                                    storage,
                                    target_url=url,
                                    max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                                    db=db,
                                    requester_user_id=requester_user_id,
                                    preauthorized_keys=preauthorized_keys,
                                    allow_temp_file=True,
                                )
                            ),
                        ),
                        (
                            run_sauc_timestamped_asr_for_media(
                                models,
                                v_media_nv,
                                timeout_sec=12.0,
                                node=node,
                                user_id=requester_user_id,
                            )
                            if want_sauc_nv
                            else _noop_sauc_nv()
                        ),
                    )
                    if ark_qa_ans:
                        return (
                            _append_sauc_asr_to_caption(
                                f"针对「{clean_question[:80]}」的视频审阅：{ark_qa_ans}",
                                sauc_asr_nv,
                            ),
                            None,
                            False,
                            (0, 0),
                        )
                else:
                    sauc_asr_nv = (
                        await run_sauc_timestamped_asr_for_media(
                            models,
                            v_media_nv,
                            timeout_sec=12.0,
                            node=node,
                            user_id=requester_user_id,
                        )
                        if want_sauc_nv
                        else ""
                    )

                kf_sheet = await build_video_keyframes_sheet(
                    url,
                    num_frames=5,
                    storage=storage,
                    node=node,
                    db=db,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=preauthorized_keys,
                )
                kf_uris: list[str] = []
                if kf_sheet:
                    nb, nm, _, _ = await asyncio.to_thread(
                        _normalize_image_for_deepseek_vision, kf_sheet, "image/png"
                    )
                    kf_uris.append(
                        await LoadedMedia(
                            mime_type=nm, url=url, size=len(nb), data=nb
                        ).to_data_uri_async()
                    )
                vlm_ans = await answer_visual_question_with_vlm(
                    question=clean_question,
                    models=models,
                    image_urls=kf_uris,
                    video_urls=[url] if (is_external_public and not kf_uris) else (),
                    character_cards=character_cards,
                    explicit_character_ids=explicit_character_ids,
                    storage=storage,
                    node=node,
                    db=db,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=preauthorized_keys,
                )
                if vlm_ans or sauc_asr_nv:
                    base_nv = (
                        f"针对「{clean_question[:80]}」的视频审阅：{vlm_ans}"
                        if vlm_ans
                        else None
                    )
                    return (
                        _append_sauc_asr_to_caption(base_nv, sauc_asr_nv),
                        None,
                        False,
                        (0, 0),
                    )
            finally:
                if v_media_nv is not None:
                    v_media_nv.cleanup()

        if cached_caption:
            return cached_caption, None, False, (0, 0)

        # Fast path for non-vision models (e.g. `deepseek-v4-pro`) on initial TTFT (`not bypass_cache`):
        # extract 3-frame FFmpeg Contact Sheet first (~1-2s) instead of blocking 45s on Ark video VLM.
        if models.settings.deepseek_api_key and not agent_supports_vision:
            v_media = await load_node_media(
                node,
                storage,
                target_url=url,
                max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                db=db,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_keys,
                allow_temp_file=True,
            )
            try:
                if (
                    v_media is not None
                    and v_media.mime_type != "image/svg+xml"
                    and (v_media.local_path is not None or v_media.data)
                ):
                    meta_dur_nv = out.get("duration") or cfg_params.get("duration")
                    hint_dur_nv: float | None = None
                    if meta_dur_nv is not None and not isinstance(meta_dur_nv, bool):
                        try:
                            cd = float(meta_dur_nv)
                            if math.isfinite(cd) and cd > 0:
                                hint_dur_nv = cd
                        except (TypeError, ValueError):
                            hint_dur_nv = None
                    sheet_bytes: bytes | None = None
                    try:
                        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                        if v_media.local_path is not None and v_media.local_path.is_file():
                            sheet_bytes = await asyncio.to_thread(
                                _build_video_contact_sheet_sync,
                                v_media.local_path,
                                ffmpeg_exe,
                                duration_sec=hint_dur_nv,
                            )
                        elif v_media.data:
                            raw_vid_bytes = v_media.data

                            def _write_and_extract_sheet() -> bytes | None:
                                with tempfile.TemporaryDirectory(prefix="lumen_vcs_") as td:
                                    vp = Path(td) / "clip.mp4"
                                    vp.write_bytes(raw_vid_bytes)
                                    return _build_video_contact_sheet_sync(
                                        vp, ffmpeg_exe, duration_sec=hint_dur_nv
                                    )

                            sheet_bytes = await asyncio.to_thread(_write_and_extract_sheet)
                    except Exception:
                        sheet_bytes = None

                    if sheet_bytes:
                        norm_b, norm_m, tw, th = await asyncio.to_thread(
                            _normalize_image_for_deepseek_vision, sheet_bytes, "image/png"
                        )
                        if (
                            norm_m in DEEPSEEK_SUPPORTED_IMAGE_MIMES
                            and len(norm_b) <= MAX_DEEPSEEK_VISION_BYTES
                        ):
                            sheet_media = LoadedMedia(
                                mime_type=norm_m,
                                url=url,
                                size=len(norm_b),
                                data=norm_b,
                            )
                            try:
                                flash_llm, flash_id = models.resolve_agent_llm(
                                    "deepseek:deepseek-flash"
                                )
                                res = await _audited_vlm_generate_text(
                                    flash_llm,
                                    TextGenerationRequest(
                                        model_id=flash_id,
                                        prompt=VIDEO_CONTACT_SHEET_PROMPT,
                                        image_urls=[await sheet_media.to_data_uri_async()],
                                        params={"reasoning_effort": "low"},
                                    ),
                                    action="vlm_video_caption",
                                    node=node,
                                    user_id=requester_user_id,
                                )
                                if res.text.strip():
                                    cap_txt = (
                                        f"（视频三帧胶片解析）{res.text.strip()}"
                                        "（如需原生音轨/细粒度动作可调 inspect(detail='video_audio')）"
                                    )
                                    if can_persist_caption:
                                        _save_caption_on_node(node, url, cap_txt)
                                    return cap_txt, None, can_persist_caption, (0, 0)
                            except Exception:
                                pass
            finally:
                if v_media is not None:
                    v_media.cleanup()

        # Contact sheet extraction failed or unavailable: fall back to Ark / DashScope native video stream
        if models.settings.volcengine_ark_api_key or getattr(
            models.settings, "dashscope_api_key", None
        ):
            ark_nonvis_cap = await _run_ark_video_stream_understanding(
                models=models,
                url=url,
                out=out,
                media=None,
                is_external_public=is_external_public,
                prompt=VIDEO_PERCEPTION_PROMPT,
                dur_sec=(
                    float(out["duration"])
                    if isinstance(out.get("duration"), (int, float))
                    else None
                ),
                prefer_lite=False,
                node=node,
                user_id=requester_user_id,
                load_media_cb=lambda: load_node_media(
                    node,
                    storage,
                    target_url=url,
                    max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                    db=db,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=preauthorized_keys,
                    allow_temp_file=True,
                ),
            )
            if ark_nonvis_cap:
                if can_persist_caption:
                    _save_caption_on_node(node, url, ark_nonvis_cap, source="ark_av")
                    out["media_caption"] = ark_nonvis_cap
                    out["media_caption_source"] = "ark_av"
                return ark_nonvis_cap, None, can_persist_caption, (0, 0)

        thumb_url = str(out.get("thumbnail_url") or "").strip()
        if thumb_url and thumb_url != url and (models.settings.deepseek_api_key or agent_supports_vision):
            thumb_media = await load_node_media(
                node,
                storage,
                target_url=thumb_url,
                max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
                db=db,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_keys,
            )
            if thumb_media and thumb_media.data and (
                thumb_media.mime_type in DEEPSEEK_SUPPORTED_IMAGE_MIMES
                or (
                    thumb_media.mime_type.startswith("image/")
                    and thumb_media.mime_type != "image/svg+xml"
                )
            ):
                norm_b, norm_m, tw, th = await asyncio.to_thread(
                    _normalize_image_for_deepseek_vision, thumb_media.data, thumb_media.mime_type
                )
                if (
                    norm_m in DEEPSEEK_SUPPORTED_IMAGE_MIMES
                    and len(norm_b) <= MAX_DEEPSEEK_VISION_BYTES
                ):
                    thumb_media = LoadedMedia(
                        mime_type=norm_m,
                        url=thumb_media.url,
                        size=len(norm_b),
                        data=norm_b,
                        local_path=thumb_media.local_path,
                    )
                    if agent_supports_vision:
                        return (
                            cached_caption or None,
                            BinaryContent(data=norm_b, media_type=norm_m),
                            False,
                            (tw, th),
                        )
                    try:
                        flash_llm, flash_id = models.resolve_agent_llm("deepseek:deepseek-flash")
                        res = await _audited_vlm_generate_text(
                            flash_llm,
                            TextGenerationRequest(
                                model_id=flash_id,
                                prompt=IMAGE_PERCEPTION_PROMPT,
                                image_urls=[await thumb_media.to_data_uri_async()],
                                params={"reasoning_effort": "low"},
                            ),
                            action="vlm_video_caption",
                            node=node,
                            user_id=requester_user_id,
                        )
                        if res.text.strip():
                            cap_txt = f"（视频封面帧解析）{res.text.strip()}"
                            if can_persist_caption:
                                _save_caption_on_node(node, url, cap_txt)
                            return cap_txt, None, can_persist_caption, (0, 0)
                    except Exception:
                        pass
        if cached_caption:
            return cached_caption, None, False, (0, 0)
        if not models.settings.volcengine_ark_api_key and not getattr(
            models.settings, "dashscope_api_key", None
        ):
            return (
                "（未配置火山方舟或百炼多模态 Key，暂无法直接解析该视频画面细节；"
                "请依据标题/提示词或向用户确认，勿凭空猜测画面内容）",
                None,
                False,
                (0, 0),
            )
        return MEDIA_UNREADABLE_NOTICE, None, False, (0, 0)

    # 3. Audio Node
    if node.node_type == "audio":
        purpose = str(out.get("purpose") or cfg_params.get("purpose") or "").strip().lower()
        is_music_or_sfx = purpose in ("music", "sfx", "bgm")
        raw_dur = out.get("duration") if out.get("duration") is not None else cfg_params.get("duration")
        raw_dur_ms = (
            out.get("duration_ms")
            if out.get("duration_ms") is not None
            else cfg_params.get("duration_ms")
        )
        dur_unit = str(out.get("duration_unit") or cfg_params.get("duration_unit") or "").strip().lower()
        dur_sec: float | None = None
        if raw_dur is not None:
            try:
                cand_dur = float(raw_dur)
                if math.isfinite(cand_dur) and cand_dur > 0:
                    if dur_unit in ("ms", "millisecond", "milliseconds"):
                        dur_sec = round(cand_dur / 1000.0, 2)
                    elif cand_dur <= 10_000:
                        # Legitimate audio duration in seconds (up to ~2.7h; never divide >300s clips by 1000)
                        dur_sec = cand_dur
            except (TypeError, ValueError):
                dur_sec = None
        elif raw_dur_ms is not None:
            try:
                cand_ms = float(raw_dur_ms)
                if math.isfinite(cand_ms) and cand_ms > 0:
                    dur_sec = round(cand_ms / 1000.0, 2)
            except (TypeError, ValueError):
                dur_sec = None

        aud_media: LoadedMedia | None = None
        try:
            if dur_sec is None:
                aud_media = await load_node_media(
                    node,
                    storage,
                    target_url=url,
                    max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                    db=db,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=preauthorized_keys,
                    allow_temp_file=True,
                )
                if aud_media is not None and (aud_media.local_path is not None or aud_media.data):
                    try:
                        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                        if aud_media.local_path is not None and aud_media.local_path.is_file():
                            dur_sec = await asyncio.to_thread(
                                probe_audio_duration_sync, aud_media.local_path, ffmpeg_exe
                            )
                        elif aud_media.data:
                            raw_aud_b = aud_media.data

                            def _probe_aud_bytes() -> float | None:
                                with tempfile.TemporaryDirectory(prefix="lumen_aud_") as td:
                                    ap = Path(td) / "clip.audio"
                                    ap.write_bytes(raw_aud_b)
                                    return probe_audio_duration_sync(ap, ffmpeg_exe)

                            dur_sec = await asyncio.to_thread(_probe_aud_bytes)
                    except Exception:
                        dur_sec = None
                if dur_sec is None and raw_dur is not None:
                    try:
                        ms_val = float(raw_dur)
                        if math.isfinite(ms_val) and ms_val > 10_000:
                            dur_sec = round(ms_val / 1000.0, 2)
                    except (TypeError, ValueError):
                        pass

            meta_bits: list[str] = []
            if purpose:
                meta_bits.append(f"用途:{purpose}")
            if dur_sec is not None and dur_sec > 0:
                meta_bits.append(f"真实时长:{dur_sec:.2f}s")

            spoken_text = str(out.get("transcript") or out.get("text") or "").strip()
            if cached_caption and not bypass_cache:
                parts_c = [*meta_bits]
                if not is_music_or_sfx and spoken_text and spoken_text[:40] not in cached_caption:
                    parts_c.append(f"台词:{spoken_text[:300]}")
                parts_c.append(cached_caption)
                return " | ".join(parts_c), None, False, (0, 0)

            # For pure TTS `voice` nodes that already carry explicit spoken transcript (and no custom question),
            # include real duration + transcript without wasting acoustic VLM calls; NEVER short-circuit music/sfx!
            if (
                not is_music_or_sfx
                and spoken_text
                and not bypass_cache
                and not _is_generic_upload_summary(node)
            ):
                return (
                    " | ".join([*meta_bits, f"音频台词/文本：{spoken_text[:500]}"]),
                    None,
                    False,
                    (0, 0),
                )

            want_sauc_aud = bool(
                include_sauc_asr
                and bypass_cache
                and not is_music_or_sfx
                and _has_volcengine_speech_creds(models.settings)
            )
            if want_sauc_aud and aud_media is None:
                aud_media = await load_node_media(
                    node,
                    storage,
                    target_url=url,
                    max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                    db=db,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=preauthorized_keys,
                    allow_temp_file=True,
                )

            async def _run_ark_aud_understand() -> str:
                has_ark_aud = bool(models.settings.volcengine_ark_api_key)
                has_ds_aud = bool(getattr(models.settings, "dashscope_api_key", None))
                if not has_ark_aud and not has_ds_aud:
                    return ""
                if dur_sec is not None and dur_sec > ARK_AUDIO_MAX_DURATION_SEC:
                    logger.warning(
                        "Audio node %s duration %.1fs exceeds 120-minute cap; skipping audio perception",
                        node.id,
                        dur_sec,
                    )
                    return ""
                nonlocal aud_media
                aud_prompt = (
                    f"听觉核查问题：{clean_question}\n{AUDIO_PERCEPTION_PROMPT}"
                    if bypass_cache
                    else AUDIO_PERCEPTION_PROMPT
                )
                if has_ark_aud:
                    try:
                        aud_llm, aud_id = models.resolve_llm(
                            models.default_spec("audio_understanding")
                        )
                        audio_urls: list[str] = []
                        file_ids: list[dict[str, str]] = []
                        known_aud_size = int(
                            (aud_media.size if aud_media is not None and aud_media.size else 0)
                            or out.get("size_bytes")
                            or 0
                        )
                        url_aud_ext = Path(url.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
                        raw_aud_mime = (
                            (aud_media.mime_type if aud_media is not None else "")
                            or str(out.get("mime_type") or "")
                        ).split(";", 1)[0].strip().lower()
                        if raw_aud_mime == "audio/mp4" or url_aud_ext == ".m4a":
                            raw_aud_mime = "audio/x-m4a"
                        is_aud_fmt_supported = (
                            raw_aud_mime in _ARK_AUDIO_SUPPORTED_MIMES
                            or url_aud_ext in _ARK_AUDIO_SUPPORTED_EXTS
                        )

                        if (
                            is_external_public
                            and is_aud_fmt_supported
                            and (
                                known_aud_size <= 0
                                or known_aud_size <= ARK_AUDIO_PUBLIC_URL_MAX_BYTES
                            )
                        ):
                            audio_urls = [url]
                        else:
                            if aud_media is None:
                                aud_media = await load_node_media(
                                    node,
                                    storage,
                                    target_url=url,
                                    max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                                    db=db,
                                    requester_user_id=requester_user_id,
                                    preauthorized_keys=preauthorized_keys,
                                    allow_temp_file=True,
                                )
                            if aud_media is not None and (
                                aud_media.local_path is not None or aud_media.data
                            ):
                                eff_amime = (
                                    (aud_media.mime_type or "").split(";", 1)[0].strip().lower()
                                )
                                src_aext = (
                                    aud_media.local_path.suffix.lower()
                                    if aud_media.local_path is not None
                                    else url_aud_ext
                                )
                                if eff_amime == "audio/mp4" or src_aext == ".m4a":
                                    eff_amime = "audio/x-m4a"
                                eff_supported = (
                                    eff_amime in _ARK_AUDIO_SUPPORTED_MIMES
                                    or src_aext in _ARK_AUDIO_SUPPORTED_EXTS
                                )
                                with tempfile.TemporaryDirectory(prefix="lumen_ark_audp_") as atd:
                                    atd_p = Path(atd)
                                    ap_src = (
                                        aud_media.local_path
                                        if (
                                            aud_media.local_path is not None
                                            and aud_media.local_path.is_file()
                                        )
                                        else None
                                    )
                                    if not eff_supported:
                                        if ap_src is None and aud_media.data:
                                            ap_src = atd_p / f"src{src_aext or '.ogg'}"
                                            await asyncio.to_thread(
                                                ap_src.write_bytes, aud_media.data
                                            )
                                        if ap_src is not None:
                                            mp3_p = await asyncio.to_thread(
                                                _transcode_audio_for_ark_sync, ap_src, atd_p
                                            )
                                            if mp3_p.stat().st_size <= ARK_AUDIO_BASE64_MAX_BYTES:
                                                mp3_b = await asyncio.to_thread(mp3_p.read_bytes)
                                                audio_urls = [
                                                    "data:audio/mpeg;base64,"
                                                    + await _b64encode_async(mp3_b)
                                                ]
                                            elif hasattr(aud_llm, "upload_media_file"):
                                                fid = await asyncio.wait_for(
                                                    aud_llm.upload_media_file(mp3_p),  # type: ignore[attr-defined]
                                                    timeout=ARK_MULTIMODAL_TIMEOUT_SEC,
                                                )
                                                file_ids = [
                                                    {"type": "input_audio", "file_id": fid}
                                                ]
                                    elif (
                                        aud_media.data
                                        and len(aud_media.data) <= ARK_AUDIO_BASE64_MAX_BYTES
                                        and eff_amime.startswith("audio/")
                                    ):
                                        audio_urls = [
                                            f"data:{eff_amime};base64,"
                                            + await _b64encode_async(aud_media.data)
                                        ]
                                    else:
                                        if ap_src is None and aud_media.data:
                                            ap_src = atd_p / f"upload{src_aext or '.wav'}"
                                            await asyncio.to_thread(
                                                ap_src.write_bytes, aud_media.data
                                            )
                                        if ap_src is not None and hasattr(
                                            aud_llm, "upload_media_file"
                                        ):
                                            fid = await asyncio.wait_for(
                                                aud_llm.upload_media_file(ap_src),  # type: ignore[attr-defined]
                                                timeout=ARK_MULTIMODAL_TIMEOUT_SEC,
                                            )
                                            file_ids = [{"type": "input_audio", "file_id": fid}]

                        if audio_urls or file_ids:
                            res = await _audited_vlm_generate_text(
                                aud_llm,
                                TextGenerationRequest(
                                    model_id=aud_id,
                                    prompt=aud_prompt,
                                    audio_urls=audio_urls,
                                    file_ids=file_ids,
                                    thinking_enabled=False,
                                ),
                                action="vlm_audio_understand",
                                node=node,
                                user_id=requester_user_id,
                                timeout_sec=ARK_MULTIMODAL_TIMEOUT_SEC,
                            )
                            ark_txt = res.text.strip()
                            if ark_txt:
                                return ark_txt
                    except TimeoutError:
                        logger.warning(
                            "Volcengine Ark audio perception timed out after %.1fs for node %s",
                            ARK_MULTIMODAL_TIMEOUT_SEC,
                            node.id,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Volcengine Ark audio perception failed for node %s: %s",
                            node.id,
                            exc,
                        )

                if has_ds_aud:
                    try:
                        omni_llm, omni_id = models.resolve_llm("dashscope:qwen3.8-omni-flash")
                        ds_audio_urls: list[str] = []
                        url_aud_ext = Path(url.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
                        known_aud_size = int(
                            (aud_media.size if aud_media is not None and aud_media.size else 0)
                            or out.get("size_bytes")
                            or 0
                        )
                        if (
                            is_external_public
                            and url_aud_ext in (".mp3", ".wav")
                            and (
                                known_aud_size <= 0
                                or known_aud_size <= ARK_AUDIO_PUBLIC_URL_MAX_BYTES
                            )
                        ):
                            ds_audio_urls = [url]
                        else:
                            if aud_media is None:
                                aud_media = await load_node_media(
                                    node,
                                    storage,
                                    target_url=url,
                                    max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                                    db=db,
                                    requester_user_id=requester_user_id,
                                    preauthorized_keys=preauthorized_keys,
                                    allow_temp_file=True,
                                )
                            if aud_media is not None and (
                                aud_media.local_path is not None or aud_media.data
                            ):
                                eff_amime = (
                                    (aud_media.mime_type or "").split(";", 1)[0].strip().lower()
                                )
                                src_aext = (
                                    aud_media.local_path.suffix.lower()
                                    if aud_media.local_path is not None
                                    else url_aud_ext
                                )
                                is_mp3_ds = (
                                    src_aext == ".mp3"
                                    or "mpeg" in eff_amime
                                    or "mp3" in eff_amime
                                )
                                is_wav_ds = src_aext == ".wav" or "wav" in eff_amime
                                ds_raw_cap = (
                                    DASHSCOPE_INLINE_WAV_RAW_MAX_BYTES
                                    if is_wav_ds
                                    else DASHSCOPE_INLINE_RAW_MAX_BYTES
                                )
                                if (
                                    (is_mp3_ds or is_wav_ds)
                                    and aud_media.data
                                    and len(aud_media.data) <= ds_raw_cap
                                ):
                                    mime_hdr = "audio/mpeg" if is_mp3_ds else "audio/wav"
                                    ds_audio_urls = [
                                        f"data:{mime_hdr};base64,"
                                        + await _b64encode_async(aud_media.data)
                                    ]
                                else:
                                    with tempfile.TemporaryDirectory(
                                        prefix="lumen_ds_audp_"
                                    ) as dtd:
                                        dtd_p = Path(dtd)
                                        ap_src = (
                                            aud_media.local_path
                                            if (
                                                aud_media.local_path is not None
                                                and aud_media.local_path.is_file()
                                            )
                                            else None
                                        )
                                        if ap_src is None and aud_media.data:
                                            ap_src = dtd_p / f"src{src_aext or '.audio'}"
                                            await asyncio.to_thread(
                                                ap_src.write_bytes, aud_media.data
                                            )
                                        if ap_src is not None:
                                            mp3_p = await asyncio.to_thread(
                                                _transcode_audio_for_ark_sync, ap_src, dtd_p
                                            )
                                            if mp3_p.stat().st_size > DASHSCOPE_INLINE_RAW_MAX_BYTES:
                                                mp3_p = await asyncio.to_thread(
                                                    _transcode_audio_for_dashscope_lowbitrate_sync,
                                                    ap_src,
                                                    dtd_p,
                                                )
                                            if mp3_p.stat().st_size <= DASHSCOPE_INLINE_RAW_MAX_BYTES:
                                                mp3_b = await asyncio.to_thread(mp3_p.read_bytes)
                                                ds_audio_urls = [
                                                    "data:audio/mpeg;base64,"
                                                    + await _b64encode_async(mp3_b)
                                                ]
                        if ds_audio_urls:
                            res_ds = await _audited_vlm_generate_text(
                                omni_llm,
                                TextGenerationRequest(
                                    model_id=omni_id,
                                    prompt=aud_prompt,
                                    audio_urls=ds_audio_urls,
                                    thinking_enabled=False,
                                ),
                                action="vlm_audio_understand",
                                node=node,
                                user_id=requester_user_id,
                                timeout_sec=ARK_MULTIMODAL_TIMEOUT_SEC,
                            )
                            return (res_ds.text or "").strip()
                    except Exception as exc:
                        logger.warning(
                            "DashScope Qwen Omni audio perception failed for node %s: %s",
                            node.id,
                            exc,
                        )
                return ""

            if want_sauc_aud:
                ac_txt, sauc_asr_aud = await asyncio.gather(
                    _run_ark_aud_understand(),
                    run_sauc_timestamped_asr_for_media(
                        models,
                        aud_media,
                        timeout_sec=12.0,
                        node=node,
                        user_id=requester_user_id,
                    ),
                )
            else:
                ac_txt = await _run_ark_aud_understand()
                sauc_asr_aud = ""

            if ac_txt:
                if can_persist_caption:
                    _save_caption_on_node(node, url, ac_txt)
                out_parts = [*meta_bits]
                if not is_music_or_sfx and spoken_text and spoken_text[:40] not in ac_txt:
                    out_parts.append(f"台词:{spoken_text[:300]}")
                out_parts.append(ac_txt)
                return (
                    _append_sauc_asr_to_caption(" | ".join(out_parts), sauc_asr_aud),
                    None,
                    can_persist_caption,
                    (0, 0),
                )

            if not is_music_or_sfx and spoken_text:
                return (
                    _append_sauc_asr_to_caption(
                        " | ".join([*meta_bits, f"音频台词/文本：{spoken_text[:500]}"]),
                        sauc_asr_aud,
                    ),
                    None,
                    False,
                    (0, 0),
                )
            if is_music_or_sfx and spoken_text:
                meta_bits.append(f"生成描述:{spoken_text[:200]}")

            if sauc_asr_aud:
                base_aud_sauc = " | ".join(meta_bits) if meta_bits else None
                return (
                    _append_sauc_asr_to_caption(base_aud_sauc, sauc_asr_aud),
                    None,
                    False,
                    (0, 0),
                )

            if not models.settings.volcengine_ark_api_key and not getattr(
                models.settings, "dashscope_api_key", None
            ):
                fallback_notice = (
                    "（未配置火山方舟或百炼多模态 Key，暂无法直接听写该音频文件；"
                    "请依据标题或向用户确认，勿凭空猜测音频内容）"
                )
                return (
                    " | ".join([*meta_bits, fallback_notice]) if meta_bits else fallback_notice,
                    None,
                    False,
                    (0, 0),
                )
            return (" | ".join(meta_bits) if meta_bits else None), None, False, (0, 0)
        finally:
            if aud_media is not None:
                aud_media.cleanup()

    return None, None, False, (0, 0)


VIDEO_CONTACT_SHEET_PROMPT = (
    "这是一张按从左到右顺序拼接的视频「首帧(#1 start) / 中帧(#2 mid) / 尾帧(#3 end)」三格胶片预览图。"
    "请客观、精炼地解析这段视频供导演 Agent 审片与后续编排使用，包含：\n"
    "1. 核心画面主体与场景细节；\n"
    "2. 从首帧到尾帧的主体动作演进；\n"
    "3. 镜头运镜趋势（推进/拉远/平移/固定等）与光影色调；\n"
    "4. 是否存在画面崩坏、穿模或主体突变等视觉瑕疵。\n"
    "请控制在 280 字以内，直接输出描述正文。"
)

VIDEO_KEYFRAMES_PROMPT = (
    "这是一张带精确时间戳的关键帧分格胶片表（按时间顺序排列）。"
    "请作为导演审片助手逐帧核查并总结：\n"
    "1. 各时间点的核心动作变化、表情姿态与镜头运动；\n"
    "2. 角色五官/服饰前后一致性，以及是否存在崩坏、多余肢体、穿模、闪烁或静止卡帧；\n"
    "3. 适合裁剪保留的精华起止秒数（如有尾帧崩坏或静止拖尾请明确指出时间戳）。\n"
    "请控制在 320 字以内，直接输出描述正文。"
)

_VIDEO_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_STREAM_RE = re.compile(r"Stream\s+#\d+:\d+.*?\bVideo:\s*([A-Za-z0-9_]+)(.*)")
_AUDIO_STREAM_RE = re.compile(r"Stream\s+#\d+:\d+.*?\bAudio:\s*([A-Za-z0-9_]+)")
_VIDEO_RES_RE = re.compile(r"\b(\d{2,5})x(\d{2,5})\b")
_VIDEO_FPS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*fps\b")


def probe_media_timeline_sync(
    media_path: Path, ffmpeg_exe: str | None = None
) -> dict[str, Any]:
    """Probe exact FFmpeg duration, video resolution/fps, and audio stream presence."""
    info: dict[str, Any] = {
        "duration_sec": None,
        "has_video": False,
        "has_audio": False,
        "video_codec": "",
        "video_resolution": "",
        "fps": None,
        "audio_codec": "",
    }
    if not media_path.is_file():
        return info
    try:
        exe = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
        probe = subprocess.run(
            [exe, "-hide_banner", "-i", str(media_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except Exception:
        return info

    stderr = probe.stderr or ""
    m_dur = _VIDEO_DURATION_RE.search(stderr)
    if m_dur:
        info["duration_sec"] = round(
            int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3)),
            3,
        )
    m_vid = _VIDEO_STREAM_RE.search(stderr)
    if m_vid:
        info["has_video"] = True
        info["video_codec"] = m_vid.group(1)
        rest = m_vid.group(2) or ""
        m_res = _VIDEO_RES_RE.search(rest)
        if m_res:
            info["video_resolution"] = f"{m_res.group(1)}x{m_res.group(2)}"
        m_fps = _VIDEO_FPS_RE.search(rest)
        if m_fps:
            try:
                info["fps"] = float(m_fps.group(1))
            except ValueError:
                pass
    m_aud = _AUDIO_STREAM_RE.search(stderr)
    if m_aud:
        info["has_audio"] = True
        info["audio_codec"] = m_aud.group(1)
    return info


def probe_audio_duration_sync(
    audio_path: Path, ffmpeg_exe: str | None = None
) -> float | None:
    """Probe real audio duration in seconds via FFmpeg."""
    res = probe_media_timeline_sync(audio_path, ffmpeg_exe)
    dur = res.get("duration_sec")
    return float(dur) if isinstance(dur, (int, float)) and dur > 0 else None


async def probe_node_media_timeline(
    node: CanvasNode,
    storage: StorageProvider,
    *,
    target_url: str | None = None,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Load node media and probe exact FFmpeg duration & audio/video stream metadata."""
    media = await load_node_media(
        node,
        storage,
        target_url=target_url,
        max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
        db=db,
        requester_user_id=requester_user_id,
        preauthorized_keys=preauthorized_keys,
        allow_temp_file=True,
    )
    if media is None or (media.local_path is None and not media.data):
        if media is not None:
            media.cleanup()
        return {
            "duration_sec": None,
            "has_video": False,
            "has_audio": False,
            "video_codec": "",
            "video_resolution": "",
            "fps": None,
            "audio_codec": "",
        }
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        if media.local_path is not None and media.local_path.is_file():
            return await asyncio.to_thread(probe_media_timeline_sync, media.local_path, ffmpeg_exe)
        if media.data:
            raw_b = media.data

            def _probe_tmp() -> dict[str, Any]:
                with tempfile.TemporaryDirectory(prefix="lumen_probe_") as td:
                    p = Path(td) / "media.bin"
                    p.write_bytes(raw_b)
                    return probe_media_timeline_sync(p, ffmpeg_exe)

            return await asyncio.to_thread(_probe_tmp)
    except Exception:
        pass
    finally:
        media.cleanup()
    return {
        "duration_sec": None,
        "has_video": False,
        "has_audio": False,
        "video_codec": "",
        "video_resolution": "",
        "fps": None,
        "audio_codec": "",
    }


def _extract_single_png_frame_sync(
    ffmpeg_exe: str, video_path: Path, timestamp_sec: float
) -> bytes | None:
    res = subprocess.run(
        [
            ffmpeg_exe,
            "-hide_banner",
            "-ss",
            f"{max(0.0, timestamp_sec):.2f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            "scale=480:-2",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ],
        capture_output=True,
        timeout=20,
    )
    if res.returncode == 0 and res.stdout and res.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
        return res.stdout
    return None


def _stitch_labeled_frames_sheet(
    decoded_frames: list[tuple[str, Image.Image]],
    *,
    max_cols: int = 3,
) -> bytes | None:
    if not decoded_frames:
        return None
    gap = 4
    pad = 4
    cols = max(1, min(max_cols, len(decoded_frames)))
    rows = (len(decoded_frames) + cols - 1) // cols
    cell_w = max(im.width for _, im in decoded_frames)
    cell_h = max(im.height for _, im in decoded_frames)
    total_w = cols * cell_w + gap * (cols - 1) + pad * 2
    total_h = rows * cell_h + gap * (rows - 1) + pad * 2

    sheet = Image.new("RGB", (total_w, total_h), (20, 20, 22))  # #141416
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    for idx, (label, frame_img) in enumerate(decoded_frames):
        r_idx, c_idx = divmod(idx, cols)
        x_left = pad + c_idx * (cell_w + gap) + (cell_w - frame_img.width) // 2
        y_top = pad + r_idx * (cell_h + gap) + (cell_h - frame_img.height) // 2
        sheet.paste(frame_img, (x_left, y_top))
        badge_w = max(52, len(label) * 6 + 10)
        bx0, by0 = x_left + 6, y_top + 6
        draw.rectangle([bx0, by0, bx0 + badge_w, by0 + 16], fill=(20, 20, 22))
        draw.text((bx0 + 5, by0 + 3), label, fill=(244, 244, 246), font=font)

    out_buf = io.BytesIO()
    sheet.save(out_buf, format="PNG")
    return out_buf.getvalue()


def _extract_labeled_frame_with_fallback_sync(
    ffmpeg_exe: str,
    video_path: Path,
    label: str,
    ts: float,
    dur: float,
    *,
    is_end_label: bool = False,
) -> tuple[str, Image.Image] | None:
    try:
        png_bytes = _extract_single_png_frame_sync(ffmpeg_exe, video_path, ts)
        if png_bytes is None and dur > 0 and is_end_label:
            png_bytes = _extract_single_png_frame_sync(ffmpeg_exe, video_path, dur * 0.85)
        if png_bytes is None and dur > 0 and ts > dur * 0.80:
            png_bytes = _extract_single_png_frame_sync(ffmpeg_exe, video_path, dur * 0.82)
        if png_bytes is None and dur > 0 and ts > 0:
            png_bytes = _extract_single_png_frame_sync(ffmpeg_exe, video_path, dur * 0.70)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning(
            "FFmpeg frame extraction aborted for %s (%s at %.2fs): %s",
            video_path.name,
            label,
            ts,
            exc,
        )
        return None
    if not png_bytes:
        return None
    try:
        with Image.open(io.BytesIO(png_bytes)) as im:
            return (label, im.convert("RGB"))
    except Exception:
        return None


def _build_video_contact_sheet_sync(
    video_path: Path,
    ffmpeg_exe: str,
    *,
    duration_sec: float | None = None,
) -> bytes | None:
    """Extract 1~3 representative frames (`start / mid / end`) via concurrent input-side `-ss` seeks."""
    if not video_path.is_file():
        return None
    if duration_sec is not None and math.isfinite(duration_sec) and duration_sec > 0:
        dur = float(duration_sec)
    else:
        tl = probe_media_timeline_sync(video_path, ffmpeg_exe)
        dur = float(tl.get("duration_sec") or 0.0)

    t0 = min(0.15, dur * 0.08) if dur > 0 else 0.0
    t1 = dur * 0.50 if dur > 0.6 else None
    t2 = max(0.0, dur - min(0.25, dur * 0.08)) if dur > 1.2 else None

    raw_candidates: list[tuple[str, float]] = [("#1 start", t0)]
    if t1 is not None:
        raw_candidates.append(("#2 mid", t1))
    if t2 is not None:
        raw_candidates.append(("#3 end", t2))

    deduped_specs: list[tuple[str, float]] = []
    for label, ts in raw_candidates:
        if all(abs(ts - prev_ts) >= 0.12 for _, prev_ts in deduped_specs):
            deduped_specs.append((label, ts))

    decoded_frames: list[tuple[str, Image.Image]] = []
    if len(deduped_specs) <= 1:
        for label, ts in deduped_specs:
            item = _extract_labeled_frame_with_fallback_sync(
                ffmpeg_exe, video_path, label, ts, dur, is_end_label=(label == "#3 end")
            )
            if item is not None:
                decoded_frames.append(item)
    else:
        with ThreadPoolExecutor(max_workers=min(3, len(deduped_specs))) as pool:
            futs = [
                pool.submit(
                    _extract_labeled_frame_with_fallback_sync,
                    ffmpeg_exe,
                    video_path,
                    label,
                    ts,
                    dur,
                    is_end_label=(label == "#3 end"),
                )
                for label, ts in deduped_specs
            ]
            for fut in futs:
                try:
                    item = fut.result()
                except Exception:
                    item = None
                if item is not None:
                    decoded_frames.append(item)

    return _stitch_labeled_frames_sheet(decoded_frames, max_cols=3)


def _build_video_keyframes_sheet_sync(
    video_path: Path,
    ffmpeg_exe: str,
    num_frames: int = 5,
    *,
    duration_sec: float | None = None,
) -> bytes | None:
    """Extract `num_frames` (4~6) timestamped frames via concurrent input-side `-ss` seeks."""
    if not video_path.is_file():
        return None
    n_clamped = max(2, min(8, int(num_frames or 5)))
    if duration_sec is not None and math.isfinite(duration_sec) and duration_sec > 0:
        dur = float(duration_sec)
    else:
        tl = probe_media_timeline_sync(video_path, ffmpeg_exe)
        dur = float(tl.get("duration_sec") or 0.0)

    specs: list[tuple[int, float]] = []
    if dur <= 0.4 or n_clamped == 1:
        specs = [(1, 0.0)]
    else:
        start_t = min(0.15, dur * 0.05)
        end_t = max(start_t, dur - min(0.22, dur * 0.06))
        step = (end_t - start_t) / max(1, n_clamped - 1)
        for i in range(n_clamped):
            ts = round(start_t + step * i, 2)
            if all(abs(ts - prev_t) >= 0.10 for _, prev_t in specs):
                specs.append((len(specs) + 1, ts))

    decoded: list[tuple[str, Image.Image]] = []
    if len(specs) <= 1:
        for idx_f, ts in specs:
            item = _extract_labeled_frame_with_fallback_sync(
                ffmpeg_exe, video_path, f"#{idx_f} {ts:.1f}s", ts, dur
            )
            if item is not None:
                decoded.append(item)
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(specs))) as pool:
            futs = [
                pool.submit(
                    _extract_labeled_frame_with_fallback_sync,
                    ffmpeg_exe,
                    video_path,
                    f"#{idx_f} {ts:.1f}s",
                    ts,
                    dur,
                )
                for idx_f, ts in specs
            ]
            for fut in futs:
                try:
                    item = fut.result()
                except Exception:
                    item = None
                if item is not None:
                    decoded.append(item)

    return _stitch_labeled_frames_sheet(decoded, max_cols=3)


async def build_video_keyframes_sheet(
    video_url: str | Path,
    num_frames: int = 5,
    *,
    storage: StorageProvider | None = None,
    node: CanvasNode | None = None,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
    duration_sec: float | None = None,
) -> bytes | None:
    """Reusable async helper extracting a 4~6 frame timestamped contact sheet PNG from `video_url`."""
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None

    if isinstance(video_url, Path):
        if video_url.is_file():
            return await asyncio.to_thread(
                _build_video_keyframes_sheet_sync,
                video_url,
                ffmpeg_exe,
                num_frames,
                duration_sec=duration_sec,
            )
        return None

    clean_u = str(video_url or "").strip()
    if not clean_u:
        return None

    if not clean_u.startswith(("http://", "https://", "data:", "/static/")):
        cand_p = Path(clean_u)
        if cand_p.is_file() and storage is None and node is None:
            return await asyncio.to_thread(
                _build_video_keyframes_sheet_sync,
                cand_p,
                ffmpeg_exe,
                num_frames,
                duration_sec=duration_sec,
            )

    v_media = await _load_Standalone_url_media(
        clean_u,
        storage,
        node=node,
        max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
        db=db,
        requester_user_id=requester_user_id,
        preauthorized_keys=preauthorized_keys,
        allow_temp_file=True,
    )
    if v_media is None:
        return None
    try:
        if v_media.mime_type == "image/svg+xml":
            return None
        if v_media.local_path is not None and v_media.local_path.is_file():
            return await asyncio.to_thread(
                _build_video_keyframes_sheet_sync,
                v_media.local_path,
                ffmpeg_exe,
                num_frames,
                duration_sec=duration_sec,
            )
        if v_media.data:
            raw_b = v_media.data

            def _write_and_build() -> bytes | None:
                with tempfile.TemporaryDirectory(prefix="lumen_kfs_") as td:
                    vp = Path(td) / "clip.mp4"
                    vp.write_bytes(raw_b)
                    return _build_video_keyframes_sheet_sync(
                        vp, ffmpeg_exe, num_frames, duration_sec=duration_sec
                    )

            return await asyncio.to_thread(_write_and_build)
        return None
    finally:
        v_media.cleanup()


_REVIEW_FALLBACK_KEYWORDS: tuple[str, ...] = (
    "/review",
    "审阅",
    "审片",
    "检查画布",
    "看看当前画布",
    "看看画布",
    "整体检查",
    "全局检查",
    "review",
    "critique",
    "巡检",
    "验收画布",
    "复盘画布",
)
_CJK_NUMERALS = frozenset("一二三四五六七八九十百零")


def _find_title_mention_spans(
    prompt_text: str,
    title: str,
    *,
    claimed_mask: list[bool],
    allow_prose: bool,
) -> list[tuple[int, int]]:
    """Find non-overlapping case-insensitive `@Title` / `[Title]` (or prose) spans with right-boundary check."""
    if not prompt_text or not title:
        return []
    low_prompt = prompt_text.lower()
    low_title = title.lower()
    hits: list[tuple[int, int]] = []
    last_ch = low_title[-1]
    ends_alnum = last_ch.isascii() and (last_ch.isalnum() or last_ch == "_")
    ends_cjk_num = last_ch in _CJK_NUMERALS

    def _right_boundary_ok(end_pos: int) -> bool:
        if end_pos >= len(low_prompt):
            return True
        nxt = low_prompt[end_pos]
        if nxt.isascii() and (nxt.isalnum() or nxt == "_"):
            return False
        if ends_alnum and nxt in _CJK_NUMERALS:
            return False
        if ends_cjk_num and nxt in _CJK_NUMERALS:
            return False
        return True

    # 1. Bracketed `[Title]` (exact right bracket boundary)
    br_pat = f"[{low_title}]"
    idx = low_prompt.find(br_pat)
    while idx >= 0:
        end_i = idx + len(br_pat)
        if not any(claimed_mask[idx:end_i]):
            hits.append((idx, end_i))
        idx = low_prompt.find(br_pat, idx + 1)

    # 2. `@Title` mention with right-boundary check (so `@分镜10` never false-matches `@分镜1`)
    at_pat = f"@{low_title}"
    idx = low_prompt.find(at_pat)
    while idx >= 0:
        end_i = idx + len(at_pat)
        if _right_boundary_ok(end_i) and not any(claimed_mask[idx:end_i]):
            hits.append((idx, end_i))
        idx = low_prompt.find(at_pat, idx + 1)

    # 3. Prose mention (`len >= 3` and non-generic) with right & left alnum boundary check
    if allow_prose:
        idx = low_prompt.find(low_title)
        while idx >= 0:
            end_i = idx + len(low_title)
            left_ok = True
            if idx > 0 and low_title[0].isascii() and (low_title[0].isalnum() or low_title[0] == "_"):
                prev = low_prompt[idx - 1]
                if prev.isascii() and (prev.isalnum() or prev == "_"):
                    left_ok = False
            if left_ok and _right_boundary_ok(end_i) and not any(claimed_mask[idx:end_i]):
                hits.append((idx, end_i))
            idx = low_prompt.find(low_title, idx + 1)

    return hits


def _node_in_viewport(nd: CanvasNode, vp: dict[str, float] | None) -> bool:
    if not vp:
        return False
    vx1 = float(vp.get("x", -1e9))
    vy1 = float(vp.get("y", -1e9))
    vx2 = vx1 + float(vp.get("w", 1400))
    vy2 = vy1 + float(vp.get("h", 900))
    nx1, ny1 = float(nd.position_x), float(nd.position_y)
    nx2 = nx1 + float(nd.width or 272)
    ny2 = ny1 + float(nd.height or 255)
    return bool(nx2 >= vx1 and nx1 <= vx2 and ny2 >= vy1 and ny1 <= vy2)


def _node_sort_ts(nd: CanvasNode) -> float:
    dt = getattr(nd, "updated_at", None) or getattr(nd, "created_at", None)
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC).timestamp()
        return dt.astimezone(UTC).timestamp()
    return 0.0


def select_referenced_media_nodes(
    *,
    all_nodes: list[CanvasNode],
    selected_node_ids: list[str],
    prompt_text: str = "",
    viewport_rect: dict[str, float] | None = None,
    spatial_annotations: Sequence[dict[str, Any]] | None = None,
    deps: Any = None,
) -> list[CanvasNode]:
    """Identify media nodes referenced via selection, longest-first `@title` mention, `/review` fallback, or upload."""
    eff_vp = viewport_rect if viewport_rect is not None else getattr(deps, "viewport_rect", None)
    eff_anns = (
        spatial_annotations
        if spatial_annotations is not None
        else getattr(deps, "spatial_annotations", None)
    )
    alias_reg = getattr(deps, "aliases", None)
    sel_set = {str(sid).strip() for sid in selected_node_ids if str(sid or "").strip()}
    for ann in list(eff_anns or []):
        if not isinstance(ann, dict):
            continue
        raw_ann_ids: list[str] = []
        for k in ("source_node_id", "target_node_id", "node_id"):
            v = str(ann.get(k) or "").strip()
            if v:
                raw_ann_ids.append(v)
        raw_tids = ann.get("target_node_ids")
        if isinstance(raw_tids, (list, tuple, set)):
            for tid in raw_tids:
                v = str(tid or "").strip()
                if v:
                    raw_ann_ids.append(v)
        for raw_id in raw_ann_ids:
            resolved_id = (
                (alias_reg.resolve(raw_id) or raw_id)
                if (alias_reg is not None and hasattr(alias_reg, "resolve"))
                else raw_id
            )
            sel_set.add(resolved_id)

    # Filter media nodes with `output.url` FIRST and group same-title media nodes together so
    # text/group/ungenerated nodes never steal `claimed_mask` spans, and match titles case-insensitively!
    media_with_url = [
        n
        for n in all_nodes
        if n.node_type in ("image", "video", "audio") and bool((n.output or {}).get("url"))
    ]
    mentioned_ids: set[str] = set()
    if prompt_text and media_with_url:
        low_prompt = prompt_text.lower()
        claimed_mask = [False] * len(low_prompt)
        title_groups: dict[str, tuple[str, list[CanvasNode]]] = {}
        for nd in media_with_url:
            title = (nd.title or "").strip()
            if not title:
                continue
            t_low = title.lower()
            if t_low not in title_groups:
                title_groups[t_low] = (title, [nd])
            else:
                title_groups[t_low][1].append(nd)
        groups_longest_first = sorted(
            title_groups.values(),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        for title, grp_nodes in groups_longest_first:
            allow_prose = (
                len(title) >= 3 and title.lower() not in DEFAULT_GENERIC_TITLES
            )
            spans = _find_title_mention_spans(
                low_prompt,
                title,
                claimed_mask=claimed_mask,
                allow_prose=allow_prose,
            )
            if spans:
                for s_i, e_i in spans:
                    for k in range(s_i, min(e_i, len(claimed_mask))):
                        claimed_mask[k] = True
                for grp_nd in grp_nodes:
                    mentioned_ids.add(grp_nd.id)

    picked: list[CanvasNode] = []
    seen: set[str] = set()
    for n in media_with_url:
        if n.id in sel_set or n.id in mentioned_ids:
            picked.append(n)
            seen.add(n.id)

    # `/review` unselected fallback: sample up to 4 latest `done` media nodes (viewport first!)
    if not picked and prompt_text:
        low_p = prompt_text.strip().lower()
        is_review_intent = any(kw in low_p for kw in _REVIEW_FALLBACK_KEYWORDS)
        if is_review_intent:
            done_candidates = [
                (idx, n)
                for idx, n in enumerate(all_nodes)
                if n.node_type in ("image", "video", "audio")
                and n.status == "done"
                and (n.output or {}).get("url")
            ]
            done_candidates.sort(
                key=lambda pair: (
                    0 if _node_in_viewport(pair[1], eff_vp) else 1,
                    -_node_sort_ts(pair[1]),
                    -pair[0],
                )
            )
            for _, cand_n in done_candidates[:4]:
                picked.append(cand_n)
                seen.add(cand_n.id)

    # Only fall back to unreferenced uploaded media when the user did NOT explicitly select canvas nodes
    # and did NOT write an explicit `@Title` mention targeting some other node
    has_explicit_at_mention = bool(prompt_text and re.search(r"@[^\s@\[\],，。！？；：]+", prompt_text))
    if not picked and not sel_set and not has_explicit_at_mention:
        uploaded_candidates = [
            n
            for n in all_nodes
            if n.node_type in ("image", "video", "audio")
            and (n.output or {}).get("url")
            and not (n.output or {}).get("media_caption")
            and _is_generic_upload_summary(n)
            and n.id not in seen
        ]
        if len(uploaded_candidates) <= 2:
            picked.extend(uploaded_candidates)

    return picked[:16]


def _safe_norm_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val if val is not None else default)
        return f if (f == f and abs(f) != float("inf")) else default
    except (TypeError, ValueError):
        return default


def _synthesize_annotation_crop_bytes(
    img_bytes: bytes,
    ann: dict[str, Any],
) -> tuple[bytes, str, int, int, str] | None:
    """Auto-crop Circle-to-Agent `region_norm` / `bbox_norm` / `point_norm` via Pillow if `crop_url` is absent."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as raw_im:
            im = ImageOps.exif_transpose(raw_im)
            w, h = im.size
            if w <= 0 or h <= 0:
                return None

            reg = ann.get("region_norm") or ann.get("bbox_norm") or ann.get("rect_norm")
            pnorm = ann.get("point_norm")
            loc_hint = ""

            if isinstance(reg, dict) and any(k in reg for k in ("x", "y", "w", "h", "x0", "y0", "x1", "y1")):
                if "x0" in reg or "x1" in reg:
                    x0 = _safe_norm_float(reg.get("x0", 0.0))
                    y0 = _safe_norm_float(reg.get("y0", 0.0))
                    x1 = _safe_norm_float(reg.get("x1", 1.0), 1.0)
                    y1 = _safe_norm_float(reg.get("y1", 1.0), 1.0)
                    if max(x0, y0, x1, y1) > 1.0:
                        x0, y0, x1, y1 = x0 / 100.0, y0 / 100.0, x1 / 100.0, y1 / 100.0
                else:
                    rx = _safe_norm_float(reg.get("x", 0.0))
                    ry = _safe_norm_float(reg.get("y", 0.0))
                    rw = _safe_norm_float(reg.get("w", 0.0))
                    rh = _safe_norm_float(reg.get("h", 0.0))
                    if max(rx, ry, rw, rh) > 1.0:
                        rx, ry, rw, rh = rx / 100.0, ry / 100.0, rw / 100.0, rh / 100.0
                    x0, y0, x1, y1 = rx, ry, rx + rw, ry + rh

                x0 = max(0.0, min(1.0, x0))
                y0 = max(0.0, min(1.0, y0))
                x1 = max(x0, min(1.0, x1))
                y1 = max(y0, min(1.0, y1))
                if (x1 - x0) <= 1e-4 or (y1 - y0) <= 1e-4:
                    return None
                loc_hint = (
                    f"圈选区约左起 {int(round(x0 * 100))}%~{int(round(x1 * 100))}%, "
                    f"上起 {int(round(y0 * 100))}%~{int(round(y1 * 100))}%"
                )
                pad_x = max(0.04, (x1 - x0) * 0.12)
                pad_y = max(0.04, (y1 - y0) * 0.12)
                cx0 = max(0, int(round((x0 - pad_x) * w)))
                cy0 = max(0, int(round((y0 - pad_y) * h)))
                cx1 = min(w, int(round((x1 + pad_x) * w)))
                cy1 = min(h, int(round((y1 + pad_y) * h)))
            elif isinstance(pnorm, dict) and any(k in pnorm for k in ("x_pct", "y_pct", "x", "y")):
                if "x_pct" in pnorm or "y_pct" in pnorm:
                    px = _safe_norm_float(pnorm.get("x_pct", pnorm.get("x", 50.0)), 50.0) / 100.0
                    py = _safe_norm_float(pnorm.get("y_pct", pnorm.get("y", 50.0)), 50.0) / 100.0
                else:
                    raw_px = _safe_norm_float(pnorm.get("x", 0.5), 0.5)
                    raw_py = _safe_norm_float(pnorm.get("y", 0.5), 0.5)
                    if raw_px > 1.0 or raw_py > 1.0:
                        px, py = raw_px / 100.0, raw_py / 100.0
                    else:
                        px, py = raw_px, raw_py
                px = max(0.0, min(1.0, px))
                py = max(0.0, min(1.0, py))
                loc_hint = f"点选中心约左起 {int(round(px * 100))}%, 上起 {int(round(py * 100))}%"
                box_w = max(min(w, 128), int(round(w * 0.36)))
                box_h = max(min(h, 128), int(round(h * 0.36)))
                center_x = int(round(px * w))
                center_y = int(round(py * h))
                cx0 = max(0, min(w - box_w, center_x - box_w // 2))
                cy0 = max(0, min(h - box_h, center_y - box_h // 2))
                cx1 = min(w, cx0 + box_w)
                cy1 = min(h, cy0 + box_h)
            else:
                return None

            min_side = min(16, w, h)
            if cx1 - cx0 < min_side:
                mid_x = (cx0 + cx1) // 2
                cx0 = max(0, min(w - min_side, mid_x - min_side // 2))
                cx1 = min(w, cx0 + min_side)
            if cy1 - cy0 < min_side:
                mid_y = (cy0 + cy1) // 2
                cy0 = max(0, min(h - min_side, mid_y - min_side // 2))
                cy1 = min(h, cy0 + min_side)
            if cx1 <= cx0 or cy1 <= cy0:
                return None

            cropped = im.crop((cx0, cy0, cx1, cy1))
            buf = io.BytesIO()
            cropped.save(buf, format="PNG")
            cnb, cnm, ctw, cth = _normalize_image_for_deepseek_vision(buf.getvalue(), "image/png")
            if cnm not in DEEPSEEK_SUPPORTED_IMAGE_MIMES or len(cnb) > MAX_DEEPSEEK_VISION_BYTES:
                return None
            return cnb, cnm, ctw, cth, loc_hint
    except Exception:
        return None


async def batch_hydrate_character_cards(
    db: AsyncSession | None,
    canvas_id: str | None,
    cards: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Batch-hydrate `source_node_ids` across all character cards in 1-2 SQL queries instead of N+1."""
    from app.agents.character_cards import (
        MAX_CARD_REF_IMAGES,
        MAX_CARD_SOURCE_NODES,
        _is_video_url_or_same_as_video,
    )

    valid_cards = [dict(c) for c in cards if isinstance(c, dict)]
    if not valid_cards or db is None or not canvas_id:
        return valid_cards

    all_src_nids: list[str] = []
    seen_sids: set[str] = set()
    for card in valid_cards:
        for raw_sid in list(card.get("source_node_ids") or [])[:MAX_CARD_SOURCE_NODES]:
            sid = str(raw_sid or "").strip()[:64]
            if sid and sid not in seen_sids:
                seen_sids.add(sid)
                all_src_nids.append(sid)
    if not all_src_nids:
        return valid_cards

    rows = (
        await db.execute(
            select(CanvasNode.id, CanvasNode.node_type, CanvasNode.output).where(
                CanvasNode.canvas_id == canvas_id,
                CanvasNode.id.in_(all_src_nids),
            )
        )
    ).all()
    by_id: dict[str, tuple[str | None, Any]] = {
        nid: (ntype, nout) for nid, ntype, nout in rows
    }
    missing_nids = [sid for sid in all_src_nids if sid not in by_id]
    if missing_nids:
        cur_canvas = await db.get(Canvas, canvas_id)
        if cur_canvas is not None:
            scope_clauses = []
            if cur_canvas.folder_id:
                scope_clauses.append(Canvas.folder_id == cur_canvas.folder_id)
            if cur_canvas.space_type != "team" and cur_canvas.user_id:
                scope_clauses.append(
                    (Canvas.user_id == cur_canvas.user_id) & (Canvas.space_type != "team")
                )
            if scope_clauses:
                sibling_rows = (
                    await db.execute(
                        select(CanvasNode.id, CanvasNode.node_type, CanvasNode.output)
                        .join(Canvas, CanvasNode.canvas_id == Canvas.id)
                        .where(
                            CanvasNode.id.in_(missing_nids),
                            or_(*scope_clauses),
                        )
                    )
                ).all()
                for nid, ntype, nout in sibling_rows:
                    by_id.setdefault(nid, (ntype, nout))

    for c_copy in valid_cards:
        src_nids = [
            str(nid).strip()[:64]
            for nid in list(c_copy.get("source_node_ids") or [])
            if str(nid or "").strip()
        ][:MAX_CARD_SOURCE_NODES]
        if not src_nids:
            continue
        urls: list[str] = []
        seen_u: set[str] = set()
        for sid in src_nids:
            nd_info = by_id.get(sid)
            if nd_info is None:
                continue
            nd_type, nd_out = nd_info
            out = dict(nd_out or {})
            live_u = ""
            if nd_type == "image":
                live_u = str(out.get("url") or "").strip()
            elif nd_type == "video":
                raw_vid_u = str(out.get("url") or "").strip()
                cand_lf = str(out.get("last_frame_url") or "").strip()
                cand_thumb = str(out.get("thumbnail_url") or "").strip()
                if (
                    cand_lf
                    and "x-tos-process=" not in cand_lf.lower()
                    and "x-oss-process=" not in cand_lf.lower()
                    and not _is_video_url_or_same_as_video(cand_lf, raw_vid_u)
                ):
                    live_u = cand_lf
                elif (
                    cand_thumb
                    and "x-tos-process=" not in cand_thumb.lower()
                    and "x-oss-process=" not in cand_thumb.lower()
                    and not _is_video_url_or_same_as_video(cand_thumb, raw_vid_u)
                ):
                    live_u = cand_thumb
            if live_u:
                clean_live = live_u[:2048]
                if clean_live not in seen_u:
                    seen_u.add(clean_live)
                    urls.append(clean_live)
                    if len(urls) >= MAX_CARD_REF_IMAGES:
                        break
        if len(urls) < MAX_CARD_REF_IMAGES:
            for raw_u in list(c_copy.get("reference_image_urls") or []):
                u = str(raw_u or "").strip()[:2048]
                if u and u not in seen_u:
                    seen_u.add(u)
                    urls.append(u)
                    if len(urls) >= MAX_CARD_REF_IMAGES:
                        break
        if urls:
            c_copy["reference_image_urls"] = urls
            if not c_copy.get("avatar_url"):
                c_copy["avatar_url"] = urls[0]
    return valid_cards


async def perceive_media_nodes_for_agent(
    *,
    db: AsyncSession,
    nodes: list[CanvasNode],
    models: ModelRegistry,
    storage: StorageProvider,
    agent_model_spec: str | None = None,
    requester_user_id: str | None = None,
    aliases: AliasRegistry | None = None,
    spatial_annotations: Sequence[dict[str, Any]] | None = None,
    version: int | None = None,
    question: str | None = None,
    character_cards: Sequence[dict[str, Any]] | None = None,
    explicit_character_ids: Sequence[str] | None = None,
    attachments: Sequence[dict[str, Any]] | None = None,
    review_mode: bool = False,
    deps: Any = None,
    skip_card_hydration: bool = False,
    on_item_done: Callable[[CanvasNode, int, int], Awaitable[None]] | None = None,
) -> PerceptionBundle:
    """Run multimodal perception + DB caching with 3-tier slot priority (Attachments/Crops -> @Character -> Nodes)."""
    eff_anns = (
        list(spatial_annotations)
        if spatial_annotations is not None
        else list(getattr(deps, "spatial_annotations", None) or [])
    )
    eff_cards = (
        list(character_cards)
        if character_cards is not None
        else list(getattr(deps, "character_cards", None) or [])
    )
    eff_explicit_cids = [
        str(cid).strip()
        for cid in (
            list(explicit_character_ids)
            if explicit_character_ids is not None
            else list(getattr(deps, "explicit_character_ids", None) or [])
        )
        if str(cid or "").strip()
    ]
    explicit_cid_set = set(eff_explicit_cids)
    eff_attachments = (
        list(attachments)
        if attachments is not None
        else list(getattr(deps, "attachments", None) or [])
    )
    mention_text = (question or "").strip() or str(getattr(deps, "latest_user_text", "") or "").strip()

    # Batch-hydrate live `source_node_ids` for all character cards in 1 query (instead of 30x N+1)
    inferred_canvas_id = (
        (nodes[0].canvas_id if nodes else "")
        or str(getattr(deps, "canvas_id", "") or "").strip()
    )
    if (
        not skip_card_hydration
        and eff_cards
        and db is not None
        and inferred_canvas_id
        and (mention_text or explicit_cid_set)
    ):
        try:
            eff_cards = await batch_hydrate_character_cards(db, inferred_canvas_id, eff_cards)
        except Exception:
            pass

    explicit_anchor_node_ids: set[str] = set()
    if explicit_cid_set and eff_cards:
        for cc in eff_cards:
            if isinstance(cc, dict) and str(cc.get("id") or "").strip() in explicit_cid_set:
                for raw_sid in list(cc.get("source_node_ids") or []):
                    sid = str(raw_sid or "").strip()
                    if sid:
                        explicit_anchor_node_ids.add(sid)

    target_node_ids_set = {n.id for n in nodes}
    is_initial_turn_perception = deps is None and version is None and question is None
    crop_anns: list[dict[str, Any]] = []
    for a in eff_anns:
        if not isinstance(a, dict):
            continue
        has_crop_url = bool(str(a.get("crop_url") or "").strip())
        has_region_or_point = isinstance(
            a.get("region_norm") or a.get("bbox_norm") or a.get("rect_norm") or a.get("point_norm"),
            dict,
        )
        if not has_crop_url and not has_region_or_point:
            continue
        raw_tid = str(a.get("target_node_id") or a.get("node_id") or "").strip()
        resolved_tid = (
            (aliases.resolve(raw_tid) or raw_tid)
            if (aliases is not None and raw_tid)
            else raw_tid
        )
        multi_tids = {
            (aliases.resolve(str(t).strip()) or str(t).strip())
            if aliases is not None
            else str(t).strip()
            for t in list(a.get("target_node_ids") or [])
            if str(t or "").strip()
        }
        bound_ids = ({resolved_tid} if resolved_tid else set()) | multi_tids
        if target_node_ids_set:
            if bound_ids:
                if bound_ids & target_node_ids_set:
                    crop_anns.append(a)
            elif is_initial_turn_perception and has_crop_url:
                crop_anns.append(a)
        else:
            crop_anns.append(a)

    att_node_ids: set[str] = set()
    att_urls: set[str] = set()
    for att_item in eff_attachments:
        if not isinstance(att_item, dict):
            continue
        aid = str(att_item.get("node_id") or "").strip()
        if aid:
            att_node_ids.add(aid)
        au = str(att_item.get("url") or att_item.get("public_url") or "").strip()
        if au:
            att_urls.add(au)

    priority1_candidates: list[tuple[CanvasNode, str, dict[str, Any], bool]] = []
    priority3_candidates: list[tuple[CanvasNode, str, dict[str, Any], bool]] = []
    missing_version_lines: list[str] = []
    for n in nodes:
        if n.node_type not in ("image", "video", "audio"):
            continue
        v_url, eff_meta, is_hist = resolve_node_version_url(n, version)
        if not v_url:
            if version is not None:
                ref_tok = aliases.alias_of(n.id) if aliases is not None else n.id
                missing_version_lines.append(
                    f"- {ref_tok}「{n.title or '未命名'}」：未找到历史版本 v{version} 的可用媒体文件"
                )
            continue
        is_att_node = (
            str(n.id or "").startswith("att_")
            or n.id in att_node_ids
            or v_url in att_urls
        )
        if is_att_node:
            priority1_candidates.append((n, v_url, eff_meta, is_hist))
        else:
            priority3_candidates.append((n, v_url, eff_meta, is_hist))

    char_ref_urls: list[str] = []
    if eff_cards and (mention_text or eff_explicit_cids):
        char_ref_urls = extract_mentioned_character_ref_urls(
            mention_text, eff_cards, explicit_character_ids=eff_explicit_cids
        )[:2]

    if (
        not priority1_candidates
        and not priority3_candidates
        and not crop_anns
        and not char_ref_urls
        and not missing_version_lines
    ):
        return PerceptionBundle()

    llm_provider, model_id = models.resolve_agent_llm(agent_model_spec)
    agent_supports_vision = is_vision_capable_agent_model(llm_provider.provider_name, model_id)

    # Pre-authorize storage `object_key`s sequentially (cached by unique `(prefix, target_id)`)
    # and batch-load any missing crop annotation target nodes BEFORE `release_readonly_tx(db)` + `gather`!
    inferred_canvas_obj: Canvas | None = None
    inferred_canvas_authorized = True
    if db is not None and inferred_canvas_id:
        inferred_canvas_obj = await db.get(Canvas, inferred_canvas_id)
        if requester_user_id:
            inferred_canvas_authorized = await has_canvas_access(
                db, inferred_canvas_obj, requester_user_id
            )
        else:
            inferred_canvas_authorized = inferred_canvas_obj is not None

    canvas_prefix_auth_cache: dict[str, bool] = {}
    if inferred_canvas_id:
        canvas_prefix_auth_cache[inferred_canvas_id] = inferred_canvas_authorized
    key_auth_cache: dict[tuple[str, str], bool] = {}

    async def _check_key_auth_cached(
        norm_key: str,
        *,
        scope_canvas_id: str | None,
        node: CanvasNode | None = None,
    ) -> bool:
        parts = norm_key.split("/")
        prefix = parts[0].lower() if parts else ""
        if prefix == "users" and len(parts) >= 3 and requester_user_id and parts[1] == requester_user_id:
            return True
        if prefix == "avatars" and len(parts) >= 3 and requester_user_id and parts[1] == requester_user_id:
            return True
        if prefix == "canvas" and len(parts) >= 2 and parts[1]:
            target_cid = parts[1]
            if requester_user_id is None and scope_canvas_id and target_cid == scope_canvas_id:
                return True
            if requester_user_id and db is not None:
                if target_cid not in canvas_prefix_auth_cache:
                    t_cvs = await db.get(Canvas, target_cid)
                    canvas_prefix_auth_cache[target_cid] = await has_canvas_access(
                        db, t_cvs, requester_user_id
                    )
                if canvas_prefix_auth_cache[target_cid]:
                    return True
        cache_k = (norm_key, scope_canvas_id or "")
        if cache_k in key_auth_cache:
            return key_auth_cache[cache_k]
        if node is not None:
            ok = await _is_local_object_key_authorized(
                norm_key, node=node, db=db, requester_user_id=requester_user_id
            )
        else:
            ok = await is_storage_object_key_authorized(
                norm_key,
                db=db,
                requester_user_id=requester_user_id,
                canvas_id=scope_canvas_id,
                allow_unauthenticated_same_canvas=(requester_user_id is None),
            )
        key_auth_cache[cache_k] = ok
        return ok

    preauthorized_by_node: dict[str, set[str]] = {}
    node_by_id: dict[str, CanvasNode] = {n.id: n for n in nodes}

    async def _authorize_entries(
        entries: list[tuple[CanvasNode, str, dict[str, Any], bool]],
    ) -> list[tuple[CanvasNode, str, dict[str, Any], bool]]:
        authorized: list[tuple[CanvasNode, str, dict[str, Any], bool]] = []
        for n, v_url, eff_meta, is_hist in entries:
            is_internal_v = is_internal_storage_url(v_url, storage=storage)
            obj_key = _extract_storage_object_key(eff_meta if not is_hist else {}, v_url, storage)
            node_keys: set[str] = set()
            if is_internal_v and not obj_key:
                continue
            if obj_key:
                norm_ok = normalize_storage_object_key(obj_key)
                if norm_ok is None or not await _check_key_auth_cached(
                    norm_ok, scope_canvas_id=n.canvas_id, node=n
                ):
                    continue
                node_keys.add(norm_ok)
            thumb_url = str(eff_meta.get("thumbnail_url") or "").strip()
            if thumb_url:
                thumb_key = _extract_storage_object_key({}, thumb_url, storage)
                norm_tk = normalize_storage_object_key(thumb_key) if thumb_key else None
                if norm_tk and await _check_key_auth_cached(
                    norm_tk, scope_canvas_id=n.canvas_id, node=n
                ):
                    node_keys.add(norm_tk)
            preauthorized_by_node[n.id] = node_keys
            authorized.append((n, v_url, eff_meta, is_hist))
        return authorized

    auth_p1 = await _authorize_entries(priority1_candidates)
    auth_p3 = await _authorize_entries(priority3_candidates)

    # Batch-load any missing crop annotation target nodes in 1 SQL query before releasing DB tx
    selected_crop_anns = list(crop_anns[:4])
    missing_crop_nids: list[str] = []
    for crop_ann in selected_crop_anns:
        raw_ann_nid = str(crop_ann.get("target_node_id") or crop_ann.get("node_id") or "").strip()
        ann_nid = (
            (aliases.resolve(raw_ann_nid) or raw_ann_nid)
            if (aliases is not None and raw_ann_nid)
            else raw_ann_nid
        )
        if ann_nid and ann_nid not in node_by_id and ann_nid not in missing_crop_nids:
            missing_crop_nids.append(ann_nid)
    if (
        missing_crop_nids
        and db is not None
        and inferred_canvas_id
        and inferred_canvas_authorized
    ):
        extra_crop_nodes = list(
            (
                await db.scalars(
                    select(CanvasNode).where(
                        CanvasNode.canvas_id == inferred_canvas_id,
                        CanvasNode.id.in_(missing_crop_nids),
                    )
                )
            ).all()
        )
        for extra_nd in extra_crop_nodes:
            node_by_id[extra_nd.id] = extra_nd

    # Prepare validated P1B crop specs and pre-authorize their storage keys before releasing DB tx
    preauthorized_shared_keys: set[str] = set()
    valid_crop_specs: list[tuple[dict[str, Any], str, CanvasNode | None, str, str, str]] = []
    for crop_ann in selected_crop_anns:
        crop_u = str(crop_ann.get("crop_url") or "").strip()
        raw_ann_nid = str(crop_ann.get("target_node_id") or crop_ann.get("node_id") or "").strip()
        ann_nid = (
            (aliases.resolve(raw_ann_nid) or raw_ann_nid)
            if (aliases is not None and raw_ann_nid)
            else raw_ann_nid
        )
        ann_nd = node_by_id.get(ann_nid) if ann_nid else None
        if ann_nid:
            if requester_user_id and not inferred_canvas_authorized:
                continue
            if ann_nd is None:
                continue
            if inferred_canvas_id and ann_nd.canvas_id != inferred_canvas_id:
                continue
        elif requester_user_id and not inferred_canvas_authorized:
            continue
        if storage is not None:
            if crop_u:
                ck = _extract_storage_object_key({}, crop_u, storage)
                norm_ck = normalize_storage_object_key(ck) if ck else None
                if norm_ck and norm_ck not in preauthorized_shared_keys:
                    if await _check_key_auth_cached(
                        norm_ck,
                        scope_canvas_id=(ann_nd.canvas_id if ann_nd is not None else (inferred_canvas_id or None)),
                        node=ann_nd,
                    ):
                        preauthorized_shared_keys.add(norm_ck)
            if ann_nd is not None:
                ann_out = dict(ann_nd.output or {})
                ann_u = str(ann_out.get("url") or "").strip()
                if ann_u:
                    ak = _extract_storage_object_key(ann_out, ann_u, storage)
                    norm_ak = normalize_storage_object_key(ak) if ak else None
                    if (
                        norm_ak
                        and norm_ak not in preauthorized_by_node.get(ann_nd.id, set())
                        and await _check_key_auth_cached(
                            norm_ak, scope_canvas_id=ann_nd.canvas_id, node=ann_nd
                        )
                    ):
                        preauthorized_by_node.setdefault(ann_nd.id, set()).add(norm_ak)
        ref_lbl = (
            aliases.alias_of(ann_nid)
            if (aliases is not None and ann_nid)
            else (ann_nid or "画布区域")
        )
        ann_note = str(
            crop_ann.get("note") or crop_ann.get("comment") or crop_ann.get("label") or ""
        ).strip()
        valid_crop_specs.append((crop_ann, crop_u, ann_nd, ann_nid, ref_lbl, ann_note))

    # Sequentially pre-authorize all `@Character` reference image keys before `release_readonly_tx` + `gather`
    if storage is not None and (char_ref_urls or eff_cards):
        cand_char_urls: list[str] = list(char_ref_urls)
        for cc in eff_cards:
            if not isinstance(cc, dict):
                continue
            for ru in list(cc.get("reference_image_urls") or []):
                us = str(ru or "").strip()
                if us and us not in cand_char_urls:
                    cand_char_urls.append(us)
            av = str(cc.get("avatar_url") or "").strip()
            if av and av not in cand_char_urls:
                cand_char_urls.append(av)
        for cu in cand_char_urls:
            ckey = _extract_storage_object_key({}, cu, storage)
            norm_ck = normalize_storage_object_key(ckey) if ckey else None
            if norm_ck and norm_ck not in preauthorized_shared_keys:
                if await _check_key_auth_cached(
                    norm_ck, scope_canvas_id=(inferred_canvas_id or None), node=None
                ):
                    preauthorized_shared_keys.add(norm_ck)

    # Release read-only PG transaction BEFORE 5-45s external media/VLM/FFmpeg parallel I/O!
    if db is not None:
        await release_readonly_tx(db)

    lines: list[str] = list(missing_version_lines)
    binary_images: list[BinaryContent | ImageUrl] = []
    mutated: list[CanvasNode] = []
    label_map = {"image": "图像", "video": "视频", "audio": "音频"}
    attached_urls: set[str] = set()

    def _record_node_outcome(
        node: CanvasNode,
        v_url: str,
        caption: str | None,
        bin_img: BinaryContent | ImageUrl | None,
        changed: bool,
        dims: tuple[int, int],
    ) -> None:
        kind_label = label_map.get(node.node_type, node.node_type)
        ref_tok = aliases.alias_of(node.id) if aliases is not None else node.id
        ver_tag = f" [v{version}]" if version is not None else ""
        if changed:
            mutated.append(node)
        anchor_badge = " [角色定妆参考锚点]" if node.id in explicit_anchor_node_ids else ""
        if bin_img is not None and len(binary_images) < MAX_FLASH_INLINE_IMAGES:
            binary_images.append(bin_img)
            attached_urls.add(v_url)
            tw, th = dims
            dim_note = ""
            if tw > 0 and th > 0:
                vis_tokens = deepseek_image_tokens(tw, th)
                dim_note = f" ({tw}x{th}, ~{vis_tokens} vision tokens)"
            lines.append(
                f"- {ref_tok}{ver_tag} ({kind_label}){anchor_badge}「{node.title or '未命名'}」："
                f"已直接附带高清视觉输入{dim_note}"
                + (f"；补充解析：<media_caption>{caption}</media_caption>" if caption else "")
            )
        elif caption:
            lines.append(
                f"- {ref_tok}{ver_tag} ({kind_label}){anchor_badge}「{node.title or '未命名'}」"
                f"内容解析：<media_caption>{caption}</media_caption>"
            )
        else:
            lines.append(
                f"- {ref_tok}{ver_tag} ({kind_label}){anchor_badge}「{node.title or '未命名'}」："
                f"{MEDIA_UNREADABLE_NOTICE}"
            )

    # Plan P1A / P1B / P2 / P3 slots up front so ALL stages run concurrently with `db=None` under `Semaphore(6)`!
    p1_urls = {v_u for _, v_u, _, _ in auth_p1}
    p3_urls = {v_u for _, v_u, _, _ in auth_p3}
    est_p1a_vis = sum(1 for n, *_ in auth_p1 if n.node_type != "audio") if agent_supports_vision else 0
    est_p1b_vis = len(valid_crop_specs) if agent_supports_vision else 0

    eligible_char_refs: list[str] = []
    if char_ref_urls and agent_supports_vision:
        for ref_u in char_ref_urls:
            if (
                len(eligible_char_refs) >= 2
                or est_p1a_vis + est_p1b_vis + len(eligible_char_refs) >= MAX_FLASH_INLINE_IMAGES
            ):
                break
            if ref_u in p1_urls:
                continue
            if (
                not question
                and ref_u in p3_urls
                and (est_p1a_vis + est_p1b_vis + len(eligible_char_refs) + len(auth_p3) <= MAX_FLASH_INLINE_IMAGES)
            ):
                continue
            eligible_char_refs.append(ref_u)
    est_p2_vis = len(eligible_char_refs) if agent_supports_vision else 0

    primary_p3: list[tuple[CanvasNode, str, dict[str, Any], bool]] = []
    overflow_p3: list[tuple[CanvasNode, str, dict[str, Any], bool]] = []
    if auth_p3:
        if agent_supports_vision:
            remaining_slots = max(0, MAX_FLASH_INLINE_IMAGES - est_p1a_vis - est_p1b_vis - est_p2_vis)
            visual_used = 0
            for entry in auth_p3:
                nd = entry[0]
                if nd.node_type == "audio":
                    primary_p3.append(entry)
                elif visual_used < remaining_slots:
                    primary_p3.append(entry)
                    visual_used += 1
                else:
                    overflow_p3.append(entry)
        else:
            primary_p3 = auth_p3[:MAX_FLASH_INLINE_IMAGES]
            overflow_p3 = auth_p3[MAX_FLASH_INLINE_IMAGES:]

    perc_sem = asyncio.Semaphore(6)
    node_full_img_tasks: dict[str, asyncio.Task[tuple[bytes | None, str]]] = {}

    async def _load_node_full_img_once(nd: CanvasNode) -> tuple[bytes | None, str]:
        async with perc_sem:
            full_media = await load_node_media(
                nd,
                storage,
                max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
                db=None,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_by_node.get(nd.id),
            )
        if (
            full_media is not None
            and full_media.data
            and full_media.mime_type.startswith("image/")
            and full_media.mime_type != "image/svg+xml"
        ):
            return full_media.data, full_media.url
        return None, ""

    async def _run_p1_or_p3_node(
        entry: tuple[CanvasNode, str, dict[str, Any], bool],
        *,
        vis_flag: bool,
        q_override: str | None,
    ) -> tuple[str | None, BinaryContent | ImageUrl | None, bool, tuple[int, int]]:
        n, v_url, eff_meta, is_hist = entry
        async with perc_sem:
            return await _perceive_single_node(
                n,
                models=models,
                storage=storage,
                agent_supports_vision=vis_flag,
                db=None,
                requester_user_id=requester_user_id,
                preauthorized_keys=(preauthorized_by_node.get(n.id, set()) | preauthorized_shared_keys),
                target_url=v_url,
                effective_meta=eff_meta,
                is_historical_version=is_hist,
                question=q_override,
                character_cards=eff_cards,
                explicit_character_ids=eff_explicit_cids,
            )

    async def _run_crop_spec(
        spec_item: tuple[dict[str, Any], str, CanvasNode | None, str, str, str],
    ) -> tuple[str, str, BinaryContent | None, tuple[int, int], str]:
        crop_ann, crop_u, ann_nd, ann_nid, ref_lbl, ann_note = spec_item
        cnb: bytes | None = None
        cnm = ""
        ctw = 0
        cth = 0
        auto_loc_hint = ""
        source_crop_url = crop_u
        ann_preauth = preauthorized_by_node.get(ann_nid, set()) | preauthorized_shared_keys

        if crop_u:
            async with perc_sem:
                crop_media = await _load_Standalone_url_media(
                    crop_u,
                    storage,
                    node=ann_nd,
                    canvas_id=inferred_canvas_id or None,
                    max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
                    db=None,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=ann_preauth,
                )
            if (
                crop_media is not None
                and crop_media.data
                and crop_media.mime_type.startswith("image/")
                and crop_media.mime_type != "image/svg+xml"
            ):
                nb, nm, tw, th = await asyncio.to_thread(
                    _normalize_image_for_deepseek_vision, crop_media.data, crop_media.mime_type
                )
                if nm in DEEPSEEK_SUPPORTED_IMAGE_MIMES and len(nb) <= MAX_DEEPSEEK_VISION_BYTES:
                    cnb, cnm, ctw, cth = nb, nm, tw, th
        elif ann_nd is not None and ann_nd.node_type == "image":
            t = node_full_img_tasks.get(ann_nd.id)
            if t is None:
                t = asyncio.create_task(_load_node_full_img_once(ann_nd))
                node_full_img_tasks[ann_nd.id] = t
            raw_full, full_u_loaded = await t
            if raw_full:
                source_crop_url = full_u_loaded
                synth = await asyncio.to_thread(
                    _synthesize_annotation_crop_bytes, raw_full, crop_ann
                )
                if synth is not None:
                    cnb, cnm, ctw, cth, auto_loc_hint = synth

        if cnb is None:
            return ref_lbl, "", None, (0, 0), ""

        note_parts = [p for p in (auto_loc_hint, ann_note[:120]) if p]
        note_sfx = f"（{'；'.join(note_parts)}）" if note_parts else ""
        if agent_supports_vision:
            return ref_lbl, note_sfx, BinaryContent(data=cnb, media_type=cnm), (ctw, cth), ""

        crop_uri = await LoadedMedia(
            mime_type=cnm, url=source_crop_url or "data:crop", size=len(cnb), data=cnb
        ).to_data_uri_async()
        full_u = str((ann_nd.output or {}).get("url") or "").strip() if ann_nd is not None else ""
        pair_imgs = [full_u, crop_uri] if full_u else [crop_uri]
        crop_q = (
            f"{question or ''} {ann_note}".strip()
            or "请结合原图与第二张局部圈选高清放大图，详尽描述用户圈选区域的精确内容、位置、颜色质感与细节特征。"
        )
        async with perc_sem:
            vlm_crop_ans = await answer_visual_question_with_vlm(
                question=crop_q,
                models=models,
                image_urls=pair_imgs,
                character_cards=eff_cards,
                explicit_character_ids=eff_explicit_cids,
                storage=storage,
                node=ann_nd,
                canvas_id=inferred_canvas_id or None,
                db=None,
                requester_user_id=requester_user_id,
                preauthorized_keys=ann_preauth,
            )
        return ref_lbl, note_sfx, None, (ctw, cth), vlm_crop_ans

    async def _run_char_ref(ref_u: str) -> tuple[str, BinaryContent | None, tuple[int, int]]:
        async with perc_sem:
            ref_loaded = await _load_Standalone_url_media(
                ref_u,
                storage,
                canvas_id=inferred_canvas_id or None,
                max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
                db=None,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_shared_keys,
            )
        if (
            ref_loaded
            and ref_loaded.data
            and ref_loaded.mime_type.startswith("image/")
            and ref_loaded.mime_type != "image/svg+xml"
        ):
            rnb, rnm, rtw, rth = await asyncio.to_thread(
                _normalize_image_for_deepseek_vision, ref_loaded.data, ref_loaded.mime_type
            )
            if rnm in DEEPSEEK_SUPPORTED_IMAGE_MIMES and len(rnb) <= MAX_DEEPSEEK_VISION_BYTES:
                return ref_u, BinaryContent(data=rnb, media_type=rnm), (rtw, rth)
        return ref_u, None, (0, 0)

    ov_batch: list[tuple[CanvasNode, str, dict[str, Any], bool]] = (
        overflow_p3[:6] if (overflow_p3 and (question or review_mode)) else []
    )
    ov_question = (
        (question or "").strip()
        or "请简洁审阅画面主体、构图光影、角色一致性与是否存在明显视觉瑕疵（80字以内）。"
    )
    total_media_items = len(auth_p1) + len(primary_p3) + len(ov_batch)
    done_media_count = 0

    async def _run_p1_or_p3_node_tracked(
        entry: tuple[CanvasNode, str, dict[str, Any], bool],
        *,
        vis_flag: bool,
        q_override: str | None,
    ) -> tuple[str | None, BinaryContent | ImageUrl | None, bool, tuple[int, int]]:
        nonlocal done_media_count
        res_item = await _run_p1_or_p3_node(entry, vis_flag=vis_flag, q_override=q_override)
        done_media_count += 1
        if on_item_done is not None:
            with contextlib.suppress(Exception):
                await on_item_done(entry[0], done_media_count, total_media_items)
        return res_item

    # Execute P1A, P1B, P2, P3 primary, and P3 overflow concurrently in ONE gather (`db=None`)!
    p1_coros = [
        _run_p1_or_p3_node_tracked(e, vis_flag=agent_supports_vision, q_override=question)
        for e in auth_p1
    ]
    p1b_coros = [_run_crop_spec(spec_item) for spec_item in valid_crop_specs]
    p2_coros = [_run_char_ref(ru) for ru in eligible_char_refs]
    p3_coros = [
        _run_p1_or_p3_node_tracked(e, vis_flag=agent_supports_vision, q_override=question)
        for e in primary_p3
    ]
    ov_coros = [
        _run_p1_or_p3_node_tracked(e, vis_flag=False, q_override=ov_question)
        for e in ov_batch
    ]

    all_results = await asyncio.gather(*p1_coros, *p1b_coros, *p2_coros, *p3_coros, *ov_coros)
    off = 0
    p1_outcomes = all_results[off : off + len(p1_coros)]
    off += len(p1_coros)
    p1b_outcomes = all_results[off : off + len(p1b_coros)]
    off += len(p1b_coros)
    p2_outcomes = all_results[off : off + len(p2_coros)]
    off += len(p2_coros)
    p3_outcomes = all_results[off : off + len(p3_coros)]
    off += len(p3_coros)
    ov_outcomes = all_results[off : off + len(ov_coros)]

    # Assemble outputs in strict deterministic P1A -> P1B -> P2 -> P3 priority order
    for (node, v_url, _eff_meta, _is_hist), (caption, bin_img, changed, dims) in zip(
        auth_p1, p1_outcomes, strict=False
    ):
        _record_node_outcome(node, v_url, caption, bin_img, changed, dims)

    for ref_lbl, note_sfx, crop_bin, (ctw, cth), vlm_crop_ans in p1b_outcomes:
        if crop_bin is not None:
            if len(binary_images) < MAX_FLASH_INLINE_IMAGES:
                binary_images.append(crop_bin)
                lines.append(
                    f"- [局部圈选高清放大图: 节点 {ref_lbl}]{note_sfx}：已附带局部放大原图 ({ctw}x{cth})"
                )
        elif vlm_crop_ans:
            lines.append(
                f"- [局部圈选高清放大图: 节点 {ref_lbl}]{note_sfx} 局部细节解析："
                f"<media_caption>{vlm_crop_ans}</media_caption>"
            )

    char_injected = 0
    for ref_u, char_bin, (rtw, rth) in p2_outcomes:
        if char_bin is None or char_injected >= 2 or len(binary_images) >= MAX_FLASH_INLINE_IMAGES:
            continue
        if ref_u in attached_urls:
            continue
        binary_images.append(char_bin)
        attached_urls.add(ref_u)
        char_injected += 1
        lines.append(f"- [角色标准定妆参考锚点图] 已附带用于对比核查 ({rtw}x{rth})")

    for (node, v_url, _eff_meta, _is_hist), (caption, bin_img, changed, dims) in zip(
        primary_p3, p3_outcomes, strict=False
    ):
        _record_node_outcome(node, v_url, caption, bin_img, changed, dims)

    if overflow_p3:
        overflow_labels: list[str] = []
        for ov_n, _ov_url, _ov_meta, _ov_hist in overflow_p3:
            ov_tok = aliases.alias_of(ov_n.id) if aliases is not None else ov_n.id
            overflow_labels.append(f"{ov_tok}「{ov_n.title or '未命名'}」")

        for (ov_node, _ov_u, _ov_m, _ov_h), (ov_cap, _ov_bin, ov_changed, _ov_dims) in zip(
            ov_batch, ov_outcomes, strict=False
        ):
            if ov_changed:
                mutated.append(ov_node)
            ov_tok = aliases.alias_of(ov_node.id) if aliases is not None else ov_node.id
            ov_kind = label_map.get(ov_node.node_type, ov_node.node_type)
            if ov_cap:
                lines.append(
                    f"- {ov_tok} ({ov_kind})「{ov_node.title or '未命名'}」"
                    f"[超出视觉直传上限，文字审片摘要]：<media_caption>{ov_cap}</media_caption>"
                )

        lines.append(
            f"- [视觉槽位上限提示] 本轮最多直传 {MAX_FLASH_INLINE_IMAGES} 张图像，"
            f"另有 {len(overflow_p3)} 个节点未附带高清原图（{'、'.join(overflow_labels)}）。"
            "如需逐一高清核查画面细节，请分批调用 inspect(targets=[...], detail='image')，"
            "切勿凭空猜测未附带画面的细节。"
        )

    if mutated and db is not None:
        await db.commit()

    context_block = "被引用媒体节点的多模态内容解析:\n" + "\n".join(lines) if lines else ""
    return PerceptionBundle(
        context_block=context_block,
        binary_images=binary_images,
        mutated_nodes=mutated,
    )
