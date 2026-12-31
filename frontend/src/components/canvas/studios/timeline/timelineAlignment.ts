import { trackLabel, type MediaTrack } from '@/lib/timelineReferences';
import { audioOverruns } from './timelineAudio';
import { computeMediaRefStatus, computeTimelineLayout, finalizeSpec, round3 } from './timelineMath';
import { TIMELINE_LIMITS, type TimelineMediaInfo, type TimelineSpec } from './types';

type Lookup = (id: string) => TimelineMediaInfo | null;
type Clip = TimelineSpec['video_clips' | 'voice_clips' | 'sfx_clips'][number];
type Bgm = NonNullable<TimelineSpec['bgm']>;
type Change = { label: string; details: string[] };

export function alignmentTime(t: number) {
  return round3(t).toFixed(Math.abs(round3(t) * 100 - Math.round(t * 100)) < 1e-6 ? 2 : 3);
}

function delta(name: string, prev: number, next: number) {
  return name + ' ' + alignmentTime(prev) + ' → ' + alignmentTime(next) + ' 秒';
}

export function planAlignment(spec: TimelineSpec, lookup: Lookup, onlyKey?: string) {
  const status = computeMediaRefStatus(spec, lookup);
  const changes: Change[] = [];
  const retained: string[] = [];
  const blocked: string[] = [];
  const sources = new Map<string, unknown>();
  const updatedSources = new Map<string, string>();
  const refreshed = new Set<string>();
  let risky = false;

  function visit<T extends Clip | Bgm>(clip: T, kind: MediaTrack, i: number): T {
    if ('source_type' in clip && clip.source_type !== 'canvas_node') return clip;
    const key = 'clip_id' in clip ? clip.clip_id : 'bgm';
    const info = clip.node_id && lookup(clip.node_id);
    const name = trackLabel(kind, i) + ' · ' + (clip.title || (info && info.title) || key);
    if (clip.node_id) sources.set(clip.node_id, info && [
      info.sourceKey ?? info.url, !!info.url, info.activeVersion, info.modality, info.durationSec, info.estimatedDuration,
    ]);
    if (status[key] === 'offline' || status[key] === 'unknown') {
      retained.push(name + (status[key] === 'offline' ? ' · 离线，保留片段' : ' · 版本或片段标识待核，保留记录'));
      return clip;
    }
    if ((onlyKey !== undefined && key !== onlyKey) || status[key] !== 'updated' || !info) return clip;
    const image = info.modality === 'image';
    const dur = !image && !info.estimatedDuration && info.durationSec && Number.isFinite(info.durationSec)
      ? round3(info.durationSec) : null;
    if (!image && (dur == null || dur < TIMELINE_LIMITS.MIN_SOURCE_SPAN)) {
      blocked.push(name + ' · 新素材时长未知或不足 0.10 秒，暂不对齐');
      return clip;
    }
    refreshed.add(key);
    updatedSources.set(info.nodeId, info.sourceKey ?? info.url);
    const next = { ...clip, source_version: info.activeVersion, source_duration_sec: dur };
    if ('media_type' in next) next.media_type = image ? 'image' : 'video';
    if (dur != null && 'out_sec' in next) {
      next.out_sec = Math.min(dur, next.out_sec);
      next.in_sec = round3(Math.min(next.in_sec, Math.max(0, next.out_sec - TIMELINE_LIMITS.MIN_SOURCE_SPAN)));
    }
    return next;
  }

  const proposed = {
    ...spec,
    video_clips: spec.video_clips.map((c, i) => visit(c, 'video', i)),
    voice_clips: spec.voice_clips.map((c, i) => visit(c, 'voice', i)),
    sfx_clips: spec.sfx_clips.map((c, i) => visit(c, 'sfx', i)),
    bgm: spec.bgm && visit(spec.bgm, 'bgm', 0),
  };
  // Compare exactly what the history reducer will commit, including BGM resets,
  // transition overlaps, and the new positions of anchored clips and captions.
  const next = refreshed.size ? finalizeSpec(proposed) : spec;
  const before = computeTimelineLayout(spec);
  const after = computeTimelineLayout(next);
  function compare(a: Clip | Bgm, b: Clip | Bgm, kind: MediaTrack, i: number) {
    const details: string[] = [];
    if (a.source_version !== b.source_version) details.push('v' + a.source_version + ' → v' + b.source_version);
    const timing: string[] = [];
    if (a.in_sec !== b.in_sec) timing.push(delta('入点', a.in_sec, b.in_sec));
    if ('out_sec' in a && 'out_sec' in b && a.out_sec !== b.out_sec) {
      timing.push(delta('出点', a.out_sec, b.out_sec) +
        (b.out_sec < a.out_sec ? '，缩短 ' + alignmentTime(a.out_sec - b.out_sec) + ' 秒' : ''));
    }
    if ('start_sec' in a && 'start_sec' in b && a.start_sec !== b.start_sec) {
      timing.push(delta('锚点位置', a.start_sec, b.start_sec));
    }
    if (kind === 'video') {
      if ('media_type' in a && 'media_type' in b && a.media_type !== b.media_type) {
        timing.push('素材类型 ' + (b.media_type === 'image' ? '视频 → 图像' : '图像 → 视频'));
        if (a.speed !== b.speed) timing.push('速度 ' + a.speed + '× → ' + b.speed + '×');
        if (a.muted !== b.muted) timing.push(b.muted ? '原声将静音' : '将开启原声');
      }
      const left = before.clips[i], right = after.clips[i];
      if (left.start_sec !== right.start_sec) timing.push(delta('镜头开始', left.start_sec, right.start_sec));
      if (left.transition_sec !== right.transition_sec) timing.push(delta('转场时长', left.transition_sec, right.transition_sec));
    }
    if (kind === 'bgm' && a.source_duration_sec && b.source_duration_sec && a.source_duration_sec !== b.source_duration_sec) {
      timing.push(delta('配乐素材时长', a.source_duration_sec, b.source_duration_sec));
    }
    if (timing.length) risky = true;
    const label = trackLabel(kind, i) + ' · ' + (a.title || (a.node_id && lookup(a.node_id)?.title) || '未命名');
    if (details.length || timing.length) changes.push({ label, details: [...details, ...timing] });
  }
  spec.video_clips.forEach((c, i) => compare(c, next.video_clips[i], 'video', i));
  spec.voice_clips.forEach((c, i) => compare(c, next.voice_clips[i], 'voice', i));
  spec.sfx_clips.forEach((c, i) => compare(c, next.sfx_clips[i], 'sfx', i));
  if (spec.bgm && next.bgm) compare(spec.bgm, next.bgm, 'bgm', 0);
  spec.subtitle?.cues.forEach((cue, i) => {
    const moved = next.subtitle?.cues[i];
    if (!moved || moved.start_sec === cue.start_sec) return;
    risky = true;
    changes.push({ label: 'T1 字幕 ' + (i + 1) + ' · ' + cue.text.slice(0, 32),
      details: [delta('锚点位置', cue.start_sec, moved.start_sec), delta('结束', cue.end_sec, moved.end_sec)] });
  });
  const duration = before.total_duration_sec !== after.total_duration_sec
    ? delta('工程总长', before.total_duration_sec, after.total_duration_sec) : null;
  const overrun = duration ? audioOverruns(next, after.total_duration_sec).map(row => row.message) : [];
  if (duration && next.subtitle?.enabled) {
    next.subtitle.cues.forEach((cue, i) => {
      if (cue.end_sec > after.total_duration_sec) overrun.push('字幕 ' + (i + 1) + ' 超出对齐后的工程时长，请检查结束位置');
    });
  }
  return {
    next, changes, retained, blocked, duration, overrun, count: refreshed.size,
    needsReview: risky || !!duration || retained.length > 0 || blocked.length > 0,
    sourceKey: JSON.stringify([...sources]), updatedSources,
  };
}
