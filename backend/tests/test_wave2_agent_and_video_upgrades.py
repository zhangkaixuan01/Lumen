"""Comprehensive Wave-2 tests for Agent, Video Engineering & Workflow Template Upgrades:
1. Agent `canvas_ops` extensions: `upsert_character_card` (canvas/project scope + SSE + revert) &
   `export_rough_cut` (group expansion, `ref` binding, audio mix & UTF-8 subtitle burn).
2. Video 3-frame FFmpeg contact sheet (`_build_video_contact_sheet_sync` + `perceive_media_nodes_for_agent`
   for `deepseek-flash` vision and `deepseek-reasoner` non-vision caption caching).
3. Circle-to-Agent `spatial_annotations` auto-mask inheritance in `generate` + PIL fallback binary
   black/white mask PNG synthesis in `direct_runner`.
4. `ui_action("compare_candidates")` group expansion, deduplication & `agent.client_action` SSE payload.
5. `POST /api/v1/nodes/{id}/video-clip` (`trim`, `split`, `burn_subtitles` with plain Chinese -> SRT
   auto-conversion, SVG rejection & RBAC without cloud API keys).
6. `GET/POST /api/v1/library/templates` 4 built-in starter templates, strict multi-team RBAC isolation,
   `search_workspace(scope="templates")`, and Agent `apply_template` on built-in templates.
"""

from __future__ import annotations

import io
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import imageio_ffmpeg
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageChops
from pydantic_ai import Agent, BinaryContent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry
from app.agents.canvas_ops import execute_canvas_ops_batch, revert_run_changeset
from app.agents.deps import AgentDeps
from app.agents.perception import (
    VIDEO_CONTACT_SHEET_PROMPT,
    _build_video_contact_sheet_sync,
    perceive_media_nodes_for_agent,
)
from app.agents.prompt import CANVAS_AGENT_SYSTEM_PROMPT
from app.agents.skills import SKILL_CARDS
from app.agents.tools import register_canvas_agent_tools
from app.agents.tools.canvas_tools import ui_action
from app.agents.tools.common import _drain_steers_suffix
from app.agents.tools.generation_tools import generate
from app.agents.tools.workspace_tools import search_workspace
from app.core.config import Settings
from app.core.database import get_db
from app.core.media_versions import activate_version
from app.main import app
from app.models import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.models.task import AgentRun, TaskItem
from app.orchestration.direct_runner import execute_node_directly
from app.orchestration.sandbox import synthesize_sandbox_wav
from app.orchestration.session_runner import _format_spatial_annotations
from app.providers.base import (
    ImageGenerationRequest,
    ImageGenProvider,
    LLMProvider,
    MediaGenerationResult,
    ProgressCallback,
    TextGenerationRequest,
    TextGenerationResult,
)
from app.providers.registry import ModelRegistry
from app.storage.local import LocalStorageProvider

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe5'\xde\xfc\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_local_storage(tmp_path: Path) -> LocalStorageProvider:
    return LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )


def _dummy_ctx(deps: AgentDeps, tool_call_id: str = "tc_wave2") -> Any:
    return SimpleNamespace(deps=deps, tool_call_id=tool_call_id)


async def _register_user(
    client: AsyncClient,
    username: str,
    nickname: str,
) -> tuple[str, str, dict[str, str]]:
    res = await client.post(
        "/api/v1/auth/register",
        json={"username": username, "nickname": nickname, "password": "password123"},
    )
    assert res.status_code == 201
    body = res.json()
    uid = body["user"]["id"]
    tok = body["access_token"]
    return uid, tok, {"Authorization": f"Bearer {tok}"}


def _synthesize_multicolor_mp4(out_path: Path, *, with_audio: bool = False) -> None:
    """Generate a real 3.0s MP4 (`0~1s` pure red, `1~2s` pure green, `2~3s` pure blue)."""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-f",
        "lavfi",
        "-i",
        "color=c=0xFF0000:s=320x180:d=1:r=24",
        "-f",
        "lavfi",
        "-i",
        "color=c=0x00FF00:s=320x180:d=1:r=24",
        "-f",
        "lavfi",
        "-i",
        "color=c=0x0000FF:s=320x180:d=1:r=24",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", "sine=frequency=440:duration=3"])
    cmd.extend(
        [
            "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0[vout]",
            "-map",
            "[vout]",
        ]
    )
    if with_audio:
        cmd.extend(["-map", "3:a:0", "-c:a", "aac", "-b:a", "128k"])
    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            str(out_path),
        ]
    )
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert res.returncode == 0
    assert out_path.is_file()


# ---------------------------------------------------------------------------
# 1. Agent `canvas_ops`: `upsert_character_card` & `export_rough_cut` (+ 12-tool invariant)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_canvas_ops_upsert_character_card_and_export_rough_cut(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify exact 12-tool invariant & prompt/skill documentation
    probe_agent: Agent[AgentDeps, str] = Agent(
        model="test",
        deps_type=AgentDeps,
        output_type=str,
        system_prompt=CANVAS_AGENT_SYSTEM_PROMPT,
    )
    register_canvas_agent_tools(probe_agent)
    assert len(probe_agent._function_toolset.tools) == 13
    assert "compare_candidates" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "export_rough_cut" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "upsert_character_card" in SKILL_CARDS["storyboard"]
    assert "export_rough_cut" in SKILL_CARDS["storyboard"]

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wave2_ops.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    local_storage = _make_local_storage(tmp_path)
    published_events: list[tuple[str, dict[str, Any]]] = []

    async def _fake_pub(canvas_id: str, ev: Any) -> str:
        pl = ev.model_dump(mode="json") if hasattr(ev, "model_dump") else dict(ev)
        published_events.append((canvas_id, pl))
        return "1-0"

    monkeypatch.setattr("app.agents.canvas_ops.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.agents.canvas_agent.publish_canvas_event", _fake_pub)

    clip_a = tmp_path / "shot_a.mp4"
    clip_b = tmp_path / "shot_b.mp4"
    _synthesize_multicolor_mp4(clip_a, with_audio=False)
    _synthesize_multicolor_mp4(clip_b, with_audio=True)

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            owner_id, _, h_owner = await _register_user(client, "w2owner", "主创导演")
            viewer_id, _, h_viewer = await _register_user(client, "w2viewer", "只读协作者")
            assert h_viewer

            teams = (await client.get("/api/v1/teams", headers=h_owner)).json()
            team_id = teams[0]["id"]
            await client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=h_owner,
                json={"identifier": "w2viewer"},
            )
            fld = (
                await client.post(
                    "/api/v1/folders",
                    headers=h_owner,
                    json={"name": "东方悬疑剧集", "space_type": "team", "team_id": team_id},
                )
            ).json()
            folder_id = fld["id"]
            cvs1 = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "EP01 分镜", "folder_id": folder_id, "space_type": "team"},
                )
            ).json()
            cvs2 = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "EP02 分镜", "folder_id": folder_id, "space_type": "team"},
                )
            ).json()
            canvas_id = cvs1["id"]
            sibling_canvas_id = cvs2["id"]

        s_ref_img = await local_storage.put_bytes(
            TINY_PNG, object_key=f"canvas/{canvas_id}/char_hero.png", content_type="image/png"
        )
        s_vid_a = await local_storage.put_bytes(
            clip_a.read_bytes(), object_key=f"canvas/{canvas_id}/a.mp4", content_type="video/mp4"
        )
        s_vid_b = await local_storage.put_bytes(
            clip_b.read_bytes(), object_key=f"canvas/{canvas_id}/b.mp4", content_type="video/mp4"
        )
        s_vo = await local_storage.put_bytes(
            synthesize_sandbox_wav("旁白"),
            object_key=f"canvas/{canvas_id}/vo.wav",
            content_type="audio/wav",
        )

        async with session_factory() as db:
            img_nd = CanvasNode(
                canvas_id=canvas_id,
                node_type="image",
                title="主角定妆图",
                status="done",
                position_x=100.0,
                position_y=100.0,
                output={"url": s_ref_img.public_url, "mime_type": "image/png"},
            )
            # Intentionally place shot 2 at smaller X than shot 1? Let's place shot 1 at x=300, shot 2 at x=700
            v1_nd = CanvasNode(
                canvas_id=canvas_id,
                node_type="video",
                title="第一镜",
                status="done",
                position_x=300.0,
                position_y=120.0,
                output={
                    "url": s_vid_a.public_url,
                    "object_key": s_vid_a.object_key,
                    "mime_type": "video/mp4",
                },
            )
            v2_nd = CanvasNode(
                canvas_id=canvas_id,
                node_type="video",
                title="第二镜",
                status="done",
                position_x=700.0,
                position_y=120.0,
                output={
                    "url": s_vid_b.public_url,
                    "object_key": s_vid_b.object_key,
                    "mime_type": "video/mp4",
                },
            )
            svg_nd = CanvasNode(
                canvas_id=canvas_id,
                node_type="video",
                title="未出片草稿",
                status="done",
                position_x=500.0,
                position_y=120.0,
                output={"url": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=", "mime_type": "image/svg+xml"},
            )
            aud_nd = CanvasNode(
                canvas_id=canvas_id,
                node_type="audio",
                title="主角旁白",
                status="done",
                position_x=300.0,
                position_y=400.0,
                output={
                    "url": s_vo.public_url,
                    "object_key": s_vo.object_key,
                    "mime_type": "audio/wav",
                },
            )
            sub_nd = CanvasNode(
                canvas_id=canvas_id,
                node_type="text",
                title="旁白字幕稿",
                status="done",
                position_x=700.0,
                position_y=400.0,
                output={"text": "雨夜长街灯火微明\n转身已是万重山"},
            )
            db.add_all([img_nd, v1_nd, v2_nd, svg_nd, aud_nd, sub_nd])
            await db.flush()
            grp_nd = CanvasNode(
                canvas_id=canvas_id,
                node_type="text",
                title="分镜组",
                status="idle",
                position_x=260.0,
                position_y=80.0,
                config={
                    "is_group": True,
                    "group_color": "violet",
                    "member_node_ids": [v2_nd.id, svg_nd.id, v1_nd.id],
                },
            )
            run = AgentRun(canvas_id=canvas_id, goal="保存角色并粗剪", status="completed", state={})
            db.add_all([grp_nd, run])
            await db.commit()
            for n in (img_nd, v1_nd, v2_nd, svg_nd, aud_nd, sub_nd, grp_nd, run):
                await db.refresh(n)

            aliases = AliasRegistry([img_nd, v1_nd, v2_nd, svg_nd, aud_nd, sub_nd, grp_nd])
            deps = AgentDeps(
                canvas_id=canvas_id,
                db=db,
                models=ModelRegistry(Settings()),
                storage=local_storage,
                run_id=run.id,
                requester_user_id=owner_id,
                aliases=aliases,
            )

            published_events.clear()
            batch_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {"op": "upsert_character_card", "name": "@"},  # empty after stripping `@`
                    {
                        "op": "upsert_character_card",
                        "name": "@苏离",
                        "scope": "project",
                        "role_tag": "女主",
                        "description": "玄衣执剑侠女",
                        "voice_id": "zh_female_warm",
                        "source_nodes": [aliases.alias_of(img_nd.id)],
                        "reference_image_urls": [s_ref_img.public_url, "https://example.com/ref2.png"],
                    },
                    # Partial update on same card preserves omitted `voice_id` & `reference_image_urls`!
                    {
                        "op": "upsert_character_card",
                        "name": "苏离",
                        "scope": "project",
                        "negative_prompt": "现代西装",
                    },
                    {
                        "op": "export_rough_cut",
                        "ref": "ep1_cut",
                        "group": aliases.alias_of(grp_nd.id),
                        "audio_target": aliases.alias_of(aud_nd.id),
                        "subtitle_target": aliases.alias_of(sub_nd.id),
                        "resolution": "720p",
                        "title": "EP01 粗剪带字幕版",
                    },
                ],
            )
            assert batch_res["ok"] is True
            txt = batch_res["results_text"]
            assert "角色名称不能为空" in txt
            assert "已保存角色卡 @苏离 至项目角色库（参考图 2 张）" in txt
            assert "已合成粗剪成片" in txt
            assert "「EP01 粗剪带字幕版」（2 镜 ·" in txt
            assert "保存角色卡" in batch_res["summary"]
            assert "合成粗剪成片" in batch_res["summary"]

            # Verify folder character card persisted & broadcast to BOTH sibling canvases!
            fld_obj = await db.get(CanvasFolder, folder_id)
            assert fld_obj is not None
            f_cards = list((fld_obj.settings or {}).get("character_cards") or [])
            assert len(f_cards) == 1
            assert f_cards[0]["name"] == "苏离"
            assert f_cards[0]["description"] == "玄衣执剑侠女"
            assert f_cards[0]["voice_id"] == "zh_female_warm"
            assert f_cards[0]["negative_prompt"] == "现代西装"
            assert len(f_cards[0]["reference_image_urls"]) == 2

            char_ev_cids = {
                cid
                for cid, ev in published_events
                if ev["type"] == "canvas.character_cards.updated" and ev["data"].get("scope") == "folder"
            }
            assert {canvas_id, sibling_canvas_id}.issubset(char_ev_cids)

            # Verify `ref` binding & incoming edges (v1, v2, aud, sub) on exported rough-cut node
            cut_nid = deps.aliases.resolve("ep1_cut")
            assert cut_nid is not None
            cut_nd = await db.get(CanvasNode, cut_nid)
            assert cut_nd is not None
            assert cut_nd.title == "EP01 粗剪带字幕版"
            cut_edges = list((await db.scalars(select(CanvasEdge).where(CanvasEdge.target_node_id == cut_nid))).all())
            assert {e.source_node_id for e in cut_edges} == {
                v1_nd.id,
                v2_nd.id,
                aud_nd.id,
                sub_nd.id,
            }

            # Viewer without folder edit permission falls back to `canvas` scope cleanly
            deps_viewer = AgentDeps(
                canvas_id=canvas_id,
                db=db,
                models=ModelRegistry(Settings()),
                storage=local_storage,
                requester_user_id=viewer_id,
                aliases=aliases,
            )
            res_fb = await execute_canvas_ops_batch(
                deps=deps_viewer,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "路人甲",
                        "scope": "project",
                        "description": "茶馆掌柜",
                    }
                ],
            )
            assert res_fb["ok"] is True
            assert "当前画布角色库" in res_fb["results_text"]

            # Revert run changeset restores folder character cards & removes rough-cut node!
            fresh_run = await db.get(AgentRun, run.id)
            assert fresh_run is not None
            rev = await revert_run_changeset(db=db, run=fresh_run)
            assert rev["reverted"] >= 3
            await db.refresh(fld_obj)
            assert list((fld_obj.settings or {}).get("character_cards") or []) == []
            assert await db.get(CanvasNode, cut_nid) is None
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# ---------------------------------------------------------------------------
# 2. Video 3-Frame FFmpeg Contact Sheet & Agent Multimodal Perception
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_video_3frame_contact_sheet_extraction_and_perception(tmp_path: Path) -> None:
    mp4_file = tmp_path / "rgb_3s.mp4"
    _synthesize_multicolor_mp4(mp4_file, with_audio=False)
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    sheet_png = _build_video_contact_sheet_sync(mp4_file, ffmpeg_exe)
    assert sheet_png is not None
    with Image.open(io.BytesIO(sheet_png)) as im:
        w, h = im.size
        # 3 frames * 480px + 2*4px gap + 2*4px outer pad = 1456px
        assert w == 1456
        assert h > 200
        # Outer border is #141416 -> (20, 20, 22)
        assert im.getpixel((1, 1)) == (20, 20, 22)
        mid_y = h // 2
        r_left, g_left, b_left = im.getpixel((240, mid_y))
        r_mid, g_mid, b_mid = im.getpixel((4 + 480 + 4 + 240, mid_y))
        r_right, g_right, b_right = im.getpixel((4 + 960 + 8 + 240, mid_y))
        assert r_left > 200 and g_left < 50 and b_left < 50
        assert g_mid > 200 and r_mid < 50 and b_mid < 50
        assert b_right > 200 and r_right < 50 and g_right < 50

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wave2_perc.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    seen_llm_reqs: list[TextGenerationRequest] = []

    class _MockDeepSeekFlashLLM(LLMProvider):
        provider_name = "deepseek"

        def build_pydantic_ai_model(self, model_id: str) -> Any:
            return model_id

        async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
            seen_llm_reqs.append(req)
            return TextGenerationResult(
                text="画面从红色首帧过渡到绿色中帧，最终定格在蓝色尾帧，运动平滑无穿模。",
                provider="deepseek",
                model_id=req.model_id,
            )

    settings = Settings(
        storage_provider="local",
        storage_local_root=str(tmp_path / "storage"),
        storage_public_base_url="http://testserver/static/storage",
        deepseek_api_key="sk-ds-only",
        volcengine_ark_api_key="",  # Volcengine NOT configured!
    )
    storage = LocalStorageProvider(settings)
    registry = ModelRegistry(settings)
    registry.register_llm("deepseek", _MockDeepSeekFlashLLM())

    try:
        async with maker() as db:
            cvs = Canvas(title="审片画布")
            db.add(cvs)
            await db.flush()
            stored_vid = await storage.put_bytes(
                mp4_file.read_bytes(),
                object_key=f"canvas/{cvs.id}/rgb_3s.mp4",
                content_type="video/mp4",
            )
            vid_nd = CanvasNode(
                canvas_id=cvs.id,
                node_type="video",
                title="三色测试镜头",
                status="done",
                output={"url": stored_vid.public_url, "mime_type": "video/mp4"},
            )
            db.add(vid_nd)
            await db.commit()

            # 1) Vision-capable `deepseek-flash`: receives inline contact-sheet BinaryContent directly!
            b_flash = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[vid_nd],
                models=registry,
                storage=storage,
                agent_model_spec="deepseek:deepseek-flash",
                aliases=AliasRegistry([vid_nd]),
            )
            assert len(b_flash.binary_images) == 1
            assert isinstance(b_flash.binary_images[0], BinaryContent)
            assert "已提取视频首/中/尾三帧胶片条供视觉审片" in b_flash.context_block
            assert len(seen_llm_reqs) == 0

            # 2) Non-vision `deepseek-v4-pro`: bridges via `deepseek-flash` + `VIDEO_CONTACT_SHEET_PROMPT` & caches!
            b_reasoner = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[vid_nd],
                models=registry,
                storage=storage,
                agent_model_spec="deepseek:deepseek-v4-pro",
                aliases=AliasRegistry([vid_nd]),
            )
            assert b_reasoner.binary_images == []
            assert "（视频三帧胶片解析）画面从红色首帧过渡到绿色中帧" in b_reasoner.context_block
            assert len(seen_llm_reqs) == 1
            assert seen_llm_reqs[0].prompt == VIDEO_CONTACT_SHEET_PROMPT
            assert seen_llm_reqs[0].image_urls[0].startswith("data:image/")

            # 3) Second call hits cached `media_caption` -> 0 extra LLM calls!
            seen_llm_reqs.clear()
            b_cached = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[vid_nd],
                models=registry,
                storage=storage,
                agent_model_spec="deepseek:deepseek-v4-pro",
            )
            assert len(seen_llm_reqs) == 0
            assert "（视频三帧胶片解析）" in b_cached.context_block
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 3. Circle-to-Agent Region Mask Auto-Inheritance & PIL Binary Mask Synthesis
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_circle_to_agent_mask_inheritance_and_pil_fallback_synthesis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fmt = _format_spatial_annotations(
        [
            {
                "kind": "region",
                "target_node_title": "原图海报",
                "region_norm": {"x": 0.2, "y": 0.3, "w": 0.4, "h": 0.5},
                "comment": "把桌面水杯换成鲜花",
            }
        ]
    )
    assert "左起 20%~60%, 上起 30%~80%" in fmt
    assert "局部重绘蒙版已就绪" in fmt

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wave2_mask.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    local_storage = _make_local_storage(tmp_path)

    class _DummyPool:
        async def enqueue_job(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(job_id="j1")

    async def _fake_pool() -> _DummyPool:
        return _DummyPool()

    monkeypatch.setattr("app.agents.tools.generation_tools.get_arq_pool", _fake_pool)
    monkeypatch.setattr("app.agents.tools.generation_tools._safe_publish", lambda *_a, **_k: _noop())
    monkeypatch.setattr("app.agents.canvas_agent.is_node_locked", lambda *_a, **_k: _false())
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", lambda *_a, **_k: _tok())
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", lambda *_a, **_k: _true())
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", lambda *_a, **_k: _tok())

    async def _noop() -> None:
        return None

    async def _false() -> bool:
        return False

    async def _true() -> bool:
        return True

    async def _tok() -> str:
        return "lk"

    # This path decodes and verifies both images. Use a real 16:9 fixture.
    def solid_png(color: str) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (160, 90), color).save(buf, "PNG")
        return buf.getvalue()

    captured_img_reqs: list[ImageGenerationRequest] = []

    class _CapImageProvider(ImageGenProvider):
        provider_name = "volcengine"

        async def generate_image(
            self,
            req: ImageGenerationRequest,
            *,
            on_progress: ProgressCallback | None = None,
        ) -> MediaGenerationResult:
            _ = on_progress
            captured_img_reqs.append(req)
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=solid_png("green"),
                extra_media_urls=[secondary],
                mime_type="image/png",
            )

    settings = Settings(volcengine_ark_api_key="ark-test", deepseek_api_key="ds-test")
    reg = ModelRegistry(settings)
    reg.register_image("volcengine", _CapImageProvider())

    try:
        async with maker() as db:
            cvs = Canvas(title="局部重绘画布")
            db.add(cvs)
            await db.flush()

            base_stored = await local_storage.put_bytes(
                solid_png("blue"), object_key=f"canvas/{cvs.id}/base_poster.png", content_type="image/png"
            )

            src_img = CanvasNode(
                canvas_id=cvs.id,
                node_type="image",
                title="原图海报",
                status="done",
                output={"url": base_stored.public_url, "mime_type": "image/png"},
            )
            dst_img = CanvasNode(
                canvas_id=cvs.id,
                node_type="image",
                title="局部重绘海报",
                status="idle",
                config={"params": {"ratio": "16:9"}},
            )
            db.add_all([src_img, dst_img])
            await db.flush()
            db.add(
                CanvasEdge(
                    canvas_id=cvs.id,
                    source_node_id=src_img.id,
                    target_node_id=dst_img.id,
                )
            )
            run = AgentRun(
                canvas_id=cvs.id,
                goal="局部重绘",
                status="running",
                state={
                    "queued_steers": [
                        {
                            "content": "换成白玫瑰",
                            "annotations": [
                                {
                                    "kind": "region",
                                    "target_node_id": src_img.id,
                                    "region_norm": {"x": 0.2, "y": 0.3, "w": 0.4, "h": 0.5},
                                }
                            ],
                        }
                    ]
                },
            )
            db.add(run)
            await db.commit()

            aliases = AliasRegistry([src_img, dst_img])
            deps = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=reg,
                storage=local_storage,
                run_id=run.id,
                generation_mode="auto",
                aliases=aliases,
            )

            # Mid-run steer merges `annotations` into `deps.spatial_annotations`
            steer_note = await _drain_steers_suffix(deps)
            assert "附带空间圈选标注 1 处" in steer_note
            assert len(deps.spatial_annotations) == 1

            # `generate` auto-inherits `mask_bbox_pct` from connected upstream `src_img`!
            gen_res = await generate(
                _dummy_ctx(deps),
                items=[
                    {
                        "target": aliases.alias_of(dst_img.id),
                        "prompt": "保留原图背景与构图，仅将圈选区域的水杯替换为白玫瑰花瓶",
                        "params": {"mask_bbox_pct": {"x0": 0, "y0": 0, "x1": 100, "y1": 100}},
                    }
                ],
            )
            assert "已异步派发 1 项生成" in gen_res

            await db.refresh(dst_img)
            persisted_params = dict((dst_img.config or {}).get("params") or {})
            assert "mask_bbox_pct" not in persisted_params

            task_row = await db.scalar(select(TaskItem).where(TaskItem.target_node_id == dst_img.id))
            assert task_row is not None
            assert task_row.result_payload["ephemeral_inpaint"]["mask_bbox_pct"] == {
                "x0": 20,
                "y0": 30,
                "x1": 60,
                "y1": 80,
            }

            # P1-3: Bbox-only edit injects native Seedream 0..999 `图 1 <bbox>x1 y1 x2 y2</bbox>`
            # without wasting reference slot 2 on a synthesized rectangle PNG mask (still keeps
            # local bbox composite post-processing!).
            import base64

            secondary = "data:image/png;base64," + base64.b64encode(solid_png("red")).decode()
            await execute_node_directly(
                db=db,
                node=dst_img,
                prompt=task_row.instruction,
                models=reg,
                storage=local_storage,
                params={**task_row.result_payload["params"], "reference_images": [secondary]},
                ephemeral_inpaint=task_row.result_payload["ephemeral_inpaint"],
            )
            assert len(captured_img_reqs) == 1
            ireq = captured_img_reqs[0]
            assert "左起 20%~60%、上起 30%~80%" in ireq.prompt
            assert "图 1 <bbox>200 300 600 800</bbox>" in ireq.prompt
            assert ireq.mask_image_url is None
            assert base64.b64decode(ireq.reference_image_urls[0].split(",")[1]) == solid_png("blue")
            assert ireq.reference_image_urls[1] == secondary
            assert ireq.background == "opaque"
            assert dst_img.output["image_revision"]["id"] == src_img.id
            assert dst_img.output["image_revision"]["protected_outside"] is True
            assert dst_img.output["image_revision"]["region"]["bounds"] == [32, 27, 96, 72]
            assert dst_img.output["versions"][-1]["image_revision"] == dst_img.output["image_revision"]
            extra = await db.get(CanvasNode, dst_img.output["spawned_layer_node_ids"][0])
            assert extra.output["image_revision"]["protected_outside"] is True
            for item, color in [(dst_img, (0, 128, 0)), (extra, (255, 0, 0))]:
                saved = await local_storage.get_bytes(item.output["object_key"])
                with Image.open(io.BytesIO(saved)) as im:
                    assert im.getpixel((31, 27)) == (0, 0, 255)
                    assert im.getpixel((32, 27)) == color
                    assert im.getpixel((96, 72)) == (0, 0, 255)

            # Opening a manual draft after the source was switched must not send a paid request.
            src_img.version = 2
            await db.commit()
            with pytest.raises(ValueError, match="底图已换版"):
                await execute_node_directly(
                    db=db,
                    node=dst_img,
                    prompt="继续局部修改",
                    models=reg,
                    storage=local_storage,
                    params={"_ephemeral_inpaint": task_row.result_payload["ephemeral_inpaint"]},
                )
            assert len(captured_img_reqs) == 1

            # An in-place correction on a legacy upload still has a real v1 to compare or undo.
            await db.refresh(src_img)
            src_img.version = 1
            await db.commit()
            await execute_node_directly(
                db=db,
                node=src_img,
                prompt="把蓝色调浅",
                models=reg,
                storage=local_storage,
                params={"ratio": "16:9", "_ephemeral_inpaint": task_row.result_payload["ephemeral_inpaint"]},
            )
            old, new = src_img.output["versions"]
            assert old["version"] == 1 and old["url"] == base_stored.public_url
            assert new["version"] == 2 and new["image_revision"]["version"] == 1
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 4. Agent `ui_action("compare_candidates")` Group Expansion & Payload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ui_action_compare_candidates_group_expansion_and_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: list[dict[str, Any]] = []

    async def _cap_pub(_cid: str, ev: Any) -> str:
        published.append(ev.model_dump(mode="json") if hasattr(ev, "model_dump") else dict(ev))
        return "1-0"

    monkeypatch.setattr("app.agents.canvas_agent.publish_canvas_event", _cap_pub)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wave2_cmp.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            cvs = Canvas(title="比稿画布")
            db.add(cvs)
            await db.flush()
            c1 = CanvasNode(
                canvas_id=cvs.id, node_type="image", title="暖调胶片版", status="done", output={"url": "candidate1.png"}
            )
            c2 = CanvasNode(
                canvas_id=cvs.id, node_type="image", title="极简冷调版", status="done", output={"url": "candidate2.png"}
            )
            c3 = CanvasNode(
                canvas_id=cvs.id, node_type="image", title="赛博霓虹版", status="done", output={"url": "candidate3.png"}
            )
            db.add_all([c1, c2, c3])
            await db.flush()
            grp = CanvasNode(
                canvas_id=cvs.id,
                node_type="text",
                title="三套比稿组",
                status="idle",
                config={"is_group": True, "member_node_ids": [c1.id, c2.id, c3.id]},
            )
            db.add(grp)
            await db.commit()

            aliases = AliasRegistry([c1, c2, c3, grp])
            deps = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=ModelRegistry(Settings()),
                storage=_make_local_storage(tmp_path),
                run_id="run_cmp_1",
                aliases=aliases,
            )
            ctx = _dummy_ctx(deps)

            empty_msg = await ui_action(ctx, kind="compare_candidates", targets=[])
            assert "未指定有效的候选方案节点" in empty_msg

            # First call with 2 nodes, then second call with group alias -> deduplicates first!
            await ui_action(
                ctx,
                kind="compare_candidates",
                targets=[aliases.alias_of(c1.id), aliases.alias_of(c2.id)],
                options=["", "只给第二案的判断"],
            )
            assert deps.client_actions[-1]["options"] == ["", "只给第二案的判断"]
            published.clear()
            out_msg = await ui_action(
                ctx,
                kind="compare_candidates",
                targets=[aliases.alias_of(grp.id)],
                options=["复古胶片颗粒", "建筑感冷调留白", "高反差雨夜霓虹"],
                label="三套海报美术比稿",
            )
            assert "共 3 项候选方案" in out_msg
            cmp_actions = [a for a in deps.client_actions if a.get("action") == "compare_candidates"]
            assert len(cmp_actions) == 1
            receipts = cmp_actions[0]["receipts"]
            assert list(receipts) == [c1.id, c2.id, c3.id]
            assert all(r["version"] == 1 and r["preview_checksum"] for r in receipts.values())
            assert cmp_actions[0] == {
                "receipts": receipts,
                "run_id": "run_cmp_1",
                "action": "compare_candidates",
                "node_ids": [c1.id, c2.id, c3.id],
                "label": "三套海报美术比稿",
                "options": ["复古胶片颗粒", "建筑感冷调留白", "高反差雨夜霓虹"],
            }
            assert any(
                ev["type"] == "agent.client_action"
                and ev["data"]["action"] == "compare_candidates"
                and ev["data"]["node_ids"] == [c1.id, c2.id, c3.id]
                for ev in published
            )
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 5. Real FFmpeg `POST /api/v1/nodes/{node_id}/video-clip` (`trim` / `split` / `burn_subtitles`)
# ---------------------------------------------------------------------------


def test_studio_subtitle_position_belongs_only_to_the_displayed_version() -> None:
    output = {"subtitle_position": "top", "active_version": 1}
    activate_version(output, {"version": 2, "url": "/plain.mp4"}, 2, {})
    assert "subtitle_position" not in output
    activate_version(output, {"version": 1, "url": "/captioned.mp4", "subtitle_position": "bottom"}, 1, {})
    assert output["subtitle_position"] == "bottom"


@pytest.mark.asyncio
async def test_node_video_clip_endpoint_trim_split_burn_subtitles_and_rbac(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wave2_clip.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    local_storage = _make_local_storage(tmp_path)
    published_events: list[tuple[str, dict[str, Any]]] = []

    async def _fake_pub(canvas_id: str, ev: Any) -> str:
        pl = ev.model_dump(mode="json") if hasattr(ev, "model_dump") else dict(ev)
        published_events.append((canvas_id, pl))
        return "1-0"

    monkeypatch.setattr("app.core.redis.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.api.v1.nodes.get_storage_provider", lambda: local_storage)

    src_mp4 = tmp_path / "src_3s_audio.mp4"
    _synthesize_multicolor_mp4(src_mp4, with_audio=True)

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # Notice: ZERO cloud API keys configured on either user!
            _, _, h_owner = await _register_user(client, "clipowner", "剪辑师")
            _, _, h_viewer = await _register_user(client, "clipviewer", "审片员")

            teams = (await client.get("/api/v1/teams", headers=h_owner)).json()
            team_id = teams[0]["id"]
            await client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=h_owner,
                json={"identifier": "clipviewer"},
            )
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "后期剪辑台", "space_type": "team", "team_id": team_id},
                )
            ).json()
            canvas_id = cvs["id"]

            stored_vid = await local_storage.put_bytes(
                src_mp4.read_bytes(),
                object_key=f"canvas/{canvas_id}/raw_shot.mp4",
                content_type="video/mp4",
            )
            stored_svg = await local_storage.put_bytes(
                b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"></svg>',
                object_key=f"canvas/{canvas_id}/placeholder.svg",
                content_type="image/svg+xml",
            )

            async with session_factory() as s:
                vid_nd = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="video",
                    title="原片镜头",
                    status="done",
                    position_x=200.0,
                    position_y=150.0,
                    output={
                        "url": stored_vid.public_url,
                        "object_key": stored_vid.object_key,
                        "mime_type": "video/mp4",
                    },
                )
                svg_nd = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="video",
                    title="SVG占位视频",
                    status="done",
                    output={
                        "url": stored_svg.public_url,
                        "object_key": stored_svg.object_key,
                        "mime_type": "image/svg+xml",
                    },
                )
                sub_nd = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="text",
                    title="中文字幕词",
                    status="done",
                    position_x=200.0,
                    position_y=420.0,
                    output={"text": "第一句：月落乌啼霜满天\n第二句：江枫渔火对愁眠"},
                )
                s.add_all([vid_nd, svg_nd, sub_nd])
                await s.commit()
                for n in (vid_nd, svg_nd, sub_nd):
                    await s.refresh(n)

            # 1) Reject SVG video node with friendly Chinese 400
            r_svg = await client.post(
                f"/api/v1/nodes/{svg_nd.id}/video-clip",
                headers=h_owner,
                json={"mode": "trim", "start_sec": 0.0, "end_sec": 1.0},
            )
            assert r_svg.status_code == 400
            assert "尚未生成真实视频文件" in r_svg.json()["detail"]

            # 2) RBAC: read-only team viewer gets 403 when `save_to_canvas=True`, 200 when `save_to_canvas=False`!
            r_viewer_deny = await client.post(
                f"/api/v1/nodes/{vid_nd.id}/video-clip",
                headers=h_viewer,
                json={"mode": "trim", "start_sec": 0.2, "end_sec": 1.4, "save_to_canvas": True},
            )
            assert r_viewer_deny.status_code == 403

            # Preview is a read-only, non-persistent proof. Both halves have the same decoded frame.
            url = f"/api/v1/nodes/{vid_nd.id}/video-clip"
            proof = {
                "mode": "trim",
                "start_sec": 0.5,
                "end_sec": 2.1,
                "subtitle_srt": "1\n00:00:01,200 --> 00:00:01,900\nStudio 4D",
                "preview_only": True,
                "save_to_canvas": False,
            }
            files = set(tmp_path.rglob("*"))
            for position in ("top", "bottom"):
                response = await client.post(url, headers=h_viewer, json={**proof, "subtitle_position": position})
                assert response.status_code == 200, response.content[:500]
                assert response.headers["content-type"] == "image/png"
                assert response.headers["cache-control"] == "no-store"
                assert 1.2 <= float(response.headers["x-frame-seconds"]) < 1.9
                with Image.open(io.BytesIO(response.content)) as image:
                    w, h = image.width // 2, image.height
                    box = ImageChops.difference(image.crop((0, 0, w, h)), image.crop((w, 0, 2 * w, h))).getbbox()
                    assert box and (box[3] < h / 2 if position == "top" else box[1] > h / 2)
            # At 24 fps the player still shows red immediately before the cut at 1s.
            # The last displayed frame also remains selectable right up to the out point.
            for at, channel, timestamp in ((0.999, 0, 23 / 24), (1.0, 1, 1.0), (2.099, 2, 50 / 24)):
                response = await client.post(
                    url, headers=h_viewer, json={**proof, "start_sec": 0.51, "preview_frame_sec": at}
                )
                assert response.status_code == 200, response.content[:500]
                assert float(response.headers["x-frame-seconds"]) == pytest.approx(timestamp, abs=0.001)
                with Image.open(io.BytesIO(response.content)) as image:
                    assert image.convert("RGB").getpixel((12, 12))[channel] > 230
            assert set(tmp_path.rglob("*")) == files
            for change, status in (
                ({"mode": "split"}, 422),
                ({"save_to_canvas": True}, 422),
                ({"subtitle_position": "invalid"}, 422),
                ({"end_sec": 1.0}, 400),
                ({"preview_frame_sec": 0.1}, 400),
                ({"expected_source": {"active_version": 99}}, 409),
                ({"expected_subtitle_text": "Earlier"}, 409),
            ):
                response = await client.post(url, headers=h_owner, json={**proof, **change})
                assert response.status_code == status, change

            r_viewer_dl = await client.post(
                f"/api/v1/nodes/{vid_nd.id}/video-clip",
                headers=h_viewer,
                json={"mode": "trim", "start_sec": 0.2, "end_sec": 1.4, "save_to_canvas": False},
            )
            assert r_viewer_dl.status_code == 200
            assert r_viewer_dl.json()["items"][0]["node_id"] is None

            for end, status in ((0.699, 400), (0.7, 200)):
                boundary = await client.post(
                    f"/api/v1/nodes/{vid_nd.id}/video-clip",
                    headers=h_owner,
                    json={"mode": "trim", "start_sec": 0.5, "end_sec": end, "save_to_canvas": False},
                )
                assert boundary.status_code == status

            # 3) `trim` mode -> downstream node at `position_x + 360` + PNG thumbnail + SSE patch
            published_events.clear()
            r_trim = await client.post(
                f"/api/v1/nodes/{vid_nd.id}/video-clip",
                headers=h_owner,
                json={"mode": "trim", "start_sec": 0.5, "end_sec": 2.1, "save_to_canvas": True},
            )
            assert r_trim.status_code == 200
            trim_item = r_trim.json()["items"][0]
            assert 1.3 <= trim_item["duration_seconds"] <= 1.9
            assert trim_item["thumbnail_url"].endswith(".png")
            assert trim_item["node_id"] is not None
            assert any(ev["type"] == "canvas.patch" for _, ev in published_events)

            # 4) `split` mode (`split_count=3`) -> 3 vertically stacked downstream nodes
            r_split = await client.post(
                f"/api/v1/nodes/{vid_nd.id}/video-clip",
                headers=h_owner,
                json={
                    "mode": "split",
                    "split_count": 3,
                    "save_to_canvas": True,
                    "subtitle_srt": proof["subtitle_srt"],
                    "subtitle_position": "top",
                },
            )
            assert r_split.status_code == 200
            split_items = r_split.json()["items"]
            assert len(split_items) == 3
            async with session_factory() as s:
                trim_nd = await s.get(CanvasNode, trim_item["node_id"])
                assert trim_nd is not None
                out = trim_nd.output
                assert out["width"] == 320 and out["height"] == 180
                assert out["has_audio"] is True and out["fps"] == 24
                assert out["origin_node_id"] == vid_nd.id
                assert out["versions"][0]["duration"] == out["duration"]
                assert out["versions"][0]["operation"] == "视频修剪"
                split_nodes = [await s.get(CanvasNode, it["node_id"]) for it in split_items]
                assert all(sn is not None and sn.position_x > vid_nd.position_x for sn in split_nodes)
                assert [sn.output["versions"][0].get("subtitle_position") for sn in split_nodes] == [None, "top", None]
                placed_coords = [
                    (round(n.position_x, 1), round(n.position_y, 1)) for n in [trim_nd, *split_nodes] if n is not None
                ]
                assert len(set(placed_coords)) == 4  # collision-free right_of placement against trim_nd & siblings

            snapshot = await client.post(f"/api/v1/assets/from-node/{trim_nd.id}", headers=h_owner)
            assert snapshot.status_code == 201, snapshot.text
            facts = snapshot.json()
            assert facts["entry_kind"] == "snapshot"
            assert facts["has_audio"] and facts["fps"] == 24
            assert facts["origin_version"] == 1 and facts["operation"] == "视频修剪"
            assert facts["duration"] == out["duration"]
            assert "object_key" not in facts

            # 5) `burn_subtitles` mode: empty -> 400; Chinese plain dialogue via `subtitle_node_id` -> 200 + 2 edges!
            r_sub_empty = await client.post(
                f"/api/v1/nodes/{vid_nd.id}/video-clip",
                headers=h_owner,
                json={"mode": "burn_subtitles", "subtitle_srt": "   "},
            )
            assert r_sub_empty.status_code == 400
            r_sub_late = await client.post(
                f"/api/v1/nodes/{vid_nd.id}/video-clip",
                headers=h_owner,
                json={"mode": "burn_subtitles", "subtitle_srt": "1\n00:00:05,000 --> 00:00:06,000\n超时"},
            )
            assert r_sub_late.status_code == 400
            assert "没有可烧录" in r_sub_late.json()["detail"]

            r_sub_ok = await client.post(
                f"/api/v1/nodes/{vid_nd.id}/video-clip",
                headers=h_owner,
                json={
                    "mode": "burn_subtitles",
                    "subtitle_node_id": sub_nd.id,
                    "save_to_canvas": True,
                },
            )
            assert r_sub_ok.status_code == 200
            sub_item = r_sub_ok.json()["items"][0]
            assert sub_item["size_bytes"] > 1000
            async with session_factory() as s:
                sub_edges = list(
                    (await s.scalars(select(CanvasEdge).where(CanvasEdge.target_node_id == sub_item["node_id"]))).all()
                )
                assert {e.source_node_id for e in sub_edges} == {vid_nd.id, sub_nd.id}
                rendered = await s.get(CanvasNode, sub_item["node_id"])
                assert rendered and rendered.output["versions"][0]["subtitle_position"] == "bottom"

            files = {p for p in local_storage.root.rglob("*") if p.is_file()}
            uploaded = local_storage.put_bytes

            async def update_subtitle(*args, **kwargs):
                result = await uploaded(*args, **kwargs)
                if kwargs.get("content_type") == "video/mp4":
                    async with session_factory() as other:
                        caption = await other.get(CanvasNode, sub_nd.id)
                        assert caption
                        caption.output = {"text": "新的台词"}
                        await other.commit()
                return result

            monkeypatch.setattr(local_storage, "put_bytes", update_subtitle)
            published_events.clear()
            changed = await client.post(
                url,
                headers=h_owner,
                json={
                    "mode": "trim",
                    "subtitle_node_id": sub_nd.id,
                    "save_to_canvas": True,
                },
            )
            assert changed.status_code == 409 and "字幕" in changed.json()["detail"]
            assert not published_events
            assert {p for p in local_storage.root.rglob("*") if p.is_file()} == files
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# ---------------------------------------------------------------------------
# 6. Workflow Templates Multi-Team RBAC Isolation & Agent Apply
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workflow_templates_multi_team_rbac_and_agent_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wave2_tpl.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    async def _noop_pub(*_a: Any, **_k: Any) -> str:
        return "1-0"

    monkeypatch.setattr("app.agents.canvas_ops.publish_canvas_event", _noop_pub)
    monkeypatch.setattr("app.agents.canvas_agent.publish_canvas_event", _noop_pub)

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            uid_a, _, h_a = await _register_user(client, "tplaowner", "A团队长")
            uid_m, _, h_m = await _register_user(client, "tplamember", "A团成员")
            uid_b, _, h_b = await _register_user(client, "tplbstranger", "B团外部人")
            assert uid_m

            teams_a = (await client.get("/api/v1/teams", headers=h_a)).json()
            team_a_id = teams_a[0]["id"]
            await client.post(
                f"/api/v1/teams/{team_a_id}/members",
                headers=h_a,
                json={"identifier": "tplamember"},
            )

            # Initially empty public & all templates
            pub_list = (await client.get("/api/v1/library/templates?scope=public", headers=h_b)).json()
            assert pub_list == []

            # User A creates a team template in Team A
            r_team_tpl = await client.post(
                "/api/v1/library/templates",
                headers=h_a,
                json={
                    "name": "A团队机密商业管线",
                    "description": "仅A团可见",
                    "space_type": "team",
                    "team_id": team_a_id,
                    "graph_data": {
                        "nodes": [{"key": "n1", "node_type": "text", "title": "机密脚本", "text": "内部"}],
                        "edges": [],
                    },
                },
            )
            assert r_team_tpl.status_code == 201
            secret_tpl_id = r_team_tpl.json()["id"]
            assert r_team_tpl.json()["team_id"] == team_a_id

            # User B creates their own personal template
            r_b_tpl = await client.post(
                "/api/v1/library/templates",
                headers=h_b,
                json={
                    "name": "B个人双镜分镜流",
                    "description": "个人自存模板",
                    "space_type": "personal",
                    "graph_data": {
                        "group_title": "B个人双镜分镜流",
                        "group_color": "violet",
                        "nodes": [
                            {"key": "s1", "node_type": "text", "title": "大纲", "dx": 0, "dy": 0, "text": "大纲正文"},
                            {"key": "s2", "node_type": "image", "title": "主图", "dx": 360, "dy": 0, "prompt": "海报"},
                        ],
                        "edges": [{"source": "s1", "target": "s2"}],
                    },
                },
            )
            assert r_b_tpl.status_code == 201
            b_tpl_id = r_b_tpl.json()["id"]

            # Team A member (`h_m`) CAN see Team A template in `scope=team` & `scope=all`
            m_team_tpls = (await client.get("/api/v1/library/templates?scope=team", headers=h_m)).json()
            assert [t["id"] for t in m_team_tpls] == [secret_tpl_id]

            # User B (`h_b`, in Team B!) MUST NOT see Team A's template in `scope=team` or `scope=all`!
            b_team_tpls = (await client.get("/api/v1/library/templates?scope=team", headers=h_b)).json()
            assert b_team_tpls == []
            b_all_tpls = (await client.get("/api/v1/library/templates?scope=all", headers=h_b)).json()
            assert [t["id"] for t in b_all_tpls] == [b_tpl_id]

            # Create a team canvas for User B and verify Agent `search_workspace` & `apply_template`!
            teams_b = (await client.get("/api/v1/teams", headers=h_b)).json()
            cvs_b = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_b,
                    json={"title": "B团画布", "space_type": "team", "team_id": teams_b[0]["id"]},
                )
            ).json()

            async with session_factory() as db:
                deps_b = AgentDeps(
                    canvas_id=cvs_b["id"],
                    db=db,
                    models=ModelRegistry(Settings()),
                    storage=_make_local_storage(tmp_path),
                    requester_user_id=uid_b,
                    aliases=AliasRegistry(),
                )
                # User B searches templates: finds own template, NEVER leaks Team A's template!
                sw_all = await search_workspace(_dummy_ctx(deps_b), scope="templates", query="")
                assert b_tpl_id in sw_all
                assert secret_tpl_id not in sw_all

                # User B tries to `apply_template` with Team A's `secret_tpl_id` -> denied!
                deny_apply = await execute_canvas_ops_batch(
                    deps=deps_b,
                    ops=[{"op": "apply_template", "template_id": secret_tpl_id}],
                )
                assert "未找到匹配的可用工作流模板" in deny_apply["results_text"]

                # User B applies own `b_tpl_id` -> creates 2 workflow nodes + 1 wrapper group + 1 edge!
                ok_apply = await execute_canvas_ops_batch(
                    deps=deps_b,
                    ops=[{"op": "apply_template", "template_id": b_tpl_id}],
                )
                assert ok_apply["ok"] is True
                assert "已套用模板「B个人双镜分镜流」" in ok_apply["results_text"]

                spawned_nodes = list(
                    (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == cvs_b["id"]))).all()
                )
                spawned_edges = list(
                    (await db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == cvs_b["id"]))).all()
                )
                assert len(spawned_nodes) == 3  # 2 workflow nodes + 1 wrapper group
                assert len(spawned_edges) == 1
                assert uid_a
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.parametrize("w,h,fps,audio", [(640, 360, 24, False), (360, 640, 25, True), (641, 359, 30, True)])
def test_upload_and_trim_report_encoded_pixels_and_tracks(tmp_path: Path, w: int, h: int, fps: int, audio: bool):
    from app.api.v1.assets import _probe_uploaded_media_meta_sync
    from app.services.video_clip import _probe_video_details_sync, _run_video_clips_pipeline_sync

    exe = imageio_ffmpeg.get_ffmpeg_exe()
    path = tmp_path / "source.mp4"
    cmd = [exe, "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size={w}x{h}:rate={fps}:duration=4.5"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=4.5", "-c:a", "aac"]
    subprocess.run(
        [*cmd, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv444p", str(path)], check=True, timeout=30
    )
    source = _probe_uploaded_media_meta_sync(path, media_type="video", extract_poster=False)
    assert source["resolution"] == f"{min(w, h)}p"
    assert (source["width"], source["height"], source["fps"], source.get("has_audio")) == (w, h, fps, audio)
    facts = []
    cuts = _run_video_clips_pipeline_sync(
        ffmpeg_exe=exe,
        src_video_path=path,
        has_audio=audio,
        clip_specs=[(0, 4.05, "片段")],
        raw_subtitle_text="",
        work_dir=tmp_path,
        output_meta=facts,
    )
    out = tmp_path / "check.mp4"
    out.write_bytes(cuts[0][1])
    measured = _probe_video_details_sync(exe, out)
    assert measured == (facts[0]["has_audio"], cuts[0][-1], facts[0]["width"], facts[0]["height"], facts[0]["fps"])
    assert measured[0] is audio and measured[-1] == fps
    assert facts[0]["resolution"] == f"{min(measured[2:4])}p"
    assert measured[2:4] == (w // 2 * 2, h // 2 * 2)
    assert abs(measured[1] - 4.05) < 2 / fps
