"""Comprehensive tests for the 6 Studio, Character Asset Cards & Collaboration Backend Upgrades:
1. Volcengine zero-cost 8-model activation check (`POST /api/v1/settings/providers/volcengine/check-models`)
2. Folder & Canvas Character Asset Cards CRUD, RBAC, `@角色名` auto-injection (image/video/audio) & blackboard
3. Image Inpainting Mask (`mask_url` + `mask_bbox_pct`) in `direct_runner` & `VolcengineImageProvider`
4. Node One-Click Prompt Polish (`POST /api/v1/nodes/{id}/polish-prompt`)
5. Storyboard Rough-Cut MP4 FFmpeg Stitching (`POST /api/v1/canvases/{id}/rough-cut`)
6. Real-Time User Notification SSE (`GET /api/v1/notifications/stream`) & Node Editing Occupancy (`editing_node_id`)
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import imageio_ffmpeg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.context import build_canvas_blackboard_and_diff
from app.core.config import Settings
from app.core.database import get_db
from app.core.redis import (
    _LOCAL_USER_NOTIFICATION_FALLBACK,
    publish_user_notification_event,
    read_local_user_notifications_after,
    stream_user_notifications,
)
from app.main import app
from app.models import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.orchestration.direct_runner import execute_node_directly
from app.orchestration.sandbox import synthesize_sandbox_wav
from app.providers.base import (
    AudioGenerationRequest,
    AudioProvider,
    ImageGenerationRequest,
    ImageGenProvider,
    LLMProvider,
    MediaGenerationResult,
    ProgressCallback,
    TextGenerationRequest,
    TextGenerationResult,
    VideoGenerationRequest,
    VideoGenProvider,
)
from app.providers.registry import ModelRegistry
from app.providers.volcengine.image import VolcengineImageProvider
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


async def _register_user(
    client: AsyncClient,
    username: str,
    nickname: str,
    email: str | None = None,
) -> tuple[str, str, dict[str, str]]:
    res = await client.post(
        "/api/v1/auth/register",
        json={"username": username, "nickname": nickname, "password": "password123"},
    )
    assert res.status_code == 201
    data = res.json()
    uid = data["user"]["id"]
    tok = data["access_token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    if email:
        prof = await client.patch("/api/v1/auth/profile", headers=hdr, json={"email": email})
        assert prof.status_code == 200
    return uid, tok, hdr


@pytest.mark.asyncio
async def test_volcengine_check_models_classification_and_masked_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'volc_check.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    seen_auth_headers: list[str] = []

    class _MockProbeAsyncClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _MockProbeAsyncClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(
            self,
            url: str,
            *,
            headers: dict[str, str] | None = None,
            json: dict[str, Any] | None = None,
        ) -> httpx.Response:
            auth = (headers or {}).get("Authorization", "")
            seen_auth_headers.append(auth)
            if auth == "Bearer bad-key":
                return httpx.Response(
                    401,
                    json={
                        "error": {
                            "code": "AuthenticationError",
                            "message": "Invalid API key provided",
                        }
                    },
                )
            mid = (json or {}).get("model", "")
            if mid in ("doubao-seed-2-1-pro-260915", "doubao-seed-evolving"):
                assert url.endswith("/chat/completions")
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": "InvalidParameter",
                            "message": "messages cannot be empty",
                        }
                    },
                )
            if mid == "doubao-seed-2-1-lite-260915":
                return httpx.Response(
                    404,
                    json={
                        "error": {
                            "code": "ModelNotOpen",
                            "message": "Your account has not activated the model doubao-seed-2-1-lite-260915",
                        }
                    },
                )
            if mid == "doubao-seedream-5-5-261028":
                assert url.endswith("/images/generations")
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": "InvalidParameter",
                            "message": "The parameter size 0x0 is invalid.",
                        }
                    },
                )
            if mid == "doubao-seedream-5-0-pro-260628":
                return httpx.Response(
                    404,
                    json={
                        "error": {
                            "code": "InvalidEndpointOrModel.NotFound",
                            "message": "The model or endpoint does not exist.",
                        }
                    },
                )
            if mid == "doubao-seedream-5-0-flash-260915":
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": "AccountOverdueError",
                            "message": "Account balance is overdue",
                        }
                    },
                )
            if mid == "doubao-seed-audio-1-5-261128":
                assert url.endswith("/contents/generations")
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": "MissingParameter",
                            "message": "content cannot be empty",
                        }
                    },
                )
            assert url.endswith("/contents/generations/tasks")
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "MissingParameter",
                        "message": "content cannot be empty",
                    }
                },
            )

    monkeypatch.setattr("app.providers.volcengine.client.httpx.AsyncClient", _MockProbeAsyncClient)
    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            _, _, h_user = await _register_user(client, "volcuser01", "方舟用户")

            # Empty / unconfigured key -> 400
            r_empty = await client.post(
                "/api/v1/settings/providers/volcengine/check-models",
                json={},
                headers=h_user,
            )
            assert r_empty.status_code == 400
            assert "火山方舟 API Key" in r_empty.json()["detail"]

            # Direct draft invalid key -> all 11 models report auth_error
            r_bad = await client.post(
                "/api/v1/settings/providers/volcengine/check-models",
                json={"api_key": "bad-key"},
                headers=h_user,
            )
            assert r_bad.status_code == 200
            bad_models = r_bad.json()["models"]
            assert len(bad_models) == 11
            assert all(m["status"] == "auth_error" for m in bad_models)

            # Save real key, then send masked placeholder -> falls back to stored encrypted key
            upd = await client.put(
                "/api/v1/settings/providers",
                json={"volcengine_ark_api_key": "ark-real-saved-secret-key"},
                headers=h_user,
            )
            assert upd.status_code == 200
            masked_val = upd.json()["fields"]["volcengine_ark_api_key"]["value"]
            assert "••••" in masked_val

            seen_auth_headers.clear()
            r_ok = await client.post(
                "/api/v1/settings/providers/volcengine/check-models",
                json={"api_key": masked_val},
                headers=h_user,
            )
            assert r_ok.status_code == 200
            payload = r_ok.json()
            assert "openManagement" in payload["open_management_url"]
            assert seen_auth_headers and all(
                h == "Bearer ark-real-saved-secret-key" for h in seen_auth_headers
            )

            by_mid = {m["model_id"]: m for m in payload["models"]}
            assert len(by_mid) == 11
            assert by_mid["doubao-seed-2-1-pro-260915"]["status"] == "available"
            assert by_mid["doubao-seed-evolving"]["status"] == "available"
            assert by_mid["doubao-seed-2-1-lite-260915"]["status"] == "not_activated"
            assert by_mid["doubao-seedream-5-5-261028"]["status"] == "available"
            assert by_mid["doubao-seedream-5-0-pro-260628"]["status"] == "not_found"
            assert by_mid["doubao-seedream-5-0-flash-260915"]["status"] == "quota_error"
            assert by_mid["doubao-seedance-2-6-261215"]["status"] == "available"
            assert by_mid["doubao-seedance-2-5-260628"]["status"] == "available"
            assert by_mid["doubao-seedance-2-5-flash-261115"]["status"] == "available"
            assert by_mid["doubao-seedance-2-0-260128"]["status"] == "available"
            assert by_mid["doubao-seed-audio-1-5-261128"]["status"] == "available"
            assert by_mid["doubao-seed-audio-1-5-261128"]["category"] == "audio"
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_character_cards_crud_rbac_inpaint_direct_runner_and_blackboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'char_cards.db'}")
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

    async def _fake_stream_id(_cid: str) -> str:
        return "0-0"

    async def _fake_lock(*_args: Any, **_kwargs: Any) -> str:
        return "lock_tok"

    async def _fake_unlock(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr("app.api.v1.canvases.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", _fake_stream_id)
    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", _fake_pub)

    captured_img_reqs: list[ImageGenerationRequest] = []
    captured_vid_reqs: list[VideoGenerationRequest] = []
    captured_aud_reqs: list[AudioGenerationRequest] = []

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
                media_bytes=TINY_PNG,
                mime_type="image/png",
            )

    class _CapVideoProvider(VideoGenProvider):
        provider_name = "volcengine"

        async def generate_video(
            self,
            req: VideoGenerationRequest,
            *,
            on_progress: ProgressCallback | None = None,
        ) -> MediaGenerationResult:
            _ = on_progress
            captured_vid_reqs.append(req)
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=b"\x00\x00\x00\x18ftypmp42",
                mime_type="video/mp4",
            )

    class _CapAudioProvider(AudioProvider):
        provider_name = "volcengine"

        async def generate_audio(
            self,
            req: AudioGenerationRequest,
            *,
            on_progress: ProgressCallback | None = None,
        ) -> MediaGenerationResult:
            _ = on_progress
            captured_aud_reqs.append(req)
            return MediaGenerationResult(
                provider="volcengine",
                model_id=req.model_id,
                media_bytes=synthesize_sandbox_wav("ok"),
                mime_type="audio/wav",
            )

        async def stream_transcribe(self, audio_chunks: Any, **_kwargs: Any):  # type: ignore[override]
            _ = audio_chunks
            if False:
                yield  # pragma: no cover

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            owner_id, _, h_owner = await _register_user(
                client, "charowner01", "总导演", "dir@example.com"
            )
            viewer_id, _, h_viewer = await _register_user(
                client, "charviewer01", "实习生", "intern@example.com"
            )

            teams = (await client.get("/api/v1/teams", headers=h_owner)).json()
            team_id = teams[0]["id"]
            inv = await client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=h_owner,
                json={"identifier": "charviewer01"},
            )
            assert inv.status_code == 200

            fld = (
                await client.post(
                    "/api/v1/folders",
                    headers=h_owner,
                    json={"name": "古风短剧S1", "space_type": "team", "team_id": team_id},
                )
            ).json()
            folder_id = fld["id"]

            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "第一集分镜", "folder_id": folder_id, "space_type": "team"},
                )
            ).json()
            canvas_id = cvs["id"]

            # Store a local reference image for character cards & mask
            ref_stored = await local_storage.put_bytes(
                TINY_PNG,
                object_key=f"canvas/{canvas_id}/char_linwan.png",
                content_type="image/png",
            )
            mask_stored = await local_storage.put_bytes(
                TINY_PNG,
                object_key=f"canvas/{canvas_id}/inpaint_mask.png",
                content_type="image/png",
            )

            # Owner saves folder-level character cards (with case-insensitive dedup check)
            r_fput = await client.put(
                f"/api/v1/folders/{folder_id}/character-cards",
                headers=h_owner,
                json={
                    "items": [
                        {
                            "name": "LinWan",
                            "role_tag": "旧版",
                            "description": "旧外貌",
                        },
                        {
                            "name": "linwan",
                            "role_tag": "女主",
                            "description": "青衣执伞少女，乌发玉簪，冷调水墨电影感",
                            "reference_image_urls": [ref_stored.public_url],
                            "voice_id": "zh_female_warm",
                            "negative_prompt": "现代眼镜、霓虹灯",
                        },
                        {
                            "name": "沈墨",
                            "role_tag": "男主",
                            "description": "玄铁铠甲少年将军，眉目冷峻",
                            "reference_image_urls": [ref_stored.public_url],
                            "voice_id": "zh_male_narration",
                        },
                    ]
                },
            )
            assert r_fput.status_code == 200
            f_items = r_fput.json()["items"]
            assert len(f_items) == 2
            assert f_items[0]["name"] == "linwan"
            assert f_items[0]["id"].startswith("chr_")
            assert f_items[0]["avatar_url"] == ref_stored.public_url

            # Read-only viewer can GET (can_edit=False), but PUT gets 403 on both folder and canvas!
            v_fget = await client.get(
                f"/api/v1/folders/{folder_id}/character-cards", headers=h_viewer
            )
            assert v_fget.status_code == 200
            assert v_fget.json()["can_edit"] is False
            assert len(v_fget.json()["items"]) == 2

            v_fput = await client.put(
                f"/api/v1/folders/{folder_id}/character-cards",
                headers=h_viewer,
                json={"items": []},
            )
            assert v_fput.status_code == 403

            v_cput = await client.put(
                f"/api/v1/canvases/{canvas_id}/character-cards",
                headers=h_viewer,
                json={"items": []},
            )
            assert v_cput.status_code == 403
            assert viewer_id

            # Owner overrides `linwan` on canvas scope -> emits `canvas.character_cards.updated`
            published_events.clear()
            r_cput = await client.put(
                f"/api/v1/canvases/{canvas_id}/character-cards",
                headers=h_owner,
                json={
                    "items": [
                        {
                            "name": "LinWan",
                            "role_tag": "女主·夜行装",
                            "description": "夜行披风配银色暗纹护腕，手提竹灯笼",
                            "reference_image_urls": [ref_stored.public_url],
                            "voice_id": "zh_female_warm",
                            "negative_prompt": "现代服饰",
                        }
                    ]
                },
            )
            assert r_cput.status_code == 200
            assert any(
                ev["type"] == "canvas.character_cards.updated" for _, ev in published_events
            )

            # Runtime snapshot includes both folder & canvas character cards
            snap = (
                await client.get(
                    f"/api/v1/canvases/{canvas_id}/runtime-snapshot", headers=h_owner
                )
            ).json()
            assert len(snap["folder_character_cards"]) == 2
            assert len(snap["canvas_character_cards"]) == 1

            # Verify Agent Zone 4 blackboard renders merged character cards (canvas overrides folder)
            async with session_factory() as s:
                cvs_obj = await s.get(Canvas, canvas_id)
                from app.agents.character_cards import merge_character_cards

                merged = merge_character_cards(
                    snap["folder_character_cards"], snap["canvas_character_cards"]
                )
                assert len(merged) == 2
                bb_str, _, _ = await build_canvas_blackboard_and_diff(
                    db=s,
                    canvas=cvs_obj,
                    canvas_id=canvas_id,
                    thread_id=None,
                    selected_node_ids=[],
                    focus_text="",
                    character_cards=merged,
                )
                assert "【项目/画布角色资产卡" in bb_str
                assert "@LinWan（" in bb_str
                assert "定位:女主·夜行装 · 参考图:1张 · 音色:zh_female_warm）" in bb_str
                assert "夜行披风配银色暗纹护腕" in bb_str
                assert "@沈墨" in bb_str

                # Create image, video, and audio nodes to test `execute_node_directly`
                img_node = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="image",
                    title="海报",
                    status="idle",
                )
                vid_node = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="video",
                    title="镜头1",
                    status="idle",
                )
                aud_node = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="audio",
                    title="台词1",
                    status="idle",
                )
                s.add_all([img_node, vid_node, aud_node])
                await s.commit()
                await s.refresh(img_node)
                await s.refresh(vid_node)
                await s.refresh(aud_node)

                reg = ModelRegistry(
                    Settings(
                        volcengine_ark_api_key="ark-test",
                        volcengine_speech_api_key="speech-test",
                    )
                )
                reg.register_image("volcengine", _CapImageProvider())
                reg.register_video("volcengine", _CapVideoProvider())
                reg.register_audio("volcengine", _CapAudioProvider())

                # 1) Image node with `@LinWan` + Inpaint `mask_url` + `mask_bbox_pct`
                await execute_node_directly(
                    db=s,
                    node=img_node,
                    prompt="@LinWan 在竹林小径回眸，把竹灯笼改成红灯笼",
                    models=reg,
                    storage=local_storage,
                    params={
                        "ratio": "16:9",
                        "mask_url": mask_stored.public_url,
                        "mask_bbox_pct": {"x0": 25, "x1": 65, "y0": 30, "y1": 80},
                    },
                    requester_user_id=owner_id,
                )
                assert len(captured_img_reqs) == 1
                ireq = captured_img_reqs[0]
                assert "角色设定锚点 · LinWan：夜行披风配银色暗纹护腕" in ireq.prompt
                assert "禁止项：现代服饰" in ireq.prompt
                expected_inpaint = (
                    "[局部重绘选区约束：仅修改画面左起 25%~65%、上起 30%~80% 涂抹区域，"
                    "其余未涂抹背景与主体像素严格保持原图不变]"
                )
                assert expected_inpaint in ireq.prompt
                assert len(ireq.reference_image_urls) == 1
                assert ireq.reference_image_urls[0].startswith("data:image/png;base64,")
                assert ireq.mask_image_url is not None
                assert ireq.mask_image_url.startswith("data:image/png;base64,")

                # Check VolcengineImageProvider.build_request_kwargs forwards mask image safely
                v_img_prov = VolcengineImageProvider(Settings(volcengine_ark_api_key="ark-test"))
                v_kwargs = v_img_prov.build_request_kwargs(
                    ImageGenerationRequest(
                        model_id="doubao-seedream-5-5-261028",
                        prompt=ireq.prompt,
                        reference_image_urls=["https://example.com/base.png"],
                        mask_image_url="https://example.com/mask.png",
                    )
                )
                assert v_kwargs["image"] == [
                    "https://example.com/base.png",
                    "https://example.com/mask.png",
                ]

                # 2) Video node in `first_last` mode with `@沈墨` -> auto-populates `first_frame_url`!
                await execute_node_directly(
                    db=s,
                    node=vid_node,
                    prompt="@沈墨 策马冲出城门，晨雾翻涌",
                    models=reg,
                    storage=local_storage,
                    params={"video_mode": "first_last", "duration": 5},
                    requester_user_id=owner_id,
                )
                assert len(captured_vid_reqs) == 1
                vreq = captured_vid_reqs[0]
                assert "角色设定锚点 · 沈墨：玄铁铠甲少年将军" in vreq.prompt
                assert vreq.first_frame_url is not None
                assert vreq.first_frame_url.startswith("data:image/png;base64,")

                # 3) Audio node with `@LinWan` -> maps `zh_female_warm` without polluting spoken text!
                spoken_line = "今夜风急，切莫惊动城门守卫。"
                await execute_node_directly(
                    db=s,
                    node=aud_node,
                    prompt=spoken_line,
                    models=reg,
                    storage=local_storage,
                    params={
                        "purpose": "voice",
                        "voice_id": "auto",
                        "character_ids": [r_cput.json()["items"][0]["id"]],
                    },
                    requester_user_id=owner_id,
                )
                assert len(captured_aud_reqs) == 1
                areq = captured_aud_reqs[0]
                assert areq.voice_id == "zh_female_vv_uranus_bigtts"
                assert areq.text == spoken_line
                assert "夜行披风" not in areq.text
                assert "角色设定锚点" not in areq.text
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_node_one_click_polish_prompt_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'polish.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    seen_llm_reqs: list[TextGenerationRequest] = []

    class _FakeFastLLM(LLMProvider):
        provider_name = "deepseek"

        def build_pydantic_ai_model(self, model_id: str) -> Any:
            return model_id

        async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
            seen_llm_reqs.append(req)
            return TextGenerationResult(
                provider="deepseek",
                model_id=req.model_id,
                text=(
                    "“中景跟拍镜头，@阿狸 身披银白机甲在霓虹雨夜屋顶疾驰跳跃，"
                    "雨水飞溅，冷蓝青橙电影色调，动作流畅自然。”"
                ),
            )

    def _fake_get_reg(
        *,
        deepseek_api_key: str = "",
        ark_api_key: str = "",
        speech_api_key: str = "",
    ) -> ModelRegistry:
        reg = ModelRegistry(
            Settings(
                deepseek_api_key=deepseek_api_key,
                volcengine_ark_api_key=ark_api_key,
                volcengine_speech_api_key=speech_api_key,
            )
        )
        reg.register_llm("deepseek", _FakeFastLLM())
        return reg

    monkeypatch.setattr("app.core.user_credentials.get_registry_for_credentials", _fake_get_reg)
    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            _, _, h_user = await _register_user(client, "polish01", "润色师")
            cvs = (
                await client.post("/api/v1/canvases", headers=h_user, json={"title": "润色测试"})
            ).json()
            canvas_id = cvs["id"]

            await client.put(
                f"/api/v1/canvases/{canvas_id}/character-cards",
                headers=h_user,
                json={
                    "items": [
                        {
                            "name": "阿狸",
                            "role_tag": "主角",
                            "description": "银白轻型机甲少女，橙色光学护目镜",
                        }
                    ]
                },
            )

            nd = (
                await client.post(
                    f"/api/v1/canvases/{canvas_id}/nodes",
                    headers=h_user,
                    json={"node_type": "video", "title": "追逐戏"},
                )
            ).json()
            node_id = nd["id"]

            # Empty prompt -> 400
            r_empty = await client.post(
                f"/api/v1/nodes/{node_id}/polish-prompt",
                headers=h_user,
                json={"prompt": "   "},
            )
            assert r_empty.status_code == 400

            # Without API keys -> 400
            r_nokey = await client.post(
                f"/api/v1/nodes/{node_id}/polish-prompt",
                headers=h_user,
                json={"prompt": "@阿狸 在屋顶奔跑"},
            )
            assert r_nokey.status_code == 400

            # Configure DeepSeek key -> succeeds, strips surrounding quotes, preserves `@阿狸`
            await client.put(
                "/api/v1/settings/providers",
                headers=h_user,
                json={"deepseek_api_key": "sk-deepseek-polish-test"},
            )
            r_ok = await client.post(
                f"/api/v1/nodes/{node_id}/polish-prompt",
                headers=h_user,
                json={"prompt": "@阿狸 在屋顶奔跑", "modality": "video"},
            )
            assert r_ok.status_code == 200
            body = r_ok.json()
            assert body["provider"] == "deepseek"
            assert body["model_id"] == "deepseek-flash"
            assert "@阿狸" in body["polished_prompt"]
            assert not body["polished_prompt"].startswith("“")
            assert len(seen_llm_reqs) == 1
            assert "银白轻型机甲少女" in seen_llm_reqs[0].prompt
            assert "Seedance 2.5" in (seen_llm_reqs[0].system_prompt or "")
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_storyboard_rough_cut_ffmpeg_stitch_silent_and_voiced_clips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'roughcut.db'}")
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

    monkeypatch.setattr("app.api.v1.canvases.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.api.v1.canvases.publish_canvas_event", _fake_pub)

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    clip1_file = tmp_path / "silent_blue.mp4"
    clip2_file = tmp_path / "voiced_red.mp4"

    # Synthesize Clip 1: 1s SILENT video (no audio stream!)
    p1 = subprocess.run(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x240:d=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(clip1_file),
        ],
        capture_output=True,
        check=True,
    )
    assert p1.returncode == 0

    # Synthesize Clip 2: 1s video WITH 440Hz sine wave audio stream!
    p2 = subprocess.run(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x240:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-shortest",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(clip2_file),
        ],
        capture_output=True,
        check=True,
    )
    assert p2.returncode == 0

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            _, _, h_owner = await _register_user(client, "cutdir01", "剪辑导演")
            cvs = (
                await client.post("/api/v1/canvases", headers=h_owner, json={"title": "粗剪画布"})
            ).json()
            canvas_id = cvs["id"]

            s_clip1 = await local_storage.put_bytes(
                clip1_file.read_bytes(),
                object_key=f"canvas/{canvas_id}/shot1.mp4",
                content_type="video/mp4",
            )
            s_clip2 = await local_storage.put_bytes(
                clip2_file.read_bytes(),
                object_key=f"canvas/{canvas_id}/shot2.mp4",
                content_type="video/mp4",
            )
            s_bgm = await local_storage.put_bytes(
                synthesize_sandbox_wav("背景配乐"),
                object_key=f"canvas/{canvas_id}/bgm.wav",
                content_type="audio/wav",
            )
            s_svg = await local_storage.put_bytes(
                b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"></svg>',
                object_key=f"canvas/{canvas_id}/sandbox_shot.svg",
                content_type="image/svg+xml",
            )

            async with session_factory() as s:
                vn1 = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="video",
                    title="分镜 1（静音）",
                    status="done",
                    position_x=100.0,
                    position_y=120.0,
                    width=336.0,
                    height=189.0,
                    output={
                        "url": s_clip1.public_url,
                        "object_key": s_clip1.object_key,
                        "mime_type": "video/mp4",
                    },
                )
                vn2 = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="video",
                    title="分镜 2（带声）",
                    status="done",
                    position_x=500.0,
                    position_y=160.0,
                    width=336.0,
                    height=189.0,
                    output={
                        "url": s_clip2.public_url,
                        "object_key": s_clip2.object_key,
                        "mime_type": "video/mp4",
                    },
                )
                vn_svg = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="video",
                    title="沙盒占位分镜",
                    status="done",
                    output={
                        "url": s_svg.public_url,
                        "object_key": s_svg.object_key,
                        "mime_type": "image/svg+xml",
                    },
                )
                an_bgm = CanvasNode(
                    canvas_id=canvas_id,
                    node_type="audio",
                    title="BGM",
                    status="done",
                    position_x=500.0,
                    position_y=420.0,
                    output={
                        "url": s_bgm.public_url,
                        "object_key": s_bgm.object_key,
                        "mime_type": "audio/wav",
                    },
                )
                s.add_all([vn1, vn2, vn_svg, an_bgm])
                await s.commit()
                for n in (vn1, vn2, vn_svg, an_bgm):
                    await s.refresh(n)

            # Reject sandbox SVG video node with friendly Chinese detail
            r_svg = await client.post(
                f"/api/v1/canvases/{canvas_id}/rough-cut",
                headers=h_owner,
                json={"video_node_ids": [vn1.id, vn_svg.id]},
            )
            assert r_svg.status_code == 400
            assert "尚未生成真实视频文件" in r_svg.json()["detail"]

            # Stitch silent clip + voiced clip + BGM audio node onto canvas!
            published_events.clear()
            r_cut = await client.post(
                f"/api/v1/canvases/{canvas_id}/rough-cut",
                headers=h_owner,
                json={
                    "video_node_ids": [vn1.id, vn2.id],
                    "audio_node_id": an_bgm.id,
                    "resolution": "720p",
                    "save_to_canvas": True,
                    "title": "第1集粗剪成片",
                },
            )
            assert r_cut.status_code == 200
            cut_body = r_cut.json()
            assert cut_body["clip_count"] == 2
            assert cut_body["duration_seconds"] >= 1.6
            assert cut_body["size_bytes"] > 1000
            assert cut_body["node_id"] is not None
            assert "/rough_cuts/" in cut_body["url"]

            # Verify stored MP4 file is a real playable H.264 + AAC video
            rel_key = cut_body["url"].split("/static/storage/", 1)[1]
            mp4_path = tmp_path / "storage" / rel_key
            assert mp4_path.is_file()
            probe = subprocess.run(
                [ffmpeg_exe, "-hide_banner", "-i", str(mp4_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert "Video: h264" in probe.stderr
            # 320x240 clips resolve to native 4:3 (960x720) under ratio="auto" (ignoring 336x189 UI card chrome)
            assert "960x720" in probe.stderr
            assert "Audio: aac" in probe.stderr

            # Verify new CanvasNode + 3 incoming CanvasEdges (vn1, vn2, an_bgm) + SSE patch
            async with session_factory() as s:
                new_nd = await s.get(CanvasNode, cut_body["node_id"])
                assert new_nd is not None
                assert new_nd.node_type == "video"
                assert new_nd.status == "done"
                assert new_nd.title == "第1集粗剪成片"
                assert new_nd.position_x == 500.0 + 336.0 + 120.0
                edges = list(
                    (
                        await s.scalars(
                            select(CanvasEdge).where(CanvasEdge.target_node_id == new_nd.id)
                        )
                    ).all()
                )
                assert {e.source_node_id for e in edges} == {vn1.id, vn2.id, an_bgm.id}

            assert any(
                ev["type"] == "canvas.patch"
                and any(n["id"] == cut_body["node_id"] for n in ev["data"].get("nodes", []))
                for _, ev in published_events
            )
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_presence_editing_node_occupancy_rbac_and_notification_stream(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'collab_stream.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    class _OfflineRedis:
        async def xrevrange(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis offline in sqlite unit test")

        async def xread(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis offline in sqlite unit test")

        async def xadd(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis offline in sqlite unit test")

        async def hset(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis offline")

        async def hgetall(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis offline")

    monkeypatch.setattr("app.core.redis.get_redis", lambda: _OfflineRedis())
    monkeypatch.setattr("app.api.v1.canvases.get_redis", lambda: _OfflineRedis())
    _LOCAL_USER_NOTIFICATION_FALLBACK.clear()

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            owner_id, owner_tok, h_owner = await _register_user(
                client, "occowner01", "制片人", "prod@example.com"
            )
            bob_id, bob_tok, h_bob = await _register_user(
                client, "occbob01", "分镜师小博", "bob@example.com"
            )
            assert owner_tok

            teams = (await client.get("/api/v1/teams", headers=h_owner)).json()
            team_id = teams[0]["id"]

            # Inviting Bob publishes a notification update event to Bob's stream
            inv = await client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=h_owner,
                json={"identifier": "occbob01"},
            )
            assert inv.status_code == 200
            bob_events = read_local_user_notifications_after(bob_id, "0-0")
            assert any(pl.get("reason") == "team_invited" for _, pl in bob_events)

            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "多人分镜画布", "space_type": "team", "team_id": team_id},
                )
            ).json()
            canvas_id = cvs["id"]

            # Owner reports `editing_node_id` -> kept!
            await client.post(
                f"/api/v1/canvases/{canvas_id}/presence",
                headers=h_owner,
                json={
                    "x": 100,
                    "y": 200,
                    "zoom": 1.0,
                    "client_id": "tab_owner",
                    "editing_node_id": "nod_shot_01",
                    "editing_node_title": "第一镜：雨夜开场",
                },
            )

            # Bob (currently read-only viewer!) tries to report `editing_node_id` -> stripped to None!
            await client.post(
                f"/api/v1/canvases/{canvas_id}/presence",
                headers=h_bob,
                json={
                    "x": 300,
                    "y": 400,
                    "zoom": 1.0,
                    "client_id": "tab_bob",
                    "editing_node_id": "nod_shot_02",
                    "editing_node_title": "伪造编辑占用",
                },
            )

            pres = (
                await client.get(f"/api/v1/canvases/{canvas_id}/presence", headers=h_owner)
            ).json()
            by_uid = {p["user_id"]: p for p in pres}
            assert by_uid[owner_id]["editing_node_id"] == "nod_shot_01"
            assert by_uid[owner_id]["editing_node_title"] == "第一镜：雨夜开场"
            assert by_uid[bob_id]["editing_node_id"] is None
            assert by_uid[bob_id]["editing_node_title"] is None

            # Bob requests edit permission -> Owner receives live notification event;
            # then Owner approves -> Bob becomes editor!
            req_res = await client.post(
                "/api/v1/permissions/requests",
                headers=h_bob,
                json={"resource_type": "canvas", "resource_id": canvas_id, "message": "申请改词"},
            )
            assert req_res.status_code == 200
            req_id = req_res.json()["id"]
            owner_events = read_local_user_notifications_after(owner_id, "0-0")
            assert any(pl.get("reason") == "edit_request" for _, pl in owner_events)

            res_ap = await client.post(
                f"/api/v1/permissions/requests/{req_id}/resolve",
                headers=h_owner,
                json={"action": "approve", "grant_scope": "canvas"},
            )
            assert res_ap.status_code == 200

            # 1) Test live wakeup of `stream_user_notifications` (Redis offline -> in-process fallback!)
            live_gen = stream_user_notifications(bob_id, last_event_id="$", block_ms=2000)

            async def _pub_later() -> None:
                await asyncio.sleep(0.02)
                await publish_user_notification_event(
                    bob_id,
                    {"type": "notification.updated", "reason": "live_test_ping"},
                )

            ping_task = asyncio.create_task(_pub_later())
            _eid, live_payload = await anext(live_gen)
            await live_gen.aclose()
            await ping_task
            assert live_payload["reason"] == "live_test_ping"

            # 2) Test HTTP SSE endpoint `GET /api/v1/notifications/stream?token=...` (401 + sync + update + keepalive)
            unauth_sse = await client.get("/api/v1/notifications/stream")
            assert unauth_sse.status_code == 401

            async def _finite_notif_stream(
                uid: str, last_event_id: str = "$"
            ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
                _ = (uid, last_event_id)
                yield ("1-0", {"type": "notification.updated", "reason": "edit_request_approved"})
                yield ("", {"type": "keepalive"})

            monkeypatch.setattr(
                "app.api.v1.notifications.stream_user_notifications",
                _finite_notif_stream,
            )
            sse_resp = await client.get(f"/api/v1/notifications/stream?token={bob_tok}")
            assert sse_resp.status_code == 200
            sse_lines = [ln for ln in sse_resp.text.splitlines() if ln.strip()]
            data_frames = [
                json.loads(ln[6:]) for ln in sse_lines if ln.startswith("data: ")
            ]
            assert data_frames[0] == {"type": "notification.sync", "unread_count": 2}
            assert data_frames[1]["type"] == "notification.updated"
            assert data_frames[1]["reason"] == "edit_request_approved"
            assert data_frames[1]["unread_count"] == 2
            assert ": keepalive" in sse_lines

            # Now Bob IS an `editor` -> reporting `editing_node_id` succeeds!
            await client.post(
                f"/api/v1/canvases/{canvas_id}/presence",
                headers=h_bob,
                json={
                    "x": 320,
                    "y": 410,
                    "zoom": 1.0,
                    "client_id": "tab_bob",
                    "editing_node_id": "nod_shot_02",
                    "editing_node_title": "第二镜：追逐",
                },
            )
            pres_after = (
                await client.get(f"/api/v1/canvases/{canvas_id}/presence", headers=h_owner)
            ).json()
            by_uid_after = {p["user_id"]: p for p in pres_after}
            assert by_uid_after[bob_id]["editing_node_id"] == "nod_shot_02"
            assert by_uid_after[bob_id]["editing_node_title"] == "第二镜：追逐"

            # Mark all read -> publishes `read_all` event
            r_read_all = await client.post("/api/v1/notifications/read-all", headers=h_bob)
            assert r_read_all.status_code == 200
            bob_events_after = read_local_user_notifications_after(bob_id, "0-0")
            assert any(pl.get("reason") == "read_all" for _, pl in bob_events_after)
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
