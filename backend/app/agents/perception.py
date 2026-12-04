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
import io
import ipaddress
import mimetypes
import re
import socket
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic_ai import BinaryContent, ImageUrl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry
from app.api.deps import has_canvas_access, is_team_member_or_owner
from app.core.pricing import deepseek_image_tokens, deepseek_request_image_dimensions
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.providers import ModelRegistry, TextGenerationRequest
from app.storage import StorageProvider
from app.storage.local import LocalStorageProvider

DEEPSEEK_SUPPORTED_IMAGE_MIMES = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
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
MAX_DEEPSEEK_VISION_BYTES = 2 * 1024 * 1024  # 2 MiB target per normalized vision image
MAX_FLASH_INLINE_IMAGES = 8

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
    "1. 画面主体、场景环境与关键动作变化；\n"
    "2. 镜头运动方式（推拉摇移跟/升降/固定）与剪辑节奏；\n"
    "3. 光影色调、视觉风格与画面内文字/字幕（如有）。\n"
    "请控制在 280 字以内，直接输出描述正文。"
)

AUDIO_PERCEPTION_PROMPT = (
    "请客观、准确地解析这段参考音频，供后续编剧与声音 Agent 使用，包含：\n"
    "1. 完整提取其中的人声台词或歌词内容（如有）；\n"
    "2. 说话人音色、情绪语速，或背景配乐的乐器编配、曲风与节奏氛围。\n"
    "请控制在 250 字以内，直接输出描述正文。"
)


@dataclass
class LoadedMedia:
    mime_type: str
    url: str
    size: int
    data: bytes | None = None
    local_path: Path | None = None

    def to_data_uri(self) -> str:
        if not self.data:
            raise ValueError("Media bytes are not loaded in memory.")
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{encoded}"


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

    clean_hint = hint_mime.split(";", 1)[0].strip().lower()
    if clean_hint and clean_hint != "application/octet-stream":
        return clean_hint

    clean_url = url.split("?", 1)[0]
    guessed, _ = mimetypes.guess_type(clean_url)
    return guessed or "application/octet-stream"


def _is_generic_upload_summary(node: CanvasNode) -> bool:
    summary = (node.summary or "").strip()
    if not summary:
        return True
    return summary.startswith(("上传素材", "本地上传", "Uploaded"))


def _is_global_public_ip(raw_ip: str) -> bool:
    """Strict allowlist: unwrap IPv4-mapped IPv6 and require `ip.is_global` (blocks 100.64.0.0/10 IMDS)."""
    try:
        ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        )
    )


def _is_public_http_url(url: str) -> bool:
    """Syntactic public HTTP(S) URL check (restricts scheme, port 80/443, localhost, and non-global IPs)."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 80, 443):
        return False
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host or host in ("localhost", "0.0.0.0") or host.endswith((".local", ".internal", ".localhost")):
        return False
    # Block integer/hex/octal single-label numeric hostnames (e.g. http://2130706433/)
    if host.isdigit() or host.startswith("0x"):
        return False
    try:
        ipaddress.ip_address(host)
        return _is_global_public_ip(host)
    except ValueError:
        return "." in host


async def _is_safe_download_url(url: str) -> bool:
    """SSRF protection: syntactic check + async DNS resolution requiring EVERY resolved IP to be global."""
    if not _is_public_http_url(url):
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().rstrip(".")
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except Exception:
        return False
    if not infos:
        return False
    checked_any = False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        checked_any = True
        if not _is_global_public_ip(str(sockaddr[0])):
            return False
    return checked_any


def _extract_local_object_key(
    out: dict[str, Any],
    url: str,
    storage: StorageProvider | None = None,
) -> str:
    clean_u = (url or "").strip()
    if isinstance(storage, LocalStorageProvider) and storage.public_base_url:
        base = storage.public_base_url.rstrip("/")
        if base and clean_u.startswith(base + "/"):
            rel = clean_u[len(base) + 1 :].split("?", 1)[0].lstrip("/")
            if rel:
                return rel
    marker = "/static/storage/"
    url_key = ""
    if marker in clean_u:
        url_key = clean_u.split(marker, 1)[1].split("?", 1)[0].lstrip("/")
    explicit = str(out.get("object_key") or "").strip().lstrip("/")
    # If URL itself embeds a local storage path, never allow a mismatched explicit `object_key` override
    if url_key:
        return url_key
    return explicit


def _is_local_storage_backed(
    out: dict[str, Any],
    url: str,
    storage: StorageProvider | None,
) -> bool:
    """True when `storage` is `LocalStorageProvider` and `url`/`out` resolves to a local storage object key."""
    if not isinstance(storage, LocalStorageProvider):
        return False
    return bool(_extract_local_object_key(out, url, storage))


async def _is_local_object_key_authorized(
    obj_key: str,
    *,
    node: CanvasNode,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
) -> bool:
    """Prevent cross-tenant local disk reads via forged `node.output['object_key']`."""
    norm = obj_key.replace("\\", "/").lstrip("/")
    if not norm or ".." in norm.split("/"):
        return False
    if norm.startswith("users/"):
        parts = norm.split("/")
        owner_uid = parts[1] if len(parts) >= 3 else ""
        if not owner_uid:
            return False
        if requester_user_id and owner_uid == requester_user_id:
            return True
        if db is not None:
            canvas = await db.get(Canvas, node.canvas_id)
            if canvas is not None and canvas.user_id and owner_uid == canvas.user_id:
                return True
            if canvas is not None and canvas.space_type == "team":
                ast = await db.scalar(select(Asset).where(Asset.object_key == norm))
                if ast is not None:
                    if ast.canvas_id == node.canvas_id:
                        return True
                    ast_meta = dict(ast.meta or {})
                    if ast_meta.get("space_type") == "team" and bool(ast_meta.get("saved")):
                        ast_team_id = ast_meta.get("team_id")
                        if not ast_team_id and ast.canvas_id:
                            ast_cvs = await db.get(Canvas, ast.canvas_id)
                            if ast_cvs is not None and ast_cvs.space_type == "team":
                                ast_team_id = ast_cvs.team_id
                        if ast_team_id:
                            if canvas.team_id and str(ast_team_id) == canvas.team_id:
                                return True
                            if requester_user_id and await is_team_member_or_owner(
                                db, str(ast_team_id), requester_user_id
                            ):
                                return True
                        elif canvas.team_id and await is_team_member_or_owner(
                            db, canvas.team_id, owner_uid
                        ):
                            return True
        return False
    if norm.startswith("canvas/"):
        parts = norm.split("/")
        target_cid = parts[1] if len(parts) >= 2 else ""
        if not target_cid:
            return False
        if db is not None and requester_user_id:
            target_canvas = await db.get(Canvas, target_cid)
            return await has_canvas_access(db, target_canvas, requester_user_id)
        if db is not None:
            if target_cid == node.canvas_id:
                return True
            node_canvas = await db.get(Canvas, node.canvas_id)
            target_canvas = await db.get(Canvas, target_cid)
            if node_canvas is not None and node_canvas.user_id:
                return await has_canvas_access(db, target_canvas, node_canvas.user_id)
            return False
        return target_cid == node.canvas_id and requester_user_id is None
    return True


async def _safe_fetch_http_media(
    url: str,
    *,
    hint_mime: str,
    max_inline_bytes: int,
) -> LoadedMedia | None:
    """Stream-download HTTP(S) media with strict SSRF checks on every redirect and bounded RAM usage."""
    current_url = url
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=False, trust_env=False) as client:
        for _hop in range(4):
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
                if clen_raw and clen_raw.isdigit() and int(clen_raw) > max_inline_bytes:
                    mime = _detect_mime_type(None, hint_mime=ctype, url=current_url)
                    return LoadedMedia(mime_type=mime, url=current_url, size=int(clen_raw), data=None)

                chunks: list[bytes] = []
                total = 0
                exceeded = False
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > max_inline_bytes:
                        exceeded = True
                        break
                    chunks.append(chunk)

                if exceeded:
                    head = b"".join(chunks[:1])
                    mime = _detect_mime_type(head or None, hint_mime=ctype, url=current_url)
                    return LoadedMedia(mime_type=mime, url=current_url, size=total, data=None)

                raw = b"".join(chunks)
                mime = _detect_mime_type(raw, hint_mime=ctype, url=current_url)
                return LoadedMedia(mime_type=mime, url=current_url, size=len(raw), data=raw)
    return None


async def load_node_media(
    node: CanvasNode,
    storage: StorageProvider,
    *,
    target_url: str | None = None,
    max_inline_bytes: int = MAX_MEDIA_INLINE_BYTES,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
) -> LoadedMedia | None:
    """Load media bytes (or local file handle for large videos) from StorageProvider or HTTP."""
    out = dict(node.output or {})
    url = (target_url or str(out.get("url") or "")).strip()
    if not url:
        return None
    hint_mime = str(out.get("mime_type") or "")

    if isinstance(storage, LocalStorageProvider):
        obj_key = _extract_local_object_key(out if target_url is None else {}, url, storage)
        if obj_key:
            norm_key = obj_key.replace("\\", "/").lstrip("/")
            is_preauth = preauthorized_keys is not None and norm_key in preauthorized_keys
            if not is_preauth and not await _is_local_object_key_authorized(
                obj_key, node=node, db=db, requester_user_id=requester_user_id
            ):
                return None
            candidate = (storage.root / obj_key).resolve()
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

    if url.startswith(("http://", "https://")):
        try:
            return await _safe_fetch_http_media(url, hint_mime=hint_mime, max_inline_bytes=max_inline_bytes)
        except Exception:
            return None

    return None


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


def _save_caption_on_node(node: CanvasNode, url: str, caption: str) -> None:
    cleaned = caption.strip()
    if not cleaned:
        return
    out = dict(node.output or {})
    out["media_caption"] = cleaned
    out["media_caption_url"] = url
    node.output = out
    flag_modified(node, "output")
    if _is_generic_upload_summary(node):
        node.summary = cleaned.replace("\n", " ")[:110]


async def _perceive_single_node(
    node: CanvasNode,
    *,
    models: ModelRegistry,
    storage: StorageProvider,
    agent_supports_vision: bool,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
) -> tuple[str | None, BinaryContent | ImageUrl | None, bool, tuple[int, int]]:
    """Analyze a single media node if needed. Returns `(caption, image_part, mutated, dims)`."""
    out = dict(node.output or {})
    url = str(out.get("url") or "").strip()
    if not url:
        return None, None, False, (0, 0)

    hint_mime = _detect_mime_type(None, hint_mime=str(out.get("mime_type") or ""), url=url)
    # Syntactic + IP-global SSRF guard for URL pass-through (fetches use `_is_safe_download_url`);
    # URLs backed by our own `LocalStorageProvider` (even when `STORAGE_PUBLIC_BASE_URL` uses a public IP)
    # MUST read directly from local disk & normalize instead of asking external cloud APIs to fetch over HTTP!
    is_public = _is_public_http_url(url)
    is_local_backed = _is_local_storage_backed(out, url, storage)
    is_external_public = is_public and not is_local_backed

    cached_caption = (
        str(out.get("media_caption") or "").strip()
        if out.get("media_caption_url") == url and out.get("media_caption")
        else ""
    )

    # 1. Image Node
    if node.node_type == "image":
        if is_external_public and hint_mime in DEEPSEEK_SUPPORTED_IMAGE_MIMES and len(url) <= 8192:
            if agent_supports_vision:
                return (cached_caption or None), ImageUrl(url=url), False, (0, 0)
            if cached_caption:
                return cached_caption, None, False, (0, 0)
            if models.settings.deepseek_api_key:
                try:
                    flash_llm, flash_id = models.resolve_agent_llm("deepseek:deepseek-flash")
                    res = await flash_llm.generate_text(
                        TextGenerationRequest(
                            model_id=flash_id,
                            prompt=IMAGE_PERCEPTION_PROMPT,
                            image_urls=[url],
                            params={"reasoning_effort": "low"},
                        )
                    )
                    if res.text.strip():
                        _save_caption_on_node(node, url, res.text)
                        return res.text.strip(), None, True, (0, 0)
                except Exception:
                    pass
            return None, None, False, (0, 0)

        media = await load_node_media(
            node,
            storage,
            max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
            db=db,
            requester_user_id=requester_user_id,
            preauthorized_keys=preauthorized_keys,
        )
        binary_img: BinaryContent | None = None
        img_dims = (0, 0)
        if media and media.data and (
            media.mime_type in DEEPSEEK_SUPPORTED_IMAGE_MIMES or media.mime_type.startswith("image/")
        ):
            norm_bytes, norm_mime, tw, th = _normalize_image_for_deepseek_vision(
                media.data, media.mime_type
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
            return (cached_caption or None), binary_img, False, img_dims

        if cached_caption:
            return cached_caption, None, False, (0, 0)

        if (
            media
            and media.data
            and media.mime_type in DEEPSEEK_SUPPORTED_IMAGE_MIMES
            and len(media.data) <= MAX_DEEPSEEK_VISION_BYTES
        ):
            if models.settings.deepseek_api_key:
                try:
                    flash_llm, flash_id = models.resolve_agent_llm("deepseek:deepseek-flash")
                    res = await flash_llm.generate_text(
                        TextGenerationRequest(
                            model_id=flash_id,
                            prompt=IMAGE_PERCEPTION_PROMPT,
                            image_urls=[media.to_data_uri()],
                            params={"reasoning_effort": "low"},
                        )
                    )
                    if res.text.strip():
                        _save_caption_on_node(node, url, res.text)
                        return res.text.strip(), None, True, (0, 0)
                except Exception:
                    pass
        return None, None, False, (0, 0)

    # 2. Video Node
    if node.node_type == "video":
        if cached_caption:
            return cached_caption, None, False, (0, 0)

        if models.settings.volcengine_ark_api_key:
            try:
                vlm_provider, vlm_id = models.resolve_llm(models.default_spec("vlm"))
                video_urls: list[str] = []
                file_ids: list[dict[str, str]] = []
                if is_external_public:
                    video_urls = [url]
                else:
                    media = await load_node_media(
                        node,
                        storage,
                        max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                        db=db,
                        requester_user_id=requester_user_id,
                        preauthorized_keys=preauthorized_keys,
                    )
                    if media and media.data and media.mime_type.startswith("video/"):
                        video_urls = [media.to_data_uri()]
                    elif media and media.local_path and hasattr(vlm_provider, "upload_media_file"):
                        fid = await vlm_provider.upload_media_file(  # type: ignore[attr-defined]
                            media.local_path, video_model_id=vlm_id, video_fps=0.5
                        )
                        file_ids = [{"type": "input_video", "file_id": fid}]

                if video_urls or file_ids:
                    res = await vlm_provider.generate_text(
                        TextGenerationRequest(
                            model_id=vlm_id,
                            prompt=VIDEO_PERCEPTION_PROMPT,
                            video_urls=video_urls,
                            video_fps=0.5,
                            file_ids=file_ids,
                            thinking_enabled=False,
                        )
                    )
                    if res.text.strip():
                        _save_caption_on_node(node, url, res.text)
                        return res.text.strip(), None, True, (0, 0)
            except Exception:
                pass

        # Fallback #1: 3-frame FFmpeg contact sheet (`#1 start / #2 mid / #3 end`)
        if models.settings.deepseek_api_key or agent_supports_vision:
            v_media = await load_node_media(
                node,
                storage,
                max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                db=db,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_keys,
            )
            if (
                v_media is not None
                and v_media.mime_type != "image/svg+xml"
                and (v_media.local_path is not None or v_media.data)
            ):
                sheet_bytes: bytes | None = None
                try:
                    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                    if v_media.local_path is not None and v_media.local_path.is_file():
                        sheet_bytes = await asyncio.to_thread(
                            _build_video_contact_sheet_sync, v_media.local_path, ffmpeg_exe
                        )
                    elif v_media.data:
                        raw_vid_bytes = v_media.data

                        def _write_and_extract_sheet() -> bytes | None:
                            with tempfile.TemporaryDirectory(prefix="lumen_vcs_") as td:
                                vp = Path(td) / "clip.mp4"
                                vp.write_bytes(raw_vid_bytes)
                                return _build_video_contact_sheet_sync(vp, ffmpeg_exe)

                        sheet_bytes = await asyncio.to_thread(_write_and_extract_sheet)
                except Exception:
                    sheet_bytes = None

                if sheet_bytes:
                    norm_b, norm_m, tw, th = _normalize_image_for_deepseek_vision(
                        sheet_bytes, "image/png"
                    )
                    if (
                        norm_m in DEEPSEEK_SUPPORTED_IMAGE_MIMES
                        and len(norm_b) <= MAX_DEEPSEEK_VISION_BYTES
                    ):
                        if agent_supports_vision:
                            return (
                                "（已提取视频首/中/尾三帧胶片条供视觉审片）",
                                BinaryContent(data=norm_b, media_type=norm_m),
                                False,
                                (tw, th),
                            )
                        if models.settings.deepseek_api_key:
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
                                res = await flash_llm.generate_text(
                                    TextGenerationRequest(
                                        model_id=flash_id,
                                        prompt=VIDEO_CONTACT_SHEET_PROMPT,
                                        image_urls=[sheet_media.to_data_uri()],
                                        params={"reasoning_effort": "low"},
                                    )
                                )
                                if res.text.strip():
                                    _save_caption_on_node(
                                        node, url, f"（视频三帧胶片解析）{res.text.strip()}"
                                    )
                                    return str(node.output["media_caption"]), None, True, (0, 0)
                            except Exception:
                                pass

        thumb_url = str(out.get("thumbnail_url") or "").strip()
        if thumb_url and thumb_url != url and models.settings.deepseek_api_key:
            thumb_mime = _detect_mime_type(None, url=thumb_url)
            thumb_is_external_public = _is_public_http_url(thumb_url) and not _is_local_storage_backed(
                {}, thumb_url, storage
            )
            if thumb_is_external_public and thumb_mime in DEEPSEEK_SUPPORTED_IMAGE_MIMES:
                if agent_supports_vision:
                    return None, ImageUrl(url=thumb_url), False, (0, 0)
                try:
                    flash_llm, flash_id = models.resolve_agent_llm("deepseek:deepseek-flash")
                    res = await flash_llm.generate_text(
                        TextGenerationRequest(
                            model_id=flash_id,
                            prompt=IMAGE_PERCEPTION_PROMPT,
                            image_urls=[thumb_url],
                            params={"reasoning_effort": "low"},
                        )
                    )
                    if res.text.strip():
                        _save_caption_on_node(node, url, f"（视频封面帧解析）{res.text.strip()}")
                        return str(node.output["media_caption"]), None, True, (0, 0)
                except Exception:
                    pass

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
                or thumb_media.mime_type.startswith("image/")
            ):
                norm_b, norm_m, tw, th = _normalize_image_for_deepseek_vision(
                    thumb_media.data, thumb_media.mime_type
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
                            None,
                            BinaryContent(data=norm_b, media_type=norm_m),
                            False,
                            (tw, th),
                        )
                    try:
                        flash_llm, flash_id = models.resolve_agent_llm("deepseek:deepseek-flash")
                        res = await flash_llm.generate_text(
                            TextGenerationRequest(
                                model_id=flash_id,
                                prompt=IMAGE_PERCEPTION_PROMPT,
                                image_urls=[thumb_media.to_data_uri()],
                                params={"reasoning_effort": "low"},
                            )
                        )
                        if res.text.strip():
                            _save_caption_on_node(node, url, f"（视频封面帧解析）{res.text.strip()}")
                            return str(node.output["media_caption"]), None, True, (0, 0)
                    except Exception:
                        pass
        if not models.settings.volcengine_ark_api_key:
            return (
                "（未配置火山方舟多模态 Key，暂无法直接解析该视频画面细节；"
                "请依据标题/提示词或向用户确认，勿凭空猜测画面内容）",
                None,
                False,
                (0, 0),
            )
        return None, None, False, (0, 0)

    # 3. Audio Node
    if node.node_type == "audio":
        if cached_caption:
            return cached_caption, None, False, (0, 0)

        spoken_text = str(out.get("text") or "").strip()
        if spoken_text:
            return f"音频台词/文本：{spoken_text[:500]}", None, False, (0, 0)

        if models.settings.volcengine_ark_api_key:
            try:
                aud_llm, aud_id = models.resolve_llm(models.default_spec("audio_understanding"))
                audio_urls: list[str] = []
                file_ids = []
                if is_external_public:
                    audio_urls = [url]
                else:
                    media = await load_node_media(
                        node,
                        storage,
                        max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                        db=db,
                        requester_user_id=requester_user_id,
                        preauthorized_keys=preauthorized_keys,
                    )
                    if media and media.data and media.mime_type.startswith("audio/"):
                        audio_urls = [media.to_data_uri()]
                    elif media and media.local_path and hasattr(aud_llm, "upload_media_file"):
                        fid = await aud_llm.upload_media_file(media.local_path)  # type: ignore[attr-defined]
                        file_ids = [{"type": "input_audio", "file_id": fid}]

                if audio_urls or file_ids:
                    res = await aud_llm.generate_text(
                        TextGenerationRequest(
                            model_id=aud_id,
                            prompt=AUDIO_PERCEPTION_PROMPT,
                            audio_urls=audio_urls,
                            file_ids=file_ids,
                            thinking_enabled=False,
                        )
                    )
                    if res.text.strip():
                        _save_caption_on_node(node, url, res.text)
                        return res.text.strip(), None, True, (0, 0)
            except Exception:
                pass
        else:
            return (
                "（未配置火山方舟多模态 Key，暂无法直接听写该音频文件；请依据标题或向用户确认，勿凭空猜测音频内容）",
                None,
                False,
                (0, 0),
            )
        return None, None, False, (0, 0)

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

_VIDEO_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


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


def _build_video_contact_sheet_sync(video_path: Path, ffmpeg_exe: str) -> bytes | None:
    """Extract 1~3 representative frames (`start / mid / end`) and stitch on a `#141416` strip."""
    if not video_path.is_file():
        return None
    try:
        probe = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-i", str(video_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except Exception:
        return None

    stderr = probe.stderr or ""
    dur = 0.0
    m = _VIDEO_DURATION_RE.search(stderr)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))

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
    for label, ts in deduped_specs:
        png_bytes = _extract_single_png_frame_sync(ffmpeg_exe, video_path, ts)
        if png_bytes is None and dur > 0 and label == "#3 end":
            png_bytes = _extract_single_png_frame_sync(ffmpeg_exe, video_path, dur * 0.85)
        if png_bytes is None and dur > 0 and ts > 0:
            png_bytes = _extract_single_png_frame_sync(ffmpeg_exe, video_path, dur * 0.70)
        if not png_bytes:
            continue
        try:
            with Image.open(io.BytesIO(png_bytes)) as im:
                decoded_frames.append((label, im.convert("RGB")))
        except Exception:
            continue

    if not decoded_frames:
        return None

    gap = 4
    pad = 4
    max_h = max(im.height for _, im in decoded_frames)
    total_w = sum(im.width for _, im in decoded_frames) + gap * (len(decoded_frames) - 1) + pad * 2
    total_h = max_h + pad * 2

    sheet = Image.new("RGB", (total_w, total_h), (20, 20, 22))  # #141416
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    x_cursor = pad
    for label, frame_img in decoded_frames:
        y_top = pad + (max_h - frame_img.height) // 2
        sheet.paste(frame_img, (x_cursor, y_top))
        badge_w = max(52, len(label) * 6 + 10)
        bx0, by0 = x_cursor + 6, y_top + 6
        draw.rectangle([bx0, by0, bx0 + badge_w, by0 + 16], fill=(20, 20, 22))
        draw.text((bx0 + 5, by0 + 3), label, fill=(244, 244, 246), font=font)
        x_cursor += frame_img.width + gap

    out_buf = io.BytesIO()
    sheet.save(out_buf, format="PNG")
    return out_buf.getvalue()


def select_referenced_media_nodes(
    *,
    all_nodes: list[CanvasNode],
    selected_node_ids: list[str],
    prompt_text: str = "",
) -> list[CanvasNode]:
    """Identify media nodes referenced via selection, `@title` / `[title]` mention, or uploaded context."""
    sel_set = set(selected_node_ids)
    picked: list[CanvasNode] = []
    seen: set[str] = set()

    for n in all_nodes:
        if n.node_type not in ("image", "video", "audio"):
            continue
        if not (n.output or {}).get("url"):
            continue
        title = (n.title or "").strip()
        explicit_mention = bool(title and (f"@{title}" in prompt_text or f"[{title}]" in prompt_text))
        # Avoid false-matching generic default titles like "图片" / "视频" on ordinary prose
        prose_mention = bool(
            title
            and len(title) >= 3
            and title.lower() not in DEFAULT_GENERIC_TITLES
            and title in prompt_text
        )
        if n.id in sel_set or explicit_mention or prose_mention:
            picked.append(n)
            seen.add(n.id)

    # Only fall back to unreferenced uploaded media when the user did NOT explicitly select canvas nodes
    if not picked and not sel_set:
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

    return picked[:MAX_FLASH_INLINE_IMAGES]


async def perceive_media_nodes_for_agent(
    *,
    db: AsyncSession,
    nodes: list[CanvasNode],
    models: ModelRegistry,
    storage: StorageProvider,
    agent_model_spec: str | None = None,
    requester_user_id: str | None = None,
    aliases: AliasRegistry | None = None,
) -> PerceptionBundle:
    """Run multimodal perception + DB caching across referenced media nodes for DeepSeek Agents."""
    media_nodes = [
        n
        for n in nodes
        if n.node_type in ("image", "video", "audio") and (n.output or {}).get("url")
    ][:MAX_FLASH_INLINE_IMAGES]
    if not media_nodes:
        return PerceptionBundle()

    llm_provider, model_id = models.resolve_agent_llm(agent_model_spec)
    agent_supports_vision = llm_provider.provider_name == "deepseek" and model_id == "deepseek-flash"

    # Note: pass `db=None` inside concurrent `gather` tasks to avoid concurrent reads on one AsyncSession;
    # pre-authorize any `users/...` and `canvas/...` local object_keys sequentially before `gather`!
    authorized_nodes: list[CanvasNode] = []
    preauthorized_by_node: dict[str, set[str]] = {}
    for n in media_nodes:
        out = dict(n.output or {})
        url = str(out.get("url") or "").strip()
        obj_key = _extract_local_object_key(out, url, storage)
        node_keys: set[str] = set()
        if obj_key:
            if not await _is_local_object_key_authorized(
                obj_key, node=n, db=db, requester_user_id=requester_user_id
            ):
                continue
            node_keys.add(obj_key.replace("\\", "/").lstrip("/"))
        thumb_url = str(out.get("thumbnail_url") or "").strip()
        if thumb_url:
            thumb_key = _extract_local_object_key({}, thumb_url, storage)
            if thumb_key and await _is_local_object_key_authorized(
                thumb_key, node=n, db=db, requester_user_id=requester_user_id
            ):
                node_keys.add(thumb_key.replace("\\", "/").lstrip("/"))
        preauthorized_by_node[n.id] = node_keys
        authorized_nodes.append(n)

    if not authorized_nodes:
        return PerceptionBundle()

    outcomes = await asyncio.gather(
        *[
            _perceive_single_node(
                n,
                models=models,
                storage=storage,
                agent_supports_vision=agent_supports_vision,
                db=None,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_by_node.get(n.id),
            )
            for n in authorized_nodes
        ]
    )

    lines: list[str] = []
    binary_images: list[BinaryContent | ImageUrl] = []
    mutated: list[CanvasNode] = []
    label_map = {"image": "图像", "video": "视频", "audio": "音频"}

    for node, (caption, bin_img, changed, dims) in zip(authorized_nodes, outcomes, strict=False):
        kind_label = label_map.get(node.node_type, node.node_type)
        ref_tok = aliases.alias_of(node.id) if aliases is not None else node.id
        if changed:
            mutated.append(node)
        if bin_img is not None and len(binary_images) < MAX_FLASH_INLINE_IMAGES:
            binary_images.append(bin_img)
            tw, th = dims
            dim_note = ""
            if tw > 0 and th > 0:
                vis_tokens = deepseek_image_tokens(tw, th)
                dim_note = f" ({tw}x{th}, ~{vis_tokens} vision tokens)"
            lines.append(
                f"- {ref_tok} ({kind_label})「{node.title or '未命名'}」：已直接附带原图视觉输入{dim_note}"
                + (f"；补充解析：<media_caption>{caption}</media_caption>" if caption else "")
            )
        elif caption:
            lines.append(
                f"- {ref_tok} ({kind_label})「{node.title or '未命名'}」"
                f"内容解析：<media_caption>{caption}</media_caption>"
            )

    if mutated:
        await db.commit()

    context_block = "被引用媒体节点的多模态内容解析:\n" + "\n".join(lines) if lines else ""
    return PerceptionBundle(
        context_block=context_block,
        binary_images=binary_images,
        mutated_nodes=mutated,
    )
