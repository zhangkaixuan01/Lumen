import { type VideoMode, type VideoRatio, type VideoResolution } from '@/config/models/catalog';
import {
  isKling45VideoModel,
  isKlingVideoModel,
  isMiniMaxH3Model,
  isMiniMaxHailuo23Model,
  isWan22S2vModel,
} from '@/config/models/names';
import {
  clampVideoDurationForModel,
  clampVideoRatioForModel,
  clampVideoResolutionForModel,
  getVideoModelCapabilities,
  isKeyframeOnlyVideoModel,
} from '@/config/models/video';
import { isDerivedEdge } from '@/lib/edgeMetadata';
import type { LumenEdge } from '@/types/canvas';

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

export interface VideoInput {
  model: string;
  params?: Record<string, unknown>;
  videoMode: VideoMode;
  resolution: VideoResolution;
  duration: number;
  ratio: VideoRatio;
  outputFormat: 'mp4' | 'mov';
  audioOn: boolean;
  webSearchOn: boolean;
  hasAnyVisualRef: boolean;
  hasAnyMediaRef: boolean;
  first: string | null;
  last: string | null;
}

export type VideoChange = Partial<{
  video_mode: VideoMode;
  ratio: VideoRatio;
  resolution: VideoResolution;
  duration: number;
  generate_audio: boolean;
  output_format: 'mp4' | 'mov';
  web_search: boolean;
  first_frame_url: string | null;
  last_frame_url: string | null;
}>;

export function persistentVideoParams(raw?: Record<string, unknown>) {
  const params = { ...raw };
  delete params.draft_task_id;
  return params;
}

export function planVideoParams(input: VideoInput, patch: VideoChange, action: 'edit' | 'run' | 'switch') {
  const { model, hasAnyMediaRef, hasAnyVisualRef } = input;
  const caps = getVideoModelCapabilities(model);
  const lipSync = isWan22S2vModel(model) || Boolean(caps.isAudioDrivenLipSync);
  const mode = lipSync ? 'reference' : patch.video_mode ?? input.videoMode;
  const resolution = clampVideoResolutionForModel(
    patch.resolution ?? input.resolution, model, caps.supportsDraft ? '480p' : '720p',
  );
  const duration = clampVideoDurationForModel(patch.duration ?? input.duration, model, resolution);
  const rawRatio = clampVideoRatioForModel(patch.ratio ?? input.ratio, model);
  const ratio = isMiniMaxH3Model(model) && !hasAnyVisualRef && rawRatio === 'adaptive' ? '16:9' : rawRatio;
  const draft = caps.supportsDraft && resolution === '480p';
  const format = !lipSync && caps.supportsMov && !draft ? patch.output_format ?? input.outputFormat : 'mp4';
  const web = !lipSync && caps.supportsWebSearch && !hasAnyMediaRef && (patch.web_search ?? input.webSearchOn);
  const first = mode !== 'first_last' ? null
    : patch.first_frame_url === undefined ? input.first : patch.first_frame_url;
  const last = mode !== 'first_last' || isMiniMaxHailuo23Model(model) ? null
    : patch.last_frame_url === undefined ? input.last : patch.last_frame_url;
  const params: Record<string, unknown> = {
    ...persistentVideoParams(input.params),
    video_mode: mode,
    resolution,
    is_draft: draft,
    generate_audio: caps.supportsAudioGenerate ? patch.generate_audio ?? input.audioOn : false,
  };
  delete params.with_audio;
  if (model.toLowerCase().includes('seedance') && typeof params.audio === 'boolean') delete params.audio;
  if (isKlingVideoModel(model)) delete params.sound;
  if (action === 'run') params.is_uploaded = false;
  if (lipSync) {
    delete params.generate_audio;
    delete params.ratio;
    delete params.duration;
  } else {
    params.ratio = ratio;
    params.duration = duration;
  }
  // Explicit null clears a slot in the editor. Provider requests omit unused slots.
  if (first || (!lipSync && action === 'edit')) params.first_frame_url = first;
  else delete params.first_frame_url;
  if (last || (!lipSync && action === 'edit')) params.last_frame_url = last;
  else delete params.last_frame_url;
  if (!lipSync && isKlingVideoModel(model) && !isKling45VideoModel(model)) {
    params.kling_mode = resolution === '1080p' ? 'pro' : 'std';
  } else delete params.kling_mode;
  if (mode === 'edit' || mode === 'extend') params.omni_reference_task_type = mode;
  else delete params.omni_reference_task_type;
  if (!lipSync && caps.supportsMov) params.output_format = format;
  else delete params.output_format;
  if (web) params.web_search = true;
  else delete params.web_search;
  return { params, mode, first, last, resolution, duration, ratio, format, web, lipSync, caps };
}

export function planVideoModelSwitch(input: VideoInput, model: string) {
  const caps = getVideoModelCapabilities(model);
  const leavingLipSync = Boolean(isWan22S2vModel(input.model) ||
    getVideoModelCapabilities(input.model).isAudioDrivenLipSync) &&
    !isWan22S2vModel(model) && !caps.isAudioDrivenLipSync;
  const mode = isKeyframeOnlyVideoModel(model) ? 'first_last'
    : leavingLipSync || (!caps.supportsEditExtend && ['edit', 'extend'].includes(input.videoMode))
      ? 'reference' : input.videoMode;
  const next = planVideoParams({ ...input, model }, { video_mode: mode }, 'switch');
  if (input.model.toLowerCase().includes('seedance') && typeof next.params.audio === 'boolean') delete next.params.audio;
  return { ...next, leavingLipSync };
}

export function planDraftUpscale(
  raw: VideoInput['params'], resolution: '1080p' | '4k', taskId: string,
) {
  const previous = persistentVideoParams(raw);
  const persisted = { ...previous, resolution, is_draft: false, is_uploaded: false };
  return { previous, persisted, request: { ...persisted, draft_task_id: taskId } };
}

export type FrameSlot = 'first_frame' | 'last_frame';
export interface SlotChange {
  edge: LumenEdge;
  slot: FrameSlot | 'reference' | null;
}

// Never guess between two links from the same source or reassign a derived edge.
export function frameEdge(
  edges: readonly LumenEdge[], target: string, frame: Pick<FrameRefItem, 'sourceNodeId' | 'edgeId'>,
) {
  const matches = edges.filter(e =>
    e.target === target && !isDerivedEdge(e) &&
    (!frame.sourceNodeId || e.source === frame.sourceNodeId) &&
    (frame.edgeId ? e.id === frame.edgeId : Boolean(frame.sourceNodeId)));
  return matches.length === 1 ? matches[0] : undefined;
}

export function planFrameSwap(
  target: string, edges: readonly LumenEdge[], first: FrameRefItem | null, last: FrameRefItem | null,
) {
  if (!first && !last) return null;
  const changes: SlotChange[] = [];
  const seen = new Set<string>();
  for (const [frame, slot] of [[first, 'last_frame'], [last, 'first_frame']] as const) {
    if (!frame?.edgeId && !frame?.sourceNodeId) continue;
    const edge = frameEdge(edges, target, frame);
    if (!edge || seen.has(edge.id)) return null;
    seen.add(edge.id);
    if (edge.data?.slot !== slot) changes.push({ edge, slot });
  }
  return { first: last, last: first, changes };
}

interface FrameSource {
  modality: string;
  edgeId: string;
  nodeId: string;
  title: string;
  url: string;
  thumb: string;
  lastFrameUrl?: string;
  slot?: string;
}

// The upstream selector already orders non-derived links by creation time and
// includes each video's last frame. No second scan of the graph is necessary.
export function resolveFrameBindings(
  refs: readonly FrameSource[],
  params: VideoInput['params'],
  first: FrameRefItem | null,
  last: FrameRefItem | null,
  trackedFirst: boolean,
  trackedLast: boolean,
  firstOnly: boolean,
) {
  const candidates = refs.flatMap(ref => {
    const url = ref.modality === 'image' ? ref.url || ref.thumb
      : ref.modality === 'video' && (ref.slot === 'first_frame' || ref.slot === 'last_frame')
        ? ref.lastFrameUrl || ref.thumb || ref.url : '';
    return url ? [{ ...ref, url }] : [];
  });
  const frame = (ref: FrameSource): FrameRefItem => ({
    url: ref.url, title: ref.title, edgeId: ref.edgeId, sourceNodeId: ref.nodeId,
  });
  function bind(
    slot: FrameSlot, previous: FrameRefItem | null, tracked: boolean, avoidSource?: string,
  ): FrameRefItem | null {
    const explicit = candidates.find(r => r.slot === slot);
    if (explicit) return frame(explicit);
    const url = params?.[slot + '_url'];
    // The edge and its URL can both be replaced in one remote edit. Only
    // clear the disconnected binding if it still owns the persisted URL.
    const replaced = previous && typeof url === 'string' && url && previous.url !== url;
    if (!replaced && (previous?.sourceNodeId || previous?.edgeId)) {
      const live = candidates.find(r => !r.slot && (previous.edgeId
        ? r.edgeId === previous.edgeId : r.nodeId === previous.sourceNodeId));
      return live && live.nodeId !== avoidSource ? frame(live) : null;
    }
    if ((tracked && !replaced) || !url || typeof url !== 'string') return null;
    const byUrl = candidates.filter(r => r.url === url);
    const match = byUrl.find(r => !r.slot && r.nodeId !== avoidSource) ?? byUrl.find(r => !r.slot);
    if (match) return frame(match);
    if (byUrl.length) return null;
    // A local file or a URL from another client need not have an edge.
    return previous?.url === url ? previous : { url, title: slot === 'first_frame' ? '首帧' : '尾帧' };
  }

  let nextFirst = bind('first_frame', first, trackedFirst);
  let nextLast = firstOnly ? null : bind('last_frame', last, trackedLast, nextFirst?.sourceNodeId);
  for (const candidate of candidates) {
    if (nextFirst && (nextLast || firstOnly)) break;
    if (candidate.slot || candidate.modality !== 'image' ||
        candidate.nodeId === nextFirst?.sourceNodeId || candidate.nodeId === nextLast?.sourceNodeId ||
        candidate.url === nextFirst?.url || candidate.url === nextLast?.url) continue;
    if (!nextFirst) nextFirst = frame(candidate);
    else nextLast = frame(candidate);
  }
  return { nextFirst, nextLast };
}
