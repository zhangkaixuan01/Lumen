"""Image studio mode and prompt policies."""

from __future__ import annotations

import math
from typing import Any

from app.agents.ops.serializers import (
    _safe_float,
)
from app.models.canvas import CanvasNode

_STUDIO_CANONICAL_RATIO_BUCKETS: tuple[tuple[str, float], ...] = (
    ("1:1", 1.0),
    ("16:9", 16.0 / 9.0),
    ("9:16", 9.0 / 16.0),
    ("4:3", 4.0 / 3.0),
    ("3:4", 3.0 / 4.0),
    ("4:5", 4.0 / 5.0),
    ("3:2", 3.0 / 2.0),
    ("2:3", 2.0 / 3.0),
    ("21:9", 21.0 / 9.0),
)


def _infer_studio_source_ratio(width: Any, height: Any) -> str:
    w_f = _safe_float(width, 0.0)
    h_f = _safe_float(height, 0.0)
    if not (math.isfinite(w_f) and math.isfinite(h_f)) or w_f <= 0.0 or h_f <= 0.0:
        return ""
    ar = w_f / h_f
    best_lbl = "1:1"
    best_dist = float("inf")
    for lbl, target_ar in _STUDIO_CANONICAL_RATIO_BUCKETS:
        dist = abs(math.log(ar / target_ar))
        if dist < best_dist:
            best_dist = dist
            best_lbl = lbl
    return best_lbl


def _build_image_studio_prompt_spec(
    mode: str,
    target: CanvasNode,
    raw_op: dict[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    """Build `(node_title, prompt, params_patch)` for studio `multi_angle`/`relight`/`erase`/`cutout`/`outpaint`."""
    base_title = str(target.title or "图片").strip()[:120]
    base_prompt = str((target.config or {}).get("prompt") or base_title).strip()
    extra = str(raw_op.get("prompt") or raw_op.get("extra_prompt") or "").strip()
    t_out = dict(target.output or {})
    t_params = dict((target.config or {}).get("params") or {})
    explicit_op_ratio = (
        str(
            raw_op.get("ratio")
            or raw_op.get("target_ratio")
            or ((raw_op.get("params") or {}).get("ratio") if isinstance(raw_op.get("params"), dict) else "")
        )
        .strip()
        .replace("：", ":")
    )
    canonical_studio_ratios = {lbl for lbl, _ in _STUDIO_CANONICAL_RATIO_BUCKETS}
    t_out_ratio_raw = str(t_out.get("ratio") or "").strip().replace("：", ":")
    t_out_ratio_canon = t_out_ratio_raw if t_out_ratio_raw in canonical_studio_ratios else ""
    inherited_ratio = (
        explicit_op_ratio
        if mode == "outpaint"
        else (
            explicit_op_ratio
            or t_out_ratio_canon
            or _infer_studio_source_ratio(t_out.get("width"), t_out.get("height"))
            or t_out_ratio_raw
            or str(t_params.get("ratio") or t_params.get("aspect_ratio") or "").strip().replace("：", ":")
        )
    )
    params_patch: dict[str, Any] = {"studio_mode": mode}
    if mode == "relight":
        params_patch["studio_action"] = "relight"
    if inherited_ratio:
        params_patch["ratio"] = inherited_ratio
    if isinstance(raw_op.get("params"), dict):
        params_patch.update(dict(raw_op["params"]))
        params_patch.setdefault("studio_mode", mode)
        if mode == "relight":
            params_patch.setdefault("studio_action", "relight")

    if mode == "multi_angle":
        angle_explicit = str(raw_op.get("angle") or raw_op.get("camera_angle") or "").strip()
        has_explicit_yaw = raw_op.get("yaw_deg") is not None or raw_op.get("yaw") is not None
        raw_pitch = raw_op.get("pitch_deg", raw_op.get("pitch"))
        scale_map = {
            "extreme_close_up": "极特写",
            "ecu": "极特写",
            "close_up": "特写",
            "cu": "特写",
            "medium_close_up": "近景",
            "mcu": "近景",
            "medium": "中景",
            "ms": "中景",
            "wide": "广角全景",
            "full": "全景",
            "long_shot": "远景",
        }
        raw_scale = str(raw_op.get("shot_scale") or raw_op.get("shot_zoom") or "中景").strip()
        scale_lbl = scale_map.get(raw_scale.lower(), raw_scale or "中景")
        extra_s = f"，{extra}" if extra else ""

        if angle_explicit and not has_explicit_yaw and raw_pitch is None:
            title = str(raw_op.get("title") or f"{base_title} · {angle_explicit}")[:200]
            prompt = (
                f"{base_prompt} · [多角度重拍：{angle_explicit}，{scale_lbl}景别，"
                f"严格保持参考图人物五官、服装、材质与光影风格完全一致{extra_s}]"
            )
            return title, prompt, params_patch

        yaw = _safe_float(raw_op.get("yaw_deg", raw_op.get("yaw")), 35.0)
        yaw = max(-180.0, min(180.0, yaw))
        if abs(yaw) < 1.0:
            yaw_lbl = "正面 0°"
        elif abs(abs(yaw) - 180.0) < 5.0:
            yaw_lbl = "背面 180°"
        elif yaw > 0:
            yaw_lbl = f"向右旋转 {int(round(yaw))}°"
        else:
            yaw_lbl = f"向左旋转 {int(round(abs(yaw)))}°"

        pitch_map = {
            "high": "俯拍",
            "high_angle": "俯拍",
            "bird_eye": "鸟瞰俯拍",
            "low": "仰拍",
            "low_angle": "仰拍",
            "eye": "平视",
            "eye_level": "平视",
            "俯拍": "俯拍",
            "平视": "平视",
            "仰拍": "仰拍",
        }
        if isinstance(raw_pitch, str) and raw_pitch.strip().lower() in pitch_map:
            pitch_lbl = pitch_map[raw_pitch.strip().lower()]
        elif raw_pitch is not None:
            p_deg = max(-90.0, min(90.0, _safe_float(raw_pitch, 0.0)))
            if p_deg >= 15.0:
                pitch_lbl = f"俯拍 +{int(round(p_deg))}°"
            elif p_deg <= -15.0:
                pitch_lbl = f"仰拍 {int(round(p_deg))}°"
            else:
                pitch_lbl = "平视 0°"
        else:
            pitch_lbl = "平视"

        angle_note = f"{angle_explicit}，" if angle_explicit else ""
        title = str(raw_op.get("title") or f"{base_title} · {yaw_lbl}{pitch_lbl}")[:200]
        prompt = (
            f"{base_prompt} · [多角度重拍：{angle_note}机位水平{yaw_lbl}，{pitch_lbl}视角，{scale_lbl}景别，"
            f"严格保持参考图人物五官、服装、材质与光影风格完全一致{extra_s}]"
        )
        return title, prompt, params_patch

    if mode == "relight":
        lighting_alias = str(raw_op.get("lighting") or raw_op.get("light_style") or "").strip()
        has_explicit_coords = (
            raw_op.get("light_x") is not None
            or raw_op.get("lightX") is not None
            or raw_op.get("light_y") is not None
            or raw_op.get("lightY") is not None
        )
        lx = max(0.0, min(1.0, _safe_float(raw_op.get("light_x", raw_op.get("lightX")), 0.3)))
        ly = max(0.0, min(1.0, _safe_float(raw_op.get("light_y", raw_op.get("lightY")), 0.25)))
        warmth = max(-100.0, min(100.0, _safe_float(raw_op.get("warmth"), 25.0)))
        rim = max(0.0, min(100.0, _safe_float(raw_op.get("rim_light", raw_op.get("rimLight")), 35.0)))
        dir_explicit = str(raw_op.get("direction") or raw_op.get("light_direction") or "").strip()
        dir_desc = dir_explicit or (
            f"{'左侧' if lx < 0.4 else ('右侧' if lx > 0.6 else '正面')}"
            f"{'顶光' if ly < 0.4 else ('底光' if ly > 0.7 else '柔光')}"
        )
        temp_desc = lighting_alias or ("暖金色调" if warmth > 15 else ("清冷蓝调" if warmth < -15 else "自然中性色温"))
        title = str(raw_op.get("title") or f"{base_title} · AI重打光")[:200]
        extra_s = f"，{extra}" if extra else ""
        if lighting_alias and not dir_explicit and not has_explicit_coords:
            light_spec = f"{lighting_alias}"
            if raw_op.get("rim_light") is not None or raw_op.get("rimLight") is not None:
                light_spec += f"，轮廓光强度 {int(round(rim))}%"
        else:
            light_spec = f"{dir_desc}，{temp_desc}，轮廓光强度 {int(round(rim))}%"
        prompt = (
            f"{base_prompt} · [AI 重新打光：{light_spec}，"
            f"保留参考图构图、人物五官与主体材质结构不变，仅重塑画面光影层次与明暗反射{extra_s}]"
        )
        return title, prompt, params_patch

    if mode == "erase":
        erase_desc = (
            str(raw_op.get("erase_target") or raw_op.get("description") or extra or "").strip()
            or "涂抹/指定区域的多余元素"
        )
        title = str(raw_op.get("title") or f"{base_title} · 智能擦除")[:200]
        prompt = (
            f"{base_prompt} · [智能擦除：精准移除{erase_desc}，并用周围背景环境纹理自然无缝修补，"
            "严格保持画面其余主体与构图细节完全不变]"
        )
        if str(raw_op.get("mask_url") or "").strip():
            params_patch["mask_url"] = str(raw_op["mask_url"]).strip()
        if isinstance(raw_op.get("mask_bbox_pct"), dict):
            params_patch["mask_bbox_pct"] = dict(raw_op["mask_bbox_pct"])
        elif raw_op.get("region_norm") is not None:
            rn = raw_op.get("region_norm")
            if isinstance(rn, dict):
                if "w" in rn or "h" in rn:
                    bx = _safe_float(rn.get("x"), 0.0)
                    by = _safe_float(rn.get("y"), 0.0)
                    bw = _safe_float(rn.get("w"), 0.0)
                    bh = _safe_float(rn.get("h"), 0.0)
                    scale = 100.0 if max(bx, by, bw, bh) <= 1.0 else 1.0
                    params_patch["mask_bbox_pct"] = {
                        "x": round(max(0.0, min(100.0, bx * scale)), 2),
                        "y": round(max(0.0, min(100.0, by * scale)), 2),
                        "w": round(max(0.0, min(100.0, bw * scale)), 2),
                        "h": round(max(0.0, min(100.0, bh * scale)), 2),
                    }
                elif ("x0" in rn and "x1" in rn) or ("x1" in rn and "x2" in rn):
                    if "x2" in rn:
                        rx0, ry0 = _safe_float(rn.get("x1"), 0.0), _safe_float(rn.get("y1"), 0.0)
                        rx1, ry1 = _safe_float(rn.get("x2"), 1.0), _safe_float(rn.get("y2"), 1.0)
                    else:
                        rx0, ry0 = _safe_float(rn.get("x0"), 0.0), _safe_float(rn.get("y0"), 0.0)
                        rx1, ry1 = _safe_float(rn.get("x1"), 1.0), _safe_float(rn.get("y1"), 1.0)
                    scale = 100.0 if max(rx0, ry0, rx1, ry1) <= 1.0 else 1.0
                    x0_p = round(max(0.0, min(100.0, rx0 * scale)), 2)
                    y0_p = round(max(0.0, min(100.0, ry0 * scale)), 2)
                    x1_p = round(max(x0_p, min(100.0, rx1 * scale)), 2)
                    y1_p = round(max(y0_p, min(100.0, ry1 * scale)), 2)
                    params_patch["mask_bbox_pct"] = {
                        "x": x0_p,
                        "y": y0_p,
                        "w": round(x1_p - x0_p, 2),
                        "h": round(y1_p - y0_p, 2),
                    }
            elif isinstance(rn, (list, tuple)) and len(rn) == 4:
                a, b, c, d = (_safe_float(v, 0.0) for v in rn)
                scale = 100.0 if max(a, b, c, d) <= 1.0 else 1.0
                x0_p = round(max(0.0, min(100.0, a * scale)), 2)
                y0_p = round(max(0.0, min(100.0, b * scale)), 2)
                x1_p = round(max(x0_p, min(100.0, c * scale)), 2)
                y1_p = round(max(y0_p, min(100.0, d * scale)), 2)
                params_patch["mask_bbox_pct"] = {
                    "x": x0_p,
                    "y": y0_p,
                    "w": round(x1_p - x0_p, 2),
                    "h": round(y1_p - y0_p, 2),
                }
        return title, prompt, params_patch

    if mode == "outpaint":
        eff_outpaint_ratio = str(params_patch.get("ratio") or explicit_op_ratio or "16:9").strip()
        params_patch["ratio"] = eff_outpaint_ratio
        if str(raw_op.get("mask_url") or "").strip():
            params_patch["mask_url"] = str(raw_op["mask_url"]).strip()
        if isinstance(raw_op.get("mask_bbox_pct"), dict):
            params_patch["mask_bbox_pct"] = dict(raw_op["mask_bbox_pct"])
        title = str(raw_op.get("title") or f"{base_title} · 扩图 {eff_outpaint_ratio}")[:200]
        extra_s = f"，{extra}" if extra else ""
        prompt = (
            f"{base_prompt} · [智能扩图：保持原图主体、人物五官与核心构图细节不变，"
            f"向四周自然延展补全至 {eff_outpaint_ratio} 画幅背景环境，边缘透视、光影与画风无缝衔接{extra_s}]"
        )
        return title, prompt, params_patch

    # `cutout`
    title = str(raw_op.get("title") or f"{base_title} · 透明抠图")[:200]
    prompt = extra or "保留参考图主体完整轮廓、细节与发丝边缘，精准去除背景输出纯透明底 PNG"
    params_patch["transparent_bg"] = True
    params_patch["background"] = "transparent"
    params_patch["cutout"] = True
    return title, prompt, params_patch
