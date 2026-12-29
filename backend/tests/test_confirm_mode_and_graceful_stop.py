"""Regression tests for confirm-before-generate default mode & Option-A graceful stop landing."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from arq.worker import Retry
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry
from app.agents.deps import AgentDeps, normalize_generation_mode
from app.agents.tools.generation_tools import generate as generate_tool
from app.api.deps import cancel_agent_run_in_tx
from app.core.config import Settings
from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.base import Base
from app.models.canvas import Canvas, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.models.user import User
from app.orchestration.agent_runner import execute_generation_task
from app.orchestration.approvals import approve_run_pending_generations
from app.providers.base import (
    ImageGenerationRequest,
    MediaGenerationResult,
    VideoGenerationRequest,
)
from app.providers.registry import ModelRegistry
from app.storage.local import LocalStorageProvider


def _make_png_bytes(color: tuple[int, int, int] = (42, 128, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_local_storage(tmp_path: Path) -> LocalStorageProvider:
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    return LocalStorageProvider(
        Settings(
            storage_local_root=str(root),
            storage_public_base_url="http://localhost:8000/static/storage",
        )
    )


def _dummy_ctx(deps: AgentDeps, tc_id: str = "tc_1") -> Any:
    return SimpleNamespace(deps=deps, tool_call_id=tc_id)


@pytest.mark.asyncio
async def test_default_generation_mode_is_confirm_and_single_image_requires_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'confirm_mode.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with maker() as s:
            yield s

    class _FakePool:
        async def enqueue_job(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(job_id="j_confirm")

    async def _get_pool() -> _FakePool:
        return _FakePool()

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _false(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr("app.api.v1.runs.get_arq_pool", _get_pool)
    monkeypatch.setattr("app.api.v1.runs._safe_publish", _noop)
    monkeypatch.setattr("app.api.v1.runs.require_user_credentials_for_generation", lambda *_a, **_k: None)
    monkeypatch.setattr("app.agents.tools.generation_tools.get_arq_pool", _get_pool)
    monkeypatch.setattr("app.agents.tools.generation_tools._safe_publish", _noop)
    monkeypatch.setattr("app.agents.tools.generation_tools.is_nodes_locked_batch", lambda *_a, **_k: _empty_dict())

    async def _empty_dict() -> dict[str, bool]:
        return {}

    async with maker() as db:
        u = User(
            id="usr_cfm_1",
            username="cfm_user",
            nickname="确认测试",
            password_hash=hash_password("Pass1234!"),
            provider_credentials={"deepseek_api_key": "sk-fake", "volcengine_ark_api_key": "ark-fake"},
        )
        cvs = Canvas(id="cvs_cfm_1", user_id=u.id, title="分镜测试画布", settings={})
        nd = CanvasNode(
            id="nod_judge_1",
            canvas_id=cvs.id,
            node_type="image",
            title="法官人物定妆",
            position_x=100.0,
            position_y=100.0,
        )
        thr = Thread(id="thr_cfm_1", canvas_id=cvs.id, role="reception_desk", title="主对话")
        # Even if the previous assistant turn emitted `ask_specs`, confirm mode must STILL confirm paid generation!
        prev_asst = Message(
            id="msg_prev_specs",
            thread_id=thr.id,
            sender_role="assistant",
            content="请选择风格",
            metadata_json={"client_actions": [{"action": "ask_specs", "label": "选风格"}]},
        )
        db.add_all([u, cvs, nd, thr, prev_asst])
        await db.commit()

    token = create_access_token("usr_cfm_1")
    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/canvases/cvs_cfm_1/runs",
                headers={"Authorization": f"Bearer {token}"},
                json={"message": "拆分为分镜工作流并画一张法官图", "thread_id": "thr_cfm_1"},
            )
            assert resp.status_code == 202, resp.text
            run_id = resp.json()["run_id"]

        async with maker() as db:
            run = await db.get(AgentRun, run_id)
            assert run is not None
            assert (run.state or {}).get("run_config", {}).get("generation_mode") == "smart"

            nd = await db.get(CanvasNode, "nod_judge_1")
            assert nd is not None
            aliases = AliasRegistry([nd])
            deps = AgentDeps(
                canvas_id="cvs_cfm_1",
                db=db,
                models=ModelRegistry(Settings(volcengine_ark_api_key="ark-fake")),
                storage=_make_local_storage(tmp_path),
                run_id=run_id,
                thread_id="thr_cfm_1",
                requester_user_id="usr_cfm_1",
                generation_mode="smart",
                allow_sandbox=True,
                aliases=aliases,
            )
            out_txt = await generate_tool(
                _dummy_ctx(deps, "tc_judge"),
                items=[{"target": aliases.alias_of(nd.id), "prompt": "肃穆审判庭法官肖像"}],
            )
            assert "生成前确认" in out_txt
            assert deps.suspend_reason == "waiting_approval"
            assert len(deps.waiting_approval_task_ids) == 1

            t_row = await db.get(TaskItem, deps.waiting_approval_task_ids[0])
            assert t_row is not None
            assert t_row.status == "pending"
            assert (t_row.result_payload or {}).get("awaiting_approval") is True
            await db.refresh(nd)
            assert nd.status == "needs_review"
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_manual_stop_gracefully_lands_in_flight_vendor_image_without_running_downstream(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option A: clicking Stop cancels pending/ready & downstream tasks, while letting an already-dispatched
    vendor call finish and land its paid image on the canvas node without waking Agent or running dependents."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'graceful_stop.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    storage = _make_local_storage(tmp_path)
    cancelled_runs: set[str] = set()
    cancelled_tasks: set[str] = set()
    published: list[Any] = []
    enqueued_jobs: list[tuple[Any, ...]] = []
    woke_runs: list[str] = []

    async def _set_run_cancelled(rid: str, **_k: Any) -> None:
        cancelled_runs.add(rid)

    async def _is_run_cancelled(rid: str, **_k: Any) -> bool:
        return rid in cancelled_runs

    async def _set_task_cancelled(tid: str, **_k: Any) -> None:
        cancelled_tasks.add(tid)

    async def _is_task_cancelled(tid: str, **_k: Any) -> bool:
        return tid in cancelled_tasks

    async def _pub(cid: str, ev: Any) -> None:
        published.append(ev)

    class _FakePool:
        async def enqueue_job(self, *args: Any, **kwargs: Any) -> Any:
            enqueued_jobs.append(args)
            return SimpleNamespace(job_id="j_down")

    async def _get_pool() -> _FakePool:
        return _FakePool()

    async def _acquire_lock(*_a: Any, **_k: Any) -> str:
        return "lock_tok_1"

    async def _release_lock(*_a: Any, **_k: Any) -> bool:
        return True

    async def _renew_lock(*_a: Any, **_k: Any) -> bool:
        return True

    async def _fake_wake(rid: str) -> bool:
        woke_runs.append(rid)
        return True

    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", _is_run_cancelled)
    monkeypatch.setattr("app.core.redis.set_run_cancelled", _set_run_cancelled)
    monkeypatch.setattr("app.core.redis.is_run_cancelled", _is_run_cancelled)
    monkeypatch.setattr("app.core.redis.set_task_cancelled", _set_task_cancelled)
    monkeypatch.setattr("app.core.redis.is_task_cancelled", _is_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor.is_task_cancelled", _is_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor._safe_set_task_cancelled", _set_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor._safe_publish", _pub)
    monkeypatch.setattr("app.orchestration.task_executor.get_arq_pool", _get_pool)
    monkeypatch.setattr("app.orchestration.task_executor._try_wake_run_if_ready", _fake_wake)
    monkeypatch.setattr(
        "app.orchestration.task_executor._acquire_concurrency_claim_lock", lambda *_a, **_k: _none_async()
    )
    monkeypatch.setattr(
        "app.orchestration.task_executor._release_concurrency_claim_lock", lambda *_a, **_k: _none_async()
    )
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _acquire_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _release_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.renew_node_lock", _renew_lock)
    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _pub)

    async def _none_async() -> None:
        return None

    vendor_started = asyncio.Event()
    allow_vendor_finish = asyncio.Event()
    png_bytes = _make_png_bytes((200, 120, 60))

    class _FakeImageProvider:
        provider_name = "volcengine"

        async def generate_image(self, req: ImageGenerationRequest, **_k: Any) -> MediaGenerationResult:
            vendor_started.set()
            await allow_vendor_finish.wait()
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=png_bytes,
                mime_type="image/png",
                vendor_task_id="vt_judge_1",
                metadata={"usage": {"generated_images": 1}},
            )

    fake_models = ModelRegistry(Settings(volcengine_ark_api_key="ark-fake"))
    monkeypatch.setattr(
        fake_models,
        "resolve_image",
        lambda *_a, **_k: (_FakeImageProvider(), "doubao-seedream-5-0-flash"),
    )

    async with maker() as db:
        u = User(
            id="usr_gl_1",
            username="gl_user",
            nickname="落盘测试",
            password_hash=hash_password("Pass1234!"),
        )
        cvs = Canvas(id="cvs_gl_1", user_id=u.id, title="法官画布", settings={})
        nd_judge = CanvasNode(
            id="nod_gl_judge",
            canvas_id=cvs.id,
            node_type="image",
            title="法官正面像",
            status="queued",
            config={"prompt": "法官正面肖像"},
        )
        nd_video = CanvasNode(
            id="nod_gl_video",
            canvas_id=cvs.id,
            node_type="video",
            title="法官动态视频",
            status="queued",
            config={"prompt": "法官敲法槌"},
        )
        nd_queued = CanvasNode(
            id="nod_gl_bg",
            canvas_id=cvs.id,
            node_type="image",
            title="庭审全景图",
            status="queued",
            config={"prompt": "法庭全景"},
        )
        thr = Thread(id="thr_gl_1", canvas_id=cvs.id, role="reception_desk", title="主对话")
        run = AgentRun(
            id="run_gl_1",
            canvas_id=cvs.id,
            thread_id=thr.id,
            goal="生成分镜",
            status="waiting_generation",
            state={"run_config": {"requester_user_id": u.id}},
        )
        t_judge = TaskItem(
            id="tsk_gl_judge",
            run_id=run.id,
            canvas_id=cvs.id,
            target_node_id=nd_judge.id,
            title="法官正面像",
            instruction="法官正面肖像",
            assigned_agent="image_gen",
            status="ready",
            result_payload={"requester_user_id": u.id, "estimated_cny": 0.12},
        )
        t_video = TaskItem(
            id="tsk_gl_video",
            run_id=run.id,
            canvas_id=cvs.id,
            target_node_id=nd_video.id,
            title="法官动态视频",
            instruction="法官敲法槌",
            assigned_agent="video_gen",
            status="pending",
            depends_on=[t_judge.id],
            result_payload={"requester_user_id": u.id, "estimated_cny": 1.2},
        )
        t_bg = TaskItem(
            id="tsk_gl_bg",
            run_id=run.id,
            canvas_id=cvs.id,
            target_node_id=nd_queued.id,
            title="庭审全景图",
            instruction="法庭全景",
            assigned_agent="image_gen",
            status="ready",
            result_payload={"requester_user_id": u.id, "estimated_cny": 0.12},
        )
        db.add_all([u, cvs, nd_judge, nd_video, nd_queued, thr, run, t_judge, t_video, t_bg])
        await db.commit()

    # 1. Start executing `t_judge` — pauses right inside the in-flight vendor call
    worker_task = asyncio.create_task(
        execute_generation_task(task_id="tsk_gl_judge", models=fake_models, storage=storage)
    )
    await asyncio.wait_for(vendor_started.wait(), timeout=5.0)

    # 2. User clicks Stop (`manual_stop`, graceful_land_running=True) while vendor call is in-flight!
    async with maker() as db_stop:
        run_row = await db_stop.get(AgentRun, "run_gl_1")
        assert run_row is not None
        stop_events = await cancel_agent_run_in_tx(
            db_stop,
            run_row,
            reason="manual_stop",
            actor_user_id="usr_gl_1",
            task_error_message="任务已手动停止",
            graceful_land_running=True,
        )
        await db_stop.commit()

    # Verify Option-A stop events & DB states:
    stopped_ev = next((e for e in stop_events if e.type == "run.stopped"), None)
    assert stopped_ev is not None
    assert stopped_ev.data.get("landing_count") == 1
    assert stopped_ev.data.get("landing_titles") == ["法官正面像"]
    assert "1 项正在提交或等待响应，可能计费" in stopped_ev.data["stop_content"]
    assert "已获供应商受理" not in stopped_ev.data["stop_content"]
    assert "取消 2 项后续任务" in stopped_ev.data["stop_content"]
    landing_node_ev = next(
        (e for e in stop_events if e.type == "node.status" and e.node_id == "nod_gl_judge"),
        None,
    )
    assert landing_node_ev is not None
    assert landing_node_ev.data.get("status") == "generating"
    assert landing_node_ev.data.get("graceful_landing") is True

    async with maker() as db_mid:
        t_j_mid = await db_mid.get(TaskItem, "tsk_gl_judge")
        t_v_mid = await db_mid.get(TaskItem, "tsk_gl_video")
        t_b_mid = await db_mid.get(TaskItem, "tsk_gl_bg")
        assert t_j_mid is not None and t_j_mid.status == "running"
        assert (t_j_mid.result_payload or {}).get("stop_after_land") is True
        assert t_v_mid is not None and t_v_mid.status == "cancelled"
        assert t_b_mid is not None and t_b_mid.status == "cancelled"
        nd_bg_mid = await db_mid.get(CanvasNode, "nod_gl_bg")
        assert nd_bg_mid is not None and nd_bg_mid.status == "idle"

    # 3. Vendor call finishes and returns the paid judge image -> MUST land on canvas node!
    allow_vendor_finish.set()
    exec_res = await asyncio.wait_for(worker_task, timeout=10.0)
    assert exec_res["status"] == "completed"
    assert exec_res.get("graceful_landed") is True

    async with maker() as db_after:
        nd_j_after = await db_after.get(CanvasNode, "nod_gl_judge")
        t_j_after = await db_after.get(TaskItem, "tsk_gl_judge")
        t_v_after = await db_after.get(TaskItem, "tsk_gl_video")
        run_after = await db_after.get(AgentRun, "run_gl_1")
        assert nd_j_after is not None
        assert nd_j_after.status == "done"
        assert bool((nd_j_after.output or {}).get("url")), "Paid judge image MUST be rendered on canvas!"
        assert t_j_after is not None and t_j_after.status == "completed"
        assert (t_j_after.result_payload or {}).get("graceful_landed") is True
        # Downstream video stays cancelled, never enqueued, and Run stays cancelled (never woken!)
        assert t_v_after is not None and t_v_after.status == "cancelled"
        assert run_after is not None and run_after.status == "cancelled"
        assert enqueued_jobs == []
        assert woke_runs == []

    # Verify `node.output` SSE carried `graceful_landed=True` for frontend Toast
    node_out_ev = next(
        (e for e in published if e.type == "node.output" and e.node_id == "nod_gl_judge"),
        None,
    )
    assert node_out_ev is not None
    assert node_out_ev.data.get("graceful_landed") is True

    await engine.dispose()


@pytest.mark.asyncio
async def test_manual_stop_before_vendor_call_aborts_with_zero_spend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the user clicks Stop while a task is already `running` in DB (holding lock / preparing inputs)
    but BEFORE the vendor HTTP call leaves, `_abort_if_stopped_before_vendor_call()` aborts cleanly
    with 0 vendor calls and resets the node back to `idle`."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'stop_before_vendor.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    storage = _make_local_storage(tmp_path)
    cancelled_runs: set[str] = set()
    cancelled_tasks: set[str] = set()
    published: list[Any] = []
    vendor_calls = 0
    audit_calls = 0

    async def _counting_begin_audit(*_a: Any, **_k: Any) -> Any:
        nonlocal audit_calls
        audit_calls += 1
        raise AssertionError("begin_audit MUST NOT be called when stopped before vendor dispatch!")

    async def _set_run_cancelled(rid: str, **_k: Any) -> None:
        cancelled_runs.add(rid)

    async def _is_run_cancelled(rid: str, **_k: Any) -> bool:
        return rid in cancelled_runs

    async def _set_task_cancelled(tid: str, **_k: Any) -> None:
        cancelled_tasks.add(tid)

    async def _is_task_cancelled(tid: str, **_k: Any) -> bool:
        return tid in cancelled_tasks

    async def _pub(cid: str, ev: Any) -> None:
        published.append(ev)

    async def _none_async() -> None:
        return None

    async def _release_lock(*_a: Any, **_k: Any) -> bool:
        return True

    async def _renew_lock(*_a: Any, **_k: Any) -> bool:
        return True

    # Simulate user clicking Stop right after the worker claimed `running` and entered `acquire_node_lock`,
    # strictly BEFORE `generate_image()` is invoked.
    async def _acquire_lock_and_stop(*_a: Any, **_k: Any) -> str:
        async with maker() as db_stop:
            run_row = await db_stop.get(AgentRun, "run_pre_1")
            assert run_row is not None
            await cancel_agent_run_in_tx(
                db_stop,
                run_row,
                reason="manual_stop",
                actor_user_id="usr_pre_1",
                task_error_message="任务已手动停止",
                graceful_land_running=True,
            )
            await db_stop.commit()
        return "lock_tok_pre"

    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", _is_run_cancelled)
    monkeypatch.setattr("app.core.redis.set_run_cancelled", _set_run_cancelled)
    monkeypatch.setattr("app.core.redis.is_run_cancelled", _is_run_cancelled)
    monkeypatch.setattr("app.core.redis.set_task_cancelled", _set_task_cancelled)
    monkeypatch.setattr("app.core.redis.is_task_cancelled", _is_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor.is_task_cancelled", _is_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor._safe_set_task_cancelled", _set_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor._safe_publish", _pub)
    monkeypatch.setattr(
        "app.orchestration.task_executor._acquire_concurrency_claim_lock", lambda *_a, **_k: _none_async()
    )
    monkeypatch.setattr(
        "app.orchestration.task_executor._release_concurrency_claim_lock", lambda *_a, **_k: _none_async()
    )
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _acquire_lock_and_stop)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _release_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.renew_node_lock", _renew_lock)
    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _pub)
    monkeypatch.setattr("app.orchestration.direct_runner.begin_audit", _counting_begin_audit)

    class _CountingImageProvider:
        provider_name = "volcengine"

        async def generate_image(self, req: ImageGenerationRequest, **_k: Any) -> MediaGenerationResult:
            nonlocal vendor_calls
            vendor_calls += 1
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=_make_png_bytes(),
                mime_type="image/png",
            )

    fake_models = ModelRegistry(Settings(volcengine_ark_api_key="ark-fake"))
    monkeypatch.setattr(
        fake_models,
        "resolve_image",
        lambda *_a, **_k: (_CountingImageProvider(), "doubao-seedream-5-0-flash"),
    )

    async with maker() as db:
        u = User(
            id="usr_pre_1",
            username="pre_user",
            nickname="前置拦截",
            password_hash=hash_password("Pass1234!"),
        )
        cvs = Canvas(id="cvs_pre_1", user_id=u.id, title="前置拦截画布", settings={})
        nd = CanvasNode(
            id="nod_pre_1",
            canvas_id=cvs.id,
            node_type="image",
            title="未发出的图片",
            status="queued",
            config={"prompt": "法庭全景"},
        )
        thr = Thread(id="thr_pre_1", canvas_id=cvs.id, role="reception_desk", title="主对话")
        run = AgentRun(
            id="run_pre_1",
            canvas_id=cvs.id,
            thread_id=thr.id,
            goal="测试",
            status="waiting_generation",
            state={"run_config": {"requester_user_id": u.id}},
        )
        t_item = TaskItem(
            id="tsk_pre_1",
            run_id=run.id,
            canvas_id=cvs.id,
            target_node_id=nd.id,
            title="未发出的图片",
            instruction="法庭全景",
            assigned_agent="image_gen",
            status="ready",
            result_payload={"requester_user_id": u.id, "estimated_cny": 0.12},
        )
        db.add_all([u, cvs, nd, thr, run, t_item])
        await db.commit()

    exec_res = await execute_generation_task(task_id="tsk_pre_1", models=fake_models, storage=storage)
    assert exec_res["status"] == "cancelled"
    assert vendor_calls == 0, "Vendor API MUST NOT be called when stopped before dispatch!"
    assert audit_calls == 0, "Pre-dispatch abort MUST NOT create phantom UsageAuditLog rows!"

    async with maker() as db_after:
        nd_after = await db_after.get(CanvasNode, "nod_pre_1")
        t_after = await db_after.get(TaskItem, "tsk_pre_1")
        assert nd_after is not None and nd_after.status == "idle"
        assert not (nd_after.output or {}).get("url")
        assert t_after is not None and t_after.status == "cancelled"

    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [False, True])
async def test_hard_cancel_discards_in_flight_vendor_result(
    replacement: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-manual hard cancel (`graceful_land_running=False`, e.g. access_revoked / revert)
    MUST NOT land in-flight media onto the canvas node."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'hard_cancel.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    storage = _make_local_storage(tmp_path)
    cancelled_runs: set[str] = set()
    cancelled_tasks: set[str] = set()
    published: list[Any] = []

    async def _set_run_cancelled(rid: str, **_k: Any) -> None:
        cancelled_runs.add(rid)

    async def _is_run_cancelled(rid: str, **_k: Any) -> bool:
        return rid in cancelled_runs

    async def _set_task_cancelled(tid: str, **_k: Any) -> None:
        cancelled_tasks.add(tid)

    async def _is_task_cancelled(tid: str, **_k: Any) -> bool:
        return tid in cancelled_tasks

    async def _pub(cid: str, ev: Any) -> None:
        published.append(ev)

    async def _none_async() -> None:
        return None

    async def _acquire_lock(*_a: Any, **_k: Any) -> str:
        return "lock_tok_hc"

    async def _release_lock(*_a: Any, **_k: Any) -> bool:
        return True

    async def _renew_lock(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", _is_run_cancelled)
    monkeypatch.setattr("app.core.redis.set_run_cancelled", _set_run_cancelled)
    monkeypatch.setattr("app.core.redis.is_run_cancelled", _is_run_cancelled)
    monkeypatch.setattr("app.core.redis.set_task_cancelled", _set_task_cancelled)
    monkeypatch.setattr("app.core.redis.is_task_cancelled", _is_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor.is_task_cancelled", _is_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor._safe_set_task_cancelled", _set_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor._safe_publish", _pub)
    monkeypatch.setattr(
        "app.orchestration.task_executor._acquire_concurrency_claim_lock", lambda *_a, **_k: _none_async()
    )
    monkeypatch.setattr(
        "app.orchestration.task_executor._release_concurrency_claim_lock", lambda *_a, **_k: _none_async()
    )
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _acquire_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _release_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.renew_node_lock", _renew_lock)
    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _pub)

    vendor_started = asyncio.Event()
    allow_vendor_finish = asyncio.Event()

    class _FakeImageProvider:
        provider_name = "volcengine"

        async def generate_image(self, req: ImageGenerationRequest, **_k: Any) -> MediaGenerationResult:
            vendor_started.set()
            await allow_vendor_finish.wait()
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=_make_png_bytes((10, 200, 120)),
                mime_type="image/png",
            )

    fake_models = ModelRegistry(Settings(volcengine_ark_api_key="ark-fake"))
    monkeypatch.setattr(
        fake_models,
        "resolve_image",
        lambda *_a, **_k: (_FakeImageProvider(), "doubao-seedream-5-0-flash"),
    )

    async with maker() as db:
        u = User(
            id="usr_hc_1",
            username="hc_user",
            nickname="硬取消测试",
            password_hash=hash_password("Pass1234!"),
        )
        cvs = Canvas(id="cvs_hc_1", user_id=u.id, title="硬取消画布", settings={})
        nd = CanvasNode(
            id="nod_hc_1",
            canvas_id=cvs.id,
            node_type="image",
            title="被撤销权限的图片",
            status="queued",
            config={"prompt": "法庭"},
        )
        thr = Thread(id="thr_hc_1", canvas_id=cvs.id, role="reception_desk", title="主对话")
        run = AgentRun(
            id="run_hc_1",
            canvas_id=cvs.id,
            thread_id=thr.id,
            goal="测试",
            status="waiting_generation",
            state={"run_config": {"requester_user_id": u.id}},
        )
        t_item = TaskItem(
            id="tsk_hc_1",
            run_id=run.id,
            canvas_id=cvs.id,
            target_node_id=nd.id,
            title="被撤销权限的图片",
            instruction="法庭",
            assigned_agent="image_gen",
            status="ready",
            result_payload={"requester_user_id": u.id, "estimated_cny": 0.12},
        )
        db.add_all([u, cvs, nd, thr, run, t_item])
        await db.commit()

    worker_task = asyncio.create_task(execute_generation_task(task_id="tsk_hc_1", models=fake_models, storage=storage))
    await asyncio.wait_for(vendor_started.wait(), timeout=5.0)

    async with maker() as db_cancel:
        run_row = await db_cancel.get(AgentRun, "run_hc_1")
        assert run_row is not None
        await cancel_agent_run_in_tx(
            db_cancel,
            run_row,
            reason="access_revoked",
            actor_user_id="usr_hc_1",
            task_error_message="画布访问权限已移除",
            graceful_land_running=False,
        )
        await db_cancel.commit()

    if replacement:
        from app.services import direct_jobs

        async with maker() as new_db:
            target = await new_db.get(CanvasNode, "nod_hc_1")
            await direct_jobs.reserve(
                new_db,
                target.id,
                "usr_hc_1",
                "replacement",
                "payload",
                {},
                validated_target=direct_jobs.target_key(target),
                busy=False,
            )

    allow_vendor_finish.set()
    exec_res = await asyncio.wait_for(worker_task, timeout=10.0)
    assert exec_res["status"] == "cancelled"

    async with maker() as db_after:
        nd_after = await db_after.get(CanvasNode, "nod_hc_1")
        t_after = await db_after.get(TaskItem, "tsk_hc_1")
        assert nd_after is not None and nd_after.status == ("queued" if replacement else "idle")
        assert not (nd_after.output or {}).get("url"), "Hard cancel MUST discard in-flight media!"
        assert t_after is not None and t_after.status == "cancelled"

    await engine.dispose()


@pytest.mark.asyncio
async def test_generation_mode_validation_fail_closed_and_skipped_task_model_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-3 + P1-10 + P1-12:
    1) Invalid generation_mode is rejected by PATCH /auth/preferences (422) & PATCH /canvases/{id} (400).
    2) Dirty/legacy DB values fail closed to 'smart' (waiting_approval), NEVER 'auto'.
    3) Modality-level key check: image with 0 keys fails fast w/ open_settings; video w/ DashScope key
       still enters waiting_approval so user can switch Seedance -> HappyWan.
    4) Reroll quota on done nodes is NOT burned until approved; task_models override does NOT touch skipped nodes.
    """
    assert normalize_generation_mode("confirm") == "smart"
    assert normalize_generation_mode("SMART ") == "smart"
    assert normalize_generation_mode("auto") == "auto"
    assert normalize_generation_mode("manual") == "manual"
    assert normalize_generation_mode(True) == "smart"

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'gen_mode_hardening.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with maker() as s:
            yield s

    class _FakePool:
        async def enqueue_job(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(job_id="j_h")

    async def _get_pool() -> _FakePool:
        return _FakePool()

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _empty_dict() -> dict[str, bool]:
        return {}

    monkeypatch.setattr("app.api.v1.runs.get_arq_pool", _get_pool)
    monkeypatch.setattr("app.api.v1.runs._safe_publish", _noop)
    monkeypatch.setattr("app.api.v1.runs.require_user_credentials_for_generation", lambda *_a, **_k: None)
    monkeypatch.setattr("app.agents.tools.generation_tools.get_arq_pool", _get_pool)
    monkeypatch.setattr("app.agents.tools.generation_tools._safe_publish", _noop)
    monkeypatch.setattr(
        "app.agents.tools.generation_tools.is_nodes_locked_batch",
        lambda *_a, **_k: _empty_dict(),
    )
    monkeypatch.setattr("app.orchestration.approvals._safe_publish", _noop)
    monkeypatch.setattr("app.orchestration.approvals.get_arq_pool", _get_pool)

    async with maker() as db:
        u = User(
            id="usr_h_1",
            username="hard_user",
            nickname="加固测试",
            password_hash=hash_password("Pass1234!"),
            provider_credentials={"deepseek_api_key": "sk-ds"},
        )
        # Seed dirty legacy canvas.settings["generation_mode"] = "confirm"
        cvs = Canvas(
            id="cvs_h_1",
            user_id=u.id,
            title="加固画布",
            settings={"generation_mode": "confirm"},
        )
        nd_img_done = CanvasNode(
            id="nod_h_img",
            canvas_id=cvs.id,
            node_type="image",
            title="已完成主图",
            status="done",
            output={"url": "http://localhost:8000/static/storage/a.png"},
            config={"model": "volcengine:doubao-seedream-5-0-flash"},
        )
        nd_vid = CanvasNode(
            id="nod_h_vid",
            canvas_id=cvs.id,
            node_type="video",
            title="视频节点",
            status="idle",
            config={"model": "volcengine:doubao-seedance-2-5-flash"},
        )
        thr = Thread(id="thr_h_1", canvas_id=cvs.id, role="reception_desk", title="主对话")
        db.add_all([u, cvs, nd_img_done, nd_vid, thr])
        await db.commit()

    token = create_access_token("usr_h_1")
    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_pref_bad = await client.patch(
                "/api/v1/auth/preferences",
                headers={"Authorization": f"Bearer {token}"},
                json={"generation_mode": "confirm"},
            )
            assert r_pref_bad.status_code == 422

            r_cvs_bad = await client.patch(
                "/api/v1/canvases/cvs_h_1",
                headers={"Authorization": f"Bearer {token}"},
                json={"settings": {"generation_mode": "confirm"}},
            )
            assert r_cvs_bad.status_code == 400

            # Dirty DB value "confirm" must fail closed to "smart" on POST /runs
            r_run = await client.post(
                "/api/v1/canvases/cvs_h_1/runs",
                headers={"Authorization": f"Bearer {token}"},
                json={"message": "测试", "thread_id": "thr_h_1"},
            )
            assert r_run.status_code == 202, r_run.text
            run_id = r_run.json()["run_id"]

        async with maker() as db:
            run = await db.get(AgentRun, run_id)
            assert run is not None
            assert (run.state or {}).get("run_config", {}).get("generation_mode") == "smart"

            nd_img_done = await db.get(CanvasNode, "nod_h_img")
            nd_vid = await db.get(CanvasNode, "nod_h_vid")
            assert nd_img_done is not None and nd_vid is not None
            aliases = AliasRegistry([nd_img_done, nd_vid])

            # Case A: Image batch with ZERO Ark key (non-sandbox) fails fast with open_settings
            deps_no_img_key = AgentDeps(
                canvas_id="cvs_h_1",
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds", volcengine_ark_api_key="")),
                storage=_make_local_storage(tmp_path),
                run_id=run_id,
                thread_id="thr_h_1",
                requester_user_id="usr_h_1",
                generation_mode="confirm",  # dirty -> fail closed to smart!
                allow_sandbox=False,
                aliases=aliases,
            )
            no_key_out = await generate_tool(
                _dummy_ctx(deps_no_img_key, "tc_nk"),
                items=[{"target": aliases.alias_of(nd_img_done.id), "prompt": "重绘主图"}],
            )
            assert "缺少密钥" in no_key_out
            assert any(a.get("action") == "open_settings" for a in deps_no_img_key.client_actions)

            # Case B: Video batch with DashScope key (no Ark key) STILL enters waiting_approval!
            deps_ds_vid = AgentDeps(
                canvas_id="cvs_h_1",
                db=db,
                models=ModelRegistry(
                    Settings(
                        deepseek_api_key="sk-ds",
                        volcengine_ark_api_key="",
                        dashscope_api_key="sk-dash",
                        dashscope_base_url="https://dashscope.aliyuncs.com/api/v1",
                    )
                ),
                storage=_make_local_storage(tmp_path),
                run_id=run_id,
                thread_id="thr_h_1",
                requester_user_id="usr_h_1",
                generation_mode="smart",
                allow_sandbox=False,
                aliases=aliases,
            )
            vid_out = await generate_tool(
                _dummy_ctx(deps_ds_vid, "tc_dsv"),
                items=[{"target": aliases.alias_of(nd_vid.id), "prompt": "镜头推进"}],
            )
            assert "生成前确认" in vid_out
            assert deps_ds_vid.suspend_reason == "waiting_approval"

            # Clean up Case B pending task and test Case C: reroll deferral + skipped model safety
            for tid in deps_ds_vid.waiting_approval_task_ids:
                t_old = await db.get(TaskItem, tid)
                if t_old is not None:
                    t_old.status = "cancelled"
            nd_vid.status = "idle"
            await db.commit()

            deps_ark = AgentDeps(
                canvas_id="cvs_h_1",
                db=db,
                models=ModelRegistry(Settings(volcengine_ark_api_key="ark-ok")),
                storage=_make_local_storage(tmp_path),
                run_id=run_id,
                thread_id="thr_h_1",
                requester_user_id="usr_h_1",
                generation_mode="smart",
                allow_sandbox=True,
                aliases=aliases,
            )
            both_out = await generate_tool(
                _dummy_ctx(deps_ark, "tc_both"),
                items=[
                    {"target": aliases.alias_of(nd_img_done.id), "prompt": "重绘成油画"},
                    {"target": aliases.alias_of(nd_vid.id), "prompt": "生成视频"},
                ],
            )
            assert "生成前确认" in both_out
            # Reroll count MUST NOT be incremented before user approves!
            assert deps_ark.node_aesthetic_reroll_counts.get(nd_img_done.id, 0) == 0
            assert len(deps_ark.waiting_approval_task_ids) == 2

            run.status = "waiting_approval"
            st = dict(run.state or {})
            st["waiting_approval_task_ids"] = list(deps_ark.waiting_approval_task_ids)
            run.state = st
            await db.commit()

            t_img_id, t_vid_id = deps_ark.waiting_approval_task_ids
            # Approve ONLY video; SKIP image while passing a task_models override for the skipped image!
            await approve_run_pending_generations(
                db=db,
                run=run,
                approved_task_ids=[t_vid_id],
                skipped_task_ids=[t_img_id],
                task_models={t_img_id: "volcengine:doubao-seedream-5-5"},
            )
            await db.refresh(nd_img_done)
            await db.refresh(run)
            # Skipped image node model MUST remain untouched!
            assert (nd_img_done.config or {}).get("model") == "volcengine:doubao-seedream-5-0-flash"
            # Skipped reroll MUST NOT increment reroll count!
            assert ((run.state or {}).get("node_aesthetic_reroll_counts") or {}).get(nd_img_done.id, 0) == 0
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_supported", [True, False])
async def test_graceful_stop_video_poll_transient_retry_terminal_no_rebill_and_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resume_supported: bool,
) -> None:
    """P0-1 + P0-2 + P1-1 + P1-2 + P1-6 + P1-7:
    1) After manual_stop on an in-flight video with provider_task_id, a transient poll error raises Retry
       (preserving stop_after_land & provider_task_id), and resuming lands the paid video without re-billing.
    2) Double-stop returns accurate landing_count & runtime_snapshot still surfaces graceful_landing=True
       even after a new Run #2 starts on the canvas.
    3) A terminal vendor error during graceful landing does NOT retry/re-bill, marks TaskItem='failed'
       (NOT 'cancelled'), and does NOT emit graceful_landed=True.
    """
    from app.services import usage_audit

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'vid_graceful.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(usage_audit, "_get_session_factory", lambda: maker)

    storage = _make_local_storage(tmp_path)
    cancelled_runs: set[str] = set()
    cancelled_tasks: set[str] = set()
    published: list[Any] = []

    async def _set_run_cancelled(rid: str, **_k: Any) -> None:
        cancelled_runs.add(rid)

    async def _is_run_cancelled(rid: str, **_k: Any) -> bool:
        return rid in cancelled_runs

    async def _set_task_cancelled(tid: str, **_k: Any) -> None:
        cancelled_tasks.add(tid)

    async def _is_task_cancelled(tid: str, **_k: Any) -> bool:
        return tid in cancelled_tasks

    async def _pub(cid: str, ev: Any) -> None:
        published.append(ev)

    async def _none_async() -> None:
        return None

    async def _acquire_lock(*_a: Any, **_k: Any) -> str:
        return "lock_tok_v"

    async def _release_lock(*_a: Any, **_k: Any) -> bool:
        return True

    async def _renew_lock(*_a: Any, **_k: Any) -> bool:
        return True

    async def _override_db():
        async with maker() as s:
            yield s

    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", _is_run_cancelled)
    monkeypatch.setattr("app.core.redis.set_run_cancelled", _set_run_cancelled)
    monkeypatch.setattr("app.core.redis.is_run_cancelled", _is_run_cancelled)
    monkeypatch.setattr("app.core.redis.set_task_cancelled", _set_task_cancelled)
    monkeypatch.setattr("app.core.redis.is_task_cancelled", _is_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor.is_task_cancelled", _is_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor._safe_set_task_cancelled", _set_task_cancelled)
    monkeypatch.setattr("app.orchestration.task_executor._safe_publish", _pub)
    monkeypatch.setattr(
        "app.orchestration.task_executor._acquire_concurrency_claim_lock",
        lambda *_a, **_k: _none_async(),
    )
    monkeypatch.setattr(
        "app.orchestration.task_executor._release_concurrency_claim_lock",
        lambda *_a, **_k: _none_async(),
    )
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _acquire_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _release_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.renew_node_lock", _renew_lock)
    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _pub)
    monkeypatch.setattr("app.api.v1.runs._safe_publish", _pub)

    poll_started = asyncio.Event()
    allow_poll_proceed = asyncio.Event()
    create_calls = 0
    resume_calls = 0

    class _ResumableVideoProvider:
        provider_name = "volcengine"

        async def generate_video(
            self,
            req: VideoGenerationRequest,
            *,
            on_progress: Any = None,
            cancel_check: Any = None,
            on_task_created: Any = None,
            resume_task_id: str | None = None,
        ) -> MediaGenerationResult:
            nonlocal create_calls, resume_calls
            if resume_task_id:
                resume_calls += 1
                if cancel_check is not None:
                    assert await cancel_check() is False, "Graceful landing resume must not cancel"
                return MediaGenerationResult(
                    provider="volcengine",
                    model_id=req.model_id,
                    media_bytes=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
                    mime_type="video/mp4",
                    vendor_task_id=resume_task_id,
                )
            create_calls += 1
            if on_task_created is not None:
                await on_task_created("vt_vid_paid_1")
            poll_started.set()
            await allow_poll_proceed.wait()
            if cancel_check is not None:
                assert await cancel_check() is False, "Graceful landing poll must continue"
            raise TimeoutError("transient poll timeout")

    fake_models = ModelRegistry(Settings(volcengine_ark_api_key="ark-fake"))
    monkeypatch.setattr(
        fake_models,
        "resolve_video",
        lambda *_a, **_k: (_ResumableVideoProvider(), "doubao-seedance-2-5-flash"),
    )

    async with maker() as db:
        u = User(
            id="usr_vg_1",
            username="vg_user",
            nickname="视频收尾",
            password_hash=hash_password("Pass1234!"),
        )
        cvs = Canvas(id="cvs_vg_1", user_id=u.id, title="视频画布", settings={})
        nd_v1 = CanvasNode(
            id="nod_vg_1",
            canvas_id=cvs.id,
            node_type="video",
            title="续查视频",
            status="queued",
            config={"prompt": "镜头推进"},
        )
        nd_v2 = CanvasNode(
            id="nod_vg_2",
            canvas_id=cvs.id,
            node_type="video",
            title="终态失败视频",
            status="queued",
            config={"prompt": "高能转场"},
        )
        thr = Thread(id="thr_vg_1", canvas_id=cvs.id, role="reception_desk", title="主对话")
        run1 = AgentRun(
            id="run_vg_1",
            canvas_id=cvs.id,
            thread_id=thr.id,
            goal="生成视频",
            status="waiting_generation",
            state={"run_config": {"requester_user_id": u.id}},
        )
        t_v1 = TaskItem(
            id="tsk_vg_1",
            run_id=run1.id,
            canvas_id=cvs.id,
            target_node_id=nd_v1.id,
            title="续查视频",
            instruction="镜头推进",
            assigned_agent="video_gen",
            status="ready",
            result_payload={"requester_user_id": u.id, "estimated_cny": 1.0},
        )
        db.add_all([u, cvs, nd_v1, nd_v2, thr, run1, t_v1])
        await db.commit()

    worker1 = asyncio.create_task(execute_generation_task(task_id="tsk_vg_1", models=fake_models, storage=storage))
    await asyncio.wait_for(poll_started.wait(), timeout=5.0)

    token = create_access_token("usr_vg_1")
    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_stop1 = await client.post(
                "/api/v1/canvases/cvs_vg_1/runs/run_vg_1/stop",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_stop1.status_code == 200
            assert r_stop1.json()["landing_count"] == 1
            # P1-6: Double-stop MUST still report accurate landing_count=1!
            r_stop2 = await client.post(
                "/api/v1/canvases/cvs_vg_1/runs/run_vg_1/stop",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_stop2.status_code == 200
            assert r_stop2.json()["landing_count"] == 1
            assert r_stop2.json()["landing_titles"] == ["续查视频"]

        # P1-2: Start a brand-new Run #2 while tsk_vg_1 is still landing -> runtime-snapshot MUST keep it!
        async with maker() as db_snap:
            run2 = AgentRun(
                id="run_vg_2",
                canvas_id="cvs_vg_1",
                thread_id="thr_vg_1",
                goal="新任务",
                status="planning",
                state={"run_config": {"requester_user_id": "usr_vg_1"}},
            )
            db_snap.add(run2)
            await db_snap.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_snap = await client.get(
                "/api/v1/canvases/cvs_vg_1/runtime-snapshot",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_snap.status_code == 200, r_snap.text
            snap = r_snap.json()
            hit = next((t for t in snap["tasks"] if t["id"] == "tsk_vg_1"), None)
            assert hit is not None
            assert hit["status"] == "running"
            assert hit["graceful_landing"] is True

        # Let first poll raise transient TimeoutError -> MUST raise Retry (preserving stop_after_land &
        # provider_task_id!)
        allow_poll_proceed.set()
        with pytest.raises(Retry):
            await asyncio.wait_for(worker1, timeout=10.0)

        # P2-2: During the 3-12s transient-retry `status="ready"` window, SSE, runtime-snapshot,
        # and double-stop MUST all preserve `graceful_landing=True` & accurate landing_count!
        retry_node_ev = next(
            (
                e
                for e in reversed(published)
                if e.type == "node.status" and e.node_id == "nod_vg_1" and e.data.get("status") == "queued"
            ),
            None,
        )
        assert retry_node_ev is not None
        assert retry_node_ev.data.get("graceful_landing") is True
        assert retry_node_ev.data.get("message") == "已停止后续，网络波动重试续查已扣费任务…"
        retry_task_ev = next(
            (
                e
                for e in reversed(published)
                if e.type == "task.item.updated"
                and e.data.get("task_id") == "tsk_vg_1"
                and e.data.get("status") == "ready"
            ),
            None,
        )
        assert retry_task_ev is not None
        assert retry_task_ev.data.get("graceful_landing") is True

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_snap_retry = await client.get(
                "/api/v1/canvases/cvs_vg_1/runtime-snapshot",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_snap_retry.status_code == 200, r_snap_retry.text
            hit_retry = next((t for t in r_snap_retry.json()["tasks"] if t["id"] == "tsk_vg_1"), None)
            assert hit_retry is not None
            assert hit_retry["status"] == "ready"
            assert hit_retry["graceful_landing"] is True
            assert hit_retry["started_at"] == hit["started_at"] == retry_task_ev.data["started_at"]
            assert hit_retry["progress"] >= hit["progress"] > 0
            assert hit_retry["status_message"] == retry_node_ev.data["message"]

            r_stop_retry = await client.post(
                "/api/v1/canvases/cvs_vg_1/runs/run_vg_1/stop",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_stop_retry.status_code == 200
            assert r_stop_retry.json()["landing_count"] == 1
            assert r_stop_retry.json()["landing_titles"] == ["续查视频"]

        # Resume worker -> MUST resume existing provider_task_id (0 extra create_calls) and land cleanly!
        res_resume = await execute_generation_task(task_id="tsk_vg_1", models=fake_models, storage=storage)
        assert res_resume["status"] == "completed"
        assert res_resume.get("graceful_landed") is True
        assert {
            e.data.get("started_at")
            for e in published
            if e.type == "task.item.updated"
            and e.data.get("task_id") == "tsk_vg_1"
            and e.data.get("status") == "running"
            and e.data.get("started_at")
        } == {hit["started_at"]}
        assert create_calls == 1
        assert resume_calls == 1

        # P0-1 + P1-7: Terminal vendor failure during graceful landing MUST NOT retry/re-bill and MUST NOT
        # emit graceful_landed=True!
        dispatched_ids = []

        class _CreateOnlyVideoProvider:
            provider_name = "volcengine"

            async def generate_video(self, req: VideoGenerationRequest, **_k: Any) -> MediaGenerationResult:
                dispatched_ids.append("new_submission")
                raise RuntimeError("unexpected new submission")

        class _TerminalFailVideoProvider:
            provider_name = "volcengine"

            async def generate_video(
                self, req: VideoGenerationRequest, *, resume_task_id: str | None = None, **_k: Any
            ) -> MediaGenerationResult:
                dispatched_ids.append(resume_task_id)
                err = RuntimeError("vendor task failed: content policy")
                err._vendor_task_terminal = True  # type: ignore[attr-defined]
                raise err

        monkeypatch.setattr(
            fake_models,
            "resolve_video",
            lambda *_a, **_k: (
                _TerminalFailVideoProvider() if resume_supported else _CreateOnlyVideoProvider(),
                "doubao-seedance-2-5-flash",
            ),
        )
        async with maker() as db_tf:
            t_v2 = TaskItem(
                id="tsk_vg_2",
                run_id="run_vg_1",
                canvas_id="cvs_vg_1",
                target_node_id="nod_vg_2",
                title="终态失败视频",
                instruction="高能转场",
                assigned_agent="video_gen",
                status="ready",
                result_payload={
                    "requester_user_id": "usr_vg_1",
                    "estimated_cny": 1.0,
                    "stop_after_land": True,
                    "provider_task_id": "vt_vid_term_2",
                    "model_spec": "volcengine:doubao-seedance-2-5-flash",
                },
            )
            db_tf.add(t_v2)
            await db_tf.commit()

        res_term = await execute_generation_task(task_id="tsk_vg_2", models=fake_models, storage=storage)
        assert res_term["status"] == "failed"
        assert "graceful_landed" not in res_term
        assert dispatched_ids == (["vt_vid_term_2"] if resume_supported else [])
        async with maker() as db_chk:
            t_v2_after = await db_chk.get(TaskItem, "tsk_vg_2")
            assert t_v2_after is not None and t_v2_after.status == "failed"
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_stop_commits_stop_after_land_before_redis_flag_and_never_regresses_done_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-1 + P0-2:
    1) `POST /stop` commits `stop_after_land=True` & `run.status='cancelled'` to DB strictly BEFORE
       calling Redis `set_run_cancelled(run_id)`.
    2) When a running TaskItem's target CanvasNode is ALREADY `'done'`, `stop_reception_run` MUST NOT
       emit `node.status(status='generating')` (never regresses a finished node back to generating).
    3) If `/stop` races after `direct_runner` finishes (before `task_executor` final commit),
       `task_executor` recovers cleanly into `completed` + `graceful_landed=True` instead of sticking `running`.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'stop_commit_order.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with maker() as s:
            yield s

    observed_during_redis_set: dict[str, Any] = {}
    published: list[Any] = []
    cancelled_runs: set[str] = set()
    cancelled_tasks: set[str] = set()

    async def _verifying_set_run_cancelled(rid: str, **_k: Any) -> None:
        # Open an independent DB session to confirm PG/DB commit ALREADY happened!
        async with maker() as check_db:
            r_row = await check_db.get(AgentRun, rid)
            t_done_row = await check_db.get(TaskItem, "tsk_ord_done")
            t_gen_row = await check_db.get(TaskItem, "tsk_ord_gen")
            observed_during_redis_set["run_status"] = r_row.status if r_row else None
            observed_during_redis_set["done_task_sal"] = (
                (t_done_row.result_payload or {}).get("stop_after_land") if t_done_row else None
            )
            observed_during_redis_set["gen_task_sal"] = (
                (t_gen_row.result_payload or {}).get("stop_after_land") if t_gen_row else None
            )
        cancelled_runs.add(rid)

    async def _is_run_cancelled(rid: str, **_k: Any) -> bool:
        return rid in cancelled_runs

    async def _set_task_cancelled(tid: str, **_k: Any) -> None:
        cancelled_tasks.add(tid)

    async def _is_task_cancelled(tid: str, **_k: Any) -> bool:
        return tid in cancelled_tasks

    async def _pub(_cid: str, ev: Any) -> None:
        published.append(ev)

    monkeypatch.setattr("app.core.redis.set_run_cancelled", _verifying_set_run_cancelled)
    monkeypatch.setattr("app.core.redis.is_run_cancelled", _is_run_cancelled)
    monkeypatch.setattr("app.core.redis.set_task_cancelled", _set_task_cancelled)
    monkeypatch.setattr("app.core.redis.is_task_cancelled", _is_task_cancelled)
    monkeypatch.setattr("app.api.v1.runs._safe_publish", _pub)

    async with maker() as db:
        u = User(
            id="usr_ord_1",
            username="ord_user",
            nickname="顺序测试",
            password_hash=hash_password("Pass1234!"),
        )
        cvs = Canvas(id="cvs_ord_1", user_id=u.id, title="提交顺序画布", settings={})
        nd_already_done = CanvasNode(
            id="nod_ord_done",
            canvas_id=cvs.id,
            node_type="image",
            title="刚出图节点",
            status="done",
            output={"url": "http://localhost:8000/static/storage/done.png"},
        )
        nd_still_gen = CanvasNode(
            id="nod_ord_gen",
            canvas_id=cvs.id,
            node_type="image",
            title="仍在生成节点",
            status="generating",
        )
        thr = Thread(id="thr_ord_1", canvas_id=cvs.id, role="reception_desk", title="主对话")
        run = AgentRun(
            id="run_ord_1",
            canvas_id=cvs.id,
            thread_id=thr.id,
            goal="测试停止顺序",
            status="waiting_generation",
            state={"run_config": {"requester_user_id": u.id}},
        )
        t_done = TaskItem(
            id="tsk_ord_done",
            run_id=run.id,
            canvas_id=cvs.id,
            target_node_id=nd_already_done.id,
            title="刚出图节点",
            instruction="画图",
            assigned_agent="image_gen",
            status="running",
            progress=95,
            result_payload={"requester_user_id": u.id, "estimated_cny": 0.12},
        )
        t_gen = TaskItem(
            id="tsk_ord_gen",
            run_id=run.id,
            canvas_id=cvs.id,
            target_node_id=nd_still_gen.id,
            title="仍在生成节点",
            instruction="画图2",
            assigned_agent="image_gen",
            status="running",
            progress=40,
            result_payload={"requester_user_id": u.id, "estimated_cny": 0.12},
        )
        db.add_all([u, cvs, nd_already_done, nd_still_gen, thr, run, t_done, t_gen])
        await db.commit()

    token = create_access_token("usr_ord_1")
    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/canvases/cvs_ord_1/runs/run_ord_1/stop",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["landing_count"] == 2

        # P0-1 assertion: DB commit MUST be visible BEFORE set_run_cancelled fired!
        assert observed_during_redis_set == {
            "run_status": "cancelled",
            "done_task_sal": True,
            "gen_task_sal": True,
        }

        # P0-2 assertion: already-done node MUST NOT get regressed to `status="generating"`!
        done_node_evs = [e for e in published if e.type == "node.status" and e.node_id == "nod_ord_done"]
        assert done_node_evs == [], f"Done node must never regress on SSE: {done_node_evs}"

        # Active generating node STILL gets its graceful_landing badge SSE!
        gen_node_evs = [e for e in published if e.type == "node.status" and e.node_id == "nod_ord_gen"]
        assert len(gen_node_evs) == 1
        assert gen_node_evs[0].data.get("status") == "generating"
        assert gen_node_evs[0].data.get("graceful_landing") is True

        # P0-2 part 2: simulate `/stop` landing AFTER `execute_node_directly` returns and AFTER
        # `task_executor` reads `is_graceful_land=False`, right before `_cascade_cancel_dependents_and_sync_cost`.
        woke_runs: list[str] = []

        async def _fake_wake(rid: str) -> bool:
            woke_runs.append(rid)
            return True

        async def _none_async() -> None:
            return None

        async def _fake_direct_exec(**_kw: Any) -> dict[str, Any]:
            # Commit CanvasNode.status="done" just like real direct_runner
            async with maker() as ddb:
                nd_r = await ddb.get(CanvasNode, "nod_race_1")
                assert nd_r is not None
                nd_r.status = "done"
                nd_r.output = {"url": "http://localhost:8000/static/storage/raced.png"}
                await ddb.commit()
            return {"url": "http://localhost:8000/static/storage/raced.png"}

        import app.orchestration.task_executor as _te_mod

        orig_cascade = _te_mod._cascade_cancel_dependents_and_sync_cost
        race_injected = False

        async def _racing_cascade(*args: Any, **kwargs: Any) -> bool:
            nonlocal race_injected
            if not race_injected and kwargs.get("guard_running_task_id") == "tsk_race_1":
                race_injected = True
                # User clicks /stop right here, after task_executor already saw is_graceful_land=False!
                async with maker() as stop_db:
                    r_race = await stop_db.get(AgentRun, "run_race_1")
                    assert r_race is not None
                    await cancel_agent_run_in_tx(
                        stop_db,
                        r_race,
                        reason="manual_stop",
                        actor_user_id="usr_ord_1",
                        graceful_land_running=True,
                        defer_run_cancel_redis=True,
                    )
                    await stop_db.commit()
                    cancelled_runs.add("run_race_1")
            return await orig_cascade(*args, **kwargs)

        monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
        monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", _is_run_cancelled)
        monkeypatch.setattr("app.orchestration.task_executor.is_task_cancelled", _is_task_cancelled)
        monkeypatch.setattr("app.orchestration.task_executor._safe_set_task_cancelled", _set_task_cancelled)
        monkeypatch.setattr("app.orchestration.task_executor._safe_publish", _pub)
        monkeypatch.setattr("app.orchestration.task_executor._try_wake_run_if_ready", _fake_wake)
        monkeypatch.setattr(
            "app.orchestration.task_executor._acquire_concurrency_claim_lock",
            lambda *_a, **_k: _none_async(),
        )
        monkeypatch.setattr(
            "app.orchestration.task_executor._release_concurrency_claim_lock",
            lambda *_a, **_k: _none_async(),
        )
        monkeypatch.setattr("app.orchestration.task_executor.execute_node_directly", _fake_direct_exec)
        monkeypatch.setattr(
            "app.orchestration.task_executor._cascade_cancel_dependents_and_sync_cost",
            _racing_cascade,
        )

        async with maker() as db_r:
            nd_race = CanvasNode(
                id="nod_race_1",
                canvas_id="cvs_ord_1",
                node_type="image",
                title="竞态收尾图",
                status="queued",
                config={"prompt": "test"},
            )
            run_race = AgentRun(
                id="run_race_1",
                canvas_id="cvs_ord_1",
                thread_id="thr_ord_1",
                goal="竞态测试",
                status="waiting_generation",
                state={"run_config": {"requester_user_id": "usr_ord_1"}},
            )
            t_race = TaskItem(
                id="tsk_race_1",
                run_id=run_race.id,
                canvas_id="cvs_ord_1",
                target_node_id=nd_race.id,
                title="竞态收尾图",
                instruction="test",
                assigned_agent="image_gen",
                status="ready",
                result_payload={"requester_user_id": "usr_ord_1", "estimated_cny": 0.12},
            )
            db_r.add_all([nd_race, run_race, t_race])
            await db_r.commit()

        race_res = await execute_generation_task(
            task_id="tsk_race_1",
            models=ModelRegistry(Settings(volcengine_ark_api_key="ark-fake")),
            storage=_make_local_storage(tmp_path),
        )
        assert race_res["status"] == "completed"
        assert race_res.get("graceful_landed") is True
        assert woke_runs == []

        async with maker() as db_chk:
            t_r_after = await db_chk.get(TaskItem, "tsk_race_1")
            assert t_r_after is not None and t_r_after.status == "completed"
            assert (t_r_after.result_payload or {}).get("graceful_landed") is True
            assert (t_r_after.result_payload or {}).get("stop_after_land") is True
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.parametrize("failure", ["lost_response", "storage", "storage_once", "rejected"])
async def test_generation_retry_distinguishes_rejection_from_ambiguous_or_finished_request(
    tmp_path, monkeypatch, failure
):
    from unittest.mock import AsyncMock

    import httpx

    from app.orchestration import agent_runner, direct_runner, task_executor
    from app.services import usage_audit

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/redelivery.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    storage = _make_local_storage(tmp_path)
    monkeypatch.setattr(agent_runner, "get_session_factory", lambda: maker)
    for module, name in [
        (agent_runner, "is_run_cancelled"),
        (task_executor, "is_task_cancelled"),
        (task_executor, "_safe_set_task_cancelled"),
        (task_executor, "_try_wake_run_if_ready"),
        (task_executor, "_acquire_concurrency_claim_lock"),
        (task_executor, "_release_concurrency_claim_lock"),
        (task_executor, "_safe_publish"),
        (direct_runner, "_safe_publish"),
    ]:
        monkeypatch.setattr(module, name, AsyncMock(return_value=False))
    for name in ("acquire_node_lock", "release_node_lock", "renew_node_lock"):
        monkeypatch.setattr(direct_runner, name, AsyncMock(return_value="locked"))
    calls = []

    class Provider:
        provider_name = "volcengine"

        async def generate_image(self, req, **kwargs):
            calls.append(req)
            request = httpx.Request("POST", "https://test.invalid")
            if failure == "lost_response":
                raise httpx.ReadTimeout("upstream timed out", request=request)
            if failure == "rejected":
                raise httpx.HTTPStatusError("429", request=request, response=httpx.Response(429, request=request))
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=_make_png_bytes(),
                mime_type="image/png",
                metadata={"usage": {"generated_images": 1}},
            )

    models = ModelRegistry(Settings(volcengine_ark_api_key="ark-fake"))
    monkeypatch.setattr(models, "resolve_image", lambda *a, **kw: (Provider(), "doubao-seedream-5-0-flash"))
    if failure == "storage_once":
        put = storage.put_bytes

        async def fail_once(*args, **kwargs):
            if storage.put_bytes.await_count == 1:
                raise TimeoutError("storage timeout")
            return await put(*args, **kwargs)

        monkeypatch.setattr(storage, "put_bytes", AsyncMock(side_effect=fail_once))
    if failure == "storage":
        monkeypatch.setattr(storage, "put_bytes", AsyncMock(side_effect=TimeoutError("storage timeout")))
    monkeypatch.setattr(usage_audit, "_get_session_factory", lambda: maker)
    try:
        async with maker() as db:
            db.add_all(
                [
                    User(id="u", username="photo", nickname="test", password_hash="x"),
                    Canvas(id="c", user_id="u", title="test"),
                    CanvasNode(
                        id="n",
                        canvas_id="c",
                        node_type="image",
                        title="photo",
                        status="queued",
                        config={"prompt": "风景"},
                    ),
                    Thread(id="t", canvas_id="c", title="test"),
                    AgentRun(
                        id="r",
                        canvas_id="c",
                        thread_id="t",
                        goal="生成分镜",
                        status="waiting_generation",
                        state={"run_config": {"requester_user_id": "u"}},
                    ),
                    TaskItem(
                        id="job",
                        run_id="r",
                        canvas_id="c",
                        target_node_id="n",
                        title="photo",
                        instruction="风景",
                        assigned_agent="image_gen",
                        status="ready",
                        result_payload={"requester_user_id": "u", "estimated_cny": 0.12},
                    ),
                ]
            )
            await db.commit()
        expected = {"rejected": "ready", "storage_once": "completed"}.get(failure, "failed")
        if failure == "rejected":
            with pytest.raises(Retry):
                await execute_generation_task(task_id="job", models=models, storage=storage)
        else:
            res = await execute_generation_task(task_id="job", models=models, storage=storage)
            assert res["status"] == expected
            await execute_generation_task(task_id="job", models=models, storage=storage)
        async with maker() as db:
            task = await db.get(TaskItem, "job")
            assert task.status == expected
            if failure.startswith("storage"):
                assert storage.put_bytes.await_count == (2 if failure == "storage_once" else 3)
                assert len({call.kwargs["object_key"] for call in storage.put_bytes.await_args_list}) == 1
            if failure != "rejected":
                run = await db.get(AgentRun, "r")
                assert run.state["cost"]["reserved_cny"] == 0
        assert len(calls) == 1
    finally:
        await models.aclose()
        await engine.dispose()
