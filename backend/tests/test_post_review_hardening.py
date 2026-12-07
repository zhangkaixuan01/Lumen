"""Adversarial regression tests for post-implementation review fixes (`R-01` through `R-22`)."""

from __future__ import annotations

import math
import struct
import subprocess
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import imageio_ffmpeg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm.attributes import flag_modified

import app.models  # noqa: F401
from app.agents.aliases import AliasRegistry, sanitize_reply_aliases_with_links
from app.agents.character_cards import sanitize_production_bible
from app.agents.context import build_canvas_blackboard_and_diff, normalize_pin_color
from app.agents.deps import AgentDeps, RunCostTracker
from app.agents.ops.changeset import revert_run_changeset
from app.agents.ops.serializers import (
    _is_asset_authorized,
    normalize_edge_slot,
    resolve_smart_default_node_model,
)
from app.agents.ops.spatial import _compute_push_delta
from app.agents.perception import extract_mentioned_character_ref_urls
from app.agents.tools.canvas_tools import canvas_ops, ui_action
from app.agents.tools.common import format_spatial_annotation_loc
from app.agents.tools.generation_tools import generate
from app.core.config import Settings
from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models.asset import Asset
from app.models.base import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.task import AgentRun, TaskItem
from app.models.team import Team, TeamMember
from app.models.user import User
from app.orchestration.lease import _persist_run_state
from app.orchestration.session_runner import _format_spatial_annotations
from app.providers.base import ImageGenerationRequest
from app.providers.deepseek.llm import resolve_auto_thinking_effort
from app.providers.volcengine.image import VolcengineImageProvider
from app.services.image_studio import validate_safe_studio_url
from app.services.rough_cut import render_rough_cut_media_sync
from app.storage.local import LocalStorageProvider


def _dummy_ctx(deps: AgentDeps) -> Any:
    return SimpleNamespace(deps=deps)


def _write_sine_wav(path: Path, duration_sec: float, freq_hz: float = 440.0, amp: float = 0.5) -> None:
    sr = 24000
    n_samples = int(sr * duration_sec)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n_samples):
            val = int(max(-1.0, min(1.0, amp * math.sin(2.0 * math.pi * freq_hz * (i / sr)))) * 32767)
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))


def _make_solid_mp4(ffmpeg_exe: str, out_path: Path, duration_sec: float = 2.0) -> None:
    subprocess.run(
        [
            ffmpeg_exe,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=navy:s=360x640:r=15:d={duration_sec:.2f}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )


def test_r01_ssrf_cgnat_imds_and_cross_team_asset_fail_closed() -> None:
    """R-01: Block RFC 6598 100.64.0.0/10 cloud IMDS and fail closed on cross-team direct assets."""
    with pytest.raises(ValueError):
        validate_safe_studio_url("http://100.100.100.200/latest/meta-data/")

    canvas_team_a = Canvas(
        id="cvs_ta",
        user_id="usr_a",
        title="Team A Canvas",
        space_type="team",
        team_id="team_a",
    )
    direct_team_b_asset = Asset(
        id="ast_tb_direct",
        canvas_id=None,
        media_type="image",
        storage_provider="local",
        mime_type="image/png",
        object_key="users/usr_b/secret.png",
        public_url="/static/storage/users/usr_b/secret.png",
        file_size=128,
        meta={"space_type": "team", "saved": True, "team_id": "team_b", "user_id": "usr_b"},
    )
    direct_team_a_asset = Asset(
        id="ast_ta_direct",
        canvas_id=None,
        media_type="image",
        storage_provider="local",
        mime_type="image/png",
        object_key="users/usr_a2/shared_a.png",
        public_url="/static/storage/users/usr_a2/shared_a.png",
        file_size=128,
        meta={"space_type": "team", "saved": True, "team_id": "team_a", "user_id": "usr_a2"},
    )
    assert (
        _is_asset_authorized(
            direct_team_b_asset,
            canvas=canvas_team_a,
            requester_user_id="usr_a",
            asset_canvas=None,
        )
        is False
    )
    assert (
        _is_asset_authorized(
            direct_team_a_asset,
            canvas=canvas_team_a,
            requester_user_id="usr_a",
            asset_canvas=None,
        )
        is True
    )


@pytest.mark.asyncio
async def test_r02_r08_r14_blackboard_prompt_pins_and_bible_labels() -> None:
    """R-02, R-08, R-14: No false-positive modified prompt banner; unified 5-color pins & 9 bible ratios."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            user = User(
                id="u_bb",
                email="bb@lumen.test",
                username="bb",
                nickname="bb",
                password_hash=hash_password("pw"),
            )
            bible = sanitize_production_bible(
                {
                    "default_ratio": "4:5",
                    "visual_style": "胶片暖绿暗调",
                    "negative_constraints": "严禁塑料感",
                    "audio_pacing": "语速1.05x",
                }
            )
            assert bible is not None and bible["default_ratio"] == "4:5"

            cvs = Canvas(
                id="c_bb",
                user_id="u_bb",
                title="黑板精度测试",
                settings={"production_bible": bible},
            )
            # Legacy/completed node where prompt is only in `versions[0].prompt` (not edited by user)
            nd_unedited = CanvasNode(
                id="nod_unedit",
                canvas_id="c_bb",
                node_type="image",
                title="未改词节点",
                status="done",
                version=1,
                config={"prompt": "雨夜霓虹特写", "pin_colors": ["rose"]},
                output={
                    "url": "http://test/v1.png",
                    "media_caption": "雨夜霓虹人物特写",
                    "media_caption_url": "http://test/v1.png",
                    "active_version": 1,
                    "versions": [{"version": 1, "prompt": "雨夜霓虹特写", "url": "http://test/v1.png"}],
                },
            )
            # Completed node where user actually edited `config.prompt`
            nd_edited = CanvasNode(
                id="nod_edit",
                canvas_id="c_bb",
                node_type="image",
                title="已改词节点",
                status="done",
                version=1,
                config={"prompt": "晴天海边全景"},
                output={
                    "url": "http://test/v1b.png",
                    "prompt": "雨夜霓虹特写",
                    "active_version": 1,
                    "versions": [{"version": 1, "prompt": "雨夜霓虹特写", "url": "http://test/v1b.png"}],
                },
            )
            db.add_all([user, cvs, nd_unedited, nd_edited])
            await db.commit()

            assert normalize_pin_color("需修改") == "rose"
            assert normalize_pin_color("待确认") == "amber"
            assert normalize_pin_color("精选") == "purple"

            bb_res = await build_canvas_blackboard_and_diff(
                db=db,
                canvas=cvs,
                canvas_id="c_bb",
                thread_id=None,
                selected_node_ids=["nod_unedit", "nod_edit"],
                focus_text="",
                production_bible=bible,
            )
            bb_text = bb_res[0]
            lines_by_title = {
                ln: ln for ln in bb_text.splitlines() if "未改词节点" in ln or "已改词节点" in ln
            }
            unedit_lines = [ln for ln in lines_by_title if "未改词节点" in ln]
            edit_lines = [ln for ln in lines_by_title if "已改词节点" in ln]
            assert unedit_lines and "⚠️用户已修改待跑新提示词" not in unedit_lines[0]
            assert "需修改(rose)" in unedit_lines[0]
            assert edit_lines and "⚠️用户已修改待跑新提示词" in edit_lines[0]
            assert "default_ratio:" not in bb_text
            assert "audio_pacing:" not in bb_text
            assert "4:5" in bb_text
    finally:
        await engine.dispose()


def test_r03_r09_r10_r18_r20_r21_pure_unit_invariants() -> None:
    """R-03, R-09, R-10, R-18, R-20, R-21: Point norms, compliant links, mask slot 1, push-apart & effort."""
    # R-03: point_norm `{x_pct, y_pct}` in both initial turn and mid-run steer formatters
    pt_ann = {
        "kind": "point",
        "target_node_id": "nod_hero",
        "target_node_title": "主角特写",
        "point_norm": {"x_pct": 65.2, "y_pct": 31.8},
        "note": "修复手部细节",
    }
    sr_fmt = _format_spatial_annotations([pt_ann])
    assert "65%" in sr_fmt and "32%" in sr_fmt
    cm_fmt = format_spatial_annotation_loc(pt_ann)
    assert "0.00,0.00" not in cm_fmt and ("65" in cm_fmt and "32" in cm_fmt)

    # R-09: Compliant `[Title]` pills emit 0-based `entity_links`; `resolve(preferred_ids=[])` keeps viewport priority
    t_old = datetime.now(UTC) - timedelta(minutes=10)
    t_new = datetime.now(UTC)
    n1 = CanvasNode(id="nod_1", canvas_id="c1", node_type="image", title="主视觉", updated_at=t_old)
    n2 = CanvasNode(id="nod_2", canvas_id="c1", node_type="image", title="主视觉", updated_at=t_new)
    n_vp = CanvasNode(id="nod_vp", canvas_id="c1", node_type="image", title="主视觉", updated_at=t_old)
    reg = AliasRegistry([n1, n2, n_vp], preferred_ids=["nod_vp"])
    assert reg.resolve("主视觉", preferred_ids=[]) == "nod_vp"

    reg2 = AliasRegistry([n1, n2])
    assert reg2.resolve("主视觉") == "nod_2"  # most recently updated wins
    cleaned, links = sanitize_reply_aliases_with_links(
        f"对比了 [主视觉] 与新建的 {reg2.alias_of('nod_1')}，建议保留 [主视觉]。",
        reg2,
    )
    assert cleaned == "对比了 [主视觉] 与新建的 [主视觉]，建议保留 [主视觉]。"
    assert links == [
        {"title": "主视觉", "node_id": "nod_2", "occ": 0},
        {"title": "主视觉", "node_id": "nod_1", "occ": 1},
        {"title": "主视觉", "node_id": "nod_2", "occ": 2},
    ]

    # R-10: VolcengineImageProvider pins `mask_image_url` strictly at index 1 (`参考图2`)
    prov = VolcengineImageProvider(Settings(volcengine_ark_api_key="dummy_key"))
    kwargs = prov.build_request_kwargs(
        ImageGenerationRequest(
            prompt="局部替换饰品",
            model_id="doubao-seedream-5-0-lite",
            reference_image_urls=["https://cdn.test/base.png", "https://cdn.test/style_ref.png"],
            mask_image_url="https://cdn.test/mask.png",
        )
    )
    assert kwargs["image"] == [
        "https://cdn.test/base.png",
        "https://cdn.test/mask.png",
        "https://cdn.test/style_ref.png",
    ]

    # R-18: `_compute_push_delta` pushes a left-side neighbor to the LEFT, never +1000px to the right
    dx, dy = _compute_push_delta(
        200.0,
        100.0,
        800.0,
        400.0,
        -150.0,
        120.0,
        380.0,
        360.0,
        exp_l=20.0,
        exp_r=350.0,
        exp_t=0.0,
        exp_b=0.0,
        gutter=120.0,
    )
    assert dx < 0 and dy == 0

    # R-20 & R-04: 2-char character name does NOT match bare prose, only `@name` or `explicit_character_ids`
    cards = [
        {
            "id": "char_sj",
            "name": "少女",
            "reference_image_urls": ["https://cdn.test/girl_ref.png"],
        }
    ]
    assert extract_mentioned_character_ref_urls("雨夜街头的少女撑伞走过", cards) == []
    assert extract_mentioned_character_ref_urls("雨夜街头的 @少女 撑伞走过", cards) == [
        "https://cdn.test/girl_ref.png"
    ]
    assert extract_mentioned_character_ref_urls(
        "雨夜街头的少女撑伞走过", cards, explicit_character_ids=["char_sj"]
    ) == ["https://cdn.test/girl_ref.png"]

    # R-21: `resolve_auto_thinking_effort` alias + `user_steer` structural `"none"` routing
    assert (
        resolve_auto_thinking_effort(
            "auto",
            goal="把选中的节点打组并重命名为第一场",
            has_media_or_attachments=True,
            resume_reason="user_steer",
        )
        == "none"
    )


def test_r06_rough_cut_bgm_survives_after_short_voiceover_eof(tmp_path: Path) -> None:
    """R-06: When voiceover (1.2s) < video (3.6s), `sidechaincompress` must NOT cut BGM to silence after 1.2s."""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    v1 = tmp_path / "c1.mp4"
    v2 = tmp_path / "c2.mp4"
    vo = tmp_path / "short_vo.wav"
    bgm = tmp_path / "full_bgm.wav"
    out_mp4 = tmp_path / "rough_out.mp4"

    _make_solid_mp4(ffmpeg_exe, v1, duration_sec=1.8)
    _make_solid_mp4(ffmpeg_exe, v2, duration_sec=1.8)
    _write_sine_wav(vo, duration_sec=1.1, freq_hz=660.0, amp=0.6)
    _write_sine_wav(bgm, duration_sec=4.5, freq_hz=330.0, amp=0.55)

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    mp4_bytes, total_dur, target_w, target_h, resolved_ratio = render_rough_cut_media_sync(
        clip_paths=[v1, v2],
        audio_path=vo,
        bgm_path=bgm,
        bgm_volume_db=-6.0,
        raw_subtitle_text="",
        resolution="720p",
        ratio="auto",
        transition="cut",
        work_dir=work_dir,
        node_dim_hints=[(378, 200)],  # R-12: fake 16:9 UI card dims must NOT override real 360x640 9:16 video!
    )
    out_mp4.write_bytes(mp4_bytes)
    assert total_dur >= 3.4
    assert resolved_ratio == "9:16"
    assert (target_w, target_h) == (720, 1280)

    # Extract tail audio from 2.0s to 3.4s (well after the 1.1s voiceover ended!) as raw s16le PCM
    tail_pcm = subprocess.run(
        [
            ffmpeg_exe,
            "-ss",
            "2.0",
            "-t",
            "1.3",
            "-i",
            str(out_mp4),
            "-f",
            "s16le",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-",
        ],
        check=True,
        capture_output=True,
    ).stdout
    samples = struct.unpack(f"<{len(tail_pcm) // 2}h", tail_pcm)
    assert len(samples) > 8000
    rms = math.sqrt(sum(float(s) * float(s) for s in samples) / len(samples))
    assert rms > 400.0, f"Expected audible BGM after short VO EOF, got dead silence (rms={rms:.1f})"


@pytest.mark.asyncio
async def test_r04_r07_r11_r16_r19_edge_patch_card_gate_and_version_revert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R-04, R-07, R-11, R-16, R-19: Edge slot PATCH API, card gate on queued v2, reopen_comment & object_key sync."""
    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    async def _false_coro(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr("app.agents.tools.canvas_tools._safe_publish", _noop_pub)
    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", _noop_pub)
    monkeypatch.setattr("app.agents.ops.changeset._safe_publish", _noop_pub)
    monkeypatch.setattr("app.core.redis.is_node_locked", _false_coro)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'hardening.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )

    try:
        async with maker() as db:
            user = User(
                id="usr_hrd",
                email="hrd@lumen.test",
                username="hrd",
                nickname="hrd",
                password_hash=hash_password("pw123456"),
            )
            team = Team(id="tm_hrd", name="Hardening Team", owner_id="usr_hrd", is_default=True)
            tm = TeamMember(team_id="tm_hrd", user_id="usr_hrd", role="owner")
            cvs = Canvas(
                id="cvs_hrd",
                user_id="usr_hrd",
                team_id="tm_hrd",
                space_type="personal",
                title="Hardening Canvas",
                settings={
                    "comments": [
                        {
                            "id": "cmt_1",
                            "text": "请调亮暗部",
                            "author_id": "usr_hrd",
                            "author_name": "hrd",
                            "resolved": True,
                            "replies": [],
                        }
                    ]
                },
            )
            n_img = CanvasNode(
                id="nod_img_v",
                canvas_id="cvs_hrd",
                node_type="image",
                title="候选A",
                status="done",
                version=2,
                config={"prompt": "v2 prompt"},
                output={
                    "url": "/static/storage/v2.png",
                    "object_key": "key_v2.png",
                    "prompt": "v2 prompt",
                    "active_version": 2,
                    "versions": [
                        {
                            "version": 1,
                            "url": "/static/storage/v1.png",
                            "object_key": "key_v1.png",
                            "prompt": "v1 prompt",
                        },
                        {
                            "version": 2,
                            "url": "/static/storage/v2.png",
                            "object_key": "key_v2.png",
                            "prompt": "v2 prompt",
                        },
                    ],
                },
            )
            n_vid_queued_v2 = CanvasNode(
                id="nod_vid_qv2",
                canvas_id="cvs_hrd",
                node_type="video",
                title="重跑中候选B",
                status="queued",
                version=1,
                config={"prompt": "v2 regenerating"},
                output={"url": "/static/storage/old_v1.mp4", "prompt": "v1"},
            )
            n_img_c = CanvasNode(
                id="nod_img_c",
                canvas_id="cvs_hrd",
                node_type="image",
                title="候选C",
                status="done",
                output={"url": "/static/storage/c.png", "prompt": "c"},
            )
            n_img_d = CanvasNode(
                id="nod_img_d",
                canvas_id="cvs_hrd",
                node_type="image",
                title="候选D",
                status="done",
                output={"url": "/static/storage/d.png", "prompt": "d"},
            )
            edge = CanvasEdge(
                id="edg_slot_1",
                canvas_id="cvs_hrd",
                source_node_id="nod_img_v",
                target_node_id="nod_vid_qv2",
                edge_meta={},
            )
            run = AgentRun(id="run_hrd", canvas_id="cvs_hrd", goal="hardening", status="running", state={})
            db.add_all([user, team, tm, cvs, n_img, n_vid_queued_v2, n_img_c, n_img_d, edge, run])
            await db.commit()

            # 1) R-07: PATCH /api/v1/canvases/{canvas_id}/edges/{edge_id} stores string slot & clears cleanly
            async def _override_db() -> Any:
                async with maker() as s:
                    yield s

            app.dependency_overrides[get_db] = _override_db
            try:
                token = create_access_token("usr_hrd")
                headers = {"Authorization": f"Bearer {token}"}
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                    r_set = await ac.patch(
                        "/api/v1/canvases/cvs_hrd/edges/edg_slot_1",
                        json={"edge_meta": {"slot": "first_frame"}},
                        headers=headers,
                    )
                    assert r_set.status_code == 200
                    assert r_set.json()["edge_meta"] == {"slot": "first_frame"}

                    r_clr = await ac.patch(
                        "/api/v1/canvases/cvs_hrd/edges/edg_slot_1",
                        json={"edge_meta": {"slot": None}},
                        headers=headers,
                    )
                    assert r_clr.status_code == 200
                    assert r_clr.json()["edge_meta"] == {}
            finally:
                app.dependency_overrides.pop(get_db, None)

            # Verify normalize_edge_slot synonyms
            assert normalize_edge_slot("ref_audio") == ("audio_drive", None)
            assert normalize_edge_slot("ref_video") == ("video_ref", None)

            # 2) R-04: `_persist_run_state` saves `explicit_character_ids`
            reg = AliasRegistry([n_img, n_vid_queued_v2, n_img_c, n_img_d])
            deps = AgentDeps(
                canvas_id="cvs_hrd",
                db=db,
                models=SimpleNamespace(),
                storage=storage,
                run_id="run_hrd",
                requester_user_id="usr_hrd",
                aliases=reg,
                cost=RunCostTracker(budget_cny=15.0),
                explicit_character_ids=["char_linwan"],
            )
            await _persist_run_state(run.id, deps)
            await db.refresh(run)
            assert (run.state or {}).get("explicit_character_ids") == ["char_linwan"]

            # 3) R-16: `compare_candidates` rejects `queued` v2 node even when it still has old v1 `output.url`
            gate_msg = await ui_action(
                _dummy_ctx(deps),
                kind="compare_candidates",
                targets=[reg.alias_of("nod_img_v"), reg.alias_of("nod_vid_qv2")],
            )
            assert "await_generations" in gate_msg or "未完成" in gate_msg

            # Disjoint multi-shot `compare_candidates` cards with default label both survive!
            await ui_action(
                _dummy_ctx(deps),
                kind="compare_candidates",
                targets=[reg.alias_of("nod_img_v"), reg.alias_of("nod_img_c")],
            )
            await ui_action(
                _dummy_ctx(deps),
                kind="compare_candidates",
                targets=[reg.alias_of("nod_img_c"), reg.alias_of("nod_img_d")],
            )
            cc_cards = [a for a in deps.client_actions if a.get("action") == "compare_candidates"]
            assert len(cc_cards) == 2

            # 4) R-11 & R-19: `set_active_version` syncs `object_key` & `prompt`; `reopen_comment` + revert works!
            await canvas_ops(
                _dummy_ctx(deps),
                ops=[
                    {"op": "set_active_version", "target": reg.alias_of("nod_img_v"), "version": 1},
                    {"op": "reopen_comment", "comment_id": "cmt_1"},
                ],
            )
            await db.refresh(n_img)
            await db.refresh(cvs)
            assert n_img.output["object_key"] == "key_v1.png"
            assert n_img.output["prompt"] == "v1 prompt"
            assert n_img.config["prompt"] == "v1 prompt"
            assert cvs.settings["comments"][0]["resolved"] is False

            run.status = "completed"
            run.state = {"changeset": deps.changeset}
            flag_modified(run, "state")
            await db.commit()

            rev_res = await revert_run_changeset(db=db, run=run)
            assert rev_res["reverted"] >= 2
            await db.refresh(cvs)
            assert cvs.settings["comments"][0]["resolved"] is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_node_model_catalog_normalization_blackboard_and_cross_modality_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching image/video nodes to Flash normalizes prefix, blocks wrong modality & updates L1."""
    from app.core.pricing import estimate_generation_cost_cny
    from app.providers.registry import ModelRegistry

    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    async def _false_coro(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr("app.agents.tools.canvas_tools._safe_publish", _noop_pub)
    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", _noop_pub)
    monkeypatch.setattr("app.core.redis.is_node_locked", _false_coro)

    # 1) Legacy unprefixed DB model specs resolve cleanly without ValueError
    reg_models = ModelRegistry(Settings(volcengine_ark_api_key="dummy"))
    _, img_mid = reg_models.resolve_image("doubao-seedream-5-0-flash")
    _, vid_mid = reg_models.resolve_video("doubao-seedance-2-5-flash")
    assert img_mid == "doubao-seedream-5-0-flash"
    assert vid_mid == "doubao-seedance-2-5-flash"

    # 2) Seedance 2.5 Flash cost estimate is lower than flagship Seedance 2.5
    c_std, _ = estimate_generation_cost_cny(
        "video", "volcengine:doubao-seedance-2-5-260628", {"duration": 5, "resolution": "720p"}
    )
    c_flash, _ = estimate_generation_cost_cny(
        "video", "volcengine:doubao-seedance-2-5-flash", {"duration": 5, "resolution": "720p"}
    )
    assert c_flash < c_std

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'model_switch.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage_m"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )

    try:
        async with maker() as db:
            user = User(
                id="usr_adm",
                email="adm@lumen.test",
                username="admin_test",
                nickname="admin",
                password_hash=hash_password("pw123456"),
            )
            cvs = Canvas(id="cvs_adm", user_id="usr_adm", title="反派获胜短视频创意")
            n_img1 = CanvasNode(
                id="nod_m_img1",
                canvas_id="cvs_adm",
                node_type="image",
                title="镜01 · 枪口下的微笑",
                status="done",
                config={"prompt": "反派微笑特写"},
                output={"url": "http://test/old.png", "model_id": "volcengine:doubao-seedream-5-5-261028"},
            )
            n_img2 = CanvasNode(
                id="nod_m_img2",
                canvas_id="cvs_adm",
                node_type="image",
                title="镜02 · 手机里的母亲",
                status="idle",
                config={"prompt": "手机屏幕特写"},
            )
            n_vid1 = CanvasNode(
                id="nod_m_vid1",
                canvas_id="cvs_adm",
                node_type="video",
                title="01 · 枪口下的微笑",
                status="idle",
                config={"prompt": "缓慢推镜"},
            )
            run = AgentRun(id="run_adm", canvas_id="cvs_adm", goal="切换成flash", status="running")
            db.add_all([user, cvs, n_img1, n_img2, n_vid1, run])
            await db.commit()

            aliases = AliasRegistry([n_img1, n_img2, n_vid1])
            deps = AgentDeps(
                canvas_id="cvs_adm",
                db=db,
                models=reg_models,
                storage=storage,
                run_id="run_adm",
                requester_user_id="usr_adm",
                aliases=aliases,
                cost=RunCostTracker(budget_cny=15.0),
            )

            # Update using unprefixed `doubao-seedream-5-0-flash`, bare `flash`, and `Seedance 2.5 Flash`,
            # plus test cross-modality rejection (`deepseek-flash` on an image node)!
            op_out = await canvas_ops(
                _dummy_ctx(deps),
                ops=[
                    {
                        "op": "update_node",
                        "target": aliases.alias_of("nod_m_img1"),
                        "model": "doubao-seedream-5-0-flash",
                    },
                    {
                        "op": "update_node",
                        "target": aliases.alias_of("nod_m_img2"),
                        "model": "flash",
                    },
                    {
                        "op": "update_node",
                        "target": aliases.alias_of("nod_m_vid1"),
                        "model": "Seedance 2.5 Flash",
                    },
                    {
                        "op": "update_node",
                        "target": aliases.alias_of("nod_m_img2"),
                        "model": "deepseek-flash",
                    },
                ],
            )
            assert "Seedream 5.0 Flash" in op_out
            assert "Seedance 2.5 Flash" in op_out
            assert "update_node 失败" in op_out and "text 模态" in op_out

            await db.refresh(n_img1)
            await db.refresh(n_img2)
            await db.refresh(n_vid1)
            assert n_img1.config["model"] == "volcengine:doubao-seedream-5-0-flash"
            assert n_img2.config["model"] == "volcengine:doubao-seedream-5-0-flash"
            assert n_vid1.config["model"] == "volcengine:doubao-seedance-2-5-flash"

            # L1 blackboard must show the newly configured canonical `volcengine:doubao-seedream-5-0-flash`
            # (NOT hidden behind `out.model_id` and NOT stripped of `volcengine:`!)
            bb_txt, _, _ = await build_canvas_blackboard_and_diff(
                db=db,
                canvas=cvs,
                canvas_id="cvs_adm",
                thread_id=None,
                selected_node_ids=["nod_m_img1", "nod_m_vid1"],
                focus_text="",
            )
            assert "模型:volcengine:doubao-seedream-5-0-flash" in bb_txt
            assert "模型:volcengine:doubao-seedance-2-5-flash" in bb_txt
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_smart_media_tier_routing_and_approval_task_model_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 3-layer media model tiering (`auto` / `economy` / `quality`) & approval `task_models` switch."""
    # 1. Pure unit verification of `resolve_smart_default_node_model`
    # Storyboard batch (>=3 images or >=2 videos) under `auto` -> Flash
    assert (
        resolve_smart_default_node_model("image", media_tier="auto", batch_modality_count=4)
        == "volcengine:doubao-seedream-5-0-flash"
    )
    assert (
        resolve_smart_default_node_model("video", media_tier="auto", batch_modality_count=3)
        == "volcengine:doubao-seedance-2-5-flash"
    )
    # Character sheet / anchor turnaround or mask inpaint under `auto` -> Flagship 5.5 even in a batch!
    assert (
        resolve_smart_default_node_model(
            "image",
            media_tier="auto",
            title="女主三视图角色设定卡",
            batch_modality_count=4,
        )
        == "volcengine:doubao-seedream-5-5-261028"
    )
    assert (
        resolve_smart_default_node_model(
            "image",
            media_tier="auto",
            has_inpaint_mask=True,
            batch_modality_count=4,
        )
        == "volcengine:doubao-seedream-5-5-261028"
    )
    # Video with multimodal audio drive or 1080p under `auto` -> Flagship Seedance 2.5
    assert (
        resolve_smart_default_node_model(
            "video",
            media_tier="auto",
            has_multimodal_video_ref=True,
            batch_modality_count=3,
        )
        == "volcengine:doubao-seedance-2-5-260628"
    )
    assert (
        resolve_smart_default_node_model(
            "video",
            media_tier="auto",
            params={"resolution": "1080p"},
        )
        == "volcengine:doubao-seedance-2-5-260628"
    )
    # `economy` tier defaults even a single hero poster to Flash; `quality` defaults a batch to Flagship
    assert (
        resolve_smart_default_node_model("image", media_tier="economy", batch_modality_count=1)
        == "volcengine:doubao-seedream-5-0-flash"
    )
    assert (
        resolve_smart_default_node_model("video", media_tier="quality", batch_modality_count=5)
        == "volcengine:doubao-seedance-2-5-260628"
    )

    # 2. End-to-end `generate` (smart mode -> `waiting_approval`) + `/approve` with `task_models` override!
    async def _noop_pub(*_a: Any, **_kw: Any) -> str:
        return "1-0"

    async def _false_coro(*_a: Any, **_k: Any) -> bool:
        return False

    class _DummyArqPool:
        def __init__(self) -> None:
            self.jobs: list[tuple[Any, ...]] = []

        async def enqueue_job(self, *args: Any, **_kwargs: Any) -> None:
            self.jobs.append(args)

    dummy_pool = _DummyArqPool()

    async def _get_pool() -> _DummyArqPool:
        return dummy_pool

    monkeypatch.setattr("app.agents.tools.generation_tools._safe_publish", _noop_pub)
    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.approvals._safe_publish", _noop_pub)
    monkeypatch.setattr("app.orchestration.approvals.get_arq_pool", _get_pool)
    monkeypatch.setattr("app.agents.canvas_agent.is_node_locked", _false_coro)

    from app.providers import ModelRegistry

    settings_obj = Settings(
        storage_local_root=str(tmp_path / "storage_tier"),
        storage_public_base_url="http://testserver/static/storage",
        deepseek_api_key="sk-ds-test",
        volcengine_ark_api_key="ark-key-test",
    )
    reg_models = ModelRegistry(settings_obj)
    storage = LocalStorageProvider(settings_obj)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tier_approve.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with maker() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with maker() as db:
            from app.core.user_credentials import apply_user_credentials_patch

            user = User(
                id="usr_tier",
                email="tier@lumen.test",
                username="tier_user",
                nickname="TierUser",
                password_hash=hash_password("pw123456"),
            )
            apply_user_credentials_patch(
                user,
                {
                    "deepseek_api_key": "sk-ds-test",
                    "volcengine_ark_api_key": "ark-key-test",
                },
            )
            cvs = Canvas(id="cvs_tier", user_id="usr_tier", title="分层与审批改模测试")
            run = AgentRun(
                id="run_tier",
                canvas_id="cvs_tier",
                goal="出 2 段分镜视频",
                status="running",
                state={"run_config": {"requester_user_id": "usr_tier"}},
            )
            db.add_all([user, cvs, run])
            await db.commit()

            deps = AgentDeps(
                canvas_id="cvs_tier",
                db=db,
                models=reg_models,
                storage=storage,
                run_id="run_tier",
                requester_user_id="usr_tier",
                generation_mode="smart",
                media_tier="auto",
                aliases=AliasRegistry([]),
                cost=RunCostTracker(budget_cny=20.0),
            )

            # Create 2 video nodes WITHOUT specifying `model` (v1 auto-tiered, v2 user-locked to Flagship!)
            await canvas_ops(
                _dummy_ctx(deps),
                ops=[
                    {"op": "create_node", "node_type": "video", "title": "分镜视频 01", "ref": "v1"},
                    {
                        "op": "create_node",
                        "node_type": "video",
                        "title": "分镜视频 02",
                        "ref": "v2",
                        "model": "volcengine:doubao-seedance-2-5-260628",
                    },
                ],
            )
            gen_msg = await generate(
                _dummy_ctx(deps),
                items=[
                    {"target": "v1", "prompt": "镜头 1 推镜"},
                    {"target": "v2", "prompt": "镜头 2 特写"},
                ],
            )
            assert "等待用户审批" in gen_msg
            assert deps.suspend_reason == "waiting_approval"

            # Sync run status to `waiting_approval`
            run.status = "waiting_approval"
            run.state = {
                "run_config": {"requester_user_id": "usr_tier"},
                "waiting_approval_task_ids": list(deps.waiting_approval_task_ids),
                "cost": deps.cost.to_dict(),
            }
            flag_modified(run, "state")
            await db.commit()

            v1_id = deps.aliases.resolve("v1")
            v2_id = deps.aliases.resolve("v2")
            assert v1_id and v2_id
            v1_nd = await db.get(CanvasNode, v1_id)
            v2_nd = await db.get(CanvasNode, v2_id)
            assert v1_nd is not None and v2_nd is not None
            # v1 had omitted `model` -> auto-routed to Seedance 2.5 Flash; v2 kept explicit Flagship!
            assert v1_nd.config["model"] == "volcengine:doubao-seedance-2-5-flash"
            assert v2_nd.config["model"] == "volcengine:doubao-seedance-2-5-260628"

            t1_id, t2_id = deps.waiting_approval_task_ids[0], deps.waiting_approval_task_ids[1]
            t1_row = await db.get(TaskItem, t1_id)
            t2_row = await db.get(TaskItem, t2_id)
            assert t1_row is not None and t2_row is not None
            assert t1_row.result_payload["estimated_cny"] == 1.5
            assert t2_row.result_payload["estimated_cny"] == 2.5

        # Now user clicks "全切 Flash" on the approval card and approves via HTTP API!
        token = create_access_token("usr_tier")
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            resp = await client.post(
                "/api/v1/canvases/cvs_tier/runs/run_tier/approve",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "approved_task_ids": [t1_id, t2_id],
                    "skipped_task_ids": [],
                    "task_models": {
                        t1_id: "volcengine:doubao-seedance-2-5-flash",
                        t2_id: "volcengine:doubao-seedance-2-5-flash",
                    },
                },
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "waiting_generation"

        async with maker() as db2:
            v2_after = await db2.get(CanvasNode, v2_id)
            t2_after = await db2.get(TaskItem, t2_id)
            run_after = await db2.get(AgentRun, "run_tier")
            assert v2_after is not None and t2_after is not None and run_after is not None
            assert v2_after.config["model"] == "volcengine:doubao-seedance-2-5-flash"
            assert "model_source" not in v2_after.config
            assert t2_after.result_payload["model_spec"] == "volcengine:doubao-seedance-2-5-flash"
            assert t2_after.result_payload["estimated_cny"] == 1.5
            # Total reserved_cny recomputed to 1.5 + 1.5 = 3.0 (down from 4.0)!
            assert run_after.state["cost"]["reserved_cny"] == 3.0
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
