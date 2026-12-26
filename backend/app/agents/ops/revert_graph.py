"""Undo node, generation, edge and layout changes in the caller's transaction."""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.frame_slots import frame_slots_conflict
from app.agents.ops.revert_plan import RevertBatch
from app.agents.ops.serializers import VERSIONED_MEDIA_OUTPUT_KEYS
from app.core.canvas_values import _safe_int
from app.models.canvas import CanvasEdge, CanvasNode


def _is_node_referenced_in_raw_timeline_spec(raw_tl: dict[str, Any], target_nid: str) -> bool:
    if not target_nid:
        return False
    try:
        from app.services.timeline_spec import (
            collect_timeline_media_refs,
            normalize_timeline_spec,
        )

        parsed_tl, _ = normalize_timeline_spec(raw_tl)
        if any(mref.node_id == target_nid for mref in collect_timeline_media_refs(parsed_tl)):
            return True
        if parsed_tl.subtitle and parsed_tl.subtitle.source_node_id == target_nid:
            return True
    except Exception:
        pass
    for track_key in ("video_clips", "voice_clips", "sfx_clips"):
        for clip_d in list(raw_tl.get(track_key) or []):
            if isinstance(clip_d, dict) and str(clip_d.get("node_id") or "") == target_nid:
                return True
    bgm_d = raw_tl.get("bgm")
    if isinstance(bgm_d, dict) and str(bgm_d.get("node_id") or "") == target_nid:
        return True
    sub_d = raw_tl.get("subtitle")
    if isinstance(sub_d, dict) and str(sub_d.get("source_node_id") or "") == target_nid:
        return True
    return False


async def undo_node(batch: RevertBatch, kind: str, entry: dict[str, Any], ekey: str) -> None:
    db = batch.db
    locked_run = batch.run
    if kind in ("create_node", "create_group"):
        nid = str(entry.get("node_id") or "")
        nd = await db.get(CanvasNode, nid) if nid else None
        if nd is None:
            return
        if nd.id in batch.conflicts.nodes:
            batch.conflicts.skipped_creations.add(nd.id)
            batch.record_skip(nd)
            return
        if nd.id in batch.conflicts.timelines:
            batch.conflicts.skipped_creations.add(nd.id)
            batch.record_timeline_skip(nd)
            return
        attached = list(
            (
                await db.scalars(
                    select(CanvasEdge).where(
                        (CanvasEdge.source_node_id == nd.id) | (CanvasEdge.target_node_id == nd.id)
                    )
                )
            ).all()
        )
        if any(e.id not in batch.conflicts.created_edges or e.id in batch.conflicts.changed_edges for e in attached):
            batch.conflicts.skipped_creations.add(nd.id)
            batch.record_skip(nd)
            return
        for e in attached:
            if e.id not in batch.removed_edge_ids:
                batch.removed_edge_ids.append(e.id)
                batch.upserted_edges.pop(e.id, None)
                await db.delete(e)
        if kind == "create_node":
            rem_groups = list(
                (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == locked_run.canvas_id))).all()
            )
            for g in rem_groups:
                if is_group_node(g) and g.id != nd.id and g.id not in batch.removed_node_ids:
                    gcfg = dict(g.config or {})
                    mids = list(gcfg.get("member_node_ids") or [])
                    if nd.id in mids:
                        gcfg["member_node_ids"] = [m for m in mids if m != nd.id]
                        g.config = gcfg
                        flag_modified(g, "config")
                        batch.upserted_nodes[g.id] = g
        batch.removed_node_ids.append(nd.id)
        batch.upserted_nodes.pop(nd.id, None)
        await db.delete(nd)
        batch.reverted_count += 1

    elif kind in ("update_node", "move_node", "set_version", "node_flag", "update_group"):
        nid = str(entry.get("node_id") or "")
        before = dict(entry.get("before") or {})
        has_before_output = isinstance(entry.get("before_output"), dict)
        nd = await db.get(CanvasNode, nid) if nid else None
        if nd is None or (not before and not has_before_output):
            return
        if nd.id in batch.conflicts.nodes:
            batch.record_skip(nd)
            return
        tl_conflict_here = nd.id in batch.conflicts.timelines
        if tl_conflict_here:
            batch.record_timeline_skip(nd)
            live_cfg_before_revert = copy.deepcopy(dict(nd.config or {}))
            live_has_tl = "timeline_spec" in live_cfg_before_revert
            live_tl_val = copy.deepcopy(live_cfg_before_revert.get("timeline_spec"))
            prev_scalar_state = (
                nd.title,
                nd.status,
                float(nd.position_x),
                float(nd.position_y),
                nd.width,
                nd.height,
                {k: v for k, v in live_cfg_before_revert.items() if k != "timeline_spec"},
                copy.deepcopy(dict(nd.output or {})),
                str(nd.summary or ""),
                int(nd.version or 1),
            )
            after_snap = entry.get("after") if isinstance(entry.get("after"), dict) else None
            before_ver_chk = (
                entry.get("before_version") if entry.get("before_version") is not None else before.get("version")
            )
            after_ver_chk = (
                entry.get("after_version")
                if entry.get("after_version") is not None
                else (after_snap.get("version") if after_snap is not None else None)
            )
            did_bump_media_ver = bool(entry.get("bumped_media_version")) or (
                before_ver_chk is not None and after_ver_chk is not None and int(before_ver_chk) != int(after_ver_chk)
            )
            if did_bump_media_ver:
                batch.preserved_media_version_nids.add(nd.id)
            preserve_live_media = (
                did_bump_media_ver
                or (nd.id in batch.preserved_media_version_nids)
                or kind in ("move_node", "node_flag")
            )
            if before:
                if "title" in before and before["title"] is not None:
                    if after_snap is None or "title" not in after_snap or nd.title == after_snap.get("title"):
                        nd.title = str(before["title"])
                if before.get("position_x") is not None:
                    after_px = after_snap.get("position_x") if after_snap is not None else None
                    if after_px is None or abs(float(nd.position_x) - float(after_px)) < 1e-4:
                        nd.position_x = float(before["position_x"])
                if before.get("position_y") is not None:
                    after_py = after_snap.get("position_y") if after_snap is not None else None
                    if after_py is None or abs(float(nd.position_y) - float(after_py)) < 1e-4:
                        nd.position_y = float(before["position_y"])
                before_cfg_u = copy.deepcopy(dict(before.get("config") or {}))
                if after_snap is not None and isinstance(after_snap.get("config"), dict):
                    after_cfg_u = dict(after_snap["config"])
                    restored_cfg_u = copy.deepcopy(live_cfg_before_revert)
                    render_coupled_keys = (
                        {"prompt", "params", "agent_name", "agent_color", "agent_role"} if did_bump_media_ver else set()
                    )
                    _missing_sentinel = object()
                    for cfg_k in (set(before_cfg_u.keys()) | set(after_cfg_u.keys())) - {"timeline_spec"}:
                        if cfg_k in render_coupled_keys:
                            continue
                        live_kv = live_cfg_before_revert.get(cfg_k, _missing_sentinel)
                        after_kv = after_cfg_u.get(cfg_k, _missing_sentinel)
                        if live_kv == after_kv:
                            if cfg_k in before_cfg_u:
                                restored_cfg_u[cfg_k] = copy.deepcopy(before_cfg_u[cfg_k])
                            else:
                                restored_cfg_u.pop(cfg_k, None)
                else:
                    restored_cfg_u = before_cfg_u
                    if preserve_live_media:
                        for rck in ("prompt", "params", "agent_name", "agent_color", "agent_role"):
                            if rck in live_cfg_before_revert:
                                restored_cfg_u[rck] = copy.deepcopy(live_cfg_before_revert[rck])
                if live_has_tl:
                    restored_cfg_u["timeline_spec"] = live_tl_val
                else:
                    restored_cfg_u.pop("timeline_spec", None)
                nd.config = restored_cfg_u
                flag_modified(nd, "config")
                if not preserve_live_media:
                    if after_snap is not None:
                        if nd.status == after_snap.get("status"):
                            nd.status = str(before.get("status") or nd.status)
                        if nd.width == after_snap.get("width"):
                            nd.width = before.get("width")
                        if nd.height == after_snap.get("height"):
                            nd.height = before.get("height")
                        if dict(nd.output or {}) == dict(after_snap.get("output") or {}):
                            nd.output = copy.deepcopy(dict(before.get("output") or {}))
                            flag_modified(nd, "output")
                        after_sum_s = str(after_snap.get("summary") or "")
                        if not after_sum_s.startswith("时间轴草稿 r") and str(nd.summary or "") == after_sum_s:
                            nd.summary = str(before.get("summary") or "")
                        if int(nd.version or 1) == int(after_snap.get("version") or 1):
                            nd.version = int(before.get("version") or 1)
                    else:
                        nd.status = str(before.get("status") or nd.status)
                        nd.width = before.get("width")
                        nd.height = before.get("height")
                        nd.output = copy.deepcopy(dict(before.get("output") or {}))
                        nd.summary = str(before.get("summary") or "")
                        nd.version = int(before.get("version") or 1)
                        flag_modified(nd, "output")
            elif not preserve_live_media:
                nd.output = copy.deepcopy(dict(entry["before_output"]))
                if entry.get("before_version") is not None:
                    nd.version = int(entry["before_version"])
                flag_modified(nd, "output")

            new_scalar_state = (
                nd.title,
                nd.status,
                float(nd.position_x),
                float(nd.position_y),
                nd.width,
                nd.height,
                {k: v for k, v in dict(nd.config or {}).items() if k != "timeline_spec"},
                dict(nd.output or {}),
                str(nd.summary or ""),
                int(nd.version or 1),
            )
            if new_scalar_state == prev_scalar_state:
                batch.mark(ekey)
                return
        elif before:
            if "title" in before and before["title"] is not None:
                nd.title = str(before["title"])
            nd.status = str(before.get("status") or nd.status)
            if before.get("position_x") is not None:
                nd.position_x = float(before["position_x"])
            if before.get("position_y") is not None:
                nd.position_y = float(before["position_y"])
            nd.width = before.get("width")
            nd.height = before.get("height")
            nd.config = copy.deepcopy(dict(before.get("config") or {}))
            nd.output = copy.deepcopy(dict(before.get("output") or {}))
            nd.summary = str(before.get("summary") or "")
            nd.version = int(before.get("version") or 1)
            flag_modified(nd, "config")
            flag_modified(nd, "output")
        else:
            nd.output = copy.deepcopy(dict(entry["before_output"]))
            if entry.get("before_version") is not None:
                nd.version = int(entry["before_version"])
            flag_modified(nd, "output")
        batch.upserted_nodes[nd.id] = nd
        batch.reverted_count += 1


async def undo_generation(batch: RevertBatch, kind: str, entry: dict[str, Any]) -> None:
    db = batch.db
    if kind == "generate":
        nid = str(entry.get("node_id") or "")
        prev_ver = entry.get("before_version")
        nd = await db.get(CanvasNode, nid) if nid else None
        if nd is None:
            return
        if nd.id in batch.conflicts.nodes:
            batch.record_skip(nd)
            return
        restored_any = False
        before_cfg = entry.get("before_config")
        if isinstance(before_cfg, dict):
            nd.config = copy.deepcopy(before_cfg)
            flag_modified(nd, "config")
            restored_any = True

        out = dict(nd.output or {})
        versions = list(out.get("versions") or [])
        before_vlen = entry.get("before_versions_len")
        if before_vlen is not None:
            try:
                vlen_int = max(0, int(before_vlen))
                if len(versions) > vlen_int:
                    versions = versions[:vlen_int]
                    out["versions"] = versions
            except (TypeError, ValueError):
                pass

        before_status_val = str(entry.get("before_status") or "").strip().lower()
        if prev_ver is not None and _safe_int(prev_ver, 0) > 0:
            prev_ver_int = _safe_int(prev_ver, 0)
            chosen = next(
                (v for v in versions if _safe_int(v.get("version"), 0) == prev_ver_int),
                None,
            )
            if chosen is not None:
                old_url = out.get("url")
                for k in VERSIONED_MEDIA_OUTPUT_KEYS:
                    if k in chosen:
                        out[k] = chosen[k]
                    else:
                        out.pop(k, None)
                out["versions"] = versions
                out["active_version"] = prev_ver_int
                out["error"] = entry.get("before_error") if before_status_val == "failed" else None
                if out.get("url") != old_url:
                    out.pop("media_caption", None)
                    out.pop("media_caption_url", None)
                    out.pop("media_caption_source", None)
                nd.output = out
                nd.version = prev_ver_int
                nd.status = "failed" if before_status_val == "failed" else "done"
                if before_status_val == "failed" and entry.get("before_summary") is not None:
                    nd.summary = str(entry.get("before_summary") or "")
                flag_modified(nd, "output")
                restored_any = True
            elif before_status_val == "failed":
                nd.status = "failed"
                nd.version = max(1, prev_ver_int)
                out["active_version"] = 0
                out["versions"] = versions if before_vlen is not None else []
                for k in VERSIONED_MEDIA_OUTPUT_KEYS:
                    out.pop(k, None)
                out.pop("media_caption", None)
                out.pop("media_caption_url", None)
                out.pop("media_caption_source", None)
                if entry.get("before_error") is not None:
                    out["error"] = entry.get("before_error")
                else:
                    out.pop("error", None)
                nd.output = out
                nd.summary = str(entry.get("before_summary") or "")
                flag_modified(nd, "output")
                restored_any = True
        elif before_status_val in ("idle", "failed"):
            nd.status = before_status_val
            nd.version = 1
            out["active_version"] = 0
            out["versions"] = versions if before_vlen is not None else []
            for k in VERSIONED_MEDIA_OUTPUT_KEYS:
                out.pop(k, None)
            out.pop("media_caption", None)
            out.pop("media_caption_url", None)
            out.pop("media_caption_source", None)
            if before_status_val == "failed" and entry.get("before_error") is not None:
                out["error"] = entry.get("before_error")
            else:
                out.pop("error", None)
            nd.output = out
            nd.summary = str(entry.get("before_summary") or "") if before_status_val == "failed" else ""
            flag_modified(nd, "output")
            restored_any = True
        if restored_any:
            batch.upserted_nodes[nd.id] = nd
            batch.reverted_count += 1


async def _restore_edge(batch: RevertBatch, before: dict[str, Any]) -> bool:
    db = batch.db
    eid = before.get("id")
    if not eid or await db.get(CanvasEdge, eid) is not None:
        return False
    for key in ("source_node_id", "target_node_id"):
        node = await db.get(CanvasNode, before[key])
        if node is None or node.canvas_id != batch.run.canvas_id:
            return False
    edge = CanvasEdge(
        id=eid,
        canvas_id=batch.run.canvas_id,
        source_node_id=before["source_node_id"],
        target_node_id=before["target_node_id"],
        source_handle=before.get("source_handle"),
        target_handle=before.get("target_handle"),
        edge_meta=dict(before.get("edge_meta") or {}),
    )
    if await frame_slots_conflict(db, edge.canvas_id, [edge]):
        batch.skip_edge(edge)
        return False
    db.add(edge)
    await db.flush()
    batch.upserted_edges[edge.id] = edge
    return True


async def restore_deleted(batch: RevertBatch, kind: str, entry: dict[str, Any]) -> None:
    db = batch.db
    locked_run = batch.run
    if kind in ("delete_node", "delete_group"):
        before = dict(entry.get("before") or {})
        nid = str(before.get("id") or "")
        if not nid:
            return
        existing = await db.get(CanvasNode, nid)
        if existing is None:
            restored_cfg = dict(before.get("config") or {})
            if kind == "delete_group":
                cur_nodes = list(
                    (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == locked_run.canvas_id))).all()
                )
                cur_by_id = {n.id: n for n in cur_nodes}
                taken_ids: set[str] = set()
                for g in cur_nodes:
                    if is_group_node(g):
                        taken_ids.update(list(dict(g.config or {}).get("member_node_ids") or []))
                restored_cfg["member_node_ids"] = [
                    m for m in list(restored_cfg.get("member_node_ids") or []) if m in cur_by_id and m not in taken_ids
                ]
            pos_x = float(before["position_x"]) if before.get("position_x") is not None else 180.0
            pos_y = float(before["position_y"]) if before.get("position_y") is not None else 180.0
            restored = CanvasNode(
                id=nid,
                canvas_id=locked_run.canvas_id,
                node_type=str(before.get("node_type") or "text"),
                title=str(before.get("title") or ""),
                status=str(before.get("status") or "idle"),
                execution_mode=str(before.get("execution_mode") or "agent"),
                position_x=pos_x,
                position_y=pos_y,
                width=before.get("width"),
                height=before.get("height"),
                config=restored_cfg,
                output=dict(before.get("output") or {}),
                summary=str(before.get("summary") or ""),
                version=int(before.get("version") or 1),
            )
            db.add(restored)
            await db.flush()
            batch.upserted_nodes[restored.id] = restored
            batch.reverted_count += 1
        for be in list(entry.get("before_edges") or []):
            await _restore_edge(batch, be)


async def undo_edge(batch: RevertBatch, kind: str, entry: dict[str, Any]) -> None:
    db = batch.db
    if entry.get("edge_id") in batch.conflicts.changed_edges:
        changed = await db.get(CanvasEdge, entry["edge_id"])
        if changed is not None:
            batch.skip_edge(changed)
        return
    if kind == "create_edge":
        eid = str(entry.get("edge_id") or "")
        ed = await db.get(CanvasEdge, eid) if eid else None
        if ed is not None:
            if (
                ed.source_node_id in batch.conflicts.skipped_creations
                or ed.target_node_id in batch.conflicts.skipped_creations
            ):
                return
            if ed.target_node_id in batch.conflicts.timelines and ed.target_node_id not in batch.removed_node_ids:
                tgt_nd_e = await db.get(CanvasNode, ed.target_node_id)
                if tgt_nd_e is not None and tgt_nd_e not in db.deleted and isinstance(tgt_nd_e.config, dict):
                    live_tl_e = tgt_nd_e.config.get("timeline_spec")
                    if isinstance(live_tl_e, dict) and _is_node_referenced_in_raw_timeline_spec(
                        live_tl_e, ed.source_node_id
                    ):
                        return
            if ed.id not in batch.removed_edge_ids:
                batch.removed_edge_ids.append(ed.id)
            batch.upserted_edges.pop(ed.id, None)
            await db.delete(ed)
            batch.reverted_count += 1

    elif kind == "delete_edge":
        if await _restore_edge(batch, dict(entry.get("before") or {})):
            batch.reverted_count += 1

    elif kind == "update_edge":
        eid = str(entry.get("edge_id") or "")
        ed = await db.get(CanvasEdge, eid) if eid else None
        if ed is not None and ed.id not in batch.removed_edge_ids:
            previous = copy.deepcopy(dict(entry.get("before_edge_meta") or {}))
            candidate = CanvasEdge(id=ed.id, target_node_id=ed.target_node_id, edge_meta=previous)
            if await frame_slots_conflict(db, batch.run.canvas_id, [candidate]):
                batch.skip_edge(ed)
                return
            ed.edge_meta = previous
            flag_modified(ed, "edge_meta")
            batch.upserted_edges[ed.id] = ed
            batch.reverted_count += 1


async def undo_layout(batch: RevertBatch, kind: str, entry: dict[str, Any]) -> None:
    db = batch.db
    if kind == "layout":
        moved_back_any = False
        for pos in list(entry.get("before_positions") or []):
            nid = str(pos.get("node_id") or "")
            nd = await db.get(CanvasNode, nid) if nid else None
            if nd is None:
                continue
            if nid in batch.conflicts.nodes:
                batch.record_skip(nd)
                continue
            if pos.get("x") is not None:
                nd.position_x = float(pos["x"])
            if pos.get("y") is not None:
                nd.position_y = float(pos["y"])
            batch.upserted_nodes[nd.id] = nd
            moved_back_any = True
        if moved_back_any:
            batch.reverted_count += 1
