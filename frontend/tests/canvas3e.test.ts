// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { batchUpdateCanvasNodesApi } from '@/api/canvasElements';
import {
  layoutBaselines,
  lastNodeOperation,
  layoutBaseline,
  observeNode,
  resetEditBaselines,
} from '@/api/editBaselines';
import { activityParts, buildChangesetSummaryParts } from '@/components/chat/chatHelpers';
import { planLayout, layoutSource } from '@/lib/canvasLayout';
import { findNodeText, searchResults, turnChanges } from '@/lib/nodeSearch';
import { parseChangesetSummary, withReconciledCost } from '@/store/runtimePayloads';
import { prepareHistoryStep } from '@/store/canvasHistory';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type {
  LumenNode,
  LumenGroupNode,
  LumenMediaNode,
  ReceptionMessage,
  TaskBoardItem,
} from '@/types/canvas';

const card = (id: string, x: number, y = 55, locked = false): LumenMediaNode => ({
  type: 'mediaNode',
  id,
  position: { x, y },
  measured: { width: 220, height: 170 },
  data: { title: '失败 · 同名', modality: 'text', prompt: '', executionMode: 'manual', locked },
});
const frame = (members = ['a', 'b']): LumenGroupNode => ({
  type: 'groupNode',
  id: 'group',
  position: { x: 0, y: 0 },
  style: { width: 590, height: 320 },
  data: { title: '样张', memberNodeIds: members },
});
const nodes = [frame(), card('a', 63), card('b', 316), card('outside', 1500)];
const canvas = useCanvasStore.getState();
const runtime = useRuntimeStore.getState();
afterEach(() => {
  resetEditBaselines();
  useRuntimeStore.setState(runtime, true);
  useCanvasStore.setState(canvas, true);
  useCanvasStore.temporal.getState().clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('retains one-click tidy for a small group and does not re-submit an unchanged layout', () => {
  const plan = planLayout(nodes, {}, 'group')!;
  expect(plan.reasons).toEqual([]);
  expect(plan.dependencies).toEqual(['group', 'a', 'b']);
  expect(plan.items.map((i) => i.id)).toEqual(['group', 'a', 'b']);
  expect(plan.items[1].after.x).toEqual(22);
  const tidy = [{ ...frame(), style: { width: 520, height: 290 } }, card('a', 22, 36), card('b', 278, 36)];
  expect(planLayout(tidy, {}, 'group')).toBeUndefined();
});

it.each([
  [22, 36],
  [7, 11],
  [250, 180],
])('does not shuffle members on a second tidy around a stationary card at %i, %i', (x, y) => {
  const graph = [frame(['f', 'a', 'b']), card('f', x, y, true), card('a', 320, 46), card('b', 615, 46)];
  const plan = planLayout(graph, {}, 'group')!;
  expect(plan).toBeDefined();
  const arranged = graph.map((node) => {
    const after = plan.items.find((item) => item.id === node.id)?.after;
    if (!after) return node;
    const { x, y, width, height } = after;
    return node.type === 'groupNode'
      ? { ...node, position: { x, y }, style: { width, height } }
      : { ...node, position: { x, y } };
  });
  expect(planLayout(arranged, {}, 'group')).toBeUndefined();
});

it.each(['queued', 'generating', 'planning', 'locked', 'agent'] as const)(
  'reserves a fixed slot for a %s card',
  (status) => {
    const graph = [frame(), card('a', 22, 36, status === 'locked'), card('b', 360)];
    const activity = {
      a: {
        status: status === 'locked' || status === 'agent' ? ('idle' as const) : status,
        progress: 0,
        lockedByAgent: status === 'agent',
      },
    };
    const plan = planLayout(graph, activity, 'group')!;
    expect(plan.fixed).toHaveLength(1);
    expect(plan.items.some((i) => i.id === 'a')).toBe(false);
    const next = plan.items.find((i) => i.id === 'b')!.after;
    expect(next.x >= 242 || next.y >= 206).toBe(true);
    expect(plan.reasons).toContain('已避开占用的位置');
    expect(layoutSource(graph, activity)).toBe(layoutSource(graph, { a: { ...activity.a, progress: 35 } }));
  },
);

it('guards hidden and locked groups, changed membership and geometry even if selection changes', () => {
  expect(planLayout([{ ...frame(), hidden: true }, ...nodes.slice(1)], {}, 'group')).toBeUndefined();
  expect(
    planLayout([{ ...frame(), data: { ...frame().data, locked: true } }, ...nodes.slice(1)], {}, 'group'),
  ).toBeUndefined();
  const source = layoutSource(nodes, {});
  expect(
    layoutSource(
      nodes.map((n) => ({ ...n, selected: true })),
      {},
    ),
  ).toEqual(source);
  expect(layoutSource([frame(['outside', 'b']), ...nodes.slice(1)], {})).not.toEqual(source);
  expect(layoutSource([{ ...frame(), style: { width: 591 } }, ...nodes.slice(1)], {})).not.toEqual(source);
  expect(layoutSource(nodes, { b: { status: 'planning', progress: 1 } })).not.toEqual(source);
  expect(layoutSource([...nodes, card('external', 25)], {})).not.toEqual(source);
});

it('rejects a stale preview without dirtying undo or issuing a patch', () => {
  const fetch = vi.fn();
  vi.stubGlobal('fetch', fetch);
  const graph = [frame(), card('a', 22, 36, true), card('b', 360)];
  useCanvasStore.setState({ nodes: graph, activeCanvasId: 'layout', canEditActiveCanvas: true });
  useCanvasStore.temporal.getState().clear();
  canvas.arrangeGroupNodes('group');
  const review = useRuntimeStore.getState().layoutReview!;
  expect(review).toBeDefined();
  expect(useCanvasStore.getState().nodes).toEqual(graph);
  expect(useCanvasStore.temporal.getState().pastStates).toHaveLength(0);
  useRuntimeStore.setState({ nodeRuntime: { b: { status: 'generating', progress: 0 } } });
  expect(canvas.confirmLayout(review)).toBe(false);
  expect(useRuntimeStore.getState().layoutReview).toBeUndefined();
  expect(canvas.confirmLayout(review)).toBe(false);
  expect(fetch).not.toHaveBeenCalled();
  expect(useCanvasStore.temporal.getState().pastStates).toHaveLength(0);
});

it('rejects a layout undo after a stationary member moved or left the group, but allows unrelated edits', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => Response.json({ updated: [] })),
  );
  const graph = [frame(['a', 'b', 'f']), card('a', 63), card('b', 316), card('f', 22, 36, true)];
  useCanvasStore.setState({ nodes: graph, activeCanvasId: 'layout', canEditActiveCanvas: true });
  useCanvasStore.temporal.getState().clear();
  canvas.arrangeGroupNodes('group');
  expect(canvas.confirmLayout(useRuntimeStore.getState().layoutReview!)).toBe(true);
  const entry = useCanvasStore.temporal.getState().pastStates.at(-1);
  const result = useCanvasStore.getState();
  const moved = result.nodes.map((n) => (n.id === 'f' ? card('f', 99, 56, true) : n));
  const split = result.nodes.map((n) =>
    n.type === 'groupNode' ? { ...n, data: { ...n.data, memberNodeIds: ['a', 'b'] } } : n,
  );
  expect(prepareHistoryStep(entry, { nodes: moved, edges: [] })).toBe(false);
  expect(prepareHistoryStep(entry, { nodes: split, edges: [] })).toBe(false);
  expect(prepareHistoryStep(entry, { nodes: [...result.nodes, card('outside', 1500)], edges: [] })).toBe(
    true,
  );
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledOnce());
});

it('uses persisted dimensions and actual stored membership for legacy group guards', () => {
  observeNode('c', { id: 'group', width: null, height: 405, config: { is_group: true } });
  const snapshot = layoutBaseline('c', frame());
  observeNode('c', { id: 'group', width: 640, config: { is_group: true, member_node_ids: ['b'] } });
  expect(snapshot).toMatchObject({
    width: null,
    height: 405,
    config: { is_group: true, member_node_ids: [] },
  });
  expect(layoutBaseline('c', frame())).toMatchObject({ width: 640, config: { member_node_ids: ['a', 'b'] } });
});

it('keeps state, type, title hits, hidden nodes and operation timestamps distinct across 2000 cards', () => {
  const graph: LumenNode[] = Array.from({ length: 2000 }, (_, i) => card(String(i), i));
  graph[4].hidden = true;
  graph[1999].data.title = '星光目标';
  observeNode('c', { id: '1', updated_at: '2026-11-30T16:24:00' });
  observeNode('c', { id: '2', updated_at: '2026-11-30T16:24:01Z' });
  observeNode('c', { id: '3', updated_at: 'invalid' });
  expect(lastNodeOperation('another', '1')).toBeUndefined();
  const search = (filter: Parameters<typeof searchResults>[2], keyword = '', type = 'all') =>
    searchResults(
      graph,
      type,
      filter,
      keyword ? findNodeText(graph, [], keyword, true) : undefined,
      {
        1: { status: 'failed' },
        2: { status: 'needs_review' },
        4: { status: 'failed' },
        5: { status: 'generating' },
      },
      { 3: true },
      new Set(['1', '4', '1999']),
      (id) => lastNodeOperation('c', id),
    ).map((i) => i.node.id);
  expect(search('all').slice(0, 2)).toEqual(['2', '1']);
  expect(search('all', '失败')).toHaveLength(1998);
  expect(search('failed')).toEqual(['1']);
  expect(search('failed', '', 'image')).toEqual([]);
  expect(search('review')).toEqual(['2', '3']);
  expect(search('busy')).toEqual(['5']);
  expect(search('turn', '星光')).toEqual(['1999']);
});

it('does not infer a turn from mentions, revive undone work or leak the previous run while waiting', () => {
  const changesetSummary = parseChangesetSummary({ changed_node_ids: ['a', 'a', null, 7], created: 1 });
  const msg: ReceptionMessage = {
    id: '1',
    role: 'assistant',
    content: '',
    createdAt: '2026-12-31',
    runId: 'r',
    changesetSummary,
    focusedNodeIds: ['ref'],
    selectedNodeIds: ['ref'],
  };
  const task = { targetNodeId: 'b', status: 'completed', runId: 'r' } as TaskBoardItem;
  expect([...turnChanges([msg], undefined, [task])]).toEqual(['a', 'b']);
  expect([...turnChanges([msg], 'new', [task])]).toEqual([]);
  const late = withReconciledCost(msg, {
    reconciled: true,
    replyId: '1',
    settledNodeIds: ['late'],
    spentCny: 0,
    budgetCny: null,
    breakdown: { llm: 0, generation: 0, tools: 0 },
  });
  expect([...turnChanges([late])]).toEqual(['a', 'late']);
  expect(late.selectedNodeIds).toEqual(['ref']);
  expect([...turnChanges([{ ...msg, reverted: true }], undefined, [task])]).toEqual([]);
  expect([...turnChanges([msg, { ...msg, id: 'next', role: 'user', runId: undefined }])]).toEqual([]);
  expect([...turnChanges([{ ...msg, changesetSummary: parseChangesetSummary({ created: 1 }) }])]).toEqual([]);
});

it('renders only actual discussion updates and outside placements on both summary surfaces', () => {
  const raw = { discussion_updates: 1, outside_group: 2, updated: 1, created: 2 };
  const summary = parseChangesetSummary(raw)!;
  expect(summary.total).toBe(3);
  for (const parts of [activityParts(summary), buildChangesetSummaryParts(summary)]) {
    expect(parts).toContain('已回复，讨论有更新，待复核');
    expect(parts).toContain('组外就近放置 2，可手动整理');
  }
  expect(activityParts(parseChangesetSummary({ updated: 1 })).join()).not.toContain('讨论');
});

it('moves frames as units when a canvas-wide layout overlaps two groups', () => {
  const second = { ...frame(['c']), id: 'g2', position: { x: 700, y: 0 } };
  const current = [frame(), card('a', 22, 36), card('b', 278, 36), second, card('c', 722, 36)];
  const proposed = [
    frame(),
    card('a', 22, 36),
    card('b', 278, 36),
    { ...second, position: { x: 110, y: 0 } },
    card('c', 132, 36),
  ];
  const plan = planLayout(current, {}, proposed)!;
  const after = plan.items.find((i) => i.id === 'g2')!.after;
  expect(after.y >= 320 || after.x >= 590).toBe(true);
  expect(plan.items.find((i) => i.id === 'c')!.after).toMatchObject({ x: after.x + 22, y: after.y + 36 });
  expect(plan.reasons).toContain('已避开其他分组或卡片');
});

it('keeps a legacy member claimed by a second group stationary', () => {
  const group2 = { ...frame(['a']), id: 'g2', position: { x: 800, y: 0 } };
  const plan = planLayout([...nodes, group2], {}, 'group')!;
  expect(plan.items.map((i) => i.id)).not.toContain('a');
  expect(plan.fixed).toHaveLength(1);
});

it('keeps a 501-card layout history step atomic without raising the normal edit limit', async () => {
  const prev = Array.from({ length: 501 }, (_, i) => card(String(i), i));
  const previous = new Map(prev.map((node) => [node.id, node]));
  const edits = prev.map(({ id }) => ({ id, payload: { position_x: -1, expected: {} } }));
  const guards = layoutBaselines(
    'old',
    prev.map((n) => n.id),
    previous,
  );
  expect(guards['500']).toMatchObject({ position_x: 500 });
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => Response.json({ updated: [] }));
  vi.stubGlobal('fetch', fetch);
  await batchUpdateCanvasNodesApi(
    'old',
    edits.map(({ id, payload }) => ({ id, ...payload })),
    guards,
  );
  expect(fetch).toHaveBeenCalledOnce();
  expect(JSON.parse(String(fetch.mock.calls[0][1].body)).nodes).toHaveLength(501);
  observeNode('old', { id: '0', position_x: 23 });
  await batchUpdateCanvasNodesApi('old', [{ id: '0', position_x: 1 }], { '0': { position_x: 23 } });
  expect(JSON.parse(String(fetch.mock.calls[1][1].body)).nodes[0].expected).toEqual({ position_x: 23 });
  await batchUpdateCanvasNodesApi(
    'old',
    edits.map(({ id, payload }) => ({ id, ...payload })),
  );
  expect(fetch.mock.calls.slice(2).map(([, init]) => JSON.parse(String(init.body)).nodes.length)).toEqual([
    500, 1,
  ]);
});
