"""Resolve rough-cut and timeline references against the same virtual graph."""

from __future__ import annotations

import re
from typing import Any, Literal

from app.agents.ops.batch_rules import (
    _coerce_optional_revision,
    _coerce_timeline_bool,
    _extract_audio_purpose_from_spec,
    _sort_storyboard_video_specs,
)
from app.agents.ops.edge_rules import normalize_edge_slot
from app.agents.ops.media_graph import MediaPlan, clone_spec
from app.agents.ops.serializers import _check_node_writable
from app.agents.ops.timeline_rules import (
    _enrich_timeline_ops_for_sim,
    _infer_rough_cut_default_sub_style,
    _make_sfx_resolver,
    _normalize_rough_cut_explicit_cues,
    _vspec_to_media_ref_info,
)
from app.core.canvas_values import _as_str_list, _safe_float


async def plan_rough_cut(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:
    from app.services.rough_cut import _is_svg_output

    raw_vid_tokens = _as_str_list(raw_op.get("video_targets") if "video_targets" in raw_op else raw_op.get("targets"))
    if not raw_vid_tokens and raw_op.get("group"):
        raw_vid_tokens = _as_str_list(raw_op.get("group"))

    clip_specs: list[dict[str, Any]] = []
    seen_vids: set[str] = set()
    explicit_in_flight_vids: list[str] = []
    group_in_flight_vids: list[str] = []
    unresolved_rc_tokens: list[str] = []
    dropped_unready_targets: list[str] = []
    for vtok in raw_vid_tokens:
        vspec = plan.resolve(vtok)
        if vspec is None:
            unresolved_rc_tokens.append(str(vtok))
            continue
        if vspec["is_group"]:
            grp_ready_vids: list[dict[str, Any]] = []
            grp_inflight_vids: list[str] = []
            grp_ready_imgs: list[dict[str, Any]] = []
            grp_inflight_imgs: list[str] = []
            for mid in list((vspec.get("config") or {}).get("member_node_ids") or []):
                msp = plan.resolve(str(mid))
                if msp is None or msp["is_group"] or msp["node_type"] not in ("video", "image"):
                    continue
                m_ready = bool(
                    (msp["url"] or msp.get("from_stage_b_ref")) and not _is_svg_output(dict(msp.get("output") or {}))
                )
                m_inflight = str(msp.get("status") or "").lower() in (
                    "pending",
                    "queued",
                    "generating",
                    "needs_review",
                )
                if msp["node_type"] == "video":
                    if m_ready:
                        grp_ready_vids.append(msp)
                    elif m_inflight:
                        m_al = plan.aliases.alias_of(str(msp["id"]))
                        grp_inflight_vids.append(f"{m_al}「{msp.get('title', '')}」({msp.get('status')})")
                else:
                    if m_ready:
                        grp_ready_imgs.append(msp)
                    elif m_inflight:
                        m_al = plan.aliases.alias_of(str(msp["id"]))
                        grp_inflight_imgs.append(f"{m_al}「{msp.get('title', '')}」({msp.get('status')})")
            # In storyboard groups with ANY video members (ready or in-flight), exclude
            # keyframe images so static keyframes never interleave before animated clips!
            if grp_ready_vids or grp_inflight_vids:
                grp_vspecs = _sort_storyboard_video_specs(grp_ready_vids, plan.edges)
                group_in_flight_vids.extend(grp_inflight_vids)
            else:
                grp_vspecs = _sort_storyboard_video_specs(grp_ready_imgs, plan.edges)
                group_in_flight_vids.extend(grp_inflight_imgs)
            for gm in grp_vspecs:
                gid_m = str(gm["id"])
                if gid_m not in seen_vids:
                    seen_vids.add(gid_m)
                    clip_specs.append(clone_spec(gm))
        elif vspec["node_type"] in ("video", "image"):
            if str(vspec["id"]) in seen_vids:
                continue
            if (vspec["url"] or vspec.get("from_stage_b_ref")) and not _is_svg_output(vspec["output"]):
                seen_vids.add(str(vspec["id"]))
                clip_specs.append(clone_spec(vspec))
            elif str(vspec.get("status") or "").lower() in (
                "pending",
                "queued",
                "generating",
                "needs_review",
            ):
                v_al = plan.aliases.alias_of(str(vspec["id"]))
                explicit_in_flight_vids.append(f"{v_al}「{vspec.get('title', '')}」({vspec.get('status')})")
            else:
                v_al = plan.aliases.alias_of(str(vspec["id"]))
                dropped_unready_targets.append(f"{v_al}「{vspec.get('title', '')}」({vspec.get('status') or '无文件'})")
        else:
            v_al = plan.aliases.alias_of(str(vspec["id"]))
            unresolved_rc_tokens.append(f"{v_al}「{vspec.get('title', '')}」(类型:{vspec.get('node_type')})")

    if explicit_in_flight_vids:
        plan.results[idx] = {
            "ok": False,
            "error": (
                f"目标视频/图片仍在生成中（{'、'.join(explicit_in_flight_vids[:6])}），"
                "请先调用 await_generations() 等待生成完成后再执行 export_rough_cut"
            ),
        }
        return

    in_flight_vids = [*explicit_in_flight_vids, *group_in_flight_vids]
    if not clip_specs:
        if in_flight_vids:
            err_rc = (
                f"目标视频/图片仍在生成中（{'、'.join(in_flight_vids[:6])}），"
                "请先调用 await_generations() 等待生成完成后再执行 export_rough_cut"
            )
        else:
            err_rc = "未找到可合成的已生成视频或图片分镜节点"
        plan.results[idx] = {
            "ok": False,
            "error": err_rc,
        }
        return

    rc_warnings: list[str] = []
    if unresolved_rc_tokens:
        rc_warnings.append(
            f"已忽略无法解析或非视频/图片目标（{len(unresolved_rc_tokens)} 项）：{'、'.join(unresolved_rc_tokens[:6])}"
        )
    if dropped_unready_targets:
        rc_warnings.append(
            f"已忽略无可用媒体的目标（{len(dropped_unready_targets)} 项）：{'、'.join(dropped_unready_targets[:6])}"
        )
    if group_in_flight_vids:
        rc_warnings.append(
            f"已跳过仍在生成中的分组镜头（{len(group_in_flight_vids)} 项）：{'、'.join(group_in_flight_vids[:6])}"
        )
    if len(clip_specs) > 24:
        rc_warnings.append(
            f"共解析到 {len(clip_specs)} 个镜头，已按单次粗剪上限截断为前 24 项（已忽略后 {len(clip_specs) - 24} 项）"
        )

    clip_auth_err: str | None = None
    for cspec_chk in clip_specs[:24]:
        clip_auth_err = await plan.authorize(cspec_chk)
        if clip_auth_err:
            break
    if clip_auth_err:
        plan.results[idx] = {"ok": False, "error": clip_auth_err, "refused": True}
        return

    aud_tok = str(raw_op.get("audio_target") or "").strip()
    aud_spec: dict[str, Any] | None = None
    if aud_tok:
        aud_resolved = plan.resolve(aud_tok)
        if aud_resolved is None or aud_resolved["node_type"] != "audio":
            plan.results[idx] = {
                "ok": False,
                "error": f"未找到有效的配音音频节点 ({aud_tok})",
            }
            return
        aud_auth_err = await plan.authorize(aud_resolved)
        if aud_auth_err:
            plan.results[idx] = {"ok": False, "error": aud_auth_err, "refused": True}
            return
        aud_spec = clone_spec(aud_resolved)

    bgm_tok = str(raw_op.get("bgm_target") or raw_op.get("bgm_node_id") or "").strip()
    bgm_spec: dict[str, Any] | None = None
    if bgm_tok:
        bgm_resolved = plan.resolve(bgm_tok)
        if bgm_resolved is None or bgm_resolved["node_type"] != "audio":
            plan.results[idx] = {
                "ok": False,
                "error": f"未找到有效的 BGM 音频节点 ({bgm_tok})",
            }
            return
        bgm_auth_err = await plan.authorize(bgm_resolved)
        if bgm_auth_err:
            plan.results[idx] = {"ok": False, "error": bgm_auth_err, "refused": True}
            return
        bgm_spec = clone_spec(bgm_resolved)
    bgm_url = str(raw_op.get("bgm_url") or "").strip() or None
    if bgm_url:
        bgm_url_err = await plan.authorize_url(bgm_url, None, None)
        if bgm_url_err:
            plan.results[idx] = {"ok": False, "error": bgm_url_err, "refused": True}
            return

    # Pair per-shot TTS audio nodes when no global `audio_target` (skip `audio_drive` & `music`/`sfx`)
    per_clip_vo_specs: list[dict[str, Any] | None] = []
    bgm_id_excl = bgm_spec["id"] if bgm_spec else None
    for cspec in clip_specs[:24]:
        paired: dict[str, Any] | None = None
        if aud_spec is None:
            cid = str(cspec["id"])
            for e in plan.edges:
                e_meta = e.get("edge_meta") or {}
                if str(e_meta.get("relation") or "").strip().lower() == "derived":
                    continue
                e_slot, _ = normalize_edge_slot(e_meta.get("slot"))
                if e_slot == "audio_drive":
                    continue
                nb_id = (
                    e["source_node_id"]
                    if e["target_node_id"] == cid
                    else (e["target_node_id"] if e["source_node_id"] == cid else None)
                )
                if nb_id and nb_id != bgm_id_excl:
                    nb_sp = plan.resolve(str(nb_id))
                    if (
                        nb_sp is not None
                        and not nb_sp["is_group"]
                        and nb_sp["node_type"] == "audio"
                        and (nb_sp["url"] or nb_sp.get("from_stage_b_ref"))
                    ):
                        nb_purpose = (
                            str(((nb_sp.get("config") or {}).get("params") or {}).get("purpose") or "").strip().lower()
                        )
                        if nb_purpose in ("music", "sfx"):
                            continue
                        if await plan.authorize(nb_sp) is None:
                            paired = clone_spec(nb_sp)
                            break
        per_clip_vo_specs.append(paired)

    sub_tok = str(raw_op.get("subtitle_target") or "").strip()
    sub_spec: dict[str, Any] | None = None
    sub_text = str(raw_op.get("subtitle_srt") or "").strip()
    if sub_tok:
        sub_resolved = plan.resolve(sub_tok)
        if sub_resolved is None or sub_resolved["is_group"]:
            plan.results[idx] = {
                "ok": False,
                "error": f"未找到有效的字幕节点 ({sub_tok})",
            }
            return
        sub_spec = clone_spec(sub_resolved)
        if not sub_text:
            sub_text = sub_spec["text"] or sub_spec["transcript"] or sub_spec["prompt"]

    res_str = str(raw_op.get("resolution") or "720p").strip().lower()
    cut_res: Literal["720p", "1080p"] = "1080p" if res_str == "1080p" else "720p"
    cam_raw = str(raw_op.get("clip_audio_mode") or "duck").strip().lower()
    clip_aud_mode: Literal["keep", "duck", "mute"] = (
        "keep" if cam_raw == "keep" else ("mute" if cam_raw == "mute" else "duck")
    )
    cut_ratio_req = str(raw_op.get("ratio") or "auto").strip() or "auto"
    bgm_vol_req = _safe_float(raw_op.get("bgm_volume_db"), -12.0)
    ref = str(raw_op.get("ref") or "").strip() or None

    from app.services.sfx_catalog import resolve_sfx_path
    from app.services.timeline_spec import (
        ALL_TRANSITIONS,
        SUBTITLE_PRESETS,
        apply_timeline_ops,
        build_initial_timeline_spec,
        collect_timeline_media_refs,
        normalize_transition_type,
        spec_to_storage_dict,
    )

    raw_trans_val = raw_op.get("transition") if raw_op.get("transition") is not None else "cut"
    trans_dur_req: Any = None
    if isinstance(raw_trans_val, dict):
        norm_trans = normalize_transition_type(raw_trans_val.get("type"))
        trans_dur_req = raw_trans_val.get("duration_sec")
    else:
        norm_trans = normalize_transition_type(raw_trans_val)
        trans_dur_req = (
            raw_op.get("transition_duration_sec")
            if raw_op.get("transition_duration_sec") is not None
            else raw_op.get("transition_sec")
        )
    if norm_trans not in ALL_TRANSITIONS:
        plan.results[idx] = {
            "ok": False,
            "error": f"不支持的转场类型「{raw_trans_val}」（可选：{'/'.join(sorted(ALL_TRANSITIONS))}）",
        }
        return

    raw_explicit_cues = raw_op.get("subtitles") if raw_op.get("subtitles") is not None else raw_op.get("cues")
    explicit_cues_rc, explicit_cues_err = _normalize_rough_cut_explicit_cues(raw_explicit_cues)
    if explicit_cues_err:
        plan.results[idx] = {"ok": False, "error": explicit_cues_err}
        return
    auto_align_subs_rc = bool(raw_op.get("auto_align_subtitles", False))

    raw_sub_style = str(raw_op.get("subtitle_style") or raw_op.get("style_preset") or "").strip()
    if raw_sub_style and raw_sub_style not in SUBTITLE_PRESETS:
        plan.results[idx] = {
            "ok": False,
            "error": f"不支持的字幕样式「{raw_sub_style}」（可选：{'/'.join(sorted(SUBTITLE_PRESETS))}）",
        }
        return

    stage_a_ratio_hints: list[str] = []
    stage_a_dim_hints: list[tuple[int, int]] = []
    for cs_a in clip_specs[:24]:
        cs_a_out = dict(cs_a.get("output") or {})
        cs_a_params = dict(((cs_a.get("config") or {}).get("params")) or {})
        r_a = str(cs_a_out.get("ratio") or cs_a_params.get("ratio") or "").strip()
        if r_a:
            stage_a_ratio_hints.append(r_a)
        ow_a = _safe_float(cs_a_out.get("width"), 0.0)
        oh_a = _safe_float(cs_a_out.get("height"), 0.0)
        if ow_a > 0 and oh_a > 0:
            stage_a_dim_hints.append((int(round(ow_a)), int(round(oh_a))))
    eff_sub_style_a = raw_sub_style or _infer_rough_cut_default_sub_style(
        cut_ratio_req, stage_a_ratio_hints, stage_a_dim_hints
    )

    raw_sfx_items = raw_op.get("sfx_items")
    sfx_ops_rc: list[dict[str, Any]] = []
    if raw_sfx_items is not None:
        if not isinstance(raw_sfx_items, list) or any(not isinstance(it, dict) for it in raw_sfx_items):
            plan.results[idx] = {
                "ok": False,
                "error": (
                    'sfx_items 必须是音效对象列表（如 [{"sfx_id": "sfx://whoosh_fast_01", "anchor_clip_id": "v_02"}]）'
                ),
            }
            return
        for sfx_it in raw_sfx_items:
            it_type = str(sfx_it.get("type") or sfx_it.get("op") or "").strip()
            if bgm_spec is None and not bgm_url and it_type != "add_transition_sfx":
                raw_cand_tok = str(sfx_it.get("node_id") or sfx_it.get("target") or sfx_it.get("sfx_id") or "").strip()
                if raw_cand_tok and not raw_cand_tok.lower().startswith("sfx://"):
                    cand_sp = plan.resolve(raw_cand_tok) or (
                        plan.resolve(raw_cand_tok.lstrip("@").strip()) if raw_cand_tok.startswith("@") else None
                    )
                    if cand_sp is not None and not cand_sp.get("is_group") and cand_sp.get("node_type") == "audio":
                        cand_purpose = _extract_audio_purpose_from_spec(cand_sp)
                        cand_title = str(cand_sp.get("title") or "").strip()
                        is_music_cand = (cand_purpose == "music") or bool(
                            re.match(
                                r"^\s*(?:【[^】]*】\s*)?(?:配乐|bgm)",
                                cand_title,
                                re.IGNORECASE,
                            )
                        )
                        raw_st_it = sfx_it.get("start_sec")
                        st_is_zero = raw_st_it in (None, 0, 0.0) or (
                            isinstance(raw_st_it, (int, float))
                            and not isinstance(raw_st_it, bool)
                            and float(raw_st_it) == 0.0
                        )
                        raw_anc_it = sfx_it.get("anchor_clip_id")
                        anc_is_t0 = raw_anc_it in (None, "", "v_01") or (
                            isinstance(raw_anc_it, str) and raw_anc_it.strip() in ("", "v_01")
                        )
                        raw_off_it = sfx_it.get("anchor_offset_sec")
                        off_is_zero = raw_off_it in (None, 0, 0.0) or (
                            isinstance(raw_off_it, (int, float))
                            and not isinstance(raw_off_it, bool)
                            and float(raw_off_it) == 0.0
                        )
                        if (
                            is_music_cand
                            and st_is_zero
                            and anc_is_t0
                            and off_is_zero
                            and await plan.authorize(cand_sp) is None
                        ):
                            bgm_spec = clone_spec(cand_sp)
                            if "bgm_volume_db" not in raw_op and sfx_it.get("volume_db") is not None:
                                bgm_vol_req = _safe_float(sfx_it.get("volume_db"), bgm_vol_req)
                            per_clip_vo_specs = [
                                (None if (vs and vs.get("id") == bgm_spec["id"]) else vs) for vs in per_clip_vo_specs
                            ]
                            continue
            if it_type in ("add_sfx", "add_transition_sfx"):
                sfx_ops_rc.append(dict(sfx_it))
            else:
                sfx_ops_rc.append({"type": "add_sfx", **sfx_it})

    post_init_ops_rc: list[dict[str, Any]] = []
    if trans_dur_req is not None and len(clip_specs[:24]) > 1 and norm_trans != "none":
        post_init_ops_rc.append(
            {
                "type": "set_transition",
                "all": True,
                "transition": norm_trans,
                "duration_sec": trans_dur_req,
            }
        )
    if explicit_cues_rc is not None:
        post_init_ops_rc.append(
            {
                "op": "set_subtitle",
                "enabled": True,
                "style_preset": eff_sub_style_a,
                "cues": explicit_cues_rc,
            }
        )
    elif raw_sub_style or sub_text:
        post_init_ops_rc.append({"op": "set_subtitle", "style_preset": eff_sub_style_a})
    post_init_ops_rc.extend(sfx_ops_rc)

    def _rc_sim_node_resolver(ref_tok: str) -> Any:
        tok_s = str(ref_tok or "").strip()
        if not tok_s:
            return None
        sp_r = plan.resolve(tok_s)
        if sp_r is None and tok_s.startswith("@"):
            sp_r = plan.resolve(tok_s.lstrip("@").strip())
        if sp_r is None or sp_r.get("is_group"):
            return None
        return _vspec_to_media_ref_info(sp_r)

    try:
        prelim_spec = build_initial_timeline_spec(
            video=[_vspec_to_media_ref_info(cs) for cs in clip_specs[:24]],
            per_clip_voice=[(_vspec_to_media_ref_info(vs) if vs else None) for vs in per_clip_vo_specs[:24]],
            global_voice=_vspec_to_media_ref_info(aud_spec) if aud_spec else None,
            bgm=_vspec_to_media_ref_info(bgm_spec) if bgm_spec else None,
            bgm_volume_db=bgm_vol_req,
            subtitle_text="" if explicit_cues_rc is not None else sub_text,
            subtitle_node_id=str(sub_spec["id"]) if sub_spec else None,
            transition=norm_trans,
            resolution=cut_res,
            ratio=cut_ratio_req,
            clip_audio_mode=clip_aud_mode,
        )
        if post_init_ops_rc:
            prelim_ops_res = apply_timeline_ops(
                prelim_spec,
                post_init_ops_rc,
                node_resolver=_rc_sim_node_resolver,
                sfx_resolver=_make_sfx_resolver(),
            )
            prelim_spec = prelim_ops_res.spec
    except ValueError as exc:
        plan.results[idx] = {"ok": False, "error": str(exc)}
        return

    sfx_node_specs_rc: dict[str, dict[str, Any]] = {}
    sfx_auth_err_rc: str | None = None
    missing_builtin_sfx_rc: str | None = None
    known_rc_nids = {
        *(str(cs["id"]) for cs in clip_specs[:24]),
        *(str(vs["id"]) for vs in per_clip_vo_specs[:24] if vs),
        *([str(aud_spec["id"])] if aud_spec else []),
        *([str(bgm_spec["id"])] if bgm_spec else []),
    }
    for mref in collect_timeline_media_refs(prelim_spec):
        if mref.sfx_id:
            if resolve_sfx_path(mref.sfx_id) is None:
                missing_builtin_sfx_rc = mref.sfx_id
                break
        elif mref.node_id and mref.node_id not in known_rc_nids:
            sfx_sp = plan.resolve(mref.node_id)
            if sfx_sp is None or sfx_sp.get("is_group"):
                sfx_auth_err_rc = f"未找到音效节点 ({mref.node_id})"
                break
            sfx_auth_err_rc = await plan.authorize(sfx_sp)
            if sfx_auth_err_rc:
                break
            sfx_node_specs_rc[mref.node_id] = clone_spec(sfx_sp)
    if missing_builtin_sfx_rc:
        plan.results[idx] = {
            "ok": False,
            "error": f"内置音效文件不存在：{missing_builtin_sfx_rc}",
        }
        return
    if sfx_auth_err_rc:
        plan.results[idx] = {"ok": False, "error": sfx_auth_err_rc, "refused": True}
        return

    plan.aliases._rebuild_title_index()
    rc_resolver_snapshot = {
        nid_k: _vspec_to_media_ref_info(vsp_k) for nid_k, vsp_k in plan.nodes.items() if not vsp_k.get("is_group")
    }
    for al_k, nid_target in plan.aliases.alias_to_id.items():
        if nid_target in rc_resolver_snapshot:
            rc_resolver_snapshot[al_k] = rc_resolver_snapshot[nid_target]
    for ref_k, nid_target in plan.aliases.ref_to_id.items():
        if nid_target in rc_resolver_snapshot:
            rc_resolver_snapshot[ref_k] = rc_resolver_snapshot[nid_target]
    for title_k, nids_t in plan.aliases.title_to_ids.items():
        if len(nids_t) == 1 and nids_t[0] in rc_resolver_snapshot:
            rc_resolver_snapshot[title_k] = rc_resolver_snapshot[nids_t[0]]

    prelim_spec_v1 = prelim_spec.model_copy(update={"revision": 1}, deep=True)
    from app.agents.execution_scope import current_scope

    if current_scope(plan.deps).draft_only or not _coerce_timeline_bool(raw_op.get("render"), default=True):
        # The validated simulation already contains the complete editable timeline.
        # Do not allocate a render job or promise a video in the current batch.
        ids = {m.node_id for m in collect_timeline_media_refs(prelim_spec_v1) if m.node_id}
        if sub_spec:
            ids.add(sub_spec["id"])
        if any(str(n).startswith("virt_") for n in ids):
            plan.results[idx] = {"ok": False, "error": "请先保存本批上游素材，再单独创建工程草稿。"}
            return
        plan.results[idx] = {
            "ok": True,
            "draft_spec": prelim_spec_v1,
            "source_ids": sorted(ids),
            "clip_ids": list(dict.fromkeys(c["id"] for c in clip_specs[:24])),
            "ratio": cut_ratio_req or "16:9",
            "resolution": cut_res,
        }
        return
    eff_rc_b_ref = ref or f"__rc_{idx}"
    plan.jobs[idx] = {
        "op": "export_rough_cut",
        "clip_specs": clip_specs[:24],
        "per_clip_vo_specs": per_clip_vo_specs[:24],
        "aud_spec": aud_spec,
        "bgm_spec": bgm_spec,
        "bgm_url": bgm_url,
        "bgm_volume_db": bgm_vol_req,
        "sub_spec": sub_spec,
        "sub_text": sub_text,
        "explicit_cues": explicit_cues_rc,
        "auto_align_subtitles": auto_align_subs_rc,
        "raw_sub_style": raw_sub_style,
        "resolution": cut_res,
        "ratio": cut_ratio_req,
        "transition": "fade" if norm_trans == "fade_black" else "cut",
        "norm_transition": norm_trans,
        "post_init_ops": post_init_ops_rc,
        "sfx_node_specs": sfx_node_specs_rc,
        "resolver_snapshot": rc_resolver_snapshot,
        "clip_audio_mode": clip_aud_mode,
        "rc_warnings": rc_warnings,
        "ref": ref,
        "stage_b_ref": eff_rc_b_ref,
    }
    if ref:
        v_rc = {
            "id": f"virt_{idx}_{ref}",
            "ref": ref,
            "from_stage_b_ref": eff_rc_b_ref,
            "from_stage_b_tl_ref": eff_rc_b_ref,
            "source_op_idx": idx,
            "source_sub_idx": 0,
            "node_type": "video",
            "status": "done",
            "title": str(raw_op.get("title") or "分镜粗剪成片"),
            "is_group": False,
            "position_x": 360.0,
            "position_y": 180.0,
            "url": "",
            "object_key": None,
            "mime_type": "video/mp4",
            "last_frame_url": "",
            "text": "",
            "transcript": "",
            "prompt": "",
            "output": {},
            "config": {"timeline_spec": spec_to_storage_dict(prelim_spec_v1)},
            "orm_node": None,
            "auth_orm_node": None,
        }
        plan.register(v_rc, ref=ref)


async def plan_timeline(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:

    deps = plan.deps
    from app.services.sfx_catalog import resolve_sfx_path
    from app.services.timeline_spec import (
        TimelineOpsResult,
        apply_timeline_ops,
        bump_revision,
        collect_timeline_media_refs,
        normalize_timeline_spec,
        spec_to_storage_dict,
        validate_media_refs,
    )

    raw_tl_target = str(raw_op.get("target") or "").strip()
    tspec_tl = plan.resolve(raw_tl_target)
    if tspec_tl is None and raw_tl_target.startswith("@"):
        tspec_tl = plan.resolve(raw_tl_target.lstrip("@").strip())
    if tspec_tl is None or tspec_tl["is_group"]:
        plan.results[idx] = {
            "ok": False,
            "error": f"未找到目标成片节点 ({raw_tl_target or '未提供 target'})",
        }
        return
    if tspec_tl["node_type"] != "video" or not isinstance((tspec_tl.get("config") or {}).get("timeline_spec"), dict):
        plan.results[idx] = {
            "ok": False,
            "error": "目标节点不是成片时间轴工程（缺少 timeline_spec）；新建成片请使用 export_rough_cut",
        }
        return
    if tspec_tl.get("orm_node") is not None:
        err_tl_w = await _check_node_writable(tspec_tl["orm_node"], deps)
        if err_tl_w:
            plan.results[idx] = {"ok": False, "error": err_tl_w, "refused": True}
            return

    try:
        expected_rev = _coerce_optional_revision(raw_op.get("expected_revision"))
    except ValueError as exc:
        plan.results[idx] = {"ok": False, "error": str(exc)}
        return

    try:
        base_tl_spec, norm_tl_warns = normalize_timeline_spec((tspec_tl["config"])["timeline_spec"])
    except ValueError as exc:
        plan.results[idx] = {"ok": False, "error": f"原时间轴数据异常：{exc}"}
        return

    if expected_rev is not None and int(base_tl_spec.revision) != int(expected_rev):
        plan.results[idx] = {
            "ok": False,
            "error": (
                f"时间轴版本冲突：expected_revision={expected_rev}，当前为 r{base_tl_spec.revision}；"
                '请先调用 inspect(detail="timeline") 读取最新时间轴后再增量编辑'
            ),
        }
        return

    render_tl = _coerce_timeline_bool(raw_op.get("render"), default=False)
    quality_raw = str(raw_op.get("quality") or "final").strip().lower()
    quality_tl: Literal["final", "proxy"] = "proxy" if quality_raw == "proxy" else "final"

    raw_tl_ops = raw_op.get("timeline_ops") if "timeline_ops" in raw_op else raw_op.get("ops")
    if raw_tl_ops is None:
        tl_ops_raw_list: list[dict[str, Any]] = []
    elif not isinstance(raw_tl_ops, list) or any(not isinstance(it, dict) for it in raw_tl_ops):
        plan.results[idx] = {
            "ok": False,
            "error": 'timeline_ops 必须是操作对象列表（如 [{"type": "add_sfx", ...}]）',
        }
        return
    else:
        tl_ops_raw_list = [dict(it) for it in raw_tl_ops]

    if not tl_ops_raw_list and not render_tl:
        plan.results[idx] = {
            "ok": False,
            "error": "timeline_ops 不能为空（如需直接渲染当前草稿请设置 render=true）",
        }
        return

    tl_ops_list = _enrich_timeline_ops_for_sim(tl_ops_raw_list, plan.resolve)

    def _tl_sim_node_resolver(ref_tok: str) -> Any:
        tok_s = str(ref_tok or "").strip()
        if not tok_s:
            return None
        sp_r = plan.resolve(tok_s)
        if sp_r is None and tok_s.startswith("@"):
            sp_r = plan.resolve(tok_s.lstrip("@").strip())
        if sp_r is None or sp_r.get("is_group"):
            return None
        return _vspec_to_media_ref_info(sp_r)

    needs_anchors_tl = any(
        str(op_i.get("type") or op_i.get("op") or "").strip() == "snap_to_anchors" for op_i in tl_ops_list
    )
    try:
        if tl_ops_list:
            stage_a_tl_res = apply_timeline_ops(
                base_tl_spec,
                tl_ops_list,
                node_resolver=_tl_sim_node_resolver,
                sfx_resolver=_make_sfx_resolver(),
                anchor_provider=(lambda _s: []) if needs_anchors_tl else None,
            )
        else:
            stage_a_tl_res = TimelineOpsResult(
                spec=base_tl_spec.model_copy(deep=True),
                change_summary=["保持当前时间轴草稿并执行渲染"],
                warnings=[],
            )
    except ValueError as exc:
        plan.results[idx] = {"ok": False, "error": str(exc)}
        return

    from app.agents.execution_scope import current_scope
    from app.agents.ops.timeline_scope import verify_timeline_scope

    scope = current_scope(deps)
    if scope.playback_file and render_tl and quality_tl == "proxy":
        plan.results[idx] = {
            "ok": False,
            "refused": True,
            "error": "用户要播放文件，请用 render=true, quality=final 在原工程导出。临时预览没有持久成片。",
        }
        return
    try:
        verify_timeline_scope(scope, tspec_tl["id"], base_tl_spec, stage_a_tl_res.spec, render_only=not tl_ops_list)
    except ValueError as exc:
        plan.results[idx] = {"ok": False, "refused": True, "error": str(exc)}
        return

    # Collect referenced canvas nodes & builtin SFX for validation and pre-authorization
    candidate_nids: set[str] = set()
    for mref in collect_timeline_media_refs(base_tl_spec):
        if mref.node_id:
            candidate_nids.add(mref.node_id)
    for mref in collect_timeline_media_refs(stage_a_tl_res.spec):
        if mref.node_id:
            candidate_nids.add(mref.node_id)
    if stage_a_tl_res.spec.subtitle and stage_a_tl_res.spec.subtitle.source_node_id:
        candidate_nids.add(stage_a_tl_res.spec.subtitle.source_node_id)

    media_vspecs_tl: dict[str, dict[str, Any]] = {}
    refs_info_tl: dict[str, Any] = {}
    virt_ref_map_tl: dict[str, tuple[str, tuple[int, int] | None]] = {}
    resolved_nid_remap_tl: dict[str, str] = {}
    tl_auth_err: str | None = None
    for cand_nid in candidate_nids:
        sp_m = plan.resolve(cand_nid)
        if sp_m is None or sp_m.get("is_group"):
            continue
        real_sim_id = str(sp_m["id"])
        if real_sim_id != cand_nid:
            resolved_nid_remap_tl[cand_nid] = real_sim_id
        cloned_m = clone_spec(sp_m)
        media_vspecs_tl[real_sim_id] = cloned_m
        info_m = _vspec_to_media_ref_info(cloned_m)
        refs_info_tl[real_sim_id] = info_m
        refs_info_tl[cand_nid] = info_m
        if real_sim_id.startswith("virt_"):
            tok_v = str(cloned_m.get("ref") or cloned_m.get("from_stage_b_ref") or "")
            if tok_v.startswith("__"):
                tok_v = str(cloned_m.get("ref") or "")
            op_i_v = cloned_m.get("source_op_idx")
            sub_i_v = int(cloned_m.get("source_sub_idx") or 0)
            virt_ref_map_tl[real_sim_id] = (
                tok_v,
                (int(op_i_v), sub_i_v) if op_i_v is not None else None,
            )
        if cloned_m.get("node_type") in ("video", "audio", "image") and (
            cloned_m.get("url") or cloned_m.get("from_stage_b_ref")
        ):
            tl_auth_err = await plan.authorize(cloned_m)
            if tl_auth_err:
                break
    if tl_auth_err:
        plan.results[idx] = {"ok": False, "error": tl_auth_err, "refused": True}
        return

    tl_ref_report = validate_media_refs(stage_a_tl_res.spec, refs_info_tl)
    if render_tl and tl_ref_report.offline:
        plan.results[idx] = {
            "ok": False,
            "error": (
                f"以下片段素材离线：{'、'.join(tl_ref_report.offline)}"
                + (f"（{'；'.join(tl_ref_report.warnings[:3])}）" if tl_ref_report.warnings else "")
            ),
        }
        return

    missing_sfx_tl: str | None = None
    for mref in collect_timeline_media_refs(stage_a_tl_res.spec):
        if mref.sfx_id and resolve_sfx_path(mref.sfx_id) is None:
            missing_sfx_tl = mref.sfx_id
            break
    if render_tl and missing_sfx_tl:
        plan.results[idx] = {
            "ok": False,
            "error": f"内置音效文件不存在：{missing_sfx_tl}",
        }
        return

    # Update virtual target node in Stage A so subsequent ops in same batch chain cleanly
    upd_tl_v = clone_spec(tspec_tl)
    sim_bumped_tl = bump_revision(
        stage_a_tl_res.spec.model_copy(update={"revision": int(base_tl_spec.revision)}, deep=True)
    )
    upd_tl_v["config"]["timeline_spec"] = spec_to_storage_dict(sim_bumped_tl)
    if raw_op.get("title") is not None and str(raw_op["title"]).strip():
        upd_tl_v["title"] = str(raw_op["title"]).strip()[:200]
        plan.aliases.id_to_title[upd_tl_v["id"]] = upd_tl_v["title"]
    target_tl_ref_in = str(tspec_tl.get("from_stage_b_tl_ref") or "").strip() or None
    runs_in_stage_b_tl = bool(render_tl or needs_anchors_tl or target_tl_ref_in)
    is_final_render_tl = bool(render_tl and quality_tl == "final")
    eff_tl_spec_ref = f"__tl_spec_{idx}" if runs_in_stage_b_tl else None
    eff_tl_media_b_ref = (str(upd_tl_v.get("ref") or "").strip() or f"__tl_{idx}") if is_final_render_tl else None
    upd_tl_v["from_stage_b_tl_ref"] = eff_tl_spec_ref
    if is_final_render_tl:
        upd_tl_v["from_stage_b_ref"] = eff_tl_media_b_ref
    plan.nodes[upd_tl_v["id"]] = upd_tl_v

    target_op_idx_tl = tspec_tl.get("source_op_idx")
    target_op_ref_tl = (
        (int(target_op_idx_tl), int(tspec_tl.get("source_sub_idx") or 0)) if target_op_idx_tl is not None else None
    )
    plan.aliases._rebuild_title_index()
    sim_resolver_snapshot = {
        nid_k: _vspec_to_media_ref_info(vsp_k) for nid_k, vsp_k in plan.nodes.items() if not vsp_k.get("is_group")
    }
    for al_k, nid_Target in plan.aliases.alias_to_id.items():
        if nid_Target in sim_resolver_snapshot:
            sim_resolver_snapshot[al_k] = sim_resolver_snapshot[nid_Target]
    for ref_k, nid_Target in plan.aliases.ref_to_id.items():
        if nid_Target in sim_resolver_snapshot:
            sim_resolver_snapshot[ref_k] = sim_resolver_snapshot[nid_Target]
    for title_k, nids_t in plan.aliases.title_to_ids.items():
        if len(nids_t) == 1 and nids_t[0] in sim_resolver_snapshot:
            sim_resolver_snapshot[title_k] = sim_resolver_snapshot[nids_t[0]]

    if runs_in_stage_b_tl:
        plan.jobs[idx] = {
            "op": "edit_timeline",
            "target_spec": clone_spec(tspec_tl),
            "target_from_stage_b_tl_ref": target_tl_ref_in,
            "out_stage_b_tl_ref": eff_tl_spec_ref,
            "out_stage_b_ref": eff_tl_media_b_ref,
            "target_op_ref": target_op_ref_tl,
            "base_spec": base_tl_spec,
            "base_revision": int(base_tl_spec.revision),
            "expected_revision": expected_rev,
            "norm_warnings": norm_tl_warns,
            "tl_ops_list": tl_ops_list,
            "needs_anchors": needs_anchors_tl,
            "render": render_tl,
            "quality": quality_tl,
            "media_vspecs": media_vspecs_tl,
            "resolver_snapshot": sim_resolver_snapshot,
            "virt_ref_map": virt_ref_map_tl,
            "resolved_nid_remap": resolved_nid_remap_tl,
        }
    else:
        plan.results[idx] = {
            "ok": True,
            "rendered": False,
            "spec": stage_a_tl_res.spec,
            "base_revision": int(base_tl_spec.revision),
            "expected_revision": expected_rev,
            "target_op_ref": target_op_ref_tl,
            "change_summary": list(stage_a_tl_res.change_summary),
            "warnings": [*norm_tl_warns, *stage_a_tl_res.warnings],
            "virt_ref_map": virt_ref_map_tl,
            "resolved_nid_remap": resolved_nid_remap_tl,
            "uploaded_keys": [],
        }
