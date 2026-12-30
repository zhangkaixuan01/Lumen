"""Unified AI-Native Canvas Agent builder & step telemetry emitter."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic_ai import Agent

from app.agents.deps import AgentDeps
from app.agents.prompt import CANVAS_AGENT_SYSTEM_PROMPT, MAX_NODE_AUTO_RETRIES
from app.agents.tools import register_canvas_agent_tools
from app.core.database import get_session_factory
from app.core.events import CanvasEvent
from app.core.redis import is_node_locked, publish_canvas_event
from app.providers import ModelRegistry
from app.providers.deepseek import normalize_deepseek_effort

__all__ = [
    "CANVAS_AGENT_SYSTEM_PROMPT",
    "MAX_NODE_AUTO_RETRIES",
    "_emit_step",
    "build_unified_canvas_agent",
    "get_session_factory",
    "is_node_locked",
    "publish_canvas_event",
]


async def _safe_publish(canvas_id: str, event: CanvasEvent) -> None:
    try:
        await publish_canvas_event(canvas_id, event)
    except Exception:
        pass


async def _emit_step(
    deps: AgentDeps,
    *,
    tool: str,
    summary: str,
    node_ids: list[str] | None = None,
    status: str = "done",
    cursor_pos: dict[str, float] | None = None,
    step_id: int | None = None,
    tool_call_id: str | None = None,
) -> int:
    completed_map = getattr(deps, "completed_tool_step_ids", None)
    if step_id is None and tool_call_id:
        if tool_call_id in deps.active_tool_step_ids:
            step_id = deps.active_tool_step_ids.pop(tool_call_id)
        elif isinstance(completed_map, dict) and tool_call_id in completed_map:
            step_id = completed_map[tool_call_id]
    elif step_id is not None and tool_call_id and status != "running":
        deps.active_tool_step_ids.pop(tool_call_id, None)
    if step_id is None:
        deps.step_counter += 1
        step_id = deps.step_counter
    attempt = str(getattr(deps, "lease_epoch", None) or "")
    item = {
        "step": step_id,
        **({"attempt": int(attempt)} if attempt.isdecimal() else {}),
        "tool": tool,
        "summary": summary,
        "node_ids": list(node_ids or []),
        "status": status,
        "timestamp": datetime.now(UTC).isoformat(),
    }
    for idx, existing in enumerate(deps.steps):
        if int(existing.get("step") or -1) == step_id:
            if (
                existing.get("status") in ("done", "error")
                and status == "running"
                and existing.get("attempt") == item.get("attempt")
            ):
                return step_id
            deps.steps[idx] = item
            break
    else:
        deps.steps.append(item)
    if tool_call_id:
        if status == "running":
            deps.active_tool_step_ids[tool_call_id] = step_id
        elif isinstance(completed_map, dict):
            completed_map[tool_call_id] = step_id
    event_data = {"run_id": deps.run_id, **item, "cursor_pos": cursor_pos}
    await _safe_publish(
        deps.canvas_id,
        CanvasEvent(
            type="agent.step",
            canvas_id=deps.canvas_id,
            run_id=deps.run_id or None,
            thread_id=deps.thread_id,
            data=event_data,
        ),
    )
    return step_id


_EVOLVING_EFFORT_MAP: dict[str, str] = {
    "minimal": "minimal",
    "low": "low",
    "fast": "low",
    "auto": "medium",
    "medium": "medium",
    "high": "high",
    "expert": "high",
    "xhigh": "xhigh",
    "max": "max",
    "ultra": "max",
}


def thinking_settings(provider: str, model_id: str, thinking_effort: str | None) -> dict[str, Any]:
    """Keep initial and live-steered model settings on the same provider policy."""
    raw_eff = (thinking_effort or "").strip().lower()
    is_disabled_eff = raw_eff in ("none", "off", "disabled")
    effort = "none" if is_disabled_eff else normalize_deepseek_effort(thinking_effort)
    model_settings: dict[str, Any] = {}
    if provider == "deepseek":
        model_settings["openai_reasoning_effort"] = effort
    elif provider == "volcengine":
        low_mid = (model_id or "").lower()
        if effort == "none":
            extra_body: dict[str, Any] = {"thinking": {"type": "disabled"}}
        elif "doubao-seed-evolving" in low_mid or "seed-evolving" in low_mid:
            mapped_eff = _EVOLVING_EFFORT_MAP.get(raw_eff, effort)
            extra_body = {
                "thinking": {"type": "enabled"},
                "reasoning_effort": mapped_eff,
            }
        elif "doubao-seed-2" in low_mid:
            extra_body = {
                "thinking": {"type": "enabled"},
                "reasoning_effort": "high" if effort in ("high", "max") else "low",
            }
        else:
            extra_body = {"thinking": {"type": "enabled"}}
        model_settings["extra_body"] = extra_body
    return model_settings


def build_unified_canvas_agent(
    models: ModelRegistry,
    *,
    model_spec: str | None = None,
    thinking_effort: str | None = None,
    web_search: bool = False,
    user_cache_key: str | None = None,
    override_model: Any = None,
    max_output_tokens: int | None = None,
    disable_tools: bool = False,
) -> Agent[AgentDeps, str]:
    """Build the unified Canvas Agent with 13 invariant tools (preserving DeepSeek KV prefix cache).

    `max_output_tokens` caps every model request of this turn (used for off-topic chit-chat routing);
    it never touches Zone-1 instructions or tool schemas, so the KV prefix cache stays intact.
    """
    del web_search  # Communicated in Zone 4 runtime context, never mutating Zone 1 schemas!
    model_settings: dict[str, Any] = {}
    if override_model is not None:
        ai_model = override_model
    else:
        llm_provider, model_id = models.resolve_agent_llm(model_spec)
        ai_model = llm_provider.build_pydantic_ai_model(model_id)
        model_settings = thinking_settings(llm_provider.provider_name, model_id, thinking_effort)
        if user_cache_key and llm_provider.provider_name == "deepseek":
            model_settings["openai_user"] = user_cache_key[:128]
    if max_output_tokens and max_output_tokens > 0:
        model_settings["max_tokens"] = int(max_output_tokens)
    if disable_tools:
        # Keep Zone-1 tool declarations invariant for KV cache while hard-blocking tool invocation
        model_settings["tool_choice"] = "none"

    agent: Agent[AgentDeps, str] = Agent(
        model=ai_model,
        deps_type=AgentDeps,
        output_type=str,
        instructions=CANVAS_AGENT_SYSTEM_PROMPT,
        model_settings=model_settings or None,  # type: ignore[arg-type]
        retries=2,
    )
    register_canvas_agent_tools(agent)
    return agent
