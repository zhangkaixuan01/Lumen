"""Lumen administrative & Agent Evals CLI (`python -m app.cli admin|eval ...`)."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.database import close_db, get_session_factory
from app.models.evals import AgentSpecVersion, EvalCase, EvalRun, EvalTrialResult
from app.models.user import User


async def _set_admin(username: str, is_admin: bool, *, force: bool = False) -> int:
    clean = username.strip()
    if not clean:
        print("Error: username is required.", file=sys.stderr)
        return 1
    async with get_session_factory()() as db:
        user = await db.scalar(select(User).where(func.lower(User.username) == clean.lower()))
        if user is None:
            print(f"Error: user '{clean}' not found.", file=sys.stderr)
            return 1
        if not is_admin and user.is_admin and user.is_active and not force:
            active_admin_count = int(
                (
                    await db.scalar(
                        select(func.count())
                        .select_from(User)
                        .where(User.is_admin.is_(True), User.is_active.is_(True))
                    )
                )
                or 0
            )
            if active_admin_count <= 1:
                print(
                    f"Error: refusing to revoke the last active superadmin '{user.username}'. "
                    "Pass --force to override.",
                    file=sys.stderr,
                )
                return 1
        user.is_admin = is_admin
        await db.commit()
        action = "granted" if is_admin else "revoked"
        print(f"Admin privileges {action} for user '{user.username}' ({user.id}).")
        return 0


async def _list_admins() -> int:
    async with get_session_factory()() as db:
        admins = (
            await db.scalars(select(User).where(User.is_admin.is_(True)).order_by(User.created_at))
        ).all()
        if not admins:
            print("No admin users configured.")
            return 0
        for u in admins:
            print(f"{u.id}\t{u.username}\t{u.nickname}\tactive={u.is_active}")
        return 0


# ---------------------------------------------------------------------------
# Agent Evals & Spec Governance CLI commands
# ---------------------------------------------------------------------------


def _eval_validate() -> int:
    from app.evals.dataset_loader import validate_all_yaml_datasets

    cases, errors = validate_all_yaml_datasets()
    if errors:
        print(f"YAML validation FAILED ({len(errors)} error(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print(f"YAML validation OK: {len(cases)} valid evaluation case(s).")
    return 0


async def _eval_snapshot(note: str | None = None) -> int:
    from app.evals.spec_registry import ensure_current_agent_spec_version

    spec = await ensure_current_agent_spec_version(note=note, note_source="cli")
    print(
        f"Spec snapshot ready: {spec.version_tag} (id={spec.id}, "
        f"hash={spec.spec_hash[:12]}, git={spec.git_commit or '-'}, "
        f"changelog_source={spec.changelog_source})"
    )
    return 0


async def _eval_sync_cases() -> int:
    from app.evals.dataset_loader import sync_git_eval_cases

    async with get_session_factory()() as db:
        stats = await sync_git_eval_cases(db)
    print(
        "Synced Git YAML eval cases: "
        + ", ".join(f"{k}={v}" for k, v in sorted(stats.items()))
    )
    return 0


async def _eval_run(args: argparse.Namespace) -> int:
    from app.evals.dataset_loader import sync_git_eval_cases
    from app.evals.graders import compare_eval_runs
    from app.evals.runner_proc import execute_eval_run
    from app.evals.settings_service import (
        _EVAL_LLM_PROVIDERS,
        _provider_has_credentials,
        normalize_eval_llm_model_spec,
        parse_eval_model_spec,
        resolve_effective_eval_settings,
    )
    from app.evals.spec_registry import ensure_current_agent_spec_version

    suites: list[str] = []
    for raw_s in list(args.suite or []):
        for part in str(raw_s).split(","):
            clean_s = part.strip()
            if clean_s and clean_s not in suites:
                suites.append(clean_s)

    case_keys: list[str] = []
    for raw_c in list(args.case or []):
        for part in str(raw_c).split(","):
            clean_c = part.strip()
            if clean_c and clean_c not in case_keys:
                case_keys.append(clean_c)

    if not suites and not case_keys:
        suites = ["smoke"]

    spec_ver = await ensure_current_agent_spec_version()

    async with get_session_factory()() as db:
        existing_case_cnt = int(
            (await db.scalar(select(func.count()).select_from(EvalCase))) or 0
        )
        if existing_case_cnt == 0:
            await sync_git_eval_cases(db)

        resolved_settings = await resolve_effective_eval_settings(db)
        raw_candidate_model = (
            args.model if args.model is not None else resolved_settings.default_candidate_model
        ) or ""
        try:
            candidate_model = normalize_eval_llm_model_spec(
                raw_candidate_model, field_name="candidate_model"
            )
        except ValueError as exc:
            print(f"Error: invalid candidate model spec: {exc}", file=sys.stderr)
            return 1

        enable_judge = not bool(args.no_judge)
        judge_model: str | None = None
        if enable_judge or args.judge is not None:
            raw_judge_model = (
                args.judge if args.judge is not None else resolved_settings.default_judge_model
            ) or ""
            try:
                normalized_judge = normalize_eval_llm_model_spec(
                    raw_judge_model, field_name="judge_model"
                )
            except ValueError as exc:
                print(f"Error: invalid judge model spec: {exc}", file=sys.stderr)
                return 1
            if enable_judge:
                judge_model = normalized_judge

        cand_prov, cand_mid = parse_eval_model_spec(candidate_model)
        if (
            cand_prov not in _EVAL_LLM_PROVIDERS
            or not cand_mid
            or not _provider_has_credentials(
                cand_prov, resolved_settings.secrets, resolved_settings.endpoints
            )
        ):
            print(
                f"Error: candidate model '{candidate_model}' is missing dedicated eval API credentials "
                "(configure via Admin Evals Settings or EVAL_* env vars).",
                file=sys.stderr,
            )
            return 1
        if enable_judge and judge_model is not None:
            judge_prov, judge_mid = parse_eval_model_spec(judge_model)
            if (
                judge_prov not in _EVAL_LLM_PROVIDERS
                or not judge_mid
                or not _provider_has_credentials(
                    judge_prov, resolved_settings.secrets, resolved_settings.endpoints
                )
            ):
                print(
                    f"Error: judge model '{judge_model}' is missing dedicated eval API credentials "
                    "(configure credentials or pass --no-judge).",
                    file=sys.stderr,
                )
                return 1

        case_stmt = select(EvalCase).where(EvalCase.is_archived.is_(False))
        if case_keys:
            case_stmt = case_stmt.where(EvalCase.case_key.in_(case_keys))
        else:
            case_stmt = case_stmt.where(
                func.coalesce(EvalCase.ui_active_override, EvalCase.is_active).is_(True)
            )
            if suites:
                case_stmt = case_stmt.where(EvalCase.suite.in_(suites))
        matching_cases = list((await db.scalars(case_stmt)).all())
        if not matching_cases:
            target_desc = f"case_keys={case_keys}" if case_keys else f"suites={suites}"
            print(
                f"Error: no active matching eval cases found for {target_desc}. "
                "Check --suite / --case names or run 'python -m app.cli eval sync-cases'.",
                file=sys.stderr,
            )
            return 1
        trials_per_case = max(1, int(args.k or 1))
        concurrency = max(1, min(16, int(args.concurrency or resolved_settings.default_concurrency or 4)))
        max_cost = float(
            args.max_cost
            if args.max_cost is not None
            else resolved_settings.max_cost_cny_per_run
        )
        max_tokens = int(
            args.max_tokens
            if args.max_tokens is not None
            else resolved_settings.max_total_tokens_per_run
        )

        baseline_run_id: str | None = None
        if args.baseline:
            b_arg = str(args.baseline).strip()
            if b_arg == "latest-baseline":
                base_spec = await db.scalar(
                    select(AgentSpecVersion)
                    .where(AgentSpecVersion.is_baseline.is_(True))
                    .order_by(AgentSpecVersion.seq.desc())
                    .limit(1)
                )
                if base_spec is not None:
                    base_run = await db.scalar(
                        select(EvalRun)
                        .where(
                            EvalRun.spec_version_id == base_spec.id,
                            EvalRun.status == "completed",
                        )
                        .order_by(EvalRun.created_at.desc())
                        .limit(1)
                    )
                else:
                    base_run = await db.scalar(
                        select(EvalRun)
                        .where(EvalRun.status == "completed")
                        .order_by(EvalRun.created_at.desc())
                        .limit(1)
                    )
                if base_run is None:
                    print("Warning: no completed baseline EvalRun found for 'latest-baseline'.", file=sys.stderr)
                else:
                    baseline_run_id = base_run.id
            else:
                b_row = await db.get(EvalRun, b_arg)
                if b_row is None:
                    print(f"Error: baseline run '{b_arg}' not found.", file=sys.stderr)
                    return 1
                baseline_run_id = b_row.id

        target_label = ",".join(case_keys) if case_keys else ",".join(suites)
        run_name = (args.name or f"CLI {spec_ver.version_tag} [{target_label}] k={trials_per_case}")[:255]
        run_row = EvalRun(
            name=run_name,
            spec_version_id=spec_ver.id,
            baseline_run_id=baseline_run_id,
            suites_json=suites,
            case_keys_json=case_keys,
            candidate_model_spec=candidate_model,
            judge_model_spec=judge_model,
            enable_judge=enable_judge,
            execution_mode="mock_media",
            trials_per_case=trials_per_case,
            concurrency=concurrency,
            max_cost_cny=Decimal(f"{max_cost:.4f}"),
            max_total_tokens=max_tokens,
            status="queued",
            total_trials=len(matching_cases) * trials_per_case,
        )
        db.add(run_row)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            print(
                "Error: another active EvalRun is already queued or running "
                "(single-active constraint conflict).",
                file=sys.stderr,
            )
            return 1
        run_id = run_row.id

    print(
        f"Starting EvalRun {run_id} (spec={spec_ver.version_tag}, model={candidate_model}, "
        f"judge={judge_model if enable_judge else 'disabled'}, k={trials_per_case}, "
        f"concurrency={concurrency}, max_cost=¥{max_cost:.2f})..."
    )
    rc = await execute_eval_run(run_id, control_redis_url=get_settings().redis_url)

    async with get_session_factory()() as db:
        finished = await db.get(EvalRun, run_id)
        if finished is None:
            print(f"Error: EvalRun {run_id} disappeared.", file=sys.stderr)
            return 1
        sc = (finished.summary_metrics_json or {}).get("scorecard") or {}
        acc = sc.get("accuracy_and_stability") or {}
        craft = sc.get("craft_quality") or {}
        costp = sc.get("cost_and_performance") or {}
        print(
            f"\nRun {finished.id} finished: status={finished.status}\n"
            f"  Trials: {finished.completed_trials}/{finished.total_trials} "
            f"(passed={finished.passed_trials}, failed={finished.failed_trials}, "
            f"judge_errors={finished.judge_error_count})\n"
            f"  Strict All-Pass: {float(acc.get('strict_all_pass_rate') or 0.0) * 100:.1f}% | "
            f"pass@k: {float(acc.get('pass_at_k_rate') or 0.0) * 100:.1f}% | "
            f"pass^k: {float(acc.get('pass_pow_k_rate') or 0.0) * 100:.1f}% | "
            f"flaky: {int(acc.get('flaky_cases') or 0)}\n"
            f"  Avg Judge Score: {craft.get('avg_judge_score') if craft.get('avg_judge_score') is not None else '-'} | "
            f"Cost: ¥{float(finished.total_cost_cny or 0.0):.4f}"
            f"{' (incl. unpriced ref)' if finished.has_unpriced_cost else ''} | "
            f"Avg Latency: {float(costp.get('avg_latency_ms') or 0.0):.0f}ms"
        )
        if finished.error_message:
            print(f"  Note: {finished.error_message}")

        if finished.baseline_run_id:
            b_run = await db.get(EvalRun, finished.baseline_run_id)
            if b_run is not None:
                b_trials = list(
                    (
                        await db.scalars(
                            select(EvalTrialResult).where(EvalTrialResult.eval_run_id == b_run.id)
                        )
                    ).all()
                )
                c_trials = list(
                    (
                        await db.scalars(
                            select(EvalTrialResult).where(EvalTrialResult.eval_run_id == finished.id)
                        )
                    ).all()
                )
                all_cmp_keys = sorted(
                    {
                        t.case_key_snapshot
                        for t in [*b_trials, *c_trials]
                        if t.case_key_snapshot
                    }
                )
                cases_meta: dict[str, dict[str, object]] = {}
                if all_cmp_keys:
                    c_rows = list(
                        (
                            await db.scalars(
                                select(EvalCase).where(EvalCase.case_key.in_(all_cmp_keys))
                            )
                        ).all()
                    )
                    cases_meta = {
                        c.case_key: {
                            "suite": c.suite,
                            "severity": c.severity,
                            "title": c.title,
                            "tags": list(c.tags_json or []),
                        }
                        for c in c_rows
                    }
                comp = compare_eval_runs(
                    b_run, b_trials, finished, c_trials, cases_meta=cases_meta
                )
                _print_comparison_report(comp)
    return rc


def _print_comparison_report(comp: dict) -> None:
    print(
        f"\nComparison: baseline={comp['baseline_run_id']} -> candidate={comp['candidate_run_id']} "
        f"(overlap={comp['overlap_count']}, added={len(comp['added_cases'])}, removed={len(comp['removed_cases'])})"
    )
    for warn in comp.get("comparison_warnings") or []:
        print(f"  [WARNING] {warn}")
    counts = comp.get("counts") or {}
    print(
        f"  Cases: regressed={counts.get('regressed', 0)}, fixed={counts.get('fixed', 0)}, "
        f"flaky={counts.get('flaky', 0)}, still_passing={counts.get('still_passing', 0)}, "
        f"still_failing={counts.get('still_failing', 0)}, error={counts.get('error', 0)}"
    )
    deltas = comp.get("deltas") or {}
    if deltas.get("strict_all_pass_rate") is not None:
        print(
            f"  Deltas: strict_all_pass={deltas['strict_all_pass_rate']:+.4f}, "
            f"pass@k={deltas.get('pass_at_k_rate') or 0.0:+.4f}, "
            f"pass^k={deltas.get('pass_pow_k_rate') or 0.0:+.4f}, "
            f"judge={deltas.get('avg_judge_score') if deltas.get('avg_judge_score') is not None else '-'}"
        )
    for row in comp.get("cases") or []:
        if row["status"] in ("regressed", "fixed", "flaky", "error"):
            print(
                f"    [{row['status'].upper():9s}] {row['case_key']} "
                f"(base={row['baseline']['pass_rate']:.2f} -> cand={row['candidate']['pass_rate']:.2f})"
            )


async def _eval_compare(
    baseline_run_id: str,
    candidate_run_id: str,
    *,
    fail_on_regression: bool = False,
) -> int:
    from app.evals.graders import compare_eval_runs

    async with get_session_factory()() as db:
        base_run = await db.get(EvalRun, baseline_run_id)
        cand_run = await db.get(EvalRun, candidate_run_id)
        if base_run is None:
            print(f"Error: baseline run '{baseline_run_id}' not found.", file=sys.stderr)
            return 1
        if cand_run is None:
            print(f"Error: candidate run '{candidate_run_id}' not found.", file=sys.stderr)
            return 1
        base_trials = list(
            (
                await db.scalars(
                    select(EvalTrialResult).where(EvalTrialResult.eval_run_id == base_run.id)
                )
            ).all()
        )
        cand_trials = list(
            (
                await db.scalars(
                    select(EvalTrialResult).where(EvalTrialResult.eval_run_id == cand_run.id)
                )
            ).all()
        )
        all_cmp_keys = sorted(
            {
                t.case_key_snapshot
                for t in [*base_trials, *cand_trials]
                if t.case_key_snapshot
            }
        )
        cases_meta: dict[str, dict[str, object]] = {}
        if all_cmp_keys:
            c_rows = list(
                (
                    await db.scalars(
                        select(EvalCase).where(EvalCase.case_key.in_(all_cmp_keys))
                    )
                ).all()
            )
            cases_meta = {
                c.case_key: {
                    "suite": c.suite,
                    "severity": c.severity,
                    "title": c.title,
                    "tags": list(c.tags_json or []),
                }
                for c in c_rows
            }

    comp = compare_eval_runs(base_run, base_trials, cand_run, cand_trials, cases_meta=cases_meta)
    _print_comparison_report(comp)
    if fail_on_regression and comp.get("has_regressions"):
        return 1
    return 0


async def _eval_export_cases(
    *,
    source: str | None = None,
    suite: str | None = None,
    out_path: str | None = None,
) -> int:
    from app.evals.dataset_loader import export_cases_to_yaml

    async with get_session_factory()() as db:
        stmt = select(EvalCase).where(EvalCase.is_archived.is_(False))
        if source:
            stmt = stmt.where(EvalCase.source == source.strip())
        if suite:
            stmt = stmt.where(EvalCase.suite == suite.strip())
        stmt = stmt.order_by(EvalCase.suite.asc(), EvalCase.case_key.asc())
        cases = list((await db.scalars(stmt)).all())

    yaml_text = export_cases_to_yaml(cases)
    if out_path:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(yaml_text, encoding="utf-8")
        print(f"Exported {len(cases)} eval case(s) to {dest}")
    else:
        print(yaml_text)
    return 0


async def _run_with_db_cleanup(coro: Awaitable[int]) -> int:
    try:
        return await coro
    finally:
        await close_db()


def _dispatch_eval_cli(eval_argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli eval",
        description="Lumen Agent Evals & Spec Governance CLI",
    )
    subparsers = parser.add_subparsers(dest="eval_cmd", required=True)

    subparsers.add_parser("validate", help="Offline validate all YAML eval datasets")

    snap_p = subparsers.add_parser("snapshot", help="Ensure & record current AgentSpecVersion snapshot")
    snap_p.add_argument("--note", default=None, help="Optional CLI changelog note")

    subparsers.add_parser("sync-cases", help="Sync Git YAML eval cases into database")

    run_p = subparsers.add_parser("run", help="Run an Agent evaluation batch")
    run_p.add_argument("--suite", action="append", default=[], help="Eval suite name (repeatable or comma-separated)")
    run_p.add_argument("--case", action="append", default=[], help="Specific case_key (repeatable or comma-separated)")
    run_p.add_argument("--k", type=int, default=1, help="Trials per case (k)")
    run_p.add_argument("--model", default=None, help="Candidate model spec (<provider>:<model_id>)")
    run_p.add_argument("--judge", default=None, help="Judge model spec (<provider>:<model_id>)")
    run_p.add_argument("--no-judge", action="store_true", help="Disable L2 LLM Judge (L1 code checks only)")
    run_p.add_argument("--baseline", default=None, help="Baseline run ID or 'latest-baseline'")
    run_p.add_argument("--concurrency", type=int, default=None, help="Max concurrent trials (1..16)")
    run_p.add_argument("--max-cost", type=float, default=None, help="Max cost circuit breaker (CNY)")
    run_p.add_argument("--max-tokens", type=int, default=None, help="Max total tokens circuit breaker")
    run_p.add_argument("--name", default=None, help="Optional EvalRun display name")

    cmp_p = subparsers.add_parser("compare", help="Compare two EvalRuns on overlapping cases")
    cmp_p.add_argument("baseline_run_id", help="Baseline EvalRun ID")
    cmp_p.add_argument("candidate_run_id", help="Candidate EvalRun ID")
    cmp_p.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Exit with code 1 if any overlapping case regressed",
    )

    exp_p = subparsers.add_parser("export-cases", help="Export EvalCase rows to YAML")
    exp_p.add_argument("--source", default=None, help="Filter by source (git_yaml|prod_audit|manual)")
    exp_p.add_argument("--suite", default=None, help="Filter by suite name")
    exp_p.add_argument("--out", default=None, help="Output YAML file path (default: stdout)")

    try:
        ns = parser.parse_args(eval_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if ns.eval_cmd == "validate":
        return _eval_validate()
    if ns.eval_cmd == "snapshot":
        return asyncio.run(_run_with_db_cleanup(_eval_snapshot(note=ns.note)))
    if ns.eval_cmd == "sync-cases":
        return asyncio.run(_run_with_db_cleanup(_eval_sync_cases()))
    if ns.eval_cmd == "run":
        return asyncio.run(_run_with_db_cleanup(_eval_run(ns)))
    if ns.eval_cmd == "compare":
        return asyncio.run(
            _run_with_db_cleanup(
                _eval_compare(
                    ns.baseline_run_id,
                    ns.candidate_run_id,
                    fail_on_regression=bool(ns.fail_on_regression),
                )
            )
        )
    if ns.eval_cmd == "export-cases":
        return asyncio.run(
            _run_with_db_cleanup(
                _eval_export_cases(source=ns.source, suite=ns.suite, out_path=ns.out)
            )
        )
    return 2


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 1 and args[0] == "eval":
        return _dispatch_eval_cli(args[1:])
    if len(args) >= 2 and args[0] == "admin":
        sub = args[1]
        if sub == "list" and len(args) == 2:
            return asyncio.run(_run_with_db_cleanup(_list_admins()))
        if sub == "grant" and len(args) == 3:
            return asyncio.run(_run_with_db_cleanup(_set_admin(args[2], True)))
        if sub == "revoke":
            rest = args[2:]
            force = "--force" in rest
            usernames = [a for a in rest if a != "--force"]
            if len(usernames) == 1 and (len(rest) == 1 or (force and len(rest) == 2)):
                return asyncio.run(
                    _run_with_db_cleanup(_set_admin(usernames[0], False, force=force))
                )
    print(
        "Usage:\n"
        "  python -m app.cli admin list\n"
        "  python -m app.cli admin grant <username>\n"
        "  python -m app.cli admin revoke <username> [--force]\n"
        "  python -m app.cli eval validate\n"
        "  python -m app.cli eval snapshot [--note \"...\"]\n"
        "  python -m app.cli eval sync-cases\n"
        "  python -m app.cli eval run --suite smoke [--case <key>] [--k 1] [--model ...] [--judge ...] [--no-judge] [--baseline latest-baseline|<run_id>] [--concurrency 4] [--max-cost 20]\n"
        "  python -m app.cli eval compare <baseline_run_id> <candidate_run_id> [--fail-on-regression]\n"
        "  python -m app.cli eval export-cases [--source prod_audit] [--out <file>]",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
