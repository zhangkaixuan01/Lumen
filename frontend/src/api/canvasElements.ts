import type { ExpectedSource } from '@/lib/mediaIdentity';
import { stripEdgeMetaForApi } from '@/lib/edgeMetadata';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { guardNode, observeNode } from './editBaselines';
import type {
  ApiEdgeRecord,
  ApiNodeRecord,
  CanvasSummary,
  DeletionBaseline,
  ExecutionMode,
  NodeModality,
  NodeStatus,
  NodeVersionItem,
  ThreadItem,
} from '@/types/canvas';
import {
  type RuntimeSnapshotResponse,
  type TriggerCanvasReceptionRunOptions,
  triggerReceptionRun,
} from './agentRuns';
import { API_BASE, authHeaders as baseHeaders, parseErrorMessage } from './client';

// Page-local origin. A duplicated tab can inherit the same sessionStorage client ID.
const newOperationId = () =>
  globalThis.crypto?.randomUUID?.() ??
  `edit_${Date.now().toString(36)}_${Math.random().toString(36).slice(2)}`;
export const canvasOrigin = newOperationId();
const authHeaders = (extra?: Record<string, string>) =>
  baseHeaders({ ...extra, 'X-Canvas-Origin': canvasOrigin });
const deletionIds = new Map<string, string>();

// A reset clears undo and edit baselines. Late replies may neither repopulate
// them nor authorize the next chunk of the previous user's batch.
function guardEditSession() {
  const generation = getSessionGeneration();
  return () => {
    if (getSessionGeneration() !== generation) throw new Error('登录状态已变更，请刷新后重试');
  };
}

function rememberDelete(canvasId: string, ids: string[], op: string) {
  for (const id of ids) deletionIds.set(`${canvasId}/${id}`, op);
}

export function clearDeleteHistory() {
  deletionIds.clear();
}

export async function restoreCanvasNodes(canvasId: string, nodeIds: string[]) {
  const checkSession = guardEditSession();
  const ids = nodeIds.map((id) => deletionIds.get(`${canvasId}/${id}`));
  if (ids.some((id) => !id)) throw new Error('缺少删除记录，正在重新同步');
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/nodes/restore`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ operation_ids: [...new Set(ids)] }),
  });
  checkSession();
  if (!res.ok) await throwHttpStatusError(res, '无法恢复节点');
  const result = (await res.json()) as { restored: Record<string, unknown>[]; edge_ids: string[] };
  checkSession();
  nodeIds.forEach((id, index) => {
    const key = `${canvasId}/${id}`;
    if (deletionIds.get(key) === ids[index]) deletionIds.delete(key);
  });
  return result;
}

async function throwHttpStatusError(res: Response, fallback: string): Promise<never> {
  const err = new Error(await parseErrorMessage(res, fallback)) as Error & {
    status?: number;
  };
  err.status = res.status;
  throw err;
}

export async function createCanvasNodeApi(
  canvasId: string,
  payload: {
    id?: string;
    timeline_split?: { node_id: string; version: number; version_id?: string; rendered_revision?: number };
    node_type: NodeModality;
    title: string;
    status?: NodeStatus;
    execution_mode?: ExecutionMode;
    position_x: number;
    position_y: number;
    width?: number;
    height?: number;
    config?: Record<string, unknown>;
    output?: Record<string, unknown>;
    summary?: string;
  },
): Promise<ApiNodeRecord> {
  const checkSession = guardEditSession();
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/nodes`, {
    signal: AbortSignal.timeout?.(30_000),
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  checkSession();
  if (!res.ok) await throwHttpStatusError(res, '创建节点失败');
  const result: ApiNodeRecord = await res.json();
  checkSession();
  observeNode(canvasId, result);
  return result;
}

export async function updateCanvasNodeApi(
  canvasId: string,
  nodeId: string,
  payload: {
    expected?: Record<string, unknown>;
    title?: string;
    status?: NodeStatus;
    execution_mode?: ExecutionMode;
    position_x?: number;
    position_y?: number;
    width?: number | null;
    height?: number | null;
    config?: Record<string, unknown>;
    output?: Record<string, unknown>;
    summary?: string;
  },
): Promise<ApiNodeRecord> {
  const checkSession = guardEditSession();
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/nodes/${nodeId}`, {
    signal: AbortSignal.timeout?.(30_000),
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(guardNode(canvasId, nodeId, payload)),
  });
  checkSession();
  if (!res.ok) await throwHttpStatusError(res, '更新节点失败');
  const result: ApiNodeRecord = await res.json();
  checkSession();
  observeNode(canvasId, result, payload);
  return result;
}

export async function deleteCanvasNodeApi(
  canvasId: string,
  nodeId: string,
  force = false,
): Promise<void> {
  const checkSession = guardEditSession();
  const op = newOperationId();
  const qs = `?force=${force}&operation_id=${op}`;
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/nodes/${nodeId}${qs}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  checkSession();
  if (!res.ok) await throwHttpStatusError(res, '删除节点失败');
  rememberDelete(canvasId, [nodeId], op);
}

export interface BatchNodeUpdateItem {
  expected?: Record<string, unknown>;
  id: string;
  title?: string;
  status?: NodeStatus;
  execution_mode?: ExecutionMode;
  position_x?: number;
  position_y?: number;
  width?: number | null;
  height?: number | null;
  config?: Record<string, unknown>;
  output?: Record<string, unknown>;
  summary?: string;
}

export interface BatchNodeUpdateResponse {
  updated: ApiNodeRecord[];
}

export async function batchUpdateCanvasNodesApi(
  canvasId: string,
  nodes: BatchNodeUpdateItem[],
  layoutExpected?: Record<string, Record<string, unknown>>,
): Promise<BatchNodeUpdateResponse> {
  if (!canvasId || nodes.length === 0) {
    return { updated: [] };
  }
  const MAX_BATCH = layoutExpected ? nodes.length : 500;
  const checkSession = guardEditSession();
  const allUpdated: ApiNodeRecord[] = [];
  for (let i = 0; i < nodes.length; i += MAX_BATCH) {
    const chunk = nodes.slice(i, i + MAX_BATCH);
    const res = await fetch(`${API_BASE}/canvases/${encodeURIComponent(canvasId)}/nodes/batch`, {
      method: 'PATCH',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        // Preserve per-item guards on rolling upgrades. Older servers accept up to 500
        // items and may not know about the additional stationary layout dependencies.
        nodes: chunk.length > 500 ? chunk : chunk.map((item) => guardNode(canvasId, item.id, item)),
        layout_expected: layoutExpected,
      }),
    });
    checkSession();
    if (!res.ok) await throwHttpStatusError(res, '批量更新节点失败');
    const data = (await res.json()) as BatchNodeUpdateResponse;
    checkSession();
    if (Array.isArray(data.updated)) {
      const written = new Map(chunk.map((item) => [item.id, item]));
      for (const node of data.updated) observeNode(canvasId, node, written.get(node.id));
      allUpdated.push(...data.updated);
    }
  }
  return { updated: allUpdated };
}

export interface BatchNodeDeleteResponse {
  deleted_ids: string[];
  skipped_locked_ids: string[];
}

export async function batchDeleteCanvasNodesApi(
  canvasId: string,
  nodeIds: string[],
  force = false,
  expected?: DeletionBaseline,
): Promise<BatchNodeDeleteResponse> {
  const uniqueIds = Array.from(new Set(nodeIds.map((id) => id.trim()).filter(Boolean)));
  if (!canvasId || uniqueIds.length === 0) {
    return { deleted_ids: [], skipped_locked_ids: [] };
  }
  // Conditional deletion is one graph operation. Splitting it would invalidate
  // the edge/group baseline and could commit only a subset before a conflict.
  const MAX_BATCH = expected ? uniqueIds.length : 500;
  const checkSession = guardEditSession();
  const baseline = expected && {
    ...expected,
    nodes: Object.fromEntries(Object.entries(expected.nodes).map(([id, fields]) =>
      [id, guardNode(canvasId, id, { expected: fields }).expected])),
  };
  const deletedIds: string[] = [];
  const skippedLockedIds: string[] = [];
  for (let i = 0; i < uniqueIds.length; i += MAX_BATCH) {
    const chunk = uniqueIds.slice(i, i + MAX_BATCH);
    const op = newOperationId();
    const res = await fetch(
      `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/nodes/batch-delete`,
      {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ node_ids: chunk, force, operation_id: op, expected: baseline }),
      },
    );
    checkSession();
    if (!res.ok) await throwHttpStatusError(res, '批量删除节点失败');
    const data = (await res.json()) as BatchNodeDeleteResponse;
    checkSession();
    const deleted = expected ? new Set(data.deleted_ids) : undefined;
    if (deleted && (data.skipped_locked_ids?.length || deleted.size !== chunk.length ||
        chunk.some(id => !deleted.has(id)))) {
      throw Object.assign(new Error('部分节点已变化，请同步后重新确认删除'), { status: 409 });
    }
    if (Array.isArray(data.deleted_ids)) {
      rememberDelete(canvasId, data.deleted_ids, op);
      deletedIds.push(...data.deleted_ids);
    }
    if (Array.isArray(data.skipped_locked_ids)) {
      skippedLockedIds.push(...data.skipped_locked_ids);
    }
  }
  return { deleted_ids: deletedIds, skipped_locked_ids: skippedLockedIds };
}

export interface NodeVersionsResponse {
  node_id: string;
  versions: NodeVersionItem[];
  active_version_id?: string | null;
  active_version?: number | null;
  total: number;
}

export async function fetchNodeVersionsApi(
  canvasId: string,
  nodeId: string,
): Promise<NodeVersionsResponse> {
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/nodes/${encodeURIComponent(nodeId)}/versions`,
    {
      headers: authHeaders(),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载节点历史版本失败'));
  return res.json();
}

export interface FetchCanvasBootstrapOptions {
  messagesLimit?: number;
  includeVersions?: boolean;
}

export async function fetchCanvasBootstrapWithOptions(
  canvasId: string,
  opts?: FetchCanvasBootstrapOptions,
): Promise<{ canvas: CanvasSummary; runtime: RuntimeSnapshotResponse | null }> {
  const qs = new URLSearchParams();
  if (
    typeof opts?.messagesLimit === 'number' &&
    Number.isFinite(opts.messagesLimit) &&
    opts.messagesLimit > 0
  ) {
    qs.set('messages_limit', String(Math.round(opts.messagesLimit)));
  }
  if (typeof opts?.includeVersions === 'boolean') {
    qs.set('include_versions', opts.includeVersions ? 'true' : 'false');
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/bootstrap${suffix}`,
    {
      headers: authHeaders(),
    },
  );
  if (!res.ok) {
    const err = new Error(await parseErrorMessage(res, '加载画布详情失败')) as Error & {
      status?: number;
    };
    err.status = res.status;
    throw err;
  }
  return res.json();
}

function sanitizeEdgeMetaForApi(
  edgeMeta?: Record<string, unknown>,
): Record<string, unknown> | undefined {
  if (!edgeMeta || typeof edgeMeta !== 'object') return edgeMeta;
  if (!('created_at' in edgeMeta)) return edgeMeta;
  return stripEdgeMetaForApi(edgeMeta);
}

interface ConnectionChanges {
  slot_changes?: { id: string; slot: string; expected_slot: string | null; expected?: Record<string, unknown> }[];
  node_changes?: {
    id: string;
    config: Record<string, unknown>;
    expected: Record<string, unknown>;
  }[];
}

function guardConnection(canvasId: string, changes: ConnectionChanges) {
  return changes.node_changes?.map(({ id, config, expected }) => ({
    id,
    config,
    expected: guardNode(canvasId, id, { config, expected: { config: expected } }).expected.config,
  }));
}

export async function createCanvasEdgeApi(
  canvasId: string,
  payload: ConnectionChanges & {
    id?: string;
    source_node_id: string;
    target_node_id: string;
    source_handle?: string | null;
    target_handle?: string | null;
    edge_meta?: Record<string, unknown>;
  },
): Promise<ApiEdgeRecord> {
  const { edge_meta: rawMeta, ...restPayload } = payload;
  const checkSession = guardEditSession();
  const sanitizedMeta = sanitizeEdgeMetaForApi(rawMeta);
  const bodyPayload =
    sanitizedMeta && Object.keys(sanitizedMeta).length > 0
      ? { ...restPayload, edge_meta: sanitizedMeta }
      : restPayload;
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/edges`, {
    signal: AbortSignal.timeout?.(30_000),
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ ...bodyPayload, node_changes: guardConnection(canvasId, payload) }),
  });
  checkSession();
  if (!res.ok) await throwHttpStatusError(res, '创建连线失败');
  const result: ApiEdgeRecord = await res.json();
  checkSession();
  return result;
}

export async function updateCanvasEdgeApi(
  canvasId: string,
  edgeId: string,
  payload: ConnectionChanges & {
    source_node_id?: string;
    target_node_id?: string;
    expected?: Record<string, unknown>;
    source_handle?: string | null;
    target_handle?: string | null;
    edge_meta?: Record<string, unknown>;
  },
): Promise<ApiEdgeRecord> {
  const checkSession = guardEditSession();
  const bodyPayload =
    payload.edge_meta !== undefined
      ? { ...payload, edge_meta: sanitizeEdgeMetaForApi(payload.edge_meta) ?? {} }
      : payload;
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/edges/${edgeId}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ ...bodyPayload, node_changes: guardConnection(canvasId, payload) }),
  });
  checkSession();
  if (!res.ok) await throwHttpStatusError(res, '更新连线属性失败');
  const result: ApiEdgeRecord = await res.json();
  checkSession();
  return result;
}

export async function deleteCanvasEdgeApi(canvasId: string, edgeId: string): Promise<void> {
  const checkSession = guardEditSession();
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/edges/${edgeId}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  checkSession();
  if (!res.ok) await throwHttpStatusError(res, '断开连线失败');
}

export async function createCanvasThreadApi(canvasId: string, title?: string): Promise<ThreadItem> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/threads`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ title: title ?? null }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '创建新对话失败'));
  return res.json();
}

export async function updateCanvasThreadApi(
  canvasId: string,
  threadId: string,
  title: string,
): Promise<ThreadItem> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/threads/${threadId}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ title }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '重命名会话失败'));
  return res.json();
}

export async function deleteCanvasThreadApi(canvasId: string, threadId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/threads/${threadId}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除会话失败'));
}

export class GroupSubmissionConflict extends Error {}

export class UnconfirmedSubmission extends Error {
  constructor(readonly requestId: string) {
    super('未收到生成确认，请先核对任务状态，避免重复提交');
  }
}

export type DirectReceipt = { node_id: string; job_id: string; status: string };

export async function readDirectJobs(canvasId: string, requests: string[], signal: AbortSignal) {
  const url = API_BASE + '/canvases/' + encodeURIComponent(canvasId) +
    '/direct-jobs?' + new URLSearchParams({ requests: requests.join(',') });
  const res = await fetch(url, { headers: authHeaders(), signal, cache: 'no-store' });
  if (!res.ok) throw new Error('暂时无法核对生成状态');
  return await res.json() as Record<string, DirectReceipt>;
}

type DirectSubmission = {
  request_id: string;
  node_id: string;
  job_id: string;
  mode: string;
  status: string;
};
const submitting = new Map<
  string,
  {
    session?: string;
    body: string;
    result: Promise<DirectSubmission>;
  }
>();

export type GroupCommand = {
  id: string; title: string; type: NodeModality; version: number | null;
  inputs: { id: string; title: string; version: number | null; slot?: string }[];
  reason: string; copy: boolean; blocked?: string; cost: number | null;
  prompt: string; params: Record<string, unknown>; model: string | null;
};
export type GroupPlan = {
  fingerprint: string; items: GroupCommand[]; waves: string[][]; selected: string[];
  parents: Record<string, string[]>; plan_id?: string; requests?: Record<string, string>;
};

export async function previewGroupPlan(
  id: string, selected?: string[], confirm?: string, signal?: AbortSignal,
): Promise<GroupPlan> {
  const guard = guardEditSession();
  const response = await fetch(`${API_BASE}/nodes/${id}/group-plan`, {
    method: 'POST', headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ selected, confirm }), signal,
  });
  if (!response.ok) throw new Error(await parseErrorMessage(response, '无法核对整组执行范围'));
  const plan = await response.json();
  guard();
  return plan;
}

// This POST only queues work. A lost acknowledgement is not evidence that the
// provider was never called. Refresh the node instead of retrying the POST.
export async function executeNodeDirect(
  nodeId: string,
  prompt: string,
  model?: string,
  params?: Record<string, unknown>,
  parentRequests?: Record<string, string>,
  approval?: { planId: string; requestId: string },
): Promise<DirectSubmission> {
  const payload = { prompt, model, params: params ?? {}, parent_requests: parentRequests, group_plan_id: approval?.planId };
  const body = JSON.stringify(payload);
  const headers = authHeaders({ 'Content-Type': 'application/json' });
  const current = submitting.get(nodeId);
  if (current && current.session === headers.Authorization) {
    if (current.body === body) return current.result;
    throw new Error('该节点正在提交生成任务，请稍后再试');
  }
  // getRandomValues is also available on the HTTP preview deployment.
  const requestId = approval?.requestId ?? Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) =>
    n.toString(16).padStart(8, '0')).join('');
  const reconcile = () => {
    if (typeof window !== 'undefined' && authHeaders().Authorization === headers.Authorization) {
      window.dispatchEvent(new CustomEvent('lumen:canvas-reconcile', { detail: { nodeId } }));
    }
  };
  const result = (async () => {
    let response: Response | undefined;
    try {
      response = await fetch(`${API_BASE}/nodes/${nodeId}/execute-direct`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ ...payload, request_id: requestId }),
        signal: AbortSignal.timeout?.(30_000),
      });
      if (response.ok) return { ...await response.json(), request_id: requestId } as DirectSubmission;
    } catch {
      reconcile();
      throw new UnconfirmedSubmission(requestId);
    }
    if (response.status === 409 || response.status === 408 || response.status >= 500) reconcile();
    if (response.status === 408 || response.status >= 500) throw new UnconfirmedSubmission(requestId);
    const message = await parseErrorMessage(response, '节点直接生成失败');
    if (approval && response.status === 409) throw new GroupSubmissionConflict(message);
    throw new Error(message);
  })();
  submitting.set(nodeId, { session: headers.Authorization, body, result });
  try {
    return await result;
  } finally {
    if (submitting.get(nodeId)?.result === result) submitting.delete(nodeId);
  }
}

export interface RoughCutExportPayload {
  video_node_ids: string[];
  audio_node_id?: string | null;
  subtitle_node_id?: string | null;
  resolution?: '720p' | '1080p';
  save_to_canvas?: boolean;
  title?: string;
}

export interface RoughCutExportResponse {
  url: string;
  node_id: string | null;
  clip_count: number;
  duration_seconds: number;
  size_bytes: number;
}

export async function exportCanvasRoughCutApi(
  canvasId: string,
  payload: RoughCutExportPayload,
): Promise<RoughCutExportResponse> {
  const res = await fetch(`${API_BASE}/canvases/${encodeURIComponent(canvasId)}/rough-cut`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '合成粗剪成片 MP4 失败'));
  return res.json();
}

export interface NodeVideoClipPayload {
  remove_audio?: boolean;
  expected_source?: ExpectedSource;
  mode: 'trim' | 'split' | 'burn_subtitles' | 'extract_audio';
  start_sec?: number;
  end_sec?: number | null;
  split_count?: number;
  segments?: { start_sec: number; end_sec: number; title?: string }[];
  subtitle_node_id?: string | null;
  subtitle_position?: 'top' | 'bottom';
  expected_subtitle_text?: string;
  subtitle_srt?: string | null;
  output_format?: 'wav' | 'mp3';
  volume_gain_db?: number;
  normalize_loudness?: boolean;
  save_to_canvas?: boolean;
}

export interface NodeVideoClipItem {
  url: string;
  thumbnail_url?: string | null;
  node_id: string | null;
  node_type?: 'video' | 'audio' | string;
  title: string;
  duration_seconds: number;
  size_bytes: number;
  mime_type?: string;
}

export interface NodeVideoClipResponse {
  items: NodeVideoClipItem[];
  node_id?: string | null;
  node_type?: 'video' | 'audio' | string;
  url?: string;
  title?: string;
  duration_seconds?: number;
  size_bytes?: number;
  mime_type?: string;
}

export async function previewSubtitleFrame(
  nodeId: string, payload: NodeVideoClipPayload, frame: number | undefined, signal: AbortSignal,
) {
  const response = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/video-clip`, {
    signal, method: 'POST', headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ ...payload, save_to_canvas: false, preview_only: true, preview_frame_sec: frame }),
  });
  if (!response.ok) throw new Error(await parseErrorMessage(response, '字幕预览失败'));
  if (!response.headers.get('Content-Type')?.startsWith('image/png')) throw new Error('未取得预览帧');
  const stamp = response.headers.get('X-Frame-Seconds');
  if (!stamp || !Number.isFinite(Number(stamp))) throw new Error('未取得预览时间');
  return { image: await response.blob(), seconds: Number(stamp) };
}

export async function clipVideoNodeApi(
  nodeId: string,
  payload: NodeVideoClipPayload,
  signal?: AbortSignal,
): Promise<NodeVideoClipResponse> {
  const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/video-clip`, {
    signal,
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '视频处理失败'));
  return res.json();
}

export interface NodeAudioClipPayload {
  expected_source?: ExpectedSource;
  mode: 'process' | 'extract_subtitles';
  output_purpose?: 'voice' | 'music' | 'sfx' | 'unknown';
  start_sec?: number;
  end_sec?: number | null;
  fade_in_sec?: number;
  fade_out_sec?: number;
  volume_gain_db?: number;
  normalize_loudness?: boolean;
  speed?: number;
  pitch_semitones?: number;
  output_format?: 'mp3' | 'wav';
  dialogue_hint?: string | null;
  save_to_canvas?: boolean;
}

export interface NodeAudioClipResponse {
  url: string | null;
  node_id: string | null;
  subtitle_text?: string | null;
  duration_seconds: number;
  size_bytes: number;
}

export async function previewAudioClip(nodeId: string, payload: NodeAudioClipPayload, signal: AbortSignal) {
  const response = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/audio-clip`, {
    signal, method: 'POST', headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ ...payload, mode: 'process', save_to_canvas: false, preview_only: true }),
  });
  if (!response.ok) throw new Error(await parseErrorMessage(response, '成品试听处理失败'));
  if (!response.headers.get('Content-Type')?.startsWith('audio/')) throw new Error('未取得试听音频');
  return response.blob();
}

export async function clipAudioNodeApi(
  nodeId: string,
  payload: NodeAudioClipPayload,
  signal?: AbortSignal,
): Promise<NodeAudioClipResponse> {
  const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/audio-clip`, {
    signal,
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '音频处理失败'));
  return res.json();
}

export interface VideoBreakdownSummary {
  pacing: string;
  visual_style: string;
  audio_bgm: string;
  full_dialogue: string;
}

export interface VideoBreakdownShotItem {
  index: number;
  title: string;
  start_sec: number;
  end_sec: number;
  duration_sec: number;
  cut_type: 'hard' | 'soft';
  first_frame_url: string;
  thumbnail_url: string;
  first_frame_object_key: string;
  thumbnail_object_key?: string;
  first_frame_asset_id?: string | null;
  shot_scale: string;
  camera_angle: string;
  camera_movement: string;
  action_desc: string;
  audio_dialogue: string;
  image_prompt: string;
  video_prompt: string;
}

export interface VideoBreakdownAnalyzePayload {
  max_shots?: number;
  sensitivity?: 'auto' | 'fine' | 'coarse';
  adaptation_hint?: string | null;
}

export interface VideoBreakdownAnalyzeResponse {
  source_node_id: string;
  source_title: string;
  duration_seconds: number;
  aspect_ratio: string;
  engine: 'seed_2_1_hybrid' | 'deepseek_vision_hybrid' | 'ffmpeg_heuristic';
  summary: VideoBreakdownSummary;
  shots: VideoBreakdownShotItem[];
}

export interface VideoBreakdownApplyPayload {
  group_title?: string | null;
  include_summary_card?: boolean;
  include_replication_skeleton?: boolean;
  connect_original_frame_to_replica?: boolean;
  extract_shot_clips?: boolean;
  aspect_ratio?: string;
  summary?: VideoBreakdownSummary | null;
  shots: Array<{
    index: number;
    title: string;
    start_sec: number;
    end_sec: number;
    first_frame_url: string;
    thumbnail_url?: string | null;
    first_frame_object_key?: string | null;
    thumbnail_object_key?: string | null;
    first_frame_asset_id?: string | null;
    shot_scale: string;
    camera_angle: string;
    camera_movement: string;
    action_desc: string;
    audio_dialogue: string;
    image_prompt: string;
    video_prompt: string;
  }>;
}

export interface VideoBreakdownApplyResponse {
  group_id: string;
  created_node_ids: string[];
  nodes: Record<string, unknown>[];
  edges: Record<string, unknown>[];
}

export async function analyzeVideoBreakdownApi(
  nodeId: string,
  payload: VideoBreakdownAnalyzePayload,
  signal?: AbortSignal,
): Promise<VideoBreakdownAnalyzeResponse> {
  const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/video-breakdown`, {
    signal,
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '视频分镜拉片解析失败'));
  return res.json();
}

export async function applyVideoBreakdownApi(
  nodeId: string,
  payload: VideoBreakdownApplyPayload,
  signal?: AbortSignal,
): Promise<VideoBreakdownApplyResponse> {
  const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/video-breakdown/apply`, {
    signal,
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '铺入分镜拉片画布节点失败'));
  return res.json();
}

export interface CancelTaskItemResponse {
  status: string;
  task_id: string;
  run_id: string;
  node_id?: string | null;
  node_status?: string | null;
  already_terminal?: boolean;
  woke_run?: boolean;
}

export async function cancelTaskItemApi(
  canvasId: string,
  runId: string,
  taskId: string,
): Promise<CancelTaskItemResponse> {
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/runs/${encodeURIComponent(runId)}/tasks/${encodeURIComponent(taskId)}/cancel`,
    {
      method: 'POST',
      headers: authHeaders(),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '放弃该生成任务失败'));
  return res.json();
}

export interface ForceStopRunResponse {
  status: string;
  run_id: string;
  landing_count?: number;
  landing_titles?: string[];
  abandoned_count?: number;
}

export async function forceStopRunApi(
  canvasId: string,
  runId: string,
): Promise<ForceStopRunResponse> {
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/runs/${encodeURIComponent(runId)}/stop?force=true`,
    {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ force: true }),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '强制停止任务失败'));
  return res.json();
}

export interface CancelNodeGenerationResponse {
  status: string;
  node_id: string;
  node_status?: string | null;
  cancelled_task_ids?: string[];
  woke_run?: boolean;
}

export async function cancelNodeGenerationApi(
  canvasId: string,
  nodeId: string,
): Promise<CancelNodeGenerationResponse> {
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/nodes/${encodeURIComponent(nodeId)}/cancel-generation`,
    {
      signal: AbortSignal.timeout?.(30_000),
      method: 'POST',
      headers: authHeaders(),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '取消节点生成失败'));
  return res.json();
}

export type { TriggerCanvasReceptionRunOptions };
export const triggerCanvasReceptionRun = triggerReceptionRun;
