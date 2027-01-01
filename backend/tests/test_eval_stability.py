"""Offline checks for eval execution, grading, and cost accounting. No provider calls."""

import asyncio
import json
import os
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import override_allow_model_requests
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.evals import runner_proc
from app.evals.graders import calculate_eval_cost_cny, compute_run_summary_metrics, evaluate_with_llm_judge
from app.evals.trial_driver import execute_single_eval_trial
from app.models import Base
from app.models.evals import EvalCase, EvalRun, EvalTrialResult

MODEL = "deepseek:deepseek-flash"


@pytest.fixture
async def control(tmp_path, monkeypatch):
    url = f"sqlite+aiosqlite:///{tmp_path}/control.db"
    if os.getenv("LUMEN_TEST_POSTGRES") == "1":
        settings = get_settings()
        assert settings.app_env == "test" and settings.database_url.startswith("postgresql+asyncpg://")
        url = settings.database_url
    engine = create_async_engine(url)
    if url.startswith("sqlite"):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    key = uuid4().hex
    async with factory() as db:
        db.add(EvalCase(case_key=key, suite="smoke", title="probe", turns_json=[{"user": "请介绍一下产品"}]))
        db.add(
            EvalRun(
                id=key, name=key, candidate_model_spec=MODEL, enable_judge=False, case_keys_json=[key], total_trials=1
            )
        )
        await db.commit()

    async def offline_runtime(*args, **kwargs):
        return get_settings()

    monkeypatch.setattr(runner_proc, "build_eval_runtime_settings_async", offline_runtime)
    try:
        yield key, factory, url
    finally:
        await engine.dispose()


async def test_duplicate_delivery_does_not_restart_a_running_or_finished_batch(control):
    key, factory, url = control
    calls = 0

    async def answer(msgs, info):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.08)
        return ModelResponse(parts=[TextPart("可以创建画布和剪辑短片。")])

    async def execute():
        return await runner_proc.execute_eval_run(
            key, control_db_url=url, override_candidate_model=FunctionModel(answer)
        )

    assert await asyncio.gather(execute(), execute()) == [0, 0]
    assert await execute() == 0
    async with factory() as db:
        run = await db.get(EvalRun, key)
        assert run.status == "completed"
        assert calls == 1
        assert run.completed_trials == run.total_trials == 1
        assert (
            await db.scalar(select(func.count()).select_from(EvalTrialResult).where(EvalTrialResult.eval_run_id == key))
            == 1
        )


async def test_budget_zero_never_reverts_to_default_or_calls_a_model(control):
    key, factory, url = control
    async with factory() as db:
        run = await db.get(EvalRun, key)
        run.max_cost_cny = 0
        await db.commit()
    calls = []

    def forbidden(msgs, info):
        calls.append(True)
        return ModelResponse(parts=[TextPart("unreachable")])

    await runner_proc.execute_eval_run(key, control_db_url=url, override_candidate_model=FunctionModel(forbidden))
    async with factory() as db:
        run = await db.get(EvalRun, key)
        assert not calls
        assert run.status in {"failed", "budget_stopped"}


async def test_noop_does_not_pass_text_only_task():
    result = await execute_single_eval_trial(
        case={
            "case_key": "product",
            "turns_json": [{"user": "你能做什么？"}],
            "code_checks_json": {"expected_run_status": "completed", "tool_calls_count_max": 0},
        },
        trial_index=1,
        candidate_model_spec=MODEL,
        enable_judge=False,
        override_candidate_model=FunctionModel(lambda msgs, info: ModelResponse(parts=[TextPart("。")])),
    )
    assert result["status"] == "completed"
    assert not result["overall_passed"]


async def test_each_turn_sees_only_its_own_canvas():
    steps = iter(
        [
            ModelResponse(parts=[TextPart("第一轮先不创建节点。")]),
            ModelResponse(
                parts=[
                    ToolCallPart(
                        "canvas_ops",
                        {"ops": [{"op": "create_node", "node_type": "image", "title": "海报", "ref": "poster"}]},
                    )
                ]
            ),
            ModelResponse(parts=[TextPart("已添加海报节点。")]),
        ]
    )

    def answer(msgs, info):
        return next(steps)

    checks = {"canvas_checks": {"min_nodes_by_type": {"image": 1}}}
    result = await execute_single_eval_trial(
        case={
            "case_key": "multi",
            "turns_json": [
                {"user": "先想一个海报主题", "turn_code_checks": checks},
                {"user": "添加一个空白图片节点叫海报", "turn_code_checks": checks},
            ],
        },
        trial_index=1,
        candidate_model_spec=MODEL,
        enable_judge=False,
        override_candidate_model=FunctionModel(answer),
    )
    assert result["status"] == "completed", result["error_message"]
    matches = [a["passed"] for a in result["code_assertions_json"] if "min_nodes_by_type" in a["name"]]
    assert matches == [False, True], result["code_assertions_json"]
    assert result["overall_passed"] is False


async def _judge(fn):
    return await evaluate_with_llm_judge(
        case_meta={"case_key": "quality"},
        judge_rubric={
            "enabled": True,
            "criteria": [{"name": "style", "weight": 1}, {"name": "continuity", "weight": 2}],
            "pass_threshold": 3.5,
        },
        trial_bundle={"final_reply": "test"},
        judge_model_spec=MODEL,
        override_model=FunctionModel(fn),
    )


async def test_judge_cannot_drop_a_required_dimension_or_count_it_twice():
    for names in (["style"], ["style", "style"], ["style", "continuity", "extra"], []):

        def partial(msgs, info, names=names):
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        info.output_tools[0].name,
                        {
                            "passed": True,
                            "overall_score": 5,
                            "dimensions": [{"name": name, "score": 5} for name in names],
                        },
                    )
                ]
            )

        res = await _judge(partial)
        assert res["judge_status"] == "unknown"
        assert res["judge_passed"] is None


async def test_judge_fallback_counts_all_billable_responses():
    calls = []

    def malformed(msgs, info):
        calls.append(1)
        txt = "not valid" if info.output_tools else json.dumps({"verdict_status": "unknown"})
        return ModelResponse(parts=[TextPart(txt)], usage=RequestUsage(input_tokens=1000, output_tokens=500))

    res = await _judge(malformed)
    assert len(calls) > 1
    assert res["judge_status"] == "unknown"
    assert res["judge_input_tokens"] == len(calls) * 1000
    assert res["judge_output_tokens"] == len(calls) * 500
    assert res["judge_cost_cny"] == pytest.approx(
        calculate_eval_cost_cny("deepseek", "deepseek-flash", len(calls) * 1000, len(calls) * 500)[0]
    )


def test_eval_sample_counts_keep_rare_tool_calls_and_unpriced_cases_distinct():
    data = [dict(case_key_snapshot="a", status="completed") for _ in range(250)]
    data.append(dict(case_key_snapshot="b", status="completed", tool_call_count=1, has_unpriced_cost=True))
    result = compute_run_summary_metrics(data, trials_per_case=1)
    health = result["scorecard"]["trajectory_health"]
    assert health["avg_tool_calls"] == 0
    assert health["total_tool_calls"] == 1
    assert not result["per_case"]["a"]["has_unpriced_cost"]
    assert result["per_case"]["b"]["has_unpriced_cost"]


def test_incomplete_samples_are_not_strict_passes_and_tokens_include_judge():
    data = [
        dict(
            case_key_snapshot="x",
            status="completed",
            overall_passed=True,
            input_tokens=10,
            output_tokens=20,
            judge_input_tokens=30,
            judge_output_tokens=40,
        ),
        dict(case_key_snapshot="x", status="skipped_budget"),
    ]
    result = compute_run_summary_metrics(data, trials_per_case=2)
    assert not result["per_case"]["x"]["all_pass"]
    assert result["scorecard"]["accuracy_and_stability"]["strict_all_pass_rate"] == 0
    cost = result["scorecard"]["cost_and_performance"]
    assert cost["total_input_tokens"] + cost["total_output_tokens"] == 100


async def test_stop_before_judge_after_candidate_exhausts_shared_budget(control):
    key, factory, url = control
    async with factory() as db:
        run = await db.get(EvalRun, key)
        run.max_total_tokens = 1000
        run.enable_judge = True
        run.judge_model_spec = MODEL
        run.trials_per_case = 3
        run.total_trials = 3
        run.concurrency = 1
        case = await db.scalar(select(EvalCase).where(EvalCase.case_key == key))
        case.judge_rubric_json = {"enabled": True}
        await db.commit()
    calls = []

    def candidate(msgs, info):
        calls.append("candidate")
        return ModelResponse(parts=[TextPart("可创建海报。")], usage=RequestUsage(input_tokens=900, output_tokens=100))

    def judge(msgs, info):
        calls.append("judge")
        return ModelResponse(parts=[TextPart("{}")])

    assert (
        await runner_proc.execute_eval_run(
            key,
            control_db_url=url,
            override_candidate_model=FunctionModel(candidate),
            override_judge_model=FunctionModel(judge),
        )
        == 0
    )
    assert calls == ["candidate"]
    async with factory() as db:
        run = await db.get(EvalRun, key)
        assert run.status == "budget_stopped"
        assert run.completed_trials == 1 and run.passed_trials == 0
        assert run.summary_metrics_json["skipped_budget_trials"] == 2
        assert run.summary_metrics_json["scorecard"]["cost_and_performance"]["total_input_tokens"] == 900
        assert run.candidate_cost_cny > 0 and not run.judge_cost_cny


async def test_late_batch_result_cannot_promote_failed_run_or_override_cancel(control):
    key, factory, _ = control
    async with factory() as db:
        run = await db.get(EvalRun, key)
        run.status = "cancelling"
        await db.commit()
    for _ in range(2):
        await runner_proc._sync_run_aggregates(factory, key, final_status="completed", compute_summary=True)
        async with factory() as db:
            assert (await db.get(EvalRun, key)).status == "cancelled"


async def test_model_and_number_of_turns_change_estimate(control):
    from app.api.v1.admin_evals import EvalRunEstimateRequest, estimate_eval_run

    key, factory, _ = control
    async with factory() as db:
        req = EvalRunEstimateRequest(case_keys=[key], enable_judge=False, candidate_model_spec=MODEL)
        res = await estimate_eval_run(req, db)
        assert res["est_cost_cny_min"] > 0
        case = await db.scalar(select(EvalCase).where(EvalCase.case_key == key))
        case.turns_json = [*case.turns_json, {"user": "继续"}]
        await db.commit()
        two = await estimate_eval_run(req, db)
        assert two["est_cost_cny_min"] == 2 * res["est_cost_cny_min"]
        req.candidate_model_spec = "deepseek:deepseek-v4-pro"
        assert (await estimate_eval_run(req, db))["est_cost_cny_max"] != two["est_cost_cny_max"]
        run = await db.get(EvalRun, key)
        run.status = "cancelled"
        await db.commit()


async def test_agent_executes_real_ffmpeg_cut_then_edits_draft_only():
    from app.evals.dataset_loader import _dump_case_spec_columns, validate_all_yaml_datasets

    cases, errors = validate_all_yaml_datasets()
    assert not errors
    c = next(x for x in cases if x.case_key == "timeline_from_scratch_rough_cut_to_refine")
    case = {"case_key": c.case_key, **_dump_case_spec_columns(c)}
    cut = "雪夜归人成片"
    op = {
        "op": "export_rough_cut",
        "title": cut,
        "video_targets": ["风雪推门远景", "炉火对视中景", "窗前落雪特写"],
        "audio_target": "归人旁白",
        "bgm_target": "大提琴慢板配乐",
        "subtitle_target": "全片字幕稿",
        "transition": "cut",
    }
    ops = [
        item
        for clip in ["v_02", "v_03"]
        for item in [
            {"type": "set_transition", "target": clip, "transition": "dissolve", "duration_sec": 0.5},
            {"type": "add_sfx", "sfx_id": "sfx://whoosh_fast_01", "anchor_clip_id": clip, "volume_db": -20},
        ]
    ]
    edit = {"op": "edit_timeline", "target": cut, "expected_revision": 1, "render": False, "timeline_ops": ops}
    it = iter(
        [
            ToolCallPart("canvas_ops", {"ops": [op]}),
            TextPart("已合成初剪。"),
            ToolCallPart("canvas_ops", {"ops": [edit]}),
            TextPart("已保存时间轴草稿。"),
        ]
    )

    def answer(msgs, info):
        return ModelResponse(parts=[next(it)])

    with override_allow_model_requests(False):
        res = await execute_single_eval_trial(
            case=case,
            trial_index=1,
            enable_judge=False,
            candidate_model_spec=MODEL,
            override_candidate_model=FunctionModel(answer),
        )
    assert res["status"] == "completed", res["error_message"]
    assert res["overall_passed"] is True, res["code_assertions_json"]
    output = next(n for n in res["outcome_canvas_json"]["nodes"] if n["title"] == cut)
    assert output["status"] == "done" and output["output"]["url"].endswith(".mp4")
    # 3.5 + 4 + 4 seconds. Second turn edits the draft only, leaving the original render intact.
    assert output["output"]["duration"] == pytest.approx(11.5, abs=0.08)
    assert output["config"]["timeline_spec"]["revision"] == 2
    assert len(output["output"]["versions"]) == 1


async def test_meter_counts_streamed_replies_exactly_once():
    from pydantic_ai import Agent

    from app.evals.metering import EvalMeter

    async def stream(messages, info):
        yield "两个"
        yield "镜头"

    meter = EvalMeter()
    model = meter.wrap(FunctionModel(stream_function=stream), *MODEL.split(":"))
    async with Agent(model).run_stream("剪辑") as result:
        assert await result.get_output() == "两个镜头"
        usage = result.usage
    assert meter.responses == 1
    assert meter.input_tokens == usage.input_tokens > 0
    assert meter.output_tokens == usage.output_tokens > 0


@pytest.mark.parametrize("cycle", [False, True])
async def test_failed_or_cyclic_dag_cannot_wake_with_unresolved_dependents(tmp_path, cycle):
    from app.evals.trial_driver import _run_stub_generation_dag, _seed_trial_database
    from app.models.task import AgentRun, TaskItem
    from app.storage.local import LocalStorageProvider

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/dag.db")
    store = LocalStorageProvider(get_settings().model_copy(update={"storage_local_root": str(tmp_path)}))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            seed = await _seed_trial_database(db, storage=store, initial_canvas={}, run_config={})
            run = AgentRun(
                id="run",
                canvas_id=seed["canvas"].id,
                thread_id=seed["thread"].id,
                goal="成片",
                status="waiting_generation",
            )
            db.add(run)
            await db.flush()
            for tid, parent in [("a", "b"), ("b", "c"), ("c", "a" if cycle else None)]:
                db.add(
                    TaskItem(
                        id=tid,
                        run_id=run.id,
                        canvas_id=run.canvas_id,
                        title=tid,
                        assigned_agent="video_gen",
                        instruction="生成视频",
                        depends_on=[parent] if parent else [],
                        status="pending" if parent else "failed",
                    )
                )
            await db.commit()
            job = _run_stub_generation_dag(
                db, run=run, storage=store, node_id_to_alias={}, simulated_failures=[], failure_consumed={}
            )
            if cycle:
                with pytest.raises(ValueError, match="依赖"):
                    await job
                assert run.status == "waiting_generation"
            else:
                assert (await job)["cancelled"] == 2
                assert (await db.get(TaskItem, "a")).status == "cancelled"
    finally:
        await engine.dispose()


@pytest.mark.parametrize("cancel_during_judge", [False, True])
async def test_operator_cancel_keeps_known_usage_and_stops_active_model(control, monkeypatch, cancel_during_judge):
    key, factory, url = control
    monkeypatch.setattr(runner_proc, "EVAL_CANCEL_POLL_INTERVAL_SEC", 0.05)
    async with factory() as db:
        run = await db.get(EvalRun, key)
        run.enable_judge = cancel_during_judge
        run.judge_model_spec = MODEL
        case = await db.scalar(select(EvalCase).where(EvalCase.case_key == key))
        if cancel_during_judge:
            case.judge_rubric_json = {"enabled": True}
        else:
            case.turns_json = [{"user": "先介绍一下产品"}, {"user": "继续"}]
        await db.commit()
    calls = []
    interrupted = asyncio.Event()

    async def answer(msgs, info):
        calls.append(True)
        if len(calls) == 1:
            return ModelResponse(
                parts=[TextPart("可以编辑短片。")], usage=RequestUsage(input_tokens=500, output_tokens=50)
            )
        async with factory() as db:
            run = await db.get(EvalRun, key)
            run.status = "cancelling"
            await db.commit()
        try:
            await asyncio.sleep(15)
        finally:
            interrupted.set()

    model = FunctionModel(answer)
    await asyncio.wait_for(
        runner_proc.execute_eval_run(
            key, control_db_url=url, override_candidate_model=model, override_judge_model=model
        ),
        timeout=7,
    )
    async with factory() as db:
        run = await db.get(EvalRun, key)
        result = await db.scalar(select(EvalTrialResult).where(EvalTrialResult.eval_run_id == key))
        assert run.status == "cancelled" and interrupted.is_set()
        assert result is not None and result.status == "cancelled"
        assert result.input_tokens == 500 and result.output_tokens == 50
        assert run.total_cost_cny == result.candidate_cost_cny > 0
        assert run.has_unpriced_cost
        assert len(calls) == 2


async def test_lost_judge_response_does_not_trigger_another_request():
    import httpx

    calls = []

    async def timeout(msgs, info):
        calls.append(True)
        raise httpx.ReadTimeout("lost response")

    result = await _judge(timeout)
    assert result["judge_status"] == "error" and result["has_unpriced_cost"]
    assert len(calls) == 1


@pytest.mark.parametrize(("raw", "expected"), [(-1, 5.0), ("auto", 5.0), ("3.5s", 3.5)])
async def test_video_fixture_accepts_provider_duration_formats(tmp_path, raw, expected):
    from app.evals.mock_media import prepare_fixture_media
    from app.storage.local import LocalStorageProvider

    store = LocalStorageProvider(get_settings().model_copy(update={"storage_local_root": str(tmp_path)}))
    result = await prepare_fixture_media(store, "video", "sample", {"duration": raw, "ratio": "9:16"})
    assert result["duration"] == expected
    assert b"ftyp" in (await store.get_bytes(result["object_key"]))[:32]


async def test_missing_candidate_usage_stops_next_request():
    from decimal import Decimal

    import httpx
    from pydantic_ai import Agent

    from app.evals.metering import EvalBudget, EvalBudgetReached, EvalMeter

    budget = EvalBudget(Decimal(1), 5000)
    meter = EvalMeter(budget)
    calls = []

    async def lost(msgs, info):
        calls.append(True)
        raise httpx.ReadTimeout("request sent but no reply")

    agent = Agent(meter.wrap(FunctionModel(lost), *MODEL.split(":")))
    with pytest.raises(httpx.ReadTimeout):
        await agent.run("first")
    assert meter.unpriced and budget.reason
    with pytest.raises(EvalBudgetReached):
        await agent.run("second")
    assert len(calls) == 1


def test_unexecuted_cases_are_not_reported_as_added_or_removed():
    from app.evals.graders import compare_eval_runs

    def trial(key, skipped=False):
        return {
            "case_key_snapshot": key,
            "trial_index": 1,
            "status": "skipped_budget" if skipped else "completed",
            "overall_passed": not skipped,
        }

    run = {"trials_per_case": 1}
    result = compare_eval_runs(
        run, [trial("a"), trial("b", True), trial("c")], run, [trial("a", True), trial("b"), trial("c")]
    )
    assert result["overlap_count"] == 1
    assert result["added_cases"] == result["removed_cases"] == []
    assert result["comparison_warnings"]


async def test_judge_result_survives_progress_write_failure(control, monkeypatch):
    key, factory, url = control
    async with factory() as db:
        case = await db.scalar(select(EvalCase).where(EvalCase.case_key == key))
        case.judge_rubric_json = {"enabled": True, "criteria": [{"name": "quality"}]}
        run = await db.get(EvalRun, key)
        run.enable_judge = True
        run.judge_model_spec = MODEL
        db.add(
            EvalTrialResult(
                eval_run_id=key,
                case_id=case.id,
                case_key_snapshot=key,
                suite_snapshot=case.suite,
                trial_index=1,
                status="completed",
                code_passed=True,
                judge_status="error",
            )
        )
        await db.commit()

    def judge(msgs, info):
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name, {"passed": True, "dimensions": [{"name": "quality", "score": 5}]}
                )
            ],
            usage=RequestUsage(input_tokens=100, output_tokens=20),
        )

    original_sync = runner_proc._sync_run_aggregates

    async def failing_progress(*args, **kwargs):
        if not kwargs.get("compute_summary"):
            raise TimeoutError("progress update failed")
        await original_sync(*args, **kwargs)

    monkeypatch.setattr(runner_proc, "_sync_run_aggregates", failing_progress)
    await runner_proc.execute_eval_run(
        key, control_db_url=url, retry_judge_only=True, override_judge_model=FunctionModel(judge)
    )
    async with factory() as db:
        trial = await db.scalar(select(EvalTrialResult).where(EvalTrialResult.eval_run_id == key))
        assert trial.judge_status == "passed" and trial.overall_passed is True
        assert trial.judge_input_tokens == 100
        run = await db.get(EvalRun, key)
        assert run.status == "completed" and run.passed_trials == 1


async def test_queued_eval_executes_original_turn_after_manual_case_is_removed(control, monkeypatch):
    from unittest.mock import AsyncMock

    from app.api.v1 import admin_evals
    from app.models.user import User

    key, factory, url = control
    queue = AsyncMock()
    monkeypatch.setattr(admin_evals, "get_arq_pool", AsyncMock(return_value=queue))
    monkeypatch.setattr(admin_evals, "_model_has_credentials", lambda *_: True)
    async with factory() as db:
        old = await db.get(EvalRun, key)
        old.status = "completed"
        case = await db.scalar(select(EvalCase).where(EvalCase.case_key == key))
        case.source = "manual"
        admin = User(username="review" + key[:10], nickname="Reviewer", password_hash="unused", is_admin=True)
        db.add(admin)
        await db.commit()
        run = await admin_evals.create_eval_run(
            admin_evals.EvalRunCreateRequest(case_keys=[key], candidate_model_spec=MODEL, enable_judge=False), admin, db
        )
        queue.enqueue_job.assert_awaited_once()
        case.turns_json = [{"user": "changed while queued"}]
        await db.commit()
        await admin_evals.delete_eval_case(case.id, db)

    requests = []

    async def respond(messages, info):
        requests.append(str(messages))
        return ModelResponse(parts=[TextPart("可以创作图像、音频和视频。")])

    assert (
        await runner_proc.execute_eval_run(
            run["id"], control_db_url=url, override_candidate_model=FunctionModel(respond)
        )
        == 0
    )
    assert requests and "请介绍一下产品" in requests[0] and "changed while queued" not in requests[0]
    async with factory() as db:
        trial = await db.scalar(select(EvalTrialResult).where(EvalTrialResult.eval_run_id == run["id"]))
        assert trial is not None and trial.case_id is None and trial.case_key_snapshot == key
        assert trial.status == "completed"
        detail = await admin_evals.list_case_trials_for_run(run["id"], key, db)
        assert detail["case"]["turns"] == [{"user": "请介绍一下产品"}]
