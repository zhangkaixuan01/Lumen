"""Turn accounting and the commit/release windows of the two wait protocols."""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelResponse
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.deps import AgentDeps
from app.core.config import get_settings
from app.models import Base, Canvas
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Thread
from app.orchestration import agent_runner, session_steer, session_wait, task_executor
from app.orchestration.session_policy import after_tools, high_cost_scope, needs_generation_review
from app.orchestration.session_usage import Tokens, TurnUsage
from app.orchestration.session_wait import SessionWait
from app.orchestration.stream_throttler import DeltaStreamThrottler


def test_turn_usage_handles_partial_snapshots_and_distinct_attempts():
    meter = TurnUsage()
    snap = SimpleNamespace(
        input_tokens=10,
        output_tokens=3,
        cache_read_tokens=2,
        details={
            "reasoning_tokens": 2,
            "prompt_tokens_details": {
                "audio_tokens": 4,
                "video_tokens": 3,
                "cached_tokens_details": {"audio_tokens": 2, "video_tokens": 1},
            },
        },
    )
    assert meter.observe(snap) == Tokens(10, 2, 3, 2, 4, 2, 3, 1)
    assert meter.observe(SimpleNamespace(output_tokens=4)) == Tokens(output=1)
    assert meter.observe(snap) == Tokens()
    meter.start_attempt()
    assert meter.observe(snap) == Tokens(10, 2, 3, 2, 4, 2, 3, 1)
    assert meter.total == Tokens(20, 4, 7, 4, 8, 4, 6, 2)
    assert meter.total.payload()["details"] == {"video_tokens": 6, "cached_video_tokens": 2}
    assert meter.total.payload()["input_audio_tokens"] == 8
    msgs = [ModelResponse(parts=[], provider_response_id=i) for i in ("history", "a", "a", "b")]
    meter.collect_ids(msgs, 1)
    meter.collect_ids(msgs, 1)
    assert meter.request_ids == ["a", "b"]


def test_turn_decisions_respect_explicit_approval_and_perceived_results():
    def task(tid, amount=0, parents=(), approved=False):
        return SimpleNamespace(
            id=tid,
            depends_on=list(parents),
            target_node_id=tid,
            status="pending",
            result_payload={"estimated_cny": amount, "explicitly_approved": approved},
        )

    rows = [
        task("c", parents=["b"]),
        task("b", parents=["a"]),
        task("a", 100),
        task("d", 100, approved=True),
        task("e", 10),
    ]
    assert high_cost_scope(rows) == ({"a"}, {"a", "b", "c"})
    rows[0].status = "completed"
    rows[1].status = "failed"
    assert needs_generation_review(rows[:2], {"c"}, set())
    assert needs_generation_review(rows[:2], set(), {"b"})
    assert not needs_generation_review(rows[:2], {"c"}, {"b"})
    assert needs_generation_review(rows[:3], {"c"}, {"b"})
    assert after_tools("cancelled", True) == "cancelled"
    assert after_tools("budget_exhausted", False) == "budget_exhausted"
    assert after_tools(None, False) == "continue"


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    pg = os.environ.get("LUMEN_TEST_POSTGRES") == "1"
    settings = get_settings()
    if pg:
        assert settings.app_env == "test" and settings.database_url.startswith("postgresql+asyncpg://")
    engine = create_async_engine(settings.database_url if pg else f"sqlite+aiosqlite:///{tmp_path}/test.db")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    if not pg:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(agent_runner, "get_session_factory", lambda: factory)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.parametrize("kind", ["generation", "approval"])
@pytest.mark.parametrize("arrival", ["before_save", "before_release", "after_release", "new_epoch"])
async def test_wait_rechecks_steers_without_touching_a_new_lease(sessions, monkeypatch, kind, arrival):
    factory = sessions
    pool = AsyncMock()
    events = []

    async def emit(cid, event):
        events.append(event.type)

    monkeypatch.setattr(agent_runner, "publish_canvas_event", emit)
    monkeypatch.setattr(session_steer, "set_task_cancelled", AsyncMock())
    for module in (session_steer, session_wait):
        monkeypatch.setattr(module, "get_arq_pool", AsyncMock(return_value=pool))
    async with factory() as db:
        cvs = Canvas(title="wait")
        db.add(cvs)
        await db.flush()
        thread = Thread(canvas_id=cvs.id, role="reception_desk", title="test")
        gated = kind == "approval"
        node = CanvasNode(canvas_id=cvs.id, node_type="text", status="needs_review" if gated else "queued")
        db.add_all([thread, node])
        await db.flush()
        run = AgentRun(
            canvas_id=cvs.id, thread_id=thread.id, goal="original", status="running", state={"lease_epoch": 1}
        )
        db.add(run)
        await db.flush()
        task = TaskItem(
            run_id=run.id,
            canvas_id=cvs.id,
            title="task",
            assigned_agent="text_agent",
            instruction="test",
            status="pending",
            result_payload={"awaiting_approval": gated},
            target_node_id=node.id,
        )
        db.add(task)
        await db.commit()
        deps = AgentDeps(
            db=db,
            canvas_id=cvs.id,
            run_id=run.id,
            thread_id=thread.id,
            lease_epoch=1,
            models=AsyncMock(),
            storage=AsyncMock(),
        )
        if gated:
            deps.waiting_approval_task_ids = [task.id]
        else:
            deps.active_generation_task_ids = [task.id]

        async def steer():
            async with factory() as observer:
                current = await observer.get(AgentRun, run.id)
                current.state = {
                    **current.state,
                    "lease_epoch": 2 if arrival == "new_epoch" else 1,
                    "queued_steers": [{"content": "new", "user_id": "editor"}],
                }
                await observer.commit()

        async def release():
            async with factory() as observer:
                assert (await observer.get(AgentRun, run.id)).status == "waiting_" + kind
            if arrival == "before_release":
                await steer()
            events.append("release")
            if arrival in ("after_release", "new_epoch"):
                await steer()

        if arrival == "before_save":
            await steer()
        wait = SessionWait(
            run=run,
            deps=deps,
            lease_epoch=1,
            lease_lost=asyncio.Event(),
            release=release,
            messages=[],
            throttler=DeltaStreamThrottler(canvas_id=cvs.id, thread_id=thread.id, run_id=run.id, aliases=deps.aliases),
            extra_state={},
            requester=None,
        )
        status = await wait.approval() if gated else await wait.generation("interim", "user_steer")
        async with factory() as observer:
            live = await observer.get(AgentRun, run.id)
            pending = await observer.get(TaskItem, task.id)
            if arrival == "new_epoch":
                assert status == "lease_superseded"
                assert live.status == "waiting_" + kind and pending.status == "pending"
                assert live.state["queued_steers"] and not pool.enqueue_job.called
                assert "run.waiting_" + kind not in events
            else:
                assert live.status == status == "running"
                pool.enqueue_job.assert_awaited_once()
                if gated:
                    assert pending.status == "cancelled" and live.goal == "new"
                    assert not live.state["queued_steers"]
                    assert "run.waiting_approval" not in events
                    assert pool.enqueue_job.await_args.args[2:] == ("editor", "approval_replaced")
                else:
                    assert live.state["queued_steers"] and pending.status == "pending"
                    assert (
                        events.index("reception.message.done")
                        < events.index("release")
                        < events.index("run.waiting_generation")
                    )


@pytest.mark.parametrize("terminal", [False, True])
async def test_failed_message_write_does_not_leave_a_committed_wait_or_completion(sessions, monkeypatch, terminal):
    from sqlalchemy import event

    from app.models.thread import Message
    from app.orchestration.session_completion import conclude_run
    from app.orchestration.session_meter import PendingMeter

    factory = sessions
    published = AsyncMock()
    monkeypatch.setattr(agent_runner, "publish_canvas_event", published)

    def reject_message(mapper, connection, target):
        raise RuntimeError("message failed")

    event.listen(Message, "before_insert", reject_message)
    try:
        async with factory() as db:
            cvs = Canvas(title="commit")
            db.add(cvs)
            await db.flush()
            thread = Thread(canvas_id=cvs.id, role="reception_desk", title="test")
            db.add(thread)
            await db.flush()
            run = AgentRun(
                canvas_id=cvs.id, thread_id=thread.id, goal="test", status="running", state={"lease_epoch": 1}
            )
            db.add(run)
            await db.commit()
            run_id = run.id
            canvas_id = cvs.id
            deps = AgentDeps(
                db=db,
                canvas_id=cvs.id,
                run_id=run_id,
                thread_id=thread.id,
                lease_epoch=1,
                models=AsyncMock(),
                storage=AsyncMock(),
            )
            with pytest.raises(RuntimeError, match="message failed"):
                if terminal:
                    await conclude_run(
                        db=db,
                        get_session_factory=lambda: factory,
                        run=run,
                        deps=deps,
                        reply_text="answer",
                        meter=PendingMeter(lambda cur: {**cur, "last_tokens": 123}),
                        lease_epoch=1,
                    )
                else:
                    wait = SessionWait(
                        run=run,
                        deps=deps,
                        lease_epoch=1,
                        lease_lost=asyncio.Event(),
                        release=AsyncMock(),
                        messages=[],
                        throttler=DeltaStreamThrottler(
                            canvas_id=cvs.id, thread_id=thread.id, run_id=run.id, aliases=deps.aliases
                        ),
                        extra_state={},
                        requester=None,
                    )
                    await wait.generation("answer", "user_steer")
            await db.rollback()
            async with factory() as other:
                assert (await other.get(AgentRun, run_id)).status == "running"
                assert not ((await other.get(Canvas, canvas_id)).settings or {}).get("thread_summaries")
            published.assert_not_awaited()
    finally:
        event.remove(Message, "before_insert", reject_message)


@pytest.mark.parametrize("superseded", [True, False])
async def test_generation_done_in_release_window_uses_original_lease(sessions, monkeypatch, superseded):
    pool = AsyncMock()
    monkeypatch.setattr(task_executor, "get_arq_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(agent_runner, "is_run_cancelled", AsyncMock(return_value=False))
    async with sessions() as db:
        canvas = Canvas(title="wake")
        db.add(canvas)
        await db.flush()
        run = AgentRun(canvas_id=canvas.id, status="running", goal="test", state={"lease_epoch": 1})
        db.add(run)
        await db.commit()
        rid = run.id
        deps = AgentDeps(db=db, canvas_id=canvas.id, run_id=rid, lease_epoch=1, models=AsyncMock(), storage=AsyncMock())
        wake = task_executor._try_wake_run_if_ready

        async def before_wake(*args, **kwargs):
            if superseded:
                async with sessions() as observer:
                    latest = await observer.get(AgentRun, rid)
                    latest.state = {**latest.state, "lease_epoch": 2}
                    await observer.commit()
            return await wake(*args, **kwargs)

        monkeypatch.setattr(session_wait, "_try_wake_run_if_ready", before_wake)
        wait = SessionWait(
            run=run,
            deps=deps,
            lease_epoch=1,
            lease_lost=asyncio.Event(),
            release=AsyncMock(),
            messages=[],
            throttler=DeltaStreamThrottler(canvas_id=canvas.id, thread_id=None, run_id=rid, aliases=deps.aliases),
            extra_state={},
            requester=None,
        )
        status = await wait.generation("", None)
        async with sessions() as observer:
            latest = await observer.get(AgentRun, rid)
            if superseded:
                assert latest.status == "waiting_generation"
                assert status == "lease_superseded"
                pool.enqueue_job.assert_not_awaited()
            else:
                assert latest.status == status == "running"
                pool.enqueue_job.assert_awaited_once_with(
                    "job_run_reception", rid, None, "generation_done", expected_epoch=1
                )


@pytest.mark.parametrize("expensive", [True, False])
async def test_final_cost_check_uses_the_locked_tasks(sessions, monkeypatch, expensive):
    from sqlalchemy import select

    from app.models.thread import Message
    from app.orchestration.session_progress import plan_wait

    events = []

    async def emit(cid, event):
        events.append(event.type)

    monkeypatch.setattr(agent_runner, "publish_canvas_event", emit)
    monkeypatch.setattr(agent_runner, "is_run_cancelled", AsyncMock(return_value=False))
    async with sessions() as db:
        c = Canvas(title="cost")
        db.add(c)
        await db.flush()
        thread = Thread(canvas_id=c.id, role="reception_desk", title="test")
        nd = CanvasNode(canvas_id=c.id, node_type="video", status="queued")
        db.add_all([nd, thread])
        await db.flush()
        run = AgentRun(canvas_id=c.id, thread_id=thread.id, goal="cost", status="running", state={"lease_epoch": 1})
        db.add(run)
        await db.flush()
        task = TaskItem(
            canvas_id=c.id,
            run_id=run.id,
            target_node_id=nd.id,
            title="task",
            instruction="go",
            assigned_agent="video_agent",
            status="ready",
            result_payload={"estimated_cny": 1 if expensive else 100},
        )
        db.add(task)
        await db.commit()
        deps = AgentDeps(
            db=db,
            canvas_id=c.id,
            run_id=run.id,
            thread_id=thread.id,
            lease_epoch=1,
            models=AsyncMock(),
            storage=AsyncMock(),
            active_generation_task_ids=[task.id],
            suspend_reason="waiting_generation",
        )
        deps.suggestions = ["next"]
        await plan_wait(
            deps,
            resume_reason="user_steer",
            bg_terminal_at_start=set(),
        )
        # A generation worker can refresh its quote while the run is still running.
        async with sessions() as worker:
            fresh = await worker.get(TaskItem, task.id)
            fresh.result_payload = (
                {"estimated_cny": 100, "awaiting_approval": True, "high_cost_guard": True}
                if expensive
                else {"estimated_cny": 1, "explicitly_approved": True}
            )
            if expensive:
                fresh.status = "pending"
            await worker.commit()
        wait = SessionWait(
            run=run,
            deps=deps,
            lease_epoch=1,
            lease_lost=asyncio.Event(),
            release=AsyncMock(),
            messages=[],
            throttler=DeltaStreamThrottler(canvas_id=c.id, thread_id=thread.id, run_id=run.id, aliases=deps.aliases),
            extra_state={},
            requester=None,
        )
        wait.throttler.accumulated_text = "answer"
        status = (
            await wait.approval()
            if deps.suspend_reason == "waiting_approval"
            else await wait.generation("answer", "user_steer")
        )
        async with sessions() as observer:
            live = await observer.get(AgentRun, run.id)
            msg = await observer.scalar(select(Message).where(Message.thread_id == thread.id))
            assert status == live.status == ("waiting_approval" if expensive else "waiting_generation")
            assert live.state["waiting_approval_task_ids"] == ([task.id] if expensive else [])
            assert live.state["active_generation_task_ids"] == ([] if expensive else [task.id])
            assert live.state["suggestions"] == (["next"] if expensive else [])
            assert live.state["partial_text"] == ("answer" if expensive else "")
            assert (msg is None) == expensive
            assert events.count("run." + status) == 1


@pytest.mark.parametrize("has_change", [False, True])
async def test_revert_never_releases_another_runs_node(sessions, monkeypatch, has_change):
    from app.agents.ops import changeset
    from app.core import redis

    locked = AsyncMock()
    monkeypatch.setattr(redis, "get_redis", lambda: locked)
    monkeypatch.setattr(redis, "set_run_cancelled", AsyncMock())
    monkeypatch.setattr(redis, "set_task_cancelled", AsyncMock())
    monkeypatch.setattr(changeset, "_safe_publish", AsyncMock())
    async with sessions() as db:
        canvas = Canvas(title="revert")
        db.add(canvas)
        await db.flush()
        node = CanvasNode(canvas_id=canvas.id, node_type="image", status="generating")
        db.add(node)
        await db.flush()
        edits = [{"kind": "create_node", "node_id": node.id, "after_version": node.version}] if has_change else []
        old = AgentRun(canvas_id=canvas.id, status="completed", goal="old", state={"changeset": edits})
        new = AgentRun(canvas_id=canvas.id, status="running", goal="new")
        db.add_all([old, new])
        await db.flush()

        def make_task(r, status):
            return TaskItem(
                run_id=r.id,
                canvas_id=canvas.id,
                title="test",
                instruction="test",
                assigned_agent="image_agent",
                status=status,
                target_node_id=node.id,
                # A deliberately running test job must never consume the anonymous
                # concurrency budget of a later test on the same PostgreSQL DB.
                result_payload={"requester_user_id": f"revert-{canvas.id}"},
            )

        prior = make_task(old, "pending")
        current = make_task(new, "running")
        db.add_all([prior, current])
        await db.commit()
        result = await changeset.revert_run_changeset(db=db, run=old)
        async with sessions() as observer:
            live = await observer.get(CanvasNode, node.id)
            assert live and live.status == "generating"
            assert (await observer.get(TaskItem, current.id)).target_node_id == node.id
            assert (await observer.get(TaskItem, prior.id)).status == "cancelled"
            assert result["reverted"] == 0
        locked.delete.assert_not_awaited()


@pytest.mark.parametrize("already_approved", [False, True])
async def test_generation_worker_respects_approval_changes_before_claim(sessions, monkeypatch, already_approved):
    from sqlalchemy.ext.asyncio import AsyncSession

    async with sessions() as db:
        c = Canvas(title="worker")
        db.add(c)
        await db.flush()
        requester = {"requester_user_id": f"approval-{c.id}"}
        nd = CanvasNode(canvas_id=c.id, node_type="image", status="queued")
        run = AgentRun(canvas_id=c.id, goal="worker", status="waiting_generation", state={})
        db.add_all([nd, run])
        await db.flush()
        task = TaskItem(
            canvas_id=c.id,
            run_id=run.id,
            target_node_id=nd.id,
            title="image",
            assigned_agent="image_agent",
            instruction="go",
            status="ready",
            result_payload={**requester, "estimated_cny": 100 if already_approved else 1},
        )
        db.add(task)
        await db.commit()
        task_id, run_id = task.id, run.id
    monkeypatch.setattr(agent_runner, "is_run_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(task_executor, "is_task_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(task_executor, "_safe_publish", AsyncMock())
    monkeypatch.setattr(task_executor, "estimate_generation_cost_cny", lambda *_: (0, False))
    dispatch = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(task_executor, "execute_node_directly", dispatch)
    changed = False

    async def change(*args, **kwargs):
        nonlocal changed
        changed = True
        async with sessions() as other:
            fresh = await other.get(TaskItem, task_id)
            parent = await other.get(AgentRun, run_id)
            if already_approved:
                fresh.result_payload = {**requester, "estimated_cny": 100, "explicitly_approved": True}
            else:
                fresh.status = "pending"
                fresh.result_payload = {**requester, "awaiting_approval": True}
                parent.status = "waiting_approval"
            await other.commit()

    if already_approved:
        scalar = AsyncSession.scalar

        async def intercept(db, stmt, *a, **kw):
            if not changed and stmt.column_descriptions[0].get("entity") is AgentRun:
                await change()
            return await scalar(db, stmt, *a, **kw)

        monkeypatch.setattr(AsyncSession, "scalar", intercept)
    else:
        monkeypatch.setattr(task_executor, "_acquire_concurrency_claim_lock", change)

    result = await task_executor.execute_generation_task(task_id=task_id, models=AsyncMock(), storage=AsyncMock())
    assert changed and result["status"] == "skipped"
    dispatch.assert_not_awaited()
    async with sessions() as observer:
        fresh = await observer.get(TaskItem, task_id)
        parent = await observer.get(AgentRun, run_id)
        assert fresh.status == ("ready" if already_approved else "pending")
        assert parent.status == ("waiting_generation" if already_approved else "waiting_approval")
        assert bool(fresh.result_payload.get("awaiting_approval")) != already_approved


@pytest.mark.parametrize("status, epoch", [("cancelled", 1), ("completed", 1), ("running", 2)])
async def test_superseded_tools_cannot_edit_generate_remember_or_cancel(sessions, status, epoch):
    from sqlalchemy import select

    from app.agents.tools.canvas_tools import canvas_ops
    from app.agents.tools.generation_tools import cancel_generations, generate
    from app.agents.tools.memory_tools import save_memory

    async with sessions() as db:
        canvas = Canvas(title="original")
        db.add(canvas)
        await db.flush()
        node = CanvasNode(canvas_id=canvas.id, node_type="image", title="before")
        run = AgentRun(canvas_id=canvas.id, status=status, goal="test", state={"lease_epoch": epoch})
        db.add_all([node, run])
        await db.flush()
        task = TaskItem(
            canvas_id=canvas.id,
            run_id=run.id,
            status="ready",
            title="current",
            instruction="test",
            assigned_agent="image_agent",
        )
        db.add(task)
        await db.commit()
        cid, nid, tid = canvas.id, node.id, task.id
        deps = AgentDeps(canvas_id=cid, run_id=run.id, lease_epoch=1, db=db, models=AsyncMock(), storage=AsyncMock())
        deps.aliases.register_node(node)
        ctx = SimpleNamespace(deps=deps, tool_call_id=None)
        await canvas_ops(ctx, [{"op": "rename_canvas", "title": "stale"}])
        for mode in ("manual", "smart", "auto"):
            deps.generation_mode = mode
            await generate(ctx, [{"target": nid, "prompt": "late change"}])
        await cancel_generations(ctx, [tid])
        await save_memory(ctx, "always use blue tones")
        async with sessions() as observer:
            live = await observer.get(Canvas, cid)
            assert live.title == "original" and not live.settings.get("memories")
            updated = await observer.get(CanvasNode, nid)
            assert updated.status == "idle" and not updated.config.get("prompt")
            tasks = (await observer.scalars(select(TaskItem).where(TaskItem.run_id == deps.run_id))).all()
            assert [(t.id, t.status) for t in tasks] == [(tid, "ready")]


async def test_lease_rechecked_after_media_preparation(sessions, monkeypatch):
    from app.agents.ops import batch_executor

    async with sessions() as db:
        canvas = Canvas(title="original")
        db.add(canvas)
        await db.flush()
        run = AgentRun(canvas_id=canvas.id, status="running", goal="test", state={"lease_epoch": 1})
        db.add(run)
        await db.commit()
        deps = AgentDeps(
            canvas_id=canvas.id, run_id=run.id, lease_epoch=1, db=db, models=AsyncMock(), storage=AsyncMock()
        )

        async def preflight(*args):
            async with sessions() as other:
                current = await other.get(AgentRun, deps.run_id)
                current.state = {"lease_epoch": 2}
                await other.commit()
            return {}, ["temporary"]

        cleanup = AsyncMock()
        monkeypatch.setattr(batch_executor, "prepare_media", preflight)
        monkeypatch.setattr(batch_executor, "_cleanup_uploaded_keys", cleanup)
        monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
        result = await batch_executor.execute_canvas_ops_batch(
            deps=deps, ops=[{"op": "rename_canvas", "title": "stale"}, {"op": "video_clip"}]
        )
        assert not result["ok"] and not deps.changeset
        cleanup.assert_awaited_once_with(deps, ["temporary"])
        batch_executor._safe_publish.assert_not_awaited()
        async with sessions() as observer:
            assert (await observer.get(Canvas, deps.canvas_id)).title == "original"


@pytest.mark.parametrize(
    "action", ["disconnect", "reconnect", "unchanged", "change_slot", "legacy_reconnect", "legacy_unchanged"]
)
async def test_agent_revert_preserves_later_frame_edits(sessions, monkeypatch, action):
    from sqlalchemy import select

    from app.agents.ops import batch_executor, changeset
    from app.models.canvas import CanvasEdge

    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
    monkeypatch.setattr(changeset, "_safe_publish", AsyncMock())
    async with sessions() as db:
        canvas = Canvas(title="story")
        db.add(canvas)
        await db.flush()
        a, b, video = [CanvasNode(canvas_id=canvas.id, node_type=t, title=t) for t in ("image", "image", "video")]
        db.add_all([a, b, video])
        await db.flush()
        cid = canvas.id

        def frame(src):
            return CanvasEdge(
                canvas_id=cid, source_node_id=src.id, target_node_id=video.id, edge_meta={"slot": "first_frame"}
            )

        if action in ("disconnect", "change_slot"):
            db.add(frame(a))
        await db.commit()
        deps = AgentDeps(canvas_id=cid, db=db, models=AsyncMock(), storage=AsyncMock())
        op = "disconnect" if action == "disconnect" else "connect"
        result = await batch_executor.execute_canvas_ops_batch(
            deps=deps,
            ops=[
                dict(
                    op=op, source=a.id, target=video.id, slot="reference" if action == "change_slot" else "first_frame"
                )
            ],
        )
        assert result["succeeded_count"] == 1
        if action.startswith("legacy_"):
            for entry in deps.changeset:
                entry.pop("after_edge", None)
            action = action.removeprefix("legacy_")
        run = AgentRun(canvas_id=cid, goal="test", status="completed", state={"changeset": deps.changeset})
        db.add(run)
        await db.commit()
        query = select(CanvasEdge).where(CanvasEdge.canvas_id == cid)
        async with sessions() as editor:
            if action in ("disconnect", "change_slot"):
                editor.add(frame(b))
            if action == "reconnect":
                (await editor.scalar(query)).source_node_id = b.id
            await editor.commit()

        undo = await changeset.revert_run_changeset(db=db, run=run)
        assert bool(undo["skipped"]) == (action != "unchanged")
        async with sessions() as observer:
            edges = (await observer.scalars(query)).all()
            frames = [e.source_node_id for e in edges if e.edge_meta.get("slot") == "first_frame"]
            assert frames == ([] if action == "unchanged" else [b.id])
            if action == "change_slot":
                assert any(e.source_node_id == a.id and e.edge_meta["slot"] == "reference" for e in edges)


@pytest.mark.parametrize("via_tool", [True, False])
@pytest.mark.parametrize("reconnect", [True, False])
async def test_rejection_only_removes_unchanged_auto_edges(sessions, monkeypatch, via_tool, reconnect):
    from app.agents.ops.event_snapshots import _edge_snapshot
    from app.agents.tools import generation_tools
    from app.models.canvas import CanvasEdge
    from app.orchestration import approvals, lease

    published = AsyncMock()
    monkeypatch.setattr(generation_tools, "_safe_publish", published)
    monkeypatch.setattr(generation_tools, "emit_step", AsyncMock())
    monkeypatch.setattr(lease, "_persist_run_state", AsyncMock())
    async with sessions() as db:
        canvas = Canvas(title="scene")
        db.add(canvas)
        await db.flush()
        cid = canvas.id
        a, b, c = [CanvasNode(canvas_id=cid, node_type="image") for _ in range(3)]
        run = AgentRun(canvas_id=cid, goal="test", status="running", state={"lease_epoch": 1})
        db.add_all([a, b, c, run])
        await db.flush()
        edge = CanvasEdge(canvas_id=cid, source_node_id=a.id, target_node_id=b.id, edge_meta={"auto_dependency": True})
        db.add(edge)
        await db.flush()
        task = TaskItem(
            canvas_id=cid,
            run_id=run.id,
            target_node_id=b.id,
            status="pending",
            title="task",
            instruction="test",
            assigned_agent="image_agent",
            result_payload={"awaiting_approval": True, "created_edge_ids": [edge.id]},
        )
        db.add(task)
        await db.commit()
        eid = edge.id
        entries = [{"kind": "create_edge", "edge_id": eid, "task_id": task.id, "after_edge": _edge_snapshot(edge)}]
        if reconnect:
            async with sessions() as editor:
                (await editor.get(CanvasEdge, eid)).source_node_id = c.id
                await editor.commit()
        if via_tool:
            deps = AgentDeps(
                canvas_id=cid, run_id=run.id, lease_epoch=1, db=db, models=AsyncMock(), storage=AsyncMock()
            )
            deps.changeset = entries
            await generation_tools.cancel_generations(SimpleNamespace(deps=deps), [task.id])
            assert not deps.changeset
            removed = [eid for call in published.await_args_list if call.args[1].type == "canvas.remove"]
        else:
            state = {"changeset": entries}
            removed = await approvals._rollback_rejected_auto_edges(
                db,
                canvas_id=cid,
                state=state,
                cancelled_tasks=[task],
                cancelled_task_ids={task.id},
                cancelled_node_ids={b.id},
            )
            await db.commit()
            assert not state["changeset"]
        async with sessions() as observer:
            live = await observer.get(CanvasEdge, eid)
            if reconnect:
                assert live is not None and live.source_node_id == c.id
                assert not removed
            else:
                assert live is None and removed == [eid]


async def test_manual_edge_protects_created_node_during_revert(sessions, monkeypatch):
    from app.agents.ops import changeset
    from app.models.canvas import CanvasEdge

    monkeypatch.setattr(changeset, "_safe_publish", AsyncMock())
    async with sessions() as db:
        canvas = Canvas(title="scene")
        db.add(canvas)
        await db.flush()
        cid = canvas.id
        a, b = [CanvasNode(canvas_id=cid, node_type="image") for _ in range(2)]
        db.add_all([a, b])
        await db.flush()
        entries = [
            {
                "kind": "create_node",
                "node_id": a.id,
                "after_version": a.version,
                "after_updated_at": a.updated_at.isoformat(),
            }
        ]
        run = AgentRun(canvas_id=cid, goal="test", status="completed", state={"changeset": entries})
        db.add(run)
        await db.commit()
        edge = CanvasEdge(canvas_id=cid, source_node_id=a.id, target_node_id=b.id)
        db.add(edge)
        await db.commit()
        result = await changeset.revert_run_changeset(db=db, run=run)
        assert result["skipped"] and not result["reverted"]
        async with sessions() as observer:
            assert await observer.get(CanvasNode, a.id)
            assert await observer.get(CanvasEdge, edge.id)


@pytest.mark.parametrize("reply", ["配音失败", "全部已完成。", "已生成 3 项生成任务。请核对。"])
async def test_final_reply_preserves_attempts_for_undo_but_reports_actual_outcomes(sessions, monkeypatch, reply):
    from sqlalchemy import select

    from app.models.thread import Message
    from app.orchestration.session_completion import conclude_run

    events = []

    async def emit(cid, event):
        events.append(event)

    monkeypatch.setattr(agent_runner, "publish_canvas_event", emit)
    monkeypatch.setattr(agent_runner, "is_run_cancelled", AsyncMock(return_value=False))
    async with sessions() as db:
        c = Canvas(title="voice")
        db.add(c)
        await db.flush()
        thread = Thread(canvas_id=c.id, role="reception_desk", title="test")
        nd = CanvasNode(canvas_id=c.id, node_type="audio", status="failed")
        db.add_all([nd, thread])
        await db.flush()
        run = AgentRun(canvas_id=c.id, thread_id=thread.id, goal="voice", status="running", state={"lease_epoch": 1})
        db.add(run)
        await db.flush()
        deps = AgentDeps(
            db=db,
            canvas_id=c.id,
            run_id=run.id,
            thread_id=thread.id,
            lease_epoch=1,
            models=AsyncMock(),
            storage=AsyncMock(),
        )
        for status in ("cancelled", "failed", "failed"):
            task = TaskItem(
                canvas_id=c.id,
                run_id=run.id,
                target_node_id=nd.id,
                title="来信",
                instruction="只读台词",
                status=status,
                assigned_agent="audio_agent",
            )
            db.add(task)
            await db.flush()
            if status == "failed":
                deps.changeset.append({"kind": "generate", "node_id": nd.id, "task_id": task.id})
        await db.commit()
        assert await conclude_run(
            db=db, get_session_factory=lambda: sessions, run=run, deps=deps, reply_text=reply, lease_epoch=1
        )
        message = await db.scalar(select(Message).where(Message.thread_id == thread.id))
        meta = message.metadata_json
        event = next(e for e in events if e.type == "reception.message.done")
        assert meta["generation_outcomes"] == event.data["generation_outcomes"] == {"failed": 2, "cancelled": 1}
        assert message.content == event.data["reply"]
        if reply == "配音失败":
            assert message.content == reply
        else:
            assert "生成失败 2" in message.content and "已取消 1" in message.content
            assert ("请核对" in message.content) == ("请核对" in reply)
            await db.refresh(run)
            assert run.summary == message.content
        assert meta["changeset_summary"]["generated"] == 2
        assert meta["changeset_summary"]["changed_node_ids"] == []
        assert "生成失败 2" in meta["folded_action_log"]
        assert "生成成功" not in meta["folded_action_log"]
        assert meta["cost_basis"] == event.data["cost_basis"]


@pytest.mark.skipif(os.getenv("LUMEN_TEST_POSTGRES") != "1", reason="requires real row locks")
async def test_two_late_settlements_wait_for_the_final_reply_and_publish_once(sessions, monkeypatch):
    """Both callbacks arrive before the transaction creating the reply commits."""
    from decimal import Decimal

    from sqlalchemy import event, select

    from app.models import Message, UsageAuditLog
    from app.orchestration import lease
    from app.services.run_costs import reconcile_finished_run

    publish = AsyncMock()
    monkeypatch.setattr(lease, "_safe_publish", publish)
    async with sessions() as db:
        canvas = Canvas(title="settlement")
        db.add(canvas)
        await db.flush()
        thread = Thread(canvas_id=canvas.id, role="reception_desk")
        db.add(thread)
        await db.flush()
        run = AgentRun(canvas_id=canvas.id, thread_id=thread.id, goal="test", status="running")
        db.add(run)
        await db.flush()
        for category, amount in (("agent_chat", "0.01"), ("vlm", "0.02")):
            db.add(
                UsageAuditLog(
                    run_id=run.id,
                    provider="test",
                    model_id="test",
                    category=category,
                    cost_basis="exact_usage",
                    status="success",
                    cost_cny=Decimal(amount),
                )
            )
        await db.commit()
        await db.scalar(select(AgentRun).where(AgentRun.id == run.id).with_for_update())
        run.status = "completed"
        run.state = {"cost": {"budget_cny": 1}, "preserved": True}
        message = Message(thread_id=thread.id, sender_role="assistant", metadata_json={"run_id": run.id})
        db.add(message)
        await db.flush()
        arrivals = asyncio.Queue()

        def observe_lock(conn, cursor, statement, params, context, executemany):
            if "FOR UPDATE" in statement:
                arrivals.put_nowait(True)

        engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", observe_lock)
        async with asyncio.TaskGroup() as group:
            for _ in range(2):
                group.create_task(reconcile_finished_run(sessions, run.id))
            try:
                async with asyncio.timeout(15):
                    await arrivals.get()
                    await arrivals.get()
                publish.assert_not_awaited()
            finally:
                event.remove(engine, "before_cursor_execute", observe_lock)
                await db.commit()

    publish.assert_awaited_once()
    async with sessions() as observer:
        state = (await observer.get(AgentRun, run.id)).state
        assert state["preserved"] and state["cost"]["spent_cny"] == 0.03
        assert (await observer.get(Message, message.id)).metadata_json["cost_cny"] == 0.03
