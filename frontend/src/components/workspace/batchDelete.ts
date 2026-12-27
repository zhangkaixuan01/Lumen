export interface BatchDeletePlan {
  folderIds: string[];
  canvasIds: string[];
}

export interface BatchDeleteProgress {
  total: number;
  finished: number;
  deleted: number;
  skipped: number;
  failedFolders: { id: string; message: string }[];
  failedCanvases: number;
  canvasError?: string;
}

/** Stopping only cancels work that has not started. A sent DELETE may already be committed. */
export async function runBatchDelete(plan: BatchDeletePlan, options: {
  signal: AbortSignal;
  deleteFolder: (id: string) => Promise<void>;
  deleteCanvases: (ids: string[]) => Promise<{ affected: number }>;
  onProgress: (progress: BatchDeleteProgress) => void;
}) {
  const folders = [...new Set(plan.folderIds)];
  const canvases = [...new Set(plan.canvasIds)];
  let next = 0;
  const progress: BatchDeleteProgress = {
    total: folders.length + canvases.length,
    finished: 0, deleted: 0, skipped: 0, failedFolders: [], failedCanvases: 0,
  };
  const report = () => options.onProgress({ ...progress, failedFolders: [...progress.failedFolders] });
  report();
  const worker = async () => {
    while (!options.signal.aborted && next < folders.length) {
      const id = folders[next++];
      try {
        await options.deleteFolder(id);
        progress.deleted++;
      } catch (error) {
        progress.failedFolders.push({ id, message: error instanceof Error ? error.message : '' });
      }
      progress.finished++;
      report();
    }
  };
  await Promise.all(Array.from({ length: Math.min(4, folders.length) }, worker));
  if (!options.signal.aborted && canvases.length) {
    try {
      const { affected } = await options.deleteCanvases(canvases);
      progress.deleted += affected;
      progress.failedCanvases = canvases.length - affected;
    } catch (error) {
      progress.failedCanvases = canvases.length;
      if (error instanceof Error) progress.canvasError = error.message;
    }
    progress.finished += canvases.length;
    report();
  }
  progress.skipped = progress.total - progress.finished;
  return progress;
}
