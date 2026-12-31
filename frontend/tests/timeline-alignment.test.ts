// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { addSfxAt, addVideoClip, addVoiceAt, removeOfflineItems, setBgmFromNode } from '@/components/canvas/studios/timeline/timelineActions';
import type { TimelineStateApi } from '@/components/canvas/studios/timeline/useTimelineState';
import * as media from '@/components/canvas/studios/timeline/canvasMedia';
import { expect, it, vi } from 'vitest';
import { planAlignment } from '@/components/canvas/studios/timeline/timelineAlignment';
import { buildInitialTimelineSpec, coerceTimelineSpec, computeMediaRefStatus, computeTimelineLayout, normalizeSpecClient, resolveTimelineAnchors } from '@/components/canvas/studios/timeline/timelineMath';
import { useTimelineDurations, matchingDurations, fillNewCut } from '@/components/canvas/studios/timeline/useTimelineDurations';
import { studioSourceKey } from '@/components/canvas/studios/studioSource';
import type { LumenMediaNode } from '@/types/canvas';
import type { TimelineMediaInfo } from '@/components/canvas/studios/timeline/types';

function project(overrides: Record<string, unknown> = {}) {
  const raw = {
    revision: 4,
    video_clips: [{ clip_id: 'shot', title: '车门', node_id: 'v', out_sec: 8, source_version: 1 }],
    voice_clips: [{ clip_id: 'vo', title: '广播母带', node_id: 'a', in_sec: 0, out_sec: 6.43,
      start_sec: 0, anchor_clip_id: 'shot', source_duration_sec: 6.43, source_version: 1 }],
    sfx_clips: [{ clip_id: 'sfx', title: '风', source_type: 'builtin_sfx', sfx_id: 'sfx://whoosh_fast_01',
      start_sec: 2, out_sec: 0.7 }],
    ...overrides,
  };
  return resolveTimelineAnchors(normalizeSpecClient(coerceTimelineSpec(raw)!)).spec;
}
function lookup(id: string): TimelineMediaInfo {
  return { nodeId: id, title: id, activeVersion: id === 'v' ? 1 : 2, url: '/' + id,
    durationSec: id === 'v' ? 8 : 3.63, posterUrl: '', ratio: null, modality: id === 'v' ? 'video' : 'audio' };
}

it('D06 previews a 2.80s trim, preserves offline and built-in references and clears the warning on restore', () => {
  const spec = project();
  const offline = (id: string) => id === 'v' ? null : lookup(id);
  const plan = planAlignment(spec, offline);
  expect(plan.count).toBe(1);
  expect(plan.needsReview).toBe(true);
  expect(plan.changes).toEqual([{ label: 'A1 配音 1 · 广播母带', details: ['v1 → v2', '出点 6.43 → 3.63 秒，缩短 2.80 秒'] }]);
  expect(plan.retained).toEqual(['V1 镜头 1 · 车门 · 离线，保留片段']);
  expect(plan.next.voice_clips[0]).toMatchObject({ out_sec: 3.63, source_version: 2, source_duration_sec: 3.63 });
  expect(plan.next.video_clips).toEqual(spec.video_clips);
  expect(plan.next.sfx_clips).toEqual(spec.sfx_clips);
  expect(spec).toEqual(project());
  expect(computeMediaRefStatus(plan.next, lookup)).toEqual({ shot: 'ok', vo: 'ok' });
  expect(computeMediaRefStatus(spec, id => ({ ...lookup(id), activeVersion: 1, durationSec: 8 })))
    .toEqual({ shot: 'ok', vo: 'ok' });
});

it('updates only changed sources, skips ambiguous records and does not clamp untouched clips', () => {
  const spec = project();
  const next = planAlignment(spec, id => ({ ...lookup(id), durationSec: id === 'v' ? 4 : 8 }));
  expect(next.needsReview).toBe(false);
  expect(next.next.video_clips).toEqual(spec.video_clips);
  expect(next.next.voice_clips[0].source_version).toBe(2);
  spec.voice_clips[0].source_version = null;
  expect(computeMediaRefStatus(spec, lookup).vo).toBe('unknown');
  expect(planAlignment(spec, lookup).next).toBe(spec);
  spec.voice_clips[0].source_version = 1;
  spec.voice_clips[0].clip_id = 'shot';
  expect(planAlignment(spec, lookup).count).toBe(0);
  expect(computeMediaRefStatus(spec, lookup).shot).toBe('unknown');
});

it('lists the actual shifted shots, anchored voice, catalog SFX and subtitles while preserving their offsets', () => {
  const anchor = { anchor_clip_id: 'second', anchor_offset_sec: 0.25, start_sec: 8.25 };
  const spec = project({
    video_clips: [
      { clip_id: 'shot', node_id: 'v', source_version: 1, out_sec: 8 },
      { clip_id: 'second', node_id: 'v', source_version: 1, out_sec: 4 },
    ],
    voice_clips: [{ clip_id: 'vo', node_id: 'a', source_version: 2, out_sec: 1, ...anchor }],
    sfx_clips: [{ clip_id: 'wind', source_type: 'builtin_sfx', sfx_id: 'sfx://whoosh_fast_01', out_sec: 1, ...anchor }],
    subtitle: { enabled: true, cues: [{ id: 's1', text: '第二段', ...anchor, end_sec: 9.25 }] },
  });
  const plan = planAlignment(spec, id => ({ ...lookup(id), activeVersion: 2, durationSec: 5 }), 'shot');
  expect(plan.count).toBe(1);
  expect(plan.changes.map(c => c.label.slice(0, 2))).toEqual(['V1', 'V1', 'A1', 'A2', 'T1']);
  expect(plan.next.video_clips[1].source_version).toBe(1);
  expect(plan.next.subtitle?.cues[0]).toMatchObject({ start_sec: 5.25, end_sec: 6.25, anchor_offset_sec: 0.25 });
  expect(plan.changes.at(-1)?.details).toContain('锚点位置 8.25 → 5.25 秒');
  expect(plan.duration).toBe('工程总长 12.00 → 9.00 秒');
  expect(resolveTimelineAnchors(normalizeSpecClient(plan.next)).spec).toEqual(plan.next);
});

it('aligns only the selected canvas sound and shows a reset BGM in-point during bulk review', () => {
  const spec = project({
    sfx_clips: [{ clip_id: 'hit', title: '车铃', node_id: 'a', source_type: 'canvas_node', source_version: 1,
      in_sec: 5.2, out_sec: 6, source_duration_sec: 8 }],
    bgm: { title: '夜色', node_id: 'a', source_type: 'canvas_node', source_version: 1, in_sec: 6, source_duration_sec: 7 },
  });
  const selected = planAlignment(spec, lookup, 'hit');
  expect(selected.next.sfx_clips[0]).toMatchObject({ in_sec: 3.53, out_sec: 3.63, source_version: 2 });
  expect(selected.next.bgm).toEqual(spec.bgm);
  expect(selected.next.voice_clips).toEqual(spec.voice_clips);
  const all = planAlignment(spec, lookup);
  expect(all.count).toBe(3);
  expect(all.next.bgm?.in_sec).toBe(0);
  expect(all.changes.at(-1)?.details).toContain('入点 6.00 → 0.00 秒');
  expect(all.needsReview).toBe(true);
});

it('never uses the requested generation duration, very short metadata or a wrong modality to trim a voice', () => {
  for (const patch of [{ durationSec: null }, { durationSec: 0.09 }, { estimatedDuration: true }]) {
    const spec = project();
    const result = planAlignment(spec, id => ({ ...lookup(id), ...patch }));
    expect(result.blocked).toHaveLength(1);
    expect(result.next).toBe(spec);
  }
  const wrong = planAlignment(project(), id => ({ ...lookup(id), modality: 'video' }));
  expect(wrong.retained).toHaveLength(1);
  expect(wrong.count).toBe(0);
});

it('preserves image hold, shows offline conflicts even without a trim and never treats built-in BGM as missing', () => {
  const spec = project({ voice_clips: [], video_clips: [
    { clip_id: 'still', node_id: 'i', source_version: 1, out_sec: 5, media_type: 'image' },
    { clip_id: 'other', node_id: 'gone', source_version: 1, out_sec: 5 },
  ], bgm: { source_type: 'builtin_sfx', sfx_id: 'sfx://whoosh_fast_01' } });
  const result = planAlignment(spec, id => id === 'i' ? { ...lookup(id), modality: 'image', durationSec: 0.04 } : null);
  expect(result.next.video_clips[0]).toMatchObject({ source_version: 2, source_duration_sec: null, out_sec: 5 });
  expect(result.needsReview).toBe(true);
  expect(result.retained).toHaveLength(1);
});

it('keys probes to the actual version, retaining renewed signatures and rejecting late or unrelated measurements', () => {
  const audio = (version: number, url: string) => ({ id: 'a', type: 'mediaNode',
    data: { modality: 'audio', output: { active_version: version, url }, params: { duration: 8 } } } as LumenMediaNode);
  const node = audio(1, '/a?X-Tos-Signature=old');
  const probes = new Map([['a|' + studioSourceKey(node.data.output), 3.63]]);
  expect(matchingDurations([audio(1, '/a?X-Tos-Signature=new')], probes)).toEqual({ a: 3.63 });
  const changed = audio(2, '/a');
  expect(matchingDurations([changed], probes)).toEqual({});
  expect(media.buildMediaInfo(changed).estimatedDuration).toBe(true);
  const spec = project();
  spec.voice_clips[0].source_duration_sec = null;
  expect(fillNewCut(spec, [changed], { a: 3.63 })).toBe(spec);
  expect(fillNewCut(spec, [node], { a: 3.63 }).voice_clips[0].out_sec).toBe(3.63);
});

it('keeps the unchanged D06 opener at the recorded 4.00s when the live file measures 4.04s', () => {
  const spec = project({ video_clips: [
    { node_id: 'v', clip_id: 'shot', title: '开场·纸船', source_version: 1, source_duration_sec: 4, out_sec: 3.125 },
    { node_id: 'gone', clip_id: 'door', source_version: 1, source_duration_sec: 6, in_sec: 2.625, out_sec: 5.93 },
  ] });
  const result = planAlignment(spec, id => id === 'gone' ? null :
    id === 'v' ? { ...lookup(id), durationSec: 4.04 } : lookup(id));
  expect(result.next.video_clips).toEqual(spec.video_clips);
  expect(result.next.sfx_clips).toEqual(spec.sfx_clips);
  expect(result.next.voice_clips[0]).toMatchObject({ out_sec: 3.63, source_version: 2 });
});

it('shows a subtitle overrun after the last shot shrinks, even with no moving anchor', () => {
  const spec = project({ voice_clips: [], subtitle: { enabled: true,
    cues: [{ id: 'last', text: '再见', start_sec: 7, end_sec: 8 }] } });
  const plan = planAlignment(spec, id => ({ ...lookup(id), activeVersion: 2, durationSec: 6 }));
  expect(plan.overrun).toEqual(['字幕 1 超出对齐后的工程时长，请检查结束位置']);
  expect(plan.next.subtitle).toEqual(spec.subtitle);
});

it('keeps built-in music and effects safe when an offline clip reuses their key', () => {
  const spec = project({ bgm: { source_type: 'builtin_sfx', sfx_id: 'sfx://whoosh_fast_01' } });
  spec.voice_clips[0].clip_id = 'bgm';
  spec.video_clips[0].clip_id = 'sfx';
  const status = computeMediaRefStatus(spec, () => null);
  expect(status).toEqual({ bgm: 'unknown', sfx: 'unknown' });
  const cleaned = removeOfflineItems(spec, new Set(['bgm', 'sfx']));
  expect(cleaned.bgm).toEqual(spec.bgm);
  expect(cleaned.sfx_clips).toEqual(spec.sfx_clips);
});

it('keeps requested lengths as layout hints until the actual files are measured', () => {
  const source = (id: string, modality: string) => ({
    type: 'mediaNode', id, data: { modality, title: id, params: { duration: 8 },
      output: { active_version: 1, url: '/' + id + (modality === 'audio' ? '.wav' : '.mp4') } },
  } as LumenMediaNode);
  const video = source('v', 'video'), audio = source('a', 'audio');
  const plan = { videos: [video], perClipVoice: [audio], globalVoice: null, bgm: audio, subtitleNode: null };
  const spec = buildInitialTimelineSpec(plan, {});
  expect(spec.voice_clips[0]).toMatchObject({ out_sec: 8, source_duration_sec: null });
  expect(spec.video_clips[0]).toMatchObject({ out_sec: 8, source_duration_sec: null });
  expect(spec.bgm?.source_duration_sec).toBeNull();
  const measured = fillNewCut(spec, [video, audio], { a: 3.63, v: 9.02 });
  expect(measured.voice_clips[0]).toMatchObject({ out_sec: 3.63, source_duration_sec: 3.63 });
  expect(measured.video_clips[0]).toMatchObject({ out_sec: 9.02, source_duration_sec: 9.02 });
  expect(measured.bgm?.source_duration_sec).toBe(3.63);
  const layout = computeTimelineLayout(spec);
  const info = media.buildMediaInfo(audio);
  for (const action of [addVideoClip(spec, media.buildMediaInfo(video)), addVoiceAt(spec, layout, info, 0),
    addSfxAt(spec, layout, { node: info }, 0), setBgmFromNode(spec, info)]) {
    if ('error' in action) throw new Error(action.error);
    const next = action.spec;
    for (const item of [...next.video_clips, ...next.voice_clips, ...next.sfx_clips, next.bgm]) {
      expect(item?.source_duration_sec).toBeNull();
    }
  }
});

it('requires review when a legacy video resolves to an image or a longer BGM changes the loop', () => {
  const picture = planAlignment(project({ voice_clips: [] }), id => ({
    ...lookup(id), activeVersion: 2, modality: 'image',
  }));
  expect(picture.needsReview).toBe(true);
  expect(picture.changes[0].details.join(' ')).toContain('视频 → 图像');
  const music = project({ voice_clips: [], bgm: { node_id: 'a', source_type: 'canvas_node',
    source_duration_sec: 2, source_version: 1, loop: true } });
  const plan = planAlignment(music, lookup);
  expect(plan.needsReview).toBe(true);
  expect(plan.changes[0].details.join(' ')).toContain('配乐素材时长 2.00 → 3.63 秒');
});

it('retries failed metadata on URL renewal but reuses a successful probe for the same file', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const probe = vi.spyOn(media, 'probeMediaDurationSec').mockResolvedValueOnce(null).mockResolvedValue(3.63);
  const state = { spec: project(), loaded: true, nodeId: 'cut' } as TimelineStateApi;
  let observed: Record<string, number> = {};
  function Harness({ signature }: { signature: string }) {
    const a = { type: 'mediaNode', id: 'a', data: { modality: 'audio', output: {
      url: '/voice?X-Tos-Signature=' + signature, active_version: 2,
    } } } as LumenMediaNode;
    const durations = useTimelineDurations(true, [a], state);
    observed = durations.measured;
    return createElement('button', { onClick: () => durations.probe([a]) });
  }
  const host = document.createElement('div');
  const mounted = createRoot(host);
  try {
    for (const signature of ['expired', 'expired', 'renewed', 'again']) {
      await act(async () => mounted.render(createElement(Harness, { signature })));
      await act(async () => host.querySelector('button')!.click());
    }
    expect(probe.mock.calls.map(args => args[0])).toEqual(['/voice?X-Tos-Signature=expired', '/voice?X-Tos-Signature=renewed']);
    expect(observed).toEqual({ a: 3.63 });
  } finally {
    act(() => mounted.unmount());
    probe.mockRestore();
    vi.unstubAllGlobals();
  }
});
