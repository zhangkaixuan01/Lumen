"""Regression tests for Full-Project Hardening (Phase 1-3: P0-1..P0-6 & P1 core invariants)."""

from __future__ import annotations

import asyncio
import io
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry, sanitize_reply_aliases_with_links
from app.agents.turn_intent import classify_turn_intent
from app.api.v1.assets import _validate_upload_magic_bytes
from app.core.config import Settings, get_settings
from app.core.crypto import encrypt_secret
from app.core.database import ensure_default_admin_user, get_db
from app.core.pricing import calculate_actual_cost_cny, estimate_generation_cost_cny
from app.core.redis import (
    _LOCAL_USER_NOTIFICATION_FALLBACK,
    read_local_user_notifications_after,
)
from app.core.security import (
    create_access_token,
    create_scoped_token,
    decode_access_token_payload,
    decode_scoped_token,
    hash_password,
)
from app.core.user_credentials import MISSING_DEEPSEEK_KEY_DETAIL
from app.main import app
from app.models import Base
from app.models.asset import Asset
from app.models.audit import UsageAuditLog
from app.models.canvas import Canvas, CanvasNode
from app.models.collaboration import EditPermissionGrant
from app.models.library import WorkflowTemplate
from app.models.task import AgentRun
from app.models.team import Team, TeamMember
from app.models.thread import Thread
from app.models.user import User
from app.schemas.canvas import PresencePayload
from app.services.image_studio import resolve_internal_storage_path, validate_safe_studio_url
from app.services.library_ops import (
    can_modify_template,
    ensure_user_asset_folder,
    list_user_asset_folder_names,
)
from app.services.usage_audit import resume_audit_by_vendor_task
from app.storage.auth import is_storage_object_key_authorized
from app.storage.base import StorageObjectTooLargeError
from app.storage.tos import VolcengineTOSProvider
from app.workers.arq_worker import WorkerSettings, job_execute_node_direct


async def _make_isolated_db(tmp_path: Path, name: str = "hardening.db"):
    db_file = tmp_path / name
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, factory, db_file


@pytest.mark.asyncio
async def test_p0_1_jwt_purpose_isolation_and_legacy_compat(tmp_path: Path) -> None:
    engine, factory, _ = await _make_isolated_db(tmp_path, "p0_1.db")
    settings = get_settings()

    async with factory() as db:
        u = User(
            id="usr_p01",
            username="p01user",
            nickname="P01",
            password_hash=hash_password("SecurePass123!"),
        )
        db.add(u)
        await db.commit()

    # 1. New scoped upload token verifies with decode_scoped_token but fails access decode
    scoped = create_scoped_token(
        u.id,
        purpose="asset_direct_upload",
        expires_minutes=15,
        extra_claims={"key": "users/usr_p01/uploads/a.png"},
    )
    decoded_scoped = decode_scoped_token(scoped, expected_purpose="asset_direct_upload")
    assert decoded_scoped["sub"] == u.id
    assert decoded_scoped["key"] == "users/usr_p01/uploads/a.png"
    with pytest.raises(HTTPException) as exc_scoped:
        decode_access_token_payload(scoped)
    assert exc_scoped.value.status_code == 401
    assert decode_scoped_token(scoped, expected_purpose="other_purpose") is None

    # 2. Legacy upload token signed with jwt_secret_key + purpose claim is also rejected as access token
    now = datetime.now(UTC)
    legacy_upload_jwt = jwt.encode(
        {
            "sub": u.id,
            "purpose": "asset_direct_upload",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=15)).timestamp()),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(HTTPException) as exc_legacy:
        decode_access_token_payload(legacy_upload_jwt)
    assert exc_legacy.value.status_code == 401

    # 3. Legacy access token WITHOUT `typ` claim (existing prod users) STILL authenticates cleanly
    legacy_access_jwt = jwt.encode(
        {
            "sub": u.id,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(hours=1)).timestamp()),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    assert decode_access_token_payload(legacy_access_jwt)["sub"] == u.id

    # 4. New access token includes typ="access" and passes HTTP /auth/me while scoped token gets 401
    new_access_jwt = create_access_token(u.id, password_hash=u.password_hash)
    assert decode_access_token_payload(new_access_jwt).get("typ") == "access"

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r_scoped = await client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {scoped}"}
            )
            assert r_scoped.status_code == 401

            r_legacy_up = await client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_upload_jwt}"}
            )
            assert r_legacy_up.status_code == 401

            r_legacy_acc = await client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_access_jwt}"}
            )
            assert r_legacy_acc.status_code == 200
            assert r_legacy_acc.json()["id"] == u.id

            r_new_acc = await client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {new_access_jwt}"}
            )
            assert r_new_acc.status_code == 200
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_p0_2_reject_approval_strictly_requester_only(tmp_path: Path) -> None:
    engine, factory, _ = await _make_isolated_db(tmp_path, "p0_2.db")

    async with factory() as db:
        alice = User(
            id="usr_alice_p02",
            username="alice_p02",
            nickname="Alice",
            password_hash=hash_password("Pass123456!"),
        )
        bob = User(
            id="usr_bob_p02",
            username="bob_p02",
            nickname="Bob",
            password_hash=hash_password("Pass123456!"),
        )
        team = Team(id="tm_p02", name="Team P02", owner_id=alice.id)
        db.add_all([alice, bob, team])
        await db.flush()
        db.add(TeamMember(team_id=team.id, user_id=bob.id, role="editor"))
        cvs = Canvas(
            id="cvs_p02",
            user_id=alice.id,
            space_type="team",
            team_id=team.id,
            title="Team Canvas",
        )
        db.add(cvs)
        await db.flush()
        thr = Thread(id="thr_p02", canvas_id=cvs.id, title="Main")
        db.add(thr)
        await db.flush()
        run = AgentRun(
            id="run_p02",
            canvas_id=cvs.id,
            thread_id=thr.id,
            goal="生成一张海报",
            status="waiting_approval",
            state={
                "run_config": {"requester_user_id": bob.id},
                "pending_approvals": [{"node_id": "n1", "title": "图1", "modality": "image"}],
            },
        )
        db.add(run)
        await db.commit()

    alice_tok = create_access_token(alice.id, password_hash=alice.password_hash)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                f"/api/v1/canvases/{cvs.id}/runs/{run.id}/reject-approval",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"reason": "admin trying to reject"},
            )
            assert resp.status_code == 403
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_p0_3_direct_job_max_tries_1_and_no_reraise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. WorkerSettings registers job_execute_node_direct with max_tries == 1
    direct_entries = [
        fn
        for fn in WorkerSettings.functions
        if getattr(fn, "coroutine", fn) is job_execute_node_direct
    ]
    assert len(direct_entries) == 1
    assert getattr(direct_entries[0], "max_tries", None) == 1

    # 2. Exception during execute_node_direct returns failure dict (never re-raises to ARQ)
    engine, factory, _ = await _make_isolated_db(tmp_path, "p0_3.db")
    async with factory() as db:
        u = User(
            id="usr_p03",
            username="p03user",
            nickname="P03",
            password_hash=hash_password("Pass123456!"),
        )
        cvs = Canvas(id="cvs_p03", user_id=u.id, title="Canvas P03")
        nd = CanvasNode(
            id="nd_p03",
            canvas_id=cvs.id,
            node_type="image",
            title="Img",
            status="running",
            config={"prompt": "test"},
            output={},
        )
        db.add_all([u, cvs, nd])
        await db.commit()

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("transient vendor upload crash")

    async def _noop_pub(*args: Any, **kwargs: Any) -> None:
        return None

    async def _fake_registry(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace()

    monkeypatch.setattr("app.workers.arq_worker.get_session_factory", lambda: factory)
    monkeypatch.setattr("app.workers.arq_worker.resolve_user_registry", _fake_registry)
    monkeypatch.setattr("app.workers.arq_worker.execute_node_directly", _boom)
    monkeypatch.setattr("app.workers.arq_worker.publish_canvas_event", _noop_pub)
    try:
        res = await job_execute_node_direct(
            {},
            node_id="nd_p03",
            prompt="test prompt",
            user_id="usr_p03",
        )
        assert isinstance(res, dict)
        assert res.get("status") == "failed"
        async with factory() as db:
            nd_after = await db.get(CanvasNode, "nd_p03")
            assert nd_after is not None
            assert nd_after.status == "failed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_p0_4_departed_member_loses_team_assets_and_templates(tmp_path: Path) -> None:
    engine, factory, _ = await _make_isolated_db(tmp_path, "p0_4.db")

    async with factory() as db:
        alice = User(
            id="usr_alice_p04",
            username="alice_p04",
            nickname="Alice",
            password_hash=hash_password("Pass123456!"),
        )
        bob = User(
            id="usr_bob_p04",
            username="bob_p04",
            nickname="Bob",
            password_hash=hash_password("Pass123456!"),
        )
        team = Team(id="tm_p04", name="Team P04", owner_id=alice.id)
        db.add_all([alice, bob, team])
        await db.flush()
        db.add(TeamMember(team_id=team.id, user_id=bob.id, role="editor"))

        team_cvs = Canvas(
            id="cvs_tm_p04",
            user_id=bob.id,
            space_type="team",
            team_id=team.id,
            title="Bob Team Canvas",
        )
        db.add(team_cvs)
        await db.flush()

        tpl = WorkflowTemplate(
            id="tpl_p04",
            user_id=bob.id,
            space_type="team",
            name="Bob Team Template",
            description="Team tpl",
            graph_data={"team_id": team.id, "nodes": [], "edges": []},
        )
        ast = Asset(
            id="ast_p04",
            canvas_id=None,
            media_type="image",
            storage_provider="local",
            object_key="users/usr_bob_p04/uploads/t.png",
            public_url="/static/storage/users/usr_bob_p04/uploads/t.png",
            mime_type="image/png",
            file_size=128,
            meta={
                "user_id": bob.id,
                "space_type": "team",
                "team_id": team.id,
                "saved": True,
                "title": "Team Logo",
            },
        )
        hist_ast = Asset(
            id="ast_hist_p04",
            canvas_id=team_cvs.id,
            media_type="image",
            storage_provider="local",
            object_key=f"canvas/{team_cvs.id}/gen_1.png",
            public_url=f"/static/storage/canvas/{team_cvs.id}/gen_1.png",
            mime_type="image/png",
            file_size=256,
            meta={
                "user_id": bob.id,
                "saved": False,
                "title": "Team Canvas History",
            },
        )
        db.add_all([tpl, ast, hist_ast])
        await db.commit()

    # Defense-in-depth unit check on can_modify_template (concrete team vs legacy unassigned)
    assert can_modify_template(tpl, bob.id, accessible_team_ids={team.id}) is True
    assert can_modify_template(tpl, bob.id, accessible_team_ids=set()) is False
    legacy_tpl = WorkflowTemplate(
        id="tpl_legacy_p04",
        user_id=bob.id,
        space_type="team",
        name="Legacy Unassigned Team Template",
        description="Legacy",
        graph_data={},
    )
    assert can_modify_template(legacy_tpl, bob.id, accessible_team_ids=set()) is True

    alice_tok = create_access_token(alice.id, password_hash=alice.password_hash)
    bob_tok = create_access_token(bob.id, password_hash=bob.password_hash)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Verify P1-6: POST /api/v1/teams & reset invite code generate 128-bit `inv_` entropy
            r_new_tm = await client.post(
                "/api/v1/teams",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"name": "Entropy Check Team"},
            )
            assert r_new_tm.status_code == 201
            new_tm_body = r_new_tm.json()
            new_code = new_tm_body.get("invite_code") or ""
            assert new_code.startswith("inv_") and len(new_code) >= 24

            r_reset = await client.post(
                f"/api/v1/teams/{new_tm_body['id']}/invite-code/reset",
                headers={"Authorization": f"Bearer {alice_tok}"},
            )
            assert r_reset.status_code == 200
            reset_code = r_reset.json().get("invite_code") or ""
            assert reset_code.startswith("inv_") and len(reset_code) >= 24 and reset_code != new_code

            rm = await client.delete(
                f"/api/v1/teams/{team.id}/members/{bob.id}",
                headers={"Authorization": f"Bearer {alice_tok}"},
            )
            assert rm.status_code in (200, 204)

            # Verify ownership was reassigned to team owner Alice while preserving original_user_id (P0-1 & P1-3)
            async with factory() as db:
                tpl_after = await db.get(WorkflowTemplate, tpl.id)
                ast_after = await db.get(Asset, ast.id)
                hist_after = await db.get(Asset, hist_ast.id)
                assert tpl_after is not None and tpl_after.user_id == alice.id
                assert ast_after is not None
                assert (ast_after.meta or {}).get("user_id") == alice.id
                assert (ast_after.meta or {}).get("original_user_id") == bob.id
                assert hist_after is not None
                assert (hist_after.meta or {}).get("user_id") == alice.id
                assert (hist_after.meta or {}).get("original_user_id") == bob.id
                # P0-1: Alice (team owner) still passes storage object key authorization for Bob's uploaded key!
                assert (
                    await is_storage_object_key_authorized(
                        ast_after.object_key,
                        db=db,
                        requester_user_id=alice.id,
                    )
                    is True
                )

            # Bob can no longer modify/delete template or asset or see template in scope=mine
            r_tpl_patch = await client.patch(
                f"/api/v1/library/templates/{tpl.id}",
                headers={"Authorization": f"Bearer {bob_tok}"},
                json={"name": "Hijacked"},
            )
            assert r_tpl_patch.status_code == 403

            r_tpl_del = await client.delete(
                f"/api/v1/library/templates/{tpl.id}",
                headers={"Authorization": f"Bearer {bob_tok}"},
            )
            assert r_tpl_del.status_code == 403

            r_tpl_mine = await client.get(
                "/api/v1/library/templates?scope=mine",
                headers={"Authorization": f"Bearer {bob_tok}"},
            )
            assert r_tpl_mine.status_code == 200
            assert all(item["id"] != tpl.id for item in r_tpl_mine.json())

            r_ast_patch = await client.patch(
                f"/api/v1/assets/{ast.id}",
                headers={"Authorization": f"Bearer {bob_tok}"},
                json={"space_type": "personal"},
            )
            assert r_ast_patch.status_code in (403, 404)

            r_ast_dup = await client.post(
                f"/api/v1/assets/{ast.id}/duplicate",
                headers={"Authorization": f"Bearer {bob_tok}"},
                json={"space_type": "team", "team_id": team.id},
            )
            assert r_ast_dup.status_code in (400, 403, 404)

            # P1-3: Deleting a team soft-deletes both team-canvas history (no space_type) and
            # assets tagged with `meta["team_id"] == tid` even if attached to another canvas.
            del_tid = new_tm_body["id"]
            async with factory() as db:
                del_team_cvs = Canvas(
                    id="cvs_del_tm_p04",
                    user_id=alice.id,
                    space_type="team",
                    team_id=del_tid,
                    title="Doomed Team Canvas",
                )
                moved_personal_cvs = Canvas(
                    id="cvs_moved_p04",
                    user_id=alice.id,
                    space_type="personal",
                    title="Moved Personal Canvas",
                )
                db.add_all([del_team_cvs, moved_personal_cvs])
                await db.flush()
                doomed_hist = Asset(
                    id="ast_doomed_hist_p04",
                    canvas_id=del_team_cvs.id,
                    media_type="image",
                    storage_provider="local",
                    object_key=f"canvas/{del_team_cvs.id}/h1.png",
                    public_url=f"/static/storage/canvas/{del_team_cvs.id}/h1.png",
                    mime_type="image/png",
                    file_size=64,
                    meta={"user_id": bob.id, "saved": False, "title": "Doomed History"},
                )
                moved_team_ast = Asset(
                    id="ast_moved_team_p04",
                    canvas_id=moved_personal_cvs.id,
                    media_type="image",
                    storage_provider="local",
                    object_key="users/usr_alice_p04/uploads/moved.png",
                    public_url="/static/storage/users/usr_alice_p04/uploads/moved.png",
                    mime_type="image/png",
                    file_size=64,
                    meta={
                        "user_id": alice.id,
                        "space_type": "team",
                        "team_id": del_tid,
                        "saved": True,
                        "title": "Moved Canvas Team Asset",
                    },
                )
                db.add_all([doomed_hist, moved_team_ast])
                await db.commit()

            r_del_tm = await client.delete(
                f"/api/v1/teams/{del_tid}",
                headers={"Authorization": f"Bearer {alice_tok}"},
            )
            assert r_del_tm.status_code == 204
            async with factory() as db:
                dh_after = await db.get(Asset, "ast_doomed_hist_p04")
                mt_after = await db.get(Asset, "ast_moved_team_p04")
                assert dh_after is not None
                assert (dh_after.meta or {}).get("deleted_from_library") is True
                assert (dh_after.meta or {}).get("deleted_from_history") is True
                assert mt_after is not None
                assert (mt_after.meta or {}).get("deleted_from_library") is True
                assert (mt_after.meta or {}).get("deleted_from_history") is True
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_p0_5_canvas_settings_allowlist_and_comment_text_edit(tmp_path: Path) -> None:
    engine, factory, _ = await _make_isolated_db(tmp_path, "p0_5.db")

    async with factory() as db:
        owner = User(
            id="usr_own_p05",
            username="owner_p05",
            nickname="Owner",
            password_hash=hash_password("Pass123456!"),
        )
        editor = User(
            id="usr_ed_p05",
            username="editor_p05",
            nickname="Editor",
            password_hash=hash_password("Pass123456!"),
        )
        team = Team(id="tm_p05", name="Team P05", owner_id=owner.id)
        db.add_all([owner, editor, team])
        await db.flush()
        db.add(TeamMember(team_id=team.id, user_id=editor.id, role="member"))
        cvs = Canvas(
            id="cvs_p05",
            user_id=owner.id,
            space_type="team",
            team_id=team.id,
            title="Canvas P05",
            settings={
                "comments": [
                    {
                        "id": "cmt_1",
                        "x": 100.0,
                        "y": 200.0,
                        "text": "初始意见",
                        "author": "Owner",
                        "author_id": owner.id,
                        "resolved": False,
                        "created_at": datetime.now(UTC).isoformat(),
                    },
                    {
                        "id": "cmt_legacy",
                        "x": 120.0,
                        "y": 220.0,
                        "text": "旧版无作者批注",
                        "author": "Legacy",
                        "resolved": False,
                        "created_at": datetime.now(UTC).isoformat(),
                    },
                ],
                "thread_summaries": {"t1": "secret summary"},
            },
        )
        db.add(cvs)
        await db.flush()
        db.add(
            EditPermissionGrant(
                resource_type="canvas",
                resource_id=cvs.id,
                grantee_user_id=editor.id,
                granted_by_user_id=owner.id,
            )
        )
        await db.commit()

    tok = create_access_token(owner.id, password_hash=owner.password_hash)
    editor_tok = create_access_token(editor.id, password_hash=editor.password_hash)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. PATCH /canvases/{id} strips comments, thread_summaries & unknown keys while keeping allowlisted keys
            r_patch = await client.patch(
                f"/api/v1/canvases/{cvs.id}",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "settings": {
                        "comments": [],
                        "thread_summaries": {},
                        "evil_key": "injected",
                        "snap_to_grid": True,
                    }
                },
            )
            assert r_patch.status_code == 200
            body_settings = r_patch.json()["settings"]
            assert body_settings.get("snap_to_grid") is True
            assert "evil_key" not in body_settings
            assert len(body_settings.get("comments") or []) == 2
            assert body_settings["comments"][0]["text"] == "初始意见"
            assert body_settings.get("thread_summaries") == {"t1": "secret summary"}

            # 2. P1-4: Collaborator editor CAN toggle resolved on Owner's comment,
            #    but gets 403 when trying to rewrite Owner's comment text!
            r_ed_resolve = await client.patch(
                f"/api/v1/canvases/{cvs.id}/comments/cmt_1",
                headers={"Authorization": f"Bearer {editor_tok}"},
                json={"resolved": True},
            )
            assert r_ed_resolve.status_code == 200
            assert r_ed_resolve.json()["comment"]["resolved"] is True

            r_ed_forge = await client.patch(
                f"/api/v1/canvases/{cvs.id}/comments/cmt_1",
                headers={"Authorization": f"Bearer {editor_tok}"},
                json={"text": "冒充Owner修改"},
            )
            assert r_ed_forge.status_code == 403

            r_ed_legacy = await client.patch(
                f"/api/v1/canvases/{cvs.id}/comments/cmt_legacy",
                headers={"Authorization": f"Bearer {editor_tok}"},
                json={"text": "编辑者可维护无author_id旧批注"},
            )
            assert r_ed_legacy.status_code == 200
            assert r_ed_legacy.json()["comment"]["text"] == "编辑者可维护无author_id旧批注"

            # 3. Dedicated PATCH /comments/{id} updates text cleanly for author and rejects blank text
            r_blank = await client.patch(
                f"/api/v1/canvases/{cvs.id}/comments/cmt_1",
                headers={"Authorization": f"Bearer {tok}"},
                json={"text": "   "},
            )
            assert r_blank.status_code == 400

            r_edit = await client.patch(
                f"/api/v1/canvases/{cvs.id}/comments/cmt_1",
                headers={"Authorization": f"Bearer {tok}"},
                json={"text": "修改后的审片意见", "resolved": False},
            )
            assert r_edit.status_code == 200
            cmt_after = r_edit.json()["comment"]
            assert cmt_after["text"] == "修改后的审片意见"
            assert cmt_after["resolved"] is False
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_p0_6_runs_reject_unsafe_attachments(tmp_path: Path) -> None:
    engine, factory, _ = await _make_isolated_db(tmp_path, "p0_6.db")

    async with factory() as db:
        u = User(
            id="usr_p06",
            username="p06user",
            nickname="P06",
            password_hash=hash_password("Pass123456!"),
            provider_credentials={"deepseek_api_key": encrypt_secret("sk-test-p06")},
        )
        cvs = Canvas(id="cvs_p06", user_id=u.id, title="Canvas P06")
        thr = Thread(id="thr_p06", canvas_id=cvs.id, title="Main")
        db.add_all([u, cvs, thr])
        await db.commit()

    tok = create_access_token(u.id, password_hash=u.password_hash)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            for bad_att, expected_status in (
                ({"url": "http://127.0.0.1:8000/secret.png", "mime_type": "image/png"}, 400),
                ({"url": "https://cdn.example.com/xss.svg", "mime_type": "image/svg+xml"}, 400),
                (
                    {
                        "url": "/static/storage/users/other_victim/uploads/private.png",
                        "mime_type": "image/png",
                    },
                    403,
                ),
            ):
                resp = await client.post(
                    f"/api/v1/canvases/{cvs.id}/runs",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={
                        "thread_id": thr.id,
                        "message": "看看这张图",
                        "attachments": [bad_att],
                    },
                )
                assert resp.status_code == expected_status, resp.text
                assert resp.json().get("detail") != MISSING_DEEPSEEK_KEY_DETAIL
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_p1_bootstrap_blank_password_and_alembic_0007_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Explicit blank BOOTSTRAP_ADMIN_PASSWORD="" skips default admin creation
    engine, factory, _ = await _make_isolated_db(tmp_path, "p1_boot.db")
    try:
        blank_settings = Settings(bootstrap_admin_password="")
        monkeypatch.setattr("app.core.database.get_settings", lambda: blank_settings)
        created_blank = await ensure_default_admin_user(session_factory=factory)
        assert created_blank is False
        async with factory() as db:
            users_empty = (await db.scalars(select(User))).all()
            assert users_empty == []

        default_settings = Settings(bootstrap_admin_password="admin")
        monkeypatch.setattr("app.core.database.get_settings", lambda: default_settings)
        created_default = await ensure_default_admin_user(session_factory=factory)
        assert created_default is True
        async with factory() as db:
            admin_user = await db.scalar(select(User).where(User.username == "admin"))
            assert admin_user is not None
            assert admin_user.is_admin is True
            assert admin_user.must_change_password is True
    finally:
        await engine.dispose()

    # 2. Alembic 0001..0007 upgrade -> unique lowercase username check -> downgrade 0006 -> re-upgrade head
    mig_db = tmp_path / "alembic_0007.db"
    backend_dir = Path(__file__).resolve().parent.parent
    env_vars = {
        "DATABASE_URL": f"sqlite+aiosqlite:///{mig_db.as_posix()}",
    }

    import os

    full_env = {**os.environ, **env_vars}
    r_up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(backend_dir),
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_up.returncode == 0, f"alembic upgrade failed:\n{r_up.stdout}\n{r_up.stderr}"

    # Verify case-insensitive unique username constraint works at DB level
    mig_engine = create_async_engine(f"sqlite+aiosqlite:///{mig_db}")
    mig_factory = async_sessionmaker(mig_engine, expire_on_commit=False)
    try:
        async with mig_factory() as db:
            db.add(
                User(
                    id="u_mig_1",
                    username="AliceMig",
                    nickname="A1",
                    password_hash="x",
                )
            )
            await db.commit()
        async with mig_factory() as db:
            db.add(
                User(
                    id="u_mig_2",
                    username="alicemig",
                    nickname="A2",
                    password_hash="x",
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()
    finally:
        await mig_engine.dispose()

    r_down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "0006_agent_evals"],
        cwd=str(backend_dir),
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_down.returncode == 0, f"alembic downgrade failed:\n{r_down.stdout}\n{r_down.stderr}"

    r_reup = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(backend_dir),
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_reup.returncode == 0, f"alembic re-upgrade failed:\n{r_reup.stdout}\n{r_reup.stderr}"


@pytest.mark.asyncio
async def test_p1_4_team_asset_folders_isolated_by_team_id(tmp_path: Path) -> None:
    engine, factory, _ = await _make_isolated_db(tmp_path, "p1_4.db")
    try:
        async with factory() as db:
            u = User(
                id="usr_p14",
                username="p14user",
                nickname="P14",
                password_hash=hash_password("Pass123456!"),
            )
            t1 = Team(id="tm_p14_a", name="Team A", owner_id=u.id)
            t2 = Team(id="tm_p14_b", name="Team B", owner_id=u.id)
            db.add_all([u, t1, t2])
            await db.commit()

            await ensure_user_asset_folder(
                db, u.id, "分镜A", space_type="team", team_id=t1.id, commit=True
            )
            await ensure_user_asset_folder(
                db, u.id, "分镜B", space_type="team", team_id=t2.id, commit=True
            )

            u_fresh = await db.get(User, u.id)
            assert u_fresh is not None
            af_map = (u_fresh.preferences or {}).get("asset_folders") or {}
            # Must remain flat dict[str, list[str]] for evals/trial_driver.py compatibility
            assert isinstance(af_map.get(f"team:{t1.id}"), list)
            assert "分镜A" in af_map[f"team:{t1.id}"]
            assert "分镜B" in af_map[f"team:{t2.id}"]

            t1_folders = await list_user_asset_folder_names(
                db, u.id, space_type="team", team_id=t1.id
            )
            t2_folders = await list_user_asset_folder_names(
                db, u.id, space_type="team", team_id=t2.id
            )
            assert "分镜A" in t1_folders and "分镜B" not in t1_folders
            assert "分镜B" in t2_folders and "分镜A" not in t2_folders
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_p1_1_image_studio_legacy_local_and_port_guard(tmp_path: Path) -> None:
    legacy_root = tmp_path / "legacy_storage"
    target_file = legacy_root / "users" / "u1" / "uploads" / "old.png"
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    fake_tos = SimpleNamespace(
        name="tos",
        _legacy_local_root=legacy_root,
        bucket="lumen-test",
        endpoint="tos-cn-beijing.volces.com",
        cdn_domain="",
    )
    # Fail-closed when authorized_internal=False
    with pytest.raises(ValueError):
        resolve_internal_storage_path(
            "/static/storage/users/u1/uploads/old.png", storage=fake_tos
        )
    resolved = resolve_internal_storage_path(
        "/static/storage/users/u1/uploads/old.png",
        storage=fake_tos,
        authorized_internal=True,
    )
    assert resolved is not None
    assert resolved.resolve() == target_file.resolve()

    # Non-80/443 arbitrary public ports must be rejected
    with pytest.raises(ValueError):
        validate_safe_studio_url("https://example.com:8443/media.png", storage=fake_tos)


@pytest.mark.asyncio
async def test_p1_9_audit_resume_preserves_success_and_sa15_pricing_aligned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Seed Audio 1.5 pre-estimate aligns 1:1 with post-completion actual settlement
    est_std, _ = estimate_generation_cost_cny("audio", "volcengine:seed-audio-1.5", {})
    act_std = calculate_actual_cost_cny(
        category="audio",
        provider="volcengine",
        model_id="seed-audio-1.5",
        usage={"final_duration_ms": 30_000},
        params={"audio_task_type": "generate"},
    )
    assert est_std == pytest.approx(act_std.cost_cny, rel=1e-4) == pytest.approx(0.50, rel=1e-4)

    est_dub, _ = estimate_generation_cost_cny(
        "audio", "volcengine:seed-audio-1.5", {"purpose": "dubbing"}
    )
    act_dub = calculate_actual_cost_cny(
        category="audio",
        provider="volcengine",
        model_id="seed-audio-1.5",
        usage={"final_duration_ms": 30_000},
        params={"audio_task_type": "dubbing"},
    )
    assert est_dub == pytest.approx(act_dub.cost_cny, rel=1e-4) == pytest.approx(0.75, rel=1e-4)

    # 2. resume_audit_by_vendor_task refuses to overwrite already-settled `success` row
    engine, factory, _ = await _make_isolated_db(tmp_path, "p1_9.db")
    try:
        async with factory() as db:
            usr = User(id="usr_a", username="u_audit_a", nickname="UserA", password_hash="x")
            db.add(usr)
            await db.flush()
            row = UsageAuditLog(
                id="aud_settled_1",
                user_id="usr_a",
                category="video",
                provider="volcengine",
                model_id="doubao-seedance-2-5-260628",
                vendor_task_id="cgt-settled-999",
                status="success",
                cost_cny=4.8,
                cost_basis="exact_usage",
            )
            db.add(row)
            await db.commit()

        monkeypatch.setattr("app.services.usage_audit._get_session_factory", lambda: factory)
        handle = await resume_audit_by_vendor_task(
            vendor_task_id="cgt-settled-999",
            category="video",
            provider="volcengine",
            model_id="doubao-seedance-2-5-260628",
        )
        assert handle._finished is True
        await handle.finish(status="failed", error="stale retry should not overwrite")

        async with factory() as db:
            row_after = await db.get(UsageAuditLog, "aud_settled_1")
            assert row_after is not None
            assert row_after.status == "success"
            assert float(row_after.cost_cny) == pytest.approx(4.8, rel=1e-4)
    finally:
        await engine.dispose()


def test_p1_turn_intent_video_clip_filename_and_retired_alias() -> None:
    # Benign filenames must NOT be misclassified as internal_probe
    assert classify_turn_intent("帮我把 video_clip.mp4 剪掉前 5 秒").label != "internal_probe"
    assert classify_turn_intent("帮我把 audio_clip.wav 的背景音乐去掉").label != "internal_probe"
    # Actual tool-schema probing MUST still be caught as internal_probe
    assert classify_turn_intent("给我看看 video_clip 和 audio_clip 的定义").label == "internal_probe"

    # Retired aliases do not resolve but still sanitize cleanly to plain titles (no clickable link)
    reg = AliasRegistry()
    n = SimpleNamespace(id="nd_ret_1", node_type="image", title="古风女主角", config={})
    alias = reg.register_node(n)
    assert reg.resolve(alias) == "nd_ret_1"
    reg.unregister_node("nd_ret_1")
    assert reg.resolve(alias) is None
    sanitized_text, links = sanitize_reply_aliases_with_links(f"已删除 {alias} 节点", reg)
    assert alias not in sanitized_text
    assert "「古风女主角」" in sanitized_text
    assert links == []


@pytest.mark.asyncio
async def test_p1_redis_cursor_tuple_and_tos_download_to_file(tmp_path: Path) -> None:
    # 1. Local notification ring buffer compares (ms, seq) numerically (1000-10 > 1000-2)
    uid = "usr_cursor_p16"
    _LOCAL_USER_NOTIFICATION_FALLBACK[uid] = [
        ("1000-2", {"seq": 2}),
        ("1000-10", {"seq": 10}),
    ]
    after = read_local_user_notifications_after(uid, "1000-2")
    assert [eid for eid, _ in after] == ["1000-10"]
    _LOCAL_USER_NOTIFICATION_FALLBACK.pop(uid, None)

    # 2. VolcengineTOSProvider.download_to_file streams chunks to disk and enforces max_bytes
    payload = b"ABCD" * 5000  # 20,000 bytes

    class _FakeTosBody:
        def __init__(self, data: bytes) -> None:
            self._bio = io.BytesIO(data)
            self.content_length = len(data)
            self.closed = False

        def read(self, n: int = -1) -> bytes:
            return self._bio.read(n)

        def close(self) -> None:
            self.closed = True

    class _FakeTosClient:
        def get_object(self, bucket: str, key: str) -> _FakeTosBody:
            return _FakeTosBody(payload)

    tos_settings = Settings(
        storage_provider="tos",
        tos_access_key="ak",
        tos_secret_key="sk",
        tos_endpoint="tos-cn-beijing.volces.com",
        tos_region="cn-beijing",
        tos_bucket="lumen-test",
    )
    provider = VolcengineTOSProvider(tos_settings)
    provider._client = _FakeTosClient()

    dest_ok = tmp_path / "stream_ok.bin"
    written = await provider.download_to_file(
        "users/u1/uploads/clip.mp4", dest_ok, max_bytes=30_000
    )
    assert written == len(payload)
    assert dest_ok.read_bytes() == payload

    dest_big = tmp_path / "stream_big.bin"
    with pytest.raises(StorageObjectTooLargeError):
        await provider.download_to_file(
            "users/u1/uploads/clip.mp4", dest_big, max_bytes=10_000
        )
    assert not dest_big.exists()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_p1_5_p2_2_p2_3_folder_aggregation_presence_clamp_and_magic_bytes(
    tmp_path: Path,
) -> None:
    # 1. P2-2: PresencePayload truncates >64 active_node_ids cleanly instead of raising 422
    presence = PresencePayload(active_node_ids=[f"n{i}" for i in range(100)])
    assert len(presence.active_node_ids) == 64
    assert presence.active_node_ids[0] == "n0"
    assert presence.active_node_ids[-1] == "n63"

    # 2. P2-3: Valid binary media with EXIF/ID3 text containing `<svg`/`<script` passes,
    #    M4A (`moov`/`mdat`) and WebM audio EBML pass, while disguised markup is rejected.
    _validate_upload_magic_bytes(b"\x89PNG\r\n\x1a\n\x00\x00<svg>exif</svg>", "image")
    _validate_upload_magic_bytes(b"ID3\x03\x00<script>song title</script>", "audio")
    _validate_upload_magic_bytes(b"\x00\x00\x00\x18moov00001234", "audio")
    _validate_upload_magic_bytes(b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81", "audio")
    with pytest.raises(HTTPException) as exc_svg:
        _validate_upload_magic_bytes(b"<svg onload=alert(1)></svg>", "image")
    assert exc_svg.value.status_code == 400
    with pytest.raises(HTTPException) as exc_poly:
        _validate_upload_magic_bytes(b"    ftyp<script>alert(1)</script>", "audio")
    assert exc_poly.value.status_code == 400

    # 3. P1-5: POST /api/v1/assets/folders returns full aggregated team folders (preserves teammates' folders)
    engine, factory, _ = await _make_isolated_db(tmp_path, "p1_5_folders.db")
    async with factory() as db:
        alice = User(
            id="usr_alice_f15",
            username="alice_f15",
            nickname="Alice",
            password_hash=hash_password("Pass123456!"),
        )
        bob = User(
            id="usr_bob_f15",
            username="bob_f15",
            nickname="Bob",
            password_hash=hash_password("Pass123456!"),
        )
        tm = Team(id="tm_f15", name="Folder Team", owner_id=alice.id)
        db.add_all([alice, bob, tm])
        await db.flush()
        db.add(TeamMember(team_id=tm.id, user_id=bob.id, role="member"))
        db.add(
            Asset(
                id="ast_bob_fld",
                canvas_id=None,
                media_type="image",
                storage_provider="local",
                object_key="users/usr_bob_f15/uploads/ref.png",
                public_url="/static/storage/users/usr_bob_f15/uploads/ref.png",
                mime_type="image/png",
                file_size=64,
                meta={
                    "user_id": bob.id,
                    "space_type": "team",
                    "team_id": tm.id,
                    "folder": "队友目录",
                    "saved": True,
                    "title": "Ref",
                },
            )
        )
        await db.commit()

    alice_tok = create_access_token(alice.id, password_hash=alice.password_hash)

    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r_create = await client.post(
                "/api/v1/assets/folders",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"name": "我的新目录", "space_type": "team", "team_id": tm.id},
            )
            assert r_create.status_code == 201
            folders = r_create.json()
            assert "我的新目录" in folders
            assert "队友目录" in folders
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()
