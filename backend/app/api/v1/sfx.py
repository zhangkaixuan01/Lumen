"""Built-in SFX library API (Timeline Studio)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from app.core.security import get_current_user
from app.models.user import User
from app.services.sfx_catalog import (
    SFX_CATEGORIES,
    SFX_CATEGORY_LABELS,
    SFX_ID_RE,
    load_catalog,
    resolve_sfx_path,
    search_sfx,
    sfx_entry_to_api_dict,
    sfx_media_type,
)

router = APIRouter(prefix="/sfx", tags=["sfx"])


@router.get("")
async def list_builtin_sfx(
    q: str = Query("", max_length=100),
    category: str | None = Query(None, max_length=32),
    limit: int = Query(100, ge=1, le=100),
    _current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    items = search_sfx(q, category, limit)
    present = {e.category for e in load_catalog()}
    categories = [c for c in SFX_CATEGORIES if c in present]
    return {
        "items": [sfx_entry_to_api_dict(e) for e in items],
        "categories": categories,
        "category_labels": {c: SFX_CATEGORY_LABELS.get(c, c) for c in categories},
    }


@router.get("/{sfx_id}/audio")
async def get_builtin_sfx_audio(sfx_id: str) -> FileResponse:
    if not SFX_ID_RE.match(sfx_id or ""):
        raise HTTPException(status_code=404, detail="音效不存在")
    path = resolve_sfx_path(sfx_id)
    if path is None:
        raise HTTPException(status_code=404, detail="音效不存在")
    return FileResponse(
        path,
        media_type=sfx_media_type(path),
        headers={"Cache-Control": "public, max-age=86400"},
    )
