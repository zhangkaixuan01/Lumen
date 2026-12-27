"""Transactional canvas operations: templates. The caller owns commit and publication."""

from __future__ import annotations

import copy
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String, and_, cast, or_, select
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.character_cards import (
    match_character_cards_in_prompt,
    strip_dangling_voice_clone_model_spec,
)
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import EPHEMERAL_TEMPLATE_PARAM_KEYS
from app.agents.ops.edge_rules import normalize_edge_slot
from app.agents.ops.frame_slots import template_edges_error
from app.agents.ops.library_handlers import (
    _authorize_media_url,
    _enqueue_library_event,
    _is_forbidden_active_media_url,
    _is_non_image_media_url,
    _normalize_template_tags,
)
from app.agents.ops.serializers import (
    MODALITY_BADGES,
    VALID_GROUP_COLORS,
    VALID_MODALITIES,
    _is_template_authorized,
    scrub_cross_user_character_cards,
    scrub_cross_user_output,
    scrub_cross_user_params,
)
from app.agents.ops.spatial import (
    DEFAULT_NODE_H,
    DEFAULT_NODE_W,
    _compute_semantic_position,
    _estimate_node_dimensions,
    _recompute_group_bounds,
    get_node_dimensions,
)
from app.core.canvas_values import _as_str_list, _safe_float
from app.core.events import CanvasEvent
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.library import WorkflowTemplate
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
)


async def dispatch_save_template(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    from app.agents.character_cards import (
        merge_character_cards,
        resolve_character_card_live_urls,
    )
    from app.models.folder import CanvasFolder
    from app.services.library_ops import (
        can_modify_template,
        get_user_team_ids,
        resolve_team_id_for_asset_write,
    )

    overwrite_tpl_id = str(raw_op.get("overwrite_template_id") or raw_op.get("template_id") or "").strip()
    existing_tpl: WorkflowTemplate | None = None
    before_tpl_snap: dict[str, Any] | None = None
    if overwrite_tpl_id:
        existing_tpl = await batch.db.get(WorkflowTemplate, overwrite_tpl_id)
        if existing_tpl is None:
            batch.results_lines.append(f"#{idx + 1} save_template 失败: 未找到要覆写的模板 ({overwrite_tpl_id})")
            return
        accessible_tids_tpl = (
            await get_user_team_ids(batch.db, batch.deps.requester_user_id) if batch.deps.requester_user_id else set()
        )
        if not can_modify_template(
            existing_tpl,
            batch.deps.requester_user_id,
            accessible_team_ids=accessible_tids_tpl,
        ):
            reason_ov = "系统预置模板不可覆写" if existing_tpl.space_type == "public" else "仅模板创建者本人可覆写"
            batch.results_lines.append(f"#{idx + 1} save_template 拒绝: {reason_ov} ({overwrite_tpl_id})")
            return
        before_tpl_snap = {
            "id": existing_tpl.id,
            "user_id": existing_tpl.user_id,
            "space_type": existing_tpl.space_type,
            "name": existing_tpl.name,
            "description": existing_tpl.description,
            "cover_url": existing_tpl.cover_url,
            "graph_data": copy.deepcopy(dict(existing_tpl.graph_data or {})),
        }

    raw_tpl_name = str(raw_op.get("name") or raw_op.get("title") or "").strip()[:120]
    tpl_name = raw_tpl_name or (existing_tpl.name if existing_tpl is not None else "")
    if not tpl_name:
        batch.results_lines.append(f"#{idx + 1} save_template 失败: 模板名称不能为空")
        return
    desc_key = next(
        (k for k in ("description", "desc") if k in raw_op and raw_op.get(k) is not None),
        None,
    )
    if existing_tpl is not None and desc_key is None:
        tpl_desc = existing_tpl.description
    else:
        tpl_desc = str(raw_op.get(desc_key) if desc_key is not None else "").strip()[:500]

    if "tags" in raw_op:
        tpl_tags = _normalize_template_tags(raw_op.get("tags"))
    elif existing_tpl is not None:
        tpl_tags = _normalize_template_tags((existing_tpl.graph_data or {}).get("tags"))
    else:
        tpl_tags = []

    space_key = next(
        (k for k in ("space_type", "space") if k in raw_op and raw_op.get(k) is not None),
        None,
    )
    has_explicit_space = space_key is not None
    req_tpl_team_id = str(raw_op.get("team_id") or "").strip() or None
    eff_tpl_team_id: str | None = None
    if existing_tpl is not None and not has_explicit_space:
        eff_space_type = existing_tpl.space_type
        if eff_space_type == "team":
            if req_tpl_team_id:
                if batch.deps.requester_user_id:
                    try:
                        eff_tpl_team_id = await resolve_team_id_for_asset_write(
                            batch.db,
                            batch.deps.requester_user_id,
                            req_tpl_team_id,
                            fallback_canvas=batch.canvas,
                            raise_http=False,
                        )
                    except ValueError as exc:
                        batch.results_lines.append(f"#{idx + 1} save_template 失败: {exc}")
                        return
                else:
                    eff_tpl_team_id = req_tpl_team_id
            else:
                eff_tpl_team_id = str((existing_tpl.graph_data or {}).get("team_id") or "").strip() or (
                    batch.canvas.team_id if batch.canvas.space_type == "team" else None
                )
    else:
        req_space = str(raw_op.get(space_key) if space_key is not None else "personal").strip().lower()
        if req_space and req_space not in ("personal", "team"):
            batch.results_lines.append(
                f"#{idx + 1} save_template 失败: 不支持的 space_type '{req_space}'（仅支持 personal 或 team）"
            )
            return
        if req_space == "team":
            if batch.deps.requester_user_id:
                try:
                    eff_tpl_team_id = await resolve_team_id_for_asset_write(
                        batch.db,
                        batch.deps.requester_user_id,
                        req_tpl_team_id
                        or (
                            str((existing_tpl.graph_data or {}).get("team_id") or "").strip() or None
                            if existing_tpl is not None
                            else None
                        ),
                        fallback_canvas=batch.canvas,
                        raise_http=False,
                    )
                except ValueError as exc:
                    batch.results_lines.append(f"#{idx + 1} save_template 失败: {exc}")
                    return
            elif batch.canvas.space_type == "team" and batch.canvas.team_id:
                eff_tpl_team_id = batch.canvas.team_id
            else:
                batch.results_lines.append(f"#{idx + 1} save_template 失败: 保存团队模板必须指定有效的所属团队")
                return
            eff_space_type = "team"
        else:
            eff_space_type = "personal"

    raw_targets = _as_str_list(raw_op.get("targets"))
    if not raw_targets:
        raw_targets = _as_str_list(raw_op.get("target") or raw_op.get("group"))
    if not raw_targets and len(batch.deps.selected_node_ids) >= 2:
        raw_targets = list(batch.deps.selected_node_ids)

    collected_nodes: list[CanvasNode] = []
    collected_ids: set[str] = set()
    for tok in raw_targets:
        nd = batch.resolve_node(tok)
        if nd is None or nd.id in collected_ids:
            continue
        collected_ids.add(nd.id)
        collected_nodes.append(nd)
        if is_group_node(nd):
            for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                mnd = batch.by_id.get(str(mid))
                if mnd is not None and mnd.id not in batch.removed_node_ids and mnd.id not in collected_ids:
                    collected_ids.add(mnd.id)
                    collected_nodes.append(mnd)

    if not collected_nodes:
        # Fallback to whole canvas if no targets provided
        for nd in batch.all_nodes:
            if nd.id not in batch.removed_node_ids:
                collected_ids.add(nd.id)
                collected_nodes.append(nd)

    media_subset = [n for n in collected_nodes if not is_group_node(n)]
    if not media_subset:
        batch.results_lines.append(f"#{idx + 1} save_template 失败: 至少需要包含一个有效功能节点")
        return

    min_x = min(float(n.position_x) for n in collected_nodes)
    min_y = min(float(n.position_y) for n in collected_nodes)

    cover_url: str | None = None
    tpl_nodes_data: list[dict[str, Any]] = []
    combined_prompts: list[str] = []

    for nd in collected_nodes:
        is_grp = is_group_node(nd)
        ncfg = copy.deepcopy(dict(nd.config or {}))
        nout = dict(nd.output or {})
        if not is_grp and cover_url is None and nd.node_type in ("image", "video"):
            raw_nd_u = str(nout.get("url") or "").strip()
            cand_cover_urls = (
                [str(nout.get("thumbnail_url") or "").strip(), raw_nd_u]
                if nd.node_type == "image"
                else [
                    str(nout.get("thumbnail_url") or "").strip(),
                    str(nout.get("last_frame_url") or "").strip(),
                ]
            )
            for cand_u in cand_cover_urls:
                if (
                    cand_u
                    and not _is_forbidden_active_media_url(cand_u)
                    and not _is_non_image_media_url(cand_u)
                    and (nd.node_type != "video" or cand_u != raw_nd_u)
                ):
                    cover_url = cand_u
                    break

        ncfg.pop("cloned_from_node_id", None)
        ncfg["locked"] = False
        if is_grp:
            ncfg["member_node_ids"] = [m for m in list(ncfg.get("member_node_ids") or []) if m in collected_ids]
            nw, nh = get_node_dimensions(nd)
            tpl_nodes_data.append(
                {
                    "id": nd.id,
                    "node_type": "text",
                    "title": nd.title,
                    "dx": round(float(nd.position_x) - min_x, 1),
                    "dy": round(float(nd.position_y) - min_y, 1),
                    "width": nw,
                    "height": nh,
                    "is_group": True,
                    "config": ncfg,
                }
            )
        else:
            ncfg.pop("ark_asset_id", None)
            if isinstance(ncfg.get("stacked_node_ids"), list):
                ncfg["stacked_node_ids"] = [str(x) for x in ncfg["stacked_node_ids"] if str(x) in collected_ids]
            if isinstance(ncfg.get("playlist_clips"), list):
                cleaned_tpl_clips: list[Any] = []
                for clip in ncfg["playlist_clips"]:
                    if isinstance(clip, dict):
                        clip_copy = dict(clip)
                        if str(clip_copy.get("source_node_id") or "") not in collected_ids:
                            clip_copy.pop("source_node_id", None)
                        cleaned_tpl_clips.append(clip_copy)
                    else:
                        cleaned_tpl_clips.append(clip)
                ncfg["playlist_clips"] = cleaned_tpl_clips
            nparams = scrub_cross_user_params(
                dict(ncfg.get("params") or {}),
                strip_personal_voice_clone_urls=(eff_space_type != "personal"),
            )
            for ek in EPHEMERAL_TEMPLATE_PARAM_KEYS:
                nparams.pop(ek, None)
            ncfg["params"] = nparams
            prompt_s = str(ncfg.get("prompt") or "")
            if prompt_s:
                combined_prompts.append(prompt_s)

            clean_out: dict[str, Any] = {}
            if nd.node_type == "text" and str(nout.get("text") or "").strip():
                txt_val = str(nout["text"])
                clean_out["text"] = txt_val
                clean_out["mime_type"] = str(nout.get("mime_type") or "text/markdown")
                combined_prompts.append(txt_val)

            nw, nh = get_node_dimensions(nd)
            tpl_nodes_data.append(
                {
                    "id": nd.id,
                    "node_type": nd.node_type,
                    "title": nd.title,
                    "dx": round(float(nd.position_x) - min_x, 1),
                    "dy": round(float(nd.position_y) - min_y, 1),
                    "width": nw,
                    "height": nh,
                    "prompt": prompt_s,
                    "model": ncfg.get("model"),
                    "params": nparams,
                    "config": ncfg,
                    **({"output": clean_out} if clean_out else {}),
                }
            )

    tpl_edges_data: list[dict[str, Any]] = []
    for e in batch.all_edges:
        if (
            e.id not in batch.removed_edge_ids
            and e.source_node_id in collected_ids
            and e.target_node_id in collected_ids
        ):
            tpl_edges_data.append(
                {
                    "source": e.source_node_id,
                    "target": e.target_node_id,
                    "source_handle": e.source_handle,
                    "target_handle": e.target_handle,
                    "edge_meta": copy.deepcopy(dict(e.edge_meta or {})),
                }
            )

    # Snapshot referenced `@Character` cards into `graph_data["character_cards"]`
    folder_cards: list[dict[str, Any]] = []
    if batch.canvas.folder_id:
        fld = await batch.db.get(CanvasFolder, batch.canvas.folder_id)
        if fld is not None:
            folder_cards = list((fld.settings or {}).get("character_cards") or [])
    canvas_cards = list((batch.canvas.settings or {}).get("character_cards") or [])
    all_avail_cards = merge_character_cards(folder_cards, canvas_cards)
    full_prompt_blob = "\n".join(combined_prompts)
    bundled_cards: list[dict[str, Any]] = []
    if all_avail_cards and full_prompt_blob:
        matched = match_character_cards_in_prompt(full_prompt_blob, all_avail_cards)
        matched_ids = {str(c.get("id") or "") for c in matched}
        for card in all_avail_cards:
            cname = str(card.get("name") or "").strip()
            if str(card.get("id") or "") in matched_ids or (cname and f"@{cname}" in full_prompt_blob):
                card_copy = {k: v for k, v in copy.deepcopy(card).items() if not str(k).startswith("_")}
                live_urls = await resolve_character_card_live_urls(batch.db, batch.canvas.id, card_copy)
                if live_urls:
                    card_copy["reference_image_urls"] = live_urls
                    if not card_copy.get("avatar_url"):
                        card_copy["avatar_url"] = live_urls[0]
                card_copy["source_node_ids"] = []
                if eff_space_type != "personal":
                    card_copy = scrub_cross_user_character_cards(
                        [card_copy],
                        strip_personal_voice_clone_urls=True,
                    )[0]
                bundled_cards.append(card_copy)

    graph_data: dict[str, Any] = {
        "nodes": tpl_nodes_data,
        "edges": tpl_edges_data,
        "source_canvas_id": batch.deps.canvas_id,
    }
    if error := template_edges_error(graph_data):
        batch.results_lines.append(f"#{idx + 1} save_template 失败: {error}")
        return
    if eff_space_type == "team" and eff_tpl_team_id:
        graph_data["team_id"] = eff_tpl_team_id
    if tpl_tags:
        graph_data["tags"] = tpl_tags
    if bundled_cards:
        graph_data["character_cards"] = bundled_cards

    char_note = f"，打包角色卡 {len(bundled_cards)} 张" if bundled_cards else ""
    tag_note = f"，标签：{'、'.join(tpl_tags)}" if tpl_tags else ""
    if existing_tpl is not None and before_tpl_snap is not None:
        existing_tpl.name = tpl_name
        existing_tpl.description = tpl_desc
        existing_tpl.space_type = eff_space_type
        if cover_url is not None:
            existing_tpl.cover_url = cover_url
        existing_tpl.graph_data = graph_data
        flag_modified(existing_tpl, "graph_data")
        existing_tpl.updated_at = datetime.now(UTC)
        batch.new_changeset_entries.append(
            {
                "kind": "update_template",
                "template_id": existing_tpl.id,
                "before_template": before_tpl_snap,
                "after_updated_at": (existing_tpl.updated_at.isoformat() if existing_tpl.updated_at else ""),
            }
        )
        _enqueue_library_event(
            batch.deferred_sse_events,
            event_type="library.templates.updated",
            deps=batch.deps,
            space_type=eff_space_type,
            data={"action": "update", "template_id": existing_tpl.id},
        )
        batch.results_lines.append(
            f"#{idx + 1} 已覆写更新工作流模板「{tpl_name}」({existing_tpl.id}，"
            f"节点 {len(media_subset)} 个、连线 {len(tpl_edges_data)} 条{char_note}{tag_note})"
        )
        batch.summary_tags.append("更新模板")
    else:
        new_tpl = WorkflowTemplate(
            id=generate_id("tpl"),
            user_id=batch.deps.requester_user_id or batch.canvas.user_id,
            space_type=eff_space_type,
            name=tpl_name,
            description=tpl_desc,
            cover_url=cover_url,
            graph_data=graph_data,
        )
        batch.db.add(new_tpl)
        batch.new_changeset_entries.append(
            {
                "kind": "save_template",
                "template_id": new_tpl.id,
                "name": tpl_name,
            }
        )
        _enqueue_library_event(
            batch.deferred_sse_events,
            event_type="library.templates.updated",
            deps=batch.deps,
            space_type=eff_space_type,
            data={"action": "create", "template_id": new_tpl.id},
        )
        batch.results_lines.append(
            f"#{idx + 1} 已保存工作流模板「{tpl_name}」({new_tpl.id}，"
            f"节点 {len(media_subset)} 个、连线 {len(tpl_edges_data)} 条{char_note}{tag_note})"
        )
        batch.summary_tags.append("保存模板")


async def dispatch_apply_template(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    from app.agents.character_cards import (
        MAX_CHARACTER_CARDS,
        sanitize_character_cards,
    )
    from app.agents.context import score_search_relevance

    tpl_id = str(raw_op.get("template_id") or "").strip()
    tpl_query = str(raw_op.get("query") or "").strip()
    accessible_tids = await batch.accessible_team_ids()
    tpl: WorkflowTemplate | None = None
    if tpl_id:
        cand = await batch.db.get(WorkflowTemplate, tpl_id)
        if cand is not None and _is_template_authorized(
            cand,
            canvas=batch.canvas,
            requester_user_id=batch.deps.requester_user_id,
            accessible_team_ids=accessible_tids,
        ):
            tpl = cand
    if tpl is None and tpl_query:
        req_uid_tpl = str(batch.deps.requester_user_id or "").strip()
        tpl_clauses: list[Any] = [WorkflowTemplate.space_type == "public"]
        if req_uid_tpl:
            tpl_clauses.append(WorkflowTemplate.user_id == req_uid_tpl)
        elif batch.canvas.user_id:
            tpl_clauses.append(WorkflowTemplate.user_id == batch.canvas.user_id)
        eff_tids_tpl = set(accessible_tids or ())
        if batch.canvas.space_type == "team" and batch.canvas.team_id:
            eff_tids_tpl.add(str(batch.canvas.team_id))
        if eff_tids_tpl:
            tid_strs = [str(tid) for tid in eff_tids_tpl if tid]
            if batch.is_pg:
                tpl_clauses.append(
                    and_(
                        WorkflowTemplate.space_type == "team",
                        or_(
                            WorkflowTemplate.graph_data.op("->>")("team_id").is_(None),
                            WorkflowTemplate.graph_data.op("->>")("team_id").in_(tid_strs),
                        ),
                    )
                )
            else:
                sq_team_sub = [
                    ~cast(WorkflowTemplate.graph_data, String).contains('"team_id"'),
                    cast(WorkflowTemplate.graph_data, String).contains('"team_id": null'),
                    cast(WorkflowTemplate.graph_data, String).contains('"team_id":null'),
                    *[cast(WorkflowTemplate.graph_data, String).contains(t_s) for t_s in tid_strs],
                ]
                tpl_clauses.append(and_(WorkflowTemplate.space_type == "team", or_(*sq_team_sub)))
        elif batch.canvas.space_type == "team" and not batch.canvas.team_id and batch.canvas.user_id:
            tpl_clauses.append(
                and_(
                    WorkflowTemplate.space_type == "team",
                    WorkflowTemplate.user_id == batch.canvas.user_id,
                )
            )
        candidates = list(
            (
                await batch.db.scalars(
                    select(WorkflowTemplate)
                    .where(or_(*tpl_clauses))
                    .order_by(WorkflowTemplate.created_at.desc())
                    .limit(100)
                )
            ).all()
        )
        best_tpl_score = 0
        for cand_t in candidates:
            if not _is_template_authorized(
                cand_t,
                canvas=batch.canvas,
                requester_user_id=batch.deps.requester_user_id,
                accessible_team_ids=accessible_tids,
            ):
                continue
            cand_gdata = dict(cand_t.graph_data or {}) if isinstance(cand_t.graph_data, dict) else {}
            tpl_node_prompts = " ".join(
                f"{nd_i.get('title', '')} {nd_i.get('prompt', '')} "
                + (str((nd_i.get("config") or {}).get("prompt", "")) if isinstance(nd_i.get("config"), dict) else "")
                for nd_i in list(cand_gdata.get("nodes") or [])
                if isinstance(nd_i, dict)
            )
            tpl_blob = f"{cand_t.name or ''} {cand_t.description or ''} {tpl_node_prompts}"
            rel_sc = score_search_relevance(tpl_query, tpl_blob, title_text=cand_t.name or "")
            if rel_sc > best_tpl_score:
                best_tpl_score = rel_sc
                tpl = cand_t
    if tpl is None:
        batch.results_lines.append(f"#{idx + 1} apply_template 失败: 未找到匹配的可用工作流模板")
        return
    gdata = dict(tpl.graph_data or {})
    if error := template_edges_error(gdata):
        batch.results_lines.append(f"#{idx + 1} apply_template 失败: {error}")
        return
    raw_tpl_nodes = [n for n in list(gdata.get("nodes") or []) if isinstance(n, dict)]
    tpl_bible_default_ratio = await batch.get_bible_default_ratio()
    span_boxes: list[tuple[float, float, float, float]] = []
    for stn in raw_tpl_nodes:
        stcfg = dict(stn.get("config") or {})
        s_is_grp = bool(stcfg.get("is_group") or stn.get("is_group"))
        s_mod = str(stn.get("node_type") or stn.get("modality") or "text").strip().lower()
        if s_mod not in VALID_MODALITIES:
            s_mod = "text"
        sdx = _safe_float(
            stn.get("dx") if stn.get("dx") is not None else stn.get("position_x", 0.0),
            0.0,
        )
        sdy = _safe_float(
            stn.get("dy") if stn.get("dy") is not None else stn.get("position_y", 0.0),
            0.0,
        )
        if s_is_grp:
            sw = _safe_float(stn.get("width"), 420.0) if stn.get("width") is not None else 420.0
            sh = _safe_float(stn.get("height"), 320.0) if stn.get("height") is not None else 320.0
        else:
            s_params = dict(stcfg.get("params") or {})
            if isinstance(stn.get("params"), dict):
                s_params.update(stn["params"])
            s_out = stn.get("output") if isinstance(stn.get("output"), dict) else {}
            s_text = str(stn.get("text") or s_out.get("text") or "")
            sew, seh = _estimate_node_dimensions(s_mod, s_params, s_text, default_ratio=tpl_bible_default_ratio)
            sw = _safe_float(stn.get("width"), sew) if stn.get("width") is not None else sew
            sh = _safe_float(stn.get("height"), seh) if stn.get("height") is not None else seh
        span_boxes.append((sdx, sdy, sw, sh))

    if span_boxes:
        min_dx = min(b[0] for b in span_boxes)
        min_dy = min(b[1] for b in span_boxes)
        max_rx = max(b[0] + b[2] for b in span_boxes)
        max_by = max(b[1] + b[3] for b in span_boxes)
        tpl_span_w = max(DEFAULT_NODE_W, max_rx - min_dx)
        tpl_span_h = max(DEFAULT_NODE_H, max_by - min_dy)
    else:
        min_dx, min_dy = 0.0, 0.0
        tpl_span_w, tpl_span_h = DEFAULT_NODE_W, DEFAULT_NODE_H

    ox, oy = _compute_semantic_position(
        placement="in_view",
        anchor_node=None,
        nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
        selected_ids=batch.deps.selected_node_ids,
        point_anchor=batch.deps.point_anchor,
        viewport_rect=batch.deps.viewport_rect,
        node_w=tpl_span_w,
        node_h=tpl_span_h,
    )
    tpl_id_map: dict[str, CanvasNode] = {}
    tpl_groups: list[CanvasNode] = []
    created_nodes: list[CanvasNode] = []
    created_media_nodes: list[CanvasNode] = []
    created_alias_pairs: list[str] = []

    is_cross_user_or_team_tpl = bool(
        tpl.space_type in ("team", "public")
        or not batch.deps.requester_user_id
        or not tpl.user_id
        or str(tpl.user_id) != str(batch.deps.requester_user_id)
    )
    should_strip_tpl_personal_vc_urls = bool(
        is_cross_user_or_team_tpl or getattr(batch.canvas, "space_type", "personal") != "personal"
    )

    for tn in raw_tpl_nodes:
        tcfg = dict(tn.get("config") or {})
        tcfg.pop("cloned_from_node_id", None)
        if should_strip_tpl_personal_vc_urls:
            tcfg.pop("ark_asset_id", None)
        is_grp = bool(tcfg.get("is_group") or tn.get("is_group"))
        mod = str(tn.get("node_type") or tn.get("modality") or "text").strip().lower()
        if mod not in VALID_MODALITIES:
            mod = "text"
        badge = MODALITY_BADGES[mod]
        if is_grp:
            raw_gcolor = (
                str(
                    tn.get("group_color") if tn.get("group_color") is not None else (tcfg.get("group_color") or "slate")
                )
                .strip()
                .lower()
            )
            if raw_gcolor not in VALID_GROUP_COLORS:
                raw_gcolor = "slate"
            nd_cfg: dict[str, Any] = {
                **tcfg,
                "is_group": True,
                "group_color": raw_gcolor,
                "locked": False,
            }
        else:
            merged_params = dict(tcfg.get("params") or {})
            if isinstance(tn.get("params"), dict):
                merged_params.update(tn["params"])
            # Strip stale source-canvas ephemeral URLs & cross-user private bindings (`#21` / `[P0-8]`)
            for ek in EPHEMERAL_TEMPLATE_PARAM_KEYS:
                merged_params.pop(ek, None)
            if should_strip_tpl_personal_vc_urls:
                merged_params = scrub_cross_user_params(
                    merged_params,
                    strip_personal_voice_clone_urls=should_strip_tpl_personal_vc_urls,
                )
            prompt_val = str(tn["prompt"]) if tn.get("prompt") is not None else str(tcfg.get("prompt") or "")
            card_color_val = tn.get("card_color") if tn.get("card_color") is not None else tcfg.get("card_color")
            model_val = tn.get("model") if tn.get("model") is not None else tcfg.get("model")
            nd_cfg = {
                **tcfg,
                "prompt": prompt_val,
                "params": merged_params,
                "card_color": str(card_color_val) if card_color_val else None,
                "locked": False,
                "agent_name": tcfg.get("agent_name") or badge["name"],
                "agent_color": tcfg.get("agent_color") or badge["color"],
                "agent_role": tcfg.get("agent_role") or badge["role_label"],
            }
            if model_val is not None:
                nd_cfg["model"] = str(model_val) or None

        nd_out: dict[str, Any] = (
            (
                scrub_cross_user_output(dict(tn.get("output") or {}))
                if should_strip_tpl_personal_vc_urls
                else dict(tn.get("output") or {})
            )
            if not is_grp
            else {}
        )
        if not is_grp:
            for stale_out_k in (
                "url",
                "thumbnail_url",
                "object_key",
                "asset_id",
                "first_frame_url",
                "last_frame_url",
                "spawned_subtitle_node_id",
                "spawned_layer_node_ids",
                "spawned_layer_edge_ids",
                "spawned_audio_derived_node_ids",
                "spawned_audio_derived_edge_ids",
                "dubbed_video_url",
                "dubbed_video_error",
                "partial_stem_errors",
                "versions",
                "active_version",
                "media_caption",
                "media_caption_url",
                "media_caption_source",
            ):
                nd_out.pop(stale_out_k, None)
        top_url = str(tn.get("url") or "").strip()
        top_text = str(tn.get("text") or "").strip()
        if not is_grp:
            if top_url and not str(nd_out.get("url") or "").strip():
                from app.storage.base import _is_public_http_url

                top_url_allowed = False
                if is_internal_storage_url(top_url, batch.deps.storage):
                    top_key = extract_storage_object_key(top_url, storage=batch.deps.storage)
                    if top_key:
                        top_url_allowed = await is_storage_object_key_authorized(
                            top_key,
                            db=batch.db,
                            requester_user_id=batch.deps.requester_user_id,
                            canvas_id=batch.deps.canvas_id,
                            allow_unauthenticated_same_canvas=(batch.deps.requester_user_id is None),
                        )
                elif _is_public_http_url(top_url):
                    top_url_allowed = True
                if top_url_allowed:
                    nd_out["url"] = top_url
                    raw_top_thumb = str(tn.get("thumbnail_url") or "").strip()
                    thumb_ok = False
                    if raw_top_thumb:
                        if is_internal_storage_url(raw_top_thumb, batch.deps.storage):
                            tk = extract_storage_object_key(raw_top_thumb, storage=batch.deps.storage)
                            if tk:
                                thumb_ok = await is_storage_object_key_authorized(
                                    tk,
                                    db=batch.db,
                                    requester_user_id=batch.deps.requester_user_id,
                                    canvas_id=batch.deps.canvas_id,
                                    allow_unauthenticated_same_canvas=(batch.deps.requester_user_id is None),
                                )
                        elif _is_public_http_url(raw_top_thumb):
                            thumb_ok = True
                    nd_out.setdefault("thumbnail_url", raw_top_thumb if thumb_ok else top_url)
            if top_text and not str(nd_out.get("text") or "").strip():
                nd_out["text"] = top_text
                if mod == "text":
                    nd_out.setdefault("mime_type", "text/markdown")
        has_seed_output = bool(
            not is_grp and (str(nd_out.get("url") or "").strip() or str(nd_out.get("text") or "").strip())
        )
        if has_seed_output and not nd_out.get("versions"):
            ver_entry: dict[str, Any] = {
                "version": 1,
                "prompt": str(nd_cfg.get("prompt") or tn.get("title") or mod),
                "created_at": datetime.now(UTC).isoformat(),
            }
            if nd_out.get("url"):
                ver_entry["url"] = nd_out["url"]
            if nd_out.get("text"):
                ver_entry["text"] = nd_out["text"]
            nd_out["active_version"] = 1
            nd_out["versions"] = [ver_entry]
        nd_status = "done" if has_seed_output else "idle"
        nd_summary = str(tn.get("summary") or "")
        if not is_grp and not nd_summary and has_seed_output:
            if nd_out.get("text"):
                nd_summary = str(nd_out["text"]).replace("\n", " ")[:110]
            elif nd_cfg.get("prompt"):
                nd_summary = str(nd_cfg["prompt"]).replace("\n", " ")[:110]

        dx_raw = tn.get("dx") if tn.get("dx") is not None else tn.get("position_x", 0.0)
        dy_raw = tn.get("dy") if tn.get("dy") is not None else tn.get("position_y", 0.0)
        if is_grp:
            nd_w = _safe_float(tn.get("width"), 420.0) if tn.get("width") is not None else 420.0
            nd_h = _safe_float(tn.get("height"), 320.0) if tn.get("height") is not None else 320.0
        else:
            est_w, est_h = _estimate_node_dimensions(
                mod,
                nd_cfg.get("params") if isinstance(nd_cfg.get("params"), dict) else None,
                str(nd_out.get("text") or ""),
                default_ratio=tpl_bible_default_ratio,
            )
            nd_w = _safe_float(tn.get("width"), est_w) if tn.get("width") is not None else est_w
            nd_h = _safe_float(tn.get("height"), est_h) if tn.get("height") is not None else est_h
        nd = CanvasNode(
            id=generate_id("nod_grp" if is_grp else "nod"),
            canvas_id=batch.deps.canvas_id,
            node_type=mod,
            title=str(tn.get("title") or ("新建组" if is_grp else mod)),
            status=nd_status,
            execution_mode="agent",
            position_x=round(ox + (_safe_float(dx_raw, 0.0) - min_dx), 1),
            position_y=round(oy + (_safe_float(dy_raw, 0.0) - min_dy), 1),
            width=nd_w,
            height=nd_h,
            config=nd_cfg,
            output=nd_out,
            summary=nd_summary,
            version=1,
        )
        batch.db.add(nd)
        batch.all_nodes.append(nd)
        batch.by_id[nd.id] = nd
        batch.created_node_ids.add(nd.id)
        al = batch.deps.aliases.register_node(nd)
        batch.upserted_nodes[nd.id] = nd
        batch.touch(nd.id)
        created_nodes.append(nd)
        if is_grp:
            tpl_groups.append(nd)
        else:
            created_media_nodes.append(nd)
            created_alias_pairs.append(f"{al} ->「{nd.title}」")
        old_id = str(tn.get("key") or tn.get("id") or "")
        if old_id:
            tpl_id_map[old_id] = nd
        batch.new_changeset_entries.append(
            {
                "kind": "create_group" if is_grp else "create_node",
                "node_id": nd.id,
                "title": nd.title,
            }
        )

    if created_nodes:
        from app.services.timeline_spec import remap_timeline_node_ids

        tpl_str_id_map = {str(old_k): mapped_nd.id for old_k, mapped_nd in tpl_id_map.items()}
        for c_nd in created_nodes:
            c_cfg = dict(c_nd.config or {})
            cfg_mutated = False
            if isinstance(c_cfg.get("timeline_spec"), dict):
                c_cfg["timeline_spec"] = remap_timeline_node_ids(c_cfg["timeline_spec"], tpl_str_id_map)
                cfg_mutated = True
            if isinstance(c_cfg.get("stacked_node_ids"), list):
                c_cfg["stacked_node_ids"] = [
                    tpl_str_id_map[str(x)] for x in c_cfg["stacked_node_ids"] if str(x) in tpl_str_id_map
                ]
                cfg_mutated = True
            if isinstance(c_cfg.get("playlist_clips"), list):
                remapped_tpl_clips: list[Any] = []
                for clip in c_cfg["playlist_clips"]:
                    if isinstance(clip, dict):
                        clip_copy = dict(clip)
                        raw_clip_snid = str(clip_copy.get("source_node_id") or "").strip()
                        if raw_clip_snid and raw_clip_snid in tpl_str_id_map:
                            clip_copy["source_node_id"] = tpl_str_id_map[raw_clip_snid]
                        else:
                            clip_copy.pop("source_node_id", None)
                        remapped_tpl_clips.append(clip_copy)
                    else:
                        remapped_tpl_clips.append(clip)
                c_cfg["playlist_clips"] = remapped_tpl_clips
                cfg_mutated = True
            if cfg_mutated:
                c_nd.config = c_cfg
                flag_modified(c_nd, "config")

    for grp_nd in tpl_groups:
        gcfg = dict(grp_nd.config or {})
        old_mids = list(gcfg.get("member_node_ids") or [])
        gcfg["member_node_ids"] = [tpl_id_map[m].id for m in old_mids if m in tpl_id_map]
        grp_nd.config = gcfg
        flag_modified(grp_nd, "config")
        pushed_tpl = _recompute_group_bounds(
            grp_nd,
            batch.by_id,
            push_apart=True,
            removed_ids=batch.removed_node_ids,
            on_before_push=batch.record_pushed_entity_before_once,
            is_new_group=True,
        )
        for pnd in pushed_tpl:
            batch.upserted_nodes[pnd.id] = pnd

    raw_grp_title = (
        str(gdata.get("group_title") or tpl.name or "新建组").strip()[:120]
        if gdata.get("wrap_group") is not False
        else ""
    )
    wrap_grp: CanvasNode | None = None
    if raw_grp_title and not tpl_groups and created_media_nodes:
        g_color = str(gdata.get("group_color") or "slate").strip().lower()
        if g_color not in VALID_GROUP_COLORS:
            g_color = "slate"
        wrap_grp = CanvasNode(
            id=generate_id("nod_grp"),
            canvas_id=batch.deps.canvas_id,
            node_type="text",
            title=raw_grp_title,
            status="idle",
            execution_mode="agent",
            position_x=0.0,
            position_y=0.0,
            width=420.0,
            height=320.0,
            config={
                "is_group": True,
                "group_color": g_color,
                "member_node_ids": [m.id for m in created_media_nodes],
            },
            output={},
            summary="",
            version=1,
        )
        batch.db.add(wrap_grp)
        batch.all_nodes.append(wrap_grp)
        batch.by_id[wrap_grp.id] = wrap_grp
        batch.created_node_ids.add(wrap_grp.id)
        w_al = batch.deps.aliases.register_node(wrap_grp)
        pushed_w = _recompute_group_bounds(
            wrap_grp,
            batch.by_id,
            push_apart=True,
            removed_ids=batch.removed_node_ids,
            on_before_push=batch.record_pushed_entity_before_once,
            is_new_group=True,
        )
        batch.upserted_nodes[wrap_grp.id] = wrap_grp
        for pnd in pushed_w:
            batch.upserted_nodes[pnd.id] = pnd
        batch.touch(wrap_grp.id)
        created_alias_pairs.insert(0, f"{w_al} ->「{wrap_grp.title}」(分组)")
        batch.new_changeset_entries.append({"kind": "create_group", "node_id": wrap_grp.id, "title": wrap_grp.title})

    for te in list(gdata.get("edges") or []):
        if not isinstance(te, dict):
            continue
        s_nd = tpl_id_map.get(str(te.get("source") or te.get("source_node_id") or ""))
        d_nd = tpl_id_map.get(str(te.get("target") or te.get("target_node_id") or ""))
        if s_nd and d_nd and s_nd.id != d_nd.id:
            te_meta = dict(te.get("edge_meta") or {})
            raw_te_slot = te.get("slot") or te_meta.get("slot")
            norm_te_slot, _ = normalize_edge_slot(raw_te_slot)
            if norm_te_slot:
                te_meta["slot"] = norm_te_slot
            else:
                te_meta.pop("slot", None)
            ed = CanvasEdge(
                id=generate_id("edg"),
                canvas_id=batch.deps.canvas_id,
                source_node_id=s_nd.id,
                target_node_id=d_nd.id,
                source_handle=te.get("source_handle"),
                target_handle=te.get("target_handle"),
                edge_meta=te_meta,
            )
            batch.db.add(ed)
            batch.all_edges.append(ed)
            batch.edge_by_id[ed.id] = ed
            batch.upserted_edges[ed.id] = ed
            batch.new_changeset_entries.append({"kind": "create_edge", "edge_id": ed.id})

    # Merge bundled `@Character` cards if missing on current canvas (`#21`)
    raw_bundled_cards = list(gdata.get("character_cards") or [])
    merged_bundled_count = 0
    skipped_bundled_cap = 0
    if raw_bundled_cards:
        from app.services.canvas_access import has_canvas_access

        c_settings = dict(batch.canvas.settings or {})
        cur_cards = [
            copy.deepcopy(dict(c)) for c in list(c_settings.get("character_cards") or []) if isinstance(c, dict)
        ]
        existing_names = {
            re.sub(r"\s+", " ", str(c.get("name") or "").strip()).lstrip("@").strip()[:48].lower() for c in cur_cards
        }
        strip_foreign_ark = bool(
            not batch.deps.requester_user_id or not tpl.user_id or str(tpl.user_id) != str(batch.deps.requester_user_id)
        )
        auth_tpl_src_cid: str | None = None
        src_cid_tpl = str(gdata.get("source_canvas_id") or "").strip() or None
        if src_cid_tpl and src_cid_tpl != batch.deps.canvas_id and batch.deps.requester_user_id:
            src_cvs_tpl = await batch.db.get(Canvas, src_cid_tpl)
            if src_cvs_tpl is not None and await has_canvas_access(batch.db, src_cvs_tpl, batch.deps.requester_user_id):
                auth_tpl_src_cid = src_cid_tpl

        async def _authorize_bundled_card_url(
            cand_u: str,
            _src_cid: str | None = auth_tpl_src_cid,
        ) -> bool:
            if not cand_u or _is_non_image_media_url(cand_u):
                return False
            ok_u, _ = await _authorize_media_url(
                cand_u,
                deps=batch.deps,
                db=batch.db,
                allow_unauthenticated_same_canvas=(batch.deps.requester_user_id is None),
            )
            if ok_u:
                return True
            if _src_cid:
                ok_src, _ = await _authorize_media_url(
                    cand_u,
                    deps=batch.deps,
                    db=batch.db,
                    allow_unauthenticated_same_canvas=False,
                    canvas_id_override=_src_cid,
                )
                return ok_src
            return False

        cards_to_add: list[dict[str, Any]] = []
        for bc in raw_bundled_cards:
            if not isinstance(bc, dict):
                continue
            bname = re.sub(r"\s+", " ", str(bc.get("name") or "").strip()).lstrip("@").strip()[:48]
            if bname and bname.lower() not in existing_names:
                bc_copy = {k: v for k, v in copy.deepcopy(bc).items() if not str(k).startswith("_")}
                bc_copy["id"] = generate_id("chr")
                bc_copy["updated_at"] = datetime.now(UTC).isoformat()
                bc_copy["source_node_ids"] = []
                if strip_foreign_ark or should_strip_tpl_personal_vc_urls:
                    bc_copy = scrub_cross_user_character_cards(
                        [bc_copy],
                        strip_personal_voice_clone_urls=should_strip_tpl_personal_vc_urls,
                    )[0]
                valid_refs: list[str] = []
                for ru in _as_str_list(bc_copy.get("reference_image_urls")):
                    clean_ru = ru.strip()
                    if clean_ru and clean_ru not in valid_refs and await _authorize_bundled_card_url(clean_ru):
                        valid_refs.append(clean_ru)
                bc_copy["reference_image_urls"] = valid_refs
                raw_av = str(bc_copy.get("avatar_url") or "").strip()
                valid_av = raw_av if (raw_av and await _authorize_bundled_card_url(raw_av)) else None
                bc_copy["avatar_url"] = valid_av or (valid_refs[0] if valid_refs else None)
                raw_vref_bc = str(bc_copy.get("voice_reference_audio_url") or "").strip()
                if raw_vref_bc:
                    ok_vref, _ = await _authorize_media_url(
                        raw_vref_bc,
                        deps=batch.deps,
                        db=batch.db,
                        allow_unauthenticated_same_canvas=(batch.deps.requester_user_id is None),
                    )
                    if not ok_vref and auth_tpl_src_cid:
                        ok_vref, _ = await _authorize_media_url(
                            raw_vref_bc,
                            deps=batch.deps,
                            db=batch.db,
                            allow_unauthenticated_same_canvas=False,
                            canvas_id_override=auth_tpl_src_cid,
                        )
                    if not ok_vref:
                        bc_copy.pop("voice_reference_audio_url", None)
                strip_dangling_voice_clone_model_spec(bc_copy)
                bc_copy["updated_at"] = datetime.now(UTC).isoformat()
                cards_to_add.append(bc_copy)
                existing_names.add(bname.lower())

        remaining_cap = max(0, MAX_CHARACTER_CARDS - len(cur_cards))
        if len(cards_to_add) > remaining_cap:
            skipped_bundled_cap = len(cards_to_add) - remaining_cap
            cards_to_add = cards_to_add[:remaining_cap]

        if cards_to_add:
            prev_snap = copy.deepcopy(cur_cards)
            sanitized_tpl_cards = sanitize_character_cards([*cur_cards, *cards_to_add], max_items=MAX_CHARACTER_CARDS)
            c_settings["character_cards"] = sanitized_tpl_cards
            batch.canvas.settings = c_settings
            flag_modified(batch.canvas, "settings")
            merged_bundled_count = len(cards_to_add)
            batch.touched_character_cards = True
            for added_c in cards_to_add:
                added_cid = str(added_c.get("id") or "").strip()
                added_norm_name = (
                    re.sub(r"\s+", " ", str(added_c.get("name") or "").strip()).lstrip("@").strip()[:48].lower()
                )
                added_saved = next(
                    (sc for sc in sanitized_tpl_cards if added_cid and str(sc.get("id") or "").strip() == added_cid),
                    None,
                ) or next(
                    (sc for sc in sanitized_tpl_cards if str(sc.get("name") or "").strip().lower() == added_norm_name),
                    added_c,
                )
                batch.new_changeset_entries.append(
                    {
                        "kind": "upsert_character_card",
                        "scope": "canvas",
                        "folder_id": None,
                        "card_id": str(added_saved.get("id") or ""),
                        "before_card": None,
                        "before_cards": prev_snap,
                        "after_updated_at": str(added_saved.get("updated_at") or ""),
                    }
                )
            batch.deferred_sse_events.append(
                (
                    batch.deps.canvas_id,
                    CanvasEvent(
                        type="canvas.character_cards.updated",
                        canvas_id=batch.deps.canvas_id,
                        run_id=batch.deps.run_id or None,
                        thread_id=batch.deps.thread_id,
                        data={"scope": "canvas", "items": sanitized_tpl_cards},
                    ),
                )
            )

    grp_note = f"，含分组「{wrap_grp.title}」" if wrap_grp is not None else ""
    card_note = f"，导入角色卡 {merged_bundled_count} 张" if merged_bundled_count else ""
    cap_warn = (
        f"；注意：画布角色卡已达 {MAX_CHARACTER_CARDS} 张上限，另有 {skipped_bundled_cap} 张模板角色卡未导入"
        if skipped_bundled_cap > 0
        else ""
    )
    mapping_str = "；新建节点: " + ", ".join(created_alias_pairs) if created_alias_pairs else ""
    batch.results_lines.append(
        f"#{idx + 1} 已套用模板「{tpl.name}」"
        f"（新建 {len(created_nodes)} 项{grp_note}{card_note}）{mapping_str}{cap_warn}"
    )
    batch.summary_tags.append("套用模板")
