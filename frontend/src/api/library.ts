import type { AssetItem, SpaceType, WorkflowTemplateItem } from '@/types/canvas';
import { API_BASE, authHeaders, parseErrorMessage } from './client';

export async function fetchAssetsApi(
  opts?:
    | string
    | {
        mediaType?: string;
        spaceType?: SpaceType;
        teamId?: string | null;
        folder?: string | null;
        canvasId?: string | null;
        savedOnly?: boolean;
        q?: string;
      },
): Promise<AssetItem[]> {
  const qs = new URLSearchParams();
  if (typeof opts === 'string') {
    if (opts) qs.set('media_type', opts);
  } else if (opts) {
    if (opts.mediaType) qs.set('media_type', opts.mediaType);
    if (opts.spaceType) qs.set('space_type', opts.spaceType);
    if (opts.teamId) qs.set('team_id', opts.teamId);
    if (opts.folder) qs.set('folder', opts.folder);
    if (opts.canvasId) qs.set('canvas_id', opts.canvasId);
    if (opts.savedOnly) qs.set('saved_only', 'true');
    if (opts.q) qs.set('q', opts.q);
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  const res = await fetch(`${API_BASE}/assets${suffix}`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载素材库失败'));
  return res.json();
}

export async function fetchAssetFoldersApi(
  spaceType: SpaceType = 'personal',
  teamId?: string | null,
): Promise<string[]> {
  const qs = new URLSearchParams({ space_type: spaceType });
  if (teamId) qs.set('team_id', teamId);
  const res = await fetch(`${API_BASE}/assets/folders?${qs.toString()}`, {
    headers: authHeaders(),
  });
  if (!res.ok) {
    if (res.status === 401 || res.status === 403) {
      await parseErrorMessage(res, '加载素材目录失败');
    }
    return [];
  }
  return res.json();
}

export async function createAssetFolderApi(
  name: string,
  spaceType: SpaceType = 'personal',
  teamId?: string | null,
): Promise<string[]> {
  const res = await fetch(`${API_BASE}/assets/folders`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      name,
      space_type: spaceType,
      ...(teamId ? { team_id: teamId } : {}),
    }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '新建素材文件夹失败'));
  return res.json();
}

export async function deleteAssetFolderApi(
  name: string,
  spaceType: SpaceType = 'personal',
  teamId?: string | null,
): Promise<string[]> {
  const qs = new URLSearchParams({ name, space_type: spaceType });
  if (teamId) qs.set('team_id', teamId);
  const res = await fetch(`${API_BASE}/assets/folders?${qs.toString()}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除素材目录失败'));
  return res.json();
}

const DIRECT_UPLOAD_MIN_BYTES = 5 * 1024 * 1024; // 5 MB: small files use single-RTT proxy; larger files direct-PUT to TOS

const _FORBIDDEN_XHR_HEADERS = new Set(['host', 'content-length', 'origin', 'referer']);

type UploadPresignResponse =
  | { mode: 'proxy' }
  | {
      mode: 'direct';
      upload_url: string;
      method?: string;
      headers?: Record<string, string>;
      expires_seconds?: number;
      upload_token: string;
    };

const DIRECT_UPLOAD_STALL_TIMEOUT_MS = 60_000;

interface DirectUploadError extends Error {
  retryable?: boolean;
  aborted?: boolean;
}

function makeDirectUploadError(
  message: string,
  opts?: { retryable?: boolean; aborted?: boolean },
): DirectUploadError {
  const err = new Error(message) as DirectUploadError;
  if (opts?.retryable) err.retryable = true;
  if (opts?.aborted) err.aborted = true;
  return err;
}

function putFileDirectWithProgress(
  uploadUrl: string,
  method: string,
  headers: Record<string, string>,
  file: File,
  onProgress?: (pct: number) => void,
  signal?: AbortSignal,
): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    if (signal?.aborted) {
      reject(makeDirectUploadError('文件上传已取消', { aborted: true }));
      return;
    }

    const xhr = new XMLHttpRequest();
    let settled = false;
    let stallTimer: number | null = null;
    let stalledOut = false;

    const clearStallTimer = () => {
      if (stallTimer !== null && typeof window !== 'undefined') {
        window.clearTimeout(stallTimer);
        stallTimer = null;
      }
    };

    const cleanup = () => {
      clearStallTimer();
      if (signal) {
        signal.removeEventListener('abort', onExternalAbort);
      }
    };

    const finishResolve = () => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve();
    };

    const finishReject = (err: DirectUploadError) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(err);
    };

    const armStallTimer = () => {
      clearStallTimer();
      if (typeof window === 'undefined' || settled) return;
      stallTimer = window.setTimeout(() => {
        stallTimer = null;
        if (settled) return;
        stalledOut = true;
        xhr.abort();
      }, DIRECT_UPLOAD_STALL_TIMEOUT_MS);
    };

    const onExternalAbort = () => {
      if (settled) return;
      stalledOut = false;
      xhr.abort();
    };

    if (signal) {
      signal.addEventListener('abort', onExternalAbort, { once: true });
    }

    xhr.open(method || 'PUT', uploadUrl, true);
    xhr.timeout = 0;

    for (const [k, v] of Object.entries(headers)) {
      if (!_FORBIDDEN_XHR_HEADERS.has(k.toLowerCase())) {
        xhr.setRequestHeader(k, v);
      }
    }

    if (xhr.upload) {
      xhr.upload.onprogress = (ev: ProgressEvent<EventTarget>) => {
        armStallTimer();
        if (onProgress && ev.lengthComputable && ev.total > 0) {
          onProgress(Math.min(99, Math.round((ev.loaded / ev.total) * 100)));
        }
      };
    }

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        finishResolve();
      } else if (xhr.status === 403) {
        finishReject(
          makeDirectUploadError('直传对象存储被拒绝，请重试或检查存储桶跨域(CORS)配置'),
        );
      } else {
        const retryable =
          xhr.status >= 500 || xhr.status === 408 || xhr.status === 429 || xhr.status === 0;
        finishReject(
          makeDirectUploadError(`直传对象存储失败 (${xhr.status})`, { retryable }),
        );
      }
    };
    xhr.onerror = () => {
      finishReject(
        makeDirectUploadError(
          '直传对象存储网络异常，请检查网络连接或存储桶跨域(CORS)配置',
          { retryable: true },
        ),
      );
    };
    xhr.onabort = () => {
      if (stalledOut) {
        finishReject(
          makeDirectUploadError('直传对象存储进度长时间无响应，请重试', {
            retryable: true,
          }),
        );
      } else {
        finishReject(makeDirectUploadError('文件上传已取消', { aborted: true }));
      }
    };

    armStallTimer();
    xhr.send(file);
  });
}

function waitWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(makeDirectUploadError('文件上传已取消', { aborted: true }));
  }
  return new Promise<void>((resolve, reject) => {
    const onAbort = () => {
      window.clearTimeout(timer);
      reject(makeDirectUploadError('文件上传已取消', { aborted: true }));
    };
    const timer = window.setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

export async function uploadAssetFile(
  file: File,
  opts?: {
    spaceType?: SpaceType;
    folder?: string | null;
    teamId?: string | null;
    onProgress?: (pct: number) => void;
    signal?: AbortSignal;
  },
): Promise<{
  id: string;
  media_type?: string;
  title?: string;
  url: string;
  thumbnail_url: string;
}> {
  if (file.size > DIRECT_UPLOAD_MIN_BYTES) {
    const presignRes = await fetch(`${API_BASE}/assets/upload-presign`, {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        filename: file.name || 'upload.bin',
        content_type: file.type || '',
        file_size: file.size,
        space_type: opts?.spaceType ?? 'personal',
        ...(opts?.teamId ? { team_id: opts.teamId } : {}),
        ...(opts?.folder ? { folder: opts.folder } : {}),
      }),
      signal: opts?.signal,
    });
    if (!presignRes.ok) {
      throw new Error(await parseErrorMessage(presignRes, '申请文件直传签名失败'));
    }
    const presign: UploadPresignResponse = await presignRes.json();
    if (presign.mode === 'direct' && presign.upload_url && presign.upload_token) {
      const attemptDirectPut = () =>
        putFileDirectWithProgress(
          presign.upload_url,
          presign.method || 'PUT',
          presign.headers || {},
          file,
          opts?.onProgress,
          opts?.signal,
        );
      try {
        await attemptDirectPut();
      } catch (err) {
        const uploadErr = err as DirectUploadError;
        if (uploadErr?.retryable && !uploadErr?.aborted && !opts?.signal?.aborted) {
          await waitWithSignal(1000, opts?.signal);
          await attemptDirectPut();
        } else {
          throw err;
        }
      }
      const completeRes = await fetch(`${API_BASE}/assets/upload-complete`, {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ upload_token: presign.upload_token }),
        signal: opts?.signal,
      });
      if (!completeRes.ok) {
        throw new Error(await parseErrorMessage(completeRes, '确认文件上传失败'));
      }
      opts?.onProgress?.(100);
      return completeRes.json();
    }
  }

  const form = new FormData();
  form.append('file', file);
  if (opts?.spaceType) form.append('space_type', opts.spaceType);
  if (opts?.folder) form.append('folder', opts.folder);
  if (opts?.teamId) form.append('team_id', opts.teamId);
  const res = await fetch(`${API_BASE}/assets/upload`, {
    method: 'POST',
    headers: authHeaders(),
    body: form,
    signal: opts?.signal,
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '上传文件失败'));
  opts?.onProgress?.(100);
  return res.json();
}

export const uploadAssetApi = uploadAssetFile;

export async function saveNodeToAssetsApi(
  nodeId: string,
  opts?: { spaceType?: SpaceType; folder?: string | null; teamId?: string | null },
): Promise<AssetItem> {
  const res = await fetch(`${API_BASE}/assets/from-node/${nodeId}`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      space_type: opts?.spaceType ?? 'personal',
      folder: opts?.folder ?? null,
      ...(opts?.teamId ? { team_id: opts.teamId } : {}),
    }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '保存到素材库失败'));
  return res.json();
}

export async function updateAssetApi(
  assetId: string,
  patch: {
    title?: string;
    folder?: string | null;
    space_type?: SpaceType;
    teamId?: string | null;
    team_id?: string | null;
  },
): Promise<AssetItem> {
  const { teamId, team_id, ...rest } = patch;
  const resolvedTeamId = teamId !== undefined ? teamId : team_id;
  const body: Record<string, unknown> = {
    ...rest,
    ...(resolvedTeamId !== undefined ? { team_id: resolvedTeamId } : {}),
  };
  const res = await fetch(`${API_BASE}/assets/${assetId}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '更新素材失败'));
  return res.json();
}

export async function duplicateAssetApi(assetId: string): Promise<AssetItem> {
  const res = await fetch(`${API_BASE}/assets/${assetId}/duplicate`, {
    method: 'POST',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '创建素材副本失败'));
  return res.json();
}

export async function deleteAssetApi(
  assetId: string,
  scope: 'library' | 'history' = 'library',
): Promise<void> {
  const suffix = scope === 'history' ? '?scope=history' : '';
  const res = await fetch(`${API_BASE}/assets/${assetId}${suffix}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除素材失败'));
}

export async function batchDeleteAssetsApi(
  assetIds: string[],
  scope: 'library' | 'history' = 'library',
): Promise<{ deleted_count: number; skipped_count: number }> {
  const res = await fetch(`${API_BASE}/assets/batch-delete`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ asset_ids: assetIds, scope }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '批量删除失败'));
  return res.json();
}

export async function downloadBatchZipApi(payload: {
  node_ids?: string[];
  asset_ids?: string[];
  items?: { url?: string; filename: string; text?: string }[];
  zipFilename?: string;
}): Promise<void> {
  const res = await fetch(`${API_BASE}/assets/batch-zip`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      node_ids: payload.node_ids ?? [],
      asset_ids: payload.asset_ids ?? [],
      items: payload.items ?? [],
    }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '打包下载失败'));
  const blob = await res.blob();
  const objUrl = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = objUrl;
  a.download = payload.zipFilename || `lumen_batch_${Date.now()}.zip`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  // Defer revoking object URL so Safari/Firefox can finish initiating the ZIP download
  window.setTimeout(() => {
    URL.revokeObjectURL(objUrl);
  }, 60_000);
}

export async function fetchTemplatesApi(
  scope: 'public' | 'mine' | 'team' | 'all' = 'all',
  teamId?: string | null,
): Promise<WorkflowTemplateItem[]> {
  const qs = new URLSearchParams({ scope });
  if (teamId) {
    qs.set('team_id', teamId);
  }
  const res = await fetch(`${API_BASE}/library/templates?${qs.toString()}`, {
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载模板失败'));
  return res.json();
}

export async function createTemplateApi(payload: {
  name: string;
  description?: string;
  tags?: string[];
  space_type?: SpaceType;
  team_id?: string | null;
  cover_url?: string | null;
  graph_data: WorkflowTemplateItem['graph_data'];
}): Promise<WorkflowTemplateItem> {
  const res = await fetch(`${API_BASE}/library/templates`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '保存模板失败'));
  return res.json();
}

export async function updateTemplateApi(
  templateId: string,
  payload: { name?: string; description?: string; tags?: string[] },
): Promise<WorkflowTemplateItem> {
  const res = await fetch(`${API_BASE}/library/templates/${encodeURIComponent(templateId)}`, {
    method: 'PATCH',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '更新模板失败'));
  return res.json();
}

export async function deleteTemplateApi(templateId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/library/templates/${templateId}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '删除模板失败'));
}

export async function batchDeleteTemplatesApi(
  templateIds: string[],
): Promise<{ deleted_count: number; skipped_count: number }> {
  const res = await fetch(`${API_BASE}/library/templates/batch-delete`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ template_ids: templateIds }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '批量删除模板失败'));
  return res.json();
}
