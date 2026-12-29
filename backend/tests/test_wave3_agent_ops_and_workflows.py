"""Regression tests for Track W3-BE: Wave 1.2/1.4 Agent ops wiring & Wave 3 Agent upgrades."""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import imageio_ffmpeg
import pytest
from PIL import Image
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry, sanitize_reply_aliases_with_links
from app.agents.context import (
    _OLD_OBS_PRUNE_MARKER,
    build_canvas_blackboard_and_diff,
    prune_large_run_observations,
)
from app.agents.deps import AgentDeps
from app.agents.ops.batch_executor import (
    _NODE_HEADER_CLEARANCE_H,
    _compute_header_aware_semantic_position,
    _find_header_aware_pos,
    _orm_node_to_media_ref_info,
    _vspec_to_media_ref_info,
    execute_canvas_ops_batch,
)
from app.agents.ops.changeset import revert_run_changeset
from app.agents.ops.connection_validator import validate_agent_connection
from app.agents.ops.serializers import (
    DEFAULT_NODE_MODELS,
    NODE_MODEL_CATALOG,
    normalize_node_model_spec,
    resolve_smart_default_node_model,
)
from app.agents.prompt import CANVAS_AGENT_SYSTEM_PROMPT
from app.agents.skills import SKILL_CARDS
from app.agents.tools import canvas_tools as canvas_tools_mod
from app.agents.tools.canvas_tools import (
    _has_volcengine_speech_creds,
    _run_native_video_audio_review,
    ui_action,
)
from app.agents.tools.canvas_tools import (
    inspect as inspect_tool,
)
from app.agents.tools.generation_tools import (
    _has_any_media_provider_key,
    _modality_lacks_any_provider_key,
    generate,
)
from app.agents.tools.workspace_tools import load_skill
from app.core.config import Settings
from app.models import Base
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.user import User
from app.orchestration.session_runner import _extract_unpruned_loaded_skills
from app.providers.base import ASRTranscriptChunk, TextGenerationResult
from app.providers.registry import ModelRegistry
from app.storage.local import LocalStorageProvider


def _fake_ctx(deps: AgentDeps, tool_call_id: str = "tc_w3") -> Any:
    return SimpleNamespace(deps=deps, tool_call_id=tool_call_id)


def _synth_mp4_with_audio_bytes(duration_sec: float = 2.0) -> bytes:
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as td:
        out_p = Path(td) / "sample.mp4"
        cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x2266AA:s=320x180:d={duration_sec}:r=24",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration_sec}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            str(out_p),
        ]
        subprocess.run(cmd, capture_output=True, text=True, check=True)
        return out_p.read_bytes()


def _synth_png_bytes(w: int = 128, h: int = 128, color: tuple[int, int, int] = (40, 120, 210)) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "img.png"
        Image.new("RGB", (w, h), color).save(p, format="PNG")
        return p.read_bytes()


async def _init_db(tmp_path: Path, name: str):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


# ---------------------------------------------------------------------------
# 1. `extract_audio` single-batch chaining + upload provenance inheritance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_audio_same_batch_chaining_and_upload_provenance(tmp_path: Path) -> None:
    engine, maker = await _init_db(tmp_path, "extract_audio.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        mp4_bytes = _synth_mp4_with_audio_bytes(2.0)
        png_bytes = _synth_png_bytes(160, 160)
        stored_vid = await storage.put_bytes(mp4_bytes, object_key="canvas/cvs_ea/src.mp4", content_type="video/mp4")
        stored_img = await storage.put_bytes(png_bytes, object_key="canvas/cvs_ea/src.png", content_type="image/png")

        async with maker() as db:
            user = User(
                id="usr_ea",
                username="ea_user",
                nickname="EA",
                email="ea@test.com",
                password_hash="x",
            )
            canvas = Canvas(id="cvs_ea", user_id=user.id, title="Extract Audio Test")
            src_vid = CanvasNode(
                id="nod_src_vid",
                canvas_id=canvas.id,
                node_type="video",
                title="萌娃原视频",
                status="done",
                execution_mode="manual",
                position_x=100.0,
                position_y=120.0,
                config={
                    "prompt": "本地上传视频",
                    "params": {"is_uploaded": True, "source": "upload", "duration": 5},
                },
                output={
                    "url": stored_vid.public_url,
                    "object_key": stored_vid.object_key,
                    "mime_type": "video/mp4",
                    "source": "upload",
                    "duration": 2.0,
                    "resolution": "180p",
                    "active_version": 1,
                    "versions": [{"version": 1, "url": stored_vid.public_url, "source": "upload"}],
                },
                version=1,
            )
            src_img = CanvasNode(
                id="nod_src_img",
                canvas_id=canvas.id,
                node_type="image",
                title="萌娃原图",
                status="done",
                execution_mode="manual",
                position_x=100.0,
                position_y=480.0,
                config={"prompt": "本地上传图", "params": {"is_uploaded": True, "source": "upload"}},
                output={
                    "url": stored_img.public_url,
                    "object_key": stored_img.object_key,
                    "mime_type": "image/png",
                    "source": "upload",
                    "width": 160,
                    "height": 160,
                    "active_version": 1,
                    "versions": [{"version": 1, "url": stored_img.public_url, "source": "upload"}],
                },
                version=1,
            )
            svg_vid = CanvasNode(
                id="nod_svg_vid",
                canvas_id=canvas.id,
                node_type="video",
                title="占位视频",
                status="done",
                execution_mode="agent",
                config={},
                output={"url": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=", "mime_type": "image/svg+xml"},
                version=1,
            )
            db.add_all([user, canvas, src_vid, src_img, svg_vid])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds", dashscope_api_key="ds-ok")),
                storage=storage,
                requester_user_id=user.id,
            )
            for nd in (src_vid, src_img, svg_vid):
                deps.aliases.register_node(nd)

            # Single-batch chaining: audio_clip(extract_audio) -> create_node(qwen3-tts-vc) -> connect
            # + video_clip(extract_audio) + video_clip(trim save_as_new) + image_process(crop save_as_new)
            res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "audio_clip",
                        "mode": "extract_audio",
                        "target": deps.aliases.alias_of(src_vid.id),
                        "start_sec": 0.0,
                        "end_sec": 1.5,
                        "output_format": "wav",
                        "ref": "extracted_wav",
                        "title": "萌娃清晰人声",
                    },
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "clone_voice",
                        "title": "复刻配音",
                        "model": "dashscope:qwen3-tts-vc-2026-01-22",
                        "prompt": "明天取消上班！",
                    },
                    {
                        "op": "connect",
                        "source": "extracted_wav",
                        "target": "clone_voice",
                        "slot": "reference",
                    },
                    {
                        "op": "video_clip",
                        "mode": "extract_audio",
                        "target": deps.aliases.alias_of(src_vid.id),
                        "start_sec": 0.2,
                        "end_sec": 1.4,
                        "output_format": "wav",
                        "ref": "vc_extracted_wav",
                    },
                    {
                        "op": "video_clip",
                        "mode": "trim",
                        "target": deps.aliases.alias_of(src_vid.id),
                        "start_sec": 0.0,
                        "end_sec": 1.0,
                        "save_as_new": True,
                        "ref": "trimmed_vid",
                    },
                    {
                        "op": "image_process",
                        "mode": "crop",
                        "target": deps.aliases.alias_of(src_img.id),
                        "crop_pct": {"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8},
                        "save_as_new": True,
                        "ref": "cropped_img",
                    },
                    {
                        "op": "audio_clip",
                        "mode": "extract_audio",
                        "target": deps.aliases.alias_of(svg_vid.id),
                    },
                ],
            )
            assert res["ok"] is True
            assert "萌娃清晰人声" in res["results_text"]
            assert "已连接" in res["results_text"]
            assert "尚未生成真实视频文件" in res["results_text"]

            # Source video was NEVER mutated by `extract_audio`
            await db.refresh(src_vid)
            assert src_vid.version == 1

            # Both extracted audio nodes are valid `audio` nodes inheriting upload provenance
            ea_nd = await db.get(CanvasNode, deps.aliases.resolve("extracted_wav"))
            vc_ea_nd = await db.get(CanvasNode, deps.aliases.resolve("vc_extracted_wav"))
            trim_nd = await db.get(CanvasNode, deps.aliases.resolve("trimmed_vid"))
            crop_nd = await db.get(CanvasNode, deps.aliases.resolve("cropped_img"))
            clone_nd = await db.get(CanvasNode, deps.aliases.resolve("clone_voice"))
            assert ea_nd and ea_nd.node_type == "audio" and ea_nd.status == "done"
            assert vc_ea_nd and vc_ea_nd.node_type == "audio" and vc_ea_nd.status == "done"
            assert ea_nd.output.get("source") == "upload"
            assert (ea_nd.config.get("params") or {}).get("is_uploaded") is True
            assert trim_nd and trim_nd.output.get("source") == "upload"
            assert (trim_nd.config.get("params") or {}).get("is_uploaded") is True
            assert crop_nd and crop_nd.output.get("source") == "upload"
            assert (crop_nd.config.get("params") or {}).get("is_uploaded") is True
            assert clone_nd and clone_nd.config.get("model") == "dashscope:qwen3-tts-vc-realtime-2026-01-15"

            # Verify edge extracted_wav -> clone_voice exists and provenance edge is marked `derived`!
            edges = list((await db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == canvas.id))).all())
            assert any(e.source_node_id == ea_nd.id and e.target_node_id == clone_nd.id for e in edges)
            derived_edges = [
                e for e in edges if e.source_node_id == src_vid.id and e.target_node_id in (ea_nd.id, vc_ea_nd.id)
            ]
            assert len(derived_edges) == 2
            assert all((e.edge_meta or {}).get("relation") == "derived" for e in derived_edges)

            # Asset.meta on extracted audio inherits upload provenance too
            ea_ast = await db.get(Asset, ea_nd.output.get("asset_id"))
            vc_ea_ast = await db.get(Asset, vc_ea_nd.output.get("asset_id"))
            assert ea_ast and (ea_ast.meta or {}).get("source") == "upload"
            assert (ea_ast.meta or {}).get("is_uploaded") is True
            assert vc_ea_ast and (vc_ea_ast.meta or {}).get("source") == "upload"
            assert (vc_ea_ast.meta or {}).get("is_uploaded") is True
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 2. `connection_validator` voice-clone rules + brand-new audio default purpose
# ---------------------------------------------------------------------------


def test_connection_validator_voice_clone_and_unset_audio_purpose() -> None:
    vid = CanvasNode(id="v1", canvas_id="c", node_type="video", title="视频", config={}, output={})
    img = CanvasNode(id="i1", canvas_id="c", node_type="image", title="图片", config={}, output={})
    aud1 = CanvasNode(id="a1", canvas_id="c", node_type="audio", title="人声1", config={}, output={})
    aud2 = CanvasNode(id="a2", canvas_id="c", node_type="audio", title="人声2", config={}, output={})

    for model_spec in (
        "dashscope:cosyvoice-v3-flash",
        "dashscope:cosyvoice-v3-plus",
        "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "dashscope:qwen3-tts-vc-2026-01-22",
        "volcengine:seed-icl-2.0",
    ):
        vc_target = CanvasNode(
            id="vc_t",
            canvas_id="c",
            node_type="audio",
            title="克隆配音",
            config={"model": model_spec, "params": {}},
            output={},
        )
        # Reject video & image with actionable `extract_audio` hint
        r_vid = validate_agent_connection(source=vid, target=vc_target, all_nodes=[vid, vc_target], all_edges=[])
        assert not r_vid.ok and "extract_audio" in (r_vid.reason or "")

        r_img = validate_agent_connection(source=img, target=vc_target, all_nodes=[img, vc_target], all_edges=[])
        assert not r_img.ok and "不支持接入参考图片" in (r_img.reason or "") and "参考音频" in (r_img.reason or "")

        # Allow 1st audio -> voice clone and force purpose='voice' + audio_task_type='generate'
        r_a1 = validate_agent_connection(source=aud1, target=vc_target, all_nodes=[aud1, vc_target], all_edges=[])
        assert r_a1.ok
        assert r_a1.target_params_patch.get("purpose") == "voice"
        assert r_a1.target_params_patch.get("audio_task_type") == "generate"

        # Stale audio_task_type='dubbing' on a voice-clone node is reset to 'generate'
        vc_stale = CanvasNode(
            id="vc_stale",
            canvas_id="c",
            node_type="audio",
            title="旧任务类型复刻",
            config={"model": model_spec, "params": {"purpose": "voice", "audio_task_type": "dubbing"}},
            output={},
        )
        r_stale = validate_agent_connection(source=aud1, target=vc_stale, all_nodes=[aud1, vc_stale], all_edges=[])
        assert r_stale.ok and r_stale.target_params_patch.get("audio_task_type") == "generate"

        # Incoming `derived` provenance edge (`video -> audio`) does NOT pollute generation input counts
        e_derived = CanvasEdge(
            id="e_der",
            canvas_id="c",
            source_node_id=vid.id,
            target_node_id=vc_target.id,
            edge_meta={"relation": "derived"},
        )
        r_with_derived = validate_agent_connection(
            source=aud1,
            target=vc_target,
            all_nodes=[vid, aud1, vc_target],
            all_edges=[e_derived],
        )
        assert r_with_derived.ok

        # Reject 2nd audio (max_aud = 1)
        e1 = CanvasEdge(id="e1", canvas_id="c", source_node_id=aud1.id, target_node_id=vc_target.id)
        r_a2 = validate_agent_connection(
            source=aud2, target=vc_target, all_nodes=[aud1, aud2, vc_target], all_edges=[e1]
        )
        assert not r_a2.ok and "1 段" in (r_a2.reason or "")

    # Brand-new Seed Audio 1.0 node with unset purpose defaults to voice on audio -> audio
    fresh_aud = CanvasNode(
        id="a_fresh",
        canvas_id="c",
        node_type="audio",
        title="新建音频",
        config={"model": "volcengine:seed-audio-1.0", "params": {}},
        output={},
    )
    r_fresh = validate_agent_connection(source=aud1, target=fresh_aud, all_nodes=[aud1, fresh_aud], all_edges=[])
    assert r_fresh.ok and r_fresh.target_params_patch.get("purpose") == "voice"

    # Explicit purpose='music' on Seed Audio 1.0 STILL rejects audio -> audio
    music_aud = CanvasNode(
        id="a_music",
        canvas_id="c",
        node_type="audio",
        title="纯配乐",
        config={"model": "volcengine:seed-audio-1.0", "params": {"purpose": "music"}},
        output={},
    )
    r_music = validate_agent_connection(source=aud1, target=music_aud, all_nodes=[aud1, music_aud], all_edges=[])
    assert not r_music.ok


# ---------------------------------------------------------------------------
# 3. `context.py` upload provenance & compact metadata flags
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_upload_provenance_and_metadata_flags(tmp_path: Path) -> None:
    engine, maker = await _init_db(tmp_path, "ctx_flags.db")
    try:
        async with maker() as db:
            user = User(id="u_ctx", username="uctx", nickname="U", email="u@c.com", password_hash="x")
            canvas = Canvas(id="cvs_ctx", user_id=user.id, title="Ctx Flags")
            up_vid = CanvasNode(
                id="nod_up",
                canvas_id=canvas.id,
                node_type="video",
                title="本地实拍视频",
                status="done",
                config={"params": {"is_uploaded": True, "duration": 5, "resolution": "480p"}},
                output={
                    "url": "http://testserver/static/up.mp4",
                    "source": "upload",
                    "duration": 29.0,
                    "resolution": "1080p",
                    "ratio": "9:16",
                    "active_version": 1,
                    "versions": [{"version": 1, "url": "http://testserver/static/up.mp4", "source": "upload"}],
                },
                version=1,
            )
            ark_img = CanvasNode(
                id="nod_ark",
                canvas_id=canvas.id,
                node_type="image",
                title="方舟原图",
                status="done",
                config={"model": "volcengine:doubao-seedream-5-5-261028"},
                output={
                    "url": "http://testserver/static/ark.png",
                    "source": "generated",
                    "generation_provider": "volcengine",
                    "vendor_task_id": "cgt-123",
                    "media_anchors": {"kind": "video", "scene_cuts_sec": [1.0]},
                    "active_version": 2,
                    "versions": [
                        {"version": 1, "url": "http://testserver/static/ark1.png"},
                        {
                            "version": 2,
                            "url": "http://testserver/static/ark.png",
                            "generation_provider": "volcengine",
                            "vendor_task_id": "cgt-123",
                        },
                    ],
                },
                version=2,
            )
            tl_node = CanvasNode(
                id="nod_tl",
                canvas_id=canvas.id,
                node_type="video",
                title="时间轴工程",
                status="done",
                config={
                    "timeline_spec": {
                        "version": 1,
                        "revision": 2,
                        "video_clips": [
                            {
                                "clip_id": "v_01",
                                "node_id": "nod_up",
                                "media_type": "video",
                                "in_sec": 0.0,
                                "out_sec": 3.0,
                            }
                        ],
                    }
                },
                output={"url": "http://testserver/static/out.mp4"},
                version=1,
            )
            db.add_all([user, canvas, up_vid, ark_img, tl_node])
            await db.commit()

            bb, _, _ = await build_canvas_blackboard_and_diff(
                db=db,
                canvas=canvas,
                canvas_id=canvas.id,
                thread_id=None,
                selected_node_ids=[],
                focus_text="看看所有节点",
            )
            up_line = next(ln for ln in bb.splitlines() if "本地实拍视频" in ln)
            ark_line = next(ln for ln in bb.splitlines() if "方舟原图" in ln)
            tl_line = next(ln for ln in bb.splitlines() if "时间轴工程" in ln)

            # Uploaded node clearly marked, NO bogus default generation model or fake 5s/480p
            assert "[本地上传外部素材 · 非模型原生生成]" in up_line
            assert "模型:" not in up_line
            assert "29.0s" in up_line and "1080p" in up_line
            assert "has_timeline" not in up_line
            assert "has_anchors" not in up_line
            assert "v>1" not in up_line

            # Ark-native node marked & shows `has_anchors` and `v>1` ONLY when true
            assert "方舟原生生成" in ark_line
            assert "has_anchors" in ark_line
            assert "v>1" in ark_line
            assert "has_timeline" not in ark_line

            # Timeline node shows `has_timeline`
            assert "has_timeline" in tl_line
            assert "v>1" not in tl_line
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 4. Timeline Studio image clips + honest subtitle color receipt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeline_image_clips_and_honest_subtitle_color_receipt(tmp_path: Path) -> None:
    engine, maker = await _init_db(tmp_path, "tl_img.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        stored_img1 = await storage.put_bytes(
            _synth_png_bytes(160, 284, (200, 90, 90)),
            object_key="canvas/cvs_ti/kf1.png",
            content_type="image/png",
        )
        stored_img2 = await storage.put_bytes(
            _synth_png_bytes(160, 284, (90, 200, 120)),
            object_key="canvas/cvs_ti/kf2.png",
            content_type="image/png",
        )
        async with maker() as db:
            user = User(id="u_ti", username="uti", nickname="U", email="u@ti.com", password_hash="x")
            canvas = Canvas(id="cvs_ti", user_id=user.id, title="Img Timeline")
            img1 = CanvasNode(
                id="nod_kf1",
                canvas_id=canvas.id,
                node_type="image",
                title="锁脸关键帧1",
                status="done",
                config={},
                output={
                    "url": stored_img1.public_url,
                    "object_key": stored_img1.object_key,
                    "width": 160,
                    "height": 284,
                },
            )
            img2 = CanvasNode(
                id="nod_kf2",
                canvas_id=canvas.id,
                node_type="image",
                title="锁脸关键帧2",
                status="done",
                config={},
                output={
                    "url": stored_img2.public_url,
                    "object_key": stored_img2.object_key,
                    "width": 160,
                    "height": 284,
                },
            )
            db.add_all([user, canvas, img1, img2])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
                storage=storage,
                requester_user_id=user.id,
            )
            deps.aliases.register_node(img1)
            deps.aliases.register_node(img2)

            rc_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "export_rough_cut",
                        "ref": "img_cut",
                        "video_targets": [deps.aliases.alias_of(img1.id)],
                        "subtitle_srt": "1\n00:00:00,000 --> 00:00:02,500\n今天取消上班！\n",
                        "subtitle_style": "bold_short",
                        "ratio": "9:16",
                        "resolution": "720p",
                        "title": "图片动效成片",
                    }
                ],
            )
            assert rc_res["ok"] is True
            assert "图片「锁脸关键帧1」" in rc_res["results_text"]
            assert "黄字黑边 (#FFF038)" in rc_res["results_text"]

            # Now edit_timeline: add 2nd image clip + switch to `bold_short_white`
            ed_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "edit_timeline",
                        "target": "img_cut",
                        "render": False,
                        "timeline_ops": [
                            {"type": "add_video", "node_id": deps.aliases.alias_of(img2.id)},
                            {"type": "set_subtitle", "style_preset": "bold_short_white"},
                        ],
                    }
                ],
            )
            assert ed_res["ok"] is True
            assert "图片「锁脸关键帧2」" in ed_res["results_text"]
            assert "白字黑边 (#FFFFFF)" in ed_res["results_text"]
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 5. 4-Guard Same-Run Silent Scratch Delete + `create -> delete -> revert`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_four_guard_same_run_scratch_delete_and_undo_revert(tmp_path: Path) -> None:
    engine, maker = await _init_db(tmp_path, "scratch_del.db")
    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "storage")))
    try:
        async with maker() as db:
            user = User(id="u_sd", username="usd", nickname="U", email="u@sd.com", password_hash="x")
            canvas = Canvas(id="cvs_sd", user_id=user.id, title="Scratch Del")
            run = AgentRun(id="run_sd", canvas_id=canvas.id, status="completed", goal="test", state={})
            # Prior-run node (fails Guard 1)
            prior_nd = CanvasNode(
                id="nod_prior",
                canvas_id=canvas.id,
                node_type="text",
                title="旧轮正文",
                status="done",
                execution_mode="agent",
                config={},
                output={"text": "历史重要内容"},
            )
            # Timeline node that will reference one same-run node (fails Guard 4)
            tl_holder = CanvasNode(
                id="nod_tl_holder",
                canvas_id=canvas.id,
                node_type="video",
                title="已有时间轴",
                status="done",
                execution_mode="manual",
                config={
                    "timeline_spec": {
                        "version": 1,
                        "revision": 1,
                        "video_clips": [{"clip_id": "v_01", "node_id": "nod_in_tl", "in_sec": 0, "out_sec": 2}],
                    }
                },
                output={"url": "http://testserver/tl.mp4"},
            )
            nd_in_tl = CanvasNode(
                id="nod_in_tl",
                canvas_id=canvas.id,
                node_type="video",
                title="时间轴引用草稿",
                status="done",
                execution_mode="agent",
                config={},
                output={"url": "http://testserver/v.mp4"},
            )
            nd_paid_task = CanvasNode(
                id="nod_paid_task",
                canvas_id=canvas.id,
                node_type="image",
                title="已付费生图",
                status="done",
                execution_mode="agent",
                config={},
                output={"url": "http://testserver/paid.png"},
            )
            paid_task = TaskItem(
                id="tsk_paid_1",
                run_id=run.id,
                canvas_id=canvas.id,
                target_node_id=nd_paid_task.id,
                title="付费生图任务",
                instruction="生成图片",
                assigned_agent="image_agent",
                status="completed",
                result_payload={},
            )
            nd_manual_edit = CanvasNode(
                id="nod_manual_edit",
                canvas_id=canvas.id,
                node_type="text",
                title="用户手改草稿",
                status="done",
                execution_mode="agent",
                config={},
                output={"text": "被用户改过了"},
                version=2,
            )
            nd_locked = CanvasNode(
                id="nod_locked",
                canvas_id=canvas.id,
                node_type="text",
                title="已锁定草稿",
                status="done",
                execution_mode="agent",
                config={"locked": True},
                output={"text": "锁定内容"},
            )
            db.add_all(
                [user, canvas, run, prior_nd, tl_holder, nd_in_tl, nd_paid_task, paid_task, nd_manual_edit, nd_locked]
            )
            await db.commit()

            now_old = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
                storage=storage,
                run_id=run.id,
                requester_user_id=user.id,
                changeset=[
                    {
                        "kind": "create_node",
                        "node_id": nd_in_tl.id,
                        "after_version": 1,
                        "after_updated_at": now_old,
                    },
                    {
                        "kind": "create_node",
                        "node_id": nd_paid_task.id,
                        "after_version": 1,
                        "after_updated_at": now_old,
                    },
                    {
                        "kind": "create_node",
                        "node_id": nd_manual_edit.id,
                        "after_version": 1,
                        "after_updated_at": now_old,
                    },
                    {
                        "kind": "create_node",
                        "node_id": nd_locked.id,
                        "after_version": 1,
                        "after_updated_at": now_old,
                    },
                ],
            )
            for n in (prior_nd, tl_holder, nd_in_tl, nd_paid_task, nd_manual_edit, nd_locked):
                deps.aliases.register_node(n)

            # 1) Create a brand-new same-run draft text node, then delete it -> silent delete (0 confirmations)!
            c_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "text",
                        "ref": "scratch_draft",
                        "title": "临时草稿",
                        "text": "草稿文本内容",
                    }
                ],
            )
            assert c_res["ok"] is True
            scratch_id = deps.aliases.resolve("scratch_draft")
            assert scratch_id is not None

            d_scratch = await execute_canvas_ops_batch(
                deps=deps,
                ops=[{"op": "delete_nodes", "targets": [scratch_id]}],
            )
            assert d_scratch["ok"] is True
            assert len(deps.pending_confirmations) == 0
            assert await db.get(CanvasNode, scratch_id) is None
            assert any(e.get("kind") == "delete_node" and e.get("node_id") == scratch_id for e in deps.changeset)

            # 2) Revert `create_node(X) -> delete_node(X)` leaves zero orphan nodes!
            scratch_only_cs = [e for e in deps.changeset if e.get("node_id") == scratch_id]
            run.state = {"changeset": scratch_only_cs}
            await db.commit()
            rev = await revert_run_changeset(db=db, run=run)
            assert rev["reverted"] >= 1
            assert await db.get(CanvasNode, scratch_id) is None

            # 3) All 4 guarded nodes MUST trigger HITL confirmation (never silently deleted)!
            for blocked_nd in (prior_nd, nd_paid_task, nd_manual_edit, nd_in_tl):
                before_req_ids = {str(c.get("request_id") or "") for c in deps.pending_confirmations}
                b_res = await execute_canvas_ops_batch(
                    deps=deps,
                    ops=[{"op": "delete_nodes", "targets": [deps.aliases.alias_of(blocked_nd.id)]}],
                )
                assert b_res["ok"] is True
                new_cfms = [
                    c for c in deps.pending_confirmations if str(c.get("request_id") or "") not in before_req_ids
                ]
                assert len(new_cfms) == 1, f"Expected 1 new HITL confirm for {blocked_nd.title}, got {len(new_cfms)}"
                assert blocked_nd.id in list(new_cfms[0].get("node_ids") or [])
                assert await db.get(CanvasNode, blocked_nd.id) is not None

            # Guard 3 (locked): locked same-run node is rejected in Stage A and NEVER deleted
            l_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[{"op": "delete_nodes", "targets": [deps.aliases.alias_of(nd_locked.id)]}],
            )
            assert l_res["ok"] is False
            assert await db.get(CanvasNode, nd_locked.id) is not None
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 6. `video_audio` parallel SAUC 2.0 ASR + Ark-lite fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_video_audio_parallel_sauc_asr_and_ark_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    stored_v = await storage.put_bytes(
        _synth_mp4_with_audio_bytes(1.5),
        object_key="canvas/cvs_va/v.mp4",
        content_type="video/mp4",
    )
    nd = CanvasNode(
        id="nod_va",
        canvas_id="cvs_va",
        node_type="video",
        title="萌娃视频",
        status="done",
        config={},
        output={"url": stored_v.public_url, "object_key": stored_v.object_key, "mime_type": "video/mp4"},
    )

    async def _fake_vlm(**_kwargs: Any) -> str:
        await asyncio.sleep(0.01)
        return "画面中萌娃坐在墙角微笑挥手，光线柔和。"

    monkeypatch.setattr(canvas_tools_mod, "_run_ark_video_stream_understanding", _fake_vlm)

    # 6a. Preferred SAUC 2.0 parallel branch
    class _FakeSpeechProv:
        async def stream_transcribe(
            self, audio_chunks: AsyncIterator[bytes], **_kwargs: Any
        ) -> AsyncIterator[ASRTranscriptChunk]:
            total_b = 0
            async for ch in audio_chunks:
                total_b += len(ch)
            assert total_b > 0
            yield ASRTranscriptChunk(
                text="明天取消上班",
                is_final=True,
                utterances=[{"text": "明天取消上班", "start_time": 400, "end_time": 1400}],
            )

    models_sauc = ModelRegistry(Settings(volcengine_ark_api_key="ark-k", volcengine_speech_api_key="sp-k"))
    models_sauc._audio["volcengine"] = _FakeSpeechProv()  # type: ignore[assignment]
    deps_sauc = AgentDeps(
        canvas_id="cvs_va",
        db=None,  # type: ignore[arg-type]
        models=models_sauc,
        storage=storage,
        requester_user_id="u_va",
    )
    out_sauc = await _run_native_video_audio_review(
        nd=nd,
        v_url=stored_v.public_url,
        question=None,
        deps=deps_sauc,
        db=None,
        preauthorized_keys={stored_v.object_key},
        include_asr=True,
        has_audio_track=True,
    )
    assert "[音画审片]" in out_sauc
    assert "[ASR 逐句台词时间戳]" in out_sauc
    assert "明天取消上班" in out_sauc
    assert "0.40s" in out_sauc

    # 6b. Fallback to Ark `doubao-seed-2-1-lite` when speech key is absent
    class _FakeArkLiteLLM:
        async def generate_text(self, req: Any) -> TextGenerationResult:
            assert req.audio_urls and req.audio_urls[0].startswith("data:audio/mpeg;base64,")
            return TextGenerationResult(
                provider="volcengine",
                model_id="doubao-seed-2-1-lite-260915",
                text="[0.50s–1.40s] 咕咕嘎嘎不上班",
            )

    models_ark_only = ModelRegistry(Settings(volcengine_ark_api_key="ark-k", volcengine_speech_api_key=""))
    monkeypatch.setattr(
        models_ark_only,
        "resolve_llm",
        lambda _spec: (_FakeArkLiteLLM(), "doubao-seed-2-1-lite-260915"),
    )
    deps_ark = AgentDeps(
        canvas_id="cvs_va",
        db=None,  # type: ignore[arg-type]
        models=models_ark_only,
        storage=storage,
        requester_user_id="u_va",
    )
    out_fb = await _run_native_video_audio_review(
        nd=nd,
        v_url=stored_v.public_url,
        question=None,
        deps=deps_ark,
        db=None,
        preauthorized_keys={stored_v.object_key},
        include_asr=True,
        has_audio_track=True,
    )
    assert "[音画审片]" in out_fb
    assert "[ASR 逐句台词时间戳]" in out_fb
    assert "咕咕嘎嘎不上班" in out_fb
    assert "备用听写 · 方舟" in out_fb and "403" not in out_fb
    assert "专用听写 · SAUC" in out_sauc

    class Denied:
        async def stream_transcribe(self, *_args, **_kwargs):
            raise RuntimeError("HTTP 403")
            yield

    models_ark_only.settings.volcengine_speech_api_key = "denied"
    models_ark_only._audio["volcengine"] = Denied()
    denied = await _run_native_video_audio_review(
        nd=nd,
        v_url=stored_v.public_url,
        question=None,
        deps=deps_ark,
        db=None,
        preauthorized_keys={stored_v.object_key},
        include_asr=True,
        has_audio_track=True,
    )
    assert "SAUC 403" in denied and "备用听写 · 方舟" in denied and "咕咕嘎嘎不上班" in denied

    models_ark_only.settings.volcengine_ark_api_key = ""
    statuses = {}
    no_fallback = await _run_native_video_audio_review(
        evidence=statuses,
        nd=nd,
        v_url=stored_v.public_url,
        question=None,
        deps=deps_ark,
        db=None,
        preauthorized_keys={stored_v.object_key},
        include_asr=True,
        has_audio_track=True,
    )
    assert not statuses
    assert "SAUC 403" in no_fallback and "未取得听写" in no_fallback and "逐句台词时间戳" not in no_fallback


# ---------------------------------------------------------------------------
# 7. Run-level `loaded_skills` dedup + compaction clear + `ui_action` step dedupe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loaded_skills_dedup_compaction_clear_and_ui_step_dedup(tmp_path: Path) -> None:
    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "storage")))
    deps = AgentDeps(
        canvas_id="cvs_sk",
        db=None,  # type: ignore[arg-type]
        models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
        storage=storage,
        run_id="run_sk",
    )
    r1 = await load_skill(_fake_ctx(deps, "tc_sk1"), "video_motion")
    assert "video_motion" in deps.loaded_skills
    assert "HappyWan" in r1

    # Duplicate load in same Run returns 1-line compact receipt
    r2 = await load_skill(_fake_ctx(deps, "tc_sk2"), "video_motion")
    assert "无需重复加载" in r2
    assert len(r2) < 120

    # Tier-A observation pruning on `load_skill` clears `deps.loaded_skills`!
    msgs = [
        ModelRequest(parts=[ToolReturnPart(tool_name="load_skill", content="技" * 16000, tool_call_id="tc_sk1")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="inspect", content="检" * 16000, tool_call_id="tc_i1")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="inspect", content="查" * 16000, tool_call_id="tc_i2")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="inspect", content="看" * 16000, tool_call_id="tc_i3")]),
    ]
    prune_large_run_observations(msgs, max_obs_tokens=16000, on_skill_pruned=deps.loaded_skills.clear)
    assert deps.loaded_skills == set()

    # Reload after compaction returns full card again
    r3 = await load_skill(_fake_ctx(deps, "tc_sk3"), "video_motion")
    assert "HappyWan" in r3

    # Consecutive `正在准备界面快捷操作` steps collapse cleanly to 1 entry
    deps.steps = [
        {"step": 1, "tool": "ui_action", "summary": "正在准备界面快捷操作...", "status": "running"},
        {"step": 2, "tool": "ui_action", "summary": "正在准备界面快捷操作...", "status": "running"},
    ]
    deps.active_tool_step_ids = {"tc_ui1": 1, "tc_ui2": 2}
    await ui_action(_fake_ctx(deps, "tc_ui1"), kind="suggest_replies", options=["选项A", "选项B"])
    await ui_action(_fake_ctx(deps, "tc_ui2"), kind="suggest_replies", options=["选项A", "选项B"])
    ui_prep_steps = [
        s for s in deps.steps if s.get("tool") == "ui_action" and "正在准备界面快捷操作" in str(s.get("summary") or "")
    ]
    assert len(ui_prep_steps) == 1
    assert ui_prep_steps[0]["status"] == "done"


# ---------------------------------------------------------------------------
# 8. `aliases.py` full-width/half-width normalization & skills/prompt contracts
# ---------------------------------------------------------------------------


def test_alias_fullwidth_normalization_and_prompt_skill_contracts() -> None:
    nd = CanvasNode(
        id="nod_fw1",
        canvas_id="c",
        node_type="image",
        title="参考帧·墙角坐姿(全身)",
        config={},
        output={},
    )
    reg = AliasRegistry([nd])
    assert reg.resolve("参考帧·墙角坐姿（全身）") == "nod_fw1"

    cleaned_b, links_b = sanitize_reply_aliases_with_links("已抽取 [参考帧·墙角坐姿（全身）] 作为锁脸参考。", reg)
    assert cleaned_b == "已抽取 [参考帧·墙角坐姿(全身)] 作为锁脸参考。"
    assert links_b == [{"title": "参考帧·墙角坐姿(全身)", "node_id": "nod_fw1", "occ": 0}]

    cleaned_at, links_at = sanitize_reply_aliases_with_links("请看 @参考帧 · 墙角坐姿（全身） 效果。", reg)
    assert cleaned_at == "请看 @参考帧·墙角坐姿(全身) 效果。"
    assert links_at == [{"title": "参考帧·墙角坐姿(全身)", "node_id": "nod_fw1", "occ": 0}]

    # Skill & prompt contracts
    vm = SKILL_CARDS["video_motion"]
    av = SKILL_CARDS["audio_voice"]
    assert "TaskTypeMismatch" in vm
    assert "锁脸硬红线" in vm
    assert "参考视频二创 2 轮快车道" in vm
    assert "严禁失败后弹 `ask_specs` 重表单" in vm
    assert "并用 `ask_specs` 让用户选" not in vm

    assert "extract_audio" in av
    assert 'detail="video_audio"' in av
    assert "dashscope:cosyvoice-v3-flash" in av
    assert "dashscope:cosyvoice-v3-plus" in av
    assert "dashscope:qwen3-tts-vc-realtime-2026-01-15" in av
    assert "dashscope:qwen3-tts-vc-2026-01-22" not in av
    assert "volcengine:seed-icl-2.0" in av
    assert "10 次覆写训练" in av
    assert "只准填写要念出口的纯台词原文" in av

    assert "连续失败 ≥2 次时立即止损" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "我已经把选项放到下方了" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "has_timeline" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "has_anchors" in CANVAS_AGENT_SYSTEM_PROMPT
    assert "v>1" in CANVAS_AGENT_SYSTEM_PROMPT


# ---------------------------------------------------------------------------
# 9. P1-14: Same-run scratch silent-delete guards (upload, cards, edges, group)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_14_scratch_delete_guards_upload_card_edges_and_group_count(
    tmp_path: Path,
) -> None:
    engine, maker = await _init_db(tmp_path, "p1_14_guards.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        stored_att = await storage.put_bytes(
            _synth_png_bytes(128, 128),
            object_key="canvas/cvs_p14/att.png",
            content_type="image/png",
        )
        async with maker() as db:
            user = User(id="u_p14", username="up14", nickname="U", email="u@p14.com", password_hash="x")
            canvas = Canvas(id="cvs_p14", user_id=user.id, title="P1-14 Guards", settings={})
            preexisting = CanvasNode(
                id="nod_preexist",
                canvas_id=canvas.id,
                node_type="text",
                title="用户既有脚本",
                status="done",
                execution_mode="manual",
                config={},
                output={"text": "保留的用户正文"},
            )
            db.add_all([user, canvas, preexisting])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
                storage=storage,
                run_id="run_p14",
                requester_user_id=user.id,
                attachments=[
                    {
                        "url": stored_att.public_url,
                        "object_key": stored_att.object_key,
                        "mime_type": "image/png",
                        "media_type": "image",
                    }
                ],
            )
            deps.aliases.register_node(preexisting)

            # 1) create_node(attachment_index=0) stamps upload provenance and CANNOT be silently deleted
            res_att = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "image",
                        "ref": "att_img",
                        "title": "上传参考图",
                        "attachment_index": 0,
                    }
                ],
            )
            assert res_att["ok"] is True
            att_nid = deps.aliases.resolve("att_img")
            assert att_nid is not None
            att_nd = await db.get(CanvasNode, att_nid)
            assert att_nd is not None
            assert att_nd.output.get("source") == "upload"
            assert att_nd.config.get("is_uploaded") is True

            del_att = await execute_canvas_ops_batch(deps=deps, ops=[{"op": "delete_nodes", "targets": [att_nid]}])
            assert del_att["ok"] is True
            assert len(deps.pending_confirmations) == 1
            assert await db.get(CanvasNode, att_nid) is not None

            # 2) Same-run scratch referenced by Character Card `source_node_ids` CANNOT be silently deleted
            res_cc_nd = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "text",
                        "ref": "card_txt",
                        "title": "角色卡来源草稿",
                        "text": "角色设定",
                    }
                ],
            )
            card_nid = deps.aliases.resolve("card_txt")
            assert res_cc_nd["ok"] is True and card_nid is not None
            canvas.settings = {"character_cards": [{"id": "chr_1", "name": "主角", "source_node_ids": [card_nid]}]}
            await db.commit()
            before_cfm_cnt = len(deps.pending_confirmations)
            await execute_canvas_ops_batch(deps=deps, ops=[{"op": "delete_nodes", "targets": [card_nid]}])
            assert len(deps.pending_confirmations) == before_cfm_cnt + 1
            assert await db.get(CanvasNode, card_nid) is not None

            # 3) Connected to pre-existing user node -> blocked; connected pair deleted together -> allowed!
            res_pair = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {"op": "create_node", "node_type": "text", "ref": "s_user", "title": "连用户草稿", "text": "a"},
                    {"op": "connect", "source": preexisting.id, "target": "s_user"},
                    {"op": "create_node", "node_type": "text", "ref": "s1", "title": "互连草稿1", "text": "b"},
                    {"op": "create_node", "node_type": "text", "ref": "s2", "title": "互连草稿2", "text": "c"},
                    {"op": "connect", "source": "s1", "target": "s2"},
                ],
            )
            assert res_pair["ok"] is True
            s_user_id = deps.aliases.resolve("s_user")
            s1_id = deps.aliases.resolve("s1")
            s2_id = deps.aliases.resolve("s2")
            assert s_user_id and s1_id and s2_id

            # 3a) Connected to pre-existing user node -> requires HITL confirmation
            before_cfm_cnt = len(deps.pending_confirmations)
            await execute_canvas_ops_batch(deps=deps, ops=[{"op": "delete_nodes", "targets": [s_user_id]}])
            assert len(deps.pending_confirmations) == before_cfm_cnt + 1
            assert await db.get(CanvasNode, s_user_id) is not None

            # 3b) Deleting ONLY s1 while connected to undeleted sibling s2 -> requires HITL confirmation
            before_cfm_cnt = len(deps.pending_confirmations)
            await execute_canvas_ops_batch(deps=deps, ops=[{"op": "delete_nodes", "targets": [s1_id]}])
            assert len(deps.pending_confirmations) == before_cfm_cnt + 1
            assert await db.get(CanvasNode, s1_id) is not None

            # 3c) Deleting [s1, s2] together -> silently deleted with 0 new confirmations!
            before_cfm_cnt = len(deps.pending_confirmations)
            del_both = await execute_canvas_ops_batch(
                deps=deps, ops=[{"op": "delete_nodes", "targets": [s1_id, s2_id]}]
            )
            assert del_both["ok"] is True
            assert len(deps.pending_confirmations) == before_cfm_cnt
            assert await db.get(CanvasNode, s1_id) is None
            assert await db.get(CanvasNode, s2_id) is None

            # 4) Group containing [same_run_scratch, preexisting] defers all without incrementing scratch_silent_count
            res_grp = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {"op": "create_node", "node_type": "text", "ref": "grp_s", "title": "组内草稿", "text": "d"},
                    {"op": "group", "ref": "mix_grp", "title": "混合组", "targets": [preexisting.id, "grp_s"]},
                ],
            )
            assert res_grp["ok"] is True
            mix_gid = deps.aliases.resolve("mix_grp")
            grp_s_id = deps.aliases.resolve("grp_s")
            assert mix_gid and grp_s_id
            del_grp = await execute_canvas_ops_batch(
                deps=deps,
                ops=[{"op": "delete_nodes", "targets": [mix_gid], "delete_members": True}],
            )
            assert del_grp["ok"] is True
            assert "清理本轮草稿" not in del_grp["results_text"]
            assert "本轮草稿/空节点" not in del_grp["results_text"]
            assert await db.get(CanvasNode, mix_gid) is not None
            assert await db.get(CanvasNode, grp_s_id) is not None
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 10. P1-15: Rough cut group keyframe exclusion, honest receipts, SVG & bgm_url
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_15_rough_cut_group_exclusion_receipts_svg_and_bgm_url(tmp_path: Path) -> None:
    engine, maker = await _init_db(tmp_path, "p1_15_rc.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        stored_vid = await storage.put_bytes(
            _synth_mp4_with_audio_bytes(1.5),
            object_key="canvas/cvs_p15/shot1.mp4",
            content_type="video/mp4",
        )
        stored_img = await storage.put_bytes(
            _synth_png_bytes(160, 284, (80, 140, 220)),
            object_key="canvas/cvs_p15/kf1.png",
            content_type="image/png",
        )
        # Synthesize a tiny wav BGM in storage for `bgm_url`
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        bgm_tmp = tmp_path / "bgm.wav"
        subprocess.run(
            [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=220:duration=2",
                str(bgm_tmp),
            ],
            capture_output=True,
            check=True,
        )
        stored_bgm = await storage.put_bytes(
            bgm_tmp.read_bytes(),
            object_key="canvas/cvs_p15/bgm.wav",
            content_type="audio/wav",
        )

        # SVG image placeholder must have `has_media=False` in both MediaRefInfo converters
        svg_img_nd = CanvasNode(
            id="nod_svg_img",
            canvas_id="cvs_p15",
            node_type="image",
            title="占位图",
            status="done",
            config={},
            output={"url": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=", "mime_type": "image/svg+xml"},
        )
        assert _orm_node_to_media_ref_info(svg_img_nd).has_media is False
        assert (
            _vspec_to_media_ref_info(
                {
                    "id": svg_img_nd.id,
                    "node_type": "image",
                    "is_group": False,
                    "url": svg_img_nd.output["url"],
                    "output": svg_img_nd.output,
                    "config": {},
                }
            ).has_media
            is False
        )

        async with maker() as db:
            user = User(id="u_p15", username="up15", nickname="U", email="u@p15.com", password_hash="x")
            canvas = Canvas(id="cvs_p15", user_id=user.id, title="P1-15 RC")
            kf_img = CanvasNode(
                id="nod_kf_p15",
                canvas_id=canvas.id,
                node_type="image",
                title="镜头1首帧图",
                status="done",
                position_x=100.0,
                position_y=100.0,
                config={},
                output={"url": stored_img.public_url, "object_key": stored_img.object_key, "width": 160, "height": 284},
            )
            shot_vid = CanvasNode(
                id="nod_vid_p15",
                canvas_id=canvas.id,
                node_type="video",
                title="镜头1视频",
                status="done",
                position_x=450.0,
                position_y=100.0,
                config={},
                output={"url": stored_vid.public_url, "object_key": stored_vid.object_key, "duration": 1.5},
            )
            inflight_vid = CanvasNode(
                id="nod_gen_p15",
                canvas_id=canvas.id,
                node_type="video",
                title="生成中镜头",
                status="generating",
                position_x=800.0,
                position_y=100.0,
                config={},
                output={},
            )
            sb_grp = CanvasNode(
                id="nod_grp_p15",
                canvas_id=canvas.id,
                node_type="text",
                title="分镜组",
                status="idle",
                config={"is_group": True, "member_node_ids": [kf_img.id, shot_vid.id]},
                output={},
            )
            edge_kf = CanvasEdge(
                id="edg_kf_p15",
                canvas_id=canvas.id,
                source_node_id=kf_img.id,
                target_node_id=shot_vid.id,
                edge_meta={"slot": "first_frame"},
            )
            db.add_all([user, canvas, kf_img, shot_vid, inflight_vid, sb_grp, edge_kf])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
                storage=storage,
                requester_user_id=user.id,
            )
            for n in (kf_img, shot_vid, inflight_vid, sb_grp):
                deps.aliases.register_node(n)

            # 1) Storyboard group with video member MUST exclude keyframe image!
            rc_grp = await execute_canvas_ops_batch(
                deps=deps,
                ops=[{"op": "export_rough_cut", "group": deps.aliases.alias_of(sb_grp.id), "ref": "rc_g"}],
            )
            assert rc_grp["ok"] is True
            assert "视频「镜头1视频」" in rc_grp["results_text"]
            assert "镜头1首帧图" not in rc_grp["results_text"]

            # 2) Explicitly listing an in-flight target in `video_targets` fails fast!
            rc_inflight = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "export_rough_cut",
                        "video_targets": [
                            deps.aliases.alias_of(shot_vid.id),
                            deps.aliases.alias_of(inflight_vid.id),
                        ],
                    }
                ],
            )
            assert "仍在生成中" in rc_inflight["results_text"]

            # 3) Unresolved token alongside valid image clip + legacy `bgm_url` (needs_tl_renderer=True):
            #    surfaces honest warning AND never mutates persisted `timeline_spec` with `__legacy_bgm_url__`!
            rc_img_bgm = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "export_rough_cut",
                        "ref": "rc_ib",
                        "video_targets": [deps.aliases.alias_of(kf_img.id), "nonexistent_alias_xyz"],
                        "bgm_url": stored_bgm.public_url,
                        "ratio": "9:16",
                        "resolution": "720p",
                    }
                ],
            )
            assert rc_img_bgm["ok"] is True
            assert "⚠️ 注意：" in rc_img_bgm["results_text"]
            assert "nonexistent_alias_xyz" in rc_img_bgm["results_text"]
            rc_ib_nd = await db.get(CanvasNode, deps.aliases.resolve("rc_ib"))
            assert rc_ib_nd is not None
            persisted_tl = (rc_ib_nd.config or {}).get("timeline_spec") or {}
            assert "__legacy_bgm_url__" not in str(persisted_tl)
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 11. P1-17, P1-18 & P2-9: Speech creds, probe unknown, media reuse, ui_action & skills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_17_p1_18_p2_9_asr_creds_reuse_ui_step_sse_and_loaded_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P1-17: app_id + access_token recognized as valid speech creds
    assert (
        _has_volcengine_speech_creds(
            Settings(
                volcengine_speech_api_key="", volcengine_speech_app_id="app1", volcengine_speech_access_token="tok1"
            )
        )
        is True
    )
    assert (
        _has_volcengine_speech_creds(
            Settings(volcengine_speech_api_key="", volcengine_speech_app_id="app1", volcengine_speech_access_token="")
        )
        is False
    )

    # P1-17 + P2-9: probe failure preserves has_audio_track=None & reuses shared_va_media.local_path
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    stored_v = await storage.put_bytes(
        _synth_mp4_with_audio_bytes(1.2),
        object_key="canvas/cvs_p17/v.mp4",
        content_type="video/mp4",
    )
    engine, maker = await _init_db(tmp_path, "p1_17.db")
    try:
        async with maker() as db:
            user = User(id="u_p17", username="up17", nickname="U", email="u@p17.com", password_hash="x")
            canvas = Canvas(id="cvs_p17", user_id=user.id, title="P1-17")
            v_nd = CanvasNode(
                id="nod_v_p17",
                canvas_id=canvas.id,
                node_type="video",
                title="探测失败测试视频",
                status="done",
                config={},
                output={"url": stored_v.public_url, "object_key": stored_v.object_key, "mime_type": "video/mp4"},
            )
            db.add_all([user, canvas, v_nd])
            await db.commit()

            seen_has_audio: list[bool | None] = []
            seen_kfs_sources: list[Any] = []

            async def _fake_probe(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                return {"duration_sec": None, "has_audio": False}

            async def _fake_review(**kwargs: Any) -> str:
                seen_has_audio.append(kwargs.get("has_audio_track"))
                return "[音画审片] OK"

            async def _fake_kfs(video_src: Any, *_args: Any, **_kwargs: Any) -> bytes:
                seen_kfs_sources.append(video_src)
                return _synth_png_bytes(64, 64)

            monkeypatch.setattr(canvas_tools_mod, "probe_node_media_timeline", _fake_probe)
            monkeypatch.setattr(canvas_tools_mod, "_run_native_video_audio_review", _fake_review)
            monkeypatch.setattr(canvas_tools_mod, "build_video_keyframes_sheet", _fake_kfs)

            deps_p17 = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds", volcengine_ark_api_key="ark-k")),
                storage=storage,
                requester_user_id=user.id,
            )
            deps_p17.aliases.register_node(v_nd)
            await inspect_tool(
                _fake_ctx(deps_p17, "tc_p17"), targets=[deps_p17.aliases.alias_of(v_nd.id)], detail="video_audio"
            )
            assert seen_has_audio == [None]
            assert seen_kfs_sources and isinstance(seen_kfs_sources[0], Path)
    finally:
        await engine.dispose()

    # P1-18: dropped running ui_action step emits terminal "done" SSE (no orphan spinner!)
    published_events: list[Any] = []

    async def _cap_publish(_cid: str, ev: Any) -> None:
        published_events.append(ev)

    monkeypatch.setattr(canvas_tools_mod, "_safe_publish", _cap_publish)
    deps_ui = AgentDeps(
        canvas_id="cvs_ui",
        db=None,  # type: ignore[arg-type]
        models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
        storage=storage,
        run_id="run_ui",
    )
    deps_ui.steps = [
        {"step": 1, "tool": "ui_action", "summary": "正在准备界面快捷操作...", "status": "running"},
        {"step": 2, "tool": "ui_action", "summary": "正在准备界面快捷操作...", "status": "running"},
    ]
    deps_ui.active_tool_step_ids = {"tc_1": 1, "tc_2": 2}
    await ui_action(_fake_ctx(deps_ui, "tc_1"), kind="suggest_replies", options=["A"])
    await ui_action(_fake_ctx(deps_ui, "tc_2"), kind="suggest_replies", options=["B"])
    assert len(deps_ui.steps) == 1
    assert any(
        ev.type == "agent.step" and ev.data.get("step") == 2 and ev.data.get("status") == "done"
        for ev in published_events
    )

    # Shared step_id stays running until the LAST concurrent ui_action finishes
    deps_shared = AgentDeps(
        canvas_id="cvs_ui2",
        db=None,  # type: ignore[arg-type]
        models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
        storage=storage,
        run_id="run_ui2",
    )
    deps_shared.steps = [{"step": 7, "tool": "ui_action", "summary": "正在准备界面快捷操作...", "status": "running"}]
    deps_shared.active_tool_step_ids = {"tc_a": 7, "tc_b": 7}
    await ui_action(_fake_ctx(deps_shared, "tc_a"), kind="suggest_replies", options=["X"])
    assert deps_shared.steps[0]["status"] == "running"
    await ui_action(_fake_ctx(deps_shared, "tc_b"), kind="suggest_replies", options=["Y"])
    assert deps_shared.steps[0]["status"] == "done"

    # P1-18: `_extract_unpruned_loaded_skills` intersects checkpoint history accurately
    hist_msgs = [
        ModelResponse(parts=[ToolCallPart(tool_name="load_skill", args={"name": "video_motion"}, tool_call_id="c1")]),
        ModelRequest(
            parts=[ToolReturnPart(tool_name="load_skill", content=SKILL_CARDS["video_motion"], tool_call_id="c1")]
        ),
        ModelResponse(parts=[ToolCallPart(tool_name="load_skill", args={"name": "audio_voice"}, tool_call_id="c2")]),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="load_skill",
                    content=f"head{_OLD_OBS_PRUNE_MARKER}tail",
                    tool_call_id="c2",
                )
            ]
        ),
        ModelResponse(parts=[ToolCallPart(tool_name="load_skill", args={"name": "layout"}, tool_call_id="c3")]),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="load_skill",
                    content="技能规范「layout」本轮已在上下文中生效，无需重复加载。",
                    tool_call_id="c3",
                )
            ]
        ),
    ]
    assert _extract_unpruned_loaded_skills(hist_msgs, {"video_motion", "audio_voice", "layout"}) == {"video_motion"}


# ---------------------------------------------------------------------------
# 12. P2-9 (`extract_audio` end_sec, `aliases` punct/case), P2-10 & P2-16 header clearance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_9_p2_10_p2_16_extract_audio_bounds_aliases_skills_and_header_clearance(
    tmp_path: Path,
) -> None:
    # P2-9 aliases: punctuation whitespace normalization, 【】/[] & ，/, equivalence, case-insensitive
    nd_al = CanvasNode(
        id="nod_al_p29",
        canvas_id="c",
        node_type="image",
        title="Hero · 场景 [1], (全身)",
        config={},
        output={},
    )
    reg = AliasRegistry([nd_al])
    cleaned_at, links_at = sanitize_reply_aliases_with_links("参考 @hero·场景【1】，（全身） 构图。", reg)
    assert cleaned_at == "参考 @Hero · 场景 [1], (全身) 构图。"
    assert links_at == [{"title": "Hero · 场景 [1], (全身)", "node_id": "nod_al_p29", "occ": 0}]

    # P2-10 skills contract
    assert "Seedance 全系 4 模型" in SKILL_CARDS["video_motion"]
    assert "Seedance 全系 5 模型" not in SKILL_CARDS["video_motion"]
    assert "ken_burns_in" in SKILL_CARDS["storyboard"]
    assert "duration_sec" in SKILL_CARDS["storyboard"]

    # P2-16: symmetric floating header clearance above & below obstacle
    obs_nd = CanvasNode(
        id="nod_obs",
        canvas_id="c",
        node_type="image",
        title="已有卡片",
        position_x=100.0,
        position_y=100.0,
        width=300.0,
        height=200.0,
        config={},
        output={},
    )
    # Candidate placed at y = 324 (only 24px below obs bottom=300) would overlap 12px with 36px header!
    _, py_below = _find_header_aware_pos(100.0, 324.0, [obs_nd], w=300.0, h=200.0)
    assert py_below - _NODE_HEADER_CLEARANCE_H >= 300.0 + 24.0

    # Symmetric `below` and `above` semantic placements keep full 24px clearance outside 36px floating headers
    px_sem_b, py_sem_b = _compute_header_aware_semantic_position(
        placement="below",
        anchor_node=obs_nd,
        nodes=[obs_nd],
        selected_ids=[],
        point_anchor=None,
        viewport_rect=None,
        node_w=300.0,
        node_h=200.0,
    )
    assert px_sem_b == 100.0
    assert py_sem_b - _NODE_HEADER_CLEARANCE_H >= 300.0 + 24.0

    px_sem_a, py_sem_a = _compute_header_aware_semantic_position(
        placement="above",
        anchor_node=obs_nd,
        nodes=[obs_nd],
        selected_ids=[],
        point_anchor=None,
        viewport_rect=None,
        node_w=300.0,
        node_h=200.0,
    )
    assert px_sem_a == 100.0
    assert py_sem_a + 200.0 <= (100.0 - _NODE_HEADER_CLEARANCE_H) - 24.0

    # P2-9 `extract_audio` end_sec validation rejects invalid/non-positive/<=start_sec
    engine, maker = await _init_db(tmp_path, "p2_9_ea.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        stored_vid = await storage.put_bytes(
            _synth_mp4_with_audio_bytes(1.5),
            object_key="canvas/cvs_p29/v.mp4",
            content_type="video/mp4",
        )
        async with maker() as db:
            user = User(id="u_p29", username="up29", nickname="U", email="u@p29.com", password_hash="x")
            canvas = Canvas(id="cvs_p29", user_id=user.id, title="P2-9 EA")
            v_nd = CanvasNode(
                id="nod_v_p29",
                canvas_id=canvas.id,
                node_type="video",
                title="测试视频",
                status="done",
                config={},
                output={"url": stored_vid.public_url, "object_key": stored_vid.object_key},
            )
            db.add_all([user, canvas, v_nd])
            await db.commit()
            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
                storage=storage,
                requester_user_id=user.id,
            )
            deps.aliases.register_node(v_nd)
            v_al = deps.aliases.alias_of(v_nd.id)
            for op_kind in ("audio_clip", "video_clip"):
                for bad_params in (
                    {"end_sec": "abc"},
                    {"end_sec": 0},
                    {"end_sec": -2},
                    {"start_sec": 1.0, "end_sec": 0.5},
                ):
                    r_bad = await execute_canvas_ops_batch(
                        deps=deps,
                        ops=[{"op": op_kind, "mode": "extract_audio", "target": v_al, **bad_params}],
                    )
                    assert "失败" in r_bad["results_text"]
                    assert "end_sec" in r_bad["results_text"]
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 13. Voice-clone catalog priority, Qwen3-TTS-VC realtime aliases & smart default routing
# ---------------------------------------------------------------------------


def test_voice_clone_catalog_aliases_smart_default_and_dashscope_key_check() -> None:
    audio_specs = [spec for spec, _ in NODE_MODEL_CATALOG["audio"]]
    assert audio_specs == [
        "volcengine:seed-audio-1.0",
        "volcengine:doubao-seed-audio-1-5-261128",
        "dashscope:cosyvoice-v3-flash",
        "dashscope:cosyvoice-v3-plus",
        "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "volcengine:seed-icl-2.0",
        "deepseek:deepseek-tts",
        "minimax:speech-2.8-hd",
        "minimax:speech-2.8-turbo",
        "minimax:music-3.0",
    ]
    assert DEFAULT_NODE_MODELS["audio"] == "volcengine:seed-audio-1.0"

    for alias_in in (
        "qwen3-tts-vc",
        "qwen3-tts-vc-2026-01-22",
        "dashscope:qwen3-tts-vc-2026-01-22",
        "qwen3-tts-vc-realtime",
        "qwen3-tts-vc-realtime-2026-01-15",
        "dashscope:qwen3-tts-vc-realtime-2026-01-15",
        "qwen-tts-vc",
        "qwen3-tts",
        "qwen-vc",
        "dashscope-qwen3-tts-vc",
        "bailian:qwen3-tts-vc",
        "bailian:qwen3-tts-vc-2026-01-22",
        "bailian:qwen3-tts-vc-realtime-2026-01-15",
    ):
        norm_q, err_q = normalize_node_model_spec("audio", alias_in)
        assert err_q is None
        assert norm_q == "dashscope:qwen3-tts-vc-realtime-2026-01-15", f"Failed alias {alias_in}"

    assert normalize_node_model_spec("audio", "cosyvoice") == ("dashscope:cosyvoice-v3-flash", None)
    assert normalize_node_model_spec("audio", "cosyvoice-v3") == (
        "dashscope:cosyvoice-v3-flash",
        None,
    )
    assert normalize_node_model_spec("audio", "cosyvoice-v3-plus") == (
        "dashscope:cosyvoice-v3-plus",
        None,
    )
    assert normalize_node_model_spec("audio", "cosyvoice-plus") == (
        "dashscope:cosyvoice-v3-plus",
        None,
    )

    # Single-ref voice cloning prefers CosyVoice v3 Flash when Bailian Key is configured,
    # even when Ark Key is enabled and Volcengine Speech Key is disabled!
    assert (
        resolve_smart_default_node_model(
            "audio",
            params={"purpose": "voice"},
            upstream_audio_ref_count=1,
            dashscope_audio_enabled=True,
            ark_enabled=True,
            speech_enabled=False,
        )
        == "dashscope:cosyvoice-v3-flash"
    )
    # BGM/SFX and multi-ref audio still route to Seed Audio 1.5 when Ark-only + Bailian audio
    assert (
        resolve_smart_default_node_model(
            "audio",
            params={"purpose": "music"},
            upstream_audio_ref_count=0,
            dashscope_audio_enabled=True,
            ark_enabled=True,
            speech_enabled=False,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            params={"purpose": "voice"},
            upstream_audio_ref_count=2,
            dashscope_audio_enabled=True,
            ark_enabled=True,
            speech_enabled=False,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    # Volcengine ICL 2.0 smart routing when S_ slot is bound or Bailian audio is unavailable/negated
    assert (
        resolve_smart_default_node_model(
            "audio",
            params={"purpose": "voice", "speaker_id": "S_demo123"},
            upstream_audio_ref_count=1,
            dashscope_audio_enabled=True,
            volcengine_icl_enabled=True,
        )
        == "volcengine:seed-icl-2.0"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="不要cosyvoice，用已有音色克隆",
            params={"purpose": "voice"},
            upstream_audio_ref_count=1,
            dashscope_audio_enabled=True,
            volcengine_icl_enabled=True,
        )
        == "volcengine:seed-icl-2.0"
    )
    # Explicit user mentions in latest turn
    assert (
        resolve_smart_default_node_model("audio", user_text="用 cosyvoice plus 配音") == "dashscope:cosyvoice-v3-plus"
    )
    assert (
        resolve_smart_default_node_model("audio", user_text="用 cosyvoice 克隆音色") == "dashscope:cosyvoice-v3-flash"
    )
    assert (
        resolve_smart_default_node_model("audio", user_text="用 qwen3-tts 克隆")
        == "dashscope:qwen3-tts-vc-realtime-2026-01-15"
    )
    assert resolve_smart_default_node_model("audio", user_text="用 icl 2.0 复刻") == "volcengine:seed-icl-2.0"

    # Provider key availability with ONLY dashscope_api_key (no dashscope_base_url / ark / speech / deepseek)
    only_ds_settings = Settings(
        deepseek_api_key="",
        volcengine_ark_api_key="",
        volcengine_speech_api_key="",
        volcengine_speech_app_id="",
        volcengine_speech_access_token="",
        dashscope_api_key="sk-bailian-only",
        dashscope_base_url="",
        minimax_api_key="",
        kling_api_key="",
        kling_access_key="",
        kling_secret_key="",
    )
    assert _modality_lacks_any_provider_key("audio", only_ds_settings) is False
    assert _modality_lacks_any_provider_key("image", only_ds_settings) is False
    # `dashscope_api_key` alone unlocks `dashscope:wan2.2-s2v` (no workspace endpoint required)
    assert _modality_lacks_any_provider_key("video", only_ds_settings) is False
    assert _has_any_media_provider_key(only_ds_settings) is True
    no_key_settings = Settings(
        deepseek_api_key="",
        volcengine_ark_api_key="",
        volcengine_speech_api_key="",
        volcengine_speech_app_id="",
        volcengine_speech_access_token="",
        dashscope_api_key="",
        dashscope_base_url="",
        minimax_api_key="",
        kling_api_key="",
        kling_access_key="",
        kling_secret_key="",
    )
    assert _modality_lacks_any_provider_key("video", no_key_settings) is True


# ---------------------------------------------------------------------------
# 14. Per-turn single-voiceover stop-loss & Approval-Card user model lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_turn_audio_voice_stop_loss_and_approval_user_locked_models(
    tmp_path: Path,
) -> None:
    engine, maker = await _init_db(tmp_path, "track2_guards.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        async with maker() as db:
            user = User(id="u_t2", username="ut2", nickname="U", email="u@t2.com", password_hash="x")
            canvas = Canvas(id="cvs_t2", user_id=user.id, title="Track 2 Guards")
            run = AgentRun(id="run_t2", canvas_id=canvas.id, status="running", goal="配音", state={})
            ref_wav = CanvasNode(
                id="nod_ref_wav",
                canvas_id=canvas.id,
                node_type="audio",
                title="提取人声样本",
                status="done",
                config={"params": {"is_uploaded": True}},
                output={"url": "http://testserver/static/storage/ref.wav", "mime_type": "audio/wav"},
            )
            db.add_all([user, canvas, run, ref_wav])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(
                    Settings(
                        deepseek_api_key="sk-ds",
                        dashscope_api_key="sk-bailian",
                        volcengine_ark_api_key="sk-ark",
                    )
                ),
                storage=storage,
                run_id=run.id,
                requester_user_id=user.id,
                generation_mode="smart",
            )
            deps.aliases.register_node(ref_wav)
            ref_al = deps.aliases.alias_of(ref_wav.id)

            # Create vo1 + connect ref_wav -> vo1 without specifying model: smart default -> CosyVoice v3 Flash!
            op1 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo1",
                        "title": "配音候选1",
                        "prompt": "明天取消上班！",
                        "params": {"purpose": "voice"},
                    },
                    {"op": "connect", "source": ref_al, "target": "vo1", "slot": "reference"},
                ],
            )
            assert op1["ok"] is True
            vo1_id = deps.aliases.resolve("vo1")
            assert vo1_id is not None
            vo1_nd = await db.get(CanvasNode, vo1_id)
            assert vo1_nd is not None
            assert vo1_nd.config.get("model") == "dashscope:cosyvoice-v3-flash"

            # 1st single-node voiceover generate -> allowed (turn_audio_voice_dispatches == 1)
            g1 = await generate(_fake_ctx(deps, "tc_g1"), items=[{"target": "vo1"}])
            assert "等待用户审批" in g1
            assert deps.turn_audio_voice_dispatches == 1

            # Simulate user manually overriding vo1's model in Approval Card during current turn:
            deps.approval_user_locked_models[vo1_id] = "dashscope:cosyvoice-v3-plus"
            # Mark prior task completed & node idle/done so agent tries to update/regenerate in same turn
            tasks_after_g1 = list((await db.scalars(select(TaskItem).where(TaskItem.run_id == run.id))).all())
            assert len(tasks_after_g1) == 1
            tasks_after_g1[0].status = "completed"
            vo1_nd.status = "done"
            vo1_nd.output = {"url": "http://testserver/static/storage/vo1.mp3"}
            await db.commit()

            # Agent tries to clobber vo1's model via update_node (both explicit other model and "auto")
            upd_clobber = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "update_node",
                        "target": "vo1",
                        "model": "volcengine:doubao-seed-audio-1-5-261128",
                        "prompt": "可恶，明天又要上班！",
                    },
                    {
                        "op": "update_node",
                        "target": "vo1",
                        "model": "auto",
                    },
                ],
            )
            assert upd_clobber["ok"] is True
            assert "已保留用户在审批卡手动选定的模型 CosyVoice v3 Plus" in upd_clobber["results_text"]
            await db.refresh(vo1_nd)
            assert vo1_nd.config.get("model") == "dashscope:cosyvoice-v3-plus"
            assert vo1_nd.config.get("model_source") == "user"

            # 2nd single-node voiceover generate on vo1 with explicit different model ->
            # still preserves user-locked `dashscope:cosyvoice-v3-plus` and increments counter to 2!
            g2 = await generate(
                _fake_ctx(deps, "tc_g2"),
                items=[
                    {
                        "target": "vo1",
                        "model": "volcengine:doubao-seed-audio-1-5-261128",
                        "prompt": "可恶，明天又要上班！",
                    }
                ],
            )
            assert "等待用户审批" in g2
            assert deps.turn_audio_voice_dispatches == 2
            await db.refresh(vo1_nd)
            assert vo1_nd.config.get("model") == "dashscope:cosyvoice-v3-plus"
            assert vo1_nd.config.get("model_source") == "user"
            tasks_after_g2 = list(
                (
                    await db.scalars(
                        select(TaskItem).where(TaskItem.run_id == run.id).order_by(TaskItem.created_at.asc())
                    )
                ).all()
            )
            assert len(tasks_after_g2) == 2
            assert (tasks_after_g2[-1].result_payload or {}).get("model_spec") == "dashscope:cosyvoice-v3-plus"

            # 3rd single-node voiceover generate on a BRAND-NEW audio node -> BLOCKED by stop-loss!
            await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo_new_3",
                        "title": "新建重抽配音3",
                        "prompt": "我宣布取消上班！",
                        "params": {"purpose": "voice"},
                    },
                    {"op": "connect", "source": ref_al, "target": "vo_new_3", "slot": "reference"},
                ],
            )
            g3 = await generate(_fake_ctx(deps, "tc_g3"), items=[{"target": "vo_new_3"}])
            assert "已触发单轮人声配音重抽止损上限" in g3
            assert deps.turn_audio_voice_dispatches == 2
            tasks_after_g3 = list((await db.scalars(select(TaskItem).where(TaskItem.run_id == run.id))).all())
            assert len(tasks_after_g3) == 2  # NO 3rd TaskItem / Approval Card created!

            # Single-node BGM (`purpose="music"`) is NOT blocked by voiceover stop-loss
            await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "bgm_1",
                        "title": "轻快配乐",
                        "prompt": "轻快钢琴纯音乐",
                        "params": {"purpose": "music"},
                    }
                ],
            )
            g_bgm = await generate(_fake_ctx(deps, "tc_g_bgm"), items=[{"target": "bgm_1"}])
            assert "等待用户审批" in g_bgm
            assert deps.turn_audio_voice_dispatches == 2

            # Multi-node batch `generate([b_vo1, b_vo2, b_vo3])` is ALSO allowed!
            await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "b_vo1",
                        "title": "分镜配音1",
                        "prompt": "第一句",
                        "params": {"purpose": "voice"},
                    },
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "b_vo2",
                        "title": "分镜配音2",
                        "prompt": "第二句",
                        "params": {"purpose": "voice"},
                    },
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "b_vo3",
                        "title": "分镜配音3",
                        "prompt": "第三句",
                        "params": {"purpose": "voice"},
                    },
                ],
            )
            g_batch = await generate(
                _fake_ctx(deps, "tc_g_batch"),
                items=[{"target": "b_vo1"}, {"target": "b_vo2"}, {"target": "b_vo3"}],
            )
            assert "等待用户审批这 3 项生成" in g_batch
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 15. Group B Review Hardening: `relation="derived"` provenance edges,
#     intra-batch & subsequent `connect` auto-model refresh, mixed-turn
#     CosyVoice+BGM & 0-ref Character-Card voice routing, and `[img1, vo1]`
#     voice dispatch counting + skip/reject/cancel refunds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_derived_provenance_edge_ignored_and_connect_refreshes_auto_audio_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.orm.attributes import flag_modified

    from app.agents.deps import RunCostTracker
    from app.core.database import get_db
    from app.core.security import create_access_token, hash_password
    from app.core.user_credentials import apply_user_credentials_patch
    from app.main import app

    engine, maker = await _init_db(tmp_path, "group_b_derived.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )

    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    class _DummyPool:
        async def enqueue_job(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(job_id="job-gb")

    async def _get_pool() -> _DummyPool:
        return _DummyPool()

    monkeypatch.setattr("app.orchestration.approvals._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.approvals.get_arq_pool", _get_pool)

    async def _override_get_db() -> AsyncIterator[Any]:
        async with maker() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    try:
        mp4_bytes = _synth_mp4_with_audio_bytes(2.0)
        stored_vid = await storage.put_bytes(mp4_bytes, object_key="canvas/cvs_gbd/src.mp4", content_type="video/mp4")
        async with maker() as db:
            user = User(
                id="u_gbd",
                username="ugbd",
                nickname="UGBD",
                email="ugbd@test.com",
                password_hash=hash_password("pw123456"),
            )
            apply_user_credentials_patch(
                user,
                {
                    "deepseek_api_key": "sk-ds",
                    "dashscope_api_key": "sk-bailian",
                    "volcengine_ark_api_key": "sk-ark",
                },
            )
            canvas = Canvas(id="cvs_gbd", user_id=user.id, title="Derived Edge & Connect Refresh")
            run = AgentRun(
                id="run_gbd",
                canvas_id=canvas.id,
                status="running",
                goal="提取音频做克隆配音",
                state={"run_config": {"requester_user_id": user.id}},
            )
            src_vid = CanvasNode(
                id="nod_vid_gbd",
                canvas_id=canvas.id,
                node_type="video",
                title="源实拍视频",
                status="done",
                config={},
                output={
                    "url": stored_vid.public_url,
                    "object_key": stored_vid.object_key,
                    "mime_type": "video/mp4",
                    "duration": 2.0,
                },
            )
            db.add_all([user, canvas, run, src_vid])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(
                    Settings(
                        deepseek_api_key="sk-ds",
                        dashscope_api_key="sk-bailian",
                        volcengine_ark_api_key="sk-ark",
                    )
                ),
                storage=storage,
                run_id=run.id,
                requester_user_id=user.id,
                generation_mode="smart",
                cost=RunCostTracker(budget_cny=20.0),
            )
            deps.aliases.register_node(src_vid)
            vid_al = deps.aliases.alias_of(src_vid.id)

            # 1) Reverse-order intra-batch: create_node(vo_rev) BEFORE audio_clip(extract_audio, ref="ref_wav")
            #    + connect(ref_wav -> vo_rev) -> pre-indexed `ref_wav` routes `vo_rev` straight to CosyVoice v3 Flash!
            op_rev = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo_rev",
                        "title": "逆序同批克隆配音",
                        "prompt": "今天准时下班！",
                        "params": {"purpose": "voice"},
                    },
                    {
                        "op": "audio_clip",
                        "mode": "extract_audio",
                        "target": vid_al,
                        "start_sec": 0.0,
                        "end_sec": 1.6,
                        "output_format": "wav",
                        "ref": "ref_wav",
                    },
                    {
                        "op": "connect",
                        "source": "ref_wav",
                        "target": "vo_rev",
                        "slot": "reference",
                    },
                ],
            )
            assert op_rev["ok"] is True
            vo_rev_nd = await db.get(CanvasNode, deps.aliases.resolve("vo_rev"))
            ref_wav_nd = await db.get(CanvasNode, deps.aliases.resolve("ref_wav"))
            assert vo_rev_nd is not None and ref_wav_nd is not None
            assert vo_rev_nd.config.get("model") == "dashscope:cosyvoice-v3-flash"
            assert vo_rev_nd.config.get("model_source") == "auto"

            # 2) Two-step flow: create_node(vo_step) alone first (gets Seed Audio 1.5 under Ark+Bailian
            # without Speech Key),
            #    then connect(ref_wav -> vo_step) in a subsequent batch -> upgrades immediately to CosyVoice v3 Flash!
            await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo_step",
                        "title": "分步连线克隆配音",
                        "prompt": "周末愉快！",
                        "params": {"purpose": "voice"},
                    }
                ],
            )
            vo_step_nd = await db.get(CanvasNode, deps.aliases.resolve("vo_step"))
            assert vo_step_nd is not None
            assert vo_step_nd.config.get("model") == "volcengine:doubao-seed-audio-1-5-261128"
            assert vo_step_nd.config.get("model_source") == "auto"

            await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "connect",
                        "source": "ref_wav",
                        "target": "vo_step",
                        "slot": "reference",
                    }
                ],
            )
            await db.refresh(vo_step_nd)
            assert vo_step_nd.config.get("model") == "dashscope:cosyvoice-v3-flash"
            assert vo_step_nd.config.get("model_source") == "auto"

            # 3) Attach a `relation="derived"` `video -> vo_step` provenance edge and verify:
            #    - `update_node(target="vo_step", model="auto")` does NOT hijack CosyVoice onto Seed Audio 1.5!
            #    - `generate(target="vo_step")` keeps `dashscope:cosyvoice-v3-flash`!
            #    - HTTP `POST /approve` with `task_models={tid: "dashscope:cosyvoice-v3-flash"}` returns 200!
            derived_vid_to_vo = CanvasEdge(
                id="edg_derived_vid_vo",
                canvas_id=canvas.id,
                source_node_id=src_vid.id,
                target_node_id=vo_step_nd.id,
                edge_meta={"relation": "derived"},
            )
            db.add(derived_vid_to_vo)
            await db.commit()

            upd_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[{"op": "update_node", "target": "vo_step", "model": "auto"}],
            )
            assert upd_res["ok"] is True
            await db.refresh(vo_step_nd)
            assert vo_step_nd.config.get("model") == "dashscope:cosyvoice-v3-flash"

            gen_msg = await generate(
                _fake_ctx(deps, "tc_gbd_gen"),
                items=[{"target": "vo_step"}],
            )
            assert "等待用户审批" in gen_msg
            assert len(deps.waiting_approval_task_ids) == 1
            tid = deps.waiting_approval_task_ids[0]
            task_row = await db.get(TaskItem, tid)
            assert task_row is not None
            assert (task_row.result_payload or {}).get("model_spec") == "dashscope:cosyvoice-v3-flash"

            run.status = "waiting_approval"
            run.state = {
                "run_config": {"requester_user_id": user.id},
                "waiting_approval_task_ids": [tid],
                "cost": deps.cost.to_dict(),
            }
            flag_modified(run, "state")
            await db.commit()

        token = create_access_token(user.id)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            resp = await client.post(
                f"/api/v1/canvases/{canvas.id}/runs/{run.id}/approve",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "approved_task_ids": [tid],
                    "skipped_task_ids": [],
                    "task_models": {tid: "dashscope:cosyvoice-v3-flash"},
                },
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["approved_task_ids"] == [tid]
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_mixed_turn_cosyvoice_bgm_and_character_card_zero_ref_audio_routing(
    tmp_path: Path,
) -> None:
    # 1. Pure unit tests on `resolve_smart_default_node_model` audio routing hardening
    mixed_user_turn = "用 CosyVoice 克隆配音，再加一段钢琴纯音乐 BGM"
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text=mixed_user_turn,
            title="角色台词配音",
            prompt="出发去远方！",
            params={"purpose": "voice"},
            dashscope_audio_enabled=True,
            ark_enabled=True,
            speech_enabled=True,
        )
        == "dashscope:cosyvoice-v3-flash"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text=mixed_user_turn,
            title="钢琴配乐",
            prompt="温柔治愈钢琴纯音乐",
            params={"purpose": "music"},
            dashscope_audio_enabled=True,
            ark_enabled=True,
            speech_enabled=True,
        )
        == "volcengine:seed-audio-1.0"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text=mixed_user_turn,
            title="钢琴背景音乐BGM",
            prompt="温柔治愈钢琴纯音乐无对白",
            params={},
            dashscope_audio_enabled=True,
            ark_enabled=True,
            speech_enabled=False,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    # Hard 1.5 capabilities (`upstream_video_ref_count > 0`, `>3` audio refs, `speaker://`, TI2A, stem separation)
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="用 cosyvoice 配音",
            upstream_video_ref_count=1,
            dashscope_audio_enabled=True,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="用 cosyvoice 配音",
            upstream_audio_ref_count=4,
            dashscope_audio_enabled=True,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="用 cosyvoice 配音",
            params={"voice_id": "speaker://s_123"},
            dashscope_audio_enabled=True,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="用 cosyvoice 看图配音",
            upstream_image_ref_count=1,
            params={"purpose": "voice"},
            dashscope_audio_enabled=True,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            params={"reference_audio_url": "https://cdn.example.com/ref.wav", "purpose": "voice"},
            dashscope_audio_enabled=True,
            speech_enabled=True,
        )
        == "dashscope:cosyvoice-v3-flash"
    )
    assert (
        resolve_smart_default_node_model(
            "audio",
            user_text="先做人声分离，再用 cosyvoice 配音",
            title="原曲人声分离",
            prompt="提取干净人声与伴奏",
            upstream_audio_ref_count=1,
            dashscope_audio_enabled=True,
        )
        == "volcengine:doubao-seed-audio-1-5-261128"
    )

    # 2. End-to-end 0-ref `@角色名` Character-Card-bound voice clone & 2-character dialogue routing
    engine, maker = await _init_db(tmp_path, "group_b_char_voice.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        async with maker() as db:
            user = User(id="u_cv", username="ucv", nickname="UCV", email="ucv@test.com", password_hash="x")
            card_ali = {
                "id": "chr_ali",
                "name": "阿狸",
                "voice_clone_id": "cosyvoice-v3-flash-ali-001",
                "voice_reference_audio_url": "https://cdn.example.com/ali_ref.wav",
            }
            card_luchen = {
                "id": "chr_luchen",
                "name": "陆沉",
                "voice_id": "zh_male_narration",
            }
            canvas = Canvas(
                id="cvs_cv",
                user_id=user.id,
                title="Character Voice Routing",
                settings={"character_cards": [card_ali, card_luchen]},
            )
            run = AgentRun(id="run_cv", canvas_id=canvas.id, status="running", goal="角色配音", state={})
            # Pre-existing 0-ref node with `model_source="auto"` & Seed Audio 1.0 to verify `generate()`
            # loads `canvas.settings["character_cards"]` when `@` is in prompt and upgrades to CosyVoice v3 Flash!
            raw_vo_nd = CanvasNode(
                id="nod_raw_vo",
                canvas_id=canvas.id,
                node_type="audio",
                title="阿狸独白",
                status="idle",
                execution_mode="agent",
                config={
                    "model": "volcengine:seed-audio-1.0",
                    "model_source": "auto",
                    "prompt": "@阿狸 终于等到放假啦！",
                    "params": {"purpose": "voice"},
                },
                output={},
            )
            db.add_all([user, canvas, run, raw_vo_nd])
            await db.commit()

            # Intentionally start with empty `deps.character_cards = []` to test automatic DB loading!
            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(
                    Settings(
                        deepseek_api_key="sk-ds",
                        dashscope_api_key="sk-bailian",
                        volcengine_ark_api_key="sk-ark",
                        volcengine_speech_api_key="sk-speech",
                    )
                ),
                storage=storage,
                run_id=run.id,
                requester_user_id=user.id,
                generation_mode="smart",
                latest_user_text="用 CosyVoice 配音，再加一段 BGM",
                character_cards=[],
            )
            deps.aliases.register_node(raw_vo_nd)

            op_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo_ali",
                        "title": "阿狸台词",
                        "prompt": "@阿狸 明天我们去海边吧！",
                        "params": {"purpose": "voice"},
                    },
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "bgm_sea",
                        "title": "海风钢琴BGM",
                        "prompt": "清新海浪与钢琴纯音乐",
                        "params": {"purpose": "music"},
                    },
                ],
            )
            assert op_res["ok"] is True
            vo_ali_nd = await db.get(CanvasNode, deps.aliases.resolve("vo_ali"))
            bgm_sea_nd = await db.get(CanvasNode, deps.aliases.resolve("bgm_sea"))
            assert vo_ali_nd is not None and bgm_sea_nd is not None
            assert vo_ali_nd.config.get("model") == "dashscope:cosyvoice-v3-flash"
            assert bgm_sea_nd.config.get("model") == "volcengine:seed-audio-1.0"

            # Neutral user turn: 0-ref `@阿狸` still routes to `dashscope:cosyvoice-v3-flash` via Character Card,
            # while 0-ref `@阿狸` + `@陆沉` multi-speaker dialogue routes to `Seed Audio 1.5`!
            deps.latest_user_text = "按剧本生成角色配音"
            deps.character_cards = []
            op_dialogue = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo_single_card",
                        "title": "阿狸单人台词",
                        "prompt": "@阿狸 你看到我的背包了吗？",
                    },
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo_duo_cards",
                        "title": "双人对手戏",
                        "prompt": "@阿狸：你看到我的背包了吗？\n@陆沉：就在门口的长椅上。",
                    },
                ],
            )
            assert op_dialogue["ok"] is True
            vo_single_nd = await db.get(CanvasNode, deps.aliases.resolve("vo_single_card"))
            vo_duo_nd = await db.get(CanvasNode, deps.aliases.resolve("vo_duo_cards"))
            assert vo_single_nd is not None and vo_duo_nd is not None
            assert vo_single_nd.config.get("model") == "dashscope:cosyvoice-v3-flash"
            assert vo_duo_nd.config.get("model") == "volcengine:doubao-seed-audio-1-5-261128"

            # Verify `generate()` with empty `deps.character_cards` auto-loads cards on `@` prompt
            deps.character_cards = []
            raw_al = deps.aliases.alias_of(raw_vo_nd.id)
            gen_out = await generate(_fake_ctx(deps, "tc_cv_gen"), items=[{"target": raw_al}])
            assert "等待用户审批" in gen_out
            await db.refresh(raw_vo_nd)
            assert raw_vo_nd.config.get("model") == "dashscope:cosyvoice-v3-flash"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_multimodal_batch_voice_dispatch_counting_pricing_and_refund_on_skip_reject_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agents.tools.generation_tools import cancel_generations
    from app.core.pricing import estimate_generation_cost_cny
    from app.orchestration.approvals import (
        approve_run_pending_generations,
        reject_run_pending_generations,
    )

    engine, maker = await _init_db(tmp_path, "group_b_voice_quota.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )

    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    class _DummyPool:
        async def enqueue_job(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(job_id="job-vq")

    async def _get_pool() -> _DummyPool:
        return _DummyPool()

    monkeypatch.setattr("app.orchestration.approvals._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.approvals.get_arq_pool", _get_pool)
    monkeypatch.setattr("app.orchestration.agent_runner.get_session_factory", lambda: maker)
    monkeypatch.setattr("app.orchestration.lease.save_run_messages_checkpoint", lambda *_a, **_k: asyncio.sleep(0))
    monkeypatch.setattr("app.orchestration.lease.delete_run_messages_checkpoint", lambda *_a, **_k: asyncio.sleep(0))

    long_script = "大家早上好，欢迎来到全新升级的多模态创意画布工作台！" * 20

    try:
        async with maker() as db:
            user = User(id="u_vq", username="uvq", nickname="UVQ", email="uvq@test.com", password_hash="x")
            canvas = Canvas(id="cvs_vq", user_id=user.id, title="Voice Dispatch Refund")
            run = AgentRun(
                id="run_vq",
                canvas_id=canvas.id,
                status="running",
                goal="出海报和配音",
                state={},
            )
            ref_wav = CanvasNode(
                id="nod_vq_ref",
                canvas_id=canvas.id,
                node_type="audio",
                title="参考音",
                status="done",
                config={"params": {"is_uploaded": True}},
                output={"url": "http://testserver/static/storage/ref.wav", "mime_type": "audio/wav"},
            )
            db.add_all([user, canvas, run, ref_wav])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(
                    Settings(
                        deepseek_api_key="sk-ds",
                        dashscope_api_key="sk-bailian",
                        volcengine_ark_api_key="sk-ark",
                    )
                ),
                storage=storage,
                run_id=run.id,
                requester_user_id=user.id,
                generation_mode="smart",
            )
            deps.aliases.register_node(ref_wav)
            ref_al = deps.aliases.alias_of(ref_wav.id)

            await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "create_node",
                        "node_type": "image",
                        "ref": "img1",
                        "title": "主海报1",
                        "prompt": "赛博城市",
                    },
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo1",
                        "title": "配音1",
                        "prompt": long_script,
                        "params": {"purpose": "voice"},
                    },
                    {"op": "connect", "source": ref_al, "target": "vo1", "slot": "reference"},
                    {
                        "op": "create_node",
                        "node_type": "image",
                        "ref": "img2",
                        "title": "主海报2",
                        "prompt": "霓虹街道",
                    },
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo2",
                        "title": "配音2",
                        "prompt": "第二版配音",
                        "params": {"purpose": "voice"},
                    },
                    {"op": "connect", "source": ref_al, "target": "vo2", "slot": "reference"},
                    {
                        "op": "create_node",
                        "node_type": "image",
                        "ref": "img3",
                        "title": "主海报3",
                        "prompt": "天台日落",
                    },
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "vo3",
                        "title": "配音3",
                        "prompt": "第三版配音",
                        "params": {"purpose": "voice"},
                    },
                    {"op": "connect", "source": ref_al, "target": "vo3", "slot": "reference"},
                ],
            )

            # 1) Multi-modality `[img1, vo1]` counts toward `turn_audio_voice_dispatches` (1)
            #    and prices `vo1` using `long_script` character length!
            g1 = await generate(
                _fake_ctx(deps, "tc_vq_1"),
                items=[{"target": "img1"}, {"target": "vo1"}],
            )
            assert "等待用户审批这 2 项生成" in g1
            assert deps.turn_audio_voice_dispatches == 1
            await db.refresh(run)
            assert (run.state or {}).get("turn_audio_voice_dispatches") == 1

            t_img1_id, t_vo1_id = deps.waiting_approval_task_ids[0], deps.waiting_approval_task_ids[1]
            t_img1 = await db.get(TaskItem, t_img1_id)
            t_vo1 = await db.get(TaskItem, t_vo1_id)
            assert t_img1 is not None and t_vo1 is not None
            assert (t_img1.result_payload or {}).get("counted_turn_audio_voice_dispatch") is not True
            assert (t_vo1.result_payload or {}).get("counted_turn_audio_voice_dispatch") is True

            expected_long_est, _ = estimate_generation_cost_cny(
                "audio",
                "dashscope:cosyvoice-v3-flash",
                {"purpose": "voice", "prompt": long_script},
            )
            short_default_est, _ = estimate_generation_cost_cny(
                "audio",
                "dashscope:cosyvoice-v3-flash",
                {"purpose": "voice"},
            )
            assert expected_long_est > short_default_est
            assert (t_vo1.result_payload or {}).get("estimated_cny") == expected_long_est

            # 2) User approves `img1` but SKIPS `vo1` -> refunds voice dispatch slot (1 -> 0)!
            run.status = "waiting_approval"
            await db.commit()
            approved_1 = await approve_run_pending_generations(
                db=db,
                run=run,
                approved_task_ids=[t_img1_id],
                skipped_task_ids=[t_vo1_id],
            )
            assert approved_1 == [t_img1_id]
            await db.refresh(run)
            await db.refresh(t_vo1)
            assert (run.state or {}).get("turn_audio_voice_dispatches") == 0
            assert (t_vo1.result_payload or {}).get("counted_turn_audio_voice_dispatch") is False

            # Sync deps with refunded state, dispatch `vo1` again -> 1, then REJECT batch -> refunds (1 -> 0)!
            deps.turn_audio_voice_dispatches = int((run.state or {}).get("turn_audio_voice_dispatches") or 0)
            deps.waiting_approval_task_ids = []
            deps.active_generation_task_ids = []
            blocked = await generate(_fake_ctx(deps, "tc_without_new_instruction"), items=[{"target": "vo1"}])
            assert "跳过" in blocked and deps.turn_audio_voice_dispatches == 0
            deps.latest_user_text = "请重新生成配音"
            g_rej = await generate(_fake_ctx(deps, "tc_vq_rej"), items=[{"target": "vo1"}])
            assert "等待用户审批" in g_rej
            assert "再次生成" in g_rej and "可能新增费用" in deps.approval_plan_note
            assert deps.turn_audio_voice_dispatches == 1
            run.status = "waiting_approval"
            await db.commit()

            rejected_ids = await reject_run_pending_generations(db=db, run=run)
            assert len(rejected_ids) == 1
            await db.refresh(run)
            assert (run.state or {}).get("turn_audio_voice_dispatches") == 0

            # 3) Dispatch `[img2, vo2]` (1) and `[vo1]` (2) -> 3rd `[img3, vo3]` is BLOCKED by stop-loss!
            deps.turn_audio_voice_dispatches = 0
            deps.waiting_approval_task_ids = []
            deps.active_generation_task_ids = []
            deps.latest_user_text = "现在重新生成剩余配音与图片"
            await generate(_fake_ctx(deps, "tc_vq_a"), items=[{"target": "img2"}, {"target": "vo2"}])
            assert deps.turn_audio_voice_dispatches == 1
            await generate(_fake_ctx(deps, "tc_vq_b"), items=[{"target": "vo1"}])
            assert deps.turn_audio_voice_dispatches == 2

            g_blocked = await generate(
                _fake_ctx(deps, "tc_vq_blocked"),
                items=[{"target": "img3"}, {"target": "vo3"}],
            )
            assert "已触发单轮人声配音重抽止损上限" in g_blocked
            assert deps.turn_audio_voice_dispatches == 2

            # 4) Calling `cancel_generations` on the last pending voice task refunds 1 slot (2 -> 1),
            #    allowing `[img3, vo3]` to dispatch cleanly!
            last_vo_tid = deps.waiting_approval_task_ids[-1]
            cancel_msg = await cancel_generations(_fake_ctx(deps, "tc_vq_cancel"), task_ids=[last_vo_tid])
            assert "已取消 1 项" in cancel_msg
            assert deps.turn_audio_voice_dispatches == 1
            await db.refresh(run)
            assert (run.state or {}).get("turn_audio_voice_dispatches") == 1

            g_after_refund = await generate(
                _fake_ctx(deps, "tc_vq_unblocked"),
                items=[{"target": "img3"}, {"target": "vo3"}],
            )
            assert "等待用户审批这 2 项生成" in g_after_refund
            assert deps.turn_audio_voice_dispatches == 2
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Track B2: Character Card Voice Closure, Audio Concat Purpose/Derived,
# One-Shot Rough-Cut Subtitles, Audio Inspect + Parallel SAUC ASR, & Sub-Grid Layout
# ---------------------------------------------------------------------------


def _synth_wav_bytes(duration_sec: float = 1.6, freq_hz: int = 440) -> bytes:
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as td:
        out_p = Path(td) / "sample.wav"
        cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq_hz}:sample_rate=16000:duration={duration_sec}",
            "-ac",
            "1",
            "-ar",
            "16000",
            str(out_p),
        ]
        subprocess.run(cmd, capture_output=True, text=True, check=True)
        return out_p.read_bytes()


def _synth_portrait_mp4_bytes(duration_sec: float = 2.2) -> bytes:
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as td:
        out_p = Path(td) / "portrait.mp4"
        cmd = [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x1E3A5F:s=180x320:d={duration_sec}:r=24",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=520:duration={duration_sec}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            str(out_p),
        ]
        subprocess.run(cmd, capture_output=True, text=True, check=True)
        return out_p.read_bytes()


@pytest.mark.asyncio
async def test_track_b2_character_card_voice_closure_and_tts_safety(tmp_path: Path) -> None:
    from app.models.voice_clone import UserVoiceClone

    engine, maker = await _init_db(tmp_path, "b2_char_voice.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        stored_img = await storage.put_bytes(
            _synth_png_bytes(160, 240),
            object_key="canvas/cvs_b2_vc/hero.png",
            content_type="image/png",
        )
        stored_raw_wav = await storage.put_bytes(
            _synth_wav_bytes(1.5),
            object_key="canvas/cvs_b2_vc/raw_sample_9s.wav",
            content_type="audio/wav",
        )
        stored_tts_wav = await storage.put_bytes(
            _synth_wav_bytes(1.8, freq_hz=660),
            object_key="canvas/cvs_b2_vc/synth_tts_line.wav",
            content_type="audio/wav",
        )

        async with maker() as db:
            user = User(
                id="usr_b2_vc",
                username="b2vc",
                nickname="B2VC",
                email="b2vc@test.com",
                password_hash="x",
            )
            canvas = Canvas(id="cvs_b2_vc", user_id=user.id, title="Voice Closure", settings={})
            img_nd = CanvasNode(
                id="nod_b2_img",
                canvas_id=canvas.id,
                node_type="image",
                title="咕咕嘎嘎原帧",
                status="done",
                output={"url": stored_img.public_url, "mime_type": "image/png"},
            )
            raw_aud_nd = CanvasNode(
                id="nod_b2_raw_aud",
                canvas_id=canvas.id,
                node_type="audio",
                title="咕咕嘎嘎_原声样本_合并9s",
                status="done",
                config={"model": None, "params": {"purpose": "voice", "is_uploaded": True}},
                output={
                    "url": stored_raw_wav.public_url,
                    "mime_type": "audio/wav",
                    "source": "upload",
                    "purpose": "voice",
                },
            )
            tts_with_vcl = CanvasNode(
                id="nod_b2_tts_vcl",
                canvas_id=canvas.id,
                node_type="audio",
                title="合成台词_带克隆ID",
                status="done",
                config={
                    "model": "dashscope:cosyvoice-v3-flash",
                    "params": {"purpose": "voice", "voice_clone_id": "vcl_ready_1"},
                },
                output={
                    "url": stored_tts_wav.public_url,
                    "mime_type": "audio/wav",
                    "source": "generated",
                    "voice_clone_id": "vcl_ready_1",
                },
            )
            tts_no_vcl = CanvasNode(
                id="nod_b2_tts_edge",
                canvas_id=canvas.id,
                node_type="audio",
                title="合成台词_无克隆ID连上游干声",
                status="done",
                config={"model": "volcengine:seed-audio-1.0", "params": {"purpose": "voice"}},
                output={
                    "url": stored_tts_wav.public_url,
                    "mime_type": "audio/wav",
                    "source": "generated",
                },
            )
            ref_edge = CanvasEdge(
                id="edg_b2_ref_aud",
                canvas_id=canvas.id,
                source_node_id=raw_aud_nd.id,
                target_node_id=tts_no_vcl.id,
                edge_meta={"slot": "reference"},
            )
            vcl_row = UserVoiceClone(
                id="vcl_ready_1",
                user_id=user.id,
                provider="dashscope",
                target_model="cosyvoice-v3-flash",
                vendor_voice_id="cosy_v_001",
                name="咕咕嘎嘎奶音",
                source_audio_sha256="a" * 64,
                source_audio_url=stored_raw_wav.public_url,
                status="ready",
            )
            db.add_all([user, canvas, img_nd, raw_aud_nd, tts_with_vcl, tts_no_vcl, ref_edge, vcl_row])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds")),
                storage=storage,
                requester_user_id=user.id,
            )
            for nd in (img_nd, raw_aud_nd, tts_with_vcl, tts_no_vcl):
                deps.aliases.register_node(nd)

            # 1) Passing raw `audio` node inside `source_nodes` auto-binds `voice_node` (plus cached clone!)
            #    without emitting "（audio 非视觉节点）"!
            r1 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "咕咕嘎嘎",
                        "source_nodes": [
                            deps.aliases.alias_of(img_nd.id),
                            deps.aliases.alias_of(raw_aud_nd.id),
                        ],
                    }
                ],
            )
            assert r1["ok"] is True
            assert "非视觉节点" not in r1["results_text"]
            await db.refresh(canvas)
            c1 = canvas.settings["character_cards"][0]
            assert c1["voice_reference_audio_url"] == stored_raw_wav.public_url
            assert c1["voice_clone_id"] == "vcl_ready_1"
            assert c1["voice_model_spec"] == "dashscope:cosyvoice-v3-flash"

            # 2) Passing a synthesized TTS node WITH `voice_clone_id` resolves from `UserVoiceClone`
            #    and NEVER binds the synthesized TTS `output.url`!
            r2 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "萌宝二号",
                        "source_nodes": [deps.aliases.alias_of(img_nd.id)],
                        "voice_node": deps.aliases.alias_of(tts_with_vcl.id),
                    }
                ],
            )
            assert r2["ok"] is True
            await db.refresh(canvas)
            c2 = next(c for c in canvas.settings["character_cards"] if c["name"] == "萌宝二号")
            assert c2["voice_clone_id"] == "vcl_ready_1"
            assert c2["voice_model_spec"] == "dashscope:cosyvoice-v3-flash"
            assert c2["voice_reference_audio_url"] == stored_raw_wav.public_url
            assert c2["voice_reference_audio_url"] != stored_tts_wav.public_url

            # 3) Passing a synthesized TTS node WITHOUT `voice_clone_id` traverses its incoming
            #    non-derived reference audio edge and NEVER binds `stored_tts_wav.public_url`!
            r3 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "萌宝三号",
                        "voice_node": deps.aliases.alias_of(tts_no_vcl.id),
                    }
                ],
            )
            assert r3["ok"] is True
            await db.refresh(canvas)
            c3 = next(c for c in canvas.settings["character_cards"] if c["name"] == "萌宝三号")
            assert c3["voice_reference_audio_url"] == stored_raw_wav.public_url
            assert c3["voice_reference_audio_url"] != stored_tts_wav.public_url

            # 4) Unowned/non-existent `voice_clone_id` fails closed; owned `voice_clone_id` +
            #    authorized `voice_reference_audio_url` fields are preserved
            r4_bad = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "越权音色角色",
                        "voice_clone_id": "vcl_nonexistent_999",
                        "voice_reference_audio_url": stored_raw_wav.public_url,
                    }
                ],
            )
            assert r4_bad["ok"] is False

            db.add(
                UserVoiceClone(
                    id="vcl_explicit_9",
                    user_id=user.id,
                    provider="volcengine",
                    target_model="seed-icl-2.0",
                    vendor_voice_id="S_icl_009",
                    name="显式音色",
                    source_audio_sha256="b" * 64,
                    source_audio_url=stored_raw_wav.public_url,
                    status="ready",
                )
            )
            await db.commit()

            r4 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "显式音色角色",
                        "voice_clone_id": "vcl_explicit_9",
                        "voice_model_spec": "volcengine:seed-icl-2.0",
                        "voice_reference_audio_url": stored_raw_wav.public_url,
                    }
                ],
            )
            assert r4["ok"] is True
            await db.refresh(canvas)
            c4 = next(c for c in canvas.settings["character_cards"] if c["name"] == "显式音色角色")
            assert c4["voice_clone_id"] == "vcl_explicit_9"
            assert c4["voice_model_spec"] == "volcengine:seed-icl-2.0"
            assert c4["voice_reference_audio_url"] == stored_raw_wav.public_url
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_track_b2_audio_concat_purpose_derived_edges_and_oneshot_rough_cut_subtitles(
    tmp_path: Path,
) -> None:
    from app.agents.ops.batch_executor import _short_step_title

    assert _short_step_title("短标题") == "短标题"
    assert _short_step_title("咕咕嘎嘎_原声样本_合并9s_超长尾缀", max_chars=14) == "咕咕嘎嘎_原声样本_合并9s…"

    engine, maker = await _init_db(tmp_path, "b2_concat_rc.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        vid_bytes = _synth_portrait_mp4_bytes(2.4)
        wav_bytes = _synth_wav_bytes(1.6)
        stored_vid = await storage.put_bytes(
            vid_bytes, object_key="canvas/cvs_b2_rc/src_9x16.mp4", content_type="video/mp4"
        )
        stored_vo = await storage.put_bytes(wav_bytes, object_key="canvas/cvs_b2_rc/vo.wav", content_type="audio/wav")

        async with maker() as db:
            user = User(
                id="usr_b2_rc",
                username="b2rc",
                nickname="B2RC",
                email="b2rc@test.com",
                password_hash="x",
            )
            canvas = Canvas(id="cvs_b2_rc", user_id=user.id, title="B2 Rough Cut", settings={})
            src_vid = CanvasNode(
                id="nod_b2_src_vid",
                canvas_id=canvas.id,
                node_type="video",
                title="萌娃竖屏原片",
                status="done",
                position_x=100.0,
                position_y=120.0,
                config={"params": {"is_uploaded": True, "source": "upload", "ratio": "9:16"}},
                output={
                    "url": stored_vid.public_url,
                    "object_key": stored_vid.object_key,
                    "mime_type": "video/mp4",
                    "source": "upload",
                    "duration": 2.4,
                    "ratio": "9:16",
                    "width": 180,
                    "height": 320,
                },
            )
            vo_nd = CanvasNode(
                id="nod_b2_vo",
                canvas_id=canvas.id,
                node_type="audio",
                title="克隆配音",
                status="done",
                position_x=520.0,
                position_y=120.0,
                config={"prompt": "我宣布取消上班！谁赞成？", "params": {"purpose": "voice"}},
                output={
                    "url": stored_vo.public_url,
                    "object_key": stored_vo.object_key,
                    "mime_type": "audio/wav",
                    "duration": 1.6,
                    "purpose": "voice",
                    "transcript": "我宣布取消上班！谁赞成？",
                },
            )
            db.add_all([user, canvas, src_vid, vo_nd])
            await db.commit()

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-ds", dashscope_api_key="ds-ok")),
                storage=storage,
                requester_user_id=user.id,
            )
            for nd in (src_vid, vo_nd):
                deps.aliases.register_node(nd)
            vid_al = deps.aliases.alias_of(src_vid.id)
            vo_al = deps.aliases.alias_of(vo_nd.id)

            res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "audio_clip",
                        "mode": "extract_audio",
                        "target": vid_al,
                        "start_sec": 0.0,
                        "end_sec": 1.0,
                        "output_format": "wav",
                        "ref": "seg1",
                        "title": "干声段1",
                    },
                    {
                        "op": "audio_clip",
                        "mode": "extract_audio",
                        "target": vid_al,
                        "start_sec": 1.0,
                        "end_sec": 2.0,
                        "output_format": "wav",
                        "ref": "seg2",
                        "title": "干声段2",
                    },
                    {
                        "op": "audio_clip",
                        "mode": "concat",
                        "targets": ["seg1", "seg2"],
                        "gap_sec": 0.2,
                        "ref": "merged_ref",
                        "title": "咕咕嘎嘎_原声样本_合并9s",
                    },
                    {
                        "op": "audio_clip",
                        "mode": "process",
                        "target": "merged_ref",
                        "normalize_loudness": True,
                        "save_as_new": True,
                        "ref": "proc_ref",
                        "title": "响度均衡干声",
                    },
                    {
                        "op": "extract_video_frame",
                        "target": vid_al,
                        "which": "first",
                        "ref": "f1",
                        "title": "参考帧1",
                    },
                    {
                        "op": "export_rough_cut",
                        "video_targets": [vid_al],
                        "audio_target": vo_al,
                        "subtitles": [{"start": 0.1, "end": 2.1, "text": "我宣布**取消上班**！"}],
                        "ref": "rc_oneshot",
                        "title": "一步花字成片",
                    },
                ],
            )
            assert res["ok"] is True, res

            merged_nd = await db.get(CanvasNode, deps.aliases.resolve("merged_ref"))
            proc_nd = await db.get(CanvasNode, deps.aliases.resolve("proc_ref"))
            frame_nd = await db.get(CanvasNode, deps.aliases.resolve("f1"))
            rc_nd = await db.get(CanvasNode, deps.aliases.resolve("rc_oneshot"))
            assert merged_nd and proc_nd and frame_nd and rc_nd

            # 1) `audio_clip(concat)` and `audio_clip(process, save_as_new=True)` inherit `purpose="voice"`
            assert (merged_nd.config.get("params") or {}).get("purpose") == "voice"
            assert merged_nd.output.get("purpose") == "voice"
            assert (proc_nd.config.get("params") or {}).get("purpose") == "voice"
            assert proc_nd.output.get("purpose") == "voice"

            # 2) Edges for `audio_clip(concat)`, `audio_clip(process, save_as_new=True)`, and `extract_video_frame`
            #    all carry `edge_meta={"relation": "derived"}`!
            edges_all = list((await db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == canvas.id))).all())
            concat_edges = [e for e in edges_all if e.target_node_id == merged_nd.id]
            proc_edges = [e for e in edges_all if e.target_node_id == proc_nd.id]
            frame_edges = [e for e in edges_all if e.target_node_id == frame_nd.id]
            assert len(concat_edges) == 2
            assert all((e.edge_meta or {}).get("relation") == "derived" for e in concat_edges)
            assert len(proc_edges) == 1
            assert (proc_edges[0].edge_meta or {}).get("relation") == "derived"
            assert len(frame_edges) == 1
            assert (frame_edges[0].edge_meta or {}).get("relation") == "derived"

            # 3) `export_rough_cut` one-shot `subtitles=[...]` rendered via `TimelineSpec` in 1 pass
            #    with portrait `9:16` defaulting to `bold_short_white`!
            tl_spec_d = (rc_nd.config or {}).get("timeline_spec") or {}
            assert tl_spec_d.get("revision") == 1
            sub_d = tl_spec_d.get("subtitle") or {}
            assert sub_d.get("enabled") is True
            assert sub_d.get("style_preset") == "bold_short_white"
            cues_d = sub_d.get("cues") or []
            assert len(cues_d) == 1
            assert "**取消上班**" in cues_d[0]["text"]
            assert rc_nd.output.get("url")
            assert "bold_short_white" in res["results_text"]

            # 4) Context blackboard filters derived edges from `frame_nd` input mapping
            #    and renders `focused_node_ids` hint
            deps.focused_node_ids = [frame_nd.id, src_vid.id]  # type: ignore[attr-defined]
            bb_str, _, _ = await build_canvas_blackboard_and_diff(
                db=db,
                canvas=canvas,
                canvas_id=canvas.id,
                thread_id=None,
                selected_node_ids=[src_vid.id],
                focus_text="看看这张图",
                deps=deps,
            )
            assert "当前画布检视焦点" in bb_str
            assert "参考帧1" in bb_str
            frame_line = next(ln for ln in bb_str.splitlines() if "「参考帧1」" in ln)
            assert "输入映射:" not in frame_line
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_track_b2_audio_inspect_parallel_sauc_asr_and_subgrid_layout(
    tmp_path: Path,
) -> None:
    from app.agents.perception import AUDIO_PERCEPTION_PROMPT, perceive_media_nodes_for_agent

    assert "人类幼崽" in AUDIO_PERCEPTION_PROMPT or "萌宝奶音" in AUDIO_PERCEPTION_PROMPT
    assert "没有清晰的人类说话内容" in AUDIO_PERCEPTION_PROMPT

    engine, maker = await _init_db(tmp_path, "b2_inspect_layout.db")
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        wav_b = _synth_wav_bytes(1.5)
        vid_b = _synth_portrait_mp4_bytes(2.0)
        stored_wav = await storage.put_bytes(wav_b, object_key="canvas/cvs_b2_il/toddler.wav", content_type="audio/wav")
        stored_vid = await storage.put_bytes(vid_b, object_key="canvas/cvs_b2_il/src.mp4", content_type="video/mp4")

        class _FakeSaucAudioProvider:
            async def stream_transcribe(
                self,
                audio_stream: AsyncIterator[bytes],
                *,
                audio_format: str = "pcm",
                sample_rate: int = 16000,
            ) -> AsyncIterator[ASRTranscriptChunk]:
                async for _ in audio_stream:
                    pass
                yield ASRTranscriptChunk(
                    text="可恶明天又要上班我宣布取消上班",
                    is_final=True,
                    utterances=[
                        {"text": "可恶明天又要上班", "start_time": 120, "end_time": 1100},
                        {"text": "我宣布取消上班", "start_time": 1150, "end_time": 2150},
                    ],
                )

        async with maker() as db:
            user = User(
                id="usr_b2_il",
                username="b2il",
                nickname="B2IL",
                email="b2il@test.com",
                password_hash="x",
            )
            canvas = Canvas(id="cvs_b2_il", user_id=user.id, title="Inspect & Layout", settings={})
            aud_nd = CanvasNode(
                id="nod_b2_aud_ins",
                canvas_id=canvas.id,
                node_type="audio",
                title="幼崽高潮干声",
                status="done",
                position_x=100.0,
                position_y=120.0,
                config={"params": {"purpose": "voice", "is_uploaded": True}},
                output={
                    "url": stored_wav.public_url,
                    "object_key": stored_wav.object_key,
                    "mime_type": "audio/wav",
                    "source": "upload",
                    "duration": 1.5,
                },
            )
            src_vid = CanvasNode(
                id="nod_b2_vid_lay",
                canvas_id=canvas.id,
                node_type="video",
                title="竖屏母片",
                status="done",
                position_x=100.0,
                position_y=120.0,
                width=216.0,
                height=396.0,
                config={"params": {"is_uploaded": True, "source": "upload", "ratio": "9:16"}},
                output={
                    "url": stored_vid.public_url,
                    "object_key": stored_vid.object_key,
                    "mime_type": "video/mp4",
                    "source": "upload",
                    "duration": 2.0,
                    "ratio": "9:16",
                },
            )
            db.add_all([user, canvas, aud_nd, src_vid])
            await db.commit()

            reg = ModelRegistry(
                Settings(
                    deepseek_api_key="sk-ds",
                    volcengine_speech_api_key="speech-key-ok",
                )
            )
            fake_sauc = _FakeSaucAudioProvider()
            reg.resolve_audio = lambda _spec=None: (fake_sauc, "seed-audio-1.0")  # type: ignore[method-assign]

            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                models=reg,
                storage=storage,
                requester_user_id=user.id,
            )
            deps.aliases.register_node(aud_nd)
            deps.aliases.register_node(src_vid)

            # 1) `inspect(detail="video_audio")` natively accepts an `audio` node and emits "审听 1 个音频节点"!
            ins_out = await inspect_tool(
                _fake_ctx(deps, "tc_ins_aud"),
                targets=[deps.aliases.alias_of(aud_nd.id)],
                detail="video_audio",
            )
            ins_txt = ins_out.return_value if hasattr(ins_out, "return_value") else str(ins_out)
            assert "不是视频节点" not in ins_txt
            assert "未配置火山方舟多模态 Key" not in ins_txt
            assert "原生音频审听" in ins_txt
            assert "我宣布取消上班" in ins_txt
            assert any(st.get("summary") == "审听 1 个音频节点" for st in deps.steps)

            # 2) Parallel SAUC 2.0 ASR in `perceive_media_nodes_for_agent` during post-gen critique (`question=...`)
            bundle = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[src_vid],
                models=reg,
                storage=storage,
                agent_model_spec="deepseek-flash",
                requester_user_id=user.id,
                aliases=deps.aliases,
                question="请审片核查口型与台词时间戳",
            )
            assert "SAUC 专用听写 · ASR 逐句台词时间戳，句内落字需回听" in bundle.context_block
            assert "我宣布取消上班" in bundle.context_block

            # 3) Compact 2-column preprocess sub-grid + horizontal `+X` downstream generative pipeline
            vid_al = deps.aliases.alias_of(src_vid.id)
            lay_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "audio_clip",
                        "mode": "extract_audio",
                        "target": vid_al,
                        "start_sec": 0.0,
                        "end_sec": 0.9,
                        "ref": "s_a1",
                        "title": "干声1",
                    },
                    {
                        "op": "audio_clip",
                        "mode": "extract_audio",
                        "target": vid_al,
                        "start_sec": 0.9,
                        "end_sec": 1.8,
                        "ref": "s_a2",
                        "title": "干声2",
                    },
                    {
                        "op": "extract_video_frame",
                        "target": vid_al,
                        "which": "first",
                        "ref": "s_f1",
                        "title": "原帧1",
                    },
                    {
                        "op": "extract_video_frame",
                        "target": vid_al,
                        "which": "last",
                        "ref": "s_f2",
                        "title": "原帧2",
                    },
                    {
                        "op": "create_node",
                        "node_type": "audio",
                        "ref": "gen_vo",
                        "title": "复刻新台词",
                        "prompt": "明天不上班",
                    },
                    {"op": "connect", "source": "s_a1", "target": "gen_vo", "slot": "reference"},
                    {
                        "op": "create_node",
                        "node_type": "video",
                        "ref": "gen_vid",
                        "title": "HappyWan成片",
                        "params": {"ratio": "9:16"},
                    },
                    {"op": "connect", "source": "s_f1", "target": "gen_vid", "slot": "reference"},
                    {"op": "connect", "source": "gen_vo", "target": "gen_vid", "slot": "audio_drive"},
                ],
            )
            assert lay_res["ok"] is True
            slice_nodes = [await db.get(CanvasNode, deps.aliases.resolve(r)) for r in ("s_a1", "s_a2", "s_f1", "s_f2")]
            gen_vo_nd = await db.get(CanvasNode, deps.aliases.resolve("gen_vo"))
            gen_vid_nd = await db.get(CanvasNode, deps.aliases.resolve("gen_vid"))
            assert all(s is not None for s in slice_nodes) and gen_vo_nd and gen_vid_nd

            slice_xs = {round(float(s.position_x), 0) for s in slice_nodes if s is not None}
            # 4 slices wrapped into a 2-column preprocess sub-grid (2 distinct X columns, compact total height < 980px!)
            assert len(slice_xs) == 2
            min_y = min(float(s.position_y) for s in slice_nodes if s is not None)
            max_b = max(float(s.position_y) + float(s.height or 260.0) for s in slice_nodes if s is not None)
            assert (max_b - min_y) < 980.0

            # Downstream generative nodes advance strictly `+X` to the right of BOTH preprocess sub-columns!
            max_slice_right = max(float(s.position_x) + float(s.width or 260.0) for s in slice_nodes if s is not None)
            assert float(gen_vo_nd.position_x) > max_slice_right
            assert float(gen_vid_nd.position_x) > float(gen_vo_nd.position_x) + float(gen_vo_nd.width or 260.0)
    finally:
        await engine.dispose()
