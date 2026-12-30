import { type StreamingThreadState } from '@/store/useChatStreamStore';
import {
  type AgentClientAction,
  type AgentConfirmItem,
  type AgentStepItem,
  type CollaboratorPresence,
  type NodeStatus,
  type ReceptionMessage,
  type TaskBoardItem,
} from '@/types/canvas';
import { type NodeRuntimeInfo } from './runtimeState';

export function isLiveRunStatus(status: string | null | undefined): boolean {
  return Boolean(
    status &&
      status !== 'completed' &&
      status !== 'failed' &&
      status !== 'cancelled' &&
      status !== 'stopped',
  );
}

export function isOptimisticUserMessage(msg: ReceptionMessage): boolean {
  if (msg.role !== 'user') return false;
  if (msg.isOptimistic === true) return true;
  if (msg.isOptimistic === false) return false;
  return /^msg_(?:u|user|ann|sb|cmt)_\d+(?:_[a-z0-9]+)?$|^msg_\d{13,}$/i.test(msg.id);
}

function isWorkingRunStatus(status: string | null | undefined): boolean {
  return status === 'running' || status === 'planning';
}

export function isAgentActivelyWorking(
  activeRunStatus: string | null | undefined,
  activeRunsByThread: Record<string, { runId: string; status: string }>,
  streamingByThread: Record<string, StreamingThreadState>,
): boolean {
  if (isWorkingRunStatus(activeRunStatus)) return true;
  for (const info of Object.values(activeRunsByThread)) {
    if (isWorkingRunStatus(info.status)) return true;
  }
  for (const stream of Object.values(streamingByThread)) {
    if (!stream.waitingGeneration && stream.runId === 'pending') return true;
  }
  return false;
}

export function hasPendingInteractiveAction(actions?: AgentClientAction[]): boolean {
  return Boolean(
    actions?.some((a) => a.action === 'ask_specs' || a.action === 'compare_candidates'),
  );
}

export function computeAwaitingApprovalNodeIds(
  taskBoard: TaskBoardItem[],
  prev?: Record<string, true>,
): Record<string, true> {
  const next: Record<string, true> = {};
  for (const t of taskBoard) {
    if (
      t.targetNodeId &&
      Boolean(t.awaitingApproval) &&
      t.status !== 'completed' &&
      t.status !== 'cancelled' &&
      t.status !== 'failed'
    ) {
      next[t.targetNodeId] = true;
    }
  }
  if (prev) {
    const prevKeys = Object.keys(prev);
    const nextKeys = Object.keys(next);
    if (prevKeys.length === nextKeys.length && nextKeys.every((k) => prev[k] === true)) {
      return prev;
    }
  }
  return next;
}

export function areCollaboratorsEqual(
  a: CollaboratorPresence[],
  b: CollaboratorPresence[],
): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    const ca = a[i];
    const cb = b[i];
    if (
      ca.user_id !== cb.user_id ||
      ca.username !== cb.username ||
      ca.nickname !== cb.nickname ||
      ca.avatar_url !== cb.avatar_url ||
      ca.x !== cb.x ||
      ca.y !== cb.y ||
      ca.zoom !== cb.zoom ||
      ca.ts !== cb.ts ||
      ca.editing_node_id !== cb.editing_node_id ||
      ca.editing_node_title !== cb.editing_node_title
    ) {
      return false;
    }
  }
  return true;
}

export function computeEditingCollabLabels(
  collaborators: CollaboratorPresence[],
  currentUserId: string | null,
  prev?: Record<string, string>,
): { labels: Record<string, string>; earliestExpiryMs: number | null } {
  const nowMs = Date.now();
  const nowSec = nowMs / 1000;
  const byNode = new Map<string, { firstLabel: string; count: number }>();
  let earliestExpiryMs: number | null = null;

  for (const c of collaborators) {
    const nodeId = c.editing_node_id;
    if (!nodeId) continue;
    if (currentUserId && c.user_id === currentUserId) continue;
    const tsSec = c.ts || 0;
    if (nowSec - tsSec > 35) continue;
    const expiryMs = (tsSec + 35) * 1000;
    if (earliestExpiryMs === null || expiryMs < earliestExpiryMs) {
      earliestExpiryMs = expiryMs;
    }
    const existing = byNode.get(nodeId);
    if (existing) {
      existing.count += 1;
    } else {
      byNode.set(nodeId, {
        firstLabel: c.nickname || c.username || '协作者',
        count: 1,
      });
    }
  }

  const next: Record<string, string> = {};
  for (const [nodeId, info] of byNode.entries()) {
    next[nodeId] = info.count > 1 ? `${info.firstLabel} 等 ${info.count} 人` : info.firstLabel;
  }

  if (prev) {
    const prevKeys = Object.keys(prev);
    const nextKeys = Object.keys(next);
    if (prevKeys.length === nextKeys.length && nextKeys.every((k) => prev[k] === next[k])) {
      return { labels: prev, earliestExpiryMs };
    }
  }

  return { labels: next, earliestExpiryMs };
}

function isLiveNodeStatus(status: NodeStatus | undefined): boolean {
  return status === 'generating' || status === 'queued' || status === 'planning';
}

export function isNodeRuntimeEqual(a: NodeRuntimeInfo | undefined, b: NodeRuntimeInfo): boolean {
  if (!a) return false;
  return (
    a.status === b.status &&
    a.progress === b.progress &&
    a.message === b.message &&
    a.stage === b.stage &&
    a.startedAt === b.startedAt &&
    Boolean(a.lockedByAgent) === Boolean(b.lockedByAgent) &&
    Boolean(a.gracefulLanding) === Boolean(b.gracefulLanding)
  );
}

export function mergeNodeRuntimeInfo(
  prev: NodeRuntimeInfo,
  patch: Partial<NodeRuntimeInfo>,
): NodeRuntimeInfo {
  const nextInfo: NodeRuntimeInfo = { ...prev, ...patch };
  const prevIsLive = isLiveNodeStatus(prev.status);
  const nextIsLive = isLiveNodeStatus(nextInfo.status);
  const prevCanLand = prev.status === 'generating' || prev.status === 'queued';
  const nextCanLand = nextInfo.status === 'generating' || nextInfo.status === 'queued';

  if (!nextCanLand || (!prevCanLand && nextCanLand && patch.gracefulLanding === undefined)) {
    nextInfo.gracefulLanding = undefined;
  }

  if (!nextIsLive) {
    nextInfo.stage = undefined;
    nextInfo.startedAt = undefined;
  } else if (!prevIsLive) {
    if (patch.startedAt === undefined) {
      nextInfo.startedAt = undefined;
    }
    if (patch.stage === undefined) {
      nextInfo.stage = undefined;
    }
  }

  return nextInfo;
}

function deepValueEqual(a: unknown, b: unknown, depth = 0): boolean {
  if (Object.is(a, b)) return true;
  if (depth > 8) return false;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') {
    return false;
  }
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!deepValueEqual(a[i], b[i], depth + 1)) return false;
    }
    return true;
  }
  const recA = a as Record<string, unknown>;
  const recB = b as Record<string, unknown>;
  const keysA = Object.keys(recA);
  const keysB = Object.keys(recB);
  if (keysA.length !== keysB.length) return false;
  for (const k of keysA) {
    if (!(k in recB)) return false;
    if (!deepValueEqual(recA[k], recB[k], depth + 1)) return false;
  }
  return true;
}

export function isReceptionMessageStructurallySame(
  prev: ReceptionMessage,
  next: ReceptionMessage,
): boolean {
  if (
    prev.id !== next.id ||
    prev.role !== next.role ||
    prev.content !== next.content ||
    prev.displayText !== next.displayText ||
    prev.reverted !== next.reverted ||
    !deepValueEqual(prev.revertSummary, next.revertSummary) ||
    prev.isError !== next.isError ||
    prev.errorCode !== next.errorCode ||
    prev.streaming !== next.streaming ||
    prev.isOptimistic !== next.isOptimistic ||
    prev.thinkingSeconds !== next.thinkingSeconds ||
    prev.reasoning !== next.reasoning ||
    prev.runId !== next.runId ||
    prev.costCny !== next.costCny ||
    prev.costBasis !== next.costBasis ||
    !deepValueEqual(prev.generationOutcomes, next.generationOutcomes) ||
    prev.budgetCny !== next.budgetCny ||
    prev.hasUnpriced !== next.hasUnpriced ||
    prev.annotationCount !== next.annotationCount ||
    prev.createdAt !== next.createdAt
  ) {
    return false;
  }
  if (!deepValueEqual(prev.steps ?? [], next.steps ?? [])) return false;
  if (!deepValueEqual(prev.changesetSummary ?? null, next.changesetSummary ?? null)) {
    return false;
  }
  if (!deepValueEqual(prev.suggestions ?? [], next.suggestions ?? [])) return false;
  if (!deepValueEqual(prev.clientActions ?? [], next.clientActions ?? [])) return false;
  if (!deepValueEqual(prev.entityLinks ?? [], next.entityLinks ?? [])) return false;
  if (!deepValueEqual(prev.selectedNodeIds ?? [], next.selectedNodeIds ?? [])) return false;
  if (!deepValueEqual(prev.focusedNodeIds ?? [], next.focusedNodeIds ?? [])) return false;
  if (!deepValueEqual(prev.turnBinding, next.turnBinding)) return false;
  if (!deepValueEqual(prev.characterIds ?? [], next.characterIds ?? [])) return false;
  if (!deepValueEqual(prev.styleRefs ?? [], next.styleRefs ?? [])) return false;
  if (!deepValueEqual(prev.styleCardIds ?? [], next.styleCardIds ?? [])) return false;
  if (!deepValueEqual(prev.styleTitles ?? [], next.styleTitles ?? [])) return false;
  if (!deepValueEqual(prev.commentIds ?? [], next.commentIds ?? [])) return false;
  if (!deepValueEqual(prev.pointAnchor ?? null, next.pointAnchor ?? null)) return false;
  if (!deepValueEqual(prev.rawAnnotations ?? [], next.rawAnnotations ?? [])) return false;
  if (!deepValueEqual(prev.attachments ?? [], next.attachments ?? [])) return false;
  if (!deepValueEqual(prev.searchSources ?? [], next.searchSources ?? [])) return false;
  if (!deepValueEqual(prev.costBreakdown ?? null, next.costBreakdown ?? null)) return false;
  return true;
}

function parseStreamIdParts(id: string): [number, number] | null {
  const trimmed = id.trim();
  if (!trimmed || trimmed === '$') return null;
  const dashIdx = trimmed.indexOf('-');
  if (dashIdx < 0) {
    const ms = Number(trimmed);
    return Number.isFinite(ms) ? [ms, 0] : null;
  }
  const ms = Number(trimmed.slice(0, dashIdx));
  const seq = Number(trimmed.slice(dashIdx + 1));
  if (!Number.isFinite(ms) || !Number.isFinite(seq)) return null;
  return [ms, seq];
}

export function compareStreamIds(
  a: string | null | undefined,
  b: string | null | undefined,
): number {
  if (!a && !b) return 0;
  if (!a) return -1;
  if (!b) return 1;
  const pa = parseStreamIdParts(a);
  const pb = parseStreamIdParts(b);
  if (pa && pb) {
    if (pa[0] !== pb[0]) return pa[0] - pb[0];
    return pa[1] - pb[1];
  }
  if (pa) return 1;
  if (pb) return -1;
  return a.localeCompare(b);
}

const MCP_WAITING_WRITE_PREFIX = '等待确认外部写入';

function extractMcpWaitingWriteSuffix(summary: string): string {
  const rest = summary.slice(MCP_WAITING_WRITE_PREFIX.length);
  if (rest.startsWith('：') || rest.startsWith(':')) {
    return rest.slice(1).trim();
  }
  return rest.trim();
}

export function resolveMcpWaitingSteps(
  steps: AgentStepItem[],
  targetConf: AgentConfirmItem,
  isApproved: boolean,
): AgentStepItem[] | null {
  if (!Array.isArray(steps) || steps.length === 0) return null;
  const rawLabel = `${targetConf.connectorName || targetConf.connectorSlug || 'MCP'} · ${targetConf.toolName || ''}`;
  const cleanLabel = targetConf.toolName
    ? rawLabel.trim()
    : targetConf.titles?.[0]?.trim() || rawLabel.trim();

  const candidateIndices: number[] = [];
  for (let i = 0; i < steps.length; i += 1) {
    const st = steps[i];
    if (
      st &&
      (!st.tool || st.tool === 'mcp_call') &&
      typeof st.summary === 'string' &&
      st.summary.startsWith(MCP_WAITING_WRITE_PREFIX)
    ) {
      candidateIndices.push(i);
    }
  }
  if (candidateIndices.length === 0) return null;

  let matchIdx = candidateIndices.find(
    (idx) =>
      extractMcpWaitingWriteSuffix(steps[idx].summary) === rawLabel.trim() ||
      extractMcpWaitingWriteSuffix(steps[idx].summary) === cleanLabel,
  );
  if (matchIdx === undefined && targetConf.toolName) {
    const toolSuffix = `· ${targetConf.toolName.trim()}`;
    matchIdx = candidateIndices.find((idx) => {
      const sfx = extractMcpWaitingWriteSuffix(steps[idx].summary);
      return sfx === targetConf.toolName?.trim() || sfx.endsWith(toolSuffix);
    });
  }
  if (matchIdx === undefined) {
    matchIdx = candidateIndices[0];
  }

  const targetStep = steps[matchIdx];
  const preservedSuffix = extractMcpWaitingWriteSuffix(targetStep.summary) || cleanLabel;
  const nextSummary = isApproved
    ? `已确认调用外部连接器：${preservedSuffix}`
    : `已取消外部连接器：${preservedSuffix}`;
  if (targetStep.summary === nextSummary && targetStep.status === 'done') {
    return null;
  }

  return steps.map((st, idx) =>
    idx === matchIdx
      ? {
          ...st,
          summary: nextSummary,
          ...(st.status === 'running' ? { status: 'done' as const } : {}),
        }
      : st,
  );
}

export function mergeDefinedTaskBoardItem(
  existing: TaskBoardItem,
  incoming: Partial<TaskBoardItem>,
): TaskBoardItem {
  const merged: TaskBoardItem = { ...existing };
  for (const [k, v] of Object.entries(incoming) as [keyof TaskBoardItem, unknown][]) {
    if (v === undefined) continue;
    if (k === 'title' && v === '' && existing.title) continue;
    (merged as unknown as Record<string, unknown>)[k] = v;
  }
  return merged;
}

export function assignTaskBoardBatchIds(items: TaskBoardItem[]): TaskBoardItem[] {
  if (items.length === 0) return items;
  interface RunBatchCursor {
    batchId: number;
    nodeIdsInBatch: Set<string>;
    hasCompletedInBatch: boolean;
    hasActiveInBatch: boolean;
  }
  const cursors = new Map<string, RunBatchCursor>();
  return items.map((tk) => {
    if (!tk.runId || tk.supersededUnapproved) return tk;
    const key = tk.runId;
    let cur = cursors.get(key);
    if (!cur) {
      cur = {
        batchId: tk.batchId ?? 1,
        nodeIdsInBatch: new Set<string>(),
        hasCompletedInBatch: false,
        hasActiveInBatch: false,
      };
      cursors.set(key, cur);
    }
    const isActive =
      tk.status === 'pending' ||
      tk.status === 'ready' ||
      tk.status === 'running' ||
      Boolean(tk.awaitingApproval);
    const isCompleted = tk.status === 'completed';

    let assignedBatch = tk.batchId;
    if (assignedBatch === undefined) {
      const repeatsNode = Boolean(tk.targetNodeId && cur.nodeIdsInBatch.has(tk.targetNodeId));
      const startsNewWaveAfterCompletion =
        cur.hasCompletedInBatch && !cur.hasActiveInBatch && isActive;
      if (repeatsNode || startsNewWaveAfterCompletion) {
        cur.batchId += 1;
        cur.nodeIdsInBatch = new Set<string>();
        cur.hasCompletedInBatch = false;
        cur.hasActiveInBatch = false;
      }
      assignedBatch = cur.batchId;
    } else if (assignedBatch > cur.batchId) {
      cur.batchId = assignedBatch;
      cur.nodeIdsInBatch = new Set<string>();
      cur.hasCompletedInBatch = false;
      cur.hasActiveInBatch = false;
    }

    if (tk.targetNodeId && tk.status !== 'cancelled') {
      cur.nodeIdsInBatch.add(tk.targetNodeId);
    }
    if (isCompleted) cur.hasCompletedInBatch = true;
    if (isActive) cur.hasActiveInBatch = true;

    return tk.batchId === assignedBatch ? tk : { ...tk, batchId: assignedBatch };
  });
}
