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
