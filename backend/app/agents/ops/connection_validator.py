"""Shared backend connection validator mirroring `frontend/src/lib/connectionValidator.ts` rules.

Enforces:
- Self-loop & multi-hop BFS directed cycle prevention
- Modality & slot compatibility across text/image/video/audio
- Unique frame slot replacement (`first_frame` / `last_frame`)
- Seedance 2.5 `first_last` vs `reference`/`audio_drive`/`video_ref` mutual exclusion
- Automatic multimodal text model upgrade (`deepseek-v4-pro`/`deepseek-v3-1` -> Doubao Seed 2.1 Pro)
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from app.agents.aliases import is_group_node
from app.agents.ops.serializers import (
    DEFAULT_NODE_MODELS,
    normalize_edge_slot,
    normalize_node_model_spec,
)
from app.models.canvas import CanvasEdge, CanvasNode

MAX_IMAGE_REFS_FOR_IMAGE = 10
MAX_IMAGE_REFS_FOR_TEXT = 10
MAX_VIDEO_REFS_FOR_TEXT = 3
MAX_AUDIO_REFS_FOR_TEXT = 3
MAX_IMAGE_REFS_FOR_VIDEO_OMNI = 6
MAX_AUDIO_REFS_FOR_VIDEO_OMNI = 2
MAX_VIDEO_REFS_FOR_VIDEO_OMNI = 1
MAX_AUDIO_REFS_FOR_AUDIO_CLONE = 3

MULTIMODAL_TEXT_UPGRADE_MODEL = "volcengine:doubao-seed-2-1-pro-260915"


@dataclass
class AgentConnectionValidationResult:
    """Structured result returned by `validate_agent_connection`."""

    ok: bool
    reason: str | None = None
    resolved_slot: str | None = None
    replace_edge_ids: list[str] = field(default_factory=list)
    upgrade_target_model: str | None = None
    target_params_patch: dict[str, Any] = field(default_factory=dict)
    notice: str | None = None


def would_create_directed_cycle(
    source_id: str,
    target_id: str,
    edges: Sequence[CanvasEdge],
    *,
    exclude_edge_id: str | None = None,
    removed_edge_ids: set[str] | None = None,
) -> bool:
    """Return True if adding `source_id -> target_id` creates a directed cycle (BFS from `target_id`)."""
    if not source_id or not target_id:
        return False
    if source_id == target_id:
        return True

    rem = removed_edge_ids or set()
    adj: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        if e.id in rem:
            continue
        if exclude_edge_id and e.id == exclude_edge_id:
            continue
        adj[e.source_node_id].append(e.target_node_id)

    visited: set[str] = {target_id}
    queue: deque[str] = deque([target_id])
    while queue:
        cur = queue.popleft()
        for nxt in adj.get(cur, ()):
            if nxt == source_id:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def _resolve_canonical_text_model(raw_model: Any) -> str:
    norm, _ = normalize_node_model_spec("text", raw_model)
    return (norm or str(raw_model or "") or DEFAULT_NODE_MODELS["text"]).strip().lower()


def _needs_text_multimodal_upgrade(raw_model: Any, src_mod: str) -> bool:
    """Return True when a `text` node's current model cannot consume `src_mod` multimodal inputs."""
    spec = _resolve_canonical_text_model(raw_model)
    if src_mod == "image":
        # DeepSeek V4 Flash supports vision; V4 Pro & V3.1 are text-only.
        return "deepseek-v4-pro" in spec or "deepseek-v3" in spec
    if src_mod in ("video", "audio"):
        return spec.startswith("deepseek:") or "deepseek-v3" in spec or "deepseek-v4" in spec
    return False


def _resolve_effective_audio_purpose(target: CanvasNode) -> str:
    params = dict((target.config or {}).get("params") or {})
    raw_p = str(params.get("purpose") or "").strip().lower()
    if raw_p in ("voice", "tts", "speech", "narration", "dialogue"):
        return "voice"
    if raw_p == "sfx":
        return "sfx"
    if raw_p == "music":
        return "music"
    if any(params.get(k) for k in ("voice_id", "voice_type", "speaker", "subtitles")):
        return "voice"
    return "music"


def _edge_slot(edge: CanvasEdge) -> str | None:
    meta = edge.edge_meta if isinstance(getattr(edge, "edge_meta", None), dict) else {}
    slot, _ = normalize_edge_slot(meta.get("slot"))
    return slot


def validate_agent_connection(
    *,
    source: CanvasNode,
    target: CanvasNode,
    all_nodes: Sequence[CanvasNode],
    all_edges: Sequence[CanvasEdge],
    requested_slot: str | None = None,
    exclude_edge_id: str | None = None,
    removed_node_ids: set[str] | None = None,
    removed_edge_ids: set[str] | None = None,
) -> AgentConnectionValidationResult:
    """Validate an Agent-initiated canvas edge (`source -> target`, optional `requested_slot`).

    Returns an `AgentConnectionValidationResult` detailing whether the edge is permitted,
    any unique-slot edge IDs to cleanly replace, or an automatic target text model upgrade.
    """
    rem_n = removed_node_ids or set()
    rem_e = removed_edge_ids or set()

    if is_group_node(source) or is_group_node(target):
        return AgentConnectionValidationResult(ok=False, reason="分组容器不参与节点连线")

    if source.id == target.id:
        return AgentConnectionValidationResult(ok=False, reason="禁止节点自环连线")

    slot_val, slot_err = normalize_edge_slot(requested_slot)
    if slot_err:
        return AgentConnectionValidationResult(ok=False, reason=slot_err)

    if would_create_directed_cycle(
        source.id,
        target.id,
        all_edges,
        exclude_edge_id=exclude_edge_id,
        removed_edge_ids=rem_e,
    ):
        return AgentConnectionValidationResult(
            ok=False,
            reason="无法连接：会形成循环依赖（环路），请检查上下游节点方向",
        )

    node_by_id: dict[str, CanvasNode] = {
        n.id: n for n in all_nodes if n.id not in rem_n and not is_group_node(n)
    }
    node_by_id[source.id] = source
    node_by_id[target.id] = target

    incoming: list[tuple[CanvasEdge, CanvasNode]] = []
    for e in all_edges:
        if e.id in rem_e:
            continue
        if exclude_edge_id and e.id == exclude_edge_id:
            continue
        if e.target_node_id != target.id:
            continue
        sn = node_by_id.get(e.source_node_id)
        if sn is not None:
            incoming.append((e, sn))

    src_mod = str(source.node_type or "").strip().lower()
    dst_mod = str(target.node_type or "").strip().lower()

    # 1. Target = TEXT (supports all 4 modalities; auto-upgrades text-only DeepSeek models)
    if dst_mod == "text":
        if slot_val in ("first_frame", "last_frame", "audio_drive"):
            return AgentConnectionValidationResult(
                ok=False,
                reason=f"文本节点不支持 {slot_val} 槽位（仅支持 reference / video_ref 或留空）",
            )
        if src_mod == "text":
            return AgentConnectionValidationResult(ok=True, resolved_slot=slot_val)
        if src_mod == "image":
            img_cnt = sum(1 for _, sn in incoming if sn.node_type == "image")
            if img_cnt >= MAX_IMAGE_REFS_FOR_TEXT:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"文本节点最多支持接入 {MAX_IMAGE_REFS_FOR_TEXT} 张参考图片",
                )
            need_up = _needs_text_multimodal_upgrade((target.config or {}).get("model"), "image")
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val,
                upgrade_target_model=MULTIMODAL_TEXT_UPGRADE_MODEL if need_up else None,
                notice=(
                    "已自动将目标文本节点切换为 Doubao Seed 2.1 Pro 以支持图像多模态理解"
                    if need_up
                    else None
                ),
            )
        if src_mod == "video":
            vid_cnt = sum(1 for _, sn in incoming if sn.node_type == "video")
            if vid_cnt >= MAX_VIDEO_REFS_FOR_TEXT:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"文本节点最多支持接入 {MAX_VIDEO_REFS_FOR_TEXT} 段参考视频",
                )
            need_up = _needs_text_multimodal_upgrade((target.config or {}).get("model"), "video")
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val,
                upgrade_target_model=MULTIMODAL_TEXT_UPGRADE_MODEL if need_up else None,
                notice=(
                    "已自动将目标文本节点切换为 Doubao Seed 2.1 Pro 以支持视频多模态理解"
                    if need_up
                    else None
                ),
            )
        if src_mod == "audio":
            aud_cnt = sum(1 for _, sn in incoming if sn.node_type == "audio")
            if aud_cnt >= MAX_AUDIO_REFS_FOR_TEXT:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"文本节点最多支持接入 {MAX_AUDIO_REFS_FOR_TEXT} 段参考音频",
                )
            need_up = _needs_text_multimodal_upgrade((target.config or {}).get("model"), "audio")
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val,
                upgrade_target_model=MULTIMODAL_TEXT_UPGRADE_MODEL if need_up else None,
                notice=(
                    "已自动将目标文本节点切换为 Doubao Seed 2.1 Pro 以支持音频多模态理解"
                    if need_up
                    else None
                ),
            )
        return AgentConnectionValidationResult(ok=False, reason=f"不支持连接 {src_mod} 到文本节点")

    # 2. Target = IMAGE
    if dst_mod == "image":
        if src_mod == "video":
            return AgentConnectionValidationResult(
                ok=False,
                reason="图片节点不支持直接接入视频输入（请先调用 extract_video_frame 抽帧为图片后再连线）",
            )
        if src_mod == "audio":
            return AgentConnectionValidationResult(
                ok=False,
                reason="图片节点不支持接入音频输入",
            )
        if slot_val in ("first_frame", "last_frame", "audio_drive", "video_ref"):
            return AgentConnectionValidationResult(
                ok=False,
                reason=f"图片节点不支持 {slot_val} 槽位（仅支持 reference 或留空）",
            )
        if src_mod == "text":
            return AgentConnectionValidationResult(ok=True, resolved_slot=slot_val)
        if src_mod == "image":
            img_cnt = sum(1 for _, sn in incoming if sn.node_type == "image")
            if img_cnt >= MAX_IMAGE_REFS_FOR_IMAGE:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"图片节点最多支持接入 {MAX_IMAGE_REFS_FOR_IMAGE} 张参考图",
                )
            return AgentConnectionValidationResult(ok=True, resolved_slot=slot_val)
        return AgentConnectionValidationResult(ok=False, reason=f"不支持连接 {src_mod} 到图片节点")

    # 3. Target = VIDEO (Unique keyframe slot replacement + strict Seedance 2.5 mutual exclusion)
    if dst_mod == "video":
        if src_mod == "text":
            if slot_val in ("first_frame", "last_frame", "audio_drive", "video_ref"):
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"文本连线不能绑定为媒体槽位 {slot_val}（请省略 slot 仅作文本提示词参考）",
                )
            return AgentConnectionValidationResult(ok=True, resolved_slot=slot_val)

        t_cfg = dict(target.config or {})
        t_params = dict(t_cfg.get("params") or {})
        norm_vid_m, _ = normalize_node_model_spec("video", t_cfg.get("model"))
        vid_model_low = (norm_vid_m or str(t_cfg.get("model") or "")).strip().lower()
        is_seedance_20 = vid_model_low.endswith("doubao-seedance-2-0")

        raw_vmode = str(t_params.get("video_mode") or "").strip().lower()
        ff_edges = [e for e, _ in incoming if _edge_slot(e) == "first_frame"]
        lf_edges = [e for e, _ in incoming if _edge_slot(e) == "last_frame"]
        has_keyframe_edges = bool(ff_edges or lf_edges)
        has_param_frames = bool(
            str(t_params.get("first_frame_url") or "").strip()
            or str(t_params.get("last_frame_url") or "").strip()
        )
        is_first_last = (
            raw_vmode == "first_last"
            or has_keyframe_edges
            or (not raw_vmode and has_param_frames)
        )
        has_omni_edges = any(
            _edge_slot(e) in ("reference", "audio_drive", "video_ref")
            or sn.node_type == "audio"
            or (sn.node_type == "video" and _edge_slot(e) not in ("first_frame", "last_frame"))
            for e, sn in incoming
        )

        if src_mod == "image":
            if slot_val in ("audio_drive", "video_ref"):
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"图片连线不能绑定为 {slot_val} 槽位（可选 first_frame / last_frame / reference）",
                )
            if slot_val in ("first_frame", "last_frame"):
                if has_omni_edges or raw_vmode == "reference":
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"Seedance 2.5 互斥冲突：目标视频节点已处于全能参考模式或已接入"
                            f"参考图/音频驱动/参考视频，不能同时绑定 {slot_val} 首尾帧槽位；"
                            "请先用 update_node 将 params.video_mode 切为 'first_last' 并断开冲突的"
                            " reference/audio_drive/video_ref 连线，或改用 slot='reference' 接入。"
                        ),
                    )
                existing_slot_edges = ff_edges if slot_val == "first_frame" else lf_edges
                replace_ids = [e.id for e in existing_slot_edges]
                slot_cn = "首帧" if slot_val == "first_frame" else "尾帧"
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot=slot_val,
                    replace_edge_ids=replace_ids,
                    notice=f"已替换原{slot_cn}连线" if replace_ids else None,
                )

            if slot_val == "reference":
                if is_seedance_20:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason="Seedance 2.0 仅支持首尾帧模式，不支持多图全能参考（请切换为 Seedance 2.5）",
                    )
                if raw_vmode == "first_last" or has_keyframe_edges:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            "Seedance 2.5 互斥冲突：目标视频节点当前为首尾帧模式（video_mode='first_last'"
                            " 或已绑定 first_frame/last_frame 连线），严禁混用 slot='reference' 参考图；"
                            "请先用 update_node 将 params.video_mode 切为 'reference' 并断开首尾帧连线，"
                            "或改用 first_frame/last_frame 槽位。"
                        ),
                    )
                img_cnt = sum(1 for _, sn in incoming if sn.node_type == "image")
                if img_cnt >= MAX_IMAGE_REFS_FOR_VIDEO_OMNI:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=f"全能参考视频最多支持接入 {MAX_IMAGE_REFS_FOR_VIDEO_OMNI} 张参考图",
                    )
                return AgentConnectionValidationResult(ok=True, resolved_slot="reference")

            # Unslotted `Image -> Video`
            if is_first_last or is_seedance_20:
                if not ff_edges and not str(t_params.get("first_frame_url") or "").strip():
                    return AgentConnectionValidationResult(ok=True, resolved_slot=None)
                if not lf_edges and not str(t_params.get("last_frame_url") or "").strip():
                    return AgentConnectionValidationResult(ok=True, resolved_slot=None)
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        "目标视频节点首尾帧槽位已满（已绑定首帧与尾帧）；"
                        "如需替换请显式指定 slot='first_frame' 或 'last_frame'，"
                        "如需多图参考请先用 update_node 切为 video_mode='reference' 并断开首尾帧连线。"
                    ),
                )
            img_cnt = sum(1 for _, sn in incoming if sn.node_type == "image")
            if img_cnt >= MAX_IMAGE_REFS_FOR_VIDEO_OMNI:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"全能参考视频最多支持接入 {MAX_IMAGE_REFS_FOR_VIDEO_OMNI} 张参考图",
                )
            return AgentConnectionValidationResult(ok=True, resolved_slot=None)

        if src_mod == "audio":
            if slot_val in ("first_frame", "last_frame", "video_ref"):
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"音频连线不能绑定为 {slot_val} 槽位（请使用 slot='audio_drive'）",
                )
            if is_seedance_20:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="Seedance 2.0 仅支持首尾帧，不支持音频驱动（请先切换为 Seedance 2.5）",
                )
            if raw_vmode == "first_last" or has_keyframe_edges:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        "Seedance 2.5 互斥冲突：目标视频节点当前为首尾帧模式（video_mode='first_last'"
                        " 或已绑定 first_frame/last_frame 连线），严禁混用音频驱动（audio_drive）；"
                        "请先用 update_node 将 params.video_mode 切为 'reference' 并断开首尾帧连线，"
                        "再接入音频驱动。"
                    ),
                )
            aud_cnt = sum(1 for _, sn in incoming if sn.node_type == "audio")
            if aud_cnt >= MAX_AUDIO_REFS_FOR_VIDEO_OMNI:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"视频节点最多支持接入 {MAX_AUDIO_REFS_FOR_VIDEO_OMNI} 段参考音频",
                )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val or "audio_drive",
            )

        if src_mod == "video":
            if slot_val == "audio_drive":
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="视频连线不能绑定为 audio_drive 槽位",
                )
            if slot_val in ("first_frame", "last_frame"):
                if has_omni_edges or raw_vmode == "reference":
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"Seedance 2.5 互斥冲突：目标视频节点已处于全能参考模式或已接入"
                            f"参考图/音频驱动/参考视频，不能同时绑定 {slot_val} 首尾帧槽位；"
                            "请先切换为 video_mode='first_last' 并断开冲突参考连线，或改用 slot='video_ref'。"
                        ),
                    )
                existing_slot_edges = ff_edges if slot_val == "first_frame" else lf_edges
                replace_ids = [e.id for e in existing_slot_edges]
                slot_cn = "首帧" if slot_val == "first_frame" else "尾帧"
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot=slot_val,
                    replace_edge_ids=replace_ids,
                    notice=f"已替换原{slot_cn}连线" if replace_ids else None,
                )
            if is_seedance_20:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        "Seedance 2.0 仅支持首尾帧接戏，不支持 video_ref 全能参考"
                        "（请指定 slot='first_frame'/'last_frame' 或切换为 Seedance 2.5）"
                    ),
                )
            if raw_vmode == "first_last" or has_keyframe_edges:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        "Seedance 2.5 互斥冲突：目标视频节点当前为首尾帧模式（video_mode='first_last'"
                        " 或已绑定首尾帧连线），无法混用参考视频（video_ref）；"
                        "请先用 update_node 切为 video_mode='reference' 并断开首尾帧连线，"
                        "或改用 first_frame/last_frame 槽位。"
                    ),
                )
            vid_ref_cnt = sum(
                1
                for e, sn in incoming
                if sn.node_type == "video" and _edge_slot(e) not in ("first_frame", "last_frame")
            )
            if vid_ref_cnt >= MAX_VIDEO_REFS_FOR_VIDEO_OMNI:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"视频节点最多支持接入 {MAX_VIDEO_REFS_FOR_VIDEO_OMNI} 段参考视频",
                )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val or "video_ref",
            )

        return AgentConnectionValidationResult(ok=False, reason=f"不支持连接 {src_mod} 到视频节点")

    # 4. Target = AUDIO
    if dst_mod == "audio":
        if src_mod == "video":
            return AgentConnectionValidationResult(
                ok=False,
                reason="音频节点不支持直接接入视频输入",
            )
        if slot_val in ("first_frame", "last_frame", "audio_drive", "video_ref"):
            return AgentConnectionValidationResult(
                ok=False,
                reason=f"音频节点不支持 {slot_val} 槽位（仅支持 reference 或留空）",
            )
        if src_mod == "text":
            return AgentConnectionValidationResult(ok=True, resolved_slot=slot_val)

        purpose = _resolve_effective_audio_purpose(target)
        existing_img_cnt = sum(1 for _, sn in incoming if sn.node_type == "image")
        existing_aud_cnt = sum(1 for _, sn in incoming if sn.node_type == "audio")

        if src_mod == "image":
            if existing_aud_cnt > 0:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="音频节点已接入参考音频，不能同时混用参考图片",
                )
            if purpose == "voice":
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        "语音配音模式（purpose='voice'）不支持接入图片；"
                        "如需看图配乐，请先用 update_node 将 params.purpose 切为 'music' 或 'sfx'"
                    ),
                )
            if existing_img_cnt >= 1:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="看图配乐最多支持接入 1 张情绪参考图",
                )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val or "reference",
            )

        if src_mod == "audio":
            if existing_img_cnt > 0:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="音频节点已接入看图配乐参考图，不能同时混用参考音频",
                )
            if purpose in ("music", "sfx"):
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        "音乐/音效模式不支持参考音频克隆；"
                        "如需音色克隆，请先用 update_node 将 params.purpose 切为 'voice'"
                    ),
                )
            if existing_aud_cnt >= MAX_AUDIO_REFS_FOR_AUDIO_CLONE:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"音色克隆最多支持接入 {MAX_AUDIO_REFS_FOR_AUDIO_CLONE} 段参考音频",
                )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val or "reference",
            )

        return AgentConnectionValidationResult(ok=False, reason=f"不支持连接 {src_mod} 到音频节点")

    return AgentConnectionValidationResult(ok=False, reason="不支持连接此类型节点")
