"""Tests for Usage Audit Center (3-scope RBAC, exact billing, IP privacy, CSV export, Alembic 0005) &
Change Password."""

from __future__ import annotations

import csv
import io
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import Headers

from app.api.v1 import audit as audit_route
from app.api.v1 import auth as auth_route
from app.api.v1 import events as events_route
from app.api.v1 import notifications as notifications_route
from app.core.client_ip import extract_client_ip_from_headers, normalize_ip
from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.pricing import calculate_actual_cost_cny, estimate_generation_cost_cny
from app.core.security import (
    create_access_token,
    decode_access_token_payload,
    hash_password,
    is_token_payload_expired,
)
from app.models import Base
from app.models.audit import UsageAuditLog
from app.models.canvas import Canvas
from app.models.folder import CanvasFolder
from app.models.team import Team, TeamMember
from app.models.user import User
from app.services.usage_audit import (
    audit_scope,
    begin_audit,
    notify_current_audit_vendor_ids,
    sanitize_audit_value,
    set_audit_session_factory,
)


def test_client_ip_extraction_behind_trusted_proxy_only(monkeypatch) -> None:
    # Behind loopback proxy: right-to-left XFF takes precedence over spoofed X-Real-IP
    assert (
        extract_client_ip_from_headers(
            "127.0.0.1",
            {"x-real-ip": "203.0.113.42", "x-forwarded-for": "1.2.3.4, 198.51.100.1, 127.0.0.1"},
        )
        == "198.51.100.1"
    )
    # Multi-header X-Forwarded-For on Starlette Headers / WebSocket is merged left-to-right
    multi_xff_headers = Headers(
        raw=[
            (b"x-real-ip", b"203.0.113.99"),
            (b"x-forwarded-for", b"1.1.1.1"),
            (b"x-forwarded-for", b"198.51.100.7, 127.0.0.1"),
        ]
    )
    assert extract_client_ip_from_headers("::1", multi_xff_headers) == "198.51.100.7"
    # Fall back to X-Real-IP ONLY when X-Forwarded-For is completely absent/blank
    assert extract_client_ip_from_headers("127.0.0.1", {"x-real-ip": "203.0.113.42"}) == "203.0.113.42"
    assert (
        extract_client_ip_from_headers("127.0.0.1", {"x-forwarded-for": "   ", "x-real-ip": "203.0.113.42"})
        == "203.0.113.42"
    )
    # When X-Forwarded-For is present with unparseable trailing hop or only trusted proxies,
    # NEVER skip left into attacker-controlled entries and NEVER fall back to X-Real-IP!
    assert (
        extract_client_ip_from_headers("127.0.0.1", {"x-forwarded-for": "not-an-ip", "x-real-ip": "203.0.113.42"})
        == "127.0.0.1"
    )
    assert (
        extract_client_ip_from_headers(
            "127.0.0.1",
            {"x-forwarded-for": "1.2.3.4, not-an-ip, 127.0.0.1", "x-real-ip": "203.0.113.42"},
        )
        == "127.0.0.1"
    )
    assert (
        extract_client_ip_from_headers("127.0.0.1", {"x-forwarded-for": "127.0.0.1", "x-real-ip": "203.0.113.42"})
        == "127.0.0.1"
    )
    # IPv4:port normalization
    assert normalize_ip("203.0.113.5:54321") == "203.0.113.5"
    assert normalize_ip("[2001:db8::1]:8080") == "2001:db8::1"
    assert (
        extract_client_ip_from_headers("127.0.0.1", {"x-forwarded-for": "203.0.113.5:54321, 127.0.0.1"})
        == "203.0.113.5"
    )
    # Direct non-loopback client MUST NOT be allowed to spoof X-Real-IP / X-Forwarded-For
    assert (
        extract_client_ip_from_headers(
            "198.51.100.99",
            {"x-real-ip": "1.2.3.4", "x-forwarded-for": "5.6.7.8"},
        )
        == "198.51.100.99"
    )
    # Invalid spoofed header falls back cleanly to peer
    assert extract_client_ip_from_headers("127.0.0.1", {"x-real-ip": "not-an-ip"}) == "127.0.0.1"
    # Configured TRUSTED_PROXY_IPS CIDR trusts reverse proxy hops (including IPv4-mapped IPv6 & bracketed IPv6 CIDR)
    monkeypatch.setenv(
        "TRUSTED_PROXY_IPS",
        "10.0.0.0/8, 172.16.0.1, ::ffff:192.0.2.10, [2001:db8::]/32, [2001:db8:abcd::1]:8080",
    )
    get_settings.cache_clear()
    try:
        assert (
            extract_client_ip_from_headers(
                "10.1.2.3",
                {"x-forwarded-for": "9.9.9.9, 198.51.100.55, 172.16.0.1, 10.0.0.5"},
            )
            == "198.51.100.55"
        )
        # IPv4-mapped IPv6 proxy config matches normalized IPv4 peer & hops
        assert (
            extract_client_ip_from_headers(
                "192.0.2.10",
                {"x-forwarded-for": "198.51.100.77, ::ffff:192.0.2.10"},
            )
            == "198.51.100.77"
        )
        # Bracketed IPv6 CIDR preserves /32 prefix instead of degrading to /128
        assert (
            extract_client_ip_from_headers(
                "2001:db8::42",
                {"x-forwarded-for": "198.51.100.88, 2001:db8:1::9"},
            )
            == "198.51.100.88"
        )
    finally:
        monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
        get_settings.cache_clear()


def test_sanitize_audit_value_strips_base64_and_redacts_secrets() -> None:
    fake_b64 = "data:image/png;base64," + ("A" * 16000)
    cleaned = sanitize_audit_value(
        {
            "prompt": "hello",
            "image": fake_b64,
            "api_key": "sk-super-secret",
            "nested": {"authorization": "Bearer abc", "ok": 123},
        }
    )
    assert cleaned["prompt"] == "hello"
    assert cleaned["image"].startswith("[inline_media:image/png,~")
    assert "AAAA" not in cleaned["image"]
    assert cleaned["api_key"] == "***REDACTED***"
    assert cleaned["nested"]["authorization"] == "***REDACTED***"
    assert cleaned["nested"]["ok"] == 123
    # Depth cap never leaks nested secret dict via str()
    assert sanitize_audit_value({"api_key": "sk-leak"}, max_depth=0) == "[truncated]"


def test_calculate_actual_cost_cny_exact_settlement() -> None:
    # 1. DeepSeek peak vs off-peak with cache hit
    peak_dt = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)  # Monday 02:00 UTC (peak)
    off_dt = datetime(2026, 12, 13, 2, 0, tzinfo=UTC)  # Sunday (off-peak)
    r_peak = calculate_actual_cost_cny(
        category="agent_chat",
        provider="deepseek",
        model_id="deepseek-flash",
        usage={"input_tokens": 1_000_000, "cache_read_tokens": 500_000, "output_tokens": 100_000},
        now=peak_dt,
    )
    r_off = calculate_actual_cost_cny(
        category="agent_chat",
        provider="deepseek",
        model_id="deepseek-flash",
        usage={"input_tokens": 1_000_000, "cache_read_tokens": 500_000, "output_tokens": 100_000},
        now=off_dt,
    )
    assert r_peak.cost_basis == "exact_usage"
    assert r_off.cost_basis == "exact_usage"
    assert round(r_peak.cost_cny, 4) == round(r_off.cost_cny * 2, 4)

    # 2. Volcengine Seedance 2.5 exact completion_tokens (with vs without video input)
    r_vid = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-2-5-260628",
        usage={"completion_tokens": 100_000, "tool_usage": {"web_search": 2}},
        params={"resolution": "1080p", "duration": 5},
    )
    assert r_vid.cost_basis == "exact_usage"
    assert r_vid.billing_tokens == 100_000
    assert r_vid.cost_cny == pytest.approx(7.06, rel=1e-4)  # 0.1M * 70 + 2 * 0.03 (Volcengine web_search)
    assert r_vid.pricing_detail["web_search_unit_cny"] == 0.03

    r_vid_in = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-2-5-260628",
        usage={"completion_tokens": 100_000},
        params={"reference_videos": ["https://example.com/ref.mp4"]},
    )
    assert r_vid_in.cost_basis == "exact_usage"
    assert r_vid_in.cost_cny == pytest.approx(4.2, rel=1e-4)  # 0.1M * 42

    # 3. Volcengine Seedream exact generated_images
    r_img = calculate_actual_cost_cny(
        category="image",
        provider="volcengine",
        model_id="doubao-seedream-5-5-261028",
        usage={"generated_images": 4, "output_tokens": 4096},
        params={"size": "2K"},
    )
    assert r_img.cost_basis == "exact_usage"
    assert r_img.media_count == 4
    assert r_img.cost_cny == pytest.approx(1.12, rel=1e-4)

    # 4. DashScope HappyWan exact usage.duration seconds
    r_hw = calculate_actual_cost_cny(
        category="video",
        provider="dashscope",
        model_id="happywan-prime",
        usage={"duration": 8, "video_count": 1, "SR": "720P"},
        params={"resolution": "720p"},
    )
    assert r_hw.cost_basis == "exact_usage"
    assert r_hw.duration_sec == 8.0
    assert r_hw.cost_cny == pytest.approx(7.2, rel=1e-4)  # 8 * 0.90

    # 5. Volcengine Seed Audio 1.5 exact usage.duration_ms
    r_aud = calculate_actual_cost_cny(
        category="audio",
        provider="volcengine",
        model_id="seed-audio-1.5",
        usage={"duration_ms": 30_000, "final_duration_ms": 30_000},
        params={"audio_task_type": "generate"},
    )
    assert r_aud.cost_basis == "exact_usage"
    assert r_aud.duration_sec == 30.0
    assert r_aud.cost_cny == pytest.approx(0.5, rel=1e-4)

    # 6. Failed media call without usage -> zero cost; failed media call WITH explicit vendor usage -> billed!
    r_fail_vid = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-2-5-260628",
        status="failed",
    )
    assert r_fail_vid.cost_cny == 0.0 and r_fail_vid.cost_basis == "zero"

    r_fail_post_persist = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-2-5-260628",
        usage={"completion_tokens": 50_000},
        status="failed",
    )
    assert r_fail_post_persist.cost_basis == "exact_usage"
    assert r_fail_post_persist.cost_cny == pytest.approx(3.5, rel=1e-4)

    r_fail_agent = calculate_actual_cost_cny(
        category="agent_chat",
        provider="deepseek",
        model_id="deepseek-flash",
        usage={"input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 10_000},
        status="failed",
        now=off_dt,
    )
    assert r_fail_agent.cost_cny > 0.0 and r_fail_agent.cost_basis == "exact_usage"


@pytest.mark.asyncio
async def test_change_password_and_initial_admin_bootstrap(tmp_path) -> None:
    db_file = tmp_path / "auth_pw.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(auth_route.router, prefix="/api/v1")

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Public /register NEVER grants is_admin=True, even for username 'admin' on empty DB
            r_adm = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "Admin", "username": "admin", "password": "password123"},
            )
            assert r_adm.status_code == 201
            adm_data = r_adm.json()
            assert adm_data["user"]["is_admin"] is False

            # 2. Normal user cannot self-elevate is_admin
            r_u = await client.post(
                "/api/v1/auth/register",
                json={
                    "nickname": "Alice",
                    "username": "alice",
                    "password": "oldpassword",
                    "is_admin": True,
                },
            )
            assert r_u.status_code == 201
            u_data = r_u.json()
            assert u_data["user"]["is_admin"] is False
            headers = {"Authorization": f"Bearer {u_data['access_token']}"}

            # 3. Wrong current password -> 400
            r_bad = await client.post(
                "/api/v1/auth/change-password",
                headers=headers,
                json={"current_password": "wrongpassword", "new_password": "newpassword1"},
            )
            assert r_bad.status_code == 400

            # 4. Same new password -> 400
            r_same = await client.post(
                "/api/v1/auth/change-password",
                headers=headers,
                json={"current_password": "oldpassword", "new_password": "oldpassword"},
            )
            assert r_same.status_code == 400

            # 5. Short or whitespace-only new password -> 422
            r_short = await client.post(
                "/api/v1/auth/change-password",
                headers=headers,
                json={"current_password": "oldpassword", "new_password": "123"},
            )
            assert r_short.status_code == 422
            r_ws = await client.post(
                "/api/v1/auth/change-password",
                headers=headers,
                json={"current_password": "oldpassword", "new_password": "      "},
            )
            assert r_ws.status_code == 422

            # 6. Valid change -> 200, old password rejected, new password works
            r_ok = await client.post(
                "/api/v1/auth/change-password",
                headers=headers,
                json={"current_password": "oldpassword", "new_password": "newpassword99"},
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["access_token"]

            r_login_old = await client.post(
                "/api/v1/auth/login",
                json={"username": "alice", "password": "oldpassword"},
            )
            assert r_login_old.status_code == 401

            r_login_new = await client.post(
                "/api/v1/auth/login",
                json={"username": "alice", "password": "newpassword99"},
            )
            assert r_login_new.status_code == 200
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_audit_three_scope_rbac_ip_privacy_and_csv_export(tmp_path) -> None:
    db_file = tmp_path / "audit_rbac.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(audit_route.router, prefix="/api/v1")

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    set_audit_session_factory(factory)

    try:
        async with factory() as db:
            u_admin = User(
                username="admin", nickname="SuperAdmin", password_hash=hash_password("pass1234"), is_admin=True
            )
            u_owner = User(
                username="teamowner", nickname="Owner", password_hash=hash_password("pass1234"), is_admin=False
            )
            u_member = User(
                username="teammember", nickname="Member", password_hash=hash_password("pass1234"), is_admin=False
            )
            db.add_all([u_admin, u_owner, u_member])
            await db.flush()

            team = Team(owner_id=u_owner.id, name="创意团队", is_default=True)
            db.add(team)
            await db.flush()
            db.add_all(
                [
                    TeamMember(team_id=team.id, user_id=u_owner.id, role="owner"),
                    TeamMember(team_id=team.id, user_id=u_member.id, role="member"),
                ]
            )

            folder = CanvasFolder(user_id=u_owner.id, space_type="team", team_id=team.id, name="商业短片项目")
            db.add(folder)
            await db.flush()

            cvs_team = Canvas(
                user_id=u_owner.id,
                space_type="team",
                team_id=team.id,
                folder_id=folder.id,
                title="团队分镜画布",
            )
            cvs_personal = Canvas(
                user_id=u_member.id,
                space_type="personal",
                title="成员个人私密画布",
            )
            db.add_all([cvs_team, cvs_personal])
            await db.commit()

            admin_id, owner_id, member_id = u_admin.id, u_owner.id, u_member.id
            team_id, cvs_team_id, cvs_personal_id = team.id, cvs_team.id, cvs_personal.id

        # Record 3 logs using live UsageAuditRecorder (including two-phase vendor_task_id + formula injection text)
        with audit_scope(user_id=member_id, canvas_id=cvs_team_id, run_id="run_shared_1", client_ip="198.51.100.22"):
            h_team_vid = await begin_audit(
                category="video",
                provider="volcengine",
                model_id="doubao-seedance-2-5-260628",
                action="generate",
                input_summary='=HYPERLINK("http://evil","镜头推进")',
                input_payload={"prompt": "镜头推进"},
                params={"resolution": "1080p", "duration": 5},
            )
            with h_team_vid.bind():
                await notify_current_audit_vendor_ids(
                    vendor_task_id="cgt-20261212-team001",
                    parent_vendor_task_id="cgt-20261212-draft000",
                )
            await h_team_vid.finish(
                status="success",
                usage={"completion_tokens": 100_000},
                duration_sec=5.0,
            )

            h_team_llm = await begin_audit(
                category="agent_chat",
                provider="deepseek",
                model_id="deepseek-flash",
                action="agent_turn",
                input_summary="帮我拆分镜",
                params={"thinking_effort": "auto"},
            )
            await h_team_llm.finish(
                status="success",
                usage={"input_tokens": 20_000, "cache_read_tokens": 15_000, "output_tokens": 1_000},
                vendor_request_id="resp_ds_team_999",
            )

        with audit_scope(user_id=member_id, canvas_id=cvs_personal_id, client_ip="203.0.113.88"):
            h_priv = await begin_audit(
                category="image",
                provider="volcengine",
                model_id="doubao-seedream-5-5-261028",
                action="generate",
                input_summary="成员个人秘密图",
            )
            await h_priv.finish(
                status="success",
                usage={"generated_images": 2},
                vendor_request_id="req_private_img_1",
            )

        h_adm = {"Authorization": f"Bearer {create_access_token(admin_id)}"}
        h_own = {"Authorization": f"Bearer {create_access_token(owner_id)}"}
        h_mem = {"Authorization": f"Bearer {create_access_token(member_id)}"}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Member (non-owner, non-admin) CANNOT view team or global scope
            assert (await client.get("/api/v1/audit/logs?scope=team", headers=h_mem)).status_code == 403
            assert (await client.get("/api/v1/audit/logs?scope=global", headers=h_mem)).status_code == 403
            assert (await client.get("/api/v1/audit/summary?scope=global", headers=h_own)).status_code == 403

            # 2. Personal scope: member sees own 3 logs AND sees own client_ip
            r_mem_pers = await client.get("/api/v1/audit/logs?scope=personal", headers=h_mem)
            assert r_mem_pers.status_code == 200
            pers_body = r_mem_pers.json()
            assert pers_body["total"] == 3
            assert pers_body["can_view_client_ip"] is True
            assert any(it["client_ip"] == "203.0.113.88" for it in pers_body["items"])

            # 3. Team scope (owner): sees ONLY the 2 team logs (NOT member's personal log!),
            #    and client_ip is STRICTLY masked as None!
            r_team = await client.get(f"/api/v1/audit/logs?scope=team&team_id={team_id}", headers=h_own)
            assert r_team.status_code == 200
            team_body = r_team.json()
            assert team_body["total"] == 2
            assert team_body["can_view_client_ip"] is False
            assert all(it["client_ip"] is None for it in team_body["items"])
            assert all(it["canvas_title"] == "团队分镜画布" for it in team_body["items"])

            # Team owner detail view also masks client_ip and includes sibling related_logs via run_id
            vid_id = h_team_vid.audit_id
            r_team_det = await client.get(f"/api/v1/audit/logs/{vid_id}?scope=team&team_id={team_id}", headers=h_own)
            assert r_team_det.status_code == 200
            det = r_team_det.json()
            assert det["client_ip"] is None
            assert det["vendor_task_id"] == "cgt-20261212-team001"
            assert det["parent_vendor_task_id"] == "cgt-20261212-draft000"
            assert det["folder_name"] == "商业短片项目"
            assert len(det["related_logs"]) == 1
            assert det["related_logs"][0]["vendor_request_id"] == "resp_ds_team_999"

            # Team owner CANNOT access member's personal log detail -> 403
            r_forbidden_det = await client.get(
                f"/api/v1/audit/logs/{h_priv.audit_id}?scope=team&team_id={team_id}", headers=h_own
            )
            assert r_forbidden_det.status_code == 403

            # Team owner CSV export MUST omit client_ip & neutralize formula injection
            r_team_csv = await client.get(f"/api/v1/audit/export?scope=team&team_id={team_id}", headers=h_own)
            assert r_team_csv.status_code == 200
            csv_text = r_team_csv.content.decode("utf-8-sig")
            assert "198.51.100.22" not in csv_text
            rows_csv = list(csv.reader(io.StringIO(csv_text)))
            assert any(cell.startswith("'=HYPERLINK") for row in rows_csv[1:] for cell in row)

            # 4. Global scope (admin): sees all 3 logs, sees client_ip, can search by vendor_task_id & client_ip
            r_glob_all = await client.get("/api/v1/audit/logs?scope=global", headers=h_adm)
            assert r_glob_all.status_code == 200
            assert r_glob_all.json()["total"] == 3
            assert r_glob_all.json()["can_view_client_ip"] is True

            r_by_tid = await client.get("/api/v1/audit/logs?scope=global&q=cgt-20261212-team001", headers=h_adm)
            assert r_by_tid.status_code == 200
            assert r_by_tid.json()["total"] == 1
            assert r_by_tid.json()["items"][0]["client_ip"] == "198.51.100.22"

            r_by_ip = await client.get("/api/v1/audit/logs?scope=global&client_ip=203.0.113.88", headers=h_adm)
            assert r_by_ip.status_code == 200
            assert r_by_ip.json()["total"] == 1
            assert r_by_ip.json()["items"][0]["vendor_request_id"] == "req_private_img_1"

            # Summary & filters endpoint checks
            r_sum = await client.get("/api/v1/audit/summary?scope=global", headers=h_adm)
            assert r_sum.status_code == 200
            sum_body = r_sum.json()
            assert sum_body["kpi"]["total_calls"] == 3
            assert sum_body["kpi"]["video_count"] == 1
            assert sum_body["kpi"]["image_count"] == 2
            assert sum_body["kpi"]["total_cost_cny"] > 7.5
            assert len(sum_body["daily_trend"]) >= 1
            assert len(sum_body["rankings"]["by_model"]) == 3

            r_flt = await client.get(f"/api/v1/audit/filters?scope=team&team_id={team_id}", headers=h_own)
            assert r_flt.status_code == 200
            flt_canvases = r_flt.json()["canvases"]
            assert any(c["id"] == cvs_team_id and c.get("folder_id") == folder.id for c in flt_canvases)
    finally:
        set_audit_session_factory(None)
        await engine.dispose()


def test_alembic_0005_upgrade_promotes_admin_and_creates_audit_table(tmp_path, monkeypatch) -> None:
    from alembic.config import Config

    from alembic import command

    db_file = tmp_path / "alembic_0005.db"
    url = f"sqlite:///{db_file}"
    async_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", async_url)
    get_settings.cache_clear()
    sync_engine = create_engine(url)
    # Create minimal pre-0005 schema with an existing 'admin' user and 'alice'
    with sync_engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE users ("
                "id VARCHAR(64) PRIMARY KEY, username VARCHAR(64) UNIQUE NOT NULL, "
                "nickname VARCHAR(100) NOT NULL, password_hash VARCHAR(255) NOT NULL, "
                "is_active BOOLEAN NOT NULL DEFAULT 1)"
            )
        )
        conn.execute(text("CREATE TABLE teams (id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE canvas_folders (id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE canvases (id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(
            text(
                "INSERT INTO users (id, username, nickname, password_hash) "
                "VALUES ('usr_1', 'admin', 'Admin', 'x'), ('usr_2', 'alice', 'Alice', 'x')"
            )
        )
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('0004_asset_object_key_indexes')"))
    sync_engine.dispose()

    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)

    try:
        command.upgrade(cfg, "0005_usage_audit_logs")

        check_engine = create_engine(url)
        try:
            insp = inspect(check_engine)
            assert "usage_audit_logs" in insp.get_table_names()
            user_cols = {c["name"] for c in insp.get_columns("users")}
            assert "is_admin" in user_cols
            with check_engine.connect() as conn:
                rows = dict(conn.execute(text("SELECT username, is_admin FROM users")).fetchall())
                assert bool(rows["admin"]) is True
                assert bool(rows["alice"]) is False
        finally:
            check_engine.dispose()

        # Verify clean downgrade
        command.downgrade(cfg, "0004_asset_object_key_indexes")
        check_engine2 = create_engine(url)
        try:
            insp2 = inspect(check_engine2)
            assert "usage_audit_logs" not in insp2.get_table_names()
        finally:
            check_engine2.dispose()
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_default_admin_bootstrap_and_mandatory_password_change_gate(tmp_path) -> None:
    from app.core.database import ensure_default_admin_user

    db_file = tmp_path / "bootstrap_admin.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(auth_route.router, prefix="/api/v1")
    app.include_router(audit_route.router, prefix="/api/v1")

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        # 1. Fresh empty DB: seeds admin/admin with is_admin=True, must_change_password=True
        created = await ensure_default_admin_user(factory)
        assert created is True
        # Second call is a no-op
        assert await ensure_default_admin_user(factory) is False

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 2. Login with default admin/admin succeeds and flags must_change_password=True
            r_login = await client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": "admin"},
            )
            assert r_login.status_code == 200
            body = r_login.json()
            assert body["user"]["is_admin"] is True
            assert body["user"]["must_change_password"] is True
            headers = {"Authorization": f"Bearer {body['access_token']}"}

            # 3. /auth/me works so frontend can hydrate must_change_password=True
            r_me = await client.get("/api/v1/auth/me", headers=headers)
            assert r_me.status_code == 200
            assert r_me.json()["must_change_password"] is True

            # 4. Business & audit APIs are hard-blocked with 403 PASSWORD_CHANGE_REQUIRED!
            r_blocked = await client.get("/api/v1/audit/logs?scope=global", headers=headers)
            assert r_blocked.status_code == 403
            assert r_blocked.headers.get("x-lumen-error-code") == "PASSWORD_CHANGE_REQUIRED"

            # 5. Changing password clears must_change_password and unlocks all endpoints
            r_ch = await client.post(
                "/api/v1/auth/change-password",
                headers=headers,
                json={"current_password": "admin", "new_password": "StrongAdminPassword2026"},
            )
            assert r_ch.status_code == 200
            ch_body = r_ch.json()
            assert ch_body["user"]["must_change_password"] is False
            new_headers = {"Authorization": f"Bearer {ch_body['access_token']}"}

            r_unlocked = await client.get("/api/v1/audit/logs?scope=global", headers=new_headers)
            assert r_unlocked.status_code == 200

            # 6. Existing admin account password is NEVER overwritten by ensure_default_admin_user
            assert await ensure_default_admin_user(factory) is False
            r_old_pw = await client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": "admin"},
            )
            assert r_old_pw.status_code == 401
    finally:
        await engine.dispose()


def test_pricing_accuracy_edge_cases() -> None:
    # 1. Negative caller duration_sec is sanitized (never negative cost or negative duration)
    r_neg_hw = calculate_actual_cost_cny(
        category="video",
        provider="dashscope",
        model_id="happywan",
        usage={},
        params={"resolution": "720p", "duration": 5},
        duration_sec=-12.5,
    )
    assert r_neg_hw.cost_cny >= 0.0
    assert r_neg_hw.duration_sec is None
    assert r_neg_hw.cost_basis == "estimated"

    r_neg_asr = calculate_actual_cost_cny(
        category="asr",
        provider="volcengine",
        model_id="sauc-2.0",
        usage={},
        duration_sec=-5.0,
    )
    assert r_neg_asr.cost_cny == 0.0
    assert r_neg_asr.cost_basis == "zero"
    assert r_neg_asr.duration_sec is None

    # 2. HappyWan: reads video_duration, honors params.draft when SR missing, and marks caller fallback as estimated
    r_hw_vd = calculate_actual_cost_cny(
        category="video",
        provider="dashscope",
        model_id="happywan",
        usage={"video_duration": 10},
        params={"draft": True},
        status="failed",
    )
    assert r_hw_vd.cost_basis == "exact_usage"
    assert r_hw_vd.duration_sec == 10.0
    assert r_hw_vd.cost_cny == pytest.approx(3.0, rel=1e-4)  # 10s * 0.30 (480p draft)

    r_hw_fallback = calculate_actual_cost_cny(
        category="video",
        provider="dashscope",
        model_id="happywan",
        usage={},
        params={"resolution": "720p"},
        duration_sec=6.0,
    )
    assert r_hw_fallback.cost_basis == "estimated"
    assert r_hw_fallback.cost_cny == pytest.approx(3.6, rel=1e-4)

    # 3. Seed Audio 1.5 prefers final_duration_ms over duration_ms, ignores stale dubbing_config on generate,
    #    marks caller fallback as estimated, and separates Seed Audio 1.0 & DeepSeek TTS rates
    r_sa15 = calculate_actual_cost_cny(
        category="audio",
        provider="volcengine",
        model_id="doubao-seed-audio-1-5-261128",
        usage={"duration_ms": 60_000, "final_duration_ms": 24_000},
        params={"audio_task_type": "generate", "dubbing_config": {"target_language": "en"}},
    )
    assert r_sa15.cost_basis == "exact_usage"
    assert r_sa15.duration_sec == 24.0
    assert r_sa15.cost_cny == pytest.approx(0.4, rel=1e-4)  # 24/60 * 1.00 (NOT 1.50 dubbing!)

    r_sa15_dub = calculate_actual_cost_cny(
        category="audio",
        provider="volcengine",
        model_id="seed-audio-1.5",
        usage={"final_duration_ms": 30_000},
        params={"audio_task_type": "dubbing"},
    )
    assert r_sa15_dub.cost_cny == pytest.approx(0.75, rel=1e-4)

    r_sa15_est = calculate_actual_cost_cny(
        category="audio",
        provider="volcengine",
        model_id="seed-audio-1.5",
        usage={},
        params={"audio_task_type": "generate"},
        duration_sec=30.0,
    )
    assert r_sa15_est.cost_basis == "estimated"

    r_sa10 = calculate_actual_cost_cny(
        category="audio",
        provider="volcengine",
        model_id="seed-audio-1.0",
        usage={"duration_ms": 30_000},
    )
    assert r_sa10.cost_basis == "exact_usage"
    assert r_sa10.cost_cny == pytest.approx(0.08, rel=1e-4)  # NOT 0.50 (Seed Audio 1.5 rate)

    r_ds_tts = calculate_actual_cost_cny(
        category="audio",
        provider="deepseek",
        model_id="deepseek-tts",
        usage={"duration_sec": 30.0},
    )
    assert r_ds_tts.cost_basis == "exact_usage"
    assert r_ds_tts.cost_cny == pytest.approx(0.08, rel=1e-4)

    # 4. Seedream 5.5 4K pixel dimensions & failed zero-image guard
    for size_4k in ("2880x2880", "3264x2448", "3504x2336", "2560x3200", "4368x1872"):
        r_4k = calculate_actual_cost_cny(
            category="image",
            provider="volcengine",
            model_id="doubao-seedream-5-5-261028",
            usage={"generated_images": 1},
            params={"size": size_4k},
        )
        assert r_4k.pricing_detail["resolution_4k"] is True
        assert r_4k.cost_cny == pytest.approx(0.35, rel=1e-4)

    r_2k = calculate_actual_cost_cny(
        category="image",
        provider="volcengine",
        model_id="doubao-seedream-5-5-261028",
        usage={"generated_images": 1},
        params={"size": "2816x1584"},
    )
    assert r_2k.pricing_detail["resolution_4k"] is False
    assert r_2k.cost_cny == pytest.approx(0.28, rel=1e-4)

    r_img_fail_zero = calculate_actual_cost_cny(
        category="image",
        provider="volcengine",
        model_id="doubao-seedream-5-5-261028",
        usage={"generated_images": 0, "total_tokens": 2048},
        status="failed",
    )
    assert r_img_fail_zero.cost_cny == 0.0
    assert r_img_fail_zero.cost_basis == "zero"
    assert r_img_fail_zero.media_count == 0

    # 5. Seedance string-bool video_input="false" & Seedance 1.5 pricing tier
    r_sd_str_false = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-2-5-260628",
        usage={"completion_tokens": 100_000},
        params={"video_input": "false"},
    )
    assert r_sd_str_false.pricing_detail["has_video_input"] is False
    assert r_sd_str_false.cost_cny == pytest.approx(7.0, rel=1e-4)  # 70/1M, NOT 42/1M

    r_sd_15 = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-1-5-pro-251215",
        usage={"completion_tokens": 100_000},
        params={"generate_audio": True},
    )
    assert r_sd_15.pricing_detail["model_tier"] == "1.5"
    assert r_sd_15.cost_cny == pytest.approx(1.6, rel=1e-4)  # 16/1M, NOT 70/1M

    r_sd_15_silent = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-1-5-pro-251215",
        usage={"completion_tokens": 100_000},
        params={"generate_audio": False},
    )
    assert r_sd_15_silent.cost_cny == pytest.approx(0.8, rel=1e-4)

    # 6. External OpenAI LLM is NOT billed with Volcengine Doubao exact rates
    r_oai = calculate_actual_cost_cny(
        category="text_gen",
        provider="openai",
        model_id="gpt-4o",
        usage={"prompt_tokens": 10_000, "completion_tokens": 2_000},
    )
    assert r_oai.cost_basis == "unknown"
    assert r_oai.cost_cny == 0.0
    assert r_oai.input_tokens == 10_000
    assert r_oai.output_tokens == 2_000


@pytest.mark.asyncio
async def test_empty_db_only_admin_bootstrap_and_cli_revoke_guard(tmp_path, monkeypatch) -> None:
    from app import cli as cli_mod
    from app.core.database import ensure_default_admin_user

    # Case A: Non-empty DB with only a normal user -> does NOT create admin/admin
    db_a = tmp_path / "non_empty_no_admin.db"
    engine_a = create_async_engine(f"sqlite+aiosqlite:///{db_a}")
    async with engine_a.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory_a = async_sessionmaker(engine_a, expire_on_commit=False)
    try:
        async with factory_a() as db:
            db.add(User(username="bob", nickname="Bob", password_hash=hash_password("pass1234"), is_admin=False))
            await db.commit()
        assert await ensure_default_admin_user(factory_a) is False
        async with factory_a() as db:
            users = (await db.execute(text("SELECT username, is_admin FROM users"))).fetchall()
            assert users == [("bob", 0)]
    finally:
        await engine_a.dispose()

    # Case B: Non-empty DB with a revoked 'admin' user -> does NOT re-promote 'admin'
    db_b = tmp_path / "revoked_admin.db"
    engine_b = create_async_engine(f"sqlite+aiosqlite:///{db_b}")
    async with engine_b.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory_b = async_sessionmaker(engine_b, expire_on_commit=False)
    try:
        async with factory_b() as db:
            db.add(
                User(
                    username="admin",
                    nickname="Admin",
                    password_hash=hash_password("custompass"),
                    is_admin=False,
                )
            )
            await db.commit()
        assert await ensure_default_admin_user(factory_b) is False
        async with factory_b() as db:
            row = (await db.execute(text("SELECT is_admin FROM users WHERE username='admin'"))).one()
            assert bool(row[0]) is False
    finally:
        await engine_b.dispose()

    # Case C: CLI refuses to revoke last active superadmin without --force, allows with --force,
    #         and rejects stray args on `admin list`
    db_c = tmp_path / "cli_guard.db"
    engine_c = create_async_engine(f"sqlite+aiosqlite:///{db_c}")
    async with engine_c.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory_c = async_sessionmaker(engine_c, expire_on_commit=False)
    try:
        async with factory_c() as db:
            db.add(
                User(
                    username="rootadmin",
                    nickname="Root",
                    password_hash=hash_password("pass1234"),
                    is_admin=True,
                    is_active=True,
                )
            )
            await db.commit()

        monkeypatch.setattr(cli_mod, "get_session_factory", lambda: factory_c)
        assert await cli_mod._set_admin("rootadmin", False, force=False) == 1
        assert await cli_mod._set_admin("rootadmin", False, force=True) == 0
        assert cli_mod.main(["admin", "list", "unexpected_extra"]) == 2
    finally:
        await engine_c.dispose()


@pytest.mark.asyncio
async def test_password_change_invalidates_old_and_legacy_jwts_across_http_and_sse(tmp_path) -> None:
    db_file = tmp_path / "pw_jwt_inv.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(auth_route.router, prefix="/api/v1")
    app.include_router(events_route.router, prefix="/api/v1")
    app.include_router(notifications_route.router, prefix="/api/v1")

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_reg = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "Carol", "username": "carol", "password": "oldpassword1"},
            )
            assert r_reg.status_code == 201
            old_token = r_reg.json()["access_token"]
            user_id = r_reg.json()["user"]["id"]
            # Legacy pre-deploy token without `pfp` claim
            legacy_token = create_access_token(user_id)

            async with factory() as db:
                cvs = Canvas(user_id=user_id, title="Carol Canvas")
                db.add(cvs)
                await db.commit()
                canvas_id = cvs.id

            # Before password change: both old_token and legacy_token work on /auth/me
            assert (
                await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"})
            ).status_code == 200
            assert (
                await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_token}"})
            ).status_code == 200

            # Change password -> issues fresh JWT and invalidates both old & legacy tokens
            r_ch = await client.post(
                "/api/v1/auth/change-password",
                headers={"Authorization": f"Bearer {old_token}"},
                json={"current_password": "oldpassword1", "new_password": "newpassword2"},
            )
            assert r_ch.status_code == 200
            ch_body = r_ch.json()
            new_token = ch_body["access_token"]
            # Internal `_password_changed_at` MUST NOT leak in serialized preferences
            assert "_password_changed_at" not in ch_body["user"]["preferences"]

            # Old token and legacy token are rejected (401) on HTTP AND SSE endpoints
            assert (
                await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {old_token}"})
            ).status_code == 401
            assert (
                await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_token}"})
            ).status_code == 401
            assert (await client.get(f"/api/v1/canvases/{canvas_id}/events?token={old_token}")).status_code == 401
            assert (await client.get(f"/api/v1/notifications/stream?token={old_token}")).status_code == 401
            assert (await client.get(f"/api/v1/notifications/stream?token={legacy_token}")).status_code == 401

            # New token works and PATCH /auth/preferences preserves internal `_password_changed_at`
            new_headers = {"Authorization": f"Bearer {new_token}"}
            r_pref = await client.patch(
                "/api/v1/auth/preferences",
                headers=new_headers,
                json={"custom_instructions": "keep it crisp"},
            )
            assert r_pref.status_code == 200
            assert "_password_changed_at" not in r_pref.json()["preferences"]
            assert r_pref.json()["preferences"]["custom_instructions"] == "keep it crisp"
            # Legacy token remains rejected even after preferences update
            assert (
                await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_token}"})
            ).status_code == 401

            # Live SSE recheck helper rejects stale pfp and must_change_password=True
            old_payload = decode_access_token_payload(old_token)
            new_payload = decode_access_token_payload(new_token)
            assert (
                await events_route._has_live_canvas_access(_override_db, canvas_id, user_id, token_payload=old_payload)
                is False
            )
            assert (
                await events_route._has_live_canvas_access(_override_db, canvas_id, user_id, token_payload=new_payload)
                is True
            )
            async with factory() as db:
                u = await db.get(User, user_id)
                assert u is not None
                u.must_change_password = True
                await db.commit()
            assert (
                await events_route._has_live_canvas_access(_override_db, canvas_id, user_id, token_payload=new_payload)
                is False
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_audit_scalability_sql_summary_team_space_parity_and_export_headers(tmp_path, monkeypatch) -> None:
    db_file = tmp_path / "audit_sql_summary.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(audit_route.router, prefix="/api/v1")

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        async with factory() as db:
            u_admin = User(
                username="superadm", nickname="Super", password_hash=hash_password("pass1234"), is_admin=True
            )
            u_owner = User(
                username="owner1", nickname="Owner1", password_hash=hash_password("pass1234"), is_admin=False
            )
            db.add_all([u_admin, u_owner])
            await db.flush()
            team = Team(owner_id=u_owner.id, name="AlphaTeam", is_default=True)
            db.add(team)
            await db.flush()
            db.add(TeamMember(team_id=team.id, user_id=u_owner.id, role="owner"))

            # 1. A personal-space row that happens to have team_id set (must be blocked in team detail & related_logs!)
            personal_with_tid = UsageAuditLog(
                status="success",
                user_id=u_owner.id,
                username_snapshot="owner1",
                space_type="personal",
                team_id=team.id,
                team_name_snapshot="AlphaTeam",
                run_id="shared_run_xyz",
                category="image",
                provider="volcengine",
                model_id="doubao-seedream-5-5-261028",
                media_count=1,
                cost_cny=Decimal("0.280000"),
                cost_basis="exact_usage",
                started_at=datetime(2026, 12, 12, 10, 0, tzinfo=UTC),
                latency_ms=800,
            )
            # 2. A team-space row sharing the same run_id + team_id
            team_row = UsageAuditLog(
                status="success",
                user_id=u_owner.id,
                username_snapshot="owner1",
                space_type="team",
                team_id=team.id,
                team_name_snapshot="AlphaTeam",
                run_id="shared_run_xyz",
                category="video",
                provider="volcengine",
                model_id="doubao-seedance-2-5-260628",
                media_count=1,
                duration_sec=5.0,
                cost_cny=Decimal("2.500000"),
                cost_basis="estimated",
                started_at=datetime(2026, 12, 12, 18, 30, tzinfo=UTC),  # 2026-12-13 02:30 UTC+8!
                latency_ms=1200,
                completed_at=datetime(2026, 12, 12, 18, 31, tzinfo=UTC),
            )
            # 3. Cancelled row with deleted canvas snapshot and deleted user snapshot (canvas_id=None, user_id=None)
            deleted_entities_row = UsageAuditLog(
                status="cancelled",
                user_id=None,
                username_snapshot="departed_user",
                space_type="team",
                team_id=team.id,
                team_name_snapshot="AlphaTeam",
                canvas_id=None,
                canvas_title_snapshot="已删除分镜项目",
                category="agent_chat",
                provider="deepseek",
                model_id="deepseek-flash",
                input_tokens=1000,
                cache_read_tokens=500,
                output_tokens=100,
                cost_cny=Decimal("0.050000"),
                cost_basis="exact_usage",
                started_at=datetime(2026, 12, 12, 19, 0, tzinfo=UTC),  # 2026-12-13 03:00 UTC+8!
                latency_ms=400,
            )
            # 4. Failed row
            failed_row = UsageAuditLog(
                status="failed",
                user_id=u_owner.id,
                username_snapshot="owner1",
                space_type="team",
                team_id=team.id,
                team_name_snapshot="AlphaTeam",
                category="audio",
                provider="volcengine",
                model_id="seed-audio-1.5",
                cost_cny=Decimal("0.000000"),
                cost_basis="unknown",
                error_code="worker_crash_orphan",
                started_at=datetime(2026, 12, 12, 10, 0, tzinfo=UTC),  # 2026-12-12 18:00 UTC+8
            )
            db.add_all([personal_with_tid, team_row, deleted_entities_row, failed_row])
            await db.commit()

            admin_tok = create_access_token(u_admin.id, password_hash=u_admin.password_hash)
            owner_tok = create_access_token(u_owner.id, password_hash=u_owner.password_hash)
            pers_log_id = personal_with_tid.id
            team_log_id = team_row.id
            tid = team.id

        h_adm = {"Authorization": f"Bearer {admin_tok}"}
        h_own = {"Authorization": f"Bearer {owner_tok}"}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # P1-3: team detail MUST reject personal row even when team_id matches!
            r_pers_via_team = await client.get(
                f"/api/v1/audit/logs/{pers_log_id}?scope=team&team_id={tid}", headers=h_own
            )
            assert r_pers_via_team.status_code == 403

            # And related_logs on team detail MUST exclude personal sibling with same run_id
            r_team_det = await client.get(f"/api/v1/audit/logs/{team_log_id}?scope=team&team_id={tid}", headers=h_own)
            assert r_team_det.status_code == 200
            assert r_team_det.json()["related_logs"] == []

            # P1-2: /logs rejects page > 10000 with 422
            r_big_page = await client.get("/api/v1/audit/logs?scope=global&page=10001", headers=h_adm)
            assert r_big_page.status_code == 422

            # P1-2 + P2-3: /summary SQL aggregation verifies cancelled_calls, success_rate over success+failed,
            #              UTC+8 daily bucketing, and deleted canvas/user snapshot retention
            r_sum = await client.get(f"/api/v1/audit/summary?scope=team&team_id={tid}", headers=h_own)
            assert r_sum.status_code == 200
            body = r_sum.json()
            kpi = body["kpi"]
            assert kpi["total_calls"] == 3  # excludes personal_with_tid
            assert kpi["success_calls"] == 1
            assert kpi["failed_calls"] == 1
            assert kpi["cancelled_calls"] == 1
            assert kpi["running_calls"] == 0
            # success / (success + failed) = 1 / 2 = 0.5 (not penalized by cancelled call!)
            assert kpi["success_rate"] == pytest.approx(0.5, rel=1e-4)
            assert kpi["exact_cost_cny"] == pytest.approx(0.05, rel=1e-4)
            assert kpi["estimated_cost_cny"] == pytest.approx(2.5, rel=1e-4)
            assert kpi["unknown_cost_calls"] == 1
            assert kpi["last_settled_at"] == "2026-12-12T18:31:00+00:00"
            for endpoint in ("logs", "summary", "export"):
                resp = await client.get(
                    f"/api/v1/audit/{endpoint}?scope=team&team_id={tid}&cost_basis=unknown", headers=h_own
                )
                assert resp.status_code == 200
                if endpoint == "summary":
                    assert resp.json()["kpi"]["total_calls"] == 1
                    assert resp.json()["kpi"]["last_settled_at"] is None
                elif endpoint == "logs":
                    assert [row["error_code"] for row in resp.json()["items"]] == ["worker_crash_orphan"]
                else:
                    rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
                    assert len(rows) == 2 and "worker_crash_orphan" in rows[1]
            pending = await client.get("/api/v1/audit/summary?scope=personal&cost_basis=pending", headers=h_own)
            assert pending.json()["kpi"]["total_calls"] == 0
            assert kpi["total_cost_cny"] == pytest.approx(2.55, rel=1e-4)
            assert kpi["avg_latency_ms"] == 800  # avg(1200, 400)

            trend_dates = [pt["date"] for pt in body["daily_trend"]]
            assert kpi["platform_unsettled"] + kpi["byok_unsettled"] == 1
            assert [day["unsettled_calls"] for day in body["daily_trend"]] == [1, 0]
            models = {item["label"]: item for item in body["rankings"]["by_model"]}
            assert models["seed-audio-1.5"]["unsettled_calls"] == 1
            assert sum(item["unsettled_calls"] for item in models.values()) == 1
            assert trend_dates == ["2026-12-12", "2026-12-13"]

            # Deleted canvas & deleted user snapshots appear in rankings instead of being silently dropped
            by_canvas = body["rankings"]["by_canvas"]
            assert any(c["is_deleted"] and "已删除分镜项目" in c["label"] for c in by_canvas)
            by_user = body["rankings"]["by_user"]
            assert any(u["is_deleted"] and "departed_user" in u["label"] for u in by_user)

            # The same run id is present in a personal record and a team record.
            # Every projection must intersect it with the caller's scope.
            scope = f"scope=team&team_id={tid}&run_id=shared_run_xyz"
            summary = await client.get(f"/api/v1/audit/summary?{scope}", headers=h_own)
            assert summary.json()["kpi"]["total_calls"] == 1
            rows = await client.get(f"/api/v1/audit/logs?{scope}", headers=h_own)
            assert [item["run_id"] for item in rows.json()["items"]] == ["shared_run_xyz"]
            exported = await client.get(f"/api/v1/audit/export?{scope}", headers=h_own)
            table = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
            assert [item["cost_cny"] for item in table] == ["2.500000"]
            exported = await client.get(f"/api/v1/audit/export?scope=team&team_id={tid}", headers=h_own)
            table = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
            assert [item["cost_cny"] for item in table if item["cost_basis"] == "unknown"] == [""]

            # P1-2: /export headers (nosniff + truncation flag)
            r_exp_ok = await client.get("/api/v1/audit/export?scope=global", headers=h_adm)
            assert r_exp_ok.status_code == 200
            assert r_exp_ok.headers.get("x-content-type-options") == "nosniff"
            assert r_exp_ok.headers.get("x-audit-export-truncated") == "false"

            monkeypatch.setattr(audit_route, "_EXPORT_MAX_ROWS", 2)
            r_exp_trunc = await client.get("/api/v1/audit/export?scope=global", headers=h_adm)
            assert r_exp_trunc.status_code == 200
            assert r_exp_trunc.headers.get("x-content-type-options") == "nosniff"
            assert r_exp_trunc.headers.get("x-audit-export-truncated") == "true"
            trunc_rows = list(csv.reader(io.StringIO(r_exp_trunc.content.decode("utf-8-sig"))))
            assert len(trunc_rows) == 3  # 1 header + 2 truncated rows

            async with factory() as db:
                db.add(
                    UsageAuditLog(
                        status="running",
                        user_id=u_owner.id,
                        category="video",
                        model_id="pending",
                        provider="kling",
                        cost_basis="unknown",
                    )
                )
                await db.commit()
            pending = await client.get("/api/v1/audit/summary?scope=personal&cost_basis=pending", headers=h_own)
            assert pending.json()["kpi"]["running_calls"] == 1
            assert pending.json()["kpi"]["unknown_cost_calls"] == 0
            async with factory() as db:
                db.add(
                    UsageAuditLog(
                        status="running",
                        user_id=u_owner.id,
                        category="video",
                        model_id="reopened",
                        provider="kling",
                        cost_basis="exact_usage",
                        cost_cny=1.25,
                    )
                )
                await db.commit()
            pending_export = await client.get("/api/v1/audit/export?scope=personal&cost_basis=pending", headers=h_own)
            table = list(csv.DictReader(io.StringIO(pending_export.content.decode("utf-8-sig"))))
            assert sorted(item["cost_cny"] for item in table) == ["", "1.250000"]
            pending_team = await client.get(
                f"/api/v1/audit/summary?scope=team&team_id={tid}&cost_basis=pending", headers=h_own
            )
            assert pending_team.json()["kpi"]["total_calls"] == 0
    finally:
        await engine.dispose()


def test_production_jwt_secret_validation_and_arq_timeout_default() -> None:
    # Default ARQ job timeout single source of truth
    dev_cfg = Settings(_env_file=None, app_env="development")
    assert dev_cfg.arq_job_timeout_seconds == 2100

    # Non-dev rejects default dev secret, .env.example template secret, and short secrets (<32 chars)
    for bad_secret in (
        "lumen-dev-secret-change-in-production-32bytes",
        "change-this-secret-in-production-at-least-32-chars",
        "short-secret-123",
        "   short-with-padding   ",
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, app_env="production", jwt_secret_key=bad_secret)

    # Valid >=32-char secret passes in production
    prod_cfg = Settings(
        _env_file=None,
        app_env="production",
        jwt_secret_key="a-truly-unique-production-secret-key-with-plenty-of-entropy",
    )
    assert prod_cfg.app_env == "production"


@pytest.mark.asyncio
async def test_sse_token_expiry_and_notification_stream_recheck(tmp_path, monkeypatch) -> None:
    # 1. Pure helper unit checks
    assert is_token_payload_expired({}) is False
    assert is_token_payload_expired({"exp": time.time() + 120}) is False
    assert is_token_payload_expired({"exp": time.time() - 1}) is True
    assert is_token_payload_expired({"exp": "not-a-number"}) is True
    assert is_token_payload_expired({"exp": True}) is True
    assert is_token_payload_expired({"exp": float("nan")}) is True

    # 2. Expired token short-circuits BEFORE opening DB in both events & notifications helpers
    async def _fail_if_db_opened():
        raise AssertionError("DB should not be opened for an expired token")
        yield  # pragma: no cover

    expired_payload = {"sub": "usr_x", "exp": int(time.time()) - 10}
    assert (
        await events_route._has_live_canvas_access(_fail_if_db_opened, "cvs_x", "usr_x", token_payload=expired_payload)
        is False
    )
    assert await notifications_route._is_notification_stream_authorized(
        _fail_if_db_opened, "usr_x", expired_payload, include_unread=True
    ) == (False, None)

    # 3. Live notification stream rechecks auth on keepalive & before emitting payloads
    db_file = tmp_path / "notif_recheck.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(notifications_route.router, prefix="/api/v1")

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        async with factory() as db:
            u = User(
                username="sseuser",
                nickname="SSEUser",
                password_hash=hash_password("initialpass1"),
                is_active=True,
                must_change_password=False,
            )
            db.add(u)
            await db.commit()
            user_id = u.id
            token = create_access_token(user_id, password_hash=u.password_hash)
            payload = decode_access_token_payload(token)

        assert await notifications_route._is_notification_stream_authorized(
            _override_db, user_id, payload, include_unread=True
        ) == (True, 0)

        # Simulate user password change while notification SSE stream is open:
        # stream yields initial sync, then on next event rechecks auth and terminates WITHOUT leaking payload!
        async def _fake_notif_stream(uid: str, *, last_event_id: str = "$"):
            async with factory() as db:
                row = await db.get(User, uid)
                assert row is not None
                row.password_hash = hash_password("rotatedpass2")
                await db.commit()
            yield ("1-0", {"type": "notification.created", "title": "secret-after-revoke"})

        monkeypatch.setattr(notifications_route, "stream_user_notifications", _fake_notif_stream)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_stream = await client.get(f"/api/v1/notifications/stream?token={token}")
            assert r_stream.status_code == 200
            body_text = r_stream.text
            assert "notification.sync" in body_text
            assert "secret-after-revoke" not in body_text

        # Helper also rejects must_change_password=True and is_active=False
        async with factory() as db:
            row = await db.get(User, user_id)
            assert row is not None
            fresh_token = create_access_token(user_id, password_hash=row.password_hash)
            fresh_payload = decode_access_token_payload(fresh_token)
            row.must_change_password = True
            await db.commit()
        assert await notifications_route._is_notification_stream_authorized(
            _override_db, user_id, fresh_payload, include_unread=False
        ) == (False, None)
    finally:
        await engine.dispose()


def test_pricing_round2_guards_and_provider_normalization() -> None:
    # P1-10: Failed non-LLM calls with unrelated usage keys MUST bill 0.0 / zero (never fall through to estimate)
    r_seedance_fail = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-2-5-260628",
        usage={"duration": 5},
        params={"resolution": "1080p", "duration": 5},
        status="failed",
    )
    assert r_seedance_fail.cost_cny == 0.0
    assert r_seedance_fail.cost_basis == "zero"

    r_hw_fail = calculate_actual_cost_cny(
        category="video",
        provider="dashscope",
        model_id="happywan",
        usage={"total_tokens": 10},
        params={"resolution": "720p", "duration": 5},
        duration_sec=5.0,
        status="failed",
    )
    assert r_hw_fail.cost_cny == 0.0
    assert r_hw_fail.cost_basis == "zero"

    r_audio_fail = calculate_actual_cost_cny(
        category="audio",
        provider="volcengine",
        model_id="seed-audio-1.5",
        usage={"total_tokens": 10},
        duration_sec=30.0,
        status="failed",
    )
    assert r_audio_fail.cost_cny == 0.0
    assert r_audio_fail.cost_basis == "zero"

    r_asr_fail = calculate_actual_cost_cny(
        category="asr",
        provider="volcengine",
        model_id="sauc-2.0",
        usage={"count": 1},
        duration_sec=15.0,
        status="failed",
    )
    assert r_asr_fail.cost_cny == 0.0
    assert r_asr_fail.cost_basis == "zero"

    # P2-1: generate_audio=None must NOT be treated as False (no silent discount)
    r_sd15_none = calculate_actual_cost_cny(
        category="video",
        provider="volcengine",
        model_id="doubao-seedance-1-5-pro-251215",
        usage={"completion_tokens": 100_000},
        params={"generate_audio": None},
    )
    assert r_sd15_none.cost_basis == "exact_usage"
    assert r_sd15_none.pricing_detail["rate_cny_per_1m_tokens"] == 16.0
    assert r_sd15_none.cost_cny == pytest.approx(1.6, rel=1e-4)

    est_default, _ = estimate_generation_cost_cny("video", "volcengine:doubao-seedance-2-5-260628", {"duration": 5})
    est_none, _ = estimate_generation_cost_cny(
        "video",
        "volcengine:doubao-seedance-2-5-260628",
        {"duration": 5, "generate_audio": None},
    )
    assert est_none == est_default

    # P2-2: provider="ark" / "doubao" normalizes to volcengine for Seed Audio 1.5 detection (¥1.00/min)
    r_ark_sa15 = calculate_actual_cost_cny(
        category="audio",
        provider="ark",
        model_id="seed-audio-1.5",
        usage={"final_duration_ms": 60_000},
        params={"audio_task_type": "generate"},
    )
    assert r_ark_sa15.cost_basis == "exact_usage"
    assert r_ark_sa15.pricing_detail["model_tier"] == "seed_audio_1_5"
    assert r_ark_sa15.pricing_detail["rate_cny_per_min"] == 1.0
    assert r_ark_sa15.cost_cny == pytest.approx(1.0, rel=1e-4)

    est_ark_sa15, _ = estimate_generation_cost_cny("audio", "ark:seed-audio-1.5", {})
    assert est_ark_sa15 == pytest.approx(0.50, rel=1e-4)

    # P2-3: External OpenAI LLM with empty usage returns 0.0 / unknown (not text_estimate 0.02)
    r_oai_empty = calculate_actual_cost_cny(
        category="text_gen",
        provider="openai",
        model_id="gpt-4o",
        usage={},
        status="success",
    )
    assert r_oai_empty.cost_cny == 0.0
    assert r_oai_empty.cost_basis == "unknown"


@pytest.mark.asyncio
async def test_audit_summary_keeps_deleted_canvases_separate_by_folder(tmp_path) -> None:
    db_file = tmp_path / "audit_deleted_canvases.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(audit_route.router, prefix="/api/v1")

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        async with factory() as db:
            u = User(
                username="folderuser",
                nickname="FolderUser",
                password_hash=hash_password("pass1234"),
                is_admin=False,
            )
            db.add(u)
            await db.flush()
            f_a = CanvasFolder(user_id=u.id, space_type="personal", name="项目A")
            f_b = CanvasFolder(user_id=u.id, space_type="personal", name="项目B")
            db.add_all([f_a, f_b])
            await db.flush()
            live_cvs = Canvas(user_id=u.id, space_type="personal", folder_id=f_a.id, title="存活画布")
            db.add(live_cvs)
            await db.flush()

            now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
            db.add_all(
                [
                    UsageAuditLog(
                        status="success",
                        user_id=u.id,
                        username_snapshot="folderuser",
                        space_type="personal",
                        folder_id=f_a.id,
                        folder_name_snapshot="项目A",
                        canvas_id=None,
                        canvas_title_snapshot="未命名画布",
                        category="image",
                        provider="volcengine",
                        model_id="doubao-seedream-5-5-261028",
                        media_count=1,
                        cost_cny=Decimal("1.000000"),
                        cost_basis="exact_usage",
                        started_at=now,
                    ),
                    UsageAuditLog(
                        status="success",
                        user_id=u.id,
                        username_snapshot="folderuser",
                        space_type="personal",
                        folder_id=f_b.id,
                        folder_name_snapshot="项目B",
                        canvas_id=None,
                        canvas_title_snapshot="未命名画布",
                        category="image",
                        provider="volcengine",
                        model_id="doubao-seedream-5-5-261028",
                        media_count=1,
                        cost_cny=Decimal("2.000000"),
                        cost_basis="exact_usage",
                        started_at=now,
                    ),
                    # Live canvas moved between folders stays grouped into a single row by canvas_id
                    UsageAuditLog(
                        status="success",
                        user_id=u.id,
                        username_snapshot="folderuser",
                        space_type="personal",
                        folder_id=f_a.id,
                        folder_name_snapshot="项目A",
                        canvas_id=live_cvs.id,
                        canvas_title_snapshot="存活画布",
                        category="image",
                        provider="volcengine",
                        model_id="doubao-seedream-5-5-261028",
                        media_count=1,
                        cost_cny=Decimal("0.300000"),
                        cost_basis="exact_usage",
                        started_at=now,
                    ),
                    UsageAuditLog(
                        status="success",
                        user_id=u.id,
                        username_snapshot="folderuser",
                        space_type="personal",
                        folder_id=f_b.id,
                        folder_name_snapshot="项目B",
                        canvas_id=live_cvs.id,
                        canvas_title_snapshot="存活画布",
                        category="image",
                        provider="volcengine",
                        model_id="doubao-seedream-5-5-261028",
                        media_count=1,
                        cost_cny=Decimal("0.400000"),
                        cost_basis="exact_usage",
                        started_at=now,
                    ),
                ]
            )
            await db.commit()
            token = create_access_token(u.id, password_hash=u.password_hash)
            live_id = live_cvs.id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_sum = await client.get(
                "/api/v1/audit/summary?scope=personal",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_sum.status_code == 200
            by_canvas = r_sum.json()["rankings"]["by_canvas"]
            deleted_rows = [c for c in by_canvas if c["is_deleted"]]
            assert len(deleted_rows) == 2
            by_folder = {c["folder_name"]: c["cost_cny"] for c in deleted_rows}
            assert by_folder == {"项目A": pytest.approx(1.0), "项目B": pytest.approx(2.0)}

            live_rows = [c for c in by_canvas if not c["is_deleted"]]
            assert len(live_rows) == 1
            assert live_rows[0]["canvas_id"] == live_id
            assert live_rows[0]["calls"] == 2
            assert live_rows[0]["cost_cny"] == pytest.approx(0.7)
    finally:
        await engine.dispose()


def test_alembic_0005_does_not_repromote_revoked_admin_when_column_exists(tmp_path, monkeypatch) -> None:
    from alembic.config import Config

    from alembic import command

    db_file = tmp_path / "alembic_0005_revoked.db"
    url = f"sqlite:///{db_file}"
    async_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", async_url)
    get_settings.cache_clear()
    sync_engine = create_engine(url)
    with sync_engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE users ("
                "id VARCHAR(64) PRIMARY KEY, username VARCHAR(64) UNIQUE NOT NULL, "
                "nickname VARCHAR(100) NOT NULL, password_hash VARCHAR(255) NOT NULL, "
                "is_active BOOLEAN NOT NULL DEFAULT 1, "
                "is_admin BOOLEAN NOT NULL DEFAULT 0, "
                "must_change_password BOOLEAN NOT NULL DEFAULT 0)"
            )
        )
        conn.execute(text("CREATE TABLE teams (id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE canvas_folders (id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE canvases (id VARCHAR(64) PRIMARY KEY)"))
        conn.execute(
            text(
                "INSERT INTO users (id, username, nickname, password_hash, is_admin) "
                "VALUES ('usr_1', 'admin', 'Admin', 'x', 0)"
            )
        )
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('0004_asset_object_key_indexes')"))
    sync_engine.dispose()

    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)

    try:
        command.upgrade(cfg, "0005_usage_audit_logs")
        check_engine = create_engine(url)
        try:
            with check_engine.connect() as conn:
                is_adm = conn.execute(text("SELECT is_admin FROM users WHERE username = 'admin'")).scalar_one()
                assert bool(is_adm) is False
        finally:
            check_engine.dispose()
    finally:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        get_settings.cache_clear()
