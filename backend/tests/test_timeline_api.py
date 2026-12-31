"""Comprehensive API, Redis job, version-sync, snapshot-strip, clone-remap & rough-cut tests for Timeline Studio."""

from __future__ import annotations

import asyncio
import base64
import functools
import io
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import imageio_ffmpeg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.ops.serializers import _node_snapshot, serialize_node_for_sse
from app.api.v1.canvas_elements import _merge_node_output
from app.core.config import Settings
from app.core.database import get_db
from app.main import app
from app.models import Base
from app.models.canvas import CanvasNode
from app.services import timeline_jobs as tj
from app.services.image_studio import load_studio_media_to_path, load_studio_media_to_path_sync
from app.services.media_anchors import clear_media_anchors_lru
from app.services.rough_cut import apply_timeline_render_version, build_timeline_node_config
from app.services.timeline_spec import TimelineSpec, TimelineVideoClip
from app.storage.local import LocalStorageProvider
from app.workers.arq_worker import WorkerSettings, cron_cleanup_timeline_previews


class _FakeRedis:
    """Thread-safe in-memory async Redis supporting KV, NX/EX, ZSET, and basic Lua fallback."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(
        self,
        key: str,
        value: Any,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool:
        _ = ex
        if nx and key in self.kv:
            return False
        self.kv[key] = value.decode("utf-8") if isinstance(value, bytes) else str(value)
        return True

    async def delete(self, *keys: str) -> int:
        n = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                n += 1
        return n

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        bucket = self.zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in bucket:
                added += 1
            bucket[str(member)] = float(score)
        return added

    async def zrangebyscore(
        self,
        key: str,
        min_score: float | str,
        max_score: float | str,
        start: int | None = None,
        num: int | None = None,
    ) -> list[str]:
        bucket = self.zsets.get(key, {})
        lo = float("-inf") if min_score == "-inf" else float(min_score)
        hi = float("inf") if max_score in ("+inf", "inf") else float(max_score)
        items = [m for m, sc in sorted(bucket.items(), key=lambda x: x[1]) if lo <= sc <= hi]
        if start is not None and num is not None:
            return items[start : start + num]
        return items

    async def zrem(self, key: str, *members: str) -> int:
        bucket = self.zsets.get(key, {})
        n = 0
        for m in members:
            if m in bucket:
                del bucket[m]
                n += 1
        return n


class _FakeArqPool:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, fn_name: str, *args: Any, **kwargs: Any) -> Any:
        self.enqueued.append((fn_name, args, kwargs))
        return {"function": fn_name, "args": args, "kwargs": kwargs}


def _make_local_storage(tmp_path: Path) -> LocalStorageProvider:
    return LocalStorageProvider(
        Settings(
            storage_local_root=str(tmp_path / "storage"),
            storage_public_base_url="http://testserver/static/storage",
        )
    )


async def _register_user(
    client: AsyncClient,
    username: str,
    nickname: str,
) -> tuple[str, str, dict[str, str]]:
    res = await client.post(
        "/api/v1/auth/register",
        json={"username": username, "nickname": nickname, "password": "password123"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return (
        body["user"]["id"],
        body["access_token"],
        {"Authorization": f"Bearer {body['access_token']}"},
    )


@functools.lru_cache(maxsize=16)
def _cached_synth_mp4_bytes(color: str, duration: float, with_audio: bool) -> bytes:
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "clip.mp4"
        cmd = [
            exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=160x90:d={duration}:r=24",
        ]
        if with_audio:
            cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"])
        cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-threads", "2", "-pix_fmt", "yuv420p"])
        if with_audio:
            cmd.extend(["-c:a", "aac", "-ar", "44100", "-ac", "2", "-shortest"])
        cmd.append(str(out))
        subprocess.run(cmd, check=True, capture_output=True)
        return out.read_bytes()


def _synth_mp4_bytes(
    work_dir: Path,
    name: str,
    *,
    color: str = "blue",
    duration: float = 1.2,
    with_audio: bool = True,
) -> bytes:
    data = _cached_synth_mp4_bytes(color, round(float(duration), 3), bool(with_audio))
    (work_dir / name).write_bytes(data)
    return data


@functools.lru_cache(maxsize=16)
def _cached_synth_wav_bytes(duration: float, freq: int) -> bytes:
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "clip.wav"
        subprocess.run(
            [
                exe,
                "-y",
                "-hide_banner",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:duration={duration}",
                "-ar",
                "44100",
                "-ac",
                "2",
                str(out),
            ],
            check=True,
            capture_output=True,
        )
        return out.read_bytes()


def _synth_wav_bytes(work_dir: Path, name: str, *, duration: float = 1.4, freq: int = 660) -> bytes:
    data = _cached_synth_wav_bytes(round(float(duration), 3), int(freq))
    (work_dir / name).write_bytes(data)
    return data


def test_worker_settings_registers_timeline_jobs_and_hourly_cron() -> None:
    fn_names = {f.coroutine.__name__ for f in WorkerSettings.functions}
    assert "render_timeline_job" in fn_names
    assert "export_timeline_bundle_job" in fn_names
    cron_names = {c.coroutine.__name__ for c in WorkerSettings.cron_jobs}
    assert "cron_cleanup_timeline_previews" in cron_names


def test_merge_node_output_preserves_server_only_timeline_snapshots() -> None:
    existing = {
        "url": "http://testserver/v2.mp4",
        "active_version": 2,
        "versions": [
            {
                "version": 1,
                "url": "http://testserver/v1.mp4",
                "timeline_spec": {"schema_version": 1, "revision": 1, "video_clips": [{"clip_id": "v_01"}]},
            },
            {
                "version": 2,
                "url": "http://testserver/v2.mp4",
                "timeline_spec": {"schema_version": 1, "revision": 2, "video_clips": [{"clip_id": "v_02"}]},
            },
        ],
    }
    # Client echoes stripped versions (`has_timeline_spec: True`, no `timeline_spec`)
    stripped_client_patch = {
        "active_version": 1,
        "versions": [
            {"version": 1, "url": "http://testserver/v1.mp4", "has_timeline_spec": True},
            {"version": 2, "url": "http://testserver/v2.mp4", "has_timeline_spec": True},
        ],
    }
    merged = _merge_node_output(existing, stripped_client_patch)
    assert merged["versions"][0]["timeline_spec"]["revision"] == 1
    assert merged["versions"][1]["timeline_spec"]["revision"] == 2
    assert "has_timeline_spec" not in merged["versions"][0]

    # Even `_replace_versions=True` (client deleting v1 and keeping stripped v2) preserves v2's snapshot!
    replaced = _merge_node_output(
        existing,
        {
            "_replace_versions": True,
            "active_version": 2,
            "versions": [{"version": 2, "url": "http://testserver/v2.mp4", "has_timeline_spec": True}],
        },
    )
    assert len(replaced["versions"]) == 1
    assert replaced["versions"][0]["timeline_spec"]["revision"] == 2


def test_apply_timeline_render_version_and_serializer_strip_vs_node_snapshot() -> None:
    spec1 = TimelineSpec(
        revision=3,
        video_clips=[TimelineVideoClip(clip_id="v_01", node_id="nod_1", in_sec=0.0, out_sec=1.0)],
    )
    node = CanvasNode(
        id="nod_tl",
        canvas_id="cvs_1",
        node_type="video",
        title="成片",
        status="done",
        config=build_timeline_node_config(
            spec1,
            ratio="16:9",
            resolution="720p",
            duration_sec=1.0,
            prompt_desc="初剪",
        ),
        output={"url": "u1", "active_version": 1, "versions": [{"version": 1, "url": "u1"}]},
    )

    # Matching base_revision=3 -> overwrites config.timeline_spec with bumped revision=4
    overwrote = apply_timeline_render_version(
        node,
        entry={"url": "u2", "ratio": "16:9", "resolution": "720p", "duration": 1.0},
        spec=spec1,
        base_revision=3,
        prompt_desc="r3渲染",
    )
    assert overwrote is True
    assert node.config["timeline_spec"]["revision"] == 4
    assert node.output["active_version"] == 2
    assert node.output["versions"][-1]["timeline_spec"]["revision"] == 4

    # Stale base_revision=3 when live config is now r4 -> appends v3 snapshot WITHOUT overwriting config!
    stale_spec = TimelineSpec(
        revision=3,
        video_clips=[TimelineVideoClip(clip_id="v_old", node_id="nod_1", in_sec=0.0, out_sec=0.8)],
    )
    overwrote2 = apply_timeline_render_version(
        node,
        entry={"url": "u3", "ratio": "16:9", "resolution": "720p", "duration": 0.8},
        spec=stale_spec,
        base_revision=3,
        prompt_desc="旧草稿渲染",
    )
    assert overwrote2 is False
    assert node.config["timeline_spec"]["revision"] == 4
    assert node.config["timeline_spec"]["video_clips"][0]["clip_id"] == "v_01"
    assert node.output["active_version"] == 3
    assert node.output["versions"][-1]["timeline_spec"]["video_clips"][0]["clip_id"] == "v_old"

    # SSE serializer strips `timeline_spec` -> `has_timeline_spec: True`, while `_node_snapshot` preserves it
    sse_dict = serialize_node_for_sse(node)
    assert "timeline_spec" not in sse_dict["output"]["versions"][-1]
    assert sse_dict["output"]["versions"][-1]["has_timeline_spec"] is True
    srv_snap = _node_snapshot(node)
    assert "timeline_spec" in srv_snap["output"]["versions"][-1]


@pytest.mark.asyncio
async def test_timeline_draft_render_concurrency_conflict_fallback_proxy_and_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_media_anchors_lru()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tl_api.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    local_storage = _make_local_storage(tmp_path)
    fake_redis = _FakeRedis()
    fake_arq = _FakeArqPool()
    published_events: list[tuple[str, dict[str, Any]]] = []

    async def _fake_pub(canvas_id: str, ev: Any) -> str:
        pl = ev.model_dump(mode="json") if hasattr(ev, "model_dump") else dict(ev)
        published_events.append((canvas_id, pl))
        return f"{len(published_events)}-0"

    monkeypatch.setattr("app.api.v1.canvases.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.api.v1.timeline.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.services.timeline_jobs.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.services.rough_cut.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.api.v1.shares.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.api.v1.canvases.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.core.redis.publish_canvas_event", _fake_pub)
    monkeypatch.setattr("app.core.redis.get_redis", lambda: fake_redis)
    monkeypatch.setattr("app.core.redis.get_arq_pool", lambda: asyncio.sleep(0, result=fake_arq))

    clip1_bytes = _synth_mp4_bytes(tmp_path, "c1.mp4", color="blue", duration=1.1, with_audio=False)
    clip2_bytes = _synth_mp4_bytes(tmp_path, "c2.mp4", color="red", duration=1.2, with_audio=True)
    vo_bytes = _synth_wav_bytes(tmp_path, "vo.wav", duration=1.5, freq=600)

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            uid_owner, _, h_owner = await _register_user(client, "tldir01", "总剪辑")
            uid_viewer, _, h_viewer = await _register_user(client, "tlviewer01", "只读审片")
            _, _, h_outsider = await _register_user(client, "tloutsider01", "外部用户")

            # Create team + invite viewer (read-only on team canvas)
            team_res = await client.post("/api/v1/teams", headers=h_owner, json={"name": "剪辑组"})
            assert team_res.status_code == 201
            team_id = team_res.json()["id"]
            await client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=h_owner,
                json={"identifier": "tlviewer01"},
            )
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "多轨剪辑画布", "space_type": "team", "team_id": team_id},
                )
            ).json()
            cid = cvs["id"]

            # Also store a private file belonging to outsider to verify BE-P0-1 403 pre-auth!
            s_c1 = await local_storage.put_bytes(
                clip1_bytes, object_key=f"canvas/{cid}/c1.mp4", content_type="video/mp4"
            )
            s_c2 = await local_storage.put_bytes(
                clip2_bytes, object_key=f"canvas/{cid}/c2.mp4", content_type="video/mp4"
            )
            s_vo = await local_storage.put_bytes(vo_bytes, object_key=f"canvas/{cid}/vo.wav", content_type="audio/wav")
            s_foreign = await local_storage.put_bytes(
                clip1_bytes,
                object_key="users/foreign_tenant_999/secret.mp4",
                content_type="video/mp4",
            )
            s_svg = await local_storage.put_bytes(
                b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
                object_key=f"canvas/{cid}/unrendered.svg",
                content_type="image/svg+xml",
            )

            async with session_factory() as s:
                vn1 = CanvasNode(
                    canvas_id=cid,
                    node_type="video",
                    title="镜头1",
                    status="done",
                    position_x=100.0,
                    position_y=120.0,
                    output={
                        "url": s_c1.public_url,
                        "object_key": s_c1.object_key,
                        "mime_type": "video/mp4",
                        "duration": 1.1,
                        "width": 160,
                        "height": 90,
                    },
                )
                vn2 = CanvasNode(
                    canvas_id=cid,
                    node_type="video",
                    title="镜头2",
                    status="done",
                    position_x=480.0,
                    position_y=120.0,
                    output={
                        "url": s_c2.public_url,
                        "object_key": s_c2.object_key,
                        "mime_type": "video/mp4",
                        "duration": 1.2,
                        "width": 160,
                        "height": 90,
                    },
                )
                an_vo = CanvasNode(
                    canvas_id=cid,
                    node_type="audio",
                    title="旁白1",
                    status="done",
                    position_x=100.0,
                    position_y=360.0,
                    output={
                        "url": s_vo.public_url,
                        "object_key": s_vo.object_key,
                        "mime_type": "audio/wav",
                        "duration": 1.5,
                    },
                )
                vn_svg = CanvasNode(
                    canvas_id=cid,
                    node_type="video",
                    title="占位镜头",
                    status="done",
                    output={
                        "url": s_svg.public_url,
                        "object_key": s_svg.object_key,
                        "mime_type": "image/svg+xml",
                    },
                )
                vn_foreign = CanvasNode(
                    canvas_id=cid,
                    node_type="video",
                    title="越权存储节点",
                    status="done",
                    output={
                        "url": s_foreign.public_url,
                        "object_key": s_foreign.object_key,
                        "mime_type": "video/mp4",
                    },
                )
                tn_sub = CanvasNode(
                    canvas_id=cid,
                    node_type="text",
                    title="字幕文本",
                    status="done",
                    output={"text": "第一句台词\n第二句台词"},
                )
                s.add_all([vn1, vn2, an_vo, vn_svg, vn_foreign, tn_sub])
                await s.commit()
                for n in (vn1, vn2, an_vo, vn_svg, vn_foreign, tn_sub):
                    await s.refresh(n)

            base_spec = {
                "schema_version": 1,
                "revision": 0,
                "canvas_ratio": "16:9",
                "resolution": "720p",
                "fps": 24,
                "clip_audio_mode": "duck",
                "video_clips": [
                    {
                        "clip_id": "v_01",
                        "node_id": vn1.id,
                        "title": "镜头1",
                        "in_sec": 0.0,
                        "out_sec": 1.0,
                        "hold_sec": 0.2,
                    },
                    {
                        "clip_id": "v_02",
                        "node_id": vn2.id,
                        "title": "镜头2",
                        "in_sec": 0.0,
                        "out_sec": 1.0,
                        "transition_in": {"type": "dissolve", "duration_sec": 0.2},
                    },
                ],
                "voice_clips": [
                    {
                        "clip_id": "vo_01",
                        "node_id": an_vo.id,
                        "start_sec": 0.0,
                        "anchor_clip_id": "v_01",
                        "anchor_offset_sec": 0.0,
                        "in_sec": 0.0,
                        "out_sec": 1.2,
                    }
                ],
                "sfx_clips": [
                    {
                        "clip_id": "sfx_01",
                        "source_type": "builtin_sfx",
                        "sfx_id": "sfx://whoosh_fast_01",
                        "lane": 0,
                        "start_sec": 1.0,
                        "anchor_clip_id": "v_02",
                        "anchor_offset_sec": -0.1,
                        "in_sec": 0.0,
                        "out_sec": 0.3,
                        "volume_db": -8.0,
                    }
                ],
                "subtitle": {
                    "enabled": True,
                    "source_node_id": tn_sub.id,
                    "style_preset": "cinema_clean",
                    "cues": [
                        {
                            "id": "sub_01",
                            "start_sec": 0.1,
                            "end_sec": 0.9,
                            "anchor_clip_id": "v_01",
                            "anchor_offset_sec": 0.1,
                            "text": "第一句中文对白",
                        }
                    ],
                },
            }

            # --- 1) Draft create & update + 409 conflict + viewer 403 ---
            r_viewer_draft = await client.post(
                f"/api/v1/canvases/{cid}/timeline-draft",
                headers=h_viewer,
                json={"timeline_spec": base_spec, "title": "偷改草稿"},
            )
            assert r_viewer_draft.status_code == 403

            r_draft = await client.post(
                f"/api/v1/canvases/{cid}/timeline-draft",
                headers=h_owner,
                json={"timeline_spec": base_spec, "title": "第1集精剪草稿", "operation_id": "retry-draft-00000001"},
            )
            assert r_draft.status_code == 200, r_draft.text
            draft_node = r_draft.json()["node"]
            tl_nid = draft_node["id"]
            assert draft_node["node_type"] == "video"
            assert draft_node["status"] == "idle"
            assert not draft_node["output"].get("url")
            assert r_draft.json()["revision"] == 1
            retry = await client.post(
                f"/api/v1/canvases/{cid}/timeline-draft",
                headers=h_owner,
                json={"timeline_spec": base_spec, "title": "第1集精剪草稿", "operation_id": "retry-draft-00000001"},
            )
            assert retry.status_code == 200 and retry.json()["node"]["id"] == tl_nid
            stale = await client.post(
                f"/api/v1/canvases/{cid}/timeline-draft",
                headers=h_owner,
                json={"timeline_spec": base_spec, "title": "修改后重试", "operation_id": "retry-draft-00000001"},
            )
            assert stale.status_code == 409 and stale.json()["draft_node_id"] == tl_nid
            assert stale.json()["current_title"] == "第1集精剪草稿"

            second = await client.post(
                f"/api/v1/canvases/{cid}/timeline-draft",
                headers=h_owner,
                json={"timeline_spec": base_spec, "title": "第1集精剪草稿乙", "operation_id": "retry-draft-00000002"},
            )
            assert second.status_code == 200
            other = second.json()["node"]
            assert other["id"] != tl_nid
            assert any(
                abs(other[pos] - draft_node[pos]) >= draft_node[dim]
                for pos, dim in (("position_x", "width"), ("position_y", "height"))
            )
            # Update draft r1 -> r2
            spec_r2 = {**base_spec, "fps": 30}
            r_put_ok = await client.put(
                f"/api/v1/canvases/{cid}/nodes/{tl_nid}/timeline-draft",
                headers=h_owner,
                json={"timeline_spec": spec_r2, "expected_revision": 1},
            )
            assert r_put_ok.status_code == 200
            assert r_put_ok.json()["revision"] == 2
            assert r_put_ok.json()["node"]["config"]["timeline_spec"]["fps"] == 30

            # Stale expected_revision=1 -> 409 with current_revision=2!
            r_put_409 = await client.put(
                f"/api/v1/canvases/{cid}/nodes/{tl_nid}/timeline-draft",
                headers=h_owner,
                json={"timeline_spec": base_spec, "expected_revision": 1},
            )
            assert r_put_409.status_code == 409
            assert r_put_409.json()["current_revision"] == 2
            assert "detail" in r_put_409.json()

            # --- 2) Offline check (400), BE-P0-1 cross-tenant storage check (403), revision mismatch (409) ---
            offline_spec = {
                **base_spec,
                "video_clips": [
                    {"clip_id": "v_off", "node_id": "nod_does_not_exist", "in_sec": 0.0, "out_sec": 1.0},
                    {"clip_id": "v_svg", "node_id": vn_svg.id, "in_sec": 0.0, "out_sec": 1.0},
                ],
            }
            r_off = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={"timeline_spec": offline_spec, "save_mode": "new_node", "quality": "final"},
            )
            assert r_off.status_code == 400
            assert r_off.json()["detail"].startswith("以下片段素材离线：")
            assert "v_off" in r_off.json()["detail"] and "v_svg" in r_off.json()["detail"]

            foreign_spec = {
                **base_spec,
                "video_clips": [{"clip_id": "v_steal", "node_id": vn_foreign.id, "in_sec": 0.0, "out_sec": 1.0}],
            }
            r_403_storage = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={"timeline_spec": foreign_spec, "save_mode": "export_only", "quality": "proxy"},
            )
            assert r_403_storage.status_code == 403

            r_render_409 = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={
                    "timeline_spec": spec_r2,
                    "target_node_id": tl_nid,
                    "expected_revision": 1,
                    "save_mode": "update_node",
                    "quality": "final",
                },
            )
            assert r_render_409.status_code == 409
            assert r_render_409.json()["current_revision"] == 2

            # Viewer RBAC on timeline-render: 403 on update_node/new_node, 202 on proxy & export_only
            r_v_deny = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_viewer,
                json={"timeline_spec": spec_r2, "save_mode": "new_node", "quality": "final"},
            )
            assert r_v_deny.status_code == 403

            r_v_proxy = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_viewer,
                json={"timeline_spec": spec_r2, "save_mode": "new_node", "quality": "proxy"},
            )
            assert r_v_proxy.status_code == 202
            v_proxy_job = r_v_proxy.json()["job_id"]
            # Outsider cannot cancel viewer's job (403/404), viewer can cancel own job
            r_out_cancel = await client.post(
                f"/api/v1/canvases/{cid}/render-jobs/{v_proxy_job}/cancel",
                headers=h_outsider,
            )
            assert r_out_cancel.status_code in (403, 404)
            r_v_cancel = await client.post(
                f"/api/v1/canvases/{cid}/render-jobs/{v_proxy_job}/cancel",
                headers=h_viewer,
            )
            assert r_v_cancel.status_code == 200 and r_v_cancel.json()["ok"] is True
            st_cancelled = (
                await client.get(
                    f"/api/v1/canvases/{cid}/render-jobs/{v_proxy_job}",
                    headers=h_viewer,
                )
            ).json()
            assert st_cancelled["status"] == "cancelled"

            # --- 3) Per-user concurrency: 1 final + 1 proxy allowed; 2nd final -> 429; 2nd proxy -> 429 ---
            r_fin_1 = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={
                    "timeline_spec": spec_r2,
                    "target_node_id": tl_nid,
                    "expected_revision": 2,
                    "save_mode": "update_node",
                    "quality": "final",
                },
            )
            assert r_fin_1.status_code == 202
            job_fin_1 = r_fin_1.json()["job_id"]

            r_prx_1 = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={
                    "timeline_spec": spec_r2,
                    "save_mode": "export_only",
                    "quality": "proxy",
                },
            )
            assert r_prx_1.status_code == 202
            job_prx_1 = r_prx_1.json()["job_id"]

            r_fin_429 = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={"timeline_spec": spec_r2, "save_mode": "new_node", "quality": "final"},
            )
            assert r_fin_429.status_code == 429

            r_prx_429 = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={"timeline_spec": spec_r2, "save_mode": "export_only", "quality": "proxy"},
            )
            assert r_prx_429.status_code == 429

            # Execute `job_fin_1` (update_node matching base_revision=2 -> v1 created, revision bumped to 3)
            published_events.clear()
            fin1_done = await tj.render_timeline_job(
                {},
                job_fin_1,
                storage=local_storage,
                session_factory=session_factory,
            )
            assert fin1_done["status"] == "done", fin1_done
            assert fin1_done["result"]["node_id"] == tl_nid
            assert fin1_done["result"]["spec_overwritten"] is True
            assert fin1_done["result"]["revision"] == 3
            assert any(ev["type"] == "timeline.render_progress" for _, ev in published_events)
            patch_evs = [ev for _, ev in published_events if ev["type"] == "canvas.patch"]
            assert patch_evs
            assert "timeline_spec" not in patch_evs[-1]["data"]["nodes"][0]["output"]["versions"][-1]
            assert patch_evs[-1]["data"]["nodes"][0]["output"]["versions"][-1]["has_timeline_spec"] is True

            # Execute `job_prx_1` (480p proxy -> previews/ key, registered in zset, cleaned by cron after 24h)
            prx1_done = await tj.render_timeline_job(
                {},
                job_prx_1,
                storage=local_storage,
                session_factory=session_factory,
            )
            assert prx1_done["status"] == "done", prx1_done
            assert prx1_done["result"]["node_id"] is None
            assert prx1_done["result"]["height"] == 480
            assert "/previews/timeline/" in prx1_done["result"]["url"]
            assert len(fake_redis.zsets.get(tj.PREVIEW_ZSET_KEY, {})) == 1
            preview_key = next(iter(fake_redis.zsets[tj.PREVIEW_ZSET_KEY].keys()))
            assert (tmp_path / "storage" / preview_key).is_file()

            # Fresh preview is NOT deleted by hourly cron; >24h preview IS deleted
            kept = await cron_cleanup_timeline_previews({})
            assert kept["deleted"] == 0
            assert (tmp_path / "storage" / preview_key).is_file()
            fake_redis.zsets[tj.PREVIEW_ZSET_KEY][preview_key] = time.time() - 90000
            swept = await cron_cleanup_timeline_previews({})
            assert swept["deleted"] == 1
            assert not (tmp_path / "storage" / preview_key).is_file()

            # --- 4) Round-4 Fix #3: Draft updated while render queued -> append v2 WITHOUT clobbering new draft ---
            r_fin_2 = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={
                    "timeline_spec": spec_r2,
                    "target_node_id": tl_nid,
                    "expected_revision": 3,
                    "save_mode": "update_node",
                    "quality": "final",
                },
            )
            assert r_fin_2.status_code == 202
            job_fin_2 = r_fin_2.json()["job_id"]

            # User saves draft r4 (with only 1 clip!) BEFORE worker runs job_fin_2 (which had 2 clips @ base_revision=3)
            spec_r4_single = {
                **base_spec,
                "video_clips": [base_spec["video_clips"][0]],
                "sfx_clips": [],
            }
            r_draft_r4 = await client.put(
                f"/api/v1/canvases/{cid}/nodes/{tl_nid}/timeline-draft",
                headers=h_owner,
                json={"timeline_spec": spec_r4_single, "expected_revision": 3},
            )
            assert r_draft_r4.status_code == 200 and r_draft_r4.json()["revision"] == 4

            fin2_done = await tj.render_timeline_job(
                {},
                job_fin_2,
                storage=local_storage,
                session_factory=session_factory,
            )
            assert fin2_done["status"] == "done"
            assert fin2_done["result"]["spec_overwritten"] is False
            assert fin2_done["result"]["base_revision"] == 3
            assert "r3" in (fin2_done["result"]["notice"] or "")

            # Verify live `config.timeline_spec` kept r4 (1 clip), while version=1 & version=2 snapshots exist!
            r_cur_tl = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{tl_nid}/timeline",
                headers=h_owner,
            )
            assert r_cur_tl.status_code == 200
            assert r_cur_tl.json()["timeline_spec"]["revision"] == 4
            assert len(r_cur_tl.json()["timeline_spec"]["video_clips"]) == 1
            assert "alignment_sources" not in r_cur_tl.json()
            snapshot_path = f"/api/v1/canvases/{cid}/nodes/{tl_nid}/timeline"
            params = {"source_id": [vn1.id, vn1.id, tn_sub.id, tl_nid, "missing"]}
            checked = await client.get(snapshot_path, headers=h_owner, params=params)
            assert checked.status_code == 200
            sources = checked.json()["alignment_sources"]
            assert set(sources) == {vn1.id, tl_nid}
            assert sources[vn1.id]["output"]["duration"] == 1.1
            assert sources[vn1.id]["node_type"] == "video"
            assert "versions" not in sources[tl_nid]["output"]
            assert (await client.get(snapshot_path, headers=h_viewer, params=params)).status_code == 403
            assert (await client.get(snapshot_path, headers=h_viewer)).status_code == 200
            for invalid in (["x" * 65], [vn1.id] * 98):
                rejected = await client.get(snapshot_path, headers=h_owner, params={"source_id": invalid})
                assert rejected.status_code == 422

            r_v2_tl = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{tl_nid}/timeline",
                params={"version": 2},
                headers=h_owner,
            )
            assert r_v2_tl.status_code == 200
            assert len(r_v2_tl.json()["timeline_spec"]["video_clips"]) == 2

            # --- 5) Bootstrap / node-read stripping + PATCH version-switch restore + merge preservation ---
            boot_full = (await client.get(f"/api/v1/canvases/{cid}/bootstrap", headers=h_owner)).json()
            boot_tl_nd = next(n for n in boot_full["canvas"]["nodes"] if n["id"] == tl_nid)
            assert len(boot_tl_nd["output"]["versions"]) == 2
            for ver_item in boot_tl_nd["output"]["versions"]:
                assert "timeline_spec" not in ver_item
                assert ver_item["has_timeline_spec"] is True

            boot_trim = (
                await client.get(
                    f"/api/v1/canvases/{cid}/bootstrap",
                    params={"include_versions": "false"},
                    headers=h_owner,
                )
            ).json()
            boot_tl_trim = next(n for n in boot_trim["canvas"]["nodes"] if n["id"] == tl_nid)
            assert "timeline_spec" not in boot_tl_trim["output"]["versions"][0]
            assert boot_tl_trim["output"]["versions"][0]["has_timeline_spec"] is True

            vers_resp = (
                await client.get(
                    f"/api/v1/canvases/{cid}/nodes/{tl_nid}/versions",
                    headers=h_owner,
                )
            ).json()
            assert all("timeline_spec" not in v and v["has_timeline_spec"] is True for v in vers_resp["versions"])

            # Switch active_version from 2 -> 1 via PATCH (passing stripped client versions!) -> restores
            # v1's 2-clip snapshot & bumps rev 4 -> 5!
            r_switch = await client.patch(
                f"/api/v1/canvases/{cid}/nodes/{tl_nid}",
                headers=h_owner,
                json={
                    "output": {
                        "active_version": 1,
                        "versions": vers_resp["versions"],
                    }
                },
            )
            assert r_switch.status_code == 200
            switched_nd = r_switch.json()
            assert switched_nd["output"]["active_version"] == 1
            assert "timeline_spec" not in switched_nd["output"]["versions"][0]
            assert switched_nd["config"]["timeline_spec"]["revision"] == 5
            assert len(switched_nd["config"]["timeline_spec"]["video_clips"]) == 2

            # Verify server DB snapshot for v1 was NOT wiped by client's stripped `versions` echo!
            r_v1_after_patch = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{tl_nid}/timeline",
                params={"version": 1},
                headers=h_owner,
            )
            assert r_v1_after_patch.status_code == 200
            assert len(r_v1_after_patch.json()["timeline_spec"]["video_clips"]) == 2

            # --- 6) Round-4 Fix #7: Target node deleted while render job queued -> fallback to new_node ---
            r_temp_draft = await client.post(
                f"/api/v1/canvases/{cid}/timeline-draft",
                headers=h_owner,
                json={"timeline_spec": base_spec, "title": "即将被删的草稿"},
            )
            temp_nid = r_temp_draft.json()["node"]["id"]
            r_del_job = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={
                    "timeline_spec": base_spec,
                    "target_node_id": temp_nid,
                    "expected_revision": 1,
                    "save_mode": "update_node",
                    "quality": "final",
                },
            )
            assert r_del_job.status_code == 202
            job_target_del = r_del_job.json()["job_id"]

            del_res = await client.delete(
                f"/api/v1/canvases/{cid}/nodes/{temp_nid}",
                headers=h_owner,
            )
            assert del_res.status_code == 204

            del_fallback_done = await tj.render_timeline_job(
                {},
                job_target_del,
                storage=local_storage,
                session_factory=session_factory,
            )
            assert del_fallback_done["status"] == "done"
            assert del_fallback_done["result"]["target_deleted_fallback"] is True
            assert del_fallback_done["result"]["node_id"] not in (None, temp_nid)

            # --- 7) Media anchors endpoint (`GET .../media-anchors`) ---
            r_anchors_v = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{vn2.id}/media-anchors",
                headers=h_viewer,
            )
            assert r_anchors_v.status_code == 200
            anc_v = r_anchors_v.json()
            assert anc_v["kind"] == "video" and anc_v["peaks_per_sec"] == 20
            assert isinstance(anc_v["waveform_peaks"], list) and len(anc_v["waveform_peaks"]) > 0

            r_anchors_txt = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{tn_sub.id}/media-anchors",
                headers=h_owner,
            )
            assert r_anchors_txt.status_code == 400

            r_anchors_403 = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{vn_foreign.id}/media-anchors",
                headers=h_owner,
            )
            assert r_anchors_403.status_code == 403

            # --- 8) Project export: SRT (200 text/plain) & FCPXML Bundle ZIP (202 + >1GB degradation) ---
            r_srt = await client.post(
                f"/api/v1/canvases/{cid}/timeline-export-project",
                headers=h_viewer,
                json={"timeline_spec": base_spec, "format": "srt"},
            )
            assert r_srt.status_code == 200
            assert r_srt.headers["content-type"].startswith("text/plain")
            assert "subtitles.srt" in r_srt.headers.get("content-disposition", "")
            assert "第一句中文对白" in r_srt.text

            r_bundle = await client.post(
                f"/api/v1/canvases/{cid}/timeline-export-project",
                headers=h_viewer,
                json={"timeline_spec": base_spec, "format": "bundle", "title": "第一集工程"},
            )
            assert r_bundle.status_code == 202
            bundle_job_id = r_bundle.json()["job_id"]
            bundle_done = await tj.export_timeline_bundle_job(
                {},
                bundle_job_id,
                storage=local_storage,
            )
            assert bundle_done["status"] == "done", bundle_done
            assert bundle_done["result"]["degraded_no_media"] is False
            zip_rel = bundle_done["result"]["url"].split("/static/storage/", 1)[1]
            zip_bytes = (tmp_path / "storage" / zip_rel).read_bytes()
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                names = set(zf.namelist())
                assert {"project.fcpxml", "subtitles.srt", "README.txt"}.issubset(names)
                media_entries = [n for n in names if n.startswith("media/")]
                assert len(media_entries) == 4  # 2 videos + 1 voice + 1 builtin sfx
                fcpxml_txt = zf.read("project.fcpxml").decode("utf-8")
                assert "<!DOCTYPE fcpxml>" in fcpxml_txt
                assert "./media/" in fcpxml_txt

            # Test >1GB media budget degradation to XML + SRT only
            monkeypatch.setattr(tj, "BUNDLE_MAX_MEDIA_BYTES", 16)
            r_bundle_deg = await client.post(
                f"/api/v1/canvases/{cid}/timeline-export-project",
                headers=h_owner,
                json={"timeline_spec": base_spec, "format": "bundle"},
            )
            deg_done = await tj.export_timeline_bundle_job(
                {},
                r_bundle_deg.json()["job_id"],
                storage=local_storage,
            )
            assert deg_done["status"] == "done"
            assert deg_done["result"]["degraded_no_media"] is True
            deg_rel = deg_done["result"]["url"].split("/static/storage/", 1)[1]
            with zipfile.ZipFile(tmp_path / "storage" / deg_rel) as zf_deg:
                assert not [n for n in zf_deg.namelist() if n.startswith("media/")]
                assert "project.fcpxml" in zf_deg.namelist()

            # --- 9) Share & Clone remaps `config.timeline_spec` AND `versions[*].timeline_spec` ---
            r_share = await client.post(f"/api/v1/canvases/{cid}/share", headers=h_owner)
            assert r_share.status_code == 200

            shared_view = (await client.get(f"/api/v1/canvases/{cid}/shared")).json()
            shared_tl = next(n for n in shared_view["nodes"] if n["id"] == tl_nid)
            assert all("timeline_spec" not in v for v in shared_tl["output"]["versions"])

            r_clone = await client.post(f"/api/v1/canvases/{cid}/clone", headers=h_outsider)
            assert r_clone.status_code == 201, r_clone.text
            cloned_cvs = r_clone.json()
            cloned_cid = cloned_cvs["id"]
            orig_source_ids = {vn1.id, vn2.id, an_vo.id, tn_sub.id}
            cloned_tl_node = next(
                n
                for n in cloned_cvs["nodes"]
                if "timeline_spec" in (n.get("config") or {}) and n["title"] == "第1集精剪草稿"
            )
            # Response stripped version snapshots
            assert all("timeline_spec" not in v for v in cloned_tl_node["output"]["versions"])
            cloned_cfg_spec = cloned_tl_node["config"]["timeline_spec"]
            cloned_node_id_set = {n["id"] for n in cloned_cvs["nodes"]}
            for vc in cloned_cfg_spec["video_clips"]:
                assert vc["node_id"] not in orig_source_ids
                assert vc["node_id"] in cloned_node_id_set
            assert cloned_cfg_spec["voice_clips"][0]["node_id"] in cloned_node_id_set
            assert cloned_cfg_spec["subtitle"]["source_node_id"] in cloned_node_id_set
            cloned_voice_id = cloned_cfg_spec["voice_clips"][0]["node_id"]
            checked_clone = await client.get(
                f"/api/v1/canvases/{cloned_cid}/nodes/{cloned_tl_node['id']}/timeline",
                params={"source_id": [cloned_voice_id, an_vo.id]},
                headers=h_outsider,
            )
            assert set(checked_clone.json()["alignment_sources"]) == {cloned_voice_id}

            # Also verify cloned server-side version snapshot in DB was remapped!
            r_cloned_v1 = await client.get(
                f"/api/v1/canvases/{cloned_cid}/nodes/{cloned_tl_node['id']}/timeline",
                params={"version": 1},
                headers=h_outsider,
            )
            assert r_cloned_v1.status_code == 200
            for vc in r_cloned_v1.json()["timeline_spec"]["video_clips"]:
                assert vc["node_id"] in cloned_node_id_set
                assert vc["node_id"] not in orig_source_ids

            # --- 10) Legacy `/rough-cut`: effective_save_mode RBAC fix + writes `timeline_spec` + freeze-pad ---
            # Viewer trying to smuggle `save_mode="new_node"` with `save_to_canvas=False` MUST get 403!
            r_rc_smuggle = await client.post(
                f"/api/v1/canvases/{cid}/rough-cut",
                headers=h_viewer,
                json={
                    "video_node_ids": [vn1.id],
                    "save_to_canvas": False,
                    "save_mode": "new_node",
                },
            )
            assert r_rc_smuggle.status_code == 403

            # Viewer with `save_mode="export_only"` (even leaving `save_to_canvas=True`) succeeds with 200!
            r_rc_viewer_export = await client.post(
                f"/api/v1/canvases/{cid}/rough-cut",
                headers=h_viewer,
                json={
                    "video_node_ids": [vn1.id],
                    "save_mode": "export_only",
                },
            )
            assert r_rc_viewer_export.status_code == 200
            assert r_rc_viewer_export.json()["node_id"] is None

            # Owner legacy `/rough-cut` with 1.5s VO > 1.1s clip -> freeze-pad + `config.timeline_spec` + v1 snapshot!
            r_rc_owner = await client.post(
                f"/api/v1/canvases/{cid}/rough-cut",
                headers=h_owner,
                json={
                    "video_node_ids": [vn1.id],
                    "audio_node_id": an_vo.id,
                    "transition": "fade",
                    "save_to_canvas": True,
                    "title": "旧版粗剪兼容成片",
                },
            )
            assert r_rc_owner.status_code == 200
            rc_body = r_rc_owner.json()
            assert rc_body["node_id"] is not None
            assert rc_body["duration_seconds"] >= 1.35

            r_rc_snap = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{rc_body['node_id']}/timeline",
                params={"version": 1},
                headers=h_owner,
            )
            assert r_rc_snap.status_code == 200
            rc_tl = r_rc_snap.json()["timeline_spec"]
            assert rc_tl["revision"] == 1
            assert rc_tl["video_clips"][0]["node_id"] == vn1.id
            assert rc_tl["video_clips"][0]["hold_sec"] > 0.2
            assert rc_tl["voice_clips"][0]["node_id"] == an_vo.id

            # --- 11) Batch node PATCH (`PATCH .../nodes/batch`) strips snapshots & restores on version switch ---
            r_batch_sw = await client.patch(
                f"/api/v1/canvases/{cid}/nodes/batch",
                headers=h_owner,
                json={"nodes": [{"id": tl_nid, "output": {"active_version": 2}}]},
            )
            assert r_batch_sw.status_code == 200
            b_updated = r_batch_sw.json()["updated"][0]
            assert b_updated["output"]["active_version"] == 2
            assert all("timeline_spec" not in v for v in b_updated["output"]["versions"])
            assert b_updated["config"]["timeline_spec"]["revision"] == 6

            # --- 12) Live mid-render cancellation via `POST .../cancel` + 0.5s Redis watchdog thread ---
            long_spec = {
                **base_spec,
                "resolution": "1080p",
                "video_clips": [
                    {
                        "clip_id": f"v_{k + 1:02d}",
                        "node_id": vn2.id,
                        "in_sec": 0.0,
                        "out_sec": 1.2,
                        "hold_sec": 2.0,
                        "transition_in": {
                            "type": "dissolve" if k > 0 else "none",
                            "duration_sec": 0.25 if k > 0 else 0.0,
                        },
                    }
                    for k in range(10)
                ],
            }
            r_live_job = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={"timeline_spec": long_spec, "save_mode": "new_node", "quality": "final"},
            )
            assert r_live_job.status_code == 202
            live_jid = r_live_job.json()["job_id"]

            worker_task = asyncio.create_task(
                tj.render_timeline_job(
                    {},
                    live_jid,
                    storage=local_storage,
                    session_factory=session_factory,
                )
            )
            # Wait until worker enters `running` (up to 10s ceiling for slow 1-vCPU machines), then cancel via HTTP
            for _ in range(200):
                st_cur = await tj.get_timeline_job_state(live_jid)
                if st_cur is not None and st_cur.get("status") == "running":
                    break
                await asyncio.sleep(0.05)

            t_cancel = time.monotonic()
            r_cancel_live = await client.post(
                f"/api/v1/canvases/{cid}/render-jobs/{live_jid}/cancel",
                headers=h_owner,
            )
            assert r_cancel_live.status_code == 200
            worker_res = await asyncio.wait_for(worker_task, timeout=20.0)
            assert worker_res["status"] == "cancelled"
            assert (time.monotonic() - t_cancel) < 15.0
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


def test_p3_4_apply_timeline_render_version_strips_stale_media_captions() -> None:
    spec = TimelineSpec(
        revision=1,
        video_clips=[TimelineVideoClip(clip_id="v_01", node_id="nod_1", in_sec=0.0, out_sec=1.0)],
    )
    node = CanvasNode(
        id="nod_cap",
        canvas_id="cvs_1",
        node_type="video",
        title="成片",
        status="done",
        config=build_timeline_node_config(
            spec,
            ratio="16:9",
            resolution="720p",
            duration_sec=1.0,
            prompt_desc="v1",
        ),
        output={
            "url": "http://testserver/v1.mp4",
            "active_version": 1,
            "media_caption": "旧版画面摘要",
            "media_caption_url": "http://testserver/v1.mp4",
            "media_caption_source": "vlm",
            "versions": [{"version": 1, "url": "http://testserver/v1.mp4"}],
        },
    )
    apply_timeline_render_version(
        node,
        entry={"url": "http://testserver/v2.mp4", "ratio": "16:9", "resolution": "720p", "duration": 1.2},
        spec=spec,
        base_revision=1,
        prompt_desc="v2",
    )
    assert "media_caption" not in node.output
    assert "media_caption_url" not in node.output
    assert "media_caption_source" not in node.output


@pytest.mark.asyncio
async def test_p0_1_p0_2_p1_1_p2_1_p2_4_p2_6_p2_14_and_p3_5_regressions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_media_anchors_lru()

    # --- P0-1 direct check: load_studio_media_to_path(_sync) creates missing dest_dir ---
    clip_bytes = _synth_mp4_bytes(tmp_path, "p0_1.mp4", color="green", duration=0.8, with_audio=False)
    data_uri_mp4 = "data:video/mp4;base64," + base64.b64encode(clip_bytes).decode("ascii")
    sync_out = load_studio_media_to_path_sync(
        data_uri_mp4,
        tmp_path / "uncreated_sync" / "nested" / "dl",
        filename_prefix="clip_sync",
        default_ext=".mp4",
    )
    assert sync_out.is_file() and sync_out.read_bytes() == clip_bytes

    async_out = await load_studio_media_to_path(
        data_uri_mp4,
        tmp_path / "uncreated_async" / "nested" / "dl",
        filename_prefix="clip_async",
        default_ext=".mp4",
    )
    assert async_out.is_file() and async_out.read_bytes() == clip_bytes

    # --- Setup isolated SQLite + FakeRedis + LocalStorage ---
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tl_reg.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    local_storage = _make_local_storage(tmp_path)
    fake_redis = _FakeRedis()
    fake_arq = _FakeArqPool()

    monkeypatch.setattr("app.api.v1.canvases.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.api.v1.timeline.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.services.timeline_jobs.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.services.rough_cut.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.core.redis.get_redis", lambda: fake_redis)
    monkeypatch.setattr("app.core.redis.get_arq_pool", lambda: asyncio.sleep(0, result=fake_arq))

    vo_bytes = _synth_wav_bytes(tmp_path, "p0_vo.wav", duration=0.9, freq=550)

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            _, _, h_owner = await _register_user(client, "regowner01", "主创")
            _, _, h_viewer = await _register_user(client, "regviewer01", "审片")

            team_id = (await client.post("/api/v1/teams", headers=h_owner, json={"name": "回归组"})).json()["id"]
            await client.post(
                f"/api/v1/teams/{team_id}/members",
                headers=h_owner,
                json={"identifier": "regviewer01"},
            )
            cid = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "回归画布", "space_type": "team", "team_id": team_id},
                )
            ).json()["id"]

            s_vid = await local_storage.put_bytes(
                clip_bytes, object_key=f"canvas/{cid}/v_local.mp4", content_type="video/mp4"
            )
            s_vo = await local_storage.put_bytes(
                vo_bytes, object_key=f"canvas/{cid}/vo_muted.wav", content_type="audio/wav"
            )

            async with session_factory() as s:
                # Non-local URL node (`data:video/mp4;base64,...`) exercises `tmpdir / "dl"` write in bundle export!
                vn_remote = CanvasNode(
                    canvas_id=cid,
                    node_type="video",
                    title="非本地存储镜头",
                    status="done",
                    output={
                        "url": data_uri_mp4,
                        "mime_type": "video/mp4",
                        "duration": 0.8,
                        "width": 160,
                        "height": 90,
                    },
                )
                vn_local = CanvasNode(
                    canvas_id=cid,
                    node_type="video",
                    title="本地存储镜头",
                    status="done",
                    output={
                        "url": s_vid.public_url,
                        "object_key": s_vid.object_key,
                        "mime_type": "video/mp4",
                        "duration": 0.8,
                        "width": 160,
                        "height": 90,
                    },
                )
                img_wrong_type = CanvasNode(
                    canvas_id=cid,
                    node_type="image",
                    title="类型不符图片节点",
                    status="done",
                    output={"url": "data:image/png;base64,iVBORw0KGgo="},
                )
                an_muted = CanvasNode(
                    canvas_id=cid,
                    node_type="audio",
                    title="静音配音",
                    status="done",
                    output={
                        "url": s_vo.public_url,
                        "object_key": s_vo.object_key,
                        "mime_type": "audio/wav",
                        "duration": 0.9,
                    },
                )
                txt_node = CanvasNode(
                    canvas_id=cid,
                    node_type="text",
                    title="普通文本",
                    status="done",
                    output={"text": "hello"},
                )
                s.add_all([vn_remote, vn_local, img_wrong_type, an_muted, txt_node])
                await s.commit()
                for n in (vn_remote, vn_local, img_wrong_type, an_muted, txt_node):
                    await s.refresh(n)

            # --- 1) P0-1 + P0-2: Bundle export with non-local URL (`dl/` creation) + offline video `<gap>` +
            # offline audio skipped ---
            mixed_bundle_spec = {
                "schema_version": 1,
                "revision": 1,
                "canvas_ratio": "16:9",
                "resolution": "720p",
                "fps": 24,
                "video_clips": [
                    {"clip_id": "v_online", "node_id": vn_remote.id, "in_sec": 0.0, "out_sec": 0.8},
                    {"clip_id": "v_missing", "node_id": "nod_deleted_999", "in_sec": 0.0, "out_sec": 1.0},
                    {"clip_id": "v_wrong_type", "node_id": txt_node.id, "in_sec": 0.0, "out_sec": 1.0},
                ],
                "voice_clips": [
                    {
                        "clip_id": "vo_missing",
                        "node_id": "nod_audio_deleted",
                        "start_sec": 0.0,
                        "in_sec": 0.0,
                        "out_sec": 0.8,
                    },
                ],
            }
            r_bundle = await client.post(
                f"/api/v1/canvases/{cid}/timeline-export-project",
                headers=h_viewer,
                json={"timeline_spec": mixed_bundle_spec, "format": "bundle", "title": "含离线素材工程"},
            )
            assert r_bundle.status_code == 202, r_bundle.text
            viewer_bundle_jid = r_bundle.json()["job_id"]

            # --- 2) P2-1: Personal job isolation on shared/team canvas ---
            # Owner has canvas edit permission, yet MUST get 403 on viewer's personal bundle job!
            r_owner_peek = await client.get(
                f"/api/v1/canvases/{cid}/render-jobs/{viewer_bundle_jid}",
                headers=h_owner,
            )
            assert r_owner_peek.status_code == 403
            r_owner_cancel = await client.post(
                f"/api/v1/canvases/{cid}/render-jobs/{viewer_bundle_jid}/cancel",
                headers=h_owner,
            )
            assert r_owner_cancel.status_code == 403
            r_viewer_self = await client.get(
                f"/api/v1/canvases/{cid}/render-jobs/{viewer_bundle_jid}",
                headers=h_viewer,
            )
            assert r_viewer_self.status_code == 200

            # Run bundle job and verify FCPXML emits `<asset-clip>` for online clip and `<gap>` for both offline clips!
            bundle_res = await tj.export_timeline_bundle_job(
                {},
                viewer_bundle_jid,
                storage=local_storage,
            )
            assert bundle_res["status"] == "done", bundle_res
            z_rel = bundle_res["result"]["url"].split("/static/storage/", 1)[1]
            with zipfile.ZipFile(tmp_path / "storage" / z_rel) as zf:
                media_files = [n for n in zf.namelist() if n.startswith("media/")]
                assert len(media_files) == 1
                fcpxml_root = ET.fromstring(zf.read("project.fcpxml"))
                spine = fcpxml_root.find("./library/event/project/sequence/spine")
                assert spine is not None
                assert [el.tag for el in list(spine)] == ["asset-clip", "gap", "gap"]
                # Offline audio must be skipped (no connected lane clips)
                assert not [c for c in spine.iter("asset-clip") if c.get("lane")]

            # Also verify P2-1 for `export_only` render job
            r_viewer_exp = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_viewer,
                json={
                    "timeline_spec": {
                        "video_clips": [{"clip_id": "v_01", "node_id": vn_local.id, "in_sec": 0.0, "out_sec": 0.8}]
                    },
                    "save_mode": "export_only",
                    "quality": "final",
                },
            )
            assert r_viewer_exp.status_code == 202
            viewer_exp_jid = r_viewer_exp.json()["job_id"]
            assert (
                await client.get(f"/api/v1/canvases/{cid}/render-jobs/{viewer_exp_jid}", headers=h_owner)
            ).status_code == 403
            assert (
                await client.post(f"/api/v1/canvases/{cid}/render-jobs/{viewer_exp_jid}/cancel", headers=h_owner)
            ).status_code == 403
            await client.post(f"/api/v1/canvases/{cid}/render-jobs/{viewer_exp_jid}/cancel", headers=h_viewer)

            # --- 3) P3-5: Render skips 100%-muted pure-audio downloads & bundle stops after budget exceeded ---
            load_calls: list[str] = []
            orig_loader = tj.load_studio_media_to_path

            async def _spy_loader(url: str, dest_dir: Path, **kw: Any) -> Path:
                load_calls.append(str(kw.get("object_key") or url[:32]))
                return await orig_loader(url, dest_dir, **kw)

            monkeypatch.setattr(tj, "load_studio_media_to_path", _spy_loader)

            muted_render_spec = {
                "video_clips": [{"clip_id": "v_01", "node_id": vn_local.id, "in_sec": 0.0, "out_sec": 0.8}],
                "voice_clips": [
                    {
                        "clip_id": "vo_01",
                        "node_id": an_muted.id,
                        "in_sec": 0.0,
                        "out_sec": 0.8,
                        "muted": True,
                    }
                ],
            }
            r_muted_job = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={"timeline_spec": muted_render_spec, "save_mode": "new_node", "quality": "proxy"},
            )
            assert r_muted_job.status_code == 202
            load_calls.clear()
            muted_done = await tj.render_timeline_job(
                {},
                r_muted_job.json()["job_id"],
                storage=local_storage,
                session_factory=session_factory,
            )
            assert muted_done["status"] == "done"
            assert load_calls == [s_vid.object_key]  # Muted audio ref was NOT loaded!

            # Bundle budget stop-early: once 1st ref exceeds 16-byte budget, 2nd ref is NOT downloaded!
            monkeypatch.setattr(tj, "BUNDLE_MAX_MEDIA_BYTES", 16)
            two_vid_spec = {
                "video_clips": [
                    {"clip_id": "v_01", "node_id": vn_local.id, "in_sec": 0.0, "out_sec": 0.8},
                    {"clip_id": "v_02", "node_id": vn_remote.id, "in_sec": 0.0, "out_sec": 0.8},
                ]
            }
            r_budget_b = await client.post(
                f"/api/v1/canvases/{cid}/timeline-export-project",
                headers=h_owner,
                json={"timeline_spec": two_vid_spec, "format": "bundle"},
            )
            load_calls.clear()
            b_deg_done = await tj.export_timeline_bundle_job(
                {},
                r_budget_b.json()["job_id"],
                storage=local_storage,
            )
            assert b_deg_done["status"] == "done" and b_deg_done["result"]["degraded_no_media"] is True
            assert len(load_calls) == 1  # Stopped after first media exceeded budget!
            monkeypatch.setattr(tj, "BUNDLE_MAX_MEDIA_BYTES", 1024 * 1024 * 1024)
            monkeypatch.setattr(tj, "load_studio_media_to_path", orig_loader)

            # --- 4) P1-1: `/media-anchors` cache hit returns with ZERO media file read ---
            r_anc_1 = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{vn_local.id}/media-anchors",
                headers=h_viewer,
            )
            assert r_anc_1.status_code == 200
            first_anc = r_anc_1.json()

            async def _forbid_media_load(*_a: Any, **_kw: Any) -> Path:
                raise AssertionError("Cache hit on /media-anchors MUST NOT read/download media!")

            monkeypatch.setattr("app.api.v1.timeline.load_studio_media_to_path", _forbid_media_load)
            r_anc_2 = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{vn_local.id}/media-anchors",
                headers=h_viewer,
            )
            assert r_anc_2.status_code == 200
            assert r_anc_2.json() == first_anc

            # Even when in-process LRU is cleared, Redis cache hit STILL skips reading media!
            clear_media_anchors_lru()
            r_anc_3 = await client.get(
                f"/api/v1/canvases/{cid}/nodes/{vn_local.id}/media-anchors",
                headers=h_viewer,
            )
            assert r_anc_3.status_code == 200
            assert r_anc_3.json() == first_anc
            monkeypatch.setattr("app.api.v1.timeline.load_studio_media_to_path", load_studio_media_to_path)

            # --- 5) P2-14: `PUT .../timeline-draft` optional `title` & `update_node` render `explicit_title` ---
            valid_single_spec = {
                "video_clips": [{"clip_id": "v_01", "node_id": vn_local.id, "in_sec": 0.0, "out_sec": 0.8}]
            }
            r_new_draft = await client.post(
                f"/api/v1/canvases/{cid}/timeline-draft",
                headers=h_owner,
                json={"timeline_spec": valid_single_spec, "title": "初始草稿名"},
            )
            assert r_new_draft.status_code == 200
            d_nid = r_new_draft.json()["node"]["id"]
            assert r_new_draft.json()["node"]["title"] == "初始草稿名"

            r_upd_draft = await client.put(
                f"/api/v1/canvases/{cid}/nodes/{d_nid}/timeline-draft",
                headers=h_owner,
                json={
                    "timeline_spec": valid_single_spec,
                    "expected_revision": 1,
                    "title": "  草稿改名V2  ",
                    "expected_title": "初始草稿名",
                },
            )
            assert r_upd_draft.status_code == 200
            assert r_upd_draft.json()["node"]["title"] == "草稿改名V2"

            # Render update_node WITH explicit title -> updates node title and returns revision &
            # target_deleted_fallback
            r_ren_title = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={
                    "timeline_spec": valid_single_spec,
                    "target_node_id": d_nid,
                    "expected_revision": 2,
                    "save_mode": "update_node",
                    "quality": "final",
                    "title": "最终定剪成片",
                    "expected_title": "草稿改名V2",
                },
            )
            assert r_ren_title.status_code == 202
            ren_title_done = await tj.render_timeline_job(
                {},
                r_ren_title.json()["job_id"],
                storage=local_storage,
                session_factory=session_factory,
            )
            assert ren_title_done["status"] == "done"
            assert ren_title_done["result"]["revision"] == 3
            assert ren_title_done["result"]["target_deleted_fallback"] is False
            async with session_factory() as s:
                refreshed_d = await s.get(CanvasNode, d_nid)
                assert refreshed_d is not None and refreshed_d.title == "最终定剪成片"

            # --- 6) P2-4: `PATCH /nodes` & `POST /nodes` validate `config.timeline_spec` & strip orphan
            # `has_timeline_spec` ---
            # Invalid timeline_spec on PATCH -> 400
            r_bad_patch = await client.patch(
                f"/api/v1/canvases/{cid}/nodes/{d_nid}",
                headers=h_owner,
                json={"config": {"timeline_spec": {"video_clips": []}}},
            )
            assert r_bad_patch.status_code == 400

            # timeline_spec on non-video node PATCH -> 400
            r_nonvid_patch = await client.patch(
                f"/api/v1/canvases/{cid}/nodes/{txt_node.id}",
                headers=h_owner,
                json={"config": {"timeline_spec": valid_single_spec}},
            )
            assert r_nonvid_patch.status_code == 400

            # Valid timeline_spec on video PATCH normalizes aliases while preserving incoming revision!
            r_ok_patch = await client.patch(
                f"/api/v1/canvases/{cid}/nodes/{d_nid}",
                headers=h_owner,
                json={
                    "expected_revision": 3,
                    "config": {
                        "timeline_spec": {
                            "revision": 9,
                            "video_clips": [
                                {"clip_id": "v_01", "node_id": vn_local.id, "in_sec": 0.0, "out_sec": 0.8},
                                {
                                    "clip_id": "v_02",
                                    "node_id": vn_local.id,
                                    "in_sec": 0.0,
                                    "out_sec": 0.8,
                                    "transition_in": "fade",
                                },
                            ],
                        }
                    },
                },
            )
            assert r_ok_patch.status_code == 200
            patched_ts = r_ok_patch.json()["config"]["timeline_spec"]
            assert patched_ts["revision"] == 9
            assert patched_ts["video_clips"][1]["transition_in"]["type"] == "fade_black"

            # POST /nodes on non-video with timeline_spec -> 400
            r_nonvid_post = await client.post(
                f"/api/v1/canvases/{cid}/nodes",
                headers=h_owner,
                json={
                    "node_type": "audio",
                    "title": "非法时间轴音频",
                    "config": {"timeline_spec": valid_single_spec},
                },
            )
            assert r_nonvid_post.status_code == 400

            # POST /nodes with client-copied `has_timeline_spec: True` (no `timeline_spec` dict) strips the orphan flag!
            r_copy_post = await client.post(
                f"/api/v1/canvases/{cid}/nodes",
                headers=h_owner,
                json={
                    "node_type": "video",
                    "title": "粘贴副本",
                    "config": {"timeline_spec": {"revision": 1, **valid_single_spec}},
                    "output": {
                        "url": s_vid.public_url,
                        "active_version": 1,
                        "versions": [{"version": 1, "url": s_vid.public_url, "has_timeline_spec": True}],
                    },
                },
            )
            assert r_copy_post.status_code == 201, r_copy_post.text
            copied_nd = r_copy_post.json()
            assert "has_timeline_spec" not in copied_nd["output"]["versions"][0]
            copied_vers = (
                await client.get(
                    f"/api/v1/canvases/{cid}/nodes/{copied_nd['id']}/versions",
                    headers=h_owner,
                )
            ).json()
            assert "has_timeline_spec" not in copied_vers["versions"][0]

            # --- 7) P2-6: `cleanup_expired_timeline_previews` poison key eviction & multi-batch progression ---
            fake_redis.zsets[tj.PREVIEW_ZSET_KEY] = {}
            p1 = await local_storage.put_bytes(
                b"old1", object_key=f"previews/timeline/{cid}/old1.mp4", content_type="video/mp4"
            )
            p2 = await local_storage.put_bytes(
                b"old2", object_key=f"previews/timeline/{cid}/old2.mp4", content_type="video/mp4"
            )
            p3 = await local_storage.put_bytes(
                b"old3", object_key=f"previews/timeline/{cid}/old3.mp4", content_type="video/mp4"
            )
            now_ref = 200_000.0
            # Seed malformed poison keys + a transient-error key at lowest scores ahead of p1..p3 (batch_limit=2!)
            await fake_redis.zadd(
                tj.PREVIEW_ZSET_KEY,
                {
                    "   ": 10.0,
                    "../traversal_poison.mp4": 20.0,
                    f"previews/timeline/{cid}/transient_fail.mp4": 30.0,
                    p1.object_key: 40.0,
                    p2.object_key: 50.0,
                    p3.object_key: 60.0,
                },
            )
            orig_del = local_storage.delete

            async def _flaky_delete(key: str) -> None:
                if key.endswith("transient_fail.mp4"):
                    raise OSError("simulated S3 503 transient failure")
                await orig_del(key)

            monkeypatch.setattr(local_storage, "delete", _flaky_delete)
            gc_stats = await tj.cleanup_expired_timeline_previews(
                max_age_sec=86400.0,
                now_ts=now_ref,
                storage=local_storage,
                batch_limit=2,
            )
            assert gc_stats == {"deleted": 3, "failed": 1}
            remaining_zset = fake_redis.zsets[tj.PREVIEW_ZSET_KEY]
            assert "   " not in remaining_zset
            assert "../traversal_poison.mp4" not in remaining_zset
            assert p1.object_key not in remaining_zset
            assert p2.object_key not in remaining_zset
            assert p3.object_key not in remaining_zset
            # Transient failing key remains for next-hour retry with score pushed past `now_ref - 86400`
            fail_key = f"previews/timeline/{cid}/transient_fail.mp4"
            assert fail_key in remaining_zset
            assert remaining_zset[fail_key] > (now_ref - 86400.0)
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_p1_2_delayed_progress_callback_cannot_overwrite_terminal_job_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_redis = _FakeRedis()
    fake_arq = _FakeArqPool()
    local_storage = _make_local_storage(tmp_path)
    monkeypatch.setattr("app.core.redis.get_redis", lambda: fake_redis)
    monkeypatch.setattr("app.core.redis.get_arq_pool", lambda: asyncio.sleep(0, result=fake_arq))
    monkeypatch.setattr("app.services.timeline_jobs.get_storage_provider", lambda: local_storage)

    clip_bytes = _synth_mp4_bytes(tmp_path, "p1_2.mp4", duration=0.5, with_audio=False)
    s_vid = await local_storage.put_bytes(clip_bytes, object_key="canvas/cvs_p12/v.mp4", content_type="video/mp4")
    spec_dict = {"video_clips": [{"clip_id": "v_01", "node_id": "nod_1", "in_sec": 0.0, "out_sec": 0.5}]}
    st = await tj.create_and_enqueue_timeline_job(
        canvas_id="cvs_p12",
        user_id="usr_1",
        kind="render",
        quality="proxy",
        save_mode="export_only",
        worker_payload={
            "timeline_spec": spec_dict,
            "authorized_media": {
                "nod_1": {
                    "url": s_vid.public_url,
                    "object_key": s_vid.object_key,
                    "authorized_internal": True,
                    "mime_type": "video/mp4",
                }
            },
            "title": "竞态测试",
        },
    )
    job_id = st["job_id"]

    orig_save = tj.save_timeline_job_state

    async def _delayed_running_save(state_obj: dict[str, Any], *, publish: bool = True) -> dict[str, Any]:
        # Artificially delay mid-render progress (e.g. 48%) by 120ms to try racing terminal state!
        if state_obj.get("status") == "running" and 5 <= int(state_obj.get("progress") or 0) <= 92:
            await asyncio.sleep(0.12)
        return await orig_save(state_obj, publish=publish)

    def _fast_fail_renderer(**kw: Any) -> Any:
        cb = kw.get("progress_cb")
        if cb is not None:
            cb(50, "转码中")
        raise RuntimeError("模拟渲染末尾立即报错")

    monkeypatch.setattr(tj, "save_timeline_job_state", _delayed_running_save)
    monkeypatch.setattr(tj, "render_timeline_media_sync", _fast_fail_renderer)

    res = await tj.render_timeline_job({}, job_id, storage=local_storage)
    assert res["status"] == "failed"
    # Wait beyond the 120ms delay and verify Redis terminal status was NOT overwritten back to `running`!
    await asyncio.sleep(0.2)
    persisted_st = await tj.get_timeline_job_state(job_id)
    assert persisted_st is not None
    assert persisted_st["status"] == "failed"


def test_p2_1_ass_escape_preserves_literal_backslash_n_and_converts_newlines() -> None:
    from app.services.timeline_renderer import _escape_ass_text

    # Literal `\N` / `\n` / `{tag}` must NOT trigger libass newline or override tags,
    # while real `\n` newlines still turn into ASS `\N`.
    out = _escape_ass_text("path\\Nfoo\\nbar{tag}\nsecond line")
    assert "\\\u2060N" in out
    assert "\\\u2060n" in out
    assert r"\{tag\}" in out
    assert out.endswith(r"\Nsecond line")
    # Ensure no raw unescaped `\N` occurs before `foo`
    assert "\\Nfoo" not in out


def test_p2_2_probe_media_sync_swaps_rotated_video_dimensions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from app.services import timeline_renderer as tr

    dummy = tmp_path / "rot.mp4"
    dummy.write_bytes(b"0")

    stderr_dm_neg90 = (
        "Duration: 00:00:05.00, start: 0.000000\n"
        "  Stream #0:0[0x1]: Video: h264, yuv420p, 1920x1080, 30 fps\n"
        "    Side data:\n"
        "      displaymatrix: rotation of -90.00 degrees\n"
    )
    monkeypatch.setattr(
        tr,
        "_run_ffmpeg_checked",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stderr=stderr_dm_neg90),
    )
    pm1 = tr._probe_media_sync("ffmpeg", dummy, None)
    assert (pm1.width, pm1.height) == (1080, 1920)
    assert pm1.has_video is True

    stderr_rotate_tag_270 = (
        "Duration: 00:00:03.00, start: 0.000000\n"
        "  Stream #0:0[0x1]: Video: h264, yuv420p, 1280x720, 24 fps\n"
        "    Metadata:\n"
        "      rotate          : 270\n"
    )
    monkeypatch.setattr(
        tr,
        "_run_ffmpeg_checked",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stderr=stderr_rotate_tag_270),
    )
    pm2 = tr._probe_media_sync("ffmpeg", dummy, None)
    assert (pm2.width, pm2.height) == (720, 1280)

    stderr_rot_180 = (
        "Duration: 00:00:03.00, start: 0.000000\n"
        "  Stream #0:0[0x1]: Video: h264, yuv420p, 1280x720, 24 fps\n"
        "    Side data:\n"
        "      displaymatrix: rotation of 180.00 degrees\n"
    )
    monkeypatch.setattr(
        tr,
        "_run_ffmpeg_checked",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stderr=stderr_rot_180),
    )
    pm3 = tr._probe_media_sync("ffmpeg", dummy, None)
    assert (pm3.width, pm3.height) == (1280, 720)


def test_p2_2_validate_media_refs_non_mutation_and_authoritative_node_type() -> None:
    from app.services.timeline_spec import (
        MediaRefInfo,
        TimelineSpec,
        TimelineVideoClip,
        clamp_to_media,
        validate_media_refs,
    )

    # 1. Image node referenced by a clip with media_type="video":
    #    validate_media_refs MUST NOT mutate item.media_type in place!
    spec_img = TimelineSpec(
        video_clips=[
            TimelineVideoClip(
                clip_id="v_01",
                node_id="nod_img",
                media_type="video",
                in_sec=0.0,
                out_sec=4.0,
            )
        ]
    )
    img_refs = {
        "nod_img": MediaRefInfo(
            node_id="nod_img",
            node_type="image",
            active_version=1,
            duration_sec=0.04,
            has_media=True,
        )
    }
    rep_img = validate_media_refs(spec_img, img_refs)
    assert rep_img.clamped == []
    assert spec_img.video_clips[0].media_type == "video"  # untouched by validate_media_refs
    clamped_img, _ = clamp_to_media(spec_img, img_refs)
    assert clamped_img.video_clips[0].media_type == "image"

    # 2. Video node masquerading as media_type="image":
    #    validate_media_refs treats info.node_type="video" as authoritative and flags clamp,
    #    and clamp_to_media normalizes media_type="video" and clamps out_sec!
    spec_vid = TimelineSpec(
        video_clips=[
            TimelineVideoClip(
                clip_id="v_01",
                node_id="nod_vid",
                media_type="image",
                in_sec=0.0,
                out_sec=6.0,
            )
        ]
    )
    vid_refs = {
        "nod_vid": MediaRefInfo(
            node_id="nod_vid",
            node_type="video",
            active_version=1,
            duration_sec=3.0,
            has_media=True,
        )
    }
    rep_vid = validate_media_refs(spec_vid, vid_refs)
    assert rep_vid.clamped == ["v_01"]
    assert spec_vid.video_clips[0].media_type == "image"  # untouched by validate_media_refs
    clamped_vid, _ = clamp_to_media(spec_vid, vid_refs)
    assert clamped_vid.video_clips[0].media_type == "video"
    assert clamped_vid.video_clips[0].out_sec == pytest.approx(3.0, abs=0.01)


def test_p2_2_image_clip_stage1_trim_end_frame_and_precrop_extreme_aspect(tmp_path: Path) -> None:
    import imageio_ffmpeg
    from PIL import Image

    from app.services.timeline_renderer import (
        _build_image_zoompan_filter,
        _build_stage1_normalize_cmd,
        render_timeline_media_sync,
    )
    from app.services.timeline_spec import TimelineSpec, TimelineVideoClip

    vclip = TimelineVideoClip(
        clip_id="v_01",
        node_id="nod_strip",
        media_type="image",
        in_sec=0.0,
        out_sec=1.0,
        motion="ken_burns_in",
    )
    # 0-based `on` preserved in zoompan expression
    zp = _build_image_zoompan_filter(motion="ken_burns_in", n_frames=24, target_w=640, target_h=360, fps=24)
    assert "on/23" in zp
    assert "(on-1)" not in zp

    cmd = _build_stage1_normalize_cmd(
        ffmpeg_exe="ffmpeg",
        src_path=tmp_path / "strip.png",
        norm_path=tmp_path / "norm.mp4",
        vclip=vclip,
        in_s=0.0,
        out_s=1.0,
        speed=1.0,
        target_d=1.0,
        target_w=640,
        target_h=360,
        fps=24,
        fade_in_black=0.0,
        fade_out_black=0.0,
        use_clip_audio=False,
        preset="ultrafast",
        crf="30",
        audio_bitrate="64k",
    )
    fc_idx = cmd.index("-filter_complex") + 1
    fc = cmd[fc_idx]
    assert "trim=end_frame=1" in fc
    assert fc.index("trim=end_frame=1") < fc.index("zoompan=")
    assert "crop='min(iw,ih*" in fc
    assert fc.index("crop='min(iw,ih*") < fc.index("scale=")

    # End-to-end render smoke on an extreme-aspect 200x2000 comic-strip PNG via real bundled FFmpeg
    strip_png = tmp_path / "tall_strip.png"
    Image.new("RGB", (200, 2000), color=(40, 120, 200)).save(strip_png, format="PNG")
    assert Path(imageio_ffmpeg.get_ffmpeg_exe()).exists()
    spec = TimelineSpec(
        ratio="16:9",
        resolution="720p",
        fps=24,
        video_clips=[vclip],
    )
    res = render_timeline_media_sync(
        spec=spec,
        media_paths={"nod_strip": strip_png},
        work_dir=tmp_path / "work",
        quality="proxy",
    )
    assert res.path.is_file()
    assert res.duration_sec == pytest.approx(1.0, abs=0.15)


@pytest.mark.asyncio
async def test_p2_3_create_timeline_job_persists_state_before_slot_and_cleans_up_on_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_redis = _FakeRedis()
    fake_arq = _FakeArqPool()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: fake_redis)
    monkeypatch.setattr("app.core.redis.get_arq_pool", lambda: asyncio.sleep(0, result=fake_arq))

    seen_state_during_acquire: list[dict[str, Any] | None] = []
    orig_acquire = tj.acquire_user_job_slot

    async def _spy_acquire(user_id: str, slot: str, job_id: str) -> bool:
        seen_state_during_acquire.append(await tj.get_timeline_job_state(job_id))
        return await orig_acquire(user_id, slot, job_id)

    monkeypatch.setattr(tj, "acquire_user_job_slot", _spy_acquire)

    first = await tj.create_and_enqueue_timeline_job(
        canvas_id="cvs_p23",
        user_id="usr_p23",
        kind="render",
        quality="final",
        save_mode="new_node",
        worker_payload={"timeline_spec": {}},
    )
    assert len(seen_state_during_acquire) == 1
    assert seen_state_during_acquire[0] is not None
    assert seen_state_during_acquire[0]["status"] == "queued"

    # Second concurrent job for the same user/slot fails with CONCURRENCY_LIMIT and deletes its temp keys
    before_keys = set(fake_redis.kv.keys())
    with pytest.raises(PermissionError, match="CONCURRENCY_LIMIT"):
        await tj.create_and_enqueue_timeline_job(
            canvas_id="cvs_p23",
            user_id="usr_p23",
            kind="render",
            quality="final",
            save_mode="new_node",
            worker_payload={"timeline_spec": {}},
        )
    assert set(fake_redis.kv.keys()) == before_keys
    assert first["job_id"] in fake_redis.kv[tj.user_slot_key("usr_p23", "final")]


@pytest.mark.asyncio
async def test_r2_p1_7_image_clip_omitted_media_type_reconciled_on_render_export_and_direct_renderer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import Image

    from app.services.timeline_renderer import render_timeline_media_sync
    from app.storage.auth import is_storage_object_key_authorized

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'r2_p1_7.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db():
        async with session_factory() as s:
            yield s

    local_storage = _make_local_storage(tmp_path)
    fake_redis = _FakeRedis()
    fake_arq = _FakeArqPool()

    async def _noop_pub(canvas_id: str, ev: Any) -> str:
        _ = (canvas_id, ev)
        return "1-0"

    monkeypatch.setattr("app.api.v1.canvases.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.api.v1.timeline.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.services.timeline_jobs.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.services.rough_cut.get_storage_provider", lambda: local_storage)
    monkeypatch.setattr("app.api.v1.canvases.publish_canvas_event", _noop_pub)
    monkeypatch.setattr("app.core.redis.get_redis", lambda: fake_redis)
    monkeypatch.setattr("app.core.redis.get_arq_pool", lambda: asyncio.sleep(0, result=fake_arq))

    img_buf = io.BytesIO()
    Image.new("RGB", (320, 180), color=(30, 140, 220)).save(img_buf, format="PNG")
    img_bytes = img_buf.getvalue()

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            uid_owner, _, h_owner = await _register_user(client, "r2p17owner", "图片剪辑主")
            uid_outsider, _, _ = await _register_user(client, "r2p17out", "外部用户")
            cvs = (
                await client.post(
                    "/api/v1/canvases",
                    headers=h_owner,
                    json={"title": "图片时间轴测试"},
                )
            ).json()
            cid = cvs["id"]

            stored_img = await local_storage.put_bytes(
                img_bytes,
                object_key=f"canvas/{cid}/still_shot.png",
                content_type="image/png",
            )
            async with session_factory() as s:
                img_node = CanvasNode(
                    canvas_id=cid,
                    node_type="image",
                    title="静帧镜1",
                    status="done",
                    position_x=100.0,
                    position_y=100.0,
                    output={
                        "url": stored_img.public_url,
                        "object_key": stored_img.object_key,
                        "mime_type": "image/png",
                        "width": 320,
                        "height": 180,
                    },
                )
                s.add(img_node)
                await s.commit()
                await s.refresh(img_node)

            # Intentionally omit `media_type` so Pydantic defaults it to `"video"`!
            omitted_type_spec = {
                "schema_version": 1,
                "revision": 0,
                "canvas_ratio": "16:9",
                "resolution": "720p",
                "fps": 24,
                "video_clips": [
                    {
                        "clip_id": "v_img_01",
                        "node_id": img_node.id,
                        "title": "静帧镜1",
                        "in_sec": 0.0,
                        "out_sec": 1.5,
                    }
                ],
            }

            # 1) REST timeline-render reconciles media_type -> "image" and renders full 1.5s
            r_render = await client.post(
                f"/api/v1/canvases/{cid}/timeline-render",
                headers=h_owner,
                json={
                    "timeline_spec": omitted_type_spec,
                    "save_mode": "export_only",
                    "quality": "proxy",
                },
            )
            assert r_render.status_code == 202, r_render.text
            render_job_id = r_render.json()["job_id"]
            render_payload = await tj.get_timeline_job_payload(render_job_id)
            assert render_payload is not None
            assert render_payload["timeline_spec"]["video_clips"][0]["media_type"] == "image"

            render_done = await tj.render_timeline_job(
                {},
                render_job_id,
                storage=local_storage,
                session_factory=session_factory,
            )
            assert render_done["status"] == "done", render_done
            assert render_done["result"]["duration_sec"] == pytest.approx(1.5, abs=0.15)
            assert render_done["result"]["qc"]["clamped"] == []

            # R2-P1-6: preview key under previews/timeline/{cid}/... is authorized for owner, denied for outsider
            preview_keys = list(fake_redis.zsets.get(tj.PREVIEW_ZSET_KEY, {}).keys())
            assert any(k.startswith(f"previews/timeline/{cid}/") for k in preview_keys)
            tl_preview_key = next(k for k in preview_keys if k.startswith(f"previews/timeline/{cid}/"))
            async with session_factory() as s:
                assert await is_storage_object_key_authorized(tl_preview_key, db=s, requester_user_id=uid_owner)
                assert not await is_storage_object_key_authorized(tl_preview_key, db=s, requester_user_id=uid_outsider)

            # 2) REST timeline-export-project reconciles media_type -> "image" and exports valid FCPXML
            r_export = await client.post(
                f"/api/v1/canvases/{cid}/timeline-export-project",
                headers=h_owner,
                json={
                    "timeline_spec": omitted_type_spec,
                    "format": "bundle",
                    "title": "图片工程导出",
                },
            )
            assert r_export.status_code == 202, r_export.text
            bundle_job_id = r_export.json()["job_id"]
            bundle_payload = await tj.get_timeline_job_payload(bundle_job_id)
            assert bundle_payload is not None
            assert bundle_payload["timeline_spec"]["video_clips"][0]["media_type"] == "image"

            bundle_done = await tj.export_timeline_bundle_job(
                {},
                bundle_job_id,
                storage=local_storage,
            )
            assert bundle_done["status"] == "done", bundle_done
            bundle_key = next(
                k
                for k in fake_redis.zsets.get(tj.PREVIEW_ZSET_KEY, {})
                if k.startswith(f"previews/timeline_bundles/{cid}/")
            )
            async with session_factory() as s:
                assert await is_storage_object_key_authorized(bundle_key, db=s, requester_user_id=uid_owner)
                assert not await is_storage_object_key_authorized(bundle_key, db=s, requester_user_id=uid_outsider)
            with zipfile.ZipFile(tmp_path / "storage" / bundle_key, "r") as zf:
                fcpxml_root = ET.fromstring(zf.read("project.fcpxml").decode("utf-8"))
                assets = fcpxml_root.findall(".//resources/asset")
                assert len(assets) == 1
                assert assets[0].attrib.get("hasAudio") == "0"
                assert assets[0].attrib.get("duration") == "0s"
                clip_els = fcpxml_root.findall(".//spine/asset-clip")
                assert len(clip_els) == 1
                assert clip_els[0].attrib.get("start") == "0s"
                assert clip_els[0].attrib.get("duration") == "36/24s"

            # 3) Direct renderer defense-in-depth: PNG path with omitted media_type (defaults to "video")
            direct_png = tmp_path / "direct_still.png"
            direct_png.write_bytes(img_bytes)
            direct_spec = TimelineSpec(
                canvas_ratio="16:9",
                resolution="720p",
                fps=24,
                video_clips=[
                    TimelineVideoClip(
                        clip_id="v_direct",
                        node_id="nod_direct_png",
                        in_sec=0.0,
                        out_sec=1.2,
                    )
                ],
            )
            assert direct_spec.video_clips[0].media_type == "video"
            direct_res = render_timeline_media_sync(
                spec=direct_spec,
                media_paths={"nod_direct_png": direct_png},
                work_dir=tmp_path / "work_direct",
                quality="proxy",
            )
            assert direct_res.path.is_file()
            assert direct_res.duration_sec == pytest.approx(1.2, abs=0.15)
            assert direct_res.qc["clamped"] == []
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


def test_track_b1_video_crop_zoom_and_set_subtitle_forgiving_aliases() -> None:
    from app.services.timeline_spec import (
        MediaRefInfo,
        TimelineSpec,
        TimelineVideoClip,
        apply_timeline_ops,
        normalize_timeline_spec,
        split_video_clip,
    )

    # 1) Direct constructor + zoom alias + clamping
    c_zoom = TimelineVideoClip(
        clip_id="v_01",
        node_id="nod_v1",
        in_sec=0.0,
        out_sec=2.0,
        zoom=1.22,
        pos_x=1.8,
        pos_y=-0.12,
    )
    assert c_zoom.motion == "none"
    assert c_zoom.scale == pytest.approx(1.22)
    assert c_zoom.pos_x == pytest.approx(1.0)
    assert c_zoom.pos_y == pytest.approx(-0.12)

    # Image clip still defaults motion="ken_burns_in"
    c_img = TimelineVideoClip(
        clip_id="v_img",
        node_id="nod_img",
        media_type="image",
        in_sec=0.0,
        out_sec=3.0,
    )
    assert c_img.motion == "ken_burns_in"

    # 2) normalize_timeline_spec clamps out-of-range scale/pos_x/pos_y with warnings
    norm_spec, norm_warns = normalize_timeline_spec(
        {
            "video_clips": [
                {
                    "clip_id": "v_01",
                    "node_id": "nod_v1",
                    "in_sec": 0.0,
                    "out_sec": 2.0,
                    "scale": 3.5,
                    "pos_x": -1.5,
                    "pos_y": 0.25,
                }
            ]
        }
    )
    assert norm_spec.video_clips[0].scale == pytest.approx(2.5)
    assert norm_spec.video_clips[0].pos_x == pytest.approx(-1.0)
    assert norm_spec.video_clips[0].pos_y == pytest.approx(0.25)
    assert any("scale" in w for w in norm_warns)
    assert any("pos_x" in w for w in norm_warns)

    # 3) split_video_clip & ops (`add_clip`, `update_clip`, `split_clip`, `set_subtitle` aliases)
    split_spec, _ = split_video_clip(
        TimelineSpec(video_clips=[c_zoom]),
        "v_01",
        1.0,
        new_clip_id="v_02",
    )
    assert split_spec.video_clips[0].scale == pytest.approx(1.22)
    assert split_spec.video_clips[1].scale == pytest.approx(1.22)
    assert split_spec.video_clips[1].pos_y == pytest.approx(-0.12)

    refs = {
        "nod_v1": MediaRefInfo(
            node_id="nod_v1",
            node_type="video",
            active_version=1,
            duration_sec=4.0,
            has_media=True,
            title="主镜头",
        ),
        "nod_v2": MediaRefInfo(
            node_id="nod_v2",
            node_type="video",
            active_version=1,
            duration_sec=3.0,
            has_media=True,
            title="副镜头",
        ),
    }
    ops_res = apply_timeline_ops(
        TimelineSpec(video_clips=[TimelineVideoClip(clip_id="v_01", node_id="nod_v1", in_sec=0.0, out_sec=3.0)]),
        [
            {
                "op": "add_clip",
                "node_id": "nod_v2",
                "in_sec": 0.0,
                "out_sec": 2.0,
                "zoom": 1.35,
                "pos_y": -0.15,
                "motion": "ken_burns_in",
            },
            {
                "op": "update_clip",
                "clip_id": "v_01",
                "scale": 1.18,
                "pos_x": 0.1,
                "pos_y": -0.12,
            },
            {
                "op": "split_clip",
                "clip_id": "v_01",
                "at_sec": 1.5,
                "new_clip_id": "v_01b",
                "zoom": 1.28,
                "pos_y": -0.14,
            },
            {
                "op": "set_subtitle",
                "style_preset": "bold_short_white",
                "subtitles": [
                    {"start": 0.0, "end": 1.4, "content": "可恶，明天又要上班！"},
                    {"from": 1.45, "to": 2.9, "line": "我宣布**取消上班**！"},
                    {"from_sec": 3.0, "to_sec": 4.2, "text": "谁同意？谁反对？"},
                ],
            },
        ],
        node_resolver=lambda k: refs.get(k),
        sfx_resolver=lambda _k: None,
    )
    by_cid = {c.clip_id: c for c in ops_res.spec.video_clips}
    assert by_cid["v_01"].scale == pytest.approx(1.18)
    assert by_cid["v_01"].pos_y == pytest.approx(-0.12)
    assert by_cid["v_01b"].scale == pytest.approx(1.28)
    assert by_cid["v_01b"].pos_y == pytest.approx(-0.14)
    assert by_cid["v_02"].scale == pytest.approx(1.35)
    assert by_cid["v_02"].motion == "ken_burns_in"

    assert ops_res.spec.subtitle is not None
    assert ops_res.spec.subtitle.style_preset == "bold_short_white"
    assert len(ops_res.spec.subtitle.cues) == 3
    assert ops_res.spec.subtitle.cues[0].start_sec == pytest.approx(0.0)
    assert ops_res.spec.subtitle.cues[0].end_sec == pytest.approx(1.4)
    assert ops_res.spec.subtitle.cues[0].text == "可恶，明天又要上班！"
    assert ops_res.spec.subtitle.cues[1].text == "我宣布**取消上班**！"


def test_track_b1_ass_keyword_highlight_and_injection_escape() -> None:
    from app.services.timeline_renderer import (
        _build_ass_subtitle_file,
        _format_ass_text_with_highlights,
    )
    from app.services.timeline_spec import TimelineSubtitleCue

    ass_clean = _build_ass_subtitle_file(
        [
            TimelineSubtitleCue(
                id="sub_01",
                start_sec=0.0,
                end_sec=1.5,
                text="我宣布**取消上班**！{\\fs999}危险{注入}",
            )
        ],
        preset="cinema_clean",
        target_w=1280,
        target_h=720,
    )
    assert r"{\1c&H004DE1FF&}取消上班{\1c&H00FFFFFF&}" in ass_clean
    assert "\\{\\" in ass_clean and r"\}" in ass_clean
    assert "{\\fs999}" not in ass_clean

    # bold_short base color is already yellow -> highlighted keyword uses crisp white &H00FFFFFF&
    hi_bold = _format_ass_text_with_highlights(
        "全体注意**带薪放假{\\b0}**立刻执行",
        "bold_short",
    )
    assert r"{\1c&H00FFFFFF&}带薪放假\{" in hi_bold
    assert r"{\1c&H0038F0FF&}" in hi_bold


def test_track_b1_physical_ffmpeg_video_motions_crop_zoom_and_highlighted_ass(
    tmp_path: Path,
) -> None:
    from app.services.timeline_renderer import (
        _build_video_clip_visual_filter,
        render_timeline_media_sync,
    )
    from app.services.timeline_spec import (
        TimelineSpec,
        TimelineSubtitleCue,
        TimelineSubtitleSpec,
        TimelineVideoClip,
    )

    exe = imageio_ffmpeg.get_ffmpeg_exe()
    src_mp4 = tmp_path / "talking_head.mp4"
    subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:d=1.2:r=24",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1.2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-shortest",
            str(src_mp4),
        ],
        check=True,
        capture_output=True,
    )

    # Verify filter helper Case A, Case B, Case C
    c_plain = TimelineVideoClip(clip_id="v_a", node_id="n1", in_sec=0.0, out_sec=0.6)
    vf_a = _build_video_clip_visual_filter(c_plain, 640, 360, 0.6)
    assert "crop=" not in vf_a

    c_punch = TimelineVideoClip(clip_id="v_b", node_id="n1", in_sec=0.0, out_sec=0.6, scale=1.22, pos_y=-0.12)
    vf_b = _build_video_clip_visual_filter(c_punch, 640, 360, 0.6)
    assert ",scale=780:438,crop=640:360:70:34" in vf_b

    # Render an all-in-one timeline testing static 1.22x punch-in + EVERY video motion preset + **重点词** ASS burn!
    motions = ("ken_burns_in", "ken_burns_out", "pan_left", "pan_right", "shake")
    clips = [
        TimelineVideoClip(
            clip_id="v_punch",
            node_id="nod_src",
            media_type="video",
            motion="none",
            scale=1.22,
            pos_y=-0.12,
            in_sec=0.0,
            out_sec=0.5,
        ),
        *[
            TimelineVideoClip(
                clip_id=f"v_{m}",
                node_id="nod_src",
                media_type="video",
                motion=m,  # type: ignore[arg-type]
                scale=1.08 if m == "ken_burns_in" else 1.0,
                pos_y=-0.10 if m == "ken_burns_in" else 0.0,
                in_sec=0.0,
                out_sec=0.5,
            )
            for m in motions
        ],
    ]
    spec = TimelineSpec(
        canvas_ratio="16:9",
        resolution="720p",
        fps=24,
        video_clips=clips,
        subtitle=TimelineSubtitleSpec(
            enabled=True,
            style_preset="cinema_clean",
            cues=[
                TimelineSubtitleCue(
                    id="sub_01",
                    start_sec=0.05,
                    end_sec=1.4,
                    text="我宣布**取消上班**！",
                )
            ],
        ),
    )
    res = render_timeline_media_sync(
        spec=spec,
        media_paths={"nod_src": src_mp4},
        work_dir=tmp_path / "work_b1",
        quality="proxy",
    )
    assert res.path.is_file() and res.path.stat().st_size > 1024
    assert res.duration_sec == pytest.approx(3.0, abs=0.2)


def test_track_b1_pause_aware_script_aligner_and_sharpest_frame_selector(
    tmp_path: Path,
) -> None:
    from app.services.audio_clip import align_script_to_audio_pauses_sync
    from app.services.video_clip import (
        extract_video_frame_sync,
        select_sharpest_frame_timestamp_sync,
    )

    exe = imageio_ffmpeg.get_ffmpeg_exe()

    # 1) Synthesize speech-like 4-beat WAV with real acoustic silence pauses at ~1.0-1.24s, ~2.14-2.38s, ~2.88-3.12s
    fc_audio = (
        "sine=f=420:d=1.00[b1];anullsrc=r=24000:cl=mono:d=0.24[s1];"
        "sine=f=500:d=0.90[b2];anullsrc=r=24000:cl=mono:d=0.24[s2];"
        "sine=f=580:d=0.50[b3];anullsrc=r=24000:cl=mono:d=0.24[s3];"
        "sine=f=460:d=0.55[b4];"
        "[b1][s1][b2][s2][b3][s3][b4]concat=n=7:v=0:a=1[a]"
    )
    wav_path = tmp_path / "four_beats.wav"
    subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-filter_complex",
            fc_audio,
            "-map",
            "[a]",
            "-ar",
            "24000",
            "-ac",
            "1",
            str(wav_path),
        ],
        check=True,
        capture_output=True,
    )
    script = "可恶，明天又要上班！我宣布取消上班！谁同意？谁反对？"
    cues = align_script_to_audio_pauses_sync(wav_path.read_bytes(), script)
    assert [c["text"] for c in cues] == [
        "可恶，明天又要上班！",
        "我宣布取消上班！",
        "谁同意？",
        "谁反对？",
    ]
    # Verify cues snapped cleanly into the 3 synthesized pause windows with ~0.04s breathing gaps!
    pause_windows = [(0.98, 1.26), (2.12, 2.40), (2.86, 3.14)]
    for i, (pw_lo, pw_hi) in enumerate(pause_windows):
        prev_end = cues[i]["end_sec"]
        next_start = cues[i + 1]["start_sec"]
        assert pw_lo <= prev_end <= pw_hi
        assert pw_lo <= next_start <= pw_hi
        assert round(next_start - prev_end, 2) == pytest.approx(0.04, abs=0.01)
        assert cues[i]["end_sec"] - cues[i]["start_sec"] >= 0.35

    # 2) Synthesize video with black (0-0.85s) -> blurry (0.85-1.10s) -> SHARP (1.10-1.35s) -> white flash (1.35-1.70s)
    vid_path = tmp_path / "focus_sweep.mp4"
    fc_vid = (
        "color=c=black:s=320x180:d=0.85:r=24[v0];"
        "testsrc2=s=320x180:d=0.25:r=24,boxblur=10:2[v1];"
        "testsrc2=s=320x180:d=0.25:r=24[v2];"
        "color=c=white:s=320x180:d=0.35:r=24[v3];"
        "[v0][v1][v2][v3]concat=n=4:v=1:a=0[v]"
    )
    subprocess.run(
        [
            exe,
            "-y",
            "-hide_banner",
            "-filter_complex",
            fc_vid,
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(vid_path),
        ],
        check=True,
        capture_output=True,
    )
    sharp_ts = select_sharpest_frame_timestamp_sync(
        vid_path,
        1.0,
        window_sec=0.8,
        samples=5,
    )
    assert 1.10 <= sharp_ts <= 1.35

    png_smart, w_s, h_s = extract_video_frame_sync(
        vid_path,
        which="timestamp",
        timestamp_sec=0.75,  # black region, window [0.35, 1.15] reaches sharp frame!
        smart_sharp=True,
        window_sec=0.9,
        samples=5,
    )
    assert (w_s, h_s) == (320, 180) and len(png_smart) > 200
    png_exact, _, _ = extract_video_frame_sync(
        vid_path,
        which="timestamp",
        timestamp_sec=0.20,
        exact=True,
    )
    # Smart-sharp frame (colorful testsrc2) compresses larger than solid-black exact frame
    assert len(png_smart) > len(png_exact)


@pytest.mark.asyncio
async def test_track_b1_audio_clip_save_to_canvas_inherits_purpose_and_derived_edge(
    tmp_path: Path,
) -> None:
    from sqlalchemy import select

    from app.models.canvas import Canvas, CanvasEdge
    from app.models.user import User
    from app.services.audio_clip import NodeAudioClipRequest, execute_node_audio_clip

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'b1_audio.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    local_storage = _make_local_storage(tmp_path)
    wav_bytes = _synth_wav_bytes(tmp_path, "src_bgm.wav", duration=1.6, freq=520)

    try:
        async with session_factory() as db:
            user = User(username="b1auduser", nickname="音频测试", password_hash="x")
            db.add(user)
            await db.flush()
            cvs = Canvas(title="音频派生测试", user_id=user.id)
            db.add(cvs)
            await db.flush()

            stored = await local_storage.put_bytes(
                wav_bytes,
                object_key=f"canvas/{cvs.id}/bgm_src.wav",
                content_type="audio/wav",
            )
            src_node = CanvasNode(
                canvas_id=cvs.id,
                node_type="audio",
                title="氛围配乐",
                status="done",
                config={"prompt": "氛围配乐", "params": {"purpose": "BGM"}},
                output={
                    "url": stored.public_url,
                    "object_key": stored.object_key,
                    "mime_type": "audio/wav",
                    "duration": 1.6,
                    "purpose": "BGM",
                },
            )
            db.add(src_node)
            await db.commit()
            await db.refresh(src_node)

            res = await execute_node_audio_clip(
                db=db,
                node=src_node,
                payload=NodeAudioClipRequest(
                    mode="process",
                    start_sec=0.1,
                    end_sec=1.2,
                    output_format="wav",
                    save_to_canvas=True,
                ),
                requester_user_id=user.id,
                storage=local_storage,
                commit=True,
            )
            new_nid = res["node_id"]
            assert new_nid is not None
            new_node = await db.get(CanvasNode, new_nid)
            assert new_node is not None
            assert new_node.config["params"]["purpose"] == "bgm"
            assert new_node.output["purpose"] == "bgm"

            edges = list(
                (
                    await db.scalars(
                        select(CanvasEdge).where(
                            CanvasEdge.canvas_id == cvs.id,
                            CanvasEdge.source_node_id == src_node.id,
                            CanvasEdge.target_node_id == new_nid,
                        )
                    )
                ).all()
            )
            assert len(edges) == 1
            assert edges[0].edge_meta == {"relation": "derived"}
    finally:
        await engine.dispose()


@pytest.mark.parametrize("timeout", [False, True])
async def test_timeline_job_deadline_and_interrupt(monkeypatch, timeout):
    redis = _FakeRedis()
    monkeypatch.setattr(tj, "_get_redis", lambda: redis)
    monkeypatch.setattr(tj, "_get_arq_pool", lambda: asyncio.sleep(0, result=_FakeArqPool()))
    monkeypatch.setattr(tj, "publish_timeline_job_progress", lambda *a: asyncio.sleep(0))
    state = await tj.create_and_enqueue_timeline_job(
        canvas_id="cvs", user_id="usr", kind="render", quality="final", save_mode="new_node", worker_payload={}
    )
    jid = state["job_id"]
    if timeout:
        monkeypatch.setattr(tj, "get_timeline_job_payload", lambda *a: asyncio.sleep(5))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(tj.render_timeline_job({}, jid), timeout=0.1)
    else:
        await redis.zadd(tj.JOB_DEADLINES, {jid: time.time() - 10})
        assert await tj.recover_stale_timeline_jobs() == 1
    assert (await tj.get_timeline_job_state(jid))["status"] == "failed"
    assert await redis.get(tj.user_slot_key("usr", "final")) is None
    assert await tj.recover_stale_timeline_jobs() == 0
    # A late ARQ delivery must not revive the deadline or replace the terminal result.
    assert (await tj.render_timeline_job({}, jid))["status"] == "failed"
    assert jid not in redis.zsets[tj.JOB_DEADLINES]
    with pytest.raises(tj.TimelineRenderCancelled):
        await tj._require_live_job(state)


async def test_timeline_worker_stops_before_render_if_recovered_during_load(monkeypatch, tmp_path):
    redis = _FakeRedis()
    monkeypatch.setattr(tj, "_get_redis", lambda: redis)
    monkeypatch.setattr(tj, "_get_arq_pool", lambda: asyncio.sleep(0, result=_FakeArqPool()))
    monkeypatch.setattr(tj, "publish_timeline_job_progress", lambda *a: asyncio.sleep(0))
    state = await tj.create_and_enqueue_timeline_job(
        canvas_id="cvs", user_id="usr", kind="render", quality="final", save_mode="new_node", worker_payload={}
    )
    jid = state["job_id"]

    async def stale_payload(job_id):
        await tj._finish_interrupted(job_id, "expired")
        return {"timeline_spec": {"video_clips": [{"clip_id": "c1", "node_id": "n", "in_sec": 0, "out_sec": 1}]}}

    monkeypatch.setattr(tj, "get_timeline_job_payload", stale_payload)
    monkeypatch.setattr(tj, "_load_authorized_media_map", lambda **kw: pytest.fail("recovered job ran again"))
    result = await tj.render_timeline_job({}, jid, storage=_make_local_storage(tmp_path))
    assert result["status"] == "failed" and result["error"] == "expired"
    assert jid not in redis.zsets[tj.JOB_DEADLINES]
