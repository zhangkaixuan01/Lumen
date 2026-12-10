"""Canvas Node, Edge, and Thread CRUD endpoints under `/canvases`."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.ops.serializers import normalize_edge_slot, normalize_node_model_spec
from app.api.deps import can_manage_canvas, get_editable_canvas
from app.core.database import get_db
from app.core.events import CanvasEvent
from app.core.redis import set_run_cancelled
from app.core.security import get_current_user
from app.models.base import generate_id
from app.models.canvas import CanvasEdge, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Thread
from app.models.user import User
from app.schemas.canvas import (
    EdgeCreate,
    EdgeRead,
    EdgeUpdate,
    NodeCreate,
    NodeRead,
    NodeUpdate,
    ThreadCreate,
    ThreadRead,
    ThreadUpdate,
)

router = APIRouter(prefix="/canvases", tags=["canvas-elements"])


@router.post("/{canvas_id}/threads", response_model=ThreadRead, status_code=status.HTTP_201_CREATED)
async def create_canvas_thread(
    canvas_id: str,
    payload: ThreadCreate | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ThreadRead:
    """Create a new general conversation thread inside the active canvas."""
    canvas = await get_editable_canvas(db, canvas_id, current_user.id)

    custom_title = (payload.title or "").strip() if payload else ""
    if custom_title:
        resolved_title = custom_title
    else:
        existing_titles = set(
            (
                await db.scalars(
                    select(Thread.title).where(
                        Thread.canvas_id == canvas_id, Thread.role == "general"
                    )
                )
            ).all()
        )
        if "新对话" not in existing_titles:
            resolved_title = "新对话"
        else:
            idx = 2
            while f"新对话 {idx}" in existing_titles:
                idx += 1
            resolved_title = f"新对话 {idx}"

    new_thread = Thread(
        canvas_id=canvas_id,
        role="general",
        title=resolved_title,
    )
    db.add(new_thread)
    canvas.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(new_thread)
    return ThreadRead.model_validate(new_thread)


@router.patch("/{canvas_id}/threads/{thread_id}", response_model=ThreadRead)
async def update_canvas_thread(
    canvas_id: str,
    thread_id: str,
    payload: ThreadUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ThreadRead:
    """Rename a conversation thread inside a canvas."""
    canvas = await get_editable_canvas(db, canvas_id, current_user.id)

    thread = await db.get(Thread, thread_id)
    if thread is None or thread.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="会话不存在")

    clean_title = payload.title.strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="会话名称不能为空")

    thread.title = clean_title
    canvas.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(thread)
    return ThreadRead.model_validate(thread)


@router.delete("/{canvas_id}/threads/{thread_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_canvas_thread(
    canvas_id: str,
    thread_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete a non-reception conversation thread inside a canvas."""
    import app.api.v1.canvases as _canvases_api

    canvas = await get_editable_canvas(db, canvas_id, current_user.id)

    thread = await db.get(Thread, thread_id)
    if thread is None or thread.canvas_id != canvas_id:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    if thread.role == "reception_desk":
        raise HTTPException(status_code=400, detail="默认主对话不可删除")

    active_runs = list(
        (
            await db.scalars(
                select(AgentRun).where(
                    AgentRun.thread_id == thread_id,
                    AgentRun.status.in_(
                        ("planning", "running", "waiting_generation", "waiting_approval")
                    ),
                )
            )
        ).all()
    )
    if active_runs:
        has_foreign_run = any(
            ((ar.state or {}).get("run_config") or {}).get("requester_user_id")
            not in (None, "", current_user.id)
            for ar in active_runs
        )
        if has_foreign_run and not await can_manage_canvas(db, canvas, current_user.id):
            raise HTTPException(
                status_code=409,
                detail="当前对话有其他协作者的任务正在执行中，无法删除",
            )
    node_status_events: list[CanvasEvent] = []
    stop_events: list[CanvasEvent] = []
    for ar in active_runs:
        ar.status = "cancelled"
        ar_tasks = list(
            (
                await db.scalars(
                    select(TaskItem).where(
                        TaskItem.run_id == ar.id,
                        TaskItem.status.in_(("pending", "ready")),
                    )
                )
            ).all()
        )
        for pt in ar_tasks:
            pt.status = "cancelled"
            if pt.target_node_id:
                nd = await db.get(CanvasNode, pt.target_node_id)
                if nd and nd.status in ("queued", "planning", "needs_review"):
                    out = dict(nd.output or {})
                    versions = out.get("versions")
                    has_output = bool(
                        out.get("url")
                        or str(out.get("text") or "").strip()
                        or (
                            isinstance(versions, list)
                            and any(
                                isinstance(v, dict)
                                and (v.get("url") or str(v.get("text") or "").strip())
                                for v in versions
                            )
                        )
                    )
                    new_status = "done" if has_output else "idle"
                    if nd.status != new_status:
                        nd.status = new_status
                        node_status_events.append(
                            CanvasEvent(
                                type="node.status",
                                canvas_id=canvas_id,
                                run_id=ar.id,
                                node_id=nd.id,
                                data={
                                    "status": new_status,
                                    "progress": 0,
                                    "message": "已停止",
                                },
                            )
                        )
        try:
            await set_run_cancelled(ar.id)
        except Exception:
            pass
        stop_events.append(
            CanvasEvent(
                type="run.stopped",
                canvas_id=canvas_id,
                run_id=ar.id,
                thread_id=thread_id,
                data={"status": "cancelled", "run_id": ar.id},
            )
        )

    await db.delete(thread)
    canvas.updated_at = datetime.now(UTC)
    await db.commit()

    for ev in (*node_status_events, *stop_events):
        try:
            await _canvases_api.publish_canvas_event(canvas_id, ev)
        except Exception:
            pass
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{canvas_id}/nodes", response_model=NodeRead, status_code=status.HTTP_201_CREATED)
async def create_node(
    canvas_id: str,
    payload: NodeCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> NodeRead:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, not_found_detail="Canvas not found"
    )

    node_id = payload.id or generate_id("nod")
    existing = await db.get(CanvasNode, node_id)
    if existing is not None:
        node_id = generate_id("nod")

    node = CanvasNode(
        id=node_id,
        canvas_id=canvas_id,
        node_type=payload.node_type,
        title=payload.title,
        status=payload.status,
        execution_mode=payload.execution_mode,
        position_x=payload.position_x,
        position_y=payload.position_y,
        width=payload.width,
        height=payload.height,
        config=dict(payload.config),
        output=dict(payload.output),
        summary=payload.summary,
    )
    canvas.updated_at = datetime.now(UTC)
    db.add(node)
    await db.commit()
    await db.refresh(node)
    return NodeRead.model_validate(node)


@router.patch("/{canvas_id}/nodes/{node_id}", response_model=NodeRead)
async def update_node(
    canvas_id: str,
    node_id: str,
    payload: NodeUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> NodeRead:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, not_found_detail="Canvas not found"
    )

    node = await db.get(CanvasNode, node_id)
    if node is None or node.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Node not found")

    updates = payload.model_dump(exclude_unset=True)
    if "config" in updates and updates["config"] is not None:
        cfg_patch = dict(updates.pop("config"))
        merged_cfg = {**dict(node.config or {}), **cfg_patch}
        if "model" in cfg_patch and cfg_patch.get("model"):
            norm_m, _ = normalize_node_model_spec(node.node_type, cfg_patch.get("model"))
            if norm_m:
                merged_cfg["model"] = norm_m
            merged_cfg.pop("model_source", None)
        node.config = merged_cfg
        flag_modified(node, "config")
    if "output" in updates and updates["output"] is not None:
        node.output = {**dict(node.output or {}), **updates.pop("output")}
        flag_modified(node, "output")

    for field_name, value in updates.items():
        setattr(node, field_name, value)
    canvas.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(node)
    return NodeRead.model_validate(node)


@router.delete("/{canvas_id}/nodes/{node_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_node(
    canvas_id: str,
    node_id: str,
    force: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, not_found_detail="Canvas not found"
    )

    node = await db.get(CanvasNode, node_id)
    if node is None or node.canvas_id != canvas_id:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    if not force and bool((node.config or {}).get("locked")):
        raise HTTPException(status_code=409, detail="节点已锁定，请先解锁后再删除")

    await db.execute(
        delete(CanvasEdge).where(
            CanvasEdge.canvas_id == canvas_id,
            or_(
                CanvasEdge.source_node_id == node_id,
                CanvasEdge.target_node_id == node_id,
            ),
        )
    )
    other_nodes = (
        await db.scalars(
            select(CanvasNode).where(
                CanvasNode.canvas_id == canvas_id,
                CanvasNode.id != node_id,
            )
        )
    ).all()
    for g in other_nodes:
        gcfg = dict(g.config or {})
        mids = gcfg.get("member_node_ids")
        if isinstance(mids, list) and node_id in mids:
            gcfg["member_node_ids"] = [m for m in mids if m != node_id]
            g.config = gcfg
            flag_modified(g, "config")

    await db.delete(node)
    canvas.updated_at = datetime.now(UTC)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{canvas_id}/edges", response_model=EdgeRead, status_code=status.HTTP_201_CREATED)
async def create_edge(
    canvas_id: str,
    payload: EdgeCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EdgeRead:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, not_found_detail="Canvas not found"
    )

    # Verify BOTH endpoint nodes exist and belong to `canvas_id` (prevents cross-tenant node exfiltration!)
    src_node = await db.get(CanvasNode, payload.source_node_id)
    dst_node = await db.get(CanvasNode, payload.target_node_id)
    if (
        src_node is None
        or dst_node is None
        or src_node.canvas_id != canvas_id
        or dst_node.canvas_id != canvas_id
    ):
        raise HTTPException(status_code=400, detail="连线源节点或目标节点不存在于当前画布")
    if src_node.id == dst_node.id:
        raise HTTPException(status_code=400, detail="禁止节点自环连线")

    edge_id = payload.id or generate_id("edg")
    if await db.get(CanvasEdge, edge_id) is not None:
        edge_id = generate_id("edg")

    edge_meta_in = dict(payload.edge_meta or {})
    if "slot" in edge_meta_in:
        raw_slot = edge_meta_in.get("slot")
        if raw_slot is None or str(raw_slot).strip() == "":
            edge_meta_in.pop("slot", None)
        else:
            norm_slot, slot_err = normalize_edge_slot(raw_slot)
            if slot_err is not None or norm_slot is None:
                raise HTTPException(
                    status_code=400, detail=slot_err or f"不支持的连线槽位类型: {raw_slot}"
                )
            edge_meta_in["slot"] = norm_slot

    edge = CanvasEdge(
        id=edge_id,
        canvas_id=canvas_id,
        source_node_id=payload.source_node_id,
        target_node_id=payload.target_node_id,
        source_handle=payload.source_handle,
        target_handle=payload.target_handle,
        edge_meta=edge_meta_in,
    )
    canvas.updated_at = datetime.now(UTC)
    db.add(edge)
    await db.commit()
    await db.refresh(edge)
    return EdgeRead.model_validate(edge)


@router.patch("/{canvas_id}/edges/{edge_id}", response_model=EdgeRead)
async def update_edge(
    canvas_id: str,
    edge_id: str,
    payload: EdgeUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EdgeRead:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, not_found_detail="Canvas not found"
    )
    edge = await db.get(CanvasEdge, edge_id)
    if edge is None or edge.canvas_id != canvas_id:
        raise HTTPException(status_code=404, detail="Edge not found")

    updates = payload.model_dump(exclude_unset=True)
    if "edge_meta" in updates and updates["edge_meta"] is not None:
        merged_meta = {**dict(edge.edge_meta or {}), **dict(updates.pop("edge_meta"))}
        if "slot" in merged_meta:
            raw_slot = merged_meta.get("slot")
            if raw_slot is None or str(raw_slot).strip() == "":
                merged_meta.pop("slot", None)
            else:
                norm_slot, slot_err = normalize_edge_slot(raw_slot)
                if slot_err is not None or norm_slot is None:
                    raise HTTPException(
                        status_code=400, detail=slot_err or f"不支持的连线槽位类型: {raw_slot}"
                    )
                merged_meta["slot"] = norm_slot
        edge.edge_meta = merged_meta
        flag_modified(edge, "edge_meta")

    for field_name, value in updates.items():
        setattr(edge, field_name, value)
    canvas.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(edge)
    return EdgeRead.model_validate(edge)


@router.delete("/{canvas_id}/edges/{edge_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_edge(
    canvas_id: str,
    edge_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    canvas = await get_editable_canvas(
        db, canvas_id, current_user.id, not_found_detail="Canvas not found"
    )

    edge = await db.get(CanvasEdge, edge_id)
    if edge is not None and edge.canvas_id == canvas_id:
        await db.delete(edge)
        canvas.updated_at = datetime.now(UTC)
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
