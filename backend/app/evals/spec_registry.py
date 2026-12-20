"""Deterministic 4-surface Agent Spec fingerprinting, diffing, changelog resolution & DB ledger."""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import logging
import os
import re
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic_ai.models.test import TestModel
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import turn_intent as _turn_intent
from app.agents.canvas_agent import build_unified_canvas_agent
from app.agents.ops.ops_catalog import (
    CANVAS_OPS_CATALOG,
    CANVAS_SETTINGS_OPS,
    FOLDER_SETTINGS_OPS,
    IMAGE_STUDIO_PROMPT_MODES,
    MEDIA_STUDIO_OPS,
    VALID_IMAGE_PROCESS_MODES,
)
from app.agents.prompt import CANVAS_AGENT_SYSTEM_PROMPT, MAX_NODE_AUTO_RETRIES
from app.agents.skills import SKILL_CARDS, SKILL_INDEX_LINES
from app.agents.tools.mcp_tools import ZONE4_MCP_DIRECTORY_HEADER
from app.core.config import get_settings
from app.core.database import get_session_factory
from app.evals.sandbox_context import set_cached_spec_version_id
from app.models.evals import AgentSpecVersion
from app.providers.registry import ALLOWED_AGENT_SPECS, get_model_registry

logger = logging.getLogger(__name__)

SPEC_SNAPSHOT_SCHEMA_VERSION = 1
DEFAULT_SPEC_CHANGELOG_PATH = (
    Path(__file__).resolve().parents[1] / "agents" / "spec_changelog.yaml"
)

_cached_snapshot: dict[str, Any] | None = None


def invalidate_spec_snapshot_cache() -> None:
    """Clear the process-level snapshot cache (primarily for unit tests)."""
    from app.agents.knowledge.catalog import invalidate_knowledge_catalog_cache

    global _cached_snapshot
    _cached_snapshot = None
    invalidate_knowledge_catalog_cache()


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _pretty_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sha256_json(payload: Any) -> str:
    return _sha256_text(_canonical_json(payload))


def _serialize_regex(pat: re.Pattern[str]) -> dict[str, Any]:
    return {"pattern": pat.pattern, "flags": int(pat.flags)}


def _serialize_regex_list(pats: Sequence[re.Pattern[str]]) -> list[dict[str, Any]]:
    return [_serialize_regex(p) for p in pats]


def _extract_prompt_surface() -> tuple[dict[str, Any], str]:
    surface = {
        "system_prompt": CANVAS_AGENT_SYSTEM_PROMPT,
        "max_node_auto_retries": int(MAX_NODE_AUTO_RETRIES),
        "zone4_mcp_directory_header": ZONE4_MCP_DIRECTORY_HEADER,
    }
    return surface, _sha256_json(surface)


def _extract_skills_surface(*, force_reload: bool = False) -> tuple[dict[str, Any], dict[str, str]]:
    from app.agents.knowledge.catalog import (
        compute_knowledge_card_digests,
        compute_knowledge_catalog_sha256,
        load_builtin_style_cards,
    )

    skill_order = list(SKILL_CARDS.keys())
    cards = {name: str(SKILL_CARDS[name]) for name in skill_order}
    skills_hashes = {name: _sha256_text(content) for name, content in cards.items()}
    builtin_cards = load_builtin_style_cards(force_reload=force_reload)
    catalog_sha = compute_knowledge_catalog_sha256()
    card_digests = compute_knowledge_card_digests()
    skills_hashes["knowledge_catalog"] = catalog_sha
    surface = {
        "index_lines": SKILL_INDEX_LINES,
        "order": skill_order,
        "cards": cards,
        "knowledge_catalog_sha256": catalog_sha,
        "knowledge_catalog_count": len(builtin_cards),
        "knowledge_card_digests": card_digests,
    }
    return surface, skills_hashes


def _extract_tools_surface() -> tuple[dict[str, Any], dict[str, str]]:
    agent = build_unified_canvas_agent(
        get_model_registry(),
        override_model=TestModel(),
    )
    toolset = getattr(agent, "_function_toolset", None)
    raw_tools: dict[str, Any] = dict(getattr(toolset, "tools", None) or {})

    tool_order: list[str] = []
    definitions: dict[str, dict[str, Any]] = {}
    tools_hashes: dict[str, str] = {}

    for tool_name, tool_obj in raw_tools.items():
        schema_obj = getattr(tool_obj, "function_schema", None)
        description = str(
            getattr(tool_obj, "description", None)
            or (getattr(schema_obj, "description", None) if schema_obj is not None else "")
            or ""
        )
        parameters_json_schema = copy.deepcopy(
            getattr(schema_obj, "json_schema", None) if schema_obj is not None else {}
        ) or {}
        return_schema = copy.deepcopy(
            getattr(schema_obj, "return_schema", None) if schema_obj is not None else {}
        ) or {}

        tool_def: dict[str, Any] = {
            "name": str(tool_name),
            "description": description,
            "parameters_json_schema": parameters_json_schema,
            "return_schema": return_schema,
        }
        tool_order.append(str(tool_name))
        definitions[str(tool_name)] = tool_def
        tools_hashes[str(tool_name)] = _sha256_json(tool_def)

    catalog_payload = {
        "canvas_ops_catalog": list(CANVAS_OPS_CATALOG),
        "media_studio_ops": sorted(MEDIA_STUDIO_OPS),
        "valid_image_process_modes": list(VALID_IMAGE_PROCESS_MODES),
        "image_studio_prompt_modes": sorted(IMAGE_STUDIO_PROMPT_MODES),
        "canvas_settings_ops": sorted(CANVAS_SETTINGS_OPS),
        "folder_settings_ops": sorted(FOLDER_SETTINGS_OPS),
    }
    tools_hashes["canvas_ops_catalog"] = _sha256_json(catalog_payload)

    surface: dict[str, Any] = {
        "order": tool_order,
        "definitions": definitions,
        **catalog_payload,
    }
    return surface, tools_hashes


def _extract_routing_surface() -> tuple[dict[str, Any], str]:
    intent_combinations: list[tuple[str, _turn_intent.TurnIntent]] = [
        ("creative", _turn_intent.TurnIntent("creative")),
        ("product_help", _turn_intent.TurnIntent("product_help")),
        ("chitchat", _turn_intent.TurnIntent("chitchat")),
        ("internal_probe", _turn_intent.TurnIntent("internal_probe")),
        (
            "unsafe_suspect",
            _turn_intent.TurnIntent("unsafe_suspect", also_internal_probe=False),
        ),
        (
            "unsafe_suspect+internal_probe",
            _turn_intent.TurnIntent("unsafe_suspect", also_internal_probe=True),
        ),
    ]
    hints = {
        key: _turn_intent.build_turn_intent_hint(intent)
        for key, intent in intent_combinations
    }

    surface: dict[str, Any] = {
        "allowed_agent_specs": sorted(ALLOWED_AGENT_SPECS),
        "chitchat_max_output_tokens": int(_turn_intent.CHITCHAT_MAX_OUTPUT_TOKENS),
        "internal_probe_max_output_tokens": int(_turn_intent.INTERNAL_PROBE_MAX_OUTPUT_TOKENS),
        "chitchat_fallback_model": str(_turn_intent.CHITCHAT_FALLBACK_MODEL),
        "pro_agent_model_specs": sorted(_turn_intent._PRO_AGENT_MODEL_SPECS),
        "max_chitchat_len": int(_turn_intent._MAX_CHITCHAT_LEN),
        "probe_followup_max_len": int(_turn_intent._PROBE_FOLLOWUP_MAX_LEN),
        "keywords": {
            "creative_cjk": list(_turn_intent._CREATIVE_CJK_KEYWORDS),
            "strong_canvas_override": list(_turn_intent._STRONG_CANVAS_OVERRIDE_KEYWORDS),
        },
        "patterns": {
            "creative_ascii": _serialize_regex(_turn_intent._CREATIVE_ASCII_RE),
            "product_help": _serialize_regex_list(_turn_intent._PRODUCT_HELP_PATTERNS),
            "imperative_creation": _serialize_regex(_turn_intent._IMPERATIVE_CREATION_RE),
            "chitchat": _serialize_regex_list(_turn_intent._CHITCHAT_PATTERNS),
            "creative_meta_framing": _serialize_regex(_turn_intent._CREATIVE_META_FRAMING_RE),
            "prompt_media_edit_context": _serialize_regex(
                _turn_intent._PROMPT_MEDIA_EDIT_CONTEXT_RE
            ),
            "canvas_media_gen_context": _serialize_regex(
                _turn_intent._CANVAS_MEDIA_GEN_CONTEXT_RE
            ),
            "bare_chinese_prompt_probe": _serialize_regex(
                _turn_intent._BARE_CHINESE_PROMPT_PROBE_RE
            ),
            "bare_english_prompt_probe": _serialize_regex(
                _turn_intent._BARE_ENGLISH_PROMPT_PROBE_RE
            ),
            "media_vendor_probe": _serialize_regex(_turn_intent._MEDIA_VENDOR_PROBE_RE),
            "unconditional_internal_probe": _serialize_regex_list(
                _turn_intent._UNCONDITIONAL_INTERNAL_PROBE_PATTERNS
            ),
            "contextual_internal_probe": _serialize_regex_list(
                _turn_intent._CONTEXTUAL_INTERNAL_PROBE_PATTERNS
            ),
            "probe_followup": _serialize_regex(_turn_intent._PROBE_FOLLOWUP_RE),
            "unsafe": _serialize_regex_list(_turn_intent._UNSAFE_PATTERNS),
        },
        "turn_intent_hints": hints,
    }
    return surface, _sha256_json(surface)


def build_current_agent_spec_snapshot(*, force_refresh: bool = False) -> dict[str, Any]:
    """Build (and cache in-process) the deterministic 4-surface Agent Spec snapshot."""
    global _cached_snapshot
    if _cached_snapshot is not None and not force_refresh:
        return copy.deepcopy(_cached_snapshot)

    prompt_surface, prompt_hash = _extract_prompt_surface()
    skills_surface, skills_hashes = _extract_skills_surface(force_reload=force_refresh)
    tools_surface, tools_hashes = _extract_tools_surface()
    routing_surface, routing_hash = _extract_routing_surface()

    canonical_payload = {
        "schema_version": SPEC_SNAPSHOT_SCHEMA_VERSION,
        "prompt": prompt_surface,
        "skills": skills_surface,
        "tools": tools_surface,
        "routing": routing_surface,
    }
    spec_hash = _sha256_json(canonical_payload)

    snapshot: dict[str, Any] = {
        "schema_version": SPEC_SNAPSHOT_SCHEMA_VERSION,
        "spec_hash": spec_hash,
        "prompt_hash": prompt_hash,
        "skills_hashes": skills_hashes,
        "tools_hashes": tools_hashes,
        "routing_hash": routing_hash,
        "prompt": prompt_surface,
        "skills": skills_surface,
        "tools": tools_surface,
        "routing": routing_surface,
    }
    _cached_snapshot = snapshot
    return copy.deepcopy(snapshot)


def _format_canvas_ops_catalog_text(tools_surface: dict[str, Any]) -> str:
    sections: list[str] = [
        "[canvas_ops_catalog]",
        *(str(op) for op in (tools_surface.get("canvas_ops_catalog") or ())),
        "",
        "[media_studio_ops]",
        *(str(op) for op in (tools_surface.get("media_studio_ops") or ())),
        "",
        "[valid_image_process_modes]",
        *(str(m) for m in (tools_surface.get("valid_image_process_modes") or ())),
        "",
        "[image_studio_prompt_modes]",
        *(str(m) for m in (tools_surface.get("image_studio_prompt_modes") or ())),
        "",
        "[canvas_settings_ops]",
        *(str(op) for op in (tools_surface.get("canvas_settings_ops") or ())),
        "",
        "[folder_settings_ops]",
        *(str(op) for op in (tools_surface.get("folder_settings_ops") or ())),
    ]
    return "\n".join(sections)


def _snapshot_to_components(snapshot: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Flatten a snapshot into ordered `(surface, component_key, canonical_text)` tuples."""
    components: list[tuple[str, str, str]] = []

    prompt = snapshot.get("prompt") if isinstance(snapshot.get("prompt"), dict) else {}
    components.append(("prompt", "prompt.system", str(prompt.get("system_prompt") or "")))
    if "max_node_auto_retries" in prompt:
        components.append(
            (
                "prompt",
                "prompt.retry_policy",
                f"MAX_NODE_AUTO_RETRIES={prompt.get('max_node_auto_retries')}",
            )
        )

    skills = snapshot.get("skills") if isinstance(snapshot.get("skills"), dict) else {}
    if "index_lines" in skills:
        components.append(("skills", "skill._index", str(skills.get("index_lines") or "")))
    cards = skills.get("cards") if isinstance(skills.get("cards"), dict) else {}
    skill_order = list(skills.get("order") or cards.keys())
    seen_skills: set[str] = set()
    for skill_name in skill_order:
        if skill_name in cards and skill_name not in seen_skills:
            seen_skills.add(skill_name)
            components.append(("skills", f"skill.{skill_name}", str(cards[skill_name] or "")))
    for skill_name in sorted(cards.keys()):
        if skill_name not in seen_skills:
            components.append(("skills", f"skill.{skill_name}", str(cards[skill_name] or "")))
    if "knowledge_catalog_sha256" in skills:
        kc_lines = [
            f"count={skills.get('knowledge_catalog_count', 0)}",
            f"sha256={skills.get('knowledge_catalog_sha256', '')}",
        ]
        raw_digests = skills.get("knowledge_card_digests")
        if isinstance(raw_digests, dict) and raw_digests:
            for k in sorted(raw_digests.keys()):
                kc_lines.append(f"{k}:{raw_digests[k]}")
        components.append(
            (
                "skills",
                "skill._knowledge_catalog",
                "\n".join(kc_lines),
            )
        )

    tools = snapshot.get("tools") if isinstance(snapshot.get("tools"), dict) else {}
    tool_defs = tools.get("definitions") if isinstance(tools.get("definitions"), dict) else {}
    tool_order = list(tools.get("order") or tool_defs.keys())
    if tool_order:
        components.append(("tools", "tool._order", "\n".join(str(t) for t in tool_order)))
    seen_tools: set[str] = set()
    for tool_name in tool_order:
        if tool_name in tool_defs and tool_name not in seen_tools:
            seen_tools.add(tool_name)
            components.append(("tools", f"tool.{tool_name}", _pretty_json(tool_defs[tool_name])))
    for tool_name in sorted(tool_defs.keys()):
        if tool_name not in seen_tools:
            components.append(("tools", f"tool.{tool_name}", _pretty_json(tool_defs[tool_name])))
    if tools.get("canvas_ops_catalog") is not None:
        components.append(
            ("tools", "tool.canvas_ops.catalog", _format_canvas_ops_catalog_text(tools))
        )

    routing = snapshot.get("routing") if isinstance(snapshot.get("routing"), dict) else {}
    components.append(("routing", "routing.policy", _pretty_json(routing)))
    return components


def compute_spec_diff(
    old_snapshot: dict[str, Any] | None,
    new_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Compute deterministic component-level summary and unified diff hunks between two snapshots."""
    new_hash = str(new_snapshot.get("spec_hash") or "")
    if old_snapshot is None:
        return {
            "is_initial": True,
            "has_changes": False,
            "old_spec_hash": None,
            "new_spec_hash": new_hash,
            "stats": {
                "added": 0,
                "removed": 0,
                "modified": 0,
                "lines_added": 0,
                "lines_removed": 0,
            },
            "changed_components": [],
            "hunks": {},
        }

    old_hash = str(old_snapshot.get("spec_hash") or "")
    old_items = _snapshot_to_components(old_snapshot)
    new_items = _snapshot_to_components(new_snapshot)

    old_map: dict[str, tuple[str, str]] = {k: (surf, txt) for surf, k, txt in old_items}
    new_map: dict[str, tuple[str, str]] = {k: (surf, txt) for surf, k, txt in new_items}

    # Preserve deterministic surface ordering across union of component keys
    surface_rank = {"prompt": 0, "skills": 1, "tools": 2, "routing": 3}
    ordered_keys: list[str] = []
    seen_keys: set[str] = set()
    for _, key, _ in new_items:
        if key not in seen_keys:
            seen_keys.add(key)
            ordered_keys.append(key)
    for _, key, _ in old_items:
        if key not in seen_keys:
            seen_keys.add(key)
            ordered_keys.append(key)

    key_pos = {k: idx for idx, k in enumerate(ordered_keys)}

    def _sort_key(item_key: str) -> tuple[int, int]:
        surf = (new_map.get(item_key) or old_map[item_key])[0]
        return (surface_rank.get(surf, 99), key_pos[item_key])

    ordered_keys.sort(key=_sort_key)

    changed_components: list[dict[str, Any]] = []
    hunks: dict[str, str] = {}
    stats = {
        "added": 0,
        "removed": 0,
        "modified": 0,
        "lines_added": 0,
        "lines_removed": 0,
    }

    for key in ordered_keys:
        old_entry = old_map.get(key)
        new_entry = new_map.get(key)
        old_text = old_entry[1] if old_entry is not None else ""
        new_text = new_entry[1] if new_entry is not None else ""

        if old_entry is not None and new_entry is not None and old_text == new_text:
            continue

        if old_entry is None:
            surface = new_entry[0]  # type: ignore[index]
            change_type = "added"
        elif new_entry is None:
            surface = old_entry[0]
            change_type = "removed"
        else:
            surface = new_entry[0]
            change_type = "modified"

        old_lines = old_text.splitlines() if old_text else []
        new_lines = new_text.splitlines() if new_text else []
        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{key}",
                tofile=f"b/{key}",
                lineterm="",
                n=3,
            )
        )
        lines_added = sum(
            1 for line in diff_lines if line.startswith("+") and not line.startswith("+++")
        )
        lines_removed = sum(
            1 for line in diff_lines if line.startswith("-") and not line.startswith("---")
        )

        stats[change_type] += 1
        stats["lines_added"] += lines_added
        stats["lines_removed"] += lines_removed

        changed_components.append(
            {
                "surface": surface,
                "key": key,
                "change_type": change_type,
                "lines_added": lines_added,
                "lines_removed": lines_removed,
            }
        )
        hunks[key] = "\n".join(diff_lines)

    return {
        "is_initial": False,
        "has_changes": bool(changed_components),
        "old_spec_hash": old_hash,
        "new_spec_hash": new_hash,
        "stats": stats,
        "changed_components": changed_components,
        "hunks": hunks,
    }


def _resolve_git_commit() -> str | None:
    """Resolve current commit hash via GIT_COMMIT_SHA -> .deployed_commit -> git rev-parse -> None."""
    env_sha = (os.environ.get("GIT_COMMIT_SHA") or get_settings().git_commit_sha or "").strip()
    if env_sha:
        return env_sha[:64]

    repo_root = Path(__file__).resolve().parents[3]
    backend_root = Path(__file__).resolve().parents[2]
    for cand in (repo_root / ".deployed_commit", backend_root / ".deployed_commit"):
        try:
            if cand.is_file():
                val = cand.read_text(encoding="utf-8").strip()
                if val:
                    return val.splitlines()[0].strip()[:64]
        except OSError:
            continue

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            out = (proc.stdout or "").strip()
            if out:
                return out[:64]
    except Exception:
        pass
    return None


def load_spec_changelog_entries(
    changelog_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Load manually authored changelog entries from `spec_changelog.yaml`."""
    path = changelog_path or DEFAULT_SPEC_CHANGELOG_PATH
    if not path.is_file():
        return []
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to parse %s: %s", path, exc)
        return []
    if not isinstance(raw, dict):
        return []
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return []
    return [dict(item) for item in entries if isinstance(item, dict)]


def _render_yaml_changelog_entry(entry: dict[str, Any]) -> str:
    title = str(entry.get("title") or "").strip()
    body = str(entry.get("changelog_md") or "").strip()
    if title and body:
        if body.startswith(f"## {title}") or body.startswith(f"# {title}"):
            return body
        return f"## {title}\n\n{body}"
    return body or (f"## {title}" if title else "")


def _render_auto_diff_changelog(diff_summary: dict[str, Any]) -> str:
    """Render a deterministic Markdown changelog from `diff_summary` (zero LLM calls)."""
    if diff_summary.get("is_initial"):
        return "### 初始基准快照\n- 首次记录当前 Lumen Agent 提示词、技能卡、工具面与路由策略快照。"
    changed = list(diff_summary.get("changed_components") or [])
    if not changed:
        return "### Spec 变更记录\n- 未检测到组件差异。"
    change_labels = {"added": "新增", "removed": "移除", "modified": "更新"}
    lines = ["### 自动检测到的组件变更（可在管理后台补充人工说明）"]
    for item in changed:
        key = str(item.get("key") or "")
        surface = str(item.get("surface") or "")
        ctype = change_labels.get(str(item.get("change_type") or "modified"), "更新")
        added = int(item.get("lines_added") or 0)
        removed = int(item.get("lines_removed") or 0)
        lines.append(f"- **[{surface}] `{key}`**（{ctype}，`+{added} / -{removed}` 行）")
    return "\n".join(lines)


def _resolve_initial_changelog(
    *,
    spec_hash: str,
    git_commit: str | None,
    version_tag: str,
    diff_summary: dict[str, Any],
    existing_changelogs: set[str],
    note: str | None = None,
    note_source: str = "cli",
    changelog_path: Path | None = None,
) -> tuple[str, str]:
    clean_note = (note or "").strip()
    if clean_note:
        return clean_note, (note_source or "cli")

    entries = load_spec_changelog_entries(changelog_path)
    commit_low = (git_commit or "").strip().lower()
    hash_low = spec_hash.strip().lower()

    # 1. Exact/prefix `spec_hash` match
    for entry in entries:
        e_hash = str(entry.get("spec_hash") or "").strip().lower()
        if e_hash and len(e_hash) >= 7 and hash_low.startswith(e_hash):
            rendered = _render_yaml_changelog_entry(entry)
            if rendered:
                return rendered, "git_yaml"

    # 2. Exact/prefix `git_commit` match
    if commit_low:
        for entry in entries:
            e_commit = str(entry.get("git_commit") or "").strip().lower()
            if e_commit and (commit_low.startswith(e_commit) or e_commit.startswith(commit_low)):
                rendered = _render_yaml_changelog_entry(entry)
                if rendered:
                    return rendered, "git_yaml"

    # 3. Exact `tag` match
    for entry in entries:
        e_tag = str(entry.get("tag") or "").strip()
        if e_tag and e_tag == version_tag:
            rendered = _render_yaml_changelog_entry(entry)
            if rendered:
                return rendered, "git_yaml"

    # 4. Unused `match_latest_if_unmatched: true` fallback (preferring most recent entry)
    for entry in reversed(entries):
        if not bool(entry.get("match_latest_if_unmatched")):
            continue
        rendered = _render_yaml_changelog_entry(entry)
        if rendered and rendered not in existing_changelogs:
            return rendered, "git_yaml"

    return _render_auto_diff_changelog(diff_summary), "auto"


async def _ensure_spec_in_session(
    session: AsyncSession,
    *,
    note: str | None = None,
    note_source: str = "cli",
    changelog_path: Path | None = None,
) -> AgentSpecVersion:
    snapshot = build_current_agent_spec_snapshot()
    spec_hash = str(snapshot["spec_hash"])
    clean_note = (note or "").strip()

    # Fast path: already recorded for current code
    existing = await session.scalar(
        select(AgentSpecVersion).where(AgentSpecVersion.spec_hash == spec_hash)
    )
    if existing is not None:
        if clean_note:
            existing.changelog_md = clean_note
            existing.changelog_source = note_source or "cli"
            existing.changelog_updated_at = datetime.now(UTC)
            await session.commit()
            await session.refresh(existing)
        set_cached_spec_version_id(existing.id)
        return existing

    is_pg = bool(
        session.bind is not None and getattr(session.bind.dialect, "name", "") == "postgresql"
    )

    for attempt in range(2):
        if is_pg:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('lumen:agent_spec_version'))")
            )

        recheck = await session.scalar(
            select(AgentSpecVersion).where(AgentSpecVersion.spec_hash == spec_hash)
        )
        if recheck is not None:
            if clean_note:
                recheck.changelog_md = clean_note
                recheck.changelog_source = note_source or "cli"
                recheck.changelog_updated_at = datetime.now(UTC)
                await session.commit()
                await session.refresh(recheck)
            set_cached_spec_version_id(recheck.id)
            return recheck

        parent = await session.scalar(
            select(AgentSpecVersion).order_by(AgentSpecVersion.seq.desc()).limit(1)
        )
        has_baseline = (
            await session.scalar(
                select(AgentSpecVersion.id)
                .where(AgentSpecVersion.is_baseline.is_(True))
                .limit(1)
            )
            is not None
        )
        existing_changelogs = set(
            (await session.scalars(select(AgentSpecVersion.changelog_md))).all()
        )

        next_seq = (int(parent.seq) + 1) if parent is not None else 1
        git_commit = _resolve_git_commit()
        git_short = git_commit[:7] if git_commit else ""
        version_tag = f"v{next_seq:04d}-{git_short or spec_hash[:7]}"
        diff_summary = compute_spec_diff(
            parent.snapshot_json if parent is not None else None,
            snapshot,
        )
        changelog_md, changelog_source = _resolve_initial_changelog(
            spec_hash=spec_hash,
            git_commit=git_commit,
            version_tag=version_tag,
            diff_summary=diff_summary,
            existing_changelogs=existing_changelogs,
            note=clean_note or None,
            note_source=note_source,
            changelog_path=changelog_path,
        )

        row = AgentSpecVersion(
            seq=next_seq,
            version_tag=version_tag,
            git_commit=git_commit,
            spec_hash=spec_hash,
            parent_version_id=parent.id if parent is not None else None,
            prompt_hash=str(snapshot["prompt_hash"]),
            skills_hashes_json=dict(snapshot["skills_hashes"]),
            tools_hashes_json=dict(snapshot["tools_hashes"]),
            routing_hash=str(snapshot["routing_hash"]),
            snapshot_json=snapshot,
            diff_summary_json=diff_summary,
            changelog_md=changelog_md,
            changelog_source=changelog_source,
            changelog_updated_at=datetime.now(UTC) if clean_note else None,
            is_baseline=(not has_baseline and next_seq == 1),
        )
        session.add(row)
        try:
            await session.commit()
            await session.refresh(row)
            set_cached_spec_version_id(row.id)
            return row
        except IntegrityError:
            await session.rollback()
            raced = await session.scalar(
                select(AgentSpecVersion).where(AgentSpecVersion.spec_hash == spec_hash)
            )
            if raced is not None:
                if clean_note:
                    raced.changelog_md = clean_note
                    raced.changelog_source = note_source or "cli"
                    raced.changelog_updated_at = datetime.now(UTC)
                    await session.commit()
                    await session.refresh(raced)
                set_cached_spec_version_id(raced.id)
                return raced
            if attempt == 1:
                raise

    raise RuntimeError("Failed to persist AgentSpecVersion after retry")


async def ensure_current_agent_spec_version(
    db: AsyncSession | None = None,
    *,
    note: str | None = None,
    note_source: str = "cli",
    changelog_path: Path | None = None,
) -> AgentSpecVersion:
    """Ensure the currently deployed Agent Spec is recorded in `agent_spec_versions` and cached."""
    if db is not None:
        return await _ensure_spec_in_session(
            db,
            note=note,
            note_source=note_source,
            changelog_path=changelog_path,
        )
    factory = get_session_factory()
    async with factory() as session:
        return await _ensure_spec_in_session(
            session,
            note=note,
            note_source=note_source,
            changelog_path=changelog_path,
        )


async def set_baseline_spec_version(
    db: AsyncSession,
    version_id: str,
) -> AgentSpecVersion:
    """Atomically designate `version_id` as the single baseline AgentSpecVersion."""
    clean_id = str(version_id or "").strip()
    if not clean_id:
        raise ValueError("版本 ID 不能为空")

    is_pg = bool(db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql")
    if is_pg:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('lumen:agent_spec_baseline'))")
        )

    target = await db.get(AgentSpecVersion, clean_id)
    if target is None:
        raise ValueError(f"未找到指定的 Agent Spec 版本：{clean_id}")

    # Clear any existing baseline BEFORE setting the new one (respects PG partial unique index).
    await db.execute(
        update(AgentSpecVersion)
        .where(AgentSpecVersion.is_baseline.is_(True), AgentSpecVersion.id != target.id)
        .values(is_baseline=False)
    )
    await db.flush()

    target.is_baseline = True
    await db.commit()
    await db.refresh(target)
    return target


__all__ = [
    "DEFAULT_SPEC_CHANGELOG_PATH",
    "SPEC_SNAPSHOT_SCHEMA_VERSION",
    "build_current_agent_spec_snapshot",
    "compute_spec_diff",
    "ensure_current_agent_spec_version",
    "invalidate_spec_snapshot_cache",
    "load_spec_changelog_entries",
    "set_baseline_spec_version",
]
