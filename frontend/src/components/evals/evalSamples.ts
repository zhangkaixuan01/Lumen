import type { EvalRunComparisonResponse, EvalRunItem, EvalRunSummaryMetrics } from '@/api/adminEvals';

const count = (n?: number) => n != null && Number.isSafeInteger(n) && n >= 0 ? n : undefined;

// Executed trials exclude budget skips. Planned trials, overlap and a filtered
// row count are not denominators for the candidate's scorecard.
export function evalSamples(summary?: EvalRunSummaryMetrics | null, completed?: number) {
  const accuracy = summary?.scorecard?.accuracy_and_stability;
  const rows = Object.values(summary?.per_case ?? {});
  const cases = count(accuracy?.total_cases) ?? (rows.length || undefined);
  const trials = count(accuracy?.total_trials) ??
    (rows.length && rows.every(row => count(row?.trials) != null)
      ? rows.reduce((sum, row) => sum + row.trials, 0)
      : count(completed));
  const state = cases === 0 || trials === 0 ? 'empty'
    : cases && trials ? 'sampled' : 'unknown';
  return { cases, trials, state } as const;
}

export function perSample(value: number | null | undefined, denominator?: number) {
  return denominator != null && Number.isFinite(denominator) && denominator > 0 && Number.isFinite(value)
    ? value : null;
}

// Paired summaries cover only cases executed on both sides. The run counters
// cover all trials, including cases unique to one side.
export function comparisonSamples(
  comparison: EvalRunComparisonResponse | null,
  run: EvalRunItem | null,
  base: EvalRunItem | null,
) {
  const paired = Boolean(comparison?.baseline_run_id);
  const summary = comparison ? comparison.candidate_summary : run?.summary_metrics;
  const samples = evalSamples(summary, paired ? undefined : run?.completed_trials);
  const baseSamples = evalSamples(comparison?.baseline_summary);
  const executed = run?.completed_trials ?? evalSamples(run?.summary_metrics).trials ?? (!paired ? samples.trials : undefined);
  const baseExecuted = base?.completed_trials ?? evalSamples(base?.summary_metrics).trials;
  const disjoint = paired && comparison?.overlap_count === 0 && comparison.cases.length === 0;
  return { summary, samples, baseSamples, paired, executed, baseExecuted, disjoint };
}

export function observedCost(amount?: number, unpriced?: boolean) {
  return amount != null && Number.isFinite(amount) && amount >= 0 && (!unpriced || amount > 0)
    ? amount : null;
}
