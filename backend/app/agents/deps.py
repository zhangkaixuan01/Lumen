"""Dependency injection & per-run mutable state container for the Unified Canvas Agent."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import AliasRegistry
from app.agents.execution_scope import ExecutionScope
from app.agents.history_search import HistoryRankings
from app.providers import ModelRegistry
from app.storage import StorageProvider


def normalize_generation_mode(raw: Any, *, default: str = "smart") -> Literal["manual", "smart", "auto"]:
    """Fail-closed generation_mode normalizer (`manual` | `smart` | `auto`, defaulting to `smart`)."""
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("manual", "smart", "auto"):
            return s  # type: ignore[return-value]
    return default if default in ("manual", "smart", "auto") else "smart"  # type: ignore[return-value]


@dataclass
class RunCostTracker:
    budget_cny: float | None = None
    llm_cny: float = 0.0
    generation_cny: float = 0.0
    tools_cny: float = 0.0
    reserved_cny: float = 0.0
    has_unpriced: bool = False
    cost_basis: str = "estimated"
    auxiliary_cny: float = 0.0
    unaudited_llm_cny: float = 0.0

    @property
    def spent_cny(self) -> float:
        return round(self.llm_cny + self.generation_cny + self.tools_cny, 6)

    @property
    def displayed_spend(self) -> str:
        amount = self.spent_cny
        return f"{amount:.6f}".rstrip("0") if 0 < amount < 0.01 else f"{amount:.2f}"

    @property
    def committed_cny(self) -> float:
        return round(self.spent_cny + self.reserved_cny, 6)

    @property
    def remaining_cny(self) -> float | None:
        if self.budget_cny is None:
            return None
        return round(max(0.0, self.budget_cny - self.committed_cny), 6)

    def can_spend(self, amount_cny: float) -> bool:
        if self.budget_cny is None:
            return True
        return (self.committed_cny + max(0.0, amount_cny)) <= (self.budget_cny + 1e-6)

    def is_exhausted(self) -> bool:
        if self.budget_cny is None:
            return False
        return self.committed_cny >= (self.budget_cny - 1e-6)

    def to_dict(self) -> dict[str, Any]:
        return {
            "spent_cny": round(self.spent_cny, 6),
            "reserved_cny": round(self.reserved_cny, 6),
            "budget_cny": self.budget_cny,
            "breakdown": {
                "llm": round(self.llm_cny, 6),
                "generation": round(self.generation_cny, 6),
                "tools": round(self.tools_cny, 6),
            },
            "has_unpriced": self.has_unpriced,
            "cost_basis": self.cost_basis,
            "auxiliary_cny": self.auxiliary_cny,
            "unaudited_llm_cny": self.unaudited_llm_cny,
        }

    @classmethod
    def from_run_state(cls, state: dict[str, Any], *, fallback_budget: float | None = None) -> RunCostTracker:
        """A legacy reconciliation may have written a null limit despite a capped launch."""
        config = state.get("run_config") or {}
        raw_limit = config.get("budget_cny")
        tracker = cls.from_dict(state.get("cost"), fallback_budget=None if "budget_cny" in config else fallback_budget)
        if tracker.budget_cny is None and raw_limit is not None and float(raw_limit) > 0:
            tracker.budget_cny = float(raw_limit)
        return tracker

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, fallback_budget: float | None = None) -> RunCostTracker:
        d = dict(data or {})
        bd = dict(d.get("breakdown") or {})
        budget = d.get("budget_cny") if "budget_cny" in d else fallback_budget
        raw_llm = bd.get("llm") if bd.get("llm") is not None else d.get("llm_cny")
        raw_gen = bd.get("generation") if bd.get("generation") is not None else d.get("generation_cny")
        raw_tools = bd.get("tools") if bd.get("tools") is not None else d.get("tools_cny")
        return cls(
            budget_cny=float(budget) if budget is not None else None,
            llm_cny=float(raw_llm or 0.0),
            generation_cny=float(raw_gen or 0.0),
            tools_cny=float(raw_tools or 0.0),
            reserved_cny=float(d.get("reserved_cny") or 0.0),
            has_unpriced=bool(d.get("has_unpriced", False)),
            cost_basis=str(d.get("cost_basis") or "estimated"),
            auxiliary_cny=float(d.get("auxiliary_cny") or 0.0),
            unaudited_llm_cny=float(d.get("unaudited_llm_cny") or 0.0),
        )


@dataclass
class AgentDeps:
    canvas_id: str
    db: AsyncSession
    models: ModelRegistry
    storage: StorageProvider

    # Run identity & requester isolation
    run_id: str = ""
    lease_epoch: int | str | None = None
    thread_id: str | None = None
    requester_user_id: str | None = None
    client_id: str | None = None
    agent_model: str = "deepseek-flash"
    thinking_effort: str = "auto"
    web_search_enabled: bool = False
    mcp_connector_ids: list[str] | None = None
    mcp_tool_calls_count: int = 0
    generation_mode: str = "smart"  # manual | smart (confirm before generate) | auto
    media_tier: str = "auto"  # auto | economy | quality
    allow_sandbox: bool = False
    learn_from_generations: bool = True
    latest_user_text: str = ""
    tool_steer_receipts: dict[str, str] = field(default_factory=dict)
    goal: str = ""

    # Live context inputs
    selected_node_ids: list[str] = field(default_factory=list)
    focused_node_ids: list[str] = field(default_factory=list)
    explicit_character_ids: list[str] = field(default_factory=list)
    explicit_style_card_ids: list[str] = field(default_factory=list)
    bb_injected_style_ids: list[str] = field(default_factory=list)
    character_cards: list[dict[str, Any]] = field(default_factory=list)
    point_anchor: dict[str, float] | None = None
    spatial_annotations: list[dict[str, Any]] = field(default_factory=list)
    assigned_comment_ids: list[str] = field(default_factory=list)
    attachments: list[dict[str, Any]] = field(default_factory=list)
    viewport_rect: dict[str, float] | None = None
    active_node_ids: set[str] = field(default_factory=set)

    # Mutable state persisted across steps / suspend-resume
    aliases: AliasRegistry = field(default_factory=AliasRegistry)
    changeset: list[dict[str, Any]] = field(default_factory=list)
    removed_changeset_task_ids: set[str] = field(default_factory=set)
    executed_tool_calls: dict[str, str] = field(default_factory=dict)  # tool_call_id -> result (idempotency)
    loaded_skills: set[str] = field(default_factory=set)  # Per-AgentRun loaded skill dedup (cleared on compaction)
    steps: list[dict[str, Any]] = field(default_factory=list)
    pending_confirmations: list[dict[str, Any]] = field(default_factory=list)
    search_sources: list[dict[str, str]] = field(default_factory=list)
    history_rankings: HistoryRankings = field(default_factory=dict)
    suggestions: list[str] = field(default_factory=list)
    client_actions: list[dict[str, Any]] = field(default_factory=list)
    cost: RunCostTracker = field(default_factory=RunCostTracker)

    # Generation batch tracking inside this Run
    dispatched_generation_batches: int = 0
    unapproved_spent_cny: float = 0.0
    active_generation_task_ids: list[str] = field(default_factory=list)
    delivery_files: list[tuple[str, str]] = field(default_factory=list)
    promised_review_task_ids: list[str] = field(default_factory=list)
    waiting_approval_task_ids: list[str] = field(default_factory=list)
    approval_plan_note: str = ""
    failed_edit_instruction: str = ""
    result_evidence: dict[str, dict[str, str]] = field(default_factory=dict)
    comment_baselines: dict[str, dict[str, Any]] = field(default_factory=dict)
    node_retry_counts: dict[str, int] = field(default_factory=dict)
    node_aesthetic_reroll_counts: dict[str, int] = field(default_factory=dict)
    turn_audio_voice_dispatches: int = 0
    approval_user_locked_models: dict[str, str] = field(default_factory=dict)
    pending_spec_confirmation: bool = False
    prior_turn_was_internal_probe: bool = False
    mid_turn_internal_probe_blocked: bool = False
    mid_turn_guard_intent: dict[str, Any] | None = None

    # Control signals set by tools and read by agent_runner after CallToolsNode
    suspend_reason: str | None = None  # "waiting_generation" | "waiting_approval" | "budget_exhausted" | "cancelled"
    step_counter: int = 0
    active_tool_step_ids: dict[str, int] = field(default_factory=dict)
    completed_tool_step_ids: dict[str, int] = field(default_factory=dict)
    recent_op_signatures: list[str] = field(default_factory=list)
    repeat_tool_key: str = ""
    repeat_tool_count: int = 0
    loop_breaker_triggered: bool = False

    # Ensures parallel `generate` waits for `canvas_ops` in the same model turn to resolve `ref`
    op_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    canvas_ops_in_flight: int = 0
    canvas_ops_idle_event: asyncio.Event = field(default_factory=asyncio.Event)

    execution_scope: tuple[str, ExecutionScope] | None = None
    turn_binding: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.canvas_ops_idle_event.set()
