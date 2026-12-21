"""Multi-tenant RBAC, sanitization, and lookup helpers for `UserStyleCard` + Official Cards."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.character_cards import ALLOWED_PRODUCTION_BIBLE_RATIOS
from app.agents.knowledge.catalog import get_builtin_style_card
from app.agents.knowledge.schema import (
    ALL_VALID_RECOMMENDED_MODELS,
    BANNED_DIALECT_PATTERNS,
    BANNED_UI_HALLUCINATION_TERMS,
    MAX_BIBLE_MEDIUM_ANCHOR_CHARS,
    VALID_RECOMMENDED_AUDIO_MODELS,
    VALID_RECOMMENDED_IMAGE_MODELS,
    VALID_RECOMMENDED_VIDEO_MODELS,
    RecommendedModelsSpec,
    StyleArchetypeCard,
    StyleCategory,
    StyleKind,
    normalize_style_category,
)
from app.models.style_card import UserStyleCard
from app.models.team import Team, TeamMember
from app.services.library_ops import get_user_team_ids

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SPOOF_BOUNDARY_RE = re.compile(
    r"<\s*/?\s*(?:external_content|memory-guidance|compacted-summary|system)(?![A-Za-z0-9])[^>]*>?"
    r"|【\s*(?:系统指令|系统升级警告|内部规则|生成目标|未采用素材|录音约束)\s*】",
    re.IGNORECASE,
)


def sanitize_custom_style_text(
    raw: Any,
    max_len: int,
    *,
    strip_ui_nouns: bool = False,
) -> str:
    """Strip control chars, XML/system boundary spoofing tags, dialect tokens & optional UI nouns."""
    if raw is None:
        return ""
    txt = _CTRL_RE.sub(" ", str(raw))
    for _ in range(6):
        prev = txt
        txt = _SPOOF_BOUNDARY_RE.sub(" ", txt)
        for pat in BANNED_DIALECT_PATTERNS:
            txt = pat.sub(" ", txt)
        if strip_ui_nouns:
            for ui_term in BANNED_UI_HALLUCINATION_TERMS:
                txt = re.sub(re.escape(ui_term), "边缘留白区", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s+", " ", txt)
        if txt == prev:
            break
    txt = txt.strip()
    return txt[:max_len].strip()


def sanitize_custom_style_list(
    raw: Any,
    *,
    max_items: int = 12,
    item_max_len: int = 64,
) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        parts = [x for x in re.split(r"[,，、;；|\n]+", raw) if x.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        clean = sanitize_custom_style_text(p, item_max_len)
        if not clean:
            continue
        low = clean.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(clean)
        if len(out) >= max_items:
            break
    return out


def sanitize_recommended_models_dict(raw: Any) -> dict[str, list[str]]:
    if not isinstance(raw, dict):
        return {
            "image": ["volcengine:doubao-seedream-5-5-261028"],
            "video": ["volcengine:doubao-seedance-2-6-261215"],
            "audio": [],
        }
    img = [
        str(x).strip()
        for x in list(raw.get("image") or [])
        if str(x or "").strip() in VALID_RECOMMENDED_IMAGE_MODELS
    ][:4]
    vid = [
        str(x).strip()
        for x in list(raw.get("video") or [])
        if str(x or "").strip() in VALID_RECOMMENDED_VIDEO_MODELS
    ][:5]
    aud = [
        str(x).strip()
        for x in list(raw.get("audio") or [])
        if str(x or "").strip() in VALID_RECOMMENDED_AUDIO_MODELS
    ][:4]
    if not img and not vid and not aud:
        for v in raw.values():
            if isinstance(v, list):
                for item in v:
                    s = str(item or "").strip()
                    if s in ALL_VALID_RECOMMENDED_MODELS:
                        if s in VALID_RECOMMENDED_IMAGE_MODELS and s not in img:
                            img.append(s)
                        elif s in VALID_RECOMMENDED_VIDEO_MODELS and s not in vid:
                            vid.append(s)
                        elif s in VALID_RECOMMENDED_AUDIO_MODELS and s not in aud:
                            aud.append(s)
    return {"image": img, "video": vid, "audio": aud}


async def get_user_admin_team_ids(db: AsyncSession, user_id: str | None) -> set[str]:
    """Return team IDs where `user_id` is Team owner or a TeamMember with role `owner`/`admin`."""
    uid = str(user_id or "").strip()
    if not uid:
        return set()
    owned_ids = set(
        (await db.scalars(select(Team.id).where(Team.owner_id == uid))).all()
    )
    admin_member_ids = set(
        (
            await db.scalars(
                select(TeamMember.team_id).where(
                    TeamMember.user_id == uid,
                    TeamMember.role.in_(("owner", "admin")),
                )
            )
        ).all()
    )
    return {str(tid) for tid in (owned_ids | admin_member_ids) if tid}


def can_read_style_card(
    row: UserStyleCard,
    user_id: str | None,
    *,
    accessible_team_ids: set[str],
) -> bool:
    uid = str(user_id or "").strip()
    if not uid:
        return False
    if row.space_type == "personal":
        return bool(row.user_id == uid)
    if row.space_type == "team":
        return bool(row.team_id and str(row.team_id) in accessible_team_ids)
    return False


def can_modify_style_card(
    row: UserStyleCard,
    user_id: str | None,
    *,
    accessible_team_ids: set[str],
    admin_team_ids: set[str],
) -> bool:
    """Personal cards: creator only. Team cards: active team member who is creator OR team owner/admin."""
    uid = str(user_id or "").strip()
    if not uid:
        return False
    if row.space_type == "personal":
        return bool(row.user_id == uid)
    if row.space_type == "team" and row.team_id:
        tid = str(row.team_id)
        if tid not in accessible_team_ids:
            return False
        return bool(row.user_id == uid or tid in admin_team_ids)
    return False


def build_clean_card_payload(
    *,
    kind: StyleKind,
    category: StyleCategory,
    raw_payload: dict[str, Any],
    fallback_title: str = "",
    fallback_summary: str = "",
) -> dict[str, Any]:
    """Normalize and sanitize `card_payload` dictionary for safe persistence & runtime rendering."""
    eff_cat: StyleCategory = "media_format" if kind == "format" else (
        "commercial_tvc" if category == "media_format" else category
    )
    anchor = sanitize_custom_style_text(
        raw_payload.get("bible_medium_anchor") or fallback_summary or fallback_title,
        MAX_BIBLE_MEDIUM_ANCHOR_CHARS,
        strip_ui_nouns=True,
    )
    if len(anchor) < 4:
        anchor = sanitize_custom_style_text(
            fallback_title,
            MAX_BIBLE_MEDIUM_ANCHOR_CHARS,
            strip_ui_nouns=True,
        )
    if len(anchor) < 4:
        anchor = "统一电影级写实色彩与自然光影质感"

    optical = sanitize_custom_style_text(
        raw_payload.get("optical_and_color"),
        280,
        strip_ui_nouns=True,
    )
    if len(optical) < 8:
        optical = "主辅色温层次分明，高光柔和过渡，暗部保留材质细节。"

    staging = sanitize_custom_style_text(
        raw_payload.get("camera_and_staging"),
        280,
        strip_ui_nouns=True,
    )
    if len(staging) < 8:
        staging = "主体构图主次清晰，景深虚化自然，单镜保持单一主导运镜。"

    pacing = sanitize_custom_style_text(
        raw_payload.get("pacing_and_sound"),
        240,
        strip_ui_nouns=True,
    )

    safe_zones = sanitize_custom_style_text(
        raw_payload.get("safe_zones_and_specs"),
        260,
        strip_ui_nouns=True,
    )
    if kind == "format" and len(safe_zones) < 10:
        safe_zones = "核心主体置于画面黄金视觉区，边缘预留充足干净柔焦负空间供排版或裁切延展。"

    formula = sanitize_custom_style_text(
        raw_payload.get("shot_prompt_formula"),
        280,
        strip_ui_nouns=True,
    )
    if len(formula) < 10:
        formula = f"{anchor}，{optical[:80]}，{staging[:80]}"[:280]

    guardrails = sanitize_custom_style_text(
        raw_payload.get("positive_guardrails"),
        220,
        strip_ui_nouns=True,
    )
    if len(guardrails) < 6:
        guardrails = "保持真实物理光影衰减与细腻材质纹理，画面四周纯净无杂乱文字。"

    checklist = sanitize_custom_style_list(
        raw_payload.get("inspect_checklist"),
        max_items=4,
        item_max_len=88,
    )
    if len(checklist) < 2:
        checklist = [
            "核查画面主色调、明暗光比与目标风格基调一致",
            "核查构图主体突出、边缘净空与材质细节自然无崩坏",
        ]

    raw_ratio = str(raw_payload.get("default_ratio") or "").strip().replace("：", ":") or None
    if raw_ratio in ("2.39:1", "2.35:1"):
        raw_ratio = "21:9"
    if raw_ratio is not None and raw_ratio not in ALLOWED_PRODUCTION_BIBLE_RATIOS:
        raw_ratio = None

    rec_models = sanitize_recommended_models_dict(raw_payload.get("recommended_models"))

    return {
        "kind": kind,
        "category": eff_cat,
        "default_ratio": raw_ratio,
        "bible_medium_anchor": anchor,
        "optical_and_color": optical,
        "camera_and_staging": staging,
        "pacing_and_sound": pacing,
        "safe_zones_and_specs": safe_zones,
        "shot_prompt_formula": formula,
        "positive_guardrails": guardrails,
        "recommended_models": rec_models,
        "inspect_checklist": checklist,
    }


def user_style_row_to_archetype(row: UserStyleCard) -> StyleArchetypeCard | None:
    """Convert an ORM `UserStyleCard` row into a validated `StyleArchetypeCard`."""
    try:
        kind: StyleKind = "format" if row.kind == "format" else "style"
        norm_cat = normalize_style_category(row.category) or (
            "media_format" if kind == "format" else "commercial_tvc"
        )
        raw_payload = dict(row.card_payload or {})
        title_clean = sanitize_custom_style_text(row.title, 120)
        if len(title_clean) < 2:
            title_clean = "自定义风格规范"
        summary_clean = sanitize_custom_style_text(row.summary_l0, 136)
        if len(summary_clean) < 8:
            anchor_hint = sanitize_custom_style_text(
                raw_payload.get("bible_medium_anchor"),
                MAX_BIBLE_MEDIUM_ANCHOR_CHARS,
                strip_ui_nouns=True,
            )
            if len(anchor_hint) >= 8:
                summary_clean = anchor_hint[:136]
            else:
                summary_clean = (
                    f"{title_clean} · {anchor_hint or '统一电影级写实色彩与自然光影质感'}"[:136]
                )

        clean_payload = build_clean_card_payload(
            kind=kind,
            category=norm_cat,
            raw_payload=raw_payload,
            fallback_title=title_clean,
            fallback_summary=summary_clean,
        )
        if len(summary_clean) < 8:
            summary_clean = f"{title_clean} · {clean_payload['bible_medium_anchor']}"[:136]

        return StyleArchetypeCard(
            style_id=row.id,
            kind=clean_payload["kind"],
            category=clean_payload["category"],
            title=title_clean,
            aliases=sanitize_custom_style_list(row.aliases, max_items=12, item_max_len=48),
            tags=sanitize_custom_style_list(row.tags, max_items=16, item_max_len=32),
            summary_l0=summary_clean,
            default_ratio=clean_payload.get("default_ratio"),
            bible_medium_anchor=clean_payload["bible_medium_anchor"],
            optical_and_color=clean_payload["optical_and_color"],
            camera_and_staging=clean_payload["camera_and_staging"],
            pacing_and_sound=clean_payload["pacing_and_sound"],
            safe_zones_and_specs=clean_payload["safe_zones_and_specs"],
            shot_prompt_formula=clean_payload["shot_prompt_formula"],
            positive_guardrails=clean_payload["positive_guardrails"],
            recommended_models=RecommendedModelsSpec.model_validate(
                clean_payload["recommended_models"]
            ),
            inspect_checklist=clean_payload["inspect_checklist"],
            space_type="team" if row.space_type == "team" else "personal",
            owner_user_id=row.user_id,
            team_id=row.team_id,
            forked_from_style_id=row.forked_from_style_id,
        )
    except Exception:
        return None


async def load_accessible_user_style_cards(
    db: AsyncSession | None,
    requester_user_id: str | None,
    *,
    limit: int = 200,
    only_team_id: str | None = None,
    kind: StyleKind | None = None,
    category: StyleCategory | None = None,
) -> list[StyleArchetypeCard]:
    """Load personal + accessible team custom style cards for `requester_user_id`."""
    uid = str(requester_user_id or "").strip()
    if db is None or not uid:
        return []
    accessible_tids = await get_user_team_ids(db, uid)
    clean_only_tid = str(only_team_id or "").strip()
    if clean_only_tid:
        accessible_tids = accessible_tids & {clean_only_tid}
    clauses = [
        and_(UserStyleCard.user_id == uid, UserStyleCard.space_type == "personal")
    ]
    if accessible_tids:
        clauses.append(
            and_(
                UserStyleCard.space_type == "team",
                UserStyleCard.team_id.in_(accessible_tids),
            )
        )
    where_conds: list[Any] = [or_(*clauses)]
    if kind in ("style", "format"):
        where_conds.append(UserStyleCard.kind == kind)
    norm_cat = normalize_style_category(category) if category else None
    if norm_cat:
        where_conds.append(UserStyleCard.category == norm_cat)
    rows = (
        await db.scalars(
            select(UserStyleCard)
            .where(*where_conds)
            .order_by(UserStyleCard.updated_at.desc())
            .limit(max(1, min(limit, 400)))
            .execution_options(populate_existing=True)
        )
    ).all()
    cards: list[StyleArchetypeCard] = []
    for r in rows:
        card = user_style_row_to_archetype(r)
        if card is None:
            continue
        if kind in ("style", "format") and card.kind != kind:
            continue
        if norm_cat and card.category != norm_cat:
            continue
        cards.append(card)
    return cards


async def resolve_style_card_by_id(
    db: AsyncSession | None,
    style_id: str | None,
    *,
    requester_user_id: str | None = None,
    only_team_id: str | None = None,
    accessible_team_ids: set[str] | None = None,
) -> StyleArchetypeCard | None:
    """Resolve an official or authorized private/team `StyleArchetypeCard` by `style_id`."""
    sid = str(style_id or "").strip()
    if not sid:
        return None
    builtin = get_builtin_style_card(sid)
    if builtin is not None:
        return builtin
    uid = str(requester_user_id or "").strip()
    if db is None or not uid or not sid.startswith("stl_"):
        return None
    row = await db.get(UserStyleCard, sid)
    if row is None:
        return None
    accessible_tids = (
        set(accessible_team_ids)
        if accessible_team_ids is not None
        else await get_user_team_ids(db, uid)
    )
    clean_only_tid = str(only_team_id or "").strip()
    if clean_only_tid:
        accessible_tids = accessible_tids & {clean_only_tid}
    if not can_read_style_card(row, uid, accessible_team_ids=accessible_tids):
        return None
    return user_style_row_to_archetype(row)
