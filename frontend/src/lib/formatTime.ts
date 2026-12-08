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
 * Six soft prismatic blurred mesh cover gradients (#6EAFFE · #9496FD · #68E9C3 · #F5FAA0 · #FF6F78).
 */
const COVER_PALETTES = [
  'radial-gradient(68% 64% at 74% 28%, rgba(148, 150, 253, 0.34) 0%, transparent 72%), radial-gradient(58% 58% at 22% 78%, rgba(110, 175, 254, 0.32) 0%, transparent 72%), radial-gradient(48% 48% at 62% 80%, rgba(255, 111, 120, 0.18) 0%, transparent 70%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  'radial-gradient(64% 62% at 28% 30%, rgba(104, 233, 195, 0.32) 0%, transparent 72%), radial-gradient(60% 58% at 76% 70%, rgba(110, 175, 254, 0.28) 0%, transparent 72%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  'radial-gradient(62% 60% at 70% 34%, rgba(255, 111, 120, 0.28) 0%, transparent 72%), radial-gradient(58% 58% at 26% 72%, rgba(148, 150, 253, 0.3) 0%, transparent 72%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  'radial-gradient(64% 60% at 32% 68%, rgba(148, 150, 253, 0.34) 0%, transparent 72%), radial-gradient(52% 52% at 74% 26%, rgba(245, 250, 160, 0.26) 0%, transparent 70%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  'radial-gradient(62% 58% at 76% 72%, rgba(104, 233, 195, 0.28) 0%, transparent 70%), radial-gradient(58% 58% at 26% 26%, rgba(148, 150, 253, 0.3) 0%, transparent 72%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
  'radial-gradient(64% 62% at 64% 28%, rgba(110, 175, 254, 0.34) 0%, transparent 72%), radial-gradient(54% 54% at 28% 74%, rgba(255, 111, 120, 0.22) 0%, transparent 70%), linear-gradient(135deg, var(--lm-cover-start) 0%, var(--lm-cover-end) 100%)',
];

export function getCanvasCoverGradient(seed: string): string {
  let hash = 0;
  for (let i = 0; i < seed.length; i += 1) {
    hash = (hash * 31 + seed.charCodeAt(i)) >>> 0;
  }
  return COVER_PALETTES[hash % COVER_PALETTES.length];
}
