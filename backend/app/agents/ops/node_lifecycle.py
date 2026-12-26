"""Transactional canvas operations: node lifecycle. The caller owns commit and publication."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import (
    _collect_active_timeline_ref_ids,
    _collect_character_card_source_node_ids,
    _delete_or_expunge,
    _format_missing_node_hint,
    _has_non_scratch_media_or_asset,
    _is_node_upload_sourced,
)
from app.agents.ops.event_snapshots import _edge_snapshot, _node_snapshot
from app.agents.ops.library_handlers import (
    HITL_PENDING_DELETE_GUARDRAIL,
)
from app.agents.ops.serializers import _check_node_writable, _node_has_content
from app.agents.ops.spatial import (
    _compute_semantic_position,
    _find_containing_group,
    _recompute_group_bounds,
    get_node_dimensions,
)
from app.core.canvas_values import _as_str_list, _safe_float, _safe_int
from app.models.base import generate_id
from app.models.canvas import CanvasNode
from app.models.task import TaskItem


def dispatch_duplicate_node(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    src = batch.resolve_node(str(raw_op.get("target") or ""))
    if src is None or is_group_node(src):
        hint = _format_missing_node_hint(
            raw_op.get("target"),
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=False,
        )
        batch.results_lines.append(f"#{idx + 1} duplicate_node 失败: 未找到目标节点{hint}")
        return
    ref = str(raw_op.get("ref") or "").strip() or None
    placement_dup = str(raw_op.get("placement") or "right_of").strip().lower()
    dup_w, dup_h = get_node_dimensions(src)
    px, py = _compute_semantic_position(
        placement=placement_dup,
        anchor_node=src,
        nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
        selected_ids=batch.deps.selected_node_ids,
        point_anchor=batch.deps.point_anchor,
        viewport_rect=batch.deps.viewport_rect,
        node_w=dup_w,
        node_h=dup_h,
    )
    dup_cfg = {
        **copy.deepcopy(dict(src.config or {})),
        "locked": False,
        "cloned_from_node_id": src.id,
    }
    if isinstance(dup_cfg.get("params"), dict):
        clean_p = dict(dup_cfg["params"])
        clean_p.pop("mask_url", None)
        clean_p.pop("mask_bbox_pct", None)
        dup_cfg["params"] = clean_p
    dup = CanvasNode(
        id=generate_id("nod"),
        canvas_id=batch.deps.canvas_id,
        node_type=src.node_type,
        title=str(raw_op.get("title") or f"{src.title} 副本")[:200],
        status="done" if src.status == "done" else "idle",
        execution_mode=src.execution_mode,
        position_x=px,
        position_y=py,
        width=dup_w,
        height=dup_h,
        config=dup_cfg,
        output=copy.deepcopy(dict(src.output or {})),
        summary=src.summary,
        version=src.version,
    )
    batch.db.add(dup)
    batch.all_nodes.append(dup)
    batch.by_id[dup.id] = dup
    batch.created_node_ids.add(dup.id)
    batch.record_op_node(idx, dup.id)
    alias = batch.deps.aliases.register_node(dup, ref=ref)
    batch.upserted_nodes[dup.id] = dup
    batch.touch(dup.id)
    batch.auto_enroll_derived_node(src, dup, placement_dup)
    batch.new_changeset_entries.append({"kind": "create_node", "node_id": dup.id, "title": dup.title})
    batch.results_lines.append(f"#{idx + 1} 已复制节点为 {alias}「{dup.title}」")
    batch.summary_tags.append("复制节点")


async def dispatch_move_nodes(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    raw_targets = _as_str_list(raw_op.get("targets") if "targets" in raw_op else raw_op.get("target"))
    seen_mv: set[str] = set()
    valid_targets: list[CanvasNode] = []
    for t in raw_targets:
        nd = batch.resolve_node(t)
        if nd is not None and nd.id not in seen_mv:
            seen_mv.add(nd.id)
            valid_targets.append(nd)
    if not valid_targets:
        hint = _format_missing_node_hint(
            raw_targets[0] if raw_targets else None,
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=None,
        )
        batch.results_lines.append(f"#{idx + 1} move_nodes 失败: 未找到目标节点{hint}")
        return
    placement = str(raw_op.get("placement") or "").strip().lower() or None
    anchor_tok = raw_op.get("anchor") or raw_op.get("anchor_ref") or raw_op.get("group")
    if not placement and raw_op.get("group"):
        placement = "in_group"
    anchor_nd = batch.resolve_node(str(anchor_tok)) if anchor_tok else None
    dx = _safe_float(raw_op.get("dx"), 0.0)
    dy = _safe_float(raw_op.get("dy"), 0.0)

    moved_count = 0
    affected_groups: set[str] = set()
    for t_idx, nd in enumerate(valid_targets):
        err = await _check_node_writable(nd, batch.deps)
        if err:
            batch.results_lines.append(f"#{idx + 1} move_nodes 跳过: {err}")
            continue
        old_x, old_y = nd.position_x, nd.position_y
        before = _node_snapshot(nd)
        mw, mh = get_node_dimensions(nd)
        if placement:
            if placement == "in_group" and anchor_nd is not None and is_group_node(anchor_nd):
                eff_anchor = anchor_nd
            else:
                eff_anchor = anchor_nd if t_idx == 0 else valid_targets[t_idx - 1]
            if placement == "outside_group" and eff_anchor is None and not is_group_node(nd):
                eff_anchor = _find_containing_group(nd.id, batch.all_nodes, batch.removed_node_ids)
            nx, ny = _compute_semantic_position(
                placement=placement,
                anchor_node=eff_anchor,
                nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids and n.id != nd.id],
                selected_ids=batch.deps.selected_node_ids,
                point_anchor=batch.deps.point_anchor,
                viewport_rect=batch.deps.viewport_rect,
                node_w=mw,
                node_h=mh,
            )
            nd.position_x, nd.position_y = nx, ny
        else:
            nd.position_x = round(nd.position_x + dx, 1)
            nd.position_y = round(nd.position_y + dy, 1)

        step_dx = nd.position_x - old_x
        step_dy = nd.position_y - old_y
        batch.explicitly_positioned_nids.add(nd.id)
        batch.upserted_nodes[nd.id] = nd
        batch.touch(nd.id)
        moved_count += 1
        batch.new_changeset_entries.append({"kind": "move_node", "node_id": nd.id, "title": nd.title, "before": before})

        if is_group_node(nd):
            for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                mnd = batch.by_id.get(mid)
                if mnd and mnd.id not in batch.removed_node_ids and mnd.id not in seen_mv:
                    if await _check_node_writable(mnd, batch.deps) is None:
                        mbefore = _node_snapshot(mnd)
                        mnd.position_x = round(mnd.position_x + step_dx, 1)
                        mnd.position_y = round(mnd.position_y + step_dy, 1)
                        batch.explicitly_positioned_nids.add(mnd.id)
                        batch.upserted_nodes[mnd.id] = mnd
                        batch.new_changeset_entries.append(
                            {
                                "kind": "move_node",
                                "node_id": mnd.id,
                                "title": mnd.title,
                                "before": mbefore,
                            }
                        )
        elif placement == "in_group" and anchor_nd is not None and is_group_node(anchor_nd):
            old_grp_mv = _find_containing_group(nd.id, batch.all_nodes, batch.removed_node_ids)
            if (
                old_grp_mv is not None
                and old_grp_mv.id != anchor_nd.id
                and await _check_node_writable(old_grp_mv, batch.deps) is None
            ):
                batch.record_group_before_once(old_grp_mv)
                og_cfg_mv = dict(old_grp_mv.config or {})
                og_cfg_mv["member_node_ids"] = [m for m in list(og_cfg_mv.get("member_node_ids") or []) if m != nd.id]
                old_grp_mv.config = og_cfg_mv
                flag_modified(old_grp_mv, "config")
                batch.upserted_nodes[old_grp_mv.id] = old_grp_mv
                affected_groups.add(old_grp_mv.id)
            if await _check_node_writable(anchor_nd, batch.deps) is None:
                batch.record_group_before_once(anchor_nd)
                tg_cfg_mv = dict(anchor_nd.config or {})
                tg_mids = list(tg_cfg_mv.get("member_node_ids") or [])
                if nd.id not in tg_mids:
                    tg_mids.append(nd.id)
                    tg_cfg_mv["member_node_ids"] = tg_mids
                    anchor_nd.config = tg_cfg_mv
                    flag_modified(anchor_nd, "config")
                batch.upserted_nodes[anchor_nd.id] = anchor_nd
                affected_groups.add(anchor_nd.id)
        else:
            old_grp_mv = _find_containing_group(nd.id, batch.all_nodes, batch.removed_node_ids)
            should_detach = False
            if old_grp_mv is not None:
                if placement == "outside_group":
                    should_detach = True
                elif anchor_nd is not None:
                    if is_group_node(anchor_nd):
                        # Anchoring relative to another group or outside its own group detaches it
                        if anchor_nd.id != old_grp_mv.id or placement in (
                            "right_of",
                            "left_of",
                            "above",
                            "below",
                            "outside_group",
                        ):
                            should_detach = True
                    else:
                        anchor_grp = _find_containing_group(anchor_nd.id, batch.all_nodes, batch.removed_node_ids)
                        if anchor_grp is None or anchor_grp.id != old_grp_mv.id:
                            should_detach = True
            if should_detach and old_grp_mv is not None:
                if await _check_node_writable(old_grp_mv, batch.deps) is None:
                    batch.record_group_before_once(old_grp_mv)
                    gcfg_mv = dict(old_grp_mv.config or {})
                    gcfg_mv["member_node_ids"] = [m for m in list(gcfg_mv.get("member_node_ids") or []) if m != nd.id]
                    old_grp_mv.config = gcfg_mv
                    flag_modified(old_grp_mv, "config")
                    batch.upserted_nodes[old_grp_mv.id] = old_grp_mv
                    affected_groups.add(old_grp_mv.id)
            elif old_grp_mv is not None:
                affected_groups.add(old_grp_mv.id)

    for gid in affected_groups:
        grp = batch.by_id.get(gid)
        if grp is not None and grp.id not in batch.removed_node_ids:
            batch.sync_group_bounds(grp, push_apart=True)
    batch.results_lines.append(f"#{idx + 1} 已移动 {moved_count} 个节点")
    batch.summary_tags.append("移动节点")


async def dispatch_delete_nodes(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    raw_targets = _as_str_list(raw_op.get("targets") if "targets" in raw_op else raw_op.get("target"))
    delete_members = bool(raw_op.get("delete_members", False))
    immediate_nodes: list[CanvasNode] = []
    confirm_nodes: list[CanvasNode] = []
    seen_del: set[str] = set()

    resolved_del_nodes: list[CanvasNode] = []
    seen_resolve_del: set[str] = set()
    for tok in raw_targets:
        nd = batch.resolve_node(tok)
        if nd is None or nd.id in seen_resolve_del:
            continue
        seen_resolve_del.add(nd.id)
        resolved_del_nodes.append(nd)
    # Process group nodes BEFORE member nodes so `delete_members=True` cannot be bypassed
    # by member-first ordering and Revert restores group membership cleanly!
    resolved_del_nodes.sort(key=lambda n: 0 if is_group_node(n) else 1)

    # 4-Guard Same-Run Silent Scratch Delete derivation from persistent `deps.changeset`
    all_run_cs_del = [*list(batch.deps.changeset or []), *batch.new_changeset_entries]
    run_created_ids_del: set[str] = {
        str(e.get("node_id") or "").strip()
        for e in all_run_cs_del
        if isinstance(e, dict) and e.get("kind") == "create_node" and str(e.get("node_id") or "").strip()
    }
    run_generated_ids_del: set[str] = {
        str(e.get("node_id") or "").strip()
        for e in all_run_cs_del
        if isinstance(e, dict) and e.get("kind") == "generate" and str(e.get("node_id") or "").strip()
    }
    last_agent_ver_del: dict[str, int] = {}
    last_agent_ts_del: dict[str, str] = {}
    for cs_e in list(batch.deps.changeset or []):
        if not isinstance(cs_e, dict):
            continue
        cnid = str(cs_e.get("node_id") or "").strip()
        if not cnid:
            continue
        if cs_e.get("after_version") is not None:
            last_agent_ver_del[cnid] = _safe_int(cs_e.get("after_version"), 1)
        if cs_e.get("after_updated_at"):
            last_agent_ts_del[cnid] = str(cs_e["after_updated_at"])

    cand_scratch_nids: set[str] = set()
    for nd_c in resolved_del_nodes:
        if is_group_node(nd_c):
            if delete_members:
                for mid_c in list(dict(nd_c.config or {}).get("member_node_ids") or []):
                    if mid_c in run_created_ids_del:
                        cand_scratch_nids.add(str(mid_c))
        elif nd_c.id in run_created_ids_del:
            cand_scratch_nids.add(nd_c.id)

    completed_task_nids_del: set[str] = set()
    card_source_nids_del: set[str] = set()
    if cand_scratch_nids:
        completed_task_nids_del = {
            str(nid_t)
            for nid_t in (
                await batch.db.scalars(
                    select(TaskItem.target_node_id).where(
                        TaskItem.canvas_id == batch.deps.canvas_id,
                        TaskItem.target_node_id.in_(list(cand_scratch_nids)),
                        TaskItem.status == "completed",
                    )
                )
            ).all()
            if nid_t
        }
        fld_cards_del: list[dict[str, Any]] = []
        if batch.canvas.folder_id:
            from app.models.folder import CanvasFolder

            fld_del = await batch.db.get(CanvasFolder, batch.canvas.folder_id)
            if fld_del is not None:
                fld_cards_del = list((fld_del.settings or {}).get("character_cards") or [])
        card_source_nids_del = _collect_character_card_source_node_ids(batch.canvas, fld_cards_del)

    def _has_paid_generation_provenance(nd_chk: CanvasNode) -> bool:
        out_chk = dict(nd_chk.output or {})
        if str(out_chk.get("vendor_task_id") or "").strip() or str(out_chk.get("generation_provider") or "").strip():
            return True
        for v_it in list(out_chk.get("versions") or []):
            if isinstance(v_it, dict) and (
                str(v_it.get("vendor_task_id") or "").strip() or str(v_it.get("generation_provider") or "").strip()
            ):
                return True
        return False

    def _was_manually_edited_after_agent(
        nd_chk: CanvasNode,
        _ver_map: dict[str, int] = last_agent_ver_del,
        _ts_map: dict[str, str] = last_agent_ts_del,
    ) -> bool:
        if nd_chk.id in batch.created_node_ids:
            return False
        if nd_chk.execution_mode == "manual":
            return True
        if nd_chk.id in (batch.deps.active_node_ids or set()):
            return True
        exp_ver = _ver_map.get(nd_chk.id)
        if exp_ver is not None and int(nd_chk.version or 1) != exp_ver:
            return True
        exp_ts = _ts_map.get(nd_chk.id)
        if exp_ts and nd_chk.updated_at is not None:
            try:
                cur_dt = nd_chk.updated_at
                if cur_dt.tzinfo is None:
                    cur_dt = cur_dt.replace(tzinfo=UTC)
                exp_dt = datetime.fromisoformat(exp_ts.replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=UTC)
                if (cur_dt - exp_dt).total_seconds() > 0.05:
                    return True
            except ValueError:
                if nd_chk.updated_at.isoformat() > exp_ts:
                    return True
        return False

    def _passes_non_edge_scratch_guards(
        nd_chk: CanvasNode,
        _created_ids: set[str] = run_created_ids_del,
        _gen_ids: set[str] = run_generated_ids_del,
        _done_task_ids: set[str] = completed_task_nids_del,
        _card_src_ids: set[str] = card_source_nids_del,
    ) -> bool:
        # Guard 1: Created in this Run (via persistent `deps.changeset` or this batch)
        if nd_chk.id not in _created_ids:
            return False
        # Guard 2: Zero paid generation (no `generate` changeset, no completed TaskItem, no vendor task)
        if nd_chk.id in _gen_ids or nd_chk.id in _done_task_ids or _has_paid_generation_provenance(nd_chk):
            return False
        # Guard 3: Not locked and not manually edited by user
        if bool((nd_chk.config or {}).get("locked")) or _was_manually_edited_after_agent(nd_chk):
            return False
        # Guard 4: Not uploaded, no imported asset_id, no external attachment / media URL
        if _is_node_upload_sourced(nd_chk) or _has_non_scratch_media_or_asset(dict(nd_chk.output or {})):
            return False
        # Guard 5: Not referenced by any active timeline or Character Card `source_node_ids`
        if nd_chk.id in _card_src_ids:
            return False
        active_tl_refs = _collect_active_timeline_ref_ids(
            batch.all_nodes,
            removed_node_ids=batch.removed_node_ids,
            exclude_node_id=nd_chk.id,
        )
        if nd_chk.id in active_tl_refs:
            return False
        return True

    # Pre-check writability and run fixed-point edge guard across this delete_nodes op
    writable_del_err_cache: dict[str, str | None] = {}
    writable_target_map_del: dict[str, CanvasNode] = {}
    for nd_w in resolved_del_nodes:
        w_err_d = await _check_node_writable(nd_w, batch.deps)
        writable_del_err_cache[nd_w.id] = w_err_d
        if w_err_d is None:
            writable_target_map_del[nd_w.id] = nd_w
            if is_group_node(nd_w) and delete_members:
                for mid_w in list(dict(nd_w.config or {}).get("member_node_ids") or []):
                    mnd_w = batch.by_id.get(mid_w)
                    if mnd_w is None or mnd_w.id in batch.removed_node_ids:
                        continue
                    if mnd_w.id not in writable_del_err_cache:
                        writable_del_err_cache[mnd_w.id] = await _check_node_writable(mnd_w, batch.deps)
                    if writable_del_err_cache[mnd_w.id] is None:
                        writable_target_map_del[mnd_w.id] = mnd_w

    empty_target_ids_del: set[str] = set()
    scratch_cand_ids_del: set[str] = set()
    for w_nid, w_nd in writable_target_map_del.items():
        if is_group_node(w_nd):
            continue
        if _node_has_content(w_nd):
            if _passes_non_edge_scratch_guards(w_nd):
                scratch_cand_ids_del.add(w_nid)
        else:
            empty_target_ids_del.add(w_nid)

    active_edges_del = [e for e in batch.all_edges if e.id not in batch.removed_edge_ids]
    changed_del_fp = True
    while changed_del_fp:
        changed_del_fp = False
        for g_nd in resolved_del_nodes:
            if is_group_node(g_nd) and delete_members and g_nd.id in writable_target_map_del:
                g_mids = [
                    str(mid_g)
                    for mid_g in list(dict(g_nd.config or {}).get("member_node_ids") or [])
                    if str(mid_g) in writable_target_map_del
                ]
                if any(
                    _node_has_content(writable_target_map_del[m_id]) and m_id not in scratch_cand_ids_del
                    for m_id in g_mids
                ):
                    for m_id in g_mids:
                        if m_id in scratch_cand_ids_del:
                            scratch_cand_ids_del.discard(m_id)
                            changed_del_fp = True
                        if m_id in empty_target_ids_del:
                            empty_target_ids_del.discard(m_id)
                            changed_del_fp = True
        allowed_nb_del = run_created_ids_del & (empty_target_ids_del | scratch_cand_ids_del)
        for sc_id in list(scratch_cand_ids_del):
            has_external_edge = False
            for e_chk in active_edges_del:
                if e_chk.source_node_id == sc_id:
                    other_id = e_chk.target_node_id
                elif e_chk.target_node_id == sc_id:
                    other_id = e_chk.source_node_id
                else:
                    continue
                if other_id == sc_id or other_id in batch.removed_node_ids:
                    continue
                if other_id not in allowed_nb_del:
                    has_external_edge = True
                    break
            if has_external_edge:
                scratch_cand_ids_del.discard(sc_id)
                changed_del_fp = True

    def _can_silently_delete_same_run_scratch(
        nd_chk: CanvasNode,
        _eligible_ids: set[str] = scratch_cand_ids_del,
    ) -> bool:
        return nd_chk.id in _eligible_ids

    scratch_silent_count = 0
    for nd in resolved_del_nodes:
        if nd.id in seen_del:
            continue
        err = writable_del_err_cache.get(nd.id)
        if err:
            batch.results_lines.append(f"#{idx + 1} delete_nodes 拒绝: {err}")
            continue
        if is_group_node(nd):
            seen_del.add(nd.id)
            if delete_members:
                grp_confirm_members: list[CanvasNode] = []
                grp_empty_members: list[CanvasNode] = []
                grp_scratch_members_cnt = 0
                for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                    mnd = batch.by_id.get(mid)
                    if mnd is None or mnd.id in seen_del or mnd.id in batch.removed_node_ids:
                        continue
                    merr = writable_del_err_cache.get(mnd.id)
                    if merr is None and mnd.id not in writable_del_err_cache:
                        merr = await _check_node_writable(mnd, batch.deps)
                    if merr:
                        batch.results_lines.append(f"#{idx + 1} 跳过成员删除: {merr}")
                        continue
                    seen_del.add(mnd.id)
                    if _node_has_content(mnd):
                        if _can_silently_delete_same_run_scratch(mnd):
                            grp_empty_members.append(mnd)
                            grp_scratch_members_cnt += 1
                        else:
                            grp_confirm_members.append(mnd)
                    else:
                        grp_empty_members.append(mnd)
                if grp_confirm_members:
                    # Keep outer group AND all its members intact until the user confirms!
                    confirm_nodes.append(nd)
                    confirm_nodes.extend(grp_confirm_members)
                    confirm_nodes.extend(grp_empty_members)
                else:
                    immediate_nodes.append(nd)
                    immediate_nodes.extend(grp_empty_members)
                    scratch_silent_count += grp_scratch_members_cnt
            else:
                immediate_nodes.append(nd)
        else:
            seen_del.add(nd.id)
            if _node_has_content(nd):
                if _can_silently_delete_same_run_scratch(nd):
                    immediate_nodes.append(nd)
                    scratch_silent_count += 1
                else:
                    confirm_nodes.append(nd)
            else:
                immediate_nodes.append(nd)

    immediate_node_ids = {n.id for n in immediate_nodes}
    affected_groups_del: set[str] = set()
    for nd in immediate_nodes:
        attached_edges = [
            e
            for e in batch.all_edges
            if e.id not in batch.removed_edge_ids and (e.source_node_id == nd.id or e.target_node_id == nd.id)
        ]
        batch.new_changeset_entries.append(
            {
                "kind": "delete_group" if is_group_node(nd) else "delete_node",
                "node_id": nd.id,
                "title": nd.title,
                "before": _node_snapshot(nd),
                "before_edges": [_edge_snapshot(e) for e in attached_edges],
            }
        )
        for e in attached_edges:
            batch.removed_edge_ids.add(e.id)
            batch.upserted_edges.pop(e.id, None)
            await _delete_or_expunge(batch.db, e)
        grp = _find_containing_group(nd.id, batch.all_nodes, batch.removed_node_ids)
        if grp is not None and grp.id not in immediate_node_ids and grp.id not in batch.removed_node_ids:
            batch.record_group_before_once(grp)
            gcfg = dict(grp.config or {})
            gcfg["member_node_ids"] = [m for m in list(gcfg.get("member_node_ids") or []) if m != nd.id]
            grp.config = gcfg
            flag_modified(grp, "config")
            affected_groups_del.add(grp.id)
        batch.removed_node_ids.add(nd.id)
        batch.upserted_nodes.pop(nd.id, None)
        if hasattr(batch.deps.aliases, "unregister_node"):
            batch.deps.aliases.unregister_node(nd.id)
        await _delete_or_expunge(batch.db, nd)

    for gid in affected_groups_del:
        grp = batch.by_id.get(gid)
        if grp is not None and grp.id not in batch.removed_node_ids:
            _recompute_group_bounds(grp, batch.by_id, push_apart=False, removed_ids=batch.removed_node_ids)
            batch.upserted_nodes[grp.id] = grp

    if immediate_nodes:
        imm_label = "个本轮草稿/空节点" if scratch_silent_count > 0 else "个空节点/空分组"
        batch.results_lines.append(f"#{idx + 1} 已直接删除 {len(immediate_nodes)} {imm_label}（支持一键撤销）")
        batch.summary_tags.append("清理本轮草稿" if scratch_silent_count > 0 else "删除空节点")

    if confirm_nodes:
        req_id = generate_id("cfm")
        titles = [c.title or c.node_type for c in confirm_nodes]
        c_ids = [c.id for c in confirm_nodes]
        joined_titles = "、".join(titles)
        confirm_item = {
            "run_id": batch.deps.run_id,
            "thread_id": batch.deps.thread_id,
            "request_id": req_id,
            "kind": "delete_nodes",
            "requester_user_id": batch.deps.requester_user_id,
            "node_ids": c_ids,
            "titles": titles,
            "message": f"Agent 请求删除 {len(confirm_nodes)} 个包含内容的节点：{joined_titles}",
            "status": "pending",
            "created_at": datetime.now(UTC).isoformat(),
        }
        batch.new_confirmations.append(confirm_item)
        batch.results_lines.append(
            f"#{idx + 1} 已向用户弹出删除确认卡片"
            f"（{len(confirm_nodes)} 个有内容节点：{joined_titles}），用户点击确认后会自动删除。"
            f"{HITL_PENDING_DELETE_GUARDRAIL}"
        )
        batch.summary_tags.append("发起删除确认")
