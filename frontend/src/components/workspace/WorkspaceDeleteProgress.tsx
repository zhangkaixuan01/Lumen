import { useLayoutEffect, useRef, useState } from 'react';
import { Button, Dialog } from '@/components/ui';
import { batchCanvasesApi, deleteFolderApi } from '@/lib/api';
import { useCopy } from '@/lib/localeText';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { CanvasSummary, FolderItem } from '@/types/canvas';
import { type BatchDeleteProgress, runBatchDelete } from './batchDelete';

export function useWorkspaceDelete(options: {
  scope: string;
  folders: FolderItem[];
  foldersReady: boolean;
  cleanupDeletedFolder: (id: string) => void;
  resetSelection: () => void;
  canvases: CanvasSummary[];
  reload: () => Promise<CanvasSummary[] | undefined>;
  canManage: (item: FolderItem | CanvasSummary) => boolean;
}) {
  const { scope, folders, canvases, cleanupDeletedFolder, resetSelection, reload, canManage } = options;
  const copy = useCopy();
  const { locale, t } = useI18n();
  const en = locale === 'en';
  const tw = locale === 'zh-TW';
  const showToast = useRuntimeStore((s) => s.showToast);
  const active = useRef<AbortController | null>(null);
  const [progress, setProgress] = useState<BatchDeleteProgress | null>(null);
  const [running, setRunning] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [names, setNames] = useState<Map<string, string>>(new Map());

  const [selected, setSelected] = useState<Map<string, string>>(new Map());
  const [review, setReview] = useState<Map<string, boolean> | 'failed' | 'loading' | null>(null);
  const close = () => {
    active.current?.abort();
    active.current = null;
    setRunning(false);
    setProgress(null);
    setReview(null);
    setSelected(new Map());
    setNames(new Map());
  };

  useLayoutEffect(() => {
    close();
    setStopping(false);
    return () => {
      active.current?.abort();
      active.current = null;
    };
  }, [scope]);

  const recheck = async () => {
    if (active.current) return;
    const task = new AbortController();
    active.current = task;
    setReview('loading');
    try {
      const rows = await reload();
      if (active.current !== task) return;
      setReview(rows ? new Map(rows.filter(row => selected.has(row.id)).map(row => [row.id, canManage(row)])) : 'failed');
    } catch {
      if (active.current === task) setReview('failed');
    } finally {
      if (active.current === task) active.current = null;
    }
  };

  const handleBatchDelete = async (canvasIds: string[], folderIds: string[] = [], retry?: BatchDeleteProgress) => {
    if (active.current || (!folderIds.length && !canvasIds.length)) return;
    const task = new AbortController();
    active.current = task;
    const current = () => active.current === task;
    if (!retry) {
      setNames(new Map(folders.map((folder) => [folder.id, folder.name])));
      const titles = new Map(canvases.map(row => [row.id, row.title]));
      setSelected(new Map(canvasIds.map(id => [id, titles.get(id) || id])));
      setReview(null);
    }
    // Retrying explicit project failures must not discard an unrelated canvas receipt.
    const combine = (next: BatchDeleteProgress): BatchDeleteProgress => retry ? {
      ...retry,
      deleted: retry.deleted + next.deleted,
      failedFolders: next.failedFolders,
      finished: retry.finished - next.total + next.finished,
      skipped: retry.skipped + next.skipped,
    } : next;
    setRunning(true);
    setStopping(false);
    try {
      const result = combine(await runBatchDelete({ folderIds, canvasIds }, {
        signal: task.signal,
        deleteFolder: async (id) => {
          await deleteFolderApi(id);
          if (current()) cleanupDeletedFolder(id);
        },
        deleteCanvases: (ids) => batchCanvasesApi({ canvas_ids: ids, action: 'delete' }),
        onProgress: (value) => { if (current()) setProgress(combine(value)); },
      }));
      if (!current()) return;
      resetSelection();
      await reload();
      if (!current()) return;
      if (result.deleted === result.total) {
        close();
        showToast(folderIds.length === 0 ? t.workspace.toastBatchDeleted(result.deleted)
          : en ? 'Deleted ' + result.deleted + ' items'
            : (tw ? '已刪除 ' : '已删除 ') + result.deleted + (tw ? ' 項' : ' 项'), 'info');
      } else {
        setProgress(result);
      }
    } finally {
      if (current()) {
        active.current = null;
        setRunning(false);
      }
    }
  };

  const retryIds = progress?.failedFolders.map(item => item.id) ?? [];
  const canRetry = options.foldersReady && retryIds.length > 0 &&
    retryIds.every(id => folders.some(f => f.id === id && canManage(f)));
  const receipt = progress?.unconfirmedIds;
  const candidates = receipt ?? Array.from(selected.keys());
  const progressDialog = progress && (
    <Dialog
      open
      disableClose={running}
      onClose={close}
      zIndex={LAYERS.CONFIRM_DIALOG}
      title={en ? 'Delete selected items' : tw ? '批次刪除' : '批量删除'}
      footer={running ? (
        <Button
          disabled={stopping || progress.finished === progress.total}
          onClick={() => { setStopping(true); active.current?.abort(); }}
        >
          {en ? 'Stop queued deletions' : tw ? '取消未開始的刪除' : '取消未开始的删除'}
        </Button>
      ) : (
        <>
          <Button variant="ghost" onClick={close}>
            {en ? 'Close' : tw ? '關閉' : '关闭'}
          </Button>
          {(progress.failedCanvases > 0 || (retryIds.length > 0 && !canRetry)) && (
            <Button variant="secondary" loading={review === 'loading'} onClick={() => void recheck()}>
              {copy('重新核对', '重新核對', 'Recheck')}
            </Button>
          )}
          {canRetry && (
            <Button
              variant="danger"
              disabled={review === 'loading'}
              onClick={() => void handleBatchDelete([], retryIds, progress)}
            >
              {en ? 'Retry failed projects' : tw ? '重新刪除失敗的專案' : '重试删除失败的项目'}
            </Button>
          )}
        </>
      )}
    >
      <div role="status" className="space-y-2 text-[13px] text-fg-muted">
        <p>
          {en ? 'Deleted ' : tw ? '已刪除 ' : '已删除 '}
          {progress.deleted}/{progress.total}
          {progress.skipped > 0 && (en ? ' · Skipped ' : tw ? ' · 已略過 ' : ' · 已跳过 ') + progress.skipped}
        </p>
        {running && <progress className="w-full" value={progress.finished} max={progress.total} />}
        {review === 'failed' && <p className="text-danger">{copy('核对失败，请重试', '核對失敗，請重試', 'Could not recheck. Try again.')}</p>}
        {progress.failedCanvases > 0 && (
          <p className={progress.canvasError ? 'text-danger' : 'text-warn'}>
            {en ? 'Unconfirmed canvas deletions ' : tw ? '未確認刪除的畫布 ' : '未确认删除的画布 '}
            {progress.failedCanvases} {progress.canvasError}
          </p>
        )}
        {!running && progress.failedCanvases > 0 && (
          <>
            {!receipt && <p>{progress.canvasError
              ? copy('原选择', '原選擇', 'Original selection')
              : copy('仅收到汇总，以下为原选择', '僅收到彙總，以下為原選擇', 'No itemized receipt. Original selection below.')}</p>}
            <ul className="max-h-48 space-y-1 overflow-y-auto">
              {candidates.map(id => (
                <li key={id} className="flex items-start justify-between gap-3">
                  <span className="min-w-0 break-all text-fg">{selected.get(id) || id}</span>
                  {review instanceof Map && <span className="shrink-0">
                    {!review.has(id) ? copy('当前列表未找到', '目前清單未找到', 'Not in current list')
                      : review.get(id) ? copy('仍在列表', '仍在清單', 'Still listed')
                        : copy('无管理权限', '無管理權限', 'Cannot manage')}
                  </span>}
                </li>
              ))}
            </ul>
          </>
        )}
        {progress.failedFolders.length > 0 && (
          <ul className="max-h-52 overflow-y-auto text-danger">
            {progress.failedFolders.map(({ id, message }) => (
              <li key={id}>{names.get(id) || id} · {message || t.workspace.toastFolderDeleteFailed}</li>
            ))}
          </ul>
        )}
      </div>
    </Dialog>
  );
  return { handleBatchDelete, progressDialog };
}
