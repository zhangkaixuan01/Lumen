"""Resolve voice identity and update eligible character cards in the caller’s transaction."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.character_cards import (
    sanitize_character_cards,
)
from app.agents.perception import (
    _is_public_http_url,
)
from app.models.canvas import Canvas
from app.models.folder import CanvasFolder
from app.models.voice_clone import UserVoiceClone
from app.orchestration.generation_rules import _extract_card_clean_aliases
from app.storage import StorageProvider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
)


def _is_recent_character_card_timestamp(raw_ts: Any, *, max_age_seconds: float = 7200.0) -> bool:
    s = str(raw_ts or "").strip()
    if not s:
        return False
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        dt_utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        age = (datetime.now(UTC) - dt_utc).total_seconds()
        return -300.0 <= age <= max_age_seconds
    except ValueError:
        return False


_VC_BACKFILL_NON_PROTAGONIST_TOKENS: tuple[str, ...] = (
    "旁白",
    "解说",
    "画外音",
    "路人",
    "群演",
    "背景音",
    "音效",
    "配乐",
    "bgm",
    "narrator",
    "voiceover",
)
_VC_BACKFILL_FORBIDDEN_MEDIA_EXTS: tuple[str, ...] = (
    ".svg",
    ".svgz",
    ".html",
    ".htm",
    ".xhtml",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".ico",
    ".avif",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
)


def _select_unambiguous_card_for_vc_backfill_with_reason(
    canvas_cards: Sequence[dict[str, Any]],
    *,
    resolved_voice_clone_id: str,
    matched_cards: Sequence[dict[str, Any]] | None,
    vc_source_url: str,
    upstream_raw_audio_url: str,
    extra_ref_urls: Sequence[str] = (),
    storage: StorageProvider,
    node_title: str = "",
    upstream_title: str = "",
    other_scope_cards: Sequence[dict[str, Any]] = (),
) -> tuple[int, Literal["a", "b", "c"]] | None:
    """Return `(card_index, match_priority)` in `canvas_cards` to backfill `voice_clone_id`, or `None`."""
    empty_vc_indices: list[int] = []
    for idx, card in enumerate(canvas_cards):
        if not isinstance(card, dict):
            continue
        cname = str(card.get("name") or "").strip().lstrip("@").strip()
        if not cname:
            continue
        if not str(card.get("voice_clone_id") or "").strip():
            empty_vc_indices.append(idx)
    if not empty_vc_indices:
        return None

    # Priority (a): Card explicitly matched via `matched_cards` (`mc.get("id")` or normalized name)
    matched_ids = {
        str(mc.get("id") or "").strip()
        for mc in (matched_cards or ())
        if isinstance(mc, dict) and str(mc.get("id") or "").strip()
    }
    matched_names_low = {
        str(mc.get("name") or "").strip().lstrip("@").strip().lower()
        for mc in (matched_cards or ())
        if isinstance(mc, dict) and str(mc.get("name") or "").strip().lstrip("@").strip()
    }
    hits_a = [
        i
        for i in empty_vc_indices
        if (str(canvas_cards[i].get("id") or "").strip() in matched_ids)
        or (str(canvas_cards[i].get("name") or "").strip().lstrip("@").strip().lower() in matched_names_low)
    ]
    if len(hits_a) == 1:
        return hits_a[0], "a"

    # Priority (b): Card whose `voice_reference_audio_url` matches `vc_source_url` / `upstream_raw_audio_url`
    ref_urls = {
        u.strip()
        for u in (vc_source_url, upstream_raw_audio_url, *extra_ref_urls)
        if u and u.strip() and not u.strip().startswith("data:")
    }
    ref_keys = {k for u in ref_urls for k in [extract_storage_object_key(u, storage=storage)] if k}
    if ref_urls:
        cand_pool_b = hits_a if len(hits_a) > 1 else empty_vc_indices
        hits_b: list[int] = []
        for i in cand_pool_b:
            c_vref = str(canvas_cards[i].get("voice_reference_audio_url") or "").strip()
            if not c_vref:
                continue
            if c_vref in ref_urls or (
                bool(ref_keys) and extract_storage_object_key(c_vref, storage=storage) in ref_keys
            ):
                hits_b.append(i)
        if len(hits_b) == 1:
            return hits_b[0], ("a" if len(hits_a) > 1 else "b")

    # If `matched_cards` explicitly matched specific card(s) (e.g. a different card that already has a
    # `voice_clone_id`, or >=2 cards without `voice_clone_id`), do not guess another card.
    if matched_cards:
        return None

    # Priority (c): Exactly 1 card on `fresh_canvas` has empty `voice_clone_id` AND either is the sole
    # protagonist card on the canvas (`len(all_canvas_cards) == 1`), shares subject with node/upstream
    # title, or was created/updated recently on this canvas (and `resolved_voice_clone_id` is not bound
    # to a different card on this canvas).
    if len(empty_vc_indices) == 1:
        sole_idx = empty_vc_indices[0]
        already_bound_elsewhere = any(
            i != sole_idx
            and isinstance(c, dict)
            and str(c.get("voice_clone_id") or "").strip() == resolved_voice_clone_id
            for i, c in enumerate(canvas_cards)
        )
        if already_bound_elsewhere:
            return None
        sole_card = canvas_cards[sole_idx]
        # Never clobber an explicit preset `voice_id` or a different bound `voice_reference_audio_url` via fallback
        if str(sole_card.get("voice_id") or "").strip():
            return None
        if str(sole_card.get("voice_reference_audio_url") or "").strip():
            return None
        sole_name = str(sole_card.get("name") or "").strip().lstrip("@").strip()
        sole_name_low = sole_name.lower()
        sole_clean_aliases = _extract_card_clean_aliases(sole_card)
        sole_all_names_low = [sole_name_low, *(al.lower() for al in sole_clean_aliases if al)]
        combined_titles_low = f"{node_title}\n{upstream_title}".lower()
        for np_tok in _VC_BACKFILL_NON_PROTAGONIST_TOKENS:
            if np_tok in combined_titles_low and not any(np_tok in nm for nm in sole_all_names_low):
                return None

        distinct_other_cards = [
            oc
            for oc in other_scope_cards
            if isinstance(oc, dict)
            and str(oc.get("name") or "").strip().lstrip("@").strip()
            and str(oc.get("name") or "").strip().lstrip("@").strip().lower() != sole_name_low
        ]
        if any(str(oc.get("voice_clone_id") or "").strip() == resolved_voice_clone_id for oc in distinct_other_cards):
            return None
        if ref_urls and any(
            (
                str(oc.get("voice_reference_audio_url") or "").strip() in ref_urls
                or (
                    bool(ref_keys)
                    and extract_storage_object_key(
                        str(oc.get("voice_reference_audio_url") or "").strip(),
                        storage=storage,
                    )
                    in ref_keys
                )
            )
            for oc in distinct_other_cards
            if str(oc.get("voice_reference_audio_url") or "").strip()
        ):
            return None
        valid_card_count = sum(
            1 for c in canvas_cards if isinstance(c, dict) and str(c.get("name") or "").strip().lstrip("@").strip()
        ) + len(distinct_other_cards)
        if valid_card_count == 1:
            return sole_idx, "c"
        subject_tokens = [t.lower() for t in (sole_name, *sole_clean_aliases) if t and len(t) >= 2]
        if any(tok in combined_titles_low for tok in subject_tokens):
            return sole_idx, "c"
        if not any(
            not str(oc.get("voice_clone_id") or "").strip() for oc in distinct_other_cards
        ) and _is_recent_character_card_timestamp(sole_card.get("updated_at") or sole_card.get("created_at")):
            return sole_idx, "c"

    return None


def _select_unambiguous_card_for_vc_backfill(
    canvas_cards: Sequence[dict[str, Any]],
    *,
    resolved_voice_clone_id: str,
    matched_cards: Sequence[dict[str, Any]] | None,
    vc_source_url: str,
    upstream_raw_audio_url: str,
    extra_ref_urls: Sequence[str] = (),
    storage: StorageProvider,
    node_title: str = "",
    upstream_title: str = "",
    other_scope_cards: Sequence[dict[str, Any]] = (),
) -> int | None:
    """Return unambiguous index in `canvas_cards` to backfill `voice_clone_id`, or `None`."""
    hit = _select_unambiguous_card_for_vc_backfill_with_reason(
        canvas_cards,
        resolved_voice_clone_id=resolved_voice_clone_id,
        matched_cards=matched_cards,
        vc_source_url=vc_source_url,
        upstream_raw_audio_url=upstream_raw_audio_url,
        extra_ref_urls=extra_ref_urls,
        storage=storage,
        node_title=node_title,
        upstream_title=upstream_title,
        other_scope_cards=other_scope_cards,
    )
    return hit[0] if hit is not None else None


def _voice_fields(scope: Canvas | CanvasFolder | None) -> tuple[tuple[str, ...], ...]:
    cards = (scope.settings or {}).get("character_cards") if scope else None
    if not isinstance(cards, list):
        return ()
    keys = ("id", "name", "aliases", "voice_id", "voice_clone_id", "voice_model_spec", "voice_reference_audio_url")
    return tuple(tuple(str(c.get(k) or "") for k in keys) for c in cards if isinstance(c, dict))


@dataclass(frozen=True, slots=True)
class VoiceCardSnapshot:
    """Identity and voice fields used for selection, including implicit title/URL matches."""

    folder_id: str | None
    canvas_cards: tuple[tuple[str, ...], ...]
    folder_cards: tuple[tuple[str, ...], ...]

    @classmethod
    def capture(cls, canvas: Canvas | None, folder: CanvasFolder | None) -> VoiceCardSnapshot:
        return cls(canvas.folder_id if canvas else None, _voice_fields(canvas), _voice_fields(folder))


async def stage_voice_backfill(
    *,
    db: AsyncSession,
    storage: StorageProvider,
    canvas_id: str,
    node_title: str,
    owner_user_id: str | None,
    requester_user_id: str | None,
    matched_cards: list[dict[str, Any]],
    voice_cards: VoiceCardSnapshot,
    resolved_voice_clone_id: str,
    resolved_vc_row: UserVoiceClone | None,
    resolved_vc_source_url: str,
    resolved_vc_model_spec: str,
    explicit_raw_audio_url: str,
    param_ref_audio_url: str,
    upstream_raw_audio_url: str,
    upstream_title_vc: str,
) -> tuple[list[dict[str, Any]] | None, tuple[str, list[dict[str, Any]], list[str]] | None]:
    backfilled_canvas_cards_sse: list[dict[str, Any]] | None = None
    backfilled_folder_cards_sse: tuple[str, list[dict[str, Any]], list[str]] | None = None

    async def _is_valid_backfill_audio_url(
        cand_u: str,
        *,
        require_shared_canvas_scope: bool,
        target_canvas_ids: Sequence[str] = (),
    ) -> bool:
        clean_u = str(cand_u or "").strip()
        if not clean_u:
            return False
        low_u = clean_u.lower()
        if low_u.startswith(
            (
                "data:",
                "javascript:",
                "file:",
                "blob:",
                "vbscript:",
                "about:",
            )
        ):
            return False
        path_no_q = low_u.split("#", 1)[0].split("?", 1)[0]
        if path_no_q.endswith(_VC_BACKFILL_FORBIDDEN_MEDIA_EXTS):
            return False
        is_internal = is_internal_storage_url(clean_u, storage=storage)
        obj_key = extract_storage_object_key(clean_u, storage=storage)
        if is_internal and not obj_key:
            return False
        if obj_key is not None:
            if obj_key.lower().endswith(_VC_BACKFILL_FORBIDDEN_MEDIA_EXTS):
                return False
            ok_owner = await is_storage_object_key_authorized(
                obj_key,
                db=db,
                requester_user_id=owner_user_id,
                canvas_id=canvas_id,
                allow_unauthenticated_same_canvas=not bool(owner_user_id),
            )
            if not ok_owner:
                return False
            if require_shared_canvas_scope:
                check_cids = list(target_canvas_ids) if target_canvas_ids else [canvas_id]
                for tcid in check_cids:
                    ok_shared = await is_storage_object_key_authorized(
                        obj_key,
                        db=db,
                        requester_user_id=None,
                        canvas_id=tcid,
                        allow_unauthenticated_same_canvas=True,
                    )
                    if not ok_shared:
                        return False
            return True
        if not clean_u.startswith(("http://", "https://")):
            return False
        return bool(_is_public_http_url(clean_u))

    raw_vc_source_url = resolved_vc_source_url
    vc_model_spec = resolved_vc_model_spec
    if not vc_model_spec or (not raw_vc_source_url and resolved_vc_row is None):
        vc_stmt = select(UserVoiceClone).where(UserVoiceClone.id == resolved_voice_clone_id)
        if owner_user_id:
            vc_stmt = vc_stmt.where(UserVoiceClone.user_id == owner_user_id)
        vc_db_row = await db.scalar(vc_stmt.execution_options(populate_existing=True))
        if vc_db_row is not None:
            raw_vc_source_url = (vc_db_row.source_audio_url or "").strip()
            vc_model_spec = f"{vc_db_row.provider}:{vc_db_row.target_model}"

    vc_source_url = (
        raw_vc_source_url
        if (
            raw_vc_source_url
            and await _is_valid_backfill_audio_url(
                raw_vc_source_url,
                require_shared_canvas_scope=False,
                target_canvas_ids=(canvas_id,),
            )
        )
        else ""
    )
    safe_upstream_ref_u = (
        upstream_raw_audio_url
        if (
            upstream_raw_audio_url
            and await _is_valid_backfill_audio_url(
                upstream_raw_audio_url,
                require_shared_canvas_scope=False,
                target_canvas_ids=(canvas_id,),
            )
        )
        else ""
    )
    safe_explicit_ref_u = (
        explicit_raw_audio_url
        if (
            explicit_raw_audio_url
            and await _is_valid_backfill_audio_url(
                explicit_raw_audio_url,
                require_shared_canvas_scope=False,
                target_canvas_ids=(canvas_id,),
            )
        )
        else ""
    )
    safe_param_ref_u = (
        param_ref_audio_url
        if (
            param_ref_audio_url
            and await _is_valid_backfill_audio_url(
                param_ref_audio_url,
                require_shared_canvas_scope=False,
                target_canvas_ids=(canvas_id,),
            )
        )
        else ""
    )
    if not vc_source_url:
        for _cand_src_u in (
            safe_upstream_ref_u,
            safe_explicit_ref_u,
            safe_param_ref_u,
        ):
            if _cand_src_u:
                vc_source_url = _cand_src_u
                break
    if vc_model_spec:
        fresh_canvas = await db.scalar(
            select(Canvas).where(Canvas.id == canvas_id).execution_options(populate_existing=True)
        )
        if fresh_canvas is None:
            fresh_canvas = await db.get(Canvas, canvas_id)
        fresh_folder: CanvasFolder | None = None
        can_edit_folder = False
        if fresh_canvas is not None and fresh_canvas.folder_id:
            from app.services.canvas_access import resolve_folder_access

            fresh_folder = await db.scalar(
                select(CanvasFolder)
                .where(CanvasFolder.id == fresh_canvas.folder_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
            if fresh_folder is None:
                # Folder edits take the folder lock first. Never wait in reverse
                # order with the canvas already locked for a paid result.
                return None, None
            eff_folder_uid = requester_user_id or owner_user_id
            if eff_folder_uid:
                can_edit_folder, _ = await resolve_folder_access(db, fresh_folder, eff_folder_uid)
            elif not fresh_folder.user_id and fresh_folder.space_type != "team":
                can_edit_folder = True
        if voice_cards != VoiceCardSnapshot.capture(fresh_canvas, fresh_folder):
            return None, None

        eff_actor_uid = requester_user_id or owner_user_id
        is_shared_canvas = bool(
            fresh_canvas is not None
            and (
                fresh_canvas.space_type == "team"
                or (fresh_canvas.user_id and owner_user_id and fresh_canvas.user_id != owner_user_id)
                or (fresh_canvas.user_id and eff_actor_uid and fresh_canvas.user_id != eff_actor_uid)
            )
        )
        is_shared_folder = bool(
            fresh_folder is not None
            and (
                fresh_folder.space_type == "team"
                or (fresh_folder.user_id and owner_user_id and fresh_folder.user_id != owner_user_id)
                or (fresh_folder.user_id and eff_actor_uid and fresh_folder.user_id != eff_actor_uid)
            )
        )

        raw_cvs_cards = (fresh_canvas.settings or {}).get("character_cards") if fresh_canvas is not None else None
        raw_fld_cards = (fresh_folder.settings or {}).get("character_cards") if fresh_folder is not None else None
        cvs_cards_copy = (
            [dict(c) for c in raw_cvs_cards if isinstance(c, dict)] if isinstance(raw_cvs_cards, list) else []
        )
        fld_cards_copy = (
            [dict(c) for c in raw_fld_cards if isinstance(c, dict)] if isinstance(raw_fld_cards, list) else []
        )
        target_card_idx: int | None = None
        if fresh_canvas is not None and cvs_cards_copy:
            cvs_sel = _select_unambiguous_card_for_vc_backfill_with_reason(
                cvs_cards_copy,
                resolved_voice_clone_id=resolved_voice_clone_id,
                matched_cards=matched_cards,
                vc_source_url=vc_source_url,
                upstream_raw_audio_url=safe_upstream_ref_u,
                extra_ref_urls=(safe_param_ref_u, safe_explicit_ref_u),
                storage=storage,
                node_title=node_title,
                upstream_title=upstream_title_vc,
                other_scope_cards=fld_cards_copy,
            )
            if cvs_sel is not None:
                target_card_idx, cvs_match_reason = cvs_sel
                matched_card_obj = dict(cvs_cards_copy[target_card_idx])
                existing_cvs_vref = str(matched_card_obj.get("voice_reference_audio_url") or "").strip()
                if is_shared_canvas:
                    vc_src_shared_ok = bool(
                        vc_source_url
                        and await _is_valid_backfill_audio_url(
                            vc_source_url,
                            require_shared_canvas_scope=True,
                            target_canvas_ids=(canvas_id,),
                        )
                    )
                    existing_cvs_shared_ok = bool(
                        existing_cvs_vref
                        and await _is_valid_backfill_audio_url(
                            existing_cvs_vref,
                            require_shared_canvas_scope=True,
                            target_canvas_ids=(canvas_id,),
                        )
                    )
                    allow_cvs_backfill = vc_src_shared_ok or existing_cvs_shared_ok
                    can_write_cvs_vref = bool(vc_source_url and vc_src_shared_ok)
                else:
                    allow_cvs_backfill = True
                    can_write_cvs_vref = bool(vc_source_url)

                if allow_cvs_backfill:
                    matched_card_obj["voice_clone_id"] = resolved_voice_clone_id
                    matched_card_obj["voice_model_spec"] = vc_model_spec
                    if can_write_cvs_vref and (cvs_match_reason == "a" or not existing_cvs_vref):
                        matched_card_obj["voice_reference_audio_url"] = vc_source_url
                    matched_card_obj["updated_at"] = datetime.now(UTC).isoformat()
                    cvs_cards_copy[target_card_idx] = matched_card_obj
                    sanitized_backfill_cards = sanitize_character_cards(cvs_cards_copy)
                    fresh_cvs_settings = dict(fresh_canvas.settings or {})
                    fresh_cvs_settings["character_cards"] = sanitized_backfill_cards
                    fresh_canvas.settings = fresh_cvs_settings
                    flag_modified(fresh_canvas, "settings")
                    backfilled_canvas_cards_sse = sanitized_backfill_cards
        if target_card_idx is None and fresh_folder is not None and can_edit_folder and fld_cards_copy:
            fld_sel = _select_unambiguous_card_for_vc_backfill_with_reason(
                fld_cards_copy,
                resolved_voice_clone_id=resolved_voice_clone_id,
                matched_cards=matched_cards,
                vc_source_url=vc_source_url,
                upstream_raw_audio_url=safe_upstream_ref_u,
                extra_ref_urls=(safe_param_ref_u, safe_explicit_ref_u),
                storage=storage,
                node_title=node_title,
                upstream_title=upstream_title_vc,
                other_scope_cards=cvs_cards_copy,
            )
            if fld_sel is not None:
                fld_target_idx, fld_match_reason = fld_sel
                sibling_cids = list(
                    (await db.scalars(select(Canvas.id).where(Canvas.folder_id == fresh_folder.id))).all()
                )
                all_folder_cids = list(dict.fromkeys([canvas_id, *sibling_cids]))
                matched_fld_card = dict(fld_cards_copy[fld_target_idx])
                existing_fld_vref = str(matched_fld_card.get("voice_reference_audio_url") or "").strip()
                if is_shared_folder:
                    vc_src_fld_shared_ok = bool(
                        vc_source_url
                        and await _is_valid_backfill_audio_url(
                            vc_source_url,
                            require_shared_canvas_scope=True,
                            target_canvas_ids=all_folder_cids,
                        )
                    )
                    existing_fld_shared_ok = bool(
                        existing_fld_vref
                        and await _is_valid_backfill_audio_url(
                            existing_fld_vref,
                            require_shared_canvas_scope=True,
                            target_canvas_ids=all_folder_cids,
                        )
                    )
                    allow_fld_backfill = vc_src_fld_shared_ok or existing_fld_shared_ok
                    can_write_fld_vref = bool(vc_source_url and vc_src_fld_shared_ok)
                else:
                    allow_fld_backfill = True
                    can_write_fld_vref = bool(vc_source_url)

                if allow_fld_backfill:
                    matched_fld_card["voice_clone_id"] = resolved_voice_clone_id
                    matched_fld_card["voice_model_spec"] = vc_model_spec
                    if can_write_fld_vref and (fld_match_reason == "a" or not existing_fld_vref):
                        matched_fld_card["voice_reference_audio_url"] = vc_source_url
                    matched_fld_card["updated_at"] = datetime.now(UTC).isoformat()
                    fld_cards_copy[fld_target_idx] = matched_fld_card
                    sanitized_folder_cards = sanitize_character_cards(fld_cards_copy)
                    fresh_fld_settings = dict(fresh_folder.settings or {})
                    fresh_fld_settings["character_cards"] = sanitized_folder_cards
                    fresh_folder.settings = fresh_fld_settings
                    fresh_folder.updated_at = datetime.now(UTC)
                    flag_modified(fresh_folder, "settings")
                    backfilled_folder_cards_sse = (
                        fresh_folder.id,
                        sanitized_folder_cards,
                        all_folder_cids,
                    )
    return backfilled_canvas_cards_sse, backfilled_folder_cards_sse
