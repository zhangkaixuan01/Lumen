"""Canvas public link sharing, read-only preview, and deep cloning endpoints."""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import (
    can_manage_canvas,
    get_accessible_canvas,
    has_canvas_access,
    user_display_name,
)
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.thread import Thread
from app.models.user import User
from app.schemas.canvas import CanvasRead, EdgeRead, NodeRead, ThreadRead
from app.storage import StoredObject, get_storage_provider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
)
from app.storage.base import StorageObjectTooLargeError

router = APIRouter(prefix="/canvases", tags=["canvas-shares"])


@router.post("/{canvas_id}/share")
async def enable_canvas_share_link(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Enable public read-only sharing & cloning link for a canvas."""
    canvas = await get_accessible_canvas(db, canvas_id, current_user.id)
    if not await can_manage_canvas(db, canvas, current_user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅画布创建者可管理公开分享")

    c_settings = dict(canvas.settings or {})
    c_settings["shared_public"] = True
    canvas.settings = c_settings
    flag_modified(canvas, "settings")
    await db.commit()
    return {"canvas_id": canvas.id, "shared_public": True}


@router.get("/{canvas_id}/shared", response_model=CanvasRead)
async def get_shared_canvas_readonly(
    canvas_id: str,
    db: AsyncSession = Depends(get_db),
) -> CanvasRead:
    """Public read-only view for link recipients before or after login."""
    stmt = (
        select(Canvas)
        .where(Canvas.id == canvas_id)
        .options(selectinload(Canvas.nodes), selectinload(Canvas.edges))
    )
    canvas = await db.scalar(stmt)
    if canvas is None or not bool((canvas.settings or {}).get("shared_public")):
        raise HTTPException(status_code=404, detail="分享画布不存在或未开启公开分享")

    out = CanvasRead.model_validate(canvas)
    out.owner_id = canvas.user_id
    if canvas.user_id:
        owner = await db.get(User, canvas.user_id)
        out.owner_name = user_display_name(owner)
    out.can_edit = False
    out.access_role = "viewer"
    out.pending_request_id = None
    out.threads = []
    # Strip private conversation summaries, memories & internal comments from public shared view
    safe_settings = {
        k: v
        for k, v in dict(out.settings or {}).items()
        if k not in ("thread_summaries", "memories", "comments")
    }
    out.settings = safe_settings
    return out


@router.post("/{canvas_id}/clone", response_model=CanvasRead, status_code=status.HTTP_201_CREATED)
async def clone_canvas_to_personal(
    canvas_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CanvasRead:
    """Deep-clone a shared/team/owned canvas into the current user's personal space."""
    stmt = (
        select(Canvas)
        .where(Canvas.id == canvas_id)
        .options(selectinload(Canvas.nodes), selectinload(Canvas.edges))
    )
    src = await db.scalar(stmt)
    if src is None:
        raise HTTPException(status_code=404, detail="源画布不存在")

    is_shared = bool((src.settings or {}).get("shared_public"))
    if not is_shared and not await has_canvas_access(db, src, current_user.id):
        raise HTTPException(status_code=403, detail="无权克隆该画布")

    cloned_settings = dict(src.settings or {})
    cloned_settings["shared_public"] = False
    cloned_settings.pop("thread_summaries", None)
    if src.user_id != current_user.id:
        cloned_settings.pop("memories", None)
        cloned_settings.pop("comments", None)

    new_canvas = Canvas(
        user_id=current_user.id,
        title=f"{src.title} (副本)",
        description=src.description,
        space_type="personal",
        folder_id=None,
        cover_url=src.cover_url,
        viewport=dict(src.viewport or {}),
        settings=cloned_settings,
    )
    db.add(new_canvas)
    await db.flush()

    reception = Thread(canvas_id=new_canvas.id, role="reception_desk", title="主对话")
    db.add(reception)

    storage = get_storage_provider()
    cloned_objects: dict[str, StoredObject] = {}
    cloned_assets: dict[str, Asset] = {}

    async def _can_clone_storage_key(src_key: str) -> bool:
        # 1. Caller themselves is authorized to read this storage key
        if await is_storage_object_key_authorized(
            src_key,
            db=db,
            requester_user_id=current_user.id,
            canvas_id=src.id,
            allow_unauthenticated_same_canvas=False,
        ):
            return True

        # 2. Only publicly shared canvases grant cross-user media cloning beyond caller's own ACL
        if not is_shared:
            return False

        key_lower = src_key.lower()
        # 2a. Media strictly scoped to the shared canvas itself (`canvas/{src.id}/...`)
        if key_lower.startswith(f"canvas/{src.id.lower()}/"):
            return True

        # 2b. Personal public canvas: only `src.user_id` could edit it, so owner-scoped uploads
        #     placed on `src` (`users/{src.user_id}/...`) were legitimately shared by `src.user_id`.
        if src.space_type == "personal":
            return bool(src.user_id and key_lower.startswith(f"users/{src.user_id.lower()}/"))

        # 2c. Team public canvas: NEVER impersonate `src.user_id` (other team editors can PATCH
        #     nodes on `src`). Allow only Assets explicitly bound to `src.id` or saved to `src.team_id`.
        if src.space_type == "team":
            matching_assets = (
                await db.scalars(
                    select(Asset).where(
                        or_(
                            Asset.object_key == src_key,
                            func.lower(Asset.object_key) == key_lower,
                        )
                    )
                )
            ).all()
            for ast in matching_assets:
                if ast.canvas_id == src.id:
                    return True
                ast_meta = dict(ast.meta or {})
                if (
                    src.team_id
                    and ast_meta.get("space_type") == "team"
                    and bool(ast_meta.get("saved"))
                    and not ast_meta.get("deleted_from_library")
                ):
                    ast_team_id = str(ast_meta.get("team_id") or "").strip() or None
                    if not ast_team_id and ast.canvas_id:
                        ast_cvs = await db.get(Canvas, ast.canvas_id)
                        if (
                            ast_cvs is not None
                            and ast_cvs.space_type == "team"
                            and ast_cvs.team_id
                        ):
                            ast_team_id = ast_cvs.team_id
                    if ast_team_id == src.team_id:
                        return True
        return False

    async def _clone_internal_media(
        raw_url: str | None,
        *,
        object_key: str | None = None,
        media_type: str = "image",
        mime_hint: str | None = None,
        title: str = "",
    ) -> tuple[StoredObject, Asset] | None:
        url_str = str(raw_url or "").strip()
        raw_ok = str(object_key or "").strip()
        url_is_internal = is_internal_storage_url(url_str, storage=storage)
        ok_is_internal = bool(
            raw_ok
            and (
                is_internal_storage_url(raw_ok, storage=storage)
                or not raw_ok.lower().startswith(("http://", "https://"))
            )
        )
        if not url_is_internal and not ok_is_internal:
            return None
        url_key = extract_storage_object_key(url_str, storage=storage) if url_is_internal else None
        ok_key = (
            extract_storage_object_key("", object_key=raw_ok, storage=storage)
            if ok_is_internal
            else None
        )
        if (url_is_internal and url_key is None) or (ok_is_internal and ok_key is None):
            return None
        if url_key is not None and ok_key is not None and url_key != ok_key:
            return None
        src_key = url_key or ok_key
        if src_key is None:
            return None
        if src_key in cloned_objects:
            return cloned_objects[src_key], cloned_assets[src_key]

        if not await _can_clone_storage_key(src_key):
            return None

        try:
            raw_bytes = await storage.get_bytes(src_key, max_bytes=150 * 1024 * 1024)
        except (StorageObjectTooLargeError, Exception):
            return None
        if raw_bytes is None:
            return None

        eff_ct = (
            (mime_hint or "").split(";", 1)[0].strip().lower()
            or mimetypes.guess_type(src_key)[0]
            or "application/octet-stream"
        )
        dst_key = storage.build_object_key(
            category=f"canvas/{new_canvas.id}/cloned",
            filename=Path(src_key).name,
            content_type=eff_ct,
        )
        stored = await storage.put_bytes(raw_bytes, object_key=dst_key, content_type=eff_ct)
        cloned_asset = Asset(
            canvas_id=new_canvas.id,
            media_type=media_type if media_type in ("image", "video", "audio", "text") else "image",
            storage_provider=stored.provider,
            object_key=stored.object_key,
            public_url=stored.public_url,
            thumbnail_url=stored.thumbnail_url,
            mime_type=stored.content_type,
            file_size=stored.size,
            meta={
                "user_id": current_user.id,
                "title": title or Path(src_key).name,
                "space_type": "personal",
                "saved": False,
            },
        )
        db.add(cloned_asset)
        await db.flush()
        cloned_objects[src_key] = stored
        cloned_assets[src_key] = cloned_asset
        return stored, cloned_asset

    if new_canvas.cover_url:
        cloned_cover = await _clone_internal_media(
            new_canvas.cover_url, media_type="image", title=f"{src.title} 封面"
        )
        if cloned_cover is not None:
            new_canvas.cover_url = cloned_cover[0].public_url

    if isinstance(cloned_settings.get("character_cards"), list):
        remapped_cards = []
        for card in cloned_settings["character_cards"]:
            if not isinstance(card, dict):
                remapped_cards.append(card)
                continue
            card_copy = dict(card)
            if isinstance(card_copy.get("reference_image_urls"), list):
                new_ref_urls: list[str] = []
                for ref_u in card_copy["reference_image_urls"]:
                    if isinstance(ref_u, str) and ref_u.strip():
                        cl_ref = await _clone_internal_media(
                            ref_u, media_type="image", title=str(card_copy.get("name") or "角色参考图")
                        )
                        new_ref_urls.append(cl_ref[0].public_url if cl_ref is not None else ref_u)
                card_copy["reference_image_urls"] = new_ref_urls
            remapped_cards.append(card_copy)
        cloned_settings["character_cards"] = remapped_cards
        new_canvas.settings = cloned_settings
        flag_modified(new_canvas, "settings")

    id_map: dict[str, str] = {}
    for sn in src.nodes:
        prefix = "nod_grp" if (sn.config or {}).get("is_group") else "nod"
        id_map[sn.id] = generate_id(prefix)

    _PARAM_URL_KEYS = (
        "first_frame_url",
        "last_frame_url",
        "reference_image_url",
        "reference_audio_url",
        "reference_video_url",
        "mask_url",
    )

    new_nodes: list[CanvasNode] = []
    for sn in src.nodes:
        cfg = dict(sn.config or {})
        if isinstance(cfg.get("member_node_ids"), list):
            cfg["member_node_ids"] = [
                id_map[str(x)] for x in cfg["member_node_ids"] if str(x) in id_map
            ]
        if isinstance(cfg.get("stacked_node_ids"), list):
            cfg["stacked_node_ids"] = [id_map.get(str(x), str(x)) for x in cfg["stacked_node_ids"]]
        if isinstance(cfg.get("playlist_clips"), list):
            remapped_clips = []
            for clip in cfg["playlist_clips"]:
                if isinstance(clip, dict):
                    c_copy = dict(clip)
                    if c_copy.get("source_node_id") in id_map:
                        c_copy["source_node_id"] = id_map[c_copy["source_node_id"]]
                    if isinstance(c_copy.get("url"), str) and c_copy["url"].strip():
                        cl_clip = await _clone_internal_media(
                            c_copy["url"],
                            media_type="video",
                            title=str(c_copy.get("title") or sn.title or "片段"),
                        )
                        if cl_clip is not None:
                            c_copy["url"] = cl_clip[0].public_url
                            if c_copy.get("thumbnail_url") == clip.get("url"):
                                c_copy["thumbnail_url"] = cl_clip[0].thumbnail_url or cl_clip[0].public_url
                    if isinstance(c_copy.get("thumbnail_url"), str) and c_copy["thumbnail_url"].strip():
                        cl_cthumb = await _clone_internal_media(
                            c_copy["thumbnail_url"], media_type="image", title=f"{sn.title} 缩略图"
                        )
                        if cl_cthumb is not None:
                            c_copy["thumbnail_url"] = cl_cthumb[0].public_url
                    remapped_clips.append(c_copy)
            cfg["playlist_clips"] = remapped_clips

        if isinstance(cfg.get("params"), dict):
            params_copy = dict(cfg["params"])
            for pkey in _PARAM_URL_KEYS:
                pval = params_copy.get(pkey)
                if isinstance(pval, str) and pval.strip():
                    cl_p = await _clone_internal_media(
                        pval, media_type="image", title=sn.title or pkey
                    )
                    if cl_p is not None:
                        params_copy[pkey] = cl_p[0].public_url
            cfg["params"] = params_copy

        out_copy = dict(sn.output or {})
        raw_out_url = str(out_copy.get("url") or "").strip()
        raw_out_key = str(out_copy.get("object_key") or "").strip() or None
        raw_out_mime = str(out_copy.get("mime_type") or "").strip() or None
        if raw_out_url or raw_out_key:
            cl_main = await _clone_internal_media(
                raw_out_url,
                object_key=raw_out_key,
                media_type=sn.node_type,
                mime_hint=raw_out_mime,
                title=sn.title or sn.node_type,
            )
            if cl_main is not None:
                stored_main, asset_main = cl_main
                out_copy["url"] = stored_main.public_url
                out_copy["object_key"] = stored_main.object_key
                out_copy["storage_provider"] = stored_main.provider
                if "asset_id" in out_copy:
                    out_copy["asset_id"] = asset_main.id
                if not out_copy.get("thumbnail_url") or out_copy.get("thumbnail_url") == raw_out_url:
                    out_copy["thumbnail_url"] = stored_main.thumbnail_url or stored_main.public_url
        raw_thumb_url = str(out_copy.get("thumbnail_url") or "").strip()
        if raw_thumb_url and raw_thumb_url != out_copy.get("url"):
            cl_thumb = await _clone_internal_media(
                raw_thumb_url, media_type="image", title=f"{sn.title or sn.node_type} 缩略图"
            )
            if cl_thumb is not None:
                out_copy["thumbnail_url"] = cl_thumb[0].public_url

        if isinstance(out_copy.get("versions"), list):
            new_versions = []
            for ver in out_copy["versions"]:
                if not isinstance(ver, dict):
                    new_versions.append(ver)
                    continue
                v_copy = dict(ver)
                v_url = str(v_copy.get("url") or "").strip()
                v_key = str(v_copy.get("object_key") or "").strip() or None
                v_mime = str(v_copy.get("mime_type") or raw_out_mime or "").strip() or None
                if v_url or v_key:
                    cl_v = await _clone_internal_media(
                        v_url,
                        object_key=v_key,
                        media_type=sn.node_type,
                        mime_hint=v_mime,
                        title=sn.title or sn.node_type,
                    )
                    if cl_v is not None:
                        v_stored, v_asset = cl_v
                        v_copy["url"] = v_stored.public_url
                        v_copy["object_key"] = v_stored.object_key
                        if "asset_id" in v_copy:
                            v_copy["asset_id"] = v_asset.id
                        if not v_copy.get("thumbnail_url") or v_copy.get("thumbnail_url") == v_url:
                            v_copy["thumbnail_url"] = v_stored.thumbnail_url or v_stored.public_url
                v_thumb = str(v_copy.get("thumbnail_url") or "").strip()
                if v_thumb and v_thumb != v_copy.get("url"):
                    cl_vt = await _clone_internal_media(
                        v_thumb, media_type="image", title=f"{sn.title or sn.node_type} 缩略图"
                    )
                    if cl_vt is not None:
                        v_copy["thumbnail_url"] = cl_vt[0].public_url
                new_versions.append(v_copy)
            out_copy["versions"] = new_versions

        nn = CanvasNode(
            id=id_map[sn.id],
            canvas_id=new_canvas.id,
            node_type=sn.node_type,
            title=sn.title,
            status=sn.status if sn.status == "done" else "idle",
            execution_mode=sn.execution_mode,
            position_x=sn.position_x,
            position_y=sn.position_y,
            width=sn.width,
            height=sn.height,
            config=cfg,
            output=out_copy,
            summary=sn.summary,
            version=sn.version,
        )
        db.add(nn)
        new_nodes.append(nn)

    new_edges: list[CanvasEdge] = []
    for se in src.edges:
        if se.source_node_id in id_map and se.target_node_id in id_map:
            ne = CanvasEdge(
                id=generate_id("edg"),
                canvas_id=new_canvas.id,
                source_node_id=id_map[se.source_node_id],
                target_node_id=id_map[se.target_node_id],
                source_handle=se.source_handle,
                target_handle=se.target_handle,
                edge_meta=dict(se.edge_meta or {}),
            )
            db.add(ne)
            new_edges.append(ne)

    await db.commit()
    await db.refresh(new_canvas)

    return CanvasRead(
        id=new_canvas.id,
        title=new_canvas.title,
        description=new_canvas.description,
        space_type="personal",
        folder_id=None,
        cover_url=new_canvas.cover_url,
        viewport=new_canvas.viewport,
        settings=new_canvas.settings or {},
        owner_id=current_user.id,
        owner_name=user_display_name(current_user),
        can_edit=True,
        access_role="owner",
        pending_request_id=None,
        nodes=[NodeRead.model_validate(n) for n in new_nodes],
        edges=[EdgeRead.model_validate(e) for e in new_edges],
        threads=[ThreadRead.model_validate(reception)],
        created_at=new_canvas.created_at,
        updated_at=new_canvas.updated_at,
    )
