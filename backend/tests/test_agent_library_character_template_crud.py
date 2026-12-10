"""End-to-end regression suite for Agent Asset Library, Character Card, and Template CRUD + HITL Confirm + Revert."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.aliases import AliasRegistry
from app.agents.character_cards import (
    merge_character_cards,
    render_character_cards_blackboard,
)
from app.agents.deps import AgentDeps
from app.agents.ops.batch_executor import execute_canvas_ops_batch
from app.agents.ops.changeset import execute_confirmed_delete, revert_run_changeset
from app.agents.tools.canvas_tools import canvas_ops
from app.agents.tools.workspace_tools import search_workspace
from app.core.config import Settings
from app.core.database import get_db
from app.core.events import CanvasEvent
from app.core.security import create_access_token
from app.main import app
from app.models import Base
from app.models.asset import Asset
from app.models.canvas import Canvas, CanvasNode
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.models.task import AgentRun
from app.models.team import Team, TeamMember
from app.models.thread import Message, Thread
from app.models.user import User
from app.providers.registry import ModelRegistry
from app.services.runtime_snapshot import build_canvas_runtime_snapshot
from app.storage.auth import is_storage_object_key_authorized
from app.storage.local import LocalStorageProvider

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
async def test_blackboard_scope_aliases_cross_canvas_character_search_and_doc_limit(
    tmp_path: Path,
) -> None:
    """1. Zone-1 doc cap <= 2350, blackboard scope/aliases/short-alias, no `_scope` leak, cross-canvas search."""
    assert len(canvas_ops.__doc__ or "") <= 2350

    # `merge_character_cards` defaults `include_scope=False` (no `_scope` leak into templates/DB)
    folder_c = [{"id": "chr_f1", "name": "林小雨", "aliases": ["小雨", "Rain"], "source_node_ids": ["nod_local", "nod_other"]}]
    canvas_c = [{"id": "chr_c1", "name": "沈墨", "role_tag": "男主"}]
    clean_merged = merge_character_cards(folder_c, canvas_c)
    assert all("_scope" not in c for c in clean_merged)

    scoped_merged = merge_character_cards(folder_c, canvas_c, include_scope=True)
    local_nd = CanvasNode(id="nod_local", canvas_id="cvs_a", node_type="image", title="林小雨定妆")
    aliases = AliasRegistry([local_nd])
    bb = render_character_cards_blackboard(scoped_merged, aliases=aliases)
    assert "[项目]" in bb and "[画布]" in bb
    assert "id:chr_f1" in bb and "小雨" in bb
    assert aliases.alias_of("nod_local") in bb
    assert "nod_other" not in bb  # Never leaks raw cross-canvas UUID
    assert "跨画布节点×1" in bb

    # EventType accepts new library SSE events without Pydantic validation error
    ev_a = CanvasEvent(type="library.assets.updated", canvas_id="cvs_a", data={"action": "create"})
    ev_t = CanvasEvent(type="library.templates.updated", canvas_id="cvs_a", data={"action": "update"})
    assert ev_a.type == "library.assets.updated"
    assert ev_t.type == "library.templates.updated"

    # Cross-canvas `search_workspace(scope="characters")` with tenant isolation
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'chars_search.db'}")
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
            u1 = User(username="u1_cs", nickname="U1", password_hash="x")
            u2 = User(username="u2_cs", nickname="U2", password_hash="x")
            db.add_all([u1, u2])
            await db.flush()

            fld_u1 = CanvasFolder(
                user_id=u1.id,
                space_type="personal",
                name="雨夜短片集",
                settings={
                    "character_cards": [
                        {
                            "id": "chr_proj_1",
                            "name": "陈锋",
                            "aliases": ["老陈"],
                            "role_tag": "侦探",
                            "description": "灰白风衣中年刑警",
                            "negative_prompt": "不要戴眼镜",
                            "ark_asset_id": "asset://asset-secret-123",
                        }
                    ]
                },
            )
            cvs_u1_a = Canvas(user_id=u1.id, space_type="personal", title="当前画布")
            cvs_u1_b = Canvas(
                user_id=u1.id,
                space_type="personal",
                title="另一分镜画布",
                settings={
                    "character_cards": [
                        {"id": "chr_other_u1", "name": "苏离", "description": "赛博黑客少女"}
                    ]
                },
            )
            cvs_u2_secret = Canvas(
                user_id=u2.id,
                space_type="personal",
                title="他人私密画布",
                settings={
                    "character_cards": [
                        {"id": "chr_victim", "name": "机密角色", "description": "不可跨租户泄露"}
                    ]
                },
            )
            db.add_all([fld_u1, cvs_u1_a, cvs_u1_b, cvs_u2_secret])
            await db.commit()

            deps = AgentDeps(
                canvas_id=cvs_u1_a.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                requester_user_id=u1.id,
            )
            res_all = await search_workspace(_DummyCtx(deps), scope="characters", query="")
            assert "陈锋" in res_all and "老陈" in res_all and "不要戴眼镜" in res_all
            assert "苏离" in res_all
            assert "机密角色" not in res_all
            assert "asset-secret-123" not in res_all  # Raw Ark Asset ID masked
            assert "[已绑方舟AssetID]" in res_all
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_assets_promote_in_place_cross_space_auth_update_folder_hitl_delete_and_revert(
    tmp_path: Path, monkeypatch
) -> None:
    """2. Promote-in-place save_to_assets, personal->team auth, update_asset, manage_asset_folder,
    HITL delete_assets (privacy + 403 keeping pending + changeset_summary unlock), and lossless revert."""
    published: list[tuple[str, str, dict[str, Any]]] = []

    async def _cap_pub(cid: str, ev: Any) -> str:
        published.append((cid, getattr(ev, "type", ""), dict(getattr(ev, "data", {}) or {})))
        return "1-0"

    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", _cap_pub)
    monkeypatch.setattr("app.agents.ops.changeset._safe_publish", _cap_pub)
    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", lambda _cid: _async_val("0-0"))

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'assets_crud.db'}")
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
    monkeypatch.setattr("app.agents.ops.changeset.get_storage_provider", lambda: storage)

    try:
        async with maker() as db:
            u1 = User(username="u1_ac", nickname="Alice", password_hash="x")
            u2 = User(username="u2_ac", nickname="Bob", password_hash="x")
            db.add_all([u1, u2])
            await db.flush()

            team = Team(name="Shared Studio", owner_id=u1.id)
            db.add(team)
            await db.flush()
            db.add(TeamMember(team_id=team.id, user_id=u2.id, role="member"))

            cvs_personal = Canvas(user_id=u1.id, space_type="personal", title="Alice Personal")
            cvs_team = Canvas(
                user_id=u1.id, space_type="team", team_id=team.id, title="Team Canvas"
            )
            db.add_all([cvs_personal, cvs_team])
            await db.flush()

            thd = Thread(canvas_id=cvs_team.id, role="reception_desk", title="主对话")
            db.add(thd)
            await db.flush()
            run = AgentRun(
                canvas_id=cvs_team.id,
                thread_id=thd.id,
                goal="管理素材库",
                status="running",
                state={"run_config": {"requester_user_id": u1.id}, "changeset": []},
            )
            db.add(run)
            await db.flush()
            assistant_msg = Message(
                thread_id=thd.id,
                sender_role="assistant",
                content="已弹出删除确认卡片",
                metadata_json={"run_id": run.id, "changeset_summary": {"total": 0}},
            )
            db.add(assistant_msg)
            await db.flush()

            # Existing uploaded Asset from chat upload (`POST /assets/upload` sets saved=True, folder=None)
            stored_up = await storage.put_bytes(
                TINY_PNG, object_key=f"users/{u1.id}/chat_ref.png", content_type="image/png"
            )
            existing_upload = Asset(
                canvas_id=None,
                media_type="image",
                storage_provider="local",
                object_key=stored_up.object_key,
                public_url=stored_up.public_url,
                thumbnail_url=stored_up.public_url,
                mime_type="image/png",
                file_size=stored_up.size,
                meta={"user_id": u1.id, "title": "chat_ref.png", "space_type": "personal", "saved": True},
            )
            # Personal canvas generated node -> saved to team library -> Bob must be able to read!
            stored_personal_gen = await storage.put_bytes(
                TINY_PNG,
                object_key=f"canvas/{cvs_personal.id}/gen_shot.png",
                content_type="image/png",
            )
            p_node = CanvasNode(
                canvas_id=cvs_personal.id,
                node_type="image",
                title="个人画布精修图",
                status="done",
                output={
                    "url": stored_personal_gen.public_url,
                    "object_key": stored_personal_gen.object_key,
                    "mime_type": "image/png",
                },
            )
            db.add_all([existing_upload, p_node])
            await db.commit()

            # 2a. Save personal-canvas node to Team Library -> teammate Bob passes storage/auth.py!
            deps_personal = AgentDeps(
                canvas_id=cvs_personal.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                run_id=run.id,
                aliases=AliasRegistry([p_node]),
                requester_user_id=u1.id,
            )
            res_share = await execute_canvas_ops_batch(
                deps=deps_personal,
                ops=[
                    {
                        "op": "save_to_assets",
                        "target": deps_personal.aliases.alias_of(p_node.id),
                        "title": "共享精修图",
                        "folder": "团队海报",
                        "space_type": "team",
                    }
                ],
            )
            assert res_share["ok"] is True and res_share["succeeded_count"] == 1
            assert await is_storage_object_key_authorized(
                stored_personal_gen.object_key,
                db=db,
                requester_user_id=u2.id,
                canvas_id=cvs_team.id,
            )

            # 2b. Promote-in-place `save_to_assets(attachment_index=0)` -> ZERO duplicate Asset rows!
            deps_team = AgentDeps(
                canvas_id=cvs_team.id,
                thread_id=thd.id,
                run_id=run.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                requester_user_id=u1.id,
                attachments=[
                    {
                        "id": existing_upload.id,
                        "name": "chat_ref.png",
                        "url": stored_up.public_url,
                        "thumbnail_url": stored_up.public_url,
                        "mime_type": "image/png",
                    }
                ],
            )
            res_promote = await execute_canvas_ops_batch(
                deps=deps_team,
                ops=[
                    {
                        "op": "save_to_assets",
                        "attachment_index": 0,
                        "title": "女主定妆参考",
                        "folder": "女主参考",
                        "space_type": "personal",
                    }
                ],
            )
            assert res_promote["ok"] is True and res_promote["succeeded_count"] == 1
            all_matching = list(
                (await db.scalars(select(Asset).where(Asset.object_key == stored_up.object_key))).all()
            )
            assert len(all_matching) == 1
            assert all_matching[0].id == existing_upload.id
            assert all_matching[0].meta["folder"] == "女主参考"
            assert all_matching[0].meta["title"] == "女主定妆参考"
            assert any(ev_t == "library.assets.updated" for _, ev_t, _ in published)

            # Verify `search_workspace(scope="assets", folder="女主参考")` hits it & shows folder list
            sw_res = await search_workspace(_DummyCtx(deps_team), scope="assets", folder="女主参考")
            assert "女主定妆参考" in sw_res and "女主参考" in sw_res

            # 2c. `update_asset` + `manage_asset_folder` + `delete_assets` HITL confirm card
            res_ops = await execute_canvas_ops_batch(
                deps=deps_team,
                ops=[
                    {"op": "update_asset", "asset_id": existing_upload.id, "title": "女主精修v2"},
                    {"op": "manage_asset_folder", "action": "create", "name": "临时归档", "space_type": "personal"},
                    {"op": "delete_assets", "asset_ids": [existing_upload.id]},
                ],
            )
            assert res_ops["ok"] is True and res_ops["succeeded_count"] == 3
            assert len(deps_team.pending_confirmations) == 1
            cfm = deps_team.pending_confirmations[0]
            assert cfm["kind"] == "delete_assets"
            assert cfm["requester_user_id"] == u1.id

            # Persist run state & verify privacy isolation in `runtime_snapshot` (Bob CANNOT see Alice's delete_assets card!)
            run.status = "completed"
            run.state = {
                **dict(run.state or {}),
                "changeset": list(deps_team.changeset),
                "pending_confirmations": list(deps_team.pending_confirmations),
            }
            await db.commit()

            snap_bob = await build_canvas_runtime_snapshot(db, cvs_team, current_user_id=u2.id)
            snap_alice = await build_canvas_runtime_snapshot(db, cvs_team, current_user_id=u1.id)
            assert snap_bob["pending_confirmations"] == []
            assert len(snap_alice["pending_confirmations"]) == 1

            # Bob attempting to confirm Alice's asset delete raises PermissionError & keeps card `pending`!
            with pytest.raises(PermissionError):
                await execute_confirmed_delete(
                    db=db, run=run, request_id=cfm["request_id"], approve=True, actor_user_id=u2.id
                )
            await db.refresh(run)
            assert run.state["pending_confirmations"][0]["status"] == "pending"

            # Alice confirms -> soft-deletes Asset, unlocks assistant message `changeset_summary`, emits SSE
            cfm_res = await execute_confirmed_delete(
                db=db, run=run, request_id=cfm["request_id"], approve=True, actor_user_id=u1.id
            )
            assert cfm_res["kind"] == "delete_assets"
            assert cfm_res["deleted_count"] == 1
            assert cfm_res["changeset_summary"]["deleted"] >= 1

            await db.refresh(existing_upload)
            assert existing_upload.meta.get("deleted_from_library") is True
            assert (tmp_path / "store" / stored_up.object_key).is_file()  # Storage bytes untouched!

            await db.refresh(assistant_msg)
            assert assistant_msg.metadata_json["changeset_summary"]["total"] >= 1

            # Revert entire run -> restores soft-deleted Asset, original title, & cleans up folder
            rev = await revert_run_changeset(db=db, run=run)
            assert rev["reverted"] >= 3
            await db.refresh(existing_upload)
            assert not existing_upload.meta.get("deleted_from_library")
            assert existing_upload.meta["title"] == "chat_ref.png"
            assert existing_upload.meta.get("folder") is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_character_card_full_crud_and_template_patch_overwrite_delete_revert(
    tmp_path: Path, monkeypatch
) -> None:
    """3. Character card rename/aliases/incremental add+remove/cross-canvas copy(strip ark_asset_id)/HITL delete+revert,
    plus Template PATCH REST, update_template, save_template(overwrite), delete_templates HITL+revert, zombie cancel."""
    published: list[tuple[str, str, dict[str, Any]]] = []

    async def _cap_pub(cid: str, ev: Any) -> str:
        published.append((cid, getattr(ev, "type", ""), dict(getattr(ev, "data", {}) or {})))
        return "1-0"

    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", _cap_pub)
    monkeypatch.setattr("app.agents.ops.changeset._safe_publish", _cap_pub)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'char_tpl.db'}")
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

    async def _override_db():
        async with maker() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    try:
        async with maker() as db:
            u1 = User(username="u1_ct", nickname="Creator", password_hash="x")
            u2 = User(username="u2_ct", nickname="Teammate", password_hash="x")
            db.add_all([u1, u2])
            await db.flush()

            team = Team(name="Film Crew", owner_id=u1.id)
            db.add(team)
            await db.flush()
            db.add(TeamMember(team_id=team.id, user_id=u2.id, role="member"))

            fld = CanvasFolder(user_id=u1.id, space_type="team", team_id=team.id, name="剧集A")
            db.add(fld)
            await db.flush()

            cvs_main = Canvas(
                user_id=u1.id,
                folder_id=fld.id,
                space_type="team",
                team_id=team.id,
                title="第一集",
            )
            cvs_sib = Canvas(
                user_id=u1.id,
                folder_id=fld.id,
                space_type="team",
                team_id=team.id,
                title="第二集",
            )
            cvs_u2_src = Canvas(
                user_id=u2.id,
                space_type="team",
                team_id=team.id,
                title="队友角色画布",
                settings={
                    "character_cards": [
                        {
                            "id": "chr_u2_src",
                            "name": "外部角色",
                            "description": "红衣剑客",
                            "ark_asset_id": "asset://asset-u2-private-key",
                            "reference_image_urls": ["https://cdn.example.com/sword.png"],
                        }
                    ]
                },
            )
            db.add_all([cvs_main, cvs_sib, cvs_u2_src])
            await db.flush()

            thd = Thread(canvas_id=cvs_main.id, role="reception_desk", title="主对话")
            db.add(thd)
            await db.flush()
            run = AgentRun(
                canvas_id=cvs_main.id,
                thread_id=thd.id,
                goal="角色卡与模板测试",
                status="running",
                state={"run_config": {"requester_user_id": u1.id}, "changeset": []},
            )
            db.add(run)
            await db.flush()

            img1 = await storage.put_bytes(
                TINY_PNG, object_key=f"users/{u1.id}/ref1.png", content_type="image/png"
            )
            img2 = await storage.put_bytes(
                TINY_PNG, object_key=f"users/{u1.id}/ref2.png", content_type="image/png"
            )
            nd_text = CanvasNode(
                canvas_id=cvs_main.id,
                node_type="text",
                title="脚本节点",
                status="done",
                output={"text": "开场镜头脚本"},
            )
            pub_tpl = WorkflowTemplate(
                user_id=u1.id,
                space_type="public",
                name="官方系统模板",
                description="不可改删",
                graph_data={"nodes": [], "edges": []},
            )
            db.add_all([nd_text, pub_tpl])
            await db.commit()

            deps = AgentDeps(
                canvas_id=cvs_main.id,
                thread_id=thd.id,
                run_id=run.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                aliases=AliasRegistry([nd_text]),
                requester_user_id=u1.id,
                attachments=[
                    {"name": "ref1.png", "url": img1.public_url, "mime_type": "image/png"},
                    {"name": "ref2.png", "url": img2.public_url, "mime_type": "image/png"},
                ],
            )

            # 3a. Create character card via `attachment_index=0` + `aliases`, then incremental add/remove & `card_id` rename!
            r1 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "name": "林小雨",
                        "scope": "project",
                        "aliases": ["小雨", "Rain"],
                        "attachment_index": 0,
                        "description": "短发蓝风衣女主",
                    }
                ],
            )
            assert r1["ok"] is True and r1["succeeded_count"] == 1
            await db.refresh(fld)
            cards_after_create = list((fld.settings or {}).get("character_cards") or [])
            assert len(cards_after_create) == 1
            cid_rain = cards_after_create[0]["id"]
            assert cards_after_create[0]["aliases"] == ["小雨", "Rain"]
            assert cards_after_create[0]["reference_image_urls"] == [img1.public_url]

            # Incremental add img2, remove img1 -> avatar updates to img2; rename by card_id -> no duplicate!
            r2 = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "card_id": cid_rain,
                        "name": "林晚",
                        "scope": "project",
                        "add_reference_image_urls": [img2.public_url],
                        "remove_reference_image_urls": [img1.public_url],
                    },
                    {
                        "op": "upsert_character_card",
                        "copy_from_card_id": "chr_u2_src",
                        "from_canvas_id": cvs_u2_src.id,
                        "scope": "canvas",
                    },
                ],
            )
            assert r2["ok"] is True and r2["succeeded_count"] == 2
            await db.refresh(fld)
            cards_after_rename = list((fld.settings or {}).get("character_cards") or [])
            assert len(cards_after_rename) == 1  # No duplicate card!
            assert cards_after_rename[0]["id"] == cid_rain
            assert cards_after_rename[0]["name"] == "林晚"
            assert cards_after_rename[0]["reference_image_urls"] == [img2.public_url]
            assert cards_after_rename[0]["avatar_url"] == img2.public_url

            # Cross-user copied card stripped teammate's personal `ark_asset_id`!
            await db.refresh(cvs_main)
            copied_cards = list((cvs_main.settings or {}).get("character_cards") or [])
            assert len(copied_cards) == 1
            assert copied_cards[0]["name"] == "外部角色"
            assert copied_cards[0].get("ark_asset_id") is None

            # 3b. `delete_character_card` HITL -> confirm -> broadcasts to sibling canvas -> revert restores!
            published.clear()
            r_del_c = await execute_canvas_ops_batch(
                deps=deps,
                ops=[{"op": "delete_character_card", "card_id": cid_rain, "scope": "project"}],
            )
            assert r_del_c["ok"] is True and len(deps.pending_confirmations) == 1
            char_cfm = deps.pending_confirmations[-1]
            assert char_cfm["kind"] == "delete_character_cards"

            run.status = "completed"
            run.state = {
                **dict(run.state or {}),
                "changeset": list(deps.changeset),
                "pending_confirmations": list(deps.pending_confirmations),
            }
            await db.commit()

            cfm_char_res = await execute_confirmed_delete(
                db=db, run=run, request_id=char_cfm["request_id"], approve=True, actor_user_id=u1.id
            )
            assert cfm_char_res["kind"] == "delete_character_cards"
            assert cfm_char_res["deleted_count"] == 1
            await db.refresh(fld)
            assert (fld.settings or {}).get("character_cards") == []
            assert any(cid == cvs_sib.id and ev_t == "canvas.character_cards.updated" for cid, ev_t, _ in published)

            # 3c. Template CRUD: save -> overwrite (reverts to original, doesn't delete!) -> update -> HITL delete -> revert
            run_tpl = AgentRun(
                canvas_id=cvs_main.id,
                thread_id=thd.id,
                goal="模板测试",
                status="running",
                state={"run_config": {"requester_user_id": u1.id}, "changeset": []},
            )
            db.add(run_tpl)
            await db.commit()

            deps_tpl = AgentDeps(
                canvas_id=cvs_main.id,
                thread_id=thd.id,
                run_id=run_tpl.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                aliases=AliasRegistry([nd_text]),
                requester_user_id=u1.id,
            )
            r_save = await execute_canvas_ops_batch(
                deps=deps_tpl,
                ops=[{"op": "save_template", "name": "初版模板", "description": "V1描述"}],
            )
            assert r_save["ok"] is True
            tpl_id = next(e["template_id"] for e in deps_tpl.changeset if e.get("kind") == "save_template")

            # Test REST `PATCH /api/v1/library/templates/{id}` & public 403 protection
            tok_u1 = create_access_token(u1.id)
            h_u1 = {"Authorization": f"Bearer {tok_u1}"}
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
                r_patch = await client.patch(
                    f"/api/v1/library/templates/{tpl_id}",
                    headers=h_u1,
                    json={"name": "REST改名模板", "description": "REST新描述"},
                )
                assert r_patch.status_code == 200
                assert r_patch.json()["name"] == "REST改名模板"

                r_pub_patch = await client.patch(
                    f"/api/v1/library/templates/{pub_tpl.id}",
                    headers=h_u1,
                    json={"name": "篡改官方"},
                )
                assert r_pub_patch.status_code == 403

                r_pub_del = await client.delete(
                    f"/api/v1/library/templates/{pub_tpl.id}", headers=h_u1
                )
                assert r_pub_del.status_code == 403

            # Overwrite template + update_template + delete_templates HITL on a fresh run -> revert keeps original template!
            run_tpl2 = AgentRun(
                canvas_id=cvs_main.id,
                thread_id=thd.id,
                goal="覆盖与删除模板",
                status="running",
                state={"run_config": {"requester_user_id": u1.id}, "changeset": []},
            )
            db.add(run_tpl2)
            await db.commit()
            deps_tpl2 = AgentDeps(
                canvas_id=cvs_main.id,
                thread_id=thd.id,
                run_id=run_tpl2.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                aliases=AliasRegistry([nd_text]),
                requester_user_id=u1.id,
            )
            r_ow = await execute_canvas_ops_batch(
                deps=deps_tpl2,
                ops=[
                    {
                        "op": "save_template",
                        "overwrite_template_id": tpl_id,
                        "name": "覆盖版模板",
                        "description": "V2描述",
                    },
                    {"op": "update_template", "template_id": tpl_id, "name": "最终版模板"},
                    {"op": "delete_templates", "template_ids": [tpl_id, pub_tpl.id]},
                ],
            )
            assert r_ow["ok"] is True
            assert len(deps_tpl2.pending_confirmations) == 1
            tpl_cfm = deps_tpl2.pending_confirmations[0]
            assert tpl_cfm["template_ids"] == [tpl_id]  # public template excluded!

            run_tpl2.status = "completed"
            run_tpl2.state = {
                **dict(run_tpl2.state or {}),
                "changeset": list(deps_tpl2.changeset),
                "pending_confirmations": list(deps_tpl2.pending_confirmations),
            }
            await db.commit()

            res_del_tpl = await execute_confirmed_delete(
                db=db, run=run_tpl2, request_id=tpl_cfm["request_id"], approve=True, actor_user_id=u1.id
            )
            assert res_del_tpl["kind"] == "delete_templates"
            assert res_del_tpl["deleted_count"] == 1
            assert await db.get(WorkflowTemplate, tpl_id) is None

            # Revert run_tpl2 -> re-creates tpl_id AND restores pre-overwrite name `"REST改名模板"`!
            rev_tpl = await revert_run_changeset(db=db, run=run_tpl2)
            assert rev_tpl["reverted"] >= 3
            restored_tpl = await db.get(WorkflowTemplate, tpl_id)
            assert restored_tpl is not None
            assert restored_tpl.name == "REST改名模板"

            # 3d. Reverting a run with empty changeset & still-pending confirmation cancels zombie card!
            published.clear()
            zombie_run = AgentRun(
                canvas_id=cvs_main.id,
                thread_id=thd.id,
                goal="空变更待确认",
                status="completed",
                state={
                    "changeset": [],
                    "pending_confirmations": [
                        {
                            "request_id": "cfm_zombie",
                            "kind": "delete_templates",
                            "template_ids": [tpl_id],
                            "titles": ["REST改名模板"],
                            "status": "pending",
                        }
                    ],
                },
            )
            db.add(zombie_run)
            await db.commit()
            await revert_run_changeset(db=db, run=zombie_run)
            await db.refresh(zombie_run)
            assert zombie_run.state["pending_confirmations"][0]["status"] == "cancelled"
            assert any(
                ev_t == "agent.confirm.resolved" and d.get("cancelled") is True
                for _, ev_t, d in published
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()
