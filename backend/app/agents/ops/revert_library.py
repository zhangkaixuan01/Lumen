"""Undo library changes with the original actor and storage checks."""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.ops.revert_plan import RevertBatch
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.library import WorkflowTemplate
from app.models.team import Team
from app.models.user import User
from app.services.canvas_access import has_canvas_access, is_team_member_or_owner
from app.services.library_ops import (
    _sqlite_json_text_match_clause,
    ensure_user_asset_folder,
    get_user_team_ids,
    is_asset_owner,
    is_team_asset_visible,
    normalize_template_tags,
    resolve_asset_team_id,
)


def _asset_folder_pref_key(space_type: str, team_id: str | None = None) -> str:
    eff_space = space_type if space_type in ("personal", "team") else "personal"
    clean_tid = str(team_id or "").strip()
    if eff_space == "team" and clean_tid:
        return f"team:{clean_tid}"
    return eff_space


async def _cleanup_created_folder_if_empty(
    db: AsyncSession,
    *,
    user_id: str,
    folder_name: str,
    space_type: str,
    is_pg: bool,
    team_id: str | None = None,
) -> bool:
    """Remove `folder_name` from `User.preferences['asset_folders'][key]` when no active asset uses it."""
    clean = str(folder_name or "").strip()
    uid = str(user_id or "").strip()
    if not clean or not uid:
        return False
    eff_space = space_type if space_type in ("personal", "team") else "personal"
    clean_tid = str(team_id or "").strip() or None
    pref_key = _asset_folder_pref_key(eff_space, clean_tid)

    user_stmt = select(User).where(User.id == uid).execution_options(populate_existing=True)
    if is_pg:
        user_stmt = user_stmt.with_for_update()
    user = await db.scalar(user_stmt)
    if user is None:
        return False

    prefs = dict(user.preferences or {})
    by_space = dict(prefs.get("asset_folders") or {})
    target_key = pref_key
    existing_folders = list(by_space.get(target_key) or [])
    if clean not in existing_folders and target_key != eff_space:
        legacy_folders = list(by_space.get(eff_space) or [])
        if clean in legacy_folders:
            target_key = eff_space
            existing_folders = legacy_folders
    if clean not in existing_folders:
        return False

    # Check whether any non-deleted visible/owned asset still references this folder in `eff_space`
    accessible_tids = await get_user_team_ids(db, uid) if eff_space == "team" else set()
    effective_tids = (
        ({clean_tid} if clean_tid in accessible_tids else set())
        if (eff_space == "team" and clean_tid)
        else accessible_tids
    )
    canvas_cache: dict[str, Canvas | None] = {}

    stmt = select(Asset)
    if is_pg:
        stmt = stmt.where(Asset.meta.op("->>")("folder") == clean)
        if eff_space == "team":
            stmt = stmt.where(Asset.meta.op("->>")("space_type") == "team")
        else:
            stmt = stmt.where(
                or_(
                    Asset.meta.op("->>")("space_type").is_(None),
                    Asset.meta.op("->>")("space_type") == "personal",
                )
            )
    else:
        stmt = stmt.where(_sqlite_json_text_match_clause(Asset.meta, clean))
        if eff_space == "team":
            stmt = stmt.where(cast(Asset.meta, String).contains('"team"'))

    owned_canvas_ids = set((await db.scalars(select(Canvas.id).where(Canvas.user_id == uid))).all())
    user_meta_clause = Asset.meta.op("->>")("user_id") == uid if is_pg else cast(Asset.meta, String).contains(uid)
    if eff_space == "team":
        team_canvas_ids: set[str] = set()
        if effective_tids:
            team_canvas_ids = set(
                (
                    await db.scalars(
                        select(Canvas.id).where(
                            Canvas.space_type == "team",
                            Canvas.team_id.in_(effective_tids),
                        )
                    )
                ).all()
            )
        tenant_clauses: list[Any] = [user_meta_clause]
        all_cand_cids = team_canvas_ids | owned_canvas_ids
        if all_cand_cids:
            tenant_clauses.append(Asset.canvas_id.in_(all_cand_cids))
        if effective_tids:
            if is_pg:
                tenant_clauses.append(Asset.meta.op("->>")("team_id").in_(list(effective_tids)))
            elif len(effective_tids) <= 40:
                tenant_clauses.extend(cast(Asset.meta, String).contains(tid) for tid in effective_tids)
        if is_pg or len(effective_tids) <= 40:
            stmt = stmt.where(or_(*tenant_clauses))
    else:
        if owned_canvas_ids:
            stmt = stmt.where(or_(Asset.canvas_id.in_(owned_canvas_ids), user_meta_clause))
        else:
            stmt = stmt.where(user_meta_clause)

    rows = (await db.scalars(stmt.limit(500))).all()
    for ast in rows:
        m = dict(ast.meta or {})
        if m.get("deleted_from_library"):
            continue
        item_space = str(m.get("space_type") or "personal")
        if item_space != eff_space or str(m.get("folder") or "") != clean:
            continue
        if eff_space == "team" and clean_tid:
            resolved_tid = await resolve_asset_team_id(db, ast, m, canvas_cache=canvas_cache)
            if resolved_tid is not None and resolved_tid != clean_tid:
                continue
        if await is_asset_owner(db, ast, m, uid, canvas_cache=canvas_cache):
            return False
        if eff_space == "team" and await is_team_asset_visible(
            db,
            ast,
            m,
            accessible_tids=effective_tids,
            canvas_cache=canvas_cache,
        ):
            return False

    by_space[target_key] = [f for f in existing_folders if f != clean]
    prefs["asset_folders"] = by_space
    user.preferences = prefs
    flag_modified(user, "preferences")
    return True


async def undo_template(batch: RevertBatch, kind: str, entry: dict[str, Any]) -> None:
    db = batch.db
    locked_run = batch.run
    canvas = batch.canvas
    clean_actor = batch.actor
    run_uid_rev = batch.owner
    is_foreign_actor = batch.foreign_actor
    if kind == "save_template":
        tpl_id = str(entry.get("template_id") or "")
        tpl = await db.get(WorkflowTemplate, tpl_id) if tpl_id else None
        if tpl is not None:
            tpl_foreign = is_foreign_actor or bool(clean_actor and tpl.user_id and clean_actor != tpl.user_id)
            if tpl_foreign and tpl.space_type != "team":
                skip_key = f"template:{tpl.id}"
                if skip_key not in batch.skipped_recorded:
                    batch.skipped_recorded.add(skip_key)
                    batch.skipped.append(
                        {
                            "node_id": skip_key,
                            "title": "发起人个人模板",
                            "reason": "仅发起人本人可撤销个人模板变更，已跳过",
                        }
                    )
                batch.has_actor_skipped = True
                return
            src_cid = str((tpl.graph_data or {}).get("source_canvas_id") or "")
            owns_tpl = (
                src_cid == locked_run.canvas_id
                or (canvas is not None and canvas.user_id and tpl.user_id == canvas.user_id)
                or (run_uid_rev and tpl.user_id == run_uid_rev)
                or tpl.user_id is None
            )
            if owns_tpl:
                batch.reverted_template_spaces.add("team" if tpl.space_type == "team" else "personal")
                await db.delete(tpl)
                batch.reverted_library_templates = True
                batch.reverted_count += 1

    elif kind == "update_template":
        tpl_id = str(entry.get("template_id") or "").strip()
        before_tpl = entry.get("before_template")
        has_before_tags = "before_tags" in entry
        tpl = await db.get(WorkflowTemplate, tpl_id) if tpl_id else None
        if tpl is None or (not isinstance(before_tpl, dict) and not has_before_tags):
            return
        if is_foreign_actor or bool(clean_actor and tpl.user_id and clean_actor != tpl.user_id):
            skip_key = f"template:{tpl.id}"
            if skip_key not in batch.skipped_recorded:
                batch.skipped_recorded.add(skip_key)
                batch.skipped.append(
                    {
                        "node_id": skip_key,
                        "title": "发起人模板",
                        "reason": "仅发起人本人可撤销模板修改，已跳过",
                    }
                )
            batch.has_actor_skipped = True
            return
        if tpl.id in batch.conflicts.templates:
            skip_key = f"template:{tpl.id}"
            if skip_key not in batch.skipped_recorded:
                batch.skipped_recorded.add(skip_key)
                batch.skipped.append(
                    {
                        "node_id": skip_key,
                        "title": tpl.name or tpl.id,
                        "reason": "之后被手动修改过，已跳过",
                    }
                )
            return
        batch.reverted_template_spaces.add("team" if tpl.space_type == "team" else "personal")
        if isinstance(before_tpl, dict):
            tpl.name = str(before_tpl.get("name") or tpl.name)
            tpl.description = str(before_tpl.get("description") or "")
            tpl.space_type = str(before_tpl.get("space_type") or tpl.space_type)
            tpl.cover_url = before_tpl.get("cover_url")
            next_gdata = (
                copy.deepcopy(dict(before_tpl.get("graph_data") or {}))
                if "graph_data" in before_tpl
                else copy.deepcopy(dict(tpl.graph_data or {}))
            )
        else:
            next_gdata = copy.deepcopy(dict(tpl.graph_data or {}))
        if has_before_tags:
            raw_before_tags = entry.get("before_tags")
            if raw_before_tags is None:
                next_gdata.pop("tags", None)
            else:
                next_gdata["tags"] = normalize_template_tags(raw_before_tags)
        tpl.graph_data = next_gdata
        flag_modified(tpl, "graph_data")
        batch.reverted_template_spaces.add("team" if tpl.space_type == "team" else "personal")
        batch.reverted_library_templates = True
        batch.reverted_count += 1

    elif kind == "delete_template":
        before_tpl = entry.get("before_template")
        tpl_id = str(
            (before_tpl.get("id") if isinstance(before_tpl, dict) else None) or entry.get("template_id") or ""
        ).strip()
        if not tpl_id or not isinstance(before_tpl, dict):
            return
        before_tpl_uid = str(before_tpl.get("user_id") or "").strip()
        if is_foreign_actor or bool(clean_actor and before_tpl_uid and clean_actor != before_tpl_uid):
            skip_key = f"template:{tpl_id}"
            if skip_key not in batch.skipped_recorded:
                batch.skipped_recorded.add(skip_key)
                batch.skipped.append(
                    {
                        "node_id": skip_key,
                        "title": "发起人模板",
                        "reason": "仅发起人本人可撤销模板删除，已跳过",
                    }
                )
            batch.has_actor_skipped = True
            return
        if await db.get(WorkflowTemplate, tpl_id) is None:
            restored_sp = str(before_tpl.get("space_type") or "personal")
            restored_tpl = WorkflowTemplate(
                id=tpl_id,
                user_id=before_tpl.get("user_id"),
                space_type=restored_sp,
                name=str(before_tpl.get("name") or "未命名模板"),
                description=str(before_tpl.get("description") or ""),
                cover_url=before_tpl.get("cover_url"),
                graph_data=copy.deepcopy(dict(before_tpl.get("graph_data") or {})),
            )
            db.add(restored_tpl)
            await db.flush()
            batch.reverted_template_spaces.add("team" if restored_sp == "team" else "personal")
            batch.reverted_library_templates = True
            batch.reverted_count += 1


async def undo_asset(batch: RevertBatch, kind: str, entry: dict[str, Any]) -> None:
    db = batch.db
    locked_run = batch.run
    canvas = batch.canvas
    clean_actor = batch.actor
    run_uid_rev = batch.owner
    is_foreign_actor = batch.foreign_actor
    is_pg = batch.is_pg

    def _is_asset_referenced_by_node_output(
        ast_obj: Asset,
        nd_obj: CanvasNode | None,
        *,
        check_object_key: bool = True,
    ) -> bool:
        if nd_obj is None or nd_obj.id in batch.removed_node_ids or nd_obj in db.deleted:
            return False
        out_d = dict(nd_obj.output or {})
        aid_s = str(ast_obj.id or "").strip()
        okey_s = str(ast_obj.object_key or "").strip() if check_object_key else ""
        if aid_s and str(out_d.get("asset_id") or "").strip() == aid_s:
            return True
        if okey_s and str(out_d.get("object_key") or "").strip() == okey_s:
            return True
        for ver_item in list(out_d.get("versions") or []):
            if not isinstance(ver_item, dict):
                continue
            if aid_s and str(ver_item.get("asset_id") or "").strip() == aid_s:
                return True
            if okey_s and str(ver_item.get("object_key") or "").strip() == okey_s:
                return True
        return False

    if kind == "create_asset":
        linked_nid = str(entry.get("linked_node_id") or "").strip()
        if linked_nid and (
            linked_nid in batch.conflicts.nodes
            or linked_nid in batch.conflicts.timelines
            or linked_nid in batch.conflicts.skipped_creations
        ):
            return
        ast_id = str(entry.get("asset_id") or "").strip()
        ast = await db.get(Asset, ast_id) if ast_id else None
        if ast is not None:
            if linked_nid and linked_nid not in batch.removed_node_ids:
                live_linked_nd = await db.get(CanvasNode, linked_nid)
                if _is_asset_referenced_by_node_output(ast, live_linked_nd, check_object_key=True):
                    return
            elif not linked_nid and batch.conflicts.skipped_creations:
                still_ref_skipped = False
                for snid in batch.conflicts.skipped_creations:
                    if snid not in batch.removed_node_ids:
                        s_nd = await db.get(CanvasNode, snid)
                        if _is_asset_referenced_by_node_output(ast, s_nd, check_object_key=False):
                            still_ref_skipped = True
                            break
                if still_ref_skipped:
                    return
            ast_meta_c = dict(ast.meta or {})
            ast_uid = str(ast_meta_c.get("user_id") or "").strip()
            ast_foreign = is_foreign_actor or bool(clean_actor and ast_uid and clean_actor != ast_uid)
            is_personal_or_detached_lib = not linked_nid and (
                str(ast_meta_c.get("space_type") or "personal") != "team" or ast.canvas_id != locked_run.canvas_id
            )
            if ast_foreign and is_personal_or_detached_lib:
                skip_key = f"asset:{ast.id}"
                if skip_key not in batch.skipped_recorded:
                    batch.skipped_recorded.add(skip_key)
                    batch.skipped.append(
                        {
                            "node_id": skip_key,
                            "title": "发起人个人素材",
                            "reason": "仅发起人本人可撤销个人素材库变更，已跳过",
                        }
                    )
                batch.has_actor_skipped = True
                return
            owns_ast = (
                ast.canvas_id == locked_run.canvas_id
                or (run_uid_rev and ast_uid == run_uid_rev)
                or (canvas is not None and canvas.user_id and ast_uid == canvas.user_id)
            )
            if owns_ast:
                ast_sp_c = "team" if str(ast_meta_c.get("space_type") or "personal") == "team" else "personal"
                if entry.get("created_storage_object"):
                    if ast.object_key and not str(ast.object_key).startswith("node/"):
                        batch.pending_storage_deletes.append(str(ast.object_key))
                    for extra_key in list(entry.get("created_object_keys") or []):
                        ek = str(extra_key or "").strip()
                        if ek and not ek.startswith("node/"):
                            batch.pending_storage_deletes.append(ek)
                await db.delete(ast)
                await db.flush()
                if not ast_foreign and entry.get("created_folder") and entry.get("folder_name"):
                    fld_sp_c = str(entry.get("folder_space_type") or "personal")
                    fld_tid_c = str(entry.get("team_id") or ast_meta_c.get("team_id") or "").strip() or None
                    await _cleanup_created_folder_if_empty(
                        db,
                        user_id=ast_uid or run_uid_rev,
                        folder_name=str(entry.get("folder_name") or ""),
                        space_type=fld_sp_c,
                        is_pg=is_pg,
                        team_id=fld_tid_c,
                    )
                    batch.reverted_asset_spaces.add("team" if fld_sp_c == "team" else "personal")
                batch.reverted_asset_spaces.add(ast_sp_c)
                batch.reverted_library_assets = True
                batch.reverted_count += 1

    elif kind == "update_asset":
        ast_id = str(entry.get("asset_id") or "").strip()
        ast = await db.get(Asset, ast_id) if ast_id else None
        if ast is None:
            return
        cur_ast_meta = dict(ast.meta or {})
        ast_uid_upd = str(cur_ast_meta.get("user_id") or "").strip()
        if is_foreign_actor or bool(clean_actor and ast_uid_upd and clean_actor != ast_uid_upd):
            skip_key = f"asset:{ast.id}"
            if skip_key not in batch.skipped_recorded:
                batch.skipped_recorded.add(skip_key)
                batch.skipped.append(
                    {
                        "node_id": skip_key,
                        "title": "发起人素材",
                        "reason": "仅发起人本人可撤销素材修改，已跳过",
                    }
                )
            batch.has_actor_skipped = True
            return
        if ast.id in batch.conflicts.assets:
            skip_key = f"asset:{ast.id}"
            if skip_key not in batch.skipped_recorded:
                batch.skipped_recorded.add(skip_key)
                batch.skipped.append(
                    {
                        "node_id": skip_key,
                        "title": str(cur_ast_meta.get("title") or ast.id),
                        "reason": "之后被手动修改过，已跳过",
                    }
                )
            return
        eff_uid_upd = clean_actor or ast_uid_upd or run_uid_rev
        before_meta = entry.get("before_meta")
        restored_meta = copy.deepcopy(before_meta) if isinstance(before_meta, dict) else None
        revoked_team_upd = False
        if restored_meta is not None and str(restored_meta.get("space_type") or "personal") == "team":
            before_tid = str(restored_meta.get("team_id") or "").strip() or None
            if before_tid:
                still_in_team = (
                    await is_team_member_or_owner(db, before_tid, eff_uid_upd)
                    if eff_uid_upd
                    else (await db.get(Team, before_tid)) is not None
                )
                if not still_in_team:
                    restored_meta["space_type"] = "personal"
                    restored_meta.pop("team_id", None)
                    revoked_team_upd = True
        if "before_canvas_id" in entry:
            before_cid = str(entry.get("before_canvas_id") or "").strip() or None
            if revoked_team_upd or not before_cid:
                ast.canvas_id = None
            else:
                before_cvs = await db.get(Canvas, before_cid)
                if before_cvs is not None and (not eff_uid_upd or await has_canvas_access(db, before_cvs, eff_uid_upd)):
                    ast.canvas_id = before_cvs.id
                else:
                    ast.canvas_id = None
                    if (
                        restored_meta is not None
                        and str(restored_meta.get("space_type") or "personal") == "team"
                        and not restored_meta.get("team_id")
                        and (before_cvs is None or before_cvs.space_type == "team")
                    ):
                        restored_meta["space_type"] = "personal"
        elif revoked_team_upd:
            ast.canvas_id = None
        elif ast.canvas_id:
            cur_cvs_upd = await db.get(Canvas, ast.canvas_id)
            if cur_cvs_upd is None or (eff_uid_upd and not await has_canvas_access(db, cur_cvs_upd, eff_uid_upd)):
                ast.canvas_id = None
        if restored_meta is not None:
            ast.meta = restored_meta
            flag_modified(ast, "meta")
        await db.flush()
        if entry.get("created_folder") and entry.get("folder_name"):
            uid_for_fld = (
                str(before_meta.get("user_id") or "").strip() if isinstance(before_meta, dict) else ""
            ) or run_uid_rev
            fld_sp_u = str(entry.get("folder_space_type") or "personal")
            fld_tid_u = str(entry.get("team_id") or cur_ast_meta.get("team_id") or "").strip() or None
            await _cleanup_created_folder_if_empty(
                db,
                user_id=uid_for_fld,
                folder_name=str(entry.get("folder_name") or ""),
                space_type=fld_sp_u,
                is_pg=is_pg,
                team_id=fld_tid_u,
            )
            batch.reverted_asset_spaces.add("team" if fld_sp_u == "team" else "personal")
        batch.reverted_asset_spaces.add(
            "team" if str(cur_ast_meta.get("space_type") or "personal").strip().lower() == "team" else "personal"
        )
        if restored_meta is not None:
            batch.reverted_asset_spaces.add(
                "team" if str(restored_meta.get("space_type") or "personal").strip().lower() == "team" else "personal"
            )
        batch.reverted_library_assets = True
        batch.reverted_count += 1

    elif kind == "delete_asset":
        ast_id = str(entry.get("asset_id") or "").strip()
        ast = await db.get(Asset, ast_id) if ast_id else None
        if ast is None:
            return
        cur_del_meta = dict(ast.meta or {})
        ast_uid_del = str(cur_del_meta.get("user_id") or "").strip()
        if is_foreign_actor or bool(clean_actor and ast_uid_del and clean_actor != ast_uid_del):
            skip_key = f"asset:{ast.id}"
            if skip_key not in batch.skipped_recorded:
                batch.skipped_recorded.add(skip_key)
                batch.skipped.append(
                    {
                        "node_id": skip_key,
                        "title": "发起人素材",
                        "reason": "仅发起人本人可撤销素材删除，已跳过",
                    }
                )
            batch.has_actor_skipped = True
            return
        if ast.id in batch.conflicts.assets:
            skip_key = f"asset:{ast.id}"
            if skip_key not in batch.skipped_recorded:
                batch.skipped_recorded.add(skip_key)
                batch.skipped.append(
                    {
                        "node_id": skip_key,
                        "title": str(cur_del_meta.get("title") or ast.id),
                        "reason": "之后被手动修改过，已跳过",
                    }
                )
            return
        eff_uid_del = clean_actor or ast_uid_del or run_uid_rev
        before_meta = entry.get("before_meta")
        if isinstance(before_meta, dict):
            restored_del_meta = copy.deepcopy(before_meta)
            revoked_team_del = False
            if str(restored_del_meta.get("space_type") or "personal") == "team":
                before_tid_d = str(restored_del_meta.get("team_id") or "").strip() or None
                if before_tid_d:
                    still_in_team_d = (
                        await is_team_member_or_owner(db, before_tid_d, eff_uid_del)
                        if eff_uid_del
                        else (await db.get(Team, before_tid_d)) is not None
                    )
                    if not still_in_team_d:
                        restored_del_meta["space_type"] = "personal"
                        restored_del_meta.pop("team_id", None)
                        revoked_team_del = True
            if "before_canvas_id" in entry:
                before_cid_d = str(entry.get("before_canvas_id") or "").strip() or None
                if revoked_team_del or not before_cid_d:
                    ast.canvas_id = None
                else:
                    before_cvs_d = await db.get(Canvas, before_cid_d)
                    if before_cvs_d is not None and (
                        not eff_uid_del or await has_canvas_access(db, before_cvs_d, eff_uid_del)
                    ):
                        ast.canvas_id = before_cvs_d.id
                    else:
                        ast.canvas_id = None
                        if (
                            str(restored_del_meta.get("space_type") or "personal") == "team"
                            and not restored_del_meta.get("team_id")
                            and (before_cvs_d is None or before_cvs_d.space_type == "team")
                        ):
                            restored_del_meta["space_type"] = "personal"
            elif revoked_team_del:
                ast.canvas_id = None
            elif ast.canvas_id:
                cur_cvs_d = await db.get(Canvas, ast.canvas_id)
                if cur_cvs_d is None or (eff_uid_del and not await has_canvas_access(db, cur_cvs_d, eff_uid_del)):
                    ast.canvas_id = None
                    if str(restored_del_meta.get("space_type") or "personal") == "team" and not restored_del_meta.get(
                        "team_id"
                    ):
                        restored_del_meta["space_type"] = "personal"
            ast.meta = restored_del_meta
            flag_modified(ast, "meta")
            await db.flush()
            batch.reverted_asset_spaces.add(
                "team" if str(restored_del_meta.get("space_type") or "personal") == "team" else "personal"
            )
            batch.reverted_library_assets = True
            batch.reverted_count += 1


async def undo_asset_folder(batch: RevertBatch, kind: str, entry: dict[str, Any]) -> None:
    db = batch.db
    clean_actor = batch.actor
    run_uid_rev = batch.owner
    is_foreign_actor = batch.foreign_actor
    is_pg = batch.is_pg
    if kind == "manage_asset_folder":
        action_f = str(entry.get("action") or "").strip().lower()
        uid_f = str(entry.get("user_id") or run_uid_rev or "").strip()
        folder_name_f = str(entry.get("folder_name") or "").strip()
        raw_sp_f = str(entry.get("space_type") or "personal").strip().lower()
        eff_sp_f = raw_sp_f if raw_sp_f in ("personal", "team") else "personal"
        if is_foreign_actor or bool(clean_actor and uid_f and clean_actor != uid_f):
            skip_key = f"folder:{eff_sp_f}"
            if skip_key not in batch.skipped_recorded:
                batch.skipped_recorded.add(skip_key)
                batch.skipped.append(
                    {
                        "node_id": skip_key,
                        "title": "发起人素材目录",
                        "reason": "仅发起人本人可撤销素材目录变更，已跳过",
                    }
                )
            batch.has_actor_skipped = True
            return
        tid_f = str(entry.get("team_id") or "").strip() or None
        if action_f == "create":
            if entry.get("created_new", True) and uid_f and folder_name_f:
                removed_empty = await _cleanup_created_folder_if_empty(
                    db,
                    user_id=uid_f,
                    folder_name=folder_name_f,
                    space_type=eff_sp_f,
                    is_pg=is_pg,
                    team_id=tid_f,
                )
                if removed_empty:
                    batch.reverted_asset_spaces.add(eff_sp_f)
                    batch.reverted_library_assets = True
                    batch.reverted_count += 1
        elif action_f == "delete" and folder_name_f:
            restored_folder_any = False
            if entry.get("had_pref_entry") and uid_f:
                import inspect as _inspect

                ensure_params = _inspect.signature(ensure_user_asset_folder).parameters
                if "team_id" in ensure_params:
                    try:
                        _, created_back = await ensure_user_asset_folder(
                            db,
                            uid_f,
                            folder_name_f,
                            space_type=eff_sp_f,
                            team_id=tid_f,
                            commit=False,
                        )
                        if created_back:
                            restored_folder_any = True
                    except ValueError:
                        pass
                else:
                    u_stmt = select(User).where(User.id == uid_f).execution_options(populate_existing=True)
                    if is_pg:
                        u_stmt = u_stmt.with_for_update()
                    u_row = await db.scalar(u_stmt)
                    if u_row is not None:
                        prefs = dict(u_row.preferences or {})
                        by_space = dict(prefs.get("asset_folders") or {})
                        pref_key = _asset_folder_pref_key(eff_sp_f, tid_f)
                        cur_f = list(by_space.get(pref_key) or [])
                        if folder_name_f not in cur_f:
                            cur_f.append(folder_name_f)
                            by_space[pref_key] = cur_f
                            prefs["asset_folders"] = by_space
                            u_row.preferences = prefs
                            flag_modified(u_row, "preferences")
                            restored_folder_any = True
            for aff_aid in list(entry.get("affected_asset_ids") or []):
                aff_ast = await db.get(Asset, str(aff_aid))
                if aff_ast is not None:
                    ameta = dict(aff_ast.meta or {})
                    if aff_ast.id in batch.conflicts.assets:
                        skip_key = f"asset:{aff_ast.id}"
                        if skip_key not in batch.skipped_recorded:
                            batch.skipped_recorded.add(skip_key)
                            batch.skipped.append(
                                {
                                    "node_id": skip_key,
                                    "title": str(ameta.get("title") or aff_ast.id),
                                    "reason": "之后被手动修改过，已跳过",
                                }
                            )
                        continue
                    if (
                        ameta.get("folder") is None
                        and str(ameta.get("space_type") or "personal") == eff_sp_f
                        and not ameta.get("deleted_from_library")
                    ):
                        ameta["folder"] = folder_name_f
                        aff_ast.meta = ameta
                        flag_modified(aff_ast, "meta")
                        restored_folder_any = True
            if restored_folder_any or entry.get("had_pref_entry"):
                batch.reverted_asset_spaces.add(eff_sp_f)
                batch.reverted_library_assets = True
                batch.reverted_count += 1
