import { AudioLines, Languages, Music, Split, Volume2 } from 'lucide-react';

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

export type ImageResolution = '1K' | '1.5K' | '2K' | '4K';

export const IMAGE_RESOLUTIONS: readonly ImageResolution[] = ['1K', '1.5K', '2K', '4K'] as const;

export interface ImageModelCapabilities {
  resolutions: readonly ImageResolution[];
  maxLayers: number;
  supportsLayerOptions: boolean;
  supportsT2RGBA: boolean;
  supportsRgbCutout: boolean;
  supportsFastOptimize: boolean;
}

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
    tags: ['多图参考', '4K / 拆层', '5 ~ 15s'],
    accent: 'pro',
  },
  {
    id: 'volcengine:doubao-seedream-5-0-pro',
    label: 'Seedream 5.0 Pro',
    tags: ['电影质感', '最高 2K', '5 ~ 12s'],
    accent: 'studio',
  },
  {
    id: 'volcengine:doubao-seedream-5-0-flash',
    label: 'Seedream 5.0 Flash',
    tags: ['快速出图', '最高 2K · 低成本', '3 ~ 6s'],
    accent: 'fast',
  },
];

export function isSeedream50ProModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedream-5-0-pro') ||
    low.includes('doubao-seedream-5.0-pro') ||
    low.includes('seedream-5-0-pro') ||
    low.includes('seedream-5.0-pro') ||
    low === 'seedream-pro' ||
    low === 'pro'
  );
}

export function isSeedream50FlashModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedream-5-0-flash') ||
    low.includes('doubao-seedream-5.0-flash') ||
    low.includes('seedream-5-0-flash') ||
    low.includes('seedream-5.0-flash') ||
    low === 'seedream-flash' ||
    low === 'flash' ||
    low === 'lite' ||
    low === 'fast'
  );
}

export function getImageModelCapabilities(rawModel?: unknown): ImageModelCapabilities {
  const canonical = resolveCanonicalNodeModel('image', rawModel);
  if (isSeedream50ProModel(canonical)) {
    return {
      resolutions: ['1K', '1.5K', '2K'],
      maxLayers: 16,
      supportsLayerOptions: false,
      supportsT2RGBA: false,
      supportsRgbCutout: false,
      supportsFastOptimize: true,
    };
  }
  if (isSeedream50FlashModel(canonical)) {
    return {
      resolutions: ['1K', '1.5K', '2K'],
      maxLayers: 16,
      supportsLayerOptions: false,
      supportsT2RGBA: false,
      supportsRgbCutout: false,
      supportsFastOptimize: false,
    };
  }
  return {
    resolutions: ['1K', '1.5K', '2K', '4K'],
    maxLayers: 99,
    supportsLayerOptions: true,
    supportsT2RGBA: true,
    supportsRgbCutout: true,
    supportsFastOptimize: false,
  };
}

export function clampImageResolutionForModel(
  rawRes: unknown,
  rawModel?: unknown,
  fallback: ImageResolution = '2K',
): ImageResolution {
  const caps = getImageModelCapabilities(rawModel);
  const norm = String(rawRes ?? '').trim().toUpperCase() as ImageResolution;
  if (caps.resolutions.includes(norm)) {
    return norm;
  }
  if (norm === '4K' && caps.resolutions.includes('2K')) {
    return '2K';
  }
  return caps.resolutions.includes(fallback)
    ? fallback
    : caps.resolutions[caps.resolutions.length - 1];
}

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

export type VideoRatio = '16:9' | '4:3' | '1:1' | '3:4' | '9:16' | '21:9' | 'adaptive';
export type VideoResolution = '480p' | '720p' | '1080p' | '4k';
export type VideoMode = 'first_last' | 'reference' | 'edit' | 'extend';

export const VIDEO_RESOLUTIONS: readonly VideoResolution[] = ['480p', '720p', '1080p', '4k'] as const;
export const VIDEO_DURATIONS = [4, 5, 6, 7, 8, 9, 10, 11, 12] as const;
export const SEEDANCE_25_VIDEO_DURATIONS = [4, 5, 8, 10, 12, 15, 20, 30] as const;
export const SEEDANCE_20_VIDEO_DURATIONS = [4, 5, 6, 8, 10, 12, 15] as const;
export const HAPPYWAN_VIDEO_DURATIONS = [2, 5, 8, 10, 15, 20, 30, 45] as const;

export interface VideoModelMeta {
  id: string;
  label: string;
  tags: string[];
  accent: 'pro' | 'flash' | 'classic' | 'happywan' | 'prime';
}

export interface VideoModelCapabilities {
  resolutions: readonly VideoResolution[];
  minDuration: number;
  maxDuration: number;
  supportsAdaptiveDuration: boolean;
  supportsDraft: boolean;
  supportsMov: boolean;
  supportsWebSearch: boolean;
  supportsEditExtend: boolean;
  maxImages: number;
  maxVideos: number;
  maxAudios: number;
  maxTotalRefs: number;
  allowsPureAudio: boolean;
}

export const VIDEO_MODELS: VideoModelMeta[] = [
  {
    id: 'volcengine:doubao-seedance-2-5-260628',
    label: 'Seedance 2.5',
    tags: ['全能参考 30图/10视/10音', '4~30s · 4K', '样片升清'],
    accent: 'pro',
  },
  {
    id: 'volcengine:doubao-seedance-2-5-flash',
    label: 'Seedance 2.5 Flash',
    tags: ['快速低成本', '4~30s · 480p/720p', '10图/5视/5音'],
    accent: 'flash',
  },
  {
    id: 'volcengine:doubao-seedance-2-0',
    label: 'Seedance 2.0',
    tags: ['全模态参考 9图/3视/3音', '4~15s · 4K', '编辑/延长'],
    accent: 'classic',
  },
  {
    id: 'dashscope:happywan',
    label: 'HappyWan',
    tags: ['阿里百炼', '最长 45s', '全能参考'],
    accent: 'happywan',
  },
  {
    id: 'dashscope:happywan-prime',
    label: 'HappyWan Prime',
    tags: ['阿里百炼', '优速版', '最长 45s'],
    accent: 'prime',
  },
];

export function isHappyWanVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase();
  return low.startsWith('dashscope:') || low.includes('happywan');
}

export function isSeedance25FlashModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedance-2-5-flash') ||
    low.includes('seedance-2-5-flash') ||
    low.includes('seedance-2.5-flash')
  );
}

export function isSeedance20Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedance-2-0') ||
    low.includes('seedance-2-0') ||
    low.includes('seedance-2.0')
  );
}

export function isSeedance25FlagshipModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (isHappyWanVideoModel(rawModel) || isSeedance25FlashModel(rawModel) || isSeedance20Model(rawModel)) {
    return false;
  }
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('seedance-2-5') ||
    low.includes('seedance-2.5') ||
    low.startsWith('volcengine:ep-') ||
    low.startsWith('ep-') ||
    low === 'pro' ||
    low === 'seedance'
  );
}

export function isSeedanceVideoModel(rawModel?: unknown): boolean {
  return !isHappyWanVideoModel(rawModel);
}

export function getVideoModelCapabilities(rawModel?: unknown): VideoModelCapabilities {
  const canonical = resolveCanonicalNodeModel('video', rawModel);
  if (isHappyWanVideoModel(canonical)) {
    return {
      resolutions: ['480p', '720p', '1080p'],
      minDuration: 2,
      maxDuration: 45,
      supportsAdaptiveDuration: true,
      supportsDraft: false,
      supportsMov: false,
      supportsWebSearch: false,
      supportsEditExtend: false,
      maxImages: 50,
      maxVideos: 10,
      maxAudios: 10,
      maxTotalRefs: 70,
      allowsPureAudio: true,
    };
  }
  if (isSeedance25FlashModel(canonical)) {
    return {
      resolutions: ['480p', '720p'],
      minDuration: 4,
      maxDuration: 30,
      supportsAdaptiveDuration: true,
      supportsDraft: false,
      supportsMov: true,
      supportsWebSearch: true,
      supportsEditExtend: true,
      maxImages: 10,
      maxVideos: 5,
      maxAudios: 5,
      maxTotalRefs: 20,
      allowsPureAudio: true,
    };
  }
  if (isSeedance20Model(canonical)) {
    return {
      resolutions: ['480p', '720p', '1080p', '4k'],
      minDuration: 4,
      maxDuration: 15,
      supportsAdaptiveDuration: true,
      supportsDraft: false,
      supportsMov: false,
      supportsWebSearch: true,
      supportsEditExtend: true,
      maxImages: 9,
      maxVideos: 3,
      maxAudios: 3,
      maxTotalRefs: 15,
      allowsPureAudio: false,
    };
  }
  return {
    resolutions: ['480p', '720p', '1080p', '4k'],
    minDuration: 4,
    maxDuration: 30,
    supportsAdaptiveDuration: true,
    supportsDraft: true,
    supportsMov: true,
    supportsWebSearch: true,
    supportsEditExtend: true,
    maxImages: 30,
    maxVideos: 10,
    maxAudios: 10,
    maxTotalRefs: 50,
    allowsPureAudio: true,
  };
}

export function clampVideoResolutionForModel(
  rawRes: unknown,
  rawModel?: unknown,
  fallback: VideoResolution = '720p',
): VideoResolution {
  const caps = getVideoModelCapabilities(rawModel);
  const norm = String(rawRes ?? '').trim().toLowerCase() as VideoResolution;
  if (caps.resolutions.includes(norm)) {
    return norm;
  }
  if (norm === '4k' && caps.resolutions.includes('1080p')) {
    return '1080p';
  }
  if ((norm === '1080p' || norm === '4k') && caps.resolutions.includes('720p')) {
    return '720p';
  }
  return caps.resolutions.includes(fallback) ? fallback : caps.resolutions[caps.resolutions.length - 1];
}

export function clampVideoDurationForModel(rawDur: unknown, rawModel?: unknown): number {
  const caps = getVideoModelCapabilities(rawModel);
  const defaultDur = Math.min(caps.maxDuration, Math.max(caps.minDuration, 5));
  if (rawDur === null || rawDur === undefined || typeof rawDur === 'boolean') {
    return defaultDur;
  }
  if (typeof rawDur === 'number') {
    if (!Number.isFinite(rawDur)) return defaultDur;
    const rounded = Math.round(rawDur);
    if (rounded === -1) {
      return caps.supportsAdaptiveDuration ? -1 : defaultDur;
    }
    return Math.min(caps.maxDuration, Math.max(caps.minDuration, rounded));
  }
  const strDur = String(rawDur).trim().toLowerCase();
  if (!strDur) {
    return defaultDur;
  }
  if (
    strDur === '-1' ||
    strDur === '-1s' ||
    strDur === 'auto' ||
    strDur === 'adaptive'
  ) {
    return caps.supportsAdaptiveDuration ? -1 : defaultDur;
  }
  const match = strDur.match(/^(-?\d+(?:\.\d+)?)\s*s?$/);
  if (!match) {
    return defaultDur;
  }
  const parsed = Number.parseFloat(match[1]);
  if (!Number.isFinite(parsed)) {
    return defaultDur;
  }
  const rounded = Math.round(parsed);
  if (rounded === -1) {
    return caps.supportsAdaptiveDuration ? -1 : defaultDur;
  }
  return Math.min(caps.maxDuration, Math.max(caps.minDuration, rounded));
}

export interface VideoRatioSpec {
  ratio: VideoRatio;
  label: string;
  cardW: number;
  cardH: number;
  iconW: number;
  iconH: number;
}

export const VIDEO_RATIO_SPECS: VideoRatioSpec[] = [
  { ratio: '16:9', label: '16:9', cardW: 336, cardH: 189, iconW: 18, iconH: 10 },
  { ratio: '4:3', label: '4:3', cardW: 288, cardH: 216, iconW: 16, iconH: 12 },
  { ratio: '1:1', label: '1:1', cardW: 256, cardH: 256, iconW: 15, iconH: 15 },
  { ratio: '3:4', label: '3:4', cardW: 224, cardH: 299, iconW: 12, iconH: 16 },
  { ratio: '9:16', label: '9:16', cardW: 208, cardH: 370, iconW: 10, iconH: 18 },
  { ratio: '21:9', label: '21:9', cardW: 378, cardH: 162, iconW: 20, iconH: 9 },
  { ratio: 'adaptive', label: '自适应', cardW: 336, cardH: 189, iconW: 16, iconH: 12 },
];

const VIDEO_RATIO_MAP = new Map(VIDEO_RATIO_SPECS.map((s) => [s.ratio, s]));

export function getVideoRatioSpec(raw: unknown): VideoRatioSpec {
  const rawStr = String(raw || '16:9').trim();
  const key = (rawStr.toLowerCase() === 'adaptive' ? 'adaptive' : rawStr) as VideoRatio;
  return VIDEO_RATIO_MAP.get(key) ?? VIDEO_RATIO_SPECS[0];
}

export function formatVideoRatioLabel(raw: unknown): string {
  return getVideoRatioSpec(raw).label;
}

/* ==========================================================================
   4. Audio Generation Models, Purposes, Formats & Voice Presets
   ========================================================================== */

export type AudioPurpose = 'music' | 'voice' | 'sfx' | 'separate' | 'dubbing';
export type AudioFormat = 'wav' | 'mp3' | 'ogg_opus';
export type AudioDialogueEnhancement = 'off' | 'low' | 'medium' | 'high';

export interface AudioModelMeta {
  id: string;
  label: string;
  tags: string[];
}

export const AUDIO_MODELS: AudioModelMeta[] = [
  {
    id: 'volcengine:seed-audio-1.0',
    label: 'Seed Audio 1.0',
    tags: ['含人声歌曲/配乐/音效', '豆包语音', '最长 2min'],
  },
  {
    id: 'volcengine:doubao-seed-audio-1-5-261128',
    label: 'Seed Audio 1.5',
    tags: ['配音/纯配乐/音效', '最长 6min', '分轨/视频翻配'],
  },
];

export function isSeedAudio15Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const trimmed = rawModel.trim().toLowerCase();
  if (!trimmed) return false;
  const compact = trimmed.replace(/\s+/g, '').replace(/_/g, '-');
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  if (bare.startsWith('ep-')) {
    return !compact.includes(':') || compact.startsWith('volcengine:');
  }
  if (
    bare === '1.5' ||
    bare === '1-5' ||
    bare === 'audio-1.5' ||
    bare === 'audio-1-5' ||
    bare === 'seedaudio15' ||
    bare === 'seedaudio1.5' ||
    bare === 'seedaudio-1-5' ||
    bare === 'seedaudio-1.5' ||
    bare === 'seed-audio-1-5' ||
    bare === 'seed-audio-1.5' ||
    bare === 'doubao-seed-audio-1-5' ||
    bare === 'doubao-seed-audio-1.5'
  ) {
    return true;
  }
  return (
    bare.includes('seed-audio-1-5') ||
    bare.includes('seed-audio-1.5') ||
    bare.includes('seedaudio1.5') ||
    bare.includes('seedaudio-1-5') ||
    bare.includes('seedaudio-1.5') ||
    bare.includes('seedaudio15')
  );
}

export const AUDIO_DUBBING_LANGUAGES: readonly { code: string; label: string }[] = [
  { code: 'en', label: '英语 (en)' },
  { code: 'zh', label: '中文 (zh)' },
  { code: 'ja', label: '日语 (ja)' },
  { code: 'ko', label: '韩语 (ko)' },
  { code: 'fr', label: '法语 (fr)' },
  { code: 'de', label: '德语 (de)' },
  { code: 'es-ES', label: '西班牙语-西班牙 (es-ES)' },
  { code: 'es-MX', label: '西班牙语-墨西哥 (es-MX)' },
  { code: 'pt-BR', label: '葡萄牙语-巴西 (pt-BR)' },
  { code: 'pt-PT', label: '葡萄牙语-葡萄牙 (pt-PT)' },
  { code: 'ru', label: '俄语 (ru)' },
  { code: 'it', label: '意大利语 (it)' },
  { code: 'ar', label: '阿拉伯语 (ar)' },
  { code: 'th', label: '泰语 (th)' },
  { code: 'vi', label: '越南语 (vi)' },
  { code: 'id', label: '印尼语 (id)' },
  { code: 'ms', label: '马来语 (ms)' },
  { code: 'fil', label: '菲律宾语 (fil)' },
  { code: 'hi', label: '印地语 (hi)' },
  { code: 'tr', label: '土耳其语 (tr)' },
  { code: 'nl', label: '荷兰语 (nl)' },
  { code: 'pl', label: '波兰语 (pl)' },
  { code: 'sv', label: '瑞典语 (sv)' },
  { code: 'fi', label: '芬兰语 (fi)' },
  { code: 'da', label: '丹麦语 (da)' },
  { code: 'no', label: '挪威语 (no)' },
  { code: 'cs', label: '捷克语 (cs)' },
  { code: 'hu', label: '匈牙利语 (hu)' },
  { code: 'el', label: '希腊语 (el)' },
  { code: 'ro', label: '罗马尼亚语 (ro)' },
] as const;

export const AUDIO_DIALOGUE_ENHANCEMENT_OPTIONS: readonly {
  value: AudioDialogueEnhancement;
  label: string;
}[] = [
  { value: 'off', label: '关闭' },
  { value: 'low', label: '轻度' },
  { value: 'medium', label: '中度' },
  { value: 'high', label: '强力' },
] as const;

export const AUDIO_PURPOSE_OPTIONS: {
  id: AudioPurpose;
  label: string;
  desc: string;
  Icon: typeof Music;
  onlySeedAudio15?: boolean;
}[] = [
  { id: 'music', label: '音乐', desc: '背景配乐、氛围旋律与歌曲', Icon: Music },
  { id: 'voice', label: '语音', desc: '旁白解说、角色配音与对白', Icon: Volume2 },
  { id: 'sfx', label: '音效', desc: '环境氛围音、动作与转场拟音', Icon: AudioLines },
  {
    id: 'separate',
    label: '音频分轨',
    desc: '1.5 专属 · 拆分为人声/BGM/音效多轨',
    Icon: Split,
    onlySeedAudio15: true,
  },
  {
    id: 'dubbing',
    label: '视频翻配',
    desc: '1.5 专属 · 30 语种克隆原声翻配视频',
    Icon: Languages,
    onlySeedAudio15: true,
  },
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
  { id: 'zh_female_warm', label: '温柔女声 (Vivi 2.0)', desc: '自然亲切旁白与品牌叙述' },
  { id: 'zh_male_narration', label: '磁性男声 (云舟 2.0)', desc: '纪录片与电影感深沉解说' },
  { id: 'zh_youth_energetic', label: '活力青年 (小天 2.0)', desc: '节奏明快短视频与广告配音' },
  { id: 'zh_female_sweet', label: '甜美桃子 2.0', desc: '清新甜美角色与短视频配音' },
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

export const NODE_MODEL_LISTS: Record<NodeModalityKey, readonly { id: string; label: string }[]> = {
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
    'doubao-seedream-5-0-flash-260915': 'volcengine:doubao-seedream-5-0-flash',
    'volcengine:doubao-seedream-5-0-flash-260915': 'volcengine:doubao-seedream-5-0-flash',
    pro: 'volcengine:doubao-seedream-5-0-pro',
    'seedream-pro': 'volcengine:doubao-seedream-5-0-pro',
    'seedream-5.0-pro': 'volcengine:doubao-seedream-5-0-pro',
    'seedream-5-0-pro': 'volcengine:doubao-seedream-5-0-pro',
    'doubao-seedream-5.0-pro': 'volcengine:doubao-seedream-5-0-pro',
    'doubao-seedream-5-0-pro-260628': 'volcengine:doubao-seedream-5-0-pro',
    'volcengine:doubao-seedream-5-0-pro-260628': 'volcengine:doubao-seedream-5-0-pro',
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
    'doubao-seedance-2-5-flash-261115': 'volcengine:doubao-seedance-2-5-flash',
    'volcengine:doubao-seedance-2-5-flash-261115': 'volcengine:doubao-seedance-2-5-flash',
    pro: 'volcengine:doubao-seedance-2-5-260628',
    seedance: 'volcengine:doubao-seedance-2-5-260628',
    'seedance-2.5': 'volcengine:doubao-seedance-2-5-260628',
    'seedance-2-5': 'volcengine:doubao-seedance-2-5-260628',
    'seedance-2.0': 'volcengine:doubao-seedance-2-0',
    'seedance-2-0': 'volcengine:doubao-seedance-2-0',
    'doubao-seedance-2-0-260128': 'volcengine:doubao-seedance-2-0',
    'volcengine:doubao-seedance-2-0-260128': 'volcengine:doubao-seedance-2-0',
    happywan: 'dashscope:happywan',
    'happy-wan': 'dashscope:happywan',
    'bailian:happywan': 'dashscope:happywan',
    'happywan-prime': 'dashscope:happywan-prime',
    'happy-wan-prime': 'dashscope:happywan-prime',
    happywanprime: 'dashscope:happywan-prime',
    'bailian:happywan-prime': 'dashscope:happywan-prime',
  },
  audio: {
    flash: 'volcengine:seed-audio-1.0',
    'seed-audio': 'volcengine:seed-audio-1.0',
    'seed-audio-1.0': 'volcengine:seed-audio-1.0',
    'seed-audio-1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'seed-audio-1-5': 'volcengine:doubao-seed-audio-1-5-261128',
    seedaudio15: 'volcengine:doubao-seed-audio-1-5-261128',
    'seedaudio1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'seedaudio-1-5': 'volcengine:doubao-seed-audio-1-5-261128',
    'seedaudio-1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'doubao-seed-audio-1-5': 'volcengine:doubao-seed-audio-1-5-261128',
    'doubao-seed-audio-1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'audio-1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    'audio-1-5': 'volcengine:doubao-seed-audio-1-5-261128',
    '1.5': 'volcengine:doubao-seed-audio-1-5-261128',
    '1-5': 'volcengine:doubao-seed-audio-1-5-261128',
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
  if (modality === 'image') {
    if (isSeedream50ProModel(bare)) return 'volcengine:doubao-seedream-5-0-pro';
    if (isSeedream50FlashModel(bare)) return 'volcengine:doubao-seedream-5-0-flash';
  }
  if (
    bare.startsWith('ep-') &&
    (modality === 'image' || modality === 'video' || modality === 'text' || modality === 'audio')
  ) {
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
  if (norm && (list.some((m) => m.id === norm) || /^volcengine:ep-/i.test(norm))) {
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

export function resolveTierTargetModel(
  modality: 'image' | 'video',
  currentModel: unknown,
  toTier: 'economy' | 'quality',
): string {
  const canonical = resolveCanonicalNodeModel(modality, currentModel);
  if (modality === 'video' && isHappyWanVideoModel(canonical)) {
    return toTier === 'economy' ? 'dashscope:happywan' : 'dashscope:happywan-prime';
  }
  return toTier === 'economy'
    ? ECONOMY_NODE_MODEL_BY_MODALITY[modality]
    : QUALITY_NODE_MODEL_BY_MODALITY[modality];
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
    if (canonical.includes('happywan-prime')) return 'HappyWan Prime';
    if (canonical.includes('happywan')) return 'HappyWan';
    if (canonical.includes('2-5-flash')) return '2.5 Flash';
    if (canonical.includes('2-0')) return 'Seedance 2.0';
    return 'Seedance 2.5';
  }
  if (modality === 'audio') {
    if (isSeedAudio15Model(canonical)) return 'Seed Audio 1.5';
    return 'Seed Audio 1.0';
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

function coerceDurationSec(
  val: unknown,
  fallback = 5,
  autoDuration?: number,
): number {
  if (typeof val === 'boolean') return fallback;
  if (typeof val === 'number' && Number.isFinite(val)) {
    const iv = Math.trunc(val);
    if (iv === -1) return autoDuration !== undefined ? autoDuration : fallback;
    return Math.max(1, iv);
  }
  if (typeof val === 'string') {
    const s = val.trim().toLowerCase();
    if (s === '-1' || s === 'auto' || s === 'adaptive') {
      return autoDuration !== undefined ? autoDuration : fallback;
    }
    const m = s.match(/-?\d+/);
    if (m) {
      const iv = Number.parseInt(m[0], 10);
      if (iv === -1) return autoDuration !== undefined ? autoDuration : fallback;
      return Math.max(1, iv);
    }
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
  if (modality === 'audio') {
    const isSa15 = isSeedAudio15Model(mspec);
    let baseUnit = isSa15 ? 0.12 : 0.08;
    const rawTask = String(p.audio_task_type ?? '').trim().toLowerCase();
    const rawPurpose = String(p.purpose ?? '').trim().toLowerCase();
    const purposeA = rawTask || rawPurpose;
    const hasDubbingConfig = Boolean(
      p.dubbing_config &&
        typeof p.dubbing_config === 'object' &&
        !Array.isArray(p.dubbing_config) &&
        Object.keys(p.dubbing_config as Record<string, unknown>).length > 0,
    );
    if (isSa15 && ['separate', 'split', 'stem', 'stems'].includes(purposeA)) {
      let estStems = 3;
      for (const cand of [p.stem_count, p.estimated_stems, p.stems]) {
        if (cand === null || cand === undefined || typeof cand === 'boolean') continue;
        if (typeof cand === 'string' && !cand.trim()) continue;
        const parsed = Number(cand);
        if (Number.isFinite(parsed)) {
          const truncVal = Math.trunc(parsed);
          if (truncVal > 0) {
            estStems = Math.max(1, Math.min(6, truncVal));
            break;
          }
        }
      }
      let sepDurSec = 30.0;
      let resolvedSepDur = false;
      for (const cand of [p.input_duration, p.upstream_duration, p.duration, p.estimated_duration]) {
        if (cand === null || cand === undefined || typeof cand === 'boolean') continue;
        if (typeof cand === 'number' && (!Number.isFinite(cand) || cand <= 0)) continue;
        if (typeof cand === 'string' && !cand.trim()) continue;
        const parsedDur = coerceDurationSec(cand, 0);
        if (parsedDur > 0) {
          sepDurSec = parsedDur;
          resolvedSepDur = true;
          break;
        }
      }
      if (
        !resolvedSepDur &&
        p.duration_ms !== null &&
        p.duration_ms !== undefined &&
        typeof p.duration_ms !== 'boolean' &&
        String(p.duration_ms).trim() !== ''
      ) {
        const msF = Number(p.duration_ms);
        if (Number.isFinite(msF) && msF > 0) {
          sepDurSec = msF / 1000.0;
        }
      }
      const durFactor = Math.max(0.5, sepDurSec / 30.0);
      return Math.round(baseUnit * estStems * durFactor * 10000) / 10000;
    } else if (
      isSa15 &&
      (['dubbing', 'dub', 'translate_dub'].includes(purposeA) || (!purposeA && hasDubbingConfig))
    ) {
      baseUnit *= 2.5;
    }
    const rawAudDur = p.duration || p.estimated_duration;
    if (rawAudDur !== undefined && rawAudDur !== null && String(rawAudDur).trim() !== '') {
      const audDur = coerceDurationSec(rawAudDur, 0);
      if (audDur > 30) {
        return Math.round(baseUnit * (audDur / 30.0) * 10000) / 10000;
      }
    }
    return Math.round(baseUnit * 10000) / 10000;
  }
  if (modality === 'image') {
    const size = String(p.size || p.resolution || '2K').toUpperCase();
    let unit = 0.25;
    if (mspec.includes('flash')) {
      unit = 0.16;
    } else if (size.includes('4K')) {
      unit = 0.35;
    } else if (size.includes('1K')) {
      unit = 0.18;
    }
    const seqOpt = p.sequential_image_generation_options || p.sequential_count;
    let mult = 1;
    if (typeof seqOpt === 'object' && seqOpt !== null && 'max_images' in seqOpt) {
      const rawMax = Number((seqOpt as Record<string, unknown>).max_images ?? 0);
      if (Number.isFinite(rawMax) && rawMax > 0) {
        mult = Math.max(1, Math.min(10, Math.trunc(rawMax)));
      }
    } else if (typeof seqOpt === 'number' && Number.isFinite(seqOpt)) {
      mult = Math.max(1, Math.min(10, Math.trunc(seqOpt)));
    }
    if (coerceParamBool(p.layer_decomposition)) {
      const isSr50 = isSeedream50ProModel(mspec) || isSeedream50FlashModel(mspec);
      const layerOpts =
        p.layer_decomposition_options &&
        typeof p.layer_decomposition_options === 'object' &&
        !Array.isArray(p.layer_decomposition_options)
          ? (p.layer_decomposition_options as Record<string, unknown>)
          : null;
      let ldEst: number | null = null;
      for (const cand of [layerOpts?.max_images, p.layer_max_images, p.max_images]) {
        if (cand === null || cand === undefined || typeof cand === 'boolean') continue;
        if (typeof cand === 'string' && !cand.trim()) continue;
        const parsed = Number(cand);
        if (Number.isFinite(parsed)) {
          const truncVal = Math.trunc(parsed);
          if (truncVal >= 2) {
            ldEst = Math.max(2, Math.min(100, truncVal));
            break;
          }
        }
      }
      const layerMult = isSr50 ? 17 : (ldEst ?? 10);
      mult = Math.max(mult, layerMult);
    }
    return Math.round(unit * mult * 10000) / 10000;
  }
  if (modality === 'video') {
    let resStr = String(p.resolution || '720p').trim().toLowerCase();
    const isHappyWan = mspec.includes('happywan') || mspec.startsWith('dashscope:');
    const hasExplicitDur =
      p.duration !== undefined && p.duration !== null && String(p.duration).trim() !== '';
    const rawAudioDur = p.audio_drive_duration || p.audio_duration || p.estimated_duration;
    const hasRawAudioDur =
      rawAudioDur !== undefined && rawAudioDur !== null && String(rawAudioDur).trim() !== '';
    const hasRefAudios = Array.isArray(p.reference_audios)
      ? p.reference_audios.length > 0
      : Boolean(p.reference_audios);
    const isAudioDrive = Boolean(
      coerceParamBool(p.audio_drive) ||
        coerceParamBool(p.has_slot_audio_drive) ||
        hasRefAudios ||
        hasRawAudioDur,
    );

    if (isHappyWan) {
      const isPrime = mspec.includes('prime');
      let dur = 5;
      if (hasExplicitDur) {
        const rawDStr = String(p.duration).trim().toLowerCase();
        dur =
          rawDStr === '-1' || rawDStr === 'auto' || rawDStr === 'adaptive'
            ? 5
            : Math.max(2, Math.min(45, coerceDurationSec(p.duration, 5)));
      } else if (hasRawAudioDur) {
        dur = Math.max(2, Math.min(45, coerceDurationSec(rawAudioDur, 5)));
      }
      const isDraftHw = coerceParamBool('is_draft' in p ? p.is_draft : p.draft);
      let rate = isPrime ? 0.9 : 0.6;
      if (isDraftHw || resStr === '480p') {
        rate = isPrime ? 0.45 : 0.3;
      } else if (resStr === '1080p' || resStr === '4k') {
        rate = isPrime ? 1.8 : 1.2;
      }
      return Math.round(rate * dur * 10000) / 10000;
    }

    const isFlashVid = mspec.includes('flash');
    const isSeedance20 = mspec.includes('seedance-2-0') || mspec.includes('seedance-2.0');
    const maxSeedanceDur = isSeedance20 ? 15 : 30;
    const hasDraftUpscale = Boolean(String(p.draft_task_id ?? '').trim());
    const isDraftFlag = coerceParamBool('is_draft' in p ? p.is_draft : p.draft);

    let dur = 5;
    if (hasExplicitDur) {
      dur = Math.max(4, Math.min(maxSeedanceDur, coerceDurationSec(p.duration, 5, 10)));
    } else if (hasRawAudioDur) {
      dur = Math.max(4, Math.min(maxSeedanceDur, coerceDurationSec(rawAudioDur, 5, 10)));
    }

    if (!hasDraftUpscale && ((isDraftFlag && !isSeedance20) || resStr === '480p')) {
      // Scale 480p / draft linearly at ¥0.20/s (5s = ¥1.0, 10s = ¥2.0, 30s = ¥6.0)
      let draftBase = 1.0 * (dur / 5.0);
      if (isAudioDrive) draftBase *= 1.15;
      return Math.round((isFlashVid ? draftBase * 0.6 : draftBase) * 10000) / 10000;
    }

    if (hasDraftUpscale && resStr !== '1080p' && resStr !== '4k') {
      resStr = '1080p';
    }

    let base: number;
    if (isFlashVid) {
      // Linear ¥0.30/s (5s = ¥1.5, 10s = ¥3.0, 30s = ¥9.0); Flash max resolution is 720p
      base = 0.3 * dur;
    } else if (dur >= 8) {
      // Linear ¥0.48/s (8s = ¥3.84, 10s = ¥4.8, 15s = ¥7.2, 30s = ¥14.4)
      base = 4.8 * (dur / 10.0);
    } else {
      // Linear ¥0.50/s (4s = ¥2.0, 5s = ¥2.5, 6s = ¥3.0, 7s = ¥3.5)
      base = 2.5 * (dur / 5.0);
    }

    if (!isFlashVid) {
      if (resStr === '4k') base *= 2.0;
      else if (resStr === '1080p') base *= 1.25;
    }
    if ('generate_audio' in p && !coerceParamBool(p.generate_audio)) {
      base *= 0.85;
    }
    if (isAudioDrive) {
      base *= 1.15;
    }
    return Math.round(base * 10000) / 10000;
  }
  return 0;
}
