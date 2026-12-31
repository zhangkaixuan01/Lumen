import { getOrCreateDevSingleton } from '@/store/devSingleton';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { type RuntimeStoreState } from './runtimeState';
import { isAgentActivelyWorking, computeEditingCollabLabels, compareStreamIds } from './runtimeSelectors';

interface PendingLaunchCancelEntry {
  wildcard: boolean;
  launchIds: Set<string>;
}

interface RuntimeStoreSingletonBag {
  panelWidthPersistTimer: number | null;
  pendingPanelWidths: { sidebarWidth: number; receptionWidth: number } | null;
  lastCanvasInteractionAt: number;
  viewportIntentRevision: number;
  latestStreamId: string | null;
  editRevision: number;
  cursorFadeTimer: number | null;
  toastClearTimer: number | null;
  composerBannerTimer: number | null;
  memoryBannerTimer: number | null;
  highlightClearTimer: number | null;
  collabExpiryTimer: number | null;
  lastCollaboratorCurrentUserId: string | null;
  flashTimers: Set<number>;
  pendingLaunchCancellations: Map<string, PendingLaunchCancelEntry>;
}

export const runtimeBag = getOrCreateDevSingleton<RuntimeStoreSingletonBag>(
  'useRuntimeStore:runtimeBag',
  () => ({
    panelWidthPersistTimer: null,
    pendingPanelWidths: null,
    lastCanvasInteractionAt: 0,
    viewportIntentRevision: 0,
    latestStreamId: null,
    editRevision: 0,
    cursorFadeTimer: null,
    toastClearTimer: null,
    composerBannerTimer: null,
    memoryBannerTimer: null,
    highlightClearTimer: null,
    collabExpiryTimer: null,
    lastCollaboratorCurrentUserId: null,
    flashTimers: new Set<number>(),
    pendingLaunchCancellations: new Map<string, PendingLaunchCancelEntry>(),
  }),
);

// Selecting a card by keyboard pauses Agent auto-focus but doesn't choose
// a viewport. Keep first fit alive until the user pans, edits or navigates.
export function markCanvasInteraction(intent?: 'selection'): void {
  runtimeBag.lastCanvasInteractionAt = Date.now();
  if (intent !== 'selection') runtimeBag.viewportIntentRevision = getViewportIntentRevision() + 1;
}

export function getViewportIntentRevision(): number {
  return runtimeBag.viewportIntentRevision ?? 0;
}

export function getLastCanvasInteractionAt(): number {
  return runtimeBag.lastCanvasInteractionAt;
}

// Redis delivery order can differ from SQL commit order. Advance even for
// echoes of our own edits, and fetch the full graph if an edit was skipped.
export function acceptEditRevision(revision: unknown, reconcile: () => void): boolean {
  if (typeof revision !== 'number' || !Number.isSafeInteger(revision) || revision < 1) return true;
  const previous = runtimeBag.editRevision ?? 0;
  if (revision <= previous) return false;
  runtimeBag.editRevision = revision;
  if (revision > previous + 1) reconcile();
  return true;
}

export function getLatestStreamId(): string | null {
  return runtimeBag.latestStreamId;
}

export function setLatestStreamId(streamId: string | null): void {
  if (streamId === null) {
    runtimeBag.latestStreamId = null;
    return;
  }
  const trimmed = streamId.trim();
  if (!trimmed) {
    runtimeBag.latestStreamId = null;
    return;
  }
  if (trimmed === '$') {
    return;
  }
  if (!runtimeBag.latestStreamId || compareStreamIds(trimmed, runtimeBag.latestStreamId) > 0) {
    runtimeBag.latestStreamId = trimmed;
  }
}

export function clearAllFlashTimers(): void {
  if (typeof window === 'undefined') {
    runtimeBag.flashTimers.clear();
    return;
  }
  for (const tid of runtimeBag.flashTimers) {
    window.clearTimeout(tid);
  }
  runtimeBag.flashTimers.clear();
}

export function clearCollabExpiryTimer(): void {
  if (runtimeBag.collabExpiryTimer !== null && typeof window !== 'undefined') {
    window.clearTimeout(runtimeBag.collabExpiryTimer);
    runtimeBag.collabExpiryTimer = null;
  }
}

export function scheduleCollabExpiry(
  set: (
    partial:
      | RuntimeStoreState
      | Partial<RuntimeStoreState>
      | ((state: RuntimeStoreState) => RuntimeStoreState | Partial<RuntimeStoreState>),
  ) => void,
  earliestExpiryMs: number | null,
): void {
  clearCollabExpiryTimer();
  if (earliestExpiryMs === null || typeof window === 'undefined') return;
  const delayMs = Math.max(50, Math.ceil(earliestExpiryMs - Date.now()) + 50);
  runtimeBag.collabExpiryTimer = window.setTimeout(() => {
    runtimeBag.collabExpiryTimer = null;
    let nextExpiryMs: number | null = null;
    set((state) => {
      const { labels, earliestExpiryMs: followingExpiry } = computeEditingCollabLabels(
        state.collaborators,
        runtimeBag.lastCollaboratorCurrentUserId,
        state.editingCollabLabelByNodeId,
      );
      nextExpiryMs = followingExpiry;
      if (labels === state.editingCollabLabelByNodeId) return state;
      return { editingCollabLabelByNodeId: labels };
    });
    if (nextExpiryMs !== null) {
      scheduleCollabExpiry(set, nextExpiryMs);
    }
  }, delayMs);
}

export function markPendingLaunchCancelled(threadId: string, launchId?: string): void {
  if (!threadId) return;
  const entry = runtimeBag.pendingLaunchCancellations.get(threadId) ?? {
    wildcard: false,
    launchIds: new Set<string>(),
  };
  if (launchId) {
    entry.launchIds.add(launchId);
    if (entry.launchIds.size > 50) {
      const oldest = entry.launchIds.values().next().value;
      if (oldest) entry.launchIds.delete(oldest);
    }
  } else {
    entry.wildcard = true;
  }
  runtimeBag.pendingLaunchCancellations.set(threadId, entry);
}

export function isPendingLaunchCancelled(threadId: string, launchId?: string): boolean {
  if (!threadId) return false;
  const entry = runtimeBag.pendingLaunchCancellations.get(threadId);
  if (!entry) return false;
  if (entry.wildcard) return true;
  if (launchId) {
    return entry.launchIds.has(launchId);
  }
  return entry.launchIds.size > 0;
}

export function clearPendingLaunchCancelled(threadId: string): void {
  if (!threadId) return;
  runtimeBag.pendingLaunchCancellations.delete(threadId);
}

export function clearCursorFadeTimer(): void {
  if (runtimeBag.cursorFadeTimer !== null && typeof window !== 'undefined') {
    window.clearTimeout(runtimeBag.cursorFadeTimer);
    runtimeBag.cursorFadeTimer = null;
  }
}

export function scheduleCursorFadeOut(
  set: (
    partial:
      | RuntimeStoreState
      | Partial<RuntimeStoreState>
      | ((state: RuntimeStoreState) => RuntimeStoreState | Partial<RuntimeStoreState>),
  ) => void,
  stampedAt: number,
  delayMs = 3200,
): void {
  clearCursorFadeTimer();
  if (typeof window === 'undefined') return;
  runtimeBag.cursorFadeTimer = window.setTimeout(() => {
    runtimeBag.cursorFadeTimer = null;
    set((state) => {
      if (
        isAgentActivelyWorking(
          state.activeRunStatus,
          state.activeRunsByThread,
          useChatStreamStore.getState().streamingByThread,
        )
      ) {
        return state;
      }
      return state.agentCursor && state.agentCursor.updatedAt === stampedAt
        ? { agentCursor: null }
        : state;
    });
  }, delayMs);
}
