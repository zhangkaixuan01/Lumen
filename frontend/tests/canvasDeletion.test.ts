// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ReactFlowProvider } from '@xyflow/react';
import { clearDeleteHistory } from '@/api/canvasElements';
import { resetEditBaselines } from '@/api/editBaselines';
import { CanvasBottomRightControls } from '@/components/canvas/CanvasBottomRightControls';
import { useCanvasHotkeys } from '@/hooks/useCanvasHotkeys';
import { deletionBaseline } from '@/store/canvasDeletion';
import { flushPendingNodeMutations, mapApiNodes, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { ApiNodeRecord, LumenEdge, LumenGroupNode, LumenMediaNode, LumenNode, MediaNodeData } from '@/types/canvas';

const node = (id: string, patch: Partial<MediaNodeData> = {}): LumenMediaNode => ({
  id, type: 'mediaNode', position: { x: 30, y: 40 },
  data: { modality: 'text', title: id, prompt: '', executionMode: 'manual', ...patch },
});
const group = (ids: string[]): LumenGroupNode => ({
  id: 'group', type: 'groupNode', position: { x: 0, y: 0 },
  data: { title: '组', memberNodeIds: ids },
});
const edge: LumenEdge = { id: 'ab', source: 'a', target: 'b', selected: true };
const canvas = useCanvasStore.getState;
const runtime = useRuntimeStore.getState;
const initial = canvas();
const initialRuntime = runtime();
let host: HTMLElement;
let root: Root;
const requests: { url: string; method: string; body: Record<string, unknown> }[] = [];

function Keys() {
  useCanvasHotkeys({ getViewportCenter: () => ({ x: 300, y: 200 }) });
  return null;
}
function key(key: string, options: KeyboardEventInit = {}) {
  act(() => { window.dispatchEvent(new KeyboardEvent('keydown', { key, cancelable: true, ...options })); });
}
function clipboard(event: 'copy' | 'paste', values = new Map<string, string>()) {
  const e = new Event(event, { cancelable: true });
  Object.defineProperty(e, 'clipboardData', { value: {
    files: [], items: [],
    getData: (key: string) => values.get(key) ?? '',
    setData: (key: string, value: string) => values.set(key, value),
  } });
  act(() => { window.dispatchEvent(e); });
  return values;
}
function graph(nodes: LumenNode[], edges: LumenEdge[] = []) {
  act(() => useCanvasStore.setState({ nodes, edges }));
  useCanvasStore.temporal.getState().clear();
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body ?? '{}'));
    requests.push({ url, method: init.method ?? 'GET', body });
    if (url.endsWith('/batch-delete')) return Response.json({ deleted_ids: body.node_ids, skipped_locked_ids: [] });
    if (url.endsWith('/restore')) return Response.json({ restored: [], edge_ids: ['ab'] });
    if (url.endsWith('/nodes') || url.endsWith('/edges')) return Response.json(body);
    return Response.json({ id: url.split('/').pop(), ...body });
  }));
  useCanvasStore.setState({ canEditActiveCanvas: true, activeCanvasId: 'test-canvas', canvasSettings: {} });
  useRuntimeStore.setState({ showToast: vi.fn() });
  requests.length = 0;
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
  act(() => root.render(createElement(Keys)));
});
afterEach(async () => {
  await flushPendingNodeMutations();
  act(() => root.unmount());
  host.remove();
  useCanvasStore.setState(initial);
  useRuntimeStore.setState(initialRuntime);
  useCanvasStore.temporal.getState().clear();
  resetEditBaselines();
  clearDeleteHistory();
  vi.unstubAllGlobals();
});

it('deletes an empty group without reattaching the members still underneath it', async () => {
  graph([group(['a', 'b']), node('a'), node('b')], [edge]);
  canvas().detachNodeFromGroup('a');
  canvas().detachNodeFromGroup('b');
  canvas().deleteGroupWithMembers('group');
  await flushPendingNodeMutations();
  expect(canvas().nodes.map(n => n.id)).toEqual(['a', 'b']);
  expect(canvas().edges).toHaveLength(1);
  expect(requests.at(-1)?.body).toMatchObject({
    node_ids: ['group'], force: false, expected: { groups: { group: [] } },
  });
  const record = { id: 'a', node_type: 'text', title: 'A', position_x: 25, position_y: 35, config: {} } as ApiNodeRecord;
  const reload = (config: Record<string, unknown>) => mapApiNodes([
    { ...record, id: 'g', config: { is_group: true, ...config } }, record,
  ])[0].data.memberNodeIds;
  expect(reload({ member_node_ids: [] })).toEqual([]);
  expect(reload({ member_node_ids: null })).toEqual([]);
  expect(reload({})).toEqual(['a']);
});

it('retains locked group members and never expands an ungroup action', async () => {
  graph([group(['a', 'b']), node('a', { locked: true }), node('b')]);
  canvas().deleteGroupWithMembers('group');
  await flushPendingNodeMutations();
  expect(canvas().nodes.map(n => n.id)).toEqual(['a']);
  expect(requests.at(-1)?.body.node_ids).toEqual(['group', 'b']);
  graph([group(['a', 'b']), node('a'), node('b')]);
  canvas().ungroupNode('group');
  await flushPendingNodeMutations();
  expect(canvas().nodes.map(n => n.id)).toEqual(['a', 'b']);
  expect(requests.at(-1)?.body.node_ids).toEqual(['group']);
});

it('deleting a pasted selection leaves original and crossing edges intact', async () => {
  const outside = { ...edge, id: 'bc', source: 'b', target: 'c' };
  graph([{ ...node('a'), selected: true }, { ...node('b'), selected: true }, node('c')], [edge, outside]);
  key('c', { ctrlKey: true });
  clipboard('paste', clipboard('copy'));
  const copies = canvas().nodes.filter(n => n.selected);
  expect(copies).toHaveLength(2);
  expect(canvas().edges.filter(e => e.selected)).toEqual([]);
  expect(canvas().edges).toHaveLength(3);
  key('Backspace');
  await flushPendingNodeMutations();
  expect(canvas().edges.map(e => e.id)).toEqual(['ab', 'bc']);
  expect(requests.some(r => r.method === 'DELETE')).toBe(false);
  expect(requests.at(-1)?.body.node_ids).toEqual(copies.map(n => n.id));
});

it('a native copy event replaces a previous keyboard copy without a keydown', async () => {
  graph([{ ...node('a'), selected: true }, node('b')]);
  clipboard('copy');
  graph([node('a'), { ...node('b'), selected: true }]);
  clipboard('paste', clipboard('copy'));
  expect(canvas().clipboardNodes.map(n => n.id)).toEqual(['b']);
  expect(canvas().nodes.at(-1)?.data.title).toContain('b');
  await flushPendingNodeMutations();
});

const visible = { id: 'v7', version: 7, text: 'snapshot', prompt: 'original', created_at: 'today' };
const partialHistory = {
  text: visible.text, active_version: 7, active_version_id: visible.id,
  versions: [visible], versions_count: 20, versions_max_version: 26, versions_trimmed: true,
};
const retainedHistory = { ...partialHistory, versions_count: 1, versions_max_version: 7, versions_trimmed: false };

it.each(['shortcut', 'native'])('preserves the %s snapshot and warns about unloaded versions across canvases', async copy => {
  graph([{ ...node('source', { output: partialHistory }), selected: true }]);
  if (copy === 'shortcut') key('c', { ctrlKey: true });
  const values = clipboard('copy');
  expect(runtime().showToast).toHaveBeenCalledExactlyOnceWith(expect.stringContaining('仅复制已加载'), 'warning');
  expect(canvas().clipboardNodes[0].data.output).toEqual(partialHistory);
  expect(canvas().nodes[0].data.output).toEqual(partialHistory);
  expect(requests).toHaveLength(0);
  // The source changes after copy and the destination initially lacks edit permission.
  graph([node('source', { output: { text: 'newer' } })]);
  useCanvasStore.setState({ activeCanvasId: 'destination', canEditActiveCanvas: false });
  graph([]);
  clipboard('paste', values);
  expect(canvas().nodes).toHaveLength(0);
  expect(runtime().showToast).toHaveBeenCalledTimes(1);
  useCanvasStore.setState({ canEditActiveCanvas: true });
  clipboard('paste', values);
  await flushPendingNodeMutations();
  expect(runtime().showToast).toHaveBeenLastCalledWith(expect.stringContaining('复制时已加载'), 'warning');
  expect(canvas().nodes[0].data.output).toEqual(retainedHistory);
  expect(canvas().clipboardNodes[0].data.output).toEqual(partialHistory);
  expect(requests).toHaveLength(1);
  expect(requests[0]).toMatchObject({
    method: 'POST', url: expect.stringContaining('/destination/nodes'), body: { output: retainedHistory },
  });
});

it('keeps all loaded entries, non-contiguous numbers and the active ID in a mixed toolbar copy', async () => {
  const complete = {
    ...partialHistory, versions_count: 2, versions_trimmed: false,
    versions: [visible, { ...visible, id: 'v26', version: 26, text: 'later' }],
  };
  graph([node('a', { output: partialHistory }), node('b', { output: complete })]);
  canvas().copyNodes(['a', 'b']);
  expect(runtime().showToast).toHaveBeenCalledExactlyOnceWith(expect.stringContaining('仅复制已加载'), 'warning');
  canvas().pasteClipboardNodes();
  await flushPendingNodeMutations();
  expect(requests.map(r => r.body.output)).toEqual([retainedHistory, complete]);
  vi.mocked(runtime().showToast).mockClear();
  canvas().copyNodes(['b'], { clearOsClipboard: false });
  canvas().pasteClipboardNodes();
  await flushPendingNodeMutations();
  expect(runtime().showToast).not.toHaveBeenCalled();
  expect(requests[2].body.output).toEqual(complete);
});

it('counts only actual entries in Ctrl+D copies when the legacy snapshot omitted its trimmed flag', async () => {
  const { versions_trimmed, ...legacy } = partialHistory;
  graph([{ ...node('a', { output: legacy }), selected: true }]);
  key('d', { ctrlKey: true });
  await flushPendingNodeMutations();
  expect(requests).toHaveLength(1);
  expect(requests[0].body.output).toEqual(retainedHistory);
  expect(canvas().nodes[0].data.output).toEqual(legacy);
  expect(runtime().showToast).toHaveBeenCalledExactlyOnceWith(expect.stringContaining('副本仅包含已加载'), 'warning');
});

it('selects each Ctrl+D copy, so an immediate Backspace never removes the original or its edges', async () => {
  graph([{ ...node('a'), selected: true }, node('b')], [edge]);
  key('d', { ctrlKey: true });
  const first = canvas().nodes.at(-1)!;
  expect(canvas().nodes.filter(n => n.selected).map(n => n.id)).toEqual([first.id]);
  expect(canvas().edges[0].selected).toBe(false);
  key('d', { ctrlKey: true });
  const second = canvas().nodes.at(-1)!;
  expect(second.position).not.toEqual(first.position);
  expect(canvas().nodes.filter(n => n.selected).map(n => n.id)).toEqual([second.id]);
  expect(useCanvasStore.temporal.getState().pastStates).toHaveLength(2);
  key('Backspace');
  await flushPendingNodeMutations();
  expect(canvas().nodes.map(n => n.id)).toEqual(['a', 'b', first.id]);
  expect(canvas().edges.map(e => e.id)).toEqual(['ab']);
  expect(requests.at(-1)?.body.node_ids).toEqual([second.id]);
  expect(requests.some(r => r.method === 'DELETE')).toBe(false);
});

it('never deletes adjacent edges of a partial group, but still supports edge-only deletion', async () => {
  graph([group(['a', 'b']), { ...node('a'), selected: true }, node('b')], [edge]);
  key('Delete');
  expect(canvas().edges).toHaveLength(1);
  expect(runtime().showToast).toHaveBeenCalledWith(expect.stringContaining('完整分组'), 'warning');
  expect(requests).toHaveLength(0);
  graph([group(['a', 'b']), node('a'), node('b')], [edge]);
  key('Delete');
  await flushPendingNodeMutations();
  expect(canvas().edges).toHaveLength(0);
  expect(requests.at(-1)).toMatchObject({ method: 'DELETE', url: expect.stringContaining('/edges/ab') });
});

it('uses one opt-in confirmation for shortcuts and ordinary menu deletes, not reviewed cleanup', async () => {
  const confirm = vi.fn(() => false);
  vi.stubGlobal('confirm', confirm);
  graph([{ ...node('a'), selected: true }, node('b')], [edge]);
  useCanvasStore.setState({ canvasSettings: { allow_node_lock: true } });
  key('Backspace');
  expect(await canvas().removeNodes(['a', 'b'])).toBe(false);
  expect(confirm).toHaveBeenCalledTimes(2);
  expect(requests).toHaveLength(0);
  expect(canvas().nodes).toHaveLength(2);
  expect(await canvas().removeNodes(['a'], 'cleanup')).toBe(true);
  expect(confirm).toHaveBeenCalledTimes(2);
  expect(requests[0].body).toMatchObject({
    force: false,
    expected: { purpose: 'cleanup', nodes: { a: { config: { prompt: '' } } }, edges: { ab: ['a', 'b', null] } },
  });
});

it('blocks stale protected cleanup and invalidates the optimistic undo on server rejection', async () => {
  graph([node('a')]);
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ detail: '节点已锁定' }, { status: 409 })));
  expect(await canvas().removeNodes(['a'], 'cleanup')).toBe(false);
  expect(useCanvasStore.temporal.getState().pastStates).toHaveLength(0);
});

it('keeps the removal baseline small and checks group, frame edge and hidden versions', () => {
  const snapshot = deletionBaseline({
    nodes: [node('a', { output: { text: 'review', versions_count: 4 } }), node('b'), group(['a', 'b'])],
    edges: [{ ...edge, data: { slot: 'last_frame' } }],
  }, ['a'], 'history');
  expect(snapshot).toMatchObject({
    nodes: { a: { output: { text: 'review', versions_count: 4 } } },
    groups: { group: ['a', 'b'] }, edges: { ab: ['a', 'b', 'last_frame'] },
  });
});

it('clears stale controlled selection on interaction lock', () => {
  graph([{ ...node('a'), selected: true }, node('b')], [edge]);
  act(() => root.render(createElement(ReactFlowProvider, { children: createElement(CanvasBottomRightControls) })));
  const lock = host.querySelector<HTMLButtonElement>('[aria-label="锁定拖拽、选取和连线"]');
  expect(lock).toBeTruthy();
  act(() => lock!.click());
  expect(runtime().canvasInteractiveLocked).toBe(true);
  expect(canvas().nodes.some(n => n.selected)).toBe(false);
  expect(canvas().edges.some(e => e.selected)).toBe(false);
});

it('places quick-create shortcuts at distinct positions and ignores repeat', async () => {
  graph([]);
  for (const letter of ['i', 't', 'v']) key(letter);
  key('v', { repeat: true });
  await flushPendingNodeMutations();
  expect(canvas().nodes).toHaveLength(3);
  expect(new Set(canvas().nodes.map(n => JSON.stringify(n.position))).size).toBe(3);
});

it('persists null dimensions when undoing the first resize and distinguishes absent SSE fields', async () => {
  graph([node('a')]);
  canvas().persistNodeSize('a', 527, 331);
  await flushPendingNodeMutations();
  key('z', { ctrlKey: true });
  await flushPendingNodeMutations();
  expect(requests.at(-1)?.body).toMatchObject({ width: null, height: null, expected: { width: 527, height: 331 } });
  key('z', { ctrlKey: true, shiftKey: true });
  await flushPendingNodeMutations();
  expect(requests.at(-1)?.body).toMatchObject({ width: 527, height: 331 });
  canvas().upsertServerNodesAndEdges([{ id: 'a', title: 'new' }], []);
  expect(canvas().nodes[0].data.cardWidth).toBe(527);
  canvas().upsertServerNodesAndEdges([{ id: 'a', width: null, height: null }], []);
  expect(canvas().nodes[0].data.cardWidth).toBeUndefined();
  expect(canvas().nodes[0].data.cardHeight).toBeUndefined();
});

it.each(['first_frame', 'last_frame'])('clears only owned %s bindings on group delete and delegates restoration to the server', async slot => {
  const source = node('a', { modality: 'image', output: { url: 'owned' } });
  const video = node('b', { modality: 'video', params: { [slot + '_url']: 'owned', duration: 5 } });
  const unrelated = node('c', { modality: 'video', params: { [slot + '_url']: 'external' } });
  graph([group(['a']), source, video, unrelated], [
    { ...edge, data: { slot } }, { ...edge, id: 'ac', target: 'c', data: { slot } },
  ]);
  canvas().deleteGroupWithMembers('group');
  await flushPendingNodeMutations();
  expect(canvas().nodes.find(n => n.id === 'b')?.data.params).toEqual({ duration: 5 });
  expect(canvas().nodes.find(n => n.id === 'c')?.data.params).toEqual({ [slot + '_url']: 'external' });
  expect(requests).toHaveLength(1);
  key('z', { ctrlKey: true });
  await flushPendingNodeMutations();
  expect(canvas().nodes.find(n => n.id === 'b')?.data.params).toEqual(video.data.params);
  expect(requests.some(r => r.method === 'PATCH')).toBe(false);
  key('z', { ctrlKey: true, shiftKey: true });
  await flushPendingNodeMutations();
  expect(requests.at(-1)?.body).toMatchObject({ force: false, expected: { purpose: 'history' } });
});

it('migrates missing legacy membership once without claiming nodes in explicit groups', async () => {
  const base = {
    canvas_id: 'test-canvas', position_x: 20, position_y: 40, node_type: 'text',
    title: 'draft', execution_mode: 'manual', config: {},
  } as ApiNodeRecord;
  graph(mapApiNodes([
    { ...base, id: 'legacy', config: { is_group: true } },
    { ...base, id: 'current', config: { is_group: true, member_node_ids: ['a'] } },
    { ...base, id: 'a' }, { ...base, id: 'b' },
  ]));
  expect(canvas().nodes[0].data.memberNodeIds).toEqual(['b']);
  canvas().detachNodeFromGroup('b');
  await flushPendingNodeMutations();
  expect(requests[0].body).toMatchObject({
    config: { member_node_ids: [] }, expected: { config: { member_node_ids: [] } },
  });
  expect(canvas().nodes[0].data.memberNodeIds).toEqual([]);
});

it('does not erase an independent frame when a provenance edge disappears', async () => {
  graph([node('a', { modality: 'image', output: { url: 'same' } }),
    node('b', { modality: 'video', params: { first_frame_url: 'same' } })],
    [{ ...edge, data: { slot: 'first_frame', relation: 'derived' } }]);
  expect(await canvas().removeNodes(['a'])).toBe(true);
  expect(canvas().nodes[0].data.params).toEqual({ first_frame_url: 'same' });
});

it('submits a large reviewed selection as one operation and rejects partial success', async () => {
  const nodes = Array.from({ length: 503 }, (_, i) => node('n' + i));
  graph(nodes);
  expect(await canvas().removeNodes(nodes.map(n => n.id), 'cleanup')).toBe(true);
  expect(requests).toHaveLength(1);
  expect(requests[0].body.node_ids).toHaveLength(503);
  graph([node('a'), node('b')]);
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ deleted_ids: ['a'], skipped_locked_ids: ['b'] })));
  expect(await canvas().removeNodes(['a', 'b'], 'cleanup')).toBe(false);
});

it('does not send a dependent delete after a failed pending write', async () => {
  graph([node('a')]);
  const fetch = vi.fn(async () => Response.json({ detail: 'conflict' }, { status: 409 }));
  vi.stubGlobal('fetch', fetch);
  void canvas().updateNodeData('a', { prompt: 'new' });
  expect(await canvas().removeNodes(['a'], 'cleanup')).toBe(false);
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('a mixed node and edge deletion compares the remaining frame against post-cascade state', async () => {
  const first = node('a', { modality: 'image', output: { url: 'first' } });
  const last = node('c', { modality: 'image', output: { url: 'last' } });
  const video = node('b', { modality: 'video', params: { first_frame_url: 'first', last_frame_url: 'last' } });
  graph([first, last, video], [
    { ...edge, data: { slot: 'first_frame' } },
    { id: 'cb', source: 'c', target: 'b', data: { slot: 'last_frame' } },
  ]);
  expect(await canvas().removeNodesAndEdges(['a'], ['cb'])).toBe(true);
  expect(requests.at(-1)?.body).toMatchObject({
    config: { params: {} }, expected: { config: { params: { last_frame_url: 'last' } } },
  });
  key('z', { ctrlKey: true });
  await flushPendingNodeMutations();
  const patch = requests.filter(r => r.method === 'PATCH').at(-1);
  expect(patch?.body).toMatchObject({
    config: { params: video.data.params },
    expected: { config: { params: { first_frame_url: 'first' } } },
  });
  expect(requests.filter(r => r.url.endsWith('/edges')).map(r => r.body.id)).toEqual(['cb']);
});

it('rebases both levels of version provenance and drops inaccessible ancestors from pasted files', async () => {
  const entry = { version: 1, prompt: 'one', created_at: '', text: 'one', origin_node_id: 'a', origin_version: 3,
    ancestor_node_id: 'gone', ancestor_version: 1 };
  graph([node('a'), node('b', { output: { ...entry, active_version: 1, versions: [entry] } })]);
  canvas().copyNodes(['a', 'b'], { clearOsClipboard: false });
  const [parent, copy] = canvas().pasteClipboardNodes();
  await flushPendingNodeMutations();
  const output = requests.find(r => r.body.id === copy)!.body.output as NonNullable<MediaNodeData['output']>;
  for (const file of [output, output.versions![0]]) {
    expect(file).toMatchObject({ origin_node_id: parent, origin_version: 3, ancestor_unavailable: true });
    expect(file).not.toHaveProperty('ancestor_node_id');
    expect(file).not.toHaveProperty('ancestor_version');
  }
  expect(entry.ancestor_node_id).toBe('gone');
  expect(entry.origin_node_id).toBe('a');
});

it('cannot save a stale or ambiguous version into another node', async () => {
  const old = { version: 1, prompt: 'one', created_at: '', text: 'one' };
  const updated = { ...old, text: 'two' };
  graph([node('a', { output: { versions: [updated] } })]);
  expect(canvas().splitVersionToNewNode('a', old)).toBeNull();
  graph([node('a', { output: { versions: [old, updated] } })]);
  expect(canvas().splitVersionToNewNode('a', old)).toBeNull();
  const one = { ...old, id: 'same' };
  graph([node('a', { output: { versions: [one, { ...one, version: 2 }] } })]);
  expect(canvas().splitVersionToNewNode('a', one)).toBeNull();
  expect(await canvas().switchNodeActiveVersion('a', 1)).toBe(false);
  expect(requests).toHaveLength(0);
});

it('receives only the selected historical timeline and preserves a local rename while saving a copy', async () => {
  const v = { id: 'original', version: 2, prompt: 'clip', url: '/cut.mp4', created_at: '',
    has_timeline_spec: true, rendered_revision: 7 };
  graph([node('a', { title: '🌊'.repeat(200), modality: 'video', timelineSpec: { revision: 10 }, output: { versions: [v] } })]);
  const saved = Promise.withResolvers<Response>();
  const post = vi.fn<typeof fetch>().mockReturnValue(saved.promise);
  vi.stubGlobal('fetch', post);
  expect(canvas().splitVersionToNewNode('a', { ...v, rendered_revision: 5 })).toBeNull();
  const id = canvas().splitVersionToNewNode('a', v);
  const copy = () => canvas().nodes.find(n => n.id === id) as LumenMediaNode;
  expect(copy().data.timelineSpec).toBeUndefined();
  useCanvasStore.setState(s => { s.nodes.find(n => n.id === id)!.data.title = '本地标题'; });
  saved.resolve(Response.json({ id, title: '旧标题', config: { timeline_spec: { revision: 1, fps: 30 } } }));
  await flushPendingNodeMutations();
  expect(post).toHaveBeenCalledOnce();
  const sent = JSON.parse(String(post.mock.calls[0][1]?.body));
  expect(Array.from(sent.title)).toHaveLength(200);
  expect(sent.title.endsWith(' · v2')).toBe(true);
  expect(sent.timeline_split).toEqual({ node_id: 'a', version: 2, version_id: 'original', rendered_revision: 7 });
  expect(sent.config.timeline_spec).toBeUndefined();
  expect(copy().data).toMatchObject({ title: '本地标题', timelineSpec: { revision: 1, fps: 30 } });
  expect(copy().data.output?.versions?.[0].rendered_revision).toBe(1);
  expect(v.rendered_revision).toBe(7);
});
