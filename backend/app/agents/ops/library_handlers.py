"""Modular Agent canvas_ops handlers for Asset Library, Character Cards, and Workflow Templates."""

from __future__ import annotations

import copy
import inspect
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import String, cast, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.character_cards import (
    MAX_CARD_REF_IMAGES,
    MAX_CHARACTER_CARDS,
    is_private_voice_clone_id,
    resolve_character_card_live_urls,
    sanitize_character_cards,
    strip_dangling_voice_clone_model_spec,
)
from app.agents.deps import AgentDeps
from app.agents.ops.serializers import (
    _as_str_list,
    _is_asset_authorized,
    _is_derived_provenance_edge,
)
from app.api.deps import has_canvas_access, has_folder_access, resolve_folder_access
from app.core.events import CanvasEvent
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.collaboration import EditPermissionGrant
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.models.voice_clone import UserVoiceClone
from app.services.library_ops import (
    can_modify_template,
    delete_user_asset_folder,
    ensure_user_asset_folder,
    get_user_team_ids,
    is_asset_owner,
    resolve_team_id_for_asset_write,
)
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import _is_public_http_url

__all__ = [
    "HITL_PENDING_DELETE_GUARDRAIL",
    "_authorize_media_url",
    "_enqueue_library_event",
    "_is_forbidden_active_media_url",
    "_is_non_image_media_url",
    "_normalize_template_tags",
    "dedupe_deferred_sse_events",
    "handle_delete_assets",
    "handle_delete_character_card",
    "handle_delete_templates",
    "handle_manage_asset_folder",
    "handle_save_to_assets",
    "handle_update_asset",
    "handle_update_template",
    "handle_upsert_character_card",
]

HITL_PENDING_DELETE_GUARDRAIL = (
    "【注意：目标尚未删除，正在等待用户点击确认卡片；回复中严禁称「已删除」，请简明提示用户点击卡片确认或取消。】"
)
_DEDUPABLE_SSE_TYPES = frozenset(
    {
        "library.assets.updated",
        "library.templates.updated",
        "canvas.character_cards.updated",
    }
)
_FORBIDDEN_ACTIVE_EXTENSIONS = (".svg", ".svgz", ".html", ".htm", ".xhtml")
_FORBIDDEN_ACTIVE_MIMES = frozenset(
    {"image/svg+xml", "text/html", "application/xhtml+xml"}
)
_NON_IMAGE_MEDIA_EXTENSIONS = (
    ".mp4",
    ".mov",
    ".webm",
    ".mkv",
    ".avi",
    ".m4v",
    ".mp3",
    ".wav",
    ".ogg",
    ".m4a",
    ".flac",
    ".aac",
    ".opus",
)
_PURE_IMAGE_MEDIA_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".svg",
    ".svgz",
    ".ico",
    ".avif",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
)


def _normalize_template_tags(raw: Any) -> list[str]:
    """Normalize template tags: list or delimited string, strip, <=24 chars, case-insensitive dedup, max 12."""
    if raw is None:
        return []
    parts: list[Any]
    if isinstance(raw, str):
        parts = re.split(r"[,，、;；/]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        parts = list(raw)
    else:
        parts = [raw]
    out: list[str] = []
    seen: set[str] = set()
    for item in parts:
        clean = re.sub(r"\s+", " ", str(item or "").strip())[:24]
        if not clean:
            continue
        low = clean.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(clean)
        if len(out) >= 12:
            break
    return out


def _normalize_asset_folder_arg(raw_val: Any) -> str:
    """Normalize an asset folder argument, treating '未分类' / 'uncategorized' as empty (root/no folder)."""
    clean = str(raw_val or "").strip()
    if clean == "未分类" or clean.lower() == "uncategorized":
        return ""
    return clean


def _parse_alias_tokens(raw_val: Any) -> list[str]:
    """Parse character card alias tokens from a string or list/tuple, stripping leading '@' and deduplicating."""
    if raw_val is None:
        return []
    if isinstance(raw_val, str):
        parts: list[Any] = re.split(r"[,，、;/|]+", raw_val)
    elif isinstance(raw_val, (list, tuple, set)):
        parts = list(raw_val)
    else:
        parts = [raw_val]
    out: list[str] = []
    seen: set[str] = set()
    for item in parts:
        clean = re.sub(r"\s+", " ", str(item or "").strip()).lstrip("@").strip()[:48]
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            out.append(clean)
    return out


def _looks_like_url_token(tok: str) -> bool:
    low = str(tok or "").strip().lower()
    return low.startswith(("http://", "https://", "/static/", "data:"))


def _is_non_image_media_url(raw_url: str | None) -> bool:
    """Return True if `raw_url` points to a video, audio, or text media resource rather than an image."""
    clean = str(raw_url or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if low.startswith(("data:video/", "data:audio/", "data:text/")):
        return True
    path_only = low.split("#", 1)[0].split("?", 1)[0]
    return path_only.endswith(_NON_IMAGE_MEDIA_EXTENSIONS)


def _is_pure_image_media_url(raw_url: str | None) -> bool:
    """Return True if `raw_url` is an inline image data URI or has a static image file extension."""
    clean = str(raw_url or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if low.startswith("data:image/"):
        return True
    path_only = low.split("#", 1)[0].split("?", 1)[0]
    return path_only.endswith(_PURE_IMAGE_MEDIA_EXTENSIONS)


def dedupe_deferred_sse_events(
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> list[tuple[str, CanvasEvent]]:
    """Consolidate library & character-card SSE events to at most 1 per `(canvas_id, type, scope_or_space)`.

    Keeps the LAST event for each dedupe key so `canvas.character_cards.updated` always carries
    the final post-batch card list while preserving personal vs team library events separately.
    """
    seen_keys: set[tuple[str, str, str | None]] = set()
    reversed_out: list[tuple[str, CanvasEvent]] = []
    for sse_cid, sse_ev in reversed(deferred_sse_events):
        if sse_ev.type in _DEDUPABLE_SSE_TYPES:
            ev_data = sse_ev.data if isinstance(sse_ev.data, dict) else {}
            scope_val: str | None = None
            if sse_ev.type == "canvas.character_cards.updated":
                scope_val = str(ev_data.get("scope") or "").strip().lower() or "canvas"
            elif sse_ev.type in ("library.assets.updated", "library.templates.updated"):
                scope_val = str(ev_data.get("space_type") or "").strip().lower() or None
            key = (str(sse_cid), str(sse_ev.type), scope_val)
            if key in seen_keys:
                continue
            seen_keys.add(key)
        reversed_out.append((sse_cid, sse_ev))
    reversed_out.reverse()
    return reversed_out


def _is_forbidden_active_media_url(raw_url: str | None) -> bool:
    """Return True if `raw_url` points to an active document (SVG / HTML / XHTML / javascript:)."""
    clean = str(raw_url or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if low.startswith(("javascript:", "data:image/svg", "data:text/html", "data:application/xhtml")):
        return True
    path_only = low.split("#", 1)[0].split("?", 1)[0]
    return path_only.endswith(_FORBIDDEN_ACTIVE_EXTENSIONS)


def _is_forbidden_active_mime(raw_mime: str | None) -> bool:
    clean = str(raw_mime or "").split(";", 1)[0].strip().lower()
    return bool(clean and clean in _FORBIDDEN_ACTIVE_MIMES)


def _parse_attachment_index(
    raw_val: Any,
    attachments: Sequence[dict[str, Any]],
) -> tuple[int | None, str | None]:
    """Strictly parse an integer `attachment_index`, rejecting bools, floats, negatives, and OOB."""
    if isinstance(raw_val, bool):
        return None, "attachment_index 必须是有效整数"
    if isinstance(raw_val, int):
        idx_val = raw_val
    elif isinstance(raw_val, str):
        s = raw_val.strip()
        if not re.fullmatch(r"[+-]?\d+", s):
            return None, "attachment_index 必须是有效整数"
        idx_val = int(s)
    else:
        return None, "attachment_index 必须是有效整数"
    if idx_val < 0 or idx_val >= len(attachments):
        return None, f"附件索引 {idx_val} 越界（当前共 {len(attachments)} 个附件）"
    if not isinstance(attachments[idx_val], dict):
        return None, f"附件 #{idx_val} 数据格式无效"
    return idx_val, None


def _enqueue_library_event(
    deferred_sse_events: list[tuple[str, CanvasEvent]],
    *,
    event_type: Literal["library.assets.updated", "library.templates.updated"],
    deps: AgentDeps,
    space_type: str = "personal",
    data: dict[str, Any] | None = None,
) -> None:
    payload = dict(data or {})
    eff_space = str(payload.get("space_type") or space_type or "personal").strip().lower()
    payload["space_type"] = "team" if eff_space == "team" else "personal"
    payload["requester_user_id"] = str(deps.requester_user_id) if deps.requester_user_id else None
    deferred_sse_events.append(
        (
            deps.canvas_id,
            CanvasEvent(
                type=event_type,
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=payload,
            ),
        )
    )


async def _authorize_media_url(
    raw_url: str,
    *,
    deps: AgentDeps,
    db: AsyncSession,
    allow_unauthenticated_same_canvas: bool,
    canvas_id_override: str | None = None,
) -> tuple[bool, str | None]:
    """Validate and authorize a media URL (internal storage or public HTTP(S)); reject SVG/HTML."""
    clean = str(raw_url or "").strip()
    if not clean or _is_forbidden_active_media_url(clean):
        return False, None
    if is_internal_storage_url(clean, deps.storage):
        key = extract_storage_object_key(clean, storage=deps.storage)
        if not key or _is_forbidden_active_media_url(key):
            return False, None
        ok = await is_storage_object_key_authorized(
            key,
            db=db,
            requester_user_id=deps.requester_user_id,
            canvas_id=canvas_id_override or deps.canvas_id,
            allow_unauthenticated_same_canvas=allow_unauthenticated_same_canvas,
        )
        return (True, key) if ok else (False, None)
    if _is_public_http_url(clean):
        return True, None
    return False, None


async def _validate_attachment_media(
    att: dict[str, Any],
    *,
    deps: AgentDeps,
    db: AsyncSession,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fail-closed validation of an attachment dict's url / object_key / thumbnail_url."""
    att_url = str(att.get("url") or att.get("public_url") or "").strip()
    raw_obj_key = str(att.get("object_key") or "").strip()
    att_thumb = str(att.get("thumbnail_url") or "").strip()
    att_mime = str(att.get("mime_type") or "").strip()

    if (
        _is_forbidden_active_media_url(att_url)
        or _is_forbidden_active_media_url(raw_obj_key)
        or _is_forbidden_active_mime(att_mime)
    ):
        return None, "拒绝: 不允许绑定 SVG/HTML 等可执行文档作为素材"

    norm_obj_key: str | None = None
    if raw_obj_key:
        norm_obj_key = normalize_storage_object_key(raw_obj_key)
        if not norm_obj_key or _is_forbidden_active_media_url(norm_obj_key):
            return None, "拒绝: 无权绑定附件的本地存储对象"
        key_ok = await is_storage_object_key_authorized(
            norm_obj_key,
            db=db,
            requester_user_id=deps.requester_user_id,
            canvas_id=deps.canvas_id,
            allow_unauthenticated_same_canvas=False,
        )
        if not key_ok:
            return None, "拒绝: 无权绑定附件的本地存储对象"

    url_key: str | None = None
    if att_url:
        if is_internal_storage_url(att_url, deps.storage):
            url_key = extract_storage_object_key(att_url, storage=deps.storage)
            if not url_key or _is_forbidden_active_media_url(url_key):
                return None, "拒绝: 无权绑定附件的本地存储对象"
            url_ok = await is_storage_object_key_authorized(
                url_key,
                db=db,
                requester_user_id=deps.requester_user_id,
                canvas_id=deps.canvas_id,
                allow_unauthenticated_same_canvas=False,
            )
            if not url_ok:
                return None, "拒绝: 无权绑定附件的本地存储对象"
        elif not _is_public_http_url(att_url):
            return None, "拒绝: 附件媒体链接不合法或未授权"

    if not att_url and not norm_obj_key:
        return None, "失败: 附件缺少有效的媒体地址"

    if norm_obj_key and url_key and norm_obj_key.lower() != url_key.lower():
        return None, "拒绝: 附件存储键与媒体链接不一致"

    eff_obj_key = norm_obj_key or url_key
    eff_pub_url = att_url or (deps.storage.get_public_url(eff_obj_key) if eff_obj_key else "")

    safe_thumb = ""
    if att_thumb and not _is_forbidden_active_media_url(att_thumb):
        thumb_ok, _ = await _authorize_media_url(
            att_thumb,
            deps=deps,
            db=db,
            allow_unauthenticated_same_canvas=False,
        )
        if thumb_ok:
            safe_thumb = att_thumb

    return (
        {
            "url": eff_pub_url,
            "object_key": eff_obj_key,
            "thumbnail_url": safe_thumb or eff_pub_url,
            "mime_type": att_mime,
        },
        None,
    )


def _infer_attachment_media_type(att: dict[str, Any], mime_type: str) -> str:
    raw_mt = str(att.get("media_type") or "").strip().lower()
    if raw_mt in ("image", "video", "audio", "text", "file"):
        return raw_mt
    m_low = (mime_type or "").lower()
    if m_low.startswith("video/"):
        return "video"
    if m_low.startswith("audio/"):
        return "audio"
    if m_low.startswith("text/"):
        return "text"
    return "image"


async def handle_save_to_assets(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
    resolve_node: Callable[[str | None], CanvasNode | None],
    format_missing_hint: Callable[[Any], str],
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
    stage_b_uploaded_keys: list[str] | None = None,
) -> None:
    """Save a canvas node OR chat attachment to Asset Library (promoting uploaded Assets in-place)."""
    raw_title = str(raw_op.get("title") or raw_op.get("name") or "").strip()[:200]
    folder_key = next(
        (
            k
            for k in ("folder", "folder_name", "category")
            if k in raw_op and raw_op.get(k) is not None
        ),
        None,
    )
    has_folder = folder_key is not None
    raw_folder = _normalize_asset_folder_arg(raw_op.get(folder_key)) if has_folder else ""
    raw_space = str(
        raw_op.get("space_type") or raw_op.get("space") or raw_op.get("scope") or ""
    ).strip().lower()
    if raw_space and raw_space not in ("personal", "team"):
        results_lines.append(
            f"#{idx + 1} save_to_assets 失败: 不支持的 space_type '{raw_space}'（仅支持 personal 或 team）"
        )
        return
    req_team_id = str(raw_op.get("team_id") or "").strip() or None

    has_att_idx = "attachment_index" in raw_op and raw_op.get("attachment_index") is not None
    raw_target_tok = str(raw_op.get("target") or raw_op.get("node_id") or "").strip()

    # -------- Mode 1: Chat Attachment (prefer promote-in-place even when `target` is also passed) --------
    if has_att_idx:
        att_idx, idx_err = _parse_attachment_index(raw_op.get("attachment_index"), deps.attachments)
        if idx_err is not None or att_idx is None:
            results_lines.append(f"#{idx + 1} save_to_assets 失败: {idx_err}")
            return

        att = deps.attachments[att_idx]
        validated, val_err = await _validate_attachment_media(att, deps=deps, db=db)
        if val_err is not None or validated is None:
            results_lines.append(f"#{idx + 1} save_to_assets {val_err}")
            return

        eff_pub_url = str(validated["url"])
        eff_obj_key = validated["object_key"]
        safe_thumb_url = str(validated["thumbnail_url"] or eff_pub_url)
        att_mime = str(validated["mime_type"] or "application/octet-stream")

        # Promote-in-place check: avoid duplicating Assets already created by POST /api/v1/assets/upload
        existing_ast: Asset | None = None
        if deps.requester_user_id:
            att_id = str(att.get("id") or att.get("asset_id") or "").strip()
            candidates: list[Asset] = []
            if att_id:
                cand_by_id = await db.get(Asset, att_id)
                if cand_by_id is not None:
                    candidates.append(cand_by_id)
            if not candidates and eff_obj_key:
                candidates = list(
                    (
                        await db.scalars(
                            select(Asset)
                            .where(Asset.object_key == eff_obj_key, Asset.canvas_id.is_(None))
                            .order_by(Asset.created_at.desc())
                            .limit(5)
                        )
                    ).all()
                )
            for cand in candidates:
                c_meta = dict(cand.meta or {})
                if not await is_asset_owner(db, cand, c_meta, deps.requester_user_id):
                    continue
                key_matches = bool(
                    eff_obj_key
                    and str(cand.object_key or "").strip().lower() == eff_obj_key.lower()
                )
                url_matches = bool(
                    not eff_obj_key
                    and eff_pub_url
                    and str(cand.public_url or "").strip() == eff_pub_url
                )
                if key_matches or url_matches:
                    existing_ast = cand
                    break

        if existing_ast is not None and deps.requester_user_id:
            before_meta = copy.deepcopy(dict(existing_ast.meta or {}))
            before_canvas_id = existing_ast.canvas_id
            meta = copy.deepcopy(before_meta)

            eff_space_type = (
                raw_space
                if raw_space in ("personal", "team")
                else str(meta.get("space_type") or "personal")
            )
            eff_team_id: str | None = None
            if eff_space_type == "team":
                try:
                    eff_team_id = await resolve_team_id_for_asset_write(
                        db,
                        deps.requester_user_id,
                        req_team_id or (str(meta.get("team_id") or "").strip() or None),
                        fallback_canvas=canvas,
                        raise_http=False,
                    )
                except ValueError as exc:
                    results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                    return

            created_folder = False
            if raw_folder:
                try:
                    _, created_folder = await ensure_user_asset_folder(
                        db,
                        deps.requester_user_id,
                        raw_folder,
                        space_type=eff_space_type,
                        team_id=eff_team_id,
                        commit=False,
                    )
                except ValueError as exc:
                    results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                    return

            if raw_title:
                meta["title"] = raw_title
            if has_folder:
                meta["folder"] = raw_folder or None
            meta["space_type"] = eff_space_type
            if eff_space_type == "team" and eff_team_id:
                meta["team_id"] = eff_team_id
            else:
                meta.pop("team_id", None)
            meta["saved"] = True
            meta.pop("deleted_from_library", None)

            if existing_ast.canvas_id:
                ast_cvs = await db.get(Canvas, existing_ast.canvas_id)
                if eff_space_type == "personal":
                    if ast_cvs is not None and ast_cvs.space_type == "team":
                        existing_ast.canvas_id = None
                elif ast_cvs is not None and (
                    ast_cvs.space_type != "team" or ast_cvs.team_id != eff_team_id
                ):
                    existing_ast.canvas_id = None

            existing_ast.meta = meta
            flag_modified(existing_ast, "meta")
            existing_ast.updated_at = datetime.now(UTC)
            await db.flush()

            new_changeset_entries.append(
                {
                    "kind": "update_asset",
                    "asset_id": existing_ast.id,
                    "before_meta": before_meta,
                    "before_canvas_id": before_canvas_id,
                    "created_folder": created_folder,
                    "folder_name": raw_folder if created_folder else None,
                    "folder_space_type": eff_space_type if created_folder else None,
                    "team_id": eff_team_id if created_folder else None,
                    "after_updated_at": (
                        existing_ast.updated_at.isoformat() if existing_ast.updated_at else ""
                    ),
                }
            )
            _enqueue_library_event(
                deferred_sse_events,
                event_type="library.assets.updated",
                deps=deps,
                space_type=eff_space_type,
                data={"action": "update", "asset_id": existing_ast.id},
            )
            title_lbl = str(meta.get("title") or existing_ast.id)
            folder_sfx = f"，目录「{raw_folder}」" if raw_folder else ""
            space_sfx = "，团队空间" if eff_space_type == "team" else ""
            results_lines.append(
                f"#{idx + 1} 已更新并归类素材「{title_lbl}」({existing_ast.id}{folder_sfx}{space_sfx})"
            )
            summary_tags.append("归类素材")
            return

        # No existing owned Asset row -> create a new Asset from attachment
        eff_space_type = raw_space if raw_space in ("personal", "team") else "personal"
        eff_team_id = None
        if eff_space_type == "team":
            if deps.requester_user_id:
                try:
                    eff_team_id = await resolve_team_id_for_asset_write(
                        db,
                        deps.requester_user_id,
                        req_team_id,
                        fallback_canvas=canvas,
                        raise_http=False,
                    )
                except ValueError as exc:
                    results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                    return
            elif canvas.space_type == "team" and canvas.team_id:
                eff_team_id = canvas.team_id
            else:
                results_lines.append(
                    f"#{idx + 1} save_to_assets 失败: 团队空间素材必须指定有效的所属团队"
                )
                return

        created_folder = False
        if raw_folder and deps.requester_user_id:
            try:
                _, created_folder = await ensure_user_asset_folder(
                    db,
                    deps.requester_user_id,
                    raw_folder,
                    space_type=eff_space_type,
                    team_id=eff_team_id,
                    commit=False,
                )
            except ValueError as exc:
                results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                return

        title_val = (
            raw_title
            or str(att.get("title") or att.get("name") or att.get("filename") or "上传素材").strip()[
                :200
            ]
        )
        media_type_val = _infer_attachment_media_type(att, att_mime)
        meta_new: dict[str, Any] = {
            "title": title_val,
            "user_id": deps.requester_user_id,
            "space_type": eff_space_type,
            "folder": raw_folder or None,
            "saved": True,
        }
        if eff_space_type == "team" and eff_team_id:
            meta_new["team_id"] = eff_team_id

        asset = Asset(
            id=generate_id("ast"),
            canvas_id=None,
            media_type=media_type_val,
            storage_provider=str(att.get("storage_provider") or getattr(deps.storage, "name", "local")),
            object_key=eff_obj_key or eff_pub_url,
            public_url=eff_pub_url,
            thumbnail_url=safe_thumb_url or None,
            mime_type=att_mime,
            file_size=int(att.get("file_size") or att.get("size_bytes") or 0),
            meta=meta_new,
        )
        db.add(asset)
        await db.flush()
        new_changeset_entries.append(
            {
                "kind": "create_asset",
                "asset_id": asset.id,
                "linked_node_id": None,
                "created_storage_object": False,
                "created_folder": created_folder,
                "folder_name": raw_folder if created_folder else None,
                "folder_space_type": eff_space_type if created_folder else None,
                "team_id": eff_team_id if created_folder else None,
            }
        )
        _enqueue_library_event(
            deferred_sse_events,
            event_type="library.assets.updated",
            deps=deps,
            space_type=eff_space_type,
            data={"action": "create", "asset_id": asset.id},
        )
        folder_sfx = f"，目录「{raw_folder}」" if raw_folder else ""
        space_sfx = "，团队空间" if eff_space_type == "team" else ""
        results_lines.append(
            f"#{idx + 1} 已将附件「{title_val}」存入素材库 ({asset.id}{folder_sfx}{space_sfx})"
        )
        summary_tags.append("存入素材库")
        return

    # ---------------- Mode 2: Canvas Node Target ----------------
    target = resolve_node(raw_target_tok)
    if target is None or is_group_node(target):
        hint = format_missing_hint(raw_target_tok)
        results_lines.append(f"#{idx + 1} save_to_assets 失败: 未找到目标节点{hint}")
        return
    cfg_sta = dict(target.config or {})
    out = dict(target.output or {})
    url = str(out.get("url") or "").strip()
    txt_body = str(out.get("text") or "").strip()
    if not url and not txt_body:
        results_lines.append(f"#{idx + 1} save_to_assets 失败: 节点暂无可保存的内容")
        return

    storage_provider_name = str(
        out.get("storage_provider") or getattr(deps.storage, "name", "local") or "local"
    )
    raw_out_obj_key = str(out.get("object_key") or "").strip()
    mime_val = str(
        out.get("mime_type")
        or ("text/markdown" if target.node_type == "text" else "application/octet-stream")
    )
    if (
        _is_forbidden_active_media_url(url)
        or _is_forbidden_active_media_url(raw_out_obj_key)
        or _is_forbidden_active_mime(mime_val)
    ):
        results_lines.append(
            f"#{idx + 1} save_to_assets 拒绝: 不允许保存 SVG/HTML 等可执行文档作为素材"
        )
        return

    allow_unauth_same_canvas = deps.requester_user_id is None
    norm_obj_key = None
    if raw_out_obj_key:
        norm_obj_key = normalize_storage_object_key(raw_out_obj_key)
        if not norm_obj_key or _is_forbidden_active_media_url(norm_obj_key):
            results_lines.append(
                f"#{idx + 1} save_to_assets 拒绝: 无权绑定目标节点的本地存储对象"
            )
            return
        key_ok = await is_storage_object_key_authorized(
            norm_obj_key,
            db=db,
            requester_user_id=deps.requester_user_id,
            canvas_id=deps.canvas_id,
            allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
        )
        if not key_ok:
            results_lines.append(
                f"#{idx + 1} save_to_assets 拒绝: 无权绑定目标节点的本地存储对象"
            )
            return

    url_key: str | None = None
    if url:
        url_ok, url_key = await _authorize_media_url(
            url,
            deps=deps,
            db=db,
            allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
        )
        if not url_ok:
            results_lines.append(
                f"#{idx + 1} save_to_assets 拒绝: 目标节点的媒体链接未授权或不合法"
            )
            return

    if norm_obj_key and url_key and norm_obj_key.lower() != url_key.lower():
        results_lines.append(f"#{idx + 1} save_to_assets 拒绝: 节点存储键与媒体链接不一致")
        return

    raw_thumb_url = str(out.get("thumbnail_url") or "").strip()
    safe_thumb_url = ""
    if raw_thumb_url and not _is_forbidden_active_media_url(raw_thumb_url):
        thumb_ok_sta, _ = await _authorize_media_url(
            raw_thumb_url,
            deps=deps,
            db=db,
            allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
        )
        if thumb_ok_sta:
            safe_thumb_url = raw_thumb_url

    # Zero-duplicate promote-in-place check for uploaded / existing owned Assets referenced by this node
    eff_real_obj_key = norm_obj_key or url_key
    existing_node_ast: Asset | None = None
    if deps.requester_user_id:
        out_asset_id = str(out.get("asset_id") or "").strip()
        if out_asset_id:
            cand_by_id = await db.get(Asset, out_asset_id)
            if cand_by_id is not None:
                c_meta = dict(cand_by_id.meta or {})
                if not c_meta.get("deleted_from_library") and await is_asset_owner(
                    db, cand_by_id, c_meta, deps.requester_user_id
                ):
                    key_ok_match = (
                        not eff_real_obj_key
                        or str(cand_by_id.object_key or "").strip().lower()
                        == eff_real_obj_key.lower()
                    )
                    url_ok_match = (
                        bool(eff_real_obj_key)
                        or not url
                        or str(cand_by_id.public_url or "").strip() == url
                    )
                    if key_ok_match and url_ok_match:
                        existing_node_ast = cand_by_id
        if existing_node_ast is None and eff_real_obj_key:
            key_cands = list(
                (
                    await db.scalars(
                        select(Asset)
                        .where(Asset.object_key == eff_real_obj_key)
                        .order_by(Asset.created_at.desc())
                        .limit(10)
                    )
                ).all()
            )
            for cand in key_cands:
                c_meta = dict(cand.meta or {})
                if c_meta.get("deleted_from_library"):
                    continue
                if not await is_asset_owner(db, cand, c_meta, deps.requester_user_id):
                    continue
                c_folder = str(c_meta.get("folder") or "").strip()
                c_space = str(c_meta.get("space_type") or "personal").strip().lower()
                if not c_folder and c_space == "personal":
                    existing_node_ast = cand
                    break

    if existing_node_ast is not None and deps.requester_user_id:
        before_meta = copy.deepcopy(dict(existing_node_ast.meta or {}))
        before_canvas_id = existing_node_ast.canvas_id
        meta = copy.deepcopy(before_meta)

        existing_meta_space = str(meta.get("space_type") or "").strip().lower()
        eff_space_type = (
            raw_space
            if raw_space in ("personal", "team")
            else (
                existing_meta_space
                if existing_meta_space in ("personal", "team")
                else canvas.space_type
            )
        )
        eff_team_id: str | None = None
        if eff_space_type == "team":
            try:
                eff_team_id = await resolve_team_id_for_asset_write(
                    db,
                    deps.requester_user_id,
                    req_team_id or (str(meta.get("team_id") or "").strip() or None),
                    fallback_canvas=canvas,
                    raise_http=False,
                )
            except ValueError as exc:
                results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                return

        created_folder = False
        if raw_folder:
            try:
                _, created_folder = await ensure_user_asset_folder(
                    db,
                    deps.requester_user_id,
                    raw_folder,
                    space_type=eff_space_type,
                    team_id=eff_team_id,
                    commit=False,
                )
            except ValueError as exc:
                results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                return

        if raw_title:
            meta["title"] = raw_title
        elif not str(meta.get("title") or "").strip():
            meta["title"] = str(target.title or target.node_type)
        if has_folder:
            meta["folder"] = raw_folder or None
        meta["space_type"] = eff_space_type
        if eff_space_type == "team" and eff_team_id:
            meta["team_id"] = eff_team_id
        else:
            meta.pop("team_id", None)
        meta["saved"] = True
        meta.pop("deleted_from_library", None)
        meta.setdefault("source_node_id", target.id)

        if existing_node_ast.canvas_id:
            ast_cvs = (
                canvas
                if existing_node_ast.canvas_id == canvas.id
                else await db.get(Canvas, existing_node_ast.canvas_id)
            )
            if eff_space_type == "personal":
                if ast_cvs is not None and ast_cvs.space_type == "team":
                    existing_node_ast.canvas_id = None
            elif ast_cvs is not None and (
                ast_cvs.space_type != "team" or ast_cvs.team_id != eff_team_id
            ):
                existing_node_ast.canvas_id = None

        existing_node_ast.meta = meta
        flag_modified(existing_node_ast, "meta")
        existing_node_ast.updated_at = datetime.now(UTC)
        await db.flush()

        new_changeset_entries.append(
            {
                "kind": "update_asset",
                "asset_id": existing_node_ast.id,
                "before_meta": before_meta,
                "before_canvas_id": before_canvas_id,
                "created_folder": created_folder,
                "folder_name": raw_folder if created_folder else None,
                "folder_space_type": eff_space_type if created_folder else None,
                "team_id": eff_team_id if created_folder else None,
                "after_updated_at": (
                    existing_node_ast.updated_at.isoformat()
                    if existing_node_ast.updated_at
                    else ""
                ),
            }
        )
        _enqueue_library_event(
            deferred_sse_events,
            event_type="library.assets.updated",
            deps=deps,
            space_type=eff_space_type,
            data={"action": "update", "asset_id": existing_node_ast.id},
        )
        title_lbl = str(meta.get("title") or target.title or existing_node_ast.id)
        folder_sfx = f"，目录「{raw_folder}」" if raw_folder else ""
        space_sfx = "，团队空间" if eff_space_type == "team" else ""
        results_lines.append(
            f"#{idx + 1} 已更新并归类素材「{title_lbl}」({existing_node_ast.id}{folder_sfx}{space_sfx})"
        )
        summary_tags.append("归类素材")
        return

    eff_space_type = raw_space if raw_space in ("personal", "team") else canvas.space_type
    eff_team_id = None
    if eff_space_type == "team":
        if deps.requester_user_id:
            try:
                eff_team_id = await resolve_team_id_for_asset_write(
                    db,
                    deps.requester_user_id,
                    req_team_id,
                    fallback_canvas=canvas,
                    raise_http=False,
                )
            except ValueError as exc:
                results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
                return
        elif canvas.space_type == "team" and canvas.team_id:
            eff_team_id = canvas.team_id
        else:
            results_lines.append(
                f"#{idx + 1} save_to_assets 失败: 团队空间素材必须指定有效的所属团队"
            )
            return

    created_folder = False
    if raw_folder and deps.requester_user_id:
        try:
            _, created_folder = await ensure_user_asset_folder(
                db,
                deps.requester_user_id,
                raw_folder,
                space_type=eff_space_type,
                team_id=eff_team_id,
                commit=False,
            )
        except ValueError as exc:
            results_lines.append(f"#{idx + 1} save_to_assets 失败: {exc}")
            return

    obj_key = eff_real_obj_key or f"node/{target.id}"
    pub_url = url
    file_sz = int(out.get("size_bytes") or 0)
    created_storage_obj_sta = False
    if target.node_type == "text" and txt_body and not pub_url:
        body_bytes = txt_body.encode("utf-8")
        gen_key = deps.storage.build_object_key(
            category=f"users/{deps.requester_user_id or 'anon'}/assets",
            filename=f"{target.id}.md",
            content_type="text/markdown",
        )
        stored = await deps.storage.put_bytes(
            body_bytes,
            object_key=gen_key,
            content_type="text/markdown; charset=utf-8",
        )
        storage_provider_name = stored.provider
        obj_key = stored.object_key
        pub_url = stored.public_url
        file_sz = stored.size
        created_storage_obj_sta = True
        if stage_b_uploaded_keys is not None and stored.object_key:
            stage_b_uploaded_keys.append(stored.object_key)

    # Cross-space isolation: detach `canvas_id` when target space/team differs from current canvas
    same_space_canvas = eff_space_type == canvas.space_type and (
        eff_space_type != "team" or eff_team_id == canvas.team_id
    )
    asset_canvas_id = deps.canvas_id if same_space_canvas else None
    title_val = raw_title or str(target.title or target.node_type)

    meta_node: dict[str, Any] = {
        "title": title_val,
        "prompt": str(cfg_sta.get("prompt") or out.get("prompt") or "")[:1000],
        "user_id": deps.requester_user_id,
        "space_type": eff_space_type,
        "folder": raw_folder or None,
        "saved": True,
        "source_node_id": target.id,
        "text": txt_body[:4000] if target.node_type == "text" else None,
    }
    if eff_space_type == "team" and eff_team_id:
        meta_node["team_id"] = eff_team_id

    asset = Asset(
        id=generate_id("ast"),
        canvas_id=asset_canvas_id,
        media_type=target.node_type,
        storage_provider=storage_provider_name,
        object_key=obj_key,
        public_url=pub_url or f"node://{target.id}",
        thumbnail_url=(safe_thumb_url or pub_url) or None,
        mime_type=mime_val,
        file_size=file_sz,
        meta=meta_node,
    )
    db.add(asset)
    await db.flush()
    new_changeset_entries.append(
        {
            "kind": "create_asset",
            "asset_id": asset.id,
            "linked_node_id": None,
            "created_storage_object": created_storage_obj_sta,
            "created_folder": created_folder,
            "folder_name": raw_folder if created_folder else None,
            "folder_space_type": eff_space_type if created_folder else None,
            "team_id": eff_team_id if created_folder else None,
        }
    )
    _enqueue_library_event(
        deferred_sse_events,
        event_type="library.assets.updated",
        deps=deps,
        space_type=eff_space_type,
        data={"action": "create", "asset_id": asset.id},
    )
    folder_sfx = f"，目录「{raw_folder}」" if raw_folder else ""
    space_sfx = "，团队空间" if eff_space_type == "team" else ""
    results_lines.append(
        f"#{idx + 1} 已将「{target.title}」存入素材库 ({asset.id}{folder_sfx}{space_sfx})"
    )
    summary_tags.append("存入素材库")


async def handle_update_asset(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> None:
    """Update an owned Asset's `title`, `folder`, and/or `space_type`/`team_id`."""
    uid = str(deps.requester_user_id or "").strip()
    if not uid:
        results_lines.append(f"#{idx + 1} update_asset 拒绝: 缺少有效的操作用户身份")
        return

    asset_id = str(raw_op.get("asset_id") or raw_op.get("id") or "").strip()
    if not asset_id:
        results_lines.append(f"#{idx + 1} update_asset 失败: 缺少 asset_id")
        return

    asset = await db.get(Asset, asset_id)
    if asset is None:
        results_lines.append(f"#{idx + 1} update_asset 失败: 未找到素材 ({asset_id})")
        return

    meta = dict(asset.meta or {})
    if not await is_asset_owner(db, asset, meta, uid):
        results_lines.append(f"#{idx + 1} update_asset 拒绝: 无权修改他人创建的素材 ({asset_id})")
        return

    if meta.get("deleted_from_library"):
        results_lines.append(
            f"#{idx + 1} update_asset 失败: 素材 ({asset_id}) 已从素材库中删除，无法更新"
        )
        return

    title_key = next(
        (k for k in ("title", "name") if k in raw_op and raw_op.get(k) is not None),
        None,
    )
    folder_key = next(
        (k for k in ("folder", "folder_name", "category") if k in raw_op),
        None,
    )
    space_key = next(
        (k for k in ("space_type", "space", "scope") if k in raw_op and raw_op.get(k) is not None),
        None,
    )
    has_title = title_key is not None
    has_folder = folder_key is not None
    has_space = space_key is not None
    has_team_id = "team_id" in raw_op and raw_op.get("team_id") is not None
    if not any((has_title, has_folder, has_space, has_team_id)):
        results_lines.append(
            f"#{idx + 1} update_asset 失败: 未提供需要更新的字段（title/folder/space_type）"
        )
        return

    new_title = ""
    if has_title and title_key is not None:
        new_title = str(raw_op.get(title_key) or "").strip()[:200]
        if not new_title:
            results_lines.append(f"#{idx + 1} update_asset 失败: 素材标题不能为空")
            return

    if has_space and space_key is not None:
        target_space = str(raw_op.get(space_key) or "").strip().lower()
        if target_space not in ("personal", "team"):
            results_lines.append(
                f"#{idx + 1} update_asset 失败: 不支持的 space_type '{target_space}'（仅支持 personal 或 team）"
            )
            return
    else:
        target_space = str(meta.get("space_type") or "personal").strip().lower()
        if target_space not in ("personal", "team"):
            target_space = "personal"

    asset_cvs = await db.get(Canvas, asset.canvas_id) if asset.canvas_id else None
    eff_team_id: str | None = None
    if target_space == "team":
        req_tid = str(raw_op.get("team_id") or "").strip() or None
        existing_tid = str(meta.get("team_id") or "").strip() or None
        try:
            eff_team_id = await resolve_team_id_for_asset_write(
                db,
                uid,
                req_tid or existing_tid,
                fallback_canvas=asset_cvs or canvas,
                raise_http=False,
            )
        except ValueError as exc:
            results_lines.append(f"#{idx + 1} update_asset 失败: {exc}")
            return

    new_folder = (
        _normalize_asset_folder_arg(raw_op.get(folder_key))
        if (has_folder and folder_key is not None)
        else ""
    )
    before_meta = copy.deepcopy(meta)
    before_canvas_id = asset.canvas_id

    created_folder = False
    if has_folder and new_folder:
        try:
            _, created_folder = await ensure_user_asset_folder(
                db,
                uid,
                new_folder,
                space_type=target_space,
                team_id=eff_team_id,
                commit=False,
            )
        except ValueError as exc:
            results_lines.append(f"#{idx + 1} update_asset 失败: {exc}")
            return

    if has_title:
        meta["title"] = new_title
    if has_folder:
        meta["folder"] = new_folder or None
    if target_space == "team" and eff_team_id:
        meta["space_type"] = "team"
        meta["team_id"] = eff_team_id
        if asset_cvs is not None and (
            asset_cvs.space_type != "team" or asset_cvs.team_id != eff_team_id
        ):
            asset.canvas_id = None
    else:
        if has_space or (asset_cvs is not None and asset_cvs.space_type == "team"):
            meta["space_type"] = "personal"
            meta.pop("team_id", None)
        # Unconditionally detach team canvas link whenever effective space is personal
        if asset_cvs is not None and asset_cvs.space_type == "team":
            asset.canvas_id = None
    meta["saved"] = True

    asset.meta = meta
    flag_modified(asset, "meta")
    asset.updated_at = datetime.now(UTC)
    await db.flush()

    new_changeset_entries.append(
        {
            "kind": "update_asset",
            "asset_id": asset.id,
            "before_meta": before_meta,
            "before_canvas_id": before_canvas_id,
            "created_folder": created_folder,
            "folder_name": new_folder if created_folder else None,
            "folder_space_type": target_space if created_folder else None,
            "team_id": eff_team_id if created_folder else None,
            "after_updated_at": asset.updated_at.isoformat() if asset.updated_at else "",
        }
    )
    _enqueue_library_event(
        deferred_sse_events,
        event_type="library.assets.updated",
        deps=deps,
        space_type=target_space,
        data={"action": "update", "asset_id": asset.id},
    )
    details: list[str] = []
    if has_folder:
        details.append(f"目录「{new_folder}」" if new_folder else "移出目录")
    if has_space:
        details.append("团队空间" if target_space == "team" else "个人空间")
    detail_sfx = f"（{' · '.join(details)}）" if details else ""
    results_lines.append(
        f"#{idx + 1} 已更新素材「{meta.get('title') or asset.id}」({asset.id}){detail_sfx}"
    )
    summary_tags.append("更新素材")


async def handle_manage_asset_folder(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas | None = None,
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> None:
    """Create or delete a user asset folder in personal or team space."""
    uid = str(deps.requester_user_id or "").strip()
    if not uid:
        results_lines.append(f"#{idx + 1} manage_asset_folder 拒绝: 缺少有效的操作用户身份")
        return

    raw_action = str(raw_op.get("action") or "").strip().lower()
    action = "delete" if raw_action in ("remove", "rm") else raw_action
    if action not in ("create", "delete"):
        results_lines.append(
            f"#{idx + 1} manage_asset_folder 失败: 不支持的操作 '{raw_action}'（仅支持 create 或 delete）"
        )
        return

    folder_name = str(
        raw_op.get("name") or raw_op.get("folder_name") or raw_op.get("folder") or ""
    ).strip()
    if not folder_name:
        results_lines.append(f"#{idx + 1} manage_asset_folder 失败: 目录名称不能为空")
        return

    raw_space = str(raw_op.get("space_type") or raw_op.get("space") or "").strip().lower()
    if raw_space and raw_space not in ("personal", "team"):
        results_lines.append(
            f"#{idx + 1} manage_asset_folder 失败: 不支持的 space_type '{raw_space}'（仅支持 personal 或 team）"
        )
        return
    eff_space = raw_space or "personal"
    space_label = "团队空间" if eff_space == "team" else "个人空间"

    eff_tid: str | None = None
    if eff_space == "team":
        req_tid = str(raw_op.get("team_id") or "").strip() or None
        must_fail_closed = bool(
            action == "create"
            or req_tid
            or (canvas is not None and canvas.space_type == "team" and canvas.team_id)
        )
        try:
            eff_tid = await resolve_team_id_for_asset_write(
                db,
                uid,
                req_tid,
                fallback_canvas=canvas,
                raise_http=False,
            )
        except ValueError as exc:
            if must_fail_closed:
                results_lines.append(f"#{idx + 1} manage_asset_folder 失败: {exc}")
                return
            eff_tid = None

    if action == "create":
        try:
            _, created_new = await ensure_user_asset_folder(
                db,
                uid,
                folder_name,
                space_type=eff_space,
                team_id=eff_tid,
                commit=False,
            )
        except ValueError as exc:
            results_lines.append(f"#{idx + 1} manage_asset_folder 失败: {exc}")
            return
        new_changeset_entries.append(
            {
                "kind": "manage_asset_folder",
                "action": "create",
                "user_id": uid,
                "space_type": eff_space,
                "team_id": eff_tid,
                "folder_name": folder_name,
                "created_new": created_new,
            }
        )
        _enqueue_library_event(
            deferred_sse_events,
            event_type="library.assets.updated",
            deps=deps,
            space_type=eff_space,
            data={"action": "folder_create", "folder": folder_name, "space_type": eff_space},
        )
        verb = "创建" if created_new else "确认存在"
        results_lines.append(f"#{idx + 1} 已{verb}素材目录「{folder_name}」（{space_label}）")
        summary_tags.append("管理素材目录")
        return

    try:
        del_kwargs: dict[str, Any] = {"space_type": eff_space, "commit": False}
        if "team_id" in inspect.signature(delete_user_asset_folder).parameters:
            del_kwargs["team_id"] = eff_tid
        del_info = await delete_user_asset_folder(
            db,
            uid,
            folder_name,
            **del_kwargs,
        )
    except PermissionError as exc:
        results_lines.append(f"#{idx + 1} manage_asset_folder 拒绝: {exc}")
        return
    except ValueError as exc:
        results_lines.append(f"#{idx + 1} manage_asset_folder 失败: {exc}")
        return

    affected_ids = list(del_info.get("affected_asset_ids") or [])
    affected_after_updated_at = dict(del_info.get("affected_after_updated_at") or {})
    new_changeset_entries.append(
        {
            "kind": "manage_asset_folder",
            "action": "delete",
            "user_id": uid,
            "space_type": eff_space,
            "team_id": eff_tid,
            "folder_name": folder_name,
            "had_pref_entry": bool(del_info.get("had_pref_entry")),
            "affected_asset_ids": affected_ids,
            "affected_after_updated_at": affected_after_updated_at,
        }
    )
    _enqueue_library_event(
        deferred_sse_events,
        event_type="library.assets.updated",
        deps=deps,
        space_type=eff_space,
        data={"action": "folder_delete", "folder": folder_name, "space_type": eff_space},
    )
    results_lines.append(
        f"#{idx + 1} 已删除素材目录「{folder_name}」"
        f"（{space_label}，已移出 {len(affected_ids)} 项素材目录标签并保留素材）"
    )
    summary_tags.append("管理素材目录")


async def handle_delete_assets(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    results_lines: list[str],
    summary_tags: list[str],
    new_confirmations: list[dict[str, Any]],
) -> None:
    """Validate ownership and emit a HITL `delete_assets` confirmation card."""
    uid = str(deps.requester_user_id or "").strip()
    if not uid:
        results_lines.append(f"#{idx + 1} delete_assets 拒绝: 缺少有效的操作用户身份")
        return

    raw_ids = list(
        dict.fromkeys(
            [
                *_as_str_list(raw_op.get("asset_ids")),
                *_as_str_list(raw_op.get("asset_id")),
                *_as_str_list(raw_op.get("ids")),
                *_as_str_list(raw_op.get("id")),
                *_as_str_list(raw_op.get("targets")),
                *_as_str_list(raw_op.get("target")),
            ]
        )
    )
    if not raw_ids:
        results_lines.append(f"#{idx + 1} delete_assets 失败: 未提供要删除的 asset_ids")
        return

    del_scope = str(raw_op.get("scope") or "library").strip().lower()
    if del_scope in ("personal", "team"):
        results_lines.append(
            f"#{idx + 1} delete_assets 失败: 参数 scope 表示删除范围"
            '（仅支持 "library" 素材库 或 "history" 生成历史），'
            f'而非空间类型（"{del_scope}"）；请省略 scope 或传 "library" / "history"'
        )
        return
    if del_scope not in ("library", "history"):
        results_lines.append(
            f"#{idx + 1} delete_assets 失败: 不支持的删除范围 '{del_scope}'（仅支持 library 或 history）"
        )
        return

    canvas_cache: dict[str, Canvas | None] = {}
    valid_rows: list[tuple[Asset, dict[str, Any]]] = []
    for aid in raw_ids:
        ast = await db.get(Asset, aid)
        if ast is None:
            results_lines.append(f"#{idx + 1} delete_assets 失败: 未找到素材 ({aid})")
            continue
        meta = dict(ast.meta or {})
        if not await is_asset_owner(db, ast, meta, uid, canvas_cache=canvas_cache):
            results_lines.append(
                f"#{idx + 1} delete_assets 拒绝: 无权删除他人创建的素材 ({aid})"
            )
            continue
        if del_scope == "library" and meta.get("deleted_from_library"):
            results_lines.append(
                f"#{idx + 1} delete_assets 失败: 素材 ({aid}) 已从素材库中删除"
            )
            continue
        if del_scope == "history" and meta.get("deleted_from_history"):
            results_lines.append(
                f"#{idx + 1} delete_assets 失败: 素材 ({aid}) 已从生成历史中删除"
            )
            continue
        valid_rows.append((ast, meta))

    if not valid_rows:
        return

    req_id = generate_id("cfm")
    valid_ids: list[str] = []
    titles: list[str] = []
    items: list[dict[str, Any]] = []
    for ast, meta in valid_rows:
        title = str(meta.get("title") or ast.media_type or ast.id).strip()
        valid_ids.append(ast.id)
        titles.append(title)
        items.append(
            {
                "id": ast.id,
                "title": title,
                "media_type": ast.media_type,
                "thumbnail_url": ast.thumbnail_url
                or (ast.public_url if ast.media_type == "image" else None),
                "folder": meta.get("folder"),
                "space_type": str(meta.get("space_type") or "personal"),
            }
        )

    joined_titles = "、".join(titles[:6]) + (
        f" 等 {len(titles)} 项" if len(titles) > 6 else ""
    )
    noun = "生成历史" if del_scope == "history" else "素材"
    confirm_item: dict[str, Any] = {
        "run_id": deps.run_id,
        "thread_id": deps.thread_id,
        "request_id": req_id,
        "kind": "delete_assets",
        "requester_user_id": uid,
        "asset_ids": valid_ids,
        "titles": titles,
        "delete_scope": del_scope,
        "items": items,
        "message": f"Agent 请求删除 {len(valid_rows)} 项{noun}：{joined_titles}",
        "status": "pending",
        "created_at": datetime.now(UTC).isoformat(),
    }
    new_confirmations.append(confirm_item)
    results_lines.append(
        f"#{idx + 1} 已向用户弹出删除素材确认卡片（{len(valid_rows)} 项：{joined_titles}），用户点击确认后会自动删除。"
        f"{HITL_PENDING_DELETE_GUARDRAIL}"
    )
    summary_tags.append("发起删除素材确认")


def _normalize_card_name(raw: Any) -> str:
    return re.sub(r"\s+", " ", str(raw or "").strip()).lstrip("@").strip().lower()


def _resolve_card_in_list(
    cards: list[dict[str, Any]],
    *,
    card_id: str | None = "",
    name: str | None = "",
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Resolve a character card by exact `card_id`, exact primary `name`, or unique `alias`.

    Returns `(matched_card, ambiguous_candidates)`. When >1 cards share the same alias,
    returns `(None, matching_cards)` so callers can emit an explicit disambiguation message.
    """
    clean_cid = str(card_id or "").strip()
    if clean_cid:
        for c in cards:
            if str(c.get("id") or "").strip() == clean_cid:
                return c, []
        return None, []

    clean_low = _normalize_card_name(name)
    if not clean_low:
        return None, []

    for c in cards:
        if _normalize_card_name(c.get("name")) == clean_low:
            return c, []

    alias_hits: list[dict[str, Any]] = []
    for c in cards:
        for al in _parse_alias_tokens(c.get("aliases")):
            if al.lower() == clean_low:
                alias_hits.append(c)
                break
    if len(alias_hits) == 1:
        return alias_hits[0], []
    if len(alias_hits) > 1:
        return None, alias_hits
    return None, []


def _find_card_in_list(
    cards: list[dict[str, Any]],
    *,
    card_id: str | None = "",
    name: str | None = "",
) -> dict[str, Any] | None:
    hit, _ = _resolve_card_in_list(cards, card_id=card_id, name=name)
    return hit


def _find_card_by_primary_name(
    cards: list[dict[str, Any]],
    name: str | None,
) -> dict[str, Any] | None:
    clean_low = _normalize_card_name(name)
    if not clean_low:
        return None
    for c in cards:
        if _normalize_card_name(c.get("name")) == clean_low:
            return c
    return None


def _format_ambiguous_cards(
    cards_with_scope: Sequence[tuple[dict[str, Any], str | None]],
) -> str:
    parts: list[str] = []
    for c, sc in cards_with_scope:
        cname = str(c.get("name") or "").strip().lstrip("@").strip() or "未命名"
        cid = str(c.get("id") or "").strip()
        sc_note = f", {sc}" if sc else ""
        parts.append(f"@{cname} (card_id={cid}{sc_note})" if cid else f"@{cname}")
    return "、".join(parts)


async def handle_delete_character_card(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
    results_lines: list[str],
    summary_tags: list[str],
    new_confirmations: list[dict[str, Any]],
) -> None:
    """Validate scope & folder RBAC and emit HITL `delete_character_cards` confirmation card(s)."""
    raw_scope = str(raw_op.get("scope") or "").strip().lower()
    if raw_scope and raw_scope not in ("canvas", "project", "folder"):
        results_lines.append(
            f"#{idx + 1} delete_character_card 失败: 不支持的作用域 '{raw_scope}'（仅支持 canvas 或 project）"
        )
        return
    top_scope: str | None = (
        "folder"
        if raw_scope in ("project", "folder")
        else ("canvas" if raw_scope == "canvas" else None)
    )

    # Each spec: (explicit_card_id, explicit_name, scope_override, flexible_token)
    specs: list[tuple[str | None, str | None, str | None, str | None]] = []
    raw_cards_list = raw_op.get("cards")
    if isinstance(raw_cards_list, list):
        for entry in raw_cards_list:
            if isinstance(entry, dict):
                c_id = str(entry.get("card_id") or entry.get("id") or "").strip() or None
                c_nm = str(entry.get("name") or "").strip().lstrip("@").strip() or None
                e_sc_raw = str(entry.get("scope") or "").strip().lower()
                e_sc = (
                    "folder"
                    if e_sc_raw in ("project", "folder")
                    else ("canvas" if e_sc_raw == "canvas" else top_scope)
                )
                if c_id or c_nm:
                    specs.append((c_id, c_nm, e_sc, None))
            elif isinstance(entry, str) and entry.strip():
                tok = entry.strip()
                if tok.startswith("chr_"):
                    specs.append((tok, None, top_scope, None))
                else:
                    specs.append((None, None, top_scope, tok))

    for cid_tok in [*_as_str_list(raw_op.get("card_ids")), *_as_str_list(raw_op.get("ids"))]:
        clean_tok = cid_tok.strip()
        if clean_tok.startswith("chr_"):
            specs.append((clean_tok, None, top_scope, None))
        elif clean_tok:
            specs.append((None, None, top_scope, clean_tok))

    for tgt_tok in [*_as_str_list(raw_op.get("targets")), *_as_str_list(raw_op.get("target"))]:
        clean_tok = tgt_tok.strip()
        if clean_tok.startswith("chr_"):
            specs.append((clean_tok, None, top_scope, None))
        elif clean_tok:
            specs.append((None, None, top_scope, clean_tok))

    for nm_tok in _as_str_list(raw_op.get("names")):
        clean_nm = nm_tok.lstrip("@").strip()
        if clean_nm:
            specs.append((None, clean_nm, top_scope, None))

    single_cid = str(raw_op.get("card_id") or raw_op.get("id") or "").strip() or None
    single_nm = str(raw_op.get("name") or "").strip().lstrip("@").strip() or None
    if single_cid or single_nm:
        specs.append((single_cid, single_nm, top_scope, None))

    if not specs:
        results_lines.append(
            f"#{idx + 1} delete_character_card 失败: 请提供要删除的角色 card_id、name 或 cards 列表"
        )
        return

    canvas_cards = [
        dict(c)
        for c in list((canvas.settings or {}).get("character_cards") or [])
        if isinstance(c, dict)
    ]
    folder_obj: CanvasFolder | None = None
    folder_cards: list[dict[str, Any]] = []
    if canvas.folder_id:
        folder_obj = await db.scalar(
            select(CanvasFolder)
            .where(CanvasFolder.id == canvas.folder_id)
            .execution_options(populate_existing=True)
        )
        if folder_obj is not None:
            folder_cards = [
                dict(c)
                for c in list((folder_obj.settings or {}).get("character_cards") or [])
                if isinstance(c, dict)
            ]

    def _match_spec(
        cards: list[dict[str, Any]],
        spec_cid: str | None,
        spec_nm: str | None,
        flex_tok: str | None,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], bool]:
        if flex_tok:
            by_id, _ = _resolve_card_in_list(cards, card_id=flex_tok, name=None)
            if by_id is not None:
                return by_id, [], True
            by_nm, ambig = _resolve_card_in_list(cards, card_id=None, name=flex_tok)
            return by_nm, ambig, False
        hit_c, ambig = _resolve_card_in_list(cards, card_id=spec_cid, name=spec_nm)
        return hit_c, ambig, bool(spec_cid and hit_c is not None)

    resolved_by_scope: dict[str, list[dict[str, Any]]] = {"canvas": [], "folder": []}
    seen_ids_by_scope: dict[str, set[str]] = {"canvas": set(), "folder": set()}

    for spec_cid, spec_nm, spec_scope, flex_tok in specs:
        label = spec_cid or (f"@{spec_nm}" if spec_nm else (flex_tok or "未知角色"))
        if spec_scope == "folder":
            if folder_obj is None:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: 当前画布未归属项目文件夹，不存在项目角色卡 ({label})"
                )
                continue
            hit, ambig, _ = _match_spec(folder_cards, spec_cid, spec_nm, flex_tok)
            if ambig:
                amb_desc = _format_ambiguous_cards([(c, "项目") for c in ambig])
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: "
                    f"别名 {label} 匹配到多张项目角色卡（{amb_desc}），请改传精确 card_id 或角色主名"
                )
                continue
            if hit is None:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: 未在项目角色库中找到目标角色卡 ({label})"
                )
                continue
            hit_id = str(hit.get("id") or "").strip()
            if hit_id and hit_id not in seen_ids_by_scope["folder"]:
                seen_ids_by_scope["folder"].add(hit_id)
                resolved_by_scope["folder"].append(hit)
        elif spec_scope == "canvas":
            hit, ambig, _ = _match_spec(canvas_cards, spec_cid, spec_nm, flex_tok)
            if ambig:
                amb_desc = _format_ambiguous_cards([(c, "画布") for c in ambig])
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: "
                    f"别名 {label} 匹配到多张画布角色卡（{amb_desc}），请改传精确 card_id 或角色主名"
                )
                continue
            if hit is None:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: 未在画布角色库中找到目标角色卡 ({label})"
                )
                continue
            hit_id = str(hit.get("id") or "").strip()
            if hit_id and hit_id not in seen_ids_by_scope["canvas"]:
                seen_ids_by_scope["canvas"].add(hit_id)
                resolved_by_scope["canvas"].append(hit)
        else:
            c_hit, c_ambig, c_by_id = _match_spec(canvas_cards, spec_cid, spec_nm, flex_tok)
            f_hit, f_ambig, f_by_id = (
                _match_spec(folder_cards, spec_cid, spec_nm, flex_tok)
                if folder_obj is not None
                else (None, [], False)
            )
            if c_ambig or f_ambig:
                amb_pairs: list[tuple[dict[str, Any], str | None]] = [
                    *((c, "画布") for c in c_ambig),
                    *((c, "项目") for c in f_ambig),
                ]
                if c_hit is not None and not c_ambig:
                    amb_pairs.append((c_hit, "画布"))
                if f_hit is not None and not f_ambig:
                    amb_pairs.append((f_hit, "项目"))
                amb_desc = _format_ambiguous_cards(amb_pairs)
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: "
                    f"别名 {label} 匹配到多张角色卡（{amb_desc}），请改传精确 card_id"
                )
                continue
            if c_hit is not None and f_hit is not None and not (c_by_id or f_by_id):
                both_desc = _format_ambiguous_cards([(c_hit, "画布"), (f_hit, "项目")])
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: "
                    f"目标 {label} 同时匹配到画布与项目角色卡（{both_desc}），"
                    '请明确指定 scope="canvas" 或 scope="project"（或传 card_id）'
                )
                continue
            if c_hit is not None:
                hit_id = str(c_hit.get("id") or "").strip()
                if hit_id and hit_id not in seen_ids_by_scope["canvas"]:
                    seen_ids_by_scope["canvas"].add(hit_id)
                    resolved_by_scope["canvas"].append(c_hit)
            elif f_hit is not None:
                hit_id = str(f_hit.get("id") or "").strip()
                if hit_id and hit_id not in seen_ids_by_scope["folder"]:
                    seen_ids_by_scope["folder"].add(hit_id)
                    resolved_by_scope["folder"].append(f_hit)
            else:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 失败: 未找到目标角色卡 ({label})"
                )

    # Strictly enforce folder edit permission for project cards (never silently downgrade!)
    if resolved_by_scope["folder"]:
        if folder_obj is None:
            resolved_by_scope["folder"] = []
        elif deps.requester_user_id:
            can_edit_fld, _ = await resolve_folder_access(db, folder_obj, deps.requester_user_id)
            if not can_edit_fld:
                results_lines.append(
                    f"#{idx + 1} delete_character_card 拒绝: 无权编辑项目角色库"
                )
                resolved_by_scope["folder"] = []

    for grp_scope in ("canvas", "folder"):
        grp_cards = resolved_by_scope[grp_scope]
        if not grp_cards:
            continue
        req_id = generate_id("cfm")
        card_ids: list[str] = []
        titles: list[str] = []
        items: list[dict[str, Any]] = []
        for c in grp_cards:
            cid = str(c.get("id") or "").strip()
            cname = str(c.get("name") or "").strip().lstrip("@").strip() or cid
            refs = [str(u).strip() for u in list(c.get("reference_image_urls") or []) if str(u or "").strip()]
            thumb = str(c.get("avatar_url") or "").strip() or (refs[0] if refs else None)
            subtitle = (
                str(c.get("role_tag") or "").strip()
                or str(c.get("description") or "").strip()[:40]
                or None
            )
            card_ids.append(cid)
            titles.append(f"@{cname}")
            items.append(
                {
                    "id": cid,
                    "title": f"@{cname}",
                    "subtitle": subtitle,
                    "thumbnail_url": thumb,
                    "scope": "project" if grp_scope == "folder" else "canvas",
                }
            )
        joined_titles = "、".join(titles[:6]) + (
            f" 等 {len(titles)} 张" if len(titles) > 6 else ""
        )
        scope_noun = "项目" if grp_scope == "folder" else "画布"
        confirm_item: dict[str, Any] = {
            "run_id": deps.run_id,
            "thread_id": deps.thread_id,
            "request_id": req_id,
            "kind": "delete_character_cards",
            "requester_user_id": deps.requester_user_id,
            "card_ids": card_ids,
            "titles": titles,
            "scope": grp_scope,
            "folder_id": folder_obj.id if (grp_scope == "folder" and folder_obj is not None) else None,
            "items": items,
            "message": f"Agent 请求删除 {len(grp_cards)} 张{scope_noun}角色卡：{joined_titles}",
            "status": "pending",
            "created_at": datetime.now(UTC).isoformat(),
        }
        new_confirmations.append(confirm_item)
        results_lines.append(
            f"#{idx + 1} 已向用户弹出删除角色卡确认卡片"
            f"（{len(grp_cards)} 张{scope_noun}角色卡：{joined_titles}），用户点击确认后会自动删除。"
            f"{HITL_PENDING_DELETE_GUARDRAIL}"
        )
        summary_tags.append("发起删除角色卡确认")


async def handle_update_template(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> None:
    """Update an owned non-public WorkflowTemplate's `name`, `description`, and/or `tags`."""
    tpl_id = str(raw_op.get("template_id") or raw_op.get("id") or "").strip()
    if not tpl_id:
        results_lines.append(f"#{idx + 1} update_template 失败: 缺少 template_id")
        return

    tpl = await db.get(WorkflowTemplate, tpl_id)
    if tpl is None:
        results_lines.append(f"#{idx + 1} update_template 失败: 未找到模板 ({tpl_id})")
        return

    accessible_tids = (
        await get_user_team_ids(db, deps.requester_user_id)
        if deps.requester_user_id
        else set()
    )
    if not can_modify_template(tpl, deps.requester_user_id, accessible_team_ids=accessible_tids):
        reason = "系统预置模板不可修改" if tpl.space_type == "public" else "仅模板创建者本人可修改"
        results_lines.append(f"#{idx + 1} update_template 拒绝: {reason} ({tpl_id})")
        return

    name_key = next(
        (k for k in ("name", "title") if k in raw_op and raw_op.get(k) is not None),
        None,
    )
    desc_key = next(
        (k for k in ("description", "desc") if k in raw_op and raw_op.get(k) is not None),
        None,
    )
    has_name = name_key is not None
    has_desc = desc_key is not None
    has_tags = "tags" in raw_op
    if not has_name and not has_desc and not has_tags:
        results_lines.append(
            f"#{idx + 1} update_template 失败: 未提供需要更新的 name、description 或 tags"
        )
        return

    clean_name = ""
    if has_name and name_key is not None:
        clean_name = str(raw_op.get(name_key) or "").strip()[:120]
        if not clean_name:
            results_lines.append(f"#{idx + 1} update_template 失败: 模板名称不能为空")
            return

    before_graph_data = copy.deepcopy(dict(tpl.graph_data or {}))
    before_tags = list(before_graph_data.get("tags") or [])
    before_template = {
        "id": tpl.id,
        "user_id": tpl.user_id,
        "space_type": tpl.space_type,
        "name": tpl.name,
        "description": tpl.description,
        "cover_url": tpl.cover_url,
        "graph_data": before_graph_data,
    }

    if has_name:
        tpl.name = clean_name
    if has_desc and desc_key is not None:
        tpl.description = str(raw_op.get(desc_key) or "").strip()[:500]
    after_tags: list[str] = before_tags
    if has_tags:
        after_tags = _normalize_template_tags(raw_op.get("tags"))
        gdata = copy.deepcopy(dict(tpl.graph_data or {}))
        if after_tags:
            gdata["tags"] = after_tags
        else:
            gdata.pop("tags", None)
        tpl.graph_data = gdata
        flag_modified(tpl, "graph_data")
    tpl.updated_at = datetime.now(UTC)
    await db.flush()

    cs_entry: dict[str, Any] = {
        "kind": "update_template",
        "template_id": tpl.id,
        "before_template": before_template,
        "after_updated_at": tpl.updated_at.isoformat() if tpl.updated_at else "",
    }
    if has_tags:
        cs_entry["before_tags"] = before_tags
        cs_entry["after_tags"] = after_tags
    new_changeset_entries.append(cs_entry)
    _enqueue_library_event(
        deferred_sse_events,
        event_type="library.templates.updated",
        deps=deps,
        space_type=tpl.space_type,
        data={"action": "update", "template_id": tpl.id},
    )
    tag_sfx = (
        f"（标签：{'、'.join(after_tags)}）"
        if (has_tags and after_tags)
        else ("（已清空标签）" if has_tags else "")
    )
    results_lines.append(f"#{idx + 1} 已更新模板「{tpl.name}」({tpl.id}){tag_sfx}")
    summary_tags.append("更新模板")


async def handle_delete_templates(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    results_lines: list[str],
    summary_tags: list[str],
    new_confirmations: list[dict[str, Any]],
) -> None:
    """Validate ownership/non-public guard and emit a HITL `delete_templates` confirmation card."""
    uid = str(deps.requester_user_id or "").strip()
    if not uid:
        results_lines.append(f"#{idx + 1} delete_templates 拒绝: 缺少有效的操作用户身份")
        return

    raw_ids = list(
        dict.fromkeys(
            [
                *_as_str_list(raw_op.get("template_ids")),
                *_as_str_list(raw_op.get("template_id")),
                *_as_str_list(raw_op.get("ids")),
                *_as_str_list(raw_op.get("id")),
                *_as_str_list(raw_op.get("targets")),
                *_as_str_list(raw_op.get("target")),
            ]
        )
    )
    if not raw_ids:
        results_lines.append(f"#{idx + 1} delete_templates 失败: 未提供要删除的 template_ids")
        return

    accessible_tids = await get_user_team_ids(db, uid)
    valid_tpls: list[WorkflowTemplate] = []
    for tid in raw_ids:
        tpl = await db.get(WorkflowTemplate, tid)
        if tpl is None:
            results_lines.append(f"#{idx + 1} delete_templates 失败: 未找到模板 ({tid})")
            continue
        if not can_modify_template(tpl, uid, accessible_team_ids=accessible_tids):
            reason = "系统预置模板不可删除" if tpl.space_type == "public" else "仅模板创建者本人可删除"
            results_lines.append(f"#{idx + 1} delete_templates 拒绝: {reason} ({tid})")
            continue
        valid_tpls.append(tpl)

    if not valid_tpls:
        return

    req_id = generate_id("cfm")
    valid_ids = [t.id for t in valid_tpls]
    titles = [t.name for t in valid_tpls]
    items = [
        {
            "id": t.id,
            "title": t.name,
            "subtitle": str(t.description or "").strip()[:60] or None,
            "thumbnail_url": t.cover_url,
            "space_type": t.space_type,
        }
        for t in valid_tpls
    ]
    joined_titles = "、".join(titles[:6]) + (
        f" 等 {len(titles)} 个" if len(titles) > 6 else ""
    )
    confirm_item: dict[str, Any] = {
        "run_id": deps.run_id,
        "thread_id": deps.thread_id,
        "request_id": req_id,
        "kind": "delete_templates",
        "requester_user_id": uid,
        "template_ids": valid_ids,
        "titles": titles,
        "items": items,
        "message": f"Agent 请求删除 {len(valid_tpls)} 个工作流模板：{joined_titles}",
        "status": "pending",
        "created_at": datetime.now(UTC).isoformat(),
    }
    new_confirmations.append(confirm_item)
    results_lines.append(
        f"#{idx + 1} 已向用户弹出删除模板确认卡片（{len(valid_tpls)} 个：{joined_titles}），用户点击确认后会自动删除。"
        f"{HITL_PENDING_DELETE_GUARDRAIL}"
    )
    summary_tags.append("发起删除模板确认")


async def _resolve_folder_card_canvas_ids(
    db: AsyncSession,
    folder: CanvasFolder,
    card: dict[str, Any],
    *,
    uid: str | None,
    fallback_canvas_id: str,
) -> list[str]:
    """Return ordered accessible canvas IDs in `folder`, prioritizing canvases owning `card['source_node_ids']`."""
    ordered: list[str] = []
    src_nids = [
        str(s).strip()
        for s in list(card.get("source_node_ids") or [])
        if str(s or "").strip()
    ]
    if src_nids:
        owner_canvases = (
            await db.scalars(
                select(Canvas)
                .join(CanvasNode, CanvasNode.canvas_id == Canvas.id)
                .where(Canvas.folder_id == folder.id, CanvasNode.id.in_(src_nids))
                .order_by(Canvas.updated_at.desc())
                .limit(20)
            )
        ).all()
        for oc in owner_canvases:
            if oc.id not in ordered and (not uid or await has_canvas_access(db, oc, uid)):
                ordered.append(oc.id)

    sibling_canvases = (
        await db.scalars(
            select(Canvas)
            .where(Canvas.folder_id == folder.id)
            .order_by(Canvas.updated_at.desc())
            .limit(20)
        )
    ).all()
    for sc in sibling_canvases:
        if sc.id not in ordered and (not uid or await has_canvas_access(db, sc, uid)):
            ordered.append(sc.id)

    if fallback_canvas_id and fallback_canvas_id not in ordered:
        ordered.append(fallback_canvas_id)
    return ordered


async def _find_copy_source_card(
    *,
    copy_from_card_id: str,
    from_canvas_id: str | None,
    from_folder_id: str | None,
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
) -> tuple[dict[str, Any] | None, list[str], str | None, str | None]:
    """Locate a source character card with strict read-access verification.

    Returns `(card_dict, candidate_canvas_ids, source_owner_id, error_msg)`.
    """
    uid = str(deps.requester_user_id or "").strip() or None
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"

    if from_folder_id:
        src_fld = await db.get(CanvasFolder, from_folder_id)
        if src_fld is None:
            return None, [], None, f"失败: 未找到来源项目文件夹 ({from_folder_id})"
        if uid:
            if not await has_folder_access(db, src_fld, uid):
                return None, [], None, f"拒绝: 无权访问来源项目文件夹 ({from_folder_id})"
        elif from_folder_id != canvas.folder_id:
            return None, [], None, f"拒绝: 无权访问来源项目文件夹 ({from_folder_id})"
        f_cards = [
            dict(c)
            for c in list((src_fld.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
        hit = _find_card_in_list(f_cards, card_id=copy_from_card_id, name=None)
        if hit is None:
            return None, [], None, f"失败: 未在来源项目中找到角色卡 ({copy_from_card_id})"
        cand_cids = await _resolve_folder_card_canvas_ids(
            db, src_fld, hit, uid=uid, fallback_canvas_id=deps.canvas_id
        )
        return hit, cand_cids, src_fld.user_id, None

    if from_canvas_id:
        src_cvs = await db.get(Canvas, from_canvas_id)
        if src_cvs is None:
            return None, [], None, f"失败: 未找到来源画布 ({from_canvas_id})"
        if uid:
            if not await has_canvas_access(db, src_cvs, uid):
                return None, [], None, f"拒绝: 无权访问来源画布 ({from_canvas_id})"
        elif from_canvas_id != canvas.id:
            return None, [], None, f"拒绝: 无权访问来源画布 ({from_canvas_id})"
        c_cards = [
            dict(c)
            for c in list((src_cvs.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
        hit = _find_card_in_list(c_cards, card_id=copy_from_card_id, name=None)
        if hit is not None:
            return hit, [src_cvs.id], src_cvs.user_id, None
        if src_cvs.folder_id:
            src_fld = await db.get(CanvasFolder, src_cvs.folder_id)
            if src_fld is not None and (not uid or await has_folder_access(db, src_fld, uid)):
                f_cards = [
                    dict(c)
                    for c in list((src_fld.settings or {}).get("character_cards") or [])
                    if isinstance(c, dict)
                ]
                f_hit = _find_card_in_list(f_cards, card_id=copy_from_card_id, name=None)
                if f_hit is not None:
                    cand_cids = await _resolve_folder_card_canvas_ids(
                        db, src_fld, f_hit, uid=uid, fallback_canvas_id=src_cvs.id
                    )
                    if src_cvs.id not in cand_cids:
                        cand_cids.insert(0, src_cvs.id)
                    return f_hit, cand_cids, src_fld.user_id, None
        return None, [], None, f"失败: 未在来源画布中找到角色卡 ({copy_from_card_id})"

    # Auto-search: current canvas & folder first, then bounded accessible folders & canvases
    cur_c_cards = [
        dict(c)
        for c in list((canvas.settings or {}).get("character_cards") or [])
        if isinstance(c, dict)
    ]
    hit = _find_card_in_list(cur_c_cards, card_id=copy_from_card_id, name=None)
    if hit is not None:
        return hit, [canvas.id], canvas.user_id, None

    if canvas.folder_id:
        cur_fld = await db.get(CanvasFolder, canvas.folder_id)
        if cur_fld is not None:
            f_cards = [
                dict(c)
                for c in list((cur_fld.settings or {}).get("character_cards") or [])
                if isinstance(c, dict)
            ]
            f_hit = _find_card_in_list(f_cards, card_id=copy_from_card_id, name=None)
            if f_hit is not None:
                cand_cids = await _resolve_folder_card_canvas_ids(
                    db, cur_fld, f_hit, uid=uid, fallback_canvas_id=canvas.id
                )
                return f_hit, cand_cids, cur_fld.user_id, None

    if not uid:
        return None, [], None, f"失败: 未找到来源角色卡 ({copy_from_card_id})"

    accessible_tids = await get_user_team_ids(db, uid)
    granted_fids = list(
        (
            await db.scalars(
                select(EditPermissionGrant.resource_id).where(
                    EditPermissionGrant.grantee_user_id == uid,
                    EditPermissionGrant.resource_type == "folder",
                )
            )
        ).all()
    )
    granted_cids = list(
        (
            await db.scalars(
                select(EditPermissionGrant.resource_id).where(
                    EditPermissionGrant.grantee_user_id == uid,
                    EditPermissionGrant.resource_type == "canvas",
                )
            )
        ).all()
    )
    fld_clauses: list[Any] = [CanvasFolder.user_id == uid]
    cvs_clauses: list[Any] = [Canvas.user_id == uid]
    if accessible_tids:
        fld_clauses.append(
            (CanvasFolder.space_type == "team") & CanvasFolder.team_id.in_(list(accessible_tids))
        )
        cvs_clauses.append(
            (Canvas.space_type == "team") & Canvas.team_id.in_(list(accessible_tids))
        )
    if granted_fids:
        fld_clauses.append(CanvasFolder.id.in_(granted_fids))
        cvs_clauses.append(Canvas.folder_id.in_(granted_fids))
    if granted_cids:
        cvs_clauses.append(Canvas.id.in_(granted_cids))

    def _card_id_prefilter(settings_col: Any) -> Any:
        if is_pg:
            return cast(settings_col, JSONB).contains(
                {"character_cards": [{"id": copy_from_card_id}]}
            )
        return cast(settings_col, String).contains(copy_from_card_id)

    cand_folders = (
        await db.scalars(
            select(CanvasFolder)
            .where(
                or_(*fld_clauses),
                _card_id_prefilter(CanvasFolder.settings),
            )
            .order_by(CanvasFolder.updated_at.desc())
            .limit(80)
            .execution_options(populate_existing=True)
        )
    ).all()
    for cfld in cand_folders:
        if not await has_folder_access(db, cfld, uid):
            continue
        f_cards = [
            dict(c)
            for c in list((cfld.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
        f_hit = _find_card_in_list(f_cards, card_id=copy_from_card_id, name=None)
        if f_hit is not None:
            cand_cids = await _resolve_folder_card_canvas_ids(
                db, cfld, f_hit, uid=uid, fallback_canvas_id=deps.canvas_id
            )
            return f_hit, cand_cids, cfld.user_id, None

    cand_canvases = (
        await db.scalars(
            select(Canvas)
            .where(
                or_(*cvs_clauses),
                _card_id_prefilter(Canvas.settings),
            )
            .order_by(Canvas.updated_at.desc())
            .limit(80)
            .execution_options(populate_existing=True)
        )
    ).all()
    for ccvs in cand_canvases:
        if not await has_canvas_access(db, ccvs, uid):
            continue
        c_cards = [
            dict(c)
            for c in list((ccvs.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
        c_hit = _find_card_in_list(c_cards, card_id=copy_from_card_id, name=None)
        if c_hit is not None:
            return c_hit, [ccvs.id], ccvs.user_id, None

    return None, [], None, f"失败: 未找到可访问的来源角色卡 ({copy_from_card_id})"


async def handle_upsert_character_card(
    *,
    idx: int,
    raw_op: dict[str, Any],
    deps: AgentDeps,
    db: AsyncSession,
    canvas: Canvas,
    is_pg: bool,
    resolve_node: Callable[[str | None], CanvasNode | None],
    touch_node: Callable[[str], None],
    get_accessible_tids: Callable[[], Any],
    results_lines: list[str],
    summary_tags: list[str],
    new_changeset_entries: list[dict[str, Any]],
    deferred_sse_events: list[tuple[str, CanvasEvent]],
) -> bool:
    """Create, update, rename, incrementally edit, or cross-canvas copy a Character Card.

    Returns True when character cards were mutated (so caller refreshes `deps.character_cards`).
    """
    uid = str(deps.requester_user_id or "").strip() or None
    allow_unauth_same_canvas = uid is None

    # 1) Optional cross-canvas / cross-project copy base
    copied_base: dict[str, Any] | None = None
    copy_from_id = str(raw_op.get("copy_from_card_id") or "").strip()
    if copy_from_id:
        from_cid = str(raw_op.get("from_canvas_id") or "").strip() or None
        from_fid = (
            str(raw_op.get("from_folder_id") or raw_op.get("from_project_id") or "").strip()
            or None
        )
        src_card, src_cids, src_owner_id, copy_err = await _find_copy_source_card(
            copy_from_card_id=copy_from_id,
            from_canvas_id=from_cid,
            from_folder_id=from_fid,
            deps=deps,
            db=db,
            canvas=canvas,
        )
        if copy_err is not None or src_card is None:
            results_lines.append(f"#{idx + 1} upsert_character_card {copy_err}")
            return False

        primary_src_cid = src_cids[0] if src_cids else deps.canvas_id
        auth_cids_to_try = src_cids or [deps.canvas_id]
        live_urls = await resolve_character_card_live_urls(db, primary_src_cid, src_card)

        async def _authorize_copied_url(cand_url: str) -> bool:
            if not cand_url or _is_non_image_media_url(cand_url):
                return False
            for cand_cid in auth_cids_to_try:
                ok_u, _ = await _authorize_media_url(
                    cand_url,
                    deps=deps,
                    db=db,
                    allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
                    canvas_id_override=cand_cid,
                )
                if ok_u:
                    return True
            return False

        auth_copied_urls: list[str] = []
        for u in live_urls:
            if await _authorize_copied_url(u) and u not in auth_copied_urls:
                auth_copied_urls.append(u)

        raw_src_avatar = str(src_card.get("avatar_url") or "").strip()
        copied_avatar: str | None = None
        if raw_src_avatar and await _authorize_copied_url(raw_src_avatar):
            copied_avatar = raw_src_avatar
        if not copied_avatar and auth_copied_urls:
            copied_avatar = auth_copied_urls[0]

        copied_base = {
            k: v for k, v in copy.deepcopy(src_card).items() if not str(k).startswith("_")
        }
        copied_base.pop("id", None)
        copied_base["source_node_ids"] = []
        copied_base["reference_image_urls"] = auth_copied_urls
        copied_base["avatar_url"] = copied_avatar
        # Authorize copied `voice_reference_audio_url` across source canvas candidates; strip if unauthorized
        raw_copied_vref = str(copied_base.get("voice_reference_audio_url") or "").strip()
        if raw_copied_vref:
            copied_vref_ok = False
            if not _is_forbidden_active_media_url(raw_copied_vref) and not _is_pure_image_media_url(
                raw_copied_vref
            ):
                for cand_cid in auth_cids_to_try:
                    ok_cvr, _ = await _authorize_media_url(
                        raw_copied_vref,
                        deps=deps,
                        db=db,
                        allow_unauthenticated_same_canvas=(
                            allow_unauth_same_canvas and cand_cid == deps.canvas_id
                        ),
                        canvas_id_override=cand_cid,
                    )
                    if ok_cvr:
                        copied_vref_ok = True
                        break
            if copied_vref_ok:
                copied_base["voice_reference_audio_url"] = raw_copied_vref
            else:
                copied_base.pop("voice_reference_audio_url", None)
                strip_dangling_voice_clone_model_spec(copied_base)

        # Strip personal Volcengine Ark Asset ID whenever copying from a different owner!
        if not uid or not src_owner_id or str(src_owner_id) != uid:
            copied_base["ark_asset_id"] = None
            if is_private_voice_clone_id(copied_base.get("voice_id")):
                copied_base.pop("voice_id", None)

        # Verify `uid` strictly owns `copied_base["voice_clone_id"]` (`status == "ready"`), otherwise strip it
        raw_copied_vcl = str(copied_base.get("voice_clone_id") or "").strip()
        if raw_copied_vcl:
            owned_copied_vcl = (
                await db.scalar(
                    select(UserVoiceClone).where(
                        UserVoiceClone.id == raw_copied_vcl,
                        UserVoiceClone.user_id == uid,
                        UserVoiceClone.status == "ready",
                    )
                )
                if uid
                else None
            )
            if owned_copied_vcl is None:
                copied_base.pop("voice_clone_id", None)
                strip_dangling_voice_clone_model_spec(copied_base)
            else:
                copied_base["voice_clone_id"] = owned_copied_vcl.id
        strip_dangling_voice_clone_model_spec(copied_base)

    # 2) Load current canvas cards & optional folder (locked in canonical PG order after Canvas)
    canvas_cards = copy.deepcopy(
        [
            dict(c)
            for c in list((canvas.settings or {}).get("character_cards") or [])
            if isinstance(c, dict)
        ]
    )
    folder_obj: CanvasFolder | None = None
    folder_cards: list[dict[str, Any]] = []
    target_card_id = str(raw_op.get("card_id") or raw_op.get("id") or "").strip()
    req_scope = str(raw_op.get("scope") or "").strip().lower()

    # Always load `folder_cards` when `canvas.folder_id` is set and scope is not pinned to `"canvas"`
    # so updating an existing project card by name/alias edits it in-place instead of shadowing it!
    need_folder = bool(canvas.folder_id and req_scope != "canvas")
    if need_folder and canvas.folder_id:
        fld_stmt = (
            select(CanvasFolder)
            .where(CanvasFolder.id == canvas.folder_id)
            .execution_options(populate_existing=True)
        )
        if is_pg:
            fld_stmt = fld_stmt.with_for_update()
        folder_obj = await db.scalar(fld_stmt)
        if folder_obj is not None:
            folder_cards = copy.deepcopy(
                [
                    dict(c)
                    for c in list((folder_obj.settings or {}).get("character_cards") or [])
                    if isinstance(c, dict)
                ]
            )

    has_name_param = "name" in raw_op and raw_op.get("name") is not None
    raw_clean_name = (
        re.sub(r"\s+", " ", str(raw_op.get("name") or "").strip()).lstrip("@").strip()[:48]
        if has_name_param
        else ""
    )
    if has_name_param and not raw_clean_name:
        results_lines.append(f"#{idx + 1} upsert_character_card 失败: 角色名称不能为空")
        return False

    # 3) Determine target scope & existing card (respecting strict folder RBAC & alias disambiguation)
    is_folder = False
    target_folder: CanvasFolder | None = None
    existing_card: dict[str, Any] | None = None
    lookup_name = raw_clean_name or str((copied_base or {}).get("name") or "").strip()

    if target_card_id:
        hit_folder = (
            _find_card_in_list(folder_cards, card_id=target_card_id, name=None)
            if folder_obj is not None
            else None
        )
        hit_canvas = _find_card_in_list(canvas_cards, card_id=target_card_id, name=None)
        if req_scope in ("project", "folder"):
            if folder_obj is None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 当前画布未归属项目文件夹"
                )
                return False
            if uid:
                can_edit_fld, _ = await resolve_folder_access(db, folder_obj, uid)
                if not can_edit_fld:
                    results_lines.append(
                        f"#{idx + 1} upsert_character_card 拒绝: 无权编辑项目角色库"
                    )
                    return False
            if hit_folder is None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 未在项目角色库中找到角色卡 ({target_card_id})"
                )
                return False
            is_folder = True
            target_folder = folder_obj
            existing_card = hit_folder
        elif req_scope == "canvas":
            if hit_canvas is None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 未在画布角色库中找到角色卡 ({target_card_id})"
                )
                return False
            existing_card = hit_canvas
        else:
            if hit_folder is not None and hit_canvas is None:
                if uid and folder_obj is not None:
                    can_edit_fld, _ = await resolve_folder_access(db, folder_obj, uid)
                    if not can_edit_fld:
                        results_lines.append(
                            f"#{idx + 1} upsert_character_card 拒绝: 无权编辑项目角色库"
                        )
                        return False
                is_folder = True
                target_folder = folder_obj
                existing_card = hit_folder
            elif hit_canvas is not None:
                existing_card = hit_canvas
            else:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 未找到目标角色卡 ({target_card_id})"
                )
                return False
    elif req_scope in ("project", "folder") and canvas.folder_id and folder_obj is not None:
        can_edit_fld = True
        if uid:
            can_edit_fld, _ = await resolve_folder_access(db, folder_obj, uid)
        f_hit, f_ambig = (
            _resolve_card_in_list(folder_cards, card_id=None, name=lookup_name)
            if lookup_name
            else (None, [])
        )
        if f_ambig:
            amb_desc = _format_ambiguous_cards([(c, "项目") for c in f_ambig])
            results_lines.append(
                f"#{idx + 1} upsert_character_card 失败: "
                f"别名 @{lookup_name} 匹配到多张项目角色卡（{amb_desc}），请改传精确 card_id 或角色主名"
            )
            return False
        if can_edit_fld:
            is_folder = True
            target_folder = folder_obj
            existing_card = f_hit
        elif f_hit is not None:
            results_lines.append(
                f"#{idx + 1} upsert_character_card 拒绝: 无权编辑项目角色库"
            )
            return False
        else:
            c_hit, c_ambig = (
                _resolve_card_in_list(canvas_cards, card_id=None, name=lookup_name)
                if lookup_name
                else (None, [])
            )
            if c_ambig:
                amb_desc = _format_ambiguous_cards([(c, "画布") for c in c_ambig])
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: "
                    f"别名 @{lookup_name} 匹配到多张画布角色卡（{amb_desc}），请改传精确 card_id 或角色主名"
                )
                return False
            existing_card = c_hit
    elif req_scope == "canvas":
        if lookup_name:
            c_hit, c_ambig = _resolve_card_in_list(canvas_cards, card_id=None, name=lookup_name)
            if c_ambig:
                amb_desc = _format_ambiguous_cards([(c, "画布") for c in c_ambig])
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: "
                    f"别名 @{lookup_name} 匹配到多张画布角色卡（{amb_desc}），请改传精确 card_id 或角色主名"
                )
                return False
            existing_card = c_hit
    else:
        # Unspecified scope: check canvas cards and project folder cards to avoid shadowing existing project cards
        if lookup_name:
            c_hit, c_ambig = _resolve_card_in_list(canvas_cards, card_id=None, name=lookup_name)
            f_hit, f_ambig = (
                _resolve_card_in_list(folder_cards, card_id=None, name=lookup_name)
                if folder_obj is not None
                else (None, [])
            )
            if c_ambig or f_ambig:
                amb_pairs: list[tuple[dict[str, Any], str | None]] = [
                    *((c, "画布") for c in c_ambig),
                    *((c, "项目") for c in f_ambig),
                ]
                if c_hit is not None and not c_ambig:
                    amb_pairs.append((c_hit, "画布"))
                if f_hit is not None and not f_ambig:
                    amb_pairs.append((f_hit, "项目"))
                amb_desc = _format_ambiguous_cards(amb_pairs)
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: "
                    f"别名 @{lookup_name} 匹配到多张角色卡（{amb_desc}），请改传精确 card_id"
                )
                return False
            if c_hit is not None and f_hit is not None:
                if _normalize_card_name(c_hit.get("name")) != _normalize_card_name(f_hit.get("name")):
                    amb_desc = _format_ambiguous_cards([(c_hit, "画布"), (f_hit, "项目")])
                    results_lines.append(
                        f"#{idx + 1} upsert_character_card 失败: "
                        f"别名 @{lookup_name} 同时匹配到画布与项目中的不同角色卡（{amb_desc}），请改传精确 card_id"
                    )
                    return False
                existing_card = c_hit
            elif c_hit is not None:
                existing_card = c_hit
            elif f_hit is not None and folder_obj is not None:
                can_edit_fld = True
                if uid:
                    can_edit_fld, _ = await resolve_folder_access(db, folder_obj, uid)
                if not can_edit_fld:
                    f_nm = str(f_hit.get("name") or lookup_name).strip().lstrip("@").strip()
                    results_lines.append(
                        f"#{idx + 1} upsert_character_card 拒绝: 角色 @{f_nm} 属于项目角色库，"
                        "当前用户无权编辑项目角色库（如需在当前画布创建独立副本，请显式指定 scope=\"canvas\"）"
                    )
                    return False
                is_folder = True
                target_folder = folder_obj
                existing_card = f_hit

    prev_cards = folder_cards if (is_folder and target_folder is not None) else canvas_cards
    if is_folder and target_folder is not None:
        is_shared_target_scope = bool(
            target_folder.space_type == "team"
            or (target_folder.user_id and uid and str(target_folder.user_id) != uid)
        )
    else:
        is_shared_target_scope = bool(
            canvas.space_type == "team"
            or (canvas.user_id and uid and str(canvas.user_id) != uid)
        )

    shared_scope_cids: list[str] | None = None

    async def _is_voice_url_shared_safe(cand_url: str) -> bool:
        nonlocal shared_scope_cids
        clean_u = str(cand_url or "").strip()
        if (
            not clean_u
            or _is_forbidden_active_media_url(clean_u)
            or _is_pure_image_media_url(clean_u)
        ):
            return False
        if not is_internal_storage_url(clean_u, deps.storage):
            return bool(_is_public_http_url(clean_u))
        obj_key = extract_storage_object_key(clean_u, storage=deps.storage)
        if not obj_key or _is_forbidden_active_media_url(obj_key):
            return False
        if shared_scope_cids is None:
            if is_folder and target_folder is not None:
                sib_ids = list(
                    (
                        await db.scalars(
                            select(Canvas.id).where(Canvas.folder_id == target_folder.id)
                        )
                    ).all()
                )
                shared_scope_cids = list(dict.fromkeys([deps.canvas_id, *sib_ids]))
            else:
                shared_scope_cids = [deps.canvas_id]
        for scid in shared_scope_cids:
            if not await is_storage_object_key_authorized(
                obj_key,
                db=db,
                requester_user_id=None,
                canvas_id=scid,
                allow_unauthenticated_same_canvas=True,
            ):
                return False
        return True

    async def _authorize_voice_ref_audio_url(
        cand_url: str, *, require_shared: bool
    ) -> tuple[bool, bool]:
        """Return `(is_authorized_for_requester, is_shared_safe_if_required)`."""
        clean_u = str(cand_url or "").strip()
        if (
            not clean_u
            or _is_forbidden_active_media_url(clean_u)
            or _is_pure_image_media_url(clean_u)
        ):
            return False, False
        ok_u, _ = await _authorize_media_url(
            clean_u,
            deps=deps,
            db=db,
            allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
        )
        if not ok_u:
            return False, False
        if require_shared and not await _is_voice_url_shared_safe(clean_u):
            return True, False
        return True, True

    # If copying into a shared/team target scope, strip any personal/non-shared voice reference or clone
    if copied_base is not None and is_shared_target_scope:
        cp_vref = str(copied_base.get("voice_reference_audio_url") or "").strip()
        if cp_vref and not await _is_voice_url_shared_safe(cp_vref):
            copied_base.pop("voice_reference_audio_url", None)
            cp_vref = ""
        if copied_base.get("voice_clone_id") and not cp_vref:
            copied_base.pop("voice_clone_id", None)
            copied_base.pop("voice_model_spec", None)

    # 4) Resolve final `clean_name` and check rename collisions (preserve primary name on alias lookup!)
    matched_by_alias = bool(
        existing_card is not None
        and not target_card_id
        and raw_clean_name
        and _normalize_card_name(existing_card.get("name")) != raw_clean_name.lower()
    )
    if raw_clean_name and not matched_by_alias:
        clean_name = raw_clean_name
    elif existing_card is not None:
        clean_name = (
            str(existing_card.get("name") or "").strip().lstrip("@").strip()[:48]
        )
    elif copied_base is not None:
        clean_name = (
            str(copied_base.get("name") or "").strip().lstrip("@").strip()[:48]
        )
    else:
        clean_name = ""

    if not clean_name:
        results_lines.append(f"#{idx + 1} upsert_character_card 失败: 角色名称不能为空")
        return False

    before_card_snap = copy.deepcopy(existing_card) if existing_card is not None else None
    if existing_card is not None:
        orig_cid = str(existing_card.get("id") or "").strip()
        orig_name_low = _normalize_card_name(existing_card.get("name"))
        base_cards = [
            c
            for c in prev_cards
            if (orig_cid and str(c.get("id") or "").strip() != orig_cid)
            or (not orig_cid and _normalize_card_name(c.get("name")) != orig_name_low)
        ]
        if clean_name.lower() != orig_name_low:
            collision = _find_card_by_primary_name(base_cards, clean_name)
            if collision is not None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 角色名称 @{clean_name} 已存在，无法重命名冲突"
                )
                return False
    else:
        base_cards = list(prev_cards)
        if len(base_cards) >= MAX_CHARACTER_CARDS:
            scope_label_lim = "项目角色库" if is_folder else "当前画布角色库"
            results_lines.append(
                f"#{idx + 1} upsert_character_card 失败: "
                f"{scope_label_lim}已达上限（最多 {MAX_CHARACTER_CARDS} 张角色卡），"
                "请先使用 delete_character_card 删除不再使用的角色卡后再新建"
            )
            return False

    # 5) Collect & authorize attachments (`attachment_index` / `attachment_indices`, images only)
    att_indices: list[int] = []
    if "attachment_index" in raw_op and raw_op.get("attachment_index") is not None:
        a_idx, a_err = _parse_attachment_index(raw_op.get("attachment_index"), deps.attachments)
        if a_err is not None or a_idx is None:
            results_lines.append(f"#{idx + 1} upsert_character_card 失败: {a_err}")
            return False
        att_indices.append(a_idx)
    if "attachment_indices" in raw_op and raw_op.get("attachment_indices") is not None:
        raw_att_list = raw_op.get("attachment_indices")
        if not isinstance(raw_att_list, list):
            results_lines.append(
                f"#{idx + 1} upsert_character_card 失败: attachment_indices 必须是整数列表"
            )
            return False
        for raw_ai in raw_att_list:
            a_idx, a_err = _parse_attachment_index(raw_ai, deps.attachments)
            if a_err is not None or a_idx is None:
                results_lines.append(f"#{idx + 1} upsert_character_card 失败: {a_err}")
                return False
            if a_idx not in att_indices:
                att_indices.append(a_idx)

    att_urls: list[str] = []
    skipped_non_image_notes: list[str] = []
    for a_idx in att_indices:
        raw_att = deps.attachments[a_idx]
        validated_att, att_val_err = await _validate_attachment_media(
            raw_att, deps=deps, db=db
        )
        if att_val_err is not None or validated_att is None:
            results_lines.append(f"#{idx + 1} upsert_character_card {att_val_err}")
            return False
        att_mt = _infer_attachment_media_type(raw_att, str(validated_att["mime_type"] or ""))
        au = str(validated_att["url"] or "").strip()
        if att_mt != "image" or _is_non_image_media_url(au):
            skipped_non_image_notes.append(f"附件 #{a_idx}（{att_mt} 非图片）")
            continue
        if au and au not in att_urls:
            att_urls.append(au)

    # Pre-route synonym fields `add_reference_images` / `add_images` / `add_refs` (and remove counterparts)
    extra_add_ref_urls: list[str] = []
    extra_add_src_tokens: list[str] = []
    extra_asset_ids: list[str] = []
    for syn_k in ("add_reference_images", "add_images", "add_refs"):
        for tok in _as_str_list(raw_op.get(syn_k)):
            clean_tok = tok.strip()
            if not clean_tok:
                continue
            if is_internal_storage_url(clean_tok, deps.storage) or _looks_like_url_token(clean_tok):
                extra_add_ref_urls.append(clean_tok)
            elif clean_tok.startswith("ast_") and resolve_node(clean_tok) is None:
                extra_asset_ids.append(clean_tok)
            else:
                extra_add_src_tokens.append(clean_tok)

    extra_rem_ref_urls: list[str] = []
    extra_rem_src_tokens: list[str] = []
    for syn_k in ("remove_reference_images", "remove_images", "remove_refs"):
        for tok in _as_str_list(raw_op.get(syn_k)):
            clean_tok = tok.strip()
            if not clean_tok:
                continue
            if is_internal_storage_url(clean_tok, deps.storage) or _looks_like_url_token(clean_tok):
                extra_rem_ref_urls.append(clean_tok)
            else:
                extra_rem_src_tokens.append(clean_tok)

    # 6) Collect & authorize library assets (`asset_id` / `asset_ids`, images & video thumbnails only)
    req_asset_ids = list(
        dict.fromkeys(
            [
                *_as_str_list(raw_op.get("asset_id")),
                *_as_str_list(raw_op.get("asset_ids")),
                *extra_asset_ids,
            ]
        )
    )
    asset_urls: list[str] = []
    if req_asset_ids:
        acc_tids = await get_accessible_tids()
        for aid in req_asset_ids:
            ast = await db.get(Asset, aid)
            ast_cvs = (
                await db.get(Canvas, ast.canvas_id)
                if (ast is not None and ast.canvas_id and ast.canvas_id != canvas.id)
                else (canvas if (ast is not None and ast.canvas_id == canvas.id) else None)
            )
            auth_cids: set[str] = set()
            if (
                ast_cvs is not None
                and ast_cvs.id != canvas.id
                and uid
                and await has_canvas_access(db, ast_cvs, uid)
            ):
                auth_cids.add(ast_cvs.id)
            if ast is None or not _is_asset_authorized(
                ast,
                canvas=canvas,
                requester_user_id=uid,
                asset_canvas=ast_cvs,
                authorized_canvas_ids=auth_cids,
                accessible_team_ids=acc_tids,
            ):
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 素材不存在或无权访问 ({aid})"
                )
                return False
            ast_mt = str(ast.media_type or "").strip().lower()
            if ast_mt == "image":
                cand_u = str(ast.public_url or "").strip()
                if not cand_u or cand_u.startswith("node://") or _is_non_image_media_url(cand_u):
                    results_lines.append(
                        f"#{idx + 1} upsert_character_card 失败: 图片素材 ({aid}) 缺少可用图片链接"
                    )
                    return False
            elif ast_mt == "video":
                raw_pub = str(ast.public_url or "").strip()
                cand_thumb = str(ast.thumbnail_url or "").strip()
                if (
                    not cand_thumb
                    or cand_thumb.startswith("node://")
                    or cand_thumb == raw_pub
                    or _is_non_image_media_url(cand_thumb)
                    or "x-tos-process=" in cand_thumb.lower()
                    or "x-oss-process=" in cand_thumb.lower()
                ):
                    results_lines.append(
                        f"#{idx + 1} upsert_character_card 失败: "
                        f"视频素材 ({aid}) 缺少可用的静态图片缩略图，无法绑定为角色参考图"
                    )
                    return False
                cand_u = cand_thumb
            else:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: "
                    f"角色参考图仅支持图片或含封面的视频素材，不支持 {ast_mt or '非图片'} 素材 ({aid})"
                )
                return False
            u_ok, _ = await _authorize_media_url(
                cand_u,
                deps=deps,
                db=db,
                allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
                canvas_id_override=ast.canvas_id or deps.canvas_id,
            )
            if not u_ok:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 素材链接未授权或不安全 ({aid})"
                )
                return False
            if cand_u not in asset_urls:
                asset_urls.append(cand_u)

    # 7) Validate explicit `reference_image_urls`, `add_reference_image_urls`, and `avatar_url`
    has_ref_urls_param = "reference_image_urls" in raw_op
    explicit_ref_urls = [u for u in _as_str_list(raw_op.get("reference_image_urls")) if u]
    add_ref_urls = list(
        dict.fromkeys(
            [
                *(u for u in _as_str_list(raw_op.get("add_reference_image_urls")) if u),
                *extra_add_ref_urls,
            ]
        )
    )
    rem_ref_urls = list(
        dict.fromkeys(
            [
                *(u for u in _as_str_list(raw_op.get("remove_reference_image_urls")) if u),
                *extra_rem_ref_urls,
            ]
        )
    )

    for check_u in (*explicit_ref_urls, *add_ref_urls):
        if _is_non_image_media_url(check_u):
            results_lines.append(
                f"#{idx + 1} upsert_character_card 失败: 角色参考图仅支持图片链接，拒绝绑定非图片媒体"
            )
            return False
        ok_u, _ = await _authorize_media_url(
            check_u,
            deps=deps,
            db=db,
            allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
        )
        if not ok_u:
            results_lines.append(
                f"#{idx + 1} upsert_character_card 拒绝: 无权绑定未授权或不安全的参考图链接"
            )
            return False

    has_avatar_param = "avatar_url" in raw_op
    explicit_avatar_url: str | None = None
    if has_avatar_param and raw_op.get("avatar_url") is not None:
        cand_av = str(raw_op.get("avatar_url") or "").strip()
        if cand_av:
            if _is_non_image_media_url(cand_av):
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 失败: 角色头像仅支持图片链接，拒绝绑定非图片媒体"
                )
                return False
            ok_av, _ = await _authorize_media_url(
                cand_av,
                deps=deps,
                db=db,
                allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
            )
            if not ok_av:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 无权绑定未授权或不安全的头像链接"
                )
                return False
            explicit_avatar_url = cand_av

    # 8) Build merged card base (existing -> copy base -> overrides)
    if existing_card is not None:
        merged_card: dict[str, Any] = copy.deepcopy(existing_card)
        if copied_base is not None:
            for k, v in copied_base.items():
                if k not in ("id", "created_at"):
                    merged_card[k] = v
    elif copied_base is not None:
        merged_card = copy.deepcopy(copied_base)
    else:
        merged_card = {}

    merged_card["name"] = clean_name
    for field_key in (
        "role_tag",
        "description",
        "negative_prompt",
        "voice_id",
        "voice_model_spec",
    ):
        if raw_op.get(field_key) is not None:
            merged_card[field_key] = raw_op.get(field_key)

    has_explicit_vref = "voice_reference_audio_url" in raw_op
    if has_explicit_vref:
        raw_vref_val = raw_op.get("voice_reference_audio_url")
        cand_vref = "" if raw_vref_val is None else str(raw_vref_val).strip()
        if not cand_vref:
            merged_card["voice_reference_audio_url"] = None
        else:
            ok_vr, shared_vr_ok = await _authorize_voice_ref_audio_url(
                cand_vref, require_shared=is_shared_target_scope
            )
            if not ok_vr:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 无权绑定未授权或不安全的参考音频链接"
                )
                return False
            if not shared_vr_ok:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 团队或共享角色卡不能绑定个人私有存储参考音频链接"
                )
                return False
            merged_card["voice_reference_audio_url"] = cand_vref

    explicit_vcl_row: UserVoiceClone | None = None
    if "voice_clone_id" in raw_op:
        raw_vcl_val = raw_op.get("voice_clone_id")
        cand_vcl = "" if raw_vcl_val is None else str(raw_vcl_val).strip()
        if not cand_vcl:
            merged_card["voice_clone_id"] = None
        else:
            vcl_row_explicit = (
                await db.scalar(
                    select(UserVoiceClone).where(
                        UserVoiceClone.id == cand_vcl,
                        UserVoiceClone.user_id == uid,
                        UserVoiceClone.status == "ready",
                    )
                )
                if uid
                else None
            )
            if vcl_row_explicit is None:
                results_lines.append(
                    f"#{idx + 1} upsert_character_card 拒绝: 指定的音色复刻资产不存在、未就绪或无访问权限"
                )
                return False
            explicit_vcl_row = vcl_row_explicit
            merged_card["voice_clone_id"] = vcl_row_explicit.id
            if not str(raw_op.get("voice_model_spec") or "").strip():
                merged_card["voice_model_spec"] = (
                    f"{vcl_row_explicit.provider}:{vcl_row_explicit.target_model}"
                )
            vcl_src_cand = str(vcl_row_explicit.source_audio_url or "").strip()
            if not has_explicit_vref and vcl_src_cand:
                ok_vsrc, shared_vsrc_ok = await _authorize_voice_ref_audio_url(
                    vcl_src_cand, require_shared=is_shared_target_scope
                )
                if ok_vsrc and shared_vsrc_ok:
                    merged_card["voice_reference_audio_url"] = vcl_src_cand

    if "ark_asset_id" in raw_op:
        merged_card["ark_asset_id"] = raw_op.get("ark_asset_id")

    # Alias merging: `aliases` (replace), `alias` (singular merge), `add_aliases` / `remove_aliases`
    has_replace_aliases = "aliases" in raw_op
    singular_aliases = (
        _parse_alias_tokens(raw_op.get("alias")) if raw_op.get("alias") is not None else []
    )
    add_alias_tokens = [
        *_parse_alias_tokens(raw_op.get("add_aliases")),
        *_parse_alias_tokens(raw_op.get("add_alias")),
    ]
    rem_alias_tokens = [
        *_parse_alias_tokens(raw_op.get("remove_aliases")),
        *_parse_alias_tokens(raw_op.get("remove_alias")),
    ]
    if has_replace_aliases or singular_aliases or add_alias_tokens or rem_alias_tokens:
        if has_replace_aliases:
            cur_als = (
                []
                if raw_op.get("aliases") is None
                else _parse_alias_tokens(raw_op.get("aliases"))
            )
        else:
            cur_als = _parse_alias_tokens(merged_card.get("aliases"))
        seen_al_low = {a.lower() for a in cur_als}
        for extra_al in (*singular_aliases, *add_alias_tokens):
            if extra_al.lower() not in seen_al_low:
                seen_al_low.add(extra_al.lower())
                cur_als.append(extra_al)
        if rem_alias_tokens:
            rem_low = {a.lower() for a in rem_alias_tokens}
            cur_als = [a for a in cur_als if a.lower() not in rem_low]
        merged_card["aliases"] = cur_als

    # 9) Resolve `source_nodes` + incremental `add_source_nodes` / `remove_source_nodes`
    has_src_node_param = any(
        k in raw_op for k in ("source_node_ids", "source_nodes", "source_node")
    )
    src_node_tokens = [
        *_as_str_list(raw_op.get("source_node_ids")),
        *_as_str_list(
            raw_op.get("source_nodes")
            if "source_nodes" in raw_op
            else raw_op.get("source_node")
        ),
    ]
    add_src_tokens = [
        *_as_str_list(raw_op.get("add_source_nodes")),
        *_as_str_list(raw_op.get("add_source_node_ids")),
        *extra_add_src_tokens,
    ]
    rem_src_tokens = [
        *_as_str_list(raw_op.get("remove_source_nodes")),
        *_as_str_list(raw_op.get("remove_source_node_ids")),
        *extra_rem_src_tokens,
    ]

    async def _collect_node_urls(nd: CanvasNode) -> list[str]:
        if is_group_node(nd):
            return []
        out_nd = dict(nd.output or {})
        cand_u = ""
        if nd.node_type == "image":
            raw_u = str(out_nd.get("url") or "").strip()
            if raw_u and not _is_non_image_media_url(raw_u):
                cand_u = raw_u
        elif nd.node_type == "video":
            raw_vid_u = str(out_nd.get("url") or "").strip()
            for fk in ("last_frame_url", "thumbnail_url"):
                cand_v = str(out_nd.get(fk) or "").strip()
                if (
                    cand_v
                    and cand_v != raw_vid_u
                    and "x-tos-process=" not in cand_v.lower()
                    and "x-oss-process=" not in cand_v.lower()
                    and not _is_non_image_media_url(cand_v)
                ):
                    cand_u = cand_v
                    break
        else:
            return []
        if not cand_u:
            return []
        ok_p, _ = await _authorize_media_url(
            cand_u,
            deps=deps,
            db=db,
            allow_unauthenticated_same_canvas=allow_unauth_same_canvas,
        )
        return [cand_u] if ok_p else []

    def _collect_all_node_output_urls(nd: CanvasNode) -> set[str]:
        out_nd = dict(nd.output or {})
        found: set[str] = set()
        for k_u in ("url", "last_frame_url", "thumbnail_url"):
            u_val = str(out_nd.get(k_u) or "").strip()
            if u_val:
                found.add(u_val)
        for v_item in list(out_nd.get("versions") or []):
            if isinstance(v_item, dict):
                for k_u in ("url", "last_frame_url", "thumbnail_url"):
                    u_val = str(v_item.get(k_u) or "").strip()
                    if u_val:
                        found.add(u_val)
        return found

    explicit_voice_tok = str(
        raw_op.get("voice_node")
        or raw_op.get("voice_reference_node")
        or raw_op.get("audio_node")
        or ""
    ).strip()
    auto_voice_node: CanvasNode | None = None

    resolved_replace_sids: list[str] = []
    replace_src_urls: list[str] = []
    for stok in src_node_tokens:
        snd = resolve_node(stok)
        if snd is not None and not is_group_node(snd):
            if snd.node_type == "audio" and not explicit_voice_tok and auto_voice_node is None:
                auto_voice_node = snd
                touch_node(snd.id)
                continue
            if snd.node_type not in ("image", "video"):
                skipped_non_image_notes.append(
                    f"节点「{snd.title or snd.id}」（{snd.node_type} 非视觉节点）"
                )
                continue
            if snd.id not in resolved_replace_sids:
                resolved_replace_sids.append(snd.id)
            for su in await _collect_node_urls(snd):
                if su not in replace_src_urls:
                    replace_src_urls.append(su)
            touch_node(snd.id)

    cur_refs = [u for u in _as_str_list(merged_card.get("reference_image_urls")) if u]
    existing_src_nids = _as_str_list(merged_card.get("source_node_ids"))
    explicit_replace_refs = bool(raw_op.get("replace_refs") is True)
    guard_merge_instead_of_replace = bool(
        existing_card is not None
        and (cur_refs or existing_src_nids)
        and has_src_node_param
        and not has_ref_urls_param
        and (bool(att_indices) or bool(req_asset_ids))
        and not explicit_replace_refs
    )

    if has_src_node_param and not guard_merge_instead_of_replace:
        eff_src_nids: list[str] = list(resolved_replace_sids)
    else:
        eff_src_nids = list(dict.fromkeys([*existing_src_nids, *resolved_replace_sids]))

    add_src_urls: list[str] = []
    for stok in add_src_tokens:
        snd = resolve_node(stok)
        if snd is not None and not is_group_node(snd):
            if snd.node_type == "audio" and not explicit_voice_tok and auto_voice_node is None:
                auto_voice_node = snd
                touch_node(snd.id)
                continue
            if snd.node_type not in ("image", "video"):
                skipped_non_image_notes.append(
                    f"节点「{snd.title or snd.id}」（{snd.node_type} 非视觉节点）"
                )
                continue
            if snd.id not in eff_src_nids:
                eff_src_nids.append(snd.id)
            for su in await _collect_node_urls(snd):
                if su not in add_src_urls:
                    add_src_urls.append(su)
            touch_node(snd.id)

    voice_target_nd: CanvasNode | None = None
    if explicit_voice_tok:
        cand_vnd = resolve_node(explicit_voice_tok)
        if cand_vnd is None:
            db_vnd = await db.get(CanvasNode, explicit_voice_tok)
            if db_vnd is not None and db_vnd.canvas_id == deps.canvas_id:
                cand_vnd = db_vnd
        if cand_vnd is None or is_group_node(cand_vnd) or cand_vnd.node_type != "audio":
            results_lines.append(
                f"#{idx + 1} upsert_character_card 失败: 未找到有效的参考音频节点 ({explicit_voice_tok})"
            )
            return False
        voice_target_nd = cand_vnd
        touch_node(cand_vnd.id)
    elif auto_voice_node is not None:
        voice_target_nd = auto_voice_node

    async def _bind_voice_from_audio_node(
        aud_nd: CanvasNode, *, _visited: set[str] | None = None
    ) -> None:
        seen = _visited or set()
        if aud_nd.id in seen or len(seen) >= 3:
            return
        seen.add(aud_nd.id)
        aud_out = dict(aud_nd.output or {})
        aud_cfg = dict(aud_nd.config or {})
        aud_params = dict(aud_cfg.get("params") or {})
        vcl_id = str(
            aud_out.get("voice_clone_id") or aud_params.get("voice_clone_id") or ""
        ).strip()
        aud_src_tag = (
            str(aud_out.get("source") or "").strip().lower()
        )
        is_synthesized_tts = bool(vcl_id) or (
            bool(aud_cfg.get("model"))
            and aud_src_tag not in ("upload", "clip", "extracted")
        )
        if is_synthesized_tts:
            # CRITICAL SAFETY: NEVER bind a synthesized TTS node's `output.url` (spoken target lines)
            # as `voice_reference_audio_url`!
            if vcl_id and uid:
                vcl_row = await db.scalar(
                    select(UserVoiceClone).where(
                        UserVoiceClone.id == vcl_id,
                        UserVoiceClone.user_id == uid,
                        UserVoiceClone.status == "ready",
                    )
                )
                if vcl_row is not None:
                    cand_vsrc = str(vcl_row.source_audio_url or "").strip()
                    ok_vsrc, shared_vsrc_ok = (
                        await _authorize_voice_ref_audio_url(
                            cand_vsrc, require_shared=is_shared_target_scope
                        )
                        if cand_vsrc
                        else (False, False)
                    )
                    if not is_shared_target_scope:
                        merged_card["voice_clone_id"] = vcl_row.id
                        merged_card["voice_model_spec"] = (
                            f"{vcl_row.provider}:{vcl_row.target_model}"
                        )
                        if ok_vsrc:
                            merged_card["voice_reference_audio_url"] = cand_vsrc
                        return
                    if ok_vsrc and shared_vsrc_ok:
                        merged_card["voice_clone_id"] = vcl_row.id
                        merged_card["voice_model_spec"] = (
                            f"{vcl_row.provider}:{vcl_row.target_model}"
                        )
                        merged_card["voice_reference_audio_url"] = cand_vsrc
                        return
            in_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge)
                        .where(
                            CanvasEdge.canvas_id == deps.canvas_id,
                            CanvasEdge.target_node_id == aud_nd.id,
                        )
                        .order_by(CanvasEdge.created_at.asc(), CanvasEdge.id.asc())
                    )
                ).all()
            )
            for ie in in_edges:
                if _is_derived_provenance_edge(ie):
                    continue
                up_nd = resolve_node(ie.source_node_id)
                if up_nd is None:
                    cand_up = await db.get(CanvasNode, ie.source_node_id)
                    if cand_up is not None and cand_up.canvas_id == deps.canvas_id:
                        up_nd = cand_up
                if up_nd is not None and not is_group_node(up_nd) and up_nd.node_type == "audio":
                    touch_node(up_nd.id)
                    await _bind_voice_from_audio_node(up_nd, _visited=seen)
                    return
            return

        ref_url = str(aud_out.get("url") or "").strip()
        if ref_url:
            ok_ref, shared_ref_ok = await _authorize_voice_ref_audio_url(
                ref_url, require_shared=is_shared_target_scope
            )
            if ok_ref and shared_ref_ok:
                merged_card["voice_reference_audio_url"] = ref_url
                if uid:
                    cached_vcl = await db.scalar(
                        select(UserVoiceClone)
                        .where(
                            UserVoiceClone.user_id == uid,
                            UserVoiceClone.source_audio_url == ref_url,
                            UserVoiceClone.status == "ready",
                        )
                        .order_by(UserVoiceClone.updated_at.desc())
                    )
                    if cached_vcl is not None:
                        merged_card["voice_clone_id"] = cached_vcl.id
                        merged_card["voice_model_spec"] = (
                            f"{cached_vcl.provider}:{cached_vcl.target_model}"
                        )

    if voice_target_nd is not None:
        await _bind_voice_from_audio_node(voice_target_nd)

    # On shared/team cards, never leave an explicitly bound personal `voice_clone_id`
    # without a shared-safe reference audio URL.
    if explicit_vcl_row is not None and is_shared_target_scope:
        final_shared_vref = str(merged_card.get("voice_reference_audio_url") or "").strip()
        if not final_shared_vref or not await _is_voice_url_shared_safe(final_shared_vref):
            results_lines.append(
                f"#{idx + 1} upsert_character_card 拒绝: "
                "团队或共享角色卡绑定个人音色复刻时，必须同时提供团队共享可访问的参考音频"
            )
            return False

    removed_src_nids: set[str] = set()
    removed_node_urls: set[str] = set()
    for rtok in rem_src_tokens:
        rnd = resolve_node(rtok)
        if rnd is not None and not is_group_node(rnd):
            removed_src_nids.add(rnd.id)
            removed_node_urls.update(_collect_all_node_output_urls(rnd))
            touch_node(rnd.id)
        else:
            clean_rtok = rtok.strip()
            if clean_rtok in eff_src_nids:
                removed_src_nids.add(clean_rtok)
                db_rnd = await db.get(CanvasNode, clean_rtok)
                if db_rnd is not None:
                    removed_node_urls.update(_collect_all_node_output_urls(db_rnd))

    if removed_src_nids:
        eff_src_nids = [sid for sid in eff_src_nids if sid not in removed_src_nids]

    if eff_src_nids:
        merged_card["source_node_ids"] = eff_src_nids
    elif has_src_node_param or removed_src_nids:
        merged_card["source_node_ids"] = []

    # 10) Compute final `reference_image_urls` & `avatar_url` + 6-image overflow tracking
    cur_avatar = str(merged_card.get("avatar_url") or "").strip()
    has_incremental_ops = bool(
        add_ref_urls or rem_ref_urls or add_src_urls or removed_node_urls
    )
    has_direct_bind = bool(att_urls or asset_urls)

    truncated_refs = False
    removed_url_set: set[str] = set()
    refs_updated = False
    new_refs = list(cur_refs)

    use_replace_mode = (
        (has_ref_urls_param or has_src_node_param) and not guard_merge_instead_of_replace
    )
    if use_replace_mode:
        combined = list(
            dict.fromkeys(
                [
                    *replace_src_urls,
                    *explicit_ref_urls,
                    *add_src_urls,
                    *att_urls,
                    *asset_urls,
                    *add_ref_urls,
                ]
            )
        )
        explicit_keep = (
            set(explicit_ref_urls)
            | set(add_ref_urls)
            | set(att_urls)
            | set(asset_urls)
            | set(add_src_urls)
        )
        removed_url_set = (set(rem_ref_urls) | removed_node_urls) - explicit_keep
        combined = [u for u in combined if u not in removed_url_set]
        if combined or (has_ref_urls_param and raw_op.get("reference_image_urls") == []):
            new_refs = combined
            refs_updated = True
    elif has_incremental_ops or has_direct_bind or guard_merge_instead_of_replace:
        explicit_retain = (
            set(replace_src_urls)
            | set(add_ref_urls)
            | set(att_urls)
            | set(asset_urls)
            | set(add_src_urls)
        )
        removed_url_set = (set(rem_ref_urls) | removed_node_urls) - explicit_retain
        kept_refs = [u for u in cur_refs if u not in removed_url_set]
        new_refs = list(
            dict.fromkeys(
                [
                    *kept_refs,
                    *replace_src_urls,
                    *add_src_urls,
                    *att_urls,
                    *asset_urls,
                    *add_ref_urls,
                ]
            )
        )
        refs_updated = True

    if len(new_refs) > MAX_CARD_REF_IMAGES:
        truncated_refs = True
        new_refs = new_refs[:MAX_CARD_REF_IMAGES]

    if refs_updated:
        merged_card["reference_image_urls"] = new_refs

    # Recompute `avatar_url` cleanly
    if has_avatar_param:
        merged_card["avatar_url"] = (
            explicit_avatar_url if explicit_avatar_url else (new_refs[0] if new_refs else None)
        )
    elif refs_updated:
        if (
            not cur_avatar
            or cur_avatar in removed_url_set
            or (use_replace_mode and cur_avatar not in new_refs)
        ):
            merged_card["avatar_url"] = new_refs[0] if new_refs else None

    # 11) Sanitize, persist & broadcast SSE
    sanitized = sanitize_character_cards(
        [*base_cards, merged_card], max_items=MAX_CHARACTER_CARDS
    )
    saved_entry = next(
        (
            c
            for c in sanitized
            if str(c.get("name") or "").strip().lower() == clean_name.lower()
        ),
        merged_card,
    )
    if eff_src_nids or "source_node_ids" in merged_card:
        saved_entry["source_node_ids"] = list(eff_src_nids)

    card_id_val = str(saved_entry.get("id") or "")
    ref_cnt = len(list(saved_entry.get("reference_image_urls") or []))
    src_cnt = len(eff_src_nids)

    if is_folder and target_folder is not None:
        f_settings = dict(target_folder.settings or {})
        f_settings["character_cards"] = sanitized
        target_folder.settings = f_settings
        target_folder.updated_at = datetime.now(UTC)
        flag_modified(target_folder, "settings")
        sibling_cids = list(
            (
                await db.scalars(
                    select(Canvas.id).where(Canvas.folder_id == target_folder.id)
                )
            ).all()
        )
        ev_payload = {
            "scope": "folder",
            "folder_id": target_folder.id,
            "items": sanitized,
        }
        for cid in list(dict.fromkeys([deps.canvas_id, *sibling_cids])):
            deferred_sse_events.append(
                (
                    cid,
                    CanvasEvent(
                        type="canvas.character_cards.updated",
                        canvas_id=cid,
                        run_id=deps.run_id or None,
                        thread_id=deps.thread_id if cid == deps.canvas_id else None,
                        data=ev_payload,
                    ),
                )
            )
    else:
        c_settings = dict(canvas.settings or {})
        c_settings["character_cards"] = sanitized
        canvas.settings = c_settings
        flag_modified(canvas, "settings")
        deferred_sse_events.append(
            (
                deps.canvas_id,
                CanvasEvent(
                    type="canvas.character_cards.updated",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data={"scope": "canvas", "items": sanitized},
                ),
            )
        )

    new_changeset_entries.append(
        {
            "kind": "upsert_character_card",
            "scope": "folder" if is_folder else "canvas",
            "folder_id": (
                target_folder.id if (is_folder and target_folder is not None) else None
            ),
            "card_id": card_id_val,
            "before_card": before_card_snap,
            "before_cards": prev_cards,
        }
    )
    scope_label = "项目角色库" if is_folder else "当前画布角色库"
    dyn_note = f"，绑定源节点 {src_cnt} 个" if src_cnt and not ref_cnt else ""
    ark_note = "，已绑定方舟人像资产" if saved_entry.get("ark_asset_id") else ""
    voice_note = (
        "，已绑定复刻音色"
        if saved_entry.get("voice_clone_id")
        else ("，已绑定参考音色" if saved_entry.get("voice_reference_audio_url") else "")
    )
    trunc_note = (
        f"；注意：角色参考图上限为 {MAX_CARD_REF_IMAGES} 张，超出部分未写入"
        if truncated_refs
        else ""
    )
    skip_note = (
        f"；已跳过非图片项：{'、'.join(skipped_non_image_notes)}"
        if skipped_non_image_notes
        else ""
    )
    results_lines.append(
        f"#{idx + 1} 已保存角色卡 @{clean_name} 至{scope_label}"
        f"（参考图 {ref_cnt} 张{dyn_note}{ark_note}{voice_note}） "
        f"[card_id={card_id_val}]{trunc_note}{skip_note}"
    )
    summary_tags.append("保存角色卡")
    return True
