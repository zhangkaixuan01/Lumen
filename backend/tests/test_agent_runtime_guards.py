"""Agent steer, lease, graph, replay and recovery boundaries. No live provider or Redis required."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arq import Retry
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolReturnPart
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.deps import AgentDeps
from app.agents.generation_targets import generation_snapshot, lock_generation_targets
from app.agents.ops import changeset
from app.agents.ops.event_snapshots import _edge_snapshot
from app.agents.steer_state import apply_steer_preferences
from app.agents.tools import common, generation_tools
from app.api.v1 import runs
from app.core import redis
from app.core.config import Settings
from app.models import Base, Canvas, Message, UsageAuditLog
from app.models.canvas import CanvasEdge, CanvasNode
from app.models.direct_job import DirectJob
from app.models.task import AgentRun, TaskItem
from app.models.thread import Thread
from app.orchestration import agent_runner, lease, recovery, session_completion, session_progress, task_executor
from app.orchestration.approval_scope import load_scope
from app.orchestration.recovery_tasks import polling_payload, waiting_batches
from app.providers.registry import ModelRegistry


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/turns.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(agent_runner, "get_session_factory", lambda: factory)
    monkeypatch.setattr(agent_runner, "is_run_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(runs, "_check_run_lease_fail_closed", AsyncMock(return_value=False))
    monkeypatch.setattr(lease, "save_run_messages_checkpoint", AsyncMock(return_value=False))
    monkeypatch.setattr(lease, "delete_run_messages_checkpoint", AsyncMock())
    monkeypatch.setattr(generation_tools, "is_nodes_locked_batch", AsyncMock(return_value=set()))
    monkeypatch.setattr(generation_tools, "emit_step", AsyncMock())
    for mod in (lease, changeset, generation_tools, common, session_completion, task_executor, runs, recovery):
        monkeypatch.setattr(mod, "_safe_publish", AsyncMock())
    for mod in (session_completion, generation_tools, recovery, runs):
        monkeypatch.setattr(mod, "get_arq_pool", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(redis, "set_run_cancelled", AsyncMock())
    monkeypatch.setattr(redis, "set_task_cancelled", AsyncMock())
    monkeypatch.setattr(task_executor, "_safe_set_task_cancelled", AsyncMock())
    try:
        yield factory
    finally:
        await engine.dispose()


async def scene(db, *, status="running", modality="image"):
    canvas = Canvas(title="test")
    db.add(canvas)
    await db.flush()
    thread = Thread(canvas_id=canvas.id, title="test")
    node = CanvasNode(canvas_id=canvas.id, node_type=modality, title="target")
    db.add_all([thread, node])
    await db.flush()
    run = AgentRun(
        canvas_id=canvas.id,
        thread_id=thread.id,
        goal="test",
        status=status,
        state={"lease_epoch": 1, "run_config": {"generation_mode": "auto", "web_search": True}},
    )
    db.add(run)
    await db.commit()
    deps = AgentDeps(
        db=db,
        canvas_id=canvas.id,
        thread_id=thread.id,
        run_id=run.id,
        lease_epoch=1,
        allow_sandbox=True,
        generation_mode="auto",
        web_search_enabled=True,
        storage=AsyncMock(),
        models=ModelRegistry(Settings()),
    )
    deps.aliases.register_node(node)
    return run, node, deps


def task_for(run, node, *, status="ready", payload=None):
    return TaskItem(
        canvas_id=run.canvas_id,
        run_id=run.id,
        target_node_id=node.id,
        title=node.title,
        instruction="draw",
        status=status,
        result_payload=payload or {},
        assigned_agent=f"{node.node_type}_agent",
    )


@pytest.mark.parametrize("mode", ["smart", "manual"])
@pytest.mark.parametrize("channel", ["tool", "resume"])
async def test_steer_changes_actual_generation_mode_and_survives_metadata_checkpoint(sessions, mode, channel):
    async with sessions() as db:
        run, node, deps = await scene(db)
        item = {
            "message_id": "m1",
            "content": "改成夜景",
            "generation_mode": mode,
            "web_search": False,
            "thinking_effort": "high",
            "media_tier": "quality",
            "mcp_connector_ids": [],
        }
        run.state = {**run.state, "queued_steers": [item, item], "pending_wake_reason": "user_steer"}
        await db.commit()
        if channel == "tool":
            suffix = await common._drain_steers_suffix(deps)
            assert suffix.count("改成夜景") == 1
            assert await common._drain_steers_suffix(deps) == ""
        else:
            steers = await lease.drain_queued_steers(db, run.id, is_pg=False, lease_epoch=1)
            assert steers == [item]
            apply_steer_preferences(deps, steers)
        assert (deps.generation_mode, deps.web_search_enabled, deps.mcp_connector_ids) == (mode, False, [])
        assert (deps.media_tier, deps.thinking_effort) == ("quality", "high")
        result = await generation_tools.generate(
            SimpleNamespace(deps=deps, tool_call_id="g1"), [{"target": node.id, "prompt": "月光下的森林"}]
        )
        assert "异常" not in result and "无法" not in result
        assert node.config["prompt"] == "月光下的森林"
        assert node.status == ("idle" if mode == "manual" else "needs_review")
        generation_tools.get_arq_pool.assert_not_awaited()
        await lease._persist_run_state(run.id, deps)
        if channel == "tool":
            await lease._persist_run_state(run.id, deps, messages=[ModelResponse(parts=[])])
        async with sessions() as observer:
            latest = await observer.get(AgentRun, run.id)
            assert latest.state["in_flight_steers"] == [item]
            assert latest.state["run_config"]["generation_mode"] == mode
            assert latest.state["run_config"]["web_search"] is False
            assert await lease.drain_queued_steers(observer, run.id, is_pg=False, lease_epoch=0) == []
            assert await lease.drain_queued_steers(observer, run.id, is_pg=False, lease_epoch=1) == [item]
        messages = [ModelRequest(parts=[ToolReturnPart("generate", suffix if channel == "tool" else result)])]
        ok, state = await lease._persist_run_state(run.id, deps, messages=messages)
        assert ok and not state.get("in_flight_steers")
        assert await lease.drain_queued_steers(db, run.id, is_pg=False, lease_epoch=1) == []


@pytest.mark.parametrize("competing", ["pending", "running", "direct", "edit", "version", "needs_review"])
async def test_stale_agent_preflight_cannot_steal_a_target(sessions, competing):
    async with sessions() as db:
        run, node, _ = await scene(db)
        snapshot = {node.id: generation_snapshot(node)}
        async with sessions() as editor:
            other = await editor.get(CanvasNode, node.id)
            if competing == "direct":
                editor.add(
                    DirectJob(
                        node_id=node.id,
                        user_id="other",
                        request_id="request",
                        payload_hash="a",
                        input_hash="b",
                        status="queued",
                        deadline=datetime.now(UTC),
                    )
                )
            elif competing == "edit":
                other.config = {"prompt": "preserved"}
            elif competing == "version":
                other.output = {**(other.output or {}), "active_version": 2, "active_version_id": "changed"}
            elif competing == "needs_review":
                other.status = "needs_review"
            else:
                second = AgentRun(canvas_id=run.canvas_id, goal="other", status="running")
                editor.add(second)
                await editor.flush()
                editor.add(task_for(second, other, status=competing))
            await editor.commit()
        with pytest.raises(ValueError, match="目标节点"):
            await lock_generation_targets(db, run.canvas_id, snapshot)
        await db.rollback()


@pytest.mark.parametrize("old_owner", [True, False])
@pytest.mark.parametrize("cascade", [True, False])
async def test_cancel_edge_rollback_is_scoped_to_owner_including_legacy(sessions, old_owner, cascade):
    async with sessions() as db:
        run, node, _ = await scene(db)
        source = CanvasNode(canvas_id=run.canvas_id, node_type="image")
        db.add(source)
        await db.flush()
        task = task_for(run, node)
        root = task_for(run, source) if cascade else task
        edge = CanvasEdge(
            canvas_id=run.canvas_id,
            source_node_id=source.id,
            target_node_id=node.id,
            edge_meta={"auto_dependency": True},
        )
        db.add_all([task, root, edge])
        await db.flush()
        if cascade:
            task.depends_on = [root.id]
        entry = {"kind": "create_edge", "edge_id": edge.id, "after_edge": _edge_snapshot(edge)}
        if old_owner:
            entry["task_id"] = "previous"
        elif not cascade:
            entry["task_id"] = task.id
        run.state = {**run.state, "changeset": [entry]}
        await db.commit()
        eid = edge.id
        await runs._cancel_single_task_for_run(db, canvas_id=run.canvas_id, run=run, task=root)
        assert task.status == "cancelled"
        assert bool(await db.get(CanvasEdge, eid)) == old_owner
        assert bool(run.state["changeset"]) == old_owner
        removed = [
            c.args[1].data["edge_ids"]
            for c in task_executor._safe_publish.await_args_list
            if c.args[1].type == "canvas.remove"
        ]
        assert removed == ([] if old_owner else [[eid]])


@pytest.mark.parametrize("has_changes", [False, True])
@pytest.mark.parametrize("paid", [False, True])
async def test_revert_commit_failure_and_success_reconcile_reply(sessions, monkeypatch, has_changes, paid):
    async with sessions() as db:
        run, node, _ = await scene(db, status="completed")
        task = task_for(run, node, payload={"estimated_cny": 8})
        db.add(task)
        await db.flush()
        rid, tid = run.id, task.id
        run.state = {
            **run.state,
            "generation_outcomes": {"pending": 1},
            "cost": {"reserved_cny": 8},
            "changeset": [{"kind": "generate", "node_id": node.id, "task_id": tid}] if has_changes else [],
        }
        reply = Message(
            thread_id=run.thread_id,
            sender_role="assistant",
            metadata_json={"run_id": rid, "generation_outcomes": {"pending": 1}},
        )
        db.add(reply)
        if paid:
            db.add(
                UsageAuditLog(
                    run_id=rid,
                    provider="mock",
                    model_id="test",
                    task_item_id=tid,
                    category="image",
                    status="success",
                    cost_basis="exact_usage",
                    cost_cny=Decimal("2"),
                )
            )
        await db.commit()
        reply_id = reply.id
        with monkeypatch.context() as fail:
            fail.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
            with pytest.raises(RuntimeError, match="commit failed"):
                await changeset.revert_run_changeset(db=db, run=run)
            await db.rollback()
        redis.set_run_cancelled.assert_not_awaited()
        redis.set_task_cancelled.assert_not_awaited()
        changeset._safe_publish.assert_not_awaited()
        run = await db.get(AgentRun, rid)
        assert (await db.get(TaskItem, tid)).status == "ready"
        await changeset.revert_run_changeset(db=db, run=run)
        redis.set_run_cancelled.assert_awaited_once_with(rid)
        redis.set_task_cancelled.assert_awaited_once_with(tid)
        async with sessions() as observer:
            state = (await observer.get(AgentRun, rid)).state
            assert state["generation_outcomes"] == {"cancelled": 1}
            assert state["cost"]["reserved_cny"] == 0
            assert state["cost"]["spent_cny"] == (2 if paid else 0)
            metadata = (await observer.get(Message, reply_id)).metadata_json
            assert metadata["reverted"] and metadata["generation_outcomes"] == {"cancelled": 1}
            assert metadata["cost_cny"] == state["cost"]["spent_cny"]
        costs = [c.args[1].data for c in changeset._safe_publish.await_args_list if c.args[1].type == "run.cost"]
        assert len(costs) == 1 and costs[0]["generation_outcomes"] == {"cancelled": 1}


@pytest.mark.parametrize("existing", [True, False])
async def test_followup_reuses_the_original_slot_and_deduplicates(sessions, existing):
    async with sessions() as db:
        run, _, deps = await scene(db)
        steer = {"message_id": "m1", "content": "使用第二稿", "generation_mode": "manual", "web_search": False}
        run.state = {**run.state, "queued_steers": [steer, steer]}
        if existing:
            db.add(
                AgentRun(
                    canvas_id=run.canvas_id,
                    thread_id=run.thread_id,
                    goal="joined",
                    status="planning",
                    state={"queued_steers": [steer]},
                )
            )
        await db.commit()
        assert await session_completion.conclude_run(
            db=db, get_session_factory=lambda: sessions, run=run, deps=deps, reply_text="ok", lease_epoch=1
        )
        assert not run.state["queued_steers"]
        active = (await db.scalars(select(AgentRun).where(AgentRun.status == "planning"))).one()
        if existing:
            assert active.state["queued_steers"] == [steer]
        else:
            cfg = active.state["run_config"]
            assert active.goal == "使用第二稿" and cfg["generation_mode"] == "manual"
            assert cfg["web_search"] is False and cfg["steered_message_ids"] == ["m1"]


@pytest.mark.parametrize("promised", [False, True])
async def test_replacing_a_different_approval_respects_review_promises(sessions, promised):
    async with sessions() as db:
        run, node, deps = await scene(db)
        task = task_for(run, node, status="running")
        db.add(task)
        await db.commit()
        deps.active_generation_task_ids = [task.id]
        if promised:
            await generation_tools.await_generations(SimpleNamespace(deps=deps))
            _, state = await lease._persist_run_state(run.id, deps)
            assert state["promised_review_task_ids"] == [task.id]
            deps.suspend_reason = None
        await session_progress.plan_wait(
            deps,
            resume_reason="approval_replaced",
            perceived_node_ids_in_turn=set(),
            turn_start_step_len=0,
            bg_terminal_at_start=set(),
        )
        assert deps.suspend_reason == ("waiting_generation" if promised else None)


async def test_approval_handles_edited_model_and_cascade_revision(sessions):
    async with sessions() as db:
        run, node, _ = await scene(db, status="waiting_approval")
        parent = task_for(run, node, status="pending", payload={"awaiting_approval": True})
        db.add(parent)
        await db.flush()
        child = task_for(run, node, status="pending", payload={"awaiting_approval": True})
        child.depends_on = [parent.id]
        db.add(child)
        await db.commit()
        selected = await load_scope(db, run, [child.id], None, lock=False)
        assert not selected.approved and {t.id for t in selected.cancelled} == {child.id, parent.id}
        initial = (await load_scope(db, run, None, None, lock=False)).revision()
        async with sessions() as editor:
            (await editor.get(CanvasNode, node.id)).config = {"model": "new-model"}
            await editor.commit()
        refreshed = await load_scope(db, run, None, None, lock=True)
        assert refreshed.revision() != initial
        assert refreshed.nodes[node.id].config["model"] == "new-model"
        await db.rollback()


async def test_delayed_reception_and_old_epoch_never_drive_the_model(sessions, monkeypatch):
    from app.workers import arq_worker

    monkeypatch.setattr(arq_worker, "get_session_factory", lambda: sessions)
    execute = AsyncMock()
    monkeypatch.setattr(arq_worker, "run_canvas_agent_session", execute)
    async with sessions() as db:
        run, _, _ = await scene(db, status="waiting_approval")
        assert (await arq_worker.job_run_reception({}, run.id))["status"] == "lease_superseded"
        run.status = "running"
        run.state = {"lease_epoch": 2, "pending_wake_reason": "user_steer"}
        await db.commit()
        for reason in (None, "user_steer", "crash_recovery"):
            result = await arq_worker.job_run_reception({}, run.id, resume_reason=reason, expected_epoch=1)
            assert result["status"] == "lease_superseded"
        execute.assert_not_awaited()


class Stream:
    def __init__(self, size, first=1):
        self.first = first
        self.last = size

    async def xrevrange(self, _key, count):
        return [(f"{self.last}-0", {})] if self.last else []

    async def xrange(self, _key, *, min, max, count):
        start = self.first if min == "-" else int(min.lstrip("(").split("-")[0]) + int(min.startswith("("))
        end = int(max.split("-")[0]) if max != "+" else self.last
        return [
            (f"{i}-0", {"payload": json.dumps({"type": "run.completed" if i == self.last else "agent.step"})})
            for i in range(start, start + count)
            if self.first <= i <= end
        ]


@pytest.mark.parametrize("count", [4999, 5000, 5001])
@pytest.mark.parametrize("overflow", [False, True])
async def test_sse_replay_drains_the_snapshot_tail_before_pubsub(monkeypatch, count, overflow):
    stream = Stream(0 if overflow else count)
    queue = asyncio.Queue()
    hub = AsyncMock()
    hub.subscribe.return_value = queue, True
    monkeypatch.setattr(redis, "_get_canvas_hub", lambda: hub)
    monkeypatch.setattr(redis, "get_redis", lambda: stream)
    events = redis.stream_canvas_events("c", "0-0", block_ms=1)
    try:
        if overflow:
            queue.put_nowait((None, True, {"type": "delta"}))
            assert (await anext(events))[0] is None
            stream.last = count
            queue.put_nowait(redis._HUB_OVERFLOW_SENTINEL)
        queue.put_nowait((f"{count}-0", False, {"type": "run.completed"}))
        queue.put_nowait((f"{count + 1}-0", False, {"type": "new"}))
        result = [await anext(events) for _ in range(count + 1)]
        assert [rid for rid, _ in result] == [f"{i}-0" for i in range(1, count + 2)]
        assert sum(ev["type"] == "run.completed" for _, ev in result) == 1
    finally:
        await events.aclose()
    hub._unsubscribe_shielded.assert_awaited_once()


@pytest.mark.parametrize(("size", "first", "cursor"), [(10001, 1, "0-0"), (90, 60, "10-0")])
async def test_sse_explicit_snapshot_request_on_missing_prefix_or_excess(monkeypatch, size, first, cursor):
    monkeypatch.setattr(redis, "get_redis", lambda: Stream(size, first))
    replay = await redis._canvas_catchup("c", "key", cursor)
    assert replay == [(f"{size}-0", {"type": "canvas.patch", "canvas_id": "c", "data": {"resync": True}})]


@pytest.mark.parametrize("stop_at", ["ready", "claim", "timeout", "finish", "force"])
async def test_first_stop_preserves_only_accepted_polls_until_force(sessions, monkeypatch, stop_at):
    monkeypatch.setattr(runs, "get_editable_canvas", AsyncMock(return_value=object()))
    monkeypatch.setattr(runs, "can_manage_canvas", AsyncMock(return_value=True))
    monkeypatch.setattr(task_executor, "is_task_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(task_executor, "_acquire_concurrency_claim_lock", AsyncMock())
    monkeypatch.setattr(task_executor, "_release_concurrency_claim_lock", AsyncMock())
    monkeypatch.setattr(task_executor, "_try_wake_run_if_ready", AsyncMock())
    async with sessions() as db:
        run, node, deps = await scene(db, status="waiting_generation", modality="video")
        node.status = "queued"
        payload = {
            "provider_task_id": "paid",
            "provider_key": "volcengine",
            "model_spec": "volcengine:doubao-seedance-2-5-flash",
        }
        task = task_for(run, node, payload=payload)
        task.progress = 62
        sibling = task_for(run, node, payload={"provider_task_id": "  "})
        db.add_all([task, sibling])
        await db.commit()
        rid, cid, tid, sid = run.id, run.canvas_id, task.id, sibling.id

    async def stop():
        async with sessions() as db:
            return await runs.stop_reception_run(
                cid, rid, force=stop_at == "force", payload=None, current_user=SimpleNamespace(id="owner"), db=db
            )

    calls = []

    async def poll(**kwargs):
        calls.append(kwargs["resume_provider_task_id"])
        if stop_at == "timeout" and len(calls) == 1:
            raise TimeoutError("transient poll timeout")
        return {"url": "result"}

    monkeypatch.setattr(task_executor, "execute_node_directly", poll)
    stopped = await stop() if stop_at in ("ready", "force") else None

    async def observe_run_stop(_rid):
        nonlocal stopped
        if stopped is None and (stop_at == "claim" or calls):
            stopped = await stop()
        return stopped is not None

    monkeypatch.setattr(agent_runner, "is_run_cancelled", observe_run_stop)

    async def execute():
        return await task_executor.execute_generation_task(task_id=tid, models=deps.models, storage=deps.storage)

    if stop_at == "timeout":
        with pytest.raises(Retry):
            await execute()
    result = await execute()
    async with sessions() as db:
        task = await db.get(TaskItem, tid)
        assert (await db.get(TaskItem, sid)).status == "cancelled"
        assert (await db.get(AgentRun, rid)).status == "cancelled"
        assert redis.set_run_cancelled.await_count == 1
        cancelled = {call.args[0] for call in redis.set_task_cancelled.await_args_list}
        if stop_at == "force":
            assert task.status == "cancelled" and stopped["landing_count"] == 0
            assert cancelled == {tid, sid} and not calls
            return
        assert task.status == "completed" and result.get("graceful_landed")
        assert stopped["landing_count"] == 1 and cancelled == {sid}
        assert calls == ["paid"] * (2 if stop_at == "timeout" else 1)
        task_executor._try_wake_run_if_ready.assert_not_awaited()
        if stop_at in ("ready", "claim"):
            events = [call.args[1] for call in runs._safe_publish.await_args_list]
            landing = {e.type: e.data for e in events if e.data.get("graceful_landing")}
            assert landing["task.item.updated"]["status"] == "ready"
            assert landing["task.item.updated"]["progress"] == 62
            assert landing["node.status"]["status"] == "queued"


@pytest.mark.parametrize("mode", ["accepted", "no_id", "force", "exhausted", "mismatch"])
async def test_recovery_requeues_only_known_paid_video_polls(sessions, monkeypatch, mode):
    monkeypatch.setattr(recovery, "_check_nodes_locked_batch_fail_closed", AsyncMock(return_value=set()))
    monkeypatch.setattr(recovery, "is_task_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(recovery, "_try_wake_run_if_ready", AsyncMock(return_value=False))
    monkeypatch.setattr(recovery, "_filter_active_runs_needing_recovery", AsyncMock(return_value=[]))
    monkeypatch.setattr(recovery, "get_redis", lambda: AsyncMock())
    async with sessions() as db:
        run, node, _ = await scene(db, status="completed", modality="video")
        node.status = "generating"
        payload = {"provider_task_id": "paid", "provider_key": "volcengine", "model_spec": "volcengine:video"}
        if mode == "no_id":
            payload.pop("provider_task_id")
        elif mode == "force":
            payload["force_abandoned"] = True
        elif mode == "exhausted":
            payload["transient_retries"] = 2
        elif mode == "mismatch":
            payload["_video_poll_snapshot"] = {"task_id": "other", "provider": "volcengine", "model_id": "video"}
        task = task_for(run, node, status="running", payload=payload)
        task.updated_at = task.created_at = datetime.now(UTC) - timedelta(minutes=10)
        task.progress = 50
        db.add(task)
        await db.commit()
        await recovery.recover_orphaned_work()
        await db.refresh(task)
        await db.refresh(node)
        if mode == "accepted":
            assert task.status == "ready" and node.status == "queued"
            assert task.progress == 50 and task.result_payload["provider_task_id"] == "paid"
            assert task.result_payload["transient_retries"] == 1
            recovery.get_arq_pool.return_value.enqueue_job.assert_awaited_once_with(
                "job_execute_generation_task", task.id, _job_id=f"gen_{task.id}"
            )
        else:
            assert task.status == "failed"
            assert polling_payload(payload, max_retries=2) is None
            recovery.get_arq_pool.return_value.enqueue_job.assert_not_awaited()


async def test_recovery_scan_probes_a_hundred_waiting_runs_in_two_queries(sessions):
    async with sessions() as db:
        run, node, _ = await scene(db, status="waiting_generation")
        waiting = [run] + [
            AgentRun(canvas_id=run.canvas_id, goal="wait", status="waiting_generation") for _ in range(99)
        ]
        db.add_all(waiting)
        await db.flush()
        db.add_all([task_for(owner, node) for owner in waiting for _ in range(10)])
        await db.commit()
        queries = []
        event.listen(db.get_bind(), "before_cursor_execute", lambda _, __, statement, *args: queries.append(statement))
        # Compare the original query shape on precisely the same rows. This counts only the scan,
        # excluding Redis, mutations, rechecks under lock and enqueueing.
        prior = {}
        for rid in await db.scalars(select(AgentRun.id).where(AgentRun.status == "waiting_generation")):
            tasks = await db.scalars(select(TaskItem).where(TaskItem.run_id == rid))
            prior[rid] = {t.id: t.status for t in tasks}
        assert len(queries) == 101
        await db.commit()
        queries.clear()
        rows = []
        async for row in waiting_batches(db):
            assert not db.in_transaction()
            rows.append(row)
        assert len(rows) == 100 and all(len(row[-1]) == 10 for row in rows)
        assert {rid: {t.id: t.status for t in tasks} for rid, _, _, _, tasks in rows} == prior
        assert len(queries) == 2
        assert all("task_items.instruction" not in query and "agent_runs.goal" not in query for query in queries)
        assert len([row async for row in waiting_batches(db, page_size=29)]) == 100


@pytest.mark.parametrize("status", ["running", "waiting_generation", "waiting_approval"])
async def test_steering_api_carries_explicit_false_and_empty_settings(sessions, status, monkeypatch):
    async with sessions() as db:
        run, _, _ = await scene(db, status=status)
        canvas = await db.get(Canvas, run.canvas_id)
        monkeypatch.setattr(runs, "get_editable_canvas", AsyncMock(return_value=canvas))
        monkeypatch.setattr(runs, "require_user_credentials_for_generation", lambda *args, **kwargs: None)
        monkeypatch.setattr(runs, "registry_for_user", lambda *args: None)
        request = runs.TriggerRunRequest(
            message="新要求",
            thread_id=run.thread_id,
            generation_mode="manual",
            web_search=False,
            thinking_effort="low",
            media_tier="quality",
            mcp_connector_ids=[],
        )
        result = await runs.start_reception_run(
            run.canvas_id, request, current_user=SimpleNamespace(id="owner", preferences={}), db=db
        )
        assert result.run_id == run.id
        await db.refresh(run)
        settings = run.state["run_config"] if status == "waiting_approval" else run.state["queued_steers"][0]
        assert settings["generation_mode"] == "manual"
        assert settings["web_search"] is False and settings["mcp_connector_ids"] == []
        assert settings["thinking_effort"] == "low" and settings["media_tier"] == "quality"
        if status != "running":
            job = runs.get_arq_pool.return_value.enqueue_job.await_args
            assert job.kwargs["expected_epoch"] == 1


async def test_generation_interleaving_preserves_first_draft_when_second_run_is_valid(sessions, monkeypatch):
    async with sessions() as db:
        run, node, deps = await scene(db)
        nid = node.id
        original_lock = generation_tools.lock_turn

        async def other_commit(owner):
            async with sessions() as editor:
                other = AgentRun(canvas_id=owner.canvas_id, goal="first draft", status="waiting_approval")
                editor.add(other)
                await editor.flush()
                target = await editor.get(CanvasNode, nid)
                target.config = {"prompt": "first draft"}
                target.status = "needs_review"
                editor.add(task_for(other, target, status="pending", payload={"awaiting_approval": True}))
                await editor.commit()
            await original_lock(owner)

        monkeypatch.setattr(generation_tools, "lock_turn", other_commit)
        deps.generation_mode = "smart"
        outcome = await generation_tools.generate(
            SimpleNamespace(deps=deps), [{"target": nid, "prompt": "second draft"}]
        )
        assert "目标节点已变更" in outcome
        async with sessions() as editor:
            target = await editor.get(CanvasNode, nid)
            assert target.config == {"prompt": "first draft"}
            assert (await editor.scalars(select(TaskItem))).one().run_id != deps.run_id


async def test_single_cancel_commit_failure_emits_no_edge_removal(sessions, monkeypatch):
    async with sessions() as db:
        run, node, _ = await scene(db)
        source = CanvasNode(canvas_id=run.canvas_id, node_type="image")
        task = task_for(run, node)
        db.add_all([source, task])
        await db.flush()
        edge = CanvasEdge(canvas_id=run.canvas_id, source_node_id=source.id, target_node_id=node.id)
        db.add(edge)
        await db.flush()
        eid, tid = edge.id, task.id
        run.state = {**run.state, "changeset": [{"kind": "create_edge", "task_id": tid, "edge_id": eid}]}
        await db.commit()
        monkeypatch.setattr(db, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
        with pytest.raises(RuntimeError, match="commit failed"):
            await runs._cancel_single_task_for_run(db, canvas_id=run.canvas_id, run=run, task=task)
        await db.rollback()
        async with sessions() as observer:
            assert await observer.get(CanvasEdge, eid)
            assert (await observer.get(TaskItem, tid)).status == "ready"
        task_executor._safe_publish.assert_not_awaited()
        redis.set_task_cancelled.assert_not_awaited()


async def test_stream_reset_replaces_a_cursor_ahead_of_the_new_head(monkeypatch):
    queue, hub = asyncio.Queue(), AsyncMock()
    hub.subscribe.return_value = queue, True
    monkeypatch.setattr(redis, "_get_canvas_hub", lambda: hub)
    monkeypatch.setattr(redis, "get_redis", lambda: Stream(7))
    events = redis.stream_canvas_events("c", "100-0", block_ms=1)
    try:
        eid, reset = await anext(events)
        assert eid == "7-0" and reset["data"]["resync"]
        queue.put_nowait(("8-0", False, {"type": "new"}))
        assert (await anext(events))[0] == "8-0"
    finally:
        await events.aclose()


@pytest.mark.parametrize("kind", ["provider", "model_id", "task_id"])
def test_recovered_poll_must_match_the_accepted_snapshot(kind):
    payload = {
        "provider_task_id": "p",
        "model_spec": "dashscope:video",
        "provider_key": "dashscope",
        "_video_poll_snapshot": {"task_id": "p", "provider": "dashscope", "model_id": "video"},
    }
    assert polling_payload(payload, max_retries=2)["provider_task_id"] == "p"
    payload["_video_poll_snapshot"][kind] = "mismatch"
    assert polling_payload(payload, max_retries=2) is None


async def test_ready_sweep_releases_reads_and_skips_concurrently_claimed_task(sessions, monkeypatch):
    monkeypatch.setattr(recovery, "_filter_active_runs_needing_recovery", AsyncMock(return_value=[]))
    monkeypatch.setattr(recovery, "_safe_set_task_cancelled", AsyncMock())
    async with sessions() as db:
        run, node, _ = await scene(db, status="completed")
        first, second = task_for(run, node), task_for(run, node)
        first.updated_at = second.updated_at = datetime.now(UTC) - timedelta(minutes=3)
        db.add_all([first, second])
        await db.commit()

        async def cancellation(tid):
            if tid == second.id:
                async with sessions() as worker:
                    (await worker.get(TaskItem, tid)).status = "running"
                    await worker.commit()
            return True

        monkeypatch.setattr(recovery, "is_task_cancelled", cancellation)
        await recovery.recover_orphaned_work()
        await db.refresh(first)
        await db.refresh(second)
        assert first.status == "cancelled" and second.status == "running"
        recovery._safe_set_task_cancelled.assert_awaited_once_with(first.id)


@pytest.mark.parametrize("winner", ["ready", "running", "completed", "sibling", "node_lock"])
async def test_stale_preclaim_cannot_cancel_the_winner(sessions, monkeypatch, winner):
    """Another delivery may have submitted, landed or stopped between the queue read and Redis."""
    monkeypatch.setattr(runs, "get_editable_canvas", AsyncMock(return_value=object()))
    monkeypatch.setattr(runs, "can_manage_canvas", AsyncMock(return_value=True))
    monkeypatch.setattr(task_executor, "is_task_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(task_executor, "_try_wake_run_if_ready", AsyncMock())
    monkeypatch.setattr(task_executor, "execute_node_directly", AsyncMock())
    async with sessions() as db:
        run, node, deps = await scene(db, status="waiting_generation", modality="video")
        node.status = "queued"
        task = task_for(run, node, payload={"explicitly_approved": True})
        db.add(task)
        await db.commit()
        rid, cid, nid, tid = run.id, run.canvas_id, node.id, task.id

    async def before_claim(_rid):
        async with sessions() as db:
            run, node = await db.get(AgentRun, rid), await db.get(CanvasNode, nid)
            selected = await db.get(TaskItem, tid)
            if winner == "sibling":
                selected = task_for(run, node)
                db.add(selected)
            selected.status = {"sibling": "ready", "node_lock": "running"}.get(winner, winner)
            selected.progress = 100 if winner == "completed" else 62
            selected.result_payload = {
                "provider_task_id": "paid",
                "provider_key": "volcengine",
                "model_spec": "volcengine:doubao-seedance-2-5-flash",
            }
            if winner == "node_lock":
                node.config = {"locked": True}
            node.status = {"running": "generating", "completed": "completed"}.get(selected.status, "queued")
            await db.commit()
            if winner == "node_lock":
                return False
            await runs.stop_reception_run(
                cid, rid, force=False, payload=None, current_user=SimpleNamespace(id="owner"), db=db
            )
            return True

    monkeypatch.setattr(agent_runner, "is_run_cancelled", before_claim)
    await task_executor.execute_generation_task(task_id=tid, models=deps.models, storage=deps.storage)
    async with sessions() as db:
        task = await db.get(TaskItem, tid)
        node = await db.get(CanvasNode, nid)
        assert task.status == {"sibling": "cancelled", "node_lock": "running"}.get(winner, winner)
        assert node.status == {"running": "generating", "node_lock": "generating", "completed": "completed"}.get(
            winner, "queued"
        )
        if winner in ("ready", "running"):
            assert task.result_payload.get("stop_after_land") and task.progress == 62
        task_executor._safe_set_task_cancelled.assert_not_awaited()
        task_executor.execute_node_directly.assert_not_awaited()


@pytest.mark.parametrize("ownership", ["own", "edited", "previous"])
async def test_force_abandon_after_regular_stop_preserves_other_edges(sessions, monkeypatch, ownership):
    monkeypatch.setattr(runs, "get_editable_canvas", AsyncMock(return_value=object()))
    monkeypatch.setattr(runs, "can_manage_canvas", AsyncMock(return_value=True))
    async with sessions() as db:
        run, node, _ = await scene(db, status="waiting_generation", modality="video")
        node.status = "queued"
        source = CanvasNode(canvas_id=run.canvas_id, node_type="image")
        db.add(source)
        await db.flush()
        edge = CanvasEdge(
            canvas_id=run.canvas_id,
            source_node_id=source.id,
            target_node_id=node.id,
            edge_meta={"auto_dependency": True},
        )
        db.add(edge)
        await db.flush()
        task = task_for(run, node, payload={"provider_task_id": "paid", "created_edge_ids": [edge.id]})
        db.add(task)
        await db.flush()
        entry = {
            "kind": "create_edge",
            "task_id": "old" if ownership == "previous" else task.id,
            "edge_id": edge.id,
            "after_edge": _edge_snapshot(edge),
        }
        if ownership == "edited":
            edge.edge_meta = {"updated_by_user": True}
        generate = {"kind": "generate", "task_id": task.id, "created_edge_ids": [edge.id]}
        run.state = {**run.state, "changeset": [entry, generate], "generation_outcomes": {"pending": 1}}
        await db.commit()
        cid, rid, tid, eid = run.canvas_id, run.id, task.id, edge.id

    async def stop(force):
        async with sessions() as db:
            return await runs.stop_reception_run(
                cid, rid, force=force, payload=None, current_user=SimpleNamespace(id="owner"), db=db
            )

    assert (await stop(False))["landing_count"] == 1
    async with sessions() as db:
        assert await db.get(CanvasEdge, eid)
    assert (await stop(True))["abandoned_count"] == 1
    async with sessions() as db:
        run = await db.get(AgentRun, rid)
        assert (await db.get(TaskItem, tid)).status == "cancelled"
        assert bool(await db.get(CanvasEdge, eid)) == (ownership != "own")
        assert run.state["changeset"] == ([entry] if ownership == "previous" else [])
        assert run.state["generation_outcomes"] == {"cancelled": 1}
    events = [call.args[1] for call in runs._safe_publish.await_args_list]
    assert [e.data["edge_ids"] for e in events if e.type == "canvas.remove"] == ([[eid]] if ownership == "own" else [])
    assert [e.data for e in events if e.type == "run.cost"][-1]["generation_outcomes"] == {"cancelled": 1}


async def test_steer_binds_unselected_numbered_version_and_keeps_exclusions(sessions):
    from app.agents.execution_scope import current_scope

    async with sessions() as db:
        run, node, deps = await scene(db)
        node.title = "场景图一"
        deps.aliases.register_node(node)
        second = CanvasNode(
            canvas_id=run.canvas_id,
            node_type="image",
            title="场景图二",
            output={"url": "active.png", "active_version": 2},
            version=3,
        )
        blocked = CanvasNode(canvas_id=run.canvas_id, node_type="image", title="禁用图")
        db.add_all([second, blocked])
        deps.latest_user_text = "不要使用禁用图。"
        run.state = {**run.state, "queued_steers": [{"message_id": "q", "content": "第二张例外，用暖色，其他仍旧。"}]}
        await db.commit()
        await common._drain_steers_suffix(deps)
        scope = current_scope(deps)
        assert scope.excluded == {blocked.id}
        assert scope.edit_base == second.id and scope.references == {node.id}
        scope.verify_current(second)
        second.output = {"url": "new.png", "active_version": 3}
        with pytest.raises(ValueError, match="v2.*v3"):
            scope.verify_current(second)


async def test_live_write_lease_rechecks_editor_permission_and_pending_steer(sessions):
    from app.agents.tool_lease import lock_turn
    from app.models.user import User

    async with sessions() as db:
        run, _, deps = await scene(db)
        user = User(username="scope-owner", nickname="owner", email="owner@example.test", password_hash="test")
        db.add(user)
        await db.flush()
        canvas = await db.get(Canvas, run.canvas_id)
        canvas.user_id = user.id
        deps.requester_user_id = user.id
        await db.commit()
        await lock_turn(deps)
        await db.commit()
        run.state = {**run.state, "queued_steers": [{"message_id": "new", "content": "停，别改画布。"}]}
        await db.commit()
        with pytest.raises(RuntimeError):
            await lock_turn(deps)
        await db.commit()
        run.state = {**run.state, "queued_steers": []}
        canvas.user_id = None
        await db.commit()
        with pytest.raises(RuntimeError):
            await lock_turn(deps)
