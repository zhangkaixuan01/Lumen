"""Comprehensive backend performance & safety regression test suite."""

from __future__ import annotations

import asyncio
import gc
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from sqlalchemy import delete, event, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry
from app.agents.context import build_thread_history_messages
from app.agents.deps import AgentDeps, RunCostTracker
from app.agents.ops.batch_executor import _delete_or_expunge, execute_canvas_ops_batch
from app.api.deps import has_canvas_access, invalidate_perm_cache, resolve_canvas_access
from app.core.config import Settings
from app.core.database import get_db, release_readonly_tx
from app.core.pricing import estimate_tokens_from_text
from app.main import app
from app.models import Base
from app.models.audit import UsageAuditLog
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.collaboration import EditPermissionGrant
from app.models.folder import CanvasFolder
from app.models.team import Team, TeamMember
from app.models.thread import Message, Thread
from app.models.user import User
from app.providers.registry import ModelRegistry
from app.storage.local import LocalStorageProvider


async def _async_val(val: Any) -> Any:
    return val


async def _make_isolated_db(tmp_path: Path, filename: str) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    db_file = tmp_path / filename
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    return engine, maker


async def _register_user(
    client: AsyncClient,
    *,
    username: str,
    nickname: str = "PerfTester",
    password: str = "password123",
) -> tuple[str, dict[str, str]]:
    res = await client.post(
        "/api/v1/auth/register",
        json={"nickname": nickname, "username": username, "password": password},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return str(body["user"]["id"]), {"Authorization": f"Bearer {body['access_token']}"}


class _FakeArqPool:
    def __init__(self) -> None:
        self.jobs: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> None:
        self.jobs.append((args, kwargs))


def _extract_model_messages_text(msgs: list[Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for msg in msgs:
        if isinstance(msg, ModelRequest):
            parts = [str(p.content) for p in msg.parts if isinstance(p, UserPromptPart)]
            out.append(("user", "\n".join(parts)))
        elif isinstance(msg, ModelResponse):
            parts = [p.content for p in msg.parts if isinstance(p, TextPart)]
            out.append(("assistant", "\n".join(parts)))
    return out


# 1. GZip compresses large JSON responses & never compresses/buffers text/event-stream SSE
@pytest.mark.asyncio
async def test_gzip_compresses_large_json_and_skips_sse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "gzip_sse.db")

    async def _override_db():
        async with maker() as s:
            yield s

    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", lambda _cid: _async_val("0-0"))
    monkeypatch.setattr(
        "app.api.v1.events._is_user_revocation_flagged",
        lambda _uid, _ts: _async_val(False),
    )

    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            _, headers = await _register_user(client, username="gzipuser01")
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "GZip Compression Canvas"},
                    headers=headers,
                )
            ).json()
            cid = cvs["id"]

            # Populate enough nodes/text so bootstrap JSON comfortably exceeds 2 KB
            for i in range(6):
                r_nd = await client.post(
                    f"/api/v1/canvases/{cid}/nodes",
                    json={
                        "node_type": "text",
                        "title": f"分镜脚本节点_{i}",
                        "summary": f"这是一个用于测试 GZip 压缩的长文本分镜摘要段落 {i} " * 25,
                        "config": {"prompt": f"Cinematic neon street shot {i} " * 20},
                    },
                    headers=headers,
                )
                assert r_nd.status_code == 201

            boot_resp = await client.get(
                f"/api/v1/canvases/{cid}/bootstrap",
                headers={**headers, "Accept-Encoding": "gzip"},
            )
            assert boot_resp.status_code == 200
            assert boot_resp.headers.get("content-encoding") == "gzip"
            assert "accept-encoding" in (boot_resp.headers.get("vary") or "").lower()
            # Decompressed payload is > 2 KB and actually compressed smaller on the wire
            assert len(boot_resp.content) > 2048
            wire_len = int(boot_resp.headers["content-length"])
            assert wire_len < len(boot_resp.content)
            decoded = boot_resp.json()
            assert decoded["canvas"]["id"] == cid
            assert len(decoded["canvas"]["nodes"]) == 6

            # SSE stream with a >2 KB payload must NOT be gzip-compressed or buffered
            large_text = "S" * 3000

            async def _fake_large_sse(_cid: str, last_event_id: str = "$"):
                yield (
                    "1800-1",
                    {
                        "type": "canvas.patch",
                        "canvas_id": cid,
                        "data": {"blob": large_text},
                    },
                )

            monkeypatch.setattr("app.api.v1.events.stream_canvas_events", _fake_large_sse)
            sse_resp = await client.get(
                f"/api/v1/canvases/{cid}/events",
                headers={**headers, "Accept-Encoding": "gzip"},
            )
            assert sse_resp.status_code == 200
            assert "text/event-stream" in (sse_resp.headers.get("content-type") or "")
            assert "content-encoding" not in sse_resp.headers
            assert ": connected\n\n" in sse_resp.text
            assert "id: 1800-1\nevent: canvas.patch\n" in sse_resp.text
            assert large_text in sse_resp.text
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# 2. release_readonly_tx releases clean read transactions without expiring ORM state & skips dirty/nested ones
@pytest.mark.asyncio
async def test_release_readonly_tx_preserves_orm_and_skips_dirty(tmp_path: Path) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "readonly_tx.db")
    try:
        async with maker() as seed_db:
            seed_db.add(User(username="rotester01", nickname="OriginalNick", password_hash="x"))
            await seed_db.commit()

        # 2a. Clean read-only session: released cleanly, ORM attributes readable without MissingGreenlet
        async with maker() as db:
            user = await db.scalar(select(User).where(User.username == "rotester01"))
            assert user is not None
            assert db.in_transaction()

            released = await release_readonly_tx(db)
            assert released is True
            assert not db.in_transaction()
            # Accessing ORM attributes immediately after release must NOT raise MissingGreenlet
            assert user.username == "rotester01"
            assert user.nickname == "OriginalNick"
            # Calling again outside a transaction is a clean no-op returning False
            assert await release_readonly_tx(db) is False

        # 2b. Dirty session: skipped (returns False) and uncommitted change is NOT committed
        async with maker() as db:
            user2 = await db.scalar(select(User).where(User.username == "rotester01"))
            assert user2 is not None
            user2.nickname = "changed"
            assert db.in_transaction()
            assert user2 in db.dirty

            released_dirty = await release_readonly_tx(db)
            assert released_dirty is False
            assert db.in_transaction()

            # Separate session must still see original committed nickname
            async with maker() as verify_db:
                fresh = await verify_db.scalar(select(User).where(User.username == "rotester01"))
                assert fresh is not None
                assert fresh.nickname == "OriginalNick"

            await db.rollback()

        # 2c. Pending new object or nested savepoint transaction: also skipped safely
        async with maker() as db:
            await db.scalar(select(User).where(User.username == "rotester01"))
            async with db.begin_nested():
                assert await release_readonly_tx(db) is False
            db.add(User(username="unflushed01", nickname="New", password_hash="x"))
            assert await release_readonly_tx(db) is False
            await db.rollback()
    finally:
        await engine.dispose()


# 3. estimate_tokens_from_text handles empty/None, ASCII/CJK/mixed accuracy, and 200K-char latency guard
def test_estimate_tokens_from_text_empty_accuracy_and_speed() -> None:
    assert estimate_tokens_from_text("") == 0
    assert estimate_tokens_from_text(None) == 0
    assert estimate_tokens_from_text("a") == 1

    # Pure ASCII: 1200 chars * 0.30 = 360
    pure_ascii = "hello world " * 100
    tok_ascii = estimate_tokens_from_text(pure_ascii)
    assert tok_ascii == 360
    assert 300 <= tok_ascii <= 420

    # Pure CJK: 800 chars * 0.74 = 592
    pure_cjk = "影视分镜制作指南" * 100
    tok_cjk = estimate_tokens_from_text(pure_cjk)
    assert tok_cjk == 592
    assert 500 <= tok_cjk <= 680

    # Mixed ASCII + CJK
    mixed_unit = "Shot 01: 雨夜霓虹街道 cinematic 4K 镜头推进 "
    mixed = mixed_unit * 50
    tok_mixed = estimate_tokens_from_text(mixed)
    expected_ascii = len(mixed.encode("ascii", "ignore"))
    expected_non_ascii = len(mixed) - expected_ascii
    assert tok_mixed == int(expected_non_ascii * 0.74 + expected_ascii * 0.30)
    assert int(len(mixed) * 0.30) < tok_mixed < int(len(mixed) * 0.74)

    # Performance guard: 200,000-char mixed string via C-level ascii encode must stay fast
    # across fast desktops (~2 ms) and CPU-throttled 1-vCPU CI VMs (< 250 ms; O(N) loop is >1,500 ms).
    big_text = ("Lumen AI 分镜脚本 16:9 画面光影与运镜控制 " * 10_000)[:200_000]
    assert len(big_text) == 200_000
    _ = estimate_tokens_from_text(big_text)  # warmup
    samples_ms: list[float] = []
    big_tokens = 0
    for _ in range(3):
        t0 = time.perf_counter()
        big_tokens = estimate_tokens_from_text(big_text)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    elapsed_ms = min(samples_ms)
    assert big_tokens > 60_000
    assert elapsed_ms < 250.0, f"estimate_tokens_from_text took {elapsed_ms:.2f} ms (expected < 250 ms)"


# 4. Zone-3 KV-cache snapshot invariance after node rename, group deletion, and ungrouping
@pytest.mark.asyncio
async def test_zone3_kv_cache_snapshot_invariance_after_rename_delete_ungroup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "zone3_kv.db")
    fake_arq = _FakeArqPool()

    async def _override_db():
        async with maker() as s:
            yield s

    monkeypatch.setattr("app.api.v1.runs.require_user_credentials_for_generation", lambda *_a, **_kw: None)
    monkeypatch.setattr("app.api.v1.runs.schedule_auto_title_generation", lambda *_a, **_kw: None)
    monkeypatch.setattr("app.api.v1.runs.clear_run_cancelled", lambda _rid: _async_val(None))
    monkeypatch.setattr("app.api.v1.runs.get_arq_pool", lambda: _async_val(fake_arq))
    monkeypatch.setattr("app.api.v1.runs._safe_publish", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr("app.api.v1.runs.is_run_lease_held", lambda *_a, **_kw: _async_val(False))

    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            _, headers = await _register_user(client, username="kvcache01")
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "KV Cache Stability Canvas"},
                    headers=headers,
                )
            ).json()
            cid = cvs["id"]
            main_tid = cvs["threads"][0]["id"]
            second_thread = (
                await client.post(
                    f"/api/v1/canvases/{cid}/threads",
                    json={"title": "独立分支对话"},
                    headers=headers,
                )
            ).json()
            second_tid = second_thread["id"]

            # Create 1 normal node + 2 group nodes (one will be deleted, one will be ungrouped)
            normal_nd = (
                await client.post(
                    f"/api/v1/canvases/{cid}/nodes",
                    json={"node_type": "image", "title": "原版雨夜海报"},
                    headers=headers,
                )
            ).json()
            grp_del = (
                await client.post(
                    f"/api/v1/canvases/{cid}/nodes",
                    json={
                        "node_type": "text",
                        "title": "第一幕分组",
                        "config": {"is_group": True, "member_node_ids": [normal_nd["id"]]},
                    },
                    headers=headers,
                )
            ).json()
            grp_ungroup = (
                await client.post(
                    f"/api/v1/canvases/{cid}/nodes",
                    json={
                        "node_type": "text",
                        "title": "第二幕分组",
                        "config": {"is_group": True, "member_node_ids": []},
                    },
                    headers=headers,
                )
            ).json()

            # Turn 1 (main thread): selects normal + 2 groups AND annotates normal node WITHOUT target_node_title
            r1 = await client.post(
                f"/api/v1/canvases/{cid}/runs",
                json={
                    "thread_id": main_tid,
                    "message": "请把选中节点和圈选区域的霓虹灯光调暖一些",
                    "selected_node_ids": [normal_nd["id"], grp_del["id"], grp_ungroup["id"]],
                    "annotations": [
                        {
                            "kind": "region",
                            "target_node_id": normal_nd["id"],
                            "note": "右上角霓虹灯牌",
                        }
                    ],
                },
                headers=headers,
            )
            assert r1.status_code == 202, r1.text
            msg1_id = r1.json()["message_id"]

            # Turn 2 (second thread): selects ONLY the normal node (no groups) -> selected_group_ids MUST persist as []
            r2 = await client.post(
                f"/api/v1/canvases/{cid}/runs",
                json={
                    "thread_id": second_tid,
                    "message": "单独微调这张海报的色彩对比",
                    "selected_node_ids": [normal_nd["id"]],
                    "annotations": [],
                },
                headers=headers,
            )
            assert r2.status_code == 202, r2.text
            msg2_id = r2.json()["message_id"]

        # Verify persisted snapshot metadata AND capture Zone-3 history BEFORE mutations
        async with maker() as db:
            m1 = await db.get(Message, msg1_id)
            m2 = await db.get(Message, msg2_id)
            assert m1 is not None and m2 is not None

            meta1 = dict(m1.metadata_json or {})
            assert meta1["selected_node_titles"] == {
                normal_nd["id"]: "原版雨夜海报",
                grp_del["id"]: "第一幕分组",
                grp_ungroup["id"]: "第二幕分组",
            }
            assert meta1["selected_group_ids"] == [grp_del["id"], grp_ungroup["id"]]
            assert meta1["annotations"][0]["target_node_title"] == "原版雨夜海报"

            meta2 = dict(m2.metadata_json or {})
            assert meta2["selected_node_titles"] == {normal_nd["id"]: "原版雨夜海报"}
            assert "selected_group_ids" in meta2
            assert meta2["selected_group_ids"] == []

            cvs_obj = await db.get(Canvas, cid)
            assert cvs_obj is not None
            hist1_before, _ = await build_thread_history_messages(db=db, canvas=cvs_obj, thread_id=main_tid)
            hist2_before, _ = await build_thread_history_messages(db=db, canvas=cvs_obj, thread_id=second_tid)
            rendered1_before = _extract_model_messages_text(hist1_before)
            rendered2_before = _extract_model_messages_text(hist2_before)
            assert rendered1_before and "「原版雨夜海报」" in rendered1_before[0][1]
            assert "「第一幕分组」" in rendered1_before[0][1]
            assert "「第二幕分组」" in rendered1_before[0][1]
            assert rendered2_before and "「原版雨夜海报」" in rendered2_before[0][1]

            # Mutate live canvas: rename normal node (+ flip to group), delete grp_del, ungroup grp_ungroup
            nd_db = await db.get(CanvasNode, normal_nd["id"])
            g_del_db = await db.get(CanvasNode, grp_del["id"])
            g_ung_db = await db.get(CanvasNode, grp_ungroup["id"])
            assert nd_db is not None and g_del_db is not None and g_ung_db is not None

            nd_db.title = "彻底重命名后的V99节点"
            nd_db.config = {**dict(nd_db.config or {}), "is_group": True}
            flag_modified(nd_db, "config")

            await db.delete(g_del_db)

            g_ung_db.title = "已拆组普通文本节点"
            g_ung_db.config = {"is_group": False}
            flag_modified(g_ung_db, "config")
            await db.commit()

        # Rebuild Zone-3 history in a fresh session -> MUST be byte-for-byte identical!
        async with maker() as db2:
            cvs_obj2 = await db2.get(Canvas, cid)
            assert cvs_obj2 is not None
            hist1_after, _ = await build_thread_history_messages(db=db2, canvas=cvs_obj2, thread_id=main_tid)
            hist2_after, _ = await build_thread_history_messages(db=db2, canvas=cvs_obj2, thread_id=second_tid)
            rendered1_after = _extract_model_messages_text(hist1_after)
            rendered2_after = _extract_model_messages_text(hist2_after)

            assert rendered1_after == rendered1_before
            assert rendered2_after == rendered2_before
            assert "彻底重命名后的V99节点" not in rendered1_after[0][1]
            assert "已拆组普通文本节点" not in rendered1_after[0][1]
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# 5. Bootstrap trimmed versions + lazy GET /versions + server-side PATCH version merge vs explicit replace
@pytest.mark.asyncio
async def test_bootstrap_trimmed_versions_lazy_versions_and_server_side_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "versions_trim.db")

    async def _override_db():
        async with maker() as s:
            yield s

    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", lambda _cid: _async_val("0-0"))
    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            _, headers = await _register_user(client, username="veruser01")
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "Version Trimming Canvas"},
                    headers=headers,
                )
            ).json()
            cid = cvs["id"]

            versions_4 = [
                {"id": "v1", "version": 1, "url": "https://cdn.example.com/v1.png", "prompt": "p1"},
                {"id": "v2", "version": 2, "url": "https://cdn.example.com/v2.png", "prompt": "p2"},
                {"id": "v3", "version": 3, "url": "https://cdn.example.com/v3.png", "prompt": "p3"},
                {"id": "v4", "version": 4, "url": "https://cdn.example.com/v4.png", "prompt": "p4"},
            ]
            nd_res = await client.post(
                f"/api/v1/canvases/{cid}/nodes",
                json={
                    "node_type": "image",
                    "title": "多版本概念图",
                    "status": "done",
                    "output": {
                        "url": "https://cdn.example.com/v3.png",
                        "active_version_id": "v3",
                        "active_version": 3,
                        "versions": versions_4,
                    },
                },
                headers=headers,
            )
            assert nd_res.status_code == 201
            nid = nd_res.json()["id"]

            # 5a. GET /bootstrap?include_versions=false returns trimmed active version + metadata
            boot = (
                await client.get(
                    f"/api/v1/canvases/{cid}/bootstrap?include_versions=false",
                    headers=headers,
                )
            ).json()
            boot_nd = next(n for n in boot["canvas"]["nodes"] if n["id"] == nid)
            assert boot_nd["output"]["versions_trimmed"] is True
            assert boot_nd["output"]["versions_count"] == 4
            assert len(boot_nd["output"]["versions"]) == 1
            assert boot_nd["output"]["versions"][0]["id"] == "v3"

            # 5b. Lazy GET /nodes/{id}/versions returns all 4 historical versions
            lazy_res = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{nid}/versions",
                headers=headers,
            )
            assert lazy_res.status_code == 200
            lazy_body = lazy_res.json()
            assert lazy_body["node_id"] == nid
            assert lazy_body["total"] == 4
            assert lazy_body["active_version_id"] == "v3"
            assert [v["id"] for v in lazy_body["versions"]] == ["v1", "v2", "v3", "v4"]

            # 5c. Frontend sends PATCH with only trimmed active version + 1 new version (NO _replace_versions)
            patch_merge = await client.patch(
                f"/api/v1/canvases/{cid}/nodes/{nid}",
                json={
                    "output": {
                        "url": "https://cdn.example.com/v5.png",
                        "active_version_id": "v5",
                        "active_version": 5,
                        "versions_trimmed": True,
                        "versions_count": 4,
                        "versions": [
                            {
                                "id": "v3",
                                "version": 3,
                                "url": "https://cdn.example.com/v3.png",
                                "prompt": "p3-annotated",
                            },
                            {
                                "id": "v5",
                                "version": 5,
                                "url": "https://cdn.example.com/v5.png",
                                "prompt": "p5",
                            },
                        ],
                    }
                },
                headers=headers,
            )
            assert patch_merge.status_code == 200
            merged_versions = patch_merge.json()["output"]["versions"]
            assert [v["id"] for v in merged_versions] == ["v1", "v2", "v3", "v4", "v5"]
            assert next(v for v in merged_versions if v["id"] == "v3")["prompt"] == "p3-annotated"
            assert "versions_trimmed" not in patch_merge.json()["output"]
            assert "versions_count" not in patch_merge.json()["output"]

            # Confirm persisted DB state has all 5 versions intact
            async with maker() as check_db:
                nd_db = await check_db.get(CanvasNode, nid)
                assert nd_db is not None
                assert len((nd_db.output or {}).get("versions") or []) == 5

            # 5d. Explicit deletion via `_replace_versions: True` shrinks DB to 2 versions
            patch_replace = await client.patch(
                f"/api/v1/canvases/{cid}/nodes/{nid}",
                json={
                    "output": {
                        "_replace_versions": True,
                        "url": "https://cdn.example.com/v5.png",
                        "active_version_id": "v5",
                        "active_version": 5,
                        "versions": [
                            {"id": "v3", "version": 3, "url": "https://cdn.example.com/v3.png"},
                            {"id": "v5", "version": 5, "url": "https://cdn.example.com/v5.png"},
                        ],
                    }
                },
                headers=headers,
            )
            assert patch_replace.status_code == 200
            assert "_replace_versions" not in patch_replace.json()["output"]
            assert [v["id"] for v in patch_replace.json()["output"]["versions"]] == ["v3", "v5"]

            async with maker() as check_db2:
                nd_db2 = await check_db2.get(CanvasNode, nid)
                assert nd_db2 is not None
                assert [v["id"] for v in (nd_db2.output or {}).get("versions") or []] == ["v3", "v5"]
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# 6. Bootstrap messages_limit windowing + thread cursor pagination (before_id + limit)
@pytest.mark.asyncio
async def test_bootstrap_messages_limit_and_thread_cursor_pagination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "msg_paging.db")

    async def _override_db():
        async with maker() as s:
            yield s

    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", lambda _cid: _async_val("0-0"))
    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            _, headers = await _register_user(client, username="msgpage01")
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "Message Pagination Canvas"},
                    headers=headers,
                )
            ).json()
            cid = cvs["id"]
            tid = cvs["threads"][0]["id"]

            # Insert 12 messages; deliberately make msg_06 & msg_07 share identical created_at to verify id tie-break
            base_ts = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
            expected_ids = [f"msg_{i:02d}" for i in range(12)]
            async with maker() as seed_db:
                for i, mid in enumerate(expected_ids):
                    ts = base_ts + timedelta(seconds=6 if i == 7 else i)
                    seed_db.add(
                        Message(
                            id=mid,
                            thread_id=tid,
                            sender_role="user" if i % 2 == 0 else "assistant",
                            content=f"消息内容 #{i}",
                            created_at=ts,
                            updated_at=ts,
                        )
                    )
                await seed_db.commit()

            # Bootstrap with messages_limit=5 -> newest 5 in ascending order
            boot_res = await client.get(
                f"/api/v1/canvases/{cid}/bootstrap?messages_limit=5",
                headers=headers,
            )
            assert boot_res.status_code == 200
            rt = boot_res.json()["runtime"]
            boot_msgs = rt["messages_by_thread"][tid]
            assert [m["id"] for m in boot_msgs] == expected_ids[7:12]
            assert rt["messages_has_more_by_thread"][tid] is True
            oldest_0 = rt["messages_oldest_id_by_thread"][tid]
            assert oldest_0 == "msg_07"

            # Cursor page 1 -> next older 5 in ascending order
            page1_res = await client.get(
                f"/api/v1/canvases/{cid}/threads/{tid}/messages?before_id={oldest_0}&limit=5",
                headers=headers,
            )
            assert page1_res.status_code == 200
            p1 = page1_res.json()
            assert [m["id"] for m in p1["messages"]] == expected_ids[2:7]
            assert p1["has_more"] is True
            assert p1["oldest_id"] == "msg_02"

            # Cursor page 2 -> final remaining 2 in ascending order, has_more -> False
            page2_res = await client.get(
                f"/api/v1/canvases/{cid}/threads/{tid}/messages?before_id={p1['oldest_id']}&limit=5",
                headers=headers,
            )
            assert page2_res.status_code == 200
            p2 = page2_res.json()
            assert [m["id"] for m in p2["messages"]] == expected_ids[0:2]
            assert p2["has_more"] is False
            assert p2["oldest_id"] == "msg_00"

            # Full stitched timeline has exact 12 messages, zero duplicates, zero gaps
            stitched = [m["id"] for m in (*p2["messages"], *p1["messages"], *boot_msgs)]
            assert stitched == expected_ids
            assert len(set(stitched)) == 12
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# 7. Batch node PATCH + Batch node delete with edge removal and group member_node_ids cleanup
@pytest.mark.asyncio
async def test_batch_node_patch_batch_delete_and_group_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "batch_nodes.db")
    published_events: list[tuple[str, Any]] = []

    async def _override_db():
        async with maker() as s:
            yield s

    async def _capture_publish(cid: str, ev: Any) -> str:
        published_events.append((cid, ev))
        return "1-0"

    monkeypatch.setattr("app.services.canvas_edits.publish_canvas_event", _capture_publish)
    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            _, headers = await _register_user(client, username="batchnd01")
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "Batch Node Ops Canvas"},
                    headers=headers,
                )
            ).json()
            cid = cvs["id"]

            m1 = (
                await client.post(
                    f"/api/v1/canvases/{cid}/nodes",
                    json={"node_type": "image", "title": "成员1", "position_x": 0, "position_y": 0},
                    headers=headers,
                )
            ).json()
            m2 = (
                await client.post(
                    f"/api/v1/canvases/{cid}/nodes",
                    json={"node_type": "image", "title": "成员2", "position_x": 100, "position_y": 0},
                    headers=headers,
                )
            ).json()
            m3 = (
                await client.post(
                    f"/api/v1/canvases/{cid}/nodes",
                    json={"node_type": "video", "title": "成员3", "position_x": 200, "position_y": 0},
                    headers=headers,
                )
            ).json()
            grp = (
                await client.post(
                    f"/api/v1/canvases/{cid}/nodes",
                    json={
                        "node_type": "text",
                        "title": "分镜主组",
                        "config": {
                            "is_group": True,
                            "member_node_ids": [m1["id"], m2["id"], m3["id"]],
                        },
                    },
                    headers=headers,
                )
            ).json()
            edge = (
                await client.post(
                    f"/api/v1/canvases/{cid}/edges",
                    json={"source_node_id": m1["id"], "target_node_id": m3["id"]},
                    headers=headers,
                )
            ).json()

            assert [e.type for _, e in published_events] == ["canvas.patch"] * 5
            assert published_events[-1][1].data["edges"][0]["id"] == edge["id"]
            published_events.clear()
            # 7a. PATCH /nodes/batch updates positions of all 3 members in 1 request
            patch_res = await client.patch(
                f"/api/v1/canvases/{cid}/nodes/batch",
                json={
                    "nodes": [
                        {"id": m1["id"], "position_x": 150.5, "position_y": 210.0},
                        {"id": m2["id"], "position_x": 450.5, "position_y": 220.0},
                        {"id": m3["id"], "position_x": 750.5, "position_y": 230.0},
                    ]
                },
                headers=headers,
            )
            assert patch_res.status_code == 200
            updated = {n["id"]: n for n in patch_res.json()["updated"]}
            assert len(updated) == 3
            assert updated[m1["id"]]["position_x"] == 150.5
            assert updated[m2["id"]]["position_x"] == 450.5
            assert updated[m3["id"]]["position_x"] == 750.5

            async with maker() as db:
                db_m1 = await db.get(CanvasNode, m1["id"])
                db_m2 = await db.get(CanvasNode, m2["id"])
                db_m3 = await db.get(CanvasNode, m3["id"])
                assert db_m1 is not None and db_m1.position_x == 150.5 and db_m1.position_y == 210.0
                assert db_m2 is not None and db_m2.position_x == 450.5 and db_m2.position_y == 220.0
                assert db_m3 is not None and db_m3.position_x == 750.5 and db_m3.position_y == 230.0

            assert len(published_events) == 1
            assert published_events[0][1].type == "canvas.patch"
            assert len(published_events[0][1].data["nodes"]) == 3

            # 7b. POST /nodes/batch-delete removes m1 & m2, removes attached edge, and cleans group member_node_ids
            del_res = await client.post(
                f"/api/v1/canvases/{cid}/nodes/batch-delete",
                json={"node_ids": [m1["id"], m2["id"]]},
                headers=headers,
            )
            assert del_res.status_code == 200
            del_body = del_res.json()
            assert set(del_body["deleted_ids"]) == {m1["id"], m2["id"]}
            assert del_body["skipped_locked_ids"] == []

            async with maker() as db2:
                assert await db2.get(CanvasNode, m1["id"]) is None
                assert await db2.get(CanvasNode, m2["id"]) is None
                assert await db2.get(CanvasNode, m3["id"]) is not None
                assert await db2.get(CanvasEdge, edge["id"]) is None
                grp_after = await db2.get(CanvasNode, grp["id"])
                assert grp_after is not None
                assert (grp_after.config or {}).get("member_node_ids") == [m3["id"]]

            assert len(published_events) == 2
            assert published_events[1][1].type == "canvas.remove"
            assert set(published_events[1][1].data["node_ids"]) == {m1["id"], m2["id"]}
            assert published_events[1][1].data["edge_ids"] == [edge["id"]]
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# 8. DELETE /threads/{tid} prunes canvas.settings['thread_summaries'][tid] while preserving sibling threads
@pytest.mark.asyncio
async def test_delete_thread_prunes_thread_summaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "del_thread_summary.db")

    async def _override_db():
        async with maker() as s:
            yield s

    monkeypatch.setattr("app.api.v1.canvases.publish_canvas_event", lambda *_a, **_kw: _async_val(None))
    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            _, headers = await _register_user(client, username="delthd01")
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "Thread Summary Cleanup Canvas"},
                    headers=headers,
                )
            ).json()
            cid = cvs["id"]
            main_tid = cvs["threads"][0]["id"]
            del_thread = (
                await client.post(
                    f"/api/v1/canvases/{cid}/threads",
                    json={"title": "待删除子对话"},
                    headers=headers,
                )
            ).json()
            del_tid = del_thread["id"]

            async with maker() as db:
                cvs_obj = await db.get(Canvas, cid)
                assert cvs_obj is not None
                settings_copy = dict(cvs_obj.settings or {})
                settings_copy["thread_summaries"] = {
                    main_tid: {"summary": "主对话归档摘要", "compacted_count": 1},
                    del_tid: {"summary": "即将被删除的摘要", "compacted_count": 2},
                }
                cvs_obj.settings = settings_copy
                flag_modified(cvs_obj, "settings")
                await db.commit()

            del_resp = await client.delete(
                f"/api/v1/canvases/{cid}/threads/{del_tid}",
                headers=headers,
            )
            assert del_resp.status_code == 204

            async with maker() as check_db:
                assert await check_db.get(Thread, del_tid) is None
                cvs_after = await check_db.get(Canvas, cid)
                assert cvs_after is not None
                summaries = (cvs_after.settings or {}).get("thread_summaries") or {}
                assert del_tid not in summaries
                assert main_tid in summaries
                assert summaries[main_tid]["summary"] == "主对话归档摘要"
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# 9. SSE framing omits `id:` for ephemeral delta/presence frames and preserves durable `id:`
@pytest.mark.asyncio
async def test_sse_omits_id_for_ephemeral_deltas_and_preserves_durable_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "sse_ephemeral_id.db")

    async def _override_db():
        async with maker() as s:
            yield s

    monkeypatch.setattr(
        "app.api.v1.events._is_user_revocation_flagged",
        lambda _uid, _ts: _async_val(False),
    )
    app.dependency_overrides[get_db] = _override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            uid, headers = await _register_user(client, username="sseframe01")
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    json={"title": "SSE Framing Canvas"},
                    headers=headers,
                )
            ).json()
            cid = cvs["id"]

            async def _fake_stream(_cid: str, last_event_id: str = "$"):
                yield (
                    None,
                    {
                        "type": "reception.message.delta",
                        "canvas_id": cid,
                        "data": {"delta": "chunk-none-id"},
                    },
                )
                yield (
                    "1700-0",
                    {
                        "type": "reception.message.delta",
                        "canvas_id": cid,
                        "data": {"delta": "chunk-with-id"},
                    },
                )
                yield (
                    "1700-9",
                    {
                        "type": "collab.presence",
                        "canvas_id": cid,
                        "data": {"user_id": uid, "x": 12.0, "y": 34.0},
                    },
                )
                yield (
                    "1700-1",
                    {
                        "type": "canvas.patch",
                        "canvas_id": cid,
                        "data": {"nodes": [], "edges": []},
                    },
                )

            monkeypatch.setattr("app.api.v1.events.stream_canvas_events", _fake_stream)
            resp = await client.get(f"/api/v1/canvases/{cid}/events", headers=headers)
            assert resp.status_code == 200

            blocks = [blk for blk in resp.text.split("\n\n") if blk.strip() and not blk.strip().startswith(":")]
            assert len(blocks) == 4, f"Expected 4 SSE event frames, got {blocks!r}"

            # Frame 0: reception.message.delta (None ID) -> NO `id:` line
            lines0 = blocks[0].splitlines()
            assert not any(ln.startswith("id:") for ln in lines0)
            assert "event: reception.message.delta" in lines0
            assert any("chunk-none-id" in ln for ln in lines0)

            # Frame 1: reception.message.delta ("1700-0" passed) -> STILL NO `id:` line!
            lines1 = blocks[1].splitlines()
            assert not any(ln.startswith("id:") for ln in lines1)
            assert "event: reception.message.delta" in lines1
            assert any("chunk-with-id" in ln for ln in lines1)

            # Frame 2: collab.presence ("1700-9" passed) -> STILL NO `id:` line!
            lines2 = blocks[2].splitlines()
            assert not any(ln.startswith("id:") for ln in lines2)
            assert "event: collab.presence" in lines2

            # Frame 3: durable canvas.patch -> MUST preserve `id: 1700-1`
            lines3 = blocks[3].splitlines()
            assert "id: 1700-1" in lines3
            assert "event: canvas.patch" in lines3
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# 10. Request-scoped AsyncSession permission cache eliminates duplicate SQL & invalidates cleanly
@pytest.mark.asyncio
async def test_deps_session_permission_cache_and_invalidation(tmp_path: Path) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "perm_cache.db")
    executed_sql: list[str] = []

    def _on_before_cursor_execute(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _executemany: bool
    ) -> None:
        executed_sql.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _on_before_cursor_execute)
    try:
        async with maker() as seed_db:
            owner = User(username="permown01", nickname="Owner", password_hash="x")
            member = User(username="permmem01", nickname="Member", password_hash="x")
            seed_db.add_all([owner, member])
            await seed_db.flush()

            team = Team(owner_id=owner.id, name="Cache Team", is_default=True)
            seed_db.add(team)
            await seed_db.flush()
            seed_db.add(TeamMember(team_id=team.id, user_id=member.id, role="member"))

            folder = CanvasFolder(
                user_id=owner.id,
                space_type="team",
                team_id=team.id,
                name="Team Folder",
            )
            seed_db.add(folder)
            await seed_db.flush()

            cvs = Canvas(
                user_id=owner.id,
                space_type="team",
                team_id=team.id,
                folder_id=folder.id,
                title="Team Cached Canvas",
            )
            seed_db.add(cvs)
            await seed_db.flush()

            seed_db.add(
                EditPermissionGrant(
                    resource_type="canvas",
                    resource_id=cvs.id,
                    grantee_user_id=member.id,
                    granted_by_user_id=owner.id,
                )
            )
            await seed_db.commit()
            cid = cvs.id
            member_id = member.id

        async with maker() as db:
            canvas_obj = await db.get(Canvas, cid)
            assert canvas_obj is not None

            # Cold cache executes SQL to resolve team, membership, folder, and edit grant
            executed_sql.clear()
            assert await has_canvas_access(db, canvas_obj, member_id) is True
            can_edit, role = await resolve_canvas_access(db, canvas_obj, member_id)
            assert (can_edit, role) == (True, "editor")
            cold_queries = len(executed_sql)
            assert cold_queries > 0

            # Repeated calls on the same AsyncSession must execute 0 extra SQL queries
            executed_sql.clear()
            for _ in range(3):
                assert await has_canvas_access(db, canvas_obj, member_id) is True
                assert await resolve_canvas_access(db, canvas_obj, member_id) == (True, "editor")
            assert len(executed_sql) == 0, f"Expected 0 extra SQL queries, got {executed_sql!r}"

            # Explicit invalidation clears the session cache so next lookup hits DB again
            invalidate_perm_cache(db)
            executed_sql.clear()
            assert await resolve_canvas_access(db, canvas_obj, member_id) == (True, "editor")
            assert len(executed_sql) > 0
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _on_before_cursor_execute)
        await engine.dispose()


# 11. Alembic 0008 upgrade -> downgrade 0007 -> re-upgrade head on fresh SQLite DB
def test_alembic_0008_upgrade_downgrade_and_reupgrade(tmp_path: Path) -> None:
    mig_db = tmp_path / "alembic_0008.db"
    backend_dir = Path(__file__).resolve().parent.parent
    full_env = {
        **os.environ,
        "DATABASE_URL": f"sqlite+aiosqlite:///{mig_db.as_posix()}",
    }

    portable_0008_indexes = {
        "ix_agent_runs_thread_status_created",
        "ix_task_items_run_created",
        "ix_canvases_user_space_updated",
        "ix_canvas_edges_canvas_created_id",
        "ix_user_notifications_recipient_created",
        "ix_workflow_templates_space_created",
    }
    redundant_dropped_indexes = {
        "ix_messages_thread_id",
        "ix_agent_runs_status",
        "ix_task_items_status",
        "ix_agent_runs_canvas_id",
        "ix_task_items_run_id",
    }

    def _run_alembic(*args: str) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=str(backend_dir),
            env=full_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (
            f"alembic {' '.join(args)} failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

    def _inspect_db() -> tuple[str, set[str]]:
        conn = sqlite3.connect(str(mig_db))
        try:
            ver_row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            assert ver_row is not None
            idx_rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
            return str(ver_row[0]), {str(r[0]) for r in idx_rows}
        finally:
            conn.close()

    # Step 1: upgrade to 0008_performance_indexes
    _run_alembic("upgrade", "0008_performance_indexes")
    ver_up, idx_up = _inspect_db()
    assert ver_up == "0008_performance_indexes"
    assert portable_0008_indexes.issubset(idx_up)
    assert redundant_dropped_indexes.isdisjoint(idx_up)

    # Step 2: downgrade to 0007_hardening_indexes -> drops 0008 indexes, restores redundant ones
    _run_alembic("downgrade", "0007_hardening_indexes")
    ver_down, idx_down = _inspect_db()
    assert ver_down == "0007_hardening_indexes"
    assert portable_0008_indexes.isdisjoint(idx_down)
    assert redundant_dropped_indexes.issubset(idx_down)

    # Step 3: re-upgrade head -> idempotent transition through 0008, 0009, 0010, 0011, and 0012
    _run_alembic("upgrade", "head")
    ver_reup, idx_reup = _inspect_db()
    assert ver_reup == "0018_stability_state"
    with sqlite3.connect(str(mig_db)) as conn:
        assert conn.execute("PRAGMA foreign_key_list(direct_jobs)").fetchone()[6] == "SET NULL"
    _run_alembic("downgrade", "0014_direct_jobs")
    with sqlite3.connect(str(mig_db)) as conn:
        assert conn.execute("PRAGMA foreign_key_list(direct_jobs)").fetchone()[6] == "CASCADE"
    _run_alembic("upgrade", "head")
    assert {"uq_direct_jobs_active", "ix_direct_jobs_deadline", "ix_direct_jobs_node_id"} <= _inspect_db()[1]
    assert portable_0008_indexes.issubset(idx_reup)
    assert "ix_user_mcp_connectors_user_enabled" in idx_reup
    assert "ix_user_voice_clones_user_status" in idx_reup
    assert "uq_user_voice_clones_active_sha_ds" in idx_reup
    assert "uq_user_voice_clones_active_sha_volc" in idx_reup
    assert "uq_user_voice_clones_active_sha" not in idx_reup
    assert "ix_user_style_cards_user_space_updated" in idx_reup
    assert "ix_user_style_cards_team_updated" in idx_reup
    assert redundant_dropped_indexes.isdisjoint(idx_reup)


# 12. _delete_or_expunge (persistent/pending/detached) + same-batch create&delete + GET /audit/logs keyset cursor
@pytest.mark.asyncio
async def test_batch_executor_create_and_delete_same_batch_and_audit_keyset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "batch_del_audit.db")

    async def _override_db():
        async with maker() as s:
            yield s

    monkeypatch.setattr("app.agents.ops.batch_executor._safe_publish", lambda *_a, **_kw: _async_val(None))
    monkeypatch.setattr("app.agents.ops.batch_executor._refresh_active_node_ids", lambda *_a, **_kw: _async_val(None))
    app.dependency_overrides[get_db] = _override_db
    try:
        # 12a. Direct unit checks for _delete_or_expunge on persistent, pending, and detached ORM objects
        async with maker() as db:
            u = User(username="bdelusr01", nickname="BDel", password_hash="x")
            db.add(u)
            await db.flush()
            cvs = Canvas(user_id=u.id, space_type="personal", title="Batch Expunge Canvas")
            db.add(cvs)
            await db.flush()

            nd_persistent = CanvasNode(canvas_id=cvs.id, node_type="text", title="Persistent")
            nd_detached = CanvasNode(canvas_id=cvs.id, node_type="text", title="Detached")
            db.add_all([nd_persistent, nd_detached])
            await db.commit()

            # Detach nd_detached explicitly
            db.expunge(nd_detached)
            assert sa_inspect(nd_detached).detached is True
            assert sa_inspect(nd_persistent).persistent is True

            # Add an unflushed pending node with an explicit ID (matching batch_executor.py)
            nd_pending = CanvasNode(
                id="nod_pending_expunge",
                canvas_id=cvs.id,
                node_type="text",
                title="Pending",
            )
            db.add(nd_pending)
            assert sa_inspect(nd_pending).pending is True

            # All three must succeed with zero InvalidRequestError
            await _delete_or_expunge(db, nd_persistent)
            await _delete_or_expunge(db, nd_pending)
            await _delete_or_expunge(db, nd_detached)
            assert nd_pending not in db.new
            await db.commit()

            assert await db.get(CanvasNode, nd_persistent.id) is None
            assert await db.get(CanvasNode, nd_pending.id) is None
            # Detached row was never attached to the session, so DB row remains intact
            assert await db.get(CanvasNode, nd_detached.id) is not None

            # 12b. Real execute_canvas_ops_batch: create_node + connect + delete_nodes in the SAME batch!
            storage = LocalStorageProvider(
                Settings(
                    storage_local_root=str(tmp_path / "store"),
                    storage_public_base_url="http://localhost:8000/static/storage",
                    deepseek_api_key="sk-test",
                )
            )
            deps = AgentDeps(
                canvas_id=cvs.id,
                db=db,
                models=ModelRegistry(Settings(deepseek_api_key="sk-test")),
                storage=storage,
                cost=RunCostTracker(budget_cny=50.0),
                aliases=AliasRegistry([]),
                requester_user_id=u.id,
            )
            batch_res = await execute_canvas_ops_batch(
                deps=deps,
                ops=[
                    {"op": "create_node", "ref": "tmp_a", "node_type": "image", "title": "临时草稿图"},
                    {"op": "create_node", "ref": "tmp_b", "node_type": "video", "title": "保留视频节点"},
                    {"op": "connect", "source": "tmp_a", "target": "tmp_b"},
                    {"op": "delete_nodes", "targets": ["tmp_a"]},
                ],
            )
            assert batch_res["ok"] is True

            remaining_nodes = list((await db.scalars(select(CanvasNode).where(CanvasNode.canvas_id == cvs.id))).all())
            remaining_titles = {n.title for n in remaining_nodes}
            assert "临时草稿图" not in remaining_titles
            assert "保留视频节点" in remaining_titles
            remaining_edges = list((await db.scalars(select(CanvasEdge).where(CanvasEdge.canvas_id == cvs.id))).all())
            assert remaining_edges == []

        # 12c. GET /api/v1/audit/logs keyset cursor pagination (before_started_at + before_id)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            uid, headers = await _register_user(client, username="auditcur01")

            # Seed 7 audit logs with deterministic timestamps, including a same-timestamp pair to verify id tie-break
            base_dt = datetime(2026, 12, 12, 8, 0, 0, tzinfo=UTC)
            seeded_specs = [
                ("aud_01", base_dt + timedelta(seconds=10)),
                ("aud_02", base_dt + timedelta(seconds=20)),
                ("aud_03", base_dt + timedelta(seconds=30)),
                ("aud_04", base_dt + timedelta(seconds=30)),  # same started_at as aud_03; higher ID sorts first in DESC
                ("aud_05", base_dt + timedelta(seconds=40)),
                ("aud_06", base_dt + timedelta(seconds=50)),
                ("aud_07", base_dt + timedelta(seconds=60)),
            ]
            async with maker() as seed_db:
                for aid, sdt in seeded_specs:
                    seed_db.add(
                        UsageAuditLog(
                            id=aid,
                            status="success",
                            user_id=uid,
                            username_snapshot="auditcur01",
                            space_type="personal",
                            category="text_gen",
                            action="test_keyset",
                            provider="deepseek",
                            model_id="deepseek-flash",
                            started_at=sdt,
                            completed_at=sdt + timedelta(milliseconds=120),
                            created_at=sdt,
                            updated_at=sdt,
                        )
                    )
                await seed_db.commit()

            # Page 1: newest 3 -> aud_07, aud_06, aud_05
            r_p1 = await client.get(
                "/api/v1/audit/logs?scope=personal&page_size=3",
                headers=headers,
            )
            assert r_p1.status_code == 200
            b1 = r_p1.json()
            assert b1["total"] == 7
            assert [it["id"] for it in b1["items"]] == ["aud_07", "aud_06", "aud_05"]
            assert b1["has_more"] is True
            c1 = b1["next_cursor"]
            assert c1 is not None and c1["before_id"] == "aud_05" and c1["before_started_at"]

            # Page 2 using keyset cursor -> aud_04, aud_03, aud_02 (crosses identical started_at boundary cleanly!)
            r_p2 = await client.get(
                "/api/v1/audit/logs",
                params={
                    "scope": "personal",
                    "page_size": 3,
                    "before_started_at": c1["before_started_at"],
                    "before_id": c1["before_id"],
                },
                headers=headers,
            )
            assert r_p2.status_code == 200
            b2 = r_p2.json()
            assert [it["id"] for it in b2["items"]] == ["aud_04", "aud_03", "aud_02"]
            assert b2["has_more"] is True
            c2 = b2["next_cursor"]
            assert c2 is not None and c2["before_id"] == "aud_02" and c2["before_started_at"]

            # Page 3 using keyset cursor -> aud_01, has_more=False, next_cursor=None
            r_p3 = await client.get(
                "/api/v1/audit/logs",
                params={
                    "scope": "personal",
                    "page_size": 3,
                    "before_started_at": c2["before_started_at"],
                    "before_id": c2["before_id"],
                },
                headers=headers,
            )
            assert r_p3.status_code == 200
            b3 = r_p3.json()
            assert [it["id"] for it in b3["items"]] == ["aud_01"]
            assert b3["has_more"] is False
            assert b3["next_cursor"] is None

            all_ids = [it["id"] for it in (*b1["items"], *b2["items"], *b3["items"])]
            assert all_ids == ["aud_07", "aud_06", "aud_05", "aud_04", "aud_03", "aud_02", "aud_01"]
            assert len(set(all_ids)) == 7

            # Also test keyset cursor splitting RIGHT BETWEEN the two rows with identical started_at (page_size=4)
            r_split1 = await client.get(
                "/api/v1/audit/logs?scope=personal&page_size=4",
                headers=headers,
            )
            assert r_split1.status_code == 200
            s1 = r_split1.json()
            assert [it["id"] for it in s1["items"]] == ["aud_07", "aud_06", "aud_05", "aud_04"]
            assert s1["has_more"] is True
            cs1 = s1["next_cursor"]
            assert cs1["before_id"] == "aud_04"

            r_split2 = await client.get(
                "/api/v1/audit/logs",
                params={
                    "scope": "personal",
                    "page_size": 4,
                    "before_started_at": cs1["before_started_at"],
                    "before_id": cs1["before_id"],
                },
                headers=headers,
            )
            assert r_split2.status_code == 200
            s2 = r_split2.json()
            assert [it["id"] for it in s2["items"]] == ["aud_03", "aud_02", "aud_01"]
            assert s2["has_more"] is False
            assert s2["next_cursor"] is None
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# 13. P0-1: PostgreSQL dialect SQL compilation of runtime_snapshot & runs JSONB queries (no JSONType.astext)
@pytest.mark.asyncio
async def test_p0_1_pg_jsonb_expressions_compile_without_astext_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.runs import _count_user_live_active_runs
    from app.services.runtime_snapshot import build_canvas_runtime_snapshot

    pg_dialect = postgresql.dialect()
    compiled_sqls: list[str] = []

    class _FakeScalarResult:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def all(self) -> list[Any]:
            return list(self._rows)

    class _FakeExecResult:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def all(self) -> list[Any]:
            return list(self._rows)

    class _PgCaptureSession:
        def __init__(self) -> None:
            self.bind = SimpleNamespace(dialect=pg_dialect)
            self.info: dict[str, Any] = {}
            self.new: set[Any] = set()
            self.dirty: set[Any] = set()
            self.deleted: set[Any] = set()

        async def execute(self, stmt: Any) -> _FakeExecResult:
            sql = str(stmt.compile(dialect=pg_dialect))
            compiled_sqls.append(sql)
            # First PG query in build_canvas_runtime_snapshot -> return 1 active row so 2nd PG query runs!
            if "st_req_uid" in sql:
                return _FakeExecResult(
                    [
                        SimpleNamespace(
                            id="run_pg_active_1",
                            thread_id="thd_1",
                            status="running",
                            goal="PG compile test",
                            summary="",
                            st_reverted=False,
                            st_pending_confirmations=[],
                            st_req_uid="usr_pg_1",
                        )
                    ]
                )
            if "st_partial_thinking" in sql:
                return _FakeExecResult(
                    [
                        SimpleNamespace(
                            id="run_pg_active_1",
                            st_steps=[],
                            st_pending_confirmations=[],
                            st_cost=None,
                            st_queued_steers=[],
                            st_client_actions=[],
                            st_suggestions=[],
                            st_partial_thinking="thinking...",
                            st_partial_text="hello",
                            st_run_config={"requester_user_id": "usr_pg_1"},
                        )
                    ]
                )
            return _FakeExecResult([])

        async def scalars(self, stmt: Any) -> _FakeScalarResult:
            sql = str(stmt.compile(dialect=pg_dialect))
            compiled_sqls.append(sql)
            return _FakeScalarResult([])

        async def scalar(self, stmt: Any) -> Any:
            sql = str(stmt.compile(dialect=pg_dialect))
            compiled_sqls.append(sql)
            return None

    monkeypatch.setattr("app.api.v1.canvases.get_latest_stream_id", lambda _cid: _async_val("1-0"))
    monkeypatch.setattr("app.core.redis.get_latest_stream_id", lambda _cid: _async_val("1-0"))
    fake_db = _PgCaptureSession()
    fake_canvas = Canvas(
        id="cvs_pg_compile",
        user_id="usr_pg_1",
        space_type="personal",
        title="PG Compile Canvas",
    )

    snap = await build_canvas_runtime_snapshot(
        fake_db,  # type: ignore[arg-type]
        fake_canvas,
        current_user_id="usr_pg_1",
        preloaded_threads=[],
        preloaded_perm_meta={
            "owner_id": "usr_pg_1",
            "owner_name": "PGTester",
            "can_edit": True,
            "access_role": "owner",
            "pending_request_id": None,
        },
    )
    assert snap["latest_stream_id"] == "1-0"
    assert any("st_req_uid" in s and "->>" in s for s in compiled_sqls)
    assert any("st_partial_thinking" in s and "st_partial_text" in s and "->>" in s for s in compiled_sqls)

    count = await _count_user_live_active_runs(
        fake_db,  # type: ignore[arg-type]
        user_id="usr_pg_1",
        canvas_id="cvs_pg_compile",
        is_pg=True,
    )
    assert count == 0
    assert any("hb_at" in s and "->>" in s and "->" in s for s in compiled_sqls)


# 14. P0-2 + P0-4: Slow consumer hub overflow drains whole queue, paginated XRANGE catch-up, & no zombie queue leak
@pytest.mark.asyncio
async def test_p0_2_and_p0_4_hub_overflow_drains_queue_xrange_paginates_and_no_zombie_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import redis as redis_mod

    # 14a. Slow-consumer overflow drains ENTIRE queue before pushing single _HUB_OVERFLOW_SENTINEL
    hub = redis_mod._RedisPubSubFanOutHub("test_overflow")
    q: asyncio.Queue[Any] = asyncio.Queue(maxsize=3)
    hub._subscribers["ch:1"] = {q}

    for i in range(1, 4):
        hub._fan_out_message(
            "ch:1",
            json.dumps({"id": f"100-{i}", "ephemeral": False, "payload": {"type": "canvas.patch", "seq": i}}),
        )
    assert q.full()

    # Ephemeral delta on full queue must be dropped WITHOUT evicting durable items or inserting sentinel
    hub._fan_out_message(
        "ch:1",
        json.dumps({"ephemeral": True, "payload": {"type": "reception.message.delta", "delta": "x"}}),
    )
    assert q.qsize() == 3

    # Durable event #4 overflows full queue -> ENTIRE queue drained, ONLY _HUB_OVERFLOW_SENTINEL remains!
    hub._fan_out_message(
        "ch:1",
        json.dumps({"id": "100-4", "ephemeral": False, "payload": {"type": "canvas.patch", "seq": 4}}),
    )
    assert q.qsize() == 1
    first = q.get_nowait()
    assert first is redis_mod._HUB_OVERFLOW_SENTINEL
    assert q.empty()

    # Same guarantee for _push_control on a full queue
    for i in range(1, 4):
        q.put_nowait((f"200-{i}", False, {"seq": i}))
    hub._push_control(redis_mod._HUB_RECONNECTED_SENTINEL)
    assert q.qsize() == 1
    assert q.get_nowait() is redis_mod._HUB_RECONNECTED_SENTINEL

    # 14b. _xrange_catchup paginates across multiple pages using exclusive `({cursor}` until exhausted / max_replay
    all_entries = [(f"1000-{i}", {"payload": json.dumps({"seq": i})}) for i in range(1, 8)]
    xrange_calls: list[tuple[str, str, int]] = []

    class _FakeXRangeRedis:
        async def xrange(self, key: str, min: str = "-", max: str = "+", count: int = 500):
            xrange_calls.append((key, min, count))
            if min == "-":
                filtered = all_entries
            elif min.startswith("("):
                after = min[1:]
                after_num = int(after.split("-")[1])
                filtered = [e for e in all_entries if int(e[0].split("-")[1]) > after_num]
            else:
                filtered = all_entries
            return filtered[:count]

    monkeypatch.setattr(redis_mod, "get_redis", lambda: _FakeXRangeRedis())
    replayed = await redis_mod._xrange_catchup("lumen:stream:canvas:c1", "1000-0", count=2, max_replay=5)
    assert [eid for eid, _ in replayed] == ["1000-1", "1000-2", "1000-3", "1000-4", "1000-5"]
    assert xrange_calls == [
        ("lumen:stream:canvas:c1", "(1000-0", 2),
        ("lumen:stream:canvas:c1", "(1000-2", 2),
        ("lumen:stream:canvas:c1", "(1000-4", 1),
    ]

    xrange_calls.clear()
    replayed_all = await redis_mod._xrange_catchup("lumen:stream:canvas:c1", "1000-0", count=3, max_replay=50)
    assert [eid for eid, _ in replayed_all] == [f"1000-{i}" for i in range(1, 8)]
    assert len(xrange_calls) == 3

    # 14c. P0-4: Hub subscribe failure on existing hub cleans up queue & returns (None, False) with 0 leak
    hub2 = redis_mod._RedisPubSubFanOutHub("test_no_leak")
    existing_q: asyncio.Queue[Any] = asyncio.Queue(maxsize=4)
    hub2._subscribers["ch:alive"] = {existing_q}
    hub2._connected = True

    class _FailingSubPubSub:
        async def subscribe(self, *_channels: str) -> None:
            raise ConnectionError("redis dropped")

        async def unsubscribe(self, *_channels: str) -> None:
            pass

        async def aclose(self) -> None:
            pass

    hub2._pubsub = _FailingSubPubSub()
    hub2._reader_task = asyncio.create_task(asyncio.sleep(60))
    try:
        res_q, ok = await hub2.subscribe("ch:new_fail")
        assert (res_q, ok) == (None, False)
        assert "ch:new_fail" not in hub2._subscribers
        assert "ch:new_fail" not in hub2._sub_ack
    finally:
        await hub2.aclose()


# 15. P0-5: Epoch-scoped Redis messages checkpoint isolation prevents zombie worker corruption & deletion
@pytest.mark.asyncio
async def test_p0_5_epoch_scoped_checkpoint_isolates_zombie_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import redis as redis_mod
    from app.models.task import AgentRun
    from app.orchestration.lease import _persist_run_state

    kv_store: dict[str, str] = {}

    class _FakeCheckpointRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> bool:
            kv_store[key] = value
            return True

        async def get(self, key: str) -> str | None:
            return kv_store.get(key)

        async def delete(self, *keys: str) -> int:
            removed = 0
            for k in keys:
                if k in kv_store:
                    del kv_store[k]
                    removed += 1
            return removed

    monkeypatch.setattr(redis_mod, "get_redis", lambda: _FakeCheckpointRedis())
    monkeypatch.setattr(redis_mod, "_get_eval_redis_sandbox", lambda: None)

    # Backward-compatibility check when epoch=None
    assert await redis_mod.save_run_messages_checkpoint("run_legacy", '[{"a":1}]') is True
    assert "lumen:run_msgs:run_legacy" in kv_store
    assert await redis_mod.load_run_messages_checkpoint("run_legacy") == '[{"a":1}]'
    await redis_mod.delete_run_messages_checkpoint("run_legacy")
    assert "lumen:run_msgs:run_legacy" not in kv_store

    engine, maker = await _make_isolated_db(tmp_path, "epoch_cp.db")
    try:
        async with maker() as seed_db:
            u = User(username="epuser01", nickname="EpUser", password_hash="x")
            seed_db.add(u)
            await seed_db.flush()
            cvs = Canvas(user_id=u.id, space_type="personal", title="Epoch CP Canvas")
            seed_db.add(cvs)
            await seed_db.flush()
            run = AgentRun(
                canvas_id=cvs.id,
                goal="Test epoch checkpoint",
                status="running",
                state={"lease_epoch": 2},
            )
            seed_db.add(run)
            await seed_db.commit()
            rid = run.id
            cid = cvs.id
            uid = u.id

        storage = LocalStorageProvider(
            Settings(
                storage_local_root=str(tmp_path / "ep_store"),
                storage_public_base_url="http://localhost:8000/static/storage",
                deepseek_api_key="sk-test",
            )
        )
        models = ModelRegistry(Settings(deepseek_api_key="sk-test"))

        async with maker() as db:
            deps_live = AgentDeps(
                canvas_id=cid,
                db=db,
                models=models,
                storage=storage,
                run_id=rid,
                cost=RunCostTracker(budget_cny=10.0),
                aliases=AliasRegistry([]),
                requester_user_id=uid,
            )
            live_msgs = [ModelRequest(parts=[UserPromptPart(content="live-epoch-2-message")])]
            ok_live, state_live = await _persist_run_state(rid, deps_live, messages=live_msgs, lease_epoch=2)
            assert ok_live is True
            assert state_live["messages_json"] is None
            assert state_live["messages_checkpoint_in_redis"] is True
            assert state_live["messages_checkpoint_epoch"] == 2
            ep2_tok = state_live.get("messages_checkpoint_token")
            assert isinstance(ep2_tok, str) and len(ep2_tok) > 0
            ep2_key = redis_mod.run_messages_checkpoint_key(rid, epoch=2, token=ep2_tok)
            assert ep2_key in kv_store
            assert len(kv_store) == 1
            assert "live-epoch-2-message" in kv_store[ep2_key]

            # Zombie worker on stale epoch 1 tries to overwrite messages -> MUST fail,
            # clean up its own orphan token key (`len(kv_store) == 1`), & leave ep2 intact!
            zombie_msgs = [ModelRequest(parts=[UserPromptPart(content="CORRUPT-ZOMBIE-EPOCH-1")])]
            ok_zombie_write, state_after_zwrite = await _persist_run_state(
                rid, deps_live, messages=zombie_msgs, lease_epoch=1
            )
            assert ok_zombie_write is False
            assert state_after_zwrite["messages_checkpoint_epoch"] == 2
            assert state_after_zwrite["messages_checkpoint_token"] == ep2_tok
            assert len(kv_store) == 1
            assert ep2_key in kv_store
            loaded_ep2 = await redis_mod.load_run_messages_checkpoint(
                rid,
                epoch=state_after_zwrite["messages_checkpoint_epoch"],
                token=state_after_zwrite["messages_checkpoint_token"],
            )
            assert loaded_ep2 is not None
            assert "live-epoch-2-message" in loaded_ep2
            assert "CORRUPT-ZOMBIE-EPOCH-1" not in loaded_ep2

            # Zombie worker on stale epoch 1 tries prune_messages=True -> MUST NOT delete ep2 in Redis!
            ok_zombie_prune, _ = await _persist_run_state(rid, deps_live, prune_messages=True, lease_epoch=1)
            assert ok_zombie_prune is False
            assert len(kv_store) == 1
            assert ep2_key in kv_store

            # Live worker on epoch 2 rotates immutable token & deletes previous token after commit
            live_msgs_2 = [ModelRequest(parts=[UserPromptPart(content="live-epoch-2-step-2")])]
            ok_live2, state_live2 = await _persist_run_state(rid, deps_live, messages=live_msgs_2, lease_epoch=2)
            assert ok_live2 is True
            ep2_tok_2 = state_live2.get("messages_checkpoint_token")
            assert isinstance(ep2_tok_2, str) and ep2_tok_2 != ep2_tok
            ep2_key_2 = redis_mod.run_messages_checkpoint_key(rid, epoch=2, token=ep2_tok_2)
            assert ep2_key not in kv_store
            assert ep2_key_2 in kv_store
            assert len(kv_store) == 1

            # Durable suspend (`persist_messages_to_db=True`) writes PG, skips Redis write, & cleans old token
            ok_suspend, state_suspended = await _persist_run_state(
                rid,
                deps_live,
                messages=live_msgs_2,
                lease_epoch=2,
                new_status="waiting_generation",
            )
            assert ok_suspend is True
            assert state_suspended["messages_json"] is not None
            assert "live-epoch-2-step-2" in state_suspended["messages_json"]
            assert state_suspended["messages_checkpoint_in_redis"] is False
            assert "messages_checkpoint_epoch" not in state_suspended
            assert "messages_checkpoint_token" not in state_suspended
            assert len(kv_store) == 0

            # Resume & write another mid-run token, then live prune deletes it AFTER commit
            ok_live3, state_live3 = await _persist_run_state(
                rid,
                deps_live,
                messages=live_msgs_2,
                lease_epoch=2,
                new_status="running",
            )
            assert ok_live3 is True
            ep2_tok_3 = state_live3.get("messages_checkpoint_token")
            assert isinstance(ep2_tok_3, str) and len(ep2_tok_3) > 0
            ep2_key_3 = redis_mod.run_messages_checkpoint_key(rid, epoch=2, token=ep2_tok_3)
            assert ep2_key_3 in kv_store
            assert len(kv_store) == 1

            ok_live_prune, state_pruned = await _persist_run_state(rid, deps_live, prune_messages=True, lease_epoch=2)
            assert ok_live_prune is True
            assert "messages_checkpoint_epoch" not in state_pruned
            assert "messages_checkpoint_token" not in state_pruned
            assert ep2_key_3 not in kv_store
            assert len(kv_store) == 0
    finally:
        await engine.dispose()


# 16. P1-6 + P1-2: Core DML clears session perm cache automatically; revocation skew & canvas revocation helpers
@pytest.mark.asyncio
async def test_p1_6_core_dml_invalidates_perm_cache_and_p1_2_revocation_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import redis as redis_mod

    engine, maker = await _make_isolated_db(tmp_path, "perm_dml_inval.db")
    try:
        async with maker() as seed_db:
            owner = User(username="dml_own01", nickname="Owner", password_hash="x")
            member = User(username="dml_mem01", nickname="Member", password_hash="x")
            seed_db.add_all([owner, member])
            await seed_db.flush()
            team = Team(owner_id=owner.id, name="DML Team", is_default=True)
            seed_db.add(team)
            await seed_db.flush()
            seed_db.add(TeamMember(team_id=team.id, user_id=member.id, role="member"))
            cvs = Canvas(
                user_id=owner.id,
                space_type="team",
                team_id=team.id,
                title="DML Canvas",
            )
            seed_db.add(cvs)
            await seed_db.commit()
            cid, mid, tid = cvs.id, member.id, team.id

        async with maker() as db:
            cvs_obj = await db.get(Canvas, cid)
            assert cvs_obj is not None
            assert await has_canvas_access(db, cvs_obj, mid) is True
            # Core DELETE statement (no ORM session.delete / no explicit invalidate_perm_cache)
            await db.execute(delete(TeamMember).where(TeamMember.team_id == tid, TeamMember.user_id == mid))
            # Permission cache MUST have been cleared by do_orm_execute listener!
            assert await has_canvas_access(db, cvs_obj, mid) is False
    finally:
        await engine.dispose()

    # P1-2 Redis skew margin (5.0s) & canvas revocation flag
    kv: dict[str, str] = {}

    class _FakeRevRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> bool:
            kv[key] = value
            return True

        async def get(self, key: str) -> str | None:
            return kv.get(key)

    monkeypatch.setattr(redis_mod, "get_redis", lambda: _FakeRevRedis())
    monkeypatch.setattr(redis_mod, "_get_eval_redis_sandbox", lambda: None)

    kv[redis_mod.user_revocation_key("u_skew")] = "1000.000000"
    # 3s behind wall clock -> still caught thanks to 5.0s skew margin!
    assert await redis_mod.is_user_revocation_flagged("u_skew", 1003.0) is True
    # Beyond 5.0s skew margin (after advancing since_ts past rev_ts + 5.0) -> False (no loop!)
    assert await redis_mod.is_user_revocation_flagged("u_skew", 1005.001) is False

    await redis_mod.set_canvas_revoked("cvs_del_1")
    assert redis_mod.canvas_revoked_key("cvs_del_1") in kv
    assert await redis_mod.is_canvas_revoked("cvs_del_1", time.time() + 2.0) is True
    assert await redis_mod.is_canvas_revoked("cvs_del_1", time.time() + 10.0) is False


# 17. P0-1: get_node_dimensions must stay safe on load_only ORM rows & SimpleNamespace stubs
@pytest.mark.asyncio
async def test_p0_1_get_node_dimensions_handles_load_only_and_stubs(tmp_path: Path) -> None:
    from sqlalchemy.orm import load_only

    from app.agents.ops.spatial import get_node_dimensions

    engine, maker = await _make_isolated_db(tmp_path, "p0_1_spatial_dims.db")
    try:
        async with maker() as seed_db:
            u = User(username="p01_user", nickname="P01", password_hash="x")
            seed_db.add(u)
            await seed_db.flush()
            cvs = Canvas(user_id=u.id, space_type="personal", title="Spatial P0-1")
            seed_db.add(cvs)
            await seed_db.flush()
            nd = CanvasNode(
                canvas_id=cvs.id,
                node_type="image",
                title="Unloaded Output Image",
                position_x=10.0,
                position_y=20.0,
                width=None,
                height=None,
                config={"params": {"ratio": "16:9"}},
                output={"url": "https://example.com/a.png", "width": 1920, "height": 1080},
            )
            seed_db.add(nd)
            await seed_db.commit()
            cid = cvs.id

        async with maker() as db:
            loaded = list(
                (
                    await db.scalars(
                        select(CanvasNode)
                        .options(
                            load_only(
                                CanvasNode.id,
                                CanvasNode.node_type,
                                CanvasNode.position_x,
                                CanvasNode.position_y,
                                CanvasNode.width,
                                CanvasNode.height,
                                CanvasNode.config,
                            )
                        )
                        .where(CanvasNode.canvas_id == cid)
                    )
                ).all()
            )
            assert len(loaded) == 1
            orm_nd = loaded[0]
            assert "output" in sa_inspect(orm_nd).unloaded
            # Must NOT trigger lazy-load (MissingGreenlet) even when width/height are None
            w, h = get_node_dimensions(orm_nd)
            assert (w, h) == (336.0, 232.0)
            assert "output" in sa_inspect(orm_nd).unloaded
    finally:
        await engine.dispose()

    # Non-ORM SimpleNamespace stubs must NOT raise NoInspectionAvailable
    stub_text = SimpleNamespace(
        node_type="text",
        width=None,
        height=None,
        config={},
        output={"text": "x" * 300},
    )
    assert get_node_dimensions(stub_text) == (320.0, 360.0)
    stub_no_output = SimpleNamespace(
        node_type="audio",
        width=None,
        height=None,
        config={},
    )
    assert get_node_dimensions(stub_no_output) == (336.0, 212.0)


# 18. P2-2: release_readonly_tx refuses to commit dirty/locked transactions across savepoint, flush+GC, Core
# DML & FOR UPDATE
@pytest.mark.asyncio
async def test_p2_2_release_readonly_tx_guards_writes_and_row_locks(tmp_path: Path) -> None:
    engine, maker = await _make_isolated_db(tmp_path, "p2_2_readonly_tx.db")
    try:
        async with maker() as seed_db:
            u = User(username="p22_user", nickname="Original", password_hash="x")
            seed_db.add(u)
            await seed_db.commit()
            uid = u.id

        # (a) Pure read-only query releases cleanly
        async with maker() as db:
            row = await db.scalar(select(User).where(User.id == uid))
            assert row is not None and row.nickname == "Original"
            assert db.in_transaction()
            assert await release_readonly_tx(db) is True
            assert not db.in_transaction()

        # (b) Nested savepoint rollback on a dirty flushed outer tx must NOT clear outer dirty flag
        async with maker() as db:
            row = await db.scalar(select(User).where(User.id == uid))
            assert row is not None
            row.nickname = "DirtyOuter"
            await db.flush()
            assert not db.dirty  # flushed!
            try:
                async with db.begin_nested():
                    row.nickname = "InnerSavepoint"
                    await db.flush()
                    raise RuntimeError("abort savepoint")
            except RuntimeError:
                pass
            assert not db.in_nested_transaction()
            assert await release_readonly_tx(db) is False
            assert db.in_transaction()
            await db.rollback()

        async with maker() as check_db:
            u_chk = await check_db.get(User, uid)
            assert u_chk is not None and u_chk.nickname == "Original"

        # (c) Flushed-and-GC'd db.add() leaves db.new empty; release_readonly_tx MUST refuse to commit
        async def _add_and_flush_ephemeral(sess: AsyncSession) -> None:
            ephemeral = User(username="p22_ephemeral", nickname="Ghost", password_hash="x")
            sess.add(ephemeral)
            await sess.flush()

        async with maker() as db:
            await _add_and_flush_ephemeral(db)
            gc.collect()
            assert not db.new and not db.dirty and not db.deleted
            assert await release_readonly_tx(db) is False
            await db.rollback()

        async with maker() as check_db:
            ghost = await check_db.scalar(select(User).where(User.username == "p22_ephemeral"))
            assert ghost is None

        # (d) Core update() leaves ORM dirty sets empty; release_readonly_tx MUST refuse to commit
        async with maker() as db:
            await db.execute(update(User).where(User.id == uid).values(nickname="CoreMutated"))
            assert not db.new and not db.dirty and not db.deleted
            assert await release_readonly_tx(db) is False
            await db.rollback()

        async with maker() as check_db:
            u_chk2 = await check_db.get(User, uid)
            assert u_chk2 is not None and u_chk2.nickname == "Original"

        # (e) select().with_for_update() holds row lock; release_readonly_tx refuses until root commit resets flag
        async with maker() as db:
            locked = await db.scalar(select(User).where(User.id == uid).with_for_update())
            assert locked is not None
            assert await release_readonly_tx(db) is False
            await db.commit()
            # After root commit, subsequent pure read-only query releases cleanly!
            _ = await db.scalar(select(User.id).where(User.id == uid))
            assert db.in_transaction()
            assert await release_readonly_tx(db) is True
            assert not db.in_transaction()
    finally:
        await engine.dispose()


# 19. P1-8: Bootstrap version trimming emits versions_max_version & guards legacy active_version_id;
#     _merge_node_output handles mixed id/no-id trimmed collisions + active_version_id sync + in-place edits
def test_p1_8_bootstrap_trim_and_merge_node_output_version_safety() -> None:
    from app.api.v1.canvas_elements import _merge_node_output
    from app.api.v1.canvases import _trim_node_output_versions_for_bootstrap

    # 1. Bootstrap trimming: versions_max_version & legacy mismatched active_version_id guard
    nd_dirty_vid = SimpleNamespace(
        output={
            "url": "https://cdn.example/v5.png",
            "active_version": 5,
            "active_version_id": "legacy-v1-id",  # stale ID pointing to v1 instead of v5!
            "versions": [
                {"id": "legacy-v1-id", "version": 1, "url": "https://cdn.example/v1.png"},
                {"id": "v5-id", "version": 5, "url": "https://cdn.example/v5.png"},
            ],
        }
    )
    nd_valid_vid = SimpleNamespace(
        output={
            "url": "https://cdn.example/a2.png",
            "active_version": 2,
            "active_version_id": "v2-id",
            "versions": [
                {"id": "v1-id", "version": 1, "url": "https://cdn.example/a1.png"},
                {"id": "v2-id", "version": 2, "url": "https://cdn.example/a2.png"},
            ],
        }
    )
    _trim_node_output_versions_for_bootstrap(SimpleNamespace(nodes=[nd_dirty_vid, nd_valid_vid]))  # type: ignore[arg-type]

    assert nd_dirty_vid.output["versions_count"] == 2
    assert nd_dirty_vid.output["versions_max_version"] == 5
    assert nd_dirty_vid.output["versions_trimmed"] is True
    assert len(nd_dirty_vid.output["versions"]) == 1
    assert nd_dirty_vid.output["versions"][0]["version"] == 5
    assert nd_dirty_vid.output["versions"][0]["id"] == "v5-id"

    assert nd_valid_vid.output["versions_max_version"] == 2
    assert nd_valid_vid.output["versions"][0]["id"] == "v2-id"

    # 2. _merge_node_output: mixed id / no-id trimmed collision remaps version & updates active_version
    existing_out = {
        "url": "https://cdn.example/v1.png",
        "active_version": 1,
        "active_version_id": "v1-id",
        "versions": [
            {
                "id": "v1-id",
                "version": 1,
                "url": "https://cdn.example/v1.png",
                "created_at": "2026-01-01T00:00:00Z",
            },
            {
                "id": "v2-id",
                "version": 2,
                "url": "https://cdn.example/v2.png",
                "created_at": "2026-01-02T00:00:00Z",
            },
        ],
    }
    trimmed_upload_patch = {
        "url": "https://cdn.example/uploaded.png",
        "active_version": 2,
        "versions_trimmed": True,
        "versions_count": 2,
        "versions_max_version": 2,
        "versions": [
            {
                "id": "v1-id",
                "version": 1,
                "url": "https://cdn.example/v1.png",
                "created_at": "2026-01-01T00:00:00Z",
            },
            {
                # No "id" — naively chose version=2 on a trimmed client!
                "version": 2,
                "url": "https://cdn.example/uploaded.png",
                "created_at": "2026-01-03T00:00:00Z",
            },
        ],
    }
    merged = _merge_node_output(existing_out, trimmed_upload_patch)
    assert "versions_trimmed" not in merged
    assert "versions_count" not in merged
    assert "versions_max_version" not in merged
    assert merged["active_version"] == 3
    assert "active_version_id" not in merged  # v3 has no id, stale v1-id cleared!
    ver_nums = [v["version"] for v in merged["versions"]]
    assert ver_nums == [1, 2, 3]
    assert merged["versions"][1]["id"] == "v2-id"
    assert merged["versions"][1]["url"] == "https://cdn.example/v2.png"
    assert merged["versions"][2]["url"] == "https://cdn.example/uploaded.png"

    # 3. Switching active_version to v2 automatically syncs active_version_id -> "v2-id"
    switched = _merge_node_output(
        merged,
        {
            "url": "https://cdn.example/v2.png",
            "active_version": 2,
        },
    )
    assert switched["active_version"] == 2
    assert switched["active_version_id"] == "v2-id"

    # 4. In-place metadata edit (same id + same created_at) must NOT duplicate or remap version
    edited = _merge_node_output(
        switched,
        {
            "versions_trimmed": True,
            "versions": [
                {
                    "id": "v2-id",
                    "version": 2,
                    "label": "Hero Cut",
                    "created_at": "2026-01-02T00:00:00Z",
                }
            ],
        },
    )
    assert [v["version"] for v in edited["versions"]] == [1, 2, 3]
    v2_entry = next(v for v in edited["versions"] if v["version"] == 2)
    assert v2_entry["label"] == "Hero Cut"
    assert v2_entry["url"] == "https://cdn.example/v2.png"


# 20. Round 2 P1-1: audit_scope snapshots ORM objects eagerly, survives db.rollback() & load_only,
#     and falls back to ctx dict snapshot when an explicit expired preloaded_user is passed.
@pytest.mark.asyncio
async def test_round2_p1_1_usage_audit_survives_db_rollback_and_load_only(
    tmp_path: Path,
) -> None:
    from sqlalchemy.orm import load_only

    from app.services.usage_audit import (
        audit_scope,
        begin_audit,
        current_audit_context_var,
        record_completed_audit,
        set_audit_session_factory,
    )

    engine, maker = await _make_isolated_db(tmp_path, "round2_p1_1_audit.db")
    set_audit_session_factory(maker)
    try:
        async with maker() as seed_db:
            user = User(
                username="byok_audit_u1",
                nickname="AuditNick",
                password_hash="x",
                provider_credentials={"deepseek_api_key": "sk-byok-secret"},
            )
            seed_db.add(user)
            await seed_db.flush()
            team = Team(owner_id=user.id, name="AuditTeam")
            seed_db.add(team)
            await seed_db.flush()
            folder = CanvasFolder(
                user_id=user.id,
                space_type="team",
                team_id=team.id,
                name="AuditFolder",
            )
            seed_db.add(folder)
            await seed_db.flush()
            canvas = Canvas(
                user_id=user.id,
                space_type="team",
                team_id=team.id,
                folder_id=folder.id,
                title="AuditCanvas",
            )
            seed_db.add(canvas)
            await seed_db.flush()
            node = CanvasNode(
                canvas_id=canvas.id,
                node_type="text",
                title="AuditNode",
            )
            seed_db.add(node)
            await seed_db.commit()
            uid, tid, fid, cid, nid = user.id, team.id, folder.id, canvas.id, node.id

        # (a) Live ORM objects in audit_scope survive db.rollback() without MissingGreenlet
        async with maker() as db:
            live_user = await db.get(User, uid)
            live_team = await db.get(Team, tid)
            live_folder = await db.get(CanvasFolder, fid)
            live_canvas = await db.get(Canvas, cid)
            live_node = await db.get(CanvasNode, nid)
            assert (
                live_user is not None
                and live_team is not None
                and live_folder is not None
                and live_canvas is not None
                and live_node is not None
            )

            with audit_scope(
                user_id=uid,
                canvas_id=cid,
                node_id=nid,
                preloaded_user=live_user,
                preloaded_canvas=live_canvas,
                preloaded_folder=live_folder,
                preloaded_team=live_team,
                preloaded_node=live_node,
            ):
                ctx_now = current_audit_context_var.get()
                assert ctx_now is not None
                assert isinstance(ctx_now.preloaded_user, dict)
                assert isinstance(ctx_now.preloaded_canvas, dict)

                # Rollback expires all ORM attributes on the caller's live session!
                await db.rollback()
                assert sa_inspect(live_user).expired
                assert sa_inspect(live_canvas).expired

                handle = await begin_audit(
                    category="llm",
                    provider="deepseek",
                    model_id="deepseek-chat",
                    action="rollback_scope_test",
                )
                assert handle.audit_id is not None

                # (b) Explicit expired preloaded_user must NOT crash or overwrite intact ctx dict snapshot
                with audit_scope(
                    user_id=uid,
                    canvas_id=cid,
                    preloaded_user={
                        "id": uid,
                        "username": "from_ctx_snapshot",
                        "nickname": "CtxNick",
                        "provider_credentials": {"deepseek_api_key": "sk-ctx-byok"},
                    },
                ):
                    rec_expired_id = await record_completed_audit(
                        category="llm",
                        provider="deepseek",
                        model_id="deepseek-chat",
                        action="explicit_expired_fallback_test",
                        preloaded_user=live_user,
                    )
                    assert rec_expired_id is not None

        # (c) load_only ORM objects missing provider_credentials/team_id/folder_id fall back cleanly to DB
        async with maker() as db:
            partial_user = await db.scalar(
                select(User).options(load_only(User.id, User.username)).where(User.id == uid)
            )
            partial_canvas = await db.scalar(
                select(Canvas).options(load_only(Canvas.id, Canvas.title)).where(Canvas.id == cid)
            )
            assert partial_user is not None and partial_canvas is not None
            assert "provider_credentials" in sa_inspect(partial_user).unloaded
            assert "team_id" in sa_inspect(partial_canvas).unloaded

            with audit_scope(
                user_id=uid,
                canvas_id=cid,
                preloaded_user=partial_user,
                preloaded_canvas=partial_canvas,
            ):
                assert "provider_credentials" in sa_inspect(partial_user).unloaded
                assert "team_id" in sa_inspect(partial_canvas).unloaded
                rec_load_only_id = await record_completed_audit(
                    category="llm",
                    provider="deepseek",
                    model_id="deepseek-chat",
                    action="load_only_fallback_test",
                )
                assert rec_load_only_id is not None

        async with maker() as verify_db:
            row_a = await verify_db.get(UsageAuditLog, handle.audit_id)
            assert row_a is not None
            assert row_a.username_snapshot == "byok_audit_u1"
            assert row_a.key_source == "byok"
            assert row_a.space_type == "team"
            assert row_a.team_id == tid
            assert row_a.team_name_snapshot == "AuditTeam"
            assert row_a.folder_id == fid
            assert row_a.folder_name_snapshot == "AuditFolder"
            assert row_a.canvas_title_snapshot == "AuditCanvas"
            assert row_a.node_title_snapshot == "AuditNode"

            row_b = await verify_db.get(UsageAuditLog, rec_expired_id)
            assert row_b is not None
            assert row_b.username_snapshot == "from_ctx_snapshot"
            assert row_b.key_source == "byok"

            row_c = await verify_db.get(UsageAuditLog, rec_load_only_id)
            assert row_c is not None
            assert row_c.username_snapshot == "byok_audit_u1"
            assert row_c.key_source == "byok"
            assert row_c.space_type == "team"
            assert row_c.team_id == tid
            assert row_c.team_name_snapshot == "AuditTeam"
            assert row_c.folder_id == fid
            assert row_c.folder_name_snapshot == "AuditFolder"
            assert row_c.canvas_title_snapshot == "AuditCanvas"
    finally:
        set_audit_session_factory(None)
        await engine.dispose()


# 21. Round 2 P1-4: pop_run_messages_checkpoint_meta clears inline/checkpoint state before lease_epoch
#     bump and returns deduplicated (epoch, token) cleanup targets including legacy (None, None).
@pytest.mark.asyncio
async def test_round2_p1_4_pop_run_messages_checkpoint_meta_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.orchestration import lease as lease_mod
    from app.orchestration.lease import (
        cleanup_run_messages_checkpoints,
        pop_run_messages_checkpoint_meta,
    )

    state: dict[str, Any] = {
        "messages_json": '[{"kind": "request"}]',
        "partial_thinking": "thinking-buf",
        "partial_text": "draft-buf",
        "throttler_thinking_sec": 4.25,
        "messages_checkpoint_in_redis": True,
        "messages_checkpoint_epoch": 7,
        "messages_checkpoint_token": "  tok_abc123  ",
        "lease_epoch": 9,
    }
    targets = pop_run_messages_checkpoint_meta(state)
    # Caller bumps lease_epoch AFTER popping metadata
    state["lease_epoch"] = int(state.get("lease_epoch") or 0) + 1

    assert state["messages_json"] is None
    assert state["partial_thinking"] == ""
    assert state["partial_text"] == ""
    assert state["throttler_thinking_sec"] == 0.0
    assert state["messages_checkpoint_in_redis"] is False
    assert "messages_checkpoint_epoch" not in state
    assert "messages_checkpoint_token" not in state
    assert state["lease_epoch"] == 10
    assert targets == [(7, "tok_abc123"), (9, None), (None, None)]

    # Deduplication when checkpoint epoch == lease_epoch with no token
    dedup_state: dict[str, Any] = {
        "messages_checkpoint_epoch": 5,
        "messages_checkpoint_token": "   ",
        "lease_epoch": 5,
    }
    assert pop_run_messages_checkpoint_meta(dedup_state) == [(5, None), (None, None)]

    # Booleans must NOT be treated as int epochs
    bool_state: dict[str, Any] = {
        "messages_checkpoint_epoch": True,
        "lease_epoch": False,
        "messages_checkpoint_token": "",
    }
    assert pop_run_messages_checkpoint_meta(bool_state) == [(None, None)]

    # Post-commit cleanup tolerates Redis failures and continues through all unique targets
    calls: list[tuple[str, int | None, str | None]] = []

    async def _fake_delete_cp(run_id: str, *, epoch: int | None = None, token: str | None = None) -> None:
        calls.append((run_id, epoch, token))
        if len(calls) == 1:
            raise RuntimeError("simulated redis outage")

    monkeypatch.setattr(lease_mod, "delete_run_messages_checkpoint", _fake_delete_cp)
    await cleanup_run_messages_checkpoints(
        "run-cp-1",
        [(7, "tok_abc123"), (9, None), (9, None), (None, None)],
    )
    assert calls == [
        ("run-cp-1", 7, "tok_abc123"),
        ("run-cp-1", 9, None),
        ("run-cp-1", None, None),
    ]


# 22. Round 2 P1-5 & P2-8: _merge_node_output handles non-trimmed collisions, mixed id/no-id
#     content collisions without breaking metadata patches, stale active_version_id self-healing,
#     and _apply_node_patch_updates skips explicit None on non-nullable columns.
def test_round2_p1_5_p2_8_merge_node_output_and_null_patch_guards() -> None:
    from app.api.v1.canvas_elements import _apply_node_patch_updates, _merge_node_output

    # (a) Non-trimmed concurrent v2 collision remaps to v3 and updates active_version/active_version_id
    existing_out = {
        "url": "https://cdn.example/server-v2.png",
        "active_version": 2,
        "active_version_id": "v2-server",
        "versions": [
            {
                "id": "v1-id",
                "version": 1,
                "url": "https://cdn.example/v1.png",
                "created_at": "2026-01-01T00:00:00Z",
            },
            {
                "id": "v2-server",
                "version": 2,
                "url": "https://cdn.example/server-v2.png",
                "created_at": "2026-01-02T00:00:00Z",
            },
        ],
    }
    non_trimmed_collision_patch = {
        "url": "https://cdn.example/client-v2.png",
        "active_version": 2,
        "active_version_id": "v2-client",
        "versions": [
            {
                "id": "v2-client",
                "version": 2,
                "url": "https://cdn.example/client-v2.png",
                "created_at": "2026-01-03T00:00:00Z",
            }
        ],
    }
    merged_nt = _merge_node_output(existing_out, non_trimmed_collision_patch)
    assert [v["version"] for v in merged_nt["versions"]] == [1, 2, 3]
    assert merged_nt["versions"][1]["id"] == "v2-server"
    assert merged_nt["versions"][1]["url"] == "https://cdn.example/server-v2.png"
    assert merged_nt["versions"][2]["id"] == "v2-client"
    assert merged_nt["versions"][2]["url"] == "https://cdn.example/client-v2.png"
    assert merged_nt["active_version"] == 3
    assert merged_nt["active_version_id"] == "v2-client"

    # (b) Mixed id / no-id content collision (different url, no created_at) remaps cleanly
    mixed_content_collision = _merge_node_output(
        existing_out,
        {
            "url": "https://cdn.example/anonymous-v2.png",
            "active_version": 2,
            "versions": [
                {
                    "version": 2,
                    "url": "https://cdn.example/anonymous-v2.png",
                }
            ],
        },
    )
    assert [v["version"] for v in mixed_content_collision["versions"]] == [1, 2, 3]
    assert mixed_content_collision["versions"][1]["id"] == "v2-server"
    assert mixed_content_collision["versions"][2]["url"] == "https://cdn.example/anonymous-v2.png"
    assert mixed_content_collision["active_version"] == 3
    assert "active_version_id" not in mixed_content_collision

    # (c) Metadata-only patch without id MUST merge in-place onto v2 (never split a URL-less v3!)
    meta_only = _merge_node_output(
        existing_out,
        {
            "versions": [
                {
                    "version": 2,
                    "label": "Hero Cut",
                }
            ],
        },
    )
    assert [v["version"] for v in meta_only["versions"]] == [1, 2]
    assert meta_only["versions"][1]["id"] == "v2-server"
    assert meta_only["versions"][1]["url"] == "https://cdn.example/server-v2.png"
    assert meta_only["versions"][1]["label"] == "Hero Cut"

    # (d) Stale active_version_id self-heals even when active_version == cur_active_ver
    stale_vid_existing = {
        "url": "https://cdn.example/server-v2.png",
        "active_version": 2,
        "active_version_id": "stale-wrong-id",
        "versions": [
            {"id": "v1-id", "version": 1, "url": "https://cdn.example/v1.png"},
            {"id": "v2-real-id", "version": 2, "url": "https://cdn.example/server-v2.png"},
        ],
    }
    healed = _merge_node_output(stale_vid_existing, {"active_version": 2})
    assert healed["active_version"] == 2
    assert healed["active_version_id"] == "v2-real-id"

    no_id_existing = {
        "url": "https://cdn.example/v2.png",
        "active_version": 2,
        "active_version_id": "stale-wrong-id",
        "versions": [{"version": 2, "url": "https://cdn.example/v2.png"}],
    }
    healed_pop = _merge_node_output(no_id_existing, {"active_version": 2})
    assert healed_pop["active_version"] == 2
    assert "active_version_id" not in healed_pop

    # (e) P2-8: _apply_node_patch_updates skips explicit None on non-nullable cols, allows width/height=None
    nd = CanvasNode(
        canvas_id="cvs-null-guard",
        node_type="image",
        title="OriginalTitle",
        status="done",
        execution_mode="manual",
        position_x=10.0,
        position_y=20.0,
        width=320.0,
        height=240.0,
        config={"prompt": "keep"},
        output={"url": "https://cdn.example/keep.png"},
        summary="KeepSummary",
    )
    changed_noop = _apply_node_patch_updates(
        nd,
        {
            "title": None,
            "status": None,
            "execution_mode": None,
            "position_x": None,
            "position_y": None,
            "config": None,
            "output": None,
            "summary": None,
        },
    )
    assert changed_noop is False
    assert nd.title == "OriginalTitle"
    assert nd.status == "done"
    assert nd.execution_mode == "manual"
    assert nd.position_x == 10.0
    assert nd.position_y == 20.0
    assert nd.config == {"prompt": "keep"}
    assert nd.output == {"url": "https://cdn.example/keep.png"}
    assert nd.summary == "KeepSummary"

    changed_dims = _apply_node_patch_updates(
        nd,
        {"width": None, "height": None, "title": None},
    )
    assert changed_dims is True
    assert nd.width is None
    assert nd.height is None
    assert nd.title == "OriginalTitle"


# 23. Round 2 P2-3: release_readonly_tx safely returns False on PendingRollback (is_active=False)
#     and inside explicit `async with db.begin():` / `await db.begin()` transaction blocks.
@pytest.mark.asyncio
async def test_round2_p2_3_release_readonly_tx_guards_pending_rollback_and_explicit_begin(
    tmp_path: Path,
) -> None:
    from sqlalchemy.exc import IntegrityError

    engine, maker = await _make_isolated_db(tmp_path, "round2_p2_3_readonly_tx.db")
    try:
        async with maker() as seed_db:
            seed_db.add(User(username="p23_unique_user", nickname="Seed", password_hash="x"))
            await seed_db.commit()

        # (a) PendingRollback state (`db.is_active is False`): returns False without raising!
        async with maker() as db:
            db.add(User(username="p23_unique_user", nickname="Dup", password_hash="x"))
            with pytest.raises(IntegrityError):
                await db.flush()
            assert db.in_transaction()
            assert db.is_active is False
            assert await release_readonly_tx(db) is False
            await db.rollback()

        # (b) Explicit `async with db.begin():` block: MUST NOT prematurely commit!
        async with maker() as db:
            async with db.begin():
                found = await db.scalar(select(User.id).where(User.username == "p23_unique_user"))
                assert found is not None
                assert await release_readonly_tx(db) is False
                assert db.in_transaction()

        # (c) Manual `await db.begin()` (origin=BEGIN, not AUTOBEGIN): MUST return False!
        async with maker() as db:
            await db.begin()
            found2 = await db.scalar(select(User.id).where(User.username == "p23_unique_user"))
            assert found2 is not None
            assert await release_readonly_tx(db) is False
            assert db.in_transaction()
            await db.rollback()

        # (d) Implicit autobegin read-only query still releases cleanly
        async with maker() as db:
            found3 = await db.scalar(select(User.id).where(User.username == "p23_unique_user"))
            assert found3 is not None
            assert db.in_transaction()
            assert await release_readonly_tx(db) is True
            assert not db.in_transaction()
    finally:
        await engine.dispose()


# 24. Round 2 P2-9: search_workspace bounded min-heap early-stop preserves exact Top-K ranking
#     past untrusted captions, skips tail trust checks, and appends '+' only on unverified tail.
@pytest.mark.asyncio
async def test_round2_p2_9_search_workspace_min_heap_early_stop_and_tail_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agents.tools import workspace_tools as wt_mod
    from app.agents.tools.workspace_tools import search_workspace

    engine, maker = await _make_isolated_db(tmp_path, "round2_p2_9_heap.db")
    try:
        storage = LocalStorageProvider(
            Settings(
                storage_local_root=str(tmp_path / "wt_store"),
                storage_public_base_url="http://localhost:8000/static/storage",
                deepseek_api_key="sk-test",
            )
        )
        models = ModelRegistry(Settings(deepseek_api_key="sk-test"))

        async with maker() as seed_db:
            user = User(username="p29_user", nickname="HeapTester", password_hash="x")
            seed_db.add(user)
            await seed_db.flush()
            cvs = Canvas(user_id=user.id, space_type="personal", title="HeapCanvas")
            seed_db.add(cvs)
            await seed_db.flush()
            # 25 strong base-title matches + 10 caption-only tail matches (base_score == 0)
            for i in range(25):
                seed_db.add(
                    CanvasNode(
                        canvas_id=cvs.id,
                        node_type="image",
                        title=f"nebula_alpha_{i:02d}",
                        summary="nebula alpha shot",
                        output={"url": f"https://cdn.example/base_{i}.png"},
                    )
                )
            for i in range(10):
                seed_db.add(
                    CanvasNode(
                        canvas_id=cvs.id,
                        node_type="image",
                        title=f"other_clip_{i:02d}",
                        summary="plain clip",
                        output={
                            "url": f"https://cdn.example/tail_{i}.png",
                            "media_caption": "nebula background detail",
                            "media_caption_url": f"https://cdn.example/tail_{i}.png",
                        },
                    )
                )
            # Separate small query set (3 hits, no early break -> exact count without '+')
            for i in range(3):
                seed_db.add(
                    CanvasNode(
                        canvas_id=cvs.id,
                        node_type="text",
                        title=f"small_unique_token_{i}",
                        summary="small_unique_token",
                    )
                )
            await seed_db.commit()
            uid, cid = user.id, cvs.id

        trust_calls: list[str] = []

        async def _fake_trust(out: dict[str, Any], **_kwargs: Any) -> bool:
            trust_calls.append(str(out.get("url") or ""))
            return "trusted_" in str(out.get("url") or "")

        monkeypatch.setattr(wt_mod, "_is_media_caption_trusted", _fake_trust)

        async with maker() as db:
            deps = AgentDeps(
                canvas_id=cid,
                db=db,
                models=models,
                storage=storage,
                run_id="run-p29",
                cost=RunCostTracker(budget_cny=10.0),
                aliases=AliasRegistry([]),
                requester_user_id=uid,
            )
            ctx = SimpleNamespace(deps=deps, tool_call_id="tc-p29")

            # (a) 25 strong base matches fill Top-25 heap -> breaks BEFORE verifying any caption-only tail!
            out_tail = await search_workspace(ctx, scope="nodes", query="nebula")  # type: ignore[arg-type]
            assert trust_calls == []
            assert "画布检索共命中 25+ 项" in out_tail

            # (b) Small dataset keeps exact count with no '+' suffix
            out_small = await search_workspace(ctx, scope="nodes", query="small_unique_token")  # type: ignore[arg-type]
            assert "画布检索共命中 3 项" in out_small
            assert "3+" not in out_small

        # (c) Untrusted high-caption candidates must NOT cause early-stop before real high-scoring hits
        async with maker() as seed_db2:
            cvs2 = Canvas(user_id=uid, space_type="personal", title="HeapCanvasUntrusted")
            seed_db2.add(cvs2)
            await seed_db2.flush()
            # 26 nodes with low base score ("comet" in summary) + untrusted caption boosting score
            for i in range(26):
                seed_db2.add(
                    CanvasNode(
                        canvas_id=cvs2.id,
                        node_type="image",
                        title=f"clip_{i:02d}",
                        summary="comet",
                        output={
                            "url": f"https://cdn.example/untrusted_{i}.png",
                            "media_caption": "comet comet comet comet",
                            "media_caption_url": f"https://cdn.example/untrusted_{i}.png",
                        },
                    )
                )
            # 1 real title match ("comet") that scores higher than summary-only once captions are rejected
            seed_db2.add(
                CanvasNode(
                    canvas_id=cvs2.id,
                    node_type="image",
                    title="comet",
                    summary="hero comet frame",
                    output={"url": "https://cdn.example/hero_comet.png"},
                )
            )
            await seed_db2.commit()
            cid2 = cvs2.id

        trust_calls.clear()
        async with maker() as db2:
            deps2 = AgentDeps(
                canvas_id=cid2,
                db=db2,
                models=models,
                storage=storage,
                run_id="run-p29-2",
                cost=RunCostTracker(budget_cny=10.0),
                aliases=AliasRegistry([]),
                requester_user_id=uid,
            )
            ctx2 = SimpleNamespace(deps=deps2, tool_call_id="tc-p29-2")
            out_untrusted = await search_workspace(ctx2, scope="nodes", query="comet")  # type: ignore[arg-type]
            assert "「comet」" in out_untrusted
            # All 27 nodes have base_score > 0 -> exact total count 27 (no '+')
            assert "画布检索共命中 27 项" in out_untrusted
            assert "27+" not in out_untrusted
    finally:
        await engine.dispose()
