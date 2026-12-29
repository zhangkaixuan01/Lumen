"""Transactional canvas operations: timeline edits. The caller owns commit and publication."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import (
    _collect_unresolved_virt_ids,
    _escape_external_content,
    _format_missing_node_hint,
    _sort_storyboard_video_nodes,
)
from app.agents.ops.event_snapshots import _node_snapshot
from app.agents.ops.serializers import MODALITY_BADGES, _check_node_writable
from app.agents.ops.spatial import (
    GROUP_GUTTER,
    _compute_semantic_position,
    _estimate_node_dimensions,
    _find_non_overlapping_pos,
    get_node_dimensions,
)
from app.agents.ops.timeline_rules import (
    _apply_timeline_render_version_compat,
    _build_timeline_node_config_compat,
    _format_timeline_qc_for_agent,
    _orm_node_to_media_ref_info,
)
from app.core.canvas_values import _as_str_list
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode


def dispatch_export_rough_cut(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    s_res = batch.staged_media.get(idx)
    if not s_res or not s_res.get("ok"):
        err_msg = (s_res or {}).get("error") or "分镜粗剪预处理失败"
        batch.results_lines.append(f"#{idx + 1} export_rough_cut 失败: {err_msg}")
        return

    draft = s_res.get("draft_spec")
    rc_ratio = str(s_res["ratio"])
    rc_res = str(s_res["resolution"])
    rc_clip_cnt = len(draft.video_clips) if draft else int(s_res["clip_count"])
    ref_rc = str(raw_op.get("ref") or "").strip() or None
    cut_title = str(raw_op.get("title") or "分镜粗剪成片").strip()[:200] or "分镜粗剪成片"

    valid_clip_nodes: list[CanvasNode] = []
    seen_valid_clip_ids: set[str] = set()
    raw_clip_tokens = list(
        s_res.get("clip_tokens") if s_res.get("clip_tokens") is not None else (s_res.get("clip_ids") or [])
    )
    clip_op_refs = list(s_res.get("clip_op_refs") or [])

    def _resolve_stage_c_media_ref(tok: str | None, op_ref: tuple[int, int] | None) -> CanvasNode | None:
        tok_s = str(tok or "").strip()
        nd_found: CanvasNode | None = None
        if tok_s:
            nd_found = (
                batch.by_id.get(tok_s)
                if (tok_s in batch.by_id and tok_s not in batch.removed_node_ids)
                else batch.resolve_node(tok_s)
            )
        if nd_found is None and op_ref is not None:
            src_op_i, src_sub_i = op_ref
            created_ids_i = batch.created_ids_by_op.get(src_op_i) or []
            if 0 <= src_sub_i < len(created_ids_i):
                cand_nid = created_ids_i[src_sub_i]
                if cand_nid not in batch.removed_node_ids:
                    nd_found = batch.by_id.get(cand_nid)
        return nd_found

    for i_ct, ctok in enumerate(raw_clip_tokens):
        op_ref_i = clip_op_refs[i_ct] if i_ct < len(clip_op_refs) else None
        cnd = _resolve_stage_c_media_ref(str(ctok or ""), op_ref_i)
        if (
            cnd is not None
            and cnd.id not in batch.removed_node_ids
            and cnd.id not in seen_valid_clip_ids
            and not is_group_node(cnd)
            and cnd.node_type in ("video", "image")
            and str((cnd.output or {}).get("url") or "").strip()
        ):
            seen_valid_clip_ids.add(cnd.id)
            valid_clip_nodes.append(cnd)

    # Fallback: if clips came from a virtual/Stage-C group whose members had no explicit `ref`
    if len(valid_clip_nodes) < max(1, int(s_res.get("clip_count") or 1)):
        grp_cands_rc: list[str] = []
        if raw_op.get("group"):
            grp_cands_rc.append(str(raw_op.get("group")))
        grp_cands_rc.extend(
            _as_str_list(raw_op.get("video_targets") if "video_targets" in raw_op else raw_op.get("targets"))
        )
        for gtok_rc in grp_cands_rc:
            gnd_rc = batch.resolve_node(gtok_rc)
            if gnd_rc is not None and is_group_node(gnd_rc):
                m_vids: list[CanvasNode] = []
                for mid_rc in list(dict(gnd_rc.config or {}).get("member_node_ids") or []):
                    mnd_rc = batch.by_id.get(str(mid_rc))
                    if (
                        mnd_rc is not None
                        and mnd_rc.id not in batch.removed_node_ids
                        and mnd_rc.id not in seen_valid_clip_ids
                        and not is_group_node(mnd_rc)
                        and mnd_rc.node_type in ("video", "image")
                        and str((mnd_rc.output or {}).get("url") or "").strip()
                    ):
                        m_vids.append(mnd_rc)
                for mnd_rc in _sort_storyboard_video_nodes(m_vids, batch.all_edges, batch.removed_edge_ids):
                    seen_valid_clip_ids.add(mnd_rc.id)
                    valid_clip_nodes.append(mnd_rc)

    if len(valid_clip_nodes) < max(1, int(s_res.get("clip_count") or 1)):
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(f"#{idx + 1} export_rough_cut 失败: 部分源视频分镜节点不存在或无权访问")
        return
    card_w, card_h = _estimate_node_dimensions("video", {"ratio": rc_ratio})
    if valid_clip_nodes:
        desired_x = max(float(v.position_x) + get_node_dimensions(v)[0] for v in valid_clip_nodes) + GROUP_GUTTER
        desired_y = sum(float(v.position_y) for v in valid_clip_nodes) / len(valid_clip_nodes)
        pos_x, pos_y = _find_non_overlapping_pos(
            desired_x,
            desired_y,
            [n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
            w=card_w,
            h=card_h,
            prefer_axis="column",
        )
    else:
        pos_x, pos_y = _compute_semantic_position(
            placement="in_view",
            anchor_node=None,
            nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
            selected_ids=batch.deps.selected_node_ids,
            point_anchor=batch.deps.point_anchor,
            viewport_rect=batch.deps.viewport_rect,
            node_w=card_w,
            node_h=card_h,
        )

    if draft is not None:
        from app.services.rough_cut import build_timeline_node_config
        from app.services.timeline_spec import compute_timeline_layout

        if any(src not in batch.by_id or src in batch.removed_node_ids for src in s_res["source_ids"]):
            batch.results_lines.append(f"#{idx + 1} 草稿失败: 来源已变化，请核对画布。")
            return
        duration = compute_timeline_layout(draft).total_duration_sec
        cfg = build_timeline_node_config(
            draft,
            ratio=rc_ratio,
            resolution=rc_res,
            duration_sec=duration,
            prompt_desc=f"时间轴工程草稿（共 {rc_clip_cnt} 镜）",
        )
        node = CanvasNode(
            id=generate_id("nod"),
            canvas_id=batch.deps.canvas_id,
            node_type="video",
            status="idle",
            execution_mode="manual",
            title=cut_title if raw_op.get("title") else "分镜粗剪草稿",
            position_x=pos_x,
            position_y=pos_y,
            width=card_w,
            height=card_h,
            config=cfg,
            output={},
            summary=f"可编辑草稿 · {rc_clip_cnt} 镜 · {duration:.2f}s",
            version=1,
        )
        batch.db.add(node)
        batch.all_nodes.append(node)
        batch.by_id[node.id] = node
        batch.created_node_ids.add(node.id)
        batch.record_op_node(idx, node.id)
        alias = batch.deps.aliases.register_node(node, ref=ref_rc)
        batch.upserted_nodes[node.id] = node
        batch.touch(node.id)
        batch.new_changeset_entries.append({"kind": "create_node", "node_id": node.id, "title": node.title})
        for src in s_res["source_ids"]:
            batch.create_edge_internal(src, node.id)
        batch.results_lines.append(f"#{idx + 1} 已保存可编辑工程草稿 {alias} r1，未渲染。后续请用 edit_timeline。")
        batch.summary_tags.append("工程草稿")
        return

    stored_rc = s_res["stored"]
    rc_dur = float(s_res["duration"])
    rc_w, rc_h = int(s_res["width"]), int(s_res["height"])
    from app.services.timeline_spec import (
        normalize_timeline_spec,
        remap_timeline_node_ids,
        spec_to_storage_dict,
    )

    raw_rc_tl_dict = copy.deepcopy(dict(s_res.get("timeline_spec_dict") or {}))
    virt_map_rc_c: dict[str, str] = {}
    for v_id_k, (v_tok_k, v_op_ref_k) in dict(s_res.get("virt_ref_map") or {}).items():
        resolved_v_nd = _resolve_stage_c_media_ref(v_tok_k, v_op_ref_k)
        if resolved_v_nd is not None and resolved_v_nd.id not in batch.removed_node_ids:
            virt_map_rc_c[str(v_id_k)] = resolved_v_nd.id
    if virt_map_rc_c and raw_rc_tl_dict:
        raw_rc_tl_dict = remap_timeline_node_ids(raw_rc_tl_dict, virt_map_rc_c)

    rc_tl_spec_obj = None
    if raw_rc_tl_dict:
        try:
            norm_rc_spec, _ = normalize_timeline_spec(raw_rc_tl_dict)
            rc_tl_spec_obj = norm_rc_spec.model_copy(update={"revision": 1}, deep=True)
            raw_rc_tl_dict = spec_to_storage_dict(rc_tl_spec_obj)
        except Exception:
            raw_rc_tl_dict["revision"] = 1

    unresolved_rc_virts = _collect_unresolved_virt_ids(rc_tl_spec_obj, raw_rc_tl_dict)
    if unresolved_rc_virts:
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(f"#{idx + 1} export_rough_cut 失败: 前置临时节点未成功创建，无法写入时间轴")
        return

    cut_nid = generate_id("nod")
    prompt_desc = f"分镜粗剪合成（共 {rc_clip_cnt} 镜 · {rc_ratio}）"
    thumb_url = str(s_res.get("first_thumb") or stored_rc.public_url)
    ast = Asset(
        id=generate_id("ast"),
        canvas_id=batch.deps.canvas_id,
        media_type="video",
        storage_provider=stored_rc.provider,
        object_key=stored_rc.object_key,
        public_url=stored_rc.public_url,
        thumbnail_url=thumb_url,
        mime_type="video/mp4",
        file_size=stored_rc.size,
        meta={
            "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
            "source_node_id": cut_nid,
            "title": cut_title,
            "prompt": prompt_desc,
            "saved": False,
        },
    )
    batch.db.add(ast)

    now_iso = datetime.now(UTC).isoformat()
    dur_rounded = round(rc_dur, 1)
    base_entry = {
        "url": stored_rc.public_url,
        "thumbnail_url": thumb_url,
        "object_key": stored_rc.object_key,
        "mime_type": "video/mp4",
        "size_bytes": stored_rc.size,
        "asset_id": ast.id,
        "duration": dur_rounded,
        "ratio": rc_ratio,
        "resolution": rc_res,
        "width": rc_w,
        "height": rc_h,
    }

    if rc_tl_spec_obj is not None:
        cut_cfg = _build_timeline_node_config_compat(
            rc_tl_spec_obj,
            ratio=rc_ratio,
            resolution=rc_res,
            duration_sec=rc_dur,
            prompt_desc=prompt_desc,
        )
    else:
        badge_vid = MODALITY_BADGES["video"]
        cut_cfg = {
            "prompt": prompt_desc,
            "params": {
                "ratio": rc_ratio,
                "resolution": rc_res,
                "duration": max(4, round(rc_dur)),
            },
            "locked": False,
            "agent_name": badge_vid["name"],
            "agent_color": badge_vid["color"],
            "agent_role": badge_vid["role_label"],
            **({"timeline_spec": raw_rc_tl_dict} if raw_rc_tl_dict else {}),
        }

    ver_1_entry: dict[str, Any] = {
        "version": 1,
        "prompt": prompt_desc,
        "created_at": now_iso,
        **base_entry,
    }
    if raw_rc_tl_dict:
        ver_1_entry["timeline_spec"] = copy.deepcopy(raw_rc_tl_dict)

    cut_node = CanvasNode(
        id=cut_nid,
        canvas_id=batch.deps.canvas_id,
        node_type="video",
        title=cut_title,
        status="done",
        execution_mode="manual",
        position_x=pos_x,
        position_y=pos_y,
        width=card_w,
        height=card_h,
        config=cut_cfg,
        output={
            **base_entry,
            "active_version": 1,
            "versions": [ver_1_entry],
            "error": None,
        },
        summary=f"粗剪成片 ({rc_clip_cnt} 镜 · {rc_ratio} · {dur_rounded}s)",
        version=1,
    )
    batch.db.add(cut_node)

    batch.all_nodes.append(cut_node)
    batch.by_id[cut_node.id] = cut_node
    batch.created_node_ids.add(cut_node.id)
    batch.record_op_node(idx, cut_node.id)
    al = batch.deps.aliases.register_node(cut_node, ref=ref_rc)
    if ref_rc:
        batch.deps.aliases.bind_ref(ref_rc, cut_node.id)
    batch.upserted_nodes[cut_node.id] = cut_node
    batch.touch(cut_node.id)
    batch.new_changeset_entries.append(
        {
            "kind": "create_asset",
            "asset_id": ast.id,
            "linked_node_id": cut_node.id,
            "created_storage_object": True,
        }
    )
    batch.new_changeset_entries.append({"kind": "create_node", "node_id": cut_node.id, "title": cut_node.title})

    src_edge_ids = [v.id for v in valid_clip_nodes]
    for extra_key, extra_op_key in (
        ("aud_node_id", "aud_op_ref"),
        ("bgm_node_id", "bgm_op_ref"),
        ("sub_node_id", "sub_op_ref"),
    ):
        ex_nd = _resolve_stage_c_media_ref(s_res.get(extra_key), s_res.get(extra_op_key))
        if ex_nd is not None and ex_nd.id not in batch.removed_node_ids and ex_nd.id not in src_edge_ids:
            src_edge_ids.append(ex_nd.id)
    for sfx_tok_c, sfx_op_ref_c in list(s_res.get("sfx_stage_c_refs") or []):
        sfx_nd_c = _resolve_stage_c_media_ref(sfx_tok_c, sfx_op_ref_c)
        if sfx_nd_c is not None and sfx_nd_c.id not in batch.removed_node_ids and sfx_nd_c.id not in src_edge_ids:
            src_edge_ids.append(sfx_nd_c.id)
    for src_id in src_edge_ids:
        batch.create_edge_internal(src_id, cut_node.id)

    from app.services.timeline_spec import subtitle_preset_display_color

    rc_msg_lines = [
        f"#{idx + 1} 已合成粗剪成片 {al}「{cut_title}」（{rc_clip_cnt} 镜 · {rc_ratio} · {rc_dur}s · 成片时间轴 r1）"
    ]
    clip_titles_rc = [
        f"{'图片' if c_nd.node_type == 'image' else '视频'}「{c_nd.title}」" for c_nd in valid_clip_nodes[:12]
    ]
    if len(valid_clip_nodes) > 12:
        clip_titles_rc.append(f"等共 {len(valid_clip_nodes)} 项")
    if clip_titles_rc:
        rc_msg_lines.append("  画面轨道：" + _escape_external_content(" -> ".join(clip_titles_rc)))
    if rc_tl_spec_obj is not None and rc_tl_spec_obj.subtitle and rc_tl_spec_obj.subtitle.enabled:
        sub_preset_rc = rc_tl_spec_obj.subtitle.style_preset
        sub_color_rc = subtitle_preset_display_color(sub_preset_rc)
        rc_msg_lines.append(
            f"  字幕样式：{sub_preset_rc}（实际视觉色值：{sub_color_rc}，"
            f"共 {len(rc_tl_spec_obj.subtitle.cues)} 条字幕）"
        )
    if isinstance(s_res.get("qc"), dict) and s_res["qc"]:
        rc_msg_lines.append("  " + _format_timeline_qc_for_agent(s_res["qc"]))
    rc_warns_c = [str(w) for w in list(s_res.get("rc_warnings") or []) if str(w).strip()]
    if rc_warns_c:
        rc_msg_lines.append("  ⚠️ 注意：" + _escape_external_content("；".join(rc_warns_c)))
    batch.results_lines.append("\n".join(rc_msg_lines))
    batch.summary_tags.append("合成粗剪成片")


async def dispatch_video_breakdown(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    from app.services.video_breakdown import (
        VideoBreakdownApplyRequest,
        VideoBreakdownShotApplyItem,
        apply_video_breakdown_to_canvas,
    )

    s_res = batch.staged_media.get(idx)
    if not s_res or not s_res.get("ok"):
        err_msg = (s_res or {}).get("error") or "分镜拉片预处理失败"
        tag = "拒绝" if (s_res or {}).get("refused") else "失败"
        batch.results_lines.append(f"#{idx + 1} video_breakdown {tag}: {err_msg}")
        return

    target = batch.resolve_node(str(raw_op.get("target") or ""))
    if target is None or is_group_node(target) or target.node_type != "video":
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(f"#{idx + 1} video_breakdown 失败: 目标视频节点不存在")
        return

    eff_uid_vb_c = str(batch.deps.requester_user_id or batch.canvas.user_id or "")
    apply_shots: list[VideoBreakdownShotApplyItem] = []
    for st_item in list(s_res.get("staged_shots") or []):
        stored_img = st_item["stored_img"]
        stored_thumb = st_item["stored_thumb"]
        s_idx = int(st_item["index"])
        s_title = str(st_item["title"])
        ast = Asset(
            id=generate_id("ast"),
            canvas_id=batch.deps.canvas_id,
            media_type="image",
            storage_provider=stored_img.provider,
            object_key=stored_img.object_key,
            public_url=stored_img.public_url,
            thumbnail_url=stored_thumb.public_url,
            mime_type="image/jpeg",
            file_size=stored_img.size,
            meta={
                "user_id": eff_uid_vb_c,
                "source_node_id": target.id,
                "title": f"镜{s_idx:02d} · {s_title} (原片首帧)",
                "saved": False,
            },
        )
        batch.db.add(ast)
        vb_obj_keys = [stored_img.object_key]
        if stored_thumb.object_key and stored_thumb.object_key != stored_img.object_key:
            vb_obj_keys.append(stored_thumb.object_key)
        batch.new_changeset_entries.append(
            {
                "kind": "create_asset",
                "asset_id": ast.id,
                "linked_node_id": None,
                "created_storage_object": True,
                "created_object_keys": vb_obj_keys,
            }
        )
        apply_shots.append(
            VideoBreakdownShotApplyItem(
                index=s_idx,
                title=s_title,
                start_sec=float(st_item["start_sec"]),
                end_sec=float(st_item["end_sec"]),
                first_frame_url=stored_img.public_url,
                thumbnail_url=stored_thumb.public_url,
                first_frame_object_key=stored_img.object_key,
                first_frame_asset_id=ast.id,
                shot_scale=st_item["shot_scale"],
                camera_angle=st_item["camera_angle"],
                camera_movement=st_item["camera_movement"],
                action_desc=st_item["action_desc"],
                audio_dialogue=st_item["audio_dialogue"],
                image_prompt=st_item["image_prompt"],
                video_prompt=st_item["video_prompt"],
            )
        )

    def _flag_bool(val: Any, default: bool) -> bool:
        if val is None:
            return default
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() not in ("false", "0", "no", "off", "")
        return bool(val)

    inc_rep = _flag_bool(raw_op.get("include_replication_skeleton"), True)
    inc_sum = _flag_bool(raw_op.get("include_summary_card"), True)
    conn_orig = _flag_bool(raw_op.get("connect_original_frame_to_replica"), False)
    grp_title_vb = str(raw_op.get("group_title") or "").strip()[:160] or None
    ref_vb = str(raw_op.get("ref") or "").strip() or None

    orm_out = await apply_video_breakdown_to_canvas(
        db=batch.db,
        node=target,
        requester_user_id=eff_uid_vb_c,
        payload=VideoBreakdownApplyRequest(
            group_title=grp_title_vb,
            include_summary_card=inc_sum,
            include_replication_skeleton=inc_rep,
            connect_original_frame_to_replica=conn_orig,
            extract_shot_clips=False,
            aspect_ratio=str(s_res.get("aspect_ratio") or "16:9"),
            summary=s_res.get("summary"),
            shots=apply_shots,
        ),
        storage=batch.deps.storage,
        publish_sse=False,
        commit=False,
        existing_nodes_override=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
        return_orm=True,
    )

    vb_grp: CanvasNode = orm_out["group_node"]
    vb_members: list[CanvasNode] = list(orm_out["member_nodes"])
    vb_edges: list[CanvasEdge] = list(orm_out["orm_edges"])

    for m_nd in vb_members:
        batch.all_nodes.append(m_nd)
        batch.by_id[m_nd.id] = m_nd
        batch.deps.aliases.register_node(m_nd)
        batch.upserted_nodes[m_nd.id] = m_nd
        batch.touch(m_nd.id)
        batch.new_changeset_entries.append({"kind": "create_node", "node_id": m_nd.id, "title": m_nd.title})

    batch.all_nodes.append(vb_grp)
    batch.by_id[vb_grp.id] = vb_grp
    al_vb_grp = batch.deps.aliases.register_node(vb_grp, ref=ref_vb)
    if ref_vb:
        batch.deps.aliases.bind_ref(ref_vb, vb_grp.id)
    batch.upserted_nodes[vb_grp.id] = vb_grp
    batch.touch(vb_grp.id)
    batch.new_changeset_entries.append({"kind": "create_group", "node_id": vb_grp.id, "title": vb_grp.title})

    for ed_vb in vb_edges:
        batch.all_edges.append(ed_vb)
        batch.edge_by_id[ed_vb.id] = ed_vb
        batch.upserted_edges[ed_vb.id] = ed_vb
        batch.new_changeset_entries.append({"kind": "create_edge", "edge_id": ed_vb.id})

    rep_aliases = [batch.deps.aliases.alias_of(m.id) for m in vb_members if m.status == "idle"]
    rep_note = f"，待生成复刻骨架：{', '.join(rep_aliases)}" if rep_aliases else ""
    batch.results_lines.append(
        f"#{idx + 1} 已完成视频分镜拉片并铺入分组 {al_vb_grp}「{vb_grp.title}」"
        f"（共 {len(apply_shots)} 镜 · 画幅 {s_res.get('aspect_ratio')}{rep_note}）"
    )
    batch.summary_tags.append("视频分镜拉片")


async def dispatch_edit_timeline(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    from app.services.timeline_spec import (
        bump_revision,
        collect_timeline_media_refs,
        compute_timeline_layout,
        normalize_timeline_spec,
        remap_timeline_node_ids,
        spec_to_storage_dict,
        summarize_timeline_for_agent,
        validate_media_refs,
    )

    s_res = batch.staged_media.get(idx)
    if not s_res or not s_res.get("ok"):
        err_msg = (s_res or {}).get("error") or "时间轴编辑预处理失败"
        tag = "拒绝" if (s_res or {}).get("refused") else "失败"
        batch.results_lines.append(f"#{idx + 1} edit_timeline {tag}: {err_msg}")
        return

    raw_tgt_tok = str(raw_op.get("target") or "").strip()
    target = batch.resolve_node(raw_tgt_tok)
    if target is None and raw_tgt_tok.startswith("@"):
        target = batch.resolve_node(raw_tgt_tok.lstrip("@").strip())
    if target is None and s_res.get("target_op_ref") is not None:
        src_op_i, src_sub_i = s_res["target_op_ref"]
        created_ids_i = batch.created_ids_by_op.get(src_op_i) or []
        if 0 <= src_sub_i < len(created_ids_i):
            cand_nid = created_ids_i[src_sub_i]
            if cand_nid not in batch.removed_node_ids:
                target = batch.by_id.get(cand_nid)

    if target is None or is_group_node(target) or target.node_type != "video":
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        hint = _format_missing_node_hint(
            raw_tgt_tok,
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=False,
        )
        batch.results_lines.append(f"#{idx + 1} edit_timeline 失败: 未找到目标成片视频节点{hint}")
        return

    err_w_c = await _check_node_writable(target, batch.deps)
    if err_w_c:
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(f"#{idx + 1} edit_timeline 拒绝: {err_w_c}")
        return

    live_tl_raw = (target.config or {}).get("timeline_spec")
    if not isinstance(live_tl_raw, dict):
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(
            f"#{idx + 1} edit_timeline 失败: 目标节点缺少 timeline_spec；新建成片请使用 export_rough_cut"
        )
        return

    try:
        live_tl_spec, _ = normalize_timeline_spec(live_tl_raw)
    except ValueError as exc:
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(f"#{idx + 1} edit_timeline 失败: 原时间轴数据异常（{exc}）")
        return

    exp_rev_c = s_res.get("expected_revision")
    if exp_rev_c is not None and int(live_tl_spec.revision) != int(exp_rev_c):
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(
            f"#{idx + 1} edit_timeline 失败: 时间轴版本冲突"
            f"（expected_revision={exp_rev_c}，当前为 r{live_tl_spec.revision}），"
            '请先调用 inspect(detail="timeline") 读取最新时间轴'
        )
        return

    def _resolve_tl_virt_ref(tok_v: str | None, op_ref_v: tuple[int, int] | None) -> CanvasNode | None:
        tok_clean = str(tok_v or "").strip()
        nd_v: CanvasNode | None = None
        if tok_clean:
            nd_v = (
                batch.by_id.get(tok_clean)
                if (tok_clean in batch.by_id and tok_clean not in batch.removed_node_ids)
                else batch.resolve_node(tok_clean)
            )
        if nd_v is None and op_ref_v is not None:
            s_op_i, s_sub_i = op_ref_v
            c_ids = batch.created_ids_by_op.get(s_op_i) or []
            if 0 <= s_sub_i < len(c_ids):
                c_nid = c_ids[s_sub_i]
                if c_nid not in batch.removed_node_ids:
                    nd_v = batch.by_id.get(c_nid)
        return nd_v

    eff_tl_spec = s_res["spec"]
    id_remap_c: dict[str, str] = {}
    for orig_k, sim_k in dict(s_res.get("resolved_nid_remap") or {}).items():
        if sim_k in batch.by_id and sim_k not in batch.removed_node_ids:
            id_remap_c[str(orig_k)] = str(sim_k)
    for v_id_k, (v_tok_k, v_op_ref_k) in dict(s_res.get("virt_ref_map") or {}).items():
        resolved_v_nd = _resolve_tl_virt_ref(v_tok_k, v_op_ref_k)
        if resolved_v_nd is not None and resolved_v_nd.id not in batch.removed_node_ids:
            id_remap_c[str(v_id_k)] = resolved_v_nd.id
    if id_remap_c:
        remapped_d = remap_timeline_node_ids(spec_to_storage_dict(eff_tl_spec), id_remap_c)
        eff_tl_spec, _ = normalize_timeline_spec(remapped_d)

    from app.agents.execution_scope import current_scope
    from app.agents.ops.timeline_scope import verify_timeline_scope

    try:
        verify_timeline_scope(
            current_scope(batch.deps),
            target.id,
            live_tl_spec,
            eff_tl_spec,
            render_only=bool(s_res.get("rendered")) and not (raw_op.get("timeline_ops") or raw_op.get("ops")),
        )
    except ValueError as exc:
        batch.unused_stage_b_keys.extend(s_res.get("uploaded_keys") or [])
        batch.results_lines.append(f"#{idx + 1} edit_timeline 拒绝: {exc}")
        return
    unresolved_tl_virts = _collect_unresolved_virt_ids(eff_tl_spec)
    if unresolved_tl_virts:
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(f"#{idx + 1} edit_timeline 失败: 前置临时节点未成功创建，无法写入时间轴")
        return

    change_summary_tl = list(s_res.get("change_summary") or [])
    warnings_tl = list(s_res.get("warnings") or [])
    is_rendered_tl = bool(s_res.get("rendered"))
    quality_tl_c = str(s_res.get("quality") or "final")
    raw_base_rev_c = s_res.get("base_revision")
    base_rev_c = (
        int(raw_base_rev_c)
        if isinstance(raw_base_rev_c, (int, float)) and not isinstance(raw_base_rev_c, bool)
        else None
    )
    base_rev_mismatch = base_rev_c is not None and int(live_tl_spec.revision) != base_rev_c

    if not is_rendered_tl and base_rev_mismatch:
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(
            f"#{idx + 1} edit_timeline 失败: 时间轴版本冲突"
            f"（基于 r{base_rev_c}，当前为 r{live_tl_spec.revision}），"
            '请先调用 inspect(detail="timeline") 读取最新时间轴'
        )
        return

    before_snap_tl = copy.deepcopy(_node_snapshot(target))
    before_out_tl = copy.deepcopy(dict(target.output or {}))
    before_ver_tl = int(target.version or 1)
    target_mutated_tl = False

    if is_rendered_tl and quality_tl_c == "proxy":
        stored_proxy = s_res["stored"]
        if stored_proxy.object_key:
            batch.deferred_preview_zadd_keys.append(str(stored_proxy.object_key))
        if base_rev_mismatch:
            warnings_tl.append(
                f"480P 代理预览基于 r{base_rev_c} 生成，当前草稿（r{live_tl_spec.revision}）已被更新，未覆盖当前草稿"
            )
            persisted_spec_for_summary = live_tl_spec
        else:
            if raw_op.get("title") is not None and str(raw_op["title"]).strip():
                target.title = str(raw_op["title"]).strip()[:200]
            bumped_tl_spec = bump_revision(
                eff_tl_spec.model_copy(update={"revision": int(live_tl_spec.revision)}, deep=True)
            )
            cfg_tl = copy.deepcopy(dict(target.config or {}))
            cfg_tl["timeline_spec"] = spec_to_storage_dict(bumped_tl_spec)
            target.config = cfg_tl
            flag_modified(target, "config")
            persisted_spec_for_summary = bumped_tl_spec
            target_mutated_tl = True
            batch.new_changeset_entries.append(
                {
                    "kind": "update_node",
                    "node_id": target.id,
                    "title": target.title,
                    "before": before_snap_tl,
                    "after": copy.deepcopy(_node_snapshot(target)),
                    "bumped_media_version": False,
                }
            )
    elif is_rendered_tl:
        if raw_op.get("title") is not None and str(raw_op["title"]).strip():
            target.title = str(raw_op["title"]).strip()[:200]
        target_mutated_tl = True
        stored_tl_c = s_res["stored"]
        tl_dur_c = float(s_res["duration"])
        tl_w_c = int(s_res["width"])
        tl_h_c = int(s_res["height"])
        tl_ratio_c = str(s_res["ratio"])
        tl_res_c = str(eff_tl_spec.resolution)
        tl_clip_cnt_c = len(eff_tl_spec.video_clips)
        prompt_desc_tl = f"时间轴精剪成片（共 {tl_clip_cnt_c} 镜 · {tl_ratio_c}）"
        thumb_tl_c = str(s_res.get("first_thumb") or stored_tl_c.public_url)
        ast_tl = Asset(
            id=generate_id("ast"),
            canvas_id=batch.deps.canvas_id,
            media_type="video",
            storage_provider=stored_tl_c.provider,
            object_key=stored_tl_c.object_key,
            public_url=stored_tl_c.public_url,
            thumbnail_url=thumb_tl_c,
            mime_type="video/mp4",
            file_size=stored_tl_c.size,
            meta={
                "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                "source_node_id": target.id,
                "title": target.title,
                "prompt": prompt_desc_tl,
                "saved": False,
            },
        )
        batch.db.add(ast_tl)

        dur_rounded_tl = round(tl_dur_c, 1)
        tl_entry = {
            "url": stored_tl_c.public_url,
            "thumbnail_url": thumb_tl_c,
            "object_key": stored_tl_c.object_key,
            "mime_type": "video/mp4",
            "size_bytes": stored_tl_c.size,
            "asset_id": ast_tl.id,
            "duration": dur_rounded_tl,
            "ratio": tl_ratio_c,
            "resolution": tl_res_c,
            "width": tl_w_c,
            "height": tl_h_c,
        }
        base_rev_c = int(s_res.get("base_revision", live_tl_spec.revision))
        overwritten_tl = _apply_timeline_render_version_compat(
            target,
            entry=tl_entry,
            spec=eff_tl_spec.model_copy(update={"revision": base_rev_c}, deep=True),
            base_revision=base_rev_c,
            prompt_desc=prompt_desc_tl,
        )
        target.summary = f"成片工程 ({tl_clip_cnt_c} 镜 · {tl_ratio_c} · {dur_rounded_tl}s)"
        card_w_tl, card_h_tl = _estimate_node_dimensions("video", {"ratio": tl_ratio_c})
        target.width = card_w_tl
        target.height = card_h_tl
        if not overwritten_tl:
            warnings_tl.append(
                f"成片基于 r{base_rev_c} 生成并已追加新版本，当前草稿（r{live_tl_spec.revision}）未被覆盖"
            )
        after_tl_raw = (target.config or {}).get("timeline_spec")
        persisted_spec_for_summary = (
            normalize_timeline_spec(after_tl_raw)[0] if isinstance(after_tl_raw, dict) else eff_tl_spec
        )
        batch.new_changeset_entries.append(
            {
                "kind": "create_asset",
                "asset_id": ast_tl.id,
                "linked_node_id": target.id,
                "created_storage_object": True,
            }
        )
        batch.new_changeset_entries.append(
            {
                "kind": "update_node",
                "node_id": target.id,
                "title": target.title,
                "before": before_snap_tl,
                "after": copy.deepcopy(_node_snapshot(target)),
                "before_output": before_out_tl,
                "before_version": before_ver_tl,
                "bumped_media_version": True,
            }
        )
    else:
        if raw_op.get("title") is not None and str(raw_op["title"]).strip():
            target.title = str(raw_op["title"]).strip()[:200]
        target_mutated_tl = True
        bumped_tl_spec = bump_revision(
            eff_tl_spec.model_copy(update={"revision": int(live_tl_spec.revision)}, deep=True)
        )
        cfg_tl = copy.deepcopy(dict(target.config or {}))
        cfg_tl["timeline_spec"] = spec_to_storage_dict(bumped_tl_spec)
        target.config = cfg_tl
        flag_modified(target, "config")
        if target.status == "idle" and not str((target.output or {}).get("url") or "").strip():
            tl_lay = compute_timeline_layout(bumped_tl_spec)
            target.summary = (
                f"时间轴草稿 r{bumped_tl_spec.revision} "
                f"({len(bumped_tl_spec.video_clips)} 镜 · {tl_lay.total_duration_sec:.1f}s)"
            )
        persisted_spec_for_summary = bumped_tl_spec
        batch.new_changeset_entries.append(
            {
                "kind": "update_node",
                "node_id": target.id,
                "title": target.title,
                "before": before_snap_tl,
                "after": copy.deepcopy(_node_snapshot(target)),
                "bumped_media_version": False,
            }
        )

    # Ensure incoming edges from any NEWLY referenced canvas nodes added on the timeline
    before_ref_nids: set[str] = {
        mref_b.node_id for mref_b in collect_timeline_media_refs(live_tl_spec) if mref_b.node_id
    }
    if live_tl_spec.subtitle and live_tl_spec.subtitle.source_node_id:
        before_ref_nids.add(live_tl_spec.subtitle.source_node_id)
    if id_remap_c:
        before_ref_nids |= {id_remap_c.get(nid, nid) for nid in before_ref_nids}

    edge_ref_nids: list[str] = []
    for mref_c in collect_timeline_media_refs(persisted_spec_for_summary):
        if (
            mref_c.node_id
            and mref_c.node_id not in before_ref_nids
            and mref_c.node_id in batch.by_id
            and mref_c.node_id not in batch.removed_node_ids
            and mref_c.node_id != target.id
            and mref_c.node_id not in edge_ref_nids
        ):
            edge_ref_nids.append(mref_c.node_id)
    if persisted_spec_for_summary.subtitle and persisted_spec_for_summary.subtitle.source_node_id:
        sub_src_c = persisted_spec_for_summary.subtitle.source_node_id
        if (
            sub_src_c not in before_ref_nids
            and sub_src_c in batch.by_id
            and sub_src_c not in batch.removed_node_ids
            and sub_src_c != target.id
            and sub_src_c not in edge_ref_nids
        ):
            edge_ref_nids.append(sub_src_c)
    for ref_src_nid in edge_ref_nids:
        batch.create_edge_internal(ref_src_nid, target.id)

    if target_mutated_tl:
        batch.upserted_nodes[target.id] = target
    batch.record_op_node(idx, target.id)
    batch.touch(target.id)
    al_tl = batch.deps.aliases.alias_of(target.id)

    live_refs_map_c: dict[str, Any] = {}
    for mref_c in collect_timeline_media_refs(persisted_spec_for_summary):
        if mref_c.node_id:
            ref_nd_c = batch.by_id.get(mref_c.node_id)
            if ref_nd_c is None:
                ref_nd_c = batch.resolve_node(mref_c.node_id)
            if ref_nd_c is not None and ref_nd_c.id not in batch.removed_node_ids:
                live_refs_map_c[mref_c.node_id] = _orm_node_to_media_ref_info(ref_nd_c)
    live_report_c = validate_media_refs(persisted_spec_for_summary, live_refs_map_c)
    combined_warns_c = list(dict.fromkeys([*warnings_tl, *live_report_c.warnings]))

    if is_rendered_tl and quality_tl_c == "proxy":
        if base_rev_mismatch:
            head_line = (
                f"#{idx + 1} 已生成 480p 代理预览 {al_tl}「{target.title}」"
                f"（预览基于 r{base_rev_c} · 当前草稿 r{persisted_spec_for_summary.revision} · "
                f"预览链接: {s_res['stored'].public_url}）"
            )
        else:
            head_line = (
                f"#{idx + 1} 已更新并生成 480p 代理预览 {al_tl}「{target.title}」"
                f"（r{persisted_spec_for_summary.revision} · 预览链接: {s_res['stored'].public_url}）"
            )
    elif is_rendered_tl:
        head_line = (
            f"#{idx + 1} 已更新并渲染成片时间轴 {al_tl}「{target.title}」"
            f"（v{target.version} · r{base_rev_c if base_rev_mismatch else persisted_spec_for_summary.revision}"
            f" · {s_res['duration']}s）"
        )
    else:
        head_line = (
            f"#{idx + 1} 已更新时间轴草稿 {al_tl}「{target.title}」"
            f"（r{persisted_spec_for_summary.revision}，未触发重渲染）"
        )

    from app.services.timeline_spec import subtitle_preset_display_color

    tl_out_lines = [head_line]
    v_clip_labels_c: list[str] = []
    for vc_it in persisted_spec_for_summary.video_clips[:12]:
        vc_ref_nd = batch.by_id.get(vc_it.node_id)
        vc_title_disp = (vc_ref_nd.title if vc_ref_nd is not None else "") or vc_it.title or vc_it.node_id
        vc_kind_lbl = "图片" if vc_it.media_type == "image" else "视频"
        vc_motion_lbl = f"·动效:{vc_it.motion}" if vc_it.media_type == "image" else ""
        v_clip_labels_c.append(f"{vc_it.clip_id}({vc_kind_lbl}「{vc_title_disp}」{vc_motion_lbl})")
    if len(persisted_spec_for_summary.video_clips) > 12:
        v_clip_labels_c.append(f"等共 {len(persisted_spec_for_summary.video_clips)} 项")
    if v_clip_labels_c:
        tl_out_lines.append("  画面轨道：" + _escape_external_content(" -> ".join(v_clip_labels_c)))
    if persisted_spec_for_summary.subtitle and persisted_spec_for_summary.subtitle.enabled:
        sub_preset_tl = persisted_spec_for_summary.subtitle.style_preset
        sub_color_tl = subtitle_preset_display_color(sub_preset_tl)
        tl_out_lines.append(
            f"  字幕样式：{sub_preset_tl}（实际视觉色值：{sub_color_tl}，"
            f"共 {len(persisted_spec_for_summary.subtitle.cues)} 条字幕）"
        )
    if (
        persisted_spec_for_summary.subtitle
        and persisted_spec_for_summary.subtitle.enabled
        and persisted_spec_for_summary.subtitle.cues
    ):
        tl_out_lines.append("  独立字幕可从分镜剪辑台下载 SRT，无需重渲染。")
    if change_summary_tl:
        tl_out_lines.append("  变更摘要：" + _escape_external_content("；".join(change_summary_tl)))
    if combined_warns_c:
        tl_out_lines.append("  ⚠️ 告警：" + _escape_external_content("；".join(combined_warns_c)))
    if is_rendered_tl and isinstance(s_res.get("qc"), dict):
        qc_line = _format_timeline_qc_for_agent(s_res["qc"], live_report_c)
        if qc_line:
            tl_out_lines.append("  " + _escape_external_content(qc_line))
    tl_table = _escape_external_content(summarize_timeline_for_agent(persisted_spec_for_summary, report=live_report_c))
    tl_out_lines.append("\n".join("  " + ln for ln in tl_table.splitlines()))
    batch.results_lines.append("\n".join(tl_out_lines))
    batch.summary_tags.append("时间轴渲染" if is_rendered_tl else "编辑时间轴")
