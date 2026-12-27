import { API_BASE, authHeaders, parseErrorMessage } from './client';

export type VoiceCloneProvider = 'dashscope' | 'volcengine';
export type VoiceCloneStatus = 'enrolling' | 'ready' | 'failed' | 'deleting' | 'delete_pending' | 'deleted';

export interface VoiceCloneRecord {
  id: string;
  user_id?: string;
  provider: VoiceCloneProvider | string;
  target_model: string;
  /** Canonical `provider:target_model` spec returned by backend `_serialize_voice_clone`. */
  model_spec?: string;
  vendor_voice_id: string;
  name: string;
  source_audio_sha256?: string | null;
  source_asset_id?: string | null;
  source_audio_url?: string | null;
  source_duration_sec?: number | null;
  status: VoiceCloneStatus | string;
  train_count?: number;
  max_train_count?: number | null;
  meta?: Record<string, unknown> | null;
  created_at?: string | null;
  updated_at?: string | null;
  cache_hit?: boolean;
}

export interface ListVoiceClonesParams {
  provider?: string;
  targetModel?: string;
  includeEnrolling?: boolean;
  includeCleanup?: boolean;
}

export interface EnrollVoiceClonePayload {
  audio_node_id?: string | null;
  source_audio_url?: string | null;
  target_model: string;
  name?: string;
  start_sec?: number | null;
  end_sec?: number | null;
  speaker_id?: string | null;
  confirm_overwrite?: boolean;
}

export interface DeleteVoiceCloneResponse {
  ok?: boolean;
  id: string;
  status: string;
  vendor_deleted?: boolean;
  warning?: string | null;
  vendor_error?: string | null;
}

export interface VoiceCloneOverwriteInfo {
  message: string;
  speaker_id: string;
  train_count: number;
  max_train_count: number;
  remaining_train_count: number;
  existing_name: string;
}

export class VoiceCloneOverwriteConfirmError extends Error {
  readonly info: VoiceCloneOverwriteInfo;
  constructor(info: VoiceCloneOverwriteInfo) {
    super(info.message);
    this.name = 'VoiceCloneOverwriteConfirmError';
    this.info = info;
  }
}

function extractVoiceCloneList(raw: unknown): VoiceCloneRecord[] {
  if (Array.isArray(raw)) {
    return raw as VoiceCloneRecord[];
  }
  if (raw && typeof raw === 'object') {
    const rec = raw as Record<string, unknown>;
    if (Array.isArray(rec.items)) return rec.items as VoiceCloneRecord[];
    if (Array.isArray(rec.voice_clones)) return rec.voice_clones as VoiceCloneRecord[];
    if (Array.isArray(rec.data)) return rec.data as VoiceCloneRecord[];
  }
  return [];
}

function extractVoiceCloneItem(raw: unknown): VoiceCloneRecord {
  if (raw && typeof raw === 'object') {
    const rec = raw as Record<string, unknown>;
    if (rec.voice_clone && typeof rec.voice_clone === 'object') {
      return {
        ...(rec.voice_clone as VoiceCloneRecord),
        ...(typeof rec.cache_hit === 'boolean' ? { cache_hit: rec.cache_hit } : {}),
      };
    }
    if (rec.item && typeof rec.item === 'object') {
      return {
        ...(rec.item as VoiceCloneRecord),
        ...(typeof rec.cache_hit === 'boolean' ? { cache_hit: rec.cache_hit } : {}),
      };
    }
  }
  return raw as VoiceCloneRecord;
}

async function parseVoiceCloneError(res: Response, fallback: string): Promise<string> {
  if (res.status === 409) {
    try {
      const data = await res.clone().json();
      const detail = data?.detail;
      if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
        return detail.message;
      }
    } catch {
      // Fall through to standard parser
    }
  }
  return parseErrorMessage(res, fallback);
}

export async function listVoiceClonesApi(
  params?: ListVoiceClonesParams,
): Promise<VoiceCloneRecord[]> {
  const qs = new URLSearchParams();
  if (params?.provider) qs.set('provider', params.provider);
  if (params?.targetModel) qs.set('target_model', params.targetModel);
  if (params?.includeCleanup) qs.set('include_cleanup', 'true');
  if (params?.includeEnrolling !== undefined) {
    qs.set('include_enrolling', params.includeEnrolling ? 'true' : 'false');
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  const res = await fetch(`${API_BASE}/voice-clones${suffix}`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载复刻音色列表失败'));
  const raw = await res.json();
  return extractVoiceCloneList(raw);
}

export async function enrollVoiceCloneApi(
  payload: EnrollVoiceClonePayload,
  signal?: AbortSignal,
): Promise<VoiceCloneRecord> {
  const res = await fetch(`${API_BASE}/voice-clones/enroll`, {
    signal,
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    if (res.status === 409) {
      let parsed: Record<string, unknown> | null = null;
      try {
        parsed = (await res.clone().json()) as Record<string, unknown>;
      } catch {
        parsed = null;
      }
      const detail =
        parsed && typeof parsed.detail === 'object' && parsed.detail !== null
          ? (parsed.detail as Record<string, unknown>)
          : null;
      if (detail && detail.code === 'overwrite_confirmation_required') {
        const maxCount = Number(detail.max_train_count ?? 10);
        const trainCount = Number(detail.train_count ?? 0);
        const remainingCount =
          detail.remaining_train_count !== undefined
            ? Number(detail.remaining_train_count)
            : Math.max(0, maxCount - trainCount);
        throw new VoiceCloneOverwriteConfirmError({
          message:
            typeof detail.message === 'string' && detail.message.trim()
              ? detail.message
              : '该火山 ICL 2.0 槽位已绑定其他音色，覆写将消耗 1 次训练额度，请确认后再继续',
          speaker_id: String(detail.speaker_id ?? ''),
          train_count: Number.isFinite(trainCount) ? trainCount : 0,
          max_train_count: Number.isFinite(maxCount) ? maxCount : 10,
          remaining_train_count: Number.isFinite(remainingCount) ? remainingCount : 0,
          existing_name: String(detail.existing_name ?? ''),
        });
      }
    }
    throw new Error(await parseVoiceCloneError(res, '声音复刻注册失败'));
  }
  const raw = await res.json();
  return extractVoiceCloneItem(raw);
}

export async function deleteVoiceCloneApi(id: string): Promise<DeleteVoiceCloneResponse> {
  const res = await fetch(`${API_BASE}/voice-clones/${encodeURIComponent(id)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除复刻音色失败'));
  return res.json();
}
