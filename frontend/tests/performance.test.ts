// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { executeNodeDirect } from '@/api/canvasElements';
import { fetchWorkspacePage } from '@/api/workspace';
import { draggedPositions, flowNodes, nodeSize, VIRTUALIZE_ABOVE } from '@/lib/flowGeometry';
import { findNonOverlappingPosition } from '@/lib/viewportGeometry';
import type { LumenNode } from '@/types/canvas';

afterEach(() => vi.unstubAllGlobals());

function textNode(id: string): LumenNode {
  return {
    id,
    type: 'mediaNode',
    data: { modality: 'text', title: id, prompt: '', executionMode: 'manual' },
    position: { x: 2, y: 3 },
  };
}

it('keeps geometry hints out of store data, reuses neighbours and respects real measurements', () => {
  const rows = Array.from({ length: VIRTUALIZE_ABOVE }, (_, i) => textNode(String(i)));
  expect(flowNodes(rows)).toBe(rows);
  rows.push(textNode('last'));
  const first = flowNodes(rows);
  expect(first[0].measured).toEqual({ width: 248, height: 278 });
  expect(first[0].handles).toHaveLength(2);
  expect(rows[0].measured).toBeUndefined();
  expect(rows[0].handles).toBeUndefined();
  rows[1] = { ...rows[1], measured: { width: 270, height: 330 } };
  const next = flowNodes(rows);
  expect(next[0]).toBe(first[0]);
  expect(next[1]).toBe(rows[1]);
  expect(next[1].handles).toBeUndefined();
});

it('reserves the full width of offscreen cards and finds a free spot beyond a dense grid', () => {
  const audio = textNode('audio');
  if (audio.type !== 'mediaNode') throw new Error('expected a media card');
  audio.data.modality = 'audio';
  expect(nodeSize(audio)).toEqual({ width: 336, height: 196 });
  const base = { x: 315, y: 3 };
  expect(findNonOverlappingPosition(base, [audio])).not.toEqual(base);
  const large = { ...audio, position: { x: -3000, y: -3000 }, measured: { width: 6000, height: 6000 } };
  expect(findNonOverlappingPosition(base, [large]).y).toBeGreaterThan(3000);
  expect(findNonOverlappingPosition(base, [{ ...large, hidden: true }])).toEqual(base);
});

it('persists grouped and individually dragged nodes once using current positions', () => {
  const group: LumenNode = {
    id: 'group',
    type: 'groupNode',
    position: { x: 1, y: 0 },
    data: { title: 'g', color: 'slate', memberNodeIds: ['a', 'b', 'deleted'] },
  };
  const rows = [textNode('a'), textNode('b'), group, textNode('other')];
  const moved = [group, { ...textNode('a'), position: { x: -1, y: 20 } }, textNode('deleted')];
  expect(draggedPositions(rows, moved)).toEqual([
    { id: 'group', position_x: 1, position_y: 0 },
    { id: 'a', position_x: 2, position_y: 3 },
    { id: 'b', position_x: 2, position_y: 3 },
  ]);
});

it('uses the last visible row for created cursors and preserves project/team/search filters', async () => {
  const rows = Array.from({ length: 49 }, (_, i) => ({
    id: String(i),
    created_at: 'time' + i,
    updated_at: 'other',
  }));
  const send = vi
    .fn()
    .mockResolvedValueOnce(Response.json(rows, { headers: { 'X-Total-Count': '49' } }))
    .mockResolvedValueOnce(Response.json(rows.slice(48)));
  vi.stubGlobal('fetch', send);
  const query = {
    spaceType: 'team',
    teamId: 't',
    folderId: 'f',
    search: 'a+%',
    sort: 'created_asc',
  } as const;
  const page = await fetchWorkspacePage(query);
  expect(page.items).toHaveLength(48);
  expect(page.total).toBe(49);
  expect(page.next).toEqual({ timestamp: 'time47', id: '47' });
  const last = await fetchWorkspacePage(query, page.next);
  expect(last.items).toEqual([rows[48]]);
  expect(last.next).toBeUndefined();
  const qs = new URL(send.mock.calls[1][0], 'http://localhost').searchParams;
  expect(Object.fromEntries(qs)).toMatchObject({
    team_id: 't',
    folder_id: 'f',
    search: 'a+%',
    sort: 'created_asc',
    before_created_at: 'time47',
    before_id: '47',
    include_threads: 'false',
  });
  expect(qs.has('include_total')).toBe(false);
});

it('coalesces repeated generation submissions and reconciles a lost response without replay', async () => {
  let reject!: (reason: Error) => void;
  const send = vi
    .fn()
    .mockReturnValueOnce(
      new Promise((_, fail) => {
        reject = fail;
      }),
    )
    .mockResolvedValueOnce(Response.json({ node_id: 'n', job_id: 'j', status: 'queued' }));
  vi.stubGlobal('fetch', send);
  const refresh = vi.fn();
  window.addEventListener('lumen:canvas-reconcile', refresh);
  try {
    const pair = Promise.allSettled([
      executeNodeDirect('n', 'image'),
      executeNodeDirect('n', 'image'),
    ]);
    await expect(executeNodeDirect('n', 'new prompt')).rejects.toThrow('正在提交');
    reject(new TypeError('offline'));
    expect((await pair).map((r) => r.status)).toEqual(['rejected', 'rejected']);
    expect(send).toHaveBeenCalledTimes(1);
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(refresh.mock.calls[0][0].detail.nodeId).toBe('n');
    await expect(executeNodeDirect('n', 'image')).resolves.toMatchObject({ job_id: 'j' });
    expect(send).toHaveBeenCalledTimes(2);
  } finally {
    window.removeEventListener('lumen:canvas-reconcile', refresh);
  }
});
