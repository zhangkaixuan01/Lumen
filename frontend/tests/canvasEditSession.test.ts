// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { type AuthUser } from '@/api/auth';
import { batchDeleteCanvasNodesApi, batchUpdateCanvasNodesApi, restoreCanvasNodes } from '@/api/canvasElements';
import { guardNode } from '@/api/editBaselines';
import { observeWriteFailures } from '@/store/canvasMutationQueue';
import { useAuthStore } from '@/store/useAuthStore';
import { flushPendingNodeMutations, useCanvasStore } from '@/store/useCanvasStore';
import type { LumenMediaNode } from '@/types/canvas';

const canvas = useCanvasStore.getState;
const session = useAuthStore.getState;
const node = (id: string): LumenMediaNode => ({
  id, type: 'mediaNode', position: { x: 0, y: 0 },
  data: { modality: 'text', title: id, prompt: '', executionMode: 'manual' },
});
const canvasId = 'shared';
function signIn(id: string) {
  session().setSession(id, { id } as AuthUser);
  useCanvasStore.setState({ activeCanvasId: canvasId, canEditActiveCanvas: true, canvasSettings: {} });
}

beforeEach(() => signIn('A'));
afterEach(() => {
  session().logout();
  vi.unstubAllGlobals();
});

function switchUser() {
  session().logout();
  signIn('B');
  useCanvasStore.setState({ nodes: [node('new')] });
  const history = useCanvasStore.temporal.getState().pastStates;
  expect(history.length).toBeGreaterThan(0);
  return history;
}

it.each(['node', 'edge', 'frame', 'error'])('isolates a delayed %s deletion from the next account', async (mode) => {
  useCanvasStore.setState({
    nodes: [node('x'), { ...node('a'), data: { ...node('a').data, modality: 'image', output: { url: 'first' } } },
      { ...node('b'), data: { ...node('b').data, modality: 'video', params: { first_frame_url: 'first' } } },
      node('c')],
    edges: [
      { id: 'ab', source: 'a', target: 'b', data: { slot: 'first_frame' } },
      { id: 'bc', source: 'b', target: 'c' },
    ],
  });
  const reply = Promise.withResolvers<Response>();
  const fetch = vi.fn((_url: string, _init: RequestInit) => reply.promise);
  vi.stubGlobal('fetch', fetch);
  const remove = canvas().removeNodesAndEdges(mode === 'node' ? ['x'] : [], mode === 'edge' ? ['ab', 'bc'] : ['ab']);
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledOnce());
  expect(fetch.mock.calls[0][1].headers).toMatchObject({ Authorization: 'Bearer A' });
  const history = switchUser();
  const failure = vi.fn();
  const stop = observeWriteFailures(new Set(['a', 'b', 'x']), failure);
  if (mode === 'error') reply.reject(new Error('timeout'));
  else reply.resolve(Response.json({ deleted_ids: ['x'], skipped_locked_ids: [] }));
  try {
    expect(await remove).toBe(false);
    expect(failure).not.toHaveBeenCalled();
  } finally {
    stop();
  }
  expect(fetch).toHaveBeenCalledOnce();
  expect(useCanvasStore.temporal.getState().pastStates).toBe(history);
  expect(canvas().nodes.map(n => n.id)).toEqual(['new']);
  await expect(restoreCanvasNodes(canvasId, ['x'])).rejects.toThrow('缺少删除记录');
});

it('finishes the original operation when the same account only navigates to another canvas', async () => {
  useCanvasStore.setState({
    nodes: [node('a'), node('b'), node('x')],
    edges: [{ id: 'ab', source: 'a', target: 'b' }],
  });
  const reply = Promise.withResolvers<Response>();
  const fetch = vi.fn((url: string) => url.endsWith('/batch-delete') ? reply.promise : Promise.resolve(Response.json({})));
  vi.stubGlobal('fetch', fetch);
  const remove = canvas().removeNodesAndEdges(['x'], ['ab']);
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledOnce());
  useCanvasStore.setState({ activeCanvasId: 'other' });
  reply.resolve(Response.json({ deleted_ids: ['x'], skipped_locked_ids: [] }));
  expect(await remove).toBe(true);
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([
    '/api/v1/canvases/shared/nodes/batch-delete', '/api/v1/canvases/shared/edges/ab',
  ]);
});

it.each(['update', 'delete'])('stops additional %s chunks and ignores stale decoded replies', async (mode) => {
  const ids = Array.from({ length: 501 }, (_, i) => String(i));
  const body = Promise.withResolvers<unknown>();
  const json = vi.fn(() => body.promise);
  const fetch = vi.fn(async () => ({ ok: true, json }));
  vi.stubGlobal('fetch', fetch);
  const result = mode === 'update'
    ? batchUpdateCanvasNodesApi(canvasId, ids.map(id => ({ id, width: 999 })))
    : batchDeleteCanvasNodesApi(canvasId, ids);
  await vi.waitFor(() => expect(json).toHaveBeenCalledOnce());
  switchUser();
  body.resolve({ updated: [{ id: '0', width: 999 }], deleted_ids: ['0'] });
  await expect(result).rejects.toThrow('登录状态已变更');
  expect(fetch).toHaveBeenCalledOnce();
  expect(guardNode(canvasId, '0', { width: 300 })).toEqual({ width: 300 });
  await expect(restoreCanvasNodes(canvasId, ['0'])).rejects.toThrow('缺少删除记录');
});

it.each(['paste', 'template'])('stops a %s edge still waiting for its source to save', async (mode) => {
  const source = Promise.withResolvers<Response>();
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body));
    if (url.endsWith('/nodes') && body.title.startsWith('a')) return source.promise;
    return Response.json(body);
  });
  vi.stubGlobal('fetch', fetch);
  if (mode === 'paste') {
    useCanvasStore.setState({ nodes: [node('a'), node('b')], edges: [{ id: 'ab', source: 'a', target: 'b' }] });
    canvas().copyNodes(['a', 'b'], { clearOsClipboard: false });
    canvas().pasteClipboardNodes();
  } else {
    canvas().applyWorkflowTemplate({
      id: 'example', name: 'sample', description: '', created_at: '', space_type: 'personal',
      graph_data: {
        nodes: ['a', 'b'].map(key => ({ key, title: key, node_type: 'text', dx: 0, dy: 0 })),
        edges: [{ source: 'a', target: 'b' }],
      },
    }, { x: 0, y: 0 });
  }
  await vi.waitFor(() => expect(fetch.mock.calls.length).toBeGreaterThanOrEqual(2));
  expect(canvas().edges.some(e => e.id !== 'ab')).toBe(true);
  const flush = flushPendingNodeMutations();
  switchUser();
  source.resolve(Response.json({ id: 'old' }));
  await flush;
  expect(fetch.mock.calls.filter(([url]) => url.endsWith('/edges'))).toEqual([]);
  expect(canvas().nodes.map(n => n.id)).toEqual(['new']);
});
