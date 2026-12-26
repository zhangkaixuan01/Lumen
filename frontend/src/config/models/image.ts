import { type ImageRatio, type ImageResolution } from './catalog';
import {
  isQwenImage30ProModel,
  isSeedream50FlashModel,
  isSeedream50ProModel,
  isWan27ImageProModel,
} from './names';
import { resolveCanonicalNodeModel } from './normalization';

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
