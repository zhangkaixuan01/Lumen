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


@pytest.mark.asyncio
async def test_deep_review_p0_p1_p2_hardening_and_alias_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers P0/P1/P2 fixes from the deep review:
    - P0-1: Blackboard `card_id:chr_` + handler `id` synonym + no duplicate card on rename
    - P0-2: Alias lookup in upsert/delete/generate + project-card update without shadowing
    - P0-4: Revert after `before_canvas_id` deleted doesn't raise FK IntegrityError
    - P0-5: `_merge_changesets` never clobbers distinct `entry_id` entries
    - P0-6: `is_pure_structural_canvas_goal` returns False for library/character/template & attachments
    - P0-8: HITL guardrail text + `folded_action_log` updated on confirm & reject
    - P1 #7: `GET /assets?saved_only=true` preserves older saved assets past >350 history items
    - P1 #9b/#9d/#10a/#10b: Rejecting project card delete after perm revoke; personal SSE tagging;
      foreign manager partial revert keeps requester's skipped changes revertible; rename collision diff revert
    - P1 #11/#12: Template `tags` CRUD + search_workspace + revert + generic list-all queries
    """
    from app.agents.ops.changeset import _revert_character_cards_diff
    from app.agents.tools.generation_tools import _resolve_item_character_ids
    from app.orchestration.lease import _merge_changesets
    from app.providers.deepseek.llm import is_pure_structural_canvas_goal

    # P0-5: _merge_changesets preserves distinct entry_id items sharing fallback key
    merged_cs = _merge_changesets(
        [{"entry_id": "mem_1", "kind": "update_asset", "asset_id": "ast_1"}],
        [{"entry_id": "db_1", "kind": "update_asset", "asset_id": "ast_2"}],
    )
    assert {e["entry_id"] for e in merged_cs} == {"mem_1", "db_1"}

    # P0-6: structural goal guard rejects library/character/template & attachment turns
    assert is_pure_structural_canvas_goal("把小雨改名叫林雨，再把这张图加进她的参考图里") is False
    assert is_pure_structural_canvas_goal("把这个素材移到产品目录") is False
    assert is_pure_structural_canvas_goal("帮我删掉那个测试模板") is False
    assert is_pure_structural_canvas_goal("帮我把节点排整齐", has_attachments=True) is False

    # P1 #10b: _revert_character_cards_diff avoids creating duplicate id/name on rename collision
    collided_cards, was_conflicted = _revert_character_cards_diff(
        [
            {"id": "chr_b", "name": "小明"},
            {"id": "chr_a", "name": "林晚"},
        ],
        {
            "card_id": "chr_a",
            "before_card": {"id": "chr_a", "name": "小明"},
        },
    )
    assert was_conflicted is True
    assert len(collided_cards) == 2
    assert {c["id"] for c in collided_cards} == {"chr_a", "chr_b"}
    assert {c["name"] for c in collided_cards} == {"小明", "林晚"}

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'deep_review_p0_p2.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    storage = LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://localhost:8000/static/storage",
        )
    )
    published: list[tuple[str, str, dict[str, Any]]] = []

    async def _fake_publish(canvas_id: str, event: CanvasEvent) -> str:
        published.append((canvas_id, str(event.type), dict(event.data or {})))
        return "1-0"

    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", _fake_publish)
    monkeypatch.setattr("app.agents.ops.changeset._safe_publish", _fake_publish)

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with session_factory() as db:
            u1 = User(username="dr_u1", password_hash="x", nickname="创作者")
            u2 = User(username="dr_u2", password_hash="x", nickname="团队长")
            db.add_all([u1, u2])
            await db.flush()

            team = Team(name="审校团队", owner_id=u2.id)
            db.add(team)
            await db.flush()
            db.add_all([
                TeamMember(team_id=team.id, user_id=u2.id, role="owner"),
                TeamMember(team_id=team.id, user_id=u1.id, role="member"),
            ])

            fld = CanvasFolder(
                name="长篇剧集",
                user_id=u1.id,
                space_type="personal",
                settings={
                    "character_cards": [
                        {
                            "id": "chr_rain",
                            "name": "林小雨",
                            "aliases": ["小雨", "女主"],
                            "role_tag": "主角",
                            "description": "雨夜短发侦探",
                            "reference_image_urls": ["https://example.com/rain.png"],
                        }
                    ]
                },
            )
            db.add(fld)
            await db.flush()

            cvs_proj = Canvas(
                title="第1集",
                user_id=u1.id,
                folder_id=fld.id,
                space_type="personal",
                settings={},
            )
            cvs_temp = Canvas(title="将被删画布", user_id=u1.id, space_type="personal", settings={})
            cvs_team = Canvas(
                title="团队协作画布",
                user_id=u2.id,
                space_type="team",
                team_id=team.id,
                settings={},
            )
            db.add_all([cvs_proj, cvs_temp, cvs_team])
            await db.flush()

            # P0-1: Blackboard emits card_id:chr_rain
            merged = merge_character_cards(
                fld.settings["character_cards"], [], include_scope=True
            )
            bb = render_character_cards_blackboard(merged)
            assert "card_id:chr_rain" in bb

            # P0-2: _resolve_item_character_ids resolves alias `"小雨"` -> `"chr_rain"`
            nd_gen = CanvasNode(
                canvas_id=cvs_proj.id,
                node_type="image",
                title="镜1",
                status="idle",
                position_x=0.0,
                position_y=0.0,
                config={"prompt": "@小雨 站在街头"},
            )
            db.add(nd_gen)
            await db.flush()
            resolved_ids = _resolve_item_character_ids(
                raw_item={"character_ids": ["小雨"]},
                nd=nd_gen,
                prompt_val="站在街头",
                params_val={},
                explicit_cids=[],
                cards=merged,
                batch_len=1,
            )
            assert resolved_ids == ["chr_rain"]

            # P0-1 & P0-2: Update project card via `id` synonym + `alias` singular, then by alias without scope
            run_chr = AgentRun(canvas_id=cvs_proj.id, goal="改名角色", status="running", state={})
            db.add(run_chr)
            await db.flush()
            deps_chr = AgentDeps(
                canvas_id=cvs_proj.id,
                run_id=run_chr.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                aliases=AliasRegistry([nd_gen]),
                requester_user_id=u1.id,
            )
            r_chr = await execute_canvas_ops_batch(
                deps=deps_chr,
                ops=[
                    {
                        "op": "upsert_character_card",
                        "id": "chr_rain",
                        "name": "林雨",
                        "alias": "阿雨",
                    },
                    {
                        "op": "upsert_character_card",
                        "name": "阿雨",
                        "role_tag": "双女主",
                    },
                ],
            )
            assert r_chr["ok"] is True
            assert "[card_id=chr_rain]" in r_chr["results_text"]
            await db.refresh(fld)
            await db.refresh(cvs_proj)
            # Updated in-place on project folder — zero shadowing canvas duplicates!
            assert len(fld.settings["character_cards"]) == 1
            assert fld.settings["character_cards"][0]["id"] == "chr_rain"
            assert fld.settings["character_cards"][0]["name"] == "林雨"
            assert "阿雨" in fld.settings["character_cards"][0]["aliases"]
            assert fld.settings["character_cards"][0]["role_tag"] == "双女主"
            assert not (cvs_proj.settings or {}).get("character_cards")

            # P1 #12: generic query="角色" returns all characters (not empty!)
            out_chars = await search_workspace(
                _DummyCtx(deps_chr), scope="characters", query="角色"
            )
            assert "@林雨" in out_chars

            # P0-4: Move asset off `cvs_temp`, delete `cvs_temp`, then revert -> no FK crash!
            stored_img = await storage.put_bytes(
                TINY_PNG, object_key=f"users/{u1.id}/moved.png", content_type="image/png"
            )
            ast_moved = Asset(
                canvas_id=cvs_temp.id,
                media_type="image",
                storage_provider="local",
                object_key=stored_img.object_key,
                public_url=stored_img.public_url,
                meta={"user_id": u1.id, "saved": True, "space_type": "personal", "title": "旧图"},
            )
            db.add(ast_moved)
            await db.flush()

            run_mv = AgentRun(canvas_id=cvs_proj.id, goal="移动素材", status="running", state={})
            db.add(run_mv)
            await db.flush()
            deps_mv = AgentDeps(
                canvas_id=cvs_proj.id,
                run_id=run_mv.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                aliases=AliasRegistry([nd_gen]),
                requester_user_id=u1.id,
            )
            r_mv = await execute_canvas_ops_batch(
                deps=deps_mv,
                ops=[
                    {
                        "op": "update_asset",
                        "id": ast_moved.id,
                        "name": "团队新图",
                        "space": "team",
                        "team_id": team.id,
                    }
                ],
            )
            assert r_mv["ok"] is True
            # SSE event carries space_type & requester_user_id
            assert any(
                ev_t == "library.assets.updated"
                and d.get("space_type") == "team"
                and d.get("requester_user_id") == u1.id
                for _, ev_t, d in published
            )
            run_mv.status = "completed"
            run_mv.state = {"changeset": list(deps_mv.changeset)}
            # Delete the original canvas before reverting!
            await db.delete(cvs_temp)
            await db.commit()

            rev_mv = await revert_run_changeset(db=db, run=run_mv, actor_user_id=u1.id)
            assert rev_mv["reverted"] >= 1
            await db.refresh(ast_moved)
            assert ast_moved.canvas_id is None  # did NOT crash with FK violation!
            assert ast_moved.meta["title"] == "旧图"
            assert ast_moved.meta["space_type"] == "personal"

            # P0-8 & P1 #9b: Delete confirmation guardrail + folded_action_log update + reject with revoked folder perm
            thd = Thread(canvas_id=cvs_proj.id, title="确认线程")
            db.add(thd)
            await db.flush()
            msg_cfm = Message(
                thread_id=thd.id,
                sender_role="assistant",
                content="请确认删除",
                metadata_json={"run_id": "", "folded_action_log": "已向用户弹出删除确认卡片"},
            )
            db.add(msg_cfm)
            await db.flush()

            run_del = AgentRun(
                canvas_id=cvs_proj.id, thread_id=thd.id, goal="删角色", status="running", state={}
            )
            db.add(run_del)
            await db.flush()
            msg_cfm.metadata_json = {
                "run_id": run_del.id,
                "folded_action_log": "已向用户弹出删除确认卡片",
            }
            deps_del = AgentDeps(
                canvas_id=cvs_proj.id,
                run_id=run_del.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                aliases=AliasRegistry([nd_gen]),
                requester_user_id=u1.id,
            )
            r_del = await execute_canvas_ops_batch(
                deps=deps_del,
                ops=[{"op": "delete_character_card", "name": "阿雨"}],
            )
            assert r_del["ok"] is True
            assert "严禁称「已删除」" in r_del["results_text"]
            assert len(deps_del.pending_confirmations) == 1
            cfm_id = deps_del.pending_confirmations[0]["request_id"]
            run_del.status = "completed"
            run_del.state = {
                "changeset": list(deps_del.changeset),
                "pending_confirmations": list(deps_del.pending_confirmations),
            }
            await db.commit()

            # Even if folder owner changed (u1 loses edit permission), rejecting (approve=False) succeeds!
            fld.user_id = u2.id
            await db.commit()
            rej_res = await execute_confirmed_delete(
                db=db, run=run_del, request_id=cfm_id, approve=False, actor_user_id=u1.id
            )
            assert rej_res["approved"] is False
            assert rej_res["deleted_count"] == 0
            await db.refresh(msg_cfm)
            assert "已取消" in (msg_cfm.metadata_json or {}).get("folded_action_log", "")

            # P1 #11: Template tags CRUD (save_template + update_template + search_workspace + revert)
            run_tag = AgentRun(canvas_id=cvs_proj.id, goal="模板标签", status="running", state={})
            db.add(run_tag)
            await db.flush()
            deps_tag = AgentDeps(
                canvas_id=cvs_proj.id,
                run_id=run_tag.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                aliases=AliasRegistry([nd_gen]),
                requester_user_id=u1.id,
            )
            r_tag = await execute_canvas_ops_batch(
                deps=deps_tag,
                ops=[
                    {
                        "op": "save_template",
                        "title": "分镜模板A",
                        "desc": "初始描述",
                        "tags": ["分镜", "雨夜"],
                    }
                ],
            )
            assert r_tag["ok"] is True
            tpl_row = (
                await db.execute(
                    select(WorkflowTemplate).where(WorkflowTemplate.user_id == u1.id)
                )
            ).scalars().first()
            assert tpl_row is not None
            assert tpl_row.graph_data.get("tags") == ["分镜", "雨夜"]

            run_tag2 = AgentRun(canvas_id=cvs_proj.id, goal="改模板标签", status="running", state={})
            db.add(run_tag2)
            await db.flush()
            deps_tag2 = AgentDeps(
                canvas_id=cvs_proj.id,
                run_id=run_tag2.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                aliases=AliasRegistry([nd_gen]),
                requester_user_id=u1.id,
            )
            r_tag2 = await execute_canvas_ops_batch(
                deps=deps_tag2,
                ops=[
                    {
                        "op": "update_template",
                        "id": tpl_row.id,
                        "desc": "更新描述",
                        "tags": ["悬疑", "短片"],
                    }
                ],
            )
            assert r_tag2["ok"] is True
            await db.refresh(tpl_row)
            assert tpl_row.graph_data.get("tags") == ["悬疑", "短片"]

            tpl_search = await search_workspace(
                _DummyCtx(deps_tag2), scope="templates", query="悬疑"
            )
            assert "分镜模板A" in tpl_search
            assert "悬疑" in tpl_search

            run_tag2.status = "completed"
            run_tag2.state = {"changeset": list(deps_tag2.changeset)}
            await db.commit()
            await revert_run_changeset(db=db, run=run_tag2, actor_user_id=u1.id)
            await db.refresh(tpl_row)
            assert tpl_row.graph_data.get("tags") == ["分镜", "雨夜"]

            # P1 #7: Older saved asset does NOT vanish behind 350 newer unsaved history rows
            from datetime import UTC, datetime, timedelta

            old_time = datetime.now(UTC) - timedelta(days=5)
            old_saved = Asset(
                canvas_id=cvs_proj.id,
                media_type="image",
                storage_provider="local",
                object_key=f"users/{u1.id}/old_saved.png",
                public_url=f"/static/storage/users/{u1.id}/old_saved.png",
                meta={"user_id": u1.id, "saved": True, "space_type": "personal", "title": "远古珍藏素材"},
                created_at=old_time,
            )
            db.add(old_saved)
            db.add_all(
                [
                    Asset(
                        canvas_id=cvs_proj.id,
                        media_type="image",
                        storage_provider="local",
                        object_key=f"users/{u1.id}/hist_{i}.png",
                        public_url=f"/static/storage/users/{u1.id}/hist_{i}.png",
                        meta={"user_id": u1.id, "saved": False, "space_type": "personal", "title": f"历史{i}"},
                    )
                    for i in range(350)
                ]
            )
            await db.commit()

            token_u1 = create_access_token(u1.id)
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                resp_saved = await client.get(
                    "/api/v1/assets",
                    params={"saved_only": "true", "space_type": "personal", "limit": 80},
                    headers={"Authorization": f"Bearer {token_u1}"},
                )
                assert resp_saved.status_code == 200
                titles = [item["title"] for item in resp_saved.json()]
                assert "远古珍藏素材" in titles

            # P1 #10a: Foreign manager reverting mixed run does NOT lock out requester's skipped private changes
            ast_priv = Asset(
                canvas_id=None,
                media_type="image",
                storage_provider="local",
                object_key=f"users/{u1.id}/priv.png",
                public_url=f"/static/storage/users/{u1.id}/priv.png",
                meta={"user_id": u1.id, "saved": True, "space_type": "personal", "title": "私密图"},
            )
            db.add(ast_priv)
            await db.flush()
            nd_team = CanvasNode(
                canvas_id=cvs_team.id,
                node_type="text",
                title="团队节点",
                status="done",
                position_x=0.0,
                position_y=0.0,
                output={"text": "hello"},
            )
            db.add(nd_team)
            await db.flush()
            mixed_run = AgentRun(
                canvas_id=cvs_team.id,
                goal="混合操作",
                status="completed",
                state={
                    "requester_user_id": u1.id,
                    "changeset": [
                        {"entry_id": "e_nd", "kind": "create_node", "node_id": nd_team.id},
                        {
                            "entry_id": "e_ast",
                            "kind": "update_asset",
                            "asset_id": ast_priv.id,
                            "before_meta": {
                                "user_id": u1.id,
                                "saved": True,
                                "space_type": "personal",
                                "title": "原私密图",
                            },
                            "before_canvas_id": None,
                        },
                    ],
                },
            )
            db.add(mixed_run)
            await db.commit()

            # Team owner u2 reverts -> reverts team node, skips u1's private asset, does NOT mark run reverted!
            rev_u2 = await revert_run_changeset(db=db, run=mixed_run, actor_user_id=u2.id)
            assert rev_u2["reverted"] == 1
            await db.refresh(mixed_run)
            assert mixed_run.state.get("reverted") is not True
            assert "e_nd" in (mixed_run.state.get("reverted_entry_ids") or [])
            await db.refresh(ast_priv)
            assert ast_priv.meta["title"] == "私密图"

            # Now requester u1 reverts -> skips already-reverted e_nd, restores private asset, marks reverted!
            rev_u1 = await revert_run_changeset(db=db, run=mixed_run, actor_user_id=u1.id)
            assert rev_u1["reverted"] == 1
            await db.refresh(ast_priv)
            assert ast_priv.meta["title"] == "原私密图"
            await db.refresh(mixed_run)
            assert mixed_run.state.get("reverted") is True
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()
