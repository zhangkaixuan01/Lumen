import { upsertClientActionList } from './runtimePayloads';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import { isRunTerminated, useChatStreamStore } from '@/store/useChatStreamStore';
import { type AgentStepItem, type FloatingAgentReplyState, type ReceptionMessage } from '@/types/canvas';
import { type RuntimeStoreState, type RuntimeActionContext } from './runtimeState';
import { isAgentActivelyWorking, hasPendingInteractiveAction } from './runtimeSelectors';
import { scheduleCursorFadeOut } from './runtimeSession';

type Actions = Pick<RuntimeStoreState,
  | 'startThreadStreaming'
  | 'appendStreamingThinking'
  | 'appendStreamingText'
  | 'resetStreamingStep'
  | 'upsertStreamingStep'
  | 'setStreamingWaitingGeneration'
  | 'attachSuggestionsToThread'
  | 'attachClientActionToThread'
  | 'clearThreadSuggestions'
  | 'finalizeThreadStreamMessage'
  | 'clearThreadStreaming'
  | 'markRunMessagesReverted'
  | 'patchRunChangesetSummary'
>;

export function createRuntimeStreamActions(context: RuntimeActionContext): Actions {
  const { set, get } = context;
  return {
    startThreadStreaming: (threadId, runId, opts) => {
      if (isRunTerminated(runId)) return;
      const chatStream = useChatStreamStore.getState();
      const prev = chatStream.streamingByThread[threadId];
      if (
        prev &&
        !opts?.resetForNewTurn &&
        (prev.runId === runId || (prev.runId === 'pending' && runId !== 'pending'))
      ) {
        if (prev.runId === 'pending' && runId && runId !== 'pending') {
          chatStream.setThreadStreaming(threadId, { ...prev, runId });
        }
      } else {
        chatStream.setThreadStreaming(threadId, {
          runId,
          thinking: '',
          text: '',
          steps: prev && prev.runId === runId ? prev.steps : [],
          startedAt: Date.now(),
          waitingGeneration: null,
        });
      }
      set((state) => {
        const nextConfs = state.pendingConfirmations.filter(
          (c) => c.status === 'pending' || c.status === 'executing' || c.threadId !== threadId,
        );
        return nextConfs.length !== state.pendingConfirmations.length
          ? { pendingConfirmations: nextConfs }
          : state;
      });
    },

    appendStreamingThinking: (threadId, runId, delta) => {
      useChatStreamStore.getState().appendStreamingThinking(threadId, runId, delta);
    },

    appendStreamingText: (threadId, runId, delta, newSegment = false) => {
      useChatStreamStore.getState().appendStreamingText(threadId, runId, delta, newSegment);
    },

    resetStreamingStep: (threadId, runId, textLen, thinkingLen) => {
      useChatStreamStore.getState().resetStreamingStep(threadId, runId, textLen, thinkingLen);
    },

    upsertStreamingStep: (threadId, runId, stepItem) => {
      useChatStreamStore.getState().upsertStreamingStep(threadId, runId, stepItem);
    },

    setStreamingWaitingGeneration: (threadId, runId, info) => {
      useChatStreamStore.getState().setStreamingWaitingGeneration(threadId, runId, info);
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

    attachSuggestionsToThread: (threadId, options, expectedRunId) => {
      const clean = options.map((o) => o.trim()).filter(Boolean).slice(0, 4);
      if (clean.length === 0) return;
      const chatStream = useChatStreamStore.getState();
      const curStream = chatStream.streamingByThread[threadId];
      if (curStream) {
        if (
          expectedRunId &&
          curStream.runId &&
          curStream.runId !== 'pending' &&
          curStream.runId !== expectedRunId
        ) {
          return;
        }
        if (expectedRunId && curStream.runId === 'pending' && isRunTerminated(expectedRunId)) {
          return;
        }
        chatStream.setThreadStreaming(threadId, {
          ...curStream,
          suggestions: clean,
        });
        return;
      }
      set((state) => {
        const list = state.messagesByThread[threadId];
        if (!list || list.length === 0) return state;
        const lastIdx = list.length - 1;
        const lastMsg = list[lastIdx];
        if (lastMsg.role !== 'assistant') return state;
        if (
          expectedRunId &&
          lastMsg.runId &&
          lastMsg.runId !== 'pending' &&
          lastMsg.runId !== expectedRunId
        ) {
          return state;
        }
        const nextList = [...list];
        nextList[lastIdx] = { ...lastMsg, suggestions: clean };
        const cardMatchesRun = Boolean(
          state.floatingAgentCard &&
            state.floatingAgentCard.threadId === threadId &&
            (!expectedRunId ||
              !state.floatingAgentCard.runId ||
              state.floatingAgentCard.runId === expectedRunId),
        );
        return {
          ...(cardMatchesRun && state.floatingAgentCard
            ? { floatingAgentCard: { ...state.floatingAgentCard, suggestions: clean } }
            : {}),
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: nextList,
          },
        };
      });
    },

    attachClientActionToThread: (threadId, action, expectedRunId) => {
      const isPureCanvas = !(getCanvasStoreState()?.receptionOpen ?? true);
      const isInteractiveCard = hasPendingInteractiveAction([action]);
      const chatStream = useChatStreamStore.getState();
      const curStream = chatStream.streamingByThread[threadId];
      if (curStream) {
        if (
          expectedRunId &&
          curStream.runId &&
          curStream.runId !== 'pending' &&
          curStream.runId !== expectedRunId
        ) {
          return;
        }
        if (expectedRunId && curStream.runId === 'pending' && isRunTerminated(expectedRunId)) {
          return;
        }
        const existing = curStream.clientActions ?? [];
        const nextStreamActions = upsertClientActionList(existing, action);
        chatStream.setThreadStreaming(threadId, {
          ...curStream,
          clientActions: nextStreamActions,
        });
        set((state) => {
          const cardMatchesRun = Boolean(
            state.floatingAgentCard &&
              state.floatingAgentCard.threadId === threadId &&
              (!expectedRunId ||
                !state.floatingAgentCard.runId ||
                state.floatingAgentCard.runId === expectedRunId),
          );
          const resolvedRunId =
            (curStream.runId && curStream.runId !== 'pending' ? curStream.runId : undefined) ??
            expectedRunId ??
            (cardMatchesRun ? state.floatingAgentCard?.runId : undefined);
          const nextFloating =
            isPureCanvas && isInteractiveCard
              ? {
                  ...(cardMatchesRun && state.floatingAgentCard
                    ? state.floatingAgentCard
                    : {
                        runId: resolvedRunId,
                        threadId,
                        content: curStream.text || '',
                      }),
                  runId: resolvedRunId,
                  threadId,
                  content:
                    curStream.text ||
                    (cardMatchesRun ? state.floatingAgentCard?.content : undefined) ||
                    '',
                  suggestions:
                    curStream.suggestions ??
                    (cardMatchesRun ? state.floatingAgentCard?.suggestions : undefined),
                  clientActions: upsertClientActionList(
                    cardMatchesRun && state.floatingAgentCard
                      ? (state.floatingAgentCard.clientActions ?? [])
                      : nextStreamActions,
                    action,
                  ),
                }
              : cardMatchesRun && state.floatingAgentCard
                ? {
                    ...state.floatingAgentCard,
                    clientActions: upsertClientActionList(
                      state.floatingAgentCard.clientActions ?? [],
                      action,
                    ),
                  }
                : undefined;
          return nextFloating !== undefined ? { floatingAgentCard: nextFloating } : state;
        });
        return;
      }
      set((state) => {
        const list = state.messagesByThread[threadId];
        if (!list || list.length === 0) return state;
        const lastIdx = list.length - 1;
        const lastMsg = list[lastIdx];
        if (lastMsg.role !== 'assistant') return state;
        if (
          expectedRunId &&
          lastMsg.runId &&
          lastMsg.runId !== 'pending' &&
          lastMsg.runId !== expectedRunId
        ) {
          return state;
        }
        const nextList = [...list];
        const existing = lastMsg.clientActions ?? [];
        const nextMsgActions = upsertClientActionList(existing, action);
        const updatedMsg = {
          ...lastMsg,
          clientActions: nextMsgActions,
        };
        nextList[lastIdx] = updatedMsg;

        const cardMatchesRun = Boolean(
          state.floatingAgentCard &&
            state.floatingAgentCard.threadId === threadId &&
            (!expectedRunId ||
              !state.floatingAgentCard.runId ||
              state.floatingAgentCard.runId === expectedRunId),
        );
        let nextFloating: FloatingAgentReplyState | undefined;
        if (cardMatchesRun && state.floatingAgentCard) {
          nextFloating = {
            ...state.floatingAgentCard,
            clientActions: upsertClientActionList(
              state.floatingAgentCard.clientActions ?? [],
              action,
            ),
          };
        } else if (isPureCanvas && isInteractiveCard && !updatedMsg.isError) {
          nextFloating = {
            runId: updatedMsg.runId ?? expectedRunId,
            threadId,
            content: updatedMsg.content || '',
            suggestions: updatedMsg.suggestions,
            clientActions: nextMsgActions,
            canRevert: Boolean(
              updatedMsg.runId &&
                updatedMsg.changesetSummary &&
                updatedMsg.changesetSummary.total > 0,
            ),
            changesetSummary: updatedMsg.changesetSummary,
            generationOutcomes: updatedMsg.generationOutcomes,
            reverted: updatedMsg.reverted,
          };
        }

        return {
          ...(nextFloating ? { floatingAgentCard: nextFloating } : {}),
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: nextList,
          },
        };
      });
    },

    clearThreadSuggestions: (threadId) =>
      set((state) => {
        const list = state.messagesByThread[threadId];
        if (!list || list.length === 0) return state;
        let changed = false;
        const nextList = list.map((m) => {
          if (m.suggestions && m.suggestions.length > 0) {
            changed = true;
            return { ...m, suggestions: undefined };
          }
          return m;
        });
        if (!changed) return state;
        return {
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: nextList,
          },
        };
      }),

    finalizeThreadStreamMessage: (threadId, msg) => {
      const chatStream = useChatStreamStore.getState();
      const rawStream = chatStream.streamingByThread[threadId];
      const explicitRunId =
        msg.runId && msg.runId !== 'pending' ? msg.runId : undefined;
      const streamMatchesRun = Boolean(
        rawStream &&
          (!explicitRunId ||
            !rawStream.runId ||
            rawStream.runId === explicitRunId ||
            (rawStream.runId === 'pending' && !isRunTerminated(explicitRunId))),
      );
      const stream = streamMatchesRun ? rawStream : undefined;
      if (stream) {
        chatStream.clearThreadStreaming(threadId, explicitRunId);
      }
      set((state) => {
        const streamRunId =
          stream?.runId && stream.runId !== 'pending' ? stream.runId : undefined;
        const runId = explicitRunId || streamRunId || undefined;
        const currentCost = runId ? state.runCostByRunId[runId] : undefined;
        const costFromRun = currentCost?.replyId && currentCost.replyId !== msg.id ? undefined : currentCost;

        const resolvedSteps: AgentStepItem[] | undefined =
          msg.steps && msg.steps.length > 0
            ? msg.steps
            : stream && stream.steps.length > 0
              ? stream.steps.map((s) =>
                  s.status === 'running' ? { ...s, status: 'done' as const } : s,
                )
              : undefined;

        const elapsedSec =
          msg.thinkingSeconds !== undefined
            ? msg.thinkingSeconds
            : stream
              ? Math.max(1, Math.round((Date.now() - stream.startedAt) / 1000))
              : undefined;

        const fromLiveStream = Boolean(stream || msg.fromLiveStream);

        const mergedMsg: ReceptionMessage = {
          ...msg,
          ...(fromLiveStream ? { fromLiveStream: true } : {}),
          runId,
          thinkingSeconds: elapsedSec,
          reasoning: msg.reasoning || (stream?.thinking ? stream.thinking : undefined),
          steps: resolvedSteps,
          suggestions:
            msg.suggestions && msg.suggestions.length > 0
              ? msg.suggestions
              : stream?.suggestions && stream.suggestions.length > 0
                ? stream.suggestions
                : undefined,
          clientActions:
            msg.clientActions && msg.clientActions.length > 0
              ? msg.clientActions
              : stream?.clientActions && stream.clientActions.length > 0
                ? stream.clientActions
                : undefined,
          costBasis: msg.costBasis ?? costFromRun?.costBasis,
          costCny: msg.costCny ?? costFromRun?.spentCny,
          costBreakdown: msg.costBreakdown ?? costFromRun?.breakdown,
          budgetCny: msg.budgetCny !== undefined ? msg.budgetCny : costFromRun?.budgetCny,
          hasUnpriced: msg.hasUnpriced ?? costFromRun?.hasUnpriced,
          ...(costFromRun?.reconciled ? {
            costCny: costFromRun.spentCny, costBreakdown: costFromRun.breakdown,
            costBasis: costFromRun.costBasis, budgetCny: costFromRun.budgetCny,
            hasUnpriced: costFromRun.hasUnpriced,
            generationOutcomes: costFromRun.generationOutcomes ?? msg.generationOutcomes,
          } : {}),
        };

        const existing = state.messagesByThread[threadId] ?? [];
        const dupIdx = existing.findIndex((m) => m.id === mergedMsg.id);
        if (dupIdx >= 0 && !mergedMsg.entityLinks && existing[dupIdx]?.entityLinks) {
          mergedMsg.entityLinks = existing[dupIdx].entityLinks;
        }
        const nextList =
          dupIdx >= 0
            ? existing.map((m, i) => (i === dupIdx ? mergedMsg : m))
            : [...existing, mergedMsg];

        return {
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: nextList,
          },
        };
      });
    },

    clearThreadStreaming: (threadId, expectedRunId) => {
      useChatStreamStore.getState().clearThreadStreaming(threadId, expectedRunId);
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

    markRunMessagesReverted: (runId, summary) =>
      set((state) => {
        if (!runId) return state;
        let anyChanged = false;
        const nextByThread: Record<string, ReceptionMessage[]> = {};
        for (const [tid, list] of Object.entries(state.messagesByThread)) {
          let listChanged = false;
          const nextList = list.map((m) => {
            if (m.runId === runId && (!m.reverted || (summary && !m.revertSummary))) {
              listChanged = true;
              anyChanged = true;
              return { ...m, reverted: true, revertSummary: summary ?? m.revertSummary };
            }
            return m;
          });
          nextByThread[tid] = listChanged ? nextList : list;
        }
        let confirmsChanged = false;
        const nextConfirms = state.pendingConfirmations.map((c) => {
          if (c.runId === runId && (c.status === 'pending' || c.status === 'executing')) {
            confirmsChanged = true;
            return { ...c, status: 'cancelled' as const };
          }
          return c;
        });
        const cardMatch =
          state.floatingAgentCard?.runId === runId && (!state.floatingAgentCard.reverted || !!summary);
        if (!anyChanged && !cardMatch && !confirmsChanged) return state;
        return {
          ...(anyChanged ? { messagesByThread: nextByThread } : {}),
          ...(confirmsChanged ? { pendingConfirmations: nextConfirms } : {}),
          ...(cardMatch && state.floatingAgentCard
            ? { floatingAgentCard: { ...state.floatingAgentCard, reverted: true, revertSummary: summary ?? state.floatingAgentCard.revertSummary } }
            : {}),
        };
      }),

    patchRunChangesetSummary: (runId, summary) =>
      set((state) => {
        if (!runId || !summary) return state;
        let anyChanged = false;
        let matchedThreadId = '';
        const nextByThread: Record<string, ReceptionMessage[]> = {};
        for (const [tid, list] of Object.entries(state.messagesByThread)) {
          let targetIdx = -1;
          for (let i = list.length - 1; i >= 0; i -= 1) {
            const m = list[i];
            if (m.role === 'assistant' && m.runId === runId) {
              targetIdx = i;
              break;
            }
          }
          if (targetIdx >= 0) {
            anyChanged = true;
            if (!matchedThreadId) matchedThreadId = tid;
            nextByThread[tid] = list.map((m, idx) =>
              idx === targetIdx
                ? {
                    ...m,
                    changesetSummary: summary,
                    ...(summary.total > 0 ? { reverted: false } : {}),
                  }
                : m,
            );
          } else {
            nextByThread[tid] = list;
          }
        }
        const canvasSnap = getCanvasStoreState();
        const isPureCanvasMode = !(canvasSnap?.receptionOpen ?? true);
        let nextFloatingCard: FloatingAgentReplyState | undefined;
        if (state.floatingAgentCard && state.floatingAgentCard.runId === runId) {
          if (
            summary.total > 0 ||
            state.floatingAgentCard.changesetSummary !== summary
          ) {
            nextFloatingCard = {
              ...state.floatingAgentCard,
              changesetSummary: summary,
              ...(summary.total > 0 ? { canRevert: true, reverted: false } : {}),
            };
          }
        } else if (summary.total > 0 && isPureCanvasMode && canvasSnap) {
          const confirmTid = state.pendingConfirmations.find(
            (c) => c.runId === runId && c.threadId,
          )?.threadId;
          const fallbackThread =
            canvasSnap.threads.find((th) => th.role === 'reception_desk') ?? canvasSnap.threads[0];
          const resolvedTid =
            matchedThreadId || confirmTid || canvasSnap.activeThreadId || fallbackThread?.id || '';
          nextFloatingCard = {
            runId,
            threadId: resolvedTid,
            content: '',
            canRevert: true,
            reverted: false,
            changesetSummary: summary,
          };
        }
        if (!anyChanged && !nextFloatingCard) return state;
        return {
          ...(anyChanged ? { messagesByThread: nextByThread } : {}),
          ...(nextFloatingCard ? { floatingAgentCard: nextFloatingCard } : {}),
        };
      }),
  };
}
