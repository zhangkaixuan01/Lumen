import { liveProgress, taskStart } from '@/lib/taskProgress';
import type { NodeRuntimeInfo } from '@/store/runtimeState';
import type { CanvasEventPayload, MediaNodeData, NodeStatus, TaskBoardItem } from '@/types/canvas';

type Output = MediaNodeData['output'];

export function maxOutputVersion(output: Output): number {
  let max = 0;
  const consider = (v: unknown) => {
    if (typeof v === 'number' && Number.isFinite(v)) max = Math.max(max, v);
  };
  consider(output?.active_version);
  consider(output?.versions_max_version);
  if (Array.isArray(output?.versions)) {
    for (const entry of output.versions) consider(entry?.version);
  }
  return max;
}

// Keep one cursor per node for the lifetime of this subscription. Redis stream
// order is publication order, which can differ from the order of SQL commits.
export function createManualEventGuard(resync: () => void) {
  const latest = new Map<string, { id: string; created?: number; terminal: boolean }>();
  return (nodeId: string, data: CanvasEventPayload['data'], terminal: boolean, prior?: NodeStatus) => {
    const id = data.direct_job_id;
    if (typeof id !== 'string' || !id) return true;
    const raw = data.direct_job_created_us;
    const created = typeof raw === 'number' && Number.isSafeInteger(raw) && raw > 0 ? raw : undefined;
    const prev = latest.get(nodeId);
    if (prev?.id === id) {
      if (prev.terminal) return false;
      if (prior === 'done' && !data.output) {
        // A newer result may have landed through bootstrap while this
        // subscription still remembers progress from an earlier attempt.
        resync();
        return false;
      }
    } else if (prev) {
      if (!created || !prev.created || created === prev.created) {
        resync();
        return false;
      }
      if (created < prev.created) return false;
    } else if (!data.output && prior && prior !== data.status && (terminal || prior === 'done')) {
      // A cold subscription has no owner for a completed snapshot. Even
      // the first progress event could belong to an older attempt.
      resync();
      return false;
    }
    latest.set(nodeId, { id, created: created ?? prev?.created, terminal });
    return true;
  };
}

export function planNodeOutput(
  data: CanvasEventPayload['data'],
  current: MediaNodeData | undefined,
  keepLocalPrompt: boolean,
) {
  if (!data.output || typeof data.output !== 'object' || Array.isArray(data.output)) return null;
  const output = data.output as NonNullable<Output>;
  if (!Object.keys(output).length) return null;
  if (output.versions != null && (!Array.isArray(output.versions) ||
      output.versions.some(v => !v || typeof v !== 'object' || Array.isArray(v)))) return null;
  const embedded = maxOutputVersion(output);
  const version = data.version == null ? embedded : Number(data.version);
  if (!Number.isSafeInteger(version) || version < 0 || (data.version != null && !version)) return null;
  const previous = maxOutputVersion(current?.output);
  // An unversioned legacy result is still valid. A replay must not switch the
  // selected version back, clear a new run, or repeat a graceful-landing toast.
  if (version > 0 && version <= previous) return null;
  const title = (typeof data.node_title === 'string' && data.node_title.trim()) ||
    current?.title?.trim() || '媒体节点';
  const patch: Partial<MediaNodeData> = {
    output: version > embedded ? { ...output, versions_max_version: version } : output,
    ...(!keepLocalPrompt && typeof data.prompt === 'string' ? { prompt: data.prompt } : {}),
  };
  const runtime: Partial<NodeRuntimeInfo> = {
    status: 'done', progress: 100, message: '', stage: undefined, startedAt: undefined,
    lockedByAgent: false, gracefulLanding: undefined,
  };
  return {
    patch, runtime,
    toast: data.graceful_landed === true ? `此前已扣费生成的「${title}」已完成并保留至画布` : null,
  };
}

const statuses: ReadonlySet<NodeStatus> = new Set([
  'idle', 'queued', 'planning', 'generating', 'needs_review', 'done', 'failed',
]);

export function planNodeStatus(
  evt: CanvasEventPayload,
  prevNodeRt: NodeRuntimeInfo | undefined,
  tasks: readonly TaskBoardItem[],
) {
  const st = (evt.data.status ?? 'generating') as NodeStatus;
  if (!statuses.has(st)) return null;
  const isNodeLive = st === 'generating' || st === 'queued';
  const prevWasLive =
    prevNodeRt?.status === 'generating' ||
    prevNodeRt?.status === 'queued' ||
    prevNodeRt?.status === 'planning';
  const taskId = typeof evt.data.task_id === 'string' ? evt.data.task_id : undefined;
  const task = taskId ? tasks.find(t => t.id === taskId) : undefined;
  if (isNodeLive && (task?.status === 'completed' || task?.status === 'cancelled' ||
      task?.status === 'failed')) return null;
  const created = evt.data.direct_job_created_us;
  const directStart = typeof created === 'number' && created > 0 && Number.isSafeInteger(created)
    ? new Date(created / 1000).toISOString() : undefined;
  const sameOwner = !taskId && prevWasLive && (
    !directStart || Date.parse(directStart) === Date.parse(prevNodeRt?.startedAt ?? '')
  );
  const hasExplicitProgress = Number.isFinite(evt.data.progress);
  const progressNum = isNodeLive
    ? liveProgress(evt.data.progress, sameOwner ? prevNodeRt?.progress : task?.progress)
    : st === 'done' ? 100 : hasExplicitProgress ? Number(evt.data.progress) : 0;
  const message = evt.data.message ?? evt.data.error;
  const rawMsg = typeof message === 'string' ? message : undefined;
  const rawStage =
    typeof evt.data.stage === 'string' && evt.data.stage.trim()
      ? evt.data.stage.trim()
      : typeof rawMsg === 'string' && rawMsg.trim() && isNodeLive
        ? rawMsg.trim()
        : undefined;
  const rawStartedAt = isNodeLive
    ? taskStart(evt.data.started_at, directStart, sameOwner ? prevNodeRt?.startedAt : task?.startedAt)
    : undefined;

  const rawSkipReason =
    typeof evt.data.last_skip_reason === 'string' && evt.data.last_skip_reason.trim()
      ? evt.data.last_skip_reason.trim()
      : undefined;

  const runtime: Partial<NodeRuntimeInfo> = {
    status: st,
    progress: progressNum,
    message: rawMsg,
    lastSkipReason:
      st === 'idle' ? (rawSkipReason ?? prevNodeRt?.lastSkipReason) : undefined,
    ...(isNodeLive
      ? {
          ...(rawStage ? { stage: rawStage } : {}),
          ...(rawStartedAt ? { startedAt: rawStartedAt } : {}),
        }
      : { stage: undefined, startedAt: undefined }),
    lockedByAgent: st === 'generating' || st === 'planning' || st === 'queued',
    ...(!isNodeLive
      ? { gracefulLanding: undefined }
      : typeof evt.data.graceful_landing === 'boolean'
        ? { gracefulLanding: evt.data.graceful_landing || undefined }
        : {}),
  };

  const updates: { id: string; patch: Partial<TaskBoardItem> }[] = [];
  for (const tk of tasks) {
    if ((taskId && tk.id !== taskId) || tk.targetNodeId !== evt.node_id ||
        (tk.status !== 'running' && tk.status !== 'ready') ||
        (evt.run_id && tk.runId && tk.runId !== evt.run_id)) continue;
    if (isNodeLive) {
      const patch: Partial<TaskBoardItem> = {
        ...(hasExplicitProgress ? { progress: progressNum } : {}),
        ...(rawStage ? { stage: rawStage, statusMessage: rawStage } : {}),
        ...(rawStartedAt ? { startedAt: taskStart(rawStartedAt, tk.startedAt) } : {}),
        ...(typeof evt.data.graceful_landing === 'boolean'
          ? { gracefulLanding: evt.data.graceful_landing }
          : {}),
      };
      if (Object.keys(patch).length) updates.push({ id: tk.id, patch });
    } else if (evt.data.graceful_landing === false) {
      updates.push({ id: tk.id, patch: { gracefulLanding: false } });
    }
  }
  return { runtime, updates };
}
