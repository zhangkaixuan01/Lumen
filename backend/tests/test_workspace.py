"""End-to-end API tests for Workspace Folders, Canvases, Folder Isolation, and Batch actions."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import get_db
from app.main import app
from app.models import Base


@pytest.mark.asyncio
async def test_workspace_folders_isolation_and_batch_actions(tmp_path) -> None:
    db_file = tmp_path / "workspace_test.db"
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
            reg = await client.post(
                "/api/v1/auth/register",
                json={
                    "nickname": "凯旋",
                    "username": "studio01",
                    "password": "password123",
                },
            )
            assert reg.status_code == 201
            headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

            # 1. Create two folders in personal space
            f1 = (
                await client.post(
                    "/api/v1/folders",
                    json={"name": "广告项目组", "space_type": "personal"},
                    headers=headers,
                )
            ).json()
            f2 = (
                await client.post(
                    "/api/v1/folders",
                    json={"name": "漫剧分镜组", "space_type": "personal"},
                    headers=headers,
                )
            ).json()

            # 2. Create canvases in Folder 1, Folder 2, and Root
            c_f1 = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "球鞋广告画布", "folder_id": f1["id"]},
                    headers=headers,
                )
            ).json()
            c_f2 = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "漫剧第一集", "folder_id": f2["id"]},
                    headers=headers,
                )
            ).json()
            c_root = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "根目录灵感画布", "space_type": "personal"},
                    headers=headers,
                )
            ).json()

            # 3. Verify strict folder isolation ("不同文件夹下的画布不会串台")
            f1_list = (
                await client.get(f"/api/v1/canvases?folder_id={f1['id']}", headers=headers)
            ).json()
            assert [c["id"] for c in f1_list] == [c_f1["id"]]

            f2_list = (
                await client.get(f"/api/v1/canvases?folder_id={f2['id']}", headers=headers)
            ).json()
            assert [c["id"] for c in f2_list] == [c_f2["id"]]

            root_list = (
                await client.get(
                    "/api/v1/canvases?space_type=personal&root_only=true", headers=headers
                )
            ).json()
            assert [c["id"] for c in root_list] == [c_root["id"]]

            # 4. Batch move c_root into Folder 1
            move_res = await client.post(
                "/api/v1/canvases/batch",
                json={
                    "canvas_ids": [c_root["id"]],
                    "action": "move_to_folder",
                    "target_folder_id": f1["id"],
                },
                headers=headers,
            )
            assert move_res.status_code == 200
            folders_after = (
                await client.get("/api/v1/folders?space_type=personal", headers=headers)
            ).json()
            f1_after = next(x for x in folders_after if x["id"] == f1["id"])
            assert f1_after["canvas_count"] == 2

            # 5. Batch move c_f2 to Team space
            team_res = await client.post(
                "/api/v1/canvases/batch",
                json={
                    "canvas_ids": [c_f2["id"]],
                    "action": "move_to_space",
                    "target_space_type": "team",
                },
                headers=headers,
            )
            assert team_res.status_code == 200
            team_list = (
                await client.get(
                    "/api/v1/canvases?space_type=team&root_only=true", headers=headers
                )
            ).json()
            assert [c["id"] for c in team_list] == [c_f2["id"]]

            # 6. Rename folder & Batch delete canvases
            ren = await client.patch(
                f"/api/v1/folders/{f1['id']}",
                json={"name": "品牌商业大片"},
                headers=headers,
            )
            assert ren.status_code == 200
            assert ren.json()["name"] == "品牌商业大片"

            del_res = await client.post(
                "/api/v1/canvases/batch",
                json={"canvas_ids": [c_f1["id"], c_root["id"]], "action": "delete"},
                headers=headers,
            )
            assert del_res.status_code == 200
            assert del_res.json()["affected"] == 2

            # 7. Multi-team auto-provisioning & complete team isolation
            teams = (await client.get("/api/v1/teams", headers=headers)).json()
            assert len(teams) == 1
            default_team = teams[0]
            assert default_team["name"] == "凯旋的团队"
            assert default_team["is_default"] is True

            # Default team CANNOT be deleted
            del_default = await client.delete(
                f"/api/v1/teams/{default_team['id']}", headers=headers
            )
            assert del_default.status_code == 400

            # Create a second team ("sss") and verify strict isolation from "凯旋的团队"
            t_sss = (
                await client.post("/api/v1/teams", json={"name": "sss"}, headers=headers)
            ).json()
            assert t_sss["name"] == "sss"
            assert t_sss["is_default"] is False

            tf_sss = (
                await client.post(
                    "/api/v1/folders",
                    json={"name": "sss专属项目", "space_type": "team", "team_id": t_sss["id"]},
                    headers=headers,
                )
            ).json()
            tc_sss = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "sss独立画布", "space_type": "team", "team_id": t_sss["id"]},
                    headers=headers,
                )
            ).json()

            # Querying "sss" sees ONLY sss's folder & canvas
            sss_folders = (
                await client.get(
                    f"/api/v1/folders?space_type=team&team_id={t_sss['id']}", headers=headers
                )
            ).json()
            assert [f["id"] for f in sss_folders] == [tf_sss["id"]]

            sss_canvases = (
                await client.get(
                    f"/api/v1/canvases?space_type=team&team_id={t_sss['id']}&root_only=true",
                    headers=headers,
                )
            ).json()
            assert [c["id"] for c in sss_canvases] == [tc_sss["id"]]

            # Switching back to "凯旋的团队" sees ONLY c_f2 (moved in step 5), NOT sss's items!
            def_folders = (
                await client.get(
                    f"/api/v1/folders?space_type=team&team_id={default_team['id']}",
                    headers=headers,
                )
            ).json()
            assert def_folders == []

            def_canvases = (
                await client.get(
                    f"/api/v1/canvases?space_type=team&team_id={default_team['id']}&root_only=true",
                    headers=headers,
                )
            ).json()
            assert [c["id"] for c in def_canvases] == [c_f2["id"]]

            # Lightweight list mode (`include_graph=false`) skips node/edge graph loading
            await client.post(
                f"/api/v1/canvases/{tc_sss['id']}/nodes",
                json={"node_type": "text", "title": "测试脚本节点", "position_x": 120, "position_y": 160},
                headers=headers,
            )
            slim_list = (
                await client.get(
                    f"/api/v1/canvases?space_type=team&team_id={t_sss['id']}&root_only=true&include_graph=false",
                    headers=headers,
                )
            ).json()
            assert len(slim_list) == 1
            assert slim_list[0]["id"] == tc_sss["id"]
            assert slim_list[0]["nodes"] == []

            # Single-roundtrip atomic bootstrap returns full graph + runtime snapshot
            boot_res = await client.get(
                f"/api/v1/canvases/{tc_sss['id']}/bootstrap",
                headers=headers,
            )
            assert boot_res.status_code == 200
            boot_body = boot_res.json()
            assert boot_body["canvas"]["id"] == tc_sss["id"]
            assert len(boot_body["canvas"]["nodes"]) == 1
            assert isinstance(boot_body["runtime"]["threads"], list)

            # 8. Batch delete for Assets (Library vs History) & Workflow Templates
            png_bytes = (
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
                b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            up1 = (
                await client.post(
                    "/api/v1/assets/upload",
                    files={"file": ("a1.png", png_bytes, "image/png")},
                    data={"space_type": "personal"},
                    headers=headers,
                )
            ).json()
            up2 = (
                await client.post(
                    "/api/v1/assets/upload",
                    files={"file": ("a2.png", png_bytes, "image/png")},
                    data={"space_type": "personal"},
                    headers=headers,
                )
            ).json()

            saved_before = (
                await client.get("/api/v1/assets?saved_only=true&space_type=personal", headers=headers)
            ).json()
            assert {up1["id"], up2["id"]}.issubset({a["id"] for a in saved_before})

            # Batch delete from library (`scope=library`) removes from saved library, keeps in history
            del_lib = await client.post(
                "/api/v1/assets/batch-delete",
                json={"asset_ids": [up1["id"], up2["id"]], "scope": "library"},
                headers=headers,
            )
            assert del_lib.status_code == 200
            assert del_lib.json()["deleted_count"] == 2

            saved_after = (
                await client.get("/api/v1/assets?saved_only=true&space_type=personal", headers=headers)
            ).json()
            assert {up1["id"], up2["id"]}.isdisjoint({a["id"] for a in saved_after})

            hist_before = (await client.get("/api/v1/assets", headers=headers)).json()
            assert {up1["id"], up2["id"]}.issubset({a["id"] for a in hist_before})

            # Batch delete from history (`scope=history`) hides from generation history
            del_hist = await client.post(
                "/api/v1/assets/batch-delete",
                json={"asset_ids": [up1["id"], up2["id"]], "scope": "history"},
                headers=headers,
            )
            assert del_hist.status_code == 200
            assert del_hist.json()["deleted_count"] == 2

            hist_after = (await client.get("/api/v1/assets", headers=headers)).json()
            assert {up1["id"], up2["id"]}.isdisjoint({a["id"] for a in hist_after})

            # Batch delete custom workflow templates
            tpl1 = (
                await client.post(
                    "/api/v1/library/templates",
                    json={
                        "name": "测试模板 A",
                        "space_type": "personal",
                        "graph_data": {"nodes": [], "edges": []},
                    },
                    headers=headers,
                )
            ).json()
            tpl2 = (
                await client.post(
                    "/api/v1/library/templates",
                    json={
                        "name": "测试模板 B",
                        "space_type": "personal",
                        "graph_data": {"nodes": [], "edges": []},
                    },
                    headers=headers,
                )
            ).json()

            del_tpl = await client.post(
                "/api/v1/library/templates/batch-delete",
                json={"template_ids": [tpl1["id"], tpl2["id"]]},
                headers=headers,
            )
            assert del_tpl.status_code == 200
            assert del_tpl.json()["deleted_count"] == 2

            mine_tpls = (
                await client.get("/api/v1/library/templates?scope=mine", headers=headers)
            ).json()
            assert {tpl1["id"], tpl2["id"]}.isdisjoint({t["id"] for t in mine_tpls})
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
