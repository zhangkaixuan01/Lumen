"""Transactional canvas operations: image edits. The caller owns commit and publication."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.model_policy import enforce_economy_tier_model_guard
from app.agents.model_selection import resolve_smart_default_node_model
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import (
    _format_missing_node_hint,
    _is_node_upload_sourced,
    _resolve_split_grid_refs,
    _stamp_upload_provenance,
)
from app.agents.ops.event_snapshots import _node_snapshot
from app.agents.ops.ops_catalog import (
    IMAGE_STUDIO_PROMPT_MODES,
)
from app.agents.ops.serializers import MODALITY_BADGES, _check_node_writable
from app.agents.ops.spatial import (
    GAP_X,
    GAP_Y,
    GROUP_GUTTER,
    GROUP_PAD_BOTTOM,
    GROUP_PAD_TOP,
    GROUP_PAD_X,
    _compute_semantic_position,
    _estimate_node_dimensions,
    _find_containing_group,
    _find_non_overlapping_pos,
    _infer_ratio_bucket,
    _recompute_group_bounds,
    get_node_dimensions,
)
from app.agents.ops.studio_prompts import _build_image_studio_prompt_spec
from app.core.canvas_values import _as_str_list, _safe_int
from app.core.model_catalog import normalize_node_model_spec
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasNode


def dispatch_image_studio_prompt(batch: BatchContext, idx: int, raw_op: dict[str, Any], op_name: str) -> None:
    if op_name == "image_studio_prompt":
        eff_ps_mode = str(raw_op.get("mode") or "multi_angle").strip().lower()
    elif op_name == "image_process":
        eff_ps_mode = str((batch.staged_media.get(idx) or {}).get("mode") or "multi_angle").strip().lower()
    else:
        eff_ps_mode = op_name
    if eff_ps_mode not in IMAGE_STUDIO_PROMPT_MODES:
        batch.results_lines.append(
            f"#{idx + 1} {op_name} 失败: 不支持的图像工坊提示模式 {eff_ps_mode}，"
            f"合法模式为: {', '.join(sorted(IMAGE_STUDIO_PROMPT_MODES))}"
        )
        return
    target = batch.resolve_node(str(raw_op.get("target") or ""))
    if target is None or is_group_node(target) or target.node_type != "image":
        hint = _format_missing_node_hint(
            raw_op.get("target"),
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=False,
        )
        batch.results_lines.append(f"#{idx + 1} {op_name} 失败: 未找到目标图片节点{hint}")
        return

    studio_title, studio_prompt, studio_params = _build_image_studio_prompt_spec(eff_ps_mode, target, raw_op)
    ref_ps = str(raw_op.get("ref") or "").strip() or None
    placement_ps = str(raw_op.get("placement") or "right_of").strip().lower()

    raw_ps_m = raw_op.get("model")
    ps_model, ps_m_err = normalize_node_model_spec("image", raw_ps_m)
    if ps_m_err is not None:
        batch.results_lines.append(f"#{idx + 1} {op_name} 失败: {ps_m_err}")
        return
    ps_is_auto = False
    _m_set_ps = getattr(getattr(batch.deps, "models", None), "settings", None)
    if eff_ps_mode == "cutout":
        if (
            not batch.deps.allow_sandbox
            and _m_set_ps is not None
            and not bool(getattr(_m_set_ps, "volcengine_ark_api_key", ""))
        ):
            batch.results_lines.append(
                f"#{idx + 1} {op_name} 失败: 透明抠图（cutout）依赖火山方舟 Seedream 5.5 "
                "专属透明通道能力，当前未配置火山方舟 API Key；"
                "请提示用户在「个人设置 → 模型服务配置」中补充火山方舟 Key"
            )
            return
        # Seedream 5.0 Pro/Flash do NOT support RGB cutout; always route cutout to Seedream 5.5!
        ps_model = "volcengine:doubao-seedream-5-5-261028"
        ps_is_auto = False
    if ps_model is not None and eff_ps_mode != "cutout":
        ps_model, ps_guarded = enforce_economy_tier_model_guard(
            "image",
            ps_model,
            media_tier=getattr(batch.deps, "media_tier", "auto"),
            user_text=batch.deps.latest_user_text or batch.deps.goal,
            params=studio_params,
            prompt=studio_prompt,
        )
        if ps_guarded:
            ps_is_auto = True
    if ps_model is None:
        ps_model = resolve_smart_default_node_model(
            "image",
            media_tier=getattr(batch.deps, "media_tier", "auto"),
            user_text=batch.deps.latest_user_text or batch.deps.goal,
            title=studio_title,
            prompt=studio_prompt,
            params=studio_params,
            upstream_image_ref_count=1,
            has_explicit_characters=bool(getattr(batch.deps, "explicit_character_ids", None)),
            is_refining_existing_output=True,
            remaining_budget_cny=batch.deps.cost.remaining_cny,
            dashscope_enabled=(
                bool(_m_set_ps.dashscope_api_key and _m_set_ps.dashscope_base_url) if _m_set_ps is not None else None
            ),
            dashscope_audio_enabled=(bool(_m_set_ps.dashscope_api_key) if _m_set_ps is not None else None),
            dashscope_key_enabled=bool(_m_set_ps and _m_set_ps.dashscope_api_key),
            ark_enabled=(bool(_m_set_ps.volcengine_ark_api_key) if _m_set_ps is not None else None),
            minimax_enabled=bool(_m_set_ps and getattr(_m_set_ps, "minimax_api_key", "")),
            kling_enabled=bool(
                _m_set_ps
                and (
                    getattr(_m_set_ps, "kling_api_key", "")
                    or (getattr(_m_set_ps, "kling_access_key", "") and getattr(_m_set_ps, "kling_secret_key", ""))
                )
            ),
        )
        ps_is_auto = True

    # Studio image edits inherit source image aspect ratio and never get hijacked by global bible ratio
    ps_w, ps_h = _estimate_node_dimensions(
        "image",
        studio_params,
        default_ratio="16:9" if eff_ps_mode == "outpaint" else None,
    )
    px_ps, py_ps = _compute_semantic_position(
        placement=placement_ps,
        anchor_node=target,
        nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
        selected_ids=[],
        point_anchor=None,
        viewport_rect=batch.deps.viewport_rect,
        node_w=ps_w,
        node_h=ps_h,
    )
    badge_img = MODALITY_BADGES["image"]
    ps_cfg: dict[str, Any] = {
        "prompt": studio_prompt,
        "params": studio_params,
        "model": ps_model,
        "locked": False,
        "agent_name": badge_img["name"],
        "agent_color": badge_img["color"],
        "agent_role": badge_img["role_label"],
    }
    if ps_is_auto:
        ps_cfg["model_source"] = "auto"

    ps_nd = CanvasNode(
        id=generate_id("nod"),
        canvas_id=batch.deps.canvas_id,
        node_type="image",
        title=studio_title,
        status="idle",
        execution_mode="agent",
        position_x=px_ps,
        position_y=py_ps,
        width=ps_w,
        height=ps_h,
        config=ps_cfg,
        output={},
        summary="",
        version=1,
    )
    batch.db.add(ps_nd)
    batch.all_nodes.append(ps_nd)
    batch.by_id[ps_nd.id] = ps_nd
    batch.created_node_ids.add(ps_nd.id)
    batch.record_op_node(idx, ps_nd.id)
    al_ps = batch.deps.aliases.register_node(ps_nd, ref=ref_ps)
    if ref_ps:
        batch.deps.aliases.bind_ref(ref_ps, ps_nd.id)
    batch.upserted_nodes[ps_nd.id] = ps_nd
    batch.touch(ps_nd.id)
    batch.create_edge_internal(target.id, ps_nd.id, edge_meta={"slot": "reference"})
    batch.auto_enroll_derived_node(target, ps_nd, placement_ps)
    batch.new_changeset_entries.append({"kind": "create_node", "node_id": ps_nd.id, "title": ps_nd.title})
    mode_cn = {
        "multi_angle": "多角度重拍",
        "relight": "AI 重打光",
        "erase": "智能擦除",
        "cutout": "透明抠图",
        "outpaint": "智能扩图",
    }.get(eff_ps_mode, eff_ps_mode)
    batch.results_lines.append(
        f"#{idx + 1} 已创建图像工坊[{mode_cn}]节点 {al_ps}「{studio_title}」"
        f"并关联原图参考线（可立即调用 generate(target='{al_ps}') 执行生成）"
    )
    batch.summary_tags.append(mode_cn)


async def dispatch_image_process(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    from app.services.image_studio import parse_grid_spec

    s_res = batch.staged_media.get(idx)
    if not s_res or not s_res.get("ok"):
        err_msg = (s_res or {}).get("error") or "图像工坊预处理失败"
        tag = "拒绝" if (s_res or {}).get("refused") else "失败"
        batch.results_lines.append(f"#{idx + 1} image_process {tag}: {err_msg}")
        return

    target = batch.resolve_node(str(raw_op.get("target") or ""))
    if target is None or is_group_node(target) or target.node_type != "image":
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        batch.results_lines.append(f"#{idx + 1} image_process 失败: 目标图片节点不存在")
        return

    im_mode = str(s_res["mode"])
    tiles = list(s_res["tiles"])
    ref_ip = str(raw_op.get("ref") or "").strip() or None
    refs_ip = _as_str_list(raw_op.get("refs"))
    group_ref_ip = str(raw_op.get("group_ref") or "").strip() or None
    save_new_ip = bool(s_res["save_as_new"])
    src_is_uploaded_ip = _is_node_upload_sourced(target)

    if im_mode == "split_grid":
        tile_refs_c, eff_group_ref_c = _resolve_split_grid_refs(ref_ip, refs_ip, group_ref_ip)
        rows_g, cols_g = parse_grid_spec(str(s_res["grid"]))
        t0_ratio = _infer_ratio_bucket(tiles[0]["width"], tiles[0]["height"])
        tile_cw, tile_ch = _estimate_node_dimensions("image", {"ratio": t0_ratio})
        grid_span_w = cols_g * tile_cw + max(0, cols_g - 1) * GAP_X + GROUP_PAD_X * 2
        grid_span_h = rows_g * tile_ch + max(0, rows_g - 1) * GAP_Y + GROUP_PAD_TOP + GROUP_PAD_BOTTOM

        # Place outside parent group if `target` already belongs to a group (groups cannot nest!)
        target_parent_grp = _find_containing_group(target.id, batch.all_nodes, batch.removed_node_ids)
        anchor_for_grid = target_parent_grp if target_parent_grp is not None else target
        ax_g, ay_g, aw_g, _ = (
            float(anchor_for_grid.position_x),
            float(anchor_for_grid.position_y),
            *get_node_dimensions(anchor_for_grid),
        )
        desired_gx = ax_g + aw_g + (GROUP_GUTTER if target_parent_grp else GAP_X)
        gx0, gy0 = _find_non_overlapping_pos(
            desired_gx,
            ay_g,
            [n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
            w=grid_span_w,
            h=grid_span_h,
            prefer_axis="column",
        )

        badge_img = MODALITY_BADGES["image"]
        tile_nodes: list[CanvasNode] = []
        tile_alias_labels: list[str] = []
        for t_i, t_info in enumerate(tiles):
            r_idx, c_idx = divmod(t_i, cols_g)
            stored_t = t_info["stored"]
            tw_px, th_px = int(t_info["width"]), int(t_info["height"])
            tmime = str(t_info["mime_type"])
            t_ratio = _infer_ratio_bucket(tw_px, th_px)
            t_nid = generate_id("nod")
            t_title = f"{target.title} · 分镜 #{t_i + 1}"

            ast = Asset(
                id=generate_id("ast"),
                canvas_id=batch.deps.canvas_id,
                media_type="image",
                storage_provider=stored_t.provider,
                object_key=stored_t.object_key,
                public_url=stored_t.public_url,
                thumbnail_url=stored_t.public_url,
                mime_type=tmime,
                file_size=stored_t.size,
                meta={
                    "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                    "source_node_id": t_nid,
                    "title": t_title,
                    "saved": False,
                },
            )
            batch.db.add(ast)
            now_iso = datetime.now(UTC).isoformat()
            base_out = {
                "url": stored_t.public_url,
                "thumbnail_url": stored_t.public_url,
                "object_key": stored_t.object_key,
                "asset_id": ast.id,
                "mime_type": tmime,
                "size_bytes": stored_t.size,
                "width": tw_px,
                "height": th_px,
                "ratio": t_ratio,
            }
            t_cfg_sg: dict[str, Any] = {
                "prompt": t_title,
                "params": {"ratio": t_ratio},
                "model": None,
                "locked": False,
                "agent_name": badge_img["name"],
                "agent_color": badge_img["color"],
                "agent_role": badge_img["role_label"],
            }
            t_ver_sg: dict[str, Any] = {
                "version": 1,
                "prompt": t_title,
                "created_at": now_iso,
                **base_out,
            }
            t_out_sg: dict[str, Any] = {
                **base_out,
                "active_version": 1,
                "versions": [t_ver_sg],
                "error": None,
            }
            if src_is_uploaded_ip:
                _stamp_upload_provenance(t_cfg_sg, t_out_sg, [t_ver_sg], clear_model=True)
            t_nd = CanvasNode(
                id=t_nid,
                canvas_id=batch.deps.canvas_id,
                node_type="image",
                title=t_title,
                status="done",
                execution_mode="agent",
                position_x=round(gx0 + GROUP_PAD_X + c_idx * (tile_cw + GAP_X), 1),
                position_y=round(gy0 + GROUP_PAD_TOP + r_idx * (tile_ch + GAP_Y), 1),
                width=tile_cw,
                height=tile_ch,
                config=t_cfg_sg,
                output=t_out_sg,
                summary=f"宫格切分 {s_res['grid']} #{t_i + 1} ({tw_px}x{th_px})"[:110],
                version=1,
            )
            batch.db.add(t_nd)
            batch.all_nodes.append(t_nd)
            batch.by_id[t_nd.id] = t_nd
            batch.created_node_ids.add(t_nd.id)
            batch.record_op_node(idx, t_nd.id)
            t_ref = tile_refs_c[t_i] if t_i < len(tile_refs_c) else None
            al_t = batch.deps.aliases.register_node(t_nd, ref=t_ref)
            if t_ref:
                batch.deps.aliases.bind_ref(t_ref, t_nd.id)
            batch.upserted_nodes[t_nd.id] = t_nd
            batch.touch(t_nd.id)
            batch.create_edge_internal(target.id, t_nd.id)
            tile_nodes.append(t_nd)
            tile_alias_labels.append(al_t)
            batch.new_changeset_entries.append(
                {
                    "kind": "create_asset",
                    "asset_id": ast.id,
                    "linked_node_id": t_nd.id,
                    "created_storage_object": True,
                }
            )
            batch.new_changeset_entries.append({"kind": "create_node", "node_id": t_nd.id, "title": t_nd.title})

        # Wrap split tiles in a clean dedicated group!
        grp_title_sg = (
            str(raw_op.get("group_title") or "").strip()[:120] or f"{target.title} · {s_res['grid']} 切分镜组"
        )
        sg_grp = CanvasNode(
            id=generate_id("nod_grp"),
            canvas_id=batch.deps.canvas_id,
            node_type="text",
            title=grp_title_sg,
            status="idle",
            execution_mode="agent",
            position_x=0.0,
            position_y=0.0,
            width=420.0,
            height=320.0,
            config={
                "is_group": True,
                "group_color": "blue",
                "member_node_ids": [tn.id for tn in tile_nodes],
            },
            output={},
            summary="",
            version=1,
        )
        batch.db.add(sg_grp)
        batch.all_nodes.append(sg_grp)
        batch.by_id[sg_grp.id] = sg_grp
        batch.created_node_ids.add(sg_grp.id)
        al_sg_grp = batch.deps.aliases.register_node(sg_grp, ref=eff_group_ref_c)
        if eff_group_ref_c:
            batch.deps.aliases.bind_ref(eff_group_ref_c, sg_grp.id)
        pushed_sg = _recompute_group_bounds(
            sg_grp,
            batch.by_id,
            push_apart=True,
            removed_ids=batch.removed_node_ids,
            on_before_push=batch.record_pushed_entity_before_once,
            is_new_group=True,
        )
        batch.upserted_nodes[sg_grp.id] = sg_grp
        for pnd in pushed_sg:
            batch.upserted_nodes[pnd.id] = pnd
        batch.new_changeset_entries.append({"kind": "create_group", "node_id": sg_grp.id, "title": sg_grp.title})
        batch.results_lines.append(
            f"#{idx + 1} 已按 {s_res['grid']} 宫格切分为 {len(tile_nodes)} 个图片节点"
            f"（{', '.join(tile_alias_labels)}）并打组 {al_sg_grp}「{grp_title_sg}」"
        )
        batch.summary_tags.append("宫格切图")
    else:
        # `crop` or `resize`
        t0 = tiles[0]
        stored_img = t0["stored"]
        iw_px, ih_px = int(t0["width"]), int(t0["height"])
        imime = str(t0["mime_type"])
        i_ratio = _infer_ratio_bucket(iw_px, ih_px)
        card_w, card_h = _estimate_node_dimensions("image", {"ratio": i_ratio})
        eff_ref = ref_ip or (refs_ip[0] if refs_ip else None)
        placement_ip = str(raw_op.get("placement") or "right_of").strip().lower()

        if not save_new_ip:
            err = await _check_node_writable(target, batch.deps)
            if err:
                batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                batch.results_lines.append(f"#{idx + 1} image_process 拒绝: {err}")
                return
            before_snap = _node_snapshot(target)
            before_out_copy = copy.deepcopy(dict(target.output or {}))
            before_ver_num = int(target.version or 1)

            ast = Asset(
                id=generate_id("ast"),
                canvas_id=batch.deps.canvas_id,
                media_type="image",
                storage_provider=stored_img.provider,
                object_key=stored_img.object_key,
                public_url=stored_img.public_url,
                thumbnail_url=stored_img.public_url,
                mime_type=imime,
                file_size=stored_img.size,
                meta={
                    "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                    "source_node_id": target.id,
                    "title": target.title,
                    "saved": False,
                },
            )
            batch.db.add(ast)

            out = dict(target.output or {})
            versions = list(out.get("versions") or [])
            next_ver = (
                max(
                    int(target.version or 0),
                    *(_safe_int(v.get("version"), 0) for v in versions),
                    0,
                )
                + 1
            )
            ver_item = {
                "version": next_ver,
                "url": stored_img.public_url,
                "thumbnail_url": stored_img.public_url,
                "object_key": stored_img.object_key,
                "asset_id": ast.id,
                "mime_type": imime,
                "size_bytes": stored_img.size,
                "width": iw_px,
                "height": ih_px,
                "ratio": i_ratio,
                "prompt": f"{target.title} ({im_mode})",
                "created_at": datetime.now(UTC).isoformat(),
            }
            versions.append(ver_item)
            out.update(
                {
                    "url": stored_img.public_url,
                    "thumbnail_url": stored_img.public_url,
                    "object_key": stored_img.object_key,
                    "asset_id": ast.id,
                    "mime_type": imime,
                    "size_bytes": stored_img.size,
                    "width": iw_px,
                    "height": ih_px,
                    "ratio": i_ratio,
                    "active_version": next_ver,
                    "versions": versions,
                    "error": None,
                }
            )
            out.pop("media_caption", None)
            out.pop("media_caption_url", None)
            out.pop("media_caption_source", None)
            if src_is_uploaded_ip:
                t_cfg_ip = dict(target.config or {})
                _stamp_upload_provenance(t_cfg_ip, out, [ver_item], clear_model=False)
                target.config = t_cfg_ip
                flag_modified(target, "config")
            target.output = out
            target.width = card_w
            target.height = card_h
            target.version = next_ver
            target.status = "done"
            flag_modified(target, "output")
            if eff_ref:
                batch.deps.aliases.bind_ref(eff_ref, target.id)
            batch.record_op_node(idx, target.id)
            batch.upserted_nodes[target.id] = target
            batch.touch(target.id)
            parent_g = _find_containing_group(target.id, batch.all_nodes, batch.removed_node_ids)
            if parent_g is not None:
                batch.sync_group_bounds(parent_g, push_apart=True)
            batch.new_changeset_entries.append(
                {
                    "kind": "create_asset",
                    "asset_id": ast.id,
                    "linked_node_id": target.id,
                    "created_storage_object": True,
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
            al_im = batch.deps.aliases.alias_of(target.id)
            batch.results_lines.append(
                f"#{idx + 1} 已完成图片 {im_mode} 更新 {al_im}「{target.title}」(v{next_ver} · {iw_px}x{ih_px})"
            )
        else:
            px, py = _compute_semantic_position(
                placement=placement_ip,
                anchor_node=target,
                nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
                selected_ids=[],
                point_anchor=None,
                viewport_rect=batch.deps.viewport_rect,
                node_w=card_w,
                node_h=card_h,
            )
            new_iid = generate_id("nod")
            mode_title_suffix = {
                "crop": "裁切",
                "resize": "缩放",
                "relight": "重打光",
            }.get(im_mode, im_mode)
            new_ititle = str(raw_op.get("title") or "").strip()[:200] or f"{target.title} · {mode_title_suffix}"
            ast = Asset(
                id=generate_id("ast"),
                canvas_id=batch.deps.canvas_id,
                media_type="image",
                storage_provider=stored_img.provider,
                object_key=stored_img.object_key,
                public_url=stored_img.public_url,
                thumbnail_url=stored_img.public_url,
                mime_type=imime,
                file_size=stored_img.size,
                meta={
                    "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                    "source_node_id": new_iid,
                    "title": new_ititle,
                    "saved": False,
                },
            )
            batch.db.add(ast)
            now_iso = datetime.now(UTC).isoformat()
            base_out = {
                "url": stored_img.public_url,
                "thumbnail_url": stored_img.public_url,
                "object_key": stored_img.object_key,
                "asset_id": ast.id,
                "mime_type": imime,
                "size_bytes": stored_img.size,
                "width": iw_px,
                "height": ih_px,
                "ratio": i_ratio,
            }
            img_cfg_new: dict[str, Any] = {
                **copy.deepcopy(dict(target.config or {})),
                "prompt": new_ititle,
                "params": {
                    **dict((target.config or {}).get("params") or {}),
                    "ratio": i_ratio,
                },
                "locked": False,
            }
            img_ver_new: dict[str, Any] = {
                "version": 1,
                "prompt": new_ititle,
                "created_at": now_iso,
                **base_out,
            }
            img_out_new: dict[str, Any] = {
                **base_out,
                "active_version": 1,
                "versions": [img_ver_new],
                "error": None,
            }
            if src_is_uploaded_ip:
                _stamp_upload_provenance(img_cfg_new, img_out_new, [img_ver_new], clear_model=True)
            img_nd = CanvasNode(
                id=new_iid,
                canvas_id=batch.deps.canvas_id,
                node_type="image",
                title=new_ititle,
                status="done",
                execution_mode="agent",
                position_x=px,
                position_y=py,
                width=card_w,
                height=card_h,
                config=img_cfg_new,
                output=img_out_new,
                summary=f"{new_ititle} ({iw_px}x{ih_px})"[:110],
                version=1,
            )
            batch.db.add(img_nd)
            batch.all_nodes.append(img_nd)
            batch.by_id[img_nd.id] = img_nd
            batch.created_node_ids.add(img_nd.id)
            batch.record_op_node(idx, img_nd.id)
            al_new_i = batch.deps.aliases.register_node(img_nd, ref=eff_ref)
            if eff_ref:
                batch.deps.aliases.bind_ref(eff_ref, img_nd.id)
            batch.upserted_nodes[img_nd.id] = img_nd
            batch.touch(img_nd.id)
            batch.create_edge_internal(target.id, img_nd.id)
            batch.auto_enroll_derived_node(target, img_nd, placement_ip)
            batch.new_changeset_entries.append(
                {
                    "kind": "create_asset",
                    "asset_id": ast.id,
                    "linked_node_id": img_nd.id,
                    "created_storage_object": True,
                }
            )
            batch.new_changeset_entries.append({"kind": "create_node", "node_id": img_nd.id, "title": img_nd.title})
            batch.results_lines.append(
                f"#{idx + 1} 已派生图片 {im_mode} 节点 {al_new_i}「{new_ititle}」({iw_px}x{ih_px})"
            )
        batch.summary_tags.append("图像精修")
