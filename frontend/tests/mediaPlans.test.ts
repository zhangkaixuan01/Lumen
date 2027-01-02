import { expect, it } from 'vitest';
import { planAudioEdges } from '@/components/canvas/nodes/audioEdgeRules';
import {
  planDraftUpscale, planFrameSwap, resolveFrameBindings, planVideoModelSwitch, planVideoParams, type VideoInput,
} from '@/components/canvas/nodes/videoNodeRules';
import { uploadNodeFields, videoDraftSource } from '@/lib/mediaNodeRules';
import type { LumenEdge, LumenNode, MediaNodeData } from '@/types/canvas';

const seed = 'volcengine:doubao-seed-audio-1-5-261128';
const nodes = ['audio', 'audio', 'video', 'video', 'image', 'text'].map((modality, i) => ({
  id: 'n' + i, type: 'mediaNode', data: { modality },
})) as LumenNode[];
const edges: LumenEdge[] = [
  { id: 'derived', source: 'n0', target: 't', data: { edge_meta: { relation: 'derived' } } },
  { id: 'other', source: 'n0', target: 'x' },
  { id: 'missing', source: 'deleted', target: 't' },
  ...[1, 0, 3, 2, 4, 5].map(i => ({ id: 'e' + i, source: 'n' + i, target: 't' })),
];

it.each([
  [seed, 'separate', ['e0', 'e3', 'e2', 'e4'], ['多余音频', '视频', '图片']],
  [seed, 'dubbing', ['e1', 'e0', 'e2', 'e4'], ['音频', '多余视频', '图片']],
  [seed, 'music', [], []],
  ['dashscope:cosyvoice-v3-plus', 'voice', ['e0', 'e3', 'e2', 'e4'], ['多余音频', '视频', '图片']],
  ['minimax:speech-2.8-hd', 'voice', ['e1', 'e0', 'e3', 'e2', 'e4'], ['音频', '视频', '图片']],
] as const)('preserves edge order, text, derived and unrelated edges on %s %s', (model, purpose, ids, kinds) => {
  const plan = planAudioEdges('t', model, purpose, nodes, edges);
  expect(plan.toRemoveIds).toEqual(ids);
  expect([...plan.removedKinds]).toEqual(kinds);
});

const input: VideoInput = Object.freeze({
  model: 'volcengine:doubao-seedance-2-5-260628',
  params: Object.freeze({ draft_task_id: 'stale', seed: 3, kling_mode: 'std', omni_reference_task_type: 'edit' }),
  videoMode: 'first_last', first: 'a', last: 'b', ratio: 'adaptive', duration: 6,
  resolution: '480p', outputFormat: 'mov', audioOn: true, webSearchOn: true,
  hasAnyMediaRef: true, hasAnyVisualRef: true,
});

it('keeps draft task ids out of edits, model switches, ordinary runs and uploads', () => {
  const edit = planVideoParams(input, { first_frame_url: null }, 'edit');
  expect(edit.params).toMatchObject({ first_frame_url: null, last_frame_url: 'b', is_draft: true, output_format: 'mp4' });
  const run = planVideoParams(input, { first_frame_url: null }, 'run');
  expect(run.params).not.toHaveProperty('first_frame_url');
  expect(run.params.is_uploaded).toBe(false);
  const changed = planVideoModelSwitch(input, input.model);
  const attempt = planDraftUpscale(input.params, '1080p', 'paid');
  expect(attempt.request).toEqual({ ...attempt.persisted, draft_task_id: 'paid' });
  const media = { modality: 'video', params: input.params } as MediaNodeData;
  const upload = uploadNodeFields(media, media, 'video', true);
  for (const params of [edit.params, run.params, changed.params, attempt.previous, attempt.persisted, upload.params]) {
    expect(params).not.toHaveProperty('draft_task_id');
    expect(params).toHaveProperty('seed', 3);
  }
  expect(input.params?.draft_task_id).toBe('stale');
});

it('clears incompatible options and respects model capabilities', () => {
  const lip = planVideoModelSwitch(input, 'dashscope:wan2.2-s2v');
  expect(lip.mode).toBe('reference');
  for (const key of ['first_frame_url', 'last_frame_url', 'kling_mode', 'generate_audio', 'duration', 'ratio',
    'omni_reference_task_type', 'web_search', 'output_format']) expect(lip.params).not.toHaveProperty(key);
  const hailuo = planVideoModelSwitch(input, 'minimax:MiniMax-Hailuo-2.3-Fast');
  expect(hailuo.params.first_frame_url).toBe('a');
  expect(hailuo.params).not.toHaveProperty('last_frame_url');
  const kling = planVideoModelSwitch({ ...input, resolution: '1080p' }, 'kling:kling-v3');
  expect(kling.params.kling_mode).toBe('pro');
  const h3 = planVideoModelSwitch({ ...input, hasAnyVisualRef: false }, 'minimax:MiniMax-H3');
  expect(h3.params.ratio).toBe('16:9');
  const edit = planVideoParams(input, { video_mode: 'edit' }, 'run');
  expect(edit.params.omni_reference_task_type).toBe('edit');
  expect(edit.params).not.toHaveProperty('last_frame_url');
  expect(edit.params).not.toHaveProperty('web_search');
});

it('resolves frame links unambiguously, including multiple edges from a single source', () => {
  const a = { sourceNodeId: 'n0', edgeId: 'e0', url: 'a', title: 'A' };
  const b = { ...a, url: 'b', edgeId: 'e6' };
  const links = [...edges, { id: 'e6', source: 'n0', target: 't' }];
  const swap = planFrameSwap('t', links, a, b);
  expect(swap?.changes.map(change => [change.edge.id, change.slot])).toEqual([
    ['e0', 'last_frame'], ['e6', 'first_frame'],
  ]);
  for (const edgeId of [undefined, 'derived', 'missing', 'other', 'e6']) {
    expect(planFrameSwap('t', links, { ...a, edgeId }, b)).toBeNull();
  }
  expect(planFrameSwap('t', [], { url: 'local', title: '' }, null)?.changes).toEqual([]);
});

it('does not use a different draft when the active version is outside the trimmed list', () => {
  const source = videoDraftSource({
    active_version: 2, active_version_id: 'two', vendor_task_id: 'active', is_draft: true,
    versions: [{ version: 8, id: 'eight', prompt: '', created_at: '', vendor_task_id: 'wrong' }],
  });
  expect(source.task).toBe('active');
});

it('never reuses a paid draft from an earlier version after an in-place cut', () => {
  const original = { version: 1, id: 'old', prompt: '', created_at: '', vendor_task_id: 'paid', is_draft: true };
  const edit = { version: 2, prompt: '', created_at: '', url: 'cut.mp4' };
  for (const versions of [[original, edit], [edit], [original]]) {
    const source = videoDraftSource({
      active_version: 2, active_version_id: 'old', vendor_task_id: 'paid', is_draft: true, versions,
    });
    expect(source.task).toBe('');
    expect(source.draft).toBe(false);
  }
});

it('binds explicit video slots first, then unslotted images in order without duplicating sources', () => {
  const a = { edgeId: 'e1', nodeId: 'a', url: 'image', thumb: '', modality: 'image', title: 'A' };
  const b = { ...a, edgeId: 'e2', nodeId: 'b', url: 'movie', lastFrameUrl: 'end',
    modality: 'video', slot: 'last_frame' };
  const refs = [a, { ...a, edgeId: 'dup' }, b];
  const pair = resolveFrameBindings(refs, {}, null, null, false, false, false);
  expect(pair.nextFirst?.url).toBe('image');
  expect(pair.nextLast?.url).toBe('end');
  expect(resolveFrameBindings(refs, {}, null, null, false, false, true).nextLast).toBeNull();
  const params = { first_frame_url: 'image', last_frame_url: 'end' };
  expect(resolveFrameBindings([], params, pair.nextFirst, pair.nextLast, true, true, false))
    .toEqual({ nextFirst: null, nextLast: null });
  const external = resolveFrameBindings([], params, null, null, false, false, false);
  expect(external.nextFirst?.url).toBe('image');
  expect(external.nextLast?.url).toBe('end');
});

it('keeps an external replacement URL when its former frame edge disappears in the same update', () => {
  const first = { edgeId: 'before', sourceNodeId: 'old', title: 'old', url: 'before.png' };
  const params = { first_frame_url: 'replacement.png' };
  const next = resolveFrameBindings([], params, first, null, true, false, false);
  expect(next.nextFirst?.url).toBe('replacement.png');
  expect(next.nextFirst?.edgeId).toBeUndefined();
});
