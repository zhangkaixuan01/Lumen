"""Settings follow the consumed user instruction, not the initial run trigger."""

from collections.abc import Iterable
from typing import Any

from app.agents.deps import AgentDeps, normalize_generation_mode


def steer_preferences(items: Iterable[dict[str, Any]]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for item in items:
        if isinstance(item.get("turn_binding"), dict):
            values["turn_binding"] = item["turn_binding"]
        for key in ("thinking_effort", "media_tier"):
            if value := str(item.get(key) or "").strip():
                values[key] = value
        if item.get("generation_mode"):
            values["generation_mode"] = normalize_generation_mode(item["generation_mode"])
        if item.get("web_search") is not None:
            values["web_search"] = bool(item["web_search"])
        connectors = item.get("mcp_connector_ids")
        if isinstance(connectors, list):
            values["mcp_connector_ids"] = [str(x).strip() for x in connectors if str(x or "").strip()][:10]
    return values


def apply_steer_preferences(deps: AgentDeps, items: list[dict[str, Any]]) -> None:
    for key, value in steer_preferences(items).items():
        setattr(deps, "web_search_enabled" if key == "web_search" else key, value)


def unique_steers(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("message_id") or "").strip()
        if mid and mid in seen:
            continue
        seen.add(mid)
        result.append(item)
    return result


def claim_steers(state: dict[str, Any], *, recover: bool) -> list[dict[str, Any]]:
    """Move queued instructions to durable in-flight storage, replay prior claims only on resume."""
    prior = unique_steers(state.get("in_flight_steers") or [])
    merged = unique_steers([*prior, *(state.get("queued_steers") or [])])
    claimed = merged if recover else merged[len(prior) :]
    state["queued_steers"] = []
    state["in_flight_steers"] = merged
    preferences = steer_preferences(claimed)
    if preferences:
        state["run_config"] = {**(state.get("run_config") or {}), **preferences}
        if "mcp_connector_ids" in preferences:
            state.pop("mcp_connector_ids", None)
    return claimed
