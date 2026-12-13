"""Tests for the built-in SFX catalog, generated assets and the /api/v1/sfx routes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.services import sfx_catalog as sc

EXPECTED_COUNTS = {"transition": 6, "impact": 5, "riser": 4, "ui": 5, "accent": 3, "ambience": 3}


@pytest.fixture(autouse=True)
def _fresh_catalog():
    sc.clear_catalog_cache()
    yield
    sc.clear_catalog_cache()


def test_generated_catalog_and_assets() -> None:
    raw = json.loads(sc.SFX_CATALOG_PATH.read_text(encoding="utf-8"))
    items = raw["items"]
    assert len(items) == 26
    for it in items:
        for key in ("sfx_id", "title", "category", "duration_sec", "tags", "quality_tier", "filename", "license"):
            assert key in it, (key, it)
        assert it["license"] == "generated-internal"
        assert it["quality_tier"] == "synth_good"
        assert any(ord(ch) > 127 for ch in it["title"])  # Chinese title
        assert any(any(ord(ch) > 127 for ch in t) for t in it["tags"])
        assert any(t.isascii() for t in it["tags"])
    entries = sc.load_catalog()
    assert len(entries) == 26
    counts: dict[str, int] = {}
    for e in entries:
        counts[e.category] = counts.get(e.category, 0) + 1
        path = sc.resolve_sfx_path(e.uri)
        assert path is not None and path.is_file() and path.stat().st_size > 1000
        assert e.duration_sec > 0
        if e.category == "ambience":
            assert 8.0 <= e.duration_sec <= 12.0
    assert counts == EXPECTED_COUNTS
    total = sum(sc.resolve_sfx_path(e.sfx_id).stat().st_size for e in entries)  # type: ignore[union-attr]
    assert total < 3 * 1024 * 1024


def test_resolve_and_whitelist() -> None:
    e = sc.resolve_sfx("sfx://whoosh_fast_01")
    assert e is not None and e.sfx_id == "whoosh_fast_01" and e.uri == "sfx://whoosh_fast_01"
    assert sc.resolve_sfx("whoosh_fast_01") is e or sc.resolve_sfx("whoosh_fast_01") == e
    for bad in (
        "../x",
        "sfx://../x",
        "sfx://A",
        "WHOOSH_FAST_01",
        "a",
        "x" * 49,
        "sfx://" + "a" * 49,
        "whoosh-fast",
        "whoosh_fast_01.mp3",
        "",
        "sfx://",
        "..\\x",
        "a/b",
        "sfx://nonexistent_99",
    ):
        assert sc.resolve_sfx(bad) is None, bad
        assert sc.resolve_sfx_path(bad) is None, bad
    assert sc.resolve_sfx(None) is None  # type: ignore[arg-type]
    assert sc.normalize_sfx_id("sfx://ui_pop_01") == "ui_pop_01"
    assert sc.normalize_sfx_id("x" * 48) == "x" * 48


def test_resolve_path_stays_inside_assets_dir(tmp_path: Path, monkeypatch) -> None:
    assets = tmp_path / "sfx"
    assets.mkdir()
    (tmp_path / "secret.mp3").write_bytes(b"x" * 10)
    (assets / "good_one.mp3").write_bytes(b"y" * 10)
    catalog = {
        "items": [
            {"sfx_id": "good_one", "title": "好", "category": "ui", "duration_sec": 0.2, "filename": "good_one.mp3"},
            {"sfx_id": "evil_one", "title": "坏", "category": "ui", "duration_sec": 0.2, "filename": "../secret.mp3"},
            {"sfx_id": "Bad-ID", "title": "坏", "category": "ui", "duration_sec": 0.2, "filename": "x.mp3"},
            {"sfx_id": "zero_dur", "title": "坏", "category": "ui", "duration_sec": 0, "filename": "zero_dur.mp3"},
            {"sfx_id": "good_one", "title": "重复", "category": "ui", "duration_sec": 0.3, "filename": "good_one.mp3"},
        ]
    }
    (assets / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(sc, "SFX_ASSETS_DIR", assets)
    monkeypatch.setattr(sc, "SFX_CATALOG_PATH", assets / "catalog.json")
    sc.clear_catalog_cache()
    ids = [e.sfx_id for e in sc.load_catalog()]
    assert ids == ["good_one"]
    assert sc.resolve_sfx("good_one").title == "好"  # type: ignore[union-attr]
    assert sc.resolve_sfx_path("good_one") == (assets / "good_one.mp3").resolve()
    assert sc.resolve_sfx_path("evil_one") is None


def test_missing_catalog_is_empty(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sc, "SFX_CATALOG_PATH", tmp_path / "missing.json")
    sc.clear_catalog_cache()
    assert sc.load_catalog() == []
    assert sc.search_sfx("whoosh") == []


def test_search() -> None:
    assert len(sc.search_sfx("", limit=100)) == 26
    assert len(sc.search_sfx("", limit=5)) == 5
    whoosh = sc.search_sfx("whoosh")
    assert whoosh and whoosh[0].category == "transition"
    assert {e.sfx_id for e in whoosh[:2]} == {"whoosh_fast_01", "whoosh_slow_01"}
    zh = sc.search_sfx("呼啸")
    assert zh and zh[0].sfx_id.startswith("whoosh_")
    assert sc.search_sfx("心跳")[0].sfx_id == "heartbeat_accel_01"
    assert sc.search_sfx("字幕")[0].sfx_id == "ui_subtitle_pop_01"
    ui = sc.search_sfx("", category="ui")
    assert len(ui) == 5 and all(e.category == "ui" for e in ui)
    assert all(e.category == "impact" for e in sc.search_sfx("hit", category="impact"))
    assert sc.search_sfx("完全不存在的关键词zzz") == []
    assert sc.search_sfx("", category="nope") == []


def test_to_sfx_ref_info() -> None:
    pytest.importorskip("app.services.timeline_spec")
    from app.services import timeline_spec

    if not hasattr(timeline_spec, "SfxRefInfo"):
        pytest.skip("timeline_spec.SfxRefInfo not available yet")
    entry = sc.resolve_sfx("boom_low_01")
    assert entry is not None
    info = sc.to_sfx_ref_info(entry)
    assert info.sfx_id == "sfx://boom_low_01"
    assert info.title == entry.title and info.duration_sec == entry.duration_sec


def test_api_dict_shape() -> None:
    entry = sc.resolve_sfx("ui_pop_01")
    d = sc.sfx_entry_to_api_dict(entry)  # type: ignore[arg-type]
    assert d["audio_url"] == "/api/v1/sfx/ui_pop_01/audio"
    assert set(d) == {"sfx_id", "uri", "title", "category", "duration_sec", "tags", "quality_tier", "audio_url"}


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------


def _client_app():
    from app.core.security import get_current_user
    from app.main import app

    class _U:
        id = "u-test"
        must_change_password = False

    return app, get_current_user, _U()


def test_api_list_requires_auth_and_returns_items() -> None:
    app, get_current_user, user = _client_app()

    async def _go():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            unauth = await client.get("/api/v1/sfx")
            app.dependency_overrides[get_current_user] = lambda: user
            try:
                res = await client.get("/api/v1/sfx")
                filtered = await client.get("/api/v1/sfx", params={"q": "whoosh", "category": "transition"})
            finally:
                app.dependency_overrides.pop(get_current_user, None)
            return unauth, res, filtered

    unauth, res, filtered = asyncio.run(_go())
    assert unauth.status_code in (401, 403)
    assert res.status_code == 200
    body = res.json()
    assert len(body["items"]) == 26
    assert body["categories"] == ["transition", "impact", "riser", "ui", "accent", "ambience"]
    assert body["category_labels"]["transition"] == "转场"
    first = body["items"][0]
    assert first["audio_url"] == f"/api/v1/sfx/{first['sfx_id']}/audio"
    assert first["uri"] == f"sfx://{first['sfx_id']}"
    fb = filtered.json()["items"]
    assert fb and all(i["category"] == "transition" for i in fb)


def test_api_audio_public_static() -> None:
    app, _get_current_user, _user = _client_app()

    async def _go():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            ok = await client.get("/api/v1/sfx/ui_click_01/audio")
            missing = await client.get("/api/v1/sfx/not_a_sound_01/audio")
            bad = await client.get("/api/v1/sfx/BAD-ID/audio")
            traversal = await client.get("/api/v1/sfx/..%2F..%2Fcatalog/audio")
            too_long = await client.get(f"/api/v1/sfx/{'a' * 49}/audio")
            return ok, missing, bad, traversal, too_long

    ok, missing, bad, traversal, too_long = asyncio.run(_go())
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("audio/mpeg")
    assert ok.headers["cache-control"] == "public, max-age=86400"
    assert len(ok.content) == sc.resolve_sfx_path("ui_click_01").stat().st_size  # type: ignore[union-attr]
    assert ok.content[:3] == b"ID3" or ok.content[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
    for r in (missing, bad, traversal, too_long):
        assert r.status_code == 404
