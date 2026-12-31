"""New edits after switching versions must not inherit previous tasks or asset metadata."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_canvas_stability import _node
from test_canvas_stability import graph as graph

from app.agents.ops import audio_edits, image_edits, video_edits
from app.agents.ops.revert_graph import undo_node
from app.models.canvas import CanvasNode
from app.orchestration.audio_subtitles import _persist_audio_subtitle
from app.services.canvas_clone import remap_derived_links
from app.services.rough_cut import apply_timeline_render_version
from app.services.timeline_spec import TimelineSpec, TimelineVideoClip


def _previous():
    paid = {"id": "orig", "url": "old", "version": 1, "is_draft": True, "vendor_task_id": "paid"}
    return {
        "url": "old",
        "is_draft": True,
        "vendor_task_id": "paid",
        "subtitle_srt": "old subtitle",
        "has_audio": False,
        "fps": 25,
        "origin_node_id": "older",
        "operation": "视频修剪",
        "active_version_id": "orig",
        "active_version": 1,
        "versions": [paid, {"version": 4, "url": "fourth"}],
        "derived_from_audio_node_id": "sound",
        "source": "generated",
    }


def _verify(node):
    out = node.output
    assert node.version == out["active_version"] == 5
    assert out["derived_from_audio_node_id"] == "sound"
    assert out["url"] == out["versions"][-1]["url"] == "new"
    assert not {"is_draft", "vendor_task_id", "active_version_id", "subtitle_srt"}.intersection(out)
    assert not {"fps", "has_audio", "operation", "origin_node_id"}.intersection(out)
    assert out["versions"][0]["vendor_task_id"] == "paid"
    assert [v["version"] for v in out["versions"]] == [1, 4, 5]


@pytest.mark.parametrize("modality", ["image", "video", "audio"])
async def test_agent_clip_after_switch_preserves_history_and_node_links_only(monkeypatch, modality):
    target = CanvasNode(id="id", title="test", node_type=modality, config={}, output=_previous(), version=1)
    stored = SimpleNamespace(public_url="new", object_key="object", provider="local", size=42)
    segment = dict(stored=stored, title="cut", thumbnail_url="thumb", duration=2.1)
    tile = dict(stored=stored, width=50, height=40, mime_type="image/png")
    batch = MagicMock()
    batch.resolve_node.return_value = target
    batch.all_nodes = [target]
    batch.staged_media = {
        0: dict(
            ok=True,
            save_as_new=False,
            mode="crop" if modality == "image" else "trim",
            stored=stored,
            tiles=[tile],
            segments=[segment],
            mime_type="audio/wav",
            duration=2.1,
            dialogue={"audio_clip_processed": True, "transcript_reference": "words"},
        )
    }
    module, method = {
        "image": (image_edits, image_edits.dispatch_image_process),
        "video": (video_edits, video_edits.dispatch_video_clip),
        "audio": (audio_edits, audio_edits.dispatch_audio_clip),
    }[modality]
    monkeypatch.setattr(module, "_check_node_writable", AsyncMock(return_value=None))
    await method(batch, 0, {"target": target.id})
    _verify(target)
    assert target.output["storage_provider"] == "local"
    if modality == "audio":
        assert target.output["transcript_reference"] == "words"


def test_render_after_switch_keeps_draft_config_but_not_previous_media():
    spec = TimelineSpec(
        revision=3, video_clips=[TimelineVideoClip(clip_id="v_01", node_id="n", in_sec=0.0, out_sec=1.0)]
    )
    node = CanvasNode(node_type="video", config={"timeline_spec": {"revision": 4}}, output=_previous(), version=1)
    assert not apply_timeline_render_version(node, entry={"url": "new"}, spec=spec, base_revision=3, prompt_desc="cut")
    _verify(node)
    assert node.config == {"timeline_spec": {"revision": 4}}


@pytest.mark.parametrize("locked", [False, True])
async def test_regenerating_subtitle_respects_lock_and_undo_after_history_cap(graph, locked):
    c, base, factory, _, _ = graph
    audio = (await _node(c, base, node_type="audio", title="长" * 200))["id"]
    old = {
        "active_version": 1,
        "active_version_id": "orig",
        "text": "1",
        "versions": [{"version": i, "text": str(i), "id": "orig" if i == 1 else str(i)} for i in range(1, 21)],
    }
    subtitle = (await _node(c, base, title="音频字幕", output=old, config={"locked": locked}))["id"]
    (await c.post(base + "/edges", json={"source_node_id": audio, "target_node_id": subtitle})).raise_for_status()
    async with factory() as db:
        source = await db.get(CanvasNode, audio)
        edit = {}
        _, changed, edge, *_ = await _persist_audio_subtitle(db, source, {}, "line", "new", edit=edit)
        await db.flush()
        if locked:
            assert changed.id != subtitle and edge and not edit and len(changed.title) <= 200
        else:
            assert changed.id == subtitle and not edge and changed.version == changed.output["active_version"] == 21
            assert "active_version_id" not in changed.output
            assert changed.output["versions"][0]["version"] == 2
            batch = SimpleNamespace(
                db=db,
                run=None,
                conflicts=SimpleNamespace(nodes=set(), timelines=set()),
                upserted_nodes={},
                reverted_count=0,
            )
            assert edit["after_version"] == changed.version
            assert edit["after_updated_at"] == changed.updated_at.isoformat()
            await undo_node(batch, edit["kind"], edit, "entry")
            assert batch.reverted_count == 1
        assert (await db.get(CanvasNode, subtitle)).output == old


def test_subtitle_links_remap_and_drop_missing_groups():
    out = dict(
        spawned_subtitle_edge_id="old-edge", spawned_subtitle_node_id="old-sub", updated_subtitle_group_id="gone"
    )
    remap_derived_links(out, {"old-sub": "sub"}, {"old-edge": "edge"})
    assert out == {"spawned_subtitle_edge_id": "edge", "spawned_subtitle_node_id": "sub"}


def test_media_origin_links_are_rebased_for_cloned_versions():
    out = {"origin_node_id": "parent", "versions": [{"origin_node_id": "parent"}, {"origin_node_id": "other"}]}
    remap_derived_links(out, {"parent": "local"}, {})
    assert out == {"origin_node_id": "local", "versions": [{"origin_node_id": "local"}, {"origin_unavailable": True}]}


def test_version_selection_rejects_ambiguous_numbers_and_stable_ids():
    from app.core.media_versions import unique_version

    base = {"version": 2, "id": "second"}
    assert unique_version({"versions": [base, {"version": 3}]}, 2) == base
    for row in (
        {"version": 2},
        {"version": "2"},
        {"version": "02"},
        {"version": 3, "id": "second"},
        {"version": 3, "id": " second "},
    ):
        assert unique_version({"versions": [base, row]}, 2) is None
    assert unique_version({"versions": [None, False]}, 1) is None


def test_repeated_split_keeps_one_parent_and_the_earliest_known_source():
    from app.core.media_versions import activate_version, split_version_snapshot

    original = {"version": 2, "id": "source", "url": "/a", "origin_node_id": "earliest", "origin_version": 4}
    first, _ = split_version_snapshot("a", original, 2, {})
    second, _ = split_version_snapshot("b", first["versions"][0], 1, {})
    assert (second["origin_node_id"], second["origin_version"]) == ("b", 1)
    assert (second["ancestor_node_id"], second["ancestor_version"]) == ("earliest", 4)
    activate_version(second, {"version": 2, "url": "/other"}, 2, {})
    assert not any(k.startswith(("origin_", "ancestor_")) for k in second)
    activate_version(second, second["versions"][0], 1, {})
    assert (second["origin_node_id"], second["ancestor_node_id"]) == ("b", "earliest")
    assert original["id"] == "source"
