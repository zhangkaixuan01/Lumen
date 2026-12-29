"""Bind a local correction to one real input before routing or requesting approval."""

import math
import re
from typing import Any

from app.agents.execution_scope import ExecutionScope
from app.core.canvas_values import _safe_float
from app.core.media_versions import effective_version
from app.models.canvas import CanvasNode


def _validate_box(box: dict) -> None:
    edges = any(k in box for k in ("x0", "x1", "y0", "y1"))
    keys = ("x0", "y0", "x1", "y1") if edges else ("x", "y", "w", "h")
    values = [box.get(k) for k in keys]
    if any(isinstance(n, bool) or not isinstance(n, (float, int)) or not math.isfinite(n) for n in values):
        raise ValueError("选区需要完整、有限的坐标，请重新圈选。")
    x, y, u, v = values
    right, bottom = (u, v) if edges else (x + u, y + v)
    if not 0 <= x < right <= 100 or not 0 <= y < bottom <= 100:
        raise ValueError("选区为空或超出画面，请重新圈选。")


def bind_edit_source(
    scope: ExecutionScope,
    target: CanvasNode,
    sources: set[str],
    nodes: dict[str, CanvasNode],
    params: dict,
    spatial: dict | None,
    *,
    explicit_ratio: bool = False,
) -> dict | None:
    if target.node_type != "image":
        return spatial
    whole = re.search(r"(?:允许|可以|同意|请|直接|改为)(?:重画整[张幅图]|整[张幅图]重[绘画做]|重新构图)", scope.text)
    if re.search(r"(?:不|别|禁止|勿)(?:再|要|可以|允许|同意)?(?:直接)?(?:重画整|整[张幅图]重|重新构图)", scope.text):
        whole = None
    restart = scope.restart_base
    if not spatial and (not (scope.local_edit or restart) or whole):
        return spatial
    ep = dict(spatial or {})
    annotated = ep.pop("annotation_node_id", None)
    if params.get("layer_decomposition"):
        raise ValueError("局部改图不能同时拆分图层。")
    if ep.get("mask_bbox_pct") is not None:
        _validate_box(ep["mask_bbox_pct"])
    pinned = str(ep.get("source_image_url") or "").strip()
    candidates = {
        key: nodes[key]
        for key in sources
        if key in nodes
        and nodes[key].node_type == "image"
        and (nodes[key].output or {}).get("url")
        and key not in scope.excluded | scope.references
    }
    if (target.output or {}).get("url") and target.id not in scope.excluded | scope.references:
        candidates[target.id] = target
    selected = scope.edit_base
    if not selected and len(scope.focused) == 1:
        focused = next(iter(scope.focused))
        if focused in nodes and nodes[focused].node_type == "image" and focused not in scope.references:
            selected = focused
    original = re.search(
        r"(?<!不)(?<!别)(?<!不要)(?:从|用|基于|回到)(?:原图|母图|原始图|原稿)(?:重新|重来|来做|再|开始|改)", scope.text
    )
    if restart:
        selected = restart
    elif original:
        parents = sources & candidates.keys()
        if len(parents) != 1:
            raise ValueError("无法唯一确认原图，请只连接要重新开始的底图。")
        selected = next(iter(parents))
    if annotated:
        if annotated not in candidates or (selected and selected != annotated):
            raise ValueError("标注底图与本次修改目标不一致，请重新圈选。")
        selected = annotated
    if selected and selected not in candidates and (scope.local_edit or restart):
        raise ValueError("局部修改没有引用当前选中的底图，请先连接要修改的实际版本。")
    if selected not in candidates:
        matches = [k for k, n in candidates.items() if not pinned or n.output["url"] == pinned]
        if len(matches) != 1:
            raise ValueError("局部修改必须引用唯一可用的底图，不能直接文生图重画。")
        selected = matches[0]
    source = candidates[selected]
    scope.verify_current(source)
    out = source.output
    version = effective_version(out, source.version)
    if version is None or source.status in ("failed", "cancelled", "generating", "queued", "needs_review"):
        raise ValueError("底图版本冲突或尚未就绪，请先核对来源。")
    if ep.get("mask_url") == out["url"]:
        raise ValueError("蒙版与底图是同一张图片，请重新圈选。")
    if pinned and pinned != out["url"]:
        raise ValueError("标注底图与当前选中版本不一致，请重新圈选。")
    if old := ep.get("edit_source"):
        if (
            not isinstance(old, dict)
            or old.get("id") != selected
            or old.get("version") != version
            or old.get("version_id") != out.get("active_version_id")
        ):
            raise ValueError("草稿底图已经换版，请重新核对。")
    ratio = str(out.get("ratio") or "").strip().replace("：", ":")
    if ratio and re.fullmatch(r"\d+:\d+", ratio):
        if explicit_ratio and params.get("ratio") not in (None, "", "auto", ratio):
            raise ValueError("局部修改的画幅与底图不同，请先确认是否改为扩图。")
        params["ratio"] = ratio
    mode = (
        "mask"
        if ep.get("mask_url")
        else "region"
        if ep.get("mask_bbox_pct")
        else "point"
        if ep.get("point_tags")
        else "reference"
    )
    ep["source_image_url"] = out["url"]
    ep["edit_source"] = {"id": selected, "version": version, "version_id": out.get("active_version_id"), "mode": mode}
    return ep


def edit_notice(edits: list[dict | None], nodes: dict[str, CanvasNode]) -> str:
    labels = {
        "mask": "蒙版内修改",
        "region": "框内修改",
        "point": "点标定位，仅近似保持画面",
        "reference": "参考图修改，仅近似保持画面",
    }
    notes = []
    for item in edits:
        src = (item or {}).get("edit_source")
        if src and src["id"] in nodes:
            title = (nodes[src["id"]].title or "图片")[:36]
            notes.append(f"底图「{title}」v{src['version']} · {labels[src['mode']]}。")
    return "".join(dict.fromkeys(notes))[:200]


def _extract_point_999_from_annotation(ann: dict[str, Any]) -> tuple[int, int] | None:
    pnorm = ann.get("point_norm")
    if not isinstance(pnorm, dict):
        return None
    has_pct = "x_pct" in pnorm or "y_pct" in pnorm
    has_xy = "x" in pnorm or "y" in pnorm
    if not (has_pct or has_xy):
        raise ValueError("点标缺少位置，请重新标注。")
    coords = [pnorm.get(k) for k in (("x_pct", "y_pct") if has_pct else ("x", "y"))]
    if any(type(v) not in (int, float) or not 0 <= v <= 100 for v in coords):
        raise ValueError("点标位置不完整或越界，请重新标注。")
    unit_low = str(pnorm.get("unit") or "").strip().lower()
    is_pct_mode = has_pct or unit_low in ("pct", "percent", "%")
    if is_pct_mode:
        raw_x = _safe_float(pnorm.get("x_pct", pnorm.get("x", 0.0)), 0.0)
        raw_y = _safe_float(pnorm.get("y_pct", pnorm.get("y", 0.0)), 0.0)
        return (
            min(999, max(0, round((raw_x / 100.0) * 1000.0))),
            min(999, max(0, round((raw_y / 100.0) * 1000.0))),
        )
    raw_x = _safe_float(pnorm.get("x", 0.0), 0.0)
    raw_y = _safe_float(pnorm.get("y", 0.0), 0.0)
    scale = 1000.0 if (0.0 <= raw_x <= 1.0 and 0.0 <= raw_y <= 1.0) else 10.0
    return (
        min(999, max(0, round(raw_x * scale))),
        min(999, max(0, round(raw_y * scale))),
    )


def _compute_bbox_pct_from_annotation(ann: dict[str, Any]) -> dict[str, int] | None:
    raw_bbox = ann.get("mask_bbox_pct")
    if isinstance(raw_bbox, dict):
        _validate_box(raw_bbox)
        if "x0" not in raw_bbox:
            raw_bbox = {
                "x0": raw_bbox["x"],
                "y0": raw_bbox["y"],
                "x1": raw_bbox["x"] + raw_bbox["w"],
                "y1": raw_bbox["y"] + raw_bbox["h"],
            }
        x0 = max(0, min(100, round(_safe_float(raw_bbox.get("x0"), 0.0))))
        y0 = max(0, min(100, round(_safe_float(raw_bbox.get("y0"), 0.0))))
        x1 = max(x0, min(100, round(_safe_float(raw_bbox.get("x1"), 100.0))))
        y1 = max(y0, min(100, round(_safe_float(raw_bbox.get("y1"), 100.0))))
        return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}
    reg = ann.get("region_norm") or ann.get("bbox_norm") or ann.get("rect_norm")
    if isinstance(reg, dict):
        _validate_box(reg)
        if "x0" in reg:
            raise ValueError("归一化选区需要 x、y、w、h。")
        rx = _safe_float(reg.get("x"), 0.0)
        ry = _safe_float(reg.get("y"), 0.0)
        rw = _safe_float(reg.get("w"), 0.0)
        rh = _safe_float(reg.get("h"), 0.0)
        if rx + rw > 1.0001 or ry + rh > 1.0001:
            raise ValueError("选区坐标越界，请重新标注。")
        x0 = max(0, min(100, round(rx * 100.0)))
        y0 = max(0, min(100, round(ry * 100.0)))
        x1 = max(x0, min(100, round((rx + rw) * 100.0)))
        y1 = max(y0, min(100, round((ry + rh) * 100.0)))
        return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}
    return None
