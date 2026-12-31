import { taskResults } from '@/lib/taskProgress';
import { parseChangesetSummary, parseGenerationOutcomes, withSettledTargets } from '@/store/runtimePayloads';
import type { RuntimeStoreState } from '@/store/runtimeState';
import type { AgentCostState } from '@/types/canvas';

export function replyReceipt(data: Record<string, unknown>, cost?: AgentCostState, replyId?: string) {
  const settled = cost?.reconciled && (!cost.replyId || replyId === undefined || cost.replyId === replyId)
    ? cost : undefined;
  return {
    changesetSummary: withSettledTargets(parseChangesetSummary(data.changeset_summary), settled),
    generationOutcomes: settled?.generationOutcomes ?? parseGenerationOutcomes(data.generation_outcomes),
  };
}

export function completionReceipt(data: Record<string, unknown>, runId: string | undefined, state: RuntimeStoreState) {
  const tasks = runId ? state.taskBoard.filter(t =>
    t.runId === runId && !t.supersededUnapproved && !t.awaitingApproval) : [];
  const cost = runId ? state.runCostByRunId[runId] : undefined;
  const { changesetSummary: summary, generationOutcomes } = replyReceipt(data, cost);
  const card = runId && state.floatingAgentCard?.runId === runId ? state.floatingAgentCard : undefined;
  const outcomes = generationOutcomes ?? card?.generationOutcomes ?? (tasks.length ? taskResults(tasks) : undefined);
  const failedNode = outcomes?.failed
    ? tasks.find(t => t.status === 'failed' && t.targetNodeId)?.targetNodeId : undefined;
  const lastNodeId = failedNode || cost?.settledNodeIds?.at(-1) ||
    (typeof data.last_node_id === 'string' && data.last_node_id ? data.last_node_id : tasks.at(-1)?.targetNodeId);
  const count = summary?.total ?? (Number(data.completed_count) || 0);
  return { summary, count, outcomes, failedNode, lastNodeId };
}
