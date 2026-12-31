/**
 * Timeline Studio API wrappers (contract §3 + `GET /api/v1/sfx`).
 * All payload/response types mirror backend `app/services/timeline_spec.py` (snake_case).
 */
import { API_BASE, authHeaders, parseErrorMessage } from './client';
import type { MediaNodeData } from '@/types/canvas';

/* ------------------------------------------------------------------ */
/* TimelineSpec v1 (mirror of backend pydantic models)                 */
/* ------------------------------------------------------------------ */

export type TimelineTransitionType =
  | 'none'
  | 'fade_black'
  | 'dissolve'
  | 'fadewhite'
  | 'wipeleft'
  | 'slideleft'
  | 'circleopen';

export type TimelineImageMotion =
  | 'none'
  | 'ken_burns_in'
  | 'ken_burns_out'
  | 'pan_left'
  | 'pan_right'
  | 'shake';

export type TimelineSubtitlePreset =
  | 'cinema_clean'
  | 'classic_box'
  | 'bold_short'
  | 'bold_short_white'
  | 'top_caption';
export type TimelineResolution = '720p' | '1080p';
export type TimelineClipAudioMode = 'keep' | 'duck' | 'mute';

export interface TimelineTransition {
  type: TimelineTransitionType;
  duration_sec: number;
}

export interface TimelineVideoClip {
  clip_id: string;
  node_id: string;
  media_type?: 'video' | 'image';
  motion?: TimelineImageMotion;
  source_version: number | null;
  source_duration_sec: number | null;
  title: string;
  in_sec: number;
  out_sec: number;
  speed: number;
  hold_sec: number;
  volume_db: number;
  muted: boolean;
  transition_in: TimelineTransition;
}

export interface TimelineVoiceClip {
  clip_id: string;
  node_id: string;
  source_version: number | null;
  source_duration_sec: number | null;
  title: string;
  start_sec: number;
  anchor_clip_id: string | null;
  anchor_offset_sec: number;
  in_sec: number;
  out_sec: number;
  volume_db: number;
  fade_in_sec: number;
  fade_out_sec: number;
  muted: boolean;
}

export interface TimelineSfxClip {
  clip_id: string;
  source_type: 'builtin_sfx' | 'canvas_node';
  /** `"sfx://<id>"` when `source_type === 'builtin_sfx'` */
  sfx_id: string | null;
  node_id: string | null;
  source_version: number | null;
  source_duration_sec: number | null;
  title: string;
  lane: number;
  start_sec: number;
  anchor_clip_id: string | null;
  anchor_offset_sec: number;
  in_sec: number;
  out_sec: number;
  volume_db: number;
  fade_in_sec: number;
  fade_out_sec: number;
  muted: boolean;
}

export interface TimelineBgmSpec {
  source_type: 'canvas_node' | 'builtin_sfx';
  node_id: string | null;
  sfx_id: string | null;
  source_version: number | null;
  source_duration_sec?: number | null;
  title: string;
  in_sec: number;
  volume_db: number;
  ducking: boolean;
  loop: boolean;
  fade_in_sec: number;
  fade_out_sec: number;
  muted: boolean;
}

export interface TimelineSubtitleCue {
  id: string;
  start_sec: number;
  end_sec: number;
  text: string;
  anchor_clip_id: string | null;
  anchor_offset_sec: number;
}

export interface TimelineSubtitleSpec {
  enabled: boolean;
  source_node_id: string | null;
  style_preset: TimelineSubtitlePreset;
  cues: TimelineSubtitleCue[];
}

export interface TimelineSpec {
  schema_version: 1;
  revision: number;
  canvas_ratio: string;
  resolution: TimelineResolution;
  fps: number;
  clip_audio_mode: TimelineClipAudioMode;
  loudness_normalize: boolean;
  video_clips: TimelineVideoClip[];
  voice_clips: TimelineVoiceClip[];
  sfx_clips: TimelineSfxClip[];
  bgm: TimelineBgmSpec | null;
  subtitle: TimelineSubtitleSpec | null;
}

/* ------------------------------------------------------------------ */
/* Jobs                                                                */
/* ------------------------------------------------------------------ */

export type TimelineRenderQuality = 'final' | 'proxy';
export type TimelineSaveMode = 'update_node' | 'new_node' | 'export_only';
export type TimelineJobStatus = 'queued' | 'running' | 'done' | 'failed' | 'cancelled';

export interface TimelineVideoMeasurement {
  clip_id?: string;
  title?: string;
  requested_in_sec?: number;
  requested_out_sec?: number;
  width: number | null;
  height: number | null;
  duration_sec: number | null;
  in_sec?: number;
  out_sec?: number;
}

export interface TimelineRenderQc {
  video_sources?: TimelineVideoMeasurement[];
  video_output?: TimelineVideoMeasurement;
  planned_duration_sec?: number;
  actual_duration_sec?: number;
  duration_drift_sec?: number;
  peak_db_pre_limiter?: number | null;
  clip_count_clipped?: number;
  unexpected_silences?: [number, number][];
  clamped?: string[];
  warnings?: string[];
  [k: string]: unknown;
}

export interface TimelineRenderJobResult {
  url: string;
  node_id?: string | null;
  revision?: number | null;
  target_deleted_fallback?: boolean;
  duration_sec?: number;
  width?: number;
  height?: number;
  ratio?: string;
  qc?: TimelineRenderQc | null;
  spec_overwritten?: boolean;
  base_revision?: number | null;
  [k: string]: unknown;
}

export interface TimelineRenderJob {
  job_id: string;
  canvas_id: string;
  user_id?: string;
  kind: 'render' | 'bundle';
  quality?: TimelineRenderQuality | null;
  save_mode?: TimelineSaveMode | null;
  status: TimelineJobStatus;
  progress: number;
  stage?: string;
  created_at?: string | number;
  result: TimelineRenderJobResult | null;
  error: string | null;
  /** Frontend-only: timeline node this job was started from (not part of server payload). */
  client_timeline_node_id?: string | null;
  client_revision_label?: string;
  client_cancelling?: boolean;
}

export function isTerminalTimelineJobStatus(status: TimelineJobStatus | string | undefined): boolean {
  return status === 'done' || status === 'failed' || status === 'cancelled';
}

/* ------------------------------------------------------------------ */
/* Anchors / SFX                                                        */
/* ------------------------------------------------------------------ */

export interface MediaAnchorPeak {
  t: number;
  strength?: number | null;
}

export interface MediaAnchors {
  duration_sec?: number | null;
  onset_peaks_sec?: MediaAnchorPeak[];
  beat_peaks_sec?: (MediaAnchorPeak | number)[];
  estimated_bpm?: number | null;
  silence_ranges?: [number, number][];
  waveform_peaks?: number[];
  peaks_per_sec?: number;
  scene_cuts_sec?: (number | MediaAnchorPeak)[];
  motion_peaks_sec?: MediaAnchorPeak[];
  has_audio?: boolean;
  [k: string]: unknown;
}

export interface SfxCatalogItem {
  sfx_id: string;
  uri: string;
  title: string;
  category: string;
  duration_sec: number;
  tags: string[];
  quality_tier: string;
  audio_url: string;
}

export interface SfxCatalogResponse {
  items: SfxCatalogItem[];
  categories: string[];
  category_labels?: Record<string, string>;
}

/* ------------------------------------------------------------------ */
/* Errors                                                              */
/* ------------------------------------------------------------------ */

export class TimelineApiError extends Error {
  status: number;
  /** Present on 409 revision conflicts. */
  currentRevision: number | null;
  currentTitle?: string;
  draftNodeId?: string;
  constructor(message: string, status: number, currentRevision: number | null = null) {
    super(message);
    this.name = 'TimelineApiError';
    this.status = status;
    this.currentRevision = currentRevision;
  }
}

export function isTimelineConflictError(err: unknown): err is TimelineApiError {
  return err instanceof TimelineApiError && err.status === 409;
}

async function throwTimelineError(res: Response, fallback: string): Promise<never> {
  let message = fallback;
  let currentRevision: number | null = null;
  let currentTitle: string | undefined;
  let draftNodeId: string | undefined;
  if (res.status === 409) {
    // FastAPI may return either `{detail, current_revision}` or `{detail: {detail|message, current_revision}}`
    try {
      const body = (await res.clone().json()) as Record<string, unknown>;
      const detail = body?.detail;
      if (typeof body?.draft_node_id === 'string') draftNodeId = body.draft_node_id;
      if (typeof body?.current_title === 'string') currentTitle = body.current_title;
      const rawRev =
        body?.current_revision ??
        (detail && typeof detail === 'object'
          ? (detail as Record<string, unknown>).current_revision
          : undefined);
      if (typeof rawRev === 'number' && Number.isFinite(rawRev)) currentRevision = rawRev;
      if (typeof detail === 'string' && detail) {
        message = detail;
      } else if (detail && typeof detail === 'object') {
        const inner = detail as Record<string, unknown>;
        const innerMsg = inner.detail ?? inner.message;
        if (typeof innerMsg === 'string' && innerMsg) message = innerMsg;
      }
    } catch {
      // ignore
    }
    if (message === fallback) message = '时间轴已被他人或 Agent 更新';
    const error = new TimelineApiError(message, res.status, currentRevision);
    error.currentTitle = currentTitle;
    error.draftNodeId = draftNodeId;
    throw error;
  }
  message = await parseErrorMessage(res, fallback);
  throw new TimelineApiError(message, res.status, null);
}

function canvasPath(canvasId: string): string {
  return `${API_BASE}/canvases/${encodeURIComponent(canvasId)}`;
}

/* ------------------------------------------------------------------ */
/* Endpoints                                                            */
/* ------------------------------------------------------------------ */

export interface TimelineRenderRequest {
  timeline_spec: TimelineSpec;
  expected_revision?: number;
  target_node_id?: string;
  save_mode: TimelineSaveMode;
  quality: TimelineRenderQuality;
  expected_title?: string;
  title?: string;
}

export async function startTimelineRenderApi(
  canvasId: string,
  body: TimelineRenderRequest,
): Promise<{ job_id: string; status: TimelineJobStatus }> {
  const res = await fetch(`${canvasPath(canvasId)}/timeline-render`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (!res.ok) await throwTimelineError(res, '提交渲染任务失败');
  return res.json();
}

export async function fetchTimelineRenderJobApi(
  canvasId: string,
  jobId: string,
  signal?: AbortSignal,
): Promise<TimelineRenderJob> {
  const res = await fetch(
    `${canvasPath(canvasId)}/render-jobs/${encodeURIComponent(jobId)}`,
    { headers: authHeaders(), signal },
  );
  if (!res.ok) await throwTimelineError(res, '查询渲染任务失败');
  return res.json();
}

export async function cancelTimelineRenderJobApi(
  canvasId: string,
  jobId: string,
): Promise<{ ok: boolean }> {
  const res = await fetch(
    `${canvasPath(canvasId)}/render-jobs/${encodeURIComponent(jobId)}/cancel`,
    { method: 'POST', headers: authHeaders() },
  );
  if (!res.ok) await throwTimelineError(res, '取消渲染任务失败');
  return res.json();
}

export interface TimelineDraftResponse {
  node: Record<string, unknown>;
  revision: number;
}

export async function saveTimelineDraftApi(
  canvasId: string,
  nodeId: string,
  body: {
    timeline_spec: TimelineSpec;
    expected_revision?: number;
    expected_title?: string;
    title?: string;
  },
): Promise<TimelineDraftResponse> {
  const res = await fetch(
    `${canvasPath(canvasId)}/nodes/${encodeURIComponent(nodeId)}/timeline-draft`,
    {
      method: 'PUT',
      signal: AbortSignal.timeout?.(30_000),
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body),
    },
  );
  if (!res.ok) await throwTimelineError(res, '保存时间轴草稿失败');
  return res.json();
}

export async function createTimelineDraftApi(
  canvasId: string,
  body: { timeline_spec: TimelineSpec; title?: string; operation_id?: string },
): Promise<TimelineDraftResponse> {
  const res = await fetch(`${canvasPath(canvasId)}/timeline-draft`, {
    method: 'POST',
    signal: AbortSignal.timeout?.(30_000),
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (!res.ok) await throwTimelineError(res, '创建时间轴草稿失败');
  return res.json();
}

export async function fetchMediaAnchorsApi(
  canvasId: string,
  nodeId: string,
  signal?: AbortSignal,
): Promise<MediaAnchors> {
  const res = await fetch(
    `${canvasPath(canvasId)}/nodes/${encodeURIComponent(nodeId)}/media-anchors`,
    { headers: authHeaders(), signal },
  );
  if (!res.ok) await throwTimelineError(res, '读取素材锚点失败');
  return res.json();
}

export async function fetchTimelineSnapshotApi(
  canvasId: string,
  nodeId: string,
  version?: number | null,
  sourceIds?: Iterable<string>,
): Promise<{
  title?: string;
  timeline_spec: TimelineSpec;
  version: number | null;
  alignment_sources?: Record<string, { node_type: MediaNodeData['modality']; output: MediaNodeData['output'] }>;
}> {
  const params = new URLSearchParams();
  if (typeof version === 'number') params.set('version', String(version));
  if (sourceIds) for (const id of sourceIds) params.append('source_id', id);
  const qs = params.size ? '?' + params.toString() : '';
  const res = await fetch(
    `${canvasPath(canvasId)}/nodes/${encodeURIComponent(nodeId)}/timeline${qs}`,
    { headers: authHeaders(), ...(sourceIds && { cache: 'no-store', signal: AbortSignal.timeout?.(15_000) }) },
  );
  if (!res.ok) await throwTimelineError(res, '读取时间轴失败');
  return res.json();
}

function parseContentDispositionFilename(header: string | null, fallback: string): string {
  if (!header) return fallback;
  const star = header.match(/filename\*\s*=\s*(?:UTF-8'')?([^;]+)/i);
  if (star?.[1]) {
    try {
      return decodeURIComponent(star[1].trim().replace(/^"|"$/g, ''));
    } catch {
      // fallthrough
    }
  }
  const plain = header.match(/filename\s*=\s*"?([^";]+)"?/i);
  return plain?.[1]?.trim() || fallback;
}

export async function exportTimelineSrtApi(
  canvasId: string,
  spec: TimelineSpec,
  title?: string,
): Promise<{ text: string; filename: string }> {
  const res = await fetch(`${canvasPath(canvasId)}/timeline-export-project`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      timeline_spec: spec,
      format: 'srt',
      ...(title ? { title } : {}),
    }),
  });
  if (!res.ok) await throwTimelineError(res, '导出字幕失败');
  const text = await res.text();
  return {
    text,
    filename: parseContentDispositionFilename(res.headers.get('Content-Disposition'), 'subtitles.srt'),
  };
}

export async function exportTimelineBundleApi(
  canvasId: string,
  spec: TimelineSpec,
  title?: string,
): Promise<{ job_id: string }> {
  const res = await fetch(`${canvasPath(canvasId)}/timeline-export-project`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      timeline_spec: spec,
      format: 'bundle',
      ...(title ? { title } : {}),
    }),
  });
  if (!res.ok) await throwTimelineError(res, '导出工程包失败');
  return res.json();
}

export async function fetchSfxCatalogApi(): Promise<SfxCatalogResponse> {
  const res = await fetch(`${API_BASE}/sfx`, { headers: authHeaders() });
  if (!res.ok) await throwTimelineError(res, '读取内置音效库失败');
  const body = (await res.json()) as Partial<SfxCatalogResponse>;
  return {
    items: Array.isArray(body.items) ? body.items : [],
    categories: Array.isArray(body.categories) ? body.categories : [],
    category_labels:
      body.category_labels && typeof body.category_labels === 'object' ? body.category_labels : {},
  };
}

/** Strip `sfx://` prefix → bare catalog id. */
export function bareSfxId(uriOrId: string | null | undefined): string {
  return (uriOrId || '').replace(/^sfx:\/\//, '').trim();
}

/** Public (no-auth) audio URL of a builtin SFX entry. */
export function sfxAudioUrl(uriOrId: string | null | undefined): string {
  const id = bareSfxId(uriOrId);
  return id ? `${API_BASE}/sfx/${encodeURIComponent(id)}/audio` : '';
}
