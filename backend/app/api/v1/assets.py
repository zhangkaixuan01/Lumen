"""Media upload, Asset Library, History recovery, and Batch ZIP endpoints."""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import get_accessible_node, has_canvas_access, is_team_member_or_owner
from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.team import Team, TeamMember
from app.models.user import User
from app.storage import get_storage_provider

router = APIRouter(prefix="/assets", tags=["assets"])

# Per-modality upload size limits
MAX_IMAGE_BYTES = 30 * 1024 * 1024  # 30 MB
MAX_AUDIO_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_VIDEO_BYTES = 500 * 1024 * 1024  # 500 MB
MAX_DOC_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_BATCH_ZIP_BYTES = 200 * 1024 * 1024  # 200 MB

ALLOWED_EXT_BY_TYPE: dict[str, set[str]] = {
    "image": {".jpg", ".jpeg", ".png", ".webp", ".svg", ".gif"},
    "video": {".mp4", ".mov", ".webm"},
    "audio": {".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a"},
    "text": {".txt", ".md", ".csv", ".json"},
}


def _classify_upload(filename: str | None, content_type: str) -> tuple[str, int]:
    raw_name = filename or ""
    if "\x00" in raw_name or ".." in raw_name.replace("\\", "/").split("/"):
        raise HTTPException(status_code=400, detail="文件名包含非法路径字符")
    ext = Path(Path(raw_name.replace("\\", "/")).name).suffix.lower()
    major = content_type.split("/", 1)[0].lower() if "/" in content_type else ""

    modality_limits = (
        ("image", MAX_IMAGE_BYTES),
        ("video", MAX_VIDEO_BYTES),
        ("audio", MAX_AUDIO_BYTES),
        ("text", MAX_DOC_BYTES),
    )
    for modality, limit in modality_limits:
        if major == modality or ext in ALLOWED_EXT_BY_TYPE[modality]:
            if ext and ext not in ALLOWED_EXT_BY_TYPE[modality]:
                break
            return modality, limit

    raise HTTPException(
        status_code=400,
        detail="不支持的文件格式（支持 JPG/PNG/WEBP/SVG、MP4/MOV/WEBM、MP3/WAV/FLAC/AAC/OGG/M4A）",
    )


async def _get_user_team_context(
    db: AsyncSession,
    user_id: str,
) -> tuple[set[str], set[str]]:
    """Return `(accessible_team_ids, teammate_user_ids)` for `user_id`."""
    owned_tids = set(
        (await db.scalars(select(Team.id).where(Team.owner_id == user_id))).all()
    )
    joined_tids = set(
        (
            await db.scalars(
                select(TeamMember.team_id).where(TeamMember.user_id == user_id)
            )
        ).all()
    )
    accessible_tids = owned_tids | joined_tids
    teammate_uids = {user_id}
    if accessible_tids:
        owners = (
            await db.scalars(select(Team.owner_id).where(Team.id.in_(accessible_tids)))
        ).all()
        members = (
            await db.scalars(
                select(TeamMember.user_id).where(TeamMember.team_id.in_(accessible_tids))
            )
        ).all()
        teammate_uids.update(owners)
        teammate_uids.update(members)
    return accessible_tids, teammate_uids


async def _is_team_asset_visible(
    db: AsyncSession,
    ast: Asset,
    meta: dict[str, Any],
    *,
    accessible_tids: set[str],
    teammate_uids: set[str],
    canvas_cache: dict[str, Canvas | None] | None = None,
) -> bool:
    """Verify `ast` is a saved team asset belonging to a team accessible by the caller."""
    if meta.get("space_type") != "team" or not bool(meta.get("saved")) or meta.get("deleted_from_library"):
        return False
    explicit_tid = meta.get("team_id")
    if explicit_tid:
        return str(explicit_tid) in accessible_tids
    if ast.canvas_id:
        if canvas_cache is not None and ast.canvas_id in canvas_cache:
            cvs = canvas_cache[ast.canvas_id]
        else:
            cvs = await db.get(Canvas, ast.canvas_id)
            if canvas_cache is not None:
                canvas_cache[ast.canvas_id] = cvs
        if cvs is not None and cvs.space_type == "team" and cvs.team_id:
            return cvs.team_id in accessible_tids
    owner_uid = str(meta.get("user_id") or "")
    return bool(owner_uid and owner_uid in teammate_uids)


async def _is_asset_owner(
    db: AsyncSession,
    asset: Asset,
    meta: dict[str, Any],
    user_id: str,
) -> bool:
    if asset.canvas_id:
        cvs = await db.get(Canvas, asset.canvas_id)
        if cvs is not None:
            if not await has_canvas_access(db, cvs, user_id):
                return False
            if cvs.user_id == user_id:
                return True
    return meta.get("user_id") == user_id


def _serialize_asset(a: Asset, *, can_delete: bool = True) -> dict[str, Any]:
    meta = dict(a.meta or {})
    return {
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
        "saved": bool(meta.get("saved", False)),
        "can_delete": can_delete,
        "created_at": a.created_at.isoformat(),
    }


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


class BatchZipItem(BaseModel):
    url: str | None = None
    filename: str = "asset"
    text: str | None = None


class BatchZipRequest(BaseModel):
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
    if canvas_id:
        target_cvs = await db.get(Canvas, canvas_id)
        if not await has_canvas_access(db, target_cvs, current_user.id):
            return []

    accessible_tids, teammate_uids = await _get_user_team_context(db, current_user.id)
    if team_id:
        if team_id not in accessible_tids:
            return []
        effective_tids = {team_id}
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

    if space_type == "team":
        team_meta_clauses = [cast(Asset.meta, String).contains('"team"')]
        scope_tokens = list(teammate_uids | effective_tids)
        if scope_tokens and len(scope_tokens) <= 40:
            team_meta_clauses.append(
                or_(*[cast(Asset.meta, String).contains(tok) for tok in scope_tokens])
            )
        all_team_cids = team_canvas_ids | owned_canvas_ids
        if all_team_cids:
            stmt = stmt.where(
                or_(
                    Asset.canvas_id.in_(all_team_cids),
                    *([cast(Asset.meta, String).contains('"team"')] if len(team_meta_clauses) == 1 else []),
                )
                if len(team_meta_clauses) == 1
                else or_(
                    Asset.canvas_id.in_(all_team_cids),
                    team_meta_clauses[0] & team_meta_clauses[1],
                )
            )
        elif len(team_meta_clauses) == 2:
            stmt = stmt.where(team_meta_clauses[0], team_meta_clauses[1])
        else:
            stmt = stmt.where(team_meta_clauses[0])
    else:
        if owned_canvas_ids:
            stmt = stmt.where(
                or_(
                    Asset.canvas_id.in_(owned_canvas_ids),
                    cast(Asset.meta, String).contains(current_user.id),
                )
            )
        else:
            stmt = stmt.where(cast(Asset.meta, String).contains(current_user.id))

    stmt = stmt.order_by(Asset.created_at.desc()).limit(limit * 4)

    rows = (await db.scalars(stmt)).all()
    kw = q.strip().lower() if q else ""
    out: list[dict[str, Any]] = []
    canvas_cache: dict[str, Canvas | None] = {}

    for a in rows:
        meta = dict(a.meta or {})
        if saved_only and meta.get("deleted_from_library"):
            continue
        if not saved_only and meta.get("deleted_from_history"):
            continue
        item_space = str(meta.get("space_type") or "personal")
        is_own = await _is_asset_owner(db, a, meta, current_user.id)
        is_team_vis = False
        if space_type == "team" and item_space == "team":
            is_team_vis = await _is_team_asset_visible(
                db,
                a,
                meta,
                accessible_tids=effective_tids,
                teammate_uids=teammate_uids,
                canvas_cache=canvas_cache,
            )
            if team_id and meta.get("team_id") and str(meta.get("team_id")) != team_id:
                is_team_vis = False
                is_own = False

        visible = is_own or is_team_vis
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
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[str]:
    prefs = dict(current_user.preferences or {})
    by_space = dict(prefs.get("asset_folders") or {})
    folders = list(by_space.get(space_type) or [])
    if space_type == "team":
        accessible_tids, teammate_uids = await _get_user_team_context(db, current_user.id)
        canvas_cache: dict[str, Canvas | None] = {}
        rows = (await db.scalars(select(Asset).order_by(Asset.created_at.desc()).limit(200))).all()
        for r in rows:
            m = dict(r.meta or {})
            if m.get("space_type") == "team" and m.get("folder"):
                if await _is_asset_owner(db, r, m, current_user.id) or await _is_team_asset_visible(
                    db,
                    r,
                    m,
                    accessible_tids=accessible_tids,
                    teammate_uids=teammate_uids,
                    canvas_cache=canvas_cache,
                ):
                    fname = str(m["folder"])
                    if fname not in folders:
                        folders.append(fname)
    return folders


@router.post("/folders", status_code=status.HTTP_201_CREATED)
async def create_asset_folder(
    payload: AssetFolderPayload,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[str]:
    clean = payload.name.strip()
    prefs = dict(current_user.preferences or {})
    by_space = dict(prefs.get("asset_folders") or {})
    existing = list(by_space.get(payload.space_type) or [])
    if clean not in existing:
        existing.append(clean)
    by_space[payload.space_type] = existing
    prefs["asset_folders"] = by_space
    current_user.preferences = prefs
    flag_modified(current_user, "preferences")
    await db.commit()
    return existing


@router.delete("/folders")
async def delete_asset_folder(
    name: str = Query(..., min_length=1, max_length=80),
    space_type: str = Query(default="personal"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[str]:
    clean = name.strip()
    accessible_tids, teammate_uids = await _get_user_team_context(db, current_user.id)
    canvas_cache: dict[str, Canvas | None] = {}
    rows = (await db.scalars(select(Asset))).all()
    owned_matching: list[tuple[Asset, dict[str, Any]]] = []
    foreign_matching = 0
    for r in rows:
        meta = dict(r.meta or {})
        item_space = str(meta.get("space_type") or "personal")
        if item_space != space_type or str(meta.get("folder") or "") != clean:
            continue
        is_owner = await _is_asset_owner(db, r, meta, current_user.id)
        if is_owner:
            owned_matching.append((r, meta))
        elif space_type == "team" and await _is_team_asset_visible(
            db,
            r,
            meta,
            accessible_tids=accessible_tids,
            teammate_uids=teammate_uids,
            canvas_cache=canvas_cache,
        ):
            foreign_matching += 1

    if space_type == "team" and foreign_matching > 0:
        raise HTTPException(status_code=403, detail="无权修改或删除他人创建的素材")

    prefs = dict(current_user.preferences or {})
    by_space = dict(prefs.get("asset_folders") or {})
    existing = [f for f in list(by_space.get(space_type) or []) if f != clean]
    by_space[space_type] = existing
    prefs["asset_folders"] = by_space
    current_user.preferences = prefs
    flag_modified(current_user, "preferences")

    for r, meta in owned_matching:
        meta["folder"] = None
        r.meta = meta
        flag_modified(r, "meta")

    await db.commit()
    return await list_asset_folders(space_type=space_type, current_user=current_user, db=db)


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_asset_file(
    file: UploadFile = File(...),
    space_type: str = Form(default="personal"),
    team_id: str | None = Form(default=None),
    folder: str | None = Form(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str | None]:
    content_type = file.content_type or "application/octet-stream"
    media_type, max_bytes = _classify_upload(file.filename, content_type)

    eff_space = space_type if space_type in ("personal", "team") else "personal"
    eff_team_id: str | None = None
    if eff_space == "team" and team_id:
        if not await is_team_member_or_owner(db, team_id, current_user.id):
            raise HTTPException(status_code=404, detail="团队不存在或无权访问")
        eff_team_id = team_id

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(raw) > max_bytes:
        max_mb = max_bytes // (1024 * 1024)
        raise HTTPException(status_code=413, detail=f"{media_type} 文件大小不能超过 {max_mb}MB")

    storage = get_storage_provider()
    object_key = storage.build_object_key(
        category=f"users/{current_user.id}",
        filename=file.filename,
        content_type=content_type,
    )
    stored = await storage.put_bytes(raw, object_key=object_key, content_type=content_type)

    meta_dict: dict[str, Any] = {
        "user_id": current_user.id,
        "title": file.filename or "上传素材",
        "space_type": eff_space,
        "folder": folder or None,
        "saved": True,
    }
    if eff_team_id:
        meta_dict["team_id"] = eff_team_id

    asset = Asset(
        canvas_id=None,
        media_type=media_type,
        storage_provider=stored.provider,
        object_key=stored.object_key,
        public_url=stored.public_url,
        thumbnail_url=stored.thumbnail_url,
        mime_type=stored.content_type,
        file_size=stored.size,
        meta=meta_dict,
    )
    db.add(asset)
    await db.commit()
    await db.refresh(asset)

    return {
        "id": asset.id,
        "media_type": media_type,
        "title": file.filename or "上传素材",
        "url": stored.public_url,
        "thumbnail_url": stored.thumbnail_url or stored.public_url,
    }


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

    if not url and text_val:
        storage = get_storage_provider()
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
        mime = str(out.get("mime_type") or "application/octet-stream")
        size = 0
        provider_name = str(out.get("storage_provider") or "local")
        obj_key = url

    space = payload.space_type if payload and payload.space_type in ("personal", "team") else "personal"
    folder = payload.folder if payload else None
    eff_team_id: str | None = None
    if space == "team":
        if payload and payload.team_id:
            if not await is_team_member_or_owner(db, payload.team_id, current_user.id):
                raise HTTPException(status_code=404, detail="团队不存在或无权访问")
            eff_team_id = payload.team_id
        else:
            node_cvs = await db.get(Canvas, node.canvas_id)
            if node_cvs is not None and node_cvs.space_type == "team" and node_cvs.team_id:
                eff_team_id = node_cvs.team_id

    meta_dict: dict[str, Any] = {
        "user_id": current_user.id,
        "title": node.title or node.node_type,
        "prompt": str((node.config or {}).get("prompt") or ""),
        "text": text_val[:1000] if text_val else "",
        "space_type": space,
        "folder": folder,
        "saved": True,
    }
    if eff_team_id:
        meta_dict["team_id"] = eff_team_id

    asset = Asset(
        canvas_id=node.canvas_id,
        media_type=node.node_type,
        storage_provider=provider_name,
        object_key=obj_key,
        public_url=url,
        thumbnail_url=str(out.get("thumbnail_url") or url),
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
    local_root: Path,
    user_id: str,
    *,
    db: AsyncSession | None = None,
    canvas_cache: dict[str, Canvas | None] | None = None,
    accessible_tids: set[str] | None = None,
    teammate_uids: set[str] | None = None,
) -> tuple[bytes | None, str]:
    from app.agents.perception import _is_safe_download_url

    marker = "/static/storage/"
    if marker in url:
        rel_key = url.split(marker, 1)[1].split("?", 1)[0].lstrip("/")
        norm = rel_key.replace("\\", "/")
        if ".." in norm.split("/"):
            return None, ""
        if norm.startswith("users/"):
            parts = norm.split("/")
            if len(parts) < 3:
                return None, ""
            if parts[1] != user_id:
                if db is None:
                    return None, ""
                ast = await db.scalar(select(Asset).where(Asset.object_key == norm))
                if ast is None:
                    return None, ""
                tids = accessible_tids
                uids = teammate_uids
                if tids is None or uids is None:
                    tids, uids = await _get_user_team_context(db, user_id)
                if not await _is_team_asset_visible(
                    db,
                    ast,
                    dict(ast.meta or {}),
                    accessible_tids=tids,
                    teammate_uids=uids,
                    canvas_cache=canvas_cache,
                ):
                    return None, ""
        if norm.startswith("canvas/"):
            parts = norm.split("/")
            if len(parts) < 2 or not parts[1] or db is None:
                return None, ""
            cid = parts[1]
            if canvas_cache is not None and cid in canvas_cache:
                cvs = canvas_cache[cid]
            else:
                cvs = await db.get(Canvas, cid)
                if canvas_cache is not None:
                    canvas_cache[cid] = cvs
            if not await has_canvas_access(db, cvs, user_id):
                return None, ""
        candidate = (local_root / rel_key).resolve()
        try:
            candidate.relative_to(local_root)
        except ValueError:
            return None, ""
        if candidate.is_file():
            return candidate.read_bytes(), candidate.suffix or ".bin"

    if url.startswith("http://") or url.startswith("https://"):
        try:
            max_dl = 50 * 1024 * 1024
            current_url = url
            async with httpx.AsyncClient(
                timeout=20.0, follow_redirects=False, trust_env=False
            ) as client:
                for _hop in range(4):
                    if not await _is_safe_download_url(current_url):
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


@router.post("/batch-zip")
async def batch_download_zip(
    payload: BatchZipRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Package multiple authorized nodes/assets into a single deduplicated .zip archive."""
    settings = get_settings()
    local_root = Path(settings.storage_local_root).resolve()

    raw_targets: list[tuple[str | None, str, str | None]] = []
    canvas_cache: dict[str, Canvas | None] = {}
    accessible_tids, teammate_uids = await _get_user_team_context(db, current_user.id)

    if payload.node_ids:
        nodes = (
            await db.scalars(select(CanvasNode).where(CanvasNode.id.in_(payload.node_ids)))
        ).all()
        for nd in nodes:
            if nd.canvas_id not in canvas_cache:
                canvas_cache[nd.canvas_id] = await db.get(Canvas, nd.canvas_id)
            cvs = canvas_cache[nd.canvas_id]
            if not await has_canvas_access(db, cvs, current_user.id):
                continue
            out = nd.output or {}
            url = str(out.get("url") or "") or None
            txt = str(out.get("text") or "") or None
            if url or txt:
                raw_targets.append((url, nd.title or nd.id, txt))

    if payload.asset_ids:
        assets = (await db.scalars(select(Asset).where(Asset.id.in_(payload.asset_ids)))).all()
        for ast in assets:
            meta = dict(ast.meta or {})
            is_own = await _is_asset_owner(db, ast, meta, current_user.id)
            is_team_ok = await _is_team_asset_visible(
                db,
                ast,
                meta,
                accessible_tids=accessible_tids,
                teammate_uids=teammate_uids,
                canvas_cache=canvas_cache,
            )
            if not is_own and not is_team_ok:
                continue
            raw_targets.append(
                (ast.public_url, str(meta.get("title") or ast.id), str(meta.get("text") or "") or None)
            )

    for it in payload.items:
        if it.url or it.text:
            raw_targets.append((it.url, it.filename, it.text))

    seen_urls: set[str] = set()
    used_names: set[str] = set()
    buf = io.BytesIO()
    written = 0
    total_uncompressed_bytes = 0

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for url, name, txt in raw_targets:
            if url:
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                file_bytes, ext = await _resolve_url_bytes(
                    url,
                    local_root,
                    current_user.id,
                    db=db,
                    canvas_cache=canvas_cache,
                    accessible_tids=accessible_tids,
                    teammate_uids=teammate_uids,
                )
                if file_bytes:
                    total_uncompressed_bytes += len(file_bytes)
                    if total_uncompressed_bytes > MAX_BATCH_ZIP_BYTES:
                        raise HTTPException(status_code=413, detail="批量打包文件总大小不能超过 200MB")
                    arcname = _safe_zip_name(name, ext or ".svg", used_names)
                    zf.writestr(arcname, file_bytes)
                    written += 1
                    continue
            if txt:
                txt_bytes = txt.encode("utf-8")
                total_uncompressed_bytes += len(txt_bytes)
                if total_uncompressed_bytes > MAX_BATCH_ZIP_BYTES:
                    raise HTTPException(status_code=413, detail="批量打包文件总大小不能超过 200MB")
                arcname = _safe_zip_name(name, ".md", used_names)
                zf.writestr(arcname, txt_bytes)
                written += 1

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
    deleted_count = 0
    skipped_count = 0

    for asset in rows:
        meta = dict(asset.meta or {})
        if not await _is_asset_owner(db, asset, meta, current_user.id):
            skipped_count += 1
            continue
        if payload.scope == "history":
            meta["deleted_from_history"] = True
        else:
            meta["saved"] = False
            meta["deleted_from_library"] = True
        asset.meta = meta
        flag_modified(asset, "meta")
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
    is_owner = await _is_asset_owner(db, asset, meta, current_user.id)
    if not is_owner:
        accessible_tids, teammate_uids = await _get_user_team_context(db, current_user.id)
        if await _is_team_asset_visible(
            db,
            asset,
            meta,
            accessible_tids=accessible_tids,
            teammate_uids=teammate_uids,
        ):
            raise HTTPException(status_code=403, detail="无权修改或删除他人创建的素材")
        raise HTTPException(status_code=404, detail="素材不存在")

    if payload.title is not None:
        meta["title"] = payload.title.strip() or meta.get("title", "素材")
    if payload.folder is not None:
        meta["folder"] = payload.folder.strip() or None
    if payload.space_type in ("personal", "team"):
        meta["space_type"] = payload.space_type
        if payload.space_type == "personal":
            meta.pop("team_id", None)
    if payload.team_id is not None and meta.get("space_type") == "team":
        if not await is_team_member_or_owner(db, payload.team_id, current_user.id):
            raise HTTPException(status_code=404, detail="团队不存在或无权访问")
        meta["team_id"] = payload.team_id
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
    is_owner = await _is_asset_owner(db, src, src_meta, current_user.id)
    if not is_owner:
        accessible_tids, teammate_uids = await _get_user_team_context(db, current_user.id)
        if not await _is_team_asset_visible(
            db,
            src,
            src_meta,
            accessible_tids=accessible_tids,
            teammate_uids=teammate_uids,
        ):
            raise HTTPException(status_code=404, detail="素材不存在")

    copy_meta = {
        **src_meta,
        "user_id": current_user.id,
        "title": f"{src_meta.get('title', '素材')} (副本)",
        "saved": True,
    }
    copy_meta.pop("deleted_from_library", None)
    copy_meta.pop("deleted_from_history", None)

    copy_row = Asset(
        canvas_id=src.canvas_id,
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
    if not await _is_asset_owner(db, asset, meta, current_user.id):
        raise HTTPException(status_code=403, detail="无权修改或删除他人创建的素材")
    if scope == "history":
        meta["deleted_from_history"] = True
    else:
        meta["saved"] = False
        meta["deleted_from_library"] = True
    asset.meta = meta
    flag_modified(asset, "meta")
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
