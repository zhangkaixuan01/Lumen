// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { executeNodeDirect, readDirectJobs, UnconfirmedSubmission } from '@/api/canvasElements';
import { uploadAssetFile } from '@/api';
import { prepareDraftUpscale } from '@/components/canvas/nodes/videoDraftActions';
import { uploadNodeMedia } from '@/components/canvas/nodes/shared/uploadNodeMedia';
import { fetchCanvasDetail } from '@/api/workspace';
import { queueNodeWrites, waitForNodeWrites } from '@/store/canvasMutationQueue';
import { canvasModuleBag, nodePatchQueue } from '@/store/canvasSession';
import { watchGroupWrites, groupInputs, groupNodeBusy } from '@/components/canvas/nodes/groupExecution';
import {
  markStudioResultDone, submitStudioNode, useStudioOperation, type StudioOperation,
} from '@/components/canvas/studios/studioActions';
import { syncClipResults } from '@/components/canvas/nodes/shared/mediaResults';
import { useDeliverySync } from '@/components/canvas/studios/timeline/useDeliverySync';
import type { TimelineRenderJob } from '@/api/timeline';
import type { CanvasSummary } from '@/types/canvas';

const mock = vi.hoisted(() => ({
  state: {
    hasPendingNodeMutation: vi.fn(),
    activeCanvasId: 'c', canEditActiveCanvas: true, nodes: [{ id: 'n', type: 'mediaNode', data: {} }, { id: 'ref', type: 'mediaNode', data: {} }],
    edges: [{ source: 'ref', target: 'n' }] as { source: string; target: string }[], upsertServerNodesAndEdges: vi.fn(), updateNodeData: vi.fn(),
  },
  runtime: { nodeRuntime: {}, setNodeRuntime: vi.fn(), setComposerBanner: vi.fn(), imageStudioNodeId: 'n' },
  events: new Set<(a: unknown, b: unknown) => void>(),
}));
vi.mock('@/api/canvasElements', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/canvasElements')>(),
  readDirectJobs: vi.fn(), executeNodeDirect: vi.fn(),
}));
vi.mock('@/api', () => ({ uploadAssetFile: vi.fn() }));
vi.mock('@/lib/canvasUpload', () => ({ resolveActiveCanvasUploadSpace: () => ({}) }));
vi.mock('@/api/workspace', () => ({ fetchCanvasDetail: vi.fn() }));
vi.mock('@/store/useCanvasStore', () => ({
  useCanvasStore: Object.assign((select: (state: typeof mock.state) => unknown) => select(mock.state), {
    getState: () => mock.state, subscribe: () => () => {},
  }),
  runWithoutTemporalHistory: (fn: () => void) => fn(),
}));
vi.mock('@/store/useRuntimeStore', () => ({
  useRuntimeStore: {
    getState: () => mock.runtime,
    subscribe: (event: (a: unknown, b: unknown) => void) => {
      mock.events.add(event);
      return () => mock.events.delete(event);
    },
  },
}));

afterEach(() => {
  vi.useRealTimers();
  vi.resetAllMocks();
  vi.unstubAllGlobals();
  nodePatchQueue.clear();
  mock.state.activeCanvasId = 'c';
  mock.state.edges = [{ source: 'ref', target: 'n' }];
  mock.state.nodes[1].data = {};
  mock.runtime.nodeRuntime = {};
  mock.state.nodes[0].data = {};
  mock.state.canEditActiveCanvas = true;
});

it('blocks paid POST after a failed edge dependency and accepts a new independent edit', async () => {
  const save = vi.fn(async () => {});
  mock.state.updateNodeData.mockImplementation(() => queueNodeWrites(['n'], save, vi.fn(), true));
  void queueNodeWrites(['src','n'], async () => { throw new Error('edge conflict'); }, vi.fn());
  await submitStudioNode('ref', 'n', { prompt: 'p' }, 'failed');
  expect(save).not.toHaveBeenCalled();
  expect(executeNodeDirect).not.toHaveBeenCalled();
  expect(mock.runtime.setNodeRuntime).toHaveBeenCalledWith('n', expect.objectContaining({ message: 'edge conflict' }));
  await submitStudioNode('ref', 'n', { prompt: 'next', model: 'm', params: { x: 1 } }, 'failed');
  expect(executeNodeDirect).toHaveBeenCalledExactlyOnceWith('n','next','m',{ x: 1 });
});

it('observes changes queued during the save and drops late errors after navigation', async () => {
  mock.state.updateNodeData.mockImplementation(() => queueNodeWrites(['n'], async () => {
    void queueNodeWrites(['n'], async () => { throw new Error('late'); }, vi.fn());
  }, vi.fn(), true));
  await submitStudioNode('ref', 'n', { prompt: 'p' }, 'failed');
  expect(executeNodeDirect).not.toHaveBeenCalled();
  mock.state.updateNodeData.mockImplementationOnce(async () => {
    mock.state.activeCanvasId = 'other';
    throw new Error('late');
  });
  await submitStudioNode('ref', 'n', { prompt: 'q' }, 'failed');
  expect(mock.runtime.setNodeRuntime).toHaveBeenCalledTimes(1);
  expect(executeNodeDirect).not.toHaveBeenCalled();
});

it('isolates failed references by branch and leaves busy nodes alone', async () => {
  const inputs = groupInputs(new Set(['a','b']), [{source:'ref',target:'a'}]);
  void queueNodeWrites(['ref'], async () => { throw new Error('conflict'); }, vi.fn());
  const writes = watchGroupWrites(inputs);
  await writes.wait();
  const existing = new Set(['a', 'b', 'ref']);
  expect(writes.ready('a', inputs.get('a')!, existing, () => false)).toBe(false);
  expect(writes.ready('b', inputs.get('b')!, existing, () => false)).toBe(true);
  writes.stop();
  expect(groupNodeBusy({ status: 'planning', progress: 0 })).toBe(true);
  expect(groupNodeBusy({ status: 'done', progress: 100, lockedByAgent: true })).toBe(true);
  expect(groupNodeBusy(undefined)).toBe(false);
});

it('expires the dependent action even if a write never resolves', async () => {
  vi.useFakeTimers();
  const wait = waitForNodeWrites([], new Promise<void>(() => {}), 100);
  const checked = expect(wait).rejects.toThrow('超时');
  await vi.advanceTimersByTimeAsync(100);
  await checked;
});

it('keeps delivery retry available during a local edit and skips edges to deleted nodes', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const root = createRoot(document.createElement('div'));
  const job: TimelineRenderJob = { job_id: 'delivery', canvas_id: 'c', kind: 'render', quality: 'final',
    save_mode: 'update_node', status: 'done', progress: 100, error: null, result: { node_id: 'n', url: '/cut.mp4' } };
  let retry: ReturnType<typeof useDeliverySync>;
  function Sync({ task }: { task: TimelineRenderJob }) {
    retry = useDeliverySync(task);
    return null;
  }
  const edge = { id: 'ok', source_node_id: 'ref', target_node_id: 'n' };
  vi.mocked(fetchCanvasDetail).mockResolvedValue({
    id: 'c', nodes: [{ id: 'n' }], edges: [edge, { ...edge, id: 'gone', source_node_id: 'missing' }],
  } as unknown as CanvasSummary);
  try {
    await act(async () => root.render(createElement(Sync, { task: { ...job, quality: 'proxy' } })));
    expect(fetchCanvasDetail).not.toHaveBeenCalled();
    mock.state.hasPendingNodeMutation.mockReturnValueOnce(true);
    await act(async () => root.render(createElement(Sync, { task: job })));
    expect(mock.state.upsertServerNodesAndEdges).not.toHaveBeenCalled();
    expect(retry).toBeTypeOf('function');
    await act(async () => { await retry!(); });
    expect(retry).toBeUndefined();
    expect(mock.state.upsertServerNodesAndEdges).toHaveBeenCalledExactlyOnceWith([{ id: 'n' }], [edge]);
  } finally {
    await act(async () => root.unmount());
  }
});

it('recognizes a delivered video despite a failed refresh, without replacing edits or reviving stale warnings', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const root = createRoot(document.createElement('div'));
  const job: TimelineRenderJob = { job_id: 'delivery', canvas_id: 'c', kind: 'render', quality: 'final',
    save_mode: 'update_node', status: 'done', progress: 100, error: null, result: { node_id: 'n', url: '/cut.mp4' } };
  let retry: ReturnType<typeof useDeliverySync>;
  function Sync({ task }: { task: TimelineRenderJob }) {
    retry = useDeliverySync(task);
    return null;
  }
  const show = (task: TimelineRenderJob) => act(async () => root.render(createElement(Sync, { task })));
  vi.mocked(fetchCanvasDetail).mockRejectedValue(new Error('offline'));
  const older = { title: 'my edit', output: { url: '/old.mp4', versions: [{ url: '/cut.mp4' }] } };
  try {
    mock.state.nodes[0].data = older;
    await show(job);
    expect(retry).toBeTypeOf('function');
    mock.state.nodes[0].data = { title: 'my edit', output: { url: '/cut.mp4' } };
    await show(job);
    expect(retry).toBeUndefined();
    mock.state.nodes[0].data = older;
    await show(job);
    expect(retry).toBeUndefined();
    expect(fetchCanvasDetail).toHaveBeenCalledTimes(1);
    await show({ ...job, job_id: 'history', result: { ...job.result!, spec_overwritten: false } });
    expect(retry).toBeUndefined();
    expect(mock.state.nodes[0].data).toBe(older);
    expect(mock.state.upsertServerNodesAndEdges).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
  }
});

it('rejects a late snapshot after closing and reopening the same editor or switching canvases', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  let begin!: (id: string) => StudioOperation;
  function Panel() {
    begin = useStudioOperation('imageStudioNodeId');
    return null;
  }
  const root = createRoot(document.createElement('div'));
  const detail = {
    id: 'c', nodes: [{id: 'n'}, {id: 'made'}, {id: 'other'}],
    edges: [{id: 'e', source_node_id: 'n', target_node_id: 'made'}],
  } as unknown as CanvasSummary;
  vi.mocked(fetchCanvasDetail).mockResolvedValue(detail);
  try {
    await act(async () => root.render(createElement(Panel)));
    mock.state.nodes[0].data = { output: { url: 'same', active_version: 1 } };
    const earlier = begin('n');
    mock.state.nodes[0].data = { output: { url: 'same', active_version: 1, last_frame_url: 'thumb' } };
    expect(earlier.writable()).toBe(true);
    mock.state.nodes[0].data = { output: { url: 'same', active_version: 2 } };
    expect(earlier.writable()).toBe(false);
    expect(earlier.ownsPanel()).toBe(true);
    const prev = begin('n');
    const first = syncClipResults(prev, ['made']);
    for (const callback of mock.events) callback({ imageStudioNodeId: null }, mock.runtime);
    expect(prev.signal.aborted).toBe(true);
    expect(await first).toBe(false);
    const second = syncClipResults(begin('n'), ['made']);
    mock.state.activeCanvasId = 'other';
    expect(await second).toBe(false);
    expect(mock.state.upsertServerNodesAndEdges).not.toHaveBeenCalled();
    mock.state.activeCanvasId = 'c';
    expect(await syncClipResults(begin('n'), ['made'])).toBe(true);
    expect(mock.state.upsertServerNodesAndEdges).toHaveBeenCalledExactlyOnceWith([{id: 'made'}], detail.edges);
  } finally {
    await act(async () => root.unmount());
  }
  expect(mock.events.size).toBe(0);
});

it('does not submit when permissions or references change during a save, even on returning to the same canvas', async () => {
  const save = mock.state.updateNodeData;
  save.mockImplementationOnce(async () => { mock.state.canEditActiveCanvas = false; });
  await submitStudioNode('ref', 'n', { prompt: 'permission' }, 'failed');
  mock.state.canEditActiveCanvas = true;
  save.mockImplementationOnce(async () => { canvasModuleBag.canvasEpoch += 2; });
  await submitStudioNode('ref', 'n', { prompt: 'reopened' }, 'failed');
  save.mockImplementationOnce(async () => { mock.state.edges.push({ source: 'other', target: 'n' }); });
  await submitStudioNode('ref', 'n', { prompt: 'changed' }, 'failed');
  expect(executeNodeDirect).not.toHaveBeenCalled();
  expect(mock.runtime.setNodeRuntime).toHaveBeenCalledTimes(2);
});

it('blocks direct generation on a pending failure in an upstream reference', async () => {
  mock.state.edges = [{ source: 'ref', target: 'n' }];
  void queueNodeWrites(['ref'], async () => { throw new Error('update failed'); }, vi.fn());
  await submitStudioNode('ref', 'n', { prompt: 'using ref' }, 'failed');
  expect(executeNodeDirect).not.toHaveBeenCalled();
});

it.each(['prompt', 'model', 'params'])('does not submit with obsolete %s', async (key) => {
  mock.state.updateNodeData.mockImplementationOnce(async () => {
    mock.state.nodes[0].data = { prompt: 'pending' };
    await Promise.resolve();
    mock.state.nodes[0].data = { prompt: 'pending', [key]: key === 'params' ? { size: '2K' } : 'changed' };
  });
  await submitStudioNode('ref', 'n', { prompt: 'pending' }, 'failed');
  expect(executeNodeDirect).not.toHaveBeenCalled();
  expect(mock.runtime.setNodeRuntime).toHaveBeenCalledWith('n', expect.objectContaining({
    message: expect.stringContaining('已变更'),
  }));
});

it('remembers a fast reference failure while another save is still pending', async () => {
  let release!: () => void;
  const slow = new Promise<void>((resolve) => { release = resolve; });
  mock.state.edges = [{ source: 'ref', target: 'n' }];
  mock.state.updateNodeData.mockReturnValueOnce(slow);
  const request = submitStudioNode('ref', 'n', { prompt: 'p' }, 'failed');
  await queueNodeWrites(['ref'], async () => { throw new Error('late conflict'); }, vi.fn());
  release();
  await request;
  expect(executeNodeDirect).not.toHaveBeenCalled();
  expect(mock.runtime.setNodeRuntime).toHaveBeenCalledWith('n', expect.objectContaining({ message: 'late conflict' }));
});

it('keeps fast failures isolated while waiting for a slow independent branch', async () => {
  let release!: () => void;
  const slow = new Promise<void>((resolve) => { release = resolve; });
  void queueNodeWrites(['b'], () => slow, vi.fn());
  const inputs = groupInputs(new Set(['a', 'b']), [{ source: 'ref', target: 'a' }]);
  const writes = watchGroupWrites(inputs);
  const result = writes.wait();
  await queueNodeWrites(['ref'], async () => { throw new Error('late conflict'); }, vi.fn());
  release();
  await result;
  const existing = new Set(['a', 'b', 'ref']);
  expect(writes.ready('a', inputs.get('a')!, existing, () => false)).toBe(false);
  expect(writes.ready('b', inputs.get('b')!, existing, () => false)).toBe(true);
  writes.stop();
});

it('rejects a changed slot, relation or failed edit between waves even with the same sources', async () => {
  const input = (slot: string, relation = 'reference') => groupInputs(
    new Set(['a']), [{ source: 'ref', target: 'a', data: { slot, relation } }],
  );
  const writes = watchGroupWrites(input('first_frame'));
  const ready = (slot: string, relation?: string) =>
    writes.ready('a', input(slot, relation).get('a')!, new Set(['a', 'ref']), () => false);
  await writes.wait();
  expect(ready('first_frame')).toBe(true);
  expect(ready('last_frame')).toBe(false);
  expect(ready('first_frame', 'derived')).toBe(false);
  await queueNodeWrites(['ref'], async () => { throw new Error('conflict'); }, vi.fn());
  await writes.wait(new Set(['a']));
  expect(ready('first_frame')).toBe(false);
  writes.stop();
});

it('requires the intended connection and a stable source version before a studio POST', async () => {
  mock.state.edges = [];
  await submitStudioNode('ref', 'n', { prompt: 'missing' }, 'failed');
  expect(mock.state.updateNodeData).not.toHaveBeenCalled();
  mock.state.edges = [{ source: 'ref', target: 'n' }];
  mock.state.updateNodeData.mockImplementationOnce(async () => {
    mock.state.nodes[1].data = { output: { active_version_id: 'replaced' } };
  });
  await submitStudioNode('ref', 'n', { prompt: 'replaced' }, 'failed');
  expect(executeNodeDirect).not.toHaveBeenCalled();
});

it('preserves an SSE result if the generation response fails late', async () => {
  mock.runtime.nodeRuntime = { n: { status: 'generating' } };
  vi.mocked(executeNodeDirect).mockImplementationOnce(async () => {
    mock.runtime.nodeRuntime = { n: { status: 'done' } };
    throw new Error('lost response');
  });
  await submitStudioNode('ref', 'n', { prompt: 'p' }, 'failed');
  expect(executeNodeDirect).toHaveBeenCalledTimes(1);
  expect(mock.runtime.setNodeRuntime).not.toHaveBeenCalled();
});

it('does not re-create deleted results or overwrite the runtime of an active job', () => {
  expect(markStudioResultDone('deleted')).toBe(false);
  mock.runtime.nodeRuntime = { n: { status: 'generating' } };
  expect(markStudioResultDone('n')).toBe(false);
  expect(mock.runtime.setNodeRuntime).not.toHaveBeenCalled();
  mock.runtime.nodeRuntime = {};
  expect(markStudioResultDone('n')).toBe(true);
  expect(mock.runtime.setNodeRuntime).toHaveBeenCalledTimes(1);
});

it('reconciles a lost manual response using the same request key, without a second POST', async () => {
  vi.mocked(executeNodeDirect).mockRejectedValueOnce(new UnconfirmedSubmission('once'));
  vi.mocked(readDirectJobs).mockResolvedValueOnce({ once: { node_id: 'n', job_id: 'job', status: 'done' } });
  await submitStudioNode('ref', 'n', { prompt: 'p' }, 'failed');
  expect(executeNodeDirect).toHaveBeenCalledTimes(1);
  expect(readDirectJobs).toHaveBeenCalledWith('c', ['once'], expect.anything());
  expect(mock.runtime.setNodeRuntime).not.toHaveBeenCalled();
});

it.each(['audio', 'video'] as const)('preserves the %s upload across an idle snapshot refresh', async modality => {
  const initial = { title: 'before', prompt: '', modality, executionMode: 'manual' as const };
  mock.state.nodes[0].data = initial;
  vi.mocked(uploadAssetFile).mockImplementationOnce(async () => {
    mock.runtime.nodeRuntime = { n: { status: 'idle', progress: 0 } };
    mock.state.nodes[0].data = { ...initial, title: 'remote', output: { active_version: 2 } };
    return { id: 'item', url: '/media', thumbnail_url: '/thumb', duration: 3 };
  });
  await uploadNodeMedia('n', initial, new File(['data'], 'source'), modality === 'audio' ? async () => 5 : undefined);
  expect(mock.state.updateNodeData).toHaveBeenCalledExactlyOnceWith('n', expect.objectContaining({
    output: expect.objectContaining({ active_version: 3, duration: modality === 'audio' ? 5 : 3 }),
  }), true, { rethrow: true });
  expect(mock.state.updateNodeData.mock.calls[0][1]).not.toHaveProperty('title');
});

it.each(['audio', 'video'] as const)('never saves an older %s upload after a newer one has finished', async modality => {
  const initial = { title: 'before', prompt: '', modality, executionMode: 'manual' as const };
  mock.state.nodes[0].data = initial;
  mock.runtime.setNodeRuntime.mockImplementation((id, data) => { mock.runtime.nodeRuntime = { [id]: data }; });
  let resume!: () => void;
  const wait = new Promise<void>(resolve => { resume = resolve; });
  vi.mocked(uploadAssetFile).mockImplementationOnce(async () => {
    await wait;
    return { id: 'old', url: '/old', thumbnail_url: '/old-thumb', duration: 3 };
  }).mockResolvedValueOnce({ id: 'new', url: '/new', thumbnail_url: '/thumb', duration: 3 });
  const first = uploadNodeMedia('n', initial, new File(['a'], 'old'));
  mock.runtime.nodeRuntime = { n: { status: 'idle', progress: 0 } };
  await uploadNodeMedia('n', initial, new File(['b'], 'new'));
  resume();
  await first;
  expect(mock.state.updateNodeData).toHaveBeenCalledTimes(1);
  expect(mock.state.updateNodeData.mock.calls[0][1].output.url).toBe('/new');
});

function startUpscale() {
  const data = {
    modality: 'video', title: 'video', executionMode: 'manual', prompt: 'p', model: 'm',
    params: { resolution: '480p', is_draft: true, draft_task_id: 'stale' },
    output: { active_version: 1, vendor_task_id: 'source', url: 'first', is_draft: true },
  } as const;
  mock.state.nodes[0].data = data;
  const attempt = prepareDraftUpscale('n', data, 'm', '1080p')!;
  const saved = { ...data, params: attempt.persisted };
  return { data, saved, attempt };
}

it.each(['version', 'url', 'task'])('cancels upscale if the sample %s changes while saving', async key => {
  const { data, saved, attempt } = startUpscale();
  mock.state.updateNodeData.mockImplementationOnce(async () => {
    mock.state.nodes[0].data = saved;
    await Promise.resolve();
    const patch = key === 'version' ? { active_version: 2 } :
      key === 'url' ? { url: 'changed' } : { vendor_task_id: 'new' };
    mock.state.nodes[0].data = { ...saved, output: { ...data.output, ...patch } };
  });
  await expect(attempt.target.submit({ params: attempt.persisted }, 'p', 'm', attempt.request))
    .rejects.toThrow('已变更');
  expect(executeNodeDirect).not.toHaveBeenCalled();
  expect(attempt.rollback(true)).toBe(false);
  expect(mock.state.updateNodeData).toHaveBeenCalledTimes(1);
});

it.each(['edit', 'model', 'lock', 'permission', 'reopen'])('never rolls back over a later %s', reason => {
  const { saved, attempt } = startUpscale();
  mock.state.nodes[0].data = {
    ...saved,
    ...(reason === 'edit' ? { params: { ...saved.params, extra: 'remote' } } : {}),
    ...(reason === 'model' ? { model: 'changed' } : {}),
    ...(reason === 'lock' ? { locked: true } : {}),
  };
  if (reason === 'permission') mock.state.canEditActiveCanvas = false;
  if (reason === 'reopen') canvasModuleBag.canvasEpoch += 2;
  expect(attempt.rollback(true)).toBe(false);
  expect(mock.state.updateNodeData).not.toHaveBeenCalled();
});

it('keeps upscale credentials transient and restores the unchanged params once on failure', async () => {
  const { saved, attempt } = startUpscale();
  mock.state.updateNodeData.mockImplementationOnce(async () => { mock.state.nodes[0].data = saved; });
  vi.mocked(executeNodeDirect).mockRejectedValueOnce(new Error('rejected'));
  await expect(attempt.target.submit({ params: attempt.persisted }, 'p', 'm', attempt.request)).rejects.toThrow('rejected');
  expect(executeNodeDirect).toHaveBeenCalledExactlyOnceWith('n', 'p', 'm', {
    ...attempt.persisted, draft_task_id: 'source',
  });
  expect(attempt.rollback(true)).toBe(true);
  expect(attempt.rollback(true)).toBe(false);
  expect(mock.state.updateNodeData.mock.calls[0][1].params).not.toHaveProperty('draft_task_id');
  expect(mock.state.updateNodeData).toHaveBeenLastCalledWith(
    'n', { params: { resolution: '480p', is_draft: true } }, true,
  );
});

it.each(['permission', 'reopen'])('discards a late video upload after %s', async reason => {
  const { data } = startUpscale();
  vi.mocked(uploadAssetFile).mockImplementationOnce(async () => {
    if (reason === 'permission') mock.state.canEditActiveCanvas = false;
    else canvasModuleBag.canvasEpoch += 2;
    return { id: 'late', url: '/late', thumbnail_url: '/thumb', duration: 3 };
  });
  await uploadNodeMedia('n', data, new File(['data'], 'late.mp4'));
  expect(mock.state.updateNodeData).not.toHaveBeenCalled();
});

it('clears the active paid task on upload while keeping prior video versions', async () => {
  const { data } = startUpscale();
  const earlier = { version: 1, prompt: 'p', created_at: 'today', vendor_task_id: 'source' };
  mock.state.nodes[0].data = { ...data, output: { ...data.output, versions: [earlier] } };
  vi.mocked(uploadAssetFile).mockResolvedValueOnce({ id: 'new', url: '/new', thumbnail_url: '/thumb', duration: 3 });
  await uploadNodeMedia('n', data, new File(['a'], 'new.mp4'));
  const patch = mock.state.updateNodeData.mock.calls[0][1];
  expect(patch.params).not.toHaveProperty('draft_task_id');
  expect(patch.output).not.toHaveProperty('vendor_task_id');
  expect(patch.output.versions[0]).toEqual(earlier);
  expect(patch.output.active_version).toBe(2);
});

it.each(['saved', 'rejected'])('respects a newer run taking over while the edit is being %s', async outcome => {
  mock.runtime.nodeRuntime = { n: { status: 'generating', progress: 15 } };
  mock.state.updateNodeData.mockImplementationOnce(async () => {
    await Promise.resolve();
    mock.runtime.nodeRuntime = { n: { status: 'generating', progress: 52 } };
    if (outcome === 'rejected') throw new Error('late write failure');
  });
  await submitStudioNode('ref', 'n', { prompt: 'p' }, 'failed');
  expect(executeNodeDirect).not.toHaveBeenCalled();
  expect(mock.runtime.setNodeRuntime).not.toHaveBeenCalled();
});

it('allows retry only for a restored upscale with the same sample and model', () => {
  const { saved, attempt } = startUpscale();
  mock.state.nodes[0].data = saved;
  mock.state.updateNodeData.mockImplementationOnce((_id, patch) => {
    mock.state.nodes[0].data = { ...saved, ...patch };
  });
  expect(attempt.canRetry()).toBe(false);
  expect(attempt.rollback(true)).toBe(true);
  expect(attempt.canRetry()).toBe(true);
  const restored = mock.state.nodes[0].data;
  mock.state.nodes[0].data = { ...restored, model: 'replacement' };
  expect(attempt.canRetry()).toBe(false);
  mock.state.nodes[0].data = { ...restored, output: { ...saved.output, active_version: 3, vendor_task_id: 'other' } };
  expect(attempt.canRetry()).toBe(false);
});

it.each(['image', 'video', 'audio'] as const)('isolates %s upload metadata from every earlier version', async modality => {
  const first = {
    version: 1, created_at: 'today', prompt: 'old prompt', url: '/old',
    source: 'generated', asset_id: 'old', last_frame_url: '/old.png', object_key: 'old',
    duration: 9, fps: 60, transcript: 'old transcript', subtitle_text: 'old captions',
    track_type: 'voice', voice_clone_id: 'old-voice', vendor_task_id: 'old-task',
  };
  const initial = {
    title: 'node', prompt: '', modality, executionMode: 'manual' as const,
    output: { ...first, active_version: 1, versions: [first], versions_trimmed: true, versions_count: 8 },
  };
  mock.state.nodes[0].data = initial;
  vi.mocked(uploadAssetFile).mockResolvedValueOnce({
    id: 'new', url: '/new', thumbnail_url: '/thumb', width: 900, height: 1600,
  });
  await uploadNodeMedia('n', initial, new File(['x'], 'new'));
  const output = mock.state.updateNodeData.mock.calls[0][1].output;
  expect(output).toMatchObject({ active_version: 9, versions_trimmed: true, asset_id: 'new', url: '/new' });
  expect(output.versions[0]).toEqual(first);
  expect(output.versions[1]).toMatchObject({
    source: 'upload', version: 9, asset_id: 'new', width: 900, height: 1600, ratio: '9:16',
  });
  for (const key of ['object_key','last_frame_url','transcript','subtitle_text','track_type','duration','fps','voice_clone_id','vendor_task_id']) {
    expect(output).not.toHaveProperty(key);
    expect(output.versions[1]).not.toHaveProperty(key);
  }
});
