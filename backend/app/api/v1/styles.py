"""REST API for Official + Personal/Team Director, Art & Omnimedia Style Cards (`/api/v1/library/styles`)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from typing import Any, Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.character_cards import ALLOWED_PRODUCTION_BIBLE_RATIOS
from app.agents.knowledge.catalog import (
    get_builtin_style_card,
    is_model_spec_configured_for_settings,
    load_builtin_style_cards,
    score_style_card,
)
from app.agents.knowledge.schema import (
    ANY_STYLE_ID_RE,
    STYLE_CATEGORY_LABELS,
    StyleArchetypeCard,
    StyleCategory,
    StyleKind,
    normalize_style_category,
    validate_style_card_quality,
)
from app.api.v1.teams import resolve_accessible_team
from app.core.config import get_settings
from app.core.database import get_db, release_readonly_tx
from app.core.security import get_current_user
from app.core.user_credentials import registry_for_user
from app.models.base import generate_id
from app.models.style_card import UserStyleCard
from app.models.user import User
from app.services.library_ops import get_user_team_ids
from app.services.style_extractor import (
    MAX_EXTRACT_IMAGES,
    collect_authorized_style_images,
    extract_style_card_draft,
    persist_style_preview_thumbnails,
)
from app.services.style_library import (
    build_clean_card_payload,
    can_modify_style_card,
    can_read_style_card,
    get_user_admin_team_ids,
    resolve_style_card_by_id,
    sanitize_custom_style_list,
    sanitize_custom_style_text,
    user_style_row_to_archetype,
)
from app.storage import get_storage_provider
from app.storage.auth import (
    extract_storage_object_key,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import cleanup_orphan_storage_keys

router = APIRouter(prefix="/library/styles", tags=["styles"])


def _normalize_optional_style_ratio(v: Any) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("default_ratio must be a string or null")
    s = v.strip().replace("：", ":")
    if not s:
        return None
    if s in ("2.39:1", "2.35:1"):
        s = "21:9"
    if s not in ALLOWED_PRODUCTION_BIBLE_RATIOS:
        raise ValueError(
            f"不支持的默认画幅 {s!r}，仅支持：{', '.join(sorted(ALLOWED_PRODUCTION_BIBLE_RATIOS))}"
        )
    return s


def _extract_style_preview_key(
    raw_url: str,
    *,
    style_id: str,
    storage: Any = None,
) -> str | None:
    u_str = str(raw_url or "").strip()
    if not u_str:
        return None
    obj_key = extract_storage_object_key(u_str, storage=storage)
    prefix = f"styles/{style_id}/"
    if not obj_key:
        stripped = unquote(u_str.split("?", 1)[0].split("#", 1)[0]).lstrip("/")
        idx_sp = stripped.lower().find(prefix.lower())
        if idx_sp == 0 or (idx_sp > 0 and stripped[idx_sp - 1] == "/"):
            obj_key = normalize_storage_object_key(stripped[idx_sp:])
    if obj_key and obj_key.startswith(prefix) and len(obj_key.split("/")) == 3:
        return obj_key
    return None


async def _resolve_preview_urls_for_response(
    style_id: str,
    raw_urls: list[str] | None,
    *,
    sem: asyncio.Semaphore | None = None,
) -> list[str]:
    urls = [str(u) for u in (raw_urls or []) if str(u or "").strip()]
    if not urls or not bool(getattr(get_settings(), "storage_private_bucket", False)):
        return urls
    storage = get_storage_provider()

    async def _resolve_one(u_str: str) -> str:
        obj_key = _extract_style_preview_key(u_str, style_id=style_id, storage=storage)
        if obj_key:
            with contextlib.suppress(Exception):
                if sem is not None:
                    async with sem:
                        signed = await storage.create_presigned_get(obj_key, expires_seconds=3600)
                else:
                    signed = await storage.create_presigned_get(obj_key, expires_seconds=3600)
                if signed:
                    return signed
        return u_str

    return list(await asyncio.gather(*(_resolve_one(u_str) for u_str in urls)))


class RecommendedModelsPayload(BaseModel):
    image: list[str] = Field(default_factory=list, max_length=5)
    video: list[str] = Field(default_factory=list, max_length=6)
    audio: list[str] = Field(default_factory=list, max_length=5)


class StyleCardCreateRequest(BaseModel):
    space_type: Literal["personal", "team"] = "personal"
    team_id: str | None = Field(default=None, max_length=64)
    kind: StyleKind = "style"
    category: str = Field(default="commercial_tvc", max_length=48)
    title: str = Field(..., min_length=2, max_length=120)
    aliases: list[str] = Field(default_factory=list, max_length=14)
    tags: list[str] = Field(default_factory=list, max_length=18)
    summary_l0: str = Field(default="", max_length=320)
    default_ratio: str | None = Field(default=None, max_length=16)
    bible_medium_anchor: str = Field(..., min_length=4, max_length=120)
    optical_and_color: str = Field(default="", max_length=320)
    camera_and_staging: str = Field(default="", max_length=320)
    pacing_and_sound: str = Field(default="", max_length=280)
    safe_zones_and_specs: str = Field(default="", max_length=280)
    shot_prompt_formula: str = Field(default="", max_length=320)
    positive_guardrails: str = Field(default="", max_length=260)
    recommended_models: RecommendedModelsPayload | None = None
    inspect_checklist: list[str] = Field(default_factory=list, max_length=6)
    forked_from_style_id: str | None = Field(default=None, max_length=64)
    inherit_fork_previews: bool = True
    preview_asset_ids: list[str] = Field(default_factory=list, max_length=4)
    preview_canvas_id: str | None = Field(default=None, max_length=64)
    preview_node_ids: list[str] = Field(default_factory=list, max_length=4)

    @field_validator("default_ratio", mode="before")
    @classmethod
    def _validate_default_ratio(cls, v: Any) -> str | None:
        return _normalize_optional_style_ratio(v)


class StyleCardUpdateRequest(BaseModel):
    space_type: Literal["personal", "team"] | None = None
    team_id: str | None = Field(default=None, max_length=64)
    kind: StyleKind | None = None
    category: str | None = Field(default=None, max_length=48)
    title: str | None = Field(default=None, min_length=2, max_length=120)
    aliases: list[str] | None = Field(default=None, max_length=14)
    tags: list[str] | None = Field(default=None, max_length=18)
    summary_l0: str | None = Field(default=None, max_length=320)
    default_ratio: str | None = Field(default=None, max_length=16)
    bible_medium_anchor: str | None = Field(default=None, max_length=120)
    optical_and_color: str | None = Field(default=None, max_length=320)
    camera_and_staging: str | None = Field(default=None, max_length=320)
    pacing_and_sound: str | None = Field(default=None, max_length=280)
    safe_zones_and_specs: str | None = Field(default=None, max_length=280)
    shot_prompt_formula: str | None = Field(default=None, max_length=320)
    positive_guardrails: str | None = Field(default=None, max_length=260)
    recommended_models: RecommendedModelsPayload | None = None
    inspect_checklist: list[str] | None = Field(default=None, max_length=6)
    preview_asset_ids: list[str] | None = Field(default=None, max_length=4)
    preview_canvas_id: str | None = Field(default=None, max_length=64)
    preview_node_ids: list[str] | None = Field(default=None, max_length=4)

    @field_validator("default_ratio", mode="before")
    @classmethod
    def _validate_default_ratio(cls, v: Any) -> str | None:
        return _normalize_optional_style_ratio(v)


class StyleCardExtractRequest(BaseModel):
    asset_ids: list[str] = Field(default_factory=list, max_length=MAX_EXTRACT_IMAGES)
    canvas_id: str | None = Field(default=None, max_length=64)
    node_ids: list[str] = Field(default_factory=list, max_length=MAX_EXTRACT_IMAGES)
    hint_text: str = Field(default="", max_length=1000)
    preferred_kind: StyleKind | None = None
    auto_save: bool = False
    space_type: Literal["personal", "team"] = "personal"
    team_id: str | None = Field(default=None, max_length=64)


def _serialize_archetype_card(
    card: StyleArchetypeCard,
    *,
    preview_image_urls: list[str] | None = None,
    can_edit: bool = False,
    can_delete: bool = False,
    created_at: str | None = None,
    updated_at: str | None = None,
    eff_settings: Any = None,
) -> dict[str, Any]:
    rec = card.recommended_models
    if eff_settings is not None:
        avail_models = {
            "image": [m for m in rec.image if is_model_spec_configured_for_settings(m, eff_settings)],
            "video": [m for m in rec.video if is_model_spec_configured_for_settings(m, eff_settings)],
            "audio": [m for m in rec.audio if is_model_spec_configured_for_settings(m, eff_settings)],
        }
    else:
        avail_models = rec.model_dump()

    return {
        "style_id": card.style_id,
        "space_type": card.space_type,
        "owner_user_id": card.owner_user_id,
        "team_id": card.team_id,
        "forked_from_style_id": card.forked_from_style_id,
        "kind": card.kind,
        "category": card.category,
        "category_label": STYLE_CATEGORY_LABELS.get(card.category, card.category),
        "title": card.title,
        "aliases": list(card.aliases),
        "tags": list(card.tags),
        "summary_l0": card.summary_l0,
        "default_ratio": card.default_ratio,
        "bible_medium_anchor": card.bible_medium_anchor,
        "optical_and_color": card.optical_and_color,
        "camera_and_staging": card.camera_and_staging,
        "pacing_and_sound": card.pacing_and_sound,
        "safe_zones_and_specs": card.safe_zones_and_specs,
        "shot_prompt_formula": card.shot_prompt_formula,
        "positive_guardrails": card.positive_guardrails,
        "recommended_models": rec.model_dump(),
        "available_recommended_models": avail_models,
        "inspect_checklist": list(card.inspect_checklist),
        "preview_image_urls": list(preview_image_urls or []),
        "can_edit": can_edit,
        "can_delete": can_delete,
        "created_at": created_at,
        "updated_at": updated_at,
    }


@router.get("")
async def list_style_cards(
    scope: Literal["all", "official", "personal", "team"] = Query(default="all"),
    team_id: str | None = Query(default=None, max_length=64),
    kind: StyleKind | None = Query(default=None),
    category: str | None = Query(default=None, max_length=48),
    q: str = Query(default="", max_length=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    uid = str(current_user.id)
    accessible_tids = await get_user_team_ids(db, uid)
    admin_tids = await get_user_admin_team_ids(db, uid)
    eff_settings = registry_for_user(current_user).settings
    norm_cat = normalize_style_category(category)
    clean_q = (q or "").strip()

    items_with_score: list[tuple[float, int, dict[str, Any]]] = []
    order_counter = 0
    row_snapshots: list[
        tuple[float, int, StyleArchetypeCard, str, list[str], bool, str | None, str | None]
    ] = []

    # 1) Custom personal / team cards first
    if scope in ("all", "personal", "team"):
        clauses = []
        if scope in ("all", "personal"):
            clauses.append(
                and_(
                    UserStyleCard.user_id == uid,
                    UserStyleCard.space_type == "personal",
                )
            )
        if scope in ("all", "team"):
            clean_tid = (team_id or "").strip() or None
            if clean_tid:
                if clean_tid not in accessible_tids:
                    if scope == "team":
                        raise HTTPException(status_code=403, detail="无权访问该团队风格库")
                else:
                    clauses.append(
                        and_(
                            UserStyleCard.space_type == "team",
                            UserStyleCard.team_id == clean_tid,
                        )
                    )
            elif accessible_tids:
                clauses.append(
                    and_(
                        UserStyleCard.space_type == "team",
                        UserStyleCard.team_id.in_(accessible_tids),
                    )
                )

        if clauses:
            where_conds: list[Any] = [or_(*clauses)]
            if kind in ("style", "format"):
                where_conds.append(UserStyleCard.kind == kind)
            if norm_cat:
                where_conds.append(UserStyleCard.category == norm_cat)
            rows = (
                await db.scalars(
                    select(UserStyleCard)
                    .where(*where_conds)
                    .order_by(UserStyleCard.updated_at.desc())
                    .limit(300)
                )
            ).all()
            for row in rows:
                if not can_read_style_card(row, uid, accessible_team_ids=accessible_tids):
                    continue
                card = user_style_row_to_archetype(row)
                if card is None:
                    continue
                if kind and card.kind != kind:
                    continue
                if norm_cat and card.category != norm_cat:
                    continue
                sc = score_style_card(clean_q, card) if clean_q else 100.0
                if clean_q and sc < 6.0:
                    continue
                can_mod = can_modify_style_card(
                    row,
                    uid,
                    accessible_team_ids=accessible_tids,
                    admin_team_ids=admin_tids,
                )
                row_snapshots.append(
                    (
                        sc,
                        order_counter,
                        card,
                        str(row.id),
                        list(row.preview_image_urls or []),
                        can_mod,
                        row.created_at.isoformat() if row.created_at else None,
                        row.updated_at.isoformat() if row.updated_at else None,
                    )
                )
                order_counter += 1

    await release_readonly_tx(db)

    if row_snapshots:
        is_private_bucket = bool(getattr(get_settings(), "storage_private_bucket", False))
        if is_private_bucket:
            presign_sem = asyncio.Semaphore(16)
            resolved_preview_lists = await asyncio.gather(
                *(
                    _resolve_preview_urls_for_response(
                        row_id, raw_previews, sem=presign_sem
                    )
                    for _, _, _, row_id, raw_previews, _, _, _ in row_snapshots
                )
            )
        else:
            resolved_preview_lists = [
                [str(u) for u in raw_previews if str(u or "").strip()]
                for _, _, _, _, raw_previews, _, _, _ in row_snapshots
            ]

        for (
            sc,
            ord_idx,
            card,
            _row_id,
            _raw_previews,
            can_mod,
            created_iso,
            updated_iso,
        ), resolved_previews in zip(row_snapshots, resolved_preview_lists, strict=True):
            items_with_score.append(
                (
                    sc,
                    ord_idx,
                    _serialize_archetype_card(
                        card,
                        preview_image_urls=resolved_previews,
                        can_edit=can_mod,
                        can_delete=can_mod,
                        created_at=created_iso,
                        updated_at=updated_iso,
                        eff_settings=eff_settings,
                    ),
                )
            )

    # 2) Official built-in cards
    if scope in ("all", "official"):
        for card in load_builtin_style_cards():
            if kind and card.kind != kind:
                continue
            if norm_cat and card.category != norm_cat:
                continue
            sc = score_style_card(clean_q, card) if clean_q else 50.0
            if clean_q and sc < 6.0:
                continue
            items_with_score.append(
                (
                    sc,
                    order_counter,
                    _serialize_archetype_card(
                        card,
                        preview_image_urls=[],
                        can_edit=False,
                        can_delete=False,
                        eff_settings=eff_settings,
                    ),
                )
            )
            order_counter += 1

    if clean_q:
        items_with_score.sort(key=lambda it: (-it[0], it[1]))

    return {
        "items": [it[2] for it in items_with_score],
        "total": len(items_with_score),
    }


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_style_card(
    payload: StyleCardCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    resolved_tid: str | None = None
    if payload.space_type == "team":
        raw_tid = (payload.team_id or "").strip()
        if not raw_tid:
            raise HTTPException(status_code=400, detail="团队空间风格卡必须指定有效的 team_id")
        team = await resolve_accessible_team(db, current_user, raw_tid)
        resolved_tid = team.id

    clean_prev_aids = [
        str(a).strip() for a in (payload.preview_asset_ids or []) if str(a or "").strip()
    ]
    clean_prev_nids = [
        str(n).strip() for n in (payload.preview_node_ids or []) if str(n or "").strip()
    ]
    clean_prev_cid = (payload.preview_canvas_id or "").strip() or None
    if clean_prev_nids and not clean_prev_cid:
        raise HTTPException(
            status_code=400,
            detail="指定画布节点作为预览图时必须提供 preview_canvas_id",
        )

    norm_cat: StyleCategory = normalize_style_category(payload.category) or (
        "media_format" if payload.kind == "format" else "commercial_tvc"
    )
    title_clean = sanitize_custom_style_text(payload.title, 120)
    if len(title_clean) < 2:
        raise HTTPException(status_code=400, detail="风格标题至少需要 2 个有效字符")

    clean_payload = build_clean_card_payload(
        kind=payload.kind,
        category=norm_cat,
        raw_payload={
            "default_ratio": payload.default_ratio,
            "bible_medium_anchor": payload.bible_medium_anchor,
            "optical_and_color": payload.optical_and_color,
            "camera_and_staging": payload.camera_and_staging,
            "pacing_and_sound": payload.pacing_and_sound,
            "safe_zones_and_specs": payload.safe_zones_and_specs,
            "shot_prompt_formula": payload.shot_prompt_formula,
            "positive_guardrails": payload.positive_guardrails,
            "recommended_models": (
                payload.recommended_models.model_dump()
                if payload.recommended_models is not None
                else None
            ),
            "inspect_checklist": payload.inspect_checklist,
        },
        fallback_title=title_clean,
        fallback_summary=payload.summary_l0,
    )
    summary_clean = sanitize_custom_style_text(payload.summary_l0, 136)
    if len(summary_clean) < 8:
        summary_clean = f"{title_clean} · {clean_payload['bible_medium_anchor']}"[:136]

    fork_src_raw = str(payload.forked_from_style_id or "").strip()
    fork_src: str | None = None
    fork_src_row: UserStyleCard | None = None
    if fork_src_raw and ANY_STYLE_ID_RE.fullmatch(fork_src_raw):
        src_card = await resolve_style_card_by_id(
            db, fork_src_raw, requester_user_id=current_user.id
        )
        if src_card is not None:
            fork_src = src_card.style_id
            if fork_src.startswith("stl_"):
                fork_src_row = await db.get(UserStyleCard, fork_src)

    new_id = generate_id("stl")
    clean_aliases = sanitize_custom_style_list(payload.aliases, max_items=12, item_max_len=48)
    clean_tags = sanitize_custom_style_list(payload.tags, max_items=16, item_max_len=32)

    row = UserStyleCard(
        id=new_id,
        user_id=current_user.id,
        team_id=resolved_tid,
        space_type=payload.space_type,
        kind=clean_payload["kind"],
        category=clean_payload["category"],
        title=title_clean,
        aliases=clean_aliases,
        tags=clean_tags,
        summary_l0=summary_clean,
        card_payload=clean_payload,
        preview_image_urls=[],
        forked_from_style_id=fork_src,
    )
    pre_card = user_style_row_to_archetype(row)
    if pre_card is None or validate_style_card_quality(pre_card, strict_official=False):
        raise HTTPException(status_code=400, detail="风格卡结构校验未通过")

    storage = get_storage_provider()
    preview_urls: list[str] = []
    uploaded_keys: list[str] = []
    did_release_tx = False
    if clean_prev_aids or clean_prev_nids:
        prep_imgs, _, _, _ = await collect_authorized_style_images(
            db,
            current_user,
            asset_ids=clean_prev_aids,
            canvas_id=clean_prev_cid,
            node_ids=clean_prev_nids,
            max_images=4,
        )
        did_release_tx = True
        preview_urls = await persist_style_preview_thumbnails(new_id, prep_imgs, max_previews=4)
        uploaded_keys = [
            k
            for u in preview_urls
            if (k := _extract_style_preview_key(u, style_id=new_id, storage=storage))
        ]
    elif (
        payload.inherit_fork_previews
        and fork_src
        and fork_src.startswith("stl_")
        and fork_src_row is not None
        and fork_src_row.preview_image_urls
    ):
        src_keys: list[str] = []
        for raw_u in list(fork_src_row.preview_image_urls or [])[:4]:
            sk = _extract_style_preview_key(str(raw_u or ""), style_id=fork_src, storage=storage)
            if sk and await is_storage_object_key_authorized(
                sk, requester_user_id=current_user.id, db=db
            ):
                src_keys.append(sk)
        await release_readonly_tx(db)
        did_release_tx = True
        out_idx = 0
        for sk in src_keys:
            with contextlib.suppress(Exception):
                data = await storage.get_bytes(sk, max_bytes=5 * 1024 * 1024)
                if data:
                    dst_key = f"styles/{new_id}/preview_{out_idx}.webp"
                    stored = await storage.put_bytes(
                        data,
                        object_key=dst_key,
                        content_type="image/webp",
                    )
                    uploaded_keys.append(stored.object_key)
                    ver = hashlib.sha256(data).hexdigest()[:10]
                    sep = "&" if "?" in stored.public_url else "?"
                    preview_urls.append(f"{stored.public_url}{sep}v={ver}")
                    out_idx += 1

    try:
        if (preview_urls or did_release_tx) and resolved_tid:
            team = await resolve_accessible_team(db, current_user, resolved_tid)
            row.team_id = team.id
        row.preview_image_urls = preview_urls
        db.add(row)
        await db.commit()
    except BaseException:
        with contextlib.suppress(BaseException):
            await db.rollback()
        if uploaded_keys:
            await cleanup_orphan_storage_keys(storage, uploaded_keys)
        raise
    await db.refresh(row)

    card = user_style_row_to_archetype(row)
    if card is None:
        raise HTTPException(status_code=400, detail="风格卡结构校验未通过")
    row_id = str(row.id)
    raw_previews = list(row.preview_image_urls or [])
    created_iso = row.created_at.isoformat() if row.created_at else None
    updated_iso = row.updated_at.isoformat() if row.updated_at else None
    eff_settings = registry_for_user(current_user).settings
    await release_readonly_tx(db)
    resolved_previews = await _resolve_preview_urls_for_response(
        row_id, raw_previews
    )
    return _serialize_archetype_card(
        card,
        preview_image_urls=resolved_previews,
        can_edit=True,
        can_delete=True,
        created_at=created_iso,
        updated_at=updated_iso,
        eff_settings=eff_settings,
    )


@router.patch("/{style_id}")
async def update_style_card(
    style_id: str,
    payload: StyleCardUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    clean_id = (style_id or "").strip()
    if get_builtin_style_card(clean_id) is not None:
        raise HTTPException(
            status_code=403,
            detail="官方内置精品卡不可直接覆盖，请点击「复制定制」创建私有副本",
        )
    row = await db.get(UserStyleCard, clean_id)
    if row is None:
        raise HTTPException(status_code=404, detail="未找到指定的风格卡")

    accessible_tids = await get_user_team_ids(db, current_user.id)
    admin_tids = await get_user_admin_team_ids(db, current_user.id)
    if not can_modify_style_card(
        row,
        current_user.id,
        accessible_team_ids=accessible_tids,
        admin_team_ids=admin_tids,
    ):
        raise HTTPException(status_code=403, detail="无权编辑该风格卡")

    next_space: Literal["personal", "team"] = (
        payload.space_type
        if payload.space_type is not None
        else ("team" if row.space_type == "team" else "personal")
    )
    raw_next_tid = (
        (payload.team_id or "").strip()
        if "team_id" in payload.model_fields_set
        else (row.team_id or "").strip()
    )
    next_tid: str | None = None if next_space == "personal" else (raw_next_tid or None)
    if next_space == "team" and not next_tid:
        raise HTTPException(status_code=400, detail="团队空间必须指定有效的 team_id")

    space_or_team_changed = (next_space != row.space_type) or (next_tid != row.team_id)
    if space_or_team_changed and row.user_id != current_user.id:
        raise HTTPException(
            status_code=403,
            detail="仅风格卡原创建者可变更所属空间或迁移团队；如需跨空间另存请复制创建新卡",
        )
    if next_space == "team" and next_tid and space_or_team_changed:
        team = await resolve_accessible_team(db, current_user, next_tid)
        next_tid = team.id

    clean_prev_aids = (
        [str(a).strip() for a in payload.preview_asset_ids if str(a or "").strip()]
        if payload.preview_asset_ids is not None
        else None
    )
    clean_prev_nids = (
        [str(n).strip() for n in payload.preview_node_ids if str(n or "").strip()]
        if payload.preview_node_ids is not None
        else None
    )
    clean_prev_cid = (payload.preview_canvas_id or "").strip() or None
    if clean_prev_nids and not clean_prev_cid:
        raise HTTPException(
            status_code=400,
            detail="指定画布节点作为预览图时必须提供 preview_canvas_id",
        )

    eff_kind: StyleKind = (
        payload.kind
        if payload.kind in ("style", "format")
        else ("format" if row.kind == "format" else "style")
    )
    eff_cat: StyleCategory = (
        normalize_style_category(payload.category)
        if payload.category is not None
        else normalize_style_category(row.category)
    ) or ("media_format" if eff_kind == "format" else "commercial_tvc")

    if payload.title is not None:
        next_title = sanitize_custom_style_text(payload.title, 120)
        if len(next_title) < 2:
            raise HTTPException(status_code=400, detail="风格标题至少需要 2 个有效字符")
    else:
        next_title = row.title

    next_aliases = (
        sanitize_custom_style_list(payload.aliases, max_items=12, item_max_len=48)
        if payload.aliases is not None
        else list(row.aliases or [])
    )
    next_tags = (
        sanitize_custom_style_list(payload.tags, max_items=16, item_max_len=32)
        if payload.tags is not None
        else list(row.tags or [])
    )

    merged_raw = dict(row.card_payload or {})
    if "default_ratio" in payload.model_fields_set:
        merged_raw["default_ratio"] = payload.default_ratio
    for field_name in (
        "bible_medium_anchor",
        "optical_and_color",
        "camera_and_staging",
        "pacing_and_sound",
        "safe_zones_and_specs",
        "shot_prompt_formula",
        "positive_guardrails",
        "inspect_checklist",
    ):
        val = getattr(payload, field_name)
        if val is not None:
            merged_raw[field_name] = val
    if payload.recommended_models is not None:
        merged_raw["recommended_models"] = payload.recommended_models.model_dump()

    clean_payload = build_clean_card_payload(
        kind=eff_kind,
        category=eff_cat,
        raw_payload=merged_raw,
        fallback_title=next_title,
        fallback_summary=payload.summary_l0 if payload.summary_l0 is not None else row.summary_l0,
    )

    if payload.summary_l0 is not None:
        s_clean = sanitize_custom_style_text(payload.summary_l0, 136)
        next_summary = (
            s_clean
            if len(s_clean) >= 8
            else f"{next_title} · {clean_payload['bible_medium_anchor']}"[:136]
        )
    else:
        next_summary = row.summary_l0

    # Pre-validate prospective StyleArchetypeCard BEFORE uploading previews or mutating `row`!
    prospective_row = UserStyleCard(
        id=row.id,
        user_id=row.user_id,
        team_id=next_tid,
        space_type=next_space,
        kind=clean_payload["kind"],
        category=clean_payload["category"],
        title=next_title,
        aliases=next_aliases,
        tags=next_tags,
        summary_l0=next_summary,
        card_payload=clean_payload,
        preview_image_urls=list(row.preview_image_urls or []),
        forked_from_style_id=row.forked_from_style_id,
    )
    prospective_card = user_style_row_to_archetype(prospective_row)
    if prospective_card is None or validate_style_card_quality(
        prospective_card, strict_official=False
    ):
        raise HTTPException(status_code=400, detail="风格卡更新后校验未通过")

    uid = str(current_user.id)
    storage = get_storage_provider()
    old_preview_urls = list(row.preview_image_urls or [])
    old_keys = {
        k
        for u in old_preview_urls
        if (k := _extract_style_preview_key(u, style_id=clean_id, storage=storage))
    }
    update_previews = (
        payload.preview_asset_ids is not None or payload.preview_node_ids is not None
    )
    ran_external_preview_io = bool(update_previews and (clean_prev_aids or clean_prev_nids))
    next_preview_urls: list[str] = old_preview_urls
    new_keys: set[str] = set(old_keys)
    newly_uploaded_keys: set[str] = set()
    if update_previews:
        if not clean_prev_aids and not clean_prev_nids:
            next_preview_urls = []
            new_keys = set()
        else:
            prep_imgs, _, _, _ = await collect_authorized_style_images(
                db,
                current_user,
                asset_ids=clean_prev_aids,
                canvas_id=clean_prev_cid,
                node_ids=clean_prev_nids,
                max_images=4,
            )
            next_preview_urls = await persist_style_preview_thumbnails(
                clean_id,
                prep_imgs,
                max_previews=4,
                avoid_keys=old_keys,
            )
            new_keys = {
                k
                for u in next_preview_urls
                if (k := _extract_style_preview_key(u, style_id=clean_id, storage=storage))
            }
            newly_uploaded_keys = new_keys - old_keys

    try:
        if ran_external_preview_io:
            row = await db.get(UserStyleCard, clean_id, populate_existing=True)
            if row is None:
                raise HTTPException(status_code=404, detail="未找到指定的风格卡")
            accessible_tids = await get_user_team_ids(db, uid)
            admin_tids = await get_user_admin_team_ids(db, uid)
            if not can_modify_style_card(
                row,
                uid,
                accessible_team_ids=accessible_tids,
                admin_team_ids=admin_tids,
            ):
                raise HTTPException(status_code=403, detail="无权编辑该风格卡")
            if ((next_space != row.space_type) or (next_tid != row.team_id)) and row.user_id != uid:
                raise HTTPException(
                    status_code=403,
                    detail="仅风格卡原创建者可变更所属空间或迁移团队；如需跨空间另存请复制创建新卡",
                )
            if next_space == "team" and next_tid:
                team = await resolve_accessible_team(db, current_user, next_tid)
                next_tid = team.id
            old_keys = {
                k
                for u in list(row.preview_image_urls or [])
                if (k := _extract_style_preview_key(u, style_id=clean_id, storage=storage))
            }

        row.space_type = next_space
        row.team_id = next_tid
        row.title = next_title
        if payload.aliases is not None:
            row.aliases = next_aliases
            flag_modified(row, "aliases")
        if payload.tags is not None:
            row.tags = next_tags
            flag_modified(row, "tags")
        row.kind = clean_payload["kind"]
        row.category = clean_payload["category"]
        row.card_payload = clean_payload
        flag_modified(row, "card_payload")
        if payload.summary_l0 is not None:
            row.summary_l0 = next_summary
        if update_previews:
            row.preview_image_urls = next_preview_urls
            flag_modified(row, "preview_image_urls")

        await db.commit()
    except BaseException:
        with contextlib.suppress(BaseException):
            await db.rollback()
        if newly_uploaded_keys:
            await cleanup_orphan_storage_keys(storage, newly_uploaded_keys)
        raise
    await db.refresh(row)

    if update_previews:
        orphan_keys = [
            orphan_key
            for orphan_key in (old_keys - new_keys)
            if orphan_key.startswith(f"styles/{clean_id}/")
        ]
        if orphan_keys:
            await cleanup_orphan_storage_keys(storage, orphan_keys)

    card = user_style_row_to_archetype(row)
    if card is None:
        raise HTTPException(status_code=400, detail="风格卡更新后校验未通过")
    row_id = str(row.id)
    raw_previews = list(row.preview_image_urls or [])
    created_iso = row.created_at.isoformat() if row.created_at else None
    updated_iso = row.updated_at.isoformat() if row.updated_at else None
    eff_settings = registry_for_user(current_user).settings
    await release_readonly_tx(db)
    resolved_previews = await _resolve_preview_urls_for_response(
        row_id, raw_previews
    )
    return _serialize_archetype_card(
        card,
        preview_image_urls=resolved_previews,
        can_edit=True,
        can_delete=True,
        created_at=created_iso,
        updated_at=updated_iso,
        eff_settings=eff_settings,
    )


@router.delete("/{style_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_style_card(
    style_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    clean_id = (style_id or "").strip()
    if get_builtin_style_card(clean_id) is not None:
        raise HTTPException(status_code=403, detail="官方内置精品卡不可删除")

    row = await db.get(UserStyleCard, clean_id)
    if row is None:
        raise HTTPException(status_code=404, detail="未找到指定的风格卡")

    accessible_tids = await get_user_team_ids(db, current_user.id)
    admin_tids = await get_user_admin_team_ids(db, current_user.id)
    if not can_modify_style_card(
        row,
        current_user.id,
        accessible_team_ids=accessible_tids,
        admin_team_ids=admin_tids,
    ):
        raise HTTPException(status_code=403, detail="无权删除该风格卡")

    preview_urls = list(row.preview_image_urls or [])
    await db.delete(row)
    await db.commit()

    storage = get_storage_provider()
    orphan_keys = [
        obj_key
        for p_url in preview_urls
        if (
            obj_key := _extract_style_preview_key(
                str(p_url or ""), style_id=clean_id, storage=storage
            )
        )
        and obj_key.startswith(f"styles/{clean_id}/")
    ]
    if orphan_keys:
        await cleanup_orphan_storage_keys(storage, orphan_keys)

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/extract")
async def extract_style_card_endpoint(
    payload: StyleCardExtractRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    resolved_tid: str | None = None
    if payload.auto_save and payload.space_type == "team":
        raw_tid = (payload.team_id or "").strip()
        if not raw_tid:
            raise HTTPException(status_code=400, detail="团队空间风格卡必须指定有效的 team_id")
        team = await resolve_accessible_team(db, current_user, raw_tid)
        resolved_tid = team.id

    draft, prepared_imgs = await extract_style_card_draft(
        db,
        current_user,
        asset_ids=payload.asset_ids,
        canvas_id=payload.canvas_id,
        node_ids=payload.node_ids,
        hint_text=payload.hint_text,
        preferred_kind=payload.preferred_kind,
    )

    saved_item: dict[str, Any] | None = None
    if payload.auto_save:
        if payload.space_type == "team":
            team = await resolve_accessible_team(db, current_user, resolved_tid)
            resolved_tid = team.id
            if prepared_imgs:
                await release_readonly_tx(db)

        new_id = generate_id("stl")
        clean_payload = build_clean_card_payload(
            kind=draft["kind"],
            category=draft["category"],
            raw_payload=draft,
            fallback_title=draft["title"],
            fallback_summary=draft["summary_l0"],
        )
        row = UserStyleCard(
            id=new_id,
            user_id=current_user.id,
            team_id=resolved_tid if payload.space_type == "team" else None,
            space_type=payload.space_type,
            kind=clean_payload["kind"],
            category=clean_payload["category"],
            title=draft["title"],
            aliases=draft["aliases"],
            tags=draft["tags"],
            summary_l0=draft["summary_l0"],
            card_payload=clean_payload,
            preview_image_urls=[],
            forked_from_style_id=None,
        )
        pre_card = user_style_row_to_archetype(row)
        if pre_card is None or validate_style_card_quality(pre_card, strict_official=False):
            raise HTTPException(status_code=400, detail="风格卡结构校验未通过")

        storage = get_storage_provider()
        preview_urls = await persist_style_preview_thumbnails(
            new_id, prepared_imgs, max_previews=4
        )
        uploaded_keys = [
            k
            for u in preview_urls
            if (k := _extract_style_preview_key(u, style_id=new_id, storage=storage))
        ]
        try:
            if payload.space_type == "team" and prepared_imgs:
                team = await resolve_accessible_team(db, current_user, resolved_tid)
                row.team_id = team.id
            row.preview_image_urls = preview_urls
            db.add(row)
            await db.commit()
        except BaseException:
            with contextlib.suppress(BaseException):
                await db.rollback()
            if uploaded_keys:
                await cleanup_orphan_storage_keys(storage, uploaded_keys)
            raise
        await db.refresh(row)
        card = user_style_row_to_archetype(row)
        if card is not None:
            row_id = str(row.id)
            created_iso = row.created_at.isoformat() if row.created_at else None
            updated_iso = row.updated_at.isoformat() if row.updated_at else None
            eff_settings = registry_for_user(current_user).settings
            await release_readonly_tx(db)
            resolved_previews = await _resolve_preview_urls_for_response(
                row_id, preview_urls
            )
            saved_item = _serialize_archetype_card(
                card,
                preview_image_urls=resolved_previews,
                can_edit=True,
                can_delete=True,
                created_at=created_iso,
                updated_at=updated_iso,
                eff_settings=eff_settings,
            )

    return {
        "draft": draft,
        "source_image_count": len(prepared_imgs),
        "saved": saved_item,
    }
