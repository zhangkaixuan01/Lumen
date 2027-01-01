import { expect, it } from 'vitest';
import type { EvalRunSummaryMetrics } from '@/api/adminEvals';
import { evalSamples, observedCost, perSample } from '@/components/evals/evalSamples';

it('keeps observed zero cost distinct from missing or unpriced usage', () => {
  expect(observedCost(0)).toBe(0);
  expect(observedCost(0, true)).toBeNull();
  expect(observedCost(undefined)).toBeNull();
  expect(observedCost(Number.NaN)).toBeNull();
  expect(observedCost(0.01, true)).toBe(0.01);
});

it('does not use the planned, skipped or filtered trial count to fabricate results', () => {
  const summary = (total_cases: number, total_trials: number) => ({
    scorecard: { accuracy_and_stability: { total_cases, total_trials, skipped_budget_trials: 2 } },
  } as EvalRunSummaryMetrics);
  expect(evalSamples(summary(0, 0), 2).state).toBe('empty');
  expect(evalSamples(summary(2, 0)).state).toBe('empty');
  expect(evalSamples(summary(2, 6))).toEqual({ cases: 2, trials: 6, state: 'sampled' });
  expect(evalSamples({}).state).toBe('unknown');
  expect(evalSamples(undefined, 0).state).toBe('empty');
  expect(evalSamples({ per_case: { only: { trials: 2 } } } as EvalRunSummaryMetrics).trials).toBe(2);
  expect(perSample(0, 1)).toBe(0);
  expect(perSample(0, 0)).toBeNull();
  expect(perSample(0)).toBeNull();
  expect(perSample(undefined, 3)).toBeNull();
});
