"""Changeset summarization, confirmed node deletion, and conflict-aware Run revert."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.ops.serializers import (
    _edge_snapshot,
    _node_snapshot,
    _parse_iso_utc_ts,
    _safe_int,
    _safe_publish,
    serialize_edge_for_sse,
    serialize_node_for_sse,
)
from app.agents.ops.spatial import _recompute_group_bounds
from app.core.events import CanvasEvent
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.models.task import AgentRun
from app.models.thread import Message


def summarize_changeset(changeset: list[dict[str, Any]]) -> dict[str, int]:
    counts = {
        "created": 0,
        "updated": 0,
        "deleted": 0,
        "connected": 0,
        "grouped": 0,
        "layout": 0,
        "generated": 0,
        "total": 0,
    }
    for entry in changeset:
        kind = str(entry.get("kind") or "")
        if kind == "create_node":
            counts["created"] += 1
        elif kind in (
            "update_node",
            "move_node",
            "set_version",
            "node_flag",
            "rename_canvas",
            "comment",
            "upsert_character_card",
        ):
            counts["updated"] += 1
        elif kind == "delete_node":
            counts["deleted"] += 1
        elif kind in ("create_edge", "delete_edge"):
            counts["connected"] += 1
        elif kind in ("create_group", "delete_group", "update_group"):
            counts["grouped"] += 1
        elif kind == "layout":
            counts["layout"] += 1
        elif kind == "generate":
            counts["generated"] += 1
        if kind:
            counts["total"] += 1
    return counts


async def execute_confirmed_delete(
    *,
    db: AsyncSession,
    run: AgentRun,
    request_id: str,
    approve: bool,
) -> dict[str, Any]:
    """Execute (or reject) a pending delete_nodes confirmation under row lock without an extra LLM turn."""
    import app.agents.canvas_ops as _ops_facade

    stmt = select(AgentRun).where(AgentRun.id == run.id).execution_options(populate_existing=True)
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    locked_run = (await db.scalar(stmt)) or run

    state = dict(locked_run.state or {})
    if state.get("reverted"):
        raise ValueError("该轮操作已撤销，无法再执行确认删除")
    confirmations: list[dict[str, Any]] = list(state.get("pending_confirmations") or [])
    target_cfm = next((c for c in confirmations if c.get("request_id") == request_id), None)
    if target_cfm is None:
        raise ValueError("未找到对应的确认请求")
    if target_cfm.get("status") != "pending":
        return {
            "request_id": request_id,
            "approved": target_cfm.get("status") == "approved",
            "deleted_node_ids": list(target_cfm.get("deleted_node_ids") or []),
        }

    deleted_node_ids: list[str] = []
    deleted_edge_ids: list[str] = []
    updated_groups: list[CanvasNode] = []

    if approve:
        changeset: list[dict[str, Any]] = list(state.get("changeset") or [])
        all_nodes = list(
            (
                await db.scalars(
                    select(CanvasNode)
                    .where(CanvasNode.canvas_id == locked_run.canvas_id)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        all_edges = list(
            (
                await db.scalars(
                    select(CanvasEdge)
                    .where(CanvasEdge.canvas_id == locked_run.canvas_id)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        by_id = {n.id: n for n in all_nodes}
        del_set = set(list(target_cfm.get("node_ids") or []))
        recorded_grp_before: set[str] = set()

        for nid in list(target_cfm.get("node_ids") or []):
            nd = by_id.get(nid)
            if nd is None:
                continue
            if dict(nd.config or {}).get("locked"):
                continue
            if nd.status in ("generating", "queued") or await _ops_facade.is_node_locked(nd.id):
                continue
            attached = [
                e for e in all_edges if e.source_node_id == nd.id or e.target_node_id == nd.id
            ]
            changeset.append(
                {
                    "kind": "delete_node",
                    "node_id": nd.id,
                    "title": nd.title,
                    "before": _node_snapshot(nd),
                    "before_edges": [_edge_snapshot(e) for e in attached],
                }
            )
            for e in attached:
                if e.id not in deleted_edge_ids:
                    deleted_edge_ids.append(e.id)
                    await db.delete(e)
            for g in all_nodes:
                if is_group_node(g) and g.id not in del_set:
                    gcfg = dict(g.config or {})
                    mids = list(gcfg.get("member_node_ids") or [])
                    if nd.id in mids:
                        if g.id not in recorded_grp_before:
                            recorded_grp_before.add(g.id)
                            changeset.append(
                                {
                                    "kind": "update_group",
                                    "node_id": g.id,
                                    "title": g.title,
                                    "before": _node_snapshot(g),
                                }
                            )
                        gcfg["member_node_ids"] = [m for m in mids if m != nd.id]
                        g.config = gcfg
                        flag_modified(g, "config")
                        if g not in updated_groups:
                            updated_groups.append(g)
            deleted_node_ids.append(nd.id)
            by_id.pop(nd.id, None)
            await db.delete(nd)

        for g in updated_groups:
            _recompute_group_bounds(g, by_id)

        target_cfm["status"] = "approved"
        target_cfm["deleted_node_ids"] = deleted_node_ids
        state["changeset"] = changeset
    else:
        target_cfm["status"] = "rejected"

    state["pending_confirmations"] = confirmations
    locked_run.state = state
    flag_modified(locked_run, "state")
    await db.commit()

    # Update post-commit timestamps on any group changeset entries added above
    if updated_groups and approve:
        changeset_after = list((locked_run.state or {}).get("changeset") or [])
        grp_map = {g.id: g for g in updated_groups}
        changed_ts = False
        for entry in reversed(changeset_after):
            gid = str(entry.get("node_id") or "")
            if (
                entry.get("kind") == "update_group"
                and gid in grp_map
                and not entry.get("after_updated_at")
            ):
                g = grp_map[gid]
                entry["after_updated_at"] = g.updated_at.isoformat() if g.updated_at else ""
                entry["after_version"] = int(g.version or 1)
                changed_ts = True
        if changed_ts:
            st2 = dict(locked_run.state or {})
            st2["changeset"] = changeset_after
            locked_run.state = st2
            flag_modified(locked_run, "state")
            await db.commit()

    if deleted_node_ids or deleted_edge_ids:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.remove",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "actor": "agent",
                    "run_id": locked_run.id,
                    "node_ids": deleted_node_ids,
                    "edge_ids": deleted_edge_ids,
                },
            ),
        )
    if updated_groups:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.patch",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "actor": "agent",
                    "run_id": locked_run.id,
                    "nodes": [serialize_node_for_sse(g) for g in updated_groups],
                    "edges": [],
                },
            ),
        )
    await _safe_publish(
        locked_run.canvas_id,
        CanvasEvent(
            type="agent.confirm.resolved",
            canvas_id=locked_run.canvas_id,
            run_id=locked_run.id,
            thread_id=locked_run.thread_id,
            data={
                "run_id": locked_run.id,
                "thread_id": locked_run.thread_id,
                "request_id": request_id,
                "approved": approve,
                "deleted_node_ids": deleted_node_ids,
            },
        ),
    )
    return {
        "request_id": request_id,
        "approved": approve,
        "deleted_node_ids": deleted_node_ids,
    }


async def revert_run_changeset(
    *,
    db: AsyncSession,
    run: AgentRun,
) -> dict[str, Any]:
    """Conflict-aware revert of an AgentRun's changeset under row lock & emit `run.reverted`."""
    stmt = select(AgentRun).where(AgentRun.id == run.id).execution_options(populate_existing=True)
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    locked_run = (await db.scalar(stmt)) or run

    if locked_run.status in ("planning", "running", "waiting_generation", "waiting_approval"):
        raise RuntimeError("当前任务仍在运行或等待确认中，请先点击停止后再撤销")

    state = dict(locked_run.state or {})
    if state.get("reverted"):
        return {"run_id": locked_run.id, "reverted": 0, "skipped": []}

    changeset: list[dict[str, Any]] = list(state.get("changeset") or [])
    if not changeset:
        return {"run_id": locked_run.id, "reverted": 0, "skipped": []}

    canvas = await db.scalar(
        select(Canvas).where(Canvas.id == locked_run.canvas_id).execution_options(populate_existing=True)
    )
    reverted_count = 0
    skipped: list[dict[str, str]] = []
    upserted_nodes: dict[str, CanvasNode] = {}
    upserted_edges: dict[str, CanvasEdge] = {}
    removed_node_ids: list[str] = []
    removed_edge_ids: list[str] = []

    # Pre-compute conflicted nodes ONCE upfront BEFORE any revert mutation triggers ORM `onupdate`!
    latest_expected: dict[str, tuple[int | None, float]] = {}
    for entry in changeset:
        nid = str(entry.get("node_id") or "")
        if nid and (entry.get("after_updated_at") or entry.get("after_version") is not None):
            latest_expected[nid] = (
                entry.get("after_version"),
                _parse_iso_utc_ts(entry.get("after_updated_at")),
            )
        elif entry.get("kind") == "layout":
            for pos in list(entry.get("before_positions") or []):
                lnid = str(pos.get("node_id") or "")
                if lnid and (pos.get("after_updated_at") or pos.get("after_version") is not None):
                    latest_expected[lnid] = (
                        pos.get("after_version"),
                        _parse_iso_utc_ts(pos.get("after_updated_at")),
                    )

    conflicted_node_ids: set[str] = set()
    skipped_recorded: set[str] = set()
    for nid, (expected_ver, expected_ts) in latest_expected.items():
        nd = await db.scalar(
            select(CanvasNode).where(CanvasNode.id == nid).execution_options(populate_existing=True)
        )
        if nd is None:
            continue
        is_conflict = False
        if expected_ver is not None and int(nd.version or 1) != int(expected_ver):
            is_conflict = True
        elif expected_ts > 0.0:
            cur_ts = _parse_iso_utc_ts(nd.updated_at)
            # 0.5s tolerance handles sub-second commit clock rounding while catching manual edits
            if cur_ts > (expected_ts + 0.5):
                is_conflict = True
        if is_conflict:
            conflicted_node_ids.add(nid)

    def _record_skip(nd: CanvasNode) -> None:
        if nd.id not in skipped_recorded:
            skipped_recorded.add(nd.id)
            skipped.append(
                {"node_id": nd.id, "title": nd.title or nd.id, "reason": "之后被手动修改过，已跳过"}
            )

    reverted_canvas_title: str | None = None
    reverted_comments: list[dict[str, Any]] | None = None

    for entry in reversed(changeset):
        kind = str(entry.get("kind") or "")

        if kind in ("create_node", "create_group"):
            nid = str(entry.get("node_id") or "")
            nd = await db.get(CanvasNode, nid) if nid else None
            if nd is None:
                continue
            if nd.id in conflicted_node_ids:
                _record_skip(nd)
                continue
            attached = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(
                            (CanvasEdge.source_node_id == nd.id)
                            | (CanvasEdge.target_node_id == nd.id)
                        )
                    )
                ).all()
            )
            for e in attached:
                if e.id not in removed_edge_ids:
                    removed_edge_ids.append(e.id)
                    upserted_edges.pop(e.id, None)
                    await db.delete(e)
            if kind == "create_node":
                rem_groups = list(
                    (
                        await db.scalars(
                            select(CanvasNode).where(CanvasNode.canvas_id == locked_run.canvas_id)
                        )
                    ).all()
                )
                for g in rem_groups:
                    if is_group_node(g) and g.id != nd.id and g.id not in removed_node_ids:
                        gcfg = dict(g.config or {})
                        mids = list(gcfg.get("member_node_ids") or [])
                        if nd.id in mids:
                            gcfg["member_node_ids"] = [m for m in mids if m != nd.id]
                            g.config = gcfg
                            flag_modified(g, "config")
                            upserted_nodes[g.id] = g
            removed_node_ids.append(nd.id)
            upserted_nodes.pop(nd.id, None)
            await db.delete(nd)
            reverted_count += 1

        elif kind in ("update_node", "move_node", "set_version", "node_flag", "update_group"):
            nid = str(entry.get("node_id") or "")
            before = dict(entry.get("before") or {})
            nd = await db.get(CanvasNode, nid) if nid else None
            if nd is None or not before:
                continue
            if nd.id in conflicted_node_ids:
                _record_skip(nd)
                continue
            if "title" in before and before["title"] is not None:
                nd.title = str(before["title"])
            nd.status = str(before.get("status") or nd.status)
            if before.get("position_x") is not None:
                nd.position_x = float(before["position_x"])
            if before.get("position_y") is not None:
                nd.position_y = float(before["position_y"])
            nd.width = before.get("width")
            nd.height = before.get("height")
            nd.config = dict(before.get("config") or {})
            nd.output = dict(before.get("output") or {})
            nd.summary = str(before.get("summary") or "")
            nd.version = int(before.get("version") or 1)
            flag_modified(nd, "config")
            flag_modified(nd, "output")
            upserted_nodes[nd.id] = nd
            reverted_count += 1

        elif kind == "generate":
            nid = str(entry.get("node_id") or "")
            prev_ver = entry.get("before_version")
            nd = await db.get(CanvasNode, nid) if nid else None
            if nd is None:
                continue
            if nd.id in conflicted_node_ids:
                _record_skip(nd)
                continue
            out = dict(nd.output or {})
            versions = list(out.get("versions") or [])
            if prev_ver is not None and int(prev_ver) > 0:
                chosen = next(
                    (v for v in versions if _safe_int(v.get("version"), 0) == int(prev_ver)),
                    None,
                )
                if chosen is not None:
                    for k in (
                        "url",
                        "thumbnail_url",
                        "text",
                        "mime_type",
                        "model_id",
                        "ratio",
                        "resolution",
                    ):
                        if k in chosen:
                            out[k] = chosen[k]
                    out["active_version"] = int(prev_ver)
                    out["error"] = None
                    nd.output = out
                    nd.version = int(prev_ver)
                    nd.status = "done"
                    flag_modified(nd, "output")
                    upserted_nodes[nd.id] = nd
                    reverted_count += 1
            elif entry.get("before_status") == "idle":
                nd.status = "idle"
                out["active_version"] = 0
                out.pop("url", None)
                out.pop("thumbnail_url", None)
                out.pop("text", None)
                out.pop("media_caption", None)
                out.pop("media_caption_url", None)
                nd.output = out
                nd.summary = ""
                flag_modified(nd, "output")
                upserted_nodes[nd.id] = nd
                reverted_count += 1

        elif kind in ("delete_node", "delete_group"):
            before = dict(entry.get("before") or {})
            nid = str(before.get("id") or "")
            if not nid:
                continue
            existing = await db.get(CanvasNode, nid)
            if existing is None:
                restored_cfg = dict(before.get("config") or {})
                if kind == "delete_group":
                    cur_nodes = list(
                        (
                            await db.scalars(
                                select(CanvasNode).where(
                                    CanvasNode.canvas_id == locked_run.canvas_id
                                )
                            )
                        ).all()
                    )
                    cur_by_id = {n.id: n for n in cur_nodes}
                    taken_ids: set[str] = set()
                    for g in cur_nodes:
                        if is_group_node(g):
                            taken_ids.update(list(dict(g.config or {}).get("member_node_ids") or []))
                    restored_cfg["member_node_ids"] = [
                        m
                        for m in list(restored_cfg.get("member_node_ids") or [])
                        if m in cur_by_id and m not in taken_ids
                    ]
                pos_x = (
                    float(before["position_x"])
                    if before.get("position_x") is not None
                    else 180.0
                )
                pos_y = (
                    float(before["position_y"])
                    if before.get("position_y") is not None
                    else 180.0
                )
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
                upserted_nodes[restored.id] = restored
                reverted_count += 1
            for be in list(entry.get("before_edges") or []):
                eid = str(be.get("id") or "")
                if eid and await db.get(CanvasEdge, eid) is None:
                    if await db.get(CanvasNode, be["source_node_id"]) and await db.get(
                        CanvasNode, be["target_node_id"]
                    ):
                        ed = CanvasEdge(
                            id=eid,
                            canvas_id=locked_run.canvas_id,
                            source_node_id=be["source_node_id"],
                            target_node_id=be["target_node_id"],
                            source_handle=be.get("source_handle"),
                            target_handle=be.get("target_handle"),
                            edge_meta=dict(be.get("edge_meta") or {}),
                        )
                        db.add(ed)
                        await db.flush()
                        upserted_edges[ed.id] = ed

        elif kind == "create_edge":
            eid = str(entry.get("edge_id") or "")
            ed = await db.get(CanvasEdge, eid) if eid else None
            if ed is not None:
                if ed.id not in removed_edge_ids:
                    removed_edge_ids.append(ed.id)
                upserted_edges.pop(ed.id, None)
                await db.delete(ed)
                reverted_count += 1

        elif kind == "delete_edge":
            be = dict(entry.get("before") or {})
            eid = str(be.get("id") or "")
            if eid and await db.get(CanvasEdge, eid) is None:
                if await db.get(CanvasNode, be["source_node_id"]) and await db.get(
                    CanvasNode, be["target_node_id"]
                ):
                    ed = CanvasEdge(
                        id=eid,
                        canvas_id=locked_run.canvas_id,
                        source_node_id=be["source_node_id"],
                        target_node_id=be["target_node_id"],
                        source_handle=be.get("source_handle"),
                        target_handle=be.get("target_handle"),
                        edge_meta=dict(be.get("edge_meta") or {}),
                    )
                    db.add(ed)
                    await db.flush()
                    upserted_edges[ed.id] = ed
                    reverted_count += 1

        elif kind == "layout":
            moved_back_any = False
            for pos in list(entry.get("before_positions") or []):
                nid = str(pos.get("node_id") or "")
                nd = await db.get(CanvasNode, nid) if nid else None
                if nd is None:
                    continue
                if nid in conflicted_node_ids:
                    _record_skip(nd)
                    continue
                if pos.get("x") is not None:
                    nd.position_x = float(pos["x"])
                if pos.get("y") is not None:
                    nd.position_y = float(pos["y"])
                upserted_nodes[nd.id] = nd
                moved_back_any = True
            if moved_back_any:
                reverted_count += 1

        elif kind == "rename_canvas" and canvas is not None:
            prev_title = str(entry.get("before_title") or "")
            expected_after = str(entry.get("after_title") or "")
            if prev_title and (not expected_after or canvas.title == expected_after):
                canvas.title = prev_title
                reverted_canvas_title = prev_title
                reverted_count += 1

        elif kind == "comment" and canvas is not None:
            cid = str(entry.get("comment_id") or "")
            c_settings = dict(canvas.settings or {})
            comments = [
                dict(c) for c in list(c_settings.get("comments") or []) if isinstance(c, dict)
            ]
            if entry.get("action") == "add":
                comments = [c for c in comments if c.get("id") != cid]
            elif entry.get("action") == "resolve":
                for c in comments:
                    if c.get("id") == cid:
                        c["resolved"] = False
            c_settings["comments"] = comments
            canvas.settings = c_settings
            flag_modified(canvas, "settings")
            reverted_comments = comments
            reverted_count += 1

        elif kind == "upsert_character_card":
            before_cards = list(entry.get("before_cards") or [])
            if entry.get("scope") == "folder" and entry.get("folder_id"):
                fld = await db.get(CanvasFolder, str(entry["folder_id"]))
                if fld is not None:
                    f_settings = dict(fld.settings or {})
                    f_settings["character_cards"] = before_cards
                    fld.settings = f_settings
                    flag_modified(fld, "settings")
                    reverted_count += 1
            elif canvas is not None:
                c_settings = dict(canvas.settings or {})
                c_settings["character_cards"] = before_cards
                canvas.settings = c_settings
                flag_modified(canvas, "settings")
                reverted_count += 1

    state["reverted"] = True
    locked_run.state = state
    flag_modified(locked_run, "state")

    # Persist `reverted: True` on assistant Message(s) belonging to this Run
    if locked_run.thread_id:
        thread_msgs = list(
            (
                await db.scalars(
                    select(Message).where(
                        Message.thread_id == locked_run.thread_id,
                        Message.sender_role == "assistant",
                    )
                )
            ).all()
        )
        for tm in thread_msgs:
            mmeta = dict(tm.metadata_json or {})
            if mmeta.get("run_id") == locked_run.id:
                mmeta["reverted"] = True
                tm.metadata_json = mmeta
                flag_modified(tm, "metadata_json")

    await db.commit()

    if reverted_comments is not None:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.comments.updated",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={"items": reverted_comments},
            ),
        )

    if upserted_nodes or upserted_edges or reverted_canvas_title is not None:
        patch_data: dict[str, Any] = {
            "actor": "agent",
            "run_id": locked_run.id,
            "nodes": [serialize_node_for_sse(n) for n in upserted_nodes.values()],
            "edges": [serialize_edge_for_sse(e) for e in upserted_edges.values()],
        }
        if reverted_canvas_title is not None:
            patch_data["canvas_title"] = reverted_canvas_title
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.patch",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data=patch_data,
            ),
        )
    if removed_node_ids or removed_edge_ids:
        await _safe_publish(
            locked_run.canvas_id,
            CanvasEvent(
                type="canvas.remove",
                canvas_id=locked_run.canvas_id,
                run_id=locked_run.id,
                thread_id=locked_run.thread_id,
                data={
                    "actor": "agent",
                    "run_id": locked_run.id,
                    "node_ids": removed_node_ids,
                    "edge_ids": removed_edge_ids,
                },
            ),
        )
    await _safe_publish(
        locked_run.canvas_id,
        CanvasEvent(
            type="run.reverted",
            canvas_id=locked_run.canvas_id,
            run_id=locked_run.id,
            thread_id=locked_run.thread_id,
            data={
                "run_id": locked_run.id,
                "thread_id": locked_run.thread_id,
                "reverted": reverted_count,
                "skipped": skipped,
            },
        ),
    )
    return {"run_id": locked_run.id, "reverted": reverted_count, "skipped": skipped}
