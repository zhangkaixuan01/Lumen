"""Freeze the executable inputs of one eval batch and bind reviews to its trials."""

from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ScalarSelect

from app.models.evals import EvalCase, EvalRun, EvalTrialResult

# Explicit allowlist: no relationships, reviewer data, service configuration or audit source metadata.
_FIELDS = (
    "id",
    "case_key",
    "suite",
    "title",
    "source",
    "is_active",
    "ui_active_override",
    "description",
    "tags_json",
    "severity",
    "execution_mode",
    "default_trials",
    "run_config_json",
    "initial_canvas_json",
    "turns_json",
    "lifecycle_hooks_json",
    "code_checks_json",
    "judge_rubric_json",
)


def trial_case_id(case: EvalCase) -> ScalarSelect[str]:
    """Resolve the optional FK inside INSERT. A deleted or recreated case has no live link."""
    return (
        select(EvalCase.id)
        .where(EvalCase.id == case.id, EvalCase.case_key == case.case_key)
        .with_for_update(read=True, key_share=True)
        .scalar_subquery()
    )


def freeze_cases(rows: Iterable[EvalCase]) -> dict[str, dict[str, Any]]:
    return {row.case_key: {k: deepcopy(getattr(row, k)) for k in _FIELDS} for row in rows}


async def frozen_cases(db: AsyncSession, run: EvalRun) -> dict[str, EvalCase] | None:
    """Load only on execution/comparison. Legacy batches have no persisted input snapshot."""
    snapshot = await db.scalar(select(EvalRun.case_snapshot_json).where(EvalRun.id == run.id))
    if snapshot is None:
        return None
    keys = list(run.case_keys_json or [])
    if not isinstance(snapshot, dict) or not keys or len(keys) != len(snapshot) or set(keys) != set(snapshot):
        raise ValueError("Incomplete evaluation case snapshot")
    result = {}
    for key in keys:
        data = snapshot[key]
        if (
            not isinstance(data, dict)
            or data.get("case_key") != key
            or not data.get("id")
            or not all(k in data for k in _FIELDS)
        ):
            raise ValueError("Invalid evaluation case snapshot")
        result[key] = EvalCase(**{k: data[k] for k in _FIELDS})
    return result


async def comparison_cases(
    db: AsyncSession, keys: Iterable[str], baseline: EvalRun | None, candidate: EvalRun
) -> dict[str, EvalCase]:
    """Display the candidate's frozen metadata, then baseline-only cases, then legacy cases."""
    remaining = set(keys)
    result = {}
    for run in (candidate, baseline):
        if run is None or not remaining:
            continue
        frozen = await frozen_cases(db, run)
        if frozen is not None:
            result.update((key, frozen[key]) for key in remaining.intersection(frozen))
            remaining.difference_update(frozen)
    if remaining:
        rows = await db.scalars(select(EvalCase).where(EvalCase.case_key.in_(remaining)))
        result.update((row.case_key, row) for row in rows)
    return result


async def review_matches_run(db: AsyncSession, run: EvalRun | None, key: str, trial_id: str | None) -> bool:
    if run is None:
        return not trial_id
    if not trial_id and key in (run.case_keys_json or []):
        return True
    trial = select(EvalTrialResult.id).where(
        EvalTrialResult.eval_run_id == run.id,
        EvalTrialResult.case_key_snapshot == key,
    )
    if trial_id:
        trial = trial.where(EvalTrialResult.id == trial_id)
    return await db.scalar(trial.limit(1)) is not None
