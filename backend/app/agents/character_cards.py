"""Project & Canvas Character Asset Cards (`角色资产卡`) sanitization, merging, matching & blackboard rendering."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from app.models.base import generate_id

MAX_CHARACTER_CARDS = 30
MAX_CARD_REF_IMAGES = 6

VOICE_PRESET_MAP: dict[str, str] = {
    "zh_female_warm": "zh_female_cancan_mars_bigtts",
    "zh_male_narration": "zh_male_chunhou_mars_bigtts",
    "zh_youth_energetic": "zh_male_yangguangqingnian_mars_bigtts",
}


def resolve_voice_preset(raw_voice: Any) -> str | None:
    """Resolve UI-friendly voice preset aliases (`zh_female_warm`, etc.) and strip `'auto'`."""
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
) -> list[dict[str, Any]]:
    """Sanitize & deduplicate `CharacterCardItem` list (case-insensitive by `name`, keeping latest)."""
    if not isinstance(raw_items, list):
        return []

    now_iso = datetime.now(UTC).isoformat()
    by_lower_name: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        raw_name = re.sub(r"\s+", " ", str(item.get("name") or "").strip()).lstrip("@").strip()
        name = raw_name[:48]
        if not name:
            continue

        name_key = name.lower()
        prev = by_lower_name.get(name_key)

        raw_id = str(item.get("id") or "").strip()[:64]
        card_id = raw_id or (str(prev["id"]) if prev else generate_id("chr"))

        role_tag = re.sub(r"\s+", " ", str(item.get("role_tag") or "").strip())[:32]
        description = str(item.get("description") or "").strip()[:800]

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

        raw_avatar = str(item.get("avatar_url") or "").strip()[:2048] if item.get("avatar_url") else ""
        avatar_url: str | None = raw_avatar or (ref_urls[0] if ref_urls else None)

        raw_voice = str(item.get("voice_id") or "").strip()[:128] if item.get("voice_id") else ""
        voice_id: str | None = raw_voice or None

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
            "role_tag": role_tag,
            "description": description,
            "reference_image_urls": ref_urls,
            "avatar_url": avatar_url,
            "voice_id": voice_id,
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
) -> list[dict[str, Any]]:
    """Merge project (`folder`) and `canvas` character cards; canvas cards override folder cards by lowercase `name`."""
    merged_by_name: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []

    for src in (folder_cards or [], canvas_cards or []):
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
            merged_by_name[key] = dict(raw)

    return [merged_by_name[k] for k in ordered_keys]


def match_character_cards_in_prompt(
    prompt: str,
    cards: list[dict[str, Any]] | None,
    explicit_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Match cards by `explicit_ids`, `@name`, `[name]`, or substring (`len >= 2`)."""
    if not cards:
        return []
    explicit_set = {str(cid).strip() for cid in (explicit_ids or []) if str(cid or "").strip()}
    text_low = (prompt or "").lower()

    matched: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for card in cards:
        if not isinstance(card, dict):
            continue
        cid = str(card.get("id") or "").strip()
        name = str(card.get("name") or "").strip().lstrip("@").strip()
        if not name:
            continue
        name_low = name.lower()
        is_hit = (
            bool(cid and cid in explicit_set)
            or f"@{name_low}" in text_low
            or f"[{name_low}]" in text_low
            or f"「{name_low}」" in text_low
            or (len(name) >= 2 and name_low in text_low)
        )
        dedup_key = cid or name_low
        if is_hit and dedup_key not in seen_keys:
            seen_keys.add(dedup_key)
            matched.append(card)
    return matched


def render_character_cards_blackboard(character_cards: list[dict[str, Any]] | None) -> str:
    """Render concise Character Asset Cards index block for Agent Zone 4 blackboard."""
    if not character_cards:
        return ""
    lines = [
        "【项目/画布角色资产卡（提示词写 @角色名 执行生成时将自动注入参考图、外貌锚点与绑定音色）】"
    ]
    added = 0
    for c in character_cards[:MAX_CHARACTER_CARDS]:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip().lstrip("@").strip()
        if not name:
            continue
        role_tag = str(c.get("role_tag") or "").strip()
        desc = re.sub(r"\s+", " ", str(c.get("description") or "").strip())[:160]
        ref_cnt = len([u for u in list(c.get("reference_image_urls") or []) if str(u or "").strip()])
        voice_id = str(c.get("voice_id") or "").strip()

        meta_bits: list[str] = []
        if role_tag:
            meta_bits.append(f"定位:{role_tag}")
        meta_bits.append(f"参考图:{ref_cnt}张")
        if voice_id and voice_id.lower() != "auto":
            meta_bits.append(f"音色:{voice_id}")
        meta_str = f"（{' · '.join(meta_bits)}）"
        desc_str = f": {desc}" if desc else ""
        lines.append(f"- @{name}{meta_str}{desc_str}")
        added += 1

    return "\n".join(lines) if added > 0 else ""
