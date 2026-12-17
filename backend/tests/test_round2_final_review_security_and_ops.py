"""Dedicated Round-2 Final Review regression tests for backend security, orchestration, and agent ops/tools."""

from __future__ import annotations

import io
import math
import struct
import wave
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai import RunContext
from pydantic_ai.usage import RunUsage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.canvas_ops import execute_canvas_ops_batch
from app.agents.character_cards import sanitize_character_cards
from app.agents.deps import AgentDeps
from app.agents.ops.spatial import _layout_flow_dag, apply_auto_layout
from app.agents.perception import LoadedMedia, run_sauc_timestamped_asr_for_media
from app.agents.tools.canvas_tools import inspect as inspect_tool
from app.agents.tools.common import _drain_steers_suffix
from app.core.config import Settings
from app.core.database import release_readonly_tx
from app.models import AgentRun, Base, UserVoiceClone
from app.models.audit import UsageAuditLog
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.team import Team, TeamMember
from app.models.user import User
from app.orchestration.direct_runner import (
    _select_unambiguous_card_for_vc_backfill_with_reason,
    execute_node_directly,
)
from app.providers.base import AudioGenerationRequest, MediaGenerationResult
from app.providers.dashscope.audio import COSYVOICE_V3_FLASH_MODEL_ID, QWEN_TTS_VC_MODEL_ID
from app.providers.registry import ModelRegistry
from app.services.usage_audit import drain_pending_audit_tasks, set_audit_session_factory
from app.storage.local import LocalStorageProvider


def _make_sine_wav_bytes(duration_sec: float = 1.2, sample_rate: int = 16000) -> bytes:
    n_samples = int(duration_sec * sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            sample = int(12000 * math.sin(2.0 * math.pi * 440.0 * (i / sample_rate)))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_upsert_character_card_voice_auth_and_shared_scope(tmp_path: Path) -> None:
    """P0-1: `handle_upsert_character_card` authorizes `voice_reference_audio_url` across all entrypoints,
    validates `voice_clone_id` ownership & readiness, and blocks private storage keys on shared team cards.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    storage = LocalStorageProvider(
        Settings(
            local_storage_dir=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    wav_bytes = _make_sine_wav_bytes(1.0)
    stored_victim = await storage.put_bytes(
        wav_bytes,
        object_key="canvas/cvs_victim/audio/secret_ref.wav",
        content_type="audio/wav",
    )
    stored_same_canvas = await storage.put_bytes(
        wav_bytes,
        object_key="canvas/cvs_owner/audio/valid_ref.wav",
        content_type="audio/wav",
    )
    stored_user_private = await storage.put_bytes(
        wav_bytes,
        object_key="users/u_owner/voice_clones/private_sample.wav",
        content_type="audio/wav",
    )

    try:
        async with maker() as db:
            owner = User(
                id="u_owner",
                username="owner1",
                nickname="Owner",
                email="owner1@test.com",
                password_hash="x",
            )
            other = User(
                id="u_other",
                username="other1",
                nickname="Other",
                email="other1@test.com",
                password_hash="x",
            )
            team = Team(id="tm_sec", name="SecTeam", owner_id=owner.id)
            tm_owner = TeamMember(
                id="tmm_1", team_id=team.id, user_id=owner.id, role="owner"
            )
            tm_other = TeamMember(
                id="tmm_2", team_id=team.id, user_id=other.id, role="editor"
            )
            cvs_owner = Canvas(
                id="cvs_owner",
                user_id=owner.id,
                space_type="personal",
                title="Owner Canvas",
                settings={},
            )
            cvs_victim = Canvas(
                id="cvs_victim",
                user_id=other.id,
                space_type="personal",
                title="Victim Canvas",
                settings={},
            )
            cvs_team = Canvas(
                id="cvs_team",
                user_id=owner.id,
                team_id=team.id,
                space_type="team",
                title="Shared Team Canvas",
                settings={
                    "character_cards": sanitize_character_cards(
                        [
                            {
                                "id": "chr_src_leak",
                                "name": "外部源角色",
                                "voice_clone_id": "vcl_other_owned",
                                "voice_model_spec": f"dashscope:{COSYVOICE_V3_FLASH_MODEL_ID}",
                                "voice_reference_audio_url": stored_victim.public_url,
                            }
                        ]
                    )
                },
            )
            vcl_owner_ready = UserVoiceClone(
                id="vcl_owner_ok",
                user_id=owner.id,
                provider="dashscope",
                target_model=COSYVOICE_V3_FLASH_MODEL_ID,
                vendor_voice_id="cosy_owner_v1",
                name="OwnerClone",
                source_audio_sha256="a" * 64,
                source_audio_url=stored_same_canvas.public_url,
                status="ready",
            )
            vcl_owner_private = UserVoiceClone(
                id="vcl_owner_priv",
                user_id=owner.id,
                provider="dashscope",
                target_model=COSYVOICE_V3_FLASH_MODEL_ID,
                vendor_voice_id="cosy_owner_priv",
                name="OwnerPrivateClone",
                source_audio_sha256="b" * 64,
                source_audio_url=stored_user_private.public_url,
                status="ready",
            )
            vcl_other_ready = UserVoiceClone(
                id="vcl_other_owned",
                user_id=other.id,
                provider="dashscope",
                target_model=COSYVOICE_V3_FLASH_MODEL_ID,
                vendor_voice_id="cosy_other_v1",
                name="OtherClone",
                source_audio_sha256="c" * 64,
                source_audio_url=stored_victim.public_url,
                status="ready",
            )
            tampered_aud_nd = CanvasNode(
                id="nod_tampered_aud",
                canvas_id=cvs_owner.id,
                node_type="audio",
                title="篡改音频节点",
                status="done",
                config={},
                output={"url": stored_victim.public_url, "source": "upload"},
            )
            db.add_all(
                [
                    owner,
                    other,
                    team,
                    tm_owner,
                    tm_other,
                    cvs_owner,
                    cvs_victim,
                    cvs_team,
                    vcl_owner_ready,
                    vcl_owner_private,
                    vcl_other_ready,
                    tampered_aud_nd,
                ]
            )
            await db.commit()

            deps = AgentDeps(
                canvas_id=cvs_owner.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                requester_user_id=owner.id,
            )
            deps.aliases.register_node(tampered_aud_nd)

            # 1) Reject unauthorized cross-canvas `/static/storage/canvas/cvs_victim/...`
            res_cross = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "越权音频角色",
                        "voice_reference_audio_url": stored_victim.public_url,
                    }
                ],
            )
            assert "拒绝" in res_cross["results_text"]
            await db.refresh(cvs_owner)
            assert not list((cvs_owner.settings or {}).get("character_cards") or [])

            # 2) Reject pure image extension in `voice_reference_audio_url`
            res_img = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "图片冒充音频",
                        "voice_reference_audio_url": "https://cdn.example.com/fake_audio.png",
                    }
                ],
            )
            assert "拒绝" in res_img["results_text"]

            # 3) Reject unowned and non-existent `voice_clone_id`
            res_unowned_vcl = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "盗用音色角色",
                        "voice_clone_id": "vcl_other_owned",
                    }
                ],
            )
            assert "拒绝" in res_unowned_vcl["results_text"]

            res_missing_vcl = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "不存在音色角色",
                        "voice_clone_id": "vcl_does_not_exist",
                    }
                ],
            )
            assert "拒绝" in res_missing_vcl["results_text"]

            # 4) `_bind_voice_from_audio_node` ignores unauthorized tampered node URL
            res_tampered_nd = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "节点越权测试",
                        "voice_node": deps.aliases.alias_of(tampered_aud_nd.id),
                    }
                ],
            )
            assert res_tampered_nd["ok"] is True
            await db.refresh(cvs_owner)
            nd_card = next(
                c
                for c in cvs_owner.settings["character_cards"]
                if c["name"] == "节点越权测试"
            )
            assert nd_card.get("voice_reference_audio_url") is None

            # 5) Allow valid owned `voice_clone_id` + same-canvas audio URL
            res_valid = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "合法主角",
                        "voice_clone_id": "vcl_owner_ok",
                        "voice_reference_audio_url": stored_same_canvas.public_url,
                    }
                ],
            )
            assert res_valid["ok"] is True
            assert "拒绝" not in res_valid["results_text"]
            await db.refresh(cvs_owner)
            valid_card = next(
                c for c in cvs_owner.settings["character_cards"] if c["name"] == "合法主角"
            )
            assert valid_card["voice_clone_id"] == "vcl_owner_ok"
            assert valid_card["voice_model_spec"] == f"dashscope:{COSYVOICE_V3_FLASH_MODEL_ID}"
            assert valid_card["voice_reference_audio_url"] == stored_same_canvas.public_url

            # 6) `copy_from_card_id` strips unauthorized `voice_reference_audio_url` and unowned `voice_clone_id`
            res_copy = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "copy_from_card_id": "chr_src_leak",
                        "from_canvas_id": cvs_team.id,
                        "name": "复制净化角色",
                    }
                ],
            )
            assert res_copy["ok"] is True
            await db.refresh(cvs_owner)
            copied_card = next(
                c
                for c in cvs_owner.settings["character_cards"]
                if c["name"] == "复制净化角色"
            )
            assert copied_card.get("voice_reference_audio_url") is None
            assert copied_card.get("voice_clone_id") is None

            # 7) Shared `team` canvas rejects binding user-private `users/<uid>/voice_clones/...`
            deps_team = AgentDeps(
                canvas_id=cvs_team.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                requester_user_id=owner.id,
            )
            res_team_priv = await execute_canvas_ops_batch(
                deps=deps_team,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "团队共享禁绑私有音频",
                        "voice_reference_audio_url": stored_user_private.public_url,
                    }
                ],
            )
            assert "拒绝" in res_team_priv["results_text"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_direct_runner_vc_backfill_team_isolation_and_priority_c_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-2 & P1-4:
    - Team canvas backfill skips writing `users/<collaborator>/voice_clones/...` onto shared team cards;
    - Priority (c) does not overwrite a sole character card that already has preset `voice_id`,
      a different `voice_reference_audio_url`, or when node title is `"旁白配音"`;
    - Priority (a) keeps `voice_clone_id` and `voice_reference_audio_url` in sync on explicit `@角色`.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(maker)

    storage = LocalStorageProvider(
        Settings(
            local_storage_dir=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    wav_bytes = _make_sine_wav_bytes(3.6)
    stored_collab_priv = await storage.put_bytes(
        wav_bytes,
        object_key="users/u_collab/voice_clones/collab_secret.wav",
        content_type="audio/wav",
    )
    stored_personal_new = await storage.put_bytes(
        wav_bytes,
        object_key="canvas/cvs_p14/audio/new_hero_voice.wav",
        content_type="audio/wav",
    )
    stored_personal_old = await storage.put_bytes(
        wav_bytes,
        object_key="canvas/cvs_p14/audio/old_hero_voice.wav",
        content_type="audio/wav",
    )

    from app.providers.dashscope.audio import DashScopeAudioProvider

    async def _fake_generate(
        self: DashScopeAudioProvider,
        request: AudioGenerationRequest,
        *,
        on_progress: Any = None,
    ) -> MediaGenerationResult:
        return MediaGenerationResult(
            provider="dashscope",
            media_bytes=wav_bytes,
            mime_type="audio/wav",
            model_id=request.model_id,
            metadata={"duration": 1.2, "usage": {"characters": len(request.text)}},
        )

    enroll_seq = 0

    async def _fake_enroll(
        self: DashScopeAudioProvider,
        raw_wav: bytes,
        preferred_name: str,
        *,
        target_model: str = QWEN_TTS_VC_MODEL_ID,
    ) -> dict[str, Any]:
        nonlocal enroll_seq
        enroll_seq += 1
        return {
            "voice_id": f"qwen_vc_enrolled_{enroll_seq}",
            "request_id": f"req_vc_{enroll_seq}",
            "target_model": target_model,
        }

    monkeypatch.setattr(DashScopeAudioProvider, "generate_audio", _fake_generate)
    monkeypatch.setattr(DashScopeAudioProvider, "enroll_qwen_voice", _fake_enroll)

    # Pure unit assertions on `_select_unambiguous_card_for_vc_backfill_with_reason` Priority (c) guards
    assert (
        _select_unambiguous_card_for_vc_backfill_with_reason(
            [{"id": "c1", "name": "林晚", "voice_id": "zh_female_warm", "voice_clone_id": None}],
            resolved_voice_clone_id="vcl_new",
            matched_cards=None,
            vc_source_url=stored_personal_new.public_url,
            upstream_raw_audio_url=stored_personal_new.public_url,
            storage=storage,
            node_title="主角台词",
        )
        is None
    )
    assert (
        _select_unambiguous_card_for_vc_backfill_with_reason(
            [
                {
                    "id": "c1",
                    "name": "林晚",
                    "voice_clone_id": None,
                    "voice_reference_audio_url": stored_personal_old.public_url,
                }
            ],
            resolved_voice_clone_id="vcl_new",
            matched_cards=None,
            vc_source_url=stored_personal_new.public_url,
            upstream_raw_audio_url=stored_personal_new.public_url,
            storage=storage,
            node_title="林晚台词",
        )
        is None
    )
    assert (
        _select_unambiguous_card_for_vc_backfill_with_reason(
            [{"id": "c1", "name": "林晚", "voice_clone_id": None}],
            resolved_voice_clone_id="vcl_new",
            matched_cards=None,
            vc_source_url=stored_personal_new.public_url,
            upstream_raw_audio_url=stored_personal_new.public_url,
            storage=storage,
            node_title="旁白配音",
            upstream_title="干声采样",
        )
        is None
    )

    try:
        async with maker() as db:
            owner_a = User(
                id="u_lead",
                username="lead_a",
                nickname="LeadA",
                email="lead@test.com",
                password_hash="x",
            )
            collab_b = User(
                id="u_collab",
                username="collab_b",
                nickname="CollabB",
                email="collab@test.com",
                password_hash="x",
            )
            team = Team(id="tm_vc", name="VCTeam", owner_id=owner_a.id)
            db.add_all(
                [
                    owner_a,
                    collab_b,
                    team,
                    TeamMember(id="tm_m1", team_id=team.id, user_id=owner_a.id, role="owner"),
                    TeamMember(id="tm_m2", team_id=team.id, user_id=collab_b.id, role="editor"),
                ]
            )
            team_cvs = Canvas(
                id="cvs_team_vc",
                user_id=owner_a.id,
                team_id=team.id,
                space_type="team",
                title="Team Story Canvas",
                settings={
                    "character_cards": sanitize_character_cards(
                        [{"id": "chr_team_hero", "name": "苏晴", "voice_clone_id": None}]
                    )
                },
            )
            vcl_collab = UserVoiceClone(
                id="vcl_collab_priv",
                user_id=collab_b.id,
                provider="dashscope",
                target_model=QWEN_TTS_VC_MODEL_ID,
                vendor_voice_id="qwen_collab_secret_v1",
                name="CollabPrivateVoice",
                source_audio_sha256="d" * 64,
                source_audio_url=stored_collab_priv.public_url,
                status="ready",
            )
            team_aud_nd = CanvasNode(
                id="nod_team_tts",
                canvas_id=team_cvs.id,
                node_type="audio",
                title="苏晴独白",
                status="idle",
                config={"model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}", "params": {}},
                output={},
            )

            # Personal canvas testing Priority (c) `"旁白配音"` skip + Priority (a) URL sync
            personal_cvs = Canvas(
                id="cvs_p14",
                user_id=owner_a.id,
                space_type="personal",
                title="Personal Story Canvas",
                settings={
                    "character_cards": sanitize_character_cards(
                        [
                            {
                                "id": "chr_linwan",
                                "name": "林晚",
                                "voice_clone_id": None,
                                "voice_reference_audio_url": stored_personal_old.public_url,
                            }
                        ]
                    )
                },
            )
            ref_aud_nd = CanvasNode(
                id="nod_p14_ref",
                canvas_id=personal_cvs.id,
                node_type="audio",
                title="新录音采样",
                status="done",
                config={},
                output={
                    "url": stored_personal_new.public_url,
                    "object_key": stored_personal_new.object_key,
                },
            )
            narrator_tts_nd = CanvasNode(
                id="nod_p14_narrator",
                canvas_id=personal_cvs.id,
                node_type="audio",
                title="旁白配音",
                status="idle",
                config={"model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}", "params": {}},
                output={},
            )
            hero_tts_nd = CanvasNode(
                id="nod_p14_hero",
                canvas_id=personal_cvs.id,
                node_type="audio",
                title="林晚新台词",
                status="idle",
                config={"model": f"dashscope:{QWEN_TTS_VC_MODEL_ID}", "params": {}},
                output={},
            )
            db.add_all(
                [
                    team_cvs,
                    vcl_collab,
                    team_aud_nd,
                    personal_cvs,
                    ref_aud_nd,
                    narrator_tts_nd,
                    hero_tts_nd,
                    CanvasEdge(
                        id="edg_p14_nar",
                        canvas_id=personal_cvs.id,
                        source_node_id=ref_aud_nd.id,
                        target_node_id=narrator_tts_nd.id,
                    ),
                    CanvasEdge(
                        id="edg_p14_hero",
                        canvas_id=personal_cvs.id,
                        source_node_id=ref_aud_nd.id,
                        target_node_id=hero_tts_nd.id,
                    ),
                ]
            )
            await db.commit()

            reg = ModelRegistry(Settings(dashscope_api_key="sk-ds-test"))

            # 1) Collaborator B runs `@苏晴` with their personal `vcl_collab_priv` on Team Canvas ->
            #    MUST NOT backfill `vcl_collab_priv` or `users/u_collab/...` onto shared team card!
            await execute_node_directly(
                db=db,
                node=team_aud_nd,
                prompt="@苏晴 大家早上好！",
                models=reg,
                storage=storage,
                model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                params={"voice_clone_id": "vcl_collab_priv"},
                requester_user_id=collab_b.id,
            )
            await db.refresh(team_cvs)
            team_card_after = team_cvs.settings["character_cards"][0]
            assert team_card_after.get("voice_clone_id") is None
            assert team_card_after.get("voice_reference_audio_url") is None

            # 2) Unmentioned `"旁白配音"` run on personal canvas MUST NOT clobber sole card `@林晚`
            await execute_node_directly(
                db=db,
                node=narrator_tts_nd,
                prompt="夜幕降临，城市灯火渐次亮起。",
                models=reg,
                storage=storage,
                model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                params={},
                requester_user_id=owner_a.id,
            )
            await db.refresh(personal_cvs)
            linwan_after_nar = personal_cvs.settings["character_cards"][0]
            assert linwan_after_nar.get("voice_clone_id") is None
            assert (
                linwan_after_nar.get("voice_reference_audio_url")
                == stored_personal_old.public_url
            )

            # 3) Explicit `@林晚` run (Priority a) backfills `voice_clone_id` AND syncs `voice_reference_audio_url`!
            out_hero = await execute_node_directly(
                db=db,
                node=hero_tts_nd,
                prompt="@林晚 这次换用我的新声线！",
                models=reg,
                storage=storage,
                model_spec=f"dashscope:{QWEN_TTS_VC_MODEL_ID}",
                params={},
                requester_user_id=owner_a.id,
            )
            await db.refresh(personal_cvs)
            linwan_after_hero = personal_cvs.settings["character_cards"][0]
            assert linwan_after_hero["voice_clone_id"] == out_hero["voice_clone_id"]
            assert (
                linwan_after_hero["voice_reference_audio_url"]
                == stored_personal_new.public_url
            )
    finally:
        await drain_pending_audit_tasks()
        set_audit_session_factory(None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_spatial_auto_layout_immune_to_expired_orm_missing_greenlet() -> None:
    """P1-6: `spatial.py` layout helpers succeed without `MissingGreenlet`
    after `db.expire_all()` + `release_readonly_tx`.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with maker() as db:
            user = User(
                id="u_sp",
                username="usp",
                nickname="USP",
                email="usp@test.com",
                password_hash="x",
            )
            cvs = Canvas(id="cvs_sp", user_id=user.id, title="Spatial Canvas", settings={})
            n1 = CanvasNode(
                id="nod_sp_1",
                canvas_id=cvs.id,
                node_type="text",
                title="分镜 1 脚本",
                position_x=100.0,
                position_y=100.0,
                config={},
                output={"text": "Shot 1"},
            )
            n2 = CanvasNode(
                id="nod_sp_2",
                canvas_id=cvs.id,
                node_type="image",
                title="分镜 1 画面",
                position_x=120.0,
                position_y=120.0,
                config={},
                output={},
            )
            n3 = CanvasNode(
                id="nod_sp_3",
                canvas_id=cvs.id,
                node_type="video",
                title="分镜 1 视频",
                position_x=140.0,
                position_y=140.0,
                config={},
                output={},
            )
            grp = CanvasNode(
                id="nod_sp_grp",
                canvas_id=cvs.id,
                node_type="group",
                title="第一场",
                position_x=80.0,
                position_y=80.0,
                width=600.0,
                height=400.0,
                config={"is_group": True, "member_node_ids": [n1.id, n2.id]},
                output={},
            )
            e1 = CanvasEdge(
                id="edg_sp_1",
                canvas_id=cvs.id,
                source_node_id=n1.id,
                target_node_id=n2.id,
            )
            e2 = CanvasEdge(
                id="edg_sp_2",
                canvas_id=cvs.id,
                source_node_id=n2.id,
                target_node_id=n3.id,
            )
            db.add_all([user, cvs, n1, n2, n3, grp, e1, e2])
            await db.commit()

            # Expire all ORM instances AND release transaction so any lazy attribute load raises MissingGreenlet!
            db.expire_all()
            await release_readonly_tx(db)

            movable = [n1, n2, n3]
            by_id = {"nod_sp_1": n1, "nod_sp_2": n2, "nod_sp_3": n3, "nod_sp_grp": grp}

            _layout_flow_dag(
                movable=movable,
                all_edges=[e1, e2],
                removed_edge_ids=set(),
                by_id=by_id,
                origin_x=180.0,
                origin_y=180.0,
                layout_obstacles=[],
                layout_grp_id=None,
            )

            for style in ("flow", "storyboard", "ab_compare", "scenes"):
                db.expire_all()
                await release_readonly_tx(db)
                snap = apply_auto_layout(
                    mode=style,
                    style=style,
                    movable=movable,
                    all_edges=[e1, e2],
                    removed_edge_ids=set(),
                    by_id=by_id,
                    origin_x=180.0,
                    origin_y=180.0,
                    layout_obstacles=[],
                    layout_grp_id=None,
                    groups_in_scope=[grp] if style == "scenes" else None,
                )
                assert len(snap) == 3
                assert {item["node_id"] for item in snap} == {
                    "nod_sp_1",
                    "nod_sp_2",
                    "nod_sp_3",
                }
                for nd in movable:
                    assert isinstance(nd.position_x, float)
                    assert isinstance(nd.position_y, float)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_drain_steers_suffix_whitelists_focused_node_ids(tmp_path: Path) -> None:
    """P2-1: `_drain_steers_suffix` drops foreign/unknown `focused_node_ids` not in `deps.aliases.id_to_alias`."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    storage = LocalStorageProvider(
        Settings(
            local_storage_dir=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    try:
        async with maker() as db:
            u1 = User(
                id="u_st1",
                username="ust1",
                nickname="UST1",
                email="ust1@test.com",
                password_hash="x",
            )
            u2 = User(
                id="u_st2",
                username="ust2",
                nickname="UST2",
                email="ust2@test.com",
                password_hash="x",
            )
            cvs_active = Canvas(id="cvs_active", user_id=u1.id, title="Active", settings={})
            cvs_foreign = Canvas(id="cvs_foreign", user_id=u2.id, title="Foreign", settings={})
            nd_local = CanvasNode(
                id="nod_local_ok",
                canvas_id=cvs_active.id,
                node_type="image",
                title="本地分镜图",
                status="done",
                config={},
                output={},
            )
            nd_foreign = CanvasNode(
                id="nod_foreign_secret",
                canvas_id=cvs_foreign.id,
                node_type="image",
                title="他人机密图",
                status="done",
                config={},
                output={},
            )
            run = AgentRun(
                id="run_steer_test",
                canvas_id=cvs_active.id,
                status="running",
                goal="测试追问",
                state={
                    "lease_epoch": 1,
                    "queued_steers": [
                        {
                            "content": "继续优化",
                            "focused_node_ids": [
                                "nod_foreign_secret",
                                "injected_fake_node_id",
                            ],
                        }
                    ],
                },
            )
            db.add_all([u1, u2, cvs_active, cvs_foreign, nd_local, nd_foreign, run])
            await db.commit()

            deps = AgentDeps(
                canvas_id=cvs_active.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                run_id=run.id,
                lease_epoch=1,
                requester_user_id=u1.id,
            )

            # 1) All `focused_node_ids` are foreign/unknown -> omitted completely
            sfx_1 = await _drain_steers_suffix(deps)
            assert "nod_foreign_secret" not in sfx_1
            assert "injected_fake_node_id" not in sfx_1
            assert "当前画布检视焦点" not in sfx_1
            assert deps.focused_node_ids == []

            # 2) Mixed local + foreign `focused_node_ids` -> only local registered alias `#1` is kept
            run_reloaded = await db.get(AgentRun, run.id)
            assert run_reloaded is not None
            run_reloaded.state = {
                "lease_epoch": 1,
                "queued_steers": [
                    {
                        "content": "看下焦点这张",
                        "focused_node_ids": ["nod_foreign_secret", "nod_local_ok"],
                    }
                ],
            }
            await db.commit()

            sfx_2 = await _drain_steers_suffix(deps)
            assert "nod_foreign_secret" not in sfx_2
            assert "当前画布检视焦点" in sfx_2
            local_alias = deps.aliases.id_to_alias["nod_local_ok"]
            assert f"{local_alias}「本地分镜图」" in sfx_2
            assert deps.focused_node_ids == ["nod_local_ok"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_sauc_asr_audit_logging_and_clean_audio_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-5 & P2-2: SAUC 2.0 records `category='asr'` audit row with exact PCM duration,
    and `inspect(detail='video_audio')` on an audio node omits `"未配置火山方舟"` when SAUC 2.0 succeeds.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    set_audit_session_factory(maker)

    storage = LocalStorageProvider(
        Settings(
            local_storage_dir=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    wav_bytes = _make_sine_wav_bytes(1.5)
    stored_aud = await storage.put_bytes(
        wav_bytes,
        object_key="canvas/cvs_asr/audio/line1.wav",
        content_type="audio/wav",
    )

    from app.providers.volcengine.audio import VolcengineAudioProvider

    async def _fake_stream_transcribe(
        self: VolcengineAudioProvider,
        audio_chunks: AsyncIterator[bytes],
        *,
        audio_format: str = "pcm",
        sample_rate: int = 16000,
        hotwords: list[str] | None = None,
    ) -> AsyncIterator[Any]:
        total_b = 0
        async for chunk in audio_chunks:
            total_b += len(chunk)
        assert total_b > 0
        yield SimpleNamespace(
            text="明天准时出发",
            is_final=True,
            log_id="sauc_log_001",
            utterances=[{"text": "明天准时出发", "start_time": 100, "end_time": 1400}],
        )

    monkeypatch.setattr(VolcengineAudioProvider, "stream_transcribe", _fake_stream_transcribe)

    try:
        async with maker() as db:
            user = User(
                id="u_asr",
                username="uasr",
                nickname="UASR",
                email="uasr@test.com",
                password_hash="x",
            )
            cvs = Canvas(id="cvs_asr", user_id=user.id, title="ASR Canvas", settings={})
            aud_nd = CanvasNode(
                id="nod_asr_1",
                canvas_id=cvs.id,
                node_type="audio",
                title="角色原声",
                status="done",
                config={},
                output={"url": stored_aud.public_url, "object_key": stored_aud.object_key},
            )
            db.add_all([user, cvs, aud_nd])
            await db.commit()

            # Notice: `volcengine_ark_api_key` is intentionally empty while `volcengine_speech_api_key` is set!
            models = ModelRegistry(
                Settings(
                    deepseek_api_key="sk-ds",
                    volcengine_ark_api_key="",
                    volcengine_speech_api_key="speech-key-test",
                )
            )

            # 1) Direct `run_sauc_timestamped_asr_for_media` logs 1 `category="asr"` UsageAuditLog row
            asr_txt = await run_sauc_timestamped_asr_for_media(
                models,
                LoadedMedia(mime_type="audio/wav", url=stored_aud.public_url, size=len(wav_bytes), data=wav_bytes),
                node=aud_nd,
                user_id=user.id,
            )
            await drain_pending_audit_tasks()
            assert "明天准时出发" in asr_txt

            rows_1 = list(
                (
                    await db.scalars(
                        select(UsageAuditLog).where(UsageAuditLog.category == "asr")
                    )
                ).all()
            )
            assert len(rows_1) == 1
            assert rows_1[0].status == "success"
            assert rows_1[0].vendor_request_id == "sauc_log_001"
            assert rows_1[0].duration_sec is not None and rows_1[0].duration_sec > 1.0

            # 2) `inspect(detail="video_audio")` on audio node outputs clean ASR without `"未配置火山方舟"`
            #    and adds exactly 1 more `category="asr"` audit row (no double-counting!)
            deps = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=models,
                storage=storage,
                requester_user_id=user.id,
            )
            al = deps.aliases.register_node(aud_nd)
            ctx = RunContext(deps=deps, model=None, usage=RunUsage())  # type: ignore[arg-type]
            inspect_res = await inspect_tool(ctx, targets=[al], detail="video_audio")
            await drain_pending_audit_tasks()

            out_text = str(
                getattr(inspect_res, "return_value", inspect_res)
            )
            assert "明天准时出发" in out_text
            assert "未配置火山方舟" not in out_text

            rows_2 = list(
                (
                    await db.scalars(
                        select(UsageAuditLog).where(UsageAuditLog.category == "asr")
                    )
                ).all()
            )
            assert len(rows_2) == 2
    finally:
        await drain_pending_audit_tasks()
        set_audit_session_factory(None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_batch_executor_extract_video_frame_smart_sharp_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-3: `batch_executor` uses `video_clip.extract_video_frame_sync` with `smart_sharp=True, exact=False`
    by default (bypassing cached `last_frame_url`), and honors `exact=True` when explicitly set.
    """
    from PIL import Image

    import app.services.video_clip as video_clip_mod

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    storage = LocalStorageProvider(
        Settings(
            local_storage_dir=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    png_buf = io.BytesIO()
    Image.new("RGB", (64, 36), (40, 120, 200)).save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    stored_vid = await storage.put_bytes(
        b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
        object_key="canvas/cvs_frm/videos/shot1.mp4",
        content_type="video/mp4",
    )
    stored_cached_last = await storage.put_bytes(
        png_bytes,
        object_key="canvas/cvs_frm/frames/cached_last.png",
        content_type="image/png",
    )

    recorded_calls: list[dict[str, Any]] = []

    def _fake_extract_video_frame_sync(
        video_path: str | Path,
        *,
        which: str = "last",
        timestamp_sec: float | None = None,
        smart_sharp: bool = True,
        exact: bool = False,
        window_sec: float = 0.8,
        samples: int = 5,
    ) -> tuple[bytes, int, int]:
        recorded_calls.append(
            {
                "which": which,
                "timestamp_sec": timestamp_sec,
                "smart_sharp": smart_sharp,
                "exact": exact,
            }
        )
        return png_bytes, 64, 36

    monkeypatch.setattr(
        video_clip_mod, "extract_video_frame_sync", _fake_extract_video_frame_sync
    )

    try:
        async with maker() as db:
            user = User(
                id="u_frm",
                username="ufrm",
                nickname="UFRM",
                email="ufrm@test.com",
                password_hash="x",
            )
            cvs = Canvas(id="cvs_frm", user_id=user.id, title="Frame Canvas", settings={})
            vid_nd = CanvasNode(
                id="nod_vid_1",
                canvas_id=cvs.id,
                node_type="video",
                title="镜头1",
                status="done",
                config={},
                output={
                    "url": stored_vid.public_url,
                    "object_key": stored_vid.object_key,
                    "last_frame_url": stored_cached_last.public_url,
                    "mime_type": "video/mp4",
                },
            )
            db.add_all([user, cvs, vid_nd])
            await db.commit()

            deps = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                requester_user_id=user.id,
            )
            vid_al = deps.aliases.register_node(vid_nd)

            # Default `extract_video_frame(which="last")` uses `smart_sharp=True, exact=False`
            # and bypasses `last_frame_url` to invoke `video_clip.extract_video_frame_sync`!
            r_smart = await execute_canvas_ops_batch(
                deps=deps,
                ops=[{"op": "extract_video_frame", "target": vid_al, "which": "last"}],
            )
            assert r_smart["ok"] is True
            assert len(recorded_calls) == 1
            assert recorded_calls[0]["exact"] is False
            assert recorded_calls[0]["smart_sharp"] is True

            # Explicit `exact=True` on `"first"` passes `exact=True, smart_sharp=False`
            r_exact = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "extract_video_frame",
                        "target": vid_al,
                        "which": "first",
                        "exact": True,
                    }
                ],
            )
            assert r_exact["ok"] is True
            assert len(recorded_calls) == 2
            assert recorded_calls[1]["exact"] is True
            assert recorded_calls[1]["smart_sharp"] is False
    finally:
        await engine.dispose()
