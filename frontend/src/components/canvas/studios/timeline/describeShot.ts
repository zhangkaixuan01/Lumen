import { audioClipDuration, formatTimecode } from './timelineMath';
import type { Spec, TimelineLayout, TimelineSelection } from './types';

export function describeShot(sel: TimelineSelection, spec: Spec, layout: TimelineLayout) {
  if (!sel) return '';
  const range = (start: number, end: number) => `${formatTimecode(start)}–${formatTimecode(end)}`;
  if (sel.kind === 'bgm') return spec.bgm ? `A3 配乐 · ${range(0, layout.total_duration_sec)}` : '';
  if (sel.kind === 'cue') {
    const cues = spec.subtitle?.cues ?? [];
    const i = cues.findIndex(c => c.id === sel.id);
    return i < 0 ? '' : `字幕 ${i + 1} · ${range(cues[i].start_sec, cues[i].end_sec)}`;
  }
  if (sel.kind === 'video') {
    const i = spec.video_clips.findIndex(c => c.clip_id === sel.id);
    const clip = layout.by_id[sel.id];
    return i < 0 || !clip ? '' : `V1 镜头 ${i + 1} · ${range(clip.start_sec, clip.end_sec)}`;
  }
  const voice = sel.kind === 'voice';
  const clips = voice ? spec.voice_clips : spec.sfx_clips;
  const i = clips.findIndex(c => c.clip_id === sel.id);
  const clip = clips[i];
  return !clip ? '' : `${voice ? 'A1 配音' : 'A2 音效'} ${i + 1} · ${range(clip.start_sec, clip.start_sec + audioClipDuration(clip))}`;
}
