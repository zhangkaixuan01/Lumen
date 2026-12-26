"""Preflight a virtual graph under a short read transaction before invoking media workers."""

from __future__ import annotations

import copy
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select

from app.agents.aliases import AliasRegistry, is_group_node
from app.agents.deps import AgentDeps
from app.agents.ops.batch_rules import (
    _coerce_optional_revision,
    _coerce_timeline_bool,
    _collect_character_card_source_node_ids,
    _extract_audio_purpose_from_spec,
    _has_non_scratch_media_or_asset,
    _is_spec_upload_sourced,
    _normalize_extend_direction,
    _parse_extract_audio_time_range,
    _resolve_split_grid_refs,
    _sort_storyboard_video_specs,
    _stamp_upload_provenance,
)
from app.agents.ops.media_rendering import render_media_jobs
from app.agents.ops.ops_catalog import (
    MEDIA_STUDIO_OPS,
    VALID_IMAGE_PROCESS_MODES,
)
from app.agents.ops.serializers import (
    VALID_MODALITIES,
    VERSIONED_MEDIA_OUTPUT_KEYS,
    _as_str_list,
    _check_node_writable,
    _is_asset_authorized,
    _safe_float,
    _safe_int,
    normalize_edge_slot,
    normalize_node_model_spec,
)
from app.agents.ops.source_urls import _infer_direct_url_mime_type, _validate_create_node_direct_url
from app.agents.ops.timeline_rules import (
    _enrich_timeline_ops_for_sim,
    _infer_rough_cut_default_sub_style,
    _make_sfx_resolver,
    _normalize_rough_cut_explicit_cues,
    _restore_version_timeline_snapshot,
    _vspec_to_media_ref_info,
)
from app.core.database import release_readonly_tx
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import TaskItem
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)


async def _stage_a_and_b_prepare_media(
    *,
    deps: AgentDeps,
    executable_ops: list[dict[str, Any]],
    was_in_tx_at_entry: bool,
    preflight_remote_urls: dict[str, bool] | None = None,
) -> tuple[dict[int, dict[str, Any]], list[str]]:
    """Run Stage A (short read pre-flight, releasing DB read tx) + Stage B (lock-free worker-thread media I/O)."""
    from app.api.deps import has_canvas_access
    from app.core.user_credentials import resolve_user_registry
    from app.services.image_studio import (
        parse_grid_spec,
    )
    from app.services.library_ops import get_user_team_ids as get_user_accessible_team_ids
    from app.services.rough_cut import _is_svg_output
    from app.services.video_clip import (
        is_svg_video_output,
    )

    _ = was_in_tx_at_entry
    db = deps.db
    staged_media: dict[int, dict[str, Any]] = {}
    all_uploaded_keys: list[str] = []

    async def _release_clean_read_tx() -> None:
        await release_readonly_tx(db)

    # ---------------- STAGE A: Short Read Pre-Flight ----------------
    canvas = await db.scalar(select(Canvas).where(Canvas.id == deps.canvas_id))
    if canvas is None:
        await _release_clean_read_tx()
        return {}, []

    stage_a_nodes = list(
        (
            await db.scalars(
                select(CanvasNode)
                .where(CanvasNode.canvas_id == deps.canvas_id)
                .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
            )
        ).all()
    )
    stage_a_edges = list((await db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == deps.canvas_id))).all())

    sim_aliases = AliasRegistry()
    sim_aliases.restore(copy.deepcopy(deps.aliases.snapshot()))
    for nd in stage_a_nodes:
        sim_aliases.register_node(nd)

    # Lightweight read-only views of nodes & edges in Stage A; only `_clone_vspec` copies nodes actually
    # referenced/mutated by ops (avoiding O(N_canvas) deep copies of multi-version `output` arrays!).
    virtual_nodes: dict[str, dict[str, Any]] = {}
    for nd in stage_a_nodes:
        out_d = nd.output if isinstance(nd.output, dict) else {}
        cfg_d = nd.config if isinstance(nd.config, dict) else {}
        virtual_nodes[nd.id] = {
            "id": nd.id,
            "ref": None,
            "from_stage_b_ref": None,
            "from_stage_b_tl_ref": None,
            "source_op_idx": None,
            "source_sub_idx": 0,
            "node_type": nd.node_type,
            "status": str(nd.status or "idle"),
            "title": nd.title or nd.node_type,
            "is_group": is_group_node(nd),
            "position_x": float(nd.position_x),
            "position_y": float(nd.position_y),
            "url": str(out_d.get("url") or "").strip(),
            "object_key": str(out_d.get("object_key") or "").strip() or None,
            "mime_type": str(out_d.get("mime_type") or "").strip(),
            "last_frame_url": str(out_d.get("last_frame_url") or "").strip(),
            "text": str(out_d.get("text") or "").strip(),
            "transcript": str(out_d.get("transcript") or "").strip(),
            "prompt": str(cfg_d.get("prompt") or "").strip(),
            "output": out_d,
            "config": cfg_d,
            "orm_node": nd,
            "auth_orm_node": nd,
        }

    sim_edges: list[dict[str, Any]] = [
        {
            "id": e.id,
            "source_node_id": e.source_node_id,
            "target_node_id": e.target_node_id,
            "edge_meta": dict(e.edge_meta or {}),
        }
        for e in stage_a_edges
    ]
    sim_removed_ids: set[str] = set()
    stage_a_jobs: dict[int, dict[str, Any]] = {}

    stage_a_accessible_tids: set[str] | None = None
    has_loaded_tids = False
    cached_asr_models: Any = None
    has_loaded_asr_models = False

    async def _get_stage_a_accessible_tids() -> set[str] | None:
        nonlocal stage_a_accessible_tids, has_loaded_tids
        if not has_loaded_tids:
            has_loaded_tids = True
            if deps.requester_user_id:
                stage_a_accessible_tids = await get_user_accessible_team_ids(db, deps.requester_user_id)
        return stage_a_accessible_tids

    def _clone_vspec(sp: dict[str, Any]) -> dict[str, Any]:
        cloned = dict(sp)
        raw_out = dict(sp.get("output") or {})
        raw_vers = raw_out.pop("versions", None)
        cloned_out = copy.deepcopy(raw_out)
        if raw_vers is not None:
            cloned_out["versions"] = raw_vers
        cloned["output"] = cloned_out
        cloned["config"] = copy.deepcopy(dict(sp.get("config") or {}))
        return cloned

    def _register_virtual_spec(vspec: dict[str, Any], *, ref: str | None = None) -> None:
        vid = str(vspec["id"])
        virtual_nodes[vid] = vspec
        if vid not in sim_aliases.id_to_alias:
            sim_aliases.id_to_alias[vid] = vid
            sim_aliases.alias_to_id[vid] = vid
        if vid not in sim_aliases.node_order:
            sim_aliases.node_order.append(vid)
        sim_aliases.id_to_title[vid] = str(vspec.get("title") or vspec.get("node_type") or "").strip()
        if ref and ref.strip():
            r_clean = ref.strip()
            vspec["ref"] = r_clean
            sim_aliases.bind_ref(r_clean, vid)
            virtual_nodes[r_clean] = vspec

    def _sim_resolve_spec(token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        tok = str(token).strip()
        if tok in virtual_nodes:
            sp = virtual_nodes[tok]
            return None if str(sp.get("id") or "") in sim_removed_ids else sp
        nid = sim_aliases.resolve(tok, preferred_ids=deps.selected_node_ids or None)
        if nid and nid not in sim_removed_ids and nid in virtual_nodes:
            return virtual_nodes[nid]
        return None

    def _sim_spec_has_content(sp: dict[str, Any]) -> bool:
        if sp.get("is_group"):
            return False
        if sp.get("url") or sp.get("text") or sp.get("from_stage_b_ref"):
            return True
        if list((sp.get("output") or {}).get("versions") or []):
            return True
        return False

    def _sim_remove_node_id(rid: str) -> None:
        nonlocal sim_edges
        sim_removed_ids.add(rid)
        removed_sp = virtual_nodes.pop(rid, None)
        if removed_sp is not None and removed_sp.get("ref"):
            ref_k = str(removed_sp["ref"])
            if virtual_nodes.get(ref_k) is removed_sp:
                virtual_nodes.pop(ref_k, None)
        if hasattr(sim_aliases, "unregister_node"):
            sim_aliases.unregister_node(rid)
        for gk, gv in list(virtual_nodes.items()):
            if gv.get("is_group") and gk == str(gv.get("id") or ""):
                mids_g = [str(m) for m in list((gv.get("config") or {}).get("member_node_ids") or [])]
                if rid in mids_g:
                    upd_gv = _clone_vspec(gv)
                    upd_gv["config"]["member_node_ids"] = [m for m in mids_g if m != rid]
                    virtual_nodes[gk] = upd_gv
                    if upd_gv.get("ref"):
                        virtual_nodes[str(upd_gv["ref"])] = upd_gv
        sim_edges = [e for e in sim_edges if e["source_node_id"] != rid and e["target_node_id"] != rid]

    async def _verify_stage_a_url_or_key_authorized(
        url: str,
        object_key: str | None,
        auth_node: Any,
    ) -> str | None:
        _ = auth_node
        clean_u = str(url or "").strip()
        raw_ok = str(object_key or "").strip() if object_key is not None else ""
        is_int_u = bool(clean_u and is_internal_storage_url(clean_u, storage=deps.storage))
        if not raw_ok and not is_int_u:
            return None

        cands: list[str] = []
        if raw_ok:
            norm_ok = extract_storage_object_key(object_key=raw_ok, storage=deps.storage)
            if norm_ok is None:
                return "拒绝越界或非法存储路径访问"
            cands.append(norm_ok)
        if is_int_u:
            norm_u = extract_storage_object_key(clean_u, storage=deps.storage)
            if norm_u is None:
                return "拒绝越界或非法内部存储链接"
            cands.append(norm_u)

        local_root: Path | None = getattr(deps.storage, "root", None)
        root_resolved = local_root.resolve() if local_root is not None else None
        is_unowned_canvas = bool(not canvas.user_id and not canvas.team_id)
        allow_anon_same = bool(deps.requester_user_id is None or is_unowned_canvas)
        for cand_key in dict.fromkeys(cands):
            if normalize_storage_object_key(cand_key) is None:
                return "拒绝越界存储路径访问"
            if root_resolved is not None:
                if hasattr(deps.storage, "_resolve_safe_path"):
                    try:
                        deps.storage._resolve_safe_path(cand_key)  # type: ignore[attr-defined]
                    except ValueError:
                        return "拒绝越界存储路径访问"
                else:
                    try:
                        (root_resolved / cand_key).resolve().relative_to(root_resolved)
                    except ValueError:
                        return "拒绝越界存储路径访问"
            eff_req_uid = (
                None
                if (cand_key.lower().startswith(f"canvas/{deps.canvas_id.lower()}/") and is_unowned_canvas)
                else deps.requester_user_id
            )
            allowed = await is_storage_object_key_authorized(
                cand_key,
                db=db,
                requester_user_id=eff_req_uid,
                canvas_id=deps.canvas_id,
                allow_unauthenticated_same_canvas=allow_anon_same,
            )
            if not allowed:
                return "无权访问目标节点的本地媒体文件"
        return None

    async def _verify_stage_a_spec_authorized(
        sp: dict[str, Any],
        *,
        check_last_frame: bool = False,
    ) -> str | None:
        if sp.get("from_stage_b_ref"):
            return None
        auth_nd = sp.get("auth_orm_node") or sp.get("orm_node")
        err = await _verify_stage_a_url_or_key_authorized(
            str(sp.get("url") or ""),
            sp.get("object_key"),
            auth_nd,
        )
        if err:
            return err
        if check_last_frame and sp.get("last_frame_url"):
            lf_err = await _verify_stage_a_url_or_key_authorized(
                str(sp.get("last_frame_url") or ""),
                None,
                auth_nd,
            )
            if lf_err:
                return lf_err
        return None

    for idx, raw_op in enumerate(executable_ops):
        if not isinstance(raw_op, dict):
            continue
        op_name = str(raw_op.get("op") or raw_op.get("type") or "").strip().lower()

        if op_name == "create_node":
            ref = str(raw_op.get("ref") or "").strip() or None
            mod = str(raw_op.get("node_type") or raw_op.get("modality") or "text").strip().lower()
            if mod not in VALID_MODALITIES:
                continue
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
                preflight_remote_urls=preflight_remote_urls,
            )
            if direct_err_a is not None:
                continue
            if direct_url_a:
                v_url = direct_url_a
                v_key = direct_key_a
                v_mime = _infer_direct_url_mime_type(direct_url_a, mod)
                v_is_uploaded = True
            att_idx = raw_op.get("attachment_index")
            if att_idx is not None and not v_url:
                if isinstance(att_idx, bool):
                    continue
                try:
                    att_idx_int = int(att_idx)
                    if att_idx_int < 0 or att_idx_int >= len(deps.attachments):
                        continue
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
                    continue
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
                acc_tids = await _get_stage_a_accessible_tids()
                if ast is None or not _is_asset_authorized(
                    ast,
                    canvas=canvas,
                    requester_user_id=deps.requester_user_id,
                    asset_canvas=ast_canvas,
                    authorized_canvas_ids=authorized_cids,
                    accessible_team_ids=acc_tids,
                ):
                    continue
                ast_mod_a = str(ast.media_type or "").strip().lower()
                if ast_mod_a in VALID_MODALITIES and ast_mod_a != mod:
                    continue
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
            _register_virtual_spec(vspec_new, ref=ref)
            continue

        if op_name == "duplicate_node":
            src_sp = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if src_sp is not None and not src_sp["is_group"]:
                ref = str(raw_op.get("ref") or "").strip() or None
                dup_sp = _clone_vspec(src_sp)
                dup_sp["id"] = f"virt_{idx}"
                dup_sp["source_op_idx"] = idx
                dup_sp["source_sub_idx"] = 0
                dup_sp["title"] = str(raw_op.get("title") or f"{src_sp['title']} 副本")[:200]
                dup_sp["orm_node"] = None
                dup_sp["config"]["locked"] = False
                _register_virtual_spec(dup_sp, ref=ref)
            continue

        if op_name == "split_version":
            src_sp = _sim_resolve_spec(str(raw_op.get("target") or ""))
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
                    _register_virtual_spec(sv_sp, ref=ref)
            continue

        if op_name == "set_active_version":
            tsp_v = _sim_resolve_spec(str(raw_op.get("target") or ""))
            ver_num = _safe_int(raw_op.get("version"), 1)
            if tsp_v is not None and not tsp_v["is_group"]:
                if tsp_v.get("orm_node") is not None and (
                    await _check_node_writable(tsp_v["orm_node"], deps) is not None
                ):
                    continue
                versions_av = list((tsp_v.get("output") or {}).get("versions") or [])
                chosen_av = next(
                    (v for v in versions_av if _safe_int(v.get("version"), 0) == ver_num),
                    None,
                )
                if isinstance(chosen_av, dict):
                    upd_av = _clone_vspec(tsp_v)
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
                    virtual_nodes[upd_av["id"]] = upd_av
                    if upd_av.get("ref"):
                        virtual_nodes[str(upd_av["ref"])] = upd_av
            continue

        if op_name == "update_node":
            tsp_u = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tsp_u is not None and not tsp_u["is_group"]:
                if tsp_u.get("orm_node") is not None and (
                    await _check_node_writable(tsp_u["orm_node"], deps) is not None
                ):
                    continue
                upd_u = _clone_vspec(tsp_u)
                if raw_op.get("title") is not None:
                    upd_u["title"] = str(raw_op["title"]).strip()[:200] or upd_u["title"]
                    sim_aliases.id_to_title[upd_u["id"]] = upd_u["title"]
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
                virtual_nodes[upd_u["id"]] = upd_u
                if upd_u.get("ref"):
                    virtual_nodes[str(upd_u["ref"])] = upd_u
            continue

        if op_name == "group":
            raw_mems = _as_str_list(raw_op.get("members") if "members" in raw_op else raw_op.get("targets"))
            regroup_sim = bool(raw_op.get("regroup", False))
            grouped_owner: dict[str, str] = {}
            for v_nd in list(virtual_nodes.values()):
                if v_nd.get("is_group"):
                    for mid in list((v_nd.get("config") or {}).get("member_node_ids") or []):
                        grouped_owner[str(mid)] = str(v_nd["id"])
            sim_mids: list[str] = []
            for mtok in raw_mems:
                msp = _sim_resolve_spec(mtok)
                if msp is None or msp["is_group"]:
                    continue
                mid_s = str(msp["id"])
                old_gid = grouped_owner.get(mid_s)
                if old_gid is not None:
                    if not regroup_sim:
                        continue
                    old_gsp = virtual_nodes.get(old_gid)
                    if old_gsp is not None:
                        if old_gsp.get("orm_node") is not None and (
                            await _check_node_writable(old_gsp["orm_node"], deps) is not None
                        ):
                            continue
                        upd_og = _clone_vspec(old_gsp)
                        upd_og["config"]["member_node_ids"] = [
                            m for m in list(upd_og["config"].get("member_node_ids") or []) if str(m) != mid_s
                        ]
                        virtual_nodes[old_gid] = upd_og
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
                _register_virtual_spec(grp_sp, ref=ref)
            continue

        if op_name == "update_group":
            gsp = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if gsp is not None and gsp["is_group"]:
                if gsp.get("orm_node") is not None and (await _check_node_writable(gsp["orm_node"], deps) is not None):
                    continue
                upd_g = _clone_vspec(gsp)
                cur_mids = [str(m) for m in list(upd_g["config"].get("member_node_ids") or [])]
                if raw_op.get("title") is not None:
                    upd_g["title"] = str(raw_op["title"]).strip()[:120]
                    sim_aliases.id_to_title[upd_g["id"]] = upd_g["title"]
                for tok in _as_str_list(raw_op.get("add_members")):
                    msp = _sim_resolve_spec(tok)
                    if msp and not msp["is_group"] and str(msp["id"]) not in cur_mids:
                        cur_mids.append(str(msp["id"]))
                rm_set = {
                    str(msp["id"])
                    for tok in _as_str_list(raw_op.get("remove_members"))
                    if (msp := _sim_resolve_spec(tok)) is not None
                }
                if rm_set:
                    cur_mids = [m for m in cur_mids if m not in rm_set]
                upd_g["config"]["member_node_ids"] = cur_mids
                virtual_nodes[upd_g["id"]] = upd_g
                if upd_g.get("ref"):
                    virtual_nodes[str(upd_g["ref"])] = upd_g
            continue

        if op_name == "ungroup":
            gsp = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if gsp is not None and gsp["is_group"]:
                if gsp.get("orm_node") is not None and (await _check_node_writable(gsp["orm_node"], deps) is not None):
                    continue
                _sim_remove_node_id(str(gsp["id"]))
            continue

        if op_name == "delete_nodes":
            raw_del_toks = _as_str_list(raw_op.get("targets") if "targets" in raw_op else raw_op.get("target"))
            del_members_sim = bool(raw_op.get("delete_members", False))
            resolved_del_specs: list[dict[str, Any]] = []
            seen_del_res: set[str] = set()
            for dtok in raw_del_toks:
                dsp = _sim_resolve_spec(dtok)
                if dsp is not None and str(dsp["id"]) not in seen_del_res:
                    seen_del_res.add(str(dsp["id"]))
                    resolved_del_specs.append(dsp)
            resolved_del_specs.sort(key=lambda sp_item: 0 if sp_item.get("is_group") else 1)

            # Mirror Stage C same-run scratch silent-delete predicate so `virtual_nodes`/`sim_edges` stay aligned!
            run_created_ids_sim: set[str] = {
                str(e.get("node_id") or "").strip()
                for e in list(deps.changeset or [])
                if isinstance(e, dict) and e.get("kind") == "create_node" and str(e.get("node_id") or "").strip()
            }
            for vk_sim, vsp_sim in virtual_nodes.items():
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
                if did in sim_removed_ids:
                    continue
                if dsp.get("orm_node") is not None and (await _check_node_writable(dsp["orm_node"], deps) is not None):
                    continue
                writable_sim_map[did] = dsp
                if dsp.get("is_group"):
                    if del_members_sim:
                        for mid in list((dsp.get("config") or {}).get("member_node_ids") or []):
                            msp = _sim_resolve_spec(str(mid))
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
                for vk, vsp in virtual_nodes.items():
                    vid_k = str(vsp.get("id") or "")
                    if (
                        not vid_k
                        or vk != vid_k
                        or vid_k in seen_v
                        or vid_k in sim_removed_ids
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
                if (
                    str(out_c.get("vendor_task_id") or "").strip()
                    or str(out_c.get("generation_provider") or "").strip()
                ):
                    return False
                for v_it in list(out_c.get("versions") or []):
                    if isinstance(v_it, dict) and (
                        str(v_it.get("vendor_task_id") or "").strip()
                        or str(v_it.get("generation_provider") or "").strip()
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
                if _sim_spec_has_content(sp_w):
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
                        if any(
                            _sim_spec_has_content(writable_sim_map[m_id]) and m_id not in scratch_cand_ids_sim
                            for m_id in g_mids
                        ):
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
                    for e_sim in sim_edges:
                        src_e = str(e_sim.get("source_node_id") or "")
                        dst_e = str(e_sim.get("target_node_id") or "")
                        if src_e == sc_id:
                            oth_id = dst_e
                        elif dst_e == sc_id:
                            oth_id = src_e
                        else:
                            continue
                        if not oth_id or oth_id == sc_id or oth_id in sim_removed_ids:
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
                if did in seen_del_sim or did in sim_removed_ids or did not in writable_sim_map:
                    continue
                if dsp.get("is_group"):
                    seen_del_sim.add(did)
                    if del_members_sim:
                        has_confirm_mem = False
                        imm_mems: list[str] = []
                        for mid in list((dsp.get("config") or {}).get("member_node_ids") or []):
                            msp = _sim_resolve_spec(str(mid))
                            if msp is None or str(msp["id"]) in seen_del_sim:
                                continue
                            mid_s = str(msp["id"])
                            if mid_s not in writable_sim_map:
                                continue
                            seen_del_sim.add(mid_s)
                            if _sim_spec_has_content(msp):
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
                    if not _sim_spec_has_content(dsp) or did in scratch_cand_ids_sim:
                        imm_del_ids.append(did)

            for rid in imm_del_ids:
                _sim_remove_node_id(rid)
            continue

        if op_name == "move_nodes":
            mv_pl = str(raw_op.get("placement") or "").strip().lower()
            mv_anc_tok = raw_op.get("anchor") or raw_op.get("anchor_ref") or raw_op.get("group")
            mv_anc_sp = _sim_resolve_spec(str(mv_anc_tok)) if mv_anc_tok else None
            raw_mv_toks = _as_str_list(raw_op.get("targets") if "targets" in raw_op else raw_op.get("target"))
            mv_ids = [
                str(msp["id"])
                for tok in raw_mv_toks
                if (msp := _sim_resolve_spec(tok)) is not None and not msp["is_group"]
            ]
            if mv_ids and mv_pl == "in_group" and mv_anc_sp is not None and mv_anc_sp.get("is_group"):
                tgt_gid = str(mv_anc_sp["id"])
                mv_id_set = set(mv_ids)
                for gk, gv in list(virtual_nodes.items()):
                    if gv.get("is_group") and gk == str(gv["id"]) and gk != tgt_gid:
                        mids_g = [str(m) for m in list((gv.get("config") or {}).get("member_node_ids") or [])]
                        if any(m in mv_id_set for m in mids_g):
                            upd_gv = _clone_vspec(gv)
                            upd_gv["config"]["member_node_ids"] = [m for m in mids_g if m not in mv_id_set]
                            virtual_nodes[gk] = upd_gv
                            if upd_gv.get("ref"):
                                virtual_nodes[str(upd_gv["ref"])] = upd_gv
                upd_tgt = _clone_vspec(virtual_nodes[tgt_gid])
                cur_t_mids = [str(m) for m in list((upd_tgt.get("config") or {}).get("member_node_ids") or [])]
                for mid_a in mv_ids:
                    if mid_a not in cur_t_mids:
                        cur_t_mids.append(mid_a)
                upd_tgt["config"]["member_node_ids"] = cur_t_mids
                virtual_nodes[tgt_gid] = upd_tgt
                if upd_tgt.get("ref"):
                    virtual_nodes[str(upd_tgt["ref"])] = upd_tgt
            elif mv_ids and (mv_pl == "outside_group" or mv_anc_sp is not None):
                anc_gid: str | None = None
                if mv_anc_sp is not None:
                    if mv_anc_sp.get("is_group"):
                        anc_gid = str(mv_anc_sp["id"])
                    else:
                        for gk, gv in virtual_nodes.items():
                            if gv.get("is_group") and gk == str(gv["id"]):
                                if str(mv_anc_sp["id"]) in [
                                    str(m) for m in list((gv.get("config") or {}).get("member_node_ids") or [])
                                ]:
                                    anc_gid = gk
                                    break
                detach_ids = set(mv_ids)
                for gk, gv in list(virtual_nodes.items()):
                    if gv.get("is_group") and gk == str(gv["id"]):
                        if mv_pl != "outside_group" and anc_gid is not None and gk == anc_gid:
                            continue
                        mids_g = [str(m) for m in list((gv.get("config") or {}).get("member_node_ids") or [])]
                        if any(m in detach_ids for m in mids_g):
                            upd_gv = _clone_vspec(gv)
                            upd_gv["config"]["member_node_ids"] = [m for m in mids_g if m not in detach_ids]
                            virtual_nodes[gk] = upd_gv
                            if upd_gv.get("ref"):
                                virtual_nodes[str(upd_gv["ref"])] = upd_gv
            continue

        if op_name == "connect":
            src_c = _sim_resolve_spec(str(raw_op.get("source") or ""))
            dst_c = _sim_resolve_spec(str(raw_op.get("target") or ""))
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
                            for e in sim_edges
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
                        sim_edges.append(
                            {
                                "id": f"virt_edg_{idx}",
                                "source_node_id": src_c["id"],
                                "target_node_id": dst_c["id"],
                                "edge_meta": {"slot": slot_c} if slot_c else {},
                            }
                        )
            continue

        if op_name == "disconnect":
            eid_d = str(raw_op.get("edge_id") or "").strip()
            if eid_d:
                sim_edges = [e for e in sim_edges if e["id"] != eid_d]
            else:
                src_d = _sim_resolve_spec(str(raw_op.get("source") or ""))
                dst_d = _sim_resolve_spec(str(raw_op.get("target") or ""))
                if src_d is not None and dst_d is not None:
                    sim_edges = [
                        e
                        for e in sim_edges
                        if not (e["source_node_id"] == src_d["id"] and e["target_node_id"] == dst_d["id"])
                    ]
            continue

        if op_name in ("image_studio_prompt", "multi_angle", "relight", "erase", "cutout"):
            _isp_mode = (
                str(raw_op.get("mode") or "multi_angle").strip().lower()
                if op_name == "image_studio_prompt"
                else op_name
            )
            _m_set_isp = getattr(getattr(deps, "models", None), "settings", None)
            if (
                _isp_mode == "cutout"
                and not deps.allow_sandbox
                and _m_set_isp is not None
                and not bool(getattr(_m_set_isp, "volcengine_ark_api_key", ""))
            ):
                continue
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
                _register_virtual_spec(v_isp, ref=ref_isp)
            continue

        if op_name not in MEDIA_STUDIO_OPS:
            continue

        if op_name == "video_clip":
            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
                staged_media[idx] = {"ok": False, "error": "未找到目标视频节点"}
                continue
            mode = str(raw_op.get("mode") or "trim").strip().lower()
            if mode not in ("trim", "split", "burn_subtitles", "extract_audio"):
                staged_media[idx] = {"ok": False, "error": f"不支持的 video_clip 模式: {mode}"}
                continue
            save_as_new = True if mode in ("split", "extract_audio") else bool(raw_op.get("save_as_new", False))
            if not save_as_new and tspec["orm_node"] is not None:
                w_err = await _check_node_writable(tspec["orm_node"], deps)
                if w_err:
                    staged_media[idx] = {"ok": False, "error": w_err, "refused": True}
                    continue
            if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(tspec["output"]):
                staged_media[idx] = {"ok": False, "error": "目标视频节点尚未生成真实视频文件"}
                continue
            auth_err = await _verify_stage_a_spec_authorized(tspec)
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue

            sub_text = str(raw_op.get("subtitle_srt") or "").strip()
            sub_nid: str | None = None
            sub_stage_b_ref: str | None = None
            sub_tok = str(raw_op.get("subtitle_target") or raw_op.get("subtitle_node_id") or "").strip()
            if sub_tok and not sub_text:
                sspec = _sim_resolve_spec(sub_tok)
                if sspec is None or sspec["is_group"]:
                    staged_media[idx] = {"ok": False, "error": f"未找到字幕节点 ({sub_tok})"}
                    continue
                sub_text = sspec["text"] or sspec["transcript"] or sspec["prompt"]
                sub_stage_b_ref = sspec.get("from_stage_b_ref")
                sub_nid = sspec["id"] if not str(sspec["id"]).startswith("virt_") else None
            if mode == "burn_subtitles" and not sub_text.strip() and not sub_stage_b_ref:
                staged_media[idx] = {"ok": False, "error": "burn_subtitles 需要提供字幕节点或 subtitle_srt"}
                continue

            vc_out_fmt_raw = str(raw_op.get("output_format") or "wav").strip().lower()
            vc_out_fmt: Literal["mp3", "wav"] = "mp3" if vc_out_fmt_raw == "mp3" else "wav"
            vc_vol_gain = max(-20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0)))
            vc_norm_loud = bool(raw_op.get("normalize_loudness", False))

            if mode == "extract_audio":
                vc_start_sec, vc_end_sec, vc_range_err = _parse_extract_audio_time_range(raw_op)
                if vc_range_err:
                    staged_media[idx] = {"ok": False, "error": vc_range_err}
                    continue
            else:
                vc_start_sec = max(0.0, _safe_float(raw_op.get("start_sec"), 0.0))
                vc_end_sec = _safe_float(raw_op.get("end_sec"), -1.0) if raw_op.get("end_sec") is not None else None

            job_tspec = _clone_vspec(tspec)
            ref_vc_a = str(raw_op.get("ref") or "").strip() or None
            refs_vc_a = _as_str_list(raw_op.get("refs"))
            inplace_ref_vc = f"__inplace_{idx}" if not save_as_new else None
            stage_a_jobs[idx] = {
                "op": "video_clip",
                "mode": mode,
                "save_as_new": save_as_new,
                "inplace_ref": inplace_ref_vc,
                "target_spec": job_tspec,
                "start_sec": vc_start_sec,
                "end_sec": vc_end_sec,
                "split_count": max(2, min(8, _safe_int(raw_op.get("split_count"), 3))),
                "segments": raw_op.get("segments") if isinstance(raw_op.get("segments"), list) else None,
                "sub_text": sub_text,
                "sub_stage_b_ref": sub_stage_b_ref,
                "sub_node_id": sub_nid,
                "volume_gain_db": vc_vol_gain,
                "normalize_loudness": vc_norm_loud,
                "output_format": vc_out_fmt,
                "ref": ref_vc_a,
                "refs": refs_vc_a,
            }
            if not save_as_new and inplace_ref_vc:
                upd_inp = _clone_vspec(tspec)
                upd_inp["from_stage_b_ref"] = inplace_ref_vc
                upd_inp["url"] = ""
                upd_inp["object_key"] = None
                upd_inp["last_frame_url"] = ""
                upd_inp["output"].pop("last_frame_url", None)
                virtual_nodes[upd_inp["id"]] = upd_inp
                if upd_inp.get("ref"):
                    virtual_nodes[str(upd_inp["ref"])] = upd_inp
                if ref_vc_a:
                    sim_aliases.bind_ref(ref_vc_a, str(upd_inp["id"]))
                    virtual_nodes[ref_vc_a] = upd_inp
            else:
                seg_primary_refs: list[str | None] = list(refs_vc_a) if refs_vc_a else ([ref_vc_a] if ref_vc_a else [])
                seg0_vspec: dict[str, Any] | None = None
                is_vc_extract_aud = mode == "extract_audio"
                virt_ntype = "audio" if is_vc_extract_aud else "video"
                virt_mime = ("audio/mpeg" if vc_out_fmt == "mp3" else "audio/wav") if is_vc_extract_aud else "video/mp4"
                virt_title = (
                    str(raw_op.get("title") or "").strip()[:200] or f"{tspec['title']} · 提取音轨"
                    if is_vc_extract_aud
                    else tspec["title"]
                )
                for seg_i, r_tok in enumerate(seg_primary_refs):
                    if r_tok:
                        v_seg = {
                            "id": f"virt_{idx}_{r_tok}",
                            "ref": r_tok,
                            "from_stage_b_ref": r_tok,
                            "source_op_idx": idx,
                            "source_sub_idx": seg_i,
                            "node_type": virt_ntype,
                            "status": "done",
                            "title": virt_title,
                            "is_group": False,
                            "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                            "position_y": _safe_float(tspec.get("position_y"), 180.0),
                            "url": "",
                            "object_key": None,
                            "mime_type": virt_mime,
                            "last_frame_url": "",
                            "text": "",
                            "transcript": "",
                            "prompt": "",
                            "output": {},
                            "config": ({"params": {"purpose": "voice"}} if is_vc_extract_aud else {}),
                            "orm_node": None,
                            "auth_orm_node": None,
                        }
                        _register_virtual_spec(v_seg, ref=r_tok)
                        if seg_i == 0:
                            seg0_vspec = v_seg
                if ref_vc_a and seg0_vspec is not None and ref_vc_a != seg0_vspec.get("ref"):
                    sim_aliases.bind_ref(ref_vc_a, str(seg0_vspec["id"]))
                    virtual_nodes[ref_vc_a] = seg0_vspec

        elif op_name == "extract_video_frame":
            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
                staged_media[idx] = {"ok": False, "error": "未找到目标视频节点"}
                continue
            if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(tspec["output"]):
                staged_media[idx] = {"ok": False, "error": "目标视频节点尚未生成真实视频文件"}
                continue
            ts_sec = (
                max(0.0, _safe_float(raw_op.get("timestamp_sec"), 0.0))
                if raw_op.get("timestamp_sec") is not None
                else None
            )
            raw_which_val = raw_op.get("which")
            has_explicit_which = raw_which_val is not None and bool(str(raw_which_val).strip())
            if not has_explicit_which and ts_sec is not None:
                which_raw = "timestamp"
            else:
                which_raw = str(raw_which_val or "last").strip().lower()
            which: Literal["first", "last", "timestamp"] = (
                "first" if which_raw == "first" else ("timestamp" if which_raw == "timestamp" else "last")
            )
            exact = bool(raw_op.get("exact", False))
            smart_sharp = False if exact else bool(raw_op.get("smart_sharp", True))
            auth_err = await _verify_stage_a_spec_authorized(
                tspec,
                check_last_frame=(which == "last" and ts_sec is None and (exact or not smart_sharp)),
            )
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue
            ref = str(raw_op.get("ref") or "").strip() or None
            stage_a_jobs[idx] = {
                "op": "extract_video_frame",
                "target_spec": _clone_vspec(tspec),
                "which": which,
                "timestamp_sec": ts_sec,
                "exact": exact,
                "smart_sharp": smart_sharp,
                "ref": ref,
            }
            if ref:
                v_frm = {
                    "id": f"virt_{idx}_{ref}",
                    "ref": ref,
                    "from_stage_b_ref": ref,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": "image",
                    "status": "done",
                    "title": str(raw_op.get("title") or f"{tspec['title']} · 帧"),
                    "is_group": False,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                    "position_y": _safe_float(tspec.get("position_y"), 180.0),
                    "url": "",
                    "object_key": None,
                    "mime_type": "image/png",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": {},
                    "config": {},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_frm, ref=ref)

        elif op_name == "extend_video":
            ev_mode = str(raw_op.get("mode") or "last_frame").strip().lower()
            if ev_mode not in ("native", "last_frame"):
                staged_media[idx] = {
                    "ok": False,
                    "error": f"不支持的 extend_video 模式: {ev_mode}（可选 native | last_frame）",
                }
                continue
            ev_direction = _normalize_extend_direction(raw_op.get("direction"))

            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
                staged_media[idx] = {"ok": False, "error": "未找到目标视频节点"}
                continue
            if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(tspec["output"]):
                staged_media[idx] = {
                    "ok": False,
                    "error": "目标视频节点尚未生成真实视频文件（若仍在生成中请先调用 await_generations()）",
                }
                continue
            ev_degraded_from_native = False
            if ev_mode == "native":
                _m_set_eva = getattr(getattr(deps, "models", None), "settings", None)
                _ark_ok_eva = (
                    True
                    if (deps.allow_sandbox or _m_set_eva is None)
                    else bool(getattr(_m_set_eva, "volcengine_ark_api_key", ""))
                )
                _ds_key_ok_eva = (
                    True
                    if (deps.allow_sandbox or _m_set_eva is None)
                    else bool(getattr(_m_set_eva, "dashscope_api_key", ""))
                )
                _raw_ev_ma = raw_op.get("model") or ((tspec.get("config") or {}).get("model"))
                _norm_ev_ma, _ = normalize_node_model_spec("video", _raw_ev_ma)
                _is_wan30_ev = bool(_norm_ev_ma and "wan3.0-video" in _norm_ev_ma.lower())
                if not _ark_ok_eva and not (_ds_key_ok_eva and (_is_wan30_ev or not _raw_ev_ma)):
                    ev_mode = "last_frame"
                    ev_degraded_from_native = True
            auth_err = await _verify_stage_a_spec_authorized(tspec, check_last_frame=(ev_mode == "last_frame"))
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue
            ref_ev = str(raw_op.get("ref") or "").strip() or None
            frame_ref_ev = str(raw_op.get("frame_ref") or "").strip() or None
            if ev_mode == "native":
                # Skip Stage B FFmpeg last-frame extraction; Stage C wires `video_ref` directly!
                staged_media[idx] = {
                    "ok": True,
                    "mode": "native",
                    "direction": ev_direction,
                }
                if ref_ev:
                    dir_x_delta = -420.0 if ev_direction == "backward" else 420.0
                    dir_lbl = "向前延长" if ev_direction == "backward" else "向后延长"
                    v_ev_vid = {
                        "id": f"virt_{idx}_{ref_ev}",
                        "ref": ref_ev,
                        "from_stage_b_ref": None,
                        "source_op_idx": idx,
                        "source_sub_idx": 0,
                        "node_type": "video",
                        "status": "idle",
                        "title": str(raw_op.get("title") or f"{tspec['title']} · {dir_lbl}"),
                        "is_group": False,
                        "position_x": _safe_float(tspec.get("position_x"), 180.0) + dir_x_delta,
                        "position_y": _safe_float(tspec.get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": "video/mp4",
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": str(raw_op.get("prompt") or ""),
                        "output": {},
                        "config": {
                            "params": {
                                "video_mode": "extend",
                                "omni_reference_task_type": "extend",
                                "output_format": "mp4",
                                "ratio": "adaptive",
                            }
                        },
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_ev_vid, ref=ref_ev)
                continue

            stage_a_jobs[idx] = {
                "op": "extend_video",
                "mode": "last_frame",
                "degraded_from_native": ev_degraded_from_native,
                "target_spec": _clone_vspec(tspec),
                "ref": ref_ev,
                "frame_ref": frame_ref_ev,
            }
            if frame_ref_ev:
                v_ev_frm = {
                    "id": f"virt_{idx}_{frame_ref_ev}",
                    "ref": frame_ref_ev,
                    "from_stage_b_ref": frame_ref_ev,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": "image",
                    "status": "done",
                    "title": str(raw_op.get("frame_title") or f"{tspec['title']} · 尾帧"),
                    "is_group": False,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                    "position_y": _safe_float(tspec.get("position_y"), 180.0),
                    "url": "",
                    "object_key": None,
                    "mime_type": "image/png",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": {},
                    "config": {},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_ev_frm, ref=frame_ref_ev)
            if ref_ev:
                v_ev_vid = {
                    "id": f"virt_{idx}_{ref_ev}",
                    "ref": ref_ev,
                    "from_stage_b_ref": None,
                    "source_op_idx": idx,
                    "source_sub_idx": 1,
                    "node_type": "video",
                    "status": "idle",
                    "title": str(raw_op.get("title") or f"{tspec['title']} · 续拍"),
                    "is_group": False,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0) + 420.0,
                    "position_y": _safe_float(tspec.get("position_y"), 180.0),
                    "url": "",
                    "object_key": None,
                    "mime_type": "video/mp4",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": str(raw_op.get("prompt") or ""),
                    "output": {},
                    "config": {"params": {"video_mode": "first_last"}},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_ev_vid, ref=ref_ev)

        elif op_name == "audio_clip":
            mode = str(raw_op.get("mode") or "process").strip().lower()
            if mode not in ("process", "extract_subtitles", "concat", "extract_audio"):
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"不支持的 audio_clip 模式: {mode}（可选 process / concat / extract_audio / extract_subtitles）"
                    ),
                }
                continue
            ac_common_keys = {
                "op",
                "type",
                "mode",
                "target",
                "ref",
                "title",
                "placement",
                "output_format",
                "save_as_new",
            }
            if mode == "process":
                ac_allowed_keys = ac_common_keys | {
                    "start_sec",
                    "end_sec",
                    "fade_in_sec",
                    "fade_out_sec",
                    "volume_gain_db",
                    "normalize_loudness",
                    "pitch_semitones",
                    "pitch",
                    "pitch_shift",
                    "speed",
                    "tempo",
                    "speed_ratio",
                }
            elif mode == "concat":
                ac_allowed_keys = ac_common_keys | {
                    "targets",
                    "gap_sec",
                    "volume_gain_db",
                    "normalize_loudness",
                }
            elif mode == "extract_audio":
                ac_allowed_keys = ac_common_keys | {
                    "start_sec",
                    "end_sec",
                    "volume_gain_db",
                    "normalize_loudness",
                }
            else:
                ac_allowed_keys = ac_common_keys | {"dialogue_hint"}
            ac_unknown_keys = sorted(str(k) for k, v in raw_op.items() if k not in ac_allowed_keys and v is not None)
            if ac_unknown_keys:
                if mode == "process":
                    ac_hint = (
                        "start_sec / end_sec / pitch_semitones(-12~+12) / speed(0.5~2.0) / "
                        "volume_gain_db(-20~+20) / normalize_loudness / fade_in_sec / fade_out_sec / "
                        "output_format / save_as_new / title / placement / ref"
                    )
                elif mode == "concat":
                    ac_hint = (
                        "targets / target / gap_sec(0~3) / volume_gain_db(-20~+20) / "
                        "normalize_loudness / output_format / title / placement / ref"
                    )
                elif mode == "extract_audio":
                    ac_hint = (
                        "target(视频节点) / start_sec / end_sec / volume_gain_db(-20~+20) / "
                        "normalize_loudness / output_format(wav|mp3) / save_as_new / title / placement / ref"
                    )
                else:
                    ac_hint = "target / dialogue_hint / title / placement / ref"
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"audio_clip(mode='{mode}') 不支持参数: {', '.join(ac_unknown_keys)}。"
                        f"当前支持的参数为：{ac_hint}。"
                        "如需变调或变速，请使用 pitch_semitones(-12~+12) / speed(0.5~2.0)；"
                        "如需大幅改变声线质感或情绪，请在配音节点重新生成。"
                    ),
                }
                continue
            out_fmt_raw = str(raw_op.get("output_format") or "wav").strip().lower()
            out_fmt: Literal["mp3", "wav"] = "mp3" if out_fmt_raw == "mp3" else "wav"
            ref = str(raw_op.get("ref") or "").strip() or None

            if mode == "extract_audio":
                tspec_ea = _sim_resolve_spec(str(raw_op.get("target") or ""))
                if tspec_ea is None or tspec_ea["is_group"] or tspec_ea["node_type"] != "video":
                    staged_media[idx] = {
                        "ok": False,
                        "error": "audio_clip(mode='extract_audio') 需要指定一个视频节点作为 target",
                    }
                    continue
                if (not tspec_ea["url"] and not tspec_ea.get("from_stage_b_ref")) or is_svg_video_output(
                    tspec_ea["output"]
                ):
                    staged_media[idx] = {
                        "ok": False,
                        "error": "目标视频节点尚未生成真实视频文件，无法提取音轨",
                    }
                    continue
                auth_ea_err = await _verify_stage_a_spec_authorized(tspec_ea)
                if auth_ea_err:
                    staged_media[idx] = {"ok": False, "error": auth_ea_err, "refused": True}
                    continue
                ea_start_sec, ea_end_sec, ea_range_err = _parse_extract_audio_time_range(raw_op)
                if ea_range_err:
                    staged_media[idx] = {"ok": False, "error": ea_range_err}
                    continue
                ea_mime = "audio/mpeg" if out_fmt == "mp3" else "audio/wav"
                stage_a_jobs[idx] = {
                    "op": "audio_clip",
                    "mode": "extract_audio",
                    "save_as_new": True,
                    "inplace_ref": None,
                    "target_spec": _clone_vspec(tspec_ea),
                    "start_sec": ea_start_sec,
                    "end_sec": ea_end_sec,
                    "volume_gain_db": max(-20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0))),
                    "normalize_loudness": bool(raw_op.get("normalize_loudness", False)),
                    "output_format": out_fmt,
                    "ref": ref,
                }
                if ref:
                    v_aud_ea = {
                        "id": f"virt_{idx}_{ref}",
                        "ref": ref,
                        "from_stage_b_ref": ref,
                        "source_op_idx": idx,
                        "source_sub_idx": 0,
                        "node_type": "audio",
                        "status": "done",
                        "title": str(raw_op.get("title") or "").strip()[:200] or f"{tspec_ea['title']} · 提取音轨",
                        "is_group": False,
                        "position_x": _safe_float(tspec_ea.get("position_x"), 180.0) + 360.0,
                        "position_y": _safe_float(tspec_ea.get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": ea_mime,
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": "",
                        "output": {},
                        "config": {"params": {"purpose": "voice"}},
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_aud_ea, ref=ref)
                continue

            if mode == "concat":
                raw_concat_toks: list[str] = []
                for raw_t in _as_str_list(raw_op.get("targets")):
                    if raw_t:
                        raw_concat_toks.append(raw_t)
                single_tgt = str(raw_op.get("target") or "").strip()
                if single_tgt and single_tgt not in raw_concat_toks:
                    raw_concat_toks.insert(0, single_tgt)
                if len(raw_concat_toks) < 2:
                    staged_media[idx] = {
                        "ok": False,
                        "error": "audio_clip(mode='concat') 至少需要传入 2 个音频节点（targets:[...]）",
                    }
                    continue
                if len(raw_concat_toks) > 10:
                    staged_media[idx] = {
                        "ok": False,
                        "error": "audio_clip(mode='concat') 单次最多拼接 10 段音频",
                    }
                    continue
                concat_specs: list[dict[str, Any]] = []
                concat_err: str | None = None
                concat_refused = False
                for tok_c in raw_concat_toks:
                    cspec = _sim_resolve_spec(tok_c)
                    if cspec is None or cspec["is_group"] or cspec["node_type"] != "audio":
                        concat_err = f"未找到待拼接的音频节点: {tok_c}"
                        break
                    if not cspec["url"] and not cspec.get("from_stage_b_ref"):
                        concat_err = f"待拼接音频节点「{cspec['title']}」尚未生成音频文件"
                        break
                    auth_c_err = await _verify_stage_a_spec_authorized(cspec)
                    if auth_c_err:
                        concat_err = auth_c_err
                        concat_refused = True
                        break
                    concat_specs.append(_clone_vspec(cspec))
                if concat_err:
                    staged_media[idx] = {
                        "ok": False,
                        "error": concat_err,
                        **({"refused": True} if concat_refused else {}),
                    }
                    continue
                inherited_cat_purpose = next(
                    (p for cs in concat_specs if (p := _extract_audio_purpose_from_spec(cs))),
                    "",
                )
                stage_a_jobs[idx] = {
                    "op": "audio_clip",
                    "mode": "concat",
                    "save_as_new": True,
                    "inplace_ref": None,
                    "target_spec": concat_specs[0],
                    "target_specs": concat_specs,
                    "target_tokens": raw_concat_toks,
                    "gap_sec": max(0.0, min(3.0, _safe_float(raw_op.get("gap_sec"), 0.3))),
                    "volume_gain_db": max(-20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0))),
                    "normalize_loudness": bool(raw_op.get("normalize_loudness", False)),
                    "output_format": out_fmt,
                    "inherited_purpose": inherited_cat_purpose,
                    "ref": ref,
                }
                if ref:
                    v_aud_cat = {
                        "id": f"virt_{idx}_{ref}",
                        "ref": ref,
                        "from_stage_b_ref": ref,
                        "source_op_idx": idx,
                        "source_sub_idx": 0,
                        "node_type": "audio",
                        "status": "done",
                        "title": str(raw_op.get("title") or "").strip()[:200]
                        or f"{concat_specs[0]['title']} 等{len(concat_specs)}段合并参考音",
                        "is_group": False,
                        "position_x": max(_safe_float(cs.get("position_x"), 180.0) for cs in concat_specs) + 360.0,
                        "position_y": _safe_float(concat_specs[0].get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": f"audio/{out_fmt}",
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": "",
                        "output": ({"purpose": inherited_cat_purpose} if inherited_cat_purpose else {}),
                        "config": ({"params": {"purpose": inherited_cat_purpose}} if inherited_cat_purpose else {}),
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_aud_cat, ref=ref)
                continue

            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "audio":
                staged_media[idx] = {"ok": False, "error": "未找到目标音频节点"}
                continue
            if not tspec["url"] and not tspec.get("from_stage_b_ref"):
                staged_media[idx] = {"ok": False, "error": "目标音频节点尚未生成音频文件"}
                continue
            save_as_new = True if mode == "extract_subtitles" else bool(raw_op.get("save_as_new", False))
            if mode == "process" and not save_as_new and tspec["orm_node"] is not None:
                w_err = await _check_node_writable(tspec["orm_node"], deps)
                if w_err:
                    staged_media[idx] = {"ok": False, "error": w_err, "refused": True}
                    continue
            auth_err = await _verify_stage_a_spec_authorized(tspec)
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue

            eff_uid_asr = str(deps.requester_user_id or canvas.user_id or "").strip()
            user_models_asr: Any = None
            if mode == "extract_subtitles" and eff_uid_asr:
                if not has_loaded_asr_models:
                    has_loaded_asr_models = True
                    try:
                        cand_reg = await resolve_user_registry(db, eff_uid_asr)
                        if cand_reg.settings.volcengine_ark_api_key:
                            cached_asr_models = cand_reg
                    except Exception:
                        cached_asr_models = None
                user_models_asr = cached_asr_models

            ac_start_sec = max(0.0, _safe_float(raw_op.get("start_sec"), 0.0))
            ac_end_sec = _safe_float(raw_op.get("end_sec"), -1.0) if raw_op.get("end_sec") is not None else None
            ac_fade_in = max(0.0, min(15.0, _safe_float(raw_op.get("fade_in_sec"), 0.0)))
            ac_fade_out = max(0.0, min(15.0, _safe_float(raw_op.get("fade_out_sec"), 0.0)))
            ac_vol_gain = max(-20.0, min(20.0, _safe_float(raw_op.get("volume_gain_db"), 0.0)))
            ac_norm_loud = bool(raw_op.get("normalize_loudness", False))
            ac_pitch_semi = 0.0
            ac_speed = 1.0
            ac_applied_ops: list[str] = []

            if mode == "process":
                raw_pitch: Any = None
                for p_key in ("pitch_semitones", "pitch", "pitch_shift"):
                    if raw_op.get(p_key) is not None:
                        raw_pitch = raw_op.get(p_key)
                        break
                if raw_pitch is not None:
                    try:
                        ac_pitch_semi = float(raw_pitch)
                        if not math.isfinite(ac_pitch_semi):
                            raise ValueError("non-finite")
                    except (TypeError, ValueError):
                        staged_media[idx] = {
                            "ok": False,
                            "error": f"pitch_semitones 必须为有效数字（范围 -12 ~ +12 半音），收到: {raw_pitch!r}",
                        }
                        continue
                    if ac_pitch_semi < -12.0 or ac_pitch_semi > 12.0:
                        staged_media[idx] = {
                            "ok": False,
                            "error": (
                                f"pitch_semitones={ac_pitch_semi:g} 超出有效范围（-12 ~ +12 半音）；"
                                "超过 ±12 半音会严重失真，请控制在 -12 ~ +12 之间（人声压低推荐 -2 ~ -6 半音）。"
                            ),
                        }
                        continue

                raw_speed: Any = None
                for s_key in ("speed", "tempo", "speed_ratio"):
                    if raw_op.get(s_key) is not None:
                        raw_speed = raw_op.get(s_key)
                        break
                if raw_speed is not None:
                    try:
                        ac_speed = float(raw_speed)
                        if not math.isfinite(ac_speed):
                            raise ValueError("non-finite")
                    except (TypeError, ValueError):
                        staged_media[idx] = {
                            "ok": False,
                            "error": f"speed 必须为有效数字（范围 0.5 ~ 2.0），收到: {raw_speed!r}",
                        }
                        continue
                    if ac_speed < 0.5 or ac_speed > 2.0:
                        staged_media[idx] = {
                            "ok": False,
                            "error": f"speed={ac_speed:g} 超出有效范围（0.5 ~ 2.0，1.0 为原速）。",
                        }
                        continue

                if ac_start_sec > 0.0 or (ac_end_sec is not None and ac_end_sec > 0.0):
                    if ac_end_sec is not None and ac_end_sec > 0.0:
                        ac_applied_ops.append(f"裁剪 {ac_start_sec:g}s~{ac_end_sec:g}s")
                    else:
                        ac_applied_ops.append(f"从 {ac_start_sec:g}s 起裁剪")
                if abs(ac_pitch_semi) >= 0.05:
                    ac_applied_ops.append(
                        f"降调 {ac_pitch_semi:+.1f} 半音" if ac_pitch_semi < 0 else f"升调 +{ac_pitch_semi:.1f} 半音"
                    )
                if abs(ac_speed - 1.0) >= 0.01:
                    ac_applied_ops.append(f"变速 {ac_speed:.2f}x")
                if abs(ac_vol_gain) >= 0.05:
                    ac_applied_ops.append(f"音量 {ac_vol_gain:+.1f}dB")
                if ac_norm_loud:
                    ac_applied_ops.append("响度均衡")
                if ac_fade_in > 0.02:
                    ac_applied_ops.append(f"淡入 {ac_fade_in:g}s")
                if ac_fade_out > 0.02:
                    ac_applied_ops.append(f"淡出 {ac_fade_out:g}s")
                if raw_op.get("output_format") is not None and not ac_applied_ops:
                    ac_applied_ops.append(f"转码 {out_fmt.upper()}")
                if not ac_applied_ops:
                    staged_media[idx] = {
                        "ok": False,
                        "error": (
                            "audio_clip(mode='process') 未指定任何有效音频处理参数（至少提供一项："
                            "start_sec/end_sec、pitch_semitones(-12~+12)、speed(0.5~2.0)、"
                            "volume_gain_db(-20~+20)、normalize_loudness、fade_in_sec/fade_out_sec 或 output_format）。"
                        ),
                    }
                    continue

            inplace_ref_ac = f"__inplace_{idx}" if (mode == "process" and not save_as_new) else None
            job_tspec_ac = _clone_vspec(tspec)
            stage_a_jobs[idx] = {
                "op": "audio_clip",
                "mode": mode,
                "save_as_new": save_as_new,
                "inplace_ref": inplace_ref_ac,
                "target_spec": job_tspec_ac,
                "start_sec": ac_start_sec,
                "end_sec": ac_end_sec,
                "fade_in_sec": ac_fade_in,
                "fade_out_sec": ac_fade_out,
                "volume_gain_db": ac_vol_gain,
                "normalize_loudness": ac_norm_loud,
                "pitch_semitones": ac_pitch_semi,
                "speed": ac_speed,
                "applied_ops": ac_applied_ops,
                "output_format": out_fmt,
                "dialogue_hint": str(raw_op.get("dialogue_hint") or "").strip(),
                "eff_uid": eff_uid_asr,
                "user_models": user_models_asr,
                "ref": ref,
            }
            if mode == "process" and not save_as_new and inplace_ref_ac:
                upd_ac = _clone_vspec(tspec)
                upd_ac["from_stage_b_ref"] = inplace_ref_ac
                upd_ac["url"] = ""
                upd_ac["object_key"] = None
                virtual_nodes[upd_ac["id"]] = upd_ac
                if upd_ac.get("ref"):
                    virtual_nodes[str(upd_ac["ref"])] = upd_ac
                if ref:
                    sim_aliases.bind_ref(ref, str(upd_ac["id"]))
                    virtual_nodes[ref] = upd_ac
            elif ref:
                inherited_proc_purpose = _extract_audio_purpose_from_spec(tspec) if mode == "process" else ""
                v_aud = {
                    "id": f"virt_{idx}_{ref}",
                    "ref": ref,
                    "from_stage_b_ref": ref,
                    "source_op_idx": idx,
                    "source_sub_idx": 0,
                    "node_type": "text" if mode == "extract_subtitles" else "audio",
                    "status": "done",
                    "title": tspec["title"],
                    "is_group": False,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0),
                    "position_y": _safe_float(tspec.get("position_y"), 180.0) + 64.0,
                    "url": "",
                    "object_key": None,
                    "mime_type": "text/srt" if mode == "extract_subtitles" else f"audio/{out_fmt}",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": ({"purpose": inherited_proc_purpose} if inherited_proc_purpose else {}),
                    "config": ({"params": {"purpose": inherited_proc_purpose}} if inherited_proc_purpose else {}),
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_aud, ref=ref)

        elif op_name == "image_process":
            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "image":
                staged_media[idx] = {"ok": False, "error": "未找到目标图片节点"}
                continue
            mode_raw = str(raw_op.get("mode") or "split_grid").strip().lower()
            if mode_raw not in VALID_IMAGE_PROCESS_MODES:
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"不支持的 image_process 模式: {mode_raw}；"
                        "有效模式为: split_grid（宫格切图）、crop（裁剪）、resize（缩放）、"
                        "relight（2D/AI重打光）、multi_angle（多角度重拍）、erase（智能擦除）、"
                        "cutout（透明抠图）、outpaint（智能扩图）。"
                        "如需风格迁移或大幅改图，请使用 create_node + connect(slot='reference') + generate。"
                    ),
                }
                continue
            is_prompt_studio_mode = mode_raw in ("multi_angle", "erase", "cutout", "outpaint") or (
                mode_raw == "relight" and bool(raw_op.get("ai_relight", not bool(raw_op.get("deterministic", False))))
            )
            if is_prompt_studio_mode:
                _m_set_ip = getattr(getattr(deps, "models", None), "settings", None)
                if (
                    mode_raw == "cutout"
                    and not deps.allow_sandbox
                    and _m_set_ip is not None
                    and not bool(getattr(_m_set_ip, "volcengine_ark_api_key", ""))
                ):
                    staged_media[idx] = {
                        "ok": False,
                        "error": (
                            "透明抠图（cutout）依赖火山方舟 Seedream 5.5 专属透明通道能力，"
                            "当前未配置火山方舟 API Key；请提示用户在「个人设置 → 模型服务配置」中补充火山方舟 Key"
                        ),
                    }
                    continue
                ref_ps = str(raw_op.get("ref") or "").strip() or None
                staged_media[idx] = {
                    "ok": True,
                    "mode": mode_raw,
                    "is_prompt_studio": True,
                    "uploaded_keys": [],
                }
                if ref_ps:
                    v_ps = {
                        "id": f"virt_{idx}_{ref_ps}",
                        "ref": ref_ps,
                        "from_stage_b_ref": None,
                        "source_op_idx": idx,
                        "source_sub_idx": 0,
                        "node_type": "image",
                        "status": "idle",
                        "title": str(raw_op.get("title") or f"{tspec['title']} · {mode_raw}"),
                        "is_group": False,
                        "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                        "position_y": _safe_float(tspec.get("position_y"), 180.0),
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
                    _register_virtual_spec(v_ps, ref=ref_ps)
                continue
            if not tspec["url"] and not tspec.get("from_stage_b_ref"):
                staged_media[idx] = {"ok": False, "error": "目标图片节点尚未生成图片文件"}
                continue
            save_as_new = True if mode_raw in ("split_grid", "relight") else bool(raw_op.get("save_as_new", False))
            if not save_as_new and tspec["orm_node"] is not None:
                w_err = await _check_node_writable(tspec["orm_node"], deps)
                if w_err:
                    staged_media[idx] = {"ok": False, "error": w_err, "refused": True}
                    continue
            auth_err = await _verify_stage_a_spec_authorized(tspec)
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue
            grid_str = str(raw_op.get("grid") or "2x2").strip()
            rows_sg, cols_sg = 1, 1
            if mode_raw == "split_grid":
                try:
                    rows_sg, cols_sg = parse_grid_spec(grid_str)
                except ValueError as exc:
                    staged_media[idx] = {"ok": False, "error": str(exc)}
                    continue
            ref = str(raw_op.get("ref") or "").strip() or None
            refs = _as_str_list(raw_op.get("refs"))
            group_ref = str(raw_op.get("group_ref") or "").strip() or None
            tile_refs_sg, eff_group_ref_sg = (
                _resolve_split_grid_refs(ref, refs, group_ref) if mode_raw == "split_grid" else ([], None)
            )
            inplace_ref_ip = f"__inplace_{idx}" if not save_as_new else None
            job_tspec_ip = _clone_vspec(tspec)
            relight_opts_a = (
                {
                    "light_x": raw_op.get("light_x", raw_op.get("lightX", 0.3)),
                    "light_y": raw_op.get("light_y", raw_op.get("lightY", 0.25)),
                    "brightness": raw_op.get("brightness", 1.08),
                    "warmth": raw_op.get("warmth", 25.0),
                    "rim_light": raw_op.get("rim_light", raw_op.get("rimLight", 35.0)),
                }
                if mode_raw == "relight"
                else None
            )
            stage_a_jobs[idx] = {
                "op": "image_process",
                "mode": mode_raw,
                "grid": grid_str,
                "crop_pct": dict(raw_op["crop_pct"]) if isinstance(raw_op.get("crop_pct"), dict) else None,
                "target_size": dict(raw_op["target_size"]) if isinstance(raw_op.get("target_size"), dict) else None,
                "relight_opts": relight_opts_a,
                "save_as_new": save_as_new,
                "inplace_ref": inplace_ref_ip,
                "target_spec": job_tspec_ip,
                "ref": ref,
                "refs": refs,
                "group_ref": group_ref,
                "tile_refs": tile_refs_sg,
                "eff_group_ref": eff_group_ref_sg,
            }
            if mode_raw == "split_grid":
                total_sg_tiles = rows_sg * cols_sg
                virt_tile_ids: list[str] = []
                for t_i in range(total_sg_tiles):
                    t_ref_tok = tile_refs_sg[t_i] if t_i < len(tile_refs_sg) else None
                    stage_b_key = t_ref_tok or f"__sgtile_{idx}_{t_i}"
                    v_tid = f"virt_{idx}_tile_{t_i}"
                    virt_tile_ids.append(v_tid)
                    r_i, c_i = divmod(t_i, cols_sg)
                    v_tile = {
                        "id": v_tid,
                        "ref": t_ref_tok,
                        "from_stage_b_ref": stage_b_key,
                        "node_type": "image",
                        "title": f"{tspec['title']} · 分镜 #{t_i + 1}",
                        "is_group": False,
                        "position_x": _safe_float(tspec.get("position_x"), 180.0) + 360.0 + c_i * 340.0,
                        "position_y": _safe_float(tspec.get("position_y"), 180.0) + r_i * 280.0,
                        "url": "",
                        "object_key": None,
                        "mime_type": "image/png",
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": "",
                        "output": {},
                        "config": {},
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_tile, ref=t_ref_tok)
                v_sg_grp = {
                    "id": f"virt_grp_sg_{idx}",
                    "ref": eff_group_ref_sg,
                    "from_stage_b_ref": None,
                    "node_type": "text",
                    "title": str(raw_op.get("group_title") or f"{tspec['title']} · {grid_str} 切分镜组"),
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
                    "config": {"is_group": True, "member_node_ids": virt_tile_ids},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_sg_grp, ref=eff_group_ref_sg)
            elif not save_as_new and inplace_ref_ip:
                upd_ip = _clone_vspec(tspec)
                upd_ip["from_stage_b_ref"] = inplace_ref_ip
                upd_ip["url"] = ""
                upd_ip["object_key"] = None
                virtual_nodes[upd_ip["id"]] = upd_ip
                if upd_ip.get("ref"):
                    virtual_nodes[str(upd_ip["ref"])] = upd_ip
                eff_ip_ref = ref or (refs[0] if refs else None)
                if eff_ip_ref:
                    sim_aliases.bind_ref(eff_ip_ref, str(upd_ip["id"]))
                    virtual_nodes[eff_ip_ref] = upd_ip
            else:
                eff_ip_ref = ref or (refs[0] if refs else None)
                if eff_ip_ref:
                    v_img = {
                        "id": f"virt_{idx}_{eff_ip_ref}",
                        "ref": eff_ip_ref,
                        "from_stage_b_ref": eff_ip_ref,
                        "node_type": "image",
                        "title": tspec["title"],
                        "is_group": False,
                        "position_x": _safe_float(tspec.get("position_x"), 180.0) + 64.0,
                        "position_y": _safe_float(tspec.get("position_y"), 180.0),
                        "url": "",
                        "object_key": None,
                        "mime_type": "image/png",
                        "last_frame_url": "",
                        "text": "",
                        "transcript": "",
                        "prompt": "",
                        "output": {},
                        "config": {},
                        "orm_node": None,
                        "auth_orm_node": None,
                    }
                    _register_virtual_spec(v_img, ref=eff_ip_ref)

        elif op_name == "export_rough_cut":
            raw_vid_tokens = _as_str_list(
                raw_op.get("video_targets") if "video_targets" in raw_op else raw_op.get("targets")
            )
            if not raw_vid_tokens and raw_op.get("group"):
                raw_vid_tokens = _as_str_list(raw_op.get("group"))

            clip_specs: list[dict[str, Any]] = []
            seen_vids: set[str] = set()
            explicit_in_flight_vids: list[str] = []
            group_in_flight_vids: list[str] = []
            unresolved_rc_tokens: list[str] = []
            dropped_unready_targets: list[str] = []
            for vtok in raw_vid_tokens:
                vspec = _sim_resolve_spec(vtok)
                if vspec is None:
                    unresolved_rc_tokens.append(str(vtok))
                    continue
                if vspec["is_group"]:
                    grp_ready_vids: list[dict[str, Any]] = []
                    grp_inflight_vids: list[str] = []
                    grp_ready_imgs: list[dict[str, Any]] = []
                    grp_inflight_imgs: list[str] = []
                    for mid in list((vspec.get("config") or {}).get("member_node_ids") or []):
                        msp = _sim_resolve_spec(str(mid))
                        if msp is None or msp["is_group"] or msp["node_type"] not in ("video", "image"):
                            continue
                        m_ready = bool(
                            (msp["url"] or msp.get("from_stage_b_ref"))
                            and not _is_svg_output(dict(msp.get("output") or {}))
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
                                m_al = sim_aliases.alias_of(str(msp["id"]))
                                grp_inflight_vids.append(f"{m_al}「{msp.get('title', '')}」({msp.get('status')})")
                        else:
                            if m_ready:
                                grp_ready_imgs.append(msp)
                            elif m_inflight:
                                m_al = sim_aliases.alias_of(str(msp["id"]))
                                grp_inflight_imgs.append(f"{m_al}「{msp.get('title', '')}」({msp.get('status')})")
                    # In storyboard groups with ANY video members (ready or in-flight), exclude
                    # keyframe images so static keyframes never interleave before animated clips!
                    if grp_ready_vids or grp_inflight_vids:
                        grp_vspecs = _sort_storyboard_video_specs(grp_ready_vids, sim_edges)
                        group_in_flight_vids.extend(grp_inflight_vids)
                    else:
                        grp_vspecs = _sort_storyboard_video_specs(grp_ready_imgs, sim_edges)
                        group_in_flight_vids.extend(grp_inflight_imgs)
                    for gm in grp_vspecs:
                        gid_m = str(gm["id"])
                        if gid_m not in seen_vids:
                            seen_vids.add(gid_m)
                            clip_specs.append(_clone_vspec(gm))
                elif vspec["node_type"] in ("video", "image"):
                    if str(vspec["id"]) in seen_vids:
                        continue
                    if (vspec["url"] or vspec.get("from_stage_b_ref")) and not _is_svg_output(vspec["output"]):
                        seen_vids.add(str(vspec["id"]))
                        clip_specs.append(_clone_vspec(vspec))
                    elif str(vspec.get("status") or "").lower() in (
                        "pending",
                        "queued",
                        "generating",
                        "needs_review",
                    ):
                        v_al = sim_aliases.alias_of(str(vspec["id"]))
                        explicit_in_flight_vids.append(f"{v_al}「{vspec.get('title', '')}」({vspec.get('status')})")
                    else:
                        v_al = sim_aliases.alias_of(str(vspec["id"]))
                        dropped_unready_targets.append(
                            f"{v_al}「{vspec.get('title', '')}」({vspec.get('status') or '无文件'})"
                        )
                else:
                    v_al = sim_aliases.alias_of(str(vspec["id"]))
                    unresolved_rc_tokens.append(f"{v_al}「{vspec.get('title', '')}」(类型:{vspec.get('node_type')})")

            if explicit_in_flight_vids:
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"目标视频/图片仍在生成中（{'、'.join(explicit_in_flight_vids[:6])}），"
                        "请先调用 await_generations() 等待生成完成后再执行 export_rough_cut"
                    ),
                }
                continue

            in_flight_vids = [*explicit_in_flight_vids, *group_in_flight_vids]
            if not clip_specs:
                if in_flight_vids:
                    err_rc = (
                        f"目标视频/图片仍在生成中（{'、'.join(in_flight_vids[:6])}），"
                        "请先调用 await_generations() 等待生成完成后再执行 export_rough_cut"
                    )
                else:
                    err_rc = "未找到可合成的已生成视频或图片分镜节点"
                staged_media[idx] = {
                    "ok": False,
                    "error": err_rc,
                }
                continue

            rc_warnings: list[str] = []
            if unresolved_rc_tokens:
                rc_warnings.append(
                    f"已忽略无法解析或非视频/图片目标（{len(unresolved_rc_tokens)} 项）："
                    f"{'、'.join(unresolved_rc_tokens[:6])}"
                )
            if dropped_unready_targets:
                rc_warnings.append(
                    f"已忽略无可用媒体的目标（{len(dropped_unready_targets)} 项）："
                    f"{'、'.join(dropped_unready_targets[:6])}"
                )
            if group_in_flight_vids:
                rc_warnings.append(
                    f"已跳过仍在生成中的分组镜头（{len(group_in_flight_vids)} 项）："
                    f"{'、'.join(group_in_flight_vids[:6])}"
                )
            if len(clip_specs) > 24:
                rc_warnings.append(
                    f"共解析到 {len(clip_specs)} 个镜头，已按单次粗剪上限截断为前 24 项"
                    f"（已忽略后 {len(clip_specs) - 24} 项）"
                )

            clip_auth_err: str | None = None
            for cspec_chk in clip_specs[:24]:
                clip_auth_err = await _verify_stage_a_spec_authorized(cspec_chk)
                if clip_auth_err:
                    break
            if clip_auth_err:
                staged_media[idx] = {"ok": False, "error": clip_auth_err, "refused": True}
                continue

            aud_tok = str(raw_op.get("audio_target") or "").strip()
            aud_spec: dict[str, Any] | None = None
            if aud_tok:
                aud_resolved = _sim_resolve_spec(aud_tok)
                if aud_resolved is None or aud_resolved["node_type"] != "audio":
                    staged_media[idx] = {
                        "ok": False,
                        "error": f"未找到有效的配音音频节点 ({aud_tok})",
                    }
                    continue
                aud_auth_err = await _verify_stage_a_spec_authorized(aud_resolved)
                if aud_auth_err:
                    staged_media[idx] = {"ok": False, "error": aud_auth_err, "refused": True}
                    continue
                aud_spec = _clone_vspec(aud_resolved)

            bgm_tok = str(raw_op.get("bgm_target") or raw_op.get("bgm_node_id") or "").strip()
            bgm_spec: dict[str, Any] | None = None
            if bgm_tok:
                bgm_resolved = _sim_resolve_spec(bgm_tok)
                if bgm_resolved is None or bgm_resolved["node_type"] != "audio":
                    staged_media[idx] = {
                        "ok": False,
                        "error": f"未找到有效的 BGM 音频节点 ({bgm_tok})",
                    }
                    continue
                bgm_auth_err = await _verify_stage_a_spec_authorized(bgm_resolved)
                if bgm_auth_err:
                    staged_media[idx] = {"ok": False, "error": bgm_auth_err, "refused": True}
                    continue
                bgm_spec = _clone_vspec(bgm_resolved)
            bgm_url = str(raw_op.get("bgm_url") or "").strip() or None
            if bgm_url:
                bgm_url_err = await _verify_stage_a_url_or_key_authorized(bgm_url, None, None)
                if bgm_url_err:
                    staged_media[idx] = {"ok": False, "error": bgm_url_err, "refused": True}
                    continue

            # Pair per-shot TTS audio nodes when no global `audio_target` (skip `audio_drive` & `music`/`sfx`)
            per_clip_vo_specs: list[dict[str, Any] | None] = []
            bgm_id_excl = bgm_spec["id"] if bgm_spec else None
            for cspec in clip_specs[:24]:
                paired: dict[str, Any] | None = None
                if aud_spec is None:
                    cid = str(cspec["id"])
                    for e in sim_edges:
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
                            nb_sp = _sim_resolve_spec(str(nb_id))
                            if (
                                nb_sp is not None
                                and not nb_sp["is_group"]
                                and nb_sp["node_type"] == "audio"
                                and (nb_sp["url"] or nb_sp.get("from_stage_b_ref"))
                            ):
                                nb_purpose = (
                                    str(((nb_sp.get("config") or {}).get("params") or {}).get("purpose") or "")
                                    .strip()
                                    .lower()
                                )
                                if nb_purpose in ("music", "sfx"):
                                    continue
                                if await _verify_stage_a_spec_authorized(nb_sp) is None:
                                    paired = _clone_vspec(nb_sp)
                                    break
                per_clip_vo_specs.append(paired)

            sub_tok = str(raw_op.get("subtitle_target") or "").strip()
            sub_spec: dict[str, Any] | None = None
            sub_text = str(raw_op.get("subtitle_srt") or "").strip()
            if sub_tok:
                sub_resolved = _sim_resolve_spec(sub_tok)
                if sub_resolved is None or sub_resolved["is_group"]:
                    staged_media[idx] = {
                        "ok": False,
                        "error": f"未找到有效的字幕节点 ({sub_tok})",
                    }
                    continue
                sub_spec = _clone_vspec(sub_resolved)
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
                staged_media[idx] = {
                    "ok": False,
                    "error": f"不支持的转场类型「{raw_trans_val}」（可选：{'/'.join(sorted(ALL_TRANSITIONS))}）",
                }
                continue

            raw_explicit_cues = raw_op.get("subtitles") if raw_op.get("subtitles") is not None else raw_op.get("cues")
            explicit_cues_rc, explicit_cues_err = _normalize_rough_cut_explicit_cues(raw_explicit_cues)
            if explicit_cues_err:
                staged_media[idx] = {"ok": False, "error": explicit_cues_err}
                continue
            auto_align_subs_rc = bool(raw_op.get("auto_align_subtitles", False))

            raw_sub_style = str(raw_op.get("subtitle_style") or raw_op.get("style_preset") or "").strip()
            if raw_sub_style and raw_sub_style not in SUBTITLE_PRESETS:
                staged_media[idx] = {
                    "ok": False,
                    "error": f"不支持的字幕样式「{raw_sub_style}」（可选：{'/'.join(sorted(SUBTITLE_PRESETS))}）",
                }
                continue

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
                    staged_media[idx] = {
                        "ok": False,
                        "error": (
                            "sfx_items 必须是音效对象列表"
                            '（如 [{"sfx_id": "sfx://whoosh_fast_01", "anchor_clip_id": "v_02"}]）'
                        ),
                    }
                    continue
                for sfx_it in raw_sfx_items:
                    it_type = str(sfx_it.get("type") or sfx_it.get("op") or "").strip()
                    if bgm_spec is None and not bgm_url and it_type != "add_transition_sfx":
                        raw_cand_tok = str(
                            sfx_it.get("node_id") or sfx_it.get("target") or sfx_it.get("sfx_id") or ""
                        ).strip()
                        if raw_cand_tok and not raw_cand_tok.lower().startswith("sfx://"):
                            cand_sp = _sim_resolve_spec(raw_cand_tok) or (
                                _sim_resolve_spec(raw_cand_tok.lstrip("@").strip())
                                if raw_cand_tok.startswith("@")
                                else None
                            )
                            if (
                                cand_sp is not None
                                and not cand_sp.get("is_group")
                                and cand_sp.get("node_type") == "audio"
                            ):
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
                                    and await _verify_stage_a_spec_authorized(cand_sp) is None
                                ):
                                    bgm_spec = _clone_vspec(cand_sp)
                                    if "bgm_volume_db" not in raw_op and sfx_it.get("volume_db") is not None:
                                        bgm_vol_req = _safe_float(sfx_it.get("volume_db"), bgm_vol_req)
                                    per_clip_vo_specs = [
                                        (None if (vs and vs.get("id") == bgm_spec["id"]) else vs)
                                        for vs in per_clip_vo_specs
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
                sp_r = _sim_resolve_spec(tok_s)
                if sp_r is None and tok_s.startswith("@"):
                    sp_r = _sim_resolve_spec(tok_s.lstrip("@").strip())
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
                staged_media[idx] = {"ok": False, "error": str(exc)}
                continue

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
                    sfx_sp = _sim_resolve_spec(mref.node_id)
                    if sfx_sp is None or sfx_sp.get("is_group"):
                        sfx_auth_err_rc = f"未找到音效节点 ({mref.node_id})"
                        break
                    sfx_auth_err_rc = await _verify_stage_a_spec_authorized(sfx_sp)
                    if sfx_auth_err_rc:
                        break
                    sfx_node_specs_rc[mref.node_id] = _clone_vspec(sfx_sp)
            if missing_builtin_sfx_rc:
                staged_media[idx] = {
                    "ok": False,
                    "error": f"内置音效文件不存在：{missing_builtin_sfx_rc}",
                }
                continue
            if sfx_auth_err_rc:
                staged_media[idx] = {"ok": False, "error": sfx_auth_err_rc, "refused": True}
                continue

            sim_aliases._rebuild_title_index()
            rc_resolver_snapshot = {
                nid_k: _vspec_to_media_ref_info(vsp_k)
                for nid_k, vsp_k in virtual_nodes.items()
                if not vsp_k.get("is_group")
            }
            for al_k, nid_target in sim_aliases.alias_to_id.items():
                if nid_target in rc_resolver_snapshot:
                    rc_resolver_snapshot[al_k] = rc_resolver_snapshot[nid_target]
            for ref_k, nid_target in sim_aliases.ref_to_id.items():
                if nid_target in rc_resolver_snapshot:
                    rc_resolver_snapshot[ref_k] = rc_resolver_snapshot[nid_target]
            for title_k, nids_t in sim_aliases.title_to_ids.items():
                if len(nids_t) == 1 and nids_t[0] in rc_resolver_snapshot:
                    rc_resolver_snapshot[title_k] = rc_resolver_snapshot[nids_t[0]]

            prelim_spec_v1 = prelim_spec.model_copy(update={"revision": 1}, deep=True)
            eff_rc_b_ref = ref or f"__rc_{idx}"
            stage_a_jobs[idx] = {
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
                _register_virtual_spec(v_rc, ref=ref)

        elif op_name == "edit_timeline":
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
            tspec_tl = _sim_resolve_spec(raw_tl_target)
            if tspec_tl is None and raw_tl_target.startswith("@"):
                tspec_tl = _sim_resolve_spec(raw_tl_target.lstrip("@").strip())
            if tspec_tl is None or tspec_tl["is_group"]:
                staged_media[idx] = {
                    "ok": False,
                    "error": f"未找到目标成片节点 ({raw_tl_target or '未提供 target'})",
                }
                continue
            if tspec_tl["node_type"] != "video" or not isinstance(
                (tspec_tl.get("config") or {}).get("timeline_spec"), dict
            ):
                staged_media[idx] = {
                    "ok": False,
                    "error": "目标节点不是成片时间轴工程（缺少 timeline_spec）；新建成片请使用 export_rough_cut",
                }
                continue
            if tspec_tl.get("orm_node") is not None:
                err_tl_w = await _check_node_writable(tspec_tl["orm_node"], deps)
                if err_tl_w:
                    staged_media[idx] = {"ok": False, "error": err_tl_w, "refused": True}
                    continue

            try:
                expected_rev = _coerce_optional_revision(raw_op.get("expected_revision"))
            except ValueError as exc:
                staged_media[idx] = {"ok": False, "error": str(exc)}
                continue

            try:
                base_tl_spec, norm_tl_warns = normalize_timeline_spec((tspec_tl["config"])["timeline_spec"])
            except ValueError as exc:
                staged_media[idx] = {"ok": False, "error": f"原时间轴数据异常：{exc}"}
                continue

            if expected_rev is not None and int(base_tl_spec.revision) != int(expected_rev):
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"时间轴版本冲突：expected_revision={expected_rev}，当前为 r{base_tl_spec.revision}；"
                        '请先调用 inspect(detail="timeline") 读取最新时间轴后再增量编辑'
                    ),
                }
                continue

            render_tl = _coerce_timeline_bool(raw_op.get("render"), default=False)
            quality_raw = str(raw_op.get("quality") or "final").strip().lower()
            quality_tl: Literal["final", "proxy"] = "proxy" if quality_raw == "proxy" else "final"

            raw_tl_ops = raw_op.get("timeline_ops") if "timeline_ops" in raw_op else raw_op.get("ops")
            if raw_tl_ops is None:
                tl_ops_raw_list: list[dict[str, Any]] = []
            elif not isinstance(raw_tl_ops, list) or any(not isinstance(it, dict) for it in raw_tl_ops):
                staged_media[idx] = {
                    "ok": False,
                    "error": 'timeline_ops 必须是操作对象列表（如 [{"type": "add_sfx", ...}]）',
                }
                continue
            else:
                tl_ops_raw_list = [dict(it) for it in raw_tl_ops]

            if not tl_ops_raw_list and not render_tl:
                staged_media[idx] = {
                    "ok": False,
                    "error": "timeline_ops 不能为空（如需直接渲染当前草稿请设置 render=true）",
                }
                continue

            tl_ops_list = _enrich_timeline_ops_for_sim(tl_ops_raw_list, _sim_resolve_spec)

            def _tl_sim_node_resolver(ref_tok: str) -> Any:
                tok_s = str(ref_tok or "").strip()
                if not tok_s:
                    return None
                sp_r = _sim_resolve_spec(tok_s)
                if sp_r is None and tok_s.startswith("@"):
                    sp_r = _sim_resolve_spec(tok_s.lstrip("@").strip())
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
                staged_media[idx] = {"ok": False, "error": str(exc)}
                continue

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
                sp_m = _sim_resolve_spec(cand_nid)
                if sp_m is None or sp_m.get("is_group"):
                    continue
                real_sim_id = str(sp_m["id"])
                if real_sim_id != cand_nid:
                    resolved_nid_remap_tl[cand_nid] = real_sim_id
                cloned_m = _clone_vspec(sp_m)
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
                    tl_auth_err = await _verify_stage_a_spec_authorized(cloned_m)
                    if tl_auth_err:
                        break
            if tl_auth_err:
                staged_media[idx] = {"ok": False, "error": tl_auth_err, "refused": True}
                continue

            tl_ref_report = validate_media_refs(stage_a_tl_res.spec, refs_info_tl)
            if render_tl and tl_ref_report.offline:
                staged_media[idx] = {
                    "ok": False,
                    "error": (
                        f"以下片段素材离线：{'、'.join(tl_ref_report.offline)}"
                        + (f"（{'；'.join(tl_ref_report.warnings[:3])}）" if tl_ref_report.warnings else "")
                    ),
                }
                continue

            missing_sfx_tl: str | None = None
            for mref in collect_timeline_media_refs(stage_a_tl_res.spec):
                if mref.sfx_id and resolve_sfx_path(mref.sfx_id) is None:
                    missing_sfx_tl = mref.sfx_id
                    break
            if render_tl and missing_sfx_tl:
                staged_media[idx] = {
                    "ok": False,
                    "error": f"内置音效文件不存在：{missing_sfx_tl}",
                }
                continue

            # Update virtual target node in Stage A so subsequent ops in same batch chain cleanly
            upd_tl_v = _clone_vspec(tspec_tl)
            sim_bumped_tl = bump_revision(
                stage_a_tl_res.spec.model_copy(update={"revision": int(base_tl_spec.revision)}, deep=True)
            )
            upd_tl_v["config"]["timeline_spec"] = spec_to_storage_dict(sim_bumped_tl)
            if raw_op.get("title") is not None and str(raw_op["title"]).strip():
                upd_tl_v["title"] = str(raw_op["title"]).strip()[:200]
                sim_aliases.id_to_title[upd_tl_v["id"]] = upd_tl_v["title"]
            target_tl_ref_in = str(tspec_tl.get("from_stage_b_tl_ref") or "").strip() or None
            runs_in_stage_b_tl = bool(render_tl or needs_anchors_tl or target_tl_ref_in)
            is_final_render_tl = bool(render_tl and quality_tl == "final")
            eff_tl_spec_ref = f"__tl_spec_{idx}" if runs_in_stage_b_tl else None
            eff_tl_media_b_ref = (
                (str(upd_tl_v.get("ref") or "").strip() or f"__tl_{idx}") if is_final_render_tl else None
            )
            upd_tl_v["from_stage_b_tl_ref"] = eff_tl_spec_ref
            if is_final_render_tl:
                upd_tl_v["from_stage_b_ref"] = eff_tl_media_b_ref
            virtual_nodes[upd_tl_v["id"]] = upd_tl_v
            if upd_tl_v.get("ref"):
                virtual_nodes[str(upd_tl_v["ref"])] = upd_tl_v

            target_op_idx_tl = tspec_tl.get("source_op_idx")
            target_op_ref_tl = (
                (int(target_op_idx_tl), int(tspec_tl.get("source_sub_idx") or 0))
                if target_op_idx_tl is not None
                else None
            )
            sim_aliases._rebuild_title_index()
            sim_resolver_snapshot = {
                nid_k: _vspec_to_media_ref_info(vsp_k)
                for nid_k, vsp_k in virtual_nodes.items()
                if not vsp_k.get("is_group")
            }
            for al_k, nid_Target in sim_aliases.alias_to_id.items():
                if nid_Target in sim_resolver_snapshot:
                    sim_resolver_snapshot[al_k] = sim_resolver_snapshot[nid_Target]
            for ref_k, nid_Target in sim_aliases.ref_to_id.items():
                if nid_Target in sim_resolver_snapshot:
                    sim_resolver_snapshot[ref_k] = sim_resolver_snapshot[nid_Target]
            for title_k, nids_t in sim_aliases.title_to_ids.items():
                if len(nids_t) == 1 and nids_t[0] in sim_resolver_snapshot:
                    sim_resolver_snapshot[title_k] = sim_resolver_snapshot[nids_t[0]]

            if runs_in_stage_b_tl:
                stage_a_jobs[idx] = {
                    "op": "edit_timeline",
                    "target_spec": _clone_vspec(tspec_tl),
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
                staged_media[idx] = {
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

        elif op_name == "video_breakdown":
            tspec = _sim_resolve_spec(str(raw_op.get("target") or ""))
            if tspec is None or tspec["is_group"] or tspec["node_type"] != "video":
                staged_media[idx] = {"ok": False, "error": "未找到目标视频节点"}
                continue
            if (not tspec["url"] and not tspec.get("from_stage_b_ref")) or is_svg_video_output(
                dict(tspec.get("output") or {})
            ):
                staged_media[idx] = {"ok": False, "error": "目标视频节点尚未生成或上传真实视频文件"}
                continue
            auth_err = await _verify_stage_a_spec_authorized(tspec)
            if auth_err:
                staged_media[idx] = {"ok": False, "error": auth_err, "refused": True}
                continue
            sens_raw = str(raw_op.get("sensitivity") or "auto").strip().lower()
            sens_val: Literal["auto", "fine", "coarse"] = (
                "fine" if sens_raw == "fine" else ("coarse" if sens_raw == "coarse" else "auto")
            )
            max_shots_vb = max(2, min(16, _safe_int(raw_op.get("max_shots"), 8)))
            ref = str(raw_op.get("ref") or "").strip() or None
            stage_a_jobs[idx] = {
                "op": "video_breakdown",
                "target_spec": _clone_vspec(tspec),
                "max_shots": max_shots_vb,
                "sensitivity": sens_val,
                "adaptation_hint": str(raw_op.get("adaptation_hint") or "").strip()[:600] or None,
                "ref": ref,
            }
            if ref:
                v_vb_grp = {
                    "id": f"virt_grp_vb_{idx}",
                    "ref": ref,
                    "from_stage_b_ref": None,
                    "from_stage_b_tl_ref": None,
                    "node_type": "text",
                    "title": str(raw_op.get("group_title") or f"分镜拉片 · {tspec['title']}"),
                    "is_group": True,
                    "position_x": _safe_float(tspec.get("position_x"), 180.0) + 420.0,
                    "position_y": _safe_float(tspec.get("position_y"), 180.0),
                    "url": "",
                    "object_key": None,
                    "mime_type": "",
                    "last_frame_url": "",
                    "text": "",
                    "transcript": "",
                    "prompt": "",
                    "output": {},
                    "config": {"is_group": True, "member_node_ids": []},
                    "orm_node": None,
                    "auth_orm_node": None,
                }
                _register_virtual_spec(v_vb_grp, ref=ref)

    # Always close clean PostgreSQL/SQLite read transaction BEFORE Stage B runs FFmpeg/Pillow/HTTP!
    await _release_clean_read_tx()

    if not stage_a_jobs:
        return staged_media, all_uploaded_keys

    return await render_media_jobs(deps, stage_a_jobs, staged_media, all_uploaded_keys)
