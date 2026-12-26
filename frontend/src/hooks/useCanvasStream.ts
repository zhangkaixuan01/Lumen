import { canvasOrigin } from '@/api/canvasElements';
import { useEffect } from 'react';
import type { TimelineRenderJob } from '@/api/timeline';
import { fetchCanvasBootstrap, fetchCanvasDetail, subscribeCanvasEvents } from '@/lib/api';
import { getClientId } from '@/lib/clientId';
import { formatTokens } from '@/lib/formatters';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import { useAuthStore } from '@/store/useAuthStore';
import {
  bumpCanvasSettingsSeq,
  bumpFolderMemSeq,
  flushPendingNodeMutations,
  reconcileServerCanvasMemories,
  reconcileServerCharacterCards,
  reconcileServerFolderMemories,
  runWithoutTemporalHistory,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { useNotificationStore } from '@/store/useNotificationStore';
import { bumpUserMemSeq } from '@/store/userMemorySync';
import { useTeamStore } from '@/store/useTeamStore';
import {
  compareStreamIds,
  dedupeClientActions,
  getLastCanvasInteractionAt,
  getLatestStreamId,
  isRunTerminated,
  markRunTerminated,
  type NodeRuntimeInfo,
  normalizePairedStyleIdsAndTitles,
  parseAgentStep,
  parseChangesetSummary,
  parseClientAction,
  parseConfirmItem,
  parseCostBreakdown,
  parseCostState,
  parseEntityLinks,
  parseThreadContextUsage,
  setLatestStreamId,
  upsertClientActionList,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import {
  type AccessRole,
  type AgentClientAction,
  type AgentStepItem,
  type CanvasCommentItem,
  type CanvasMemoryItem,
  type CharacterCardItem,
  type CollaboratorPresence,
  DEFAULT_CONTEXT_WINDOW,
  DEFAULT_LIMIT_TOKENS,
  DEFAULT_PRECOMPACT_TOKENS,
  type MediaNodeData,
  type MemoryScope,
  type NodeModality,
  type NodeStatus,
  type ProductionBibleData,
  type SearchSourceItem,
  type TaskBoardItem,
} from '@/types/canvas';

const chimeBag = getOrCreateDevSingleton<{
  sharedChimeAudioCtx: AudioContext | null;
  chimeResumeArmed: boolean;
}>('useCanvasStream:chimeBag', () => ({
  sharedChimeAudioCtx: null,
  chimeResumeArmed: false,
}));

function getSharedChimeAudioContext(): AudioContext | null {
  if (typeof window === 'undefined') return null;
  if (!chimeBag.sharedChimeAudioCtx || chimeBag.sharedChimeAudioCtx.state === 'closed') {
    const AudioCtx =
      window.AudioContext ||
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return null;
    chimeBag.sharedChimeAudioCtx = new AudioCtx();
  }
  if (chimeBag.sharedChimeAudioCtx.state === 'suspended' && !chimeBag.chimeResumeArmed) {
    chimeBag.chimeResumeArmed = true;
    const unlock = () => {
      chimeBag.chimeResumeArmed = false;
      if (chimeBag.sharedChimeAudioCtx && chimeBag.sharedChimeAudioCtx.state === 'suspended') {
        void chimeBag.sharedChimeAudioCtx.resume().catch(() => {});
      }
    };
    window.addEventListener('pointerdown', unlock, { once: true, capture: true });
    window.addEventListener('keydown', unlock, { once: true, capture: true });
  }
  return chimeBag.sharedChimeAudioCtx;
}

function playAgentChime(kind: 'done' | 'attention') {
  if (!useCanvasStore.getState().canvasSettings.agent_sound) return;
  try {
    const ctx = getSharedChimeAudioContext();
    if (!ctx || ctx.state === 'suspended') return;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    const now = ctx.currentTime;
    osc.type = 'sine';
    osc.frequency.setValueAtTime(kind === 'done' ? 587.33 : 440, now);
    osc.frequency.exponentialRampToValueAtTime(
      kind === 'done' ? 880 : 659.25,
      now + 0.14,
    );
    gain.gain.setValueAtTime(0.06, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + 0.28);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.onended = () => {
      osc.disconnect();
      gain.disconnect();
    };
    osc.start(now);
    osc.stop(now + 0.28);
  } catch {
    // ignore autoplay restriction
  }
}

function resolveEventThreadId(
  evtThreadId: string | null | undefined,
  canvasStore: ReturnType<typeof useCanvasStore.getState>,
  evtRunId?: string | null,
  runtime?: ReturnType<typeof useRuntimeStore.getState>,
): string {
  if (evtThreadId) return evtThreadId;
  if (evtRunId && runtime) {
    for (const [tid, info] of Object.entries(runtime.activeRunsByThread)) {
      if (info.runId === evtRunId) return tid;
    }
    const streams = useChatStreamStore.getState().streamingByThread;
    for (const [tid, stream] of Object.entries(streams)) {
      if (stream.runId === evtRunId) return tid;
    }
  }
  if (canvasStore.activeThreadId) return canvasStore.activeThreadId;
  const reception =
    canvasStore.threads.find((t) => t.role === 'reception_desk') ?? canvasStore.threads[0];
  return reception?.id ?? '';
}

function isConcreteStreamId(id: string | null | undefined): id is string {
  if (!id) return false;
  const trimmed = id.trim();
  return Boolean(trimmed) && trimmed !== '0-0' && trimmed !== '$';
}

function extractExplicitRunId(evt: {
  run_id?: string | null;
  data: Record<string, unknown>;
}): string {
  if (evt.run_id && String(evt.run_id) !== 'pending') return String(evt.run_id);
  if (
    typeof evt.data.run_id === 'string' &&
    evt.data.run_id &&
    evt.data.run_id !== 'pending'
  ) {
    return evt.data.run_id;
  }
  return '';
}

function doesThreadStreamMatchRun(
  prevStream: ReturnType<typeof useChatStreamStore.getState>['streamingByThread'][string] | undefined,
  explicitRunId: string,
): boolean {
  return Boolean(
    prevStream &&
      (!explicitRunId ||
        !prevStream.runId ||
        prevStream.runId === explicitRunId ||
        (prevStream.runId === 'pending' && !isRunTerminated(explicitRunId))),
  );
}

function threadHasDifferentActiveRun(
  runtime: ReturnType<typeof useRuntimeStore.getState>,
  threadId: string,
  explicitRunId: string,
): boolean {
  if (!threadId || !explicitRunId) return false;
  const activeForThread = runtime.activeRunsByThread[threadId];
  if (
    activeForThread &&
    activeForThread.runId &&
    activeForThread.runId !== 'pending' &&
    activeForThread.runId !== explicitRunId &&
    activeForThread.status !== 'completed' &&
    activeForThread.status !== 'failed' &&
    activeForThread.status !== 'cancelled' &&
    activeForThread.status !== 'stopped'
  ) {
    return true;
  }
  const stream = useChatStreamStore.getState().streamingByThread[threadId];
  if (stream) {
    if (stream.runId && stream.runId !== 'pending' && stream.runId !== explicitRunId) {
      return true;
    }
    if (stream.runId === 'pending' && isRunTerminated(explicitRunId)) {
      return true;
    }
  }
  return false;
}

function resolveEventRunId(
  evt: { run_id?: string | null; data: Record<string, unknown> },
  threadId: string,
  runtime: ReturnType<typeof useRuntimeStore.getState>,
): string {
  const explicit = extractExplicitRunId(evt);
  if (explicit) return explicit;
  if (threadId && runtime.activeRunsByThread[threadId]?.runId) {
    return runtime.activeRunsByThread[threadId].runId;
  }
  const chatStream = threadId ? useChatStreamStore.getState().streamingByThread[threadId] : undefined;
  if (chatStream?.runId) {
    return chatStream.runId;
  }
  return runtime.activeRunId ?? '';
}

function isEventForCurrentUser(
  evtData: Record<string, unknown>,
  currentUserId: string | undefined,
): boolean {
  const reqUserId =
    typeof evtData.requester_user_id === 'string' ? evtData.requester_user_id.trim() : '';
  if (!reqUserId || !currentUserId) return true;
  return reqUserId === currentUserId;
}

function wakeUpFromWaitingGeneration(
  runtime: ReturnType<typeof useRuntimeStore.getState>,
  threadId: string,
  runId: string,
  isCurrentUser = true,
) {
  if (isRunTerminated(runId)) return;
  const liveRuntime = useRuntimeStore.getState();
  if (runId) {
    const curThreadRun = threadId ? liveRuntime.activeRunsByThread[threadId] : undefined;
    if (
      curThreadRun?.status === 'waiting_approval' ||
      (liveRuntime.activeRunStatus === 'waiting_approval' &&
        (!liveRuntime.activeRunId || liveRuntime.activeRunId === runId))
    ) {
      return;
    }
    const preserveGlobalIfOtherLive =
      !isCurrentUser ||
      (liveRuntime.activeRunStatus === 'waiting_approval' &&
        Boolean(liveRuntime.activeRunId) &&
        liveRuntime.activeRunId !== runId);
    const willKeepOtherLiveGlobal =
      preserveGlobalIfOtherLive &&
      Boolean(liveRuntime.activeRunId) &&
      liveRuntime.activeRunId !== runId &&
      Boolean(
        liveRuntime.activeRunStatus &&
          liveRuntime.activeRunStatus !== 'completed' &&
          liveRuntime.activeRunStatus !== 'failed' &&
          liveRuntime.activeRunStatus !== 'cancelled' &&
          liveRuntime.activeRunStatus !== 'stopped',
      );
    if (
      (!willKeepOtherLiveGlobal &&
        (liveRuntime.activeRunId !== runId || liveRuntime.activeRunStatus !== 'running')) ||
      curThreadRun?.runId !== runId ||
      curThreadRun?.status !== 'running'
    ) {
      runtime.setActiveRun(runId, 'running', threadId || undefined, undefined, {
        preserveGlobalIfOtherLive,
      });
    }
  }
  if (isCurrentUser && useRuntimeStore.getState().composerBanner?.kind === 'waiting_generation') {
    runtime.setComposerBanner(null);
  }
}

function mapRawTaskBoardItem(
  t: Record<string, unknown>,
  fallbackRunId?: string | null,
  fallbackThreadId?: string | null,
  defaultAwaitingApproval = false,
): TaskBoardItem {
  const rawModality = t.modality;
  const modality: NodeModality | undefined =
    rawModality === 'text' ||
    rawModality === 'image' ||
    rawModality === 'video' ||
    rawModality === 'audio'
      ? rawModality
      : undefined;
  const resolvedStatus = (t.status as TaskBoardItem['status']) ?? 'pending';
  const isLiveTask = resolvedStatus === 'running' || resolvedStatus === 'ready';
  const rawStage =
    typeof t.stage === 'string' && t.stage.trim()
      ? t.stage.trim()
      : typeof t.status_message === 'string' && t.status_message.trim()
        ? t.status_message.trim()
        : undefined;
  const rawStatusMsg =
    typeof t.status_message === 'string' && t.status_message.trim()
      ? t.status_message.trim()
      : rawStage;
  const rawStartedAt =
    typeof t.started_at === 'string' && t.started_at.trim() ? t.started_at.trim() : undefined;
  const item: TaskBoardItem = {
    id: String(t.id ?? t.task_id ?? ''),
    title: String(t.title ?? ''),
    status: resolvedStatus,
    progress: Number(t.progress ?? 0),
    awaitingApproval:
      resolvedStatus === 'pending' &&
      Boolean(defaultAwaitingApproval || t.awaiting_approval || t.awaitingApproval),
    ...(t.superseded_unapproved === true ? { supersededUnapproved: true } : {}),
    ...(t.graceful_landing === true && isLiveTask ? { gracefulLanding: true } : {}),
    ...(isLiveTask && rawStage ? { stage: rawStage } : {}),
    ...(isLiveTask && rawStatusMsg ? { statusMessage: rawStatusMsg } : {}),
    ...(rawStartedAt ? { startedAt: rawStartedAt } : {}),
  };
  const resolvedRunId =
    typeof t.run_id === 'string' && t.run_id ? t.run_id : (fallbackRunId ?? undefined);
  if (resolvedRunId) item.runId = resolvedRunId;
  if (typeof t.agent_color === 'string' && t.agent_color) item.agentColor = t.agent_color;
  const resolvedThreadId =
    typeof t.thread_id === 'string' && t.thread_id ? t.thread_id : (fallbackThreadId ?? undefined);
  if (resolvedThreadId) item.threadId = resolvedThreadId;
  if (typeof t.target_node_id === 'string' && t.target_node_id) {
    item.targetNodeId = t.target_node_id;
  }
  if (typeof t.estimated_cny === 'number') item.estimatedCny = t.estimated_cny;
  if (modality) item.modality = modality;
  if (typeof t.model_spec === 'string' && t.model_spec) item.modelSpec = t.model_spec;
  if (typeof t.params === 'object' && t.params !== null) {
    item.params = t.params as Record<string, unknown>;
  }
  if (Array.isArray(t.depends_on)) item.dependsOn = t.depends_on.map(String);
  return item;
}

export function useCanvasStream(canvasId: string) {
  const authToken = useAuthStore((s) => s.token);

  useEffect(() => {
    if (!canvasId || !authToken) return;

    const originCanvasId = canvasId;
    let disposed = false;
    const isCanvasStillActive = () =>
      !disposed && useCanvasStore.getState().activeCanvasId === originCanvasId;

    let streamDisconnected = false;
    let lastSseActivityAt = Date.now();
    let reconcileTimer: number | null = null;
    let reconcileInFlight = false;
    let pendingReconcile = false;
    let pendingRetryReconcile = false;
    let reconcileRetryUsed = false;
    let lastReconcileAt = 0;
    const lifetime = new AbortController();
    let failedReads = 0;
    const sseTouchedNodeIds = new Set<string>();
    const sseTouchedEdgeIds = new Set<string>();

    interface BufferedThreadDelta {
      runId: string;
      thinking: string;
      text: string;
      leadingNewSegment: boolean;
      hasTextUpdate: boolean;
      wakeUpCurrentUser: boolean;
      needsWakeUp: boolean;
    }
    const deltaBufferByThread = new Map<string, BufferedThreadDelta>();
    let deltaFlushTimer: number | null = null;
    let deltaFlushRaf: number | null = null;

    const cancelScheduledDeltaFlush = () => {
      if (typeof window === 'undefined') return;
      if (deltaFlushTimer !== null) {
        window.clearTimeout(deltaFlushTimer);
        deltaFlushTimer = null;
      }
      if (deltaFlushRaf !== null) {
        window.cancelAnimationFrame(deltaFlushRaf);
        deltaFlushRaf = null;
      }
    };

    const flushBufferedDeltas = (targetThreadId?: string, expectedRunId?: string) => {
      if (!targetThreadId) {
        cancelScheduledDeltaFlush();
      }
      if (deltaBufferByThread.size === 0) return;

      const keysToFlush = targetThreadId
        ? deltaBufferByThread.has(targetThreadId)
          ? [targetThreadId]
          : []
        : Array.from(deltaBufferByThread.keys());
      if (keysToFlush.length === 0) return;

      const chatStream = useChatStreamStore.getState();
      const rt = useRuntimeStore.getState();
      for (const tid of keysToFlush) {
        const buf = deltaBufferByThread.get(tid);
        if (!buf) continue;
        if (
          expectedRunId &&
          buf.runId &&
          buf.runId !== 'pending' &&
          buf.runId !== expectedRunId
        ) {
          continue;
        }
        deltaBufferByThread.delete(tid);
        if (isRunTerminated(buf.runId)) continue;
        if (buf.thinking || buf.hasTextUpdate) {
          chatStream.appendStreamingDeltas(tid, buf.runId, {
            ...(buf.thinking ? { thinking: buf.thinking } : {}),
            ...(buf.hasTextUpdate
              ? { text: buf.text, newSegment: buf.leadingNewSegment }
              : {}),
          });
        }
        if (buf.needsWakeUp) {
          wakeUpFromWaitingGeneration(rt, tid, buf.runId, buf.wakeUpCurrentUser);
        }
      }

      if (deltaBufferByThread.size === 0) {
        cancelScheduledDeltaFlush();
      }
    };

    const scheduleDeltaFlush = () => {
      if (typeof window === 'undefined') {
        flushBufferedDeltas();
        return;
      }
      if (deltaFlushTimer !== null || deltaFlushRaf !== null) return;
      deltaFlushTimer = window.setTimeout(() => {
        deltaFlushTimer = null;
        if (typeof document !== 'undefined' && document.hidden) {
          flushBufferedDeltas();
          return;
        }
        deltaFlushRaf = window.requestAnimationFrame(() => {
          deltaFlushRaf = null;
          flushBufferedDeltas();
        });
      }, 40);
    };

    const queueStreamingDelta = (
      threadId: string,
      runId: string,
      opts: {
        thinkingDelta?: string;
        textDelta?: string;
        newSegment?: boolean;
        isCurrentUser: boolean;
      },
    ) => {
      if (!threadId) {
        wakeUpFromWaitingGeneration(
          useRuntimeStore.getState(),
          threadId,
          runId,
          opts.isCurrentUser,
        );
        return;
      }
      let buf = deltaBufferByThread.get(threadId);
      if (buf) {
        const runSwitched =
          Boolean(runId) &&
          runId !== 'pending' &&
          Boolean(buf.runId) &&
          buf.runId !== 'pending' &&
          buf.runId !== runId;
        if (runSwitched) {
          flushBufferedDeltas(threadId);
          buf = undefined;
        }
      }
      if (!buf) {
        buf = {
          runId,
          thinking: '',
          text: '',
          leadingNewSegment: false,
          hasTextUpdate: false,
          wakeUpCurrentUser: opts.isCurrentUser,
          needsWakeUp: true,
        };
        deltaBufferByThread.set(threadId, buf);
      } else {
        if (runId && runId !== 'pending') {
          buf.runId = runId;
        }
        buf.needsWakeUp = true;
        buf.wakeUpCurrentUser = buf.wakeUpCurrentUser || opts.isCurrentUser;
      }

      if (opts.thinkingDelta) {
        buf.thinking += opts.thinkingDelta;
      }
      if (opts.textDelta || opts.newSegment) {
        if (opts.newSegment) {
          if (buf.text.length > 0) {
            if (!buf.text.endsWith('\n\n')) {
              buf.text += '\n\n';
            }
          } else {
            buf.leadingNewSegment = true;
          }
        }
        if (opts.textDelta) {
          buf.text += opts.textDelta;
        }
        buf.hasTextUpdate = true;
      }
      scheduleDeltaFlush();
    };

    const clearReconcileTimer = () => {
      if (reconcileTimer !== null && typeof window !== 'undefined') {
        window.clearTimeout(reconcileTimer);
        reconcileTimer = null;
      }
    };

    const runReconcile = async (isRetryAttempt = false) => {
      if (!isCanvasStillActive()) return;
      if (reconcileInFlight) {
        pendingReconcile = true;
        return;
      }
      reconcileInFlight = true;
      pendingReconcile = false;
      if (!isRetryAttempt) {
        reconcileRetryUsed = false;
      }
      lastReconcileAt = Date.now();
      let retryDelay = 0;
      let receivedSnapshot = false;
      const streamIdBefore = getLatestStreamId();
      sseTouchedNodeIds.clear();
      sseTouchedEdgeIds.clear();
      try {
        const boot = await fetchCanvasBootstrap(originCanvasId, {
          messagesLimit: 50,
          includeVersions: false,
          signal: lifetime.signal,
        });
        if (!isCanvasStillActive()) return;

        receivedSnapshot = true;
        failedReads = 0;
        const detail = boot.canvas;
        const snapshot = boot.runtime;
        const latestCanvas = useCanvasStore.getState();

        const snapshotStreamId =
          typeof snapshot?.latest_stream_id === 'string' && snapshot.latest_stream_id
            ? snapshot.latest_stream_id
            : null;
        const currentStreamId = getLatestStreamId();
        const snapshotIsStale = Boolean(
          isConcreteStreamId(snapshotStreamId) &&
            isConcreteStreamId(currentStreamId) &&
            compareStreamIds(snapshotStreamId, currentStreamId) < 0,
        );
        if (snapshotIsStale) {
          if (!reconcileRetryUsed) {
            reconcileRetryUsed = true;
            pendingRetryReconcile = true;
          }
          return;
        }
        const streamAdvancedDuringFetch = currentStreamId !== streamIdBefore;
        const hasConcurrentSse =
          streamAdvancedDuringFetch ||
          sseTouchedNodeIds.size > 0 ||
          sseTouchedEdgeIds.size > 0;

        // Skip server removals completely if the snapshot predates newer SSE events or
        // SSE patches arrived while bootstrap was in flight (prevents deleting brand-new nodes).
        if (!hasConcurrentSse) {
          const serverNodeIds = new Set((detail.nodes ?? []).map((n) => n.id));
          const serverEdgeIds = new Set((detail.edges ?? []).map((e) => e.id));
          const removedNodeIds = latestCanvas.nodes
            .filter(
              (n) => !serverNodeIds.has(n.id) && !latestCanvas.hasPendingNodeMutation(n.id),
            )
            .map((n) => n.id);
          const removedEdgeIds = latestCanvas.edges
            .filter(
              (e) =>
                !serverEdgeIds.has(e.id) &&
                !latestCanvas.hasPendingNodeMutation(e.target) &&
                !latestCanvas.hasPendingNodeMutation(e.source),
            )
            .map((e) => e.id);
          if (removedNodeIds.length > 0 || removedEdgeIds.length > 0) {
            latestCanvas.applyServerRemovals(removedNodeIds, removedEdgeIds);
          }
        }

        const safeServerNodes = (detail.nodes ?? []).filter(
          (n) =>
            !latestCanvas.hasPendingNodeMutation(n.id) &&
            !sseTouchedNodeIds.has(n.id),
        );
        const safeServerEdges = (detail.edges ?? []).filter(
          (e) =>
            !latestCanvas.hasPendingNodeMutation(e.source_node_id) &&
            !latestCanvas.hasPendingNodeMutation(e.target_node_id) &&
            !sseTouchedEdgeIds.has(e.id) &&
            !sseTouchedNodeIds.has(e.source_node_id) &&
            !sseTouchedNodeIds.has(e.target_node_id),
        );
        latestCanvas.upsertServerNodesAndEdges(
          safeServerNodes as unknown as Record<string, unknown>[],
          safeServerEdges as unknown as Record<string, unknown>[],
        );

        const allThreads = snapshot?.threads ?? detail.threads;
        runWithoutTemporalHistory(() => {
          useCanvasStore.setState((s) => {
            if (s.activeCanvasId !== originCanvasId) return s;
            const nextThreads =
              Array.isArray(allThreads) && allThreads.length > 0 ? allThreads : s.threads;
            const activeStillExists = nextThreads.some((t) => t.id === s.activeThreadId);
            const fallbackThread =
              nextThreads.find((t) => t.role === 'reception_desk') ?? nextThreads[0];
            const nextCanvases = detail.title
              ? s.canvases.map((c) =>
                  c.id === originCanvasId ? { ...c, title: detail.title } : c,
                )
              : s.canvases;
            return {
              canvases: nextCanvases,
              threads: nextThreads,
              activeThreadId: activeStillExists
                ? s.activeThreadId
                : (fallbackThread?.id ?? ''),
            };
          });
        });

        if (detail.folder_id && Array.isArray(snapshot?.folder_memories)) {
          reconcileServerFolderMemories(detail.folder_id, snapshot.folder_memories);
        }
        if (Array.isArray(detail.settings?.memories)) {
          reconcileServerCanvasMemories(originCanvasId, detail.settings.memories);
        }
        if (detail.folder_id && Array.isArray(snapshot?.folder_character_cards)) {
          reconcileServerCharacterCards(
            'folder',
            detail.folder_id,
            snapshot.folder_character_cards,
          );
        }
        if (Array.isArray(snapshot?.canvas_character_cards)) {
          reconcileServerCharacterCards(
            'canvas',
            originCanvasId,
            snapshot.canvas_character_cards,
          );
        }

        const resolvedCanEdit = detail.can_edit ?? snapshot?.can_edit;
        if (resolvedCanEdit !== undefined) {
          const resolvedRole: AccessRole =
            detail.access_role ??
            snapshot?.access_role ??
            (resolvedCanEdit ? 'editor' : 'viewer');
          useCanvasStore.getState().setActiveCanvasPermissions({
            canEdit: resolvedCanEdit,
            accessRole: resolvedRole,
            pendingRequestId: resolvedCanEdit
              ? null
              : (detail.pending_request_id ?? snapshot?.pending_request_id ?? null),
            ...(detail.folder_id &&
            snapshot?.folder_can_edit !== undefined &&
            snapshot.folder_can_edit !== null
              ? {
                  folderCanEdit: snapshot.folder_can_edit,
                  ...(snapshot.folder_access_role
                    ? { folderAccessRole: snapshot.folder_access_role }
                    : {}),
                  folderPendingRequestId: snapshot.folder_can_edit
                    ? null
                    : (snapshot.folder_pending_request_id ?? null),
                }
              : {}),
          });
        }

        if (Array.isArray(snapshot?.comments)) {
          useCanvasStore.getState().setServerComments(snapshot.comments);
        }

        const shouldSkipRuntimeHydrate = streamAdvancedDuringFetch && !isRetryAttempt;
        if (snapshot && !shouldSkipRuntimeHydrate) {
          flushBufferedDeltas();
          const initialStatuses: Record<string, NodeStatus> = {};
          for (const n of detail.nodes ?? []) {
            initialStatuses[n.id] = n.status;
          }
          useRuntimeStore
            .getState()
            .hydrateFromSnapshot(snapshot, initialStatuses, { preserveTransientUi: true });
        }

        if (streamAdvancedDuringFetch && !reconcileRetryUsed) {
          reconcileRetryUsed = true;
          pendingRetryReconcile = true;
        }
      } catch (err) {
        if (!isCanvasStillActive()) return;
        const status = (err as { status?: number } | null)?.status;
        if (status === 403 || status === 404) {
          const msg =
            status === 403
              ? '该画布访问权限已变更，已返回工作台'
              : '该画布不存在或已被删除，已返回工作台';
          const rt = useRuntimeStore.getState();
          rt.setComposerBanner({ kind: 'error', text: msg });
          rt.showToast(msg, 'warning');
          const latestCanvas = useCanvasStore.getState();
          latestCanvas.setWorkspaceFolder(null);
          latestCanvas.enterWorkspace({ space: 'personal', folder: null });
        } else if (!receivedSnapshot && navigator.onLine !== false && (!status || status === 408 || status === 429 || status >= 500)) {
          // Only retry the read. Never replay an edit or a paid generation after a lost response.
          failedReads++;
          if (failedReads <= 3) {
            retryDelay = 1500 * 2 ** (failedReads - 1);
          } else if (failedReads === 4) {
            useRuntimeStore.getState().showToast('暂时无法同步画布，当前内容可能不是最新版本，请检查网络', 'warning');
          }
        }
      } finally {
        reconcileInFlight = false;
        sseTouchedNodeIds.clear();
        sseTouchedEdgeIds.clear();
        if (pendingReconcile && isCanvasStillActive()) {
          pendingReconcile = false;
          pendingRetryReconcile = false;
          scheduleReconcile(400);
        } else if (pendingRetryReconcile && isCanvasStillActive()) {
          pendingRetryReconcile = false;
          scheduleReconcile(450, true);
        } else if (retryDelay && isCanvasStillActive()) {
          scheduleReconcile(retryDelay, true);
        }
      }
    };

    const scheduleReconcile = (delayMs = 350, isRetryAttempt = false) => {
      if (!isCanvasStillActive() || typeof window === 'undefined') return;
      clearReconcileTimer();
      const cooldownRemaining = Math.max(0, 1500 - (Date.now() - lastReconcileAt));
      reconcileTimer = window.setTimeout(() => {
        reconcileTimer = null;
        void runReconcile(isRetryAttempt);
      }, Math.max(delayMs, cooldownRemaining));
    };

    let unsubscribe: (() => void) | null = null;
    let connectDelayTimer: number | null = null;
    const startEventStream = () => {
      if (disposed || !isCanvasStillActive()) return;
      const initialLastEventId = getLatestStreamId();
      unsubscribe = subscribeCanvasEvents(
      originCanvasId,
      (evt) => {
        if (!isCanvasStillActive()) return;
        lastSseActivityAt = Date.now();
        const runtime = useRuntimeStore.getState();
        const canvasStore = useCanvasStore.getState();
        const currentUserId = useAuthStore.getState().user?.id;
        const soundEnabled = Boolean(canvasStore.canvasSettings.agent_sound);

        if ((evt.type === 'canvas.patch' || evt.type === 'canvas.remove') && evt.data.origin === canvasOrigin) return;
        if (evt.type === 'canvas.patch' && evt.data.resync) {
          scheduleReconcile(100);
          return;
        }
        if (evt.type === 'canvas.patch') {
          const rawNodes = (evt.data.nodes as Record<string, unknown>[] | undefined) ?? [];
          const rawEdges = (evt.data.edges as Record<string, unknown>[] | undefined) ?? [];
          if (reconcileInFlight) {
            for (const rn of rawNodes) {
              if (rn?.id != null) sseTouchedNodeIds.add(String(rn.id));
            }
            for (const re of rawEdges) {
              if (re?.id != null) sseTouchedEdgeIds.add(String(re.id));
            }
          }
          const pending = rawNodes.map((node) => String(node.id)).filter(canvasStore.hasPendingNodeMutation);
          if (pending.length) {
            void flushPendingNodeMutations(pending).then(() => {
              if (isCanvasStillActive()) scheduleReconcile(100);
            });
          }
          canvasStore.upsertServerNodesAndEdges(rawNodes, rawEdges);

          const touchedIds: string[] = [];
          const runtimePatches: Record<string, Partial<NodeRuntimeInfo>> = {};
          for (const rn of rawNodes) {
            const nid = rn?.id ? String(rn.id) : '';
            if (!nid) continue;
            touchedIds.push(nid);
            const out = rn.output as MediaNodeData['output'] | undefined;
            if (typeof rn.status === 'string' && rn.status) {
              const st = rn.status as NodeStatus;
              const prevNodeRt = runtime.nodeRuntime[nid];
              const isActiveSt = st === 'generating' || st === 'planning' || st === 'queued';
              runtimePatches[nid] = {
                status: st,
                progress:
                  st === 'done'
                    ? 100
                    : st === 'idle' || st === 'failed'
                      ? 0
                      : prevNodeRt && isActiveSt && prevNodeRt.status === st
                        ? Math.max(prevNodeRt.progress, 15)
                        : 15,
                lockedByAgent: isActiveSt,
                ...(st === 'done' || st === 'idle' ? { message: '' } : {}),
                ...(!isActiveSt ? { stage: undefined, startedAt: undefined } : {}),
                ...(st !== 'generating' && st !== 'queued'
                  ? { gracefulLanding: undefined }
                  : {}),
              };
            } else if (out?.url || out?.text) {
              runtimePatches[nid] = {
                status: 'done',
                progress: 100,
                lockedByAgent: false,
                message: '',
                stage: undefined,
                startedAt: undefined,
                gracefulLanding: undefined,
              };
            }
          }
          if (Object.keys(runtimePatches).length > 0) {
            runtime.setNodeRuntimesBatch(runtimePatches);
          }

          if (evt.data.actor === 'agent' && touchedIds.length > 0) {
            runtime.pulseFlashingNodes(touchedIds);
          }

          if (typeof evt.data.canvas_title === 'string' && evt.data.canvas_title.trim()) {
            const newTitle = evt.data.canvas_title.trim();
            useCanvasStore.setState((s) => ({
              canvases: s.canvases.map((c) =>
                c.id === canvasId ? { ...c, title: newTitle } : c,
              ),
            }));
          }
        } else if (evt.type === 'timeline.render_progress') {
          const job = evt.data as unknown as TimelineRenderJob | undefined;
          if (job?.user_id && currentUserId && job.user_id !== currentUserId) return;
          if (job && typeof job.job_id === 'string' && job.job_id) {
            runtime.upsertTimelineRenderJob({
              ...job,
              canvas_id: typeof job.canvas_id === 'string' && job.canvas_id ? job.canvas_id : originCanvasId,
            });
          }
        } else if (evt.type === 'canvas.remove') {
          const nodeIds = Array.isArray(evt.data.node_ids) ? evt.data.node_ids.map(String) : [];
          const edgeIds = Array.isArray(evt.data.edge_ids) ? evt.data.edge_ids.map(String) : [];
          if (reconcileInFlight) {
            for (const nid of nodeIds) sseTouchedNodeIds.add(nid);
            for (const eid of edgeIds) sseTouchedEdgeIds.add(eid);
          }
          canvasStore.applyServerRemovals(nodeIds, edgeIds);
        } else if (evt.type === 'canvas.renamed') {
          const targetCanvasId =
            typeof evt.data.canvas_id === 'string' && evt.data.canvas_id
              ? evt.data.canvas_id
              : canvasId;
          canvasStore.applyServerCanvasRename({
            canvasId: targetCanvasId,
            title: typeof evt.data.title === 'string' ? evt.data.title : null,
            threadId:
              (typeof evt.data.thread_id === 'string' ? evt.data.thread_id : null) ??
              evt.thread_id,
            threadTitle:
              typeof evt.data.thread_title === 'string' ? evt.data.thread_title : null,
          });
        } else if (evt.type === 'thread.compacted') {
          const threadId = resolveEventThreadId(
            evt.thread_id ?? (typeof evt.data.thread_id === 'string' ? evt.data.thread_id : null),
            canvasStore,
            evt.run_id,
            runtime,
          );
          if (!threadId) return;
          const beforeTokens =
            typeof evt.data.before_tokens === 'number' ? evt.data.before_tokens : undefined;
          const afterTokens =
            typeof evt.data.after_tokens === 'number' ? evt.data.after_tokens : undefined;
          const compactedCount =
            typeof evt.data.compacted_count === 'number' ? evt.data.compacted_count : undefined;
          const summary =
            typeof evt.data.summary === 'string' && evt.data.summary.trim()
              ? evt.data.summary.trim()
              : undefined;
          const content =
            typeof evt.data.content === 'string' && evt.data.content.trim()
              ? evt.data.content.trim()
              : beforeTokens !== undefined && afterTokens !== undefined
                ? `已自动归档早期对话 · 上下文从 ~${formatTokens(beforeTokens)} 精简至 ~${formatTokens(afterTokens)}`
                : '已归档整理早期对话记忆';
          const createdAt =
            (typeof evt.data.created_at === 'string' && evt.data.created_at) ||
            evt.timestamp ||
            new Date().toISOString();
          const msgId =
            typeof evt.data.id === 'string' && evt.data.id
              ? evt.data.id
              : `msg_compact_${threadId}_${compactedCount ?? Date.now()}`;

          runtime.appendThreadMessage(threadId, {
            id: msgId,
            role: 'system_compacted',
            content,
            compactionMeta: {
              beforeTokens,
              afterTokens,
              compactedCount,
              summary,
            },
            createdAt,
          });

          const prevUsage = useRuntimeStore.getState().threadContextUsage[threadId];
          const nextTokens = afterTokens ?? prevUsage?.tokens ?? 0;
          const hasSysOrTools =
            prevUsage?.system_tokens !== undefined || prevUsage?.tools_tokens !== undefined;
          const nextMessageTokens =
            afterTokens !== undefined && hasSysOrTools
              ? Math.max(
                  0,
                  afterTokens - (prevUsage?.system_tokens ?? 0) - (prevUsage?.tools_tokens ?? 0),
                )
              : prevUsage?.message_tokens;

          runtime.setThreadContextUsage(threadId, {
            tokens: nextTokens,
            limit_tokens: prevUsage?.limit_tokens ?? DEFAULT_LIMIT_TOKENS,
            precompact_tokens: prevUsage?.precompact_tokens ?? DEFAULT_PRECOMPACT_TOKENS,
            context_window: prevUsage?.context_window ?? DEFAULT_CONTEXT_WINDOW,
            cache_hit_rate: prevUsage?.cache_hit_rate ?? null,
            compacted_count: compactedCount ?? (prevUsage?.compacted_count ?? 0) + 1,
            ...(prevUsage?.system_tokens !== undefined
              ? { system_tokens: prevUsage.system_tokens }
              : {}),
            ...(prevUsage?.tools_tokens !== undefined
              ? { tools_tokens: prevUsage.tools_tokens }
              : {}),
            ...(nextMessageTokens !== undefined ? { message_tokens: nextMessageTokens } : {}),
            ...(summary
              ? { summary_preview: summary }
              : prevUsage?.summary_preview
                ? { summary_preview: prevUsage.summary_preview }
                : {}),
          });
        } else if (evt.type === 'reception.thinking.delta') {
          const threadId = resolveEventThreadId(evt.thread_id, canvasStore, evt.run_id, runtime);
          const delta = String(evt.data.delta ?? '');
          const runId = resolveEventRunId(evt, threadId, runtime);
          if (isRunTerminated(runId)) return;
          queueStreamingDelta(threadId, runId, {
            thinkingDelta: delta,
            isCurrentUser: isEventForCurrentUser(evt.data, currentUserId),
          });
        } else if (evt.type === 'reception.message.delta') {
          const threadId = resolveEventThreadId(evt.thread_id, canvasStore, evt.run_id, runtime);
          const delta = String(evt.data.delta ?? '');
          const newSegment = Boolean(evt.data.new_segment);
          const runId = resolveEventRunId(evt, threadId, runtime);
          if (isRunTerminated(runId)) return;
          queueStreamingDelta(threadId, runId, {
            textDelta: delta,
            newSegment,
            isCurrentUser: isEventForCurrentUser(evt.data, currentUserId),
          });
        } else if (evt.type === 'reception.message.reset_step') {
          const threadId = resolveEventThreadId(evt.thread_id, canvasStore, evt.run_id, runtime);
          const runId = resolveEventRunId(evt, threadId, runtime);
          if (isRunTerminated(runId)) return;
          if (threadId) {
            flushBufferedDeltas(threadId);
            const textLen =
              typeof evt.data.text_len === 'number' ? evt.data.text_len : undefined;
            const thinkingLen =
              typeof evt.data.thinking_len === 'number' ? evt.data.thinking_len : undefined;
            useChatStreamStore
              .getState()
              .resetStreamingStep(threadId, runId, textLen, thinkingLen);
          }
        } else if (evt.type === 'agent.step') {
          const threadId = resolveEventThreadId(evt.thread_id, canvasStore, evt.run_id, runtime);
          const runId = resolveEventRunId(evt, threadId, runtime);
          if (isRunTerminated(runId)) return;
          if (threadId) {
            flushBufferedDeltas(threadId);
          }
          const prevStepCount = threadId
            ? (useChatStreamStore.getState().streamingByThread[threadId]?.steps.length ?? 0)
            : 0;
          const stepItem = parseAgentStep(
            {
              ...evt.data,
              status: evt.data.status ?? 'done',
              timestamp: evt.timestamp ?? evt.data.timestamp,
            },
            prevStepCount + 1,
          );
          if (threadId && stepItem) {
            useChatStreamStore.getState().upsertStreamingStep(threadId, runId, stepItem);
          }
          wakeUpFromWaitingGeneration(
            runtime,
            threadId,
            runId,
            isEventForCurrentUser(evt.data, currentUserId),
          );

          const nodeIds = stepItem?.nodeIds ?? [];
          if (nodeIds.length > 0) {
            runtime.pulseFlashingNodes(nodeIds);
          }

          // Update Agent Cursor to explicit cursor_pos or first affected node's position
          const rawCursorPos = evt.data.cursor_pos as { x?: number; y?: number } | undefined;
          let cursorX: number | null =
            typeof rawCursorPos?.x === 'number' ? rawCursorPos.x : null;
          let cursorY: number | null =
            typeof rawCursorPos?.y === 'number' ? rawCursorPos.y : null;

          if ((cursorX === null || cursorY === null) && nodeIds.length > 0) {
            const latestNodes = useCanvasStore.getState().nodes;
            const firstNode = latestNodes.find((n) => n.id === nodeIds[0]);
            if (firstNode) {
              cursorX =
                firstNode.position.x + Math.max(120, (firstNode.measured?.width ?? 260) - 24);
              cursorY = firstNode.position.y - 34;
            }
          }
          if (cursorX !== null && cursorY !== null) {
            runtime.setAgentCursor({
              x: cursorX,
              y: cursorY,
              label: stepItem?.summary || String(evt.data.tool ?? 'Lumen Agent'),
              color:
                typeof evt.data.agent_color === 'string' && evt.data.agent_color
                  ? evt.data.agent_color
                  : '#5E63F0',
              updatedAt: Date.now(),
            });
          }
        } else if (evt.type === 'agent.viewport') {
          const reqUserId = evt.data.requester_user_id ? String(evt.data.requester_user_id) : '';
          const reqClientId = evt.data.client_id ? String(evt.data.client_id) : '';
          const userMatches = !reqUserId || (Boolean(currentUserId) && reqUserId === currentUserId);
          const tabMatches = !reqClientId || reqClientId === getClientId();
          const nodeIds = Array.isArray(evt.data.node_ids) ? evt.data.node_ids.map(String) : [];

          if (userMatches && tabMatches && nodeIds.length > 0) {
            const highlight = evt.data.highlight !== false;
            const label = typeof evt.data.label === 'string' ? evt.data.label : undefined;
            if (highlight) {
              runtime.pulseFlashingNodes(nodeIds);
            }
            const idleMs = Date.now() - getLastCanvasInteractionAt();
            if (idleMs >= 3000) {
              runtime.setViewportSuggestion(null);
              runtime.requestViewportFocus({ nodeIds, highlight, ts: Date.now() });
            } else {
              runtime.setViewportSuggestion({
                nodeIds,
                label,
                highlight,
                createdAt: Date.now(),
              });
            }
          }
        } else if (evt.type === 'agent.client_action') {
          const explicitActionRunId = extractExplicitRunId(evt);
          if (explicitActionRunId && isRunTerminated(explicitActionRunId)) return;
          const threadId = resolveEventThreadId(
            evt.thread_id,
            canvasStore,
            explicitActionRunId || evt.run_id,
            runtime,
          );
          if (threadId && threadHasDifferentActiveRun(runtime, threadId, explicitActionRunId)) {
            return;
          }
          if (threadId) {
            flushBufferedDeltas(threadId, explicitActionRunId || undefined);
          }
          const actionKind = String(evt.data.action ?? '');
          if (threadId && actionKind === 'suggest_replies') {
            const options = Array.isArray(evt.data.options)
              ? evt.data.options.map(String).filter(Boolean)
              : [];
            if (options.length > 0) {
              runtime.attachSuggestionsToThread(
                threadId,
                options,
                explicitActionRunId || undefined,
              );
            } else if (Array.isArray(evt.data.options)) {
              runtime.clearThreadSuggestions(threadId);
            }
          } else if (threadId) {
            const parsed = parseClientAction(evt.data);
            if (parsed) {
              runtime.attachClientActionToThread(
                threadId,
                parsed,
                explicitActionRunId || undefined,
              );
            }
          }
        } else if (evt.type === 'agent.confirm.request') {
          if (!isEventForCurrentUser(evt.data, currentUserId)) return;
          const explicitConfirmRunId = extractExplicitRunId(evt);
          if (explicitConfirmRunId && isRunTerminated(explicitConfirmRunId)) return;
          const threadId = resolveEventThreadId(
            evt.thread_id ?? (typeof evt.data.thread_id === 'string' ? evt.data.thread_id : null),
            canvasStore,
            explicitConfirmRunId || evt.run_id,
            runtime,
          );
          const runId = explicitConfirmRunId || resolveEventRunId(evt, threadId, runtime);
          if (runId && isRunTerminated(runId)) return;
          const confirmItem = parseConfirmItem(evt.data, runId, threadId || null);
          if (confirmItem) {
            runtime.upsertPendingConfirmation(confirmItem);
            if (soundEnabled) playAgentChime('attention');
          }
        } else if (evt.type === 'agent.confirm.resolved') {
          if (!isEventForCurrentUser(evt.data, currentUserId)) return;
          const requestId = String(evt.data.request_id ?? '');
          const prevConfirm = requestId
            ? runtime.pendingConfirmations.find((c) => c.requestId === requestId)
            : undefined;
          if (requestId) {
            runtime.resolvePendingConfirmation(requestId, Boolean(evt.data.approved), {
              cancelled: Boolean(evt.data.cancelled),
              resultPreview:
                typeof evt.data.result_preview === 'string'
                  ? evt.data.result_preview
                  : undefined,
              mediaUrls: Array.isArray(evt.data.media_urls)
                ? evt.data.media_urls.map(String)
                : undefined,
            });
          }
          const resolvedKind = evt.data.kind ?? prevConfirm?.kind;
          if (resolvedKind !== 'mcp_tool_call') {
            const threadId = resolveEventThreadId(
              evt.thread_id ?? (typeof evt.data.thread_id === 'string' ? evt.data.thread_id : null),
              canvasStore,
              evt.run_id,
              runtime,
            );
            const runId = resolveEventRunId(evt, threadId, runtime);
            const parsedSummary = parseChangesetSummary(evt.data.changeset_summary);
            if (runId && parsedSummary) {
              runtime.patchRunChangesetSummary(runId, parsedSummary);
            }
          }
        } else if ((evt.type as string) === 'agent.confirm.updated') {
          if (!isEventForCurrentUser(evt.data, currentUserId)) return;
          const d = evt.data;
          const requestId = String(d.request_id ?? d.requestId ?? '').trim();
          const nextStatus = String(d.status ?? '').trim();
          const lastError =
            typeof d.last_error === 'string'
              ? d.last_error
              : typeof d.lastError === 'string'
                ? d.lastError
                : null;
          if (requestId && nextStatus === 'pending') {
            useRuntimeStore.getState().setPendingConfirmationError(requestId, lastError);
          }
        } else if (evt.type === 'run.waiting_generation') {
          const threadId = resolveEventThreadId(evt.thread_id, canvasStore, evt.run_id, runtime);
          const runId = resolveEventRunId(evt, threadId, runtime);
          if (runId && isRunTerminated(runId)) return;
          if (threadId) {
            flushBufferedDeltas(threadId);
          }
          const pendingTaskIds = Array.isArray(evt.data.pending_task_ids)
            ? evt.data.pending_task_ids.map(String)
            : [];
          const rawTitles = evt.data.titles ?? evt.data.pending_titles ?? evt.data.waiting_titles;
          const titles = Array.isArray(rawTitles) ? rawTitles.map(String) : [];
          runtime.setActiveRun(runId || runtime.activeRunId, 'waiting_generation', threadId || undefined);
          if (threadId) {
            runtime.setStreamingWaitingGeneration(threadId, runId, { pendingTaskIds, titles });
          }
          if (isEventForCurrentUser(evt.data, currentUserId)) {
            runtime.setComposerBanner({ kind: 'waiting_generation', titles });
          }
        } else if (evt.type === 'run.cost') {
          const threadId = resolveEventThreadId(evt.thread_id, canvasStore, evt.run_id, runtime);
          const runId = resolveEventRunId(evt, threadId, runtime);
          const parsedCost = parseCostState(evt.data);
          if (runId && parsedCost) {
            runtime.setRunCost(runId, parsedCost);
          }
        } else if (evt.type === 'run.steer.queued') {
          const threadId = resolveEventThreadId(
            evt.thread_id ?? (typeof evt.data.thread_id === 'string' ? evt.data.thread_id : null),
            canvasStore,
            evt.run_id,
            runtime,
          );
          const runId = resolveEventRunId(evt, threadId, runtime);
          const steerId = String(
            evt.data.message_id ?? evt.data.id ?? `steer_${Date.now()}`,
          );
          const content = String(evt.data.content ?? '').trim();
          const { styleCardIds, styleTitles } = normalizePairedStyleIdsAndTitles(
            evt.data.style_card_ids,
            evt.data.style_titles,
            3,
          );
          if (content || styleCardIds.length > 0) {
            runtime.addQueuedSteer({
              id: steerId,
              content,
              threadId: threadId || null,
              runId: runId || null,
              ...(styleCardIds.length > 0 ? { styleCardIds } : {}),
              ...(styleTitles.length > 0 ? { styleTitles } : {}),
            });
          }
        } else if (evt.type === 'run.steer.consumed') {
          const threadId = resolveEventThreadId(
            evt.thread_id ?? (typeof evt.data.thread_id === 'string' ? evt.data.thread_id : null),
            canvasStore,
            evt.run_id,
            runtime,
          );
          const runId = resolveEventRunId(evt, threadId, runtime);
          const rawIds = Array.isArray(evt.data.message_ids)
            ? evt.data.message_ids.map(String).filter(Boolean)
            : typeof evt.data.message_id === 'string' && evt.data.message_id
              ? [evt.data.message_id]
              : undefined;
          runtime.consumeQueuedSteers({
            runId: runId || null,
            threadId: threadId || null,
            messageIds: rawIds,
          });
        } else if (evt.type === 'run.steer.removed') {
          const threadId = resolveEventThreadId(
            evt.thread_id ?? (typeof evt.data.thread_id === 'string' ? evt.data.thread_id : null),
            canvasStore,
            evt.run_id,
            runtime,
          );
          const steerId = String(evt.data.message_id ?? evt.data.id ?? '');
          const content = typeof evt.data.content === 'string' ? evt.data.content : undefined;
          const styleCardIds = Array.isArray(evt.data.style_card_ids)
            ? evt.data.style_card_ids
                .map((s) => String(s ?? '').trim())
                .filter(Boolean)
            : undefined;
          if (steerId) {
            runtime.removeQueuedSteer(steerId, {
              threadId: threadId || null,
              content,
              ...(styleCardIds && styleCardIds.length > 0 ? { styleCardIds } : {}),
            });
          }
        } else if (evt.type === 'task.plan.created') {
          const planRunId =
            (evt.run_id ? String(evt.run_id) : '') ||
            (typeof evt.data.run_id === 'string' ? evt.data.run_id : '');
          if (planRunId && isRunTerminated(planRunId)) return;
          const rawTasks = (evt.data.tasks as Record<string, unknown>[] | undefined) ?? [];
          const mappedTasks: TaskBoardItem[] = rawTasks
            .map((t) => mapRawTaskBoardItem(t, evt.run_id, evt.thread_id, false))
            .filter((t) => Boolean(t.id));
          if (mappedTasks.length > 0) {
            runtime.upsertTaskBoardItems(mappedTasks);
            if (
              !mappedTasks.some((t) => t.awaitingApproval) &&
              isEventForCurrentUser(evt.data, currentUserId)
            ) {
              runtime.setComposerBanner({
                kind: 'delivered',
                agentText: `已派发 ${mappedTasks.length} 项并行生成任务`,
              });
            }
          }
        } else if (evt.type === 'reception.message.done') {
          const explicitRunId = extractExplicitRunId(evt);
          const threadId = resolveEventThreadId(
            evt.thread_id,
            canvasStore,
            explicitRunId || evt.run_id,
            runtime,
          );
          const isInterim = Boolean(evt.data.interim);
          const serverId = typeof evt.data.id === 'string' && evt.data.id ? evt.data.id : '';

          if (explicitRunId && isRunTerminated(explicitRunId)) {
            const existingMsgs = threadId
              ? (useRuntimeStore.getState().messagesByThread[threadId] ?? [])
              : [];
            const alreadyExists = Boolean(
              serverId && existingMsgs.some((m) => m.id === serverId),
            );
            if (isInterim || alreadyExists) {
              return;
            }
          }

          const rawPrevStream = threadId
            ? useChatStreamStore.getState().streamingByThread[threadId]
            : undefined;
          const streamMatchesRun = doesThreadStreamMatchRun(rawPrevStream, explicitRunId);
          if (threadId && streamMatchesRun) {
            flushBufferedDeltas(threadId, explicitRunId || undefined);
          }

          const prevStreamAfterFlush = threadId
            ? useChatStreamStore.getState().streamingByThread[threadId]
            : undefined;
          const matchedStream = doesThreadStreamMatchRun(prevStreamAfterFlush, explicitRunId)
            ? prevStreamAfterFlush
            : undefined;

          const reply = String(evt.data.reply ?? evt.data.content ?? '');
          const fallbackRunId = !explicitRunId
            ? resolveEventRunId(evt, threadId, runtime)
            : '';
          const runId =
            explicitRunId ||
            (matchedStream?.runId && matchedStream.runId !== 'pending'
              ? matchedStream.runId
              : '') ||
            (fallbackRunId && fallbackRunId !== 'pending' ? fallbackRunId : '') ||
            undefined;
          const otherRunActive = threadHasDifferentActiveRun(
            useRuntimeStore.getState(),
            threadId,
            explicitRunId,
          );
          const errorCode =
            typeof evt.data.error_code === 'string' && evt.data.error_code
              ? evt.data.error_code
              : undefined;
          const isNonFatalStopCode =
            errorCode === 'step_limit_reached' || errorCode === 'loop_breaker';
          const isError =
            typeof evt.data.is_error === 'boolean'
              ? evt.data.is_error
              : Boolean(evt.data.error || (errorCode && !isNonFatalStopCode));

          if (threadId && (reply || evt.data.changeset_summary || evt.data.client_actions || isError)) {
            const rawSec = evt.data.thinking_seconds;
            const thinkingSeconds =
              rawSec === null
                ? null
                : typeof rawSec === 'number'
                  ? rawSec
                  : undefined;
            const reasoning =
              typeof evt.data.reasoning === 'string' && evt.data.reasoning
                ? evt.data.reasoning
                : undefined;
            const searchSources = Array.isArray(evt.data.search_sources)
              ? (evt.data.search_sources as SearchSourceItem[])
              : undefined;
            const steps = Array.isArray(evt.data.steps)
              ? evt.data.steps
                  .map((s, idx) => parseAgentStep(s, idx + 1))
                  .filter((x): x is AgentStepItem => Boolean(x))
              : undefined;
            const changesetSummary = parseChangesetSummary(evt.data.changeset_summary);
            const suggestions = Array.isArray(evt.data.suggestions)
              ? evt.data.suggestions
                  .filter((x): x is string => typeof x === 'string' && x.trim().length > 0)
              : undefined;
            const clientActions = Array.isArray(evt.data.client_actions)
              ? evt.data.client_actions
                  .map((a) => parseClientAction(a))
                  .filter((x): x is AgentClientAction => Boolean(x))
              : undefined;
            const costBreakdown =
              evt.data.cost_breakdown && typeof evt.data.cost_breakdown === 'object'
                ? parseCostBreakdown(evt.data.cost_breakdown)
                : undefined;
            const entityLinks = parseEntityLinks(
              evt.data.entity_links ?? evt.data.entityLinks,
            );

            let mergedClientActions: AgentClientAction[] | undefined;
            if (clientActions && clientActions.length > 0) {
              let combined = dedupeClientActions(matchedStream?.clientActions ?? []);
              for (const act of clientActions) {
                combined = upsertClientActionList(combined, act);
              }
              mergedClientActions = combined;
            } else if (matchedStream?.clientActions && matchedStream.clientActions.length > 0) {
              mergedClientActions = dedupeClientActions(matchedStream.clientActions);
            }

            const hasChoiceCard = Boolean(
              mergedClientActions?.some(
                (a) => a.action === 'ask_specs' || a.action === 'compare_candidates',
              ),
            );
            const explicitEmptySuggestions =
              Array.isArray(evt.data.suggestions) && evt.data.suggestions.length === 0;
            const mergedSuggestions = hasChoiceCard
              ? undefined
              : suggestions && suggestions.length > 0
                ? suggestions
                : explicitEmptySuggestions
                  ? undefined
                  : matchedStream?.suggestions && matchedStream.suggestions.length > 0
                    ? matchedStream.suggestions
                    : undefined;

            runtime.finalizeThreadStreamMessage(threadId, {
              id: serverId || `msg_done_${Date.now()}`,
              role: 'assistant',
              content: reply,
              isError: isError || undefined,
              thinkingSeconds,
              reasoning,
              searchSources: searchSources && searchSources.length > 0 ? searchSources : undefined,
              runId,
              steps: steps && steps.length > 0 ? steps : undefined,
              changesetSummary,
              costCny: typeof evt.data.cost_cny === 'number' ? evt.data.cost_cny : undefined,
              costBreakdown,
              budgetCny:
                typeof evt.data.budget_cny === 'number'
                  ? evt.data.budget_cny
                  : evt.data.budget_cny === null
                    ? null
                    : undefined,
              hasUnpriced: Boolean(evt.data.has_unpriced) || undefined,
              suggestions: mergedSuggestions,
              clientActions: mergedClientActions,
              ...(entityLinks ? { entityLinks } : {}),
              errorCode,
              createdAt: evt.timestamp || new Date().toISOString(),
            });

            if (
              !isError &&
              !otherRunActive &&
              isEventForCurrentUser(evt.data, currentUserId) &&
              (reply.trim().length > 0 ||
                (mergedSuggestions && mergedSuggestions.length > 0) ||
                (mergedClientActions && mergedClientActions.length > 0) ||
                Boolean(changesetSummary && changesetSummary.total > 0))
            ) {
              runtime.setFloatingAgentCard({
                runId,
                threadId,
                content: reply,
                suggestions: mergedSuggestions,
                clientActions: mergedClientActions,
                canRevert: isInterim
                  ? false
                  : Boolean(runId && changesetSummary && changesetSummary.total > 0),
                changesetSummary,
              });
            }
          } else if (threadId && matchedStream) {
            runtime.clearThreadStreaming(threadId, explicitRunId || undefined);
          }

          if (isInterim && !isError) {
            if (!otherRunActive && (!runId || !isRunTerminated(runId))) {
              runtime.setActiveRun(runId || null, 'waiting_generation', threadId || undefined);
            }
          } else {
            if (explicitRunId) {
              runtime.consumeQueuedSteers({ runId: explicitRunId });
            } else if (!otherRunActive) {
              runtime.clearQueuedSteers(threadId || undefined);
            }
            if (!otherRunActive) {
              runtime.clearActiveRunAnnotations(
                explicitRunId || runId || undefined,
                threadId || undefined,
              );
            }
            if (explicitRunId) {
              markRunTerminated(explicitRunId);
            } else if (runId) {
              markRunTerminated(runId);
            }
            if (!otherRunActive) {
              runtime.setActiveRun(
                explicitRunId || runId || null,
                isError ? 'failed' : 'completed',
                threadId || undefined,
              );
            }
          }

          if (threadId) {
            const prev = useRuntimeStore.getState().threadContextUsage[threadId];
            const rawUsage =
              evt.data.context_usage && typeof evt.data.context_usage === 'object'
                ? (evt.data.context_usage as Record<string, unknown>)
                : null;
            const hasUsageSignal =
              Boolean(rawUsage) ||
              typeof evt.data.context_tokens === 'number' ||
              typeof evt.data.cache_hit_rate === 'number' ||
              evt.data.cache_hit_rate === null ||
              typeof evt.data.compacted_count === 'number';
            if (hasUsageSignal) {
              const mergedRaw: Record<string, unknown> = {
                ...evt.data,
                ...(rawUsage ?? {}),
              };
              runtime.setThreadContextUsage(
                threadId,
                parseThreadContextUsage(mergedRaw, prev),
              );
            }
          }
        } else if (evt.type === 'task.item.updated') {
          const taskId = String(evt.data.task_id ?? evt.data.id ?? '');
          if (taskId) {
            const existingTask = runtime.taskBoard.find((t) => t.id === taskId);
            const status = evt.data.status as TaskBoardItem['status'] | undefined;
            const effectiveStatus = status ?? existingTask?.status;
            const isTerminal =
              effectiveStatus === 'completed' ||
              effectiveStatus === 'failed' ||
              effectiveStatus === 'cancelled';
            const isLive = effectiveStatus === 'running' || effectiveStatus === 'ready';
            const rawModality = evt.data.modality;
            const modality: NodeModality | undefined =
              rawModality === 'text' ||
              rawModality === 'image' ||
              rawModality === 'video' ||
              rawModality === 'audio'
                ? rawModality
                : undefined;
            const rawStage =
              typeof evt.data.stage === 'string' && evt.data.stage.trim()
                ? evt.data.stage.trim()
                : typeof evt.data.status_message === 'string' && evt.data.status_message.trim()
                  ? evt.data.status_message.trim()
                  : undefined;
            const rawStatusMsg =
              typeof evt.data.status_message === 'string' && evt.data.status_message.trim()
                ? evt.data.status_message.trim()
                : rawStage;
            const rawStartedAt =
              typeof evt.data.started_at === 'string' && evt.data.started_at.trim()
                ? evt.data.started_at.trim()
                : undefined;
            const effectiveStartedAt =
              rawStartedAt ??
              existingTask?.startedAt ??
              (effectiveStatus === 'running'
                ? evt.timestamp || new Date().toISOString()
                : undefined);
            const nextProgress =
              typeof evt.data.progress === 'number'
                ? evt.data.progress
                : status === 'completed'
                  ? 100
                  : undefined;
            const nextGracefulLanding = isTerminal
              ? false
              : typeof evt.data.graceful_landing === 'boolean'
                ? isLive && evt.data.graceful_landing
                : undefined;

            runtime.updateTaskBoardItem(taskId, {
              ...(status ? { status } : {}),
              ...(nextProgress !== undefined ? { progress: nextProgress } : {}),
              ...(status && status !== 'pending'
                ? { awaitingApproval: false }
                : 'awaiting_approval' in evt.data
                  ? { awaitingApproval: Boolean(evt.data.awaiting_approval) }
                  : {}),
              ...('superseded_unapproved' in evt.data
                ? { supersededUnapproved: Boolean(evt.data.superseded_unapproved) }
                : {}),
              ...(nextGracefulLanding !== undefined
                ? { gracefulLanding: nextGracefulLanding }
                : {}),
              ...(isTerminal
                ? { stage: '', statusMessage: '' }
                : {
                    ...(rawStage ? { stage: rawStage } : {}),
                    ...(rawStatusMsg ? { statusMessage: rawStatusMsg } : {}),
                  }),
              ...(effectiveStartedAt ? { startedAt: effectiveStartedAt } : {}),
              ...(typeof evt.data.estimated_cny === 'number'
                ? { estimatedCny: evt.data.estimated_cny }
                : {}),
              ...(typeof evt.data.model_spec === 'string' && evt.data.model_spec
                ? { modelSpec: evt.data.model_spec }
                : {}),
              ...(modality ? { modality } : {}),
              ...(Array.isArray(evt.data.depends_on)
                ? { dependsOn: evt.data.depends_on.map(String) }
                : {}),
            });

            // Cross-sync target canvas node runtime so node card & TaskBoard never disagree
            const targetNodeId =
              (typeof evt.node_id === 'string' && evt.node_id) || existingTask?.targetNodeId;
            if (targetNodeId) {
              const prevNodeRt = runtime.nodeRuntime[targetNodeId];
              if (isLive) {
                const syncedNodeStatus: NodeStatus =
                  effectiveStatus === 'running' ? 'generating' : 'queued';
                const syncedStage = rawStage ?? prevNodeRt?.stage;
                const syncedMessage = rawStatusMsg ?? rawStage ?? prevNodeRt?.message;
                const syncedProgress =
                  nextProgress !== undefined
                    ? nextProgress
                    : (prevNodeRt?.progress ?? existingTask?.progress ?? 0);
                runtime.setNodeRuntime(targetNodeId, {
                  status: syncedNodeStatus,
                  progress: syncedProgress,
                  ...(syncedMessage !== undefined ? { message: syncedMessage } : {}),
                  ...(syncedStage !== undefined ? { stage: syncedStage } : {}),
                  ...(effectiveStartedAt ? { startedAt: effectiveStartedAt } : {}),
                  lockedByAgent: true,
                  ...(nextGracefulLanding !== undefined
                    ? { gracefulLanding: nextGracefulLanding || undefined }
                    : {}),
                });
              } else if (
                status === 'cancelled' &&
                prevNodeRt &&
                (prevNodeRt.status === 'generating' ||
                  prevNodeRt.status === 'queued' ||
                  prevNodeRt.gracefulLanding)
              ) {
                const targetCanvasNode = canvasStore.nodes.find(
                  (n) => n.id === targetNodeId && n.type === 'mediaNode',
                );
                const hasExistingOutput = Boolean(
                  targetCanvasNode &&
                    targetCanvasNode.type === 'mediaNode' &&
                    (targetCanvasNode.data.output?.url ||
                      (typeof targetCanvasNode.data.output?.text === 'string' &&
                        targetCanvasNode.data.output.text.trim().length > 0)),
                );
                const nextStatus: NodeStatus = hasExistingOutput ? 'done' : 'idle';
                runtime.setNodeRuntime(targetNodeId, {
                  status: nextStatus,
                  progress: nextStatus === 'done' ? 100 : 0,
                  lockedByAgent: false,
                  gracefulLanding: undefined,
                  stage: undefined,
                  startedAt: undefined,
                  message: '',
                });
              }
            }
          }
        } else if (evt.type === 'node.status' && evt.node_id) {
          const st = (evt.data.status as NodeStatus) ?? 'generating';
          const prevNodeRt = runtime.nodeRuntime[evt.node_id];
          const isNodeLive = st === 'generating' || st === 'queued';
          const prevWasLive =
            prevNodeRt?.status === 'generating' ||
            prevNodeRt?.status === 'queued' ||
            prevNodeRt?.status === 'planning';
          const hasExplicitProgress = typeof evt.data.progress === 'number';
          const progressNum = hasExplicitProgress
            ? Number(evt.data.progress)
            : st === 'done'
              ? 100
              : isNodeLive && prevWasLive
                ? (prevNodeRt?.progress ?? 0)
                : 0;
          const rawMsg =
            (evt.data.message as string | undefined) ?? (evt.data.error as string | undefined);
          const rawStage =
            typeof evt.data.stage === 'string' && evt.data.stage.trim()
              ? evt.data.stage.trim()
              : typeof rawMsg === 'string' && rawMsg.trim() && isNodeLive
                ? rawMsg.trim()
                : undefined;
          const rawStartedAt =
            typeof evt.data.started_at === 'string' && evt.data.started_at.trim()
              ? evt.data.started_at.trim()
              : isNodeLive
                ? ((prevWasLive ? prevNodeRt?.startedAt : undefined) ??
                  (st === 'generating' ? evt.timestamp || new Date().toISOString() : undefined))
                : undefined;

          const rawSkipReason =
            typeof evt.data.last_skip_reason === 'string' && evt.data.last_skip_reason.trim()
              ? evt.data.last_skip_reason.trim()
              : undefined;

          runtime.setNodeRuntime(evt.node_id, {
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
          });

          // Cross-sync live TaskBoard items targeting this node so TaskBoard & canvas card stay aligned
          const liveTasksForNode = runtime.taskBoard.filter(
            (t) =>
              t.targetNodeId === evt.node_id &&
              (t.status === 'running' || t.status === 'ready') &&
              (!evt.run_id || !t.runId || t.runId === evt.run_id),
          );
          for (const tk of liveTasksForNode) {
            if (isNodeLive) {
              runtime.updateTaskBoardItem(tk.id, {
                ...(hasExplicitProgress ? { progress: progressNum } : {}),
                ...(rawStage ? { stage: rawStage, statusMessage: rawStage } : {}),
                ...(rawStartedAt && !tk.startedAt ? { startedAt: rawStartedAt } : {}),
                ...(typeof evt.data.graceful_landing === 'boolean'
                  ? { gracefulLanding: evt.data.graceful_landing }
                  : {}),
              });
            } else if (evt.data.graceful_landing === false) {
              runtime.updateTaskBoardItem(tk.id, { gracefulLanding: false });
            }
          }
        } else if (evt.type === 'node.output' && evt.node_id) {
          if (reconcileInFlight) {
            sseTouchedNodeIds.add(evt.node_id);
          }
          const out = evt.data.output as MediaNodeData['output'];
          const current = canvasStore.nodes.find((n) => n.id === evt.node_id);
          const currentMax =
            current?.type === 'mediaNode'
              ? Math.max(
                  Number(current.data.output?.versions_max_version ?? 0),
                  ...(current.data.output?.versions ?? []).map((v) => v.version),
                )
              : 0;
          if (typeof evt.data.version === 'number' && evt.data.version < currentMax) return;
          const prompt = evt.data.prompt as string | undefined;
          const isGracefulLanded = Boolean(evt.data.graceful_landed);
          const landedTitle =
            typeof evt.data.node_title === 'string' && evt.data.node_title.trim()
              ? evt.data.node_title.trim()
              : (() => {
                  const found = canvasStore.nodes.find((n) => n.id === evt.node_id);
                  return typeof found?.data?.title === 'string' && found.data.title.trim()
                    ? found.data.title.trim()
                    : '媒体节点';
                })();
          const keepLocalPrompt =
            runtime.localEditingNodeId === evt.node_id ||
            useCanvasStore.getState().hasPendingNodeMutation(evt.node_id);
          canvasStore.updateNodeData(
            evt.node_id,
            {
              output: out,
              ...(typeof prompt === 'string' && !keepLocalPrompt ? { prompt } : {}),
            },
            false,
          );
          if (isGracefulLanded) {
            runtime.showToast(`此前已扣费生成的「${landedTitle}」已完成并保留至画布`, 'success');
          }
          runtime.setNodeRuntime(evt.node_id, {
            status: 'done',
            progress: 100,
            message: '',
            stage: undefined,
            startedAt: undefined,
            lockedByAgent: false,
            gracefulLanding: undefined,
          });
        } else if (evt.type === 'run.started' && evt.run_id) {
          if (isRunTerminated(evt.run_id)) return;
          const threadId = resolveEventThreadId(evt.thread_id, canvasStore, evt.run_id, runtime);
          if (threadId && threadHasDifferentActiveRun(runtime, threadId, evt.run_id)) return;
          if (threadId) {
            flushBufferedDeltas(threadId);
            const isApprovalReplaced = Boolean(evt.data.approval_replaced);
            if (isApprovalReplaced) {
              const repMsgId =
                typeof evt.data.replaced_message_id === 'string' && evt.data.replaced_message_id
                  ? evt.data.replaced_message_id
                  : '';
              const repMsgText =
                typeof evt.data.replaced_message_text === 'string' && evt.data.replaced_message_text
                  ? evt.data.replaced_message_text
                  : '已取消上一版待确认生成，按新指令重新调整';
              const beforeUserMsgId =
                typeof evt.data.before_user_message_id === 'string' &&
                evt.data.before_user_message_id
                  ? evt.data.before_user_message_id
                  : undefined;
              if (repMsgId) {
                runtime.upsertApprovalReplacedMessage(threadId, {
                  id: repMsgId,
                  content: repMsgText,
                  runId: evt.run_id,
                  beforeMessageId: beforeUserMsgId,
                  isOptimistic: false,
                });
              }
            }
            const curBanner = useRuntimeStore.getState().composerBanner;
            if (
              curBanner?.kind === 'waiting_approval' &&
              (!curBanner.runId || curBanner.runId === evt.run_id)
            ) {
              runtime.setComposerBanner(null);
            }
            const forCurrentUser = isEventForCurrentUser(evt.data, currentUserId);
            runtime.setActiveRun(evt.run_id, 'running', threadId, undefined, {
              preserveGlobalIfOtherLive: !forCurrentUser,
            });
            runtime.startThreadStreaming(
              threadId,
              evt.run_id,
              isApprovalReplaced ? { resetForNewTurn: true } : undefined,
            );
          }
        } else if (evt.type === 'run.waiting_approval' && evt.run_id) {
          if (isRunTerminated(evt.run_id)) return;
          const threadId = resolveEventThreadId(evt.thread_id, canvasStore, evt.run_id, runtime);
          if (threadId) {
            flushBufferedDeltas(threadId, evt.run_id);
          }
          const rawApprovalTasks = Array.isArray(evt.data.tasks)
            ? (evt.data.tasks as Record<string, unknown>[])
            : Array.isArray(evt.data.pending_tasks)
              ? (evt.data.pending_tasks as Record<string, unknown>[])
              : [];
          if (rawApprovalTasks.length > 0) {
            const mappedApprovalTasks = rawApprovalTasks
              .map((t) => mapRawTaskBoardItem(t, evt.run_id, threadId || null, true))
              .filter((t) => Boolean(t.id));
            if (mappedApprovalTasks.length > 0) {
              runtime.upsertTaskBoardItems(mappedApprovalTasks);
            }
          } else if (Array.isArray(evt.data.pending_task_ids)) {
            const pendingIdSet = new Set(evt.data.pending_task_ids.map(String));
            const patchedTasks = runtime.taskBoard
              .filter(
                (t) => pendingIdSet.has(t.id) && t.status === 'pending' && !t.awaitingApproval,
              )
              .map((t) => ({ ...t, awaitingApproval: true }));
            if (patchedTasks.length > 0) {
              runtime.upsertTaskBoardItems(patchedTasks);
            }
          } else {
            const patchedTasks = runtime.taskBoard
              .filter((t) => t.runId === evt.run_id && t.status === 'pending' && !t.awaitingApproval)
              .map((t) => ({ ...t, awaitingApproval: true }));
            if (patchedTasks.length > 0) {
              runtime.upsertTaskBoardItems(patchedTasks);
            }
          }
          const rawTitles =
            evt.data.pending_titles ?? evt.data.waiting_titles ?? evt.data.titles;
          const titles = Array.isArray(rawTitles) ? rawTitles.map(String) : [];
          const approvalPlanNote =
            typeof evt.data.approval_plan_note === 'string' && evt.data.approval_plan_note.trim()
              ? evt.data.approval_plan_note.trim()
              : undefined;
          if (isEventForCurrentUser(evt.data, currentUserId)) {
            runtime.setActiveRun(
              evt.run_id,
              'waiting_approval',
              threadId || undefined,
              approvalPlanNote,
            );
            runtime.setWaitingApprovalMinimized(false);
            runtime.setComposerBanner({
              kind: 'waiting_approval',
              runId: evt.run_id,
              titles,
            });
            if (soundEnabled) playAgentChime('attention');
          } else {
            runtime.setActiveRun(evt.run_id, 'waiting_generation', threadId || undefined);
          }
        } else if (evt.type === 'run.completed') {
          const completedRunId = extractExplicitRunId(evt);
          const rawCount = evt.data.completed_count;
          const count =
            rawCount !== undefined && rawCount !== null
              ? Number(rawCount)
              : runtime.taskBoard.filter(
                  (t) =>
                    t.status === 'completed' &&
                    (!completedRunId || !t.runId || t.runId === completedRunId),
                ).length;
          const lastTask = [...runtime.taskBoard]
            .reverse()
            .find(
              (t) =>
                !t.supersededUnapproved &&
                (!completedRunId || !t.runId || t.runId === completedRunId),
            );
          const lastNodeId =
            typeof evt.data.last_node_id === 'string' && evt.data.last_node_id
              ? evt.data.last_node_id
              : lastTask?.targetNodeId;
          const threadId = resolveEventThreadId(
            evt.thread_id,
            canvasStore,
            completedRunId || evt.run_id,
            runtime,
          );
          const completedEntityLinks = parseEntityLinks(
            evt.data.entity_links ?? evt.data.entityLinks,
          );
          if (threadId && completedEntityLinks) {
            const threadMsgs = useRuntimeStore.getState().messagesByThread[threadId] ?? [];
            for (let i = threadMsgs.length - 1; i >= 0; i -= 1) {
              const cand = threadMsgs[i];
              if (
                cand.role === 'assistant' &&
                (!completedRunId || !cand.runId || cand.runId === completedRunId)
              ) {
                runtime.patchThreadMessage(threadId, cand.id, {
                  entityLinks: completedEntityLinks,
                });
                break;
              }
            }
          }

          const prevStream = threadId
            ? useChatStreamStore.getState().streamingByThread[threadId]
            : undefined;
          const streamMatchesRun = doesThreadStreamMatchRun(prevStream, completedRunId);
          const otherRunActive = threadHasDifferentActiveRun(runtime, threadId, completedRunId);
          if (threadId && streamMatchesRun) {
            flushBufferedDeltas(threadId, completedRunId || undefined);
            runtime.clearThreadStreaming(threadId, completedRunId || undefined);
          }
          if (completedRunId) {
            markRunTerminated(completedRunId);
          }
          if (completedRunId) {
            runtime.consumeQueuedSteers({ runId: completedRunId });
          } else if (!otherRunActive) {
            runtime.clearQueuedSteers(threadId || undefined);
          }
          if (!otherRunActive) {
            runtime.clearActiveRunAnnotations(
              completedRunId || undefined,
              threadId || undefined,
            );
          }
          if (!otherRunActive) {
            runtime.setActiveRun(completedRunId || null, 'completed', threadId || undefined);
          }

          const isInitiator = isEventForCurrentUser(evt.data, currentUserId);
          if (isInitiator && !otherRunActive) {
            runtime.setWaitingApprovalMinimized(false);
          }
          const curCard = useRuntimeStore.getState().floatingAgentCard;
          const hasMatchingFloatingCard = Boolean(
            curCard && (!completedRunId || !curCard.runId || curCard.runId === completedRunId),
          );

          if (isInitiator && hasMatchingFloatingCard && curCard) {
            runtime.setFloatingAgentCard({
              ...curCard,
              runId: completedRunId || curCard.runId,
              completedCount: count,
              lastNodeId: lastNodeId ?? curCard.lastNodeId,
              canRevert: Boolean(
                curCard.canRevert || (count > 0 && (completedRunId || curCard.runId)),
              ),
            });
          }

          const curBanner = useRuntimeStore.getState().composerBanner;
          if (isInitiator && count > 0 && !hasMatchingFloatingCard && !otherRunActive) {
            runtime.setComposerBanner({
              kind: 'completed',
              count,
              nodeId: lastNodeId,
            });
          } else if (
            isInitiator &&
            !otherRunActive &&
            curBanner &&
            (curBanner.kind === 'delivered' ||
              curBanner.kind === 'waiting_generation' ||
              (curBanner.kind === 'waiting_approval' &&
                (!completedRunId || !curBanner.runId || curBanner.runId === completedRunId)))
          ) {
            runtime.setComposerBanner(null);
          }

          if (isInitiator && count > 0 && soundEnabled) {
            playAgentChime('done');
          }
        } else if (evt.type === 'run.failed') {
          const errMsg =
            (evt.data.error as string | undefined) ||
            '部分节点生成失败，可在节点或会话卡片点击「重试」';
          const errorCode =
            typeof evt.data.error_code === 'string' && evt.data.error_code
              ? evt.data.error_code
              : undefined;
          const serverMsgId =
            typeof evt.data.message_id === 'string' && evt.data.message_id
              ? evt.data.message_id
              : '';
          const evtRunId = extractExplicitRunId(evt);
          const threadId = resolveEventThreadId(
            evt.thread_id,
            canvasStore,
            evtRunId || evt.run_id,
            runtime,
          );
          const prevStream = threadId
            ? useChatStreamStore.getState().streamingByThread[threadId]
            : undefined;
          const streamMatchesRun = doesThreadStreamMatchRun(prevStream, evtRunId);
          const otherRunActive = threadHasDifferentActiveRun(runtime, threadId, evtRunId);
          if (threadId && streamMatchesRun) {
            flushBufferedDeltas(threadId, evtRunId || undefined);
          }
          if (threadId) {
            const existingMsgs = useRuntimeStore.getState().messagesByThread[threadId] ?? [];
            const existingErr = existingMsgs.find(
              (m) =>
                (serverMsgId && m.id === serverMsgId) ||
                (evtRunId && m.role === 'assistant' && m.runId === evtRunId && m.isError),
            );
            if (existingErr) {
              if (streamMatchesRun) {
                runtime.clearThreadStreaming(threadId, evtRunId || undefined);
              }
              runtime.patchThreadMessage(threadId, existingErr.id, {
                isError: true,
                ...(errorCode ? { errorCode } : {}),
              });
            } else if (evt.data.error) {
              runtime.finalizeThreadStreamMessage(threadId, {
                id: serverMsgId || `msg_run_err_${evtRunId || Date.now()}`,
                role: 'assistant',
                isError: true,
                content: String(evt.data.error),
                errorCode,
                runId: evtRunId || undefined,
                createdAt: evt.timestamp || new Date().toISOString(),
              });
            } else if (streamMatchesRun) {
              runtime.clearThreadStreaming(threadId, evtRunId || undefined);
            }
          }
          if (evtRunId) {
            markRunTerminated(evtRunId);
          }
          if (!otherRunActive) {
            runtime.setActiveRun(evtRunId || null, 'failed', threadId || undefined);
          }
          if (evtRunId) {
            runtime.consumeQueuedSteers({ runId: evtRunId });
          } else if (!otherRunActive) {
            runtime.clearQueuedSteers(threadId || undefined);
          }
          if (!otherRunActive) {
            runtime.clearActiveRunAnnotations(
              evtRunId || undefined,
              threadId || undefined,
            );
          }
          if (isEventForCurrentUser(evt.data, currentUserId) && !otherRunActive) {
            runtime.setWaitingApprovalMinimized(false);
            runtime.setComposerBanner({
              kind: 'error',
              text: errMsg,
              errorCode,
            });
            if (soundEnabled) playAgentChime('attention');
          }
        } else if (evt.type === 'run.stopped') {
          const rawStopRunId = extractExplicitRunId(evt);
          const threadId = resolveEventThreadId(
            evt.thread_id,
            canvasStore,
            rawStopRunId || evt.run_id,
            runtime,
          );
          const stopRunId = rawStopRunId || 'latest';
          const prevStream = threadId
            ? useChatStreamStore.getState().streamingByThread[threadId]
            : undefined;
          const streamMatchesRun = doesThreadStreamMatchRun(prevStream, rawStopRunId);
          const otherRunActive = threadHasDifferentActiveRun(runtime, threadId, rawStopRunId);
          if (threadId && streamMatchesRun) {
            flushBufferedDeltas(threadId, rawStopRunId || undefined);
            runtime.clearThreadStreaming(threadId, rawStopRunId || undefined);
          }
          if (rawStopRunId) {
            markRunTerminated(rawStopRunId);
          }
          if (!otherRunActive) {
            runtime.setActiveRun(rawStopRunId || null, 'cancelled', threadId || undefined);
          }
          if (rawStopRunId) {
            runtime.consumeQueuedSteers({ runId: rawStopRunId });
          } else if (!otherRunActive) {
            runtime.clearQueuedSteers(threadId || undefined);
          }
          if (!otherRunActive) {
            runtime.clearActiveRunAnnotations(
              rawStopRunId || undefined,
              threadId || undefined,
            );
          }
          const landingCount = Number(evt.data.landing_count ?? 0);
          if (threadId) {
            runtime.appendThreadMessage(threadId, {
              id: `msg_stop_${stopRunId}`,
              role: 'system_stopped',
              content:
                landingCount > 0
                  ? `你已停止本次回复（${landingCount} 项已发起的生成将收尾落盘，不再执行后续步骤）`
                  : '你已停止本次回复',
              runId: rawStopRunId || undefined,
              createdAt: evt.timestamp || new Date().toISOString(),
            });
          }
          if (isEventForCurrentUser(evt.data, currentUserId) && !otherRunActive) {
            runtime.setWaitingApprovalMinimized(false);
            if (landingCount > 0) {
              const notice = `已停止后续任务；已有 ${landingCount} 项已向模型发起的生成无法撤回，生成完成后将自动保留到对应节点`;
              runtime.setComposerBanner({
                kind: 'delivered',
                agentText: notice,
              });
              runtime.showToast(notice, 'info');
            } else {
              runtime.setComposerBanner({
                kind: 'delivered',
                agentText: '已停止后续未开始的任务',
              });
            }
          }
        } else if (evt.type === 'run.reverted') {
          const revertedRunId = String(evt.data.run_id || evt.run_id || '');
          if (revertedRunId) {
            runtime.markRunMessagesReverted(revertedRunId);
          }
        } else if (evt.type === 'memory.saved') {
          const scope: MemoryScope =
            evt.data.scope === 'user' ||
            evt.data.scope === 'project' ||
            evt.data.scope === 'canvas'
              ? evt.data.scope
              : 'canvas';
          const mem = evt.data.memory as CanvasMemoryItem | undefined;
          if (mem) {
            const replacedId =
              typeof evt.data.replaced_id === 'string' && evt.data.replaced_id
                ? evt.data.replaced_id
                : null;
            const evtUserId =
              (typeof evt.data.user_id === 'string' && evt.data.user_id.trim()) ||
              (typeof evt.data.requester_user_id === 'string' &&
                evt.data.requester_user_id.trim()) ||
              '';
            const targetFldId =
              (typeof evt.data.folder_id === 'string' && evt.data.folder_id.trim()) ||
              canvasStore.activeFolderId ||
              null;
            let replacedMemory: CanvasMemoryItem | null = null;

            if (scope === 'user') {
              if (evtUserId && evtUserId !== currentUserId) {
                return;
              }
              const authState = useAuthStore.getState();
              if (authState.user && authState.token) {
                const prevMems = authState.user.preferences?.memories ?? [];
                replacedMemory = replacedId
                  ? (prevMems.find((m) => m.id === replacedId) ?? null)
                  : null;
                const filtered = replacedId
                  ? prevMems.filter((m) => m.id !== replacedId && m.id !== mem.id)
                  : prevMems.filter((m) => m.id !== mem.id);
                const nextMems = [...filtered, mem];
                bumpUserMemSeq(nextMems);
                authState.setSession(authState.token, {
                  ...authState.user,
                  preferences: {
                    ...authState.user.preferences,
                    memories: nextMems,
                  },
                });
              }
            } else if (scope === 'project') {
              if (targetFldId) {
                const latestStore = useCanvasStore.getState();
                if (targetFldId in latestStore.folderMemoriesById) {
                  const prevMems = latestStore.folderMemoriesById[targetFldId] ?? [];
                  replacedMemory = replacedId
                    ? (prevMems.find((m) => m.id === replacedId) ?? null)
                    : null;
                  const filtered = replacedId
                    ? prevMems.filter((m) => m.id !== replacedId && m.id !== mem.id)
                    : prevMems.filter((m) => m.id !== mem.id);
                  const nextMems = [...filtered, mem];
                  bumpFolderMemSeq(targetFldId, nextMems);
                  runWithoutTemporalHistory(() => {
                    useCanvasStore.setState((s) => {
                      const nextById = {
                        ...s.folderMemoriesById,
                        [targetFldId]: nextMems,
                      };
                      return {
                        folderMemoriesById: nextById,
                        activeFolderMemories: s.activeFolderId
                          ? (nextById[s.activeFolderId] ?? [])
                          : [],
                      };
                    });
                  });
                } else {
                  void latestStore.loadFolderMemories(targetFldId).catch(() => {});
                }
              }
            } else {
              const latestStore = useCanvasStore.getState();
              const prevMems = latestStore.canvasSettings.memories ?? [];
              replacedMemory = replacedId
                ? (prevMems.find((m) => m.id === replacedId) ?? null)
                : null;
              const filtered = replacedId
                ? prevMems.filter((m) => m.id !== replacedId && m.id !== mem.id)
                : prevMems.filter((m) => m.id !== mem.id);
              const nextMems = [...filtered, mem];
              const nextSettings = {
                ...latestStore.canvasSettings,
                memories: nextMems,
              };
              bumpCanvasSettingsSeq(canvasId || latestStore.activeCanvasId, nextSettings);
              runWithoutTemporalHistory(() => {
                useCanvasStore.setState({
                  canvasSettings: nextSettings,
                });
              });
            }

            if (!evtUserId || evtUserId === currentUserId) {
              runtime.setMemorySavedBanner({
                memory: mem,
                scope,
                replacedMemory,
                folderId: scope === 'project' ? targetFldId : null,
                canvasId: canvasId || canvasStore.activeCanvasId || null,
              });
            }
          }
        } else if (evt.type === 'collab.presence' || evt.type === 'collab.spotlight') {
          const pres = evt.data as unknown as CollaboratorPresence;
          if (pres?.user_id) {
            runtime.upsertCollaborator(pres, currentUserId ?? null);
            if (evt.type === 'collab.spotlight' && pres.user_id !== currentUserId) {
              runtime.setSpotlightInvite(pres);
            }
          }
        } else if (evt.type === 'canvas.character_cards.updated') {
          const items = Array.isArray(evt.data.items)
            ? (evt.data.items as CharacterCardItem[])
            : [];
          const isFolderScope =
            evt.data.scope === 'folder' || Boolean(evt.data.folder_id);
          canvasStore.setServerCharacterCards(items, isFolderScope ? 'folder' : 'canvas');
        } else if (evt.type === 'canvas.comments.updated') {
          const rawItems = Array.isArray(evt.data.items)
            ? (evt.data.items as CanvasCommentItem[])
            : Array.isArray(evt.data.comments)
              ? (evt.data.comments as CanvasCommentItem[])
              : null;
          if (rawItems !== null) {
            canvasStore.setServerComments(rawItems);
          }
        } else if (evt.type === 'canvas.settings.updated') {
          if ('production_bible' in evt.data) {
            canvasStore.setServerProductionBible(
              (evt.data.production_bible as ProductionBibleData | null | undefined) ?? null,
            );
          }
        } else if (evt.type === 'library.assets.updated') {
          runtime.bumpLibraryRefresh('assets');
        } else if (evt.type === 'library.templates.updated') {
          runtime.bumpLibraryRefresh('templates');
        } else if (evt.type === 'notification.created') {
          const targetUid =
            (typeof evt.data.user_id === 'string' && evt.data.user_id.trim()) ||
            (typeof evt.data.recipient_user_id === 'string' &&
              evt.data.recipient_user_id.trim()) ||
            '';
          if (!targetUid || targetUid === currentUserId) {
            void useNotificationStore.getState().refreshNotifications();
            if (soundEnabled) playAgentChime('attention');
          }
        } else if (evt.type === 'canvas.access.revoked') {
          const targetUid =
            typeof evt.data.user_id === 'string' ? evt.data.user_id.trim() : '';
          if (!targetUid || targetUid === currentUserId) {
            const msg = '该画布访问权限已变更，已返回工作台';
            runtime.setCanvasToolMode('select');
            runtime.cancelRefPickSession();
            runtime.openImageStudio(null);
            runtime.openVideoStudio(null);
            runtime.openAudioStudio(null);
            runtime.openCommentsModal(false);
            runtime.closeStoryboardPlayer();
            runtime.openCharacterModal(false);
            runtime.openSaveTemplateModal(null);
            runtime.setLocalEditingNodeId(null);
            runtime.setWireDragSession(null);
            runtime.openFullscreenNode(null);
            runtime.setAssetDrawerOpen(false);
            runtime.setShareModalOpen(false);
            runtime.setSearchModalOpen(false);
            runtime.dismissFloatingAgentCard();
            runtime.setMemorySavedBanner(null);
            runtime.clearComposerRefNodes();
            runtime.clearComposerStyleRefs();
            runtime.setPointAnchor(null);
            runtime.setComposerBanner({ kind: 'error', text: msg });
            runtime.showToast(msg, 'warning');
            void useNotificationStore.getState().refreshNotifications();
            void useTeamStore.getState().loadTeams().catch(() => {});
            const latestCanvas = useCanvasStore.getState();
            latestCanvas.setWorkspaceFolder(null);
            latestCanvas.enterWorkspace({ space: 'personal', folder: null });
          }
        } else if (evt.type === 'canvas.permission.updated') {
          if (typeof window !== 'undefined') {
            window.dispatchEvent(
              new CustomEvent('lumen:permissions-updated', { detail: evt.data }),
            );
          }
          const targetUid =
            typeof evt.data.user_id === 'string' ? evt.data.user_id.trim() : '';
          if (!targetUid || targetUid === currentUserId) {
            void useNotificationStore.getState().refreshNotifications();

            const applyPermTransition = (
              nextCanEdit: boolean,
              nextRole: AccessRole,
              nextPendingId: string | null,
              isFolderScope: boolean,
            ) => {
              if (!isCanvasStillActive()) return;
              const latestCanvas = useCanvasStore.getState();
              const latestRuntime = useRuntimeStore.getState();
              const prevCanEdit = latestCanvas.canEditActiveCanvas;
              const explicitFolderCanEdit =
                typeof evt.data.folder_can_edit === 'boolean'
                  ? evt.data.folder_can_edit
                  : undefined;
              latestCanvas.setActiveCanvasPermissions({
                canEdit: nextCanEdit,
                accessRole: nextRole,
                pendingRequestId: nextCanEdit ? null : nextPendingId,
                ...(isFolderScope
                  ? {
                      ...(explicitFolderCanEdit !== undefined
                        ? { folderCanEdit: explicitFolderCanEdit }
                        : !nextCanEdit
                          ? { folderCanEdit: false }
                          : {}),
                      folderPendingRequestId:
                        (explicitFolderCanEdit ?? nextCanEdit) ? null : nextPendingId,
                    }
                  : {}),
              });

              if (isFolderScope && latestCanvas.activeFolderId) {
                void latestCanvas.loadFolderMemories(latestCanvas.activeFolderId).catch(() => {});
              }

              if (!prevCanEdit && nextCanEdit) {
                const unlockMsg = '作者已同意你的编辑申请，画布已解锁可编辑！';
                latestRuntime.setComposerBanner({ kind: 'delivered', agentText: unlockMsg });
                latestRuntime.showToast(unlockMsg, 'success');
                playAgentChime('done');
              } else if (prevCanEdit && !nextCanEdit) {
                const revokeMsg = '作者已将你的权限调整为只读浏览模式';
                latestRuntime.setCanvasToolMode('select');
                latestRuntime.cancelRefPickSession();
                latestRuntime.openImageStudio(null);
                latestRuntime.openVideoStudio(null);
                latestRuntime.openAudioStudio(null);
                latestRuntime.openCharacterModal(false);
                latestRuntime.setShareModalOpen(false);
                latestRuntime.setLocalEditingNodeId(null);
                latestRuntime.setWireDragSession(null);
                latestRuntime.openSaveTemplateModal(null);
                if (latestRuntime.fullscreenNodeId) {
                  latestRuntime.openFullscreenNode(latestRuntime.fullscreenNodeId, false);
                }
                latestRuntime.setAssetDrawerOpen(false);
                latestRuntime.dismissFloatingAgentCard();
                latestRuntime.setMemorySavedBanner(null);
                latestRuntime.clearComposerRefNodes();
                latestRuntime.clearComposerStyleRefs();
                latestRuntime.setPointAnchor(null);
                runWithoutTemporalHistory(() => {
                  useCanvasStore.setState((s) => ({
                    nodes: s.nodes.some((n) => n.selected)
                      ? s.nodes.map((n) => (n.selected ? { ...n, selected: false } : n))
                      : s.nodes,
                    edges: s.edges.some((ed) => ed.selected)
                      ? s.edges.map((ed) => (ed.selected ? { ...ed, selected: false } : ed))
                      : s.edges,
                  }));
                });
                latestRuntime.setComposerBanner({ kind: 'error', text: revokeMsg });
                latestRuntime.showToast(revokeMsg, 'warning');
              }
            };

            if (typeof evt.data.can_edit === 'boolean') {
              const nextCanEdit = evt.data.can_edit;
              const rawRole = evt.data.access_role;
              const nextRole: AccessRole =
                rawRole === 'owner' || rawRole === 'editor' || rawRole === 'viewer'
                  ? rawRole
                  : nextCanEdit
                    ? 'editor'
                    : 'viewer';
              const nextPendingId =
                typeof evt.data.pending_request_id === 'string' && evt.data.pending_request_id
                  ? evt.data.pending_request_id
                  : null;
              applyPermTransition(
                nextCanEdit,
                nextRole,
                nextPendingId,
                evt.data.scope === 'folder',
              );
            } else {
              void fetchCanvasDetail(originCanvasId)
                .then((fresh) => {
                  if (!isCanvasStillActive()) return;
                  const nextCanEdit = fresh.can_edit ?? true;
                  const nextRole: AccessRole =
                    fresh.access_role ?? (nextCanEdit ? 'editor' : 'viewer');
                  applyPermTransition(
                    nextCanEdit,
                    nextRole,
                    fresh.pending_request_id ?? null,
                    evt.data.scope === 'folder',
                  );
                })
                .catch(() => {});
            }
          }
        }
      },
      initialLastEventId,
      (evId) => {
        if (!isCanvasStillActive()) return;
        setLatestStreamId(evId);
      },
      {
        onOpen: ({ isReconnect }) => {
          if (!isCanvasStillActive()) return;
          lastSseActivityAt = Date.now();
          const shouldReconcile = streamDisconnected || isReconnect;
          streamDisconnected = false;
          if (shouldReconcile) {
            scheduleReconcile(350);
          }
        },
        onActivity: () => {
          lastSseActivityAt = Date.now();
        },
        onError: () => {
          if (!isCanvasStillActive()) return;
          streamDisconnected = true;
        },
        onFatalStatus: () => {
          if (!isCanvasStillActive()) return;
          streamDisconnected = true;
          void runReconcile();
        },
        shouldReconnect: () => !useAuthStore.getState().user?.must_change_password,
      },
    );
    };

    // Defer initial SSE connection slightly so route stabilization / StrictMode double-mount
    // doesn't open and immediately abort a handshake (reducing transient net::ERR_ABORTED).
    if (typeof window !== 'undefined') {
      connectDelayTimer = window.setTimeout(() => {
        connectDelayTimer = null;
        startEventStream();
      }, 60);
    } else {
      startEventStream();
    }

    const handleVisibilityChange = () => {
      if (typeof document === 'undefined') return;
      if (document.hidden) {
        return;
      }
      const sseStale = Date.now() - lastSseActivityAt > 25_000;
      if ((streamDisconnected || sseStale) && isCanvasStillActive()) {
        scheduleReconcile(350);
      }
    };

    const handleOffline = () => {
      if (!isCanvasStillActive()) return;
      streamDisconnected = true;
      useRuntimeStore.getState().showToast('网络已断开，未确认的修改可能未保存，联网后将重新同步画布', 'warning');
    };
    const handleOnline = () => {
      failedReads = 0;
      if (isCanvasStillActive()) {
        scheduleReconcile(400);
      }
    };

    const handleReconcileRequest = (ev: Event) => {
      const { canvasId: targetCid, nodeId } = (ev as CustomEvent<{
        canvasId?: string; nodeId?: string;
      }>).detail ?? {};
      if (targetCid && targetCid !== originCanvasId) return;
      if (nodeId && !useCanvasStore.getState().nodes.some(n => n.id === nodeId)) return;
      if (isCanvasStillActive()) {
        scheduleReconcile(150);
      }
    };

    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', handleVisibilityChange);
    }
    if (typeof window !== 'undefined') {
      window.addEventListener('online', handleOnline);
      window.addEventListener('offline', handleOffline);
      window.addEventListener('lumen:canvas-reconcile', handleReconcileRequest);
    }

    return () => {
      disposed = true;
      lifetime.abort();
      if (connectDelayTimer !== null && typeof window !== 'undefined') {
        window.clearTimeout(connectDelayTimer);
        connectDelayTimer = null;
      }
      cancelScheduledDeltaFlush();
      deltaBufferByThread.clear();
      clearReconcileTimer();
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', handleVisibilityChange);
      }
      if (typeof window !== 'undefined') {
        window.removeEventListener('online', handleOnline);
        window.removeEventListener('offline', handleOffline);
        window.removeEventListener('lumen:canvas-reconcile', handleReconcileRequest);
      }
      unsubscribe?.();
      unsubscribe = null;
    };
  }, [canvasId, authToken]);
}
