import { AudioLines, Languages, Music, Split, Volume2 } from 'lucide-react';
import type { MediaQualityTier } from '@/config/agentPreferences';
import { coerceParamBool } from '@/lib/mediaParams';
export {
  AGENT_MODEL_OPTIONS,
  AGENT_THINKING_OPTIONS,
  type AgentModelOption,
  type AgentModelSpec,
  type AgentThinkingOption,
  DEFAULT_AGENT_MODEL,
  DEFAULT_AGENT_THINKING,
  DEFAULT_AGENT_WEB_SEARCH,
  DEFAULT_MEDIA_QUALITY_TIER,
  type DeepSeekThinkingEffort,
  isAgentProviderConfigured,
  isVolcengineAgentModel,
  MEDIA_QUALITY_TIER_OPTIONS,
  type MediaQualityTier,
  type MediaQualityTierOption,
  normalizeMediaQualityTier,
} from '@/config/agentPreferences';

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
  provider: 'volcengine' | 'dashscope';
  resolutions: readonly ImageResolution[];
  maxImages: number;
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
  {
    id: 'dashscope:qwen-image-3.0-pro',
    label: 'Qwen-Image 3.0 Pro',
    tags: ['中英文字排版', '4.5K 长提示词 · 2K', '百炼'],
    accent: 'studio',
  },
  {
    id: 'dashscope:wan2.7-image-pro',
    label: 'Wan 2.7 Image Pro',
    tags: ['写实摄影 / 多图', '最高 4K · 组图', '百炼'],
    accent: 'pro',
  },
];

export function isQwenImage30ProModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('qwen-image-3.0') ||
    low.includes('qwen-image-3-0') ||
    low.includes('qwenimage3.0') ||
    low.includes('qwenimage-3') ||
    low === 'qwen-image' ||
    low === 'dashscope:qwen-image'
  );
}

export function isWan27ImageProModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('wan2.7-image') ||
    low.includes('wan-2.7-image') ||
    low.includes('wan2-7-image') ||
    low.includes('wan-2-7-image') ||
    low.includes('wan27-image') ||
    low === 'wan2.7' ||
    low === 'wan-2.7'
  );
}

export function isDashScopeImageModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase();
  return (
    isQwenImage30ProModel(rawModel) ||
    isWan27ImageProModel(rawModel) ||
    low.startsWith('dashscope:') ||
    low.startsWith('bailian:')
  );
}

export function isSeedream50ProModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (isDashScopeImageModel(rawModel)) return false;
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
  if (isDashScopeImageModel(rawModel)) return false;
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
  if (isQwenImage30ProModel(canonical)) {
    return {
      provider: 'dashscope',
      resolutions: ['1K', '2K'],
      maxImages: 3,
      maxLayers: 0,
      supportsLayerOptions: false,
      supportsT2RGBA: false,
      supportsRgbCutout: false,
      supportsFastOptimize: false,
    };
  }
  if (isWan27ImageProModel(canonical)) {
    return {
      provider: 'dashscope',
      resolutions: ['1K', '2K', '4K'],
      maxImages: 4,
      maxLayers: 0,
      supportsLayerOptions: false,
      supportsT2RGBA: false,
      supportsRgbCutout: false,
      supportsFastOptimize: false,
    };
  }
  if (isSeedream50ProModel(canonical)) {
    return {
      provider: 'volcengine',
      resolutions: ['1K', '1.5K', '2K'],
      maxImages: 10,
      maxLayers: 16,
      supportsLayerOptions: false,
      supportsT2RGBA: false,
      supportsRgbCutout: false,
      supportsFastOptimize: true,
    };
  }
  if (isSeedream50FlashModel(canonical)) {
    return {
      provider: 'volcengine',
      resolutions: ['1K', '1.5K', '2K'],
      maxImages: 10,
      maxLayers: 16,
      supportsLayerOptions: false,
      supportsT2RGBA: false,
      supportsRgbCutout: false,
      supportsFastOptimize: false,
    };
  }
  return {
    provider: 'volcengine',
    resolutions: ['1K', '1.5K', '2K', '4K'],
    maxImages: 10,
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
  if ((norm === '4K' || norm === '1.5K') && caps.resolutions.includes('2K')) {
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
export type VideoResolution = '480p' | '720p' | '768p' | '1080p' | '2k' | '4k';
export type VideoMode = 'first_last' | 'reference' | 'edit' | 'extend';

export const VIDEO_RESOLUTIONS: readonly VideoResolution[] = [
  '480p',
  '720p',
  '768p',
  '1080p',
  '2k',
  '4k',
] as const;
export const VIDEO_DURATIONS = [4, 5, 6, 7, 8, 9, 10, 11, 12] as const;
export const SEEDANCE_25_VIDEO_DURATIONS = [4, 5, 8, 10, 12, 15, 20, 30] as const;
export const SEEDANCE_20_VIDEO_DURATIONS = [4, 5, 6, 8, 10, 12, 15] as const;
export const HAPPYWAN_VIDEO_DURATIONS = [2, 5, 8, 10, 15, 20, 30, 45] as const;
export const WAN30_VIDEO_DURATIONS = [2, 5, 8, 10, 15, 20, 30] as const;
export const HAILUO_23_VIDEO_DURATIONS = [6, 10] as const;
export const KLING_V3_VIDEO_DURATIONS = [3, 5, 8, 10, 12, 15] as const;
export const KLING_45_VIDEO_DURATIONS = [3, 5, 10, 15, 20, 30, 45] as const;

const ALL_VIDEO_RATIOS: readonly VideoRatio[] = [
  '16:9',
  '4:3',
  '1:1',
  '3:4',
  '9:16',
  '21:9',
  'adaptive',
] as const;
const KLING_VIDEO_RATIOS: readonly VideoRatio[] = ['16:9', '9:16', '1:1'] as const;

export interface VideoModelMeta {
  id: string;
  label: string;
  tags: string[];
  accent: 'pro' | 'flash' | 'classic' | 'happywan' | 'prime';
}

export interface VideoModelCapabilities {
  provider?: 'volcengine' | 'dashscope' | 'minimax' | 'kling';
  resolutions: readonly VideoResolution[];
  minDuration: number;
  maxDuration: number;
  discreteDurations?: readonly number[];
  allowedRatios?: readonly VideoRatio[];
  requiresPrompt?: boolean;
  isAudioDrivenLipSync?: boolean;
  supportsAudioGenerate?: boolean;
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
    id: 'volcengine:doubao-seedance-2-6-261215',
    label: 'Seedance 2.6',
    tags: ['新一代旗舰 30图/10视/10音', '4~30s · 720p~4K', '编辑/延长'],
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
    id: 'dashscope:wan3.0-video',
    label: '万相 Wan 3.0',
    tags: ['阿里百炼', '2~30s · 10图/5视/5音', '全模态参考'],
    accent: 'happywan',
  },
  {
    id: 'dashscope:wan3.0-video-prime',
    label: '万相 Wan 3.0 Prime',
    tags: ['阿里百炼 · 优速版', '2~30s · 10图/5视/5音', '全模态参考'],
    accent: 'prime',
  },
  {
    id: 'dashscope:wan2.2-s2v',
    label: '万相 Wan 2.2 数字人口型',
    tags: ['人像口型专精', '1图+1音 ≤20s', '480p/720p'],
    accent: 'happywan',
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
  {
    id: 'minimax:MiniMax-H3',
    label: '海螺 MiniMax H3',
    tags: ['多模态参考', '4~15s · 最高 2K', '原生音画'],
    accent: 'pro',
  },
  {
    id: 'minimax:MiniMax-Hailuo-2.3',
    label: '海螺 Hailuo 2.3',
    tags: ['细腻微表情', '6s/10s · 768p/1080p', 'MiniMax'],
    accent: 'classic',
  },
  {
    id: 'minimax:MiniMax-Hailuo-2.3-Fast',
    label: '海螺 Hailuo 2.3 Fast',
    tags: ['极速高性价比', '6s/10s · 快速试镜', 'MiniMax'],
    accent: 'flash',
  },
  {
    id: 'kling:kling-v3',
    label: '可灵 Kling 3.0',
    tags: ['高动态肢体动作', '3~15s · 720p/1080p', '原生音效'],
    accent: 'pro',
  },
  {
    id: 'kling:kling-v3-omni',
    label: '可灵 Kling 3.0 Omni',
    tags: ['多主体/视频参考', '3~15s · Omni', '可灵'],
    accent: 'classic',
  },
  {
    id: 'kling:kling-4.5-preview',
    label: '可灵 Kling 4.5 Preview',
    tags: ['最长 45s 长叙事', '480p样片 / 1080p正片', '16K长脚本'],
    accent: 'prime',
  },
];

export function isHappyWanVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return low.includes('happywan') || low.includes('happy-wan');
}

export function isWan30VideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('wan3.0') ||
    low.includes('wan-3.0') ||
    low.includes('wan3-0') ||
    low.includes('wan-3-0') ||
    low.includes('wan30')
  );
}

export function isWan22S2vModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  const bare = low.includes(':') ? low.split(':').slice(1).join(':') : low;
  return (
    low.includes('wan2.2-s2v') ||
    low.includes('wan-2.2-s2v') ||
    low.includes('wan2-2-s2v') ||
    low.includes('wan-2-2-s2v') ||
    low.includes('wan22-s2v') ||
    low.includes('wan-s2v') ||
    bare === 's2v'
  );
}

export function isDashScopeVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase();
  if (
    isQwenImage30ProModel(rawModel) ||
    isWan27ImageProModel(rawModel) ||
    isQwen3TtsVcModel(rawModel) ||
    isCosyVoiceAudioModel(rawModel) ||
    low.includes('qwen3.8-omni')
  ) {
    return false;
  }
  return (
    isHappyWanVideoModel(rawModel) ||
    isWan30VideoModel(rawModel) ||
    isWan22S2vModel(rawModel) ||
    low.startsWith('dashscope:') ||
    low.startsWith('bailian:')
  );
}

export function isMiniMaxH3Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    compact.includes('minimax-h3') ||
    compact.includes('hailuo-h3') ||
    bare === 'h3'
  );
}

export function isMiniMaxHailuo23FastModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.includes('hailuo-2.3-fast') ||
    compact.includes('hailuo-2-3-fast') ||
    compact.includes('hailuo2.3-fast') ||
    compact.includes('hailuo23-fast')
  );
}

export function isMiniMaxHailuo23Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.includes('hailuo-2.3') ||
    compact.includes('hailuo-2-3') ||
    compact.includes('hailuo2.3') ||
    compact.includes('hailuo23')
  );
}

export function isMiniMaxVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase();
  if (
    isMiniMaxSpeechModel(rawModel) ||
    isMiniMaxMusicModel(rawModel) ||
    isMiniMaxM4Model(rawModel)
  ) {
    return false;
  }
  return (
    isMiniMaxH3Model(rawModel) ||
    isMiniMaxHailuo23Model(rawModel) ||
    low.startsWith('minimax:') ||
    low.startsWith('hailuo:')
  );
}

export function isKlingOmniVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return compact.includes('kling') && compact.includes('omni');
}

export function isKling45VideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.includes('kling-4.5') ||
    compact.includes('kling-4-5') ||
    compact.includes('kling-v4.5') ||
    compact.includes('kling-v4-5') ||
    compact.includes('kling4.5') ||
    compact.includes('kling45')
  );
}

export function isKlingVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.startsWith('kling:') ||
    compact.includes('kling-v3') ||
    compact.includes('kling-3') ||
    compact.includes('kling3') ||
    isKlingOmniVideoModel(rawModel) ||
    isKling45VideoModel(rawModel)
  );
}

export function isKeyframeOnlyVideoModel(rawModel?: unknown): boolean {
  const canonical = resolveCanonicalNodeModel('video', rawModel);
  return (
    isMiniMaxHailuo23Model(canonical) ||
    (isKlingVideoModel(canonical) && !isKlingOmniVideoModel(canonical))
  );
}

export function isSeedance26Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    low.includes('doubao-seedance-2-6') ||
    low.includes('doubao-seedance-2.6') ||
    low.includes('seedance-2-6') ||
    low.includes('seedance-2.6') ||
    low.includes('seedance2.6') ||
    low.includes('seedance26')
  );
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
  if (
    isDashScopeVideoModel(rawModel) ||
    isMiniMaxVideoModel(rawModel) ||
    isKlingVideoModel(rawModel) ||
    isSeedance26Model(rawModel) ||
    isSeedance25FlashModel(rawModel) ||
    isSeedance20Model(rawModel)
  ) {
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

export function isSeedanceFlagshipModel(rawModel?: unknown): boolean {
  return isSeedance25FlagshipModel(rawModel) || isSeedance26Model(rawModel);
}

export function isSeedanceVideoModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (
    isDashScopeVideoModel(rawModel) ||
    isMiniMaxVideoModel(rawModel) ||
    isKlingVideoModel(rawModel)
  ) {
    return false;
  }
  const low = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    isSeedance25FlagshipModel(rawModel) ||
    isSeedance26Model(rawModel) ||
    isSeedance25FlashModel(rawModel) ||
    isSeedance20Model(rawModel) ||
    low.startsWith('volcengine:') ||
    low.startsWith('ark:') ||
    low.startsWith('ep-') ||
    low.includes('seedance')
  );
}

export function getVideoModelCapabilities(rawModel?: unknown): VideoModelCapabilities {
  const canonical = resolveCanonicalNodeModel('video', rawModel);
  if (isWan22S2vModel(canonical)) {
    return {
      provider: 'dashscope',
      resolutions: ['480p', '720p'],
      minDuration: 1,
      maxDuration: 20,
      allowedRatios: ['adaptive'],
      requiresPrompt: false,
      isAudioDrivenLipSync: true,
      supportsAudioGenerate: false,
      supportsAdaptiveDuration: true,
      supportsDraft: false,
      supportsMov: false,
      supportsWebSearch: false,
      supportsEditExtend: false,
      maxImages: 1,
      maxVideos: 0,
      maxAudios: 1,
      maxTotalRefs: 2,
      allowsPureAudio: true,
    };
  }
  if (isWan30VideoModel(canonical)) {
    return {
      provider: 'dashscope',
      resolutions: ['480p', '720p', '1080p'],
      minDuration: 2,
      maxDuration: 30,
      allowedRatios: ALL_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: true,
      supportsAdaptiveDuration: true,
      supportsDraft: false,
      supportsMov: false,
      supportsWebSearch: false,
      supportsEditExtend: true,
      maxImages: 10,
      maxVideos: 5,
      maxAudios: 5,
      maxTotalRefs: 20,
      allowsPureAudio: true,
    };
  }
  if (isHappyWanVideoModel(canonical)) {
    return {
      provider: 'dashscope',
      resolutions: ['480p', '720p', '1080p'],
      minDuration: 2,
      maxDuration: 45,
      allowedRatios: ALL_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: true,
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
  if (isMiniMaxH3Model(canonical)) {
    return {
      provider: 'minimax',
      resolutions: ['480p', '768p', '2k'],
      minDuration: 4,
      maxDuration: 15,
      allowedRatios: ALL_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: true,
      supportsAdaptiveDuration: false,
      supportsDraft: false,
      supportsMov: false,
      supportsWebSearch: false,
      supportsEditExtend: false,
      maxImages: 4,
      maxVideos: 1,
      maxAudios: 1,
      maxTotalRefs: 6,
      allowsPureAudio: true,
    };
  }
  if (isMiniMaxHailuo23Model(canonical)) {
    return {
      provider: 'minimax',
      resolutions: ['768p', '1080p'],
      minDuration: 6,
      maxDuration: 10,
      discreteDurations: HAILUO_23_VIDEO_DURATIONS,
      allowedRatios: ALL_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: false,
      supportsAdaptiveDuration: false,
      supportsDraft: false,
      supportsMov: false,
      supportsWebSearch: false,
      supportsEditExtend: false,
      maxImages: 1,
      maxVideos: 0,
      maxAudios: 0,
      maxTotalRefs: 1,
      allowsPureAudio: false,
    };
  }
  if (isKling45VideoModel(canonical)) {
    return {
      provider: 'kling',
      resolutions: ['480p', '1080p'],
      minDuration: 3,
      maxDuration: 45,
      allowedRatios: KLING_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: true,
      supportsAdaptiveDuration: false,
      supportsDraft: false,
      supportsMov: false,
      supportsWebSearch: false,
      supportsEditExtend: false,
      maxImages: 2,
      maxVideos: 0,
      maxAudios: 0,
      maxTotalRefs: 2,
      allowsPureAudio: false,
    };
  }
  if (isKlingOmniVideoModel(canonical)) {
    return {
      provider: 'kling',
      resolutions: ['720p', '1080p'],
      minDuration: 3,
      maxDuration: 15,
      allowedRatios: KLING_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: true,
      supportsAdaptiveDuration: false,
      supportsDraft: false,
      supportsMov: false,
      supportsWebSearch: false,
      supportsEditExtend: false,
      maxImages: 7,
      maxVideos: 1,
      maxAudios: 0,
      maxTotalRefs: 8,
      allowsPureAudio: false,
    };
  }
  if (isKlingVideoModel(canonical)) {
    return {
      provider: 'kling',
      resolutions: ['720p', '1080p'],
      minDuration: 3,
      maxDuration: 15,
      allowedRatios: KLING_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: true,
      supportsAdaptiveDuration: false,
      supportsDraft: false,
      supportsMov: false,
      supportsWebSearch: false,
      supportsEditExtend: false,
      maxImages: 2,
      maxVideos: 0,
      maxAudios: 0,
      maxTotalRefs: 2,
      allowsPureAudio: false,
    };
  }
  if (isSeedance26Model(canonical)) {
    return {
      provider: 'volcengine',
      resolutions: ['720p', '1080p', '4k'],
      minDuration: 4,
      maxDuration: 30,
      allowedRatios: ALL_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: true,
      supportsAdaptiveDuration: true,
      supportsDraft: false,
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
  if (isSeedance25FlashModel(canonical)) {
    return {
      provider: 'volcengine',
      resolutions: ['480p', '720p'],
      minDuration: 4,
      maxDuration: 30,
      allowedRatios: ALL_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: true,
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
      provider: 'volcengine',
      resolutions: ['480p', '720p', '1080p', '4k'],
      minDuration: 4,
      maxDuration: 15,
      allowedRatios: ALL_VIDEO_RATIOS,
      requiresPrompt: true,
      isAudioDrivenLipSync: false,
      supportsAudioGenerate: true,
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
    provider: 'volcengine',
    resolutions: ['480p', '720p', '1080p', '4k'],
    minDuration: 4,
    maxDuration: 30,
    allowedRatios: ALL_VIDEO_RATIOS,
    requiresPrompt: true,
    isAudioDrivenLipSync: false,
    supportsAudioGenerate: true,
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

const VIDEO_RESOLUTION_HEIGHT_RANK: Record<VideoResolution, number> = {
  '480p': 480,
  '720p': 720,
  '768p': 768,
  '1080p': 1080,
  '2k': 1440,
  '4k': 2160,
};

function normalizeVideoResolutionToken(raw: unknown): VideoResolution | null {
  const s = String(raw ?? '').trim().toLowerCase();
  if (!s) return null;
  if (s === '480p' || s === '480') return '480p';
  if (s === '720p' || s === '720') return '720p';
  if (s === '768p' || s === '768') return '768p';
  if (s === '1080p' || s === '1080') return '1080p';
  if (s === '2k' || s === '1440p' || s === '1440') return '2k';
  if (s === '4k' || s === '2160p' || s === '2160') return '4k';
  return null;
}

export function clampVideoResolutionForModel(
  rawRes: unknown,
  rawModel?: unknown,
  fallback: VideoResolution = '720p',
): VideoResolution {
  const caps = getVideoModelCapabilities(rawModel);
  const parsed = normalizeVideoResolutionToken(rawRes);
  if (isKling45VideoModel(rawModel)) {
    if (parsed === '480p' || (!parsed && fallback === '480p')) {
      return '480p';
    }
    return '1080p';
  }
  if (parsed && caps.resolutions.includes(parsed)) {
    return parsed;
  }
  const targetRes = parsed ?? (caps.resolutions.includes(fallback) ? fallback : fallback);
  if (caps.resolutions.includes(targetRes)) {
    return targetRes;
  }
  const targetRank = VIDEO_RESOLUTION_HEIGHT_RANK[targetRes];
  let best = caps.resolutions[0];
  let bestDiff = Math.abs(VIDEO_RESOLUTION_HEIGHT_RANK[best] - targetRank);
  for (let i = 1; i < caps.resolutions.length; i += 1) {
    const cand = caps.resolutions[i];
    const diff = Math.abs(VIDEO_RESOLUTION_HEIGHT_RANK[cand] - targetRank);
    if (diff < bestDiff) {
      best = cand;
      bestDiff = diff;
    }
  }
  return best;
}

function snapVideoDurationForCaps(
  rounded: number,
  caps: VideoModelCapabilities,
  rawModel?: unknown,
  rawResolution?: unknown,
): number {
  const effRes =
    rawResolution !== undefined && rawResolution !== null && String(rawResolution).trim() !== ''
      ? clampVideoResolutionForModel(rawResolution, rawModel)
      : undefined;
  if (isMiniMaxHailuo23Model(rawModel) && effRes === '1080p') {
    return 6;
  }
  const clamped = Math.min(caps.maxDuration, Math.max(caps.minDuration, rounded));
  if (caps.discreteDurations && caps.discreteDurations.length > 0) {
    let best = caps.discreteDurations[0];
    let bestDiff = Math.abs(best - clamped);
    for (let i = 1; i < caps.discreteDurations.length; i += 1) {
      const cand = caps.discreteDurations[i];
      const diff = Math.abs(cand - clamped);
      if (diff < bestDiff) {
        best = cand;
        bestDiff = diff;
      }
    }
    return best;
  }
  return clamped;
}

export function clampVideoDurationForModel(
  rawDur: unknown,
  rawModel?: unknown,
  rawResolution?: unknown,
): number {
  const caps = getVideoModelCapabilities(rawModel);
  const effRes =
    rawResolution !== undefined && rawResolution !== null && String(rawResolution).trim() !== ''
      ? clampVideoResolutionForModel(rawResolution, rawModel)
      : undefined;
  if (isMiniMaxHailuo23Model(rawModel) && effRes === '1080p') {
    return 6;
  }
  const defaultDur =
    caps.discreteDurations && caps.discreteDurations.length > 0
      ? caps.discreteDurations[0]
      : Math.min(caps.maxDuration, Math.max(caps.minDuration, 5));
  if (rawDur === null || rawDur === undefined || typeof rawDur === 'boolean') {
    return defaultDur;
  }
  if (typeof rawDur === 'number') {
    if (!Number.isFinite(rawDur)) return defaultDur;
    const rounded = Math.round(rawDur);
    if (rounded === -1) {
      return caps.supportsAdaptiveDuration ? -1 : defaultDur;
    }
    return snapVideoDurationForCaps(rounded, caps, rawModel, rawResolution);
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
  return snapVideoDurationForCaps(rounded, caps, rawModel, rawResolution);
}

export function getVideoDurationPresetsForModel(
  rawModel?: unknown,
  rawResolution?: unknown,
): readonly number[] {
  const canonical = resolveCanonicalNodeModel('video', rawModel);
  if (isWan22S2vModel(canonical)) return [];
  if (isMiniMaxHailuo23Model(canonical)) {
    const effRes =
      rawResolution !== undefined && rawResolution !== null && String(rawResolution).trim() !== ''
        ? clampVideoResolutionForModel(rawResolution, canonical)
        : undefined;
    return effRes === '1080p' ? [6] : HAILUO_23_VIDEO_DURATIONS;
  }
  if (isKling45VideoModel(canonical)) return KLING_45_VIDEO_DURATIONS;
  if (isKlingVideoModel(canonical)) return KLING_V3_VIDEO_DURATIONS;
  if (isMiniMaxH3Model(canonical)) return SEEDANCE_20_VIDEO_DURATIONS;
  if (isHappyWanVideoModel(canonical)) return HAPPYWAN_VIDEO_DURATIONS;
  if (isWan30VideoModel(canonical)) return WAN30_VIDEO_DURATIONS;
  if (isSeedance20Model(canonical)) return SEEDANCE_20_VIDEO_DURATIONS;
  return SEEDANCE_25_VIDEO_DURATIONS;
}

export function clampVideoRatioForModel(
  rawRatio: unknown,
  rawModel?: unknown,
  fallback: VideoRatio = '16:9',
): VideoRatio {
  const caps = getVideoModelCapabilities(rawModel);
  const allowed = caps.allowedRatios && caps.allowedRatios.length > 0 ? caps.allowedRatios : ALL_VIDEO_RATIOS;
  const spec = getVideoRatioSpec(rawRatio).ratio;
  if (allowed.includes(spec)) return spec;
  if (allowed.includes(fallback)) return fallback;
  return allowed[0];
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
export type AudioProviderKind = 'volcengine' | 'dashscope' | 'minimax';

export interface AudioModelMeta {
  id: string;
  label: string;
  tags: string[];
  provider?: AudioProviderKind;
  isVoiceClone?: boolean;
  recommended?: boolean;
}

export interface AudioModelCapabilities {
  provider: AudioProviderKind;
  isVoiceClone: boolean;
  supportsMusic: boolean;
  supportsSfx: boolean;
  supportsVoice: boolean;
  supportsDubbing: boolean;
  supportsSeparate: boolean;
  supportsVideoRef: boolean;
  supportsImageRef: boolean;
  supportsPresetVoices: boolean;
  maxAudioRefs: number;
  requiresSpeakerSlot: boolean;
  requiresDashscopeEndpoint: boolean;
  minRefDurationSec?: number;
  maxRefDurationSec?: number;
}

export const AUDIO_MODELS: AudioModelMeta[] = [
  {
    id: 'volcengine:seed-audio-1.0',
    label: 'Seed Audio 1.0',
    tags: ['含人声歌曲/配乐/音效', '豆包语音', '最长 2min'],
    provider: 'volcengine',
    isVoiceClone: false,
  },
  {
    id: 'volcengine:doubao-seed-audio-1-5-261128',
    label: 'Seed Audio 1.5',
    tags: ['配音/纯配乐/音效', '最长 6min', '分轨/视频翻配'],
    provider: 'volcengine',
    isVoiceClone: false,
  },
  {
    id: 'dashscope:cosyvoice-v3-flash',
    label: 'CosyVoice v3 Flash',
    tags: ['百炼高保真复刻 · 首选', '极速低价', '3~20s参考'],
    provider: 'dashscope',
    isVoiceClone: true,
    recommended: true,
  },
  {
    id: 'dashscope:cosyvoice-v3-plus',
    label: 'CosyVoice v3 Plus',
    tags: ['百炼专业声音复刻', '细腻情感', '3~20s参考'],
    provider: 'dashscope',
    isVoiceClone: true,
  },
  {
    id: 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    label: 'Qwen3-TTS 声音复刻',
    tags: ['百炼实时复刻', '多语种', '3~20s参考'],
    provider: 'dashscope',
    isVoiceClone: true,
  },
  {
    id: 'volcengine:seed-icl-2.0',
    label: '豆包声音复刻 2.0 (ICL)',
    tags: ['火山语音', 'S_... 专属槽位', '10次训练额度'],
    provider: 'volcengine',
    isVoiceClone: true,
  },
  {
    id: 'minimax:speech-2.8-hd',
    label: 'MiniMax Speech 2.8 HD',
    tags: ['广播剧级情绪配音', '语气词 / 停顿标签', 'MiniMax'],
    provider: 'minimax',
    isVoiceClone: false,
  },
  {
    id: 'minimax:speech-2.8-turbo',
    label: 'MiniMax Speech 2.8 Turbo',
    tags: ['极速情绪配音', '高性价比', 'MiniMax'],
    provider: 'minimax',
    isVoiceClone: false,
  },
  {
    id: 'minimax:music-3.0',
    label: 'MiniMax Music 3.0',
    tags: ['完整歌曲 / 纯配乐', '支持结构化歌词', '仅限存量老号'],
    provider: 'minimax',
    isVoiceClone: false,
  },
];

export function isMiniMaxSpeechTurboModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('speech-2.8-turbo') ||
    bare.startsWith('speech-2-8-turbo') ||
    bare.startsWith('speech2.8-turbo') ||
    bare.includes('speech-2.8-turbo') ||
    bare.includes('speech-2-8-turbo')
  );
}

export function isMiniMaxSpeechHdModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (isMiniMaxSpeechTurboModel(rawModel)) return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('speech-2.8-hd') ||
    bare.startsWith('speech-2-8-hd') ||
    bare.startsWith('speech2.8-hd') ||
    bare === 'speech-2.8' ||
    bare === 'speech-2-8' ||
    bare.includes('speech-2.8-hd')
  );
}

export function isMiniMaxSpeechModel(rawModel?: unknown): boolean {
  return isMiniMaxSpeechHdModel(rawModel) || isMiniMaxSpeechTurboModel(rawModel);
}

export function isMiniMaxMusicModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare === 'music-3.0' ||
    bare === 'music-3-0' ||
    bare === 'music3.0' ||
    bare === 'music-3' ||
    bare === 'minimax-music-3.0' ||
    bare === 'minimax-music' ||
    bare.includes('music-3.0') ||
    bare.includes('music-3-0')
  );
}

export function isQwen3TtsVcModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('qwen3-tts-vc') ||
    bare.startsWith('qwen-tts-vc') ||
    bare === 'qwen3-tts' ||
    bare === 'qwen-vc' ||
    bare.includes('qwen3-tts-vc')
  );
}

export function isCosyVoiceV3FlashModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('cosyvoice-v3-flash') ||
    bare === 'cosyvoice-flash' ||
    bare === 'cosyvoice3-flash' ||
    bare.includes('cosyvoice-v3-flash')
  );
}

export function isCosyVoiceV3PlusModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  if (isCosyVoiceV3FlashModel(rawModel)) return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare.startsWith('cosyvoice-v3-plus') ||
    bare === 'cosyvoice-v3' ||
    bare === 'cosyvoice-plus' ||
    bare === 'cosyvoice3-plus' ||
    bare.includes('cosyvoice-v3')
  );
}

export function isCosyVoiceAudioModel(rawModel?: unknown): boolean {
  return isCosyVoiceV3PlusModel(rawModel) || isCosyVoiceV3FlashModel(rawModel);
}

export function isVolcengineIcl20Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  if (!compact) return false;
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return (
    bare === 'seed-icl-2.0' ||
    bare === 'seed-icl-2-0' ||
    bare === 'seed-icl' ||
    bare === 'icl-2.0' ||
    bare === 'icl-2-0' ||
    bare === 'icl2.0' ||
    bare === 'icl2' ||
    bare.includes('seed-icl-2') ||
    bare.includes('doubao-icl-2')
  );
}

export function isVoiceCloneAudioModel(rawModel?: unknown): boolean {
  return (
    isQwen3TtsVcModel(rawModel) ||
    isCosyVoiceV3PlusModel(rawModel) ||
    isCosyVoiceV3FlashModel(rawModel) ||
    isVolcengineIcl20Model(rawModel)
  );
}

export function getAudioModelCapabilities(rawModel?: unknown): AudioModelCapabilities {
  const canonical = resolveCanonicalNodeModel('audio', rawModel);
  if (isMiniMaxSpeechModel(canonical)) {
    return {
      provider: 'minimax',
      isVoiceClone: false,
      supportsMusic: false,
      supportsSfx: false,
      supportsVoice: true,
      supportsDubbing: false,
      supportsSeparate: false,
      supportsVideoRef: false,
      supportsImageRef: false,
      supportsPresetVoices: true,
      maxAudioRefs: 0,
      requiresSpeakerSlot: false,
      requiresDashscopeEndpoint: false,
    };
  }
  if (isMiniMaxMusicModel(canonical)) {
    return {
      provider: 'minimax',
      isVoiceClone: false,
      supportsMusic: true,
      supportsSfx: false,
      supportsVoice: false,
      supportsDubbing: false,
      supportsSeparate: false,
      supportsVideoRef: false,
      supportsImageRef: false,
      supportsPresetVoices: false,
      maxAudioRefs: 0,
      requiresSpeakerSlot: false,
      requiresDashscopeEndpoint: false,
    };
  }
  if (isQwen3TtsVcModel(canonical) || isCosyVoiceAudioModel(canonical)) {
    return {
      provider: 'dashscope',
      isVoiceClone: true,
      supportsMusic: false,
      supportsSfx: false,
      supportsVoice: true,
      supportsDubbing: false,
      supportsSeparate: false,
      supportsVideoRef: false,
      supportsImageRef: false,
      supportsPresetVoices: false,
      maxAudioRefs: 1,
      requiresSpeakerSlot: false,
      requiresDashscopeEndpoint: false,
      minRefDurationSec: 3,
      maxRefDurationSec: 20,
    };
  }
  if (isVolcengineIcl20Model(canonical)) {
    return {
      provider: 'volcengine',
      isVoiceClone: true,
      supportsMusic: false,
      supportsSfx: false,
      supportsVoice: true,
      supportsDubbing: false,
      supportsSeparate: false,
      supportsVideoRef: false,
      supportsImageRef: false,
      supportsPresetVoices: false,
      maxAudioRefs: 1,
      requiresSpeakerSlot: true,
      requiresDashscopeEndpoint: false,
      minRefDurationSec: 3,
      maxRefDurationSec: 20,
    };
  }
  if (isSeedAudio15Model(canonical)) {
    return {
      provider: 'volcengine',
      isVoiceClone: false,
      supportsMusic: true,
      supportsSfx: true,
      supportsVoice: true,
      supportsDubbing: true,
      supportsSeparate: true,
      supportsVideoRef: true,
      supportsImageRef: true,
      supportsPresetVoices: true,
      maxAudioRefs: 6,
      requiresSpeakerSlot: false,
      requiresDashscopeEndpoint: false,
    };
  }
  return {
    provider: 'volcengine',
    isVoiceClone: false,
    supportsMusic: true,
    supportsSfx: true,
    supportsVoice: true,
    supportsDubbing: false,
    supportsSeparate: false,
    supportsVideoRef: false,
    supportsImageRef: true,
    supportsPresetVoices: true,
    maxAudioRefs: 3,
    requiresSpeakerSlot: false,
    requiresDashscopeEndpoint: false,
  };
}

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
  provider?: 'volcengine' | 'minimax';
}

export const AUDIO_VOICE_OPTIONS: AudioVoiceOption[] = [
  { id: 'auto', label: '智能匹配音色', desc: '根据提示词自动选择最佳音色' },
  {
    id: 'zh_female_warm',
    label: '温柔女声 (Vivi 2.0)',
    desc: '自然亲切旁白与品牌叙述',
    provider: 'volcengine',
  },
  {
    id: 'zh_male_narration',
    label: '磁性男声 (云舟 2.0)',
    desc: '纪录片与电影感深沉解说',
    provider: 'volcengine',
  },
  {
    id: 'zh_youth_energetic',
    label: '活力青年 (小天 2.0)',
    desc: '节奏明快短视频与广告配音',
    provider: 'volcengine',
  },
  {
    id: 'zh_female_sweet',
    label: '甜美桃子 2.0',
    desc: '清新甜美角色与短视频配音',
    provider: 'volcengine',
  },
];

export const MINIMAX_AUDIO_VOICE_OPTIONS: AudioVoiceOption[] = [
  { id: 'auto', label: '智能匹配音色', desc: '默认选用温暖闺蜜自然中文声线' },
  {
    id: 'Chinese (Mandarin)_Warm_Bestie',
    label: '温暖闺蜜',
    desc: '亲切自然日常叙事与情感对白',
    provider: 'minimax',
  },
  {
    id: 'Chinese (Mandarin)_News_Anchor',
    label: '新闻女声',
    desc: '标准端庄资讯播报与正式旁白',
    provider: 'minimax',
  },
  {
    id: 'Chinese (Mandarin)_Reliable_Executive',
    label: '沉稳高管',
    desc: '成熟磁性商业解说与纪录片旁白',
    provider: 'minimax',
  },
  {
    id: 'Chinese (Mandarin)_Wise_Women',
    label: '知性女声',
    desc: '温和知性故事讲述与知识科普',
    provider: 'minimax',
  },
  {
    id: 'Chinese (Mandarin)_Gentle_Senior',
    label: '温柔学长',
    desc: '清澈柔和青年男声与角色对白',
    provider: 'minimax',
  },
  {
    id: 'male-qn-qingse',
    label: '青涩青年',
    desc: '阳光少年感角色与漫剧男主配音',
    provider: 'minimax',
  },
  {
    id: 'male-qn-jingying',
    label: '精英青年',
    desc: '干练清朗都市青年与广告旁白',
    provider: 'minimax',
  },
  {
    id: 'female-tianmei',
    label: '甜美女声',
    desc: '灵动甜美少女角色与短视频配音',
    provider: 'minimax',
  },
  {
    id: 'female-chengshu',
    label: '成熟御姐',
    desc: '气场饱满成熟女声与广播剧角色',
    provider: 'minimax',
  },
];

export const ALL_AUDIO_VOICE_OPTIONS: AudioVoiceOption[] = [
  ...AUDIO_VOICE_OPTIONS,
  ...MINIMAX_AUDIO_VOICE_OPTIONS.filter((v) => v.id !== 'auto'),
];

export function getVoiceOptionsForAudioModel(rawModel?: unknown): AudioVoiceOption[] {
  const canonical = resolveCanonicalNodeModel('audio', rawModel);
  if (isMiniMaxSpeechModel(canonical)) {
    return MINIMAX_AUDIO_VOICE_OPTIONS;
  }
  if (isMiniMaxMusicModel(canonical) || isVoiceCloneAudioModel(canonical)) {
    return [];
  }
  return AUDIO_VOICE_OPTIONS;
}

export function getVoicePresetProvider(voiceId?: unknown): 'volcengine' | 'minimax' | null {
  if (typeof voiceId !== 'string') return null;
  const trimmed = voiceId.trim();
  if (!trimmed || trimmed.toLowerCase() === 'auto') return null;
  const low = trimmed.toLowerCase();
  if (
    MINIMAX_AUDIO_VOICE_OPTIONS.some((v) => v.id !== 'auto' && v.id.toLowerCase() === low) ||
    trimmed.startsWith('Chinese (Mandarin)_') ||
    /^(?:male|female)-qn-/i.test(trimmed) ||
    /^(?:male|female)-(?:tianmei|chengshu|yujie|shaonv)/i.test(trimmed)
  ) {
    return 'minimax';
  }
  if (
    AUDIO_VOICE_OPTIONS.some((v) => v.id !== 'auto' && v.id.toLowerCase() === low) ||
    /^zh_(?:female|male|youth)_/i.test(trimmed) ||
    low.startsWith('speaker://')
  ) {
    return 'volcengine';
  }
  return null;
}

export type MinimaxSpeechEmotion =
  | 'auto'
  | 'calm'
  | 'happy'
  | 'sad'
  | 'angry'
  | 'surprised'
  | 'fearful'
  | 'disgusted'
  | 'fluent';

export const MINIMAX_SPEECH_EMOTIONS: readonly {
  id: MinimaxSpeechEmotion;
  value: MinimaxSpeechEmotion;
  label: string;
}[] = [
  { id: 'auto', value: 'auto', label: '自动情绪' },
  { id: 'calm', value: 'calm', label: '平静舒缓' },
  { id: 'happy', value: 'happy', label: '开心愉悦' },
  { id: 'sad', value: 'sad', label: '悲伤低落' },
  { id: 'angry', value: 'angry', label: '愤怒激动' },
  { id: 'surprised', value: 'surprised', label: '惊讶意外' },
  { id: 'fearful', value: 'fearful', label: '恐惧紧张' },
  { id: 'disgusted', value: 'disgusted', label: '嫌弃厌恶' },
  { id: 'fluent', value: 'fluent', label: '流畅播报' },
] as const;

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
  {
    id: 'volcengine:doubao-seed-evolving',
    label: 'Doubao Seed Evolving',
    tags: ['1M 全模态推理', '图/视/音理解', '火山方舟'],
    accent: 'spark',
  },
  {
    id: 'dashscope:qwen3.8-omni-flash',
    label: 'Qwen 3.8 Omni Flash',
    tags: ['原生图/视/音理解', '高速低成本', '阿里百炼'],
    accent: 'zap',
  },
  {
    id: 'minimax:MiniMax-M4',
    label: 'MiniMax M4',
    tags: ['2.74T MoE 推理', '1M 超长上下文', 'MiniMax'],
    accent: 'deep',
  },
];

export function isDoubaoSeedEvolvingModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return compact.includes('doubao-seed-evolving') || compact.includes('seed-evolving');
}

export function isQwen38OmniFlashModel(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  return (
    compact.includes('qwen3.8-omni') ||
    compact.includes('qwen-3.8-omni') ||
    compact.includes('qwen3-8-omni')
  );
}

export function isMiniMaxM4Model(rawModel?: unknown): boolean {
  if (typeof rawModel !== 'string') return false;
  const compact = rawModel.trim().toLowerCase().replace(/\s+/g, '').replace(/_/g, '-');
  const bare = compact.includes(':') ? compact.split(':').slice(1).join(':') : compact;
  return compact.includes('minimax-m4') || bare === 'm4';
}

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
    'qwen-image-3.0-pro': 'dashscope:qwen-image-3.0-pro',
    'qwen-image-3-0-pro': 'dashscope:qwen-image-3.0-pro',
    'qwen-image-3.0': 'dashscope:qwen-image-3.0-pro',
    'qwen-image-3': 'dashscope:qwen-image-3.0-pro',
    'qwen-image': 'dashscope:qwen-image-3.0-pro',
    'qwenimage-3.0-pro': 'dashscope:qwen-image-3.0-pro',
    'bailian:qwen-image-3.0-pro': 'dashscope:qwen-image-3.0-pro',
    'wan2.7-image-pro': 'dashscope:wan2.7-image-pro',
    'wan-2.7-image-pro': 'dashscope:wan2.7-image-pro',
    'wan2-7-image-pro': 'dashscope:wan2.7-image-pro',
    'wan-2-7-image-pro': 'dashscope:wan2.7-image-pro',
    'wan2.7-image': 'dashscope:wan2.7-image-pro',
    'wan2.7': 'dashscope:wan2.7-image-pro',
    'wan-2.7': 'dashscope:wan2.7-image-pro',
    'wan27-image-pro': 'dashscope:wan2.7-image-pro',
    'bailian:wan2.7-image-pro': 'dashscope:wan2.7-image-pro',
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
    'seedance-2.6': 'volcengine:doubao-seedance-2-6-261215',
    'seedance-2-6': 'volcengine:doubao-seedance-2-6-261215',
    'seedance2.6': 'volcengine:doubao-seedance-2-6-261215',
    seedance26: 'volcengine:doubao-seedance-2-6-261215',
    'doubao-seedance-2.6': 'volcengine:doubao-seedance-2-6-261215',
    'doubao-seedance-2-6': 'volcengine:doubao-seedance-2-6-261215',
    'doubao-seedance-2-6-261215': 'volcengine:doubao-seedance-2-6-261215',
    'volcengine:seedance-2.6': 'volcengine:doubao-seedance-2-6-261215',
    'volcengine:doubao-seedance-2-6': 'volcengine:doubao-seedance-2-6-261215',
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
    'wan3.0': 'dashscope:wan3.0-video',
    'wan-3.0': 'dashscope:wan3.0-video',
    'wan3-0': 'dashscope:wan3.0-video',
    'wan3.0-video': 'dashscope:wan3.0-video',
    'wan-3.0-video': 'dashscope:wan3.0-video',
    wan30: 'dashscope:wan3.0-video',
    'wan30-video': 'dashscope:wan3.0-video',
    'dashscope:wan3.0': 'dashscope:wan3.0-video',
    'bailian:wan3.0-video': 'dashscope:wan3.0-video',
    'wan3.0-prime': 'dashscope:wan3.0-video-prime',
    'wan-3.0-prime': 'dashscope:wan3.0-video-prime',
    'wan3.0-video-prime': 'dashscope:wan3.0-video-prime',
    'wan-3.0-video-prime': 'dashscope:wan3.0-video-prime',
    'wan30-prime': 'dashscope:wan3.0-video-prime',
    'wan30-video-prime': 'dashscope:wan3.0-video-prime',
    'dashscope:wan3.0-prime': 'dashscope:wan3.0-video-prime',
    'bailian:wan3.0-video-prime': 'dashscope:wan3.0-video-prime',
    'wan2.2-s2v': 'dashscope:wan2.2-s2v',
    'wan-2.2-s2v': 'dashscope:wan2.2-s2v',
    'wan2-2-s2v': 'dashscope:wan2.2-s2v',
    'wan22-s2v': 'dashscope:wan2.2-s2v',
    'wan-s2v': 'dashscope:wan2.2-s2v',
    s2v: 'dashscope:wan2.2-s2v',
    'bailian:wan2.2-s2v': 'dashscope:wan2.2-s2v',
    'minimax-h3': 'minimax:MiniMax-H3',
    'minimax:minimax-h3': 'minimax:MiniMax-H3',
    'hailuo-h3': 'minimax:MiniMax-H3',
    h3: 'minimax:MiniMax-H3',
    'hailuo:minimax-h3': 'minimax:MiniMax-H3',
    'hailuo-2.3': 'minimax:MiniMax-Hailuo-2.3',
    'hailuo-2-3': 'minimax:MiniMax-Hailuo-2.3',
    'hailuo2.3': 'minimax:MiniMax-Hailuo-2.3',
    hailuo23: 'minimax:MiniMax-Hailuo-2.3',
    'minimax-hailuo-2.3': 'minimax:MiniMax-Hailuo-2.3',
    'minimax-hailuo-2-3': 'minimax:MiniMax-Hailuo-2.3',
    'minimax:minimax-hailuo-2.3': 'minimax:MiniMax-Hailuo-2.3',
    'minimax:hailuo-2.3': 'minimax:MiniMax-Hailuo-2.3',
    'hailuo-2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'hailuo-2-3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'hailuo2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'hailuo23-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'minimax-hailuo-2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'minimax-hailuo-2-3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'minimax:minimax-hailuo-2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'minimax:hailuo-2.3-fast': 'minimax:MiniMax-Hailuo-2.3-Fast',
    'kling-3.0': 'kling:kling-v3',
    'kling-3-0': 'kling:kling-v3',
    'kling-3': 'kling:kling-v3',
    'kling3.0': 'kling:kling-v3',
    kling3: 'kling:kling-v3',
    'kling-v3': 'kling:kling-v3',
    'kling-v3.0': 'kling:kling-v3',
    'kling:kling-3.0': 'kling:kling-v3',
    'kling-v3-omni': 'kling:kling-v3-omni',
    'kling-v3.0-omni': 'kling:kling-v3-omni',
    'kling-3.0-omni': 'kling:kling-v3-omni',
    'kling-3-0-omni': 'kling:kling-v3-omni',
    'kling-3-omni': 'kling:kling-v3-omni',
    'kling3.0-omni': 'kling:kling-v3-omni',
    'kling-omni': 'kling:kling-v3-omni',
    'kling:kling-3.0-omni': 'kling:kling-v3-omni',
    'kling-4.5': 'kling:kling-4.5-preview',
    'kling-4-5': 'kling:kling-4.5-preview',
    'kling4.5': 'kling:kling-4.5-preview',
    kling45: 'kling:kling-4.5-preview',
    'kling-v4.5': 'kling:kling-4.5-preview',
    'kling-v4-5': 'kling:kling-4.5-preview',
    'kling-4.5-preview': 'kling:kling-4.5-preview',
    'kling-4-5-preview': 'kling:kling-4.5-preview',
    'kling:kling-4.5': 'kling:kling-4.5-preview',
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
    'qwen3-tts-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen3-tts-vc-realtime': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen3-tts-vc-realtime-2026-01-15': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen3-tts-vc-2026-01-22': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen3-tts': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen-tts-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen-tts-vc-realtime': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'qwen-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'dashscope:qwen3-tts-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'dashscope:qwen3-tts-vc-realtime': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'dashscope:qwen3-tts-vc-2026-01-22': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'bailian:qwen3-tts-vc': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'bailian:qwen3-tts-vc-realtime': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'bailian:qwen3-tts-vc-realtime-2026-01-15': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'bailian:qwen3-tts-vc-2026-01-22': 'dashscope:qwen3-tts-vc-realtime-2026-01-15',
    'cosyvoice-v3-plus': 'dashscope:cosyvoice-v3-plus',
    'cosyvoice-v3': 'dashscope:cosyvoice-v3-plus',
    'cosyvoice-plus': 'dashscope:cosyvoice-v3-plus',
    'cosyvoice3-plus': 'dashscope:cosyvoice-v3-plus',
    'bailian:cosyvoice-v3-plus': 'dashscope:cosyvoice-v3-plus',
    'cosyvoice-v3-flash': 'dashscope:cosyvoice-v3-flash',
    'cosyvoice-flash': 'dashscope:cosyvoice-v3-flash',
    'cosyvoice3-flash': 'dashscope:cosyvoice-v3-flash',
    'bailian:cosyvoice-v3-flash': 'dashscope:cosyvoice-v3-flash',
    'seed-icl-2.0': 'volcengine:seed-icl-2.0',
    'seed-icl-2-0': 'volcengine:seed-icl-2.0',
    'seed-icl': 'volcengine:seed-icl-2.0',
    'icl-2.0': 'volcengine:seed-icl-2.0',
    'icl-2-0': 'volcengine:seed-icl-2.0',
    'icl2.0': 'volcengine:seed-icl-2.0',
    icl2: 'volcengine:seed-icl-2.0',
    'volcengine:seed-icl-2-0': 'volcengine:seed-icl-2.0',
    'doubao-seed-icl-2.0': 'volcengine:seed-icl-2.0',
    'doubao-icl-2.0': 'volcengine:seed-icl-2.0',
    'speech-2.8-hd': 'minimax:speech-2.8-hd',
    'speech-2-8-hd': 'minimax:speech-2.8-hd',
    'speech2.8-hd': 'minimax:speech-2.8-hd',
    'speech-2.8': 'minimax:speech-2.8-hd',
    'minimax-speech-2.8-hd': 'minimax:speech-2.8-hd',
    'speech-2.8-turbo': 'minimax:speech-2.8-turbo',
    'speech-2-8-turbo': 'minimax:speech-2.8-turbo',
    'speech2.8-turbo': 'minimax:speech-2.8-turbo',
    'minimax-speech-2.8-turbo': 'minimax:speech-2.8-turbo',
    'music-3.0': 'minimax:music-3.0',
    'music-3-0': 'minimax:music-3.0',
    'music3.0': 'minimax:music-3.0',
    'music-3': 'minimax:music-3.0',
    'minimax-music-3.0': 'minimax:music-3.0',
    'minimax-music': 'minimax:music-3.0',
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
    'doubao-seed-evolving': 'volcengine:doubao-seed-evolving',
    'seed-evolving': 'volcengine:doubao-seed-evolving',
    evolving: 'volcengine:doubao-seed-evolving',
    'ark:doubao-seed-evolving': 'volcengine:doubao-seed-evolving',
    'qwen3.8-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'qwen-3.8-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'qwen3-8-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'qwen3.8-omni': 'dashscope:qwen3.8-omni-flash',
    'qwen-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'qwen-omni': 'dashscope:qwen3.8-omni-flash',
    'bailian:qwen3.8-omni-flash': 'dashscope:qwen3.8-omni-flash',
    'minimax-m4': 'minimax:MiniMax-M4',
    'minimax:minimax-m4': 'minimax:MiniMax-M4',
    m4: 'minimax:MiniMax-M4',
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
    if (
      low === mLow ||
      compact === mLow ||
      bare === mBare ||
      compact === lblCompact ||
      bare === lblCompact
    ) {
      return m.id;
    }
  }

  const aliases = NODE_MODEL_SHORTHANDS[modality] ?? {};
  if (aliases[compact]) return aliases[compact];
  if (aliases[bare]) return aliases[bare];
  if (modality === 'image') {
    if (isQwenImage30ProModel(compact)) return 'dashscope:qwen-image-3.0-pro';
    if (isWan27ImageProModel(compact)) return 'dashscope:wan2.7-image-pro';
    if (isSeedream50ProModel(bare)) return 'volcengine:doubao-seedream-5-0-pro';
    if (isSeedream50FlashModel(bare)) return 'volcengine:doubao-seedream-5-0-flash';
  }
  if (modality === 'video') {
    if (isWan22S2vModel(compact)) return 'dashscope:wan2.2-s2v';
    if (isWan30VideoModel(compact)) {
      return compact.includes('prime')
        ? 'dashscope:wan3.0-video-prime'
        : 'dashscope:wan3.0-video';
    }
    if (isMiniMaxHailuo23FastModel(compact)) return 'minimax:MiniMax-Hailuo-2.3-Fast';
    if (isMiniMaxHailuo23Model(compact)) return 'minimax:MiniMax-Hailuo-2.3';
    if (isMiniMaxH3Model(compact)) return 'minimax:MiniMax-H3';
    if (isKling45VideoModel(compact)) return 'kling:kling-4.5-preview';
    if (isKlingOmniVideoModel(compact)) return 'kling:kling-v3-omni';
    if (isKlingVideoModel(compact)) return 'kling:kling-v3';
    if (isSeedance26Model(compact)) return 'volcengine:doubao-seedance-2-6-261215';
  }
  if (modality === 'audio') {
    if (isMiniMaxSpeechTurboModel(compact)) return 'minimax:speech-2.8-turbo';
    if (isMiniMaxSpeechHdModel(compact)) return 'minimax:speech-2.8-hd';
    if (isMiniMaxMusicModel(compact)) return 'minimax:music-3.0';
    if (isQwen3TtsVcModel(compact)) return 'dashscope:qwen3-tts-vc-realtime-2026-01-15';
    if (isCosyVoiceV3FlashModel(compact)) return 'dashscope:cosyvoice-v3-flash';
    if (isCosyVoiceV3PlusModel(compact)) return 'dashscope:cosyvoice-v3-plus';
    if (isVolcengineIcl20Model(compact)) return 'volcengine:seed-icl-2.0';
    if (isSeedAudio15Model(compact)) return 'volcengine:doubao-seed-audio-1-5-261128';
  }
  if (modality === 'text') {
    if (isDoubaoSeedEvolvingModel(compact)) return 'volcengine:doubao-seed-evolving';
    if (isQwen38OmniFlashModel(compact)) return 'dashscope:qwen3.8-omni-flash';
    if (isMiniMaxM4Model(compact)) return 'minimax:MiniMax-M4';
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

export const normalizeNodeModelId = resolveCanonicalNodeModel;

export const ECONOMY_NODE_MODEL_BY_MODALITY: Record<'image' | 'video', string> = {
  image: 'volcengine:doubao-seedream-5-0-flash',
  video: 'volcengine:doubao-seedance-2-5-flash',
};

export const QUALITY_NODE_MODEL_BY_MODALITY: Record<'image' | 'video', string> = {
  image: 'volcengine:doubao-seedream-5-5-261028',
  video: 'volcengine:doubao-seedance-2-6-261215',
};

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
  modality: NodeModalityKey,
  currentModel: unknown,
  toTier: 'economy' | 'quality',
): string {
  const canonical = resolveCanonicalNodeModel(modality, currentModel);
  if (modality === 'image') {
    if (isDashScopeImageModel(canonical)) {
      return canonical;
    }
    return toTier === 'economy'
      ? ECONOMY_NODE_MODEL_BY_MODALITY.image
      : QUALITY_NODE_MODEL_BY_MODALITY.image;
  }
  if (modality === 'video') {
    if (isWan22S2vModel(canonical)) {
      return 'dashscope:wan2.2-s2v';
    }
    if (isWan30VideoModel(canonical)) {
      return toTier === 'economy' ? 'dashscope:wan3.0-video' : 'dashscope:wan3.0-video-prime';
    }
    if (isHappyWanVideoModel(canonical)) {
      return toTier === 'economy' ? 'dashscope:happywan' : 'dashscope:happywan-prime';
    }
    if (isMiniMaxVideoModel(canonical)) {
      if (toTier === 'economy') {
        return 'minimax:MiniMax-Hailuo-2.3-Fast';
      }
      return isMiniMaxH3Model(canonical) ? 'minimax:MiniMax-H3' : 'minimax:MiniMax-Hailuo-2.3';
    }
    if (isKlingVideoModel(canonical)) {
      return canonical;
    }
    return toTier === 'economy'
      ? ECONOMY_NODE_MODEL_BY_MODALITY.video
      : QUALITY_NODE_MODEL_BY_MODALITY.video;
  }
  if (modality === 'audio') {
    if (isMiniMaxSpeechModel(canonical)) {
      return toTier === 'economy' ? 'minimax:speech-2.8-turbo' : 'minimax:speech-2.8-hd';
    }
    if (isMiniMaxMusicModel(canonical)) {
      return 'minimax:music-3.0';
    }
    if (isCosyVoiceAudioModel(canonical)) {
      return toTier === 'economy' ? 'dashscope:cosyvoice-v3-flash' : 'dashscope:cosyvoice-v3-plus';
    }
    if (isQwen3TtsVcModel(canonical) || isVolcengineIcl20Model(canonical)) {
      return canonical;
    }
    return toTier === 'economy'
      ? 'volcengine:seed-audio-1.0'
      : 'volcengine:doubao-seed-audio-1-5-261128';
  }
  if (canonical.startsWith('deepseek:')) {
    return toTier === 'economy' ? 'deepseek:deepseek-flash' : 'deepseek:deepseek-v4-pro';
  }
  return canonical;
}

export function isFlashNodeModel(
  modality: NodeModalityKey,
  rawModel?: unknown,
): boolean {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  const low = canonical.toLowerCase();
  return (
    low.includes('flash') ||
    low.includes('-fast') ||
    low.includes('-turbo') ||
    low.includes('-lite') ||
    canonical === 'dashscope:happywan' ||
    canonical === 'dashscope:wan3.0-video'
  );
}

export function getShortNodeModelLabel(
  modality: NodeModalityKey,
  rawModel?: unknown,
): string {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  if (modality === 'image') {
    if (isQwenImage30ProModel(canonical)) return 'Qwen-Image 3.0 Pro';
    if (isWan27ImageProModel(canonical)) return 'Wan 2.7 Image Pro';
    if (canonical.includes('5-0-flash')) return '5.0 Flash';
    if (canonical.includes('5-0-pro')) return '5.0 Pro';
    if (canonical.includes('5-5')) return 'Seedream 5.5';
    const foundImg = NODE_MODEL_LISTS.image.find((m) => m.id === canonical);
    return foundImg?.label ?? canonical;
  }
  if (modality === 'video') {
    if (isWan22S2vModel(canonical)) return 'Wan 2.2 S2V';
    if (isWan30VideoModel(canonical)) {
      return canonical.includes('prime') ? 'Wan 3.0 Prime' : 'Wan 3.0';
    }
    if (canonical.includes('happywan-prime')) return 'HappyWan Prime';
    if (canonical.includes('happywan')) return 'HappyWan';
    if (isMiniMaxH3Model(canonical)) return 'MiniMax H3';
    if (isMiniMaxHailuo23FastModel(canonical)) return 'Hailuo 2.3 Fast';
    if (isMiniMaxHailuo23Model(canonical)) return 'Hailuo 2.3';
    if (isKling45VideoModel(canonical)) return 'Kling 4.5';
    if (isKlingOmniVideoModel(canonical)) return 'Kling 3.0 Omni';
    if (isKlingVideoModel(canonical)) return 'Kling 3.0';
    if (isSeedance26Model(canonical)) return 'Seedance 2.6';
    if (canonical.includes('2-5-flash')) return '2.5 Flash';
    if (canonical.includes('2-0')) return 'Seedance 2.0';
    if (canonical.includes('2-5')) return 'Seedance 2.5';
    const foundVid = NODE_MODEL_LISTS.video.find((m) => m.id === canonical);
    return foundVid?.label ?? canonical;
  }
  if (modality === 'audio') {
    if (isMiniMaxSpeechHdModel(canonical)) return 'Speech 2.8 HD';
    if (isMiniMaxSpeechTurboModel(canonical)) return 'Speech 2.8 Turbo';
    if (isMiniMaxMusicModel(canonical)) return 'MiniMax Music 3.0';
    if (isQwen3TtsVcModel(canonical)) return 'Qwen3-TTS 复刻';
    if (isCosyVoiceV3PlusModel(canonical)) return 'CosyVoice v3 Plus';
    if (isCosyVoiceV3FlashModel(canonical)) return 'CosyVoice v3 Flash';
    if (isVolcengineIcl20Model(canonical)) return '豆包复刻 2.0';
    if (isSeedAudio15Model(canonical)) return 'Seed Audio 1.5';
    if (canonical === 'volcengine:seed-audio-1.0') return 'Seed Audio 1.0';
    const foundAud = NODE_MODEL_LISTS.audio.find((m) => m.id === canonical);
    return foundAud?.label ?? canonical;
  }
  if (isDoubaoSeedEvolvingModel(canonical)) return 'Seed Evolving';
  if (isQwen38OmniFlashModel(canonical)) return 'Qwen 3.8 Omni';
  if (isMiniMaxM4Model(canonical)) return 'MiniMax M4';
  const found = NODE_MODEL_LISTS[modality].find((m) => m.id === canonical);
  return found?.label ?? canonical;
}

export interface NodeProviderStatusLike {
  loaded?: boolean;
  deepseekEnabled?: boolean;
  arkEnabled?: boolean;
  speechEnabled?: boolean;
  dashscopeEnabled?: boolean;
  dashscopeAudioEnabled?: boolean;
  dashscopeKeyEnabled?: boolean;
  dashscopeWorkspaceEnabled?: boolean;
  volcengineIclEnabled?: boolean;
  minimaxEnabled?: boolean;
  klingEnabled?: boolean;
}

export type ProviderStatusLike = NodeProviderStatusLike;

export function isNodeModelProviderConfigured(
  modality: 'image' | 'video' | 'audio' | 'text',
  rawModel: unknown,
  status: NodeProviderStatusLike,
): boolean {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  const hasDashscopeKey = Boolean(
    status.dashscopeKeyEnabled ?? status.dashscopeAudioEnabled ?? status.dashscopeEnabled,
  );
  const hasDashscopeWorkspace = Boolean(
    status.dashscopeWorkspaceEnabled ?? status.dashscopeEnabled,
  );

  if (modality === 'image') {
    if (isDashScopeImageModel(canonical)) {
      return hasDashscopeKey;
    }
    return Boolean(status.arkEnabled);
  }

  if (modality === 'video') {
    if (isWan22S2vModel(canonical) || isWan30VideoModel(canonical)) {
      return hasDashscopeKey;
    }
    if (isHappyWanVideoModel(canonical)) {
      return hasDashscopeWorkspace;
    }
    if (isMiniMaxVideoModel(canonical)) {
      return Boolean(status.minimaxEnabled);
    }
    if (isKlingVideoModel(canonical)) {
      return Boolean(status.klingEnabled);
    }
    return Boolean(status.arkEnabled);
  }

  if (modality === 'audio') {
    if (isMiniMaxSpeechModel(canonical) || isMiniMaxMusicModel(canonical)) {
      return Boolean(status.minimaxEnabled);
    }
    if (isQwen3TtsVcModel(canonical) || isCosyVoiceAudioModel(canonical)) {
      return hasDashscopeKey;
    }
    if (isVolcengineIcl20Model(canonical)) {
      return Boolean(status.volcengineIclEnabled ?? status.speechEnabled);
    }
    if (isSeedAudio15Model(canonical)) {
      return Boolean(status.arkEnabled);
    }
    return Boolean(status.speechEnabled);
  }

  // modality === 'text'
  if (canonical.startsWith('deepseek:')) {
    return Boolean(status.deepseekEnabled);
  }
  if (isQwen38OmniFlashModel(canonical) || canonical.startsWith('dashscope:')) {
    return hasDashscopeKey;
  }
  if (isMiniMaxM4Model(canonical) || canonical.startsWith('minimax:')) {
    return Boolean(status.minimaxEnabled);
  }
  return Boolean(status.arkEnabled);
}

export function getMissingProviderHintForNodeModel(
  modality: 'image' | 'video' | 'audio' | 'text',
  rawModel: unknown,
): string {
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  if (modality === 'image') {
    if (isDashScopeImageModel(canonical)) {
      return '未配置阿里云百炼 API Key';
    }
    return '未配置火山方舟 Ark API Key';
  }
  if (modality === 'video') {
    if (isWan22S2vModel(canonical) || isWan30VideoModel(canonical)) {
      return '未配置阿里云百炼 API Key';
    }
    if (isHappyWanVideoModel(canonical)) {
      return '未配置阿里云百炼 API Key 与专属空间域名';
    }
    if (isMiniMaxVideoModel(canonical)) {
      return '未配置 MiniMax API Key';
    }
    if (isKlingVideoModel(canonical)) {
      return '未配置可灵 Kling API Key（或 AK/SK）';
    }
    return '未配置火山方舟 Ark API Key';
  }
  if (modality === 'audio') {
    if (isMiniMaxSpeechModel(canonical) || isMiniMaxMusicModel(canonical)) {
      return '未配置 MiniMax API Key';
    }
    if (isQwen3TtsVcModel(canonical) || isCosyVoiceAudioModel(canonical)) {
      return '未配置阿里云百炼 API Key';
    }
    if (isVolcengineIcl20Model(canonical)) {
      return '未配置火山语音 Key / S_ 复刻槽位';
    }
    if (isSeedAudio15Model(canonical)) {
      return '未配置火山方舟 Ark API Key';
    }
    return '未配置火山豆包语音 Key';
  }
  if (canonical.startsWith('deepseek:')) {
    return '未配置 DeepSeek API Key';
  }
  if (isQwen38OmniFlashModel(canonical) || canonical.startsWith('dashscope:')) {
    return '未配置阿里云百炼 API Key';
  }
  if (isMiniMaxM4Model(canonical) || canonical.startsWith('minimax:')) {
    return '未配置 MiniMax API Key';
  }
  return '未配置火山方舟 Ark API Key';
}

export function resolveSmartDefaultNodeModel(
  modality: NodeModalityKey,
  providerStatus?: NodeProviderStatusLike | null,
  mediaQualityTier?: MediaQualityTier,
): string {
  const tier: MediaQualityTier =
    mediaQualityTier === 'economy' || mediaQualityTier === 'quality' ? mediaQualityTier : 'auto';
  const status = providerStatus ?? null;
  const isStatusLoaded =
    Boolean(status) && (!('loaded' in (status ?? {})) || status?.loaded !== false);

  if (!isStatusLoaded || !status) {
    if (modality === 'image' || modality === 'video') {
      return resolveDefaultModelForTier(modality, tier) ?? NODE_MODEL_LISTS[modality][0].id;
    }
    if (modality === 'audio') {
      return tier === 'quality'
        ? 'volcengine:doubao-seed-audio-1-5-261128'
        : 'volcengine:seed-audio-1.0';
    }
    return tier === 'quality' ? 'deepseek:deepseek-v4-pro' : 'deepseek:deepseek-flash';
  }

  const hasDashscopeKey = Boolean(
    status.dashscopeKeyEnabled ?? status.dashscopeAudioEnabled ?? status.dashscopeEnabled,
  );
  const hasDashscopeWorkspace = Boolean(
    status.dashscopeWorkspaceEnabled ?? status.dashscopeEnabled,
  );

  if (modality === 'image') {
    if (status.arkEnabled) {
      return tier === 'economy'
        ? ECONOMY_NODE_MODEL_BY_MODALITY.image
        : QUALITY_NODE_MODEL_BY_MODALITY.image;
    }
    if (hasDashscopeKey) {
      return tier === 'economy' ? 'dashscope:qwen-image-3.0-pro' : 'dashscope:wan2.7-image-pro';
    }
    return resolveDefaultModelForTier('image', tier) ?? NODE_MODEL_LISTS.image[0].id;
  }

  if (modality === 'video') {
    // Never pick special-input-only `dashscope:wan2.2-s2v` or `minimax:MiniMax-Hailuo-2.3-Fast` for blank nodes
    if (status.arkEnabled) {
      if (tier === 'economy') return ECONOMY_NODE_MODEL_BY_MODALITY.video;
      if (tier === 'quality') return QUALITY_NODE_MODEL_BY_MODALITY.video;
      return 'volcengine:doubao-seedance-2-5-260628';
    }
    if (hasDashscopeKey || hasDashscopeWorkspace) {
      if (tier === 'quality') {
        return hasDashscopeWorkspace
          ? 'dashscope:happywan-prime'
          : 'dashscope:wan3.0-video-prime';
      }
      return 'dashscope:wan3.0-video';
    }
    if (status.klingEnabled) {
      return tier === 'quality' ? 'kling:kling-v3-omni' : 'kling:kling-v3';
    }
    if (status.minimaxEnabled) {
      return tier === 'economy' ? 'minimax:MiniMax-Hailuo-2.3' : 'minimax:MiniMax-H3';
    }
    return resolveDefaultModelForTier('video', tier) ?? NODE_MODEL_LISTS.video[0].id;
  }

  if (modality === 'audio') {
    // Never pick legacy-account-only `minimax:music-3.0` for blank nodes
    if (status.speechEnabled && status.arkEnabled) {
      return tier === 'quality'
        ? 'volcengine:doubao-seed-audio-1-5-261128'
        : 'volcengine:seed-audio-1.0';
    }
    if (status.speechEnabled) {
      return 'volcengine:seed-audio-1.0';
    }
    if (status.arkEnabled) {
      return 'volcengine:doubao-seed-audio-1-5-261128';
    }
    if (status.minimaxEnabled) {
      return tier === 'economy' ? 'minimax:speech-2.8-turbo' : 'minimax:speech-2.8-hd';
    }
    if (hasDashscopeKey) {
      return tier === 'quality' ? 'dashscope:cosyvoice-v3-plus' : 'dashscope:cosyvoice-v3-flash';
    }
    if (status.volcengineIclEnabled) {
      return 'volcengine:seed-icl-2.0';
    }
    return 'volcengine:seed-audio-1.0';
  }

  // modality === 'text'
  if (status.deepseekEnabled) {
    return tier === 'quality' ? 'deepseek:deepseek-v4-pro' : 'deepseek:deepseek-flash';
  }
  if (status.arkEnabled) {
    return tier === 'economy'
      ? 'volcengine:doubao-seed-2-1-lite-260915'
      : 'volcengine:doubao-seed-2-1-pro-260915';
  }
  if (hasDashscopeKey) {
    return 'dashscope:qwen3.8-omni-flash';
  }
  if (status.minimaxEnabled) {
    return 'minimax:MiniMax-M4';
  }
  return tier === 'quality' ? 'deepseek:deepseek-v4-pro' : 'deepseek:deepseek-flash';
}

export function getNextCycledNodeModel(
  modality: NodeModalityKey,
  rawModel?: unknown,
  providerStatus?: NodeProviderStatusLike | null,
): string {
  const list = NODE_MODEL_LISTS[modality];
  if (!list || list.length === 0) return '';
  if (list.length === 1) return list[0].id;
  const canonical = resolveCanonicalNodeModel(modality, rawModel);
  const shouldFilter =
    Boolean(providerStatus) &&
    (!('loaded' in (providerStatus ?? {})) || providerStatus?.loaded !== false);
  if (shouldFilter && providerStatus) {
    const configuredList = list.filter((m) =>
      isNodeModelProviderConfigured(modality, m.id, providerStatus),
    );
    if (configuredList.length > 0) {
      const startIdx = list.findIndex((m) => m.id === canonical);
      if (startIdx >= 0) {
        for (let offset = 1; offset <= list.length; offset += 1) {
          const cand = list[(startIdx + offset) % list.length];
          if (isNodeModelProviderConfigured(modality, cand.id, providerStatus)) {
            return cand.id;
          }
        }
      }
      return configuredList[0].id;
    }
  }
  const idx = list.findIndex((m) => m.id === canonical);
  const nextIdx = idx >= 0 ? (idx + 1) % list.length : 0;
  return list[nextIdx].id;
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

export const HIGH_COST_APPROVAL_THRESHOLD_CNY = 10;

/** Centralized CNY estimation tariffs (verified 2026-12; exact vendor usage settles post-completion). */
export const DOMESTIC_MODELS_TARIFF_VERIFIED_DATE = '2026-12';
export const ESTIMATED_TARIFF_CNY = {
  dashscopeImagePerImg: 0.5,
  minimaxSpeechHdPer1kChars: 0.7,
  minimaxSpeechTurboPer1kChars: 0.4,
  minimaxMusicPerSong: 0.8,
  wan22S2vPerSec: { '480p': 0.52, '720p': 0.93 } as const,
  bailianWanPerSec: {
    standard: { '480p': 0.3, '720p': 0.6, '1080p': 1.2 },
    prime: { '480p': 0.45, '720p': 0.9, '1080p': 1.8 },
  } as const,
  minimaxH3PerSec: { '480p': 0.35, '768p': 0.7, '2k': 1.4 } as const,
  minimaxHailuo23Clip: {
    fast: { '768p_6': 1.4, '768p_10': 2.3, '1080p_6': 2.4 },
    standard: { '768p_6': 2.0, '768p_10': 3.3, '1080p_6': 3.5 },
  } as const,
  klingV3PerSec: {
    stdSilent: 0.48,
    stdSound: 0.6,
    proSilent: 0.8,
    proSound: 0.95,
  } as const,
  klingV3OmniPerSec: {
    stdSilent: 0.6,
    stdSound: 0.72,
    proSilent: 0.95,
    proSound: 1.1,
  } as const,
  kling45PerSec: { '480p': 0.11, '1080p': 0.57 } as const,
} as const;

const IMAGE_WXH_RE = /(\d+)\s*[xX*×]\s*(\d+)/;
const SEEDREAM_2K_MAX_PIXELS = 4_624_220;

function is4kImageSize(rawSize: unknown): boolean {
  const s = String(rawSize ?? '').trim().toUpperCase();
  if (!s) return false;
  if (s.includes('4K')) return true;
  const m = IMAGE_WXH_RE.exec(s);
  if (m) {
    const w = Number.parseInt(m[1], 10);
    const h = Number.parseInt(m[2], 10);
    if (Number.isFinite(w) && Number.isFinite(h)) {
      return w * h > SEEDREAM_2K_MAX_PIXELS;
    }
  }
  return s.includes('3840') || s.includes('4096');
}

/** Exact frontend mirror of `backend/app/core/pricing.py:estimate_generation_cost_cny`. */
export function estimateGenerationCostCny(
  modality: NodeModalityKey,
  modelSpec?: string | null,
  params?: Record<string, unknown> | null,
): number {
  const p = params ?? {};
  const normalizedSpec = tryNormalizeNodeModel(modality, modelSpec) ?? String(modelSpec ?? '');
  const mspec = normalizedSpec.toLowerCase();
  if (modality === 'text') return 0.02;
  if (modality === 'audio') {
    if (isMiniMaxMusicModel(normalizedSpec)) {
      return ESTIMATED_TARIFF_CNY.minimaxMusicPerSong;
    }
    if (isMiniMaxSpeechModel(normalizedSpec)) {
      const textSample = String(p.text ?? p.prompt ?? '').trim();
      const rawMmDur = p.duration || p.estimated_duration;
      const rate1k = isMiniMaxSpeechTurboModel(normalizedSpec)
        ? ESTIMATED_TARIFF_CNY.minimaxSpeechTurboPer1kChars
        : ESTIMATED_TARIFF_CNY.minimaxSpeechHdPer1kChars;
      if (textSample) {
        return Math.round(Math.max(0.0001, (textSample.length / 1000) * rate1k) * 10000) / 10000;
      }
      if (rawMmDur !== undefined && rawMmDur !== null && String(rawMmDur).trim() !== '') {
        const estChars = Math.max(50, coerceDurationSec(rawMmDur, 15) * 5);
        const synthCost = Math.max(0.01, (estChars / 1000) * rate1k);
        return Math.round(synthCost * 10000) / 10000;
      }
      return 0.05;
    }
    if (isVoiceCloneAudioModel(mspec)) {
      let rate10k = 1.6;
      if (isCosyVoiceV3PlusModel(mspec)) {
        rate10k = 2.0;
      } else if (isCosyVoiceV3FlashModel(mspec)) {
        rate10k = 1.0;
      } else if (isVolcengineIcl20Model(mspec)) {
        rate10k = 4.5;
      }
      const textSample = String(p.text ?? p.prompt ?? '').trim();
      const rawVcDur = p.duration || p.estimated_duration;
      let estChars = 150;
      if (textSample) {
        estChars = Math.max(20, textSample.length);
      } else if (rawVcDur !== undefined && rawVcDur !== null && String(rawVcDur).trim() !== '') {
        estChars = Math.max(50, coerceDurationSec(rawVcDur, 15) * 5);
      }
      const synthCost = Math.max(0.01, (estChars / 10_000) * rate10k);
      const hasCachedClone = Boolean(String(p.voice_clone_id ?? '').trim());
      const enrollExtra = isQwen3TtsVcModel(mspec) && !hasCachedClone ? 0.01 : 0.0;
      return Math.round((synthCost + enrollExtra) * 10000) / 10000;
    }
    const isSa15 = isSeedAudio15Model(mspec);
    let baseUnit = isSa15 ? 0.5 : 0.08;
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
      baseUnit = 0.75;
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
    if (isDashScopeImageModel(normalizedSpec)) {
      const unitDs = ESTIMATED_TARIFF_CNY.dashscopeImagePerImg;
      const bareImg = (mspec.includes(':') ? mspec.split(':')[1] : mspec)
        .trim()
        .replace(/_/g, '-');
      let multDs = 1;
      if (isQwenImage30ProModel(normalizedSpec) || bareImg.startsWith('qwen-image')) {
        multDs = 1;
      } else {
        let enableSeqDs =
          coerceParamBool(p.enable_sequential) ||
          ['auto', 'true', 'enabled'].includes(
            String(p.sequential_image_generation ?? '')
              .trim()
              .toLowerCase(),
          );
        const seqOptObj =
          p.sequential_image_generation_options &&
          typeof p.sequential_image_generation_options === 'object' &&
          !Array.isArray(p.sequential_image_generation_options)
            ? (p.sequential_image_generation_options as Record<string, unknown>)
            : null;
        const rawCntDs =
          p.n ?? p.image_count ?? p.sequential_count ?? seqOptObj?.max_images;
        let parsedCntDs = 1;
        if (
          rawCntDs !== null &&
          rawCntDs !== undefined &&
          typeof rawCntDs !== 'boolean' &&
          String(rawCntDs).trim() !== ''
        ) {
          const nVal = Number(rawCntDs);
          if (Number.isFinite(nVal)) {
            parsedCntDs = Math.max(1, Math.min(8, Math.trunc(nVal)));
          }
        }
        if (
          parsedCntDs > 1 &&
          (enableSeqDs ||
            'sequential_count' in p ||
            'sequential_image_generation_options' in p)
        ) {
          enableSeqDs = true;
        }
        if (enableSeqDs) {
          multDs = parsedCntDs > 1 ? Math.max(2, Math.min(8, parsedCntDs)) : 4;
        } else if (parsedCntDs > 1) {
          multDs = Math.min(4, parsedCntDs);
        } else {
          multDs = 1;
        }
      }
      return Math.round(unitDs * multDs * 10000) / 10000;
    }

    const size = String(p.size || p.resolution || '2K').toUpperCase();
    let unit = 0.25;
    if (mspec.includes('flash')) {
      unit = 0.16;
    } else if (is4kImageSize(size)) {
      unit = 0.35;
    } else if (size.includes('1K')) {
      unit = 0.18;
    }
    const seqOpt =
      p.sequential_image_generation_options ??
      p.sequential_count ??
      p.n ??
      p.image_count ??
      p.num_images;
    let mult = 1;
    if (typeof seqOpt === 'object' && seqOpt !== null && 'max_images' in seqOpt) {
      const rawMax = Number((seqOpt as Record<string, unknown>).max_images ?? 0);
      if (Number.isFinite(rawMax) && rawMax > 0) {
        mult = Math.max(1, Math.min(10, Math.trunc(rawMax)));
      }
    } else if (
      seqOpt !== null &&
      seqOpt !== undefined &&
      typeof seqOpt !== 'boolean' &&
      String(seqOpt).trim() !== ''
    ) {
      const numSeq = Number(seqOpt);
      if (Number.isFinite(numSeq) && numSeq > 0) {
        mult = Math.max(1, Math.min(10, Math.trunc(numSeq)));
      }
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
    const hasExplicitRes =
      p.resolution !== undefined && p.resolution !== null && String(p.resolution).trim() !== '';
    let resStr = String(p.resolution || '720p').trim().toLowerCase();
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

    if (isWan22S2vModel(normalizedSpec)) {
      let dur = 5;
      if (hasRawAudioDur) {
        dur = Math.max(1, Math.min(20, coerceDurationSec(rawAudioDur, 5)));
      } else if (hasExplicitDur) {
        dur = Math.max(1, Math.min(20, coerceDurationSec(p.duration, 5)));
      }
      const effRes = clampVideoResolutionForModel(resStr, normalizedSpec, '720p');
      const rate =
        effRes === '480p'
          ? ESTIMATED_TARIFF_CNY.wan22S2vPerSec['480p']
          : ESTIMATED_TARIFF_CNY.wan22S2vPerSec['720p'];
      return Math.round(rate * dur * 10000) / 10000;
    }

    if (isHappyWanVideoModel(normalizedSpec) || isWan30VideoModel(normalizedSpec)) {
      const isPrime = mspec.includes('prime');
      const maxWanDur = isWan30VideoModel(normalizedSpec) ? 30 : 45;
      let dur = 5;
      if (hasExplicitDur) {
        const rawDStr = String(p.duration).trim().toLowerCase();
        dur =
          rawDStr === '-1' || rawDStr === 'auto' || rawDStr === 'adaptive'
            ? 5
            : Math.max(2, Math.min(maxWanDur, coerceDurationSec(p.duration, 5)));
      } else if (hasRawAudioDur) {
        dur = Math.max(2, Math.min(maxWanDur, coerceDurationSec(rawAudioDur, 5)));
      }
      const isDraftHw = coerceParamBool('is_draft' in p ? p.is_draft : p.draft);
      const tierRates = isPrime
        ? ESTIMATED_TARIFF_CNY.bailianWanPerSec.prime
        : ESTIMATED_TARIFF_CNY.bailianWanPerSec.standard;
      let rate: number = tierRates['720p'];
      if (isDraftHw || resStr === '480p') {
        rate = tierRates['480p'];
      } else if (resStr === '1080p' || resStr === '2k' || resStr === '4k') {
        rate = tierRates['1080p'];
      }
      return Math.round(rate * dur * 10000) / 10000;
    }

    if (isMiniMaxHailuo23Model(normalizedSpec)) {
      const effRes = clampVideoResolutionForModel(
        hasExplicitRes ? resStr : '768p',
        normalizedSpec,
        '768p',
      );
      const rawDurCandidate = hasExplicitDur
        ? p.duration
        : hasRawAudioDur
          ? rawAudioDur
          : 6;
      const effDur = clampVideoDurationForModel(rawDurCandidate, normalizedSpec, effRes);
      const table = isMiniMaxHailuo23FastModel(normalizedSpec)
        ? ESTIMATED_TARIFF_CNY.minimaxHailuo23Clip.fast
        : ESTIMATED_TARIFF_CNY.minimaxHailuo23Clip.standard;
      if (effRes === '1080p') return table['1080p_6'];
      return effDur >= 10 ? table['768p_10'] : table['768p_6'];
    }

    if (isMiniMaxH3Model(normalizedSpec)) {
      const effRes = clampVideoResolutionForModel(
        hasExplicitRes ? resStr : '768p',
        normalizedSpec,
        '768p',
      );
      let dur = 6;
      if (hasExplicitDur) {
        dur = Math.max(4, Math.min(15, coerceDurationSec(p.duration, 6)));
      } else if (hasRawAudioDur) {
        dur = Math.max(4, Math.min(15, coerceDurationSec(rawAudioDur, 6)));
      }
      const rate: number =
        effRes === '480p'
          ? ESTIMATED_TARIFF_CNY.minimaxH3PerSec['480p']
          : effRes === '2k'
            ? ESTIMATED_TARIFF_CNY.minimaxH3PerSec['2k']
            : ESTIMATED_TARIFF_CNY.minimaxH3PerSec['768p'];
      return Math.round(rate * dur * 10000) / 10000;
    }

    if (isKling45VideoModel(normalizedSpec)) {
      let dur = 5;
      if (hasExplicitDur) {
        dur = Math.max(3, Math.min(45, coerceDurationSec(p.duration, 5)));
      } else if (hasRawAudioDur) {
        dur = Math.max(3, Math.min(45, coerceDurationSec(rawAudioDur, 5)));
      }
      const isDraft45 =
        coerceParamBool('is_draft' in p ? p.is_draft : p.draft) ||
        (hasExplicitRes && resStr === '480p') ||
        String(p.kling_mode ?? p.mode ?? '').trim().toLowerCase() === 'draft';
      const rate = isDraft45
        ? ESTIMATED_TARIFF_CNY.kling45PerSec['480p']
        : ESTIMATED_TARIFF_CNY.kling45PerSec['1080p'];
      return Math.round(rate * dur * 10000) / 10000;
    }

    if (isKlingVideoModel(normalizedSpec)) {
      let dur = 5;
      if (hasExplicitDur) {
        dur = Math.max(3, Math.min(15, coerceDurationSec(p.duration, 5)));
      } else if (hasRawAudioDur) {
        dur = Math.max(3, Math.min(15, coerceDurationSec(rawAudioDur, 5)));
      }
      const rawMode = String(p.kling_mode ?? p.mode ?? '').trim().toLowerCase();
      const isPro =
        rawMode === 'pro' ||
        (rawMode !== 'std' && (resStr === '1080p' || resStr === '2k' || resStr === '4k'));
      const hasSound =
        'sound' in p
          ? ['on', 'native'].includes(String(p.sound).trim().toLowerCase()) ||
            coerceParamBool(p.sound)
          : 'generate_audio' in p
            ? coerceParamBool(p.generate_audio)
            : true;
      const rates = isKlingOmniVideoModel(normalizedSpec)
        ? ESTIMATED_TARIFF_CNY.klingV3OmniPerSec
        : ESTIMATED_TARIFF_CNY.klingV3PerSec;
      const rate = isPro
        ? hasSound
          ? rates.proSound
          : rates.proSilent
        : hasSound
          ? rates.stdSound
          : rates.stdSilent;
      return Math.round(rate * dur * 10000) / 10000;
    }

    const isFlashVid = mspec.includes('flash');
    const isSeedance20 = isSeedance20Model(normalizedSpec);
    const isSeedance26 = isSeedance26Model(normalizedSpec);
    const maxSeedanceDur = isSeedance20 ? 15 : 30;
    const hasDraftUpscale = Boolean(String(p.draft_task_id ?? '').trim());
    const isDraftFlag = coerceParamBool('is_draft' in p ? p.is_draft : p.draft);

    let dur = 5;
    if (hasExplicitDur) {
      dur = Math.max(4, Math.min(maxSeedanceDur, coerceDurationSec(p.duration, 5, 10)));
    } else if (hasRawAudioDur) {
      dur = Math.max(4, Math.min(maxSeedanceDur, coerceDurationSec(rawAudioDur, 5, 10)));
    }

    if (isSeedance26 && resStr === '480p') {
      resStr = '720p';
    }

    if (
      !isSeedance26 &&
      !hasDraftUpscale &&
      ((isDraftFlag && !isSeedance20) || resStr === '480p')
    ) {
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
      else if (resStr === '1080p' || resStr === '2k') base *= 1.25;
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

export const estimateFrontendNodeCostCny = estimateGenerationCostCny;

/* ==========================================================================
   7. Director-Prompt -> Verbatim Spoken-Script Extractor
      (Exact 1:1 mirror of `backend/app/services/tts_prompt_sanitizer.py`)
   ========================================================================== */

const TTS_QUOTED_SPAN_RE =
  /“([^”]{1,2000})”|「([^」]{1,2000})」|『([^』]{1,2000})』|"([^"\r\n]{1,2000})"/g;

const TTS_SEEDANCE_INLINE_SPEECH_RE = /\{[^{}\r\n]{1,120}\+\{([^{}]{1,1000})\}\}/g;

const TTS_AT_AUDIO_REF_RE =
  /@(?:音频|视频|Audio|Video)\s*\d+|(?:参考|借鉴|沿用|使用|复刻|克隆|模仿)\s*@[A-Za-z0-9_\u4e00-\u9fff-]{1,32}/i;

const TTS_DIRECTOR_TIMBRE_CUE_RE =
  /(?:(?:音色|声线|嗓音)\s*(?:严格)?(?:参考|借鉴|沿用|保持|对齐|一致|复刻|克隆)|(?:只|仅)(?:借鉴|参考|保留|提取)[^。！？!?\r\n]{0,16}(?:音色|声线|嗓音)|参考\s*(?:上传|原片|原|所给|上述|该|这段)?(?:音频|原声|干声|录音|样本|人声|视频|片段)[^。！？!?\r\n“”"「」『』]{0,28}(?:音色|声线|嗓音))/i;

const TTS_SPEECH_MANNER_CUE_RE =
  /(?:以|用|带着|按|保持)[^“”"「」『』\r\n]{1,90}(?:语气|口吻|语调|语速|嗓音|童声|男声|女声|音色|情绪)[^“”"「」『』\r\n]{0,40}(?:说|道|喊|问|宣布|开口|念|朗读|读出|讲|唱|吼|嚷|叹|低语|嘀咕)\s*[：:]?/;

const TTS_RECORDING_META_CUE_RE =
  /(?:无配乐|不加背景音乐|无背景音乐|无背景音|无\s*BGM|无伴奏|无环境杂音|无混响|只有(?:干净|清晰)(?:的)?(?:人声|干声|童声|男声|女声|口播)|干净干声|纯干声|纯人声干声|重音(?:轻)?落在|句间(?:只)?留[^，,。；;]{0,12}气口|不要(?:带)?哭腔|去掉(?:剧烈)?哭腔)/i;

const TTS_META_QUOTE_PREFIX_RE =
  /(?:重音(?:轻)?落在|强调|突出(?:关键词)?|不要(?:念|读|说)|勿(?:念|读|说)|禁(?:念|读|说)|避免(?:念出)?|关键词(?:为|是)?)\s*[：:]?\s*$/;

const TTS_CHAINED_QUOTE_GLUE_RE = /^[\s、，,和与及或/]+$/;

const TTS_CHAINED_DIALOGUE_GLUE_RE = /^[\s、，,。；;！？!?…—\-]+$/;

const TTS_DESCRIPTIVE_QUOTE_PREFIX_RE =
  /(?:像|如同?|仿佛|好似|类似|所谓|名为|叫做|称为)\s*$/;

const TTS_DESCRIPTIVE_QUOTE_SUFFIX_RE =
  /^\s*(?:一样|一般|似的|般|的?(?:风格|感觉|质感|腔调|口吻))/;

const TTS_SPEECH_VERB_PREFIX_RE =
  /(?:说|说道|喊|喊道|大吼|怒吼|吼|吼道|嚷|嚷道|喝问|质问|追问|反问|问|问道|宣布|开口(?:说)?|念(?:道|出)?|朗读|读出|讲(?:述|道)?|唱(?:道|出)?|叹(?:气|道)|嘀咕|低语|轻声(?:说)?|冷笑(?:道)?|哽咽(?:道)?|咆哮(?:道)?|呢喃|喃喃(?:道)?|回应|回答|补一句|接着(?:说)?|台词(?:内容)?(?:为|是|逐字为|逐字是)?)\s*[：:]?\s*$/;

const TTS_COLON_INTRO_PREFIX_RE = /[：:]\s*$/;

const TTS_UNQUOTED_AT_AUDIO_PREFIX_RE =
  /^\s*(?:参考\s*)?[^。！？!?\r\n]{0,80}(?:@(?:音频|视频|Audio|Video)\s*\d+|(?:参考|借鉴|沿用|使用|复刻|克隆)\s*@[A-Za-z0-9_\u4e00-\u9fff-]{1,32})[^：:\r\n]{0,90}(?:说|说道|喊|问|宣布|念|朗读|唱|吼|嚷|台词(?:内容)?(?:为|是)?)\s*[：:]\s*([\s\S]+?)\s*$/i;

const TTS_TRAILING_RECORDING_CLAUSE_RE =
  /[；;。！？!?][”"」』]?\s*(?:(?:只有(?:干净|清晰)[^。；;\r\n]{0,20}|干净干声|纯干声)[，,、\s]*)?(?:无配乐|不加背景音乐|无背景音乐|无背景音|无\s*BGM)(?:[、，,\s]*无其他声音)?[。！!]?\s*$/i;

const TTS_TERMINAL_PUNCT_CHARS = new Set([...'。！？!?…；;，,、：:.']);

const TTS_ASCII_ALNUM_RE = /^[A-Za-z0-9]/;

function joinTtsDialoguePieces(pieces: string[]): string {
  const cleaned: string[] = [];
  for (const p of pieces) {
    const s = p.trim();
    if (s) cleaned.push(s);
  }
  if (cleaned.length === 0) return '';
  if (cleaned.length === 1) return cleaned[0];
  const buf: string[] = [];
  for (let idx = 0; idx < cleaned.length; idx += 1) {
    const seg = cleaned[idx];
    if (idx > 0) {
      const prev = buf[buf.length - 1];
      const lastChar = prev[prev.length - 1] ?? '';
      const bothAscii =
        lastChar.length > 0 && lastChar.charCodeAt(0) < 128 && TTS_ASCII_ALNUM_RE.test(seg);
      if (!TTS_TERMINAL_PUNCT_CHARS.has(lastChar)) {
        buf.push(bothAscii ? ', ' : '，');
      } else if (bothAscii) {
        buf.push(' ');
      }
    }
    buf.push(seg);
  }
  return buf.join('');
}

/**
 * Extract pure spoken dialogue when `rawPrompt` is an LLM / Seed Audio 1.5 director prompt.
 * Guarantees zero false-positive mangling on normal spoken lines, tutorials, or audiobook
 * narration containing quotation marks.
 */
export function extractSpokenScriptForVerbatimTts(
  rawPrompt: string | null | undefined,
): { text: string; wasExtracted: boolean } {
  const text = (rawPrompt ?? '').trim();
  if (!text) {
    return { text: '', wasExtracted: false };
  }

  // 1. Seedance inline speech blocks `{lang+style+role+{dialogue}}`
  const seedanceMatches = Array.from(text.matchAll(TTS_SEEDANCE_INLINE_SPEECH_RE))
    .map((m) => (m[1] ?? '').trim())
    .filter(Boolean);
  if (seedanceMatches.length > 0) {
    const joinedSd = joinTtsDialoguePieces(seedanceMatches);
    if (joinedSd && joinedSd !== text) {
      return { text: joinedSd, wasExtracted: true };
    }
  }

  // 2. Quoted dialogue inside director-framed prompt
  const matches = Array.from(text.matchAll(TTS_QUOTED_SPAN_RE));
  if (matches.length > 0) {
    const outsideParts: string[] = [];
    let cursor = 0;
    for (const m of matches) {
      const start = m.index ?? 0;
      const end = start + m[0].length;
      outsideParts.push(text.slice(cursor, start));
      outsideParts.push(' ');
      cursor = end;
    }
    outsideParts.push(text.slice(cursor));
    const outsideText = outsideParts.join('');

    const hasAtAudio = TTS_AT_AUDIO_REF_RE.test(outsideText);
    const hasDirectorTimbre = TTS_DIRECTOR_TIMBRE_CUE_RE.test(outsideText);
    const hasMannerAndMeta =
      TTS_SPEECH_MANNER_CUE_RE.test(outsideText) && TTS_RECORDING_META_CUE_RE.test(outsideText);
    const isDirectorPrompt = hasAtAudio || hasDirectorTimbre || hasMannerAndMeta;

    if (isDirectorPrompt) {
      const speechVerbPieces: string[] = [];
      const nonMetaPieces: string[] = [];
      let prevWasMeta = false;
      let prevWasSpeech = false;
      let sawSpeechIntro = false;
      let prevEnd = -1;

      for (const m of matches) {
        const inner = ([m[1], m[2], m[3], m[4]].find((g) => g !== undefined) ?? '').trim();
        if (!inner) continue;
        const start = m.index ?? 0;
        const end = start + m[0].length;
        const between = prevEnd >= 0 ? text.slice(prevEnd, start) : text.slice(0, start);
        const prefixWindow = text.slice(Math.max(0, start - 32), start);
        const suffixWindow = text.slice(end, Math.min(text.length, end + 16));

        const isChainedMeta =
          prevWasMeta && prevEnd >= 0 && TTS_CHAINED_QUOTE_GLUE_RE.test(between);
        const isDirectMeta = TTS_META_QUOTE_PREFIX_RE.test(prefixWindow);

        if (isDirectMeta || isChainedMeta) {
          prevWasMeta = true;
          prevWasSpeech = false;
          prevEnd = end;
          continue;
        }

        prevWasMeta = false;
        const isSpeechIntro = TTS_SPEECH_VERB_PREFIX_RE.test(prefixWindow);
        const isDescriptive =
          !isSpeechIntro &&
          (TTS_DESCRIPTIVE_QUOTE_PREFIX_RE.test(prefixWindow) ||
            TTS_DESCRIPTIVE_QUOTE_SUFFIX_RE.test(suffixWindow));
        if (isDescriptive) {
          prevWasSpeech = false;
          prevEnd = end;
          continue;
        }

        const isFollowupSpeech =
          sawSpeechIntro &&
          (TTS_COLON_INTRO_PREFIX_RE.test(prefixWindow) ||
            (prevWasSpeech && prevEnd >= 0 && TTS_CHAINED_DIALOGUE_GLUE_RE.test(between)));

        prevEnd = end;
        nonMetaPieces.push(inner);
        if (isSpeechIntro || isFollowupSpeech) {
          sawSpeechIntro = true;
          prevWasSpeech = true;
          speechVerbPieces.push(inner);
        } else {
          prevWasSpeech = false;
        }
      }

      const chosen = speechVerbPieces.length > 0 ? speechVerbPieces : nonMetaPieces;
      const joined = joinTtsDialoguePieces(chosen);
      if (joined && joined !== text) {
        return { text: joined, wasExtracted: true };
      }
    }
  }

  // 3. Unquoted `@音频1 ... 说：...` fallback
  const unquotedMatch = TTS_UNQUOTED_AT_AUDIO_PREFIX_RE.exec(text);
  if (unquotedMatch) {
    let body = (unquotedMatch[1] ?? '').trim();
    body = body.replace(TTS_TRAILING_RECORDING_CLAUSE_RE, '').trim();
    if (body && body !== text) {
      return { text: body, wasExtracted: true };
    }
  }

  return { text, wasExtracted: false };
}

const NON_VERBATIM_SEED10_PURPOSES = new Set([
  'music',
  'sfx',
  'bgm',
  'sound_effect',
  'separate',
  'split',
  'stem',
  'stems',
  'dubbing',
  'dub',
  'translate_dub',
]);

const MINIMAX_TTS_PARALINGUISTIC_TAG_RE =
  /<#\d+(?:\.\d+)?#>|\((?:laughs|chuckle|coughs|clear-throat|groans|breath|pant|inhale|exhale|gasps|sniffs|sighs|snorts|burps|lip-smacking|humming|hissing|emm|whistles|sneezes|crying|applause|yawns)\)/gi;

export function stripMiniMaxTtsTags(rawText: string | null | undefined): string {
  const s = String(rawText ?? '');
  if (!s) return '';
  return s
    .replace(MINIMAX_TTS_PARALINGUISTIC_TAG_RE, '')
    .replace(/[ \t]{2,}/g, ' ')
    .trim();
}

export function isVerbatimTtsAudioTarget(
  canonicalModel: string,
  purpose?: string | null,
): boolean {
  const normModel = String(canonicalModel ?? '').trim();
  if (!normModel) return false;
  if (
    isVoiceCloneAudioModel(normModel) ||
    isMiniMaxSpeechModel(normModel) ||
    normModel.toLowerCase() === 'deepseek:deepseek-tts'
  ) {
    return true;
  }
  const normalizedAudioModel = tryNormalizeNodeModel('audio', normModel) ?? normModel;
  if (isMiniMaxSpeechModel(normalizedAudioModel)) {
    return true;
  }
  if (normalizedAudioModel === 'volcengine:seed-audio-1.0') {
    const normPurpose = String(purpose ?? '').trim().toLowerCase();
    return !NON_VERBATIM_SEED10_PURPOSES.has(normPurpose);
  }
  return false;
}

const REVERSIBLE_AUDIO_PROMPT_CACHE_LIMIT = 200;
const reversibleAudioPromptCache = new Map<
  string,
  { directorPrompt: string; extractedScript: string }
>();

function setReversibleAudioPromptCache(
  key: string,
  entry: { directorPrompt: string; extractedScript: string },
): void {
  if (!key) return;
  if (reversibleAudioPromptCache.has(key)) {
    reversibleAudioPromptCache.delete(key);
  } else if (reversibleAudioPromptCache.size >= REVERSIBLE_AUDIO_PROMPT_CACHE_LIMIT) {
    const oldestKey = reversibleAudioPromptCache.keys().next().value;
    if (oldestKey !== undefined) {
      reversibleAudioPromptCache.delete(oldestKey);
    }
  }
  reversibleAudioPromptCache.set(key, entry);
}

export function resolveAudioPromptForModelSwitch(
  cacheKey: string,
  nextCanonicalModel: string,
  nextPurpose: string | null | undefined,
  currentPrompt: string,
): { nextPrompt: string; action: 'extracted' | 'restored' | 'unchanged' } {
  const key = String(cacheKey ?? '').trim();
  const prevCached = key ? reversibleAudioPromptCache.get(key) : undefined;

  if (isVerbatimTtsAudioTarget(nextCanonicalModel, nextPurpose)) {
    if (!currentPrompt.trim()) {
      return { nextPrompt: currentPrompt, action: 'unchanged' };
    }
    const isTargetMiniMaxSpeech = isMiniMaxSpeechModel(nextCanonicalModel);
    const extracted = extractSpokenScriptForVerbatimTts(currentPrompt);
    const candidateText = extracted.wasExtracted && extracted.text ? extracted.text : currentPrompt;
    const sanitizedText = isTargetMiniMaxSpeech
      ? candidateText
      : stripMiniMaxTtsTags(candidateText);
    if (sanitizedText && sanitizedText !== currentPrompt) {
      const directorPrompt =
        prevCached && currentPrompt.trim() === prevCached.extractedScript.trim()
          ? prevCached.directorPrompt
          : currentPrompt;
      setReversibleAudioPromptCache(key, {
        directorPrompt,
        extractedScript: sanitizedText,
      });
      return { nextPrompt: sanitizedText, action: 'extracted' };
    }
    return { nextPrompt: currentPrompt, action: 'unchanged' };
  }

  if (prevCached) {
    if (currentPrompt.trim() === prevCached.extractedScript.trim()) {
      return { nextPrompt: prevCached.directorPrompt, action: 'restored' };
    }
    if (key) {
      reversibleAudioPromptCache.delete(key);
    }
  }
  return { nextPrompt: currentPrompt, action: 'unchanged' };
}
