// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { submitApproval } from '@/store/approvalReceipt';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useCanvasStore } from '@/store/useCanvasStore';

const before = useRuntimeStore.getState();
const canvas = useCanvasStore.getState();
const http = vi.fn<typeof fetch>();
const hydrate = vi.fn();
const toast = vi.fn();
const chosen = { approve: { approvedTaskIds: ['b'], skippedTaskIds: ['a', 'd'],
  reviewedTasks: { b: { target_node_id: 'image', estimated_cny: 0.28 } } } };
const result = { run_id: 'r', status: 'waiting_generation', approved_task_ids: ['b'] };
const snapshot = { threads: [], messages_by_thread: {}, active_run: { id: 'r', status: 'waiting_generation' },
  tasks: [{ run_id: 'r', id: 'b', status: 'ready' }, { run_id: 'r', id: 'c', status: 'running' }] };

beforeEach(() => {
  http.mockReset();
  hydrate.mockClear();
  toast.mockClear();
  vi.stubGlobal('fetch', http);
  useCanvasStore.setState({ activeCanvasId: 'canvas', canEditActiveCanvas: true });
  useRuntimeStore.setState({ hydrateFromSnapshot: hydrate, showToast: toast });
});
afterEach(() => {
  useRuntimeStore.setState(before, true);
  useCanvasStore.setState(canvas, true);
  vi.unstubAllGlobals();
});

it('takes one lock for approve, skip and a double click and submits only B', async () => {
  http.mockResolvedValueOnce(Response.json(result));
  const submit = () => submitApproval('canvas', 'r', chosen, () => true);
  expect(await Promise.all([submit(), submit(), submitApproval('canvas', 'r', { skip: ['a', 'b', 'd'] }, () => true)]))
    .toEqual([result, undefined, undefined]);
  expect(http).toHaveBeenCalledOnce();
  expect(JSON.parse(String(http.mock.calls[0][1]?.body))).toEqual({
    approved_task_ids: ['b'], skipped_task_ids: ['a', 'd'], reviewed_tasks: chosen.approve.reviewedTasks,
  });
  expect(hydrate).not.toHaveBeenCalled();
});

it.each(['network', 'skip', 'wrong run', 'different tasks'] as const)('reads the original run once after %s without reposting', async mode => {
  if (mode === 'network') http.mockRejectedValueOnce(new TypeError('lost reply'));
  else if (mode === 'skip') http.mockResolvedValueOnce(new Response(''));
  else http.mockResolvedValueOnce(Response.json(mode === 'wrong run' ? { ...result, run_id: 'other' } :
    { ...result, approved_task_ids: ['b', 'a'] }));
  http.mockResolvedValueOnce(Response.json(snapshot));
  const decision = mode === 'skip' ? { skip: ['a', 'b', 'd'] } : chosen;
  expect(await submitApproval('canvas', 'r', decision, () => true)).toBeUndefined();
  expect(http.mock.calls.map(c => c[0])).toEqual([
    '/api/v1/canvases/canvas/runs/r/' + (mode === 'skip' ? 'reject-approval' : 'approve'),
    '/api/v1/canvases/canvas/runtime-snapshot',
  ]);
  expect(hydrate).toHaveBeenCalledWith(snapshot, undefined, { preserveTransientUi: true });
});

it('reads first when even the initial status probe failed and waits for a new decision', async () => {
  http.mockRejectedValueOnce(new TypeError('timeout')).mockRejectedValueOnce(new TypeError('offline'));
  const act = () => submitApproval('canvas', 'r', chosen, () => true);
  await act();
  expect(toast).toHaveBeenCalledWith(expect.stringContaining('尚未核实'), 'warning');
  http.mockResolvedValueOnce(Response.json({ ...snapshot, tasks: [{ run_id: 'r', id: 'b', awaiting_approval: true }] }));
  await act();
  expect(http.mock.calls.map(([, init]) => init?.method ?? 'GET')).toEqual(['POST', 'GET', 'GET']);
  expect(toast).toHaveBeenLastCalledWith(expect.stringContaining('仍待审批'), 'warning');
  http.mockResolvedValueOnce(Response.json(result));
  expect(await act()).toEqual(result);
});

it('keeps the receipt unresolved on an incomplete status reply and does not erase chat history', async () => {
  const submit = () => submitApproval('canvas', 'r', chosen, () => true);
  http.mockRejectedValueOnce(new TypeError('disconnected')).mockResolvedValueOnce(Response.json({ tasks: [] }));
  await submit();
  expect(hydrate).not.toHaveBeenCalled();
  expect(toast).toHaveBeenCalledWith(expect.stringContaining('尚未核实'), 'warning');
  http.mockResolvedValueOnce(Response.json(snapshot));
  await submit();
  expect(http.mock.calls.map(([, init]) => init?.method ?? 'GET')).toEqual(['POST', 'GET', 'GET']);
  expect(hydrate).toHaveBeenCalledOnce();
});

it('does not hydrate an unrelated canvas with a delayed approval response', async () => {
  let live = true;
  http.mockRejectedValueOnce(new TypeError('lost')).mockImplementationOnce(async () => {
    live = false;
    return Response.json(snapshot);
  });
  await submitApproval('canvas', 'other-run', chosen, () => live);
  expect(hydrate).not.toHaveBeenCalled();
  expect(toast).not.toHaveBeenCalled();
});
