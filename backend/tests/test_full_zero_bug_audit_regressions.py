"""Comprehensive regression tests for the full-project zero-bug audit (`P0-1`..`P0-7`, `P1-*`, `P2-*`).

Runs under global strict SQLite FK enforcement (`PRAGMA foreign_keys=ON` from `conftest.py`).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry
from app.agents.deps import AgentDeps, RunCostTracker
from app.agents.ops.batch_executor import execute_canvas_ops_batch
from app.agents.tools.generation_tools import cancel_generations, generate
from app.core.config import Settings
from app.core.database import get_db
from app.core.events import CanvasEvent
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.base import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.models.user import User
from app.orchestration import direct_runner, recovery, session_runner, task_executor
from app.providers.registry import get_registry_for_credentials
from app.storage.auth import is_internal_storage_url
from app.storage.local import LocalStorageProvider


def _dummy_ctx(deps: AgentDeps) -> Any:
    return SimpleNamespace(deps=deps)


async def _make_db(tmp_path: Path, name: str):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


# ---------------------------------------------------------------------------
# P0-1: Un-fenced `run.status` MUST NOT clobber `/stop` on interim DB commit
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p0_1_set_run_status_clean_does_not_clobber_external_stop(tmp_path: Path) -> None:
    engine, maker = await _make_db(tmp_path, "p0_1.db")
    try:
        async with maker() as setup_db:
            u = User(id="u_p01", username="u_p01", nickname="P01", password_hash="x")
            c = Canvas(id="c_p01", user_id=u.id, title="P0-1")
            t = Thread(id="t_p01", canvas_id=c.id, title="Main")
            r = AgentRun(id="r_p01", canvas_id=c.id, thread_id=t.id, status="queued", goal="test")
            setup_db.add_all([u, c, t, r])
            await setup_db.commit()

        async with maker() as runner_db:
            run = await runner_db.get(AgentRun, "r_p01")
            assert run is not None
            # Session runner mirrors status in-memory via set_committed_value (NOT dirty!)
            session_runner._set_run_status_clean(run, "running")
            assert run.status == "running"

            # Concurrently, /stop endpoint updates status to 'stopped' on another connection
            async with maker() as api_db:
                await api_db.execute(update(AgentRun).where(AgentRun.id == "r_p01").values(status="stopped"))
                await api_db.commit()

            # Runner writes an interim assistant message on main `runner_db` and commits
            runner_db.add(Message(thread_id="t_p01", sender_role="assistant", content="interim"))
            await runner_db.commit()

        async with maker() as verify_db:
            fresh = await verify_db.get(AgentRun, "r_p01")
            assert fresh is not None
            assert fresh.status == "stopped", "interim commit must NOT overwrite external /stop"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P0-2: task_executor locks AgentRun first & defers SSE strictly post-commit
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p0_2_cascade_cancel_defers_sse_strictly_after_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, maker = await _make_db(tmp_path, "p0_2.db")
    events_log: list[tuple[str, str]] = []

    async def _rec_publish(canvas_id: str, ev: CanvasEvent) -> str:
        events_log.append(("publish", ev.type))
        return "1-0"

    monkeypatch.setattr(task_executor, "_safe_publish", _rec_publish)
    monkeypatch.setattr(task_executor, "set_task_cancelled", lambda _tid: asyncio.sleep(0))

    try:
        async with maker() as setup_db:
            u = User(id="u_p02", username="u_p02", nickname="P02", password_hash="x")
            c = Canvas(id="c_p02", user_id=u.id, title="P0-2")
            t = Thread(id="t_p02", canvas_id=c.id, title="Main")
            r = AgentRun(id="r_p02", canvas_id=c.id, thread_id=t.id, status="waiting_generation", goal="g", state={})
            n1 = CanvasNode(id="n1_p02", canvas_id=c.id, node_type="image", title="N1", status="generating")
            n2 = CanvasNode(id="n2_p02", canvas_id=c.id, node_type="video", title="N2", status="queued")
            ti1 = TaskItem(
                id="tsk1_p02",
                run_id=r.id,
                canvas_id=c.id,
                target_node_id=n1.id,
                title="Img1",
                instruction="gen 1",
                assigned_agent="image_gen",
                status="running",
                result_payload={"estimated_cny": 0.2},
            )
            ti2 = TaskItem(
                id="tsk2_p02",
                run_id=r.id,
                canvas_id=c.id,
                target_node_id=n2.id,
                title="Vid2",
                instruction="gen 2",
                assigned_agent="video_gen",
                status="pending",
                depends_on=[ti1.id],
                result_payload={"estimated_cny": 1.5},
            )
            setup_db.add_all([u, c, t, r, n1, n2, ti1, ti2])
            await setup_db.commit()

        async with maker() as db:
            orig_commit = db.commit

            async def _tracked_commit():
                # No SSE events may be published BEFORE db.commit()!
                assert events_log == [], f"SSE published before commit: {events_log}"
                await orig_commit()
                events_log.append(("commit", "db"))

            monkeypatch.setattr(db, "commit", _tracked_commit)

            ti1_live = await db.get(TaskItem, "tsk1_p02")
            n1_live = await db.get(CanvasNode, "n1_p02")
            assert ti1_live is not None and n1_live is not None
            ti1_live.status = "failed"
            n1_live.status = "failed"

            await task_executor._cascade_cancel_dependents_and_sync_cost(
                db,
                run_id="r_p02",
                canvas_id="c_p02",
                failed_or_cancelled_ids={"tsk1_p02"},
                reason_prefix="上游失败",
                extra_updated_nodes=[n1_live],
                deferred_sse_events=[
                    (
                        "c_p02",
                        CanvasEvent(
                            type="node.status",
                            canvas_id="c_p02",
                            data={"node_id": "n1_p02", "status": "failed"},
                        ),
                    )
                ],
            )

            assert events_log[0] == ("commit", "db")
            published_types = [kind for op, kind in events_log[1:] if op == "publish"]
            assert "node.status" in published_types
            assert "task.item.updated" in published_types

        async with maker() as verify_db:
            ti2_after = await verify_db.get(TaskItem, "tsk2_p02")
            n2_after = await verify_db.get(CanvasNode, "n2_p02")
            assert ti2_after is not None and ti2_after.status == "cancelled"
            assert n2_after is not None and n2_after.status == "idle"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P0-3 + P1-13: recovery rolls back cleanly on skipped runs & honors max(hb, updated_at)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p0_3_and_p1_13_recovery_respects_fresh_heartbeat_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, maker = await _make_db(tmp_path, "p0_3.db")

    async def _false(*_a: Any, **_k: Any) -> bool:
        return False

    async def _noop(*_a: Any, **_k: Any) -> Any:
        return None

    import app.orchestration.agent_runner as _ar

    monkeypatch.setattr(_ar, "get_session_factory", lambda: maker)
    monkeypatch.setattr(recovery, "is_run_lease_held", _false)
    monkeypatch.setattr(recovery, "is_run_cancelled", _false)
    monkeypatch.setattr(recovery, "_safe_publish", _noop)

    try:
        old_ts = (datetime.now(UTC) - timedelta(minutes=15)).replace(tzinfo=None)
        fresh_hb = datetime.now(UTC).isoformat()
        async with maker() as db:
            u = User(id="u_p03", username="u_p03", nickname="P03", password_hash="x")
            c = Canvas(id="c_p03", user_id=u.id, title="P0-3")
            t = Thread(id="t_p03", canvas_id=c.id, title="Main")
            # Run with stale updated_at BUT fresh heartbeat_at (e.g., just woken from approval)
            r_fresh = AgentRun(
                id="r_fresh_hb",
                canvas_id=c.id,
                thread_id=t.id,
                status="running",
                goal="just woken",
                state={"heartbeat_at": fresh_hb},
                updated_at=old_ts,
            )
            db.add_all([u, c, t, r_fresh])
            await db.commit()

        await recovery.recover_orphaned_work()

        async with maker() as verify_db:
            r_after = await verify_db.get(AgentRun, "r_fresh_hb")
            assert r_after is not None
            assert r_after.status == "running", "fresh heartbeat must NOT be falsely recovered"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P0-4: Step-1 retryable LLM error MUST NOT duplicate consecutive UserPromptPart
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p0_4_step1_retry_does_not_duplicate_user_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, maker = await _make_db(tmp_path, "p0_4.db")
    seen_user_prompts_per_call: list[list[str]] = []
    call_count = 0

    def _flaky_model(msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        nonlocal call_count
        call_count += 1
        user_texts: list[str] = []
        for m in msgs:
            if isinstance(m, ModelRequest):
                for p in m.parts:
                    if isinstance(p, UserPromptPart):
                        user_texts.append(str(p.content))
        seen_user_prompts_per_call.append(user_texts)
        if call_count == 1:
            raise TimeoutError("transient upstream read timeout")
        return ModelResponse(parts=[TextPart(content="重试成功回复")])

    async def _noop(*_a: Any, **_k: Any) -> Any:
        return None

    async def _false(*_a: Any, **_k: Any) -> bool:
        return False

    import app.orchestration.agent_runner as _ar

    monkeypatch.setattr(session_runner, "_safe_publish", _noop)
    monkeypatch.setattr("app.core.redis.is_run_cancelled", _false)
    monkeypatch.setattr(_ar, "get_session_factory", lambda: maker)

    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"), storage_public_base_url="http://localhost:8000/static/storage"
        )
    )
    models = get_registry_for_credentials(deepseek_api_key="sk-test")

    try:
        async with maker() as db:
            u = User(id="u_p04", username="u_p04", nickname="P04", password_hash="x")
            c = Canvas(id="c_p04", user_id=u.id, title="P0-4")
            t = Thread(id="t_p04", canvas_id=c.id, title="Main")
            r = AgentRun(
                id="r_p04",
                canvas_id=c.id,
                thread_id=t.id,
                status="queued",
                goal="请给我一个三镜分镜脚本",
                state={"run_config": {"requester_user_id": u.id}},
            )
            db.add_all([u, c, t, r])
            await db.commit()

            await session_runner.run_canvas_agent_session(
                db=db,
                run=r,
                models=models,
                storage=storage,
                override_model=FunctionModel(_flaky_model),
            )

        assert call_count == 2
        assert len(seen_user_prompts_per_call) == 2
        # Retry call MUST NOT have duplicated the user prompt!
        assert len(seen_user_prompts_per_call[1]) == 1
        assert "三镜分镜脚本" in seen_user_prompts_per_call[1][0]
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P1-1 & P1-3: TOS internal URL scoping + private TOS never passed raw to Ark
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p1_1_and_p1_3_tos_url_scoping_and_private_tos_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import config as core_cfg

    # P1-1: Default tos_endpoint with empty tos_bucket must NOT match unrelated external TOS URLs
    s_local = Settings(storage_provider="local", tos_bucket="", tos_endpoint="tos-cn-beijing.volces.com")
    monkeypatch.setattr(core_cfg, "get_settings", lambda: s_local)
    assert not is_internal_storage_url("https://tos-cn-beijing.volces.com/other-bucket/a.png")

    # Configured bucket matches ONLY own bucket (virtual-host & path-style), NOT other buckets on same endpoint!
    s_tos = Settings(
        storage_provider="tos",
        tos_bucket="lumen-media-prod",
        tos_region="cn-beijing",
        tos_endpoint="tos-cn-beijing.volces.com",
    )
    monkeypatch.setattr(core_cfg, "get_settings", lambda: s_tos)
    assert is_internal_storage_url("https://lumen-media-prod.tos-cn-beijing.volces.com/users/u1/a.png")
    assert is_internal_storage_url("https://tos-cn-beijing.volces.com/lumen-media-prod/users/u1/a.png")
    assert not is_internal_storage_url("https://tos-cn-beijing.volces.com/other-public-bucket/a.png")

    # P1-3b: direct_runner._encode_url_for_cloud_provider with allow_base64=True must NOT
    # pass an unauthorized private internal TOS URL through verbatim!
    engine, maker = await _make_db(tmp_path, "p1_3.db")
    try:
        async with maker() as db:
            u1 = User(id="u1_p13", username="u1_p13", nickname="U1", password_hash="x")
            u2 = User(id="u2_p13", username="u2_p13", nickname="U2", password_hash="x")
            c1 = Canvas(id="c1_p13", user_id=u1.id, title="C1")
            n1 = CanvasNode(id="n1_p13", canvas_id=c1.id, node_type="image", title="N1")
            db.add_all([u1, u2, c1, n1])
            await db.commit()

            class _FakeTosStore(LocalStorageProvider):
                name = "tos"

                def get_public_url(self, object_key: str) -> str:
                    return f"https://lumen-media-prod.tos-cn-beijing.volces.com/{object_key.lstrip('/')}"

            fake_store = _FakeTosStore(
                Settings(
                    storage_provider="local",
                    storage_local_root=str(tmp_path / "tos_local"),
                    storage_public_base_url="https://lumen-media-prod.tos-cn-beijing.volces.com",
                )
            )
            victim_url = f"https://lumen-media-prod.tos-cn-beijing.volces.com/users/{u2.id}/secret.png"
            out = await direct_runner._encode_url_for_cloud_provider(
                victim_url,
                db=db,
                node=n1,
                storage=fake_store,
                requester_user_id=u1.id,
                allow_base64=True,
            )
            assert out is None, "unauthorized private TOS URL must NOT pass through raw"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P1-6 + P1-8 + P1-9 + P2-8: API null-handling, passive cascade delete, strict MIME
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p1_6_p1_8_p1_9_p2_8_canvas_null_patch_cascade_and_upload_mime(
    tmp_path: Path,
) -> None:
    engine, maker = await _make_db(tmp_path, "api_hardening.db")

    async def _override_get_db():
        async with maker() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with maker() as db:
            u = User(
                id="u_api_h",
                username="u_api_h",
                nickname="APIH",
                password_hash=hash_password("Pass123456!"),
            )
            c = Canvas(id="c_api_h", user_id=u.id, space_type="personal", title="Original")
            n1 = CanvasNode(id="n1_api_h", canvas_id=c.id, node_type="text", title="N1")
            n2 = CanvasNode(id="n2_api_h", canvas_id=c.id, node_type="image", title="N2")
            e1 = CanvasEdge(
                id="e1_api_h",
                canvas_id=c.id,
                source_node_id=n1.id,
                target_node_id=n2.id,
                edge_meta={"slot": "ref"},
            )
            t = Thread(id="t_api_h", canvas_id=c.id, title="Main")
            m = Message(thread_id=t.id, sender_role="user", content="hi")
            db.add_all([u, c, n1, n2, e1, t, m])
            await db.commit()
            tok = create_access_token(u.id, password_hash=u.password_hash)

        headers = {"Authorization": f"Bearer {tok}"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # P1-9 + P1-6 companion: PATCH canvas with explicit nulls keeps personal space & returns 200
            r_patch = await client.patch(
                "/api/v1/canvases/c_api_h",
                headers=headers,
                json={"space_type": None, "title": None, "viewport": None, "settings": None},
            )
            assert r_patch.status_code == 200, r_patch.text
            body = r_patch.json()
            assert body["space_type"] == "personal"
            assert body["title"] == "Original"

            # P2-8: PATCH edge with {"edge_meta": null} does NOT 500
            r_edge = await client.patch(
                "/api/v1/canvases/c_api_h/edges/e1_api_h",
                headers=headers,
                json={"edge_meta": None},
            )
            assert r_edge.status_code == 200, r_edge.text

            # P1-8: Active/dangerous MIMEs & MIME-vs-ext mismatch rejected
            for fname, mime, payload in (
                ("evil.xml", "text/xml", b"<root/>"),
                ("evil.js", "text/javascript", b"alert(1)"),
                ("evil.svg", "image/svg+xml", b"<svg/>"),
                ("mismatch.png", "video/mp4", b"\x89PNG\r\n\x1a\n"),
            ):
                r_up = await client.post(
                    "/api/v1/assets/upload",
                    headers=headers,
                    files={"file": (fname, payload, mime)},
                )
                assert r_up.status_code == 400, f"Expected 400 for {(fname, mime)}, got {r_up.status_code}"

            # P1-6: DELETE canvas cascades all nodes, edges, threads, messages via passive_deletes=True
            r_del = await client.delete("/api/v1/canvases/c_api_h", headers=headers)
            assert r_del.status_code == 204, r_del.text

        async with maker() as verify_db:
            assert await verify_db.get(Canvas, "c_api_h") is None
            assert (await verify_db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == "c_api_h"))).all() == []
            assert (await verify_db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == "c_api_h"))).all() == []
            assert (await verify_db.scalars(select(Thread).where(Thread.canvas_id == "c_api_h"))).all() == []
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


# ---------------------------------------------------------------------------
# P0-2 + P1-16: Real direct_runner execute_node_directly survives cover_url rollback without clobbering done
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p1_16_savepoint_protects_primary_node_from_stale_neighbor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.base import MediaGenerationResult
    from app.providers.registry import ModelRegistry
    from app.services.usage_audit import set_audit_session_factory

    tiny_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
        b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    class _FakeImgProvider:
        name = "volcengine"

        async def generate_image(self, req: Any, **_kw: Any) -> MediaGenerationResult:
            return MediaGenerationResult(
                provider="volcengine",
                model_id="doubao-seedream-5-0-lite",
                media_bytes=tiny_png,
                mime_type="image/png",
            )

    published_events: list[CanvasEvent] = []

    async def _rec_pub(_cid: str, ev: CanvasEvent) -> str:
        published_events.append(ev)
        return "1-0"

    async def _acquire_lock(*_a: Any, **_k: Any) -> str:
        return "tok_lock_p16"

    async def _noop(*_a: Any, **_k: Any) -> Any:
        return True

    monkeypatch.setattr(direct_runner, "_safe_publish", _rec_pub)
    monkeypatch.setattr(direct_runner, "acquire_node_lock", _acquire_lock)
    monkeypatch.setattr(direct_runner, "renew_node_lock", _noop)
    monkeypatch.setattr(direct_runner, "release_node_lock", _noop)

    engine, maker = await _make_db(tmp_path, "p1_16.db")
    set_audit_session_factory(maker)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"), storage_public_base_url="http://localhost:8000/static/storage"
        )
    )
    models = ModelRegistry(Settings(volcengine_ark_api_key="sk-test"))
    monkeypatch.setattr(models, "resolve_image", lambda *_a, **_k: (_FakeImgProvider(), "doubao-seedream-5-0-lite"))

    cover_update_failed = False
    try:
        async with maker() as db:
            u = User(id="u_p16", username="u_p16", nickname="P16", password_hash="x")
            c = Canvas(id="c_p16", user_id=u.id, title="P1-16", cover_url=None)
            n = CanvasNode(
                id="n_p16",
                canvas_id=c.id,
                node_type="image",
                title="Primary",
                status="idle",
                config={"prompt": "test prompt"},
            )
            db.add_all([u, c, n])
            await db.commit()

            orig_execute = db.execute

            async def _fail_cover_update(stmt, *args, **kwargs):
                nonlocal cover_update_failed
                sql_str = str(stmt)
                if "UPDATE canvases" in sql_str and "cover_url" in sql_str:
                    cover_update_failed = True
                    raise RuntimeError("simulated transient PG lock timeout on cover_url")
                return await orig_execute(stmt, *args, **kwargs)

            monkeypatch.setattr(db, "execute", _fail_cover_update)

            res = await direct_runner.execute_node_directly(
                db=db,
                node=n,
                prompt="一只站在雨夜霓虹下的黑猫",
                models=models,
                storage=storage,
                requester_user_id=u.id,
            )
            assert res.get("url")
            assert cover_update_failed is True
            assert any(ev.type == "node.output" and ev.data.get("status") == "done" for ev in published_events)

        async with maker() as verify_db:
            fresh = await verify_db.get(CanvasNode, "n_p16")
            assert fresh is not None
            assert fresh.status == "done", "cover_url failure must NEVER clobber committed done node to failed"
            assert (fresh.output or {}).get("url")
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P1-17 + P1-18: batch_executor CancelledError restores aliases, rolls back & cleans uploads
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p1_17_and_p1_18_batch_executor_cancelled_cleans_up_md_and_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, maker = await _make_db(tmp_path, "p1_17.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"), storage_public_base_url="http://localhost:8000/static/storage"
        )
    )

    try:
        async with maker() as db:
            u = User(id="u_p17", username="u_p17", nickname="P17", password_hash="x")
            c = Canvas(id="c_p17", user_id=u.id, title="P1-17")
            n_txt = CanvasNode(
                id="n_txt_p17",
                canvas_id=c.id,
                node_type="text",
                title="Script",
                status="done",
                output={"text": "第一幕：雨夜追逐"},
            )
            db.add_all([u, c, n_txt])
            await db.commit()

            aliases = AliasRegistry([n_txt])
            deps = AgentDeps(
                canvas_id=c.id,
                db=db,
                models=get_registry_for_credentials(),
                storage=storage,
                requester_user_id=u.id,
                aliases=aliases,
            )

            orig_commit = db.commit
            md_seen_before_cancel: list[Path] = []

            async def _cancel_on_commit():
                md_seen_before_cancel.extend(p for p in (tmp_path / "store").rglob("*.md") if p.is_file())
                raise asyncio.CancelledError("worker shutdown during commit")

            monkeypatch.setattr(db, "commit", _cancel_on_commit)

            with pytest.raises(asyncio.CancelledError):
                await execute_canvas_ops_batch(
                    deps=deps,
                    ops=[
                        {"op": "create_node", "node_type": "text", "title": "Temp", "ref": "tmp_ref"},
                        {"op": "save_to_assets", "target": aliases.alias_of(n_txt.id)},
                    ],
                )

            monkeypatch.setattr(db, "commit", orig_commit)
            # Prove save_to_assets actually uploaded a .md file BEFORE cancellation!
            assert len(md_seen_before_cancel) >= 1, "save_to_assets should have uploaded .md before commit"
            # Alias created during cancelled batch MUST be rolled back!
            assert deps.aliases.resolve("tmp_ref") is None
            # Uploaded .md file from save_to_assets MUST be deleted on cancellation!
            leftover_files = [p for p in (tmp_path / "store").rglob("*") if p.is_file()]
            assert leftover_files == [], f"Orphan files remained after cancellation: {leftover_files}"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P1-20 + P1-21: Partial enqueue cancels siblings & cancel_generations rolls back cleanly
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p1_20_and_p1_21_partial_enqueue_and_cancel_generations_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, maker = await _make_db(tmp_path, "p1_20.db")
    cancelled_in_redis: list[str] = []
    published: list[str] = []

    async def _rec_cancel(tid: str) -> None:
        cancelled_in_redis.append(tid)

    async def _rec_pub(_cid: str, ev: CanvasEvent) -> str:
        published.append(ev.type)
        return "1-0"

    monkeypatch.setattr("app.agents.tools.generation_tools.set_task_cancelled", _rec_cancel)
    monkeypatch.setattr("app.agents.tools.generation_tools._safe_publish", _rec_pub)

    enqueue_calls = 0

    class _FlakyPool:
        async def enqueue_job(self, *_a: Any, **_k: Any) -> None:
            nonlocal enqueue_calls
            enqueue_calls += 1
            if enqueue_calls == 2:
                raise RuntimeError("redis connection dropped mid-batch")

    async def _fake_pool() -> _FlakyPool:
        return _FlakyPool()

    monkeypatch.setattr("app.agents.tools.generation_tools.get_arq_pool", _fake_pool)

    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"), storage_public_base_url="http://localhost:8000/static/storage"
        )
    )

    try:
        async with maker() as db:
            u = User(id="u_p20", username="u_p20", nickname="P20", password_hash="x")
            c = Canvas(id="c_p20", user_id=u.id, title="P1-20")
            t = Thread(id="t_p20", canvas_id=c.id, title="Main")
            r = AgentRun(id="r_p20", canvas_id=c.id, thread_id=t.id, status="running", goal="g", state={})
            n1 = CanvasNode(id="n1_p20", canvas_id=c.id, node_type="image", title="Img1", status="idle")
            n2 = CanvasNode(id="n2_p20", canvas_id=c.id, node_type="image", title="Img2", status="idle")
            db.add_all([u, c, t, r, n1, n2])
            await db.commit()

            from app.providers.registry import ModelRegistry

            aliases = AliasRegistry([n1, n2])
            deps = AgentDeps(
                canvas_id=c.id,
                db=db,
                models=ModelRegistry(Settings(volcengine_ark_api_key="sk-ark-test")),
                storage=storage,
                run_id=r.id,
                requester_user_id=u.id,
                generation_mode="auto",
                aliases=aliases,
                cost=RunCostTracker(budget_cny=50.0),
            )

            msg = await generate(
                _dummy_ctx(deps),
                items=[
                    {"target": aliases.alias_of(n1.id), "prompt": "p1"},
                    {"target": aliases.alias_of(n2.id), "prompt": "p2"},
                ],
            )
            assert "入队" in msg or "失败" in msg or "错误" in msg or "异常" in msg
            # First task was enqueued before the 2nd failed -> MUST be cancelled in Redis!
            assert len(cancelled_in_redis) == 1
            # P1-R6: deps counters & cost rolled back AND failure SSE published to clear UI
            assert deps.dispatched_generation_batches == 0
            assert deps.cost.reserved_cny == pytest.approx(0.0)
            assert "task.item.updated" in published

            # P1-21: cancel_generations commit failure on `ready` task rolls back cleanly without SSE/deps leak
            n1.status = "queued"
            ti_live = TaskItem(
                id="tsk_cancel_test",
                run_id=r.id,
                canvas_id=c.id,
                target_node_id=n1.id,
                title="CancelMe",
                instruction="gen",
                assigned_agent="image_gen",
                status="ready",
                result_payload={"estimated_cny": 0.2},
            )
            db.add(ti_live)
            await db.commit()

            deps.active_generation_task_ids.append(ti_live.id)
            published.clear()
            cancelled_in_redis.clear()

            orig_commit = db.commit
            commit_attempted = False

            async def _boom_commit():
                nonlocal commit_attempted
                commit_attempted = True
                raise RuntimeError("db commit failed")

            monkeypatch.setattr(db, "commit", _boom_commit)
            res = await cancel_generations(_dummy_ctx(deps), task_ids=[ti_live.id])
            monkeypatch.setattr(db, "commit", orig_commit)

            assert commit_attempted is True, "cancel_generations must actually reach db.commit() for ready task"
            assert "失败" in res or "错误" in res or "异常" in res
            assert published == [], "No SSE events should fire when cancel_generations commit fails"
            assert cancelled_in_redis == [], "No Redis cancellation should fire when commit fails"
            assert "tsk_cancel_test" in deps.active_generation_task_ids
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P0-R1 + P2-R3: task_executor no_autoflush lock order & concurrent /stop guard
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p0_r1_and_p2_r3_task_executor_lock_order_and_stop_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import event

    engine, maker = await _make_db(tmp_path, "p0_r1.db")
    sql_log: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _trace(_conn, _cursor, statement, *_rest):
        sql_log.append(statement.strip())

    async def _noop(*_a: Any, **_k: Any) -> Any:
        return "1-0"

    monkeypatch.setattr(task_executor, "_safe_publish", _noop)
    monkeypatch.setattr(task_executor, "set_task_cancelled", _noop)

    try:
        async with maker() as setup_db:
            u = User(id="u_r1", username="u_r1", nickname="R1", password_hash="x")
            c = Canvas(id="c_r1", user_id=u.id, title="R1")
            t = Thread(id="t_r1", canvas_id=c.id, title="Main")
            r = AgentRun(id="r_r1", canvas_id=c.id, thread_id=t.id, status="waiting_generation", goal="g", state={})
            n1 = CanvasNode(id="n1_r1", canvas_id=c.id, node_type="image", title="N1", status="generating")
            ti1 = TaskItem(
                id="tsk1_r1",
                run_id=r.id,
                canvas_id=c.id,
                target_node_id=n1.id,
                title="Img1",
                instruction="gen",
                assigned_agent="image_gen",
                status="running",
                result_payload={"estimated_cny": 0.2},
            )
            setup_db.add_all([u, c, t, r, n1, ti1])
            await setup_db.commit()

        # 1. Verify with db.no_autoflush: SELECT CanvasNode + SELECT AgentRun happen BEFORE UPDATE task_items
        async with maker() as db:
            ti = await db.get(TaskItem, "tsk1_r1")
            assert ti is not None
            sql_log.clear()
            ti.status = "completed"
            with db.no_autoflush:
                nd = await db.scalar(
                    select(CanvasNode).where(CanvasNode.id == "n1_r1").execution_options(populate_existing=True)
                )
            assert nd is not None
            # Concurrently, /stop cancels the run & task on another session before cascade locks AgentRun!
            # Verify `db` itself emitted ZERO `UPDATE task_items` during `no_autoflush` SELECT CanvasNode!
            assert not any(s.startswith("UPDATE task_items") for s in sql_log)
            async with maker() as stop_db:
                await stop_db.execute(update(AgentRun).where(AgentRun.id == "r_r1").values(status="cancelled"))
                await stop_db.execute(update(TaskItem).where(TaskItem.id == "tsk1_r1").values(status="cancelled"))
                await stop_db.commit()

            sql_log.clear()
            committed = await task_executor._cascade_cancel_dependents_and_sync_cost(
                db,
                run_id="r_r1",
                canvas_id="c_r1",
                failed_or_cancelled_ids=set(),
                reason_prefix="",
                guard_running_task_id="tsk1_r1",
            )
            assert committed is False, "P2-R3: must not clobber concurrently /stop-cancelled task"
            # Verify no UPDATE task_items executed before SELECT agent_runs on `db`
            first_agent_run_idx = next((i for i, s in enumerate(sql_log) if "FROM agent_runs" in s), -1)
            first_task_update_idx = next((i for i, s in enumerate(sql_log) if s.startswith("UPDATE task_items")), -1)
            assert first_agent_run_idx != -1
            assert first_task_update_idx == -1 or first_agent_run_idx < first_task_update_idx

        async with maker() as verify_db:
            ti_after = await verify_db.get(TaskItem, "tsk1_r1")
            assert ti_after is not None and ti_after.status == "cancelled"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P0-R3: Public vs Private TOS delivery + cross-tenant auth on allow_base64=False
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p0_r3_direct_runner_public_vs_private_tos_and_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import config as core_cfg
    from app.storage.base import StorageProvider, StoredObject

    engine, maker = await _make_db(tmp_path, "p0_r3.db")

    class _FakeCloudTOS(StorageProvider):
        name = "tos"
        bucket = "lumen-media-prod"

        async def put_bytes(
            self, data: bytes, *, object_key: str, content_type: str = "application/octet-stream"
        ) -> StoredObject:
            return StoredObject(
                storage_provider="tos",
                object_key=object_key,
                public_url=self.get_public_url(object_key),
                file_size=len(data),
                mime_type=content_type,
            )

        async def delete(self, object_key: str) -> None:
            return None

        async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
            return None

        def get_public_url(self, object_key: str) -> str:
            return f"https://lumen-media-prod.tos-cn-beijing.volces.com/{object_key.lstrip('/')}"

        async def create_presigned_get(self, object_key: str, *, expires_seconds: int = 900) -> str | None:
            return f"https://lumen-media-prod.tos-cn-beijing.volces.com/{object_key.lstrip('/')}?X-Tos-Signature=signed"

    store = _FakeCloudTOS()

    try:
        async with maker() as db:
            u1 = User(id="u1_r3", username="u1_r3", nickname="U1", password_hash="x")
            u2 = User(id="u2_r3", username="u2_r3", nickname="U2", password_hash="x")
            c1 = Canvas(id="c1_r3", user_id=u1.id, title="C1")
            n1 = CanvasNode(id="n1_r3", canvas_id=c1.id, node_type="video", title="V1")
            db.add_all([u1, u2, c1, n1])
            await db.commit()

            own_url = f"https://lumen-media-prod.tos-cn-beijing.volces.com/canvas/{c1.id}/clip.mp4"
            victim_url = f"https://lumen-media-prod.tos-cn-beijing.volces.com/users/{u2.id}/secret.mp4"

            # 1. Public bucket (default storage_private_bucket=False): authorized URL forwards raw HTTPS!
            s_pub = Settings(
                storage_provider="tos",
                tos_bucket="lumen-media-prod",
                tos_endpoint="tos-cn-beijing.volces.com",
                storage_private_bucket=False,
            )
            monkeypatch.setattr(core_cfg, "get_settings", lambda: s_pub)
            out_pub = await direct_runner._encode_url_for_cloud_provider(
                own_url, db=db, node=n1, storage=store, requester_user_id=u1.id, allow_base64=True
            )
            assert out_pub == own_url

            # Cross-tenant unauthorized URL blocked EVEN when allow_base64=False!
            out_victim = await direct_runner._encode_url_for_cloud_provider(
                victim_url, db=db, node=n1, storage=store, requester_user_id=u1.id, allow_base64=False
            )
            assert out_victim is None

            # 2. Private bucket (storage_private_bucket=True): uses tos:// or presigned GET!
            s_priv = Settings(
                storage_provider="tos",
                tos_bucket="lumen-media-prod",
                tos_endpoint="tos-cn-beijing.volces.com",
                storage_private_bucket=True,
            )
            monkeypatch.setattr(core_cfg, "get_settings", lambda: s_priv)
            out_tos_uri = await direct_runner._encode_url_for_cloud_provider(
                own_url,
                db=db,
                node=n1,
                storage=store,
                requester_user_id=u1.id,
                allow_base64=False,
                allow_tos_uri=True,
            )
            assert out_tos_uri == f"tos://lumen-media-prod/canvas/{c1.id}/clip.mp4"

            out_signed = await direct_runner._encode_url_for_cloud_provider(
                own_url,
                db=db,
                node=n1,
                storage=store,
                requester_user_id=u1.id,
                allow_base64=False,
                allow_tos_uri=False,
            )
            assert out_signed is not None and "X-Tos-Signature=signed" in out_signed
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# P1-R1 + P1-R5 + P1-R7: Windows AAC/OGG/WebM MIME, lease_epoch steer fencing, perception timeout abort
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_p1_r1_r5_r7_mime_allowlist_steer_epoch_and_perception_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from app.agents import perception as perception_mod
    from app.api.v1.assets import _classify_upload_strict
    from app.orchestration import lease as lease_mod

    # P1-R1: Windows .aac, .ogg (application/ogg), and audio/webm accepted
    assert _classify_upload_strict("voice.aac", "audio/vnd.dlna.adts")[0] == "audio"
    assert _classify_upload_strict("track.ogg", "application/ogg")[0] == "audio"
    assert _classify_upload_strict("rec.webm", "audio/webm")[0] == "audio"

    # P1-R5: drain_queued_steers rejects stale lease_epoch and terminal runs
    engine, maker = await _make_db(tmp_path, "p1_r5.db")
    try:
        async with maker() as db:
            u = User(id="u_r5", username="u_r5", nickname="R5", password_hash="x")
            c = Canvas(id="c_r5", user_id=u.id, title="R5")
            t = Thread(id="t_r5", canvas_id=c.id, title="Main")
            r = AgentRun(
                id="r_r5",
                canvas_id=c.id,
                thread_id=t.id,
                status="running",
                goal="g",
                state={
                    "lease_epoch": 2,
                    "queued_steers": [{"id": "st_1", "text": "keep me", "ts": "2026-12-13T00:00:00Z"}],
                },
            )
            db.add_all([u, c, t, r])
            await db.commit()

            # Stale worker with lease_epoch=1 MUST NOT drain Worker 2's steer!
            stale_drained = await lease_mod.drain_queued_steers(db, r.id, is_pg=False, lease_epoch=1)
            assert stale_drained == []

            # Matching worker with lease_epoch=2 drains cleanly!
            live_drained = await lease_mod.drain_queued_steers(db, r.id, is_pg=False, lease_epoch=2)
            assert len(live_drained) == 1 and live_drained[0]["text"] == "keep me"
    finally:
        await engine.dispose()

    # P1-R7: FFmpeg TimeoutExpired aborts immediately after 1 attempt (no 4x retry amplification!)
    attempts = 0

    def _always_timeout(*_a: Any, **_k: Any):
        nonlocal attempts
        attempts += 1
        raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=20)

    monkeypatch.setattr(perception_mod, "_extract_single_png_frame_sync", _always_timeout)
    out = perception_mod._extract_labeled_frame_with_fallback_sync(
        "ffmpeg", tmp_path / "dummy.mp4", "#3 end", 9.5, 10.0, is_end_label=True
    )
    assert out is None
    assert attempts == 1, f"Expected immediate abort after 1 TimeoutExpired, got {attempts} attempts"


# ---------------------------------------------------------------------------
# Round-2 P1-1: _drain_steers_suffix fences stale lease_epoch and terminal runs
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_round2_p1_1_tool_drain_steers_suffix_fences_epoch_and_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agents.tools import common as tool_common

    published: list[CanvasEvent] = []

    async def _rec_pub(_cid: str, ev: CanvasEvent) -> None:
        published.append(ev)

    monkeypatch.setattr(tool_common, "_safe_publish", _rec_pub)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"), storage_public_base_url="http://localhost:8000/static/storage"
        )
    )
    engine, maker = await _make_db(tmp_path, "r2_p1_1.db")
    try:
        async with maker() as db:
            u = User(id="u_ds", username="u_ds", nickname="DS", password_hash="x")
            c = Canvas(id="c_ds", user_id=u.id, title="DS")
            t = Thread(id="t_ds", canvas_id=c.id, title="Main")
            r = AgentRun(
                id="r_ds",
                canvas_id=c.id,
                thread_id=t.id,
                status="running",
                goal="g",
                state={
                    "lease_epoch": 2,
                    "queued_steers": [{"message_id": "m_1", "content": "改为夜景冷色调"}],
                },
            )
            db.add_all([u, c, t, r])
            await db.commit()

            # 1. Stale zombie worker (lease_epoch=1) MUST NOT drain epoch-2 steer or emit consumed SSE
            stale_deps = AgentDeps(
                canvas_id=c.id,
                thread_id=t.id,
                db=db,
                models=get_registry_for_credentials(),
                storage=storage,
                run_id=r.id,
                lease_epoch=1,
            )
            assert await tool_common._drain_steers_suffix(stale_deps) == ""
            assert published == []
            r_check = await db.scalar(
                select(AgentRun).where(AgentRun.id == r.id).execution_options(populate_existing=True)
            )
            assert r_check is not None and len((r_check.state or {}).get("queued_steers") or []) == 1

            # 2. Terminal (cancelled) run MUST NOT drain even with matching lease_epoch
            await db.execute(update(AgentRun).where(AgentRun.id == r.id).values(status="cancelled"))
            await db.commit()
            live_deps = AgentDeps(
                canvas_id=c.id,
                thread_id=t.id,
                db=db,
                models=get_registry_for_credentials(),
                storage=storage,
                run_id=r.id,
                lease_epoch=2,
            )
            assert await tool_common._drain_steers_suffix(live_deps) == ""
            assert published == []

            # 3. Running + matching lease_epoch=2 drains steer cleanly and emits run.steer.consumed
            await db.execute(update(AgentRun).where(AgentRun.id == r.id).values(status="running"))
            await db.commit()
            suffix = await tool_common._drain_steers_suffix(live_deps)
            assert "改为夜景冷色调" in suffix
            assert any(ev.type == "run.steer.consumed" for ev in published)
    finally:
        await engine.dispose()
