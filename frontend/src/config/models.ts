import { AudioLines, Music, Volume2 } from 'lucide-react';

/* ==========================================================================
   1. Agent Base Models & DeepSeek Thinking Effort Presets
   ========================================================================== */

export type AgentModelSpec = 'deepseek:deepseek-v4-pro' | 'deepseek:deepseek-flash';
export type DeepSeekThinkingEffort = 'auto' | 'none' | 'low' | 'high' | 'max';

export interface AgentModelOption {
  id: AgentModelSpec;
  label: string;
  shortLabel: string;
  desc: string;
  descEn: string;
}

export const AGENT_MODEL_OPTIONS: AgentModelOption[] = [
  {
    id: 'deepseek:deepseek-flash',
    label: 'deepseek-flash',
    shortLabel: 'Flash',
    desc: '高速低延迟敏捷响应',
    descEn: 'Fast low-latency response',
  },
  {
    id: 'deepseek:deepseek-v4-pro',
    label: 'deepseek-v4-pro',
    shortLabel: 'V4 Pro',
    desc: '旗舰深度推理与复杂画布任务拆解',
    descEn: 'Flagship reasoning & complex planning',
  },
];

export interface AgentThinkingOption {
  id: DeepSeekThinkingEffort;
  label: string;
  shortLabel: string;
  labelEn: string;
  desc: string;
  bars: 0 | 1 | 2 | 3;
}

export const AGENT_THINKING_OPTIONS: AgentThinkingOption[] = [
  {
    id: 'auto',
    label: '智能自适应',
    shortLabel: '自动',
    labelEn: 'Auto',
    desc: '按任务复杂度自动调节推理深度（推荐默认）',
    bars: 2,
  },
  { id: 'none', label: '关闭', shortLabel: '关', labelEn: 'None', desc: '关闭思考模式，直接输出', bars: 0 },
  { id: 'low', label: '低', shortLabel: '低', labelEn: 'Low', desc: '轻量思考，快速响应', bars: 1 },
  { id: 'high', label: '高', shortLabel: '高', labelEn: 'High', desc: '深度思考推理', bars: 2 },
  { id: 'max', label: '最大', shortLabel: '极高', labelEn: 'Max', desc: '最高强度深度推理', bars: 3 },
];

export const DEFAULT_AGENT_MODEL: AgentModelSpec = 'deepseek:deepseek-flash';
export const DEFAULT_AGENT_THINKING: DeepSeekThinkingEffort = 'auto';
export const DEFAULT_AGENT_WEB_SEARCH = false;

export type MediaQualityTier = 'auto' | 'economy' | 'quality';

export interface MediaQualityTierOption {
  id: MediaQualityTier;
  label: string;
  shortLabel: string;
  labelEn: string;
  shortLabelEn: string;
  desc: string;
  descEn: string;
}

export const MEDIA_QUALITY_TIER_OPTIONS: MediaQualityTierOption[] = [
  {
    id: 'auto',
    label: '智能分层',
    shortLabel: '分层',
    labelEn: 'Smart Tier',
    shortLabelEn: 'Auto',
    desc: '批量分镜与初版试动态自动用 Flash 省钱，角色卡与多参精修上旗舰',
    descEn: 'Flash for storyboard drafts & previews, Flagship for anchors & HD',
  },
  {
    id: 'economy',
    label: '省钱优先',
    shortLabel: '省钱',
    labelEn: 'Economy (Flash)',
    shortLabelEn: 'Flash',
    desc: '默认采用 Seedream 5.0 Flash / Seedance 2.5 Flash，极速低成本',
    descEn: 'Default to Flash image & video models for lowest cost & fast speed',
  },
  {
    id: 'quality',
    label: '画质优先',
    shortLabel: '旗舰',
    labelEn: 'Flagship Quality',
    shortLabelEn: 'Pro',
    desc: '默认采用 Seedream 5.5 / Seedance 2.5 旗舰模型，追求最高画质上限',
    descEn: 'Default to flagship Seedream 5.5 & Seedance 2.5 models',
  },
];

export const DEFAULT_MEDIA_QUALITY_TIER: MediaQualityTier = 'auto';

/* ==========================================================================
   2. Image Generation Models, Aspect Ratios & Resolutions
   ========================================================================== */

export type ImageRatio =
  | '1:1'
  | '4:3'
  | '3:4'
  | '16:9'
  | '9:16'
  | '3:2'
  | '2:3'
  | '4:5'
  | '21:9';

export type ImageResolution = '1K' | '2K' | '4K';

export const IMAGE_RESOLUTIONS: readonly ImageResolution[] = ['1K', '2K', '4K'] as const;

export interface ImageModelMeta {
  id: string;
  label: string;
  tags: string[];
  accent: 'pro' | 'studio' | 'fast';
}

export const IMAGE_MODELS: ImageModelMeta[] = [
  {
    id: 'volcengine:doubao-seedream-5-5-261028',
    label: 'Seedream 5.5',
    tags: ['多图参考', '高清细节', '5 ~ 15s'],
    accent: 'pro',
  },
  {
    id: 'volcengine:doubao-seedream-5-0-pro',
    label: 'Seedream 5.0 Pro',
    tags: ['电影质感', '高质量', '5 ~ 12s'],
    accent: 'studio',
  },
  {
    id: 'volcengine:doubao-seedream-5-0-flash',
    label: 'Seedream 5.0 Flash',
    tags: ['快速出图', '低成本', '3 ~ 6s'],
    accent: 'fast',
  },
];

export interface ImageRatioSpec {
  ratio: ImageRatio;
  cardW: number;
  cardH: number;
  iconW: number;
  iconH: number;
}

export const IMAGE_RATIO_SPECS: ImageRatioSpec[] = [
  { ratio: '1:1', cardW: 256, cardH: 256, iconW: 16, iconH: 16 },
  { ratio: '4:3', cardW: 288, cardH: 216, iconW: 16, iconH: 12 },
  { ratio: '3:4', cardW: 228, cardH: 304, iconW: 12, iconH: 16 },
  { ratio: '16:9', cardW: 336, cardH: 189, iconW: 18, iconH: 10 },
  { ratio: '9:16', cardW: 216, cardH: 384, iconW: 10, iconH: 18 },
  { ratio: '3:2', cardW: 306, cardH: 204, iconW: 16, iconH: 11 },
  { ratio: '2:3', cardW: 220, cardH: 330, iconW: 11, iconH: 16 },
  { ratio: '4:5', cardW: 240, cardH: 300, iconW: 13, iconH: 16 },
  { ratio: '21:9', cardW: 378, cardH: 162, iconW: 20, iconH: 9 },
];

const IMAGE_RATIO_MAP = new Map(IMAGE_RATIO_SPECS.map((s) => [s.ratio, s]));

export function getImageRatioSpec(raw: unknown): ImageRatioSpec {
  const key = String(raw || '1:1') as ImageRatio;
  return IMAGE_RATIO_MAP.get(key) ?? IMAGE_RATIO_SPECS[0];
}

/* ==========================================================================
   3. Video Generation Models, Modes, Aspect Ratios, Resolutions & Durations
   ========================================================================== */

export type VideoRatio = '16:9' | '4:3' | '1:1' | '3:4' | '9:16' | '21:9';
export type VideoResolution = '480p' | '720p' | '1080p';
export type VideoMode = 'first_last' | 'reference';

export const VIDEO_RESOLUTIONS: readonly VideoResolution[] = ['480p', '720p', '1080p'] as const;
export const VIDEO_DURATIONS = [4, 5, 6, 7, 8, 9, 10, 11, 12] as const;

export interface VideoModelMeta {
  id: string;
  label: string;
  tags: string[];
  accent: 'pro' | 'flash' | 'classic';
}

export const VIDEO_MODELS: VideoModelMeta[] = [
  {
    id: 'volcengine:doubao-seedance-2-5-260628',
    label: 'Seedance 2.5',
    tags: ['全能参考', '音画同步', '30 ~ 60s'],
    accent: 'pro',
  },
  {
    id: 'volcengine:doubao-seedance-2-5-flash',
    label: 'Seedance 2.5 Flash',
    tags: ['快速出片', '低成本', '15 ~ 30s'],
    accent: 'flash',
  },
  {
    id: 'volcengine:doubao-seedance-2-0',
    label: 'Seedance 2.0',
    tags: ['经典稳定', '首尾帧', '20 ~ 45s'],
    accent: 'classic',
  },
];

export interface VideoRatioSpec {
  ratio: VideoRatio;
  cardW: number;
  cardH: number;
  iconW: number;
  iconH: number;
}

export const VIDEO_RATIO_SPECS: VideoRatioSpec[] = [
  { ratio: '16:9', cardW: 336, cardH: 189, iconW: 18, iconH: 10 },
  { ratio: '4:3', cardW: 288, cardH: 216, iconW: 16, iconH: 12 },
  { ratio: '1:1', cardW: 256, cardH: 256, iconW: 15, iconH: 15 },
  { ratio: '3:4', cardW: 224, cardH: 299, iconW: 12, iconH: 16 },
  { ratio: '9:16', cardW: 208, cardH: 370, iconW: 10, iconH: 18 },
  { ratio: '21:9', cardW: 378, cardH: 162, iconW: 20, iconH: 9 },
];

const VIDEO_RATIO_MAP = new Map(VIDEO_RATIO_SPECS.map((s) => [s.ratio, s]));

export function getVideoRatioSpec(raw: unknown): VideoRatioSpec {
  const key = String(raw || '16:9') as VideoRatio;
  return VIDEO_RATIO_MAP.get(key) ?? VIDEO_RATIO_SPECS[0];
}

/* ==========================================================================
   4. Audio Generation Models, Purposes, Formats & Voice Presets
   ========================================================================== */

export type AudioPurpose = 'music' | 'voice' | 'sfx';
export type AudioFormat = 'wav' | 'mp3' | 'ogg_opus';

export interface AudioModelMeta {
  id: string;
  label: string;
  tags: string[];
}

export const AUDIO_MODELS: AudioModelMeta[] = [
  {
    id: 'volcengine:seed-audio-1.0',
    label: 'Seed Audio 1.0',
    tags: ['音乐/配音/音效', '高保真', '3 ~ 10s'],
  },
];

export const AUDIO_PURPOSE_OPTIONS: {
  id: AudioPurpose;
  label: string;
  desc: string;
  Icon: typeof Music;
}[] = [
  { id: 'music', label: '音乐', desc: '背景配乐、氛围旋律与歌曲', Icon: Music },
  { id: 'voice', label: '语音', desc: '旁白解说、角色配音与对白', Icon: Volume2 },
  { id: 'sfx', label: '音效', desc: '环境氛围音、动作与转场拟音', Icon: AudioLines },
];

export const AUDIO_FORMAT_OPTIONS: { id: AudioFormat; label: string }[] = [
  { id: 'wav', label: 'WAV' },
  { id: 'mp3', label: 'MP3' },
  { id: 'ogg_opus', label: 'OGG' },
];

export interface AudioVoiceOption {
  id: string;
  label: string;
  desc: string;
}

export const AUDIO_VOICE_OPTIONS: AudioVoiceOption[] = [
  { id: 'auto', label: '智能匹配音色', desc: '根据提示词自动选择最佳音色' },
  { id: 'zh_female_warm', label: '温柔女声', desc: '自然亲切旁白与品牌叙述' },
  { id: 'zh_male_narration', label: '磁性男声', desc: '纪录片与电影感深沉解说' },
  { id: 'zh_youth_energetic', label: '活力青年', desc: '节奏明快短视频与广告配音' },
];

/* ==========================================================================
   5. Text LLM Node Models & Thinking Intensity Options
   ========================================================================== */

export type ThinkingEffort = 'off' | 'fast' | 'expert';

export interface LlmModelMeta {
  id: string;
  label: string;
  tags: string[];
  accent: 'spark' | 'zap' | 'deep';
}

export const TEXT_MODELS: LlmModelMeta[] = [
  {
    id: 'deepseek:deepseek-flash',
    label: 'DeepSeek V4 Flash',
    tags: ['高速敏捷', '高性价比', '2 ~ 6s'],
    accent: 'zap',
  },
  {
    id: 'deepseek:deepseek-v4-pro',
    label: 'DeepSeek V4 Pro',
    tags: ['旗舰推理', '深度创作', '6 ~ 18s'],
    accent: 'deep',
  },
  {
    id: 'volcengine:doubao-seed-2-1-pro-260915',
    label: 'Doubao Seed 2.1 Pro',
    tags: ['多模态理解', '高质量', '5 ~ 15s'],
    accent: 'spark',
  },
  {
    id: 'volcengine:doubao-seed-2-1-lite-260915',
    label: 'Doubao Seed 2.1 Lite',
    tags: ['轻量快速', '低成本', '3 ~ 8s'],
    accent: 'zap',
  },
  {
    id: 'volcengine:deepseek-v3-1',
    label: 'DeepSeek V3.1',
    tags: ['深度推理', '高质量', '10 ~ 20s'],
    accent: 'deep',
  },
];

export const TEXT_LLM_MODELS = TEXT_MODELS;

export const TEXT_THINKING_OPTIONS: { id: ThinkingEffort; label: string; desc: string }[] = [
  { id: 'off', label: '关闭', desc: '直接输出，不开启思考' },
  { id: 'fast', label: '快速', desc: '轻量思考，响应更快' },
  { id: 'expert', label: '专家', desc: '深度推理，复杂任务更稳' },
];

/* ==========================================================================
   6. Canonical Node Model Normalization (Tolerates unprefixed / shorthand IDs)
   ========================================================================== */

type NodeModalityKey = 'text' | 'image' | 'video' | 'audio';

const NODE_MODEL_LISTS: Record<NodeModalityKey, readonly { id: string; label: string }[]> = {
  image: IMAGE_MODELS,
  video: VIDEO_MODELS,
  audio: AUDIO_MODELS,
  text: TEXT_MODELS,
};

const NODE_MODEL_SHORTHANDS: Record<NodeModalityKey, Record<string, string>> = {
  image: {
    flash: 'volcengine:doubao-seedream-5-0-flash',
    lite: 'volcengine:doubao-seedream-5-0-flash',
    fast: 'volcengine:doubao-seedream-5-0-flash',
    'seedream-flash': 'volcengine:doubao-seedream-5-0-flash',
    'seedream-5.0-flash': 'volcengine:doubao-seedream-5-0-flash',
    'seedream-5-0-flash': 'volcengine:doubao-seedream-5-0-flash',
    'doubao-seedream-5.0-flash': 'volcengine:doubao-seedream-5-0-flash',
    pro: 'volcengine:doubao-seedream-5-0-pro',
    'seedream-pro': 'volcengine:doubao-seedream-5-0-pro',
    'seedream-5.0-pro': 'volcengine:doubao-seedream-5-0-pro',
    'seedream-5-0-pro': 'volcengine:doubao-seedream-5-0-pro',
    'doubao-seedream-5.0-pro': 'volcengine:doubao-seedream-5-0-pro',
    seedream: 'volcengine:doubao-seedream-5-5-261028',
    'seedream-5.5': 'volcengine:doubao-seedream-5-5-261028',
    'seedream-5-5': 'volcengine:doubao-seedream-5-5-261028',
  },
  video: {
    flash: 'volcengine:doubao-seedance-2-5-flash',
    lite: 'volcengine:doubao-seedance-2-5-flash',
    fast: 'volcengine:doubao-seedance-2-5-flash',
    'seedance-flash': 'volcengine:doubao-seedance-2-5-flash',
    'seedance-2.5-flash': 'volcengine:doubao-seedance-2-5-flash',
    'seedance-2-5-flash': 'volcengine:doubao-seedance-2-5-flash',
    'doubao-seedance-2.5-flash': 'volcengine:doubao-seedance-2-5-flash',
    pro: 'volcengine:doubao-seedance-2-5-260628',
    seedance: 'volcengine:doubao-seedance-2-5-260628',
    'seedance-2.5': 'volcengine:doubao-seedance-2-5-260628',
    'seedance-2-5': 'volcengine:doubao-seedance-2-5-260628',
    'seedance-2.0': 'volcengine:doubao-seedance-2-0',
    'seedance-2-0': 'volcengine:doubao-seedance-2-0',
  },
  audio: {
    flash: 'volcengine:seed-audio-1.0',
    'seed-audio': 'volcengine:seed-audio-1.0',
  },
  text: {
    flash: 'deepseek:deepseek-flash',
    'deepseek-flash': 'deepseek:deepseek-flash',
    pro: 'deepseek:deepseek-v4-pro',
    'v4-pro': 'deepseek:deepseek-v4-pro',
    'deepseek-v4-pro': 'deepseek:deepseek-v4-pro',
    lite: 'volcengine:doubao-seed-2-1-lite-260915',
    'seed-lite': 'volcengine:doubao-seed-2-1-lite-260915',
    'seed-pro': 'volcengine:doubao-seed-2-1-pro-260915',
  },
};

export function tryNormalizeNodeModel(
  modality: NodeModalityKey,
  rawModel: unknown,
): string | undefined {
  if (typeof rawModel !== 'string') return undefined;
  const trimmed = rawModel.trim();
  if (!trimmed) return undefined;
  const list = NODE_MODEL_LISTS[modality];
  if (!list || list.length === 0) return trimmed;

  const low = trimmed.toLowerCase();
  const compact = low.replace(/\s+/g, '').replace(/_/g, '-');
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;

  for (const m of list) {
    const mLow = m.id.toLowerCase();
    const mBare = mLow.includes(':') ? mLow.split(':').slice(1).join(':') : mLow;
    const lblCompact = m.label.toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
    if (low === mLow || bare === mBare || compact === lblCompact || bare === lblCompact) {
      return m.id;
    }
  }

  const aliases = NODE_MODEL_SHORTHANDS[modality] ?? {};
  if (aliases[compact]) return aliases[compact];
  if (aliases[bare]) return aliases[bare];
  if (bare.startsWith('ep-') && (modality === 'image' || modality === 'video' || modality === 'text')) {
    const epId = trimmed.includes(':') ? trimmed.split(':').slice(1).join(':').trim() : trimmed;
    return `volcengine:${epId}`;
  }
  return trimmed;
}

export function resolveCanonicalNodeModel(
  modality: NodeModalityKey,
  rawModel: unknown,
): string {
  const list = NODE_MODEL_LISTS[modality];
  const fallback = list[0].id;
  const norm = tryNormalizeNodeModel(modality, rawModel);
  if (norm && list.some((m) => m.id === norm)) {
    return norm;
  }
  return fallback;
}

export const ECONOMY_NODE_MODEL_BY_MODALITY: Record<'image' | 'video', string> = {
  image: 'volcengine:doubao-seedream-5-0-flash',
  video: 'volcengine:doubao-seedance-2-5-flash',
};

export const QUALITY_NODE_MODEL_BY_MODALITY: Record<'image' | 'video', string> = {
  image: 'volcengine:doubao-seedream-5-5-261028',
  video: 'volcengine:doubao-seedance-2-5-260628',
};

export function normalizeMediaQualityTier(raw: unknown): MediaQualityTier {
  if (typeof raw !== 'string') return 'auto';
  const s = raw.trim().toLowerCase();
  if (s === 'economy' || s === 'flash' || s === 'fast' || s === 'lite') return 'economy';
  if (s === 'quality' || s === 'flagship' || s === 'pro') return 'quality';
  return 'auto';
}

export function resolveDefaultModelForTier(
  modality: NodeModalityKey,
  tier: MediaQualityTier,
): string | undefined {
  if (modality !== 'image' && modality !== 'video') return undefined;
  if (tier === 'economy') return ECONOMY_NODE_MODEL_BY_MODALITY[modality];
  if (tier === 'quality') return QUALITY_NODE_MODEL_BY_MODALITY[modality];
  return undefined;
}

export function isFlashNodeModel(
  modality: NodeModalityKey,
  rawModel?: unknown,
): boolean {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  return canonical.toLowerCase().includes('flash');
}

export function getShortNodeModelLabel(
  modality: NodeModalityKey,
  rawModel?: unknown,
): string {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  if (modality === 'image') {
    if (canonical.includes('5-0-flash')) return '5.0 Flash';
    if (canonical.includes('5-0-pro')) return '5.0 Pro';
    return 'Seedream 5.5';
  }
  if (modality === 'video') {
    if (canonical.includes('2-5-flash')) return '2.5 Flash';
    if (canonical.includes('2-0')) return 'Seedance 2.0';
    return 'Seedance 2.5';
  }
  if (modality === 'audio') {
    return 'Seed Audio';
  }
  const found = NODE_MODEL_LISTS[modality].find((m) => m.id === canonical);
  return found?.label ?? canonical;
}

export function getNextCycledNodeModel(
  modality: NodeModalityKey,
  rawModel?: unknown,
): string {
  const list = NODE_MODEL_LISTS[modality];
  if (!list || list.length <= 1) return list?.[0]?.id ?? '';
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  const idx = list.findIndex((m) => m.id === canonical);
  const nextIdx = idx >= 0 ? (idx + 1) % list.length : 0;
  return list[nextIdx].id;
}

function coerceParamBool(val: unknown): boolean {
  if (typeof val === 'boolean') return val;
  if (typeof val === 'number') return val !== 0;
  if (typeof val === 'string') {
    const s = val.trim().toLowerCase();
    return s === '1' || s === 'true' || s === 'yes' || s === 'on';
  }
  return false;
}

function coerceDurationSec(val: unknown, fallback = 5): number {
  if (typeof val === 'number' && Number.isFinite(val)) return Math.max(1, Math.trunc(val));
  if (typeof val === 'string') {
    const m = val.match(/\d+/);
    if (m) return Math.max(1, Number.parseInt(m[0], 10));
  }
  return fallback;
}

/** Exact frontend mirror of `backend/app/core/pricing.py:estimate_generation_cost_cny`. */
export function estimateGenerationCostCny(
  modality: NodeModalityKey,
  modelSpec?: string | null,
  params?: Record<string, unknown> | null,
): number {
  const p = params ?? {};
  const mspec = (tryNormalizeNodeModel(modality, modelSpec) ?? String(modelSpec ?? '')).toLowerCase();
  if (modality === 'text') return 0.02;
  if (modality === 'audio') return 0.08;
  if (modality === 'image') {
    const size = String(p.size ?? p.resolution ?? '2K').toUpperCase();
    let unit = 0.25;
    if (mspec.includes('flash')) {
      unit = 0.16;
    } else if (size.includes('4K')) {
      unit = 0.35;
    } else if (size.includes('1K')) {
      unit = 0.18;
    }
    const seqOpt = p.sequential_image_generation_options ?? p.sequential_count;
    let mult = 1;
    if (typeof seqOpt === 'object' && seqOpt !== null && 'max_images' in seqOpt) {
      const rawMax = Number((seqOpt as Record<string, unknown>).max_images ?? 1);
      if (Number.isFinite(rawMax)) mult = Math.max(1, Math.min(10, Math.trunc(rawMax)));
    } else if (typeof seqOpt === 'number' && Number.isFinite(seqOpt)) {
      mult = Math.max(1, Math.min(10, Math.trunc(seqOpt)));
    }
    return Math.round(unit * mult * 10000) / 10000;
  }
  if (modality === 'video') {
    const resStr = String(p.resolution ?? '720p').trim().toLowerCase();
    const isFlashVid = mspec.includes('flash');
    if (coerceParamBool(p.is_draft) || resStr === '480p') {
      const draftBase = 1.0;
      return Math.round((isFlashVid ? draftBase * 0.6 : draftBase) * 10000) / 10000;
    }
    const dur = coerceDurationSec(p.duration, 5);
    let base = dur >= 8 ? 4.8 : 2.5;
    if (resStr === '1080p') base *= 1.25;
    if ('generate_audio' in p && !coerceParamBool(p.generate_audio)) base *= 0.85;
    if (isFlashVid) base *= 0.6;
    return Math.round(base * 10000) / 10000;
  }
  return 0;
}
