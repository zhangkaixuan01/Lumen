import { mediaDownloadName, readNodeDocument } from '@/lib/mediaFileRules';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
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
        signal?: AbortSignal;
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
    signal: typeof opts === 'string' ? undefined : opts?.signal,
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '加载素材库失败'));
  return res.json();
}

export async function fetchAssetFoldersApi(
  spaceType: SpaceType = 'personal',
  teamId?: string | null,
  signal?: AbortSignal,
): Promise<string[]> {
  const qs = new URLSearchParams({ space_type: spaceType });
  if (teamId) qs.set('team_id', teamId);
  const res = await fetch(`${API_BASE}/assets/folders?${qs.toString()}`, {
    signal,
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

export interface UploadedAssetResponse {
  text?: string;
  id: string;
  media_type?: string;
  title?: string;
  url: string;
  thumbnail_url: string;
  mime_type?: string | null;
  width?: number | null;
  height?: number | null;
  duration?: number | null;
  resolution?: string | null;
  fps?: number | null;
  has_audio?: boolean | null;
}

export interface UploadedNodeOutputInput {
  text?: string;
  id?: string | null;
  asset_id?: string | null;
  url: string;
  thumbnail_url?: string | null;
  mime_type?: string | null;
  media_type?: string | null;
  title?: string | null;
  width?: number | null;
  height?: number | null;
  duration?: number | null;
  resolution?: string | null;
  fps?: number | null;
  has_audio?: boolean | null;
}

export interface UploadedNodeOutputPatch {
  text?: string;
  source: 'upload';
  is_uploaded: true;
  asset_id?: string;
  url: string;
  thumbnail_url: string;
  mime_type?: string;
  width?: number;
  height?: number;
  duration?: number;
  resolution?: string;
  fps?: number;
  has_audio?: boolean;
  ratio?: string;
  active_version: number;
  versions: Array<{
    source: 'upload';
    is_uploaded: true;
    asset_id?: string;
    text?: string;
    width?: number;
    height?: number;
    fps?: number;
    has_audio?: boolean;
    ratio?: string;
    version: number;
    prompt: string;
    created_at: string;
    url: string;
    thumbnail_url: string;
    mime_type?: string;
    duration?: number;
    resolution?: string;
  }>;
}

function deriveUploadedResolutionLabel(
  width?: number | null,
  height?: number | null,
): string | undefined {
  if (!width || !height || !Number.isFinite(width) || !Number.isFinite(height)) return undefined;
  const shortSide = Math.min(width, height);
  if (shortSide <= 0) return undefined;
  if (shortSide >= 2100) return '4K';
  if (shortSide >= 1000) return '1080p';
  if (shortSide >= 680) return '720p';
  if (shortSide >= 460) return '480p';
  return `${Math.round(shortSide)}p`;
}

function deriveUploadedStandardRatio(
  width?: number | null,
  height?: number | null,
): string | undefined {
  if (!width || !height || !Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
    return undefined;
  }
  const r = width / height;
  const presets: [string, number][] = [
    ['16:9', 16 / 9],
    ['9:16', 9 / 16],
    ['1:1', 1],
    ['4:3', 4 / 3],
    ['3:4', 3 / 4],
    ['21:9', 21 / 9],
  ];
  let best = presets[0][0];
  let bestDiff = Infinity;
  for (const [label, val] of presets) {
    const diff = Math.abs(r - val) / val;
    if (diff < bestDiff) {
      bestDiff = diff;
      best = label;
    }
  }
  return bestDiff <= 0.12 ? best : `${Math.round(width)}:${Math.round(height)}`;
}

/**
 * Normalize an uploaded asset response into a media node `output` patch
 * preserving real probed metadata and marking `source: 'upload'` / `is_uploaded: true`.
 */
export function buildUploadedNodeOutput(
  asset: UploadedNodeOutputInput,
  opts?: {
    file?: File | null;
    mimeType?: string;
    prompt?: string;
  },
): UploadedNodeOutputPatch {
  const assetId = (asset.id || asset.asset_id || '').trim() || undefined;
  const url = asset.url;
  const thumbnailUrl = asset.thumbnail_url || asset.url;
  const mimeType = (asset.mime_type || opts?.mimeType || opts?.file?.type || '').trim() || undefined;
  const width =
    typeof asset.width === 'number' && Number.isFinite(asset.width) && asset.width > 0
      ? Math.round(asset.width)
      : undefined;
  const height =
    typeof asset.height === 'number' && Number.isFinite(asset.height) && asset.height > 0
      ? Math.round(asset.height)
      : undefined;
  const duration =
    typeof asset.duration === 'number' && Number.isFinite(asset.duration) && asset.duration > 0
      ? Math.round(asset.duration * 1000) / 1000
      : undefined;
  const isVideo = asset.media_type === 'video' || Boolean(mimeType?.startsWith('video/'));
  const resolution =
    (typeof asset.resolution === 'string' && asset.resolution.trim()
      ? asset.resolution.trim()
      : undefined) ?? (isVideo ? deriveUploadedResolutionLabel(width, height) : undefined);
  const fps =
    typeof asset.fps === 'number' && Number.isFinite(asset.fps) && asset.fps > 0
      ? Math.round(asset.fps * 100) / 100
      : undefined;
  const ratio = deriveUploadedStandardRatio(width, height);
  const prompt =
    opts?.prompt ??
    (opts?.file?.name
      ? `本地上传: ${opts.file.name}`
      : asset.title
        ? `本地上传: ${asset.title}`
        : '本地上传');
  const createdAt = new Date().toISOString();

  const media = {
    source: 'upload' as const,
    is_uploaded: true as const,
    ...(typeof asset.text === 'string' && (asset.media_type === 'text' || mimeType?.startsWith('text/') || mimeType === 'application/json')
      ? { text: asset.text } : {}),
    ...(assetId ? { asset_id: assetId } : {}),
    url,
    thumbnail_url: thumbnailUrl,
    ...(mimeType ? { mime_type: mimeType } : {}),
    ...(width !== undefined ? { width } : {}),
    ...(height !== undefined ? { height } : {}),
    ...(duration !== undefined ? { duration } : {}),
    ...(resolution ? { resolution } : {}),
    ...(fps !== undefined ? { fps } : {}),
    ...(typeof asset.has_audio === 'boolean' ? { has_audio: asset.has_audio } : {}),
    ...(ratio ? { ratio } : {}),
  };
  return {
    ...media,
    active_version: 1,
    versions: [{ ...media, version: 1, prompt, created_at: createdAt }],
  };
}

function triggerBlobDownload(blob: Blob, filename: string): void {
  const objUrl = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = objUrl;
  a.download = mediaDownloadName(filename, blob.type);
  a.style.display = 'none';
  document.body.appendChild(a);
  a.click();
  a.remove();
  // Defer revoking object URL so Safari/Firefox can finish initiating the download
  window.setTimeout(() => {
    URL.revokeObjectURL(objUrl);
  }, 60_000);
}

/**
 * Download a media file as an attachment without ever navigating the browser tab away.
 * 1) For blob:/data: URLs, triggers a direct anchor download.
 * 2) Attempts direct CORS fetch -> Blob download.
 * 3) On CORS / cross-origin failure, falls back to authenticated `/api/v1/assets/download-proxy`.
 */
export async function downloadMediaFile(
  url: string,
  filename: string,
  opts?: { assetId?: string; canvasId?: string; nodeId?: string; nodeReceipt?: string },
): Promise<void> {
  const cleanUrl = (url || '').trim();
  if (!cleanUrl) {
    throw new Error('缺少可下载的文件地址');
  }
  const safeName = (filename || '').trim() || `lumen_download_${Date.now()}`;

  if (opts?.nodeReceipt && opts.nodeId) {
    const qs = new URLSearchParams({ node_id: opts.nodeId, node_receipt: opts.nodeReceipt, filename: safeName });
    const response = await fetch(`${API_BASE}/assets/download-proxy?${qs}`, { headers: authHeaders() });
    if (!response.ok) throw new Error(await parseErrorMessage(response, '下载文件失败'));
    triggerBlobDownload(await response.blob(), safeName);
    return;
  }

  if (cleanUrl.startsWith('blob:') || cleanUrl.startsWith('data:')) {
    const a = document.createElement('a');
    a.href = cleanUrl;
    a.download = safeName;
    a.style.display = 'none';
    document.body.appendChild(a);
    a.click();
    a.remove();
    return;
  }

  let sameOrigin = false;
  if (cleanUrl.startsWith('/') && !cleanUrl.startsWith('//')) {
    sameOrigin = true;
  } else if (typeof window !== 'undefined') {
    try {
      sameOrigin = new URL(cleanUrl, window.location.href).origin === window.location.origin;
    } catch {
      sameOrigin = false;
    }
  }

  try {
    const directRes = sameOrigin
      ? await fetch(cleanUrl, { headers: authHeaders() })
      : await fetch(cleanUrl, { mode: 'cors', credentials: 'omit' });
    if (directRes.ok) {
      const blob = await directRes.blob();
      triggerBlobDownload(blob, safeName);
      return;
    }
  } catch {
    // Fall through to authenticated same-origin download proxy
  }

  const qs = new URLSearchParams({ url: cleanUrl, filename: safeName });
  if (opts?.assetId) {
    qs.set('asset_id', opts.assetId);
  }
  const effCanvasId = (opts?.canvasId || getCanvasStoreState()?.activeCanvasId || '').trim();
  if (effCanvasId) {
    qs.set('canvas_id', effCanvasId);
  }
  if (opts?.nodeId) {
    qs.set('node_id', opts.nodeId);
  }
  const proxyRes = await fetch(`${API_BASE}/assets/download-proxy?${qs.toString()}`, {
    headers: authHeaders(),
  });
  if (!proxyRes.ok) {
    throw new Error(await parseErrorMessage(proxyRes, '下载文件失败'));
  }
  const blob = await proxyRes.blob();
  triggerBlobDownload(blob, safeName);
}

export async function uploadAssetFile(
  file: File,
  opts?: {
    /** A personal home import can be resumed after an interrupted upload. */
    importId?: string;
    current?: () => boolean;
    /** Only set when importing the file into a concrete canvas node. */
    nodeModality?: 'audio' | 'video' | 'image' | 'text';
    operation?: '裁剪' | '宫格切分' | '重打光' | '画笔标注' | '调整尺寸' | '视频抓帧';
    spaceType?: SpaceType;
    folder?: string | null;
    teamId?: string | null;
    ephemeral?: boolean;
    canvasId?: string | null;
    onProgress?: (pct: number) => void;
    signal?: AbortSignal;
  },
): Promise<UploadedAssetResponse> {
  // Canvas imports also need an editable snapshot. Keep plain asset uploads
  // and assistant attachments independent of the node's text representation.
  const assertCurrent = () => {
    if (opts?.current && !opts.current()) throw new DOMException('Import interrupted', 'AbortError');
  };
  const text = opts?.nodeModality === 'text' ? await readNodeDocument(file) : undefined;
  const result = async (res: Response): Promise<UploadedAssetResponse> => {
    const asset: UploadedAssetResponse = await res.json();
    if (opts?.nodeModality && asset.media_type && asset.media_type !== opts.nodeModality) {
      throw new Error('文件实际类型与所选节点不匹配，请核对文件格式');
    }
    return text === undefined ? asset : { ...asset, media_type: 'text', text };
  };
  if (file.size > DIRECT_UPLOAD_MIN_BYTES) {
    assertCurrent();
    const presignRes = await fetch(`${API_BASE}/assets/upload-presign`, {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        filename: file.name || 'upload.bin',
        content_type: file.type || '',
        file_size: file.size,
        space_type: opts?.spaceType ?? 'personal',
        operation: opts?.operation,
        ephemeral: Boolean(opts?.ephemeral),
        canvas_id: opts?.canvasId || undefined,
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
      const attemptDirectPut = () => {
        assertCurrent();
        return putFileDirectWithProgress(
          presign.upload_url,
          presign.method || 'PUT',
          presign.headers || {},
          file,
          opts?.onProgress,
          opts?.signal,
        );
      };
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
      assertCurrent();
      const completeRes = await fetch(`${API_BASE}/assets/upload-complete`, {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ upload_token: presign.upload_token, import_id: opts?.importId }),
        signal: opts?.signal,
      });
      if (!completeRes.ok) {
        throw new Error(await parseErrorMessage(completeRes, '确认文件上传失败'));
      }
      opts?.onProgress?.(100);
      return result(completeRes);
    }
  }

  const form = new FormData();
  form.append('file', file);
  if (opts?.importId) form.append('import_id', opts.importId);
  if (opts?.spaceType) form.append('space_type', opts.spaceType);
  if (opts?.folder) form.append('folder', opts.folder);
  if (opts?.teamId) form.append('team_id', opts.teamId);
  if (opts?.operation) form.append('operation', opts.operation);
  if (opts?.ephemeral) form.append('ephemeral', 'true');
  if (opts?.canvasId) form.append('canvas_id', opts.canvasId);
  assertCurrent();
  const res = await fetch(`${API_BASE}/assets/upload`, {
    method: 'POST',
    headers: authHeaders(),
    body: form,
    signal: opts?.signal,
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '上传文件失败'));
  opts?.onProgress?.(100);
  return result(res);
}

export const uploadAssetApi = uploadAssetFile;

export async function importReceipt(item: string): Promise<UploadedAssetResponse | null> {
  const res = await fetch(`${API_BASE}/assets/import-receipts/${encodeURIComponent(item)}`, {
    headers: authHeaders(), cache: 'no-store',
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res, '无法核对素材回执'));
  return res.json();
}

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
  node_receipts?: Record<string, string>;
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
      node_receipts: payload.node_receipts,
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
