// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import type { TimelineVoiceClip } from '@/api/timeline';
import type { LumenMediaNode } from '@/types/canvas';
import cases from '../../backend/tests/fixtures/timeline_cases.json';
import { clipDuration, clipRange, clipSeconds, updateTail } from '@/components/canvas/studios/clipRange';
import { buildDropAction } from '@/components/canvas/studios/timeline/dropActions';
import { addCueAt, splitAtPlayhead } from '@/components/canvas/studios/timeline/timelineActions';
import { audioOverruns, extendLastToFitAudio, nativeDuckGain, voiceSpans } from '@/components/canvas/studios/timeline/timelineAudio';
import { SubtitleImportError } from '@/components/canvas/studios/timeline/subtitleImport';
import {
  activeCueAt, buildInitialTimelineSpec, coerceTimelineSpec, computeTimelineLayout, createEmptySpec, normalizeSpecClient,
  parseSrtText, parseSrtToCues, resolveTimelineAnchors, splitVideoClip, validateSpecForRender,
} from '@/components/canvas/studios/timeline/timelineMath';

function singleShot(length = 4) {
  const spec = createEmptySpec();
  spec.video_clips.push({
    clip_id: 'one', node_id: 'v', in_sec: 0, out_sec: length, title: '镜头一',
    source_duration_sec: length, source_version: 1, speed: 1, hold_sec: 0, volume_db: 0,
    muted: false, media_type: 'video', transition_in: { type: 'none', duration_sec: 0 },
  });
  return spec;
}

function voice(start: number, length: number, overrides: Partial<TimelineVoiceClip> = {}): TimelineVoiceClip {
  return {
    clip_id: 'voice', node_id: 'audio', title: '旁白', start_sec: start, in_sec: 0, out_sec: length,
    muted: false, source_duration_sec: length, source_version: 1, volume_db: 0, anchor_clip_id: null,
    anchor_offset_sec: 0, fade_in_sec: 0, fade_out_sec: 0, ...overrides,
  };
}

function textNode(text: string): LumenMediaNode {
  return {
    id: 'srt', type: 'mediaNode', position: { x: 0, y: 0 },
    data: { title: '字幕', executionMode: 'manual', prompt: '', modality: 'text', output: { text } },
  };
}

function drop(text: string, length = 4) {
  const action = buildDropAction(
    { kind: 'text_node', nodeId: 'srt' }, 0, { textNodes: [textNode(text)], resolveMedia: () => null },
  );
  const result = action(singleShot(length));
  if ('error' in result) throw new Error(result.error);
  return result;
}

it.each(cases.splits)('checks the source and played spans at $at s / $speed x, hold $hold', ({ speed, hold, at, ok }) => {
  const spec = singleShot();
  Object.assign(spec.video_clips[0], { speed, hold_sec: hold });
  const before = computeTimelineLayout(spec);
  const result = splitVideoClip(spec, 'one', at);
  if (!ok) {
    expect(result).toHaveProperty('error');
    expect(spec.video_clips).toHaveLength(1);
    expect(splitAtPlayhead(spec, 'one', at)).not.toHaveProperty('pauseAt');
    return;
  }
  if ('error' in result) throw new Error(result.error);
  const split = normalizeSpecClient(result.spec);
  expect(split.video_clips[0].out_sec).toBe(split.video_clips[1].in_sec);
  expect(computeTimelineLayout(split).total_duration_sec).toBe(before.total_duration_sec);
});

it.each(cases.transitions)('honors $seconds s transitions and explains the re-anchored cut', ({ seconds, total, voice: start }) => {
  const spec = singleShot();
  spec.video_clips.push({ ...spec.video_clips[0], clip_id: 'two', transition_in: { type: 'dissolve', duration_sec: seconds } });
  spec.voice_clips.push(voice(0, 1, { anchor_clip_id: 'two', anchor_offset_sec: 0.5 }));
  const projected = resolveTimelineAnchors(spec).spec;
  expect(computeTimelineLayout(projected).total_duration_sec).toBe(total);
  expect(projected.voice_clips[0].start_sec).toBe(start);
  if (seconds === 1) {
    const edit = splitAtPlayhead(projected, 'two', 4);
    expect(edit).toMatchObject({ pauseAt: 4, message: expect.stringMatching(/0\.65.*4\.65/) });
  }
});

it('selects the target section when dragging, pasting and building a timeline', () => {
  const pasted = parseSrtToCues(cases.bilingual, 4);
  expect(pasted.map(c => c.text)).toEqual(['Hello']);
  expect(drop(cases.bilingual).spec.subtitle?.cues.map(c => c.text)).toEqual(['Hello']);
  const video = textNode('');
  video.id = 'video';
  video.data.modality = 'video';
  const built = buildInitialTimelineSpec({
    videos: [video], perClipVoice: [null], globalVoice: null, bgm: null, subtitleNode: textNode(cases.bilingual),
  }, { video: 4 });
  expect(built.subtitle?.cues.map(c => c.text)).toEqual(['Hello']);
  expect(activeCueAt([...pasted, { ...pasted[0], id: 'extra', text: '你好' }], 1)?.text).toBe('Hello\n你好');
});

it('separates adjoining SRT cues, preserves prose, and rejects residual timing in imports and renders', () => {
  expect(parseSrtText(cases.multiline).map(c => c.text)).toEqual(['寄给明天\n请看[1-3]页', '海[2024-2025]']);
  for (const body of cases.residue) {
    const broken = '1\n00:00:00,240 --> 00:00:00,410\n' + body;
    expect(() => drop(broken)).toThrow(SubtitleImportError);
    expect(() => parseSrtToCues(broken, 4)).toThrow('时间码');
    const old = drop(cases.bilingual).spec;
    old.subtitle!.cues[0].text = body;
    expect(validateSpecForRender(old, computeTimelineLayout(old))[0]).toContain('时间码');
  }
  expect(() => parseSrtText('1\n00:00:00,000 --> 00:00:00,900\n完\n00:00:02,200 --> ?')).toThrow();
});

it('requires explicit confirmation for each kind of partial subtitle import', () => {
  const source = Array.from({ length: 201 }, (_, i) => {
    const clock = '00:' + String(Math.floor(i / 60)).padStart(2, '0') + ':' + String(i % 60).padStart(2, '0');
    return String(i + 1) + '\n' + clock + ',000 --> ' + clock + ',600\n行' + String(i + 1);
  });
  const exact = source.slice(0, 200).join('\n\n');
  const tooMany = source.join('\n\n');
  expect(parseSrtToCues(exact, 300)).toHaveLength(200);
  expect(() => parseSrtToCues(tooMany, 300)).toThrow('共解析 201');
  const pending = drop(tooMany, 300);
  expect(pending.confirmation).toContain('1 条超出 200');
  expect(pending.spec.subtitle?.cues.at(-1)?.text).toBe('行200');
  const warn = vi.fn();
  const result = parseSrtToCues('1\n00:00:00,000 --> 00:00:02,000\n' + '🐚'.repeat(501)
    + '\n\n2\n00:00:03,000 --> 00:00:06,000\n外', 1, undefined, new Set(), warn);
  expect(Array.from(result[0].text)).toHaveLength(500);
  expect(warn.mock.calls[0][0]).toMatch(/完全超出片长[\s\S]*超过片尾[\s\S]*超过 500/);
  expect(() => parseSrtToCues('1\n00:00:05,000 --> 00:00:06,000\n无效', 4)).toThrow('可上轨 0');
});

it('ducks only inside merged audible voice spans, including smooth boundaries', () => {
  const spans = voiceSpans([voice(2, 1), voice(2.5, 1), voice(0, 1, { muted: true })], 4);
  expect(spans).toEqual([{ start: 2, end: 3.5 }]);
  expect(nativeDuckGain(spans, 1)).toBe(1);
  expect(nativeDuckGain(spans, 2.02)).toBeCloseTo(.65);
  expect(nativeDuckGain(spans, 2.99)).toBeCloseTo(.3);
  expect(nativeDuckGain(spans, 3.46)).toBeCloseTo(.65);
  expect(nativeDuckGain(spans, 3.5)).toBe(1);
});

it('lists complete and partial tail losses and extends only as much as required', () => {
  const spec = singleShot();
  spec.voice_clips = [voice(3, 2), voice(4.5, 1.5), voice(4.5, 9, { muted: true }), voice(3, 1)];
  const losses = audioOverruns(spec, 4);
  expect(losses.map(c => c.message)).toEqual(['配音「旁白」有 1 秒无法导出', '配音「旁白」有 1.5 秒无法导出']);
  const fit = extendLastToFitAudio(spec);
  if ('error' in fit) throw new Error(fit.error);
  expect(computeTimelineLayout(fit.spec).total_duration_sec).toBe(6);
  expect(spec.video_clips[0].hold_sec).toBe(0);
  spec.voice_clips = [voice(30, 1)];
  expect(extendLastToFitAudio(spec)).toHaveProperty('error');
  const project = cases.project;
  const duration = computeTimelineLayout(singleShot(project.length)).total_duration_sec;
  expect(duration * project.fps).toBe(project.frames);
});

it('preserves EOF during metadata refinement and trims only the requested milliseconds', () => {
  for (const duration of [3.54, 4.042]) {
    const actual = clipDuration(duration, 12);
    expect(clipRange(0, actual, actual)).toEqual({ start_sec: 0 });
    expect(clipSeconds(actual)).toBe(String(duration));
    expect(updateTail(4, 4, actual)).toBe(duration);
    expect(updateTail(2, 4, actual)).toBe(2);
  }
  expect(clipRange(.5, .7, 3.54)).toEqual({ start_sec: .5, end_sec: .7 });
  expect(clipRange(.5, 3.53, 3.54)).toEqual({ start_sec: .5, end_sec: 3.53 });
});

it.each(['global', 'shot'] as const)('preserves the image tail needed by a long %s voice after reload and split', mode => {
  const image = textNode(''), audio = textNode('');
  image.id = 'picture';
  image.data.modality = 'image';
  audio.id = 'voice';
  audio.data.modality = 'audio';
  const built = buildInitialTimelineSpec({
    videos: [image], perClipVoice: [mode === 'shot' ? audio : null],
    globalVoice: mode === 'global' ? audio : null, bgm: null, subtitleNode: null,
  }, { voice: 32 });
  expect(built.video_clips[0]).toMatchObject({ out_sec: 30, hold_sec: 2 });
  const spec = normalizeSpecClient(coerceTimelineSpec(built)!);
  expect(computeTimelineLayout(spec).total_duration_sec).toBe(32);
  const split = splitVideoClip(spec, spec.video_clips[0].clip_id, 15);
  if ('error' in split) throw new Error(split.error);
  expect(split.spec.video_clips.map(c => c.hold_sec)).toEqual([0, 2]);
  expect(computeTimelineLayout(normalizeSpecClient(split.spec)).total_duration_sec).toBe(32);
  spec.voice_clips = [voice(0, 40)];
  const fit = extendLastToFitAudio(spec);
  if ('error' in fit) throw new Error(fit.error);
  expect(fit.spec.video_clips[0]).toMatchObject({ out_sec: 30, hold_sec: 10 });
  spec.voice_clips = [voice(0, 40.001)];
  expect(extendLastToFitAudio(spec)).toHaveProperty('error');
  expect(spec.video_clips[0].hold_sec).toBe(2);
});

it('applies the same code point limit to manual subtitles as imported subtitles', () => {
  const spec = singleShot();
  const layout = computeTimelineLayout(spec);
  const full = '🐚'.repeat(500);
  const edit = addCueAt(spec, layout, 0, full);
  if ('error' in edit) throw new Error(edit.error);
  expect(normalizeSpecClient(edit.spec).subtitle?.cues[0].text).toBe(full);
  expect(addCueAt(spec, layout, 0, full + '字')).toHaveProperty('error');
});
