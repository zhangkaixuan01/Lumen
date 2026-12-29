import { parseChangesetSummary, parseGenerationOutcomes, withReconciledCost } from './runtimePayloads';
import type { CanvasEventPayload } from '@/types/canvas';
import { registerKnownStyleMeta } from './styleReferences';
import { pruneApprovalSelections } from './runtimeApprovalActions';
import { markRunTerminated, useChatStreamStore } from '@/store/useChatStreamStore';
import { type ReceptionMessage, type TaskBoardItem } from '@/types/canvas';
import { type NodeRuntimeInfo, type RuntimeStoreState, type RuntimeActionContext } from './runtimeState';
import {
  isOptimisticUserMessage,
  isAgentActivelyWorking,
  computeAwaitingApprovalNodeIds,
  isNodeRuntimeEqual,
  mergeNodeRuntimeInfo,
  mergeDefinedTaskBoardItem,
  assignTaskBoardBatchIds,
} from './runtimeSelectors';
import { clearPendingLaunchCancelled, scheduleCursorFadeOut } from './runtimeSession';

// run.failed can arrive before the full reply, or on its own after a reconnect.
export function recordFailedReply(
  runtime: RuntimeStoreState,
  threadId: string,
  runId: string | undefined | null,
  evt: Pick<CanvasEventPayload, 'data' | 'timestamp'>,
  streamMatchesRun: boolean,
  errorCode?: string,
) {
  const serverId = typeof evt.data.message_id === 'string' ? evt.data.message_id : '';
  const existing = runtime.messagesByThread[threadId]?.find((m) =>
    (serverId && m.id === serverId) || (runId && m.role === 'assistant' && m.runId === runId && m.isError));
  const changesetSummary = parseChangesetSummary(evt.data.changeset_summary);
  const generationOutcomes = parseGenerationOutcomes(evt.data.generation_outcomes);
  const fields = {
    isError: true,
    ...(errorCode ? { errorCode } : {}),
    ...(changesetSummary ? { changesetSummary } : {}),
    ...(generationOutcomes ? { generationOutcomes } : {}),
  };
  if (existing || !evt.data.error) {
    if (streamMatchesRun) runtime.clearThreadStreaming(threadId, runId || undefined);
    if (existing) runtime.patchThreadMessage(threadId, existing.id, fields);
    return;
  }
  runtime.finalizeThreadStreamMessage(threadId, {
    ...fields,
    id: serverId || 'msg_run_err_' + (runId || Date.now()),
    role: 'assistant',
    content: String(evt.data.error),
    runId: runId || undefined,
    createdAt: evt.timestamp || new Date().toISOString(),
  });
}

type Actions = Pick<RuntimeStoreState,
  | 'setNodeRuntime'
  | 'setNodeRuntimesBatch'
  | 'appendThreadMessage'
  | 'prependOlderThreadMessages'
  | 'setLoadingOlderMessages'
  | 'patchThreadMessage'
  | 'upsertApprovalReplacedMessage'
  | 'reconcileUserMessageId'
  | 'removeThreadMessage'
  | 'removeThreadMessages'
  | 'upsertTaskBoardItems'
  | 'updateTaskBoardItem'
>;

export function createRuntimeMessageActions(context: RuntimeActionContext): Actions {
  const { set, get } = context;
  return {
    setNodeRuntime: (nodeId, patch) =>
      set((state) => {
        const existing = state.nodeRuntime[nodeId];
        const prev: NodeRuntimeInfo = existing ?? {
          status: 'idle',
          progress: 0,
        };
        const nextInfo = mergeNodeRuntimeInfo(prev, patch);
        if (isNodeRuntimeEqual(existing, nextInfo)) {
          return state;
        }
        return {
          nodeRuntime: {
            ...state.nodeRuntime,
            [nodeId]: nextInfo,
          },
        };
      }),

    setNodeRuntimesBatch: (patches) =>
      set((state) => {
        const entries = Object.entries(patches);
        if (entries.length === 0) return state;
        let nextMap: Record<string, NodeRuntimeInfo> | null = null;
        for (const [nodeId, patch] of entries) {
          if (!nodeId || !patch) continue;
          const existing = (nextMap ?? state.nodeRuntime)[nodeId];
          const prev: NodeRuntimeInfo = existing ?? {
            status: 'idle',
            progress: 0,
          };
          const nextInfo = mergeNodeRuntimeInfo(prev, patch);
          if (isNodeRuntimeEqual(existing, nextInfo)) continue;
          if (!nextMap) {
            nextMap = { ...state.nodeRuntime };
          }
          nextMap[nodeId] = nextInfo;
        }
        return nextMap ? { nodeRuntime: nextMap } : state;
      }),

    appendThreadMessage: (threadId, incoming) =>
      set((state) => {
        // HTTP, run.stopped and usage reconciliation can arrive in any order.
        const msg = incoming.role === 'system_stopped' && incoming.runId
          ? withReconciledCost(incoming, state.runCostByRunId[incoming.runId]) : incoming;
        if (msg.styleRefs && msg.styleRefs.length > 0) {
          registerKnownStyleMeta(msg.styleRefs);
        }
        const existing = state.messagesByThread[threadId] ?? [];
        const existingIdx = existing.findIndex((m) => m.id === msg.id);
        if (existingIdx >= 0) {
          const existingMsg = existing[existingIdx];
          const genericStopCopy = '你已停止本次回复';
          if (
            msg.role === 'system_stopped' &&
            existingMsg.role === 'system_stopped' &&
            msg.content &&
            (msg.content !== existingMsg.content ||
              (existingMsg.costCny == null && msg.costCny != null) ||
              (!existingMsg.changesetSummary && msg.changesetSummary))
          ) {
            const preserveCost = existingMsg.costBasis === 'exact_usage' && msg.costBasis !== 'exact_usage';
            const updated: ReceptionMessage = {
              ...existingMsg, ...msg, createdAt: existingMsg.createdAt,
              content: msg.content === genericStopCopy ? existingMsg.content : msg.content,
              changesetSummary: msg.changesetSummary ?? existingMsg.changesetSummary,
              selectedNodeIds: msg.selectedNodeIds ?? existingMsg.selectedNodeIds,
              generationOutcomes: msg.generationOutcomes ?? existingMsg.generationOutcomes,
            };
            if (preserveCost) {
              updated.costCny = existingMsg.costCny;
              updated.costBasis = existingMsg.costBasis;
              updated.costBreakdown = existingMsg.costBreakdown;
              updated.hasUnpriced = existingMsg.hasUnpriced;
              updated.generationOutcomes = existingMsg.generationOutcomes ?? updated.generationOutcomes;
            }
            const nextList = existing.slice();
            nextList[existingIdx] = updated;
            return {
              messagesByThread: {
                ...state.messagesByThread,
                [threadId]: nextList,
              },
            };
          }
          return state;
        }
        return {
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: [...existing, msg],
          },
        };
      }),

    prependOlderThreadMessages: (threadId, olderMsgs, hasMore, oldestId) =>
      set((state) => {
        if (!threadId) return state;
        const existing = state.messagesByThread[threadId] ?? [];
        const existingIds = new Set(existing.map((m) => m.id));
        const uniqueOlder = olderMsgs.filter((m) => m && m.id && !existingIds.has(m.id));
        const nextList = uniqueOlder.length > 0 ? [...uniqueOlder, ...existing] : existing;
        return {
          ...(nextList !== existing
            ? {
                messagesByThread: {
                  ...state.messagesByThread,
                  [threadId]: nextList,
                },
              }
            : {}),
          messagesHasMoreByThread: {
            ...state.messagesHasMoreByThread,
            [threadId]: hasMore,
          },
          messagesOldestIdByThread: {
            ...state.messagesOldestIdByThread,
            [threadId]: oldestId ?? (nextList[0]?.id ?? null),
          },
          loadingOlderMessagesByThread: {
            ...state.loadingOlderMessagesByThread,
            [threadId]: false,
          },
        };
      }),

    setLoadingOlderMessages: (threadId, loading) =>
      set((state) => {
        if (!threadId || Boolean(state.loadingOlderMessagesByThread[threadId]) === loading) {
          return state;
        }
        return {
          loadingOlderMessagesByThread: {
            ...state.loadingOlderMessagesByThread,
            [threadId]: loading,
          },
        };
      }),

    patchThreadMessage: (threadId, messageId, patch) =>
      set((state) => {
        if (patch.styleRefs && patch.styleRefs.length > 0) {
          registerKnownStyleMeta(patch.styleRefs);
        }
        const existing = state.messagesByThread[threadId];
        if (!existing || existing.length === 0) return state;
        const idx = existing.findIndex((m) => m.id === messageId);
        if (idx < 0) return state;
        const nextList = existing.map((m, i) => (i === idx ? { ...m, ...patch } : m));
        return {
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: nextList,
          },
        };
      }),

    upsertApprovalReplacedMessage: (threadId, opts) =>
      set((state) => {
        if (!threadId || !opts.id || !opts.content) return state;
        const existing = state.messagesByThread[threadId] ?? [];
        const altId = opts.beforeMessageId ? `msg_rep_${opts.beforeMessageId}`.slice(0, 64) : '';
        const nextIsOptimistic = Boolean(opts.isOptimistic);
        const existingIdx = existing.findIndex(
          (m, i) =>
            m.id === opts.id ||
            (altId && m.id === altId) ||
            (m.role === 'system_stopped' &&
              (m.isOptimistic || m.id.startsWith('msg_rep_msg_')) &&
              opts.runId &&
              m.runId === opts.runId &&
              i + 1 < existing.length &&
              isOptimisticUserMessage(existing[i + 1])),
        );
        if (existingIdx >= 0) {
          const cur = existing[existingIdx];
          const sameFields =
            cur.id === opts.id &&
            cur.content === opts.content &&
            Boolean(cur.isOptimistic) === nextIsOptimistic &&
            (!opts.runId || cur.runId === opts.runId);
          const updatedMsg: ReceptionMessage = sameFields
            ? cur
            : {
                ...cur,
                id: opts.id,
                content: opts.content,
                isOptimistic: nextIsOptimistic,
                ...(opts.runId ? { runId: opts.runId } : {}),
              };
          const beforeIdx = opts.beforeMessageId
            ? existing.findIndex((m) => m.id === opts.beforeMessageId)
            : -1;
          let moveToIdx = -1;
          if (beforeIdx >= 0 && existingIdx > beforeIdx) {
            moveToIdx = beforeIdx;
          } else if (
            beforeIdx < 0 &&
            existingIdx > 0 &&
            isOptimisticUserMessage(existing[existingIdx - 1])
          ) {
            let targetIdx = existingIdx;
            while (targetIdx > 0 && isOptimisticUserMessage(existing[targetIdx - 1])) {
              targetIdx -= 1;
            }
            moveToIdx = targetIdx;
          }
          if (moveToIdx >= 0 && moveToIdx < existingIdx) {
            const withoutCur = [
              ...existing.slice(0, existingIdx),
              ...existing.slice(existingIdx + 1),
            ];
            const nextList = [
              ...withoutCur.slice(0, moveToIdx),
              updatedMsg,
              ...withoutCur.slice(moveToIdx),
            ];
            return {
              messagesByThread: {
                ...state.messagesByThread,
                [threadId]: nextList,
              },
            };
          }
          if (updatedMsg === cur) return state;
          const nextList = existing.map((m, i) => (i === existingIdx ? updatedMsg : m));
          return {
            messagesByThread: {
              ...state.messagesByThread,
              [threadId]: nextList,
            },
          };
        }
        const dividerMsg: ReceptionMessage = {
          id: opts.id,
          role: 'system_stopped',
          content: opts.content,
          isOptimistic: nextIsOptimistic,
          ...(opts.runId ? { runId: opts.runId } : {}),
          createdAt: opts.createdAt || new Date(Date.now() - 2).toISOString(),
        };
        const beforeIdx = opts.beforeMessageId
          ? existing.findIndex((m) => m.id === opts.beforeMessageId)
          : -1;
        let insertIdx = beforeIdx;
        if (insertIdx < 0) {
          insertIdx = existing.length;
          while (insertIdx > 0) {
            const prev = existing[insertIdx - 1];
            if (isOptimisticUserMessage(prev)) {
              insertIdx -= 1;
              if (
                insertIdx > 0 &&
                existing[insertIdx - 1].role === 'system_stopped' &&
                existing[insertIdx - 1].id.startsWith('msg_rep_')
              ) {
                insertIdx -= 1;
              }
            } else {
              break;
            }
          }
        }
        const nextList =
          insertIdx >= 0 && insertIdx < existing.length
            ? [...existing.slice(0, insertIdx), dividerMsg, ...existing.slice(insertIdx)]
            : [...existing, dividerMsg];
        return {
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: nextList,
          },
        };
      }),

    reconcileUserMessageId: (threadId, tempId, serverId) =>
      set((state) => {
        if (!threadId || !tempId || !serverId || tempId === serverId) return state;
        const existing = state.messagesByThread[threadId];
        if (!existing || existing.length === 0) return state;
        const tempRepId = `msg_rep_${tempId}`.slice(0, 64);
        const serverRepId = `msg_rep_${serverId}`.slice(0, 64);
        const hasServerRep = existing.some((m) => m.id === serverRepId);
        const ensureRepBeforeUser = (list: ReceptionMessage[]): ReceptionMessage[] => {
          const repIdx = list.findIndex((m) => m.id === serverRepId);
          const userIdx = list.findIndex((m) => m.id === serverId);
          if (repIdx >= 0 && userIdx >= 0 && repIdx > userIdx) {
            const repMsg = list[repIdx];
            const withoutRep = [...list.slice(0, repIdx), ...list.slice(repIdx + 1)];
            return [...withoutRep.slice(0, userIdx), repMsg, ...withoutRep.slice(userIdx)];
          }
          return list;
        };
        if (existing.some((m) => m.id === serverId)) {
          const tempMsg = existing.find((m) => m.id === tempId);
          // Server ID already reconciled (e.g. via SSE), drop duplicate temp message if still around
          const filtered = ensureRepBeforeUser(
            existing
              .filter((m) => m.id !== tempId && !(hasServerRep && m.id === tempRepId))
              .map((m) =>
                m.id === serverId && tempMsg
                  ? {
                      ...m,
                      selectedNodeIds: m.selectedNodeIds ?? tempMsg.selectedNodeIds,
                      focusedNodeIds: m.focusedNodeIds ?? tempMsg.focusedNodeIds,
                    }
                  : m.id === tempRepId
                    ? { ...m, id: serverRepId, isOptimistic: false }
                    : m.id === serverRepId && m.isOptimistic
                      ? { ...m, isOptimistic: false }
                      : m,
              ),
          );
          if (
            filtered.length === existing.length &&
            filtered.every((m, idx) => m === existing[idx])
          ) {
            return state;
          }
          return {
            messagesByThread: {
              ...state.messagesByThread,
              [threadId]: filtered,
            },
          };
        }
        const idx = existing.findIndex((m) => m.id === tempId);
        if (idx < 0) return state;
        const nextList = ensureRepBeforeUser(
          existing
            .filter((m) => !(hasServerRep && m.id === tempRepId))
            .map((m) => {
              if (m.id === tempId) return { ...m, id: serverId, isOptimistic: false };
              if (m.id === tempRepId) return { ...m, id: serverRepId, isOptimistic: false };
              if (m.id === serverRepId && m.isOptimistic) return { ...m, isOptimistic: false };
              return m;
            }),
        );
        return {
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: nextList,
          },
        };
      }),

    removeThreadMessage: (threadId, messageId) =>
      set((state) => {
        if (!threadId || !messageId) return state;
        const existing = state.messagesByThread[threadId];
        if (!existing || existing.length === 0) return state;
        const filtered = existing.filter((m) => m.id !== messageId);
        if (filtered.length === existing.length) return state;
        return {
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: filtered,
          },
        };
      }),

    removeThreadMessages: (threadId) => {
      clearPendingLaunchCancelled(threadId);
      const removedStream = useChatStreamStore.getState().streamingByThread[threadId];
      if (removedStream) {
        useChatStreamStore.getState().clearThreadStreaming(threadId);
      }
      set((state) => {
        const next = { ...state.messagesByThread };
        delete next[threadId];
        const nextHasMore = { ...state.messagesHasMoreByThread };
        delete nextHasMore[threadId];
        const nextOldest = { ...state.messagesOldestIdByThread };
        delete nextOldest[threadId];
        const nextLoadingOlder = { ...state.loadingOlderMessagesByThread };
        delete nextLoadingOlder[threadId];
        const nextUsage = { ...state.threadContextUsage };
        delete nextUsage[threadId];
        const removedActive = state.activeRunsByThread[threadId];
        const nextActiveByThread = { ...state.activeRunsByThread };
        delete nextActiveByThread[threadId];
        const nextSteers = state.queuedSteers.filter((s) => s.threadId !== threadId);
        const nextConfs = state.pendingConfirmations.filter((c) => c.threadId !== threadId);

        const removedRunIds = new Set<string>();
        if (removedActive?.runId && removedActive.runId !== 'pending') {
          removedRunIds.add(removedActive.runId);
          markRunTerminated(removedActive.runId);
        }
        if (removedStream?.runId && removedStream.runId !== 'pending') {
          removedRunIds.add(removedStream.runId);
          markRunTerminated(removedStream.runId);
        }

        const nextTaskBoard = state.taskBoard.filter(
          (t) =>
            t.threadId !== threadId &&
            (!t.runId || !removedRunIds.has(t.runId)),
        );
        const nextAwaitingApproval = computeAwaitingApprovalNodeIds(
          nextTaskBoard,
          state.awaitingApprovalNodeIds,
        );

        let nextRunCost = state.runCostByRunId;
        if (removedRunIds.size > 0) {
          let costChanged = false;
          const clonedCost = { ...state.runCostByRunId };
          for (const rid of removedRunIds) {
            if (rid in clonedCost) {
              delete clonedCost[rid];
              costChanged = true;
            }
          }
          if (costChanged) nextRunCost = clonedCost;
        }

        let nextActiveRunId = state.activeRunId;
        let nextActiveRunStatus = state.activeRunStatus;
        const removedPrimaryActive = Boolean(
          (removedActive && removedActive.runId === state.activeRunId) ||
            (removedStream && removedStream.runId === state.activeRunId),
        );
        if (removedPrimaryActive) {
          const remaining = Object.values(nextActiveByThread);
          if (remaining.length > 0) {
            const fallback = remaining[remaining.length - 1];
            nextActiveRunId = fallback.runId;
            nextActiveRunStatus = fallback.status;
          } else {
            nextActiveRunId = null;
            nextActiveRunStatus = null;
          }
        }

        const shouldClearFloating = Boolean(
          state.floatingAgentCard &&
            (state.floatingAgentCard.threadId === threadId ||
              (state.floatingAgentCard.runId &&
                removedRunIds.has(state.floatingAgentCard.runId))),
        );

        const shouldClearAnnotations = Boolean(
          state.activeRunAnnotations &&
            (state.activeRunAnnotations.threadId === threadId ||
              (state.activeRunAnnotations.runId &&
                removedRunIds.has(state.activeRunAnnotations.runId))),
        );

        const shouldClearBanner = Boolean(
          state.composerBanner &&
            ((state.composerBanner.kind === 'waiting_approval' &&
              removedRunIds.has(state.composerBanner.runId)) ||
              (removedPrimaryActive &&
                (state.composerBanner.kind === 'waiting_generation' ||
                  state.composerBanner.kind === 'waiting_approval'))),
        );

        const nextDraftByThread =
          threadId in state.composerDraftByThread
            ? (() => {
                const copy = { ...state.composerDraftByThread };
                delete copy[threadId];
                return copy;
              })()
            : state.composerDraftByThread;

        return {
          messagesByThread: next,
          submittedPrompts: state.submittedPrompts.filter((entry) => entry.threadId !== threadId),
          messagesHasMoreByThread: nextHasMore,
          messagesOldestIdByThread: nextOldest,
          loadingOlderMessagesByThread: nextLoadingOlder,
          threadContextUsage: nextUsage,
          activeRunsByThread: nextActiveByThread,
          queuedSteers: nextSteers,
          pendingConfirmations: nextConfs,
          taskBoard: nextTaskBoard,
          approvalSelections: pruneApprovalSelections(state.approvalSelections, nextTaskBoard),
          awaitingApprovalNodeIds: nextAwaitingApproval,
          runCostByRunId: nextRunCost,
          activeRunId: nextActiveRunId,
          activeRunStatus: nextActiveRunStatus,
          ...(nextDraftByThread !== state.composerDraftByThread
            ? { composerDraftByThread: nextDraftByThread }
            : {}),
          ...(shouldClearFloating ? { floatingAgentCard: null } : {}),
          ...(shouldClearAnnotations ? { activeRunAnnotations: null } : {}),
          ...(shouldClearBanner ? { composerBanner: null, waitingApprovalMinimized: false } : {}),
        };
      });
      const after = get();
      if (
        after.agentCursor &&
        !isAgentActivelyWorking(
          after.activeRunStatus,
          after.activeRunsByThread,
          useChatStreamStore.getState().streamingByThread,
        )
      ) {
        scheduleCursorFadeOut(set, after.agentCursor.updatedAt, 3200);
      }
    },

    upsertTaskBoardItems: (items) =>
      set((state) => {
        if (!items || items.length === 0) return state;
        const incomingById = new Map<string, TaskBoardItem>();
        for (const it of items) {
          if (it?.id) incomingById.set(it.id, it);
        }
        const next: TaskBoardItem[] = state.taskBoard.map((existing) => {
          const updated = incomingById.get(existing.id);
          if (updated) {
            incomingById.delete(existing.id);
            return mergeDefinedTaskBoardItem(existing, updated);
          }
          return existing;
        });
        // For brand-new tasks arriving for a run that already has completed tasks,
        // stamp the next batchId across the whole incoming wave so multi-batch approvals stay grouped cleanly.
        const nextBatchByRunId = new Map<string, number>();
        for (const newItem of incomingById.values()) {
          const rid = newItem.runId;
          if (!rid || newItem.batchId !== undefined || newItem.supersededUnapproved) continue;
          if (nextBatchByRunId.has(rid)) continue;
          const existingRunTasks = next.filter((t) => t.runId === rid && !t.supersededUnapproved);
          if (existingRunTasks.length > 0) {
            const maxBatch = existingRunTasks.reduce((m, t) => Math.max(m, t.batchId ?? 1), 1);
            const hasFinishedEarlier = existingRunTasks.some((t) => t.status === 'completed');
            const overlapsNode = existingRunTasks.some(
              (t) =>
                t.targetNodeId &&
                t.status !== 'cancelled' &&
                Array.from(incomingById.values()).some(
                  (ni) => ni.runId === rid && ni.targetNodeId === t.targetNodeId,
                ),
            );
            if (hasFinishedEarlier || overlapsNode) {
              nextBatchByRunId.set(rid, maxBatch + 1);
            }
          }
        }
        for (const newItem of incomingById.values()) {
          const stampedBatch =
            newItem.batchId ?? (newItem.runId ? nextBatchByRunId.get(newItem.runId) : undefined);
          next.push(stampedBatch !== undefined ? { ...newItem, batchId: stampedBatch } : newItem);
        }
        const normalized = assignTaskBoardBatchIds(next);
        const awaitingApprovalNodeIds = computeAwaitingApprovalNodeIds(
          normalized,
          state.awaitingApprovalNodeIds,
        );
        return {
          taskBoard: normalized, awaitingApprovalNodeIds,
          approvalSelections: pruneApprovalSelections(state.approvalSelections, normalized),
        };
      }),

    updateTaskBoardItem: (taskId, patch) =>
      set((state) => {
        const next = state.taskBoard.map((item) =>
          item.id === taskId ? mergeDefinedTaskBoardItem(item, patch) : item,
        );
        const awaitingApprovalNodeIds = computeAwaitingApprovalNodeIds(
          next,
          state.awaitingApprovalNodeIds,
        );
        return {
          taskBoard: next, awaitingApprovalNodeIds,
          approvalSelections: pruneApprovalSelections(state.approvalSelections, next),
        };
      }),
  };
}
