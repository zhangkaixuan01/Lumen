import type { CanvasSummary } from '@/types/canvas';
import { API_BASE, authHeaders, parseErrorMessage } from './client';

export async function enableCanvasShareApi(canvasId: string): Promise<{ canvas_id: string }> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/share`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '开启分享链接失败'));
  return res.json();
}

export async function fetchSharedCanvasApi(canvasId: string): Promise<CanvasSummary> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/shared`);
  if (!res.ok) throw new Error(await parseErrorMessage(res, '无法打开该分享画布'));
  return res.json();
}

export async function cloneCanvasApi(canvasId: string): Promise<CanvasSummary> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/clone`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '克隆画布失败'));
  return res.json();
}
