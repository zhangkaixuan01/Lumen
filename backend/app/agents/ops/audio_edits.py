"""Transactional canvas operations: audio edits. The caller owns commit and publication."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import (
    _compute_header_aware_semantic_position,
    _extract_audio_purpose_from_node,
    _heal_legacy_audio_purpose,
    _is_node_upload_sourced,
    _stamp_upload_provenance,
)
from app.agents.ops.event_snapshots import _node_snapshot
from app.agents.ops.serializers import MODALITY_BADGES, _check_node_writable
from app.agents.ops.spatial import (
    _compute_semantic_position,
    _estimate_node_dimensions,
    _find_containing_group,
    get_node_dimensions,
)
from app.core.media_versions import append_edit
from app.models.asset import Asset
from app.models.base import generate_id
from app.models.canvas import CanvasNode


async def dispatch_audio_clip(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    s_res = batch.staged_media.get(idx)
    if not s_res or not s_res.get("ok"):
        err_msg = (s_res or {}).get("error") or "音频后期预处理失败"
        tag = "拒绝" if (s_res or {}).get("refused") else "失败"
        batch.results_lines.append(f"#{idx + 1} audio_clip {tag}: {err_msg}")
        return

    ref_ac = str(raw_op.get("ref") or "").strip() or None
    placement_ac = str(raw_op.get("placement") or "right_of").strip().lower()

    if s_res["mode"] == "concat":
        src_nodes_cat: list[CanvasNode] = []
        for tok_cat in list(s_res.get("target_tokens") or []):
            cand_c = batch.resolve_node(str(tok_cat))
            if cand_c is not None and not is_group_node(cand_c) and cand_c.node_type == "audio":
                src_nodes_cat.append(cand_c)
        if not src_nodes_cat:
            batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
            batch.results_lines.append(f"#{idx + 1} audio_clip 失败: 待拼接音频节点不存在")
            return
        anchor_cat = src_nodes_cat[0]
        stored_cat = s_res["stored"]
        cat_mime = str(s_res["mime_type"])
        cat_dur = float(s_res["duration"])
        aw_card, ah_card = get_node_dimensions(anchor_cat)
        px, py = _compute_semantic_position(
            placement=None if not raw_op.get("placement") else placement_ac,
            anchor_node=anchor_cat if raw_op.get("placement") else None,
            nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
            selected_ids=[],
            point_anchor=None,
            viewport_rect=batch.deps.viewport_rect,
            node_w=aw_card,
            node_h=ah_card,
            modality="audio",
            upstream_nodes=src_nodes_cat,
        )
        new_aid = generate_id("nod")
        a_title = (
            str(raw_op.get("title") or "").strip()[:200] or f"{anchor_cat.title} 等{len(src_nodes_cat)}段合并参考音"
        )
        ast = Asset(
            id=generate_id("ast"),
            canvas_id=batch.deps.canvas_id,
            media_type="audio",
            storage_provider=stored_cat.provider,
            object_key=stored_cat.object_key,
            public_url=stored_cat.public_url,
            thumbnail_url=None,
            mime_type=cat_mime,
            file_size=stored_cat.size,
            meta={
                "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                "source_node_id": new_aid,
                "title": a_title,
                "saved": False,
            },
        )
        batch.db.add(ast)
        now_iso = datetime.now(UTC).isoformat()
        inherited_cat_purpose_c = next(
            (p for s_nd in src_nodes_cat if (p := _extract_audio_purpose_from_node(s_nd))),
            "",
        )
        base_out = {
            "url": stored_cat.public_url,
            "object_key": stored_cat.object_key,
            "asset_id": ast.id,
            "mime_type": cat_mime,
            "size_bytes": stored_cat.size,
            "duration": cat_dur,
            **({"purpose": inherited_cat_purpose_c} if inherited_cat_purpose_c else {}),
        }
        badge_aud = MODALITY_BADGES["audio"]
        aud_nd = CanvasNode(
            id=new_aid,
            canvas_id=batch.deps.canvas_id,
            node_type="audio",
            title=a_title,
            status="done",
            execution_mode="agent",
            position_x=px,
            position_y=py,
            width=aw_card,
            height=ah_card,
            config={
                "prompt": a_title,
                "params": ({"purpose": inherited_cat_purpose_c} if inherited_cat_purpose_c else {}),
                "model": None,
                "locked": False,
                "agent_name": badge_aud["name"],
                "agent_color": badge_aud["color"],
                "agent_role": badge_aud["role_label"],
            },
            output={
                **base_out,
                "active_version": 1,
                "versions": [
                    {
                        "version": 1,
                        "prompt": a_title,
                        "created_at": now_iso,
                        **base_out,
                    }
                ],
                "error": None,
            },
            summary=f"{a_title} ({cat_dur}s)"[:110],
            version=1,
        )
        batch.db.add(aud_nd)
        batch.all_nodes.append(aud_nd)
        batch.by_id[aud_nd.id] = aud_nd
        batch.created_node_ids.add(aud_nd.id)
        batch.record_op_node(idx, aud_nd.id)
        al_new_a = batch.deps.aliases.register_node(aud_nd, ref=ref_ac)
        if ref_ac:
            batch.deps.aliases.bind_ref(ref_ac, aud_nd.id)
        batch.upserted_nodes[aud_nd.id] = aud_nd
        batch.touch(aud_nd.id)
        seen_src_cat_ids: set[str] = set()
        for src_c in src_nodes_cat:
            if src_c.id not in seen_src_cat_ids:
                seen_src_cat_ids.add(src_c.id)
                batch.create_edge_internal(src_c.id, aud_nd.id, edge_meta={"relation": "derived"})
        src_cat_grps = [_find_containing_group(u.id, batch.all_nodes, batch.removed_node_ids) for u in src_nodes_cat]
        if (
            src_cat_grps
            and src_cat_grps[0] is not None
            and all(g is not None and g.id == src_cat_grps[0].id for g in src_cat_grps)
        ):
            batch.auto_enroll_derived_node(anchor_cat, aud_nd, placement_ac)
        batch.new_changeset_entries.append(
            {
                "kind": "create_asset",
                "asset_id": ast.id,
                "linked_node_id": aud_nd.id,
                "created_storage_object": True,
            }
        )
        batch.new_changeset_entries.append({"kind": "create_node", "node_id": aud_nd.id, "title": aud_nd.title})
        batch.results_lines.append(
            f"#{idx + 1} 已拼接 {len(src_nodes_cat)} 段音频为新节点 "
            f"{al_new_a}「{a_title}」({cat_dur}s，可直接作为单一参考音连入配音节点)"
        )
        batch.summary_tags.append("拼接音频")
        return

    target = batch.resolve_node(str(raw_op.get("target") or ""))
    expected_ac_src_type = "video" if s_res["mode"] == "extract_audio" else "audio"
    if target is None or is_group_node(target) or target.node_type != expected_ac_src_type:
        batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
        err_src_lbl = "视频" if expected_ac_src_type == "video" else "音频"
        batch.results_lines.append(f"#{idx + 1} audio_clip 失败: 目标{err_src_lbl}节点不存在")
        return

    if s_res["mode"] == "extract_audio":
        stored_ea = s_res["stored"]
        ea_mime = str(s_res["mime_type"])
        ea_dur = float(s_res["duration"])
        ea_fmt_lbl = str(s_res.get("output_format") or "wav").upper()
        src_is_uploaded_ea = _is_node_upload_sourced(target)
        aw_ea, ah_ea = _estimate_node_dimensions("audio")
        px_ea, py_ea = _compute_header_aware_semantic_position(
            placement=placement_ac,
            anchor_node=target,
            nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
            selected_ids=[],
            point_anchor=None,
            viewport_rect=batch.deps.viewport_rect,
            node_w=aw_ea,
            node_h=ah_ea,
        )
        new_ea_id = generate_id("nod")
        ea_title = str(raw_op.get("title") or "").strip()[:200] or f"{target.title} · 提取音轨"
        ast_ea = Asset(
            id=generate_id("ast"),
            canvas_id=batch.deps.canvas_id,
            media_type="audio",
            storage_provider=stored_ea.provider,
            object_key=stored_ea.object_key,
            public_url=stored_ea.public_url,
            thumbnail_url=None,
            mime_type=ea_mime,
            file_size=stored_ea.size,
            meta={
                "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                "source_node_id": new_ea_id,
                "title": ea_title,
                "saved": False,
                **({"source": "upload", "is_uploaded": True} if src_is_uploaded_ea else {}),
            },
        )
        batch.db.add(ast_ea)
        now_iso_ea = datetime.now(UTC).isoformat()
        badge_aud_ea = MODALITY_BADGES["audio"]
        base_out_ea: dict[str, Any] = {
            "url": stored_ea.public_url,
            "object_key": stored_ea.object_key,
            "asset_id": ast_ea.id,
            "mime_type": ea_mime,
            "size_bytes": stored_ea.size,
            "duration": ea_dur,
        }
        aud_cfg_ea: dict[str, Any] = {
            "prompt": ea_title,
            "params": {"purpose": "voice"},
            "model": None,
            "locked": False,
            "agent_name": badge_aud_ea["name"],
            "agent_color": badge_aud_ea["color"],
            "agent_role": badge_aud_ea["role_label"],
        }
        aud_ver_ea: dict[str, Any] = {
            "version": 1,
            "prompt": ea_title,
            "created_at": now_iso_ea,
            **base_out_ea,
        }
        aud_out_ea: dict[str, Any] = {
            **base_out_ea,
            "active_version": 1,
            "versions": [aud_ver_ea],
            "error": None,
        }
        if src_is_uploaded_ea:
            _stamp_upload_provenance(aud_cfg_ea, aud_out_ea, [aud_ver_ea], clear_model=True)
        aud_nd_ea = CanvasNode(
            id=new_ea_id,
            canvas_id=batch.deps.canvas_id,
            node_type="audio",
            title=ea_title,
            status="done",
            execution_mode="agent",
            position_x=px_ea,
            position_y=py_ea,
            width=aw_ea,
            height=ah_ea,
            config=aud_cfg_ea,
            output=aud_out_ea,
            summary=f"提取自「{target.title}」纯音轨 ({ea_dur}s · {ea_fmt_lbl})"[:110],
            version=1,
        )
        batch.db.add(aud_nd_ea)
        batch.all_nodes.append(aud_nd_ea)
        batch.by_id[aud_nd_ea.id] = aud_nd_ea
        batch.created_node_ids.add(aud_nd_ea.id)
        batch.record_op_node(idx, aud_nd_ea.id)
        al_ea = batch.deps.aliases.register_node(aud_nd_ea, ref=ref_ac)
        if ref_ac:
            batch.deps.aliases.bind_ref(ref_ac, aud_nd_ea.id)
        batch.upserted_nodes[aud_nd_ea.id] = aud_nd_ea
        batch.touch(aud_nd_ea.id)
        batch.create_edge_internal(target.id, aud_nd_ea.id, edge_meta={"relation": "derived"})
        batch.auto_enroll_derived_node(target, aud_nd_ea, placement_ac)
        batch.new_changeset_entries.append(
            {
                "kind": "create_asset",
                "asset_id": ast_ea.id,
                "linked_node_id": aud_nd_ea.id,
                "created_storage_object": True,
            }
        )
        batch.new_changeset_entries.append({"kind": "create_node", "node_id": aud_nd_ea.id, "title": aud_nd_ea.title})
        batch.results_lines.append(
            f"#{idx + 1} 已从视频提取纯音频节点 {al_ea}「{ea_title}」"
            f"({ea_dur}s · {ea_fmt_lbl}，可直接作为参考音连入声音复刻/配音节点)"
        )
        batch.summary_tags.append("提取音轨")
        return

    if s_res["mode"] == "extract_subtitles":
        srt_text = str(s_res["srt_text"])
        sub_dur = float(s_res["duration"])
        sub_title = str(raw_op.get("title") or "").strip()[:200] or f"{target.title} · 字幕"
        sub_w, sub_h = _estimate_node_dimensions("text", None, srt_text)
        px, py = _compute_semantic_position(
            placement=str(raw_op.get("placement") or "below").strip().lower(),
            anchor_node=target,
            nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
            selected_ids=[],
            point_anchor=None,
            viewport_rect=batch.deps.viewport_rect,
            node_w=sub_w,
            node_h=sub_h,
        )
        badge_txt = MODALITY_BADGES["text"]
        now_iso = datetime.now(UTC).isoformat()
        sub_nd = CanvasNode(
            id=generate_id("nod"),
            canvas_id=batch.deps.canvas_id,
            node_type="text",
            title=sub_title,
            status="done",
            execution_mode="agent",
            position_x=px,
            position_y=py,
            width=sub_w,
            height=sub_h,
            config={
                "prompt": sub_title,
                "params": {},
                "model": None,
                "locked": False,
                "agent_name": badge_txt["name"],
                "agent_color": badge_txt["color"],
                "agent_role": badge_txt["role_label"],
            },
            output={
                "text": srt_text,
                "mime_type": "text/srt",
                "duration": sub_dur,
                "active_version": 1,
                "versions": [
                    {
                        "version": 1,
                        "text": srt_text,
                        "prompt": sub_title,
                        "created_at": now_iso,
                    }
                ],
                "error": None,
            },
            summary=srt_text.replace("\n", " ")[:110],
            version=1,
        )
        batch.db.add(sub_nd)
        batch.all_nodes.append(sub_nd)
        batch.by_id[sub_nd.id] = sub_nd
        batch.created_node_ids.add(sub_nd.id)
        batch.record_op_node(idx, sub_nd.id)
        al_sub = batch.deps.aliases.register_node(sub_nd, ref=ref_ac)
        if ref_ac:
            batch.deps.aliases.bind_ref(ref_ac, sub_nd.id)
        batch.upserted_nodes[sub_nd.id] = sub_nd
        batch.touch(sub_nd.id)
        batch.create_edge_internal(target.id, sub_nd.id)
        batch.auto_enroll_derived_node(
            target,
            sub_nd,
            str(raw_op.get("placement") or "below").strip().lower(),
        )
        batch.new_changeset_entries.append({"kind": "create_node", "node_id": sub_nd.id, "title": sub_nd.title})
        batch.results_lines.append(f"#{idx + 1} 已提取字幕节点 {al_sub}「{sub_title}」（时长 {sub_dur}s）")
        batch.summary_tags.append("提取字幕")
    else:
        stored_a = s_res["stored"]
        a_mime = str(s_res["mime_type"])
        a_dur = float(s_res["duration"])
        dialogue = dict(s_res.get("dialogue") or {})
        if pause_source := s_res.get("pause_source_url"):
            from app.core.media_versions import effective_version

            live = target.output or {}
            active = effective_version(live, target.version)
            if (
                pause_source != live.get("url")
                or active is None
                or s_res.get("pause_version")
                not in (
                    None,
                    (
                        target.id,
                        active,
                        live.get("active_version_id"),
                        str(live.get("object_key") or "").strip() or None,
                    ),
                )
            ):
                batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                batch.results_lines.append(f"#{idx + 1} audio_clip 拒绝: 原声音频已变更，请重新定位停顿。")
                return
            dialogue.update(origin_node_id=target.id, origin_version=active, operation="extend_pause")
        dialogue_prompt = str(dialogue.get("transcript") or dialogue.get("text") or "")
        save_new_ac = bool(s_res["save_as_new"])
        applied_ops_ac = [str(x) for x in (s_res.get("applied_ops") or []) if str(x)]
        applied_suffix_ac = f"，已应用：{' / '.join(applied_ops_ac)}" if applied_ops_ac else ""

        if not save_new_ac:
            err = await _check_node_writable(target, batch.deps)
            if err:
                batch.unused_stage_b_keys.extend(list(s_res.get("uploaded_keys") or []))
                batch.results_lines.append(f"#{idx + 1} audio_clip 拒绝: {err}")
                return
            before_snap = _node_snapshot(target)
            before_out_copy = copy.deepcopy(dict(target.output or {}))
            before_ver_num = int(target.version or 1)

            ast = Asset(
                id=generate_id("ast"),
                canvas_id=batch.deps.canvas_id,
                media_type="audio",
                storage_provider=stored_a.provider,
                object_key=stored_a.object_key,
                public_url=stored_a.public_url,
                thumbnail_url=None,
                mime_type=a_mime,
                file_size=stored_a.size,
                meta={
                    "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                    "source_node_id": target.id,
                    "title": target.title,
                    "saved": False,
                },
            )
            batch.db.add(ast)

            out = dict(target.output or {})
            ver_item = {
                **dialogue,
                "storage_provider": stored_a.provider,
                "url": stored_a.public_url,
                "object_key": stored_a.object_key,
                "asset_id": ast.id,
                "mime_type": a_mime,
                "size_bytes": stored_a.size,
                "duration": a_dur,
                "prompt": dialogue_prompt,
                "created_at": datetime.now(UTC).isoformat(),
            }
            next_ver = append_edit(
                out,
                ver_item,
                target.version,
                keep=("source", "generation_provider", "track_type", "track_description"),
            )
            if _is_node_upload_sourced(target):
                t_cfg_ac = dict(target.config or {})
                _stamp_upload_provenance(t_cfg_ac, out, [ver_item], clear_model=False)
                target.config = t_cfg_ac
                flag_modified(target, "config")
            target.output = out
            target.version = next_ver
            target.status = "done"
            target.summary = f"{target.title} · 精修 ({a_dur}s)"[:110]
            flag_modified(target, "output")
            if ref_ac:
                batch.deps.aliases.bind_ref(ref_ac, target.id)
            batch.record_op_node(idx, target.id)
            batch.upserted_nodes[target.id] = target
            batch.touch(target.id)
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
            al_a = batch.deps.aliases.alias_of(target.id)
            batch.results_lines.append(
                f"#{idx + 1} 已完成音频精修 {al_a}「{target.title}」(v{next_ver} · {a_dur}s{applied_suffix_ac})"
            )
        else:
            aw_card, ah_card = get_node_dimensions(target)
            px, py = _compute_semantic_position(
                placement=placement_ac,
                anchor_node=target,
                nodes=[n for n in batch.all_nodes if n.id not in batch.removed_node_ids],
                selected_ids=[],
                point_anchor=None,
                viewport_rect=batch.deps.viewport_rect,
                node_w=aw_card,
                node_h=ah_card,
            )
            new_aid = generate_id("nod")
            suffix = "延长停顿" if dialogue.get("pause_edit") else "剪辑"
            a_title = str(raw_op.get("title") or "").strip()[:200] or f"{target.title} · {suffix}"
            ast = Asset(
                id=generate_id("ast"),
                canvas_id=batch.deps.canvas_id,
                media_type="audio",
                storage_provider=stored_a.provider,
                object_key=stored_a.object_key,
                public_url=stored_a.public_url,
                thumbnail_url=None,
                mime_type=a_mime,
                file_size=stored_a.size,
                meta={
                    "user_id": batch.deps.requester_user_id or batch.canvas.user_id,
                    "source_node_id": new_aid,
                    "title": a_title,
                    "saved": False,
                },
            )
            batch.db.add(ast)
            now_iso = datetime.now(UTC).isoformat()
            inherited_proc_purpose_c = _heal_legacy_audio_purpose(
                _extract_audio_purpose_from_node(target),
                a_title,
            )
            base_out = {
                **dialogue,
                "url": stored_a.public_url,
                "object_key": stored_a.object_key,
                "asset_id": ast.id,
                "mime_type": a_mime,
                "size_bytes": stored_a.size,
                "duration": a_dur,
                **({"purpose": inherited_proc_purpose_c} if inherited_proc_purpose_c else {}),
            }
            aud_cfg_new: dict[str, Any] = {
                **copy.deepcopy(dict(target.config or {})),
                "prompt": dialogue_prompt,
                "locked": False,
            }
            new_cfg_params = dict(aud_cfg_new.get("params") or {})
            if inherited_proc_purpose_c:
                new_cfg_params["purpose"] = inherited_proc_purpose_c
            aud_cfg_new["params"] = new_cfg_params
            aud_ver_new: dict[str, Any] = {
                "version": 1,
                "prompt": dialogue_prompt,
                "created_at": now_iso,
                **base_out,
            }
            aud_out_new: dict[str, Any] = {
                **base_out,
                "active_version": 1,
                "versions": [aud_ver_new],
                "error": None,
            }
            if _is_node_upload_sourced(target):
                _stamp_upload_provenance(aud_cfg_new, aud_out_new, [aud_ver_new], clear_model=True)
            aud_nd = CanvasNode(
                id=new_aid,
                canvas_id=batch.deps.canvas_id,
                node_type="audio",
                title=a_title,
                status="done",
                execution_mode="agent",
                position_x=px,
                position_y=py,
                width=aw_card,
                height=ah_card,
                config=aud_cfg_new,
                output=aud_out_new,
                summary=f"{a_title} ({a_dur}s)"[:110],
                version=1,
            )
            batch.db.add(aud_nd)
            batch.all_nodes.append(aud_nd)
            batch.by_id[aud_nd.id] = aud_nd
            batch.created_node_ids.add(aud_nd.id)
            batch.record_op_node(idx, aud_nd.id)
            al_new_a = batch.deps.aliases.register_node(aud_nd, ref=ref_ac)
            if ref_ac:
                batch.deps.aliases.bind_ref(ref_ac, aud_nd.id)
            batch.upserted_nodes[aud_nd.id] = aud_nd
            batch.touch(aud_nd.id)
            batch.create_edge_internal(target.id, aud_nd.id, edge_meta={"relation": "derived"})
            batch.auto_enroll_derived_node(target, aud_nd, placement_ac)
            batch.new_changeset_entries.append(
                {
                    "kind": "create_asset",
                    "asset_id": ast.id,
                    "linked_node_id": aud_nd.id,
                    "created_storage_object": True,
                }
            )
            batch.new_changeset_entries.append({"kind": "create_node", "node_id": aud_nd.id, "title": aud_nd.title})
            batch.results_lines.append(
                f"#{idx + 1} 已派生音频剪辑节点 {al_new_a}「{a_title}」({a_dur}s{applied_suffix_ac})"
            )
        batch.summary_tags.append("音频剪辑")
