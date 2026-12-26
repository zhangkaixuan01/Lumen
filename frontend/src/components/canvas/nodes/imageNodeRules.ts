import { extractMediaUrlStrings } from '@/lib/mediaParams';

export function collectParamImageUrls(params?: Record<string, unknown> | null): string[] {
  if (!params) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of [params.reference_images, params.reference_image_url, params.image_url]) {
    for (const s of extractMediaUrlStrings(raw)) {
      if (!seen.has(s)) {
        seen.add(s);
        out.push(s);
      }
    }
  }
  return out;
}
