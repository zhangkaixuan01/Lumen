"""The browser consumes the same redacted examples in canvasStream.test.ts."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events import CanvasEvent
from app.orchestration import direct_runner
from app.orchestration.derived_outputs import DerivedChanges
from app.orchestration.direct_result import StagedOutput

EXAMPLES = json.loads((Path(__file__).parent / "fixtures" / "canvas_events.json").read_text(encoding="utf-8"))


def wire(event: CanvasEvent) -> dict:
    return event.model_dump(mode="json", exclude_none=True, exclude={"timestamp"})


@pytest.mark.parametrize("example", EXAMPLES.values(), ids=EXAMPLES.keys())
def test_canvas_event_wire_format(example):
    assert wire(CanvasEvent.model_validate(example)) == example


@pytest.mark.asyncio
async def test_direct_result_matches_browser_example(monkeypatch):
    publish = AsyncMock(return_value=True)
    monkeypatch.setattr(direct_runner, "_safe_publish", publish)
    staged = StagedOutput(
        node=Mock(),
        output={"url": "scene.mp4", "active_version": 6, "active_version_id": "v6"},
        changes=DerivedChanges(),
        version=6,
        prompt="scene",
        summary="video",
        title="样片",
        cover_url=None,
        canvas_cards=None,
        folder_cards=None,
    )
    assert await direct_runner._publish_result(
        db=AsyncMock(spec=AsyncSession),
        staged=staged,
        canvas_id="c",
        node_id="n",
        run_id="r",
        execution_mode="agent",
        graceful_landing_active=True,
    )
    publish.assert_awaited_once()
    canvas_id, event = publish.await_args.args
    assert canvas_id == "c"
    assert wire(event) == EXAMPLES["landed"]


def test_derived_edge_snapshots_are_private_to_worker():
    from app.models.canvas import CanvasEdge

    def edge(eid):
        return CanvasEdge(id=eid, canvas_id="c", source_node_id="src", target_node_id=eid, edge_meta={"derived": True})

    staged = StagedOutput(
        node=Mock(),
        output={"url": "scene.mp4"},
        version=1,
        prompt="",
        summary="",
        title="",
        cover_url=None,
        canvas_cards=None,
        folder_cards=None,
        changes=DerivedChanges(
            spawned_sub_edge=edge("sub"),
            spawned_layer_edges=[edge("layer")],
            spawned_audio_derived_edges=[edge("audio")],
        ),
    )
    snapshots = staged.for_caller(include_edges=True)["_derived_edges"]
    assert set(snapshots) == {"sub", "layer", "audio"}
    assert all(key == value["target_node_id"] and value["source_node_id"] == "src" for key, value in snapshots.items())
    assert staged.output == staged.for_caller() == {"url": "scene.mp4"}
