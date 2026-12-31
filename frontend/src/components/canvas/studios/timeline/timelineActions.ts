/**
 * Pure spec edit operations used by the studio UI (each returns a new spec; caller commits).
 */
import { bareSfxId, type SfxCatalogItem } from '@/api/timeline';
import {
  audioClipDuration,
  autoAnchorAt,
  clamp,
  collectAllIds,
  computeTimelineLayout,
  genId,
  pickSfxLane,
  round3,
  splitVideoClip,
} from './timelineMath';
import {
  TIMELINE_LIMITS,
  type TimelineLayout,
  type TimelineMediaInfo,
  type TimelineSelection,
  type TimelineSfxClip,
  type TimelineSpec,
  type TimelineTransitionType,
  type TimelineVideoClip,
} from './types';

export type ActionResult =
  | { spec: TimelineSpec; select?: TimelineSelection; message?: string; confirmation?: string; pauseAt?: number }
  | { error: string };

export function splitAtPlayhead(spec: TimelineSpec, clipId: string, at: number): ActionResult {
  const rightId = genId('v', collectAllIds(spec));
  const result = splitVideoClip(spec, clipId, at, rightId);
  if ('error' in result) return result;
  const next = computeTimelineLayout(result.spec);
  const shifted = round3(next.by_id[rightId].start_sec - at);
  const message = shifted >= 0.002
    ? `入场转场缩短 ${shifted} 秒，后段从 ${next.by_id[rightId].start_sec} 秒开始。可在右侧定位到镜头起点`
    : result.warnings[0];
  return {
    spec: result.spec,
    select: { kind: 'video', id: rightId },
    message,
    pauseAt: at,
  };
}

// Estimated durations are useful for positioning a new clip, but must not
// become a persisted file bound that prevents a later metadata correction.
function sourceDuration(info: TimelineMediaInfo) {
  const d = info.durationSec;
  return !info.estimatedDuration && d != null && Number.isFinite(d) && d > 0 ? round3(d) : null;
}

export function addVideoClip(
  spec: TimelineSpec,
  info: TimelineMediaInfo,
  insertIndex?: number,
): ActionResult {
  if (spec.video_clips.length >= TIMELINE_LIMITS.MAX_VIDEO_CLIPS) {
    return { error: `视频片段最多 ${TIMELINE_LIMITS.MAX_VIDEO_CLIPS} 段` };
  }
  const dur = info.durationSec && info.durationSec > 0 ? info.durationSec : 5;
  const id = genId('v', collectAllIds(spec));
  const clip: TimelineVideoClip = {
    clip_id: id,
    node_id: info.nodeId,
    source_version: info.activeVersion,
    source_duration_sec: sourceDuration(info),
    title: info.title || `镜头 ${spec.video_clips.length + 1}`,
    in_sec: 0,
    out_sec: round3(dur),
    speed: 1,
    hold_sec: 0,
    volume_db: 0,
    muted: false,
    transition_in: { type: 'none', duration_sec: 0 },
  };
  const list = [...spec.video_clips];
  const idx = insertIndex === undefined ? list.length : clamp(insertIndex, 0, list.length);
  list.splice(idx, 0, clip);
  return { spec: { ...spec, video_clips: list }, select: { kind: 'video', id } };
}

export function addVoiceAt(
  spec: TimelineSpec,
  layout: TimelineLayout,
  info: TimelineMediaInfo,
  at: number,
): ActionResult {
  if (spec.voice_clips.length >= TIMELINE_LIMITS.MAX_VOICE_CLIPS) {
    return { error: `配音片段最多 ${TIMELINE_LIMITS.MAX_VOICE_CLIPS} 段` };
  }
  const dur = info.durationSec && info.durationSec > 0 ? info.durationSec : 3;
  const start = round3(Math.max(0, at));
  const id = genId('vo', collectAllIds(spec));
  return {
    spec: {
      ...spec,
      voice_clips: [
        ...spec.voice_clips,
        {
          clip_id: id,
          node_id: info.nodeId,
          source_version: info.activeVersion,
          source_duration_sec: sourceDuration(info),
          title: info.title || '配音',
          start_sec: start,
          ...autoAnchorAt(layout, start),
          in_sec: 0,
          out_sec: round3(dur),
          volume_db: 0,
          fade_in_sec: 0.03,
          fade_out_sec: 0.08,
          muted: false,
        },
      ],
    },
    select: { kind: 'voice', id },
  };
}

export function addSfxAt(
  spec: TimelineSpec,
  layout: TimelineLayout,
  source: { builtin: SfxCatalogItem } | { node: TimelineMediaInfo },
  at: number,
  lane?: number,
): ActionResult {
  if (spec.sfx_clips.length >= TIMELINE_LIMITS.MAX_SFX_CLIPS) {
    return { error: `音效最多 ${TIMELINE_LIMITS.MAX_SFX_CLIPS} 条` };
  }
  const start = round3(Math.max(0, at));
  const id = genId('sfx', collectAllIds(spec));
  let clip: TimelineSfxClip;
  if ('builtin' in source) {
    const it = source.builtin;
    const dur = it.duration_sec > 0 ? it.duration_sec : 1;
    clip = {
      clip_id: id,
      source_type: 'builtin_sfx',
      sfx_id: `sfx://${bareSfxId(it.uri || it.sfx_id)}`,
      node_id: null,
      source_version: null,
      source_duration_sec: round3(dur),
      title: it.title,
      lane: 0,
      start_sec: start,
      ...autoAnchorAt(layout, start),
      in_sec: 0,
      out_sec: round3(dur),
      volume_db: -6,
      fade_in_sec: 0.01,
      fade_out_sec: Math.min(0.12, round3(dur / 4)),
      muted: false,
    };
  } else {
    const info = source.node;
    const dur = info.durationSec && info.durationSec > 0 ? info.durationSec : 1.5;
    clip = {
      clip_id: id,
      source_type: 'canvas_node',
      sfx_id: null,
      node_id: info.nodeId,
      source_version: info.activeVersion,
      source_duration_sec: sourceDuration(info),
      title: info.title || '音效',
      lane: 0,
      start_sec: start,
      ...autoAnchorAt(layout, start),
      in_sec: 0,
      out_sec: round3(dur),
      volume_db: -6,
      fade_in_sec: 0.01,
      fade_out_sec: 0.1,
      muted: false,
    };
  }
  clip.lane =
    lane !== undefined
      ? clamp(lane, 0, TIMELINE_LIMITS.SFX_LANES - 1)
      : pickSfxLane(spec, start, start + audioClipDuration(clip));
  return { spec: { ...spec, sfx_clips: [...spec.sfx_clips, clip] }, select: { kind: 'sfx', id } };
}

export function setBgmFromNode(spec: TimelineSpec, info: TimelineMediaInfo): ActionResult {
  const hasVoice = spec.voice_clips.length > 0;
  return {
    spec: {
      ...spec,
      bgm: {
        source_type: 'canvas_node',
        node_id: info.nodeId,
        sfx_id: null,
        source_version: info.activeVersion,
        source_duration_sec: sourceDuration(info),
        title: info.title || '配乐',
        in_sec: 0,
        volume_db: spec.bgm?.volume_db ?? (hasVoice ? -16 : -12),
        ducking: spec.bgm?.ducking ?? hasVoice,
        loop: spec.bgm?.loop ?? true,
        fade_in_sec: spec.bgm?.fade_in_sec ?? 0.5,
        fade_out_sec: spec.bgm?.fade_out_sec ?? 1.2,
        muted: false,
      },
    },
    select: { kind: 'bgm' },
  };
}

export function setBgmFromBuiltin(spec: TimelineSpec, item: SfxCatalogItem): ActionResult {
  return {
    spec: {
      ...spec,
      bgm: {
        source_type: 'builtin_sfx',
        node_id: null,
        sfx_id: `sfx://${bareSfxId(item.uri || item.sfx_id)}`,
        source_version: null,
        source_duration_sec: item.duration_sec > 0 ? round3(item.duration_sec) : null,
        title: item.title,
        in_sec: 0,
        volume_db: spec.bgm?.volume_db ?? -18,
        ducking: spec.bgm?.ducking ?? spec.voice_clips.length > 0,
        loop: true,
        fade_in_sec: 0.5,
        fade_out_sec: 1.2,
        muted: false,
      },
    },
    select: { kind: 'bgm' },
  };
}

export function addCueAt(
  spec: TimelineSpec,
  layout: TimelineLayout,
  at: number,
  text: string,
  durationSec = 2.5,
): ActionResult {
  const cues = spec.subtitle?.cues ?? [];
  if (cues.length >= TIMELINE_LIMITS.MAX_SUB_CUES) {
    return { error: `字幕最多 ${TIMELINE_LIMITS.MAX_SUB_CUES} 条` };
  }
  if (Array.from(text).length > 500) return { error: '每条字幕最多 500 字，请分段后再输入' };
  const start = round3(Math.max(0, at));
  const end = round3(Math.min(Math.max(start + 0.5, layout.total_duration_sec || start + durationSec), start + durationSec));
  const id = genId('sub', collectAllIds(spec));
  const cue = { id, start_sec: start, end_sec: end, text: text || '新字幕', ...autoAnchorAt(layout, start) };
  return {
    spec: {
      ...spec,
      subtitle: {
        enabled: spec.subtitle?.enabled ?? true,
        source_node_id: spec.subtitle?.source_node_id ?? null,
        style_preset: spec.subtitle?.style_preset ?? 'cinema_clean',
        cues: [...cues, cue].sort((a, b) => a.start_sec - b.start_sec),
      },
    },
    select: { kind: 'cue', id },
  };
}

export function removeSelected(spec: TimelineSpec, sel: TimelineSelection): ActionResult {
  if (!sel) return { error: '未选中任何片段' };
  switch (sel.kind) {
    case 'video':
      if (spec.video_clips.length <= 1) return { error: '时间轴至少保留 1 个视频镜头' };
      return { spec: { ...spec, video_clips: spec.video_clips.filter((c) => c.clip_id !== sel.id) }, select: null };
    case 'voice':
      return { spec: { ...spec, voice_clips: spec.voice_clips.filter((c) => c.clip_id !== sel.id) }, select: null };
    case 'sfx':
      return { spec: { ...spec, sfx_clips: spec.sfx_clips.filter((c) => c.clip_id !== sel.id) }, select: null };
    case 'cue':
      return spec.subtitle
        ? { spec: { ...spec, subtitle: { ...spec.subtitle, cues: spec.subtitle.cues.filter((c) => c.id !== sel.id) } }, select: null }
        : { error: '字幕不存在' };
    case 'bgm':
      return { spec: { ...spec, bgm: null }, select: null };
    default:
      return { error: '无法删除' };
  }
}

export function toggleMuteSelected(spec: TimelineSpec, sel: TimelineSelection): ActionResult {
  if (!sel) return { error: '未选中任何片段' };
  switch (sel.kind) {
    case 'video':
      return { spec: { ...spec, video_clips: spec.video_clips.map((c) => (c.clip_id === sel.id ? { ...c, muted: !c.muted } : c)) } };
    case 'voice':
      return { spec: { ...spec, voice_clips: spec.voice_clips.map((c) => (c.clip_id === sel.id ? { ...c, muted: !c.muted } : c)) } };
    case 'sfx':
      return { spec: { ...spec, sfx_clips: spec.sfx_clips.map((c) => (c.clip_id === sel.id ? { ...c, muted: !c.muted } : c)) } };
    case 'bgm':
      return spec.bgm ? { spec: { ...spec, bgm: { ...spec.bgm, muted: !spec.bgm.muted } } } : { error: '无配乐' };
    default:
      return { error: '字幕不支持静音' };
  }
}

export function reorderVideo(spec: TimelineSpec, fromIdx: number, toIdx: number): TimelineSpec {
  if (fromIdx === toIdx || fromIdx < 0 || fromIdx >= spec.video_clips.length) return spec;
  const list = [...spec.video_clips];
  const [moved] = list.splice(fromIdx, 1);
  list.splice(clamp(toIdx, 0, list.length), 0, moved);
  return { ...spec, video_clips: list };
}

export function setTransition(
  spec: TimelineSpec,
  clipId: string,
  type: TimelineTransitionType,
  durationSec?: number,
): TimelineSpec {
  return {
    ...spec,
    video_clips: spec.video_clips.map((c) =>
      c.clip_id === clipId
        ? {
            ...c,
            transition_in: {
              type,
              duration_sec:
                type === 'none'
                  ? 0
                  : durationSec ?? (c.transition_in.duration_sec > 0 ? c.transition_in.duration_sec : 0.5),
            },
          }
        : c,
    ),
  };
}

export function updateVideoClip(
  spec: TimelineSpec,
  clipId: string,
  patch: Partial<TimelineVideoClip>,
): TimelineSpec {
  return { ...spec, video_clips: spec.video_clips.map((c) => (c.clip_id === clipId ? { ...c, ...patch } : c)) };
}

export function updateAudioClip(
  spec: TimelineSpec,
  kind: 'voice' | 'sfx',
  clipId: string,
  patch: Record<string, unknown>,
): TimelineSpec {
  if (kind === 'voice') {
    return { ...spec, voice_clips: spec.voice_clips.map((c) => (c.clip_id === clipId ? { ...c, ...patch } : c)) };
  }
  return { ...spec, sfx_clips: spec.sfx_clips.map((c) => (c.clip_id === clipId ? { ...c, ...patch } : c)) };
}

export function updateCue(
  spec: TimelineSpec,
  cueId: string,
  patch: Partial<{ start_sec: number; end_sec: number; text: string; anchor_clip_id: string | null; anchor_offset_sec: number }>,
): TimelineSpec {
  if (!spec.subtitle) return spec;
  return {
    ...spec,
    subtitle: {
      ...spec.subtitle,
      cues: spec.subtitle.cues
        .map((c) => (c.id === cueId ? { ...c, ...patch } : c))
        .sort((a, b) => a.start_sec - b.start_sec),
    },
  };
}

/** Move an anchored/absolute item to a new absolute start, keeping/re-deriving its anchor. */
export function moveItemStart<T extends { start_sec: number; anchor_clip_id: string | null; anchor_offset_sec: number }>(
  item: T,
  layout: TimelineLayout,
  newStart: number,
): T {
  const start = round3(Math.max(0, newStart));
  if (!item.anchor_clip_id) return { ...item, start_sec: start };
  return { ...item, start_sec: start, ...autoAnchorAt(layout, start) };
}

export function removeOfflineItems(spec: TimelineSpec, offlineKeys: Set<string>): TimelineSpec {
  const video = spec.video_clips.filter((c) => !offlineKeys.has(c.clip_id));
  return {
    ...spec,
    video_clips: video.length > 0 ? video : spec.video_clips,
    voice_clips: spec.voice_clips.filter((c) => !offlineKeys.has(c.clip_id)),
    sfx_clips: spec.sfx_clips.filter((c) => c.source_type !== 'canvas_node' || !offlineKeys.has(c.clip_id)),
    bgm: spec.bgm?.source_type === 'canvas_node' && offlineKeys.has('bgm') ? null : spec.bgm,
  };
}
