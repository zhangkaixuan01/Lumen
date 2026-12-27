import { runtimeBag } from '@/store/runtimeSession';
import { trackNodeWrites } from '@/store/canvasMutationQueue';
import { nodePatchQueue } from '@/store/canvasSession';
import { fetchCanvasBootstrap } from '@/lib/api';
import {
  reconcileServerCanvasMemories, reconcileServerCharacterCards, reconcileServerFolderMemories,
  runWithoutTemporalHistory, useCanvasStore,
} from '@/store/useCanvasStore';
import { compareStreamIds, getLatestStreamId, useRuntimeStore } from '@/store/useRuntimeStore';
import type { AccessRole, CanvasEventPayload, NodeStatus } from '@/types/canvas';
import { captureSnapshotGuard } from './snapshotRules';

function isConcreteStreamId(id: string | null | undefined): id is string {
  if (!id) return false;
  const trimmed = id.trim();
  return Boolean(trimmed) && trimmed !== '0-0' && trimmed !== '$';
}

export function createReconciler(
  originCanvasId: string,
  isCanvasStillActive: () => boolean,
  signal: AbortSignal,
  flushBufferedDeltas: () => void,
  onPermissionsApplied: () => void,
) {
  let read: ReturnType<typeof trackNodeWrites> | undefined;
  let guard: ReturnType<typeof captureSnapshotGuard> | undefined;
  let reconcileTimer: number | null = null;
  let reconcileInFlight = false;
  let pendingReconcile = false;
  let pendingRetryReconcile = false;
  let reconcileRetryUsed = false;
  let lastReconcileAt = 0;
  let failedReads = 0;

  const clearReconcileTimer = () => {
    if (reconcileTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(reconcileTimer);
      reconcileTimer = null;
    }
  };

  // Coalesce overlapping reads, including writes chained onto a pending tail.
  // Re-read from the server after settlement. Never reapply a skipped snapshot.
  let waiting = false;
  const deferred = new Set<string>();
  const afterWrites = async (ids: Set<string>) => {
    for (const id of ids) deferred.add(id);
    if (waiting) return;
    waiting = true;
    try {
      while (isCanvasStillActive() && !signal.aborted) {
        const tails = new Set<Promise<void>>();
        for (const id of deferred) {
          const tail = nodePatchQueue.get(id);
          if (tail) tails.add(tail);
        }
        if (!tails.size) {
          scheduleReconcile(150);
          break;
        }
        await Promise.allSettled(tails);
      }
    } finally {
      waiting = false;
      deferred.clear();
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
    try {
      flushBufferedDeltas();
      read = trackNodeWrites();
      guard = captureSnapshotGuard(useCanvasStore.getState(), read.ids);
      const previousRuntime = useRuntimeStore.getState().nodeRuntime;
      const boot = await fetchCanvasBootstrap(originCanvasId, {
        messagesLimit: 50,
        includeVersions: false,
        signal,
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
      if (detail.id !== originCanvasId) return;
      const plan = guard.select(detail, latestCanvas, currentStreamId !== streamIdBefore);
      if (plan.skippedWrites.size) void afterWrites(plan.skippedWrites);
      if (plan.removeNodes.length || plan.removeEdges.length) {
        latestCanvas.applyServerRemovals(plan.removeNodes, plan.removeEdges);
      }
      latestCanvas.upsertServerNodesAndEdges(
        plan.nodes as unknown as Record<string, unknown>[],
        plan.edges as unknown as Record<string, unknown>[],
      );

      if (!plan.concurrent && snapshot?.edit_revision) {
        runtimeBag.editRevision = Math.max(runtimeBag.editRevision ?? 0, snapshot.edit_revision);
      }

      if (!guard.saw('canvas.renamed') && !plan.concurrent) {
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
      }

      if (!guard.saw('memory.saved') && detail.folder_id && Array.isArray(snapshot?.folder_memories)) {
        reconcileServerFolderMemories(detail.folder_id, snapshot.folder_memories);
      }
      if (!guard.saw('memory.saved') && !guard.saw('canvas.settings.updated') && Array.isArray(detail.settings?.memories)) {
        reconcileServerCanvasMemories(originCanvasId, detail.settings.memories);
      }
      if (!guard.saw('canvas.character_cards.updated') && detail.folder_id && Array.isArray(snapshot?.folder_character_cards)) {
        reconcileServerCharacterCards(
          'folder',
          detail.folder_id,
          snapshot.folder_character_cards,
        );
      }
      if (!guard.saw('canvas.character_cards.updated') && Array.isArray(snapshot?.canvas_character_cards)) {
        reconcileServerCharacterCards(
          'canvas',
          originCanvasId,
          snapshot.canvas_character_cards,
        );
      }

      const resolvedCanEdit = detail.can_edit ?? snapshot?.can_edit;
      if (resolvedCanEdit !== undefined && !guard.saw('canvas.permission.updated')) {
        onPermissionsApplied();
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

      if (!guard.saw('canvas.comments.updated') && Array.isArray(snapshot?.comments)) {
        useCanvasStore.getState().setServerComments(snapshot.comments);
      }

      const runtimeChanged = plan.concurrent || previousRuntime !== useRuntimeStore.getState().nodeRuntime;
      if (snapshot && !runtimeChanged) {
        const initialStatuses: Record<string, NodeStatus> = {};
        // Use the same accepted graph for runtime hydration. An old status
        // must not recreate a deleted node or reset a locally edited one.
        for (const n of plan.nodes) initialStatuses[n.id] = n.status;
        for (const n of useCanvasStore.getState().nodes) {
          const prior = previousRuntime[n.id];
          if (prior && !(n.id in initialStatuses)) initialStatuses[n.id] = prior.status;
        }
        useRuntimeStore
          .getState()
          .hydrateFromSnapshot(snapshot, initialStatuses, { preserveTransientUi: true });
      }

      // A retry is just as vulnerable to a newer delta as the first request.
      if (runtimeChanged && !reconcileRetryUsed) {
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
      read?.stop();
      read = undefined;
      guard = undefined;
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

  return {
    runReconcile, scheduleReconcile,
    observe: (event: CanvasEventPayload) => guard?.observe(event),
    resetFailures() { failedReads = 0; },
    dispose() {
      read?.stop();
      read = undefined;
      guard = undefined;
      clearReconcileTimer();
    },
  };
}
