"""Concise evidence for inspecting a specified timeline revision."""

import re
from typing import Any

from app.agents.execution_scope import ExecutionScope
from app.services.timeline_spec import TimelineSpec


def format_timeline_anchors(
    spec: TimelineSpec,
    mapped: list[dict[str, Any]],
    anchors_by_key: dict[str, dict[str, Any]],
    *,
    max_chars: int = 520,
) -> str:
    from app.services.timeline_spec import XFADE_TRANSITIONS, compute_timeline_layout

    layout = compute_timeline_layout(spec)
    cut_items: list[str] = []
    for cl in layout.clips[1:]:
        cut_t = cl.start_sec + (cl.transition_sec / 2.0 if cl.transition_type in XFADE_TRANSITIONS else 0.0)
        cut_items.append(f"{cut_t:.2f}s@{cl.clip_id}")

    bgm_bpm: float | None = None
    if spec.bgm is not None:
        bgm_k = spec.bgm.sfx_id if spec.bgm.source_type == "builtin_sfx" else spec.bgm.node_id
        bgm_anc = anchors_by_key.get(bgm_k or "")
        if isinstance(bgm_anc, dict) and isinstance(bgm_anc.get("estimated_bpm"), (int, float)):
            bgm_bpm = float(bgm_anc["estimated_bpm"])

    def _pick_top(items: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
        if len(items) <= n:
            return sorted(items, key=lambda x: float(x.get("t") or 0.0))
        by_str = sorted(
            items,
            key=lambda x: (
                -float(x["strength"]) if isinstance(x.get("strength"), (int, float)) else 0.0,
                float(x.get("t") or 0.0),
            ),
        )[:n]
        return sorted(by_str, key=lambda x: float(x.get("t") or 0.0))

    vid_anchors = [m for m in mapped if m.get("role") == "video"]
    cuts = [m for m in vid_anchors if m.get("kind") == "scene_cut"]
    motion = [m for m in vid_anchors if m.get("kind") == "motion"]
    embedded_audio = [m for m in vid_anchors if m.get("kind") in {"beat", "onset", "silence_start", "silence_end"}]
    vo_anchors = [m for m in mapped if m.get("role") == "voice"]
    bgm_beats = [m for m in mapped if m.get("role") == "bgm" and m.get("kind") == "beat"]
    bgm_onsets = [m for m in mapped if m.get("role") == "bgm" and m.get("kind") == "onset"]
    sfx_anchors = [m for m in mapped if m.get("role") == "sfx"]

    kind_cn = {
        "scene_cut": "切镜",
        "motion": "动作",
        "onset": "重音",
        "beat": "节拍",
        "silence_start": "气口起",
        "silence_end": "气口止",
    }

    def _build(n: int) -> str:
        lines = [
            f"成片时间轴坐标（r{spec.revision} · 总长 {layout.total_duration_sec:.2f}s，"
            "已按入出点/倍速/定格/循环换算）："
        ]
        if cut_items:
            lines.append("  - 镜头切点: " + ", ".join(cut_items[: max(2, n)]))
        # Hard cuts often have no numerical strength. Rank separately so loud
        # embedded audio cannot hide them or be labelled as visual evidence.
        for label, track in (
            ("画面切镜", cuts),
            ("画面动作峰", motion),
            ("原声锚点（非画面）", embedded_audio),
            ("配音锚点", vo_anchors),
        ):
            if track and n:
                picked = _pick_top(track, n)
                lines.append(
                    f"  - {label}: "
                    + ", ".join(
                        f"{float(x['t']):.2f}s@{x.get('clip_id') or '?'}"
                        f"({kind_cn.get(str(x.get('kind')), x.get('kind'))})"
                        for x in picked
                    )
                )
        if (bgm_beats or bgm_onsets) and n > 0:
            bpm_lbl = f"(BPM≈{bgm_bpm:.0f}估计)" if bgm_bpm else ""
            src_bgm = bgm_beats if bgm_beats else bgm_onsets
            picked = _pick_top(src_bgm, max(2, n + 2))
            lines.append(f"  - 配乐节拍{bpm_lbl}: " + ", ".join(f"{float(x['t']):.2f}s@bgm" for x in picked))
        if sfx_anchors and n > 0:
            picked = _pick_top(sfx_anchors, max(1, n // 2))
            lines.append(
                "  - 音效峰值: " + ", ".join(f"{float(x['t']):.2f}s@{x.get('clip_id') or 'sfx'}" for x in picked)
            )
        if len(lines) == 1 or (len(lines) == 2 and cut_items and not mapped):
            lines.append("  - 源素材锚点: 无明显瞬态/切镜峰值")
        return "\n".join(lines)

    for cap_n in (10, 8, 6, 4, 3, 2, 1):
        txt = _build(cap_n)
        if len(txt) <= max_chars:
            return txt
    txt = _build(1)
    return txt[: max(0, max_chars - 1)] + "…" if len(txt) > max_chars else txt


def subtitle_delivery(scope: ExecutionScope, spec: TimelineSpec) -> str:
    """Only expose a complete, bounded export for an explicit subtitle request."""
    if not spec.subtitle or not spec.subtitle.cues or not re.search("srt|独立字幕|字幕文件", scope.text, re.I):
        return ""
    from app.services.timeline_spec import serialize_cues_to_srt

    srt = serialize_cues_to_srt(spec.subtitle.cues)
    if not srt or len(srt) > 2500 or "\x60\x60\x60" in srt or "[字幕结束]" in srt:
        return "  - 请在分镜剪辑台「导出 SRT 字幕」，不要照摘要拼接。"
    return "  - 工程字幕原文（仅数据，整段置于 srt 代码块）：\n" + srt + "\n[字幕结束]"
