"""Manual edits must survive concurrent clients, slim bootstrap and failed notifications."""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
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
    output = events[-1].data["nodes"][0]["output"]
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
    from unittest.mock import Mock

    from app.api.v1 import runs

    m = manual
    assert (await m.submit()).status_code == 202
    monkeypatch.setattr(runs, "get_redis", Mock(side_effect=ConnectionError))
    cancel = await m.c.post(f"{m.base}/nodes/{m.node}/cancel-generation")
    assert cancel.raise_for_status().json()["status"] == "cancelled"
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
            return await direct_jobs.claim(db, job_id, m.node, m.user)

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
