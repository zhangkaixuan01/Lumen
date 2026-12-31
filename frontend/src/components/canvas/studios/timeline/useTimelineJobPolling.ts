import { createElement, useEffect } from 'react';
import { cancelTimelineRenderJobApi, fetchTimelineRenderJobApi, TimelineApiError, type TimelineRenderJob } from '@/api/timeline';
import { getCanvasEpoch, getCanvasSessionGeneration } from '@/store/canvasSession';
import { isSettled, needsTimelineEdit, sameTimelineJob, type TimelineSubscription } from '@/store/timelineJobs';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

function sessionUser() {
  const { user, token } = useAuthStore.getState();
  return token ? user?.id : undefined;
}

// A new cut has no node ID until its first save. Retain only IDs submitted
// by this particular draft. A POST may resolve either side of that save.
export function timelineDraftJobs(canvasId: string) {
  const userId = sessionUser();
  const generation = getCanvasSessionGeneration();
  const ids = new Set<string>();
  let project: string | null = null;
  const sameSession = () => !!userId && userId === sessionUser() && generation === getCanvasSessionGeneration();
  return {
    register(job: TimelineRenderJob) {
      if (job.canvas_id !== canvasId || !sameSession()) return null;
      if (!project) ids.add(job.job_id);
      return project;
    },
    bind(nodeId: string) {
      if (project || !sameSession()) return;
      project = nodeId;
      if (!ids.size) return;
      const state = useRuntimeStore.getState();
      const jobs = { ...state.timelineRenderJobs };
      const tickets = { ...state.timelineSubscriptions };
      for (const id of ids) {
        const job = jobs[id];
        const ticket = tickets[id];
        if (job?.canvas_id === canvasId && job.user_id === userId && !job.client_timeline_node_id) {
          jobs[id] = { ...job, client_timeline_node_id: nodeId };
        }
        if (ticket?.canvas_id === canvasId && ticket.user_id === userId && ticket.generation === generation &&
            !ticket.client_timeline_node_id) {
          tickets[id] = { ...ticket, client_timeline_node_id: nodeId };
        }
      }
      ids.clear();
      useRuntimeStore.setState({ timelineRenderJobs: jobs, timelineSubscriptions: tickets });
    },
  };
}

// Capture *before* saving or submitting. A late POST may still represent real
// work, but only its original session may observe it or update the open editor.
export function timelineOrigin(canvasId: string, draft?: ReturnType<typeof timelineDraftJobs> | null) {
  const userId = sessionUser();
  const generation = getCanvasSessionGeneration();
  const epoch = getCanvasEpoch();
  const sameSession = () => !!userId && sessionUser() === userId && generation === getCanvasSessionGeneration();
  const current = () => sameSession() && epoch === getCanvasEpoch() &&
    useCanvasStore.getState().activeCanvasId === canvasId;
  const track = (job: TimelineRenderJob) => {
    if (!userId || !sameSession() || !job.job_id || job.canvas_id !== canvasId) return false;
    const ticket: TimelineSubscription = {
      user_id: userId, generation, canvas_id: canvasId, job_id: job.job_id, kind: job.kind,
      quality: job.quality, save_mode: job.save_mode,
      client_revision_label: job.client_revision_label,
      client_timeline_node_id: job.client_timeline_node_id ?? draft?.register(job) ?? null,
    };
    useRuntimeStore.setState(s => ({
      timelineSubscriptions: { ...s.timelineSubscriptions, [job.job_id]: ticket },
    }));
    if (!current() || (needsTimelineEdit(ticket) && !useCanvasStore.getState().canEditActiveCanvas)) return false;
    useRuntimeStore.getState().upsertTimelineRenderJob({ ...job, user_id: userId });
    return true;
  };
  return { current, track };
}

export async function requestTimelineCancel(job?: TimelineRenderJob) {
  if (!job || isSettled(job) || job.client_cancelling || job.user_id !== sessionUser()) return;
  const origin = timelineOrigin(job.canvas_id);
  const runtime = useRuntimeStore.getState();
  if (!origin.current() || runtime.timelineRenderJobs[job.job_id] !== job) return;
  runtime.upsertTimelineRenderJob({ ...job, client_cancelling: true });
  try {
    const result = await cancelTimelineRenderJobApi(job.canvas_id, job.job_id);
    if (!result.ok) throw new Error('取消请求未被接受');
  } catch (error) {
    const latest = useRuntimeStore.getState().timelineRenderJobs[job.job_id];
    if (!origin.current() || !latest || isSettled(latest)) return;
    runtime.upsertTimelineRenderJob({ ...latest, stage: job.stage, client_cancelling: false });
    runtime.showToast(error instanceof Error ? error.message : '取消请求失败', 'warning');
  }
}

export function TimelineJobMonitor() {
  const canvas = useCanvasStore(s => s.activeCanvasId);
  const canEdit = useCanvasStore(s => s.canEditActiveCanvas);
  const user = useAuthStore(s => s.token && s.user?.id);
  const tickets = useRuntimeStore(s => s.timelineSubscriptions);
  const epoch = getCanvasEpoch();
  return Object.values(tickets)
    .filter(t => t.user_id === user && t.generation === getCanvasSessionGeneration() &&
      t.canvas_id === canvas && (canEdit || !needsTimelineEdit(t)))
    .map(ticket => createElement(TimelinePoll, {
      key: [ticket.generation, epoch, ticket.job_id].join(':'), jobId: ticket.job_id,
    }));
}

function TimelinePoll({ jobId }: { jobId: string }) {
  useEffect(() => {
    const ticket = useRuntimeStore.getState().timelineSubscriptions[jobId];
    if (!ticket) return;
    const canvasId = ticket.canvas_id;
    const origin = timelineOrigin(canvasId);
    const controller = new AbortController();
    let failures = 0;
    let timer: number;
    const live = () => {
      const active = useRuntimeStore.getState().timelineSubscriptions[jobId];
      // Binding the first project ID is metadata only. Keep the existing
      // request and timer while the server job and session still match.
      return !controller.signal.aborted && origin.current() &&
        (!needsTimelineEdit(ticket) || useCanvasStore.getState().canEditActiveCanvas) &&
        active?.generation === ticket.generation && sameTimelineJob(ticket, active);
    };
    const { showToast, upsertTimelineRenderJob, timelineRenderJobs } = useRuntimeStore.getState();
    const restored = !timelineRenderJobs[jobId];
    const { generation: _generation, ...metadata } = ticket;
    if (restored && live()) {
      upsertTimelineRenderJob({ ...metadata, status: 'queued', stage: '正在恢复任务进度…', progress: 0,
        result: null, error: null });
    }
    const poll = async () => {
      if (!live()) return;
      try {
        const fresh = await fetchTimelineRenderJobApi(canvasId, jobId, controller.signal);
        if (!live()) return;
        if (!sameTimelineJob(ticket, fresh)) throw new TimelineApiError('任务归属不符', 409);
        failures = 0;
        upsertTimelineRenderJob(fresh);
      } catch (error) {
        if (!live()) return;
        if (error instanceof TimelineApiError && [401, 403, 404, 409, 410].includes(error.status)) {
          upsertTimelineRenderJob({ ...metadata, status: 'failed', stage: '任务不可用', progress: 0,
            result: null, error: '任务已过期或不可访问，请重新打开工程。' });
          return;
        }
        if (++failures === 3) showToast('无法查询渲染进度，连接恢复后将自动重试', 'warning');
      }
      if (live()) timer = window.setTimeout(poll, Math.min(30000, 2500 * 2 ** failures));
    };
    timer = window.setTimeout(poll, restored ? 0 : 2500);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [jobId]);
  return null;
}
