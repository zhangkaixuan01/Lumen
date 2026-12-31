// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import type { LumenEdge, LumenMediaNode } from '@/types/canvas';
import { indirectUses, versionImpact } from '@/lib/versionImpact';
import { projectReferences } from '@/lib/timelineReferences';
import { getCanvasEpoch } from '@/store/canvasSession';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { expandVersionReview, requestVersionChange, recheckVersionReview } from '@/store/versionReview';
import { computeTimelineLayout, coerceTimelineSpec } from '@/components/canvas/studios/timeline/timelineMath';
import { locateProjectUse } from '@/components/canvas/studios/timeline/projectFocus';

function node(id: string, timelineSpec?: Record<string, unknown>): LumenMediaNode {
  return { id, type: 'mediaNode', position: { x: 12, y: 10 },
    data: { modality: timelineSpec ? 'video' : 'image', executionMode: 'manual', prompt: '', title: id, timelineSpec } };
}
const link = (source: string, target: string, data?: LumenEdge['data'], targetHandle?: string): LumenEdge =>
  ({ source, target, data, id: source + target + targetHandle, targetHandle });
const shot = (id: string, source = 'a') => ({ clip_id: id, node_id: source, source_version: 1, out_sec: 2 });
const draft = { video_clips: [shot('first'), shot('mid', 'b'), shot('last')], revision: 4 };

it('counts all four D02 uses even with one outgoing wire and locates each project by clip, not name', () => {
  const nodes = [node('a'), node('b'), node('p', draft), node('q', draft)];
  nodes[2].data.title = nodes[3].data.title = '同名';
  const result = versionImpact(nodes, [link('a', 'p')], 'a');
  expect(result.wires).toBe(1);
  expect(result.inputs).toEqual([]);
  expect(result.projects.map(p => [p.id, p.revision, p.uses.map(c => c.clipId)])).toEqual([
    ['p', 4, ['first', 'last']], ['q', 4, ['first', 'last']],
  ]);
  const spec = coerceTimelineSpec(draft)!;
  const layout = computeTimelineLayout(spec);
  const focus = { ...result.projects[1].uses[1], revision: 4, projectId: 'q' };
  expect(locateProjectUse(spec, layout, focus)).toEqual({ time: 4, selection: { kind: 'video', id: 'last' } });
  for (const patch of [{ nodeId: 'b' }, { version: 2 }, { index: 1 }, { clipId: null }]) {
    expect(locateProjectUse(spec, layout, { ...focus, ...patch })).toBeNull();
  }
  expect(spec.video_clips[2].source_version).toBe(1);
});

it('keeps audio uses separate, ignores catalog effects and refuses to invent a missing source version', () => {
  const audio = { node_id: 'sound', source_type: 'canvas_node', source_version: 2 };
  const raw = { video_clips: [shot('first')], revision: 2,
    voice_clips: [{ ...audio, source_version: null, clip_id: 'voice', start_sec: 1.5 }],
    sfx_clips: [{ ...audio, source_type: 'builtin_sfx', clip_id: 'whoosh' }, { ...audio, clip_id: 'hit', start_sec: 1 }],
    bgm: audio };
  const result = projectReferences(raw);
  expect(result.uses.map(c => [c.kind, c.clipId, c.version])).toEqual([
    ['video', 'first', 1], ['voice', 'voice', null], ['sfx', 'hit', 2], ['bgm', 'bgm', 2],
  ]);
  const spec = coerceTimelineSpec(raw)!;
  const layout = computeTimelineLayout(spec);
  expect(result.uses.map(ref => locateProjectUse(spec, layout, { ...ref, projectId: 'p', revision: 2 })?.time))
    .toEqual([0, 1.5, 1, 0]);
  expect(projectReferences({ video_clips: [null] }).incomplete).toBe(true);
  expect(versionImpact([node('a'), node('p', { video_clips: [] })], [link('a', 'p')], 'a').unknown).toHaveLength(1);
});

it('separates D03 provenance, preserves real inputs to a derived child and never follows a provenance-only path', () => {
  const nodes = ['a', 'b', 'c', 'crop', 'd'].map(id => node(id));
  nodes[3].data.output = { origin_node_id: 'a', origin_version: 2 };
  const edges = [link('a', 'b', { slot: 'first_frame' }), link('a', 'c', { relation: ' Derived ' }),
    link('a', 'crop', { relation: 'derived' }), link('c', 'd')];
  const result = versionImpact(nodes, edges, 'a');
  expect(result.inputs).toEqual([{ id: 'b', title: 'b', slots: ['首帧'] }]);
  expect(result.derived.map(d => [d.id, d.version])).toEqual(expect.arrayContaining([['c', null], ['crop', 2]]));
  expect(result.derived).toHaveLength(2);
  expect(indirectUses(nodes, edges, 'a', result)).toEqual([]);
  edges.push(link('a', 'c', { slot: 'ref' }));
  const both = versionImpact(nodes, edges, 'a');
  expect(both.inputs).toHaveLength(2);
  expect(indirectUses(nodes, edges, 'a', both)[0].child.id).toBe('d');
});

it('D04 retains reference_2 as a port, bounds cycles and separates unsupported slots and missing targets', () => {
  const nodes = ['a', 'b', 'c', 'd'].map(id => node(id));
  const edges = [link('a', 'b'), link('a', 'b', {}, 'reference_2'), link('b', 'c'), link('c', 'b'),
    link('c', 'a'), link('a', 'd', { slot: 'invalid' }), link('a', 'missing')];
  const result = versionImpact(nodes, edges, 'a');
  expect(result.inputs).toEqual([{ id: 'b', title: 'b', slots: ['默认输入', '默认输入 · reference_2'] }]);
  expect(result.unknown).toHaveLength(2);
  expect(indirectUses(nodes, edges, 'a', result).map(p => [p.parent.id, p.child.id])).toEqual([['b', 'c']]);
});

it('walks large graphs iteratively and reaches unwired project references only conditionally', () => {
  const nodes = Array.from({ length: 2000 }, (_, i) => node(String(i)));
  nodes.push(node('project', { video_clips: [shot('last', '1999')] }));
  const edges = nodes.slice(0, 1999).map((n, i) => link(n.id, String(i + 1)));
  const further = indirectUses(nodes, edges, '0', versionImpact(nodes, edges, '0'));
  expect(further).toHaveLength(1999);
  expect(further.at(-1)?.child.id).toBe('project');
});

const initial = useCanvasStore.getState();
const initialRuntime = useRuntimeStore.getState();
afterEach(() => {
  useCanvasStore.setState(initial, true);
  useRuntimeStore.setState(initialRuntime, true);
  vi.restoreAllMocks();
});

it('rechecks the reviewed project usage, canvas identity and version, ignoring moves and renewed URLs', () => {
  const source = node('a');
  source.data.output = { active_version: 1, url: '/a?X-Tos-Signature=old', versions: [
    { id: 'v2', version: 2, url: '/b', prompt: '', created_at: '' },
  ] };
  const p = node('p', draft);
  useCanvasStore.setState({ activeCanvasId: 'review', canEditActiveCanvas: true, nodes: [source, p], edges: [] });
  requestVersionChange('a', 2, 'header');
  const reviewed = useRuntimeStore.getState().versionReview!;
  expect(reviewed.epoch).toBe(getCanvasEpoch());
  const moved = { ...source, position: { x: 10, y: 80 }, data: { ...source.data, title: '改名',
    output: { ...source.data.output, url: '/a?X-Tos-Signature=new' } } };
  useCanvasStore.setState({ nodes: [moved, p] });
  expect(recheckVersionReview(reviewed)).toBe(true);
  useCanvasStore.setState({ nodes: [moved, node('p', { ...draft, revision: 5 })] });
  expect(recheckVersionReview(reviewed)).toBe(false);
  const current = useRuntimeStore.getState().versionReview!;
  expect(current.impact.projects[0].revision).toBe(5);
  useCanvasStore.setState({ canEditActiveCanvas: false });
  expect(recheckVersionReview(current)).toBe(false);
  expect(useRuntimeStore.getState().versionReview).toBeUndefined();
});

it('reports an explicit legacy parameter for review without following a file URL, duplicate name or prompt', () => {
  const a = node('source');
  a.data.title = '雨站';
  a.data.output = { url: '/paper.png' };
  const first = node('first');
  first.data.params = { reference_images: ['node://source'] };
  const second = node('second');
  second.data.title = '雨站';
  second.data.prompt = '@source';
  second.data.params = { reference_images: ['/paper.png', '雨站'] };
  const report = versionImpact([a, first, second], [], a.id);
  expect(report.unknown).toEqual([{ id: 'first', title: 'first', detail: '参数中引用了此节点，实际用途待核' }]);
  expect(report.inputs).toEqual([]);
});

it('requires a new selection if the reviewed storage object changes under a stable public URL', () => {
  const a = node('a');
  a.data.output = { active_version: 1, url: '/image', versions: [
    { version: 2, id: 'selected', url: '/file', object_key: 'old', created_at: '', prompt: '' },
  ] };
  useCanvasStore.setState({ activeCanvasId: 'c', nodes: [a, node('b')], edges: [link('a', 'b')], canEditActiveCanvas: true });
  requestVersionChange('a', 2, 'annotation');
  const entry = useRuntimeStore.getState().versionReview!;
  const updated = structuredClone(a);
  updated.data.output!.versions![0].object_key = 'new';
  useCanvasStore.setState({ nodes: [updated, node('b')] });
  expect(recheckVersionReview(entry)).toBe(false);
  expect(useRuntimeStore.getState().versionReview).toBeUndefined();
});

it('blocks stale text and prompt replacement even if both version numbers and IDs are unchanged', () => {
  const a = node('a');
  a.data.modality = 'text';
  a.data.output = { active_version: 1, text: '初稿', versions: [
    { version: 2, id: 'selected', text: '终稿', created_at: '', prompt: '润色' },
  ] };
  for (const field of ['source', 'choice', 'prompt', 'choicePrompt']) {
    useCanvasStore.setState({ activeCanvasId: 'c', nodes: [a, node('b')], edges: [link('a', 'b')], canEditActiveCanvas: true });
    requestVersionChange('a', 2, 'header');
    const reviewed = useRuntimeStore.getState().versionReview!;
    const edited = structuredClone(a);
    if (field === 'source') edited.data.output!.text = '新稿';
    if (field === 'choice') edited.data.output!.versions![0].text = '协作修改';
    if (field === 'prompt') edited.data.prompt = '正在撰写';
    if (field === 'choicePrompt') edited.data.output!.versions![0].prompt = '改写';
    useCanvasStore.setState({ nodes: [edited, node('b')] });
    expect(recheckVersionReview(reviewed), field).toBe(false);
    expect(useRuntimeStore.getState().versionReview).toBeUndefined();
  }
});

it('invalidates the expanded indirect list when a later edge changes without touching the source', () => {
  const a = node('a');
  a.data.output = { active_version: 1, url: '/image', versions: [
    { version: 2, id: 'selected', url: '/file', created_at: '', prompt: '' },
  ] };
  const nodes = [a, node('b'), node('c'), node('d')];
  const edges = [link('a', 'b'), link('b', 'c')];
  useCanvasStore.setState({ activeCanvasId: 'c', nodes, edges, canEditActiveCanvas: true });
  requestVersionChange('a', 2, 'header');
  const reviewed = useRuntimeStore.getState().versionReview!;
  expect(reviewed.paths).toBeUndefined();
  expandVersionReview(reviewed);
  const expanded = useRuntimeStore.getState().versionReview!;
  expect(expanded.paths?.[0].child.id).toBe('c');
  const renamed = node('b');
  renamed.data.title = '改名';
  useCanvasStore.setState({ nodes: [a, renamed, ...nodes.slice(2)] });
  expect(recheckVersionReview(expanded)).toBe(true);
  useCanvasStore.setState({ edges: [link('a', 'b'), link('b', 'd')] });
  expect(recheckVersionReview(expanded)).toBe(false);
  expect(useRuntimeStore.getState().versionReview?.paths?.[0].child.id).toBe('d');
});

it('does not open the newest unrelated cut if a project is deleted before the editor mounts', () => {
  const rt = useRuntimeStore.getState();
  const focus = { ...projectReferences(draft).uses[0], projectId: 'p', revision: 4 };
  rt.openStoryboardPlayer({ timelineNodeId: 'p', focus });
  rt.pruneDeletedNodes(['p']);
  expect(useRuntimeStore.getState().storyboardOpen).toBe(false);
  expect(useRuntimeStore.getState().storyboardFocus).toBeUndefined();
  rt.openStoryboardPlayer({ timelineNodeId: 'q' });
  rt.pruneDeletedNodes(['q']);
  expect(useRuntimeStore.getState().storyboardOpen).toBe(true);
  rt.closeStoryboardPlayer();
});

it('keeps duplicate clip counts but never promises a unique destination', () => {
  const result = projectReferences({ video_clips: [shot('x'), shot('x'), shot('last')] });
  expect(result.uses.map(use => use.clipId)).toEqual([null, null, 'last']);
  expect(result.incomplete).toBe(true);
});

it('keeps distinct unresolved references with the same title and ignores unrelated broken drafts', () => {
  const b = node('b'), c = node('c');
  b.data.title = c.data.title = '同名';
  b.data.params = c.data.params = { first_frame: 'node://a' };
  const result = versionImpact([node('a'), b, c, node('other', { video_clips: [null] })], [], 'a');
  expect(result.unknown.map(item => item.id)).toEqual(['b', 'c']);
});

it('preserves quick switching for unrelated files but asks before choosing missing media and rejects ambiguous versions', () => {
  const a = node('a');
  const pick = { version: 2, prompt: '', created_at: '' };
  const change = vi.fn().mockResolvedValue(true);
  useCanvasStore.setState({ activeCanvasId: 'c', canEditActiveCanvas: true, edges: [], switchNodeActiveVersion: change });
  const choose = (versions: NonNullable<LumenMediaNode['data']['output']>['versions']) => {
    const data = { ...a.data, output: { active_version: 1, url: '/current', versions } };
    useCanvasStore.setState({ nodes: [{ ...a, data }] });
    requestVersionChange('a', 2, 'header');
  };
  choose([pick, { ...pick, url: '/alternate' }]);
  expect(useRuntimeStore.getState().versionReview).toBeUndefined();
  choose([pick]);
  expect(useRuntimeStore.getState().versionReview?.hasFile).toBe(false);
  expect(change).not.toHaveBeenCalled();
  useRuntimeStore.setState({ versionReview: undefined });
  choose([{ ...pick, url: '/file' }]);
  expect(change).toHaveBeenCalledExactlyOnceWith('a', 2);
});
