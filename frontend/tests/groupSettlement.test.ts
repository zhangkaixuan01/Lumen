import { afterEach, expect, it, vi } from 'vitest';
import { readDirectJobs } from '@/api/canvasElements';
import { groupParentRequests, waitForWaveSettlement } from '@/components/canvas/nodes/groupExecution';

vi.mock('@/api/canvasElements', () => ({ readDirectJobs: vi.fn() }));
const lookup = vi.mocked(readDirectJobs);

afterEach(() => {
  vi.resetAllMocks();
  vi.useRealTimers();
});

it('requires a confirmed request for every parent even when an old graph contains a cycle', () => {
  const done = new Map([['a', 'request-a']]);
  expect(groupParentRequests([], done)).toEqual({});
  expect(groupParentRequests(['a'], done)).toEqual({ a: 'request-a' });
  expect(groupParentRequests(['a', 'b'], done)).toBeUndefined();
});

const pending = new Map([['node', 'request']]);
const job = { job_id: 'j', node_id: 'node', status: 'running' };

it('waits through a temporary read failure and a generation lasting over ten minutes', async () => {
  vi.useFakeTimers();
  const started = Date.now();
  lookup.mockRejectedValueOnce(new Error('offline')).mockImplementation(async () => ({
    request: { ...job, status: Date.now() - started >= 750_000 ? 'done' : 'running' },
  }));
  const results = waitForWaveSettlement('canvas', pending, new AbortController().signal);
  await vi.advanceTimersByTimeAsync(760_000);
  expect((await results).get('node')).toBe('done');
  expect(vi.getTimerCount()).toBe(0);
});

it('cannot confirm a different node or a later replacement version', async () => {
  vi.useFakeTimers();
  lookup.mockResolvedValue({
    request: { ...job, node_id: 'other', status: 'done' },
    replaced: { ...job, node_id: 'b', status: 'superseded' },
  });
  const results = waitForWaveSettlement('canvas', new Map([...pending, ['b', 'replaced']]), new AbortController().signal);
  await vi.advanceTimersByTimeAsync(40_000);
  expect(await results).toEqual(new Map([['node', 'unconfirmed'], ['b', 'superseded']]));
});

it('keeps independent successes and bounds reads to batches of 50', async () => {
  const requests = new Map(Array.from({ length: 120 }, (_, i) => ['n' + i, String(i)] as const));
  lookup.mockImplementation(async (_, ids) => Object.fromEntries(ids.map((id) =>
    [id, { node_id: 'n' + id, job_id: id, status: id === '5' ? 'failed' : 'done' }])));
  const results = await waitForWaveSettlement('canvas', requests, new AbortController().signal);
  expect(lookup.mock.calls.map((args) => args[1].length)).toEqual([50, 50, 20]);
  expect(results.get('n5')).toBe('failed');
  expect(results.get('n119')).toBe('done');
});

it('aborts a pending receipt read and clears the deadline on navigation', async () => {
  vi.useFakeTimers();
  const controller = new AbortController();
  lookup.mockImplementationOnce((_, __, signal) => new Promise((_, reject) => {
    signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true });
  }));
  const results = waitForWaveSettlement('canvas', pending, controller.signal);
  controller.abort();
  expect((await results).get('node')).toBe('unconfirmed');
  expect(lookup).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
});
