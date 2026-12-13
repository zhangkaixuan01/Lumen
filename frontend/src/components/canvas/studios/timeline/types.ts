/**
 * Timeline Studio frontend types. Spec types mirror backend `timeline_spec.py` exactly and are
 * re-exported from `@/api/timeline` (single source of truth for payload shapes).
 */
import type {
  TimelineBgmSpec,
  TimelineSfxClip,
  TimelineSpec,
  TimelineSubtitleCue,
  TimelineSubtitlePreset,
  TimelineTransitionType,
  TimelineVideoClip,
  TimelineVoiceClip,
} from '@/api/timeline';

export type {
  MediaAnchors,
  SfxCatalogItem,
  TimelineBgmSpec,
  TimelineClipAudioMode,
  TimelineRenderJob,
  TimelineResolution,
  TimelineSaveMode,
  TimelineSfxClip,
  TimelineSpec,
  TimelineSubtitleCue,
  TimelineSubtitlePreset,
  TimelineSubtitleSpec,
  TimelineTransition,
  TimelineTransitionType,
  TimelineVideoClip,
  TimelineVoiceClip,
} from '@/api/timeline';

export const XFADE_TRANSITIONS: ReadonlySet<TimelineTransitionType> = new Set<TimelineTransitionType>([
  'dissolve',
  'fadewhite',
  'wipeleft',
  'slideleft',
  'circleopen',
]);

export const TIMELINE_LIMITS = {
  MAX_VIDEO_CLIPS: 24,
  MAX_VOICE_CLIPS: 24,
  MAX_SFX_CLIPS: 48,
  MAX_SUB_CUES: 200,
  MAX_TOTAL_SEC: 600,
  MAX_SPEC_BYTES: 65536,
  SPEED: [0.5, 2.0] as const,
  VOLUME_DB: [-48, 12] as const,
  FADE: [0, 10] as const,
  HOLD: [0, 10] as const,
  FPS_ALLOWED: [24, 25, 30] as const,
  SFX_LANES: 4,
  MIN_CLIP_SEC: 0.2,
  MIN_SOURCE_SPAN: 0.1,
  XFADE_MAX_SEC: 1.5,
  XFADE_MAX_RATIO: 0.35,
} as const;

export const TRANSITION_OPTIONS: { value: TimelineTransitionType; label: string; hint: string }[] = [
  { value: 'none', label: '硬切', hint: '直接切换，无重叠' },
  { value: 'fade_black', label: '黑场', hint: '前镜淡出到黑，再从黑淡入' },
  { value: 'dissolve', label: '叠化', hint: '前后镜头交叉溶解' },
  { value: 'fadewhite', label: '闪白', hint: '经白场过渡' },
  { value: 'wipeleft', label: '左擦除', hint: '新镜头从右向左擦入' },
  { value: 'slideleft', label: '左推', hint: '新镜头从右侧推入' },
  { value: 'circleopen', label: '圆形展开', hint: '新镜头从中心圆形展开' },
];

export const SUBTITLE_PRESET_OPTIONS: { value: TimelineSubtitlePreset; label: string; hint: string }[] = [
  { value: 'cinema_clean', label: '电影白字', hint: '底部白字 + 细阴影，克制干净' },
  { value: 'classic_box', label: '经典底框', hint: '底部半透明黑底框，可读性最强' },
  { value: 'bold_short', label: '短视频粗体', hint: '大号粗体描边，适合竖屏短视频' },
  { value: 'top_caption', label: '顶部说明', hint: '画面顶部的说明性字幕' },
];

export const CANVAS_RATIO_OPTIONS = ['auto', '16:9', '9:16', '1:1', '4:3', '3:4', '21:9'] as const;

/** Which track an item lives on. */
export type TimelineTrackId = 'V1' | 'A1' | 'A2' | 'A3' | 'T1';

export type TimelineSelection =
  | { kind: 'video'; id: string }
  | { kind: 'voice'; id: string }
  | { kind: 'sfx'; id: string }
  | { kind: 'cue'; id: string }
  | { kind: 'bgm' }
  | null;

export interface TrackMixState {
  muted: boolean;
  solo: boolean;
}

export type TrackMixMap = Record<Exclude<TimelineTrackId, 'T1'>, TrackMixState>;

export const DEFAULT_TRACK_MIX: TrackMixMap = {
  V1: { muted: false, solo: false },
  A1: { muted: false, solo: false },
  A2: { muted: false, solo: false },
  A3: { muted: false, solo: false },
};

/** Source media lookup for a node referenced by the timeline. */
export interface TimelineMediaInfo {
  nodeId: string;
  title: string;
  url: string;
  posterUrl: string;
  durationSec: number | null;
  activeVersion: number | null;
  ratio: string | null;
  modality: 'video' | 'audio' | 'text' | 'image';
}

export type MediaRefStatus = 'ok' | 'offline' | 'updated';

export interface ClipLayout {
  clip_id: string;
  index: number;
  start_sec: number;
  end_sec: number;
  effective_duration_sec: number;
  /** Duration of the source-playing part (without hold). */
  play_duration_sec: number;
  transition_type: TimelineTransitionType;
  /** Effective (clamped) transition length; overlap length for xfade types. */
  transition_sec: number;
}

export interface TimelineLayout {
  clips: ClipLayout[];
  total_duration_sec: number;
  by_id: Record<string, ClipLayout>;
}

/** Anchor marker drawn on tracks / used for snapping (timeline seconds). */
export interface TimelineAnchorMarker {
  t: number;
  kind: 'scene_cut' | 'motion' | 'onset' | 'beat' | 'silence_start' | 'silence_end';
  clipId: string | null;
  role: 'video' | 'voice' | 'bgm' | 'sfx';
  strength: number | null;
}

export type AnyAudioClip = TimelineVoiceClip | TimelineSfxClip;

/** Convenience aliases */
export type VideoClip = TimelineVideoClip;
export type SubtitleCue = TimelineSubtitleCue;
export type BgmSpec = TimelineBgmSpec;
export type Spec = TimelineSpec;
