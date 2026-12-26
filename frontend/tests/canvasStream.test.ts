// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useCanvasStream } from '@/hooks/useCanvasStream';
import examples from '../../backend/tests/fixtures/canvas_events.json';
import { useNotificationStore } from '@/store/useNotificationStore';
import { fetchCanvasDetail, fetchCanvasBootstrap, subscribeCanvasEvents } from '@/lib/api';
import { createThreadDeltas } from '@/hooks/canvasStream/threadDeltas';
import { getCanvasEpoch, nodePatchQueue } from '@/store/canvasSession';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore, setLatestStreamId } from '@/store/useRuntimeStore';
import { useChatStreamStore, markRunTerminated, clearTerminatedRunIds } from '@/store/useChatStreamStore';
import { bumpSessionGeneration } from '@/store/useNavigationStore';
import type { CanvasEventPayload, LumenMediaNode } from '@/types/canvas';

vi.mock('@/lib/api', async (original) => ({
  ...await original<typeof import('@/lib/api')>(),
  subscribeCanvasEvents: vi.fn(),
  fetchCanvasBootstrap: vi.fn(),
  fetchCanvasDetail: vi.fn(),
}));

const fixture = (): LumenMediaNode => ({
  id: 'n', type: 'mediaNode', position: { x: 10, y: 20 },
  data: {
    modality: 'video', title: 'video', executionMode: 'manual', prompt: 'draft',
    output: { url: 'new', active_version: 2, versions_max_version: 5 },
  },
});
const subscribe = vi.mocked(subscribeCanvasEvents);
const boot = vi.mocked(fetchCanvasBootstrap);
const stop = vi.fn();
let root: Root;
let send: (event: CanvasEventPayload) => void;
function Listening() {
  useCanvasStream('c');
  return null;
}
function node() {
  return useCanvasStore.getState().nodes[0] as LumenMediaNode;
}
function emit(type: CanvasEventPayload['type'], data: Record<string, unknown>, ids = {}) {
  send({ type, data, canvas_id: 'c', node_id: 'n', ...ids });
}
const reconnect = () => window.dispatchEvent(new CustomEvent('lumen:canvas-reconcile'));
const snapshot = () => ({
  canvas: { id: 'c', nodes: [{ id: 'n', node_type: 'video', status: 'idle',
      output: { url: 'old', active_version: 2 }, config: { prompt: 'old' } }], edges: [] },
  runtime: { threads: [], latest_stream_id: '1-0' },
}) as unknown as Awaited<ReturnType<typeof fetchCanvasBootstrap>>;

beforeEach(async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.useFakeTimers();
  useAuthStore.setState({ token: 'token' });
  useCanvasStore.setState({ activeCanvasId: 'c', nodes: [fixture()], edges: [], canEditActiveCanvas: true });
  useRuntimeStore.setState({ activeRunId: null, nodeRuntime: {}, activeRunsByThread: {}, taskBoard: [], localEditingNodeId: null });
  useChatStreamStore.setState({ streamingByThread: {} });
  setLatestStreamId(null);
  setLatestStreamId('1-0');
  subscribe.mockReturnValue(stop);
  root = createRoot(document.createElement('div'));
  await act(async () => root.render(createElement(Listening)));
  await vi.advanceTimersByTimeAsync(70);
  expect(subscribe).toHaveBeenCalledTimes(1);
  send = subscribe.mock.calls[0][1];
});
afterEach(async () => {
  await act(async () => root.unmount());
  expect(stop).toHaveBeenCalledTimes(subscribe.mock.calls.length);
  clearTerminatedRunIds();
  vi.restoreAllMocks();
  vi.resetAllMocks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('ignores invalid output and payloads for another canvas', () => {
  emit('node.output', { version: 6 });
  emit('node.output', { version: 0, output: { url: 'stale' } });
  emit('node.output', { version: 7, output: {} });
  expect(node().data.output?.url).toBe('new');
  emit('node.output', { version: 7, output: { url: 'wrong' } }, { canvas_id: 'other' });
  expect(node().data.output?.url).toBe('new');
  expect(useRuntimeStore.getState().nodeRuntime.n).toBeUndefined();
});

it('preserves the draft and takes only newer output without queuing a write', () => {
  useRuntimeStore.setState({ localEditingNodeId: 'n' });
  const patch = vi.spyOn(useCanvasStore.getState(), 'updateNodeData');
  emit('node.output', { version: 3, output: { url: 'old' } });
  emit('node.output', { version: 6, prompt: 'late', output: { url: 'latest', active_version: 6 } });
  emit('node.output', { version: 5, output: { url: 'stale' } });
  expect(node().data.prompt).toBe('draft');
  expect(node().data.output?.url).toBe('latest');
  expect(patch).toHaveBeenCalledTimes(1);
  expect(patch).toHaveBeenCalledWith('n', expect.anything(), false);
});

it.each(['account', 'canvas'])('invalidates old callbacks immediately on %s reentry', async (kind) => {
  const epoch = getCanvasEpoch();
  if (kind === 'account') bumpSessionGeneration();
  else {
    await act(async () => {
      useCanvasStore.setState({ activeCanvasId: 'd' });
      useCanvasStore.setState({ activeCanvasId: 'c' });
    });
    expect(getCanvasEpoch()).not.toBe(epoch);
  }
  emit('node.status', { status: 'queued' });
  expect(useRuntimeStore.getState().nodeRuntime.n).toBeUndefined();
  if (kind === 'canvas') {
    await vi.advanceTimersByTimeAsync(70);
    expect(subscribe).toHaveBeenCalledTimes(2);
    expect(stop).toHaveBeenCalledTimes(1);
    send = subscribe.mock.calls[1][1];
    emit('node.status', { status: 'queued' });
    expect(useRuntimeStore.getState().nodeRuntime.n.status).toBe('queued');
  }
});

it('keeps a new status even on a second overlapping bootstrap without a cursor change', async () => {
  const hydrate = vi.spyOn(useRuntimeStore.getState(), 'hydrateFromSnapshot').mockImplementation(() => {});
  let finish!: (value: ReturnType<typeof snapshot>) => void;
  boot.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  reconnect();
  await vi.advanceTimersByTimeAsync(200);
  emit('node.status', { status: 'generating', progress: 39 });
  finish(snapshot());
  await vi.advanceTimersByTimeAsync(1600);
  expect(boot).toHaveBeenCalledTimes(2);
  emit('node.status', { status: 'generating', progress: 81 });
  finish(snapshot());
  await vi.advanceTimersByTimeAsync(3000);
  expect(hydrate).not.toHaveBeenCalled();
  expect(boot).toHaveBeenCalledTimes(2);
  expect(node().data.output?.url).toBe('new');
});

it('discards a buffered fragment after a different run takes the thread', async () => {
  const append = vi.spyOn(useChatStreamStore.getState(), 'appendStreamingDeltas');
  emit('reception.message.delta', { delta: 'old' }, { thread_id: 'one', run_id: 'old' });
  useRuntimeStore.setState({ activeRunsByThread: { one: { runId: 'new', status: 'running' } } });
  await vi.advanceTimersByTimeAsync(100);
  expect(append).not.toHaveBeenCalled();
});

it('consumes server examples without repeating effects or changing another run', () => {
  const rt = useRuntimeStore.getState();
  const toast = vi.spyOn(rt, 'showToast').mockImplementation(() => {});
  const task = vi.spyOn(rt, 'updateTaskBoardItem').mockImplementation(() => {});
  useRuntimeStore.setState({ taskBoard: ['r', 'other'].map(runId => ({
    id: runId, runId, targetNodeId: 'n', status: 'running',
  })) as typeof rt.taskBoard });
  const deliver = (key: keyof typeof examples) => send(examples[key] as CanvasEventPayload);
  deliver('progress');
  expect(task).toHaveBeenCalledTimes(1);
  expect(task).toHaveBeenCalledWith('r', expect.objectContaining({ progress: 65, stage: '合成' }));
  const start = useRuntimeStore.getState().nodeRuntime.n.startedAt;
  deliver('legacy');
  emit('node.status', { status: 'unknown' });
  expect(useRuntimeStore.getState().nodeRuntime.n).toMatchObject({
    status: 'generating', progress: 65, startedAt: start, gracefulLanding: true,
  });
  vi.spyOn(useCanvasStore.getState(), 'hasPendingNodeMutation').mockReturnValue(true);
  deliver('landed');
  emit('node.status', { status: 'queued' });
  deliver('landed');
  deliver('stale');
  expect(node().data.output?.url).toBe('scene.mp4');
  expect(node().data.prompt).toBe('draft');
  expect(toast).toHaveBeenCalledTimes(1);
  expect(useRuntimeStore.getState().nodeRuntime.n.status).toBe('queued');
});

it('flushes separate threads on disconnect, preserves segments and cancels queued work on exit', async () => {
  const append = vi.spyOn(useChatStreamStore.getState(), 'appendStreamingDeltas');
  const first = { thread_id: 'a', run_id: 'a1' };
  emit('reception.message.delta', { delta: 'A' }, first);
  emit('reception.thinking.delta', { delta: 'B' }, { thread_id: 'b', run_id: 'b1' });
  emit('reception.message.delta', { delta: 'C', new_segment: true }, first);
  subscribe.mock.calls[0][4]?.onError?.({ readyState: 0 });
  expect(append.mock.calls).toEqual([
    ['a', 'a1', { text: 'A\n\nC', newSegment: false }],
    ['b', 'b1', { thinking: 'B' }],
  ]);
  emit('reception.message.delta', { delta: 'discard' }, first);
  reconnect();
  await act(async () => root.render(null));
  await vi.advanceTimersByTimeAsync(5000);
  expect(boot).not.toHaveBeenCalled();
  expect(append).toHaveBeenCalledTimes(2);
  expect(subscribe.mock.calls[0][4]?.shouldReconnect?.()).toBe(false);
});

it('does not bring back a removed endpoint, its edge or a just-saved edit', async () => {
  const canvas = useCanvasStore.getState();
  const upsert = vi.spyOn(canvas, 'upsertServerNodesAndEdges').mockImplementation(() => {});
  vi.spyOn(useRuntimeStore.getState(), 'hydrateFromSnapshot').mockImplementation(() => {});
  let finish!: (value: ReturnType<typeof snapshot>) => void;
  boot.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  reconnect();
  await vi.advanceTimersByTimeAsync(200);
  emit('canvas.remove', { node_ids: ['gone'] });
  useCanvasStore.setState({ nodes: [{ ...node(), data: { ...node().data, prompt: 'saved' } }] });
  const result = snapshot();
  result.canvas.nodes!.push({ ...result.canvas.nodes![0], id: 'gone' }, { ...result.canvas.nodes![0], id: 'keep' });
  result.canvas.edges = [{ id: 'e', source_node_id: 'gone', target_node_id: 'keep' }] as typeof result.canvas.edges;
  finish(result);
  await vi.advanceTimersByTimeAsync(0);
  expect(upsert).toHaveBeenCalledWith([expect.objectContaining({ id: 'keep' })], []);
});

it('bounds transient read retries and cancels an in-flight request on disposal', async () => {
  const toast = vi.spyOn(useRuntimeStore.getState(), 'showToast').mockImplementation(() => {});
  boot.mockRejectedValue({ status: 503 });
  reconnect();
  await vi.advanceTimersByTimeAsync(20000);
  expect(boot).toHaveBeenCalledTimes(4);
  expect(toast).toHaveBeenCalledTimes(1);
  boot.mockImplementation(() => new Promise(() => {}));
  window.dispatchEvent(new Event('online'));
  await vi.advanceTimersByTimeAsync(500);
  const signal = boot.mock.calls[4][1]?.signal;
  await act(async () => root.render(null));
  expect(signal?.aborted).toBe(true);
});

it('rejects an old permission read after an explicit revocation', async () => {
  vi.spyOn(useNotificationStore.getState(), 'refreshNotifications').mockResolvedValue([]);
  vi.spyOn(useRuntimeStore.getState(), 'showToast').mockImplementation(() => {});
  vi.mocked(fetchCanvasDetail).mockResolvedValue({ ...snapshot().canvas, can_edit: true });
  emit('canvas.permission.updated', {});
  emit('canvas.permission.updated', { can_edit: false, access_role: 'viewer' });
  await vi.advanceTimersByTimeAsync(0);
  expect(useCanvasStore.getState().canEditActiveCanvas).toBe(false);
});

it('never hydrates a retry that overlaps an advancing stream cursor', async () => {
  const hydrate = vi.spyOn(useRuntimeStore.getState(), 'hydrateFromSnapshot').mockImplementation(() => {});
  const cursor = subscribe.mock.calls[0][3]!;
  boot.mockImplementation(async () => {
    const result = snapshot();
    const latest = (boot.mock.calls.length + 1) + '-0';
    cursor(latest);
    result.runtime!.latest_stream_id = latest;
    return result;
  });
  reconnect();
  await vi.advanceTimersByTimeAsync(6000);
  expect(boot).toHaveBeenCalledTimes(2);
  expect(hydrate).not.toHaveBeenCalled();
});

it('coalesces concurrent resync requests and hydrates a quiet fresh snapshot', async () => {
  const hydrate = vi.spyOn(useRuntimeStore.getState(), 'hydrateFromSnapshot').mockImplementation(() => {});
  let finish!: (value: ReturnType<typeof snapshot>) => void;
  boot.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; })).mockResolvedValue(snapshot());
  reconnect();
  await vi.advanceTimersByTimeAsync(300);
  reconnect();
  reconnect();
  await vi.advanceTimersByTimeAsync(1800);
  expect(boot).toHaveBeenCalledTimes(1);
  finish(snapshot());
  await vi.advanceTimersByTimeAsync(3100);
  expect(boot).toHaveBeenCalledTimes(2);
  expect(hydrate).toHaveBeenCalledTimes(2);
});

it('does not revive an optimistic deletion even if its write finishes before the read', async () => {
  const upsert = vi.spyOn(useCanvasStore.getState(), 'upsertServerNodesAndEdges').mockImplementation(() => {});
  const hydrate = vi.spyOn(useRuntimeStore.getState(), 'hydrateFromSnapshot').mockImplementation(() => {});
  useCanvasStore.setState({ nodes: [] });
  nodePatchQueue.set('n', Promise.resolve());
  boot.mockImplementation(async () => {
    nodePatchQueue.delete('n');
    return snapshot();
  });
  try {
    reconnect();
    await vi.advanceTimersByTimeAsync(300);
    expect(upsert).toHaveBeenCalledExactlyOnceWith([], []);
    expect(hydrate.mock.calls[0]?.[1] ?? {}).not.toHaveProperty('n');
  } finally {
    nodePatchQueue.delete('n');
  }
});

it('ignores stray progress after termination but accepts paid landing events', () => {
  markRunTerminated('r');
  emit('node.status', { status: 'generating' }, { run_id: 'r' });
  expect(useRuntimeStore.getState().nodeRuntime.n).toBeUndefined();
  send(examples.progress as CanvasEventPayload);
  expect(useRuntimeStore.getState().nodeRuntime.n.gracefulLanding).toBe(true);
  emit('node.output', { version: 7, output: { url: 'kept' } });
  expect(node().data.output?.url).toBe('kept');
  expect(useRuntimeStore.getState().nodeRuntime.n.status).toBe('done');
});

it('upgrades pending fragments, flushes only the matching run, and cancels a scheduled frame', async () => {
  const sink = { isCurrent: () => true, append: vi.fn(), wake: vi.fn() };
  const buffer = createThreadDeltas(sink);
  const opts = { isCurrentUser: true, textDelta: 'a' };
  const timersBefore = vi.getTimerCount();
  buffer.queueStreamingDelta('t', 'pending', opts);
  buffer.queueStreamingDelta('t', 'actual', opts);
  buffer.flushBufferedDeltas('t', 'old');
  expect(sink.append).not.toHaveBeenCalled();
  buffer.flushBufferedDeltas('t', 'actual');
  expect(sink.append).toHaveBeenCalledExactlyOnceWith('t', 'actual', { text: 'aa', newSegment: false });
  buffer.queueStreamingDelta('b', 'new', opts);
  await vi.advanceTimersByTimeAsync(40);
  buffer.dispose();
  buffer.queueStreamingDelta('b', 'new', opts);
  expect(vi.getTimerCount()).toBe(timersBefore);
  await vi.advanceTimersByTimeAsync(90);
  expect(sink.wake).toHaveBeenCalledTimes(1);
});

it('keeps buffered reasoning when a short reply finishes before the first animation frame', async () => {
  const ids = { thread_id: 'fast', run_id: 'short' };
  emit('reception.thinking.delta', { delta: 'first' }, ids);
  emit('reception.message.done', { id: 'reply', reply: 'complete' }, ids);
  await vi.advanceTimersByTimeAsync(100);
  const result = useRuntimeStore.getState().messagesByThread.fast.at(-1);
  expect(result).toMatchObject({ content: 'complete', reasoning: 'first' });
  expect(useChatStreamStore.getState().streamingByThread.fast).toBeUndefined();
});

it('never assigns an unlabelled legacy delta to a different thread’s active run', async () => {
  useRuntimeStore.setState({
    activeRunId: 'other-run',
    activeRunsByThread: { other: { runId: 'other-run', status: 'running' } },
  });
  emit('reception.message.delta', { delta: 'hello' }, { thread_id: 'mine' });
  await vi.advanceTimersByTimeAsync(100);
  const result = useChatStreamStore.getState().streamingByThread.mine;
  expect(result.text).toBe('hello');
  expect(result.runId).not.toBe('other-run');
});

it('still applies a read-only snapshot when the concurrent permission event targets another user', async () => {
  boot.mockImplementation(async () => {
    emit('canvas.permission.updated', { user_id: 'someone-else', can_edit: true });
    const result = snapshot();
    result.canvas.can_edit = false;
    return result;
  });
  reconnect();
  await vi.advanceTimersByTimeAsync(250);
  expect(useCanvasStore.getState().canEditActiveCanvas).toBe(false);
});

it('does not let a malformed history entry break media rendering', () => {
  emit('node.output', { version: 7, output: { url: 'bad', versions: [null] } });
  expect(node().data.output?.url).toBe('new');
});
