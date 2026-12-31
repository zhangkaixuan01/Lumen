"""Refresh generation facts and the corresponding reply inside the caller's transaction."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import AgentRun
from app.orchestration.generation_outcomes import generation_outcomes
from app.services.run_costs import refresh_run_cost, sync_run_reply_cost


async def sync_cancelled_run(db: AsyncSession, run: AgentRun) -> dict[str, Any]:
    """Caller owns the run lock, commits, then publishes the returned run.cost payload."""
    from app.agents.deps import RunCostTracker

    await db.flush()
    state = dict(run.state or {})
    cost = RunCostTracker.from_dict(state.get("cost"))
    await refresh_run_cost(db, run.id, cost)
    snapshot = cost.to_dict()
    outcomes = await generation_outcomes(db, run.id)
    run.state = {**state, "cost": snapshot, "generation_outcomes": outcomes}
    settlement: dict[str, Any] = {}
    reply_id, _ = await sync_run_reply_cost(db, run, snapshot, settlement=settlement)
    return {
        **snapshot,
        **settlement,
        "run_id": run.id,
        "reply_id": reply_id,
        "reconciled": True,
        "generation_outcomes": outcomes,
    }
