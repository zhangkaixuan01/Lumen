import type { RuntimeSnapshotResponse } from './agentRuns';
import type {
  CanvasCommentItem,
  CanvasSettingsData,
  CanvasSummary,
  CharacterCardItem,
  CollaboratorPresence,
  FolderItem,
  ProductionBibleData,
  SpaceType,
  TeamItem,
} from '@/types/canvas';
import { API_BASE, authHeaders, getClientId, parseErrorMessage } from './client';

export async function fetchTeamsApi(): Promise<TeamItem[]> {
  const res = await fetch(`${API_BASE}/teams`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载团队列表失败'));
  return res.json();
}

export async function createTeamApi(name: string): Promise<TeamItem> {
  const res = await fetch(`${API_BASE}/teams`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ name }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '创建团队失败'));
  return res.json();
}

export async function updateTeamApi(teamId: string, name: string): Promise<TeamItem> {
  const res = await fetch(`${API_BASE}/teams/${teamId}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ name }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '重命名团队失败'));
  return res.json();
}

export async function deleteTeamApi(teamId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/teams/${teamId}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除团队失败'));
}

// Bound read requests including response body transfer. Navigation still cancels them immediately.
function readSignal(signal?: AbortSignal) {
  if (typeof AbortSignal.timeout !== 'function') return signal;
  const timeout = AbortSignal.timeout(30_000);
  if (!signal) return timeout;
  return typeof AbortSignal.any === 'function' ? AbortSignal.any([signal, timeout]) : signal;
}

export async function fetchFolders(
  spaceType: SpaceType,
  teamId?: string | null,
  signal?: AbortSignal,
): Promise<FolderItem[]> {
  const qs = new URLSearchParams({ space_type: spaceType });
  if (spaceType === 'team' && teamId) {
    qs.set('team_id', teamId);
  }
  const res = await fetch(`${API_BASE}/folders?${qs.toString()}`, {
    signal: readSignal(signal),
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载文件夹失败'));
  return res.json();
}

export async function createFolderApi(
  name: string,
  spaceType: SpaceType,
  teamId?: string | null,
): Promise<FolderItem> {
  const res = await fetch(`${API_BASE}/folders`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      name,
      space_type: spaceType,
      team_id: spaceType === 'team' ? (teamId ?? null) : null,
    }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '新建文件夹失败'));
  return res.json();
}

export async function fetchFolderDetailApi(folderId: string, signal?: AbortSignal): Promise<FolderItem> {
  const res = await fetch(`${API_BASE}/folders/${folderId}`, {
    signal: readSignal(signal),
    headers: authHeaders(),
  });
  if (!res.ok) throw Object.assign(new Error(await parseErrorMessage(res, '加载项目详情失败')), { status: res.status });
  return res.json();
}

export async function renameFolderApi(folderId: string, name: string): Promise<FolderItem> {
  const res = await fetch(`${API_BASE}/folders/${folderId}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ name }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '重命名文件夹失败'));
  return res.json();
}

export async function updateFolderSettingsApi(
  folderId: string,
  settings: Record<string, unknown>,
): Promise<FolderItem> {
  const res = await fetch(`${API_BASE}/folders/${folderId}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ settings }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '保存项目记忆设置失败'));
  return res.json();
}

export async function deleteFolderApi(folderId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/folders/${folderId}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除文件夹失败'));
}

export type CanvasSort = 'updated_desc' | 'created_desc' | 'created_asc';
export type CanvasCursor = { id: string; timestamp: string };

interface CanvasQuery {
  spaceType?: SpaceType;
  teamId?: string | null;
  folderId?: string | null;
  rootOnly?: boolean;
  limit?: number;
  includeGraph?: boolean;
  search?: string;
  sort?: CanvasSort;
  signal?: AbortSignal;
}

function listQuery(params?: CanvasQuery) {
  const qs = new URLSearchParams();
  if (params?.spaceType) qs.set('space_type', params.spaceType);
  if (params?.spaceType === 'team' && params?.teamId) qs.set('team_id', params.teamId);
  if (params?.folderId) qs.set('folder_id', params.folderId);
  if (params?.rootOnly) qs.set('root_only', 'true');
  if (params?.limit) qs.set('limit', String(params.limit));
  qs.set('include_graph', params?.includeGraph ? 'true' : 'false');

  if (params?.search) qs.set('search', params.search);
  if (params?.sort) qs.set('sort', params.sort);
  return qs;
}

export const WORKSPACE_PAGE_SIZE = 48;

export async function fetchWorkspacePage(
  params: CanvasQuery,
  cursor?: CanvasCursor,
) {
  const qs = listQuery(params);
  const recent = !params.sort || params.sort === 'updated_desc';
  qs.set('include_threads', 'false');
  qs.set('limit', String(WORKSPACE_PAGE_SIZE + 1));
  if (cursor) {
    qs.set(recent ? 'before_updated_at' : 'before_created_at', cursor.timestamp);
    qs.set('before_id', cursor.id);
  } else if (params.folderId) {
    qs.set('include_total', 'true');
  }
  const res = await fetch(`${API_BASE}/canvases?${qs}`, {
    headers: authHeaders(), signal: readSignal(params.signal),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载画布列表失败'));
  const data: CanvasSummary[] = await res.json();
  const items = data.slice(0, WORKSPACE_PAGE_SIZE);
  const last = items.at(-1);
  const timestamp = recent ? last?.updated_at : last?.created_at;
  let next: CanvasCursor | undefined;
  if (last && data.length > items.length) {
    if (!timestamp || (cursor?.id === last.id && cursor.timestamp === timestamp)) {
      throw new Error('分页游标无效，请刷新重试');
    }
    next = { timestamp, id: last.id };
  }
  const total = res.headers.get('X-Total-Count');
  return { items, next, total: total === null ? undefined : Number(total) };
}

// Consumers such as the project switcher still need a complete list.
export async function fetchCanvases(params?: Omit<CanvasQuery, 'sort'>): Promise<CanvasSummary[]> {
  const qs = listQuery(params);
  const pageSize = params?.limit ?? 100;
  const all = new Map<string, CanvasSummary>();
  while (true) {
    const res = await fetch(`${API_BASE}/canvases?${qs}`, { headers: authHeaders(), signal: readSignal(params?.signal) });
    if (!res.ok) throw new Error(await parseErrorMessage(res, '加载画布列表失败'));
    const page: CanvasSummary[] = await res.json();
    for (const row of page) all.set(row.id, row);
    const last = page.at(-1);
    if (params?.limit || page.length < pageSize || !last?.updated_at || last.id === qs.get('before_id')) break;
    qs.set('before_updated_at', last.updated_at);
    qs.set('before_id', last.id);
  }
  return [...all.values()];
}

export interface CanvasBootstrapResponse {
  canvas: CanvasSummary;
  runtime: RuntimeSnapshotResponse | null;
}

export async function fetchCanvasBootstrap(
  canvasId: string,
  opts?: { messagesLimit?: number; includeVersions?: boolean; signal?: AbortSignal },
): Promise<CanvasBootstrapResponse> {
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
      signal: readSignal(opts?.signal),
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

export async function fetchCanvasDetail(canvasId: string, signal?: AbortSignal): Promise<CanvasSummary> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}`, {
    signal: readSignal(signal),
    headers: authHeaders(),
  });
  if (!res.ok) {
    const err = new Error(await parseErrorMessage(res, '加载画布详情失败')) as Error & {
      status?: number;
    };
    err.status = res.status;
    throw err;
  }
  return res.json();
}

export async function reportCanvasPresenceApi(
  canvasId: string,
  payload: {
    x: number;
    y: number;
    zoom: number;
    spotlight?: boolean;
    viewport_w?: number;
    viewport_h?: number;
    client_id?: string;
    active_node_ids?: string[];
    editing_node_id?: string | null;
    editing_node_title?: string | null;
  },
): Promise<{ ok?: boolean; collaborators?: CollaboratorPresence[] }> {
  try {
    const res = await fetch(`${API_BASE}/canvases/${canvasId}/presence`, {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        ...payload,
        client_id: payload.client_id ?? getClientId(),
      }),
    });
    if (!res.ok) {
      if (res.status === 401 || res.status === 403) {
        await parseErrorMessage(res, '上报协作者状态失败');
      }
      return {};
    }
    return (await res.json()) as { ok?: boolean; collaborators?: CollaboratorPresence[] };
  } catch {
    return {};
  }
}

export async function fetchCanvasPresenceApi(canvasId: string): Promise<CollaboratorPresence[]> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}/presence`, {
    headers: authHeaders(),
  });
  if (!res.ok) {
    if (res.status === 401 || res.status === 403) {
      await parseErrorMessage(res, '获取协作者状态失败');
    }
    return [];
  }
  return res.json();
}

export async function createCanvasApi(payload?: {
  title?: string;
  description?: string;
  space_type?: SpaceType;
  team_id?: string | null;
  folder_id?: string | null;
  seed_starter_node?: boolean;
}): Promise<CanvasSummary> {
  const res = await fetch(`${API_BASE}/canvases`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      title: payload?.title ?? '未命名画布',
      description: payload?.description ?? '',
      space_type: payload?.space_type ?? 'personal',
      team_id: payload?.space_type === 'team' ? (payload?.team_id ?? null) : null,
      folder_id: payload?.folder_id ?? null,
      seed_starter_node: payload?.seed_starter_node ?? false,
    }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '新建画布失败'));
  return res.json();
}

export async function updateCanvasApi(
  canvasId: string,
  payload: {
    title?: string;
    description?: string;
    cover_url?: string | null;
    space_type?: SpaceType;
    folder_id?: string | null;
    viewport?: Record<string, unknown>;
    settings?: Partial<CanvasSettingsData>;
    specs_guard?: { expected: ProductionBibleData | null; keys?: string[] };
  },
): Promise<CanvasSummary & { previous_production_bible?: ProductionBibleData }> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '更新画布失败'));
  return res.json();
}

export async function deleteCanvasApi(canvasId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/canvases/${canvasId}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除画布失败'));
}

export class PartialCanvasMoveError extends Error {
  constructor(readonly affected: number, readonly expected: number) {
    super('仅移动了 ' + affected + '/' + expected + ' 幅画布，请刷新后核对画布及项目。');
  }
}

export async function batchCanvasesApi(payload: {
  canvas_ids: string[];
  action: 'move_to_folder' | 'move_to_space' | 'delete';
  expected_titles?: Record<string, string>;
  source_team_id?: string | null;
  target_folder_id?: string | null;
  target_space_type?: SpaceType;
  target_team_id?: string | null;
}): Promise<{ affected: number; deleted_ids?: string[] }> {
  const res = await fetch(`${API_BASE}/canvases/batch`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '批量操作失败'));
  const data: { affected: number; deleted_ids?: string[] } = await res.json();
  const expected = new Set(payload.canvas_ids).size;
  const affected = Number.isSafeInteger(data?.affected) && data.affected >= 0 && data.affected <= expected
    ? data.affected : 0;
  if (payload.action !== 'delete' && affected !== expected) {
    throw new PartialCanvasMoveError(affected, expected);
  }
  if (payload.action === 'delete' && data?.deleted_ids !== undefined) {
    if (!Array.isArray(data.deleted_ids)) return { affected: 0 };
    const ids = new Set(data.deleted_ids);
    if (ids.size === affected && ids.size === data.deleted_ids.length &&
        data.deleted_ids.every(id => payload.canvas_ids.includes(id))) {
      return { affected, deleted_ids: data.deleted_ids };
    }
    // Contradictory receipts do not establish that any specific item was deleted.
    return { affected: 0 };
  }
  return { affected };
}

export interface FolderCharacterCardsResponse {
  folder_id: string;
  folder_name: string;
  can_edit: boolean;
  items: CharacterCardItem[];
}

export interface CanvasCharacterCardsResponse {
  canvas_id: string;
  can_edit: boolean;
  items: CharacterCardItem[];
}

export async function fetchFolderCharacterCards(
  folderId: string,
): Promise<FolderCharacterCardsResponse> {
  const res = await fetch(
    `${API_BASE}/folders/${encodeURIComponent(folderId)}/character-cards`,
    { headers: authHeaders() },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载项目角色资产卡失败'));
  return res.json();
}

export async function updateFolderCharacterCards(
  folderId: string,
  items: CharacterCardItem[],
): Promise<FolderCharacterCardsResponse> {
  const res = await fetch(
    `${API_BASE}/folders/${encodeURIComponent(folderId)}/character-cards`,
    {
      method: 'PUT',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ items }),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '保存项目角色资产卡失败'));
  return res.json();
}

export async function fetchCanvasCharacterCards(
  canvasId: string,
): Promise<CanvasCharacterCardsResponse> {
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/character-cards`,
    { headers: authHeaders() },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载画布角色资产卡失败'));
  return res.json();
}

export async function updateCanvasCharacterCards(
  canvasId: string,
  items: CharacterCardItem[],
): Promise<CanvasCharacterCardsResponse> {
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/character-cards`,
    {
      method: 'PUT',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ items }),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '保存画布角色资产卡失败'));
  return res.json();
}

export const fetchFolderCharacterCardsApi = fetchFolderCharacterCards;
export const updateFolderCharacterCardsApi = updateFolderCharacterCards;
export const fetchCanvasCharacterCardsApi = fetchCanvasCharacterCards;
export const updateCanvasCharacterCardsApi = updateCanvasCharacterCards;

export interface CanvasCommentMutationResponse {
  canvas_id?: string;
  items?: CanvasCommentItem[];
  comment?: CanvasCommentItem;
  deleted_id?: string;
}

function normalizeCommentsMutationResult(raw: unknown): CanvasCommentMutationResponse {
  if (!raw || typeof raw !== 'object') return {};
  if (Array.isArray(raw)) {
    return { items: raw as CanvasCommentItem[] };
  }
  const obj = raw as Record<string, unknown>;
  const items = Array.isArray(obj.items)
    ? (obj.items as CanvasCommentItem[])
    : Array.isArray(obj.comments)
      ? (obj.comments as CanvasCommentItem[])
      : undefined;
  const comment =
    obj.comment && typeof obj.comment === 'object'
      ? (obj.comment as CanvasCommentItem)
      : typeof obj.id === 'string' && typeof obj.text === 'string'
        ? (obj as unknown as CanvasCommentItem)
        : undefined;
  const deleted_id = typeof obj.deleted_id === 'string' ? obj.deleted_id : undefined;
  return {
    ...(typeof obj.canvas_id === 'string' ? { canvas_id: obj.canvas_id } : {}),
    ...(items ? { items } : {}),
    ...(comment ? { comment } : {}),
    ...(deleted_id ? { deleted_id } : {}),
  };
}

export async function fetchCanvasCommentsApi(canvasId: string): Promise<CanvasCommentItem[]> {
  const res = await fetch(`${API_BASE}/canvases/${encodeURIComponent(canvasId)}/comments`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载画布批注失败'));
  const raw: unknown = await res.json();
  if (Array.isArray(raw)) return raw as CanvasCommentItem[];
  if (raw && typeof raw === 'object') {
    const obj = raw as Record<string, unknown>;
    if (Array.isArray(obj.items)) return obj.items as CanvasCommentItem[];
    if (Array.isArray(obj.comments)) return obj.comments as CanvasCommentItem[];
  }
  return [];
}

export async function createCanvasCommentApi(
  canvasId: string,
  payload: { text: string; node_id?: string | null; x?: number; y?: number },
): Promise<CanvasCommentMutationResponse> {
  const res = await fetch(`${API_BASE}/canvases/${encodeURIComponent(canvasId)}/comments`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '发布审片批注失败'));
  return normalizeCommentsMutationResult(await res.json());
}

export async function replyCanvasCommentApi(
  canvasId: string,
  commentId: string,
  text: string,
): Promise<CanvasCommentMutationResponse> {
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/comments/${encodeURIComponent(commentId)}/reply`,
    {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ text }),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '回复批注失败'));
  return normalizeCommentsMutationResult(await res.json());
}

export async function updateCanvasCommentApi(
  canvasId: string,
  commentId: string,
  payload: { resolved?: boolean; text?: string },
): Promise<CanvasCommentMutationResponse> {
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/comments/${encodeURIComponent(commentId)}`,
    {
      method: 'PATCH',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    },
  );
  if (!res.ok) {
    const fallback =
      payload.text === undefined && payload.resolved !== undefined
        ? '更新批注状态失败'
        : '更新批注失败';
    throw new Error(await parseErrorMessage(res, fallback));
  }
  return normalizeCommentsMutationResult(await res.json());
}

export async function resolveCanvasCommentApi(
  canvasId: string,
  commentId: string,
  resolved: boolean,
): Promise<CanvasCommentMutationResponse> {
  return updateCanvasCommentApi(canvasId, commentId, { resolved });
}

export async function deleteCanvasCommentApi(
  canvasId: string,
  commentId: string,
): Promise<CanvasCommentMutationResponse> {
  const res = await fetch(
    `${API_BASE}/canvases/${encodeURIComponent(canvasId)}/comments/${encodeURIComponent(commentId)}`,
    {
      method: 'DELETE',
      headers: authHeaders(),
    },
  );
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除批注失败'));
  const text = await res.text();
  if (!text) return { deleted_id: commentId };
  try {
    return normalizeCommentsMutationResult(JSON.parse(text));
  } catch {
    return { deleted_id: commentId };
  }
}
