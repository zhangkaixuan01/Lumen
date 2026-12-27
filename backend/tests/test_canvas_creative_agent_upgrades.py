"""End-to-end regression suite for the 32 Canvas & Creative Agent upgrades (Waves 1–3):
1. Zone-1 KV-Cache 12-tool order invariant, docstring budget guardrail, and 4-tier effort routing.
2. `@Character` + `first_last` Seedance 2.5 frame arbitration, 2-char boundary, and draft seed persistence.
3. Circle-to-Agent multi-mask union, ephemeral payload (zero `config.params` pollution), and 1080p -> 2K composite.
4. 3-stage lock-free mixed-batch Studio Ops (`extract_video_frame` -> `create_node` -> `connect` -> `image_process` ->
   `pin` -> `upsert_production_bible` -> `reply_comment` -> `save_template`), 9:16 rough-cut pad, and lossless revert.
5. Multi-team `search_workspace(scope="assets")` isolation, SSRF guard, `ask_specs` turn guard, selective cascade skip,
   and 5-step `recover_orphaned_work` fan-in / orphan `generating` node self-healing.
"""

from __future__ import annotations

import io
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import imageio_ffmpeg
import pytest
from PIL import Image
from pydantic_ai import Agent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry, sanitize_reply_aliases_with_links
from app.agents.canvas_ops import execute_canvas_ops_batch, revert_run_changeset
from app.agents.character_cards import match_character_cards_in_prompt
from app.agents.context import build_canvas_blackboard
from app.agents.deps import AgentDeps
from app.agents.skills import SKILL_CARDS
from app.agents.tools import register_canvas_agent_tools
from app.agents.tools.canvas_tools import SpecOptionItem, SpecQuestionItem, canvas_ops, ui_action
from app.agents.tools.generation_tools import generate
from app.agents.tools.workspace_tools import search_workspace
from app.core.config import Settings
from app.models import Base
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.team import Team, TeamMember
from app.models.user import User
from app.orchestration.approvals import approve_run_pending_generations
from app.orchestration.direct_runner import execute_node_directly
from app.orchestration.recovery import recover_orphaned_work
from app.providers.base import (
    ImageGenerationRequest,
    ImageGenProvider,
    MediaGenerationResult,
    ProgressCallback,
    VideoGenerationRequest,
    VideoGenProvider,
)
from app.providers.deepseek.llm import (
    is_pure_structural_canvas_goal,
    resolve_adaptive_deepseek_effort,
)
from app.providers.registry import ModelRegistry
from app.services.image_studio import validate_safe_studio_url
from app.services.rough_cut import RoughCutExportRequest, export_storyboard_rough_cut
from app.storage.local import LocalStorageProvider


def _make_local_storage(tmp_path: Path) -> LocalStorageProvider:
    return LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )


def _dummy_ctx(deps: AgentDeps, tool_call_id: str = "tc_upg") -> Any:
    return SimpleNamespace(deps=deps, tool_call_id=tool_call_id)


def _solid_png(w: int, h: int, rgb: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), rgb).save(buf, format="PNG")
    return buf.getvalue()


def test_zone1_kv_cache_12_tools_and_4tier_effort_routing() -> None:
    """Pillar 1: Exact 12-tool order invariant, compact Zone-1 docstring, skills & 4-tier effort."""
    agent: Agent[AgentDeps, str] = Agent(model="test", deps_type=AgentDeps)
    register_canvas_agent_tools(agent)
    tool_names = list(agent._function_toolset.tools.keys())
    assert tool_names == [
        "canvas_ops",
        "inspect",
        "search_workspace",
        "generate",
        "await_generations",
        "cancel_generations",
        "load_skill",
        "save_memory",
        "revert_run",
        "ui_action",
        "web_search",
        "web_fetch",
        "mcp_call",
    ]
    assert len(canvas_ops.__doc__ or "") <= 2350

    joined_skills = "\n".join(SKILL_CARDS.values())
    for expected_kw in (
        "video_clip",
        "extract_video_frame",
        "audio_clip",
        "image_process",
        "sequential_image_generation",
        "audio_drive",
        "upsert_production_bible",
    ):
        assert expected_kw in joined_skills, f"Missing {expected_kw} in SKILL_CARDS"

    # Pure structural ops route to `none` even when media nodes are selected!
    assert is_pure_structural_canvas_goal("把选中的图片重命名为女主定妆并标绿标") is True
    assert (
        resolve_adaptive_deepseek_effort(
            "auto",
            goal="把选中的图片重命名为女主定妆并标绿标",
            has_media_or_attachments=True,
        )
        == "none"
    )
    assert (
        resolve_adaptive_deepseek_effort(
            "auto",
            goal="修复圈选处的手指结构瑕疵",
            has_spatial_annotations=True,
        )
        == "high"
    )
    assert (
        resolve_adaptive_deepseek_effort(
            "auto",
            goal="请拆解 8 镜古风武侠短片全流程分镜脚本、角色定妆、视频与旁白粗剪",
        )
        == "max"
    )


@pytest.mark.asyncio
async def test_character_card_does_not_hijack_first_last_frames_and_draft_seed_persists(
    tmp_path: Path,
) -> None:
    """Pillar 2A: `@Character` never hijacks `first_last` keyframes (`#17`), 2-char `@` (`#18`), draft seed (`#22`)."""
    cards = [
        {
            "id": "char_girl",
            "name": "少女",
            "description": "白衣执伞江南少女，清冷胶片感",
            "reference_image_urls": [],
        }
    ]
    assert match_character_cards_in_prompt("清晨细雨中的江南少女背影", cards) == []
    assert len(match_character_cards_in_prompt("@少女 执伞回眸一笑", cards)) == 1

    storage = _make_local_storage(tmp_path)
    card_img = await storage.put_bytes(
        _solid_png(64, 64, (0, 0, 255)),
        object_key="canvas/c1/char_blue.png",
        content_type="image/png",
    )
    ff_img = await storage.put_bytes(
        _solid_png(64, 64, (255, 0, 0)),
        object_key="canvas/c1/ff_red.png",
        content_type="image/png",
    )
    lf_img = await storage.put_bytes(
        _solid_png(64, 64, (0, 255, 0)),
        object_key="canvas/c1/lf_green.png",
        content_type="image/png",
    )

    captured_vreqs: list[VideoGenerationRequest] = []

    class _CapVideoProvider(VideoGenProvider):
        provider_name = "mock_vid"

        async def generate_video(
            self,
            req: VideoGenerationRequest,
            on_progress: ProgressCallback | None = None,
        ) -> MediaGenerationResult:
            import base64

            captured_vreqs.append(req)
            lf_b64 = base64.b64encode(_solid_png(64, 64, (0, 255, 0))).decode("ascii")
            return MediaGenerationResult(
                provider="mock_vid",
                media_bytes=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
                mime_type="video/mp4",
                model_id=req.model_id,
                metadata={
                    "last_frame_url": f"data:image/png;base64,{lf_b64}",
                    "seed": 88481234,
                    "vendor_task_id": "cgt_draft_001",
                },
            )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'char_fl.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            char_src_node = CanvasNode(
                id="nod_char_src",
                canvas_id="c1",
                node_type="image",
                title="少女三视图",
                status="done",
                output={"url": card_img.public_url, "mime_type": "image/png"},
            )
            cvs = Canvas(
                id="c1",
                title="首尾帧防劫持画布",
                settings={
                    "character_cards": [
                        {
                            "id": "char_girl",
                            "name": "少女",
                            "description": "白衣执伞江南少女",
                            "reference_image_urls": [],
                            "source_node_ids": ["nod_char_src"],
                        }
                    ],
                    "production_bible": {
                        "default_ratio": "9:16",
                        "negative_constraints": "严禁霓虹紫光",
                    },
                },
            )
            n_ff = CanvasNode(
                id="nod_ff",
                canvas_id="c1",
                node_type="image",
                title="首帧红",
                status="done",
                output={"url": ff_img.public_url, "mime_type": "image/png"},
            )
            n_lf = CanvasNode(
                id="nod_lf",
                canvas_id="c1",
                node_type="image",
                title="尾帧绿",
                status="done",
                output={"url": lf_img.public_url, "mime_type": "image/png"},
            )
            n_vid = CanvasNode(
                id="nod_vid",
                canvas_id="c1",
                node_type="video",
                title="过渡镜头",
                status="idle",
                config={"params": {"video_mode": "first_last", "resolution": "480p"}},
            )
            db.add_all([cvs, char_src_node, n_ff, n_lf, n_vid])
            await db.flush()
            # Connect `last_frame` FIRST and `first_frame` SECOND to verify slot-based binding beats array order!
            db.add_all(
                [
                    CanvasEdge(
                        canvas_id="c1",
                        source_node_id=n_lf.id,
                        target_node_id=n_vid.id,
                        edge_meta={"slot": "last_frame"},
                    ),
                    CanvasEdge(
                        canvas_id="c1",
                        source_node_id=n_ff.id,
                        target_node_id=n_vid.id,
                        edge_meta={"slot": "first_frame"},
                    ),
                ]
            )
            await db.commit()

            reg = ModelRegistry(Settings(volcengine_ark_api_key="ark-test", deepseek_api_key="ds-test"))
            reg.register_video("mock_vid", _CapVideoProvider())

            out = await execute_node_directly(
                db=db,
                node=n_vid,
                prompt="@少女 从雨巷缓步走向拱桥",
                models=reg,
                storage=storage,
                model_spec="mock_vid:seedance-test",
                params={"video_mode": "first_last", "resolution": "480p", "is_draft": True},
            )
            assert len(captured_vreqs) == 1
            vreq = captured_vreqs[0]
            assert vreq.ratio == "9:16"
            assert "白衣执伞江南少女" in vreq.prompt
            assert "严禁霓虹紫光" in vreq.prompt
            # Verify `first_frame_url` is RED (`n_ff`), `last_frame_url` is GREEN (`n_lf`), NOT BLUE (`char_src_node`)!
            import base64

            ff_bytes = base64.b64decode(vreq.first_frame_url.split(",", 1)[1])
            lf_bytes = base64.b64decode(vreq.last_frame_url.split(",", 1)[1])
            with Image.open(io.BytesIO(ff_bytes)) as im_ff:
                assert im_ff.getpixel((10, 10))[:3] == (255, 0, 0)
            with Image.open(io.BytesIO(lf_bytes)) as im_lf:
                assert im_lf.getpixel((10, 10))[:3] == (0, 255, 0)
            # Seedance 2.5 TaskTypeConstraint: zero reference_* when frame roles are active
            assert vreq.reference_image_urls == []
            assert vreq.return_last_frame is True
            assert out["seed"] == 88481234
            assert out["vendor_task_id"] == "cgt_draft_001"
            assert out.get("last_frame_url")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cross_resolution_1080p_to_2k_feathered_inpaint_and_multi_mask_union(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pillar 2B: Multi-mask union in `ephemeral_inpaint` (zero `config.params` pollution) + 1080p -> 2K composite."""

    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    monkeypatch.setattr("app.agents.tools.generation_tools._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.direct_runner._safe_publish", _noop_pub)

    storage = _make_local_storage(tmp_path)
    # 1920x1080 pure BLUE original image
    orig_stored = await storage.put_bytes(
        _solid_png(1920, 1080, (0, 0, 255)),
        object_key="canvas/c_inp/orig_1080p.png",
        content_type="image/png",
    )
    # Mask 1 (left patch white) & Mask 2 (right patch white)
    m1_img = Image.new("L", (480, 270), 0)
    m1_img.paste(255, (48, 54, 144, 162))  # x: 10%..30%, y: 20%..60%
    b1 = io.BytesIO()
    m1_img.save(b1, format="PNG")
    m1_stored = await storage.put_bytes(b1.getvalue(), object_key="canvas/c_inp/mask1.png", content_type="image/png")

    m2_img = Image.new("L", (480, 270), 0)
    m2_img.paste(255, (336, 54, 432, 162))  # x: 70%..90%, y: 20%..60%
    b2 = io.BytesIO()
    m2_img.save(b2, format="PNG")
    m2_stored = await storage.put_bytes(b2.getvalue(), object_key="canvas/c_inp/mask2.png", content_type="image/png")

    class _Mock2KRedProvider(ImageGenProvider):
        provider_name = "mock_img"

        async def generate_image(
            self,
            req: ImageGenerationRequest,
            on_progress: ProgressCallback | None = None,
        ) -> MediaGenerationResult:
            # Returns 2K (2560x1440) pure RED image — different pixel size from 1920x1080 source!
            return MediaGenerationResult(
                provider="mock_img",
                media_bytes=_solid_png(2560, 1440, (255, 0, 0)),
                mime_type="image/png",
                model_id=req.model_id,
            )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'inp_2k.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            cvs = Canvas(id="c_inp", title="局部羽化画布")
            run = AgentRun(id="run_inp", canvas_id="c_inp", goal="局部重绘两处", status="running")
            nd = CanvasNode(
                id="nod_base",
                canvas_id="c_inp",
                node_type="image",
                title="原图",
                status="done",
                config={"prompt": "蓝天草地", "params": {"ratio": "16:9", "size": "2K"}},
                output={"url": orig_stored.public_url, "mime_type": "image/png"},
            )
            db.add_all([cvs, run, nd])
            await db.commit()

            aliases = AliasRegistry([nd])
            deps = AgentDeps(
                canvas_id="c_inp",
                db=db,
                models=ModelRegistry(Settings(volcengine_ark_api_key="ark-test", deepseek_api_key="ds-test")),
                storage=storage,
                run_id="run_inp",
                generation_mode="auto",
                allow_sandbox=True,
                aliases=aliases,
                spatial_annotations=[
                    {
                        "kind": "rect",
                        "node_id": "nod_base",
                        "mask_url": m1_stored.public_url,
                        "bbox_norm": {"x": 0.1, "y": 0.2, "w": 0.2, "h": 0.4},
                        "note": "左处加白鸽",
                    },
                    {
                        "kind": "rect",
                        "node_id": "nod_base",
                        "mask_url": m2_stored.public_url,
                        "bbox_norm": {"x": 0.7, "y": 0.2, "w": 0.2, "h": 0.4},
                        "note": "右处加灯笼",
                    },
                ],
            )
            await generate(
                _dummy_ctx(deps),
                items=[{"target": aliases.alias_of(nd.id), "prompt": "局部添加白鸽与红灯笼"}],
            )
            await db.refresh(nd)
            # Zero permanent mask pollution on `nd.config["params"]`!
            assert "mask_url" not in (nd.config or {}).get("params", {})
            assert "mask_bbox_pct" not in (nd.config or {}).get("params", {})

            ti = await db.scalar(select(TaskItem).where(TaskItem.run_id == "run_inp"))
            assert ti is not None
            eph = (ti.result_payload or {}).get("ephemeral_inpaint")
            assert isinstance(eph, dict) and eph.get("mask_url")

            reg = ModelRegistry(Settings(volcengine_ark_api_key="ark-test", deepseek_api_key="ds-test"))
            reg.register_image("mock_img", _Mock2KRedProvider())
            res_out = await execute_node_directly(
                db=db,
                node=nd,
                prompt=ti.instruction,
                models=reg,
                storage=storage,
                model_spec="mock_img:seedream-2k",
                params={"ratio": "16:9", "size": "2K"},
                ephemeral_inpaint=eph,
            )
            rel_key = res_out["url"].split("/static/storage/", 1)[1]
            out_bytes = (tmp_path / "storage" / rel_key).read_bytes()
            with Image.open(io.BytesIO(out_bytes)) as out_im:
                assert out_im.size == (2560, 1440)  # Target 2K resolution preserved!
                # Unmasked bottom-center pixel stays 100% pure BLUE (zero drift)
                assert out_im.getpixel((1280, 1200))[:3] == (0, 0, 255)
                # Both masked interiors (left ~20%, right ~80% at y ~40%) are pure RED!
                assert out_im.getpixel((512, 576))[:3] == (255, 0, 0)
                assert out_im.getpixel((2048, 576))[:3] == (255, 0, 0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lockfree_mixed_batch_studio_ops_vertical_rough_cut_and_lossless_revert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pillar 2C & 3C: Mixed-batch `extract_video_frame` -> `create_node` -> `connect` -> `image_process`
    -> `pin` -> `upsert_production_bible` -> `reply_comment` -> `save_template`, 9:16 rough-cut, and revert.
    """
    published: list[tuple[str, str]] = []

    async def _cap_pub(cid: str, ev: Any) -> str:
        published.append((cid, getattr(ev, "type", "")))
        return "1-0"

    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", _cap_pub)
    monkeypatch.setattr("app.agents.ops.changeset._safe_publish", _cap_pub)
    monkeypatch.setattr("app.core.redis.publish_canvas_event", _cap_pub)

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    storage = _make_local_storage(tmp_path)

    # Synthesize a 1.2s 9:16 vertical MP4 (360x640) + a 2.8s WAV voiceover (longer than video!)
    v_vertical = tmp_path / "vert_9_16.mp4"
    subprocess.run(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "color=c=teal:s=360x640:d=1.2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(v_vertical),
        ],
        capture_output=True,
        check=True,
    )
    vo_long = tmp_path / "vo_2_8s.wav"
    subprocess.run(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=520:duration=2.8",
            str(vo_long),
        ],
        capture_output=True,
        check=True,
    )

    s_vert = await storage.put_bytes(
        v_vertical.read_bytes(),
        object_key="canvas/c_stu/vert.mp4",
        content_type="video/mp4",
    )
    s_vo = await storage.put_bytes(
        vo_long.read_bytes(),
        object_key="canvas/c_stu/vo.wav",
        content_type="audio/wav",
    )
    s_grid = await storage.put_bytes(
        _solid_png(400, 400, (120, 80, 200)),
        object_key="canvas/c_stu/grid400.png",
        content_type="image/png",
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'studio_mix.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            usr = User(id="usr_1", username="u_stu_1", nickname="StuUser", password_hash="x")
            db.add(usr)
            await db.flush()
            cvs = Canvas(
                id="c_stu",
                user_id="usr_1",
                title="后期工坊画布",
                settings={
                    "comments": [
                        {
                            "id": "cmt_1",
                            "x": 100.0,
                            "y": 120.0,
                            "text": "这镜结尾需要顺接下一镜",
                            "author": "导演",
                            "resolved": False,
                            "replies": [],
                        }
                    ],
                    "character_cards": [
                        {
                            "id": "char_concurrent",
                            "name": "林晚",
                            "description": "另一线程并发创建的角色卡",
                            "reference_image_urls": [],
                        }
                    ],
                },
            )
            run = AgentRun(id="run_stu", canvas_id="c_stu", goal="混合工坊批处理", status="running")
            n_vid = CanvasNode(
                id="nod_v1",
                canvas_id="c_stu",
                node_type="video",
                title="第一镜竖屏",
                status="done",
                output={
                    "url": s_vert.public_url,
                    "object_key": s_vert.object_key,
                    "mime_type": "video/mp4",
                    "ratio": "9:16",
                },
            )
            n_vo = CanvasNode(
                id="nod_vo",
                canvas_id="c_stu",
                node_type="audio",
                title="长旁白",
                status="done",
                output={
                    "url": s_vo.public_url,
                    "object_key": s_vo.object_key,
                    "mime_type": "audio/wav",
                },
            )
            n_grid = CanvasNode(
                id="nod_grid",
                canvas_id="c_stu",
                node_type="image",
                title="四宫格分镜表",
                status="done",
                output={
                    "url": s_grid.public_url,
                    "object_key": s_grid.object_key,
                    "mime_type": "image/png",
                },
            )
            db.add_all([cvs, run, n_vid, n_vo, n_grid])
            await db.commit()

            aliases = AliasRegistry([n_vid, n_vo, n_grid])
            deps = AgentDeps(
                canvas_id="c_stu",
                db=db,
                models=ModelRegistry(Settings()),
                storage=storage,
                run_id="run_stu",
                aliases=aliases,
            )

            # 1) 9:16 vertical rough-cut with 2.8s VO > 1.2s clip -> auto 720x1280 & freeze-frame pad >= 2.6s!
            rc_res = await export_storyboard_rough_cut(
                db=db,
                canvas=cvs,
                payload=RoughCutExportRequest(
                    video_node_ids=[n_vid.id],
                    audio_node_id=n_vo.id,
                    resolution="720p",
                    ratio="auto",
                    save_to_canvas=False,
                ),
                requester_user_id="usr_1",
                storage=storage,
            )
            assert rc_res["duration_seconds"] >= 2.5
            rc_key = rc_res["url"].split("/static/storage/", 1)[1]
            probe = subprocess.run(
                [ffmpeg_exe, "-hide_banner", "-i", str(tmp_path / "storage" / rc_key)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert "720x1280" in probe.stderr

            # 2) Single mixed `canvas_ops` batch chaining studio `ref` -> `create_node` -> `connect(slot)`!
            batch_out = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "extract_video_frame",
                        "target": aliases.alias_of(n_vid.id),
                        "which": "last",
                        "ref": "shot1_tail",
                        "title": "第1镜尾帧",
                    },
                    {
                        "op": "create_node",
                        "node_type": "video",
                        "ref": "shot2_vid",
                        "title": "第二镜续拍",
                        "right_of": "shot1_tail",
                    },
                    {
                        "op": "connect",
                        "source": "shot1_tail",
                        "target": "shot2_vid",
                        "slot": "first_frame",
                    },
                    {
                        "op": "image_process",
                        "target": aliases.alias_of(n_grid.id),
                        "mode": "split_grid",
                        "grid": "2x2",
                        "refs": ["g1", "g2", "g3", "g4"],
                    },
                    {
                        "op": "pin",
                        "targets": [aliases.alias_of(n_vid.id)],
                        "pin_colors": ["green", "violet"],
                    },
                    {
                        "op": "upsert_production_bible",
                        "default_ratio": "9:16",
                        "visual_style": "东方水墨悬疑",
                    },
                    {
                        "op": "reply_comment",
                        "comment_id": "cmt_1",
                        "text": "已提取尾帧并连入第二镜首帧槽位",
                        "resolve": True,
                    },
                    {
                        "op": "upsert_character_card",
                        "name": "沈墨",
                        "description": "玄甲统领",
                        "source_node_ids": ["shot1_tail"],
                    },
                    {
                        "op": "save_template",
                        "targets": ["shot1_tail", "shot2_vid"],
                        "name": "尾帧续拍微模板",
                        "space_type": "personal",
                    },
                ],
            )
            assert batch_out["ok"] is True
            assert "视频抽帧" in batch_out["summary"]
            assert "新建第二镜续拍" in batch_out["summary"]
            await db.refresh(n_vid)
            assert (n_vid.config or {}).get("pin_colors") == ["emerald", "purple"]

            slotted_edge = await db.scalar(
                select(CanvasEdge).where(
                    CanvasEdge.canvas_id == "c_stu",
                    CanvasEdge.target_node_id == deps.aliases.resolve("shot2_vid"),
                )
            )
            assert slotted_edge is not None
            assert (slotted_edge.edge_meta or {}).get("slot") == "first_frame"

            # Simulate another collaborator adding a 3rd character card concurrently BEFORE revert!
            await db.refresh(cvs)
            s_cur = dict(cvs.settings or {})
            cards_now = list(s_cur.get("character_cards") or [])
            cards_now.append(
                {
                    "id": "char_collab_after",
                    "name": "苏青",
                    "description": "并发新增女侠",
                    "reference_image_urls": [],
                }
            )
            s_cur["character_cards"] = cards_now
            cvs.settings = s_cur
            flag_modified(cvs, "settings")

            run.status = "completed"
            run.state = {"changeset": deps.changeset}
            flag_modified(run, "state")
            await db.commit()

            # 3) Lossless `revert_run_changeset` preserves concurrent `char_collab_after` & `char_concurrent`!
            published.clear()
            rev_res = await revert_run_changeset(db=db, run=run)
            assert rev_res["reverted"] >= 6
            assert rev_res["skipped"] == []
            await db.refresh(cvs)
            after_settings = dict(cvs.settings or {})
            assert after_settings.get("production_bible") is None
            cmt_after = after_settings["comments"][0]
            assert cmt_after["resolved"] is False
            assert cmt_after["replies"] == []
            remaining_names = {c["name"] for c in after_settings.get("character_cards") or []}
            assert remaining_names == {"林晚", "苏青"}
            assert ("c_stu", "canvas.character_cards.updated") in published
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_multi_team_asset_isolation_smart_selective_cascade_and_fanin_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pillar 3: Cross-team `assets` isolation, SSRF guard, `ask_specs` block, selective skip & fan-in recovery."""

    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    async def _false_coro(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr("app.agents.tools.canvas_tools._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.approvals._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.recovery._safe_publish", _noop_pub)
    monkeypatch.setattr("app.core.redis.is_node_locked", _false_coro)
    monkeypatch.setattr("app.core.redis.is_run_cancelled", _false_coro)
    monkeypatch.setattr("app.orchestration.recovery.is_node_locked", _false_coro)
    monkeypatch.setattr("app.orchestration.recovery.is_run_lease_held", _false_coro)

    enqueued_jobs: list[tuple[str, tuple[Any, ...]]] = []

    class _DummyPool:
        async def enqueue_job(self, fn: str, *args: Any, **_kw: Any) -> None:
            enqueued_jobs.append((fn, args))

    async def _get_pool() -> _DummyPool:
        return _DummyPool()

    monkeypatch.setattr("app.orchestration.approvals.get_arq_pool", _get_pool)
    monkeypatch.setattr("app.orchestration.recovery.get_arq_pool", _get_pool)

    # 1) SSRF guard blocks loopback, link-local IMDS, and file:// schemes
    for bad_url in (
        "file:///C:/Windows/win.ini",
        "http://127.0.0.1:8000/api/v1/health",
        "http://169.254.169.254/latest/meta-data/",
    ):
        with pytest.raises(ValueError):
            validate_safe_studio_url(bad_url)

    # 2) Persistent entity_links & dual-state edited prompt on Blackboard
    n_dup1 = CanvasNode(
        id="nod_d1",
        canvas_id="c_sec",
        node_type="image",
        title="图片",
        status="done",
        config={"prompt": "用户刚手改的新赛博雨夜提示词"},
        output={
            "url": "http://testserver/static/storage/v1.png",
            "prompt": "旧提示词",
            "media_caption": "旧版画面摘要",
            "media_caption_url": "http://testserver/static/storage/v2_other.png",  # mismatched!
        },
    )
    reg_al = AliasRegistry([n_dup1])
    al_d1 = reg_al.alias_of("nod_d1")
    cleaned_txt, ent_links = sanitize_reply_aliases_with_links(f"已为您更新 {al_d1}！", reg_al)
    assert cleaned_txt == "已为您更新 [图片]！"
    assert ent_links == [{"title": "图片", "node_id": "nod_d1", "occ": 0}]

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'sec_rec.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            u_a = User(id="usr_a", username="alice", nickname="Alice", email="a@test.com", password_hash="x")
            u_b = User(id="usr_b", username="bob", nickname="Bob", email="b@test.com", password_hash="x")
            t_a = Team(id="team_a", name="Team Alpha", owner_id="usr_a")
            t_b = Team(id="team_b", name="Team Beta", owner_id="usr_b")
            tm_a = TeamMember(team_id="team_a", user_id="usr_a", role="owner")
            tm_b = TeamMember(team_id="team_b", user_id="usr_b", role="owner")
            cvs_a = Canvas(
                id="c_sec",
                user_id="usr_a",
                space_type="team",
                team_id="team_a",
                title="A团队画布",
            )
            asset_team_a = Asset(
                id="ast_alpha",
                media_type="image",
                storage_provider="local",
                object_key="a.png",
                public_url="http://testserver/a.png",
                meta={
                    "user_id": "usr_other_a",
                    "space_type": "team",
                    "team_id": "team_a",
                    "saved": True,
                    "title": "赛博女主定妆立绘",
                },
            )
            asset_team_b_secret = Asset(
                id="ast_beta_secret",
                media_type="image",
                storage_provider="local",
                object_key="b.png",
                public_url="http://testserver/b.png",
                meta={
                    "user_id": "usr_b",
                    "space_type": "team",
                    "team_id": "team_b",
                    "saved": True,
                    "title": "赛博女主绝密商业原画",
                },
            )
            db.add_all([u_a, u_b, t_a, t_b, tm_a, tm_b, cvs_a, n_dup1, asset_team_a, asset_team_b_secret])
            await db.commit()

            # Dual-state prompt is visible AND stale mismatched `media_caption` is suppressed!
            bb_str, *_ = await build_canvas_blackboard(
                db=db,
                canvas_id="c_sec",
                canvas=cvs_a,
                thread_id=None,
                focus_text="",
                selected_node_ids=["nod_d1"],
            )
            assert "用户刚手改的新赛博雨夜提示词" in bb_str
            assert "旧版画面摘要" not in bb_str

            deps = AgentDeps(
                canvas_id="c_sec",
                db=db,
                models=ModelRegistry(Settings(volcengine_ark_api_key="ark-test", deepseek_api_key="ds-test")),
                storage=_make_local_storage(tmp_path),
                requester_user_id="usr_a",
                run_id="run_sec",
                allow_sandbox=True,
                aliases=reg_al,
            )
            # CJK bigram query matches "赛博女主定妆" in Team A while strictly excluding Team B's secret asset!
            sw_out = await search_workspace(_dummy_ctx(deps), scope="assets", query="赛博女主定妆")
            assert "ast_alpha" in sw_out
            assert "ast_beta_secret" not in sw_out

            # `ask_specs` sets `pending_spec_confirmation` and blocks premature same-turn `generate`!
            await ui_action(
                _dummy_ctx(deps),
                kind="ask_specs",
                questions=[
                    SpecQuestionItem(
                        id="ratio",
                        header="画幅比例",
                        question="请选择短片画幅",
                        options=[SpecOptionItem(label="9:16 竖屏"), SpecOptionItem(label="16:9 横屏")],
                    )
                ],
            )
            assert deps.pending_spec_confirmation is True
            gen_blocked = await generate(
                _dummy_ctx(deps),
                items=[{"target": al_d1, "prompt": "抢跑生图"}],
            )
            assert "ask_specs" in gen_blocked or "规格确认" in gen_blocked

            # 3) Selective Approval Cascade: skipping Keyframe A cascades to Video V while approving Keyframe B!
            k_a = CanvasNode(id="nod_ka", canvas_id="c_sec", node_type="image", title="关键帧A", status="needs_review")
            k_b = CanvasNode(id="nod_kb", canvas_id="c_sec", node_type="image", title="关键帧B", status="needs_review")
            v_dep = CanvasNode(
                id="nod_vdep", canvas_id="c_sec", node_type="video", title="依赖A的视频", status="needs_review"
            )
            run_ap = AgentRun(
                id="run_sel_ap",
                canvas_id="c_sec",
                goal="分节点勾选测试",
                status="waiting_approval",
                state={"unapproved_spent_cny": 4.2},
            )
            t_ka = TaskItem(
                id="tsk_ka",
                canvas_id="c_sec",
                run_id="run_sel_ap",
                title="关键帧A",
                instruction="生成关键帧A",
                assigned_agent="image_agent",
                target_node_id="nod_ka",
                status="pending",
                result_payload={"awaiting_approval": True, "estimated_cny": 0.2},
            )
            t_kb = TaskItem(
                id="tsk_kb",
                canvas_id="c_sec",
                run_id="run_sel_ap",
                title="关键帧B",
                instruction="生成关键帧B",
                assigned_agent="image_agent",
                target_node_id="nod_kb",
                status="pending",
                result_payload={"awaiting_approval": True, "estimated_cny": 0.2},
            )
            t_vdep = TaskItem(
                id="tsk_vdep",
                canvas_id="c_sec",
                run_id="run_sel_ap",
                title="依赖A的视频",
                instruction="生成依赖A的视频",
                assigned_agent="video_agent",
                target_node_id="nod_vdep",
                status="pending",
                depends_on=["tsk_ka"],
                result_payload={"awaiting_approval": True, "estimated_cny": 3.5},
            )
            db.add_all([k_a, k_b, v_dep, run_ap, t_ka, t_kb, t_vdep])
            await db.commit()

            approved = await approve_run_pending_generations(
                db=db,
                run=run_ap,
                skipped_task_ids=["tsk_ka"],
            )
            assert approved == ["tsk_kb"]
            await db.refresh(t_ka)
            await db.refresh(t_vdep)
            await db.refresh(t_kb)
            await db.refresh(k_a)
            await db.refresh(v_dep)
            await db.refresh(run_ap)
            assert t_ka.status == "cancelled"
            assert t_vdep.status == "cancelled"  # cascaded!
            assert t_kb.status == "ready"
            from app.orchestration.generation_outcomes import generation_outcomes, skipped_in_batch

            assert (await generation_outcomes(db, run_ap.id))["skipped"] == 2
            note = await skipped_in_batch(db, run_ap.id, approved)
            assert "2 项已跳过" in note and "原审批已结束" in note
            assert t_ka.title in note and t_vdep.title in note
            assert await skipped_in_batch(db, run_ap.id, ["unrelated"]) == ""
            assert k_a.status == "idle"  # cleared `needs_review` yellow badge!
            assert v_dep.status == "idle"
            assert (run_ap.state or {}).get("unapproved_spent_cny") == 0.0

            # 4) `recover_orphaned_work`: promotes stranded `pending` fan-in task & heals >10m orphan `generating` node!
            stale_ts = datetime.now(UTC) - timedelta(minutes=15)
            orphan_manual = CanvasNode(
                id="nod_orphan_gen",
                canvas_id="c_sec",
                node_type="image",
                title="手动崩溃残留节点",
                status="generating",
                updated_at=stale_ts,
            )
            run_wg = AgentRun(
                id="run_fanin_wg",
                canvas_id="c_sec",
                goal="扇入恢复测试",
                status="waiting_generation",
                updated_at=stale_ts,
            )
            t_up_done = TaskItem(
                id="tsk_up_done",
                canvas_id="c_sec",
                run_id="run_fanin_wg",
                title="已完成上游",
                instruction="生成上游",
                assigned_agent="image_agent",
                status="completed",
                updated_at=stale_ts,
            )
            t_fanin_stuck = TaskItem(
                id="tsk_fanin_stuck",
                canvas_id="c_sec",
                run_id="run_fanin_wg",
                title="卡在pending的下游任务",
                instruction="生成下游",
                assigned_agent="video_agent",
                status="pending",
                depends_on=["tsk_up_done"],
                updated_at=stale_ts,
            )
            db.add_all([orphan_manual, run_wg, t_up_done, t_fanin_stuck])
            await db.commit()

            monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
            enqueued_jobs.clear()
            await recover_orphaned_work()

            async with maker() as db2:
                healed_nd = await db2.get(CanvasNode, "nod_orphan_gen")
                promoted_t = await db2.get(TaskItem, "tsk_fanin_stuck")
                assert healed_nd is not None and healed_nd.status == "failed"
                assert promoted_t is not None and promoted_t.status == "ready"
                assert any(
                    fn == "job_execute_generation_task" and args == ("tsk_fanin_stuck",) for fn, args in enqueued_jobs
                )
    finally:
        await engine.dispose()
