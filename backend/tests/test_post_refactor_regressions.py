"""Regression tests covering all 9 post-refactor backend fixes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import is_group_node
from app.agents.deps import AgentDeps
from app.agents.ops.batch_executor import execute_canvas_ops_batch
from app.agents.tools.canvas_tools import canvas_ops
from app.agents.tools.generation_tools import generate
from app.api.deps import get_accessible_node
from app.api.v1 import assets as assets_api
from app.api.v1 import canvases as canvases_api
from app.core.config import Settings
from app.models import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.library import WorkflowTemplate
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.models.user import User
from app.orchestration.approvals import reject_run_pending_generations, select_approval_scoped_tasks
from app.orchestration.recovery import recover_orphaned_work
from app.orchestration.session_runner import run_canvas_agent_session
from app.providers.registry import get_registry_for_credentials
from app.services.runtime_snapshot import build_canvas_runtime_snapshot
from app.storage.local import LocalStorageProvider


class _FakeUnleasedRedis:
    async def exists(self, _key: str) -> int:
        return 0


async def _async_val(v: Any) -> Any:
    return v


async def _record_ev(events: list[tuple[str, dict[str, Any]]], ev: Any) -> None:
    events.append((ev.type, ev.data))


@pytest.mark.asyncio
async def test_snapshot_thread_id_and_180s_orphan_cleanup(tmp_path: Path, monkeypatch) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'snap.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", lambda _cid: _async_val("0-0"))
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", lambda _rid: _async_val(False))
    monkeypatch.setattr("app.orchestration.recovery.is_run_lease_held", lambda _rid, **_kw: _async_val(False))
    monkeypatch.setattr("app.orchestration.recovery.is_node_locked", lambda _nid, **_kw: _async_val(False))
    monkeypatch.setattr("app.orchestration.recovery._safe_publish", lambda *_a, **_kw: _async_val(None))

    now = datetime.now(UTC)
    try:
        async with maker() as db:
            cvs = Canvas(title="Snapshot Test")
            db.add(cvs)
            await db.flush()
            thd = Thread(canvas_id=cvs.id, role="reception_desk", title="主对话")
            db.add(thd)
            await db.flush()

            # 1) A 45s-old unleased `planning` run must NOT be prematurely touched (< 90s)
            fresh_run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="Fresh ARQ queued run",
                status="planning",
                created_at=now - timedelta(seconds=45),
                updated_at=now - timedelta(seconds=45),
            )
            stuck_node = CanvasNode(
                canvas_id=cvs.id,
                node_type="image",
                title="StuckQueuedNode",
                status="queued",
            )
            db.add_all([fresh_run, stuck_node])
            await db.flush()

            # 2) A 220s-old unleased `running` run MUST NOT be mutated by read-only GET snapshot,
            #    and MUST be cleaned up by locked `recover_orphaned_work` once recovery attempts exhaust!
            dead_run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="Stale crashed run",
                status="running",
                state={
                    "cost": {"llm_cny": 0.05, "generation_cny": 0.0, "reserved_cny": 1.2},
                    "crash_recovery_count": 3,
                },
                created_at=now - timedelta(seconds=220),
                updated_at=now - timedelta(seconds=220),
            )
            db.add(dead_run)
            await db.flush()

            dead_task = TaskItem(
                run_id=dead_run.id,
                canvas_id=cvs.id,
                target_node_id=stuck_node.id,
                title="Stuck Image",
                instruction="draw",
                assigned_agent="image_agent",
                status="ready",
                result_payload={"estimated_cny": 1.2, "awaiting_approval": False},
            )
            active_task = TaskItem(
                run_id=fresh_run.id,
                canvas_id=cvs.id,
                title="Fresh Task",
                instruction="plan",
                assigned_agent="image_agent",
                status="pending",
                result_payload={"estimated_cny": 0.5, "awaiting_approval": True},
            )
            db.add_all([dead_task, active_task])
            await db.commit()

            # Read-only snapshot MUST NOT mutate/kill runs!
            snap_before = await build_canvas_runtime_snapshot(db, cvs)
            assert snap_before["latest_run"]["id"] == fresh_run.id
            assert snap_before["latest_run"]["thread_id"] == thd.id
            assert snap_before["latest_run"]["status"] == "planning"
            assert all(t["thread_id"] == thd.id for t in snap_before["tasks"])
            await db.refresh(dead_run)
            assert dead_run.status == "running"

            # Orphan recovery worker cleans up the >90s unleased exhausted run, leaving fresh_run untouched
            from app.orchestration.recovery import recover_orphaned_work

            await recover_orphaned_work()

            db.expire_all()
            await db.refresh(fresh_run)
            await db.refresh(dead_run)
            await db.refresh(dead_task)
            await db.refresh(stuck_node)
            assert fresh_run.status == "planning"
            assert dead_run.status in ("cancelled", "failed")
            assert dead_task.status == "cancelled"
            assert stuck_node.status == "idle"
            assert dead_run.state["cost"]["reserved_cny"] == 0.0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_get_accessible_node_enforces_canvas_acl_even_with_canvas_id(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'acl.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            owner = User(username="owner", nickname="Owner", password_hash="x")
            intruder = User(username="intruder", nickname="Intruder", password_hash="x")
            db.add_all([owner, intruder])
            await db.flush()

            cvs = Canvas(user_id=owner.id, space_type="personal", title="Private")
            db.add(cvs)
            await db.flush()
            nd = CanvasNode(canvas_id=cvs.id, node_type="text", title="Secret")
            db.add(nd)
            await db.commit()

            ok_nd = await get_accessible_node(db, nd.id, owner.id, canvas_id=cvs.id)
            assert ok_nd.id == nd.id

            with pytest.raises(HTTPException) as exc_info:
                await get_accessible_node(db, nd.id, intruder.id, canvas_id=cvs.id)
            assert exc_info.value.status_code == 404
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_apply_template_schema_and_lock_false_refusal(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.agents.canvas_ops.publish_canvas_event", lambda *_a, **_k: _async_val(None)
    )
    monkeypatch.setattr("app.agents.canvas_ops.is_node_locked", lambda _nid: _async_val(False))

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tpl.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    models = get_registry_for_credentials(deepseek_api_key="sk-test", ark_api_key="")
    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "store")))

    try:
        async with maker() as db:
            user = User(username="u_tpl", nickname="T", password_hash="x")
            db.add(user)
            await db.flush()
            cvs = Canvas(user_id=user.id, title="Template Canvas")
            db.add(cvs)
            await db.flush()

            tpl = WorkflowTemplate(
                user_id=user.id,
                space_type="personal",
                name="双镜组分镜模板",
                description="带 key/dx/dy 与 group_title",
                graph_data={
                    "group_title": "开场双镜头组",
                    "group_color": "emerald",
                    "nodes": [
                        {
                            "key": "k1",
                            "node_type": "text",
                            "title": "分镜脚本",
                            "dx": 0,
                            "dy": 0,
                            "text": "第一幕雨夜霓虹开场",
                            "card_color": "amber",
                        },
                        {
                            "key": "k2",
                            "node_type": "image",
                            "title": "关键帧1",
                            "dx": 380,
                            "dy": 20,
                            "prompt": "赛博雨夜街道全景",
                            "params": {"ratio": "16:9"},
                            "url": "https://example.com/seed.png",
                        },
                    ],
                    "edges": [{"source": "k1", "target": "k2"}],
                },
            )
            db.add(tpl)
            await db.commit()

            deps = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=models,
                storage=storage,
                requester_user_id=user.id,
            )
            res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[{"op": "apply_template", "template_id": tpl.id}],
            )
            assert res["ok"] is True
            assert "新建 2 项" in res["results_text"]
            assert "开场双镜头组" in res["results_text"]

            nodes = list(
                (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == cvs.id))).all()
            )
            edges = list(
                (await db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == cvs.id))).all()
            )
            assert len(nodes) == 3  # 2 media nodes + 1 wrapper group
            assert len(edges) == 1

            by_title = {n.title: n for n in nodes}
            n_script = by_title["分镜脚本"]
            n_img = by_title["关键帧1"]
            n_grp = by_title["开场双镜头组"]

            assert n_script.status == "done"
            assert n_script.output["text"] == "第一幕雨夜霓虹开场"
            assert n_script.config["card_color"] == "amber"

            assert n_img.status == "done"
            assert n_img.output["url"] == "https://example.com/seed.png"
            assert n_img.config["prompt"] == "赛博雨夜街道全景"
            assert n_img.config["params"]["ratio"] == "16:9"
            assert round(n_img.position_x - n_script.position_x, 1) == 380.0
            assert round(n_img.position_y - n_script.position_y, 1) == 20.0

            assert is_group_node(n_grp)
            assert n_grp.config["group_color"] == "emerald"
            assert set(n_grp.config["member_node_ids"]) == {n_script.id, n_img.id}
            assert edges[0].source_node_id == n_script.id
            assert edges[0].target_node_id == n_img.id

            # Verify `{op: "lock", locked: False}` hits unlock refusal instead of locking
            res_unlock = await execute_canvas_ops_batch(
                deps=deps,
                ops=[{"op": "lock", "targets": [n_img.id], "locked": False}],
            )
            assert "unlock 拒绝" in res_unlock["results_text"]
            await db.refresh(n_img)
            assert bool(n_img.config.get("locked")) is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_scoped_approval_rejection_preserves_batch1_and_run_goal(
    tmp_path: Path, monkeypatch
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "app.orchestration.agent_runner.publish_canvas_event",
        lambda _cid, ev: _record_ev(events, ev),
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.acquire_run_lease", lambda *_a, **_k: _async_val(True)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.renew_run_lease", lambda *_a, **_k: _async_val(True)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.release_run_lease", lambda *_a, **_k: _async_val(None)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.is_run_cancelled", lambda _rid: _async_val(False)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.get_canvas_presence_entries", lambda _c: _async_val([])
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'appr.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)

    models = get_registry_for_credentials(deepseek_api_key="sk-test", ark_api_key="")
    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "store")))

    try:
        async with maker() as db:
            cvs = Canvas(title="Approval Scope")
            db.add(cvs)
            await db.flush()
            thd = Thread(canvas_id=cvs.id, role="reception_desk", title="主对话")
            db.add(thd)
            await db.flush()
            db.add(Message(thread_id=thd.id, sender_role="user", content="原始创作目标"))

            n_b1 = CanvasNode(
                canvas_id=cvs.id, node_type="image", title="Batch1Node", status="queued"
            )
            n_b2 = CanvasNode(
                canvas_id=cvs.id, node_type="image", title="Batch2Node", status="needs_review"
            )
            n_b2_dep = CanvasNode(
                canvas_id=cvs.id, node_type="video", title="Batch2Dep", status="needs_review"
            )
            db.add_all([n_b1, n_b2, n_b2_dep])
            await db.flush()

            seed_hist = ModelMessagesTypeAdapter.dump_json(
                [ModelRequest(parts=[UserPromptPart(content="原始创作目标")])]
            ).decode("utf-8")
            run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="原始创作目标",
                status="waiting_approval",
                state={
                    "messages_json": seed_hist,
                    "cost": {"llm_cny": 0.02, "generation_cny": 0.0, "reserved_cny": 0.25},
                    "active_generation_task_ids": [],
                },
            )
            db.add(run)
            await db.flush()

            t_b1 = TaskItem(
                run_id=run.id,
                canvas_id=cvs.id,
                target_node_id=n_b1.id,
                title="B1 Approved",
                instruction="p1",
                assigned_agent="image_agent",
                status="ready",
                result_payload={"estimated_cny": 0.25, "awaiting_approval": False},
            )
            db.add(t_b1)
            await db.flush()

            t_b2 = TaskItem(
                run_id=run.id,
                canvas_id=cvs.id,
                target_node_id=n_b2.id,
                title="B2 Awaiting",
                instruction="p2",
                assigned_agent="image_agent",
                status="pending",
                result_payload={"estimated_cny": 0.25, "awaiting_approval": True},
            )
            db.add(t_b2)
            await db.flush()

            t_b2_dep = TaskItem(
                run_id=run.id,
                canvas_id=cvs.id,
                target_node_id=n_b2_dep.id,
                title="B2 Downstream",
                instruction="p3",
                assigned_agent="video_agent",
                depends_on=[t_b2.id],
                status="pending",
                result_payload={"estimated_cny": 1.0, "awaiting_approval": False},
            )
            db.add(t_b2_dep)
            await db.commit()

            scoped = select_approval_scoped_tasks([t_b1, t_b2, t_b2_dep])
            assert {t.id for t in scoped} == {t_b2.id, t_b2_dep.id}

            rejected_ids = await reject_run_pending_generations(db=db, run=run)
            assert set(rejected_ids) == {t_b2.id, t_b2_dep.id}

            await db.refresh(run)
            await db.refresh(t_b1)
            await db.refresh(n_b1)
            await db.refresh(n_b2)
            await db.refresh(n_b2_dep)

            # Batch 1 stays intact (`ready` + `queued` + `reserved_cny == 0.25`)!
            assert t_b1.status == "ready"
            assert n_b1.status == "queued"
            assert run.state["cost"]["reserved_cny"] == 0.25
            # Original goal is preserved, skip instruction stored in `resume_prompt`!
            assert run.goal == "原始创作目标"
            assert "跳过本批生图/生视频" in run.state["resume_prompt"]
            assert n_b2.status == "idle"
            assert n_b2_dep.status == "idle"

            captured_prompts: list[str] = []

            def _check_resume(msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                last_req = msgs[-1]
                captured_prompts.append(str(last_req.parts))
                return ModelResponse(parts=[TextPart(content="已保留提示词供后续使用。")])

            res = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=storage,
                resume_reason="approval_rejected",
                allow_sandbox=True,
                override_model=FunctionModel(_check_resume),
            )
            assert res["status"] == "completed"
            assert any("跳过本批生图/生视频" in p for p in captured_prompts)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_recover_orphaned_work_heals_queued_node_and_emits_sse(
    tmp_path: Path, monkeypatch
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "app.orchestration.agent_runner.publish_canvas_event",
        lambda _cid, ev: _record_ev(events, ev),
    )
    monkeypatch.setattr(
        "app.orchestration.recovery.is_node_locked", lambda _nid: _async_val(False)
    )
    monkeypatch.setattr(
        "app.orchestration.recovery.is_run_lease_held", lambda _rid: _async_val(True)
    )
    monkeypatch.setattr(
        "app.orchestration.agent_runner.is_run_cancelled", lambda _rid: _async_val(False)
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rec.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)

    old_ts = datetime.now(UTC) - timedelta(seconds=60)
    try:
        async with maker() as db:
            cvs = Canvas(title="Recovery")
            db.add(cvs)
            await db.flush()
            nd = CanvasNode(
                canvas_id=cvs.id, node_type="image", title="QueuedNode", status="queued"
            )
            run = AgentRun(canvas_id=cvs.id, goal="g", status="running")
            db.add_all([nd, run])
            await db.flush()
            task = TaskItem(
                run_id=run.id,
                canvas_id=cvs.id,
                target_node_id=nd.id,
                title="OrphanTask",
                instruction="draw",
                assigned_agent="image_agent",
                status="running",
                created_at=old_ts,
                updated_at=old_ts,
            )
            db.add(task)
            await db.commit()

            stats = await recover_orphaned_work()
            assert stats["healed_tasks"] == 1

            await db.refresh(nd)
            await db.refresh(task)
            assert nd.status == "failed"
            assert "服务中断" in str((nd.output or {}).get("error"))
            assert task.status == "failed"

            ev_types = [t for t, _ in events]
            assert "node.status" in ev_types
            assert "task.item.updated" in ev_types
    finally:
        await engine.dispose()


def test_route_order_and_docstrings() -> None:
    canvas_paths = [getattr(r, "path", "") for r in canvases_api.router.routes]
    assert canvas_paths.index("/canvases/batch") < canvas_paths.index("/canvases/{canvas_id}")

    asset_paths = [getattr(r, "path", "") for r in assets_api.router.routes]
    assert asset_paths.index("/assets/batch-zip") < asset_paths.index("/assets/{asset_id}")

    assert canvas_ops.__doc__ is not None and "批量执行画布操作" in canvas_ops.__doc__
    assert generate.__doc__ is not None and "异步派发多模态模型生成" in generate.__doc__


@pytest.mark.asyncio
async def test_storage_path_traversal_and_xss_upload_guards(tmp_path: Path) -> None:
    from app.api.v1.assets import _classify_upload

    # 1) Reject `.html` disguised with `image/png` Content-Type (Stored XSS prevention)
    with pytest.raises(HTTPException) as xss_exc:
        _classify_upload("payload.html", "image/png")
    assert xss_exc.value.status_code == 400

    # 2) Reject path traversal in filename
    with pytest.raises(HTTPException) as trav_exc:
        _classify_upload("../../etc/passwd", "image/png")
    assert trav_exc.value.status_code == 400

    # 3) `build_object_key` sanitizes extension and blocks `..` category traversal
    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "safe_root")))
    key = storage.build_object_key(category="users/u1/uploads", filename="x./../../evil", content_type="")
    assert ".." not in key
    with pytest.raises(ValueError):
        storage.build_object_key(category="users/../escape", filename="ok.png", content_type="image/png")

    # 4) `LocalStorageProvider` blocks escaping `storage_local_root`
    with pytest.raises(ValueError):
        await storage.put_bytes(b"nope", object_key="../../outside.txt", content_type="text/plain")
    with pytest.raises(ValueError):
        await storage.delete("../../outside.txt")


@pytest.mark.asyncio
async def test_arq_max_tries_alias_url_safety_and_throttler_hydration(monkeypatch) -> None:
    from app.agents.aliases import AliasRegistry, sanitize_reply_aliases
    from app.orchestration.stream_throttler import DeltaStreamThrottler
    from app.workers.arq_worker import WorkerSettings

    # 1) ARQ WorkerSettings configures high `max_tries` for throttled generation tasks
    fn_by_name = {getattr(f, "name", getattr(f, "__name__", "")): f for f in WorkerSettings.functions}
    assert fn_by_name["job_execute_generation_task"].max_tries == 240
    assert fn_by_name["job_run_reception"].max_tries == 20

    # 2) `sanitize_reply_aliases` never corrupts `/static/.../nod_xxx.svg` URLs or double-brackets `[alias]`
    nd = CanvasNode(id="nod_deadbeef1234", canvas_id="cvs_1", node_type="image", title="赛博海报")
    reg = AliasRegistry([nd])
    alias = reg.alias_of(nd.id)
    raw_reply = (
        f"已生成 [{alias}] 与 {nd.id}，预览地址：/static/storage/canvas/cvs_1/{nd.id}.svg"
    )
    cleaned = sanitize_reply_aliases(raw_reply, reg)
    assert "[[赛博海报]]" not in cleaned
    assert cleaned.count("[赛博海报]") == 2
    assert f"/static/storage/canvas/cvs_1/{nd.id}.svg" in cleaned

    # 3) `DeltaStreamThrottler` hydrates Phase-1 `initial_text` & holds back index-0 partial alias
    emitted: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "app.orchestration.agent_runner.publish_canvas_event",
        lambda _cid, ev: _record_ev(emitted, ev),
    )
    throttler = DeltaStreamThrottler(
        canvas_id="cvs_1",
        run_id="run_1",
        thread_id="thd_1",
        aliases=reg,
        initial_text="第一阶段文案。",
    )
    throttler._last_flush -= 1.0  # allow immediate interval check
    # Feed partial alias at start of buffer (`m.start() == 0`) -> held back on non-force flush
    await throttler.push_text(alias[:3])
    assert throttler.accumulated_text == "第一阶段文案。"

    # Feed remainder of alias + force flush -> sanitized cleanly and appended to Phase-1 text
    throttler.begin_model_step(1)
    await throttler.push_text(alias[3:] + " 已完成审片。")
    await throttler.flush()
    assert "第一阶段文案。" in throttler.accumulated_text
    assert "[赛博海报] 已完成审片。" in throttler.accumulated_text
