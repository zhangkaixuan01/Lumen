"""Semantic spatial placement, collision avoidance, group bounds, and DAG/grid layout engine."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from typing import Any

from app.agents.aliases import is_group_node
from app.agents.ops.serializers import _safe_float
from app.models.canvas import CanvasEdge, CanvasNode

DEFAULT_NODE_W = 280.0
DEFAULT_NODE_H = 260.0
GAP_X = 64.0
GAP_Y = 56.0
GROUP_PAD_X = 24.0
GROUP_PAD_TOP = 44.0
GROUP_PAD_BOTTOM = 24.0


def _estimate_node_dimensions(
    modality: str,
    params: dict[str, Any] | None = None,
    text: str = "",
) -> tuple[float, float]:
    """Estimate realistic card dimensions `(width, height)` matching React Flow node cards."""
    mod = (modality or "text").strip().lower()
    if mod == "audio":
        return 336.0, 212.0
    if mod == "text":
        tlen = len((text or "").strip())
        return 320.0, (360.0 if tlen > 240 else 272.0)
    p = params or {}
    ratio = str(p.get("ratio") or p.get("aspect_ratio") or "16:9").strip()
    ratio_dims: dict[str, tuple[float, float]] = {
        "16:9": (336.0, 232.0),
        "21:9": (378.0, 200.0),
        "9:16": (216.0, 396.0),
        "3:4": (248.0, 340.0),
        "2:3": (240.0, 352.0),
        "4:5": (256.0, 332.0),
        "4:3": (312.0, 256.0),
        "3:2": (324.0, 244.0),
        "1:1": (280.0, 288.0),
    }
    return ratio_dims.get(ratio, (336.0, 232.0))


def _node_box(n: CanvasNode) -> tuple[float, float, float, float]:
    w = float(n.width or (560.0 if is_group_node(n) else DEFAULT_NODE_W))
    h = float(n.height or (340.0 if is_group_node(n) else DEFAULT_NODE_H))
    return float(n.position_x), float(n.position_y), w, h


def _boxes_overlap(
    x: float,
    y: float,
    w: float,
    h: float,
    others: list[CanvasNode],
    ignore_ids: set[str] | None = None,
    target_group_id: str | None = None,
) -> bool:
    ign = ignore_ids or set()
    pad = 24.0
    for nd in others:
        if nd.id in ign:
            continue
        if is_group_node(nd):
            # Allow placing inside `target_group_id`, but avoid unrelated groups!
            if target_group_id and nd.id == target_group_id:
                continue
            ox, oy, ow, oh = _node_box(nd)
            if not (
                x + w + pad <= ox
                or ox + ow + pad <= x
                or y + h + pad <= oy
                or oy + oh + pad <= y
            ):
                return True
            continue
        ox, oy, ow, oh = _node_box(nd)
        if not (
            x + w + pad <= ox
            or ox + ow + pad <= x
            or y + h + pad <= oy
            or oy + oh + pad <= y
        ):
            return True
    return False


def _find_non_overlapping_pos(
    desired_x: float,
    desired_y: float,
    nodes: list[CanvasNode],
    *,
    w: float = DEFAULT_NODE_W,
    h: float = DEFAULT_NODE_H,
    ignore_ids: set[str] | None = None,
    target_group_id: str | None = None,
    prefer_axis: str = "column",
) -> tuple[float, float]:
    x, y = round(desired_x, 1), round(desired_y, 1)
    if not _boxes_overlap(x, y, w, h, nodes, ignore_ids, target_group_id):
        return x, y
    step_x = w + GAP_X
    step_y = h + GAP_Y
    # For 1-to-N `right_of`/`left_of` branches, stack in a vertical column before stepping X!
    if prefer_axis == "column":
        for row_k in range(1, 7):
            cy = y + row_k * step_y
            if not _boxes_overlap(x, cy, w, h, nodes, ignore_ids, target_group_id):
                return round(x, 1), round(cy, 1)
    elif prefer_axis == "row":
        for col_k in range(1, 7):
            cx = x + col_k * step_x
            if not _boxes_overlap(cx, y, w, h, nodes, ignore_ids, target_group_id):
                return round(cx, 1), round(y, 1)

    for radius in range(1, 14):
        candidates = [
            (x, y + radius * step_y),
            (x + radius * step_x, y),
            (x + radius * step_x, y + radius * step_y),
            (x, y - radius * step_y),
            (x - radius * step_x, y),
        ]
        for cx, cy in candidates:
            if not _boxes_overlap(cx, cy, w, h, nodes, ignore_ids, target_group_id):
                return round(cx, 1), round(cy, 1)
    return round(x + step_x, 1), round(y + step_y, 1)


def _find_containing_group(
    node_id: str, nodes: list[CanvasNode], removed_ids: set[str] | None = None
) -> CanvasNode | None:
    rem = removed_ids or set()
    for nd in nodes:
        if nd.id in rem:
            continue
        if is_group_node(nd):
            members = list(dict(nd.config or {}).get("member_node_ids") or [])
            if node_id in members:
                return nd
    return None


def _compute_semantic_position(
    *,
    placement: str | None,
    anchor_node: CanvasNode | None,
    nodes: list[CanvasNode],
    selected_ids: list[str],
    point_anchor: dict[str, float] | None,
    viewport_rect: dict[str, float] | None,
    node_w: float = DEFAULT_NODE_W,
    node_h: float = DEFAULT_NODE_H,
) -> tuple[float, float]:
    mode = (placement or "").strip().lower()
    media_nodes = [n for n in nodes if not is_group_node(n)]
    anchor_grp = (
        anchor_node
        if (anchor_node is not None and is_group_node(anchor_node))
        else (_find_containing_group(anchor_node.id, nodes) if anchor_node is not None else None)
    )
    tgt_grp_id = anchor_grp.id if anchor_grp is not None else None

    if mode == "at_anchor" and point_anchor and "x" in point_anchor and "y" in point_anchor:
        return _find_non_overlapping_pos(
            _safe_float(point_anchor["x"], 180.0),
            _safe_float(point_anchor["y"], 180.0),
            nodes,
            w=node_w,
            h=node_h,
        )

    if anchor_node is not None:
        ax, ay, aw, ah = _node_box(anchor_node)
        if mode == "left_of":
            return _find_non_overlapping_pos(
                ax - node_w - GAP_X,
                ay,
                nodes,
                w=node_w,
                h=node_h,
                target_group_id=tgt_grp_id,
                prefer_axis="column",
            )
        if mode == "below":
            return _find_non_overlapping_pos(
                ax,
                ay + ah + GAP_Y,
                nodes,
                w=node_w,
                h=node_h,
                target_group_id=tgt_grp_id,
                prefer_axis="row",
            )
        if mode == "above":
            return _find_non_overlapping_pos(
                ax,
                ay - node_h - GAP_Y,
                nodes,
                w=node_w,
                h=node_h,
                target_group_id=tgt_grp_id,
                prefer_axis="row",
            )
        if mode == "in_group" and is_group_node(anchor_node):
            members = list(dict(anchor_node.config or {}).get("member_node_ids") or [])
            by_id = {n.id: n for n in nodes}
            mem_nodes = [by_id[mid] for mid in members if mid in by_id]
            if mem_nodes:
                rx = max(_node_box(m)[0] + _node_box(m)[2] for m in mem_nodes) + GAP_X
                ry = min(m.position_y for m in mem_nodes)
                return _find_non_overlapping_pos(
                    rx,
                    ry,
                    nodes,
                    w=node_w,
                    h=node_h,
                    target_group_id=anchor_node.id,
                    prefer_axis="column",
                )
            return _find_non_overlapping_pos(
                ax + GROUP_PAD_X,
                ay + GROUP_PAD_TOP,
                nodes,
                w=node_w,
                h=node_h,
                target_group_id=anchor_node.id,
            )
        return _find_non_overlapping_pos(
            ax + aw + GAP_X,
            ay,
            nodes,
            w=node_w,
            h=node_h,
            target_group_id=tgt_grp_id,
            prefer_axis="column",
        )

    if mode == "near_selection" or (not mode and selected_ids):
        sel_nodes = [n for n in media_nodes if n.id in set(selected_ids)]
        if sel_nodes:
            rx = max(_node_box(n)[0] + _node_box(n)[2] for n in sel_nodes) + GAP_X
            avg_y = sum(n.position_y for n in sel_nodes) / len(sel_nodes)
            sel_grp = _find_containing_group(sel_nodes[0].id, nodes)
            return _find_non_overlapping_pos(
                rx,
                avg_y,
                nodes,
                w=node_w,
                h=node_h,
                target_group_id=sel_grp.id if sel_grp else None,
                prefer_axis="column",
            )

    if mode == "in_view" and viewport_rect:
        cx = _safe_float(viewport_rect.get("cx", viewport_rect.get("x", 180.0)), 180.0) - node_w / 2
        cy = _safe_float(viewport_rect.get("cy", viewport_rect.get("y", 180.0)), 180.0) - node_h / 2
        return _find_non_overlapping_pos(cx, cy, nodes, w=node_w, h=node_h)

    if point_anchor and "x" in point_anchor and "y" in point_anchor:
        return _find_non_overlapping_pos(
            _safe_float(point_anchor["x"], 180.0),
            _safe_float(point_anchor["y"], 180.0),
            nodes,
            w=node_w,
            h=node_h,
        )

    if viewport_rect and not media_nodes:
        cx = _safe_float(viewport_rect.get("cx"), 240.0) - node_w / 2
        cy = _safe_float(viewport_rect.get("cy"), 200.0) - node_h / 2
        return round(cx, 1), round(cy, 1)

    if media_nodes:
        min_x = min(n.position_x for n in media_nodes)
        max_y = max(_node_box(n)[1] + _node_box(n)[3] for n in media_nodes)
        return _find_non_overlapping_pos(
            min_x, max_y + GAP_Y, nodes, w=node_w, h=node_h, prefer_axis="row"
        )

    return 180.0, 180.0


def _recompute_group_bounds(group: CanvasNode, by_id: dict[str, CanvasNode]) -> None:
    cfg = dict(group.config or {})
    members = [
        by_id[mid]
        for mid in list(cfg.get("member_node_ids") or [])
        if mid in by_id and not is_group_node(by_id[mid])
    ]
    if not members:
        return
    min_x = min(m.position_x for m in members) - GROUP_PAD_X
    min_y = min(m.position_y for m in members) - GROUP_PAD_TOP
    max_x = max(_node_box(m)[0] + _node_box(m)[2] for m in members) + GROUP_PAD_X
    max_y = max(_node_box(m)[1] + _node_box(m)[3] for m in members) + GROUP_PAD_BOTTOM
    group.position_x = round(min_x, 1)
    group.position_y = round(min_y, 1)
    group.width = round(max(360.0, max_x - min_x), 1)
    group.height = round(max(290.0, max_y - min_y), 1)


def apply_auto_layout(
    *,
    mode: str,
    movable: list[CanvasNode],
    all_edges: list[CanvasEdge],
    removed_edge_ids: set[str],
    by_id: dict[str, CanvasNode],
    origin_x: float,
    origin_y: float,
    layout_obstacles: list[CanvasNode],
    layout_grp_id: str | None,
) -> list[dict[str, Any]]:
    """Arrange `movable` nodes in `flow` (DAG topological + barycenter), `row`, or `grid` mode.
    Returns `before_positions` snapshot list for revert changeset tracking.
    """
    before_positions: list[dict[str, Any]] = []
    m_set = {n.id for n in movable}

    if mode == "flow":
        indeg: dict[str, int] = {n.id: 0 for n in movable}
        adj: dict[str, list[str]] = defaultdict(list)
        parents_of: dict[str, list[str]] = defaultdict(list)
        for e in all_edges:
            if e.id in removed_edge_ids:
                continue
            if e.source_node_id in m_set and e.target_node_id in m_set:
                adj[e.source_node_id].append(e.target_node_id)
                parents_of[e.target_node_id].append(e.source_node_id)
                indeg[e.target_node_id] += 1
        q: deque[str] = deque([nid for nid, d in indeg.items() if d == 0])
        layer: dict[str, int] = {nid: 0 for nid in q}
        visited_order: set[str] = set()
        while q:
            cur = q.popleft()
            visited_order.add(cur)
            for nxt in adj[cur]:
                layer[nxt] = max(layer.get(nxt, 0), layer[cur] + 1)
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    q.append(nxt)
        next_cycle_col = (max(layer.values()) + 1) if layer else 0
        for n in movable:
            if n.id not in visited_order:
                layer[n.id] = next_cycle_col
                next_cycle_col += 1
        cols: dict[int, list[CanvasNode]] = defaultdict(list)
        for n in movable:
            cols[layer[n.id]].append(n)
        for n in movable:
            before_positions.append({"node_id": n.id, "x": n.position_x, "y": n.position_y})
        col_heights = {
            c_idx: sum(_node_box(nd)[3] for nd in c_list) + GAP_Y * max(0, len(c_list) - 1)
            for c_idx, c_list in cols.items()
        }
        max_col_h = max(col_heights.values(), default=0.0)
        cur_x = origin_x
        for col_idx in sorted(cols.keys()):
            col_nodes = cols[col_idx]
            if col_idx > 0:
                col_nodes.sort(
                    key=lambda nd: (
                        sum(by_id[p].position_y for p in parents_of[nd.id] if p in by_id)
                        / len(parents_of[nd.id])
                        if parents_of[nd.id]
                        else nd.position_y
                    )
                )
            col_w = max(_node_box(nd)[2] for nd in col_nodes)
            cur_y = origin_y + max(0.0, round((max_col_h - col_heights[col_idx]) / 2.0, 1))
            for nd in col_nodes:
                _, _, nw, nh = _node_box(nd)
                px, py = _find_non_overlapping_pos(
                    cur_x,
                    cur_y,
                    layout_obstacles,
                    w=nw,
                    h=nh,
                    target_group_id=layout_grp_id,
                    prefer_axis="column",
                )
                nd.position_x = px
                nd.position_y = py
                cur_y = py + nh + GAP_Y
                layout_obstacles.append(nd)
            cur_x += col_w + GAP_X + 20.0
    elif mode == "row":
        cur_x = origin_x
        for nd in movable:
            _, _, nw, nh = _node_box(nd)
            before_positions.append({"node_id": nd.id, "x": nd.position_x, "y": nd.position_y})
            px, py = _find_non_overlapping_pos(
                cur_x,
                origin_y,
                layout_obstacles,
                w=nw,
                h=nh,
                target_group_id=layout_grp_id,
                prefer_axis="row",
            )
            nd.position_x = px
            nd.position_y = py
            cur_x = px + nw + GAP_X
            layout_obstacles.append(nd)
    else:
        cols_n = max(2, min(4, math.ceil(math.sqrt(len(movable)))))
        col_w = max(_node_box(nd)[2] for nd in movable)
        row_h = max(_node_box(nd)[3] for nd in movable)
        for i, nd in enumerate(movable):
            _, _, nw, nh = _node_box(nd)
            before_positions.append({"node_id": nd.id, "x": nd.position_x, "y": nd.position_y})
            r, c = divmod(i, cols_n)
            px, py = _find_non_overlapping_pos(
                origin_x + c * (col_w + GAP_X),
                origin_y + r * (row_h + GAP_Y),
                layout_obstacles,
                w=nw,
                h=nh,
                target_group_id=layout_grp_id,
                prefer_axis="column",
            )
            nd.position_x = px
            nd.position_y = py
            layout_obstacles.append(nd)

    return before_positions
