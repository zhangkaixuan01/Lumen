import { makeLabels } from '@/lib/localeText';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { API_BASE, authHeaders, currentSessionToken, parseErrorMessage } from './client';

export type ProviderSettingKey =
  | 'deepseek_api_key'
  | 'volcengine_ark_api_key'
  | 'volcengine_speech_api_key'
  | 'volcengine_speech_app_id'
  | 'volcengine_speech_access_token'
  | 'volcengine_icl_speaker_id'
  | 'dashscope_api_key'
  | 'dashscope_endpoint'
  | 'minimax_api_key'
  | 'kling_api_key'
  | 'kling_access_key'
  | 'kling_secret_key';

export interface ProviderFieldState {
  unreadable?: boolean;
  value: string;
  configured: boolean;
}

export interface ProviderSettingsData {
  revision?: string;
  fields: Partial<Record<ProviderSettingKey, ProviderFieldState>>;
  deepseek_enabled: boolean;
  ark_enabled: boolean;
  speech_enabled: boolean;
  dashscope_enabled: boolean;
  dashscope_audio_enabled?: boolean;
  dashscope_key_enabled?: boolean;
  dashscope_workspace_enabled?: boolean;
  volcengine_icl_enabled?: boolean;
  volcengine_icl_train_enabled?: boolean;
  minimax_enabled?: boolean;
  kling_enabled?: boolean;
}

export interface MappedProviderRuntimeStatus {
  loaded: true;
  deepseekEnabled: boolean;
  arkEnabled: boolean;
  speechEnabled: boolean;
  dashscopeEnabled: boolean;
  dashscopeAudioEnabled: boolean;
  dashscopeKeyEnabled: boolean;
  dashscopeWorkspaceEnabled: boolean;
  volcengineIclEnabled: boolean;
  volcengineIclTrainEnabled: boolean;
  volcengineIclSpeakerId?: string;
  minimaxEnabled: boolean;
  klingEnabled: boolean;
}

export function mapProviderSettingsToRuntimeStatus(
  res: ProviderSettingsData,
): MappedProviderRuntimeStatus {
  const iclSpeaker = res.fields?.volcengine_icl_speaker_id?.value?.trim() || undefined;
  const speechAppConfigured = Boolean(res.fields?.volcengine_speech_app_id?.configured);
  const speechTokenConfigured = Boolean(res.fields?.volcengine_speech_access_token?.configured);
  return {
    loaded: true,
    deepseekEnabled: Boolean(res.deepseek_enabled),
    arkEnabled: Boolean(res.ark_enabled),
    speechEnabled: Boolean(res.speech_enabled),
    dashscopeEnabled: Boolean(res.dashscope_enabled),
    dashscopeAudioEnabled: Boolean(res.dashscope_audio_enabled ?? res.dashscope_enabled),
    dashscopeKeyEnabled: Boolean(
      res.dashscope_key_enabled ?? res.dashscope_audio_enabled ?? res.dashscope_enabled,
    ),
    dashscopeWorkspaceEnabled: Boolean(res.dashscope_workspace_enabled ?? res.dashscope_enabled),
    volcengineIclEnabled: res.volcengine_icl_enabled ?? Boolean(res.speech_enabled),
    volcengineIclTrainEnabled:
      res.volcengine_icl_train_enabled ??
      Boolean(speechAppConfigured && speechTokenConfigured),
    volcengineIclSpeakerId: iclSpeaker,
    minimaxEnabled: Boolean(res.minimax_enabled),
    klingEnabled: Boolean(res.kling_enabled),
  };
}

export function captureProviderSession() {
  const generation = getSessionGeneration();
  const token = currentSessionToken();
  return () => token !== undefined && token === currentSessionToken() && generation === getSessionGeneration();
}

const providerLabel = makeLabels({
  '模型配置无法读取，请联系管理员恢复原配置': ['模型設定無法讀取，請聯絡管理員復原原設定', 'Saved settings unreadable. Ask your administrator to restore them.'],
  '配置已变更，请重新打开设置后再保存': ['設定已變更，請重新開啟設定後再儲存', 'Settings changed. Reopen settings before saving.'],
});

async function settingsError(res: Response, fallback: string) {
  if (res.status === 409) {
    return new Error(res.headers.get('X-Lumen-Error-Code') === 'provider_settings_unreadable'
      ? providerLabel('模型配置无法读取，请联系管理员恢复原配置')
      : providerLabel('配置已变更，请重新打开设置后再保存'));
  }
  return new Error(await parseErrorMessage(res, fallback));
}

// An initial dashboard GET may complete after a PUT from the settings panel.
// Retain a confirmed result only for reads already in flight, never across logins.
const pendingProviderReads = new Set<{ current: () => boolean; saved?: ProviderSettingsData }>();

export async function fetchProviderSettingsApi(): Promise<ProviderSettingsData> {
  const read: { current: () => boolean; saved?: ProviderSettingsData } = { current: captureProviderSession() };
  pendingProviderReads.add(read);
  try {
    const res = await fetch(`${API_BASE}/settings/providers`, { headers: authHeaders() });
    if (!res.ok) throw await settingsError(res, '加载模型服务配置失败');
    const data: ProviderSettingsData = await res.json();
    if (!read.current()) throw new Error('登录状态已变更，请刷新后重试');
    return read.saved ?? data;
  } finally {
    pendingProviderReads.delete(read);
  }
}

export async function updateProviderSettingsApi(
  patch: Partial<Record<ProviderSettingKey, string>>,
  revision?: string,
  confirmed: ProviderSettingKey[] = [],
): Promise<ProviderSettingsData> {
  const current = captureProviderSession();
  const res = await fetch(`${API_BASE}/settings/providers`, {
    method: 'PUT',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ ...patch, expected_revision: revision, confirm_unreadable: confirmed.length ? confirmed : undefined }),
  });
  if (!res.ok) throw await settingsError(res, '保存模型服务配置失败');
  const saved: ProviderSettingsData = await res.json();
  if (!current()) throw new Error('登录状态已变更，请刷新后重试');
  for (const read of pendingProviderReads) {
    if (read.current()) read.saved = saved;
  }
  return saved;
}

export interface DeepSeekBalanceInfo {
  currency: string;
  total_balance: string;
  granted_balance: string;
  topped_up_balance: string;
}

export interface DeepSeekBalanceData {
  is_available: boolean;
  balance_infos: DeepSeekBalanceInfo[];
}

export async function fetchDeepSeekBalanceApi(draftApiKey?: string): Promise<DeepSeekBalanceData> {
  const trimmed = draftApiKey?.trim();
  const res = trimmed
    ? await fetch(`${API_BASE}/settings/providers/deepseek/balance`, {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ api_key: trimmed }),
      })
    : await fetch(`${API_BASE}/settings/providers/deepseek/balance`, {
        headers: authHeaders(),
      });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '查询 DeepSeek 账户余额失败'));
  return res.json();
}

export interface VolcengineModelStatusItem {
  model_id: string;
  label: string;
  category: 'llm' | 'image' | 'video' | 'audio';
  status: 'available' | 'not_activated' | 'not_found' | 'auth_error' | 'quota_error' | 'error';
  detail: string;
}

export interface VolcengineModelCheckResult {
  checked_at: string;
  open_management_url: string;
  models: VolcengineModelStatusItem[];
}

export async function checkVolcengineModelsApi(
  apiKey?: string,
  modelId?: string,
): Promise<VolcengineModelCheckResult> {
  const trimmed = apiKey?.trim();
  const res = await fetch(`${API_BASE}/settings/providers/volcengine/check-models`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ api_key: trimmed || undefined, model_id: modelId }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '检测火山模型开通状态失败'));
  return res.json();
}

export interface DashScopeCheckResult {
  ok: boolean;
  status: 'available' | 'auth_error' | 'invalid_endpoint' | 'unreachable' | 'error';
  detail: string;
  resolved_base_url: string;
  checked_at: string;
  console_url: string;
}

export async function checkDashScopeConnectionApi(opts?: {
  apiKey?: string;
  endpoint?: string;
}): Promise<DashScopeCheckResult> {
  const body: Record<string, string> = {};
  const k = opts?.apiKey?.trim();
  const ep = opts?.endpoint?.trim();
  if (k) body.api_key = k;
  if (ep) body.endpoint = ep;
  const res = await fetch(`${API_BASE}/settings/providers/dashscope/check`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '检测阿里云百炼连通状态失败'));
  return res.json();
}

export interface MinimaxCheckResult {
  ok: boolean;
  status: 'available' | 'auth_error' | 'quota_error' | 'unreachable' | 'error' | (string & {});
  detail: string;
  checked_at: string;
  console_url?: string;
  resolved_base_url?: string;
}

export async function checkMinimaxConnectionApi(opts?: {
  apiKey?: string;
}): Promise<MinimaxCheckResult> {
  const body: Record<string, string> = {};
  const k = opts?.apiKey?.trim();
  if (k) body.api_key = k;
  const res = await fetch(`${API_BASE}/settings/providers/minimax/check`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '检测 MiniMax 连通状态失败'));
  return res.json();
}

export interface KlingCheckResult {
  ok: boolean;
  status: 'available' | 'auth_error' | 'quota_error' | 'unreachable' | 'error' | (string & {});
  detail: string;
  checked_at: string;
  console_url?: string;
  auth_mode?: string;
  resolved_base_url?: string;
}

export async function checkKlingConnectionApi(opts?: {
  apiKey?: string;
  accessKey?: string;
  secretKey?: string;
}): Promise<KlingCheckResult> {
  const body: Record<string, string> = {};
  if (opts?.apiKey !== undefined) {
    body.api_key = opts.apiKey.trim();
  }
  const ak = opts?.accessKey?.trim();
  const sk = opts?.secretKey?.trim();
  if (ak) body.access_key = ak;
  if (sk) body.secret_key = sk;
  const res = await fetch(`${API_BASE}/settings/providers/kling/check`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '检测可灵 Kling 连通状态失败'));
  return res.json();
}
