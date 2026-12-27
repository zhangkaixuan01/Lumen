/**
 * Pure timeline math — isomorphic to backend `timeline_spec.py`:
 * layout (xfade overlap / fade_black / hold), magnetic anchors, split, normalization, snapping,
 * SRT, smart initial spec builder and source-anchor → timeline mapping.
 */
import { invalidCaption, limitCaptions, parseSrtText, type ImportWarning } from './subtitleImport';
import type { TimelineVideoMeasurement } from '@/api/timeline';
import type { LumenEdge, LumenMediaNode, LumenNode } from '@/types/canvas';
import {
  getTextNodeBody,
  isCanvasTextNodeWithContent,
  isPlayableCanvasAudioNode,
  isPlayableCanvasImageNode,
  isPlayableCanvasVideoNode,
  isSubtitleLikeTextNode,
  orderVideoNodesTopologically,
  resolveAudioRole,
  sortNodesByPosition,
} from './canvasMedia';
import {
  type ClipLayout,
  type MediaAnchors,
  type MediaRefStatus,
  TIMELINE_LIMITS,
  type TimelineAnchorMarker,
  type TimelineBgmSpec,
  type TimelineImageMotion,
  type TimelineLayout,
  type TimelineMediaInfo,
  type TimelineSfxClip,
  type TimelineSpec,
  type TimelineSubtitleCue,
  type TimelineSubtitlePreset,
  type TimelineSubtitleSpec,
  type TimelineTransitionType,
  type TimelineVideoClip,
  type TimelineVoiceClip,
  XFADE_TRANSITIONS,
} from './types';

export { parseSrtText, type ParsedCue } from './subtitleImport';

/* ------------------------------------------------------------------ */
/* Numeric helpers                                                      */
/* ------------------------------------------------------------------ */

export function clamp(v: number, lo: number, hi: number): number {
  if (!Number.isFinite(v)) return lo;
  return Math.min(hi, Math.max(lo, v));
}

export function round3(v: number): number {
  return Math.round(v * 1000) / 1000;
}

export function round2(v: number): number {
  return Math.round(v * 100) / 100;
}

function num(raw: unknown, fallback: number): number {
  const n = typeof raw === 'number' ? raw : Number(raw);
  return Number.isFinite(n) ? n : fallback;
}

function str(raw: unknown, fallback = ''): string {
  return typeof raw === 'string' ? raw : fallback;
}

function optStr(raw: unknown): string | null {
  return typeof raw === 'string' && raw ? raw : null;
}

function optNum(raw: unknown): number | null {
  const n = typeof raw === 'number' ? raw : raw == null ? NaN : Number(raw);
  return Number.isFinite(n) ? n : null;
}

export function dbToGain(db: number): number {
  return Math.pow(10, (Number.isFinite(db) ? db : 0) / 20);
}

export function isXfade(type: TimelineTransitionType): boolean {
  return XFADE_TRANSITIONS.has(type);
}

export function formatVideoMeasurement(probe: TimelineVideoMeasurement): string {
  const { width, height, duration_sec: duration } = probe;
  const size = width && height ? `${width}×${height}` : '尺寸未知';
  const time = duration && Number.isFinite(duration) ? `${duration.toFixed(2)}s` : '时长未知';
  return `${size} · ${time}`;
}

export function formatTimecode(sec: number, withCentis = true): string {
  const safe = Math.max(0, Number.isFinite(sec) ? sec : 0);
  // Derive all fields from the same rounded tick. 2.01 must not display as 2.00.
  const ticks = withCentis ? Math.round(safe * 100) : Math.floor(safe) * 100;
  const m = Math.floor(ticks / 6000);
  const s = Math.floor(ticks / 100) % 60;
  const base = `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  if (!withCentis) return base;
  const cs = ticks % 100;
  return `${base}.${String(cs).padStart(2, '0')}`;
}

export function formatSec(sec: number): string {
  return `${round2(sec).toFixed(sec >= 100 ? 1 : 2).replace(/\.?0+$/, '') || '0'}s`;
}

/* ------------------------------------------------------------------ */
/* Ids                                                                  */
/* ------------------------------------------------------------------ */

export function collectAllIds(spec: TimelineSpec): Set<string> {
  const ids = new Set<string>();
  spec.video_clips.forEach((c) => ids.add(c.clip_id));
  spec.voice_clips.forEach((c) => ids.add(c.clip_id));
  spec.sfx_clips.forEach((c) => ids.add(c.clip_id));
  spec.subtitle?.cues.forEach((c) => ids.add(c.id));
  return ids;
}

export function genId(prefix: string, taken: Set<string>): string {
  for (let i = 0; i < 200; i += 1) {
    const rnd = Math.random().toString(36).slice(2, 7);
    const id = `${prefix}_${rnd}`;
    if (!taken.has(id)) {
      taken.add(id);
      return id;
    }
  }
  const id = `${prefix}_${Date.now().toString(36)}`;
  taken.add(id);
  return id;
}

/* ------------------------------------------------------------------ */
/* Layout                                                               */
/* ------------------------------------------------------------------ */

export function clipPlayDuration(c: TimelineVideoClip): number {
  const speed = clamp(c.speed || 1, TIMELINE_LIMITS.SPEED[0], TIMELINE_LIMITS.SPEED[1]);
  return Math.max(0, (c.out_sec - c.in_sec) / speed);
}

export function clipEffectiveDuration(c: TimelineVideoClip): number {
  return Math.max(TIMELINE_LIMITS.MIN_CLIP_SEC, clipPlayDuration(c) + Math.max(0, c.hold_sec || 0));
}

// Match build_rough_cut_timeline_spec. A long narration can use the still's
// remaining span first, then the same capped tail extension as a video shot.
export function extendShot(clip: TimelineVideoClip, seconds: number): TimelineVideoClip {
  const room = clip.media_type === 'image'
    ? Math.max(0, TIMELINE_LIMITS.IMAGE_DURATION[1] - (clip.out_sec - clip.in_sec)) : 0;
  const span = Math.min(room, Math.max(0, seconds));
  return {
    ...clip,
    out_sec: round3(clip.out_sec + span),
    hold_sec: round3(clamp(clip.hold_sec + seconds - span, ...TIMELINE_LIMITS.HOLD)),
  };
}

/** Clamp a requested xfade length per §2 rule 1. */
export function clampXfadeSec(reqSec: number, prevDur: number, curDur: number): number {
  return Math.max(
    0,
    Math.min(
      Math.max(0, reqSec),
      TIMELINE_LIMITS.XFADE_MAX_SEC,
      TIMELINE_LIMITS.XFADE_MAX_RATIO * Math.min(prevDur, curDur),
    ),
  );
}

export const SFX_ID_RE = /^sfx:\/\/[a-z0-9_]{2,48}$/;

export function fadeBlackHalfSec(dur: number, prevDur = dur, reqSec = 0): number {
  const req = reqSec > 0 ? reqSec : 0.25;
  return Math.max(0, Math.min(req, 1.0, 0.2 * Math.min(prevDur, dur)));
}

export function computeTimelineLayout(spec: TimelineSpec): TimelineLayout {
  const clips: ClipLayout[] = [];
  const byId: Record<string, ClipLayout> = {};
  let prevEnd = 0;
  let prevDur = 0;
  spec.video_clips.forEach((c, idx) => {
    const d = clipEffectiveDuration(c);
    let type: TimelineTransitionType = idx === 0 ? 'none' : c.transition_in?.type ?? 'none';
    let tSec = 0;
    let start = prevEnd;
    if (idx > 0 && isXfade(type)) {
      tSec = clampXfadeSec(c.transition_in?.duration_sec ?? 0, prevDur, d);
      if (tSec < 0.04) {
        tSec = 0;
        type = 'none';
      }
      start = prevEnd - tSec;
    } else if (idx > 0 && type === 'fade_black') {
      const req = c.transition_in?.duration_sec ?? 0;
      tSec = Math.min(req > 0 ? req : 0.25, 1.0, 0.2 * Math.min(prevDur, d));
    }
    const lay: ClipLayout = {
      clip_id: c.clip_id,
      index: idx,
      start_sec: round3(start),
      end_sec: round3(start + d),
      effective_duration_sec: round3(d),
      play_duration_sec: round3(clipPlayDuration(c)),
      transition_type: type,
      transition_sec: round3(tSec),
    };
    clips.push(lay);
    byId[c.clip_id] = lay;
    prevEnd = start + d;
    prevDur = d;
  });
  return { clips, total_duration_sec: round3(prevEnd), by_id: byId };
}

/** Index of the clip that "owns" time t (latest started clip whose range contains t). */
export function findClipIndexAt(layout: TimelineLayout, t: number): number {
  const { clips } = layout;
  if (clips.length === 0) return -1;
  for (let i = clips.length - 1; i >= 0; i -= 1) {
    if (t >= clips[i].start_sec - 1e-6 && t < clips[i].end_sec) return i;
  }
  if (t >= layout.total_duration_sec) return clips.length - 1;
  return 0;
}

/** Source media time for clip at timeline t; `inHold` when in the freeze tail. */
export function sourceTimeAt(
  clip: TimelineVideoClip,
  lay: ClipLayout,
  t: number,
): { src: number; inHold: boolean } {
  const local = Math.max(0, t - lay.start_sec);
  if (local >= lay.play_duration_sec) {
    return { src: Math.max(clip.in_sec, clip.out_sec - 0.04), inHold: true };
  }
  return { src: clip.in_sec + local * (clip.speed || 1), inHold: false };
}

/* ------------------------------------------------------------------ */
/* Anchors                                                              */
/* ------------------------------------------------------------------ */

export function resolveTimelineAnchors(
  spec: TimelineSpec,
  layoutIn?: TimelineLayout,
): { spec: TimelineSpec; warnings: string[] } {
  const layout = layoutIn ?? computeTimelineLayout(spec);
  const warnings: string[] = [];
  let changed = false;

  const resolveAudio = <T extends TimelineVoiceClip | TimelineSfxClip>(c: T): T => {
    if (!c.anchor_clip_id) return c;
    const lay = layout.by_id[c.anchor_clip_id];
    if (!lay) {
      changed = true;
      warnings.push(`「${c.title || c.clip_id}」锚定的镜头已删除，已解除锚定并保留当前位置`);
      return { ...c, anchor_clip_id: null, anchor_offset_sec: 0 };
    }
    const start = round3(Math.max(0, lay.start_sec + c.anchor_offset_sec));
    if (Math.abs(start - c.start_sec) < 0.0005) return c;
    changed = true;
    return { ...c, start_sec: start };
  };

  const voice = spec.voice_clips.map(resolveAudio);
  const sfx = spec.sfx_clips.map(resolveAudio);
  let subtitle = spec.subtitle;
  if (subtitle) {
    let cuesChanged = false;
    const cues = subtitle.cues.map((cue) => {
      if (!cue.anchor_clip_id) return cue;
      const lay = layout.by_id[cue.anchor_clip_id];
      if (!lay) {
        cuesChanged = true;
        return { ...cue, anchor_clip_id: null, anchor_offset_sec: 0 };
      }
      const dur = Math.max(0.05, cue.end_sec - cue.start_sec);
      const start = round3(Math.max(0, lay.start_sec + cue.anchor_offset_sec));
      if (Math.abs(start - cue.start_sec) < 0.0005) return cue;
      cuesChanged = true;
      return { ...cue, start_sec: start, end_sec: round3(start + dur) };
    });
    if (cuesChanged) {
      changed = true;
      subtitle = { ...subtitle, cues };
    }
  }
  if (!changed) return { spec, warnings };
  return { spec: { ...spec, voice_clips: voice, sfx_clips: sfx, subtitle }, warnings };
}

/** Anchor info for an item placed at absolute `start` (auto-anchor to underlying video clip). */
export function autoAnchorAt(
  layout: TimelineLayout,
  start: number,
): { anchor_clip_id: string | null; anchor_offset_sec: number } {
  const idx = findClipIndexAt(layout, start);
  if (idx < 0) return { anchor_clip_id: null, anchor_offset_sec: 0 };
  const lay = layout.clips[idx];
  return { anchor_clip_id: lay.clip_id, anchor_offset_sec: round3(start - lay.start_sec) };
}

/* ------------------------------------------------------------------ */
/* Split                                                                */
/* ------------------------------------------------------------------ */

/** Validate on the source timebase first, then check that normalization cannot pad either half. */
export function splitProblem(clip: TimelineVideoClip, local: number): string | null {
  const play = clipPlayDuration(clip);
  if (!Number.isFinite(local) || local <= 0 || local >= play) {
    if (local >= play && clip.hold_sec > 0) {
      return clip.media_type === 'image' ? '延长段不可切分，请把播放头移到图片原停留区间内' : '定格段不可切分，请把播放头移到镜头画面内';
    }
    return '切分点不在镜头画面内';
  }
  if (clip.media_type === 'image') {
    return Math.min(local, play - local) < TIMELINE_LIMITS.IMAGE_DURATION[0] - 1e-6
      ? '每段图片至少需要 0.4 秒' : null;
  }
  const speed = clip.speed || 1;
  const point = round3(clip.in_sec + local * speed);
  const left = point - clip.in_sec, right = clip.out_sec - point;
  if (Math.min(left, right) < TIMELINE_LIMITS.MIN_SOURCE_SPAN - 1e-6) {
    return '切分点离镜头边缘太近，每段素材至少需要 0.1 秒';
  }
  if (Math.min(left / speed, right / speed + clip.hold_sec) < TIMELINE_LIMITS.MIN_CLIP_SEC - 1e-6) {
    return '切分点离镜头边缘太近，每段播放时长至少需要 0.2 秒';
  }
  return null;
}

export function splitVideoClip(
  spec: TimelineSpec,
  clipId: string,
  atSec: number,
  newClipId?: string,
): { spec: TimelineSpec; warnings: string[] } | { error: string } {
  const layout = computeTimelineLayout(spec);
  const lay = layout.by_id[clipId];
  const idx = spec.video_clips.findIndex((c) => c.clip_id === clipId);
  if (!lay || idx < 0) return { error: '找不到要切分的镜头' };
  if (spec.video_clips.length >= TIMELINE_LIMITS.MAX_VIDEO_CLIPS) {
    return { error: `视频片段最多 ${TIMELINE_LIMITS.MAX_VIDEO_CLIPS} 段` };
  }
  const clip = spec.video_clips[idx];
  const isImage = clip.media_type === 'image';
  const local = atSec - lay.start_sec;
  const problem = splitProblem(clip, local);
  if (problem) return { error: problem };
  const rightId = newClipId || genId('v', collectAllIds(spec));
  let left: TimelineVideoClip;
  let right: TimelineVideoClip;
  if (isImage) {
    left = { ...clip, in_sec: 0, out_sec: round3(local), hold_sec: 0 };
    right = {
      ...clip,
      clip_id: rightId,
      in_sec: 0,
      out_sec: round3(Math.max(TIMELINE_LIMITS.IMAGE_DURATION[0], lay.play_duration_sec - local)),
      transition_in: { type: 'none', duration_sec: 0 },
    };
  } else {
    const srcSplit = round3(clip.in_sec + local * (clip.speed || 1));
    left = { ...clip, out_sec: srcSplit, hold_sec: 0 };
    right = {
      ...clip,
      clip_id: rightId,
      in_sec: srcSplit,
      transition_in: { type: 'none', duration_sec: 0 },
    };
  }
  const videoClips = [...spec.video_clips];
  videoClips.splice(idx, 1, left, right);

  const reanchor = <T extends { anchor_clip_id: string | null; anchor_offset_sec: number; start_sec: number }>(
    it: T,
  ): T => {
    if (it.anchor_clip_id !== clipId) return it;
    if (it.anchor_offset_sec >= local - 1e-6) {
      return { ...it, anchor_clip_id: rightId, anchor_offset_sec: round3(it.anchor_offset_sec - local) };
    }
    return it;
  };

  const next: TimelineSpec = {
    ...spec,
    video_clips: videoClips,
    voice_clips: spec.voice_clips.map(reanchor),
    sfx_clips: spec.sfx_clips.map(reanchor),
    subtitle: spec.subtitle
      ? { ...spec.subtitle, cues: spec.subtitle.cues.map(reanchor) }
      : spec.subtitle,
  };
  return resolveTimelineAnchors(next);
}

/* ------------------------------------------------------------------ */
/* Normalization / coercion                                             */
/* ------------------------------------------------------------------ */

const TRANSITION_TYPES: TimelineTransitionType[] = [
  'none',
  'fade_black',
  'dissolve',
  'fadewhite',
  'wipeleft',
  'slideleft',
  'circleopen',
];

const IMAGE_MOTIONS: TimelineImageMotion[] = [
  'none',
  'ken_burns_in',
  'ken_burns_out',
  'pan_left',
  'pan_right',
  'shake',
];

const SUBTITLE_PRESETS: TimelineSubtitlePreset[] = [
  'cinema_clean',
  'classic_box',
  'bold_short',
  'bold_short_white',
  'top_caption',
];

function coerceTransitionType(raw: unknown): TimelineTransitionType {
  if (raw === 'fade') return 'fade_black';
  if (raw === 'cut') return 'none';
  return TRANSITION_TYPES.includes(raw as TimelineTransitionType)
    ? (raw as TimelineTransitionType)
    : 'none';
}

function coerceImageMotion(raw: unknown): TimelineImageMotion {
  const s = typeof raw === 'string' ? raw.trim().toLowerCase() : '';
  return IMAGE_MOTIONS.includes(s as TimelineImageMotion)
    ? (s as TimelineImageMotion)
    : 'ken_burns_in';
}

function coerceVideoMotion(raw: unknown): TimelineImageMotion {
  const s = typeof raw === 'string' ? raw.trim().toLowerCase() : '';
  return IMAGE_MOTIONS.includes(s as TimelineImageMotion)
    ? (s as TimelineImageMotion)
    : 'none';
}

function coerceClipScale(raw: unknown): number {
  if (raw === null || raw === '') return 1;
  const cleaned = typeof raw === 'string' ? raw.trim().replace(/[xX]$/, '') : raw;
  if (cleaned === '') return 1;
  return round3(
    clamp(num(cleaned, 1), TIMELINE_LIMITS.VIDEO_SCALE[0], TIMELINE_LIMITS.VIDEO_SCALE[1]),
  );
}

function coerceClipPanOffset(raw: unknown): number {
  if (raw === null || raw === '') return 0;
  if (typeof raw === 'string' && raw.trim() === '') return 0;
  return round3(
    clamp(
      num(raw, 0),
      TIMELINE_LIMITS.VIDEO_POS_OFFSET[0],
      TIMELINE_LIMITS.VIDEO_POS_OFFSET[1],
    ),
  );
}

function coerceSubtitlePreset(raw: unknown): TimelineSubtitlePreset {
  const s = str(raw);
  return SUBTITLE_PRESETS.includes(s as TimelineSubtitlePreset)
    ? (s as TimelineSubtitlePreset)
    : 'cinema_clean';
}

export function createEmptySpec(): TimelineSpec {
  return {
    schema_version: 1,
    revision: 0,
    canvas_ratio: 'auto',
    resolution: '720p',
    fps: 24,
    clip_audio_mode: 'duck',
    loudness_normalize: false,
    video_clips: [],
    voice_clips: [],
    sfx_clips: [],
    bgm: null,
    subtitle: null,
  };
}

/** Parse unknown JSON (node config) into a typed spec with defaults; null if not spec-like. */
export function coerceTimelineSpec(raw: unknown): TimelineSpec | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  if (!Array.isArray(r.video_clips)) return null;
  const base = createEmptySpec();
  const asObj = (v: unknown): Record<string, unknown> =>
    v && typeof v === 'object' ? (v as Record<string, unknown>) : {};

  const video_clips: TimelineVideoClip[] = (r.video_clips as unknown[]).map((v, i) => {
    const o = asObj(v);
    const tr = asObj(o.transition_in);
    const mediaType: 'video' | 'image' = o.media_type === 'image' ? 'image' : 'video';
    const framingPatch: Pick<TimelineVideoClip, 'scale' | 'pos_x' | 'pos_y'> = {
      ...(o.scale !== undefined || o.zoom !== undefined
        ? { scale: coerceClipScale(o.scale ?? o.zoom) }
        : {}),
      ...(o.pos_x !== undefined ? { pos_x: coerceClipPanOffset(o.pos_x) } : {}),
      ...(o.pos_y !== undefined ? { pos_y: coerceClipPanOffset(o.pos_y) } : {}),
    };
    if (mediaType === 'image') {
      const rawIn = Math.max(0, num(o.in_sec, 0));
      const rawOut = num(o.out_sec, TIMELINE_LIMITS.IMAGE_DEFAULT_SEC);
      const rawDur = rawOut > rawIn ? rawOut - rawIn : rawOut;
      const outSec = clamp(
        rawDur > 0 ? rawDur : TIMELINE_LIMITS.IMAGE_DEFAULT_SEC,
        TIMELINE_LIMITS.IMAGE_DURATION[0],
        TIMELINE_LIMITS.IMAGE_DURATION[1],
      );
      return {
        clip_id: str(o.clip_id) || `v_${i + 1}`,
        node_id: str(o.node_id),
        media_type: 'image',
        motion: coerceImageMotion(o.motion),
        ...framingPatch,
        source_version: optNum(o.source_version),
        source_duration_sec: null,
        title: str(o.title),
        in_sec: 0,
        out_sec: round3(outSec),
        speed: 1,
        hold_sec: num(o.hold_sec, 0),
        volume_db: num(o.volume_db, 0),
        muted: true,
        transition_in: { type: coerceTransitionType(tr.type), duration_sec: num(tr.duration_sec, 0) },
      };
    }
    const inSec = num(o.in_sec, 0);
    return {
      clip_id: str(o.clip_id) || `v_${i + 1}`,
      node_id: str(o.node_id),
      media_type: 'video',
      ...(o.motion !== undefined ? { motion: coerceVideoMotion(o.motion) } : {}),
      ...framingPatch,
      source_version: optNum(o.source_version),
      source_duration_sec: optNum(o.source_duration_sec),
      title: str(o.title),
      in_sec: inSec,
      out_sec: num(o.out_sec, inSec + 5),
      speed: num(o.speed, 1),
      hold_sec: num(o.hold_sec, 0),
      volume_db: num(o.volume_db, 0),
      muted: Boolean(o.muted),
      transition_in: { type: coerceTransitionType(tr.type), duration_sec: num(tr.duration_sec, 0) },
    };
  });
  const coerceAudioBase = (o: Record<string, unknown>, i: number, prefix: string) => {
    const inSec = num(o.in_sec, 0);
    return {
      clip_id: str(o.clip_id) || `${prefix}_${i + 1}`,
      source_version: optNum(o.source_version),
      source_duration_sec: optNum(o.source_duration_sec),
      title: str(o.title),
      start_sec: num(o.start_sec, 0),
      anchor_clip_id: optStr(o.anchor_clip_id),
      anchor_offset_sec: num(o.anchor_offset_sec, 0),
      in_sec: inSec,
      out_sec: num(o.out_sec, inSec + 1),
      fade_in_sec: num(o.fade_in_sec, 0),
      fade_out_sec: num(o.fade_out_sec, 0),
      muted: Boolean(o.muted),
    };
  };
  const voice_clips: TimelineVoiceClip[] = (Array.isArray(r.voice_clips) ? r.voice_clips : []).map(
    (v, i) => {
      const o = asObj(v);
      return { ...coerceAudioBase(o, i, 'vo'), node_id: str(o.node_id), volume_db: num(o.volume_db, 0) };
    },
  );
  const sfx_clips: TimelineSfxClip[] = (Array.isArray(r.sfx_clips) ? r.sfx_clips : []).map((v, i) => {
    const o = asObj(v);
    return {
      ...coerceAudioBase(o, i, 'sfx'),
      source_type: o.source_type === 'canvas_node' ? 'canvas_node' : 'builtin_sfx',
      sfx_id: optStr(o.sfx_id),
      node_id: optStr(o.node_id),
      lane: Math.round(num(o.lane, 0)),
      volume_db: num(o.volume_db, -6),
    };
  });
  let bgm: TimelineBgmSpec | null = null;
  if (r.bgm && typeof r.bgm === 'object') {
    const o = asObj(r.bgm);
    bgm = {
      source_type: o.source_type === 'builtin_sfx' ? 'builtin_sfx' : 'canvas_node',
      node_id: optStr(o.node_id),
      sfx_id: optStr(o.sfx_id),
      source_version: optNum(o.source_version),
      source_duration_sec: optNum(o.source_duration_sec),
      title: str(o.title),
      in_sec: num(o.in_sec, 0),
      volume_db: num(o.volume_db, -14),
      ducking: o.ducking === undefined ? true : Boolean(o.ducking),
      loop: o.loop === undefined ? true : Boolean(o.loop),
      fade_in_sec: num(o.fade_in_sec, 0.5),
      fade_out_sec: num(o.fade_out_sec, 1.2),
      muted: Boolean(o.muted),
    };
  }
  let subtitle: TimelineSubtitleSpec | null = null;
  if (r.subtitle && typeof r.subtitle === 'object') {
    const o = asObj(r.subtitle);
    subtitle = {
      enabled: o.enabled === undefined ? true : Boolean(o.enabled),
      source_node_id: optStr(o.source_node_id),
      style_preset: coerceSubtitlePreset(o.style_preset),
      cues: (Array.isArray(o.cues) ? o.cues : []).map((c, i) => {
        const co = asObj(c);
        const s = num(co.start_sec, 0);
        return {
          id: str(co.id) || `sub_${i + 1}`,
          start_sec: s,
          end_sec: num(co.end_sec, s + 2),
          text: str(co.text),
          anchor_clip_id: optStr(co.anchor_clip_id),
          anchor_offset_sec: num(co.anchor_offset_sec, 0),
        };
      }),
    };
  }
  const res = str(r.resolution);
  const mode = str(r.clip_audio_mode);
  return {
    ...base,
    revision: Math.max(0, Math.round(num(r.revision, 0))),
    canvas_ratio: str(r.canvas_ratio) || 'auto',
    resolution: res === '1080p' ? '1080p' : '720p',
    fps: num(r.fps, 24),
    clip_audio_mode: mode === 'keep' || mode === 'mute' ? mode : 'duck',
    loudness_normalize: Boolean(r.loudness_normalize),
    video_clips,
    voice_clips,
    sfx_clips,
    bgm,
    subtitle,
  };
}

/** Client-side normalization mirroring backend clamps (soft — never throws). */
export function normalizeSpecClient(spec: TimelineSpec): TimelineSpec {
  const L = TIMELINE_LIMITS;
  const fadeC = (v: number) => clamp(v, L.FADE[0], L.FADE[1]);
  const volC = (v: number) => clamp(v, L.VOLUME_DB[0], L.VOLUME_DB[1]);
  const video_clips = spec.video_clips.slice(0, L.MAX_VIDEO_CLIPS).map((c, idx) => {
    const trType = idx === 0 ? 'none' : c.transition_in.type;
    const normFraming: Pick<TimelineVideoClip, 'scale' | 'pos_x' | 'pos_y'> = {
      ...(c.scale !== undefined
        ? { scale: round3(clamp(num(c.scale, 1), L.VIDEO_SCALE[0], L.VIDEO_SCALE[1])) }
        : {}),
      ...(c.pos_x !== undefined
        ? { pos_x: round3(clamp(num(c.pos_x, 0), L.VIDEO_POS_OFFSET[0], L.VIDEO_POS_OFFSET[1])) }
        : {}),
      ...(c.pos_y !== undefined
        ? { pos_y: round3(clamp(num(c.pos_y, 0), L.VIDEO_POS_OFFSET[0], L.VIDEO_POS_OFFSET[1])) }
        : {}),
    };
    if (c.media_type === 'image') {
      const rawIn = Math.max(0, Number.isFinite(c.in_sec) ? c.in_sec : 0);
      const rawOut = Number.isFinite(c.out_sec) ? c.out_sec : L.IMAGE_DEFAULT_SEC;
      const span = rawOut > rawIn ? rawOut - rawIn : rawOut;
      const outSec = clamp(
        span > 0 ? span : L.IMAGE_DEFAULT_SEC,
        L.IMAGE_DURATION[0],
        L.IMAGE_DURATION[1],
      );
      return {
        ...c,
        ...normFraming,
        media_type: 'image' as const,
        motion: coerceImageMotion(c.motion),
        source_duration_sec: null,
        in_sec: 0,
        out_sec: round3(outSec),
        speed: 1,
        hold_sec: round3(clamp(num(c.hold_sec, 0), ...L.HOLD)),
        volume_db: round2(volC(c.volume_db)),
        muted: true,
        transition_in: {
          type: trType,
          duration_sec: trType === 'none' ? 0 : round3(clamp(c.transition_in.duration_sec, 0, L.XFADE_MAX_SEC)),
        },
      };
    }
    const srcDur = c.source_duration_sec && c.source_duration_sec > 0 ? c.source_duration_sec : null;
    let inSec = Math.max(0, c.in_sec);
    let outSec = srcDur ? Math.min(c.out_sec, srcDur) : c.out_sec;
    if (outSec < inSec + L.MIN_SOURCE_SPAN) {
      if (srcDur && inSec + L.MIN_SOURCE_SPAN > srcDur) inSec = Math.max(0, srcDur - L.MIN_SOURCE_SPAN);
      outSec = inSec + L.MIN_SOURCE_SPAN;
    }
    return {
      ...c,
      ...normFraming,
      ...(c.motion !== undefined ? { motion: coerceVideoMotion(c.motion) } : {}),
      in_sec: round3(inSec),
      out_sec: round3(outSec),
      speed: round3(clamp(c.speed, L.SPEED[0], L.SPEED[1])),
      hold_sec: round3(clamp(c.hold_sec, L.HOLD[0], L.HOLD[1])),
      volume_db: round2(volC(c.volume_db)),
      transition_in: {
        type: trType,
        duration_sec: trType === 'none' ? 0 : round3(clamp(c.transition_in.duration_sec, 0, L.XFADE_MAX_SEC)),
      },
    };
  });
  const normAudio = <T extends TimelineVoiceClip | TimelineSfxClip>(c: T): T => {
    const srcDur = c.source_duration_sec && c.source_duration_sec > 0 ? c.source_duration_sec : null;
    const inSec = Math.max(0, c.in_sec);
    let outSec = srcDur ? Math.min(c.out_sec, srcDur) : c.out_sec;
    if (outSec < inSec + L.MIN_SOURCE_SPAN) outSec = inSec + L.MIN_SOURCE_SPAN;
    return {
      ...c,
      start_sec: round3(Math.max(0, c.start_sec)),
      anchor_offset_sec: round3(c.anchor_offset_sec),
      in_sec: round3(inSec),
      out_sec: round3(outSec),
      volume_db: round2(volC(c.volume_db)),
      fade_in_sec: round3(fadeC(c.fade_in_sec)),
      fade_out_sec: round3(fadeC(c.fade_out_sec)),
    };
  };
  const fps = (L.FPS_ALLOWED as readonly number[]).includes(spec.fps) ? spec.fps : 24;
  return {
    ...spec,
    schema_version: 1,
    fps,
    video_clips,
    voice_clips: spec.voice_clips.slice(0, L.MAX_VOICE_CLIPS).map(normAudio),
    sfx_clips: spec.sfx_clips.slice(0, L.MAX_SFX_CLIPS).map((c) => ({
      ...normAudio(c),
      lane: clamp(Math.round(c.lane), 0, L.SFX_LANES - 1),
    })),
    bgm: spec.bgm
      ? (() => {
          const bgmDur =
            spec.bgm.source_duration_sec && spec.bgm.source_duration_sec > 0
              ? spec.bgm.source_duration_sec
              : null;
          let bgmIn = Math.max(0, spec.bgm.in_sec);
          if (bgmDur !== null && bgmIn >= bgmDur - L.MIN_SOURCE_SPAN) {
            bgmIn = 0;
          }
          return {
            ...spec.bgm,
            in_sec: round3(bgmIn),
            volume_db: round2(volC(spec.bgm.volume_db)),
            fade_in_sec: round3(fadeC(spec.bgm.fade_in_sec)),
            fade_out_sec: round3(fadeC(spec.bgm.fade_out_sec)),
          };
        })()
      : null,
    subtitle: spec.subtitle
      ? {
          ...spec.subtitle,
          style_preset: coerceSubtitlePreset(spec.subtitle.style_preset),
          cues: spec.subtitle.cues.slice(0, L.MAX_SUB_CUES).map((cue) => {
            const s = round3(Math.max(0, cue.start_sec));
            return {
              ...cue,
              start_sec: s,
              end_sec: round3(Math.max(s + 0.05, cue.end_sec)),
              text: Array.from(cue.text).slice(0, 500).join(''),
              anchor_offset_sec: round3(cue.anchor_offset_sec),
            };
          }),
        }
      : null,
  };
}

/** Human readable validation issues that would make the backend reject the spec. */
export function validateSpecForRender(spec: TimelineSpec, layout: TimelineLayout): string[] {
  const issues: string[] = [];
  if (spec.subtitle?.enabled && spec.subtitle.cues.some(c => invalidCaption(c.text))) {
    issues.push('字幕正文含残留时间码，请修正后再导出');
  }
  if (spec.video_clips.length === 0) issues.push('时间轴上至少需要 1 个视频镜头');
  if (layout.total_duration_sec > TIMELINE_LIMITS.MAX_TOTAL_SEC) {
    issues.push(`成片总时长不能超过 ${TIMELINE_LIMITS.MAX_TOTAL_SEC / 60} 分钟`);
  }
  for (const c of spec.sfx_clips) {
    if (c.source_type === 'builtin_sfx') {
      if (!c.sfx_id || !SFX_ID_RE.test(c.sfx_id)) {
        issues.push(`音效「${c.title || c.clip_id}」的内置音效 ID 无效`);
      }
    } else if (!c.node_id) {
      issues.push(`音效「${c.title || c.clip_id}」缺少源节点引用`);
    }
  }
  if (spec.bgm) {
    if (spec.bgm.source_type === 'builtin_sfx') {
      if (!spec.bgm.sfx_id || !SFX_ID_RE.test(spec.bgm.sfx_id)) {
        issues.push('背景配乐的内置音效 ID 无效');
      }
    } else if (!spec.bgm.node_id) {
      issues.push('背景配乐缺少源节点引用');
    }
  }
  try {
    const bytes = new TextEncoder().encode(JSON.stringify(spec)).length;
    if (bytes > TIMELINE_LIMITS.MAX_SPEC_BYTES) issues.push('时间轴数据过大（超过 64KB），请精简字幕或片段');
  } catch {
    // ignore
  }
  return issues;
}

/* ------------------------------------------------------------------ */
/* Audio helpers                                                        */
/* ------------------------------------------------------------------ */

export function audioClipDuration(c: { in_sec: number; out_sec: number }): number {
  return Math.max(0, c.out_sec - c.in_sec);
}

/** Lowest free SFX lane (0..3) for [start, end); falls back to the least-busy lane. */
export function pickSfxLane(
  spec: TimelineSpec,
  start: number,
  end: number,
  excludeId?: string,
): number {
  const busy = new Array(TIMELINE_LIMITS.SFX_LANES).fill(0) as number[];
  for (const c of spec.sfx_clips) {
    if (c.clip_id === excludeId) continue;
    const cs = c.start_sec;
    const ce = c.start_sec + audioClipDuration(c);
    if (cs < end && ce > start) busy[clamp(c.lane, 0, TIMELINE_LIMITS.SFX_LANES - 1)] += 1;
  }
  const free = busy.findIndex((b) => b === 0);
  if (free >= 0) return free;
  let best = 0;
  busy.forEach((b, i) => {
    if (b < busy[best]) best = i;
  });
  return best;
}

/** Is a voice clip active (audible span) at time t? Used for preview ducking. */
export function isAnyVoiceActiveAt(spec: TimelineSpec, t: number): boolean {
  return spec.voice_clips.some(
    (c) => !c.muted && t >= c.start_sec && t < c.start_sec + audioClipDuration(c),
  );
}

/* ------------------------------------------------------------------ */
/* Snapping                                                             */
/* ------------------------------------------------------------------ */

export function collectSnapTargets(
  spec: TimelineSpec,
  layout: TimelineLayout,
  playhead: number,
  markers: TimelineAnchorMarker[],
  excludeIds: Set<string> = new Set(),
): number[] {
  const out: number[] = [0, playhead, layout.total_duration_sec];
  for (const c of layout.clips) {
    if (excludeIds.has(c.clip_id)) continue;
    out.push(c.start_sec, c.end_sec);
  }
  for (const c of spec.voice_clips) {
    if (excludeIds.has(c.clip_id)) continue;
    out.push(c.start_sec, c.start_sec + audioClipDuration(c));
  }
  for (const c of spec.sfx_clips) {
    if (excludeIds.has(c.clip_id)) continue;
    out.push(c.start_sec, c.start_sec + audioClipDuration(c));
  }
  for (const m of markers) out.push(m.t);
  return out;
}

/**
 * Four-way magnetic snap: explicit targets within `thresholdSec`, else 0.1s grid.
 * Returns the snapped time and the target hit (for guide line), if any.
 */
export function snapTime(
  t: number,
  targets: number[],
  thresholdSec: number,
  grid = 0.1,
): { t: number; target: number | null } {
  let best: number | null = null;
  let bestD = thresholdSec;
  for (const tg of targets) {
    const d = Math.abs(tg - t);
    if (d <= bestD) {
      bestD = d;
      best = tg;
    }
  }
  if (best !== null) return { t: round3(best), target: best };
  return { t: round3(Math.round(t / grid) * grid), target: null };
}

/* ------------------------------------------------------------------ */
/* SRT                                                                  */
/* ------------------------------------------------------------------ */

/** Parse SRT into cues clamped to the timeline duration (mirror of `parse_srt_to_cues`). */
export function parseSrtToCues(
  text: string,
  totalDurationSec: number,
  layout?: TimelineLayout,
  taken: Set<string> = new Set(),
  onWarning?: ImportWarning,
): TimelineSubtitleCue[] {
  const parsed = limitCaptions(parseSrtText(text), totalDurationSec, onWarning);
  return parsed.map(p => ({
    ...p, id: genId('sub', taken),
    ...(layout ? autoAnchorAt(layout, p.start_sec) : { anchor_clip_id: null, anchor_offset_sec: 0 }),
  }));
}

function srtTimecode(sec: number): string {
  const totalMs = Math.max(0, Math.round(sec * 1000));
  const h = Math.floor(totalMs / 3600000);
  const m = Math.floor((totalMs % 3600000) / 60000);
  const s = Math.floor((totalMs % 60000) / 1000);
  const ms = totalMs % 1000;
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')},${String(ms).padStart(3, '0')}`;
}

export function serializeCuesToSrt(cues: TimelineSubtitleCue[]): string {
  return [...cues]
    .sort((a, b) => a.start_sec - b.start_sec)
    .map((c, i) => `${i + 1}\n${srtTimecode(c.start_sec)} --> ${srtTimecode(c.end_sec)}\n${c.text}`)
    .join('\n\n')
    .concat(cues.length ? '\n' : '');
}

/** Plain lines (no timecodes) → one cue per clip spanning its layout range. */
export function linesToClipCues(
  text: string,
  layout: TimelineLayout,
  taken: Set<string>,
  onWarning?: ImportWarning,
): TimelineSubtitleCue[] {
  const lines = text.split(/\r?\n/).map(l => l.trim()).filter(Boolean);
  const parsed = lines.map((line, i) => {
    const lay = layout.clips[i];
    if (!lay) return { start_sec: layout.total_duration_sec, end_sec: layout.total_duration_sec, text: line };
    const start = round3(lay.start_sec + (i > 0 ? lay.transition_sec : 0) + 0.1);
    return { start_sec: start, end_sec: round3(Math.max(start + 0.05, lay.end_sec - 0.1)), text: line };
  });
  return limitCaptions(parsed, layout.total_duration_sec, onWarning).map((c, i) => ({
    ...c, id: genId('sub', taken), anchor_clip_id: layout.clips[i].clip_id,
    anchor_offset_sec: round3(c.start_sec - layout.clips[i].start_sec),
  }));
}

export function cuesFromTextNodeBody(
  body: string,
  layout: TimelineLayout,
  taken: Set<string>,
  onWarning?: ImportWarning,
): TimelineSubtitleCue[] {
  if (body.includes('-->')) return parseSrtToCues(body, layout.total_duration_sec, layout, taken, onWarning);
  return linesToClipCues(body, layout, taken, onWarning);
}

export function activeCueAt(cues: TimelineSubtitleCue[], t: number): TimelineSubtitleCue | null {
  const active = cues.filter(c => t >= c.start_sec && t < c.end_sec);
  if (active.length < 2) return active[0] ?? null;
  return { ...active[0], text: active.map(c => c.text).join('\n') };
}

/* ------------------------------------------------------------------ */
/* Media reference integrity (client mirror of validate_media_refs)     */
/* ------------------------------------------------------------------ */

export function computeMediaRefStatus(
  spec: TimelineSpec,
  lookup: (nodeId: string) => TimelineMediaInfo | null,
): Record<string, MediaRefStatus> {
  const out: Record<string, MediaRefStatus> = {};
  const check = (
    key: string,
    nodeId: string | null,
    srcVersion: number | null,
    expectedModality: 'video' | 'audio',
  ) => {
    if (!nodeId) return;
    const info = lookup(nodeId);
    const modalityOk =
      expectedModality === 'video'
        ? info?.modality === 'video' || info?.modality === 'image'
        : info?.modality === expectedModality;
    if (!info || !info.url || !modalityOk) {
      out[key] = 'offline';
      return;
    }
    if (srcVersion != null && info.activeVersion != null && srcVersion !== info.activeVersion) {
      out[key] = 'updated';
      return;
    }
    out[key] = 'ok';
  };
  spec.video_clips.forEach((c) => check(c.clip_id, c.node_id, c.source_version, 'video'));
  spec.voice_clips.forEach((c) => check(c.clip_id, c.node_id, c.source_version, 'audio'));
  spec.sfx_clips.forEach((c) => {
    if (c.source_type === 'canvas_node') check(c.clip_id, c.node_id, c.source_version, 'audio');
  });
  if (spec.bgm && spec.bgm.source_type === 'canvas_node') {
    check('bgm', spec.bgm.node_id, spec.bgm.source_version, 'audio');
  }
  return out;
}

/** Refresh snapshot (source_version/duration) of items whose media was updated; clamps out_sec. */
export function realignUpdatedRefs(
  spec: TimelineSpec,
  lookup: (nodeId: string) => TimelineMediaInfo | null,
  onlyKey?: string,
): TimelineSpec {
  const refresh = <T extends { clip_id: string; node_id: string | null; source_version: number | null; source_duration_sec: number | null; in_sec: number; out_sec: number; media_type?: 'video' | 'image' }>(
    c: T,
  ): T => {
    if (onlyKey && c.clip_id !== onlyKey) return c;
    if (!c.node_id) return c;
    const info = lookup(c.node_id);
    if (!info || !info.url) return c;
    if (c.media_type === 'image' || info.modality === 'image') {
      return {
        ...c,
        source_version: info.activeVersion,
        source_duration_sec: null,
      };
    }
    const dur = info.durationSec ?? c.source_duration_sec;
    let out = c.out_sec;
    let inS = c.in_sec;
    if (dur && out > dur) out = dur;
    if (dur && inS > dur - TIMELINE_LIMITS.MIN_SOURCE_SPAN) inS = Math.max(0, dur - TIMELINE_LIMITS.MIN_SOURCE_SPAN);
    if (out < inS + TIMELINE_LIMITS.MIN_SOURCE_SPAN) out = inS + TIMELINE_LIMITS.MIN_SOURCE_SPAN;
    return {
      ...c,
      source_version: info.activeVersion,
      source_duration_sec: dur ?? null,
      in_sec: round3(inS),
      out_sec: round3(out),
    };
  };
  let bgm = spec.bgm;
  if (bgm && bgm.node_id && bgm.source_type === 'canvas_node' && (!onlyKey || onlyKey === 'bgm')) {
    const info = lookup(bgm.node_id);
    if (info?.url) {
      bgm = {
        ...bgm,
        source_version: info.activeVersion,
        source_duration_sec: info.durationSec ?? bgm.source_duration_sec ?? null,
      };
    }
  }
  return {
    ...spec,
    video_clips: spec.video_clips.map(refresh),
    voice_clips: spec.voice_clips.map(refresh),
    sfx_clips: spec.sfx_clips.map((c) => (c.source_type === 'canvas_node' ? refresh(c) : c)),
    bgm,
  };
}

/* ------------------------------------------------------------------ */
/* Source anchors → timeline markers (mirror map_source_anchors_to_timeline) */
/* ------------------------------------------------------------------ */

function peakT(p: unknown): { t: number; strength: number | null } | null {
  if (typeof p === 'number' && Number.isFinite(p)) return { t: p, strength: null };
  if (p && typeof p === 'object') {
    const o = p as Record<string, unknown>;
    const t = Number(o.t);
    if (Number.isFinite(t)) {
      const s = Number(o.strength);
      return { t, strength: Number.isFinite(s) ? s : null };
    }
  }
  return null;
}

export function mapAnchorsToTimeline(
  spec: TimelineSpec,
  layout: TimelineLayout,
  anchorsByNode: Record<string, MediaAnchors | undefined>,
): TimelineAnchorMarker[] {
  const out: TimelineAnchorMarker[] = [];
  spec.video_clips.forEach((c) => {
    const a = anchorsByNode[c.node_id];
    const lay = layout.by_id[c.clip_id];
    if (!a || !lay) return;
    const mapSrc = (srcT: number) =>
      srcT >= c.in_sec && srcT <= c.out_sec ? lay.start_sec + (srcT - c.in_sec) / (c.speed || 1) : null;
    for (const raw of a.scene_cuts_sec ?? []) {
      const p = peakT(raw);
      const t = p ? mapSrc(p.t) : null;
      if (t !== null) out.push({ t: round2(t), kind: 'scene_cut', clipId: c.clip_id, role: 'video', strength: p?.strength ?? null });
    }
    for (const raw of a.motion_peaks_sec ?? []) {
      const p = peakT(raw);
      const t = p ? mapSrc(p.t) : null;
      if (t !== null) out.push({ t: round2(t), kind: 'motion', clipId: c.clip_id, role: 'video', strength: p?.strength ?? null });
    }
  });
  spec.voice_clips.forEach((c) => {
    const a = anchorsByNode[c.node_id];
    if (!a) return;
    for (const raw of a.onset_peaks_sec ?? []) {
      const p = peakT(raw);
      if (!p || p.t < c.in_sec || p.t > c.out_sec) continue;
      out.push({ t: round2(c.start_sec + p.t - c.in_sec), kind: 'onset', clipId: c.clip_id, role: 'voice', strength: p.strength });
    }
  });
  const bgm = spec.bgm;
  if (bgm && bgm.node_id && bgm.source_type === 'canvas_node') {
    const a = anchorsByNode[bgm.node_id];
    const srcDur = Number(a?.duration_sec) || Number(bgm.source_duration_sec) || 0;
    if (a && srcDur > 0) {
      const total = layout.total_duration_sec;
      const beats = (a.beat_peaks_sec ?? []).map(peakT).filter(Boolean) as { t: number; strength: number | null }[];
      const loopLen = srcDur;
      for (let base = -bgm.in_sec; base < total; base += loopLen) {
        for (const b of beats) {
          const t = base + b.t;
          if (t < 0 || t > total) continue;
          if (base === -bgm.in_sec && b.t < bgm.in_sec) continue;
          out.push({ t: round2(t), kind: 'beat', clipId: null, role: 'bgm', strength: b.strength });
        }
        if (!bgm.loop) break;
        if (out.length > 600) break;
      }
    }
  }
  return out.sort((a, b) => a.t - b.t);
}

/* ------------------------------------------------------------------ */
/* Smart initial spec builder                                           */
/* ------------------------------------------------------------------ */

export interface InitialTimelinePlan {
  videos: LumenMediaNode[];
  perClipVoice: (LumenMediaNode | null)[];
  globalVoice: LumenMediaNode | null;
  bgm: LumenMediaNode | null;
  subtitleNode: LumenMediaNode | null;
}

function edgeNeighbors(edges: LumenEdge[], nodeId: string): string[] {
  const out: string[] = [];
  for (const e of edges) {
    if (e.target === nodeId) out.push(e.source);
    else if (e.source === nodeId) out.push(e.target);
  }
  return out;
}

/**
 * Pick shots / per-shot voice / BGM / subtitle node from the canvas.
 * `initialIds` = user selection (empty → whole canvas).
 */
export function planInitialTimeline(
  nodes: LumenNode[],
  edges: LumenEdge[],
  initialIds: string[],
): InitialTimelinePlan {
  const sel = new Set(initialIds);
  const hasSel = sel.size > 0;
  const allVideos = nodes.filter(isPlayableCanvasVideoNode);
  const allImages = nodes.filter(isPlayableCanvasImageNode);
  const allVisuals = [...allVideos, ...allImages];
  const allAudios = nodes.filter(isPlayableCanvasAudioNode);
  const allTexts = nodes.filter(isCanvasTextNodeWithContent);

  const picked = hasSel ? allVisuals.filter((v) => sel.has(v.id)) : [];
  const defaultVisuals = allVideos.length > 0 ? allVideos : allImages;
  const videos = orderVideoNodesTopologically(picked.length > 0 ? picked : defaultVisuals, edges);
  const videoIds = new Set(videos.map((v) => v.id));
  const audioById = new Map(allAudios.map((a) => [a.id, a]));

  const used = new Set<string>();
  const perClipVoice = videos.map((v) => {
    const cands = edgeNeighbors(edges, v.id)
      .map((id) => audioById.get(id))
      .filter((a): a is LumenMediaNode => Boolean(a) && resolveAudioRole(a!) === 'voice');
    const pick = cands.find((a) => !used.has(a.id));
    if (pick) used.add(pick.id);
    return pick ?? null;
  });

  let globalVoice: LumenMediaNode | null = null;
  if (hasSel) {
    globalVoice =
      sortNodesByPosition(allAudios.filter((a) => sel.has(a.id) && !used.has(a.id) && resolveAudioRole(a) === 'voice'))[0] ??
      null;
  }

  const musics = allAudios.filter((a) => resolveAudioRole(a) === 'music');
  let bgm: LumenMediaNode | null =
    sortNodesByPosition(musics.filter((m) => sel.has(m.id)))[0] ?? null;
  if (!bgm) {
    bgm =
      sortNodesByPosition(
        musics.filter((m) => edgeNeighbors(edges, m.id).some((nid) => videoIds.has(nid))),
      )[0] ?? null;
  }
  if (!bgm && !hasSel) bgm = sortNodesByPosition(musics)[0] ?? null;

  const subs = allTexts.filter(isSubtitleLikeTextNode);
  let subtitleNode: LumenMediaNode | null = sortNodesByPosition(subs.filter((t) => sel.has(t.id)))[0] ?? null;
  if (!subtitleNode) {
    subtitleNode =
      sortNodesByPosition(
        subs.filter((t) => edgeNeighbors(edges, t.id).some((nid) => videoIds.has(nid))),
      )[0] ?? null;
  }
  if (!subtitleNode && !hasSel) {
    subtitleNode = sortNodesByPosition(subs.filter((t) => getTextNodeBody(t).includes('-->')))[0] ?? null;
  }
  return { videos, perClipVoice, globalVoice, bgm, subtitleNode };
}

function knownNodeDuration(node: LumenMediaNode, durations: Record<string, number>): number | null {
  const m = durations[node.id];
  if (Number.isFinite(m) && m > 0) return m;
  const o = Number(node.data.output?.duration);
  if (Number.isFinite(o) && o > 0) return o;
  const p = Number(node.data.params?.duration);
  if (Number.isFinite(p) && p > 0) return p;
  return null;
}

function activeVersionOf(node: LumenMediaNode): number | null {
  const v = node.data.output?.active_version;
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

/** Mirror of backend `build_initial_timeline_spec` for canvas nodes. */
export function buildInitialTimelineSpec(
  plan: InitialTimelinePlan,
  durations: Record<string, number>,
  opts: { onSubtitleWarning?: ImportWarning; bgmVolumeDb?: number; ratio?: string; resolution?: '720p' | '1080p' } = {},
): TimelineSpec {
  const spec = createEmptySpec();
  const taken = new Set<string>();
  spec.canvas_ratio = opts.ratio ?? 'auto';
  spec.resolution = opts.resolution ?? '720p';

  spec.video_clips = plan.videos.slice(0, TIMELINE_LIMITS.MAX_VIDEO_CLIPS).map((v, i) => {
    const isImage = v.data.modality === 'image';
    const voice = plan.perClipVoice[i];
    const voiceDur = voice ? (knownNodeDuration(voice, durations) ?? 0) : 0;
    if (isImage) {
      const imgDur = clamp(
        voiceDur > TIMELINE_LIMITS.IMAGE_DEFAULT_SEC ? voiceDur : TIMELINE_LIMITS.IMAGE_DEFAULT_SEC,
        TIMELINE_LIMITS.IMAGE_DURATION[0],
        TIMELINE_LIMITS.IMAGE_DURATION[1],
      );
      return {
        clip_id: genId('v', taken),
        node_id: v.id,
        media_type: 'image' as const,
        motion: 'ken_burns_in' as const,
        source_version: activeVersionOf(v),
        source_duration_sec: null,
        title: v.data.title || `画面 ${i + 1}`,
        in_sec: 0,
        out_sec: round3(imgDur),
        speed: 1,
        hold_sec: round3(clamp(voiceDur - imgDur, ...TIMELINE_LIMITS.HOLD)),
        volume_db: 0,
        muted: true,
        transition_in: { type: 'none' as const, duration_sec: 0 },
      };
    }
    const knownDur = knownNodeDuration(v, durations);
    const dur = knownDur ?? 5;
    return {
      clip_id: genId('v', taken),
      node_id: v.id,
      media_type: 'video' as const,
      source_version: activeVersionOf(v),
      source_duration_sec: knownDur !== null ? round3(knownDur) : null,
      title: v.data.title || `镜头 ${i + 1}`,
      in_sec: 0,
      out_sec: round3(dur),
      speed: 1,
      hold_sec: round3(clamp(voiceDur - dur, 0, TIMELINE_LIMITS.HOLD[1])),
      volume_db: 0,
      muted: false,
      transition_in: { type: 'none' as const, duration_sec: 0 },
    };
  });

  let layout = computeTimelineLayout(spec);
  const voices: TimelineVoiceClip[] = [];
  plan.perClipVoice.slice(0, spec.video_clips.length).forEach((a, i) => {
    if (!a) return;
    const clip = spec.video_clips[i];
    const knownDur = knownNodeDuration(a, durations);
    const dur = knownDur ?? 3;
    voices.push({
      clip_id: genId('vo', taken),
      node_id: a.id,
      source_version: activeVersionOf(a),
      source_duration_sec: knownDur !== null ? round3(knownDur) : null,
      title: a.data.title || `配音 ${i + 1}`,
      start_sec: layout.by_id[clip.clip_id]?.start_sec ?? 0,
      anchor_clip_id: clip.clip_id,
      anchor_offset_sec: 0,
      in_sec: 0,
      out_sec: round3(dur),
      volume_db: 0,
      fade_in_sec: 0.03,
      fade_out_sec: 0.08,
      muted: false,
    });
  });
  if (plan.globalVoice && spec.video_clips.length > 0) {
    const a = plan.globalVoice;
    const knownDur = knownNodeDuration(a, durations);
    const dur = knownDur ?? 3;
    const first = spec.video_clips[0];
    voices.push({
      clip_id: genId('vo', taken),
      node_id: a.id,
      source_version: activeVersionOf(a),
      source_duration_sec: knownDur !== null ? round3(knownDur) : null,
      title: a.data.title || '旁白',
      start_sec: 0,
      anchor_clip_id: first.clip_id,
      anchor_offset_sec: 0,
      in_sec: 0,
      out_sec: round3(dur),
      volume_db: 0,
      fade_in_sec: 0.03,
      fade_out_sec: 0.12,
      muted: false,
    });
    // Last clip hold (or image duration extension) to cover the global voice
    const gap = dur - layout.total_duration_sec;
    if (gap > 0.001) {
      const lastIdx = spec.video_clips.length - 1;
      const last = spec.video_clips[lastIdx];
      spec.video_clips[lastIdx] = extendShot(last, gap);
      layout = computeTimelineLayout(spec);
    }
  }
  spec.voice_clips = voices;
  if (voices.length > 0) spec.clip_audio_mode = 'duck';

  if (plan.bgm) {
    const bgmDur = knownNodeDuration(plan.bgm, durations);
    spec.bgm = {
      source_type: 'canvas_node',
      node_id: plan.bgm.id,
      sfx_id: null,
      source_version: activeVersionOf(plan.bgm),
      source_duration_sec: bgmDur !== null ? round3(bgmDur) : null,
      title: plan.bgm.data.title || '配乐',
      in_sec: 0,
      volume_db: opts.bgmVolumeDb ?? (voices.length > 0 ? -16 : -12),
      ducking: voices.length > 0,
      loop: true,
      fade_in_sec: 0.5,
      fade_out_sec: 1.2,
      muted: false,
    };
  }

  if (plan.subtitleNode) {
    const body = getTextNodeBody(plan.subtitleNode);
    const cues = cuesFromTextNodeBody(body, layout, taken, opts.onSubtitleWarning);
    if (cues.length > 0) {
      spec.subtitle = {
        enabled: true,
        source_node_id: plan.subtitleNode.id,
        style_preset: 'cinema_clean',
        cues,
      };
    }
  }
  return resolveTimelineAnchors(normalizeSpecClient(spec)).spec;
}

/* ------------------------------------------------------------------ */
/* Summary (used by canvas node badge / AI assist)                      */
/* ------------------------------------------------------------------ */

export function summarizeTimelineBrief(spec: TimelineSpec): string {
  const layout = computeTimelineLayout(spec);
  const parts = [`r${spec.revision}`, `${spec.video_clips.length} 镜`, `${round2(layout.total_duration_sec)}s`];
  if (spec.sfx_clips.length > 0) parts.push(`SFX ${spec.sfx_clips.length}`);
  return parts.join(' · ');
}
