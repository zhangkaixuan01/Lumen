import type {
  ApiEdgeRecord,
  ApiNodeRecord,
  ExecutionMode,
  NodeModality,
  NodeStatus,
  ThreadItem,
} from '@/types/canvas';
import { API_BASE, authHeaders, parseErrorMessage } from './client';

export async function createCanvasNodeApi(
  canvasId: string,
  payload: {
    id?: string;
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
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/nodes`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '创建节点失败'));
  return res.json();
}

export async function updateCanvasNodeApi(
  canvasId: string,
  nodeId: string,
  payload: {
    title?: string;
    status?: NodeStatus;
    execution_mode?: ExecutionMode;
    position_x?: number;
    position_y?: number;
    width?: number;
    height?: number;
    config?: Record<string, unknown>;
    output?: Record<string, unknown>;
    summary?: string;
  },
): Promise<ApiNodeRecord> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/nodes/${nodeId}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '更新节点失败'));
  return res.json();
}

export async function deleteCanvasNodeApi(
  canvasId: string,
  nodeId: string,
  force = false,
): Promise<void> {
  const qs = force ? '?force=true' : '';
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/nodes/${nodeId}${qs}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除节点失败'));
}

export async function createCanvasEdgeApi(
  canvasId: string,
  payload: {
    id?: string;
    source_node_id: string;
    target_node_id: string;
    source_handle?: string | null;
    target_handle?: string | null;
    edge_meta?: Record<string, unknown>;
  },
): Promise<ApiEdgeRecord> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/edges`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '创建连线失败'));
  return res.json();
}

export async function updateCanvasEdgeApi(
  canvasId: string,
  edgeId: string,
  payload: {
    source_handle?: string | null;
    target_handle?: string | null;
    edge_meta?: Record<string, unknown>;
  },
): Promise<ApiEdgeRecord> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/edges/${edgeId}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '更新连线属性失败'));
  return res.json();
}

export async function deleteCanvasEdgeApi(canvasId: string, edgeId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/edges/${edgeId}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '断开连线失败'));
}

export async function createCanvasThreadApi(
  canvasId: string,
  title?: string,
): Promise<ThreadItem> {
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

export async function deleteCanvasThreadApi(
  canvasId: string,
  threadId: string,
): Promise<void> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/threads/${threadId}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除会话失败'));
}

export async function executeNodeDirect(
  nodeId: string,
  prompt: string,
  model?: string,
  params?: Record<string, unknown>,
) {
  const res = await fetch(`${API_BASE}/nodes/${nodeId}/execute-direct`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ prompt, model, params: params ?? {} }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '节点直接生成失败'));
  return res.json();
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
  mode: 'trim' | 'split' | 'burn_subtitles';
  start_sec?: number;
  end_sec?: number | null;
  split_count?: number;
  segments?: { start_sec: number; end_sec: number; title?: string }[];
  subtitle_node_id?: string | null;
  subtitle_srt?: string | null;
  save_to_canvas?: boolean;
}

export interface NodeVideoClipItem {
  url: string;
  thumbnail_url?: string | null;
  node_id: string | null;
  title: string;
  duration_seconds: number;
  size_bytes: number;
}

export interface NodeVideoClipResponse {
  items: NodeVideoClipItem[];
}

export async function clipVideoNodeApi(
  nodeId: string,
  payload: NodeVideoClipPayload,
): Promise<NodeVideoClipResponse> {
  const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/video-clip`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '视频无损剪辑处理失败'));
  return res.json();
}

export interface NodeAudioClipPayload {
  mode: 'process' | 'extract_subtitles';
  start_sec?: number;
  end_sec?: number | null;
  fade_in_sec?: number;
  fade_out_sec?: number;
  volume_gain_db?: number;
  normalize_loudness?: boolean;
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

export async function clipAudioNodeApi(
  nodeId: string,
  payload: NodeAudioClipPayload,
): Promise<NodeAudioClipResponse> {
  const res = await fetch(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}/audio-clip`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '音频无损剪辑处理失败'));
  return res.json();
}
