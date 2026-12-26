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
