/* ==========================================================================
   Zero-dependency Media Parameter & Image MIME Parsing Utilities (SSOT)
   ========================================================================== */

export const MAX_AUDIO_REFS_FOR_AUDIO_CLONE = 3;
export const MAX_AUDIO_REFS_FOR_VOICE_CLONE = 1;

export function coerceParamBool(val: unknown, fallback = false): boolean {
  if (typeof val === 'boolean') return val;
  if (typeof val === 'number') return Number.isFinite(val) ? val !== 0 : fallback;
  if (typeof val === 'string') {
    const s = val.trim().toLowerCase();
    if (s === '1' || s === 'true' || s === 'yes' || s === 'on') return true;
    if (s === '0' || s === 'false' || s === 'no' || s === 'off') return false;
    return fallback;
  }
  return fallback;
}

function extractUrlFromMediaObject(rec: Record<string, unknown>): string {
  if (typeof rec.url === 'string' && rec.url.trim()) {
    return rec.url.trim();
  }
  if (typeof rec.image_url === 'string' && rec.image_url.trim()) {
    return rec.image_url.trim();
  }
  return '';
}

export function extractMediaUrlStrings(raw: unknown): string[] {
  if (typeof raw === 'string') {
    const s = raw.trim();
    return s ? [s] : [];
  }
  if (Array.isArray(raw)) {
    const urls: string[] = [];
    for (const item of raw) {
      if (typeof item === 'string') {
        const s = item.trim();
        if (s) urls.push(s);
      } else if (item && typeof item === 'object' && !Array.isArray(item)) {
        const s = extractUrlFromMediaObject(item as Record<string, unknown>);
        if (s) urls.push(s);
      }
    }
    return urls;
  }
  if (raw && typeof raw === 'object') {
    const s = extractUrlFromMediaObject(raw as Record<string, unknown>);
    return s ? [s] : [];
  }
  return [];
}

export function inferImageMimeFromUrl(rawUrl?: string | null): string | null {
  if (typeof rawUrl !== 'string') return null;
  const trimmed = rawUrl.trim();
  if (!trimmed) return null;

  if (/^data:image\//i.test(trimmed)) {
    const m = /^data:(image\/[a-z0-9.+-]+)/i.exec(trimmed);
    if (!m) return null;
    const mime = m[1].toLowerCase();
    if (mime === 'image/jpg') return 'image/jpeg';
    return mime;
  }

  let pathname = trimmed;
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed)) {
    try {
      pathname = new URL(trimmed).pathname;
    } catch {
      pathname = trimmed;
    }
  }
  const clean = (pathname.split(/[?#]/)[0] ?? '').toLowerCase();
  if (clean.endsWith('.png')) return 'image/png';
  if (clean.endsWith('.jpg') || clean.endsWith('.jpeg')) return 'image/jpeg';
  if (clean.endsWith('.webp')) return 'image/webp';
  if (clean.endsWith('.gif')) return 'image/gif';
  if (clean.endsWith('.bmp')) return 'image/bmp';
  if (clean.endsWith('.tiff') || clean.endsWith('.tif')) return 'image/tiff';
  if (clean.endsWith('.avif')) return 'image/avif';
  if (clean.endsWith('.heic')) return 'image/heic';
  if (clean.endsWith('.heif')) return 'image/heif';
  if (clean.endsWith('.svg')) return 'image/svg+xml';
  return null;
}
