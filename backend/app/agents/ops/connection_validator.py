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
    _coerce_param_bool,
    _extract_duration_int,
    format_node_model_label,
    is_voice_clone_audio_model,
    normalize_edge_slot,
    normalize_node_model_spec,
)
from app.models.canvas import CanvasEdge, CanvasNode
from app.providers.volcengine.audio import is_seed_audio_1_5_model

MAX_IMAGE_REFS_FOR_IMAGE = 10
MAX_IMAGE_REFS_FOR_TEXT = 10
MAX_VIDEO_REFS_FOR_TEXT = 3
MAX_AUDIO_REFS_FOR_TEXT = 3
MAX_IMAGE_REFS_FOR_VIDEO_OMNI = 30
MAX_VIDEO_REFS_FOR_VIDEO_OMNI = 10
MAX_AUDIO_REFS_FOR_VIDEO_OMNI = 10
MAX_TOTAL_REFS_FOR_VIDEO_OMNI = 50
MAX_IMAGE_REFS_FOR_SEEDANCE_2_5_FLASH = 10
MAX_VIDEO_REFS_FOR_SEEDANCE_2_5_FLASH = 5
MAX_AUDIO_REFS_FOR_SEEDANCE_2_5_FLASH = 5
MAX_TOTAL_REFS_FOR_SEEDANCE_2_5_FLASH = 20
MAX_IMAGE_REFS_FOR_SEEDANCE_2_0 = 9
MAX_VIDEO_REFS_FOR_SEEDANCE_2_0 = 3
MAX_AUDIO_REFS_FOR_SEEDANCE_2_0 = 3
MAX_TOTAL_REFS_FOR_SEEDANCE_2_0 = 15
MAX_IMAGE_REFS_FOR_HAPPYWAN = 50
MAX_AUDIO_REFS_FOR_HAPPYWAN = 10
MAX_VIDEO_REFS_FOR_HAPPYWAN = 10
MAX_TOTAL_REFS_FOR_HAPPYWAN = 70
MAX_AUDIO_REFS_FOR_AUDIO_CLONE = 3
MAX_AUDIO_REFS_FOR_SEED_AUDIO_1_5 = 6
MAX_AUDIO_REFS_FOR_VOICE_CLONE = 1

MULTIMODAL_TEXT_UPGRADE_MODEL = "volcengine:doubao-seed-2-1-pro-260915"
DASHSCOPE_MULTIMODAL_TEXT_UPGRADE_MODEL = "dashscope:qwen3.8-omni-flash"
SEED_AUDIO_1_5_UPGRADE_MODEL = "volcengine:doubao-seed-audio-1-5-261128"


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
    is_minimax_m4 = "minimax-m4" in spec or spec.startswith("minimax:")
    if src_mod == "image":
        # DeepSeek V4 Flash supports vision; V4 Pro, V3.1 & MiniMax-M4 are text-only.
        return "deepseek-v4-pro" in spec or "deepseek-v3" in spec or is_minimax_m4
    if src_mod in ("video", "audio"):
        return (
            spec.startswith("deepseek:")
            or "deepseek-v3" in spec
            or "deepseek-v4" in spec
            or is_minimax_m4
        )
    return False


def _resolve_multimodal_text_upgrade_target(
    *,
    src_mod: str = "image",
    ark_enabled: bool | None = None,
    dashscope_key_enabled: bool | None = None,
    deepseek_enabled: bool | None = None,
) -> tuple[str | None, str | None]:
    if ark_enabled is False and dashscope_key_enabled is True:
        return DASHSCOPE_MULTIMODAL_TEXT_UPGRADE_MODEL, "Qwen 3.8 Omni Flash"
    if ark_enabled is False and not dashscope_key_enabled:
        if bool(deepseek_enabled) and src_mod in ("image", "video"):
            return "deepseek:deepseek-flash", "DeepSeek V4 Flash"
        return None, None
    return MULTIMODAL_TEXT_UPGRADE_MODEL, "Doubao Seed 2.1 Pro"


def _resolve_effective_audio_purpose(target: CanvasNode) -> str:
    cfg = dict(target.config or {})
    raw_model = cfg.get("model")
    norm_model, _ = normalize_node_model_spec("audio", raw_model)
    eff_m_low = (norm_model or str(raw_model or "")).strip().lower()
    if eff_m_low.startswith("minimax:speech-") or eff_m_low.startswith("speech-2.8"):
        return "voice"
    if eff_m_low.startswith("minimax:music-") or eff_m_low.startswith("music-3.0"):
        return "music"
    if is_voice_clone_audio_model(raw_model) or is_voice_clone_audio_model(norm_model):
        return "voice"
    params = dict(cfg.get("params") or {})
    raw_p = str(params.get("purpose") or "").strip().lower()
    if raw_p in ("separate", "split", "stem", "stems"):
        return "separate"
    if raw_p in ("dubbing", "dub", "translate_dub"):
        return "dubbing"
    if raw_p in ("voice", "tts", "speech", "narration", "dialogue"):
        return "voice"
    if raw_p == "sfx":
        return "sfx"
    if raw_p == "music":
        return "music"
    if any(
        params.get(k)
        for k in ("voice_clone_id", "voice_id", "voice_type", "speaker", "subtitles")
    ):
        return "voice"
    return "music"


def _classify_image_model_limits(raw_model: Any) -> tuple[str, int]:
    norm_img_m, _ = normalize_node_model_spec("image", raw_model)
    spec = (norm_img_m or str(raw_model or "")).strip().lower().replace("_", "-")
    if "qwen-image" in spec or "qwenimage" in spec:
        return "Qwen-Image 3.0 Pro", 3
    if "wan2.7-image" in spec or "wan-2.7-image" in spec or "wan2-7-image" in spec:
        return "Wan 2.7 Image Pro", 4
    lbl = format_node_model_label(norm_img_m or str(raw_model or "")) or "图片节点"
    return lbl, MAX_IMAGE_REFS_FOR_IMAGE


def _classify_video_model_limits(raw_model: Any) -> tuple[str, str, int, int, int, int]:
    """Return `(family, display_label, max_img, max_vid, max_aud, max_total)` for a video model spec."""
    norm_vid_m, _ = normalize_node_model_spec("video", raw_model)
    spec = (norm_vid_m or str(raw_model or "")).strip().lower().replace("_", "-")
    if (
        "wan2.2-s2v" in spec
        or "wan-2.2-s2v" in spec
        or "wan2-2-s2v" in spec
        or "wan22-s2v" in spec
        or "wan-s2v" in spec
        or spec in ("s2v", "dashscope:s2v")
    ):
        return ("wan2_2_s2v", "万相 Wan 2.2 数字人口型", 1, 0, 1, 2)
    if "wan3.0" in spec or "wan-3.0" in spec or "wan3-0" in spec or "wan30" in spec:
        lbl_w3 = "万相 Wan 3.0 Prime" if "prime" in spec else "万相 Wan 3.0"
        return ("wan3_0", lbl_w3, 10, 5, 5, 20)
    if "happywan" in spec or "happy-wan" in spec:
        lbl_hw = "HappyWan Prime" if "prime" in spec else "HappyWan"
        return (
            "happywan",
            lbl_hw,
            MAX_IMAGE_REFS_FOR_HAPPYWAN,
            MAX_VIDEO_REFS_FOR_HAPPYWAN,
            MAX_AUDIO_REFS_FOR_HAPPYWAN,
            MAX_TOTAL_REFS_FOR_HAPPYWAN,
        )
    if "minimax-h3" in spec or "hailuo-h3" in spec or spec in ("h3", "minimax:h3"):
        return ("minimax_h3", "海螺 MiniMax H3", 4, 1, 1, 6)
    if "hailuo-2.3" in spec or "hailuo-2-3" in spec or "hailuo2.3" in spec or "hailuo23" in spec:
        lbl_hl = "海螺 Hailuo 2.3 Fast" if "fast" in spec else "海螺 Hailuo 2.3"
        return ("hailuo_2_3", lbl_hl, 1, 0, 0, 1)
    if spec.startswith("kling:") or "kling" in spec:
        if "4.5" in spec or "4-5" in spec or "kling45" in spec:
            return ("kling_4_5", "可灵 Kling 4.5 Preview", 2, 0, 0, 2)
        if "omni" in spec:
            return ("kling_v3_omni", "可灵 Kling 3.0 Omni", 7, 1, 0, 8)
        return ("kling_v3", "可灵 Kling 3.0", 2, 0, 0, 2)
    if "seedance-2-6" in spec or "seedance-2.6" in spec or "seedance2.6" in spec or "seedance26" in spec:
        return (
            "seedance_2_6",
            "Seedance 2.6",
            MAX_IMAGE_REFS_FOR_VIDEO_OMNI,
            MAX_VIDEO_REFS_FOR_VIDEO_OMNI,
            MAX_AUDIO_REFS_FOR_VIDEO_OMNI,
            MAX_TOTAL_REFS_FOR_VIDEO_OMNI,
        )
    if (
        "seedance-2-0" in spec
        or "seedance-2.0" in spec
        or "seedance2.0" in spec
        or "seedance2-0" in spec
    ):
        return (
            "seedance_2_0",
            "Seedance 2.0",
            MAX_IMAGE_REFS_FOR_SEEDANCE_2_0,
            MAX_VIDEO_REFS_FOR_SEEDANCE_2_0,
            MAX_AUDIO_REFS_FOR_SEEDANCE_2_0,
            MAX_TOTAL_REFS_FOR_SEEDANCE_2_0,
        )
    if "flash" in spec:
        return (
            "seedance_2_5_flash",
            "Seedance 2.5 Flash",
            MAX_IMAGE_REFS_FOR_SEEDANCE_2_5_FLASH,
            MAX_VIDEO_REFS_FOR_SEEDANCE_2_5_FLASH,
            MAX_AUDIO_REFS_FOR_SEEDANCE_2_5_FLASH,
            MAX_TOTAL_REFS_FOR_SEEDANCE_2_5_FLASH,
        )
    return (
        "seedance_2_5",
        "Seedance 2.5",
        MAX_IMAGE_REFS_FOR_VIDEO_OMNI,
        MAX_VIDEO_REFS_FOR_VIDEO_OMNI,
        MAX_AUDIO_REFS_FOR_VIDEO_OMNI,
        MAX_TOTAL_REFS_FOR_VIDEO_OMNI,
    )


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
    ark_enabled: bool | None = None,
    dashscope_key_enabled: bool | None = None,
    kling_enabled: bool | None = None,
    minimax_enabled: bool | None = None,
    deepseek_enabled: bool | None = None,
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
        edge_meta = getattr(e, "edge_meta", None)
        if (
            isinstance(edge_meta, dict)
            and str(edge_meta.get("relation") or "").strip().lower() == "derived"
        ):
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
        up_model, up_label = _resolve_multimodal_text_upgrade_target(
            src_mod=src_mod,
            ark_enabled=ark_enabled,
            dashscope_key_enabled=dashscope_key_enabled,
            deepseek_enabled=deepseek_enabled,
        )
        cur_norm, _ = normalize_node_model_spec("text", (target.config or {}).get("model"))
        if src_mod == "image":
            img_cnt = sum(1 for _, sn in incoming if sn.node_type == "image")
            if img_cnt >= MAX_IMAGE_REFS_FOR_TEXT:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"文本节点最多支持接入 {MAX_IMAGE_REFS_FOR_TEXT} 张参考图片",
                )
            need_up = _needs_text_multimodal_upgrade((target.config or {}).get("model"), "image")
            eff_up = (
                up_model
                if (need_up and up_model is not None and cur_norm != up_model)
                else None
            )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val,
                upgrade_target_model=eff_up,
                notice=(
                    f"已自动将目标文本节点切换为 {up_label} 以支持图像多模态理解"
                    if eff_up and up_label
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
            eff_up = (
                up_model
                if (need_up and up_model is not None and cur_norm != up_model)
                else None
            )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val,
                upgrade_target_model=eff_up,
                notice=(
                    f"已自动将目标文本节点切换为 {up_label} 以支持视频多模态理解"
                    if eff_up and up_label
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
            eff_up = (
                up_model
                if (need_up and up_model is not None and cur_norm != up_model)
                else None
            )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val,
                upgrade_target_model=eff_up,
                notice=(
                    f"已自动将目标文本节点切换为 {up_label} 以支持音频多模态理解"
                    if eff_up and up_label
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
            img_lbl, max_img_for_target = _classify_image_model_limits(
                (target.config or {}).get("model")
            )
            img_cnt = sum(1 for _, sn in incoming if sn.node_type == "image")
            if img_cnt >= max_img_for_target:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{img_lbl} 最多支持接入 {max_img_for_target} 张参考图",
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
        (
            vid_family,
            vid_model_label,
            max_img_refs,
            max_vid_refs,
            max_aud_refs,
            max_total_refs,
        ) = _classify_video_model_limits(t_cfg.get("model"))
        is_seedance_20 = vid_family == "seedance_2_0"
        is_keyframe_only_video = vid_family in ("hailuo_2_3", "kling_v3", "kling_4_5")
        can_auto_upgrade_video = (
            str(getattr(target, "status", None) or "idle").strip().lower() == "idle"
            and str(t_cfg.get("model_source") or "").strip().lower() == "auto"
        )
        can_auto_upgrade_hailuo_h3 = (
            can_auto_upgrade_video and vid_family == "hailuo_2_3" and bool(minimax_enabled)
        )
        can_auto_upgrade_kling_omni = (
            can_auto_upgrade_video
            and vid_family in ("kling_v3", "kling_4_5")
            and bool(kling_enabled)
        )

        # Dedicated strict slot rules for `dashscope:wan2.2-s2v`
        # (1 portrait image + 1 human voice, 0 last_frame, 0 video; auto-switches to Wan 3.0 if idle+auto)
        if vid_family == "wan2_2_s2v":
            existing_s2v_imgs = [e for e, sn in incoming if sn.node_type == "image"]
            existing_s2v_auds = [e for e, sn in incoming if sn.node_type == "audio"]
            can_auto_upgrade_wan30 = can_auto_upgrade_video and bool(dashscope_key_enabled)
            if src_mod == "video":
                if can_auto_upgrade_wan30 and slot_val != "audio_drive":
                    res_sl = (
                        slot_val
                        if slot_val in ("first_frame", "last_frame")
                        else (slot_val or "video_ref")
                    )
                    patch_w3: dict[str, Any] = (
                        {}
                        if res_sl in ("first_frame", "last_frame") and not existing_s2v_auds
                        else {"video_mode": "reference"}
                    )
                    replace_w3 = (
                        [e.id for e in existing_s2v_imgs if _edge_slot(e) in ("first_frame", None)]
                        if (res_sl == "first_frame" and not patch_w3)
                        else []
                    )
                    return AgentConnectionValidationResult(
                        ok=True,
                        resolved_slot=res_sl,
                        replace_edge_ids=replace_w3,
                        upgrade_target_model="dashscope:wan3.0-video",
                        target_params_patch=patch_w3,
                        notice="已自动将目标视频节点切换为 万相 Wan 3.0 以支持视频输入",
                    )
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 仅支持 1 张人像图 + 1 段人声音频，不支持接入视频输入",
                )
            if slot_val == "last_frame":
                if can_auto_upgrade_wan30 and not existing_s2v_auds:
                    return AgentConnectionValidationResult(
                        ok=True,
                        resolved_slot="last_frame",
                        upgrade_target_model="dashscope:wan3.0-video",
                        target_params_patch={"video_mode": "first_last"},
                        notice="已自动将目标视频节点切换为 万相 Wan 3.0 以支持尾帧控制",
                    )
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 不支持尾帧 (last_frame) 槽位，仅支持 1 张人像首帧 / 参考图",
                )
            if src_mod == "image":
                if slot_val in ("audio_drive", "video_ref"):
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=f"图片连线不能绑定为 {slot_val} 槽位",
                    )
                if slot_val == "first_frame" and existing_s2v_imgs:
                    replace_ids = [e.id for e in existing_s2v_imgs]
                    return AgentConnectionValidationResult(
                        ok=True,
                        resolved_slot="first_frame",
                        replace_edge_ids=replace_ids,
                        target_params_patch={"last_frame_url": None},
                        notice="已替换原人像首帧连线",
                    )
                if len(existing_s2v_imgs) >= 1:
                    if can_auto_upgrade_wan30:
                        return AgentConnectionValidationResult(
                            ok=True,
                            resolved_slot="reference",
                            upgrade_target_model="dashscope:wan3.0-video",
                            target_params_patch={"video_mode": "reference"},
                            notice="已自动将目标视频节点切换为 万相 Wan 3.0 以支持多图参考",
                        )
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=f"{vid_model_label} 最多支持接入 1 张人像图",
                    )
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot=slot_val or "first_frame",
                    target_params_patch={"last_frame_url": None},
                )
            if src_mod == "audio":
                if slot_val in ("first_frame", "video_ref"):
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=f"音频连线不能绑定为 {slot_val} 槽位（请使用 slot='audio_drive'）",
                    )
                if len(existing_s2v_auds) >= 1:
                    if can_auto_upgrade_wan30:
                        return AgentConnectionValidationResult(
                            ok=True,
                            resolved_slot="audio_drive",
                            upgrade_target_model="dashscope:wan3.0-video",
                            target_params_patch={"video_mode": "reference"},
                            notice="已自动将目标视频节点切换为 万相 Wan 3.0 以支持多段参考音频",
                        )
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=f"{vid_model_label} 最多支持接入 1 段驱动人声",
                    )
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot="audio_drive",
                )
            return AgentConnectionValidationResult(
                ok=False,
                reason=f"不支持连接 {src_mod} 到 {vid_model_label}",
            )

        raw_vmode = str(
            t_params.get("omni_reference_task_type") or t_params.get("video_mode") or ""
        ).strip().lower()
        ff_edges = [e for e, _ in incoming if _edge_slot(e) == "first_frame"]
        lf_edges = [e for e, _ in incoming if _edge_slot(e) == "last_frame"]
        has_keyframe_edges = bool(ff_edges or lf_edges)
        has_param_frames = bool(
            str(t_params.get("first_frame_url") or "").strip()
            or str(t_params.get("last_frame_url") or "").strip()
        )
        is_first_last = (
            is_keyframe_only_video
            or raw_vmode == "first_last"
            or has_keyframe_edges
            or (not raw_vmode and has_param_frames)
        )
        has_omni_edges = any(
            _edge_slot(e) in ("reference", "audio_drive", "video_ref")
            or sn.node_type == "audio"
            or (sn.node_type == "video" and _edge_slot(e) not in ("first_frame", "last_frame"))
            for e, sn in incoming
        )
        img_ref_cnt = sum(
            1
            for e, sn in incoming
            if sn.node_type == "image" and _edge_slot(e) not in ("first_frame", "last_frame")
        )
        vid_ref_cnt = sum(
            1
            for e, sn in incoming
            if sn.node_type == "video" and _edge_slot(e) not in ("first_frame", "last_frame")
        )
        aud_ref_cnt = sum(1 for _, sn in incoming if sn.node_type == "audio")
        total_ref_cnt = img_ref_cnt + vid_ref_cnt + aud_ref_cnt
        _dur_s2v = _extract_duration_int(t_params.get("duration"))
        _is_draft_s2v = bool(
            _coerce_param_bool(t_params.get("is_draft"))
            or _coerce_param_bool(t_params.get("draft"))
        )
        _fmt_s2v = str(t_params.get("output_format") or "mp4").strip().lower()
        _can_fit_s2v_params = (_dur_s2v <= 20) and not _is_draft_s2v and _fmt_s2v != "mov"

        if src_mod == "image":
            if slot_val in ("audio_drive", "video_ref"):
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"图片连线不能绑定为 {slot_val} 槽位（可选 first_frame / last_frame / reference）",
                )
            if slot_val in ("first_frame", "last_frame"):
                if (
                    slot_val == "first_frame"
                    and can_auto_upgrade_video
                    and ark_enabled is False
                    and bool(dashscope_key_enabled)
                    and vid_family in ("wan3_0", "happywan")
                    and aud_ref_cnt == 1
                    and img_ref_cnt == 0
                    and vid_ref_cnt == 0
                    and not lf_edges
                    and raw_vmode not in ("edit", "extend")
                    and _can_fit_s2v_params
                ):
                    replace_ids = [e.id for e in ff_edges]
                    return AgentConnectionValidationResult(
                        ok=True,
                        resolved_slot="first_frame",
                        replace_edge_ids=replace_ids,
                        upgrade_target_model="dashscope:wan2.2-s2v",
                        target_params_patch={"last_frame_url": None},
                        notice="已自动将目标视频节点切换为 万相 Wan 2.2 数字人口型 以支持 1 图 + 1 音口型直驱",
                    )
                if has_omni_edges or (
                    not is_keyframe_only_video and raw_vmode in ("reference", "edit", "extend")
                ):
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"{vid_model_label} 互斥冲突：目标视频节点已处于全能参考/编辑/延长模式或已接入"
                            f"参考图/音频驱动/参考视频，不能同时绑定 {slot_val} 首尾帧槽位；"
                            "请先用 update_node 将 params.video_mode 切为 'first_last' 并断开冲突的"
                            " reference/audio_drive/video_ref 连线，或改用 slot='reference' 接入。"
                        ),
                    )
                if vid_family == "hailuo_2_3" and slot_val == "last_frame":
                    if can_auto_upgrade_hailuo_h3:
                        replace_ids = [e.id for e in lf_edges]
                        return AgentConnectionValidationResult(
                            ok=True,
                            resolved_slot="last_frame",
                            replace_edge_ids=replace_ids,
                            upgrade_target_model="minimax:MiniMax-H3",
                            notice="已自动将目标视频节点升级为 海螺 MiniMax H3 以支持尾帧控制",
                        )
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"{vid_model_label} 仅支持单张首帧图生视频（slot='first_frame'），"
                            "不支持尾帧（last_frame）；如需首尾帧控制请切换至 海螺 MiniMax H3"
                        ),
                    )
                kf_img_patch = (
                    {"video_mode": "first_last"}
                    if (is_keyframe_only_video and raw_vmode in ("reference", "edit", "extend"))
                    else {}
                )
                existing_slot_edges = ff_edges if slot_val == "first_frame" else lf_edges
                replace_ids = [e.id for e in existing_slot_edges]
                slot_cn = "首帧" if slot_val == "first_frame" else "尾帧"
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot=slot_val,
                    replace_edge_ids=replace_ids,
                    target_params_patch=kf_img_patch,
                    notice=f"已替换原{slot_cn}连线" if replace_ids else None,
                )

            if slot_val == "reference":
                if is_keyframe_only_video:
                    if can_auto_upgrade_hailuo_h3 and not has_keyframe_edges and raw_vmode != "first_last":
                        return AgentConnectionValidationResult(
                            ok=True,
                            resolved_slot="reference",
                            upgrade_target_model="minimax:MiniMax-H3",
                            target_params_patch={"video_mode": "reference"},
                            notice="已自动将目标视频节点升级为 海螺 MiniMax H3 以支持多图全能参考",
                        )
                    if can_auto_upgrade_kling_omni and not has_keyframe_edges and raw_vmode != "first_last":
                        return AgentConnectionValidationResult(
                            ok=True,
                            resolved_slot="reference",
                            upgrade_target_model="kling:kling-v3-omni",
                            target_params_patch={"video_mode": "reference"},
                            notice="已自动将目标视频节点升级为 可灵 Kling 3.0 Omni 以支持多图全能参考",
                        )
                    if vid_family == "hailuo_2_3":
                        return AgentConnectionValidationResult(
                            ok=False,
                            reason=(
                                f"{vid_model_label} 仅支持单张首帧（slot='first_frame'，最多 1 张图），"
                                "不支持多图全能参考；请改用 slot='first_frame'，或切换至 海螺 MiniMax H3"
                            ),
                        )
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"{vid_model_label} 仅支持首帧 / 尾帧（最多 2 张图），不支持多图全能参考；"
                            "请改用 slot='first_frame' 或 'last_frame'"
                            "（多图参考可选用 Kling 3.0 Omni / MiniMax H3 / 万相 Wan 3.0 / Seedance）"
                        ),
                    )
                if raw_vmode == "first_last" or has_keyframe_edges:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"{vid_model_label} 互斥冲突：目标视频节点当前为首尾帧模式（video_mode='first_last'"
                            " 或已绑定 first_frame/last_frame 连线），严禁混用 slot='reference' 参考图；"
                            "请先用 update_node 将 params.video_mode 切为 'reference' 并断开首尾帧连线，"
                            "或改用 first_frame/last_frame 槽位。"
                        ),
                    )
                if img_ref_cnt >= max_img_refs:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=f"{vid_model_label} 最多支持接入 {max_img_refs} 张参考图",
                    )
                if total_ref_cnt >= max_total_refs:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=f"{vid_model_label} 多模态参考素材总数最多支持 {max_total_refs} 路",
                    )
                return AgentConnectionValidationResult(ok=True, resolved_slot="reference")

            # Unslotted `Image -> Video`
            if is_first_last:
                unslotted_img_edges = [
                    e for e, sn in incoming if sn.node_type == "image" and _edge_slot(e) is None
                ]
                has_ff = bool(ff_edges) or bool(str(t_params.get("first_frame_url") or "").strip())
                has_lf = bool(lf_edges) or bool(str(t_params.get("last_frame_url") or "").strip())
                occupied_slots = (1 if has_ff else 0) + (1 if has_lf else 0) + len(unslotted_img_edges)
                if vid_family == "hailuo_2_3" and occupied_slots >= 1:
                    if can_auto_upgrade_hailuo_h3 and occupied_slots < 2 and not has_lf:
                        return AgentConnectionValidationResult(
                            ok=True,
                            resolved_slot="last_frame",
                            upgrade_target_model="minimax:MiniMax-H3",
                            notice="已自动将目标视频节点升级为 海螺 MiniMax H3 以支持首尾帧双图输入",
                        )
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"{vid_model_label} 仅支持单张首帧图生视频（最多 1 张图）；"
                            "如需替换首帧请显式指定 slot='first_frame'，如需首尾帧或多图参考请切换至 海螺 MiniMax H3"
                        ),
                    )
                if occupied_slots >= 2:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            "目标视频节点首尾帧槽位已满（已绑定首帧与尾帧）；"
                            "如需替换请显式指定 slot='first_frame' 或 'last_frame'，"
                            "如需多图参考请先用 update_node 切为 video_mode='reference' 并断开首尾帧连线。"
                        ),
                    )
                if not has_ff and len(unslotted_img_edges) == 0:
                    return AgentConnectionValidationResult(ok=True, resolved_slot="first_frame")
                if not has_lf:
                    return AgentConnectionValidationResult(ok=True, resolved_slot="last_frame")
                return AgentConnectionValidationResult(ok=True, resolved_slot="first_frame")
            if img_ref_cnt >= max_img_refs:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 最多支持接入 {max_img_refs} 张参考图",
                )
            if total_ref_cnt >= max_total_refs:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 多模态参考素材总数最多支持 {max_total_refs} 路",
                )
            return AgentConnectionValidationResult(ok=True, resolved_slot=None)

        if src_mod == "audio":
            if slot_val in ("first_frame", "last_frame", "video_ref"):
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"音频连线不能绑定为 {slot_val} 槽位（请使用 slot='audio_drive'）",
                )
            if max_aud_refs <= 0:
                if (
                    can_auto_upgrade_hailuo_h3
                    and not has_keyframe_edges
                    and raw_vmode != "first_last"
                ):
                    return AgentConnectionValidationResult(
                        ok=True,
                        resolved_slot=slot_val or "audio_drive",
                        upgrade_target_model="minimax:MiniMax-H3",
                        target_params_patch={"video_mode": "reference"},
                        notice="已自动将目标视频节点升级为 海螺 MiniMax H3 以支持参考音频输入",
                    )
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 不支持接入参考音频 / 音频驱动",
                )
            if (
                can_auto_upgrade_video
                and ark_enabled is False
                and bool(dashscope_key_enabled)
                and vid_family in ("wan3_0", "happywan")
                and len(ff_edges) == 1
                and not lf_edges
                and img_ref_cnt == 0
                and vid_ref_cnt == 0
                and aud_ref_cnt == 0
                and raw_vmode not in ("edit", "extend")
                and _can_fit_s2v_params
            ):
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot="audio_drive",
                    upgrade_target_model="dashscope:wan2.2-s2v",
                    target_params_patch={"last_frame_url": None},
                    notice="已自动将目标视频节点切换为 万相 Wan 2.2 数字人口型 以支持 1 图 + 1 音口型直驱",
                )
            if raw_vmode == "first_last" or has_keyframe_edges:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        f"{vid_model_label} 互斥冲突：目标视频节点当前为首尾帧模式（video_mode='first_last'"
                        " 或已绑定 first_frame/last_frame 连线），严禁混用音频驱动（audio_drive）；"
                        "请先用 update_node 将 params.video_mode 切为 'reference' 并断开首尾帧连线，"
                        "再接入音频驱动。"
                    ),
                )
            if is_seedance_20:
                has_visual_ref = (
                    img_ref_cnt > 0
                    or vid_ref_cnt > 0
                    or bool(t_params.get("reference_images") or t_params.get("reference_videos"))
                )
                if not has_visual_ref:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            "Seedance 2.0 不支持纯音频参考（须同时连接至少 1 张参考图片或 1 段参考视频）；"
                            "请先接入参考图/视频后再连接音频，或切换为 Seedance 2.5（支持纯音频参考）。"
                        ),
                    )
            if aud_ref_cnt >= max_aud_refs:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 最多支持接入 {max_aud_refs} 段参考音频",
                )
            if total_ref_cnt >= max_total_refs:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 多模态参考素材总数最多支持 {max_total_refs} 路",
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
                if vid_family == "hailuo_2_3" and slot_val == "last_frame":
                    if (
                        can_auto_upgrade_hailuo_h3
                        and not has_omni_edges
                        and raw_vmode not in ("reference", "edit", "extend")
                    ):
                        return AgentConnectionValidationResult(
                            ok=True,
                            resolved_slot="last_frame",
                            replace_edge_ids=[e.id for e in lf_edges],
                            upgrade_target_model="minimax:MiniMax-H3",
                            target_params_patch={"video_mode": "first_last"},
                            notice="已自动将目标视频节点升级为 海螺 MiniMax-H3 以支持尾帧连线",
                        )
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"{vid_model_label} 仅支持单张首帧输入，不支持尾帧 (last_frame)；"
                            "首尾帧过渡请切换为 MiniMax-H3"
                        ),
                    )
                if has_omni_edges or (
                    not is_keyframe_only_video and raw_vmode in ("reference", "edit", "extend")
                ):
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"{vid_model_label} 互斥冲突：目标视频节点已处于全能参考/编辑/延长模式或已接入"
                            f"参考图/音频驱动/参考视频，不能同时绑定 {slot_val} 首尾帧槽位；"
                            "请先切换为 video_mode='first_last' 并断开冲突参考连线，或改用 slot='video_ref'。"
                        ),
                    )
                kf_vid_patch = (
                    {"video_mode": "first_last"}
                    if (is_keyframe_only_video and raw_vmode in ("reference", "edit", "extend"))
                    else {}
                )
                existing_slot_edges = ff_edges if slot_val == "first_frame" else lf_edges
                replace_ids = [e.id for e in existing_slot_edges]
                slot_cn = "首帧" if slot_val == "first_frame" else "尾帧"
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot=slot_val,
                    replace_edge_ids=replace_ids,
                    target_params_patch=kf_vid_patch,
                    notice=f"已替换原{slot_cn}连线" if replace_ids else None,
                )
            if max_vid_refs <= 0:
                if (
                    can_auto_upgrade_kling_omni
                    and not has_keyframe_edges
                    and raw_vmode != "first_last"
                ):
                    return AgentConnectionValidationResult(
                        ok=True,
                        resolved_slot=slot_val or "video_ref",
                        upgrade_target_model="kling:kling-v3-omni",
                        target_params_patch={"video_mode": "reference"},
                        notice="已自动将目标视频节点升级为 可灵 Kling 3.0 Omni 以支持参考视频输入",
                    )
                if (
                    can_auto_upgrade_hailuo_h3
                    and not has_keyframe_edges
                    and raw_vmode != "first_last"
                ):
                    return AgentConnectionValidationResult(
                        ok=True,
                        resolved_slot=slot_val or "video_ref",
                        upgrade_target_model="minimax:MiniMax-H3",
                        target_params_patch={"video_mode": "reference"},
                        notice="已自动将目标视频节点升级为 海螺 MiniMax H3 以支持参考视频输入",
                    )
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 不支持接入参考视频 (video_ref)",
                )
            if raw_vmode == "first_last" or has_keyframe_edges:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        f"{vid_model_label} 互斥冲突：目标视频节点当前为首尾帧模式（video_mode='first_last'"
                        " 或已绑定首尾帧连线），无法混用参考视频（video_ref）；"
                        "请先用 update_node 切为 video_mode='reference' 并断开首尾帧连线，"
                        "或改用 first_frame/last_frame 槽位。"
                    ),
                )
            if vid_ref_cnt >= max_vid_refs:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 最多支持接入 {max_vid_refs} 段参考视频",
                )
            if total_ref_cnt >= max_total_refs:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{vid_model_label} 多模态参考素材总数最多支持 {max_total_refs} 路",
                )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val or "video_ref",
            )

        return AgentConnectionValidationResult(ok=False, reason=f"不支持连接 {src_mod} 到视频节点")

    # 4. Target = AUDIO
    if dst_mod == "audio":
        t_cfg = dict(target.config or {})
        t_params = dict(t_cfg.get("params") or {})
        norm_aud_m, _ = normalize_node_model_spec("audio", t_cfg.get("model"))
        eff_aud_model = (norm_aud_m or str(t_cfg.get("model") or "")).strip()
        is_voice_clone = is_voice_clone_audio_model(t_cfg.get("model")) or is_voice_clone_audio_model(
            eff_aud_model
        )
        is_audio_1_5 = (not is_voice_clone) and is_seed_audio_1_5_model(eff_aud_model)
        has_explicit_purpose = bool(str(t_params.get("purpose") or "").strip())
        purpose = "voice" if is_voice_clone else _resolve_effective_audio_purpose(target)
        raw_task_a = str(t_params.get("audio_task_type") or "").strip().lower()
        if is_voice_clone:
            intended_audio_task = "generate"
        elif raw_task_a in ("generate", "separate", "dubbing"):
            intended_audio_task = raw_task_a
        elif raw_task_a in ("split", "stem", "stems"):
            intended_audio_task = "separate"
        elif raw_task_a in ("dub", "translate_dub"):
            intended_audio_task = "dubbing"
        elif purpose in ("separate", "split", "stem", "stems"):
            intended_audio_task = "separate"
        elif purpose in ("dubbing", "dub", "translate_dub"):
            intended_audio_task = "dubbing"
        else:
            intended_audio_task = "generate"
        eff_audio_task = intended_audio_task if is_audio_1_5 else "generate"

        if slot_val in ("first_frame", "last_frame", "audio_drive"):
            return AgentConnectionValidationResult(
                ok=False,
                reason=f"音频节点不支持 {slot_val} 槽位（可选 reference / video_ref 或留空）",
            )
        if slot_val == "video_ref" and src_mod != "video":
            return AgentConnectionValidationResult(
                ok=False,
                reason="仅接入视频参考/翻配时支持 video_ref 槽位",
            )

        existing_img_cnt = sum(1 for _, sn in incoming if sn.node_type == "image")
        existing_aud_cnt = sum(1 for _, sn in incoming if sn.node_type == "audio")
        existing_vid_cnt = sum(1 for _, sn in incoming if sn.node_type == "video")

        eff_aud_low = eff_aud_model.lower().replace("_", "-")
        is_minimax_audio = (
            eff_aud_low.startswith("minimax:speech-")
            or eff_aud_low.startswith("minimax:music-")
            or eff_aud_low.startswith(("speech-2.8", "music-3.0"))
        )
        if is_minimax_audio:
            aud_lbl = format_node_model_label(eff_aud_model) or eff_aud_model
            if src_mod == "text":
                return AgentConnectionValidationResult(ok=True, resolved_slot=slot_val)
            if src_mod == "image":
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{aud_lbl} 不支持接入参考图片",
                )
            if src_mod == "video":
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"{aud_lbl} 不支持接入参考视频",
                )
            return AgentConnectionValidationResult(
                ok=False,
                reason=f"{aud_lbl} 不支持接入参考音频（声音复刻请切换为 CosyVoice v3 / Qwen3-TTS / 火山 ICL 2.0）",
            )

        if is_voice_clone:
            if src_mod == "text":
                return AgentConnectionValidationResult(ok=True, resolved_slot=slot_val)
            if src_mod == "video":
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="专业声音复刻仅接收纯音频节点，请先用 extract_audio 从视频提取纯 WAV 音频",
                )
            if src_mod == "image":
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="当前声音复刻模型不支持接入参考图片；请连接 3~20 秒清晰人声参考音频节点",
                )
            if src_mod == "audio":
                if existing_aud_cnt >= MAX_AUDIO_REFS_FOR_VOICE_CLONE:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason="专业声音复刻最多支持接入 1 段参考音频（3~20 秒清晰人声 WAV）",
                    )
                needs_vc_patch = (
                    str(t_params.get("purpose") or "").strip().lower() != "voice"
                    or raw_task_a != "generate"
                )
                vc_patch = (
                    {"purpose": "voice", "audio_task_type": "generate"}
                    if needs_vc_patch
                    else {}
                )
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot=slot_val or "reference",
                    target_params_patch=vc_patch,
                )
            return AgentConnectionValidationResult(
                ok=False,
                reason=f"专业声音复刻不支持连接 {src_mod} 到音频节点",
            )

        if src_mod == "video":
            s_cfg = dict(source.config or {})
            s_params = dict(s_cfg.get("params") or {})
            s_out = dict(source.output or {})
            s_res = str(s_out.get("resolution") or s_params.get("resolution") or "").strip().lower()
            if s_res in ("4k", "2160p"):
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="Seed Audio 1.5 参考/翻配视频最高仅支持 1080p，不支持 4K 视频输入，请先降低源视频分辨率",
                )
            raw_sw = s_out.get("width")
            raw_sh = s_out.get("height")
            try:
                sw_i = int(float(raw_sw)) if raw_sw is not None else 0
                sh_i = int(float(raw_sh)) if raw_sh is not None else 0
            except (TypeError, ValueError):
                sw_i, sh_i = 0, 0
            if sw_i > 0 and sh_i > 0 and (sw_i * sh_i) > 2_086_876:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        f"Seed Audio 1.5 参考/翻配视频像素上限为 1080p（≤2,086,876 像素），"
                        f"当前源视频为 {sw_i}x{sh_i}，不支持接入"
                    ),
                )
            raw_sdur = s_out.get("duration")
            if raw_sdur in (None, "", 0, 0.0) or isinstance(raw_sdur, bool):
                cand_p_dur = s_params.get("duration")
                if cand_p_dur is not None and not isinstance(cand_p_dur, bool):
                    raw_sdur = cand_p_dur
            if raw_sdur is not None and not isinstance(raw_sdur, bool):
                try:
                    sdur_f = float(raw_sdur)
                except (TypeError, ValueError):
                    sdur_f = 0.0
                if sdur_f > 3600.0:
                    sdur_f /= 1000.0
                if sdur_f > 0.0:
                    if sdur_f < 3.95:
                        return AgentConnectionValidationResult(
                            ok=False,
                            reason=(
                                f"Seed Audio 1.5 参考/翻配视频时长须为 4~360 秒"
                                f"（当前源视频仅 {sdur_f:.1f}s，不足 4 秒）"
                            ),
                        )
                    if sdur_f > 360.05:
                        return AgentConnectionValidationResult(
                            ok=False,
                            reason=(
                                f"Seed Audio 1.5 参考/翻配视频时长须为 4~360 秒"
                                f"（当前源视频 {sdur_f:.1f}s，超过 360 秒上限）"
                            ),
                        )

            if not is_audio_1_5:
                if intended_audio_task == "separate":
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason="Seed Audio 1.5 音频分轨模式仅支持接入 1 段音频，不支持接入视频",
                    )
                if existing_img_cnt > 0:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason="Seed Audio 1.5 已接入参考图片，不能同时混用参考视频",
                    )
                if intended_audio_task == "dubbing" and existing_aud_cnt > 0:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason="Seed Audio 1.5 视频翻配模式仅支持接入 1 段源视频，不支持同时接入参考音频",
                    )
                if existing_vid_cnt >= 1:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason="Seed Audio 1.5 最多支持接入 1 段参考/翻配视频",
                    )
                patch_params: dict[str, Any] = {}
                if intended_audio_task == "dubbing":
                    patch_params["audio_task_type"] = "dubbing"
                else:
                    patch_params["purpose"] = "voice"
                    patch_params["audio_task_type"] = "generate"
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot=slot_val or "video_ref",
                    upgrade_target_model=SEED_AUDIO_1_5_UPGRADE_MODEL,
                    target_params_patch=patch_params,
                    notice="已自动将目标音频节点升级为 Seed Audio 1.5 以支持参考视频配音或视频翻配",
                )
            if eff_audio_task == "separate":
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="Seed Audio 1.5 音频分轨模式仅支持接入 1 段音频，不支持接入视频",
                )
            if existing_img_cnt > 0:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="Seed Audio 1.5 已接入参考图片，不能同时混用参考视频",
                )
            if eff_audio_task == "dubbing" and existing_aud_cnt > 0:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="Seed Audio 1.5 视频翻配模式仅支持接入 1 段源视频，不支持同时接入参考音频",
                )
            if existing_vid_cnt >= 1:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="Seed Audio 1.5 最多支持接入 1 段参考/翻配视频",
                )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val or "video_ref",
            )

        if src_mod == "text":
            return AgentConnectionValidationResult(ok=True, resolved_slot=slot_val)

        if src_mod == "image":
            if eff_audio_task in ("separate", "dubbing"):
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"Seed Audio 1.5 {eff_audio_task} 模式不支持接入参考图片",
                )
            if existing_aud_cnt > 0 or existing_vid_cnt > 0:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="音频节点已接入参考音频或视频，不能同时混用参考图片",
                )
            if not is_audio_1_5 and purpose == "voice":
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        "Seed Audio 1.0 语音配音模式（purpose='voice'）不支持接入图片；"
                        "如需看图配乐请将 params.purpose 切为 'music'，或切换至 Seed Audio 1.5 看图配音"
                    ),
                )
            if existing_img_cnt >= 1:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="音频节点最多支持接入 1 张参考图",
                )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val or "reference",
            )

        if src_mod == "audio":
            if eff_audio_task == "dubbing":
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="Seed Audio 1.5 视频翻配模式仅支持接入 1 段源视频，不支持接入参考音频",
                )
            if existing_img_cnt > 0:
                return AgentConnectionValidationResult(
                    ok=False,
                    reason="音频节点已接入参考图片，不能同时混用参考音频",
                )
            auto_voice_patch: dict[str, Any] = {}
            if not has_explicit_purpose and eff_audio_task not in ("separate", "dubbing"):
                purpose = "voice"
                auto_voice_patch["purpose"] = "voice"
            if not is_audio_1_5 and purpose in ("music", "sfx"):
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=(
                        "Seed Audio 1.0 音乐/音效模式不支持参考音频克隆；"
                        "如需音色克隆，请先用 update_node 将 params.purpose 切为 'voice'"
                    ),
                )
            if is_audio_1_5 and eff_audio_task == "separate":
                if existing_aud_cnt >= 1:
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason="Seed Audio 1.5 音频分轨仅支持接入 1 段待分轨音频",
                    )
                return AgentConnectionValidationResult(
                    ok=True,
                    resolved_slot=slot_val or "reference",
                )
            max_aud_refs = (
                MAX_AUDIO_REFS_FOR_SEED_AUDIO_1_5
                if is_audio_1_5
                else MAX_AUDIO_REFS_FOR_AUDIO_CLONE
            )
            raw_vid_voice = str(
                t_params.get("voice_id")
                or t_params.get("voice_type")
                or t_params.get("speaker")
                or t_params.get("voice")
                or ""
            ).strip()
            has_explicit_voice_id = bool(
                raw_vid_voice
                and raw_vid_voice.lower() != "auto"
                and purpose not in ("music", "sfx", "separate")
                and eff_audio_task != "separate"
            )
            effective_aud_cnt = existing_aud_cnt + (1 if has_explicit_voice_id else 0)
            if effective_aud_cnt >= max_aud_refs:
                if has_explicit_voice_id:
                    model_lbl = "Seed Audio 1.5" if is_audio_1_5 else "Seed Audio 1.0"
                    return AgentConnectionValidationResult(
                        ok=False,
                        reason=(
                            f"{model_lbl} 参考音频与预置音色（voice_id）合计最多 {max_aud_refs} 段"
                            f"（当前已有 {existing_aud_cnt} 段参考音频 + 1 个音色，已达上限）"
                        ),
                    )
                return AgentConnectionValidationResult(
                    ok=False,
                    reason=f"音色克隆/参考音频最多支持接入 {max_aud_refs} 段参考音频",
                )
            return AgentConnectionValidationResult(
                ok=True,
                resolved_slot=slot_val or "reference",
                target_params_patch=auto_voice_patch,
            )

        return AgentConnectionValidationResult(ok=False, reason=f"不支持连接 {src_mod} 到音频节点")

    return AgentConnectionValidationResult(ok=False, reason="不支持连接此类型节点")
