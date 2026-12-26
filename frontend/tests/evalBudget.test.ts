// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { startEvalRunApi, validEvalCostLimit } from '@/api/adminEvals';

afterEach(() => vi.unstubAllGlobals());

it('rejects invalid budgets before JSON serialization and preserves small valid limits', async () => {
  const post = vi.fn().mockResolvedValue(Response.json({ id: 'run' }));
  vi.stubGlobal('fetch', post);
  for (const amount of [0, -1, Infinity, NaN, 0.00001, 0.00019, 10001]) {
    expect(validEvalCostLimit(amount)).toBe(false);
    await expect(startEvalRunApi({ max_cost_cny: amount })).rejects.toThrow(/费用上限/);
  }
  expect(post).not.toHaveBeenCalled();
  await startEvalRunApi({ max_cost_cny: 0.0001 });
  expect(JSON.parse(post.mock.calls[0][1].body).max_cost_cny).toBe(0.0001);
});
