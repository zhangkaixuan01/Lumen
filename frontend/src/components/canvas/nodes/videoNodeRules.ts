import { type VideoMode } from '@/config/models';

export function formatVideoResolutionDisplay(rawRes: string): string {
  const lower = rawRes.trim().toLowerCase();
  if (lower === '4k') return '4K';
  if (lower === '2k') return '2K';
  if (lower === '1080p') return '1080P';
  if (lower === '768p') return '768P';
  if (lower === '720p') return '720P';
  if (lower === '480p') return '480P';
  return rawRes.toUpperCase();
}

export function deriveVideoResolutionLabel(width: number, height: number): string {
  if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
    return '';
  }
  const shortSide = Math.min(width, height);
  if (shortSide >= 2100) return '4K';
  if (shortSide >= 1400) return '2K';
  if (shortSide >= 1000) return '1080P';
  if (shortSide >= 750) return '768P';
  if (shortSide >= 680) return '720P';
  if (shortSide >= 460) return '480P';
  return `${Math.round(shortSide)}P`;
}

export function formatBusyElapsed(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  if (safe < 60) return `${safe}s`;
  const m = Math.floor(safe / 60);
  const s = safe % 60;
  return `${m}m ${String(s).padStart(2, '0')}s`;
}

export interface FrameRefItem {
  url: string;
  title: string;
  sourceNodeId?: string;
  edgeId?: string;
}

export function sameFrameRef(a: FrameRefItem | null, b: FrameRefItem | null): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.url === b.url &&
    a.title === b.title &&
    a.sourceNodeId === b.sourceNodeId &&
    a.edgeId === b.edgeId
  );
}

export function isExplicitNonKeyframeVideoMode(rawMode: unknown): boolean {
  return rawMode === 'reference' || rawMode === 'edit' || rawMode === 'extend';
}

export function resolveVideoModeFromParams(
  params: Record<string, unknown> | undefined,
  hasSlottedKeyframeEdge = false,
): VideoMode {
  const rawMode = String(params?.video_mode ?? '').trim().toLowerCase();
  const rawOmni = String(params?.omni_reference_task_type ?? '').trim().toLowerCase();
  if (rawMode === 'first_last') return 'first_last';
  if (rawMode === 'edit' || (!rawMode && rawOmni === 'edit')) return 'edit';
  if (rawMode === 'extend' || (!rawMode && rawOmni === 'extend')) return 'extend';
  if (rawMode === 'reference') return 'reference';
  const hasParamFrameUrl =
    (typeof params?.first_frame_url === 'string' && Boolean(params.first_frame_url)) ||
    (typeof params?.last_frame_url === 'string' && Boolean(params.last_frame_url));
  if (hasSlottedKeyframeEdge || hasParamFrameUrl) return 'first_last';
  return 'reference';
}
