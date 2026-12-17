"""Semantic spatial placement, collision avoidance, group push-apart solver, and creative layouts."""

from __future__ import annotations

import heapq
import math
import re
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Any

from sqlalchemy import inspect as sa_inspect

from app.agents.ops.serializers import _safe_float
from app.models.canvas import CanvasEdge, CanvasNode

DEFAULT_NODE_W = 280.0
DEFAULT_NODE_H = 260.0
GAP_X = 64.0
GAP_Y = 56.0
SUBGRID_GAP_X = 48.0
COMPACT_AUDIO_GAP_Y = 32.0
MAX_SUBGRID_COL_SPAN_Y = 860.0
MASONRY_GAP = 36.0
GROUP_PAD_X = 24.0
GROUP_PAD_TOP = 44.0
GROUP_PAD_BOTTOM = 24.0
GROUP_GUTTER = 120.0
MAX_VIEWPORT_DIM = 20000.0
MAX_VIEWPORT_CANDIDATES = 400

_SHOT_NUM_RE = re.compile(r"(?:第|镜头|分镜|shot\s*|scene\s*|#)\s*0*(\d+)", re.IGNORECASE)
_SUBTITLE_HINT_RE = re.compile(r"(?:字幕|subtitle|\.srt\b|时间轴|台词轴)", re.IGNORECASE)


def _infer_ratio_bucket(width: float, height: float) -> str:
    if width <= 0 or height <= 0:
        return "16:9"
    ar = width / height
    buckets = {
        "21:9": 21.0 / 9.0,
        "16:9": 16.0 / 9.0,
        "3:2": 3.0 / 2.0,
        "4:3": 4.0 / 3.0,
        "1:1": 1.0,
        "4:5": 4.0 / 5.0,
        "3:4": 3.0 / 4.0,
        "2:3": 2.0 / 3.0,
        "9:16": 9.0 / 16.0,
    }
    return min(buckets.keys(), key=lambda k: abs(math.log(ar / buckets[k])))


def _estimate_node_dimensions(
    modality: str,
    params: dict[str, Any] | None = None,
    text: str = "",
    output: dict[str, Any] | None = None,
    *,
    default_ratio: str | None = None,
) -> tuple[float, float]:
    """Estimate realistic card dimensions `(width, height)` matching React Flow node cards."""
    mod = (modality or "text").strip().lower()
    if mod == "audio":
        return 336.0, 212.0
    if mod == "text":
        tlen = len((text or "").strip())
        return 320.0, (360.0 if tlen > 240 else 272.0)
    p = params or {}
    out = output or {}
    ratio = str(
        p.get("ratio") or p.get("aspect_ratio") or out.get("ratio") or ""
    ).strip()
    if not ratio:
        ow = _safe_float(out.get("width"), 0.0)
        oh = _safe_float(out.get("height"), 0.0)
        if ow > 0 and oh > 0:
            ratio = _infer_ratio_bucket(ow, oh)
        elif default_ratio and str(default_ratio).strip():
            ratio = str(default_ratio).strip()
        else:
            ratio = "1:1" if mod == "image" else "16:9"
    ratio_dims: dict[str, tuple[float, float]] = {
        "16:9": (336.0, 232.0),
        "21:9": (378.0, 200.0),
        "9:16": (216.0, 396.0),
        "3:4": (248.0, 340.0),
        "2:3": (240.0, 352.0),
        "4:5": (256.0, 332.0),
        "4:3": (312.0, 256.0),
        "3:2": (324.0, 244.0),
        "1:1": (264.0, 264.0),
    }
    default_dim = (264.0, 264.0) if mod == "image" else (336.0, 232.0)
    return ratio_dims.get(ratio, default_dim)


def _safe_loaded_attr(n: Any, attr: str, default: Any = None) -> Any:
    insp = sa_inspect(n, raiseerr=False)
    if insp is not None and (
        attr in insp.unloaded or attr in getattr(insp, "expired_attributes", ())
    ):
        if attr == "id" and insp.identity:
            return insp.identity[0]
        return n.__dict__.get(attr, default)
    return getattr(n, attr, default)


def _safe_node_id(n: Any) -> str:
    insp = sa_inspect(n, raiseerr=False)
    if insp is not None and getattr(insp, "identity", None):
        return str(insp.identity[0] or "")
    return str(_safe_loaded_attr(n, "id", "") or "")


def _safe_edge_attr(e: Any, attr: str) -> str:
    if attr == "id":
        insp = sa_inspect(e, raiseerr=False)
        if insp is not None and getattr(insp, "identity", None):
            return str(insp.identity[0] or "")
    return str(_safe_loaded_attr(e, attr, "") or "")


def is_group_node(n: CanvasNode) -> bool:
    return bool(dict(_safe_loaded_attr(n, "config") or {}).get("is_group"))


def get_node_dimensions(n: CanvasNode) -> tuple[float, float]:
    """Return real `(width, height)` of `n` when set, falling back to modality/ratio estimate."""
    raw_w = _safe_float(_safe_loaded_attr(n, "width"), 0.0)
    raw_h = _safe_float(_safe_loaded_attr(n, "height"), 0.0)
    if is_group_node(n):
        return (raw_w if raw_w > 0 else 560.0), (raw_h if raw_h > 0 else 340.0)
    if raw_w > 0 and raw_h > 0:
        return raw_w, raw_h
    cfg = dict(_safe_loaded_attr(n, "config") or {})
    out = dict(_safe_loaded_attr(n, "output") or {})
    params = cfg.get("params") if isinstance(cfg.get("params"), dict) else None
    est_w, est_h = _estimate_node_dimensions(
        _safe_loaded_attr(n, "node_type") or "text",
        params,
        str(out.get("text") or ""),
        out,
    )
    return (raw_w if raw_w > 0 else est_w), (raw_h if raw_h > 0 else est_h)


def _is_preprocess_or_derived_node(n: CanvasNode) -> bool:
    """Return True if `n` is an uploaded asset or derived preprocess slice
    (`extract_audio`, `extract_video_frame`, `audio_clip`, `video_clip`, `image_process`).
    """
    if is_group_node(n):
        return False
    cfg = dict(_safe_loaded_attr(n, "config") or {})
    params = cfg.get("params") if isinstance(cfg.get("params"), dict) else {}
    out = dict(_safe_loaded_attr(n, "output") or {})
    src = str(
        out.get("source") or cfg.get("source") or (params or {}).get("source") or ""
    ).strip().lower()
    if bool(cfg.get("is_uploaded") or (params or {}).get("is_uploaded")):
        return True
    if src in ("upload", "clip", "extracted"):
        return True
    if (
        str(_safe_loaded_attr(n, "status") or "").lower() == "done"
        and not str(cfg.get("model") or "").strip()
        and str(_safe_loaded_attr(n, "node_type") or "").lower() in ("image", "video", "audio")
    ):
        return True
    return False


def _node_box(n: CanvasNode) -> tuple[float, float, float, float]:
    w, h = get_node_dimensions(n)
    px = _safe_float(_safe_loaded_attr(n, "position_x", 0.0), 0.0)
    py = _safe_float(_safe_loaded_attr(n, "position_y", 0.0), 0.0)
    return px, py, w, h


def _build_obstacle_boxes(
    others: list[CanvasNode],
    ignore_ids: set[str] | None = None,
    target_group_id: str | None = None,
) -> list[tuple[float, float, float, float]]:
    ign = ignore_ids or set()
    boxes: list[tuple[float, float, float, float]] = []
    for nd in others:
        nd_id = _safe_loaded_attr(nd, "id", "")
        if nd_id in ign:
            continue
        if target_group_id and nd_id == target_group_id and is_group_node(nd):
            continue
        boxes.append(_node_box(nd))
    return boxes


def _boxes_overlap_tuples(
    x: float,
    y: float,
    w: float,
    h: float,
    boxes: list[tuple[float, float, float, float]],
    pad: float = 24.0,
) -> bool:
    xw_pad = x + w + pad
    yh_pad = y + h + pad
    for ox, oy, ow, oh in boxes:
        if not (xw_pad <= ox or ox + ow + pad <= x or yh_pad <= oy or oy + oh + pad <= y):
            return True
    return False


def _boxes_overlap(
    x: float,
    y: float,
    w: float,
    h: float,
    others: list[CanvasNode],
    ignore_ids: set[str] | None = None,
    target_group_id: str | None = None,
) -> bool:
    return _boxes_overlap_tuples(
        x, y, w, h, _build_obstacle_boxes(others, ignore_ids, target_group_id), pad=24.0
    )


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
    precomputed_boxes: list[tuple[float, float, float, float]] | None = None,
) -> tuple[float, float]:
    obs_boxes = (
        precomputed_boxes
        if precomputed_boxes is not None
        else _build_obstacle_boxes(nodes, ignore_ids, target_group_id)
    )
    x, y = round(desired_x, 1), round(desired_y, 1)
    if not _boxes_overlap_tuples(x, y, w, h, obs_boxes):
        return x, y
    step_x = w + GAP_X
    step_y = h + GAP_Y
    # For 1-to-N `right_of`/`left_of` branches, pack into a compact 2-column sub-grid
    # (using tighter vertical gaps for compact audio cards) instead of a 1,800px+ single tower!
    if prefer_axis == "column":
        ign_set = ignore_ids or set()
        active_media_nodes = [
            nd
            for nd in nodes
            if _safe_loaded_attr(nd, "id", "") not in ign_set
            and not (
                target_group_id
                and _safe_loaded_attr(nd, "id", "") == target_group_id
                and is_group_node(nd)
            )
            and not is_group_node(nd)
        ]
        cx = x
        for sub_col_idx in range(3):
            if sub_col_idx > 0 and not _boxes_overlap_tuples(cx, y, w, h, obs_boxes):
                return round(cx, 1), round(y, 1)
            col_obs = [
                b
                for b in obs_boxes
                if not (cx + w + 24.0 <= b[0] or b[0] + b[2] + 24.0 <= cx)
            ]
            band_items = [
                b for b in col_obs if b[1] + b[3] > y - 24.0 and b[1] < y + 960.0
            ]
            band_preprocess_cnt = 0
            for nd in active_media_nodes:
                nd_x, nd_y, nd_w, nd_h = _node_box(nd)
                if (
                    not (cx + w + 24.0 <= nd_x or nd_x + nd_w + 24.0 <= cx)
                    and nd_y + nd_h > y - 24.0
                    and nd_y < y + 960.0
                    and _is_preprocess_or_derived_node(nd)
                ):
                    band_preprocess_cnt += 1
            has_preprocess_band = band_preprocess_cnt >= 2
            cand_ys: list[float] = []
            for _ox, oy, _ow, oh in col_obs:
                if oy + oh >= y - 40.0:
                    if oh <= 260.0 and h <= 260.0:
                        v_gap = COMPACT_AUDIO_GAP_Y
                    elif oh <= 260.0 or h <= 260.0 or h > 410.0:
                        v_gap = 36.0
                    else:
                        v_gap = GAP_Y
                    cand_ys.append(max(y, round(oy + oh + v_gap, 1)))
            cand_ys.append(round(y + step_y, 1))
            for cy in sorted(set(cand_ys)):
                within_two_rows = len(band_items) <= 1 and (cy - y) <= max(
                    step_y * 1.35, 520.0
                )
                within_compact_three = (
                    len(band_items) == 2 and (cy + h - y) <= MAX_SUBGRID_COL_SPAN_Y
                )
                within_generative_three = (
                    not has_preprocess_band
                    and len(band_items) == 2
                    and (cy - y) <= max(step_y * 2.35, 980.0)
                )
                if not (
                    within_two_rows or within_compact_three or within_generative_three
                ):
                    continue
                if not _boxes_overlap_tuples(cx, cy, w, h, obs_boxes):
                    return round(cx, 1), round(cy, 1)
            band_max_right = max((b[0] + b[2] for b in band_items), default=cx + w)
            cx = round(max(cx + w + SUBGRID_GAP_X, band_max_right + SUBGRID_GAP_X), 1)
    elif prefer_axis == "row":
        for col_k in range(1, 7):
            cx = x + col_k * step_x
            if not _boxes_overlap_tuples(cx, y, w, h, obs_boxes):
                return round(cx, 1), round(y, 1)

    for radius in range(1, 16):
        candidates = [
            (x, y + radius * step_y),
            (x + radius * step_x, y),
            (x + radius * step_x, y + radius * step_y),
            (x, y - radius * step_y),
            (x - radius * step_x, y),
        ]
        for cx, cy in candidates:
            if not _boxes_overlap_tuples(cx, cy, w, h, obs_boxes):
                return round(cx, 1), round(cy, 1)
    return round(x + step_x, 1), round(y + step_y, 1)


def _parse_finite_viewport_num(val: Any) -> tuple[float | None, bool]:
    if val is None:
        return None, True
    if isinstance(val, bool):
        return None, False
    try:
        f = float(val)
    except (ValueError, TypeError):
        return None, False
    if not math.isfinite(f):
        return None, False
    return f, True


def _parse_viewport_rect(
    viewport_rect: dict[str, Any] | None,
) -> tuple[float, float, float, float, float, float] | None:
    """Normalize `viewport_rect` (`{x, y, w, h}` or `{cx, cy, w, h}`) to `(vx, vy, vw, vh, cx, cy)`.

    Rejects non-finite (`NaN`/`Inf`) coordinates and clamps viewport width/height to `MAX_VIEWPORT_DIM`.
    """
    if not isinstance(viewport_rect, dict) or not viewport_rect:
        return None
    raw_w = viewport_rect.get("w", viewport_rect.get("width"))
    raw_h = viewport_rect.get("h", viewport_rect.get("height"))
    parsed_w, ok_w = _parse_finite_viewport_num(raw_w)
    parsed_h, ok_h = _parse_finite_viewport_num(raw_h)
    if not ok_w or not ok_h:
        return None
    vw = 1280.0 if (parsed_w is None or parsed_w <= 0.0) else min(MAX_VIEWPORT_DIM, parsed_w)
    vh = 800.0 if (parsed_h is None or parsed_h <= 0.0) else min(MAX_VIEWPORT_DIM, parsed_h)

    has_xy = "x" in viewport_rect and "y" in viewport_rect
    has_cxy = "cx" in viewport_rect and "cy" in viewport_rect
    if has_xy:
        vx_p, ok_x = _parse_finite_viewport_num(viewport_rect.get("x"))
        vy_p, ok_y = _parse_finite_viewport_num(viewport_rect.get("y"))
        cx_p, ok_cx = _parse_finite_viewport_num(viewport_rect.get("cx"))
        cy_p, ok_cy = _parse_finite_viewport_num(viewport_rect.get("cy"))
        if not (ok_x and ok_y and ok_cx and ok_cy):
            return None
        vx = 0.0 if vx_p is None else vx_p
        vy = 0.0 if vy_p is None else vy_p
        cx = (vx + vw / 2.0) if cx_p is None else cx_p
        cy = (vy + vh / 2.0) if cy_p is None else cy_p
        return vx, vy, vw, vh, cx, cy
    if has_cxy:
        cx_p, ok_cx = _parse_finite_viewport_num(viewport_rect.get("cx"))
        cy_p, ok_cy = _parse_finite_viewport_num(viewport_rect.get("cy"))
        if not (ok_cx and ok_cy):
            return None
        cx = 240.0 if cx_p is None else cx_p
        cy = 200.0 if cy_p is None else cy_p
        return cx - vw / 2.0, cy - vh / 2.0, vw, vh, cx, cy
    return None


def _find_pos_inside_viewport(
    viewport_rect: dict[str, Any] | None,
    nodes: list[CanvasNode],
    *,
    w: float,
    h: float,
    prefer_center: bool = False,
) -> tuple[float, float] | None:
    """Search for a non-overlapping `(x, y)` strictly inside `viewport_rect` (bounded candidate budget)."""
    parsed = _parse_viewport_rect(viewport_rect)
    if parsed is None:
        return None
    vx, vy, vw, vh, cx, cy = parsed

    candidates: list[tuple[float, float]] = []
    center_x = cx - w / 2.0
    center_y = cy - h / 2.0
    if prefer_center:
        candidates.append((center_x, center_y))

    if vw >= w and vh >= h:
        pad_x = min(48.0, max(16.0, (vw - w) * 0.06))
        pad_y = min(48.0, max(16.0, (vh - h) * 0.06))
        min_cx = vx + pad_x
        max_cx = max(min_cx, vx + vw - w - pad_x * 0.5)
        min_cy = vy + pad_y
        max_cy = max(min_cy, vy + vh - h - pad_y * 0.5)
        span_x = max(0.0, max_cx - min_cx)
        span_y = max(0.0, max_cy - min_cy)

        def _append_bounded_grid(base_sx: float, base_sy: float, pass_budget: int) -> None:
            sx = max(1.0, base_sx)
            sy = max(1.0, base_sy)
            cols = int(span_x / sx) + 1
            rows = int(span_y / sy) + 1
            if cols * rows > pass_budget:
                scale = math.sqrt((cols * rows) / float(pass_budget))
                sx *= scale
                sy *= scale
            added = 0
            ry = min_cy
            while ry <= max_cy + 0.5 and added < pass_budget and len(candidates) < MAX_VIEWPORT_CANDIDATES:
                rx = min_cx
                while rx <= max_cx + 0.5 and added < pass_budget and len(candidates) < MAX_VIEWPORT_CANDIDATES:
                    candidates.append((rx, ry))
                    added += 1
                    rx += sx
                ry += sy

        # Pass 1: clean grid steps `(w + GAP_X, h + GAP_Y)` starting near top-left of viewport
        _append_bounded_grid(max(120.0, w + GAP_X), max(100.0, h + GAP_Y), 200)

        if not prefer_center and len(candidates) < MAX_VIEWPORT_CANDIDATES:
            candidates.append(
                (max(min_cx, min(max_cx, center_x)), max(min_cy, min(max_cy, center_y)))
            )

        # Pass 2: finer half-grid scan inside viewport before giving up
        remaining_budget = max(0, MAX_VIEWPORT_CANDIDATES - len(candidates))
        if remaining_budget > 0:
            _append_bounded_grid(
                max(80.0, (w + GAP_X) * 0.5),
                max(72.0, (h + GAP_Y) * 0.5),
                min(190, remaining_budget),
            )
    else:
        # Zoomed tightly: test viewport center directly
        candidates.append((center_x, center_y))

    obs_boxes = _build_obstacle_boxes(nodes)
    seen: set[tuple[float, float]] = set()
    for cand_x, cand_y in candidates[:MAX_VIEWPORT_CANDIDATES]:
        rx_r, ry_r = round(cand_x, 1), round(cand_y, 1)
        if (rx_r, ry_r) in seen:
            continue
        seen.add((rx_r, ry_r))
        if not _boxes_overlap_tuples(rx_r, ry_r, w, h, obs_boxes):
            return rx_r, ry_r
    return None


def _find_containing_group(
    node_id: str, nodes: list[CanvasNode], removed_ids: set[str] | None = None
) -> CanvasNode | None:
    rem = removed_ids or set()
    for nd in nodes:
        nd_id = _safe_loaded_attr(nd, "id", "")
        if nd_id in rem:
            continue
        if is_group_node(nd):
            members = list(dict(_safe_loaded_attr(nd, "config") or {}).get("member_node_ids") or [])
            if node_id in members:
                return nd
    return None


def compute_downstream_stage_x(
    up_nodes: list[CanvasNode],
    all_nodes: list[CanvasNode],
    *,
    gap_x: float = GAP_X,
    target_group_id: str | None = None,
) -> float:
    """Compute `+X` downstream stage column to the right of `up_nodes`, clearing any 2-column preprocess sub-grid."""
    up_media = [u for u in up_nodes if not is_group_node(u)]
    if not up_media:
        return 180.0
    base_rx = max(_node_box(u)[0] + _node_box(u)[2] for u in up_media) + gap_x
    if not any(_is_preprocess_or_derived_node(u) for u in up_media):
        return base_rx

    up_ids = {_safe_loaded_attr(u, "id", "") for u in up_media}
    u_min_x = min(_node_box(u)[0] for u in up_media)
    u_min_y = min(_node_box(u)[1] for u in up_media)
    u_max_b = max(_node_box(u)[1] + _node_box(u)[3] for u in up_media)
    rx = base_rx
    for nd in all_nodes:
        nd_id = _safe_loaded_attr(nd, "id", "")
        if nd_id in up_ids or is_group_node(nd) or not _is_preprocess_or_derived_node(nd):
            continue
        nd_grp = _find_containing_group(nd_id, all_nodes)
        nd_grp_id = _safe_loaded_attr(nd_grp, "id", None) if nd_grp is not None else None
        if nd_grp_id != target_group_id:
            continue
        nx, ny, nw, nh = _node_box(nd)
        if u_min_x - 24.0 <= nx <= base_rx + 140.0 and not (
            ny + nh < u_min_y - 160.0 or ny > u_max_b + 520.0
        ):
            rx = max(rx, nx + nw + gap_x)
    return rx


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
    modality: str | None = None,
    upstream_nodes: list[CanvasNode] | None = None,
) -> tuple[float, float]:
    mode = (placement or "").strip().lower()
    media_nodes = [n for n in nodes if not is_group_node(n)]
    anchor_grp = (
        anchor_node
        if (anchor_node is not None and is_group_node(anchor_node))
        else (
            _find_containing_group(str(_safe_loaded_attr(anchor_node, "id", "")), nodes)
            if anchor_node is not None
            else None
        )
    )
    tgt_grp_id = (
        None
        if mode == "outside_group"
        else (_safe_loaded_attr(anchor_grp, "id", None) if anchor_grp is not None else None)
    )

    if mode == "at_anchor" and point_anchor and "x" in point_anchor and "y" in point_anchor:
        return _find_non_overlapping_pos(
            _safe_float(point_anchor["x"], 180.0),
            _safe_float(point_anchor["y"], 180.0),
            nodes,
            w=node_w,
            h=node_h,
        )

    if anchor_node is None and not mode and upstream_nodes:
        up_media = [u for u in upstream_nodes if not is_group_node(u)]
        if up_media:
            up_min_y = min(_node_box(u)[1] for u in up_media)
            up_max_b = max(_node_box(u)[1] + _node_box(u)[3] for u in up_media)
            center_y = max(up_min_y, (up_min_y + up_max_b) / 2.0 - node_h / 2.0)
            up_grps = [
                _find_containing_group(str(_safe_loaded_attr(u, "id", "")), nodes) for u in up_media
            ]
            first_up_gid = _safe_loaded_attr(up_grps[0], "id", None) if (up_grps and up_grps[0] is not None) else None
            up_tgt_grp = (
                first_up_gid
                if (
                    first_up_gid is not None
                    and all(
                        g is not None and _safe_loaded_attr(g, "id", None) == first_up_gid
                        for g in up_grps
                    )
                )
                else None
            )
            rx = compute_downstream_stage_x(
                up_media, nodes, gap_x=GAP_X, target_group_id=up_tgt_grp
            )
            return _find_non_overlapping_pos(
                rx,
                center_y,
                nodes,
                w=node_w,
                h=node_h,
                target_group_id=up_tgt_grp,
                prefer_axis="column",
            )

    if anchor_node is not None:
        if mode == "outside_group" and anchor_grp is not None:
            gx, gy, gw, _ = _node_box(anchor_grp)
            return _find_non_overlapping_pos(
                gx + gw + GROUP_GUTTER,
                gy + GROUP_PAD_TOP,
                nodes,
                w=node_w,
                h=node_h,
                target_group_id=None,
                prefer_axis="column",
            )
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
            anchor_id = _safe_loaded_attr(anchor_node, "id", None)
            members = list(
                dict(_safe_loaded_attr(anchor_node, "config") or {}).get("member_node_ids") or []
            )
            by_id = {_safe_loaded_attr(n, "id", ""): n for n in nodes}
            mem_nodes = [by_id[mid] for mid in members if mid in by_id]
            if mem_nodes:
                rx = max(_node_box(m)[0] + _node_box(m)[2] for m in mem_nodes) + GAP_X
                ry = min(_node_box(m)[1] for m in mem_nodes)
                return _find_non_overlapping_pos(
                    rx,
                    ry,
                    nodes,
                    w=node_w,
                    h=node_h,
                    target_group_id=anchor_id,
                    prefer_axis="column",
                )
            return _find_non_overlapping_pos(
                ax + GROUP_PAD_X,
                ay + GROUP_PAD_TOP,
                nodes,
                w=node_w,
                h=node_h,
                target_group_id=anchor_id,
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
        sel_nodes = [n for n in media_nodes if _safe_loaded_attr(n, "id", "") in set(selected_ids)]
        if sel_nodes:
            sel_min_x = min(_node_box(n)[0] for n in sel_nodes)
            sel_max_r = max(_node_box(n)[0] + _node_box(n)[2] for n in sel_nodes)
            sel_min_y = min(_node_box(n)[1] for n in sel_nodes)
            sel_max_b = max(_node_box(n)[1] + _node_box(n)[3] for n in sel_nodes)
            span_w = sel_max_r - sel_min_x
            span_h = max(1.0, sel_max_b - sel_min_y)
            avg_single_w = sum(_node_box(n)[2] for n in sel_nodes) / len(sel_nodes)
            centers_x = [_node_box(n)[0] + _node_box(n)[2] / 2.0 for n in sel_nodes]
            centers_y = [_node_box(n)[1] + _node_box(n)[3] / 2.0 for n in sel_nodes]
            center_spread_x = max(centers_x) - min(centers_x)
            center_spread_y = max(centers_y) - min(centers_y)
            is_horizontal_strip = (
                len(sel_nodes) >= 2
                and span_w > 1.5 * avg_single_w
                and (
                    span_w > 1.3 * span_h
                    or center_spread_x >= max(160.0, center_spread_y * 2.0)
                )
            )
            if not mode and is_horizontal_strip and (modality or "").strip().lower() == "text":
                return _find_non_overlapping_pos(
                    sel_min_x,
                    sel_max_b + GAP_Y,
                    nodes,
                    w=node_w,
                    h=node_h,
                    target_group_id=None,
                    prefer_axis="row",
                )
            rx = sel_max_r + GAP_X
            center_y = max(sel_min_y, (sel_min_y + sel_max_b) / 2.0 - node_h / 2.0)
            return _find_non_overlapping_pos(
                rx,
                center_y,
                nodes,
                w=node_w,
                h=node_h,
                target_group_id=None,
                prefer_axis="column",
            )

    if mode == "in_view" and viewport_rect:
        vp_hit = _find_pos_inside_viewport(
            viewport_rect, nodes, w=node_w, h=node_h, prefer_center=True
        )
        if vp_hit is not None:
            return vp_hit
        parsed = _parse_viewport_rect(viewport_rect)
        if parsed is not None:
            _, _, _, _, cx, cy = parsed
            return _find_non_overlapping_pos(
                cx - node_w / 2.0, cy - node_h / 2.0, nodes, w=node_w, h=node_h
            )

    if point_anchor and "x" in point_anchor and "y" in point_anchor:
        return _find_non_overlapping_pos(
            _safe_float(point_anchor["x"], 180.0),
            _safe_float(point_anchor["y"], 180.0),
            nodes,
            w=node_w,
            h=node_h,
        )

    if viewport_rect and not media_nodes:
        parsed = _parse_viewport_rect(viewport_rect)
        if parsed is not None:
            _, _, _, _, cx, cy = parsed
            return round(cx - node_w / 2.0, 1), round(cy - node_h / 2.0, 1)

    # Viewport-first placement on non-empty canvas (`#08`) before falling back to `(min_x, max_y + GAP_Y)`!
    if viewport_rect and media_nodes:
        vp_hit = _find_pos_inside_viewport(
            viewport_rect, nodes, w=node_w, h=node_h, prefer_center=False
        )
        if vp_hit is not None:
            return vp_hit

    if media_nodes:
        min_x = min(_node_box(n)[0] for n in media_nodes)
        max_y = max(_node_box(n)[1] + _node_box(n)[3] for n in media_nodes)
        return _find_non_overlapping_pos(
            min_x, max_y + GAP_Y, nodes, w=node_w, h=node_h, prefer_axis="row"
        )

    return 180.0, 180.0


def _rects_overlap(
    ax: float,
    ay: float,
    aw: float,
    ah: float,
    bx: float,
    by: float,
    bw: float,
    bh: float,
    pad: float = 0.0,
) -> bool:
    return not (
        ax + aw + pad <= bx
        or bx + bw + pad <= ax
        or ay + ah + pad <= by
        or by + bh + pad <= ay
    )


def _compute_push_delta(
    sx: float,
    sy: float,
    sw: float,
    sh: float,
    ox: float,
    oy: float,
    ow: float,
    oh: float,
    *,
    exp_r: float,
    exp_b: float,
    exp_l: float,
    exp_t: float,
    gutter: float = GROUP_GUTTER,
) -> tuple[float, float]:
    """Compute minimum-magnitude axis-aligned escape `(dx, dy)` aligned with `obs`'s relative hemisphere."""
    scx, scy = sx + sw / 2.0, sy + sh / 2.0
    ocx, ocy = ox + ow / 2.0, oy + oh / 2.0
    rel_x = ocx - scx
    rel_y = ocy - scy
    eps = 0.5

    dx_right = round((sx + sw + gutter) - ox, 1)
    dx_left = round((sx - gutter - ow) - ox, 1)
    dy_down = round((sy + sh + gutter) - oy, 1)
    dy_up = round((sy - gutter - oh) - oy, 1)

    all_candidates: list[tuple[str, float, float, bool]] = [
        ("right", dx_right, 0.0, rel_x >= -eps),
        ("left", dx_left, 0.0, rel_x <= eps),
        ("down", 0.0, dy_down, rel_y >= -eps),
        ("up", 0.0, dy_up, rel_y <= eps),
    ]
    aligned = [(d_name, dx, dy) for d_name, dx, dy, ok in all_candidates if ok]
    if not aligned:
        aligned = [(d_name, dx, dy) for d_name, dx, dy, _ in all_candidates]

    exp_map = {"right": exp_r, "down": exp_b, "left": exp_l, "up": exp_t}
    pref_rank = {"right": 0, "down": 1, "left": 2, "up": 3}
    _, best_dx, best_dy = min(
        aligned,
        key=lambda item: (
            round(abs(item[1]) + abs(item[2]), 1),
            -round(exp_map[item[0]], 1),
            pref_rank[item[0]],
        ),
    )
    return best_dx, best_dy


def _recompute_group_bounds(
    group: CanvasNode,
    by_id: dict[str, CanvasNode],
    *,
    push_apart: bool = True,
    removed_ids: set[str] | None = None,
    on_before_push: Callable[[CanvasNode], None] | None = None,
    is_new_group: bool | None = None,
) -> list[CanvasNode]:
    """Recompute `group` bounding box from its `member_node_ids` and push apart overlapping neighbors.

    Returns the deduplicated list of external groups/nodes (and their members) translated by the solver.
    """
    rem = removed_ids or set()
    cfg = dict(_safe_loaded_attr(group, "config") or {})
    members = [
        by_id[mid]
        for mid in list(cfg.get("member_node_ids") or [])
        if mid in by_id and mid not in rem and not is_group_node(by_id[mid])
    ]
    if not members:
        return []

    old_gx, old_gy, old_gw, old_gh = _node_box(group)
    if is_new_group is not None:
        was_uninitialized = bool(is_new_group)
    else:
        was_uninitialized = (
            _safe_loaded_attr(group, "position_x") is None
            or _safe_loaded_attr(group, "position_y") is None
            or _safe_loaded_attr(group, "width") is None
            or _safe_loaded_attr(group, "height") is None
        )

    min_x = min(_node_box(m)[0] for m in members) - GROUP_PAD_X
    min_y = min(_node_box(m)[1] for m in members) - GROUP_PAD_TOP
    max_x = max(_node_box(m)[0] + _node_box(m)[2] for m in members) + GROUP_PAD_X
    max_y = max(_node_box(m)[1] + _node_box(m)[3] for m in members) + GROUP_PAD_BOTTOM
    gx = round(min_x, 1)
    gy = round(min_y, 1)
    gw = round(max(360.0, max_x - min_x), 1)
    gh = round(max(290.0, max_y - min_y), 1)

    group.position_x = gx
    group.position_y = gy
    group.width = gw
    group.height = gh

    if not push_apart:
        return []

    exp_r = 0.0 if was_uninitialized else max(0.0, (gx + gw) - (old_gx + old_gw))
    exp_b = 0.0 if was_uninitialized else max(0.0, (gy + gh) - (old_gy + old_gh))
    exp_l = 0.0 if was_uninitialized else max(0.0, old_gx - gx)
    exp_t = 0.0 if was_uninitialized else max(0.0, old_gy - gy)

    # Build macro-units: external movable groups/nodes + immovable locked obstacles
    group_id = _safe_loaded_attr(group, "id", "")
    group_members_map: dict[str, list[CanvasNode]] = {}
    claimed_member_ids: set[str] = {_safe_loaded_attr(m, "id", "") for m in members}
    for nd in by_id.values():
        nd_id = _safe_loaded_attr(nd, "id", "")
        if nd_id in rem or not is_group_node(nd):
            continue
        gm_list = [
            by_id[mid]
            for mid in list(dict(_safe_loaded_attr(nd, "config") or {}).get("member_node_ids") or [])
            if mid in by_id and mid not in rem and not is_group_node(by_id[mid])
        ]
        group_members_map[nd_id] = gm_list
        for gm in gm_list:
            claimed_member_ids.add(_safe_loaded_attr(gm, "id", ""))

    macro_units: dict[str, tuple[CanvasNode, list[CanvasNode]]] = {}
    locked_obstacles: list[CanvasNode] = []
    for nd in by_id.values():
        nd_id = _safe_loaded_attr(nd, "id", "")
        if nd_id in rem or nd_id == group_id:
            continue
        if is_group_node(nd):
            gm_list = group_members_map.get(nd_id, [])
            if dict(_safe_loaded_attr(nd, "config") or {}).get("locked") or any(
                dict(_safe_loaded_attr(m, "config") or {}).get("locked") for m in gm_list
            ):
                locked_obstacles.append(nd)
                continue
            macro_units[nd_id] = (nd, gm_list)
        elif nd_id not in claimed_member_ids:
            if dict(_safe_loaded_attr(nd, "config") or {}).get("locked"):
                locked_obstacles.append(nd)
                continue
            macro_units[nd_id] = (nd, [])

    pushed_ordered: list[CanvasNode] = []
    pushed_seen: set[str] = set()

    def _mark_and_translate(target_nd: CanvasNode, dx: float, dy: float) -> None:
        t_id = _safe_loaded_attr(target_nd, "id", "")
        if t_id not in pushed_seen:
            if on_before_push is not None:
                on_before_push(target_nd)
            pushed_seen.add(t_id)
            pushed_ordered.append(target_nd)
        cur_px = _safe_float(_safe_loaded_attr(target_nd, "position_x", 0.0), 0.0)
        cur_py = _safe_float(_safe_loaded_attr(target_nd, "position_y", 0.0), 0.0)
        target_nd.position_x = round(cur_px + dx, 1)
        target_nd.position_y = round(cur_py + dy, 1)

    # Phase 1: If the expanding `group` hits any immovable locked obstacle, shift `group` & its
    # members away in the opposite direction (never moving locked nodes!).
    group_is_movable = not dict(_safe_loaded_attr(group, "config") or {}).get("locked") and not any(
        dict(_safe_loaded_attr(m, "config") or {}).get("locked") for m in members
    )
    if group_is_movable and locked_obstacles:
        locked_boxes = [_node_box(lk) for lk in locked_obstacles]
        for _ in range(16):
            cur_gx, cur_gy, cur_gw, cur_gh = _node_box(group)
            hit_box = next(
                (
                    lb
                    for lb in locked_boxes
                    if _rects_overlap(cur_gx, cur_gy, cur_gw, cur_gh, lb[0], lb[1], lb[2], lb[3], pad=0.0)
                ),
                None,
            )
            if hit_box is None:
                break
            lx, ly, lw, lh = hit_box
            # Cardinal escapes for `group` away from `hit_box`, preferring opposite of expansion
            cand_deltas: list[tuple[str, float, float]] = [
                ("left", round((lx - GROUP_GUTTER - cur_gw) - cur_gx, 1), 0.0),
                ("up", 0.0, round((ly - GROUP_GUTTER - cur_gh) - cur_gy, 1)),
                ("right", round((lx + lw + GROUP_GUTTER) - cur_gx, 1), 0.0),
                ("down", 0.0, round((ly + lh + GROUP_GUTTER) - cur_gy, 1)),
            ]
            # Opposite direction of expansion gets higher bonus (`exp_r` -> prefer moving left, etc.)
            opp_bonus = {"left": exp_r, "right": exp_l, "up": exp_b, "down": exp_t}

            def _score_group_escape(
                item: tuple[str, float, float],
                *,
                _gx: float = cur_gx,
                _gy: float = cur_gy,
                _gw: float = cur_gw,
                _gh: float = cur_gh,
                _opp: dict[str, float] = opp_bonus,
            ) -> tuple[int, float, float]:
                dname, ddx, ddy = item
                nx, ny = _gx + ddx, _gy + ddy
                colls = sum(
                    1
                    for ob in locked_boxes
                    if _rects_overlap(nx, ny, _gw, _gh, ob[0], ob[1], ob[2], ob[3], pad=0.0)
                )
                return (colls, -round(_opp[dname], 1), round(abs(ddx) + abs(ddy), 1))

            _, shift_dx, shift_dy = min(cand_deltas, key=_score_group_escape)
            if abs(shift_dx) < 0.1 and abs(shift_dy) < 0.1:
                break
            group.position_x = round(
                _safe_float(_safe_loaded_attr(group, "position_x", 0.0), 0.0) + shift_dx, 1
            )
            group.position_y = round(
                _safe_float(_safe_loaded_attr(group, "position_y", 0.0), 0.0) + shift_dy, 1
            )
            for mem in members:
                _mark_and_translate(mem, shift_dx, shift_dy)
            exp_r = max(exp_r, max(0.0, shift_dx))
            exp_b = max(exp_b, max(0.0, shift_dy))
            exp_l = max(exp_l, max(0.0, -shift_dx))
            exp_t = max(exp_t, max(0.0, -shift_dy))

    if not macro_units:
        return pushed_ordered

    # Treat the expanding `group` itself AND all locked nodes as immovable obstacles during BFS!
    group_final_box = _node_box(group)
    immovable_boxes: list[tuple[float, float, float, float]] = [
        group_final_box,
        *(_node_box(lk) for lk in locked_obstacles),
    ]

    def _safe_push_delta(
        sx: float,
        sy: float,
        sw: float,
        sh: float,
        ox: float,
        oy: float,
        ow: float,
        oh: float,
        *,
        sr: float,
        sb: float,
        sl: float,
        st: float,
    ) -> tuple[float, float]:
        dx0, dy0 = _compute_push_delta(
            sx,
            sy,
            sw,
            sh,
            ox,
            oy,
            ow,
            oh,
            exp_r=sr,
            exp_b=sb,
            exp_l=sl,
            exp_t=st,
            gutter=GROUP_GUTTER,
        )
        nx0, ny0 = ox + dx0, oy + dy0
        if not any(
            _rects_overlap(nx0, ny0, ow, oh, ib[0], ib[1], ib[2], ib[3], pad=0.0)
            for ib in immovable_boxes
        ):
            return dx0, dy0

        # Candidate cardinal jumps that clear both `src` AND every immovable obstacle (`group` + locked)
        best_choice: tuple[float, float] | None = None
        best_cost = float("inf")
        for direction in ("right", "down", "left", "up"):
            tx, ty = ox, oy
            if direction == "right":
                tx = sx + sw + GROUP_GUTTER
            elif direction == "left":
                tx = sx - GROUP_GUTTER - ow
            elif direction == "down":
                ty = sy + sh + GROUP_GUTTER
            else:
                ty = sy - GROUP_GUTTER - oh
            # Advance past any immovable box blocking this cardinal lane
            for _ in range(len(immovable_boxes) + 2):
                blocker = next(
                    (
                        ib
                        for ib in immovable_boxes
                        if _rects_overlap(tx, ty, ow, oh, ib[0], ib[1], ib[2], ib[3], pad=0.0)
                    ),
                    None,
                )
                if blocker is None:
                    break
                bx, by, bw, bh = blocker
                if direction == "right":
                    tx = max(tx, bx + bw + GROUP_GUTTER)
                elif direction == "left":
                    tx = min(tx, bx - GROUP_GUTTER - ow)
                elif direction == "down":
                    ty = max(ty, by + bh + GROUP_GUTTER)
                else:
                    ty = min(ty, by - GROUP_GUTTER - oh)
            ddx = round(tx - ox, 1)
            ddy = round(ty - oy, 1)
            cost = abs(ddx) + abs(ddy)
            if not _rects_overlap(tx, ty, ow, oh, sx, sy, sw, sh, pad=0.0) and cost < best_cost:
                best_cost = cost
                best_choice = (ddx, ddy)
        return best_choice if best_choice is not None else (dx0, dy0)

    unit_boxes: dict[str, tuple[float, float, float, float]] = {
        uid: _node_box(u_node) for uid, (u_node, _) in macro_units.items()
    }
    queue: deque[tuple[str, float, float, float, float]] = deque(
        [(group_id, exp_r, exp_b, exp_l, exp_t)]
    )
    steps = 0
    while queue and steps < 96:
        steps += 1
        src_id, sr, sb, sl, st = queue.popleft()
        sx, sy, sw, sh = group_final_box if src_id == group_id else unit_boxes[src_id]

        for obs_id, (obs_node, obs_members) in macro_units.items():
            if obs_id == src_id:
                continue
            ox, oy, ow, oh = unit_boxes[obs_id]
            if not _rects_overlap(sx, sy, sw, sh, ox, oy, ow, oh, pad=0.0):
                continue
            dx, dy = _safe_push_delta(
                sx,
                sy,
                sw,
                sh,
                ox,
                oy,
                ow,
                oh,
                sr=sr,
                sb=sb,
                sl=sl,
                st=st,
            )
            if abs(dx) < 0.1 and abs(dy) < 0.1:
                continue
            _mark_and_translate(obs_node, dx, dy)
            unit_boxes[obs_id] = (
                _safe_float(_safe_loaded_attr(obs_node, "position_x", 0.0), 0.0),
                _safe_float(_safe_loaded_attr(obs_node, "position_y", 0.0), 0.0),
                ow,
                oh,
            )
            for om in obs_members:
                _mark_and_translate(om, dx, dy)
            queue.append(
                (
                    obs_id,
                    max(0.0, dx),
                    max(0.0, dy),
                    max(0.0, -dx),
                    max(0.0, -dy),
                )
            )

    return pushed_ordered


def _is_subtitle_text_node(
    nd: CanvasNode,
    incoming_sources: list[CanvasNode],
) -> bool:
    if str(_safe_loaded_attr(nd, "node_type") or "").lower() != "text":
        return False
    title = str(_safe_loaded_attr(nd, "title") or "")
    nd_out = dict(_safe_loaded_attr(nd, "output") or {})
    out_txt = str(nd_out.get("text") or "")
    mime = str(nd_out.get("mime_type") or "").lower()
    if mime in ("text/srt", "application/x-subrip") or "-->" in out_txt:
        return True
    if _SUBTITLE_HINT_RE.search(title):
        return True
    if any(
        str(_safe_loaded_attr(s, "node_type") or "").lower() in ("audio", "video")
        for s in incoming_sources
    ):
        return True
    return False


def _extract_shot_hint(nd: CanvasNode) -> int | None:
    m = _SHOT_NUM_RE.search(str(_safe_loaded_attr(nd, "title") or ""))
    if m:
        try:
            val = int(m.group(1))
            return max(0, val - 1) if val >= 1 else 0
        except ValueError:
            return None
    return None


def _topological_sort_subset(
    subset: list[CanvasNode],
    edges: list[CanvasEdge],
    removed_edge_ids: set[str],
) -> list[CanvasNode]:
    """Sort `subset` by DAG topological order, breaking ties by `(round(y / 80), x, id)`."""
    if len(subset) <= 1:
        return list(subset)
    sub_ids = {_safe_node_id(n) for n in subset}
    by_id = {_safe_node_id(n): n for n in subset}
    indeg: dict[str, int] = {_safe_node_id(n): 0 for n in subset}
    adj: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        if _safe_edge_attr(e, "id") in removed_edge_ids:
            continue
        u = _safe_edge_attr(e, "source_node_id")
        v = _safe_edge_attr(e, "target_node_id")
        if u in sub_ids and v in sub_ids and u != v:
            if v not in adj[u]:
                adj[u].append(v)
                indeg[v] += 1

    def _sort_key(n: CanvasNode) -> tuple[int, float, str]:
        nx = _safe_float(_safe_loaded_attr(n, "position_x", 0.0), 0.0)
        ny = _safe_float(_safe_loaded_attr(n, "position_y", 0.0), 0.0)
        return (round(ny / 80.0), nx, _safe_node_id(n))

    ready_heap: list[tuple[int, float, str]] = [
        _sort_key(n) for n in subset if indeg[_safe_node_id(n)] == 0
    ]
    heapq.heapify(ready_heap)
    ordered: list[CanvasNode] = []
    visited: set[str] = set()
    while ready_heap:
        _, _, cur_id = heapq.heappop(ready_heap)
        if cur_id in visited:
            continue
        cur = by_id[cur_id]
        visited.add(cur_id)
        ordered.append(cur)
        for nxt_id in adj[cur_id]:
            indeg[nxt_id] -= 1
            if indeg[nxt_id] == 0 and nxt_id not in visited:
                heapq.heappush(ready_heap, _sort_key(by_id[nxt_id]))

    if len(ordered) < len(subset):
        rem = [n for n in subset if _safe_node_id(n) not in visited]
        rem.sort(key=_sort_key)
        ordered.extend(rem)
    return ordered


def _layout_flow_dag(
    *,
    movable: list[CanvasNode],
    all_edges: list[CanvasEdge],
    removed_edge_ids: set[str],
    by_id: dict[str, CanvasNode],
    origin_x: float,
    origin_y: float,
    layout_obstacles: list[CanvasNode],
    layout_grp_id: str | None,
) -> None:
    m_set = {_safe_node_id(n) for n in movable}
    indeg: dict[str, int] = {_safe_node_id(n): 0 for n in movable}
    adj: dict[str, list[str]] = defaultdict(list)
    parents_of: dict[str, list[str]] = defaultdict(list)
    for e in all_edges:
        if _safe_edge_attr(e, "id") in removed_edge_ids:
            continue
        src_id = _safe_edge_attr(e, "source_node_id")
        tgt_id = _safe_edge_attr(e, "target_node_id")
        if src_id in m_set and tgt_id in m_set and src_id != tgt_id:
            adj[src_id].append(tgt_id)
            parents_of[tgt_id].append(src_id)
            indeg[tgt_id] += 1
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
        nid = _safe_node_id(n)
        if nid not in visited_order:
            layer[nid] = next_cycle_col
            next_cycle_col += 1
    cols: dict[int, list[CanvasNode]] = defaultdict(list)
    for n in movable:
        cols[layer[_safe_node_id(n)]].append(n)

    def _v_gap(prev_nd: CanvasNode, next_nd: CanvasNode) -> float:
        ph = _node_box(prev_nd)[3]
        nh = _node_box(next_nd)[3]
        if ph <= 230.0 and nh <= 230.0:
            return COMPACT_AUDIO_GAP_Y
        if ph <= 230.0 or nh <= 230.0:
            return 38.0
        return GAP_Y

    def _subcol_height(c_list: list[CanvasNode]) -> float:
        if not c_list:
            return 0.0
        total = sum(_node_box(nd)[3] for nd in c_list)
        for idx_c in range(len(c_list) - 1):
            total += _v_gap(c_list[idx_c], c_list[idx_c + 1])
        return total

    sorted_cols: dict[int, list[list[CanvasNode]]] = {}
    col_heights: dict[int, float] = {}
    for col_idx in sorted(cols.keys()):
        col_nodes = list(cols[col_idx])
        if col_idx > 0:
            col_nodes.sort(
                key=lambda nd: (
                    sum(
                        _safe_float(_safe_loaded_attr(by_id[p], "position_y", 0.0), 0.0)
                        for p in parents_of[_safe_node_id(nd)]
                        if p in by_id
                    )
                    / len(parents_of[_safe_node_id(nd)])
                    if parents_of[_safe_node_id(nd)]
                    else _safe_float(_safe_loaded_attr(nd, "position_y", 0.0), 0.0)
                )
            )
        single_h = _subcol_height(col_nodes)
        should_wrap_subgrid = len(col_nodes) >= 3 and (
            single_h > MAX_SUBGRID_COL_SPAN_Y
            or sum(1 for nd in col_nodes if _is_preprocess_or_derived_node(nd)) >= 2
        )
        if should_wrap_subgrid:
            split_k = math.ceil(len(col_nodes) / 2)
            sub_cols = [col_nodes[:split_k], col_nodes[split_k:]]
        else:
            sub_cols = [col_nodes]
        sorted_cols[col_idx] = sub_cols
        col_heights[col_idx] = max((_subcol_height(sc) for sc in sub_cols), default=0.0)

    max_col_h = max(col_heights.values(), default=0.0)
    obs_boxes = _build_obstacle_boxes(layout_obstacles, target_group_id=layout_grp_id)
    cur_x = origin_x
    for col_idx in sorted(sorted_cols.keys()):
        sub_cols = sorted_cols[col_idx]
        for sc_i, sc_nodes in enumerate(sub_cols):
            if not sc_nodes:
                continue
            sc_w = max(_node_box(nd)[2] for nd in sc_nodes)
            sc_h = _subcol_height(sc_nodes)
            cur_y = origin_y + max(0.0, round((max_col_h - sc_h) / 2.0, 1))
            for nd_i, nd in enumerate(sc_nodes):
                _, _, nw, nh = _node_box(nd)
                px, py = _find_non_overlapping_pos(
                    cur_x,
                    cur_y,
                    layout_obstacles,
                    w=nw,
                    h=nh,
                    target_group_id=layout_grp_id,
                    prefer_axis="column",
                    precomputed_boxes=obs_boxes,
                )
                nd.position_x = px
                nd.position_y = py
                next_gap = (
                    _v_gap(nd, sc_nodes[nd_i + 1])
                    if nd_i + 1 < len(sc_nodes)
                    else GAP_Y
                )
                cur_y = py + nh + next_gap
                layout_obstacles.append(nd)
                obs_boxes.append((px, py, nw, nh))
            if sc_i + 1 < len(sub_cols):
                cur_x += sc_w + SUBGRID_GAP_X
            else:
                cur_x += sc_w + GAP_X + 20.0


def _layout_storyboard_matrix(
    *,
    movable: list[CanvasNode],
    all_edges: list[CanvasEdge],
    removed_edge_ids: set[str],
    origin_x: float,
    origin_y: float,
    layout_obstacles: list[CanvasNode],
    layout_grp_id: str | None,
) -> None:
    """Arrange nodes into a 4-Swimlane Storyboard Matrix (`Shot 0..N-1` x `Row 0..3`).

    Swimlanes top-to-bottom:
    - Row 0: `text` (script / shot prompt)
    - Row 1: `image` (keyframe)
    - Row 2: `video` (shot clip)
    - Row 3: `audio` + subtitle `text`
    """
    m_set = {_safe_node_id(n) for n in movable}
    m_by_id = {_safe_node_id(n): n for n in movable}
    incoming_map: dict[str, list[CanvasNode]] = defaultdict(list)
    outgoing_map: dict[str, list[CanvasNode]] = defaultdict(list)
    for e in all_edges:
        if _safe_edge_attr(e, "id") in removed_edge_ids:
            continue
        src_id = _safe_edge_attr(e, "source_node_id")
        tgt_id = _safe_edge_attr(e, "target_node_id")
        if src_id in m_set and tgt_id in m_set and src_id != tgt_id:
            s_nd = m_by_id[src_id]
            t_nd = m_by_id[tgt_id]
            incoming_map[tgt_id].append(s_nd)
            outgoing_map[src_id].append(t_nd)

    lane_of: dict[str, int] = {}
    lanes: dict[int, list[CanvasNode]] = {0: [], 1: [], 2: [], 3: []}
    for nd in movable:
        nd_id = _safe_node_id(nd)
        nt = str(_safe_loaded_attr(nd, "node_type") or "text").strip().lower()
        if nt == "image":
            ln = 1
        elif nt == "video":
            ln = 2
        elif nt == "audio" or _is_subtitle_text_node(nd, incoming_map[nd_id]):
            ln = 3
        else:
            ln = 0
        lane_of[nd_id] = ln
        lanes[ln].append(nd)

    for ln in (0, 1, 2, 3):
        lanes[ln] = _topological_sort_subset(lanes[ln], all_edges, removed_edge_ids)
        lanes[ln].sort(
            key=lambda nd, ordered_idx={_safe_node_id(n): i for i, n in enumerate(lanes[ln])}: (
                _extract_shot_hint(nd)
                if _extract_shot_hint(nd) is not None
                else ordered_idx[_safe_node_id(nd)],
                ordered_idx[_safe_node_id(nd)],
            )
        )

    # Determine Shot column assignments (`0..num_shots - 1`) anchored on primary shot lane
    shot_col: dict[str, int] = {}
    spine_lane = max((1, 2, 0, 3), key=lambda r: len(lanes[r]))
    for idx, nd in enumerate(lanes[spine_lane]):
        hint = _extract_shot_hint(nd)
        shot_col[_safe_node_id(nd)] = (
            hint if (hint is not None and hint < max(len(movable), 24)) else idx
        )

    # Normalize spine columns to contiguous `0..K-1` while preserving order
    if shot_col:
        unique_cols = sorted(set(shot_col.values()))
        remap = {old_c: new_c for new_c, old_c in enumerate(unique_cols)}
        for nid in list(shot_col.keys()):
            shot_col[nid] = remap[shot_col[nid]]

    # Propagate shot column across cross-lane 1-to-1 narrative links (Text -> Image -> Video -> Audio/Sub)
    for _pass in range(3):
        for ln in (1, 2, 0, 3):
            for seq_idx, nd in enumerate(lanes[ln]):
                nd_id = _safe_node_id(nd)
                if nd_id in shot_col:
                    continue
                hint = _extract_shot_hint(nd)
                if hint is not None and hint <= max(shot_col.values(), default=0) + 2:
                    shot_col[nd_id] = hint
                    continue
                # Check neighbors in other lanes that are NOT fan-out hubs to multiple items in `ln`
                candidate_cols: list[int] = []
                for nb in [*incoming_map[nd_id], *outgoing_map[nd_id]]:
                    nb_id = _safe_node_id(nb)
                    if nb_id in shot_col and lane_of[nb_id] != ln:
                        same_lane_peers = [
                            p
                            for p in [*outgoing_map[nb_id], *incoming_map[nb_id]]
                            if lane_of.get(_safe_node_id(p)) == ln
                        ]
                        if len(same_lane_peers) <= 1 or ln == 3:
                            candidate_cols.append(shot_col[nb_id])
                if candidate_cols:
                    shot_col[nd_id] = candidate_cols[0]
                elif _pass == 2:
                    shot_col[nd_id] = seq_idx

    all_cols = sorted({shot_col.get(_safe_node_id(nd), 0) for nd in movable})
    col_remap = {c: i for i, c in enumerate(all_cols)}
    cells: dict[tuple[int, int], list[CanvasNode]] = defaultdict(list)
    for ln in (0, 1, 2, 3):
        for nd in lanes[ln]:
            c_idx = col_remap[shot_col.get(_safe_node_id(nd), 0)]
            cells[(c_idx, ln)].append(nd)
        # In Row 3, ensure audio precedes subtitle text within the same shot cell
        if ln == 3:
            for c_idx in range(len(all_cols)):
                cells[(c_idx, 3)].sort(
                    key=lambda n: (
                        0 if _safe_loaded_attr(n, "node_type") == "audio" else 1,
                        _safe_node_id(n),
                    )
                )

    num_cols = max(1, len(all_cols))
    col_widths: list[float] = []
    for c_idx in range(num_cols):
        w_max = DEFAULT_NODE_W
        for ln in (0, 1, 2, 3):
            for nd in cells[(c_idx, ln)]:
                w_max = max(w_max, _node_box(nd)[2])
        col_widths.append(w_max)

    lane_heights: dict[int, float] = {}
    for ln in (0, 1, 2, 3):
        h_max = 0.0
        for c_idx in range(num_cols):
            cell_nodes = cells[(c_idx, ln)]
            if cell_nodes:
                sub_h = sum(_node_box(nd)[3] for nd in cell_nodes) + 28.0 * (len(cell_nodes) - 1)
                h_max = max(h_max, sub_h)
        lane_heights[ln] = h_max

    total_w = sum(col_widths) + GAP_X * max(0, num_cols - 1)
    active_lanes = [ln for ln in (0, 1, 2, 3) if lane_heights[ln] > 0]
    total_h = sum(lane_heights[ln] for ln in active_lanes) + GAP_Y * max(0, len(active_lanes) - 1)
    base_x, base_y = _find_non_overlapping_pos(
        origin_x,
        origin_y,
        layout_obstacles,
        w=max(DEFAULT_NODE_W, total_w),
        h=max(DEFAULT_NODE_H, total_h),
        target_group_id=layout_grp_id,
        prefer_axis="row",
    )

    col_x: list[float] = []
    cx = base_x
    for w_val in col_widths:
        col_x.append(cx)
        cx += w_val + GAP_X

    lane_y: dict[int, float] = {}
    cy = base_y
    for ln in (0, 1, 2, 3):
        lane_y[ln] = cy
        if lane_heights[ln] > 0:
            cy += lane_heights[ln] + GAP_Y

    for c_idx in range(num_cols):
        for ln in (0, 1, 2, 3):
            sub_y = lane_y[ln]
            for nd in cells[(c_idx, ln)]:
                _, _, nw, nh = _node_box(nd)
                nd.position_x = round(col_x[c_idx], 1)
                nd.position_y = round(sub_y, 1)
                sub_y += nh + 28.0
                layout_obstacles.append(nd)


def _layout_ab_compare(
    *,
    movable: list[CanvasNode],
    all_edges: list[CanvasEdge],
    removed_edge_ids: set[str],
    origin_x: float,
    origin_y: float,
    layout_obstacles: list[CanvasNode],
    layout_grp_id: str | None,
) -> None:
    """Place shared upstream source/prompt node(s) on the left and candidates in 2x2 or row on the right."""
    m_set = {_safe_node_id(n) for n in movable}
    indeg: dict[str, int] = {_safe_node_id(n): 0 for n in movable}
    outdeg: dict[str, int] = {_safe_node_id(n): 0 for n in movable}
    for e in all_edges:
        if _safe_edge_attr(e, "id") in removed_edge_ids:
            continue
        src_id = _safe_edge_attr(e, "source_node_id")
        tgt_id = _safe_edge_attr(e, "target_node_id")
        if src_id in m_set and tgt_id in m_set and src_id != tgt_id:
            outdeg[src_id] += 1
            indeg[tgt_id] += 1

    sources = [
        n
        for n in movable
        if indeg[_safe_node_id(n)] == 0 and outdeg[_safe_node_id(n)] > 0
    ]
    if not sources and len(movable) >= 3:
        text_nodes = [
            n for n in movable if str(_safe_loaded_attr(n, "node_type") or "").lower() == "text"
        ]
        non_text = [
            n for n in movable if str(_safe_loaded_attr(n, "node_type") or "").lower() != "text"
        ]
        if len(text_nodes) == 1 and len(non_text) >= 2:
            sources = text_nodes

    src_ids = {_safe_node_id(s) for s in sources}
    candidates = [n for n in movable if _safe_node_id(n) not in src_ids]
    if not candidates:
        candidates = list(movable)
        sources = []

    src_col_w = max((_node_box(s)[2] for s in sources), default=0.0)
    src_total_h = sum(_node_box(s)[3] for s in sources) + GAP_Y * max(0, len(sources) - 1)

    # Candidates: 2x2 grid when `len >= 4`, else aligned horizontal comparison row
    use_grid = len(candidates) >= 4
    cols_n = 2 if len(candidates) == 4 else (math.ceil(math.sqrt(len(candidates))) if use_grid else len(candidates))
    cols_n = max(1, min(4, cols_n))
    rows_n = math.ceil(len(candidates) / cols_n)
    cand_col_w = max((_node_box(c)[2] for c in candidates), default=DEFAULT_NODE_W)
    cand_row_h = max((_node_box(c)[3] for c in candidates), default=DEFAULT_NODE_H)
    cand_total_w = cols_n * cand_col_w + max(0, cols_n - 1) * GAP_X
    cand_total_h = rows_n * cand_row_h + max(0, rows_n - 1) * GAP_Y

    block_w = (src_col_w + GAP_X + 24.0 if sources else 0.0) + cand_total_w
    block_h = max(src_total_h, cand_total_h)
    base_x, base_y = _find_non_overlapping_pos(
        origin_x,
        origin_y,
        layout_obstacles,
        w=max(DEFAULT_NODE_W, block_w),
        h=max(DEFAULT_NODE_H, block_h),
        target_group_id=layout_grp_id,
        prefer_axis="row",
    )

    if sources:
        sy = base_y + max(0.0, (block_h - src_total_h) / 2.0)
        for s in sources:
            _, _, sw, sh = _node_box(s)
            s.position_x = round(base_x, 1)
            s.position_y = round(sy, 1)
            sy += sh + GAP_Y
            layout_obstacles.append(s)

    cand_x0 = base_x + (src_col_w + GAP_X + 24.0 if sources else 0.0)
    cand_y0 = base_y + max(0.0, (block_h - cand_total_h) / 2.0)
    for idx, cnd in enumerate(candidates):
        r, c = divmod(idx, cols_n)
        cnd.position_x = round(cand_x0 + c * (cand_col_w + GAP_X), 1)
        cnd.position_y = round(cand_y0 + r * (cand_row_h + GAP_Y), 1)
        layout_obstacles.append(cnd)


def _layout_moodboard_masonry(
    *,
    movable: list[CanvasNode],
    origin_x: float,
    origin_y: float,
    layout_obstacles: list[CanvasNode],
    layout_grp_id: str | None,
) -> None:
    """Shortest-Column Masonry packing into 3 or 4 columns with `MASONRY_GAP = 36px`."""
    num_cols = 4 if len(movable) >= 8 else (3 if len(movable) >= 3 else max(1, len(movable)))
    col_buckets: list[list[tuple[CanvasNode, float, float]]] = [[] for _ in range(num_cols)]
    col_heights: list[float] = [0.0 for _ in range(num_cols)]

    for nd in movable:
        _, _, nw, nh = _node_box(nd)
        shortest_c = min(range(num_cols), key=lambda c: col_heights[c])
        col_buckets[shortest_c].append((nd, nw, nh))
        col_heights[shortest_c] += nh + MASONRY_GAP

    col_widths = [
        max((item[1] for item in col_buckets[c]), default=DEFAULT_NODE_W) for c in range(num_cols)
    ]
    total_w = sum(col_widths) + MASONRY_GAP * max(0, num_cols - 1)
    total_h = max((max(0.0, h - MASONRY_GAP) for h in col_heights), default=DEFAULT_NODE_H)

    base_x, base_y = _find_non_overlapping_pos(
        origin_x,
        origin_y,
        layout_obstacles,
        w=max(DEFAULT_NODE_W, total_w),
        h=max(DEFAULT_NODE_H, total_h),
        target_group_id=layout_grp_id,
        prefer_axis="row",
    )

    cur_x = base_x
    for c in range(num_cols):
        cur_y = base_y
        cw = col_widths[c]
        for nd, nw, nh in col_buckets[c]:
            nd.position_x = round(cur_x + (cw - nw) / 2.0, 1)
            nd.position_y = round(cur_y, 1)
            cur_y += nh + MASONRY_GAP
            layout_obstacles.append(nd)
        cur_x += cw + MASONRY_GAP


def _layout_scenes_macro(
    *,
    movable: list[CanvasNode],
    groups_in_scope: list[CanvasNode],
    all_edges: list[CanvasEdge],
    removed_edge_ids: set[str],
    by_id: dict[str, CanvasNode],
    origin_x: float,
    origin_y: float,
    external_obstacles: list[CanvasNode],
    on_before_group_mutate: Callable[[CanvasNode], None] | None = None,
) -> None:
    """Group-Preserving Macro Layout (`scenes`):
    1) Tidy members inside each group and recompute group bounds;
    2) Arrange groups + standalone ungrouped nodes as macro-boxes with `+120px` inter-group gutters,
       translating each group's members by `(dx, dy)` so groups are NEVER shattered!
    """
    m_set = {_safe_node_id(n) for n in movable}
    active_groups: list[CanvasNode] = []
    grouped_member_ids: set[str] = set()
    group_all_members: dict[str, list[CanvasNode]] = {}

    for g in groups_in_scope:
        g_cfg = dict(_safe_loaded_attr(g, "config") or {})
        mids = [
            mid
            for mid in list(g_cfg.get("member_node_ids") or [])
            if mid in by_id and not is_group_node(by_id[mid])
        ]
        all_m = [by_id[mid] for mid in mids]
        movable_m = [m for m in all_m if _safe_node_id(m) in m_set]
        if not all_m:
            continue
        grouped_member_ids.update(_safe_node_id(m) for m in all_m)
        if any(_safe_node_id(m) not in m_set for m in all_m) or g_cfg.get("locked"):
            # Group has locked member(s): tidy unlocked members inside if safe, but treat group as fixed obstacle
            external_obstacles.append(g)
            continue
        if on_before_group_mutate is not None:
            on_before_group_mutate(g)
        active_groups.append(g)
        g_id = _safe_node_id(g)
        group_all_members[g_id] = all_m

        if movable_m:
            locked_m = [m for m in all_m if _safe_node_id(m) not in m_set]
            _layout_flow_dag(
                movable=movable_m,
                all_edges=all_edges,
                removed_edge_ids=removed_edge_ids,
                by_id=by_id,
                origin_x=_safe_float(_safe_loaded_attr(g, "position_x", 0.0), 0.0) + GROUP_PAD_X,
                origin_y=_safe_float(_safe_loaded_attr(g, "position_y", 0.0), 0.0) + GROUP_PAD_TOP,
                layout_obstacles=list(locked_m),
                layout_grp_id=g_id,
            )
            _recompute_group_bounds(g, by_id, push_apart=False)

    standalone = [n for n in movable if _safe_node_id(n) not in grouped_member_ids]

    # Build macro items: `(macro_id, node_or_group, members_list, orig_x, orig_y, w, h)`
    macro_items: list[tuple[str, CanvasNode, list[CanvasNode]]] = []
    node_to_macro: dict[str, str] = {}
    for g in active_groups:
        g_id = _safe_node_id(g)
        macro_items.append((g_id, g, group_all_members[g_id]))
        node_to_macro[g_id] = g_id
        for m in group_all_members[g_id]:
            node_to_macro[_safe_node_id(m)] = g_id
    for sn in standalone:
        sn_id = _safe_node_id(sn)
        macro_items.append((sn_id, sn, []))
        node_to_macro[sn_id] = sn_id

    if not macro_items:
        return

    macro_ids = {mid for mid, _, _ in macro_items}
    indeg: dict[str, int] = {mid: 0 for mid in macro_ids}
    adj: dict[str, set[str]] = defaultdict(set)
    has_macro_edges = False
    for e in all_edges:
        if _safe_edge_attr(e, "id") in removed_edge_ids:
            continue
        mu = node_to_macro.get(_safe_edge_attr(e, "source_node_id"))
        mv = node_to_macro.get(_safe_edge_attr(e, "target_node_id"))
        if mu and mv and mu != mv and mu in macro_ids and mv in macro_ids:
            if mv not in adj[mu]:
                adj[mu].add(mv)
                indeg[mv] += 1
                has_macro_edges = True

    macro_by_id = {mid: (nd, mems) for mid, nd, mems in macro_items}
    obstacles_accum = list(external_obstacles)

    if has_macro_edges:
        q: deque[str] = deque(
            sorted(
                [mid for mid, d in indeg.items() if d == 0],
                key=lambda mid: (
                    round(_node_box(macro_by_id[mid][0])[1] / 160.0),
                    _node_box(macro_by_id[mid][0])[0],
                    mid,
                ),
            )
        )
        layer: dict[str, int] = {mid: 0 for nid_m in q for mid in (nid_m,)}
        visited: set[str] = set()
        while q:
            cur = q.popleft()
            visited.add(cur)
            for nxt in adj[cur]:
                layer[nxt] = max(layer.get(nxt, 0), layer[cur] + 1)
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    q.append(nxt)
        next_col = (max(layer.values()) + 1) if layer else 0
        for mid, _, _ in macro_items:
            if mid not in visited:
                layer[mid] = next_col
                next_col += 1

        cols: dict[int, list[str]] = defaultdict(list)
        for mid, _, _ in macro_items:
            cols[layer[mid]].append(mid)

        cur_x = origin_x
        for c_idx in sorted(cols.keys()):
            col_mids = cols[c_idx]
            col_mids.sort(key=lambda mid: (_node_box(macro_by_id[mid][0])[1], mid))
            col_w = max(_node_box(macro_by_id[mid][0])[2] for mid in col_mids)
            cur_y = origin_y
            for mid in col_mids:
                m_nd, m_members = macro_by_id[mid]
                old_x, old_y, mw, mh = _node_box(m_nd)
                px, py = _find_non_overlapping_pos(
                    cur_x,
                    cur_y,
                    obstacles_accum,
                    w=mw,
                    h=mh,
                    prefer_axis="column",
                )
                dx = round(px - old_x, 1)
                dy = round(py - old_y, 1)
                m_nd.position_x = round(px, 1)
                m_nd.position_y = round(py, 1)
                for mem in m_members:
                    mem_px = _safe_float(_safe_loaded_attr(mem, "position_x", 0.0), 0.0)
                    mem_py = _safe_float(_safe_loaded_attr(mem, "position_y", 0.0), 0.0)
                    mem.position_x = round(mem_px + dx, 1)
                    mem.position_y = round(mem_py + dy, 1)
                obstacles_accum.append(m_nd)
                cur_y = py + mh + GROUP_GUTTER
            cur_x += col_w + GROUP_GUTTER
    else:
        # Row-major macro grid with `+120px` inter-group corridors
        ordered_items = sorted(
            macro_items,
            key=lambda item: (
                0 if is_group_node(item[1]) else 1,
                round(_node_box(item[1])[1] / 160.0),
                _node_box(item[1])[0],
                item[0],
            ),
        )
        cols_n = max(1, min(3, math.ceil(math.sqrt(len(ordered_items)))))
        rows: list[list[tuple[str, CanvasNode, list[CanvasNode]]]] = [
            ordered_items[i : i + cols_n] for i in range(0, len(ordered_items), cols_n)
        ]
        cur_y = origin_y
        for row_items in rows:
            cur_x = origin_x
            row_max_h = 0.0
            for _, m_nd, m_members in row_items:
                old_x, old_y, mw, mh = _node_box(m_nd)
                px, py = _find_non_overlapping_pos(
                    cur_x,
                    cur_y,
                    obstacles_accum,
                    w=mw,
                    h=mh,
                    prefer_axis="row",
                )
                dx = round(px - old_x, 1)
                dy = round(py - old_y, 1)
                m_nd.position_x = round(px, 1)
                m_nd.position_y = round(py, 1)
                for mem in m_members:
                    mem_px = _safe_float(_safe_loaded_attr(mem, "position_x", 0.0), 0.0)
                    mem_py = _safe_float(_safe_loaded_attr(mem, "position_y", 0.0), 0.0)
                    mem.position_x = round(mem_px + dx, 1)
                    mem.position_y = round(mem_py + dy, 1)
                obstacles_accum.append(m_nd)
                cur_x = px + mw + GROUP_GUTTER
                row_max_h = max(row_max_h, mh)
            cur_y += row_max_h + GROUP_GUTTER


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
    style: str | None = None,
    groups_in_scope: list[CanvasNode] | None = None,
    on_before_group_mutate: Callable[[CanvasNode], None] | None = None,
) -> list[dict[str, Any]]:
    """Arrange `movable` nodes according to `mode` / `style`:
    - `"flow"` / `"dag"`: DAG topological + barycenter layout
    - `"row"`: single horizontal strip
    - `"grid"`: uniform rectangular grid
    - `"storyboard"`: 4-swimlane matrix (Text / Image / Video / Audio+Subtitle)
    - `"ab_compare"`: shared upstream source on left, 2x2 or row candidates on right
    - `"moodboard"`: shortest-column masonry (`GAP = 36px`)
    - `"scenes"`: group-preserving macro layout (`GROUP_GUTTER = 120px`)

    Returns `before_positions` snapshot list for revert changeset tracking.
    """
    eff_mode = (style or mode or "flow").strip().lower()
    before_positions: list[dict[str, Any]] = [
        {
            "node_id": _safe_node_id(n),
            "x": _safe_float(_safe_loaded_attr(n, "position_x", 0.0), 0.0),
            "y": _safe_float(_safe_loaded_attr(n, "position_y", 0.0), 0.0),
        }
        for n in movable
    ]
    if not movable:
        return before_positions

    if eff_mode == "scenes" or (
        groups_in_scope
        and layout_grp_id is None
        and eff_mode in ("scenes", "flow", "dag", "")
    ):
        _layout_scenes_macro(
            movable=movable,
            groups_in_scope=list(groups_in_scope or []),
            all_edges=all_edges,
            removed_edge_ids=removed_edge_ids,
            by_id=by_id,
            origin_x=origin_x,
            origin_y=origin_y,
            external_obstacles=layout_obstacles,
            on_before_group_mutate=on_before_group_mutate,
        )
        return before_positions

    if eff_mode in ("flow", "dag"):
        _layout_flow_dag(
            movable=movable,
            all_edges=all_edges,
            removed_edge_ids=removed_edge_ids,
            by_id=by_id,
            origin_x=origin_x,
            origin_y=origin_y,
            layout_obstacles=layout_obstacles,
            layout_grp_id=layout_grp_id,
        )
    elif eff_mode == "storyboard":
        _layout_storyboard_matrix(
            movable=movable,
            all_edges=all_edges,
            removed_edge_ids=removed_edge_ids,
            origin_x=origin_x,
            origin_y=origin_y,
            layout_obstacles=layout_obstacles,
            layout_grp_id=layout_grp_id,
        )
    elif eff_mode == "ab_compare":
        _layout_ab_compare(
            movable=movable,
            all_edges=all_edges,
            removed_edge_ids=removed_edge_ids,
            origin_x=origin_x,
            origin_y=origin_y,
            layout_obstacles=layout_obstacles,
            layout_grp_id=layout_grp_id,
        )
    elif eff_mode == "moodboard":
        _layout_moodboard_masonry(
            movable=movable,
            origin_x=origin_x,
            origin_y=origin_y,
            layout_obstacles=layout_obstacles,
            layout_grp_id=layout_grp_id,
        )
    elif eff_mode == "row":
        cur_x = origin_x
        for nd in movable:
            _, _, nw, nh = _node_box(nd)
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


compute_auto_layout = apply_auto_layout
