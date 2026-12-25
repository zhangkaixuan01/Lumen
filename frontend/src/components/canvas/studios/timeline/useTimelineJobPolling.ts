import { useEffect } from 'react';
import {
  fetchTimelineRenderJobApi,
  isTerminalTimelineJobStatus,
  TimelineApiError,
  type TimelineRenderJob,
} from '@/api/timeline';
import { useRuntimeStore } from '@/store/useRuntimeStore';

export function useTimelineJobPolling(
  canvasId: string | null | undefined,
  jobId: string | null,
  status: TimelineRenderJob['status'] | undefined,
  kind: TimelineRenderJob['kind'],
) {
  useEffect(() => {
    if (!canvasId || !jobId || isTerminalTimelineJobStatus(status)) return;
    let disposed = false;
    let failures = 0;
    let timer: number;
    const poll = async () => {
      const { showToast, upsertTimelineRenderJob } = useRuntimeStore.getState();
      try {
        const fresh = await fetchTimelineRenderJobApi(canvasId, jobId);
        if (disposed) return;
        failures = 0;
        upsertTimelineRenderJob(fresh);
        if (isTerminalTimelineJobStatus(fresh.status)) return;
      } catch (error) {
        if (disposed) return;
        if (error instanceof TimelineApiError && [403, 404, 410].includes(error.status)) {
          upsertTimelineRenderJob({
            job_id: jobId,
            canvas_id: canvasId,
            kind,
            status: 'failed',
            progress: 0,
            stage: '任务不可用',
            result: null,
            error: '任务已过期或不可访问，请重新打开工程。',
          });
          return;
        }
        if (++failures === 3) showToast('无法查询渲染进度，连接恢复后将自动重试', 'warning');
      }
      timer = window.setTimeout(poll, Math.min(30000, 2500 * 2 ** failures));
    };
    timer = window.setTimeout(poll, 2500);
    return () => {
      disposed = true;
      window.clearTimeout(timer);
    };
  }, [canvasId, jobId, kind, status]);
}
