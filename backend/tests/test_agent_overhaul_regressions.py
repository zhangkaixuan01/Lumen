"""Cross-pillar regression tests for the full-stack Agent review overhaul."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from pydantic_ai import BinaryContent
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.character_cards import match_character_cards_in_prompt, sanitize_production_bible
from app.agents.context import _offload_quantum_inline_images, _split_by_keep_recent_tokens
from app.agents.ops.connection_validator import validate_agent_connection
from app.core.events import CanvasEvent
from app.models import AgentRun, Base, Canvas, CanvasNode, TaskItem, Thread, User
from app.orchestration.lease import _merge_changesets
from app.orchestration.stream_throttler import (
    DeltaStreamThrottler,
    _extract_thinking_delta_text,
    _extract_thinking_part_text,
)
from app.services.image_studio import process_image_studio_sync


def test_deepseek_responses_thinking_delta_and_retry_rollback() -> None:
    """P0-6 & P1-9: Extract raw_content from PydanticAI ThinkingPart/Delta and roll back on retry."""
    part = ThinkingPart(content="", provider_details={"raw_content": ["第一步分析镜头"]})
    assert _extract_thinking_part_text(part) == "第一步分析镜头"

    delta_fn = lambda prev: {"raw_content": [*(prev or {}).get("raw_content", []), "，第二步构图"]}  # noqa: E731
    delta = ThinkingPartDelta(content_delta=None, provider_details=delta_fn)
    assert _extract_thinking_delta_text(delta) == "，第二步构图"

    # EventType includes new protocol literals
    ev = CanvasEvent(
        type="reception.message.reset_step",
        canvas_id="cvs_1",
        run_id="run_1",
        thread_id="thr_1",
        data={"text_len": 0, "thinking_len": 0},
    )
    assert ev.type == "reception.message.reset_step"
    ev2 = CanvasEvent(
        type="run.steer.consumed",
        canvas_id="cvs_1",
        run_id="run_1",
        thread_id="thr_1",
        data={"message_ids": ["msg_1"]},
    )
    assert ev2.type == "run.steer.consumed"


def test_character_matching_and_production_bible_expansion() -> None:
    """P0 Character consistency: 2-char CJK bare hit, longest-prefix mask, rich ProductionBible."""
    cards = [
        {"id": "c_daughter", "name": "林晚", "description": "黑发少女"},
        {"id": "c_father", "name": "林晚父亲", "description": "中年男子"},
        {"id": "c_generic", "name": "主角", "description": "通用词不应裸命中"},
    ]
    # 1. `@林晚父亲` must NOT also match `林晚`
    hits_father = match_character_cards_in_prompt("@林晚父亲独自坐在书房窗前", cards)
    assert [c["id"] for c in hits_father] == ["c_father"]

    # 2. Bare 2-char CJK name `林晚` matches cleanly even without `@`
    hits_bare = match_character_cards_in_prompt("雨夜街头，林晚撑伞回眸", cards)
    assert [c["id"] for c in hits_bare] == ["c_daughter"]

    # 3. Generic 2-char word `主角` does not false-trigger without `@`
    hits_gen = match_character_cards_in_prompt("主角走过霓虹长街", cards)
    assert hits_gen == []

    # 4. ProductionBible preserves synonyms & director fields
    bible = sanitize_production_bible(
        {
            "aspect_ratio": "9:16",
            "style": "王家卫胶片霓虹",
            "lighting": "冷青与暖琥珀高反差",
            "camera_language": "低机位推镜",
            "negative_prompt": "禁止3D塑料感",
        }
    )
    assert bible is not None
    assert bible["default_ratio"] == "9:16"
    assert bible["visual_style"] == "王家卫胶片霓虹"
    assert bible["negative_constraints"] == "禁止3D塑料感"
    assert bible["lighting"] == "冷青与暖琥珀高反差"
    assert bible["camera_language"] == "低机位推镜"


def test_context_split_alignment_and_tool_return_image_offload() -> None:
    """P0 Context compaction alignment + PydanticAI sibling UserPromptPart image offload."""
    msgs = [
        SimpleNamespace(sender_role="user", content="第1轮" * 1000, metadata_json={}, attachments=[]),
        SimpleNamespace(sender_role="assistant", content="第1轮回复" * 1000, metadata_json={}, attachments=[]),
        SimpleNamespace(sender_role="user", content="第2轮" * 1000, metadata_json={}, attachments=[]),
        SimpleNamespace(sender_role="assistant", content="第2轮回复" * 1000, metadata_json={}, attachments=[]),
        SimpleNamespace(sender_role="user", content="第3轮", metadata_json={}, attachments=[]),
        SimpleNamespace(sender_role="assistant", content="第3轮回复", metadata_json={}, attachments=[]),
    ]
    to_compact, kept = _split_by_keep_recent_tokens(msgs, keep_tokens=2000)
    assert kept and kept[0].sender_role == "user"
    assert to_compact and to_compact[-1].sender_role == "assistant"

    # Build 10 inline images inside ToolReturn-sibling UserPromptParts (PydanticAI layout)
    fake_img = BinaryContent(data=b"\xff\xd8\xff\xe0" + b"0" * 5000, media_type="image/jpeg")
    history: list[Any] = [
        ModelRequest(parts=[UserPromptPart(content="初始请求")]),
    ]
    for i in range(10):
        history.append(
            ModelResponse(parts=[ToolCallPart(tool_name="inspect", args={}, tool_call_id=f"tc_{i}")])
        )
        history.append(
            ModelRequest(
                parts=[
                    ToolReturnPart(tool_name="inspect", content=f"ok_{i}", tool_call_id=f"tc_{i}"),
                    UserPromptPart(content=[f"节点图像 {i}", fake_img]),
                ]
            )
        )
    pruned = _offload_quantum_inline_images(history)
    remaining_imgs = sum(
        1
        for m in pruned
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, UserPromptPart) and isinstance(p.content, list)
        for sub in p.content
        if isinstance(sub, BinaryContent)
    )
    assert remaining_imgs <= 6


def test_connection_validator_and_crop_pct_normalization() -> None:
    """P0 BUG-T1 & BUG-B1: Seedance mutual exclusion, cycle guard, and 0..1 crop_pct."""
    n_img1 = SimpleNamespace(id="n_img1", node_type="image", title="首帧", config={})
    n_img2 = SimpleNamespace(id="n_img2", node_type="image", title="新首帧", config={})
    n_aud = SimpleNamespace(id="n_aud", node_type="audio", title="配音", config={"params": {"purpose": "voice"}})
    n_vid = SimpleNamespace(
        id="n_vid", node_type="video", title="镜头1", config={"params": {"video_mode": "first_last"}}
    )
    n_txt = SimpleNamespace(
        id="n_txt", node_type="text", title="分析", config={"model": "deepseek:deepseek-v4-pro"}
    )
    all_nodes = [n_img1, n_img2, n_aud, n_vid, n_txt]
    e1 = SimpleNamespace(
        id="e1",
        source_node_id="n_img1",
        target_node_id="n_vid",
        edge_meta={"slot": "first_frame"},
    )

    # 1. Duplicate first_frame replaces old edge
    res_rep = validate_agent_connection(
        source=n_img2, target=n_vid, requested_slot="first_frame", all_nodes=all_nodes, all_edges=[e1]
    )
    assert res_rep.ok and res_rep.replace_edge_ids == ["e1"]

    # 2. Seedance first_last + audio_drive rejected with actionable error
    res_conflict = validate_agent_connection(
        source=n_aud, target=n_vid, requested_slot="audio_drive", all_nodes=all_nodes, all_edges=[e1]
    )
    assert not res_conflict.ok and ("互斥" in res_conflict.reason or "冲突" in res_conflict.reason)

    # 3. Multimodal edge into deepseek-v4-pro Text node triggers vision model upgrade
    res_up = validate_agent_connection(
        source=n_img1, target=n_txt, requested_slot=None, all_nodes=all_nodes, all_edges=[]
    )
    assert res_up.ok and res_up.upgrade_target_model == "volcengine:doubao-seed-2-1-pro-260915"

    # 4. crop_pct with 0..1 normalized coords crops 80%x80% (not 1%x1%)
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), (20, 40, 60)).save(buf, format="PNG")
    out_list = process_image_studio_sync(
        buf.getvalue(),
        mode="crop",
        crop_pct={"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8},
    )
    assert len(out_list) == 1
    out_bytes, w, h, _mime = out_list[0]
    assert out_bytes and w == 160 and h == 80


def test_idempotent_changeset_merge() -> None:
    """P0-4: _merge_changesets preserves DB task_executor updates and honors removed task IDs."""
    db_cs = [
        {
            "entry_id": "e_gen1",
            "kind": "generate",
            "task_id": "tsk_1",
            "node_id": "nod_1",
            "after_version": 2,
            "after_updated_at": "2026-12-08T15:00:00Z",
            "spawned_subtitle_node_id": "nod_sub1",
        },
        {
            "entry_id": "e_gen2",
            "kind": "generate",
            "task_id": "tsk_cancelled",
            "node_id": "nod_2",
            "after_version": 1,
        },
    ]
    mem_cs = [
        {
            "entry_id": "e_gen1",
            "kind": "generate",
            "task_id": "tsk_1",
            "node_id": "nod_1",
            "after_version": 1,
        }
    ]
    merged = _merge_changesets(db_cs, mem_cs, removed_task_ids={"tsk_cancelled"})
    assert len(merged) == 1
    assert merged[0]["after_version"] == 2
    assert merged[0]["spawned_subtitle_node_id"] == "nod_sub1"


@pytest.mark.asyncio
async def test_recovery_preserves_completed_fire_and_forget_and_heals_done_deadlock(
    tmp_path, monkeypatch
) -> None:
    """P0-1 & P0-2: Recovery heals done-node running TaskItem deadlock & preserves Rule-8 completed run ready tasks."""
    import app.orchestration.agent_runner as _ar
    import app.orchestration.recovery as _rec

    db_file = tmp_path / "rec_overhaul.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    monkeypatch.setattr(_ar, "get_session_factory", lambda: factory)

    async def _no_lock(*args: Any, **kwargs: Any) -> bool:
        return False

    async def _not_cancelled(*args: Any, **kwargs: Any) -> bool:
        return False

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    class _FakeRedis:
        async def exists(self, key: str) -> int:
            return 1  # pretend ARQ job is already queued

    monkeypatch.setattr(_rec, "_check_node_locked_fail_closed", _no_lock)
    monkeypatch.setattr(_rec, "_safe_publish", _noop)
    monkeypatch.setattr(_rec, "get_redis", lambda: _FakeRedis())
    monkeypatch.setattr(_ar, "is_run_cancelled", _not_cancelled)
    monkeypatch.setattr(_rec, "_try_wake_run_if_ready", _noop)

    old_ts = datetime.now(UTC) - timedelta(minutes=5)
    try:
        async with factory() as db:
            u = User(id="u_rec", username="u_rec", nickname="u_rec", password_hash="x")
            c = Canvas(id="c_rec", user_id="u_rec", title="rec")
            t = Thread(id="th_rec", canvas_id="c_rec", title="主对话")
            # Scenario A: Completed Rule-#8 run with queued ready task older than 60s
            run_done = AgentRun(
                id="run_rule8",
                canvas_id="c_rec",
                thread_id="th_rec",
                status="completed",
                goal="gen",
                created_at=old_ts,
                updated_at=old_ts,
            )
            nd_q = CanvasNode(
                id="nd_q", canvas_id="c_rec", node_type="video", title="视频", status="queued"
            )
            tsk_q = TaskItem(
                id="tsk_q",
                run_id="run_rule8",
                canvas_id="c_rec",
                target_node_id="nd_q",
                title="生成视频",
                instruction="生成一段视频",
                assigned_agent="video_agent",
                status="ready",
                created_at=old_ts,
                updated_at=old_ts,
            )
            # Scenario B: waiting_generation run whose node finished ("done") before crash while TaskItem stuck "running"
            run_wg = AgentRun(
                id="run_wg",
                canvas_id="c_rec",
                thread_id="th_rec",
                status="waiting_generation",
                goal="gen2",
                created_at=old_ts,
                updated_at=old_ts,
            )
            nd_done = CanvasNode(
                id="nd_done",
                canvas_id="c_rec",
                node_type="image",
                title="主图",
                status="done",
                updated_at=datetime.now(UTC) - timedelta(minutes=2),
            )
            tsk_stuck = TaskItem(
                id="tsk_stuck",
                run_id="run_wg",
                canvas_id="c_rec",
                target_node_id="nd_done",
                title="生图",
                instruction="生成一张主图",
                assigned_agent="image_agent",
                status="running",
                created_at=old_ts,
                updated_at=old_ts,
            )
            db.add_all([u, c, t, run_done, nd_q, tsk_q, run_wg, nd_done, tsk_stuck])
            await db.commit()

        await _rec.recover_orphaned_work()

        async with factory() as db:
            q_after = await db.get(TaskItem, "tsk_q")
            stuck_after = await db.get(TaskItem, "tsk_stuck")
            assert q_after is not None and q_after.status == "ready"
            assert stuck_after is not None and stuck_after.status == "completed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_merge_production_bible_and_team_character_isolation(tmp_path: Any) -> None:
    """Review P0 #1 & P2 #12: Project ProductionBible merges with canvas overrides; team cards never leak personal nodes."""
    from app.agents.character_cards import (
        merge_production_bible,
        resolve_character_card_live_urls,
    )
    from app.models.folder import CanvasFolder

    merged = merge_production_bible(
        {
            "default_ratio": "16:9",
            "visual_style": "复古胶片霓虹",
            "negative_constraints": "禁止水彩",
            "audio_pacing": "低频氛围电子",
        },
        {
            "default_ratio": "9:16",
            "visual_style": "",
        },
    )
    assert merged is not None
    assert merged["default_ratio"] == "9:16"
    assert merged["visual_style"] == "复古胶片霓虹"
    assert merged["negative_constraints"] == "禁止水彩"
    assert merged["audio_pacing"] == "低频氛围电子"

    db_file = tmp_path / "team_card_iso.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            u = User(id="u_iso", username="u_iso", nickname="u_iso", password_hash="x")
            fld = CanvasFolder(id="fld_team", user_id="u_iso", name="TeamProject", space_type="team")
            c_team_1 = Canvas(
                id="c_team_1", user_id="u_iso", folder_id="fld_team", space_type="team", title="Ep1"
            )
            c_team_2 = Canvas(
                id="c_team_2", user_id="u_iso", folder_id="fld_team", space_type="team", title="Ep2"
            )
            c_personal = Canvas(
                id="c_priv", user_id="u_iso", folder_id=None, space_type="personal", title="Private"
            )
            nd_team_sib = CanvasNode(
                id="nd_team_sib",
                canvas_id="c_team_2",
                node_type="image",
                title="共享角色图",
                status="done",
                output={"url": "https://cdn.example.com/team_char.png"},
            )
            nd_priv = CanvasNode(
                id="nd_priv",
                canvas_id="c_priv",
                node_type="image",
                title="私密个人图",
                status="done",
                output={"url": "https://cdn.example.com/private_secret.png"},
            )
            db.add_all([u, fld, c_team_1, c_team_2, c_personal, nd_team_sib, nd_priv])
            await db.commit()

            urls = await resolve_character_card_live_urls(
                db,
                "c_team_1",
                {"name": "林晚", "source_node_ids": ["nd_team_sib", "nd_priv"]},
            )
            assert urls == ["https://cdn.example.com/team_char.png"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_private_cloud_object_key_extraction_and_bounded_get_bytes(tmp_path: Any) -> None:
    """Review P0 #2 & P2 #13: Endpoint stripping must preserve leading t/s/h; get_bytes enforces max_bytes."""
    from app.agents.perception import _extract_storage_object_key, load_node_media
    from app.storage.base import StorageObjectTooLargeError, StorageProvider
    from app.storage.local import LocalStorageProvider

    class _DummyCloudStorage(StorageProvider):
        name = "tos"

        def __init__(self, endpoint: str, bucket: str) -> None:
            self.endpoint = endpoint
            self.bucket = bucket
            self.region = ""
            self.cdn_domain = ""

        async def put_bytes(self, data: bytes, *, object_key: str, content_type: str = "application/octet-stream"):
            raise NotImplementedError

        async def delete(self, object_key: str) -> None:
            raise NotImplementedError

        def get_public_url(self, object_key: str) -> str:
            return f"https://{self.bucket}.{self.endpoint.removeprefix('https://')}/{object_key}"

    tos_store = _DummyCloudStorage("https://tos-cn-beijing.volces.com", "my-bucket")
    assert (
        _extract_storage_object_key(
            {}, "https://my-bucket.tos-cn-beijing.volces.com/canvas/a/img.png", tos_store
        )
        == "canvas/a/img.png"
    )
    s3_store = _DummyCloudStorage("https://s3.amazonaws.com", "my-bucket")
    assert (
        _extract_storage_object_key(
            {}, "https://my-bucket.s3.amazonaws.com/uploads/test.jpg?sig=1", s3_store
        )
        == "uploads/test.jpg"
    )
    oss_store = _DummyCloudStorage("https://hangzhou.aliyuncs.com", "my-bucket")
    assert (
        _extract_storage_object_key(
            {}, "https://my-bucket.hangzhou.aliyuncs.com/dir/pic.webp", oss_store
        )
        == "dir/pic.webp"
    )

    local_store = LocalStorageProvider(
        SimpleNamespace(storage_local_root=str(tmp_path), storage_public_base_url="http://127.0.0.1:8000/uploads")
    )
    stored = await local_store.put_bytes(b"0123456789ABCDEF", object_key="media/big.bin")
    assert await local_store.get_bytes(stored.object_key, max_bytes=32) == b"0123456789ABCDEF"
    with pytest.raises(StorageObjectTooLargeError) as exc_info:
        await local_store.get_bytes(stored.object_key, max_bytes=8)
    assert exc_info.value.actual_size == 16

    class _OversizedCloudStorage(_DummyCloudStorage):
        async def get_bytes(self, object_key: str, *, max_bytes: int | None = None) -> bytes | None:
            if max_bytes is not None and 10_000_000 > max_bytes:
                raise StorageObjectTooLargeError("too large", actual_size=10_000_000)
            return b"\x89PNG"

    big_cloud = _OversizedCloudStorage("https://tos-cn-beijing.volces.com", "my-bucket")
    nd = CanvasNode(
        id="nd_big",
        canvas_id="c1",
        node_type="image",
        title="大图",
        output={"url": "https://my-bucket.tos-cn-beijing.volces.com/canvas/c1/big.png", "object_key": "canvas/c1/big.png"},
    )
    loaded = await load_node_media(
        nd,
        big_cloud,
        max_inline_bytes=1024,
        preauthorized_keys={"canvas/c1/big.png"},
    )
    assert loaded is not None
    assert loaded.data is None
    assert loaded.size == 10_000_000


def test_image_studio_prompt_ratio_aliases_and_zero_relight() -> None:
    """Review P0 #3, P1 #5, P2 #11: Top-level ratio without params, angle/lighting/region_norm aliases, 0.0 light coords."""
    from app.agents.ops.batch_executor import _build_image_studio_prompt_spec
    from app.services.image_studio import _apply_2d_relight_sync

    target = CanvasNode(
        id="nd_src",
        canvas_id="c1",
        node_type="image",
        title="主角海报",
        config={"prompt": "赛博少女", "params": {"ratio": "16:9"}},
        output={"ratio": "16:9"},
    )

    # 1. Explicit top-level `ratio` must NOT be discarded when `params` is absent
    title_ma, prompt_ma, params_ma = _build_image_studio_prompt_spec(
        "multi_angle", target, {"op": "multi_angle", "angle": "背面俯拍 120°", "ratio": "9:16"}
    )
    assert params_ma["ratio"] == "9:16"
    assert "背面俯拍 120°" in title_ma
    assert "背面俯拍 120°" in prompt_ma

    # 2. `relight` honors `lighting` alias cleanly
    _, prompt_rl, params_rl = _build_image_studio_prompt_spec(
        "relight", target, {"op": "relight", "lighting": "冷青赛博霓虹逆光", "ratio": "3:4"}
    )
    assert params_rl["ratio"] == "3:4"
    assert "冷青赛博霓虹逆光" in prompt_rl

    # 3. `erase` converts `region_norm` (0..1) into `mask_bbox_pct` (0..100)
    _, _, params_er = _build_image_studio_prompt_spec(
        "erase",
        target,
        {"op": "erase", "region_norm": {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4}, "prompt": "右下角路人"},
    )
    assert params_er["mask_bbox_pct"] == {"x": 10.0, "y": 20.0, "w": 30.0, "h": 40.0}

    # 4. `_apply_2d_relight_sync` honors explicit `light_x=0.0, light_y=0.0` (not treated as falsy -> 0.3/0.25)
    flat = Image.new("RGB", (64, 64), (100, 100, 100))
    out_corner = _apply_2d_relight_sync(flat, {"light_x": 0.0, "light_y": 0.0, "warmth": 0.0, "rim_light": 0.0})
    out_center = _apply_2d_relight_sync(flat, {"light_x": 0.9, "light_y": 0.9, "warmth": 0.0, "rim_light": 0.0})
    assert sum(out_corner.getpixel((0, 0))) > sum(out_corner.getpixel((63, 63)))
    assert sum(out_center.getpixel((63, 63))) > sum(out_center.getpixel((0, 0)))


def test_multi_line_user_turn_delimiter_and_economy_layer_guard() -> None:
    """Review P1 #8 & #9c: Multi-line user turns stay intact; layer_decomposition stays flagship in economy tier."""
    from app.agents.ops.serializers import (
        _extract_latest_turn_text,
        append_user_turn_text,
        enforce_economy_tier_model_guard,
        user_explicitly_named_flagship_model,
    )

    multi_line_turn = "请用 Seedream 5.5 生成主视觉\n- 画幅 9:16\n- 极简高级感"
    assert _extract_latest_turn_text(multi_line_turn) == multi_line_turn
    assert user_explicitly_named_flagship_model("image", multi_line_turn) is True

    two_turns = append_user_turn_text(multi_line_turn, "第二轮改成普通批量草图即可")
    assert _extract_latest_turn_text(two_turns) == "第二轮改成普通批量草图即可"
    assert user_explicitly_named_flagship_model("image", two_turns) is False

    # Economy tier must NOT downshift Seedream 5.5 when `layer_decomposition=True` is passed
    kept_model, guarded = enforce_economy_tier_model_guard(
        "image",
        "volcengine:doubao-seedream-5-5-260628",
        media_tier="economy",
        user_text="做一张分层海报",
        params={"layer_decomposition": True},
    )
    assert kept_model == "volcengine:doubao-seedream-5-5-260628"
    assert guarded is False


@pytest.mark.asyncio
async def test_revert_run_changeset_cancels_lingering_tasks_and_keeps_running_lock(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review P0 #4: Reverting a completed run with lingering running/pending tasks sets cancelled flag safely."""
    import app.agents.ops.changeset as _cs
    import app.core.redis as _redis_mod

    db_file = tmp_path / "revert_lingering.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    cancelled_runs: list[str] = []
    deleted_locks: list[str] = []

    class _FakeRedis:
        async def delete(self, key: str) -> int:
            deleted_locks.append(key)
            return 1

    async def _fake_set_cancelled(run_id: str) -> None:
        cancelled_runs.append(run_id)

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(_redis_mod, "get_redis", lambda: _FakeRedis())
    monkeypatch.setattr(_redis_mod, "set_run_cancelled", _fake_set_cancelled)
    monkeypatch.setattr(_cs, "_safe_publish", _noop)

    t0 = datetime.now(UTC) - timedelta(seconds=30)
    t1 = datetime.now(UTC)
    try:
        async with factory() as db:
            u = User(id="u_rv", username="u_rv", nickname="u_rv", password_hash="x")
            c = Canvas(id="c_rv", user_id="u_rv", title="rv")
            th = Thread(id="th_rv", canvas_id="c_rv", title="主对话")
            nd_run = CanvasNode(
                id="nd_rv_running",
                canvas_id="c_rv",
                node_type="image",
                title="运行中节点",
                status="generating",
                version=1,
                updated_at=t1,
            )
            nd_pend = CanvasNode(
                id="nd_rv_pending",
                canvas_id="c_rv",
                node_type="image",
                title="排队中节点",
                status="queued",
                version=1,
                updated_at=t0,
            )
            run = AgentRun(
                id="run_rv",
                canvas_id="c_rv",
                thread_id="th_rv",
                status="completed",
                goal="gen",
                state={
                    "changeset": [
                        {
                            "kind": "create_node",
                            "node_id": "nd_rv_running",
                            "after_version": 1,
                            "after_updated_at": t0.isoformat(),
                        },
                        {
                            "kind": "create_node",
                            "node_id": "nd_rv_pending",
                            "after_version": 1,
                            "after_updated_at": t0.isoformat(),
                        },
                    ]
                },
            )
            tsk_r = TaskItem(
                id="tsk_rv_run",
                run_id="run_rv",
                canvas_id="c_rv",
                target_node_id="nd_rv_running",
                title="生图1",
                instruction="p1",
                assigned_agent="image_agent",
                status="running",
            )
            tsk_p = TaskItem(
                id="tsk_rv_pend",
                run_id="run_rv",
                canvas_id="c_rv",
                target_node_id="nd_rv_pending",
                title="生图2",
                instruction="p2",
                assigned_agent="image_agent",
                status="pending",
            )
            db.add_all([u, c, th, nd_run, nd_pend, run, tsk_r, tsk_p])
            await db.commit()

            res = await _cs.revert_run_changeset(db=db, run=run)
            assert res["reverted"] == 2
            assert res["skipped"] == []
            assert cancelled_runs == ["run_rv"]
            assert any("nd_rv_pending" in k for k in deleted_locks)
            assert not any("nd_rv_running" in k for k in deleted_locks)
            assert await db.get(CanvasNode, "nd_rv_running") is None
            assert await db.get(CanvasNode, "nd_rv_pending") is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_stream_throttler_double_newline_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review P1 #6: Backend throttler does not double-append '\\n\\n' when accumulated_text already ends with it."""
    import app.orchestration.stream_throttler as _st

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    from app.agents.aliases import AliasRegistry

    monkeypatch.setattr(_st, "_safe_publish", _noop)
    t = DeltaStreamThrottler(canvas_id="c1", run_id="r1", thread_id="th1", aliases=AliasRegistry())
    t.begin_model_step(1)
    await t.push_text("🎬 第一段\n\n")
    await t.flush()
    t.begin_model_step(2)
    await t.push_text("第二段")
    await t.flush()
    assert t.accumulated_text == "🎬 第一段\n\n第二段"
    await t.reset_for_retry()
    assert t.accumulated_text == "🎬 第一段\n\n"
