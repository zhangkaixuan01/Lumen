"""New requests reserve under the run lock. Accepted vendor jobs only poll."""

import asyncio
import os
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arq import Retry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.deps import RunCostTracker
from app.core.config import get_settings
from app.core.pricing import estimate_generation_cost_cny
from app.models import AgentRun, Base, Canvas, CanvasEdge, CanvasNode, TaskItem, UsageAuditLog
from app.orchestration import agent_runner, approvals
from app.orchestration import task_executor as worker
from app.orchestration.video_pricing import load_video_quote_context
from app.services import usage_audit

WAN = "dashscope:wan3.0-video"


class SentToProvider(BaseException):
    """Stop at the first provider boundary without making any external calls."""


@pytest.fixture
async def sessions(tmp_path, monkeypatch, request):
    pg = request.node.name == "test_concurrent_price_changes_share_one_budget"
    if pg:
        settings = get_settings()
        assert settings.app_env == "test" and settings.database_url.startswith("postgresql+asyncpg://")
    engine = create_async_engine(settings.database_url if pg else f"sqlite+aiosqlite:///{tmp_path}/worker.db")
    if not pg:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(agent_runner, "get_session_factory", lambda: factory)
    monkeypatch.setattr(usage_audit, "_get_session_factory", lambda: factory)
    monkeypatch.setattr(agent_runner, "is_run_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "is_task_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "_safe_set_task_cancelled", AsyncMock())
    monkeypatch.setattr(worker, "_safe_publish", AsyncMock())
    monkeypatch.setattr(worker, "_acquire_concurrency_claim_lock", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_release_concurrency_claim_lock", AsyncMock())
    monkeypatch.setattr(worker, "_try_wake_run_if_ready", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "resolve_user_concurrency_limit", lambda *_: 2)
    monkeypatch.setattr(worker, "execute_node_directly", AsyncMock(side_effect=SentToProvider))
    monkeypatch.setattr(approvals, "get_arq_pool", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(approvals, "_safe_publish", AsyncMock())
    try:
        yield factory
    finally:
        await engine.dispose()


async def seed(sessions, *, amount=30, approval=True, count=1, duration=5, model=WAN):
    async with sessions() as db:
        canvas = Canvas(title="price")
        db.add(canvas)
        await db.flush()
        run = AgentRun(
            canvas_id=canvas.id,
            goal="render",
            status="waiting_approval" if approval else "waiting_generation",
            state={"cost": RunCostTracker(budget_cny=amount).to_dict()},
        )
        db.add(run)
        await db.flush()
        tasks = []
        for _ in range(count):
            params = {"resolution": "720p", "duration": duration}
            node = CanvasNode(
                canvas_id=canvas.id,
                node_type="video",
                status="needs_review" if approval else "queued",
                config={"model": model, "params": params, "prompt": "original"},
            )
            db.add(node)
            await db.flush()
            task = TaskItem(
                run_id=run.id,
                canvas_id=canvas.id,
                target_node_id=node.id,
                title="video",
                instruction="original",
                assigned_agent="video_agent",
                status="pending" if approval else "ready",
                result_payload={
                    "requester_user_id": f"price-{canvas.id}",
                    "model_spec": model,
                    "params": params,
                    "estimated_cny": estimate_generation_cost_cny("video", model, params)[0],
                    "awaiting_approval": approval,
                },
            )
            db.add(task)
            tasks.append(task)
        await db.commit()
    return run, tasks


async def edit(sessions, task, duration, model=WAN):
    async with sessions() as db:
        node = await db.get(CanvasNode, task.target_node_id)
        node.config = {"model": model, "params": {"duration": duration, "resolution": "720p"}, "prompt": "new"}
        await db.commit()


async def execute(task):
    return await worker.execute_generation_task(task_id=task.id, models=SimpleNamespace(), storage=SimpleNamespace())


@pytest.mark.parametrize("legacy_cost", [None, {"budget_cny": None}])
@pytest.mark.parametrize("duration", [5, 20])
async def test_legacy_launch_limit_survives_repricing_and_approval(sessions, legacy_cost, duration):
    run, [task] = await seed(sessions, approval=False, duration=duration)
    async with sessions() as db:
        parent = await db.get(AgentRun, run.id)
        parent.state = {"run_config": {"budget_cny": 1}, "cost": legacy_cost}
        await db.commit()
    result = await execute(task)
    async with sessions() as db:
        parent = await db.get(AgentRun, run.id)
        assert parent.state["cost"]["budget_cny"] == 1
        if duration == 20:
            assert result["reason"] == "high_cost_approval_required"
            with pytest.raises(ValueError, match="¥1.00.*启动时的预算"):
                await approvals.approve_run_pending_generations(db=db, run=parent)
        else:
            assert result["status"] == "failed"
    worker.execute_node_directly.assert_not_awaited()


@pytest.mark.parametrize("initial", [5, 20])
async def test_same_price_authorization_then_upgraded_task_is_parked(sessions, initial):
    run, [task] = await seed(sessions, duration=initial)
    async with sessions() as db:
        assert await approvals.approve_run_pending_generations(db=db, run=run) == [task.id]
        saved = (await db.get(TaskItem, task.id)).result_payload
        assert saved["high_cost_approved"] is (initial == 20)
    await edit(sessions, task, 30)
    result = await execute(task)
    assert result["reason"] == "high_cost_approval_required"
    worker.execute_node_directly.assert_not_awaited()
    async with sessions() as db:
        item = await db.get(TaskItem, task.id)
        assert item.status == "pending" and item.result_payload["estimated_cny"] == 18
        assert "approved_quote" not in item.result_payload
        assert (await db.get(CanvasNode, task.target_node_id)).status == "needs_review"
        assert (await db.get(AgentRun, run.id)).status == "waiting_approval"
        assert await approvals.approve_run_pending_generations(db=db, run=run) == [task.id]
    with pytest.raises(SentToProvider):
        await execute(task)
    worker.execute_node_directly.assert_awaited_once()


async def test_automatic_quote_can_change_during_claim(sessions, monkeypatch):
    _, [task] = await seed(sessions, approval=False)

    async def change_after_claim(*args):
        await edit(sessions, task, 30)

    monkeypatch.setattr(worker, "_release_concurrency_claim_lock", change_after_claim)
    assert (await execute(task))["reason"] == "high_cost_approval_required"
    worker.execute_node_directly.assert_not_awaited()


@pytest.mark.parametrize(("seconds", "amount", "allowed"), [(5, 1, False), (4, 1, False), (10, 1, False), (5, 4, True)])
async def test_previous_receipt_consumes_budget_even_when_current_price_does_not_change(
    sessions, seconds, amount, allowed
):
    run, [task] = await seed(sessions, amount=amount, approval=False)
    await edit(sessions, task, seconds)
    async with sessions() as db:
        db.add(
            UsageAuditLog(
                run_id=run.id,
                category="agent_chat",
                provider="deepseek",
                model_id="deepseek-flash",
                status="success",
                cost_basis="exact_usage",
                cost_cny=Decimal("1"),
            )
        )
        await db.commit()
    if allowed:
        with pytest.raises(SentToProvider):
            await execute(task)
    else:
        assert (await execute(task))["status"] == "failed"
        worker.execute_node_directly.assert_not_awaited()
    async with sessions() as db:
        cost = (await db.get(AgentRun, run.id)).state["cost"]
        assert cost["reserved_cny"] == (3 if allowed else 0)
        assert cost["spent_cny"] == 1


@pytest.mark.parametrize("next_model", ["dashscope:wan3.0-video-prime", "volcengine:doubao-seedance-2-5-flash"])
async def test_resume_pins_accepted_task_even_over_budget(sessions, next_model):
    _, [task] = await seed(sessions, approval=False, amount=1)
    await edit(sessions, task, 30, next_model)
    async with sessions() as db:
        item = await db.get(TaskItem, task.id)
        item.result_payload = {**item.result_payload, "provider_task_id": "original-id"}
        await db.commit()
    with pytest.raises(SentToProvider):
        await execute(task)
    args = worker.execute_node_directly.await_args.kwargs
    assert args["model_spec"] == WAN
    assert args["prompt"] == "original"
    assert args["params"]["duration"] == 5
    assert args["resume_provider_task_id"] == "original-id"


async def test_driver_length_enters_approval_and_budget(sessions):
    run, [task] = await seed(sessions, amount=6, model="dashscope:wan2.2-s2v")
    async with sessions() as db:
        for duration, relation in [(18000, "reference"), (20, "derived")]:
            audio = CanvasNode(
                canvas_id=run.canvas_id, node_type="audio", status="completed", output={"duration": duration}
            )
            db.add(audio)
            await db.flush()
            db.add(
                CanvasEdge(
                    canvas_id=run.canvas_id,
                    source_node_id=audio.id,
                    target_node_id=task.target_node_id,
                    edge_meta={"slot": "audio_drive", "relation": relation},
                )
            )
        await db.commit()
        context = await load_video_quote_context(db, run.canvas_id, [task.target_node_id])
        assert context[task.target_node_id] == {"audio_drive_duration": 18}
        with pytest.raises(ValueError, match="16.74.*重新发起"):
            await approvals.approve_run_pending_generations(db=db, run=run)
    worker.execute_node_directly.assert_not_awaited()


@pytest.mark.skipif(os.environ.get("LUMEN_TEST_POSTGRES") != "1", reason="requires PostgreSQL row locks")
async def test_concurrent_price_changes_share_one_budget(sessions, monkeypatch):
    run, tasks = await seed(sessions, amount=10, approval=False, count=2)
    for task in tasks:
        await edit(sessions, task, 10)
    async with sessions() as db:
        db.add(
            UsageAuditLog(
                run_id=run.id,
                category="agent_chat",
                provider="deepseek",
                model_id="deepseek-flash",
                status="success",
                cost_basis="exact_usage",
                cost_cny=Decimal("0.05"),
            )
        )
        await db.commit()
    barrier = asyncio.Barrier(2)

    async def after_claim(*args):
        await asyncio.wait_for(barrier.wait(), 10)

    monkeypatch.setattr(worker, "_release_concurrency_claim_lock", after_claim)
    results = await asyncio.gather(*(execute(task) for task in tasks), return_exceptions=True)
    assert sum(isinstance(r, SentToProvider) for r in results) == 1
    assert sum(isinstance(r, dict) and r.get("status") == "failed" for r in results) == 1
    worker.execute_node_directly.assert_awaited_once()
    async with sessions() as db:
        cost = (await db.get(AgentRun, run.id)).state["cost"]
        assert cost["reserved_cny"] == 6
        assert cost["spent_cny"] == 0.05
        for row in await db.scalars(select(TaskItem).where(TaskItem.run_id == run.id)):
            row.status = "cancelled"
        await db.commit()


@pytest.mark.parametrize("one_call", [False, True])
async def test_chat_audit_only_starts_when_budget_permits_a_request(sessions, monkeypatch, tmp_path, one_call):
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from app.agents import canvas_agent, canvas_ops, memory
    from app.core.config import Settings
    from app.models.thread import Message, Thread
    from app.orchestration import direct_runner
    from app.providers.registry import get_registry_for_credentials
    from app.storage.local import LocalStorageProvider

    calls = []

    def fake_model(messages, info):
        calls.append(messages)
        if len(calls) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="await_generations", args={}, tool_call_id="wait")])
        return ModelResponse(parts=[TextPart(content="unused")])

    for key in ("acquire_run_lease", "release_run_lease", "renew_run_lease"):
        monkeypatch.setattr(agent_runner, key, AsyncMock(return_value=True))
    monkeypatch.setattr(agent_runner, "get_canvas_presence_entries", AsyncMock(return_value=[]))
    monkeypatch.setattr(canvas_agent, "get_session_factory", lambda: sessions)
    for mod in (canvas_agent, canvas_ops, memory, agent_runner, direct_runner):
        monkeypatch.setattr(mod, "publish_canvas_event", AsyncMock(return_value="1-0"), raising=False)
        monkeypatch.setattr(mod, "is_node_locked", AsyncMock(return_value=False), raising=False)
    async with sessions() as db:
        canvas = Canvas(title="price")
        db.add(canvas)
        await db.flush()
        thread = Thread(canvas_id=canvas.id, role="reception_desk", title="test")
        db.add(thread)
        await db.flush()
        db.add(Message(thread_id=thread.id, sender_role="user", content="回复执行情况"))
        run = AgentRun(
            canvas_id=canvas.id,
            thread_id=thread.id,
            goal="回复执行情况",
            status="planning",
            state={
                "run_config": {
                    "budget_cny": 1.43672 if one_call else 1,
                    "generation_mode": "auto",
                    "agent_model": "deepseek:deepseek-flash",
                }
            },
        )
        db.add(run)
        await db.flush()
        db.add(
            UsageAuditLog(
                run_id=run.id,
                category="video",
                provider="volcengine",
                model_id="doubao-seedance-2-5-flash",
                status="success",
                cost_basis="exact_usage",
                cost_cny=Decimal("1.43671"),
            )
        )
        await db.commit()
        run_id = run.id
        await agent_runner.run_canvas_agent_session(
            db=db,
            run=run,
            models=get_registry_for_credentials(deepseek_api_key="test", ark_api_key="test"),
            storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path))),
            allow_sandbox=True,
            override_model=FunctionModel(fake_model),
        )
    assert len(calls) == int(one_call)
    async with sessions() as db:
        spent = (await db.get(AgentRun, run_id)).state["cost"]["spent_cny"]
        chat = (await db.scalars(select(UsageAuditLog).where(UsageAuditLog.category == "agent_chat"))).one_or_none()
        if one_call:
            assert chat is not None and chat.cost_cny > 0 and chat.status == "success"
            assert spent == pytest.approx(1.43671 + float(chat.cost_cny))
        else:
            assert chat is None and spent == 1.43671


@pytest.mark.parametrize("has_audit", [False, True])
async def test_legacy_resume_uses_original_audit_or_fails_closed(sessions, has_audit):
    run, [task] = await seed(sessions, approval=False)
    await edit(sessions, task, 5, "volcengine:doubao-seedance-2-5-flash")
    async with sessions() as db:
        item = await db.get(TaskItem, task.id)
        item.result_payload = {**item.result_payload, "provider_task_id": "legacy", "model_spec": None}
        if has_audit:
            db.add(
                UsageAuditLog(
                    category="video",
                    provider="dashscope",
                    model_id="wan3.0-video",
                    task_item_id=task.id,
                    run_id=run.id,
                    vendor_task_id="legacy",
                    status="running",
                )
            )
        await db.commit()
    if has_audit:
        with pytest.raises(SentToProvider):
            await execute(task)
        args = worker.execute_node_directly.await_args.kwargs
        assert args["model_spec"] == WAN and args["resume_provider_task_id"] == "legacy"
    else:
        assert (await execute(task))["status"] == "failed"
        worker.execute_node_directly.assert_not_awaited()


async def test_upstream_audio_lands_between_approval_and_dispatch(sessions, monkeypatch):
    run, [task] = await seed(sessions, model="dashscope:wan2.2-s2v", duration=20)
    async with sessions() as db:
        audio = CanvasNode(canvas_id=run.canvas_id, node_type="audio", status="queued")
        db.add(audio)
        await db.flush()
        db.add(
            CanvasEdge(
                canvas_id=run.canvas_id,
                source_node_id=audio.id,
                target_node_id=task.target_node_id,
                edge_meta={"slot": "audio_drive"},
            )
        )
        await db.commit()
        await approvals.approve_run_pending_generations(db=db, run=run)
        assert (await db.get(TaskItem, task.id)).result_payload["estimated_cny"] == 4.65

    async def finish_audio(*args):
        async with sessions() as other:
            upstream = await other.get(CanvasNode, audio.id)
            upstream.status = "completed"
            upstream.output = {"duration": 18}
            await other.commit()

    monkeypatch.setattr(worker, "_release_concurrency_claim_lock", finish_audio)
    assert (await execute(task))["reason"] == "high_cost_approval_required"
    worker.execute_node_directly.assert_not_awaited()
    async with sessions() as db:
        item = await db.get(TaskItem, task.id)
        assert item.result_payload["estimated_cny"] == 16.74
        assert "audio_drive_duration" not in item.result_payload["params"]


@pytest.mark.parametrize("change", ["added", "replaced", "removed"])
async def test_video_source_changed_after_reservation_is_repriced_before_vendor(sessions, monkeypatch, change):
    from app.orchestration import direct_runner, upstream_media
    from app.providers.registry import get_registry_for_credentials

    run, [task] = await seed(sessions, model="dashscope:wan2.2-s2v", amount=6)
    async with sessions() as db:
        audio = CanvasNode(
            canvas_id=run.canvas_id,
            node_type="audio",
            status="completed",
            output={"url": "https://example.test/audio", "duration": 5},
        )
        db.add(audio)
        await db.flush()
        edge = CanvasEdge(
            canvas_id=run.canvas_id,
            source_node_id=audio.id,
            target_node_id=task.target_node_id,
            edge_meta={"slot": "audio_drive"},
        )
        if change != "added":
            db.add(edge)
        await db.commit()
        await approvals.approve_run_pending_generations(db=db, run=run)

    async def change_on_acquire(*_):
        async with sessions() as db:
            assert (await db.get(AgentRun, run.id)).state["cost"]["reserved_cny"] == 4.65
            upstream = await db.get(CanvasNode, audio.id)
            upstream.output = {**upstream.output, "duration": 18000}
            if change == "added":
                db.add(edge)
            elif change == "removed":
                await db.delete(await db.get(CanvasEdge, edge.id))
            await db.commit()
        return "test-lease"

    blocked = AsyncMock(side_effect=SentToProvider)
    monkeypatch.setattr(direct_runner, "acquire_node_lock", change_on_acquire)
    monkeypatch.setattr(direct_runner, "release_node_lock", AsyncMock())
    monkeypatch.setattr(direct_runner, "begin_audit", blocked)
    monkeypatch.setattr(upstream_media, "_encode_url_for_cloud_provider", blocked)
    monkeypatch.setattr(worker, "execute_node_directly", direct_runner.execute_node_directly)
    with pytest.raises(Retry):
        await worker.execute_generation_task(
            task_id=task.id, models=get_registry_for_credentials(dashscope_api_key="test"), storage=SimpleNamespace()
        )
    blocked.assert_not_awaited()
    async with sessions() as db:
        row = await db.get(TaskItem, task.id)
        assert row.status == "ready" and "重新核价" in row.result_payload["stage"]
    if change != "removed":
        assert (await execute(task))["reason"] == "high_cost_approval_required"
        async with sessions() as db:
            assert (await db.get(TaskItem, task.id)).result_payload["estimated_cny"] == 16.74
            assert (await db.get(AgentRun, run.id)).state["cost"]["reserved_cny"] == 0
        blocked.assert_not_awaited()


@pytest.mark.parametrize("preference", [2, 60, None])
async def test_approval_uses_launch_budget_not_later_user_preferences(sessions, monkeypatch, preference):
    run, [_] = await seed(sessions)
    monkeypatch.setattr(approvals, "require_user_credentials_for_generation", lambda *_args, **_kwargs: None)
    async with sessions() as db:
        saved = await db.get(AgentRun, run.id)
        saved.state = {"run_config": {"budget_cny": 1}}
        await db.commit()
        user = SimpleNamespace(id="actor", preferences={"agent_budget_cny": preference})
        with pytest.raises(ValueError, match="¥1.00.*启动时的预算.*重新发起"):
            await approvals.approve_run_pending_generations(db=db, run=run, current_user=user)


@pytest.mark.parametrize("change", ["none", "prompt", "source", "edge"])
async def test_dispatch_uses_only_the_reviewed_body_and_references(sessions, change):
    from app.orchestration.generation_contract import bind_generation_inputs

    run, [task] = await seed(sessions)
    async with sessions() as db:
        src = CanvasNode(
            canvas_id=run.canvas_id,
            node_type="image",
            status="done",
            output={"url": "example.png", "active_version": 1},
        )
        db.add(src)
        await db.flush()
        edge = CanvasEdge(
            canvas_id=run.canvas_id,
            source_node_id=src.id,
            target_node_id=task.target_node_id,
            edge_meta={"slot": "first_frame"},
        )
        db.add(edge)
        item = await db.get(TaskItem, task.id)
        await bind_generation_inputs(db, run.canvas_id, [item], set())
        await db.commit()
        assert await approvals.approve_run_pending_generations(db=db, run=run) == [task.id]
        if change == "source":
            src.output = {**src.output, "active_version": 2}
        if change == "edge":
            edge.edge_meta = {"slot": "last_frame"}
        if change == "prompt":
            nd = await db.get(CanvasNode, task.target_node_id)
            nd.config = {**nd.config, "prompt": "changed"}
        await db.commit()
    if change == "none":
        with pytest.raises(SentToProvider):
            await execute(task)
        worker.execute_node_directly.assert_awaited_once()
    else:
        result = await execute(task)
        worker.execute_node_directly.assert_not_awaited()
        assert result["status"] == "failed"


async def test_approval_can_skip_only_the_outdated_source(sessions):
    from app.orchestration.generation_contract import bind_generation_inputs

    run, [a, b] = await seed(sessions, count=2)
    async with sessions() as db:
        items = [await db.get(TaskItem, t.id) for t in (a, b)]
        await bind_generation_inputs(db, run.canvas_id, items, set())
        nd = await db.get(CanvasNode, a.target_node_id)
        nd.output = {"active_version": 2}
        await db.commit()
        assert await approvals.approve_run_pending_generations(
            db=db, run=run, approved_task_ids=[b.id], skipped_task_ids=[a.id]
        ) == [b.id]
        assert items[0].status == "cancelled" and items[1].status == "ready"
        assert "dispatch_key" not in items[0].result_payload


async def test_stop_steer_after_approval_blocks_new_vendor_submission(sessions):
    run, [task] = await seed(sessions)
    async with sessions() as db:
        assert await approvals.approve_run_pending_generations(db=db, run=run) == [task.id]
        parent = await db.get(AgentRun, run.id)
        parent.state = {**parent.state, "queued_steers": [{"content": "停，不要再生成。"}]}
        await db.commit()
    await execute(task)
    worker.execute_node_directly.assert_not_awaited()
    async with sessions() as db:
        assert (await db.get(TaskItem, task.id)).status == "cancelled"


async def test_excluded_provenance_is_not_an_input_but_reusing_it_is_blocked(sessions):
    from app.orchestration.generation_contract import bind_generation_inputs

    run, [task] = await seed(sessions)
    async with sessions() as db:
        src = CanvasNode(canvas_id=run.canvas_id, node_type="image", status="done")
        db.add(src)
        await db.flush()
        edge = CanvasEdge(
            canvas_id=run.canvas_id,
            source_node_id=src.id,
            target_node_id=task.target_node_id,
            edge_meta={"relation": "derived"},
        )
        db.add(edge)
        item = await db.get(TaskItem, task.id)
        await bind_generation_inputs(db, run.canvas_id, [item], {src.id})
        assert item.result_payload["generation_inputs"]["inputs"] == []
        edge.edge_meta = {"slot": "first_frame"}
        with pytest.raises(ValueError, match="排除项"):
            await bind_generation_inputs(db, run.canvas_id, [item], {src.id})


async def test_reviewed_input_order_and_upstream_prompt_context_must_stay_stable(sessions):
    from datetime import UTC, datetime, timedelta

    from app.orchestration.generation_contract import bind_generation_inputs, verify_generation_inputs

    run, [task] = await seed(sessions)
    async with sessions() as db:
        a, b = [
            CanvasNode(canvas_id=run.canvas_id, node_type="text", title=t, status="done", summary=t) for t in ("a", "b")
        ]
        db.add_all([a, b])
        await db.flush()
        now = datetime.now(UTC)
        edges = [
            CanvasEdge(
                canvas_id=run.canvas_id,
                source_node_id=n.id,
                target_node_id=task.target_node_id,
                created_at=now + timedelta(seconds=i),
            )
            for i, n in enumerate([a, b])
        ]
        db.add_all(edges)
        item = await db.get(TaskItem, task.id)
        await bind_generation_inputs(db, run.canvas_id, [item], set())
        await db.commit()
        a.position_x = 1
        await db.commit()
        await verify_generation_inputs(db, run.canvas_id, [item])
        edges[0].created_at = now + timedelta(seconds=3)
        await db.commit()
        with pytest.raises(ValueError, match="引用版本"):
            await verify_generation_inputs(db, run.canvas_id, [item])
        edges[0].created_at = now
        a.summary = "替换文本"
        await db.commit()
        with pytest.raises(ValueError, match="引用版本"):
            await verify_generation_inputs(db, run.canvas_id, [item])


@pytest.mark.parametrize("steer", ["先别生成。", "暂时不要生成任何媒体", "只讨论，不要写画布。"])
async def test_late_hold_does_not_become_a_new_submission(sessions, steer):
    run, [task] = await seed(sessions)
    async with sessions() as db:
        assert await approvals.approve_run_pending_generations(db=db, run=run) == [task.id]
        parent = await db.get(AgentRun, run.id)
        parent.state = {**parent.state, "queued_steers": [{"content": steer}]}
        await db.commit()
    await execute(task)
    worker.execute_node_directly.assert_not_awaited()


async def test_implicit_references_and_style_follow_reviewed_context_only(sessions):
    from app.orchestration.generation_contract import bind_generation_inputs, verify_generation_inputs

    run, [task] = await seed(sessions)
    async with sessions() as db:
        canvas = await db.get(Canvas, run.canvas_id)
        target = await db.get(CanvasNode, task.target_node_id)
        item = await db.get(TaskItem, task.id)
        target.config = {**target.config, "prompt": "主角 @晨星 望向海面"}
        source = CanvasNode(canvas_id=canvas.id, node_type="image", output={"url": "before.png"}, status="done")
        db.add(source)
        await db.flush()
        card = {"id": "hero", "name": "晨星", "source_node_ids": [source.id]}
        canvas.settings = {"character_cards": [card], "production_bible": {"visual_style": "水墨"}}
        with pytest.raises(ValueError, match="只参考文字"):
            await bind_generation_inputs(db, canvas.id, [item], set(), text_only=True)
        with pytest.raises(ValueError, match="排除"):
            await bind_generation_inputs(db, canvas.id, [item], {source.id})
        await bind_generation_inputs(db, canvas.id, [item], set())
        canvas.settings = {**canvas.settings, "comments": [{"body": "备注"}]}
        await db.commit()
        await verify_generation_inputs(db, canvas.id, [item])
        source.output = {"url": "after.png"}
        await db.commit()
        with pytest.raises(ValueError, match="引用版本"):
            await verify_generation_inputs(db, canvas.id, [item])
        source.output = {"url": "before.png"}
        canvas.settings = {**canvas.settings, "production_bible": {"visual_style": "油画"}}
        await db.commit()
        with pytest.raises(ValueError, match="引用版本"):
            await verify_generation_inputs(db, canvas.id, [item])


async def test_manual_batch_is_not_widened_by_auto_mode_or_a_second_approval(sessions):
    run, (a, b, c, d) = await seed(sessions, count=4)
    async with sessions() as db:
        parent = await db.get(AgentRun, run.id)
        parent.state = {
            **parent.state,
            "run_config": {"generation_mode": "auto"},
            "cost": {**parent.state["cost"], "reserved_cny": 0.09},
        }
        ongoing = await db.get(TaskItem, c.id)
        ongoing.status = "running"
        old = {
            **ongoing.result_payload,
            "provider_task_id": "paid-before",
            "estimated_cny": 0.09,
            "awaiting_approval": False,
        }
        ongoing.result_payload = old
        await db.commit()
        args = {"db": db, "run": parent, "approved_task_ids": [b.id], "skipped_task_ids": [a.id, d.id]}
        assert await approvals.approve_run_pending_generations(**args) == [b.id]
        assert await approvals.approve_run_pending_generations(**args) == []
    async with sessions() as db:
        for task in (a, d):
            skipped = await db.get(TaskItem, task.id)
            assert skipped.status == "cancelled" and "dispatch_key" not in skipped.result_payload
        assert (await db.get(TaskItem, b.id)).status == "ready"
        ongoing = await db.get(TaskItem, c.id)
        assert ongoing.status == "running" and ongoing.result_payload == old
        # Pending B and previously accepted C each count once. A/D cost nothing.
        reserved = (await db.get(AgentRun, run.id)).state["cost"]["reserved_cny"]
        assert reserved == pytest.approx(0.09 + b.result_payload["estimated_cny"])


async def test_silent_approval_dispatches_the_reviewed_legacy_value_once(sessions):
    from fastapi import HTTPException

    from app.schemas.execution import ReviewedTask

    model = "volcengine:doubao-seedance-2-5-260628"
    run, [task] = await seed(sessions, model=model)
    async with sessions() as db:
        target = await db.get(CanvasNode, task.target_node_id)
        params = {**target.config["params"], "audio": False}
        target.config = {**target.config, "params": params}
        await db.commit()
        reviewed = ReviewedTask(
            model_spec=model,
            target_node_id=target.id,
            generate_audio=True,
            estimated_cny=estimate_generation_cost_cny("video", model, params)[0],
        )
        args = dict(run=run, approved_task_ids=[task.id], reviewed_tasks={task.id: reviewed})
        with pytest.raises(HTTPException) as exc:
            await approvals.approve_run_pending_generations(db=db, **args)
        assert exc.value.status_code == 409 and "声音" in exc.value.detail
        await db.rollback()
    async with sessions() as db:
        reviewed.generate_audio = False
        assert await approvals.approve_run_pending_generations(db=db, **args) == [task.id]
        accepted = await db.get(TaskItem, task.id)
        assert accepted.result_payload["params"]["generate_audio"] is False
    with pytest.raises(SentToProvider):
        await execute(task)
    assert worker.execute_node_directly.await_args.kwargs["params"]["generate_audio"] is False
