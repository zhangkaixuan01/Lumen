import type {
  StyleCardCreatePayload,
  StyleCardExtractPayload,
  StyleCardExtractResponse,
  StyleCardItem,
  StyleCardKind,
  StyleCardUpdatePayload,
} from '@/types/canvas';
import { API_BASE, authHeaders, parseErrorMessage } from './client';

export interface FetchStyleCardsOptions {
  scope?: 'all' | 'official' | 'personal' | 'team';
  teamId?: string | null;
  kind?: StyleCardKind | null;
  category?: string | null;
  q?: string;
  signal?: AbortSignal;
}

export interface FetchStyleCardsResponse {
  items: StyleCardItem[];
  total: number;
}

export async function fetchStyleCardsApi(
  opts?: FetchStyleCardsOptions,
): Promise<FetchStyleCardsResponse> {
  const qs = new URLSearchParams();
  if (opts?.scope) qs.set('scope', opts.scope);
  if (opts?.teamId) qs.set('team_id', opts.teamId);
  if (opts?.kind) qs.set('kind', opts.kind);
  if (opts?.category) qs.set('category', opts.category);
  if (opts?.q && opts.q.trim()) qs.set('q', opts.q.trim());
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  const res = await fetch(`${API_BASE}/library/styles${suffix}`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载风格知识库失败'));
  const raw = (await res.json()) as Partial<FetchStyleCardsResponse>;
  const items = Array.isArray(raw.items) ? raw.items : [];
  return {
    items,
    total: typeof raw.total === 'number' ? raw.total : items.length,
  };
}

export async function createStyleCardApi(
  payload: StyleCardCreatePayload,
): Promise<StyleCardItem> {
  const res = await fetch(`${API_BASE}/library/styles`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '保存风格卡失败'));
  return res.json();
}

export async function updateStyleCardApi(
  styleId: string,
  payload: StyleCardUpdatePayload,
): Promise<StyleCardItem> {
  const res = await fetch(`${API_BASE}/library/styles/${encodeURIComponent(styleId)}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '更新风格卡失败'));
  return res.json();
}

export async function deleteStyleCardApi(styleId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/library/styles/${encodeURIComponent(styleId)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除风格卡失败'));
}

export async function extractStyleCardApi(
  payload: StyleCardExtractPayload,
  opts?: { signal?: AbortSignal },
): Promise<StyleCardExtractResponse> {
  const res = await fetch(`${API_BASE}/library/styles/extract`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
    signal: opts?.signal,
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, 'AI 萃取风格基因失败'));
  return res.json();
}
