// @vitest-environment jsdom
import { act, createElement, useRef } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { splitAtPlayhead } from '@/components/canvas/studios/timeline/timelineActions';
import { createEmptySpec, formatTimecode, formatVideoMeasurement } from '@/components/canvas/studios/timeline/timelineMath';
import { useTimelinePlayback } from '@/components/canvas/studios/timeline/useTimelinePlayback';
import { useTimelineState } from '@/components/canvas/studios/timeline/useTimelineState';

vi.mock('@/store/useCanvasStore', () => ({
  runWithoutTemporalHistory: (fn: () => unknown) => fn(),
  useCanvasStore: { getState: () => ({ activeCanvasId: null, nodes: [] }) },
}));

function singleShot() {
  const spec = createEmptySpec();
  spec.video_clips.push({
    node_id: 'original',
    clip_id: 'first',
    source_version: 1,
    source_duration_sec: 4.04,
    in_sec: 0,
    out_sec: 4,
    speed: 1,
    volume_db: 0,
    hold_sec: 0,
    muted: true,
    transition_in: { type: 'none', duration_sec: 0 },
    title: '原片',
    media_type: 'video',
  });
  return spec;
}

it('cuts at the playhead, focuses the new right clip and restores cursor + selection per history entry', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const root = createRoot(document.createElement('div'));
  let state!: ReturnType<typeof useTimelineState>;
  let playback!: ReturnType<typeof useTimelinePlayback>;
  function Editor() {
    state = useTimelineState({ canvasId: 'canvas', canEdit: false, draftTitle: '剪辑', serverSpecRaw: null });
    playback = useTimelinePlayback({
      enabled: state.loaded,
      layout: state.layout,
      spec: state.spec,
      resolveMedia: () => null,
      trackMix: state.trackMix,
      videoARef: useRef(null),
      videoBRef: useRef(null),
      loop: false,
    });
    state.playbackRef.current = playback;
    return null;
  }
  try {
    await act(async () => root.render(createElement(Editor)));
    await act(async () => state.load(singleShot(), { nodeId: 'node' }));
    await act(async () => {
      state.setSelection({ kind: 'video', id: 'first' });
      playback.seek(1.988);
    });
    const edit = splitAtPlayhead(state.spec, 'first', playback.getTime());
    if ('error' in edit) throw new Error(edit.error);
    await act(async () => state.commit(() => edit.spec, edit));
    const rightId = state.spec.video_clips[1].clip_id;
    expect(state.selection).toEqual({ kind: 'video', id: rightId });
    expect(playback.getTime()).toBeCloseTo(1.988);
    expect(state.spec.video_clips[1].in_sec).toBeCloseTo(1.988);
    expect(state.layout.total_duration_sec).toBeCloseTo(4);
    expect(state.spec).not.toHaveProperty('pauseAt');

    await act(async () => playback.seek(3.25));
    await act(async () => state.undo());
    expect(state.spec.video_clips).toHaveLength(1);
    expect(state.selection).toEqual({ kind: 'video', id: 'first' });
    expect(playback.getTime()).toBeCloseTo(1.988);
    await act(async () => state.redo());
    expect(state.selection).toEqual({ kind: 'video', id: rightId });
    expect(playback.getTime()).toBeCloseTo(3.25);

    // The clock must use the restored layout when undoing a trim to a shorter length.
    await act(async () => state.commit((spec) => ({ ...spec, video_clips: spec.video_clips.slice(0, 1) }), {
      select: null,
    }));
    expect(playback.getTime()).toBeCloseTo(1.988);
    await act(async () => state.undo());
    expect(playback.getTime()).toBeCloseTo(3.25);
    expect(state.selection).toEqual({ kind: 'video', id: rightId });

    await act(async () => state.load(singleShot(), { nodeId: 'different' }));
    expect(state.selection).toBeNull();
    expect(state.canRedo || state.canUndo).toBe(false);
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});

it('does not request a cursor or selection change when a split fails at the boundary', () => {
  const spec = singleShot();
  const result = splitAtPlayhead(spec, 'first', 0);
  expect(result).toHaveProperty('error');
  expect(result).not.toHaveProperty('pauseAt');
  expect(result).not.toHaveProperty('select');
  expect(spec.video_clips).toHaveLength(1);
});

it('keeps file durations independent from the requested project duration', () => {
  expect(formatVideoMeasurement({ width: 854, height: 480, duration_sec: 4.04 })).toBe('854×480 · 4.04s');
  expect(formatVideoMeasurement({ width: 1280, height: 720, duration_sec: 4 })).toBe('1280×720 · 4.00s');
  expect(formatVideoMeasurement({ width: null, height: null, duration_sec: null })).toBe('尺寸未知 · 时长未知');
});

it('keeps the text timecode consistent with decimal clip labels at a split and a minute boundary', () => {
  expect(formatTimecode(1.988)).toBe('00:01.99');
  expect(formatTimecode(2.01)).toBe('00:02.01');
  expect(formatTimecode(59.999)).toBe('01:00.00');
  expect(formatTimecode(59.999, false)).toBe('00:59');
});
