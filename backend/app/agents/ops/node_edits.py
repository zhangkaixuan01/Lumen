"""Transactional canvas operations: node edits. The caller owns commit and publication."""

from __future__ import annotations

import mimetypes
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.audio_guardrails import reconcile_voice_params
from app.agents.character_cards import (
    match_character_cards_in_prompt,
)
from app.agents.model_policy import (
    clamp_video_params_for_model,
    enforce_economy_tier_model_guard,
    sync_video_mode_params,
)
from app.agents.model_selection import resolve_audio_smart_default_with_cards, resolve_smart_default_node_model
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import (
    _DAG_COL_GAP_X,
    _build_header_aware_obstacle_boxes,
    _compute_header_aware_semantic_position,
    _find_header_aware_pos,
    _format_missing_node_hint,
    _infer_audio_node_purpose_from_text,
    _short_step_title,
    _stamp_upload_provenance,
)
from app.agents.ops.edge_rules import _is_derived_provenance_edge, normalize_edge_slot
from app.agents.ops.event_snapshots import _node_snapshot
from app.agents.ops.library_handlers import (
    _infer_attachment_media_type,
    _parse_attachment_index,
    _validate_attachment_media,
)
from app.agents.ops.serializers import (
    MODALITY_BADGES,
    VALID_MODALITIES,
    _check_node_writable,
    _is_asset_authorized,
    _node_has_content,
    normalize_pin_colors,
)
from app.agents.ops.source_urls import _infer_direct_url_mime_type, _validate_create_node_direct_url
from app.agents.ops.spatial import (
    _estimate_node_dimensions,
    _find_containing_group,
    compute_downstream_stage_x,
    get_node_dimensions,
)
from app.core.canvas_values import _as_str_list
from app.core.model_catalog import format_node_model_label, get_default_node_model_spec, normalize_node_model_spec
from app.core.model_params import is_enabled_param as _coerce_param_bool
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasNode
from app.providers.volcengine.audio import is_seed_audio_1_5_model


async def dispatch_create_node(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    modality = str(raw_op.get("node_type") or raw_op.get("modality") or "text").strip().lower()
    if modality not in VALID_MODALITIES:
        batch.results_lines.append(f"#{idx + 1} create_node 失败: 不支持的节点类型 {modality}")
        return
    direct_url, direct_obj_key, direct_url_err = await _validate_create_node_direct_url(
        raw_op,
        modality=modality,
        deps=batch.deps,
        db=batch.db,
        preflight_remote_urls=batch.preflight_remote_urls,
    )
    if direct_url_err is not None:
        batch.results_lines.append(f"#{idx + 1} create_node 失败: {direct_url_err}")
        return
    ref = str(raw_op.get("ref") or "").strip() or None
    title = (
        str(raw_op.get("title") or "").strip()[:200]
        or {
            "text": "文本",
            "image": "图片",
            "video": "视频",
            "audio": "音频",
        }[modality]
    )
    placement = str(raw_op.get("placement") or "").strip().lower() or None
    anchor_tok = (
        raw_op.get("anchor")
        or raw_op.get("anchor_ref")
        or raw_op.get("right_of")
        or raw_op.get("below")
        or raw_op.get("group")
    )
    if not placement:
        if raw_op.get("right_of"):
            placement = "right_of"
        elif raw_op.get("below"):
            placement = "below"
        elif raw_op.get("group"):
            placement = "in_group"
    anchor_nd = batch.resolve_node(str(anchor_tok)) if anchor_tok else None

    badge = MODALITY_BADGES[modality]
    prompt_str = str(raw_op.get("prompt") or "").strip()
    text_str = str(raw_op.get("text") or raw_op.get("content") or "").strip()
    raw_params = raw_op.get("params")
    params_dict = dict(raw_params) if isinstance(raw_params, dict) else {}
    raw_model_in = raw_op.get("model")
    model_str, model_err = normalize_node_model_spec(modality, raw_model_in)
    if model_err is not None:
        batch.results_lines.append(f"#{idx + 1} create_node 失败: {model_err}")
        return
    is_auto_model = False
    if modality == "video":
        sync_video_mode_params(params_dict, params_dict)
    batch_ref_upstreams: list[CanvasNode] = []
    planned_up_modalities: list[str] = []
    if ref:
        norm_ref = batch.normalize_node_ref_token(ref) or ref
        seen_up_ids: set[str] = set()
        seen_planned_refs: set[str] = set()
        for pre_idx, src_tok_pre in batch.incoming_sources_by_target.get(norm_ref, ()):
            if pre_idx <= idx:
                continue
            cand_up = batch.resolve_node(src_tok_pre)
            if cand_up is not None and cand_up.id not in batch.removed_node_ids and not is_group_node(cand_up):
                if cand_up.id not in seen_up_ids:
                    seen_up_ids.add(cand_up.id)
                    batch_ref_upstreams.append(cand_up)
            elif (
                cand_up is None
                and src_tok_pre not in seen_planned_refs
                and src_tok_pre in batch.planned_modality_by_ref
            ):
                seen_planned_refs.add(src_tok_pre)
                planned_up_modalities.append(batch.planned_modality_by_ref[src_tok_pre])
    inferred_upstreams: list[CanvasNode] = list(batch_ref_upstreams) if (not placement and anchor_nd is None) else []
    if model_str is not None and modality in ("image", "video", "audio"):
        _cr_img_cnt = sum(1 for u in batch_ref_upstreams if u.node_type == "image") + sum(
            1 for m in planned_up_modalities if m == "image"
        )
        _cr_vid_cnt = sum(1 for u in batch_ref_upstreams if u.node_type == "video") + sum(
            1 for m in planned_up_modalities if m == "video"
        )
        _cr_aud_cnt = sum(1 for u in batch_ref_upstreams if u.node_type == "audio") + sum(
            1 for m in planned_up_modalities if m == "audio"
        )
        _cr_has_img_refs = bool(
            _cr_img_cnt > 0
            or str(params_dict.get("first_frame_url") or params_dict.get("first_frame") or "").strip()
            or str(params_dict.get("last_frame_url") or params_dict.get("last_frame") or "").strip()
            or (isinstance(params_dict.get("reference_images"), list) and len(params_dict["reference_images"]) > 0)
        )
        model_str, was_guarded = enforce_economy_tier_model_guard(
            modality,
            model_str,
            media_tier=getattr(batch.deps, "media_tier", "auto"),
            user_text=batch.deps.latest_user_text or batch.deps.goal,
            params=params_dict,
            prompt=prompt_str,
            ref_image_count=_cr_img_cnt,
            ref_video_count=_cr_vid_cnt,
            ref_audio_count=_cr_aud_cnt,
            has_image_refs=_cr_has_img_refs,
        )
        if was_guarded:
            is_auto_model = True

    _cids_cn: list[str] = []
    if (
        model_str is None
        and modality in ("image", "video", "audio", "text")
        and raw_op.get("attachment_index") is None
        and not direct_url
        and not (modality == "text" and text_str)
    ):
        _m_set = getattr(getattr(batch.deps, "models", None), "settings", None)
        _has_speech_c = (
            bool(
                _m_set.volcengine_speech_api_key
                or (_m_set.volcengine_speech_app_id and _m_set.volcengine_speech_access_token)
            )
            if _m_set is not None
            else None
        )
        _has_dashscope_audio_c = bool(_m_set.dashscope_api_key) if _m_set is not None else None
        _has_dashscope_key_c = bool(_m_set and _m_set.dashscope_api_key)
        _has_minimax_c = bool(_m_set and getattr(_m_set, "minimax_api_key", ""))
        _has_kling_c = bool(
            _m_set
            and (
                getattr(_m_set, "kling_api_key", "")
                or (getattr(_m_set, "kling_access_key", "") and getattr(_m_set, "kling_secret_key", ""))
            )
        )
        _has_deepseek_c = bool(_m_set.deepseek_api_key) if _m_set is not None else None
        _has_volc_icl_c = (
            bool(_has_speech_c and getattr(_m_set, "volcengine_icl_speaker_id", None)) if _m_set is not None else None
        )
        _aud_up_img = sum(1 for u in batch_ref_upstreams if u.node_type == "image") + sum(
            1 for pm in planned_up_modalities if pm == "image"
        )
        _aud_up_vid = sum(1 for u in batch_ref_upstreams if u.node_type == "video") + sum(
            1 for pm in planned_up_modalities if pm == "video"
        )
        _aud_up_aud = sum(1 for u in batch_ref_upstreams if u.node_type == "audio") + sum(
            1 for pm in planned_up_modalities if pm == "audio"
        )
        if modality == "audio":
            _cards_cn = await batch.get_character_cards()
            _cids_cn = batch.resolve_audio_op_character_ids(
                raw_op,
                params_dict,
                prompt_str,
                _cards_cn,
                multi_audio_batch=batch.create_counts.get("audio", 1) > 1,
            )
            model_str = resolve_audio_smart_default_with_cards(
                media_tier=getattr(batch.deps, "media_tier", "auto"),
                user_text=batch.deps.latest_user_text or batch.deps.goal,
                title=title,
                prompt=prompt_str,
                params=params_dict,
                batch_modality_count=max(1, batch.create_counts.get(modality, 1)),
                batch_has_video=batch.creates_video,
                upstream_image_ref_count=_aud_up_img,
                upstream_video_ref_count=_aud_up_vid,
                upstream_audio_ref_count=_aud_up_aud,
                has_multimodal_video_ref=(_aud_up_vid > 0),
                has_explicit_characters=bool(_cids_cn),
                remaining_budget_cny=batch.deps.cost.remaining_cny,
                dashscope_enabled=(
                    bool(_m_set.dashscope_api_key and _m_set.dashscope_base_url) if _m_set is not None else None
                ),
                dashscope_audio_enabled=_has_dashscope_audio_c,
                dashscope_key_enabled=_has_dashscope_key_c,
                ark_enabled=(bool(_m_set.volcengine_ark_api_key) if _m_set is not None else None),
                speech_enabled=_has_speech_c,
                volcengine_icl_enabled=_has_volc_icl_c,
                minimax_enabled=_has_minimax_c,
                kling_enabled=_has_kling_c,
                deepseek_enabled=(bool(_m_set.deepseek_api_key) if _m_set is not None else None),
                character_cards=_cards_cn,
                explicit_character_ids=_cids_cn,
            )
        else:
            model_str = resolve_smart_default_node_model(
                modality,
                media_tier=getattr(batch.deps, "media_tier", "auto"),
                user_text=batch.deps.latest_user_text or batch.deps.goal,
                title=title,
                prompt=prompt_str,
                params=params_dict,
                batch_modality_count=max(1, batch.create_counts.get(modality, 1)),
                batch_has_video=batch.creates_video,
                upstream_image_ref_count=_aud_up_img,
                upstream_video_ref_count=_aud_up_vid,
                upstream_audio_ref_count=_aud_up_aud,
                has_multimodal_video_ref=bool(modality == "video" and (_aud_up_vid > 0 or _aud_up_aud > 0)),
                has_explicit_characters=bool(getattr(batch.deps, "explicit_character_ids", None)),
                remaining_budget_cny=batch.deps.cost.remaining_cny,
                dashscope_enabled=(
                    bool(_m_set.dashscope_api_key and _m_set.dashscope_base_url) if _m_set is not None else None
                ),
                dashscope_audio_enabled=_has_dashscope_audio_c,
                dashscope_key_enabled=_has_dashscope_key_c,
                ark_enabled=(bool(_m_set.volcengine_ark_api_key) if _m_set is not None else None),
                speech_enabled=_has_speech_c,
                volcengine_icl_enabled=_has_volc_icl_c,
                minimax_enabled=_has_minimax_c,
                kling_enabled=_has_kling_c,
                deepseek_enabled=_has_deepseek_c,
            )
        is_auto_model = True
    if raw_op.get("character_ids") is not None or "character_ids" in params_dict:
        raw_cn_cid_toks = _as_str_list(raw_op.get("character_ids")) + _as_str_list(params_dict.get("character_ids"))
        if raw_cn_cid_toks:
            if not _cids_cn:
                _cards_cn_exp = await batch.get_character_cards()
                _cids_cn = batch.resolve_audio_op_character_ids(
                    raw_op,
                    params_dict,
                    prompt_str,
                    _cards_cn_exp,
                    multi_audio_batch=batch.create_counts.get(modality, 1) > 1,
                )
            if _cids_cn:
                params_dict["_explicit_character_ids"] = list(_cids_cn)
        else:
            params_dict.pop("_explicit_character_ids", None)
    if (
        modality == "audio"
        and not str(params_dict.get("purpose") or "").strip()
        and raw_op.get("attachment_index") is None
        and not direct_url
    ):
        _has_aud_ref_cn = bool(
            any(u.node_type == "audio" for u in batch_ref_upstreams)
            or any(pm == "audio" for pm in planned_up_modalities)
        )
        inferred_aud_purpose = _infer_audio_node_purpose_from_text(
            title,
            prompt_str,
            params_dict,
            model_spec=model_str,
            has_audio_ref=_has_aud_ref_cn,
            has_char_cards=bool(_cids_cn),
        )
        if inferred_aud_purpose:
            params_dict["purpose"] = inferred_aud_purpose
    if modality == "video" and model_str:
        clamp_video_params_for_model(model_str, params_dict)
    card_color = raw_op.get("card_color") or raw_op.get("color")
    raw_pin = raw_op.get("pin_colors") if "pin_colors" in raw_op else raw_op.get("pin_color")
    bible_ratio_cn: str | None = None
    if (
        modality in ("image", "video")
        and not str(params_dict.get("ratio") or params_dict.get("aspect_ratio") or "").strip()
        and not _coerce_param_bool(params_dict.get("ignore_production_bible"))
    ):
        bible_ratio_cn = await batch.get_bible_default_ratio()
    est_w, est_h = _estimate_node_dimensions(modality, params_dict, text_str, default_ratio=bible_ratio_cn)

    active_nodes_now = [n for n in batch.all_nodes if n.id not in batch.removed_node_ids]
    if inferred_upstreams and not placement and anchor_nd is None:
        up_media_c = [u for u in inferred_upstreams if not is_group_node(u)]
        if up_media_c:
            up_min_y_c = min(float(u.position_y) for u in up_media_c)
            up_max_b_c = max(float(u.position_y) + get_node_dimensions(u)[1] for u in up_media_c)
            center_y_c = max(up_min_y_c, (up_min_y_c + up_max_b_c) / 2.0 - est_h / 2.0)
            up_grps_c = [_find_containing_group(u.id, active_nodes_now) for u in up_media_c]
            up_tgt_grp_c = (
                up_grps_c[0].id
                if (
                    up_grps_c
                    and up_grps_c[0] is not None
                    and all(g is not None and g.id == up_grps_c[0].id for g in up_grps_c)
                )
                else None
            )
            rx_c = compute_downstream_stage_x(
                up_media_c,
                active_nodes_now,
                gap_x=_DAG_COL_GAP_X,
                target_group_id=up_tgt_grp_c,
            )
            hdr_obs_c = _build_header_aware_obstacle_boxes(active_nodes_now, target_group_id=up_tgt_grp_c)
            px, py = _find_header_aware_pos(
                rx_c,
                center_y_c,
                active_nodes_now,
                w=est_w,
                h=est_h,
                target_group_id=up_tgt_grp_c,
                prefer_axis="column",
                precomputed_boxes=hdr_obs_c,
            )
        else:
            px, py = _compute_header_aware_semantic_position(
                placement=placement,
                anchor_node=anchor_nd,
                nodes=active_nodes_now,
                selected_ids=batch.deps.selected_node_ids,
                point_anchor=batch.deps.point_anchor,
                viewport_rect=batch.deps.viewport_rect,
                node_w=est_w,
                node_h=est_h,
                modality=modality,
                upstream_nodes=None,
            )
    else:
        px, py = _compute_header_aware_semantic_position(
            placement=placement,
            anchor_node=anchor_nd,
            nodes=active_nodes_now,
            selected_ids=batch.deps.selected_node_ids,
            point_anchor=batch.deps.point_anchor,
            viewport_rect=batch.deps.viewport_rect,
            node_w=est_w,
            node_h=est_h,
            modality=modality,
            upstream_nodes=inferred_upstreams or None,
        )

    cfg: dict[str, Any] = {
        "prompt": prompt_str,
        "params": params_dict,
        "model": model_str,
        "locked": False,
        "card_color": str(card_color) if card_color else None,
        "agent_name": badge["name"],
        "agent_color": badge["color"],
        "agent_role": badge["role_label"],
    }
    if is_auto_model:
        cfg["model_source"] = "auto"
    elif raw_model_in is not None and str(raw_model_in).strip() and model_str:
        cfg["model_source"] = "agent"
    if raw_pin is not None:
        norm_pins, _ = normalize_pin_colors(raw_pin)
        if norm_pins:
            cfg["pin_color"] = norm_pins[0]
            cfg["pin_colors"] = norm_pins

    out: dict[str, Any] = {}
    status_val = "idle"
    summary_val = ""
    version_val = 1

    if direct_url:
        now_iso = datetime.now(UTC).isoformat()
        direct_mime = _infer_direct_url_mime_type(direct_url, modality)
        ver_item: dict[str, Any] = {
            "version": 1,
            "url": direct_url,
            "mime_type": direct_mime,
            **({"thumbnail_url": direct_url} if modality == "image" else {}),
            **({"object_key": direct_obj_key} if direct_obj_key else {}),
            "prompt": prompt_str or "外部导入媒体",
            "created_at": now_iso,
        }
        out = {
            "url": direct_url,
            "mime_type": direct_mime,
            **({"thumbnail_url": direct_url} if modality == "image" else {}),
            **({"object_key": direct_obj_key} if direct_obj_key else {}),
            "active_version": 1,
            "versions": [ver_item],
        }
        _stamp_upload_provenance(cfg, out, [ver_item])
        status_val = "done"
        summary_val = f"外部导入媒体: {title}"

    att_idx = raw_op.get("attachment_index")
    if att_idx is not None and not out:
        parsed_att_idx, idx_err = _parse_attachment_index(att_idx, batch.deps.attachments)
        if idx_err is not None or parsed_att_idx is None:
            batch.results_lines.append(f"#{idx + 1} create_node 失败: {idx_err}")
            return
        att = batch.deps.attachments[parsed_att_idx]
        validated_att, val_err = await _validate_attachment_media(att, deps=batch.deps, db=batch.db)
        if val_err is not None or validated_att is None:
            batch.results_lines.append(f"#{idx + 1} create_node {val_err}")
            return
        att_url = str(validated_att["url"] or "").strip()
        att_thumb = str(validated_att["thumbnail_url"] or att_url).strip()
        att_obj_key = validated_att.get("object_key")
        default_att_mime = {
            "video": "video/mp4",
            "audio": "audio/mpeg",
            "image": "image/png",
            "text": "text/plain",
        }.get(modality, "image/png")
        raw_att_mime = str(validated_att.get("mime_type") or "").strip()
        if not raw_att_mime or raw_att_mime.lower() == "application/octet-stream":
            url_path_clean = att_url.split("#", 1)[0].split("?", 1)[0]
            guessed_mime = (mimetypes.guess_type(url_path_clean)[0] or "").strip()
            if guessed_mime:
                raw_att_mime = guessed_mime
            elif raw_att_mime.lower() == "application/octet-stream":
                raw_att_mime = ""
        att_mime = raw_att_mime or default_att_mime
        att_media_type = _infer_attachment_media_type(att, att_mime)
        if (att_media_type in ("image", "video", "audio", "text") and att_media_type != modality) or (
            att_media_type == "file" and modality in ("image", "video", "audio")
        ):
            batch.results_lines.append(
                f"#{idx + 1} create_node 失败: 附件类型 ({att_media_type}) 与目标节点类型 ({modality}) 不匹配"
            )
            return

        att_asset_id: str | None = None
        matched_att_ast: Asset | None = None
        raw_att_aid = str(att.get("asset_id") or att.get("id") or "").strip()
        if raw_att_aid:
            cand_att_ast = await batch.db.get(Asset, raw_att_aid)
            if cand_att_ast is not None:
                cand_att_canvas = (
                    await batch.db.get(Canvas, cand_att_ast.canvas_id)
                    if (cand_att_ast.canvas_id and cand_att_ast.canvas_id != batch.canvas.id)
                    else (batch.canvas if cand_att_ast.canvas_id == batch.canvas.id else None)
                )
                cand_auth_cids: set[str] = set()
                if (
                    cand_att_canvas is not None
                    and cand_att_canvas.id != batch.canvas.id
                    and batch.deps.requester_user_id
                ):
                    from app.services.canvas_access import has_canvas_access

                    if await has_canvas_access(batch.db, cand_att_canvas, batch.deps.requester_user_id):
                        cand_auth_cids.add(cand_att_canvas.id)
                acc_tids_att = await batch.accessible_team_ids()
                if _is_asset_authorized(
                    cand_att_ast,
                    canvas=batch.canvas,
                    requester_user_id=batch.deps.requester_user_id,
                    asset_canvas=cand_att_canvas,
                    authorized_canvas_ids=cand_auth_cids,
                    accessible_team_ids=acc_tids_att,
                ):
                    key_match = bool(
                        att_obj_key
                        and cand_att_ast.object_key
                        and str(cand_att_ast.object_key).strip().lower() == str(att_obj_key).lower()
                    )
                    url_match = bool(
                        not att_obj_key and att_url and str(cand_att_ast.public_url or "").strip() == att_url
                    )
                    if key_match or url_match:
                        att_asset_id = cand_att_ast.id
                        matched_att_ast = cand_att_ast

        ver_entry: dict[str, Any] = {
            "version": 1,
            "url": att_url,
            "thumbnail_url": att_thumb,
            "mime_type": att_mime,
            "prompt": title,
            "created_at": datetime.now(UTC).isoformat(),
        }
        if att_obj_key:
            ver_entry["object_key"] = att_obj_key
        if att_asset_id:
            ver_entry["asset_id"] = att_asset_id

        out = {
            "url": att_url,
            "thumbnail_url": att_thumb,
            "mime_type": att_mime,
            "active_version": 1,
            "versions": [ver_entry],
        }
        if att_obj_key:
            out["object_key"] = att_obj_key
        if att_asset_id:
            out["asset_id"] = att_asset_id
        matched_att_meta = dict(matched_att_ast.meta or {}) if matched_att_ast is not None else {}
        att_is_generated = bool(
            str(att.get("source") or "").strip().lower() == "generated"
            or str(att.get("generation_provider") or "").strip()
            or str(att.get("vendor_task_id") or "").strip()
            or bool(att.get("is_generated"))
            or str(matched_att_meta.get("source") or "").strip().lower() == "generated"
            or str(matched_att_meta.get("generation_provider") or "").strip()
            or str(matched_att_meta.get("vendor_task_id") or "").strip()
        )
        if not att_is_generated:
            _stamp_upload_provenance(cfg, out, [ver_entry])
        status_val = "done"
        summary_val = f"来自附件: {title}"

    asset_id = str(raw_op.get("asset_id") or "").strip()
    if asset_id and not out:
        from app.services.canvas_access import has_canvas_access

        ast = await batch.db.get(Asset, asset_id)
        ast_canvas = (
            await batch.db.get(Canvas, ast.canvas_id)
            if (ast is not None and ast.canvas_id and ast.canvas_id != batch.canvas.id)
            else (batch.canvas if (ast is not None and ast.canvas_id == batch.canvas.id) else None)
        )
        authorized_cids: set[str] = set()
        if (
            ast_canvas is not None
            and ast_canvas.id != batch.canvas.id
            and batch.deps.requester_user_id
            and await has_canvas_access(batch.db, ast_canvas, batch.deps.requester_user_id)
        ):
            authorized_cids.add(ast_canvas.id)
        acc_tids_c = await batch.accessible_team_ids()
        if ast is None or not _is_asset_authorized(
            ast,
            canvas=batch.canvas,
            requester_user_id=batch.deps.requester_user_id,
            asset_canvas=ast_canvas,
            authorized_canvas_ids=authorized_cids,
            accessible_team_ids=acc_tids_c,
        ):
            batch.results_lines.append(f"#{idx + 1} create_node 失败: 素材不存在或无权访问 ({asset_id})")
            return
        ast_media_type = str(ast.media_type or "").strip().lower()
        if ast_media_type in ("image", "video", "audio", "text") and ast_media_type != modality:
            batch.results_lines.append(
                f"#{idx + 1} create_node 失败: 素材类型 ({ast_media_type}) "
                f"与目标节点类型 ({modality}) 不匹配 ({asset_id})"
            )
            return
        ast_meta = dict(ast.meta or {})
        ast_text = str(ast_meta.get("text") or "").strip()
        ast_url = ast.public_url if not ast.public_url.startswith("node://") else ""
        out = {
            "url": ast_url,
            "thumbnail_url": ast.thumbnail_url or ast.public_url,
            "asset_id": ast.id,
            "object_key": ast.object_key,
            "mime_type": ast.mime_type,
            "active_version": 1,
            "versions": [
                {
                    "version": 1,
                    "url": ast_url,
                    **({"text": ast_text} if ast_text else {}),
                    "prompt": title,
                    "created_at": datetime.now(UTC).isoformat(),
                }
            ],
        }
        if ast_text:
            out["text"] = ast_text
        status_val = "done"
        summary_val = ast_text[:110] if ast_text else f"素材库引用: {title}"

    if modality == "text" and text_str and not out:
        out = {
            "text": text_str,
            "mime_type": "text/markdown",
            "active_version": 1,
            "versions": [
                {
                    "version": 1,
                    "text": text_str,
                    "prompt": prompt_str or title,
                    "created_at": datetime.now(UTC).isoformat(),
                }
            ],
        }
        status_val = "done"
        summary_val = text_str.replace("\n", " ")[:110]

    new_node = CanvasNode(
        id=generate_id("nod"),
        canvas_id=batch.deps.canvas_id,
        node_type=modality,
        title=title,
        status=status_val,
        execution_mode="agent",
        position_x=px,
        position_y=py,
        width=est_w,
        height=est_h,
        config=cfg,
        output=out,
        summary=summary_val,
        version=version_val,
    )
    batch.db.add(new_node)
    batch.all_nodes.append(new_node)
    batch.by_id[new_node.id] = new_node
    batch.created_node_ids.add(new_node.id)
    if placement or anchor_tok:
        batch.explicitly_positioned_nids.add(new_node.id)
    batch.record_op_node(idx, new_node.id)
    alias = batch.deps.aliases.register_node(new_node, ref=ref)
    batch.upserted_nodes[new_node.id] = new_node
    batch.touch(new_node.id)

    eff_enroll_anchor = anchor_nd
    if eff_enroll_anchor is None and inferred_upstreams:
        inferred_grps = [
            _find_containing_group(u.id, batch.all_nodes, batch.removed_node_ids) for u in inferred_upstreams
        ]
        if inferred_grps[0] is not None and all(g is not None and g.id == inferred_grps[0].id for g in inferred_grps):
            eff_enroll_anchor = inferred_upstreams[0]
    batch.auto_enroll_derived_node(eff_enroll_anchor, new_node, placement)

    batch.new_changeset_entries.append({"kind": "create_node", "node_id": new_node.id, "title": new_node.title})
    model_note = f" [模型:{format_node_model_label(model_str)}]" if model_str else ""
    key_warn_note = batch.build_unconfigured_model_warning(modality, model_str, is_auto_model)
    batch.results_lines.append(
        f"#{idx + 1} 已创建 {modality} 节点 {alias}「{title}」@({int(px)},{int(py)}){model_note}{key_warn_note}"
    )
    batch.summary_tags.append(f"新建{_short_step_title(title)}")


async def dispatch_update_node(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    target = batch.resolve_node(str(raw_op.get("target") or ""))
    if target is None or is_group_node(target):
        hint = _format_missing_node_hint(
            raw_op.get("target"),
            batch.all_nodes,
            batch.removed_node_ids,
            batch.deps.aliases,
            want_group=False,
        )
        batch.results_lines.append(f"#{idx + 1} update_node 失败: 未找到目标节点{hint}")
        return
    err = await _check_node_writable(target, batch.deps)
    if err:
        batch.results_lines.append(f"#{idx + 1} update_node 拒绝: {err}")
        return

    before = _node_snapshot(target)
    if raw_op.get("title") is not None:
        target.title = str(raw_op["title"]).strip()[:200] or target.title

    cfg = dict(target.config or {})
    raw_params_patch = dict(raw_op["params"]) if isinstance(raw_op.get("params"), dict) else None
    base_upd_p = dict(cfg.get("params") or {})
    persisted_upd_cids = _as_str_list(base_upd_p.get("_explicit_character_ids"))
    has_explicit_upd_cids = (raw_op.get("character_ids") is not None) or (
        isinstance(raw_params_patch, dict) and "character_ids" in raw_params_patch
    )
    if has_explicit_upd_cids:
        if isinstance(raw_params_patch, dict):
            raw_params_patch.pop("_explicit_character_ids", None)
        raw_upd_cid_toks = _as_str_list(raw_op.get("character_ids")) + (
            _as_str_list(raw_params_patch.get("character_ids")) if isinstance(raw_params_patch, dict) else []
        )
        if raw_upd_cid_toks:
            _cards_upd_exp = await batch.get_character_cards()
            norm_upd_cids = batch.normalize_explicit_character_ids_tokens(raw_upd_cid_toks, _cards_upd_exp)
            if norm_upd_cids:
                base_upd_p["_explicit_character_ids"] = norm_upd_cids
            else:
                base_upd_p.pop("_explicit_character_ids", None)
        else:
            base_upd_p.pop("_explicit_character_ids", None)
        cfg["params"] = base_upd_p
    elif "prompt" in raw_op and raw_op.get("prompt") is not None and persisted_upd_cids:
        _cards_upd_p = await batch.get_character_cards()
        prompt_matched_u = [
            str(c.get("id") or "").strip()
            for c in match_character_cards_in_prompt(str(raw_op["prompt"]), _cards_upd_p, explicit_ids=None)
            if isinstance(c, dict) and str(c.get("id") or "").strip()
        ]
        if prompt_matched_u:
            base_upd_p["_explicit_character_ids"] = prompt_matched_u
        else:
            base_upd_p["_explicit_character_ids"] = list(persisted_upd_cids)
        cfg["params"] = base_upd_p
    model_switch_note = ""
    if "model" in raw_op:
        upd_ref_img_cnt = 0
        upd_frame_img_cnt = 0
        upd_has_lf_edge = False
        upd_ref_vid_cnt = 0
        upd_ref_aud_cnt = 0
        upd_has_mm_vid_ref = False
        for ce in batch.all_edges:
            if ce.id in batch.removed_edge_ids or ce.target_node_id != target.id or _is_derived_provenance_edge(ce):
                continue
            if ce.source_node_id in batch.removed_node_ids:
                continue
            src_nd = batch.by_id.get(ce.source_node_id)
            if src_nd is None:
                continue
            ce_meta = ce.edge_meta if isinstance(getattr(ce, "edge_meta", None), dict) else {}
            ce_slot, _ = normalize_edge_slot(ce_meta.get("slot"))
            if ce_slot in ("first_frame", "last_frame"):
                if src_nd.node_type == "image":
                    upd_frame_img_cnt += 1
                if ce_slot == "last_frame":
                    upd_has_lf_edge = True
                continue
            if ce_slot in ("audio_drive", "video_ref"):
                upd_has_mm_vid_ref = True
            if src_nd.node_type == "image":
                upd_ref_img_cnt += 1
            elif src_nd.node_type == "video":
                upd_ref_vid_cnt += 1
                if target.node_type in ("video", "audio"):
                    upd_has_mm_vid_ref = True
            elif src_nd.node_type == "audio":
                upd_ref_aud_cnt += 1
                if target.node_type == "video":
                    upd_has_mm_vid_ref = True

        raw_upd_m = raw_op.get("model")
        locked_models_u = getattr(batch.deps, "approval_user_locked_models", None) or {}
        raw_locked_user_m = str(locked_models_u.get(target.id) or "").strip() if target.id in locked_models_u else ""
        norm_locked_user_m, _ = (
            normalize_node_model_spec(target.node_type, raw_locked_user_m) if raw_locked_user_m else (None, None)
        )
        locked_user_m = norm_locked_user_m or raw_locked_user_m

        if raw_upd_m is None or str(raw_upd_m).strip().lower() in ("", "none", "null", "default", "auto"):
            if locked_user_m:
                cfg["model"] = locked_user_m
                cfg["model_source"] = "user"
                model_switch_note = (
                    f", 已保留用户在审批卡手动选定的模型 {format_node_model_label(locked_user_m)}"
                    "（同轮勿擅自改回原模型）"
                )
            else:
                upd_prompt_s = str(
                    raw_op.get("prompt") if raw_op.get("prompt") is not None else cfg.get("prompt") or ""
                )
                upd_params_d = {
                    **dict(cfg.get("params") or {}),
                    **(dict(raw_op["params"]) if isinstance(raw_op.get("params"), dict) else {}),
                }
                if target.node_type == "video" and isinstance(raw_op.get("params"), dict):
                    sync_video_mode_params(upd_params_d, raw_op["params"])
                _m_set_u = getattr(getattr(batch.deps, "models", None), "settings", None)
                _has_speech_u = (
                    bool(
                        _m_set_u.volcengine_speech_api_key
                        or (_m_set_u.volcengine_speech_app_id and _m_set_u.volcengine_speech_access_token)
                    )
                    if _m_set_u is not None
                    else None
                )
                _has_dashscope_audio_u = bool(_m_set_u.dashscope_api_key) if _m_set_u is not None else None
                _has_ds_key_u = bool(_m_set_u and _m_set_u.dashscope_api_key)
                _has_mm_u = bool(_m_set_u and getattr(_m_set_u, "minimax_api_key", ""))
                _has_kl_u = bool(
                    _m_set_u
                    and (
                        getattr(_m_set_u, "kling_api_key", "")
                        or (getattr(_m_set_u, "kling_access_key", "") and getattr(_m_set_u, "kling_secret_key", ""))
                    )
                )
                _has_deepseek_u = bool(_m_set_u.deepseek_api_key) if _m_set_u is not None else None
                _has_volc_icl_u = (
                    bool(_has_speech_u and getattr(_m_set_u, "volcengine_icl_speaker_id", None))
                    if _m_set_u is not None
                    else None
                )
                if target.node_type == "audio":
                    _cards_u = await batch.get_character_cards()
                    _cids_u = batch.resolve_audio_op_character_ids(
                        raw_op,
                        upd_params_d,
                        upd_prompt_s,
                        _cards_u,
                        multi_audio_batch=False,
                    )
                    def_m = resolve_audio_smart_default_with_cards(
                        media_tier=getattr(batch.deps, "media_tier", "auto"),
                        user_text=batch.deps.latest_user_text or batch.deps.goal,
                        title=target.title or "",
                        prompt=upd_prompt_s,
                        params=upd_params_d,
                        upstream_image_ref_count=upd_ref_img_cnt,
                        upstream_video_ref_count=upd_ref_vid_cnt,
                        upstream_audio_ref_count=upd_ref_aud_cnt,
                        has_multimodal_video_ref=upd_has_mm_vid_ref,
                        has_explicit_characters=bool(_cids_u),
                        is_refining_existing_output=_node_has_content(target),
                        remaining_budget_cny=batch.deps.cost.remaining_cny,
                        dashscope_enabled=(
                            bool(_m_set_u.dashscope_api_key and _m_set_u.dashscope_base_url)
                            if _m_set_u is not None
                            else None
                        ),
                        dashscope_audio_enabled=_has_dashscope_audio_u,
                        dashscope_key_enabled=_has_ds_key_u,
                        ark_enabled=(bool(_m_set_u.volcengine_ark_api_key) if _m_set_u is not None else None),
                        speech_enabled=_has_speech_u,
                        volcengine_icl_enabled=_has_volc_icl_u,
                        minimax_enabled=_has_mm_u,
                        kling_enabled=_has_kl_u,
                        deepseek_enabled=(bool(_m_set_u.deepseek_api_key) if _m_set_u is not None else None),
                        character_cards=_cards_u,
                        explicit_character_ids=_cids_u,
                    )
                elif target.node_type in ("image", "video", "text"):
                    def_m = resolve_smart_default_node_model(
                        target.node_type,
                        media_tier=getattr(batch.deps, "media_tier", "auto"),
                        user_text=batch.deps.latest_user_text or batch.deps.goal,
                        title=target.title or "",
                        prompt=upd_prompt_s,
                        params=upd_params_d,
                        upstream_image_ref_count=upd_ref_img_cnt,
                        upstream_video_ref_count=upd_ref_vid_cnt,
                        upstream_audio_ref_count=upd_ref_aud_cnt,
                        has_multimodal_video_ref=upd_has_mm_vid_ref,
                        has_explicit_characters=bool(getattr(batch.deps, "explicit_character_ids", None)),
                        is_refining_existing_output=_node_has_content(target),
                        remaining_budget_cny=batch.deps.cost.remaining_cny,
                        dashscope_enabled=(
                            bool(_m_set_u.dashscope_api_key and _m_set_u.dashscope_base_url)
                            if _m_set_u is not None
                            else None
                        ),
                        dashscope_audio_enabled=_has_dashscope_audio_u,
                        dashscope_key_enabled=_has_ds_key_u,
                        ark_enabled=(bool(_m_set_u.volcengine_ark_api_key) if _m_set_u is not None else None),
                        speech_enabled=_has_speech_u,
                        volcengine_icl_enabled=_has_volc_icl_u,
                        minimax_enabled=_has_mm_u,
                        kling_enabled=_has_kl_u,
                        deepseek_enabled=_has_deepseek_u,
                    )
                else:
                    def_m = get_default_node_model_spec(target.node_type)
                cfg["model"] = def_m
                cfg["model_source"] = "auto"
                model_switch_note = f", 模型→{format_node_model_label(def_m)}"
        else:
            norm_upd_m, upd_m_err = normalize_node_model_spec(target.node_type, raw_upd_m)
            if upd_m_err is not None:
                batch.results_lines.append(f"#{idx + 1} update_node 失败: {upd_m_err}")
                return
            if locked_user_m:
                cfg["model"] = locked_user_m
                cfg["model_source"] = "user"
                if norm_upd_m is None or norm_upd_m != locked_user_m:
                    model_switch_note = (
                        f", 已保留用户在审批卡手动选定的模型 {format_node_model_label(locked_user_m)}"
                        "（同轮勿擅自改回原模型）"
                    )
                else:
                    model_switch_note = f", 模型→{format_node_model_label(locked_user_m)}"
            else:
                was_upd_guarded = False
                eff_upd_params = {
                    **dict(cfg.get("params") or {}),
                    **(dict(raw_op["params"]) if isinstance(raw_op.get("params"), dict) else {}),
                }
                if target.node_type == "video" and isinstance(raw_op.get("params"), dict):
                    sync_video_mode_params(eff_upd_params, raw_op["params"])
                if norm_upd_m is not None and target.node_type in ("image", "video", "audio"):
                    eff_upd_prompt = str(
                        raw_op["prompt"] if raw_op.get("prompt") is not None else (cfg.get("prompt") or "")
                    )
                    eff_upd_guard_imgs = (
                        max(upd_ref_img_cnt + upd_frame_img_cnt, 0) if target.node_type == "video" else upd_ref_img_cnt
                    )
                    eff_upd_guard_p = (
                        {**eff_upd_params, "last_frame_url": "__connected_last_frame__"}
                        if (
                            target.node_type == "video" and upd_has_lf_edge and not eff_upd_params.get("last_frame_url")
                        )
                        else eff_upd_params
                    )
                    eff_upd_has_imgs = bool(
                        eff_upd_guard_imgs > 0
                        or str(eff_upd_params.get("first_frame_url") or eff_upd_params.get("first_frame") or "").strip()
                        or str(eff_upd_params.get("last_frame_url") or eff_upd_params.get("last_frame") or "").strip()
                        or (
                            isinstance(eff_upd_params.get("reference_images"), list)
                            and len(eff_upd_params["reference_images"]) > 0
                        )
                    )
                    norm_upd_m, was_upd_guarded = enforce_economy_tier_model_guard(
                        target.node_type,
                        norm_upd_m,
                        media_tier=getattr(batch.deps, "media_tier", "auto"),
                        user_text=batch.deps.latest_user_text or batch.deps.goal,
                        params=eff_upd_guard_p,
                        prompt=eff_upd_prompt,
                        ref_image_count=eff_upd_guard_imgs,
                        ref_video_count=upd_ref_vid_cnt,
                        ref_audio_count=upd_ref_aud_cnt,
                        has_image_refs=eff_upd_has_imgs,
                    )
                cfg["model"] = norm_upd_m
                if was_upd_guarded:
                    cfg["model_source"] = "auto"
                else:
                    cfg["model_source"] = "agent"
                if norm_upd_m:
                    upd_key_warn = batch.build_unconfigured_model_warning(target.node_type, norm_upd_m, was_upd_guarded)
                    model_switch_note = f", 模型→{format_node_model_label(norm_upd_m)}{upd_key_warn}"
    if raw_op.get("prompt") is not None:
        cfg["prompt"] = str(raw_op["prompt"])
    if raw_params_patch is not None:
        merged_upd_p = {**dict(cfg.get("params") or {}), **raw_params_patch}
        if target.node_type == "video":
            clamp_upd_vid_m = (
                None
                if (
                    "model" not in raw_op
                    and str(cfg.get("model_source") or "").strip().lower() == "auto"
                    and not bool(cfg.get("locked"))
                )
                else str(cfg.get("model") or "")
            )
            sync_video_mode_params(merged_upd_p, raw_params_patch, model_spec=clamp_upd_vid_m)
        cfg["params"] = merged_upd_p
    elif target.node_type == "video" and "model" in raw_op and cfg.get("model"):
        merged_upd_p = dict(cfg.get("params") or {})
        clamp_video_params_for_model(str(cfg.get("model") or ""), merged_upd_p)
        cfg["params"] = merged_upd_p
    if target.node_type == "audio":
        aud_params = dict(cfg.get("params") or {})
        aud_params_changed = False
        if raw_params_patch is not None:
            patched_purpose = str(raw_params_patch.get("purpose") or "").strip().lower()
            has_explicit_task_type = bool(str(raw_params_patch.get("audio_task_type") or "").strip())
            if patched_purpose in ("voice", "music", "sfx") and not has_explicit_task_type:
                aud_params["audio_task_type"] = "generate"
                for stale_k in (
                    "dubbing_config",
                    "target_language",
                    "dialogue_enhancement",
                    "glossaries",
                    "custom_subtitle",
                ):
                    aud_params.pop(stale_k, None)
                aud_params_changed = True
            elif patched_purpose in ("separate", "split", "stem", "stems") and not has_explicit_task_type:
                aud_params["audio_task_type"] = "separate"
                for stale_k in (
                    "dubbing_config",
                    "target_language",
                    "dialogue_enhancement",
                    "glossaries",
                    "custom_subtitle",
                ):
                    aud_params.pop(stale_k, None)
                aud_params_changed = True
            elif patched_purpose in ("dubbing", "dub", "translate_dub") and not has_explicit_task_type:
                aud_params["audio_task_type"] = "dubbing"
                aud_params_changed = True
        if "model" in raw_op:
            eff_aud_m = str(cfg.get("model") or "").strip()
            if eff_aud_m and not is_seed_audio_1_5_model(eff_aud_m):
                for stale_k in (
                    "audio_task_type",
                    "dubbing_config",
                    "target_language",
                    "dialogue_enhancement",
                    "glossaries",
                    "custom_subtitle",
                    "include_video",
                ):
                    if stale_k in aud_params:
                        aud_params.pop(stale_k, None)
                        aud_params_changed = True
                cur_purpose = str(aud_params.get("purpose") or "").strip().lower()
                if cur_purpose in (
                    "separate",
                    "split",
                    "stem",
                    "stems",
                    "dubbing",
                    "dub",
                    "translate_dub",
                ):
                    aud_params["purpose"] = "voice"
                    aud_params_changed = True
        if aud_params_changed:
            cfg["params"] = aud_params
        if (
            "model" not in raw_op
            and target.status == "idle"
            and not _node_has_content(target)
            and cfg.get("model_source") == "auto"
            and target.id not in (getattr(batch.deps, "approval_user_locked_models", None) or {})
            and (raw_op.get("prompt") is not None or raw_params_patch is not None)
        ):
            auto_u_img = 0
            auto_u_vid = 0
            auto_u_aud = 0
            for ce_au in batch.all_edges:
                if (
                    ce_au.id in batch.removed_edge_ids
                    or ce_au.target_node_id != target.id
                    or ce_au.source_node_id in batch.removed_node_ids
                    or _is_derived_provenance_edge(ce_au)
                ):
                    continue
                sn_au = batch.by_id.get(ce_au.source_node_id)
                if sn_au is None or is_group_node(sn_au):
                    continue
                if sn_au.node_type == "image":
                    auto_u_img += 1
                elif sn_au.node_type == "video":
                    auto_u_vid += 1
                elif sn_au.node_type == "audio":
                    auto_u_aud += 1
            _m_set_au = getattr(getattr(batch.deps, "models", None), "settings", None)
            _has_speech_au = (
                bool(
                    _m_set_au.volcengine_speech_api_key
                    or (_m_set_au.volcengine_speech_app_id and _m_set_au.volcengine_speech_access_token)
                )
                if _m_set_au is not None
                else None
            )
            _cards_au = await batch.get_character_cards()
            _prompt_au = str(cfg.get("prompt") or "")
            _params_au = dict(cfg.get("params") or {})
            _cids_au = batch.resolve_audio_op_character_ids(
                raw_op,
                _params_au,
                _prompt_au,
                _cards_au,
                multi_audio_batch=False,
            )
            refreshed_au_m = resolve_audio_smart_default_with_cards(
                media_tier=getattr(batch.deps, "media_tier", "auto"),
                user_text=batch.deps.latest_user_text or batch.deps.goal,
                title=target.title or "",
                prompt=_prompt_au,
                params=_params_au,
                upstream_image_ref_count=auto_u_img,
                upstream_video_ref_count=auto_u_vid,
                upstream_audio_ref_count=auto_u_aud,
                has_multimodal_video_ref=(auto_u_vid > 0),
                has_explicit_characters=bool(_cids_au),
                remaining_budget_cny=batch.deps.cost.remaining_cny,
                dashscope_enabled=(
                    bool(_m_set_au.dashscope_api_key and _m_set_au.dashscope_base_url)
                    if _m_set_au is not None
                    else None
                ),
                dashscope_audio_enabled=(bool(_m_set_au.dashscope_api_key) if _m_set_au is not None else None),
                dashscope_key_enabled=bool(_m_set_au and _m_set_au.dashscope_api_key),
                ark_enabled=(bool(_m_set_au.volcengine_ark_api_key) if _m_set_au is not None else None),
                speech_enabled=_has_speech_au,
                volcengine_icl_enabled=(
                    bool(_has_speech_au and getattr(_m_set_au, "volcengine_icl_speaker_id", None))
                    if _m_set_au is not None
                    else None
                ),
                minimax_enabled=bool(_m_set_au and getattr(_m_set_au, "minimax_api_key", "")),
                kling_enabled=bool(
                    _m_set_au
                    and (
                        getattr(_m_set_au, "kling_api_key", "")
                        or (getattr(_m_set_au, "kling_access_key", "") and getattr(_m_set_au, "kling_secret_key", ""))
                    )
                ),
                deepseek_enabled=(bool(_m_set_au.deepseek_api_key) if _m_set_au is not None else None),
                character_cards=_cards_au,
                explicit_character_ids=_cids_au,
            )
            if refreshed_au_m and refreshed_au_m != cfg.get("model"):
                cfg["model"] = refreshed_au_m
                model_switch_note = f", 模型→{format_node_model_label(refreshed_au_m)}"
        aud_params = dict(cfg.get("params") or {})
        if reconcile_voice_params(
            aud_params, (target.config or {}).get("model"), cfg.get("model"), base_upd_p, raw_params_patch
        ):
            model_switch_note += "，已清除旧模型音色，请在生成前核对或重选音色"
        if aud_params != (cfg.get("params") or {}):
            cfg["params"] = aud_params
    if "card_color" in raw_op or "color" in raw_op:
        cfg["card_color"] = raw_op.get("card_color") or raw_op.get("color")
    target.config = cfg
    flag_modified(target, "config")

    new_text = raw_op.get("text") if raw_op.get("text") is not None else raw_op.get("content")
    if new_text is not None and target.node_type == "text":
        new_text_str = str(new_text)
        out = dict(target.output or {})
        prev_versions = list(out.get("versions") or [])
        has_prior_text = bool(prev_versions or out.get("text") or out.get("url"))
        next_ver = (
            max(
                int(target.version or 0) if has_prior_text else 0,
                *(int(v.get("version") or 0) for v in prev_versions),
                0,
            )
            + 1
        )
        prev_versions.append(
            {
                "version": next_ver,
                "text": new_text_str,
                "prompt": str(cfg.get("prompt") or target.title),
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
        out.update(
            {
                "text": new_text_str,
                "active_version": next_ver,
                "versions": prev_versions,
                "error": None,
            }
        )
        target.output = out
        target.version = next_ver
        target.status = "done"
        target.summary = new_text_str.replace("\n", " ")[:110]
        flag_modified(target, "output")

    batch.deps.aliases.register_node(target)
    batch.upserted_nodes[target.id] = target
    batch.touch(target.id)
    batch.new_changeset_entries.append(
        {
            "kind": "update_node",
            "node_id": target.id,
            "title": target.title,
            "before": before,
        }
    )
    al_t = batch.deps.aliases.alias_of(target.id)
    batch.results_lines.append(f"#{idx + 1} 已更新节点 {al_t}「{target.title}」(v{target.version}{model_switch_note})")
    batch.summary_tags.append("更新节点")
