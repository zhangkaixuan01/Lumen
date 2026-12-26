"""Validate direct media sources consistently in planning and execution."""

from __future__ import annotations

import asyncio
import mimetypes
import sys
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deps import AgentDeps
from app.agents.ops.batch_rules import _VIDEO_EXT_TO_MIME
from app.agents.ops.library_handlers import (
    _is_forbidden_active_media_url,
    _is_non_image_media_url,
)
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
)
from app.storage.base import is_safe_remote_http_url

_CREATE_NODE_URL_KEYS: tuple[str, ...] = (
    "url",
    "media_url",
    "image_url",
    "video_url",
    "audio_url",
)
_FORBIDDEN_DIRECT_URL_SCHEMES: tuple[str, ...] = (
    "javascript:",
    "vbscript:",
    "data:",
    "file:",
    "blob:",
)
_IMAGE_MEDIA_EXTS: tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".avif",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
)
_VIDEO_MEDIA_EXTS: tuple[str, ...] = (
    ".mp4",
    ".mov",
    ".webm",
    ".mkv",
    ".avi",
    ".m4v",
    ".flv",
    ".ogv",
    ".3gp",
    ".mpeg",
    ".mpg",
)
_AUDIO_MEDIA_EXTS: tuple[str, ...] = (
    ".mp3",
    ".wav",
    ".ogg",
    ".oga",
    ".m4a",
    ".flac",
    ".aac",
    ".opus",
    ".wma",
    ".pcm",
)
_DOC_OR_TEXT_EXTS: tuple[str, ...] = (
    ".txt",
    ".md",
    ".json",
    ".csv",
    ".pdf",
    ".xml",
    ".yaml",
    ".yml",
)


def _extract_create_node_raw_url(raw_op: dict[str, Any]) -> Any:
    return (
        raw_op.get("url")
        or raw_op.get("media_url")
        or raw_op.get("image_url")
        or raw_op.get("video_url")
        or raw_op.get("audio_url")
    )


def _is_forbidden_create_node_url(raw_url: str | None) -> bool:
    clean = str(raw_url or "").strip()
    if not clean or any(ch in clean for ch in ("\x00", "\r", "\n")):
        return True
    low = clean.lower()
    if low.startswith(_FORBIDDEN_DIRECT_URL_SCHEMES):
        return True
    return _is_forbidden_active_media_url(clean)


def _is_create_node_url_modality_mismatch(raw_url: str, modality: str) -> bool:
    path_only = raw_url.strip().lower().split("#", 1)[0].split("?", 1)[0]
    if modality == "image":
        return _is_non_image_media_url(raw_url) or path_only.endswith(
            _VIDEO_MEDIA_EXTS + _AUDIO_MEDIA_EXTS + _DOC_OR_TEXT_EXTS
        )
    if modality == "video":
        return path_only.endswith(_IMAGE_MEDIA_EXTS + _AUDIO_MEDIA_EXTS + _DOC_OR_TEXT_EXTS)
    if modality == "audio":
        return path_only.endswith(_IMAGE_MEDIA_EXTS + _VIDEO_MEDIA_EXTS + _DOC_OR_TEXT_EXTS)
    return True


_DEFAULT_DIRECT_MIME_BY_MODALITY: dict[str, str] = {
    "image": "image/png",
    "video": "video/mp4",
    "audio": "audio/mpeg",
}


def _infer_direct_url_mime_type(raw_url: str, modality: str) -> str:
    url_no_q = (raw_url or "").strip().split("#", 1)[0].split("?", 1)[0]
    if modality == "video":
        ext = Path(url_no_q).suffix.lower() if url_no_q else ""
        if ext in _VIDEO_EXT_TO_MIME:
            return _VIDEO_EXT_TO_MIME[ext]
    guessed = (mimetypes.guess_type(url_no_q)[0] or "").strip().lower() if url_no_q else ""
    if guessed and guessed.startswith(f"{modality}/"):
        return guessed
    return _DEFAULT_DIRECT_MIME_BY_MODALITY.get(modality, "application/octet-stream")


def _is_eval_offline_stub_active() -> bool:
    sb = sys.modules.get("app.evals.sandbox_context")
    if sb is None:
        return False
    mcp_var = getattr(sb, "eval_mcp_stub", None)
    search_var = getattr(sb, "eval_search_stub", None)
    return bool(
        (mcp_var is not None and mcp_var.get() is not None) or (search_var is not None and search_var.get() is not None)
    )


async def _check_safe_remote_url(clean_url: str, *, allow_mock: bool) -> bool:
    try:
        coro = is_safe_remote_http_url(clean_url, allow_unresolvable_mock=allow_mock)
    except TypeError:
        coro = is_safe_remote_http_url(clean_url)  # type: ignore[call-arg]
    try:
        return bool(await asyncio.wait_for(coro, timeout=5.0))
    except TimeoutError:
        return False
    except Exception:
        return False


async def _validate_create_node_direct_url(
    raw_op: dict[str, Any],
    *,
    modality: str,
    deps: AgentDeps,
    db: AsyncSession,
    preflight_remote_urls: dict[str, bool] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Validate & authorize `create_node(url=...)` returning `(clean_url, obj_key, error_reason)`."""
    raw_url = _extract_create_node_raw_url(raw_op)
    if raw_url is None:
        for k in _CREATE_NODE_URL_KEYS:
            val = raw_op.get(k)
            if val is not None and not isinstance(val, str):
                return None, None, "url 参数必须是有效字符串"
        return None, None, None
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None, None, "url 参数必须是有效字符串"
    clean_url = raw_url.strip()
    if modality not in ("image", "video", "audio"):
        return None, None, f"url 仅支持 image/video/audio 媒体节点（当前为 {modality}）"
    if raw_op.get("attachment_index") is not None or str(raw_op.get("asset_id") or "").strip():
        return None, None, "url 不能与 attachment_index 或 asset_id 同时使用"
    if _is_forbidden_create_node_url(clean_url):
        return None, None, "不允许引用 SVG/HTML 或非安全协议媒体地址"
    if _is_create_node_url_modality_mismatch(clean_url, modality):
        return None, None, f"url 媒体扩展名与目标节点类型 ({modality}) 不匹配"

    if is_internal_storage_url(clean_url, storage=deps.storage) or not clean_url.lower().startswith(
        ("http://", "https://")
    ):
        obj_key = extract_storage_object_key(clean_url, storage=deps.storage)
        if not obj_key or _is_forbidden_create_node_url(obj_key):
            return None, None, "无权引用该内部媒体地址"
        if _is_create_node_url_modality_mismatch(obj_key, modality):
            return None, None, f"url 媒体扩展名与目标节点类型 ({modality}) 不匹配"
        authorized = await is_storage_object_key_authorized(
            obj_key,
            db=db,
            requester_user_id=deps.requester_user_id,
            canvas_id=deps.canvas_id,
            allow_unauthenticated_same_canvas=False,
        )
        if not authorized:
            return None, None, "无权引用该内部媒体地址"
        return clean_url, obj_key, None

    if preflight_remote_urls is not None:
        is_safe = bool(preflight_remote_urls.get(clean_url, False))
    else:
        is_safe = await _check_safe_remote_url(clean_url, allow_mock=_is_eval_offline_stub_active())
    if not is_safe:
        return None, None, "不允许引用内网或不可达的外部媒体地址"
    return clean_url, None, None
