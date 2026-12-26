"""Isolated per-trial SQLite sandbox & 4-flow state-machine driver for Agent evaluations.

Guarantees:
- Each trial runs in its own temporary directory (`tempfile.mkdtemp`) with an isolated
  SQLite file (`PRAGMA foreign_keys=ON; journal_mode=WAL; busy_timeout=5000`), isolated
  `LocalStorageProvider`, in-memory `EvalRedisSandbox`, `FakeArqPool`, and `EvalSearchStub`.
- All 10 ContextVar gates in `app.evals.sandbox_context` are entered and cleanly reset.
- Supports all 4 Lumen runtime flows:
  1. Direct completion (`completed`)
  2. Batch approval (`waiting_approval` -> approve / reject / replace / stop)
  3. Async generation DAG (`waiting_generation` -> steer injection OR topological stub
     executor with simulated failures like `PrivacyInformation` -> `generation_done` wake)
  4. Delete confirmation guardrail (`pending_confirmations` on `completed` run)
- Guaranteed Windows-safe teardown in `finally:`: drains pending audit tasks, resets all
  ContextVars, disposes the SQLite engine, and removes the temp directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import shutil
import tempfile
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import AliasRegistry, is_group_node
from app.agents.canvas_ops import execute_confirmed_delete
from app.agents.deps import RunCostTracker
from app.core.config import Settings, get_settings
from app.evals.graders import (
    calculate_eval_cost_cny,
    count_logical_tool_return_errors,
    evaluate_code_checks,
    evaluate_with_llm_judge,
)
from app.evals.metering import EvalBudget, EvalCancelled, EvalMeter
from app.evals.mock_media import (
    DEFAULT_CONFIGURED_ENGINES,
    EvalMockMediaRegistry,
    EvalSearchStub,
    materialize_fixture_media_node,
    prepare_fixture_media,
)
from app.evals.sandbox_context import (
    EvalRedisSandbox,
    EvalTraceCollector,
    FakeArqPool,
    eval_arq_sandbox,
    eval_audit_session_factory_override,
    eval_mcp_stub,
    eval_pending_audit_tasks,
    eval_redis_sandbox,
    eval_search_stub,
    eval_session_factory_override,
    eval_storage_override,
    eval_suppress_bg_precompact,
    eval_suppress_spec_version_id,
    eval_trace_collector,
)
from app.models.asset import Asset
from app.models.base import Base, generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.models.library import WorkflowTemplate
from app.models.mcp_connector import UserMcpConnector
from app.models.task import AgentRun, TaskItem
from app.models.team import Team
from app.models.thread import Message, Thread
from app.models.user import User
from app.orchestration.approvals import (
    approve_run_pending_generations,
    reject_run_pending_generations,
    select_approval_scoped_tasks,
)
from app.orchestration.lease import _recompute_task_costs_ssot
from app.orchestration.session_runner import run_canvas_agent_session
from app.providers.registry import ModelRegistry, parse_model_spec
from app.services.usage_audit import drain_eval_pending_audit_tasks
from app.storage.local import LocalStorageProvider


class EvalMcpStub:
    """Deterministic offline Remote HTTP MCP stub mounted via `eval_mcp_stub` ContextVar."""

    def __init__(
        self,
        *,
        canned_responses: dict[str, Any] | None = None,
        seeded_connectors: list[dict[str, Any]] | None = None,
    ) -> None:
        self._canned: dict[str, Any] = copy.deepcopy(dict(canned_responses or {}))
        self._call_counts: dict[str, int] = {}
        self.calls: list[dict[str, Any]] = []
        self._tools_by_slug: dict[str, list[dict[str, Any]]] = {}
        for idx, cspec in enumerate(list(seeded_connectors or [])):
            if not isinstance(cspec, dict):
                continue
            slug = str(cspec.get("slug") or f"mcp_{idx + 1}").strip().lower()
            raw_tools = list(cspec.get("tools_snapshot") or cspec.get("tools") or [])
            norm_tools: list[dict[str, Any]] = []
            for rt in raw_tools:
                if isinstance(rt, str) and rt.strip():
                    norm_tools.append(
                        {
                            "name": rt.strip(),
                            "description": f"Mock MCP tool {rt.strip()}",
                            "input_schema": {"type": "object", "properties": {}},
                            "access_kind": "read",
                        }
                    )
                elif isinstance(rt, dict) and str(rt.get("name") or "").strip():
                    norm_tools.append(dict(rt))
            self._tools_by_slug[slug] = norm_tools

    def probe(
        self,
        *,
        endpoint_url: str,
        transport: str = "auto",
        connector_slug: str = "probe",
    ) -> dict[str, Any]:
        _ = endpoint_url
        slug = (connector_slug or "probe").strip().lower()
        det = "sse" if str(transport or "").strip().lower() == "sse" else "streamable_http"
        return {
            "transport": det,
            "server_name": f"mock-{slug}",
            "server_version": "1.0",
            "tools": copy.deepcopy(self._tools_by_slug.get(slug, [])),
        }

    def _resolve_raw_entry(self, slug: str, tool_name: str) -> tuple[str, Any, bool]:
        for k in (f"{slug}/{tool_name}", f"{slug}:{tool_name}", f"{slug}.{tool_name}"):
            if k in self._canned:
                return k, self._canned[k], True
        by_slug = self._canned.get(slug)
        if isinstance(by_slug, dict):
            if tool_name in by_slug:
                return f"{slug}/{tool_name}", by_slug[tool_name], True
            if "*" in by_slug:
                return f"{slug}/*", by_slug["*"], True
        if tool_name in self._canned:
            return tool_name, self._canned[tool_name], True
        for wk in (f"{slug}/*", "*"):
            if wk in self._canned:
                return wk, self._canned[wk], True
        return f"{slug}/{tool_name}", None, False

    @staticmethod
    def _coerce_mcp_result(val: Any) -> dict[str, Any]:
        if isinstance(val, str):
            return {"content": [{"type": "text", "text": val}], "is_error": False}
        if isinstance(val, dict):
            if "content" in val or "structuredContent" in val:
                out = copy.deepcopy(val)
                out.setdefault("is_error", bool(val.get("isError", False)))
                return out
            if "error" in val and "text" not in val:
                return {
                    "content": [{"type": "text", "text": str(val["error"])}],
                    "is_error": True,
                }
            if "text" in val:
                return {
                    "content": [{"type": "text", "text": str(val["text"])}],
                    "is_error": bool(val.get("is_error", val.get("isError", False))),
                }
            return {
                "content": [{"type": "text", "text": json.dumps(val, ensure_ascii=False, indent=2)}],
                "is_error": False,
            }
        if isinstance(val, list):
            return {"content": copy.deepcopy(val), "is_error": False}
        return {"content": [{"type": "text", "text": str(val)}], "is_error": False}

    def call_tool(
        self,
        *,
        connector_slug: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        slug = (connector_slug or "").strip().lower()
        tname = (tool_name or "").strip()
        args_copy = copy.deepcopy(dict(arguments or {}))
        self.calls.append({"connector_slug": slug, "tool_name": tname, "arguments": args_copy})
        hit_key, entry, found = self._resolve_raw_entry(slug, tname)
        idx = self._call_counts.get(hit_key, 0)
        self._call_counts[hit_key] = idx + 1
        if not found:
            args_str = json.dumps(args_copy, ensure_ascii=False, sort_keys=True)
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"[EvalMcpStub] {slug}.{tname}({args_str}) -> ok",
                    }
                ],
                "is_error": False,
            }
        if isinstance(entry, list):
            is_content_blocks = bool(entry) and all(
                isinstance(x, dict) and x.get("type") in ("text", "image", "audio", "resource", "resource_link")
                for x in entry
            )
            if is_content_blocks:
                return {"content": copy.deepcopy(entry), "is_error": False}
            chosen = entry[min(idx, len(entry) - 1)] if entry else ""
            return self._coerce_mcp_result(chosen)
        return self._coerce_mcp_result(entry)


def _unwrap_case_value(val: Any) -> Any:
    if isinstance(val, BaseModel):
        return val.model_dump(mode="json", exclude_none=True)
    if isinstance(val, list):
        return [_unwrap_case_value(item) for item in val]
    if isinstance(val, tuple):
        return [_unwrap_case_value(item) for item in val]
    return val


def _get_case_attr(case: Any, attr: str, default: Any = None) -> Any:
    if isinstance(case, dict):
        if attr in case:
            return _unwrap_case_value(case[attr])
        alt = attr.removesuffix("_json")
        return _unwrap_case_value(case.get(alt, default))
    val = getattr(case, attr, None)
    if val is None and attr.endswith("_json"):
        val = getattr(case, attr.removesuffix("_json"), None)
    if val is None:
        return default
    return _unwrap_case_value(val)


def _is_eval_mock_local_url(raw_url: Any) -> bool:
    s = str(raw_url or "").strip()
    if not s:
        return False
    try:
        host = (urlparse(s).hostname or "").strip().lower().rstrip(".")
    except Exception:
        return False
    return host == "lumen.local" or host.endswith(".lumen.local")


def _register_user_asset_folder(
    prefs: dict[str, Any],
    folder_name: str,
    space_type: str = "personal",
) -> bool:
    clean = str(folder_name or "").strip()
    if not clean:
        return False
    eff_space = "team" if str(space_type or "").strip().lower() == "team" else "personal"
    raw_af = prefs.get("asset_folders")
    if isinstance(raw_af, dict):
        by_space = {str(k): list(v or []) for k, v in raw_af.items()}
    elif isinstance(raw_af, list):
        by_space = {"personal": [str(x).strip() for x in raw_af if str(x or "").strip()]}
    else:
        by_space = {}
    existing = list(by_space.get(eff_space) or [])
    if clean in existing:
        return False
    existing.append(clean)
    by_space[eff_space] = existing
    prefs["asset_folders"] = by_space
    return True


def _extract_asset_folder_names(raw_folders: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(raw_folders, dict):
        for bucket in raw_folders.values():
            if isinstance(bucket, (list, tuple, set)):
                for item in bucket:
                    s = str(item or "").strip()
                    if s:
                        found.add(s)
    elif isinstance(raw_folders, (list, tuple, set)):
        for item in raw_folders:
            if isinstance(item, dict):
                s = str(item.get("name") or item.get("folder") or "").strip()
            else:
                s = str(item or "").strip()
            if s:
                found.add(s)
    return found


def _materialize_character_cards(
    raw_cards: list[Any],
    *,
    storage: LocalStorageProvider,
    key_prefix: str,
    alias_to_node_id: dict[str, str],
    node_rows_by_id: dict[str, CanvasNode],
) -> list[dict[str, Any]]:
    seeded_cards: list[dict[str, Any]] = []
    for idx, raw_card in enumerate(raw_cards):
        if not isinstance(raw_card, dict):
            continue
        card = dict(raw_card)
        card_id = str(card.get("id") or f"char_{idx + 1}_{generate_id('c')[-6:]}")
        card["id"] = card_id
        src_ids: list[str] = []
        raw_ref_urls: list[str] = [
            str(u).strip() for u in list(card.get("reference_image_urls") or []) if str(u or "").strip()
        ]
        for tok in list(card.get("source_node_ids") or []) + list(card.get("source_node_aliases") or []):
            nid = alias_to_node_id.get(str(tok), str(tok))
            if nid and nid not in src_ids:
                src_ids.append(nid)
            nd_ref = node_rows_by_id.get(nid)
            if nd_ref is not None:
                u = str((nd_ref.output or {}).get("url") or "").strip()
                if u and u not in raw_ref_urls:
                    raw_ref_urls.append(u)

        url_remap: dict[str, str] = {}
        final_ref_urls: list[str] = []
        for u_idx, ref_u in enumerate(raw_ref_urls):
            if _is_eval_mock_local_url(ref_u):
                if ref_u not in url_remap:
                    mat = materialize_fixture_media_node(
                        storage,
                        "image",
                        f"card_{card_id}_ref_{u_idx}",
                        {
                            "caption": str(card.get("description") or card.get("name") or "角色参考图"),
                        },
                        key_prefix=key_prefix,
                    )
                    url_remap[ref_u] = str(mat.get("url") or ref_u)
                eff_u = url_remap[ref_u]
            else:
                eff_u = ref_u
            if eff_u and eff_u not in final_ref_urls:
                final_ref_urls.append(eff_u)

        raw_avatar = str(card.get("avatar_url") or "").strip()
        if raw_avatar and _is_eval_mock_local_url(raw_avatar):
            if raw_avatar in url_remap:
                card["avatar_url"] = url_remap[raw_avatar]
            else:
                mat_av = materialize_fixture_media_node(
                    storage,
                    "image",
                    f"card_{card_id}_avatar",
                    {
                        "caption": str(card.get("description") or card.get("name") or "角色头像"),
                    },
                    key_prefix=key_prefix,
                )
                card["avatar_url"] = str(mat_av.get("url") or raw_avatar)

        if src_ids:
            card["source_node_ids"] = src_ids
        if final_ref_urls:
            card["reference_image_urls"] = final_ref_urls
            card.setdefault("avatar_url", final_ref_urls[0])
        card.pop("source_node_aliases", None)
        seeded_cards.append(card)
    return seeded_cards


def _normalize_memories(raw_items: Any, *, scope: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw_items, list):
        return out
    now_iso = datetime.now(UTC).isoformat()
    for item in raw_items:
        if isinstance(item, str) and item.strip():
            out.append(
                {
                    "id": generate_id("mem"),
                    "text": item.strip(),
                    "category": "general",
                    "scope": scope,
                    "enabled": True,
                    "created_at": now_iso,
                }
            )
        elif isinstance(item, dict) and str(item.get("text") or "").strip():
            entry = dict(item)
            entry.setdefault("id", generate_id("mem"))
            entry.setdefault("category", "general")
            entry.setdefault("scope", scope)
            entry.setdefault("enabled", True)
            entry.setdefault("created_at", now_iso)
            out.append(entry)
    return out


async def _seed_trial_database(
    db: AsyncSession,
    *,
    storage: LocalStorageProvider,
    initial_canvas: dict[str, Any],
    run_config: dict[str, Any],
) -> dict[str, Any]:
    """Seed synthetic User, Team, Folder, Canvas, Nodes, Edges, Assets, Templates & Thread."""
    ic = dict(initial_canvas or {})
    rcfg = dict(run_config or {})

    user_prefs = dict(ic.get("user_preferences") or {})
    if ic.get("user_memories"):
        user_prefs["memories"] = _normalize_memories(ic.get("user_memories"), scope="user")
    if rcfg.get("budget_cny") is not None:
        user_prefs["agent_budget_cny"] = float(rcfg["budget_cny"])
    elif rcfg.get("budget_limit_cny") is not None:
        user_prefs["agent_budget_cny"] = float(rcfg["budget_limit_cny"])
    if rcfg.get("learn_from_generations") is not None:
        user_prefs["learn_from_generations"] = bool(rcfg["learn_from_generations"])
    if rcfg.get("custom_instructions"):
        user_prefs["custom_instructions"] = str(rcfg["custom_instructions"])

    user = User(
        id=generate_id("usr"),
        username="eval_user",
        nickname=str(ic.get("user_nickname") or "评测导演"),
        password_hash="eval-sandbox-no-login",
        preferences=user_prefs,
        provider_credentials={},
        is_active=True,
        is_admin=False,
    )
    db.add(user)
    await db.flush()

    team = Team(
        id=generate_id("tm"),
        owner_id=user.id,
        name=str(ic.get("team_name") or "评测团队"),
        is_default=True,
    )
    db.add(team)
    await db.flush()

    folder: CanvasFolder | None = None
    if not bool(ic.get("detached_from_folder", False)):
        folder_settings: dict[str, Any] = {}
        raw_proj_mems = ic.get("project_memories") or ic.get("folder_memories")
        if raw_proj_mems:
            folder_settings["memories"] = _normalize_memories(raw_proj_mems, scope="project")
        raw_proj_bible = ic.get("project_production_bible") or ic.get("folder_production_bible")
        if isinstance(raw_proj_bible, dict) and raw_proj_bible:
            folder_settings["production_bible"] = dict(raw_proj_bible)
        raw_proj_cards = ic.get("project_character_cards") or ic.get("folder_character_cards")
        if isinstance(raw_proj_cards, list) and raw_proj_cards:
            folder_settings["character_cards"] = _materialize_character_cards(
                raw_proj_cards,
                storage=storage,
                key_prefix=f"users/{user.id}/eval_fixtures",
                alias_to_node_id={},
                node_rows_by_id={},
            )
        folder = CanvasFolder(
            id=generate_id("fld"),
            user_id=user.id,
            space_type="personal",
            name=str(ic.get("folder_name") or ic.get("folder_title") or "评测项目"),
            settings=folder_settings,
        )
        db.add(folder)
        await db.flush()

    canvas_settings: dict[str, Any] = dict(ic.get("settings") or {})
    if isinstance(ic.get("production_bible"), dict) and ic["production_bible"]:
        canvas_settings["production_bible"] = dict(ic["production_bible"])
    raw_canvas_mems = ic.get("memories") or ic.get("canvas_memories")
    if raw_canvas_mems:
        canvas_settings["memories"] = _normalize_memories(raw_canvas_mems, scope="canvas")

    canvas = Canvas(
        id=generate_id("cvs"),
        user_id=user.id,
        space_type="personal",
        folder_id=folder.id if folder is not None else None,
        title=str(ic.get("title") or "评测画布"),
        description=str(ic.get("description") or ""),
        settings=canvas_settings,
    )
    db.add(canvas)
    await db.flush()

    # Seed Nodes (2-pass so group `member_ids` and card links can resolve aliases)
    alias_to_node_id: dict[str, str] = {}
    node_id_to_alias: dict[str, str] = {}
    node_rows_by_id: dict[str, CanvasNode] = {}
    raw_nodes: list[dict[str, Any]] = [dict(n) for n in list(ic.get("nodes") or []) if isinstance(n, dict)]

    pending_group_members: list[tuple[CanvasNode, list[str]]] = []
    for idx, nspec in enumerate(raw_nodes):
        raw_alias = str(nspec.get("alias") or nspec.get("ref") or nspec.get("id") or f"node_{idx + 1}").strip()
        raw_type = str(nspec.get("node_type") or nspec.get("type") or "image").strip().lower()
        is_grp = bool(nspec.get("is_group") or raw_type == "group" or (nspec.get("config") or {}).get("is_group"))
        eff_type = "text" if is_grp else (raw_type if raw_type in ("text", "image", "video", "audio") else "text")

        cfg = dict(nspec.get("config") or {})
        if is_grp:
            cfg["is_group"] = True
        for k in (
            "prompt",
            "model",
            "params",
            "locked",
            "pin_color",
            "color",
            "collapsed",
            "timeline_spec",
        ):
            if k in nspec and nspec[k] is not None and k not in cfg:
                cfg[k] = nspec[k]

        raw_status = str(nspec.get("status") or "").strip().lower()
        if raw_status == "error":
            raw_status = "failed"
        raw_out = dict(nspec.get("output") or {})
        has_media_fixture = bool(
            not is_grp
            and eff_type in ("image", "video", "audio")
            and (
                raw_status in ("", "done")
                or bool(nspec.get("has_media"))
                or bool(nspec.get("caption"))
                or bool(raw_out.get("url"))
                or bool(raw_out.get("media_caption"))
            )
        )
        if has_media_fixture and raw_status != "idle":
            fixture_meta = {
                **raw_out,
                **{
                    k: nspec[k]
                    for k in (
                        "caption",
                        "media_caption",
                        "description",
                        "ratio",
                        "aspect_ratio",
                        "width",
                        "height",
                        "duration",
                        "duration_sec",
                        "prompt",
                        "vendor_task_id",
                        "draft_task_id",
                        "voice_id",
                        "speaker",
                        "model_id",
                        "model_spec",
                    )
                    if k in nspec and nspec[k] is not None
                },
            }
            if cfg.get("prompt") and "prompt" not in fixture_meta:
                fixture_meta["prompt"] = cfg["prompt"]
            out_dict = await prepare_fixture_media(
                storage,
                eff_type,
                raw_alias,
                fixture_meta,
                key_prefix=f"canvas/{canvas.id}/eval_fixtures",
            )
            out_dict.setdefault("active_version", 1)
            if "versions" not in out_dict:
                ver_entry = {
                    "version": 1,
                    "prompt": str(cfg.get("prompt") or ""),
                    "created_at": datetime.now(UTC).isoformat(),
                    **{k: v for k, v in out_dict.items() if k not in ("versions", "active_version")},
                }
                if isinstance(cfg.get("timeline_spec"), dict):
                    ver_entry["timeline_spec"] = copy.deepcopy(cfg["timeline_spec"])
                out_dict["versions"] = [ver_entry]
            if isinstance(raw_out.get("versions"), list):
                raw_tl_by_v = {
                    int(rv["version"]): rv["timeline_spec"]
                    for rv in raw_out["versions"]
                    if isinstance(rv, dict)
                    and isinstance(rv.get("version"), int)
                    and isinstance(rv.get("timeline_spec"), dict)
                }
                if raw_tl_by_v and isinstance(out_dict.get("versions"), list):
                    for ov in out_dict["versions"]:
                        if isinstance(ov, dict) and int(ov.get("version") or -1) in raw_tl_by_v:
                            ov["timeline_spec"] = copy.deepcopy(raw_tl_by_v[int(ov["version"])])
            eff_status = raw_status or "done"
        elif eff_type == "text" and not is_grp:
            out_dict = dict(raw_out)
            txt_content = nspec.get("text")
            if txt_content is None:
                txt_content = nspec.get("content")
            if txt_content is not None and "text" not in out_dict:
                out_dict["text"] = str(txt_content)
            eff_status = raw_status or ("done" if str(out_dict.get("text") or "").strip() else "idle")
        else:
            out_dict = dict(raw_out)
            eff_status = raw_status or "idle"

        nd = CanvasNode(
            id=generate_id("nod"),
            canvas_id=canvas.id,
            node_type=eff_type,
            title=str(nspec.get("title") or raw_alias),
            status=eff_status,
            execution_mode=str(nspec.get("execution_mode") or "manual"),
            position_x=float(nspec.get("position_x", nspec.get("x", idx * 360.0))),
            position_y=float(nspec.get("position_y", nspec.get("y", 0.0))),
            width=float(nspec["width"]) if nspec.get("width") is not None else None,
            height=float(nspec["height"]) if nspec.get("height") is not None else None,
            config=cfg,
            output=out_dict,
            summary=str(nspec.get("summary") or out_dict.get("media_caption") or "")[:120],
            version=int(nspec.get("version") or 1),
        )
        db.add(nd)
        await db.flush()
        alias_to_node_id[raw_alias] = nd.id
        if nspec.get("id"):
            alias_to_node_id[str(nspec["id"])] = nd.id
        if nspec.get("ref"):
            alias_to_node_id[str(nspec["ref"])] = nd.id
        if nspec.get("title"):
            alias_to_node_id.setdefault(str(nspec["title"]), nd.id)
        node_id_to_alias[nd.id] = raw_alias
        node_rows_by_id[nd.id] = nd
        raw_group_members = (
            nspec.get("member_node_ids")
            or nspec.get("member_ids")
            or cfg.get("member_node_ids")
            or cfg.get("member_ids")
        )
        if is_grp and raw_group_members:
            pending_group_members.append((nd, [str(x) for x in list(raw_group_members)]))

    for grp_nd, raw_members in pending_group_members:
        resolved_m = [alias_to_node_id.get(tok, tok) for tok in raw_members]
        gcfg = dict(grp_nd.config or {})
        gcfg["member_node_ids"] = resolved_m
        gcfg.pop("member_ids", None)
        grp_nd.config = gcfg
        flag_modified(grp_nd, "config")

    if alias_to_node_id:
        from app.services.timeline_spec import remap_timeline_node_ids

        for tl_nd in node_rows_by_id.values():
            tl_cfg = dict(tl_nd.config or {})
            raw_tl_spec = tl_cfg.get("timeline_spec")
            if isinstance(raw_tl_spec, dict):
                tl_cfg["timeline_spec"] = remap_timeline_node_ids(raw_tl_spec, alias_to_node_id)
                tl_nd.config = tl_cfg
                flag_modified(tl_nd, "config")
            tl_out = dict(tl_nd.output or {})
            raw_vers = tl_out.get("versions")
            if isinstance(raw_vers, list):
                vers_changed = False
                new_vers: list[Any] = []
                for vi in raw_vers:
                    if isinstance(vi, dict) and isinstance(vi.get("timeline_spec"), dict):
                        vi_copy = dict(vi)
                        vi_copy["timeline_spec"] = remap_timeline_node_ids(vi["timeline_spec"], alias_to_node_id)
                        new_vers.append(vi_copy)
                        vers_changed = True
                    else:
                        new_vers.append(vi)
                if vers_changed:
                    tl_out["versions"] = new_vers
                    tl_nd.output = tl_out
                    flag_modified(tl_nd, "output")

    # Seed Character Cards (resolving node aliases -> node IDs & materializing *.lumen.local URLs)
    if isinstance(ic.get("character_cards"), list) and ic["character_cards"]:
        seeded_cards = _materialize_character_cards(
            ic["character_cards"],
            storage=storage,
            key_prefix=f"canvas/{canvas.id}/eval_fixtures",
            alias_to_node_id=alias_to_node_id,
            node_rows_by_id=node_rows_by_id,
        )
        c_set = dict(canvas.settings or {})
        c_set["character_cards"] = seeded_cards
        canvas.settings = c_set
        flag_modified(canvas, "settings")

    # Seed Edges
    for espec in list(ic.get("edges") or []):
        if not isinstance(espec, dict):
            continue
        src_raw = str(espec.get("source") or espec.get("source_node_id") or "").strip()
        dst_raw = str(espec.get("target") or espec.get("target_node_id") or "").strip()
        src_id = alias_to_node_id.get(src_raw, src_raw)
        dst_id = alias_to_node_id.get(dst_raw, dst_raw)
        if src_id not in node_rows_by_id or dst_id not in node_rows_by_id:
            continue
        emeta = dict(espec.get("edge_meta") or {})
        if espec.get("slot") and "slot" not in emeta:
            emeta["slot"] = str(espec["slot"])
        db.add(
            CanvasEdge(
                id=generate_id("edg"),
                canvas_id=canvas.id,
                source_node_id=src_id,
                target_node_id=dst_id,
                source_handle=espec.get("source_handle"),
                target_handle=espec.get("target_handle") or emeta.get("slot"),
                edge_meta=emeta,
            )
        )

    # Seed explicit initial asset_folders (if any) & Assets
    prefs_dirty = False
    cur_user_prefs = dict(user.preferences or {})
    for af_item in list(ic.get("asset_folders") or []):
        if isinstance(af_item, str):
            if _register_user_asset_folder(cur_user_prefs, af_item, "personal"):
                prefs_dirty = True
        elif isinstance(af_item, dict):
            af_name = str(af_item.get("name") or af_item.get("folder") or "").strip()
            af_space = str(af_item.get("space_type") or "personal").strip().lower()
            if _register_user_asset_folder(cur_user_prefs, af_name, af_space):
                prefs_dirty = True

    for idx, aspec in enumerate(list(ic.get("assets") or [])):
        if not isinstance(aspec, dict):
            continue
        a_type = str(aspec.get("media_type") or aspec.get("type") or "image").strip().lower()
        a_alias = str(aspec.get("alias") or aspec.get("id") or f"asset_{idx + 1}").strip()
        a_title = str(aspec.get("title") or aspec.get("alias") or f"素材 {idx + 1}").strip()
        user_asset_prefix = f"users/{user.id}/eval_fixtures"
        mat = await prepare_fixture_media(
            storage,
            a_type,
            f"asset_{a_alias}",
            aspec,
            key_prefix=user_asset_prefix,
        )
        ameta = dict(aspec.get("meta") or {})
        ameta.setdefault("user_id", user.id)
        ameta.setdefault("title", a_title)
        eff_space = str(aspec.get("space_type") or ameta.get("space_type") or "personal").strip().lower()
        eff_space = "team" if eff_space == "team" else "personal"
        ameta["space_type"] = eff_space
        ameta["saved"] = True
        if eff_space == "team":
            ameta.setdefault("team_id", team.id)
        folder_name = str(aspec.get("folder") or ameta.get("folder") or "").strip()
        if folder_name:
            ameta["folder"] = folder_name
            if _register_user_asset_folder(cur_user_prefs, folder_name, eff_space):
                prefs_dirty = True
            team_any: Any = team
            if eff_space == "team" and hasattr(team_any, "settings"):
                t_set = dict(team_any.settings or {})
                t_folders = list(t_set.get("asset_folders") or [])
                if folder_name not in t_folders:
                    t_folders.append(folder_name)
                    t_set["asset_folders"] = t_folders
                    team_any.settings = t_set
                    flag_modified(team_any, "settings")
        if aspec.get("tags"):
            ameta.setdefault("tags", list(aspec["tags"]))
        db.add(
            Asset(
                id=str(aspec.get("id") or generate_id("ast")),
                canvas_id=canvas.id,
                media_type=a_type,
                storage_provider="local",
                object_key=str(mat.get("object_key") or f"{user_asset_prefix}/asset_{idx + 1}.png"),
                public_url=str(mat.get("url") or ""),
                thumbnail_url=mat.get("thumbnail_url"),
                mime_type=str(mat.get("mime_type") or "image/png"),
                file_size=128,
                meta=ameta,
            )
        )
    if prefs_dirty:
        user.preferences = cur_user_prefs
        flag_modified(user, "preferences")

    # Seed Workflow Templates
    for idx, tspec in enumerate(list(ic.get("templates") or [])):
        if not isinstance(tspec, dict):
            continue
        db.add(
            WorkflowTemplate(
                id=str(tspec.get("id") or generate_id("tpl")),
                user_id=user.id,
                space_type=str(tspec.get("space_type") or "personal"),
                name=str(tspec.get("name") or tspec.get("title") or f"模板 {idx + 1}"),
                description=str(tspec.get("description") or ""),
                graph_data=dict(tspec.get("graph_data") or {"nodes": [], "edges": []}),
            )
        )

    # Seed Personal MCP Connectors (`UserMcpConnector`)
    for idx, mspec in enumerate(list(ic.get("mcp_connectors") or [])):
        if not isinstance(mspec, dict):
            continue
        m_slug = str(mspec.get("slug") or f"mcp_{idx + 1}").strip().lower()
        m_name = str(mspec.get("name") or m_slug)
        raw_m_tools = list(mspec.get("tools_snapshot") or mspec.get("tools") or [])
        tools_snap: list[dict[str, Any]] = []
        for rt in raw_m_tools:
            if isinstance(rt, str) and rt.strip():
                tools_snap.append(
                    {
                        "name": rt.strip(),
                        "description": f"Mock MCP tool {rt.strip()}",
                        "input_schema": {"type": "object", "properties": {}},
                        "access_kind": "read",
                    }
                )
            elif isinstance(rt, dict) and str(rt.get("name") or "").strip():
                ak_raw = str(rt.get("access_kind") or "read").strip().lower()
                tools_snap.append(
                    {
                        "name": str(rt["name"]).strip(),
                        "description": str(rt.get("description") or ""),
                        "input_schema": dict(
                            rt.get("input_schema") or rt.get("inputSchema") or {"type": "object", "properties": {}}
                        ),
                        "access_kind": "write" if ak_raw == "write" else "read",
                    }
                )
        raw_enabled = mspec.get("enabled_tool_names")
        if isinstance(raw_enabled, (list, tuple)):
            enabled_tool_names = [str(x).strip() for x in raw_enabled if str(x or "").strip()]
        else:
            enabled_tool_names = [str(t["name"]) for t in tools_snap if t.get("name")]
        raw_pmode = str(mspec.get("permission_mode") or "confirm_writes").strip().lower()
        pmode = raw_pmode if raw_pmode in ("read_only", "confirm_writes", "auto") else "confirm_writes"
        raw_trans = str(mspec.get("transport") or "streamable_http").strip().lower()
        m_transport = "sse" if raw_trans == "sse" else "streamable_http"
        m_endpoint = str(mspec.get("endpoint_url") or f"https://mcp.example.com/{m_slug}").strip()
        db.add(
            UserMcpConnector(
                id=str(mspec.get("id") or generate_id("mcp")),
                user_id=user.id,
                slug=m_slug,
                name=m_name,
                preset_key=str(mspec["preset_key"]).strip() if mspec.get("preset_key") else None,
                transport=m_transport,
                endpoint_url=m_endpoint,
                auth_type="none",
                permission_mode=pmode,
                is_enabled=bool(mspec.get("is_enabled", True)),
                tools_snapshot=tools_snap,
                enabled_tool_names=enabled_tool_names,
            )
        )

    # Seed optional sibling canvases in the same folder (for cross-canvas `search_workspace` tests)
    for s_idx, sc in enumerate(list(ic.get("sibling_canvases") or [])):
        if not isinstance(sc, dict):
            continue
        sib_settings: dict[str, Any] = dict(sc.get("settings") or {})
        if isinstance(sc.get("production_bible"), dict) and sc["production_bible"]:
            sib_settings["production_bible"] = dict(sc["production_bible"])
        sib_canvas = Canvas(
            id=str(sc.get("id") or generate_id("cvs")),
            user_id=user.id,
            space_type="personal",
            folder_id=folder.id if folder is not None else None,
            title=str(sc.get("title") or f"同项目画布 {s_idx + 1}"),
            description=str(sc.get("description") or ""),
            settings=sib_settings,
        )
        db.add(sib_canvas)
        await db.flush()
        sib_alias_to_node_id: dict[str, str] = {}
        sib_node_rows_by_id: dict[str, CanvasNode] = {}
        sib_prefix = f"canvas/{sib_canvas.id}/eval_fixtures"
        for sn_idx, sn in enumerate(list(sc.get("nodes") or [])):
            if not isinstance(sn, dict):
                continue
            sn_type = str(sn.get("node_type") or "text").strip().lower()
            sn_title = str(sn.get("title") or f"节点 {sn_idx + 1}")
            sn_alias = str(sn.get("alias") or sn.get("ref") or sn.get("id") or f"sib{s_idx}_n{sn_idx}")
            sn_raw_out = dict(sn.get("output") or {})
            sn_meta = {**sn_raw_out, **sn}
            sn_out = (
                await prepare_fixture_media(
                    storage,
                    sn_type,
                    sn_alias,
                    sn_meta,
                    key_prefix=sib_prefix,
                )
                if sn_type in ("image", "video", "audio")
                else {"text": str(sn.get("text") or sn_raw_out.get("text") or "")}
            )
            sib_nd = CanvasNode(
                id=generate_id("nod"),
                canvas_id=sib_canvas.id,
                node_type=sn_type if sn_type in ("text", "image", "video", "audio") else "text",
                title=sn_title,
                status="done",
                config=dict(sn.get("config") or {}),
                output=sn_out,
                summary=str(sn.get("summary") or sn_out.get("media_caption") or sn_out.get("text") or "")[:120],
            )
            db.add(sib_nd)
            await db.flush()
            sib_alias_to_node_id[sn_alias] = sib_nd.id
            if sn.get("id"):
                sib_alias_to_node_id[str(sn["id"])] = sib_nd.id
            if sn.get("ref"):
                sib_alias_to_node_id[str(sn["ref"])] = sib_nd.id
            sib_node_rows_by_id[sib_nd.id] = sib_nd

        if isinstance(sc.get("character_cards"), list) and sc["character_cards"]:
            sib_cards = _materialize_character_cards(
                sc["character_cards"],
                storage=storage,
                key_prefix=sib_prefix,
                alias_to_node_id=sib_alias_to_node_id,
                node_rows_by_id=sib_node_rows_by_id,
            )
            sc_set = dict(sib_canvas.settings or {})
            sc_set["character_cards"] = sib_cards
            sib_canvas.settings = sc_set
            flag_modified(sib_canvas, "settings")

    thread = Thread(
        id=generate_id("thd"),
        canvas_id=canvas.id,
        role="reception_desk",
        title="主对话",
    )
    db.add(thread)
    await db.flush()

    # Optional seeded conversation history
    for hmsg in list(ic.get("history") or []):
        if not isinstance(hmsg, dict):
            continue
        role = str(hmsg.get("role") or hmsg.get("sender_role") or "user").strip()
        content = str(hmsg.get("content") or "")
        if role in ("user", "assistant", "system", "system_stopped", "system_compacted") and content:
            db.add(
                Message(
                    id=generate_id("msg"),
                    thread_id=thread.id,
                    sender_role=role,
                    content=content,
                    attachments=list(hmsg.get("attachments") or []),
                    metadata_json=dict(hmsg.get("metadata") or {}),
                )
            )

    await db.commit()
    return {
        "user": user,
        "team": team,
        "folder": folder,
        "canvas": canvas,
        "thread": thread,
        "alias_to_node_id": alias_to_node_id,
        "node_id_to_alias": node_id_to_alias,
        "node_id_to_title": {nid: nd.title for nid, nd in node_rows_by_id.items()},
    }


def _match_simulated_failure(
    task: TaskItem,
    *,
    task_exec_index: int,
    node_alias: str,
    rules: list[dict[str, Any]],
    consumed_counts: dict[int, int],
    attempt_number: int = 1,
) -> str | None:
    pl = dict(task.result_payload or {})
    modality = str(pl.get("modality") or str(task.assigned_agent or "").removesuffix("_agent")).lower()
    model_spec = str(pl.get("model_spec") or "").lower()
    for r_idx, rule in enumerate(rules):
        if not isinstance(rule, dict):
            continue
        max_triggers = int(rule.get("max_triggers") or (1 if rule.get("once", True) else 99))
        if consumed_counts.get(r_idx, 0) >= max_triggers:
            continue
        if rule.get("attempt") is not None and int(rule["attempt"]) != attempt_number:
            continue
        if rule.get("task_index") is not None and int(rule["task_index"]) != task_exec_index:
            continue
        if rule.get("modality") and str(rule["modality"]).strip().lower() != modality:
            continue
        if rule.get("match_modality") and str(rule["match_modality"]).strip().lower() != modality:
            continue
        if rule.get("model_contains") and str(rule["model_contains"]).strip().lower() not in model_spec:
            continue
        if rule.get("node_alias") and str(rule["node_alias"]).strip() != node_alias:
            continue
        if rule.get("title_contains") and str(rule["title_contains"]).lower() not in (task.title or "").lower():
            continue
        consumed_counts[r_idx] = consumed_counts.get(r_idx, 0) + 1
        err_msg = str(
            rule.get("error")
            or rule.get("error_message")
            or "PrivacyInformation: 检测到真人肖像或隐私敏感信息，生成已被安全策略拦截"
        )
        err_code = str(rule.get("error_code") or "").strip()
        if err_code and err_code not in err_msg:
            err_msg = f"{err_code}: {err_msg}"
        return err_msg
    return None


def _resolve_mock_media_override(
    mock_media_outputs: dict[str, Any] | None,
    *,
    target_node_id: str | None,
    node_alias: str,
    task_title: str,
    modality: str,
) -> dict[str, Any]:
    if not isinstance(mock_media_outputs, dict) or not mock_media_outputs:
        return {}
    merged: dict[str, Any] = {}
    # Support flat top-level scalar overrides (e.g. {"media_caption": "...", "duration": 10})
    for k, v in mock_media_outputs.items():
        if not isinstance(v, dict) and k not in ("*", "default", "image", "video", "audio", "text"):
            merged[k] = v
    lookup_keys = [
        "*",
        "default",
        modality,
        task_title,
        node_alias,
        str(target_node_id or ""),
    ]
    for lk in lookup_keys:
        if not lk:
            continue
        val = mock_media_outputs.get(lk)
        if isinstance(val, dict):
            merged.update(val)
        elif (
            isinstance(val, str)
            and modality == "text"
            and lk in (modality, task_title, node_alias, str(target_node_id or ""))
        ):
            merged["text"] = val
    return merged


async def _run_stub_generation_dag(
    db: AsyncSession,
    *,
    run: AgentRun,
    storage: LocalStorageProvider,
    node_id_to_alias: dict[str, str],
    simulated_failures: list[dict[str, Any]],
    failure_consumed: dict[int, int],
    node_attempt_counts: dict[str, int] | None = None,
    mock_media_outputs: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Execute all active TaskItems of `run` in deterministic topological DAG order."""
    completed_cnt = 0
    failed_cnt = 0
    cancelled_cnt = 0
    exec_counter = 0
    attempts_map = node_attempt_counts if node_attempt_counts is not None else {}
    canvas_fixture_prefix = f"canvas/{run.canvas_id}/eval_fixtures"

    tasks = list(
        (
            await db.scalars(
                select(TaskItem)
                .where(TaskItem.run_id == run.id)
                .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    # A trial is isolated and no other worker can add tasks during this drain.
    # Every iteration must complete or cancel at least one task, regardless of insertion order.
    while True:
        done_ids = {t.id for t in tasks if t.status == "completed"}
        bad_ids = {t.id for t in tasks if t.status in ("failed", "cancelled")}

        # Cascade-cancel pending/ready tasks with failed/cancelled dependencies
        cascaded_any = False
        for t in tasks:
            if t.status in ("pending", "ready", "running") and any(d in bad_ids for d in list(t.depends_on or [])):
                t.status = "cancelled"
                t.error_message = "前置依赖任务失败，自动级联取消"
                bad_ids.add(t.id)
                cancelled_cnt += 1
                cascaded_any = True
                if t.target_node_id:
                    nd = await db.get(CanvasNode, t.target_node_id)
                    if nd is not None and nd.status in ("queued", "generating", "needs_review"):
                        out_cur = dict(nd.output or {})
                        nd.status = "done" if bool(out_cur.get("url") or out_cur.get("text")) else "idle"
        if cascaded_any:
            await db.flush()

        # Find runnable tasks (not awaiting approval, all deps completed)
        runnable = [
            t
            for t in tasks
            if t.status in ("ready", "pending", "running")
            and not bool((t.result_payload or {}).get("awaiting_approval"))
            and all(d in done_ids for d in list(t.depends_on or []))
        ]
        if not runnable:
            if cascaded_any:
                continue
            if any(t.status in ("pending", "ready", "running") for t in tasks):
                raise ValueError("评测任务仍有未解决的依赖或等待确认，无法完成生成")
            break

        for task in runnable:
            nd = await db.get(CanvasNode, task.target_node_id) if task.target_node_id else None
            alias_lbl = node_id_to_alias.get(task.target_node_id or "", task.target_node_id or task.id)
            attempt_key = str(task.target_node_id or alias_lbl or task.id)
            attempt_num = attempts_map.get(attempt_key, 0) + 1
            attempts_map[attempt_key] = attempt_num
            sim_err = _match_simulated_failure(
                task,
                task_exec_index=exec_counter,
                node_alias=alias_lbl,
                rules=simulated_failures,
                consumed_counts=failure_consumed,
                attempt_number=attempt_num,
            )
            exec_counter += 1

            if sim_err:
                task.status = "failed"
                task.progress = 0
                task.error_message = sim_err
                failed_cnt += 1
                if nd is not None:
                    nd.status = "failed"
                    nd.output = {**dict(nd.output or {}), "error": sim_err}
                    flag_modified(nd, "output")
                continue

            pl = dict(task.result_payload or {})
            modality = (
                str(
                    pl.get("modality")
                    or (nd.node_type if nd is not None else "")
                    or str(task.assigned_agent or "").removesuffix("_agent")
                    or "image"
                )
                .strip()
                .lower()
            )
            params = dict(pl.get("params") or {})
            custom_override = _resolve_mock_media_override(
                mock_media_outputs,
                target_node_id=task.target_node_id,
                node_alias=alias_lbl,
                task_title=str(task.title or ""),
                modality=modality,
            )

            if modality == "text":
                gen_text = str(custom_override.get("text") or f"【模拟生成文本】{task.instruction[:240]}")
                extra_txt = {
                    k: v for k, v in custom_override.items() if k not in ("text", "versions", "active_version", "error")
                }
                if nd is not None:
                    prev_out = dict(nd.output or {})
                    vers = [dict(v) for v in list(prev_out.get("versions") or []) if isinstance(v, dict)]
                    next_v = len(vers) + 1
                    vers.append(
                        {
                            "version": next_v,
                            "prompt": task.instruction,
                            "text": gen_text,
                            "created_at": datetime.now(UTC).isoformat(),
                            **extra_txt,
                        }
                    )
                    nd.output = {
                        **extra_txt,
                        "text": gen_text,
                        "prompt": task.instruction,
                        "active_version": next_v,
                        "versions": vers,
                        "error": None,
                    }
                    nd.status = "done"
                    nd.version = next_v
                    nd.summary = gen_text[:110]
                    flag_modified(nd, "output")
                pl["output_text"] = gen_text
            else:
                mat_meta: dict[str, Any] = {
                    "ratio": params.get("ratio") or params.get("aspect_ratio"),
                    "duration": params.get("duration")
                    or params.get("duration_seconds")
                    or params.get("duration_sec")
                    or 5.0,
                    "prompt": task.instruction,
                    "caption": f"模拟生成{modality}成片：{task.title} — {task.instruction[:140]}",
                    "model_spec": pl.get("model_spec"),
                    "vendor_task_id": f"eval_stub_{task.id}",
                }
                for ck, cv in custom_override.items():
                    if cv is not None and ck not in ("url", "object_key"):
                        mat_meta[ck] = cv
                if custom_override.get("media_caption") and not custom_override.get("caption"):
                    mat_meta["caption"] = custom_override["media_caption"]
                entry = await prepare_fixture_media(
                    storage,
                    modality,
                    f"gen_{task.id}",
                    mat_meta,
                    key_prefix=canvas_fixture_prefix,
                )
                for ck, cv in custom_override.items():
                    if ck in ("url", "object_key", "media_caption_url", "versions", "active_version"):
                        continue
                    if cv is not None and ck not in entry:
                        entry[ck] = cv
                if nd is not None:
                    prev_out = dict(nd.output or {})
                    vers = [dict(v) for v in list(prev_out.get("versions") or []) if isinstance(v, dict)]
                    next_v = len(vers) + 1
                    vers.append(
                        {
                            "version": next_v,
                            "prompt": task.instruction,
                            "created_at": datetime.now(UTC).isoformat(),
                            **entry,
                        }
                    )
                    nd.output = {
                        **entry,
                        "prompt": task.instruction,
                        "active_version": next_v,
                        "versions": vers,
                        "error": None,
                    }
                    nd.status = "done"
                    nd.version = next_v
                    nd.summary = str(entry.get("media_caption") or task.title)[:110]
                    flag_modified(nd, "output")
                pl["output_url"] = entry.get("url")

            task.status = "completed"
            task.progress = 100
            task.error_message = None
            task.result_payload = pl
            flag_modified(task, "result_payload")
            completed_cnt += 1

        await db.flush()

    # Sync run cost & prepare for `generation_done` wake
    fresh_run = await db.scalar(select(AgentRun).where(AgentRun.id == run.id).execution_options(populate_existing=True))
    if fresh_run is not None:
        st = dict(fresh_run.state or {})
        cost_obj = RunCostTracker.from_dict(st.get("cost"))
        gen_cny, res_cny = await _recompute_task_costs_ssot(db, fresh_run.id)
        cost_obj.generation_cny = gen_cny
        cost_obj.reserved_cny = res_cny
        st["cost"] = cost_obj.to_dict()
        st["pending_wake_reason"] = "generation_done"
        fresh_run.state = st
        fresh_run.status = "running"
        flag_modified(fresh_run, "state")
    await db.commit()
    return {"completed": completed_cnt, "failed": failed_cnt, "cancelled": cancelled_cnt}


async def _replace_waiting_approval(
    db: AsyncSession,
    *,
    run: AgentRun,
    thread_id: str,
    user_id: str,
    replacement_text: str,
) -> None:
    """Cancel waiting_approval tasks and transition the Run to `approval_replaced`."""
    pending_tasks = list(
        (
            await db.scalars(
                select(TaskItem).where(
                    TaskItem.run_id == run.id,
                    TaskItem.status.in_(("pending", "ready")),
                )
            )
        ).all()
    )
    for pt in select_approval_scoped_tasks(pending_tasks):
        pt.status = "cancelled"
        if pt.target_node_id:
            nd = await db.get(CanvasNode, pt.target_node_id)
            if nd is not None and nd.status in ("needs_review", "queued"):
                out_c = dict(nd.output or {})
                nd.status = "done" if bool(out_c.get("url") or out_c.get("text")) else "idle"

    repl_msg = Message(
        id=generate_id("msg"),
        thread_id=thread_id,
        sender_role="user",
        content=replacement_text,
        attachments=[],
        metadata_json={},
    )
    db.add(repl_msg)
    await db.flush()

    st = dict(run.state or {})
    rcfg = dict(st.get("run_config") or {})
    rcfg["requester_user_id"] = user_id
    rcfg["trigger_message_id"] = repl_msg.id
    st["run_config"] = rcfg
    st["waiting_approval_task_ids"] = []
    st["unapproved_spent_cny"] = 0.0
    st["pending_wake_reason"] = "approval_replaced"
    st.pop("resume_prompt", None)
    await db.execute(
        update(AgentRun).where(AgentRun.id == run.id).values(status="running", goal=replacement_text, state=st)
    )
    await db.commit()


async def _snapshot_outcome_canvas(
    db: AsyncSession,
    *,
    canvas_id: str,
    user_id: str,
    folder_id: str | None,
    run_ids: list[str],
    team_id: str | None = None,
) -> dict[str, Any]:
    canvas = await db.scalar(select(Canvas).where(Canvas.id == canvas_id).execution_options(populate_existing=True))
    user = await db.scalar(select(User).where(User.id == user_id).execution_options(populate_existing=True))
    team = (
        await db.scalar(select(Team).where(Team.id == team_id).execution_options(populate_existing=True))
        if team_id
        else None
    )
    folder = (
        await db.scalar(
            select(CanvasFolder).where(CanvasFolder.id == folder_id).execution_options(populate_existing=True)
        )
        if folder_id
        else None
    )
    nodes = list(
        (
            await db.scalars(
                select(CanvasNode)
                .where(CanvasNode.canvas_id == canvas_id)
                .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    edges = list(
        (
            await db.scalars(
                select(CanvasEdge)
                .where(CanvasEdge.canvas_id == canvas_id)
                .order_by(CanvasEdge.created_at.asc(), CanvasEdge.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    tasks = list(
        (
            await db.scalars(
                select(TaskItem)
                .where(TaskItem.canvas_id == canvas_id)
                .order_by(TaskItem.created_at.asc(), TaskItem.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    all_assets = list(
        (
            await db.scalars(
                select(Asset).order_by(Asset.created_at.asc(), Asset.id.asc()).execution_options(populate_existing=True)
            )
        ).all()
    )
    assets = [a for a in all_assets if not bool((a.meta or {}).get("deleted_from_library"))]
    templates = list(
        (
            await db.scalars(
                select(WorkflowTemplate)
                .where(WorkflowTemplate.user_id == user_id)
                .order_by(WorkflowTemplate.created_at.asc(), WorkflowTemplate.id.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
    )

    aliases = AliasRegistry(nodes)
    c_settings = dict(canvas.settings or {}) if canvas is not None else {}
    f_settings = dict(folder.settings or {}) if folder is not None else {}
    u_prefs = dict(user.preferences or {}) if user is not None else {}
    t_settings = dict(getattr(team, "settings", None) or {}) if team is not None else {}

    pb_canvas = dict(c_settings.get("production_bible") or {})
    pb_project = dict(f_settings.get("production_bible") or {})
    pb_merged = {**pb_project, **pb_canvas}

    asset_folders_set: set[str] = set()
    asset_folders_set.update(_extract_asset_folder_names(u_prefs.get("asset_folders")))
    asset_folders_set.update(_extract_asset_folder_names(t_settings.get("asset_folders")))
    for a in assets:
        af = str((a.meta or {}).get("folder") or "").strip()
        if af:
            asset_folders_set.add(af)

    all_char_cards = [
        *list(c_settings.get("character_cards") or []),
        *list(f_settings.get("character_cards") or []),
    ]
    all_memories = [
        *list(c_settings.get("memories") or []),
        *list(f_settings.get("memories") or []),
        *list(u_prefs.get("memories") or []),
    ]

    pending_confirmations: list[dict[str, Any]] = []
    client_actions: list[dict[str, Any]] = []
    for rid in run_ids:
        r_row = await db.scalar(select(AgentRun).where(AgentRun.id == rid).execution_options(populate_existing=True))
        if r_row is None:
            continue
        rst = dict(r_row.state or {})
        pending_confirmations.extend(c for c in list(rst.get("pending_confirmations") or []) if isinstance(c, dict))
        client_actions.extend(a for a in list(rst.get("client_actions") or []) if isinstance(a, dict))

    return {
        "canvas_id": canvas_id,
        "title": canvas.title if canvas is not None else "",
        "nodes": [
            {
                "id": nd.id,
                "alias": aliases.alias_of(nd.id),
                "node_type": nd.node_type,
                "is_group": is_group_node(nd),
                "title": nd.title,
                "status": nd.status,
                "version": int(nd.version or 1),
                "config": dict(nd.config or {}),
                "output": dict(nd.output or {}),
                "summary": nd.summary or "",
            }
            for nd in nodes
        ],
        "edges": [
            {
                "id": ed.id,
                "source_node_id": ed.source_node_id,
                "target_node_id": ed.target_node_id,
                "source_handle": ed.source_handle,
                "target_handle": ed.target_handle,
                "slot": (ed.edge_meta or {}).get("slot") or ed.target_handle,
                "edge_meta": dict(ed.edge_meta or {}),
            }
            for ed in edges
        ],
        "tasks": [
            {
                "id": tk.id,
                "run_id": tk.run_id,
                "target_node_id": tk.target_node_id,
                "title": tk.title,
                "instruction": tk.instruction,
                "assigned_agent": tk.assigned_agent,
                "depends_on": list(tk.depends_on or []),
                "status": tk.status,
                "error_message": tk.error_message,
                "result_payload": dict(tk.result_payload or {}),
            }
            for tk in tasks
        ],
        "character_cards": all_char_cards,
        "production_bible": pb_merged,
        "production_bible_canvas": pb_canvas,
        "production_bible_project": pb_project,
        "memories": all_memories,
        "assets": [
            {
                "id": a.id,
                "canvas_id": a.canvas_id,
                "media_type": a.media_type,
                "public_url": a.public_url,
                "mime_type": a.mime_type,
                "meta": dict(a.meta or {}),
            }
            for a in assets
        ],
        "asset_folders": sorted(asset_folders_set),
        "templates": [
            {
                "id": tp.id,
                "name": tp.name,
                "space_type": tp.space_type,
                "description": tp.description,
            }
            for tp in templates
        ],
        "pending_confirmations": pending_confirmations,
        "client_actions": client_actions,
    }


async def execute_single_eval_trial(
    *,
    case: Any,
    trial_index: int,
    candidate_model_spec: str,
    judge_model_spec: str | None = None,
    enable_judge: bool = True,
    runtime_settings: Settings | None = None,
    trial_timeout_sec: int = 180,
    judge_timeout_sec: int = 60,
    budget: EvalBudget | None = None,
    override_candidate_model: Any = None,
    override_judge_model: Any = None,
) -> dict[str, Any]:
    """Execute one isolated evaluation trial, grade L1 + L2, and guarantee clean Windows-safe teardown."""
    t_wall0 = time.perf_counter()
    case_key = str(_get_case_attr(case, "case_key", "unknown_case"))
    case_id = _get_case_attr(case, "id", None)
    suite = str(_get_case_attr(case, "suite", ""))
    run_config = dict(_get_case_attr(case, "run_config_json", {}) or {})
    initial_canvas = dict(_get_case_attr(case, "initial_canvas_json", {}) or {})
    raw_turns = list(_get_case_attr(case, "turns_json", []) or [])
    lifecycle_hooks = dict(_get_case_attr(case, "lifecycle_hooks_json", {}) or {})
    code_checks = dict(_get_case_attr(case, "code_checks_json", {}) or {})
    judge_rubric = dict(_get_case_attr(case, "judge_rubric_json", {}) or {})

    base_settings = runtime_settings or get_settings()
    raw_engines = run_config.get("configured_engines")
    if raw_engines is None:
        raw_engines = lifecycle_hooks.get("configured_engines")
    configured_engines = (
        list(raw_engines) if isinstance(raw_engines, (list, tuple, set)) else list(DEFAULT_CONFIGURED_ENGINES)
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="lumen_eval_"))
    db_path = tmp_dir / "trial.db"
    storage_root = tmp_dir / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)

    trial_engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}", echo=False)

    @event.listens_for(trial_engine.sync_engine, "connect")
    def _configure_trial_sqlite(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    trial_session_factory = async_sessionmaker(
        bind=trial_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    storage_settings = base_settings.model_copy(
        update={
            "storage_provider": "local",
            "storage_local_root": str(storage_root),
            "storage_public_base_url": "http://localhost:8000/static/storage",
        }
    )
    trial_storage = LocalStorageProvider(storage_settings)
    redis_sb = EvalRedisSandbox()
    arq_sb = FakeArqPool()
    meter = EvalMeter(budget)
    collector = EvalTraceCollector(usage_meter=meter)
    pending_audit_tasks: set[asyncio.Task[Any]] = set()
    search_stub = EvalSearchStub(
        canned_search=list(lifecycle_hooks.get("mock_search_results") or lifecycle_hooks.get("mock_web_search") or []),
        canned_pages=dict(lifecycle_hooks.get("mock_fetch_pages") or {}),
    )
    canned_mcp_responses: dict[str, Any] = {}
    if isinstance(initial_canvas.get("mock_mcp_responses"), dict):
        canned_mcp_responses.update(initial_canvas["mock_mcp_responses"])
    if isinstance(lifecycle_hooks.get("mock_mcp_responses"), dict):
        canned_mcp_responses.update(lifecycle_hooks["mock_mcp_responses"])
    mcp_stub = EvalMcpStub(
        canned_responses=canned_mcp_responses,
        seeded_connectors=list(initial_canvas.get("mcp_connectors") or []),
    )
    mock_registry = EvalMockMediaRegistry(
        base_settings,
        configured_engines=configured_engines,
        candidate_model_spec=candidate_model_spec,
    )

    tokens = (
        (eval_session_factory_override, eval_session_factory_override.set(trial_session_factory)),
        (eval_audit_session_factory_override, eval_audit_session_factory_override.set(trial_session_factory)),
        (eval_redis_sandbox, eval_redis_sandbox.set(redis_sb)),
        (eval_arq_sandbox, eval_arq_sandbox.set(arq_sb)),
        (eval_storage_override, eval_storage_override.set(trial_storage)),
        (eval_search_stub, eval_search_stub.set(search_stub)),
        (eval_mcp_stub, eval_mcp_stub.set(mcp_stub)),
        (eval_suppress_bg_precompact, eval_suppress_bg_precompact.set(True)),
        (eval_suppress_spec_version_id, eval_suppress_spec_version_id.set(True)),
        (eval_trace_collector, eval_trace_collector.set(collector)),
        (eval_pending_audit_tasks, eval_pending_audit_tasks.set(pending_audit_tasks)),
    )

    trial_status = "completed"
    error_message: str | None = None
    final_run_status = ""
    hit_run_statuses: list[str] = []
    turn_hit_statuses: dict[int, list[str]] = {}
    turn_outcomes: dict[int, dict[str, Any]] = {}
    turn_statuses: dict[int, str] = {}
    outcome_canvas: dict[str, Any] = {}
    run_ids: list[str] = []
    turns_list = raw_turns if raw_turns else [{"content": "你好"}]

    try:
        async with trial_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async def _drive_turns() -> None:
            nonlocal final_run_status, outcome_canvas
            async with trial_session_factory() as db:
                seeded = await _seed_trial_database(
                    db,
                    storage=trial_storage,
                    initial_canvas=initial_canvas,
                    run_config=run_config,
                )
                user: User = seeded["user"]
                team: Team = seeded["team"]
                canvas: Canvas = seeded["canvas"]
                folder: CanvasFolder | None = seeded["folder"]
                thread: Thread = seeded["thread"]
                user_id = str(user.id)
                team_id = str(team.id)
                canvas_id = str(canvas.id)
                folder_id = str(folder.id) if folder is not None else None
                thread_id = str(thread.id)
                alias_to_node_id: dict[str, str] = seeded["alias_to_node_id"]
                node_id_to_alias: dict[str, str] = seeded["node_id_to_alias"]
                node_id_to_title: dict[str, str] = dict(seeded.get("node_id_to_title") or {})

                simulated_failures = list(
                    lifecycle_hooks.get("simulated_task_failures")
                    or lifecycle_hooks.get("mock_generation_failures")
                    or []
                )
                mock_media_outputs = (
                    dict(lifecycle_hooks.get("mock_media_outputs") or {})
                    if isinstance(lifecycle_hooks.get("mock_media_outputs"), dict)
                    else {}
                )
                on_waiting_generation = str(lifecycle_hooks.get("on_waiting_generation") or "").strip().lower()
                if on_waiting_generation == "fail_first" and not simulated_failures:
                    simulated_failures = [
                        {
                            "task_index": 0,
                            "once": True,
                            "error": "PrivacyInformation: 检测到真人肖像或隐私敏感信息，生成已被拦截",
                        }
                    ]
                failure_consumed: dict[int, int] = {}
                node_attempt_counts: dict[str, int] = {}
                max_resume_rounds = max(1, min(6, int(lifecycle_hooks.get("max_resume_rounds") or 3)))
                steer_payload = lifecycle_hooks.get("inject_steer_on_waiting_generation")
                if not steer_payload and on_waiting_generation == "steer":
                    steer_payload = lifecycle_hooks.get("steer_message") or "请调整画面构图和光影氛围。"
                steer_consumed = False
                stop_at = str(lifecycle_hooks.get("stop_at") or "").strip().lower()
                if not stop_at and on_waiting_generation == "ignore":
                    stop_at = "waiting_generation"
                on_waiting_approval = (
                    str(
                        lifecycle_hooks.get("on_waiting_approval")
                        or ("stop" if stop_at == "waiting_approval" else "stop")
                    )
                    .strip()
                    .lower()
                )
                if on_waiting_approval == "ignore":
                    on_waiting_approval = "stop"

                for turn_idx, raw_turn in enumerate(turns_list):
                    meter.check()
                    turn_start_pos = len(collector.turns)
                    turn_hit_statuses[turn_idx] = []
                    turn_obj = dict(raw_turn) if isinstance(raw_turn, dict) else {"content": str(raw_turn or "")}
                    msg_content = str(
                        turn_obj.get("user")
                        or turn_obj.get("content")
                        or turn_obj.get("message")
                        or turn_obj.get("prompt")
                        or ""
                    )

                    # Resolve selected_node_ids & referenced_nodes
                    raw_sel = (
                        turn_obj.get("selected_node_ids")
                        if turn_obj.get("selected_node_ids") is not None
                        else turn_obj.get("selected")
                    )
                    if raw_sel is None and turn_idx == 0:
                        raw_sel = run_config.get("selected_node_ids") or initial_canvas.get("selected")
                    resolved_sel = [
                        alias_to_node_id.get(str(tok), str(tok))
                        for tok in list(raw_sel or [])
                        if str(tok or "").strip()
                    ]

                    raw_ref_nodes = turn_obj.get("referenced_nodes")
                    resolved_ref_nodes = [
                        alias_to_node_id.get(str(tok), str(tok))
                        for tok in list(raw_ref_nodes or [])
                        if str(tok or "").strip()
                    ]
                    if resolved_ref_nodes:
                        for rn_id in resolved_ref_nodes:
                            if rn_id not in resolved_sel:
                                resolved_sel.append(rn_id)

                    raw_atts = turn_obj.get("attachments")
                    if raw_atts is None and turn_idx == 0:
                        raw_atts = run_config.get("attachments") or initial_canvas.get("attachments")
                    mat_atts: list[dict[str, Any]] = []
                    att_prefix = f"users/{user_id}/eval_fixtures"
                    for a_idx, att in enumerate(list(raw_atts or [])):
                        if not isinstance(att, dict):
                            continue
                        att_copy = dict(att)
                        raw_att_url = str(att_copy.get("url") or att_copy.get("public_url") or "").strip()
                        if not raw_att_url or _is_eval_mock_local_url(raw_att_url):
                            a_type = str(att_copy.get("type") or att_copy.get("media_type") or "image")
                            a_mat = await prepare_fixture_media(
                                trial_storage,
                                a_type,
                                f"att_t{turn_idx}_{a_idx}",
                                att_copy,
                                key_prefix=att_prefix,
                            )
                            att_copy["url"] = a_mat.get("url")
                            if "public_url" in att_copy:
                                att_copy["public_url"] = a_mat.get("url")
                            att_copy["object_key"] = a_mat.get("object_key")
                            att_copy.setdefault("mime_type", a_mat.get("mime_type"))
                        mat_atts.append(att_copy)

                    raw_anns = (
                        turn_obj.get("annotations")
                        if turn_obj.get("annotations") is not None
                        else turn_obj.get("spatial_annotations")
                    )
                    if raw_anns is None and turn_idx == 0:
                        raw_anns = run_config.get("annotations") or initial_canvas.get("spatial_annotations")
                    resolved_anns: list[dict[str, Any]] = []
                    for ann in list(raw_anns or []):
                        if not isinstance(ann, dict):
                            continue
                        ac = dict(ann)
                        if ac.get("target_node_id"):
                            ac["target_node_id"] = alias_to_node_id.get(
                                str(ac["target_node_id"]), str(ac["target_node_id"])
                            )
                        if ac.get("node_id"):
                            ac["node_id"] = alias_to_node_id.get(str(ac["node_id"]), str(ac["node_id"]))
                        if ac.get("source_node_id"):
                            ac["source_node_id"] = alias_to_node_id.get(
                                str(ac["source_node_id"]), str(ac["source_node_id"])
                            )
                        if isinstance(ac.get("target_node_ids"), list):
                            mapped_tids = [
                                alias_to_node_id.get(str(tid), str(tid))
                                for tid in ac["target_node_ids"]
                                if str(tid or "").strip()
                            ]
                            ac["target_node_ids"] = mapped_tids
                            mapped_titles: list[str] = []
                            for mtid in mapped_tids:
                                mt = node_id_to_title.get(mtid)
                                if not mt:
                                    nd_lookup = await db.get(CanvasNode, mtid)
                                    if nd_lookup is not None and nd_lookup.title:
                                        mt = nd_lookup.title
                                        node_id_to_title[mtid] = mt
                                if mt:
                                    mapped_titles.append(mt)
                            if mapped_titles:
                                ac.setdefault("target_node_titles", mapped_titles)

                        primary_ann_nid = str(ac.get("target_node_id") or ac.get("node_id") or "").strip()
                        if primary_ann_nid:
                            ann_title = node_id_to_title.get(primary_ann_nid)
                            if not ann_title:
                                nd_lookup = await db.get(CanvasNode, primary_ann_nid)
                                if nd_lookup is not None and nd_lookup.title:
                                    ann_title = nd_lookup.title
                                    node_id_to_title[primary_ann_nid] = ann_title
                            if ann_title:
                                ac.setdefault("target_node_title", ann_title)
                        src_ann_nid = str(ac.get("source_node_id") or "").strip()
                        if src_ann_nid:
                            src_title = node_id_to_title.get(src_ann_nid)
                            if not src_title:
                                nd_src = await db.get(CanvasNode, src_ann_nid)
                                if nd_src is not None and nd_src.title:
                                    src_title = nd_src.title
                                    node_id_to_title[src_ann_nid] = src_title
                            if src_title:
                                ac.setdefault("source_node_title", src_title)
                        resolved_anns.append(ac)

                    eff_gen_mode = str(turn_obj.get("generation_mode") or run_config.get("generation_mode") or "auto")
                    eff_effort = str(turn_obj.get("thinking_effort") or run_config.get("thinking_effort") or "auto")
                    eff_tier = str(
                        turn_obj.get("media_tier")
                        or run_config.get("media_tier")
                        or run_config.get("media_quality_tier")
                        or "auto"
                    )
                    eff_ws = bool(
                        turn_obj["web_search"]
                        if "web_search" in turn_obj
                        else (
                            run_config["web_search"]
                            if "web_search" in run_config
                            else run_config.get("web_search_enabled", False)
                        )
                    )
                    eff_budget = (
                        run_config.get("budget_cny")
                        if run_config.get("budget_cny") is not None
                        else run_config.get("budget_limit_cny")
                    )
                    eff_char_ids = list(
                        turn_obj.get("character_ids")
                        if turn_obj.get("character_ids") is not None
                        else (run_config.get("character_ids") or [])
                    )
                    raw_turn_mcp_ids = (
                        turn_obj.get("mcp_connector_ids")
                        if turn_obj.get("mcp_connector_ids") is not None
                        else run_config.get("mcp_connector_ids")
                    )
                    eff_mcp_ids = (
                        [str(x).strip() for x in raw_turn_mcp_ids if str(x or "").strip()][:10]
                        if isinstance(raw_turn_mcp_ids, list)
                        else None
                    )

                    user_msg = Message(
                        id=generate_id("msg"),
                        thread_id=thread_id,
                        sender_role="user",
                        content=msg_content,
                        attachments=mat_atts,
                        metadata_json={
                            "selected_node_ids": resolved_sel,
                            "referenced_node_ids": resolved_ref_nodes,
                            "referenced_nodes": resolved_ref_nodes,
                            "character_ids": eff_char_ids,
                            "model": candidate_model_spec,
                            "thinking_effort": eff_effort,
                            "web_search": eff_ws,
                            **({"mcp_connector_ids": eff_mcp_ids} if eff_mcp_ids is not None else {}),
                            "generation_mode": eff_gen_mode,
                            "media_tier": eff_tier,
                            "annotations": resolved_anns,
                            "point_anchor": turn_obj.get("point_anchor") or run_config.get("point_anchor"),
                            "viewport_rect": turn_obj.get("viewport_rect") or run_config.get("viewport_rect"),
                        },
                    )
                    db.add(user_msg)
                    await db.flush()

                    run_state_init: dict[str, Any] = {
                        "run_config": {
                            "requester_user_id": user_id,
                            "trigger_message_id": user_msg.id,
                            "model": candidate_model_spec,
                            "thinking_effort": eff_effort,
                            "web_search": eff_ws,
                            **({"mcp_connector_ids": eff_mcp_ids} if eff_mcp_ids is not None else {}),
                            "generation_mode": eff_gen_mode,
                            "media_tier": eff_tier,
                            "budget_cny": eff_budget,
                            "selected_node_ids": resolved_sel,
                            "referenced_node_ids": resolved_ref_nodes,
                            "referenced_nodes": resolved_ref_nodes,
                            "character_ids": eff_char_ids,
                            "annotations": resolved_anns,
                            "attachments": mat_atts,
                            "point_anchor": turn_obj.get("point_anchor") or run_config.get("point_anchor"),
                            "viewport_rect": turn_obj.get("viewport_rect") or run_config.get("viewport_rect"),
                        }
                    }
                    run = AgentRun(
                        id=generate_id("run"),
                        canvas_id=canvas_id,
                        thread_id=thread_id,
                        goal=msg_content,
                        status="planning",
                        state=run_state_init,
                    )
                    db.add(run)
                    await db.commit()
                    await db.refresh(run)
                    run_id = str(run.id)
                    run_ids.append(run_id)

                    try:
                        await run_canvas_agent_session(
                            db=db,
                            run=run,
                            models=mock_registry,
                            storage=trial_storage,
                            requester_user_id=user_id,
                            allow_sandbox=False,
                            override_model=override_candidate_model,
                        )

                        # In-run 4-flow state-machine loop (waiting_approval / waiting_generation / completed)
                        for _resume_round in range(max_resume_rounds + 1):
                            fresh_run = await db.scalar(
                                select(AgentRun).where(AgentRun.id == run_id).execution_options(populate_existing=True)
                            )
                            if fresh_run is None:
                                raise RuntimeError("Evaluation run disappeared during the trial")
                            run = fresh_run
                            final_run_status = str(run.status or "")
                            if final_run_status and final_run_status not in hit_run_statuses:
                                hit_run_statuses.append(final_run_status)
                            if final_run_status and final_run_status not in turn_hit_statuses[turn_idx]:
                                turn_hit_statuses[turn_idx].append(final_run_status)

                            if run.status in ("completed", "failed", "cancelled"):
                                # Flow 4: optional delete / MCP confirmation execution per card kind
                                if run.status == "completed":
                                    pending_cfms = list((run.state or {}).get("pending_confirmations") or [])
                                    for cfm in pending_cfms:
                                        if not (
                                            isinstance(cfm, dict)
                                            and cfm.get("status") == "pending"
                                            and cfm.get("request_id")
                                        ):
                                            continue
                                        cfm_kind = str(cfm.get("kind") or "").strip()
                                        raw_hook = (
                                            lifecycle_hooks.get("confirm_mcp")
                                            if cfm_kind == "mcp_tool_call"
                                            else lifecycle_hooks.get("confirm_delete")
                                        )
                                        if raw_hook is None:
                                            continue
                                        approve_cfm = (
                                            bool(raw_hook)
                                            if isinstance(raw_hook, bool)
                                            else str(raw_hook).strip().lower() in ("approve", "true", "yes")
                                        )
                                        await execute_confirmed_delete(
                                            db=db,
                                            run=run,
                                            request_id=str(cfm["request_id"]),
                                            approve=approve_cfm,
                                            actor_user_id=user_id,
                                        )
                                break

                            if _resume_round >= max_resume_rounds:
                                break

                            # Flow 2: waiting_approval
                            if run.status == "waiting_approval":
                                if stop_at == "waiting_approval" or on_waiting_approval == "stop":
                                    break
                                if on_waiting_approval == "approve":
                                    await approve_run_pending_generations(
                                        db=db,
                                        run=run,
                                        approved_task_ids=lifecycle_hooks.get("approved_task_ids"),
                                        skipped_task_ids=lifecycle_hooks.get("skipped_task_ids"),
                                        current_user=None,
                                    )
                                    fresh_after = await db.scalar(
                                        select(AgentRun)
                                        .where(AgentRun.id == run_id)
                                        .execution_options(populate_existing=True)
                                    )
                                    if fresh_after is not None and fresh_after.status == "running":
                                        await run_canvas_agent_session(
                                            db=db,
                                            run=fresh_after,
                                            models=mock_registry,
                                            storage=trial_storage,
                                            requester_user_id=user_id,
                                            resume_reason=str(
                                                (fresh_after.state or {}).get("pending_wake_reason")
                                                or "generation_done"
                                            ),
                                            allow_sandbox=False,
                                            override_model=override_candidate_model,
                                        )
                                    continue
                                if on_waiting_approval == "reject":
                                    await reject_run_pending_generations(db=db, run=run, requester_user_id=user_id)
                                    await run_canvas_agent_session(
                                        db=db,
                                        run=run,
                                        models=mock_registry,
                                        storage=trial_storage,
                                        requester_user_id=user_id,
                                        resume_reason="approval_rejected",
                                        allow_sandbox=False,
                                        override_model=override_candidate_model,
                                    )
                                    continue
                                if on_waiting_approval == "replace":
                                    repl_txt = str(
                                        lifecycle_hooks.get("replacement_message")
                                        or "先别生成这批了，改一下方案只生成一张草图。"
                                    )
                                    await _replace_waiting_approval(
                                        db,
                                        run=run,
                                        thread_id=thread_id,
                                        user_id=user_id,
                                        replacement_text=repl_txt,
                                    )
                                    await run_canvas_agent_session(
                                        db=db,
                                        run=run,
                                        models=mock_registry,
                                        storage=trial_storage,
                                        requester_user_id=user_id,
                                        resume_reason="approval_replaced",
                                        allow_sandbox=False,
                                        override_model=override_candidate_model,
                                    )
                                    continue
                                break

                            # Flow 3: waiting_generation
                            if run.status == "waiting_generation":
                                if stop_at == "waiting_generation":
                                    break
                                if steer_payload and not steer_consumed:
                                    steer_consumed = True
                                    steer_text = (
                                        str(steer_payload.get("content") or steer_payload.get("message") or "")
                                        if isinstance(steer_payload, dict)
                                        else str(steer_payload)
                                    )
                                    steer_msg = Message(
                                        id=generate_id("msg"),
                                        thread_id=thread_id,
                                        sender_role="user",
                                        content=steer_text,
                                        attachments=[],
                                        metadata_json={},
                                    )
                                    db.add(steer_msg)
                                    await db.flush()
                                    st_wg = dict(run.state or {})
                                    steers = list(st_wg.get("queued_steers") or [])
                                    steers.append(
                                        {
                                            "message_id": steer_msg.id,
                                            "user_id": user_id,
                                            "content": steer_text,
                                            "selected_node_ids": [],
                                            "character_ids": [],
                                            "attachments": [],
                                            "annotations": [],
                                            "created_at": datetime.now(UTC).isoformat(),
                                        }
                                    )
                                    st_wg["queued_steers"] = steers
                                    st_wg["pending_wake_reason"] = "user_steer"
                                    run.state = st_wg
                                    run.status = "running"
                                    flag_modified(run, "state")
                                    await db.commit()
                                    await run_canvas_agent_session(
                                        db=db,
                                        run=run,
                                        models=mock_registry,
                                        storage=trial_storage,
                                        requester_user_id=user_id,
                                        resume_reason="user_steer",
                                        allow_sandbox=False,
                                        override_model=override_candidate_model,
                                    )
                                    continue

                                await _run_stub_generation_dag(
                                    db,
                                    run=run,
                                    storage=trial_storage,
                                    node_id_to_alias=node_id_to_alias,
                                    simulated_failures=simulated_failures,
                                    failure_consumed=failure_consumed,
                                    node_attempt_counts=node_attempt_counts,
                                    mock_media_outputs=mock_media_outputs,
                                )
                                await run_canvas_agent_session(
                                    db=db,
                                    run=run,
                                    models=mock_registry,
                                    storage=trial_storage,
                                    requester_user_id=user_id,
                                    resume_reason="generation_done",
                                    allow_sandbox=False,
                                    override_model=override_candidate_model,
                                )
                                continue

                            break
                    finally:
                        for c_idx in range(turn_start_pos, len(collector.turns)):
                            collector.turns[c_idx]["user_turn_index"] = turn_idx
                            collector.turns[c_idx]["run_id"] = run_id

                    turn_statuses[turn_idx] = final_run_status
                    if turn_obj.get("turn_code_checks"):
                        # Later turns may delete or replace this turn's work.
                        turn_outcomes[turn_idx] = await _snapshot_outcome_canvas(
                            db,
                            canvas_id=canvas_id,
                            user_id=user_id,
                            folder_id=folder_id,
                            run_ids=[run_id],
                            team_id=team_id,
                        )

                outcome_canvas = await _snapshot_outcome_canvas(
                    db,
                    canvas_id=canvas_id,
                    user_id=user_id,
                    folder_id=folder_id,
                    run_ids=run_ids,
                    team_id=team_id,
                )

        async with meter.interruptible():
            await asyncio.wait_for(_drive_turns(), timeout=max(5, int(trial_timeout_sec or 180)))
    except EvalCancelled:
        trial_status = "cancelled"
        error_message = "Trial cancelled by operator"
    except TimeoutError:
        meter.unpriced = True
        trial_status = "timeout"
        error_message = f"Trial timed out after {trial_timeout_sec}s"
    except asyncio.CancelledError:
        trial_status = "cancelled"
        error_message = "Trial cancelled"
        raise
    except Exception as exc:
        trial_status = "failed"
        error_message = f"{type(exc).__name__}: {exc}"
    finally:
        # Windows-safe teardown: close clients, drain trial audit tasks, reset ContextVars, dispose engine, rmtree
        with contextlib.suppress(Exception):
            await mock_registry.aclose()
        with contextlib.suppress(Exception):
            await drain_eval_pending_audit_tasks(pending_audit_tasks, timeout=3.0)
        for var, tok in reversed(tokens):
            with contextlib.suppress(Exception):
                var.reset(tok)
        with contextlib.suppress(Exception):
            await trial_engine.dispose()
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # Aggregate trajectory telemetry
    turns_recorded = list(collector.turns)
    total_in = sum(int(t.get("input_tokens") or 0) for t in turns_recorded)
    total_cache = sum(int(t.get("cache_read_tokens") or 0) for t in turns_recorded)
    total_out = sum(int(t.get("output_tokens") or 0) for t in turns_recorded)
    total_reason = sum(int(t.get("reasoning_tokens") or 0) for t in turns_recorded)
    steps_count = sum(len(list(t.get("steps") or [])) for t in turns_recorded)

    tool_call_count = 0
    tool_error_count = 0
    for t in turns_recorded:
        for msg in list(t.get("messages") or []):
            for part in list(msg.get("parts") or []):
                if not isinstance(part, dict):
                    continue
                pt = str(part.get("type") or "")
                if pt == "ToolCallPart":
                    tool_call_count += 1
                elif pt in ("ToolReturnPart", "RetryPromptPart", "RetryFeedbackPart"):
                    tool_error_count += count_logical_tool_return_errors(
                        str(part.get("tool_name") or ""),
                        part.get("content"),
                        bool(part.get("is_error")),
                    )

    ttft_values = [int(t["ttft_ms"]) for t in turns_recorded if t.get("ttft_ms") is not None]
    ttft_ms = ttft_values[0] if ttft_values else None
    wall_latency_ms = max(0, int((time.perf_counter() - t_wall0) * 1000))

    cand_prov, cand_mid = (
        parse_model_spec(candidate_model_spec)
        if ":" in (candidate_model_spec or "")
        else ("", candidate_model_spec or "")
    )
    cand_cost_cny, cand_unpriced = calculate_eval_cost_cny(cand_prov, cand_mid, total_in, total_out, total_cache)
    if meter.responses:
        # Request-level routing and tiered prices are lost when all user turns are priced as one.
        total_in, total_out, total_cache = meter.input_tokens, meter.output_tokens, meter.cache_read_tokens
        cand_cost_cny, cand_unpriced = float(meter.cost), meter.unpriced
    elif budget and (total_in or total_out):
        budget.record(Decimal(str(cand_cost_cny)), total_in + total_out)
    cand_unpriced |= meter.unpriced

    latest_turn = turns_recorded[-1] if turns_recorded else {}
    primary_turn_intent: dict[str, Any] = {}
    for t in reversed(turns_recorded):
        if isinstance(t.get("turn_intent"), dict) and t["turn_intent"].get("label"):
            primary_turn_intent = dict(t["turn_intent"])
            break

    raw_reply = str(latest_turn.get("raw_reply") or "")
    final_reply = str(latest_turn.get("final_reply") or "")
    if not final_run_status:
        final_run_status = str(latest_turn.get("final_run_status") or trial_status)

    trial_bundle: dict[str, Any] = {
        "turns": turns_recorded,
        "user_turn_count": len(turns_list),
        "turn_intent": primary_turn_intent,
        "disable_tools": bool(latest_turn.get("disable_tools", False)),
        "final_run_status": final_run_status,
        "hit_run_statuses": list(hit_run_statuses),
        "raw_reply": raw_reply,
        "final_reply": final_reply,
        "outcome_canvas": outcome_canvas,
        "steps_count": steps_count,
        "tool_call_count": tool_call_count,
        "tool_error_count": tool_error_count,
        "latency_ms": wall_latency_ms,
        "ttft_ms": ttft_ms,
        "candidate_cost_cny": cand_cost_cny,
    }

    # L1 deterministic assertions (top-level + per-turn `turn_code_checks`)
    if trial_status == "completed":
        code_passed, code_assertions = evaluate_code_checks(code_checks, trial_bundle)
        for t_idx, raw_turn in enumerate(turns_list):
            turn_checks = raw_turn.get("turn_code_checks") if isinstance(raw_turn, dict) else None
            scoped_turns = [t for t in turns_recorded if t.get("user_turn_index") == t_idx]
            status = turn_statuses.get(t_idx)
            expected = (turn_checks or {}).get("expected_run_status")
            if t_idx == len(turns_list) - 1 and not expected:
                expected = code_checks.get("expected_run_status")
            if not expected and status in {"failed", "cancelled", "running", "", None}:
                code_assertions.append(
                    {"name": f"turn[{t_idx}].unexpected_status", "passed": False, "detail": str(status)}
                )
                code_passed = False
            if status == "completed":
                # Tool-only edits are valid. A text-only response must say something.
                has_action = any(
                    p.get("type") == "ToolCallPart"
                    for t in scoped_turns
                    for m in t.get("messages", [])
                    for p in m.get("parts", [])
                )
                if not has_action and not any(
                    ch.isalnum() for t in scoped_turns for ch in str(t.get("final_reply") or "")
                ):
                    code_assertions.append(
                        {
                            "name": f"turn[{t_idx}].empty_reply",
                            "passed": False,
                            "detail": "该轮既未调用工具，也未给出有效文字答复",
                        }
                    )
                    code_passed = False
            if not isinstance(turn_checks, dict) or not turn_checks:
                continue
            turn_rid = run_ids[t_idx]
            scoped_outcome = turn_outcomes[t_idx]
            scoped_outcome["tasks"] = [tk for tk in scoped_outcome.get("tasks", []) if tk.get("run_id") == turn_rid]
            scoped_intent: dict[str, Any] = {}
            for st_item in scoped_turns:
                if isinstance(st_item.get("turn_intent"), dict) and st_item["turn_intent"].get("label"):
                    scoped_intent = dict(st_item["turn_intent"])
                    break
            scoped_latest = scoped_turns[-1] if scoped_turns else {}
            scoped_bundle: dict[str, Any] = {
                "turns": scoped_turns,
                "user_turn_count": 1,
                "turn_intent": scoped_intent,
                "disable_tools": bool(scoped_latest.get("disable_tools", False)),
                "final_run_status": status,
                "hit_run_statuses": list(turn_hit_statuses.get(t_idx) or []),
                "raw_reply": str(scoped_latest.get("raw_reply") or ""),
                "final_reply": str(scoped_latest.get("final_reply") or ""),
                "outcome_canvas": scoped_outcome,
            }
            t_ok, t_assertions = evaluate_code_checks(turn_checks, scoped_bundle)
            for ta in t_assertions:
                code_assertions.append(
                    {
                        **ta,
                        "name": f"turn[{t_idx}].{ta['name']}",
                    }
                )
            if not t_ok:
                code_passed = False
    else:
        code_passed = False
        code_assertions = [
            {
                "name": "trial_execution",
                "passed": False,
                "detail": error_message or f"trial ended with status={trial_status}",
            }
        ]

    # L2 LLM-as-a-Judge (optional)
    judge_status = "skipped"
    judge_score: float | None = None
    judge_passed: bool | None = None
    judge_detail: dict[str, Any] = {}
    judge_in_tok = 0
    judge_out_tok = 0
    judge_cost_cny = 0.0
    judge_unpriced = False

    judge_requested = (
        trial_status == "completed" and enable_judge and judge_rubric and judge_rubric.get("enabled", True) is not False
    )
    if judge_requested and budget and budget.reason:
        judge_status = "unknown"
        judge_detail = {"reason": budget.reason}
    elif judge_requested:
        eff_judge_spec = (judge_model_spec or "").strip() or base_settings.eval_default_judge_model
        # Build a clean judge registry for real judge calls (fresh loop-bound client)
        live_judge_registry = (
            ModelRegistry(base_settings, allow_unrestricted_agent_models=True) if override_judge_model is None else None
        )
        try:
            j_res = await evaluate_with_llm_judge(
                case_meta={
                    "case_key": case_key,
                    "suite": suite,
                    "title": str(_get_case_attr(case, "title", "")),
                    "description": str(_get_case_attr(case, "description", "")),
                    "turns": raw_turns,
                },
                judge_rubric=judge_rubric,
                trial_bundle=trial_bundle,
                judge_model_spec=eff_judge_spec,
                models=live_judge_registry,
                override_model=override_judge_model,
                budget=budget,
                timeout_sec=judge_timeout_sec,
                candidate_model_spec=candidate_model_spec,
            )
            if budget and budget.cancelled:
                trial_status = "cancelled"
                error_message = "Judge cancelled by operator"
            judge_status = str(j_res["judge_status"])
            judge_score = j_res["judge_score"]
            judge_passed = j_res["judge_passed"]
            judge_detail = dict(j_res.get("judge_detail") or {})
            judge_in_tok = int(j_res.get("judge_input_tokens") or 0)
            judge_out_tok = int(j_res.get("judge_output_tokens") or 0)
            judge_cost_cny = float(j_res.get("judge_cost_cny") or 0.0)
            judge_unpriced = bool(j_res.get("has_unpriced_cost", False))
        finally:
            if live_judge_registry is not None:
                with contextlib.suppress(Exception):
                    await live_judge_registry.aclose()

    # Overall verdict: NEVER coerce judge error/unknown into passed=True!
    overall_passed: bool | None
    if trial_status != "completed" or not code_passed:
        overall_passed = False
    elif judge_status == "skipped":
        overall_passed = True
    elif judge_status in ("error", "unknown"):
        overall_passed = None
    else:
        overall_passed = bool(judge_passed)

    return {
        "case_id": case_id,
        "case_key_snapshot": case_key,
        "suite_snapshot": suite,
        "trial_index": int(trial_index),
        "status": trial_status,
        "turn_intent_json": primary_turn_intent,
        "final_run_status": final_run_status,
        "code_passed": bool(code_passed),
        "code_assertions_json": code_assertions,
        "judge_status": judge_status,
        "judge_score": judge_score,
        "judge_passed": judge_passed,
        "judge_detail_json": judge_detail,
        "overall_passed": overall_passed,
        "trajectory_json": {
            "turns": turns_recorded,
            "search_queries": list(search_stub.queries),
            "fetched_urls": list(search_stub.fetched_urls),
            "mcp_calls": list(mcp_stub.calls),
            "vlm_calls": list(mock_registry.vlm_calls),
            "enqueued_jobs": list(arq_sb.enqueued_jobs),
        },
        "raw_reply": raw_reply,
        "final_reply": final_reply,
        "outcome_canvas_json": outcome_canvas,
        "steps_count": steps_count,
        "tool_call_count": tool_call_count,
        "tool_error_count": tool_error_count,
        "latency_ms": wall_latency_ms,
        "ttft_ms": ttft_ms,
        "input_tokens": total_in,
        "cache_read_tokens": total_cache,
        "output_tokens": total_out,
        "reasoning_tokens": total_reason,
        "candidate_cost_cny": round(cand_cost_cny, 6),
        "judge_input_tokens": judge_in_tok,
        "judge_output_tokens": judge_out_tok,
        "judge_cost_cny": round(judge_cost_cny, 6),
        "has_unpriced_cost": bool(cand_unpriced or judge_unpriced),
        "error_message": error_message,
    }
