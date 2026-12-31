"""2D field counterexamples. All media and task receipts are local."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry
from app.agents.deps import AgentDeps
from app.agents.perception import PerceptionBundle
from app.agents.tools import canvas_tools, generation_tools
from app.models import AgentRun, Base, Canvas, CanvasNode, TaskItem
from app.orchestration import agent_runner, generation_review
from app.orchestration.generation_contract import content_key


@pytest.fixture
async def scene(tmp_path, monkeypatch):
    if os.getenv("LUMEN_TEST_POSTGRES") == "1":
        from app.core.config import get_settings

        assert get_settings().app_env == "test" and get_settings().database_url.startswith("postgresql+asyncpg://")
        engine = create_async_engine(get_settings().database_url)
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/review.db")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(agent_runner, "get_session_factory", lambda: factory)
    monkeypatch.setattr(canvas_tools, "_safe_publish", AsyncMock())
    monkeypatch.setattr(generation_review, "_emit_step", AsyncMock(return_value=1))
    monkeypatch.setattr(generation_tools, "emit_step", AsyncMock())
    monkeypatch.setattr(generation_tools, "_drain_steers_suffix", AsyncMock(return_value=""))
    try:
        async with factory() as db:
            canvas = Canvas(title="验收")
            db.add(canvas)
            await db.flush()
            run = AgentRun(canvas_id=canvas.id, goal="只核对，不重做", status="running")
            photo, voice, track, old = nodes = [
                CanvasNode(
                    canvas_id=canvas.id,
                    title=name,
                    node_type=kind,
                    status="done",
                    output={"url": url, "active_version": 2},
                    version=5,
                )
                for name, kind, url in [
                    ("封面", "image", "cover.png"),
                    ("人声", "audio", "voice.wav"),
                    ("伴奏", "audio", "track.wav"),
                    ("旧版", "video", "old.mp4"),
                ]
            ]
            db.add_all([run, *nodes])
            await db.flush()
            voice.output = {**voice.output, "spawned_audio_derived_node_ids": [track.id]}
            tasks = [
                TaskItem(
                    run_id=run.id,
                    canvas_id=canvas.id,
                    target_node_id=n.id,
                    title=n.title,
                    instruction="test",
                    assigned_agent="agent",
                    status="completed",
                    result_payload={"completed_content_key": content_key(n), "output": n.output},
                )
                for n in [photo, voice]
            ]
            tasks[1].result_payload["derived_content_keys"] = {track.id: content_key(track)}
            db.add_all(tasks)
            await db.commit()
            deps = AgentDeps(
                canvas_id=canvas.id,
                db=db,
                run_id=run.id,
                models=SimpleNamespace(),
                storage=None,
                aliases=AliasRegistry(nodes),
                active_generation_task_ids=[t.id for t in tasks],
            )
            yield SimpleNamespace(
                db=db,
                canvas=canvas,
                run=run,
                nodes=nodes,
                photo=photo,
                voice=voice,
                track=track,
                old=old,
                tasks=tasks,
                deps=deps,
            )
    finally:
        await engine.dispose()


async def review(s, statuses):
    from app.agents.result_review import reviewed_targets

    perceive = AsyncMock(return_value=PerceptionBundle(context_block="仅有参考说明", reference_status=statuses))
    result = await generation_review.review_completed_generations(
        db=s.db,
        deps=s.deps,
        run=s.run,
        run_id=s.run.id,
        state={},
        models=s.deps.models,
        storage=None,
        agent_model="test",
        req_uid=None,
        eff_canvas_id=s.canvas.id,
        existing_nodes=s.nodes,
        active_turn_goal=s.run.goal,
        blackboard_str="",
        canvas_settings={},
        merged_char_cards=[],
        queued_steers_now=[],
        steer_anns_now=[],
        steer_comment_ids_now=[],
        steer_txts=[],
        perceive=perceive,
    )
    return result, await reviewed_targets(s.deps, s.tasks), perceive


async def test_mixed_evidence_does_not_certify_the_whole_batch(scene):
    s = scene
    result, seen, _ = await review(s, {s.photo.id: "已附上画面", s.voice.id: "仅有原始文字，未取得听写"})
    assert seen == {s.photo.id}
    assert "仅有原始文字" in result.user_prompt_input and "已完成 v2" in result.user_prompt_input
    assert "已完成 v5" not in result.user_prompt_input
    assert "已审看 3" not in generation_review._emit_step.await_args.kwargs["summary"]


async def test_old_version_and_failed_receipt_cannot_be_reviewed(scene):
    s = scene
    s.photo.output = {**s.photo.output, "active_version": 3, "url": "new.png"}
    s.tasks[1].status = "failed"
    await s.db.commit()
    result, seen, perceive = await review(s, {})
    assert not seen and not result.has_media_context
    assert not perceive.called or not perceive.call_args.kwargs["nodes"]
    assert "已变更" in result.user_prompt_input and "失败" in result.user_prompt_input


async def test_immediate_wait_counts_tasks_not_derived_stems(scene, monkeypatch):
    s = scene
    monkeypatch.setattr(generation_tools, "perceive_media_nodes_for_agent", AsyncMock(return_value=PerceptionBundle()))
    monkeypatch.setattr("app.orchestration.lease._persist_run_state", AsyncMock())
    result = await generation_tools.await_generations(SimpleNamespace(deps=s.deps))
    summary = generation_tools.emit_step.await_args.kwargs["summary"]
    assert "2/2" in summary and "3/2" not in summary
    assert "已完成 v2" in result and "伴奏" in result


async def deliver(s, *nodes):
    return await canvas_tools._execute_ui_action_locked(
        deps=s.deps, kind="present_deliverables", targets=[s.deps.aliases.alias_of(n.id) for n in nodes]
    )


async def test_delivery_separates_no_file_failure_and_reused_asset(scene):
    s = scene
    s.photo.output = {}
    s.voice.status = "failed"
    await s.db.commit()
    await deliver(s, s.photo, s.voice, s.old)
    assert s.deps.client_actions[-1]["node_ids"] == [s.old.id]
    assert len(s.deps.client_actions[-1]["unavailable"]) == 2
    item = s.deps.client_actions[-1]["receipts"][s.old.id]
    assert item["version"] == 2 and item["origin"] == "existing"


async def assign(s):
    from app.agents.comment_review import capture_assignments

    s.canvas.settings = {
        "comments": [
            {"id": cid, "text": "改红色", "node_id": s.photo.id, "resolved": False, "replies": []}
            for cid in ["one", "other"]
        ]
    }
    s.deps.assigned_comment_ids = ["one"]
    s.tasks[0].result_payload = {
        **s.tasks[0].result_payload,
        "assigned_comment_ids": ["one"],
        "comment_source_key": content_key(s.photo),
    }
    await s.db.commit()
    capture_assignments(s.deps, s.canvas.settings["comments"], s.nodes)
    s.photo.output = {"url": "edited.png", "active_version": 3}
    s.tasks[0].result_payload = {
        **s.tasks[0].result_payload,
        "completed_content_key": content_key(s.photo),
        "output": s.photo.output,
    }
    await s.db.commit()


async def reply(s, **kwargs):
    from app.agents.ops.batch_executor import execute_canvas_ops_batch

    return await execute_canvas_ops_batch(
        deps=s.deps,
        ops=[
            {
                "op": "reply_comment",
                "comment_id": "one",
                "resolve": True,
                "text": "已改好",
                "verified": True,
                "verification": "核实花盆改为红色",
                **kwargs,
            }
        ],
    )


@pytest.mark.parametrize(
    "state",
    [
        "success",
        "failed",
        "cancelled",
        "pending",
        "skipped",
        "unseen",
        "stale",
        "new_reply",
        "not_verified",
        "negative",
        "replaced_before_dispatch",
        "wrong_id",
        "direct_close",
        "other_result",
    ],
)
async def test_only_assigned_verified_result_may_close_comment(scene, state, monkeypatch):
    from app.agents.ops import batch_executor
    from app.agents.result_review import record_evidence

    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
    s = scene
    await assign(s)
    extras = {}
    if state in ("failed", "cancelled", "pending"):
        s.tasks[0].status = state
    if state == "skipped":
        s.tasks[0].status = "cancelled"
        s.tasks[0].result_payload = {**s.tasks[0].result_payload, "approval_skipped": True}
    if state != "unseen":
        record_evidence(s.deps, [s.photo], PerceptionBundle(reference_status={s.photo.id: "已附上画面"}))
    if state == "stale":
        s.photo.output = {"url": "v3.png", "active_version": 3}
    if state == "new_reply":
        comment, other = s.canvas.settings["comments"]
        s.canvas.settings = {"comments": [{**comment, "replies": [{"id": "external", "text": "再等等"}]}, other]}
    if state == "not_verified":
        extras["verified"] = False
    if state == "negative":
        extras["verification"] = "未达标，背景也变了"
    if state == "replaced_before_dispatch":
        s.tasks[0].result_payload = {**s.tasks[0].result_payload, "comment_source_key": "replacement"}
    if state == "wrong_id":
        extras["comment_id"] = "other"
    if state == "other_result":
        extras["result_target"] = s.deps.aliases.alias_of(s.old.id)
    if state == "direct_close":
        extras["op"] = "resolve_comment"
        extras["verified"] = False
    await s.db.commit()
    result = await reply(s, **extras)
    await s.db.refresh(s.canvas)
    first, other = s.canvas.settings["comments"]
    assert not other["resolved"] and not other["replies"]
    assert first["resolved"] is (state == "success"), result
    from app.agents.ops.changeset import summarize_changeset

    assert summarize_changeset(s.deps.changeset).get("discussion_updates", 0) == int(state == "new_reply")
    if state == "success":
        assert first["replies"][-1]["text"] == "已改好"
    elif first["replies"] and state != "new_reply":
        assert "已改好" not in first["replies"][-1]["text"]


async def test_rework_limits_dont_block_unrelated_shots(scene):
    from app.agents.rework import check_rework

    s = scene
    req = [(s.photo, "改色")]
    assert await check_rework(s.deps, req, "再来一版") == (True, "")
    assert await check_rework(s.deps, [(s.old, "独立镜头")], "另一个镜头") == (False, "")
    s.tasks[0].status = "failed"
    await s.db.commit()
    assert "停止" in (await check_rework(s.deps, req, "失败就告诉我"))[1]
    s.tasks[0].result_payload = {"submission_uncertain": True}
    await s.db.commit()
    assert "回执" in (await check_rework(s.deps, req, "改色"))[1]
    s.tasks[0].result_payload = {"approval_skipped": True}
    s.tasks[0].status = "cancelled"
    await s.db.commit()
    assert "跳过" in (await check_rework(s.deps, req, "改色"))[1]


async def test_withdrawn_write_access_blocks_both_reply_and_resolution(scene, monkeypatch):
    from app.agents import tool_lease

    s = scene
    await assign(s)
    s.deps.requester_user_id = "reader"
    monkeypatch.setattr(tool_lease, "can_edit_canvas_now", AsyncMock(return_value=False))
    result = await reply(s)
    assert not result["ok"]
    await s.db.refresh(s.canvas)
    assert not s.canvas.settings["comments"][0]["replies"]


@pytest.mark.parametrize("mode", ["ok", "missing", "conflict", "access", "incomplete", "legacy", "duplicate"])
async def test_zip_is_complete_and_pinned_or_explains_why(scene, monkeypatch, mode):
    import io
    import zipfile

    from fastapi import HTTPException

    from app.api.v1 import assets

    s = scene
    s.old.node_type = "text"
    s.old.output = {"text": "台词", **({"url": "original.txt"} if mode != "legacy" else {})}
    await s.db.commit()
    if mode == "duplicate":
        s.voice.output = dict(s.photo.output)
        await s.db.commit()
    items = [s.photo, s.voice, s.old]
    receipts = {n.id: content_key(n) for n in items}
    if mode == "conflict":
        s.voice.output = {**s.voice.output, "active_version": 3}
        await s.db.commit()
    if mode == "incomplete":
        del receipts[s.old.id]
    monkeypatch.setattr(assets, "get_user_team_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(assets, "has_canvas_access", AsyncMock(return_value=mode != "access"))

    async def read(url, *args, **kwargs):
        if mode in ("missing", "legacy") and url == "voice.wav":
            return None, ""
        return url.encode(), ".bin"

    monkeypatch.setattr(assets, "_resolve_url_bytes", read)
    payload = assets.BatchZipRequest(
        node_ids=[n.id for n in items], node_receipts=None if mode == "legacy" else receipts
    )
    user = SimpleNamespace(id="u")
    if mode not in ("ok", "legacy", "duplicate"):
        with pytest.raises(HTTPException) as exc:
            await assets.batch_download_zip(payload, user, s.db)
        assert exc.value.status_code == (400 if mode == "incomplete" else 409)
        return
    response = await assets.batch_download_zip(payload, user, s.db)
    with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
        expected = {b"cover.png", "台词".encode()}
        if mode == "ok":
            expected.add(b"voice.wav")
        assert {archive.read(n) for n in archive.namelist()} == expected
        assert len(archive.namelist()) == (2 if mode == "legacy" else len(items))


async def test_switched_derived_result_is_not_a_new_result(scene):
    from app.agents.delivery import delivery_items

    s = scene
    receipts, missing = await delivery_items(s.deps, [s.track.id])
    assert receipts[s.track.id]["origin"] == "generated" and not missing
    s.track.output = {**s.track.output, "active_version": 3}
    await s.db.commit()
    result, _, perceive = await review(s, {})
    assert s.track not in perceive.call_args.kwargs["nodes"]
    assert "派生结果不可用" in result.user_prompt_input
    receipts, missing = await delivery_items(s.deps, [s.track.id])
    assert not receipts and "版本待核对" in missing[0]


async def test_review_requires_current_file_user_configuration_and_intent(scene):
    from app.agents.execution_scope import current_scope
    from app.agents.result_review import record_evidence, reviewed_targets

    s = scene
    deps = s.deps
    deps.steps = [{"tool": "inspect", "node_ids": [s.photo.id]}]
    for attr, value in [
        ("requester_user_id", "u2"),
        ("agent_model", "model-2"),
        ("latest_user_text", "换台词"),
        ("spatial_annotations", [{"node_id": s.photo.id}]),
    ]:
        assert not await reviewed_targets(deps, s.tasks)
        record_evidence(deps, [s.photo], PerceptionBundle(reference_status={s.photo.id: "已附上画面"}))
        assert await reviewed_targets(deps, s.tasks) == {s.photo.id}
        setattr(deps, attr, value)
    assert not await reviewed_targets(deps, s.tasks)
    record_evidence(deps, [s.photo], PerceptionBundle(reference_status={s.photo.id: "已附上画面"}))
    current_scope(deps).excluded.add(s.voice.id)
    assert not await reviewed_targets(deps, s.tasks)
    result, _, perceive = await review(s, {})
    assert s.voice not in perceive.call_args.kwargs["nodes"]
    assert "已变更" in result.user_prompt_input


async def test_same_url_does_not_reuse_a_different_analysis(scene):
    from app.agents.perception import caption_key
    from app.core.media_versions import activate_version

    node = scene.voice
    settings = SimpleNamespace(default_audio_understanding_model="a")
    models = SimpleNamespace(settings=settings)
    key = caption_key(node, "user", True, models)
    assert caption_key(node, "user", False, models) == key
    assert caption_key(node, "other", True, models) != key
    assert caption_key(node, "user", True, models, "exclude") != key
    settings.default_audio_understanding_model = "b"
    assert caption_key(node, "user", True, models) != key
    settings.default_audio_understanding_model = "a"
    out = node.output
    out.update(media_caption_key=key, media_caption="voice", media_caption_url=out["url"])
    activate_version(out, {"url": out["url"]}, 3, {})
    assert not any(k.startswith("media_caption") for k in out)
    assert caption_key(node, "user", True, models) != key


async def test_active_receipts_are_scoped_and_cost_is_not_a_final_charge(scene):
    from app.agents.result_review import active_rows, batch_summary, cost_note

    s = scene
    run = AgentRun(canvas_id=s.canvas.id, goal="其他", status="running")
    s.db.add(run)
    await s.db.flush()
    s.tasks[1].run_id = run.id
    await s.db.commit()
    s.deps.active_generation_task_ids.extend([s.tasks[0].id, "missing"])
    rows = await active_rows(s.deps)
    assert [t.id for t in rows] == [s.tasks[0].id]
    assert "1/3" in batch_summary(s.deps, rows) and "2 项缺少回执" in batch_summary(s.deps, rows)
    s.deps.cost.has_unpriced = True
    assert "¥0" not in cost_note(s.deps)
    s.deps.cost.generation_cny = 0.005
    assert "¥0.005" in cost_note(s.deps) and "非供应商账单" in cost_note(s.deps)


async def test_stop_repeated_error_and_user_requested_stop_after_local_failure(scene):
    from app.agents.rework import rework_decision, stop_after_local_failure

    s = scene
    for t in s.tasks:
        t.status = "failed"
        t.target_node_id = s.photo.id
        t.error_message = "same reason"
    assert "重复" in rework_decision(s.tasks, [(s.photo, "new")], "改一下")[1]
    s.tasks[-1].error_message = "other"
    assert rework_decision(s.tasks, [(s.photo, "new")], "改一下") == (True, "")
    s.deps.latest_user_text = "取不到就说明"
    ops = [{"op": "extract_video_frame"}]
    stop_after_local_failure(s.deps, ops, {"ok": False})
    assert s.deps.failed_edit_instruction and s.deps.failed_edit_instruction != s.deps.latest_user_text
    assert "停止" in await canvas_tools.canvas_ops(SimpleNamespace(deps=s.deps, tool_call_id="x"), ops)


@pytest.mark.parametrize("state", ["valid", "stale", "access", "absent"])
async def test_download_single_file_uses_receipt_and_authorized_local_bytes(scene, tmp_path, monkeypatch, state):
    from fastapi import HTTPException

    from app.api.v1 import assets
    from app.storage.local import LocalStorageProvider

    storage = LocalStorageProvider(
        SimpleNamespace(storage_local_root=str(tmp_path / "objects"), storage_public_base_url="/static/storage")
    )
    file = await storage.put_bytes(b"landed", object_key="images/cover.png", content_type="image/png")
    monkeypatch.setattr(assets, "get_storage_provider", lambda: storage)
    monkeypatch.setattr(assets, "has_canvas_access", AsyncMock(return_value=state != "access"))
    monkeypatch.setattr(assets, "is_storage_object_key_authorized", AsyncMock(return_value=True))
    s = scene
    s.photo.output = {**s.photo.output, "url": file.public_url}
    receipt = content_key(s.photo)
    if state == "stale":
        s.photo.output = {**s.photo.output, "active_version": 4}
    if state == "absent":
        storage._resolve_safe_path(file.object_key).unlink()
    await s.db.commit()
    call = assets.download_asset_proxy(
        url=None,
        asset_id=None,
        filename="cover.png",
        canvas_id=None,
        node_id=s.photo.id,
        current_user=SimpleNamespace(id="u"),
        db=s.db,
        node_receipt=receipt,
    )
    if state != "valid":
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == (404 if state == "absent" else 409)
        return
    response = await call
    assert b"".join([chunk async for chunk in response.body_iterator]) == b"landed"


@pytest.mark.parametrize("kind", ["edit", "rename", "none", "conflict"])
async def test_delegated_copy_edit_requires_changed_text_on_target(scene, monkeypatch, kind):
    from app.agents import comment_review
    from app.agents.ops import batch_executor

    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
    s = scene
    s.old.node_type = "text"
    s.old.output = {"text": "朝阳"}
    s.deps.assigned_comment_ids = ["one"]
    s.canvas.settings = {"comments": [{"id": "one", "text": "把朝阳改为夕阳", "node_id": s.old.id, "resolved": False}]}
    await s.db.commit()
    comment_review.capture_assignments(s.deps, s.canvas.settings["comments"], s.nodes)
    if kind != "none":
        attrs = {"title": "日落"} if kind == "rename" else {"text": "夕阳"}
        result = await batch_executor.execute_canvas_ops_batch(
            deps=s.deps, ops=[{"op": "update_node", "target": s.deps.aliases.alias_of(s.old.id), **attrs}]
        )
        assert result["ok"], result
    if kind == "conflict":
        s.old.version += 1
        s.old.output = {"text": "新修改"}
        await s.db.commit()
    response = await reply(s, text="已调整用词")
    await s.db.refresh(s.canvas)
    assert s.canvas.settings["comments"][0]["resolved"] is (kind == "edit"), response


def test_final_status_does_not_rewrite_requests_scripts_seconds_or_partial_success():
    from app.orchestration.generation_outcomes import grounded_status

    counts = {"completed": 1, "failed": 1, "skipped": 1, "pending": 1}
    for text in [
        "已生成 1 个短片。另有失败。",
        "已生成 4 秒视频。",
        "还没有全部生成完毕。",
        "台词是“全部已完成”。",
        "请生成 4 条视频",
        "4 个短片，先出一个。",
        "已生成 4 个分轨。",
    ]:
        assert grounded_status(text, counts) == text
    for text in ["已生成 4 个短片。", "4 条视频都已生成。", "全部已完成。"]:
        assert grounded_status(text, counts) == "本轮任务记录为生成成功 1、生成失败 1、已跳过 1、未结束 1。"
        assert grounded_status(text, {}) == text


def test_count_from_single_video_receipt_corrects_trailing_claim_without_changing_duration_or_entity():
    from app.orchestration.generation_outcomes import grounded_status

    text = "固定机位，共 4 秒。\n\n四个短片已经生成完成，你看一下 [纸船横移 · 4秒固定机位] 是否合用。"
    assert (
        grounded_status(text, {"completed": 1})
        == "固定机位，共 4 秒。\n\n本轮任务记录为生成成功 1。\n你看一下 [纸船横移 · 4秒固定机位] 是否合用。"
    )
    assert grounded_status(text, {"completed": 4}) == text


@pytest.mark.parametrize("source", ["voice", "track"])
async def test_local_post_processing_follows_original_and_two_edits_but_rejects_unrelated_output(scene, source):
    from app.agents.comment_review import remember_edits
    from app.agents.delivery import delivery_items
    from app.agents.ops.event_snapshots import _node_snapshot

    s = scene
    n = getattr(s, source)
    for v in [3, 4]:
        before = _node_snapshot(n)
        n.output = {"url": f"processed-{v}.wav", "active_version": v}
        n.version = v
        await s.db.commit()
        change = {"kind": "update_node", "node_id": n.id, "before": before, "before_output": before["output"]}
        remember_edits(SimpleNamespace(deps=s.deps, new_changeset_entries=[change], by_id={n.id: n}))
        s.deps.changeset.append(change)
        items, missing = await delivery_items(s.deps, [n.id])
        assert not missing and items[n.id]["origin"] == "edited"
    n.output = {"url": "external.wav", "active_version": 4}
    await s.db.commit()
    items, missing = await delivery_items(s.deps, [n.id])
    assert not items and "版本" in missing[0]


@pytest.mark.parametrize("mode", ["unrelated", "valid", "replaced", "wrong_version"])
async def test_derived_comment_result_requires_current_origin_and_review(scene, monkeypatch, mode):
    from app.agents.ops import batch_executor
    from app.agents.result_review import record_evidence

    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
    s = scene
    await assign(s)
    # Restore the original. The edit is a separate linked node this time.
    s.photo.output = {"url": "cover.png", "active_version": 2}
    s.old.node_type = "image"
    s.old.output = {
        "url": "edited.png",
        "active_version": 1,
        "origin_node_id": s.photo.id if mode != "unrelated" else s.voice.id,
    }
    if mode == "wrong_version":
        s.old.output = {**s.old.output, "origin_version": 1}
    if mode == "replaced":
        s.photo.output = {"url": "new.png", "active_version": 3}
    await s.db.commit()
    s.tasks[0].target_node_id = s.old.id
    s.tasks[0].result_payload = {**s.tasks[0].result_payload, "completed_content_key": content_key(s.old)}
    await s.db.commit()
    record_evidence(s.deps, [s.old], PerceptionBundle(reference_status={s.old.id: "已附上画面"}))
    result = await reply(s, result_target=s.deps.aliases.alias_of(s.old.id))
    await s.db.refresh(s.canvas)
    assert s.canvas.settings["comments"][0]["resolved"] is (mode == "valid"), result


@pytest.mark.parametrize("change", ["switch", "readonly", "remove", "unchanged", "move", "other_caption"])
async def test_analysis_is_bound_to_original_media_when_another_editor_commits(scene, monkeypatch, change):
    from app.agents import perception

    s = scene
    s.deps.models.resolve_agent_llm = lambda _: (SimpleNamespace(provider_name="test"), "local")
    s.photo.output = {"active_version": 2, "url": "https://example.invalid/cover.png"}
    await s.db.commit()
    original = s.photo.updated_at
    node_id = s.photo.id

    async def analyze(node, **kw):
        if change != "unchanged":
            async with async_sessionmaker(s.db.bind, expire_on_commit=False)() as other:
                current = await other.get(CanvasNode, node_id)
                if change == "remove":
                    await other.delete(current)
                elif change == "move":
                    current.position_x = 312
                elif change == "other_caption":
                    from sqlalchemy import update

                    await other.execute(
                        update(CanvasNode)
                        .where(CanvasNode.id == node_id)
                        .values(
                            output={**current.output, "media_caption": "other-caption"},
                            updated_at=CanvasNode.updated_at,
                        )
                    )
                else:
                    current.version = 3
                    current.output = {"active_version": 3, "url": "edited.png"}
                await other.commit()
        if change != "readonly":
            perception._save_caption_on_node(node, kw["target_url"], "old-caption")
        kw["reference_status"][node.id] = "已取得画面解析"
        return "old-caption", None, change != "readonly", (0, 0)

    monkeypatch.setattr(perception, "_perceive_single_node", analyze)
    bundle = await perception.perceive_media_nodes_for_agent(
        db=s.db,
        nodes=[s.photo],
        models=s.deps.models,
        storage=None,
        question="看一下" if change == "readonly" else None,
    )
    async with async_sessionmaker(s.db.bind, expire_on_commit=False)() as check:
        live = await check.get(CanvasNode, node_id)
        if change == "unchanged":
            assert live.output["media_caption"] == "old-caption"
            assert live.output.get("media_caption_key") and bundle.mutated_nodes == [s.photo]
            assert original.replace(tzinfo=None) == live.updated_at.replace(tzinfo=None)
            return
        if change in ("move", "other_caption"):
            assert not bundle.mutated_nodes
            assert bundle.reference_status[node_id] == "已取得画面解析"
            assert "old-caption" in bundle.context_block
            if change == "move":
                assert live.position_x == 312
            else:
                assert live.output["media_caption"] == "other-caption"
            return
        if change == "remove":
            assert not live
        else:
            assert live.output == {"active_version": 3, "url": "edited.png"}
    assert not bundle.mutated_nodes
    assert "old-caption" not in bundle.context_block
    assert "变更" in bundle.reference_status[node_id]


async def test_same_input_on_new_node_cannot_silently_retry_a_skipped_or_stopped_item(scene):
    from app.agents.rework import check_rework, instruction_key

    s = scene
    last = s.tasks[1]
    last.instruction = "rain"
    last.status = "failed"
    last.result_payload = {"modality": "audio"}
    await s.db.commit()
    assert (await check_rework(s.deps, [(s.track, "rain")], "失败就直接说明"))[1]
    last.status = "cancelled"
    last.result_payload = {
        "modality": "audio",
        "approval_skipped": True,
        "instruction_key": instruction_key("做一条旁白"),
    }
    await s.db.commit()
    assert (await check_rework(s.deps, [(s.track, "rain")], "做一条旁白"))[1]
    assert (await check_rework(s.deps, [(s.voice, "rain")], "不要重新生成"))[1]
    assert (await check_rework(s.deps, [(s.track, "rain")], "重新生成旁白")) == (True, "")
    assert (await check_rework(s.deps, [(s.track, "另一个独立镜头")], "另一个独立镜头")) == (False, "")


async def test_unrelated_edit_failure_does_not_stop_successful_frame_extraction(scene):
    from app.agents.rework import stop_after_local_failure

    s = scene
    s.deps.latest_user_text = "取不到就告诉我"
    ops = [{"op": "extract_video_frame"}, {"op": "add_comment"}]
    stop_after_local_failure(
        s.deps,
        ops,
        {"ok": True, "failed_count": 1, "failed_op_indices": [1], "results_text": "#1 已取帧\n#2 失败: 无批注"},
    )
    assert not s.deps.failed_edit_instruction
    stop_after_local_failure(s.deps, [{"op": " EXTRACT_VIDEO_FRAME "}], {"ok": False})
    assert s.deps.failed_edit_instruction


async def test_failed_empty_and_stale_candidates_never_go_to_review(scene):
    from app.agents.delivery import candidate_targets

    s = scene
    s.photo.output = {}
    s.voice.status = "failed"
    s.old.output = {"active_version": 3, "versions": [{"version": 2, "url": "v2.mp4"}], "url": "v3.mp4"}
    await s.db.commit()
    _, reasons = await candidate_targets(s.deps, [s.photo.id, s.voice.id, s.old.id, "gone"])
    assert len(reasons) == 4


async def test_concurrent_edit_before_delegated_copy_change_is_not_overwritten(scene, monkeypatch):
    from app.agents import comment_review
    from app.agents.ops import batch_executor

    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
    s = scene
    s.old.node_type = "text"
    s.old.output = {"text": "朝阳"}
    s.deps.assigned_comment_ids = ["one"]
    s.canvas.settings = {"comments": [{"id": "one", "text": "改为夕阳", "node_id": s.old.id, "resolved": False}]}
    await s.db.commit()
    comment_review.capture_assignments(s.deps, s.canvas.settings["comments"], s.nodes)
    s.old.output = {"text": "协作者的新稿"}
    await s.db.commit()
    result = await batch_executor.execute_canvas_ops_batch(
        deps=s.deps,
        ops=[
            {"op": "update_node", "target": s.deps.aliases.alias_of(s.old.id), "text": "夕阳"},
            {"op": "resolve_comment", "comment_id": "one"},
        ],
    )
    assert not result["ok"], result
    await s.db.refresh(s.old)
    await s.db.refresh(s.canvas)
    assert s.old.output["text"] == "协作者的新稿" and not s.canvas.settings["comments"][0]["resolved"]


@pytest.mark.parametrize("operation", ["malformed", "closed"])
async def test_already_resolved_discussion_is_not_reopened_or_misreported(scene, monkeypatch, operation):
    from app.agents.ops import batch_executor

    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
    s = scene
    await assign(s)
    comments = [{**c, "resolved": True} for c in s.canvas.settings["comments"]]
    s.canvas.settings = {"comments": comments}
    await s.db.commit()
    if operation == "closed":
        result = await reply(s)
    else:
        result = await batch_executor.execute_canvas_ops_batch(
            deps=s.deps, ops=[{"op": "resolve_comment", "comment_id": "one", "resolved": "false"}]
        )
    await s.db.refresh(s.canvas)
    assert s.canvas.settings["comments"] == comments and not result["ok"]


def test_poll_timeout_is_uncertain_even_if_provider_id_did_not_reach_the_worker():
    from app.orchestration.direct_dispatch import GenerationAttempt
    from app.orchestration.task_executor import _submission_uncertain
    from app.providers.base import VendorPollingTimeoutError

    attempt = GenerationAttempt(started=True)
    timeout = VendorPollingTimeoutError("no response")
    wrapped = RuntimeError("generation failed")
    wrapped.__cause__ = timeout
    for error in (timeout, wrapped, TimeoutError("timeout")):
        assert _submission_uncertain(attempt, error, resume_id=None, terminal=False)
        assert not _submission_uncertain(attempt, error, resume_id="id", terminal=True)
    assert not _submission_uncertain(attempt, ValueError("bad input"), resume_id=None, terminal=False)
    assert not _submission_uncertain(GenerationAttempt(), TimeoutError(), resume_id=None, terminal=False)


@pytest.mark.parametrize(
    "bad",
    [
        {"url": {"url": "x"}},
        {"url": "x", "active_version": -1},
        {"url": "x", "active_version": True},
        {"url": "x", "versions": 3},
    ],
)
async def test_malformed_media_does_not_create_an_unusable_delivery(scene, bad):
    from app.agents.delivery import delivery_items

    s = scene
    s.old.output = bad
    await s.db.commit()
    items, missing = await delivery_items(s.deps, [s.old.id])
    assert not items and len(missing) == 1


@pytest.mark.parametrize("detail", ["video_audio", "keyframes"])
async def test_inspection_cannot_certify_version_switched_while_loading(scene, monkeypatch, detail):
    s = scene
    target = s.voice if detail == "video_audio" else s.old
    target.output = {"url": "https://example.invalid/media", "active_version": 2}
    await s.db.commit()
    s.deps.models.settings = SimpleNamespace()
    s.deps.models.resolve_agent_llm = lambda _: (SimpleNamespace(provider_name="test"), "local")
    monkeypatch.setattr(canvas_tools, "emit_step", AsyncMock())
    monkeypatch.setattr(canvas_tools, "_drain_steers_suffix", AsyncMock(return_value=""))

    async def switch(**kwargs):
        async with async_sessionmaker(s.db.bind, expire_on_commit=False)() as other:
            current = await other.get(CanvasNode, target.id)
            current.version += 1
            current.output = {"url": "changed", "active_version": 3}
            await other.commit()
        if detail == "keyframes":
            kwargs["evidence"][target.id] = "已取得画面解析"
            return "stale-result"
        kwargs["reference_status"][target.id] = "已取得音频解析"
        return "stale-result", None, False, (0, 0)

    monkeypatch.setattr(canvas_tools, "build_video_keyframes_sheet", AsyncMock(return_value=None))
    monkeypatch.setattr(canvas_tools, "_run_native_video_audio_review", switch)
    monkeypatch.setattr(canvas_tools, "load_node_media", AsyncMock(return_value=None))
    monkeypatch.setattr(canvas_tools, "probe_audio_signal", lambda *_: SimpleNamespace(stop=False, notice=""))
    monkeypatch.setattr(canvas_tools, "_run_video_audio_asr_extract", AsyncMock(return_value=""))
    monkeypatch.setattr(canvas_tools, "_perceive_single_node", lambda node, **kwargs: switch(**kwargs))
    result = await canvas_tools.inspect(
        SimpleNamespace(deps=s.deps, tool_call_id="inspect"),
        targets=[s.deps.aliases.alias_of(target.id)],
        detail=detail,
    )
    assert "变更" in str(result) and "stale-result" not in str(result)
    assert "变更" in s.deps.result_evidence[target.id]["status"]


async def test_mixed_tasks_are_not_all_videos_and_local_cuts_are_not_generation(scene):
    from app.orchestration.generation_outcomes import generation_summary, grounded_status

    s = scene
    s.tasks[0].assigned_agent = "video_agent"
    s.tasks[1].result_payload = {**s.tasks[1].result_payload, "modality": "audio"}
    await s.db.commit()
    ids: set[str] = set()
    totals, completed = await generation_summary(s.db, s.run.id, completed_ids=ids)
    assert ids == {t.id for t in s.tasks}
    assert totals == {"completed": 2} and completed == {"video": 1, "audio": 1}
    assert "视频 1 项" in grounded_status("已生成两个短片。", totals, completed)
    for text in ["已完成 4 个短片。", "已生成 2 项生成任务。", "已生成 1 个短片。"]:
        assert grounded_status(text, totals, completed) == text
    assert grounded_status("已生成两个短片。", totals, {"unknown": 2}) == "已生成两个短片。"


async def test_rework_does_not_mask_an_inflight_task_or_merge_independent_failure_counts(scene):
    from app.agents.rework import rework_decision

    s = scene
    previous, other = s.tasks
    request = [(s.photo, "dawn")]
    for task in s.tasks:
        task.instruction = "dawn"
        task.status = "failed"
        task.error_message = "invalid parameter"
        task.result_payload = {"modality": "image"}
    assert rework_decision(s.tasks, request, "请再次生成") == (True, "")
    previous.status = "running"
    assert "在途" in rework_decision(s.tasks, request, "再生成")[1]
    previous.status = "completed"
    assert "停止" in rework_decision([previous], request, "不要重新生成")[1]
    assert rework_decision([previous], request, "重新生成一个不同的版本") == (True, "")


@pytest.mark.parametrize("switched", [False, True])
async def test_live_steer_binds_the_selected_candidate_before_tools_resume(scene, switched):
    from app.agents.tools.common import _drain_steers_suffix
    from app.core.media_receipt import preview_checksum

    n = scene.photo
    choice = {
        "node_id": n.id,
        "slot": "B",
        "version": 2,
        "evaluation_version": 1,
        "confirm_only": True,
        "preview_checksum": preview_checksum(n),
        "content": content_key(n),
    }
    scene.run.state = {
        "queued_steers": [
            {"content": "我选定方案 B", "selected_node_ids": [n.id], "turn_binding": {"candidate": choice}}
        ]
    }
    if switched:
        n.output = {**n.output, "active_version": 3}
    await scene.db.commit()
    await _drain_steers_suffix(scene.deps)
    _, scope = scene.deps.execution_scope
    assert scope.read_only
    assert bool(scope.clarify) == switched
    assert (n.id in scope.excluded) == switched
    assert scope.versions[n.id][0] == (3 if switched else 2)


@pytest.mark.parametrize("neighbor", ["locked", "movable", "clear", "boxed", "editing", "planning", "leased"])
async def test_derived_layout_preserves_previous_groups(scene, monkeypatch, neighbor):
    from app.agents.ops import batch_executor
    from app.agents.ops.changeset import summarize_changeset
    from app.agents.ops.spatial import _boxes_overlap_tuples, _node_box

    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
    s = scene
    a, b, g, h = s.nodes
    a.output = {"active_version": 1, "versions": [{"version": 1, "url": "cover.png"}]}
    g.config = {"is_group": True, "member_node_ids": [a.id, b.id]}
    if neighbor == "editing":
        s.deps.active_node_ids.add(g.id)
    if neighbor == "planning":
        g.status = "planning"
    if neighbor == "leased":
        monkeypatch.setattr("app.core.redis.is_nodes_locked_batch", AsyncMock(return_value={g.id}))
    h.config = {"is_group": True, "locked": neighbor != "movable", "member_node_ids": []}
    for n, box in zip(
        s.nodes,
        [
            (100, 160, 280, 250),
            (445, 170, 280, 250),
            (76, 116, 673, 328),
            (25, 2500 if neighbor == "clear" else 450, 1650, 300),
        ],
        strict=True,
    ):
        n.position_x, n.position_y, n.width, n.height = box

    if neighbor == "boxed":
        for x, y, w, height in [(749, 100, 800, 350), (-600, 100, 676, 350), (-600, -300, 2150, 416)]:
            s.db.add(
                CanvasNode(
                    canvas_id=s.canvas.id,
                    node_type="text",
                    title="墙",
                    position_x=x,
                    position_y=y,
                    width=w,
                    height=height,
                    config={"locked": True},
                )
            )
    await s.db.commit()
    before = [_node_box(n) for n in [a, b, h]]
    result = await batch_executor.execute_canvas_ops_batch(
        deps=s.deps,
        ops=[
            {
                "op": "split_version",
                "target": s.deps.aliases.alias_of(a.id),
                "version": 1,
                "title": title,
                "placement": "right_of",
            }
            for title in ["一", "二"]
        ],
    )
    assert result["ok"], result
    assert before == [_node_box(n) for n in [a, b, h]]
    assert len(result["node_ids"]) == 2
    obstacles = list(before)
    for nid in result["node_ids"]:
        card = await s.db.get(CanvasNode, nid)
        assert not _boxes_overlap_tuples(*_node_box(card), obstacles, pad=0)
        obstacles.append(_node_box(card))
        if neighbor in ("boxed", "editing", "planning", "leased"):
            assert nid not in g.config["member_node_ids"]
        else:
            assert nid in g.config["member_node_ids"]
    assert not _boxes_overlap_tuples(*_node_box(g), [_node_box(h)], pad=0)
    summary = summarize_changeset(s.deps.changeset)
    assert summary["created"] == 2 and not summary["moved"]
    assert set(result["node_ids"]).issubset(summary["changed_node_ids"])
    if neighbor in ("boxed", "editing", "planning", "leased"):
        assert "组外" in result["results_text"] and summary["outside_group"] == 2
        assert summary["grouped"] == 0


@pytest.mark.parametrize("together", [True, False])
async def test_changing_discussion_preserves_reply_and_reports_review(scene, monkeypatch, together):
    from app.agents.ops import batch_executor
    from app.agents.ops.changeset import summarize_changeset

    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
    s = scene
    await assign(s)
    comment, other = s.canvas.settings["comments"]
    s.canvas.settings = {"comments": [{**comment, "replies": [{"id": "extra", "text": "等一下"}]}, other]}
    await s.db.commit()
    ops = [{"op": "reply_comment", "comment_id": "one", "text": "正在检查"}]
    close = {"op": "resolve_comment", "comment_id": "one"}
    await batch_executor.execute_canvas_ops_batch(deps=s.deps, ops=[*ops, close] if together else ops)
    if not together:
        await batch_executor.execute_canvas_ops_batch(deps=s.deps, ops=[close])
    await s.db.refresh(s.canvas)
    first, second = s.canvas.settings["comments"]
    assert not first["resolved"] and len(first["replies"]) == 2 and second == other
    summary = summarize_changeset(s.deps.changeset)
    assert summary["discussion_updates"] == 1 and summary["total"] == 1


@pytest.mark.parametrize("protected", ["busy", "shared"])
async def test_scoped_layout_does_not_push_neighbours_or_busy_members(scene, monkeypatch, protected):
    from app.agents.ops import batch_executor
    from app.agents.ops.spatial import _node_box

    monkeypatch.setattr(batch_executor, "_safe_publish", AsyncMock())
    s = scene
    a, b, g, h = s.nodes
    g.config = {"is_group": True, "member_node_ids": [a.id, b.id]}
    if protected == "busy":
        b.status = "generating"
    else:
        h.config = {"is_group": True, "member_node_ids": [b.id]}
    for n, box in zip(
        s.nodes, [(290, 80, 270, 250), (670, 90, 270, 250), (0, 0, 970, 380), (10, 5, 120, 150)], strict=True
    ):
        n.position_x, n.position_y, n.width, n.height = box
    await s.db.commit()
    before = [_node_box(n) for n in [a, b, h]]
    result = await batch_executor.execute_canvas_ops_batch(
        deps=s.deps, ops=[{"op": "auto_layout", "mode": "grid", "group": s.deps.aliases.alias_of(g.id)}]
    )
    assert result["ok"], result
    assert _node_box(a) != before[0]
    assert [_node_box(b), _node_box(h)] == before[1:]
    assert not {b.id, h.id} & {e.get("node_id") for e in s.deps.changeset}


def test_this_turn_changes_omit_unfinished_requests_and_deleted_nodes():
    from app.agents.ops.changeset import summarize_changeset

    summary = summarize_changeset(
        [
            {"kind": "generate", "node_id": "pending"},
            {"kind": "generate", "node_id": "skipped", "completed": False},
            {"kind": "generate", "node_id": "done", "completed": True},
            {"kind": "create_node", "node_id": "deleted"},
            {"kind": "delete_node", "node_id": "deleted"},
            {"kind": "layout", "before_positions": [{"node_id": "moved"}, {"node_id": "still", "unchanged": True}]},
        ]
    )
    assert summary["generated"] == 3 and summary["changed_node_ids"] == ["done", "moved"]


def test_new_groups_reserve_padding_as_a_unit_and_leave_originals_untouched():
    from app.agents.ops.insertion import place_new_block, reserve_derived_space
    from app.agents.ops.spatial import _boxes_overlap_tuples, _find_non_overlapping_pos, _node_box

    def node(nid, x, y, width, height, **config):
        return CanvasNode(
            id=nid, node_type="image", position_x=x, position_y=y, width=width, height=height, config=config
        )

    obstacle = node("old", 0, 0, 360, 300)
    frame = node("frame", -30, -20, 700, 350, is_group=True, member_node_ids=["a", "b"])
    a = node("a", 0, 30, 240, 250)
    b = node("b", 380, 30, 240, 250)
    place_new_block([frame, a, b], [frame, a, b, obstacle])
    assert _node_box(obstacle) == (0, 0, 360, 300)
    assert not _boxes_overlap_tuples(*_node_box(frame), [_node_box(obstacle)])
    assert b.position_x - a.position_x == 380 and b.position_y == a.position_y
    assert a.position_x - frame.position_x == 30 and a.position_y - frame.position_y == 50
    card = node("new", a.position_x, a.position_y, 220, 200)
    before = _node_box(frame)
    assert reserve_derived_space(frame, card, [a, b, frame, card, obstacle], allow_join=False) is None
    assert not _boxes_overlap_tuples(*_node_box(card), [before, _node_box(obstacle)])
    assert _node_box(frame) == before
    wall = node("wall", -50000, -50000, 100000, 100000)
    pos = _find_non_overlapping_pos(0, 0, [wall])
    assert not _boxes_overlap_tuples(*pos, 280, 260, [_node_box(wall)])
