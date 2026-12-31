"""Run accounting regressions with local SQLite, no vendor, model calls or Redis."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.deps import RunCostTracker
from app.models import AgentRun, Base, Canvas, Message, TaskItem, Thread, UsageAuditLog
from app.orchestration import agent_runner, lease, recovery
from app.services import usage_audit
from app.services.run_costs import reconcile_finished_run, refresh_run_cost


@pytest.fixture
async def ledger(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ledger.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(usage_audit, "_get_session_factory", lambda: factory)
        monkeypatch.setattr(lease, "_safe_publish", AsyncMock())
        async with factory() as db:
            db.add(Canvas(id="c"))
            await db.flush()
            db.add(Thread(id="th", canvas_id="c"))
            await db.commit()
        yield factory
    finally:
        await engine.dispose()


def task(run, key, status, estimate, **payload):
    return TaskItem(
        id=key,
        run_id=run,
        canvas_id="c",
        title="Test",
        instruction="Test",
        assigned_agent="image_agent",
        status=status,
        result_payload={"estimated_cny": estimate, **payload},
    )


def audit(run, category, amount, *, task_id=None, status="success", basis="exact_usage"):
    return UsageAuditLog(
        run_id=run,
        task_item_id=task_id,
        category=category,
        provider="test",
        model_id="test",
        status=status,
        cost_cny=Decimal(str(amount)),
        cost_basis=basis,
    )


async def test_field_ledger_37_calls_replayed_without_private_assets(ledger):
    # Anonymized, in millionths of a yuan. Separate manual subtitle operation
    # has no run_id. Zero values in this sample are failed calls.
    rows = [
        (14228, [14228], [], []),
        (133197, [7781, 5416], [("image", 120000, 0.16)], []),
        (43808, [19514, 6902, 10056, 7336], [("audio", 0, 0.08), ("audio", 0, 0.50)], []),
        (38735, [9647, 16462], [("audio", 11600, 0.0064)], [("vlm", 1026), ("asr", 0)]),
        (1468898, [15022, 13758], [("video", 1436710, 0.48)], [("vlm", 3408)]),
        (16896, [16896], [], []),
        (41756, [17747], [], [("vlm", 23248), ("asr", 0), ("vlm", 761)]),
        (152747, [16712, 16035], [("image", 120000, 0.16)], []),
        (133660, [8123, 5537], [("image", 120000, 0.16)], []),
        (14829, [14599], [], [("text_gen", 230)]),
        (9562, [9376], [], [("text_gen", 186)]),
        (12865, [12683], [], [("text_gen", 182)]),
    ]
    async with ledger() as db:
        db.add(audit(None, "vlm", 0.000671))
        total = Decimal(0)
        for n, (expected, chats, generations, tools) in enumerate(rows):
            run = f"run{n}"
            db.add(AgentRun(id=run, canvas_id="c", goal="fixture"))
            await db.flush()
            for amount in chats:
                db.add(audit(run, "agent_chat", amount / 1e6))
            if n in (2, 7):
                db.add(task(run, f"skip{n}", "cancelled", 0.16))
            for idx, (category, amount, estimate) in enumerate(generations):
                key = f"t{n}-{idx}"
                db.add(task(run, key, "completed" if amount else "failed", estimate))
                db.add(audit(run, category, amount / 1e6, task_id=key, status="success" if amount else "failed"))
            for category, amount in tools:
                db.add(audit(run, category, amount / 1e6, status="success" if amount else "failed"))
            await db.flush()
            cost = RunCostTracker(llm_cny=sum(chats) / 1e6, generation_cny=0.48)
            await lease._recompute_task_costs_ssot(db, run, cost)
            assert cost.spent_cny == expected / 1e6
            assert cost.reserved_cny == 0
            assert cost.cost_basis == "exact_usage"
            total += Decimal(str(cost.spent_cny))
            restored = RunCostTracker.from_dict(cost.to_dict())
            await refresh_run_cost(db, run, restored)
            assert restored.to_dict() == cost.to_dict()
        assert total == Decimal("2.081181")
        assert await db.scalar(select(func.count(UsageAuditLog.id))) == 37
        assert await db.scalar(select(func.sum(UsageAuditLog.cost_cny))) == Decimal("2.081852")


async def test_partial_approval_paid_failures_and_estimate_fallback(ledger):
    async with ledger() as db:
        db.add(AgentRun(id="run", canvas_id="c", goal="test"))
        await db.flush()
        db.add_all(
            [
                task("run", "missing", "completed", 0.16),
                task("run", "failed", "failed", 1.5),
                task("run", "skipped", "cancelled", 1.5),
                task("run", "paid", "running", 0.48),
                task("run", "waiting", "pending", 0.12, awaiting_approval=True),
                task("run", "ready", "ready", 0.16),
                audit("run", "vlm", 0.02, task_id="missing"),
                audit("run", "video", 1.43671, task_id="paid"),
                audit("run", "image", 0.12, task_id="failed", status="failed"),
                audit("run", "web_search", 0.01),
            ]
        )
        cost = RunCostTracker(budget_cny=2.0, tools_cny=0.01)
        await refresh_run_cost(db, "run", cost)
        assert cost.generation_cny == 1.71671
        assert cost.tools_cny == 0.03
        assert cost.cost_basis == "estimated"
        assert cost.reserved_cny == 0.16
        assert cost.remaining_cny == 0.09329
        assert not cost.can_spend(0.12)
        db.add(audit("run", "image", 0.12, task_id="missing"))
        await refresh_run_cost(db, "run", cost)
        assert cost.remaining_cny == 0.13329
        assert cost.can_spend(0.12)
        assert cost.cost_basis == "exact_usage"
        db.add(audit("run", "vlm", 0, basis="unknown"))
        await refresh_run_cost(db, "run", cost)
        assert cost.has_unpriced and cost.cost_basis == "unpriced"
        assert cost.remaining_cny == 0.13329


async def test_late_usage_replaces_estimate_once_without_touching_sibling_message(ledger):
    async with ledger() as db:
        db.add(AgentRun(id="r", canvas_id="c", thread_id="th", goal="test", status="running"))
        await db.flush()
        db.add(task("r", "t", "completed", 0.48))
        db.add(Message(id="m", thread_id="th", sender_role="assistant", metadata_json={"run_id": "r", "other": 2}))
        db.add(Message(id="other", thread_id="th", sender_role="assistant", metadata_json={"run_id": "other"}))
        db.add(audit("r", "agent_chat", 0.01))
        await db.commit()

    handle = await usage_audit.begin_audit(
        category="video", provider="volcengine", model_id="doubao-seedance-2-5-flash", run_id="r", task_item_id="t"
    )
    assert handle.audit_id
    async with ledger() as db:
        cost = RunCostTracker(llm_cny=0.01, budget_cny=1)
        await refresh_run_cost(db, "r", cost)
        assert cost.cost_basis == "pending" and cost.spent_cny == 0.49
        run = await db.get(AgentRun, "r")
        run.status = "completed"
        run.state = {"cost": cost.to_dict(), "other": 3}
        await db.commit()
        completed_at = await db.scalar(select(AgentRun.updated_at))
    await handle.finish(usage={"completion_tokens": 38830})
    await handle.finish(usage={"completion_tokens": 99999})
    await reconcile_finished_run(ledger, "r")
    lease._safe_publish.assert_awaited_once()
    event = lease._safe_publish.await_args.args[1]
    assert event.type == "run.cost" and event.data["reconciled"]
    assert event.data["spent_cny"] == 1.44671
    assert event.data["cost_basis"] == "exact_usage"

    await usage_audit.record_completed_audit(
        category="text_gen",
        provider="deepseek",
        model_id="deepseek-flash",
        action="title_gen",
        usage={"input_tokens": 1000, "output_tokens": 10},
        run_id="r",
    )
    async with ledger() as db:
        run = await db.get(AgentRun, "r")
        assert run.state["other"] == 3
        assert run.updated_at == completed_at
        current = RunCostTracker.from_dict(run.state["cost"])
        assert current.is_exhausted() and current.tools_cny > 0
        assert current.spent_cny == round(1.44671 + current.tools_cny, 6)
        meta = (await db.get(Message, "m")).metadata_json
        assert meta["other"] == 2 and meta["cost_cny"] == current.spent_cny
        assert meta["cost_basis"] == current.cost_basis
        assert (await db.get(Message, "other")).metadata_json == {"run_id": "other"}


async def test_inflight_chat_and_unlogged_turn_survive_reconciliation(ledger):
    async with ledger() as db:
        db.add(AgentRun(id="r", canvas_id="c", goal="test"))
        await db.flush()
        inflight = audit("r", "agent_chat", 0, status="running")
        db.add_all(
            [
                audit("r", "agent_chat", 0.01),
                inflight,
                task("r", "skip", "cancelled", 0),
                audit("r", "web_search", 0.02),
            ]
        )
        stale = RunCostTracker()
        await refresh_run_cost(db, "r", stale)
        assert stale.llm_cny == 0.01 and stale.cost_basis == "pending"
        cost = RunCostTracker(llm_cny=0.031, unaudited_llm_cny=0.001, has_unpriced=True, tools_cny=0.04)
        await refresh_run_cost(db, "r", cost)
        assert not cost.has_unpriced and cost.cost_basis == "pending"
        assert cost.spent_cny == 0.051
        inflight.status = "success"
        inflight.cost_cny = Decimal("0.021")
        restored = RunCostTracker.from_dict(cost.to_dict())
        await refresh_run_cost(db, "r", restored)
        assert restored.cost_basis == "estimated"
        assert restored.llm_cny == 0.032 and restored.spent_cny == 0.052


async def test_orphan_sweep_closes_pending_run_cost_once_and_allows_late_settlement(ledger, monkeypatch):
    monkeypatch.setattr(agent_runner, "get_session_factory", lambda: ledger)
    monkeypatch.setattr(recovery, "is_run_lease_held", AsyncMock(return_value=False))
    monkeypatch.setattr(recovery, "get_redis", lambda: pytest.fail("unexpected Redis access"))
    monkeypatch.setattr(recovery, "get_arq_pool", AsyncMock(side_effect=AssertionError("unexpected queue access")))
    reconcile = AsyncMock(wraps=reconcile_finished_run)
    monkeypatch.setattr(recovery, "reconcile_finished_run", reconcile)
    cost = RunCostTracker(llm_cny=0.04, tools_cny=0.012, cost_basis="pending")
    async with ledger() as db:
        db.add(
            AgentRun(
                id="r",
                canvas_id="c",
                thread_id="th",
                goal="test",
                status="completed",
                state={"cost": cost.to_dict()},
            )
        )
        db.add(
            Message(
                id="m",
                thread_id="th",
                sender_role="assistant",
                metadata_json={"run_id": "r", "cost_basis": "pending"},
            )
        )
        db.add_all([audit("r", "agent_chat", 0.01), audit("r", "web_search", 0.005)])
        await db.commit()
    chat = await usage_audit.begin_audit(
        category="agent_chat", provider="deepseek", model_id="deepseek-flash", run_id="r"
    )
    search = await usage_audit.begin_audit(category="web_search", provider="deepseek", model_id="search", run_id="r")
    async with ledger() as db:
        for handle in (chat, search):
            row = await db.get(UsageAuditLog, handle.audit_id)
            row.updated_at = datetime.now(UTC) - timedelta(days=1)
        await db.commit()

    assert (await recovery.recover_orphaned_work())["healed_audits"] == 2
    assert (await recovery.recover_orphaned_work())["healed_audits"] == 0
    reconcile.assert_awaited_once_with(ledger, "r")
    lease._safe_publish.assert_awaited_once()
    async with ledger() as db:
        snapshot = (await db.get(AgentRun, "r")).state["cost"]
        assert snapshot["cost_basis"] == "unpriced" and snapshot["has_unpriced"]
        assert snapshot["spent_cny"] == 0.052
        meta = (await db.get(Message, "m")).metadata_json
        assert meta["cost_basis"] == "unpriced" and meta["cost_cny"] == 0.052
    # A late response may cost less than the streamed subtotal. Replace it,
    # don't add the old estimate on top or permanently retain the warning.
    await chat.finish(usage={"input_tokens": 1000, "output_tokens": 10})
    await search.finish(media_count=1)
    async with ledger() as db:
        total = await db.scalar(select(func.sum(UsageAuditLog.cost_cny)))
        snapshot = (await db.get(AgentRun, "r")).state["cost"]
        assert snapshot["cost_basis"] == "exact_usage" and not snapshot["has_unpriced"]
        assert snapshot["spent_cny"] == float(total) < 0.052
        assert (await db.get(Message, "m")).metadata_json["cost_cny"] == float(total)


async def test_reopened_metered_vendor_poll_does_not_erase_or_double_charge(ledger):
    async with ledger() as db:
        db.add(AgentRun(id="r", canvas_id="c", goal="test", status="running"))
        await db.flush()
        db.add(task("r", "t", "running", 0.48))
        await db.commit()
    context = dict(category="video", provider="volcengine", model_id="doubao-seedance-2-5-flash", task_item_id="t")
    handle = await usage_audit.begin_audit(**context, run_id="r", params={"duration": 4})
    await handle.finish(status="failed", vendor_task_id="v", usage={"completion_tokens": 38830})
    for outcome in ("failed", "success"):
        resumed = await usage_audit.resume_audit_by_vendor_task(
            **context, vendor_task_id="v", run_id="r", params={"duration": 30}
        )
        assert resumed.params["duration"] == 4
        assert resumed.audit_id == handle.audit_id
        async with ledger() as db:
            cost = RunCostTracker()
            await refresh_run_cost(db, "r", cost)
            assert cost.spent_cny == 1.43671 and cost.reserved_cny == 0
            assert cost.cost_basis == "pending"
        await resumed.finish(status=outcome)
        async with ledger() as db:
            row = (await db.scalars(select(UsageAuditLog))).one()
            assert row.status == outcome
            assert row.vendor_usage == {"completion_tokens": 38830}
            assert row.pricing_detail["version"] == usage_audit.PRICING_VERSION
            assert row.cost_cny == Decimal("1.43671") and row.cost_basis == "exact_usage"


async def test_reconcile_repair_stale_reply_without_rewriting_later_interim(ledger):
    async with ledger() as db:
        snapshot = RunCostTracker(llm_cny=0.01, cost_basis="exact_usage").to_dict()
        db.add(
            AgentRun(id="r", canvas_id="c", thread_id="th", goal="test", status="completed", state={"cost": snapshot})
        )
        db.add(audit("r", "agent_chat", 0.01))
        db.add(Message(id="m", thread_id="th", sender_role="assistant", metadata_json={"run_id": "r"}))
        await db.commit()
        interim = {"run_id": "r", "interim_steer_reply": True}
        db.add(Message(id="z", thread_id="th", sender_role="assistant", metadata_json=interim))
        await db.commit()

    await reconcile_finished_run(ledger, "r")
    await reconcile_finished_run(ledger, "r")
    lease._safe_publish.assert_awaited_once()
    async with ledger() as db:
        assert (await db.get(Message, "z")).metadata_json == interim
        reply = (await db.get(Message, "m")).metadata_json
        assert reply["cost_cny"] == 0.01 and reply["cost_basis"] == "exact_usage"


@pytest.mark.parametrize("stopped", [False, True])
async def test_background_completion_replaces_pending_counts_in_reply_and_live_event(ledger, monkeypatch, stopped):
    from app.orchestration import task_executor

    send = AsyncMock()
    monkeypatch.setattr(task_executor, "_safe_publish", send)
    async with ledger() as db:
        db.add(
            AgentRun(
                id="r",
                canvas_id="c",
                thread_id="th",
                goal="test",
                status="cancelled" if stopped else "completed",
                state={
                    "generation_outcomes": {"pending": 1},
                    "changeset": [
                        {"kind": "generate", "node_id": "late", "task_id": "t", "after_version": 3},
                        {"kind": "generate", "node_id": "late", "task_id": "other", "after_version": 4},
                        {"kind": "generate", "node_id": "other", "task_id": "t", "after_version": 5},
                    ],
                },
            )
        )
        await db.flush()
        item = task("r", "t", "running", 0.48)
        from app.models.canvas import CanvasNode

        db.add(CanvasNode(id="late", node_type="image", title="晚到图片", canvas_id="c"))
        await db.flush()
        item.target_node_id = "late"
        db.add(item)
        db.add(
            Message(
                id="m",
                thread_id="th",
                sender_role="system_stopped" if stopped else "assistant",
                metadata_json={
                    "run_id": "r",
                    "changeset_summary": {"total": 1, "changed_node_ids": []},
                    "generation_outcomes": {"pending": 1},
                    "folded_action_log": "未结束 1",
                },
            )
        )
        await db.commit()
        item.status = "completed"
        assert await task_executor._cascade_cancel_dependents_and_sync_cost(
            db, run_id="r", canvas_id="c", failed_or_cancelled_ids=set(), reason_prefix=""
        )
    async with ledger() as db:
        state = (await db.get(AgentRun, "r")).state
        meta = (await db.get(Message, "m")).metadata_json
        event = next(c.args[1].data for c in send.await_args_list if c.args[1].type == "run.cost")
        assert event["reconciled"] and event["reply_id"] == "m"
        assert (
            state["generation_outcomes"]
            == meta["generation_outcomes"]
            == event["generation_outcomes"]
            == {"completed": 1}
        )
        assert event["settled_node_ids"] == meta["changeset_summary"]["changed_node_ids"] == ["late"]
        assert event["settled_node_versions"] == meta["changeset_summary"]["changed_node_versions"] == {"late": 3}
        assert "settled_node_versions" not in state["cost"]
        if stopped:
            assert event["settled_node_ids"] == meta["selected_node_ids"] == ["late"]
        assert "生成成功 1" in meta["folded_action_log"] and "未结束" not in meta["folded_action_log"]


async def test_long_run_projects_only_billing_fields_and_skips_one_reservation(ledger):
    from sqlalchemy import event

    async with ledger() as db:
        db.add(AgentRun(id="many", canvas_id="c", goal="test"))
        await db.flush()
        for index in range(200):
            db.add(task("many", str(index), "ready", 1, awaiting_approval=index % 2 == 1, debug="x" * 8192))
        await db.commit()

    queries = []
    async with ledger() as db:

        def collect(conn, cursor, statement, params, ctx, many):
            queries.append(statement)

        event.listen(db.bind.sync_engine, "before_cursor_execute", collect)
        cost = RunCostTracker()
        try:
            await refresh_run_cost(db, "many", cost, replacing_task_id="0")
        finally:
            event.remove(db.bind.sync_engine, "before_cursor_execute", collect)
        assert cost.reserved_cny == 99
        assert len(queries) == 2
        assert queries[1].upper().count("JSON_EXTRACT") == 2
        assert "result_payload AS" not in queries[1]


async def test_stop_preserves_previously_completed_targets_and_repairs_older_receipts(ledger):
    from app.models.canvas import CanvasNode
    from app.services.run_cancellation import cancel_agent_run_in_tx
    from app.services.run_costs import sync_run_reply_cost

    async with ledger() as db:
        run = AgentRun(id="r", canvas_id="c", thread_id="th", goal="test", status="running", state={})
        db.add_all([run, CanvasNode(id="done", node_type="image", canvas_id="c")])
        await db.flush()
        job = task("r", "t", "completed", 0.5)
        job.target_node_id = "done"
        db.add(job)
        await db.flush()
        events = await cancel_agent_run_in_tx(db, run, reason="manual_stop", defer_run_cancel_redis=True)
        await db.flush()
        event = next(e for e in events if e.type == "run.stopped")
        assert event.data["selected_node_ids"] == ["done"]
        assert event.data["changeset_summary"]["changed_node_ids"] == ["done"]
        msg = await db.get(Message, "msg_stop_r")
        assert msg.metadata_json["selected_node_ids"] == ["done"]
        msg.metadata_json = {**msg.metadata_json, "selected_node_ids": ["written"]}
        await db.flush()
        settlement = {}
        _, changed = await sync_run_reply_cost(db, run, run.state["cost"], settlement=settlement)
        assert changed and settlement["settled_node_ids"] == msg.metadata_json["selected_node_ids"] == [
            "written",
            "done",
        ]
        assert "settled_node_versions" not in settlement
        await db.flush()
        assert not (await sync_run_reply_cost(db, run, run.state["cost"]))[1]
