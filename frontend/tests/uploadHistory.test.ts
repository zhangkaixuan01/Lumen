// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { resetEditBaselines } from '@/api/editBaselines';
import { uploadNodeMedia } from '@/components/canvas/nodes/shared/uploadNodeMedia';
import { useCanvasHotkeys } from '@/hooks/useCanvasHotkeys';
import { deletionBaseline } from '@/store/canvasDeletion';
import { flushPendingNodeMutations, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, MediaNodeData } from '@/types/canvas';

vi.mock('@/api', async original => ({
  ...await original<typeof import('@/api')>(),
  uploadAssetFile: async () => ({ id: 'asset', url: '/asset', thumbnail_url: '/thumbnail' }),
}));
vi.mock('@/lib/canvasUpload', () => ({ resolveActiveCanvasUploadSpace: () => ({}) }));

const state = useCanvasStore.getState;
const data = () => (state().nodes[0] as LumenMediaNode).data;
const initial = state();
const initialRuntime = useRuntimeStore.getState();
const upload = () => uploadNodeMedia('n', data(), new File(['data'], 'image.png', { type: 'image/png' }));
const requests: Record<string, unknown>[] = [];
let root: Root;

function Keys() {
  useCanvasHotkeys({ getViewportCenter: () => ({ x: 0, y: 0 }) });
  return null;
}

function graph(output?: MediaNodeData['output']) {
  const node: LumenMediaNode = {
    id: 'n', type: 'mediaNode', position: {x: 0, y: 0},
    data: { title: 'original', modality: 'image', prompt: '', executionMode: 'manual', params: {}, output },
  };
  useCanvasStore.setState({ activeCanvasId: 'canvas', canEditActiveCanvas: true, nodes: [node], edges: [] });
  useCanvasStore.temporal.getState().clear();
}

async function history(redo = false) {
  act(() => {
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'z', ctrlKey: true, shiftKey: redo, cancelable: true }));
  });
  await flushPendingNodeMutations();
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  root = createRoot(document.createElement('div'));
  act(() => root.render(createElement(Keys)));
  graph();
  requests.length = 0;
  vi.stubGlobal('fetch', vi.fn(async (_: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body));
    requests.push(body);
    const { active_version_id, versions_count, versions_max_version, ...output } = body.output ?? {};
    if (output.versions) output.prompt = output.versions[0].prompt;
    return Response.json({ id: 'n', config: body.config, output });
  }));
});

afterEach(async () => {
  await flushPendingNodeMutations();
  act(() => root.unmount());
  useCanvasStore.setState(initial);
  useCanvasStore.temporal.getState().clear();
  useRuntimeStore.setState(initialRuntime);
  vi.unstubAllGlobals();
  resetEditBaselines();
});

it('undo clears only the first uploaded result and redo restores it after a server refresh', async () => {
  await upload();
  const saved = data().output;
  expect(saved?.asset_id).toBe('asset');
  expect(saved).not.toHaveProperty('versions_count');
  state().upsertServerNodesAndEdges([{
    id: 'n', output: { ...saved, versions_count: 1, versions_max_version: 1 },
  }], []);
  await history();
  expect(requests[1]).toMatchObject({
    status: 'idle', output: {},
    expected: { initial_upload: saved, active_version: 1, active_version_id: null, timeline_revision: 0 },
  });
  state().upsertServerNodesAndEdges([{ id: 'n', output: {} }], []);
  await history(true);
  expect(requests[2]).toMatchObject({ status: 'done', output: saved, expected: { active_version: null } });
  expect(data().output).toMatchObject(saved!);
});

it('does not clear a collaborator replacement when undoing the preceding upload', async () => {
  await upload();
  const changed = { ...data().output, url: '/collaborator', active_version: 2 };
  state().upsertServerNodesAndEdges([{ id: 'n', output: changed }], []);
  await history();
  expect(data().output).toEqual(changed);
  expect(requests[1]?.output).toBeUndefined();
  expect(requests[1]?.config).toBeUndefined();
  expect(data().params).toMatchObject({ source: 'upload', is_uploaded: true });
});

it('evicts expired history before a queued delete, appends just the file and accepts server numbering', async () => {
  const versions = Array.from({ length: 20 }, (_, i) => ({
    version: i + 1, created_at: 'today', prompt: 'generated', url: '/' + (i + 1),
  }));
  graph({ active_version: 20, versions, url: '/20' });
  vi.mocked(fetch).mockImplementationOnce(async (_, init) => {
    const body = JSON.parse(String(init?.body));
    requests.push(body);
    const local = data().output!;
    expect(local.versions?.map(v => v.version)).toEqual(Array.from({ length: 20 }, (_, i) => i + 2));
    expect(deletionBaseline(state(), ['n'], 'delete').nodes.n.output).toMatchObject({ versions_count: 20 });
    void state().updateNodeData('n', { title: 'later edit' });
    const confirmed = { ...body.output.versions[0], version: 22 };
    return Response.json({
      id: 'n', title: 'stale',
      output: { url: '/asset', active_version: 22, versions: [...versions.slice(2), { version: 21 }, confirmed] },
    });
  });
  await upload();
  expect(requests[0]).toMatchObject({
    output: { active_version: 21, versions: [{ version: 21, url: '/asset' }] },
    expected: { active_version: 20, config: { locked: false } },
  });
  expect(data().title).toBe('later edit');
  expect(data().output?.active_version).toBe(22);
  expect(deletionBaseline(state(), ['n'], 'delete').nodes.n.output).toMatchObject({
    versions_count: 20, active_version: 22,
  });
});

it('ignores a late upload receipt once a newer output has replaced the optimistic result', async () => {
  vi.mocked(fetch).mockImplementationOnce(async () => {
    void state().updateNodeData('n', { output: { url: '/newer', active_version: 7 } }, false);
    return Response.json({ id: 'n', output: { url: '/older', active_version: 4 } });
  });
  await upload();
  expect(data().output).toMatchObject({ url: '/newer', active_version: 7 });
});

it.each([false, true])('redoes an upload after undo reconciles retained history (trimmed: %s)', async (trimmed) => {
  const first = { version: 1, created_at: 'today', prompt: 'generated', url: '/first' };
  graph({ active_version: 1, versions: [first], url: '/first', prompt: 'generated' });
  let versions = [first];
  vi.mocked(fetch).mockImplementation(async (_, init) => {
    const body = JSON.parse(String(init?.body));
    requests.push(body);
    if (body.output?.versions) versions = [first, body.output.versions.at(-1)];
    const active = versions.find(v => v.version === body.output?.active_version)!;
    return Response.json({
      id: 'n', config: body.config,
      output: { active_version: active.version, prompt: active.prompt, url: active.url, versions },
    });
  });
  await upload();
  await history();
  expect(requests[1]).toMatchObject({ output: { active_version: 1 } });
  state().upsertServerNodesAndEdges([{
    id: 'n', output: {
      active_version: 1, url: '/first', prompt: 'generated', versions: trimmed ? [first] : versions,
      versions_trimmed: trimmed, versions_count: 2, versions_max_version: 2,
    },
  }], []);
  await history(true);
  expect(requests[2]).toMatchObject({ output: { active_version: 2 } });
  expect(requests[2].output).not.toHaveProperty('versions');
  expect(data().output?.url).toBe('/asset');
});

it.each([false, true])('handles an initial file snapshot received before the upload reply (replacement: %s)', async replacement => {
  let unlock!: () => void;
  const gate = new Promise<void>(resolve => { unlock = resolve; });
  let server!: (output: NonNullable<MediaNodeData['output']>) => void;
  const saved = new Promise<NonNullable<MediaNodeData['output']>>(resolve => { server = resolve; });
  vi.mocked(fetch).mockImplementationOnce(async (_, init) => {
    const body = JSON.parse(String(init?.body));
    requests.push(body);
    const { active_version_id, versions_count, versions_max_version, ...output } = body.output;
    output.prompt = output.versions[0].prompt;
    server(output);
    await gate;
    return Response.json({ id: 'n', config: body.config, output });
  });
  const uploading = upload();
  const savedOutput = await saved;
  const snapshot = { ...savedOutput, versions_count: 1, versions_max_version: 1,
    ...(replacement ? { prompt: 'another edit' } : {}) };
  state().upsertServerNodesAndEdges([{ id: 'n', output: snapshot }], []);
  const undoing = history();
  unlock();
  await Promise.all([uploading, undoing]);
  if (replacement) {
    expect(data().output).toEqual(snapshot);
    expect(requests[1]?.output).toBeUndefined();
  } else {
    expect(requests[1]).toMatchObject({ status: 'idle', output: {}, expected: { initial_upload: { asset_id: 'asset' } } });
    expect(data().output?.url).toBeUndefined();
  }
});
