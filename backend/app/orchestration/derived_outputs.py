"""Stage derived output nodes in the generation transaction. The caller commits and publishes."""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.orm.exc import StaleDataError

from app.agents.aliases import is_group_node
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode
from app.orchestration.audio_subtitles import _build_subtitle_markdown, _persist_audio_subtitle
from app.orchestration.generation_rules import _MAX_NODE_VERSIONS, _coerce_bool, _safe_num
from app.orchestration.media_processing import _ratio_to_aspect_float
from app.providers.volcengine.audio import (
    SEED_AUDIO_1_5_MODEL_ID,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DerivedChanges:
    spawned_sub_node: CanvasNode | None = None
    spawned_sub_edge: CanvasEdge | None = None
    updated_group_for_sub: CanvasNode | None = None
    pushed_nodes_for_sub: list[CanvasNode] = field(default_factory=list)
    updated_subtitle_group_before: dict[str, Any] | None = None
    spawned_layer_nodes: list[CanvasNode] = field(default_factory=list)
    spawned_layer_edges: list[CanvasEdge] = field(default_factory=list)
    updated_group_for_layers: CanvasNode | None = None
    pushed_nodes_for_layers: list[CanvasNode] = field(default_factory=list)
    updated_layer_group_before: dict[str, Any] | None = None
    spawned_audio_derived_nodes: list[CanvasNode] = field(default_factory=list)
    spawned_audio_derived_edges: list[CanvasEdge] = field(default_factory=list)
    updated_dubbed_video_node: CanvasNode | None = None
    updated_group_for_audio_derived: CanvasNode | None = None
    pushed_nodes_for_audio_derived: list[CanvasNode] = field(default_factory=list)
    updated_audio_derived_group_before: dict[str, Any] | None = None


async def stage_subtitle(
    *,
    db: AsyncSession,
    node: CanvasNode,
    changes: DerivedChanges,
    merged_output: dict[str, Any],
    prompt: str,
    result_entry: dict[str, Any],
    raw_audio_subtitle_srt: str | None,
    raw_audio_subtitle: Any,
    raw_audio_duration: Any,
    is_ark_audio_15: bool,
) -> CanvasNode:
    sub_source_text = str(result_entry.get("transcript") or "").strip() or prompt
    sub_text = (
        raw_audio_subtitle_srt
        if raw_audio_subtitle_srt
        else _build_subtitle_markdown(
            sub_source_text,
            raw_subtitle=raw_audio_subtitle,
            total_duration=raw_audio_duration,
            strip_stage_directions=is_ark_audio_15,
        )
    )
    (
        node,
        changes.spawned_sub_node,
        changes.spawned_sub_edge,
        changes.updated_group_for_sub,
        changes.pushed_nodes_for_sub,
        changes.updated_subtitle_group_before,
    ) = await _persist_audio_subtitle(db, node, merged_output, prompt, sub_text)
    return node


async def stage_layers(
    *,
    db: AsyncSession,
    node: CanvasNode,
    changes: DerivedChanges,
    merged_output: dict[str, Any],
    canvas_id: str,
    node_id: str,
    execution_mode: str,
    prompt: str,
    params: dict[str, Any],
    ratio: str,
    transparent_bg: bool,
    generated_provider_name: str | None,
    extra_layer_entries: list[dict[str, Any]],
) -> CanvasNode:
    from app.agents.canvas_ops import (
        _find_containing_group,
        _recompute_group_bounds,
    )

    all_cvs_nodes_for_layers = list(
        (
            await db.scalars(
                select(CanvasNode)
                .options(
                    load_only(
                        CanvasNode.id,
                        CanvasNode.node_type,
                        CanvasNode.position_x,
                        CanvasNode.position_y,
                        CanvasNode.width,
                        CanvasNode.height,
                        CanvasNode.config,
                    )
                )
                .where(CanvasNode.canvas_id == canvas_id)
            )
        ).all()
    )
    layer_now_iso = datetime.now(UTC).isoformat()
    base_img_title = (node.title or "图片").strip()[:150] or "图片"
    is_layer_mode = _coerce_bool(params.get("layer_decomposition"), False)

    base_card_w = float(node.width or 280.0)
    first_px_w = _safe_num(extra_layer_entries[0].get("width"), 0.0)
    first_px_h = _safe_num(extra_layer_entries[0].get("height"), 0.0)
    aspect_f = (first_px_w / first_px_h) if (first_px_w > 0 and first_px_h > 0) else _ratio_to_aspect_float(ratio)
    derived_card_h = (
        float(node.height or 260.0)
        if is_layer_mode
        else round(max(180.0, min(500.0, (base_card_w / max(0.3, aspect_f)) + 44.0)), 1)
    )

    non_group_obstacles = [cn for cn in all_cvs_nodes_for_layers if cn.id != node_id and not is_group_node(cn)]
    strip_y = float(node.position_y)
    layer_base_x = float(node.position_x) + 340.0
    if is_layer_mode and non_group_obstacles:
        for _shift_try in range(20):
            has_collision = False
            for l_i in range(len(extra_layer_entries)):
                cx0 = layer_base_x
                cy0 = strip_y + (l_i * 250.0)
                for obs in non_group_obstacles:
                    ox0 = float(obs.position_x)
                    oy0 = float(obs.position_y)
                    ow0 = float(obs.width or 280.0)
                    oh0 = float(obs.height or 260.0)
                    if (
                        cx0 < ox0 + ow0 + 24.0
                        and cx0 + base_card_w + 24.0 > ox0
                        and cy0 < oy0 + oh0 + 24.0
                        and cy0 + derived_card_h + 24.0 > oy0
                    ):
                        has_collision = True
                        break
                if has_collision:
                    break
            if not has_collision:
                break
            layer_base_x += base_card_w + 48.0
    elif not is_layer_mode and non_group_obstacles:
        for _shift_try in range(20):
            has_collision = False
            for s_i in range(1, len(extra_layer_entries) + 1):
                cx0 = float(node.position_x) + s_i * (base_card_w + 48.0)
                cy0 = strip_y
                for obs in non_group_obstacles:
                    ox0 = float(obs.position_x)
                    oy0 = float(obs.position_y)
                    ow0 = float(obs.width or 280.0)
                    oh0 = float(obs.height or 260.0)
                    if (
                        cx0 < ox0 + ow0 + 24.0
                        and cx0 + base_card_w + 24.0 > ox0
                        and cy0 < oy0 + oh0 + 24.0
                        and cy0 + derived_card_h + 24.0 > oy0
                    ):
                        has_collision = True
                        break
                if has_collision:
                    break
            if not has_collision:
                break
            strip_y += derived_card_h + 48.0

    for idx, l_entry in enumerate(extra_layer_entries, start=1):
        layer_id = generate_id("nod")
        if is_layer_mode:
            l_name_clean = str(l_entry.get("layer_name") or "").strip()
            if l_name_clean:
                layer_title = f"{base_img_title} · {l_name_clean}"[:200]
                layer_prompt = f"{prompt} ({l_name_clean})".strip() if prompt else l_name_clean
                child_summary = f"图层 #{idx} · {l_name_clean}"[:100]
            else:
                layer_title = f"{base_img_title} · 图层 #{idx}"[:200]
                layer_prompt = f"{prompt} (图层 #{idx})"
                child_summary = f"图层 #{idx}: {prompt[:64]}"
            child_params: dict[str, Any] = {"ratio": ratio, "transparent_bg": True}
            pos_x = round(layer_base_x, 1)
            pos_y = round(strip_y + ((idx - 1) * 250.0), 1)
            card_w = float(node.width or 280.0)
            card_h = float(node.height or 260.0)
        else:
            layer_title = f"{base_img_title} · 分镜 #{idx}"[:200]
            layer_prompt = f"{prompt} (分镜 #{idx})"
            child_params = {"ratio": ratio}
            if transparent_bg:
                child_params["transparent_bg"] = True
            child_summary = f"分镜 #{idx}: {prompt[:64]}"
            card_w = base_card_w
            px_w = _safe_num(l_entry.get("width"), 0.0)
            px_h = _safe_num(l_entry.get("height"), 0.0)
            item_ar = (px_w / px_h) if (px_w > 0 and px_h > 0) else aspect_f
            card_h = round(max(180.0, min(500.0, (card_w / max(0.3, item_ar)) + 44.0)), 1)
            pos_x = round(float(node.position_x) + idx * (card_w + 48.0), 1)
            pos_y = round(strip_y, 1)

        layer_ver_item = {
            "version": 1,
            "prompt": layer_prompt,
            "created_at": layer_now_iso,
            **l_entry,
        }
        raw_l_mid = str(l_entry.get("model_id") or "")
        canonical_layer_model = (
            f"{generated_provider_name}:{raw_l_mid}"
            if (generated_provider_name and raw_l_mid and ":" not in raw_l_mid)
            else (l_entry.get("model_id") or None)
        )
        layer_nd = CanvasNode(
            id=layer_id,
            canvas_id=canvas_id,
            node_type="image",
            title=layer_title,
            status="done",
            execution_mode=execution_mode,
            position_x=pos_x,
            position_y=pos_y,
            width=card_w,
            height=card_h,
            config={
                "prompt": layer_prompt[:500],
                "model": canonical_layer_model,
                "params": child_params,
            },
            output={
                **l_entry,
                "prompt": layer_prompt[:500],
                "active_version": 1,
                "versions": [layer_ver_item],
                "error": None,
            },
            summary=child_summary,
            version=1,
        )
        layer_ed = CanvasEdge(
            id=generate_id("edg"),
            canvas_id=canvas_id,
            source_node_id=node_id,
            target_node_id=layer_id,
            edge_meta={"relation": "derived"},
        )
        db.add(layer_nd)
        db.add(layer_ed)
        changes.spawned_layer_nodes.append(layer_nd)
        changes.spawned_layer_edges.append(layer_ed)

    await db.flush()
    merged_output["spawned_layer_node_ids"] = [ln.id for ln in changes.spawned_layer_nodes]
    merged_output["spawned_layer_edge_ids"] = [le.id for le in changes.spawned_layer_edges]
    node.output = merged_output
    flag_modified(node, "output")

    parent_grp_layers = _find_containing_group(node_id, all_cvs_nodes_for_layers)
    if parent_grp_layers is not None:
        parent_grp_layers = await db.scalar(
            select(CanvasNode).where(CanvasNode.id == parent_grp_layers.id).execution_options(populate_existing=True)
        )
    if parent_grp_layers is not None:
        before_layer_grp = {
            "id": parent_grp_layers.id,
            "title": parent_grp_layers.title,
            "status": parent_grp_layers.status,
            "position_x": float(parent_grp_layers.position_x),
            "position_y": float(parent_grp_layers.position_y),
            "width": (float(parent_grp_layers.width) if parent_grp_layers.width is not None else None),
            "height": (float(parent_grp_layers.height) if parent_grp_layers.height is not None else None),
            "config": copy.deepcopy(dict(parent_grp_layers.config or {})),
            "output": copy.deepcopy(dict(parent_grp_layers.output or {})),
            "summary": parent_grp_layers.summary or "",
            "version": int(parent_grp_layers.version or 1),
        }
        gcfg = dict(parent_grp_layers.config or {})
        mids = list(gcfg.get("member_node_ids") or [])
        added_any = False
        for ln in changes.spawned_layer_nodes:
            if ln.id not in mids:
                mids.append(ln.id)
                added_any = True
        if added_any:
            await db.flush()
            spawned_layer_node_ids = [ln.id for ln in changes.spawned_layer_nodes]
            spawned_layer_edge_ids = [le.id for le in changes.spawned_layer_edges]
            rehydrate_layer_ids = list(dict.fromkeys([node_id, *spawned_layer_node_ids]))
            cand_pushed_layers: list[CanvasNode] = []
            layer_grp_ok = False
            try:
                async with db.begin_nested():
                    gcfg["member_node_ids"] = mids
                    parent_grp_layers.config = gcfg
                    flag_modified(parent_grp_layers, "config")
                    by_id_map = {cn.id: cn for cn in [*all_cvs_nodes_for_layers, *changes.spawned_layer_nodes]}
                    cand_pushed_layers = _recompute_group_bounds(parent_grp_layers, by_id_map)
                    await db.flush()
                    layer_grp_ok = True
            except StaleDataError as grp_stale_exc:
                logger.warning(
                    "Layer group bounds push hit StaleDataError on canvas %s; preserving primary node output: %s",
                    canvas_id,
                    grp_stale_exc,
                )
                changes.pushed_nodes_for_layers = []
                changes.updated_group_for_layers = None
                changes.updated_layer_group_before = None
                rehydrated_layers = {
                    cn.id: cn
                    for cn in (
                        await db.scalars(
                            select(CanvasNode)
                            .where(CanvasNode.id.in_(rehydrate_layer_ids))
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                }
                if node_id in rehydrated_layers:
                    node = rehydrated_layers[node_id]
                if spawned_layer_node_ids:
                    changes.spawned_layer_nodes = [
                        rehydrated_layers[nid] for nid in spawned_layer_node_ids if nid in rehydrated_layers
                    ]
                if spawned_layer_edge_ids:
                    rehydrated_ledges = {
                        ce.id: ce
                        for ce in (
                            await db.scalars(
                                select(CanvasEdge)
                                .where(CanvasEdge.id.in_(spawned_layer_edge_ids))
                                .execution_options(populate_existing=True)
                            )
                        ).all()
                    }
                    changes.spawned_layer_edges = [
                        rehydrated_ledges[eid] for eid in spawned_layer_edge_ids if eid in rehydrated_ledges
                    ]
            if layer_grp_ok:
                changes.pushed_nodes_for_layers = cand_pushed_layers
                changes.updated_group_for_layers = parent_grp_layers
                changes.updated_layer_group_before = before_layer_grp
                merged_output["updated_layer_group_id"] = changes.updated_group_for_layers.id
                node.output = merged_output
                flag_modified(node, "output")
    return node


async def stage_audio_outputs(
    *,
    db: AsyncSession,
    node: CanvasNode,
    changes: DerivedChanges,
    merged_output: dict[str, Any],
    canvas_id: str,
    node_id: str,
    execution_mode: str,
    prompt: str,
    prev_output: dict[str, Any],
    fresh_output: dict[str, Any],
    generated_provider_name: str | None,
    extra_audio_stem_entries: list[dict[str, Any]],
    dubbed_video_entry: dict[str, Any] | None,
    dubbed_video_title_suffix: str,
) -> CanvasNode:
    from app.agents.canvas_ops import (
        _compute_semantic_position,
        _find_containing_group,
        _recompute_group_bounds,
    )

    stem_type_labels = {
        "speaker": "人声轨",
        "sfx": "音效轨",
        "bgm": "背景音乐轨",
        "composite": "复合轨",
    }
    stem_purpose_map_spawn = {
        "speaker": "voice",
        "bgm": "music",
        "sfx": "sfx",
    }
    all_cvs_aud = list(
        (
            await db.scalars(
                select(CanvasNode)
                .options(
                    load_only(
                        CanvasNode.id,
                        CanvasNode.node_type,
                        CanvasNode.position_x,
                        CanvasNode.position_y,
                        CanvasNode.width,
                        CanvasNode.height,
                        CanvasNode.config,
                    )
                )
                .where(CanvasNode.canvas_id == canvas_id)
            )
        ).all()
    )
    now_aud_iso = datetime.now(UTC).isoformat()
    base_aud_title = (node.title or "音频").strip()[:140] or "音频"

    for stem_idx, s_entry in enumerate(extra_audio_stem_entries, start=2):
        s_type = str(s_entry.get("track_type") or "").strip().lower()
        s_desc = str(s_entry.get("track_description") or "").strip()
        s_lbl = s_desc or stem_type_labels.get(s_type, f"分轨 #{stem_idx}")
        s_title = f"{base_aud_title} · {s_lbl}"[:200]
        raw_stem_model = str(s_entry.get("model_id") or SEED_AUDIO_1_5_MODEL_ID).strip()
        stem_model_spec = raw_stem_model if ":" in raw_stem_model else f"volcengine:{raw_stem_model}"
        stem_purpose = stem_purpose_map_spawn.get(s_type, "voice")
        sx, sy = _compute_semantic_position(
            placement="below" if stem_idx > 2 else "right_of",
            anchor_node=changes.spawned_audio_derived_nodes[-1] if changes.spawned_audio_derived_nodes else node,
            nodes=[*all_cvs_aud, *changes.spawned_audio_derived_nodes],
            selected_ids=[],
            point_anchor=None,
            viewport_rect=None,
            node_w=336.0,
            node_h=196.0,
        )
        stem_nd = CanvasNode(
            id=generate_id("nod"),
            canvas_id=canvas_id,
            node_type="audio",
            title=s_title,
            status="done",
            execution_mode=execution_mode,
            position_x=sx,
            position_y=sy,
            width=336.0,
            height=196.0,
            config={
                "prompt": "",
                "model": stem_model_spec,
                "params": {
                    "purpose": stem_purpose,
                    "audio_task_type": "generate",
                    "is_uploaded": False,
                },
            },
            output={
                **s_entry,
                "prompt": "",
                "active_version": 1,
                "versions": [
                    {
                        "version": 1,
                        "prompt": f"分轨: {s_lbl}",
                        "created_at": now_aud_iso,
                        **s_entry,
                    }
                ],
                "error": None,
            },
            summary=f"分轨 · {s_lbl}"[:100],
            version=1,
        )
        stem_ed = CanvasEdge(
            id=generate_id("edg"),
            canvas_id=canvas_id,
            source_node_id=node_id,
            target_node_id=stem_nd.id,
        )
        db.add(stem_nd)
        db.add(stem_ed)
        changes.spawned_audio_derived_nodes.append(stem_nd)
        changes.spawned_audio_derived_edges.append(stem_ed)

    if dubbed_video_entry is not None:
        dubbed_video_entry["source"] = "generated"
        if generated_provider_name:
            dubbed_video_entry["generation_provider"] = generated_provider_name
        v_title = f"{base_aud_title} · {dubbed_video_title_suffix or '配音视频'}"[:200]

        # Look up existing derived dubbed video node in place (`prev_output.derived_dubbed_video_node_id`,
        # falling back ONLY when empty to an unlocked outgoing `video` edge with explicit derived provenance)
        # so re-running stacks versions cleanly without clobbering unrelated downstream videos or locked nodes!
        existing_dub_vid: CanvasNode | None = None
        cand_dub_id = str(
            prev_output.get("derived_dubbed_video_node_id") or fresh_output.get("derived_dubbed_video_node_id") or ""
        ).strip()
        if cand_dub_id:
            cand_nd = await db.scalar(
                select(CanvasNode)
                .where(
                    CanvasNode.id == cand_dub_id,
                    CanvasNode.canvas_id == canvas_id,
                )
                .execution_options(populate_existing=True)
            )
            if cand_nd is not None and cand_nd.node_type == "video" and not bool((cand_nd.config or {}).get("locked")):
                existing_dub_vid = cand_nd
        elif existing_dub_vid is None:
            out_vid_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(
                            CanvasEdge.canvas_id == canvas_id,
                            CanvasEdge.source_node_id == node_id,
                        )
                    )
                ).all()
            )
            out_tgt_ids = [oe.target_node_id for oe in out_vid_edges if oe.target_node_id]
            if out_tgt_ids:
                out_tgts = list(
                    (
                        await db.scalars(
                            select(CanvasNode)
                            .where(
                                CanvasNode.canvas_id == canvas_id,
                                CanvasNode.id.in_(out_tgt_ids),
                                CanvasNode.node_type == "video",
                            )
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                for cand_nd in out_tgts:
                    if (
                        not bool((cand_nd.config or {}).get("locked"))
                        and str((cand_nd.output or {}).get("derived_from_audio_node_id") or "").strip() == node_id
                    ):
                        existing_dub_vid = cand_nd
                        break

        if existing_dub_vid is not None:
            before_dub_status = str(existing_dub_vid.status or "done")
            old_dub_out = dict(existing_dub_vid.output or {})
            old_dub_vers = [dict(v) for v in list(old_dub_out.get("versions") or []) if isinstance(v, dict)]
            has_prior_dub = bool(old_dub_vers or old_dub_out.get("url"))
            before_dub_ver = int(existing_dub_vid.version or 1) if has_prior_dub else 0
            before_dub_vlen = len(old_dub_vers)
            next_dub_ver = (
                max(
                    before_dub_ver,
                    *(int(v.get("version") or 0) for v in old_dub_vers),
                    0,
                )
                + 1
            )
            dub_ver_item = {
                "version": next_dub_ver,
                "prompt": v_title,
                "created_at": now_aud_iso,
                **dubbed_video_entry,
            }
            new_dub_vers = [*old_dub_vers, dub_ver_item][-_MAX_NODE_VERSIONS:]
            existing_dub_vid.status = "done"
            existing_dub_vid.version = next_dub_ver
            existing_dub_vid.summary = f"{v_title[:84]} v{next_dub_ver}"[:100]
            existing_dub_vid.output = {
                **dubbed_video_entry,
                "derived_from_audio_node_id": node_id,
                "prompt": (prompt or v_title)[:500],
                "active_version": next_dub_ver,
                "versions": new_dub_vers,
                "error": None,
            }
            flag_modified(existing_dub_vid, "output")
            changes.updated_dubbed_video_node = existing_dub_vid
            merged_output["derived_dubbed_video_node_id"] = existing_dub_vid.id
            merged_output["updated_dubbed_video_node_id"] = existing_dub_vid.id
            merged_output["updated_dubbed_video_before_version"] = before_dub_ver
            merged_output["updated_dubbed_video_before_status"] = before_dub_status
            merged_output["updated_dubbed_video_before_versions_len"] = before_dub_vlen
        else:
            vx, vy = _compute_semantic_position(
                placement="right_of",
                anchor_node=node,
                nodes=[*all_cvs_aud, *changes.spawned_audio_derived_nodes],
                selected_ids=[],
                point_anchor=None,
                viewport_rect=None,
                node_w=336.0,
                node_h=189.0,
            )
            dub_vid_nd = CanvasNode(
                id=generate_id("nod"),
                canvas_id=canvas_id,
                node_type="video",
                title=v_title,
                status="done",
                execution_mode=execution_mode,
                position_x=vx,
                position_y=vy,
                width=336.0,
                height=189.0,
                config={
                    "prompt": (prompt or v_title)[:500],
                    "params": {},
                },
                output={
                    **dubbed_video_entry,
                    "derived_from_audio_node_id": node_id,
                    "prompt": (prompt or v_title)[:500],
                    "active_version": 1,
                    "versions": [
                        {
                            "version": 1,
                            "prompt": v_title,
                            "created_at": now_aud_iso,
                            **dubbed_video_entry,
                        }
                    ],
                    "error": None,
                },
                summary=v_title[:100],
                version=1,
            )
            dub_vid_ed = CanvasEdge(
                id=generate_id("edg"),
                canvas_id=canvas_id,
                source_node_id=node_id,
                target_node_id=dub_vid_nd.id,
            )
            db.add(dub_vid_nd)
            db.add(dub_vid_ed)
            changes.spawned_audio_derived_nodes.append(dub_vid_nd)
            changes.spawned_audio_derived_edges.append(dub_vid_ed)
            merged_output["derived_dubbed_video_node_id"] = dub_vid_nd.id

    await db.flush()
    merged_output["spawned_audio_derived_node_ids"] = [n.id for n in changes.spawned_audio_derived_nodes]
    merged_output["spawned_audio_derived_edge_ids"] = [e.id for e in changes.spawned_audio_derived_edges]
    if dubbed_video_entry is not None:
        merged_output["dubbed_video_url"] = dubbed_video_entry.get("url")
    node.output = merged_output
    flag_modified(node, "output")

    parent_grp_aud = _find_containing_group(node_id, all_cvs_aud)
    if parent_grp_aud is not None:
        parent_grp_aud = await db.scalar(
            select(CanvasNode).where(CanvasNode.id == parent_grp_aud.id).execution_options(populate_existing=True)
        )
    if parent_grp_aud is not None:
        before_aud_grp = {
            "id": parent_grp_aud.id,
            "title": parent_grp_aud.title,
            "status": parent_grp_aud.status,
            "position_x": float(parent_grp_aud.position_x),
            "position_y": float(parent_grp_aud.position_y),
            "width": (float(parent_grp_aud.width) if parent_grp_aud.width is not None else None),
            "height": (float(parent_grp_aud.height) if parent_grp_aud.height is not None else None),
            "config": copy.deepcopy(dict(parent_grp_aud.config or {})),
            "output": copy.deepcopy(dict(parent_grp_aud.output or {})),
            "summary": parent_grp_aud.summary or "",
            "version": int(parent_grp_aud.version or 1),
        }
        gcfg = dict(parent_grp_aud.config or {})
        mids = list(gcfg.get("member_node_ids") or [])
        added_any_aud = False
        for adn in changes.spawned_audio_derived_nodes:
            if adn.id not in mids:
                mids.append(adn.id)
                added_any_aud = True
        if added_any_aud:
            await db.flush()
            spawned_aud_node_ids = [adn.id for adn in changes.spawned_audio_derived_nodes]
            spawned_aud_edge_ids = [ade.id for ade in changes.spawned_audio_derived_edges]
            existing_sub_node_id = changes.spawned_sub_node.id if changes.spawned_sub_node is not None else None
            existing_sub_edge_id = changes.spawned_sub_edge.id if changes.spawned_sub_edge is not None else None
            existing_sub_grp_id = (
                changes.updated_group_for_sub.id if changes.updated_group_for_sub is not None else None
            )
            existing_pushed_sub_ids = [pn.id for pn in changes.pushed_nodes_for_sub]
            updated_dub_vid_id = (
                changes.updated_dubbed_video_node.id if changes.updated_dubbed_video_node is not None else None
            )
            rehydrate_aud_ids = list(
                dict.fromkeys(
                    [
                        node_id,
                        *spawned_aud_node_ids,
                        *([updated_dub_vid_id] if updated_dub_vid_id else []),
                        *([existing_sub_node_id] if existing_sub_node_id else []),
                        *([existing_sub_grp_id] if existing_sub_grp_id else []),
                        *existing_pushed_sub_ids,
                    ]
                )
            )
            rehydrate_aud_edge_ids = list(
                dict.fromkeys(
                    [
                        *spawned_aud_edge_ids,
                        *([existing_sub_edge_id] if existing_sub_edge_id else []),
                    ]
                )
            )
            cand_pushed_aud: list[CanvasNode] = []
            aud_grp_ok = False
            try:
                async with db.begin_nested():
                    gcfg["member_node_ids"] = mids
                    parent_grp_aud.config = gcfg
                    flag_modified(parent_grp_aud, "config")
                    by_id_map = {cn.id: cn for cn in [*all_cvs_aud, *changes.spawned_audio_derived_nodes]}
                    cand_pushed_aud = _recompute_group_bounds(parent_grp_aud, by_id_map)
                    await db.flush()
                    aud_grp_ok = True
            except StaleDataError as grp_stale_exc:
                logger.warning(
                    "Audio derived group bounds push hit StaleDataError on canvas %s; "
                    "preserving primary node output: %s",
                    canvas_id,
                    grp_stale_exc,
                )
                changes.pushed_nodes_for_audio_derived = []
                changes.updated_group_for_audio_derived = None
                changes.updated_audio_derived_group_before = None
                rehydrated_aud = {
                    cn.id: cn
                    for cn in (
                        await db.scalars(
                            select(CanvasNode)
                            .where(CanvasNode.id.in_(rehydrate_aud_ids))
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                }
                if node_id in rehydrated_aud:
                    node = rehydrated_aud[node_id]
                if spawned_aud_node_ids:
                    changes.spawned_audio_derived_nodes = [
                        rehydrated_aud[nid] for nid in spawned_aud_node_ids if nid in rehydrated_aud
                    ]
                if updated_dub_vid_id and updated_dub_vid_id in rehydrated_aud:
                    changes.updated_dubbed_video_node = rehydrated_aud[updated_dub_vid_id]
                if existing_sub_node_id and existing_sub_node_id in rehydrated_aud:
                    changes.spawned_sub_node = rehydrated_aud[existing_sub_node_id]
                if existing_sub_grp_id and existing_sub_grp_id in rehydrated_aud:
                    changes.updated_group_for_sub = rehydrated_aud[existing_sub_grp_id]
                if existing_pushed_sub_ids:
                    changes.pushed_nodes_for_sub = [
                        rehydrated_aud[nid] for nid in existing_pushed_sub_ids if nid in rehydrated_aud
                    ]
                if rehydrate_aud_edge_ids:
                    rehydrated_aedges = {
                        ce.id: ce
                        for ce in (
                            await db.scalars(
                                select(CanvasEdge)
                                .where(CanvasEdge.id.in_(rehydrate_aud_edge_ids))
                                .execution_options(populate_existing=True)
                            )
                        ).all()
                    }
                    if spawned_aud_edge_ids:
                        changes.spawned_audio_derived_edges = [
                            rehydrated_aedges[eid] for eid in spawned_aud_edge_ids if eid in rehydrated_aedges
                        ]
                    if existing_sub_edge_id and existing_sub_edge_id in rehydrated_aedges:
                        changes.spawned_sub_edge = rehydrated_aedges[existing_sub_edge_id]
            if aud_grp_ok:
                changes.pushed_nodes_for_audio_derived = cand_pushed_aud
                changes.updated_group_for_audio_derived = parent_grp_aud
                changes.updated_audio_derived_group_before = before_aud_grp
                merged_output["updated_audio_derived_group_id"] = changes.updated_group_for_audio_derived.id
                node.output = merged_output
                flag_modified(node, "output")
    return node
