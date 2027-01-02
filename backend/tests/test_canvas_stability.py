"""Manual edits must survive concurrent clients, slim bootstrap and failed notifications."""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import get_db
from app.main import app
from app.models import Base, Canvas
from app.models.canvas import CanvasDeletion, CanvasNode, CanvasSyncRequest
from app.models.task import AgentRun
from app.services import canvas_edits


@pytest.fixture
async def graph(tmp_path, monkeypatch):
    events = []

    async def capture(canvas_id, event):
        events.append(event)
        return "1-0"

    monkeypatch.setattr(canvas_edits, "publish_canvas_event", capture)
    if os.getenv("LUMEN_TEST_POSTGRES") == "1":
        from app.core.config import get_settings

        assert get_settings().app_env == "test" and get_settings().database_url.startswith("postgresql+asyncpg://")
        engine = create_async_engine(get_settings().database_url)
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/edits.db")

        @event.listens_for(engine.sync_engine, "connect")
        def enable_foreign_keys(conn, _):
            conn.execute("PRAGMA foreign_keys=ON")

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def override():
        async with factory() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, override)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1/") as c:
            user, base = await _canvas(c)
            yield c, base, factory, events, user
    finally:
        await engine.dispose()
        # Files written by the image and video fixtures must travel with their
        # rows when the CI PostgreSQL database is restored into a scratch DB.
        fixture_dir = os.getenv("LUMEN_TEST_BACKUP_STORAGE")
        assets = tmp_path / "assets"
        if os.getenv("LUMEN_TEST_POSTGRES") == "1" and fixture_dir and assets.is_dir():
            import shutil

            shutil.copytree(assets, fixture_dir, dirs_exist_ok=True)


async def _canvas(c):
    account = (
        (
            await c.post(
                "auth/register",
                json={"username": "test" + uuid.uuid4().hex[:12], "nickname": "editor", "password": "test-12345678"},
            )
        )
        .raise_for_status()
        .json()
    )
    c.headers.update({"Authorization": "Bearer " + account["access_token"], "X-Canvas-Origin": "test-tab"})
    cid = (await c.post("canvases", json={"title": "old", "space_type": "personal"})).raise_for_status().json()["id"]
    return account["user"]["id"], f"canvases/{cid}"


async def _node(client, base, **kwargs):
    return (
        (await client.post(base + "/nodes", json={"node_type": "text", "title": "start", **kwargs}))
        .raise_for_status()
        .json()
    )


async def test_atomic_delete_restore_versions_edges_and_groups(graph):
    c, base, factory, events, _ = graph
    versions = [{"version": n, "text": str(n)} for n in range(1, 4)]
    a = (await _node(c, base, output={"versions": versions, "active_version": 3}))["id"]
    b = (await _node(c, base))["id"]
    group = (await _node(c, base, config={"is_group": True, "member_node_ids": [b, a]}))["id"]
    edge = (await c.post(base + "/edges", json={"source_node_id": a, "target_node_id": b})).raise_for_status().json()
    assert events[-1].data["origin"] == "test-tab"
    # Version-specific timeline payloads are intentionally hidden at the API boundary.
    async with factory() as db:
        node = await db.get(CanvasNode, a)
        versions[0]["timeline_spec"] = {"revision": 7}
        node.output = {**node.output, "versions": versions}
        await db.commit()
    op = uuid.uuid4().hex
    (await c.delete(base + f"/nodes/{a}", params={"operation_id": op})).raise_for_status()
    assert events[-1].type == "canvas.remove" and events[-1].data["edge_ids"] == [edge["id"]]
    for _ in range(2):
        result = (await c.post(base + "/nodes/restore", json={"operation_ids": [op]})).raise_for_status().json()
        assert result["edge_ids"] == [edge["id"]]
    async with factory() as db:
        assert (await db.get(CanvasNode, a)).output["versions"] == versions
        assert (await db.get(CanvasNode, group)).config["member_node_ids"] == [b, a]
    op = uuid.uuid4().hex
    (
        await c.post(base + "/nodes/batch-delete", json={"node_ids": [a, b, group], "operation_id": op})
    ).raise_for_status()
    restored = (await c.post(base + "/nodes/restore", json={"operation_ids": [op]})).raise_for_status().json()
    assert len(restored["restored"]) == 3
    assert "timeline_spec" not in next(n for n in restored["restored"] if n["id"] == a)["output"]["versions"][0]
    assert (await c.get(base + f"/nodes/{a}/versions")).json()["total"] == 3
    assert (await c.patch(base + "/edges/" + edge["id"], json={"edge_meta": {"label": "updated"}})).is_success
    assert events[-1].data["edges"][0]["edge_meta"]["label"] == "updated"
    (await c.delete(base + "/edges/" + edge["id"])).raise_for_status()
    assert events[-1].data["edge_ids"] == [edge["id"]]


async def test_conflict_and_failed_delivery(graph, monkeypatch):
    c, base, factory, events, _ = graph
    a = (await _node(c, base, config={"prompt": "v1"}))["id"]
    url = base + "/nodes/" + a
    (await c.patch(url, json={"config": {"prompt": "v2"}})).raise_for_status()
    result = await c.patch(url, json={"title": "renamed", "expected": {"title": "start"}})
    assert result.json()["config"]["prompt"] == "v2"
    assert (await c.patch(url, json={"title": "stale", "expected": {"title": "start"}})).status_code == 409
    assert (
        await c.patch(url, json={"config": {"prompt": "v3"}, "expected": {"config": {"prompt": "v1"}}})
    ).status_code == 409
    b = (await _node(c, base, node_type="video"))["id"]
    spec = {"revision": 2, "fps": 30, "video_clips": [{"clip_id": "v1", "node_id": b, "in_sec": 0, "out_sec": 1}]}
    cut = (await _node(c, base, node_type="video", config={"timeline_spec": spec}))["id"]
    patch = {"config": {"timeline_spec": {**spec, "revision": 1, "fps": 24}}}
    assert (await c.patch(base + "/nodes/" + cut, json=patch)).status_code == 409
    batch = {"nodes": [{"id": a, "title": "must roll back"}, {"id": cut, **patch}]}
    assert (await c.patch(base + "/nodes/batch", json=batch)).status_code == 409
    async with factory() as db:
        assert (await db.get(CanvasNode, a)).title == "renamed"
        assert (await db.get(CanvasNode, cut)).config["timeline_spec"]["revision"] == 2

    async def offline(*args):
        raise ConnectionError()

    with monkeypatch.context() as m:
        m.setattr(canvas_edits, "publish_canvas_event", offline)
        assert (await c.patch(url, json={"title": "survives"})).is_success
    async with factory() as db:
        pending = (
            await db.scalars(select(CanvasSyncRequest).where(CanvasSyncRequest.canvas_id == base.split("/")[-1]))
        ).one()
        pending.created_at = datetime.now(UTC) - timedelta(seconds=60)
        await db.commit()
        await canvas_edits.sweep_canvas_edits(db)
        assert events[-1].data["resync"]
        assert not (
            await db.scalars(select(CanvasSyncRequest).where(CanvasSyncRequest.canvas_id == base.split("/")[-1]))
        ).all()


async def test_cursor_search_metadata_and_expiry(graph):
    c, base, factory, _, uid = graph
    nid = (await _node(c, base))["id"]
    response = (await c.patch(base, json={"title": "old_100%"})).raise_for_status()
    assert response.json()["nodes"] == [] and len(response.content) < 2000
    async with factory() as db:
        now = datetime.now(UTC) + timedelta(seconds=10)
        db.add_all(Canvas(user_id=uid, title=f"canvas{i}", space_type="personal", updated_at=now) for i in range(200))
        await db.commit()
    params = {"space_type": "personal", "root_only": True}
    ids = []
    for size in [100, 100, 1]:
        page = (await c.get("canvases", params=params)).raise_for_status().json()
        assert len(page) == size
        ids += [row["id"] for row in page]
        params.update(before_id=page[-1]["id"], before_updated_at=page[-1]["updated_at"])
    assert len(set(ids)) == 201 and base.endswith(ids[-1])
    match = (await c.get("canvases", params={"search": "_100%"})).raise_for_status().json()
    assert [row["id"] for row in match] == [ids[-1]]
    op = uuid.uuid4().hex
    (await c.delete(base + "/nodes/" + nid, params={"operation_id": op})).raise_for_status()
    async with factory() as db:
        (await db.get(CanvasDeletion, op)).created_at = datetime.now(UTC) - timedelta(hours=25)
        await db.commit()
        await canvas_edits.sweep_canvas_edits(db)
    assert (await c.post(base + "/nodes/restore", json={"operation_ids": [op]})).status_code == 409


@pytest.mark.skipif(os.getenv("LUMEN_TEST_POSTGRES") != "1", reason="requires disposable PostgreSQL")
async def test_last_run_slot_across_threads(monkeypatch):
    from app.api.v1 import runs
    from app.core.config import get_settings
    from app.core.database import get_session_factory

    assert get_settings().app_env == "test" and get_settings().database_url.startswith("postgresql+asyncpg://")
    orig = runs._count_user_live_active_runs

    async def delayed(*args, **kwargs):
        result = await orig(*args, **kwargs)
        await asyncio.sleep(0.05)
        return result

    monkeypatch.setattr(runs, "_count_user_live_active_runs", delayed)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1/") as c:
        _, base = await _canvas(c)
        (await c.put("settings/providers", json={"deepseek_api_key": "dummy-local-test-only"})).raise_for_status()
        threads = [(await c.post(base + "/threads", json={"title": f"demo{i}"})).json()["id"] for i in range(5)]

        async def start(tid):
            return (await c.post(base + "/runs", json={"thread_id": tid, "message": "demo"})).status_code

        assert await start(threads[0]) == 202
        assert await start(threads[1]) == 202
        responses = await asyncio.gather(*(start(tid) for tid in threads[2:]))
        assert sorted(responses) == [202, 429, 429]
        async with get_session_factory()() as db:
            assert (
                await db.scalar(
                    select(func.count()).select_from(AgentRun).where(AgentRun.canvas_id == base.split("/")[-1])
                )
                == 3
            )


@pytest.mark.parametrize("online", [True, False])
async def test_health_and_readiness_are_distinct(graph, monkeypatch, online):
    from app.core import redis

    class Queue:
        async def ping(self):
            return True

    monkeypatch.setattr(redis, "get_redis", Queue)
    monkeypatch.setattr(redis, "is_arq_worker_healthy", lambda: asyncio.sleep(0, result=online))
    client, *_ = graph
    assert (await client.get("health")).status_code == 200
    ready = await client.get("ready")
    assert ready.status_code == (200 if online else 503)
    assert ready.json()["database"] == "ok"
    assert ready.json()["worker"] == ("ok" if online else "offline")


async def test_slim_events_legacy_defaults_and_deleted_batch_guard(graph):
    client, base, factory, events, _ = graph
    versions = [{"version": i, "text": str(i)} for i in range(1, 8)]
    nid = (
        await _node(
            client,
            base,
            title="",
            config={"prompt": None},
            output={
                "versions": versions,
                "active_version": 4,
            },
        )
    )["id"]
    path = base + "/nodes/" + nid
    (
        await client.patch(
            path,
            json={
                "title": "kept",
                "config": {"prompt": "edit"},
                "expected": {"title": "文本", "config": {"prompt": ""}},
            },
        )
    ).raise_for_status()
    event_node = events[-1].data["nodes"][0]
    async with factory() as db:
        saved = await db.get(CanvasNode, nid)
        assert datetime.fromisoformat(event_node["updated_at"]).replace(tzinfo=UTC) == saved.updated_at.replace(
            tzinfo=UTC
        )
    output = event_node["output"]
    assert output["versions"] == [versions[3]] and output["versions_count"] == 7
    assert output["versions_trimmed"] and output["versions_max_version"] == 7
    assert (await client.get(path + "/versions")).json()["total"] == 7
    missing = (await _node(client, base))["id"]
    (await client.delete(base + "/nodes/" + missing)).raise_for_status()
    result = await client.patch(
        base + "/nodes/batch",
        json={
            "nodes": [
                {"id": nid, "title": "partial"},
                {"id": missing, "expected": {"title": "start"}, "title": "conflict"},
            ]
        },
    )
    assert result.status_code == 409
    async with factory() as db:
        assert (await db.get(CanvasNode, nid)).title == "kept"


async def test_readiness_survives_worker_probe_error(graph, monkeypatch):
    from app.core import redis

    class Queue:
        async def ping(self):
            return True

    async def unavailable():
        raise ConnectionError("worker health lookup failed")

    monkeypatch.setattr(redis, "get_redis", Queue)
    monkeypatch.setattr(redis, "is_arq_worker_healthy", unavailable)
    client, *_ = graph
    result = await client.get("ready")
    assert result.status_code == 503 and result.json()["worker"] == "offline"
    assert result.json()["redis"] == "ok"
    assert (await client.get("health")).status_code == 200


async def test_draft_rename_is_independent_of_revision_and_delivery_is_durable(graph, monkeypatch):
    c, base, factory, events, _ = graph
    src = (await _node(c, base, node_type="video"))["id"]
    spec = {"revision": 2, "fps": 30, "video_clips": [{"clip_id": "v1", "node_id": src, "in_sec": 0, "out_sec": 1}]}
    nid = (await _node(c, base, node_type="video", config={"timeline_spec": spec}))["id"]
    path = base + "/nodes/" + nid
    (await c.patch(path, json={"title": "new", "expected": {"title": "start"}})).raise_for_status()
    payload = {"expected_revision": 2, "timeline_spec": {**spec, "fps": 24}}
    for extra in ({"title": "start"}, {"title": "other", "expected_title": "start"}):
        conflict = await c.put(path + "/timeline-draft", json={**payload, **extra})
        assert conflict.status_code == 409 and conflict.json()["current_revision"] == 2
    saved = (await c.put(path + "/timeline-draft", json=payload)).raise_for_status().json()
    assert saved["revision"] == 3 and saved["node"]["title"] == "new"
    assert events[-1].data["nodes"][0]["config"]["timeline_spec"]["fps"] == 24

    # A client without a separate expected_revision still sends its base in the specification.
    assert (await c.put(path + "/timeline-draft", json={"timeline_spec": spec})).status_code == 409

    async def fail(*args):
        raise ConnectionError("offline")

    monkeypatch.setattr(canvas_edits, "publish_canvas_event", fail)
    saved = (
        (
            await c.put(
                path + "/timeline-draft",
                json={**payload, "expected_revision": 3, "expected_title": "new", "title": "mine"},
            )
        )
        .raise_for_status()
        .json()
    )
    assert saved["node"]["title"] == "mine"
    async with factory() as db:
        assert await db.scalar(select(CanvasSyncRequest.id).where(CanvasSyncRequest.canvas_id == base.split("/")[-1]))


async def test_edge_and_active_version_stale_edits_are_rejected(graph):
    c, base, _, _, _ = graph
    versions = [{"id": str(n), "version": n, "text": str(n)} for n in range(1, 4)]
    a = (await _node(c, base, output={"versions": versions, "active_version": 3, "active_version_id": "3"}))["id"]
    b = (await _node(c, base))["id"]
    edge = (await c.post(base + "/edges", json={"source_node_id": a, "target_node_id": b})).raise_for_status().json()
    path = base + "/edges/" + edge["id"]
    (
        await c.patch(path, json={"target_handle": "first", "expected": {"target_handle": edge.get("target_handle")}})
    ).raise_for_status()
    assert (
        await c.patch(path, json={"target_handle": "second", "expected": {"target_handle": edge.get("target_handle")}})
    ).status_code == 409
    for selector in ({"active_version_id": "gone"}, {"active_version": 1, "active_version_id": "2"}):
        assert (await c.patch(base + "/nodes/" + a, json={"output": selector})).status_code == 409
    change = {"output": {"active_version": 1, "active_version_id": "1"}, "expected": {"active_version_id": "3"}}
    changed = (await c.patch(base + "/nodes/" + a, json=change)).raise_for_status().json()
    assert changed["output"]["text"] == "1"
    assert (await c.patch(base + "/nodes/" + a, json=change)).status_code == 409


@pytest.mark.parametrize("duplicate", [{"id": "v1", "version": 3}, {"id": "other", "version": 1}])
async def test_version_pointer_rejects_ambiguous_server_history(graph, duplicate):
    c, base, _, _, _ = graph
    history = [{"version": 1, "id": "v1", "text": "one"}, {"version": 2, "id": "v2", "text": "two"}]
    output = {"versions": [*history, {**duplicate, "text": "wrong"}], "active_version": 2, "text": "two"}
    node = await _node(c, base, output=output)
    for select_version in ({"active_version": 1, "active_version_id": "v1"}, {"active_version_id": "v1"}):
        response = await c.patch(base + "/nodes/" + node["id"], json={"output": select_version})
        assert response.status_code == 409
    assert (await c.get(base)).json()["nodes"][0]["output"]["text"] == "two"


async def test_split_video_restores_the_selected_server_snapshot_only(graph):
    c, base, factory, _, _ = graph
    spec = {"revision": 7, "video_clips": [{"clip_id": "shot", "node_id": "img", "media_type": "image", "out_sec": 3}]}
    old = {"id": "first", "version": 1, "url": "/old.mp4", "timeline_spec": spec}
    newer = {"id": "second", "version": 2, "url": "/new.mp4"}
    original = await _node(
        c,
        base,
        node_type="video",
        config={"timeline_spec": {**spec, "revision": 10}},
        output={"versions": [old, newer], "active_version": 2, "url": "/new.mp4"},
    )
    assert original["output"]["versions"][0]["has_timeline_spec"]
    binding = {"node_id": original["id"], "version": 1, "version_id": "first", "rendered_revision": 7}
    preview = {
        **original["output"]["versions"][0],
        "origin_node_id": original["id"],
        "origin_version": 1,
        "operation": "版本拆分",
    }
    del preview["id"]
    data = {
        "node_type": "video",
        "output": {**preview, "active_version": 1, "versions": [preview]},
        "timeline_split": binding,
    }
    saved = await _node(c, base, **data)
    result = saved["output"]
    assert result["origin_node_id"] == original["id"] and result["origin_version"] == 1
    assert result["active_version"] == 1 and len(result["versions"]) == 1
    assert "timeline_spec" not in result["versions"][0] and result["versions"][0]["rendered_revision"] == 1
    draft = saved["config"]["timeline_spec"]
    assert draft["revision"] == 1 and draft["video_clips"][0]["clip_id"] == "shot"
    async with factory() as db:
        source = await db.get(CanvasNode, original["id"])
        assert source.output["versions"][0] == old and source.config["timeline_spec"]["revision"] == 10
        copy = await db.get(CanvasNode, saved["id"])
        assert copy.output["versions"][0]["timeline_spec"] == copy.config["timeline_spec"]
    for change in ({"node_id": "missing"}, {"version": 2}, {"version_id": "gone"}, {"rendered_revision": 8}):
        bad = {**data, "timeline_split": {**binding, **change}}
        assert (await c.post(base + "/nodes", json=bad)).status_code == 409
    _, other = await _canvas(c)
    assert (await c.post(other + "/nodes", json=data)).status_code == 409


async def test_reconnect_and_slot_swap_rollback_on_conflict(graph):
    from app.models.canvas import CanvasEdge

    c, base, factory, events, _ = graph
    a, b, d, target = [(await _node(c, base))["id"] for _ in range(4)]

    async def create(src, slot):
        return (
            (
                await c.post(
                    base + "/edges", json={"source_node_id": src, "target_node_id": target, "edge_meta": {"slot": slot}}
                )
            )
            .raise_for_status()
            .json()["id"]
        )

    first = await create(a, "first_frame")
    second = await create(b, "last_frame")
    path = base + "/edges/" + first
    patch = {
        "source_node_id": d,
        "edge_meta": {"slot": "last_frame"},
        "expected": {"source_node_id": a, "edge_meta": {"slot": "first_frame"}},
        "node_changes": [{"id": target, "config": {"params": {"ratio": "1:1"}}, "expected": {"params": {}}}],
        "slot_changes": [{"id": second, "slot": "first_frame", "expected_slot": "reference"}],
    }
    assert (await c.patch(path, json=patch)).status_code == 409
    async with factory() as db:
        assert (await db.get(CanvasEdge, first)).source_node_id == a
        assert not (await db.get(CanvasNode, target)).config.get("params")
    patch["slot_changes"][0]["expected_slot"] = "last_frame"
    patch["slot_changes"][0]["expected"] = {"source_node_id": a}
    assert (await c.patch(path, json=patch)).status_code == 409
    patch["slot_changes"][0]["expected"] = {"source_node_id": b}
    (await c.patch(path, json=patch)).raise_for_status()
    assert {e["id"] for e in events[-1].data["edges"]} == {first, second}
    assert events[-1].data["nodes"][0]["config"]["params"] == {"ratio": "1:1"}
    assert (await c.patch(path, json=patch)).status_code == 409
    assert (await c.patch(path, json={"source_node_id": target})).status_code == 400
    foreign = (await c.post("canvases", json={"title": "other", "space_type": "personal"})).json()["id"]
    foreign_node = (await _node(c, "canvases/" + foreign))["id"]
    assert (await c.patch(path, json={"source_node_id": foreign_node})).status_code == 400


async def test_team_editor_loses_write_and_restore_access_after_revocation(graph, tmp_path):
    from fastapi import HTTPException

    from app.core.config import Settings
    from app.services.rough_cut import persist_timeline_render_result
    from app.services.timeline_jobs import normalize_timeline_spec
    from app.storage.local import LocalStorageProvider

    c, _, factory, _, _ = graph
    owner = dict(c.headers)
    username = "member" + uuid.uuid4().hex[:10]
    member = (
        (await c.post("auth/register", json={"username": username, "nickname": "editor", "password": "test-12345678"}))
        .raise_for_status()
        .json()
    )
    auth = {"Authorization": "Bearer " + member["access_token"]}
    team = (await c.post("teams", headers=owner, json={"name": "Team"})).raise_for_status().json()["id"]
    (await c.post(f"teams/{team}/members", json={"identifier": username})).raise_for_status()
    cid = (
        (await c.post("canvases", json={"title": "Shared", "space_type": "team", "team_id": team}))
        .raise_for_status()
        .json()["id"]
    )
    base = f"canvases/{cid}"
    n = (await _node(c, base))["id"]
    path = base + "/nodes/" + n
    assert (await c.patch(path, headers=auth, json={"position_x": 10})).status_code == 403
    grant = (
        (
            await c.post(
                "permissions/grants",
                json={"resource_type": "canvas", "resource_id": cid, "user_id": member["user"]["id"]},
            )
        )
        .raise_for_status()
        .json()["grant_id"]
    )
    (await c.patch(path, headers=auth, json={"position_x": 10})).raise_for_status()
    assert (await c.patch(path, json={"position_x": 20, "expected": {"position_x": 0}})).status_code == 409
    op = uuid.uuid4().hex
    (await c.delete(path, headers=auth, params={"operation_id": op})).raise_for_status()
    assert (await c.post(base + "/nodes/restore", json={"operation_ids": [op]})).status_code == 409
    (await c.delete("permissions/grants/" + grant)).raise_for_status()
    assert (await c.post(base + "/nodes/restore", headers=auth, json={"operation_ids": [op]})).status_code == 403
    spec, _ = normalize_timeline_spec({"video_clips": [{"clip_id": "c", "node_id": n, "in_sec": 0, "out_sec": 1}]})
    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await persist_timeline_render_result(
                db=db,
                canvas_id=cid,
                requester_user_id=member["user"]["id"],
                mp4_bytes=b"test",
                duration_sec=1,
                width=16,
                height=9,
                ratio="16:9",
                spec=spec,
                save_mode="new_node",
                storage=LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "storage"))),
            )
        assert exc.value.status_code == 403
    assert not list(tmp_path.rglob("*.mp4"))


async def test_progress_stream_does_not_deliver_other_users_private_files(graph, monkeypatch):
    c, base, _, _, uid = graph

    async def stream(canvas_id, last_event_id):
        for idx, owner in enumerate(("other", uid)):
            yield (
                f"{idx + 1}-0",
                {
                    "type": "timeline.render_progress",
                    "canvas_id": canvas_id,
                    "data": {"user_id": owner, "kind": "bundle", "result": {"url": f"/{owner}.zip"}},
                },
            )

    monkeypatch.setattr("app.api.v1.events.stream_canvas_events", stream)
    monkeypatch.setattr("app.api.v1.events._is_user_revocation_flagged", lambda *a: asyncio.sleep(0, result=False))
    events = (await c.get(base + "/events?last_event_id=0-0")).raise_for_status().text
    assert f"/{uid}.zip" in events
    assert "other.zip" not in events


async def test_render_recovery_keeps_referenced_and_unrelated_files(graph, monkeypatch, tmp_path):
    import time
    from types import SimpleNamespace

    from app.core.config import Settings
    from app.models.asset import Asset
    from app.storage.local import LocalStorageProvider
    from app.storage.media import recover_render_uploads, track_render

    _, base, factory, _, _ = graph
    files = {}

    async def add(k, items):
        files.update(items)

    async def remove(k, item):
        files.pop(item, None)

    async def find(k, lo, hi, **kwargs):
        return [key for key, score in files.items() if score <= hi]

    redis = SimpleNamespace(zadd=add, zrem=remove, zrangebyscore=find)
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    root = tmp_path / "uploads"
    store = LocalStorageProvider(Settings(storage_local_root=str(root)))
    cid = base.split("/")[-1]
    saved, orphan, recent = [
        store.build_object_key(category=f"canvas/{cid}/timeline_renders", filename="movie.mp4") for _ in range(3)
    ]
    unrelated = "images/original.mp4"
    for key in (saved, orphan, recent, unrelated):
        await store.put_bytes(b"media", object_key=key, content_type="video/mp4")
        await track_render(store, key)
        if key != recent:
            files[key] = time.time() - 90000
    async with factory() as db:
        db.add(
            Asset(
                canvas_id=cid,
                media_type="video",
                storage_provider=store.name,
                object_key=saved,
                public_url=store.get_public_url(saved),
            )
        )
        await db.commit()
    assert await recover_render_uploads(store, factory) == 1
    assert await recover_render_uploads(store, factory) == 0
    assert not (root / orphan).exists()
    assert all((root / key).is_file() for key in (recent, saved, unrelated))
    assert list(files) == [recent]


@pytest.mark.parametrize("sort", ["created_desc", "created_asc", "updated_desc"])
async def test_workspace_order_and_cursor_scope(graph, sort):
    c, base, factory, _, uid = graph
    now = datetime.now(UTC)
    async with factory() as db:
        for i in range(7):
            db.add(
                Canvas(
                    user_id=uid,
                    title=f"Group%_{i}",
                    space_type="personal",
                    created_at=now - timedelta(days=i // 2),
                    updated_at=now + timedelta(days=i // 2),
                )
            )
        db.add(Canvas(user_id=uid, title="GroupXX", space_type="personal"))
        await db.commit()
    params = dict(
        space_type="personal",
        sort=sort,
        limit=3,
        include_total=True,
        include_threads=False,
        root_only=True,
        search="gRoUp%_",
    )
    col = "updated_at" if sort == "updated_desc" else "created_at"
    rows = []
    for length in [3, 3, 1]:
        result = (await c.get("canvases", params=params)).raise_for_status()
        assert result.headers["X-Total-Count"] == "7"
        page = result.json()
        assert len(page) == length and all(not r["threads"] for r in page)
        rows.extend((r[col], r["id"]) for r in page)
        params["before_" + col] = page[-1][col]
        params["before_id"] = page[-1]["id"]
    assert len(set(rows)) == 7
    assert rows == sorted(rows, reverse=sort != "created_asc")
    params["sort"] = "created_desc" if col == "updated_at" else "updated_desc"
    assert (await c.get("canvases", params=params)).status_code == 400
    del params["before_" + col]
    assert (await c.get("canvases", params=params)).status_code == 400


@pytest.fixture
async def manual(graph, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.api.v1 import nodes
    from app.orchestration import direct_runner
    from app.workers import arq_worker

    c, base, factory, _, user = graph
    node = (await _node(c, base))["id"]
    pool = AsyncMock()
    monkeypatch.setattr(nodes, "get_arq_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(nodes, "is_node_locked", AsyncMock(return_value=False))
    monkeypatch.setattr(nodes, "require_user_credentials_for_generation", lambda *a, **kw: None)
    monkeypatch.setattr(arq_worker, "get_session_factory", lambda: factory)
    monkeypatch.setattr(direct_runner, "acquire_node_lock", AsyncMock(return_value="token"))
    monkeypatch.setattr(direct_runner, "release_node_lock", AsyncMock(return_value=True))

    async def sandbox(**kwargs):
        kwargs["allow_sandbox"] = True
        return await direct_runner.execute_node_directly(**kwargs)

    monkeypatch.setattr(arq_worker, "execute_node_directly", sandbox)

    async def submit(request="first", prompt="hello"):
        return await c.post(
            f"nodes/{node}/execute-direct",
            json={"model": "deepseek:deepseek-flash", "request_id": request, "prompt": prompt},
        )

    async def run(index=0):
        delivery = pool.enqueue_job.await_args_list[index]
        options = {k: v for k, v in delivery.kwargs.items() if k != "_job_id"}
        return await arq_worker.job_execute_node_direct({}, *delivery.args[1:], **options)

    async def statuses(keys="first"):
        return (await c.get(f"{base}/direct-jobs", params={"requests": keys})).raise_for_status().json()

    return SimpleNamespace(
        c=c, base=base, factory=factory, node=node, user=user, pool=pool, submit=submit, run=run, statuses=statuses
    )


async def test_manual_duplicate_receipt_and_exact_result(manual):
    m = manual
    first = (await m.submit()).raise_for_status().json()
    assert first["status"] == "queued"
    assert (await m.submit()).json() == first
    assert (await m.submit(prompt="other")).status_code == 409
    assert (await m.submit("other")).status_code == 409
    assert m.pool.enqueue_job.await_count == 1
    assert (await m.run())["status"] == "done"
    assert (await m.run())["status"] == "skipped"
    assert (await m.submit()).json()["status"] == "done"
    assert (await m.statuses())["first"]["status"] == "done"
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        node.output = {"text": "other output"}
        await db.commit()
    assert (await m.statuses())["first"]["status"] == "superseded"


async def test_manual_ambiguous_queue_does_not_spend_or_cancel_next(manual):
    m = manual
    m.pool.enqueue_job.side_effect = TimeoutError
    assert (await m.submit()).status_code == 503
    m.pool.enqueue_job.side_effect = None
    assert (await m.submit("next")).status_code == 202
    assert (await m.run())["status"] == "skipped"
    assert (await m.statuses("next"))["next"]["status"] == "queued"


async def test_manual_cancel_survives_redis_loss_and_redelivery(manual, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from app.api.v1 import runs

    m = manual
    assert (await m.submit()).status_code == 202
    publish = AsyncMock()
    monkeypatch.setattr(runs, "_safe_publish", publish)
    monkeypatch.setattr(runs, "get_redis", Mock(side_effect=ConnectionError))
    cancel = await m.c.post(f"{m.base}/nodes/{m.node}/cancel-generation")
    assert cancel.raise_for_status().json()["status"] == "cancelled"
    data = publish.await_args.args[1].data
    assert data["direct_job_id"] == (await m.statuses())["first"]["job_id"]
    assert data["direct_job_created_us"] > 0
    assert (await m.run())["status"] == "skipped"
    assert (await m.statuses())["first"]["status"] == "cancelled"


async def test_manual_edited_input_or_revoked_permission_blocks_provider(manual, monkeypatch):
    from unittest.mock import AsyncMock

    from app.workers import arq_worker

    m = manual
    ref = (await _node(m.c, m.base, output={"text": "before"}))["id"]
    (await m.c.post(m.base + "/edges", json={"source_node_id": ref, "target_node_id": m.node})).raise_for_status()
    assert (await m.submit()).status_code == 202
    async with m.factory() as db:
        upstream = await db.get(CanvasNode, ref)
        upstream.output = {"text": "changed"}
        await db.commit()
    runner = AsyncMock()
    monkeypatch.setattr(arq_worker, "execute_node_directly", runner)
    assert (await m.run())["status"] == "failed"
    assert (await m.submit("next")).status_code == 202
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        node.config = {**node.config, "locked": True}
        await db.commit()
    assert (await m.run(1))["status"] == "failed"
    runner.assert_not_called()


@pytest.mark.parametrize("running", [False, True])
async def test_manual_expiry_fences_delayed_messages_and_late_commits(manual, running):
    from app.models.direct_job import DirectJob
    from app.services import direct_jobs

    m = manual
    job_id = (await m.submit()).raise_for_status().json()["job_id"]
    async with m.factory() as db:
        if running:
            assert await direct_jobs.claim(db, job_id, m.node, m.user)
        job = await db.get(DirectJob, job_id)
        job.deadline = datetime.now(UTC) - timedelta(minutes=1)
        await db.commit()
        assert await direct_jobs.recover(db) >= 1
        assert not await direct_jobs.finish(db, await db.get(CanvasNode, m.node), job_id)
        await db.rollback()
    assert (await m.run())["status"] == "skipped"
    assert (await m.statuses())["first"]["status"] == "failed"


@pytest.mark.skipif(os.getenv("LUMEN_TEST_POSTGRES") != "1", reason="requires disposable PostgreSQL")
async def test_manual_racing_queues_and_worker_claims(manual):
    from app.services import direct_jobs

    m = manual
    responses = await asyncio.gather(*(m.submit() for _ in range(5)))
    assert {r.status_code for r in responses} == {202}
    assert len({r.json()["job_id"] for r in responses}) == 1
    assert m.pool.enqueue_job.await_count == 1
    job_id = responses[0].json()["job_id"]

    async def attempt():
        async with m.factory() as db:
            return await direct_jobs.claim(db, job_id, m.node, m.user) is not None

    assert sum(await asyncio.gather(*(attempt() for _ in range(4)))) == 1


async def test_manual_lost_enqueue_ack_after_claim_keeps_the_original_job(manual):
    from app.services import direct_jobs

    m = manual

    async def timeout(*args, **kw):
        async with m.factory() as db:
            assert await direct_jobs.claim(db, kw["direct_job_id"], m.node, m.user)
        raise TimeoutError

    m.pool.enqueue_job.side_effect = timeout
    response = (await m.submit()).raise_for_status().json()
    assert response["status"] == "running"
    assert (await m.submit()).json() == response
    assert m.pool.enqueue_job.await_count == 1


async def test_manual_cancellation_wins_before_commit_and_no_stale_error_after_restart(manual, monkeypatch):
    from app.services import direct_jobs
    from app.workers import arq_worker

    m = manual
    first = (await m.submit()).raise_for_status().json()["job_id"]
    started, release = asyncio.Event(), asyncio.Event()

    async def provider(**kw):
        started.set()
        await release.wait()
        assert await kw["cancel_check"]()
        raise RuntimeError("late provider error")

    monkeypatch.setattr(arq_worker, "execute_node_directly", provider)
    task = asyncio.create_task(m.run())
    try:
        await asyncio.wait_for(started.wait(), 5)
        (await m.c.post(f"{m.base}/nodes/{m.node}/cancel-generation")).raise_for_status()
        assert (await m.submit("next")).status_code == 202
    finally:
        release.set()
    assert (await task)["status"] == "cancelled"
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        assert node.status == "queued"
        assert not await direct_jobs.finish(db, node, first)
    states = await m.statuses("first,next")
    assert states["first"]["status"] == "cancelled" and states["next"]["status"] == "queued"


async def test_manual_upstream_result_must_still_belong_to_this_group(manual):
    m = manual
    (await m.submit()).raise_for_status()
    assert (await m.run())["status"] == "done"
    child = (await _node(m.c, m.base))["id"]
    (await m.c.post(m.base + "/edges", json={"source_node_id": m.node, "target_node_id": child})).raise_for_status()
    path = f"nodes/{child}/execute-direct"
    payload = {
        "model": "deepseek:deepseek-flash",
        "prompt": "next",
        "request_id": "downstream",
        "parent_requests": {m.node: "unknown"},
    }
    assert (await m.c.post(path, json=payload)).status_code == 409
    payload["parent_requests"] = {m.node: "first"}
    assert (await m.c.post(path, json=payload)).status_code == 202
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        node.output = {"text": "a different version"}
        await db.commit()
    assert (await m.run(1))["status"] == "failed"


async def test_manual_permission_revoked_between_enqueue_and_claim(manual, monkeypatch):
    from unittest.mock import AsyncMock

    from app.models.user import User
    from app.workers import arq_worker

    m = manual
    (await m.submit()).raise_for_status()
    async with m.factory() as db:
        owner = await db.get(User, m.user)
        owner.is_active = False
        await db.commit()
    runner = AsyncMock()
    monkeypatch.setattr(arq_worker, "execute_node_directly", runner)
    assert (await m.run())["status"] == "failed"
    runner.assert_not_called()


async def test_text_save_checks_original_even_with_same_version(graph):
    c, base, _, _, _ = graph
    node = (await _node(c, base, output={"text": "original", "active_version": 1}))["id"]
    path = f"{base}/nodes/{node}"
    patch = {"expected": {"output_text": "original", "active_version": 1}, "output": {"text": "accepted"}}
    assert (await c.patch(path, json=patch)).status_code == 200
    patch["output"] = {"text": "late edit"}
    assert (await c.patch(path, json=patch)).status_code == 409
    assert (await c.get(base)).json()["nodes"][0]["output"]["text"] == "accepted"


@pytest.mark.skipif(os.getenv("LUMEN_TEST_POSTGRES") != "1", reason="requires disposable PostgreSQL and Redis")
async def test_manual_real_queue_round_trip_and_redelivery(manual, monkeypatch):
    from unittest.mock import AsyncMock

    from arq import create_pool, func
    from arq.connections import RedisSettings
    from arq.worker import Worker

    from app.api.v1 import nodes
    from app.core.config import get_settings
    from app.core.redis import acquire_node_lock, release_node_lock
    from app.orchestration import direct_runner
    from app.workers import arq_worker

    m = manual
    queue = "test:direct:" + uuid.uuid4().hex
    pool = await create_pool(RedisSettings.from_dsn(get_settings().redis_url), default_queue_name=queue)
    monkeypatch.setattr(nodes, "get_arq_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(direct_runner, "acquire_node_lock", acquire_node_lock)
    monkeypatch.setattr(direct_runner, "release_node_lock", release_node_lock)
    worker = Worker(
        [func(arq_worker.job_execute_node_direct, max_tries=1)],
        redis_pool=pool,
        queue_name=queue,
        handle_signals=False,
        burst=True,
        poll_delay=0.05,
    )
    try:
        first = (await m.submit()).raise_for_status().json()
        assert (await m.submit()).json() == first
        assert await pool.zcard(queue) == 1
        await asyncio.wait_for(worker.async_run(), 15)
        assert worker.jobs_complete == 1 and worker.jobs_failed == 0
        assert (await m.statuses())["first"]["status"] == "done"
        assert (await m.submit()).json()["job_id"] == first["job_id"]
        assert await pool.zcard(queue) == 0
    finally:
        await worker.close()
        await pool.aclose()


async def test_manual_cancel_during_generation_suppresses_late_progress(manual, monkeypatch):
    from types import SimpleNamespace

    from app.orchestration import direct_runner

    m = manual
    progress = []
    cancelled = False

    async def capture(canvas_id, event):
        if event.type == "node.status" and event.data["status"] == "generating":
            progress.append(event.data["progress"])
        return True

    async def cancel_during_sandbox(delay):
        nonlocal cancelled
        if not cancelled and progress:
            cancelled = True
            (await m.c.post(f"{m.base}/nodes/{m.node}/cancel-generation")).raise_for_status()

    clock = SimpleNamespace(**vars(asyncio))
    clock.sleep = cancel_during_sandbox
    monkeypatch.setattr(direct_runner, "asyncio", clock)
    monkeypatch.setattr(direct_runner, "_safe_publish", capture)
    assert (await m.submit()).status_code == 202
    assert (await m.run())["status"] == "cancelled"
    assert cancelled and progress == [15]
    assert (await m.statuses())["first"]["status"] == "cancelled"


async def test_manual_duplicate_during_lock_check_returns_first_receipt(manual, monkeypatch):
    from app.api.v1 import nodes

    m = manual
    submitted = None

    async def locked(*args, **kwargs):
        nonlocal submitted
        if submitted is not None:
            return False
        submitted = {}
        submitted = (await m.submit()).raise_for_status().json()
        return True

    monkeypatch.setattr(nodes, "is_node_locked", locked)
    response = await m.submit()
    assert response.status_code == 202 and response.json() == submitted
    assert m.pool.enqueue_job.await_count == 1


async def test_manual_change_between_validation_and_reservation(manual, monkeypatch):
    from app.api.v1 import nodes

    m = manual

    async def change_config(*args, **kwargs):
        async with m.factory() as db:
            node = await db.get(CanvasNode, m.node)
            node.config = {**node.config, "prompt": "later"}
            await db.commit()
        return False

    monkeypatch.setattr(nodes, "is_node_locked", change_config)
    assert (await m.submit()).status_code == 409
    m.pool.enqueue_job.assert_not_called()


async def test_manual_prompt_changed_after_prepare_blocks_dispatch(manual, monkeypatch):
    from unittest.mock import Mock

    from app.orchestration import direct_runner

    m = manual

    async def change_config(canvas_id, event):
        if event.type == "node.status" and event.data.get("progress") == 15:
            async with m.factory() as db:
                node = await db.get(CanvasNode, m.node)
                node.config = {**node.config, "prompt": "edited after preparation"}
                await db.commit()
        return True

    generate = Mock(return_value="obsolete")
    monkeypatch.setattr(direct_runner, "_safe_publish", change_config)
    monkeypatch.setattr(direct_runner, "synthesize_sandbox_text", generate)
    assert (await m.submit()).status_code == 202
    assert (await m.run())["status"] == "failed"
    generate.assert_not_called()
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        assert node.config["prompt"] == "edited after preparation"
        assert not node.output.get("text")


async def test_manual_worker_keeps_success_after_post_commit_error(manual, monkeypatch):
    from unittest.mock import AsyncMock

    from app.orchestration import direct_runner

    m = manual
    monkeypatch.setattr(direct_runner, "_safe_publish", AsyncMock(return_value=True))
    monkeypatch.setattr(direct_runner, "acknowledge_sync", AsyncMock(side_effect=RuntimeError("late failure")))
    assert (await m.submit()).status_code == 202
    result = await m.run()
    assert (await m.statuses())["first"]["status"] == "done"
    assert result["status"] == "done"


async def test_manual_worker_does_not_relock_a_committed_node(manual, monkeypatch):
    from unittest.mock import AsyncMock

    from app.services import direct_jobs

    m = manual
    assert (await m.submit()).status_code == 202
    terminate = AsyncMock(wraps=direct_jobs.terminate)
    monkeypatch.setattr(direct_jobs, "terminate", terminate)
    assert (await m.run())["status"] == "done"
    terminate.assert_not_awaited()


@pytest.mark.parametrize(
    "interrupt",
    [
        None,
        "lost_preparing",
        "edit_before_send",
        "cancel",
        "source",
        "revoke",
        "lost",
        "finish",
        "commit",
        "publish",
        "ack",
    ],
)
async def test_manual_generation_boundaries(manual, monkeypatch, interrupt):
    """Exercise the real worker with one synthetic paid call and independent observers."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.config import get_settings
    from app.orchestration import direct_runner
    from app.providers.base import TextGenerationResult
    from app.services import direct_jobs
    from app.workers import arq_worker

    m = manual
    events = []
    leases = []
    pending = []
    visible_results = []
    if interrupt == "source":
        source_id = (await _node(m.c, m.base, output={"text": "upstream"}))["id"]
        (
            await m.c.post(m.base + "/edges", json={"source_node_id": source_id, "target_node_id": m.node})
        ).raise_for_status()
    node_lease = direct_runner.NodeLease
    claim, prepare, check, finish = direct_jobs.claim, direct_jobs.prepare, direct_jobs.check_inputs, direct_jobs.finish
    reserve, acknowledge = direct_runner.reserve_sync, direct_runner.acknowledge_sync
    commit = AsyncSession.commit

    def capture_lease(*args):
        lease = node_lease(*args)
        leases.append(lease)
        return lease

    async def claimed(*args, **kwargs):
        result = await claim(*args, **kwargs)
        if result:
            events.append("claim")
        return result

    async def prepared(*args, **kwargs):
        value = await prepare(*args, **kwargs)
        events.append("prepare")
        if interrupt == "lost_preparing":
            leases[0].lost.set()
        return value

    async def checked(*args, **kwargs):
        events.append("guard" if kwargs.get("expected_config") else "validate")
        return await check(*args, **kwargs)

    async def edit_prompt():
        async with m.factory() as other:
            node = await other.get(CanvasNode, m.node)
            node.config = {**node.config, "prompt": "next"}
            await other.commit()

    async def begin(**kwargs):
        events.append("audit")
        if interrupt == "edit_before_send":
            await edit_prompt()
        if interrupt == "cancel":
            (await m.c.post(f"{m.base}/nodes/{m.node}/cancel-generation")).raise_for_status()
        return SimpleNamespace(bind=nullcontext, finish=audit_finish)

    audit_finish = AsyncMock()

    async def generate(req):
        events.append("submit")
        assert req.prompt.startswith("hello")
        if interrupt == "source":
            assert "upstream" in req.prompt
            async with m.factory() as other:
                src = await other.get(CanvasNode, source_id)
                src.output = {"text": "different"}
                await other.commit()
        if interrupt == "revoke":
            from app.models.user import User

            async with m.factory() as other:
                owner = await other.get(User, m.user)
                owner.is_active = False
                await other.commit()
        await edit_prompt()
        events.append("result")
        return TextGenerationResult("deepseek", "fake", "answer", usage={"total_tokens": 9})

    async def finished(db, node, job_id):
        events.append("finish")
        if interrupt == "finish":
            return False
        ok = await finish(db, node, job_id)
        if interrupt == "lost":
            leases[0].lost.set()
        return ok

    def reserved(db, canvas_id):
        events.append("reserve")
        pending.append(reserve(db, canvas_id))
        return pending[0]

    async def committed(db):
        if pending and pending[0] in db.new:
            if interrupt == "commit":
                raise RuntimeError("injected commit failure")
            await commit(db)
            events.append("commit")
        else:
            await commit(db)

    async def publish(canvas_id, event):
        if event.type == "node.output":
            events.append("publish")
            assert event.data["prompt"] == "next"
            assert event.data["output"]["prompt"] == "hello"
            async with m.factory() as other:
                assert (await other.get(CanvasNode, m.node)).output["text"] == "answer"
                assert await other.get(CanvasSyncRequest, pending[0].id)
            visible_results.append(event.data["output"]["text"])
            return interrupt != "publish"
        return True

    async def acknowledged(db, request):
        events.append("ack")
        if interrupt == "ack":
            raise RuntimeError("injected late failure")
        await acknowledge(db, request)

    provider = SimpleNamespace(provider_name="deepseek", generate_text=generate)
    models = SimpleNamespace(
        settings=get_settings().model_copy(update={"deepseek_api_key": "fake"}),
        resolve_agent_llm=lambda spec: (provider, "fake"),
    )
    monkeypatch.setattr(arq_worker, "resolve_user_registry", AsyncMock(return_value=models))
    monkeypatch.setattr(direct_runner, "NodeLease", capture_lease)
    monkeypatch.setattr(direct_runner, "begin_audit", begin)
    monkeypatch.setattr(direct_jobs, "claim", claimed)
    monkeypatch.setattr(direct_jobs, "prepare", prepared)
    monkeypatch.setattr(direct_jobs, "check_inputs", checked)
    monkeypatch.setattr(direct_jobs, "finish", finished)
    monkeypatch.setattr(direct_runner, "reserve_sync", reserved)
    monkeypatch.setattr(AsyncSession, "commit", committed)
    monkeypatch.setattr(direct_runner, "_safe_publish", publish)
    monkeypatch.setattr(direct_runner, "acknowledge_sync", acknowledged)
    assert (await m.submit()).status_code == 202
    outcome = await m.run()
    assert (await m.run())["status"] == "skipped"
    assert len(leases) == 1 and leases[0].renewal.done()
    direct_runner.release_node_lock.assert_awaited_once()
    if interrupt == "lost_preparing":
        assert events[-1] == "prepare" and "submit" not in events
        async with m.factory() as db:
            assert (await db.get(CanvasNode, m.node)).config.get("prompt") != "hello"
        return
    assert events.index("claim") < events.index("prepare") < events.index("guard") < events.index("audit")
    if interrupt == "revoke":
        from app.models.direct_job import DirectJob

        async with m.factory() as db:
            status = await db.scalar(select(DirectJob.status).where(DirectJob.node_id == m.node))
    else:
        status = (await m.statuses())["first"]["status"]
    audit_finish.assert_awaited_once()
    if interrupt in ("edit_before_send", "cancel"):
        assert "submit" not in events and "finish" not in events
        assert status == ("cancelled" if interrupt == "cancel" else "failed")
        assert audit_finish.await_args.kwargs["status"] == status
        return
    assert events.count("submit") == 1
    assert events.index("audit") < events.index("guard", events.index("audit")) < events.index("submit")
    assert events.index("submit") < events.index("result")
    if interrupt in ("source", "revoke"):
        assert outcome["status"] == status == "failed"
        assert "finish" not in events and "publish" not in events
        async with m.factory() as db:
            assert not (await db.get(CanvasNode, m.node)).output.get("text")
        return
    assert events.index("result") < events.index("finish")
    assert audit_finish.await_args.kwargs["usage"] == {"total_tokens": 9}
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        assert node.config["prompt"] == "next"
        if interrupt in ("finish", "commit", "lost"):
            assert "commit" not in events and "publish" not in events and "ack" not in events
            assert status in ("failed", "cancelled") and not node.output.get("text")
            return
        assert outcome["status"] == status == "done"
        assert visible_results == ["answer"] and outcome["output"]["text"] == "answer"
        assert node.output["text"] == "answer" and len(node.output["versions"]) == 1
        assert events.index("finish") < events.index("reserve") < events.index("commit") < events.index("publish")
        assert ("ack" in events) == (interrupt != "publish")
        assert (await db.get(CanvasSyncRequest, pending[0].id) is not None) == (interrupt in ("publish", "ack"))


@pytest.mark.parametrize("interruption", ["none", "cancel", "commit_failed", "ack_lost"])
async def test_manual_image_and_asset_share_the_completion_transaction(manual, monkeypatch, tmp_path, interruption):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.core.config import Settings
    from app.models.asset import Asset
    from app.orchestration import direct_runner
    from app.providers import MediaGenerationResult, ModelRegistry
    from app.services import direct_jobs
    from app.storage.local import LocalStorageProvider
    from app.workers import arq_worker

    m = manual
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        node.node_type = "image"
        canvas_id = node.canvas_id
        await db.commit()

    settings = Settings(storage_local_root=str(tmp_path / "assets"), volcengine_ark_api_key="fake")
    storage = LocalStorageProvider(settings)
    registry = ModelRegistry(settings)
    model = "doubao-seedream-5-5-261028"
    provider = SimpleNamespace(
        provider_name="volcengine",
        generate_image=AsyncMock(
            return_value=MediaGenerationResult(
                "volcengine", model, media_bytes=b'<svg xmlns="http://www.w3.org/2000/svg"/>', mime_type="image/svg+xml"
            )
        ),
    )
    audit = SimpleNamespace(bind=nullcontext, finish=AsyncMock())
    publish = AsyncMock(return_value=True)
    monkeypatch.setattr(registry, "resolve_image", lambda spec: (provider, model))
    monkeypatch.setattr(arq_worker, "resolve_user_registry", AsyncMock(return_value=registry))
    monkeypatch.setattr(arq_worker, "get_storage_provider", lambda: storage)
    monkeypatch.setattr(direct_runner, "begin_audit", AsyncMock(return_value=audit))
    monkeypatch.setattr(direct_runner, "_safe_publish", publish)
    finish = direct_jobs.finish
    observed = []

    async def record_finish(db, node, job_id):
        ok = await finish(db, node, job_id)
        await db.flush()
        asset = await db.get(Asset, node.output["asset_id"])
        observed.append((asset.id, asset.meta["user_id"], asset.meta["source_node_id"]))
        if interruption in ("commit_failed", "ack_lost"):
            original = db.commit

            async def interrupt_commit():
                db.commit = original
                if interruption == "ack_lost":
                    await original()
                raise ConnectionError("lost commit response")

            db.commit = interrupt_commit
        return ok and interruption != "cancel"

    monkeypatch.setattr(direct_jobs, "finish", record_finish)
    response = await m.c.post(
        f"nodes/{m.node}/execute-direct", json={"model": f"volcengine:{model}", "request_id": "first", "prompt": "test"}
    )
    assert response.status_code == 202
    result = await m.run()
    assert len(observed) == 1 and observed[0][1:] == (m.user, m.node)
    provider.generate_image.assert_awaited_once()
    assert audit.finish.await_args.kwargs["status"] == "success"
    rollback = interruption in ("cancel", "commit_failed")
    assert result["status"] == {"cancel": "cancelled", "commit_failed": "failed"}.get(interruption, "done")
    assert [c.args[1].type for c in publish.await_args_list].count("node.output") == int(interruption == "none")
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        assets = list(await db.scalars(select(Asset.id).where(Asset.canvas_id == canvas_id)))
        canvas = await db.get(Canvas, canvas_id)
        assert (canvas.cover_url or None) == (node.output["url"] if interruption == "none" else None)
        assert assets == ([] if rollback else [observed[0][0]])
        assert len([p for p in storage.root.rglob("*") if p.is_file()]) == (0 if rollback else 1)
        assert node.output.get("asset_id") == (None if rollback else observed[0][0])


@pytest.mark.parametrize("stop", ["before_send", "during_stage", "after_land"])
async def test_agent_stop_at_dispatch_and_write_boundaries(manual, monkeypatch, stop):
    """Redis can lag the task row while an audit insert or a canvas lock is pending."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.core import redis
    from app.core.config import Settings
    from app.models.task import TaskItem
    from app.orchestration import direct_runner
    from app.providers import ModelRegistry, TextGenerationResult

    m = manual
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        run = AgentRun(canvas_id=node.canvas_id, goal="test", status="waiting_generation")
        db.add(run)
        await db.flush()
        task = TaskItem(
            canvas_id=node.canvas_id,
            run_id=run.id,
            target_node_id=node.id,
            title="test",
            assigned_agent="text_agent",
            instruction="test",
            status="running",
        )
        db.add(task)
        await db.commit()
        run_id, task_id = run.id, task.id

    async def stop_task():
        async with m.factory() as other:
            row = await other.get(TaskItem, task_id)
            if stop == "after_land":
                row.result_payload = {"stop_after_land": True}
            else:
                row.status = "cancelled"
            await other.commit()

    async def begin(**kwargs):
        if stop == "before_send":
            await stop_task()
        return SimpleNamespace(bind=nullcontext, finish=AsyncMock())

    stage = direct_runner.stage_result

    async def staging(**kwargs):
        if stop != "before_send":
            await stop_task()
        return await stage(**kwargs)

    models = ModelRegistry(Settings(deepseek_api_key="fake"))
    provider = SimpleNamespace(
        provider_name="deepseek",
        generate_text=AsyncMock(return_value=TextGenerationResult("deepseek", "fake", "answer")),
    )
    monkeypatch.setattr(models, "resolve_agent_llm", lambda spec: (provider, "fake"))
    monkeypatch.setattr(direct_runner, "stage_result", staging)
    monkeypatch.setattr(direct_runner, "begin_audit", begin)
    publish = AsyncMock(return_value=True)
    monkeypatch.setattr(direct_runner, "_safe_publish", publish)
    monkeypatch.setattr(redis, "is_task_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(redis, "is_run_cancelled", AsyncMock(return_value=False))
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        execution = direct_runner.execute_node_directly(
            db=db,
            node=node,
            prompt="hello",
            models=models,
            storage=AsyncMock(),
            model_spec="deepseek:deepseek-flash",
            execution_mode="agent",
            run_id=run_id,
            task_id=task_id,
        )
        if stop == "after_land":
            assert (await execution)["text"] == "answer"
        else:
            with pytest.raises(direct_runner.ExecutionCancelledError):
                await execution
    assert provider.generate_text.await_count == int(stop != "before_send")
    outputs = [call.args[1] for call in publish.await_args_list if call.args[1].type == "node.output"]
    assert [event.data.get("graceful_landed") for event in outputs] == ([True] if stop == "after_land" else [])
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        assert node.output.get("text") == ("answer" if stop == "after_land" else None)


@pytest.mark.parametrize(
    "change", ["new_voice", "new_card_reference", "new_folder_voice", "folder_unchanged", "new_video", "cleared_video"]
)
async def test_audio_result_does_not_revert_edits_while_waiting(manual, tmp_path, change):
    from app.core.config import Settings
    from app.models.folder import CanvasFolder
    from app.orchestration.direct_inputs import GenerationInput
    from app.orchestration.direct_result import AudioOutput, Candidate, VoiceResolution, stage_result
    from app.orchestration.voice_backfill import VoiceCardSnapshot
    from app.storage.local import LocalStorageProvider

    m = manual
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        node.node_type = "audio"
        canvas = await db.get(Canvas, node.canvas_id)
        card = {"id": "speaker", "name": "speaker", "voice_reference_audio_url": "https://example.com/speech.wav"}
        folder = None
        if change in ("new_folder_voice", "folder_unchanged"):
            folder = CanvasFolder(user_id=m.user, settings={"character_cards": [card]})
            db.add(folder)
            await db.flush()
            canvas.folder_id = folder.id
        else:
            canvas.settings = {"character_cards": [card]}
        node.config = {"model": "speech", "params": {}}
        snapshot = VoiceCardSnapshot.capture(canvas, folder)
        old_output = {"derived_dubbed_video_node_id": "old"}
        node.output = old_output
        await db.commit()
        inputs = GenerationInput(
            prompt="test",
            model_spec="speech",
            params={},
            owner_user_id=m.user,
            watermark=False,
            prev_output=old_output,
            next_version=1,
        )
        voice = None
        if change in ("new_voice", "new_card_reference", "new_folder_voice", "folder_unchanged"):
            voice = VoiceResolution(
                clone_id="generated",
                row=None,
                source_url=card["voice_reference_audio_url"],
                model_spec="speech",
                upstream_url="",
                explicit_url="",
                param_url="",
                upstream_title="",
                migrated=True,
                mismatched=False,
                dashscope=True,
                from_card=False,
                connected=False,
            )
        audio = AudioOutput(duration=1, suppress_fallback=False, purpose="voice", voice=voice)
        result = Candidate(entry={"url": "test.wav"}, summary="done", provider_name="fake", audio=audio)
        async with m.factory() as other:
            target = await other.get(CanvasNode, node.id)
            if change == "new_voice":
                target.config = {"model": "speech", "params": {"voice_id": "next"}}
            elif change == "new_folder_voice":
                latest = await other.get(CanvasFolder, folder.id)
                latest.settings = {"character_cards": [{**card, "voice_id": "chosen"}]}
            elif change == "new_card_reference":
                latest = await other.get(Canvas, canvas.id)
                latest.settings = {
                    "character_cards": [{**card, "voice_reference_audio_url": "https://example.com/new.wav"}]
                }
            elif change != "folder_unchanged":
                target.output = {"derived_dubbed_video_node_id": "new"} if change == "new_video" else {}
            await other.commit()
        await db.refresh(node)
        storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "storage")))
        staged = await stage_result(
            db=db,
            node=node,
            canvas=canvas,
            storage=storage,
            inputs=inputs,
            candidate=result,
            voice_cards=snapshot,
            is_ark_audio_15=False,
            requester_user_id=m.user,
            execution_mode="manual",
            matched_cards=[card],
        )
        if change == "folder_unchanged":
            assert staged.folder_cards[1][0]["voice_clone_id"] == "generated"
        elif change == "new_folder_voice":
            assert staged.folder_cards is None
            assert folder.settings["character_cards"][0]["voice_id"] == "chosen"
            assert not folder.settings["character_cards"][0].get("voice_clone_id")
        elif change in ("new_voice", "new_card_reference"):
            assert staged.canvas_cards is None
            assert not canvas.settings["character_cards"][0].get("voice_clone_id")
        else:
            assert staged.output.get("derived_dubbed_video_node_id") == ("new" if change == "new_video" else None)


@pytest.mark.parametrize("target_state", ["queued", "other_source", "cleared", "linked", "legacy_edge"])
async def test_dubbed_output_updates_only_current_available_video(manual, target_state):
    from app.models.canvas import CanvasEdge
    from app.orchestration.direct_inputs import GenerationInput
    from app.orchestration.direct_result import AudioOutput, Candidate, stage_result
    from app.storage import get_storage_provider

    m = manual
    async with m.factory() as db:
        audio = await db.get(CanvasNode, m.node)
        audio.node_type = "audio"
        video = CanvasNode(
            canvas_id=audio.canvas_id,
            node_type="video",
            status="done",
            output={"url": "before.mp4", "derived_from_audio_node_id": audio.id},
        )
        db.add(video)
        await db.flush()
        db.add(CanvasEdge(canvas_id=audio.canvas_id, source_node_id=audio.id, target_node_id=video.id))
        link = {} if target_state == "legacy_edge" else {"derived_dubbed_video_node_id": video.id}
        audio.output = link
        await db.commit()
        async with m.factory() as other:
            target = await other.get(CanvasNode, video.id)
            if target_state == "queued":
                target.status = "queued"
            elif target_state == "other_source":
                target.output = {**target.output, "derived_from_audio_node_id": "other"}
            elif target_state == "cleared":
                (await other.get(CanvasNode, audio.id)).output = {}
            await other.commit()
        await db.refresh(audio)
        staged = await stage_result(
            db=db,
            node=audio,
            canvas=await db.get(Canvas, audio.canvas_id),
            storage=get_storage_provider(),
            inputs=GenerationInput(
                prompt="dub",
                model_spec=None,
                params={},
                owner_user_id=m.user,
                watermark=False,
                prev_output=link,
                next_version=1,
            ),
            candidate=Candidate(
                entry={"url": "speech.wav"},
                summary="done",
                provider_name="fake",
                audio=AudioOutput(duration=1, suppress_fallback=True, purpose=None, dubbed_video={"url": "new.mp4"}),
            ),
            voice_cards=None,
            is_ark_audio_15=False,
            requester_user_id=m.user,
            execution_mode="manual",
            matched_cards=[],
        )
        await db.commit()
        await db.refresh(video)
        updated = staged.output["derived_dubbed_video_node_id"]
        if target_state in ("linked", "legacy_edge"):
            assert updated == video.id and video.output["url"] == "new.mp4"
        else:
            assert updated != video.id and video.output["url"] == "before.mp4"
            assert (await db.get(CanvasNode, updated)).output["url"] == "new.mp4"
            if target_state == "queued":
                assert video.status == "queued"


async def test_fresh_access_after_canvas_relocation_ignores_identity_map(graph):
    from fastapi import HTTPException

    from app.api.deps import get_editable_canvas, invalidate_perm_cache

    client, base, factory, _, user_id = graph
    cid = base.split("/")[-1]
    new_owner, _ = await _canvas(client)
    async with factory() as reader:
        old = await get_editable_canvas(reader, cid, user_id)
        await reader.commit()
        async with factory() as writer:
            (await writer.get(Canvas, cid)).user_id = new_owner
            await writer.commit()
        invalidate_perm_cache(reader)
        with pytest.raises(HTTPException) as denied:
            await get_editable_canvas(reader, cid, user_id, for_update=True)
        assert denied.value.status_code == 404
        assert old.user_id == new_owner


async def test_post_commit_work_respects_savepoints_and_early_flush(graph, monkeypatch):
    from app.api.deps import (
        flush_pending_user_revocations,
        queue_run_checkpoint_cleanup,
        queue_user_notification_event,
        queue_user_revocation,
    )
    from app.core import redis
    from app.orchestration import lease

    _, _, factory, _, user_id = graph
    calls = []

    async def record(*args):
        calls.append(args)

    monkeypatch.setattr(redis, "publish_user_revocation", record)
    monkeypatch.setattr(redis, "publish_user_notification_event", record)
    monkeypatch.setattr(lease, "cleanup_run_messages_checkpoints", record)
    async with factory() as db:
        async with db.begin():
            queue_user_revocation(db, user_id, "outer")
            async with db.begin_nested():
                queue_user_notification_event(db, user_id, {"id": "A"})
                queue_run_checkpoint_cleanup(db, "run", [(1, "one")])
            await flush_pending_user_revocations(db)
            assert calls == []
            nested = await db.begin_nested()
            queue_user_revocation(db, user_id, "discard")
            queue_run_checkpoint_cleanup(db, "run", [(2, "discard")])
            await nested.rollback()
            queue_user_notification_event(db, user_id, {"id": "A"})
            queue_run_checkpoint_cleanup(db, "run", [(1, "one"), (3, None)])
        await flush_pending_user_revocations(db)
        await flush_pending_user_revocations(db)
        assert calls == [(user_id, "outer"), (user_id, {"id": "A"}), ("run", [(1, "one"), (3, None)])]
        calls.clear()
        async with db.begin_nested():
            queue_user_revocation(db, user_id, "rolled_back")
        await db.rollback()
        await db.commit()
        await flush_pending_user_revocations(db)
        assert not calls


@pytest.mark.parametrize("commit", [False, True])
async def test_cancel_markers_follow_database_commit(graph, monkeypatch, commit):
    from app.api.deps import cancel_agent_run_in_tx, flush_pending_user_revocations
    from app.core import redis
    from app.models.task import TaskItem

    _, base, factory, _, _ = graph
    calls = []

    async def record(key):
        calls.append(key)

    monkeypatch.setattr(redis, "set_run_cancelled", record)
    monkeypatch.setattr(redis, "set_task_cancelled", record)
    async with factory() as db:
        run = AgentRun(canvas_id=base.split("/")[-1], goal="test", status="running")
        db.add(run)
        await db.flush()
        task = TaskItem(run_id=run.id, canvas_id=run.canvas_id, title="test", instruction="", assigned_agent="video")
        db.add(task)
        await db.commit()
        expected = [run.id, task.id]
        await cancel_agent_run_in_tx(db, run, reason="access_revoked")
        assert not calls
        if commit:
            await db.commit()
        else:
            await db.rollback()
        await flush_pending_user_revocations(db)
        assert calls == (expected if commit else [])


async def test_access_lists_match_single_item_roles_without_per_row_queries(graph):
    from types import SimpleNamespace

    from sqlalchemy import event

    from app.models.collaboration import EditPermissionGrant, EditPermissionRequest
    from app.models.folder import CanvasFolder
    from app.models.team import Team, TeamMember
    from app.services.access_metadata import (
        populate_canvases_access_metadata,
        populate_folders_access_metadata,
        resolve_canvas_permission_metadata,
    )
    from app.services.canvas_access import invalidate_perm_cache, resolve_folder_access

    client, _, factory, _, owner = graph
    member, _ = await _canvas(client)
    outsider, _ = await _canvas(client)
    async with factory() as db:
        team = Team(name="Read roles", owner_id=owner)
        db.add(team)
        await db.flush()
        db.add(TeamMember(team_id=team.id, user_id=member, role="member"))
        folders = [
            CanvasFolder(user_id=member if i == 0 else owner, space_type="team", team_id=team.id, name=str(i))
            for i in range(18)
        ]
        db.add_all(folders)
        await db.flush()
        canvases = [
            Canvas(user_id=owner, space_type="team", team_id=team.id, folder_id=f.id, title=f.name) for f in folders
        ]
        db.add_all(canvases)
        await db.flush()
        db.add(
            EditPermissionGrant(
                resource_type="folder", resource_id=folders[1].id, grantee_user_id=member, granted_by_user_id=owner
            )
        )
        db.add(
            EditPermissionGrant(
                resource_type="canvas", resource_id=canvases[2].id, grantee_user_id=member, granted_by_user_id=owner
            )
        )
        requests = [
            EditPermissionRequest(resource_type=kind, resource_id=res.id, requester_user_id=member, owner_user_id=owner)
            for kind, res in [("canvas", canvases[3]), ("folder", folders[3])]
        ]
        db.add_all(requests)
        await db.commit()
        queries = []

        def count(*args):
            queries.append(args[2])

        engine = db.bind.sync_engine
        event.listen(engine, "before_cursor_execute", count)
        try:
            for uid in (owner, member, outsider):
                invalidate_perm_cache(db)
                queries.clear()
                items = [SimpleNamespace() for _ in canvases]
                rows = [SimpleNamespace() for _ in folders]
                await populate_canvases_access_metadata(db, canvases, items, uid)
                assert len(queries) <= 5
                invalidate_perm_cache(db)
                queries.clear()
                await populate_folders_access_metadata(db, folders, rows, uid)
                assert len(queries) <= 4
                if uid == member:
                    assert [item.access_role for item in items[:4]] == ["owner", "editor", "editor", "viewer"]
                    assert items[3].pending_request_id == requests[0].id
                    assert rows[3].pending_request_id == requests[1].id
                if uid == outsider:
                    assert all(not r.can_edit and not r.pending_request_id for r in items + rows)
                invalidate_perm_cache(db)
                for canvas, item, folder, row in zip(canvases, items, folders, rows, strict=True):
                    assert vars(item) == await resolve_canvas_permission_metadata(db, canvas, uid)
                    assert (row.can_edit, row.access_role) == await resolve_folder_access(db, folder, uid)
        finally:
            event.remove(engine, "before_cursor_execute", count)


async def test_locked_access_preserves_pending_edits_without_flushing(graph):
    from app.api.deps import get_editable_canvas
    from app.services.canvas_access import find_accessible_node

    client, base, factory, _, uid = graph
    cid = base.split("/")[-1]
    node_id = (await _node(client, base))["id"]
    async with factory() as db:
        canvas = await get_editable_canvas(db, cid, uid, load_graph=True)
        node = canvas.nodes[0]
        canvas.title = "edited"
        node.config = {"prompt": "edited"}
        with db.no_autoflush:
            assert await get_editable_canvas(db, cid, uid, for_update=True, load_graph=True) is canvas
            assert await find_accessible_node(db, node_id, uid, fresh=True) == (node, canvas)
            assert await db.scalar(select(Canvas.title).where(Canvas.id == cid)) == "old"
            assert canvas.title == "edited" and node.config == {"prompt": "edited"}
            assert db.is_modified(canvas) and db.is_modified(node)
        await db.commit()
    async with factory() as db:
        assert (await db.get(Canvas, cid)).title == "edited"
        assert (await db.get(CanvasNode, node_id)).config == {"prompt": "edited"}


@pytest.mark.parametrize("reuse_after_close", [False, True])
async def test_folder_lock_rechecks_membership_after_another_session_revokes_it(graph, reuse_after_close):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api.v1.folders import _get_accessible_folder
    from app.models.folder import CanvasFolder
    from app.models.team import Team, TeamMember

    client, _, factory, _, owner = graph
    member, _ = await _canvas(client)
    user = SimpleNamespace(id=member)
    async with factory() as db:
        team = Team(name="Team", owner_id=owner)
        db.add(team)
        await db.flush()
        membership = TeamMember(team_id=team.id, user_id=member, role="member")
        folder = CanvasFolder(user_id=owner, space_type="team", team_id=team.id, name="Project")
        db.add_all([membership, folder])
        await db.commit()
        assert await _get_accessible_folder(db, folder.id, user) is folder
        if reuse_after_close:
            await db.close()
        async with factory() as other:
            await other.delete(await other.get(TeamMember, membership.id))
            await other.commit()
        with pytest.raises(HTTPException) as denied:
            await _get_accessible_folder(db, folder.id, user, for_update=not reuse_after_close)
        assert denied.value.status_code == 404


@pytest.mark.parametrize("stage", ["queued", "running", "done"])
async def test_cross_stage_restore_retains_request_without_reviving_job(manual, stage):
    from app.models.direct_job import DirectJob
    from app.services import direct_jobs

    m = manual
    job_id = (await m.submit()).raise_for_status().json()["job_id"]
    if stage == "done":
        assert (await m.run())["status"] == "done"
    elif stage == "running":
        async with m.factory() as db:
            assert await direct_jobs.claim(db, job_id, m.node, m.user)
    op = uuid.uuid4().hex
    (await m.c.delete(f"{m.base}/nodes/{m.node}", params={"operation_id": op})).raise_for_status()
    (await m.c.post(m.base + "/nodes/restore", json={"operation_ids": [op]})).raise_for_status()
    assert (await m.submit()).status_code == 409
    assert m.pool.enqueue_job.await_count == 1
    assert await m.statuses() == {}
    assert (await m.run())["status"] == "skipped"
    assert (await m.submit("next")).status_code == 202
    async with m.factory() as db:
        assert not await direct_jobs.finish(db, await db.get(CanvasNode, m.node), job_id)
        await direct_jobs.recover(db)
        prior = await db.get(DirectJob, job_id)
        assert prior.node_id is None and prior.status == ("done" if stage == "done" else "cancelled")
        prior.updated_at = datetime.now(UTC) - timedelta(days=8)
        await db.commit()
        await direct_jobs.recover(db)
        assert await db.get(DirectJob, job_id, populate_existing=True) is None
    assert (await m.run(1))["status"] == "done"


@pytest.mark.parametrize(
    "slot,second,conflict",
    [
        ("first_frame", "start_frame", True),
        ("end_frame", "last_frame", True),
        ("first_frame", "last_frame", False),
        ("reference", "reference", False),
        ("audio_drive", "audio_drive", False),
        ("first_frame", "derived", False),
    ],
)
async def test_cross_stage_restore_frame_conflict_is_atomic_and_retryable(graph, slot, second, conflict):
    from app.models.canvas import CanvasEdge

    c, base, factory, events, _ = graph
    kind = "audio" if slot == "audio_drive" else "image"
    a, b = [(await _node(c, base, node_type=kind))["id"] for _ in range(2)]
    video = (await _node(c, base, node_type="video"))["id"]

    async def link(src, name):
        meta = {"slot": name} if name != "derived" else {"slot": "first_frame", "relation": "derived"}
        return (
            (await c.post(base + "/edges", json={"source_node_id": src, "target_node_id": video, "edge_meta": meta}))
            .raise_for_status()
            .json()["id"]
        )

    old = await link(a, slot)
    op = uuid.uuid4().hex
    (await c.delete(base + f"/nodes/{a}", params={"operation_id": op})).raise_for_status()
    new = await link(b, second)
    payload = {"operation_ids": [op]}
    if conflict:
        count = len(events)
        assert (await c.post(base + "/nodes/restore", json=payload)).status_code == 409
        assert len(events) == count
        async with factory() as db:
            assert await db.get(CanvasNode, a) is None
            assert await db.get(CanvasEdge, old) is None
            assert await db.get(CanvasEdge, new)
            assert not (await db.get(CanvasDeletion, op)).restored
        (await c.delete(base + f"/edges/{new}")).raise_for_status()
    restored = (await c.post(base + "/nodes/restore", json=payload)).raise_for_status().json()
    assert restored["edge_ids"] == [old]
    if conflict:
        # The undo can also win the canvas lock before a stale collaborator.
        stale = {"source_node_id": b, "target_node_id": video, "edge_meta": {"slot": second}}
        assert (await c.post(base + "/edges", json=stale)).status_code == 409
        ref = await link(b, "reference")
        assert (await c.patch(base + "/edges/" + ref, json={"edge_meta": stale["edge_meta"]})).status_code == 409


async def test_cross_stage_two_snapshots_cannot_restore_the_same_frame(graph):
    c, base, factory, _, _ = graph
    target = (await _node(c, base, node_type="video"))["id"]
    operations = []
    for _ in range(2):
        src = (await _node(c, base, node_type="image"))["id"]
        link = {"source_node_id": src, "target_node_id": target, "edge_meta": {"slot": "first_frame"}}
        (await c.post(base + "/edges", json=link)).raise_for_status()
        operations.append(uuid.uuid4().hex)
        (await c.delete(base + "/nodes/" + src, params={"operation_id": operations[-1]})).raise_for_status()
    assert (await c.post(base + "/nodes/restore", json={"operation_ids": operations})).status_code == 409
    async with factory() as db:
        for op in operations:
            assert not (await db.get(CanvasDeletion, op)).restored


@pytest.mark.skipif(os.getenv("LUMEN_TEST_POSTGRES") != "1", reason="requires real row locks")
async def test_cross_stage_revoke_waits_for_completed_run(graph, monkeypatch):
    from unittest.mock import AsyncMock

    from app.models.task import TaskItem

    c, _, factory, _, _ = graph
    username = "member" + uuid.uuid4().hex[:10]
    member = (
        (await c.post("auth/register", json={"username": username, "nickname": "editor", "password": "test-12345678"}))
        .raise_for_status()
        .json()
    )
    team = (await c.post("teams", json={"name": "Team"})).raise_for_status().json()["id"]
    (await c.post(f"teams/{team}/members", json={"identifier": username})).raise_for_status()
    cid = (
        (await c.post("canvases", json={"title": "Shared", "space_type": "team", "team_id": team}))
        .raise_for_status()
        .json()["id"]
    )
    grant = (
        (
            await c.post(
                "permissions/grants",
                json={"resource_type": "canvas", "resource_id": cid, "user_id": member["user"]["id"]},
            )
        )
        .raise_for_status()
        .json()["grant_id"]
    )
    marker = AsyncMock()
    monkeypatch.setattr("app.core.redis.set_run_cancelled", marker)
    state = {"run_config": {"requester_user_id": member["user"]["id"]}, "lease_epoch": 1}
    async with factory() as worker:
        run = AgentRun(canvas_id=cid, goal="test", status="running", state=state)
        worker.add(run)
        await worker.flush()
        item = TaskItem(
            run_id=run.id, canvas_id=cid, title="test", instruction="", assigned_agent="video", status="running"
        )
        worker.add(item)
        await worker.commit()
        await worker.get(AgentRun, run.id, with_for_update=True)
        await worker.get(TaskItem, item.id, with_for_update=True)
        observed = asyncio.Event()

        def before_sql(_conn, _cursor, sql, *_):
            if "FOR UPDATE" in sql and ("FROM task_items" in sql or "FROM agent_runs" in sql):
                observed.set()

        event.listen(worker.bind.sync_engine, "before_cursor_execute", before_sql)
        pending = asyncio.create_task(c.delete("permissions/grants/" + grant))
        try:
            await asyncio.wait_for(observed.wait(), 5)
            run.status = item.status = "completed"
            run.state = {**state, "lease_epoch": 3, "result_saved": True, "cost": {"generation_cny": 2.5}}
            await worker.commit()
        finally:
            event.remove(worker.bind.sync_engine, "before_cursor_execute", before_sql)
        (await asyncio.wait_for(pending, 5)).raise_for_status()
    async with factory() as db:
        latest = await db.get(AgentRun, run.id)
        assert latest.status == "completed" and latest.state == run.state
        assert (await db.get(TaskItem, item.id)).status == "completed"
    marker.assert_not_awaited()


@pytest.mark.parametrize(
    "field,progress,blocked",
    [
        ("title", 15, True),
        ("summary", 15, True),
        ("text", 15, True),
        ("unused_summary", 15, False),
        ("position_x", 15, False),
        ("summary", 55, False),
        ("title", 55, False),
        ("title", 0, True),
    ],
)
async def test_cross_stage_manual_context_before_dispatch(manual, monkeypatch, field, progress, blocked):
    from unittest.mock import Mock

    from app.orchestration import direct_runner

    m = manual
    parent = (
        await _node(
            m.c, m.base, title="before", summary="summary before", output={} if field == "summary" else {"text": "body"}
        )
    )["id"]
    (await m.c.post(m.base + "/edges", json={"source_node_id": parent, "target_node_id": m.node})).raise_for_status()
    patch = {
        "unused_summary": {"summary": "unused"},
        "text": {"output": {"text": "changed"}},
        "position_x": {"position_x": 78},
    }.get(field, {field: "changed"})
    changed = []

    async def edit():
        (await m.c.patch(m.base + "/nodes/" + parent, json=patch)).raise_for_status()
        changed.append(True)

    async def publish(canvas_id, event):
        if event.type == "node.status" and event.data.get("progress") == progress:
            await edit()
        return True

    generate = Mock(return_value="new output")
    monkeypatch.setattr(direct_runner, "_safe_publish", publish)
    monkeypatch.setattr(direct_runner, "synthesize_sandbox_text", generate)
    (await m.submit()).raise_for_status()
    if not progress:
        await edit()
    result = await m.run()
    assert changed == [True]
    assert result["status"] == ("failed" if blocked else "done")
    assert generate.call_count == int(not blocked)


async def test_cross_stage_late_failure_and_retry_have_ordered_receipts(manual, monkeypatch):
    from unittest.mock import AsyncMock

    from app.orchestration import direct_runner
    from app.workers import arq_worker

    m = manual
    events = []
    waiting, release = asyncio.Event(), asyncio.Event()

    async def capture(canvas_id, event):
        if event.data.get("status") == "failed":
            waiting.set()
            await release.wait()
        if event.type in ("node.status", "node.output"):
            events.append(event.data)
        return "1-0"

    monkeypatch.setattr(arq_worker, "publish_canvas_event", capture)
    monkeypatch.setattr(direct_runner, "publish_canvas_event", capture)
    old = (await m.submit()).raise_for_status().json()["job_id"]
    with monkeypatch.context() as fail:
        fail.setattr(arq_worker, "execute_node_directly", AsyncMock(side_effect=RuntimeError("first failed")))
        pending = asyncio.create_task(m.run())
        await asyncio.wait_for(waiting.wait(), 5)
    try:
        new = (await m.submit("next")).raise_for_status().json()["job_id"]
        assert (await m.run(1))["status"] == "done"
    finally:
        release.set()
    assert (await pending)["status"] == "failed"
    assert (await m.statuses("next"))["next"]["status"] == "done"
    assert [e["status"] for e in events] == ["generating", "generating", "done", "failed"]
    assert [e["direct_job_id"] for e in events] == [new, new, new, old]
    assert len({e["direct_job_created_us"] for e in events[:-1]}) == 1
    assert events[-1]["direct_job_created_us"] < events[0]["direct_job_created_us"]


async def test_cross_stage_dispatch_checks_only_consumed_media_descriptions(graph):
    from app.models.canvas import CanvasEdge
    from app.services.direct_jobs import input_key

    c, base, factory, _, _ = graph
    image = (await _node(c, base, node_type="image", summary="fallback"))["id"]
    target = (await _node(c, base))["id"]
    edge = (
        (await c.post(base + "/edges", json={"source_node_id": image, "target_node_id": target}))
        .raise_for_status()
        .json()
    )
    async with factory() as db:
        node = await db.get(CanvasNode, target)
        media = await db.get(CanvasNode, image)
        media.output = {"url": "img", "media_caption": "description", "media_caption_url": "img"}
        before = await input_key(db, node)
        media.summary = "unused"
        assert await input_key(db, node) == before
        media.output = {**media.output, "media_caption": "updated"}
        after = await input_key(db, node)
        assert before.context != after.context and before.sources == after.sources
        media.output = {**media.output, "media_caption_url": "obsolete"}
        fallback = await input_key(db, node)
        media.summary = "changed"
        assert (await input_key(db, node)).context != fallback.context
        node.node_type = "video"
        video = await input_key(db, node)
        media.summary = "ignored by video"
        assert await input_key(db, node) == video
        link = await db.get(CanvasEdge, edge["id"])
        link.edge_meta = {"relation": "derived"}
        derived = await input_key(db, node)
        media.title = "provenance only"
        assert await input_key(db, node) == derived


async def test_detached_receipt_is_not_reported_queued_after_transport_timeout(manual):
    m = manual

    async def delete_during_enqueue(*args, **kwargs):
        op = uuid.uuid4().hex
        (await m.c.delete(f"{m.base}/nodes/{m.node}", params={"operation_id": op})).raise_for_status()
        (await m.c.post(m.base + "/nodes/restore", json={"operation_ids": [op]})).raise_for_status()
        raise TimeoutError

    m.pool.enqueue_job.side_effect = delete_during_enqueue
    assert (await m.submit()).status_code == 409
    assert (await m.submit()).status_code == 409
    m.pool.enqueue_job.assert_awaited_once()
    assert (await m.run())["status"] == "skipped"


async def test_frame_restore_and_concurrent_link_serialize_after_slot_check(graph, monkeypatch):
    from app.models.canvas import CanvasEdge

    c, base, factory, _, _ = graph
    target = (await _node(c, base, node_type="video"))["id"]
    a, b = [(await _node(c, base, node_type="image"))["id"] for _ in range(2)]
    link = {"source_node_id": a, "target_node_id": target, "edge_meta": {"slot": "first_frame"}}
    (await c.post(base + "/edges", json=link)).raise_for_status()
    op = uuid.uuid4().hex
    (await c.delete(base + "/nodes/" + a, params={"operation_id": op})).raise_for_status()
    checked = asyncio.Event()
    release = asyncio.Event()
    started = asyncio.Event()
    check = canvas_edits.check_frame_slots

    async def pause_after_check(db, canvas_id, edges):
        await check(db, canvas_id, edges)
        checked.set()
        await release.wait()

    monkeypatch.setattr(canvas_edits, "check_frame_slots", pause_after_check)
    undo = asyncio.create_task(c.post(base + "/nodes/restore", json={"operation_ids": [op]}))
    await asyncio.wait_for(checked.wait(), 5)

    def writer_started(_conn, _cursor, sql, *_):
        if sql.startswith(("UPDATE canvases", "INSERT INTO canvas_edges")) or (
            "FROM canvases" in sql and "FOR UPDATE" in sql
        ):
            started.set()

    engine = factory.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", writer_started)
    other = asyncio.create_task(c.post(base + "/edges", json={**link, "source_node_id": b}))
    try:
        await asyncio.wait_for(started.wait(), 5)
        # A serialized writer waits here. On the old SQLite path the second
        # connection can commit after validation but before the undo insert.
        await asyncio.wait([other], timeout=0.4)
    finally:
        event.remove(engine, "before_cursor_execute", writer_started)
        release.set()
    restored, created = await asyncio.gather(undo, other)
    assert (restored.status_code, created.status_code) == (200, 409)
    async with factory() as db:
        edges = await db.scalars(select(CanvasEdge.source_node_id).where(CanvasEdge.target_node_id == target))
        assert edges.all() == [a]


@pytest.mark.parametrize("enable", [True, False])
async def test_sharing_and_concurrent_settings_preserve_both_writes(graph, monkeypatch, enable):
    from app.api.v1 import shares

    c, base, _, _, _ = graph
    if not enable:
        (await c.post(base + "/share")).raise_for_status()
    checked, proceed = asyncio.Event(), asyncio.Event()
    original = shares.can_manage_canvas

    async def pause(*args):
        allowed = await original(*args)
        checked.set()
        await proceed.wait()
        return allowed

    monkeypatch.setattr(shares, "can_manage_canvas", pause)
    toggle = asyncio.create_task(c.request("POST" if enable else "DELETE", base + "/share"))
    try:
        await asyncio.wait_for(checked.wait(), 5)
        edit = asyncio.create_task(c.patch(base, json={"settings": {"media_tier": "quality"}}))
        await asyncio.wait([edit], timeout=0.3)
    finally:
        proceed.set()
    for response in await asyncio.gather(toggle, edit):
        response.raise_for_status()
    settings = (await c.get(base)).raise_for_status().json()["settings"]
    assert settings["media_tier"] == "quality"
    assert settings["shared_public"] is enable
    assert (await c.get(base + "/shared")).status_code == (200 if enable else 404)


def _reviewed_selection(*node_ids, purpose="cleanup"):
    return {
        "node_ids": list(node_ids),
        "operation_id": uuid.uuid4().hex,
        "expected": {
            "purpose": purpose,
            "nodes": {
                nid: {
                    "title": "start",
                    "execution_mode": "manual",
                    "config": {"prompt": "", "params": {}, "pin_colors": [], "model": None},
                    "timeline_revision": 0,
                    "output": {
                        "url": "",
                        "thumbnail_url": "",
                        "asset_id": "",
                        "text": "",
                        "transcript": "",
                        "active_version": None,
                        "active_version_id": None,
                        "versions_count": 0,
                    },
                }
                for nid in node_ids
            },
            "groups": {},
            "edges": {},
        },
    }


@pytest.mark.parametrize(
    "change",
    [
        {"config": {"locked": True}},
        {"config": {"prompt": "other editor"}},
        {"config": {"params": {"speed": 1.2}}},
        {"config": {"pin_colors": ["amber"]}},
        {"output": {"text": "finished"}},
        {"status": "generating"},
        {"status": "needs_review"},
    ],
)
async def test_canvas_delete_stale_selection_is_atomic(graph, change):
    c, base, factory, events, _ = graph
    a, b = [(await _node(c, base))["id"] for _ in range(2)]
    payload = _reviewed_selection(a, b)
    (await c.patch(base + "/nodes/" + b, json=change)).raise_for_status()
    count = len(events)
    response = await c.post(base + "/nodes/batch-delete", json=payload)
    assert response.status_code == 409, response.text
    assert len(events) == count
    async with factory() as db:
        assert await db.get(CanvasNode, a) and await db.get(CanvasNode, b)
        assert not await db.get(CanvasDeletion, payload["operation_id"])


async def test_canvas_delete_reviewed_membership_edges_and_confirmation(graph):
    c, base, _, _, _ = graph
    a, b = [(await _node(c, base))["id"] for _ in range(2)]
    path = base + "/nodes/batch-delete"
    payload = _reviewed_selection(a)
    assert (await c.post(path, json={**payload, "force": True})).status_code == 422
    assert (await c.post(path, json={**payload, "node_ids": [b]})).status_code == 422
    group = (await _node(c, base, config={"is_group": True, "member_node_ids": [a, b]}))["id"]
    assert (await c.post(path, json=payload)).status_code == 409
    payload["expected"]["groups"] = {group: [a, b]}
    edge = (await c.post(base + "/edges", json={"source_node_id": a, "target_node_id": b})).raise_for_status().json()
    assert (await c.post(path, json=payload)).status_code == 409
    payload["expected"]["edges"] = {edge["id"]: [a, b, None]}
    response = await c.post(path, json=payload)
    assert response.raise_for_status().json()["deleted_ids"] == [a]
    assert (await c.post(path, json=_reviewed_selection(a))).status_code == 409
    (await c.post(base + "/nodes/restore", json={"operation_ids": [payload["operation_id"]]})).raise_for_status()


async def test_canvas_delete_draft_new_timeline_reference_and_explicit_removal(graph):
    c, base, _, _, _ = graph
    a = (await _node(c, base, node_type="image"))["id"]
    payload = _reviewed_selection(a)
    await _node(c, base, node_type="video", config={"params": {"timeline_spec": {"video_clips": [{"node_id": a}]}}})
    path = base + "/nodes/batch-delete"
    assert (await c.post(path, json=payload)).status_code == 409
    payload["expected"]["purpose"] = "delete"
    assert (await c.post(path, json=payload)).raise_for_status().json()["deleted_ids"] == [a]


@pytest.mark.parametrize("slot", ["first_frame", "last_frame"])
async def test_canvas_delete_frame_parameters_detach_restore_and_conflict(graph, slot):
    c, base, factory, events, _ = graph
    key = f"{slot}_url"
    src = (await _node(c, base, node_type="image", output={"url": "original.png"}))["id"]
    group = (await _node(c, base, config={"is_group": True, "member_node_ids": [src]}))["id"]
    videos = []
    for url in ["original.png", "other.png"]:
        dst = (await _node(c, base, node_type="video", config={"params": {key: url, "duration": 5}}))["id"]
        videos.append(dst)
        data = {"source_node_id": src, "target_node_id": dst, "edge_meta": {"slot": slot}}
        (await c.post(base + "/edges", json=data)).raise_for_status()
    op = uuid.uuid4().hex
    data = {"node_ids": [src, group], "operation_id": op}
    (await c.post(base + "/nodes/batch-delete", json=data)).raise_for_status()
    assert events[-1].data["nodes"][0]["config"]["params"] == {"duration": 5}
    async with factory() as db:
        assert (await db.get(CanvasNode, videos[0])).config["params"] == {"duration": 5}
        assert (await db.get(CanvasNode, videos[1])).config["params"][key] == "other.png"
    url = base + "/nodes/" + videos[0]
    (await c.patch(url, json={"config": {"params": {key: "replacement.png"}}})).raise_for_status()
    path = base + "/nodes/restore"
    assert (await c.post(path, json={"operation_ids": [op]})).status_code == 409
    async with factory() as db:
        assert await db.get(CanvasNode, src) is None
        assert (await db.get(CanvasNode, videos[0])).config["params"][key] == "replacement.png"
    (await c.patch(url, json={"config": {"params": {"duration": 6}}})).raise_for_status()
    (await c.post(path, json={"operation_ids": [op]})).raise_for_status()
    async with factory() as db:
        assert (await db.get(CanvasNode, videos[0])).config["params"] == {key: "original.png", "duration": 6}
        assert (await db.get(CanvasNode, videos[1])).config["params"][key] == "other.png"


@pytest.mark.parametrize("action", ["resume", "crash", "cancel", "revoke", "missing_id", "wrong_provider"])
async def test_manual_video_interrupted_after_acceptance_only_polls(manual, tmp_path, monkeypatch, action):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.core import redis
    from app.core.config import Settings
    from app.models.direct_job import DirectJob
    from app.models.user import User
    from app.orchestration import direct_dispatch, direct_runner, direct_video
    from app.providers import MediaGenerationResult, ModelRegistry
    from app.services import direct_jobs
    from app.storage.local import LocalStorageProvider
    from app.workers import arq_worker

    m = manual
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        node.node_type = "video"
        await db.commit()
    calls = []
    model = "doubao-seedance-2-5-260628"

    async def render(req, *, on_task_created, resume_task_id=None, **kw):
        calls.append((resume_task_id, req.model_id, req.duration_seconds, req.resolution))
        if not resume_task_id:
            await on_task_created("paid-id")
            raise asyncio.CancelledError
        return MediaGenerationResult(
            "volcengine",
            model,
            media_bytes=b"\x00\x00\x00\x18ftypmp42",
            mime_type="video/mp4",
            vendor_task_id=resume_task_id,
        )

    settings = Settings(volcengine_ark_api_key="fake", storage_local_root=str(tmp_path / "assets"))
    registry = ModelRegistry(settings)
    provider = SimpleNamespace(provider_name="volcengine", generate_video=render)
    monkeypatch.setattr(registry, "resolve_video", lambda spec: (provider, model))
    monkeypatch.setattr(arq_worker, "resolve_user_registry", AsyncMock(return_value=registry))
    storage = LocalStorageProvider(settings)
    monkeypatch.setattr(arq_worker, "get_storage_provider", lambda: storage)
    audit = SimpleNamespace(bind=nullcontext, finish=AsyncMock(), attach_vendor_ids=AsyncMock())
    monkeypatch.setattr(direct_runner, "begin_audit", AsyncMock(return_value=audit))
    resumed = AsyncMock(return_value=audit)
    monkeypatch.setattr(direct_dispatch, "resume_audit_by_vendor_task", resumed)
    monkeypatch.setattr(direct_runner, "_safe_publish", AsyncMock(return_value=True))
    monkeypatch.setattr(direct_video, "_maybe_extract_video_poster", AsyncMock())
    monkeypatch.setattr(direct_video, "_maybe_extract_video_last_frame", AsyncMock())
    monkeypatch.setattr(redis, "get_arq_pool", AsyncMock(return_value=m.pool))
    response = await m.c.post(
        f"nodes/{m.node}/execute-direct",
        json={
            "model": f"volcengine:{model}",
            "request_id": "first",
            "prompt": "secret draft",
            "params": {"duration": 6, "resolution": "720p", "unknown": "secret extra"},
        },
    )
    receipt = response.raise_for_status().json()
    with pytest.raises(asyncio.CancelledError):
        await m.run()
    assert len(calls) == 1
    async with m.factory() as db:
        job = await db.get(DirectJob, receipt["job_id"])
        assert job.status == "running" and job.poll_snapshot["task_id"] == "paid-id"
        assert "secret" not in repr(job.poll_snapshot)
        node = await db.get(CanvasNode, m.node)
        node.config = {"prompt": "next", "model": "minimax:MiniMax-H3", "params": {"duration": 12}}
        if action == "cancel":
            await direct_jobs.terminate(db, m.node, job.id, "stop", cancel=True)
        if action == "crash":
            # Hard-killed process cannot run interrupt_poll. Wait for node lease expiry only.
            job.deadline = datetime.now(UTC) + timedelta(minutes=30)
            job.updated_at = datetime.now(UTC) - timedelta(minutes=6)
            await db.commit()
            monkeypatch.setattr(redis, "is_node_locked", AsyncMock(return_value=True))
            await direct_jobs.recover(db)
            assert m.pool.enqueue_job.await_count == 1
            monkeypatch.setattr(redis, "is_node_locked", AsyncMock(return_value=False))
        if action == "missing_id":
            job.poll_snapshot = {**job.poll_snapshot, "task_id": ""}
        if action == "wrong_provider":
            job.poll_snapshot = {**job.poll_snapshot, "provider": "minimax"}
        if action == "revoke":
            (await db.get(User, m.user)).is_active = False
        await db.commit()
        await direct_jobs.recover(db)
    if action in {"cancel", "missing_id"}:
        assert (await m.run())["status"] == "skipped"
        assert len(calls) == 1 and m.pool.enqueue_job.await_count == 1
        return
    assert m.pool.enqueue_job.await_count == 2
    skipped = AsyncMock(side_effect=AssertionError("should not read expired sources"))
    monkeypatch.setattr(direct_runner, "_collect_slotted_upstream_context", skipped)
    monkeypatch.setattr(direct_runner, "_collect_cards", skipped)
    result = await m.run(1)
    skipped.assert_not_awaited()
    if action not in {"resume", "crash"}:
        assert len(calls) == 1 and result["status"] == "failed"
        return
    assert result["status"] == "done"
    assert calls == [(None, model, 6, "720p"), ("paid-id", model, 6, "720p")]
    assert resumed.await_args.kwargs["vendor_task_id"] == "paid-id"
    assert (await m.run(1))["status"] == "skipped"
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        assert node.config["prompt"] == "next" and node.output["prompt"] != "next"
        assert node.config["model"] == "minimax:MiniMax-H3" and node.output["model_id"] == model
        job = await db.get(DirectJob, receipt["job_id"])
        assert job.status == "done" and not job.poll_snapshot


async def test_canvas_delete_history_preserves_new_output_and_legacy_force(graph):
    c, base, factory, _, _ = graph
    nid = (await _node(c, base))["id"]
    payload = _reviewed_selection(nid, purpose="history")
    (await c.patch(base + "/nodes/" + nid, json={"output": {"text": "remote"}})).raise_for_status()
    assert (await c.post(base + "/nodes/batch-delete", json=payload)).status_code == 409
    async with factory() as db:
        assert (await db.get(CanvasNode, nid)).output["text"] == "remote"
    (await c.patch(base + "/nodes/" + nid, json={"config": {"locked": True}})).raise_for_status()
    assert (await c.delete(base + "/nodes/" + nid)).status_code == 409
    (await c.delete(base + "/nodes/" + nid, params={"force": True})).raise_for_status()


async def test_canvas_delete_guarded_group_and_history_normalized_video(graph):
    c, base, _, _, _ = graph
    model = "kling:kling-4.5-preview"
    video = await _node(c, base, node_type="video", config={"model": model, "params": {}})
    assert video["config"]["params"]["resolution"] == "1080p"
    nid = video["id"]
    gid = (await _node(c, base, config={"is_group": True, "member_node_ids": [nid]}))["id"]
    payload = _reviewed_selection(nid, gid, purpose="history")
    expected = payload["expected"]
    expected["nodes"][gid] = {"title": "start"}
    expected["nodes"][nid]["config"]["model"] = video["config"]["model"]
    expected["groups"][gid] = [nid]
    res = await c.post(base + "/nodes/batch-delete", json=payload)
    assert set(res.raise_for_status().json()["deleted_ids"]) == {nid, gid}


async def test_canvas_delete_provenance_does_not_own_a_frame(graph):
    c, base, factory, _, _ = graph
    src = (await _node(c, base, node_type="image", output={"url": "same.png"}))["id"]
    dst = (await _node(c, base, node_type="video", config={"params": {"first_frame_url": "same.png"}}))["id"]
    body = {
        "source_node_id": src,
        "target_node_id": dst,
        "edge_meta": {"slot": "first_frame", "relation": "derived"},
    }
    (await c.post(base + "/edges", json=body)).raise_for_status()
    (await c.delete(base + "/nodes/" + src)).raise_for_status()
    async with factory() as db:
        assert (await db.get(CanvasNode, dst)).config["params"]["first_frame_url"] == "same.png"


async def test_manual_oversize_speech_rejected_before_enqueuing(manual):
    m = manual
    async with m.factory() as db:
        node = await db.get(CanvasNode, m.node)
        node.node_type = "audio"
        await db.commit()
    payload = {
        "model": "volcengine:seed-audio-1.0",
        "request_id": "first",
        "prompt": "声" * 3000 + "尾",
        "params": {"purpose": "voice"},
    }
    response = await m.c.post(f"nodes/{m.node}/execute-direct", json=payload)
    assert response.status_code == 400 and "3000" in response.json()["detail"]
    m.pool.enqueue_job.assert_not_awaited()
    payload["prompt"] = "声" * 2999 + "尾"
    response = await m.c.post(f"nodes/{m.node}/execute-direct", json=payload)
    assert response.status_code == 202
    assert m.pool.enqueue_job.await_args.args[2].endswith("尾")


def _import_output(modality, number):
    media = {"text": "import"} if modality == "text" else {"url": f"/{number}", "asset_id": f"asset-{number}"}
    item = {"source": "upload", "is_uploaded": True, **media}
    return {
        **item,
        "versions": [{**item, "version": number, "prompt": "import", "created_at": "today"}],
        "active_version": number,
        "active_version_id": None,
        "versions_count": number,
        "versions_max_version": number,
        **({"is_draft": False} if modality == "video" else {}),
    }


@pytest.mark.parametrize("modality", ["image", "audio", "video", "text"])
async def test_initial_upload_undo_redo(graph, modality):
    client, base, *_ = graph
    node = (await _node(client, base, node_type=modality))["id"]
    path = base + "/nodes/" + node
    upload = _import_output(modality, 1)
    redo = {"output": upload, "expected": {"active_version": None, "active_version_id": None}}
    saved = (await client.patch(path, json=redo)).raise_for_status().json()["output"]
    assert saved["source"] == "upload"
    # Ordinary empty PATCH retains every version.
    assert (await client.patch(path, json={"output": {}})).json()["output"] == saved
    for snapshot in [upload, saved]:
        undo = {
            "output": {},
            "status": "idle",
            "config": {"params": {}},
            "expected": {"active_version": 1, "active_version_id": None, "initial_upload": snapshot},
        }
        cleared = (await client.patch(path, json=undo)).raise_for_status().json()
        assert cleared["output"] == {} and cleared["status"] == "idle"
        assert (await client.get(path + "/versions")).json()["total"] == 0
        assert (await client.patch(path, json=redo)).raise_for_status().json()["output"] == saved


@pytest.mark.parametrize(
    "later",
    [
        {"output": {"url": "/changed"}},
        {"output": {"transcript": "new edit"}},
        {"output": {"versions": [{"version": 2, "url": "/new"}]}},
        {"status": "generating"},
        {"status": "needs_review"},
        {"config": {"locked": True}},
    ],
)
async def test_initial_upload_undo_refuses_concurrent_changes(graph, later):
    client, base, *_ = graph
    path = base + "/nodes/" + (await _node(client, base, node_type="image"))["id"]
    saved = (await client.patch(path, json={"output": _import_output("image", 1)})).raise_for_status().json()
    changed = (await client.patch(path, json=later)).raise_for_status().json()
    undo = {
        "status": "idle",
        "output": {},
        "config": {"params": {}},
        "expected": {"initial_upload": saved["output"], "active_version": 1},
    }
    assert (await client.patch(path, json=undo)).status_code == 409
    live = (await client.patch(path, json={})).raise_for_status().json()
    for field in ("output", "status", "config"):
        assert live[field] == changed[field]


async def test_upload_history_limit_then_delete(graph):
    client, base, *_ = graph
    output = _import_output("image", 20)
    output["versions"] = [_import_output("image", n)["versions"][0] for n in range(1, 21)]
    node = (await _node(client, base, node_type="image", output=output))["id"]
    path = base + "/nodes/" + node
    payload = {"output": _import_output("image", 21), "expected": {"active_version": 20}}
    updated = (await client.patch(path, json=payload)).raise_for_status().json()["output"]
    assert [v["version"] for v in updated["versions"]] == list(range(2, 22))
    assert (await client.patch(path, json=payload)).status_code == 409
    assert (await client.patch(path, json={"output": {"active_version": 1}})).status_code == 409
    deletion = _reviewed_selection(node, purpose="delete")
    fields = deletion["expected"]["nodes"][node]
    fields["config"] = {"prompt": "", "pin_colors": []}
    fields["output"].update(url="/21", asset_id="asset-21", active_version=21, versions_count=20)
    (await client.post(base + "/nodes/batch-delete", json=deletion)).raise_for_status()


async def test_space_transfer_checks_every_title_and_source_before_moving(graph):
    c, base, factory, _, _ = graph
    first = base.split("/")[-1]
    second = (
        (await c.post("canvases", json={"title": "第二张", "space_type": "personal"})).raise_for_status().json()["id"]
    )
    team = (await c.post("teams", json={"name": "创作组"})).raise_for_status().json()["id"]
    payload = {
        "canvas_ids": [first, second],
        "action": "move_to_space",
        "target_space_type": "team",
        "target_team_id": team,
        "expected_titles": {first: "old", second: "原名称"},
    }
    for stale_titles in ({first: "old"}, payload["expected_titles"]):
        resp = await c.post("canvases/batch", json={**payload, "expected_titles": stale_titles})
        assert resp.status_code == 409, resp.text
    async with factory() as db:
        for cid in (first, second):
            assert (await db.get(Canvas, cid)).space_type == "personal"
    username = "review" + uuid.uuid4().hex[:12]
    member = (
        (await c.post("auth/register", json={"username": username, "nickname": "访客", "password": "test-12345678"}))
        .raise_for_status()
        .json()
    )
    auth = {"Authorization": "Bearer " + member["access_token"]}
    (await c.post(f"teams/{team}/members", json={"identifier": username})).raise_for_status()
    payload["expected_titles"][second] = "第二张"
    assert (await c.post("canvases/batch", json=payload)).raise_for_status().json()["affected"] == 2
    (await c.get(base, headers=auth)).raise_for_status()
    assert (await c.patch(base, headers=auth, json={"title": "rename"})).status_code == 403
    payload.update(target_space_type="personal", target_team_id=None)
    assert (await c.post("canvases/batch", json=payload)).status_code == 409
    payload["source_team_id"] = team
    assert (await c.post("canvases/batch", json=payload)).raise_for_status().json()["affected"] == 2
    assert (await c.get(base, headers=auth)).status_code in (403, 404)


async def test_stop_receipt_is_durable_idempotent_and_does_not_claim_generation(graph, monkeypatch):
    from unittest.mock import AsyncMock

    from app.api.v1 import runs
    from app.core import redis
    from app.models.thread import Message

    monkeypatch.setattr(redis, "set_run_cancelled", AsyncMock())
    publish = AsyncMock()
    monkeypatch.setattr(runs, "_safe_publish", publish)
    c, base, factory, _, user = graph
    node = (await _node(c, base))["id"]
    thread = (await c.post(base + "/threads", json={"title": "停止测试"})).raise_for_status().json()["id"]
    async with factory() as db:
        run = AgentRun(
            canvas_id=base.split("/")[-1],
            thread_id=thread,
            goal="test",
            status="running",
            state={
                "run_config": {"requester_user_id": user},
                "changeset": [{"kind": "create_node", "node_id": node}, {"kind": "generate", "node_id": node}],
            },
        )
        db.add(run)
        await db.commit()
        endpoint = f"{base}/runs/{run.id}/stop"
    response = (await c.post(endpoint)).raise_for_status().json()
    assert response["status"] == "cancelled"
    assert response["selected_node_ids"] == [node]
    assert response["changeset_summary"]["total"] == 1 and response["changeset_summary"]["generated"] == 0
    assert "保留 1 项" in response["stop_content"]
    assert response["cost_cny"] == 0 and response["generation_outcomes"] == {}
    assert any(
        call.args[1].type == "run.stopped" and call.args[1].data["stop_content"] == response["stop_content"]
        for call in publish.await_args_list
    )
    (await c.post(endpoint)).raise_for_status()
    async with factory() as db:
        messages = list(
            (
                await db.scalars(
                    select(Message).where(Message.thread_id == thread, Message.sender_role == "system_stopped")
                )
            ).all()
        )
        assert len(messages) == 1 and messages[0].metadata_json["run_id"] == run.id
        assert messages[0].content == response["stop_content"]
        assert messages[0].metadata_json["cost_basis"] == response["cost_basis"]
        assert (await db.get(CanvasNode, node)) is not None
    reverted = (await c.post(f"{base}/runs/{run.id}/revert")).raise_for_status().json()
    assert reverted["reverted"] > 0
    async with factory() as db:
        stored = await db.get(Message, messages[0].id)
        assert stored.metadata_json.get("reverted") is True


async def test_creative_specs_preserve_project_inheritance_and_refuse_stale_undo(graph):
    from app.agents.character_cards import merge_production_bible
    from app.models.folder import CanvasFolder

    c, base, factory, _, user = graph
    project = {"default_ratio": "16:9", "visual_style": "海边", "updated_at": "2026-01-01"}
    async with factory() as db:
        folder = CanvasFolder(user_id=user, settings={"production_bible": project})
        db.add(folder)
        await db.flush()
        canvas = await db.get(Canvas, base.split("/")[-1])
        canvas.folder_id = folder.id
        await db.commit()
    expected = merge_production_bible(project, None)
    payload = {
        "settings": {"production_bible": {**expected, "default_ratio": "1:1", "updated_at": "2026-02-01"}},
        "specs_guard": {"expected": expected, "keys": ["default_ratio"]},
    }
    saved = (await c.patch(base, json=payload)).raise_for_status().json()
    effective = saved["settings"]["production_bible"]
    assert effective["default_ratio"] == "1:1" and effective["visual_style"] == "海边"
    local = (await c.get(base)).raise_for_status().json()["settings"]["production_bible"]
    assert not local.get("visual_style")
    assert saved["previous_production_bible"] == {}
    assert (await c.patch(base, json=payload)).status_code == 409
    undo = {
        "settings": {"production_bible": saved["previous_production_bible"]},
        "specs_guard": {"expected": effective},
    }
    restored = (await c.patch(base, json=undo)).raise_for_status().json()
    assert restored["settings"]["production_bible"] == expected
    assert not (await c.get(base)).json()["settings"]["production_bible"]
    newer = {"production_bible": {"default_ratio": "9:16"}}
    (await c.patch(base, json={"settings": newer})).raise_for_status()
    assert (await c.patch(base, json=undo)).status_code == 409
    assert (await c.get(base)).json()["settings"]["production_bible"]["default_ratio"] == "9:16"


@pytest.mark.parametrize("bound_pair", [False, True])
async def test_retry_is_bound_to_one_failed_run_in_the_same_conversation(graph, monkeypatch, bound_pair):
    from unittest.mock import AsyncMock, Mock

    from app.api.v1 import runs
    from app.models.thread import Message

    c, base, factory, _, user = graph
    queue = AsyncMock()
    monkeypatch.setattr(runs, "get_arq_pool", AsyncMock(return_value=queue))
    monkeypatch.setattr(runs, "clear_run_cancelled", AsyncMock())
    monkeypatch.setattr(runs, "schedule_auto_title_generation", Mock())
    monkeypatch.setattr(runs, "_safe_publish", AsyncMock())
    (await c.put("settings/providers", json={"deepseek_api_key": "dummy-local-test-only"})).raise_for_status()
    first, other = [
        (await c.post(base + "/threads", json={"title": title})).raise_for_status().json()["id"]
        for title in ("first", "other")
    ]
    config = {"requester_user_id": user}
    if bound_pair:
        pair = []
        for _ in range(2):
            response = await c.post(base + "/nodes", json={"node_type": "image", "title": "新芽"})
            pair.append(response.raise_for_status().json()["id"])
        config["focused_node_ids"] = pair
        config["turn_binding"] = {"image_order": pair, "literal_character_ids": ["role"]}
    async with factory() as db:
        previous = AgentRun(
            canvas_id=base.split("/")[-1],
            thread_id=first,
            status="failed",
            goal="test",
            state={"run_config": config},
        )
        db.add(previous)
        await db.commit()
    params = {"thread_id": first, "message": "测试意图", "retry_of_run_id": previous.id}
    for change in ({"thread_id": other}, {"retry_of_run_id": "missing"}):
        denied = await c.post(base + "/runs", json={**params, **change})
        assert denied.status_code == 409, denied.text
    # A stale client may have missed the final response with the partial results.
    for retained in ({"generation_outcomes": {"completed": 1}}, {"changeset": [{"kind": "create_node"}]}):
        async with factory() as db:
            prior = await db.get(AgentRun, previous.id)
            prior.state = {**previous.state, **retained}
            await db.commit()
        denied = await c.post(base + "/runs", json=params)
        assert denied.status_code == 409, denied.text
        assert "单独重试" in denied.json()["detail"]
    async with factory() as db:
        prior = await db.get(AgentRun, previous.id)
        prior.state = {**previous.state, "generation_outcomes": {"failed": 1}}
        await db.commit()
    queue.enqueue_job.assert_not_awaited()
    retry = await c.post(base + "/runs", json=params)
    assert retry.status_code == 202, retry.text
    queue.enqueue_job.assert_awaited_once()
    async with factory() as db:
        msg = await db.get(Message, retry.json()["message_id"])
        assert msg.metadata_json["retry_of_run_id"] == previous.id
        if bound_pair:
            assert not msg.metadata_json["selected_node_ids"] and "focused_node_ids" not in msg.metadata_json
            current = await db.get(AgentRun, retry.json()["run_id"])
            assert current.state["run_config"]["focused_node_ids"] == pair
            assert current.state["run_config"]["turn_binding"] == config["turn_binding"]
        assert retry.json()["run_id"] != previous.id
        assert (await db.get(AgentRun, previous.id)).status == "failed"


@pytest.mark.skipif(os.getenv("LUMEN_TEST_POSTGRES") != "1", reason="requires disposable PostgreSQL and Redis")
async def test_group_plan_racing_submissions_and_expiry_preserve_accepted_receipts(manual, monkeypatch):
    from redis.asyncio import Redis

    from app.core.config import get_settings
    from app.services import group_plan

    m = manual
    members = [(await _node(m.c, m.base, config={"prompt": "rewrite"}))["id"] for _ in range(3)]
    group = await _node(m.c, m.base, config={"is_group": True, "member_node_ids": members})
    endpoint = f"nodes/{group['id']}/group-plan"
    async with Redis.from_url(get_settings().redis_url) as cache:
        monkeypatch.setattr(group_plan, "get_redis", lambda: cache)
        preview = (await m.c.post(endpoint, json={})).raise_for_status().json()
        reviewed = {"selected": preview["selected"], "confirm": preview["fingerprint"]}
        plan = (await m.c.post(endpoint, json=reviewed)).raise_for_status().json()
        key = "group-plan:" + plan["plan_id"]
        assert 0 < await cache.ttl(key) <= 7200

        async def submit(nid):
            return await m.c.post(
                f"nodes/{nid}/execute-direct",
                json={"group_plan_id": plan["plan_id"], "request_id": plan["requests"][nid], "prompt": "rewrite"},
            )

        a, b, c = members
        attempts = await asyncio.gather(submit(a), submit(b), submit(a), submit(b))
        assert {r.status_code for r in attempts} == {202}
        assert len({r.json()["job_id"] for r in attempts}) == m.pool.enqueue_job.await_count == 2
        await cache.delete(key)
        assert (await submit(c)).status_code == 409
        assert (await submit(a)).json() == attempts[0].json()
        assert m.pool.enqueue_job.await_count == 2


async def test_compare_choice_requires_the_same_live_content_before_and_after_queueing(graph, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from app.agents.execution_scope import bind_scope
    from app.api.v1 import runs
    from app.core.media_receipt import content_key, preview_checksum
    from app.models.thread import Message

    c, base, factory, _, _ = graph
    queue = AsyncMock()
    monkeypatch.setattr(runs, "get_arq_pool", AsyncMock(return_value=queue))
    monkeypatch.setattr(runs, "clear_run_cancelled", AsyncMock())
    monkeypatch.setattr(runs, "schedule_auto_title_generation", Mock())
    monkeypatch.setattr(runs, "_safe_publish", AsyncMock())
    (await c.put("settings/providers", json={"deepseek_api_key": "dummy-local-test-only"})).raise_for_status()
    async with factory() as db:
        node = CanvasNode(
            canvas_id=base.split("/")[-1],
            node_type="text",
            title="返航",
            status="done",
            version=2,
            output={"active_version": 2, "active_version_id": "b2", "text": "灯塔"},
        )
        db.add(node)
        await db.commit()
        choice = {
            "slot": "B",
            "node_id": node.id,
            "evaluation_version": 1,
            "version": 2,
            "version_id": "b2",
            "preview_checksum": preview_checksum(node),
            "confirm_only": True,
        }
    params = {"message": "我选定方案 B", "selected_node_ids": [node.id]}
    for change in (
        {"version": 1},
        {"node_id": "deleted"},
        {"version_id": "b3"},
        {"preview_checksum": 123},
        {"draft": 9},
    ):
        denied = await c.post(base + "/runs", json={**params, "turn_binding": {"candidate": {**choice, **change}}})
        assert denied.status_code == 409, denied.text
    queue.enqueue_job.assert_not_awaited()
    accepted = await c.post(base + "/runs", json={**params, "turn_binding": {"candidate": choice}})
    assert accepted.status_code == 202, accepted.text
    queue.enqueue_job.assert_awaited_once()
    async with factory() as db:
        msg = await db.get(Message, accepted.json()["message_id"])
        binding = msg.metadata_json["turn_binding"]
        assert binding["candidate"] == {**choice, "content": content_key(node)}
        run = await db.get(AgentRun, accepted.json()["run_id"])
        assert run.state["run_config"]["turn_binding"] == binding
        scope = bind_scope("方案 B", [node], [node.id], binding=binding)
        assert scope.read_only and not scope.clarify
        binding["candidate"]["confirm_only"] = False
        assert not bind_scope("方案 B", [node], [node.id], binding=binding).read_only
        node.output = {**node.output, "text": "内容已替换"}
        for nodes in ([], [node]):
            stale = bind_scope("调整配色", nodes, [node.id], binding=binding)
            assert stale.read_only and stale.clarify and node.id in stale.excluded


@pytest.mark.parametrize(
    "change", ["member", "boundary", "fixed", "busy", "locked", "group_busy", "group_lease", "fixed_busy", "valid"]
)
async def test_layout_commit_checks_preview_before_any_move(graph, change, monkeypatch):
    c, base, factory, events, _ = graph
    a, b, f = [(await _node(c, base, position_x=x, position_y=30))["id"] for x in (10, 240, 510)]
    g = (await _node(c, base, width=800, height=500, config={"is_group": True, "member_node_ids": [a, b, f]}))["id"]
    payload = {
        "nodes": [{"id": a, "position_x": 101}, {"id": b, "position_x": 311}],
        "layout_expected": {
            g: {"width": 800, "config": {"member_node_ids": [a, b, f]}},
            a: {"position_x": 10},
            b: {"position_x": 240},
            f: {"position_x": 510},
        },
    }
    async with factory() as db:
        n = await db.get(
            CanvasNode, {"member": g, "boundary": g, "fixed": f, "fixed_busy": f, "group_busy": g}.get(change, b)
        )
        if change == "member":
            n.config = {**n.config, "member_node_ids": [a, f]}
        if change == "boundary":
            n.width = 850
        if change == "fixed":
            n.position_x = 500
        if change == "group_lease":

            async def locks(ids, **kwargs):
                return {g} & set(ids)

            monkeypatch.setattr("app.core.redis.is_nodes_locked_batch", locks)
        if change in ("group_busy", "busy", "fixed_busy"):
            n.status = "generating"
        if change == "locked":
            n.config = {"locked": True}
        await db.commit()
    events.clear()
    result = await c.patch(base + "/nodes/batch", json=payload)
    ok = change in ("valid", "fixed_busy")
    assert result.status_code == (200 if ok else 409), result.text
    assert len(events) == int(ok)
    async with factory() as db:
        assert (await db.get(CanvasNode, a)).position_x == (101 if ok else 10)
        assert (await db.get(CanvasNode, b)).position_x == (311 if ok else 240)


def test_only_guarded_geometry_can_cross_the_normal_batch_limit():
    from pydantic import ValidationError

    from app.schemas.canvas import BatchNodePatchRequest

    rows = [{"id": f"node{i}", "position_x": i} for i in range(501)]
    expected = {r["id"]: {"position_x": 0} for r in rows}
    assert len(BatchNodePatchRequest(nodes=rows, layout_expected=expected).nodes) == 501
    for bad in [None, {}, {**expected, "node500": {}}]:
        with pytest.raises(ValidationError):
            BatchNodePatchRequest(nodes=rows, layout_expected=bad)
    for altered in [{"title": "unexpected"}, {"config": {"member_node_ids": []}}, {"id": "node0"}]:
        with pytest.raises(ValidationError):
            BatchNodePatchRequest(nodes=[*rows[:-1], {**rows[-1], **altered}], layout_expected=expected)


async def test_large_layout_conflict_in_last_row_does_not_commit_first_five_hundred(graph):
    c, base, factory, events, _ = graph
    cid = base.split("/")[-1]
    async with factory() as db:
        rows = [CanvasNode(canvas_id=cid, node_type="text", title="sample", position_x=i) for i in range(501)]
        db.add_all(rows)
        await db.commit()
    payload = {
        "nodes": [{"id": n.id, "position_x": -1} for n in rows],
        "layout_expected": {n.id: {"position_x": i} for i, n in enumerate(rows)},
    }
    last = payload["layout_expected"][rows[-1].id]
    last["position_x"] = 1234
    events.clear()
    assert (await c.patch(base + "/nodes/batch", json=payload)).status_code == 409
    assert not events
    async with factory() as db:
        assert (await db.get(CanvasNode, rows[0].id)).position_x == 0
    last["position_x"] = 500
    result = await c.patch(base + "/nodes/batch", json=payload)
    assert result.status_code == 200 and len(result.json()["updated"]) == 501
    assert len(events) == 1


async def test_missing_speech_and_conflicting_sound_never_reserve_work(graph, monkeypatch):
    from unittest.mock import AsyncMock

    from app.api.v1 import nodes
    from app.models.audit import UsageAuditLog
    from app.models.direct_job import DirectJob
    from app.models.task import TaskItem

    c, base, factory, _, _ = graph
    pool = AsyncMock()
    monkeypatch.setattr(nodes, "get_arq_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(nodes, "is_node_locked", AsyncMock(return_value=False))
    (
        await c.put("settings/providers", json={"deepseek_api_key": "fixture", "volcengine_ark_api_key": "fixture"})
    ).raise_for_status()
    audio = (await _node(c, base, node_type="audio"))["id"]
    video = (await _node(c, base, node_type="video"))["id"]
    for target, spec, params, reason in [
        (audio, "seed-audio-1.0", {}, "语音"),
        (audio, "Seed Audio 1.0", {}, "语音"),
        (video, "seedance", {"audio": False, "generate_audio": True}, "冲突"),
    ]:
        result = await c.post(
            f"nodes/{target}/execute-direct",
            json={
                "model": spec,
                "prompt": "sample",
                "request_id": "uncharged",
                "params": params,
            },
        )
        assert result.status_code == 400 and reason in result.json()["detail"]
    from app.models.canvas import CanvasEdge

    async with factory() as db:
        source = CanvasEdge(
            canvas_id=base.split("/")[-1], source_node_id=audio, target_node_id=video, edge_meta={"slot": "reference"}
        )
        db.add(source)
        await db.commit()
        result = await c.post(
            f"nodes/{video}/execute-direct", json={"model": "seedance", "prompt": "sample", "params": {"audio": False}}
        )
        assert result.status_code == 400 and "冲突" in result.json()["detail"]
        await db.delete(source)
        await db.commit()
    pool.enqueue_job.assert_not_called()
    async with factory() as db:
        for model, column in [
            (DirectJob, DirectJob.node_id),
            (TaskItem, TaskItem.target_node_id),
            (UsageAuditLog, UsageAuditLog.node_id),
        ]:
            assert not await db.scalar(select(model.id).where(column.in_([audio, video])))
    # Reusing the key after an unaccepted request is allowed, and double clicking cannot enqueue twice.
    payload = {"model": "seedance", "prompt": "sample", "request_id": "uncharged", "params": {"audio": False}}
    first = await c.post(f"nodes/{video}/execute-direct", json=payload)
    assert first.status_code == 202
    assert (await c.post(f"nodes/{video}/execute-direct", json=payload)).json() == first.json()
    assert pool.enqueue_job.await_count == 1
    assert pool.enqueue_job.await_args.args[4] == {"generate_audio": False}


async def test_shared_pending_approval_does_not_follow_user_after_setup_or_source_deletion(graph, monkeypatch):
    from unittest.mock import AsyncMock

    from app.models import CanvasEdge, TaskItem, UsageAuditLog
    from app.models.collaboration import EditPermissionGrant
    from app.models.team import Team, TeamMember
    from app.orchestration import approvals
    from app.orchestration.generation_contract import bind_generation_inputs

    c, _, factory, _, owner = graph
    original = dict(c.headers)
    member, other = await _canvas(c)
    pool = AsyncMock()
    monkeypatch.setattr(approvals, "get_arq_pool", AsyncMock(return_value=pool))
    async with factory() as db:
        team = Team(name="Creation", owner_id=owner)
        db.add(team)
        await db.flush()
        db.add(TeamMember(team_id=team.id, user_id=member, role="member"))
        canvas = Canvas(user_id=owner, space_type="team", team_id=team.id, title="Shared")
        db.add(canvas)
        await db.flush()
        grant = dict(resource_type="canvas", resource_id=canvas.id, grantee_user_id=member, granted_by_user_id=owner)
        access = EditPermissionGrant(**grant)
        run = AgentRun(
            canvas_id=canvas.id,
            status="waiting_approval",
            goal="test",
            state={"run_config": {"requester_user_id": member}},
        )
        src = CanvasNode(
            canvas_id=canvas.id, node_type="image", status="done", output={"url": "test.png", "active_version": 1}
        )
        target = CanvasNode(canvas_id=canvas.id, node_type="video", status="needs_review", config={"prompt": "test"})
        db.add_all([access, run, src, target])
        await db.flush()
        task = TaskItem(
            run_id=run.id,
            canvas_id=canvas.id,
            target_node_id=target.id,
            title="video",
            instruction="test",
            assigned_agent="video_agent",
            status="pending",
            result_payload={
                "model_spec": "volcengine:doubao-seedance-2-5-260628",
                "awaiting_approval": True,
                "params": {"audio": False},
                "requester_user_id": member,
            },
        )
        db.add_all(
            [
                task,
                CanvasEdge(
                    canvas_id=canvas.id,
                    source_node_id=src.id,
                    target_node_id=target.id,
                    edge_meta={"slot": "first_frame"},
                ),
            ]
        )
        await bind_generation_inputs(db, canvas.id, [task], set())
        await db.commit()
    base = f"canvases/{canvas.id}"
    path = f"/runs/{run.id}/approve"
    body = {"approved_task_ids": [task.id]}
    assert (await c.get(base)).json()["can_edit"]
    (
        await c.put("settings/providers", json={"deepseek_api_key": "fixture", "volcengine_ark_api_key": "fixture"})
    ).raise_for_status()
    (await c.get(other)).raise_for_status()
    assert (await c.post(other + path, json=body)).status_code == 404
    assert (await c.post(base + path, json=body, headers=original)).status_code == 403
    (await c.delete("permissions/grants/" + access.id, headers=original)).raise_for_status()
    assert (await c.post(base + path, json=body)).status_code == 403
    (
        await c.delete(f"{base}/nodes/{src.id}", headers=original, params={"operation_id": uuid.uuid4().hex})
    ).raise_for_status()
    async with factory() as db:
        db.add(EditPermissionGrant(**grant))
        await db.commit()
    reviewed = {
        **body,
        "reviewed_tasks": {
            task.id: {
                "target_node_id": target.id,
                "estimated_cny": 1.0,
                "generate_audio": False,
            }
        },
    }
    stale = await c.post(base + path, json=reviewed)
    assert stale.status_code == 409
    # Legacy clients can also receive an idempotent no-op after cancellation.
    legacy = await c.post(base + path, json=body)
    assert legacy.status_code == 409 or (legacy.status_code == 200 and legacy.json()["approved_task_ids"] == [])
    pool.enqueue_job.assert_not_called()
    async with factory() as db:
        assert (await db.get(TaskItem, task.id)).status != "ready"
        assert not await db.scalar(select(UsageAuditLog.id).where(UsageAuditLog.run_id == run.id))


@pytest.fixture
def home_uploads(tmp_path, monkeypatch):
    from app.api.v1 import assets, runs
    from app.core.config import get_settings
    from app.storage.local import LocalStorageProvider

    # The graph fixture copies this directory alongside the PostgreSQL dump.
    # Do not leave uploads in the developer's configured storage directory.
    root = tmp_path / "assets"
    storage = LocalStorageProvider(get_settings().model_copy(update={"storage_local_root": str(root)}))
    monkeypatch.setattr(assets, "get_storage_provider", lambda: storage)
    monkeypatch.setattr(runs, "get_storage_provider", lambda: storage)
    return root


@pytest.mark.usefixtures("home_uploads")
async def test_home_import_receipts_are_personal_idempotent_and_item_scoped(graph):
    import io

    from PIL import Image

    c, _, _, _, _ = graph
    data = io.BytesIO()
    Image.new("RGB", (32, 16)).save(data, "PNG")
    key = uuid.uuid4().hex
    files = {"file": ("home.png", data.getvalue(), "image/png")}
    endpoint = "assets/import-receipts/" + key

    async def upload(item):
        return (await c.post("assets/upload", data={"import_id": item}, files=files)).raise_for_status().json()

    assert (await c.get(endpoint)).raise_for_status().json() is None
    first = await upload(key)
    assert (await c.get(endpoint)).raise_for_status().json()["id"] == first["id"]
    assert (await upload(key))["id"] == first["id"]
    assert (await upload(uuid.uuid4().hex))["id"] != first["id"]
    assert (
        await c.post("assets/upload", data={"import_id": key, "space_type": "team"}, files=files)
    ).status_code == 400
    await _canvas(c)
    assert (await c.get(endpoint)).raise_for_status().json() is None
    assert (await upload(key))["id"] != first["id"]


async def test_home_submission_requires_the_original_thread_asset_and_active_version(graph, monkeypatch, home_uploads):
    import io
    from unittest.mock import AsyncMock, Mock

    from PIL import Image

    from app.api.v1 import runs
    from app.models.asset import Asset

    c, base, factory, _, _ = graph
    queue = AsyncMock()
    monkeypatch.setattr(runs, "get_arq_pool", AsyncMock(return_value=queue))
    monkeypatch.setattr(runs, "clear_run_cancelled", AsyncMock())
    monkeypatch.setattr(runs, "schedule_auto_title_generation", Mock())
    monkeypatch.setattr(runs, "_safe_publish", AsyncMock())
    (await c.put("settings/providers", json={"deepseek_api_key": "fixture"})).raise_for_status()
    thread = (await c.get(base)).raise_for_status().json()["threads"][0]["id"]
    data = io.BytesIO()
    Image.new("RGB", (22, 22)).save(data, "PNG")
    attachments = []
    for _ in range(2):
        key = uuid.uuid4().hex
        asset = (
            (
                await c.post(
                    "assets/upload", data={"import_id": key}, files={"file": ("same.png", data.getvalue(), "image/png")}
                )
            )
            .raise_for_status()
            .json()
        )
        nid = "nod_" + key
        await _node(
            c,
            base,
            id=nid,
            node_type="image",
            status="done",
            config={"params": {"is_uploaded": True}},
            output={"active_version": 1, "asset_id": asset["id"], "url": asset["url"]},
        )
        attachments.append({"id": asset["id"], "url": asset["url"], "node_id": nid, "media_type": "image"})

    selected = [a["node_id"] for a in attachments]
    payload = {
        "message": "保留原稿",
        "home_import": True,
        "thread_id": thread,
        "attachments": attachments,
        "selected_node_ids": selected,
    }
    assert (await c.post(base + "/runs", json={**payload, "home_import": "false"})).status_code == 422
    for changed in (
        {"thread_id": "missing"},
        {"selected_node_ids": selected[::-1]},
        {"attachments": attachments[1:]},
        {"attachments": [{**attachments[0], "id": attachments[1]["id"]}, attachments[1]]},
        {"attachments": [{**attachments[0], "url": attachments[1]["url"]}, attachments[1]]},
        {"attachments": [{**attachments[0], "media_type": "video"}, attachments[1]]},
    ):
        response = await c.post(base + "/runs", json={**payload, **changed})
        assert response.status_code == 409, response.text
    async with factory() as db:
        for item in attachments:
            saved = await db.get(Asset, item["id"])
            assert (home_uploads / saved.object_key).read_bytes() == data.getvalue()
        node = await db.get(CanvasNode, nid)
        original = node.output
        for stale in ({"active_version": 2}, {"url": attachments[0]["url"]}):
            node.output = {**original, **stale}
            await db.commit()
            assert (await c.post(base + "/runs", json=payload)).status_code == 409
    queue.enqueue_job.assert_not_awaited()
    async with factory() as db:
        node = await db.get(CanvasNode, nid)
        node.output = original
        await db.commit()
    result = await c.post(base + "/runs", json=payload)
    assert result.status_code == 202, result.text
    queue.enqueue_job.assert_awaited_once()
