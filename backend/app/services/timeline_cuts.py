"""Frame-accurate roll edits, individual subtitle shifts and validation of resolved companion tracks."""

from collections.abc import Mapping
from typing import Any

from app.services.timeline_spec import (
    NodeResolver,
    TimelineSpec,
    _op_num,
    _op_str,
    _r3,
    compute_timeline_layout,
    normalize_timeline_spec,
    resolve_timeline_anchors,
)


def shift_cut_frames(
    before: TimelineSpec, right_idx: int, frames: object, resolve: NodeResolver
) -> tuple[TimelineSpec, str]:
    if not 0 < right_idx < len(before.video_clips) or type(frames) is not int or not 0 < abs(frames) <= 3600:
        raise ValueError("请指定切点右侧的 clip_id 和非零整数 frames，负数提前。")
    spec = before.model_copy(deep=True)
    left, right = spec.video_clips[right_idx - 1 : right_idx + 1]
    if right.transition_in.type != "none" or left.hold_sec or right.hold_sec:
        raise ValueError("该处有转场或定格，请先确认要移动的边界。")
    layout = compute_timeline_layout(before)
    fps = before.fps
    current = layout.clips[right_idx].start_sec
    target = round(current * fps) + frames
    delta = target / fps - current
    left.out_sec = _r3(left.out_sec + delta * left.speed)
    if right.media_type == "image":
        right.out_sec = _r3(right.out_sec - delta * right.speed)
    else:
        right.in_sec = _r3(right.in_sec + delta * right.speed)
    for clip in (left, right):
        info = resolve(clip.node_id)
        if info and (
            not info.has_media
            or info.node_type != clip.media_type
            or (clip.source_version is not None and info.active_version != clip.source_version)
        ):
            raise ValueError("切点引用的素材已变更或不可用，请先重新核对版本。")
        if (
            clip.in_sec < 0
            or clip.out_sec <= clip.in_sec
            or (clip.media_type == "video" and info and info.duration_sec and clip.out_sec > info.duration_sec + 0.0005)
            or (
                clip.media_type == "video"
                and clip.source_duration_sec is not None
                and clip.out_sec > clip.source_duration_sec + 0.0005
            )
        ):
            raise ValueError("相邻片段没有足够的源画面，不能保持总长移动切点。请确认可用入出点。")
    normalized, _ = normalize_timeline_spec(spec)
    resolved, _ = resolve_timeline_anchors(normalized)
    verify_cut_shift(before, resolved, frames, right_idx)
    return resolved, (
        f"{right.clip_id} 入点 {round(current * fps)} → {target} 帧（从 0 起，{target / fps:.3f}s，"
        f"{fps} fps），其他轨道未移动。帧位移不能证明单字落点。"
    )


def verify_cut_shift(before: TimelineSpec, after: TimelineSpec, frames: int, index: int | None = None) -> None:
    ignore = {"revision", "video_clips"}
    if before.model_dump(exclude=ignore) != after.model_dump(exclude=ignore):
        raise ValueError("移动切点会改变声音、字幕或工程设置，请先核对锚点。")
    old, new = compute_timeline_layout(before), compute_timeline_layout(after)
    if len(old.clips) != len(new.clips) or abs(old.total_duration_sec - new.total_duration_sec) > 0.0011:
        raise ValueError("只移动切点时请保留总时长和镜头数量。")
    moved = [
        i for i, (a, b) in enumerate(zip(old.clips, new.clips, strict=True)) if abs(a.start_sec - b.start_sec) > 0.0011
    ]
    if len(moved) != 1 or (index is not None and moved[0] != index):
        raise ValueError("请只移动指定切点，核对右侧片段 clip_id。")
    i = moved[0]
    expected = round(old.clips[i].start_sec * before.fps) + frames
    if abs(new.clips[i].start_sec - expected / before.fps) > 0.0011 or old.clips[i].transition_type != "none":
        raise ValueError(f"请按工程 {before.fps} fps 将硬切点移到第 {expected} 帧（从 0 起）。")
    for n, (a, b) in enumerate(zip(before.video_clips, after.video_clips, strict=True)):
        fields = set()
        if n == i - 1 or (n == i and a.media_type == "image"):
            fields = {"out_sec"}
        elif n == i:
            fields = {"in_sec"}
        if a.model_dump(exclude=fields) != b.model_dump(exclude=fields) or (
            n != i - 1 and abs(old.clips[n].end_sec - new.clips[n].end_sec) > 0.0011
        ):
            raise ValueError("只能调整相邻片段的入出点，不得更换素材或连带移动其他镜头。")


def shift_subtitle(spec: TimelineSpec, op: Mapping[str, Any]) -> str:
    """Move exactly one cue, preserving its text, duration and anchoring policy."""
    if ("op" in op and "type" in op and op["op"] != op["type"]) or set(op) - {"op", "type", "cue_id", "delta_sec"}:
        raise ValueError("shift_subtitle 仅接受 cue_id 和 delta_sec")
    cue_id = _op_str(op, "cue_id")
    sub = spec.subtitle
    items = [c for c in sub.cues if c.id == cue_id] if sub else []
    if not cue_id or len(items) != 1:
        raise ValueError("请先查看时间轴并提供唯一的字幕 cue_id")
    delta = _op_num(op, "delta_sec")
    if delta is None or isinstance(op.get("delta_sec"), bool) or not _r3(delta):
        raise ValueError("delta_sec 应为非零秒数，提前为负")
    cue = items[0]
    start, end = _r3(cue.start_sec + delta), _r3(cue.end_sec + delta)
    if start < 0 or end > _r3(compute_timeline_layout(spec).total_duration_sec):
        raise ValueError("移动后字幕超出时间轴，请检查秒数")
    if cue.anchor_clip_id:
        cue.anchor_offset_sec = _r3(cue.anchor_offset_sec + delta)
    cue.start_sec, cue.end_sec = start, end
    return f"移动字幕 {cue_id} 到 {start:.3f}–{end:.3f}s"
