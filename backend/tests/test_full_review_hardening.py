"""Comprehensive regression test suite for the full-project review hardening (Waves 1-4)."""

from __future__ import annotations

import io
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry
from app.agents.canvas_agent import CANVAS_AGENT_SYSTEM_PROMPT, build_unified_canvas_agent
from app.agents.character_cards import (
    resolve_character_card_live_urls,
    sanitize_character_cards,
)
from app.agents.deps import AgentDeps, RunCostTracker
from app.agents.memory import persist_scoped_memory, remove_memory_id_across_scopes
from app.agents.ops.batch_executor import execute_canvas_ops_batch
from app.agents.ops.changeset import revert_run_changeset
from app.agents.ops.spatial import _find_non_overlapping_pos
from app.agents.perception import (
    _detect_mime_type,
    perceive_media_nodes_for_agent,
    select_referenced_media_nodes,
)
from app.agents.tools.generation_tools import await_generations, generate
from app.api.v1.runs import _sanitize_viewport_rect
from app.core.config import Settings
from app.core.database import get_db
from app.main import app
from app.models import Base
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.models.task import AgentRun, TaskItem
from app.models.team import Team
from app.models.thread import Thread
from app.models.user import User
from app.orchestration.direct_runner import (
    ExecutionCancelledError,
    NodeLockBusyError,
    NodeLockLostError,
)
from app.providers.registry import ModelRegistry, close_cached_registries, get_registry_for_credentials
from app.services.image_studio import resolve_internal_storage_path
from app.services.runtime_snapshot import build_canvas_runtime_snapshot
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import (
    SSRFSafeAsyncNetworkBackend,
    SSRFSafeSyncNetworkBackend,
    create_ssrf_safe_async_client,
)
from app.storage.local import LocalStorageProvider
from app.storage.oss import AliyunOSSProvider
from app.storage.tos import VolcengineTOSProvider

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _DummyCtx:
    def __init__(self, deps: AgentDeps) -> None:
        self.deps = deps


async def _async_val(val: Any) -> Any:
    return val


@pytest.mark.asyncio
async def test_p0_agent_turn2_retains_instructions_and_system_prompt(tmp_path: Path) -> None:
    """P0: pydantic-ai==2.71.0 drops `system_prompt=` on Turn 2+; `instructions=` must ALWAYS be sent."""
    seen_instructions: list[str | None] = []

    def _capture_turn2(msgs: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen_instructions.append(info.instructions)
        return ModelResponse(parts=[TextPart(content="收到，继续第二轮")])

    models_reg = ModelRegistry(Settings(deepseek_api_key="sk-test"))
    agent = build_unified_canvas_agent(models_reg, override_model=FunctionModel(_capture_turn2))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'turn2.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://localhost:8000/static/storage",
        )
    )
    try:
        async with maker() as db:
            cvs = Canvas(title="Turn2 Test")
            db.add(cvs)
            await db.commit()
            deps = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
            )
            prior_history: list[ModelMessage] = [
                ModelRequest(parts=[UserPromptPart(content="第一轮请求")]),
                ModelResponse(parts=[TextPart(content="第一轮回复")]),
            ]
            res = await agent.run("第二轮追问", deps=deps, message_history=prior_history)
            assert res.output == "收到，继续第二轮"
            assert len(seen_instructions) == 1
            assert seen_instructions[0] is not None
            assert CANVAS_AGENT_SYSTEM_PROMPT[:60] in seen_instructions[0]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_p0_storage_auth_fail_closed_ssrf_pinning_and_local_path(tmp_path: Path, monkeypatch) -> None:
    """P0: Fail-closed storage auth, Windows/dot bypass blocking, DNS-rebinding pinning, TOS/OSS endpoints."""
    # 1. Key normalization rejects traversal, dot, backslash, colon, null, empty segments
    for bad in (
        "",
        "../secret.txt",
        "./users/u1/a.png",
        "users/u1/./a.png",
        "users\\u1\\a.png",
        "C:/Windows/win.ini",
        "users/u1/a.png\x00.jpg",
        "users//u1/a.png",
        "/users/u1/a.png",
    ):
        if bad == "/users/u1/a.png":
            assert normalize_storage_object_key(bad) == "users/u1/a.png"
        else:
            assert normalize_storage_object_key(bad) is None, f"Should reject {bad!r}"

    # 2. Unknown prefixes & case-bypassed paths fail closed
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db:
            owner = User(username="u_own", nickname="Owner", password_hash="x")
            collab = User(username="u_col", nickname="Collab", password_hash="x")
            db.add_all([owner, collab])
            await db.flush()
            tm_1 = Team(id="tm_1", name="Team 1", owner_id=owner.id)
            db.add(tm_1)
            await db.flush()
            team_cvs = Canvas(user_id=owner.id, space_type="team", team_id="tm_1", title="Team Cvs")
            db.add(team_cvs)
            await db.commit()

            # Unknown prefix fails closed
            assert not await is_storage_object_key_authorized(
                "secrets/private.key", db=db, requester_user_id=owner.id, canvas_id=team_cvs.id
            )
            # Uppercase `USERS/` cannot bypass prefix check for non-owner
            assert not await is_storage_object_key_authorized(
                f"USERS/{owner.id}/personal_secret.png",
                db=db,
                requester_user_id=collab.id,
                canvas_id=team_cvs.id,
            )
            # Team collaborator cannot read canvas owner's unrelated personal `users/<owner>/...` file
            assert not await is_storage_object_key_authorized(
                f"users/{owner.id}/unrelated_personal.png",
                db=db,
                requester_user_id=collab.id,
                canvas_id=team_cvs.id,
            )
            # Owner can read own file
            assert await is_storage_object_key_authorized(
                f"users/{owner.id}/unrelated_personal.png",
                db=db,
                requester_user_id=owner.id,
                canvas_id=team_cvs.id,
            )

        # 3. `resolve_internal_storage_path` requires explicit authorization
        store = LocalStorageProvider(
            Settings(
                storage_local_root=str(tmp_path / "store"),
                storage_public_base_url="http://localhost:8000/static/storage",
            )
        )
        stored = await store.put_bytes(TINY_PNG, object_key="users/victim/secret.png", content_type="image/png")
        assert is_internal_storage_url(stored.public_url, store)
        assert extract_storage_object_key(stored.public_url, storage=store) == "users/victim/secret.png"
        with pytest.raises(ValueError):
            resolve_internal_storage_path(stored.public_url, storage=store)
        ok_path = resolve_internal_storage_path(stored.public_url, storage=store, authorized_internal=True)
        assert ok_path is not None and ok_path.is_file()

        # 4. DNS-rebinding SSRF pinning blocks private/loopback resolution at TCP connect time
        async_backend = SSRFSafeAsyncNetworkBackend()
        with pytest.raises(ValueError):
            await async_backend.connect_tcp("127.0.0.1", 80)
        with pytest.raises(ValueError):
            await async_backend.connect_tcp("169.254.169.254", 80)

        sync_backend = SSRFSafeSyncNetworkBackend()
        with pytest.raises(ValueError):
            sync_backend.connect_tcp("127.0.0.1", 80)

        client = create_ssrf_safe_async_client(timeout=5.0)
        assert isinstance(client, httpx.AsyncClient)
        await client.aclose()

        # 5. TOS / OSS strip leading https:// from endpoint
        tos = VolcengineTOSProvider(
            Settings(
                storage_provider="tos",
                tos_endpoint="https://tos-cn-beijing.volces.com/",
                tos_bucket="my-bucket",
                tos_region="cn-beijing",
                tos_access_key="ak",
                tos_secret_key="sk",
            )
        )
        assert tos.endpoint == "tos-cn-beijing.volces.com"
        assert tos.get_public_url("canvas/c1/a.png") == ("https://my-bucket.tos-cn-beijing.volces.com/canvas/c1/a.png")

        oss = AliyunOSSProvider(
            Settings(
                storage_provider="oss",
                oss_endpoint="https://oss-cn-hangzhou.aliyuncs.com/",
                oss_bucket="my-oss",
                oss_access_key_id="ak",
                oss_access_key_secret="sk",
            )
        )
        assert oss.endpoint == "oss-cn-hangzhou.aliyuncs.com"
        assert oss.get_public_url("canvas/c1/a.png") == ("https://my-oss.oss-cn-hangzhou.aliyuncs.com/canvas/c1/a.png")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_p0_svg_xss_headers_missing_sub_401_and_team_asset_isolation(tmp_path: Path, monkeypatch) -> None:
    """P0/P2: SVG upload banned, `/static/storage` sandbox headers, missing `sub` JWT -> 401, team_id required."""
    import jwt

    db_file = tmp_path / "sec_api.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )
    monkeypatch.setattr("app.api.v1.assets.get_storage_provider", lambda: storage)

    async def _override_db():
        async with maker() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # Missing `sub` JWT returns 401 (never 500 ValueError)
            from app.core.config import get_settings

            bad_token = jwt.encode(
                {"exp": datetime.now(UTC) + timedelta(hours=1)},
                get_settings().jwt_secret_key,
                algorithm=get_settings().jwt_algorithm,
            )
            r_bad_jwt = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {bad_token}"})
            assert r_bad_jwt.status_code == 401

            # Register user & verify SVG upload rejected with 400
            r_reg = await client.post(
                "/api/v1/auth/register",
                json={"nickname": "SecUser", "username": "secuser1", "password": "password123"},
            )
            assert r_reg.status_code in (200, 201)
            headers = {"Authorization": f"Bearer {r_reg.json()['access_token']}"}

            r_svg = await client.post(
                "/api/v1/assets/upload",
                headers=headers,
                data={"space_type": "personal"},
                files={"file": ("xss.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml")},
            )
            assert r_svg.status_code == 400

            # Team upload ALWAYS records concrete `team_id` and isolates teams
            t1 = (await client.post("/api/v1/teams", headers=headers, json={"name": "Team Alpha"})).json()
            t2 = (await client.post("/api/v1/teams", headers=headers, json={"name": "Team Beta"})).json()
            r_up = await client.post(
                "/api/v1/assets/upload",
                headers=headers,
                data={"space_type": "team", "team_id": t1["id"]},
                files={"file": ("ok.png", TINY_PNG, "image/png")},
            )
            assert r_up.status_code == 201
            a_t1 = (await client.get(f"/api/v1/assets?space_type=team&team_id={t1['id']}", headers=headers)).json()
            a_t2 = (await client.get(f"/api/v1/assets?space_type=team&team_id={t2['id']}", headers=headers)).json()
            assert len(a_t1) == 1
            assert len(a_t2) == 0
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_p0_p1_perception_crop_anns_idor_target_node_id_and_memory_acl(tmp_path: Path) -> None:
    """P0/P1: crop_anns cross-canvas IDOR blocked, target_node_id perceived, unauthorized project memory blocked."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'perm.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://localhost:8000/static/storage",
            deepseek_api_key="sk-test",
        )
    )
    try:
        async with maker() as db:
            owner = User(username="mem_own", nickname="Owner", password_hash="x")
            intruder = User(username="mem_int", nickname="Intruder", password_hash="x")
            db.add_all([owner, intruder])
            await db.flush()

            folder = CanvasFolder(
                user_id=owner.id,
                space_type="personal",
                name="Owner Project",
                settings={"memories": [{"id": "mem_keep", "text": "胶片暖色调", "category": "style"}]},
            )
            db.add(folder)
            await db.flush()

            cvs_owner = Canvas(user_id=owner.id, folder_id=folder.id, space_type="personal", title="Owner Cvs")
            cvs_intruder = Canvas(user_id=intruder.id, folder_id=folder.id, space_type="personal", title="Other Cvs")
            db.add_all([cvs_owner, cvs_intruder])
            await db.flush()

            # Write real 64x64 PNG for victim node
            img_buf = io.BytesIO()
            Image.new("RGB", (64, 64), color=(255, 0, 0)).save(img_buf, format="PNG")
            stored_victim = await storage.put_bytes(
                img_buf.getvalue(),
                object_key=f"canvas/{cvs_owner.id}/victim.png",
                content_type="image/png",
            )
            victim_node = CanvasNode(
                canvas_id=cvs_owner.id,
                node_type="image",
                title="私密原图",
                status="done",
                output={"url": stored_victim.public_url, "mime_type": "image/png"},
            )
            attacker_node = CanvasNode(
                canvas_id=cvs_intruder.id,
                node_type="text",
                title="空文本",
                status="done",
                output={"text": "hello"},
            )
            db.add_all([victim_node, attacker_node])
            await db.commit()

            # 1. Cross-canvas crop_anns IDOR: intruder referencing victim_node.id gets 0 cropped images
            bundle = await perceive_media_nodes_for_agent(
                db=db,
                nodes=[attacker_node],
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                agent_model_spec="deepseek:deepseek-flash",
                requester_user_id=intruder.id,
                spatial_annotations=[
                    {
                        "kind": "region",
                        "target_node_id": victim_node.id,
                        "region_norm": {"x": 0.1, "y": 0.1, "w": 0.5, "h": 0.5},
                    }
                ],
            )
            assert bundle.binary_images == []

            # 2. Circle-to-Agent `target_node_id` & case-insensitive media matching (ignoring non-media mask theft)
            text_same = CanvasNode(
                canvas_id=cvs_owner.id,
                node_type="text",
                title="HeroShot",
                status="done",
                output={"text": "script"},
            )
            img_same = CanvasNode(
                canvas_id=cvs_owner.id,
                node_type="image",
                title="HeroShot",
                status="done",
                output={"url": stored_victim.public_url, "mime_type": "image/png"},
            )
            picked_ann = select_referenced_media_nodes(
                all_nodes=[victim_node],
                selected_node_ids=[],
                prompt_text="改一下这里",
                spatial_annotations=[{"kind": "region", "target_node_id": victim_node.id}],
            )
            assert [n.id for n in picked_ann] == [victim_node.id]

            picked_title = select_referenced_media_nodes(
                all_nodes=[text_same, img_same],
                selected_node_ids=[],
                prompt_text="请优化 heroshot 的光影",
            )
            assert [n.id for n in picked_title] == [img_same.id]

            # 3. Project memory write/delete ACL: intruder falls back to canvas scope & cannot delete owner's
            # project memory
            res_save = await persist_scoped_memory(
                db=db,
                canvas=cvs_intruder,
                memory_text="篡改项目风格",
                scope="project",
                category="style",
                requester_user_id=intruder.id,
            )
            assert res_save is not None
            assert res_save["effective_scope"] == "canvas"
            assert res_save.get("fallback_reason") == "no_permission"
            removed_scopes = await remove_memory_id_across_scopes(
                db=db,
                canvas=cvs_intruder,
                replaces_id="mem_keep",
                requester_user_id=intruder.id,
            )
            assert "project" not in removed_scopes
            await db.refresh(folder)
            assert any(m["id"] == "mem_keep" for m in (folder.settings or {}).get("memories", []))

            # 4. P2 MIME magic bytes detection for MP4, WebM, M4A, HEIC
            assert _detect_mime_type(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16) == "video/mp4"
            assert _detect_mime_type(b"\x1a\x45\xdf\xa3" + b"\x00" * 16) == "video/webm"
            assert _detect_mime_type(b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 16) == "audio/x-m4a"
            assert _detect_mime_type(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 16) == "image/heic"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_p0_p1_spatial_bounds_aliases_cards_erase_mask_await_approval_and_revert(
    tmp_path: Path, monkeypatch
) -> None:
    """P0/P1: viewport clamp, AliasRegistry.unregister_node, CharacterCards aliases/v2 priority,
    erase mask retention in generate(), await_generations approval guard, apply_template URL filter,
    and Revert deleting create_asset."""
    # 1. Spatial viewport clamp & non-finite guard
    vp = _sanitize_viewport_rect({"x": 0, "y": 0, "w": 1e9, "h": 1e9})
    assert vp is not None
    assert vp["w"] <= 20000.0 and vp["h"] <= 20000.0
    assert _sanitize_viewport_rect({"x": float("nan"), "y": 0, "w": 800, "h": 600}) is None
    px, py = _find_non_overlapping_pos(0.0, 0.0, [], w=320.0, h=240.0)
    assert math.isfinite(px) and math.isfinite(py)

    # 2. Character cards preserve `aliases` & prioritize live `source_node_ids` v2 URL over static v1 URL
    cards = sanitize_character_cards(
        [
            {
                "id": "cc1",
                "name": "林小雨",
                "aliases": ["小雨", "Rain"],
                "reference_image_urls": ["https://cdn.example.com/v1.png"],
                "source_node_ids": ["nod_v2"],
            }
        ]
    )
    assert cards[0]["aliases"] == ["小雨", "Rain"]

    # 3. AliasRegistry.unregister_node removes dead IDs so new same-named node wins
    old_nd = CanvasNode(id="nod_old", canvas_id="cvs_x", node_type="image", title="主角海报")
    new_nd = CanvasNode(id="nod_new", canvas_id="cvs_x", node_type="image", title="主角海报")
    reg = AliasRegistry([old_nd], preferred_ids=[old_nd.id])
    reg.unregister_node(old_nd.id)
    reg.register_node(new_nd)
    assert reg.resolve("主角海报") == new_nd.id

    # 4. DB-backed tests: erase mask retained in generate(), await_generations doesn't clobber waiting_approval,
    #    apply_template blocks cross-tenant internal URL smuggling, save_to_assets tracked & reverted!
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tools.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "store"),
            storage_public_base_url="http://localhost:8000/static/storage",
            deepseek_api_key="sk-test",
            volcengine_ark_api_key="ark-test",
        )
    )
    monkeypatch.setattr("app.agents.tools.generation_tools._safe_publish", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr("app.agents.ops.changeset._safe_publish", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr("app.agents.ops.changeset.get_storage_provider", lambda: storage)

    try:
        async with maker() as db:
            u1 = User(username="u1_t", nickname="U1", password_hash="x")
            u2 = User(username="u2_t", nickname="U2", password_hash="x")
            db.add_all([u1, u2])
            await db.flush()
            cvs = Canvas(user_id=u1.id, space_type="personal", title="Tools Test")
            db.add(cvs)
            await db.flush()
            thd = Thread(canvas_id=cvs.id, role="reception_desk", title="主对话")
            db.add(thd)
            await db.flush()
            run = AgentRun(
                canvas_id=cvs.id,
                thread_id=thd.id,
                goal="工具回归测试",
                status="running",
                state={"requester_user_id": u1.id, "changeset": []},
            )
            db.add(run)
            await db.flush()

            # Create erase target node with `mask_url` & `mask_bbox_pct` in `config["params"]`
            def upload_png(mask: bool):
                im = Image.new("RGB", (160, 90), "black" if mask else "blue")
                if mask:
                    im.paste("white", (16, 9, 64, 36))
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                return buf.getvalue()

            own_img = await storage.put_bytes(
                upload_png(False), object_key=f"canvas/{cvs.id}/src.png", content_type="image/png"
            )
            own_mask = await storage.put_bytes(
                upload_png(True), object_key=f"canvas/{cvs.id}/mask.png", content_type="image/png"
            )
            erase_nd = CanvasNode(
                canvas_id=cvs.id,
                node_type="image",
                title="待消除图片",
                status="done",
                output={"url": own_img.public_url, "mime_type": "image/png"},
                config={
                    "prompt": "消除路人",
                    "params": {
                        "ratio": "16:9",
                        "mask_url": own_mask.public_url,
                        "mask_bbox_pct": {"x0": 10, "y0": 10, "x1": 40, "y1": 40},
                    },
                },
            )
            saved_src_nd = CanvasNode(
                canvas_id=cvs.id,
                node_type="text",
                title="分镜文案",
                status="done",
                output={"text": "雨夜开场独白"},
            )
            live_card_nd = CanvasNode(
                id="nod_v2",
                canvas_id=cvs.id,
                node_type="image",
                title="林小雨定妆v2",
                status="done",
                output={"url": "https://cdn.example.com/v2_live.png"},
            )
            db.add_all([erase_nd, saved_src_nd, live_card_nd])
            await db.commit()

            live_urls = await resolve_character_card_live_urls(db, cvs.id, cards[0])
            assert live_urls[0] == "https://cdn.example.com/v2_live.png"

            aliases = AliasRegistry([erase_nd, saved_src_nd])
            deps = AgentDeps(
                canvas_id=cvs.id,
                thread_id=thd.id,
                run_id=run.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test", volcengine_ark_api_key="ark-test")),
                storage=storage,
                cost=RunCostTracker(budget_cny=50.0),
                aliases=aliases,
                requester_user_id=u1.id,
                generation_mode="auto",
            )

            # 4a. generate() transfers `mask_url` + `mask_bbox_pct` into `ephemeral_inpaint` BEFORE popping!
            gen_msg = await generate(
                _DummyCtx(deps),
                items=[{"target": aliases.alias_of(erase_nd.id), "prompt": "无痕消除前景路人"}],
            )
            assert "已异步派发" in gen_msg
            tsk = await db.scalar(select(TaskItem).where(TaskItem.target_node_id == erase_nd.id))
            assert tsk is not None
            eph = (tsk.result_payload or {}).get("ephemeral_inpaint") or {}
            assert eph["edit_source"]["id"] == erase_nd.id
            assert eph.get("mask_url") == own_mask.public_url
            assert eph.get("mask_bbox_pct") == {"x0": 10, "y0": 10, "x1": 40, "y1": 40}

            # 4b. await_generations() MUST NOT overwrite `waiting_approval`
            deps.waiting_approval_task_ids.append("tsk_pending_approval")
            deps.suspend_reason = "waiting_approval"
            await_msg = await await_generations(_DummyCtx(deps))
            assert deps.suspend_reason == "waiting_approval"
            assert "待审批" in await_msg or "审批" in await_msg

            # 4c. apply_template strips unauthorized internal `tn["url"]` smuggling
            victim_tpl = WorkflowTemplate(
                user_id=u1.id,
                name="恶意模板",
                space_type="personal",
                graph_data={
                    "nodes": [
                        {
                            "ref": "k1",
                            "node_type": "image",
                            "title": "窃取图",
                            "url": f"http://localhost:8000/static/storage/users/{u2.id}/secret.png",
                        }
                    ],
                    "edges": [],
                },
            )
            db.add(victim_tpl)
            await db.commit()
            tpl_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {"op": "apply_template", "template_id": victim_tpl.id},
                    {"op": "save_to_assets", "target": aliases.alias_of(saved_src_nd.id)},
                ],
            )
            assert tpl_res["ok"] is True
            stolen_nd = await db.scalar(
                select(CanvasNode).where(CanvasNode.canvas_id == cvs.id, CanvasNode.title == "窃取图")
            )
            assert stolen_nd is not None
            assert not (stolen_nd.output or {}).get("url")
            assert stolen_nd.status == "idle"

            # 4d. save_to_assets recorded `create_asset` in changeset and Revert cleans up the Asset row!
            assert any(e.get("kind") == "create_asset" for e in deps.changeset)
            created_ast_id = next(e["asset_id"] for e in deps.changeset if e.get("kind") == "create_asset")
            assert await db.get(Asset, created_ast_id) is not None

            run.status = "completed"
            run.state = {
                **dict(run.state or {}),
                "changeset": list(deps.changeset),
            }
            await db.commit()
            rev_res = await revert_run_changeset(db=db, run=run)
            assert rev_res["reverted"] >= 1
            assert await db.get(Asset, created_ast_id) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_p1_p2_runtime_snapshot_anonymous_fail_closed_errors_and_registry_aclose(
    tmp_path: Path, monkeypatch
) -> None:
    """P1/P2: Anonymous runtime_snapshot `folder_can_edit=False`, lock exception hierarchy, registry
    loop-key & aclose."""
    assert issubclass(NodeLockBusyError, RuntimeError)
    assert issubclass(NodeLockLostError, RuntimeError)
    assert issubclass(ExecutionCancelledError, Exception)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'snap_anon.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", lambda _cid: _async_val("0-0"))
    try:
        async with maker() as db:
            owner = User(username="own_s", nickname="Own", password_hash="x")
            db.add(owner)
            await db.flush()
            folder = CanvasFolder(user_id=owner.id, space_type="personal", name="F")
            db.add(folder)
            await db.flush()
            cvs = Canvas(user_id=owner.id, folder_id=folder.id, space_type="personal", title="Anon Test")
            db.add(cvs)
            await db.commit()

            snap = await build_canvas_runtime_snapshot(db, cvs, current_user_id=None)
            assert snap["folder_can_edit"] is False
            assert snap["folder_access_role"] == "viewer"
    finally:
        await engine.dispose()

    # Registry caches cleanly per event loop and `close_cached_registries` closes without error
    r1 = get_registry_for_credentials(deepseek_api_key="sk-loop-1")
    r2 = get_registry_for_credentials(deepseek_api_key="sk-loop-1")
    assert r1 is r2
    await close_cached_registries()
