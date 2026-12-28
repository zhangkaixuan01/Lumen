import { API_BASE, authHeaders, parseErrorMessage } from './client';

export type AuditScope = 'personal' | 'team' | 'global';
export type AuditStatus = 'running' | 'success' | 'failed' | 'cancelled';
export type AuditKeySource = 'platform' | 'byok';
export type AuditCostBasis = 'exact_usage' | 'estimated' | 'zero' | 'unknown';

export interface AuditQueryParams {
  scope?: AuditScope;
  team_id?: string | null;
  start_at?: string;
  end_at?: string;
  category?: string;
  provider?: string;
  model_id?: string;
  status?: string;
  cost_basis?: string;
  key_source?: string;
  folder_id?: string;
  canvas_id?: string;
  run_id?: string;
  target_user_id?: string;
  client_ip?: string;
  q?: string;
  page?: number;
  page_size?: number;
}

export interface AuditKpi {
  total_cost_cny: number;
  platform_cost_cny: number;
  byok_cost_cny: number;
  byok_unsettled?: number;
  platform_unsettled?: number;
  exact_cost_cny?: number;
  estimated_cost_cny?: number;
  total_calls: number;
  success_calls: number;
  failed_calls: number;
  running_calls: number;
  unknown_cost_calls?: number;
  last_settled_at?: string | null;
  cancelled_calls?: number;
  success_rate: number;
  total_input_tokens: number;
  total_cache_read_tokens: number;
  total_output_tokens: number;
  cache_hit_rate: number;
  total_billing_tokens: number;
  image_count: number;
  video_count: number;
  video_duration_sec: number;
  audio_count: number;
  audio_duration_sec: number;
  avg_latency_ms: number | null;
}

export type AuditSummaryKpi = AuditKpi;

export type AuditTrendBucketEntry =
  | number
  | {
      cost_cny?: number;
      calls?: number;
    };

export interface AuditDailyTrendCategoryMap {
  llm?: AuditTrendBucketEntry;
  image?: AuditTrendBucketEntry;
  video?: AuditTrendBucketEntry;
  audio?: AuditTrendBucketEntry;
  other?: AuditTrendBucketEntry;
  [key: string]: AuditTrendBucketEntry | undefined;
}

export interface AuditDailyTrendPoint {
  unsettled_calls?: number;
  date: string;
  total_cost_cny: number;
  total_calls: number;
  by_category: AuditDailyTrendCategoryMap;
}

export interface AuditRankingItem {
  unsettled_calls?: number;
  key?: string | null;
  id?: string | null;
  label?: string | null;
  name?: string | null;
  provider?: string | null;
  model_id?: string | null;
  canvas_id?: string | null;
  canvas_title?: string | null;
  folder_name?: string | null;
  user_id?: string | null;
  username?: string | null;
  nickname?: string | null;
  total_cost_cny?: number;
  cost_cny?: number;
  total_calls?: number;
  calls?: number;
  is_deleted?: boolean;
}

export interface AuditSummaryResponse {
  scope: AuditScope;
  team_id: string | null;
  can_view_client_ip: boolean;
  kpi: AuditKpi;
  daily_trend: AuditDailyTrendPoint[];
  rankings: {
    by_model: AuditRankingItem[];
    by_canvas: AuditRankingItem[];
    by_user: AuditRankingItem[];
    by_category?: AuditRankingItem[];
  };
}

export interface AuditLogItem {
  id: string;
  status: AuditStatus | string;
  user_id?: string | null;
  username?: string | null;
  username_snapshot?: string | null;
  nickname?: string | null;
  client_ip?: string | null;
  space_type?: string | null;
  team_id?: string | null;
  team_name?: string | null;
  team_name_snapshot?: string | null;
  folder_id?: string | null;
  folder_name?: string | null;
  folder_name_snapshot?: string | null;
  canvas_id?: string | null;
  canvas_title?: string | null;
  canvas_title_snapshot?: string | null;
  node_id?: string | null;
  node_title?: string | null;
  node_title_snapshot?: string | null;
  run_id?: string | null;
  category: string;
  action?: string | null;
  provider: string;
  model_id: string;
  vendor_task_id?: string | null;
  vendor_request_id?: string | null;
  parent_vendor_task_id?: string | null;
  input_summary?: string | null;
  params?: Record<string, unknown> | null;
  output_summary?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  key_source: AuditKeySource | string;
  input_tokens: number;
  cache_read_tokens: number;
  output_tokens: number;
  reasoning_tokens?: number;
  billing_tokens: number;
  media_count: number;
  duration_sec?: number | null;
  cost_cny: number;
  cost_basis: AuditCostBasis | string;
  started_at: string;
  completed_at?: string | null;
  created_at?: string | null;
  latency_ms?: number | null;
  first_token_ms?: number | null;
}

export interface AuditLogDetail extends AuditLogItem {
  input_payload?: Record<string, unknown> | null;
  output_payload?: Record<string, unknown> | null;
  vendor_usage?: Record<string, unknown> | null;
  pricing_detail?: Record<string, unknown> | null;
  thread_id?: string | null;
  task_item_id?: string | null;
  agent_spec_version_id?: string | null;
  agent_spec_version_tag?: string | null;
  existing_eval_case_id?: string | null;
  can_view_client_ip: boolean;
  related_logs: AuditLogItem[];
}

export interface AuditLogsPageResponse {
  items: AuditLogItem[];
  total: number;
  page: number;
  page_size: number;
  can_view_client_ip: boolean;
}

export interface AuditNamedOption {
  id?: string;
  value?: string;
  name?: string;
  title?: string;
  label?: string;
  username?: string;
  nickname?: string;
  folder_id?: string | null;
  folder_name?: string | null;
  provider?: string | null;
}

export interface AuditFiltersResponse {
  owned_teams: Array<{ id: string; name: string }>;
  categories: Array<string | AuditNamedOption>;
  providers: Array<string | AuditNamedOption>;
  models: Array<string | AuditNamedOption>;
  folders: Array<{ id: string; name: string }>;
  canvases: Array<{ id: string; title?: string; name?: string; folder_id?: string | null; folder_name?: string | null }>;
  users: Array<{ id: string; username?: string | null; nickname?: string | null; label?: string | null }>;
  teams: Array<{ id: string; name: string }>;
}

interface AuditHttpError extends Error {
  status?: number;
}

function buildAuditQueryString(params: AuditQueryParams): string {
  const qs = new URLSearchParams();
  const entries = Object.entries(params) as Array<[keyof AuditQueryParams, unknown]>;
  for (const [key, raw] of entries) {
    if (raw === undefined || raw === null) continue;
    const str = String(raw).trim();
    if (!str) continue;
    qs.set(key, str);
  }
  const encoded = qs.toString();
  return encoded ? `?${encoded}` : '';
}

async function throwAuditHttpError(res: Response, fallback: string): Promise<never> {
  const err = new Error(await parseErrorMessage(res, fallback)) as AuditHttpError;
  err.status = res.status;
  throw err;
}

function extractDownloadFilename(contentDisposition: string | null, fallback: string): string {
  if (!contentDisposition) return fallback;
  const utf8Match = contentDisposition.match(/filename\*\s*=\s*(?:UTF-8|utf-8)''([^;\r\n]+)/i);
  if (utf8Match?.[1]) {
    try {
      const decoded = decodeURIComponent(utf8Match[1].trim().replace(/^["']|["']$/g, ''));
      if (decoded) return decoded;
    } catch {
      // fall through to plain filename
    }
  }
  const plainMatch = contentDisposition.match(/filename\s*=\s*(?:"([^"]+)"|'([^']+)'|([^;\r\n]+))/i);
  const candidate = (plainMatch?.[1] || plainMatch?.[2] || plainMatch?.[3] || '').trim();
  return candidate || fallback;
}

export async function fetchAuditSummaryApi(
  params: AuditQueryParams = {},
  opts?: { signal?: AbortSignal },
): Promise<AuditSummaryResponse> {
  const res = await fetch(`${API_BASE}/audit/summary${buildAuditQueryString(params)}`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) {
    await throwAuditHttpError(res, '加载用量统计概览失败');
  }
  return res.json();
}

export async function fetchAuditLogsApi(
  params: AuditQueryParams = {},
  opts?: { signal?: AbortSignal },
): Promise<AuditLogsPageResponse> {
  const res = await fetch(`${API_BASE}/audit/logs${buildAuditQueryString(params)}`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) {
    await throwAuditHttpError(res, '加载调用明细列表失败');
  }
  return res.json();
}

export async function fetchAuditLogDetailApi(
  auditId: string,
  scope: AuditScope = 'personal',
  teamId?: string | null,
  opts?: { signal?: AbortSignal },
): Promise<AuditLogDetail> {
  const qs = buildAuditQueryString({
    scope,
    ...(teamId ? { team_id: teamId } : {}),
  });
  const res = await fetch(`${API_BASE}/audit/logs/${encodeURIComponent(auditId)}${qs}`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) {
    await throwAuditHttpError(res, '加载调用审计详情失败');
  }
  return res.json();
}

export async function fetchAuditFiltersApi(
  scope: AuditScope = 'personal',
  teamId?: string | null,
  opts?: { signal?: AbortSignal },
): Promise<AuditFiltersResponse> {
  const qs = buildAuditQueryString({
    scope,
    ...(teamId ? { team_id: teamId } : {}),
  });
  const res = await fetch(`${API_BASE}/audit/filters${qs}`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) {
    await throwAuditHttpError(res, '加载审计筛选项失败');
  }
  return res.json();
}

export async function exportAuditCsvApi(
  params: AuditQueryParams = {},
): Promise<{ filename: string; truncated: boolean }> {
  const exportParams: AuditQueryParams = { ...params };
  delete exportParams.page;
  delete exportParams.page_size;

  const res = await fetch(`${API_BASE}/audit/export${buildAuditQueryString(exportParams)}`, {
    headers: authHeaders(),
  });
  if (!res.ok) {
    await throwAuditHttpError(res, '导出审计记录 CSV 失败');
  }
  const filename = extractDownloadFilename(
    res.headers.get('Content-Disposition'),
    'lumen_usage_audit.csv',
  );
  const truncated = res.headers.get('X-Audit-Export-Truncated')?.toLowerCase() === 'true';
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  try {
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
  }
  return { filename, truncated };
}
