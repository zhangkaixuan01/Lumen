"""Shared Asset Library & Workflow Template domain helpers (reused by REST APIs & Agent ops)."""

from __future__ import annotations

import copy
import json
from typing import Any, Literal

from fastapi import HTTPException
from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import has_canvas_access, is_team_member_or_owner
from app.models.asset import Asset
from app.models.canvas import Canvas
from app.models.library import WorkflowTemplate
from app.models.team import Team, TeamMember
from app.models.user import User

__all__ = [
    "can_modify_template",
    "delete_user_asset_folder",
    "ensure_user_asset_folder",
    "get_user_team_ids",
    "is_asset_owner",
    "is_team_asset_visible",
    "list_user_asset_folder_names",
    "resolve_asset_team_id",
    "resolve_team_id_for_asset_write",
    "soft_delete_asset_in_place",
]


def _is_postgres(db: AsyncSession) -> bool:
    return db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"


def _sqlite_json_text_match_clause(column: Any, text: str) -> Any:
    """Match `text` inside SQLite JSON text regardless of `ensure_ascii` escaping."""
    escaped = json.dumps(text, ensure_ascii=True)[1:-1]
    if escaped != text:
        return or_(
            cast(column, String).contains(text),
            cast(column, String).contains(escaped),
        )
    return cast(column, String).contains(text)


async def get_user_team_ids(db: AsyncSession, user_id: str) -> set[str]:
    """Return all `Team.id`s where `user_id` is owner or active member."""
    uid = str(user_id or "").strip()
    if not uid:
        return set()
    owned_tids = set(
        (await db.scalars(select(Team.id).where(Team.owner_id == uid))).all()
    )
    joined_tids = set(
        (
            await db.scalars(
                select(TeamMember.team_id).where(TeamMember.user_id == uid)
            )
        ).all()
    )
    return owned_tids | joined_tids


async def is_asset_owner(
    db: AsyncSession,
    asset: Asset,
    meta: dict[str, Any],
    user_id: str,
    *,
    canvas_cache: dict[str, Canvas | None] | None = None,
) -> bool:
    """Return True if `user_id` owns `asset`.

    When `meta['user_id']` is present, ownership strictly requires `meta['user_id'] == user_id`.
    Only falls back to `asset.canvas_id`'s `Canvas.user_id == user_id` when `meta['user_id']`
    is absent. If `asset.canvas_id` points to an existing canvas, `user_id` must still have
    current canvas access (preventing revoked team members from owning team-canvas assets).
    """
    uid = str(user_id or "").strip()
    if not uid:
        return False

    cvs: Canvas | None = None
    if asset.canvas_id:
        if canvas_cache is not None and asset.canvas_id in canvas_cache:
            cvs = canvas_cache[asset.canvas_id]
        else:
            cvs = await db.get(Canvas, asset.canvas_id)
            if canvas_cache is not None:
                canvas_cache[asset.canvas_id] = cvs
        if cvs is not None and not await has_canvas_access(db, cvs, uid):
            return False

    meta_uid = str(meta.get("user_id") or "").strip()
    if meta_uid:
        return meta_uid == uid
    return bool(cvs is not None and cvs.user_id == uid)


async def resolve_asset_team_id(
    db: AsyncSession,
    asset: Asset,
    meta: dict[str, Any],
    *,
    canvas_cache: dict[str, Canvas | None] | None = None,
) -> str | None:
    """Resolve an asset's concrete `team_id` from `meta['team_id']` first, then its team Canvas."""
    explicit_tid = str(meta.get("team_id") or "").strip()
    if explicit_tid:
        return explicit_tid
    if asset.canvas_id:
        if canvas_cache is not None and asset.canvas_id in canvas_cache:
            cvs = canvas_cache[asset.canvas_id]
        else:
            cvs = await db.get(Canvas, asset.canvas_id)
            if canvas_cache is not None:
                canvas_cache[asset.canvas_id] = cvs
        if cvs is not None and cvs.space_type == "team" and cvs.team_id:
            return str(cvs.team_id)
    return None


async def resolve_team_id_for_asset_write(
    db: AsyncSession,
    user_id: str,
    requested_team_id: str | None = None,
    *,
    fallback_canvas: Canvas | None = None,
    raise_http: bool = False,
) -> str:
    """Resolve and validate a concrete `team_id` whenever writing a team-space asset.

    Resolution priority: explicit `requested_team_id` -> `fallback_canvas.team_id` ->
    user's only accessible team -> user's default/oldest owned team.
    Raises `HTTPException(400)` when `raise_http=True`, else `ValueError`.
    """

    def _fail(msg: str) -> None:
        if raise_http:
            raise HTTPException(status_code=400, detail=msg)
        raise ValueError(msg)

    uid = str(user_id or "").strip()
    if not uid:
        _fail("缺少有效的操作用户身份")

    req_tid = str(requested_team_id or "").strip() or None
    if req_tid:
        if not await is_team_member_or_owner(db, req_tid, uid):
            _fail("团队不存在或无权访问")
        return req_tid

    if (
        fallback_canvas is not None
        and fallback_canvas.space_type == "team"
        and fallback_canvas.team_id
        and await is_team_member_or_owner(db, fallback_canvas.team_id, uid)
    ):
        return str(fallback_canvas.team_id)

    accessible_tids = await get_user_team_ids(db, uid)
    if len(accessible_tids) == 1:
        return next(iter(accessible_tids))

    default_team_id = await db.scalar(
        select(Team.id)
        .where(Team.owner_id == uid)
        .order_by(Team.is_default.desc(), Team.created_at.asc())
        .limit(1)
    )
    if default_team_id:
        return str(default_team_id)

    _fail("团队空间素材必须指定有效的所属团队")
    raise AssertionError("unreachable")


async def is_team_asset_visible(
    db: AsyncSession,
    asset: Asset,
    meta: dict[str, Any],
    *,
    accessible_tids: set[str],
    canvas_cache: dict[str, Canvas | None] | None = None,
) -> bool:
    """Verify `asset` is a saved team library asset belonging to a team in `accessible_tids`."""
    if (
        meta.get("space_type") != "team"
        or not bool(meta.get("saved"))
        or meta.get("deleted_from_library")
    ):
        return False
    resolved_tid = await resolve_asset_team_id(
        db, asset, meta, canvas_cache=canvas_cache
    )
    return bool(resolved_tid and resolved_tid in accessible_tids)


async def ensure_user_asset_folder(
    db: AsyncSession,
    user_id: str,
    folder_name: str,
    space_type: str = "personal",
    *,
    commit: bool = False,
) -> tuple[list[str], bool]:
    """Ensure `folder_name` exists in `User.preferences['asset_folders'][space_type]`.

    Uses row-level `FOR UPDATE` on PostgreSQL to avoid concurrent preference overwrites.
    Returns `(folders, created_new)`.
    """
    clean = str(folder_name or "").strip()
    if not clean:
        raise ValueError("目录名称不能为空")
    if len(clean) > 80:
        raise ValueError("目录名称长度不能超过 80 个字符")

    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("缺少有效的操作用户身份")

    eff_space = space_type if space_type in ("personal", "team") else "personal"
    stmt = (
        select(User)
        .where(User.id == uid)
        .execution_options(populate_existing=True)
    )
    if _is_postgres(db):
        stmt = stmt.with_for_update()
    user = await db.scalar(stmt)
    if user is None:
        raise ValueError("用户不存在")

    prefs = dict(user.preferences or {})
    by_space = dict(prefs.get("asset_folders") or {})
    existing = list(by_space.get(eff_space) or [])
    created_new = clean not in existing
    if created_new:
        existing.append(clean)
        by_space[eff_space] = existing
        prefs["asset_folders"] = by_space
        user.preferences = prefs
        flag_modified(user, "preferences")
        if commit:
            await db.commit()
        else:
            await db.flush()
    return existing, created_new


async def delete_user_asset_folder(
    db: AsyncSession,
    user_id: str,
    folder_name: str,
    space_type: str = "personal",
    *,
    commit: bool = False,
) -> dict[str, Any]:
    """Remove `folder_name` from `user.preferences` and clear `meta['folder']` on owned assets.

    Uses a bounded SQL query filtered by folder & space (never a full-table scan).
    Raises `PermissionError("无权修改或删除他人创建的素材")` if `space_type == "team"` and any
    visible foreign teammate asset currently resides in that folder.
    Returns `{"folders": list[str], "had_pref_entry": bool, "affected_asset_ids": list[str]}`.
    """
    clean = str(folder_name or "").strip()
    if not clean:
        raise ValueError("目录名称不能为空")
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("缺少有效的操作用户身份")

    eff_space = space_type if space_type in ("personal", "team") else "personal"
    is_pg = _is_postgres(db)

    # Lock `User` row first to respect canonical PG lock order (`User -> Asset`).
    user_stmt = (
        select(User)
        .where(User.id == uid)
        .execution_options(populate_existing=True)
    )
    if is_pg:
        user_stmt = user_stmt.with_for_update()
    user = await db.scalar(user_stmt)
    if user is None:
        raise ValueError("用户不存在")

    accessible_tids = await get_user_team_ids(db, uid)
    canvas_cache: dict[str, Canvas | None] = {}

    # Bounded SQL query filtered by folder & space (plus tenant scope)
    stmt = select(Asset)
    if is_pg:
        stmt = stmt.where(Asset.meta.op("->>")("folder") == clean)
        if eff_space == "team":
            stmt = stmt.where(Asset.meta.op("->>")("space_type") == "team")
        else:
            stmt = stmt.where(
                or_(
                    Asset.meta.op("->>")("space_type").is_(None),
                    Asset.meta.op("->>")("space_type") == "personal",
                )
            )
    else:
        stmt = stmt.where(_sqlite_json_text_match_clause(Asset.meta, clean))
        if eff_space == "team":
            stmt = stmt.where(cast(Asset.meta, String).contains('"team"'))

    if eff_space == "team":
        team_canvas_ids: set[str] = set()
        if accessible_tids:
            team_canvas_ids = set(
                (
                    await db.scalars(
                        select(Canvas.id).where(
                            Canvas.space_type == "team",
                            Canvas.team_id.in_(accessible_tids),
                        )
                    )
                ).all()
            )
        owned_canvas_ids = set(
            (
                await db.scalars(select(Canvas.id).where(Canvas.user_id == uid))
            ).all()
        )
        tenant_clauses: list[Any] = [
            Asset.meta.op("->>")("user_id") == uid
            if is_pg
            else cast(Asset.meta, String).contains(uid)
        ]
        all_cand_cids = team_canvas_ids | owned_canvas_ids
        if all_cand_cids:
            tenant_clauses.append(Asset.canvas_id.in_(all_cand_cids))
        if accessible_tids:
            if is_pg:
                tenant_clauses.append(
                    Asset.meta.op("->>")("team_id").in_(list(accessible_tids))
                )
            elif len(accessible_tids) <= 40:
                tenant_clauses.extend(
                    cast(Asset.meta, String).contains(tid) for tid in accessible_tids
                )
        stmt = stmt.where(or_(*tenant_clauses))
    else:
        owned_canvas_ids = set(
            (
                await db.scalars(select(Canvas.id).where(Canvas.user_id == uid))
            ).all()
        )
        user_meta_clause = (
            Asset.meta.op("->>")("user_id") == uid
            if is_pg
            else cast(Asset.meta, String).contains(uid)
        )
        if owned_canvas_ids:
            stmt = stmt.where(
                or_(Asset.canvas_id.in_(owned_canvas_ids), user_meta_clause)
            )
        else:
            stmt = stmt.where(user_meta_clause)

    rows = (await db.scalars(stmt.limit(2000))).all()
    owned_matching: list[tuple[Asset, dict[str, Any]]] = []
    foreign_matching = 0
    for r in rows:
        meta = dict(r.meta or {})
        item_space = str(meta.get("space_type") or "personal")
        if item_space != eff_space or str(meta.get("folder") or "") != clean:
            continue
        is_owner = await is_asset_owner(db, r, meta, uid, canvas_cache=canvas_cache)
        if is_owner:
            owned_matching.append((r, meta))
        elif eff_space == "team" and await is_team_asset_visible(
            db,
            r,
            meta,
            accessible_tids=accessible_tids,
            canvas_cache=canvas_cache,
        ):
            foreign_matching += 1

    if eff_space == "team" and foreign_matching > 0:
        raise PermissionError("无权修改或删除他人创建的素材")

    prefs = dict(user.preferences or {})
    by_space = dict(prefs.get("asset_folders") or {})
    prev_folders = list(by_space.get(eff_space) or [])
    had_pref_entry = clean in prev_folders
    existing = [f for f in prev_folders if f != clean]
    by_space[eff_space] = existing
    prefs["asset_folders"] = by_space
    user.preferences = prefs
    flag_modified(user, "preferences")

    affected_asset_ids: list[str] = []
    for r, meta in owned_matching:
        meta["folder"] = None
        r.meta = meta
        flag_modified(r, "meta")
        affected_asset_ids.append(r.id)

    if commit:
        await db.commit()
    else:
        await db.flush()

    return {
        "folders": existing,
        "had_pref_entry": had_pref_entry,
        "affected_asset_ids": affected_asset_ids,
    }


def soft_delete_asset_in_place(
    asset: Asset,
    *,
    scope: Literal["library", "history"] = "library",
) -> dict[str, Any]:
    """Soft-delete `asset` in place (library or history) without touching DB row or storage file.

    Returns a deep copy of `asset.meta` prior to mutation (for Changeset revert).
    """
    before_meta = copy.deepcopy(dict(asset.meta or {}))
    meta = copy.deepcopy(before_meta)
    if scope == "history":
        meta["deleted_from_history"] = True
    else:
        meta["saved"] = False
        meta["deleted_from_library"] = True
    asset.meta = meta
    flag_modified(asset, "meta")
    return before_meta


def can_modify_template(tpl: WorkflowTemplate, user_id: str | None) -> bool:
    """Return True strictly when `user_id` is the owner of a non-public template."""
    uid = str(user_id or "").strip()
    return bool(uid and tpl.space_type != "public" and tpl.user_id == uid)


async def list_user_asset_folder_names(
    db: AsyncSession,
    user_id: str,
    space_type: str = "personal",
    *,
    team_id: str | None = None,
) -> list[str]:
    """Return ordered deduplicated asset folder names visible to `user_id` in `space_type`."""
    uid = str(user_id or "").strip()
    if not uid:
        return []

    eff_space = space_type if space_type in ("personal", "team") else "personal"
    is_pg = _is_postgres(db)

    user = await db.scalar(
        select(User).where(User.id == uid).execution_options(populate_existing=True)
    )
    prefs = dict(user.preferences or {}) if user is not None else {}
    by_space = dict(prefs.get("asset_folders") or {})
    folders: list[str] = []
    for raw_f in list(by_space.get(eff_space) or []):
        fname = str(raw_f or "").strip()
        if fname and fname not in folders:
            folders.append(fname)

    canvas_cache: dict[str, Canvas | None] = {}
    if eff_space == "team":
        accessible_tids = await get_user_team_ids(db, uid)
        clean_tid = str(team_id or "").strip() or None
        if clean_tid:
            if clean_tid not in accessible_tids:
                return []
            effective_tids = {clean_tid}
        else:
            effective_tids = accessible_tids
        if not effective_tids:
            return folders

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
        owned_canvas_ids = set(
            (await db.scalars(select(Canvas.id).where(Canvas.user_id == uid))).all()
        )
        stmt = select(Asset)
        if is_pg:
            stmt = stmt.where(
                Asset.meta.op("->>")("space_type") == "team",
                Asset.meta.op("->>")("folder").is_not(None),
                Asset.meta.op("->>")("folder") != "",
            )
        else:
            stmt = stmt.where(
                cast(Asset.meta, String).contains('"team"'),
                cast(Asset.meta, String).contains('"folder"'),
            )
        tenant_clauses: list[Any] = [
            Asset.meta.op("->>")("user_id") == uid
            if is_pg
            else cast(Asset.meta, String).contains(uid)
        ]
        all_cand_cids = team_canvas_ids | owned_canvas_ids
        if all_cand_cids:
            tenant_clauses.append(Asset.canvas_id.in_(all_cand_cids))
        if is_pg:
            tenant_clauses.append(
                Asset.meta.op("->>")("team_id").in_(list(effective_tids))
            )
            stmt = stmt.where(or_(*tenant_clauses))
        elif len(effective_tids) <= 40:
            tenant_clauses.extend(
                cast(Asset.meta, String).contains(tid) for tid in effective_tids
            )
            stmt = stmt.where(or_(*tenant_clauses))

        rows = (await db.scalars(stmt.order_by(Asset.created_at.desc()).limit(300))).all()
        for r in rows:
            m = dict(r.meta or {})
            if m.get("deleted_from_library") or not bool(m.get("saved", False)):
                continue
            fname = str(m.get("folder") or "").strip()
            if m.get("space_type") == "team" and fname:
                resolved_tid = await resolve_asset_team_id(
                    db, r, m, canvas_cache=canvas_cache
                )
                if clean_tid and resolved_tid != clean_tid:
                    continue
                is_own = await is_asset_owner(db, r, m, uid, canvas_cache=canvas_cache)
                own_ok = (
                    is_own
                    and bool(m.get("saved", False))
                    and (resolved_tid is None or resolved_tid in effective_tids)
                )
                if own_ok or await is_team_asset_visible(
                    db,
                    r,
                    m,
                    accessible_tids=effective_tids,
                    canvas_cache=canvas_cache,
                ):
                    if fname not in folders:
                        folders.append(fname)
    else:
        owned_canvas_ids = set(
            (await db.scalars(select(Canvas.id).where(Canvas.user_id == uid))).all()
        )
        stmt = select(Asset)
        if is_pg:
            stmt = stmt.where(
                Asset.meta.op("->>")("folder").is_not(None),
                Asset.meta.op("->>")("folder") != "",
                or_(
                    Asset.meta.op("->>")("space_type").is_(None),
                    Asset.meta.op("->>")("space_type") == "personal",
                ),
            )
            user_clause = Asset.meta.op("->>")("user_id") == uid
        else:
            stmt = stmt.where(cast(Asset.meta, String).contains('"folder"'))
            user_clause = cast(Asset.meta, String).contains(uid)
        if owned_canvas_ids:
            stmt = stmt.where(or_(Asset.canvas_id.in_(owned_canvas_ids), user_clause))
        else:
            stmt = stmt.where(user_clause)
        rows = (await db.scalars(stmt.order_by(Asset.created_at.desc()).limit(300))).all()
        for r in rows:
            m = dict(r.meta or {})
            if m.get("deleted_from_library") or not bool(m.get("saved", False)):
                continue
            if str(m.get("space_type") or "personal") != "personal":
                continue
            fname = str(m.get("folder") or "").strip()
            if fname and fname not in folders:
                if await is_asset_owner(db, r, m, uid, canvas_cache=canvas_cache):
                    folders.append(fname)

    return folders
