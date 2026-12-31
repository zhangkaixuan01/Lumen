import { sourceVersion, type ProjectFocus } from '@/lib/timelineReferences';
import type { TimelineSpec, TimelineLayout, TimelineSelection } from './types';

export function locateProjectUse(
  spec: TimelineSpec, layout: TimelineLayout, focus: ProjectFocus,
): { selection: TimelineSelection; time: number } | null {
  if (!focus.clipId) return null;
  const { kind, clipId, index } = focus;
  if (kind === 'bgm') {
    const item = spec.bgm;
    return item?.source_type === 'canvas_node' && item.node_id === focus.nodeId &&
      sourceVersion(item.source_version) === focus.version ? { selection: { kind }, time: 0 } : null;
  }
  const clips = kind === 'video' ? spec.video_clips : kind === 'voice' ? spec.voice_clips : spec.sfx_clips;
  const item = clips[index];
  if (!item || item.clip_id !== clipId || item.node_id !== focus.nodeId ||
      sourceVersion(item.source_version) !== focus.version ||
      ('source_type' in item && item.source_type !== 'canvas_node') ||
      clips.some((c, i) => i !== index && c.clip_id === clipId)) return null;
  const time = 'start_sec' in item ? item.start_sec : layout.clips[index]?.start_sec;
  return time == null ? null : { selection: { kind, id: clipId }, time };
}
