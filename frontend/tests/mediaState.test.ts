// @vitest-environment jsdom
import { expect, it } from 'vitest';
import { stripEdgeMetaForApi } from '@/lib/edgeMetadata';
import {
  canEditMediaNode, findUploadTarget, isEligibleMediaDrag, uploadVersionInfo,
} from '@/lib/mediaNodeRules';
import { resolveVideoModeFromParams } from '@/components/canvas/nodes/videoNodeRules';
import { compareStreamIds, mergeNodeRuntimeInfo } from '@/store/runtimeSelectors';
import { computeIncomingEdgesByTarget, computeUnresolvedCommentCounts } from '@/store/canvasDerived';
import type { CanvasCommentItem, LumenMediaNode } from '@/types/canvas';

it('keeps upload version numbers monotonic even with a truncated history', () => {
  const versions = [{ version: 2, prompt: '本地上传：clip.mov', created_at: '2026-01-01' }];
  const trimmed = uploadVersionInfo({
    versions, active_version: 2, versions_count: 5, versions_max_version: 12,
  }, undefined);
  expect(trimmed).toMatchObject({ nextVer: 13, hasPriorGeneratedVersions: true });
  expect(uploadVersionInfo(undefined, { versions })).toMatchObject({
    nextVer: 3, hasPriorGeneratedVersions: false,
  });
  expect(uploadVersionInfo({ active_version: 14, versions }, undefined).nextVer).toBe(15);
  expect(uploadVersionInfo({ versions: [{ version: 2, prompt: '生成海浪', created_at: '2026-01-01' }] }, undefined)
    .hasPriorGeneratedVersions).toBe(true);
});

it('drops stale upload callbacks after switching users, changing canvases or removing a node', () => {
  const origin = { canvasId: 'a', generation: 1, nodeId: 'n' };
  const node = { id: 'n', type: 'mediaNode' } as LumenMediaNode;
  const current = { activeCanvasId: 'a', nodes: [node] };
  expect(findUploadTarget(origin, current, 1)).toBe(node);
  expect(findUploadTarget(origin, current, 2)).toBeUndefined();
  expect(findUploadTarget(origin, { ...current, activeCanvasId: 'b' }, 1)).toBeUndefined();
  expect(findUploadTarget(origin, { ...current, nodes: [] }, 1)).toBeUndefined();
});

it('applies identical lock and drag rules across the three media kinds', () => {
  expect(canEditMediaNode(true)).toBe(true);
  expect(canEditMediaNode(false)).toBe(false);
  expect(canEditMediaNode(true, true)).toBe(false);
  expect(canEditMediaNode(true, false, true)).toBe(false);
  const drag = (type: string, types = ['Files']) => ({ types, items: [{ type }] } as unknown as DataTransfer);
  for (const kind of ['image', 'video', 'audio'] as const) {
    expect(isEligibleMediaDrag(drag(kind.toUpperCase() + '/test'), kind)).toBe(true);
    expect(isEligibleMediaDrag(drag('text/plain'), kind)).toBe(false);
    expect(isEligibleMediaDrag(drag(''), kind)).toBe(true);
    expect(isEligibleMediaDrag(drag('', ['text']), kind)).toBe(false);
  }
});

it('preserves explicit video modes and removes server-only edge fields without mutating state', () => {
  const edge = Object.freeze({ created_at: 'yesterday', slot: 'first_frame', weight: 0.5 });
  expect(stripEdgeMetaForApi(edge)).toEqual({ slot: 'first_frame', weight: 0.5 });
  expect(stripEdgeMetaForApi()).toEqual({});
  expect(resolveVideoModeFromParams({ video_mode: 'edit' }, true)).toBe('edit');
  expect(resolveVideoModeFromParams({ last_frame_url: '/last' })).toBe('first_last');
  expect(resolveVideoModeFromParams(undefined)).toBe('reference');
});

it('preserves incoming edge order and reuses unchanged comment counts', () => {
  const edges = ['b', 'a'].map((id) => ({ id, source: id, target: 'z' }));
  expect(computeIncomingEdgesByTarget(edges).z).toEqual(edges);
  const counts = { z: 1 };
  const comments = [{ node_id: 'z' }, { node_id: 'z', resolved: true }] as CanvasCommentItem[];
  expect(computeUnresolvedCommentCounts(comments, counts)).toBe(counts);
  expect(computeUnresolvedCommentCounts([], counts)).toEqual({});
});

it('orders stream ids numerically and clears transient metadata when a task finishes', () => {
  expect(compareStreamIds('99-12', '99-9')).toBeGreaterThan(0);
  expect(compareStreamIds('100-0', '99-12')).toBeGreaterThan(0);
  const before = { status: 'generating' as const, gracefulLanding: true, startedAt: '2026-01-01T00:00:00Z', progress: 70 };
  const done = mergeNodeRuntimeInfo(before, { status: 'done', progress: 100 });
  expect(done.startedAt).toBeUndefined();
  expect(done.gracefulLanding).toBeUndefined();
  expect(before.gracefulLanding).toBe(true);
});
