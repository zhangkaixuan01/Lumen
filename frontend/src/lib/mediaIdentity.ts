import type { MediaNodeData } from '@/types/canvas';

// Refreshing a signed URL must not destroy an in-progress mask or selection.
// Retain all content selectors (e.g. versionId and image processing options).
function mediaLocator(url: string) {
  const query = url.indexOf('?');
  if (query < 0) return url;
  const params = new URLSearchParams(url.slice(query + 1));
  const fields = Array.from(params.keys());
  if (!fields.some(name => /^(?:x-(?:tos|amz|oss|goog)-)?signature$/i.test(name))) return url;
  for (const name of fields) {
    if (/^(?:x-(?:tos|amz|oss|goog)-(signature|algorithm|credential|date|expires|security-token|signedheaders)|signature|expires|accesskeyid|ossaccesskeyid)$/i.test(name)) {
      params.delete(name);
    }
  }
  return url.slice(0, query) + (params.size ? '?' + params.toString() : '');
}

export function studioSourceKey(output: MediaNodeData['output']) {
  return JSON.stringify([
    output?.active_version, output?.active_version_id, output?.asset_id, output?.object_key,
    mediaLocator(output?.url || output?.thumbnail_url || ''),
  ]);
}

// Only send persistent identifiers. Signed URLs must not enter request payloads.
export function expectedSource(output: MediaNodeData['output']) {
  return {
    active_version: output?.active_version,
    active_version_id: output?.active_version_id,
    asset_id: output?.asset_id,
    object_key: output?.object_key,
  };
}

export type ExpectedSource = ReturnType<typeof expectedSource>;
