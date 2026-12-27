"""Cross-request regressions. Vendors are simulated, persistence is real."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from test_canvas_fk_and_rollback import _make_strict_fk_db

from app.api.v1 import admin_evals, asr, voice_clones
from app.api.v1 import mcp_connectors as mcp
from app.evals.case_snapshot import freeze_cases
from app.evals.runner_proc import _load_cases_for_run
from app.mcp.client import MCPProbeResult
from app.models.canvas import Canvas
from app.models.evals import EvalCase, EvalRun, EvalTrialResult
from app.models.task import AgentRun
from app.models.user import User
from app.models.voice_clone import UserVoiceClone
from scripts import lumen_backup, lumen_monitor


@pytest.fixture
async def local_db(tmp_path):
    engine, factory = await _make_strict_fk_db(tmp_path, "boundary.db")
    try:
        async with factory() as db:
            user = User(id="u_boundary", username="boundary", nickname="boundary", password_hash="unused")
            db.add(user)
            await db.commit()
            yield db, factory, user
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "count,stop", [(63, "end"), (64, "end"), (65, "end"), (64, "disconnect"), (64, "failure"), (64, "stall")]
)
async def test_asr_full_queue_exit(local_db, monkeypatch, count, stop):
    _, factory, user = local_db
    ready = asyncio.Event()
    received = []
    frames = [i.to_bytes(2, "little") for i in range(count)]
    events = iter(
        [{"bytes": chunk} for chunk in frames]
        + [{"type": "websocket.disconnect"} if stop == "disconnect" else {"text": "END"}]
    )

    async def receive():
        event = next(events)
        if "bytes" not in event or event.get("bytes") == (64).to_bytes(2, "little"):
            ready.set()
        return event

    async def transcribe(source, **_kwargs):
        await ready.wait()
        # Let the receiver attempt to enqueue the final marker behind the last frame.
        for _ in range(3):
            await asyncio.sleep(0)
        if stop == "failure":
            raise RuntimeError("provider stopped")
        if stop == "stall":
            await asyncio.Event().wait()
        async for b in source:
            received.append(b)
        yield NS(log_id=None, text="complete", is_final=True, utterances=[])

    registry = NS(
        settings=NS(volcengine_speech_api_key=None, volcengine_speech_app_id=None, deepseek_api_key="stub"),
        resolve_audio=lambda spec: (NS(provider_name="deepseek", stream_transcribe=transcribe), None),
    )
    ws = NS(accept=AsyncMock(), close=AsyncMock(), send_json=AsyncMock(), receive=receive)
    audit = AsyncMock()
    monkeypatch.setattr(asr, "extract_client_ip", lambda _: "127.0.0.1")
    monkeypatch.setattr(asr, "decode_access_token_payload", lambda _: {"sub": user.id})
    monkeypatch.setattr(asr, "verify_token_password_fingerprint", lambda *_: True)
    monkeypatch.setattr(asr, "get_session_factory", lambda: factory)
    monkeypatch.setattr(asr, "registry_for_user", lambda _: registry)
    monkeypatch.setattr(asr, "record_completed_audit", audit)
    if stop == "stall":
        monkeypatch.setattr(asr, "MAX_ASR_SESSION_DURATION_SEC", 0.25)
    async with asyncio.timeout(3):
        await asr.stream_asr_websocket(ws, "stub", None, "pcm", 16000, None)
    assert user.id not in asr._ACTIVE_ASR_SESSIONS_BY_USER
    ws.close.assert_awaited_once()
    if stop in ("failure", "stall"):
        assert audit.await_args.kwargs["status"] == "failed"
        assert ws.send_json.await_args.args[0]["error"]
    else:
        assert received == frames
        assert audit.await_args.kwargs["input_payload"]["audio_bytes"] == count * 2


@pytest.mark.parametrize("change", ["transport", "error", "rename", "tools", "credentials"])
async def test_mcp_sync_revalidates_probe_configuration(local_db, monkeypatch, change):
    db, factory, user = local_db
    tools = [dict(name="search", description="read", access_kind="read")]
    created = await mcp.create_mcp_connector(
        mcp.McpConnectorCreateRequest(
            name="tester",
            slug="tester",
            transport="streamable_http",
            endpoint_url="https://service.example.com/mcp",
            auth_type="none",
            permission_mode="confirm_writes",
            is_enabled=True,
            tools_snapshot=tools,
            enabled_tool_names=["search"],
        ),
        user,
        db,
    )
    cid = created["id"]
    updates = {
        "rename": dict(name="renamed"),
        "transport": dict(transport="sse"),
        "tools": dict(
            tools_snapshot=[dict(name="fresh", description="new", access_kind="read")], enabled_tool_names=["fresh"]
        ),
        "credentials": dict(auth_type="bearer", auth_token="changed-credential"),
        "error": dict(transport="sse"),
    }

    async def probe(**kwargs):
        async with factory() as other:
            await mcp.update_mcp_connector(cid, mcp.McpConnectorUpdateRequest(**updates[change]), user, other)
        if change == "error":
            raise mcp.MCPSecurityError("stale failure")
        return MCPProbeResult(
            detected_transport="streamable_http",
            normalized_url=kwargs["endpoint_url"],
            server_name="old",
            server_version="1",
            latency_ms=50,
            tools=tools,
            dropped_tool_count=0,
        )

    monkeypatch.setattr(mcp, "probe_mcp_endpoint", probe)
    if change == "rename":
        assert (await mcp.sync_mcp_connector_tools(cid, user, db))["name"] == "renamed"
    else:
        with pytest.raises(HTTPException) as err:
            await mcp.sync_mcp_connector_tools(cid, user, db)
        assert err.value.status_code == (400 if change == "error" else 409)
        async with factory() as other:
            row = await other.get(mcp.UserMcpConnector, cid)
            assert not row.last_error
            assert row.transport == ("sse" if change in {"error", "transport"} else "streamable_http")
            assert row.enabled_tool_names == (["fresh"] if change == "tools" else ["search"])


async def test_eval_batch_freezes_inputs_and_rejects_corruption(local_db):
    db, factory, _ = local_db
    case = EvalCase(
        case_key="case",
        suite="s",
        title="before",
        turns_json=[{"message": "original"}],
        judge_rubric_json={"weight": 1},
    )
    db.add(case)
    await db.flush()
    run = EvalRun(
        name="freeze", candidate_model_spec="mock", case_keys_json=["case"], case_snapshot_json=freeze_cases([case])
    )
    legacy = EvalRun(status="completed", name="old", candidate_model_spec="mock", case_keys_json=["case"])
    db.add_all([run, legacy])
    await db.commit()
    case.turns_json = [{"message": "new"}]
    case.judge_rubric_json = {"weight": 9}
    case.title = "after"
    await db.commit()
    assert (await _load_cases_for_run(db, legacy))[0].title == "after"
    case.is_archived = True
    case.is_active = False
    await db.commit()
    async with factory() as other:
        queued = await other.get(EvalRun, run.id)
        (original,) = await _load_cases_for_run(other, queued)
        assert original.title == "before"
        assert original.turns_json == [{"message": "original"}]
        assert original.judge_rubric_json == {"weight": 1}
        details = await admin_evals.list_case_trials_for_run(queued.id, "case", other)
        assert details["case"]["title"] == "before"
        assert details["case"]["turns"] == [{"message": "original"}]
        original.judge_rubric_json["weight"] = 7
        assert (await _load_cases_for_run(other, queued))[0].judge_rubric_json == {"weight": 1}
        queued.case_snapshot_json = {}
        await other.commit()
        with pytest.raises(ValueError, match="Incomplete"):
            await _load_cases_for_run(other, queued)


async def test_review_binds_both_trials_and_allows_case_notes(local_db):
    db, _, user = local_db
    for side in ("a", "b"):
        db.add(
            EvalRun(
                status="completed", id=side, name=side, candidate_model_spec="mock", case_keys_json=["case", "other"]
            )
        )
        await db.flush()
        db.add(EvalTrialResult(id=side + "1", eval_run_id=side, case_key_snapshot="case", trial_index=1))
    await db.commit()

    async def submit(**changes):
        body = dict(
            case_key="case",
            baseline_run_id="a",
            candidate_run_id="b",
            left_trial_id="a1",
            right_trial_id="b1",
            verdict="right_better",
        )
        return await admin_evals.upsert_human_review(
            admin_evals.EvalHumanReviewRequest(**{**body, **changes}), user, db
        )

    # A solo annotation and a different reviewer's later vote must not populate my pair.
    await submit(baseline_run_id=None, left_trial_id=None, verdict="note", notes="solo")
    pair = await admin_evals.compare_runs("b", "a", user, db)
    assert pair["cases"][0]["review_verdict"] is None
    assert (await submit())["right_trial_id"] == "b1"
    colleague = User(id="reviewer", username="colleague", nickname="other", password_hash="unused")
    db.add(colleague)
    await db.commit()
    await admin_evals.upsert_human_review(
        admin_evals.EvalHumanReviewRequest(
            case_key="case", baseline_run_id="a", candidate_run_id="b", verdict="left_better"
        ),
        colleague,
        db,
    )
    pair = await admin_evals.compare_runs("b", "a", user, db)
    assert pair["cases"][0]["review_verdict"] == "right_better"
    for changes in [
        dict(left_trial_id="b1", right_trial_id="a1"),
        dict(case_key="other"),
        dict(left_trial_id="missing"),
        dict(candidate_run_id=None),
        dict(case_key="unknown", left_trial_id=None, right_trial_id=None),
    ]:
        with pytest.raises(HTTPException) as err:
            await submit(**changes)
        assert err.value.status_code == 422
    assert (await submit(left_trial_id=None, right_trial_id=None, verdict="note", notes="case note"))[
        "notes"
    ] == "case note"


async def test_cloud_voice_cleanup_claim_retry_and_recovery(local_db, monkeypatch):
    db, factory, user = local_db
    clone = UserVoiceClone(
        user_id=user.id,
        provider="dashscope",
        target_model=voice_clones.QWEN_TTS_VC_MODEL_ID,
        vendor_voice_id="voice",
        status="ready",
        source_audio_sha256="hash",
    )
    db.add(clone)
    await db.commit()
    provider = Mock(spec=voice_clones.DashScopeAudioProvider)

    async def attempt(*args):
        async with factory() as other:
            with pytest.raises(HTTPException) as err:
                await voice_clones.delete_my_voice_clone(clone.id, user, other)
            assert err.value.status_code == 409
        raise TimeoutError("private vendor error")

    provider.delete_voice = AsyncMock(side_effect=attempt)
    monkeypatch.setattr(voice_clones, "registry_for_user", lambda _: NS(resolve_audio=lambda spec: (provider, None)))

    async def remove():
        return await voice_clones.delete_my_voice_clone(clone.id, user, db)

    result = await remove()
    assert result["status"] == "delete_pending" and "private" not in result["warning"]

    async def listing(cleanup):
        return (
            await voice_clones.list_my_voice_clones(
                provider=None, target_model=None, include_cleanup=cleanup, current_user=user, db=db
            )
        )["items"]

    assert not await listing(False)
    await db.refresh(clone)
    assert (await listing(True))[0]["status"] == "delete_pending"
    # A crashed worker can be reclaimed, and an already absent cloud voice is a success.
    clone.status = "deleting"
    clone.updated_at = datetime.now(UTC) - timedelta(minutes=5)
    await db.commit()
    provider.delete_voice.side_effect = None
    provider.delete_voice.return_value = False
    assert (await remove())["status"] == "deleted"
    assert not await listing(True)
    assert (await remove())["status"] == "deleted"
    assert provider.delete_voice.await_count == 2
    await db.refresh(clone)
    assert "delete_vendor_warning" not in clone.meta


async def test_monitor_observes_long_run_failure_without_touching_original_alarm(local_db, monkeypatch):
    db, factory, _ = local_db
    monkeypatch.setattr(lumen_monitor, "get_session_factory", lambda: factory)
    canvas = Canvas(title="monitor")
    db.add(canvas)
    await db.flush()
    run = AgentRun(
        canvas_id=canvas.id, goal="test", status="running", created_at=datetime.now(UTC) - timedelta(hours=1)
    )
    db.add(run)
    await db.commit()
    assert run.failed_at is None
    run.status = "failed"
    await db.commit()
    when = run.failed_at
    run.summary = "late billing"
    await db.commit()
    assert run.failed_at == when
    result = await lumen_monitor.db_metrics()
    assert result["failed_runs_15m"] == 0 and result["failures_observed_15m"] == 1


def test_restore_media_sample_rejects_missing_truncated_and_outside_files(tmp_path):
    folder = tmp_path / "storage"
    folder.mkdir()
    (folder / "a").write_bytes(b"a")
    (tmp_path / "outside").write_bytes(b"a")
    record = {"id": "active", "object_key": "a", "file_size": 1}
    assert lumen_backup.verify_media_sample(folder, [record]) == 1
    assert lumen_backup.verify_media_sample(folder, []) == 0
    for changes in [
        dict(file_size=2),
        dict(object_key="gone"),
        dict(object_key="../outside"),
        dict(object_key=str(folder / "a")),
    ]:
        with pytest.raises(ValueError, match="active"):
            lumen_backup.verify_media_sample(folder, [{**record, **changes}])


async def test_dev_startup_can_reopen_pre_stability_database(monkeypatch, tmp_path):
    from sqlalchemy import text

    from app.core import database

    engine, _ = await _make_strict_fk_db(tmp_path, "development.db")
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    try:
        async with engine.begin() as conn:
            for statement in (
                "DROP INDEX ix_agent_runs_failed_at",
                "ALTER TABLE agent_runs DROP COLUMN failed_at",
                "ALTER TABLE eval_runs DROP COLUMN case_snapshot_json",
                "ALTER TABLE direct_jobs DROP COLUMN poll_snapshot",
                "DROP TABLE canvas_edit_revisions",
                "DROP INDEX ix_canvas_sync_requests_canvas_created",
            ):
                await conn.execute(text(statement))
        await database.init_db_tables()
        await database.init_db_tables()
        async with engine.connect() as conn:
            for table, name in (
                ("direct_jobs", "poll_snapshot"),
                ("eval_runs", "case_snapshot_json"),
                ("agent_runs", "failed_at"),
                ("canvas_edit_revisions", "revision"),
            ):
                await conn.execute(text(f"SELECT {name} FROM {table} LIMIT 1"))
    finally:
        await engine.dispose()


@pytest.mark.parametrize("deleted", [True, False])
async def test_frozen_trial_outlives_deleted_or_recreated_case(local_db, deleted):
    from app.evals.case_snapshot import trial_case_id

    db, factory, _ = local_db
    case = EvalCase(case_key="custom", title="sample", suite="s", source="manual")
    db.add(case)
    await db.flush()
    run = EvalRun(
        name="frozen", candidate_model_spec="mock", case_keys_json=["custom"], case_snapshot_json=freeze_cases([case])
    )
    db.add(run)
    await db.commit()
    (frozen,) = await _load_cases_for_run(db, run)
    if deleted:
        async with factory() as other:
            await admin_evals.delete_eval_case(case.id, other)
            other.add(EvalCase(case_key="custom", title="replacement", suite="s", source="manual"))
            await other.commit()
    trial = EvalTrialResult(
        eval_run_id=run.id, case_id=trial_case_id(frozen), case_key_snapshot=frozen.case_key, trial_index=1
    )
    db.add(trial)
    await db.commit()
    await db.refresh(trial)
    assert trial.case_id == (None if deleted else case.id)
    assert (await admin_evals.list_case_trials_for_run(run.id, "custom", db))["case"]["title"] == "sample"


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (404, "<html>Not Found</html>", None),
        (404, {"code": "ModelNotFound", "message": "model not found"}, None),
        (404, {"code": "VoiceNotFound"}, False),
        (400, {"code": "InvalidParameter", "message": "voice does not exist"}, False),
        (500, {"code": "InternalError", "message": "voice not found"}, None),
        (200, "<html>login</html>", None),
        (200, {"output": {}}, True),
    ],
)
async def test_voice_cleanup_requires_vendor_confirmation(monkeypatch, status, body, expected):
    from contextlib import asynccontextmanager

    import httpx

    from app.core.config import Settings

    provider = voice_clones.DashScopeAudioProvider(Settings(dashscope_api_key="stub"))
    response = httpx.Response(status, **({"text": body} if isinstance(body, str) else {"json": body}))

    @asynccontextmanager
    async def client(**_kwargs):
        yield NS(post=AsyncMock(return_value=response))

    monkeypatch.setattr(provider, "_borrow_http_client", client)
    result = provider.delete_voice("test-voice", voice_clones.QWEN_TTS_VC_MODEL_ID)
    if expected is None:
        with pytest.raises(RuntimeError):
            await result
    else:
        assert await result is expected
