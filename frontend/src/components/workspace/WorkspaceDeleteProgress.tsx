import { useLayoutEffect, useRef, useState } from 'react';
import { Button, Dialog } from '@/components/ui';
import { batchCanvasesApi, deleteFolderApi } from '@/lib/api';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { FolderItem } from '@/types/canvas';
import { type BatchDeleteProgress, runBatchDelete } from './batchDelete';

export function useWorkspaceDelete(options: {
  scope: string;
  folders: FolderItem[];
  cleanupDeletedFolder: (id: string) => void;
  resetSelection: () => void;
  reload: () => Promise<void>;
}) {
  const { scope, folders, cleanupDeletedFolder, resetSelection, reload } = options;
  const { locale, t } = useI18n();
  const en = locale === 'en';
  const tw = locale === 'zh-TW';
  const showToast = useRuntimeStore((s) => s.showToast);
  const active = useRef<AbortController | null>(null);
  const [progress, setProgress] = useState<BatchDeleteProgress | null>(null);
  const [running, setRunning] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [names, setNames] = useState<Map<string, string>>(new Map());

  useLayoutEffect(() => {
    setProgress(null);
    setRunning(false);
    setStopping(false);
    return () => {
      active.current?.abort();
      active.current = null;
    };
  }, [scope]);

  const handleBatchDelete = async (canvasIds: string[], folderIds: string[] = []) => {
    if (active.current || (!folderIds.length && !canvasIds.length)) return;
    const task = new AbortController();
    active.current = task;
    const current = () => active.current === task;
    setNames(new Map(folders.map((folder) => [folder.id, folder.name])));
    setRunning(true);
    setStopping(false);
    try {
      const result = await runBatchDelete({ folderIds, canvasIds }, {
        signal: task.signal,
        deleteFolder: async (id) => {
          await deleteFolderApi(id);
          if (current()) cleanupDeletedFolder(id);
        },
        deleteCanvases: (ids) => batchCanvasesApi({ canvas_ids: ids, action: 'delete' }),
        onProgress: (value) => { if (current()) setProgress(value); },
      });
      if (!current()) return;
      resetSelection();
      await reload();
      if (!current()) return;
      if (result.deleted === result.total) {
        setProgress(null);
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

  const progressDialog = progress && (
    <Dialog
      open
      disableClose={running}
      onClose={() => setProgress(null)}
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
          <Button variant="ghost" onClick={() => setProgress(null)}>
            {en ? 'Close' : tw ? '關閉' : '关闭'}
          </Button>
          {progress.failedFolders.length > 0 && (
            <Button
              variant="danger"
              onClick={() => void handleBatchDelete([], progress.failedFolders.map((item) => item.id))}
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
        {progress.failedCanvases > 0 && (
          <p className="text-danger">
            {en ? 'Unconfirmed canvas deletions ' : tw ? '未確認刪除的畫布 ' : '未确认删除的画布 '}
            {progress.failedCanvases} {progress.canvasError}
          </p>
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
