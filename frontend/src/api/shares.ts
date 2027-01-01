import type { CanvasSummary } from '@/types/canvas';
import { API_BASE, authHeaders, parseErrorMessage } from './client';

export async function enableCanvasShareApi(
  canvasId: string,
): Promise<{ canvas_id: string; shared_public?: boolean }> {
  const res = await fetch(`${API_BASE}/canvases/${encodeURIComponent(canvasId)}/share`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '开启分享链接失败'));
  return res.json();
}

export async function disableCanvasShareApi(
  canvasId: string,
): Promise<{ canvas_id: string; shared_public?: boolean }> {
  const res = await fetch(`${API_BASE}/canvases/${encodeURIComponent(canvasId)}/share`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '关闭公开分享失败'));
  return res.json();
}

export class ShareRequestError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

export async function fetchSharedCanvasApi(canvasId: string, signal?: AbortSignal): Promise<CanvasSummary> {
  const res = await fetch(`${API_BASE}/canvases/${encodeURIComponent(canvasId)}/shared`, {
    signal, cache: 'no-store',
  });
  if (!res.ok) throw new ShareRequestError(res.status, await parseErrorMessage(res, '无法打开该分享画布'));
  return res.json();
}

export async function cloneCanvasApi(canvasId: string, requirePublic = false): Promise<CanvasSummary> {
  const res = await fetch(`${API_BASE}/canvases/${encodeURIComponent(canvasId)}/clone`, {
    method: 'POST',
    headers: authHeaders(requirePublic ? { 'X-Lumen-Require-Public': 'true' } : undefined),
  });
  if (!res.ok) throw new ShareRequestError(res.status, await parseErrorMessage(res, '克隆画布失败'));
  return res.json();
}
