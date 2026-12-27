import type { TaskBoardItem } from '@/types/canvas';

// A failed/cancelled attempt can be published after the same card is reused.
// Keep its history, but never release a lock held by a different live task.
export function hasOtherLiveTask(
  tasks: readonly TaskBoardItem[],
  nodeId: string,
  taskId?: string,
  runId?: string,
) {
  if (!taskId && !runId) return false;
  return tasks.some((t) =>
    t.targetNodeId === nodeId && (t.status === 'running' || t.status === 'ready') &&
    (taskId ? t.id !== taskId : Boolean(t.runId && t.runId !== runId)),
  );
}

// Only merge observations belonging to one task. Waiting for approval is never
// part of generation time, and an SSE receipt time isn't a start timestamp.
export function taskStart(...values: unknown[]): string | undefined {
  let earliest = Infinity;
  let result: string | undefined;
  for (const raw of values) {
    if (typeof raw !== 'string' || !raw.trim()) continue;
    const ms = Date.parse(raw);
    if (ms > 0 && ms < earliest) {
      earliest = ms;
      result = raw.trim();
    }
  }
  return result;
}

export function liveProgress(value: unknown, previous?: number): number {
  const percent = (n: unknown) => typeof n === 'number' && Number.isFinite(n) ? n : 0;
  return Math.min(99, Math.max(0, percent(value), percent(previous)));
}

export function elapsedSeconds(now: number, ...starts: unknown[]): number | null {
  const start = taskStart(...starts);
  if (!start) return null;
  const elapsed = now - Date.parse(start);
  return elapsed < 0 ? null : Math.floor(elapsed / 1000);
}
