import type { ProductionBibleData } from '@/types/canvas';

export const PRODUCTION_BIBLE_RATIO_OPTIONS = [
  '16:9',
  '9:16',
  '1:1',
  '4:3',
  '3:4',
  '21:9',
  '2:3',
  '3:2',
  '4:5',
] as const;

export type ProductionBibleRatioOption = (typeof PRODUCTION_BIBLE_RATIO_OPTIONS)[number];

export const RATIO_OPTIONS = PRODUCTION_BIBLE_RATIO_OPTIONS;

export const PRODUCTION_BIBLE_TEXT_KEYS = [
  'visual_style',
  'color_palette',
  'lighting',
  'camera_language',
  'audio_pacing',
  'negative_constraints',
] as const;

export type ProductionBibleTextKey = (typeof PRODUCTION_BIBLE_TEXT_KEYS)[number];

const BIBLE_NON_CONTENT_KEYS = new Set([
  'preset_managed_keys',
  'fallback_default_ratio',
  'updated_at',
]);

const BIBLE_META_KEYS = new Set([
  'preset_style_id',
  'preset_format_id',
  'preset_style_title',
  'preset_format_title',
  'preset_managed_keys',
  'fallback_default_ratio',
  'updated_at',
]);

function hasActiveSafeZones(safeZones: unknown): boolean {
  if (typeof safeZones === 'string') return Boolean(safeZones.trim());
  if (!safeZones || typeof safeZones !== 'object') return false;
  const obj = safeZones as Record<string, unknown>;
  if (typeof obj.note === 'string' && obj.note.trim()) return true;
  return (
    (typeof obj.top_pct === 'number' && obj.top_pct > 0) ||
    (typeof obj.bottom_pct === 'number' && obj.bottom_pct > 0) ||
    (typeof obj.right_pct === 'number' && obj.right_pct > 0) ||
    (typeof obj.left_pct === 'number' && obj.left_pct > 0)
  );
}

export function hasActiveProductionBible(bible?: ProductionBibleData | null): boolean {
  if (!bible || typeof bible !== 'object') return false;
  if (typeof bible.default_ratio === 'string' && bible.default_ratio.trim()) return true;
  for (const key of PRODUCTION_BIBLE_TEXT_KEYS) {
    const val = bible[key];
    if (typeof val === 'string' && val.trim()) return true;
  }
  if (
    (typeof bible.preset_style_id === 'string' && bible.preset_style_id.trim()) ||
    (typeof bible.preset_format_id === 'string' && bible.preset_format_id.trim()) ||
    (typeof bible.preset_style_title === 'string' && bible.preset_style_title.trim()) ||
    (typeof bible.preset_format_title === 'string' && bible.preset_format_title.trim())
  ) {
    return true;
  }
  if (hasActiveSafeZones(bible.safe_zones)) return true;
  for (const [k, v] of Object.entries(bible)) {
    if (BIBLE_NON_CONTENT_KEYS.has(k)) continue;
    if (typeof v === 'string' && v.trim()) return true;
  }
  return false;
}

export function countActiveProductionBibleFields(bible?: ProductionBibleData | null): number {
  if (!bible || typeof bible !== 'object') return 0;
  let count = 0;
  if (typeof bible.default_ratio === 'string' && bible.default_ratio.trim()) {
    count += 1;
  }
  for (const key of PRODUCTION_BIBLE_TEXT_KEYS) {
    const val = bible[key];
    if (typeof val === 'string' && val.trim()) {
      count += 1;
    }
  }
  if (hasActiveSafeZones(bible.safe_zones)) {
    count += 1;
  }
  if (count === 0 && hasActiveProductionBible(bible)) {
    return 1;
  }
  return count;
}

export function resolveProductionBibleSubtitle(bible?: ProductionBibleData | null): string {
  if (!bible || typeof bible !== 'object') return '已设定全局画布基调';
  const presetTitles = [bible.preset_style_title, bible.preset_format_title]
    .map((s) => (typeof s === 'string' ? s.trim() : ''))
    .filter(Boolean);
  const parts: string[] = [];
  if (presetTitles.length > 0) {
    parts.push(`预设：${presetTitles.join(' + ')}`);
  }
  if (typeof bible.default_ratio === 'string' && bible.default_ratio.trim()) {
    parts.push(`画幅 ${bible.default_ratio.trim()}`);
  }
  const primaryText = [
    bible.visual_style,
    bible.safe_zones,
    bible.lighting,
    bible.camera_language,
    bible.color_palette,
    bible.negative_constraints,
    bible.audio_pacing,
  ];
  for (const val of primaryText) {
    if (typeof val === 'string' && val.trim()) {
      parts.push(val.trim());
      break;
    }
  }
  if (parts.length === 0) {
    for (const [k, v] of Object.entries(bible)) {
      if (BIBLE_META_KEYS.has(k) || k === 'default_ratio') continue;
      if (typeof v === 'string' && v.trim()) {
        parts.push(v.trim());
        break;
      }
    }
  }
  return parts.join(' · ') || '已设定全局画布基调';
}

export function buildUpdatedProductionBible(
  draft: {
    default_ratio?: string | null;
    visual_style?: string | null;
    color_palette?: string | null;
    lighting?: string | null;
    camera_language?: string | null;
    audio_pacing?: string | null;
    negative_constraints?: string | null;
  },
  prev?: ProductionBibleData | null,
): ProductionBibleData | null {
  const next: ProductionBibleData = {};

  const cleanRatio = (draft.default_ratio ?? '').trim();
  if (cleanRatio) {
    next.default_ratio = cleanRatio;
  }

  for (const key of PRODUCTION_BIBLE_TEXT_KEYS) {
    const cleanVal = (draft[key] ?? '').trim();
    if (cleanVal) {
      next[key] = cleanVal;
    }
  }

  if (prev) {
    if (prev.safe_zones && hasActiveSafeZones(prev.safe_zones)) {
      next.safe_zones = prev.safe_zones;
    }
    if (typeof prev.preset_style_id === 'string' && prev.preset_style_id.trim()) {
      next.preset_style_id = prev.preset_style_id.trim();
    }
    if (typeof prev.preset_style_title === 'string' && prev.preset_style_title.trim()) {
      next.preset_style_title = prev.preset_style_title.trim();
    }
    if (typeof prev.preset_format_id === 'string' && prev.preset_format_id.trim()) {
      next.preset_format_id = prev.preset_format_id.trim();
    }
    if (typeof prev.preset_format_title === 'string' && prev.preset_format_title.trim()) {
      next.preset_format_title = prev.preset_format_title.trim();
    }

    if (Array.isArray(prev.preset_managed_keys) && prev.preset_managed_keys.length > 0) {
      const survivingManaged = prev.preset_managed_keys.filter((managedKey) => {
        if (managedKey === 'safe_zones') {
          return Boolean(next.safe_zones);
        }
        if (managedKey === 'default_ratio') {
          const prevVal = (prev.default_ratio ?? '').trim();
          return Boolean(cleanRatio) && cleanRatio === prevVal;
        }
        if ((PRODUCTION_BIBLE_TEXT_KEYS as readonly string[]).includes(managedKey)) {
          const k = managedKey as ProductionBibleTextKey;
          const prevVal = (prev[k] ?? '').trim();
          const curVal = (draft[k] ?? '').trim();
          return Boolean(curVal) && curVal === prevVal;
        }
        return false;
      });
      if (survivingManaged.length > 0) {
        next.preset_managed_keys = survivingManaged;
      }
    }
  }

  // If the user cleared every structured field and safe zone, clear the entire bible cleanly
  const hasAnyStructuredContent =
    Boolean(next.default_ratio) ||
    PRODUCTION_BIBLE_TEXT_KEYS.some((k) => Boolean(next[k])) ||
    hasActiveSafeZones(next.safe_zones);

  if (!hasAnyStructuredContent) {
    return null;
  }

  return next;
}
