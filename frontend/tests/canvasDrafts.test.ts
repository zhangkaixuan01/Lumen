// @vitest-environment jsdom
import { AtMentionMenu } from '@/components/common/AtMentionMenu';
import { nodeLabel } from '@/lib/nodeIdentity';
import { ComposerScope } from '@/components/chat/ComposerScope';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { DraftCleanupToolbarButton } from '@/components/layout/CanvasWorkspaceShell';
import { collectDraftCandidates, selectedDrafts } from '@/components/layout/draftCleanup';
import { NodeSearchModal } from '@/components/overlays/NodeSearchModal';
import { AssetLibraryDrawer } from '@/components/overlays/AssetLibraryDrawer';
import { formatSpeechRate } from '@/components/canvas/nodes/audioParams';
import { capturedFrameLabels, formatMediaDuration, formatMediaTime } from '@/lib/mediaLabels';
import { prepareHistoryStep, rememberGraphEdit } from '@/store/canvasHistory';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, MediaNodeData } from '@/types/canvas';

vi.mock('@/components/canvas/InfiniteCanvas', () => ({ InfiniteCanvas: () => null }));
vi.mock('@/components/sidebar/LeftSidebar', () => ({ LeftSidebar: () => null }));

const node = (id: string, data: Partial<MediaNodeData> = {}): LumenMediaNode => ({
  id, type: 'mediaNode', position: { x: 0, y: 0 },
  data: { title: '图片', prompt: '', modality: 'image', executionMode: 'manual', ...data },
});
const edge = (source: string, target: string) => ({ id: source + target, source, target });
const initial = useCanvasStore.getState();
const runtime = useRuntimeStore.getState();
const removeNodes = vi.fn(async () => true);
let root: Root;
let host: HTMLElement;

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('fetch', vi.fn(async () => Response.json([])));
  vi.useFakeTimers();
  useCanvasStore.setState({ activeCanvasId: 'local', canEditActiveCanvas: true, removeNodes });
  useRuntimeStore.setState({ showToast: vi.fn() });
  removeNodes.mockClear();
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  useCanvasStore.setState(initial);
  useRuntimeStore.setState(runtime);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function click(text: string) {
  const button = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.startsWith(text));
  expect(button).toBeTruthy();
  act(() => button!.click());
}

const source = node('src', { title: '海', modality: 'text', prompt: '试验稿' });
const voice = node('voice', {
  title: '文本 · 配音', modality: 'audio', prompt: '寄给明天：愿你醒来，还听得见海。',
  params: { purpose: 'voice', speed_ratio: 0.95 },
});
const link = edge('src', 'voice');
const form = { nodes: [source, voice], edges: [link] };

it('isolates only genuinely empty drafts and protects every timeline ancestor, even without video clips', () => {
  const graph = {
    canvasSettings: {},
    nodes: [
      node('empty', { title: '图片 1' }), node('named', { title: '封面草稿' }),
      node('configured', { params: { ratio: '1:1' } }), node('chosen', { model: 'custom:model' }),
      node('prompt', { prompt: '备用方案' }), node('skipped', { last_skip_reason: 'skipped', prompt: '釉彩' }),
      node('version', { output: { versions_count: 2 } }), node('error', { output: { error: 'retry' } }),
      node('input'), node('output'), node('uploaded', { params: { is_uploaded: true } }),
      node('pinned', { pinColor: 'emerald' }), node('locked', { locked: true }),
      node('queued'), node('pending'), node('ancestor'), node('clip'),
      node('local'), node('peer'), node('ref'), node('mention'),
      node('timeline', { timelineSpec: { voice_clips: [{ node_id: 'clip' }] } }),
    ],
    edges: [edge('ancestor','clip'), edge('input','output')],
  };
  const { candidates } = collectDraftCandidates(graph, {
    ...runtime,
    nodeRuntime: {
      queued: { status: 'generating', progress: 50 }, ancestor: { status: 'failed', progress: 0 },
      uploaded: { status: 'failed', progress: 0 },
    },
    awaitingApprovalNodeIds: { pending: true },
    localEditingNodeId: 'local', editingCollabLabelByNodeId: { peer: 'A' },
    composerRefNodeIds: ['ref'], composerMentionLinkedNodeIds: ['mention'],
  }, 'auto');
  expect(Object.fromEntries(candidates.map((c) => [c.id, c.reason]))).toEqual({
    empty: 'empty', named: 'planned', configured: 'planned', chosen: 'planned',
    prompt: 'planned', skipped: 'skipped', version: 'orphan', error: 'failed',
    input: 'planned', output: 'planned',
  });
  const edited = { ...graph, nodes: [node('empty', { prompt: '新内容' })] };
  expect(selectedDrafts(collectDraftCandidates(edited, runtime, 'auto').candidates, candidates)).toEqual([]);
});

it('only suggests default names of the matching media type for removal', () => {
  const graph = {
    canvasSettings: {}, edges: [],
    nodes: ['图片', 'Image 1', '视频 1', '图片 0', '图片 01'].map((title) => node(title, { title })),
  };
  const { candidates } = collectDraftCandidates(graph, runtime, 'auto');
  expect(candidates.filter((c) => c.reason === 'empty').map((c) => c.id)).toEqual(['图片', 'Image 1']);
});

it('rejects cleanup when a selected draft joins a group during confirmation', () => {
  useCanvasStore.setState(form);
  act(() => root.render(createElement(DraftCleanupToolbarButton)));
  click('可清理草稿');
  click('文本 · 配音');
  click('删除所选');
  act(() => useCanvasStore.setState({ nodes: [
    ...form.nodes,
    { id: 'g', type: 'groupNode', position: { x: 0, y: 0 }, data: { title: '配音对照', memberNodeIds: ['voice'] } },
  ] }));
  click('确认删除');
  expect(removeNodes).not.toHaveBeenCalled();
  expect(useRuntimeStore.getState().showToast).toHaveBeenCalledWith(expect.stringContaining('分组'), 'warning');
  click('文本 · 配音');
  click('删除所选');
  expect(document.querySelector('[role=dialog]')?.textContent).toContain('配音对照');
});

it('never selects all as fallback when only unused deliverables are present', () => {
  useCanvasStore.setState({ nodes: ['v1','v2'].map((id) => node(id, { output: { url: id } })) });
  act(() => root.render(createElement(DraftCleanupToolbarButton)));
  click('可清理草稿');
  expect(host.querySelectorAll('input[type=checkbox]')).toHaveLength(2);
  expect(host.querySelectorAll('input:checked')).toHaveLength(0);
  expect(host.textContent).toContain('删除所选 (0)');
});

it('previews severed edges and preserves the complete voice draft when undoing', () => {
  useCanvasStore.setState(form);
  act(() => root.render(createElement(DraftCleanupToolbarButton)));
  click('可清理草稿');
  expect(host.querySelectorAll('input:checked')).toHaveLength(0);
  click('文本 · 配音');
  click('删除所选');
  expect(document.querySelector('[role=dialog]')?.textContent).toContain('海 → 文本 · 配音');
  expect(removeNodes).not.toHaveBeenCalled();
  click('确认删除');
  expect(removeNodes).toHaveBeenCalledWith(['voice'], 'cleanup');
  const after = { nodes: [source], edges: [] };
  const entry = rememberGraphEdit(form, after);
  expect(prepareHistoryStep(entry, after)).toBe(true);
  expect(entry.nodes.find((n) => n.id === 'voice')?.data).toEqual(voice.data);
  expect(entry.edges).toEqual([link]);
});

it('rechecks runtime locks before applying a deletion reviewed while idle', () => {
  useCanvasStore.setState({ nodes: [node('blank')] });
  act(() => root.render(createElement(DraftCleanupToolbarButton)));
  click('可清理草稿');
  expect(host.querySelectorAll('input:checked')).toHaveLength(1);
  click('删除所选');
  act(() => useRuntimeStore.setState({ awaitingApprovalNodeIds: { blank: true } }));
  click('确认删除');
  expect(removeNodes).not.toHaveBeenCalled();
  expect(useRuntimeStore.getState().showToast).toHaveBeenCalledWith(expect.stringContaining('重新选择'), 'warning');
});

it('keeps speed and subsecond indicators consistent with saved values and generates useful upload filenames', () => {
  expect([0.95, 1, 1.2, 1.05].map(formatSpeechRate)).toEqual(['0.95x', '1.0x', '1.2x', '1.05x']);
  expect(formatMediaTime(3.541)).toBe('00:03.54');
  expect(formatMediaTime(59.999)).toBe('01:00.00');
  expect(formatMediaDuration(4.5)).toBe('4.5s');
  expect(formatMediaDuration(4)).toBe('4s');
  const frame = capturedFrameLabels('栈桥/邮筒', 'current', 3.77);
  expect(frame.title).toBe('栈桥/邮筒 · 抓拍帧 (00:03.77)');
  expect(frame.filename).toBe('栈桥_邮筒 · 抓拍帧 (00-03.77).png');
  expect(frame.filename).not.toBe(capturedFrameLabels('栈桥/邮筒', 'current', 3.5).filename);
  expect(capturedFrameLabels('邮筒', 'last').filename).toBe('邮筒 · 尾帧截图.png');
});

it.each(['assets', 'history'] as const)('debounces %s search, waits for IME and lets Enter override the timer once', async (libraryTab) => {
  useRuntimeStore.setState({ assetDrawerOpen: true, libraryTab });
  await act(async () => root.render(createElement(AssetLibraryDrawer, { getViewportCenter: () => ({ x: 0, y: 0 }) })));
  const input = document.querySelector<HTMLInputElement>('input[placeholder*="搜索标题"]')!;
  const send = vi.mocked(fetch);
  send.mockClear();
  const queries = () => send.mock.calls.map(([url]) => new URL(String(url), location.href).searchParams.get('q')).filter(Boolean);
  const type = (value: string) => act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new InputEvent('input', { bubbles: true }));
  });
  const advance = () => act(async () => { await vi.advanceTimersByTimeAsync(200); });
  act(() => { input.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); });
  type('shou');
  await advance();
  expect(queries()).toEqual([]);
  type('首');
  act(() => { input.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true })); });
  type('首帧');
  await advance();
  expect(queries()).toEqual(['首帧']);
  type('首帧图');
  await act(async () => { input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); });
  expect(queries()).toEqual(['首帧', '首帧图']);
  await advance();
  expect(queries()).toEqual(['首帧', '首帧图']);
});

it.each([true, false])('protects unrelated edges when jumping via canvas search (locked=%s)', (locked) => {
  useCanvasStore.setState({
    nodes: [{ ...source, selected: true }, voice, node('hit', { title: '目标节点' })],
    edges: [{ ...link, selected: true }],
  });
  useRuntimeStore.setState({ searchModalOpen: true, canvasInteractiveLocked: locked });
  const onFocusNode = vi.fn();
  act(() => root.render(createElement(NodeSearchModal, { onFocusNode })));
  click('目标节点');
  expect(onFocusNode).toHaveBeenCalledWith('hit');
  const canvas = useCanvasStore.getState();
  expect(canvas.nodes.filter((n) => n.selected).map((n) => n.id)).toEqual([locked ? 'src' : 'hit']);
  expect(canvas.edges).toEqual([{ ...link, selected: locked }]);
});

it('requires a separate choice for unreferenced finished works during cleanup', () => {
  const result = node('result', { title: '已完成封面', output: { url: '/cover.jpg' } });
  useCanvasStore.setState({ ...form, nodes: [...form.nodes, result] });
  act(() => root.render(createElement(DraftCleanupToolbarButton)));
  click('可清理草稿');
  expect(document.body.textContent).not.toContain('已完成封面');
  click('未引用作品');
  expect(document.body.textContent).toContain('已完成封面');
  expect(document.body.textContent).not.toContain('文本 · 配音');
  click('待处理草稿');
  expect(document.body.textContent).not.toContain('已完成封面');
  expect(removeNodes).not.toHaveBeenCalled();
});

it('keeps duplicate identities across reordered snapshots, filtered mentions and version gaps', () => {
  const first = node('z', { title: '站台', created_at: '2026-10-01T10:00:00Z' });
  const next = node('a', {
    title: '站台', created_at: '2026-10-01T10:00:01Z',
    output: { versions: [{ id: 'v', version: 7, prompt: '', created_at: '' }], active_version_id: 'v' },
  });
  const hidden = { ...node('hidden', { title: '站台', created_at: '2025-10-01T00:00:00Z' }), hidden: true };
  const copy = (cn: string) => cn;
  const nodes = [next, hidden, first];
  expect(nodeLabel(nodes, first, copy)).toBe('站台（同名 1）');
  expect(nodeLabel(new Map([[first.id, first], [next.id, next]]), next, copy)).toBe('站台（同名 2） · v7');
  useCanvasStore.setState({ nodes });
  const onSelect = vi.fn();
  const candidate = { kind: 'node' as const, node: next, id: next.id };
  const scroll = HTMLElement.prototype.scrollIntoView;
  HTMLElement.prototype.scrollIntoView = vi.fn();
  try {
    act(() => root.render(createElement(AtMentionMenu, { candidates: [candidate], activeIndex: 0, onSelect })));
    expect(host.textContent).toContain('站台（同名 2） · v7');
    click('站台');
    expect(onSelect).toHaveBeenCalledWith(candidate);
    expect(next.data.title).toBe('站台');
  } finally {
    HTMLElement.prototype.scrollIntoView = scroll;
  }
  const legacy = [node('z'), node('a')];
  expect(nodeLabel(legacy, legacy[1], copy)).toBe('图片（同名 1）');
});

it('explains usable group members, sound transcript availability and scene defaults before send', () => {
  useCanvasStore.setState({ canvasSettings: { production_bible: { visual_style: '墨色' } } });
  const nodes = [
    node('empty', { title: '同名' }),
    node('sound', { title: '同名', modality: 'audio', output: { url: '/a.wav', duration: 3 } }),
    { id: 'group', type: 'groupNode' as const, position: { x: 0, y: 0 },
      data: { title: '参考组', memberNodeIds: ['empty', 'sound'] } },
  ];
  act(() => root.render(createElement(ComposerScope, {
    text: '看看', nodes, refs: ['group'], ambient: ['sound'], cards: [], picked: [],
  })));
  const scope = host.querySelector('summary')!.textContent;
  expect(scope).toContain('1/2 项有输出');
  expect(scope).toContain('暂无内容');
  expect(scope).toContain('未附转写');
  expect(scope).toContain('同名 2');
  expect(scope).toContain('基调 墨色');
  expect(scope).not.toContain('已听写');
});

it('keeps results referenced by a group or another open composer draft out of cleanup', () => {
  const graph = { canvasSettings: initial.canvasSettings, nodes: [
    node('image', { output: { url: '/image' } }),
    node('sound', { output: { url: '/sound' } }),
    node('unused', { output: { url: '/unused' } }),
    { id: 'g', type: 'groupNode' as const, position: { x: 0, y: 0 },
      data: { title: '参考组', memberNodeIds: ['image'] } },
  ], edges: [] };
  const { candidates } = collectDraftCandidates(graph, {
    ...runtime, composerRefNodeIds: ['g'], activeComposerThreadId: 'current',
    composerDraftByThread: {
      other: { draft: '保留', refNodeIds: ['sound'], mentionLinkedNodeIds: [], styleRefs: [] },
      current: { draft: '旧快照', refNodeIds: ['unused'], mentionLinkedNodeIds: [], styleRefs: [] },
    },
  }, 'auto');
  expect(candidates.map(c => c.id)).toEqual(['unused']);
});
