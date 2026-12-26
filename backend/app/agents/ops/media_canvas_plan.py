"""Simulate canvas edits, groups, deletion guards, and edge order before planning media."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.agents.ops.batch_rules import (
    _collect_character_card_source_node_ids,
    _has_non_scratch_media_or_asset,
    _is_spec_upload_sourced,
    _stamp_upload_provenance,
)
from app.agents.ops.edge_rules import normalize_edge_slot
from app.agents.ops.media_graph import MediaPlan, clone_spec, has_content
from app.agents.ops.serializers import (
    VALID_MODALITIES,
    VERSIONED_MEDIA_OUTPUT_KEYS,
    _check_node_writable,
    _is_asset_authorized,
)
from app.agents.ops.source_urls import _infer_direct_url_mime_type, _validate_create_node_direct_url
from app.agents.ops.timeline_rules import _restore_version_timeline_snapshot
from app.core.canvas_values import _as_str_list, _safe_float, _safe_int
from app.models.asset import Asset
from app.models.canvas import Canvas
from app.models.task import TaskItem


async def plan_node(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:
    from app.services.canvas_access import has_canvas_access

    deps = plan.deps
    canvas = plan.canvas
    db = plan.deps.db
    if op_name == "create_node":
        ref = str(raw_op.get("ref") or "").strip() or None
        mod = str(raw_op.get("node_type") or raw_op.get("modality") or "text").strip().lower()
        if mod not in VALID_MODALITIES:
            return
        v_url = ""
        v_key = None
        v_mime = ""
        v_asset_id = ""
        v_is_uploaded = False
        v_text = str(raw_op.get("text") or raw_op.get("content") or "").strip()
        direct_url_a, direct_key_a, direct_err_a = await _validate_create_node_direct_url(
            raw_op,
            modality=mod,
            deps=deps,
            db=db,
            preflight_remote_urls=plan.remote_urls,
        )
        if direct_err_a is not None:
            return
        if direct_url_a:
            v_url = direct_url_a
            v_key = direct_key_a
            v_mime = _infer_direct_url_mime_type(direct_url_a, mod)
            v_is_uploaded = True
        att_idx = raw_op.get("attachment_index")
        if att_idx is not None and not v_url:
            if isinstance(att_idx, bool):
                return
            try:
                att_idx_int = int(att_idx)
                if att_idx_int < 0 or att_idx_int >= len(deps.attachments):
                    return
                att = deps.attachments[att_idx_int]
                v_url = str(att.get("url") or att.get("public_url") or "").strip()
                v_asset_id = str(att.get("asset_id") or "").strip()
                att_is_gen_a = bool(
                    str(att.get("source") or "").strip().lower() == "generated"
                    or str(att.get("generation_provider") or "").strip()
                    or str(att.get("vendor_task_id") or "").strip()
                    or bool(att.get("is_generated"))
                )
                if not att_is_gen_a:
                    v_is_uploaded = True
            except (ValueError, IndexError, TypeError):
                return
        ast_id = str(raw_op.get("asset_id") or "").strip()
        if ast_id and not v_url:
            ast = await db.get(Asset, ast_id)
            ast_canvas = (
                await db.get(Canvas, ast.canvas_id)
                if (ast is not None and ast.canvas_id and ast.canvas_id != canvas.id)
                else (canvas if (ast is not None and ast.canvas_id == canvas.id) else None)
            )
            authorized_cids: set[str] = set()
            if (
                ast_canvas is not None
                and ast_canvas.id != canvas.id
                and deps.requester_user_id
                and await has_canvas_access(db, ast_canvas, deps.requester_user_id)
            ):
                authorized_cids.add(ast_canvas.id)
            acc_tids = await plan.accessible_teams()
            if ast is None or not _is_asset_authorized(
                ast,
                canvas=canvas,
                requester_user_id=deps.requester_user_id,
                asset_canvas=ast_canvas,
                authorized_canvas_ids=authorized_cids,
                accessible_team_ids=acc_tids,
            ):
                return
            ast_mod_a = str(ast.media_type or "").strip().lower()
            if ast_mod_a in VALID_MODALITIES and ast_mod_a != mod:
                return
            if not str(ast.public_url or "").startswith("node://"):
                v_url = str(ast.public_url or "").strip()
                v_key = str(ast.object_key or "").strip() or None
            v_asset_id = ast.id
            ast_meta = dict(ast.meta or {})
            if not v_text and ast_meta.get("text"):
                v_text = str(ast_meta.get("text") or "").strip()
        v_out_a: dict[str, Any] = {
            "url": v_url,
            "object_key": v_key,
            "text": v_text,
            **({"mime_type": v_mime} if v_mime else {}),
            **({"asset_id": v_asset_id} if v_asset_id else {}),
        }
        v_cfg_a: dict[str, Any] = {
            "prompt": str(raw_op.get("prompt") or "").strip(),
            "params": dict(raw_op["params"]) if isinstance(raw_op.get("params"), dict) else {},
        }
        if v_is_uploaded:
            _stamp_upload_provenance(v_cfg_a, v_out_a)
        vspec_new = {
            "id": f"virt_{idx}",
            "ref": ref,
            "from_stage_b_ref": None,
            "from_stage_b_tl_ref": None,
            "source_op_idx": idx,
            "source_sub_idx": 0,
            "node_type": mod,
            "status": "done" if (v_url or (mod == "text" and v_text)) else "idle",
            "title": str(raw_op.get("title") or mod),
            "is_group": False,
            "position_x": 180.0 + idx * 40.0,
            "position_y": 180.0,
            "url": v_url,
            "object_key": v_key,
            "mime_type": v_mime,
            "last_frame_url": "",
            "text": v_text,
            "transcript": "",
            "prompt": str(raw_op.get("prompt") or "").strip(),
            "output": v_out_a,
            "config": v_cfg_a,
            "orm_node": None,
            "auth_orm_node": None,
        }
        plan.register(vspec_new, ref=ref)
        return

    if op_name == "duplicate_node":
        src_sp = plan.resolve(str(raw_op.get("target") or ""))
        if src_sp is not None and not src_sp["is_group"]:
            ref = str(raw_op.get("ref") or "").strip() or None
            dup_sp = clone_spec(src_sp)
            dup_sp["id"] = f"virt_{idx}"
            dup_sp["source_op_idx"] = idx
            dup_sp["source_sub_idx"] = 0
            dup_sp["title"] = str(raw_op.get("title") or f"{src_sp['title']} 副本")[:200]
            dup_sp["orm_node"] = None
            dup_sp["config"]["locked"] = False
            plan.register(dup_sp, ref=ref)
        return

    if op_name == "split_version":
        src_sp = plan.resolve(str(raw_op.get("target") or ""))
        ver_num = _safe_int(raw_op.get("version"), 1)
        if src_sp is not None and not src_sp["is_group"]:
            versions_sv = list((src_sp.get("output") or {}).get("versions") or [])
            chosen_sv = next(
                (v for v in versions_sv if _safe_int(v.get("version"), 0) == ver_num),
                None,
            )
            if isinstance(chosen_sv, dict):
                ref = str(raw_op.get("ref") or "").strip() or None
                sv_top_chosen = {k: v for k, v in copy.deepcopy(chosen_sv).items() if k != "timeline_spec"}
                sv_out = {
                    **sv_top_chosen,
                    "active_version": 1,
                    "versions": [{**copy.deepcopy(chosen_sv), "version": 1}],
                }
                sv_cfg = {
                    **copy.deepcopy(dict(src_sp.get("config") or {})),
                    "prompt": str(chosen_sv.get("prompt") or ""),
                    "locked": False,
                }
                if isinstance(chosen_sv.get("timeline_spec"), dict):
                    sv_cfg["timeline_spec"] = {
                        **copy.deepcopy(chosen_sv["timeline_spec"]),
                        "revision": 1,
                    }
                else:
                    sv_cfg.pop("timeline_spec", None)
                sv_sp = {
                    "id": f"virt_{idx}",
                    "ref": ref,
                    "from_stage_b_ref": None,
                    "from_stage_b_tl_ref": None,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": src_sp["node_type"],
                    "title": str(raw_op.get("title") or f"{src_sp['title']} v{ver_num}")[:200],
                    "is_group": False,
                    "position_x": _safe_float(src_sp.get("position_x"), 180.0) + 64.0,
                    "position_y": _safe_float(src_sp.get("position_y"), 180.0),
                    "url": str(chosen_sv.get("url") or "").strip(),
                    "object_key": str(chosen_sv.get("object_key") or "").strip() or None,
                    "mime_type": str(chosen_sv.get("mime_type") or "").strip(),
                    "last_frame_url": str(chosen_sv.get("last_frame_url") or "").strip(),
                    "text": str(chosen_sv.get("text") or "").strip(),
                    "transcript": str(chosen_sv.get("transcript") or "").strip(),
                    "prompt": str(chosen_sv.get("prompt") or "").strip(),
                    "output": sv_out,
                    "config": sv_cfg,
                    "orm_node": None,
                    "auth_orm_node": src_sp.get("auth_orm_node") or src_sp.get("orm_node"),
                }
                plan.register(sv_sp, ref=ref)
        return

    if op_name == "set_active_version":
        tsp_v = plan.resolve(str(raw_op.get("target") or ""))
        ver_num = _safe_int(raw_op.get("version"), 1)
        if tsp_v is not None and not tsp_v["is_group"]:
            if tsp_v.get("orm_node") is not None and (await _check_node_writable(tsp_v["orm_node"], deps) is not None):
                return
            versions_av = list((tsp_v.get("output") or {}).get("versions") or [])
            chosen_av = next(
                (v for v in versions_av if _safe_int(v.get("version"), 0) == ver_num),
                None,
            )
            if isinstance(chosen_av, dict):
                upd_av = clone_spec(tsp_v)
                out_av = upd_av["output"]
                for k in VERSIONED_MEDIA_OUTPUT_KEYS:
                    if k in chosen_av:
                        out_av[k] = chosen_av[k]
                    else:
                        out_av.pop(k, None)
                out_av["active_version"] = ver_num
                upd_av["from_stage_b_ref"] = None
                upd_av["from_stage_b_tl_ref"] = None
                upd_av["url"] = str(out_av.get("url") or "").strip()
                upd_av["object_key"] = str(out_av.get("object_key") or "").strip() or None
                upd_av["mime_type"] = str(out_av.get("mime_type") or "").strip()
                upd_av["last_frame_url"] = str(out_av.get("last_frame_url") or "").strip()
                upd_av["text"] = str(out_av.get("text") or "").strip()
                upd_av["transcript"] = str(out_av.get("transcript") or "").strip()
                if str(chosen_av.get("prompt") or "").strip():
                    upd_av["config"]["prompt"] = str(chosen_av["prompt"])
                    upd_av["prompt"] = str(chosen_av["prompt"]).strip()
                restored_tl_cfg = _restore_version_timeline_snapshot(upd_av["config"], chosen_av)
                if restored_tl_cfg is not None:
                    upd_av["config"] = restored_tl_cfg
                plan.nodes[upd_av["id"]] = upd_av
        return

    if op_name == "update_node":
        tsp_u = plan.resolve(str(raw_op.get("target") or ""))
        if tsp_u is not None and not tsp_u["is_group"]:
            if tsp_u.get("orm_node") is not None and (await _check_node_writable(tsp_u["orm_node"], deps) is not None):
                return
            upd_u = clone_spec(tsp_u)
            if raw_op.get("title") is not None:
                upd_u["title"] = str(raw_op["title"]).strip()[:200] or upd_u["title"]
                plan.aliases.id_to_title[upd_u["id"]] = upd_u["title"]
            if raw_op.get("prompt") is not None:
                upd_u["config"]["prompt"] = str(raw_op["prompt"])
                upd_u["prompt"] = str(raw_op["prompt"]).strip()
            if isinstance(raw_op.get("params"), dict):
                upd_u["config"]["params"] = {
                    **dict(upd_u["config"].get("params") or {}),
                    **dict(raw_op["params"]),
                }
            new_txt_u = raw_op.get("text") if raw_op.get("text") is not None else raw_op.get("content")
            if new_txt_u is not None and upd_u["node_type"] == "text":
                upd_u["text"] = str(new_txt_u)
                upd_u["output"]["text"] = str(new_txt_u)
                upd_u["from_stage_b_ref"] = None
            plan.nodes[upd_u["id"]] = upd_u
        return


async def plan_group(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:

    deps = plan.deps
    if op_name == "group":
        raw_mems = _as_str_list(raw_op.get("members") if "members" in raw_op else raw_op.get("targets"))
        regroup_sim = bool(raw_op.get("regroup", False))
        grouped_owner: dict[str, str] = {}
        for v_nd in list(plan.nodes.values()):
            if v_nd.get("is_group"):
                for mid in list((v_nd.get("config") or {}).get("member_node_ids") or []):
                    grouped_owner[str(mid)] = str(v_nd["id"])
        sim_mids: list[str] = []
        for mtok in raw_mems:
            msp = plan.resolve(mtok)
            if msp is None or msp["is_group"]:
                continue
            mid_s = str(msp["id"])
            old_gid = grouped_owner.get(mid_s)
            if old_gid is not None:
                if not regroup_sim:
                    continue
                old_gsp = plan.nodes.get(old_gid)
                if old_gsp is not None:
                    if old_gsp.get("orm_node") is not None and (
                        await _check_node_writable(old_gsp["orm_node"], deps) is not None
                    ):
                        continue
                    upd_og = clone_spec(old_gsp)
                    upd_og["config"]["member_node_ids"] = [
                        m for m in list(upd_og["config"].get("member_node_ids") or []) if str(m) != mid_s
                    ]
                    plan.nodes[old_gid] = upd_og
            if mid_s not in sim_mids:
                sim_mids.append(mid_s)
        if sim_mids:
            ref = str(raw_op.get("ref") or "").strip() or None
            g_title_sim = str(raw_op.get("title") or "新建组").strip()[:120]
            grp_sp = {
                "id": f"virt_grp_{idx}",
                "ref": ref,
                "from_stage_b_ref": None,
                "node_type": "text",
                "title": g_title_sim,
                "is_group": True,
                "position_x": 0.0,
                "position_y": 0.0,
                "url": "",
                "object_key": None,
                "mime_type": "",
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": "",
                "output": {},
                "config": {"is_group": True, "member_node_ids": sim_mids},
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(grp_sp, ref=ref)
        return

    if op_name == "update_group":
        gsp = plan.resolve(str(raw_op.get("target") or ""))
        if gsp is not None and gsp["is_group"]:
            if gsp.get("orm_node") is not None and (await _check_node_writable(gsp["orm_node"], deps) is not None):
                return
            upd_g = clone_spec(gsp)
            cur_mids = [str(m) for m in list(upd_g["config"].get("member_node_ids") or [])]
            if raw_op.get("title") is not None:
                upd_g["title"] = str(raw_op["title"]).strip()[:120]
                plan.aliases.id_to_title[upd_g["id"]] = upd_g["title"]
            for tok in _as_str_list(raw_op.get("add_members")):
                msp = plan.resolve(tok)
                if msp and not msp["is_group"] and str(msp["id"]) not in cur_mids:
                    cur_mids.append(str(msp["id"]))
            rm_set = {
                str(msp["id"])
                for tok in _as_str_list(raw_op.get("remove_members"))
                if (msp := plan.resolve(tok)) is not None
            }
            if rm_set:
                cur_mids = [m for m in cur_mids if m not in rm_set]
            upd_g["config"]["member_node_ids"] = cur_mids
            plan.nodes[upd_g["id"]] = upd_g
        return

    if op_name == "ungroup":
        gsp = plan.resolve(str(raw_op.get("target") or ""))
        if gsp is not None and gsp["is_group"]:
            if gsp.get("orm_node") is not None and (await _check_node_writable(gsp["orm_node"], deps) is not None):
                return
            plan.remove(str(gsp["id"]))
        return


async def plan_delete(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:

    deps = plan.deps
    canvas = plan.canvas
    db = plan.deps.db
    if op_name == "delete_nodes":
        raw_del_toks = _as_str_list(raw_op.get("targets") if "targets" in raw_op else raw_op.get("target"))
        del_members_sim = bool(raw_op.get("delete_members", False))
        resolved_del_specs: list[dict[str, Any]] = []
        seen_del_res: set[str] = set()
        for dtok in raw_del_toks:
            dsp = plan.resolve(dtok)
            if dsp is not None and str(dsp["id"]) not in seen_del_res:
                seen_del_res.add(str(dsp["id"]))
                resolved_del_specs.append(dsp)
        resolved_del_specs.sort(key=lambda sp_item: 0 if sp_item.get("is_group") else 1)

        # Mirror Stage C same-run scratch silent-delete predicate so `plan.nodes`/`plan.edges` stay aligned!
        run_created_ids_sim: set[str] = {
            str(e.get("node_id") or "").strip()
            for e in list(deps.changeset or [])
            if isinstance(e, dict) and e.get("kind") == "create_node" and str(e.get("node_id") or "").strip()
        }
        for vk_sim, vsp_sim in plan.nodes.items():
            vid_sim = str(vsp_sim.get("id") or "")
            if vid_sim and vk_sim == vid_sim and vid_sim.startswith("virt_"):
                run_created_ids_sim.add(vid_sim)
        run_generated_ids_sim: set[str] = {
            str(e.get("node_id") or "").strip()
            for e in list(deps.changeset or [])
            if isinstance(e, dict) and e.get("kind") == "generate" and str(e.get("node_id") or "").strip()
        }
        last_agent_ver_sim: dict[str, int] = {}
        last_agent_ts_sim: dict[str, str] = {}
        for cs_e_sim in list(deps.changeset or []):
            if not isinstance(cs_e_sim, dict):
                continue
            cnid_s = str(cs_e_sim.get("node_id") or "").strip()
            if not cnid_s:
                continue
            if cs_e_sim.get("after_version") is not None:
                last_agent_ver_sim[cnid_s] = _safe_int(cs_e_sim.get("after_version"), 1)
            if cs_e_sim.get("after_updated_at"):
                last_agent_ts_sim[cnid_s] = str(cs_e_sim["after_updated_at"])

        writable_sim_map: dict[str, dict[str, Any]] = {}
        cand_scratch_db_ids_sim: set[str] = set()
        for dsp in resolved_del_specs:
            did = str(dsp["id"])
            if did in plan.removed:
                continue
            if dsp.get("orm_node") is not None and (await _check_node_writable(dsp["orm_node"], deps) is not None):
                continue
            writable_sim_map[did] = dsp
            if dsp.get("is_group"):
                if del_members_sim:
                    for mid in list((dsp.get("config") or {}).get("member_node_ids") or []):
                        msp = plan.resolve(str(mid))
                        if msp is None:
                            continue
                        mid_s = str(msp["id"])
                        if msp.get("orm_node") is not None and (
                            await _check_node_writable(msp["orm_node"], deps) is not None
                        ):
                            continue
                        writable_sim_map[mid_s] = msp
                        if mid_s in run_created_ids_sim and not mid_s.startswith("virt_"):
                            cand_scratch_db_ids_sim.add(mid_s)
            elif did in run_created_ids_sim and not did.startswith("virt_"):
                cand_scratch_db_ids_sim.add(did)

        completed_task_nids_sim: set[str] = set()
        card_source_nids_sim: set[str] = set()
        if cand_scratch_db_ids_sim or any(k.startswith("virt_") for k in writable_sim_map):
            if cand_scratch_db_ids_sim:
                completed_task_nids_sim = {
                    str(nid_t)
                    for nid_t in (
                        await db.scalars(
                            select(TaskItem.target_node_id).where(
                                TaskItem.canvas_id == deps.canvas_id,
                                TaskItem.target_node_id.in_(list(cand_scratch_db_ids_sim)),
                                TaskItem.status == "completed",
                            )
                        )
                    ).all()
                    if nid_t
                }
            fld_cards_sim: list[dict[str, Any]] = []
            if canvas.folder_id:
                from app.models.folder import CanvasFolder

                fld_sim = await db.get(CanvasFolder, canvas.folder_id)
                if fld_sim is not None:
                    fld_cards_sim = list((fld_sim.settings or {}).get("character_cards") or [])
            card_source_nids_sim = _collect_character_card_source_node_ids(canvas, fld_cards_sim)

        def _sim_collect_active_tl_refs(exclude_id: str) -> set[str]:
            from app.services.timeline_spec import (
                collect_timeline_media_refs,
                normalize_timeline_spec,
            )

            refs_out: set[str] = set()
            seen_v: set[str] = set()
            for vk, vsp in plan.nodes.items():
                vid_k = str(vsp.get("id") or "")
                if (
                    not vid_k
                    or vk != vid_k
                    or vid_k in seen_v
                    or vid_k in plan.removed
                    or vid_k == exclude_id
                    or vsp.get("is_group")
                ):
                    continue
                seen_v.add(vid_k)
                raw_tl = (vsp.get("config") or {}).get("timeline_spec")
                if not isinstance(raw_tl, dict):
                    continue
                try:
                    tl_sp, _ = normalize_timeline_spec(raw_tl)
                    for mr in collect_timeline_media_refs(tl_sp):
                        if mr.node_id:
                            refs_out.add(str(mr.node_id))
                    if tl_sp.subtitle and tl_sp.subtitle.source_node_id:
                        refs_out.add(str(tl_sp.subtitle.source_node_id))
                except Exception:
                    for lk in ("video_clips", "voice_clips", "sfx_clips"):
                        for it in list(raw_tl.get(lk) or []):
                            if isinstance(it, dict) and it.get("node_id"):
                                refs_out.add(str(it["node_id"]))
                    bgm_d = raw_tl.get("bgm")
                    if isinstance(bgm_d, dict) and bgm_d.get("node_id"):
                        refs_out.add(str(bgm_d["node_id"]))
                    sub_d = raw_tl.get("subtitle")
                    if isinstance(sub_d, dict) and sub_d.get("source_node_id"):
                        refs_out.add(str(sub_d["source_node_id"]))
            return refs_out

        def _sim_passes_non_edge_scratch_guards(
            sp_chk: dict[str, Any],
            _created_sim: set[str] = run_created_ids_sim,
            _gen_sim: set[str] = run_generated_ids_sim,
            _done_sim: set[str] = completed_task_nids_sim,
            _ver_sim: dict[str, int] = last_agent_ver_sim,
            _ts_sim: dict[str, str] = last_agent_ts_sim,
            _card_sim: set[str] = card_source_nids_sim,
        ) -> bool:
            sid = str(sp_chk["id"])
            if sid not in _created_sim:
                return False
            if sid in _gen_sim or sid in _done_sim:
                return False
            out_c = dict(sp_chk.get("output") or {})
            cfg_c = dict(sp_chk.get("config") or {})
            if str(out_c.get("vendor_task_id") or "").strip() or str(out_c.get("generation_provider") or "").strip():
                return False
            for v_it in list(out_c.get("versions") or []):
                if isinstance(v_it, dict) and (
                    str(v_it.get("vendor_task_id") or "").strip() or str(v_it.get("generation_provider") or "").strip()
                ):
                    return False
            if bool(cfg_c.get("locked")):
                return False
            orm_c = sp_chk.get("orm_node")
            if orm_c is not None and not sid.startswith("virt_"):
                if orm_c.execution_mode == "manual" or sid in (deps.active_node_ids or set()):
                    return False
                exp_v = _ver_sim.get(sid)
                if exp_v is not None and int(orm_c.version or 1) != exp_v:
                    return False
                exp_ts = _ts_sim.get(sid)
                if exp_ts and orm_c.updated_at is not None:
                    try:
                        cur_dt = orm_c.updated_at
                        if cur_dt.tzinfo is None:
                            cur_dt = cur_dt.replace(tzinfo=UTC)
                        exp_dt = datetime.fromisoformat(exp_ts.replace("Z", "+00:00"))
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=UTC)
                        if (cur_dt - exp_dt).total_seconds() > 0.05:
                            return False
                    except ValueError:
                        if orm_c.updated_at.isoformat() > exp_ts:
                            return False
            if _is_spec_upload_sourced(
                str(sp_chk.get("node_type") or ""),
                str(sp_chk.get("status") or ""),
                cfg_c,
                out_c,
                version=int(orm_c.version or 1) if orm_c is not None else 1,
            ):
                return False
            if sp_chk.get("from_stage_b_ref") or _has_non_scratch_media_or_asset(out_c):
                return False
            if sid in _card_sim or sid in _sim_collect_active_tl_refs(sid):
                return False
            return True

        empty_target_ids_sim: set[str] = set()
        scratch_cand_ids_sim: set[str] = set()
        for sid_w, sp_w in writable_sim_map.items():
            if sp_w.get("is_group"):
                continue
            if has_content(sp_w):
                if _sim_passes_non_edge_scratch_guards(sp_w):
                    scratch_cand_ids_sim.add(sid_w)
            else:
                empty_target_ids_sim.add(sid_w)

        changed_sim_fp = True
        while changed_sim_fp:
            changed_sim_fp = False
            for dsp in resolved_del_specs:
                if dsp.get("is_group") and del_members_sim and str(dsp["id"]) in writable_sim_map:
                    g_mids = [
                        str(mid)
                        for mid in list((dsp.get("config") or {}).get("member_node_ids") or [])
                        if str(mid) in writable_sim_map
                    ]
                    if any(has_content(writable_sim_map[m_id]) and m_id not in scratch_cand_ids_sim for m_id in g_mids):
                        for m_id in g_mids:
                            if m_id in scratch_cand_ids_sim:
                                scratch_cand_ids_sim.discard(m_id)
                                changed_sim_fp = True
                            if m_id in empty_target_ids_sim:
                                empty_target_ids_sim.discard(m_id)
                                changed_sim_fp = True
            allowed_sim_nb = run_created_ids_sim & (empty_target_ids_sim | scratch_cand_ids_sim)
            for sc_id in list(scratch_cand_ids_sim):
                has_ext_e = False
                for e_sim in plan.edges:
                    src_e = str(e_sim.get("source_node_id") or "")
                    dst_e = str(e_sim.get("target_node_id") or "")
                    if src_e == sc_id:
                        oth_id = dst_e
                    elif dst_e == sc_id:
                        oth_id = src_e
                    else:
                        continue
                    if not oth_id or oth_id == sc_id or oth_id in plan.removed:
                        continue
                    if oth_id not in allowed_sim_nb:
                        has_ext_e = True
                        break
                if has_ext_e:
                    scratch_cand_ids_sim.discard(sc_id)
                    changed_sim_fp = True

        seen_del_sim: set[str] = set()
        imm_del_ids: list[str] = []
        for dsp in resolved_del_specs:
            did = str(dsp["id"])
            if did in seen_del_sim or did in plan.removed or did not in writable_sim_map:
                continue
            if dsp.get("is_group"):
                seen_del_sim.add(did)
                if del_members_sim:
                    has_confirm_mem = False
                    imm_mems: list[str] = []
                    for mid in list((dsp.get("config") or {}).get("member_node_ids") or []):
                        msp = plan.resolve(str(mid))
                        if msp is None or str(msp["id"]) in seen_del_sim:
                            continue
                        mid_s = str(msp["id"])
                        if mid_s not in writable_sim_map:
                            continue
                        seen_del_sim.add(mid_s)
                        if has_content(msp):
                            if mid_s in scratch_cand_ids_sim:
                                imm_mems.append(mid_s)
                            else:
                                has_confirm_mem = True
                        else:
                            imm_mems.append(mid_s)
                    if not has_confirm_mem:
                        imm_del_ids.append(did)
                        imm_del_ids.extend(imm_mems)
                else:
                    imm_del_ids.append(did)
            else:
                seen_del_sim.add(did)
                if not has_content(dsp) or did in scratch_cand_ids_sim:
                    imm_del_ids.append(did)

        for rid in imm_del_ids:
            plan.remove(rid)
        return


async def plan_links(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:

    if op_name == "move_nodes":
        mv_pl = str(raw_op.get("placement") or "").strip().lower()
        mv_anc_tok = raw_op.get("anchor") or raw_op.get("anchor_ref") or raw_op.get("group")
        mv_anc_sp = plan.resolve(str(mv_anc_tok)) if mv_anc_tok else None
        raw_mv_toks = _as_str_list(raw_op.get("targets") if "targets" in raw_op else raw_op.get("target"))
        mv_ids = [
            str(msp["id"]) for tok in raw_mv_toks if (msp := plan.resolve(tok)) is not None and not msp["is_group"]
        ]
        if mv_ids and mv_pl == "in_group" and mv_anc_sp is not None and mv_anc_sp.get("is_group"):
            tgt_gid = str(mv_anc_sp["id"])
            mv_id_set = set(mv_ids)
            for gk, gv in list(plan.nodes.items()):
                if gv.get("is_group") and gk == str(gv["id"]) and gk != tgt_gid:
                    mids_g = [str(m) for m in list((gv.get("config") or {}).get("member_node_ids") or [])]
                    if any(m in mv_id_set for m in mids_g):
                        upd_gv = clone_spec(gv)
                        upd_gv["config"]["member_node_ids"] = [m for m in mids_g if m not in mv_id_set]
                        plan.nodes[gk] = upd_gv
            upd_tgt = clone_spec(plan.nodes[tgt_gid])
            cur_t_mids = [str(m) for m in list((upd_tgt.get("config") or {}).get("member_node_ids") or [])]
            for mid_a in mv_ids:
                if mid_a not in cur_t_mids:
                    cur_t_mids.append(mid_a)
            upd_tgt["config"]["member_node_ids"] = cur_t_mids
            plan.nodes[tgt_gid] = upd_tgt
        elif mv_ids and (mv_pl == "outside_group" or mv_anc_sp is not None):
            anc_gid: str | None = None
            if mv_anc_sp is not None:
                if mv_anc_sp.get("is_group"):
                    anc_gid = str(mv_anc_sp["id"])
                else:
                    for gk, gv in plan.nodes.items():
                        if gv.get("is_group") and gk == str(gv["id"]):
                            if str(mv_anc_sp["id"]) in [
                                str(m) for m in list((gv.get("config") or {}).get("member_node_ids") or [])
                            ]:
                                anc_gid = gk
                                break
            detach_ids = set(mv_ids)
            for gk, gv in list(plan.nodes.items()):
                if gv.get("is_group") and gk == str(gv["id"]):
                    if mv_pl != "outside_group" and anc_gid is not None and gk == anc_gid:
                        continue
                    mids_g = [str(m) for m in list((gv.get("config") or {}).get("member_node_ids") or [])]
                    if any(m in detach_ids for m in mids_g):
                        upd_gv = clone_spec(gv)
                        upd_gv["config"]["member_node_ids"] = [m for m in mids_g if m not in detach_ids]
                        plan.nodes[gk] = upd_gv
        return

    if op_name == "connect":
        src_c = plan.resolve(str(raw_op.get("source") or ""))
        dst_c = plan.resolve(str(raw_op.get("target") or ""))
        if (
            src_c is not None
            and dst_c is not None
            and not src_c["is_group"]
            and not dst_c["is_group"]
            and src_c["id"] != dst_c["id"]
        ):
            slot_c, slot_c_err = normalize_edge_slot(raw_op.get("slot"))
            if not slot_c_err:
                dup_e = next(
                    (
                        e
                        for e in plan.edges
                        if e["source_node_id"] == src_c["id"] and e["target_node_id"] == dst_c["id"]
                    ),
                    None,
                )
                if dup_e is not None:
                    if "slot" in raw_op:
                        if slot_c:
                            dup_e["edge_meta"]["slot"] = slot_c
                        else:
                            dup_e["edge_meta"].pop("slot", None)
                else:
                    plan.edges.append(
                        {
                            "id": f"virt_edg_{idx}",
                            "source_node_id": src_c["id"],
                            "target_node_id": dst_c["id"],
                            "edge_meta": {"slot": slot_c} if slot_c else {},
                        }
                    )
        return

    if op_name == "disconnect":
        eid_d = str(raw_op.get("edge_id") or "").strip()
        if eid_d:
            plan.edges = [e for e in plan.edges if e["id"] != eid_d]
        else:
            src_d = plan.resolve(str(raw_op.get("source") or ""))
            dst_d = plan.resolve(str(raw_op.get("target") or ""))
            if src_d is not None and dst_d is not None:
                plan.edges = [
                    e
                    for e in plan.edges
                    if not (e["source_node_id"] == src_d["id"] and e["target_node_id"] == dst_d["id"])
                ]
        return


async def plan_prompt(plan: MediaPlan, idx: int, raw_op: dict[str, Any], op_name: str) -> None:

    deps = plan.deps
    if op_name in ("image_studio_prompt", "multi_angle", "relight", "erase", "cutout"):
        _isp_mode = (
            str(raw_op.get("mode") or "multi_angle").strip().lower() if op_name == "image_studio_prompt" else op_name
        )
        _m_set_isp = getattr(getattr(deps, "models", None), "settings", None)
        if (
            _isp_mode == "cutout"
            and not deps.allow_sandbox
            and _m_set_isp is not None
            and not bool(getattr(_m_set_isp, "volcengine_ark_api_key", ""))
        ):
            return
        ref_isp = str(raw_op.get("ref") or "").strip() or None
        if ref_isp:
            v_isp = {
                "id": f"virt_{idx}_{ref_isp}",
                "ref": ref_isp,
                "from_stage_b_ref": None,
                "source_op_idx": idx,
                "source_sub_idx": 0,
                "node_type": "image",
                "status": "idle",
                "title": str(raw_op.get("title") or op_name),
                "is_group": False,
                "position_x": 240.0 + idx * 40.0,
                "position_y": 180.0,
                "url": "",
                "object_key": None,
                "mime_type": "image/png",
                "last_frame_url": "",
                "text": "",
                "transcript": "",
                "prompt": str(raw_op.get("prompt") or ""),
                "output": {},
                "config": {},
                "orm_node": None,
                "auth_orm_node": None,
            }
            plan.register(v_isp, ref=ref_isp)
        return
