import type { LocaleCode } from '@/store/usePreferencesStore';

/**
 * Parse ISO or SQLite UTC timestamp into epoch milliseconds.
 * Appends 'Z' to timezone-naive UTC strings (e.g. "2026-12-04T05:24:03.123456" or "2026-12-04 05:24:03").
 */
export function parseUtcMs(iso?: string | null): number {
  if (!iso) return 0;
  const trimmed = iso.trim();
  if (!trimmed) return 0;
  const withT = /^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}/.test(trimmed)
    ? trimmed.replace(/\s+/, 'T')
    : trimmed;
  const clampedFraction = withT.replace(/(\.\d{3})\d+/, '$1');
  const hasTime = clampedFraction.includes('T');
  const hasTz = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(clampedFraction);
  const candidate = hasTime && !hasTz ? `${clampedFraction}Z` : clampedFraction;
  const ms = Date.parse(candidate);
  return Number.isNaN(ms) ? 0 : ms;
}

/**
 * Format ISO timestamp into localized relative time (zh-CN / zh-TW / en).
 */
export function formatRelativeTime(
  isoString?: string | null,
  locale: LocaleCode = 'zh-CN',
): string {
  const fallback =
    locale === 'en' ? 'just now' : locale === 'zh-TW' ? '剛剛' : '刚刚';
  const then = parseUtcMs(isoString);
  if (!then) return fallback;

  const diffSec = Math.max(0, Math.floor((Date.now() - then) / 1000));
  if (diffSec < 45) {
    return locale === 'en' ? 'a few seconds ago' : locale === 'zh-TW' ? '幾秒前' : '几秒前';
  }
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) {
    return locale === 'en'
      ? `${diffMin}m ago`
      : locale === 'zh-TW'
        ? `${diffMin} 分鐘前`
        : `${diffMin} 分钟前`;
  }
  const diffHour = Math.floor(diffMin / 60);
  if (diffHour < 24) {
    return locale === 'en'
      ? `${diffHour}h ago`
      : locale === 'zh-TW'
        ? `${diffHour} 小時前`
        : `${diffHour} 小时前`;
  }
  const diffDay = Math.floor(diffHour / 24);
  if (diffDay < 30) {
    return locale === 'en' ? `${diffDay}d ago` : `${diffDay} 天前`;
  }
  const diffMonth = Math.floor(diffDay / 30);
  return locale === 'en'
    ? `${diffMonth}mo ago`
    : locale === 'zh-TW'
      ? `${diffMonth} 個月前`
      : `${diffMonth} 个月前`;
}

/**
 * Six monochrome soft single-hue cover washes aligned with Lumen's mist palette
 * (strictly ONE color family per card — no multi-color mixing).
 */
const COVER_PALETTES = [
  // 1. Soft Sky Blue
  'radial-gradient(85% 85% at 72% 28%, rgba(116, 190, 250, 0.34) 0%, rgba(116, 190, 250, 0.1) 52%, transparent 82%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  // 2. Soft Iris Lavender
  'radial-gradient(85% 85% at 30% 68%, rgba(164, 146, 244, 0.32) 0%, rgba(164, 146, 244, 0.09) 52%, transparent 82%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  // 3. Soft Ice Aqua
  'radial-gradient(85% 85% at 28% 30%, rgba(110, 218, 242, 0.32) 0%, rgba(110, 218, 242, 0.09) 52%, transparent 82%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  // 4. Soft Warm Apricot
  'radial-gradient(85% 85% at 70% 68%, rgba(248, 188, 134, 0.32) 0%, rgba(248, 188, 134, 0.09) 52%, transparent 82%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  // 5. Soft Petal Rose
  'radial-gradient(85% 85% at 68% 32%, rgba(240, 162, 186, 0.3) 0%, rgba(240, 162, 186, 0.09) 52%, transparent 82%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  // 6. Soft Periwinkle
  'radial-gradient(85% 85% at 34% 34%, rgba(128, 158, 244, 0.32) 0%, rgba(128, 158, 244, 0.09) 52%, transparent 82%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
];

export function getCanvasCoverGradient(seed: string): string {
  let hash = 0;
  for (let i = 0; i < seed.length; i += 1) {
    hash = (hash * 31 + seed.charCodeAt(i)) >>> 0;
  }
  return COVER_PALETTES[hash % COVER_PALETTES.length];
}
