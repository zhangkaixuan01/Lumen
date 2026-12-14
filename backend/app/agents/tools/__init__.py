"""Register the 13 Unified Canvas Agent tools in deterministic KV-cache-preserving order."""

from __future__ import annotations

from pydantic_ai import Agent

from app.agents.deps import AgentDeps
from app.agents.tools.canvas_tools import canvas_ops, inspect, ui_action
from app.agents.tools.generation_tools import (
    await_generations,
    cancel_generations,
    generate,
)
from app.agents.tools.mcp_tools import mcp_call_tool
from app.agents.tools.memory_tools import revert_run, save_memory
from app.agents.tools.search_tools import web_fetch_tool, web_search_tool
from app.agents.tools.workspace_tools import load_skill, search_workspace


def register_canvas_agent_tools(agent: Agent[AgentDeps, str]) -> None:
    """Register all 13 tools in fixed order so DeepSeek KV prefix cache never invalidates."""
    agent.tool(canvas_ops)
    agent.tool(inspect)
    agent.tool(search_workspace)
    agent.tool(generate)
    agent.tool(await_generations)
    agent.tool(cancel_generations)
    agent.tool(load_skill)
    agent.tool(save_memory)
    agent.tool(revert_run)
    agent.tool(ui_action)
    agent.tool(name="web_search")(web_search_tool)
    agent.tool(name="web_fetch")(web_fetch_tool)
    agent.tool(name="mcp_call")(mcp_call_tool)
