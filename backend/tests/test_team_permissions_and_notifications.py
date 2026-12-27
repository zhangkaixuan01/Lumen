"""End-to-end tests for Team Membership, Canvas/Folder Edit Permissions, and Notification Inbox."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import get_db, init_db_tables
from app.main import app
from app.models import Base
from app.models.collaboration import UserNotification


@pytest.mark.asyncio
async def test_team_membership_edit_permissions_inheritance_revocation_and_notifications(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published_events: list[tuple[str, dict[str, Any]]] = []

    async def _fake_pub(canvas_id: str, ev: Any) -> str:
        payload = ev.model_dump(mode="json") if hasattr(ev, "model_dump") else dict(ev)
        published_events.append((canvas_id, payload))
        return "1-0"

    async def _fake_stream_id(_cid: str) -> str:
        return "0-0"

    monkeypatch.setattr("app.api.v1.permissions.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", _fake_stream_id)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'collab_full.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:

            async def _reg(
                username: str,
                nickname: str,
                email: str | None = None,
            ) -> tuple[str, dict[str, str]]:
                res = await client.post(
                    "/api/v1/auth/register",
                    json={"username": username, "nickname": nickname, "password": "password123"},
                )
                assert res.status_code == 201
                uid = res.json()["user"]["id"]
                hdr = {"Authorization": f"Bearer {res.json()['access_token']}"}
                if email:
                    prof = await client.patch(
                        "/api/v1/auth/profile",
                        headers=hdr,
                        json={"email": email},
                    )
                    assert prof.status_code == 200
                return uid, hdr

            owner_id, h_owner = await _reg("ownerlin01", "林导", "lin@example.com")
            bob_id, h_bob = await _reg("memberbob01", "美术阿博", "Bob@Example.com")
            carol_id, h_carol = await _reg("membercarol01", "分镜小卡", "carol@example.com")
            outsider_id, h_outsider = await _reg("outsiderx01", "路人甲")
            assert outsider_id

            # More than a page shares a timestamp. Unread and unfiltered keysets remain independent.
            timestamp = datetime.now(UTC)
            async with session_factory() as inbox:
                inbox.add_all(
                    [
                        UserNotification(
                            id=f"ntf_page_{i:03}",
                            recipient_user_id=outsider_id,
                            kind="edit_request",
                            title="归档申请",
                            created_at=timestamp,
                            is_read=i % 3 == 0,
                        )
                        for i in range(80)
                    ]
                )
                await inbox.commit()
            for unread_only in (False, True):
                expected = [f"ntf_page_{i:03}" for i in reversed(range(80)) if not unread_only or i % 3]
                first_page = (
                    await client.get(
                        "/api/v1/notifications",
                        params={"unread_only": unread_only},
                        headers=h_outsider,
                    )
                ).json()
                assert first_page["unread_count"] == 53
                assert len(first_page["items"]) == 40
                second_page = (
                    await client.get(
                        "/api/v1/notifications",
                        params={"unread_only": unread_only, **first_page["next_cursor"]},
                        headers=h_outsider,
                    )
                ).json()
                assert second_page["next_cursor"] is None
                assert [row["id"] for row in first_page["items"] + second_page["items"]] == expected
            assert (await client.get("/api/v1/notifications?before_id=partial", headers=h_outsider)).status_code == 400

            # Owner creates default team + project folder + 2 canvases inside folder + 1 root canvas
            owner_teams = (await client.get("/api/v1/teams", headers=h_owner)).json()
            assert len(owner_teams) == 1
            team = owner_teams[0]
            team_id = team["id"]
            assert team["role"] == "owner"
            assert team["member_count"] == 1
            assert team["invite_code"].startswith("inv_")

            fld = (
                await client.post(
                    "/api/v1/folders",
                    headers=h_owner,
                    json={"name": "深空漫剧S1", "space_type": "team", "team_id": team_id},
                )
            ).json()
            fld_id = fld["id"]
            assert fld["owner_id"] == owner_id
            assert fld["owner_name"] == "林导"
            assert fld["can_edit"] is True
            assert fld["access_role"] == "owner"

            c_ep1 = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "EP01 启航", "folder_id": fld_id, "seed_starter_node": True},
                )
            ).json()
            c_ep2 = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "EP02 星门", "folder_id": fld_id},
                )
            ).json()
            c_root = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "团队公共灵感板", "space_type": "team", "team_id": team_id},
                )
            ).json()
            ep1_id = c_ep1["id"]
            ep2_id = c_ep2["id"]
            root_id = c_root["id"]
            starter_node_id = c_ep1["nodes"][0]["id"]

            # Non-member cannot access team, team folder, or team canvas (404)
            assert (await client.get(f"/api/v1/canvases/{ep1_id}", headers=h_outsider)).status_code == 404
            assert (await client.get(f"/api/v1/folders/{fld_id}", headers=h_outsider)).status_code == 404
            assert (
                await client.get(
                    f"/api/v1/canvases?space_type=team&team_id={team_id}",
                    headers=h_outsider,
                )
            ).status_code == 404

            # 1. Invite Bob by case-insensitive email & Carol joins by invite_code
            not_found_inv = await client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=h_owner,
                json={"identifier": "nobody@example.com"},
            )
            assert not_found_inv.status_code == 404
            assert "未找到该用户名或邮箱对应的用户" in not_found_inv.json()["detail"]

            inv_bob = await client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=h_owner,
                json={"identifier": "bob@example.com"},
            )
            assert inv_bob.status_code == 200
            assert inv_bob.json()["user_id"] == bob_id
            assert inv_bob.json()["role"] == "member"

            # Bob received `team_invited` notification
            bob_notifs = (await client.get("/api/v1/notifications", headers=h_bob)).json()
            assert bob_notifs["unread_count"] == 1
            assert bob_notifs["items"][0]["kind"] == "team_invited"
            assert bob_notifs["items"][0]["payload"]["team_id"] == team_id

            # Owner resets invite code -> old code fails, new code lets Carol join
            old_code = team["invite_code"]
            reset_res = await client.post(
                f"/api/v1/teams/{team_id}/invite-code/reset",
                headers=h_owner,
            )
            assert reset_res.status_code == 200
            new_code = reset_res.json()["invite_code"]
            assert new_code != old_code

            assert (
                await client.post(
                    "/api/v1/teams/join",
                    headers=h_carol,
                    json={"invite_code": old_code},
                )
            ).status_code == 404

            join_carol = await client.post(
                "/api/v1/teams/join",
                headers=h_carol,
                json={"invite_code": f"  {new_code}  "},
            )
            assert join_carol.status_code == 200
            assert join_carol.json()["id"] == team_id
            assert join_carol.json()["role"] == "member"
            assert join_carol.json()["member_count"] == 3

            members_list = (await client.get(f"/api/v1/teams/{team_id}/members", headers=h_bob)).json()
            assert {m["user_id"] for m in members_list} == {owner_id, bob_id, carol_id}

            # Bob sees joined team in GET /teams, sees folders & canvases as read-only viewer
            bob_teams = (await client.get("/api/v1/teams", headers=h_bob)).json()
            joined_entry = next(t for t in bob_teams if t["id"] == team_id)
            assert joined_entry["role"] == "member"
            assert joined_entry["member_count"] == 3

            bob_folders = (
                await client.get(
                    f"/api/v1/folders?space_type=team&team_id={team_id}",
                    headers=h_bob,
                )
            ).json()
            assert len(bob_folders) == 1
            assert bob_folders[0]["can_edit"] is False
            assert bob_folders[0]["access_role"] == "viewer"
            assert bob_folders[0]["owner_name"] == "林导"

            bob_canvases = (
                await client.get(
                    f"/api/v1/canvases?space_type=team&team_id={team_id}&folder_id={fld_id}",
                    headers=h_bob,
                )
            ).json()
            assert {c["id"] for c in bob_canvases} == {ep1_id, ep2_id}
            assert all(c["can_edit"] is False and c["access_role"] == "viewer" for c in bob_canvases)

            # 2. Viewer read-only enforcement (403 on all writes, 200 on GET & runtime-snapshot)
            assert (await client.get(f"/api/v1/canvases/{ep1_id}", headers=h_bob)).status_code == 200
            snap_bob = await client.get(
                f"/api/v1/canvases/{ep1_id}/runtime-snapshot",
                headers=h_bob,
            )
            assert snap_bob.status_code == 200
            assert snap_bob.json()["can_edit"] is False
            assert snap_bob.json()["access_role"] == "viewer"

            assert (
                await client.patch(
                    f"/api/v1/canvases/{ep1_id}",
                    headers=h_bob,
                    json={"title": "越权改标题"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    f"/api/v1/canvases/{ep1_id}/nodes",
                    headers=h_bob,
                    json={"node_type": "text", "title": "越权节点"},
                )
            ).status_code == 403
            assert (
                await client.patch(
                    f"/api/v1/canvases/{ep1_id}/nodes/{starter_node_id}",
                    headers=h_bob,
                    json={"title": "越权改节点"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    f"/api/v1/canvases/{ep1_id}/threads",
                    headers=h_bob,
                    json={"title": "越权新建对话"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    f"/api/v1/nodes/{starter_node_id}/execute-direct",
                    headers=h_bob,
                    json={"prompt": "越权直接生图"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    f"/api/v1/canvases/{ep1_id}/runs",
                    headers=h_bob,
                    json={"message": "越权发起Agent运行"},
                )
            ).status_code == 403
            assert (
                await client.patch(
                    f"/api/v1/folders/{fld_id}",
                    headers=h_bob,
                    json={"settings": {"memories": [{"text": "越权改项目记忆"}]}},
                )
            ).status_code == 403
            # Viewer cannot inject canvas into owner's read-only folder, CAN create own canvas in team root
            assert (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_bob,
                    json={"title": "注入他人文件夹", "folder_id": fld_id},
                )
            ).status_code == 403
            bob_own_root = await client.post(
                "/api/v1/canvases",
                headers=h_bob,
                json={"title": "阿博独立提案", "space_type": "team", "team_id": team_id},
            )
            assert bob_own_root.status_code == 201
            assert bob_own_root.json()["can_edit"] is True
            assert bob_own_root.json()["access_role"] == "owner"

            # 3A. Carol requests canvas-only edit permission on `root_id` -> deduplicated -> approved (`canvas` scope)
            req_c1 = await client.post(
                "/api/v1/permissions/requests",
                headers=h_carol,
                json={"resource_type": "canvas", "resource_id": root_id, "message": "想补充概念草图"},
            )
            assert req_c1.status_code == 200
            req_c1_id = req_c1.json()["id"]

            first_request = (await client.get("/api/v1/notifications", headers=h_owner)).json()["items"][0]
            async with session_factory() as inbox:
                inbox.add_all(
                    [
                        UserNotification(
                            id=f"ntf_other_{i:03}",
                            recipient_user_id=owner_id,
                            kind="edit_request",
                            title="已处理的申请",
                            is_read=True,
                            payload={"request_id": f"other_{i}"},
                        )
                        for i in range(510)
                    ]
                )
                await inbox.commit()
            archive = (await client.get("/api/v1/notifications?limit=200", headers=h_owner)).json()
            assert len(archive["items"]) == 200
            assert archive["next_cursor"] is not None
            assert first_request["id"] not in {n["id"] for n in archive["items"]}

            # Re-submitting while pending updates message in place without duplicating pending rows
            req_c1_dup = await client.post(
                "/api/v1/permissions/requests",
                headers=h_carol,
                json={"resource_type": "canvas", "resource_id": root_id, "message": "补充机甲设定草图"},
            )
            assert req_c1_dup.status_code == 200
            assert req_c1_dup.json()["id"] == req_c1_id
            renewed = (await client.get("/api/v1/notifications", headers=h_owner)).json()["items"][0]
            assert renewed["id"] == first_request["id"]
            assert renewed["body"] == "补充机甲设定草图"

            owner_unread = (await client.get("/api/v1/notifications/unread-count", headers=h_owner)).json()
            assert owner_unread["unread_count"] == 1

            # Collaborators endpoint hides `pending_requests` from non-owners, shows to owner
            collab_as_bob = (
                await client.get(
                    f"/api/v1/permissions/collaborators?resource_type=canvas&resource_id={root_id}",
                    headers=h_bob,
                )
            ).json()
            assert collab_as_bob["pending_requests"] == []

            collab_as_owner = (
                await client.get(
                    f"/api/v1/permissions/collaborators?resource_type=canvas&resource_id={root_id}",
                    headers=h_owner,
                )
            ).json()
            assert len(collab_as_owner["pending_requests"]) == 1
            assert collab_as_owner["pending_requests"][0]["request_id"] == req_c1_id
            assert collab_as_owner["pending_requests"][0]["message"] == "补充机甲设定草图"

            # Approve Carol on `root_id` (canvas scope)
            approve_carol = await client.post(
                f"/api/v1/permissions/requests/{req_c1_id}/resolve",
                headers=h_owner,
                json={"action": "approve", "grant_scope": "canvas"},
            )
            assert approve_carol.status_code == 200
            assert approve_carol.json()["resolved_scope"] == "canvas"
            carol_grant_id = approve_carol.json()["grant_id"]

            # Owner's `edit_request` notification auto-marked read & approved; Carol got `edit_request_approved`
            assert (await client.get("/api/v1/notifications/unread-count", headers=h_owner)).json()["unread_count"] == 0
            carol_notifs = (await client.get("/api/v1/notifications", headers=h_carol)).json()
            assert carol_notifs["unread_count"] == 1
            assert carol_notifs["items"][0]["kind"] == "edit_request_approved"

            # Carol can now edit `root_id`, create nodes, and sees `can_edit=True, access_role="editor"`
            carol_root_view = (await client.get(f"/api/v1/canvases/{root_id}", headers=h_carol)).json()
            assert carol_root_view["can_edit"] is True
            assert carol_root_view["access_role"] == "editor"
            assert (
                await client.post(
                    f"/api/v1/canvases/{root_id}/nodes",
                    headers=h_carol,
                    json={"node_type": "text", "title": "小卡添加的设定卡"},
                )
            ).status_code == 201
            # Still cannot hijack ownership/space (`space_type` requires owner)
            assert (
                await client.patch(
                    f"/api/v1/canvases/{root_id}",
                    headers=h_carol,
                    json={"space_type": "personal"},
                )
            ).status_code == 403

            # 3B. Bob requests on `ep1_id` -> Owner approves with `grant_scope="folder"` -> inherits!
            req_bob = await client.post(
                "/api/v1/permissions/requests",
                headers=h_bob,
                json={"resource_type": "canvas", "resource_id": ep1_id, "message": "申请整季分镜协作权限"},
            )
            assert req_bob.status_code == 200
            req_bob_id = req_bob.json()["id"]

            # Snapshot on `ep1_id` surfaces `pending_request_id` while pending
            snap_pending = (await client.get(f"/api/v1/canvases/{ep1_id}/runtime-snapshot", headers=h_bob)).json()
            assert snap_pending["pending_request_id"] == req_bob_id

            approval_url = f"/api/v1/permissions/requests/{req_bob_id}/resolve"
            authorization = {"action": "approve", "grant_scope": "folder", "expected_folder_id": fld_id}
            missing = await client.post(
                approval_url,
                headers=h_owner,
                json={"action": "approve", "grant_scope": "folder"},
            )
            assert missing.status_code == 409
            moved_folder = (
                await client.post(
                    "/api/v1/folders",
                    headers=h_owner,
                    json={"name": "新项目", "space_type": "team", "team_id": team_id},
                )
            ).json()["id"]
            for target_folder in (moved_folder, None, fld_id):
                moved = await client.patch(
                    f"/api/v1/canvases/{ep1_id}",
                    headers=h_owner,
                    json={"folder_id": target_folder},
                )
                assert moved.status_code == 200
                if target_folder == fld_id:
                    break
                refreshed = (await client.get("/api/v1/notifications", headers=h_owner)).json()["items"][0]
                assert refreshed["payload"]["folder_id"] == fld_id
                assert refreshed["payload"]["folder_changed"]
                assert not refreshed["payload"]["can_grant_folder"]
                stale = await client.post(approval_url, headers=h_owner, json=authorization)
                assert stale.status_code == 409
                assert not (await client.get(f"/api/v1/folders/{moved_folder}", headers=h_bob)).json()["can_edit"]
                pending = (await client.get(f"/api/v1/canvases/{ep1_id}", headers=h_bob)).json()
                assert not pending["can_edit"]
                assert pending["pending_request_id"] == req_bob_id

            # Target deleted while the approval popover was open: no grant and no live actions.
            ephemeral = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "将删除的画布", "folder_id": moved_folder},
                )
            ).json()["id"]
            dismissed = (
                await client.post(
                    "/api/v1/permissions/requests",
                    headers=h_bob,
                    json={"resource_type": "canvas", "resource_id": ephemeral},
                )
            ).json()["id"]
            assert (await client.delete(f"/api/v1/folders/{moved_folder}", headers=h_owner)).status_code == 204
            stale_resolve = await client.post(
                f"/api/v1/permissions/requests/{dismissed}/resolve",
                headers=h_owner,
                json={**authorization, "expected_folder_id": moved_folder},
            )
            assert stale_resolve.status_code == 404
            dismissed_notice = (await client.get("/api/v1/notifications", headers=h_owner)).json()["items"][0]
            assert dismissed_notice["payload"]["request_id"] == dismissed
            assert dismissed_notice["payload"]["request_status"] == "rejected"
            assert dismissed_notice["is_read"]

            approve_bob_folder = await client.post(
                f"/api/v1/permissions/requests/{req_bob_id}/resolve",
                headers=h_owner,
                json=authorization,
            )
            assert approve_bob_folder.status_code == 200
            assert approve_bob_folder.json()["resolved_scope"] == "folder"
            bob_folder_grant_id = approve_bob_folder.json()["grant_id"]
            raced = (await client.post(approval_url, headers=h_owner, json={"action": "reject"})).json()
            assert raced["status"] == "approved"
            assert raced["grant_scope"] == "folder"

            # Both `ep1_id` AND `ep2_id` AND `fld_id` are now editable by Bob!
            for cid in (ep1_id, ep2_id):
                cv = (await client.get(f"/api/v1/canvases/{cid}", headers=h_bob)).json()
                assert cv["can_edit"] is True
                assert cv["access_role"] == "editor"
                assert cv["pending_request_id"] is None

            assert (
                await client.patch(
                    f"/api/v1/canvases/{ep2_id}",
                    headers=h_bob,
                    json={"title": "EP02 星门（阿博精修）"},
                )
            ).status_code == 200
            assert (
                await client.post(
                    f"/api/v1/canvases/{ep2_id}/nodes",
                    headers=h_bob,
                    json={"node_type": "text", "title": "第二集镜头表"},
                )
            ).status_code == 201

            # Collaborators on `ep2_id` marks Bob's grant as `inherited_from_folder=True`
            ep2_collabs = (
                await client.get(
                    f"/api/v1/permissions/collaborators?resource_type=canvas&resource_id={ep2_id}",
                    headers=h_bob,
                )
            ).json()
            assert len(ep2_collabs["editors"]) == 1
            assert ep2_collabs["editors"][0]["user_id"] == bob_id
            assert ep2_collabs["editors"][0]["scope"] == "folder"
            assert ep2_collabs["editors"][0]["inherited_from_folder"] is True

            # Verify SSE `canvas.permission.updated` was broadcast to BOTH `ep1_id` and `ep2_id`
            perm_event_cids = {
                cid
                for cid, ev in published_events
                if ev["type"] == "canvas.permission.updated"
                and ev["data"].get("user_id") == bob_id
                and ev["data"].get("can_edit") is True
            }
            assert {ep1_id, ep2_id}.issubset(perm_event_cids)

            # 4. Owner revokes Carol's canvas grant (`DELETE /permissions/grants/{grant_id}`)
            revoke_carol = await client.delete(
                f"/api/v1/permissions/grants/{carol_grant_id}",
                headers=h_owner,
            )
            assert revoke_carol.status_code == 200
            carol_after_revoke = (await client.get(f"/api/v1/canvases/{root_id}", headers=h_carol)).json()
            assert carol_after_revoke["can_edit"] is False
            assert carol_after_revoke["access_role"] == "viewer"
            assert (
                await client.post(
                    f"/api/v1/canvases/{root_id}/nodes",
                    headers=h_carol,
                    json={"node_type": "text", "title": "撤权后不可写"},
                )
            ).status_code == 403

            carol_notifs_after = (await client.get("/api/v1/notifications", headers=h_carol)).json()
            assert any(n["kind"] == "edit_permission_revoked" for n in carol_notifs_after["items"])

            # Notification mark-read & read-all
            first_nid = carol_notifs_after["items"][0]["id"]
            read_one = await client.post(
                f"/api/v1/notifications/{first_nid}/read",
                headers=h_carol,
            )
            assert read_one.status_code == 200
            assert read_one.json()["unread_count"] == 1

            read_all = await client.post("/api/v1/notifications/read-all", headers=h_carol)
            assert read_all.status_code == 200
            assert read_all.json()["unread_count"] == 0

            # 5. Removing Bob from team cleans up grants & blocks team canvas/folder access (404)
            assert bob_folder_grant_id
            rem_bob = await client.delete(
                f"/api/v1/teams/{team_id}/members/{bob_id}",
                headers=h_owner,
            )
            assert rem_bob.status_code == 200
            assert (await client.get(f"/api/v1/canvases/{ep1_id}", headers=h_bob)).status_code == 404
            assert (await client.get(f"/api/v1/folders/{fld_id}", headers=h_bob)).status_code == 404

            # Even if Bob re-joins via invite code later, his previous folder grant was wiped -> starts as viewer!
            rejoin_bob = await client.post(
                "/api/v1/teams/join",
                headers=h_bob,
                json={"invite_code": new_code},
            )
            assert rejoin_bob.status_code == 200
            ep1_rejoined = (await client.get(f"/api/v1/canvases/{ep1_id}", headers=h_bob)).json()
            assert ep1_rejoined["can_edit"] is False
            assert ep1_rejoined["access_role"] == "viewer"

            # 6. SSE `notification.created` privacy filter: private notifications only reach `recipient_user_id`
            async def _fake_sse_stream(
                _canvas_id: str, *, last_event_id: str = "$"
            ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
                yield (
                    "2-1",
                    {
                        "type": "notification.created",
                        "canvas_id": ep1_id,
                        "data": {
                            "recipient_user_id": owner_id,
                            "kind": "edit_request",
                            "request_id": "epr_secret_owner_only",
                        },
                    },
                )
                yield (
                    "2-2",
                    {
                        "type": "notification.created",
                        "canvas_id": ep1_id,
                        "data": {
                            "recipient_user_id": bob_id,
                            "kind": "edit_request_approved",
                            "request_id": "epr_for_bob",
                        },
                    },
                )

            monkeypatch.setattr("app.api.v1.events.stream_canvas_events", _fake_sse_stream)
            bob_sse = await client.get(f"/api/v1/canvases/{ep1_id}/events", headers=h_bob)
            assert bob_sse.status_code == 200
            assert "epr_secret_owner_only" not in bob_sse.text
            assert "epr_for_bob" in bob_sse.text
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_init_db_tables_backfills_legacy_teams_invite_code_column(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy_teams.db'}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE users ("
                "id VARCHAR(64) PRIMARY KEY, username VARCHAR(64) NOT NULL, "
                "nickname VARCHAR(100) NOT NULL, password_hash VARCHAR(255) NOT NULL, "
                "email VARCHAR(255), phone VARCHAR(32), avatar_url TEXT, "
                "preferences JSON NOT NULL DEFAULT '{}', "
                "provider_credentials JSON NOT NULL DEFAULT '{}', "
                "is_active BOOLEAN NOT NULL DEFAULT 1, "
                "created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE teams ("
                "id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(64) NOT NULL, "
                "name VARCHAR(200) NOT NULL, is_default BOOLEAN NOT NULL DEFAULT 1, "
                "created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO users (id, username, nickname, password_hash) "
                "VALUES ('usr_legacy1', 'legacyu', '老用户', 'x')"
            )
        )
        await conn.execute(
            text("INSERT INTO teams (id, owner_id, name, is_default) VALUES ('tm_legacy1', 'usr_legacy1', '老团队', 1)")
        )

    monkeypatch.setattr("app.core.database.get_engine", lambda: engine)
    await init_db_tables()

    async with engine.begin() as conn:
        cols = {str(r[1]) for r in (await conn.execute(text("PRAGMA table_info(teams)"))).fetchall()}
        assert "invite_code" in cols
        tables = {
            str(r[0])
            for r in (await conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))).fetchall()
        }
        assert {
            "team_members",
            "edit_permission_grants",
            "edit_permission_requests",
            "user_notifications",
        }.issubset(tables)

    await engine.dispose()


@pytest.mark.asyncio
async def test_reject_flow_folder_pending_inheritance_dual_grant_revocation_and_alembic_0003(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published_events: list[tuple[str, dict[str, Any]]] = []

    async def _fake_pub(canvas_id: str, ev: Any) -> str:
        payload = ev.model_dump(mode="json") if hasattr(ev, "model_dump") else dict(ev)
        published_events.append((canvas_id, payload))
        return "1-0"

    async def _fake_stream_id(_cid: str) -> str:
        return "0-0"

    monkeypatch.setattr("app.api.v1.permissions.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", _fake_stream_id)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'edge_cases.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            r_a = await client.post(
                "/api/v1/auth/register",
                json={"username": "leadauthor1", "nickname": "主创A", "password": "password123"},
            )
            r_b = await client.post(
                "/api/v1/auth/register",
                json={"username": "viewerb1", "nickname": "成员B", "password": "password123"},
            )
            uid_b = r_b.json()["user"]["id"]
            h_a = {"Authorization": f"Bearer {r_a.json()['access_token']}"}
            h_b = {"Authorization": f"Bearer {r_b.json()['access_token']}"}

            team_a = (await client.get("/api/v1/teams", headers=h_a)).json()[0]
            await client.post(
                f"/api/v1/teams/{team_a['id']}/members",
                headers=h_a,
                json={"identifier": "viewerb1"},
            )

            fld = (
                await client.post(
                    "/api/v1/folders",
                    headers=h_a,
                    json={"name": "动画番剧组", "space_type": "team", "team_id": team_a["id"]},
                )
            ).json()
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_a,
                    json={"title": "先导PV分镜", "folder_id": fld["id"]},
                )
            ).json()

            # 1. Folder-level pending request surfaces `pending_request_id` on child canvas & snapshot!
            f_req = (
                await client.post(
                    "/api/v1/permissions/requests",
                    headers=h_b,
                    json={
                        "resource_type": "folder",
                        "resource_id": fld["id"],
                        "message": "申请整个番剧文件夹编辑权限",
                    },
                )
            ).json()
            cvs_list_b = (
                await client.get(
                    f"/api/v1/canvases?space_type=team&team_id={team_a['id']}&folder_id={fld['id']}",
                    headers=h_b,
                )
            ).json()
            assert cvs_list_b[0]["pending_request_id"] == f_req["id"]
            snap_b = (await client.get(f"/api/v1/canvases/{cvs['id']}/runtime-snapshot", headers=h_b)).json()
            assert snap_b["pending_request_id"] == f_req["id"]

            # 2. Rejecting the folder request clears `pending_request_id` and notifies B
            rej = await client.post(
                f"/api/v1/permissions/requests/{f_req['id']}/resolve",
                headers=h_a,
                json={"action": "reject"},
            )
            assert rej.status_code == 200
            assert rej.json()["status"] == "rejected"
            cvs_after_rej = (await client.get(f"/api/v1/canvases/{cvs['id']}", headers=h_b)).json()
            assert cvs_after_rej["can_edit"] is False
            assert cvs_after_rej["pending_request_id"] is None
            b_notifs = (await client.get("/api/v1/notifications", headers=h_b)).json()
            assert any(n["kind"] == "edit_request_rejected" for n in b_notifs["items"])

            # 3. Dual grant: grant both folder & canvas, then revoke canvas grant -> still `can_edit=True`!
            g_folder = (
                await client.post(
                    "/api/v1/permissions/grants",
                    headers=h_a,
                    json={"resource_type": "folder", "resource_id": fld["id"], "user_id": uid_b},
                )
            ).json()
            g_canvas = (
                await client.post(
                    "/api/v1/permissions/grants",
                    headers=h_a,
                    json={"resource_type": "canvas", "resource_id": cvs["id"], "user_id": uid_b},
                )
            ).json()
            assert g_folder["grant_id"] != g_canvas["grant_id"]

            published_events.clear()
            await client.delete(f"/api/v1/permissions/grants/{g_canvas['grant_id']}", headers=h_a)
            # Because folder grant still exists, re-evaluated SSE event reports `can_edit=True, access_role="editor"`!
            upd_ev = next(ev for _cid, ev in published_events if ev["type"] == "canvas.permission.updated")
            assert upd_ev["data"]["can_edit"] is True
            assert upd_ev["data"]["access_role"] == "editor"
            assert (await client.get(f"/api/v1/canvases/{cvs['id']}", headers=h_b)).json()["can_edit"] is True
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_ex_member_reassignment_invite_masking_cross_team_assets_move_cleanup_and_managers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import zipfile

    from app.agents.perception import _is_local_object_key_authorized
    from app.core.config import Settings, get_settings
    from app.models.canvas import Canvas, CanvasNode
    from app.models.task import AgentRun, TaskItem
    from app.storage.local import LocalStorageProvider

    published_events: list[tuple[str, dict[str, Any]]] = []

    async def _fake_pub(canvas_id: str, ev: Any) -> str:
        payload = ev.model_dump(mode="json") if hasattr(ev, "model_dump") else dict(ev)
        published_events.append((canvas_id, payload))
        return "1-0"

    async def _fake_stream_id(_cid: str) -> str:
        return "0-0"

    class _DummyRedis:
        async def hset(self, *_a: Any, **_kw: Any) -> int:
            return 1

        async def expire(self, *_a: Any, **_kw: Any) -> bool:
            return True

    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    test_settings = Settings(storage_local_root=str(storage_root), storage_provider="local")
    local_storage = LocalStorageProvider(test_settings)

    monkeypatch.setattr("app.api.v1.permissions.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.api.v1.teams.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.api.v1.canvases.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.api.v1.canvases.get_redis", lambda: _DummyRedis())
    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", _fake_stream_id)
    monkeypatch.setattr("app.api.v1.assets.get_settings", lambda: test_settings)
    monkeypatch.setattr("app.api.v1.assets.get_storage_provider", lambda: local_storage)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit_regressions.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:

            async def _reg(username: str, nickname: str) -> tuple[str, dict[str, str]]:
                res = await client.post(
                    "/api/v1/auth/register",
                    json={"username": username, "nickname": nickname, "password": "password123"},
                )
                assert res.status_code == 201
                return (
                    res.json()["user"]["id"],
                    {"Authorization": f"Bearer {res.json()['access_token']}"},
                )

            owner_id, h_owner = await _reg("auditowner01", "总导演")
            fld_owner_id, h_fld_owner = await _reg("auditfldmgr01", "制片组长")
            bob_id, h_bob = await _reg("auditbob01", "分镜师阿博")
            carol_id, h_carol = await _reg("auditcarol01", "灯光师小卡")
            outsider_id, h_outsider = await _reg("auditoutsider01", "外部团队主理人")
            assert fld_owner_id and get_settings is not None

            # Stripped non-empty name validation on FolderCreate, CanvasCreate, CanvasUpdate
            assert (await client.post("/api/v1/folders", headers=h_owner, json={"name": "   "})).status_code == 422
            assert (await client.post("/api/v1/canvases", headers=h_owner, json={"title": "   "})).status_code == 422

            owner_team = (await client.get("/api/v1/teams", headers=h_owner)).json()[0]
            team_a_id = owner_team["id"]
            invite_code = owner_team["invite_code"]
            assert invite_code and invite_code.startswith("inv_")

            # 1. `invite_code` masked (`None`) for `role == "member"` in POST /teams/join and GET /teams
            for hdr in (h_fld_owner, h_bob, h_carol):
                join_res = await client.post(
                    "/api/v1/teams/join",
                    headers=hdr,
                    json={"invite_code": invite_code},
                )
                assert join_res.status_code == 200
                assert join_res.json()["role"] == "member"
                assert join_res.json()["invite_code"] is None

            bob_teams = (await client.get("/api/v1/teams", headers=h_bob)).json()
            bob_joined_team = next(t for t in bob_teams if t["id"] == team_a_id)
            assert bob_joined_team["role"] == "member"
            assert bob_joined_team["invite_code"] is None
            # Bob's own default team still shows his own invite_code
            bob_own_team = next(t for t in bob_teams if t["owner_id"] == bob_id)
            assert bob_own_team["invite_code"].startswith("inv_")

            # 2. Folder/Team owner managing permissions on sibling canvases in their folder/team
            # Member `fld_owner` creates a team folder inside `team_a`
            fld_f = (
                await client.post(
                    "/api/v1/folders",
                    headers=h_fld_owner,
                    json={"name": "机甲篇专项组", "space_type": "team", "team_id": team_a_id},
                )
            ).json()
            fld_f_id = fld_f["id"]

            # Team Owner (`owner`) sees `can_edit=True, access_role="owner"` on `fld_f` and can grant Bob folder edit!
            fld_as_team_owner = (await client.get(f"/api/v1/folders/{fld_f_id}", headers=h_owner)).json()
            assert fld_as_team_owner["can_edit"] is True
            assert fld_as_team_owner["access_role"] == "owner"

            grant_bob_fld = await client.post(
                "/api/v1/permissions/grants",
                headers=h_owner,
                json={"resource_type": "folder", "resource_id": fld_f_id, "user_id": bob_id},
            )
            assert grant_bob_fld.status_code == 200

            # Bob creates a sibling canvas `cvs_sib` inside `fld_f` and a root canvas `cvs_bob_root` in `team_a`
            cvs_sib = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_bob,
                    json={"title": "阿博第3集分镜", "folder_id": fld_f_id},
                )
            ).json()
            cvs_sib_id = cvs_sib["id"]
            assert (
                await client.patch(
                    f"/api/v1/canvases/{cvs_sib_id}",
                    headers=h_bob,
                    json={"title": "   "},
                )
            ).status_code == 422

            cvs_bob_root = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_bob,
                    json={"title": "阿博独立设定板", "space_type": "team", "team_id": team_a_id},
                )
            ).json()
            cvs_bob_root_id = cvs_bob_root["id"]

            # BOTH Team Owner and Folder Owner get `(can_edit=True, access_role="owner")` on `cvs_sib`!
            for mgr_hdr in (h_owner, h_fld_owner):
                mgr_view = (await client.get(f"/api/v1/canvases/{cvs_sib_id}", headers=mgr_hdr)).json()
                assert mgr_view["can_edit"] is True
                assert mgr_view["access_role"] == "owner"
                # Neither can move Bob's canvas to `personal` space (restricted to creator)
                assert (
                    await client.patch(
                        f"/api/v1/canvases/{cvs_sib_id}",
                        headers=mgr_hdr,
                        json={"space_type": "personal"},
                    )
                ).status_code == 403

            # Carol (viewer) spotlight downgrades to `collab.presence`; editor/owner emits `collab.spotlight`
            published_events.clear()
            await client.post(
                f"/api/v1/canvases/{cvs_sib_id}/presence",
                headers=h_carol,
                json={"x": 10, "y": 20, "zoom": 1.0, "spotlight": True},
            )
            assert any(ev["type"] == "collab.presence" for _, ev in published_events)
            assert not any(ev["type"] == "collab.spotlight" for _, ev in published_events)

            published_events.clear()
            await client.post(
                f"/api/v1/canvases/{cvs_sib_id}/presence",
                headers=h_fld_owner,
                json={"x": 10, "y": 20, "zoom": 1.0, "spotlight": True},
            )
            assert any(ev["type"] == "collab.spotlight" for _, ev in published_events)

            # Carol requests edit permission on `cvs_sib` -> notifies Bob, Folder Owner, AND Team Owner!
            req_carol = await client.post(
                "/api/v1/permissions/requests",
                headers=h_carol,
                json={"resource_type": "canvas", "resource_id": cvs_sib_id, "message": "申请补光调整"},
            )
            assert req_carol.status_code == 200
            req_carol_id = req_carol.json()["id"]

            for mgr_hdr in (h_bob, h_fld_owner, h_owner):
                collabs = (
                    await client.get(
                        f"/api/v1/permissions/collaborators?resource_type=canvas&resource_id={cvs_sib_id}",
                        headers=mgr_hdr,
                    )
                ).json()
                pending = next(r for r in collabs["pending_requests"] if r["request_id"] == req_carol_id)
                assert pending["can_grant_folder"] is (mgr_hdr != h_bob)
                assert pending["folder_id"] == fld_f_id
                n = (await client.get("/api/v1/notifications", headers=mgr_hdr)).json()["items"][0]["payload"]
                assert n["can_grant_folder"] is (mgr_hdr != h_bob)
                assert n["can_resolve"]
                unread = (await client.get("/api/v1/notifications/unread-count", headers=mgr_hdr)).json()[
                    "unread_count"
                ]
                assert unread >= 1

            denied_upgrade = await client.post(
                f"/api/v1/permissions/requests/{req_carol_id}/resolve",
                headers=h_bob,
                json={"action": "approve", "grant_scope": "folder", "expected_folder_id": fld_f_id},
            )
            assert denied_upgrade.status_code == 403
            assert not (await client.get(f"/api/v1/canvases/{cvs_sib_id}", headers=h_carol)).json()["can_edit"]

            # Folder Owner approves Carol's request -> marks ALL managers' request notifications read!
            res_approve = await client.post(
                f"/api/v1/permissions/requests/{req_carol_id}/resolve",
                headers=h_fld_owner,
                json={"action": "approve", "grant_scope": "canvas"},
            )
            assert res_approve.status_code == 200
            carol_sib_grant_id = res_approve.json()["grant_id"]

            for mgr_hdr in (h_bob, h_fld_owner, h_owner):
                notifs = (await client.get("/api/v1/notifications", headers=mgr_hdr)).json()["items"]
                matching = [
                    n for n in notifs if n["kind"] == "edit_request" and n["payload"].get("request_id") == req_carol_id
                ]
                assert len(matching) == 1
                assert matching[0]["is_read"] is True
                assert matching[0]["payload"]["request_status"] == "approved"

            # Seed a `waiting_approval` AgentRun by Carol on a secondary thread of `cvs_sib`
            carol_thread = (
                await client.post(
                    f"/api/v1/canvases/{cvs_sib_id}/threads",
                    headers=h_carol,
                    json={"title": "小卡灯光线程"},
                )
            ).json()
            carol_tid = carol_thread["id"]
            async with session_factory() as sdb:
                stuck_run = AgentRun(
                    canvas_id=cvs_sib_id,
                    thread_id=carol_tid,
                    goal="生成灯光测试",
                    status="waiting_approval",
                    state={"run_config": {"requester_user_id": carol_id}},
                )
                sdb.add(stuck_run)
                await sdb.flush()
                stuck_task = TaskItem(
                    run_id=stuck_run.id,
                    canvas_id=cvs_sib_id,
                    title="渲染测试帧",
                    instruction="生成赛博冷光测试帧",
                    assigned_agent="image_agent",
                    status="pending",
                )
                sdb.add(stuck_task)
                await sdb.commit()
                stuck_run_id = stuck_run.id

            # Peer editor cannot delete foreign active thread -> test on owner's root canvas
            owner_root_cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={
                        "title": "主创公共画布",
                        "space_type": "team",
                        "team_id": team_a_id,
                        "seed_starter_node": True,
                    },
                )
            ).json()
            owner_root_cid = owner_root_cvs["id"]
            owner_node_id = owner_root_cvs["nodes"][0]["id"]
            await client.post(
                "/api/v1/permissions/grants",
                headers=h_owner,
                json={"resource_type": "canvas", "resource_id": owner_root_cid, "user_id": bob_id},
            )
            await client.post(
                "/api/v1/permissions/grants",
                headers=h_owner,
                json={"resource_type": "canvas", "resource_id": owner_root_cid, "user_id": carol_id},
            )
            shared_thread = (
                await client.post(
                    f"/api/v1/canvases/{owner_root_cid}/threads",
                    headers=h_bob,
                    json={"title": "阿博进行中线程"},
                )
            ).json()
            async with session_factory() as sdb:
                bob_active_run = AgentRun(
                    canvas_id=owner_root_cid,
                    thread_id=shared_thread["id"],
                    goal="阿博生图中",
                    status="waiting_approval",
                    state={"run_config": {"requester_user_id": bob_id}},
                )
                sdb.add(bob_active_run)
                await sdb.commit()
                bob_active_run_id = bob_active_run.id

            # Peer editor Carol gets 409 deleting Bob's busy thread; approve remains requester-only (403)
            del_conflict = await client.delete(
                f"/api/v1/canvases/{owner_root_cid}/threads/{shared_thread['id']}",
                headers=h_carol,
            )
            assert del_conflict.status_code == 409
            assert (
                await client.post(
                    f"/api/v1/canvases/{owner_root_cid}/runs/{bob_active_run_id}/approve",
                    headers=h_owner,
                )
            ).status_code == 403
            # Canvas manager (`owner`) CAN stop Bob's stuck `waiting_approval` run!
            stop_by_mgr = await client.post(
                f"/api/v1/canvases/{owner_root_cid}/runs/{bob_active_run_id}/stop",
                headers=h_owner,
            )
            assert stop_by_mgr.status_code == 200
            assert stop_by_mgr.json()["status"] == "cancelled"

            # Team Owner revokes Carol's grant on `cvs_sib` -> auto-cancels Carol's `waiting_approval` run!
            rev_carol = await client.delete(
                f"/api/v1/permissions/grants/{carol_sib_grant_id}",
                headers=h_owner,
            )
            assert rev_carol.status_code == 200
            async with session_factory() as sdb:
                refreshed_run = await sdb.get(AgentRun, stuck_run_id)
                assert refreshed_run is not None and refreshed_run.status == "cancelled"

            # 3. Ex-member losing access to team canvases they created while in the team!
            published_events.clear()
            rem_bob = await client.delete(
                f"/api/v1/teams/{team_a_id}/members/{bob_id}",
                headers=h_owner,
            )
            assert rem_bob.status_code == 200

            # Bob gets 404 on BOTH `cvs_sib` and `cvs_bob_root` that Bob himself created while in `team_a`!
            assert (await client.get(f"/api/v1/canvases/{cvs_sib_id}", headers=h_bob)).status_code == 404
            assert (await client.get(f"/api/v1/canvases/{cvs_bob_root_id}", headers=h_bob)).status_code == 404
            assert (
                await client.patch(
                    f"/api/v1/canvases/{cvs_bob_root_id}",
                    headers=h_bob,
                    json={"title": "离队后试图修改"},
                )
            ).status_code == 404
            bob_all_canvases = (await client.get("/api/v1/canvases", headers=h_bob)).json()
            assert all(c["id"] not in (cvs_sib_id, cvs_bob_root_id) for c in bob_all_canvases)

            # Both canvases were reassigned to `owner_id` (`team_a` owner)
            reassigned_view = (await client.get(f"/api/v1/canvases/{cvs_bob_root_id}", headers=h_owner)).json()
            assert reassigned_view["owner_id"] == owner_id
            assert reassigned_view["can_edit"] is True
            assert reassigned_view["access_role"] == "owner"

            # Verify `canvas.access.revoked` SSE event published & stream generator breaks ONLY for target user
            assert any(
                cid == cvs_bob_root_id and ev["type"] == "canvas.access.revoked" and ev["data"].get("user_id") == bob_id
                for cid, ev in published_events
            )

            async def _fake_revoke_sse(
                _canvas_id: str, *, last_event_id: str = "$"
            ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
                yield (
                    "9-1",
                    {
                        "type": "canvas.access.revoked",
                        "canvas_id": owner_root_cid,
                        "data": {"user_id": carol_id},
                    },
                )
                yield (
                    "9-2",
                    {
                        "type": "canvas.renamed",
                        "canvas_id": owner_root_cid,
                        "data": {"title": "撤权后绝密重命名"},
                    },
                )

            monkeypatch.setattr("app.api.v1.events.stream_canvas_events", _fake_revoke_sse)
            # While Carol still has live DB membership (e.g., re-invited after an old stream
            # revocation event), P2-11 ignores the stale revocation frame instead of booting her.
            carol_reinvited_sse = await client.get(f"/api/v1/canvases/{owner_root_cid}/events", headers=h_carol)
            assert "canvas.access.revoked" not in carol_reinvited_sse.text
            assert "撤权后绝密重命名" in carol_reinvited_sse.text

            # When live DB access is actually revoked mid-stream, Carol receives the revocation
            # frame and the stream closes BEFORE leaking subsequent frames.
            from app.api.v1 import events as events_mod

            orig_live_access = events_mod._has_live_canvas_access

            async def _revoked_for_carol(db_dep, canvas_id, user_id, *, token_payload=None):
                if user_id == carol_id and canvas_id == owner_root_cid:
                    return False
                return await orig_live_access(db_dep, canvas_id, user_id, token_payload=token_payload)

            monkeypatch.setattr(events_mod, "_has_live_canvas_access", _revoked_for_carol)
            carol_sse = await client.get(f"/api/v1/canvases/{owner_root_cid}/events", headers=h_carol)
            assert "canvas.access.revoked" in carol_sse.text
            assert "撤权后绝密重命名" not in carol_sse.text

            owner_sse = await client.get(f"/api/v1/canvases/{owner_root_cid}/events", headers=h_owner)
            assert "canvas.access.revoked" not in owner_sse.text
            assert "撤权后绝密重命名" in owner_sse.text
            monkeypatch.setattr(events_mod, "_has_live_canvas_access", orig_live_access)

            # 4. Cross-team `batch-zip`, asset listing/duplication, and `perception.py` isolation
            tiny_png_a = (
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
                b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            team_up = await client.post(
                "/api/v1/assets/upload",
                headers=h_owner,
                data={"space_type": "team", "team_id": team_a_id, "folder": "A组内部"},
                files={"file": ("secret_ref.png", tiny_png_a, "image/png")},
            )
            assert team_up.status_code == 201
            team_a_asset_id = team_up.json()["id"]
            team_a_asset_url = team_up.json()["url"]

            canvas_file_dir = storage_root / "canvas" / owner_root_cid
            canvas_file_dir.mkdir(parents=True, exist_ok=True)
            (canvas_file_dir / "board.png").write_bytes(tiny_png_a)
            canvas_local_url = f"/static/storage/canvas/{owner_root_cid}/board.png"
            await client.patch(
                f"/api/v1/canvases/{owner_root_cid}/nodes/{owner_node_id}",
                headers=h_owner,
                json={"output": {"url": canvas_local_url, "mime_type": "image/png"}},
            )

            # Outsider (has their own default team, NOT in `team_a`) gets empty list, 404 duplicate, and 400 batch-zip!
            await client.get("/api/v1/teams", headers=h_outsider)
            assert (await client.get("/api/v1/assets?space_type=team", headers=h_outsider)).json() == []
            assert (await client.get("/api/v1/assets/folders?space_type=team", headers=h_outsider)).json() == []
            assert (
                await client.post(
                    f"/api/v1/assets/{team_a_asset_id}/duplicate",
                    headers=h_outsider,
                )
            ).status_code == 404
            outsider_zip = await client.post(
                "/api/v1/assets/batch-zip",
                headers=h_outsider,
                json={
                    "node_ids": [owner_node_id],
                    "asset_ids": [team_a_asset_id],
                    "items": [
                        {"url": canvas_local_url, "filename": "steal_canvas.svg"},
                        {"url": team_a_asset_url, "filename": "steal_asset.svg"},
                    ],
                },
            )
            assert outsider_zip.status_code == 400

            # Active member Carol in `team_a` CAN download `team_a` assets & nodes via batch-zip
            carol_zip = await client.post(
                "/api/v1/assets/batch-zip",
                headers=h_carol,
                json={"node_ids": [owner_node_id], "asset_ids": [team_a_asset_id]},
            )
            assert carol_zip.status_code == 200
            with zipfile.ZipFile(io.BytesIO(carol_zip.content)) as zf:
                assert len(zf.namelist()) == 2

            # Verify `perception._is_local_object_key_authorized` blocks cross-team `canvas/` & `users/` keys
            outsider_team_cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_outsider,
                    json={"title": "外部团队画布", "space_type": "team", "seed_starter_node": True},
                )
            ).json()
            async with session_factory() as sdb:
                out_nd = await sdb.get(CanvasNode, outsider_team_cvs["nodes"][0]["id"])
                assert out_nd is not None
                assert (
                    await _is_local_object_key_authorized(
                        f"canvas/{owner_root_cid}/board.svg",
                        node=out_nd,
                        db=sdb,
                        requester_user_id=outsider_id,
                    )
                    is False
                )
                rel_asset_key = team_a_asset_url.split("/static/storage/", 1)[1]
                assert (
                    await _is_local_object_key_authorized(
                        rel_asset_key,
                        node=out_nd,
                        db=sdb,
                        requester_user_id=outsider_id,
                    )
                    is False
                )
                owner_cvs_row = await sdb.get(Canvas, owner_root_cid)
                assert owner_cvs_row is not None

            # 5. Moving `team_A -> personal` cleans up grants so old editors lose edit even in `team_B`
            # Also verify `PATCH {"team_id": None}` on a team canvas preserves `team_id` (never None!)
            null_tid_patch = await client.patch(
                f"/api/v1/canvases/{owner_root_cid}",
                headers=h_owner,
                json={"team_id": None},
            )
            assert null_tid_patch.status_code == 200
            assert null_tid_patch.json()["team_id"] == team_a_id

            # Carol currently has an active canvas edit grant on `owner_root_cid` in `team_a`
            assert (await client.get(f"/api/v1/canvases/{owner_root_cid}", headers=h_carol)).json()["can_edit"] is True

            # Owner creates `team_b` and invites Carol to `team_b` as a read-only member
            team_b = (await client.post("/api/v1/teams", headers=h_owner, json={"name": "第二动画组"})).json()
            team_b_id = team_b["id"]
            await client.post(
                f"/api/v1/teams/{team_b_id}/members",
                headers=h_owner,
                json={"identifier": "auditcarol01"},
            )

            # Move `owner_root_cid`: `team_a -> personal`
            to_personal = await client.patch(
                f"/api/v1/canvases/{owner_root_cid}",
                headers=h_owner,
                json={"space_type": "personal"},
            )
            assert to_personal.status_code == 200
            assert to_personal.json()["space_type"] == "personal"
            assert to_personal.json()["team_id"] is None
            assert (await client.get(f"/api/v1/canvases/{owner_root_cid}", headers=h_carol)).status_code == 404

            # Move `personal -> team_b` -> Carol's old edit grant was wiped, so she is a read-only viewer!
            to_team_b = await client.patch(
                f"/api/v1/canvases/{owner_root_cid}",
                headers=h_owner,
                json={"space_type": "team", "team_id": team_b_id},
            )
            assert to_team_b.status_code == 200
            assert to_team_b.json()["team_id"] == team_b_id

            carol_in_b = (await client.get(f"/api/v1/canvases/{owner_root_cid}", headers=h_carol)).json()
            assert carol_in_b["can_edit"] is False
            assert carol_in_b["access_role"] == "viewer"
            assert (
                await client.post(
                    f"/api/v1/canvases/{owner_root_cid}/nodes",
                    headers=h_carol,
                    json={"node_type": "text", "title": "旧授权不应跨团队残留"},
                )
            ).status_code == 403
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
