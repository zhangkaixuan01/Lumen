"""Regression tests for strict-FK canvas_ops flush ordering & post-rollback ORM safety."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry
from app.agents.deps import AgentDeps, RunCostTracker
from app.agents.ops.batch_executor import execute_canvas_ops_batch
from app.core.config import Settings
from app.models import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import AgentRun
from app.models.thread import Message, Thread
from app.orchestration.agent_runner import run_canvas_agent_session
from app.providers.registry import get_registry_for_credentials
from app.storage.local import LocalStorageProvider


async def _make_strict_fk_db(tmp_path: Path, filename: str) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / filename}")

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_fk(dbapi_conn: Any, _conn_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    return engine, maker


def _patch_redis_and_sse(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_pub(*_args: Any, **_kwargs: Any) -> str:
        return "0-1"

    async def _true(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def _false(*_args: Any, **_kwargs: Any) -> bool:
        return False

    async def _empty(*_args: Any, **_kwargs: Any) -> list[Any]:
        return []

    for mod in (
        "app.agents.canvas_ops",
        "app.agents.canvas_agent",
        "app.agents.memory",
        "app.orchestration.agent_runner",
        "app.orchestration.direct_runner",
    ):
        monkeypatch.setattr(f"{mod}.publish_canvas_event", _fake_pub, raising=False)
    monkeypatch.setattr("app.orchestration.agent_runner.acquire_run_lease", _true)
    monkeypatch.setattr("app.orchestration.agent_runner.renew_run_lease", _true)
    monkeypatch.setattr("app.orchestration.agent_runner.release_run_lease", _true)
    monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", _false)
    monkeypatch.setattr("app.orchestration.agent_runner.get_canvas_presence_entries", _empty)


@pytest.mark.asyncio
async def test_canvas_ops_strict_fk_create_and_connect_single_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Creating CanvasNode(s) and connecting CanvasEdge(s) in one commit must satisfy strict FKs."""
    _patch_redis_and_sse(monkeypatch)
    engine, maker = await _make_strict_fk_db(tmp_path, "strict_fk.db")
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker)

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(deepseek_api_key="sk-test")

    try:
        async with maker() as db:
            cvs = Canvas(title="严格外键测试", settings={})
            db.add(cvs)
            await db.flush()
            existing = CanvasNode(
                canvas_id=cvs.id,
                node_type="text",
                title="① 用户输入",
                status="done",
                execution_mode="agent",
                position_x=100.0,
                position_y=100.0,
                width=320.0,
                height=240.0,
                config={},
                output={"text": "hello"},
                summary="hello",
                version=1,
            )
            db.add(existing)
            await db.commit()

            deps = AgentDeps(
                db=db,
                canvas_id=cvs.id,
                thread_id="",
                run_id="",
                goal="新建并连线",
                models=models,
                storage=storage,
                aliases=AliasRegistry(),
                cost=RunCostTracker(),
            )

            # Batch 1: create_node(ref) + connect(new -> existing) + connect(new1 -> new2) in ONE commit
            res1 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "ref": "loopnote",
                        "node_type": "text",
                        "title": "↺ 请求闭环",
                        "text": "闭环说明",
                        "placement": "left_of",
                        "anchor": "① 用户输入",
                    },
                    {
                        "op": "create_node",
                        "ref": "downstream",
                        "node_type": "text",
                        "title": "下游说明",
                        "text": "下游节点",
                        "placement": "below",
                        "anchor": "loopnote",
                    },
                    {
                        "op": "connect",
                        "source": "loopnote",
                        "target": existing.id,
                    },
                    {
                        "op": "connect",
                        "source": "loopnote",
                        "target": "downstream",
                    },
                ],
            )
            assert res1["ok"] is True, res1

            nodes_after = list((await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == cvs.id))).all())
            edges_after = list((await db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == cvs.id))).all())
            assert len(nodes_after) == 3
            assert len(edges_after) == 2

            # Batch 2: delete_nodes (empty node with attached edge) + create_node + connect in ONE commit
            empty_nd = CanvasNode(
                canvas_id=cvs.id,
                node_type="text",
                title="待删空节点",
                status="idle",
                execution_mode="agent",
                position_x=500.0,
                position_y=100.0,
                width=320.0,
                height=240.0,
                config={},
                output={},
                summary="",
                version=1,
            )
            db.add(empty_nd)
            await db.flush()
            empty_edge = CanvasEdge(
                canvas_id=cvs.id,
                source_node_id=existing.id,
                target_node_id=empty_nd.id,
                edge_meta={},
            )
            db.add(empty_edge)
            await db.commit()

            res2 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {"op": "delete_nodes", "targets": [empty_nd.id]},
                    {
                        "op": "create_node",
                        "ref": "replacement",
                        "node_type": "text",
                        "title": "替代节点",
                        "text": "已替换",
                    },
                    {
                        "op": "connect",
                        "source": existing.id,
                        "target": "replacement",
                    },
                ],
            )
            assert res2["ok"] is True, res2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_session_runner_survives_tool_db_rollback_without_missing_greenlet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mid-turn tool `db.rollback()` (expiring `run`/`canvas`) must not raise MissingGreenlet."""
    _patch_redis_and_sse(monkeypatch)
    engine, maker = await _make_strict_fk_db(tmp_path, "rollback_survive.db")
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker)

    rollback_called = {"count": 0}

    async def _failing_batch_that_rolls_back(*, deps: AgentDeps, **_kwargs: Any) -> dict[str, Any]:
        rollback_called["count"] += 1
        # Simulate batch_executor.py:9367 rollback which expires ORM instances bound to `deps.db`
        await deps.db.rollback()
        return {"ok": False, "error": "模拟事务异常并已安全回滚"}

    monkeypatch.setattr(
        "app.agents.tools.canvas_tools.execute_canvas_ops_batch",
        _failing_batch_that_rolls_back,
    )

    step = {"n": 0}

    def _model_fn(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        step["n"] += 1
        if step["n"] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="canvas_ops",
                        args={
                            "ops": [
                                {
                                    "op": "create_node",
                                    "node_type": "text",
                                    "title": "测试节点",
                                    "text": "hello",
                                }
                            ]
                        },
                        tool_call_id="tc_rollback_1",
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="第一次操作失败后已安全恢复并完成回复。")])

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(deepseek_api_key="sk-test")

    try:
        async with maker() as db:
            cvs = Canvas(title="回滚恢复测试", settings={})
            db.add(cvs)
            await db.flush()
            thd = Thread(canvas_id=cvs.id, role="reception_desk", title="总台")
            db.add(thd)
            await db.flush()
            db.add(Message(thread_id=thd.id, sender_role="user", content="在画布上建一个节点"))
            run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="在画布上建一个节点",
                status="planning",
                state={"run_config": {"model": "deepseek:deepseek-flash", "thinking_effort": "auto"}},
            )
            db.add(run)
            await db.commit()

            res = await run_canvas_agent_session(
                db=db,
                run=run,
                models=models,
                storage=storage,
                override_model=FunctionModel(_model_fn),
            )
            assert rollback_called["count"] == 1
            assert step["n"] == 2
            assert res["status"] == "completed", res
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_batch_failure_restores_aliases_and_discards_events(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from app.agents.ops import batch_executor

    _patch_redis_and_sse(monkeypatch)
    engine, maker = await _make_strict_fk_db(tmp_path, "batch_rollback.db")
    publish = AsyncMock(return_value=True)
    monkeypatch.setattr(batch_executor, "_safe_publish", publish)
    real_connect = batch_executor.dispatch_connect
    batches = []

    async def fail_after_connect(batch, idx, raw_op):
        await real_connect(batch, idx, raw_op)
        batches.append(batch)
        raise RuntimeError("simulated failure after connect")

    monkeypatch.setattr(batch_executor, "dispatch_connect", fail_after_connect)
    try:
        async with maker() as db:
            canvas = Canvas(title="batch", settings={})
            db.add(canvas)
            await db.commit()
            deps = AgentDeps(
                db=db,
                canvas_id=canvas.id,
                thread_id="",
                run_id="",
                goal="batch",
                models=get_registry_for_credentials(deepseek_api_key="sk-test"),
                storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media"))),
                aliases=AliasRegistry(),
                cost=RunCostTracker(),
            )
            before = deps.aliases.snapshot()
            ops = [
                {"op": "create_node", "ref": ref, "title": ref, "node_type": "text", "text": ref}
                for ref in ("first", "second")
            ] + [{"op": "connect", "source": "first", "target": "second"}]
            result = await execute_canvas_ops_batch(deps=deps, ops=ops)
            assert not result["ok"] and "simulated failure" in result["error"]
            assert len(batches[0].upserted_nodes) == 2 and len(batches[0].upserted_edges) == 1
            assert deps.aliases.snapshot() == before
            publish.assert_not_awaited()
            async with maker() as observer:
                assert await observer.scalar(select(CanvasNode)) is None
                assert await observer.scalar(select(CanvasEdge)) is None

            # Reusing the same names in a new batch must produce exactly two fresh nodes.
            monkeypatch.setattr(batch_executor, "dispatch_connect", real_connect)
            result = await execute_canvas_ops_batch(deps=deps, ops=ops)
            assert result["ok"], result
            async with maker() as observer:
                assert len((await observer.scalars(select(CanvasNode))).all()) == 2
                assert len((await observer.scalars(select(CanvasEdge))).all()) == 1
            publish.assert_awaited()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("phase", ["terminal", "terminal_success", "approval", "approval_success", "lost_during_gate"])
async def test_session_only_finalizes_and_gates_while_owner(tmp_path, monkeypatch, phase):
    """Interrupt the last write, after the model has returned and the gate has been planned."""
    from app.models.task import TaskItem
    from app.orchestration import agent_runner, lease, session_runner

    _patch_redis_and_sse(monkeypatch)
    engine, maker = await _make_strict_fk_db(tmp_path, "owner.db")
    monkeypatch.setattr(agent_runner, "get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker)
    deps_seen = []
    events = []
    releases = []

    def capture(**kw):
        deps_seen.append(AgentDeps(**kw))
        return deps_seen[-1]

    async def release(*args):
        releases.append(args)
        return True

    async def publish(cid, event):
        events.append(event.type)
        return "1-0"

    save = lease._persist_run_state

    async def intercept(*args, **kw):
        if (phase == "terminal" and kw.get("new_status") == "completed") or (
            phase == "approval" and kw.get("approval_gate")
        ):
            return False, {}
        if phase == "lost_during_gate" and kw.get("approval_gate"):
            stage = kw["approval_gate"].stage

            async def interrupt(db, deps):
                assert await stage(db, deps)
                kw["lease_lost"].set()
                return True

            from types import SimpleNamespace

            kw["approval_gate"] = SimpleNamespace(run_id=args[0], stage=interrupt)
        return await save(*args, **kw)

    monkeypatch.setattr(lease, "_persist_run_state", intercept)
    monkeypatch.setattr(session_runner, "AgentDeps", capture)
    monkeypatch.setattr(agent_runner, "publish_canvas_event", publish)
    monkeypatch.setattr(agent_runner, "release_run_lease", release)
    try:
        async with maker() as db:
            canvas = Canvas(title="test")
            db.add(canvas)
            await db.flush()
            thread = Thread(canvas_id=canvas.id, role="reception_desk", title="test")
            db.add(thread)
            await db.flush()
            thread_id = thread.id
            run = AgentRun(
                thread_id=thread_id,
                canvas_id=canvas.id,
                status="planning",
                goal="test",
                state={"run_config": {"model": "deepseek:deepseek-flash", "generation_mode": "auto"}},
            )
            node = CanvasNode(canvas_id=canvas.id, node_type="video", status="queued")
            db.add_all([run, node])
            await db.flush()
            task = TaskItem(
                run_id=run.id,
                canvas_id=canvas.id,
                target_node_id=node.id,
                title="task",
                instruction="test",
                assigned_agent="video_agent",
                status="ready",
                result_payload={"estimated_cny": 100},
            )
            db.add(task)
            await db.commit()

            node_id, task_id, run_id = node.id, task.id, run.id

            def respond(messages, info):
                if not phase.startswith("terminal"):
                    deps_seen[-1].suspend_reason = "waiting_generation"
                    deps_seen[-1].active_generation_task_ids = [task.id]
                return ModelResponse(parts=[TextPart(content="答复")])

            result = await run_canvas_agent_session(
                db=db,
                run=run,
                models=get_registry_for_credentials(deepseek_api_key="sk-test"),
                storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path))),
                override_model=FunctionModel(respond),
            )
            async with maker() as other:
                live_node = await other.get(CanvasNode, node_id)
                live_task = await other.get(TaskItem, task_id)
                live_run = await other.get(AgentRun, run_id)
                if phase.startswith("terminal"):
                    saved = await other.get(Canvas, live_run.canvas_id)
                    summary = ((saved.settings or {}).get("thread_summaries") or {}).get(thread_id, {})
                    assert bool(summary.get("last_tokens")) == (phase == "terminal_success")
                if phase == "terminal_success":
                    assert result["status"] == live_run.status == "completed"
                    assert events.count("run.completed") == 1
                elif phase == "approval_success":
                    assert result["status"] == live_run.status == "waiting_approval"
                    assert live_run.state["waiting_approval_task_ids"] == [task.id]
                    assert live_task.status == "pending" and live_task.result_payload["high_cost_guard"]
                    assert live_node.status == "needs_review"
                    assert events.count("run.waiting_approval") == 1
                else:
                    assert result["status"] == "lease_superseded"
                    assert live_task.status == "ready" and live_node.status == "queued"
                    assert not set(events).intersection({"run.completed", "run.waiting_approval", "node.status"})
                assert len(releases) == 1
    finally:
        await engine.dispose()


@pytest.mark.parametrize("remote", [True, False])
async def test_batch_releases_read_tx_before_probe_and_preserves_entry_aliases(tmp_path, monkeypatch, remote):
    from app.agents.ops import batch_executor

    _patch_redis_and_sse(monkeypatch)
    engine, maker = await _make_strict_fk_db(tmp_path, "alias.db")
    try:
        async with maker() as db:
            cvs = Canvas(title="test")
            db.add(cvs)
            await db.flush()
            db.add(CanvasNode(canvas_id=cvs.id, node_type="text", title="unseen"))
            await db.commit()
            deps = AgentDeps(
                db=db,
                canvas_id=cvs.id,
                thread_id="",
                run_id="",
                goal="test",
                models=get_registry_for_credentials(deepseek_api_key="sk-test"),
                storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path))),
                aliases=AliasRegistry(),
                cost=RunCostTracker(),
            )
            before = deps.aliases.snapshot()
            await db.scalar(select(Canvas.id))
            probes = []

            async def probe(url, **kwargs):
                probes.append(db.in_transaction())
                return False

            async def fail(*args, **kw):
                raise RuntimeError("fail at dispatch")

            monkeypatch.setattr(batch_executor, "_check_safe_remote_url", probe)
            monkeypatch.setattr(batch_executor, "dispatch_create_node", fail)
            op = (
                {"op": "create_node", "node_type": "image", "url": "https://example.com/photo.jpg"}
                if remote
                else {"op": "create_node", "node_type": "text", "text": "test"}
            )
            result = await execute_canvas_ops_batch(deps=deps, ops=[op])
            assert not result["ok"]
            assert probes == ([False] if remote else [])
            assert deps.aliases.snapshot() == before
    finally:
        await engine.dispose()


@pytest.mark.parametrize("fail", [False, True])
async def test_media_preflight_resolves_multiple_refs_to_latest_operation(tmp_path, monkeypatch, fail):
    from unittest.mock import AsyncMock

    from app.agents.ops import batch_executor, media_planning

    _patch_redis_and_sse(monkeypatch)
    monkeypatch.setattr("app.agents.canvas_ops.is_node_locked", AsyncMock(return_value=False))
    engine, maker = await _make_strict_fk_db(tmp_path, "alias_chain.db")
    try:
        async with maker() as db:
            canvas = Canvas(title="test")
            db.add(canvas)
            await db.flush()
            image = CanvasNode(
                canvas_id=canvas.id, node_type="image", status="done", output={"url": "https://example.com/test.png"}
            )
            db.add(image)
            await db.commit()
            deps = AgentDeps(
                db=db,
                canvas_id=canvas.id,
                models=AsyncMock(),
                storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path))),
                aliases=AliasRegistry(),
            )
            monkeypatch.setattr(deps.storage, "delete", AsyncMock())
            ops = [
                {
                    "op": "image_process",
                    "mode": "resize",
                    "target": target,
                    "ref": name,
                    "target_size": {"width": 256, "height": 256},
                }
                for target, name in [(image.id, "one"), ("one", "two"), ("one", "three")]
            ]
            snapshots = []

            async def render(deps, jobs, results, uploaded):
                snapshots.append((db.in_transaction(), [j["target_spec"]["from_stage_b_ref"] for j in jobs.values()]))
                if fail:
                    uploaded.append("partial.png")
                    raise RuntimeError("upload interrupted")
                return {k: {"ok": False, "error": "fixture"} for k in jobs}, uploaded

            monkeypatch.setattr(media_planning, "render_media_jobs", render)
            publish = AsyncMock()
            monkeypatch.setattr(batch_executor, "_safe_publish", publish)
            if fail:
                with pytest.raises(RuntimeError, match="upload interrupted"):
                    await execute_canvas_ops_batch(deps=deps, ops=ops)
                deps.storage.delete.assert_awaited_once_with("partial.png")
                publish.assert_not_awaited()
            else:
                await execute_canvas_ops_batch(deps=deps, ops=ops)
                assert snapshots == [(False, [None, "__inplace_0", "__inplace_1"])]
    finally:
        await engine.dispose()


async def test_revert_preserves_manual_job_and_reverses_other_edits_once(tmp_path, monkeypatch):
    from app.agents.ops.changeset import revert_run_changeset
    from app.models.direct_job import DirectJob
    from app.services import direct_jobs

    _patch_redis_and_sse(monkeypatch)
    engine, maker = await _make_strict_fk_db(tmp_path, "revert.db")
    try:
        async with maker() as db:
            canvas = Canvas(title="undo")
            db.add(canvas)
            await db.flush()
            owned = CanvasNode(canvas_id=canvas.id, node_type="image")
            other = CanvasNode(canvas_id=canvas.id, node_type="text", title="after")
            db.add_all([owned, other])
            await db.flush()
            changes = [
                {"kind": "create_node", "node_id": owned.id, "after_version": owned.version},
                {
                    "kind": "update_node",
                    "node_id": other.id,
                    "before": {"title": "before"},
                    "after_version": other.version,
                },
                {
                    "kind": "update_node",
                    "node_id": other.id,
                    "before": {"title": "middle"},
                    "after_version": other.version,
                },
            ]
            thread = Thread(canvas_id=canvas.id)
            db.add(thread)
            await db.flush()
            run = AgentRun(
                canvas_id=canvas.id, thread_id=thread.id, status="completed", goal="test", state={"changeset": changes}
            )
            db.add(run)
            await db.flush()
            reply = Message(
                thread_id=thread.id, sender_role="assistant", content="done", metadata_json={"run_id": run.id}
            )
            db.add(reply)
            await db.commit()
            job, _ = await direct_jobs.reserve(
                db, owned.id, "usr", "req", "hash", {}, validated_target=direct_jobs.target_key(owned), busy=False
            )
            result = await revert_run_changeset(db=db, run=run)
            assert result["reverted"] == 2
            assert [item["node_id"] for item in result["skipped"]] == [owned.id]
            replay = await revert_run_changeset(db=db, run=run)
            assert replay["reverted"] == 0 and replay["finished"]
            assert replay["revert_summary"] == result["revert_summary"]
            async with maker() as observer:
                assert result["finished"]
                summary = (await observer.get(Message, reply.id)).metadata_json["revert_summary"]
                assert (
                    summary
                    == result["revert_summary"]
                    == (await observer.get(AgentRun, run.id)).state["revert_summary"]
                )
                assert summary["restored"] == 2 and summary["skipped"] == 1
                assert summary["retained"][0]["node_id"] == owned.id
                assert (await observer.get(CanvasNode, other.id)).title == "before"
                assert (await observer.get(CanvasNode, owned.id)).status == "queued"
                assert (await observer.get(DirectJob, job.id)).status == "queued"
    finally:
        await engine.dispose()


async def test_cancel_during_second_upload_cleans_the_first_tile(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from app.agents.ops import batch_executor
    from app.services import image_studio

    _patch_redis_and_sse(monkeypatch)
    monkeypatch.setattr("app.agents.canvas_ops.is_node_locked", AsyncMock(return_value=False))
    monkeypatch.setattr(image_studio, "load_studio_media_bytes_sync", lambda *a, **kw: (b"image", "image/png"))
    monkeypatch.setattr(image_studio, "process_image_studio_sync", lambda *a, **kw: [(b"tile", 2, 2, "image/png")] * 4)
    publish = AsyncMock()
    monkeypatch.setattr(batch_executor, "_safe_publish", publish)
    engine, maker = await _make_strict_fk_db(tmp_path, "cancel.db")
    try:
        async with maker() as db:
            canvas = Canvas(title="cancel")
            db.add(canvas)
            await db.flush()
            image = CanvasNode(
                canvas_id=canvas.id, node_type="image", status="done", output={"url": "https://example.com/src.png"}
            )
            db.add(image)
            await db.commit()
            store = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
            put = store.put_bytes
            uploaded = []

            async def interrupt(*args, **kwargs):
                if uploaded:
                    raise asyncio.CancelledError
                stored = await put(*args, **kwargs)
                uploaded.append(stored.object_key)
                return stored

            monkeypatch.setattr(store, "put_bytes", interrupt)
            deps = AgentDeps(db=db, canvas_id=canvas.id, models=AsyncMock(), storage=store)
            before = deps.aliases.snapshot()
            with pytest.raises(asyncio.CancelledError):
                await execute_canvas_ops_batch(
                    deps=deps, ops=[{"op": "image_process", "target": image.id, "mode": "split_grid"}]
                )
            assert len(uploaded) == 1 and await store.get_bytes(uploaded[0]) is None
            assert deps.aliases.snapshot() == before
            publish.assert_not_awaited()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_canvas_tool_chain_preserves_group_history_and_locked_source(tmp_path, monkeypatch):
    _patch_redis_and_sse(monkeypatch)
    engine, maker = await _make_strict_fk_db(tmp_path, "tool_chain.db")
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker)
    try:
        async with maker() as db:
            c = Canvas(title="canvas", settings={})
            db.add(c)
            await db.flush()
            for k, kind in [("txt", "text"), ("pic", "image")]:
                db.add(
                    CanvasNode(
                        canvas_id=c.id,
                        title=k,
                        node_type=kind,
                        position_x=80,
                        position_y=100,
                        status="done",
                        config={},
                        output=({"text": "s"} if k == "txt" else {"url": "/static/storage/local.png"}),
                    )
                )
            await db.commit()
            deps = AgentDeps(
                db=db,
                canvas_id=c.id,
                thread_id="",
                run_id="",
                goal="测试",
                models=get_registry_for_credentials(deepseek_api_key="test-only", ark_api_key="test-only"),
                storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media"))),
                aliases=AliasRegistry(),
                cost=RunCostTracker(),
            )

            async def op(name, **kw):
                value = await execute_canvas_ops_batch(deps=deps, ops=[dict(op=name, **kw)])
                assert value["ok"] is (name != "unlock"), value
                await db.refresh(c)

            await op("rename_canvas", title="review")
            assert c.title == "review"
            await op("duplicate_node", target="txt", title="duplicate")
            await op("move_nodes", targets=["txt"], dx=50, dy=10)
            await op("group", members=["txt", "duplicate"], title="g1")
            await op("update_group", target="g1", title="g2")
            await op("ungroup", target="g2")
            await op("add_comment", text="test", target="txt")
            cid = c.settings["comments"][0]["id"]
            await op("resolve_comment", comment_id=cid)
            await op("reopen_comment", comment_id=cid)
            for kind in (
                "image_studio_prompt",
                "multi_angle",
                "relight",
                "erase",
                "cutout",
            ):
                await op(kind, target="pic")
            await op("lock", targets=["txt"])
            await op("unlock", targets=["txt"])
            nodes = (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == c.id))).all()
            assert len(nodes) == 8
            assert not any(n.config.get("is_group") for n in nodes)
            txt = next(n for n in nodes if n.title == "txt")
            assert txt.position_x == 130 and txt.config.get("locked")
    finally:
        await engine.dispose()
