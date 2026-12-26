"""Regression contracts for shared rules and module ownership."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.core.canvas_values import finite_coordinate, sanitize_viewport_rect
from app.core.model_params import is_enabled_param, parse_provider_flag
from app.orchestration.video_plan import resolve_video_plan
from scripts.lumen_architecture import check, check_boundaries


def test_architecture_checks_detect_regressions(tmp_path):
    errors = check_boundaries(
        {
            "app.agents.ops.example": (
                "from . import batch_executor\n"
                "async def dispatch_example(batch):\n"
                "    await batch.db.commit()\n"
                "    await publish_canvas_event()\n"
            ),
            "app.orchestration.helpers": "from . import other",
            "app.orchestration.other": "import app.orchestration.helpers",
        }
    )
    assert any("must not import" in e for e in errors)
    assert any("commit belongs" in e for e in errors)
    assert any("publish_canvas_event belongs" in e for e in errors)
    assert any("Import cycle" in e for e in errors)
    for name in ["backend/app/extra.py", "frontend/src/extra.tsx"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.write_text("\n" * 3001)
    assert len(check(tmp_path)) == 2


def test_provider_compatibility_does_not_change_billing_flags():
    for enabled in ("true", "YES", 1, True, " on "):
        assert is_enabled_param(enabled) and parse_provider_flag(enabled)
    for disabled in ("false", "NONE", 0, False, " off ", ""):
        assert not is_enabled_param(disabled) and not parse_provider_flag(disabled)
    assert parse_provider_flag(None, default=True)
    assert parse_provider_flag("custom") and not is_enabled_param("custom")


def test_viewport_bounds_and_extreme_coordinates():
    rect = {"w": 25000, "height": 20, "x": 1, "y": 2, "cx": 400}
    assert sanitize_viewport_rect(rect) == {"x": -9600, "y": 2, "cx": 400, "cy": 12, "w": 20000, "h": 20}
    huge = 10**400
    for invalid in (True, float("inf"), float("nan"), huge):
        assert sanitize_viewport_rect({**rect, "w": invalid}) is None
    assert finite_coordinate(huge, -1) == -1
    assert sanitize_viewport_rect({**rect, "cx": huge})["cx"] == 10001


@pytest.mark.parametrize(
    "provider, model, resolution, expected, fmt",
    [
        ("volcengine", "seedance-2-6", "480p", "720p", "mov"),
        ("kling", "kling-4.5-preview", "4k", "480p", "mp4"),
        ("minimax", "h3", "1080p", "480p", "mp4"),
        ("dashscope", "wan2.2-s2v", "1080p", "480p", "mp4"),
    ],
)
def test_sandbox_and_cloud_video_plan_match(provider, model, resolution, expected, fmt):
    models = Mock()
    models.resolve_video.return_value = (SimpleNamespace(provider_name=provider), model)
    args = dict(
        models=models,
        model_spec=f"{provider}:{model}",
        node_type="video",
        params={"resolution": resolution, "is_draft": True, "output_format": "mov"},
        vid_prov_pre=provider,
        draft_task_id_param=None,
        ratio="16:9",
    )
    plan = resolve_video_plan(**args, use_sandbox=False)
    assert (plan.resolution, plan.output_format, plan.draft) == (expected, fmt, False)
    assert plan == resolve_video_plan(**args, use_sandbox=True)
    models.resolve_video.side_effect = RuntimeError("unavailable")
    with pytest.raises(RuntimeError, match="unavailable"):
        resolve_video_plan(**args, use_sandbox=False)
    offline = resolve_video_plan(**args, use_sandbox=True)
    assert offline.provider is None
    assert (offline.resolution, offline.output_format, offline.draft) == (expected, fmt, False)


def test_provider_hooks_preserve_resume_contract_and_audit_duration():
    from app.orchestration.provider_call import image_call_options, video_audit_duration, video_call_options

    def legacy(**kwargs):
        pass

    def capable(*, resume_task_id, on_task_created):
        pass

    def positional(resume_task_id, /):
        pass

    for method in (legacy, positional):
        with pytest.raises(ValueError, match="重复生成"):
            video_call_options(method, print, print, print, "existing")
    assert video_call_options(capable, print, print, print, "existing") == {
        "on_progress": print,
        "on_task_created": print,
        "resume_task_id": "existing",
    }
    assert image_call_options(legacy, print, print) == {"on_progress": print, "cancel_check": print}
    assert video_audit_duration({"usage": {"output_video_duration": "1.25"}, "duration": 2}, 3) == 1.25
    assert video_audit_duration({"usage": {"output_video_duration": True}, "duration": "nan"}, 3) == 3
    assert video_audit_duration({"duration": -4}, None) is None


def test_recursive_service_and_rule_boundaries():
    errors = check_boundaries(
        {
            "app.services.nested.video": (
                "from ...api.v1 import teams\n"
                "def late():\n"
                "    from app.api.v1.teams import list_teams\n"
                "    importlib.import_module('app.api.v1.assets')\n"
            ),
            "app.services.team_access": "from app.api.deps import get_cached_folder",
            "app.agents.ops.edge_rules": "from .serializers import normalize_edge_slot",
        }
    )
    assert sum("must not import app.api.v1.teams" in e for e in errors) == 2
    assert any("must not import app.api.v1.assets" in e for e in errors)
    assert any("team_access:1 must not import app.api.deps" in e for e in errors)
    assert any("edge_rules:1 must not import app.agents.ops.serializers" in e for e in errors)
    assert not check_boundaries({"app.services.nested.video": "if TYPE_CHECKING:\n    from ...api.v1 import teams\n"})


def test_package_cycles_and_retired_route_exceptions():
    assert any(
        "Import cycle" in error
        for error in check_boundaries(
            {
                "app.services.rules.__init__": "from . import helper",
                "app.services.rules.helper": "import app.services.rules",
            }
        )
    )
    for module in (
        "app.services.video_breakdown",
        "app.services.audio_clip",
        "app.services.video_clip",
        "app.agents.title_generator",
        "app.storage.auth",
        "app.workers.arq_worker",
        "app.orchestration.jobs",
    ):
        for source in (
            "if enabled:\n    import app.api.v1.canvases",
            "from app import api",
            "from ..api import deps",
            "async def apply():\n    import app.api.v1.canvases",
            "def late():\n    importlib.import_module('..api.deps', __package__)",
            "runs = importlib.import_module('app.api.v1.runs')",
            "deps = importlib.import_module('..api.deps', package=__package__)",
            "deps = importlib.import_module(name='..api.deps', package='app.workers')",
        ):
            assert any("must not import app.api" in e for e in check_boundaries({module: source}))
        assert not check_boundaries({module: "from app.services.canvas_access import has_canvas_access"})


def test_access_and_catalog_ownership():
    errors = check_boundaries(
        {
            "app.services.canvas_access": "from fastapi import HTTPException",
            "app.services.permission_cleanup": "async def write(db):\n    await db.commit()",
            "app.services.run_cancellation": "from app.orchestration.session_runner import run",
            "app.core.model_catalog": "from app.providers import registry",
            "app.agents.model_selection": "from app.agents.ops.serializers import normalize_node_model_spec",
        }
    )
    assert len(errors) == 5
    assert any("commit belongs to caller" in e for e in errors)
    assert not check_boundaries({"app.core.model_catalog": "import re"})


def test_generation_modules_leave_transactions_and_events_to_the_runner():
    errors = check_boundaries(
        {
            "app.orchestration.direct_image": (
                "async def generate(io):\n"
                "    from .direct_runner import _safe_publish\n"
                "    await io.db.commit()\n"
                "    await _safe_publish()\n"
            ),
            "app.orchestration.direct_result": "async def stage(db):\n    await db.rollback()\n    reserve_sync(db)",
            "app.orchestration.direct_inputs": "from app.models.canvas import CanvasNode",
        }
    )
    for method in ("commit", "_safe_publish", "rollback", "reserve_sync"):
        assert any(f"{method} belongs to direct_runner" in e for e in errors)
    assert any("must not import app.orchestration.direct_runner" in e for e in errors)
    assert any("must not import app.models.canvas" in e for e in errors)


def test_session_and_batch_stages_keep_one_transaction_owner():
    errors = check_boundaries(
        {
            "app.orchestration.session_usage": "from sqlalchemy import select",
            "app.orchestration.session_policy": "def choose():\n    from app.core.redis import get_redis",
            "app.orchestration.session_meter": "async def stage(db):\n    await db.rollback()",
            "app.orchestration.session_progress": "async def stage(db):\n    await db.commit()",
            "app.agents.ops.media_clip_plan": "async def plan():\n    from .media_rendering import render_media_jobs",
            "app.agents.ops.media_rendering": "async def render():\n    await publish_canvas_event()",
            "app.agents.ops.revert_graph": "async def undo(db):\n    await db.rollback()",
            "app.agents.ops.revert_settings": "async def undo(db):\n    await db.flush()",
        }
    )
    for target in ("sqlalchemy", "app.core.redis", "app.agents.ops.media_rendering"):
        assert any(f"must not import {target}" in error for error in errors)
    for owner, method in (
        ("session_runner", "commit"),
        ("session_runner", "rollback"),
        ("batch_executor", "publish_canvas_event"),
        ("changeset", "rollback"),
    ):
        assert any(f"{method} belongs to {owner}" in error for error in errors)
    assert not any("revert_settings" in error for error in errors)
