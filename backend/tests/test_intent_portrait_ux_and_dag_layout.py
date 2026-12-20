"""Regression tests for Intent Alignment, Portrait Compliance/BYOK Guard, DAG Auto-Layout & Approval UX."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.deps import AgentDeps
from app.agents.prompt import CANVAS_AGENT_SYSTEM_PROMPT
from app.agents.skills import SKILL_CARDS, SKILL_INDEX_LINES
from app.agents.tools.canvas_tools import SpecQuestionItem, canvas_ops, ui_action
from app.agents.tools.generation_tools import _build_sanitized_approval_plan_note, generate
from app.api.deps import cancel_agent_run_in_tx
from app.core.config import Settings
from app.core.crypto import encrypt_secret
from app.core.database import get_db
from app.core.redis import get_arq_pool
from app.core.security import create_access_token, hash_password
from app.evals.spec_registry import (
    _resolve_initial_changelog,
    build_current_agent_spec_snapshot,
    invalidate_spec_snapshot_cache,
    load_spec_changelog_entries,
)
from app.main import app
from app.models import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.thread import Message, Thread
from app.models.user import User
from app.orchestration.approvals import reject_run_pending_generations
from app.providers.registry import ModelRegistry
from app.providers.volcengine.client import translate_volcengine_error
from app.services.runtime_snapshot import build_canvas_runtime_snapshot
from app.storage.local import LocalStorageProvider


def _fake_ctx(deps: AgentDeps, tool_call_id: str = "tc_test_1") -> Any:
    return SimpleNamespace(deps=deps, tool_call_id=tool_call_id)


def test_prompt_skills_and_spec_changelog_v0004() -> None:
    assert "严禁擅自丢弃参考图去跑纯零图生图盲抽陌生人" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "生成的素材样貌变了/不像原图" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "未配置不可直接执行" in CANVAS_AGENT_SYSTEM_PROMPT
    assert len(canvas_ops.__doc__ or "") <= 2350

    assert "写实人像分场景锁脸合规" in SKILL_INDEX_LINES
    assert "场景 A · 从零原创虚拟角色拟入 Seedance" in SKILL_CARDS["image_edit"]
    assert "ReferenceAudioBindingMismatch" in SKILL_CARDS["audio_voice"]
    assert 'audio_clip(mode:"concat"' in SKILL_CARDS["audio_voice"]
    assert "勿弹重表单 `ask_specs` 逼用户必选" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "场景 B · 用户已上传/选中外部人物或萌娃图要求保样貌" in SKILL_CARDS["image_edit"]
    assert "用户锁定外部写实人像做视频时" in SKILL_CARDS["video_motion"]

    invalidate_spec_snapshot_cache()
    snap = build_current_agent_spec_snapshot(force_refresh=True)
    entries = load_spec_changelog_entries()
    entry_tags = [e["tag"] for e in entries]
    assert "v0004-intent-portrait-ux-and-dag-layout" in entry_tags
    assert "v0005-domestic-models-4p-18s-and-multibrain" in entry_tags
    assert entries[-1]["tag"] == "v0006-director-art-omnimedia-knowledge-engine"
    assert entries[-1]["match_latest_if_unmatched"] is True
    md_v4, src_v4 = _resolve_initial_changelog(
        spec_hash=snap["spec_hash"],
        git_commit=None,
        version_tag="v0004-intent-portrait-ux-and-dag-layout",
        diff_summary={"is_initial": False, "changed_components": []},
        existing_changelogs=set(),
    )
    assert src_v4 == "git_yaml"
    assert "DAG" in md_v4
    md_v5, src_v5 = _resolve_initial_changelog(
        spec_hash=snap["spec_hash"],
        git_commit=None,
        version_tag="v0005-domestic-models-4p-18s-and-multibrain",
        diff_summary={"is_initial": False, "changed_components": []},
        existing_changelogs=set(),
    )
    assert src_v5 == "git_yaml"
    assert "四大国产厂商" in md_v5
    md, src = _resolve_initial_changelog(
        spec_hash=snap["spec_hash"],
        git_commit=None,
        version_tag="v0006",
        diff_summary={"is_initial": False, "changed_components": []},
        existing_changelogs=set(),
    )
    assert src == "git_yaml"
    assert "双维正交考据级知识底座" in md


@pytest.mark.asyncio
async def test_smart_mode_explicit_unconfigured_provider_guard_and_plan_note(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'key_guard.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            user = User(
                id="usr_ark_only",
                username="ark_only",
                nickname="ArkOnly",
                email="ark_only@example.com",
                password_hash=hash_password("Pass1234!"),
            )
            canvas = Canvas(id="cvs_kg", user_id=user.id, title="Key Guard Canvas")
            thread = Thread(id="thd_kg", canvas_id=canvas.id, role="reception_desk", title="主对话")
            run = AgentRun(
                id="run_kg",
                canvas_id=canvas.id,
                thread_id=thread.id,
                status="running",
                goal="生成视频",
                state={},
            )
            db.add_all([user, canvas, thread, run])
            await db.commit()

            # Ark key is configured, but DashScope key/endpoint are absent
            ark_only_reg = ModelRegistry(
                Settings(
                    deepseek_api_key="sk-ds",
                    volcengine_ark_api_key="ark-valid",
                    dashscope_api_key="",
                    dashscope_base_url="",
                )
            )
            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ark_only_reg,
                storage=LocalStorageProvider(
                    Settings(storage_local_root=str(tmp_path / "media"))
                ),
                run_id=run.id,
                thread_id=thread.id,
                requester_user_id=user.id,
                generation_mode="smart",
                allow_sandbox=False,
            )

            # 1) create_node with explicit unconfigured `dashscope:happywan` warns immediately
            op_out = await canvas_ops(
                _fake_ctx(deps, "tc_ops_1"),
                [
                    {
                        "op": "create_node",
                        "ref": "v_hw",
                        "node_type": "video",
                        "title": "HappyWan正片",
                        "model": "dashscope:happywan",
                        "prompt": "小宝宝开心拍手笑",
                    },
                    {
                        "op": "create_node",
                        "ref": "v_auto",
                        "node_type": "video",
                        "title": "自动选模正片",
                        "prompt": "小宝宝开心拍手笑",
                    },
                ],
            )
            assert "未配置阿里云百炼 API Key" in op_out

            # 2) generate() in `smart` mode with explicit unconfigured DashScope fast-fails
            hw_nid = deps.aliases.resolve("v_hw")
            assert hw_nid is not None
            gen_fail = await generate(
                _fake_ctx(deps, "tc_gen_hw"),
                [{"target": "v_hw", "model": "dashscope:happywan", "prompt": "小宝宝开心拍手笑"}],
            )
            assert "无法派发生成（缺少密钥）" in gen_fail
            assert "百炼" in gen_fail
            assert deps.suspend_reason is None
            assert deps.waiting_approval_task_ids == []

            # 3) DashScope key WITHOUT endpoint is also blocked when explicitly requested
            ds_no_ep_reg = ModelRegistry(
                Settings(
                    deepseek_api_key="sk-ds",
                    volcengine_ark_api_key="ark-valid",
                    dashscope_api_key="ds-key-only",
                    dashscope_base_url="",
                )
            )
            deps.models = ds_no_ep_reg
            gen_fail_ep = await generate(
                _fake_ctx(deps, "tc_gen_hw_ep"),
                [{"target": "v_hw", "model": "dashscope:happywan", "prompt": "小宝宝开心拍手笑"}],
            )
            assert "无法派发生成（缺少密钥）" in gen_fail_ep
            assert "业务空间" in gen_fail_ep

            # 4) Auto-selected Ark model parks cleanly in `waiting_approval` and sanitizes `plan_note`
            auto_alias = deps.aliases.alias_of(deps.aliases.resolve("v_auto") or "")
            gen_ok = await generate(
                _fake_ctx(deps, "tc_gen_ark"),
                [{"target": "v_auto"}],
                plan_note=f"已准备好 {auto_alias} 与 canvas_ops 连线，确认后开始生成。",
            )
            assert "生成前确认" in gen_ok
            assert deps.suspend_reason == "waiting_approval"
            assert auto_alias not in deps.approval_plan_note
            assert "canvas_ops" not in deps.approval_plan_note
            assert "自动选模正片" in deps.approval_plan_note
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_character_card_visible_reference_auto_edges_and_atomic_rejection_rollback(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'char_edges.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            user = User(
                id="usr_cc",
                username="cc_user",
                nickname="CCUser",
                email="cc@example.com",
                password_hash=hash_password("Pass1234!"),
            )
            p1 = CanvasNode(
                id="nod_photo1",
                canvas_id="cvs_cc",
                node_type="image",
                title="萌娃原图1",
                status="done",
                execution_mode="manual",
                position_x=300.0,
                position_y=160.0,
                config={},
                output={"url": "https://cdn.example.com/baby1.png"},
            )
            p2 = CanvasNode(
                id="nod_photo2",
                canvas_id="cvs_cc",
                node_type="image",
                title="萌娃原图2",
                status="done",
                execution_mode="manual",
                position_x=620.0,
                position_y=160.0,
                config={},
                output={"url": "https://cdn.example.com/baby2.png"},
            )
            kf_no_edge = CanvasNode(
                id="nod_kf_a",
                canvas_id="cvs_cc",
                node_type="image",
                title="关键帧A-鼓腮生气",
                status="idle",
                execution_mode="agent",
                position_x=1000.0,
                position_y=160.0,
                config={"model": "volcengine:doubao-seedream-5-5-261028"},
                output={},
            )
            kf_with_edge = CanvasNode(
                id="nod_kf_b",
                canvas_id="cvs_cc",
                node_type="image",
                title="关键帧B-已有手动连线",
                status="idle",
                execution_mode="agent",
                position_x=1000.0,
                position_y=480.0,
                config={"model": "volcengine:doubao-seedream-5-5-261028"},
                output={},
            )
            manual_edge = CanvasEdge(
                id="edg_manual_1",
                canvas_id="cvs_cc",
                source_node_id=p1.id,
                target_node_id=kf_with_edge.id,
                edge_meta={"slot": "reference"},
            )
            char_card = {
                "id": "chr_gugugaga",
                "name": "咕咕嘎嘎",
                "source_node_ids": [p1.id, p2.id],
                "reference_image_urls": [
                    "https://cdn.example.com/baby1.png",
                    "https://cdn.example.com/baby2.png",
                ],
            }
            canvas = Canvas(
                id="cvs_cc",
                user_id=user.id,
                title="咕咕嘎嘎",
                settings={"character_cards": [char_card]},
            )
            thread = Thread(id="thd_cc", canvas_id=canvas.id, role="reception_desk", title="主对话")
            run = AgentRun(
                id="run_cc",
                canvas_id=canvas.id,
                thread_id=thread.id,
                status="running",
                goal="出关键帧",
                state={},
            )
            db.add_all([user, canvas, thread, run, p1, p2, kf_no_edge, kf_with_edge, manual_edge])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(
                    Settings(deepseek_api_key="sk-ds", volcengine_ark_api_key="ark-ok")
                ),
                storage=LocalStorageProvider(
                    Settings(storage_local_root=str(tmp_path / "media"))
                ),
                run_id=run.id,
                thread_id=thread.id,
                requester_user_id=user.id,
                generation_mode="smart",
                character_cards=[char_card],
            )
            for nd in (p1, p2, kf_no_edge, kf_with_edge):
                deps.aliases.register_node(nd)

            out = await generate(
                _fake_ctx(deps, "tc_char_gen"),
                [
                    {
                        "target": deps.aliases.alias_of(kf_no_edge.id),
                        "prompt": "@咕咕嘎嘎 鼓着腮帮子皱眉小生气，9:16竖屏特写",
                    },
                    {
                        "target": deps.aliases.alias_of(kf_with_edge.id),
                        "prompt": "@咕咕嘎嘎 破功大笑，9:16竖屏特写",
                    },
                ],
            )
            assert "生成前确认" in out
            assert deps.suspend_reason == "waiting_approval"

            edges_now = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(CanvasEdge.canvas_id == canvas.id)
                    )
                ).all()
            )
            edges_for_a = [e for e in edges_now if e.target_node_id == kf_no_edge.id]
            edges_for_b = [e for e in edges_now if e.target_node_id == kf_with_edge.id]
            # kf_no_edge automatically got 2 visible reference edges (p1, p2); kf_with_edge kept its 1 manual edge!
            assert {e.source_node_id for e in edges_for_a} == {p1.id, p2.id}
            assert all((e.edge_meta or {}).get("slot") == "reference" for e in edges_for_a)
            assert [e.id for e in edges_for_b] == [manual_edge.id]

            # Persist run as waiting_approval and reject approval -> auto-created edges roll back cleanly!
            run.status = "waiting_approval"
            run.state = {
                "changeset": deps.changeset,
                "waiting_approval_task_ids": deps.waiting_approval_task_ids,
                "approval_plan_note": deps.approval_plan_note,
            }
            await db.commit()

            rejected = await reject_run_pending_generations(
                db=db, run=run, requester_user_id=user.id
            )
            assert len(rejected) == 2

            edges_after = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(CanvasEdge.canvas_id == canvas.id)
                    )
                ).all()
            )
            assert [e.id for e in edges_after] == [manual_edge.id]
            await db.refresh(run)
            assert (run.state or {}).get("approval_plan_note") == ""
    finally:
        await engine.dispose()
        
        
@pytest.mark.asyncio
async def test_three_layer_dag_spatial_layout_and_user_node_protection(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dag_layout.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            user = User(
                id="usr_lay",
                username="lay_user",
                nickname="LayUser",
                email="lay@example.com",
                password_hash=hash_password("Pass1234!"),
            )
            canvas = Canvas(id="cvs_lay", user_id=user.id, title="Layout Test")
            photos = [
                CanvasNode(
                    id=f"nod_p{i}",
                    canvas_id=canvas.id,
                    node_type="image",
                    title=f"原图{i}",
                    status="done",
                    execution_mode="manual",
                    position_x=315.0 + (i - 1) * 344.0,
                    position_y=159.0,
                    width=272.0,
                    height=255.0,
                    config={},
                    output={"url": f"https://cdn.example.com/p{i}.png"},
                )
                for i in range(1, 5)
            ]
            manual_left_video = CanvasNode(
                id="nod_manual_vid",
                canvas_id=canvas.id,
                node_type="video",
                title="用户手摆空视频",
                status="idle",
                execution_mode="manual",
                position_x=120.0,
                position_y=920.0,
                width=320.0,
                height=260.0,
                config={},
                output={},
            )
            db.add_all([user, canvas, *photos, manual_left_video])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
                storage=LocalStorageProvider(
                    Settings(storage_local_root=str(tmp_path / "media"))
                ),
                requester_user_id=user.id,
                selected_node_ids=[p.id for p in photos],
                viewport_rect={"x": 100.0, "y": 80.0, "w": 1600.0, "h": 950.0},
                allow_sandbox=True,
            )
            for nd in [*photos, manual_left_video]:
                deps.aliases.register_node(nd)

            # Deliberately create `vid` BEFORE `kf1` and `kf2`, then connect everything!
            await canvas_ops(
                _fake_ctx(deps, "tc_ops_lay"),
                [
                    {
                        "op": "create_node",
                        "ref": "script",
                        "node_type": "text",
                        "title": "6秒短视频脚本",
                        "text": "阶段一：鼓腮生气；阶段二：破功大笑。",
                    },
                    {
                        "op": "create_node",
                        "ref": "vid",
                        "node_type": "video",
                        "title": "6秒正片",
                        "params": {"ratio": "9:16", "video_mode": "first_last"},
                    },
                    {
                        "op": "create_node",
                        "ref": "kf1",
                        "node_type": "image",
                        "title": "关键帧A",
                        "params": {"ratio": "9:16"},
                    },
                    {
                        "op": "create_node",
                        "ref": "kf2",
                        "node_type": "image",
                        "title": "关键帧B",
                        "params": {"ratio": "9:16"},
                    },
                    *[
                        {
                            "op": "connect",
                            "source": deps.aliases.alias_of(p.id),
                            "target": "kf1",
                            "slot": "reference",
                        }
                        for p in photos
                    ],
                    *[
                        {
                            "op": "connect",
                            "source": deps.aliases.alias_of(p.id),
                            "target": "kf2",
                            "slot": "reference",
                        }
                        for p in photos
                    ],
                    {"op": "connect", "source": "kf1", "target": "vid", "slot": "first_frame"},
                    {"op": "connect", "source": "kf2", "target": "vid", "slot": "last_frame"},
                    {
                        "op": "connect",
                        "source": "kf1",
                        "target": deps.aliases.alias_of(manual_left_video.id),
                        "slot": "first_frame",
                    },
                ],
            )

            script_nd = await db.get(CanvasNode, deps.aliases.resolve("script"))
            kf1_nd = await db.get(CanvasNode, deps.aliases.resolve("kf1"))
            kf2_nd = await db.get(CanvasNode, deps.aliases.resolve("kf2"))
            vid_nd = await db.get(CanvasNode, deps.aliases.resolve("vid"))
            manual_nd = await db.get(CanvasNode, manual_left_video.id)
            assert script_nd and kf1_nd and kf2_nd and vid_nd and manual_nd

            max_photo_right = max(p.position_x + (p.width or 272.0) for p in photos)
            # 1) Independent script text lands directly below Photo 1 left-aligned, NOT far right!
            assert script_nd.position_x == pytest.approx(315.0, abs=1.0)
            assert script_nd.position_y > 159.0 + 255.0

            # 2) Sibling keyframes share the exact same X column to the right of all 4 photos
            assert kf1_nd.position_x > max_photo_right
            assert kf1_nd.position_x == pytest.approx(kf2_nd.position_x, abs=1.0)
            assert abs(kf2_nd.position_y - kf1_nd.position_y) > 200.0

            # 3) Downstream Agent video node is strictly to the right of its upstream keyframes (no inversion!)
            max_kf_right = max(
                kf1_nd.position_x + (kf1_nd.width or 260.0),
                kf2_nd.position_x + (kf2_nd.width or 260.0),
            )
            assert vid_nd.position_x > max_kf_right

            # 4) User's manually positioned `idle` video node was NOT moved!
            assert manual_nd.position_x == pytest.approx(120.0, abs=0.1)
            assert manual_nd.position_y == pytest.approx(920.0, abs=0.1)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_approval_replaced_divider_ordering_superseded_flag_and_ui_dedupe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approval_rep.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with maker() as s:
            yield s

    class _FakeArqPool:
        def __init__(self) -> None:
            self.jobs: list[tuple[Any, ...]] = []

        async def enqueue_job(self, *args: Any, **kwargs: Any) -> None:
            self.jobs.append((args, kwargs))

    fake_pool = _FakeArqPool()

    async def _fake_get_arq_pool() -> _FakeArqPool:
        return fake_pool

    import app.api.v1.runs as runs_mod

    monkeypatch.setattr(runs_mod, "get_arq_pool", _fake_get_arq_pool)
    _ = get_arq_pool
    app.dependency_overrides[get_db] = _override_get_db

    try:
        async with maker() as db:
            user = User(
                id="usr_ar",
                username="ar_user",
                nickname="ARUser",
                email="ar@example.com",
                password_hash=hash_password("Pass1234!"),
                provider_credentials={
                    "deepseek_api_key": encrypt_secret("sk-ds-real"),
                    "volcengine_ark_api_key": encrypt_secret("ark-real"),
                },
            )
            canvas = Canvas(id="cvs_ar", user_id=user.id, title="Approval Replaced Canvas")
            thread = Thread(id="thd_ar", canvas_id=canvas.id, role="reception_desk", title="主对话")
            nd = CanvasNode(
                id="nod_ar_1",
                canvas_id=canvas.id,
                node_type="image",
                title="关键帧A",
                status="needs_review",
                execution_mode="agent",
                position_x=300.0,
                position_y=200.0,
                config={"prompt": "old"},
                output={},
            )
            first_msg = Message(
                id="msg_first_u",
                thread_id=thread.id,
                sender_role="user",
                content="第一句请求",
                created_at=datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC),
            )
            run = AgentRun(
                id="run_ar_1",
                canvas_id=canvas.id,
                thread_id=thread.id,
                status="waiting_approval",
                goal="第一句请求",
                state={
                    "run_config": {"requester_user_id": user.id},
                    "waiting_approval_task_ids": ["tsk_unapproved_1"],
                    "approval_plan_note": "已备好「脚本」与 4 条参考线，待确认生成「关键帧A」。",
                },
            )
            task = TaskItem(
                id="tsk_unapproved_1",
                run_id=run.id,
                canvas_id=canvas.id,
                target_node_id=nd.id,
                title="关键帧A",
                instruction="old",
                assigned_agent="image_agent",
                status="pending",
                progress=0,
                result_payload={"awaiting_approval": True, "estimated_cny": 0.16},
            )
            db.add_all([user, canvas, thread, nd, first_msg, run, task])
            await db.commit()

            # Verify snapshot exposes `approval_plan_note` while `waiting_approval`
            snap_before = await build_canvas_runtime_snapshot(
                db, canvas, current_user_id=user.id
            )
            assert snap_before["active_run"] is not None
            assert "已备好「脚本」" in snap_before["active_run"]["approval_plan_note"]

            # Also verify `ui_action` deduplicates `suggest_replies` when `ask_specs` is active
            deps_ui = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
                storage=LocalStorageProvider(
                    Settings(storage_local_root=str(tmp_path / "media"))
                ),
                run_id=run.id,
                thread_id=thread.id,
                requester_user_id=user.id,
            )
            await ui_action(
                _fake_ctx(deps_ui, "tc_sug_1"),
                kind="suggest_replies",
                options=["选A", "选B"],
            )
            assert deps_ui.suggestions == ["选A", "选B"]
            await ui_action(
                _fake_ctx(deps_ui, "tc_spec_1"),
                kind="ask_specs",
                questions=[
                    SpecQuestionItem(
                        id="route",
                        header="制作路线",
                        question="请选择制作路线",
                        options=[{"label": "路线A (推荐)", "description": "锁脸I2I+时间轴成片"}],
                    )
                ],
            )
            assert deps_ui.suggestions == []
            dup_res = await ui_action(
                _fake_ctx(deps_ui, "tc_sug_2"),
                kind="suggest_replies",
                options=["再来选A"],
            )
            assert "无需重复附加" in dup_res
            assert deps_ui.suggestions == []

        token = create_access_token("usr_ar")
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                "/api/v1/canvases/cvs_ar/runs",
                headers={"Authorization": f"Bearer {token}"},
                json={"thread_id": "thd_ar", "message": "你生成的素材样貌都变了，要连参考线！"},
            )
            assert resp.status_code in (200, 202)
            body = resp.json()
            assert body["status"] == "running"
            assert body["run_id"] == "run_ar_1"

        async with maker() as db:
            cvs_after = await db.get(Canvas, "cvs_ar")
            assert cvs_after is not None
            snap_after = await build_canvas_runtime_snapshot(
                db, cvs_after, current_user_id="usr_ar"
            )
            msgs = snap_after["messages_by_thread"]["thd_ar"]
            assert [m["sender_role"] for m in msgs] == ["user", "system_stopped", "user"]
            assert "已取消上一版 1 项待确认生成" in msgs[1]["content"]
            assert msgs[1]["created_at"] < msgs[2]["created_at"]

            cancelled_t = next(t for t in snap_after["tasks"] if t["id"] == "tsk_unapproved_1")
            assert cancelled_t["status"] == "cancelled"
            assert cancelled_t["superseded_unapproved"] is True
            assert cancelled_t["awaiting_approval"] is False

            refreshed_run = await db.get(AgentRun, "run_ar_1")
            assert refreshed_run is not None
            assert (refreshed_run.state or {}).get("approval_plan_note") == ""
            assert (refreshed_run.state or {}).get("partial_text", "") == ""
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


def test_plan_note_sanitizer_preserves_english_words_and_strips_cjk_adjacent_ids(
    tmp_path: Path,
) -> None:
    deps = AgentDeps(
        canvas_id="cvs_san",
        db=SimpleNamespace(),  # type: ignore[arg-type]
        models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
        storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "m"))),
    )
    reg_node = CanvasNode(
        id="nod_reg_hero",
        canvas_id="cvs_san",
        node_type="image",
        title="主角定妆照",
    )
    reg_alias = deps.aliases.register_node(reg_node)
    raw_note = (
        f"已备好{reg_alias}与n4x9a、nod_abc-1234连线(canvas_ops)【generate】，"
        "采用 green neon night group node 风格且 regenerated inspection 正常。"
    )
    cleaned = _build_sanitized_approval_plan_note(deps, raw_note, [])
    assert "[主角定妆照]" in cleaned
    assert "n4x9a" not in cleaned
    assert "nod_abc-1234" not in cleaned
    assert "canvas_ops" not in cleaned
    assert "()" not in cleaned
    assert "【】" not in cleaned
    for word in ("green", "neon", "night", "group", "node", "regenerated", "inspection"):
        assert word in cleaned


@pytest.mark.asyncio
async def test_step1b_skips_layer_decomp_avoids_same_batch_cycle_and_persists_char_ids(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'step1b_guards.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            user = User(
                id="usr_s1b",
                username="s1b_user",
                nickname="S1B",
                email="s1b@example.com",
                password_hash=hash_password("Pass1234!"),
            )
            c1_a = CanvasNode(
                id="nod_c1_a",
                canvas_id="cvs_s1b",
                node_type="image",
                title="角色A图1",
                status="done",
                execution_mode="manual",
                config={},
                output={"url": "https://cdn.example.com/c1a.png"},
            )
            c1_b = CanvasNode(
                id="nod_c1_b",
                canvas_id="cvs_s1b",
                node_type="image",
                title="角色A图2",
                status="done",
                execution_mode="manual",
                config={},
                output={"url": "https://cdn.example.com/c1b.png"},
            )
            c2_a = CanvasNode(
                id="nod_c2_a",
                canvas_id="cvs_s1b",
                node_type="image",
                title="角色B图1",
                status="done",
                execution_mode="manual",
                config={},
                output={"url": "https://cdn.example.com/c2a.png"},
            )
            decomp_nd = CanvasNode(
                id="nod_decomp",
                canvas_id="cvs_s1b",
                node_type="image",
                title="待拆层成品图",
                status="done",
                execution_mode="agent",
                config={"model": "volcengine:doubao-seedream-5-5-261028"},
                output={"url": "https://cdn.example.com/composite.png"},
            )
            duo_nd = CanvasNode(
                id="nod_duo",
                canvas_id="cvs_s1b",
                node_type="image",
                title="双人同框镜头",
                status="idle",
                execution_mode="agent",
                config={"model": "volcengine:doubao-seedream-5-5-261028"},
                output={},
            )
            # Deliberately wire ONLY c1_a (not c1_b) to duo_nd; c2_a is unwired and should auto-connect!
            manual_c1_edge = CanvasEdge(
                id="edg_duo_c1a",
                canvas_id="cvs_s1b",
                source_node_id=c1_a.id,
                target_node_id=duo_nd.id,
                edge_meta={"slot": "reference"},
            )
            card_a = {
                "id": "chr_a",
                "name": "小雨",
                "source_node_ids": [c1_a.id, c1_b.id],
                "reference_image_urls": [
                    "https://cdn.example.com/c1a.png",
                    "https://cdn.example.com/c1b.png",
                ],
            }
            card_b = {
                "id": "chr_b",
                "name": "阿泽",
                "source_node_ids": [c2_a.id],
                "reference_image_urls": ["https://cdn.example.com/c2a.png"],
            }
            canvas = Canvas(
                id="cvs_s1b",
                user_id=user.id,
                title="Step1b测试",
                settings={"character_cards": [card_a, card_b]},
            )
            thread = Thread(id="thd_s1b", canvas_id=canvas.id, role="reception_desk", title="主对话")
            run = AgentRun(
                id="run_s1b",
                canvas_id=canvas.id,
                thread_id=thread.id,
                status="running",
                goal="测试",
                state={},
            )
            db.add_all(
                [user, canvas, thread, run, c1_a, c1_b, c2_a, decomp_nd, duo_nd, manual_c1_edge]
            )
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(
                    Settings(deepseek_api_key="sk-ds", volcengine_ark_api_key="ark-ok")
                ),
                storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "m"))),
                run_id=run.id,
                thread_id=thread.id,
                requester_user_id=user.id,
                generation_mode="smart",
                character_cards=[card_a, card_b],
            )
            for nd in (c1_a, c1_b, c2_a, decomp_nd, duo_nd):
                deps.aliases.register_node(nd)

            # 1) Regenerating both c1_a & c1_b together + layer_decomposition + dual-character shot
            out = await generate(
                _fake_ctx(deps, "tc_s1b_1"),
                [
                    {
                        "target": deps.aliases.alias_of(c1_a.id),
                        "prompt": "@小雨 正面定妆重绘",
                    },
                    {
                        "target": deps.aliases.alias_of(c1_b.id),
                        "prompt": "@小雨 侧面定妆重绘",
                    },
                    {
                        "target": deps.aliases.alias_of(decomp_nd.id),
                        "prompt": "@小雨 图层拆解",
                        "params": {"layer_decomposition": True},
                    },
                    {
                        "target": deps.aliases.alias_of(duo_nd.id),
                        "prompt": "@小雨 与 @阿泽 并肩看海",
                        "character_ids": ["chr_a", "chr_b"],
                    },
                ],
                plan_note="第一批画面准备完毕",
            )
            assert "生成前确认" in out
            assert "循环依赖" not in out

            all_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(CanvasEdge.canvas_id == canvas.id)
                    )
                ).all()
            )
            # layer_decomposition node MUST have ZERO incoming character edges!
            assert [e for e in all_edges if e.target_node_id == decomp_nd.id] == []
            # c1_a and c1_b were both in the current batch, so neither wired to the other!
            assert [e for e in all_edges if e.target_node_id in (c1_a.id, c1_b.id)] == []
            # duo_nd kept manual c1_a (without forcing c1_b!) and auto-wired c2_a!
            duo_srcs = {e.source_node_id for e in all_edges if e.target_node_id == duo_nd.id}
            assert duo_srcs == {c1_a.id, c2_a.id}
            # duo_nd persisted `_explicit_character_ids` on `config.params`!
            await db.refresh(duo_nd)
            assert (duo_nd.config or {}).get("params", {}).get("_explicit_character_ids") == [
                "chr_a",
                "chr_b",
            ]

            # Manual Stop (`cancel_agent_run_in_tx`) cleans `approval_plan_note` & auto-created edges!
            run.status = "waiting_approval"
            run.state = {
                "changeset": deps.changeset,
                "waiting_approval_task_ids": deps.waiting_approval_task_ids,
                "approval_plan_note": deps.approval_plan_note,
            }
            await db.commit()

            stop_events = await cancel_agent_run_in_tx(db, run)
            await db.commit()
            assert (run.state or {}).get("approval_plan_note") == ""
            assert any(ev.type == "canvas.remove" for ev in stop_events)
            rem_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(CanvasEdge.canvas_id == canvas.id)
                    )
                ).all()
            )
            assert [e.id for e in rem_edges] == [manual_c1_edge.id]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_group_boundary_portrait_pair_strip_and_cross_modality_model_source_guard(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'grp_and_ms.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            user = User(
                id="usr_gms",
                username="gms_user",
                nickname="GMS",
                email="gms@example.com",
                password_hash=hash_password("Pass1234!"),
            )
            # Two side-by-side 9:16 portrait photos (x=100 and x=376, y=120, w=220, h=396)
            p_left = CanvasNode(
                id="nod_p_left",
                canvas_id="cvs_gms",
                node_type="image",
                title="竖版人像1",
                status="done",
                execution_mode="manual",
                position_x=100.0,
                position_y=120.0,
                width=220.0,
                height=396.0,
                config={"params": {"ratio": "9:16"}},
                output={"url": "https://cdn.example.com/pl.png"},
            )
            p_right = CanvasNode(
                id="nod_p_right",
                canvas_id="cvs_gms",
                node_type="image",
                title="竖版人像2",
                status="done",
                execution_mode="manual",
                position_x=376.0,
                position_y=120.0,
                width=220.0,
                height=396.0,
                config={"params": {"ratio": "9:16"}},
                output={"url": "https://cdn.example.com/pr.png"},
            )
            # Group containing an in-group node at x=100..420, plus an external reference far right at x=1600
            in_grp_kf = CanvasNode(
                id="nod_ingrp_kf",
                canvas_id="cvs_gms",
                node_type="image",
                title="组内分镜",
                status="idle",
                execution_mode="agent",
                position_x=120.0,
                position_y=900.0,
                width=320.0,
                height=240.0,
                config={},
                output={},
            )
            grp = CanvasNode(
                id="nod_grp_1",
                canvas_id="cvs_gms",
                node_type="text",
                title="第一场分组",
                status="done",
                execution_mode="agent",
                position_x=80.0,
                position_y=840.0,
                width=420.0,
                height=340.0,
                config={"is_group": True, "member_node_ids": [in_grp_kf.id]},
                output={},
            )
            ext_ref = CanvasNode(
                id="nod_ext_ref",
                canvas_id="cvs_gms",
                node_type="image",
                title="外部右侧参考图",
                status="done",
                execution_mode="manual",
                position_x=1600.0,
                position_y=900.0,
                width=260.0,
                height=260.0,
                config={},
                output={"url": "https://cdn.example.com/ext.png"},
            )
            manual_aud = CanvasNode(
                id="nod_manual_aud",
                canvas_id="cvs_gms",
                node_type="audio",
                title="手动音频节点",
                status="idle",
                execution_mode="manual",
                position_x=120.0,
                position_y=1400.0,
                config={},
                output={},
            )
            canvas = Canvas(id="cvs_gms", user_id=user.id, title="边界测试", settings={})
            thread = Thread(id="thd_gms", canvas_id=canvas.id, role="reception_desk", title="主对话")
            run = AgentRun(
                id="run_gms",
                canvas_id=canvas.id,
                thread_id=thread.id,
                status="running",
                goal="测试",
                state={},
            )
            db.add_all(
                [user, canvas, thread, run, p_left, p_right, in_grp_kf, grp, ext_ref, manual_aud]
            )
            await db.commit()

            # DashScope-only user (has HappyWan video key, NO Ark key and NO Volcano Speech key)
            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(
                    Settings(
                        deepseek_api_key="sk-ds",
                        volcengine_ark_api_key="",
                        volcengine_speech_api_key="",
                        volcengine_speech_app_id="",
                        volcengine_speech_access_token="",
                        dashscope_api_key="sk-dash",
                        dashscope_base_url="https://dashscope.aliyuncs.com/api/v1",
                    )
                ),
                storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "m"))),
                run_id=run.id,
                thread_id=thread.id,
                requester_user_id=user.id,
                generation_mode="smart",
                allow_sandbox=False,
                selected_node_ids=[p_left.id, p_right.id],
            )
            for nd in (p_left, p_right, in_grp_kf, grp, ext_ref, manual_aud):
                deps.aliases.register_node(nd)

            ops_out = await canvas_ops(
                _fake_ctx(deps, "tc_gms_ops"),
                [
                    # 1) 2x 9:16 portrait selection -> script text node lands BELOW portraits!
                    {"op": "create_node", "ref": "sc", "node_type": "text", "title": "脚本", "text": "正文"},
                    # 2) External right-hand ref connected into in-group node MUST NOT drag in_grp_kf out!
                    {
                        "op": "connect",
                        "source": deps.aliases.alias_of(ext_ref.id),
                        "target": deps.aliases.alias_of(in_grp_kf.id),
                        "slot": "reference",
                    },
                    # 3) Video node connected from BOTH in_grp_kf (in group) AND ext_ref (outside group)
                    #    MUST NOT auto-enroll into grp!
                    {"op": "create_node", "ref": "v_mix", "node_type": "video", "title": "跨组视频"},
                    {
                        "op": "connect",
                        "source": deps.aliases.alias_of(in_grp_kf.id),
                        "target": "v_mix",
                        "slot": "first_frame",
                    },
                    {
                        "op": "connect",
                        "source": deps.aliases.alias_of(ext_ref.id),
                        "target": "v_mix",
                        "slot": "reference",
                    },
                    # 4) Agent explicitly updates manual_aud to unconfigured Ark Audio 1.5 (`model_source="agent"`)
                    {
                        "op": "update_node",
                        "target": deps.aliases.alias_of(manual_aud.id),
                        "model": "volcengine:doubao-seed-audio-1-5-261128",
                        "prompt": "旁白配音",
                    },
                ],
            )
            assert "已创建 text 节点" in ops_out

            sc_nd = await db.get(CanvasNode, deps.aliases.resolve("sc"))
            vmix_nd = await db.get(CanvasNode, deps.aliases.resolve("v_mix"))
            await db.refresh(in_grp_kf)
            await db.refresh(grp)
            await db.refresh(manual_aud)
            assert sc_nd is not None and vmix_nd is not None
            # Script text placed below the 2 portrait cards (120 + 396 = 516)
            assert sc_nd.position_y >= 516.0
            # in_grp_kf stayed inside grp without getting dragged to x > 1600!
            assert in_grp_kf.position_x < 600.0
            assert grp.width < 800.0
            # v_mix has mixed-group upstreams, so it was NOT auto-enrolled into grp!
            assert vmix_nd.id not in (grp.config or {}).get("member_node_ids", [])
            # Explicit `update_node` stamped `model_source == "agent"` on manual_aud
            assert (manual_aud.config or {}).get("model_source") == "agent"

            # Cross-modality batch `[v_mix (HappyWan, configured), manual_aud (explicit seed-audio-1.0, unconfigured)]`
            # MUST fast-fail because Agent explicitly requested unconfigured `volcengine:seed-audio-1.0`!
            cross_fail = await generate(
                _fake_ctx(deps, "tc_gms_gen_fail"),
                [
                    {"target": "v_mix", "prompt": "测试视频"},
                    {"target": deps.aliases.alias_of(manual_aud.id)},
                ],
            )
            assert "无法派发生成（缺少密钥）" in cross_fail

            # Conversely, an auto-selected (`model_source == "auto"`) mixed `[v_mix, auto_aud]` batch
            # STILL enters `waiting_approval` so the user can uncheck audio and approve video!
            await canvas_ops(
                _fake_ctx(deps, "tc_gms_auto_aud"),
                [
                    {
                        "op": "create_node",
                        "ref": "auto_aud",
                        "node_type": "audio",
                        "title": "自动配音",
                        "prompt": "环境音",
                    }
                ],
            )
            mixed_auto_ok = await generate(
                _fake_ctx(deps, "tc_gms_gen_auto_ok"),
                [
                    {"target": "v_mix", "prompt": "测试视频"},
                    {"target": "auto_aud"},
                ],
            )
            assert "生成前确认" in mixed_auto_ok
            assert deps.suspend_reason == "waiting_approval"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_audio_clip_concat_and_seed_audio_binding_mismatch_translation(
    tmp_path: Path,
) -> None:
    import io
    import wave

    translated = translate_volcengine_error(
        RuntimeError(
            'HTTP 400 InvalidParameter.ReferenceAudioBindingMismatch: '
            'The prompt does not refer to all of the uploaded reference audio.'
        ),
        model_id="doubao-seed-audio-1-5-261128",
    )
    assert translated is not None
    assert "ReferenceAudioBindingMismatch" in str(translated)
    assert 'audio_clip(mode="concat"' in str(translated)

    def _make_wav_bytes(dur_sec: float = 0.4, sample_rate: int = 16000) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(b"\x00\x00" * int(sample_rate * dur_sec))
        return buf.getvalue()

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audio_concat.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "media")))
        s1 = await storage.put_bytes(
            _make_wav_bytes(0.4, 16000),
            object_key="canvas/cvs_ac/rec1.wav",
            content_type="audio/wav",
        )
        s2 = await storage.put_bytes(
            _make_wav_bytes(0.5, 44100),
            object_key="canvas/cvs_ac/rec2.wav",
            content_type="audio/wav",
        )
        s3 = await storage.put_bytes(
            _make_wav_bytes(0.4, 24000),
            object_key="canvas/cvs_ac/rec3.wav",
            content_type="audio/wav",
        )

        async with maker() as db:
            user = User(
                id="usr_ac",
                username="ac_user",
                nickname="AC",
                email="ac@example.com",
                password_hash=hash_password("Pass1234!"),
            )
            canvas = Canvas(id="cvs_ac", user_id=user.id, title="音频拼接画布", settings={})
            a1 = CanvasNode(
                id="nod_rec1",
                canvas_id=canvas.id,
                node_type="audio",
                title="新录音1",
                status="done",
                execution_mode="manual",
                position_x=100.0,
                position_y=120.0,
                output={"url": s1.public_url, "object_key": s1.object_key, "mime_type": "audio/wav"},
            )
            a2 = CanvasNode(
                id="nod_rec2",
                canvas_id=canvas.id,
                node_type="audio",
                title="新录音2",
                status="done",
                execution_mode="manual",
                position_x=100.0,
                position_y=300.0,
                output={"url": s2.public_url, "object_key": s2.object_key, "mime_type": "audio/wav"},
            )
            a3 = CanvasNode(
                id="nod_rec3",
                canvas_id=canvas.id,
                node_type="audio",
                title="新录音3",
                status="done",
                execution_mode="manual",
                position_x=100.0,
                position_y=480.0,
                output={"url": s3.public_url, "object_key": s3.object_key, "mime_type": "audio/wav"},
            )
            db.add_all([user, canvas, a1, a2, a3])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds", volcengine_ark_api_key="ark-ok")),
                storage=storage,
                requester_user_id=user.id,
            )
            for nd in (a1, a2, a3):
                deps.aliases.register_node(nd)

            out = await canvas_ops(
                _fake_ctx(deps, "tc_concat_1"),
                [
                    {
                        "op": "audio_clip",
                        "mode": "concat",
                        "targets": [
                            deps.aliases.alias_of(a1.id),
                            deps.aliases.alias_of(a2.id),
                            deps.aliases.alias_of(a3.id),
                        ],
                        "gap_sec": 0.25,
                        "title": "咕咕嘎嘎 · 三段合并参考音",
                        "ref": "merged_ref",
                    },
                    {
                        "op": "create_node",
                        "ref": "dub_node",
                        "node_type": "audio",
                        "title": "咕咕嘎嘎 · 配音",
                        "prompt": "咕咕嘎嘎（@音频1）气鼓鼓地说：“可恶”",
                    },
                    {
                        "op": "connect",
                        "source": "merged_ref",
                        "target": "dub_node",
                        "slot": "reference",
                    },
                ],
            )
            assert "已拼接 3 段音频" in out
            merged_id = deps.aliases.resolve("merged_ref")
            dub_id = deps.aliases.resolve("dub_node")
            assert merged_id and dub_id
            merged_nd = await db.get(CanvasNode, merged_id)
            assert merged_nd is not None
            assert merged_nd.status == "done"
            assert float((merged_nd.output or {}).get("duration") or 0.0) >= 1.6
            # Verify single reference edge merged_ref -> dub_node
            dub_edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(CanvasEdge.target_node_id == dub_id)
                    )
                ).all()
            )
            assert [e.source_node_id for e in dub_edges] == [merged_id]
    finally:
        await engine.dispose()


def _make_sine_wav(freq_hz: float = 440.0, dur_sec: float = 1.2, sample_rate: int = 44100) -> bytes:
    import io
    import math
    import struct
    import wave

    n_frames = int(sample_rate * dur_sec)
    samples = bytearray()
    for i in range(n_frames):
        val = int(16000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        samples.extend(struct.pack("<h", val))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(samples))
    return buf.getvalue()


def _estimate_zero_crossing_hz(wav_bytes: bytes) -> float:
    import io
    import struct
    import wave

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        rate = wf.getframerate()
        nch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    n_samples = len(raw) // (2 * nch)
    # Trim edges slightly to avoid filter fade/window transients
    start = n_samples // 6
    end = n_samples - n_samples // 6
    mono = [
        struct.unpack_from("<h", raw, i * 2 * nch)[0]
        for i in range(start, max(start + 2, end))
    ]
    crossings = sum(
        1 for a, b in zip(mono, mono[1:], strict=False) if (a <= 0 < b) or (a >= 0 > b)
    )
    dur = len(mono) / float(rate)
    return (crossings / 2.0) / max(dur, 1e-6)


@pytest.mark.asyncio
async def test_audio_clip_process_pitch_shift_speed_and_strict_param_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify real FFmpeg pitch-shift/speed DSP, fallback chain, and strict unknown/range validation."""
    from app.services import audio_clip as audio_clip_svc

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        media_root = tmp_path / "media"
        storage = LocalStorageProvider(Settings(storage_local_root=str(media_root)))
        src_wav = _make_sine_wav(freq_hz=440.0, dur_sec=1.2)
        stored_src = await storage.put_bytes(
            src_wav,
            object_key="canvas/cvs_pitch/src_440hz.wav",
            content_type="audio/wav",
        )

        async with session_factory() as db:
            user = User(
                id="usr_pitch",
                username="pitch_user",
                nickname="Pitch",
                email="pitch@example.com",
                password_hash=hash_password("Pass1234!"),
            )
            canvas = Canvas(id="cvs_pitch", user_id=user.id, title="变调测试画布", settings={})
            src_node = CanvasNode(
                id="nod_src_aud",
                canvas_id=canvas.id,
                node_type="audio",
                title="原始配音",
                status="done",
                execution_mode="manual",
                position_x=100.0,
                position_y=120.0,
                output={
                    "url": stored_src.public_url,
                    "object_key": stored_src.object_key,
                    "mime_type": "audio/wav",
                    "duration": 1.2,
                },
            )
            db.add_all([user, canvas, src_node])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds", volcengine_ark_api_key="ark-ok")),
                storage=storage,
                requester_user_id=user.id,
            )
            src_alias = deps.aliases.register_node(src_node)

            # 1) Real pitch-shift (-4 semitones: 440Hz -> ~349Hz, duration stays ~1.2s)
            out_pitch = await canvas_ops(
                _fake_ctx(deps, "tc_pitch_1"),
                [
                    {
                        "op": "audio_clip",
                        "mode": "process",
                        "target": src_alias,
                        "pitch": -4,
                        "save_as_new": True,
                        "title": "压低4半音",
                        "ref": "pitched_ref",
                    }
                ],
            )
            assert "已派生音频剪辑节点" in out_pitch
            assert "降调 -4.0 半音" in out_pitch
            pitched_id = deps.aliases.resolve("pitched_ref")
            assert pitched_id
            pitched_nd = await db.get(CanvasNode, pitched_id)
            assert pitched_nd is not None
            pitched_dur = float((pitched_nd.output or {}).get("duration") or 0.0)
            assert 1.0 <= pitched_dur <= 1.4
            pitched_path = media_root / str((pitched_nd.output or {})["object_key"])
            pitched_bytes = pitched_path.read_bytes()
            assert pitched_bytes != src_wav
            pitched_hz = _estimate_zero_crossing_hz(pitched_bytes)
            assert 310.0 <= pitched_hz <= 385.0, f"expected ~349Hz after -4 semitones, got {pitched_hz:.1f}Hz"

            # 2) Real tempo change (speed=1.5: duration ~0.8s, pitch stays ~440Hz)
            out_speed = await canvas_ops(
                _fake_ctx(deps, "tc_speed_1"),
                [
                    {
                        "op": "audio_clip",
                        "mode": "process",
                        "target": src_alias,
                        "speed": 1.5,
                        "save_as_new": True,
                        "title": "1.5倍速",
                        "ref": "sped_ref",
                    }
                ],
            )
            assert "变速 1.50x" in out_speed
            sped_id = deps.aliases.resolve("sped_ref")
            assert sped_id
            sped_nd = await db.get(CanvasNode, sped_id)
            assert sped_nd is not None
            sped_dur = float((sped_nd.output or {}).get("duration") or 0.0)
            assert 0.65 <= sped_dur <= 0.95

            # 3) Strict rejection: out-of-range pitch, out-of-range speed, unknown param, pitch_rate, and no-op
            out_bad = await canvas_ops(
                _fake_ctx(deps, "tc_bad_params"),
                [
                    {"op": "audio_clip", "mode": "process", "target": src_alias, "pitch": -24},
                    {"op": "audio_clip", "mode": "process", "target": src_alias, "speed": 3.5},
                    {"op": "audio_clip", "mode": "process", "target": src_alias, "eq": "warm"},
                    {"op": "audio_clip", "mode": "process", "target": src_alias, "pitch_rate": 0.8},
                    {"op": "audio_clip", "mode": "process", "target": src_alias},
                ],
            )
            assert "超出有效范围（-12 ~ +12 半音）" in out_bad
            assert "超出有效范围（0.5 ~ 2.0" in out_bad
            assert "不支持参数: eq" in out_bad
            assert "不支持参数: pitch_rate" in out_bad
            assert "未指定任何有效音频处理参数" in out_bad

            # 4) Fallback asetrate+atempo chain (when rubberband is unavailable on Linux static builds)
            monkeypatch.setattr(audio_clip_svc, "_ffmpeg_has_rubberband", lambda _exe: False)
            out_fb = await canvas_ops(
                _fake_ctx(deps, "tc_pitch_fb"),
                [
                    {
                        "op": "audio_clip",
                        "mode": "process",
                        "target": src_alias,
                        "pitch_semitones": -5,
                        "save_as_new": True,
                        "title": "降调回退链路",
                        "ref": "pitched_fb",
                    }
                ],
            )
            assert "降调 -5.0 半音" in out_fb
            fb_id = deps.aliases.resolve("pitched_fb")
            assert fb_id
            fb_nd = await db.get(CanvasNode, fb_id)
            assert fb_nd is not None
            fb_bytes = (media_root / str((fb_nd.output or {})["object_key"])).read_bytes()
            fb_hz = _estimate_zero_crossing_hz(fb_bytes)
            assert 290.0 <= fb_hz <= 365.0, f"expected ~330Hz after -5 semitones fallback, got {fb_hz:.1f}Hz"
    finally:
        await engine.dispose()
