"""Undo comments, title, production bible and scoped character card changes."""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.agents.ops.revert_plan import RevertBatch
from app.models.folder import CanvasFolder
from app.services.canvas_access import resolve_folder_access


def _revert_character_cards_diff(
    current_cards: list[dict[str, Any]],
    entry: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    """Perform ID-scoped diff rollback when `card_id` is recorded, preserving concurrent additions.

    Returns `(updated_cards, conflicted)`. Matches strictly by `c_id == card_id` first and refuses
    to clobber or duplicate a different card (`other_id != card_id`) that currently holds the same
    name as `before_card`.
    """
    card_id = str(entry.get("card_id") or "").strip()
    if not card_id:
        return (
            [copy.deepcopy(dict(c)) for c in list(entry.get("before_cards") or []) if isinstance(c, dict)],
            False,
        )

    before_card = entry.get("before_card")
    if isinstance(before_card, dict):
        restored_card = copy.deepcopy(before_card)
        orig_name_low = str(restored_card.get("name") or "").strip().lstrip("@").strip().lower()
        # If a DIFFERENT card currently holds `orig_name`, treat as conflicted to avoid
        # clobbering that card or creating duplicate IDs / duplicate names.
        if orig_name_low:
            for c in current_cards:
                c_id = str(c.get("id") or "").strip()
                c_name_low = str(c.get("name") or "").strip().lstrip("@").strip().lower()
                if c_id != card_id and c_name_low == orig_name_low:
                    return ([copy.deepcopy(dict(x)) for x in current_cards], True)

        updated: list[dict[str, Any]] = []
        replaced = False
        for c in current_cards:
            c_id = str(c.get("id") or "").strip()
            if not replaced and c_id == card_id:
                updated.append(restored_card)
                replaced = True
            else:
                updated.append(copy.deepcopy(dict(c)))
        if not replaced:
            updated.append(restored_card)
        return updated, False

    # `before_card is None` -> card was newly inserted by this op; delete ONLY `card_id`!
    return (
        [copy.deepcopy(dict(c)) for c in current_cards if str(c.get("id") or "").strip() != card_id],
        False,
    )


async def undo_settings(batch: RevertBatch, kind: str, entry: dict[str, Any]) -> None:
    db = batch.db
    canvas = batch.canvas
    clean_actor = batch.actor
    is_pg = batch.is_pg
    if kind == "rename_canvas" and canvas is not None:
        prev_title = str(entry.get("before_title") or "")
        expected_after = str(entry.get("after_title") or "")
        if prev_title and (not expected_after or canvas.title == expected_after):
            canvas.title = prev_title
            batch.reverted_canvas_title = prev_title
            batch.reverted_count += 1

    elif kind == "comment" and canvas is not None:
        cid = str(entry.get("comment_id") or "")
        action = str(entry.get("action") or "")
        c_settings = dict(canvas.settings or {})
        comments = [copy.deepcopy(dict(c)) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)]
        if action == "add":
            comments = [c for c in comments if c.get("id") != cid]
        elif action in ("resolve", "reopen"):
            default_before = True if action == "reopen" else False
            for c in comments:
                if c.get("id") == cid:
                    c["resolved"] = bool(entry.get("before_resolved", default_before))
        elif action == "reply":
            reply_id = str(entry.get("reply_id") or "")
            for c in comments:
                if c.get("id") == cid:
                    if reply_id:
                        c["replies"] = [
                            r
                            for r in list(c.get("replies") or [])
                            if isinstance(r, dict) and str(r.get("id") or "") != reply_id
                        ]
                    c["resolved"] = bool(entry.get("before_resolved", c.get("resolved", False)))
        c_settings["comments"] = comments
        canvas.settings = c_settings
        flag_modified(canvas, "settings")
        batch.reverted_comments = comments
        batch.reverted_count += 1

    elif kind == "upsert_production_bible":
        expected_after_ts = str(entry.get("after_updated_at") or "").strip()
        before_bible = entry.get("before_bible")
        if entry.get("scope") == "folder" and entry.get("folder_id"):
            fld_id = str(entry["folder_id"])
            fld_stmt = select(CanvasFolder).where(CanvasFolder.id == fld_id).execution_options(populate_existing=True)
            if is_pg:
                fld_stmt = fld_stmt.with_for_update()
            fld = await db.scalar(fld_stmt)
            if fld is not None:
                if clean_actor:
                    can_edit_fld, _ = await resolve_folder_access(db, fld, clean_actor)
                    if not can_edit_fld:
                        skip_key = f"production_bible:{fld.id}"
                        if skip_key not in batch.skipped_recorded:
                            batch.skipped_recorded.add(skip_key)
                            batch.skipped.append(
                                {
                                    "node_id": skip_key,
                                    "title": "项目制片圣经",
                                    "reason": "当前无该项目文件夹编辑权限，已跳过",
                                }
                            )
                        batch.has_actor_skipped = True
                        return
                f_settings = dict(fld.settings or {})
                cur_f_bible = f_settings.get("production_bible")
                if before_bible is None and cur_f_bible is None:
                    return
                cur_f_ts = str(cur_f_bible.get("updated_at") or "").strip() if isinstance(cur_f_bible, dict) else ""
                if expected_after_ts and cur_f_ts != expected_after_ts:
                    skip_key = f"production_bible:{fld.id}"
                    if skip_key not in batch.skipped_recorded:
                        batch.skipped_recorded.add(skip_key)
                        batch.skipped.append(
                            {
                                "node_id": skip_key,
                                "title": "项目制片圣经",
                                "reason": "之后被手动修改过，已跳过",
                            }
                        )
                    return
                if isinstance(before_bible, dict):
                    restored_f_bible = copy.deepcopy(before_bible)
                    f_settings["production_bible"] = restored_f_bible
                    batch.reverted_folder_bibles[fld.id] = restored_f_bible
                else:
                    f_settings.pop("production_bible", None)
                    batch.reverted_folder_bibles[fld.id] = None
                fld.settings = f_settings
                flag_modified(fld, "settings")
                batch.reverted_count += 1
        elif canvas is not None:
            c_settings = dict(canvas.settings or {})
            cur_c_bible = c_settings.get("production_bible")
            if before_bible is None and cur_c_bible is None:
                return
            cur_c_ts = str(cur_c_bible.get("updated_at") or "").strip() if isinstance(cur_c_bible, dict) else ""
            if expected_after_ts and cur_c_ts != expected_after_ts:
                skip_key = f"production_bible:{canvas.id}"
                if skip_key not in batch.skipped_recorded:
                    batch.skipped_recorded.add(skip_key)
                    batch.skipped.append(
                        {
                            "node_id": skip_key,
                            "title": "画布制片圣经",
                            "reason": "之后被手动修改过，已跳过",
                        }
                    )
                return
            if isinstance(before_bible, dict):
                restored_bible = copy.deepcopy(before_bible)
                c_settings["production_bible"] = restored_bible
                batch.reverted_bible_val = restored_bible
            else:
                c_settings.pop("production_bible", None)
                batch.reverted_bible_val = None
            canvas.settings = c_settings
            flag_modified(canvas, "settings")
            batch.has_reverted_bible = True
            batch.reverted_count += 1


async def undo_cards(batch: RevertBatch, kind: str, entry: dict[str, Any]) -> None:
    db = batch.db
    canvas = batch.canvas
    clean_actor = batch.actor
    is_pg = batch.is_pg
    if kind in ("upsert_character_card", "delete_character_card"):
        if entry.get("scope") == "folder" and entry.get("folder_id"):
            fld_id = str(entry["folder_id"])
            fld_stmt = select(CanvasFolder).where(CanvasFolder.id == fld_id).execution_options(populate_existing=True)
            if is_pg:
                fld_stmt = fld_stmt.with_for_update()
            fld = await db.scalar(fld_stmt)
            if fld is not None:
                if clean_actor:
                    can_edit_fld, _ = await resolve_folder_access(db, fld, clean_actor)
                    if not can_edit_fld:
                        skip_key = f"character_cards:{fld.id}:{entry.get('card_id') or ''}"
                        if skip_key not in batch.skipped_recorded:
                            batch.skipped_recorded.add(skip_key)
                            batch.skipped.append(
                                {
                                    "node_id": skip_key,
                                    "title": "项目角色卡",
                                    "reason": "当前无该项目文件夹编辑权限，已跳过",
                                }
                            )
                        batch.has_actor_skipped = True
                        return
                f_settings = dict(fld.settings or {})
                cur_f_cards = [dict(c) for c in list(f_settings.get("character_cards") or []) if isinstance(c, dict)]
                expected_card_ts_f = str(entry.get("after_updated_at") or "").strip()
                card_id_f = str(entry.get("card_id") or "").strip()
                if kind == "upsert_character_card" and expected_card_ts_f and card_id_f:
                    cur_match_f = next(
                        (c for c in cur_f_cards if str(c.get("id") or "").strip() == card_id_f),
                        None,
                    )
                    if entry.get("before_card") is None and cur_match_f is None:
                        return
                    cur_ts_f = str(cur_match_f.get("updated_at") or "").strip() if isinstance(cur_match_f, dict) else ""
                    if (cur_match_f is None and isinstance(entry.get("before_card"), dict)) or (
                        cur_match_f is not None and cur_ts_f != expected_card_ts_f
                    ):
                        card_title = str(
                            (cur_match_f or {}).get("name")
                            or (entry.get("before_card") or {}).get("name")
                            or card_id_f
                            or "角色卡"
                        )
                        skip_key = f"character_card:{fld.id}:{card_id_f}"
                        if skip_key not in batch.skipped_recorded:
                            batch.skipped_recorded.add(skip_key)
                            batch.skipped.append(
                                {
                                    "node_id": skip_key,
                                    "title": f"角色卡「{card_title}」",
                                    "reason": "之后被手动修改过，已跳过",
                                }
                            )
                        return
                updated_f_cards, conflicted_f_card = _revert_character_cards_diff(cur_f_cards, entry)
                if conflicted_f_card:
                    card_title = str((entry.get("before_card") or {}).get("name") or entry.get("card_id") or "角色卡")
                    skip_key = f"character_card:{fld.id}:{entry.get('card_id') or card_title}"
                    if skip_key not in batch.skipped_recorded:
                        batch.skipped_recorded.add(skip_key)
                        batch.skipped.append(
                            {
                                "node_id": skip_key,
                                "title": f"角色卡「{card_title}」",
                                "reason": "原角色名已被其他角色卡占用，已跳过",
                            }
                        )
                    return
                f_settings["character_cards"] = updated_f_cards
                fld.settings = f_settings
                flag_modified(fld, "settings")
                batch.reverted_folder_cards[fld.id] = updated_f_cards
                batch.reverted_count += 1
        elif canvas is not None:
            c_settings = dict(canvas.settings or {})
            cur_c_cards = [dict(c) for c in list(c_settings.get("character_cards") or []) if isinstance(c, dict)]
            expected_card_ts_c = str(entry.get("after_updated_at") or "").strip()
            card_id_c = str(entry.get("card_id") or "").strip()
            if kind == "upsert_character_card" and expected_card_ts_c and card_id_c:
                cur_match_c = next(
                    (c for c in cur_c_cards if str(c.get("id") or "").strip() == card_id_c),
                    None,
                )
                if entry.get("before_card") is None and cur_match_c is None:
                    return
                cur_ts_c = str(cur_match_c.get("updated_at") or "").strip() if isinstance(cur_match_c, dict) else ""
                if (cur_match_c is None and isinstance(entry.get("before_card"), dict)) or (
                    cur_match_c is not None and cur_ts_c != expected_card_ts_c
                ):
                    card_title = str(
                        (cur_match_c or {}).get("name")
                        or (entry.get("before_card") or {}).get("name")
                        or card_id_c
                        or "角色卡"
                    )
                    skip_key = f"character_card:{canvas.id}:{card_id_c}"
                    if skip_key not in batch.skipped_recorded:
                        batch.skipped_recorded.add(skip_key)
                        batch.skipped.append(
                            {
                                "node_id": skip_key,
                                "title": f"角色卡「{card_title}」",
                                "reason": "之后被手动修改过，已跳过",
                            }
                        )
                    return
            updated_c_cards, conflicted_c_card = _revert_character_cards_diff(cur_c_cards, entry)
            if conflicted_c_card:
                card_title = str((entry.get("before_card") or {}).get("name") or entry.get("card_id") or "角色卡")
                skip_key = f"character_card:{canvas.id}:{entry.get('card_id') or card_title}"
                if skip_key not in batch.skipped_recorded:
                    batch.skipped_recorded.add(skip_key)
                    batch.skipped.append(
                        {
                            "node_id": skip_key,
                            "title": f"角色卡「{card_title}」",
                            "reason": "原角色名已被其他角色卡占用，已跳过",
                        }
                    )
                return
            c_settings["character_cards"] = updated_c_cards
            canvas.settings = c_settings
            flag_modified(canvas, "settings")
            batch.reverted_canvas_cards = updated_c_cards
            batch.reverted_count += 1
