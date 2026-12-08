"""End-to-end API tests for Username+Password Registration, Validation, Login, and Protected Routes."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import get_db
from app.main import app
from app.models import Base


@pytest.mark.asyncio
async def test_register_username_rules_login_and_protected_canvas(tmp_path) -> None:
    db_file = tmp_path / "auth_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # 1. Special characters in username are rejected (422)
            bad_uname = await client.post(
                "/api/v1/auth/register",
                json={
                    "nickname": "凯旋",
                    "username": "user_01!",
                    "password": "securepassword123",
                },
            )
            assert bad_uname.status_code == 422

            # 2. Register with required nickname + username + password ONLY (email & phone omitted)
            reg_resp = await client.post(
                "/api/v1/auth/register",
                json={
                    "nickname": "凯旋导演",
                    "username": "Kaixuan01",
                    "password": "securepassword123",
                },
            )
            assert reg_resp.status_code == 201
            reg_body = reg_resp.json()
            assert "access_token" in reg_body
            assert reg_body["user"]["username"] == "Kaixuan01"
            assert reg_body["user"]["nickname"] == "凯旋导演"
            assert reg_body["user"]["email"] is None
            assert reg_body["user"]["phone"] is None

            # 3. Duplicate username (case-insensitive) returns 409
            dup_resp = await client.post(
                "/api/v1/auth/register",
                json={
                    "nickname": "另一个昵称",
                    "username": "kaixuan01",
                    "password": "securepassword123",
                },
            )
            assert dup_resp.status_code == 409

            # 4. Register second user WITH optional email & phone
            reg2 = await client.post(
                "/api/v1/auth/register",
                json={
                    "nickname": "LumenCreator",
                    "username": "creator2026",
                    "password": "securepassword123",
                    "email": "creator@example.com",
                    "phone": "13800138000",
                },
            )
            assert reg2.status_code == 201
            assert reg2.json()["user"]["email"] == "creator@example.com"
            assert reg2.json()["user"]["phone"] == "13800138000"

            # 5. Wrong password returns 401
            bad_login = await client.post(
                "/api/v1/auth/login",
                json={"username": "Kaixuan01", "password": "wrongpassword"},
            )
            assert bad_login.status_code == 401

            # 6. Login with username + password
            login_resp = await client.post(
                "/api/v1/auth/login",
                json={"username": "Kaixuan01", "password": "securepassword123"},
            )
            assert login_resp.status_code == 200
            token = login_resp.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            # 7. /auth/me resolves current user
            me_resp = await client.get("/api/v1/auth/me", headers=headers)
            assert me_resp.status_code == 200
            assert me_resp.json()["nickname"] == "凯旋导演"
            assert me_resp.json()["avatar_url"] is None

            # 8. Reject non-raster / SVG avatar uploads (blocks stored XSS)
            svg_resp = await client.post(
                "/api/v1/auth/avatar",
                headers=headers,
                files={"file": ("evil.svg", b"<svg><script>alert(1)</script></svg>", "image/svg+xml")},
            )
            assert svg_resp.status_code == 400

            # 9. Upload valid PNG avatar & verify persistence + team member propagation
            tiny_png = (
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
                b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            av_resp = await client.post(
                "/api/v1/auth/avatar",
                headers=headers,
                files={"file": ("avatar.png", tiny_png, "image/png")},
            )
            assert av_resp.status_code == 200
            av_url = av_resp.json()["avatar_url"]
            assert isinstance(av_url, str) and "/avatars/" in av_url and av_url.endswith(".png")

            teams_resp = await client.get("/api/v1/teams", headers=headers)
            assert teams_resp.status_code == 200
            team_id = teams_resp.json()[0]["id"]
            members_resp = await client.get(f"/api/v1/teams/{team_id}/members", headers=headers)
            assert members_resp.status_code == 200
            assert members_resp.json()[0]["avatar_url"] == av_url

            # 10. Reset back to default avatar
            del_resp = await client.delete("/api/v1/auth/avatar", headers=headers)
            assert del_resp.status_code == 200
            assert del_resp.json()["avatar_url"] is None
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
