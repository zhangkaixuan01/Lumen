"""Canvas public link sharing, read-only preview, and deep cloning endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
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
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.thread import Thread
from app.models.user import User
from app.schemas.canvas import CanvasRead, EdgeRead, NodeRead, ThreadRead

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
    if canvas is None:
        raise HTTPException(status_code=404, detail="分享画布不存在")

    is_shared = bool((canvas.settings or {}).get("shared_public"))
    if not is_shared:
        raise HTTPException(status_code=403, detail="该画布尚未开启链接分享")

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

    id_map: dict[str, str] = {}
    for sn in src.nodes:
        prefix = "nod_grp" if (sn.config or {}).get("is_group") else "nod"
        id_map[sn.id] = generate_id(prefix)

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
                    remapped_clips.append(c_copy)
            cfg["playlist_clips"] = remapped_clips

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
            output=dict(sn.output or {}),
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
