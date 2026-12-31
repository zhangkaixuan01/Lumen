import { withReconciledCost, withSettledTargets } from './runtimePayloads';
import { registerKnownStyleMeta, buildFallbackStyleRefs } from './styleReferences';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { type ReceptionMessage, type SelectedStyleRef, type TaskBoardItem } from '@/types/canvas';
import { type QueuedSteerItem, type RuntimeStoreState, type RuntimeActionContext } from './runtimeState';
import { isOptimisticUserMessage, resolveMcpWaitingSteps } from './runtimeSelectors';

type Actions = Pick<RuntimeStoreState,
  | 'upsertPendingConfirmation'
  | 'setConfirmingRequest'
  | 'setPendingConfirmationError'
  | 'resolvePendingConfirmation'
  | 'removePendingConfirmation'
  | 'setRunCost'
  | 'addQueuedSteer'
  | 'removeQueuedSteer'
  | 'consumeQueuedSteers'
  | 'clearQueuedSteers'
  | 'setThreadContextUsage'
>;

export function pruneApprovalSelections(
  selections: RuntimeStoreState['approvalSelections'],
  tasks: TaskBoardItem[],
) {
  if (!Object.keys(selections).length) return selections;
  const byId = new Map(tasks.map((task) => [task.id, task]));
  let next = selections;
  for (const [runId, entry] of Object.entries(selections)) {
    const skipped = new Map(entry.skipped);
    for (const [id, batchId] of skipped) {
      const task = byId.get(id);
      if (!task || (task.runId && task.runId !== runId) || (task.batchId ?? 1) !== batchId ||
        task.supersededUnapproved || ['completed', 'cancelled', 'failed'].includes(task.status)) {
        skipped.delete(id);
      }
    }
    if (skipped.size === entry.skipped.size) continue;
    if (next === selections) next = { ...selections };
    if (skipped.size) next[runId] = { ...entry, skipped };
    else delete next[runId];
  }
  return next;
}

export function createRuntimeApprovalActions(context: RuntimeActionContext): Actions {
  const { set, get } = context;
  return {
    upsertPendingConfirmation: (item) =>
      set((state) => {
        const idx = state.pendingConfirmations.findIndex((c) => c.requestId === item.requestId);
        if (idx >= 0) {
          const next = [...state.pendingConfirmations];
          next[idx] = { ...next[idx], ...item };
          return { pendingConfirmations: next };
        }
        return { pendingConfirmations: [...state.pendingConfirmations, item] };
      }),

    setConfirmingRequest: (requestId, busy) =>
      set((state) => {
        if (!requestId) return state;
        if (busy) {
          if (state.confirmingRequestIds[requestId]) return state;
          return {
            confirmingRequestIds: { ...state.confirmingRequestIds, [requestId]: true },
          };
        }
        if (!state.confirmingRequestIds[requestId]) return state;
        const next = { ...state.confirmingRequestIds };
        delete next[requestId];
        return { confirmingRequestIds: next };
      }),

    setPendingConfirmationError: (requestId, errorMsg) =>
      set((state) => {
        if (!requestId) return state;
        let changed = false;
        const cleanErr =
          typeof errorMsg === 'string' && errorMsg.trim() ? errorMsg.trim() : undefined;
        const next = state.pendingConfirmations.map((c) => {
          if (c.requestId !== requestId) return c;
          if (c.status !== 'pending' && c.status !== 'executing') return c;
          if (c.status === 'pending' && c.lastError === cleanErr) return c;
          changed = true;
          return {
            ...c,
            status: 'pending' as const,
            lastError: cleanErr,
          };
        });
        const hadConfirming = Boolean(state.confirmingRequestIds[requestId]);
        if (!changed && !hadConfirming) return state;
        const nextConfirming = hadConfirming
          ? (() => {
              const copy = { ...state.confirmingRequestIds };
              delete copy[requestId];
              return copy;
            })()
          : state.confirmingRequestIds;
        return {
          ...(changed ? { pendingConfirmations: next } : {}),
          ...(hadConfirming ? { confirmingRequestIds: nextConfirming } : {}),
        };
      }),

    resolvePendingConfirmation: (requestId, approved, opts) => {
      const preTarget = get().pendingConfirmations.find((c) => c.requestId === requestId);
      const wasUnresolved =
        preTarget?.status === 'pending' || preTarget?.status === 'executing';
      const isApproved = approved && !opts?.cancelled;

      if (wasUnresolved && preTarget?.kind === 'mcp_tool_call' && preTarget.runId) {
        const chatStream = useChatStreamStore.getState();
        for (const [tid, stream] of Object.entries(chatStream.streamingByThread)) {
          if (stream.runId === preTarget.runId && stream.steps.length > 0) {
            const nextStreamSteps = resolveMcpWaitingSteps(
              stream.steps,
              preTarget,
              isApproved,
            );
            if (nextStreamSteps) {
              chatStream.setThreadStreaming(tid, {
                ...stream,
                steps: nextStreamSteps,
              });
              break;
            }
          }
        }
      }

      set((state) => {
        const targetConf = state.pendingConfirmations.find((c) => c.requestId === requestId);
        const shouldSyncMcpStep =
          (targetConf?.status === 'pending' || targetConf?.status === 'executing') &&
          targetConf.kind === 'mcp_tool_call' &&
          Boolean(targetConf.runId);

        let nextMessagesByThread: Record<string, ReceptionMessage[]> | undefined;
        if (shouldSyncMcpStep && targetConf) {
          let anyThreadChanged = false;
          let stepUpdated = false;
          const draftByThread: Record<string, ReceptionMessage[]> = {};
          for (const [tid, list] of Object.entries(state.messagesByThread)) {
            if (stepUpdated) {
              draftByThread[tid] = list;
              continue;
            }
            let threadChanged = false;
            const nextList = list.map((msg) => {
              if (
                !stepUpdated &&
                msg.role === 'assistant' &&
                msg.runId === targetConf.runId &&
                Array.isArray(msg.steps) &&
                msg.steps.length > 0
              ) {
                const updatedSteps = resolveMcpWaitingSteps(
                  msg.steps,
                  targetConf,
                  isApproved,
                );
                if (updatedSteps) {
                  stepUpdated = true;
                  threadChanged = true;
                  anyThreadChanged = true;
                  return { ...msg, steps: updatedSteps };
                }
              }
              return msg;
            });
            draftByThread[tid] = threadChanged ? nextList : list;
          }
          if (anyThreadChanged) {
            nextMessagesByThread = draftByThread;
          }
        }

        const cleanResultPreview =
          typeof opts?.resultPreview === 'string' && opts.resultPreview.trim()
            ? opts.resultPreview.trim()
            : undefined;
        const cleanMediaUrls =
          Array.isArray(opts?.mediaUrls) && opts.mediaUrls.length > 0
            ? opts.mediaUrls.map((u) => String(u ?? '').trim()).filter(Boolean)
            : undefined;
        const nextConfirming = state.confirmingRequestIds[requestId]
          ? (() => {
              const copy = { ...state.confirmingRequestIds };
              delete copy[requestId];
              return copy;
            })()
          : state.confirmingRequestIds;
        return {
          confirmingRequestIds: nextConfirming,
          ...(nextMessagesByThread ? { messagesByThread: nextMessagesByThread } : {}),
          pendingConfirmations: state.pendingConfirmations.map((c) =>
            c.requestId === requestId
              ? {
                  ...c,
                  status: opts?.cancelled ? 'cancelled' : approved ? 'approved' : 'rejected',
                  lastError: undefined,
                  ...(cleanResultPreview !== undefined ? { resultPreview: cleanResultPreview } : {}),
                  ...(cleanMediaUrls !== undefined ? { mediaUrls: cleanMediaUrls } : {}),
                }
              : c,
          ),
        };
      });
    },

    removePendingConfirmation: (requestId) =>
      set((state) => {
        const nextConfirming = state.confirmingRequestIds[requestId]
          ? (() => {
              const copy = { ...state.confirmingRequestIds };
              delete copy[requestId];
              return copy;
            })()
          : state.confirmingRequestIds;
        return {
          confirmingRequestIds: nextConfirming,
          pendingConfirmations: state.pendingConfirmations.filter((c) => c.requestId !== requestId),
        };
      }),

    setRunCost: (runId, cost) =>
      set((state) => {
        const previous = state.runCostByRunId[runId];
        if (previous?.reconciled && !cost.reconciled) return state;
        if (previous?.reconciled && previous.replyId === cost.replyId) {
          // A subsequent billing-only adjustment may omit the delivery fields.
          cost = {
            ...cost,
            settledNodeIds: cost.settledNodeIds?.length ? cost.settledNodeIds : previous.settledNodeIds,
            settledNodeVersions: cost.settledNodeVersions ?? previous.settledNodeVersions,
            generationOutcomes: cost.generationOutcomes ?? previous.generationOutcomes,
          };
        }
        const runCostByRunId = { ...state.runCostByRunId, [runId]: cost };
        if (!cost.reconciled) return { runCostByRunId };
        // Background generation can finish after the thread has closed its stream.
        // Reconcile the owning receipt, without replacing a newer run or reviving a dismissed one.
        const banner = state.composerBanner;
        const card = state.floatingAgentCard;
        const outcomes = cost.generationOutcomes;
        const failed = outcomes?.failed
          ? state.taskBoard.find(t => t.runId === runId && !t.supersededUnapproved && !t.awaitingApproval &&
              t.status === 'failed' && t.targetNodeId)?.targetNodeId
          : undefined;
        const target = failed ?? cost.settledNodeIds?.at(-1);
        const receipts = {
          runCostByRunId,
          ...(outcomes && banner?.kind === 'completed' && banner.runId === runId ? {
            composerBanner: { ...banner, generationOutcomes: outcomes, nodeId: target ?? banner.nodeId,
              failureTarget: Boolean(failed) },
          } : {}),
          ...(card?.runId === runId && (!card.replyId || !cost.replyId || card.replyId === cost.replyId) ? {
            floatingAgentCard: {
              ...card, generationOutcomes: outcomes ?? card.generationOutcomes, lastNodeId: target ?? card.lastNodeId,
              changesetSummary: withSettledTargets(card.changesetSummary, cost),
            },
          } : {}),
        };
        for (const [thread, messages] of Object.entries(state.messagesByThread)) {
          let idx = messages.length - 1;
          while (idx >= 0 && (!['assistant', 'system_stopped'].includes(messages[idx].role) || messages[idx].runId !== runId ||
            (cost.replyId && messages[idx].id !== cost.replyId))) idx--;
          if (idx < 0) continue;
          const updated = messages.slice();
          updated[idx] = withReconciledCost(messages[idx], cost);
          return { ...receipts, messagesByThread: { ...state.messagesByThread, [thread]: updated } };
        }
        return receipts;
      }),

    addQueuedSteer: (steer) =>
      set((state) => {
        if (steer.styleRefs && steer.styleRefs.length > 0) {
          registerKnownStyleMeta(steer.styleRefs);
        }
        // Reconcile optimistic client user bubble ID (`msg_...`) to server steer message_id in FIFO order
        let nextMessagesByThread = state.messagesByThread;
        let matchedStyleRefs: SelectedStyleRef[] | undefined = steer.styleRefs;
        let matchedStyleIds: string[] | undefined = steer.styleCardIds;
        let matchedStyleTitles: string[] | undefined = steer.styleTitles;

        if (steer.threadId && steer.id && !steer.id.startsWith('steer_')) {
          const list = state.messagesByThread[steer.threadId];
          if (list && list.length > 0) {
            const existingExact = list.find((m) => m.id === steer.id);
            if (existingExact) {
              matchedStyleRefs = matchedStyleRefs ?? existingExact.styleRefs;
              matchedStyleIds = matchedStyleIds ?? existingExact.styleCardIds;
              matchedStyleTitles = matchedStyleTitles ?? existingExact.styleTitles;
            } else {
              const cleanContent = steer.content.trim();
              const hasExplicitSteerStyleIds =
                steer.styleCardIds !== undefined && steer.styleCardIds.length > 0;
              const targetStyleSig = (steer.styleCardIds ?? []).join(',');
              let matchIdx = -1;
              for (let i = 0; i < list.length; i += 1) {
                const candidate = list[i];
                if (
                  isOptimisticUserMessage(candidate) &&
                  candidate.content.trim() === cleanContent &&
                  (candidate.styleCardIds ?? []).join(',') === targetStyleSig
                ) {
                  matchIdx = i;
                  break;
                }
              }
              if (matchIdx < 0 && !hasExplicitSteerStyleIds) {
                for (let i = 0; i < list.length; i += 1) {
                  const candidate = list[i];
                  if (
                    isOptimisticUserMessage(candidate) &&
                    candidate.content.trim() === cleanContent
                  ) {
                    matchIdx = i;
                    break;
                  }
                }
              }
              if (matchIdx >= 0) {
                const matchedCand = list[matchIdx];
                matchedStyleRefs = matchedStyleRefs ?? matchedCand.styleRefs;
                matchedStyleIds = matchedStyleIds ?? matchedCand.styleCardIds;
                matchedStyleTitles = matchedStyleTitles ?? matchedCand.styleTitles;
                nextMessagesByThread = {
                  ...state.messagesByThread,
                  [steer.threadId]: list.map((m, idx) =>
                    idx === matchIdx ? { ...m, id: steer.id, isOptimistic: false } : m,
                  ),
                };
              }
            }
          }
        }

        if (matchedStyleRefs && matchedStyleRefs.length > 0) {
          registerKnownStyleMeta(matchedStyleRefs);
        }
        const resolvedStyleRefs =
          matchedStyleRefs && matchedStyleRefs.length > 0
            ? matchedStyleRefs
            : buildFallbackStyleRefs(matchedStyleIds, matchedStyleTitles);
        const enrichedSteer: QueuedSteerItem = {
          ...steer,
          ...(resolvedStyleRefs.length > 0 ? { styleRefs: resolvedStyleRefs } : {}),
          ...(matchedStyleIds && matchedStyleIds.length > 0
            ? { styleCardIds: matchedStyleIds }
            : {}),
          ...(matchedStyleTitles && matchedStyleTitles.length > 0
            ? { styleTitles: matchedStyleTitles }
            : {}),
        };
        const nextSteers = state.queuedSteers.some((s) => s.id === steer.id)
          ? state.queuedSteers
          : [...state.queuedSteers, enrichedSteer];

        if (nextSteers === state.queuedSteers && nextMessagesByThread === state.messagesByThread) {
          return state;
        }
        return {
          queuedSteers: nextSteers,
          ...(nextMessagesByThread !== state.messagesByThread
            ? { messagesByThread: nextMessagesByThread }
            : {}),
        };
      }),

    removeQueuedSteer: (messageId, opts) =>
      set((state) => {
        if (!messageId) return state;
        const matchedSteer = state.queuedSteers.find((s) => s.id === messageId);
        const nextSteers = state.queuedSteers.filter((s) => s.id !== messageId);
        if (opts?.keepMessageBubble) {
          return nextSteers.length === state.queuedSteers.length
            ? state
            : { queuedSteers: nextSteers };
        }
        const targetTid = opts?.threadId ?? matchedSteer?.threadId ?? null;
        const rawFallbackStyleIds = opts?.styleCardIds ?? matchedSteer?.styleCardIds;
        const cleanFallbackStyleIds = Array.isArray(rawFallbackStyleIds)
          ? rawFallbackStyleIds.map((s) => String(s ?? '').trim()).filter(Boolean)
          : [];
        const hasExplicitStyleIds = cleanFallbackStyleIds.length > 0;
        const targetStyleSig = cleanFallbackStyleIds.join(',');
        const hasFallbackHint =
          opts?.content !== undefined ||
          matchedSteer?.content !== undefined ||
          hasExplicitStyleIds;
        const fallbackContent = (opts?.content ?? matchedSteer?.content ?? '').trim();

        let messagesChanged = false;
        const nextMessagesByThread: Record<string, ReceptionMessage[]> = {
          ...state.messagesByThread,
        };

        const removeFromList = (tid: string) => {
          const list = nextMessagesByThread[tid];
          if (!list || list.length === 0) return;
          const exactIdx = list.findIndex((m) => m.id === messageId);
          if (exactIdx >= 0) {
            nextMessagesByThread[tid] = list.filter((_, i) => i !== exactIdx);
            messagesChanged = true;
            return;
          }
          if (hasFallbackHint) {
            for (let i = 0; i < list.length; i += 1) {
              const candidate = list[i];
              if (
                isOptimisticUserMessage(candidate) &&
                candidate.content.trim() === fallbackContent &&
                (candidate.styleCardIds ?? []).join(',') === targetStyleSig
              ) {
                nextMessagesByThread[tid] = list.filter((_, idx) => idx !== i);
                messagesChanged = true;
                return;
              }
            }
            if (!hasExplicitStyleIds) {
              for (let i = 0; i < list.length; i += 1) {
                const candidate = list[i];
                if (
                  isOptimisticUserMessage(candidate) &&
                  candidate.content.trim() === fallbackContent
                ) {
                  nextMessagesByThread[tid] = list.filter((_, idx) => idx !== i);
                  messagesChanged = true;
                  return;
                }
              }
            }
          }
        };

        if (targetTid && targetTid in nextMessagesByThread) {
          removeFromList(targetTid);
        } else {
          for (const tid of Object.keys(nextMessagesByThread)) {
            removeFromList(tid);
            if (messagesChanged) break;
          }
        }

        if (nextSteers.length === state.queuedSteers.length && !messagesChanged) {
          return state;
        }
        return {
          queuedSteers: nextSteers,
          ...(messagesChanged ? { messagesByThread: nextMessagesByThread } : {}),
        };
      }),

    consumeQueuedSteers: ({ runId, threadId, messageIds }) =>
      set((state) => {
        if (state.queuedSteers.length === 0) return state;
        if (Array.isArray(messageIds) && messageIds.length > 0) {
          const consumedSet = new Set(messageIds.map(String).filter(Boolean));
          if (consumedSet.size === 0) return state;
          const next = state.queuedSteers.filter((s) => !consumedSet.has(s.id));
          return next.length !== state.queuedSteers.length ? { queuedSteers: next } : state;
        }
        if (runId) {
          const next = state.queuedSteers.filter((s) => s.runId !== runId);
          return next.length !== state.queuedSteers.length ? { queuedSteers: next } : state;
        }
        if (threadId) {
          const next = state.queuedSteers.filter(
            (s) => Boolean(s.threadId) && s.threadId !== threadId,
          );
          return next.length !== state.queuedSteers.length ? { queuedSteers: next } : state;
        }
        return state;
      }),

    clearQueuedSteers: (threadId) =>
      set((state) => {
        if (state.queuedSteers.length === 0) return state;
        if (!threadId) return { queuedSteers: [] };
        const next = state.queuedSteers.filter(
          (s) => Boolean(s.threadId) && s.threadId !== threadId,
        );
        return next.length !== state.queuedSteers.length ? { queuedSteers: next } : state;
      }),

    setThreadContextUsage: (threadId, usage) =>
      set((state) => ({
        threadContextUsage: {
          ...state.threadContextUsage,
          [threadId]: usage,
        },
      })),
  };
}
