"""Project & Canvas Character Asset Cards (`角色资产卡`) sanitization, merging, matching & blackboard rendering."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypedDict
from urllib.parse import unquote

from sqlalchemy import or_, select

from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasNode

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

MAX_CHARACTER_CARDS = 30
MAX_CARD_REF_IMAGES = 6
MAX_CARD_SOURCE_NODES = 8
MAX_CARD_ALIASES = 12
ALLOWED_PRODUCTION_BIBLE_RATIOS = frozenset(
    {"16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "2:3", "3:2", "4:5"}
)

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_SNAKE_CASE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_ARK_ASSET_ID_RE = re.compile(r"^asset://[^\s\"'<>]{2,240}$")
_RAW_ARK_ASSET_TOKEN_RE = re.compile(r"asset://[^\s\"'<>，。,；;）)]+|asset-[0-9]{4,}[^\s\"'<>，。,；;）)]*")
_VIDEO_FILE_EXTENSIONS = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v")


def _is_video_url_or_same_as_video(cand: str, video_url: str) -> bool:
    """Return True if `cand` points to a video file/data-URI or matches the raw video `url`."""
    c = (cand or "").strip()
    if not c:
        return False
    v = (video_url or "").strip()
    if v and c == v:
        return True
    c_low = c.lower()
    if c_low.startswith("data:video/"):
        return True
    path_only = c_low.split("#", 1)[0].split("?", 1)[0]
    return path_only.endswith(_VIDEO_FILE_EXTENSIONS)


class CharacterCardItem(TypedDict, total=False):
    id: str
    name: str
    aliases: list[str]
    role_tag: str
    description: str
    reference_image_urls: list[str]
    source_node_ids: list[str]
    avatar_url: str | None
    voice_id: str | None
    voice_clone_id: str | None
    voice_model_spec: str | None
    voice_reference_audio_url: str | None
    ark_asset_id: str | None
    negative_prompt: str
    created_at: str
    updated_at: str


def normalize_ark_asset_id(raw: Any) -> str | None:
    """Normalize Volcengine Ark Asset ID (`asset://asset-...`); auto-prefix bare `asset-...`."""
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    if cleaned.startswith("asset-"):
        cleaned = f"asset://{cleaned}"
    if not cleaned.startswith("asset://"):
        return None
    if not _ARK_ASSET_ID_RE.match(cleaned):
        return None
    return cleaned[:256]
_GENERIC_TWO_CHAR_CJK_WORDS = frozenset(
    {
        "主角",
        "人物",
        "角色",
        "女孩",
        "男孩",
        "男生",
        "女生",
        "女人",
        "男人",
        "老人",
        "孩子",
        "少年",
        "少女",
        "背景",
        "镜头",
        "画面",
        "视频",
        "图片",
        "音频",
        "音乐",
        "风格",
        "文字",
        "标题",
        "场景",
        "特写",
        "全景",
        "中景",
        "近景",
        "远景",
        "配音",
        "旁白",
        "字幕",
    }
)
_BIBLE_SKIP_EXTRA_KEYS = frozenset(
    {
        "default_ratio",
        "aspect_ratio",
        "ratio",
        "visual_style",
        "art_style",
        "style",
        "negative_constraints",
        "negative_prompt",
        "forbidden",
        "taboos",
        "audio_pacing",
        "sound",
        "music_style",
        "style_id",
        "format_id",
        "preset_style_id",
        "preset_format_id",
        "preset_managed_keys",
        "overwrite_preset",
        "op",
        "type",
        "scope",
        "updated_at",
        "created_at",
        "updated_by",
        "version",
        "id",
    }
)
MAX_BIBLE_EXTRA_FIELDS = 24

VOICE_PRESET_MAP: dict[str, str] = {
    "zh_female_warm": "zh_female_vv_uranus_bigtts",
    "zh_male_narration": "zh_male_m191_uranus_bigtts",
    "zh_youth_energetic": "zh_male_taocheng_uranus_bigtts",
    "zh_female_sweet": "zh_female_tianmeitaozi_uranus_bigtts",
}


def resolve_voice_preset(raw_voice: Any) -> str | None:
    """Resolve UI-friendly voice preset aliases (`zh_female_warm`, etc.), strip `'auto'`,
    and pass through raw `speaker://...`, `file://...`, or explicit `*_bigtts` IDs verbatim."""
    if raw_voice is None:
        return None
    cleaned = str(raw_voice).strip()
    if not cleaned or cleaned.lower() == "auto":
        return None
    return VOICE_PRESET_MAP.get(cleaned, cleaned)


def sanitize_character_cards(
    raw_items: Any,
    *,
    max_items: int = MAX_CHARACTER_CARDS,
    existing_cards: Any = None,
) -> list[dict[str, Any]]:
    """Sanitize & deduplicate `CharacterCardItem` list (case-insensitive by `name`, keeping latest).

    When `existing_cards` is provided, IDless incoming items reuse the matching existing card's `id`
    (by normalized lowercase `name`) as long as that `id` is not explicitly claimed by another item
    in `raw_items`. All internal runtime keys prefixed with `_` (such as `_scope`) are stripped so
    they never persist to database JSON or `WorkflowTemplate.graph_data`.
    """
    if not isinstance(raw_items, list):
        return []

    existing_id_by_name: dict[str, str] = {}
    if isinstance(existing_cards, list):
        for ec in existing_cards:
            if not isinstance(ec, dict):
                continue
            ec_id = re.sub(r"[<>\r\n]+", "", str(ec.get("id") or "")).strip()[:64]
            ec_name = (
                re.sub(r"\s+", " ", str(ec.get("name") or "").strip())
                .lstrip("@")
                .strip()[:48]
                .lower()
            )
            if ec_name and ec_id:
                existing_id_by_name[ec_name] = ec_id

    claimed_explicit_ids: set[str] = set()
    for ri in raw_items:
        if not isinstance(ri, dict):
            continue
        ri_id = re.sub(r"[<>\r\n]+", "", str(ri.get("id") or "")).strip()[:64]
        if ri_id:
            claimed_explicit_ids.add(ri_id)

    now_iso = datetime.now(UTC).isoformat()
    by_lower_name: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []

    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        item = {k: v for k, v in raw_item.items() if not str(k).startswith("_")}
        raw_name = re.sub(r"\s+", " ", str(item.get("name") or "").strip()).lstrip("@").strip()
        name = raw_name[:48]
        if not name:
            continue

        name_key = name.lower()
        prev = by_lower_name.get(name_key)

        raw_id = re.sub(r"[<>\r\n]+", "", str(item.get("id") or "")).strip()[:64]
        if raw_id:
            card_id = raw_id
            claimed_explicit_ids.add(card_id)
        elif prev:
            card_id = str(prev["id"])
        else:
            existing_cid = existing_id_by_name.get(name_key, "")
            if existing_cid and existing_cid not in claimed_explicit_ids:
                card_id = existing_cid
                claimed_explicit_ids.add(card_id)
            else:
                card_id = generate_id("chr")
                while card_id in claimed_explicit_ids:
                    card_id = generate_id("chr")
                claimed_explicit_ids.add(card_id)

        role_tag = re.sub(r"\s+", " ", str(item.get("role_tag") or "").strip())[:32]
        description = str(item.get("description") or "").strip()[:800]

        aliases_list: list[str] = []
        raw_aliases_src = (
            item.get("aliases")
            if "aliases" in item
            else (prev.get("aliases") if prev and isinstance(prev.get("aliases"), list) else None)
        )
        if isinstance(raw_aliases_src, (list, tuple)):
            seen_aliases: set[str] = {name_key}
            for raw_al in raw_aliases_src:
                clean_al = (
                    re.sub(r"\s+", " ", str(raw_al or "").strip()).lstrip("@").strip()[:48]
                )
                al_low = clean_al.lower()
                if clean_al and al_low not in seen_aliases:
                    seen_aliases.add(al_low)
                    aliases_list.append(clean_al)
                    if len(aliases_list) >= MAX_CARD_ALIASES:
                        break
        elif isinstance(raw_aliases_src, str) and raw_aliases_src.strip():
            seen_aliases = {name_key}
            for raw_al in re.split(r"[,，、;/|]+", raw_aliases_src):
                clean_al = (
                    re.sub(r"\s+", " ", str(raw_al or "").strip()).lstrip("@").strip()[:48]
                )
                al_low = clean_al.lower()
                if clean_al and al_low not in seen_aliases:
                    seen_aliases.add(al_low)
                    aliases_list.append(clean_al)
                    if len(aliases_list) >= MAX_CARD_ALIASES:
                        break

        ref_urls: list[str] = []
        raw_refs = item.get("reference_image_urls")
        if isinstance(raw_refs, list):
            seen_urls: set[str] = set()
            for rurl in raw_refs:
                u = str(rurl or "").strip()[:2048]
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    ref_urls.append(u)
                    if len(ref_urls) >= MAX_CARD_REF_IMAGES:
                        break

        src_node_ids: list[str] = []
        if "source_node_ids" in item:
            raw_sids = item.get("source_node_ids")
            if isinstance(raw_sids, list):
                seen_sids: set[str] = set()
                for raw_sid in raw_sids:
                    sid = str(raw_sid or "").strip()[:64]
                    if sid and sid not in seen_sids:
                        seen_sids.add(sid)
                        src_node_ids.append(sid)
                        if len(src_node_ids) >= MAX_CARD_SOURCE_NODES:
                            break
        elif prev and isinstance(prev.get("source_node_ids"), list):
            src_node_ids = [
                str(s).strip()[:64]
                for s in prev["source_node_ids"]
                if str(s or "").strip()
            ][:MAX_CARD_SOURCE_NODES]

        raw_avatar = str(item.get("avatar_url") or "").strip()[:2048] if item.get("avatar_url") else ""
        avatar_url: str | None = raw_avatar or (ref_urls[0] if ref_urls else None)

        raw_voice = str(item.get("voice_id") or "").strip()[:128] if item.get("voice_id") else ""
        voice_id: str | None = raw_voice or None

        prev_vcl = str(prev.get("voice_clone_id") or "").strip()[:64] if prev else ""
        prev_vid = str(prev.get("voice_id") or "").strip()[:128] if prev else ""
        explicit_new_preset_without_clone = bool(
            voice_id
            and "voice_clone_id" not in item
            and voice_id != prev_vcl
            and (voice_id != prev_vid or prev_vcl)
        )

        if "voice_clone_id" in item:
            raw_vcl = str(item.get("voice_clone_id") or "").strip()[:64] if item.get("voice_clone_id") else ""
            voice_clone_id: str | None = raw_vcl or None
        elif explicit_new_preset_without_clone:
            voice_clone_id = None
        elif prev_vcl:
            voice_clone_id = prev_vcl
        else:
            voice_clone_id = None

        if "voice_model_spec" in item:
            raw_vms = str(item.get("voice_model_spec") or "").strip()[:128] if item.get("voice_model_spec") else ""
            voice_model_spec: str | None = raw_vms or None
        elif explicit_new_preset_without_clone:
            voice_model_spec = None
        elif prev and prev.get("voice_model_spec"):
            voice_model_spec = str(prev.get("voice_model_spec") or "").strip()[:128] or None
        else:
            voice_model_spec = None

        if "voice_reference_audio_url" in item:
            raw_vref = (
                str(item.get("voice_reference_audio_url") or "").strip()[:2048]
                if item.get("voice_reference_audio_url")
                else ""
            )
            voice_reference_audio_url: str | None = raw_vref or None
        elif prev and prev.get("voice_reference_audio_url"):
            voice_reference_audio_url = (
                str(prev.get("voice_reference_audio_url") or "").strip()[:2048] or None
            )
        else:
            voice_reference_audio_url = None

        if "ark_asset_id" in item:
            ark_asset_id = normalize_ark_asset_id(item.get("ark_asset_id"))
        elif prev and prev.get("ark_asset_id"):
            ark_asset_id = normalize_ark_asset_id(prev.get("ark_asset_id"))
        else:
            ark_asset_id = None

        negative_prompt = str(item.get("negative_prompt") or "").strip()[:300]
        created_at = (
            str(item.get("created_at") or "").strip()[:64]
            or (str(prev["created_at"]) if prev else "")
            or now_iso
        )
        updated_at = str(item.get("updated_at") or "").strip()[:64] or now_iso

        entry: dict[str, Any] = {
            "id": card_id,
            "name": name,
            "aliases": aliases_list,
            "role_tag": role_tag,
            "description": description,
            "reference_image_urls": ref_urls,
            "source_node_ids": src_node_ids,
            "avatar_url": avatar_url,
            "voice_id": voice_id,
            "voice_clone_id": voice_clone_id,
            "voice_model_spec": voice_model_spec,
            "voice_reference_audio_url": voice_reference_audio_url,
            "ark_asset_id": ark_asset_id,
            "negative_prompt": negative_prompt,
            "created_at": created_at,
            "updated_at": updated_at,
        }
        if name_key in by_lower_name:
            ordered_keys = [k for k in ordered_keys if k != name_key]
        by_lower_name[name_key] = entry
        ordered_keys.append(name_key)

    seen_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for k in ordered_keys:
        entry = dict(by_lower_name[k])
        cid = str(entry["id"])
        while cid in seen_ids:
            cid = generate_id("chr")
        seen_ids.add(cid)
        entry["id"] = cid
        out.append(entry)

    if len(out) > max_items:
        out = out[-max_items:]
    return out


def merge_character_cards(
    folder_cards: list[dict[str, Any]] | None,
    canvas_cards: list[dict[str, Any]] | None,
    *,
    include_scope: bool = False,
) -> list[dict[str, Any]]:
    """Merge project (`folder`) and `canvas` character cards; canvas cards override folder cards by lowercase `name`.

    When `include_scope=False` (default), strips any `_*` runtime keys so `_scope` never leaks
    into DB JSON or `WorkflowTemplate.graph_data`. When `include_scope=True`, stamps
    `_scope = "project"` on folder cards and `_scope = "canvas"` on canvas cards.
    """
    merged_by_name: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []

    for scope_label, src in (("project", folder_cards or []), ("canvas", canvas_cards or [])):
        if not isinstance(src, list):
            continue
        for raw in src:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip().lstrip("@").strip()
            if not name:
                continue
            key = name.lower()
            if key not in merged_by_name:
                ordered_keys.append(key)
            cleaned = {k: v for k, v in raw.items() if not str(k).startswith("_")}
            if include_scope:
                cleaned["_scope"] = scope_label
            merged_by_name[key] = cleaned

    return [merged_by_name[k] for k in ordered_keys]


async def resolve_character_card_live_urls(
    db: AsyncSession,
    canvas_id: str,
    card: dict[str, Any] | None,
) -> list[str]:
    """Resolve live `output.url` from completed `source_node_ids` FIRST, then static `reference_image_urls`."""
    if not isinstance(card, dict):
        return []
    urls: list[str] = []
    seen: set[str] = set()

    src_nids = [
        str(nid).strip()[:64]
        for nid in list(card.get("source_node_ids") or [])
        if str(nid or "").strip()
    ][:MAX_CARD_SOURCE_NODES]
    if src_nids and canvas_id:
        rows = list(
            (
                await db.scalars(
                    select(CanvasNode)
                    .where(CanvasNode.canvas_id == canvas_id, CanvasNode.id.in_(src_nids))
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        by_id = {n.id: n for n in rows}
        missing_nids = [sid for sid in src_nids if sid not in by_id]
        if missing_nids:
            cur_canvas = await db.get(Canvas, canvas_id)
            if cur_canvas is not None:
                scope_clauses = []
                if cur_canvas.folder_id:
                    scope_clauses.append(Canvas.folder_id == cur_canvas.folder_id)
                if cur_canvas.space_type != "team" and cur_canvas.user_id:
                    scope_clauses.append(
                        (Canvas.user_id == cur_canvas.user_id) & (Canvas.space_type != "team")
                    )
                if scope_clauses:
                    sibling_rows = list(
                        (
                            await db.scalars(
                                select(CanvasNode)
                                .join(Canvas, CanvasNode.canvas_id == Canvas.id)
                                .where(
                                    CanvasNode.id.in_(missing_nids),
                                    or_(*scope_clauses),
                                )
                                .execution_options(populate_existing=True)
                            )
                        ).all()
                    )
                    for nd in sibling_rows:
                        by_id.setdefault(nd.id, nd)
        for sid in src_nids:
            nd = by_id.get(sid)
            if nd is None:
                continue
            out = dict(nd.output or {})
            live_u = ""
            if nd.node_type == "image":
                live_u = str(out.get("url") or "").strip()
            elif nd.node_type == "video":
                raw_vid_u = str(out.get("url") or "").strip()
                cand_lf = str(out.get("last_frame_url") or "").strip()
                cand_thumb = str(out.get("thumbnail_url") or "").strip()
                if (
                    cand_lf
                    and "x-tos-process=" not in cand_lf.lower()
                    and "x-oss-process=" not in cand_lf.lower()
                    and not _is_video_url_or_same_as_video(cand_lf, raw_vid_u)
                ):
                    live_u = cand_lf
                elif (
                    cand_thumb
                    and "x-tos-process=" not in cand_thumb.lower()
                    and "x-oss-process=" not in cand_thumb.lower()
                    and not _is_video_url_or_same_as_video(cand_thumb, raw_vid_u)
                ):
                    live_u = cand_thumb
            if live_u:
                clean_live = live_u[:2048]
                if clean_live not in seen:
                    seen.add(clean_live)
                    urls.append(clean_live)
                    if len(urls) >= MAX_CARD_REF_IMAGES:
                        return urls

    for raw_u in list(card.get("reference_image_urls") or []):
        u = str(raw_u or "").strip()[:2048]
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
            if len(urls) >= MAX_CARD_REF_IMAGES:
                break
    return urls


def _stringify_bible_value(raw_val: Any, max_len: int) -> str:
    if raw_val is None or raw_val == "" or raw_val == [] or raw_val == {}:
        return ""
    if isinstance(raw_val, (list, tuple)):
        joined = "、".join(str(x).strip() for x in raw_val if str(x or "").strip())
        return joined.strip()[:max_len]
    if isinstance(raw_val, dict):
        joined = "；".join(
            f"{sk}:{sv}" for sk, sv in raw_val.items() if sv not in (None, "", [], {})
        )
        return joined.strip()[:max_len]
    return str(raw_val).strip()[:max_len]


PRODUCTION_BIBLE_SYNONYM_MAP: dict[str, str] = {
    "aspect_ratio": "default_ratio",
    "ratio": "default_ratio",
    "art_style": "visual_style",
    "style": "visual_style",
    "negative_prompt": "negative_constraints",
    "forbidden": "negative_constraints",
    "taboos": "negative_constraints",
    "sound": "audio_pacing",
    "music_style": "audio_pacing",
}


def normalize_production_bible_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize LLM synonym keys (`style`, `negative_prompt`, `ratio`, `music_style`, etc.) to canonical keys.

    Preserves insertion order so later synonym updates (e.g. `style=...` merged on top of an existing
    `visual_style=...`) cleanly overwrite earlier canonical keys instead of being shadowed.
    """
    normalized: dict[str, Any] = {}
    for raw_k, raw_v in raw.items():
        k_str = str(raw_k or "").strip()
        if not k_str:
            continue
        canon = PRODUCTION_BIBLE_SYNONYM_MAP.get(k_str.lower(), k_str)
        if canon == "default_ratio":
            cand_ratio = str(raw_v or "").strip().replace("：", ":")
            if cand_ratio not in ALLOWED_PRODUCTION_BIBLE_RATIOS and canon in normalized:
                continue
        if (
            raw_v in (None, "", [], {})
            and canon in normalized
            and normalized[canon] not in (None, "", [], {})
        ):
            continue
        normalized[canon] = raw_v
    return normalized


def sanitize_production_bible(raw: Any) -> dict[str, Any] | None:
    """Validate & truncate `ProductionBible`, mapping LLM synonyms and preserving extra director fields."""
    if not isinstance(raw, dict):
        return None
    norm_raw = normalize_production_bible_keys(raw)
    raw_ratio = str(norm_raw.get("default_ratio") or "").strip().replace("：", ":")
    default_ratio: str | None = (
        raw_ratio if raw_ratio in ALLOWED_PRODUCTION_BIBLE_RATIOS else None
    )

    visual_style = _stringify_bible_value(norm_raw.get("visual_style"), 600)
    negative_constraints = _stringify_bible_value(norm_raw.get("negative_constraints"), 600)
    audio_pacing = _stringify_bible_value(norm_raw.get("audio_pacing"), 400)

    extra_fields: dict[str, str] = {}
    for raw_k, raw_v in norm_raw.items():
        k_norm = str(raw_k or "").strip().lower()
        if not k_norm or k_norm in _BIBLE_SKIP_EXTRA_KEYS:
            continue
        if not _SNAKE_CASE_KEY_RE.match(k_norm):
            continue
        val_str = _stringify_bible_value(raw_v, 400)
        if val_str:
            extra_fields[k_norm] = val_str
            if len(extra_fields) >= MAX_BIBLE_EXTRA_FIELDS:
                break

    if not any((default_ratio, visual_style, negative_constraints, audio_pacing)) and not extra_fields:
        return None
    updated_at = str(norm_raw.get("updated_at") or "").strip()[:64] or datetime.now(UTC).isoformat()
    preset_meta: dict[str, Any] = {}
    p_sid = str(norm_raw.get("preset_style_id") or "").strip()[:64]
    p_fid = str(norm_raw.get("preset_format_id") or "").strip()[:64]
    raw_managed = norm_raw.get("preset_managed_keys")
    if p_sid:
        preset_meta["preset_style_id"] = p_sid
    if p_fid:
        preset_meta["preset_format_id"] = p_fid
    if isinstance(raw_managed, (list, tuple)):
        clean_mk = [
            str(mk).strip()
            for mk in raw_managed
            if str(mk or "").strip() and _SNAKE_CASE_KEY_RE.match(str(mk).strip())
        ][:16]
        if clean_mk:
            preset_meta["preset_managed_keys"] = clean_mk
    return {
        "default_ratio": default_ratio,
        "visual_style": visual_style,
        "negative_constraints": negative_constraints,
        "audio_pacing": audio_pacing,
        **extra_fields,
        **preset_meta,
        "updated_at": updated_at,
    }


def merge_production_bible(
    folder_bible: Any,
    canvas_bible: Any,
) -> dict[str, Any] | None:
    """Merge project (`folder`) and `canvas` ProductionBibles; non-empty canvas fields override folder fields."""
    f_pb = sanitize_production_bible(folder_bible)
    c_pb = sanitize_production_bible(canvas_bible)
    if f_pb is None and c_pb is None:
        return None
    if f_pb is None:
        return dict(c_pb or {})
    if c_pb is None:
        return dict(f_pb)

    c_managed = {
        str(k).strip()
        for k in (c_pb.get("preset_managed_keys") or [])
        if str(k or "").strip()
    }
    c_has_fallback_ratio = ("fallback_default_ratio" in c_managed) or (
        not c_pb.get("preset_style_id")
        and not c_pb.get("preset_format_id")
        and c_managed == {"default_ratio"}
        and c_pb.get("default_ratio") == "16:9"
    )
    c_real_managed = c_managed - (
        {"default_ratio", "fallback_default_ratio"} if c_has_fallback_ratio else set()
    )
    c_has_preset = bool(
        c_pb.get("preset_style_id") or c_pb.get("preset_format_id") or c_real_managed
    )
    f_managed = {
        str(k).strip()
        for k in (f_pb.get("preset_managed_keys") or [])
        if str(k or "").strip()
    }

    if c_has_preset:
        merged: dict[str, Any] = {
            k: v
            for k, v in f_pb.items()
            if k not in f_managed
            and k not in ("preset_style_id", "preset_format_id", "preset_managed_keys")
        }
        for k, v in c_pb.items():
            if k in ("updated_at", "preset_managed_keys"):
                continue
            if v not in (None, "", [], {}):
                merged[k] = v
        eff_c_managed = set(c_managed)
        if c_has_fallback_ratio and f_pb.get("default_ratio"):
            merged["default_ratio"] = f_pb["default_ratio"]
            if "fallback_default_ratio" in f_managed:
                eff_c_managed.add("fallback_default_ratio")
            else:
                eff_c_managed.discard("fallback_default_ratio")
            if "default_ratio" in f_managed:
                eff_c_managed.add("default_ratio")
            else:
                eff_c_managed.discard("default_ratio")
        if eff_c_managed:
            merged["preset_managed_keys"] = sorted(eff_c_managed)
        else:
            merged.pop("preset_managed_keys", None)
    else:
        merged = dict(f_pb)
        rem_managed = set(f_managed)
        for k, v in c_pb.items():
            if k in ("updated_at", "preset_managed_keys"):
                continue
            if k == "default_ratio" and c_has_fallback_ratio and f_pb.get("default_ratio"):
                continue
            if v not in (None, "", [], {}):
                merged[k] = v
                rem_managed.discard(k)
                if k == "default_ratio":
                    rem_managed.discard("fallback_default_ratio")
        if c_has_fallback_ratio and not f_pb.get("default_ratio") and c_pb.get("default_ratio"):
            rem_managed.update(("default_ratio", "fallback_default_ratio"))
        elif c_has_fallback_ratio and "fallback_default_ratio" not in f_managed:
            rem_managed.discard("fallback_default_ratio")
        if rem_managed:
            merged["preset_managed_keys"] = sorted(rem_managed)
        else:
            merged.pop("preset_managed_keys", None)

    f_ts = str(f_pb.get("updated_at") or "")
    c_ts = str(c_pb.get("updated_at") or "")
    merged["updated_at"] = max(f_ts, c_ts) if (f_ts and c_ts) else (c_ts or f_ts)
    return sanitize_production_bible(merged)


def _param_flag_true(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def classify_image_studio_char_card_policy(
    prompt: str | None,
    params: Mapping[str, Any] | None,
    ephemeral_inpaint: Mapping[str, Any] | None = None,
) -> tuple[bool, bool]:
    """Return `(skip_char_cards, require_at_prefix)` for an image generation / studio task.

    - `skip_char_cards=True`: Pure studio transforms (`layer_decomposition`, `transparent_bg`,
      `cutout`, `erase`, `relight`, `multi_angle`, `upscale`, `outpaint`) MUST NOT match or
      inject any character card sheets, even when prompt/title mentions a character name.
    - `require_at_prefix=True`: Masked/annotated local edits (`inpaint`, `annotate`, `mask_url`,
      `mask_bbox_pct`, `annotated_ref_url`, `point_tags`, `<point>`/`<bbox>`) match ONLY explicit
      `@角色名` / `@别名` mentions in `prompt`, ignoring bare names and stale inherited `explicit_ids`.
    """
    p = params if isinstance(params, Mapping) else {}
    ep_raw = ephemeral_inpaint
    if not isinstance(ep_raw, Mapping):
        cand_ep = p.get("_ephemeral_inpaint")
        ep_raw = cand_ep if isinstance(cand_ep, Mapping) else {}
    clean_p = prompt or ""
    studio_mode = (
        str(
            p.get("studio_mode")
            or p.get("image_process_mode")
            or p.get("studio_action")
            or p.get("action")
            or p.get("mode")
            or ""
        )
        .strip()
        .lower()
    )
    skip_char_cards = bool(
        _param_flag_true(p.get("layer_decomposition"))
        or _param_flag_true(p.get("transparent_bg"))
        or _param_flag_true(p.get("cutout"))
        or str(p.get("background") or "").strip().lower() == "transparent"
        or ("抠图" in clean_p and "不要抠图" not in clean_p and "勿抠图" not in clean_p)
        or studio_mode in ("cutout", "erase", "relight", "multi_angle", "upscale", "outpaint")
    )
    if skip_char_cards:
        return True, False
    require_at_prefix = bool(
        studio_mode in ("inpaint", "annotate")
        or str(p.get("mask_url") or ep_raw.get("mask_url") or "").strip()
        or isinstance(p.get("mask_bbox_pct") or ep_raw.get("mask_bbox_pct"), Mapping)
        or str(p.get("annotated_ref_url") or "").strip()
        or ep_raw.get("point_tags")
        or re.search(r"<\s*(?:point|bbox)\b", clean_p, re.IGNORECASE)
    )
    return False, require_at_prefix


def match_character_cards_in_prompt(
    prompt: str,
    cards: Sequence[dict[str, Any]] | None,
    explicit_ids: Sequence[str] | None = None,
    *,
    explicit_card_ids: Sequence[str] | None = None,
    order_by_appearance: bool = True,
    require_at_prefix: bool = False,
) -> list[dict[str, Any]]:
    """Match cards longest-first with a claimed span mask so `@林晚父亲` never false-triggers `@林晚`.

    When `order_by_appearance=True`, matched cards appearing in `prompt` are sorted by earliest
    character index (tie-break by original card order), aligning with Seedance's anti-face-swap
    first-appearance ordering rule.
    When `require_at_prefix=True`, only explicit `@角色名` / `@别名` mentions (plus `explicit_ids`)
    are matched, ignoring bare names and bracketed names (`「角色名」` / `[角色名]` / `【角色名】`).
    """
    if not cards:
        return []
    combined_explicit = [*(explicit_ids or []), *(explicit_card_ids or [])]
    explicit_order: dict[str, int] = {}
    for raw_cid in combined_explicit:
        cid_s = str(raw_cid or "").strip()
        if cid_s and cid_s not in explicit_order:
            explicit_order[cid_s] = len(explicit_order)
    text_low = (prompt or "").lower()

    indexed_cards: list[tuple[int, dict[str, Any], str, str, str, list[str]]] = []
    # Collect `(term, term_low, orig_idx, dedup_key)` across all cards so longer names/aliases claim spans first!
    term_candidates: list[tuple[str, str, int, str]] = []
    card_meta_by_key: dict[str, tuple[int, dict[str, Any], str]] = {}

    for orig_idx, card in enumerate(cards):
        if not isinstance(card, dict):
            continue
        cid = str(card.get("id") or "").strip()
        clean_name = str(card.get("name") or "").strip().lstrip("@").strip()
        if not clean_name:
            continue
        name_low = clean_name.lower()
        dedup_key = cid or name_low
        if dedup_key in card_meta_by_key:
            continue
        raw_aliases = card.get("aliases")
        aliases: list[str] = []
        if isinstance(raw_aliases, (list, tuple)):
            for ra in raw_aliases:
                ca = str(ra or "").strip().lstrip("@").strip()
                if ca and ca.lower() != name_low and ca.lower() not in {a.lower() for a in aliases}:
                    aliases.append(ca)
        indexed_cards.append((orig_idx, card, cid, clean_name, name_low, aliases))
        card_meta_by_key[dedup_key] = (orig_idx, card, cid)
        for term in (clean_name, *aliases):
            term_candidates.append((term, term.lower(), orig_idx, dedup_key))

    # Sort descending by `len(term)` so longer names/aliases claim overlapping spans first!
    term_candidates.sort(key=lambda item: (-len(item[0]), item[2]))

    claimed = [False] * len(text_low)
    earliest_pos_by_key: dict[str, int] = {}

    if text_low:
        for term, term_low, _orig_idx, dedup_key in term_candidates:
            esc_term = re.escape(term_low)
            delim_patterns: tuple[str, ...] = (
                (rf"@{esc_term}(?![0-9a-z_])",)
                if require_at_prefix
                else (
                    rf"@{esc_term}(?![0-9a-z_])",
                    rf"\[{esc_term}\]",
                    rf"「{esc_term}」",
                    rf"【{esc_term}】",
                )
            )
            for pat in delim_patterns:
                for m in re.finditer(pat, text_low):
                    s, e = m.start(), m.end()
                    if not any(claimed[s:e]):
                        for k in range(s, e):
                            claimed[k] = True
                        prev_p = earliest_pos_by_key.get(dedup_key)
                        if prev_p is None or s < prev_p:
                            earliest_pos_by_key[dedup_key] = s

            allow_bare = (not require_at_prefix) and (
                len(term) > 2
                or (
                    len(term) == 2
                    and bool(_CJK_CHAR_RE.search(term))
                    and term not in _GENERIC_TWO_CHAR_CJK_WORDS
                )
            )
            if allow_bare:
                for m in re.finditer(rf"(?<![0-9a-z_]){esc_term}(?![0-9a-z_])", text_low):
                    s, e = m.start(), m.end()
                    if not any(claimed[s:e]):
                        for k in range(s, e):
                            claimed[k] = True
                        prev_p = earliest_pos_by_key.get(dedup_key)
                        if prev_p is None or s < prev_p:
                            earliest_pos_by_key[dedup_key] = s

    matched_entries: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    for orig_idx, card, cid, _clean_name, name_low, _aliases in indexed_cards:
        dedup_key = cid or name_low
        is_explicit = bool(cid and cid in explicit_order)
        earliest_pos = earliest_pos_by_key.get(dedup_key)
        text_hit = earliest_pos is not None
        if not (is_explicit or text_hit):
            continue
        explicit_rank = explicit_order.get(cid, len(explicit_order))
        if order_by_appearance:
            sort_key = (
                (0, earliest_pos, orig_idx)
                if earliest_pos is not None
                else (1, explicit_rank, orig_idx)
            )
        else:
            sort_key = (0, explicit_rank, orig_idx)
        matched_entries.append((sort_key, card))

    matched_entries.sort(key=lambda item: item[0])
    return [item[1] for item in matched_entries]


def render_character_cards_blackboard(
    character_cards: list[dict[str, Any]] | None,
    *,
    aliases: Any = None,
) -> str:
    """Render concise Character Asset Cards index block for Agent Zone 4 blackboard."""
    if not character_cards:
        return ""
    lines = [
        "【项目/画布角色资产卡（提示词写 @角色名 执行生成时将自动注入参考图、外貌锚点与绑定音色）】"
    ]
    id_to_alias = getattr(aliases, "id_to_alias", None)
    has_alias_map = isinstance(id_to_alias, dict)
    added = 0
    for c in character_cards[:MAX_CHARACTER_CARDS]:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip().lstrip("@").strip()
        if not name:
            continue
        name = _RAW_ARK_ASSET_TOKEN_RE.sub("[已绑方舟AssetID]", name)
        raw_scope = str(c.get("_scope") or "").strip().lower()
        scope_tag = (
            "[项目] "
            if raw_scope == "project"
            else ("[画布] " if raw_scope == "canvas" else "")
        )
        card_id = str(c.get("id") or "").strip()
        role_tag = _RAW_ARK_ASSET_TOKEN_RE.sub(
            "[已绑方舟AssetID]", str(c.get("role_tag") or "").strip()
        )
        desc = re.sub(r"\s+", " ", str(c.get("description") or "").strip())[:160]
        if desc:
            desc = _RAW_ARK_ASSET_TOKEN_RE.sub("[已绑方舟AssetID]", desc)
        ref_cnt = len(
            [u for u in list(c.get("reference_image_urls") or []) if str(u or "").strip()]
        )
        src_nids = [
            str(s).strip()
            for s in list(c.get("source_node_ids") or [])
            if str(s or "").strip()
        ]
        src_cnt = len(src_nids)
        voice_id = str(c.get("voice_id") or "").strip()
        ark_asset_id = normalize_ark_asset_id(c.get("ark_asset_id"))

        clean_aliases: list[str] = []
        raw_aliases = c.get("aliases")
        if isinstance(raw_aliases, (list, tuple)):
            for ra in raw_aliases:
                ca = re.sub(r"\s+", " ", str(ra or "").strip()).lstrip("@").strip()
                ca = _RAW_ARK_ASSET_TOKEN_RE.sub("[已绑方舟AssetID]", ca)
                if ca and ca.lower() != name.lower() and ca not in clean_aliases:
                    clean_aliases.append(ca)
                    if len(clean_aliases) >= 3:
                        break

        meta_bits: list[str] = []
        if card_id:
            meta_bits.append(f"card_id:{card_id}")
        if clean_aliases:
            meta_bits.append(f"别名:{'/'.join(clean_aliases)}")
        if role_tag:
            meta_bits.append(f"定位:{role_tag}")
        if ref_cnt == 0 and src_cnt > 0:
            meta_bits.append(f"参考图:绑定{src_cnt}节点")
        else:
            meta_bits.append(f"参考图:{ref_cnt}张")
        if src_nids and has_alias_map:
            local_als: list[str] = []
            cross_cnt = 0
            for sid in src_nids:
                al = id_to_alias.get(sid)
                if al:
                    al_s = str(al)
                    if al_s not in local_als:
                        local_als.append(al_s)
                else:
                    cross_cnt += 1
            node_parts: list[str] = []
            if local_als:
                shown_als = ",".join(local_als[:4])
                if len(local_als) > 4:
                    shown_als += f"+{len(local_als) - 4}"
                node_parts.append(shown_als)
            if cross_cnt > 0:
                node_parts.append(f"跨画布节点×{cross_cnt}")
            if node_parts:
                meta_bits.append(f"源节点:{'/'.join(node_parts)}")
        if ark_asset_id:
            meta_bits.append("[已绑方舟AssetID]")
        if voice_id and voice_id.lower() != "auto":
            meta_bits.append(f"音色:{voice_id}")
        vc_id = str(c.get("voice_clone_id") or "").strip()
        vc_model = str(c.get("voice_model_spec") or "").strip()
        if vc_id:
            meta_bits.append(f"复刻音色:{vc_id}" + (f"({vc_model})" if vc_model else ""))
        elif vc_model and str(c.get("voice_reference_audio_url") or "").strip():
            meta_bits.append(f"复刻参考音({vc_model})")
        meta_str = f"（{' · '.join(meta_bits)}）"
        desc_str = f": {desc}" if desc else ""
        lines.append(f"- {scope_tag}@{name}{meta_str}{desc_str}")
        added += 1

    return "\n".join(lines) if added > 0 else ""


CROSS_USER_PRIVATE_PARAM_KEYS: tuple[str, ...] = (
    "voice_clone_id",
    "speaker_id",
    "ark_asset_id",
    "draft_task_id",
    "vendor_task_id",
    "character_refs",
    "annotated_ref_url",
    "crop_url",
    "mask_url",
    "mask_bbox_pct",
    "_ephemeral_inpaint",
    "_explicit_character_ids",
)
CROSS_USER_PRIVATE_OUTPUT_KEYS: tuple[str, ...] = (
    "voice_clone_id",
    "speaker_id",
    "ark_asset_id",
    "draft_task_id",
    "vendor_task_id",
)
_CROSS_USER_REF_LIST_PARAM_KEYS: tuple[str, ...] = (
    "reference_image_urls",
    "reference_images",
    "reference_videos",
    "reference_video_urls",
    "reference_audios",
    "reference_audio_urls",
)
_CROSS_USER_SCALAR_ASSET_URL_KEYS: tuple[str, ...] = (
    "first_frame_url",
    "last_frame_url",
    "first_frame",
    "last_frame",
    "reference_image_url",
    "reference_video_url",
    "reference_audio_url",
    "voice_reference_audio_url",
)


def is_private_voice_clone_id(raw_voice_id: Any) -> bool:
    """Return True if `raw_voice_id` starts with a user-enrolled private clone prefix."""
    s = str(raw_voice_id or "").strip()
    if not s:
        return False
    if s.startswith("S_"):
        return True
    s_low = s.lower()
    return s_low.startswith(
        (
            "vcl_",
            "cosyvoice-",
            "qwen-tts-vc-",
            "qwen3-tts-vc-",
            "speaker://",
            "file://",
        )
    )


def is_ark_asset_uri(raw_val: Any) -> bool:
    """Return True if `raw_val` is a Volcengine Ark private asset URI (`asset://...` or `asset-...`)."""
    if isinstance(raw_val, dict):
        for k in ("url", "image_url", "video_url", "audio_url", "ark_asset_id"):
            if is_ark_asset_uri(raw_val.get(k)):
                return True
        return False
    s = str(raw_val or "").strip().lower()
    return s.startswith("asset://") or s.startswith("asset-")


def is_personal_voice_clone_storage_url(raw: Any) -> bool:
    """Return True if `raw` points to a user's personal `users/<uid>/voice_clones/` internal path."""
    if isinstance(raw, dict):
        for k in (
            "url",
            "image_url",
            "video_url",
            "audio_url",
            "voice_reference_audio_url",
            "object_key",
        ):
            if is_personal_voice_clone_storage_url(raw.get(k)):
                return True
        return False
    s = unquote(str(raw or "").strip())
    if not s:
        return False
    return bool(re.search(r"(?:^|/)users/[^/]+/voice_clones/", s, re.IGNORECASE))


def scrub_cross_user_params(
    raw_params: dict[str, Any] | None,
    *,
    strip_personal_voice_clone_urls: bool = False,
) -> dict[str, Any]:
    """Deep-scrub user-private voice clone IDs, Ark `asset://` refs & ephemeral edit fields from node `params`."""
    if not isinstance(raw_params, dict):
        return {}
    p = dict(raw_params)
    for priv_k in CROSS_USER_PRIVATE_PARAM_KEYS:
        p.pop(priv_k, None)

    if "voice_id" in p and is_private_voice_clone_id(p.get("voice_id")):
        p["voice_id"] = "auto"
    for alt_vk in ("voice_type", "speaker", "voice"):
        if alt_vk in p and is_private_voice_clone_id(p.get(alt_vk)):
            p.pop(alt_vk, None)

    def _should_strip_ref(val: Any) -> bool:
        if is_ark_asset_uri(val):
            return True
        return bool(
            strip_personal_voice_clone_urls and is_personal_voice_clone_storage_url(val)
        )

    for list_k in _CROSS_USER_REF_LIST_PARAM_KEYS:
        raw_list = p.get(list_k)
        if isinstance(raw_list, list):
            p[list_k] = [item for item in raw_list if not _should_strip_ref(item)]
        elif isinstance(raw_list, (str, dict)) and _should_strip_ref(raw_list):
            p.pop(list_k, None)

    for scalar_k in _CROSS_USER_SCALAR_ASSET_URL_KEYS:
        if scalar_k in p and _should_strip_ref(p.get(scalar_k)):
            p.pop(scalar_k, None)

    return p


def scrub_cross_user_output(raw_output: dict[str, Any] | None) -> dict[str, Any]:
    """Deep-scrub private voice clone / Ark asset / vendor task IDs from `output` and `output['versions'][*]`."""
    if not isinstance(raw_output, dict):
        return {}
    out = dict(raw_output)
    for ok in CROSS_USER_PRIVATE_OUTPUT_KEYS:
        out.pop(ok, None)
    if isinstance(out.get("versions"), list):
        clean_versions: list[Any] = []
        for ver in out["versions"]:
            if isinstance(ver, dict):
                v_copy = dict(ver)
                for ok in CROSS_USER_PRIVATE_OUTPUT_KEYS:
                    v_copy.pop(ok, None)
                clean_versions.append(v_copy)
            else:
                clean_versions.append(ver)
        out["versions"] = clean_versions
    return out


def scrub_cross_user_private_bindings(
    node_dict_or_params: Any,
    *,
    is_params_only: bool = False,
    strip_personal_voice_clone_urls: bool = False,
) -> Any:
    """Deep-sanitize a node (`dict` or Pydantic/ORM node) or a `params` dict for public share / clone / templates."""
    if is_params_only:
        return scrub_cross_user_params(
            node_dict_or_params if isinstance(node_dict_or_params, dict) else None,
            strip_personal_voice_clone_urls=strip_personal_voice_clone_urls,
        )
    if isinstance(node_dict_or_params, dict):
        is_node_shape = any(
            k in node_dict_or_params
            for k in ("config", "output", "node_type", "modality", "dx", "position_x")
        )
        if not is_node_shape:
            return scrub_cross_user_params(
                node_dict_or_params,
                strip_personal_voice_clone_urls=strip_personal_voice_clone_urls,
            )
        nd_copy = dict(node_dict_or_params)
        if isinstance(nd_copy.get("config"), dict):
            cfg_copy = dict(nd_copy["config"])
            cfg_copy.pop("ark_asset_id", None)
            if isinstance(cfg_copy.get("params"), dict):
                cfg_copy["params"] = scrub_cross_user_params(
                    cfg_copy["params"],
                    strip_personal_voice_clone_urls=strip_personal_voice_clone_urls,
                )
            nd_copy["config"] = cfg_copy
        if isinstance(nd_copy.get("params"), dict):
            nd_copy["params"] = scrub_cross_user_params(
                nd_copy["params"],
                strip_personal_voice_clone_urls=strip_personal_voice_clone_urls,
            )
        if isinstance(nd_copy.get("output"), dict):
            nd_copy["output"] = scrub_cross_user_output(nd_copy["output"])
        return nd_copy

    if hasattr(node_dict_or_params, "config") or hasattr(node_dict_or_params, "output"):
        raw_cfg = getattr(node_dict_or_params, "config", None)
        if isinstance(raw_cfg, dict):
            cfg_copy = dict(raw_cfg)
            cfg_copy.pop("ark_asset_id", None)
            if isinstance(cfg_copy.get("params"), dict):
                cfg_copy["params"] = scrub_cross_user_params(
                    cfg_copy["params"],
                    strip_personal_voice_clone_urls=strip_personal_voice_clone_urls,
                )
            node_dict_or_params.config = cfg_copy
        raw_out = getattr(node_dict_or_params, "output", None)
        if isinstance(raw_out, dict):
            node_dict_or_params.output = scrub_cross_user_output(raw_out)
    return node_dict_or_params


def strip_dangling_voice_clone_model_spec(card_dict: dict[str, Any]) -> dict[str, Any]:
    """Pop `voice_model_spec` when it names a voice-clone engine with no remaining clone/ref binding."""
    if not isinstance(card_dict, dict):
        return card_dict
    if (
        not str(card_dict.get("voice_clone_id") or "").strip()
        and not str(card_dict.get("voice_reference_audio_url") or "").strip()
        and not is_private_voice_clone_id(card_dict.get("voice_id"))
    ):
        raw_vms = str(card_dict.get("voice_model_spec") or "").strip()
        raw_vms_low = raw_vms.lower()
        if raw_vms_low and (
            "cosyvoice" in raw_vms_low
            or "qwen3-tts-vc" in raw_vms_low
            or "qwen-tts-vc" in raw_vms_low
            or "seed-icl" in raw_vms_low
            or "icl-2" in raw_vms_low
        ):
            card_dict.pop("voice_model_spec", None)
    return card_dict


def scrub_cross_user_character_cards(
    raw_cards: Any,
    *,
    sanitize: bool = False,
    strip_personal_voice_clone_urls: bool = False,
) -> list[Any]:
    """Deep-scrub private voice clone IDs, `S_`/`cosyvoice-` `voice_id`, and `asset://` URLs from character cards."""
    source_list: list[Any]
    if sanitize:
        source_list = sanitize_character_cards(raw_cards)
    elif isinstance(raw_cards, list):
        source_list = raw_cards
    else:
        return []

    cleaned: list[Any] = []
    for raw_card in source_list:
        if not isinstance(raw_card, dict):
            cleaned.append(raw_card)
            continue
        c_copy = dict(raw_card)
        for priv_ck in CROSS_USER_PRIVATE_OUTPUT_KEYS:
            c_copy.pop(priv_ck, None)
        if is_private_voice_clone_id(c_copy.get("voice_id")):
            c_copy.pop("voice_id", None)
        if isinstance(c_copy.get("reference_image_urls"), list):
            c_copy["reference_image_urls"] = [
                u for u in c_copy["reference_image_urls"] if not is_ark_asset_uri(u)
            ]
        if is_ark_asset_uri(c_copy.get("avatar_url")):
            refs_after = c_copy.get("reference_image_urls")
            c_copy["avatar_url"] = (
                refs_after[0] if isinstance(refs_after, list) and refs_after else None
            )
        if is_ark_asset_uri(c_copy.get("voice_reference_audio_url")) or (
            strip_personal_voice_clone_urls
            and is_personal_voice_clone_storage_url(c_copy.get("voice_reference_audio_url"))
        ):
            c_copy.pop("voice_reference_audio_url", None)
        strip_dangling_voice_clone_model_spec(c_copy)
        cleaned.append(c_copy)
    return cleaned


def _next_distinct_utc_iso(prev_ts: Any) -> str:
    from datetime import timedelta

    prev_s = str(prev_ts or "").strip()
    now_dt = datetime.now(UTC)
    if prev_s:
        try:
            prev_dt = datetime.fromisoformat(prev_s.replace("Z", "+00:00"))
            if prev_dt.tzinfo is None:
                prev_dt = prev_dt.replace(tzinfo=UTC)
            else:
                prev_dt = prev_dt.astimezone(UTC)
            if prev_dt >= now_dt:
                now_dt = prev_dt + timedelta(microseconds=1)
        except ValueError:
            pass
    cand = now_dt.isoformat()
    if cand == prev_s:
        cand = (now_dt + timedelta(microseconds=1)).isoformat()
    return cand


def refresh_character_cards_timestamps_on_change(
    prev_cards: Any,
    next_cards: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Advance `updated_at` on REST-saved character cards whose semantic content changed."""
    if not isinstance(prev_cards, list) or not next_cards:
        return next_cards
    prev_by_id: dict[str, dict[str, Any]] = {}
    prev_by_name: dict[str, dict[str, Any]] = {}
    for pc in prev_cards:
        if not isinstance(pc, dict):
            continue
        pid = str(pc.get("id") or "").strip()
        pname = (
            re.sub(r"\s+", " ", str(pc.get("name") or "").strip())
            .lstrip("@")
            .strip()[:48]
            .lower()
        )
        if pid:
            prev_by_id[pid] = pc
        if pname:
            prev_by_name[pname] = pc

    claimed_next_ids = {
        str(nc.get("id") or "").strip()
        for nc in next_cards
        if isinstance(nc, dict) and str(nc.get("id") or "").strip()
    }

    out: list[dict[str, Any]] = []
    for nc in next_cards:
        if not isinstance(nc, dict):
            continue
        nid = str(nc.get("id") or "").strip()
        nname = (
            re.sub(r"\s+", " ", str(nc.get("name") or "").strip())
            .lstrip("@")
            .strip()[:48]
            .lower()
        )
        prev_match: dict[str, Any] | None = None
        if nid:
            prev_match = prev_by_id.get(nid)
        elif nname:
            cand = prev_by_name.get(nname)
            if cand is not None:
                cand_id = str(cand.get("id") or "").strip()
                if not cand_id or cand_id not in claimed_next_ids:
                    prev_match = cand
                    if cand_id:
                        claimed_next_ids.add(cand_id)
                        nc = {**nc, "id": cand_id}
        if prev_match is not None:
            norm_prev_list = sanitize_character_cards([prev_match])
            norm_prev = norm_prev_list[0] if norm_prev_list else prev_match
            prev_sem = {
                k: v for k, v in norm_prev.items() if k not in ("updated_at", "created_at")
            }
            next_sem = {
                k: v for k, v in nc.items() if k not in ("updated_at", "created_at")
            }
            prev_ts = str(prev_match.get("updated_at") or "").strip()
            prev_created = str(prev_match.get("created_at") or "").strip()
            next_ts = str(nc.get("updated_at") or "").strip()
            if prev_created:
                nc = {**nc, "created_at": prev_created}
            if next_sem != prev_sem and (not next_ts or next_ts == prev_ts):
                nc = {**nc, "updated_at": _next_distinct_utc_iso(prev_ts)}
            elif next_sem == prev_sem and prev_ts:
                nc = {**nc, "updated_at": prev_ts}
        out.append(nc)
    return out


def refresh_production_bible_timestamp_on_change(
    prev_bible: Any,
    next_bible: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Advance `updated_at` on REST-saved `production_bible` only when semantic fields changed."""
    if not isinstance(next_bible, dict) or not isinstance(prev_bible, dict):
        return next_bible
    norm_prev_b = sanitize_production_bible(prev_bible) or prev_bible
    prev_sem = {k: v for k, v in norm_prev_b.items() if k != "updated_at"}
    next_sem = {k: v for k, v in next_bible.items() if k != "updated_at"}
    prev_ts = str(prev_bible.get("updated_at") or "").strip()
    next_ts = str(next_bible.get("updated_at") or "").strip()
    if next_sem == prev_sem and prev_ts:
        return {**next_bible, "updated_at": prev_ts}
    if next_sem != prev_sem and (not next_ts or next_ts == prev_ts):
        return {**next_bible, "updated_at": _next_distinct_utc_iso(prev_ts)}
    return next_bible
