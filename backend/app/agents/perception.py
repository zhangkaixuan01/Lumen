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
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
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
    summary = (getattr(node, "summary", None) or "").strip()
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
        raw = base64.b64decode(payload, validate=False)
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
) -> LoadedMedia | None:
    """Load media bytes (or local file handle for large videos) from data URI, StorageProvider, or HTTP."""
    out = dict(node.output or {})
    url = (target_url or str(out.get("url") or "")).strip()
    if not url:
        return None
    if url.startswith("data:"):
        return _decode_data_uri_media(url, max_inline_bytes=max_inline_bytes)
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


async def _load_Standalone_url_media(
    url: str,
    storage: StorageProvider | None,
    *,
    node: CanvasNode | None = None,
    max_inline_bytes: int = MAX_IMAGE_INLINE_BYTES,
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
) -> LoadedMedia | None:
    """Load an image/media URL (from `crop_url` or `@Character` ref) supporting data URIs, local storage & safe HTTP."""
    clean_u = (url or "").strip()
    if not clean_u:
        return None
    if clean_u.startswith("data:"):
        return _decode_data_uri_media(clean_u, max_inline_bytes=max_inline_bytes)
    if node is not None and storage is not None:
        return await load_node_media(
            node,
            storage,
            target_url=clean_u,
            max_inline_bytes=max_inline_bytes,
            db=db,
            requester_user_id=requester_user_id,
            preauthorized_keys=preauthorized_keys,
        )
    if isinstance(storage, LocalStorageProvider):
        obj_key = _extract_local_object_key({}, clean_u, storage)
        if obj_key:
            norm_k = obj_key.replace("\\", "/").lstrip("/")
            if ".." in norm_k.split("/"):
                return None
            if norm_k.startswith("users/"):
                parts = norm_k.split("/")
                owner_uid = parts[1] if len(parts) >= 3 else ""
                if not (requester_user_id and owner_uid == requester_user_id):
                    return None
            elif norm_k.startswith("canvas/"):
                parts = norm_k.split("/")
                cid = parts[1] if len(parts) >= 2 else ""
                if not (db is not None and requester_user_id and cid):
                    return None
                target_cvs = await db.get(Canvas, cid)
                if not await has_canvas_access(db, target_cvs, requester_user_id):
                    return None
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
    if clean_u.startswith(("http://", "https://")):
        try:
            return await _safe_fetch_http_media(
                clean_u, hint_mime="", max_inline_bytes=max_inline_bytes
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
    explicit_set = {
        str(cid).strip() for cid in (explicit_character_ids or ()) if str(cid or "").strip()
    }
    if not text and not explicit_set:
        return []
    valid_cards = [
        c
        for c in character_cards
        if isinstance(c, dict)
        and (str(c.get("name") or "").strip() or str(c.get("id") or "").strip())
    ]
    valid_cards.sort(
        key=lambda c: (
            0 if str(c.get("id") or "").strip() in explicit_set else 1,
            -len(str(c.get("name") or "").strip()),
        )
    )
    text_low = (text or "").lower()
    ref_urls: list[str] = []
    for card in valid_cards:
        cid = str(card.get("id") or "").strip()
        cname = str(card.get("name") or "").strip().lstrip("@").strip()
        cname_low = cname.lower()
        esc_name = re.escape(cname_low) if cname_low else ""
        has_explicit_delim = bool(
            cname_low
            and (
                bool(re.search(rf"@{esc_name}(?![0-9a-z_])", text_low))
                or f"[{cname_low}]" in text_low
                or f"「{cname_low}」" in text_low
                or f"【{cname_low}】" in text_low
            )
        )
        has_bare_prose_hit = bool(
            len(cname) >= 3
            and esc_name
            and re.search(rf"(?<![0-9a-z_]){esc_name}(?![0-9a-z_])", text_low)
        )
        if (cid and cid in explicit_set) or has_explicit_delim or has_bare_prose_hit:
            for u in list(card.get("reference_image_urls") or []):
                us = str(u or "").strip()
                if us and us not in ref_urls:
                    ref_urls.append(us)
            av = str(card.get("avatar_url") or "").strip()
            if av and av not in ref_urls:
                ref_urls.append(av)
    return ref_urls[:4]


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
    db: AsyncSession | None = None,
    requester_user_id: str | None = None,
    preauthorized_keys: set[str] | None = None,
) -> str:
    """Targeted VLM Q&A helper supporting `question` + optional `@Character` reference anchor comparison."""
    clean_q = (question or "").strip() or IMAGE_PERCEPTION_PROMPT
    merged_refs: list[str] = list(dict.fromkeys(str(u).strip() for u in reference_image_urls if str(u).strip()))
    for auto_u in extract_mentioned_character_ref_urls(
        clean_q, character_cards, explicit_character_ids=explicit_character_ids
    ):
        if auto_u not in merged_refs:
            merged_refs.append(auto_u)

    async def _prepare_vlm_image_input(raw_u: str) -> str | None:
        u = raw_u.strip()
        if not u:
            return None
        if u.startswith("data:image/"):
            return u
        is_ext = _is_public_http_url(u) and not _is_local_storage_backed({}, u, storage)
        if is_ext and _detect_mime_type(None, url=u) in DEEPSEEK_SUPPORTED_IMAGE_MIMES and len(u) <= 8192:
            return u
        loaded = await _load_Standalone_url_media(
            u,
            storage,
            node=node,
            max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
            db=db,
            requester_user_id=requester_user_id,
            preauthorized_keys=preauthorized_keys,
        )
        if loaded and loaded.data and (
            loaded.mime_type in DEEPSEEK_SUPPORTED_IMAGE_MIMES or loaded.mime_type.startswith("image/")
        ):
            nb, nm, _, _ = _normalize_image_for_deepseek_vision(loaded.data, loaded.mime_type)
            if nm in DEEPSEEK_SUPPORTED_IMAGE_MIMES and len(nb) <= MAX_DEEPSEEK_VISION_BYTES:
                return LoadedMedia(mime_type=nm, url=u, size=len(nb), data=nb).to_data_uri()
        return None

    prepared_main: list[str] = []
    for u in list(image_urls)[:4]:
        pu = await _prepare_vlm_image_input(u)
        if pu:
            prepared_main.append(pu)

    prepared_refs: list[str] = []
    for ru in merged_refs[:3]:
        pru = await _prepare_vlm_image_input(ru)
        if pru:
            prepared_refs.append(pru)

    if prepared_refs:
        qa_prompt = (
            f"导演审片提问：{clean_q}\n"
            f"输入说明：前 {len(prepared_main)} 张为待审阅目标画面，"
            f"后 {len(prepared_refs)} 张为 @角色/资产 标准参考锚点图。\n"
            "请严格逐项对比人物五官脸型、发型服饰、关键道具、构图光影及文字/手部细节，"
            "客观指出一致之处与具体偏差瑕疵，切勿敷衍或猜测。控制在 320 字以内。"
        )
    else:
        qa_prompt = (
            f"导演审片提问：{clean_q}\n"
            "请仔细观察画面细节（主体特征、局部圈选细节、五官手部、文字、构图光影与崩坏瑕疵），"
            "针对上述问题给出准确、客观的回答，切勿凭空猜测。控制在 300 字以内。"
        )

    all_imgs = [*prepared_main, *prepared_refs]
    if all_imgs and models.settings.deepseek_api_key:
        try:
            flash_llm, flash_id = models.resolve_agent_llm("deepseek:deepseek-flash")
            res = await flash_llm.generate_text(
                TextGenerationRequest(
                    model_id=flash_id,
                    prompt=qa_prompt,
                    image_urls=all_imgs,
                    params={"reasoning_effort": "low"},
                )
            )
            if res.text.strip():
                return res.text.strip()
        except Exception:
            pass

    if (all_imgs or video_urls) and models.settings.volcengine_ark_api_key:
        try:
            vlm_provider, vlm_id = models.resolve_llm(models.default_spec("vlm"))
            res = await vlm_provider.generate_text(
                TextGenerationRequest(
                    model_id=vlm_id,
                    prompt=qa_prompt,
                    image_urls=all_imgs,
                    video_urls=list(video_urls)[:1],
                    video_fps=1.0,
                    thinking_enabled=False,
                )
            )
            if res.text.strip():
                return res.text.strip()
        except Exception:
            pass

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
    target_url: str | None = None,
    effective_meta: dict[str, Any] | None = None,
    is_historical_version: bool = False,
    question: str | None = None,
    character_cards: Sequence[dict[str, Any]] | None = None,
    explicit_character_ids: Sequence[str] | None = None,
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

    hint_mime = _detect_mime_type(None, hint_mime=str(out.get("mime_type") or ""), url=url)
    is_public = _is_public_http_url(url)
    is_local_backed = _is_local_storage_backed(out, url, storage)
    is_external_public = is_public and not is_local_backed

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

        if (
            not bypass_cache
            and is_external_public
            and hint_mime in DEEPSEEK_SUPPORTED_IMAGE_MIMES
            and len(url) <= 8192
        ):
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
                        if can_persist_caption:
                            _save_caption_on_node(node, url, res.text)
                        return res.text.strip(), None, can_persist_caption, (0, 0)
                except Exception:
                    pass
            return None, None, False, (0, 0)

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
        elif (
            bypass_cache
            and agent_supports_vision
            and is_external_public
            and hint_mime in DEEPSEEK_SUPPORTED_IMAGE_MIMES
            and len(url) <= 8192
        ):
            binary_img = ImageUrl(url=url)

        if agent_supports_vision:
            q_note = (
                f"请直接结合高清原图核查问题：{clean_question}"
                if bypass_cache
                else (cached_caption or None)
            )
            return q_note, binary_img, False, img_dims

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
                        if can_persist_caption:
                            _save_caption_on_node(node, url, res.text)
                        return res.text.strip(), None, can_persist_caption, (0, 0)
                except Exception:
                    pass
        return None, None, False, (0, 0)

    # 2. Video Node
    if node.node_type == "video":
        # Vision-capable Agent (`deepseek-flash`): extract real FFmpeg 3-frame contact sheet FIRST
        # instead of short-circuiting to text-only Ark VLM summary or stale cached_caption!
        if agent_supports_vision:
            v_media_vis = await load_node_media(
                node,
                storage,
                target_url=url,
                max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                db=db,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_keys,
            )
            if (
                v_media_vis is not None
                and v_media_vis.mime_type != "image/svg+xml"
                and (v_media_vis.local_path is not None or v_media_vis.data)
            ):
                vis_sheet_bytes: bytes | None = None
                probed_dur: float | None = None
                try:
                    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                    if v_media_vis.local_path is not None and v_media_vis.local_path.is_file():
                        tl_info = await asyncio.to_thread(
                            probe_media_timeline_sync, v_media_vis.local_path, ffmpeg_exe
                        )
                        probed_dur = tl_info.get("duration_sec")
                        vis_sheet_bytes = await asyncio.to_thread(
                            _build_video_contact_sheet_sync, v_media_vis.local_path, ffmpeg_exe
                        )
                    elif v_media_vis.data:
                        raw_vid_b = v_media_vis.data

                        def _extract_vis_sheet_and_dur() -> tuple[bytes | None, float | None]:
                            with tempfile.TemporaryDirectory(prefix="lumen_vcs_") as td:
                                vp = Path(td) / "clip.mp4"
                                vp.write_bytes(raw_vid_b)
                                tl = probe_media_timeline_sync(vp, ffmpeg_exe)
                                return _build_video_contact_sheet_sync(vp, ffmpeg_exe), tl.get(
                                    "duration_sec"
                                )

                        vis_sheet_bytes, probed_dur = await asyncio.to_thread(
                            _extract_vis_sheet_and_dur
                        )
                except Exception:
                    vis_sheet_bytes = None

                if vis_sheet_bytes:
                    norm_b, norm_m, tw, th = _normalize_image_for_deepseek_vision(
                        vis_sheet_bytes, "image/png"
                    )
                    if (
                        norm_m in DEEPSEEK_SUPPORTED_IMAGE_MIMES
                        and len(norm_b) <= MAX_DEEPSEEK_VISION_BYTES
                    ):
                        eff_dur = probed_dur or out.get("duration") or cfg_params.get("duration")
                        dur_tag = f"时长:{eff_dur}s · " if eff_dur else ""
                        if bypass_cache:
                            meta_note = f"（{dur_tag}已提取视频首/中/尾三帧胶片条，请核查：{clean_question}）"
                        elif cached_caption:
                            meta_note = f"（{dur_tag}视频首/中/尾三帧胶片条）{cached_caption}"
                        else:
                            meta_note = f"（{dur_tag}已提取视频首/中/尾三帧胶片条供视觉审片）"
                        return (
                            meta_note,
                            BinaryContent(data=norm_b, media_type=norm_m),
                            False,
                            (tw, th),
                        )

        if bypass_cache and not agent_supports_vision:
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
                nb, nm, _, _ = _normalize_image_for_deepseek_vision(kf_sheet, "image/png")
                kf_uris.append(LoadedMedia(mime_type=nm, url=url, size=len(nb), data=nb).to_data_uri())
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
            if vlm_ans:
                return f"针对「{clean_question[:80]}」的视频审阅：{vlm_ans}", None, False, (0, 0)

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
                        target_url=url,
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
                        if can_persist_caption:
                            _save_caption_on_node(node, url, res.text)
                        return res.text.strip(), None, can_persist_caption, (0, 0)
            except Exception:
                pass

        # Fallback #1: 3-frame FFmpeg contact sheet (`#1 start / #2 mid / #3 end`) for non-vision models
        if models.settings.deepseek_api_key and not agent_supports_vision:
            v_media = await load_node_media(
                node,
                storage,
                target_url=url,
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
                                cap_txt = f"（视频三帧胶片解析）{res.text.strip()}"
                                if can_persist_caption:
                                    _save_caption_on_node(node, url, cap_txt)
                                return cap_txt, None, can_persist_caption, (0, 0)
                        except Exception:
                            pass

        thumb_url = str(out.get("thumbnail_url") or "").strip()
        if thumb_url and thumb_url != url and (models.settings.deepseek_api_key or agent_supports_vision):
            thumb_mime = _detect_mime_type(None, url=thumb_url)
            thumb_is_external_public = _is_public_http_url(thumb_url) and not _is_local_storage_backed(
                {}, thumb_url, storage
            )
            if thumb_is_external_public and thumb_mime in DEEPSEEK_SUPPORTED_IMAGE_MIMES:
                if agent_supports_vision:
                    return (cached_caption or None), ImageUrl(url=thumb_url), False, (0, 0)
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
                        cap_txt = f"（视频封面帧解析）{res.text.strip()}"
                        if can_persist_caption:
                            _save_caption_on_node(node, url, cap_txt)
                        return cap_txt, None, can_persist_caption, (0, 0)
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
                            cached_caption or None,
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
                            cap_txt = f"（视频封面帧解析）{res.text.strip()}"
                            if can_persist_caption:
                                _save_caption_on_node(node, url, cap_txt)
                            return cap_txt, None, can_persist_caption, (0, 0)
                    except Exception:
                        pass
        if cached_caption:
            return cached_caption, None, False, (0, 0)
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
        purpose = str(out.get("purpose") or cfg_params.get("purpose") or "").strip().lower()
        is_music_or_sfx = purpose in ("music", "sfx", "bgm")
        raw_dur = out.get("duration") if out.get("duration") is not None else cfg_params.get("duration")
        dur_sec: float | None = None
        if raw_dur is not None:
            try:
                cand_dur = float(raw_dur)
                if 0 < cand_dur <= 300:
                    dur_sec = cand_dur
            except (TypeError, ValueError):
                dur_sec = None

        aud_media: LoadedMedia | None = None
        if dur_sec is None:
            aud_media = await load_node_media(
                node,
                storage,
                target_url=url,
                max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
                db=db,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_keys,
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
                    if ms_val > 300:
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

        if models.settings.volcengine_ark_api_key:
            try:
                aud_llm, aud_id = models.resolve_llm(models.default_spec("audio_understanding"))
                audio_urls: list[str] = []
                file_ids = []
                if is_external_public:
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
                        )
                    if aud_media and aud_media.data and aud_media.mime_type.startswith("audio/"):
                        audio_urls = [aud_media.to_data_uri()]
                    elif aud_media and aud_media.local_path and hasattr(aud_llm, "upload_media_file"):
                        fid = await aud_llm.upload_media_file(aud_media.local_path)  # type: ignore[attr-defined]
                        file_ids = [{"type": "input_audio", "file_id": fid}]

                if audio_urls or file_ids:
                    aud_prompt = (
                        f"听觉核查问题：{clean_question}\n{AUDIO_PERCEPTION_PROMPT}"
                        if bypass_cache
                        else AUDIO_PERCEPTION_PROMPT
                    )
                    res = await aud_llm.generate_text(
                        TextGenerationRequest(
                            model_id=aud_id,
                            prompt=aud_prompt,
                            audio_urls=audio_urls,
                            file_ids=file_ids,
                            thinking_enabled=False,
                        )
                    )
                    if res.text.strip():
                        ac_txt = res.text.strip()
                        if can_persist_caption:
                            _save_caption_on_node(node, url, ac_txt)
                        out_parts = [*meta_bits]
                        if not is_music_or_sfx and spoken_text and spoken_text[:40] not in ac_txt:
                            out_parts.append(f"台词:{spoken_text[:300]}")
                        out_parts.append(ac_txt)
                        return " | ".join(out_parts), None, can_persist_caption, (0, 0)
            except Exception:
                pass

        if not is_music_or_sfx and spoken_text:
            return (
                " | ".join([*meta_bits, f"音频台词/文本：{spoken_text[:500]}"]),
                None,
                False,
                (0, 0),
            )
        if is_music_or_sfx and spoken_text:
            meta_bits.append(f"生成描述:{spoken_text[:200]}")

        if not models.settings.volcengine_ark_api_key:
            fallback_notice = (
                "（未配置火山方舟多模态 Key，暂无法直接听写该音频文件；请依据标题或向用户确认，勿凭空猜测音频内容）"
            )
            return (
                " | ".join([*meta_bits, fallback_notice]) if meta_bits else fallback_notice,
                None,
                False,
                (0, 0),
            )
        return (" | ".join(meta_bits) if meta_bits else None), None, False, (0, 0)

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
) -> dict[str, Any]:
    """Load node media and probe exact FFmpeg duration & audio/video stream metadata."""
    media = await load_node_media(
        node,
        storage,
        target_url=target_url,
        max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
        db=db,
        requester_user_id=requester_user_id,
    )
    if media is None or (media.local_path is None and not media.data):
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


def _build_video_contact_sheet_sync(video_path: Path, ffmpeg_exe: str) -> bytes | None:
    """Extract 1~3 representative frames (`start / mid / end`) and stitch on a `#141416` strip."""
    if not video_path.is_file():
        return None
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

    return _stitch_labeled_frames_sheet(decoded_frames, max_cols=3)


def _build_video_keyframes_sheet_sync(
    video_path: Path,
    ffmpeg_exe: str,
    num_frames: int = 5,
) -> bytes | None:
    """Extract `num_frames` (4~6) timestamped frames into a high-density grid contact sheet."""
    if not video_path.is_file():
        return None
    n_clamped = max(2, min(8, int(num_frames or 5)))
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
    for idx_f, ts in specs:
        png_b = _extract_single_png_frame_sync(ffmpeg_exe, video_path, ts)
        if png_b is None and dur > 0 and ts > dur * 0.80:
            png_b = _extract_single_png_frame_sync(ffmpeg_exe, video_path, dur * 0.82)
        if not png_b:
            continue
        try:
            with Image.open(io.BytesIO(png_b)) as im:
                decoded.append((f"#{idx_f} {ts:.1f}s", im.convert("RGB")))
        except Exception:
            continue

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
) -> bytes | None:
    """Reusable async helper extracting a 4~6 frame timestamped contact sheet PNG from `video_url`."""
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None

    if isinstance(video_url, Path):
        if video_url.is_file():
            return await asyncio.to_thread(
                _build_video_keyframes_sheet_sync, video_url, ffmpeg_exe, num_frames
            )
        return None

    clean_u = str(video_url or "").strip()
    if not clean_u:
        return None

    if not clean_u.startswith(("http://", "https://", "data:", "/static/")):
        cand_p = Path(clean_u)
        if cand_p.is_file() and storage is None and node is None:
            return await asyncio.to_thread(
                _build_video_keyframes_sheet_sync, cand_p, ffmpeg_exe, num_frames
            )

    v_media = await _load_Standalone_url_media(
        clean_u,
        storage,
        node=node,
        max_inline_bytes=MAX_MEDIA_INLINE_BYTES,
        db=db,
        requester_user_id=requester_user_id,
        preauthorized_keys=preauthorized_keys,
    )
    if v_media is None or v_media.mime_type == "image/svg+xml":
        return None
    if v_media.local_path is not None and v_media.local_path.is_file():
        return await asyncio.to_thread(
            _build_video_keyframes_sheet_sync, v_media.local_path, ffmpeg_exe, num_frames
        )
    if v_media.data:
        raw_b = v_media.data

        def _write_and_build() -> bytes | None:
            with tempfile.TemporaryDirectory(prefix="lumen_kfs_") as td:
                vp = Path(td) / "clip.mp4"
                vp.write_bytes(raw_b)
                return _build_video_keyframes_sheet_sync(vp, ffmpeg_exe, num_frames)

        return await asyncio.to_thread(_write_and_build)
    return None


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
    """Find non-overlapping `@Title` / `[Title]` (or prose `Title`) spans with strict right-boundary check."""
    if not prompt_text or not title:
        return []
    hits: list[tuple[int, int]] = []
    last_ch = title[-1]
    ends_alnum = last_ch.isascii() and (last_ch.isalnum() or last_ch == "_")
    ends_cjk_num = last_ch in _CJK_NUMERALS

    def _right_boundary_ok(end_pos: int) -> bool:
        if end_pos >= len(prompt_text):
            return True
        nxt = prompt_text[end_pos]
        if nxt.isascii() and (nxt.isalnum() or nxt == "_"):
            return False
        if ends_alnum and nxt in _CJK_NUMERALS:
            return False
        if ends_cjk_num and nxt in _CJK_NUMERALS:
            return False
        return True

    # 1. Bracketed `[Title]` (exact right bracket boundary)
    br_pat = f"[{title}]"
    idx = prompt_text.find(br_pat)
    while idx >= 0:
        end_i = idx + len(br_pat)
        if not any(claimed_mask[idx:end_i]):
            hits.append((idx, end_i))
        idx = prompt_text.find(br_pat, idx + 1)

    # 2. `@Title` mention with right-boundary check (so `@分镜10` never false-matches `@分镜1`)
    at_pat = f"@{title}"
    idx = prompt_text.find(at_pat)
    while idx >= 0:
        end_i = idx + len(at_pat)
        if _right_boundary_ok(end_i) and not any(claimed_mask[idx:end_i]):
            hits.append((idx, end_i))
        idx = prompt_text.find(at_pat, idx + 1)

    # 3. Prose mention (`len >= 3` and non-generic) with right & left alnum boundary check
    if allow_prose:
        idx = prompt_text.find(title)
        while idx >= 0:
            end_i = idx + len(title)
            left_ok = True
            if idx > 0 and title[0].isascii() and (title[0].isalnum() or title[0] == "_"):
                prev = prompt_text[idx - 1]
                if prev.isascii() and (prev.isalnum() or prev == "_"):
                    left_ok = False
            if left_ok and _right_boundary_ok(end_i) and not any(claimed_mask[idx:end_i]):
                hits.append((idx, end_i))
            idx = prompt_text.find(title, idx + 1)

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
    sel_set = set(selected_node_ids)
    for ann in list(eff_anns or []):
        if isinstance(ann, dict) and ann.get("node_id"):
            sel_set.add(str(ann["node_id"]))

    # Longest-first `@Title` / `[Title]` / prose span matching across all canvas nodes
    # so `@分镜10` claims its span first and NEVER false-matches `@分镜1`!
    mentioned_ids: set[str] = set()
    if prompt_text:
        claimed_mask = [False] * len(prompt_text)
        nodes_longest_first = sorted(
            all_nodes,
            key=lambda item: len((item.title or "").strip()),
            reverse=True,
        )
        for nd in nodes_longest_first:
            title = (nd.title or "").strip()
            if not title:
                continue
            allow_prose = (
                len(title) >= 3 and title.lower() not in DEFAULT_GENERIC_TITLES
            )
            spans = _find_title_mention_spans(
                prompt_text,
                title,
                claimed_mask=claimed_mask,
                allow_prose=allow_prose,
            )
            if spans:
                for s_i, e_i in spans:
                    for k in range(s_i, min(e_i, len(claimed_mask))):
                        claimed_mask[k] = True
                mentioned_ids.add(nd.id)

    picked: list[CanvasNode] = []
    seen: set[str] = set()
    for n in all_nodes:
        if n.node_type not in ("image", "video", "audio"):
            continue
        if not (n.output or {}).get("url"):
            continue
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
    spatial_annotations: Sequence[dict[str, Any]] | None = None,
    version: int | None = None,
    question: str | None = None,
    character_cards: Sequence[dict[str, Any]] | None = None,
    explicit_character_ids: Sequence[str] | None = None,
    deps: Any = None,
) -> PerceptionBundle:
    """Run multimodal perception + DB caching across referenced media nodes & spatial `crop_url` zooms."""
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

    # Hydrate live `source_node_ids` for character cards when `db` and `canvas_id` are available
    inferred_canvas_id = (
        (nodes[0].canvas_id if nodes else "")
        or str(getattr(deps, "canvas_id", "") or "").strip()
    )
    if eff_cards and db is not None and inferred_canvas_id and (question or explicit_cid_set):
        try:
            from app.agents.character_cards import resolve_character_card_live_urls

            hydrated_cards: list[dict[str, Any]] = []
            for raw_card in eff_cards:
                if not isinstance(raw_card, dict):
                    continue
                c_copy = dict(raw_card)
                if c_copy.get("source_node_ids"):
                    live_urls = await resolve_character_card_live_urls(
                        db, inferred_canvas_id, c_copy
                    )
                    if live_urls:
                        c_copy["reference_image_urls"] = live_urls
                        if not c_copy.get("avatar_url"):
                            c_copy["avatar_url"] = live_urls[0]
                hydrated_cards.append(c_copy)
            eff_cards = hydrated_cards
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
        if not isinstance(a, dict) or not str(a.get("crop_url") or "").strip():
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
            elif is_initial_turn_perception:
                crop_anns.append(a)
        else:
            crop_anns.append(a)

    candidate_nodes: list[tuple[CanvasNode, str, dict[str, Any], bool]] = []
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
        candidate_nodes.append((n, v_url, eff_meta, is_hist))
        if len(candidate_nodes) >= MAX_FLASH_INLINE_IMAGES:
            break

    if not candidate_nodes and not crop_anns and not missing_version_lines:
        return PerceptionBundle()

    llm_provider, model_id = models.resolve_agent_llm(agent_model_spec)
    agent_supports_vision = llm_provider.provider_name == "deepseek" and model_id == "deepseek-flash"

    # Pre-authorize local `object_key`s sequentially before `gather` to avoid concurrent AsyncSession reads!
    authorized_entries: list[tuple[CanvasNode, str, dict[str, Any], bool]] = []
    preauthorized_by_node: dict[str, set[str]] = {}
    node_by_id: dict[str, CanvasNode] = {n.id: n for n in nodes}
    for n, v_url, eff_meta, is_hist in candidate_nodes:
        obj_key = _extract_local_object_key(eff_meta if not is_hist else {}, v_url, storage)
        node_keys: set[str] = set()
        if obj_key:
            if not await _is_local_object_key_authorized(
                obj_key, node=n, db=db, requester_user_id=requester_user_id
            ):
                continue
            node_keys.add(obj_key.replace("\\", "/").lstrip("/"))
        thumb_url = str(eff_meta.get("thumbnail_url") or "").strip()
        if thumb_url:
            thumb_key = _extract_local_object_key({}, thumb_url, storage)
            if thumb_key and await _is_local_object_key_authorized(
                thumb_key, node=n, db=db, requester_user_id=requester_user_id
            ):
                node_keys.add(thumb_key.replace("\\", "/").lstrip("/"))
        preauthorized_by_node[n.id] = node_keys
        authorized_entries.append((n, v_url, eff_meta, is_hist))

    outcomes = (
        await asyncio.gather(
            *[
                _perceive_single_node(
                    n,
                    models=models,
                    storage=storage,
                    agent_supports_vision=agent_supports_vision,
                    db=None,
                    requester_user_id=requester_user_id,
                    preauthorized_keys=preauthorized_by_node.get(n.id),
                    target_url=v_url,
                    effective_meta=eff_meta,
                    is_historical_version=is_hist,
                    question=question,
                    character_cards=eff_cards,
                    explicit_character_ids=eff_explicit_cids,
                )
                for n, v_url, eff_meta, is_hist in authorized_entries
            ]
        )
        if authorized_entries
        else []
    )

    lines: list[str] = list(missing_version_lines)
    binary_images: list[BinaryContent | ImageUrl] = []
    mutated: list[CanvasNode] = []
    label_map = {"image": "图像", "video": "视频", "audio": "音频"}

    for (node, _v_url, _eff_meta, _is_hist), (caption, bin_img, changed, dims) in zip(
        authorized_entries, outcomes, strict=False
    ):
        kind_label = label_map.get(node.node_type, node.node_type)
        ref_tok = aliases.alias_of(node.id) if aliases is not None else node.id
        ver_tag = f" [v{version}]" if version is not None else ""
        if changed:
            mutated.append(node)
        anchor_badge = " [角色定妆参考锚点]" if node.id in explicit_anchor_node_ids else ""
        if bin_img is not None and len(binary_images) < MAX_FLASH_INLINE_IMAGES:
            binary_images.append(bin_img)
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

    # `@Character` reference image injection for vision models on `question` or `explicit_character_ids`
    if (
        (question or eff_explicit_cids)
        and agent_supports_vision
        and eff_cards
        and len(binary_images) < MAX_FLASH_INLINE_IMAGES
    ):
        already_perceived_urls = {v_u for _, v_u, _, _ in authorized_entries}
        for ref_u in extract_mentioned_character_ref_urls(
            question or "", eff_cards, explicit_character_ids=eff_explicit_cids
        )[:2]:
            if not question and ref_u in already_perceived_urls:
                continue
            if len(binary_images) >= MAX_FLASH_INLINE_IMAGES:
                break
            ref_loaded = await _load_Standalone_url_media(
                ref_u,
                storage,
                max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
                db=db,
                requester_user_id=requester_user_id,
            )
            if ref_loaded and ref_loaded.data and ref_loaded.mime_type.startswith("image/"):
                rnb, rnm, rtw, rth = _normalize_image_for_deepseek_vision(
                    ref_loaded.data, ref_loaded.mime_type
                )
                if rnm in DEEPSEEK_SUPPORTED_IMAGE_MIMES and len(rnb) <= MAX_DEEPSEEK_VISION_BYTES:
                    binary_images.append(BinaryContent(data=rnb, media_type=rnm))
                    lines.append(f"- [角色标准定妆参考锚点图] 已附带用于对比核查 ({rtw}x{rth})")

    # `crop_url` Local High-Res Zoom (`#05`): inject dedicated zoom BinaryContent alongside full image
    # (or send both full image + crop to VLM Q&A for `v4-pro`)!
    for crop_ann in crop_anns[:4]:
        crop_u = str(crop_ann.get("crop_url") or "").strip()
        if not crop_u:
            continue
        raw_ann_nid = str(crop_ann.get("target_node_id") or crop_ann.get("node_id") or "").strip()
        ann_nid = (
            (aliases.resolve(raw_ann_nid) or raw_ann_nid)
            if (aliases is not None and raw_ann_nid)
            else raw_ann_nid
        )
        ann_nd = node_by_id.get(ann_nid)
        if ann_nd is None and ann_nid and db is not None:
            ann_nd = await db.get(CanvasNode, ann_nid)
            if ann_nd is not None:
                node_by_id[ann_nid] = ann_nd
        ref_lbl = (
            aliases.alias_of(ann_nid)
            if (aliases is not None and ann_nid)
            else (ann_nid or "画布区域")
        )
        ann_note = str(
            crop_ann.get("note") or crop_ann.get("comment") or crop_ann.get("label") or ""
        ).strip()
        crop_media = await _load_Standalone_url_media(
            crop_u,
            storage,
            node=ann_nd,
            max_inline_bytes=MAX_IMAGE_INLINE_BYTES,
            db=db,
            requester_user_id=requester_user_id,
            preauthorized_keys=preauthorized_by_node.get(ann_nid),
        )
        if crop_media is None or not crop_media.data or not crop_media.mime_type.startswith("image/"):
            continue
        cnb, cnm, ctw, cth = _normalize_image_for_deepseek_vision(
            crop_media.data, crop_media.mime_type
        )
        if cnm not in DEEPSEEK_SUPPORTED_IMAGE_MIMES or len(cnb) > MAX_DEEPSEEK_VISION_BYTES:
            continue

        if agent_supports_vision:
            if len(binary_images) < MAX_FLASH_INLINE_IMAGES:
                binary_images.append(BinaryContent(data=cnb, media_type=cnm))
                note_sfx = f"（圈选标注说明：{ann_note[:120]}）" if ann_note else ""
                lines.append(
                    f"- [局部圈选高清放大图: 节点 {ref_lbl}]{note_sfx}：已附带局部放大原图 ({ctw}x{cth})"
                )
        else:
            crop_uri = LoadedMedia(mime_type=cnm, url=crop_u, size=len(cnb), data=cnb).to_data_uri()
            full_u = str((ann_nd.output or {}).get("url") or "").strip() if ann_nd is not None else ""
            pair_imgs = [full_u, crop_uri] if full_u else [crop_uri]
            crop_q = (
                f"{question or ''} {ann_note}".strip()
                or "请结合原图与第二张局部圈选高清放大图，详尽描述用户圈选区域的精确内容、位置、颜色质感与细节特征。"
            )
            vlm_crop_ans = await answer_visual_question_with_vlm(
                question=crop_q,
                models=models,
                image_urls=pair_imgs,
                character_cards=eff_cards,
                explicit_character_ids=eff_explicit_cids,
                storage=storage,
                node=ann_nd,
                db=db,
                requester_user_id=requester_user_id,
                preauthorized_keys=preauthorized_by_node.get(ann_nid),
            )
            if vlm_crop_ans:
                lines.append(
                    f"- [局部圈选高清放大图: 节点 {ref_lbl}] 局部细节解析："
                    f"<media_caption>{vlm_crop_ans}</media_caption>"
                )

    if mutated:
        await db.commit()

    context_block = "被引用媒体节点的多模态内容解析:\n" + "\n".join(lines) if lines else ""
    return PerceptionBundle(
        context_block=context_block,
        binary_images=binary_images,
        mutated_nodes=mutated,
    )
