"""Reserve space for new results without translating existing canvas elements."""

from __future__ import annotations

from app.agents.ops.spatial import (
    GAP_X,
    GAP_Y,
    GROUP_PAD_BOTTOM,
    GROUP_PAD_TOP,
    GROUP_PAD_X,
    _boxes_overlap_tuples,
    _find_non_overlapping_pos,
    _node_box,
)
from app.models.canvas import CanvasNode

Box = tuple[float, float, float, float]


def _bounds(boxes: list[Box]) -> Box:
    left = min(x for x, _, _, _ in boxes)
    top = min(y for _, y, _, _ in boxes)
    return (left, top, max(x + w for x, _, w, _ in boxes) - left, max(y + h for _, y, _, h in boxes) - top)


def place_new_block(created: list[CanvasNode], existing: list[CanvasNode]) -> None:
    """Group padding can extend beyond a template or grid's initial estimate."""
    if not created:
        return
    x, y, w, h = _bounds([_node_box(n) for n in created])
    nx, ny = _find_non_overlapping_pos(x, y, existing, w=w, h=h, ignore_ids={n.id for n in created})
    if (x, y) != (nx, ny):
        for node in created:
            node.position_x = round(node.position_x + nx - x, 1)
            node.position_y = round(node.position_y + ny - y, 1)


def reserve_derived_space(
    group: CanvasNode, card: CanvasNode, nodes: list[CanvasNode], *, allow_join: bool
) -> Box | None:
    """Try the requested spot, then nearby slots. Never grow a group through another object."""
    gx, gy, gw, gh = frame = _node_box(group)
    x, y, w, h = _node_box(card)
    members = set((group.config or {}).get("member_node_ids") or ())
    others = [n for n in nodes if n.id not in (group.id, card.id)]
    inside = [_node_box(n) for n in others if n.id in members]
    outside = [_node_box(n) for n in others if n.id not in members]
    boxes = inside + outside
    if allow_join:
        # Keep the semantic direction when possible. Bound the search even on a dense canvas.
        left, top = gx + GROUP_PAD_X, gy + GROUP_PAD_TOP
        slots = [
            (left, top),
            (gx + gw + GAP_X, top),
            (left, gy + gh + GAP_Y),
            (gx - w - GAP_X, top),
            (left, gy - h - GAP_Y),
        ]
        for mx, my, mw, mh in inside:
            slots.extend([(mx + mw + GAP_X, my), (mx, my + mh + GAP_Y), (mx - w - GAP_X, my), (mx, my - h - GAP_Y)])

        def cost(pos: tuple[float, float]) -> tuple[bool, float]:
            cx, cy = pos
            fits = left <= cx <= gx + gw - w - GROUP_PAD_X and top <= cy <= gy + gh - h - GROUP_PAD_BOTTOM
            return not fits, abs(cx - x) + abs(cy - y)

        # Most insertions need no alternative. Keep this common case linear.
        def choices():
            yield x, y
            yield from sorted(set(slots), key=lambda pos: (*cost(pos), pos))[:64]

        for cx, cy in choices():
            cx, cy = round(cx, 1), round(cy, 1)
            if _boxes_overlap_tuples(cx, cy, w, h, boxes):
                continue
            padded = (cx - GROUP_PAD_X, cy - GROUP_PAD_TOP, w + 2 * GROUP_PAD_X, h + GROUP_PAD_TOP + GROUP_PAD_BOTTOM)
            expanded = _bounds([frame, padded])
            if expanded != frame and _boxes_overlap_tuples(*expanded, outside, pad=0):
                continue
            card.position_x, card.position_y = cx, cy
            return expanded

    # Group is protected or surrounded. Place the card as a standalone result.
    obstacles = [frame, *boxes]
    top_y = gy + GROUP_PAD_TOP
    candidates = [
        (x, y),
        (gx + gw + GAP_X, top_y),
        (gx - w - GAP_X, top_y),
        (gx + GROUP_PAD_X, gy + gh + GAP_Y),
        (gx + GROUP_PAD_X, gy - h - GAP_Y),
    ]
    free = [(cx, cy) for cx, cy in candidates if not _boxes_overlap_tuples(cx, cy, w, h, obstacles)]
    card.position_x, card.position_y = (
        min(free, key=lambda pos: abs(pos[0] - x) + abs(pos[1] - y))
        if free
        else _find_non_overlapping_pos(x, y, others, w=w, h=h, precomputed_boxes=obstacles)
    )
    return None
