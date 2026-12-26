"""Transactional canvas operations: versions. The caller owns commit and publication."""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import _format_missing_node_hint
from app.agents.ops.event_snapshots import _node_snapshot
from app.agents.ops.serializers import (
    VALID_PIN_COLORS,
    VERSIONED_MEDIA_OUTPUT_KEYS,
    _check_node_writable,
    normalize_pin_colors,
)
from app.agents.ops.spatial import (
    _compute_semantic_position,
    get_node_dimensions,
)
from app.agents.ops.timeline_rules import _restore_version_timeline_snapshot
from app.core.canvas_values import _as_str_list, _safe_int
from app.models.base import generate_id
from app.models.canvas import CanvasNode


async def dispatch_set_active_version(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    target = batch.resolve_node(str(raw_op.get("target") or ""))
    ver_num = _safe_int(raw_op.get("version"), 1)
    if target is None or is_group_node(target):
        hint = _format_missing_node_hint(
            raw_op.get("target"),
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=False,
        )
        batch.results_lines.append(f"#{idx + 1} set_active_version 失败: 未找到目标节点{hint}")
        return
    err = await _check_node_writable(target, batch.deps)
    if err:
        batch.results_lines.append(f"#{idx + 1} set_active_version 拒绝: {err}")
        return
    out = dict(target.output or {})
    versions = list(out.get("versions") or [])
    chosen = next((v for v in versions if _safe_int(v.get("version"), 0) == ver_num), None)
    if chosen is None:
        batch.results_lines.append(f"#{idx + 1} set_active_version 失败: 节点无 v{ver_num} 版本")
        return
    before = copy.deepcopy(_node_snapshot(target))
    old_url = out.get("url")
    for k in VERSIONED_MEDIA_OUTPUT_KEYS:
        if k in chosen:
            out[k] = chosen[k]
        else:
            out.pop(k, None)
    out["active_version"] = ver_num
    out["error"] = None
    if out.get("url") != old_url:
        out.pop("media_caption", None)
        out.pop("media_caption_url", None)
        out.pop("media_caption_source", None)
    cfg_sv = copy.deepcopy(dict(target.config or {}))
    cfg_dirty_sv = False
    if str(chosen.get("prompt") or "").strip():
        cfg_sv["prompt"] = str(chosen["prompt"])
        cfg_dirty_sv = True
    restored_tl_sv = _restore_version_timeline_snapshot(cfg_sv, chosen)
    if restored_tl_sv is not None:
        cfg_sv = restored_tl_sv
        cfg_dirty_sv = True
    if cfg_dirty_sv:
        target.config = cfg_sv
        flag_modified(target, "config")
    target.output = out
    target.version = ver_num
    target.status = "done"
    if target.node_type == "text" and chosen.get("text"):
        target.summary = str(chosen["text"]).replace("\n", " ")[:110]
    elif chosen.get("prompt"):
        target.summary = str(chosen["prompt"]).replace("\n", " ")[:110]
    flag_modified(target, "output")
    batch.upserted_nodes[target.id] = target
    batch.touch(target.id)
    batch.new_changeset_entries.append(
        {
            "kind": "set_version",
            "node_id": target.id,
            "title": target.title,
            "before": before,
        }
    )
    batch.results_lines.append(f"#{idx + 1} 已将「{target.title}」切换至 v{ver_num}")
    batch.summary_tags.append("切换版本")


def dispatch_split_version(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    target = batch.resolve_node(str(raw_op.get("target") or ""))
    ver_num = _safe_int(raw_op.get("version"), 1)
    if target is None or is_group_node(target):
        hint = _format_missing_node_hint(
            raw_op.get("target"),
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=False,
        )
        batch.results_lines.append(f"#{idx + 1} split_version 失败: 未找到目标节点{hint}")
        return
    versions = list(dict(target.output or {}).get("versions") or [])
    chosen = next((v for v in versions if _safe_int(v.get("version"), 0) == ver_num), None)
    if chosen is None:
        batch.results_lines.append(f"#{idx + 1} split_version 失败: 未找到 v{ver_num}")
        return
    ref = str(raw_op.get("ref") or "").strip() or None
    placement_sv = str(raw_op.get("placement") or "right_of").strip().lower()
    sv_w, sv_h = get_node_dimensions(target)
    px, py = _compute_semantic_position(
        placement=placement_sv,
        anchor_node=target,
        nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
        selected_ids=[],
        point_anchor=None,
        viewport_rect=batch.deps.viewport_rect,
        node_w=sv_w,
        node_h=sv_h,
    )
    sv_new_cfg = {
        **copy.deepcopy(dict(target.config or {})),
        "prompt": str(chosen.get("prompt") or ""),
        "locked": False,
    }
    if isinstance(chosen.get("timeline_spec"), dict):
        sv_new_cfg["timeline_spec"] = {
            **copy.deepcopy(chosen["timeline_spec"]),
            "revision": 1,
        }
    else:
        sv_new_cfg.pop("timeline_spec", None)
    sv_top_out = {k: v for k, v in copy.deepcopy(chosen).items() if k != "timeline_spec"}
    new_nd = CanvasNode(
        id=generate_id("nod"),
        canvas_id=batch.deps.canvas_id,
        node_type=target.node_type,
        title=str(raw_op.get("title") or f"{target.title} v{ver_num}")[:200],
        status="done",
        execution_mode="agent",
        position_x=px,
        position_y=py,
        width=sv_w,
        height=sv_h,
        config=sv_new_cfg,
        output={
            **sv_top_out,
            "active_version": 1,
            "versions": [{**copy.deepcopy(chosen), "version": 1}],
        },
        summary=f"拆分自 {target.title} v{ver_num}",
        version=1,
    )
    batch.db.add(new_nd)
    batch.all_nodes.append(new_nd)
    batch.by_id[new_nd.id] = new_nd
    batch.created_node_ids.add(new_nd.id)
    batch.record_op_node(idx, new_nd.id)
    alias = batch.deps.aliases.register_node(new_nd, ref=ref)
    batch.upserted_nodes[new_nd.id] = new_nd
    batch.touch(new_nd.id)
    batch.auto_enroll_derived_node(target, new_nd, placement_sv)
    batch.new_changeset_entries.append({"kind": "create_node", "node_id": new_nd.id, "title": new_nd.title})
    batch.results_lines.append(f"#{idx + 1} 已将 v{ver_num} 拆分为独立节点 {alias}「{new_nd.title}」")
    batch.summary_tags.append("拆分版本")


async def dispatch_lock(batch: BatchContext, idx: int, raw_op: dict[str, Any], op_name: str) -> None:
    want_lock = (op_name == "lock") and (raw_op.get("locked") is not False)
    raw_targets = _as_str_list(raw_op.get("targets") if "targets" in raw_op else raw_op.get("target"))
    if not want_lock:
        batch.results_lines.append(
            f"#{idx + 1} unlock 拒绝: 用户锁定的节点需由用户在节点右键菜单中手动解锁"
            "（Agent 无权解锁，严禁在回复或 suggest_replies 中提议帮用户解锁，可改用新建派生节点方案）"
        )
        return
    changed_n = 0
    for tok in raw_targets:
        nd = batch.resolve_node(tok)
        if nd is None or is_group_node(nd):
            continue
        err = await _check_node_writable(nd, batch.deps)
        if err:
            batch.results_lines.append(f"#{idx + 1} lock 跳过: {err}")
            continue
        before = _node_snapshot(nd)
        cfg = dict(nd.config or {})
        cfg["locked"] = True
        nd.config = cfg
        flag_modified(nd, "config")
        batch.upserted_nodes[nd.id] = nd
        batch.touch(nd.id)
        changed_n += 1
        batch.new_changeset_entries.append({"kind": "node_flag", "node_id": nd.id, "title": nd.title, "before": before})
    batch.results_lines.append(f"#{idx + 1} 已锁定 {changed_n} 个节点")
    batch.summary_tags.append("锁定")


async def dispatch_pin(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    raw_targets = _as_str_list(raw_op.get("targets") if "targets" in raw_op else raw_op.get("target"))
    pin_nodes: list[CanvasNode] = []
    for tok in raw_targets:
        nd = batch.resolve_node(tok)
        if nd is not None and not is_group_node(nd) and nd not in pin_nodes:
            pin_nodes.append(nd)
    if not pin_nodes:
        hint = _format_missing_node_hint(
            raw_targets[0] if raw_targets else None,
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=False,
        )
        batch.results_lines.append(f"#{idx + 1} pin 失败: 未找到目标节点{hint}")
        return

    raw_color_input = (
        raw_op.get("pin_colors")
        if "pin_colors" in raw_op
        else (
            raw_op.get("colors")
            if "colors" in raw_op
            else (raw_op.get("pin_color") if "pin_color" in raw_op else raw_op.get("color"))
        )
    )
    clean_colors, invalid_colors = normalize_pin_colors(raw_color_input)
    if invalid_colors:
        batch.results_lines.append(
            f"#{idx + 1} pin 失败: 不支持的图钉颜色 {invalid_colors}，合法颜色为: {', '.join(VALID_PIN_COLORS)}"
        )
        return

    updated_pins = 0
    for target in pin_nodes:
        err = await _check_node_writable(target, batch.deps)
        if err:
            batch.results_lines.append(f"#{idx + 1} pin 拒绝: {err}")
            continue
        before = _node_snapshot(target)
        cfg = dict(target.config or {})
        cfg["pin_colors"] = list(clean_colors)
        cfg["pin_color"] = clean_colors[0] if clean_colors else None
        target.config = cfg
        flag_modified(target, "config")
        batch.upserted_nodes[target.id] = target
        batch.record_op_node(idx, target.id)
        batch.touch(target.id)
        updated_pins += 1
        batch.new_changeset_entries.append(
            {
                "kind": "node_flag",
                "node_id": target.id,
                "title": target.title,
                "before": before,
            }
        )
    if updated_pins:
        label_c = ",".join(clean_colors) if clean_colors else "清空"
        batch.results_lines.append(f"#{idx + 1} 已更新 {updated_pins} 个节点的图钉标记 ({label_c})")
        batch.summary_tags.append("图钉标记")
