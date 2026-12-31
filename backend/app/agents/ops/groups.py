"""Transactional canvas operations: groups. The caller owns commit and publication."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import _delete_or_expunge, _format_missing_node_hint
from app.agents.ops.event_snapshots import _node_snapshot
from app.agents.ops.insertion import place_new_block
from app.agents.ops.serializers import VALID_GROUP_COLORS, _check_node_writable
from app.agents.ops.spatial import (
    GROUP_PAD_TOP,
    GROUP_PAD_X,
    _recompute_group_bounds,
    apply_auto_layout,
)
from app.core.canvas_values import _as_str_list
from app.models.base import generate_id
from app.models.canvas import CanvasNode


async def dispatch_group(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    raw_members = _as_str_list(raw_op.get("members") if "members" in raw_op else raw_op.get("targets"))
    regroup = bool(raw_op.get("regroup", False))
    already_grouped_map: dict[str, CanvasNode] = {}
    for nd in batch.all_nodes:
        if nd.id not in batch.removed_node_ids and is_group_node(nd):
            for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                already_grouped_map[str(mid)] = nd

    member_nodes: list[CanvasNode] = []
    detached_old_groups: list[CanvasNode] = []
    old_grp_snaps: dict[str, dict[str, Any]] = {}
    for tok in raw_members:
        nd = batch.resolve_node(tok)
        if nd is None or is_group_node(nd):
            continue
        old_grp = already_grouped_map.get(nd.id)
        if old_grp is not None:
            if not regroup:
                batch.results_lines.append(
                    f"#{idx + 1} 跳过已在其他组内的节点「{nd.title}」（如需跨组重组，请传 regroup=true）"
                )
                continue
            if await _check_node_writable(old_grp, batch.deps) is not None:
                batch.results_lines.append(f"#{idx + 1} 跳过锁定组内的节点「{nd.title}」")
                continue
            if old_grp.id not in old_grp_snaps:
                old_grp_snaps[old_grp.id] = _node_snapshot(old_grp)
            og_cfg = dict(old_grp.config or {})
            og_cfg["member_node_ids"] = [m for m in list(og_cfg.get("member_node_ids") or []) if m != nd.id]
            old_grp.config = og_cfg
            flag_modified(old_grp, "config")
            if old_grp not in detached_old_groups:
                detached_old_groups.append(old_grp)
        if nd not in member_nodes:
            member_nodes.append(nd)

    if not member_nodes:
        batch.results_lines.append(f"#{idx + 1} group 失败: 没有可编入新组的有效节点（分组不可嵌套）")
        return

    for old_g in detached_old_groups:
        rem_mids = [
            m
            for m in list(dict(old_g.config or {}).get("member_node_ids") or [])
            if m in batch.by_id and m not in batch.removed_node_ids
        ]
        if not rem_mids:
            batch.new_changeset_entries.append(
                {
                    "kind": "delete_group",
                    "node_id": old_g.id,
                    "title": old_g.title,
                    "before": old_grp_snaps[old_g.id],
                }
            )
            batch.removed_node_ids.add(old_g.id)
            batch.upserted_nodes.pop(old_g.id, None)
            if hasattr(batch.deps.aliases, "unregister_node"):
                batch.deps.aliases.unregister_node(old_g.id)
            await _delete_or_expunge(batch.db, old_g)
        else:
            if old_g.id not in batch.recorded_group_snapshots:
                batch.recorded_group_snapshots.add(old_g.id)
                batch.new_changeset_entries.append(
                    {
                        "kind": "update_group",
                        "node_id": old_g.id,
                        "title": old_g.title,
                        "before": old_grp_snaps[old_g.id],
                    }
                )
            _recompute_group_bounds(old_g, batch.by_id, push_apart=False, removed_ids=batch.removed_node_ids)
            batch.upserted_nodes[old_g.id] = old_g

    ref = str(raw_op.get("ref") or "").strip() or None
    g_title = str(raw_op.get("title") or "新建组").strip()[:120]
    g_color = str(raw_op.get("color") or "slate").strip().lower()
    if g_color not in VALID_GROUP_COLORS:
        g_color = "slate"

    grp = CanvasNode(
        id=generate_id("nod_grp"),
        canvas_id=batch.deps.canvas_id,
        node_type="text",
        title=g_title,
        status="idle",
        execution_mode="agent",
        position_x=0.0,
        position_y=0.0,
        width=420.0,
        height=320.0,
        config={
            "is_group": True,
            "group_color": g_color,
            "member_node_ids": [m.id for m in member_nodes],
        },
        output={},
        summary="",
        version=1,
    )
    batch.db.add(grp)
    batch.all_nodes.append(grp)
    batch.by_id[grp.id] = grp
    batch.created_node_ids.add(grp.id)
    alias = batch.deps.aliases.register_node(grp, ref=ref)
    _recompute_group_bounds(grp, batch.by_id, push_apart=False, removed_ids=batch.removed_node_ids)
    if all(m.id in batch.created_node_ids for m in member_nodes):
        place_new_block([grp, *member_nodes], [n for n in batch.all_nodes if n.id not in batch.removed_node_ids])
    batch.upserted_nodes[grp.id] = grp
    batch.touch(grp.id)
    batch.new_changeset_entries.append({"kind": "create_group", "node_id": grp.id, "title": g_title})
    batch.results_lines.append(f"#{idx + 1} 已创建分组 {alias}「{g_title}」（含 {len(member_nodes)} 个节点）")
    batch.summary_tags.append("打组")


async def dispatch_ungroup(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    grp = batch.resolve_node(str(raw_op.get("target") or ""))
    if grp is None or not is_group_node(grp):
        hint = _format_missing_node_hint(
            raw_op.get("target"),
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=True,
        )
        batch.results_lines.append(f"#{idx + 1} ungroup 失败: 未找到目标分组{hint}")
        return
    err = await _check_node_writable(grp, batch.deps)
    if err:
        batch.results_lines.append(f"#{idx + 1} ungroup 拒绝: {err}")
        return
    batch.new_changeset_entries.append(
        {
            "kind": "delete_group",
            "node_id": grp.id,
            "title": grp.title,
            "before": _node_snapshot(grp),
        }
    )
    batch.removed_node_ids.add(grp.id)
    batch.upserted_nodes.pop(grp.id, None)
    if hasattr(batch.deps.aliases, "unregister_node"):
        batch.deps.aliases.unregister_node(grp.id)
    await _delete_or_expunge(batch.db, grp)
    batch.results_lines.append(f"#{idx + 1} 已解组「{grp.title}」（成员节点已保留）")
    batch.summary_tags.append("解组")


async def dispatch_update_group(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    grp = batch.resolve_node(str(raw_op.get("target") or ""))
    if grp is None or not is_group_node(grp):
        hint = _format_missing_node_hint(
            raw_op.get("target"),
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=True,
        )
        batch.results_lines.append(f"#{idx + 1} update_group 失败: 未找到目标分组{hint}")
        return
    err = await _check_node_writable(grp, batch.deps)
    if err:
        batch.results_lines.append(f"#{idx + 1} update_group 拒绝: {err}")
        return
    grp_before_snap = _node_snapshot(grp)
    grp_before_title = grp.title
    gcfg = dict(grp.config or {})
    members = [m for m in list(gcfg.get("member_node_ids") or []) if m not in batch.removed_node_ids]
    if raw_op.get("title") is not None:
        grp.title = str(raw_op["title"]).strip()[:120]
    if raw_op.get("color") is not None and str(raw_op["color"]) in VALID_GROUP_COLORS:
        gcfg["group_color"] = str(raw_op["color"])

    regroup_ug = bool(raw_op.get("regroup", False))
    other_grouped_map: dict[str, CanvasNode] = {}
    for nd in batch.all_nodes:
        if nd.id not in batch.removed_node_ids and nd.id != grp.id and is_group_node(nd):
            for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                other_grouped_map[str(mid)] = nd

    skipped_grouped_titles: list[str] = []
    touched_old_groups: list[CanvasNode] = []
    old_grp_snaps_ug: dict[str, dict[str, Any]] = {}
    for tok in _as_str_list(raw_op.get("add_members")):
        m = batch.resolve_node(tok)
        if not m or is_group_node(m) or m.id in members:
            continue
        old_g = other_grouped_map.get(m.id)
        if old_g is not None:
            if not regroup_ug:
                skipped_grouped_titles.append(f"{batch.deps.aliases.alias_of(m.id)}「{m.title}」")
                continue
            if await _check_node_writable(old_g, batch.deps) is not None:
                skipped_grouped_titles.append(f"{batch.deps.aliases.alias_of(m.id)}「{m.title}」(原组锁定)")
                continue
            if old_g.id not in old_grp_snaps_ug:
                old_grp_snaps_ug[old_g.id] = _node_snapshot(old_g)
            og_cfg = dict(old_g.config or {})
            og_cfg["member_node_ids"] = [x for x in list(og_cfg.get("member_node_ids") or []) if x != m.id]
            old_g.config = og_cfg
            flag_modified(old_g, "config")
            if old_g not in touched_old_groups:
                touched_old_groups.append(old_g)
        members.append(m.id)

    deleted_any_donor_group = False
    for og_nd in touched_old_groups:
        if og_nd.id in batch.removed_node_ids:
            continue
        rem_mids = [
            x
            for x in list(dict(og_nd.config or {}).get("member_node_ids") or [])
            if x in batch.by_id and x not in batch.removed_node_ids
        ]
        if not rem_mids:
            batch.new_changeset_entries.append(
                {
                    "kind": "delete_group",
                    "node_id": og_nd.id,
                    "title": og_nd.title,
                    "before": old_grp_snaps_ug[og_nd.id],
                }
            )
            deleted_any_donor_group = True
            batch.removed_node_ids.add(og_nd.id)
            batch.upserted_nodes.pop(og_nd.id, None)
            if hasattr(batch.deps.aliases, "unregister_node"):
                batch.deps.aliases.unregister_node(og_nd.id)
            await _delete_or_expunge(batch.db, og_nd)
        else:
            if og_nd.id not in batch.recorded_group_snapshots:
                batch.recorded_group_snapshots.add(og_nd.id)
                batch.new_changeset_entries.append(
                    {
                        "kind": "update_group",
                        "node_id": og_nd.id,
                        "title": og_nd.title,
                        "before": old_grp_snaps_ug[og_nd.id],
                    }
                )
            _recompute_group_bounds(og_nd, batch.by_id, push_apart=False, removed_ids=batch.removed_node_ids)
            batch.upserted_nodes[og_nd.id] = og_nd

    if grp.id not in batch.recorded_group_snapshots or deleted_any_donor_group:
        batch.recorded_group_snapshots.add(grp.id)
        batch.new_changeset_entries.append(
            {
                "kind": "update_group",
                "node_id": grp.id,
                "title": grp_before_title,
                "before": grp_before_snap,
            }
        )

    rm_ids = {
        nid
        for tok in _as_str_list(raw_op.get("remove_members"))
        if (nid := batch.deps.aliases.resolve(tok, preferred_ids=batch.deps.selected_node_ids or None))
    }
    if rm_ids:
        members = [m for m in members if m not in rm_ids]
    gcfg["member_node_ids"] = members
    grp.config = gcfg
    flag_modified(grp, "config")
    batch.sync_group_bounds(grp)
    batch.deps.aliases.register_node(grp)
    batch.touch(grp.id)
    skip_warn = (
        f"；⚠️ 以下节点已在其他组内被跳过：{'、'.join(skipped_grouped_titles)}（如需跨组移入，请传 regroup=true）"
        if skipped_grouped_titles
        else ""
    )
    batch.results_lines.append(f"#{idx + 1} 已更新分组「{grp.title}」（现含 {len(members)} 个节点）{skip_warn}")
    batch.summary_tags.append("更新分组")


async def dispatch_auto_layout(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    raw_mode_val = raw_op.get("style") or raw_op.get("mode")
    mode = str(raw_mode_val or "flow").strip().lower()
    grp_tok = raw_op.get("group")
    raw_targets = _as_str_list(raw_op.get("targets"))
    target_nodes: list[CanvasNode] = []
    seen_lt: set[str] = set()
    origin_x, origin_y = 180.0, 180.0
    grp: CanvasNode | None = None

    if grp_tok:
        grp = batch.resolve_node(str(grp_tok))
        if grp and is_group_node(grp):
            mids = list(dict(grp.config or {}).get("member_node_ids") or [])
            for m in mids:
                if (
                    m in batch.by_id
                    and m not in batch.removed_node_ids
                    and m not in seen_lt
                    and not is_group_node(batch.by_id[m])
                ):
                    seen_lt.add(m)
                    target_nodes.append(batch.by_id[m])
            origin_x = grp.position_x + GROUP_PAD_X
            origin_y = grp.position_y + GROUP_PAD_TOP
    elif raw_targets:
        target_grps_lt: list[CanvasNode] = []
        for tok in raw_targets:
            nd = batch.resolve_node(tok)
            if nd is None:
                continue
            if is_group_node(nd):
                if nd not in target_grps_lt:
                    target_grps_lt.append(nd)
                for mid in list(dict(nd.config or {}).get("member_node_ids") or []):
                    mnd = batch.by_id.get(str(mid))
                    if (
                        mnd is not None
                        and mnd.id not in batch.removed_node_ids
                        and not is_group_node(mnd)
                        and mnd.id not in seen_lt
                    ):
                        seen_lt.add(mnd.id)
                        target_nodes.append(mnd)
            elif nd.id not in seen_lt:
                seen_lt.add(nd.id)
                target_nodes.append(nd)
        if len(target_grps_lt) == 1 and len(raw_targets) == 1:
            grp = target_grps_lt[0]
            origin_x = grp.position_x + GROUP_PAD_X
            origin_y = grp.position_y + GROUP_PAD_TOP
        elif target_nodes:
            origin_x = min(n.position_x for n in target_nodes)
            origin_y = min(n.position_y for n in target_nodes)
    else:
        for n in batch.all_nodes:
            if n.id not in batch.removed_node_ids and not is_group_node(n) and n.id not in seen_lt:
                seen_lt.add(n.id)
                target_nodes.append(n)
        if target_nodes:
            origin_x = min(n.position_x for n in target_nodes)
            origin_y = min(n.position_y for n in target_nodes)

    # An explicit group/target selection must never authorize moving a neighbouring group.
    protected_members: set[str] = set()
    grouped: set[str] = set()
    for group in batch.all_nodes:
        if group.id not in batch.removed_node_ids and is_group_node(group):
            members = set((group.config or {}).get("member_node_ids") or [])
            targets = members & seen_lt
            if not targets:
                continue
            # Moving a legacy shared card would also resize the unrequested group.
            protected_members.update(grouped & targets)
            grouped.update(targets)
            if (
                group.id in batch.locked_group_ids
                or group.status == "planning"
                or await _check_node_writable(group, batch.deps)
            ):
                protected_members.update(targets)
    movable: list[CanvasNode] = []
    for nd in target_nodes:
        if (
            nd.id not in protected_members
            and nd.status != "planning"
            and await _check_node_writable(nd, batch.deps) is None
        ):
            movable.append(nd)

    if not movable:
        batch.results_lines.append(f"#{idx + 1} auto_layout 跳过: 无可排版的未锁定节点")
        return

    m_set = {n.id for n in movable}
    existing_canvas_groups = [
        g
        for g in batch.all_nodes
        if g.id not in batch.removed_node_ids
        and is_group_node(g)
        and (set(dict(g.config or {}).get("member_node_ids") or []) & m_set)
    ]
    affected_group_ids = {g.id for g in existing_canvas_groups}
    layout_obstacles: list[CanvasNode] = [
        n
        for n in batch.all_nodes
        if n.id not in batch.removed_node_ids and n.id not in m_set and n.id not in affected_group_ids
    ]
    layout_grp_id = grp.id if (grp and is_group_node(grp)) else None

    # Default to `"scenes"` macro layout when whole-canvas `auto_layout` runs with existing groups!
    use_scenes_macro = mode == "scenes" or (
        bool(existing_canvas_groups)
        and layout_grp_id is None
        and not raw_targets
        and mode in ("flow", "dag", "scenes", "")
    )
    eff_mode_report = "scenes" if use_scenes_macro else mode

    before_positions = apply_auto_layout(
        mode="scenes" if use_scenes_macro else mode,
        movable=movable,
        all_edges=batch.all_edges,
        removed_edge_ids=batch.removed_edge_ids,
        by_id=batch.by_id,
        origin_x=origin_x,
        origin_y=origin_y,
        layout_obstacles=layout_obstacles,
        layout_grp_id=layout_grp_id,
        groups_in_scope=existing_canvas_groups if use_scenes_macro else None,
        on_before_group_mutate=batch.record_group_before_once,
    )
    for nd in movable:
        batch.upserted_nodes[nd.id] = nd
        batch.touch(nd.id)

    for g in existing_canvas_groups:
        batch.record_group_before_once(g)
        pushed_lt = _recompute_group_bounds(
            g,
            batch.by_id,
            push_apart=not (use_scenes_macro or grp_tok or raw_targets),
            movable_ids=m_set | affected_group_ids,
            removed_ids=batch.removed_node_ids,
            on_before_push=batch.record_pushed_entity_before_once,
        )
        batch.upserted_nodes[g.id] = g
        for pnd in pushed_lt:
            batch.upserted_nodes[pnd.id] = pnd

    batch.new_changeset_entries.append({"kind": "layout", "before_positions": before_positions})
    batch.results_lines.append(f"#{idx + 1} 已按 {eff_mode_report} 模式排版 {len(movable)} 个节点")
    batch.summary_tags.append("自动排版")
