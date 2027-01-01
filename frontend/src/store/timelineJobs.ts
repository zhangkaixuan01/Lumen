import { isTerminalTimelineJobStatus, type TimelineRenderJob } from '@/api/timeline';

// Keep only submission metadata across navigation. Results, URLs and documents
// belong to the active canvas cache and never travel with a subscription.
export type TimelineSubscription = Pick<TimelineRenderJob,
  'job_id' | 'canvas_id' | 'kind' | 'quality' | 'save_mode' |
  'client_timeline_node_id' | 'client_revision_label'
> & { user_id: string; generation: number };

export function sameTimelineJob(a: TimelineSubscription | TimelineRenderJob, b: TimelineSubscription | TimelineRenderJob) {
  return a.job_id === b.job_id && a.canvas_id === b.canvas_id && a.kind === b.kind &&
    (!a.user_id || a.user_id === b.user_id) &&
    (!a.quality || a.quality === b.quality) && (!a.save_mode || a.save_mode === b.save_mode);
}

export function isSettled(job: TimelineRenderJob) {
  return isTerminalTimelineJobStatus(job.status);
}

export function needsTimelineEdit(job: TimelineSubscription | TimelineRenderJob) {
  return job.kind === 'render' && job.save_mode !== 'export_only' && job.quality !== 'proxy';
}

export function mergeTimelineJob(
  previous: TimelineRenderJob | undefined, incoming: TimelineRenderJob, ticket?: TimelineSubscription,
): TimelineRenderJob | undefined {
  if ((ticket && !sameTimelineJob(ticket, incoming)) || (previous && !sameTimelineJob(previous, incoming))) return;
  const late = previous && (isSettled(previous) || (previous.status === 'running' && incoming.status === 'queued'));
  const next = late ? previous : { ...previous, ...incoming };
  const cancelling = !isSettled(next) && (incoming.client_cancelling ?? previous?.client_cancelling);
  return {
    ...next,
    progress: previous && !isSettled(next) ? Math.max(previous.progress, next.progress) : next.progress,
    client_timeline_node_id: ticket?.client_timeline_node_id ?? previous?.client_timeline_node_id ??
      incoming.client_timeline_node_id ?? null,
    client_revision_label: ticket?.client_revision_label ?? previous?.client_revision_label ?? incoming.client_revision_label,
    client_cancelling: Boolean(cancelling),
    stage: cancelling ? '已请求取消，等待确认…' : next.stage,
  };
}

export function deliveryOutcome(job: TimelineRenderJob) {
  if (job.status !== 'done' || !job.result?.url) return '未取得文件';
  if (job.kind === 'bundle') return '工程包已生成';
  if (job.quality === 'proxy') return '预览已生成';
  if (!job.result.node_id || job.save_mode === 'export_only') return '成片已生成';
  if (job.result.spec_overwritten === false) return '已存历史版本';
  return job.result.target_deleted_fallback ? '已新建画布节点' : '已写回画布';
}
