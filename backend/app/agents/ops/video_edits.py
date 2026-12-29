"""Transactional canvas operations: video edits. The caller owns commit and publication."""

from __future__ import annotations

import copy
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.model_policy import clamp_video_params_for_model, enforce_economy_tier_model_guard
from app.agents.model_selection import resolve_smart_default_node_model
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import (
    _compute_header_aware_semantic_position,
    _format_missing_node_hint,
    _is_node_upload_sourced,
    _normalize_extend_direction,
    _stamp_upload_provenance,
)
from app.agents.ops.event_snapshots import _node_snapshot
from app.agents.ops.serializers import MODALITY_BADGES, _check_node_writable
from app.agents.ops.spatial import (
    _compute_semantic_position,
    _estimate_node_dimensions,
    _infer_ratio_bucket,
    get_node_dimensions,
)
from app.core.canvas_values import _as_str_list
from app.core.media_versions import append_edit, effective_version
from app.core.model_catalog import normalize_node_model_spec
from app.core.user_credentials import assert_registry_can_generate
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasNode


async def dispatch_video_clip(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    s_res = batch.staged_media.get(idx)
    if not s_res or not s_res.get("ok"):
        err_msg = (s_res or {}).get("error") or "未完成视频后期预处理"
        tag = "拒绝" if (s_res or {}).get("refused") else "失败"
        batch.results_lines.append(f"#{idx + 1} video_clip {tag}: {err_msg}")
        return

    target = batch.resolve_node(str(raw_op.get("target") or ""))
    if target is None or is_group_node(target) or target.node_type != "video":
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(f"#{idx + 1} video_clip 失败: 目标视频节点已被删除")
        return

    mode_vc = s_res["mode"]
    ref_vc = str(raw_op.get("ref") or "").strip() or None
    refs_vc = _as_str_list(raw_op.get("refs"))
    placement_vc = str(raw_op.get("placement") or "right_of").strip().lower()
    src_is_uploaded_vc = _is_node_upload_sourced(target)

    if mode_vc == "extract_audio":
        stored_a_vc = s_res["stored"]
        a_mime_vc = str(s_res["mime_type"])
        a_dur_vc = float(s_res["duration"])
        out_fmt_lbl_vc = str(s_res.get("output_format") or "wav").upper()
        aw_vc, ah_vc = _estimate_node_dimensions("audio")
        px_vc, py_vc = _compute_header_aware_semantic_position(
            placement=placement_vc,
            anchor_node=target,
            nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
            selected_ids=[],
            point_anchor=None,
            viewport_rect=batch.deps.viewport_rect,
            node_w=aw_vc,
            node_h=ah_vc,
        )
        new_aid_vc = generate_id("nod")
        a_title_vc = str(raw_op.get("title") or "").strip()[:200] or f"{target.title} · 提取音轨"
        ast_vc = Asset(
            id=generate_id("ast"),
            canvas_id=batch.deps.canvas_id,
            media_type="audio",
            storage_provider=stored_a_vc.provider,
            object_key=stored_a_vc.object_key,
            public_url=stored_a_vc.public_url,
            thumbnail_url=None,
            mime_type=a_mime_vc,
            file_size=stored_a_vc.size,
            meta={
                "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                "source_node_id": new_aid_vc,
                "title": a_title_vc,
                "saved": False,
                **({"source": "upload", "is_uploaded": True} if src_is_uploaded_vc else {}),
            },
        )
        batch.db.add(ast_vc)
        now_iso_vc = datetime.now(UTC).isoformat()
        badge_aud_vc = MODALITY_BADGES["audio"]
        base_out_vc: dict[str, Any] = {
            "url": stored_a_vc.public_url,
            "object_key": stored_a_vc.object_key,
            "asset_id": ast_vc.id,
            "mime_type": a_mime_vc,
            "size_bytes": stored_a_vc.size,
            "duration": a_dur_vc,
        }
        aud_cfg_vc: dict[str, Any] = {
            "prompt": a_title_vc,
            "params": {"purpose": "voice"},
            "model": None,
            "locked": False,
            "agent_name": badge_aud_vc["name"],
            "agent_color": badge_aud_vc["color"],
            "agent_role": badge_aud_vc["role_label"],
        }
        aud_ver_vc: dict[str, Any] = {
            "version": 1,
            "prompt": a_title_vc,
            "created_at": now_iso_vc,
            **base_out_vc,
        }
        aud_out_vc: dict[str, Any] = {
            **base_out_vc,
            "active_version": 1,
            "versions": [aud_ver_vc],
            "error": None,
        }
        if src_is_uploaded_vc:
            _stamp_upload_provenance(aud_cfg_vc, aud_out_vc, [aud_ver_vc], clear_model=True)
        aud_nd_vc = CanvasNode(
            id=new_aid_vc,
            canvas_id=batch.deps.canvas_id,
            node_type="audio",
            title=a_title_vc,
            status="done",
            execution_mode="agent",
            position_x=px_vc,
            position_y=py_vc,
            width=aw_vc,
            height=ah_vc,
            config=aud_cfg_vc,
            output=aud_out_vc,
            summary=f"提取自「{target.title}」纯音轨 ({a_dur_vc}s · {out_fmt_lbl_vc})"[:110],
            version=1,
        )
        batch.db.add(aud_nd_vc)
        batch.all_nodes.append(aud_nd_vc)
        batch.by_id[aud_nd_vc.id] = aud_nd_vc
        batch.created_node_ids.add(aud_nd_vc.id)
        batch.record_op_node(idx, aud_nd_vc.id)
        eff_ea_ref_vc = ref_vc or (refs_vc[0] if refs_vc else None)
        al_ea_vc = batch.deps.aliases.register_node(aud_nd_vc, ref=eff_ea_ref_vc)
        if ref_vc:
            batch.deps.aliases.bind_ref(ref_vc, aud_nd_vc.id)
        for r_extra in refs_vc:
            if r_extra and r_extra != ref_vc:
                batch.deps.aliases.bind_ref(r_extra, aud_nd_vc.id)
        batch.upserted_nodes[aud_nd_vc.id] = aud_nd_vc
        batch.touch(aud_nd_vc.id)
        batch.create_edge_internal(target.id, aud_nd_vc.id, edge_meta={"relation": "derived"})
        batch.auto_enroll_derived_node(target, aud_nd_vc, placement_vc)
        batch.new_changeset_entries.append(
            {
                "kind": "create_asset",
                "asset_id": ast_vc.id,
                "linked_node_id": aud_nd_vc.id,
                "created_storage_object": True,
            }
        )
        batch.new_changeset_entries.append({"kind": "create_node", "node_id": aud_nd_vc.id, "title": aud_nd_vc.title})
        batch.results_lines.append(
            f"#{idx + 1} 已从视频提取纯音频节点 {al_ea_vc}「{a_title_vc}」"
            f"({a_dur_vc}s · {out_fmt_lbl_vc}，可直接作为参考音连入声音复刻/配音节点)"
        )
        batch.summary_tags.append("提取音轨")
        return

    save_as_new_vc = bool(s_res["save_as_new"])
    segments_vc = list(s_res["segments"])
    sub_nid_vc = s_res.get("sub_node_id")

    if not save_as_new_vc:
        err = await _check_node_writable(target, batch.deps)
        if err:
            batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
            batch.results_lines.append(f"#{idx + 1} video_clip 拒绝: {err}")
            return
        seg0 = segments_vc[0]
        stored_v = seg0["stored"]
        before_snap = _node_snapshot(target)
        before_out_copy = copy.deepcopy(dict(target.output or {}))
        before_ver_num = int(target.version or 1)

        ast = Asset(
            id=generate_id("ast"),
            canvas_id=batch.deps.canvas_id,
            media_type="video",
            storage_provider=stored_v.provider,
            object_key=stored_v.object_key,
            public_url=stored_v.public_url,
            thumbnail_url=seg0["thumbnail_url"],
            mime_type="video/mp4",
            file_size=stored_v.size,
            meta={
                "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                "source_node_id": target.id,
                "title": seg0["title"],
                "saved": False,
            },
        )
        batch.db.add(ast)

        out = dict(target.output or {})
        ver_item = {
            "storage_provider": stored_v.provider,
            "url": stored_v.public_url,
            "thumbnail_url": seg0["thumbnail_url"],
            "object_key": stored_v.object_key,
            "asset_id": ast.id,
            "mime_type": "video/mp4",
            "size_bytes": stored_v.size,
            "duration": seg0["duration"],
            "prompt": seg0["title"],
            "created_at": datetime.now(UTC).isoformat(),
        }
        next_ver = append_edit(
            out,
            ver_item,
            target.version,
            keep=("source", "generation_provider", "ratio", "resolution", "width", "height"),
        )
        if src_is_uploaded_vc:
            t_cfg_vc = dict(target.config or {})
            _stamp_upload_provenance(t_cfg_vc, out, [ver_item], clear_model=False)
            target.config = t_cfg_vc
            flag_modified(target, "config")
        target.output = out
        target.version = next_ver
        target.status = "done"
        target.summary = f"{seg0['title']} ({seg0['duration']}s)"[:110]
        flag_modified(target, "output")
        if ref_vc:
            batch.deps.aliases.bind_ref(ref_vc, target.id)
        if sub_nid_vc and sub_nid_vc in batch.by_id and sub_nid_vc not in batch.removed_node_ids:
            batch.create_edge_internal(sub_nid_vc, target.id)
        batch.upserted_nodes[target.id] = target
        batch.record_op_node(idx, target.id)
        batch.touch(target.id)
        vc_inplace_keys = [stored_v.object_key]
        if seg0.get("thumbnail_object_key"):
            vc_inplace_keys.append(str(seg0["thumbnail_object_key"]))
        batch.new_changeset_entries.append(
            {
                "kind": "create_asset",
                "asset_id": ast.id,
                "linked_node_id": target.id,
                "created_storage_object": True,
                "created_object_keys": vc_inplace_keys,
            }
        )
        batch.new_changeset_entries.append(
            {
                "kind": "update_node",
                "node_id": target.id,
                "title": target.title,
                "before": before_snap,
                "before_output": before_out_copy,
                "before_version": before_ver_num,
            }
        )
        al = batch.deps.aliases.alias_of(target.id)
        batch.results_lines.append(
            f"#{idx + 1} 已完成视频 {mode_vc} 更新 {al}「{target.title}」(v{next_ver} · {seg0['duration']}s)"
        )
    else:
        tw_card, th_card = get_node_dimensions(target)
        prev_anchor = target
        created_seg_aliases: list[str] = []
        for s_i, seg in enumerate(segments_vc):
            stored_v = seg["stored"]
            seg_nid = generate_id("nod")
            seg_title = (
                str(raw_op.get("title") or "").strip()[:200]
                if len(segments_vc) == 1 and raw_op.get("title")
                else seg["title"]
            )
            ast = Asset(
                id=generate_id("ast"),
                canvas_id=batch.deps.canvas_id,
                media_type="video",
                storage_provider=stored_v.provider,
                object_key=stored_v.object_key,
                public_url=stored_v.public_url,
                thumbnail_url=seg["thumbnail_url"],
                mime_type="video/mp4",
                file_size=stored_v.size,
                meta={
                    "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                    "source_node_id": seg_nid,
                    "title": seg_title,
                    "saved": False,
                },
            )
            batch.db.add(ast)
            px, py = _compute_semantic_position(
                placement=placement_vc if s_i == 0 else "right_of",
                anchor_node=prev_anchor,
                nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
                selected_ids=[],
                point_anchor=None,
                viewport_rect=batch.deps.viewport_rect,
                node_w=tw_card,
                node_h=th_card,
            )
            now_iso = datetime.now(UTC).isoformat()
            base_out = {
                "url": stored_v.public_url,
                "thumbnail_url": seg["thumbnail_url"],
                "object_key": stored_v.object_key,
                "asset_id": ast.id,
                "mime_type": "video/mp4",
                "size_bytes": stored_v.size,
                "duration": seg["duration"],
                "ratio": str((target.output or {}).get("ratio") or "16:9"),
            }
            seg_cfg_vc = {
                **copy.deepcopy(dict(target.config or {})),
                "prompt": seg_title,
                "locked": False,
            }
            seg_ver_vc = {
                "version": 1,
                "prompt": seg_title,
                "created_at": now_iso,
                **base_out,
            }
            seg_out_vc = {
                **base_out,
                "active_version": 1,
                "versions": [seg_ver_vc],
                "error": None,
            }
            if src_is_uploaded_vc:
                _stamp_upload_provenance(seg_cfg_vc, seg_out_vc, [seg_ver_vc], clear_model=True)
            seg_nd = CanvasNode(
                id=seg_nid,
                canvas_id=batch.deps.canvas_id,
                node_type="video",
                title=seg_title,
                status="done",
                execution_mode="agent",
                position_x=px,
                position_y=py,
                width=tw_card,
                height=th_card,
                config=seg_cfg_vc,
                output=seg_out_vc,
                summary=f"{seg_title} ({seg['duration']}s)"[:110],
                version=1,
            )
            batch.db.add(seg_nd)
            batch.all_nodes.append(seg_nd)
            batch.by_id[seg_nd.id] = seg_nd
            batch.created_node_ids.add(seg_nd.id)
            batch.record_op_node(idx, seg_nd.id)
            seg_ref = refs_vc[s_i] if s_i < len(refs_vc) else (ref_vc if s_i == 0 else None)
            al_seg = batch.deps.aliases.register_node(seg_nd, ref=seg_ref)
            if seg_ref:
                batch.deps.aliases.bind_ref(seg_ref, seg_nd.id)
            if s_i == 0 and ref_vc and ref_vc != seg_ref:
                batch.deps.aliases.bind_ref(ref_vc, seg_nd.id)
            batch.upserted_nodes[seg_nd.id] = seg_nd
            batch.touch(seg_nd.id)
            batch.create_edge_internal(target.id, seg_nd.id)
            if sub_nid_vc and sub_nid_vc in batch.by_id and sub_nid_vc not in batch.removed_node_ids:
                batch.create_edge_internal(sub_nid_vc, seg_nd.id)
            batch.auto_enroll_derived_node(target, seg_nd, placement_vc)
            seg_created_keys = [stored_v.object_key]
            if seg.get("thumbnail_object_key"):
                seg_created_keys.append(str(seg["thumbnail_object_key"]))
            batch.new_changeset_entries.append(
                {
                    "kind": "create_asset",
                    "asset_id": ast.id,
                    "linked_node_id": seg_nd.id,
                    "created_storage_object": True,
                    "created_object_keys": seg_created_keys,
                }
            )
            batch.new_changeset_entries.append({"kind": "create_node", "node_id": seg_nd.id, "title": seg_nd.title})
            created_seg_aliases.append(f"{al_seg}「{seg_nd.title}」({seg['duration']}s)")
            prev_anchor = seg_nd
        batch.results_lines.append(f"#{idx + 1} 已完成视频 {mode_vc} 派生: {', '.join(created_seg_aliases)}")
    batch.summary_tags.append("视频剪辑")


def dispatch_extract_video_frame(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    s_res = batch.staged_media.get(idx)
    if not s_res or not s_res.get("ok"):
        err_msg = (s_res or {}).get("error") or "视频抽帧预处理失败"
        batch.results_lines.append(f"#{idx + 1} extract_video_frame 失败: {err_msg}")
        return

    target = batch.resolve_node(str(raw_op.get("target") or ""))
    if target is None or is_group_node(target) or target.node_type != "video":
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(f"#{idx + 1} extract_video_frame 失败: 目标视频节点不存在")
        return

    live = target.output or {}
    identity = (
        target.id,
        effective_version(live, target.version),
        live.get("active_version_id"),
        str(live.get("url") or "").strip(),
        str(live.get("object_key") or "").strip() or None,
    )
    if s_res.get("source_identity") and s_res["source_identity"] != identity:
        batch.unused_stage_b_keys.extend(s_res.get("uploaded_keys") or [])
        batch.results_lines.append(f"#{idx + 1} 取帧拒绝: 源视频或生效版本已变化，请重新核对。")
        return
    stored_f = s_res["stored"]
    fw, fh = int(s_res["width"]), int(s_res["height"])
    fmime = str(s_res["mime_type"])
    which_f = str(s_res["which"])
    ts_f = s_res.get("timestamp_sec")
    ref_f = str(raw_op.get("ref") or "").strip() or None
    placement_f = str(raw_op.get("placement") or "right_of").strip().lower()

    which_label = (
        "首帧"
        if which_f == "first"
        else (
            f"{ts_f:.3f}s{'精确' if s_res.get('exact') else '附近'}帧"
            if (which_f == "timestamp" and ts_f is not None)
            else "尾帧"
        )
    )
    if which_f == "before":
        which_label = f"{ts_f:.3f}s 事件前一帧"
    sample = s_res.get("frame_sample")
    frame_title = str(raw_op.get("title") or "").strip()[:200] or f"{target.title} · {which_label}"
    frame_ratio = _infer_ratio_bucket(fw, fh)
    card_w, card_h = _estimate_node_dimensions("image", {"ratio": frame_ratio})
    px, py = _compute_semantic_position(
        placement=placement_f,
        anchor_node=target,
        nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
        selected_ids=[],
        point_anchor=None,
        viewport_rect=batch.deps.viewport_rect,
        node_w=card_w,
        node_h=card_h,
    )

    frame_nid = generate_id("nod")
    ast = Asset(
        id=generate_id("ast"),
        canvas_id=batch.deps.canvas_id,
        media_type="image",
        storage_provider=stored_f.provider,
        object_key=stored_f.object_key,
        public_url=stored_f.public_url,
        thumbnail_url=stored_f.public_url,
        mime_type=fmime,
        file_size=stored_f.size,
        meta={
            "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
            "source_node_id": frame_nid,
            "title": frame_title,
            "saved": False,
        },
    )
    batch.db.add(ast)

    badge_img = MODALITY_BADGES["image"]
    now_iso = datetime.now(UTC).isoformat()
    base_out = {
        "url": stored_f.public_url,
        "thumbnail_url": stored_f.public_url,
        "object_key": stored_f.object_key,
        "asset_id": ast.id,
        "mime_type": fmime,
        "size_bytes": stored_f.size,
        "width": fw,
        "height": fh,
        "ratio": frame_ratio,
        "origin_node_id": target.id,
        "origin_version": identity[1],
        "operation": "extract_video_frame",
        **({"frame_sample": sample} if sample else {}),
        "frame_request": {"which": which_f, "timestamp_sec": ts_f, "exact": bool(s_res.get("exact"))},
    }
    frame_cfg: dict[str, Any] = {
        "prompt": frame_title,
        "params": {"ratio": frame_ratio},
        "model": None,
        "locked": False,
        "agent_name": badge_img["name"],
        "agent_color": badge_img["color"],
        "agent_role": badge_img["role_label"],
    }
    frame_ver: dict[str, Any] = {
        "version": 1,
        "prompt": frame_title,
        "created_at": now_iso,
        **base_out,
    }
    frame_out: dict[str, Any] = {
        **base_out,
        "active_version": 1,
        "versions": [frame_ver],
        "error": None,
    }
    if _is_node_upload_sourced(target):
        _stamp_upload_provenance(frame_cfg, frame_out, [frame_ver], clear_model=True)
    frame_nd = CanvasNode(
        id=frame_nid,
        canvas_id=batch.deps.canvas_id,
        node_type="image",
        title=frame_title,
        status="done",
        execution_mode="agent",
        position_x=px,
        position_y=py,
        width=card_w,
        height=card_h,
        config=frame_cfg,
        output=frame_out,
        summary=f"抽取自「{target.title}」{which_label} ({fw}x{fh})"[:110],
        version=1,
    )
    batch.db.add(frame_nd)
    batch.all_nodes.append(frame_nd)
    batch.by_id[frame_nd.id] = frame_nd
    batch.created_node_ids.add(frame_nd.id)
    batch.record_op_node(idx, frame_nd.id)
    al_f = batch.deps.aliases.register_node(frame_nd, ref=ref_f)
    if ref_f:
        batch.deps.aliases.bind_ref(ref_f, frame_nd.id)
    batch.upserted_nodes[frame_nd.id] = frame_nd
    batch.touch(frame_nd.id)
    batch.create_edge_internal(target.id, frame_nd.id, edge_meta={"relation": "derived"})
    batch.auto_enroll_derived_node(target, frame_nd, placement_f)
    batch.new_changeset_entries.append(
        {
            "kind": "create_asset",
            "asset_id": ast.id,
            "linked_node_id": frame_nd.id,
            "created_storage_object": True,
        }
    )
    batch.new_changeset_entries.append({"kind": "create_node", "node_id": frame_nd.id, "title": frame_nd.title})
    detail = (
        f" · 来源 v{identity[1]} · 第 {sample['frame_index']} 帧（从零计）"
        f" · 展示 {sample['presentation_sec']:.6f}s · PTS {sample['pts']} × {sample['time_base']}"
        if sample
        else ""
    )
    batch.results_lines.append(
        f"#{idx + 1} 已提取视频{which_label}为图片节点 {al_f}「{frame_title}」({fw}x{fh}){detail}"
    )
    batch.summary_tags.append("视频抽帧")


def dispatch_extend_video(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    s_res = batch.staged_media.get(idx)
    if not s_res or not s_res.get("ok"):
        err_msg = (s_res or {}).get("error") or "视频续拍尾帧预处理失败"
        batch.results_lines.append(f"#{idx + 1} extend_video 失败: {err_msg}")
        return

    target = batch.resolve_node(str(raw_op.get("target") or ""))
    if target is None or is_group_node(target) or target.node_type != "video":
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        hint = _format_missing_node_hint(
            raw_op.get("target"),
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=False,
        )
        batch.results_lines.append(f"#{idx + 1} extend_video 失败: 目标视频节点不存在{hint}")
        return

    ev_mode = str(s_res.get("mode") or raw_op.get("mode") or "last_frame").strip().lower()
    if ev_mode == "native":
        ev_direction = _normalize_extend_direction(s_res.get("direction") or raw_op.get("direction") or "forward")
        dir_label = "向前延长" if ev_direction == "backward" else "向后延长"
        default_pl = "left_of" if ev_direction == "backward" else "right_of"
        placement_ev = str(raw_op.get("placement") or default_pl).strip().lower()
        ref_ev = str(raw_op.get("ref") or "").strip() or None

        t_out_ev = dict(target.output or {})
        t_params_ev = dict((target.config or {}).get("params") or {})
        vid_title = str(raw_op.get("title") or "").strip()[:200] or f"{target.title} · {dir_label}"
        raw_prompt_ev = str(raw_op.get("prompt") or "").strip()
        has_explicit_native_extend_hdr = "@视频1" in raw_prompt_ev and dir_label in raw_prompt_ev
        if not raw_prompt_ev:
            vid_prompt = (
                f"向前延长@视频1。在原视频开始之前，自然补全「{target.title}」的前情画面、动作与同期声，"
                "延长片段的最后一个画面自然衔接@视频1首帧，同一主体保持单一连续实例，不复制分裂，"
                "后续角色、道具与特效不得提前出现。"
                if ev_direction == "backward"
                else f"向后延长@视频1。延长片段的第一个画面直接承接@视频1尾帧，"
                f"自然延续「{target.title}」的画面动作、运镜节奏与同期声，"
                "同一主体保持单一连续实例，不复制分裂。"
            )
        elif not has_explicit_native_extend_hdr:
            prefix_ev = (
                "向前延长@视频1。延长片段的最后一个画面自然衔接@视频1首帧，"
                if ev_direction == "backward"
                else "向后延长@视频1。延长片段的第一个画面直接承接@视频1尾帧，"
            )
            vid_prompt = f"{prefix_ev}{raw_prompt_ev}"
        else:
            vid_prompt = raw_prompt_ev

        vid_params = dict(raw_op.get("params") or {}) if isinstance(raw_op.get("params"), dict) else {}
        vid_params.pop("first_frame_url", None)
        vid_params.pop("last_frame_url", None)
        if t_params_ev.get("resolution") and "resolution" not in vid_params:
            vid_params["resolution"] = t_params_ev["resolution"]
        raw_dur_val = raw_op.get("duration")
        if raw_dur_val is None:
            raw_dur_val = vid_params.get("duration")
        eff_dur = 5
        if raw_dur_val is not None and not isinstance(raw_dur_val, bool):
            if isinstance(raw_dur_val, (int, float)):
                iv_dur = int(raw_dur_val)
                eff_dur = -1 if iv_dur == -1 else max(1, iv_dur)
            else:
                s_dur = str(raw_dur_val).strip().lower()
                if s_dur in ("-1", "-1s", "auto", "adaptive"):
                    eff_dur = -1
                else:
                    m_dur = re.search(r"-?\d+", s_dur)
                    if m_dur:
                        iv_dur = int(m_dur.group(0))
                        eff_dur = -1 if iv_dur == -1 else max(1, iv_dur)
        vid_params["duration"] = eff_dur
        vid_params["video_mode"] = "extend"
        vid_params["omni_reference_task_type"] = "extend"
        raw_out_fmt = str(vid_params.get("output_format") or "mp4").strip().lower()
        vid_params["output_format"] = raw_out_fmt if raw_out_fmt in ("mp4", "mov") else "mp4"
        vid_params["ratio"] = "adaptive"

        raw_ev_m = raw_op.get("model") or (target.config or {}).get("model")
        vid_model, vid_m_err = normalize_node_model_spec("video", raw_ev_m)
        if vid_m_err is not None:
            vid_model = None
        if vid_model is not None:
            _vm_chk = vid_model.strip().lower().replace("_", "-")
            if (
                "happywan" in _vm_chk
                or "happy-wan" in _vm_chk
                or "wan2.2-s2v" in _vm_chk
                or _vm_chk.startswith(("minimax:", "kling:"))
            ):
                # Only Seedance & Wan 3.0 support native `extend`; re-route unsupported targets!
                vid_model = None
        ev_is_auto = False
        if vid_model is not None:
            vid_model, ev_guarded = enforce_economy_tier_model_guard(
                "video",
                vid_model,
                media_tier=getattr(batch.deps, "media_tier", "auto"),
                user_text=batch.deps.latest_user_text or batch.deps.goal,
                params=vid_params,
                ref_video_count=1,
                has_image_refs=False,
            )
            if ev_guarded:
                ev_is_auto = True
        if vid_model is None:
            _m_set_ev = getattr(getattr(batch.deps, "models", None), "settings", None)
            vid_model = resolve_smart_default_node_model(
                "video",
                media_tier=getattr(batch.deps, "media_tier", "auto"),
                user_text=batch.deps.latest_user_text or batch.deps.goal,
                title=vid_title,
                prompt=vid_prompt,
                params=vid_params,
                has_multimodal_video_ref=True,
                has_explicit_characters=bool(getattr(batch.deps, "explicit_character_ids", None)),
                remaining_budget_cny=batch.deps.cost.remaining_cny,
                dashscope_enabled=(
                    bool(_m_set_ev.dashscope_api_key and _m_set_ev.dashscope_base_url)
                    if _m_set_ev is not None
                    else None
                ),
                dashscope_key_enabled=bool(_m_set_ev and _m_set_ev.dashscope_api_key),
                ark_enabled=(bool(_m_set_ev.volcengine_ark_api_key) if _m_set_ev is not None else None),
                minimax_enabled=bool(_m_set_ev and getattr(_m_set_ev, "minimax_api_key", "")),
                kling_enabled=bool(
                    _m_set_ev
                    and (
                        getattr(_m_set_ev, "kling_api_key", "")
                        or (getattr(_m_set_ev, "kling_access_key", "") and getattr(_m_set_ev, "kling_secret_key", ""))
                    )
                ),
            )
            ev_is_auto = True
        _m_set_ev_post = getattr(getattr(batch.deps, "models", None), "settings", None)
        _ark_ok_post = (
            True
            if (batch.deps.allow_sandbox or _m_set_ev_post is None)
            else bool(getattr(_m_set_ev_post, "volcengine_ark_api_key", ""))
        )
        _ds_key_ok_post = bool(_m_set_ev_post and getattr(_m_set_ev_post, "dashscope_api_key", ""))
        _vm_post = str(vid_model or "").strip().lower().replace("_", "-")
        if (
            "happywan" in _vm_post
            or "happy-wan" in _vm_post
            or "wan2.2-s2v" in _vm_post
            or _vm_post.startswith(("minimax:", "kling:"))
            or (not _ark_ok_post and _ds_key_ok_post and _vm_post.startswith("volcengine:"))
        ):
            vid_model = (
                "dashscope:wan3.0-video"
                if (not _ark_ok_post and _ds_key_ok_post)
                else "volcengine:doubao-seedance-2-5-260628"
            )
            _vm_post = vid_model.lower()
        if "wan3.0-video" in _vm_post:
            vid_prompt = vid_prompt.replace("@视频1", "视频1")

        # Model-aware duration, protocol & resolution clamping AFTER resolving `vid_model`.
        vm_ev_low = str(vid_model or "").strip().lower().replace("_", "-")
        is_wan30_ev_post = "wan3.0-video" in vm_ev_low
        is_20_ev = (
            "seedance-2-0" in vm_ev_low
            or "seedance-2.0" in vm_ev_low
            or "seedance2.0" in vm_ev_low
            or "seedance2-0" in vm_ev_low
        )
        is_flash_ev = (not is_20_ev) and (not is_wan30_ev_post) and ("flash" in vm_ev_low)
        min_ev_dur, max_ev_dur = (2, 30) if is_wan30_ev_post else ((4, 15) if is_20_ev else (4, 30))
        if eff_dur != -1:
            eff_dur = max(min_ev_dur, min(max_ev_dur, eff_dur))
        vid_params["duration"] = eff_dur
        res_ev_low = str(vid_params.get("resolution") or "").strip().lower()
        if is_wan30_ev_post:
            vid_params["output_format"] = "mp4"
            if res_ev_low in ("2k", "4k"):
                vid_params["resolution"] = "1080p"
        elif is_20_ev:
            vid_params.pop("omni_reference_task_type", None)
            vid_params["output_format"] = "mp4"
            if ("fast" in vm_ev_low or "mini" in vm_ev_low) and res_ev_low in ("1080p", "4k"):
                vid_params["resolution"] = "720p"
        elif is_flash_ev:
            if res_ev_low in ("1080p", "4k"):
                vid_params["resolution"] = "720p"

        card_ratio_hint = str(t_out_ev.get("ratio") or t_params_ev.get("ratio") or "16:9").strip()
        v_cw, v_ch = _estimate_node_dimensions("video", {"ratio": card_ratio_hint})
        vpx, vpy = _compute_semantic_position(
            placement=placement_ev,
            anchor_node=target,
            nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
            selected_ids=[],
            point_anchor=None,
            viewport_rect=batch.deps.viewport_rect,
            node_w=v_cw,
            node_h=v_ch,
        )
        badge_vid = MODALITY_BADGES["video"]
        vid_cfg: dict[str, Any] = {
            "prompt": vid_prompt,
            "params": vid_params,
            "model": vid_model,
            "locked": False,
            "agent_name": badge_vid["name"],
            "agent_color": badge_vid["color"],
            "agent_role": badge_vid["role_label"],
        }
        if ev_is_auto:
            vid_cfg["model_source"] = "auto"

        vid_nd = CanvasNode(
            id=generate_id("nod"),
            canvas_id=batch.deps.canvas_id,
            node_type="video",
            title=vid_title,
            status="idle",
            execution_mode="agent",
            position_x=vpx,
            position_y=vpy,
            width=v_cw,
            height=v_ch,
            config=vid_cfg,
            output={},
            summary="",
            version=1,
        )
        batch.db.add(vid_nd)
        batch.all_nodes.append(vid_nd)
        batch.by_id[vid_nd.id] = vid_nd
        batch.created_node_ids.add(vid_nd.id)
        batch.record_op_node(idx, vid_nd.id)
        al_ev = batch.deps.aliases.register_node(vid_nd, ref=ref_ev)
        if ref_ev:
            batch.deps.aliases.bind_ref(ref_ev, vid_nd.id)
        batch.upserted_nodes[vid_nd.id] = vid_nd
        batch.touch(vid_nd.id)
        batch.create_edge_internal(target.id, vid_nd.id, edge_meta={"slot": "video_ref"})
        batch.auto_enroll_derived_node(target, vid_nd, placement_ev)
        batch.new_changeset_entries.append({"kind": "create_node", "node_id": vid_nd.id, "title": vid_nd.title})
        al_src_ev = batch.deps.aliases.alias_of(target.id)
        batch.results_lines.append(
            f"#{idx + 1} 已搭建原生视频延长链路（{dir_label}）：原视频 {al_src_ev}"
            f" --[video_ref]--> 延长视频 {al_ev}「{vid_title}」"
            f"（可立即调用 generate(target='{al_ev}') 启动原生续拍生成）"
        )
        batch.summary_tags.append("原生视频延长")
        return

    stored_f = s_res["stored"]
    fw, fh = int(s_res["width"]), int(s_res["height"])
    fmime = str(s_res["mime_type"])
    ref_ev = str(raw_op.get("ref") or "").strip() or None
    frame_ref_ev = str(raw_op.get("frame_ref") or "").strip() or None
    placement_ev = str(raw_op.get("placement") or "right_of").strip().lower()

    frame_title = str(raw_op.get("frame_title") or "").strip()[:200] or f"{target.title} · 续拍尾帧"
    frame_ratio = _infer_ratio_bucket(fw, fh)
    t_out_ev = dict(target.output or {})
    t_params_ev = dict((target.config or {}).get("params") or {})
    vid_ratio = str(
        raw_op.get("ratio")
        or ((raw_op.get("params") or {}).get("ratio") if isinstance(raw_op.get("params"), dict) else "")
    ).strip() or str(t_out_ev.get("ratio") or t_params_ev.get("ratio") or frame_ratio)

    f_cw, f_ch = _estimate_node_dimensions("image", {"ratio": frame_ratio})
    fpx, fpy = _compute_semantic_position(
        placement=placement_ev,
        anchor_node=target,
        nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
        selected_ids=[],
        point_anchor=None,
        viewport_rect=batch.deps.viewport_rect,
        node_w=f_cw,
        node_h=f_ch,
    )
    frame_nid = generate_id("nod")
    ast_ev = Asset(
        id=generate_id("ast"),
        canvas_id=batch.deps.canvas_id,
        media_type="image",
        storage_provider=stored_f.provider,
        object_key=stored_f.object_key,
        public_url=stored_f.public_url,
        thumbnail_url=stored_f.public_url,
        mime_type=fmime,
        file_size=stored_f.size,
        meta={
            "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
            "source_node_id": frame_nid,
            "title": frame_title,
            "saved": False,
        },
    )
    batch.db.add(ast_ev)

    badge_img = MODALITY_BADGES["image"]
    now_iso = datetime.now(UTC).isoformat()
    base_f_out = {
        "url": stored_f.public_url,
        "thumbnail_url": stored_f.public_url,
        "object_key": stored_f.object_key,
        "asset_id": ast_ev.id,
        "mime_type": fmime,
        "size_bytes": stored_f.size,
        "width": fw,
        "height": fh,
        "ratio": frame_ratio,
    }
    frame_nd = CanvasNode(
        id=frame_nid,
        canvas_id=batch.deps.canvas_id,
        node_type="image",
        title=frame_title,
        status="done",
        execution_mode="agent",
        position_x=fpx,
        position_y=fpy,
        width=f_cw,
        height=f_ch,
        config={
            "prompt": frame_title,
            "params": {"ratio": frame_ratio},
            "model": None,
            "locked": False,
            "agent_name": badge_img["name"],
            "agent_color": badge_img["color"],
            "agent_role": badge_img["role_label"],
        },
        output={
            **base_f_out,
            "active_version": 1,
            "versions": [
                {
                    "version": 1,
                    "prompt": frame_title,
                    "created_at": now_iso,
                    **base_f_out,
                }
            ],
            "error": None,
        },
        summary=f"续拍尾帧 ({fw}x{fh})"[:110],
        version=1,
    )
    batch.db.add(frame_nd)
    batch.all_nodes.append(frame_nd)
    batch.by_id[frame_nd.id] = frame_nd
    batch.created_node_ids.add(frame_nd.id)
    batch.record_op_node(idx, frame_nd.id)
    al_ef = batch.deps.aliases.register_node(frame_nd, ref=frame_ref_ev)
    if frame_ref_ev:
        batch.deps.aliases.bind_ref(frame_ref_ev, frame_nd.id)
    batch.upserted_nodes[frame_nd.id] = frame_nd
    batch.touch(frame_nd.id)
    batch.create_edge_internal(target.id, frame_nd.id)
    batch.auto_enroll_derived_node(target, frame_nd, placement_ev)
    batch.new_changeset_entries.append(
        {
            "kind": "create_asset",
            "asset_id": ast_ev.id,
            "linked_node_id": frame_nd.id,
            "created_storage_object": True,
        }
    )
    batch.new_changeset_entries.append({"kind": "create_node", "node_id": frame_nd.id, "title": frame_nd.title})

    # Create downstream video node wired via `slot="first_frame"`
    vid_title = str(raw_op.get("title") or "").strip()[:200] or f"{target.title} · 续拍"
    vid_prompt = str(raw_op.get("prompt") or "").strip() or f"无缝承接「{target.title}」尾帧画面继续推进动作与镜头"
    vid_params = dict(raw_op.get("params") or {}) if isinstance(raw_op.get("params"), dict) else {}
    vid_params.setdefault("ratio", vid_ratio)
    if t_params_ev.get("resolution") and "resolution" not in vid_params:
        vid_params["resolution"] = t_params_ev["resolution"]
    if raw_op.get("duration") is not None and "duration" not in vid_params:
        vid_params["duration"] = raw_op.get("duration")
    vid_params["video_mode"] = "first_last"
    vid_params["first_frame_url"] = stored_f.public_url

    _m_set_ev = getattr(getattr(batch.deps, "models", None), "settings", None)
    raw_ev_m = raw_op.get("model") or (target.config or {}).get("model")
    vid_model, vid_m_err = normalize_node_model_spec("video", raw_ev_m)
    if vid_m_err is not None:
        vid_model = None
    if vid_model is not None and not raw_op.get("model"):
        if "wan2.2-s2v" in vid_model.lower():
            vid_model = None
        elif not batch.deps.allow_sandbox and _m_set_ev is not None:
            try:
                assert_registry_can_generate(
                    batch.deps.models,
                    modality="video",
                    requires_agent=False,
                    model_spec=vid_model,
                )
            except RuntimeError:
                vid_model = None
    ev_is_auto = False
    if vid_model is not None:
        vid_model, ev_guarded = enforce_economy_tier_model_guard(
            "video",
            vid_model,
            media_tier=getattr(batch.deps, "media_tier", "auto"),
            user_text=batch.deps.latest_user_text or batch.deps.goal,
            params=vid_params,
            ref_image_count=1,
            has_image_refs=True,
        )
        if ev_guarded:
            ev_is_auto = True
    if vid_model is None:
        vid_model = resolve_smart_default_node_model(
            "video",
            media_tier=getattr(batch.deps, "media_tier", "auto"),
            user_text=batch.deps.latest_user_text or batch.deps.goal,
            title=vid_title,
            prompt=vid_prompt,
            params=vid_params,
            upstream_image_ref_count=1,
            has_explicit_characters=bool(getattr(batch.deps, "explicit_character_ids", None)),
            remaining_budget_cny=batch.deps.cost.remaining_cny,
            dashscope_enabled=(
                bool(_m_set_ev.dashscope_api_key and _m_set_ev.dashscope_base_url) if _m_set_ev is not None else None
            ),
            dashscope_key_enabled=bool(_m_set_ev and _m_set_ev.dashscope_api_key),
            ark_enabled=(bool(_m_set_ev.volcengine_ark_api_key) if _m_set_ev is not None else None),
            minimax_enabled=bool(_m_set_ev and getattr(_m_set_ev, "minimax_api_key", "")),
            kling_enabled=bool(
                _m_set_ev
                and (
                    getattr(_m_set_ev, "kling_api_key", "")
                    or (getattr(_m_set_ev, "kling_access_key", "") and getattr(_m_set_ev, "kling_secret_key", ""))
                )
            ),
        )
        ev_is_auto = True
    if vid_model:
        clamp_video_params_for_model(vid_model, vid_params)

    v_cw, v_ch = _estimate_node_dimensions("video", vid_params)
    vpx, vpy = _compute_semantic_position(
        placement="right_of",
        anchor_node=frame_nd,
        nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
        selected_ids=[],
        point_anchor=None,
        viewport_rect=batch.deps.viewport_rect,
        node_w=v_cw,
        node_h=v_ch,
    )
    badge_vid = MODALITY_BADGES["video"]
    vid_cfg: dict[str, Any] = {
        "prompt": vid_prompt,
        "params": vid_params,
        "model": vid_model,
        "locked": False,
        "agent_name": badge_vid["name"],
        "agent_color": badge_vid["color"],
        "agent_role": badge_vid["role_label"],
    }
    if ev_is_auto:
        vid_cfg["model_source"] = "auto"

    vid_nd = CanvasNode(
        id=generate_id("nod"),
        canvas_id=batch.deps.canvas_id,
        node_type="video",
        title=vid_title,
        status="idle",
        execution_mode="agent",
        position_x=vpx,
        position_y=vpy,
        width=v_cw,
        height=v_ch,
        config=vid_cfg,
        output={},
        summary="",
        version=1,
    )
    batch.db.add(vid_nd)
    batch.all_nodes.append(vid_nd)
    batch.by_id[vid_nd.id] = vid_nd
    batch.created_node_ids.add(vid_nd.id)
    batch.record_op_node(idx, vid_nd.id)
    al_ev = batch.deps.aliases.register_node(vid_nd, ref=ref_ev)
    if ref_ev:
        batch.deps.aliases.bind_ref(ref_ev, vid_nd.id)
    batch.upserted_nodes[vid_nd.id] = vid_nd
    batch.touch(vid_nd.id)
    batch.create_edge_internal(frame_nd.id, vid_nd.id, edge_meta={"slot": "first_frame"})
    batch.auto_enroll_derived_node(frame_nd, vid_nd, placement_ev)
    batch.new_changeset_entries.append({"kind": "create_node", "node_id": vid_nd.id, "title": vid_nd.title})
    degrade_ev_note = (
        "（当前未配置支持原生延长的引擎，已自动降级为尾帧接续模式）" if bool(s_res.get("degraded_from_native")) else ""
    )
    batch.results_lines.append(
        f"#{idx + 1} 已搭建视频续拍链路{degrade_ev_note}：尾帧 {al_ef}「{frame_title}」"
        f" --[first_frame]--> 续拍视频 {al_ev}「{vid_title}」"
        f"（可立即调用 generate(target='{al_ev}') 启动续拍生成）"
    )
    batch.summary_tags.append("视频续拍")
