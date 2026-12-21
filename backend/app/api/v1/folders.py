"""Workspace Folder CRUD endpoints (personal & multi-team spaces)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.character_cards import (
    MAX_CHARACTER_CARDS,
    merge_production_bible,
    sanitize_character_cards,
    sanitize_production_bible,
)
from app.agents.memory import MAX_FOLDER_MEMORIES, sanitize_memory_items
from app.api.deps import (
    can_manage_folder,
    cleanup_resource_permissions,
    flush_pending_user_revocations,
    has_folder_access,
    populate_folders_access_metadata,
    require_folder_edit,
    resolve_folder_access,
    user_display_name,
)
from app.api.v1.teams import resolve_accessible_team
from app.core.database import get_db
from app.core.events import CanvasEvent
from app.core.redis import publish_canvas_event, set_canvas_revoked
from app.core.security import get_current_user
from app.models.canvas import Canvas
from app.models.folder import CanvasFolder
from app.models.user import User
from app.schemas.canvas import FolderCreate, FolderRead, FolderUpdate, SpaceType

router = APIRouter(prefix="/folders", tags=["folders"])


async def _get_accessible_folder(
    db: AsyncSession,
    folder_id: str,
    current_user: User,
    *,
    for_update: bool = False,
) -> CanvasFolder:
    stmt = (
        select(CanvasFolder)
        .where(CanvasFolder.id == folder_id)
        .execution_options(populate_existing=True)
    )
    if for_update and db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    folder = await db.scalar(stmt)
    if not await has_folder_access(db, folder, current_user.id):
        raise HTTPException(status_code=404, detail="文件夹不存在")
    assert folder is not None
    return folder


async def _serialize_folders(
    db: AsyncSession,
    folders: Sequence[CanvasFolder],
    current_user_id: str,
) -> list[FolderRead]:
    if not folders:
        return []
    fids = [f.id for f in folders]
    count_rows = (
        await db.execute(
            select(Canvas.folder_id, func.count(Canvas.id))
            .where(Canvas.folder_id.in_(fids))
            .group_by(Canvas.folder_id)
        )
    ).all()
    counts_by_fid = {str(fid): int(cnt) for fid, cnt in count_rows if fid}

    ranked_covers = (
        select(
            Canvas.folder_id.label("folder_id"),
            Canvas.cover_url.label("cover_url"),
            func.row_number()
            .over(
                partition_by=Canvas.folder_id,
                order_by=(Canvas.updated_at.desc(), Canvas.id.desc()),
            )
            .label("rn"),
        )
        .where(Canvas.folder_id.in_(fids))
        .subquery()
    )
    cover_rows = (
        await db.execute(
            select(ranked_covers.c.folder_id, ranked_covers.c.cover_url)
            .where(ranked_covers.c.rn <= 3)
            .order_by(ranked_covers.c.folder_id, ranked_covers.c.rn.asc())
        )
    ).all()
    covers_by_fid: dict[str, list[str | None]] = {fid: [] for fid in fids}
    for fid, cover_url in cover_rows:
        if fid:
            covers_by_fid.setdefault(str(fid), []).append(cover_url)

    reads: list[FolderRead] = []
    for fld in folders:
        reads.append(
            FolderRead(
                id=fld.id,
                name=fld.name,
                space_type=fld.space_type,  # type: ignore[arg-type]
                team_id=fld.team_id,
                canvas_count=counts_by_fid.get(fld.id, 0),
                preview_covers=covers_by_fid.get(fld.id, []),
                settings=dict(fld.settings or {}),
                created_at=fld.created_at,
                updated_at=fld.updated_at,
            )
        )
    await populate_folders_access_metadata(db, folders, reads, current_user_id)
    return reads


async def _serialize_folder(
    db: AsyncSession,
    fld: CanvasFolder,
    current_user_id: str,
) -> FolderRead:
    items = await _serialize_folders(db, [fld], current_user_id)
    return items[0]


@router.get("", response_model=list[FolderRead])
async def list_folders(
    space_type: SpaceType = Query(default="personal"),
    team_id: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[FolderRead]:
    if space_type == "team":
        team = await resolve_accessible_team(db, current_user, team_id)
        stmt = (
            select(CanvasFolder)
            .where(
                CanvasFolder.space_type == "team",
                CanvasFolder.team_id == team.id,
            )
            .order_by(CanvasFolder.updated_at.desc())
        )
    else:
        stmt = (
            select(CanvasFolder)
            .where(
                CanvasFolder.user_id == current_user.id,
                CanvasFolder.space_type == "personal",
            )
            .order_by(CanvasFolder.updated_at.desc())
        )

    folders = list((await db.scalars(stmt)).all())
    return await _serialize_folders(db, folders, current_user.id)


@router.get("/{folder_id}", response_model=FolderRead)
async def get_folder(
    folder_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FolderRead:
    folder = await _get_accessible_folder(db, folder_id, current_user)
    return await _serialize_folder(db, folder, current_user.id)


@router.post("", response_model=FolderRead, status_code=status.HTTP_201_CREATED)
async def create_folder(
    payload: FolderCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FolderRead:
    resolved_team_id: str | None = None
    if payload.space_type == "team":
        team = await resolve_accessible_team(db, current_user, payload.team_id)
        resolved_team_id = team.id

    folder = CanvasFolder(
        user_id=current_user.id,
        name=payload.name.strip(),
        space_type=payload.space_type,
        team_id=resolved_team_id,
    )
    db.add(folder)
    await db.commit()
    await db.refresh(folder)
    return FolderRead(
        id=folder.id,
        name=folder.name,
        space_type=folder.space_type,  # type: ignore[arg-type]
        team_id=folder.team_id,
        canvas_count=0,
        preview_covers=[],
        settings=dict(folder.settings or {}),
        owner_id=current_user.id,
        owner_name=user_display_name(current_user),
        can_edit=True,
        access_role="owner",
        pending_request_id=None,
        created_at=folder.created_at,
        updated_at=folder.updated_at,
    )


class FolderCharacterCardsUpdate(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list)


@router.get("/{folder_id}/character-cards")
async def get_folder_character_cards(
    folder_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    folder = await _get_accessible_folder(db, folder_id, current_user)
    can_edit, _ = await resolve_folder_access(db, folder, current_user.id)
    return {
        "folder_id": folder.id,
        "folder_name": folder.name,
        "can_edit": can_edit,
        "items": list((folder.settings or {}).get("character_cards") or []),
    }


@router.put("/{folder_id}/character-cards")
async def put_folder_character_cards(
    folder_id: str,
    payload: FolderCharacterCardsUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    folder = await _get_accessible_folder(db, folder_id, current_user, for_update=True)
    await require_folder_edit(db, folder, current_user.id)
    from app.agents.character_cards import refresh_character_cards_timestamps_on_change

    f_settings = dict(folder.settings or {})
    prev_cards = f_settings.get("character_cards")
    sanitized = refresh_character_cards_timestamps_on_change(
        prev_cards,
        sanitize_character_cards(
            payload.items,
            max_items=MAX_CHARACTER_CARDS,
            existing_cards=prev_cards,
        ),
    )
    f_settings["character_cards"] = sanitized
    folder.settings = f_settings
    flag_modified(folder, "settings")
    folder.updated_at = datetime.now(UTC)
    await db.commit()

    try:
        from app.core.events import CanvasEvent
        from app.core.redis import publish_canvas_event

        sibling_ids = (
            await db.scalars(select(Canvas.id).where(Canvas.folder_id == folder.id))
        ).all()
        for cid in sibling_ids:
            await publish_canvas_event(
                cid,
                CanvasEvent(
                    type="canvas.character_cards.updated",
                    canvas_id=cid,
                    data={
                        "scope": "folder",
                        "folder_id": folder.id,
                        "items": sanitized,
                    },
                ),
            )
    except Exception:
        pass

    return {
        "folder_id": folder.id,
        "folder_name": folder.name,
        "can_edit": True,
        "items": sanitized,
    }


@router.patch("/{folder_id}", response_model=FolderRead)
async def update_folder(
    folder_id: str,
    payload: FolderUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FolderRead:
    folder = await _get_accessible_folder(db, folder_id, current_user, for_update=True)
    await require_folder_edit(db, folder, current_user.id)
    is_manager = await can_manage_folder(db, folder, current_user.id)

    if payload.name is not None:
        if not is_manager:
            raise HTTPException(status_code=403, detail="仅项目创建者可重命名项目文件夹")
        clean_name = payload.name.strip()
        if not clean_name:
            raise HTTPException(status_code=400, detail="文件夹名称不能为空")
        folder.name = clean_name

    prev_pb = (folder.settings or {}).get("production_bible")
    if payload.settings is not None:
        raw_settings = dict(payload.settings)
        if is_manager:
            inc_settings = raw_settings
            if "memories" in inc_settings and inc_settings["memories"] is not None:
                inc_settings["memories"] = sanitize_memory_items(
                    inc_settings["memories"], max_items=MAX_FOLDER_MEMORIES
                )
            if "character_cards" in inc_settings and inc_settings["character_cards"] is not None:
                from app.agents.character_cards import refresh_character_cards_timestamps_on_change

                prev_cards = (folder.settings or {}).get("character_cards")
                inc_settings["character_cards"] = refresh_character_cards_timestamps_on_change(
                    prev_cards,
                    sanitize_character_cards(
                        inc_settings["character_cards"],
                        max_items=MAX_CHARACTER_CARDS,
                        existing_cards=prev_cards,
                    ),
                )
            if "production_bible" in inc_settings:
                from app.agents.character_cards import refresh_production_bible_timestamp_on_change

                inc_settings["production_bible"] = refresh_production_bible_timestamp_on_change(
                    prev_pb,
                    sanitize_production_bible(inc_settings["production_bible"]),
                )
        else:
            inc_settings = {}
            if "memories" in raw_settings and raw_settings["memories"] is not None:
                inc_settings["memories"] = sanitize_memory_items(
                    raw_settings["memories"], max_items=MAX_FOLDER_MEMORIES
                )
            if "character_cards" in raw_settings and raw_settings["character_cards"] is not None:
                from app.agents.character_cards import refresh_character_cards_timestamps_on_change

                prev_cards = (folder.settings or {}).get("character_cards")
                inc_settings["character_cards"] = refresh_character_cards_timestamps_on_change(
                    prev_cards,
                    sanitize_character_cards(
                        raw_settings["character_cards"],
                        max_items=MAX_CHARACTER_CARDS,
                        existing_cards=prev_cards,
                    ),
                )
            if "production_bible" in raw_settings:
                from app.agents.character_cards import refresh_production_bible_timestamp_on_change

                inc_settings["production_bible"] = refresh_production_bible_timestamp_on_change(
                    prev_pb,
                    sanitize_production_bible(raw_settings["production_bible"]),
                )
        if inc_settings or is_manager:
            merged = {**dict(folder.settings or {}), **inc_settings}
            folder.settings = merged
            flag_modified(folder, "settings")

    folder.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(folder)

    new_folder_pb = (folder.settings or {}).get("production_bible")
    if new_folder_pb != prev_pb:
        try:
            child_rows = (
                await db.execute(
                    select(Canvas.id, Canvas.settings).where(Canvas.folder_id == folder.id)
                )
            ).all()
            for cid, c_settings in child_rows:
                eff_pb = merge_production_bible(
                    new_folder_pb,
                    (c_settings or {}).get("production_bible")
                    if isinstance(c_settings, dict)
                    else None,
                )
                await publish_canvas_event(
                    cid,
                    CanvasEvent(
                        type="canvas.settings.updated",
                        canvas_id=cid,
                        data={
                            "scope": "folder",
                            "folder_id": folder.id,
                            "production_bible": eff_pb,
                            "settings": {"production_bible": eff_pb},
                        },
                    ),
                )
        except Exception:
            pass

    return await _serialize_folder(db, folder, current_user.id)


@router.delete("/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_folder(
    folder_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    from app.api.v1.canvases import cancel_runs_for_revoked_access

    folder = await _get_accessible_folder(db, folder_id, current_user)
    if not await can_manage_folder(db, folder, current_user.id):
        if folder.space_type == "team":
            raise HTTPException(status_code=403, detail="仅项目创建者可删除该项目文件夹")
        raise HTTPException(status_code=404, detail="文件夹不存在")

    child_cids = list(
        (await db.scalars(select(Canvas.id).where(Canvas.folder_id == folder.id))).all()
    )
    cancel_events = await cancel_runs_for_revoked_access(
        db, child_cids, keep_user_ids=None
    )
    await cleanup_resource_permissions(
        db,
        canvas_ids=child_cids,
        folder_ids=[folder.id],
    )
    await db.delete(folder)
    await db.commit()
    await flush_pending_user_revocations(db)

    for ev in cancel_events:
        try:
            await publish_canvas_event(ev.canvas_id, ev)
        except Exception:
            pass
    for cid in child_cids:
        try:
            await set_canvas_revoked(cid)
        except Exception:
            pass
        try:
            await publish_canvas_event(
                cid,
                CanvasEvent(
                    type="canvas.access.revoked",
                    canvas_id=cid,
                    data={"revoke_all": True, "reason": "folder_deleted"},
                ),
            )
        except Exception:
            pass
    return Response(status_code=status.HTTP_204_NO_CONTENT)
