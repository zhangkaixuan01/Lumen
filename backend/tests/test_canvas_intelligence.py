"""Tests for Lumen AI-Native Canvas Agent: canvas_ops, revert, confirm, async generation, budget & 250K context."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry, is_group_node, sanitize_reply_aliases
from app.agents.canvas_ops import (
    execute_canvas_ops_batch,
    execute_confirmed_delete,
    revert_run_changeset,
)
from app.agents.context import (
    build_canvas_blackboard_and_diff,
    build_thread_history_messages,
    compact_thread_history,
    search_thread_history,
)
from app.agents.deps import AgentDeps
from app.agents.memory import persist_semantic_project_memory
from app.agents.perception import _is_safe_download_url
from app.core.config import Settings
from app.core.database import get_db
from app.main import app
from app.models import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode, CanvasSyncRequest
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.orchestration.agent_runner import (
    approve_run_pending_generations,
    execute_generation_task,
    run_canvas_agent_session,
)
from app.orchestration.direct_runner import execute_node_directly
from app.providers.registry import get_registry_for_credentials
from app.storage.local import LocalStorageProvider


@pytest.mark.asyncio
async def test_optimistic_ids_lock_preferences_budget_and_assets(tmp_path: Path, monkeypatch) -> None:
    db_file = tmp_path / "canvas_intel.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as session:
            yield session

    async def _fake_stream_id(_cid: str) -> str:
        return "1700000000000-0"

    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", _fake_stream_id)
    monkeypatch.setattr("app.core.redis.get_latest_stream_id", _fake_stream_id)
    monkeypatch.setattr(
        "app.api.v1.assets.get_storage_provider",
        lambda: LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "store"))),
    )

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            reg = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "导演凯旋", "username": "kaixuandir", "password": "password123"},
            )
            assert reg.status_code == 201
            token = reg.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            # 1. Update user preferences including per-run budget cap (CNY) + clear back to None
            pref_res = await client.patch(
                "/api/v1/auth/preferences",
                headers=headers,
                json={
                    "custom_instructions": "先出分镜，确认后再出视频",
                    "generation_mode": "smart",
                    "ai_watermark": True,
                    "agent_budget_cny": 12.5,
                },
            )
            assert pref_res.status_code == 200
            assert pref_res.json()["preferences"]["agent_budget_cny"] == 12.5

            clear_budget = await client.patch(
                "/api/v1/auth/preferences",
                headers=headers,
                json={"agent_budget_cny": None},
            )
            assert clear_budget.status_code == 200
            assert clear_budget.json()["preferences"]["agent_budget_cny"] is None

            # 2. Create canvas without starter node
            cvs_res = await client.post(
                "/api/v1/canvases",
                headers=headers,
                json={"title": "智能画布测试", "seed_starter_node": False},
            )
            assert cvs_res.status_code == 201
            canvas_id = cvs_res.json()["id"]

            # 3. Optimistic client node IDs & locked delete protection
            n1 = await client.post(
                f"/api/v1/canvases/{canvas_id}/nodes",
                headers=headers,
                json={
                    "id": "nod_custom_script_01",
                    "node_type": "text",
                    "title": "分镜脚本",
                    "position_x": 120,
                    "position_y": 180,
                    "output": {"text": "第一幕：雨夜霓虹街道"},
                },
            )
            assert n1.status_code == 201

            n2 = await client.post(
                f"/api/v1/canvases/{canvas_id}/nodes",
                headers=headers,
                json={
                    "id": "nod_custom_poster_02",
                    "node_type": "image",
                    "title": "主海报",
                    "position_x": 460,
                    "position_y": 180,
                    "config": {"locked": True, "pin_color": "emerald"},
                },
            )
            assert n2.status_code == 201
            assert (
                await client.delete(f"/api/v1/canvases/{canvas_id}/nodes/nod_custom_poster_02", headers=headers)
            ).status_code == 409

            # 4. Runtime snapshot includes latest_stream_id & thread_context_usage
            snap = await client.get(
                f"/api/v1/canvases/{canvas_id}/runtime-snapshot",
                headers=headers,
            )
            assert snap.status_code == 200
            snap_data = snap.json()
            assert snap_data["latest_stream_id"] == "1700000000000-0"
            assert "thread_context_usage" in snap_data
            assert len(snap_data["threads"]) == 1

            # 5. Save text node to Asset Library
            save_ast = await client.post(
                "/api/v1/assets/from-node/nod_custom_script_01",
                headers=headers,
            )
            assert save_ast.status_code == 201
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_sandbox_direct_runner_preserves_versions(tmp_path: Path, monkeypatch) -> None:
    """Verify sandbox fallback produces real stored files and preserves v1 + v2 in output.versions."""

    async def _fake_lock(*_a, **_kw):
        return "tok_test"

    async def _fake_unlock(*_a, **_kw):
        return True

    published = []

    async def _fake_pub(_canvas_id, event):
        if event.type == "node.output":
            published.append(event)
            if len(published) == 2:
                raise ConnectionError("stream offline")
        return "1-0"

    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.renew_node_lock", _fake_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", _fake_pub)

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path)))
    models = get_registry_for_credentials(ark_api_key="", speech_api_key="")

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        cvs = Canvas(title="Sandbox Canvas")
        db.add(cvs)
        await db.flush()
        img_node = CanvasNode(canvas_id=cvs.id, node_type="image", title="海报")
        aud_node = CanvasNode(canvas_id=cvs.id, node_type="audio", title="配乐")
        db.add_all([img_node, aud_node])
        await db.commit()

        out_v1 = await execute_node_directly(
            db=db,
            node=img_node,
            prompt="雨夜纸船 v1",
            models=models,
            storage=storage,
            params={"ratio": "4:5"},
            allow_sandbox=True,
        )
        assert out_v1["active_version"] == 1
        assert out_v1["url"].endswith(".svg")

        assert await db.scalar(select(CanvasSyncRequest.id)) is None

        async def rename_during_generation(progress, message):
            if progress == 15:
                async with maker() as other:
                    current = await other.get(CanvasNode, img_node.id)
                    current.config = {**current.config, "prompt": "edited during generation"}
                    await other.commit()

        out_v2 = await execute_node_directly(
            on_progress=rename_during_generation,
            db=db,
            node=img_node,
            prompt="雨夜纸船 v2",
            models=models,
            storage=storage,
            params={"ratio": "4:5"},
            allow_sandbox=True,
        )
        assert published[-1].data["prompt"] == "edited during generation"
        assert img_node.config["prompt"] == "edited during generation"
        assert await db.scalar(select(CanvasSyncRequest.id).where(CanvasSyncRequest.canvas_id == cvs.id))
        assert out_v2["active_version"] == 2
        assert len(out_v2["versions"]) == 2

        aud_out = await execute_node_directly(
            db=db, node=aud_node, prompt="温柔钢琴雨声", models=models, storage=storage, allow_sandbox=True
        )
        assert aud_out["url"].endswith(".wav")

    await engine.dispose()


def _patch_redis_for_agent_tests(monkeypatch, events: list[tuple[str, dict[str, Any]]]) -> None:
    async def _fake_pub(_cid: str, event):
        events.append((event.type, dict(event.data or {})))
        return "1-0"

    async def _always_true(*_a, **_kw):
        return True

    async def _always_false(*_a, **_kw):
        return False

    async def _empty_list(*_a, **_kw):
        return []

    for mod in (
        "app.agents.canvas_ops",
        "app.agents.canvas_agent",
        "app.agents.memory",
        "app.orchestration.agent_runner",
        "app.orchestration.direct_runner",
    ):
        monkeypatch.setattr(f"{mod}.publish_canvas_event", _fake_pub, raising=False)
    monkeypatch.setattr("app.agents.canvas_ops.is_node_locked", _always_false)
    monkeypatch.setattr("app.agents.canvas_agent.is_node_locked", _always_false)
    monkeypatch.setattr("app.orchestration.agent_runner.acquire_run_lease", _always_true)
    monkeypatch.setattr("app.orchestration.agent_runner.renew_run_lease", _always_true)
    monkeypatch.setattr("app.orchestration.agent_runner.release_run_lease", _always_true)
    monkeypatch.setattr("app.orchestration.agent_runner.is_run_cancelled", _always_false)
    monkeypatch.setattr("app.orchestration.agent_runner.get_canvas_presence_entries", _empty_list)
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", lambda *_a, **_kw: _async_val("tok"))
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _always_true)
    monkeypatch.setattr("app.orchestration.direct_runner.renew_node_lock", _always_true)


async def _async_val(v: Any) -> Any:
    return v


@pytest.mark.asyncio
async def test_unified_agent_batch_ops_group_layout_confirm_delete_and_conflict_revert(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify 1-step `ref` batch (create text + 2 images + connect + group + flow layout),
    alias sanitization, delete confirmation on non-empty nodes, and conflict-aware revert."""
    events: list[tuple[str, dict[str, Any]]] = []
    _patch_redis_for_agent_tests(monkeypatch, events)

    db_file = tmp_path / "unified_ops.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker)

    step = {"n": 0}

    def _model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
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
                                    "ref": "s1",
                                    "node_type": "text",
                                    "title": "咖啡广告脚本",
                                    "text": "第一幕：清晨金色意式浓缩油脂缓缓滴落。",
                                },
                                {
                                    "op": "create_node",
                                    "ref": "p1",
                                    "node_type": "image",
                                    "title": "暖调主海报",
                                    "prompt": "胶片暖调意式浓缩咖啡机特写",
                                    "placement": "right_of",
                                    "anchor": "s1",
                                },
                                {
                                    "op": "create_node",
                                    "ref": "p2",
                                    "node_type": "image",
                                    "title": "细节特写图",
                                    "prompt": "咖啡油脂微距光影",
                                    "placement": "below",
                                    "anchor": "p1",
                                },
                                {"op": "connect", "source": "s1", "target": "p1"},
                                {"op": "connect", "source": "s1", "target": "p2"},
                                {
                                    "op": "group",
                                    "ref": "g_plan",
                                    "title": "方案 A · 胶片暖调",
                                    "color": "amber",
                                    "members": ["s1", "p1", "p2"],
                                },
                                {"op": "auto_layout", "mode": "flow", "group": "g_plan"},
                            ]
                        },
                        tool_call_id="tc_batch_1",
                    ),
                    ToolCallPart(
                        tool_name="ui_action",
                        args={"kind": "suggest_replies", "options": ["立即生成两张海报", "再加一条配音"]},
                        tool_call_id="tc_ui_1",
                    ),
                ]
            )
        # Simulate model accidentally mentioning an alias in its reply -> must be sanitized to [title]!
        return ModelResponse(parts=[TextPart(content="已在画布为你建好 [咖啡广告脚本] 与两张视觉卡片并打组排版。")])

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(deepseek_api_key="sk-test", ark_api_key="ark-test")

    async with maker() as db:
        cvs = Canvas(title="AI Native Canvas", settings={"generation_mode": "auto"})
        db.add(cvs)
        await db.flush()
        thd = Thread(canvas_id=cvs.id, role="reception_desk", title="总台")
        db.add(thd)
        await db.flush()
        db.add(Message(thread_id=thd.id, sender_role="user", content="策划咖啡机广告脚本和两张海报并打组排版"))
        run = AgentRun(
            canvas_id=cvs.id,
            thread_id=thd.id,
            goal="策划咖啡机广告脚本和两张海报并打组排版",
            status="planning",
            state={"run_config": {"generation_mode": "auto"}},
        )
        db.add(run)
        await db.commit()
        run_id = run.id
        canvas_id = cvs.id

        res = await run_canvas_agent_session(
            db=db,
            run=run,
            models=models,
            storage=storage,
            override_model=FunctionModel(_model_fn),
        )
        assert res["status"] == "completed"

    # Verify consolidated 1 `canvas.patch` event for the entire 7-op batch!
    patch_events = [d for et, d in events if et == "canvas.patch"]
    assert len(patch_events) == 1
    assert len(patch_events[0]["nodes"]) == 4  # 3 media nodes + 1 group node
    assert len(patch_events[0]["edges"]) == 2

    async with maker() as db:
        nodes = list((await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == canvas_id))).all())
        assert len(nodes) == 4
        grp = next(n for n in nodes if is_group_node(n))
        script_node = next(n for n in nodes if n.title == "咖啡广告脚本")
        poster_node = next(n for n in nodes if n.title == "暖调主海报")
        assert script_node.status == "done"
        assert "清晨金色意式浓缩油脂" in script_node.output["text"]
        assert len(grp.config["member_node_ids"]) == 3

        # Verify alias sanitizer converts raw alias back to [title]
        reg = AliasRegistry(nodes)
        raw_alias = reg.alias_of(script_node.id)
        assert sanitize_reply_aliases(f"请查看 {raw_alias} 内容", reg) == "请查看 [咖啡广告脚本] 内容"

        # Test delete_nodes: empty poster deleted immediately, non-empty script prompts confirmation!
        deps_del = AgentDeps(
            canvas_id=canvas_id,
            db=db,
            models=models,
            storage=storage,
            run_id=run_id,
            thread_id=thd.id,
            aliases=reg,
        )
        del_res = await execute_canvas_ops_batch(
            deps=deps_del,
            ops=[{"op": "delete_nodes", "targets": [reg.alias_of(poster_node.id), reg.alias_of(script_node.id)]}],
        )
        assert "已直接删除 1 个空节点" in del_res["results_text"]
        assert "已向用户弹出删除确认卡片" in del_res["results_text"]
        assert len(deps_del.pending_confirmations) == 1
        assert await db.get(CanvasNode, poster_node.id) is None
        assert await db.get(CanvasNode, script_node.id) is not None

        # User clicks "确认删除" -> direct execution deletes script_node & appends inverse to changeset!
        saved_run = await db.get(AgentRun, run_id)
        assert saved_run is not None
        st = dict(saved_run.state or {})
        st["pending_confirmations"] = deps_del.pending_confirmations
        saved_run.state = st
        await db.commit()

        cfm_req_id = deps_del.pending_confirmations[0]["request_id"]
        cfm_out = await execute_confirmed_delete(db=db, run=saved_run, request_id=cfm_req_id, approve=True)
        assert cfm_out["approved"] is True
        assert script_node.id in cfm_out["deleted_node_ids"]
        assert await db.get(CanvasNode, script_node.id) is None

        # Simulate user editing `细节特写图` AFTER the Run (version bump) -> conflict-aware revert skips it!
        detail_node = next(n for n in nodes if n.title == "细节特写图")
        detail_db = await db.get(CanvasNode, detail_node.id)
        assert detail_db is not None
        detail_db.version = 3
        await db.commit()

        rev = await revert_run_changeset(db=db, run=saved_run)
        assert rev["reverted"] >= 1
        assert any(s["node_id"] == detail_node.id for s in rev["skipped"])
        # User-edited node survived revert!
        assert await db.get(CanvasNode, detail_node.id) is not None

    await engine.dispose()


@pytest.mark.asyncio
async def test_async_generation_suspend_wake_budget_and_smart_approval(tmp_path: Path, monkeypatch) -> None:
    """Verify: budget guard rejects over-budget generate, locked/active soft-lock guard,
    `generate` + `await_generations` suspend -> execute_generation_task -> wake-up review,
    and `smart` mode batch 2 approval honoring user-edited prompt."""
    events: list[tuple[str, dict[str, Any]]] = []
    _patch_redis_for_agent_tests(monkeypatch, events)

    db_file = tmp_path / "async_gen.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker)

    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(deepseek_api_key="sk-test", ark_api_key="")

    # 1. Test budget guardrail & locked/active node rejection
    async with maker() as db:
        cvs = Canvas(title="Budget & Smart Canvas", settings={"generation_mode": "smart"})
        db.add(cvs)
        await db.flush()
        thd = Thread(canvas_id=cvs.id, role="reception_desk", title="总台")
        db.add(thd)
        await db.flush()
        locked_nd = CanvasNode(canvas_id=cvs.id, node_type="image", title="锁定图", config={"locked": True})
        editing_nd = CanvasNode(canvas_id=cvs.id, node_type="image", title="拖动中的图")
        free_nd = CanvasNode(canvas_id=cvs.id, node_type="image", title="自由海报")
        db.add_all([locked_nd, editing_nd, free_nd])
        await db.flush()
        reg = AliasRegistry([locked_nd, editing_nd, free_nd])

        deps_guard = AgentDeps(
            canvas_id=cvs.id,
            db=db,
            models=models,
            storage=storage,
            run_id="run_guard",
            aliases=reg,
            active_node_ids={editing_nd.id},
        )
        guard_res = await execute_canvas_ops_batch(
            deps=deps_guard,
            ops=[
                {"op": "update_node", "target": reg.alias_of(locked_nd.id), "title": "改名"},
                {"op": "update_node", "target": reg.alias_of(editing_nd.id), "title": "改名"},
            ],
        )
        assert "已锁定" in guard_res["results_text"]
        assert "正由用户拖拽或编辑中" in guard_res["results_text"]

        # 2. Run with tight ¥0.10 budget -> generate image (est ¥0.25) rejected!
        db.add(Message(thread_id=thd.id, sender_role="user", content="生成自由海报"))
        budget_run = AgentRun(
            canvas_id=cvs.id,
            thread_id=thd.id,
            goal="生成自由海报",
            status="planning",
            state={"run_config": {"generation_mode": "auto", "budget_cny": 0.10}},
        )
        db.add(budget_run)
        await db.commit()

        b_step = {"n": 0}
        free_alias = reg.alias_of(free_nd.id)

        def _budget_fn(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            b_step["n"] += 1
            if b_step["n"] == 1:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="generate",
                            args={"items": [{"target": free_alias, "prompt": "霓虹城市夜景"}]},
                            tool_call_id="tc_gen_over",
                        )
                    ]
                )
            return ModelResponse(parts=[TextPart(content="预算不足，已停止派发。")])

        out_b = await run_canvas_agent_session(
            db=db,
            run=budget_run,
            models=models,
            storage=storage,
            allow_sandbox=True,
            override_model=FunctionModel(_budget_fn),
        )
        assert out_b["status"] == "completed"
        tasks_b = list((await db.scalars(select(TaskItem).where(TaskItem.run_id == budget_run.id))).all())
        assert tasks_b == []  # Rejected before creating TaskItem!

        # 3. Suspend on `await_generations` -> execute_generation_task -> wake-up review -> complete!
        # Use explicit `auto` mode for the initial autonomous await_generations test, then switch
        # to `smart` ("confirm before generate") to verify even a single image parks in `waiting_approval`.
        gen_run = AgentRun(
            canvas_id=cvs.id,
            thread_id=thd.id,
            goal="生成海报并审片",
            status="planning",
            state={"run_config": {"generation_mode": "auto", "budget_cny": 10.0}},
        )
        db.add(gen_run)
        await db.commit()
        gen_run_id = gen_run.id

        phase1_step = {"n": 0}

        def _suspend_fn(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            phase1_step["n"] += 1
            if phase1_step["n"] == 1:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="generate",
                            args={"items": [{"target": free_alias, "prompt": "初版赛博海报"}]},
                            tool_call_id="tc_gen_1",
                        )
                    ]
                )
            return ModelResponse(
                parts=[ToolCallPart(tool_name="await_generations", args={}, tool_call_id="tc_await_1")]
            )

        res_wait = await run_canvas_agent_session(
            db=db,
            run=gen_run,
            models=models,
            storage=storage,
            allow_sandbox=True,
            override_model=FunctionModel(_suspend_fn),
        )
        assert res_wait["status"] == "waiting_generation"

        # Execute the queued generation task in sandbox mode
        gen_tasks = list((await db.scalars(select(TaskItem).where(TaskItem.run_id == gen_run_id))).all())
        assert len(gen_tasks) == 1
        exec_res = await execute_generation_task(task_id=gen_tasks[0].id, models=models, storage=storage)
        assert exec_res["status"] == "completed"

        # Now switch the Run to `smart` ("confirm before generate"): even a single image parks in `waiting_approval`!
        refreshed_run = await db.get(AgentRun, gen_run_id)
        assert refreshed_run is not None
        st_ap = dict(refreshed_run.state or {})
        st_ap["run_config"] = {**dict(st_ap.get("run_config") or {}), "generation_mode": "smart"}
        refreshed_run.state = st_ap
        await db.commit()

        def _batch2_smart_fn(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="generate",
                        args={"items": [{"target": free_alias, "prompt": "原始二版提示词"}]},
                        tool_call_id="tc_gen_2",
                    )
                ]
            )

        res_ap = await run_canvas_agent_session(
            db=db,
            run=refreshed_run,
            models=models,
            storage=storage,
            resume_reason="generation_done",
            allow_sandbox=True,
            override_model=FunctionModel(_batch2_smart_fn),
        )
        assert res_ap["status"] == "waiting_approval"

        # User edits the node's prompt BEFORE clicking Approve!
        nd_free = await db.get(CanvasNode, free_nd.id)
        assert nd_free is not None
        nd_free.config = {**dict(nd_free.config or {}), "prompt": "用户审批前手改的新提示词"}
        await db.commit()

        approved_ids = await approve_run_pending_generations(db=db, run=refreshed_run)
        assert len(approved_ids) == 1
        ap_task = await db.get(TaskItem, approved_ids[0])
        assert ap_task is not None
        assert ap_task.instruction == "用户审批前手改的新提示词"

    await engine.dispose()


@pytest.mark.asyncio
async def test_context_compaction_history_search_large_blackboard_memory_replace_and_ssrf(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify 200K/250K/40K compaction + `search_thread_history`, 50-node L0/L1 blackboard,
    conflicting memory replacement, and SSRF protection."""
    events: list[tuple[str, dict[str, Any]]] = []
    _patch_redis_for_agent_tests(monkeypatch, events)

    # 1. SSRF protection blocks loopback, link-local, CGNAT/Alibaba Cloud IMDS & non-standard ports
    assert await _is_safe_download_url("http://127.0.0.1:8000/secret") is False
    assert await _is_safe_download_url("http://169.254.169.254/latest/meta-data") is False
    assert await _is_safe_download_url("http://100.100.100.200/latest/meta-data/") is False
    assert await _is_safe_download_url("http://[::ffff:100.100.100.200]/latest/meta-data/") is False
    assert await _is_safe_download_url("http://localhost/admin") is False
    assert await _is_safe_download_url("http://example.com:8080/internal") is False

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ctx.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker() as db:
        cvs = Canvas(title="Context Canvas")
        db.add(cvs)
        await db.flush()
        thd = Thread(canvas_id=cvs.id, role="reception_desk", title="总台")
        db.add(thd)
        await db.flush()

        # 2. Memory conflict replacement (`replaces_id`)
        m1 = await persist_semantic_project_memory(
            db, cvs, run_id="r1", thread_id=thd.id, memory_text="默认采用 16:9 横屏画幅"
        )
        assert m1 is not None
        m2 = await persist_semantic_project_memory(
            db,
            cvs,
            run_id="r2",
            thread_id=thd.id,
            memory_text="改为默认 9:16 竖屏画幅",
            replaces_id=m1["id"],
        )
        assert m2 is not None
        saved_mems = cvs.settings["memories"]
        assert len(saved_mems) == 1
        assert saved_mems[0]["text"] == "改为默认 9:16 竖屏画幅"

        # 3. Compaction + pre-compaction detail recovery via `search_thread_history`
        db.add(Message(thread_id=thd.id, sender_role="user", content="记住主角的暗号是：翡翠松鼠 7429"))
        db.add(Message(thread_id=thd.id, sender_role="assistant", content="好的，已记下暗号翡翠松鼠 7429。"))
        for i in range(10):
            db.add(Message(thread_id=thd.id, sender_role="user", content=f"第 {i} 轮讨论：" + "胶片光影构图细节 " * 30))
            db.add(
                Message(
                    thread_id=thd.id,
                    sender_role="assistant",
                    content=f"第 {i} 轮回复：" + "好的已按要求调整 " * 30,
                )
            )
        await db.commit()

        comp_res = await compact_thread_history(
            db=db, canvas=cvs, thread_id=thd.id, models=None, keep_recent_tokens=400, force=True
        )
        assert comp_res["compacted"] is True
        assert comp_res["after_tokens"] < comp_res["before_tokens"]

        hist_msgs, usage_meta = await build_thread_history_messages(db=db, canvas=cvs, thread_id=thd.id, models=None)
        assert usage_meta["compacted_count"] == 1
        assert len(hist_msgs) >= 2

        hits = await search_thread_history(db, thd.id, "翡翠松鼠 7429")
        assert len(hits) >= 1
        assert "7429" in hits[0]["content"]

        # Unspaced CJK bigram query ("主角暗号") matches "主角的暗号"!
        cjk_hits = await search_thread_history(db, thd.id, "主角暗号")
        assert len(cjk_hits) >= 1
        assert "翡翠松鼠" in cjk_hits[0]["content"]

        # 4. 50-node large canvas L0 group folding + L1 coordinates cap
        created: list[CanvasNode] = []
        for i in range(50):
            nd = CanvasNode(
                canvas_id=cvs.id,
                node_type="image" if i % 2 else "text",
                title=f"镜头_{i}",
                position_x=float(i * 100),
                position_y=float((i % 5) * 200),
                status="done",
            )
            db.add(nd)
            created.append(nd)
        await db.flush()
        grp = CanvasNode(
            canvas_id=cvs.id,
            node_type="text",
            title="第一幕分镜组",
            config={"is_group": True, "group_color": "blue", "member_node_ids": [created[0].id, created[1].id]},
        )
        db.add(grp)
        db.add(CanvasEdge(canvas_id=cvs.id, source_node_id=created[0].id, target_node_id=created[1].id))
        await db.commit()

        bb, _, _ = await build_canvas_blackboard_and_diff(
            db=db,
            canvas=cvs,
            canvas_id=cvs.id,
            thread_id=thd.id,
            selected_node_ids=[created[0].id],
            focus_text="把左边那个改亮一点",
        )
        assert "【画布 L0 空间概览】" in bb
        assert "第一幕分镜组" in bb
        assert "坐标:(0,0)" in bb
        assert "远端背景节点未展开" in bb
        # Ordinary English words ("green", "notes") are never corrupted by alias sanitizer
        reg_check = AliasRegistry(created[:5])
        assert sanitize_reply_aliases("Keep green notes natural", reg_check) == "Keep green notes natural"

    await engine.dispose()


@pytest.mark.asyncio
async def test_review_regressions_cross_tenant_steer_dag_cycle_and_create_gen_revert(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression suite for full-stack code review fixes:
    1. `.env` `openai_api_key` isolation in `get_registry_for_credentials`.
    2. Unauthenticated `/shared` blocked on unshared `team` canvas + private settings stripped when shared.
    3. Cross-tenant `create_edge` blocked when referencing another canvas's `CanvasNode`.
    4. Cyclic `depends_on` (`p1 <-> p2`) rejected cleanly in `generate`.
    5. Live cross-session `queued_steers` seen mid-run despite `expire_on_commit=False`.
    6. Same-Run `create_node` + `generate` -> `execute_generation_task` -> `revert_run_changeset`
       reverts cleanly without false conflict, updates `Message.metadata_json['reverted']`, and emits `run.reverted`.
    """
    events: list[tuple[str, dict[str, Any]]] = []
    _patch_redis_for_agent_tests(monkeypatch, events)

    # 1. Verify `.env` openai_api_key never leaks into per-user credential registries
    monkeypatch.setenv("OPENAI_API_KEY", "sk-server-secret-openai")
    from app.core.config import get_settings

    get_settings.cache_clear()
    scoped_reg = get_registry_for_credentials(deepseek_api_key="sk-u", ark_api_key="ark-u")
    assert scoped_reg.settings.openai_api_key == ""
    get_settings.cache_clear()

    db_file = tmp_path / "review_reg.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", lambda _cid: _async_val("0-0"))

    async def _override_db():
        async with maker() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            r1 = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "Alice", "username": "alice99", "password": "password123"},
            )
            r2 = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "Bob", "username": "bob99", "password": "password123"},
            )
            h_alice = {"Authorization": f"Bearer {r1.json()['access_token']}"}
            h_bob = {"Authorization": f"Bearer {r2.json()['access_token']}"}

            # 2. Unshared `team` canvas cannot be read anonymously via `/shared`
            team_cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_alice,
                    json={"title": "内部团队画布", "space_type": "team", "seed_starter_node": False},
                )
            ).json()
            anon_res = await client.get(f"/api/v1/canvases/{team_cvs['id']}/shared")
            assert anon_res.status_code == 404

            # Inject private settings -> share -> verify `/shared` strips `memories`/`thread_summaries`/`comments`
            await client.patch(
                f"/api/v1/canvases/{team_cvs['id']}",
                headers=h_alice,
                json={
                    "settings": {
                        "memories": [{"id": "m1", "text": "内部机密"}],
                        "comments": [{"id": "c1", "text": "内部批注"}],
                    }
                },
            )
            await client.post(f"/api/v1/canvases/{team_cvs['id']}/share", headers=h_alice)
            shared_ok = (await client.get(f"/api/v1/canvases/{team_cvs['id']}/shared")).json()
            assert "memories" not in shared_ok["settings"]
            assert "comments" not in shared_ok["settings"]
            assert "thread_summaries" not in shared_ok["settings"]

            # 3. Cross-tenant `create_edge` exfiltration attempt rejected
            alice_priv = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_alice,
                    json={"title": "Alice私有", "space_type": "personal", "seed_starter_node": False},
                )
            ).json()
            alice_nd = (
                await client.post(
                    f"/api/v1/canvases/{alice_priv['id']}/nodes",
                    headers=h_alice,
                    json={"node_type": "text", "title": "机密剧本", "output": {"text": "绝密结局"}},
                )
            ).json()

            bob_cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_bob,
                    json={"title": "Bob画布", "space_type": "personal", "seed_starter_node": False},
                )
            ).json()
            bob_nd = (
                await client.post(
                    f"/api/v1/canvases/{bob_cvs['id']}/nodes",
                    headers=h_bob,
                    json={"node_type": "text", "title": "收集器"},
                )
            ).json()
            bad_edge = await client.post(
                f"/api/v1/canvases/{bob_cvs['id']}/edges",
                headers=h_bob,
                json={"source_node_id": alice_nd["id"], "target_node_id": bob_nd["id"]},
            )
            assert bad_edge.status_code == 400
    finally:
        app.dependency_overrides.clear()

    # 4, 5 & 6: DAG cycle check + live cross-session steer + create+generate full revert!
    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
    models = get_registry_for_credentials(deepseek_api_key="sk-test", ark_api_key="")

    async with maker() as db:
        cvs = Canvas(title="Cycle & Revert Canvas")
        db.add(cvs)
        await db.flush()
        thd = Thread(canvas_id=cvs.id, role="reception_desk", title="总台")
        db.add(thd)
        await db.flush()
        db.add(Message(thread_id=thd.id, sender_role="user", content="建两张图并生成"))
        run = AgentRun(
            canvas_id=cvs.id,
            thread_id=thd.id,
            goal="建两张图并生成",
            status="planning",
            state={"run_config": {"generation_mode": "auto", "budget_cny": 5.0}},
        )
        db.add(run)
        await db.commit()
        run_id = run.id
        thd_id = thd.id

        turn_state = {"step": 0, "saw_steer": False, "saw_cycle_err": False}

        async def _inject_steer_from_separate_session() -> None:
            async with maker() as ext_db:
                ext_run = await ext_db.get(AgentRun, run_id)
                assert ext_run is not None
                st = dict(ext_run.state or {})
                st["queued_steers"] = [{"message_id": "m_steer", "content": "记得只要一张海报即可"}]
                ext_run.state = st
                from sqlalchemy.orm.attributes import flag_modified

                flag_modified(ext_run, "state")
                await ext_db.commit()

        def _agent_fn(msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            turn_state["step"] += 1
            blob = " ".join(str(m) for m in msgs)
            if "记得只要一张海报即可" in blob:
                turn_state["saw_steer"] = True
            if "循环依赖" in blob:
                turn_state["saw_cycle_err"] = True

            if turn_state["step"] == 1:
                # Return canvas_ops first; on step 2 test cyclic depends_on; on step 3 dispatch valid generate!
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="canvas_ops",
                            args={
                                "ops": [
                                    {"op": "create_node", "ref": "p1", "node_type": "image", "title": "海报1"},
                                    {"op": "create_node", "ref": "p2", "node_type": "image", "title": "海报2"},
                                ]
                            },
                            tool_call_id="tc_c1",
                        )
                    ]
                )
            if turn_state["step"] == 2:
                # Test cyclic depends_on rejection (`p1 <-> p2`)
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="generate",
                            args={
                                "items": [
                                    {"target": "p1", "prompt": "图1", "depends_on": ["p2"]},
                                    {"target": "p2", "prompt": "图2", "depends_on": ["p1"]},
                                ]
                            },
                            tool_call_id="tc_cyc",
                        )
                    ]
                )
            if turn_state["step"] == 3:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="generate",
                            args={"items": [{"target": "p1", "prompt": "暖光雨夜咖啡海报"}]},
                            tool_call_id="tc_ok_gen",
                        )
                    ]
                )
            return ModelResponse(parts=[TextPart(content="已创建并派发海报生成。")])

        await _inject_steer_from_separate_session()
        out = await run_canvas_agent_session(
            db=db,
            run=run,
            models=models,
            storage=storage,
            allow_sandbox=True,
            override_model=FunctionModel(_agent_fn),
        )
        assert out["status"] == "completed"
        assert turn_state["saw_steer"] is True
        assert turn_state["saw_cycle_err"] is True

        # Execute the dispatched generation task (mutates `p1`'s updated_at & version!)
        tasks = list((await db.scalars(select(TaskItem).where(TaskItem.run_id == run_id))).all())
        assert len(tasks) == 1
        await db.commit()
        gen_out = await execute_generation_task(task_id=tasks[0].id, models=models, storage=storage)
        assert gen_out["status"] == "completed"

        # Now revert the Run: BOTH p1 (even though generated!) and p2 must be cleanly deleted with 0 false conflicts!
        fresh_run = await db.get(AgentRun, run_id)
        assert fresh_run is not None
        rev = await revert_run_changeset(db=db, run=fresh_run)
        assert rev["skipped"] == []
        assert rev["reverted"] >= 3
        rem_nodes = list((await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == cvs.id))).all())
        assert rem_nodes == []

        # Assistant message metadata persisted `reverted: True` and `run.reverted` SSE emitted!
        asst_msg = await db.scalar(
            select(Message).where(Message.thread_id == thd_id, Message.sender_role == "assistant")
        )
        assert asst_msg is not None
        assert dict(asst_msg.metadata_json or {}).get("reverted") is True
        assert any(ev_type == "run.reverted" for ev_type, _ in events)

    await engine.dispose()


@pytest.mark.asyncio
async def test_agent_v9_dag_edge_sync_ordered_frames_local_b64_and_step_limit(tmp_path: Path, monkeypatch) -> None:
    """Verify v9 Agent Architecture & Multimodal Fidelity upgrades:
    1. Bidirectional `depends_on <-> CanvasEdge` alignment (connected nodes auto-populate `depends_on`;
       `depends_on` without edge auto-creates `CanvasEdge`).
    2. Deterministic edge-creation ordering in `fetch_upstream_nodes` (`first_last` frames never flip)
       + local `/static/storage/...` automatic `data:image/png;base64,...` encoding for cloud APIs.
    3. Aspect-ratio card sizing (`21:9` -> 378x200) + `auto_layout` external obstacle avoidance.
    4. Graceful `UsageLimitExceeded` completion (`status='completed'`, `error_code='step_limit_reached'`)
       + `reject_run_pending_generations` clean skip behavior.
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.orchestration.agent_runner import reject_run_pending_generations
    from app.orchestration.direct_runner import collect_upstream_context, fetch_upstream_nodes

    events: list[tuple[str, dict[str, Any]]] = []
    _patch_redis_for_agent_tests(monkeypatch, events)

    db_file = tmp_path / "v9_agent.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.agents.canvas_agent.get_session_factory", lambda: maker)

    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://localhost:8000/static/storage",
        )
    )
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
    models = get_registry_for_credentials(deepseek_api_key="sk-test", ark_api_key="")

    async with maker() as db:
        cvs = Canvas(title="v9 Upgrade Canvas")
        db.add(cvs)
        await db.flush()
        stored_png = await storage.put_bytes(
            png_bytes, object_key=f"canvas/{cvs.id}/frame_a.png", content_type="image/png"
        )
        thd = Thread(canvas_id=cvs.id, role="reception_desk", title="总台")
        db.add(thd)
        await db.flush()

        # Obstacle node outside group at (180, 180)
        obstacle = CanvasNode(
            canvas_id=cvs.id,
            node_type="text",
            title="外部固定节点",
            position_x=180.0,
            position_y=180.0,
            width=320.0,
            height=272.0,
            output={"text": "占位内容"},
        )
        db.add(obstacle)
        db.add(Message(thread_id=thd.id, sender_role="user", content="创建首尾帧视频工作流"))
        run = AgentRun(
            canvas_id=cvs.id,
            thread_id=thd.id,
            goal="创建首尾帧视频工作流",
            status="planning",
            state={"run_config": {"generation_mode": "smart", "budget_cny": 20.0}},
        )
        db.add(run)
        await db.commit()

        step_box = {"n": 0}

        def _dag_fn(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            step_box["n"] += 1
            if step_box["n"] == 1:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="canvas_ops",
                            args={
                                "ops": [
                                    {
                                        "op": "create_node",
                                        "ref": "f1",
                                        "node_type": "image",
                                        "title": "首帧图",
                                        "params": {"ratio": "21:9"},
                                    },
                                    {
                                        "op": "create_node",
                                        "ref": "f2",
                                        "node_type": "image",
                                        "title": "尾帧图",
                                        "params": {"ratio": "9:16"},
                                    },
                                    {
                                        "op": "create_node",
                                        "ref": "vid",
                                        "node_type": "video",
                                        "title": "主镜头",
                                        "params": {"video_mode": "first_last"},
                                    },
                                    {"op": "create_node", "ref": "aud", "node_type": "audio", "title": "旁白"},
                                    # Connect f1 -> vid FIRST, then f2 -> vid SECOND (without depends_on on vid)
                                    {"op": "connect", "source": "f1", "target": "vid"},
                                    {"op": "connect", "source": "f2", "target": "vid"},
                                    {"op": "auto_layout", "mode": "flow", "targets": ["f1", "f2", "vid"]},
                                ]
                            },
                            tool_call_id="tc_v9_ops",
                        )
                    ]
                )
            if step_box["n"] == 2:
                # Omit `depends_on` on `vid` (auto-inferred from f1->vid, f2->vid),
                # and pass `depends_on: ["vid"]` on `aud` (auto-creates CanvasEdge vid->aud).
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="generate",
                            args={
                                "items": [
                                    {"target": "f1", "prompt": "首帧画面"},
                                    {"target": "f2", "prompt": "尾帧画面"},
                                    {"target": "vid", "prompt": "镜头推进"},
                                    {"target": "aud", "prompt": "雨夜旁白", "depends_on": ["vid"]},
                                ]
                            },
                            tool_call_id="tc_v9_gen1",
                        )
                    ]
                )
            if step_box["n"] == 3:
                # Smart mode batch 2 -> triggers `waiting_approval`
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="canvas_ops",
                            args={
                                "ops": [
                                    {
                                        "op": "create_node",
                                        "ref": "extra",
                                        "node_type": "image",
                                        "title": "备选海报",
                                    }
                                ]
                            },
                            tool_call_id="tc_v9_extra",
                        ),
                        ToolCallPart(
                            tool_name="generate",
                            args={"items": [{"target": "extra", "prompt": "备选海报画面"}]},
                            tool_call_id="tc_v9_gen2",
                        ),
                    ]
                )
            return ModelResponse(parts=[TextPart(content="已完成编排。")])

        res1 = await run_canvas_agent_session(
            db=db,
            run=run,
            models=models,
            storage=storage,
            allow_sandbox=True,
            override_model=FunctionModel(_dag_fn),
        )
        assert res1["status"] == "waiting_approval", f"Unexpected res1: {res1}"

        all_nodes = list((await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == cvs.id))).all())
        by_title = {n.title: n for n in all_nodes}
        assert by_title["首帧图"].width == 378.0
        assert by_title["尾帧图"].height == 396.0

        # Verify `auto_layout` avoided overlapping `obstacle` at (180, 180, 320x272)!
        for t_name in ("首帧图", "尾帧图", "主镜头"):
            nd = by_title[t_name]
            overlap = not (
                nd.position_x + (nd.width or 280) <= obstacle.position_x
                or obstacle.position_x + (obstacle.width or 320) <= nd.position_x
                or nd.position_y + (nd.height or 260) <= obstacle.position_y
                or obstacle.position_y + (obstacle.height or 272) <= nd.position_y
            )
            assert not overlap, f"{t_name} overlapped external obstacle!"

        # Verify bidirectional DAG <-> Edge sync!
        all_tasks = list((await db.scalars(select(TaskItem).where(TaskItem.run_id == run.id))).all())
        task_by_title = {t.title: t for t in all_tasks}
        f1_tid = task_by_title["首帧图"].id
        f2_tid = task_by_title["尾帧图"].id
        vid_task = task_by_title["主镜头"]
        assert set(vid_task.depends_on) == {f1_tid, f2_tid}

        vid_to_aud_edge = await db.scalar(
            select(CanvasEdge).where(
                CanvasEdge.canvas_id == cvs.id,
                CanvasEdge.source_node_id == by_title["主镜头"].id,
                CanvasEdge.target_node_id == by_title["旁白"].id,
            )
        )
        assert vid_to_aud_edge is not None, "Expected `depends_on` to auto-create missing CanvasEdge!"

        # Verify deterministic upstream edge order & localhost -> data:image/png;base64 encoding!
        f1_nd = by_title["首帧图"]
        f1_nd.output = {"url": stored_png.public_url, "mime_type": "image/png"}
        flag_modified(f1_nd, "output")
        await db.commit()

        up_nodes = await fetch_upstream_nodes(db, cvs.id, by_title["主镜头"].id)
        assert [u.title for u in up_nodes] == ["首帧图", "尾帧图"]
        _, up_imgs, _, _ = await collect_upstream_context(db, cvs.id, by_title["主镜头"].id, storage=storage)
        assert len(up_imgs) == 1 and up_imgs[0].startswith("data:image/png;base64,")

        # Verify `reject_run_pending_generations` cleanly cancels `waiting_approval` batch & resets nodes to `idle`
        rejected = await reject_run_pending_generations(db=db, run=run)
        assert task_by_title["主镜头"].id in rejected
        await db.refresh(by_title["主镜头"])
        assert by_title["主镜头"].status == "idle"

        # Verify graceful `UsageLimitExceeded` completion (never a failed crash!)
        monkeypatch.setattr("app.orchestration.agent_runner.MAX_AGENT_STEPS", 2)
        run_lim = AgentRun(
            canvas_id=cvs.id,
            thread_id=thd.id,
            goal="多步测试上限",
            status="planning",
            state={"run_config": {"generation_mode": "auto"}},
        )
        db.add(run_lim)
        await db.commit()

        lim_idx = {"i": 0}

        def _infinite_skill_fn(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            lim_idx["i"] += 1
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="load_skill",
                        args={"name": "layout" if lim_idx["i"] % 2 else "storyboard"},
                        tool_call_id=f"tc_lim_{lim_idx['i']}",
                    )
                ]
            )

        res_lim = await run_canvas_agent_session(
            db=db,
            run=run_lim,
            models=models,
            storage=storage,
            allow_sandbox=True,
            override_model=FunctionModel(_infinite_skill_fn),
        )
        assert res_lim["status"] == "completed"
        assert res_lim.get("step_limit_reached") is True

    await engine.dispose()
