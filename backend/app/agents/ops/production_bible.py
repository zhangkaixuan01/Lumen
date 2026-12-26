"""Resolve production presets and normalize partial bible updates."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deps import AgentDeps


def _sanitize_production_bible_merge(
    prev_bible: dict[str, Any] | None,
    raw_op: dict[str, Any],
    *,
    preset_fields: dict[str, str] | None = None,
    new_preset_style_id: str | None = None,
    new_preset_format_id: str | None = None,
    overwrite_preset: bool = False,
) -> dict[str, Any]:
    """Merge & sanitize canvas/project `ProductionBible` via `sanitize_production_bible` \
(normalizing synonyms before merge and cleanly rotating preset-derived fields)."""
    from app.agents.character_cards import sanitize_production_bible

    prev_sanitized = sanitize_production_bible(prev_bible) if isinstance(prev_bible, dict) else None
    candidate: dict[str, Any] = copy.deepcopy(prev_sanitized) if isinstance(prev_sanitized, dict) else {}

    prev_managed: set[str] = {
        str(k).strip() for k in list((prev_sanitized or {}).get("preset_managed_keys") or []) if str(k or "").strip()
    }
    has_new_preset = bool(
        preset_fields is not None or new_preset_style_id is not None or new_preset_format_id is not None
    )
    if has_new_preset and prev_managed:
        for stale_k in prev_managed:
            if stale_k == "default_ratio":
                candidate[stale_k] = None
            elif stale_k in ("visual_style", "negative_constraints", "audio_pacing"):
                candidate[stale_k] = ""
            else:
                candidate.pop(stale_k, None)

    new_managed: set[str] = set() if has_new_preset else set(prev_managed)
    if preset_fields:
        for pk, pv in preset_fields.items():
            if not pv:
                continue
            existing_val = candidate.get(pk)
            if overwrite_preset or existing_val in (None, "", [], {}):
                candidate[pk] = pv
                new_managed.add(pk)

    if new_preset_style_id is not None:
        if new_preset_style_id:
            candidate["preset_style_id"] = new_preset_style_id
        else:
            candidate.pop("preset_style_id", None)
    if new_preset_format_id is not None:
        if new_preset_format_id:
            candidate["preset_format_id"] = new_preset_format_id
        else:
            candidate.pop("preset_format_id", None)

    # Normalize ALL synonym keys in `raw_op` to canonical keys BEFORE merging so updates via
    # synonym keys (`style`, `art_style`, `negative_prompt`, `forbidden`, `taboos`, `sound`,
    # `music_style`, `ratio`, `aspect_ratio`) cleanly override stale canonical values!
    _SYNONYM_TO_CANONICAL: dict[str, str] = {
        "ratio": "default_ratio",
        "aspect_ratio": "default_ratio",
        "art_style": "visual_style",
        "style": "visual_style",
        "negative_prompt": "negative_constraints",
        "forbidden": "negative_constraints",
        "taboos": "negative_constraints",
        "sound": "audio_pacing",
        "music_style": "audio_pacing",
    }
    _OP_CONTROL_KEYS = {
        "op",
        "type",
        "scope",
        "style_id",
        "format_id",
        "overwrite_preset",
        "preset_style_id",
        "preset_format_id",
        "preset_managed_keys",
    }
    normalized_updates: dict[str, Any] = {}
    for k, v in raw_op.items():
        if k in _OP_CONTROL_KEYS or v is None:
            continue
        k_low = str(k).strip().lower()
        if k_low in _OP_CONTROL_KEYS:
            continue
        canonical_k = _SYNONYM_TO_CANONICAL.get(k_low)
        if canonical_k is not None:
            # Explicit canonical key in `raw_op` wins over a synonym in the same op
            if raw_op.get(canonical_k) is not None:
                continue
            target_k = canonical_k
        else:
            target_k = k
        if target_k == "negative_constraints" and isinstance(v, (list, tuple)):
            normalized_updates[target_k] = "；".join(str(x).strip() for x in v if str(x or "").strip())
        else:
            normalized_updates[target_k] = v

    for k, v in normalized_updates.items():
        candidate[k] = v
        # Explicit caller/user field is no longer auto-managed by preset rotation
        k_clean_low = str(k).strip().lower()
        new_managed.discard(k_clean_low)
        new_managed.discard(str(k).strip())
        if k_clean_low == "default_ratio":
            new_managed.discard("fallback_default_ratio")

    if new_managed:
        candidate["preset_managed_keys"] = sorted(new_managed)
    else:
        candidate.pop("preset_managed_keys", None)

    now_iso = datetime.now(UTC).isoformat()
    candidate["updated_at"] = now_iso
    sanitized = sanitize_production_bible(candidate)
    if sanitized is None:
        return {
            "default_ratio": "16:9",
            "visual_style": "",
            "negative_constraints": "",
            "audio_pacing": "",
            "preset_managed_keys": ["default_ratio", "fallback_default_ratio"],
            "updated_at": now_iso,
        }
    had_ratio_before_fallback = bool(sanitized.get("default_ratio"))
    if not had_ratio_before_fallback:
        sanitized["default_ratio"] = "16:9"
        cur_managed = {
            str(mk).strip() for mk in list(sanitized.get("preset_managed_keys") or []) if str(mk or "").strip()
        }
        cur_managed.update(("default_ratio", "fallback_default_ratio"))
        sanitized["preset_managed_keys"] = sorted(cur_managed)
    sanitized["updated_at"] = now_iso
    return sanitized


async def _resolve_bible_presets(
    db: AsyncSession,
    deps: AgentDeps,
    *,
    idx: int,
    raw_style_id_arg: Any,
    raw_format_id_arg: Any,
    pb_only_tid: str | None,
    prev_bible: dict[str, Any] | None,
    results_lines: list[str],
) -> tuple[dict[str, str] | None, str | None, str | None] | None:
    """Resolve both preset axes. None means this operation was rejected with a diagnostic."""
    pb_preset_fields: dict[str, str] | None = None
    pb_new_style_id: str | None = None
    pb_new_format_id: str | None = None
    if raw_style_id_arg is not None or raw_format_id_arg is not None:
        from app.agents.knowledge.catalog import build_production_bible_preset
        from app.services.style_library import resolve_style_card_by_id

        resolved_style_c = None
        resolved_format_c = None
        if raw_style_id_arg is not None:
            clean_sid_pb = str(raw_style_id_arg or "").strip()
            if clean_sid_pb:
                resolved_style_c = await resolve_style_card_by_id(
                    db,
                    clean_sid_pb,
                    requester_user_id=deps.requester_user_id,
                    only_team_id=pb_only_tid,
                )
                if resolved_style_c is None:
                    results_lines.append(
                        f"#{idx + 1} upsert_production_bible 失败: 未找到或无权访问风格预设 '{clean_sid_pb}'"
                    )
                    return None
                pb_new_style_id = resolved_style_c.style_id
            else:
                pb_new_style_id = ""

        if raw_format_id_arg is not None:
            clean_fid_pb = str(raw_format_id_arg or "").strip()
            if clean_fid_pb:
                resolved_format_c = await resolve_style_card_by_id(
                    db,
                    clean_fid_pb,
                    requester_user_id=deps.requester_user_id,
                    only_team_id=pb_only_tid,
                )
                if resolved_format_c is None:
                    results_lines.append(
                        f"#{idx + 1} upsert_production_bible 失败: 未找到或无权访问媒介体裁预设 '{clean_fid_pb}'"
                    )
                    return None
                pb_new_format_id = resolved_format_c.style_id
            else:
                pb_new_format_id = ""

        # Symmetric `kind` validation & auto-routing
        if (
            resolved_style_c is not None
            and resolved_format_c is not None
            and resolved_style_c.kind == "format"
            and resolved_format_c.kind == "style"
        ):
            resolved_style_c, resolved_format_c = (
                resolved_format_c,
                resolved_style_c,
            )
            pb_new_style_id = resolved_style_c.style_id
            pb_new_format_id = resolved_format_c.style_id
        elif resolved_style_c is not None and resolved_style_c.kind == "format":
            if raw_format_id_arg is None:
                resolved_format_c = resolved_style_c
                resolved_style_c = None
                pb_new_format_id = resolved_format_c.style_id
                pb_new_style_id = None
            else:
                results_lines.append(
                    f"#{idx + 1} upsert_production_bible 失败: "
                    "风格槽位 style_id 传入了媒介体裁卡，请分别传入一风格一体裁"
                )
                return None
        elif resolved_format_c is not None and resolved_format_c.kind == "style":
            if raw_style_id_arg is None:
                resolved_style_c = resolved_format_c
                resolved_format_c = None
                pb_new_style_id = resolved_style_c.style_id
                pb_new_format_id = None
            else:
                results_lines.append(
                    f"#{idx + 1} upsert_production_bible 失败: "
                    "媒介体裁槽位 format_id 传入了美学流派卡，请分别传入一风格一体裁"
                )
                return None

        # Retain omitted axis (strictly when None, never when explicitly cleared with "")
        preserve_unresolvable_style = False
        preserve_unresolvable_format = False
        if pb_new_style_id is None and isinstance(prev_bible, dict) and prev_bible.get("preset_style_id"):
            prev_sid_pb = str(prev_bible.get("preset_style_id") or "").strip()
            if prev_sid_pb:
                prev_sc = await resolve_style_card_by_id(
                    db,
                    prev_sid_pb,
                    requester_user_id=deps.requester_user_id,
                    only_team_id=pb_only_tid,
                )
                if prev_sc is not None and prev_sc.kind == "style":
                    resolved_style_c = prev_sc
                    pb_new_style_id = prev_sc.style_id
                elif prev_sc is None:
                    preserve_unresolvable_style = True
                else:
                    pb_new_style_id = ""

        if pb_new_format_id is None and isinstance(prev_bible, dict) and prev_bible.get("preset_format_id"):
            prev_fid_pb = str(prev_bible.get("preset_format_id") or "").strip()
            if prev_fid_pb:
                prev_fc = await resolve_style_card_by_id(
                    db,
                    prev_fid_pb,
                    requester_user_id=deps.requester_user_id,
                    only_team_id=pb_only_tid,
                )
                if prev_fc is not None and prev_fc.kind == "format":
                    resolved_format_c = prev_fc
                    pb_new_format_id = prev_fc.style_id
                elif prev_fc is None:
                    preserve_unresolvable_format = True
                else:
                    pb_new_format_id = ""

        pb_preset_fields = build_production_bible_preset(
            style_card=resolved_style_c,
            format_card=resolved_format_c,
        )
        if (preserve_unresolvable_style or preserve_unresolvable_format) and isinstance(prev_bible, dict):
            from app.agents.character_cards import sanitize_production_bible

            prev_san_pb = sanitize_production_bible(prev_bible) or {}
            raw_prev_mk = {
                str(mk).strip() for mk in list(prev_san_pb.get("preset_managed_keys") or []) if str(mk or "").strip()
            }
            prev_had_fallback_ratio = ("fallback_default_ratio" in raw_prev_mk) or (
                not prev_san_pb.get("preset_style_id")
                and not prev_san_pb.get("preset_format_id")
                and raw_prev_mk == {"default_ratio"}
                and prev_san_pb.get("default_ratio") == "16:9"
            )
            eff_prev_mk = raw_prev_mk or {
                "visual_style",
                "color_palette",
                "camera_language",
                "default_ratio",
                "safe_zones",
                "lighting",
                "audio_pacing",
            }

            preserved_prev_vals: dict[str, str] = {
                fk_p: str(prev_san_pb.get(fk_p) or "").strip()
                for fk_p in eff_prev_mk
                if not (fk_p == "default_ratio" and prev_had_fallback_ratio)
                and str(prev_san_pb.get(fk_p) or "").strip()
            }

            if preserve_unresolvable_style:
                for sk in ("visual_style", "color_palette", "camera_language"):
                    sv = preserved_prev_vals.get(sk, "")
                    if sv:
                        pb_preset_fields[sk] = sv
                cleared_prev_format = bool(pb_new_format_id == "" and prev_san_pb.get("preset_format_id"))
                for fk in ("default_ratio", "safe_zones", "lighting", "audio_pacing"):
                    if cleared_prev_format and fk in ("default_ratio", "safe_zones"):
                        continue
                    if not pb_preset_fields.get(fk):
                        fv = preserved_prev_vals.get(fk, "")
                        if fv:
                            pb_preset_fields[fk] = fv

            if preserve_unresolvable_format:
                for fk in ("default_ratio", "safe_zones"):
                    fv = preserved_prev_vals.get(fk, "")
                    if fv:
                        pb_preset_fields[fk] = fv
                cleared_prev_style = bool(pb_new_style_id == "" and prev_san_pb.get("preset_style_id"))
                for sk in (
                    "visual_style",
                    "color_palette",
                    "camera_language",
                    "lighting",
                    "audio_pacing",
                ):
                    if cleared_prev_style and sk in (
                        "visual_style",
                        "color_palette",
                        "camera_language",
                    ):
                        continue
                    if not pb_preset_fields.get(sk):
                        sv = preserved_prev_vals.get(sk, "")
                        if sv:
                            pb_preset_fields[sk] = sv
    return pb_preset_fields, pb_new_style_id, pb_new_format_id
