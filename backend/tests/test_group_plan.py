"""Group review must survive collaborative edits and parent settlement."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.direct_job import DirectJob
from app.schemas.execution import NodeDirectExecuteRequest
from app.services import direct_jobs
from app.services import group_plan as grp


@pytest.fixture
async def graph(monkeypatch):
    cache = {}
    monkeypatch.setattr(
        grp,
        "get_redis",
        lambda: SimpleNamespace(
            get=AsyncMock(side_effect=cache.get), set=AsyncMock(side_effect=lambda k, v, ex: cache.update({k: v}))
        ),
    )
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(Canvas(id="canvas", title="雨站"))
        await db.flush()
        nodes = [
            CanvasNode(
                canvas_id="canvas", id=i, node_type="text", title=i, config={"prompt": "rewrite"}, output={"text": i}
            )
            for i in "ABC"
        ]
        group = CanvasNode(
            canvas_id="canvas", id="G", node_type="text", config={"is_group": True, "member_node_ids": ["A", "B"]}
        )
        db.add_all([group, *nodes])
        await db.commit()
        yield db, group, *nodes
    await engine.dispose()


def edge(src, dst, **meta):
    return CanvasEdge(canvas_id="canvas", source_node_id=src, target_node_id=dst, edge_meta=meta)


async def approve(db, group, selected=None):
    before = await grp.preview(db, group, "u", grp.Preview(selected=selected))
    assert "requests" not in before
    return await grp.preview(db, group, "u", grp.Preview(selected=before["selected"], confirm=before["fingerprint"]))


def payload(data, i):
    return NodeDirectExecuteRequest(
        group_plan_id=data["plan_id"],
        request_id=data["requests"][i],
        prompt="rewrite",
        parent_requests={p: data["requests"][p] for p in data["parents"][i]},
    )


def conflict():
    return pytest.raises(HTTPException, match="409")


@pytest.mark.parametrize("change", ["swap", "add", "prompt", "model", "params", "version", "locked", "edge", "derived"])
async def test_stale_before_and_after_confirm(graph, change):
    db, g, a, b, c = graph
    plan = await approve(db, g)
    if change in ("swap", "add"):
        g.config = {**g.config, "member_node_ids": list("AC" if change == "swap" else "ABC")}
    elif change == "edge":
        db.add(edge("C", "B", slot="reference"))
    elif change == "derived":
        db.add(edge("C", "B", relation="derived"))
    elif change == "version":
        b.output = {"text": "changed"}
    else:
        b.config = {**b.config, change: {"n": 2} if change == "params" else True if change == "locked" else "changed"}
    await db.commit()
    result = await grp.preview(db, g, "u", grp.Preview(selected=plan["selected"], confirm=plan["fingerprint"]))
    assert "plan_id" not in result and "C" not in result["selected"]
    with conflict():
        await grp.verify(db, "u", "A", payload(plan, "A"))
    assert not (await db.scalars(select(DirectJob))).all()


async def test_move_replay_identity_and_parent_receipt(graph):
    db, g, a, b, c = graph
    db.add_all(
        [edge("A", "B", slot="reference"), edge("A", "B", slot="first_frame"), edge("A", "B", relation="derived")]
    )
    await db.commit()
    plan = await approve(db, g, ["A", "B"])
    assert plan["waves"] == [["A"], ["B"]] and plan["parents"]["B"] == ["A"]
    assert len(plan["items"][1]["inputs"]) == 2
    a.position_x += 30
    await db.commit()
    pa, pb = payload(plan, "A"), payload(plan, "B")
    for user, p in [
        ("other", pa),
        ("u", pa.model_copy(update={"prompt": "new"})),
        ("u", pa.model_copy(update={"request_id": "new"})),
    ]:
        with conflict():
            await grp.verify(db, user, "A", p)
    await grp.verify(db, "u", "A", pa)
    job, _ = await direct_jobs.reserve(
        db, "A", "u", pa.request_id, "first", {}, busy=False, validated_target=direct_jobs.target_key(a)
    )
    assert (await direct_jobs.replay(db, "u", pa.request_id, "A", "first")).id == job.id
    with conflict():
        await grp.verify(db, "u", "B", pb.model_copy(update={"parent_requests": {}}))
    a.status = "done"
    a.output = {"text": "new"}
    job.status = "done"
    job.result_hash = direct_jobs.output_key(a)
    await db.commit()
    await grp.verify(db, "u", "B", pb)
    await direct_jobs.reserve(
        db,
        "B",
        "u",
        pb.request_id,
        "second",
        pb.parent_requests,
        busy=False,
        validated_target=direct_jobs.target_key(b),
    )


async def test_independent_copy_lock_cycle_and_blocked_inputs(graph):
    db, g, a, b, c = graph
    db.add(edge("A", "B", relation=" Derived "))
    await db.commit()
    assert (await approve(db, g))["waves"] == [["A"]]
    assert (await approve(db, g, ["A", "B"]))["parents"] == {"A": [], "B": []}
    db.add_all([edge("B", "A"), edge("A", "B")])
    await db.commit()
    circular = await approve(db, g, ["A", "B"])
    assert not circular["waves"] and all(r["blocked"] for r in circular["items"])
    a.config = {"locked": True}
    await db.commit()
    assert (await approve(db, g, ["A", "B"]))["parents"] == {"B": []}
    a.output = {}
    await db.commit()
    assert not (await approve(db, g, ["B"]))["waves"]


@pytest.mark.parametrize("legacy", [None, "audio", "with_audio"])
async def test_http_entry_issues_only_authorized_requests_replays_and_stops_on_drift(graph, monkeypatch, legacy):
    from app.api.v1 import nodes

    db, g, a, b, c = graph
    user = SimpleNamespace(id="u")
    submit = AsyncMock()

    async def editable(db, node_id, user_id):
        assert user_id == user.id
        return await db.get(CanvasNode, node_id)

    monkeypatch.setattr(nodes, "get_editable_node", editable)
    monkeypatch.setattr(nodes, "get_arq_pool", AsyncMock(return_value=SimpleNamespace(enqueue_job=submit)))
    monkeypatch.setattr(nodes, "read_user_credentials", lambda *a: {"volcengine_ark_api_key": "fixture"})
    monkeypatch.setattr(nodes, "require_user_credentials_for_generation", lambda *a, **kw: None)
    monkeypatch.setattr(nodes, "is_node_locked", AsyncMock(return_value=False))
    if legacy:
        a.node_type = "video"
        a.config = {"prompt": "rewrite", "model": "volcengine:doubao-seedance-2-5-260628", "params": {legacy: False}}
        await db.commit()
    before = await nodes.preview_group_plan(g.id, grp.Preview(), user, db)
    plan = await nodes.preview_group_plan(
        g.id, grp.Preview(selected=before["selected"], confirm=before["fingerprint"]), user, db
    )
    first, other = payload(plan, a.id), payload(plan, b.id)
    if legacy:
        first.model = a.config["model"]
        first.params = {legacy: False}
        with conflict():
            await nodes.execute_node_direct_endpoint(
                a.id, first.model_copy(update={"params": {legacy: True}}), user, db
            )
    receipt = await nodes.execute_node_direct_endpoint(a.id, first, user, db)
    if legacy:
        assert first.params == {legacy: False}
        assert submit.await_args.args[4] == {"generate_audio": False}
    assert receipt.status == "queued"
    g.config = {**g.config, "member_node_ids": ["A", "C"]}
    await db.commit()
    repeated = await nodes.execute_node_direct_endpoint(a.id, first, user, db)
    assert repeated.job_id == receipt.job_id
    with conflict():
        await nodes.execute_node_direct_endpoint(b.id, other, user, db)
    submit.assert_awaited_once()
    assert submit.await_args.args[1:3] == ("A", "rewrite")
    assert list(await db.scalars(select(DirectJob.node_id))) == ["A"]


@pytest.mark.parametrize("purpose", ["separate", "dubbing", "legacy", "generate"])
def test_audio_preview_preserves_manual_studio_semantics(purpose):
    params = {"is_uploaded": True, "confirm_overwrite": True, "subtitles": True, "dubbing_config": {"lang": "en"}}
    if purpose != "legacy":
        params["audio_task_type"] = purpose
    config = {"model": "volcengine:doubao-seed-audio-1-5-261128", "prompt": "配音原稿", "params": params}
    cmd = grp.command(CanvasNode(node_type="audio", config=config))
    assert cmd["prompt"] == ("" if purpose in {"dubbing", "legacy"} else "配音原稿")
    assert cmd["params"]["subtitles"] is (purpose != "separate")
    assert not ({"is_uploaded", "confirm_overwrite"} & cmd["params"].keys())
    assert params["subtitles"] is True and params["is_uploaded"] is True


async def test_group_prices_script_and_drive_without_persisting_estimate_only_fields(graph):
    from app.core.pricing import estimate_generation_cost_cny

    db, g, a, b, c = graph
    a.node_type = "audio"
    a.config = {"model": "minimax:speech-2.8-hd", "prompt": "雨夜" * 250}
    b.node_type = "video"
    b.config = {"model": "kling:kling-v3", "prompt": "火车出站"}
    c.node_type = "audio"
    c.output = {"url": "drive", "duration": 11}
    db.add(edge(c.id, b.id, slot="audio_drive"))
    await db.commit()
    plan = await approve(db, g)
    commands = {item["id"]: item for item in plan["items"]}
    for node, context in [(a, {"prompt": a.config["prompt"]}), (b, {"audio_drive_duration": 11})]:
        model = node.config["model"]
        quoted, _ = estimate_generation_cost_cny(node.node_type, model, context)
        assert quoted != estimate_generation_cost_cny(node.node_type, model, {})[0]
        assert commands[node.id]["cost"] == quoted
        assert commands[node.id]["params"] == {}
    c.output = {"url": "drive", "duration": 6}
    await db.commit()
    with conflict():
        await grp.verify(db, "u", b.id, payload(plan, b.id).model_copy(update=grp.command(b)))


async def test_submitted_parent_may_land_but_must_not_silently_change_input_labels(graph):
    db, group, parent, child, _ = graph
    db.add(edge(parent.id, child.id))
    await db.commit()
    plan = await approve(db, group)
    pa, pb = payload(plan, parent.id), payload(plan, child.id)
    await grp.verify(db, "u", parent.id, pa)
    job, _ = await direct_jobs.reserve(
        db, parent.id, "u", pa.request_id, "first", {}, busy=False, validated_target=direct_jobs.target_key(parent)
    )
    parent.status = job.status = "done"
    parent.output = {"text": "new"}
    job.result_hash = direct_jobs.output_key(parent)
    await db.commit()
    await grp.verify(db, "u", child.id, pb)
    parent.title = "不是原先确认的标签"
    await db.commit()
    with conflict():
        await grp.verify(db, "u", child.id, pb)


async def test_input_storage_identity_is_reviewed_even_when_public_url_has_not_changed(graph):
    db, group, a, b, src = graph
    src.node_type = "image"
    src.output = {"url": "preview", "object_key": "one"}
    db.add(edge(src.id, b.id))
    await db.commit()
    plan = await approve(db, group)
    src.output = {**src.output, "object_key": "two"}
    await db.commit()
    with conflict():
        await grp.verify(db, "u", a.id, payload(plan, a.id))


async def test_repairing_external_history_must_not_auto_add_a_blocked_job_at_confirmation(graph):
    db, group, a, b, src = graph
    src.output = {"text": "draft", "active_version": 1, "versions": [{"version": 2}]}
    db.add(edge(src.id, b.id))
    await db.commit()
    partial = await grp.preview(db, group, "u", grp.Preview())
    assert partial["waves"] == [[a.id]]
    src.output = {**src.output, "versions": [{"version": 1}]}
    await db.commit()
    refreshed = await grp.preview(
        db, group, "u", grp.Preview(selected=partial["selected"], confirm=partial["fingerprint"])
    )
    assert refreshed["waves"] == [[a.id, b.id]] and "plan_id" not in refreshed
    current = await approve(db, group)
    src.output = {**src.output, "versions": [{"version": 2}]}
    await db.commit()
    with conflict():
        await grp.verify(db, "u", b.id, payload(current, b.id))


async def test_preview_uses_worker_order_for_simultaneous_edges_and_blocks_unknown_slots(graph):
    from datetime import UTC, datetime, timedelta

    db, group, a, b, c = graph
    stamp = datetime.now(UTC)
    a.created_at = stamp - timedelta(seconds=1)
    c.created_at = stamp
    first, second = edge(a.id, b.id, slot="ref"), edge(c.id, b.id)
    first.id, second.id = "edge_z", "edge_a"
    first.created_at = second.created_at = stamp
    db.add_all([first, second])
    await db.commit()
    initial = await approve(db, group)
    inputs = initial["items"][1]["inputs"]
    assert [s["id"] for s in inputs] == ["A", "C"] and inputs[0]["slot"] == "reference"
    first.edge_meta = {"slot": "not-a-real-slot"}
    await db.commit()
    checked = await approve(db, group)
    assert checked["waves"] == [["A"]] and "槽位" in checked["items"][1]["reason"]
