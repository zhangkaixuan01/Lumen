"""Read-only group preview and short-lived approval for manual generation.

A preview never authorizes work. Keep only fingerprints and per-node request
IDs in Redis. SQL remains authoritative for access, membership and receipts.
"""

import json
from collections import defaultdict
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import is_group_node
from app.agents.model_policy import resolve_seed_audio_1_5_task
from app.agents.ops.edge_rules import _is_derived_provenance_edge, normalize_edge_slot
from app.core.media_versions import effective_version
from app.core.pricing import estimate_generation_cost_cny
from app.core.redis import get_redis
from app.core.video_audio import video_audio_params
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.direct_job import DirectJob
from app.models.folder import CanvasFolder
from app.orchestration.generation_rules import sort_incoming_edges_deterministically
from app.orchestration.upstream_text import context_line
from app.orchestration.video_pricing import reference_video_context
from app.schemas.execution import NodeDirectExecuteRequest
from app.services import direct_jobs

STALE = "分组范围、输入或生成设置已变化，请重新核对后执行"


class Preview(BaseModel):
    selected: list[str] | None = Field(default=None, max_length=512)
    confirm: str | None = Field(default=None, max_length=64)


def command(node: CanvasNode) -> dict[str, Any]:
    cfg = node.config or {}
    if cfg.get("params") and not isinstance(cfg["params"], dict):
        raise HTTPException(409, "组内包含无法识别的生成参数，请先核对")
    params = dict(cfg.get("params") or {})
    params.pop("is_uploaded", None)
    params.pop("confirm_overwrite", None)
    prompt = str(cfg.get("prompt") or "").strip()
    model = cfg.get("model") or None
    if node.node_type == "audio":
        task = resolve_seed_audio_1_5_task(model, params)
        # Old studio drafts could specify only the dubbing configuration.
        legacy_dubbing = (
            task == "generate"
            and not (params.get("audio_task_type") or params.get("purpose"))
            and isinstance(params.get("dubbing_config"), dict)
            and params["dubbing_config"]
        )
        if task == "dubbing" or legacy_dubbing:
            prompt = ""
        if task == "separate":
            params["subtitles"] = False
    return {"prompt": prompt, "params": params, "model": model}


def _reason(node: CanvasNode) -> str:
    cfg = node.config or {}
    if is_group_node(node) or cfg.get("locked"):
        return "已锁定或为分组"
    if node.status in {"queued", "generating", "planning"}:
        return "正在执行"
    if effective_version(node.output or {}, node.version) is None:
        return "请先确认当前版本"
    if cfg.get("timeline_spec"):
        return "请在剪辑台导出"
    if not str(cfg.get("prompt") or "").strip() and (
        (cfg.get("params") or {}).get("is_uploaded") or (node.node_type == "text" and (node.output or {}).get("text"))
    ):
        return "仅作参考"
    return ""


def _layers(parents: dict[str, set[str]], blocked: set[str]) -> list[list[str]]:
    remaining = set(parents) - blocked
    finished: set[str] = set()
    waves = []
    while remaining:
        wave = sorted(i for i in remaining if parents[i] <= finished)
        if not wave:
            break
        waves.append(wave)
        finished.update(wave)
        remaining.difference_update(wave)
    return waves


async def snapshot(db: AsyncSession, group: CanvasNode, *, lock: bool = False) -> tuple[dict, dict]:
    if not is_group_node(group) or (group.config or {}).get("locked"):
        raise HTTPException(409, "分组已变更或锁定，请重新检查")
    raw = (group.config or {}).get("member_node_ids") or []
    if not isinstance(raw, list) or any(not isinstance(i, str) or not i for i in raw):
        raise HTTPException(409, STALE)
    ids = sorted(set(raw))
    if len(ids) > 512:
        raise HTTPException(400, "请拆分为不超过 512 项的分组执行")
    cid = group.canvas_id

    async def rows(stmt):
        if lock:
            stmt = stmt.with_for_update()
        return (await db.scalars(stmt.execution_options(populate_existing=True))).all()

    def nodes(keys):
        return select(CanvasNode).where(CanvasNode.canvas_id == cid, CanvasNode.id.in_(keys)).order_by(CanvasNode.id)

    members = {n.id: n for n in await rows(nodes(ids))}
    if set(members) != set(ids):
        raise HTTPException(409, STALE)
    edges = await rows(
        select(CanvasEdge)
        .where(CanvasEdge.canvas_id == cid, CanvasEdge.target_node_id.in_(ids))
        .order_by(CanvasEdge.created_at, CanvasEdge.id)
    )
    sources = {**members, **{n.id: n for n in await rows(nodes({e.source_node_id for e in edges} - set(ids)))}}
    versions = {i: effective_version(n.output or {}, n.version) for i, n in sources.items()}
    links = defaultdict(list)
    derived = set()
    for edge in sort_incoming_edges_deterministically(edges, sources):
        if _is_derived_provenance_edge(edge):
            derived.add(edge.target_node_id)
        else:
            links[edge.target_node_id].append(edge)
    canvas = await db.get(Canvas, cid, populate_existing=True)
    if not canvas:
        raise HTTPException(409, STALE)
    folder = await db.get(CanvasFolder, canvas.folder_id, populate_existing=True) if canvas.folder_id else None
    settings = [
        [(owner.settings or {}).get(key) for key in ("character_cards", "production_bible", "style_cards")]
        for owner in (canvas, folder)
        if owner
    ]
    video_quotes = reference_video_context(
        (edge.target_node_id, src.id, edge.edge_meta, (src.output or {}).get("duration"), src.node_type)
        for edge in edges
        if (src := sources.get(edge.source_node_id)) and src.node_type in ("audio", "video")
    )
    keys = {}
    items = {}
    for i, n in members.items():
        cfg, output = n.config or {}, n.output or {}
        cmd = command(n)
        pricing = dict(cmd["params"])
        if n.node_type == "audio":
            pricing["prompt"] = cmd["prompt"]
        elif n.node_type == "video":
            pricing.update(video_quotes.get(i, {}))
        cost, unpriced = estimate_generation_cost_cny(n.node_type, cmd["model"], pricing)
        if unpriced or not cmd["model"]:
            cost = None
        reason = _reason(n)
        if n.node_type == "video" and not reason:
            try:
                video_audio_params(cmd["model"], pricing)
            except ValueError as exc:
                reason = str(exc)
        inputs = []
        for e in links[i]:
            src = sources.get(e.source_node_id)
            if not src:
                raise HTTPException(409, STALE)
            if e.edge_meta is not None and not isinstance(e.edge_meta, dict):
                raise HTTPException(409, "输入连线信息异常，请先重新检查")
            slot, error = normalize_edge_slot((e.edge_meta or {}).get("slot"))
            if error and not reason:
                reason = "输入槽位无法识别，请重新连接"
            inputs.append(
                {
                    "id": src.id,
                    "title": src.title,
                    "version": versions[src.id],
                    "slot": slot,
                    "available": bool((src.output or {}).get("url") or (src.output or {}).get("text"))
                    and versions[src.id] is not None,
                }
            )
        copy = i in derived or bool(
            output.get("origin_node_id")
            or output.get("source_node_id")
            or cfg.get("source_node_id")
            or output.get("pause_edit")
        )
        items[i] = {
            "id": i,
            "title": n.title,
            "type": n.node_type,
            "version": versions[i],
            "inputs": inputs,
            "copy": copy,
            "reason": reason,
            "cost": cost or None,
            **cmd,
        }
        # Source titles can be model inputs. The target title is also used for smart routing.
        keys[i] = direct_jobs.digest(
            [
                direct_jobs.target_key(n),
                output.get("object_key"),
                versions[i],
                n.title if not cmd["model"] and n.node_type != "text" else None,
                cfg.get("timeline_spec"),
                reason,
                copy,
                cost,
                cmd,
                [(e.source_node_id, e.edge_meta, e.target_handle, e.source_handle) for e in links[i]],
            ]
        )
    input_ids = sorted({e.source_node_id for group_links in links.values() for e in group_links})
    # A parent's receipt authorizes its new output. It does not authorize a
    # renamed input label or a change to the source's role between waves.
    source_labels = direct_jobs.digest(
        [
            (
                i,
                sources[i].node_type,
                sources[i].title,
                bool((sources[i].config or {}).get("locked")),
                versions[i] is not None,
            )
            for i in input_ids
        ]
    )
    source_keys = {
        i: direct_jobs.digest(
            [
                direct_jobs.output_key(sources[i]),
                versions[i],
                (sources[i].output or {}).get("object_key"),
                context_line(sources[i]),
            ]
        )
        for i in input_ids
    }
    return items, {
        "group": group.id,
        "canvas": cid,
        "settings": direct_jobs.digest(settings),
        "keys": keys,
        "sources": source_keys,
        "source_labels": source_labels,
    }


def plan(items: dict, state: dict, selection: list[str] | None) -> dict:
    eligible = {i for i, item in items.items() if not item["reason"]}
    chosen = (
        eligible.intersection(selection) if selection is not None else {i for i in eligible if not items[i]["copy"]}
    )
    parents = {i: {x["id"] for x in items[i]["inputs"]} & chosen for i in chosen}
    blocked = {i for i in chosen if any(x["id"] not in chosen and not x["available"] for x in items[i]["inputs"])}
    waves = _layers(parents, blocked)
    runnable = {i for w in waves for i in w}
    for i in chosen - runnable:
        items[i]["blocked"] = "缺少可复用输入" if i in blocked else "存在循环依赖或前置受阻"
    return {
        "items": list(items.values()),
        "selected": sorted(chosen),
        "waves": waves,
        "parents": {i: sorted(parents[i]) for i in runnable},
        # A blocked choice is not an authorization to run it if an input is repaired.
        "fingerprint": direct_jobs.digest([state, sorted(chosen), waves]),
    }


async def preview(db: AsyncSession, group: CanvasNode, user_id: str, request: Preview) -> dict:
    items, state = await snapshot(db, group)
    result = plan(items, state, request.selected)
    if request.confirm and result["fingerprint"] == request.confirm and result["waves"]:
        token = generate_id("grp")
        requests = {i: generate_id("req") for i in result["parents"]}
        data = {**state, "owner": user_id, "requests": requests, "parents": result["parents"]}
        await get_redis().set("group-plan:" + token, json.dumps(data), ex=7200)
        result.update({"plan_id": token, "requests": requests})
    return result


async def verify(db: AsyncSession, user_id: str, node_id: str, payload: NodeDirectExecuteRequest) -> None:
    saved = await get_redis().get("group-plan:" + str(payload.group_plan_id))
    if not saved:
        raise HTTPException(409, "整组执行计划已失效，请重新核对")
    previous = json.loads(saved)
    requests = previous["requests"]
    if (
        user_id != previous["owner"]
        or not payload.request_id
        or requests.get(node_id) != payload.request_id
        or payload.parent_requests != {p: requests[p] for p in previous["parents"][node_id]}
    ):
        raise HTTPException(409, STALE)
    # Serialize the final comparison with reservations from this group. Never
    # hold these locks across provider calls or polling.
    group = await direct_jobs.locked_node(db, previous["group"])
    if group is None or group.canvas_id != previous["canvas"]:
        raise HTTPException(409, STALE)
    items, current = await snapshot(db, group, lock=True)
    if (
        current["settings"] != previous["settings"]
        or current["source_labels"] != previous.get("source_labels")
        or current["keys"].keys() != previous["keys"].keys()
    ):
        raise HTTPException(409, STALE)
    submitted = {
        job.node_id: job
        for job in await db.scalars(
            select(DirectJob).where(DirectJob.user_id == user_id, DirectJob.request_id.in_(requests.values()))
        )
        if requests.get(job.node_id) == job.request_id
    }
    for nid, key in current["keys"].items():
        if nid not in submitted and key != previous["keys"][nid]:
            raise HTTPException(409, STALE)
    for nid, key in current["sources"].items():
        if key != previous["sources"].get(nid) and nid not in submitted:
            raise HTTPException(409, STALE)
    if any(items[node_id][k] != getattr(payload, k) for k in ("prompt", "model", "params")):
        raise HTTPException(409, STALE)
    # direct_jobs.reserve checks successful parent receipts against the live
    # output under the same transaction before persisting the new job.
