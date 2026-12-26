import {
  HAILUO_23_VIDEO_DURATIONS,
  HAPPYWAN_VIDEO_DURATIONS,
  KLING_45_VIDEO_DURATIONS,
  KLING_V3_VIDEO_DURATIONS,
  SEEDANCE_20_VIDEO_DURATIONS,
  SEEDANCE_25_VIDEO_DURATIONS,
  WAN30_VIDEO_DURATIONS,
  type VideoRatio,
  type VideoResolution,
} from './catalog';
import {
  isHappyWanVideoModel,
  isKling45VideoModel,
  isKlingOmniVideoModel,
  isKlingVideoModel,
  isMiniMaxH3Model,
  isMiniMaxHailuo23Model,
  isSeedance20Model,
  isSeedance25FlashModel,
  isSeedance26Model,
  isWan22S2vModel,
  isWan30VideoModel,
} from './names';
import { resolveCanonicalNodeModel } from './normalization';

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

export function isKeyframeOnlyVideoModel(rawModel?: unknown): boolean {
  const canonical = resolveCanonicalNodeModel('video', rawModel);
  return (
    isMiniMaxHailuo23Model(canonical) ||
    (isKlingVideoModel(canonical) && !isKlingOmniVideoModel(canonical))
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
