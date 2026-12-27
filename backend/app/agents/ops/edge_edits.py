"""Transactional canvas operations: edge edits. The caller owns commit and publication."""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.audio_guardrails import reconcile_voice_params
from app.agents.model_policy import clamp_video_params_for_model
from app.agents.model_selection import resolve_audio_smart_default_with_cards, resolve_smart_default_node_model
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import (
    _DAG_COL_GAP_X,
    _build_header_aware_obstacle_boxes,
    _delete_or_expunge,
    _find_header_aware_pos,
    _format_missing_node_hint,
)
from app.agents.ops.connection_validator import validate_agent_connection
from app.agents.ops.edge_rules import _is_derived_provenance_edge, normalize_edge_slot
from app.agents.ops.event_snapshots import _edge_snapshot, _node_snapshot
from app.agents.ops.serializers import _check_node_writable, _node_has_content
from app.agents.ops.spatial import (
    _find_containing_group,
    compute_downstream_stage_x,
    get_node_dimensions,
)
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode


async def dispatch_connect(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    src = batch.resolve_node(str(raw_op.get("source") or ""))
    dst = batch.resolve_node(str(raw_op.get("target") or ""))
    if src is None or dst is None or is_group_node(src) or is_group_node(dst):
        missing_tok = (
            str(raw_op.get("source") or "") if (src is None or is_group_node(src)) else str(raw_op.get("target") or "")
        )
        hint = _format_missing_node_hint(
            missing_tok, batch.all_nodes, batch.removed_node_ids, batch.deps.aliases, want_group=False
        )
        batch.results_lines.append(f"#{idx + 1} connect 失败: 源或目标节点不存在或为分组{hint}")
        return
    if src.id == dst.id:
        batch.results_lines.append(f"#{idx + 1} connect 失败: 禁止节点自环连线")
        return

    has_slot_key = "slot" in raw_op
    slot_val, slot_err = normalize_edge_slot(raw_op.get("slot"))
    if slot_err:
        batch.results_lines.append(f"#{idx + 1} connect 失败: {slot_err}")
        return

    dup_edge = next(
        (
            e
            for e in batch.all_edges
            if e.id not in batch.removed_edge_ids and e.source_node_id == src.id and e.target_node_id == dst.id
        ),
        None,
    )
    if dup_edge is not None and not has_slot_key:
        batch.results_lines.append(f"#{idx + 1} 连线已存在，跳过重复连接")
        return

    _m_set_val = getattr(getattr(batch.deps, "models", None), "settings", None)
    val_res = validate_agent_connection(
        source=src,
        target=dst,
        all_nodes=batch.all_nodes,
        all_edges=batch.all_edges,
        requested_slot=slot_val,
        exclude_edge_id=dup_edge.id if dup_edge is not None else None,
        removed_node_ids=batch.removed_node_ids,
        removed_edge_ids=batch.removed_edge_ids,
        ark_enabled=(bool(_m_set_val.volcengine_ark_api_key) if _m_set_val is not None else None),
        dashscope_key_enabled=(bool(_m_set_val.dashscope_api_key) if _m_set_val is not None else None),
        kling_enabled=(
            bool(
                getattr(_m_set_val, "kling_api_key", "")
                or (getattr(_m_set_val, "kling_access_key", "") and getattr(_m_set_val, "kling_secret_key", ""))
            )
            if _m_set_val is not None
            else None
        ),
        minimax_enabled=(bool(getattr(_m_set_val, "minimax_api_key", "")) if _m_set_val is not None else None),
        deepseek_enabled=(bool(getattr(_m_set_val, "deepseek_api_key", "")) if _m_set_val is not None else None),
    )
    if not val_res.ok:
        batch.results_lines.append(f"#{idx + 1} connect 失败: {val_res.reason}")
        return

    # Replace any superseded unique-slot (`first_frame` / `last_frame`) edge cleanly
    for rep_eid in val_res.replace_edge_ids:
        rep_edge = batch.edge_by_id.get(rep_eid)
        if rep_edge is None or rep_edge.id in batch.removed_edge_ids:
            continue
        rep_slot, _ = normalize_edge_slot((rep_edge.edge_meta or {}).get("slot"))
        rep_src = batch.by_id.get(rep_edge.source_node_id)
        batch.new_changeset_entries.append({"kind": "delete_edge", "before": _edge_snapshot(rep_edge)})
        batch.removed_edge_ids.add(rep_edge.id)
        batch.upserted_edges.pop(rep_edge.id, None)
        await _delete_or_expunge(batch.db, rep_edge)
        if rep_slot in ("first_frame", "last_frame") and rep_src is not None:
            await batch.clear_stale_slot_frame_url_if_matching(rep_src, dst, rep_slot)

    # Auto-upgrade downstream model and/or merge params patch on multimodal input
    # (e.g. text -> Seed 2.1 Pro, audio 1.0 -> 1.5 + purpose="voice", or 0-ref -> 1-ref CosyVoice)
    params_patch = dict(getattr(val_res, "target_params_patch", None) or {})
    is_connecting_derived = dup_edge is not None and _is_derived_provenance_edge(dup_edge)
    refreshed_conn_audio_m: str | None = None
    if (
        not is_connecting_derived
        and not val_res.upgrade_target_model
        and dst.status == "idle"
        and dst.node_type == "audio"
        and (dst.config or {}).get("model_source") == "auto"
        and dst.id not in (getattr(batch.deps, "approval_user_locked_models", None) or {})
    ):
        conn_in_sources: list[CanvasNode] = []
        seen_conn_src_ids: set[str] = set()
        for ce_in in batch.all_edges:
            if (
                ce_in.id in batch.removed_edge_ids
                or (dup_edge is not None and ce_in.id == dup_edge.id)
                or ce_in.target_node_id != dst.id
                or ce_in.source_node_id in batch.removed_node_ids
                or _is_derived_provenance_edge(ce_in)
            ):
                continue
            sn_in = batch.by_id.get(ce_in.source_node_id)
            if sn_in is not None and not is_group_node(sn_in) and sn_in.id not in seen_conn_src_ids:
                seen_conn_src_ids.add(sn_in.id)
                conn_in_sources.append(sn_in)
        if src.id not in seen_conn_src_ids and not is_group_node(src):
            seen_conn_src_ids.add(src.id)
            conn_in_sources.append(src)
        conn_img_cnt = sum(1 for sn in conn_in_sources if sn.node_type == "image")
        conn_vid_cnt = sum(1 for sn in conn_in_sources if sn.node_type == "video")
        conn_aud_cnt = sum(1 for sn in conn_in_sources if sn.node_type == "audio")
        cand_d_cfg = dict(dst.config or {})
        cand_d_params = dict(cand_d_cfg.get("params") or {})
        for pk, pv in params_patch.items():
            if pv is None:
                cand_d_params.pop(pk, None)
            else:
                cand_d_params[pk] = pv
        _m_set_cn = getattr(getattr(batch.deps, "models", None), "settings", None)
        _has_speech_cn = (
            bool(
                _m_set_cn.volcengine_speech_api_key
                or (_m_set_cn.volcengine_speech_app_id and _m_set_cn.volcengine_speech_access_token)
            )
            if _m_set_cn is not None
            else None
        )
        _cards_conn = await batch.get_character_cards()
        _prompt_conn = str(cand_d_cfg.get("prompt") or "")
        _cids_conn = batch.resolve_audio_op_character_ids(
            {},
            cand_d_params,
            _prompt_conn,
            _cards_conn,
            multi_audio_batch=False,
        )
        cand_auto_m = resolve_audio_smart_default_with_cards(
            media_tier=getattr(batch.deps, "media_tier", "auto"),
            user_text=batch.deps.latest_user_text or batch.deps.goal,
            title=dst.title or "",
            prompt=_prompt_conn,
            params=cand_d_params,
            upstream_image_ref_count=conn_img_cnt,
            upstream_video_ref_count=conn_vid_cnt,
            upstream_audio_ref_count=conn_aud_cnt,
            has_multimodal_video_ref=(conn_vid_cnt > 0),
            has_explicit_characters=bool(_cids_conn),
            remaining_budget_cny=batch.deps.cost.remaining_cny,
            dashscope_enabled=(
                bool(_m_set_cn.dashscope_api_key and _m_set_cn.dashscope_base_url) if _m_set_cn is not None else None
            ),
            dashscope_audio_enabled=(bool(_m_set_cn.dashscope_api_key) if _m_set_cn is not None else None),
            dashscope_key_enabled=bool(_m_set_cn and _m_set_cn.dashscope_api_key),
            ark_enabled=(bool(_m_set_cn.volcengine_ark_api_key) if _m_set_cn is not None else None),
            speech_enabled=_has_speech_cn,
            volcengine_icl_enabled=(
                bool(_has_speech_cn and getattr(_m_set_cn, "volcengine_icl_speaker_id", None))
                if _m_set_cn is not None
                else None
            ),
            minimax_enabled=bool(_m_set_cn and getattr(_m_set_cn, "minimax_api_key", "")),
            kling_enabled=bool(
                _m_set_cn
                and (
                    getattr(_m_set_cn, "kling_api_key", "")
                    or (getattr(_m_set_cn, "kling_access_key", "") and getattr(_m_set_cn, "kling_secret_key", ""))
                )
            ),
            deepseek_enabled=(bool(_m_set_cn.deepseek_api_key) if _m_set_cn is not None else None),
            character_cards=_cards_conn,
            explicit_character_ids=_cids_conn,
        )
        if cand_auto_m and cand_auto_m != cand_d_cfg.get("model"):
            refreshed_conn_audio_m = cand_auto_m

    refreshed_conn_video_m: str | None = None
    if (
        not is_connecting_derived
        and not val_res.upgrade_target_model
        and dst.status == "idle"
        and dst.node_type == "video"
        and (dst.config or {}).get("model_source") == "auto"
        and dst.id not in (getattr(batch.deps, "approval_user_locked_models", None) or {})
    ):
        conn_v_edges: list[tuple[CanvasNode, str | None]] = []
        seen_v_src_ids: set[str] = set()
        for ce_v in batch.all_edges:
            if (
                ce_v.id in batch.removed_edge_ids
                or (dup_edge is not None and ce_v.id == dup_edge.id)
                or ce_v.target_node_id != dst.id
                or ce_v.source_node_id in batch.removed_node_ids
                or _is_derived_provenance_edge(ce_v)
            ):
                continue
            sn_v = batch.by_id.get(ce_v.source_node_id)
            if sn_v is not None and not is_group_node(sn_v) and sn_v.id not in seen_v_src_ids:
                seen_v_src_ids.add(sn_v.id)
                sl_v, _ = normalize_edge_slot((ce_v.edge_meta or {}).get("slot"))
                conn_v_edges.append((sn_v, sl_v))
        if src.id not in seen_v_src_ids and not is_group_node(src):
            seen_v_src_ids.add(src.id)
            conn_v_edges.append((src, val_res.resolved_slot))

        v_ref_imgs = sum(
            1 for sn_v, sl_v in conn_v_edges if sn_v.node_type == "image" and sl_v not in ("first_frame", "last_frame")
        )
        v_frame_imgs = sum(
            1 for sn_v, sl_v in conn_v_edges if sn_v.node_type == "image" and sl_v in ("first_frame", "last_frame")
        )
        v_has_ff_e = any(sl_v == "first_frame" for _, sl_v in conn_v_edges)
        v_has_lf_e = any(sl_v == "last_frame" for _, sl_v in conn_v_edges)
        v_ref_vids = sum(
            1 for sn_v, sl_v in conn_v_edges if sn_v.node_type == "video" and sl_v not in ("first_frame", "last_frame")
        )
        v_ref_auds = sum(1 for sn_v, _ in conn_v_edges if sn_v.node_type == "audio")
        v_has_mm = bool(
            v_ref_vids > 0 or v_ref_auds > 0 or any(sl_v in ("audio_drive", "video_ref") for _, sl_v in conn_v_edges)
        )
        cand_v_cfg = dict(dst.config or {})
        cand_v_params = dict(cand_v_cfg.get("params") or {})
        for pk, pv in params_patch.items():
            if pv is None:
                cand_v_params.pop(pk, None)
            else:
                cand_v_params[pk] = pv
        route_v_params = dict(cand_v_params)
        if v_has_ff_e and not route_v_params.get("first_frame_url"):
            route_v_params["first_frame_url"] = "__connected_frame__"
        if v_has_lf_e and not route_v_params.get("last_frame_url"):
            route_v_params["last_frame_url"] = "__connected_last_frame__"
        _m_set_cv = getattr(getattr(batch.deps, "models", None), "settings", None)
        cand_vid_auto_m = resolve_smart_default_node_model(
            "video",
            media_tier=getattr(batch.deps, "media_tier", "auto"),
            user_text=batch.deps.latest_user_text or batch.deps.goal,
            title=dst.title or "",
            prompt=str(cand_v_cfg.get("prompt") or ""),
            params=route_v_params,
            upstream_image_ref_count=max(v_ref_imgs, v_frame_imgs),
            upstream_video_ref_count=v_ref_vids,
            upstream_audio_ref_count=v_ref_auds,
            has_multimodal_video_ref=v_has_mm,
            has_explicit_characters=bool(getattr(batch.deps, "explicit_character_ids", None)),
            remaining_budget_cny=batch.deps.cost.remaining_cny,
            dashscope_enabled=(
                bool(_m_set_cv.dashscope_api_key and _m_set_cv.dashscope_base_url) if _m_set_cv is not None else None
            ),
            dashscope_audio_enabled=(bool(_m_set_cv.dashscope_api_key) if _m_set_cv is not None else None),
            dashscope_key_enabled=bool(_m_set_cv and _m_set_cv.dashscope_api_key),
            ark_enabled=(bool(_m_set_cv.volcengine_ark_api_key) if _m_set_cv is not None else None),
            minimax_enabled=bool(_m_set_cv and getattr(_m_set_cv, "minimax_api_key", "")),
            kling_enabled=bool(
                _m_set_cv
                and (
                    getattr(_m_set_cv, "kling_api_key", "")
                    or (getattr(_m_set_cv, "kling_access_key", "") and getattr(_m_set_cv, "kling_secret_key", ""))
                )
            ),
            deepseek_enabled=(bool(getattr(_m_set_cv, "deepseek_api_key", "")) if _m_set_cv is not None else None),
        )
        if cand_vid_auto_m and cand_vid_auto_m != cand_v_cfg.get("model"):
            refreshed_conn_video_m = cand_vid_auto_m

    eff_target_model_upgrade = val_res.upgrade_target_model or refreshed_conn_audio_m or refreshed_conn_video_m
    cleared_voice = False
    if eff_target_model_upgrade or params_patch:
        if await _check_node_writable(dst, batch.deps) is None:
            dst_before_up = _node_snapshot(dst)
            dcfg_up = dict(dst.config or {})
            prev_dst_model_low = str(dcfg_up.get("model") or "").strip().lower()
            if eff_target_model_upgrade:
                dcfg_up["model"] = eff_target_model_upgrade
                dcfg_up["model_source"] = "auto"
            d_params_up = dict(dcfg_up.get("params") or {})
            if params_patch:
                for pk, pv in params_patch.items():
                    if pv is None:
                        d_params_up.pop(pk, None)
                    else:
                        d_params_up[pk] = pv
            if dst.node_type == "video" and eff_target_model_upgrade:
                clamp_video_params_for_model(eff_target_model_upgrade, d_params_up)
                if (
                    "wan2.2-s2v" in prev_dst_model_low
                    and "wan3.0-video" in eff_target_model_upgrade.lower()
                    and d_params_up.get("video_mode") == "reference"
                ):
                    d_params_up.pop("first_frame_url", None)
                    d_params_up.pop("last_frame_url", None)
                    for ce_fix in batch.all_edges:
                        if (
                            ce_fix.id not in batch.removed_edge_ids
                            and ce_fix.target_node_id == dst.id
                            and not _is_derived_provenance_edge(ce_fix)
                        ):
                            em_fix = dict(ce_fix.edge_meta or {})
                            sl_fix, _ = normalize_edge_slot(em_fix.get("slot"))
                            if sl_fix == "first_frame":
                                em_fix["slot"] = "reference"
                                ce_fix.edge_meta = em_fix
                                flag_modified(ce_fix, "edge_meta")
                                batch.upserted_edges[ce_fix.id] = ce_fix
            if dst.node_type == "audio" and eff_target_model_upgrade:
                cleared_voice = reconcile_voice_params(
                    d_params_up, prev_dst_model_low, eff_target_model_upgrade, dcfg_up.get("params") or {}, params_patch
                )
            if params_patch or cleared_voice or (dst.node_type == "video" and eff_target_model_upgrade):
                dcfg_up["params"] = d_params_up
            dst.config = dcfg_up
            flag_modified(dst, "config")
            batch.upserted_nodes[dst.id] = dst
            batch.touch(dst.id)
            batch.new_changeset_entries.append(
                {
                    "kind": "update_node",
                    "node_id": dst.id,
                    "title": dst.title,
                    "before": dst_before_up,
                }
            )

    notice_suffix = f"（{val_res.notice}）" if val_res.notice else ""
    if cleared_voice:
        notice_suffix += "（已移除旧模型音色，请核对或重选音色）"

    if dup_edge is not None:
        before_meta = copy.deepcopy(dict(dup_edge.edge_meta or {}))
        prev_slot_dup, _ = normalize_edge_slot(before_meta.get("slot"))
        updated_meta = dict(before_meta)
        if slot_val:
            updated_meta["slot"] = slot_val
        else:
            updated_meta.pop("slot", None)
        dup_edge.edge_meta = updated_meta
        flag_modified(dup_edge, "edge_meta")
        batch.upserted_edges[dup_edge.id] = dup_edge
        batch.touch(src.id)
        batch.touch(dst.id)
        batch.new_changeset_entries.append(
            {
                "kind": "update_edge",
                "edge_id": dup_edge.id,
                "before_edge_meta": before_meta,
            }
        )
        if prev_slot_dup in ("first_frame", "last_frame") and slot_val != prev_slot_dup:
            await batch.clear_stale_slot_frame_url_if_matching(src, dst, prev_slot_dup)
        slot_note = f"（槽位已更新为 {slot_val}）" if slot_val else "（已清除槽位）"
        src_al = batch.deps.aliases.alias_of(src.id)
        dst_al = batch.deps.aliases.alias_of(dst.id)
        batch.results_lines.append(f"#{idx + 1} 已更新连线 {src_al} -> {dst_al}{slot_note}{notice_suffix}")
        batch.summary_tags.append("更新连线槽位")
        return

    eff_slot = slot_val or val_res.resolved_slot
    edge_meta_new = {"slot": eff_slot} if eff_slot else {}
    edge = CanvasEdge(
        id=generate_id("edg"),
        canvas_id=batch.deps.canvas_id,
        source_node_id=src.id,
        target_node_id=dst.id,
        edge_meta=edge_meta_new,
    )
    batch.db.add(edge)
    batch.all_edges.append(edge)
    batch.edge_by_id[edge.id] = edge
    batch.upserted_edges[edge.id] = edge
    batch.touch(src.id)
    batch.touch(dst.id)
    batch.new_changeset_entries.append({"kind": "create_edge", "edge_id": edge.id})

    # Anti-inversion guard: if `dst` is an Agent-created `idle` empty leaf node
    # that landed to the left of (or overlapping) its upstream sources because it was
    # created before `connect` ran, smoothly shift it to the right workflow column.
    reposition_note = ""
    if (
        not is_group_node(dst)
        and dst.execution_mode == "agent"
        and dst.status == "idle"
        and not _node_has_content(dst)
        and dst.id not in batch.explicitly_positioned_nids
        and await _check_node_writable(dst, batch.deps) is None
        and not any(
            e_out.id not in batch.removed_edge_ids and e_out.source_node_id == dst.id for e_out in batch.all_edges
        )
    ):
        up_nodes_dst = [
            batch.by_id[e_in.source_node_id]
            for e_in in batch.all_edges
            if e_in.id not in batch.removed_edge_ids
            and e_in.target_node_id == dst.id
            and e_in.source_node_id in batch.by_id
            and e_in.source_node_id not in batch.removed_node_ids
            and not is_group_node(batch.by_id[e_in.source_node_id])
        ]
        if up_nodes_dst:
            dst_grp = _find_containing_group(dst.id, batch.all_nodes, batch.removed_node_ids)
            dst_grp_mids = (
                set(dict(dst_grp.config or {}).get("member_node_ids") or []) if dst_grp is not None else set()
            )
            align_ups = [u for u in up_nodes_dst if u.id in dst_grp_mids] if dst_grp is not None else up_nodes_dst
            if align_ups:
                dw, dh = get_node_dimensions(dst)
                other_nodes_dst = [n for n in batch.all_nodes if n.id not in batch.removed_node_ids and n.id != dst.id]
                dst_grp_id_c = dst_grp.id if dst_grp is not None else None
                desired_stage_x = compute_downstream_stage_x(
                    align_ups,
                    other_nodes_dst,
                    gap_x=_DAG_COL_GAP_X,
                    target_group_id=dst_grp_id_c,
                )
                up_min_y = min(u.position_y for u in align_ups)
                up_max_b = max(u.position_y + get_node_dimensions(u)[1] for u in align_ups)
                target_y = max(up_min_y, (up_min_y + up_max_b) / 2.0 - dh / 2.0)
                if dst.position_x < desired_stage_x - 8.0 or (
                    dst.id in batch.created_node_ids and len(align_ups) >= 2 and abs(dst.position_y - target_y) > 24.0
                ):
                    hdr_obs_dst = _build_header_aware_obstacle_boxes(other_nodes_dst, target_group_id=dst_grp_id_c)
                    nx_dst, ny_dst = _find_header_aware_pos(
                        max(dst.position_x, desired_stage_x),
                        target_y,
                        other_nodes_dst,
                        w=dw,
                        h=dh,
                        target_group_id=dst_grp_id_c,
                        prefer_axis="column",
                        precomputed_boxes=hdr_obs_dst,
                    )
                    if (nx_dst, ny_dst) != (dst.position_x, dst.position_y):
                        if dst.id not in batch.created_node_ids and not any(
                            cs.get("kind") == "move_node" and cs.get("node_id") == dst.id
                            for cs in batch.new_changeset_entries
                        ):
                            batch.new_changeset_entries.append(
                                {
                                    "kind": "move_node",
                                    "node_id": dst.id,
                                    "title": dst.title,
                                    "before": _node_snapshot(dst),
                                }
                            )
                        dst.position_x, dst.position_y = nx_dst, ny_dst
                        batch.upserted_nodes[dst.id] = dst
                        if dst_grp is not None:
                            batch.sync_group_bounds(dst_grp, push_apart=True)
                        reposition_note = f"（下游节点已自动右移对齐 @({int(nx_dst)},{int(ny_dst)})）"

    slot_suffix = f" [slot={eff_slot}]" if eff_slot else ""
    batch.results_lines.append(
        f"#{idx + 1} 已连接 {batch.deps.aliases.alias_of(src.id)} -> "
        f"{batch.deps.aliases.alias_of(dst.id)}{slot_suffix}{notice_suffix}{reposition_note}"
    )
    batch.summary_tags.append("连线")


async def dispatch_disconnect(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    eid = str(raw_op.get("edge_id") or "").strip()
    target_edge: CanvasEdge | None = batch.edge_by_id.get(eid) if eid else None
    if target_edge is None:
        src = batch.resolve_node(str(raw_op.get("source") or ""))
        dst = batch.resolve_node(str(raw_op.get("target") or ""))
        if src and dst:
            target_edge = next(
                (
                    e
                    for e in batch.all_edges
                    if e.id not in batch.removed_edge_ids and e.source_node_id == src.id and e.target_node_id == dst.id
                ),
                None,
            )
    if target_edge is None or target_edge.id in batch.removed_edge_ids:
        batch.results_lines.append(f"#{idx + 1} disconnect 失败: 未找到对应连线")
        return
    prev_slot_disc, _ = normalize_edge_slot((target_edge.edge_meta or {}).get("slot"))
    src_disc = batch.by_id.get(target_edge.source_node_id)
    dst_disc = batch.by_id.get(target_edge.target_node_id)
    batch.new_changeset_entries.append({"kind": "delete_edge", "before": _edge_snapshot(target_edge)})
    batch.removed_edge_ids.add(target_edge.id)
    batch.upserted_edges.pop(target_edge.id, None)
    await _delete_or_expunge(batch.db, target_edge)
    if (
        prev_slot_disc in ("first_frame", "last_frame")
        and src_disc is not None
        and dst_disc is not None
        and dst_disc.id not in batch.removed_node_ids
    ):
        await batch.clear_stale_slot_frame_url_if_matching(src_disc, dst_disc, prev_slot_disc)
    batch.results_lines.append(f"#{idx + 1} 已断开连线")
    batch.summary_tags.append("断线")
