import type { ActionResult } from './timelineActions';
import { audioClipDuration, computeTimelineLayout, extendShot, resolveTimelineAnchors, round3 } from './timelineMath';
import { TIMELINE_LIMITS, type TimelineSpec, type TimelineVoiceClip } from './types';

type Span = { start: number; end: number };

/** Keep in sync with services/timeline_audio.py. Merge overlaps before applying ramps. */
export function voiceSpans(voices: TimelineVoiceClip[], total: number): Span[] {
  const spans: Span[] = [];
  for (const v of [...voices].sort((a, b) => a.start_sec - b.start_sec)) {
    const start = Math.max(0, v.start_sec);
    const end = Math.min(total, v.start_sec + audioClipDuration(v));
    if (v.muted || end <= start) continue;
    const prev = spans[spans.length - 1];
    if (prev && start <= prev.end + 1e-6) prev.end = Math.max(prev.end, end);
    else spans.push({ start, end });
  }
  return spans;
}

export function nativeDuckGain(spans: Span[], t: number): number {
  for (const { start, end } of spans) {
    if (t < start) break;
    if (t < end) return 1 - 0.7 * Math.min(1, (t - start) / 0.04, (end - t) / 0.08);
  }
  return 1;
}

export function audioOverruns(spec: TimelineSpec, total: number) {
  const tracks = [['配音', spec.voice_clips], ['音效', spec.sfx_clips]] as const;
  return tracks.flatMap(([role, clips]) => clips.flatMap(c => {
    const end = round3(c.start_sec + audioClipDuration(c));
    if (c.muted || end <= total) return [];
    const lost = round3(end - Math.max(c.start_sec, total));
    return [{ id: c.clip_id, end, message: `${role}「${c.title || c.clip_id}」有 ${lost} 秒无法导出` }];
  }));
}

/** Growing the last shot can increase an incoming dissolve. Resolve the new overlap and anchored audio too. */
export function extendLastToFitAudio(spec: TimelineSpec): ActionResult {
  const index = spec.video_clips.length - 1;
  if (index < 0) return { error: '请先添加一个画面' };
  const original = spec.video_clips[index];
  const max = extendShot(original, TIMELINE_LIMITS.MAX_TOTAL_SEC);
  const capacity = Math.max(0, Math.round(
    (max.out_sec - original.out_sec + max.hold_sec - original.hold_sec) * 1000,
  ));
  const candidate = (ms: number) => {
    const videos = [...spec.video_clips];
    videos[index] = extendShot(original, ms / 1000);
    const next = resolveTimelineAnchors({ ...spec, video_clips: videos }).spec;
    const total = computeTimelineLayout(next).total_duration_sec;
    return { spec: next, total, fits: !audioOverruns(next, total).length };
  };
  if (!candidate(capacity).fits) return { error: '末镜延长已达上限，仍无法覆盖全部音频，请调整音频或补充画面' };
  let lo = 0, hi = capacity;
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2);
    if (candidate(mid).fits) hi = mid;
    else lo = mid + 1;
  }
  const next = candidate(lo);
  if (next.total > TIMELINE_LIMITS.MAX_TOTAL_SEC) return { error: '延长后超过成片时长上限' };
  return { spec: next.spec, message: `已延长末镜 ${lo / 1000} 秒，可撤销` };
}
