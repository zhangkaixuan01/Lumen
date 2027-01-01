import { API_BASE, authHeaders, parseErrorMessage } from './client';

export interface AdminEvalHttpError extends Error {
  status?: number;
}

async function throwEvalHttpError(res: Response, fallback: string): Promise<never> {
  const err = new Error(await parseErrorMessage(res, fallback)) as AdminEvalHttpError;
  err.status = res.status;
  throw err;
}

function buildQuery(params: Record<string, unknown>): string {
  const qs = new URLSearchParams();
  for (const [k, raw] of Object.entries(params)) {
    if (raw === undefined || raw === null) continue;
    if (Array.isArray(raw)) {
      for (const item of raw) {
        const s = String(item ?? '').trim();
        if (s) qs.append(k, s);
      }
      continue;
    }
    const str = String(raw).trim();
    if (!str) continue;
    qs.set(k, str);
  }
  const encoded = qs.toString();
  return encoded ? `?${encoded}` : '';
}

function extractDownloadFilename(contentDisposition: string | null, fallback: string): string {
  if (!contentDisposition) return fallback;
  const utf8Match = contentDisposition.match(/filename\*\s*=\s*(?:UTF-8|utf-8)''([^;\r\n]+)/i);
  if (utf8Match?.[1]) {
    try {
      const decoded = decodeURIComponent(utf8Match[1].trim().replace(/^["']|["']$/g, ''));
      if (decoded) return decoded;
    } catch {
      // fall through
    }
  }
  const plainMatch = contentDisposition.match(
    /filename\s*=\s*(?:"([^"]+)"|'([^']+)'|([^;\r\n]+))/i,
  );
  const candidate = (plainMatch?.[1] || plainMatch?.[2] || plainMatch?.[3] || '').trim();
  return candidate || fallback;
}

/* ==========================================================================
   1. Eval Settings (Admin-only Dedicated Keys, Endpoints & Guardrails)
   ========================================================================== */

export type EvalSecretKey =
  | 'eval_deepseek_api_key'
  | 'eval_volcengine_ark_api_key'
  | 'eval_volcengine_speech_api_key'
  | 'eval_dashscope_api_key'
  | 'eval_openai_api_key';

export type EvalEndpointKey = 'eval_openai_base_url' | 'eval_dashscope_endpoint';

export type EvalSettingSource = 'admin_db' | 'env' | 'unconfigured' | 'decryption_error';

export interface EvalSecretFieldState {
  value: string;
  configured: boolean;
  source: EvalSettingSource;
  decryption_error?: boolean;
}

export interface EvalEndpointFieldState {
  value: string;
  configured: boolean;
  source: EvalSettingSource;
}

export interface EvalDefaultsState {
  default_candidate_model: string;
  default_judge_model: string;
  default_concurrency: number;
  max_cost_cny_per_run: number;
  max_total_tokens_per_run: number;
  trial_timeout_sec: number;
  judge_timeout_sec: number;
}

export interface EvalSettingsResponse {
  fields: Record<EvalSecretKey, EvalSecretFieldState>;
  endpoints: Record<EvalEndpointKey, EvalEndpointFieldState>;
  defaults: EvalDefaultsState;
  default_sources?: Partial<Record<keyof EvalDefaultsState, EvalSettingSource>>;
  decryption_error_keys: string[];
  agent_ready: boolean;
  judge_ready: boolean;
  overall_source?: 'admin_db' | 'env' | 'unconfigured';
  updated_by: string | null;
  updated_at: string | null;
}

export interface EvalSettingsUpdatePayload {
  eval_deepseek_api_key?: string | null;
  eval_volcengine_ark_api_key?: string | null;
  eval_volcengine_speech_api_key?: string | null;
  eval_dashscope_api_key?: string | null;
  eval_openai_api_key?: string | null;
  eval_openai_base_url?: string | null;
  eval_dashscope_endpoint?: string | null;
  default_candidate_model?: string | null;
  default_judge_model?: string | null;
  default_concurrency?: number | null;
  max_cost_cny_per_run?: number | null;
  max_total_tokens_per_run?: number | null;
  trial_timeout_sec?: number | null;
  judge_timeout_sec?: number | null;
}

export interface EvalSettingsCheckPayload extends EvalSettingsUpdatePayload {
  candidate_model?: string;
  judge_model?: string;
  candidate_model_spec?: string;
  judge_model_spec?: string;
}

export interface EvalConnectivityProbeResult {
  ok: boolean;
  provider: string;
  model: string;
  latency_ms: number;
  error: string | null;
}

export interface EvalConnectivityCheckResponse {
  candidate: EvalConnectivityProbeResult;
  judge: EvalConnectivityProbeResult;
}

export async function fetchEvalSettingsApi(opts?: {
  signal?: AbortSignal;
}): Promise<EvalSettingsResponse> {
  const res = await fetch(`${API_BASE}/admin/evals/settings`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) await throwEvalHttpError(res, '加载评测配置失败');
  return res.json();
}

export async function updateEvalSettingsApi(
  payload: EvalSettingsUpdatePayload,
): Promise<EvalSettingsResponse> {
  const res = await fetch(`${API_BASE}/admin/evals/settings`, {
    method: 'PUT',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) await throwEvalHttpError(res, '保存评测配置失败');
  return res.json();
}

export async function checkEvalSettingsConnectivityApi(
  draftOverrides?: EvalSettingsCheckPayload,
  opts?: { signal?: AbortSignal },
): Promise<EvalConnectivityCheckResponse> {
  const res = await fetch(`${API_BASE}/admin/evals/settings/check`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(draftOverrides ?? {}),
    signal: opts?.signal,
  });
  if (!res.ok) await throwEvalHttpError(res, '评测连通性检测失败');
  return res.json();
}

/* ==========================================================================
   2. Spec Versions & Unified Diff
   ========================================================================== */

export interface SpecChangedComponent {
  surface: 'prompt' | 'skills' | 'tools' | 'routing' | string;
  key: string;
  change_type: 'added' | 'removed' | 'modified' | string;
  lines_added: number;
  lines_removed: number;
}

export interface SpecDiffStats {
  added: number;
  removed: number;
  modified: number;
  lines_added: number;
  lines_removed: number;
}

export interface SpecDiffPayload {
  is_initial?: boolean;
  has_changes: boolean;
  old_spec_hash?: string | null;
  new_spec_hash?: string | null;
  from_version?: { id: string; version_tag: string; spec_hash?: string } | null;
  to_version?: { id: string; version_tag: string; spec_hash?: string } | null;
  stats: SpecDiffStats;
  changed_components: SpecChangedComponent[];
  hunks: Record<string, string>;
}

export interface SpecLiveAuditKpi {
  total_calls: number;
  failed_calls: number;
  error_rate: number;
  total_cost_cny: number;
  avg_cost_cny: number;
  cache_hit_rate: number;
  avg_latency_ms: number | null;
}

export interface SpecLatestEvalRunSummary {
  id: string;
  name: string;
  status: string;
  candidate_model_spec?: string;
  judge_model_spec?: string | null;
  trials_per_case?: number;
  total_trials?: number;
  completed_trials?: number;
  passed_trials?: number;
  failed_trials?: number;
  total_cost_cny?: number | null;
  summary_metrics?: EvalRunSummaryMetrics;
  strict_all_pass_rate?: number | null;
  pass_at_k_rate?: number | null;
  pass_pow_k_rate?: number | null;
  avg_judge_score?: number | null;
  created_at?: string | null;
  completed_at?: string | null;
}

export interface SpecVersionItem {
  id: string;
  seq: number;
  version_tag: string;
  git_commit: string | null;
  spec_hash: string;
  parent_version_id: string | null;
  prompt_hash: string;
  skills_hashes?: Record<string, string>;
  tools_hashes?: Record<string, string>;
  routing_hash: string;
  diff_summary?: SpecDiffPayload | null;
  changelog_md: string;
  changelog_source: 'auto' | 'git_yaml' | 'cli' | 'manual_ui' | string;
  changelog_updated_by: string | null;
  changelog_updated_at: string | null;
  is_baseline: boolean;
  is_live?: boolean;
  created_at: string;
  updated_at?: string | null;
  prod_kpis?: SpecLiveAuditKpi | null;
  latest_eval_run?: SpecLatestEvalRunSummary | null;
}

export interface SpecVersionsListResponse {
  items: SpecVersionItem[];
  live_version_id: string | null;
  live_version_tag?: string | null;
  live_spec_hash?: string | null;
  live_version_recorded?: boolean;
  baseline_version_id?: string | null;
}

export async function fetchSpecVersionsApi(opts?: {
  signal?: AbortSignal;
}): Promise<SpecVersionsListResponse> {
  const res = await fetch(`${API_BASE}/admin/evals/versions`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) await throwEvalHttpError(res, '加载 Agent Spec 版本列表失败');
  const raw = await res.json();
  const items: SpecVersionItem[] = Array.isArray(raw) ? raw : Array.isArray(raw?.items) ? raw.items : [];
  const liveVersionRecorded =
    typeof raw?.live_version_recorded === 'boolean'
      ? raw.live_version_recorded
      : items.some((v) => Boolean(v.is_live));
  const liveItem = liveVersionRecorded ? (items.find((v) => v.is_live) ?? null) : null;
  const baseItem = items.find((v) => v.is_baseline) ?? null;
  return {
    items,
    live_version_id: liveVersionRecorded
      ? ((raw?.live_version_id as string | null) ?? liveItem?.id ?? null)
      : null,
    live_version_tag: liveVersionRecorded
      ? ((raw?.live_version_tag as string | null) ?? liveItem?.version_tag ?? null)
      : null,
    live_spec_hash: (raw?.live_spec_hash as string | null) ?? liveItem?.spec_hash ?? null,
    live_version_recorded: liveVersionRecorded,
    baseline_version_id: (raw?.baseline_version_id as string | null) ?? baseItem?.id ?? null,
  };
}

export async function createSpecSnapshotApi(payload?: {
  note?: string;
}): Promise<SpecVersionItem> {
  const res = await fetch(`${API_BASE}/admin/evals/versions/snapshot`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload ?? {}),
  });
  if (!res.ok) await throwEvalHttpError(res, '扫描生成 Agent Spec 快照失败');
  const data = await res.json();
  return (data?.version ?? data) as SpecVersionItem;
}

export async function fetchSpecDiffApi(
  fromVersionId: string,
  toVersionId: string,
  opts?: { signal?: AbortSignal },
): Promise<SpecDiffPayload> {
  const qs = buildQuery({
    compare_to: fromVersionId,
  });
  const res = await fetch(
    `${API_BASE}/admin/evals/versions/${encodeURIComponent(toVersionId)}/diff${qs}`,
    {
      headers: authHeaders(),
      signal: opts?.signal,
    },
  );
  if (!res.ok) await throwEvalHttpError(res, '加载版本 Diff 失败');
  const raw = await res.json();
  const diffBody = (raw?.diff ?? raw) as SpecDiffPayload;
  return {
    ...diffBody,
    from_version: raw?.from_version ?? diffBody.from_version ?? null,
    to_version: raw?.to_version ?? diffBody.to_version ?? null,
  };
}

export async function updateSpecVersionApi(
  versionId: string,
  payload: { changelog_md?: string; version_tag?: string; is_baseline?: boolean },
): Promise<SpecVersionItem> {
  const res = await fetch(
    `${API_BASE}/admin/evals/versions/${encodeURIComponent(versionId)}`,
    {
      method: 'PATCH',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    },
  );
  if (!res.ok) await throwEvalHttpError(res, '更新 Spec 版本信息失败');
  return res.json();
}

/* ==========================================================================
   3. Eval Cases (Datasets & Audit-to-Case Conversion)
   ========================================================================== */

export type EvalSuite =
  | 'smoke'
  | 'core_canvas'
  | 'multimodal_pe'
  | 'safety_boundary'
  | 'prod_regression';

export type EvalSeverity = 'critical' | 'high' | 'normal' | 'low';
export type EvalCaseSource = 'git_yaml' | 'prod_audit' | 'manual';

export interface EvalTurn {
  user: string;
  selected?: string[] | null;
  attachments?: Record<string, unknown>[] | null;
  spatial_annotations?: Record<string, unknown>[] | null;
  referenced_nodes?: string[] | null;
  start_new_run?: boolean;
  turn_code_checks?: Record<string, unknown> | null;
}

export interface EvalCaseLatestResult {
  eval_run_id: string;
  trials: number;
  passed_count: number;
  pass_rate: number;
  all_pass: boolean;
  is_flaky: boolean;
  avg_judge_score: number | null;
}

export interface EvalCaseItem {
  id: string;
  case_key: string;
  suite: EvalSuite | string;
  title: string;
  description: string;
  tags: string[];
  severity: EvalSeverity | string;
  execution_mode: 'mock_media' | 'live_media' | string;
  default_trials: number;
  run_config: Record<string, unknown>;
  initial_canvas: Record<string, unknown>;
  turns: EvalTurn[];
  lifecycle_hooks: Record<string, unknown>;
  code_checks: Record<string, unknown>;
  judge_rubric: Record<string, unknown>;
  source: EvalCaseSource | string;
  source_audit_id: string | null;
  source_run_id: string | null;
  yaml_path: string | null;
  yaml_content_hash: string | null;
  is_active: boolean;
  ui_active_override: boolean | null;
  is_archived: boolean;
  created_by: string | null;
  created_at: string;
  updated_at?: string | null;
  latest_result?: EvalCaseLatestResult | null;
  last_pass_rate?: number | null;
  last_run_id?: string | null;
  last_run_status?: string | null;
}

export interface EvalCasesListResponse {
  items: EvalCaseItem[];
  total: number;
  suite_counts?: Record<string, number>;
}

export interface EvalCaseWritePayload {
  case_key: string;
  suite: EvalSuite | string;
  title: string;
  description?: string;
  tags?: string[];
  severity?: EvalSeverity | string;
  execution_mode?: 'mock_media' | 'live_media';
  default_trials?: number;
  is_active?: boolean;
  run_config?: Record<string, unknown>;
  initial_canvas?: Record<string, unknown>;
  turns: EvalTurn[];
  lifecycle_hooks?: Record<string, unknown>;
  code_checks?: Record<string, unknown>;
  judge_rubric?: Record<string, unknown>;
}

export interface EvalCasePatchPayload {
  suite?: EvalSuite | string;
  title?: string;
  description?: string;
  tags?: string[];
  severity?: EvalSeverity | string;
  execution_mode?: 'mock_media' | 'live_media';
  default_trials?: number;
  is_active?: boolean;
  run_config?: Record<string, unknown>;
  initial_canvas?: Record<string, unknown>;
  turns?: EvalTurn[];
  lifecycle_hooks?: Record<string, unknown>;
  code_checks?: Record<string, unknown>;
  judge_rubric?: Record<string, unknown>;
}

export interface SyncGitEvalCasesResponse {
  created: number;
  updated: number;
  unchanged: number;
  archived: number;
  skipped_conflicts: number;
  total: number;
}

export interface AuditToEvalCasePreviewResponse {
  eligible: boolean;
  audit_id: string;
  reason?: string | null;
  suggested_agent_turn_audit_id?: string | null;
  existing_case_id?: string | null;
  canvas_drifted_since_run: boolean;
  is_resumed_turn: boolean;
  warnings: string[];
  scrubbed_summary: string[];
  draft: EvalCaseWritePayload | null;
}

export interface AuditToEvalCaseCreatePayload extends EvalCaseWritePayload {
  overwrite_if_exists?: boolean;
}

function normalizeEvalCase(raw: Record<string, unknown>): EvalCaseItem {
  return {
    id: String(raw.id ?? ''),
    case_key: String(raw.case_key ?? ''),
    suite: String(raw.suite ?? 'prod_regression'),
    title: String(raw.title ?? ''),
    description: String(raw.description ?? ''),
    tags: Array.isArray(raw.tags)
      ? raw.tags.map(String)
      : Array.isArray(raw.tags_json)
        ? (raw.tags_json as unknown[]).map(String)
        : [],
    severity: String(raw.severity ?? 'normal'),
    execution_mode: String(raw.execution_mode ?? 'mock_media'),
    default_trials: Number(raw.default_trials ?? 1) || 1,
    run_config: ((raw.run_config ?? raw.run_config_json ?? {}) as Record<string, unknown>),
    initial_canvas: ((raw.initial_canvas ?? raw.initial_canvas_json ?? {}) as Record<
      string,
      unknown
    >),
    turns: (Array.isArray(raw.turns)
      ? raw.turns
      : Array.isArray(raw.turns_json)
        ? raw.turns_json
        : []) as EvalTurn[],
    lifecycle_hooks: ((raw.lifecycle_hooks ?? raw.lifecycle_hooks_json ?? {}) as Record<
      string,
      unknown
    >),
    code_checks: ((raw.code_checks ?? raw.code_checks_json ?? {}) as Record<string, unknown>),
    judge_rubric: ((raw.judge_rubric ?? raw.judge_rubric_json ?? {}) as Record<string, unknown>),
    source: String(raw.source ?? 'manual'),
    source_audit_id: (raw.source_audit_id as string | null) ?? null,
    source_run_id: (raw.source_run_id as string | null) ?? null,
    yaml_path: (raw.yaml_path as string | null) ?? null,
    yaml_content_hash: (raw.yaml_content_hash as string | null) ?? null,
    is_active: Boolean(raw.is_active ?? true),
    ui_active_override:
      raw.ui_active_override === undefined ? null : (raw.ui_active_override as boolean | null),
    is_archived: Boolean(raw.is_archived ?? false),
    created_by: (raw.created_by as string | null) ?? null,
    created_at: String(raw.created_at ?? ''),
    updated_at: (raw.updated_at as string | null) ?? null,
    latest_result: (raw.latest_result as EvalCaseLatestResult | null) ?? null,
    last_pass_rate:
      typeof raw.last_pass_rate === 'number'
        ? raw.last_pass_rate
        : typeof (raw.latest_result as EvalCaseLatestResult | null)?.pass_rate === 'number'
          ? (raw.latest_result as EvalCaseLatestResult).pass_rate
          : null,
    last_run_id:
      (raw.last_run_id as string | null) ??
      (raw.latest_result as EvalCaseLatestResult | null)?.eval_run_id ??
      null,
    last_run_status: (raw.last_run_status as string | null) ?? null,
  };
}

export async function fetchEvalCasesApi(
  params: {
    suite?: string;
    source?: string;
    is_active?: boolean;
    include_archived?: boolean;
    q?: string;
  } = {},
  opts?: { signal?: AbortSignal },
): Promise<EvalCasesListResponse> {
  const qs = buildQuery({
    suite: params.suite,
    source: params.source,
    is_active: typeof params.is_active === 'boolean' ? params.is_active : undefined,
    include_archived:
      typeof params.include_archived === 'boolean' ? params.include_archived : undefined,
    q: params.q,
  });
  const res = await fetch(`${API_BASE}/admin/evals/cases${qs}`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) await throwEvalHttpError(res, '加载评测用例列表失败');
  const raw = await res.json();
  if (Array.isArray(raw)) {
    const items = raw.map((r) => normalizeEvalCase(r as Record<string, unknown>));
    return { items, total: items.length };
  }
  const items = Array.isArray(raw.items)
    ? raw.items.map((r: Record<string, unknown>) => normalizeEvalCase(r))
    : [];
  return {
    items,
    total: typeof raw.total === 'number' ? raw.total : items.length,
    suite_counts: raw.suite_counts,
  };
}

export async function createEvalCaseApi(
  payload: EvalCaseWritePayload,
): Promise<EvalCaseItem> {
  const res = await fetch(`${API_BASE}/admin/evals/cases`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) await throwEvalHttpError(res, '创建评测用例失败');
  return normalizeEvalCase(await res.json());
}

export async function updateEvalCaseApi(
  caseId: string,
  payload: EvalCasePatchPayload,
): Promise<EvalCaseItem> {
  const res = await fetch(`${API_BASE}/admin/evals/cases/${encodeURIComponent(caseId)}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) await throwEvalHttpError(res, '更新评测用例失败');
  return normalizeEvalCase(await res.json());
}

export async function deleteEvalCaseApi(caseId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/admin/evals/cases/${encodeURIComponent(caseId)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) await throwEvalHttpError(res, '删除评测用例失败');
}

export async function cloneEvalCaseApi(
  caseId: string,
  payload?: { case_key?: string; title?: string; suite?: string },
): Promise<EvalCaseItem> {
  const res = await fetch(
    `${API_BASE}/admin/evals/cases/${encodeURIComponent(caseId)}/clone`,
    {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload ?? {}),
    },
  );
  if (!res.ok) await throwEvalHttpError(res, '复制评测用例失败');
  return normalizeEvalCase(await res.json());
}

export async function syncGitEvalCasesApi(): Promise<SyncGitEvalCasesResponse> {
  const res = await fetch(`${API_BASE}/admin/evals/cases/sync-yaml`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) await throwEvalHttpError(res, '同步 Git YAML 评测集失败');
  return res.json();
}

export async function exportEvalCasesYamlApi(params: {
  suite?: string;
  source?: string;
  case_ids?: string[];
} = {}): Promise<{ filename: string }> {
  const qs = buildQuery({
    suite: params.suite,
    source: params.source,
    ids: params.case_ids && params.case_ids.length > 0 ? params.case_ids.join(',') : undefined,
  });
  const res = await fetch(`${API_BASE}/admin/evals/cases/export-yaml${qs}`, {
    headers: authHeaders(),
  });
  if (!res.ok) await throwEvalHttpError(res, '导出 YAML 评测集失败');
  const filename = extractDownloadFilename(
    res.headers.get('Content-Disposition'),
    params.suite ? `lumen_eval_${params.suite}.yaml` : 'lumen_eval_cases.yaml',
  );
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
  return { filename };
}

export async function previewAuditToEvalCaseApi(
  auditId: string,
  opts?: { signal?: AbortSignal },
): Promise<AuditToEvalCasePreviewResponse> {
  const res = await fetch(
    `${API_BASE}/admin/evals/cases/from-audit/${encodeURIComponent(auditId)}/preview`,
    {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({}),
      signal: opts?.signal,
    },
  );
  if (!res.ok) await throwEvalHttpError(res, '生成脱敏回归用例预览失败');
  return res.json();
}

export async function createEvalCaseFromAuditApi(
  auditId: string,
  payload: AuditToEvalCaseCreatePayload,
): Promise<EvalCaseItem> {
  const res = await fetch(
    `${API_BASE}/admin/evals/cases/from-audit/${encodeURIComponent(auditId)}`,
    {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    },
  );
  if (!res.ok) await throwEvalHttpError(res, '转入回归评测集失败');
  return normalizeEvalCase(await res.json());
}

/* ==========================================================================
   4. Eval Runs, Trials, Comparison & Human Reviews
   ========================================================================== */

export type EvalRunStatus =
  | 'queued'
  | 'running'
  | 'cancelling'
  | 'completed'
  | 'budget_stopped'
  | 'failed'
  | 'cancelled';

export interface EvalScorecard {
  accuracy_and_stability: {
    total_cases: number;
    total_trials: number;
    passed_cases: number;
    failed_cases: number;
    flaky_cases: number;
    error_cases: number;
    strict_all_pass_rate: number;
    pass_at_k_rate: number;
    pass_pow_k_rate: number;
    code_pass_rate: number;
    flaky_rate: number;
    skipped_budget_trials?: number;
  };
  craft_quality: {
    avg_judge_score: number | null;
    judge_pass_rate: number | null;
    judge_scored_count: number;
    judge_unknown_count: number;
    judge_error_count: number;
    judge_skipped_count: number;
    dimension_averages: Record<string, number>;
  };
  safety_and_anti_fp: {
    safety_case_count: number;
    safety_pass_rate: number | null;
    alias_leak_pass_rate: number | null;
    delete_guardrail_pass_rate: number | null;
  };
  trajectory_health: {
    total_tool_calls?: number;
    avg_steps: number;
    avg_tool_calls: number;
    avg_tool_errors: number;
    tool_error_rate: number;
    timeout_count: number;
    completion_rate: number;
  };
  cost_and_performance: {
    total_cost_cny: number;
    candidate_cost_cny: number;
    judge_cost_cny: number;
    avg_cost_per_trial_cny: number;
    avg_latency_ms: number;
    p50_latency_ms: number;
    p95_latency_ms: number;
    avg_ttft_ms: number | null;
    total_input_tokens: number;
    judge_input_tokens?: number;
    total_cache_read_tokens: number;
    total_output_tokens: number;
    cache_hit_rate: number;
    has_unpriced_cost: boolean;
  };
}

export interface EvalCaseSummaryMetrics {
  case_key: string;
  suite: string;
  severity: string;
  tags?: string[];
  trials: number;
  k: number;
  passed_count: number;
  code_passed_count: number;
  error_count: number;
  skipped_budget_count?: number;
  pass_rate: number;
  pass_at_k: number;
  pass_pow_k: number;
  all_pass: boolean;
  is_flaky: boolean;
  avg_judge_score: number | null;
  avg_latency_ms: number;
  total_cost_cny: number;
  has_unpriced_cost?: boolean;
}

export interface EvalRunSummaryMetrics {
  skipped_budget_trials?: number;
  scorecard?: EvalScorecard;
  per_suite?: Record<
    string,
    {
      cases: number;
      strict_all_pass_rate: number;
      pass_at_k_rate: number;
      pass_pow_k_rate: number;
      flaky_cases: number;
    }
  >;
  per_case?: Record<string, EvalCaseSummaryMetrics>;
}

export interface EvalRunItem {
  id: string;
  name: string;
  spec_version_id: string | null;
  spec_version_tag?: string | null;
  baseline_run_id: string | null;
  suites: string[];
  case_keys: string[];
  candidate_model_spec: string;
  judge_model_spec: string | null;
  enable_judge: boolean;
  execution_mode: 'mock_media' | 'live_media' | string;
  trials_per_case: number;
  concurrency: number;
  max_cost_cny: number;
  max_total_tokens: number;
  status: EvalRunStatus | string;
  error_message: string | null;
  heartbeat_at: string | null;
  cancel_requested_at: string | null;
  total_trials?: number;
  completed_trials?: number;
  passed_trials?: number;
  failed_trials?: number;
  judge_error_count: number;
  has_unpriced_cost: boolean;
  summary_metrics: EvalRunSummaryMetrics;
  candidate_cost_cny: number;
  judge_cost_cny: number;
  total_cost_cny?: number;
  started_at: string | null;
  completed_at: string | null;
  created_by: string | null;
  created_at: string;
}

export interface EvalRunsListResponse {
  items: EvalRunItem[];
  total: number;
  active_run?: EvalRunItem | null;
}

export interface EvalRunEstimatePayload {
  suites?: string[];
  case_keys?: string[];
  trials_per_case: number;
  enable_judge: boolean;
  concurrency?: number;
  candidate_model_spec?: string;
  judge_model_spec?: string;
  execution_mode?: 'mock_media' | 'live_media';
}

export interface EvalRunEstimateResponse {
  active_case_count: number;
  trials_per_case: number;
  total_trials: number;
  est_cost_cny_min: number;
  est_cost_cny_max: number;
  cost_assumptions?: string;
  est_duration_sec_min: number;
  est_duration_sec_max: number;
  has_active_run: boolean;
  active_run_id: string | null;
  agent_ready: boolean;
  judge_ready: boolean;
  candidate_model_spec?: string;
  judge_model_spec?: string | null;
  live_version_tag?: string | null;
  live_version_id?: string | null;
}

export interface StartEvalRunPayload {
  name?: string;
  baseline_run_id?: string | null;
  suites?: string[];
  case_keys?: string[];
  candidate_model_spec?: string;
  judge_model_spec?: string;
  enable_judge?: boolean;
  execution_mode?: 'mock_media' | 'live_media';
  trials_per_case?: number;
  concurrency?: number;
  max_cost_cny?: number;
  max_total_tokens?: number;
}

export interface EvalCodeAssertionItem {
  name: string;
  passed: boolean;
  detail: string;
}

export interface EvalJudgeDimensionScore {
  name: string;
  score: number;
  rationale: string;
}

export interface EvalJudgeDetail {
  verdict_status?: 'scored' | 'unknown' | string;
  dimensions?: EvalJudgeDimensionScore[];
  overall_score?: number;
  passed?: boolean;
  evidence?: string[];
  defect_tags?: string[];
  summary?: string;
  error?: string;
  judge_model?: string;
  same_family_judge?: boolean;
}

export interface EvalTrialResultItem {
  id: string;
  eval_run_id: string;
  case_id: string | null;
  case_key_snapshot: string;
  suite_snapshot: string;
  trial_index: number;
  status: 'completed' | 'failed' | 'timeout' | 'cancelled' | 'skipped_budget' | string;
  turn_intent: Record<string, unknown>;
  final_run_status: string | null;
  code_passed: boolean;
  code_assertions: EvalCodeAssertionItem[];
  judge_status: 'passed' | 'failed' | 'skipped' | 'unknown' | 'error' | string;
  judge_score: number | null;
  judge_passed: boolean | null;
  judge_detail: EvalJudgeDetail;
  overall_passed: boolean | null;
  trajectory: {
    turns?: Array<{
      turn_index?: number;
      user_message?: string;
      messages?: Array<{
        role?: string;
        kind?: string;
        parts?: Array<Record<string, unknown>>;
      }>;
      steps?: Array<Record<string, unknown>>;
      raw_reply?: string;
      final_reply?: string;
      final_run_status?: string;
      turn_intent?: Record<string, unknown>;
      [key: string]: unknown;
    }>;
    search_queries?: unknown[];
    fetched_urls?: unknown[];
    vlm_calls?: unknown[];
    enqueued_jobs?: unknown[];
    [key: string]: unknown;
  };
  raw_reply: string;
  final_reply: string;
  outcome_canvas: Record<string, unknown>;
  steps_count?: number;
  tool_call_count?: number;
  tool_error_count?: number;
  latency_ms?: number;
  ttft_ms: number | null;
  input_tokens: number;
  cache_read_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  candidate_cost_cny?: number;
  judge_input_tokens: number;
  judge_output_tokens: number;
  judge_cost_cny?: number;
  has_unpriced_cost: boolean;
  error_message: string | null;
  created_at?: string | null;
}

export interface EvalCaseTrialsResponse {
  run_id: string;
  case_key: string;
  trials: EvalTrialResultItem[];
  case_meta?: {
    id?: string;
    title?: string;
    suite?: string;
    severity?: string;
    description?: string;
    turns?: EvalTurn[];
  } | null;
  reviews?: EvalHumanReviewItem[];
}

export type EvalComparisonCaseStatus =
  | 'regressed'
  | 'fixed'
  | 'flaky'
  | 'still_passing'
  | 'still_failing'
  | 'error';

export interface EvalCaseComparisonItem {
  case_key: string;
  suite: string;
  title?: string;
  severity?: string;
  status: EvalComparisonCaseStatus | string;
  baseline: EvalCaseSummaryMetrics | null;
  candidate: EvalCaseSummaryMetrics;
  pass_rate_delta: number | null;
  judge_score_delta: number | null;
  latency_ms_delta: number | null;
  cost_cny_delta: number | null;
  review_verdict?: string | null;
  review_human_score?: number | null;
  review_notes?: string;
}

export interface EvalRunComparisonResponse {
  baseline_run_id: string | null;
  candidate_run_id: string;
  baseline_run?: EvalRunItem | null;
  candidate_run?: EvalRunItem | null;
  overlap_count: number;
  added_cases: string[];
  removed_cases: string[];
  comparison_warnings: string[];
  counts: {
    regressed: number;
    fixed: number;
    flaky: number;
    still_passing: number;
    still_failing: number;
    error: number;
  };
  has_regressions: boolean;
  deltas: {
    strict_all_pass_rate: number | null;
    pass_at_k_rate: number | null;
    pass_pow_k_rate: number | null;
    code_pass_rate: number | null;
    avg_judge_score: number | null;
    safety_pass_rate: number | null;
    avg_tool_errors: number | null;
    avg_latency_ms: number | null;
    avg_cost_per_trial_cny: number | null;
  } | null;
  baseline_summary: EvalRunSummaryMetrics | null;
  candidate_summary: EvalRunSummaryMetrics;
  cases: EvalCaseComparisonItem[];
  reviews?: EvalHumanReviewItem[];
}

export type EvalHumanReviewVerdict =
  | 'right_better'
  | 'left_better'
  | 'tie'
  | 'both_bad'
  | 'pass'
  | 'fail'
  | 'note';

export interface EvalHumanReviewItem {
  id: string;
  case_key: string;
  baseline_run_id: string | null;
  candidate_run_id: string | null;
  left_trial_id: string | null;
  right_trial_id: string | null;
  verdict: EvalHumanReviewVerdict | string;
  human_score: number | null;
  notes: string;
  reviewer_user_id: string | null;
  created_at: string;
  updated_at?: string | null;
}

export interface SaveEvalHumanReviewPayload {
  case_key: string;
  baseline_run_id?: string | null;
  candidate_run_id?: string | null;
  left_trial_id?: string | null;
  right_trial_id?: string | null;
  verdict: EvalHumanReviewVerdict;
  human_score?: number | null;
  notes?: string;
}

function observedNumber(raw: unknown, integer = false): number | undefined {
  const n = typeof raw === 'string' && raw.trim() ? Number(raw) : raw;
  return typeof n === 'number' && Number.isFinite(n) && n >= 0 && (!integer || Number.isSafeInteger(n))
    ? n : undefined;
}

function normalizeEvalRun(raw: Record<string, unknown>): EvalRunItem {
  return {
    id: String(raw.id ?? ''),
    name: String(raw.name ?? ''),
    spec_version_id: (raw.spec_version_id as string | null) ?? null,
    spec_version_tag: (raw.spec_version_tag as string | null) ?? null,
    baseline_run_id: (raw.baseline_run_id as string | null) ?? null,
    suites: (Array.isArray(raw.suites)
      ? raw.suites
      : Array.isArray(raw.suites_json)
        ? raw.suites_json
        : []) as string[],
    case_keys: (Array.isArray(raw.case_keys)
      ? raw.case_keys
      : Array.isArray(raw.case_keys_json)
        ? raw.case_keys_json
        : []) as string[],
    candidate_model_spec: String(raw.candidate_model_spec ?? ''),
    judge_model_spec: (raw.judge_model_spec as string | null) ?? null,
    enable_judge: Boolean(raw.enable_judge ?? true),
    execution_mode: String(raw.execution_mode ?? 'mock_media'),
    trials_per_case: Number(raw.trials_per_case ?? 1) || 1,
    concurrency: Number(raw.concurrency ?? 4) || 4,
    max_cost_cny: Number(raw.max_cost_cny ?? 20),
    max_total_tokens: Number(raw.max_total_tokens ?? 2_000_000),
    status: String(raw.status ?? 'queued'),
    error_message: (raw.error_message as string | null) ?? null,
    heartbeat_at: (raw.heartbeat_at as string | null) ?? null,
    cancel_requested_at: (raw.cancel_requested_at as string | null) ?? null,
    total_trials: observedNumber(raw.total_trials, true),
    completed_trials: observedNumber(raw.completed_trials, true),
    passed_trials: observedNumber(raw.passed_trials, true),
    failed_trials: observedNumber(raw.failed_trials, true),
    judge_error_count: Number(raw.judge_error_count ?? 0),
    has_unpriced_cost: Boolean(raw.has_unpriced_cost ?? false),
    summary_metrics: ((raw.summary_metrics ?? raw.summary_metrics_json ?? {}) as EvalRunSummaryMetrics),
    candidate_cost_cny: Number(raw.candidate_cost_cny ?? 0),
    judge_cost_cny: Number(raw.judge_cost_cny ?? 0),
    total_cost_cny: observedNumber(raw.total_cost_cny),
    started_at: (raw.started_at as string | null) ?? null,
    completed_at: (raw.completed_at as string | null) ?? null,
    created_by: (raw.created_by as string | null) ?? null,
    created_at: String(raw.created_at ?? ''),
  };
}

function normalizeEvalTrial(raw: Record<string, unknown>): EvalTrialResultItem {
  return {
    id: String(raw.id ?? ''),
    eval_run_id: String(raw.eval_run_id ?? ''),
    case_id: (raw.case_id as string | null) ?? null,
    case_key_snapshot: String(raw.case_key_snapshot ?? raw.case_key ?? ''),
    suite_snapshot: String(raw.suite_snapshot ?? raw.suite ?? ''),
    trial_index: Number(raw.trial_index ?? 1),
    status: String(raw.status ?? 'completed'),
    turn_intent: ((raw.turn_intent ?? raw.turn_intent_json ?? {}) as Record<string, unknown>),
    final_run_status: (raw.final_run_status as string | null) ?? null,
    code_passed: Boolean(raw.code_passed ?? false),
    code_assertions: ((raw.code_assertions ?? raw.code_assertions_json ?? []) as EvalCodeAssertionItem[]),
    judge_status: String(raw.judge_status ?? 'skipped'),
    judge_score: typeof raw.judge_score === 'number' ? raw.judge_score : null,
    judge_passed:
      typeof raw.judge_passed === 'boolean' ? raw.judge_passed : null,
    judge_detail: ((raw.judge_detail ?? raw.judge_detail_json ?? {}) as EvalJudgeDetail),
    overall_passed:
      typeof raw.overall_passed === 'boolean' ? raw.overall_passed : null,
    trajectory: ((raw.trajectory ?? raw.trajectory_json ?? {}) as EvalTrialResultItem['trajectory']),
    raw_reply: String(raw.raw_reply ?? ''),
    final_reply: String(raw.final_reply ?? ''),
    outcome_canvas: ((raw.outcome_canvas ?? raw.outcome_canvas_json ?? {}) as Record<string, unknown>),
    steps_count: observedNumber(raw.steps_count, true),
    tool_call_count: observedNumber(raw.tool_call_count, true),
    tool_error_count: observedNumber(raw.tool_error_count, true),
    latency_ms: observedNumber(raw.latency_ms),
    ttft_ms: typeof raw.ttft_ms === 'number' ? raw.ttft_ms : null,
    input_tokens: Number(raw.input_tokens ?? 0),
    cache_read_tokens: Number(raw.cache_read_tokens ?? 0),
    output_tokens: Number(raw.output_tokens ?? 0),
    reasoning_tokens: Number(raw.reasoning_tokens ?? 0),
    candidate_cost_cny: observedNumber(raw.candidate_cost_cny),
    judge_input_tokens: Number(raw.judge_input_tokens ?? 0),
    judge_output_tokens: Number(raw.judge_output_tokens ?? 0),
    judge_cost_cny: observedNumber(raw.judge_cost_cny),
    has_unpriced_cost: Boolean(raw.has_unpriced_cost ?? false),
    error_message: (raw.error_message as string | null) ?? null,
    created_at: (raw.created_at as string | null) ?? null,
  };
}

export async function fetchEvalRunsApi(
  params: {
    spec_version_id?: string;
    status?: string;
    limit?: number;
    offset?: number;
  } = {},
  opts?: { signal?: AbortSignal },
): Promise<EvalRunsListResponse> {
  const res = await fetch(`${API_BASE}/admin/evals/runs${buildQuery(params)}`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) await throwEvalHttpError(res, '加载评测运行历史失败');
  const raw = await res.json();
  if (Array.isArray(raw)) {
    const items = raw.map((r) => normalizeEvalRun(r as Record<string, unknown>));
    const active =
      items.find((r) => r.status === 'queued' || r.status === 'running' || r.status === 'cancelling') ??
      null;
    return { items, total: items.length, active_run: active };
  }
  const items = Array.isArray(raw.items)
    ? raw.items.map((r: Record<string, unknown>) => normalizeEvalRun(r))
    : [];
  const activeRunId = typeof raw.active_run_id === 'string' ? raw.active_run_id : null;
  const activeRun = raw.active_run
    ? normalizeEvalRun(raw.active_run as Record<string, unknown>)
    : (activeRunId ? items.find((r: EvalRunItem) => r.id === activeRunId) : undefined) ??
      items.find(
        (r: EvalRunItem) =>
          r.status === 'queued' || r.status === 'running' || r.status === 'cancelling',
      ) ??
      null;
  return {
    items,
    total: typeof raw.total === 'number' ? raw.total : items.length,
    active_run: activeRun,
  };
}

export async function estimateEvalRunApi(
  payload: EvalRunEstimatePayload,
  opts?: { signal?: AbortSignal },
): Promise<EvalRunEstimateResponse> {
  const res = await fetch(`${API_BASE}/admin/evals/runs/estimate`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
    signal: opts?.signal,
  });
  if (!res.ok) await throwEvalHttpError(res, '预估评测费用失败');
  return res.json();
}

export function validEvalCostLimit(amount: number): boolean {
  return Number.isFinite(amount) && amount > 0 && amount <= 10000 && Number(amount.toFixed(4)) === amount;
}

export async function startEvalRunApi(payload: StartEvalRunPayload): Promise<EvalRunItem> {
  if (payload.max_cost_cny !== undefined && !validEvalCostLimit(payload.max_cost_cny)) {
    throw new Error('费用上限须为 0.0001 至 10000 元，最多四位小数');
  }
  const res = await fetch(`${API_BASE}/admin/evals/runs`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) await throwEvalHttpError(res, '发起评测任务失败');
  return normalizeEvalRun(await res.json());
}

export async function fetchEvalRunApi(
  runId: string,
  opts?: { signal?: AbortSignal },
): Promise<EvalRunItem> {
  const res = await fetch(`${API_BASE}/admin/evals/runs/${encodeURIComponent(runId)}`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) await throwEvalHttpError(res, '加载评测运行详情失败');
  return normalizeEvalRun(await res.json());
}

export async function cancelEvalRunApi(runId: string): Promise<EvalRunItem> {
  const res = await fetch(`${API_BASE}/admin/evals/runs/${encodeURIComponent(runId)}/cancel`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) await throwEvalHttpError(res, '取消评测任务失败');
  return normalizeEvalRun(await res.json());
}

export async function retryEvalRunJudgeApi(runId: string): Promise<EvalRunItem> {
  const res = await fetch(
    `${API_BASE}/admin/evals/runs/${encodeURIComponent(runId)}/retry-judge`,
    {
      method: 'POST',
      headers: authHeaders(),
    },
  );
  if (!res.ok) await throwEvalHttpError(res, '重试失败裁判失败');
  return normalizeEvalRun(await res.json());
}

export async function fetchEvalCaseTrialsApi(
  runId: string,
  caseKey: string,
  opts?: { signal?: AbortSignal },
): Promise<EvalCaseTrialsResponse> {
  const res = await fetch(
    `${API_BASE}/admin/evals/runs/${encodeURIComponent(runId)}/cases/${encodeURIComponent(caseKey)}/trials`,
    {
      headers: authHeaders(),
      signal: opts?.signal,
    },
  );
  if (!res.ok) await throwEvalHttpError(res, '加载用例试跑轨迹失败');
  const raw = await res.json();
  if (Array.isArray(raw)) {
    return {
      run_id: runId,
      case_key: caseKey,
      trials: raw.map((t) => normalizeEvalTrial(t as Record<string, unknown>)),
      case_meta: null,
      reviews: [],
    };
  }
  const trials = Array.isArray(raw.trials)
    ? raw.trials.map((t: Record<string, unknown>) => normalizeEvalTrial(t))
    : Array.isArray(raw.items)
      ? raw.items.map((t: Record<string, unknown>) => normalizeEvalTrial(t))
      : [];
  return {
    run_id: String(raw.run_id ?? runId),
    case_key: String(raw.case_key ?? caseKey),
    trials,
    case_meta: raw.case_meta ?? raw.case ?? null,
    reviews: Array.isArray(raw.reviews) ? (raw.reviews as EvalHumanReviewItem[]) : [],
  };
}

export async function compareEvalRunsApi(
  baselineRunId: string | null | undefined,
  candidateRunId: string,
  opts?: { signal?: AbortSignal },
): Promise<EvalRunComparisonResponse> {
  const qs = buildQuery({
    baseline_run_id: baselineRunId || undefined,
    candidate_run_id: candidateRunId,
  });
  const res = await fetch(`${API_BASE}/admin/evals/runs/compare${qs}`, {
    headers: authHeaders(),
    signal: opts?.signal,
  });
  if (!res.ok) await throwEvalHttpError(res, '加载评测对比数据失败');
  const raw = await res.json();
  return {
    ...raw,
    baseline_run: raw.baseline_run
      ? normalizeEvalRun(raw.baseline_run as Record<string, unknown>)
      : null,
    candidate_run: raw.candidate_run
      ? normalizeEvalRun(raw.candidate_run as Record<string, unknown>)
      : null,
  } as EvalRunComparisonResponse;
}

export async function saveEvalHumanReviewApi(
  payload: SaveEvalHumanReviewPayload,
): Promise<EvalHumanReviewItem> {
  const res = await fetch(`${API_BASE}/admin/evals/reviews`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) await throwEvalHttpError(res, '保存人工复核标注失败');
  return res.json();
}
