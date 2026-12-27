"""Tests for Classic Canvas features: Share/Clone, Templates, Batch ZIP, Subtitles & Draft."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import get_db
from app.main import app
from app.models import Base
from app.models.canvas import CanvasNode
from app.orchestration.direct_runner import execute_node_directly
from app.providers.registry import get_registry_for_credentials
from app.storage.local import LocalStorageProvider


@pytest.mark.asyncio
async def test_share_clone_templates_elements_and_batch_zip(tmp_path: Path, monkeypatch) -> None:
    db_file = tmp_path / "classic_canvas.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as session:
            yield session

    store_dir = tmp_path / "store"
    local_settings = Settings(storage_local_root=str(store_dir))
    monkeypatch.setattr(
        "app.api.v1.assets.get_storage_provider",
        lambda: LocalStorageProvider(local_settings),
    )
    monkeypatch.setattr("app.api.v1.assets.get_settings", lambda: local_settings)
    monkeypatch.setattr("app.api.v1.shares.get_storage_provider", lambda: LocalStorageProvider(local_settings))

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            reg1 = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "创作者A", "username": "creatorA", "password": "password123"},
            )
            assert reg1.status_code == 201
            h1 = {"Authorization": f"Bearer {reg1.json()['access_token']}"}

            reg2 = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "克隆者B", "username": "clonerB", "password": "password123"},
            )
            assert reg2.status_code == 201
            h2 = {"Authorization": f"Bearer {reg2.json()['access_token']}"}

            # 1. Templates: empty public templates initially + custom save works
            pub_tpls = await client.get("/api/v1/library/templates?scope=public", headers=h1)
            assert pub_tpls.status_code == 200
            assert pub_tpls.json() == []

            my_tpl = await client.post(
                "/api/v1/library/templates",
                headers=h1,
                json={
                    "name": "我的双镜头模板",
                    "description": "测试分组保存模板",
                    "graph_data": {
                        "nodes": [{"key": "k1", "node_type": "image", "title": "镜头1", "dx": 0, "dy": 0}],
                        "edges": [],
                    },
                },
            )
            assert my_tpl.status_code == 201
            mine_tpls = await client.get("/api/v1/library/templates?scope=mine", headers=h1)
            assert mine_tpls.status_code == 200
            assert [t["name"] for t in mine_tpls.json()] == ["我的双镜头模板"]
            all_tpls = await client.get("/api/v1/library/templates?scope=all", headers=h1)
            assert all_tpls.status_code == 200
            assert all_tpls.json()[0]["name"] == "我的双镜头模板"
            assert len(all_tpls.json()) == 1

            # 2. Asset folders (create + delete unassigns folder without losing asset) & batch ZIP
            fld_create = await client.post(
                "/api/v1/assets/folders",
                headers=h1,
                json={"name": "海报参考", "space_type": "personal"},
            )
            assert fld_create.status_code == 201
            assert "海报参考" in fld_create.json()

            tiny_png = (
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
                b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            # Stored XSS defense: `.svg` upload must be rejected (400)
            svg_rejected = await client.post(
                "/api/v1/assets/upload",
                headers=h1,
                data={"space_type": "personal", "folder": "海报参考"},
                files={"file": ("shot1.svg", b"<svg></svg>", "image/svg+xml")},
            )
            assert svg_rejected.status_code == 400

            up = await client.post(
                "/api/v1/assets/upload",
                headers=h1,
                data={"space_type": "personal", "folder": "海报参考"},
                files={"file": ("shot1.png", tiny_png, "image/png")},
            )
            assert up.status_code == 201
            uploaded_url = up.json()["url"]

            in_fld = await client.get(
                "/api/v1/assets?space_type=personal&folder=海报参考&saved_only=true",
                headers=h1,
            )
            assert len(in_fld.json()) == 1

            fld_del = await client.delete(
                "/api/v1/assets/folders?name=海报参考&space_type=personal",
                headers=h1,
            )
            assert fld_del.status_code == 200
            assert "海报参考" not in fld_del.json()

            all_saved = await client.get(
                "/api/v1/assets?space_type=personal&saved_only=true",
                headers=h1,
            )
            assert len(all_saved.json()) == 1
            assert all_saved.json()[0]["folder"] is None

            zip_res = await client.post(
                "/api/v1/assets/batch-zip",
                headers=h1,
                json={
                    "items": [
                        {"url": uploaded_url, "filename": "shot1.png"},
                        {"url": uploaded_url, "filename": "shot1_dup.png"},
                        {"text": "# 脚本内容", "filename": "script"},
                    ]
                },
            )
            assert zip_res.status_code == 200
            assert zip_res.headers["content-type"] == "application/zip"
            with zipfile.ZipFile(io.BytesIO(zip_res.content)) as zf:
                names = sorted(zf.namelist())
                # Identical source URL deduplicated to 1 file + 1 markdown file = 2 files!
                assert names == ["script.md", "shot1.png"]

            # 4. Create canvas + playlist node + share & clone by User B
            cvs = await client.post(
                "/api/v1/canvases",
                headers=h1,
                json={"title": "广告母版画布", "seed_starter_node": False},
            )
            cid = cvs.json()["id"]

            await client.post(
                f"/api/v1/canvases/{cid}/nodes",
                headers=h1,
                json={
                    "id": "nod_vid_source_1",
                    "node_type": "video",
                    "title": "片头镜头",
                    "status": "done",
                    "position_x": 100,
                    "position_y": 100,
                    "output": {"url": uploaded_url},
                },
            )
            await client.post(
                f"/api/v1/canvases/{cid}/nodes",
                headers=h1,
                json={
                    "id": "nod_playlist_1",
                    "node_type": "video",
                    "title": "成片播放列表",
                    "position_x": 450,
                    "position_y": 100,
                    "config": {
                        "is_playlist": True,
                        "playlist_clips": [
                            {
                                "id": "clip1",
                                "source_node_id": "nod_vid_source_1",
                                "title": "片头镜头",
                                "url": uploaded_url,
                                "in_sec": 0,
                                "out_sec": 5,
                                "duration": 5,
                            }
                        ],
                    },
                },
            )
            await client.post(
                f"/api/v1/canvases/{cid}/edges",
                headers=h1,
                json={"source_node_id": "nod_vid_source_1", "target_node_id": "nod_playlist_1"},
            )

            # Before share: unauthenticated /shared returns uniform 404 (no canvas existence oracle)
            denied = await client.get(f"/api/v1/canvases/{cid}/shared")
            assert denied.status_code == 404

            sh = await client.post(f"/api/v1/canvases/{cid}/share", headers=h1)
            assert sh.status_code == 200

            # Unauthenticated viewer can read /shared
            ro = await client.get(f"/api/v1/canvases/{cid}/shared")
            assert ro.status_code == 200
            assert len(ro.json()["nodes"]) == 2

            # User B clones to their own personal space
            cloned = await client.post(f"/api/v1/canvases/{cid}/clone", headers=h2)
            assert cloned.status_code == 201
            c_body = cloned.json()
            assert c_body["id"] != cid
            assert len(c_body["nodes"]) == 2
            assert len(c_body["edges"]) == 1
            copied_video = next(n for n in c_body["nodes"] if n["title"] == "片头镜头")
            assert copied_video["output"]["url"] and copied_video["output"]["url"] != uploaded_url
            assert (store_dir / copied_video["output"]["object_key"]).is_file()
            cloned_pl = next(n for n in c_body["nodes"] if n["config"].get("is_playlist"))
            cloned_vid = next(n for n in c_body["nodes"] if not n["config"].get("is_playlist"))
            assert cloned_pl["config"]["playlist_clips"][0]["source_node_id"] == cloned_vid["id"]

            # 5. Thread create, rename & delete (protecting reception_desk)
            reception_tid = cvs.json()["threads"][0]["id"]
            del_reception = await client.delete(f"/api/v1/canvases/{cid}/threads/{reception_tid}", headers=h1)
            assert del_reception.status_code == 400

            t_res = await client.post(f"/api/v1/canvases/{cid}/threads", headers=h1)
            assert t_res.status_code == 201
            tid = t_res.json()["id"]
            assert t_res.json()["title"] == "新对话"

            ren_res = await client.patch(
                f"/api/v1/canvases/{cid}/threads/{tid}",
                headers=h1,
                json={"title": "分镜讨论"},
            )
            assert ren_res.status_code == 200
            assert ren_res.json()["title"] == "分镜讨论"

            del_res = await client.delete(f"/api/v1/canvases/{cid}/threads/{tid}", headers=h1)
            assert del_res.status_code == 204

            snap = await client.get(f"/api/v1/canvases/{cid}/runtime-snapshot", headers=h1)
            assert snap.status_code == 200
            assert [t["id"] for t in snap.json()["threads"]] == [reception_tid]
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_audio_subtitles_auto_node_and_video_draft_mode(tmp_path: Path, monkeypatch) -> None:
    db_file = tmp_path / "audio_sub_draft.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _noop_lock(*_args, **_kwargs):
        return "tok"

    async def _noop_unlock(*_args, **_kwargs):
        return True

    async def _noop_pub(*_args, **_kwargs):
        return "1-0"

    monkeypatch.setattr("app.orchestration.direct_runner.acquire_node_lock", _noop_lock)
    monkeypatch.setattr("app.orchestration.direct_runner.release_node_lock", _noop_unlock)
    monkeypatch.setattr("app.orchestration.direct_runner.publish_canvas_event", _noop_pub)
    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "s")))
    # Sandbox mode is decided by the (per-user) registry's keys
    models = get_registry_for_credentials(ark_api_key="", speech_api_key="")

    from app.models.canvas import Canvas
    from app.models.user import User

    async with session_factory() as db:
        u = User(nickname="测试员", username="tester01", password_hash="x")
        db.add(u)
        await db.flush()
        c = Canvas(user_id=u.id, title="测试画布")
        db.add(c)
        await db.flush()

        audio_node = CanvasNode(
            canvas_id=c.id,
            node_type="audio",
            title="旁白节点",
            position_x=100,
            position_y=120,
        )
        video_node = CanvasNode(
            canvas_id=c.id,
            node_type="video",
            title="样片测试",
            position_x=100,
            position_y=400,
        )
        db.add_all([audio_node, video_node])
        await db.commit()

        # Execute audio with subtitles=True -> auto-creates connected subtitle text node!
        await execute_node_directly(
            db=db,
            node=audio_node,
            prompt="第一句旁白测试。第二句画面衔接。",
            models=models,
            storage=storage,
            params={"subtitles": True, "purpose": "voice"},
            allow_sandbox=True,
        )
        all_nodes = (await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == c.id))).all()
        assert len(all_nodes) == 3
        sub_nodes = [n for n in all_nodes if n.node_type == "text"]
        assert len(sub_nodes) == 1
        assert "音频字幕" in sub_nodes[0].title
        assert "-->" in str(sub_nodes[0].output.get("text", ""))

        # Execute video with is_draft=True -> marks output.is_draft & 480p
        v_out = await execute_node_directly(
            db=db,
            node=video_node,
            prompt="测试样片镜头",
            models=models,
            storage=storage,
            params={"is_draft": True, "resolution": "480p"},
            allow_sandbox=True,
        )
        assert v_out["is_draft"] is True
        assert v_out["resolution"] == "480p"

    await engine.dispose()
