// @vitest-environment jsdom
import { act, createElement, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import {
  updateCanvasNodeApi,
  batchUpdateCanvasNodesApi,
  updateCanvasEdgeApi,
} from '@/api/canvasElements';
import { observeNode, resetEditBaselines } from '@/api/editBaselines';
import { useTimelineState } from '@/components/canvas/studios/timeline/useTimelineState';
import { createEmptySpec } from '@/components/canvas/studios/timeline/timelineMath';

vi.mock('@/store/useCanvasStore', () => ({
  runWithoutTemporalHistory: (fn: () => unknown) => fn(),
  useCanvasStore: { getState: () => ({ activeCanvasId: null, nodes: [] }) },
}));

afterEach(() => {
  resetEditBaselines();
  vi.unstubAllGlobals();
});

it('guards the actual changed coordinates and advances only confirmed fields', async () => {
  observeNode('canvas', { id: 'n', width: null, position_x: 0, position_y: 2 });
  const send = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ id: 'n', width: 180, position_x: 88 }))
    .mockResolvedValueOnce(Response.json({ updated: [{ id: 'n', width: 200, position_x: 4 }] }))
    .mockResolvedValueOnce(new Response('conflict', { status: 409 }))
    .mockResolvedValueOnce(Response.json({ id: 'n', width: 300 }));
  vi.stubGlobal('fetch', send);
  await updateCanvasNodeApi('canvas', 'n', { width: 180 });
  await batchUpdateCanvasNodesApi('canvas', [{ id: 'n', width: 200, position_x: 4 }]);
  await expect(updateCanvasNodeApi('canvas', 'n', { width: 222 })).rejects.toMatchObject({
    status: 409,
  });
  await updateCanvasNodeApi('canvas', 'n', { width: 300 });
  expect(
    send.mock.calls.map(([, init]) => {
      const body = JSON.parse(init.body);
      return (body.nodes?.[0] ?? body).expected;
    }),
  ).toEqual([{ width: null }, { width: 180, position_x: 0 }, { width: 200 }, { width: 200 }]);
});

it('sends the reconnect and associated frame changes together', async () => {
  const send = vi.fn().mockResolvedValue(Response.json({ id: 'e' }));
  vi.stubGlobal('fetch', send);
  await updateCanvasEdgeApi('canvas', 'e', {
    source_node_id: 'src',
    target_node_id: 'dst',
    expected: { source_node_id: 'prior' },
    slot_changes: [{ id: 'sibling', slot: 'last_frame', expected_slot: 'first_frame' }],
    node_changes: [{ id: 'dst', config: { params: { ratio: '1:1' } }, expected: { params: {} } }],
  });
  expect(send).toHaveBeenCalledTimes(1);
  const init = send.mock.calls[0][1];
  expect(init.method).toBe('PATCH');
  expect(JSON.parse(init.body)).toMatchObject({
    expected: { source_node_id: 'prior' },
    node_changes: [{ expected: { params: {} } }],
    slot_changes: [{ expected_slot: 'first_frame' }],
  });
});

it('keeps an untouched title out of autosave and only overwrites a confirmed conflicting title', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const root = createRoot(document.createElement('div'));
  let state!: ReturnType<typeof useTimelineState>;
  let rename!: (name: string) => void;
  let title = '';
  function Editor() {
    const [draft, setDraft] = useState('first');
    rename = setDraft;
    title = draft;
    state = useTimelineState({
      canvasId: 'c',
      canEdit: true,
      draftTitle: draft,
      onTitleSynced: setDraft,
      serverSpecRaw: null,
    });
    return null;
  }
  const send = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ node: { id: 'cut', title: 'team' }, revision: 3 }))
    .mockResolvedValueOnce(
      Response.json(
        { detail: 'conflict', current_title: 'new', current_revision: 3 },
        { status: 409 },
      ),
    )
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce(Response.json({ node: { id: 'cut', title: 'mine' }, revision: 4 }));
  vi.stubGlobal('fetch', send);
  try {
    await act(async () => {
      root.render(createElement(Editor));
    });
    const spec = createEmptySpec();
    spec.revision = 2;
    spec.video_clips.push({
      clip_id: 'v',
      node_id: 'source',
      source_version: 1,
      source_duration_sec: 1,
      media_type: 'video',
      title: 'clip',
      in_sec: 0,
      out_sec: 1,
      speed: 1,
      hold_sec: 0,
      volume_db: 0,
      muted: false,
      transition_in: { type: 'none', duration_sec: 0 },
    });
    await act(async () => state.load(spec, { nodeId: 'cut', title: 'first' }));
    await act(async () => {
      expect(await state.saveNow()).toBe(true);
    });
    expect(JSON.parse(send.mock.calls[0][1].body)).not.toHaveProperty('title');
    expect(title).toBe('team');
    await act(async () => rename('mine'));
    await act(async () => {
      expect(await state.saveNow()).toBe(false);
    });
    expect(state.saveState).toBe('conflict');
    expect(JSON.parse(send.mock.calls[1][1].body)).toMatchObject({
      title: 'mine',
      expected_title: 'team',
    });
    await act(async () => state.resolveConflict('reload'));
    expect(state.saveState).toBe('conflict');
    expect(state.dirty).toBe(true);
    expect(title).toBe('mine');
    await act(async () => state.resolveConflict('overwrite'));
    expect(JSON.parse(send.mock.calls[3][1].body)).toMatchObject({
      title: 'mine',
      expected_title: 'new',
    });
    expect(state.dirty).toBe(false);

    // Repeated clicks during one in-flight save should submit the new edits once.
    let finish!: (res: Response) => void;
    send
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
      )
      .mockResolvedValueOnce(Response.json({ node: { id: 'cut', title: 'final' }, revision: 6 }));
    await act(async () => rename('pending'));
    let inFlight!: Promise<boolean>;
    await act(async () => {
      inFlight = state.saveNow();
    });
    await act(async () => rename('final'));
    await act(async () => {
      const second = state.saveNow();
      const third = state.saveNow();
      finish(Response.json({ node: { id: 'cut', title: 'pending' }, revision: 5 }));
      expect(await Promise.all([inFlight, second, third])).toEqual([true, true, true]);
    });
    expect(send).toHaveBeenCalledTimes(6);
    expect(JSON.parse(send.mock.calls[5][1].body)).toMatchObject({
      expected_revision: 5,
      expected_title: 'pending',
      title: 'final',
    });
    expect(title).toBe('final');
    vi.useFakeTimers();
    try {
      send.mockRejectedValueOnce(new TypeError('offline'));
      await act(async () => rename('unsaved'));
      await act(async () => {
        expect(await state.saveNow()).toBe(false);
      });
      expect(state.saveState).toBe('error');
      expect(state.dirty).toBe(true);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15000);
      });
      expect(send).toHaveBeenCalledTimes(7);
      send.mockResolvedValueOnce(
        Response.json({ node: { id: 'cut', title: 'unsaved' }, revision: 7 }),
      );
      await act(async () => {
        expect(await state.saveNow()).toBe(true);
      });
      expect(state.dirty).toBe(false);
    } finally {
      vi.useRealTimers();
    }

    await act(async () => state.load(spec, { nodeId: null, title: 'new draft' }));
    send
      .mockRejectedValueOnce(new TypeError('response lost'))
      .mockResolvedValueOnce(
        Response.json({ node: { id: 'created-once', title: 'new draft' }, revision: 1 }),
      );
    await act(async () => {
      expect(await state.saveNow()).toBe(false);
    });
    await act(async () => {
      expect(await state.saveNow()).toBe(true);
    });
    const [lost, retried] = send.mock.calls.slice(-2).map((call) => JSON.parse(call[1].body));
    expect(lost.operation_id).toMatch(/^[a-f0-9]{32}$/);
    expect(retried.operation_id).toBe(lost.operation_id);
    expect(state.nodeId).toBe('created-once');

    // The first create reached the server, but the retry now contains further edits.
    await act(async () => state.load(spec, { nodeId: null, title: 'another draft' }));
    send
      .mockRejectedValueOnce(new TypeError('response lost'))
      .mockResolvedValueOnce(
        Response.json(
          {
            detail: 'conflict',
            draft_node_id: 'existing',
            current_title: 'another draft',
            current_revision: 2,
          },
          { status: 409 },
        ),
      )
      .mockResolvedValueOnce(Response.json({ node: { id: 'existing', title: 'edited' }, revision: 3 }));
    await act(async () => {
      expect(await state.saveNow()).toBe(false);
    });
    await act(async () => rename('edited'));
    await act(async () => {
      expect(await state.saveNow()).toBe(false);
    });
    expect(state.nodeId).toBe('existing');
    expect(state.saveState).toBe('conflict');
    expect(state.dirty).toBe(true);
    const [original, changed] = send.mock.calls.slice(-2).map((call) => JSON.parse(call[1].body));
    expect(original.operation_id).not.toBe(lost.operation_id);
    expect(changed.operation_id).toBe(original.operation_id);
    await act(async () => state.resolveConflict('overwrite'));
    const [url, init] = send.mock.calls.at(-1)!;
    expect(url).toContain('existing');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toMatchObject({
      expected_revision: 2,
      expected_title: 'another draft',
      title: 'edited',
    });
    expect(state.dirty).toBe(false);
  } finally {
    await act(async () => root.unmount());
  }
});
