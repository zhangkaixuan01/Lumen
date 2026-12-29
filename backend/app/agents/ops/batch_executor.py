"""Three-stage lock-free media pre-staging + single-transaction atomic batch executor for Canvas Agent ops."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.agents.comment_review import comment_tasks, remember_edits, verify_assignment_input
from app.agents.deps import AgentDeps
from app.agents.execution_scope import current_scope, verify_text_edit
from app.agents.ops.audio_edits import dispatch_audio_clip
from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import _NODE_HEADER_CLEARANCE_H as _NODE_HEADER_CLEARANCE_H
from app.agents.ops.batch_rules import _cleanup_uploaded_keys
from app.agents.ops.batch_rules import (
    _compute_header_aware_semantic_position as _compute_header_aware_semantic_position,
)
from app.agents.ops.batch_rules import _delete_or_expunge as _delete_or_expunge
from app.agents.ops.batch_rules import _find_header_aware_pos as _find_header_aware_pos
from app.agents.ops.batch_rules import _short_step_title as _short_step_title
from app.agents.ops.canvas_settings import (
    dispatch_rename_canvas,
    dispatch_upsert_character_card,
    dispatch_upsert_production_bible,
)
from app.agents.ops.changeset import new_changeset_entry_id
from app.agents.ops.comments import dispatch_add_comment, dispatch_reply_comment, dispatch_resolve_comment
from app.agents.ops.edge_edits import dispatch_connect, dispatch_disconnect
from app.agents.ops.event_snapshots import _edge_snapshot, serialize_edge_for_sse, serialize_node_for_sse
from app.agents.ops.groups import dispatch_auto_layout, dispatch_group, dispatch_ungroup, dispatch_update_group
from app.agents.ops.image_edits import dispatch_image_process, dispatch_image_studio_prompt
from app.agents.ops.library_handlers import (
    dedupe_deferred_sse_events,
)
from app.agents.ops.library_ops import (
    dispatch_delete_assets,
    dispatch_delete_character_card,
    dispatch_delete_templates,
    dispatch_manage_asset_folder,
    dispatch_save_to_assets,
    dispatch_update_asset,
    dispatch_update_template,
)
from app.agents.ops.media_planning import prepare_media
from app.agents.ops.node_edits import dispatch_create_node, dispatch_update_node
from app.agents.ops.node_lifecycle import dispatch_delete_nodes, dispatch_duplicate_node, dispatch_move_nodes
from app.agents.ops.ops_catalog import (
    FOLDER_SETTINGS_OPS,
    MEDIA_STUDIO_OPS,
)
from app.agents.ops.production_bible import _sanitize_production_bible_merge as _sanitize_production_bible_merge
from app.agents.ops.serializers import _safe_publish
from app.agents.ops.source_urls import (
    _check_safe_remote_url,
    _extract_create_node_raw_url,
    _is_eval_offline_stub_active,
    _is_forbidden_create_node_url,
)
from app.agents.ops.studio_prompts import _build_image_studio_prompt_spec as _build_image_studio_prompt_spec
from app.agents.ops.templates import dispatch_apply_template, dispatch_save_template
from app.agents.ops.timeline_edits import dispatch_edit_timeline, dispatch_export_rough_cut, dispatch_video_breakdown
from app.agents.ops.timeline_rules import _orm_node_to_media_ref_info as _orm_node_to_media_ref_info
from app.agents.ops.timeline_rules import _vspec_to_media_ref_info as _vspec_to_media_ref_info
from app.agents.ops.versions import dispatch_lock, dispatch_pin, dispatch_set_active_version, dispatch_split_version
from app.agents.ops.video_edits import dispatch_extend_video, dispatch_extract_video_frame, dispatch_video_clip
from app.agents.tool_lease import STALE_TURN, current_turn, lock_turn
from app.agents.visual_overrides import resolve_visual_overrides
from app.core.canvas_values import _as_str_list
from app.core.database import release_readonly_tx
from app.core.events import CanvasEvent
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.services.canvas_delivery import acknowledge_sync, reserve_sync
from app.services.canvas_lock import begin_sqlite_canvas_write
from app.storage.auth import (
    is_internal_storage_url,
)

MAX_CANVAS_OPS_PER_BATCH = 100


async def _refresh_active_node_ids(deps: AgentDeps) -> None:
    """Refresh `deps.active_node_ids` from live Redis collaborator presence without clobbering unit-test fixtures."""
    try:
        from app.core.redis import get_canvas_presence_entries

        entries = await get_canvas_presence_entries(deps.canvas_id)
        if entries:
            fresh: set[str] = set()
            for p in entries:
                if not isinstance(p, dict):
                    continue
                for nid in _as_str_list(p.get("active_node_ids")):
                    fresh.add(nid)
                ed_nid = str(p.get("editing_node_id") or "").strip()
                if ed_nid:
                    fresh.add(ed_nid)
            deps.active_node_ids = fresh
            deps._presence_hydrated = True
        elif getattr(deps, "_presence_hydrated", False):
            deps.active_node_ids = set()
    except Exception:
        pass


async def execute_canvas_ops_batch(
    *,
    deps: AgentDeps,
    ops: list[dict[str, Any]],
    tool_call_id: str | None = None,
) -> dict[str, Any]:
    """Validate & execute up to 100 canvas operations in ONE atomic DB commit + consolidated SSE patch."""
    if tool_call_id and tool_call_id in deps.executed_tool_calls:
        cached_txt = deps.executed_tool_calls[tool_call_id]
        return {
            "ok": True,
            "idempotent_replay": True,
            "summary": "画布操作（幂等重放）",
            "node_ids": [],
            "cursor_pos": None,
            "results_text": cached_txt,
        }

    if not await current_turn(deps):
        return {"ok": False, "error": STALE_TURN}

    raw_ops_all = list(ops or [])
    scope = current_scope(deps)
    if problem := scope.mutation_error(raw_ops_all):
        return {"ok": False, "error": problem}
    executable_ops = raw_ops_all[:MAX_CANVAS_OPS_PER_BATCH]
    overflow_ops = raw_ops_all[MAX_CANVAS_OPS_PER_BATCH:]

    await release_readonly_tx(deps.db)
    await _refresh_active_node_ids(deps)

    db = deps.db
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"

    op_names_in_batch = {
        str(item.get("op") or item.get("type") or "").strip().lower()
        for item in executable_ops
        if isinstance(item, dict)
    }
    has_media_ops = bool(op_names_in_batch & MEDIA_STUDIO_OPS)
    has_folder_settings_ops = bool(op_names_in_batch & FOLDER_SETTINGS_OPS)
    has_user_folder_ops = any(
        isinstance(item, dict)
        and (
            str(item.get("op") or item.get("type") or "").strip().lower() == "manage_asset_folder"
            or (
                str(item.get("op") or item.get("type") or "").strip().lower() in ("save_to_assets", "update_asset")
                and bool(str(item.get("folder") or item.get("folder_name") or item.get("category") or "").strip())
            )
        )
        for item in executable_ops
    )

    candidate_external_urls: list[str] = []
    seen_external_urls: set[str] = set()
    for item in executable_ops:
        if not isinstance(item, dict):
            continue
        item_op = str(item.get("op") or item.get("type") or "").strip().lower()
        if item_op != "create_node":
            continue
        raw_ext_u = _extract_create_node_raw_url(item)
        if not isinstance(raw_ext_u, str) or not raw_ext_u.strip():
            continue
        clean_ext_u = raw_ext_u.strip()
        if not clean_ext_u.lower().startswith(("http://", "https://")):
            continue
        if is_internal_storage_url(clean_ext_u, storage=deps.storage):
            continue
        if _is_forbidden_create_node_url(clean_ext_u):
            continue
        if clean_ext_u not in seen_external_urls:
            seen_external_urls.add(clean_ext_u)
            candidate_external_urls.append(clean_ext_u)

    preflight_remote_urls: dict[str, bool] = {}
    if candidate_external_urls:
        await release_readonly_tx(db)
        allow_mock_ext = _is_eval_offline_stub_active()
        probed_results = await asyncio.gather(
            *(_check_safe_remote_url(ext_u, allow_mock=allow_mock_ext) for ext_u in candidate_external_urls)
        )
        preflight_remote_urls = dict(zip(candidate_external_urls, probed_results, strict=False))

    staged_media: dict[int, dict[str, Any]] = {}
    stage_b_uploaded_keys: list[str] = []
    if has_media_ops:
        staged_media, stage_b_uploaded_keys = await prepare_media(deps, executable_ops, preflight_remote_urls)

    alias_snap = deps.aliases.snapshot()
    try:
        if has_media_ops:
            await _refresh_active_node_ids(deps)

        # ---------------- STAGE C: Fast Single Atomic Commit ----------------
        # Acquire the run only after media preparation, then Canvas -> CanvasFolder -> User -> Asset.
        await lock_turn(deps)
        canvas_stmt = select(Canvas).where(Canvas.id == deps.canvas_id).execution_options(populate_existing=True)
        await begin_sqlite_canvas_write(db, deps.canvas_id)
        canvas = await db.scalar(canvas_stmt.with_for_update())
        if canvas is None:
            await db.rollback()
            await _cleanup_uploaded_keys(deps, stage_b_uploaded_keys)
            return {"ok": False, "error": "画布不存在"}

        if is_pg:
            if canvas.folder_id and has_folder_settings_ops:
                from app.models.folder import CanvasFolder

                await db.scalar(
                    select(CanvasFolder)
                    .where(CanvasFolder.id == canvas.folder_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            if deps.requester_user_id and has_user_folder_ops:
                from app.models.user import User

                await db.scalar(
                    select(User)
                    .where(User.id == deps.requester_user_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )

        all_nodes = list(
            (
                await db.scalars(
                    select(CanvasNode)
                    .where(CanvasNode.canvas_id == deps.canvas_id)
                    .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        all_edges = list(
            (
                await db.scalars(
                    select(CanvasEdge)
                    .where(CanvasEdge.canvas_id == deps.canvas_id)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )

        by_id: dict[str, CanvasNode] = {n.id: n for n in all_nodes}
        edge_by_id: dict[str, CanvasEdge] = {e.id: e for e in all_edges}
        for nd in all_nodes:
            deps.aliases.register_node(nd)

        batch = BatchContext(
            deps=deps,
            canvas=canvas,
            all_nodes=all_nodes,
            all_edges=all_edges,
            by_id=by_id,
            edge_by_id=edge_by_id,
            is_pg=is_pg,
            stage_b_uploaded_keys=stage_b_uploaded_keys,
            preflight_remote_urls=preflight_remote_urls,
            staged_media=staged_media,
        )
        if deps.assigned_comment_ids:
            batch.comment_tasks = await comment_tasks(deps)
        batch.plan_references(executable_ops)
        for item in executable_ops:
            if not isinstance(item, dict):
                continue
            for key in ("target", "targets", "source", "video_targets", "audio_targets"):
                for token in _as_str_list(item.get(key)):
                    target = batch.resolve_node(token)
                    if target is not None:
                        scope.verify_current(target)
                        verify_assignment_input(batch, target)
                        if key == "target" and str(item.get("op") or item.get("type")).strip().lower() == "update_node":
                            verify_text_edit(scope, target, item)
        for idx, raw_op in enumerate(executable_ops):
            if not isinstance(raw_op, dict):
                batch.results_lines.append(f"#{idx + 1} 失败: 操作必须是对象")
                continue
            op_name = str(raw_op.get("op") or raw_op.get("type") or "").strip().lower()
            if (
                op_name in ("reply_comment", "resolve_comment", "reopen_comment")
                and deps.assigned_comment_ids
                and str(raw_op.get("comment_id") or "").strip() not in deps.assigned_comment_ids
            ):
                batch.results_lines.append(f"#{idx + 1} 拒绝: 该批注不在本次委派范围，未处理")
                continue
            if op_name == "create_node":
                raw_op = resolve_visual_overrides(
                    scope.text, raw_op, visual=raw_op.get("node_type") in ("video", "image")
                )
                await dispatch_create_node(batch, idx, raw_op)
            elif op_name == "update_node":
                target = batch.resolve_node(str(raw_op.get("target") or ""))
                raw_op = resolve_visual_overrides(
                    scope.text, raw_op, visual=bool(target and target.node_type in ("video", "image"))
                )
                await dispatch_update_node(batch, idx, raw_op)
            elif op_name == "duplicate_node":
                dispatch_duplicate_node(batch, idx, raw_op)
            elif op_name == "move_nodes":
                await dispatch_move_nodes(batch, idx, raw_op)
            elif op_name == "delete_nodes":
                await dispatch_delete_nodes(batch, idx, raw_op)
            elif op_name == "connect":
                await dispatch_connect(batch, idx, raw_op)
            elif op_name == "disconnect":
                await dispatch_disconnect(batch, idx, raw_op)
            elif op_name == "group":
                await dispatch_group(batch, idx, raw_op)
            elif op_name == "ungroup":
                await dispatch_ungroup(batch, idx, raw_op)
            elif op_name == "update_group":
                await dispatch_update_group(batch, idx, raw_op)
            elif op_name == "auto_layout":
                await dispatch_auto_layout(batch, idx, raw_op)
            elif op_name == "set_active_version":
                await dispatch_set_active_version(batch, idx, raw_op)
            elif op_name == "split_version":
                dispatch_split_version(batch, idx, raw_op)
            elif op_name in ("lock", "unlock"):
                await dispatch_lock(batch, idx, raw_op, op_name)
            elif op_name == "pin":
                await dispatch_pin(batch, idx, raw_op)
            elif op_name == "add_comment":
                dispatch_add_comment(batch, idx, raw_op)
            elif op_name in ("resolve_comment", "reopen_comment"):
                dispatch_resolve_comment(batch, idx, raw_op, op_name)
            elif op_name == "reply_comment":
                dispatch_reply_comment(batch, idx, raw_op)
            elif op_name == "save_to_assets":
                await dispatch_save_to_assets(batch, idx, raw_op)
            elif op_name == "update_asset":
                await dispatch_update_asset(batch, idx, raw_op)
            elif op_name == "manage_asset_folder":
                await dispatch_manage_asset_folder(batch, idx, raw_op)
            elif op_name == "delete_assets":
                await dispatch_delete_assets(batch, idx, raw_op)
            elif op_name == "delete_character_card":
                await dispatch_delete_character_card(batch, idx, raw_op)
            elif op_name == "update_template":
                await dispatch_update_template(batch, idx, raw_op)
            elif op_name == "delete_templates":
                await dispatch_delete_templates(batch, idx, raw_op)
            elif op_name == "save_template":
                await dispatch_save_template(batch, idx, raw_op)
            elif op_name == "apply_template":
                await dispatch_apply_template(batch, idx, raw_op)
            elif op_name == "rename_canvas":
                dispatch_rename_canvas(batch, idx, raw_op)
            elif op_name == "upsert_production_bible":
                await dispatch_upsert_production_bible(batch, idx, raw_op)
            elif op_name == "upsert_character_card":
                await dispatch_upsert_character_card(batch, idx, raw_op)
            elif op_name == "video_clip":
                await dispatch_video_clip(batch, idx, raw_op)
            elif op_name == "extract_video_frame":
                dispatch_extract_video_frame(batch, idx, raw_op)
            elif op_name == "extend_video":
                dispatch_extend_video(batch, idx, raw_op)
            elif op_name == "audio_clip":
                await dispatch_audio_clip(batch, idx, raw_op)
            elif op_name in ("image_studio_prompt", "multi_angle", "relight", "erase", "cutout") or (
                op_name == "image_process"
                and isinstance(staged_media.get(idx), dict)
                and bool(staged_media[idx].get("is_prompt_studio"))
            ):
                dispatch_image_studio_prompt(batch, idx, raw_op, op_name)
            elif op_name == "image_process":
                await dispatch_image_process(batch, idx, raw_op)
            elif op_name == "export_rough_cut":
                dispatch_export_rough_cut(batch, idx, raw_op)
            elif op_name == "video_breakdown":
                await dispatch_video_breakdown(batch, idx, raw_op)
            elif op_name == "edit_timeline":
                await dispatch_edit_timeline(batch, idx, raw_op)
            else:
                batch.results_lines.append(f"#{idx + 1} 未知操作类型: {op_name}")

        if overflow_ops:
            preview_items: list[str] = []
            for ov_offset, ov_op in enumerate(overflow_ops[:8]):
                ov_idx = MAX_CANVAS_OPS_PER_BATCH + ov_offset + 1
                ov_name = (
                    str(ov_op.get("op") or ov_op.get("type") or "unknown").strip()
                    if isinstance(ov_op, dict)
                    else "invalid"
                )
                preview_items.append(f"#{ov_idx}:{ov_name}")
            if len(overflow_ops) > 8:
                preview_items.append(f"...共 {len(overflow_ops)} 项")
            batch.results_lines.append(
                f"⚠️ 超出单批上限：第 {MAX_CANVAS_OPS_PER_BATCH + 1}~{len(raw_ops_all)} 项"
                f"（{', '.join(preview_items)}）尚未执行，请紧接发起下一批 canvas_ops 调用补齐。"
            )

        refreshed_cards: list[dict[str, Any]] | None = None
        if batch.touched_character_cards:
            try:
                from app.agents.character_cards import merge_character_cards
                from app.models.folder import CanvasFolder

                await db.flush()
                refreshed_folder_cards: list[dict[str, Any]] = []
                if canvas.folder_id:
                    rfld = await db.scalar(
                        select(CanvasFolder)
                        .where(CanvasFolder.id == canvas.folder_id)
                        .execution_options(populate_existing=True)
                    )
                    if rfld is not None:
                        refreshed_folder_cards = [
                            dict(c)
                            for c in list((rfld.settings or {}).get("character_cards") or [])
                            if isinstance(c, dict)
                        ]
                refreshed_canvas_cards = [
                    dict(c) for c in list((canvas.settings or {}).get("character_cards") or []) if isinstance(c, dict)
                ]
                refreshed_cards = merge_character_cards(
                    refreshed_folder_cards, refreshed_canvas_cards, include_scope=True
                )
            except Exception:
                refreshed_cards = None

        protected = scope.excluded | scope.references
        if protected:
            # A reference may feed another node, but its own inputs are read-only.
            changed_edges = [
                *batch.upserted_edges.values(),
                *(edge_by_id[eid] for eid in batch.removed_edge_ids if eid in edge_by_id),
            ]
            if any(edge.target_node_id in protected for edge in changed_edges):
                raise ValueError("不能修改只读参考或排除对象的输入连线。")
        if protected.intersection(batch.upserted_nodes.keys() | batch.removed_node_ids):
            raise ValueError("本批改变了仅供参考或被排除的对象，请只提交已授权的修改。")
        canvas.updated_at = datetime.now(UTC)
        pending = (
            reserve_sync(db, deps.canvas_id)
            if (
                batch.upserted_nodes
                or batch.upserted_edges
                or batch.renamed_canvas_title is not None
                or batch.removed_node_ids
                or batch.removed_edge_ids
            )
            else None
        )
        new_versions = {nid: scope.identity(nd) for nid, nd in batch.upserted_nodes.items() if nid in scope.versions}
        await db.commit()
        scope.versions.update(new_versions)
        if scope.frame_only:
            scope.frames_created += len(batch.created_node_ids)
    except asyncio.CancelledError:
        deps.aliases.restore(alias_snap)

        async def _rollback_and_cleanup_on_cancel() -> None:
            try:
                await db.rollback()
            except Exception:
                pass
            await _cleanup_uploaded_keys(deps, stage_b_uploaded_keys)

        try:
            await asyncio.shield(asyncio.wait_for(_rollback_and_cleanup_on_cancel(), timeout=5.0))
        except BaseException:
            pass
        raise
    except Exception as exc:
        deps.aliases.restore(alias_snap)
        try:
            await db.rollback()
        finally:
            await _cleanup_uploaded_keys(deps, stage_b_uploaded_keys)
        return {"ok": False, "error": f"批量画布操作异常已安全回滚: {exc}"}

    if batch.unused_stage_b_keys:
        await _cleanup_uploaded_keys(deps, batch.unused_stage_b_keys)

    if batch.deferred_preview_zadd_keys:
        try:
            import time as _time_mod

            from app.core.redis import get_redis

            now_ts_prev = _time_mod.time()
            zadd_map = {k: now_ts_prev for k in dict.fromkeys(batch.deferred_preview_zadd_keys) if k}
            if zadd_map:
                await asyncio.wait_for(
                    get_redis().zadd("timeline:previews", zadd_map),
                    timeout=1.5,
                )
        except Exception:
            pass

    if batch.touched_character_cards and refreshed_cards is not None:
        deps.character_cards = refreshed_cards

    if any(float((sm or {}).get("llm_cost_cny") or 0.0) > 0 for sm in staged_media.values()):
        from app.agents.tools.common import _emit_cost

        await _emit_cost(deps)

    for sse_cid, sse_ev in dedupe_deferred_sse_events(batch.deferred_sse_events):
        await _safe_publish(sse_cid, sse_ev)

    # Record unique `entry_id` + post-commit `updated_at` & `version` on ALL touched changeset entries
    for entry in batch.new_changeset_entries:
        if not entry.get("entry_id"):
            entry["entry_id"] = new_changeset_entry_id()
        edge = batch.upserted_edges.get(entry.get("edge_id"))
        if edge is not None and entry.get("kind") in ("create_edge", "update_edge"):
            entry["after_edge"] = _edge_snapshot(edge)
        nid = entry.get("node_id")
        if nid and nid in by_id and nid not in batch.removed_node_ids:
            nd = by_id[nid]
            entry["after_updated_at"] = nd.updated_at.isoformat() if nd.updated_at else ""
            entry["after_version"] = int(nd.version or 1)
            tl_after = (nd.config or {}).get("timeline_spec") if isinstance(nd.config, dict) else None
            if (
                isinstance(tl_after, dict)
                and isinstance(tl_after.get("revision"), (int, float))
                and not isinstance(tl_after.get("revision"), bool)
            ):
                entry["after_timeline_revision"] = int(tl_after["revision"])
        elif entry.get("kind") == "layout":
            for pos in list(entry.get("before_positions") or []):
                lnid = str(pos.get("node_id") or "")
                if lnid and lnid in by_id and lnid not in batch.removed_node_ids:
                    nd = by_id[lnid]
                    pos["after_updated_at"] = nd.updated_at.isoformat() if nd.updated_at else ""
                    pos["after_version"] = int(nd.version or 1)
        if tool_call_id:
            entry["tool_call_id"] = tool_call_id
    remember_edits(batch)
    deps.changeset.extend(batch.new_changeset_entries)

    if batch.new_confirmations:
        deps.pending_confirmations.extend(batch.new_confirmations)
    compact_summary = " · ".join(dict.fromkeys(batch.summary_tags)) or "画布操作"
    joined_result = "\n".join(batch.results_lines) if batch.results_lines else "无操作执行"
    if tool_call_id:
        deps.executed_tool_calls[tool_call_id] = joined_result
    if deps.run_id:
        from app.orchestration.lease import _coerce_lease_epoch, _persist_run_state

        await _persist_run_state(
            deps.run_id,
            deps,
            lease_epoch=_coerce_lease_epoch(deps),
        )

    delivered = True
    if batch.upserted_nodes or batch.upserted_edges or batch.renamed_canvas_title is not None:
        patch_data: dict[str, Any] = {
            "actor": "agent",
            "run_id": deps.run_id,
            "nodes": [serialize_node_for_sse(n) for n in batch.upserted_nodes.values()],
            "edges": [serialize_edge_for_sse(e) for e in batch.upserted_edges.values()],
        }
        if batch.renamed_canvas_title is not None:
            patch_data["canvas_title"] = batch.renamed_canvas_title
        delivered = (
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="canvas.patch",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data=patch_data,
                ),
            )
            and delivered
        )

    if batch.removed_node_ids or batch.removed_edge_ids:
        delivered = (
            await _safe_publish(
                deps.canvas_id,
                CanvasEvent(
                    type="canvas.remove",
                    canvas_id=deps.canvas_id,
                    run_id=deps.run_id or None,
                    thread_id=deps.thread_id,
                    data={
                        "actor": "agent",
                        "run_id": deps.run_id,
                        "node_ids": list(batch.removed_node_ids),
                        "edge_ids": list(batch.removed_edge_ids),
                    },
                ),
            )
            and delivered
        )

    if delivered and pending is not None:
        await acknowledge_sync(db, pending)
    for cfm in batch.new_confirmations:
        await _safe_publish(
            deps.canvas_id,
            CanvasEvent(
                type="agent.confirm.request",
                canvas_id=deps.canvas_id,
                run_id=deps.run_id or None,
                thread_id=deps.thread_id,
                data=cfm,
            ),
        )

    cursor_pos = None
    if batch.touched_node_ids:
        first_nd = by_id.get(batch.touched_node_ids[0])
        if first_nd is not None:
            cursor_pos = {"x": float(first_nd.position_x), "y": float(first_nd.position_y)}

    succeeded_count = 0
    failed_indices = []
    first_error = ""
    for op_i in range(len(executable_ops)):
        prefix = f"#{op_i + 1} "
        op_lines = [ln for ln in batch.results_lines if ln.startswith(prefix)]
        has_ok_line = any(ln.startswith(f"{prefix}已") or ln.startswith(f"{prefix}连线已存在") for ln in op_lines)
        err_lines = [ln for ln in op_lines if ("失败:" in ln or "拒绝:" in ln or "未知操作类型:" in ln)]
        if has_ok_line:
            succeeded_count += 1
        elif err_lines:
            failed_indices.append(op_i)
            if not first_error:
                first_error = err_lines[0]
    all_failed = succeeded_count == 0 and bool(failed_indices)
    return {
        "ok": not all_failed,
        **({"error": first_error} if all_failed else {}),
        "succeeded_count": succeeded_count,
        "failed_count": len(failed_indices),
        "failed_op_indices": failed_indices,
        "summary": compact_summary,
        "node_ids": batch.touched_node_ids,
        "cursor_pos": cursor_pos,
        "results_text": joined_result,
    }
