"""Workflow Templates API with Multi-Team RBAC."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.character_cards import (
    scrub_cross_user_character_cards,
    scrub_cross_user_private_bindings,
)
from app.agents.ops.frame_slots import template_edges_error
from app.api.v1.teams import get_user_accessible_team_ids, resolve_accessible_team
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.library import WorkflowTemplate
from app.models.user import User
from app.services.library_ops import (
    _is_postgres,
    can_modify_template,
    get_user_team_ids,
    json_text_field,
    normalize_template_tags,
)

__all__ = [
    "TemplateCreatePayload",
    "TemplateUpdatePayload",
    "router",
]

router = APIRouter(prefix="/library", tags=["library"])


class TemplateCreatePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str = ""
    space_type: Literal["personal", "team"] = "personal"
    team_id: str | None = None
    cover_url: str | None = None
    tags: list[str] | None = None
    graph_data: dict[str, Any]


class TemplateUpdatePayload(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    tags: list[str] | None = None


class BatchDeleteTemplatesRequest(BaseModel):
    template_ids: list[str] = Field(default_factory=list, max_length=240)


def _scrub_template_character_cards(
    raw_cards: Any,
    *,
    space_type: str | None = None,
) -> list[dict[str, Any]]:
    return scrub_cross_user_character_cards(
        raw_cards,
        sanitize=True,
        strip_personal_voice_clone_urls=(space_type != "personal"),
    )


def _sanitize_template_graph_data(
    raw_gdata: dict[str, Any] | None,
    *,
    space_type: str | None = None,
) -> dict[str, Any]:
    gdata = dict(raw_gdata or {})
    if "character_cards" in gdata:
        gdata["character_cards"] = _scrub_template_character_cards(
            gdata.get("character_cards"),
            space_type=space_type,
        )
    if isinstance(gdata.get("settings"), dict) and "character_cards" in gdata["settings"]:
        s_copy = dict(gdata["settings"])
        s_copy["character_cards"] = _scrub_template_character_cards(
            s_copy.get("character_cards"),
            space_type=space_type,
        )
        gdata["settings"] = s_copy
    if isinstance(gdata.get("nodes"), list):
        clean_nodes: list[Any] = []
        for nd in gdata["nodes"]:
            if not isinstance(nd, dict):
                clean_nodes.append(nd)
                continue
            clean_nodes.append(
                scrub_cross_user_private_bindings(
                    nd,
                    strip_personal_voice_clone_urls=(space_type != "personal"),
                )
            )
        gdata["nodes"] = clean_nodes
    return gdata


def _serialize_template(t: WorkflowTemplate) -> dict[str, Any]:
    gdata = _sanitize_template_graph_data(dict(t.graph_data or {}), space_type=t.space_type)
    tags = normalize_template_tags(gdata.get("tags"))
    return {
        "id": t.id,
        "user_id": t.user_id,
        "space_type": t.space_type,
        "team_id": gdata.get("team_id"),
        "name": t.name,
        "description": t.description,
        "tags": tags,
        "cover_url": t.cover_url,
        "graph_data": gdata,
        "created_at": t.created_at.isoformat(),
    }


def _can_user_see_team_template(
    tpl: WorkflowTemplate,
    *,
    current_user_id: str,
    accessible_team_ids: set[str],
    filter_team_id: str | None = None,
) -> bool:
    tpl_tid = str((tpl.graph_data or {}).get("team_id") or "").strip()
    if filter_team_id:
        if filter_team_id not in accessible_team_ids:
            return False
        return tpl_tid == filter_team_id
    if tpl_tid:
        return tpl_tid in accessible_team_ids
    return bool(tpl.user_id and tpl.user_id == current_user_id)


@router.get("/templates")
async def list_templates(
    scope: Literal["public", "mine", "team", "all"] = Query(default="all"),
    team_id: str | None = Query(default=None),
    limit: int = Query(default=240, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    clean_filter_tid = (team_id or "").strip() or None
    is_pg = _is_postgres(db)

    if scope == "mine":
        accessible_tids = await get_user_team_ids(db, current_user.id)
        tpl_tid_expr = json_text_field(WorkflowTemplate.graph_data, "team_id", is_pg=is_pg)
        tpl_tid_empty = or_(tpl_tid_expr.is_(None), tpl_tid_expr == "")
        mine_team_clauses: list[Any] = [
            WorkflowTemplate.space_type != "team",
            tpl_tid_empty,
        ]
        if accessible_tids:
            mine_team_clauses.append(tpl_tid_expr.in_(list(accessible_tids)))
        rows = (
            await db.scalars(
                select(WorkflowTemplate)
                .where(
                    WorkflowTemplate.user_id == current_user.id,
                    or_(*mine_team_clauses),
                )
                .order_by(WorkflowTemplate.created_at.desc())
                .limit(limit)
            )
        ).all()
        return [
            _serialize_template(r)
            for r in rows
            if r.space_type != "team"
            or _can_user_see_team_template(
                r,
                current_user_id=current_user.id,
                accessible_team_ids=accessible_tids,
                filter_team_id=clean_filter_tid,
            )
        ]

    if scope == "public":
        rows = (
            await db.scalars(
                select(WorkflowTemplate)
                .where(WorkflowTemplate.space_type == "public")
                .order_by(WorkflowTemplate.created_at.desc())
                .limit(limit)
            )
        ).all()
        return [_serialize_template(r) for r in rows]

    accessible_tids = await get_user_accessible_team_ids(db, current_user.id)
    tpl_tid_expr = json_text_field(WorkflowTemplate.graph_data, "team_id", is_pg=is_pg)
    tpl_tid_empty = or_(tpl_tid_expr.is_(None), tpl_tid_expr == "")

    if clean_filter_tid:
        team_clause: Any | None = (
            and_(WorkflowTemplate.space_type == "team", tpl_tid_expr == clean_filter_tid)
            if clean_filter_tid in accessible_tids
            else None
        )
    else:
        team_vis_clauses: list[Any] = [and_(tpl_tid_empty, WorkflowTemplate.user_id == current_user.id)]
        if accessible_tids:
            team_vis_clauses.append(tpl_tid_expr.in_(list(accessible_tids)))
        team_clause = and_(
            WorkflowTemplate.space_type == "team",
            or_(*team_vis_clauses),
        )

    if scope == "team":
        if team_clause is None:
            return []
        rows = (
            await db.scalars(
                select(WorkflowTemplate).where(team_clause).order_by(WorkflowTemplate.created_at.desc()).limit(limit)
            )
        ).all()
        return [
            _serialize_template(r)
            for r in rows
            if _can_user_see_team_template(
                r,
                current_user_id=current_user.id,
                accessible_team_ids=accessible_tids,
                filter_team_id=clean_filter_tid,
            )
        ]

    all_clauses: list[Any] = [
        WorkflowTemplate.space_type == "public",
        and_(
            WorkflowTemplate.space_type != "team",
            WorkflowTemplate.user_id == current_user.id,
        ),
    ]
    if team_clause is not None:
        all_clauses.append(team_clause)

    rows = (
        await db.scalars(
            select(WorkflowTemplate).where(or_(*all_clauses)).order_by(WorkflowTemplate.created_at.desc()).limit(limit)
        )
    ).all()

    visible_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for r in rows:
        if r.space_type == "public":
            allowed = True
        elif r.space_type == "personal":
            allowed = r.user_id == current_user.id
        elif r.space_type == "team":
            allowed = _can_user_see_team_template(
                r,
                current_user_id=current_user.id,
                accessible_team_ids=accessible_tids,
                filter_team_id=clean_filter_tid,
            )
        else:
            allowed = r.user_id == current_user.id

        if allowed and r.id not in seen_ids:
            seen_ids.add(r.id)
            visible_items.append(_serialize_template(r))

    return visible_items


@router.post("/templates", status_code=status.HTTP_201_CREATED)
async def create_template(
    payload: TemplateCreatePayload,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    clean_name = payload.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="模板名称不能为空")

    gdata = _sanitize_template_graph_data(
        dict(payload.graph_data or {}),
        space_type=payload.space_type,
    )
    if error := template_edges_error(gdata):
        raise HTTPException(status_code=400, detail=error)
    if payload.tags is not None:
        gdata["tags"] = normalize_template_tags(payload.tags)
    elif "tags" in gdata:
        gdata["tags"] = normalize_template_tags(gdata.get("tags"))
    if payload.space_type == "team":
        team = await resolve_accessible_team(db, current_user, payload.team_id)
        gdata["team_id"] = team.id
    else:
        gdata.pop("team_id", None)

    tpl = WorkflowTemplate(
        user_id=current_user.id,
        space_type=payload.space_type,
        name=clean_name,
        description=payload.description.strip(),
        cover_url=payload.cover_url,
        graph_data=gdata,
    )
    db.add(tpl)
    await db.commit()
    await db.refresh(tpl)
    return _serialize_template(tpl)


@router.post("/templates/batch-delete")
async def batch_delete_templates(
    payload: BatchDeleteTemplatesRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    clean_ids = list(dict.fromkeys(tid.strip() for tid in payload.template_ids if tid and tid.strip()))
    if not clean_ids:
        return {"deleted_count": 0, "skipped_count": 0}

    rows = (await db.scalars(select(WorkflowTemplate).where(WorkflowTemplate.id.in_(clean_ids)))).all()
    accessible_tids = await get_user_team_ids(db, current_user.id)
    deleted_count = 0
    skipped_count = 0
    for tpl in rows:
        if not can_modify_template(
            tpl,
            current_user.id,
            accessible_team_ids=accessible_tids,
        ):
            skipped_count += 1
            continue
        await db.delete(tpl)
        deleted_count += 1

    if deleted_count > 0:
        await db.commit()

    return {"deleted_count": deleted_count, "skipped_count": skipped_count}


@router.patch("/templates/{template_id}")
async def update_template(
    template_id: str,
    payload: TemplateUpdatePayload,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    tpl = await db.get(WorkflowTemplate, template_id)
    if tpl is None:
        raise HTTPException(status_code=404, detail="模板不存在")
    accessible_tids = await get_user_team_ids(db, current_user.id)
    if not can_modify_template(
        tpl,
        current_user.id,
        accessible_team_ids=accessible_tids,
    ):
        detail = "系统预置模板不可修改" if tpl.space_type == "public" else "仅模板创建者可编辑"
        raise HTTPException(status_code=403, detail=detail)
    if payload.name is not None:
        clean_name = payload.name.strip()
        if not clean_name:
            raise HTTPException(status_code=400, detail="模板名称不能为空")
        tpl.name = clean_name
    if payload.description is not None:
        tpl.description = payload.description.strip()
    gdata = _sanitize_template_graph_data(dict(tpl.graph_data or {}), space_type=tpl.space_type)
    if payload.tags is not None:
        gdata["tags"] = normalize_template_tags(payload.tags)
    if payload.tags is not None or gdata != (tpl.graph_data or {}):
        tpl.graph_data = gdata
        flag_modified(tpl, "graph_data")
    await db.commit()
    await db.refresh(tpl)
    return _serialize_template(tpl)


@router.delete("/templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_template(
    template_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    tpl = await db.get(WorkflowTemplate, template_id)
    if tpl is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    accessible_tids = await get_user_team_ids(db, current_user.id)
    if not can_modify_template(
        tpl,
        current_user.id,
        accessible_team_ids=accessible_tids,
    ):
        detail = "系统预置模板不可删除" if tpl.space_type == "public" else "仅模板创建者可删除"
        raise HTTPException(status_code=403, detail=detail)
    await db.delete(tpl)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
