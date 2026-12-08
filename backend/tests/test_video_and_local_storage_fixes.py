"""Regression tests for production video generation (404 ModelNotOpen / Seedance guardrails)
and public-IP LocalStorageProvider inline encoding (400 DeepSeek/Volcengine image download) fixes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai import BinaryContent, ImageUrl
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.context import build_canvas_blackboard_and_diff
from app.agents.deps import AgentDeps
from app.agents.perception import perceive_media_nodes_for_agent, select_referenced_media_nodes
from app.agents.tools.generation_tools import generate
from app.core.config import Settings
from app.models import Base
from app.models.canvas import Canvas, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.user import User
from app.orchestration.direct_runner import _encode_url_for_cloud_provider, execute_node_directly
from app.providers.base import MediaGenerationResult, VideoGenerationRequest, VideoGenProvider
from app.providers.registry import ModelRegistry
from app.providers.volcengine.video import VolcengineVideoProvider
from app.storage.local import LocalStorageProvider


@pytest.mark.asyncio
async def test_public_ip_local_storage_reads_disk_for_deepseek_and_volcengine(
    tmp_path, monkeypatch
) -> None:
    db_file = tmp_path / "pub_ip_local.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    settings = Settings(
        storage_provider="local",
        storage_local_root=str(tmp_path / "storage"),
        storage_public_base_url="http://203.0.113.10/static/storage",
        deepseek_api_key="sk-test-ds",
        volcengine_ark_api_key="ark-test-key",
    )
    storage = LocalStorageProvider(settings)
    registry = ModelRegistry(settings)

    try:
        async with factory() as db:
            user = User(username="prod_u", nickname="ProdUser", password_hash="x")
            db.add(user)
            await db.flush()
            canvas = Canvas(user_id=user.id, title="线上复现画布")
            db.add(canvas)
            await db.flush()

            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
            stored = await storage.put_bytes(
                png_bytes,
                object_key=f"users/{user.id}/2026/11/29/7b409c144ce64ae19e613349ce69f043.png",
                content_type="image/png",
            )
            assert stored.public_url.startswith("http://203.0.113.10/static/storage/users/")

            local_img_node = CanvasNode(
                id="nod_local_png",
                canvas_id=canvas.id,
                node_type="image",
                title="character_ref.png",
                output={"url": stored.public_url, "mime_type": "image/png"},
            )
            oss_img_node = CanvasNode(
                id="nod_oss_jpg",
                canvas_id=canvas.id,
                node_type="image",
                title="外部CDN图",
                output={"url": "https://cdn.example.com/external.jpg", "mime_type": "image/jpeg"},
            )
            db.add_all([local_img_node, oss_img_node])
            await db.commit()

            # 1. DeepSeek vision MUST receive inline BinaryContent for local-storage URLs on a public IP,
            #    and safely fail-closed (no unverified raw ImageUrl) on unreachable external URLs
            import app.agents.perception as _perc

            async def _fake_unreachable_cdn(*args: Any, **kwargs: Any) -> _perc.LoadedMedia | None:
                return None

            monkeypatch.setattr(_perc, "_safe_fetch_http_media", _fake_unreachable_cdn)
            bundle = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[local_img_node, oss_img_node],
                models=registry,
                storage=storage,
                agent_model_spec="deepseek:deepseek-flash",
                requester_user_id=user.id,
            )
            assert len(bundle.binary_images) == 1
            assert isinstance(bundle.binary_images[0], BinaryContent)
            assert _perc.MEDIA_UNREADABLE_NOTICE in bundle.context_block

            # 2. Volcengine frame/reference encoder MUST convert public-IP local storage URLs to data: URI
            encoded = await _encode_url_for_cloud_provider(
                stored.public_url,
                db=db,
                node=local_img_node,
                storage=storage,
                requester_user_id=user.id,
            )
            assert encoded is not None
            assert encoded.startswith("data:image/png;base64,")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_preconfigured_video_node_blackboard_selection_and_generate_inheritance(
    tmp_path, monkeypatch
) -> None:
    import app.agents.canvas_agent as _ca
    import app.agents.tools.generation_tools as _gt

    db_file = tmp_path / "preconfig_video.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    enqueued_jobs: list[tuple[Any, ...]] = []

    class DummyPool:
        async def enqueue_job(self, *args: Any, **kwargs: Any) -> Any:
            enqueued_jobs.append(args)
            return SimpleNamespace(job_id="job_1")

    async def _fake_pool() -> DummyPool:
        return DummyPool()

    async def _never_locked(node_id: str, **kwargs: Any) -> bool:
        return False

    async def _noop_pub(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(_gt, "get_arq_pool", _fake_pool)
    monkeypatch.setattr(_ca, "is_node_locked", _never_locked)
    monkeypatch.setattr(_gt, "_safe_publish", _noop_pub)

    settings = Settings(
        storage_provider="local",
        storage_local_root=str(tmp_path / "storage2"),
        storage_public_base_url="http://203.0.113.10/static/storage",
        deepseek_api_key="sk-test-ds",
        volcengine_ark_api_key="ark-test-key",
    )
    storage = LocalStorageProvider(settings)
    registry = ModelRegistry(settings)

    full_prompt = (
        "主体：<图片1><图片2>中头戴浅蓝色贝雷帽、穿白色衬衫搭配蓝色牛仔背带裙、留黑色齐刘海波波头的3D卡通女孩。"
        "场景：纯绿色背景。风格：3D卡通风格，光线明亮，色彩饱和度高，专业产品演示场景氛围。"
        "情节：固定全景镜头，第1拍她保持自然站立，左手缓缓抬起又下落抵在下巴侧面；"
        "第2拍头部缓慢向左侧歪约15度，眼珠转向斜上方像在脑中检索信息；"
        "第4拍嘴角抿成若有所思的直线，轻轻点头眨眼后自然回正。否定控制：不要任何拉伸扭曲！"
    )

    try:
        async with factory() as db:
            user = User(username="u_vid", nickname="UVid", password_hash="x")
            db.add(user)
            await db.flush()
            canvas = Canvas(user_id=user.id, title="视频测试画布")
            db.add(canvas)
            await db.flush()

            frame_url = f"http://203.0.113.10/static/storage/users/{user.id}/2026/11/29/frame.png"
            img_node = CanvasNode(
                id="nod_uploaded_img",
                canvas_id=canvas.id,
                node_type="image",
                title="character_ref.png",
                status="done",
                summary="本地上传: character_ref.png",
                output={"url": frame_url, "mime_type": "image/png"},
            )
            vid_node = CanvasNode(
                id="nod_preconfig_vid",
                canvas_id=canvas.id,
                node_type="video",
                title="视频",
                status="idle",
                config={
                    "model": "volcengine:doubao-seedance-2-5-260628",
                    "prompt": full_prompt,
                    "params": {
                        "ratio": "3:4",
                        "duration": 4,
                        "is_draft": True,
                        "resolution": "480p",
                        "video_mode": "first_last",
                        "generate_audio": False,
                        "first_frame_url": frame_url,
                        "last_frame_url": frame_url,
                    },
                },
                output={},
            )
            run = AgentRun(canvas_id=canvas.id, goal="直接帮我生成视频", status="running", state={})
            db.add_all([img_node, vid_node, run])
            await db.commit()

            # 1. Selecting an ungenerated video node MUST NOT pull unrelated uploaded images into perception
            refs = select_referenced_media_nodes(
                all_nodes=[img_node, vid_node],
                selected_node_ids=[vid_node.id],
                prompt_text="直接帮我生成视频",
            )
            assert refs == []

            # 2. Blackboard L1 shows full prompt, model, first/last frame status, ratio, duration & mute flag
            bb, nodes_loaded, aliases = await build_canvas_blackboard_and_diff(
                db=db,
                canvas=canvas,
                canvas_id=canvas.id,
                thread_id=None,
                selected_node_ids=[vid_node.id],
                focus_text="直接帮我生成视频",
            )
            assert "doubao-seedance-2-5-260628" in bb
            assert "3:4" in bb
            assert "4s" in bb
            assert "首尾帧(首帧已设+尾帧已设)" in bb
            assert "静音" in bb
            assert "不要任何拉伸扭曲！" in bb

            # 3. `generate` with omitted prompt/model/params inherits 100% of node's pre-configured settings
            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=registry,
                storage=storage,
                run_id=run.id,
                requester_user_id=user.id,
                generation_mode="auto",
                aliases=aliases,
                allow_sandbox=True,
            )
            ctx = SimpleNamespace(deps=deps, tool_call_id="tc_gen_1")
            vid_alias = aliases.alias_of(vid_node.id)
            out_msg = await generate(ctx, [{"target": vid_alias}])  # type: ignore[arg-type]
            assert "已异步派发 1 项生成" in out_msg

            await db.refresh(vid_node)
            assert vid_node.config["prompt"] == full_prompt
            assert vid_node.config["model"] == "volcengine:doubao-seedance-2-5-260628"
            assert vid_node.config["params"]["ratio"] == "3:4"
            assert vid_node.config["params"]["video_mode"] == "first_last"
            assert vid_node.config["params"]["first_frame_url"] == frame_url
            assert vid_node.config["params"]["generate_audio"] is False

            tasks = (await db.scalars(TaskItem.__table__.select())).all()
            assert len(tasks) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seedance_pure_t2v_guardrail_direct_execution_and_model_not_open_message(
    tmp_path, monkeypatch
) -> None:
    import app.orchestration.direct_runner as _dr

    provider = VolcengineVideoProvider(Settings(volcengine_ark_api_key="ark-key"))

    # 1. Pure text-to-video with default `omni_reference_task_type="reference"` must NOT emit omni_reference_task_type
    pure_t2v_kwargs = provider.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-260628",
            prompt="一只小猫在阳光草地上奔跑",
            omni_reference_task_type="reference",
            ratio="16:9",
            duration_seconds=5,
        )
    )
    assert "omni_reference_task_type" not in pure_t2v_kwargs.get("extra_body", {})
    assert pure_t2v_kwargs["ratio"] == "16:9"

    # When reference_image_urls ARE present, `omni_reference_task_type="reference"` IS preserved
    with_ref_kwargs = provider.build_create_kwargs(
        VideoGenerationRequest(
            model_id="doubao-seedance-2-5-260628",
            prompt="参考图中的角色向前走",
            reference_image_urls=["https://cdn.example.com/ref.png"],
            omni_reference_task_type="reference",
            ratio="9:16",
            duration_seconds=5,
        )
    )
    assert with_ref_kwargs["extra_body"]["omni_reference_task_type"] == "reference"

    # 2. Volcengine 404 ModelNotOpen error is translated into actionable Chinese with openManagement URL
    class FakeTasksClient:
        async def create(self, **kwargs: Any) -> Any:
            raise Exception(
                "Error code: 404 - {'error': {'code': 'ModelNotOpen', 'message': "
                "'Your account 2118358512 has not activated the model doubao-seedance-2-5-260628. "
                "Please activate the model service in the Ark Console.', 'type': 'Not Found'}}"
            )

    provider._ark = SimpleNamespace(
        content_generation=SimpleNamespace(tasks=FakeTasksClient())
    )  # type: ignore[assignment]
    with pytest.raises(RuntimeError) as exc_info:
        await provider.generate_video(
            VideoGenerationRequest(
                model_id="doubao-seedance-2-5-260628",
                prompt="测试未开通模型提示",
            )
        )
    err_str = str(exc_info.value)
    assert "尚未开通模型「doubao-seedance-2-5-260628」" in err_str
    assert "openManagement" in err_str

    # 3. `execute_node_directly` converts public-IP local `first_frame_url` + `last_frame_url` to base64
    async def _fake_lock(node_id: str, ttl_seconds: int = 300) -> str:
        return "tok"

    async def _fake_release(node_id: str, token: str) -> None:
        return None

    async def _fake_pub(canvas_id: str, event: Any) -> None:
        return None

    monkeypatch.setattr(_dr, "acquire_node_lock", _fake_lock)
    monkeypatch.setattr(_dr, "release_node_lock", _fake_release)
    monkeypatch.setattr(_dr, "publish_canvas_event", _fake_pub)

    db_file = tmp_path / "direct_vid.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    settings = Settings(
        storage_provider="local",
        storage_local_root=str(tmp_path / "storage3"),
        storage_public_base_url="http://203.0.113.10/static/storage",
        volcengine_ark_api_key="ark-real-key",
    )
    storage = LocalStorageProvider(settings)
    captured_reqs: list[VideoGenerationRequest] = []

    class CapturingVideoProvider(VideoGenProvider):
        provider_name = "volcengine"

        async def generate_video(
            self, req: VideoGenerationRequest, *, on_progress: Any = None
        ) -> MediaGenerationResult:
            captured_reqs.append(req)
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32,
                mime_type="video/mp4",
            )

    reg = ModelRegistry(settings)
    reg.register_video("volcengine", CapturingVideoProvider())

    try:
        async with factory() as db:
            user = User(username="u_dv", nickname="UDV", password_hash="x")
            db.add(user)
            await db.flush()
            canvas = Canvas(user_id=user.id, title="直出视频画布")
            db.add(canvas)
            await db.flush()

            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 48
            stored = await storage.put_bytes(
                png_bytes,
                object_key=f"users/{user.id}/2026/11/29/ff.png",
                content_type="image/png",
            )
            vid_node = CanvasNode(
                id="nod_dv1",
                canvas_id=canvas.id,
                node_type="video",
                title="视频",
                status="idle",
                config={},
                output={},
            )
            db.add(vid_node)
            await db.commit()

            res_out = await execute_node_directly(
                db=db,
                node=vid_node,
                prompt="角色轻轻点头微笑",
                models=reg,
                storage=storage,
                model_spec="volcengine:doubao-seedance-2-5-260628",
                params={
                    "ratio": "3:4",
                    "duration": 4,
                    "is_draft": True,
                    "resolution": "480p",
                    "video_mode": "first_last",
                    "generate_audio": False,
                    "first_frame_url": stored.public_url,
                    "last_frame_url": stored.public_url,
                },
                requester_user_id=user.id,
                allow_sandbox=False,
            )
            assert res_out["url"].startswith("http://203.0.113.10/static/storage/canvas/")
            assert len(captured_reqs) == 1
            creq = captured_reqs[0]
            assert creq.first_frame_url is not None and creq.first_frame_url.startswith(
                "data:image/png;base64,"
            )
            assert creq.last_frame_url is not None and creq.last_frame_url.startswith(
                "data:image/png;base64,"
            )
            assert creq.omni_reference_task_type is None
            assert creq.generate_audio is False
            assert creq.duration_seconds == 4
            assert creq.draft is True
    finally:
        await engine.dispose()
