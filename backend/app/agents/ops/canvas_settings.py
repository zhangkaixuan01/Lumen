"""Transactional canvas operations: canvas settings. The caller owns commit and publication."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.agents.ops.batch_context import BatchContext
from app.agents.ops.library_handlers import (
    handle_upsert_character_card,
)
from app.agents.ops.production_bible import _resolve_bible_presets, _sanitize_production_bible_merge
from app.core.events import CanvasEvent
from app.models.canvas import Canvas


def dispatch_rename_canvas(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    new_title = str(raw_op.get("title") or "").strip()[:200]
    if not new_title:
        batch.results_lines.append(f"#{idx + 1} rename_canvas 失败: 画布标题不能为空")
        return
    prev_title = batch.canvas.title
    batch.canvas.title = new_title
    batch.renamed_canvas_title = new_title
    batch.new_changeset_entries.append({"kind": "rename_canvas", "before_title": prev_title, "after_title": new_title})
    batch.results_lines.append(f"#{idx + 1} 已将画布重命名为「{new_title}」")
    batch.summary_tags.append("重命名画布")


async def dispatch_upsert_production_bible(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    from app.models.folder import CanvasFolder
    from app.services.canvas_access import resolve_folder_access

    raw_pb_scope = str(raw_op.get("scope") or "").strip().lower()
    if raw_pb_scope not in ("", "canvas", "project", "folder"):
        batch.results_lines.append(
            f"#{idx + 1} upsert_production_bible 失败: "
            f"不支持的 scope '{raw_pb_scope}'（仅支持 canvas 或 project/folder）"
        )
        return
    req_pb_scope = raw_pb_scope or "canvas"
    pb_is_folder = False
    pb_folder: CanvasFolder | None = None
    if req_pb_scope in ("project", "folder"):
        if not batch.canvas.folder_id:
            batch.results_lines.append(
                f"#{idx + 1} upsert_production_bible 失败: 当前画布未归属项目文件夹，无法写入项目级创作圣经"
            )
            return
        fld_pb_stmt = (
            select(CanvasFolder)
            .where(CanvasFolder.id == batch.canvas.folder_id)
            .execution_options(populate_existing=True)
        )
        if batch.is_pg:
            fld_pb_stmt = fld_pb_stmt.with_for_update()
        fld_pb_cand = await batch.db.scalar(fld_pb_stmt)
        if fld_pb_cand is None:
            batch.results_lines.append(
                f"#{idx + 1} upsert_production_bible 失败: 项目文件夹不存在，无法写入项目级创作圣经"
            )
            return
        if batch.deps.requester_user_id:
            can_edit_pb_fld, _ = await resolve_folder_access(batch.db, fld_pb_cand, batch.deps.requester_user_id)
        else:
            can_edit_pb_fld = True
        if not can_edit_pb_fld:
            batch.results_lines.append(f"#{idx + 1} upsert_production_bible 拒绝: 无权编辑项目创作圣经")
            return
        pb_is_folder = True
        pb_folder = fld_pb_cand

    if pb_is_folder and pb_folder is not None:
        f_pb_settings = dict(pb_folder.settings or {})
        raw_prev_bible = f_pb_settings.get("production_bible")
    else:
        c_settings = dict(batch.canvas.settings or {})
        raw_prev_bible = c_settings.get("production_bible")
    prev_bible = copy.deepcopy(raw_prev_bible) if isinstance(raw_prev_bible, dict) else None
    pb_only_tid = batch.canvas.team_id if (batch.canvas.space_type == "team" and batch.canvas.team_id) else None

    raw_style_id_arg = raw_op.get("style_id")
    raw_format_id_arg = raw_op.get("format_id")
    pb_overwrite_preset = bool(raw_op.get("overwrite_preset"))
    preset = await _resolve_bible_presets(
        batch.db,
        batch.deps,
        idx=idx,
        raw_style_id_arg=raw_style_id_arg,
        raw_format_id_arg=raw_format_id_arg,
        pb_only_tid=pb_only_tid,
        prev_bible=prev_bible,
        results_lines=batch.results_lines,
    )
    if preset is None:
        return
    pb_preset_fields, pb_new_style_id, pb_new_format_id = preset

    if pb_is_folder and pb_folder is not None:
        merged_bible = _sanitize_production_bible_merge(
            prev_bible,
            raw_op,
            preset_fields=pb_preset_fields,
            new_preset_style_id=pb_new_style_id,
            new_preset_format_id=pb_new_format_id,
            overwrite_preset=pb_overwrite_preset,
        )
        f_pb_settings["production_bible"] = merged_bible
        pb_folder.settings = f_pb_settings
        pb_folder.updated_at = datetime.now(UTC)
        flag_modified(pb_folder, "settings")
        batch.folder_bible_pb_loaded = True
        batch.folder_bible_pb_cache = copy.deepcopy(merged_bible)
        sibling_pb_rows = list(
            (await batch.db.execute(select(Canvas.id, Canvas.settings).where(Canvas.folder_id == pb_folder.id))).all()
        )
        sibling_pb_settings_by_cid: dict[str, Any] = {str(r[0]): r[1] for r in sibling_pb_rows if r[0]}
        from app.agents.character_cards import merge_production_bible

        cur_canvas_pb = (batch.canvas.settings or {}).get("production_bible")
        for cid_pb in list(dict.fromkeys([batch.deps.canvas_id, *sibling_pb_settings_by_cid.keys()])):
            sib_settings = sibling_pb_settings_by_cid.get(cid_pb)
            sib_canvas_pb = (
                cur_canvas_pb
                if cid_pb == batch.deps.canvas_id
                else (sib_settings.get("production_bible") if isinstance(sib_settings, dict) else None)
            )
            eff_pb_payload = merge_production_bible(merged_bible, sib_canvas_pb)
            batch.deferred_sse_events.append(
                (
                    cid_pb,
                    CanvasEvent(
                        type="canvas.settings.updated",
                        canvas_id=cid_pb,
                        run_id=batch.deps.run_id or None,
                        thread_id=batch.deps.thread_id if cid_pb == batch.deps.canvas_id else None,
                        data={
                            "scope": "folder",
                            "folder_id": pb_folder.id,
                            "production_bible": eff_pb_payload,
                            "settings": {"production_bible": eff_pb_payload},
                        },
                    ),
                )
            )
        batch.new_changeset_entries.append(
            {
                "kind": "upsert_production_bible",
                "scope": "folder",
                "folder_id": pb_folder.id,
                "before_bible": prev_bible,
                "after_updated_at": str(merged_bible.get("updated_at") or ""),
            }
        )
        batch.results_lines.append(f"#{idx + 1} 已更新项目级制片圣经（默认画幅 {merged_bible.get('default_ratio')}）")
        batch.summary_tags.append("更新创作圣经")
    else:
        merged_bible = _sanitize_production_bible_merge(
            prev_bible,
            raw_op,
            preset_fields=pb_preset_fields,
            new_preset_style_id=pb_new_style_id,
            new_preset_format_id=pb_new_format_id,
            overwrite_preset=pb_overwrite_preset,
        )
        c_settings["production_bible"] = merged_bible
        batch.canvas.settings = c_settings
        flag_modified(batch.canvas, "settings")
        batch.deferred_sse_events = [
            ev_pair
            for ev_pair in batch.deferred_sse_events
            if not (
                ev_pair[0] == batch.deps.canvas_id
                and ev_pair[1].type == "canvas.settings.updated"
                and (ev_pair[1].data or {}).get("scope") != "folder"
            )
        ]
        from app.agents.character_cards import merge_production_bible

        eff_canvas_pb = merged_bible
        if batch.canvas.folder_id:
            if not batch.folder_bible_pb_loaded:
                batch.folder_bible_pb_loaded = True
                fld_for_pb = await batch.db.get(CanvasFolder, batch.canvas.folder_id)
                if fld_for_pb is not None:
                    raw_f_pb_c = (fld_for_pb.settings or {}).get("production_bible")
                    batch.folder_bible_pb_cache = copy.deepcopy(raw_f_pb_c) if isinstance(raw_f_pb_c, dict) else None
            eff_canvas_pb = (
                merge_production_bible(
                    batch.folder_bible_pb_cache,
                    merged_bible,
                )
                or merged_bible
            )
        batch.deferred_sse_events.append(
            (
                batch.deps.canvas_id,
                CanvasEvent(
                    type="canvas.settings.updated",
                    canvas_id=batch.deps.canvas_id,
                    run_id=batch.deps.run_id or None,
                    thread_id=batch.deps.thread_id,
                    data={
                        "production_bible": eff_canvas_pb,
                        "settings": {"production_bible": eff_canvas_pb},
                    },
                ),
            )
        )
        batch.new_changeset_entries.append(
            {
                "kind": "upsert_production_bible",
                "scope": "canvas",
                "folder_id": None,
                "before_bible": prev_bible,
                "after_updated_at": str(merged_bible.get("updated_at") or ""),
            }
        )
        batch.results_lines.append(
            f"#{idx + 1} 已更新画布制片圣经"
            f"（默认画幅 {eff_canvas_pb.get('default_ratio') or merged_bible.get('default_ratio')}）"
        )
        batch.summary_tags.append("更新创作圣经")


async def dispatch_upsert_character_card(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    prev_cs_len_ucc = len(batch.new_changeset_entries)
    did_touch_cards = await handle_upsert_character_card(
        idx=idx,
        raw_op=raw_op,
        deps=batch.deps,
        db=batch.db,
        canvas=batch.canvas,
        is_pg=batch.is_pg,
        resolve_node=batch.resolve_node,
        touch_node=batch.touch,
        get_accessible_tids=batch.accessible_team_ids,
        results_lines=batch.results_lines,
        summary_tags=batch.summary_tags,
        new_changeset_entries=batch.new_changeset_entries,
        deferred_sse_events=batch.deferred_sse_events,
    )
    if did_touch_cards:
        batch.touched_character_cards = True
        if len(batch.new_changeset_entries) > prev_cs_len_ucc:
            cc_entry = batch.new_changeset_entries[-1]
            cc_id = str(cc_entry.get("card_id") or "").strip()
            if cc_entry.get("kind") == "upsert_character_card" and cc_id:
                now_cc_iso = datetime.now(UTC).isoformat()
                cc_container: Any = batch.canvas
                if cc_entry.get("scope") == "folder" and cc_entry.get("folder_id"):
                    from app.models.folder import CanvasFolder

                    cc_container = await batch.db.get(CanvasFolder, str(cc_entry["folder_id"]))
                if cc_container is not None:
                    cc_settings = dict(cc_container.settings or {})
                    cc_items = [
                        dict(c) if isinstance(c, dict) else c for c in list(cc_settings.get("character_cards") or [])
                    ]
                    stamped_ts = ""
                    for c_item in cc_items:
                        if isinstance(c_item, dict) and str(c_item.get("id") or "").strip() == cc_id:
                            c_item["updated_at"] = now_cc_iso
                            stamped_ts = now_cc_iso
                            break
                    if stamped_ts:
                        cc_settings["character_cards"] = cc_items
                        cc_container.settings = cc_settings
                        flag_modified(cc_container, "settings")
                        cc_entry["after_updated_at"] = stamped_ts
                        for ev_i in range(len(batch.deferred_sse_events) - 1, -1, -1):
                            _, ev_obj = batch.deferred_sse_events[ev_i]
                            if ev_obj.type == "canvas.character_cards.updated" and isinstance(ev_obj.data, dict):
                                ev_scope = str(ev_obj.data.get("scope") or "canvas")
                                if ev_scope == cc_entry.get("scope"):
                                    ev_obj.data["items"] = cc_items
                                    if ev_scope == "canvas":
                                        break
