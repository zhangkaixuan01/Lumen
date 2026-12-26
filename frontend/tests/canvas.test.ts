// @vitest-environment jsdom
import { describe, expect, it, vi, afterEach } from 'vitest';
import { deleteCanvasNodeApi, restoreCanvasNodes } from '@/api/canvasElements';
import {
  completeGraphEdit,
  confirmVersionSelection,
  versionBaseline,
  finishGraphDrag,
  groupFrameEdits,
  mediaEdit,
  prepareHistoryStep,
  rememberGraphEdit,
} from '@/store/canvasHistory';
import { fetchCanvases } from '@/api/workspace';
import type { LumenMediaNode } from '@/types/canvas';

const node = (id: string, title: string, prompt: string): LumenMediaNode => ({
  id,
  type: 'mediaNode',
  position: { x: 0, y: 0 },
  data: { title, prompt, modality: 'text', executionMode: 'manual' },
});

afterEach(() => vi.unstubAllGlobals());

describe('collaborative canvas history', () => {
  it('does not include unrelated configuration when renaming', () => {
    const before = node('a', 'first', 'old');
    const after = node('a', 'renamed', 'old');
    expect(mediaEdit(after.data, before.data, { title: 'renamed' })).toEqual({
      title: 'renamed',
      expected: { title: 'first' },
    });
  });

  it('undo changes only the local field and preserves new data on both nodes', () => {
    const b = node('b', 'cut', 'v1');
    const old = { nodes: [node('a', 'first', 'v1'), b], edges: [] };
    const entry = rememberGraphEdit(old, { nodes: [node('a', 'new', 'v1'), b], edges: [] });
    const latest = node('b', 'cut', 'v2');
    prepareHistoryStep(entry, { nodes: [node('a', 'new', 'v2'), latest], edges: [] });
    expect(entry.nodes[0].data).toMatchObject({ title: 'first', prompt: 'v2' });
    expect(entry.nodes[1]).toBe(latest);
  });

  it('does not undo a concurrent edit of the same field', () => {
    const entry = rememberGraphEdit(
      { nodes: [node('a', 'before', '')], edges: [] },
      { nodes: [node('a', 'local', '')], edges: [] },
    );
    prepareHistoryStep(entry, { nodes: [node('a', 'remote', '')], edges: [] });
    expect(entry.nodes[0].data.title).toBe('remote');
  });

  it('merges a paginated workspace and keeps explicit limits', async () => {
    const page = Array.from({ length: 100 }, (_, i) => ({
      id: String(i),
      updated_at: '2026-01-01T00:00:00Z',
    }));
    const send = vi.fn(async (path: string) =>
      Response.json(path.includes('before_id=99') ? [{ id: '100' }] : page),
    );
    vi.stubGlobal('fetch', send);
    expect(await fetchCanvases({ rootOnly: true })).toHaveLength(101);
    expect(send.mock.calls[1][0]).toContain('before_updated_at=');
    await fetchCanvases({ limit: 3 });
    expect(send).toHaveBeenCalledTimes(3);
  });
});

describe('compound history entries', () => {
  it('undo removes the node and every edge created by a single branch action', () => {
    const source = node('src', 'source', '');
    const added = node('added', 'new', '');
    const first = { nodes: [source, added], edges: [] };
    const entry = rememberGraphEdit({ nodes: [source], edges: [] }, first);
    const linked = { ...first, edges: [{ id: 'edge', source: 'src', target: 'added' }] };
    completeGraphEdit(entry, first, linked);
    expect(prepareHistoryStep(entry, linked)).toBe(true);
    expect(entry.nodes).toEqual([source]);
    expect(entry.edges).toEqual([]);
  });

  it('blocks undo of creation after another editor changes the node or adds a connection', () => {
    const source = node('src', 'source', '');
    const added = node('added', 'new', '');
    const first = { nodes: [source, added], edges: [] };
    const entry = rememberGraphEdit({ nodes: [source], edges: [] }, first);
    expect(
      prepareHistoryStep(entry, { nodes: [source, node('added', 'new', 'remote')], edges: [] }),
    ).toBe(false);
    expect(
      prepareHistoryStep(entry, {
        ...first,
        edges: [{ id: 'remote', source: 'src', target: 'added' }],
      }),
    ).toBe(false);
    expect(
      prepareHistoryStep(entry, { nodes: [source, { ...added, selected: true }], edges: [] }),
    ).toBe(true);
  });

  it.each([false, true])(
    'records the drop position and respects subsequent moves (remote=%s)',
    (remote) => {
      const start = node('src', 'source', '');
      const moving = { ...start, dragging: true, position: { x: 1, y: 2 } };
      const end = { ...start, dragging: false, position: { x: 50, y: 60 } };
      const entry = rememberGraphEdit(
        { nodes: [start], edges: [] },
        { nodes: [moving], edges: [] },
      );
      finishGraphDrag(entry, [end]);
      const current = remote ? { ...end, position: { x: 70, y: 80 } } : end;
      expect(prepareHistoryStep(entry, { nodes: [current], edges: [] })).toBe(true);
      expect(entry.nodes[0].position).toEqual(remote ? current.position : start.position);
    },
  );

  it('undo recognizes normalized server selections and preserves newer remote output', () => {
    const first = node('n', 'cut', '');
    first.data.output = { active_version: 1, text: 'old' };
    const picked = node('n', 'cut', '');
    picked.data.output = { active_version: 2, is_draft: false, text: 'new' };
    const server = node('n', 'cut', '');
    server.data.output = { active_version: 2, text: 'new' };
    confirmVersionSelection(picked.data.output, server.data.output, 4);
    expect(versionBaseline(picked.data).timeline_revision).toBe(4);
    const step = () =>
      rememberGraphEdit({ nodes: [first], edges: [] }, { nodes: [picked], edges: [] });
    const undo = step();
    expect(prepareHistoryStep(undo, { nodes: [server], edges: [] })).toBe(true);
    expect(undo.nodes[0].data.output).toEqual(first.data.output);
    const remote = node('n', 'cut', '');
    remote.data.output = { active_version: 3, text: 'remote' };
    const stale = step();
    prepareHistoryStep(stale, { nodes: [remote], edges: [] });
    expect(stale.nodes[0].data.output).toEqual(remote.data.output);
  });

  it('only records confirmed deletion IDs and forgets consumed snapshots', async () => {
    const send = vi
      .fn()
      .mockResolvedValueOnce(new Response('failure', { status: 409 }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValueOnce(Response.json({ restored: [], edge_ids: [] }));
    vi.stubGlobal('fetch', send);
    await expect(deleteCanvasNodeApi('c', 'test')).rejects.toThrow();
    await expect(restoreCanvasNodes('c', ['test'])).rejects.toThrow('缺少删除记录');
    await deleteCanvasNodeApi('c', 'test');
    await restoreCanvasNodes('c', ['test']);
    expect(JSON.parse(send.mock.calls[2][1].body).operation_ids[0]).toBe(
      new URL(send.mock.calls[1][0], 'http://localhost').searchParams.get('operation_id'),
    );
    await expect(restoreCanvasNodes('c', ['test'])).rejects.toThrow('缺少删除记录');
  });
});

it('groups frame exchanges while preserving unrelated node and endpoint edits', () => {
  function move(id: string, from: string, slot: string) {
    const edge = { id, source: id + '-src', target: 'video', sourceHandle: null, targetHandle: null };
    return { ...edge, prevEd: { ...edge, data: { slot: from, created_at: 'date' } }, slot, curMeta: { slot } };
  }
  const a = move('a', 'first_frame', 'last_frame');
  const b = move('b', 'last_frame', 'first_frame');
  const config = { params: { ratio: '1:1' } };
  const expected = { config: { params: {} } };
  const patch = { id: 'video', payload: { config, expected } };
  const other = { ...patch, id: 'other' };
  const pair = groupFrameEdits([a, b], [patch, other]);
  expect(pair.edges).toEqual([a]);
  expect(pair.nodes).toEqual([other]);
  expect(pair.linked.get('a')).toMatchObject({
    slot_changes: [{ id: 'b', slot: 'first_frame', expected_slot: 'last_frame', expected: { source_node_id: 'b-src' } }],
    node_changes: [{ id: 'video', config, expected: expected.config }],
  });
  const rename = { ...patch, payload: { ...patch.payload, title: 'keep' } };
  const reconnect = { ...b, source: 'third' };
  const edit = groupFrameEdits([a, reconnect], [rename]);
  expect(edit.edges).toEqual([reconnect]);
  expect(edit.nodes).toEqual([rename]);
  expect(edit.linked.get('b')?.node_changes).toBeUndefined();
});
