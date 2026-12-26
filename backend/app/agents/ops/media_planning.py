"""Read, simulate, release clean transactions, then render outside of the final write phase."""

from __future__ import annotations

import asyncio
from typing import Any

from app.agents.deps import AgentDeps
from app.agents.ops.batch_rules import (
    _cleanup_uploaded_keys,
)
from app.agents.ops.media_canvas_plan import plan_delete, plan_group, plan_links, plan_node, plan_prompt
from app.agents.ops.media_clip_plan import plan_audio, plan_breakdown, plan_image, plan_video
from app.agents.ops.media_graph import load_plan
from app.agents.ops.media_rendering import render_media_jobs
from app.agents.ops.media_timeline_plan import plan_rough_cut, plan_timeline
from app.core.database import release_readonly_tx

_PLANNERS = {
    **dict.fromkeys(("create_node", "duplicate_node", "split_version", "set_active_version", "update_node"), plan_node),
    **dict.fromkeys(("group", "update_group", "ungroup"), plan_group),
    "delete_nodes": plan_delete,
    **dict.fromkeys(("move_nodes", "connect", "disconnect"), plan_links),
    **dict.fromkeys(("image_studio_prompt", "multi_angle", "relight", "erase", "cutout"), plan_prompt),
    **dict.fromkeys(("video_clip", "extract_video_frame", "extend_video"), plan_video),
    "audio_clip": plan_audio,
    "image_process": plan_image,
    "video_breakdown": plan_breakdown,
    "export_rough_cut": plan_rough_cut,
    "edit_timeline": plan_timeline,
}


async def prepare_media(
    deps: AgentDeps, ops: list[dict[str, Any]], remote_urls: dict[str, bool]
) -> tuple[dict[int, dict[str, Any]], list[str]]:
    try:
        plan = await load_plan(deps, remote_urls)
        if plan is None:
            return {}, []
        for idx, op in enumerate(ops):
            if not isinstance(op, dict):
                continue
            name = str(op.get("op") or op.get("type") or "").strip().lower()
            planner = _PLANNERS.get(name)
            if planner is not None:
                await planner(plan, idx, op, name)
    finally:
        await release_readonly_tx(deps.db)
    if not plan.jobs:
        return plan.results, []
    uploaded: list[str] = []
    try:
        return await render_media_jobs(deps, plan.jobs, plan.results, uploaded)
    except BaseException:
        # Until rendering returns, the batch executor has no receipt to clean.
        try:
            await asyncio.shield(asyncio.wait_for(_cleanup_uploaded_keys(deps, uploaded), timeout=5.0))
        except BaseException:
            pass
        raise
