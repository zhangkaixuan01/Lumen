"""API tests for 个人设置: profile editing, strict per-user Volcengine keys, and no owner fallback."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import get_db
from app.core.user_credentials import read_user_credentials, resolve_user_registry
from app.main import app
from app.models import Base
from app.models.canvas import CanvasNode
from app.models.user import User
from app.orchestration.direct_runner import execute_node_directly
from app.storage.local import LocalStorageProvider


@pytest.mark.asyncio
async def test_profile_and_strict_per_user_provider_keys(tmp_path, monkeypatch) -> None:
    db_file = tmp_path / "settings_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as session:
            yield session

    async def _fake_lock(*_args, **_kwargs):
        return "tok_test"

    async def _fake_unlock(*_args, **_kwargs):
        return True

    async def _fake_pub(*_args, **_kwargs):
        return "1-0"

    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _fake_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _fake_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", _fake_pub)

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:

            async def register(username: str) -> tuple[str, dict[str, str]]:
                res = await client.post(
                    "/api/v1/auth/register",
                    json={"nickname": username, "username": username, "password": "password123"},
                )
                assert res.status_code == 201
                body = res.json()
                return body["user"]["id"], {"Authorization": f"Bearer {body['access_token']}"}

            alice_id, alice = await register("alice01")
            bob_id, bob = await register("bob01")

            # Profile update (nickname / bio / email)
            prof = await client.patch(
                "/api/v1/auth/profile",
                json={"nickname": "Alice 工作室", "bio": "hello", "email": "Alice@Example.com"},
                headers=alice,
            )
            assert prof.status_code == 200
            assert prof.json()["nickname"] == "Alice 工作室"
            assert prof.json()["email"] == "alice@example.com"
            assert prof.json()["preferences"]["bio"] == "hello"
            assert "provider_credentials" not in prof.json()

            assert (await client.get("/api/v1/settings/providers")).status_code == 401

            # Alice configures DeepSeek + Volcengine keys; Bob configures NONE
            ds_secret = "sk-deepseek-alice-1234567890"
            secret = "ark-alice-1234567890abcdef"
            upd = await client.put(
                "/api/v1/settings/providers",
                json={
                    "deepseek_api_key": ds_secret,
                    "volcengine_ark_api_key": secret,
                    "volcengine_speech_api_key": "speech-alice-998877",
                },
                headers=alice,
            )
            assert upd.status_code == 200
            data = upd.json()
            assert set(data["fields"]) == {
                "deepseek_api_key",
                "volcengine_ark_api_key",
                "volcengine_speech_api_key",
                "volcengine_speech_app_id",
                "volcengine_speech_access_token",
                "volcengine_icl_speaker_id",
                "dashscope_api_key",
                "dashscope_endpoint",
                "minimax_api_key",
                "kling_api_key",
                "kling_access_key",
                "kling_secret_key",
            }
            assert (
                data["deepseek_enabled"] is True
                and data["ark_enabled"] is True
                and data["speech_enabled"] is True
                and data["dashscope_enabled"] is False
                and data["volcengine_icl_enabled"] is True
                and data["volcengine_icl_train_enabled"] is False
            )
            assert data["fields"]["deepseek_api_key"]["configured"] is True
            assert ds_secret not in data["fields"]["deepseek_api_key"]["value"]
            assert data["fields"]["volcengine_ark_api_key"]["configured"] is True
            assert secret not in data["fields"]["volcengine_ark_api_key"]["value"]

            # Generic dashscope.aliyuncs.com or arbitrary host rejected on save
            bad_ep = await client.put(
                "/api/v1/settings/providers",
                json={"dashscope_endpoint": "https://dashscope.aliyuncs.com"},
                headers=alice,
            )
            assert bad_ep.status_code == 400

            # Alice configures Bailian HappyWan credentials; API key stays masked, endpoint echoes plainly
            hw_upd = await client.put(
                "/api/v1/settings/providers",
                json={
                    "dashscope_api_key": "sk-bailian-alice-99887766",
                    "dashscope_endpoint": "llm-alice-space01",
                },
                headers=alice,
            )
            assert hw_upd.status_code == 200
            hw_data = hw_upd.json()
            assert hw_data["dashscope_enabled"] is True
            assert hw_data["fields"]["dashscope_api_key"]["configured"] is True
            assert "sk-bailian-alice-99887766" not in hw_data["fields"]["dashscope_api_key"]["value"]
            assert hw_data["fields"]["dashscope_endpoint"]["configured"] is True
            assert hw_data["fields"]["dashscope_endpoint"]["value"] == "llm-alice-space01"

            bob_state = (await client.get("/api/v1/settings/providers", headers=bob)).json()
            assert bob_state["deepseek_enabled"] is False
            assert bob_state["ark_enabled"] is False
            assert bob_state["speech_enabled"] is False
            assert bob_state["dashscope_enabled"] is False
            assert bob_state["volcengine_icl_enabled"] is False
            assert bob_state["volcengine_icl_train_enabled"] is False
            assert bob_state["fields"]["volcengine_ark_api_key"]["configured"] is False

            # Configuring speech app_id + access_token enables volcengine_icl_train_enabled
            icl_train_upd = await client.put(
                "/api/v1/settings/providers",
                json={
                    "volcengine_speech_app_id": "app-bob-1",
                    "volcengine_speech_access_token": "tok-bob-secret",
                },
                headers=bob,
            )
            assert icl_train_upd.status_code == 200
            icl_train_data = icl_train_upd.json()
            assert icl_train_data["speech_enabled"] is True
            assert icl_train_data["volcengine_icl_enabled"] is True
            assert icl_train_data["volcengine_icl_train_enabled"] is True
            # Reset Bob's speech creds so Bob stays unconfigured for the isolation assertions below
            await client.put(
                "/api/v1/settings/providers",
                json={
                    "volcengine_speech_app_id": "",
                    "volcengine_speech_access_token": "",
                },
                headers=bob,
            )

            # Key-only DashScope connectivity test (no endpoint) uses probe_dashscope_audio_connection
            audio_probe_calls: list[str] = []

            async def _fake_audio_probe(api_key: str) -> tuple[bool, str]:
                audio_probe_calls.append(api_key)
                return (
                    True,
                    "百炼 API Key 连通正常（声音复刻可用；如需 HappyWan 视频需再配置专属部署 URL）",
                )

            monkeypatch.setattr(
                "app.api.v1.settings.probe_dashscope_audio_connection", _fake_audio_probe
            )
            key_only_check = await client.post(
                "/api/v1/settings/providers/dashscope/check",
                json={"api_key": "sk-bob-audio-only"},
                headers=bob,
            )
            assert key_only_check.status_code == 200
            kc_body = key_only_check.json()
            assert kc_body["ok"] is True
            assert kc_body["status"] == "available"
            assert "声音复刻可用" in kc_body["detail"]
            assert kc_body["resolved_base_url"] == "https://dashscope.aliyuncs.com"
            assert audio_probe_calls == ["sk-bob-audio-only"]

            # Alice creates a team canvas with an image node and an audio node
            cvs_res = await client.post(
                "/api/v1/canvases",
                headers=alice,
                json={"title": "团队共享画布", "space_type": "team", "seed_starter_node": False},
            )
            assert cvs_res.status_code == 201
            canvas_id = cvs_res.json()["id"]

            img_res = await client.post(
                f"/api/v1/canvases/{canvas_id}/nodes",
                headers=alice,
                json={"id": "nod_team_img", "node_type": "image", "title": "海报"},
            )
            aud_res = await client.post(
                f"/api/v1/canvases/{canvas_id}/nodes",
                headers=alice,
                json={"id": "nod_team_aud", "node_type": "audio", "title": "配音"},
            )
            assert img_res.status_code == 201 and aud_res.status_code == 201
            alice_team_id = cvs_res.json()["team_id"]
            assert (
                await client.post(
                    f"/api/v1/teams/{alice_team_id}/members",
                    headers=alice,
                    json={"identifier": "bob01"},
                )
            ).status_code == 200
            assert (
                await client.post(
                    "/api/v1/permissions/grants",
                    headers=alice,
                    json={"resource_type": "canvas", "resource_id": canvas_id, "user_id": bob_id},
                )
            ).status_code == 200

            # Bob (unconfigured) CANNOT generate on Alice's team canvas — never uses canvas owner's key!
            bob_direct_img = await client.post(
                "/api/v1/nodes/nod_team_img/execute-direct",
                headers=bob,
                json={"prompt": "用我的key生成海报"},
            )
            assert bob_direct_img.status_code == 400
            assert "火山方舟 API Key" in bob_direct_img.json()["detail"]

            bob_direct_aud = await client.post(
                "/api/v1/nodes/nod_team_aud/execute-direct",
                headers=bob,
                json={"prompt": "用我的key生成配音"},
            )
            assert bob_direct_aud.status_code == 400
            assert "豆包语音 API Key" in bob_direct_aud.json()["detail"]

            txt_res = await client.post(
                f"/api/v1/canvases/{canvas_id}/nodes",
                headers=alice,
                json={
                    "id": "nod_team_txt",
                    "node_type": "text",
                    "title": "文案",
                    "config": {"model": "deepseek:deepseek-flash"},
                },
            )
            assert txt_res.status_code == 201

            bob_direct_txt = await client.post(
                "/api/v1/nodes/nod_team_txt/execute-direct",
                headers=bob,
                json={"prompt": "用我的DeepSeek生成文案", "model": "deepseek:deepseek-flash"},
            )
            assert bob_direct_txt.status_code == 400
            assert "DeepSeek API Key" in bob_direct_txt.json()["detail"]

            bob_reception = await client.post(
                f"/api/v1/canvases/{canvas_id}/reception/runs",
                headers=bob,
                json={"message": "帮我做一套宣传物料", "model": "deepseek-v4-pro", "thinking_effort": "max"},
            )
            assert bob_reception.status_code == 400
            assert "DeepSeek API Key" in bob_reception.json()["detail"]

            # Stored encrypted; registries are strictly scoped per requesting user (no canvas fallback)
            storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "s")))
            async with session_factory() as db:
                alice_user = await db.get(User, alice_id)
                assert alice_user is not None
                assert secret not in str(alice_user.provider_credentials)
                assert ds_secret not in str(alice_user.provider_credentials)
                assert read_user_credentials(alice_user)["deepseek_api_key"] == ds_secret
                assert read_user_credentials(alice_user)["volcengine_ark_api_key"] == secret
                alice_reg = await resolve_user_registry(db, alice_id)
                bob_reg = await resolve_user_registry(db, bob_id)
                none_reg = await resolve_user_registry(db, None)
                assert alice_reg.settings.deepseek_api_key == ds_secret
                assert alice_reg.settings.volcengine_ark_api_key == secret
                assert bob_reg.settings.deepseek_api_key == ""
                assert bob_reg.settings.volcengine_ark_api_key == ""
                assert none_reg.settings.deepseek_api_key == ""

                # Worker-level direct runner also rejects unconfigured registry when allow_sandbox=False
                img_node = await db.get(CanvasNode, "nod_team_img")
                assert img_node is not None
                with pytest.raises(RuntimeError, match="火山方舟 API Key"):
                    await execute_node_directly(
                        db=db,
                        node=img_node,
                        prompt="无key必须失败",
                        models=bob_reg,
                        storage=storage,
                    )

            # Balance query uses strictly the requesting user's own DeepSeek API key
            async def _fake_balance(api_key: str, *, base_url: str = "https://api.deepseek.com"):
                assert api_key == ds_secret
                return {
                    "is_available": True,
                    "balance_infos": [
                        {
                            "currency": "CNY",
                            "total_balance": "128.50",
                            "granted_balance": "28.50",
                            "topped_up_balance": "100.00",
                        }
                    ],
                }

            monkeypatch.setattr("app.api.v1.settings.fetch_deepseek_user_balance", _fake_balance)
            alice_bal = await client.get("/api/v1/settings/providers/deepseek/balance", headers=alice)
            assert alice_bal.status_code == 200
            assert alice_bal.json()["is_available"] is True
            assert alice_bal.json()["balance_infos"][0]["total_balance"] == "128.50"

            bob_bal = await client.get("/api/v1/settings/providers/deepseek/balance", headers=bob)
            assert bob_bal.status_code == 400
            assert "DeepSeek API Key" in bob_bal.json()["detail"]

            # Empty string removes Alice's Ark key -> explicit Ark image model is blocked immediately,
            # and once her Bailian key is also cleared, unpinned image generation is blocked too.
            cleared = await client.put(
                "/api/v1/settings/providers",
                json={"volcengine_ark_api_key": ""},
                headers=alice,
            )
            assert cleared.json()["ark_enabled"] is False
            assert cleared.json()["speech_enabled"] is True

            alice_ark_blocked = await client.post(
                "/api/v1/nodes/nod_team_img/execute-direct",
                headers=alice,
                json={
                    "prompt": "删除方舟key后显式调用方舟生图",
                    "model": "volcengine:doubao-seedream-5-5-261028",
                },
            )
            assert alice_ark_blocked.status_code == 400
            assert "火山方舟 API Key" in alice_ark_blocked.json()["detail"]

            cleared_all_img = await client.put(
                "/api/v1/settings/providers",
                json={"dashscope_api_key": ""},
                headers=alice,
            )
            assert cleared_all_img.json()["dashscope_key_enabled"] is False

            alice_blocked = await client.post(
                "/api/v1/nodes/nod_team_img/execute-direct",
                headers=alice,
                json={"prompt": "删除全部生图key后尝试生成"},
            )
            assert alice_blocked.status_code == 400
            assert "火山方舟 API Key" in alice_blocked.json()["detail"]
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
