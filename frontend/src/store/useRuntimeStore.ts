import { resetKnownStyleMeta } from './styleReferences';
import { create } from 'zustand';
import type { TimelineRenderJob } from '@/api/timeline';
import { registerAgentProviderStatusGetter } from '@/config/agentPreferences';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import {
  clearTerminatedRunIds,
  isRunTerminated,
  markRunTerminated,
  type StreamingThreadState,
  type ThreadStreamState,
  unmarkRunTerminated,
  useChatStreamStore,
} from '@/store/useChatStreamStore';
import { createRuntimeMessageActions } from './runtimeMessageActions';
import { createSubmissionActions } from './runtimeSubmissions';
import { createRuntimeStreamActions } from './runtimeStreamActions';
import { createRuntimeApprovalActions } from './runtimeApprovalActions';
import { createRuntimeComposerActions } from './runtimeComposerActions';
import { createRuntimeSnapshot } from './runtimeSnapshot';
import {
  type ComposerBanner,
  type ComposerThreadDraftEntry,
  type RuntimeStoreState,
} from './runtimeState';
export {
  type RefPickSession,
  type WireDragNodeEligibility,
  type WireDragSession,
  type NodeRuntimeInfo,
  type QueuedSteerItem,
  type ActiveRunAnnotationsState,
  type ToastMessage,
  type ViewportFocusRequest,
  type ComposerBanner,
  type ComposerBannerState,
  type MemorySavedBannerState,
  type SubmittedPrompt,
  type ProviderRuntimeStatus,
  type LibraryTab,
  type ImageStudioTool,
  type ComposerThreadDraftEntry,
  type VideoStudioTool,
  type AudioStudioTool,
  type SettingsSection,
} from './runtimeState';
import {
  isLiveRunStatus,
  isAgentActivelyWorking,
  areCollaboratorsEqual,
  computeEditingCollabLabels,
} from './runtimeSelectors';
export { isOptimisticUserMessage, compareStreamIds } from './runtimeSelectors';
import {
  SIDEBAR_MIN_WIDTH,
  SIDEBAR_MAX_WIDTH,
  RECEPTION_MIN_WIDTH,
  RECEPTION_MAX_WIDTH,
  persistPanelWidths,
  initialPanelWidths,
} from './runtimePanels';
export {
  SIDEBAR_MIN_WIDTH,
  SIDEBAR_MAX_WIDTH,
  SIDEBAR_COLLAPSE_AT,
  RECEPTION_MIN_WIDTH,
  RECEPTION_MAX_WIDTH,
  RECEPTION_COLLAPSE_AT,
  getDefaultSidebarWidth,
  getDefaultReceptionWidth,
  clampPanelWidthsToViewport,
  flushPersistPanelWidths,
} from './runtimePanels';
import {
  runtimeBag,
  markCanvasInteraction,
  setLatestStreamId,
  clearAllFlashTimers,
  clearCollabExpiryTimer,
  scheduleCollabExpiry,
  markPendingLaunchCancelled,
  isPendingLaunchCancelled,
  clearPendingLaunchCancelled,
  clearCursorFadeTimer,
  scheduleCursorFadeOut,
} from './runtimeSession';
export {
  markCanvasInteraction,
  getLastCanvasInteractionAt,
  getLatestStreamId,
  setLatestStreamId,
  markPendingLaunchCancelled,
  isPendingLaunchCancelled,
  clearPendingLaunchCancelled,
} from './runtimeSession';

export * from './styleReferences';
export * from './runtimePayloads';

export {
  isRunTerminated,
  markRunTerminated,
  type StreamingThreadState,
  type ThreadStreamState,
  unmarkRunTerminated,
};

export function resolveThreadIdForRun(
  runId: string | null | undefined,
  fallbackThreadId?: string | null,
): string | undefined {
  const rt = useRuntimeStore.getState();
  if (runId) {
    for (const [tid, info] of Object.entries(rt.activeRunsByThread)) {
      if (info.runId === runId) return tid;
    }
    const streams = useChatStreamStore.getState().streamingByThread;
    for (const [tid, stream] of Object.entries(streams)) {
      if (stream.runId === runId) return tid;
    }
    const matchedTask = rt.taskBoard.find((t) => t.runId === runId && t.threadId);
    if (matchedTask?.threadId) return matchedTask.threadId;
  }
  if (fallbackThreadId) return fallbackThreadId;
  const cs = getCanvasStoreState();
  if (!cs) return undefined;
  if (cs.activeThreadId) return cs.activeThreadId;
  const reception = cs.threads.find((t) => t.role === 'reception_desk') ?? cs.threads[0];
  return reception?.id || undefined;
}

export function placeAgentCursorForSend(opts: {
  pointAnchor?: { x: number; y: number } | null;
  nodeIds?: string[];
  fallbackPos?: { x: number; y: number } | null;
  label?: string;
}): void {
  let x: number | null = null;
  let y: number | null = null;
  if (
    opts.pointAnchor &&
    Number.isFinite(opts.pointAnchor.x) &&
    Number.isFinite(opts.pointAnchor.y)
  ) {
    x = opts.pointAnchor.x;
    y = opts.pointAnchor.y;
  } else if (opts.nodeIds && opts.nodeIds.length > 0) {
    const curNodes = getCanvasStoreState()?.nodes ?? [];
    for (const nid of opts.nodeIds) {
      const nd = curNodes.find((n) => n.id === nid && !n.hidden);
      if (nd) {
        x = nd.position.x + Math.max(120, (nd.measured?.width ?? 260) - 24);
        y = nd.position.y - 34;
        break;
      }
    }
  }
  if ((x === null || y === null) && opts.fallbackPos) {
    x = opts.fallbackPos.x;
    y = opts.fallbackPos.y;
  }
  if (x === null || y === null) return;
  useRuntimeStore.getState().setAgentCursor({
    x,
    y,
    label: opts.label || '正在审视与构思…',
    color: '#5E63F0',
    updatedAt: Date.now(),
  });
}

export const useRuntimeStore = getOrCreateDevSingleton('useRuntimeStore', () =>
  create<RuntimeStoreState>()((set, get) => {
    const context = { set, get };
    return {
      nodeRuntime: {},
      messagesByThread: {},
      messagesHasMoreByThread: {},
      messagesOldestIdByThread: {},
      loadingOlderMessagesByThread: {},
      taskBoard: [],
      awaitingApprovalNodeIds: {},
      activeRunId: null,
      activeRunStatus: null,
      activeRunsByThread: {},
      composerBanner: null,
      memorySavedBanner: null,
      floatingAgentCard: null,
      waitingApprovalMinimized: false,
      submittedPrompts: [],
      approvalSelections: {},
      providerStatus: {
        loaded: false,
        deepseekEnabled: true,
        arkEnabled: false,
        speechEnabled: false,
        dashscopeEnabled: false,
        dashscopeAudioEnabled: false,
        dashscopeKeyEnabled: false,
        dashscopeWorkspaceEnabled: false,
        minimaxEnabled: false,
        klingEnabled: false,
      },
      pendingByokAction: null,

      pendingConfirmations: [],
      confirmingRequestIds: {},
      libraryRefreshTicks: { assets: 0, templates: 0, styles: 0 },
      runCostByRunId: {},
      queuedSteers: [],
      threadContextUsage: {},
      flashingNodeIds: {},
      agentCursor: null,
      activeRunAnnotations: null,
      hoveredAnnotations: null,
      hoveredDraftNodeIds: [],
      viewportSuggestion: null,
      viewportFocusRequest: null,
      toastMessage: null,

      spacePanning: false,
      canvasInteractiveLocked: false,
      pointAnchor: null,
      canvasToolMode: 'select',

      sidebarCollapsed: false,
      sidebarWidth: initialPanelWidths.sidebarWidth,
      receptionWidth: initialPanelWidths.receptionWidth,
      minimapVisible: false,
      fullscreenNodeId: null,
      fullscreenStartEdit: false,
      assetDrawerOpen: false,
      libraryTab: 'assets',
      settingsModalOpen: false,
      settingsSection: 'profile',
      settingsMemoryScope: null,
      shareModalOpen: false,
      shortcutsModalOpen: false,
      searchModalOpen: false,

      imageStudioNodeId: null,
      imageStudioTool: 'crop',
      videoStudioNodeId: null,
      videoStudioTool: 'trim',
      audioStudioNodeId: null,
      audioStudioTool: 'trim',
      commentsModalOpen: false,
      commentsTargetNodeId: null,
      storyboardOpen: false,
      storyboardInitialNodeIds: [],
      storyboardTimelineNodeId: null, storyboardFocus: undefined,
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

      composerExpandTick: 0,
      addMenuTick: 0,
      uploadTriggerTick: 0,

      ...createRuntimeMessageActions(context),

      setActiveRun: (runId, status, threadId, approvalPlanNote, opts) => {
        set((state) => {
          const nextByThread = { ...state.activeRunsByThread };
          if (isLiveRunStatus(status)) {
            // Resolve missing runId from current thread/active run instead of falling into termination
            const liveRunId =
              runId ||
              (threadId ? state.activeRunsByThread[threadId]?.runId : null) ||
              (threadId ? useChatStreamStore.getState().streamingByThread[threadId]?.runId : null) ||
              (!threadId ? state.activeRunId : null) ||
              null;
            if (!liveRunId || isRunTerminated(liveRunId)) {
              return state;
            }
            const buildEntry = (prevNote?: string) => {
              const effNote =
                status === 'waiting_approval'
                  ? approvalPlanNote !== undefined
                    ? approvalPlanNote
                    : prevNote
                  : undefined;
              return {
                runId: liveRunId,
                status: status!,
                ...(effNote ? { approvalPlanNote: effNote } : {}),
              };
            };
            if (threadId) {
              const prevThreadEntry = nextByThread[threadId];
              nextByThread[threadId] = buildEntry(
                prevThreadEntry?.runId === liveRunId ? prevThreadEntry?.approvalPlanNote : undefined,
              );
            } else {
              for (const [tid, info] of Object.entries(nextByThread)) {
                if (info.runId === liveRunId) {
                  nextByThread[tid] = buildEntry(info.approvalPlanNote);
                }
              }
            }
            const keepCurrentGlobal = Boolean(
              opts?.preserveGlobalIfOtherLive &&
                state.activeRunId &&
                state.activeRunId !== liveRunId &&
                isLiveRunStatus(state.activeRunStatus),
            );
            return {
              activeRunsByThread: nextByThread,
              activeRunId: keepCurrentGlobal ? state.activeRunId : liveRunId,
              activeRunStatus: keepCurrentGlobal ? state.activeRunStatus : status,
            };
          }

          const threadActiveRunId = threadId ? nextByThread[threadId]?.runId : null;
          const targetRunId =
            runId ||
            threadActiveRunId ||
            (!threadId ? state.activeRunId : null) ||
            null;

          if (targetRunId) {
            markRunTerminated(targetRunId);
          }

          if (
            threadId &&
            (!runId || !threadActiveRunId || threadActiveRunId === runId || threadActiveRunId === 'pending')
          ) {
            if (threadActiveRunId) {
              markRunTerminated(threadActiveRunId);
            }
            delete nextByThread[threadId];
          }

          if (targetRunId) {
            for (const [tid, info] of Object.entries(nextByThread)) {
              if (info.runId === targetRunId) {
                delete nextByThread[tid];
              }
            }
          }
          const approvalSelections = { ...state.approvalSelections };
          if (targetRunId) delete approvalSelections[targetRunId];
          const remaining = Object.values(nextByThread);
          if (remaining.length > 0) {
            const stillActive =
              state.activeRunId &&
              state.activeRunId !== targetRunId &&
              remaining.find((r) => r.runId === state.activeRunId);
            const fallback = stillActive || remaining[remaining.length - 1];
            return {
              activeRunsByThread: nextByThread,
              approvalSelections,
              activeRunId: fallback.runId,
              activeRunStatus: fallback.status,
            };
          }
          return {
            activeRunsByThread: nextByThread,
            approvalSelections,
            activeRunId: null,
            activeRunStatus: status,
          };
        });
        const after = get();
        if (
          isAgentActivelyWorking(
            after.activeRunStatus,
            after.activeRunsByThread,
            useChatStreamStore.getState().streamingByThread,
          )
        ) {
          clearCursorFadeTimer();
        } else if (after.agentCursor) {
          clearCursorFadeTimer();
          set({ agentCursor: null });
        }
      },

      setComposerBanner: (banner) => {
        if (runtimeBag.composerBannerTimer !== null && typeof window !== 'undefined') {
          window.clearTimeout(runtimeBag.composerBannerTimer);
          runtimeBag.composerBannerTimer = null;
        }
        if (banner?.kind === 'delivered') {
          const expiresAt = banner.expiresAt ?? Date.now() + 2500;
          const nextBanner: ComposerBanner = { ...banner, expiresAt };
          set({ composerBanner: nextBanner });
          if (typeof window !== 'undefined') {
            const remaining = Math.max(0, expiresAt - Date.now());
            runtimeBag.composerBannerTimer = window.setTimeout(() => {
              runtimeBag.composerBannerTimer = null;
              set((state) =>
                state.composerBanner?.kind === 'delivered' &&
                state.composerBanner.expiresAt === expiresAt
                  ? { composerBanner: null }
                  : state,
              );
            }, remaining);
          }
          return;
        }
        set({ composerBanner: banner });
      },
      setMemorySavedBanner: (banner) => {
        if (runtimeBag.memoryBannerTimer !== null && typeof window !== 'undefined') {
          window.clearTimeout(runtimeBag.memoryBannerTimer);
          runtimeBag.memoryBannerTimer = null;
        }
        set({ memorySavedBanner: banner });
        if (banner && typeof window !== 'undefined') {
          const savedId = banner.memory.id;
          runtimeBag.memoryBannerTimer = window.setTimeout(() => {
            runtimeBag.memoryBannerTimer = null;
            set((state) =>
              state.memorySavedBanner?.memory.id === savedId
                ? { memorySavedBanner: null }
                : state,
            );
          }, 5500);
        }
      },
      setFloatingAgentCard: (card) =>
        set((state) => ({
          floatingAgentCard: typeof card === 'function' ? card(state.floatingAgentCard) : card,
        })),
      dismissFloatingAgentCard: () => set({ floatingAgentCard: null }),
      setWaitingApprovalMinimized: (waitingApprovalMinimized) => set({ waitingApprovalMinimized }),
      ...createSubmissionActions(context),
      setProviderStatus: (patch) =>
        set((state) => ({
          providerStatus: { ...state.providerStatus, ...patch },
        })),
      setPendingByokAction: (pendingByokAction) => set({ pendingByokAction }),
      consumePendingByokAction: () => {
        const fn = get().pendingByokAction;
        if (fn) {
          set({ pendingByokAction: null });
        }
        return fn;
      },
      markPendingLaunchCancelled: (threadId, launchId) =>
        markPendingLaunchCancelled(threadId, launchId),
      isPendingLaunchCancelled: (threadId, launchId) =>
        isPendingLaunchCancelled(threadId, launchId),
      clearPendingLaunchCancelled: (threadId) => clearPendingLaunchCancelled(threadId),

      setLatestStreamId: (latestStreamId) => {
        setLatestStreamId(latestStreamId);
      },

      ...createRuntimeStreamActions(context),

      bumpLibraryRefresh: (kind) =>
        set((state) => ({
          libraryRefreshTicks: {
            assets:
              kind === 'assets' || kind === 'all'
                ? state.libraryRefreshTicks.assets + 1
                : state.libraryRefreshTicks.assets,
            templates:
              kind === 'templates' || kind === 'all'
                ? state.libraryRefreshTicks.templates + 1
                : state.libraryRefreshTicks.templates,
            styles:
              kind === 'styles' || kind === 'all'
                ? state.libraryRefreshTicks.styles + 1
                : state.libraryRefreshTicks.styles,
          },
        })),

      ...createRuntimeApprovalActions(context),

      pruneDeletedNodes: (nodeIds) =>
        set((state) => {
          if (!nodeIds || nodeIds.length === 0) return state;
          const delSet = new Set(nodeIds);
          const nextRefs = state.composerRefNodeIds.filter((id) => !delSet.has(id));
          const nextMentionLinked = state.composerMentionLinkedNodeIds.filter((id) => !delSet.has(id));
          const nextExcluded = state.excludedSelectedIds.filter((id) => !delSet.has(id));
          const nextHoveredDrafts = state.hoveredDraftNodeIds.some((id) => delSet.has(id))
            ? state.hoveredDraftNodeIds.filter((id) => !delSet.has(id))
            : state.hoveredDraftNodeIds;
          const nextFullscreen =
            state.fullscreenNodeId && delSet.has(state.fullscreenNodeId)
              ? null
              : state.fullscreenNodeId;
          const nextImageStudio =
            state.imageStudioNodeId && delSet.has(state.imageStudioNodeId)
              ? null
              : state.imageStudioNodeId;
          const nextVideoStudio =
            state.videoStudioNodeId && delSet.has(state.videoStudioNodeId)
              ? null
              : state.videoStudioNodeId;
          const nextAudioStudio =
            state.audioStudioNodeId && delSet.has(state.audioStudioNodeId)
              ? null
              : state.audioStudioNodeId;
          const nextCommentsTarget =
            state.commentsTargetNodeId && delSet.has(state.commentsTargetNodeId)
              ? null
              : state.commentsTargetNodeId;
          const nextHighlighted =
            state.highlightedNodeId && delSet.has(state.highlightedNodeId)
              ? null
              : state.highlightedNodeId;
          const nextNodeRuntime = { ...state.nodeRuntime };
          let runtimeChanged = false;
          for (const nid of delSet) {
            if (nid in nextNodeRuntime) {
              delete nextNodeRuntime[nid];
              runtimeChanged = true;
            }
          }
          const nextRefPick = state.refPickSession
            ? delSet.has(state.refPickSession.targetNodeId)
              ? null
              : state.refPickSession.selectedSourceIds.some((id) => delSet.has(id))
                ? {
                    ...state.refPickSession,
                    selectedSourceIds: state.refPickSession.selectedSourceIds.filter(
                      (id) => !delSet.has(id),
                    ),
                  }
                : state.refPickSession
            : null;
          const nextLocalEditing =
            state.localEditingNodeId && delSet.has(state.localEditingNodeId)
              ? null
              : state.localEditingNodeId;
          let nextWireDrag = state.wireDragSession;
          if (nextWireDrag) {
            if (delSet.has(nextWireDrag.anchorNodeId)) {
              nextWireDrag = null;
            } else {
              let eligChanged = false;
              const nextElig = { ...nextWireDrag.eligibilityByNodeId };
              for (const nid of delSet) {
                if (nid in nextElig) {
                  delete nextElig[nid];
                  eligChanged = true;
                }
              }
              if (eligChanged) {
                nextWireDrag = { ...nextWireDrag, eligibilityByNodeId: nextElig };
              }
            }
          }
          let nextSaveTemplateIds = state.saveTemplateModalNodeIds;
          let nextSaveTemplateName = state.saveTemplateDefaultName;
          if (nextSaveTemplateIds && nextSaveTemplateIds.some((id) => delSet.has(id))) {
            const filtered = nextSaveTemplateIds.filter((id) => !delSet.has(id));
            nextSaveTemplateIds = filtered.length > 0 ? filtered : null;
            if (!nextSaveTemplateIds) {
              nextSaveTemplateName = '';
            }
          }
          const nextCharacterDraftFrom =
            state.characterModalDraftFromNodeId && delSet.has(state.characterModalDraftFromNodeId)
              ? null
              : state.characterModalDraftFromNodeId;
          const nextStoryboardInitialIds = state.storyboardInitialNodeIds.some((id) => delSet.has(id))
            ? state.storyboardInitialNodeIds.filter((id) => !delSet.has(id))
            : state.storyboardInitialNodeIds;
          let flashingChanged = false;
          const nextFlashing = { ...state.flashingNodeIds };
          for (const nid of delSet) {
            if (nid in nextFlashing) {
              delete nextFlashing[nid];
              flashingChanged = true;
            }
          }

          let draftMapChanged = false;
          const nextDraftByThread: Record<string, ComposerThreadDraftEntry> = {};
          for (const [tid, entry] of Object.entries(state.composerDraftByThread)) {
            const filteredRefs = entry.refNodeIds.filter((id) => !delSet.has(id));
            const filteredMentions = entry.mentionLinkedNodeIds.filter((id) => !delSet.has(id));
            if (
              filteredRefs.length !== entry.refNodeIds.length ||
              filteredMentions.length !== entry.mentionLinkedNodeIds.length
            ) {
              draftMapChanged = true;
              nextDraftByThread[tid] = {
                ...entry,
                refNodeIds: filteredRefs,
                mentionLinkedNodeIds: filteredMentions,
              };
            } else {
              nextDraftByThread[tid] = entry;
            }
          }

          return {
            timelineTarget: state.timelineTarget && nextRefs.includes(state.timelineTarget.nodeId) ? state.timelineTarget : undefined,
            composerRefNodeIds: nextRefs,
            composerMentionLinkedNodeIds: nextMentionLinked,
            ...(draftMapChanged ? { composerDraftByThread: nextDraftByThread } : {}),
            excludedSelectedIds: nextExcluded,
            hoveredDraftNodeIds: nextHoveredDrafts,
            fullscreenNodeId: nextFullscreen,
            ...(nextFullscreen === null ? { fullscreenStartEdit: false } : {}),
            imageStudioNodeId: nextImageStudio,
            videoStudioNodeId: nextVideoStudio,
            audioStudioNodeId: nextAudioStudio,
            commentsTargetNodeId: nextCommentsTarget,
            highlightedNodeId: nextHighlighted,
            ...(runtimeChanged ? { nodeRuntime: nextNodeRuntime } : {}),
            refPickSession: nextRefPick,
            localEditingNodeId: nextLocalEditing,
            wireDragSession: nextWireDrag,
            saveTemplateModalNodeIds: nextSaveTemplateIds,
            saveTemplateDefaultName: nextSaveTemplateName,
            characterModalDraftFromNodeId: nextCharacterDraftFrom,
            storyboardInitialNodeIds: nextStoryboardInitialIds,
            ...(state.versionReview && delSet.has(state.versionReview.nodeId) ? { versionReview: undefined } : {}),
            ...(state.storyboardTimelineNodeId && delSet.has(state.storyboardTimelineNodeId)
              ? {
                  storyboardTimelineNodeId: null,
                  // Do not fall back to another draft while the requested editor is loading.
                  ...(state.storyboardFocus ? { storyboardOpen: false, storyboardFocus: undefined } : {}),
                }
              : {}),
            ...(flashingChanged ? { flashingNodeIds: nextFlashing } : {}),
          };
        }),

      pulseFlashingNodes: (nodeIds) => {
        const unique = Array.from(new Set(nodeIds.filter(Boolean)));
        if (unique.length === 0) return;
        const now = Date.now();
        set((state) => {
          const next = { ...state.flashingNodeIds };
          for (const nid of unique) {
            next[nid] = now;
          }
          return { flashingNodeIds: next };
        });
        if (typeof window !== 'undefined') {
          const timerId = window.setTimeout(() => {
            runtimeBag.flashTimers.delete(timerId);
            set((state) => {
              let changed = false;
              const next = { ...state.flashingNodeIds };
              for (const nid of unique) {
                if (next[nid] !== undefined && next[nid] <= now) {
                  delete next[nid];
                  changed = true;
                }
              }
              return changed ? { flashingNodeIds: next } : state;
            });
          }, 1550);
          runtimeBag.flashTimers.add(timerId);
        }
      },

      setAgentCursor: (cursor) => {
        clearCursorFadeTimer();
        set({ agentCursor: cursor });
        if (cursor && typeof window !== 'undefined') {
          const state = get();
          const isWorking = isAgentActivelyWorking(
            state.activeRunStatus,
            state.activeRunsByThread,
            useChatStreamStore.getState().streamingByThread,
          );
          if (!isWorking) {
            scheduleCursorFadeOut(set, cursor.updatedAt, 3200);
          }
        }
      },

      setActiveRunAnnotations: (activeRunAnnotations) => set({ activeRunAnnotations }),

      clearActiveRunAnnotations: (runId, threadId) =>
        set((state) => {
          const ann = state.activeRunAnnotations;
          if (!ann) return state;
          if (runId) {
            if (ann.runId === runId) {
              return { activeRunAnnotations: null };
            }
            if (ann.runId === 'pending' || ann.runId === null) {
              if (!threadId || ann.threadId === threadId) {
                return { activeRunAnnotations: null };
              }
            }
            return state;
          }
          if (!threadId || !ann.threadId || ann.threadId === threadId) {
            return { activeRunAnnotations: null };
          }
          return state;
        }),

      setHoveredAnnotations: (hoveredAnnotations) => set({ hoveredAnnotations }),

      setHoveredDraftNodeIds: (ids) =>
        set((state) => {
          const prev = state.hoveredDraftNodeIds;
          if (prev === ids) return state;
          if (prev.length === 0 && ids.length === 0) return state;
          if (prev.length === ids.length && prev.every((id, i) => id === ids[i])) {
            return state;
          }
          return { hoveredDraftNodeIds: ids };
        }),

      setViewportSuggestion: (viewportSuggestion) => set({ viewportSuggestion }),
      requestViewportFocus: (viewportFocusRequest) => set({ viewportFocusRequest }),

      markCanvasInteraction: () => {
        markCanvasInteraction();
      },

      showToast: (text, kind = 'info') => {
        if (runtimeBag.toastClearTimer !== null && typeof window !== 'undefined') {
          window.clearTimeout(runtimeBag.toastClearTimer);
          runtimeBag.toastClearTimer = null;
        }
        const id = `toast_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
        set({ toastMessage: { id, text, kind } });
        if (typeof window !== 'undefined') {
          runtimeBag.toastClearTimer = window.setTimeout(() => {
            runtimeBag.toastClearTimer = null;
            set((state) => (state.toastMessage?.id === id ? { toastMessage: null } : state));
          }, 4200);
        }
      },

      clearToast: () => {
        if (runtimeBag.toastClearTimer !== null && typeof window !== 'undefined') {
          window.clearTimeout(runtimeBag.toastClearTimer);
          runtimeBag.toastClearTimer = null;
        }
        set({ toastMessage: null });
      },

      setSpacePanning: (panning) => set({ spacePanning: panning }),
      setCanvasInteractiveLocked: (locked) =>
        set((s) => ({
          canvasInteractiveLocked:
            typeof locked === 'function' ? locked(s.canvasInteractiveLocked) : locked,
        })),
      setPointAnchor: (anchor) => set({ pointAnchor: anchor }),
      setCanvasToolMode: (mode) =>
        set({ canvasToolMode: mode === 'circle' ? 'annotate' : mode }),

      setSidebarCollapsed: (collapsed) =>
        set((s) => ({
          sidebarCollapsed: typeof collapsed === 'function' ? collapsed(s.sidebarCollapsed) : collapsed,
        })),

      setSidebarWidth: (width) => {
        const clamped = Math.round(
          Math.min(SIDEBAR_MAX_WIDTH, Math.max(SIDEBAR_MIN_WIDTH, width)),
        );
        set({ sidebarWidth: clamped });
        persistPanelWidths(clamped, get().receptionWidth);
      },

      setReceptionWidth: (width) => {
        const clamped = Math.round(
          Math.min(RECEPTION_MAX_WIDTH, Math.max(RECEPTION_MIN_WIDTH, width)),
        );
        set({ receptionWidth: clamped });
        persistPanelWidths(get().sidebarWidth, clamped);
      },

      setMinimapVisible: (visible) =>
        set((s) => ({
          minimapVisible: typeof visible === 'function' ? visible(s.minimapVisible) : visible,
        })),

      openFullscreenNode: (nodeId, startEdit = false, previewVersion) =>
        set({
          fullscreenNodeId: nodeId, fullscreenStartEdit: startEdit,
          fullscreenPreviewVersion: nodeId ? previewVersion : undefined,
        }),

      setAssetDrawerOpen: (open) =>
        set((s) => ({
          assetDrawerOpen: typeof open === 'function' ? open(s.assetDrawerOpen) : open,
        })),

      openLibraryDrawer: (open, tab = 'assets') =>
        set({ assetDrawerOpen: open, libraryTab: tab }),

      openSettingsModal: (open, section, memoryScope) =>
        set((s) => ({
          settingsModalOpen: open,
          settingsSection: section ?? s.settingsSection,
          settingsMemoryScope:
            !open ? null : memoryScope !== undefined ? memoryScope : null,
        })),

      setShareModalOpen: (open) => set({ shareModalOpen: open }),

      setShortcutsModalOpen: (open) =>
        set((s) => ({
          shortcutsModalOpen: typeof open === 'function' ? open(s.shortcutsModalOpen) : open,
        })),

      setSearchModalOpen: (open) =>
        set((s) => ({
          searchModalOpen: typeof open === 'function' ? open(s.searchModalOpen) : open,
        })),

      openImageStudio: (nodeId, tool = 'crop') =>
        set({ imageStudioNodeId: nodeId, imageStudioTool: tool }),

      openVideoStudio: (nodeId, tool = 'trim') =>
        set({ videoStudioNodeId: nodeId, videoStudioTool: tool }),

      openAudioStudio: (nodeId, tool = 'trim') =>
        set({ audioStudioNodeId: nodeId, audioStudioTool: tool }),

      openCommentsModal: (open, targetNodeId) =>
        set({
          commentsModalOpen: open,
          commentsTargetNodeId: open ? (targetNodeId ?? null) : null,
        }),

      openStoryboardPlayer: (arg) => {
        if (Array.isArray(arg) || arg == null) {
          set({
            storyboardOpen: true,
            storyboardInitialNodeIds: Array.isArray(arg) ? [...arg] : [],
            storyboardTimelineNodeId: null, storyboardFocus: undefined,
          });
          return;
        }
        set({
          storyboardOpen: true,
          storyboardInitialNodeIds: Array.isArray(arg.nodeIds) ? [...arg.nodeIds] : [],
          storyboardFocus: arg.focus,
          storyboardTimelineNodeId:
            typeof arg.timelineNodeId === 'string' && arg.timelineNodeId ? arg.timelineNodeId : null,
        });
      },

      closeStoryboardPlayer: () =>
        set({
          storyboardOpen: false,
          storyboardInitialNodeIds: [],
          storyboardTimelineNodeId: null, storyboardFocus: undefined,
        }),

      setStoryboardTimelineNodeId: (nodeId) => set({ storyboardTimelineNodeId: nodeId || null }),

      upsertTimelineRenderJob: (job) => {
        if (!job || typeof job.job_id !== 'string' || !job.job_id) return;
        const prev = get().timelineRenderJobs[job.job_id];
        const merged: TimelineRenderJob = {
          ...(prev ?? {}),
          ...job,
          client_timeline_node_id: job.client_timeline_node_id ?? prev?.client_timeline_node_id ?? null,
        };
        // Never regress a terminal job back to running (late/out-of-order SSE frames)
        const prevTerminal =
          prev && (prev.status === 'done' || prev.status === 'failed' || prev.status === 'cancelled');
        if (prevTerminal && merged.status !== prev.status && !(merged.status === 'done' || merged.status === 'failed' || merged.status === 'cancelled')) {
          return;
        }
        if (prev && !prevTerminal && merged.status === prev.status && merged.progress < prev.progress) {
          merged.progress = prev.progress;
        }
        set((s) => ({ timelineRenderJobs: { ...s.timelineRenderJobs, [job.job_id]: merged } }));
        // Toast only for jobs this client is tracking (started here) when they settle
        if (prev && !prevTerminal && merged.quality !== 'proxy') {
          if (merged.status === 'done') {
            get().showToast(
              merged.kind === 'bundle'
                ? '工程包已打包完成，可在剪辑台下载'
                : merged.result?.node_id
                  ? '成片渲染完成，已写入画布节点'
                  : '成片渲染完成，可下载 MP4',
              'success',
            );
          } else if (merged.status === 'failed') {
            get().showToast(merged.error || (merged.kind === 'bundle' ? '工程包导出失败' : '成片渲染失败'), 'warning');
          }
        }
      },

      openCharacterModal: (open, fromNodeId) =>
        set({
          characterModalOpen: open,
          characterModalDraftFromNodeId: open ? (fromNodeId ?? null) : null,
        }),

      openSaveTemplateModal: (nodeIds, defaultName = '') =>
        set({
          saveTemplateModalNodeIds: nodeIds && nodeIds.length > 0 ? [...nodeIds] : null,
          saveTemplateDefaultName: nodeIds && nodeIds.length > 0 ? defaultName : '',
        }),

      setLocalEditingNodeId: (id) => set({ localEditingNodeId: id }),

      insertTextIntoComposer: (snippet) =>
        set((s) => ({
          pendingComposerInsertText: {
            text: snippet,
            tick: (s.pendingComposerInsertText?.tick ?? 0) + 1,
          },
        })),

      consumePendingComposerInsert: () => {
        const cur = get().pendingComposerInsertText;
        if (!cur) return null;
        set({ pendingComposerInsertText: null });
        return cur.text;
      },

      pulseHighlightNode: (nodeId) => {
        if (runtimeBag.highlightClearTimer !== null && typeof window !== 'undefined') {
          window.clearTimeout(runtimeBag.highlightClearTimer);
          runtimeBag.highlightClearTimer = null;
        }
        set({ highlightedNodeId: nodeId });
        if (typeof window !== 'undefined') {
          runtimeBag.highlightClearTimer = window.setTimeout(() => {
            runtimeBag.highlightClearTimer = null;
            set((s) => (s.highlightedNodeId === nodeId ? { highlightedNodeId: null } : s));
          }, 2000);
        }
      },

      setCollaborators: (items, currentUserId) => {
        if (currentUserId !== undefined) {
          runtimeBag.lastCollaboratorCurrentUserId = currentUserId;
        }
        const effUserId =
          currentUserId !== undefined ? currentUserId : runtimeBag.lastCollaboratorCurrentUserId;
        let nextExpiryMs: number | null = null;
        set((state) => {
          const { labels, earliestExpiryMs } = computeEditingCollabLabels(
            items,
            effUserId,
            state.editingCollabLabelByNodeId,
          );
          nextExpiryMs = earliestExpiryMs;
          if (
            areCollaboratorsEqual(state.collaborators, items) &&
            labels === state.editingCollabLabelByNodeId
          ) {
            return state;
          }
          return {
            collaborators: items,
            editingCollabLabelByNodeId: labels,
          };
        });
        scheduleCollabExpiry(set, nextExpiryMs);
      },

      upsertCollaborator: (item, currentUserId) => {
        if (currentUserId !== undefined) {
          runtimeBag.lastCollaboratorCurrentUserId = currentUserId;
        }
        const effUserId =
          currentUserId !== undefined ? currentUserId : runtimeBag.lastCollaboratorCurrentUserId;
        let nextExpiryMs: number | null = null;
        set((state) => {
          const existing = state.collaborators.find((c) => c.user_id === item.user_id);
          const nextCollabs = existing
            ? state.collaborators.map((c) => (c.user_id === item.user_id ? item : c))
            : [...state.collaborators, item];
          const { labels, earliestExpiryMs } = computeEditingCollabLabels(
            nextCollabs,
            effUserId,
            state.editingCollabLabelByNodeId,
          );
          nextExpiryMs = earliestExpiryMs;
          if (
            existing &&
            areCollaboratorsEqual([existing], [item]) &&
            labels === state.editingCollabLabelByNodeId
          ) {
            return state;
          }
          return {
            collaborators: nextCollabs,
            editingCollabLabelByNodeId: labels,
          };
        });
        scheduleCollabExpiry(set, nextExpiryMs);
      },
      pauseFollowing: () => {
        markCanvasInteraction();
        set(s => s.followingUserId && !s.followPaused ? { followPaused: true } : s);
      },
      setFollowingUserId: (followingUserId) => set({ followingUserId, followPaused: false }),
      setSpotlightInvite: (spotlightInvite) => set({ spotlightInvite }),

      ...createRuntimeComposerActions(context),

      ...createRuntimeSnapshot(context),

      resetRuntime: () => {
        clearTerminatedRunIds();
        runtimeBag.pendingLaunchCancellations.clear();
        clearCursorFadeTimer();
        clearCollabExpiryTimer();
        clearAllFlashTimers();
        runtimeBag.lastCollaboratorCurrentUserId = null;
        runtimeBag.latestStreamId = null;
        runtimeBag.editRevision = 0;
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
        if (runtimeBag.toastClearTimer !== null && typeof window !== 'undefined') {
          window.clearTimeout(runtimeBag.toastClearTimer);
          runtimeBag.toastClearTimer = null;
        }
        useChatStreamStore.getState().clearAllStreaming();
        set({
          nodeRuntime: {},
          messagesByThread: {},
          messagesHasMoreByThread: {},
          messagesOldestIdByThread: {},
          loadingOlderMessagesByThread: {},
          taskBoard: [],
          awaitingApprovalNodeIds: {},
          activeRunId: null,
          activeRunStatus: null,
          activeRunsByThread: {},
          composerBanner: null,
          memorySavedBanner: null,
          floatingAgentCard: null,
          waitingApprovalMinimized: false,
          submittedPrompts: [],
          approvalSelections: {},
          pendingByokAction: null,
          pendingConfirmations: [],
      confirmingRequestIds: {},
          runCostByRunId: {},
          queuedSteers: [],
          threadContextUsage: {},
          flashingNodeIds: {},
          agentCursor: null,
          activeRunAnnotations: null,
          hoveredAnnotations: null,
          hoveredDraftNodeIds: [],
          viewportSuggestion: null,
          viewportFocusRequest: null,
          toastMessage: null,
          pointAnchor: null,
          spacePanning: false,
          canvasInteractiveLocked: false,
          canvasToolMode: 'select',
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
          storyboardOpen: false,
          storyboardInitialNodeIds: [],
          storyboardTimelineNodeId: null, storyboardFocus: undefined,
          versionReview: undefined,
          timelineRenderJobs: {},
          commentsModalOpen: false,
          commentsTargetNodeId: null,
          characterModalOpen: false,
          characterModalDraftFromNodeId: null,
          saveTemplateModalNodeIds: null,
          saveTemplateDefaultName: '',
          localEditingNodeId: null,
          pendingComposerInsertText: null,
          highlightedNodeId: null,
        });
      },

      resetRuntimeSession: () => {
        resetKnownStyleMeta();
        clearTerminatedRunIds();
        runtimeBag.pendingLaunchCancellations.clear();
        get().resetRuntime();
        set({
          providerStatus: {
            loaded: false,
            deepseekEnabled: true,
            arkEnabled: false,
            speechEnabled: false,
            dashscopeEnabled: false,
            dashscopeAudioEnabled: false,
            dashscopeKeyEnabled: false,
            dashscopeWorkspaceEnabled: false,
            minimaxEnabled: false,
            klingEnabled: false,
          },
          pendingByokAction: null,
          canvasToolMode: 'select',
          fullscreenNodeId: null,
          fullscreenStartEdit: false,
          assetDrawerOpen: false,
          settingsModalOpen: false,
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
          storyboardTimelineNodeId: null, storyboardFocus: undefined,
          versionReview: undefined,
          timelineRenderJobs: {},
          characterModalOpen: false,
          characterModalDraftFromNodeId: null,
          saveTemplateModalNodeIds: null,
          saveTemplateDefaultName: '',
          localEditingNodeId: null,
          pendingComposerInsertText: null,
          highlightedNodeId: null,
        });
      },
    };
  }),
);

registerAgentProviderStatusGetter(() => useRuntimeStore.getState().providerStatus);
