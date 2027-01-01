"""Regressions for graph commit ordering, undo, versions, clone and approval consistency."""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from test_canvas_stability import _canvas, _node
from test_canvas_stability import graph as graph

from app.agents import canvas_ops
from app.agents.deps import AgentDeps, RunCostTracker
from app.agents.ops import batch_executor
from app.agents.ops.batch_rules import _is_node_upload_sourced
from app.agents.ops.versions import dispatch_set_active_version
from app.api.v1 import canvas_elements, canvases, library, shares
from app.core.config import Settings
from app.models import AgentRun, Canvas, CanvasEdge, CanvasNode, Message, TaskItem, Thread, User
from app.models.canvas import CanvasDeletion, CanvasEditRevision, CanvasSyncRequest
from app.models.library import WorkflowTemplate
from app.orchestration.derived_outputs import _dubbed_video_target
from app.orchestration.upstream_media import _is_uploaded_media_node
from app.services import canvas_edits
from app.services.canvas_clone import copy_canvas_media
from app.storage.base import MAX_VIDEO_BYTES, StorageObjectTooLargeError, StorageProvider, StoredObject
from app.storage.local import LocalStorageProvider


@pytest.mark.parametrize("delete", [True, False])
async def test_late_publish_does_not_change_committed_receipt(graph, monkeypatch, delete):
    c, base, factory, events, _ = graph
    cid = base.split("/")[-1]
    nid = (await _node(c, base))["id"]
    path = base + "/nodes/" + nid
    waiting, resume = asyncio.Event(), asyncio.Event()

    async def delay_first(_, evt):
        if evt.data.get("edit_revision") == 2:
            waiting.set()
            await resume.wait()
        events.append(evt)

    monkeypatch.setattr(canvas_edits, "publish_canvas_event", delay_first)
    monkeypatch.setattr(canvases, "get_latest_stream_id", AsyncMock(return_value="0-0"))
    first = asyncio.create_task(c.patch(path, json={"title": "A"}))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        if delete:
            (await c.delete(path)).raise_for_status()
        else:
            (await c.patch(path, json={"title": "B", "expected": {"title": "A"}})).raise_for_status()
        snapshot = (await c.get(base + "/bootstrap?include_versions=false")).raise_for_status().json()
        assert snapshot["runtime"]["edit_revision"] == 3
        assert [node["title"] for node in snapshot["canvas"]["nodes"]] == ([] if delete else ["B"])
    finally:
        resume.set()
        receipt = await first
    assert receipt.raise_for_status().json()["title"] == "A"
    assert [e.data["edit_revision"] for e in events] == [1, 3, 2]
    async with factory() as db:
        assert (await db.get(CanvasEditRevision, cid)).revision == 3
        assert not await db.scalar(select(CanvasSyncRequest.id).where(CanvasSyncRequest.canvas_id == cid))


async def test_delete_prunes_approvals_descendants_and_reconciles_background_reply(graph, monkeypatch):
    c, base, factory, events, _ = graph
    cid = base.split("/")[-1]
    cancelled = AsyncMock()
    monkeypatch.setattr(canvas_elements, "_safe_set_task_cancelled", cancelled)
    ids = [(await _node(c, base, node_type="image"))["id"] for _ in range(4)]
    tasks = [uuid.uuid4().hex for _ in ids]
    edge_id = uuid.uuid4().hex
    async with factory() as db:
        thread = Thread(canvas_id=cid)
        db.add(thread)
        await db.flush()
        approval = AgentRun(
            canvas_id=cid,
            thread_id=thread.id,
            goal="test",
            status="waiting_approval",
            state={
                "waiting_approval_task_ids": tasks[:3],
                "changeset": [
                    {"kind": "generate", "task_id": tasks[1]},
                    {"kind": "create_edge", "task_id": tasks[1], "edge_id": edge_id},
                ],
            },
        )
        late = AgentRun(
            canvas_id=cid,
            thread_id=thread.id,
            goal="background",
            status="completed",
            state={"cost": RunCostTracker(reserved_cny=1).to_dict(), "generation_outcomes": {"pending": 1}},
        )
        db.add_all(
            [
                approval,
                late,
                CanvasEdge(
                    id=edge_id,
                    canvas_id=cid,
                    source_node_id=ids[2],
                    target_node_id=ids[1],
                    edge_meta={"auto_dependency": True},
                ),
            ]
        )
        await db.flush()
        reply = Message(
            thread_id=thread.id,
            sender_role="assistant",
            metadata_json={"run_id": late.id, "generation_outcomes": {"pending": 1}},
        )
        db.add(reply)
        for i, nid in enumerate(ids):
            (await db.get(CanvasNode, nid)).status = "needs_review" if i < 3 else "queued"
            db.add(
                TaskItem(
                    id=tasks[i],
                    canvas_id=cid,
                    run_id=approval.id if i < 3 else late.id,
                    target_node_id=nid,
                    title="x",
                    instruction="",
                    assigned_agent="image_agent",
                    status="pending" if i < 3 else "ready",
                    depends_on=[tasks[0]] if i == 1 else [],
                    result_payload={"estimated_cny": 1, "awaiting_approval": i < 3},
                )
            )
        await db.commit()

    op = uuid.uuid4().hex
    (
        await c.post(base + "/nodes/batch-delete", json={"node_ids": [ids[0], ids[3]], "operation_id": op})
    ).raise_for_status()
    async with factory() as db:
        live = await db.get(AgentRun, approval.id)
        assert live.status == "waiting_approval"
        assert not live.state["changeset"]
        assert await db.get(CanvasEdge, edge_id) is None
        assert any(e.type == "canvas.remove" and edge_id in e.data["edge_ids"] for e in events)
        assert live.state["waiting_approval_task_ids"] == [tasks[2]]
        assert (await db.get(TaskItem, tasks[2])).result_payload["awaiting_approval"]
        for i in (0, 1, 3):
            task = await db.get(TaskItem, tasks[i])
            assert task.status == "cancelled" and not task.result_payload["awaiting_approval"]
        assert (await db.get(CanvasNode, ids[1])).status == "idle"
        state = (await db.get(AgentRun, late.id)).state
        assert state["generation_outcomes"] == {"cancelled": 1}
        assert not state["cost"]["reserved_cny"]
        assert (await db.get(Message, reply.id)).metadata_json["generation_outcomes"] == {"cancelled": 1}
    assert any(e.type == "run.cost" and e.data["reply_id"] == reply.id for e in events)
    (await c.delete(base + "/nodes/" + ids[2])).raise_for_status()
    async with factory() as db:
        run = await db.get(AgentRun, approval.id)
        assert run.status == "cancelled" and not run.state["waiting_approval_task_ids"]
    assert any(e.type == "run.stopped" and e.run_id == approval.id for e in events)
    assert sorted(x.args[0] for x in cancelled.await_args_list) == sorted(tasks)
    (await c.post(base + "/nodes/restore", json={"operation_ids": [op]})).raise_for_status()
    async with factory() as db:
        assert (await db.get(CanvasNode, ids[0])).status == "idle"
        assert (await db.get(TaskItem, tasks[0])).status == "cancelled"


async def test_group_undo_rejects_moved_or_missing_members_until_safe(graph):
    c, base, factory, _, _ = graph
    a, b = [(await _node(c, base))["id"] for _ in range(2)]
    group = (await _node(c, base, config={"is_group": True, "member_node_ids": [a, b]}))["id"]
    op, other = [uuid.uuid4().hex for _ in range(2)]
    (await c.delete(base + "/nodes/" + group, params={"operation_id": op})).raise_for_status()
    newer = (await _node(c, base, config={"is_group": True, "member_node_ids": [a]}))["id"]
    restore = base + "/nodes/restore"
    assert (await c.post(restore, json={"operation_ids": [op]})).status_code == 409
    (await c.delete(base + "/nodes/" + newer)).raise_for_status()
    (await c.delete(base + "/nodes/" + b, params={"operation_id": other})).raise_for_status()
    assert (await c.post(restore, json={"operation_ids": [op]})).status_code == 409
    async with factory() as db:
        assert not (await db.get(CanvasDeletion, op)).restored
    (await c.post(restore, json={"operation_ids": [op, other]})).raise_for_status()
    async with factory() as db:
        assert (await db.get(CanvasNode, group)).config["member_node_ids"] == [a, b]


async def test_text_autosave_updates_only_active_version_and_respects_lock(graph):
    c, base, _, events, _ = graph
    versions = [{"id": "a", "version": 1, "text": "first"}, {"id": "b", "version": 2, "text": "last"}]
    nid = (
        await _node(
            c, base, output={"active_version": 2, "active_version_id": "b", "versions": versions, "text": "last"}
        )
    )["id"]
    path = base + "/nodes/" + nid
    edit = {
        "expected": {"output_text": "last", "active_version": 2, "active_version_id": "b"},
        "output": {"text": "edited"},
    }
    saved = (await c.patch(path, json=edit)).raise_for_status().json()
    assert [v["text"] for v in saved["output"]["versions"]] == ["first", "edited"]
    assert events[-1].data["nodes"][0]["output"]["versions"][0]["text"] == "edited"
    assert (await c.patch(path, json=edit)).status_code == 409
    for number, text in [(1, "first"), (2, "edited")]:
        res = (await c.patch(path, json={"output": {"active_version": number}})).raise_for_status().json()
        assert res["output"]["text"] == text and res["version"] == number
    (await c.patch(path, json={"config": {"locked": True}})).raise_for_status()
    assert (
        await c.patch(path, json={"output": {"active_version": 1}, "config": {"prompt": "forbidden"}})
    ).status_code == 409


async def test_upload_replacement_and_agent_selection_share_metadata(graph, monkeypatch):
    c, base, factory, events, _ = graph
    gen = {
        "id": "v1",
        "version": 1,
        "url": "a.mp4",
        "model_id": "foo",
        "generation_provider": "foo",
        "object_key": "old",
    }
    old = {
        "last_frame_url": "old",
        "subtitle_text": "old",
        "subtitle_error": "old",
        "media_caption": "old",
        "transcript": "old",
        "vendor_task_id": "old",
    }
    nid = (await _node(c, base, node_type="video", output={**gen, **old, "active_version": 1, "versions": [gen]}))["id"]
    path = base + "/nodes/" + nid
    fresh = {"version": 2, "url": "b.mp4", "prompt": "本地上传: B"}
    result = (
        (await c.patch(path, json={"output": {**gen, **old, "url": "b.mp4", "active_version": 2, "versions": [fresh]}}))
        .raise_for_status()
        .json()
    )
    out = result["output"]
    assert out["source"] == "upload" and out["url"] == "b.mp4"
    assert not set(out).intersection({*old, "object_key", "generation_provider", "active_version_id"})
    assert events[-1].data["nodes"][0]["output"]["source"] == "upload"
    monkeypatch.setattr(canvas_ops, "is_node_locked", AsyncMock(return_value=False))
    async with factory() as db:
        node = await db.get(CanvasNode, nid)
        assert _is_uploaded_media_node(node) and _is_node_upload_sourced(node)
        batch = SimpleNamespace(
            resolve_node=lambda _: node,
            deps=SimpleNamespace(active_node_ids=[]),
            upserted_nodes={},
            touch=lambda _: None,
            new_changeset_entries=[],
            results_lines=[],
            summary_tags=[],
        )
        await dispatch_set_active_version(batch, 0, {"target": nid, "version": 1})
        assert node.output["active_version_id"] == "v1" and node.output["source"] == "generated"
        assert not (node.config.get("params") or {}).get("is_uploaded")
        assert not _is_uploaded_media_node(node) and not _is_node_upload_sourced(node)
        await db.commit()
    again = (await c.patch(path, json={"output": {"active_version": 2}})).raise_for_status().json()["output"]
    assert "active_version_id" not in again and "generation_provider" not in again


@pytest.mark.parametrize("mib", [150, 151, 500, 501])
async def test_bounded_clone_stream_supports_the_video_upload_limit(mib):
    size = mib * 1024 * 1024

    class SparseStore:
        copy_object = StorageProvider.copy_object

        async def download_to_file(self, key, path, *, max_bytes):
            assert max_bytes == MAX_VIDEO_BYTES
            if size > max_bytes:
                raise StorageObjectTooLargeError()
            with path.open("wb") as f:
                f.truncate(size)
            return size

        def build_object_key(self, **kw):
            return "copied.mp4"

        async def put_file(self, f, *, object_key, content_type, size):
            assert f.seek(0, 2) == size
            return StoredObject("fake", object_key, "/copy", None, content_type, size)

    uploaded = []
    operation = copy_canvas_media(SparseStore(), "cid", {"test.mp4": ("video", None, "test")}, uploaded)
    if mib > 500:
        with pytest.raises(HTTPException) as err:
            await operation
        assert err.value.status_code == 413 and uploaded == ["copied.mp4"]
    else:
        media = await operation
        assert media["test.mp4"][0].size == size
        assert uploaded == ["copied.mp4"]


@pytest.mark.parametrize("title_len", [195, 196, 200])
async def test_clone_remaps_comments_derivatives_and_history(graph, tmp_path, monkeypatch, title_len):
    c, base, factory, _, _ = graph
    cid = base.split("/")[-1]
    storage = LocalStorageProvider(
        Settings(storage_local_root=str(tmp_path / "assets"), storage_public_base_url="/static/storage")
    )
    monkeypatch.setattr(shares, "get_storage_provider", lambda: storage)
    source = await storage.put_bytes(b"mock mp4", object_key=f"canvas/{cid}/test.mp4", content_type="video/mp4")
    subtitles = await storage.put_bytes(b"SRT", object_key=f"canvas/{cid}/test.srt", content_type="text/plain")
    async with factory() as db:
        audio, video, edge = [uuid.uuid4().hex for _ in range(3)]
        canvas = await db.get(Canvas, cid)
        canvas.title = "画" * title_len
        canvas.settings = {"comments": [{"id": "cm", "node_id": audio, "text": "play this"}], "shared_public": True}
        aud = {
            "origin_node_id": video,
            "origin_version": 3,
            "ancestor_node_id": "gone",
            "ancestor_version": 8,
            "derived_dubbed_video_node_id": video,
            "dubbed_video_url": source.public_url,
            "subtitle_srt_url": subtitles.public_url,
        }
        db.add_all(
            [
                CanvasNode(
                    id=audio,
                    canvas_id=cid,
                    node_type="audio",
                    output={
                        **aud,
                        "versions": [{**aud, "version": 1}],
                        "spawned_audio_derived_edge_ids": [edge],
                        "spawned_audio_derived_node_ids": [video],
                        "url": "https://example.org/a.wav",
                    },
                    status="done",
                ),
                CanvasNode(
                    id=video,
                    canvas_id=cid,
                    node_type="video",
                    status="done",
                    output={
                        "derived_from_audio_node_id": audio,
                        "url": source.public_url,
                        "object_key": source.object_key,
                    },
                ),
                CanvasEdge(id=edge, canvas_id=cid, source_node_id=audio, target_node_id=video),
            ]
        )
        await db.commit()
    shared = (await c.get(base + "/shared")).raise_for_status().json()
    shared_audio = next(n for n in shared["nodes"] if n["id"] == audio)["output"]
    for file in (shared_audio, shared_audio["versions"][0]):
        assert file["origin_node_id"] == video
        assert file["ancestor_unavailable"] and "ancestor_node_id" not in file and "ancestor_version" not in file
    clone = (await c.post(base + "/clone")).raise_for_status().json()
    assert clone["title"] == "画" * 195 + " (副本)"
    assert len(clone["edges"]) == 1
    a, v = sorted(clone["nodes"], key=lambda n: n["node_type"])
    assert clone["settings"]["comments"][0]["node_id"] == a["id"]
    assert a["output"]["spawned_audio_derived_edge_ids"] == [clone["edges"][0]["id"]]
    assert a["output"]["spawned_audio_derived_node_ids"] == [v["id"]]
    assert v["output"]["derived_from_audio_node_id"] == a["id"]
    assert v["output"]["url"] != source.public_url
    for item in (a["output"], a["output"]["versions"][0]):
        assert item["origin_node_id"] == v["id"] and item["origin_version"] == 3
        assert item["ancestor_unavailable"] and "ancestor_node_id" not in item and "ancestor_version" not in item
        assert item["derived_dubbed_video_node_id"] == v["id"]
        assert item["dubbed_video_url"] == v["output"]["url"]
        assert item["subtitle_srt_url"] != subtitles.public_url
        assert await storage.get_bytes(item["subtitle_srt_url"].split("/static/storage/", 1)[1]) == b"SRT"
    await _canvas(c)
    cross = (await c.post(base + "/clone")).raise_for_status().json()
    assert "comments" not in cross["settings"]
    other_a, other_v = sorted(cross["nodes"], key=lambda n: n["node_type"])
    assert other_a["output"]["versions"][0]["origin_node_id"] == other_v["id"]
    async with factory() as db:
        original = (await db.get(CanvasNode, audio)).output["versions"][0]
        assert original["origin_node_id"] == video and original["ancestor_node_id"] == "gone"
    async with factory() as db:
        await db.delete(await db.get(Canvas, cid))
        await db.commit()
        target = await _dubbed_video_target(db, await db.get(CanvasNode, a["id"]), v["id"], False)
        assert target.id == v["id"]
        assert await storage.get_bytes(target.output["object_key"]) == b"mock mp4"


@pytest.mark.parametrize("error", ["missing", "network", "commit"])
async def test_clone_failure_cleans_all_partial_copies(graph, tmp_path, monkeypatch, error):
    c, base, factory, _, uid = graph
    cid = base.split("/")[-1]
    storage = LocalStorageProvider(
        Settings(storage_local_root=str(tmp_path / "store"), storage_public_base_url="/static/storage")
    )
    monkeypatch.setattr(shares, "get_storage_provider", lambda: storage)
    for n in range(2):
        src = await storage.put_bytes(b"video", object_key=f"canvas/{cid}/{n}.mp4", content_type="video/mp4")
        await _node(c, base, node_type="video", output={"url": src.public_url})
    original = storage.download_to_file

    async def fail_read(key, *args, **kwargs):
        if key.endswith("/1.mp4"):
            if error == "missing":
                return None
            if error == "network":
                raise OSError("lost")
        return await original(key, *args, **kwargs)

    monkeypatch.setattr(storage, "download_to_file", fail_read)
    async with factory() as db:
        user = await db.get(User, uid)
        if error == "commit":
            from sqlalchemy import event

            def reject(session):
                if any(isinstance(obj, Canvas) for obj in session.new):
                    raise RuntimeError("failed clone write")

            event.listen(db.sync_session, "before_flush", lambda session, *_: reject(session))
            with pytest.raises(RuntimeError, match="failed clone write"):
                await shares.clone_canvas_to_personal(cid, user, db)
        else:
            with pytest.raises(HTTPException) as e:
                await shares.clone_canvas_to_personal(cid, user, db)
            assert e.value.status_code == (409 if error == "missing" else 502)
    assert sorted(p.name for p in storage.root.rglob("*") if p.is_file()) == ["0.mp4", "1.mp4"]
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(Canvas).where(Canvas.user_id == uid)) == 1


async def test_template_preflight_and_agent_port_preservation(graph, monkeypatch, tmp_path):
    _, base, factory, _, uid = graph
    cid = base.split("/")[-1]
    storage = LocalStorageProvider(Settings(storage_local_root=str(tmp_path / "store")))
    monkeypatch.setattr(batch_executor, "_refresh_active_node_ids", AsyncMock())
    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock(return_value=True))
    monkeypatch.setattr(canvas_ops, "publish_canvas_event", AsyncMock())
    monkeypatch.setattr(canvas_ops, "is_node_locked", AsyncMock(return_value=False))
    data = {
        "nodes": [
            {"key": "a", "node_type": "image"},
            {"key": "b", "node_type": "image"},
            {"key": "c", "node_type": "video"},
        ],
        "edges": [
            {
                "source": k,
                "target": "c",
                "source_handle": "right",
                "target_handle": "left",
                "edge_meta": {"slot": "first_frame"},
            }
            for k in ("a", "b")
        ],
    }
    async with factory() as db:
        user = await db.get(User, uid)
        for bad in ("first_frame", "nonsense"):
            data["edges"][1]["edge_meta"]["slot"] = bad
            with pytest.raises(HTTPException) as e:
                await library.create_template(library.TemplateCreatePayload(name="test", graph_data=data), user, db)
            assert e.value.status_code == 400
        data["edges"][1]["edge_meta"]["slot"] = "first_frame"
        tpl = WorkflowTemplate(name="old", space_type="personal", user_id=uid, graph_data=data)
        db.add(tpl)
        await db.commit()

        async def apply(template_id):
            deps = AgentDeps(canvas_id=cid, db=db, storage=storage, models=SimpleNamespace(), requester_user_id=uid)
            return await batch_executor.execute_canvas_ops_batch(
                deps=deps, ops=[{"op": "apply_template", "template_id": template_id}]
            )

        result = await apply(tpl.id)
        assert "首帧" in str(result)
        assert not await db.scalar(select(CanvasNode.id).where(CanvasNode.canvas_id == cid))
        data["edges"][1].update(source="a", edge_meta={"slot": "last_frame"})
        valid = await library.create_template(library.TemplateCreatePayload(name="valid", graph_data=data), user, db)
        result = await apply(valid["id"])
        assert result["ok"]
        edges = (await db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == cid))).all()
        assert len(edges) == 2 and all(e.source_handle == "right" and e.target_handle == "left" for e in edges)
        assert {e.edge_meta["slot"] for e in edges} == {"first_frame", "last_frame"}


async def test_delete_rolls_back_everything_if_reconciliation_fails(graph, monkeypatch):
    from app.services import task_cancellation

    c, base, factory, events, _ = graph
    cid = base.split("/")[-1]
    node = (await _node(c, base))["id"]
    other = (await _node(c, base))["id"]
    edge = (
        (await c.post(base + "/edges", json={"source_node_id": other, "target_node_id": node}))
        .raise_for_status()
        .json()
    )
    initial_count = len(events)
    signal = AsyncMock()
    monkeypatch.setattr(canvas_elements, "_safe_set_task_cancelled", signal)
    monkeypatch.setattr(task_cancellation, "sync_cancelled_run", AsyncMock(side_effect=RuntimeError("sync failed")))
    async with factory() as db:
        run = AgentRun(canvas_id=cid, status="completed", goal="test")
        db.add(run)
        await db.flush()
        task = TaskItem(
            canvas_id=cid,
            run_id=run.id,
            target_node_id=node,
            title="x",
            instruction="",
            assigned_agent="image_agent",
            status="ready",
        )
        db.add(task)
        await db.commit()
    with pytest.raises(RuntimeError, match="sync failed"):
        await c.delete(base + "/nodes/" + node)
    async with factory() as db:
        assert (await db.get(TaskItem, task.id)).status == "ready"
        assert await db.get(CanvasNode, node)
        assert await db.get(CanvasEdge, edge["id"])
        assert (await db.get(CanvasEditRevision, cid)).revision == initial_count
    assert len(events) == initial_count
    signal.assert_not_awaited()


async def test_public_team_media_prefetch_keeps_acl_and_batches_queries(graph):
    from sqlalchemy import event

    from app.models.asset import Asset
    from app.services.canvas_clone import public_team_asset_keys

    _, base, factory, _, _ = graph
    cid = base.split("/")[-1]
    keys = [f"users/media/{cid}/{i}.mp4" for i in range(501)]
    async with factory() as db:
        for i, meta in enumerate(
            (
                {},
                {"saved": True, "space_type": "team", "team_id": "allowed"},
                {"saved": True, "space_type": "team", "team_id": "denied"},
                {"saved": True, "space_type": "team", "team_id": "allowed", "deleted_from_library": True},
                {"saved": False, "space_type": "team", "team_id": "allowed"},
            )
        ):
            db.add(
                Asset(
                    media_type="video",
                    storage_provider="local",
                    public_url="/test",
                    object_key=keys[i],
                    canvas_id=cid if i == 0 else None,
                    meta=meta,
                )
            )
        await db.commit()
        statements = []
        engine = db.get_bind()

        def record(_, __, statement, *args):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            assert await public_team_asset_keys(db, cid, "allowed", keys) == set(keys[:2])
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert len(statements) == 3


async def test_public_and_cross_user_copy_publish_only_canvas_fields(graph, monkeypatch, tmp_path):
    c, base, factory, _, _ = graph
    monkeypatch.setattr(
        shares, "get_storage_provider", lambda: LocalStorageProvider(Settings(storage_local_root=str(tmp_path)))
    )
    node = await _node(c, base)
    async with factory() as db:
        canvas = await db.get(Canvas, base.split("/")[-1])
        canvas.settings = {
            "shared_public": True,
            "snap_to_grid": True,
            "active_scope": "hidden",
            "private_marker": "hidden",
            "production_bible": {"color_palette": "暖色", "notes_local": "hidden"},
        }
        item = await db.get(CanvasNode, node["id"])
        item.config = {"prompt": "夜航", "locked": True, "local_draft": "hidden"}
        item.output = {
            "text": "夜色",
            "internal_note": "hidden",
            "versions": [{"version": 1, "text": "夜色", "unpublished": "hidden"}],
        }
        await db.commit()
    public = (await c.get(base + "/shared")).raise_for_status().json()
    own = (await c.post(base + "/clone")).raise_for_status().json()
    assert own["settings"]["private_marker"] == own["nodes"][0]["config"]["local_draft"] == "hidden"
    await _canvas(c)
    copy = (await c.post(base + "/clone")).raise_for_status().json()
    persisted = (await c.get("canvases/" + copy["id"])).raise_for_status().json()
    for view in (public, copy, persisted):
        assert "hidden" not in str(view)
        assert view["settings"]["snap_to_grid"] is True
        assert view["settings"]["production_bible"]["color_palette"] == "暖色"
        assert view["nodes"][0]["config"] == {"prompt": "夜航", "locked": True}
        assert view["nodes"][0]["output"]["versions"][0]["text"] == "夜色"


def test_projection_keeps_timeline_editable_without_forwarding_unknown_nested_fields():
    from app.services.canvas_projection import (
        shared_config,
        shared_edge,
        shared_output,
        shared_settings,
        shared_viewport,
    )

    private = {"unrecognized": "hidden"}
    clip = {
        "clip_id": "shot",
        "node_id": "shot-1",
        "out_sec": 3,
        "transition_in": {"type": "none", **private},
        **private,
    }
    cue = {"id": "c1", "text": "夜色", "anchor_clip_id": "shot", **private}
    spec = {"revision": 3, "video_clips": [clip], "subtitle": {"cues": [cue], **private}, **private}
    config = shared_config(
        {
            "params": {"duration": 3, "reference_images": ["a", private], **private},
            "timeline_spec": spec,
            "is_playlist": True,
            "playlist_clips": [{"source_node_id": "shot-1", **private}],
        }
    )
    assert config["is_playlist"] and config["playlist_clips"] == [{"source_node_id": "shot-1"}]
    assert config["params"] == {"duration": 3, "reference_images": ["a"]}
    assert config["timeline_spec"]["video_clips"][0]["transition_in"] == {"type": "none"}
    assert config["timeline_spec"]["subtitle"]["cues"][0]["anchor_clip_id"] == "shot"
    entry = {"version": 1, "object_key": "file", "timeline_spec": spec, **private}
    output = {"versions": [entry], "active_version": 1, "reasoning": "hidden", "object_key": "main"}
    assert shared_output(output) == {"versions": [{"version": 1}], "active_version": 1}
    clone = shared_output(output, clone=True)
    assert clone["versions"][0]["timeline_spec"] == config["timeline_spec"]
    assert clone["versions"][0]["object_key"] == "file"
    captions = {"subtitle_position": "top", "versions": [{"subtitle_position": "bottom"}]}
    assert shared_output(captions) == shared_output(captions, clone=True) == captions
    cards = shared_settings({"character_cards": [{"name": "阿宁", **private}, "hidden"]})
    assert cards["character_cards"] == [{"name": "阿宁"}]
    assert shared_edge({"slot": "reference", **private}) == {"slot": "reference"}
    assert shared_viewport({"zoom": 1, **private}) == {"zoom": 1}
    assert "hidden" not in str((clone, config)) and "hidden" in str(spec)
    timing = {"text": "夜色", "start_time": 10, "end_time": 100}
    assert shared_output({"subtitle": {"sentences": [{**timing, **private}]}}) == {"subtitle": {"sentences": [timing]}}


async def test_cloned_layer_manifest_remaps_images_and_keeps_ocr_without_private_metadata(graph, tmp_path, monkeypatch):
    c, base, factory, _, _ = graph
    cid = base.split("/")[-1]
    storage = LocalStorageProvider(
        Settings(storage_local_root=str(tmp_path / "assets"), storage_public_base_url="/static/storage")
    )
    monkeypatch.setattr(shares, "get_storage_provider", lambda: storage)
    layer = await storage.put_bytes(b"layer", object_key=f"canvas/{cid}/label.png", content_type="image/png")
    item = await _node(c, base, node_type="image")
    async with factory() as db:
        canvas = await db.get(Canvas, cid)
        canvas.settings = {"shared_public": True}
        node = await db.get(CanvasNode, item["id"])
        text = {"lines": [{"runs": [{"text": "夜色", "private": "hidden"}]}]}
        manifest = [{"name": "文字", "url": layer.public_url, "text_recognition": text}]
        node.output = {"layers_manifest": manifest, "versions": [{"version": 1, "layers_manifest": manifest}]}
        await db.commit()
    await _canvas(c)
    payload = (await c.post(base + "/clone")).raise_for_status().json()
    out = payload["nodes"][0]["output"]
    assert "hidden" not in str(out)
    assert out["layers_manifest"] == out["versions"][0]["layers_manifest"]
    cloned = out["layers_manifest"][0]
    assert cloned["text_recognition"]["lines"][0]["runs"] == [{"text": "夜色"}]
    assert cloned["url"] != layer.public_url
    assert await storage.get_bytes(cloned["url"].split("/static/storage/", 1)[1]) == b"layer"


async def test_public_clone_requires_a_live_share_even_for_owner(graph):
    c, base, *_ = graph
    public = {"X-Lumen-Require-Public": "true"}
    (await c.post(base + "/share")).raise_for_status()
    shared = (await c.get(base + "/shared")).raise_for_status()
    assert shared.headers["cache-control"] == "no-store"
    (await c.delete(base + "/share")).raise_for_status()
    closed = await c.get(base + "/shared")
    assert closed.status_code == 404 and closed.headers["cache-control"] == "no-store"
    assert (await c.post(base + "/clone", headers=public)).status_code == 404
    assert (await c.post(base + "/clone")).status_code == 201
    (await c.post(base + "/share")).raise_for_status()
    assert (await c.post(base + "/clone", headers=public)).status_code == 201


async def test_team_clone_rechecks_membership_after_media_copy(graph, monkeypatch):
    from app.models.team import Team, TeamMember

    c, base, factory, _, owner = graph
    member, _ = await _canvas(c)
    async with factory() as db:
        team = Team(name="Review", owner_id=owner)
        db.add(team)
        await db.flush()
        grant = TeamMember(team_id=team.id, user_id=member, role="member")
        db.add(grant)
        source = await db.get(Canvas, base.split("/")[-1])
        source.space_type, source.team_id = "team", team.id
        await db.commit()

    async def revoke_membership(storage, new_id, authorized, uploaded):
        async with factory() as db:
            await db.delete(await db.get(TeamMember, grant.id))
            await db.commit()
        return {}

    monkeypatch.setattr(shares, "copy_canvas_media", revoke_membership)
    result = await c.post(base + "/clone")
    assert result.status_code == 403
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(Canvas).where(Canvas.user_id == member)) == 1


async def test_batch_delete_receipt_only_identifies_rows_actually_deleted(graph):
    c, base, *_ = graph
    cid = base.split("/")[-1]
    payload = {"action": "delete", "canvas_ids": [cid, str(uuid.uuid4())]}
    deleted = (await c.post("canvases/batch", json=payload)).raise_for_status()
    assert deleted.json() == {"affected": 1, "deleted_ids": [cid]}
    repeated = (await c.post("canvases/batch", json=payload)).raise_for_status()
    assert repeated.json() == {"affected": 0, "deleted_ids": []}


async def test_public_share_closed_during_copy_cleans_up_before_commit(graph, monkeypatch):
    c, base, factory, _, uid = graph
    (await c.post(base + "/share")).raise_for_status()
    clean = AsyncMock()

    async def revoke_while_copying(storage, new_id, authorized, uploaded):
        uploaded.append("test-copy")
        (await c.delete(base + "/share")).raise_for_status()
        return {}

    monkeypatch.setattr(shares, "copy_canvas_media", revoke_while_copying)
    monkeypatch.setattr(shares, "cleanup_orphan_storage_keys", clean)
    result = await c.post(base + "/clone", headers={"X-Lumen-Require-Public": "true"})
    assert result.status_code == 404
    clean.assert_awaited_once()
    assert clean.await_args.args[1] == ["test-copy"]
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(Canvas).where(Canvas.user_id == uid)) == 1
