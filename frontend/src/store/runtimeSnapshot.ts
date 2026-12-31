import { mergeStepSnapshot } from './agentSteps';
import { pruneApprovalSelections } from './runtimeApprovalActions';
import { liveProgress, taskStart } from '@/lib/taskProgress';
import {
  registerKnownStyleMeta,
  normalizePairedStyleIdsAndTitles,
  buildFallbackStyleRefs,
} from './styleReferences';
import {
  parseAgentStep,
  parseConfirmItem,
  parseCostState,
  parseClientAction,
  dedupeClientActions,
  parseThreadContextUsage,
  parseServerThreadMessage,
} from './runtimePayloads';
import type { RuntimeActiveRunSnapshot } from '@/lib/api';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import {
  clearTerminatedRunIds,
  isRunTerminated,
  type StreamingThreadState,
  unmarkRunTerminated,
  useChatStreamStore,
} from '@/store/useChatStreamStore';
import {
  type AgentClientAction,
  type AgentConfirmItem,
  type AgentCostState,
  type AgentStepItem,
  type FloatingAgentReplyState,
  type NodeModality,
  type ProductionBibleData,
  type ReceptionMessage,
  type TaskBoardItem,
  type ThreadContextUsage,
} from '@/types/canvas';
import {
  type NodeRuntimeInfo,
  type QueuedSteerItem,
  type ComposerBanner,
  type RuntimeStoreState,
  type RuntimeActionContext,
} from './runtimeState';
import {
  isLiveRunStatus,
  isOptimisticUserMessage,
  hasPendingInteractiveAction,
  computeAwaitingApprovalNodeIds,
  isNodeRuntimeEqual,
  isReceptionMessageStructurallySame,
  compareStreamIds,
  assignTaskBoardBatchIds,
} from './runtimeSelectors';
import {
  runtimeBag,
  clearAllFlashTimers,
  clearCollabExpiryTimer,
  clearCursorFadeTimer,
} from './runtimeSession';

type Actions = Pick<RuntimeStoreState, 'hydrateFromSnapshot'>;

export function createRuntimeSnapshot(context: RuntimeActionContext): Actions {
  const { set } = context;
  return {
    hydrateFromSnapshot: (snapshot, initialNodeStatuses, opts) => {
      const preserveTransientUi = Boolean(opts?.preserveTransientUi);
      if (!preserveTransientUi) {
        clearTerminatedRunIds();
        runtimeBag.editRevision = snapshot.edit_revision ?? 0;
        runtimeBag.pendingLaunchCancellations.clear();
        clearCollabExpiryTimer();
        clearAllFlashTimers();
      }
      const prevStreamingByThread = useChatStreamStore.getState().streamingByThread;
      let nextStreamingToCommit: Record<string, StreamingThreadState> = {};

      set((prevState) => {
        const revertedRunIds = new Set<string>();
        if (snapshot.latest_run?.reverted && snapshot.latest_run.id) {
          revertedRunIds.add(snapshot.latest_run.id);
        }
        const runIdToThreadId = new Map<string, string>();
        if (snapshot.latest_run?.id && snapshot.latest_run.thread_id) {
          runIdToThreadId.set(snapshot.latest_run.id, snapshot.latest_run.thread_id);
        }

        // First pass: collect reverted run IDs and runId -> threadId mapping across threads
        const latestMetaByThread = new Map<string, Record<string, unknown>>();
        const latestCompactionByThread = new Map<
          string,
          { count: number; summary?: string }
        >();
        for (const [tid, list] of Object.entries(snapshot.messages_by_thread || {})) {
          let seenCompactions = 0;
          let lastSummary: string | undefined;
          for (const m of list ?? []) {
            const meta = (m.metadata_json && typeof m.metadata_json === 'object'
              ? m.metadata_json
              : {}) as Record<string, unknown>;
            if (typeof meta.run_id === 'string' && meta.run_id) {
              runIdToThreadId.set(meta.run_id, m.thread_id || tid);
              if (meta.reverted) {
                revertedRunIds.add(meta.run_id);
              }
            }
            if (m.sender_role === 'system_compacted') {
              seenCompactions += 1;
              const sum =
                typeof meta.summary === 'string' && meta.summary.trim()
                  ? meta.summary.trim()
                  : typeof meta.summary_preview === 'string' && meta.summary_preview.trim()
                    ? meta.summary_preview.trim()
                    : undefined;
              if (sum) lastSummary = sum;
              const metaCount =
                typeof meta.compacted_count === 'number' ? meta.compacted_count : seenCompactions;
              latestCompactionByThread.set(tid, {
                count: Math.max(seenCompactions, metaCount),
                summary: lastSummary,
              });
            } else if (m.sender_role !== 'user' && m.sender_role !== 'system_stopped') {
              latestMetaByThread.set(tid, meta);
            }
          }
        }

        const fallbackThread =
          (snapshot.threads ?? []).find((th) => th.role === 'reception_desk') ??
          (snapshot.threads ?? [])[0];
        const fallbackThreadId = fallbackThread?.id ?? '';

        const prevTaskById = new Map<string, TaskBoardItem>();
        if (preserveTransientUi) {
          for (const pt of prevState.taskBoard) {
            prevTaskById.set(pt.id, pt);
          }
        }

        const gracefulLandingNodeIds = new Set<string>();
        const rawTaskBoard: TaskBoardItem[] = (snapshot.tasks || []).map((t) => {
          if (t.run_id && t.thread_id && !runIdToThreadId.has(t.run_id)) {
            runIdToThreadId.set(t.run_id, t.thread_id);
          }
          const isLiveStatus = t.status === 'running' || t.status === 'ready';
          const isTaskGracefulLanding = isLiveStatus && Boolean(t.graceful_landing);
          if (isTaskGracefulLanding && t.target_node_id) {
            gracefulLandingNodeIds.add(t.target_node_id);
          }
          const rawModality = t.modality;
          const modality: NodeModality | undefined =
            rawModality === 'text' ||
            rawModality === 'image' ||
            rawModality === 'video' ||
            rawModality === 'audio'
              ? rawModality
              : undefined;
          const prevTask = prevTaskById.get(t.id);
          const snapStage =
            typeof t.stage === 'string' && t.stage.trim()
              ? t.stage.trim()
              : typeof t.status_message === 'string' && t.status_message.trim()
                ? t.status_message.trim()
                : undefined;
          const snapStatusMsg =
            typeof t.status_message === 'string' && t.status_message.trim()
              ? t.status_message.trim()
              : snapStage;
          const resolvedStage = isLiveStatus ? (snapStage ?? prevTask?.stage) : undefined;
          const resolvedStatusMsg = isLiveStatus
            ? (snapStatusMsg ?? prevTask?.statusMessage)
            : undefined;
          const resolvedStartedAt = isLiveStatus
            ? taskStart(t.started_at, prevTask?.startedAt)
            : undefined;
          return {
            id: t.id,
            runId: t.run_id,
            title: t.title,
            agentColor: t.agent_color,
            threadId: t.thread_id,
            targetNodeId: t.target_node_id,
            status: t.status as TaskBoardItem['status'],
            progress: isLiveStatus
              ? liveProgress(t.progress, prevTask?.status === 'running' || prevTask?.status === 'ready'
                ? prevTask.progress : undefined)
              : t.progress,
            awaitingApproval: t.status === 'pending' && Boolean(t.awaiting_approval),
            ...(t.status === 'pending' && t.awaiting_approval && (!prevTask || prevTask.restoredApproval)
              ? { restoredApproval: true } : {}),
            ...(t.superseded_unapproved ? { supersededUnapproved: true } : {}),
            gracefulLanding: isTaskGracefulLanding,
            estimatedCny: typeof t.estimated_cny === 'number' ? t.estimated_cny : undefined,
            modality,
            modelSpec: typeof t.model_spec === 'string' && t.model_spec ? t.model_spec : undefined,
            params:
              typeof t.params === 'object' && t.params !== null
                ? (t.params as Record<string, unknown>)
                : undefined,
            dependsOn: Array.isArray(t.depends_on) ? t.depends_on.map(String) : undefined,
            ...(resolvedStage ? { stage: resolvedStage } : {}),
            ...(resolvedStatusMsg ? { statusMessage: resolvedStatusMsg } : {}),
            ...(resolvedStartedAt ? { startedAt: resolvedStartedAt } : {}),
            ...(prevTask?.batchId !== undefined ? { batchId: prevTask.batchId } : {}),
          };
        });
        const taskBoard = assignTaskBoardBatchIds(rawTaskBoard);

        const activeRunsMap = new Map<string, RuntimeActiveRunSnapshot>();
        if (Array.isArray(snapshot.active_runs)) {
          for (const ar of snapshot.active_runs) {
            if (ar && ar.id) activeRunsMap.set(ar.id, ar);
          }
        }
        if (snapshot.active_run?.id && !activeRunsMap.has(snapshot.active_run.id)) {
          activeRunsMap.set(snapshot.active_run.id, snapshot.active_run);
        }
        const activeRunsList = Array.from(activeRunsMap.values());

        const nextActiveRuns: Record<
          string,
          { runId: string; status: string; approvalPlanNote?: string }
        > = {};
        const runCostByRunId: Record<string, AgentCostState> = {};
        const queuedSteers: QueuedSteerItem[] = [];
        const seenSteerIds = new Set<string>();
        const streamingByThread: Record<string, StreamingThreadState> = {};

        for (const ar of activeRunsList) {
          const targetTid = ar.thread_id || runIdToThreadId.get(ar.id) || fallbackThreadId;
          if (targetTid) {
            runIdToThreadId.set(ar.id, targetTid);
          }
          if (ar.id && ar.cost) {
            const parsedCost = parseCostState(ar.cost);
            if (parsedCost) {
              runCostByRunId[ar.id] = parsedCost;
            }
          }
          if (Array.isArray(ar.queued_steers)) {
            ar.queued_steers.forEach((s, idx) => {
              if (!s || typeof s.content !== 'string') return;
              const { styleCardIds: sIds, styleTitles: sTitles } =
                normalizePairedStyleIdsAndTitles(s.style_card_ids, s.style_titles, 3);
              if (!s.content.trim() && sIds.length === 0) return;
              const sid = String(s.id ?? s.message_id ?? `steer_${ar.id}_${idx}`);
              if (seenSteerIds.has(sid)) return;
              seenSteerIds.add(sid);
              const prevSteer = prevState.queuedSteers.find((ps) => ps.id === sid);
              if (prevSteer?.styleRefs && prevSteer.styleRefs.length > 0) {
                registerKnownStyleMeta(prevSteer.styleRefs);
              }
              const prevRefsMatch =
                Boolean(prevSteer?.styleRefs && prevSteer.styleRefs.length === sIds.length) &&
                sIds.length > 0 &&
                prevSteer!.styleRefs!.every((r, rIdx) => r.style_id === sIds[rIdx]);
              const resolvedRefs = prevRefsMatch
                ? prevSteer!.styleRefs!
                : buildFallbackStyleRefs(sIds, sTitles);
              queuedSteers.push({
                id: sid,
                content: s.content,
                threadId: s.thread_id ?? (targetTid || null),
                runId: ar.id,
                ...(resolvedRefs.length > 0 ? { styleRefs: resolvedRefs } : {}),
                ...(sIds.length > 0 ? { styleCardIds: sIds } : {}),
                ...(sTitles.length > 0 ? { styleTitles: sTitles } : {}),
              });
            });
          }

          if (isLiveRunStatus(ar.status) && targetTid) {
            if (preserveTransientUi && isRunTerminated(ar.id)) {
              continue;
            }
            if (!preserveTransientUi) {
              unmarkRunTerminated(ar.id);
            }
            const snapApprovalNote =
              ar.status === 'waiting_approval' &&
              typeof ar.approval_plan_note === 'string' &&
              ar.approval_plan_note.trim()
                ? ar.approval_plan_note.trim()
                : undefined;
            nextActiveRuns[targetTid] = {
              runId: ar.id,
              status: ar.status,
              ...(snapApprovalNote ? { approvalPlanNote: snapApprovalNote } : {}),
            };
            const steps = Array.isArray(ar.steps)
              ? ar.steps
                  .map((s, idx) => parseAgentStep(s, idx + 1))
                  .filter((x): x is AgentStepItem => Boolean(x))
              : [];
            const rawWaitTitles = ar.pending_titles ?? ar.waiting_titles ?? [];
            const waitTitles = Array.isArray(rawWaitTitles) ? rawWaitTitles.map(String) : [];
            const waitTaskIds = Array.isArray(ar.pending_task_ids)
              ? ar.pending_task_ids.map(String)
              : [];
            const liveClientActions = Array.isArray(ar.client_actions)
              ? dedupeClientActions(
                  ar.client_actions
                    .map((a) => parseClientAction(a))
                    .filter((x): x is AgentClientAction => Boolean(x)),
                )
              : undefined;
            const liveSuggestions = Array.isArray(ar.suggestions)
              ? ar.suggestions
                  .map((x) => (typeof x === 'string' ? x.trim() : ''))
                  .filter(Boolean)
                  .slice(0, 4)
              : undefined;
            const prevStream = preserveTransientUi ? prevStreamingByThread[targetTid] : undefined;
            const sameRun = Boolean(prevStream && prevStream.runId === ar.id);
            const snapThinking = typeof ar.partial_thinking === 'string' ? ar.partial_thinking : '';
            const snapText = typeof ar.partial_text === 'string' ? ar.partial_text : '';
            const mergedThinking =
              sameRun && prevStream && prevStream.thinking.length > snapThinking.length
                ? prevStream.thinking
                : snapThinking;
            const mergedText =
              sameRun && prevStream && prevStream.text.length > snapText.length
                ? prevStream.text
                : snapText;
            const mergedSteps =
              sameRun && prevStream
                ? mergeStepSnapshot(prevStream.steps, steps)
                : steps;
            const nextWaitGen =
              ar.status === 'waiting_generation'
                ? {
                    pendingTaskIds: waitTaskIds,
                    titles: waitTitles,
                  }
                : null;
            const nextClientActions =
              liveClientActions && liveClientActions.length > 0
                ? liveClientActions
                : sameRun && prevStream?.clientActions && prevStream.clientActions.length > 0
                  ? prevStream.clientActions
                  : undefined;
            const nextSuggestions =
              liveSuggestions && liveSuggestions.length > 0
                ? liveSuggestions
                : sameRun && prevStream?.suggestions && prevStream.suggestions.length > 0
                  ? prevStream.suggestions
                  : undefined;

            const canReusePrevStream =
              sameRun &&
              prevStream &&
              prevStream.thinking === mergedThinking &&
              prevStream.text === mergedText &&
              prevStream.steps === mergedSteps &&
              (prevStream.clientActions?.length ?? 0) === (nextClientActions?.length ?? 0) &&
              (prevStream.suggestions?.length ?? 0) === (nextSuggestions?.length ?? 0) &&
              Boolean(prevStream.waitingGeneration) === Boolean(nextWaitGen) &&
              (prevStream.waitingGeneration?.pendingTaskIds.length ?? 0) ===
                (nextWaitGen?.pendingTaskIds.length ?? 0);

            streamingByThread[targetTid] = canReusePrevStream
              ? prevStream
              : {
                  runId: ar.id,
                  thinking: mergedThinking,
                  text: mergedText,
                  steps: mergedSteps,
                  startedAt: sameRun && prevStream ? prevStream.startedAt : Date.now(),
                  ...(nextClientActions ? { clientActions: nextClientActions } : {}),
                  ...(nextSuggestions ? { suggestions: nextSuggestions } : {}),
                  waitingGeneration: nextWaitGen,
                };
          }
        }

        if (preserveTransientUi) {
          const nowMs = Date.now();
          const validThreadIds = new Set((snapshot.threads ?? []).map((th) => th.id));
          for (const [tid, prevStream] of Object.entries(prevStreamingByThread)) {
            if (
              !streamingByThread[tid] &&
              !nextActiveRuns[tid] &&
              prevStream.runId === 'pending' &&
              nowMs - prevStream.startedAt < 30_000 &&
              (validThreadIds.size === 0 || validThreadIds.has(tid))
            ) {
              streamingByThread[tid] = prevStream;
            }
          }
        }

        nextStreamingToCommit = streamingByThread;
        const activeRunsByThread = nextActiveRuns;

        const rawHasMoreMap = snapshot.messages_has_more_by_thread ?? undefined;
        const rawOldestIdMap = snapshot.messages_oldest_id_by_thread ?? undefined;
        const messagesHasMoreByThread: Record<string, boolean> = {};
        const messagesOldestIdByThread: Record<string, string | null> = {};

        const messagesByThreadDraft: Record<string, ReceptionMessage[]> = {};
        for (const [tid, list] of Object.entries(snapshot.messages_by_thread || {})) {
          const hasLiveRunForThread = Boolean(nextActiveRuns[tid]);
          const prevListForThread = prevState.messagesByThread[tid];
          const prevById = new Map<string, ReceptionMessage>();
          if (prevListForThread) {
            for (const pm of prevListForThread) {
              prevById.set(pm.id, pm);
            }
          }
          messagesByThreadDraft[tid] = (list ?? []).map((m) => {
            const nextMsg = parseServerThreadMessage(m, {
              hasLiveRunForThread,
              revertedRunIds,
            });
            const prevMsg = prevById.get(nextMsg.id);
            if (prevMsg?.styleRefs && prevMsg.styleRefs.length > 0) {
              registerKnownStyleMeta(prevMsg.styleRefs);
            }
            const resolvedMsgStyleRefs =
              nextMsg.styleRefs ??
              prevMsg?.styleRefs ??
              (nextMsg.styleCardIds
                ? buildFallbackStyleRefs(nextMsg.styleCardIds, nextMsg.styleTitles)
                : undefined);
            const mergedMsg: ReceptionMessage = prevMsg
              ? {
                  ...nextMsg,
                  selectedNodeIds: nextMsg.selectedNodeIds ?? prevMsg.selectedNodeIds,
                  focusedNodeIds: nextMsg.focusedNodeIds ?? prevMsg.focusedNodeIds,
                  ...(resolvedMsgStyleRefs && resolvedMsgStyleRefs.length > 0
                    ? { styleRefs: resolvedMsgStyleRefs }
                    : {}),
                  ...(prevMsg.fromLiveStream ? { fromLiveStream: true } : {}),
                }
              : resolvedMsgStyleRefs && resolvedMsgStyleRefs.length > 0
                ? {
                    ...nextMsg,
                    styleRefs: resolvedMsgStyleRefs,
                  }
                : nextMsg;
            if (prevMsg && isReceptionMessageStructurallySame(prevMsg, mergedMsg)) {
              return prevMsg;
            }
            return mergedMsg;
          });
        }

        if (preserveTransientUi) {
          const validThreadIds = new Set((snapshot.threads ?? []).map((th) => th.id));
          for (const [tid, prevList] of Object.entries(prevState.messagesByThread)) {
            if (!prevList || prevList.length === 0) continue;
            if (validThreadIds.size > 0 && !validThreadIds.has(tid) && !(tid in messagesByThreadDraft)) {
              continue;
            }

            // Preserve already-loaded older paginated prefix when snapshot returns only the latest window
            let serverList = messagesByThreadDraft[tid] ?? [];
            if (rawHasMoreMap?.[tid] && serverList.length > 0) {
              const firstServerId = serverList[0].id;
              const splitIdx = prevList.findIndex((m) => m.id === firstServerId);
              if (splitIdx > 0) {
                const serverIdSet = new Set(serverList.map((m) => m.id));
                const olderPrefix = prevList
                  .slice(0, splitIdx)
                  .filter((m) => !serverIdSet.has(m.id));
                if (olderPrefix.length > 0) {
                  serverList = [...olderPrefix, ...serverList];
                  messagesByThreadDraft[tid] = serverList;
                }
              }
            }

            const trailingOptimistic: Array<{
              userMsg: ReceptionMessage;
              repDivider?: ReceptionMessage;
            }> = [];
            for (let i = prevList.length - 1; i >= 0; i -= 1) {
              const msg = prevList[i];
              if (isOptimisticUserMessage(msg)) {
                const expectedRepId = `msg_rep_${msg.id}`.slice(0, 64);
                const maybeRep = i > 0 ? prevList[i - 1] : undefined;
                if (
                  maybeRep &&
                  maybeRep.role === 'system_stopped' &&
                  maybeRep.id === expectedRepId
                ) {
                  trailingOptimistic.unshift({ userMsg: msg, repDivider: maybeRep });
                  i -= 1;
                } else {
                  trailingOptimistic.unshift({ userMsg: msg });
                }
              } else {
                break;
              }
            }
            if (trailingOptimistic.length === 0) continue;

            const pairedOptimisticRepIds = new Set(
              trailingOptimistic
                .map((entry) => entry.repDivider?.id)
                .filter((id): id is string => Boolean(id)),
            );
            const prevServerIds = new Set(
              prevList
                .filter((m) => !isOptimisticUserMessage(m) && !pairedOptimisticRepIds.has(m.id))
                .map((m) => m.id),
            );
            const serverIds = new Set(serverList.map((m) => m.id));
            const newlyArrivedUserCounts = new Map<string, number>();
            const newlyArrivedReplacedRunIds = new Set<string>();
            for (const sm of serverList) {
              if (sm.role === 'user' && !prevServerIds.has(sm.id)) {
                const key = sm.content.trim();
                newlyArrivedUserCounts.set(key, (newlyArrivedUserCounts.get(key) ?? 0) + 1);
              } else if (
                sm.role === 'system_stopped' &&
                sm.id.startsWith('msg_rep_') &&
                sm.runId &&
                !prevServerIds.has(sm.id)
              ) {
                newlyArrivedReplacedRunIds.add(sm.runId);
              }
            }

            const toPreserve: ReceptionMessage[] = [];
            for (const { userMsg: optMsg, repDivider } of trailingOptimistic) {
              if (serverIds.has(optMsg.id)) continue;
              const key = optMsg.content.trim();
              const matchCount = newlyArrivedUserCounts.get(key) ?? 0;
              if (matchCount > 0) {
                newlyArrivedUserCounts.set(key, matchCount - 1);
                continue;
              }
              if (
                repDivider &&
                !serverIds.has(repDivider.id) &&
                !(repDivider.runId && newlyArrivedReplacedRunIds.has(repDivider.runId))
              ) {
                toPreserve.push(repDivider);
              }
              toPreserve.push(optMsg);
            }

            if (toPreserve.length > 0) {
              messagesByThreadDraft[tid] = [...serverList, ...toPreserve];
            }
          }
        }

        // Reuse unchanged thread message arrays and outer messagesByThread reference (FE-P1-3)
        const prevThreadKeys = Object.keys(prevState.messagesByThread);
        const nextThreadKeys = Object.keys(messagesByThreadDraft);
        let anyThreadListChanged = prevThreadKeys.length !== nextThreadKeys.length;
        for (const tid of nextThreadKeys) {
          const nextList = messagesByThreadDraft[tid];
          const prevList = prevState.messagesByThread[tid];
          if (
            prevList &&
            prevList.length === nextList.length &&
            nextList.every((m, idx) => m === prevList[idx])
          ) {
            messagesByThreadDraft[tid] = prevList;
          } else {
            anyThreadListChanged = true;
          }

          const preservedOlderPrefix = Boolean(
            preserveTransientUi &&
              rawHasMoreMap?.[tid] &&
              prevList &&
              prevList.length > 0 &&
              nextList.length > 0 &&
              nextList[0].id === prevList[0].id &&
              tid in prevState.messagesHasMoreByThread,
          );
          messagesHasMoreByThread[tid] = preservedOlderPrefix
            ? Boolean(prevState.messagesHasMoreByThread[tid])
            : Boolean(rawHasMoreMap?.[tid]);
          messagesOldestIdByThread[tid] = preservedOlderPrefix
            ? (prevState.messagesOldestIdByThread[tid] ?? nextList[0]?.id ?? null)
            : (rawOldestIdMap?.[tid] ?? nextList[0]?.id ?? null);
        }
        const messagesByThread = anyThreadListChanged
          ? messagesByThreadDraft
          : prevState.messagesByThread;

        const awaitingApprovalNodeIds = computeAwaitingApprovalNodeIds(
          taskBoard,
          prevState.awaitingApprovalNodeIds,
        );

        const liveTaskByNodeId = new Map<string, TaskBoardItem>();
        for (const tk of taskBoard) {
          if (tk.targetNodeId && (tk.status === 'running' || tk.status === 'ready')) {
            const existing = liveTaskByNodeId.get(tk.targetNodeId);
            if (!existing || (existing.status !== 'running' && tk.status === 'running')) {
              liveTaskByNodeId.set(tk.targetNodeId, tk);
            }
          }
        }

        let nodeRuntime: Record<string, NodeRuntimeInfo>;
        if (initialNodeStatuses) {
          const draftNodeRuntime: Record<string, NodeRuntimeInfo> = {};
          const prevKeys = Object.keys(prevState.nodeRuntime);
          const nextEntries = Object.entries(initialNodeStatuses);
          let anyRuntimeChanged = prevKeys.length !== nextEntries.length;
          for (const [nid, st] of nextEntries) {
            const prevNode = prevState.nodeRuntime[nid];
            const liveTask = liveTaskByNodeId.get(nid);
            const isActiveStatus = st === 'generating' || st === 'planning' || st === 'queued';
            const directStartedAt = taskStart(snapshot.direct_started_at_by_node?.[nid]);
            // Same card can immediately be reused by a different generation.
            const previousTask = liveTask ? prevTaskById.get(liveTask.id) : undefined;
            const sameOwner = liveTask
              ? previousTask?.status === 'running' || previousTask?.status === 'ready'
              : !directStartedAt || Date.parse(directStartedAt) === Date.parse(prevNode?.startedAt ?? '');
            const sameActiveStatus = Boolean(
              preserveTransientUi && sameOwner && isActiveStatus && prevNode?.status === st,
            );
            const preserveFailedMessage = Boolean(
              preserveTransientUi &&
                prevNode &&
                st === 'failed' &&
                prevNode.status === 'failed' &&
                prevNode.message,
            );
            const isGracefulLandingNode =
              (st === 'generating' || st === 'queued') &&
              (gracefulLandingNodeIds.has(nid) ||
                Boolean(
                  preserveTransientUi && sameOwner &&
                    (prevNode?.status === 'generating' || prevNode?.status === 'queued') &&
                    prevNode.gracefulLanding,
                ));
            const prior = sameActiveStatus ? prevNode : undefined;
            const resolvedStage = isActiveStatus ? liveTask?.stage ?? prior?.stage : undefined;
            const resolvedStartedAt = isActiveStatus
              ? taskStart(liveTask?.startedAt, directStartedAt, prior?.startedAt)
              : undefined;
            const resolvedMessage = isActiveStatus
              ? liveTask?.statusMessage ?? liveTask?.stage ?? prior?.message
              : preserveFailedMessage ? prevNode?.message : undefined;
            const candidate: NodeRuntimeInfo = {
              status: st,
              progress: st === 'done' ? 100
                : isActiveStatus ? liveProgress(liveTask?.progress, prior?.progress) : 0,
              lockedByAgent: isActiveStatus,
              ...(isGracefulLandingNode ? { gracefulLanding: true } : {}),
              ...(resolvedStage ? { stage: resolvedStage } : {}),
              ...(resolvedStartedAt ? { startedAt: resolvedStartedAt } : {}),
              ...(resolvedMessage ? { message: resolvedMessage } : {}),
            };
            if (prevNode && isNodeRuntimeEqual(prevNode, candidate)) {
              draftNodeRuntime[nid] = prevNode;
            } else {
              draftNodeRuntime[nid] = candidate;
              anyRuntimeChanged = true;
            }
          }
          nodeRuntime = anyRuntimeChanged ? draftNodeRuntime : prevState.nodeRuntime;
        } else if (preserveTransientUi) {
          let nextMap: Record<string, NodeRuntimeInfo> | null = null;
          for (const nid of gracefulLandingNodeIds) {
            const prevNode = prevState.nodeRuntime[nid];
            if (
              prevNode &&
              (prevNode.status === 'generating' || prevNode.status === 'queued') &&
              !prevNode.gracefulLanding
            ) {
              if (!nextMap) nextMap = { ...prevState.nodeRuntime };
              nextMap[nid] = { ...prevNode, gracefulLanding: true };
            }
          }
          nodeRuntime = nextMap ?? prevState.nodeRuntime;
        } else {
          nodeRuntime = {};
        }

        const liveActiveRunsList = preserveTransientUi
          ? activeRunsList.filter((r) => !isRunTerminated(r.id))
          : activeRunsList;
        const primaryActiveRun =
          (snapshot.active_run &&
          isLiveRunStatus(snapshot.active_run.status) &&
          !(preserveTransientUi && isRunTerminated(snapshot.active_run.id))
            ? snapshot.active_run
            : null) ??
          liveActiveRunsList.find((r) => isLiveRunStatus(r.status)) ??
          null;
        const effectiveRunId = primaryActiveRun?.id ?? null;
        const effectiveRunStatus = primaryActiveRun?.status ?? snapshot.latest_run?.status ?? null;

        let composerBanner: ComposerBanner | null = null;
        const approvalRun = liveActiveRunsList.find((r) => r.status === 'waiting_approval');
        const waitGenRun = liveActiveRunsList.find((r) => r.status === 'waiting_generation');
        if (approvalRun) {
          const waitingTasks = taskBoard.filter(
            (t) =>
              (t.awaitingApproval || t.status === 'pending') &&
              (!approvalRun.id || !t.runId || t.runId === approvalRun.id),
          );
          const rawTitles = approvalRun.pending_titles ?? approvalRun.waiting_titles;
          const titles =
            Array.isArray(rawTitles) && rawTitles.length > 0
              ? rawTitles.map(String)
              : waitingTasks.map((w) => w.title);
          composerBanner = {
            kind: 'waiting_approval',
            runId: approvalRun.id,
            titles,
          };
        } else if (waitGenRun) {
          const rawTitles = waitGenRun.pending_titles ?? waitGenRun.waiting_titles;
          const pendingTitles =
            Array.isArray(rawTitles) && rawTitles.length > 0
              ? rawTitles.map(String)
              : taskBoard
                  .filter(
                    (t) => t.status === 'running' || t.status === 'pending' || t.status === 'ready',
                  )
                  .map((t) => t.title);
          composerBanner = {
            kind: 'waiting_generation',
            titles: pendingTitles,
          };
        }
        if (
          preserveTransientUi &&
          composerBanner === null &&
          prevState.composerBanner &&
          prevState.composerBanner.kind !== 'waiting_approval' &&
          prevState.composerBanner.kind !== 'waiting_generation'
        ) {
          if (
            prevState.composerBanner.kind !== 'delivered' ||
            (typeof prevState.composerBanner.expiresAt === 'number' &&
              prevState.composerBanner.expiresAt > Date.now())
          ) {
            composerBanner = prevState.composerBanner;
          }
        }

        const confirmById = new Map<string, AgentConfirmItem>();
        if (Array.isArray(snapshot.pending_confirmations)) {
          for (const rawConf of snapshot.pending_confirmations) {
            const rid = rawConf?.run_id ? String(rawConf.run_id) : '';
            const fallbackTid =
              rawConf?.thread_id ?? (rid ? runIdToThreadId.get(rid) : null) ?? (fallbackThreadId || null);
            const parsed = parseConfirmItem(rawConf, rid, fallbackTid);
            if (parsed) {
              confirmById.set(parsed.requestId, parsed);
            }
          }
        }
        for (const ar of activeRunsList) {
          if (!Array.isArray(ar.pending_confirmations)) continue;
          const arTid = ar.thread_id || runIdToThreadId.get(ar.id) || fallbackThreadId || null;
          for (const rawConf of ar.pending_confirmations) {
            const parsed = parseConfirmItem(rawConf, ar.id, arTid);
            if (parsed && !confirmById.has(parsed.requestId)) {
              confirmById.set(parsed.requestId, parsed);
            }
          }
        }
        const pendingConfirmations = Array.from(confirmById.values());

        const threadContextUsage: Record<string, ThreadContextUsage> = {};
        if (snapshot.thread_context_usage && typeof snapshot.thread_context_usage === 'object') {
          for (const [tid, usage] of Object.entries(snapshot.thread_context_usage)) {
            if (usage && typeof usage === 'object') {
              const lastMeta = latestMetaByThread.get(tid);
              const compactionFallback = latestCompactionByThread.get(tid);
              const parsedUsage = parseThreadContextUsage(usage, undefined, lastMeta);
              if (compactionFallback) {
                if (!parsedUsage.compacted_count && compactionFallback.count > 0) {
                  parsedUsage.compacted_count = compactionFallback.count;
                }
                if (!parsedUsage.summary_preview && compactionFallback.summary) {
                  parsedUsage.summary_preview = compactionFallback.summary;
                }
              }
              threadContextUsage[tid] = parsedUsage;
            }
          }
        }

        if (!preserveTransientUi) {
          if (runtimeBag.composerBannerTimer !== null && typeof window !== 'undefined') {
            window.clearTimeout(runtimeBag.composerBannerTimer);
            runtimeBag.composerBannerTimer = null;
          }
          if (runtimeBag.memoryBannerTimer !== null && typeof window !== 'undefined') {
            window.clearTimeout(runtimeBag.memoryBannerTimer);
            runtimeBag.memoryBannerTimer = null;
          }
          if (runtimeBag.highlightClearTimer !== null && typeof window !== 'undefined') {
            window.clearTimeout(runtimeBag.highlightClearTimer);
            runtimeBag.highlightClearTimer = null;
          }
          clearCursorFadeTimer();
        }

        if (effectiveRunId && !preserveTransientUi) {
          unmarkRunTerminated(effectiveRunId);
        }

        // In pure-canvas mode (!receptionOpen), automatically restore an unanswered ask_specs
        // or compare_candidates card from the active thread's live stream or latest assistant message.
        let restoredFloatingCard: FloatingAgentReplyState | null = null;
        const canvasSnap = getCanvasStoreState();
        if (canvasSnap && !canvasSnap.receptionOpen) {
          const snapshotThreadIds = new Set((snapshot.threads ?? []).map((th) => th.id));
          const activeTid =
            canvasSnap.activeThreadId && snapshotThreadIds.has(canvasSnap.activeThreadId)
              ? canvasSnap.activeThreadId
              : fallbackThreadId;
          if (activeTid) {
            const hasSteerOnThread = queuedSteers.some((qs) =>
              qs.threadId ? qs.threadId === activeTid : activeTid === fallbackThreadId,
            );
            const liveStreamForThread = streamingByThread[activeTid];
            if (
              liveStreamForThread &&
              !hasSteerOnThread &&
              hasPendingInteractiveAction(liveStreamForThread.clientActions)
            ) {
              restoredFloatingCard = {
                runId: liveStreamForThread.runId || undefined,
                threadId: activeTid,
                content: liveStreamForThread.text || '',
                suggestions: liveStreamForThread.suggestions,
                clientActions: liveStreamForThread.clientActions,
                canRevert: false,
              };
            } else {
              const threadMsgs = messagesByThread[activeTid] ?? [];
              let latestMeaningful: ReceptionMessage | null = null;
              for (let i = threadMsgs.length - 1; i >= 0; i -= 1) {
                const m = threadMsgs[i];
                if (m.role === 'system_compacted' || m.role === 'system_stopped') continue;
                latestMeaningful = m;
                break;
              }
              if (
                latestMeaningful &&
                latestMeaningful.role === 'assistant' &&
                !latestMeaningful.isError &&
                !hasSteerOnThread &&
                hasPendingInteractiveAction(latestMeaningful.clientActions)
              ) {
                restoredFloatingCard = {
                  runId: latestMeaningful.runId,
                  threadId: activeTid,
                  content: latestMeaningful.content || '',
                  suggestions: latestMeaningful.suggestions,
                  clientActions: latestMeaningful.clientActions,
                  canRevert: Boolean(
                    latestMeaningful.runId &&
                      latestMeaningful.changesetSummary &&
                      latestMeaningful.changesetSummary.total > 0,
                  ),
                  reverted: latestMeaningful.reverted,
                  revertSummary: latestMeaningful.revertSummary,
                  involved: latestMeaningful.steps?.length
                    ? new Set(latestMeaningful.steps.flatMap(s => s.nodeIds)).size : undefined,
                  changesetSummary: latestMeaningful.changesetSummary,
                  generationOutcomes: latestMeaningful.generationOutcomes,
                };
              }
            }
          }
        }

        const resolvedFloatingCard =
          restoredFloatingCard ??
          (preserveTransientUi &&
          prevState.floatingAgentCard &&
          prevState.floatingAgentCard.threadId in messagesByThread &&
          !hasPendingInteractiveAction(prevState.floatingAgentCard.clientActions)
            ? prevState.floatingAgentCard
            : null);

        const snapshotStreamId =
          typeof snapshot.latest_stream_id === 'string' && snapshot.latest_stream_id
            ? snapshot.latest_stream_id
            : null;
        runtimeBag.latestStreamId = preserveTransientUi
          ? compareStreamIds(runtimeBag.latestStreamId, snapshotStreamId) >= 0
            ? runtimeBag.latestStreamId
            : snapshotStreamId
          : snapshotStreamId;

        return {
          messagesByThread,
          messagesHasMoreByThread,
          messagesOldestIdByThread,
          ...(!preserveTransientUi ? { loadingOlderMessagesByThread: {} } : {}),
          taskBoard,
          approvalSelections: preserveTransientUi ? pruneApprovalSelections(prevState.approvalSelections, taskBoard) : {},
          awaitingApprovalNodeIds,
          nodeRuntime,
          activeRunId: effectiveRunId,
          activeRunStatus: effectiveRunStatus,
          activeRunsByThread,
          composerBanner,
          memorySavedBanner: preserveTransientUi ? prevState.memorySavedBanner : null,
          floatingAgentCard: resolvedFloatingCard,
          waitingApprovalMinimized: preserveTransientUi ? prevState.waitingApprovalMinimized : false,
          pendingConfirmations,
          runCostByRunId,
          queuedSteers,
          threadContextUsage,
          flashingNodeIds: preserveTransientUi ? prevState.flashingNodeIds : {},
          agentCursor: preserveTransientUi ? prevState.agentCursor : null,
          activeRunAnnotations: preserveTransientUi ? prevState.activeRunAnnotations : null,
          hoveredAnnotations: preserveTransientUi ? prevState.hoveredAnnotations : null,
          hoveredDraftNodeIds: preserveTransientUi ? prevState.hoveredDraftNodeIds : [],
          viewportSuggestion: preserveTransientUi ? prevState.viewportSuggestion : null,
          viewportFocusRequest: preserveTransientUi ? prevState.viewportFocusRequest : null,
          ...(!preserveTransientUi
            ? {
                confirmingRequestIds: {},
                submittedPrompts: [],
                pendingByokAction: null,
                spacePanning: false,
                canvasInteractiveLocked: false,
                pointAnchor: null,
                canvasToolMode: 'select' as const,
                fullscreenNodeId: null,
                fullscreenStartEdit: false,
                assetDrawerOpen: false,
                settingsModalOpen: false,
                settingsMemoryScope: null,
                shareModalOpen: false,
                shortcutsModalOpen: false,
                searchModalOpen: false,
                imageStudioNodeId: null,
                videoStudioNodeId: null,
                audioStudioNodeId: null,
                commentsModalOpen: false,
                commentsTargetNodeId: null,
                storyboardOpen: false,
                storyboardInitialNodeIds: [],
                storyboardTimelineNodeId: null, storyboardFocus: undefined, versionReview: undefined, layoutReview: undefined,
                timelineRenderJobs: {},
                characterModalOpen: false,
                characterModalDraftFromNodeId: null,
                saveTemplateModalNodeIds: null,
                saveTemplateDefaultName: '',
                localEditingNodeId: null,
                pendingComposerInsertText: null,
                highlightedNodeId: null,
                collaborators: [],
                editingCollabLabelByNodeId: {},
                followingUserId: null, followPaused: false,
                spotlightInvite: null,
                activeComposerThreadId: '',
                composerDraftByThread: {},
                timelineTarget: undefined,
                composerDraft: '',
                composerRefNodeIds: [],
                composerMentionLinkedNodeIds: [],
                composerStyleRefs: [], literalCharacterIds: [],
                excludedSelectedIds: [],
                refPickSession: null,
                wireDragSession: null,
              }
            : {}),
        };
      });
      useChatStreamStore.getState().replaceAllStreaming(nextStreamingToCommit);
      if (snapshot.production_bible !== undefined) {
        getCanvasStoreState()?.setServerProductionBible(
          snapshot.production_bible as ProductionBibleData | null,
        );
      }
    },
  };
}
