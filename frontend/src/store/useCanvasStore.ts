import { resetEditBaselines } from '@/api/editBaselines';
import { completeGraphEdit, rememberGraphEdit } from './canvasHistory';
import { clearDeleteHistory } from '@/api/canvasElements';
import { temporal } from 'zundo';
import { create } from 'zustand';
import { immer } from 'zustand/middleware/immer';
import {
  batchCanvasesApi,
  createCanvasApi,
  createCanvasThreadApi,
  createFolderApi,
  deleteCanvasThreadApi,
  fetchCanvasBootstrap,
  fetchCanvasDetail,
  fetchCanvases,
  fetchFolderDetailApi,
  renameFolderApi,
  type RuntimeSnapshotResponse,
  updateCanvasApi,
  updateCanvasThreadApi,
} from '@/lib/api';
import { abortAllWavesForCanvas } from '@/lib/groupWaveManager';
import { preloadCanvasStudioChunks } from '@/lib/preloadStudio';
import { registerCanvasStoreAccessor } from '@/store/canvasStoreRegistry';
import { getOrCreateDevSingleton, runDevSingletonOnce } from '@/store/devSingleton';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useAuthStore } from '@/store/useAuthStore';
import {
  bumpNavigationSeq,
  getNavigationSeq,
  getSessionGeneration,
  useNavigationStore,
} from '@/store/useNavigationStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type {
  AccessRole,
  CanvasMemoryItem,
  CanvasSettingsData,
  CanvasSummary,
  CharacterCardItem,
  FolderItem,
  NodeStatus,
  ProductionBibleData,
} from '@/types/canvas';
import { createCanvasContentActions } from './canvasContentActions';
import { createCanvasConnectionActions } from './canvasConnectionActions';
import { createCanvasGeometryActions } from './canvasGeometryActions';
import { createCanvasNodeActions } from './canvasNodeActions';
import { createCanvasServerActions } from './canvasServerActions';
import { createCanvasRemovalActions } from './canvasRemovalActions';
import { createCanvasGroupActions } from './canvasGroupActions';
import { createCanvasTemplateActions } from './canvasTemplateActions';
import { createCanvasClipboardActions } from './canvasClipboardActions';
import { mapApiNodes, mapApiEdges } from './canvasMapping';
export { mergeActiveCharacterCards, mapApiNodes, mapApiEdges } from './canvasMapping';
import {
  canvasModuleBag,
  nodeVersionSwitchSeq,
  nodePatchQueue,
  folderMemSeq,
  folderMemInFlight,
  folderMemBaseline,
  folderMemBaselineSeq,
  folderLoadSeq,
  folderCacheLruOrder,
  folderMemQueue,
  canvasSettingsSeq,
  canvasSettingsInFlight,
  canvasSettingsBaseline,
  canvasSettingsBaselineSeq,
  canvasCacheLruOrder,
  canvasSettingsQueue,
  folderMemStateLruOrder,
  inFlightNodeVersionLoads,
  deletingThreadIds,
  folderCharCardSeq,
  folderCharCardInFlight,
  folderCharCardBaseline,
  folderCharCardBaselineSeq,
  folderCharCardQueue,
  canvasCharCardSeq,
  canvasCharCardInFlight,
  canvasCharCardBaseline,
  canvasCharCardBaselineSeq,
  canvasCharCardQueue,
  clearRecord,
  touchFolderCacheLru,
  touchCanvasCacheLru,
  setBoundedFolderMemories,
  bumpFolderMemSeq,
  normalizeCanvasSettings,
  bumpCanvasSettingsSeq,
} from './canvasSession';
export {
  getCanvasSessionGeneration,
  bumpCanvasNavigationSeq,
  bumpFolderMemSeq,
  bumpCanvasSettingsSeq,
} from './canvasSession';
import {
  type CanvasStoreState,
  type EnqueueMutationOptions,
  type CanvasActionContext,
} from './canvasState';
export { type MemoryListUpdater, type EnqueueMutationOptions } from './canvasState';
import { withCanvasDerivedState } from './canvasDerived';
export { computeIncomingEdgesByTarget, computeUnresolvedCommentCounts } from './canvasDerived';

export function reconcileServerFolderMemories(
  folderId: string,
  mems: CanvasMemoryItem[],
): void {
  if (!folderId || (folderMemInFlight[folderId] ?? 0) > 0) return;
  bumpFolderMemSeq(folderId, mems);
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      setBoundedFolderMemories(
        state.folderMemoriesById,
        folderId,
        mems,
        state.activeFolderId,
      );
      if (state.activeFolderId === folderId) {
        state.activeFolderMemories = mems;
      }
    });
  });
}

export function reconcileServerCanvasMemories(
  canvasId: string,
  mems: CanvasMemoryItem[],
): void {
  if (!canvasId || (canvasSettingsInFlight[canvasId] ?? 0) > 0) return;
  const cur = useCanvasStore.getState();
  if (cur.activeCanvasId !== canvasId) return;
  const nextSettings = normalizeCanvasSettings({
    ...cur.canvasSettings,
    memories: mems,
  });
  bumpCanvasSettingsSeq(canvasId, nextSettings);
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      if (state.activeCanvasId !== canvasId) return;
      state.canvasSettings = {
        ...state.canvasSettings,
        memories: mems,
      };
    });
  });
}

export function reconcileServerCharacterCards(
  scope: 'canvas' | 'folder',
  scopeId: string,
  cards: CharacterCardItem[],
): void {
  if (!scopeId) return;
  if (scope === 'folder') {
    if ((folderCharCardInFlight[scopeId] ?? 0) > 0) return;
    const cur = useCanvasStore.getState();
    if (cur.activeFolderId !== scopeId) return;
    touchFolderCacheLru(scopeId);
    const seq = (folderCharCardSeq[scopeId] ?? 0) + 1;
    folderCharCardSeq[scopeId] = seq;
    folderCharCardBaseline[scopeId] = cards;
    folderCharCardBaselineSeq[scopeId] = seq;
    runWithoutTemporalHistory(() => {
      useCanvasStore.setState((state) => {
        if (state.activeFolderId === scopeId) {
          state.folderCharacterCards = cards;
        }
      });
    });
    return;
  }
  if ((canvasCharCardInFlight[scopeId] ?? 0) > 0) return;
  const cur = useCanvasStore.getState();
  if (cur.activeCanvasId !== scopeId) return;
  touchCanvasCacheLru(scopeId);
  const seq = (canvasCharCardSeq[scopeId] ?? 0) + 1;
  canvasCharCardSeq[scopeId] = seq;
  canvasCharCardBaseline[scopeId] = cards;
  canvasCharCardBaselineSeq[scopeId] = seq;
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      if (state.activeCanvasId === scopeId) {
        state.canvasCharacterCards = cards;
      }
    });
  });
}

function handleNodeMutationFailure(
  err: unknown,
  gen: number,
  originCanvasId: string,
): void {
  if (gen !== getSessionGeneration()) return;
  if (!originCanvasId || useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
  const status =
    err && typeof err === 'object' && 'status' in err
      ? (err as { status?: unknown }).status
      : undefined;
  if (status === 401) return;

  const now = Date.now();
  if (now - canvasModuleBag.lastMutationErrorToastAt >= 3000) {
    canvasModuleBag.lastMutationErrorToastAt = now;
    const msg =
      status === 403
        ? '当前无权修改该画布，正在同步最新状态'
        : status === 404 || status === 409
          ? '画布内容已变更或已被删除，正在同步最新状态'
          : err instanceof Error && err.message
            ? `画布保存失败：${err.message}`
            : '画布保存失败，正在同步最新状态';
    useRuntimeStore.getState().showToast(msg, 'warning');
  }
  if (typeof window !== 'undefined' && now - canvasModuleBag.lastMutationReconcileAt >= 1500) {
    canvasModuleBag.lastMutationReconcileAt = now;
    window.dispatchEvent(
      new CustomEvent('lumen:canvas-reconcile', {
        detail: { canvasId: originCanvasId },
      }),
    );
  }
}

export function enqueueNodeMutation(
  nodeId: string,
  task: () => Promise<unknown>,
  opts?: EnqueueMutationOptions,
): Promise<void> {
  const gen = getSessionGeneration();
  const originCanvasId = opts?.canvasId ?? useCanvasStore.getState().activeCanvasId;
  const prev = nodePatchQueue.get(nodeId) ?? Promise.resolve();
  let capturedErr: unknown = null;
  let failed = false;
  const next = prev
    .catch(() => {})
    .then(async () => {
      if (gen !== getSessionGeneration()) return;
      await task();
    })
    .catch((err) => {
      failed = true;
      capturedErr = err;
      handleNodeMutationFailure(err, gen, originCanvasId);
    });
  const tracked = next.finally(() => {
    if (nodePatchQueue.get(nodeId) === tracked) {
      nodePatchQueue.delete(nodeId);
    }
  });
  nodePatchQueue.set(nodeId, tracked);
  if (opts?.rethrow) {
    return tracked.then(() => {
      if (failed) throw capturedErr;
    });
  }
  return tracked;
}

export function enqueueBatchNodeMutation(
  nodeIds: string[],
  task: () => Promise<unknown>,
  opts?: EnqueueMutationOptions,
): Promise<void> {
  const gen = getSessionGeneration();
  const originCanvasId = opts?.canvasId ?? useCanvasStore.getState().activeCanvasId;
  const uniqueIds = Array.from(new Set(nodeIds.filter(Boolean)));
  const prevPromises = uniqueIds
    .map((id) => nodePatchQueue.get(id))
    .filter((p): p is Promise<void> => Boolean(p));
  let capturedErr: unknown = null;
  let failed = false;
  const next = Promise.allSettled(prevPromises)
    .then(async () => {
      if (gen !== getSessionGeneration()) return;
      await task();
    })
    .catch((err) => {
      failed = true;
      capturedErr = err;
      handleNodeMutationFailure(err, gen, originCanvasId);
    });
  const tracked = next.finally(() => {
    for (const id of uniqueIds) {
      if (nodePatchQueue.get(id) === tracked) {
        nodePatchQueue.delete(id);
      }
    }
  });
  for (const id of uniqueIds) {
    nodePatchQueue.set(id, tracked);
  }
  if (opts?.rethrow) {
    return tracked.then(() => {
      if (failed) throw capturedErr;
    });
  }
  return tracked;
}

export function hasPendingNodeMutation(nodeId: string): boolean {
  return nodePatchQueue.has(nodeId);
}

export async function flushPendingNodeMutations(nodeIds?: string[]): Promise<void> {
  if (nodeIds) {
    await Promise.allSettled(
      nodeIds.map((id) => nodePatchQueue.get(id)).filter((p): p is Promise<void> => Boolean(p)),
    );
    return;
  }
  await Promise.allSettled(Array.from(nodePatchQueue.values()));
}

export function runWithoutTemporalHistory(fn: () => void): void {
  const temporalState = useCanvasStore.temporal.getState();
  const wasTracking = temporalState.isTracking;
  if (wasTracking) temporalState.pause();
  try {
    fn();
  } finally {
    if (wasTracking) temporalState.resume();
  }
}

function connectBranch(connect: () => void) {
  const before = useCanvasStore.getState();
  const entry = useCanvasStore.temporal.getState().pastStates.at(-1);
  runWithoutTemporalHistory(connect);
  completeGraphEdit(entry, before, useCanvasStore.getState());
}

const initialNavSnapshot = useNavigationStore.getState();

export const useCanvasStore = getOrCreateDevSingleton('useCanvasStore', () =>
  create<CanvasStoreState>()(
    withCanvasDerivedState(
      temporal(
        immer((set, get) => {
          const context: CanvasActionContext = {
            set, get, getHistory: () => useCanvasStore.temporal.getState(),
            runWithoutTemporalHistory, enqueueNodeMutation, enqueueBatchNodeMutation,
            hasPendingNodeMutation, flushPendingNodeMutations, connectBranch,
          };
          return {
            currentView: initialNavSnapshot.currentView,
            sharedCanvasId: initialNavSnapshot.sharedCanvasId,

            workspaceSpace: initialNavSnapshot.workspaceSpace,
            workspaceFolder: initialNavSnapshot.workspaceFolder,

            activeSpaceType: 'personal',
            activeFolderId: null,
            activeFolderName: null,
            folderMemoriesById: {},
            activeFolderMemories: [],
            folderCharacterCards: [],
            canvasCharacterCards: [],
            canvases: [],
            activeCanvasId: '',
            openingCanvasId: initialNavSnapshot.openingCanvasId,
            canEditActiveCanvas: true,
            activeCanvasAccessRole: 'owner',
            activeCanvasOwnerId: null,
            activeCanvasOwnerName: '',
            activeCanvasPendingRequestId: null,
            activeFolderCanEdit: true,
            activeFolderAccessRole: 'owner',
            activeFolderPendingRequestId: null,
            activeThreadId: '',
            threads: [],
            canvasSettings: { memories: [], comments: [] },
            receptionOpen: true,

            nodes: [],
            edges: [],
            graphMetaVersion: 0,
            incomingEdgesByTarget: {},
            unresolvedCommentCountByNodeId: {},
            clipboardNodes: [],
            clipboardEdges: [],
            clipboardPasteCount: 0,
            clipboardInternalPriority: false,

            setActiveCanvasPermissions: (patch) => {
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (patch.canEdit !== undefined) {
                    state.canEditActiveCanvas = patch.canEdit;
                  }
                  if (patch.accessRole !== undefined) {
                    state.activeCanvasAccessRole = patch.accessRole;
                  }
                  if (patch.ownerId !== undefined) {
                    state.activeCanvasOwnerId = patch.ownerId;
                  }
                  if (patch.ownerName !== undefined) {
                    state.activeCanvasOwnerName = patch.ownerName;
                  }
                  if (patch.pendingRequestId !== undefined) {
                    state.activeCanvasPendingRequestId = patch.pendingRequestId;
                  }
                  if (patch.folderCanEdit !== undefined) {
                    state.activeFolderCanEdit = patch.folderCanEdit;
                  }
                  if (patch.folderAccessRole !== undefined) {
                    state.activeFolderAccessRole = patch.folderAccessRole;
                  }
                  if (patch.folderPendingRequestId !== undefined) {
                    state.activeFolderPendingRequestId = patch.folderPendingRequestId;
                  }
                  if (state.activeCanvasId) {
                    const target = state.canvases.find((c) => c.id === state.activeCanvasId);
                    if (target) {
                      if (patch.canEdit !== undefined) target.can_edit = patch.canEdit;
                      if (patch.accessRole !== undefined) target.access_role = patch.accessRole;
                      if (patch.pendingRequestId !== undefined) {
                        target.pending_request_id = patch.pendingRequestId;
                      }
                    }
                  }
                });
              });
            },

            enterAuth: (mode = 'login') => {
              useNavigationStore.getState().enterAuth(mode);
            },

            enterWorkspace: (opts) => {
              useNavigationStore.getState().enterWorkspace(opts);
            },

            enterAudit: () => {
              useNavigationStore.getState().enterAudit();
            },

            enterAdminEvals: (query) => {
              useNavigationStore.getState().enterAdminEvals(query);
            },

            enterSharedCanvas: (canvasId) => {
              useNavigationStore.getState().enterSharedCanvas(canvasId);
            },

            goHome: () => {
              useNavigationStore.getState().goHome();
            },

            setWorkspaceSpace: (space) => {
              useNavigationStore.getState().setWorkspaceSpace(space);
            },

            setWorkspaceFolder: (folder) => {
              useNavigationStore.getState().setWorkspaceFolder(folder);
            },

            setReceptionOpen: (open) => {
              set((state) => {
                state.receptionOpen = open;
              });
            },

            setActiveThreadId: (threadId) => {
              set((state) => {
                state.activeThreadId = threadId;
                state.receptionOpen = true;
              });
              useRuntimeStore.getState().syncComposerActiveThread(threadId);
            },

            createNewThreadInActiveCanvas: async () => {
              if (!get().canEditActiveCanvas) return null;
              const cid = get().activeCanvasId;
              if (!cid) return null;
              try {
                const created = await createCanvasThreadApi(cid);
                if (get().activeCanvasId !== cid) return null;
                set((state) => {
                  if (state.activeCanvasId !== cid) return;
                  if (!state.threads.some((t) => t.id === created.id)) {
                    state.threads.push(created);
                  }
                  state.activeThreadId = created.id;
                  state.receptionOpen = true;
                });
                useRuntimeStore.getState().syncComposerActiveThread(created.id);
                usePreferencesStore.getState().resetAgentComposerDefaults();
                useRuntimeStore.getState().triggerComposerExpand();
                return created;
              } catch {
                return null;
              }
            },

            updateThreadTitle: (threadId, title) =>
              set((state) => {
                const target = state.threads.find((t) => t.id === threadId);
                if (target && title.trim()) {
                  target.title = title.trim();
                }
              }),

            applyServerCanvasRename: ({ canvasId, title, threadId, threadTitle }) => {
              const cleanTitle = typeof title === 'string' ? title.trim() : '';
              const cleanTid = typeof threadId === 'string' ? threadId.trim() : '';
              const cleanThreadTitle = typeof threadTitle === 'string' ? threadTitle.trim() : '';
              if (!cleanTitle && !(cleanTid && cleanThreadTitle)) return;

              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (canvasId) {
                    const targetCanvas = state.canvases.find((c) => c.id === canvasId);
                    if (targetCanvas) {
                      if (cleanTitle) {
                        targetCanvas.title = cleanTitle;
                      }
                      if (cleanTid && cleanThreadTitle && Array.isArray(targetCanvas.threads)) {
                        const nestedTh = targetCanvas.threads.find((t) => t.id === cleanTid);
                        if (nestedTh) nestedTh.title = cleanThreadTitle;
                      }
                    }
                  }
                  if (cleanTid && cleanThreadTitle && (!canvasId || state.activeCanvasId === canvasId)) {
                    const activeTh = state.threads.find((t) => t.id === cleanTid);
                    if (activeTh) activeTh.title = cleanThreadTitle;
                  }
                });
              });
            },

            renameThreadInActiveCanvas: async (threadId, newTitle) => {
              if (!get().canEditActiveCanvas) return;
              const cid = get().activeCanvasId;
              const clean = newTitle.trim();
              if (!cid || !clean) return;
              const prevTitle = get().threads.find((t) => t.id === threadId)?.title;
              if (prevTitle === clean) return;
              set((state) => {
                const target = state.threads.find((t) => t.id === threadId);
                if (target) target.title = clean;
              });
              try {
                await updateCanvasThreadApi(cid, threadId, clean);
              } catch {
                if (prevTitle !== undefined && get().activeCanvasId === cid) {
                  set((state) => {
                    if (state.activeCanvasId !== cid) return;
                    const target = state.threads.find((t) => t.id === threadId);
                    if (target) target.title = prevTitle;
                  });
                }
              }
            },

            deleteThreadInActiveCanvas: async (threadId) => {
              if (!get().canEditActiveCanvas) return;
              const gen = getSessionGeneration();
              const cid = get().activeCanvasId;
              if (!cid || !threadId) return;
              const target = get().threads.find((t) => t.id === threadId);
              if (!target || target.role === 'reception_desk') return;
              const inflightKey = `${cid}:${threadId}`;
              if (deletingThreadIds.has(inflightKey)) return;
              deletingThreadIds.add(inflightKey);

              try {
                await deleteCanvasThreadApi(cid, threadId);
                if (gen !== getSessionGeneration() || get().activeCanvasId !== cid) return;
                let nextActiveThreadId = get().activeThreadId;
                runWithoutTemporalHistory(() => {
                  set((state) => {
                    if (state.activeCanvasId !== cid) return;
                    state.threads = state.threads.filter((t) => t.id !== threadId);
                    if (state.activeThreadId === threadId) {
                      const fallback =
                        state.threads.find((t) => t.role === 'reception_desk') ?? state.threads[0];
                      state.activeThreadId = fallback?.id ?? '';
                    }
                    nextActiveThreadId = state.activeThreadId;
                  });
                });
                if (nextActiveThreadId) {
                  useRuntimeStore.getState().syncComposerActiveThread(nextActiveThreadId);
                }
                useRuntimeStore.getState().removeThreadMessages(threadId);
              } catch (err) {
                if (gen !== getSessionGeneration() || get().activeCanvasId !== cid) return;
                useRuntimeStore
                  .getState()
                  .showToast(err instanceof Error ? err.message : '删除会话失败', 'warning');
              } finally {
                if (gen === getSessionGeneration()) {
                  deletingThreadIds.delete(inflightKey);
                }
              }
            },

            loadScopedCanvases: async (spaceType, folderId) => {
              const gen = getSessionGeneration();
              if (folderId === null) {
                // Standalone single canvas: only this canvas belongs here (not other root canvases)
                const curId = get().activeCanvasId;
                if (!curId) {
                  set((state) => {
                    state.canvases = [];
                  });
                  return [];
                }
                try {
                  const detail = await fetchCanvasDetail(curId);
                  if (gen !== getSessionGeneration() || get().activeCanvasId !== curId) return [];
                  const singleList = detail.folder_id === null ? [detail] : [];
                  set((state) => {
                    if (state.activeCanvasId !== curId) return;
                    state.canvases = singleList;
                  });
                  return singleList;
                } catch {
                  if (gen !== getSessionGeneration() || get().activeCanvasId !== curId) return [];
                  set((state) => {
                    if (state.activeCanvasId !== curId) return;
                    state.canvases = [];
                  });
                  return [];
                }
              }

              const originCanvasId = get().activeCanvasId;
              const list = await fetchCanvases({
                spaceType,
                teamId: spaceType === 'team' ? useTeamStore.getState().activeTeamId : null,
                folderId,
              });
              if (
                gen !== getSessionGeneration() ||
                get().activeFolderId !== folderId ||
                get().activeSpaceType !== spaceType ||
                (originCanvasId && get().activeCanvasId !== originCanvasId)
              ) {
                return list;
              }
              set((state) => {
                state.canvases = list;
              });
              return list;
            },

            openCanvasInWorkspace: async (canvasId, folderContextOrOpts, opts) => {
              const isFolderObj =
                folderContextOrOpts != null &&
                'id' in folderContextOrOpts &&
                'name' in folderContextOrOpts;
              const folderContext = isFolderObj
                ? folderContextOrOpts
                : (folderContextOrOpts?.folderContext ?? null);
              const redirectOnDenied =
                opts?.redirectOnDenied ??
                (!isFolderObj && folderContextOrOpts?.redirectOnDenied !== undefined
                  ? folderContextOrOpts.redirectOnDenied
                  : true);

              const qIdx = canvasId.indexOf('?');
              const cleanId = qIdx >= 0 ? canvasId.slice(0, qIdx) : canvasId;
              if (!cleanId) return;
              const sessionGen = getSessionGeneration();
              const navSeq = bumpNavigationSeq();
              const hashPrefix = `#canvas/${cleanId}?`;
              const rawQuery =
                qIdx >= 0
                  ? canvasId.slice(qIdx + 1)
                  : window.location.hash.startsWith(hashPrefix)
                    ? window.location.hash.slice(hashPrefix.length)
                    : '';
              const urlParams = new URLSearchParams(rawQuery);
              const targetNodeId = urlParams.get('node')?.trim() || '';
              const targetThreadId = urlParams.get('thread')?.trim() || '';

              useNavigationStore.getState().setOpeningCanvasId(cleanId);

              let detail: CanvasSummary;
              let snapshot: RuntimeSnapshotResponse | null;
              try {
                const [boot] = await Promise.all([
                  fetchCanvasBootstrap(cleanId, { messagesLimit: 50, includeVersions: false }),
                  preloadCanvasStudioChunks().catch(() => null),
                ]);
                if (
                  navSeq !== getNavigationSeq() ||
                  sessionGen !== getSessionGeneration() ||
                  useNavigationStore.getState().openingCanvasId !== cleanId
                ) {
                  return;
                }
                detail = boot.canvas;
                snapshot = boot.runtime;
              } catch (err) {
                const wasStillOpening =
                  navSeq === getNavigationSeq() &&
                  sessionGen === getSessionGeneration() &&
                  useNavigationStore.getState().openingCanvasId === cleanId;
                if (wasStillOpening) {
                  useNavigationStore.getState().setOpeningCanvasId(null);
                }
                if (!wasStillOpening) return;
                const status = (err as { status?: number } | null)?.status;
                if (status === 404 || status === 403) {
                  const errMsg =
                    err instanceof Error && err.message
                      ? err.message
                      : status === 403
                        ? redirectOnDenied
                          ? '无权访问该画布，已返回工作空间'
                          : '无权访问该画布'
                        : redirectOnDenied
                          ? '该画布不存在或已被删除，已返回工作空间'
                          : '该画布不存在或已被删除';
                  useRuntimeStore.getState().setComposerBanner({ kind: 'error', text: errMsg });
                  useRuntimeStore.getState().showToast(errMsg, 'warning');
                  if (redirectOnDenied) {
                    get().enterWorkspace();
                  }
                  return;
                }
                throw err;
              }

              if (detail.space_type === 'team' && detail.team_id) {
                useTeamStore.getState().setActiveTeamId(detail.team_id);
              }

              const prevState = get();
              let initialScopedList: CanvasSummary[];
              let resolvedProjectName: string | null = null;

              if (detail.folder_id === null) {
                // Standalone single canvas ("如果只有一个画布的话那就是单纯的画布")
                initialScopedList = [detail];
                resolvedProjectName = null;
              } else {
                const existingSiblings = prevState.canvases.filter(
                  (c) => c.folder_id === detail.folder_id,
                );
                initialScopedList =
                  existingSiblings.length > 0
                    ? existingSiblings.some((c) => c.id === detail.id)
                      ? existingSiblings.map((c) => (c.id === detail.id ? detail : c))
                      : [detail, ...existingSiblings]
                    : [detail];

                if (folderContext?.id === detail.folder_id && folderContext.name) {
                  resolvedProjectName = folderContext.name;
                } else if (snapshot?.folder_name) {
                  resolvedProjectName = snapshot.folder_name;
                } else if (
                  prevState.workspaceFolder?.id === detail.folder_id &&
                  prevState.workspaceFolder.name
                ) {
                  resolvedProjectName = prevState.workspaceFolder.name;
                } else if (prevState.activeFolderId === detail.folder_id && prevState.activeFolderName) {
                  resolvedProjectName = prevState.activeFolderName;
                } else {
                  resolvedProjectName = '未命名项目';
                }
              }

              const initialStatuses: Record<string, NodeStatus> = {};
              for (const n of detail.nodes ?? []) {
                initialStatuses[n.id] = n.status;
              }

              const allThreads = snapshot?.threads ?? detail.threads ?? [];
              const matchedThread = targetThreadId
                ? allThreads.find((t) => t.id === targetThreadId)
                : undefined;
              const receptionThread =
                allThreads.find((t) => t.role === 'reception_desk') ?? allThreads[0];
              const mappedNodes = mapApiNodes(detail.nodes);
              const matchedNodeExists = Boolean(
                targetNodeId && mappedNodes.some((n) => n.id === targetNodeId),
              );

              const resolvedCanEdit = detail.can_edit ?? snapshot?.can_edit ?? true;
              const resolvedAccessRole: AccessRole =
                detail.access_role ?? snapshot?.access_role ?? (resolvedCanEdit ? 'owner' : 'viewer');
              const resolvedOwnerId = detail.owner_id ?? snapshot?.owner_id ?? null;
              const resolvedOwnerName = detail.owner_name ?? snapshot?.owner_name ?? '';
              const resolvedPendingRequestId = resolvedCanEdit
                ? null
                : (detail.pending_request_id ?? snapshot?.pending_request_id ?? null);
              const initialFolderCanEdit =
                snapshot?.folder_can_edit ?? (detail.folder_id ? false : true);
              const initialFolderAccessRole: AccessRole = detail.folder_id
                ? (snapshot?.folder_access_role ?? (initialFolderCanEdit ? 'editor' : 'viewer'))
                : 'owner';
              const initialFolderPendingRequestId = detail.folder_id
                ? (initialFolderCanEdit ? null : (snapshot?.folder_pending_request_id ?? null))
                : null;

              const baseSettings = normalizeCanvasSettings(detail.settings);
              const mergedSettings: CanvasSettingsData = {
                ...baseSettings,
                ...(Array.isArray(snapshot?.comments) ? { comments: snapshot.comments } : {}),
                ...(snapshot?.production_bible !== undefined
                  ? {
                      production_bible:
                        (snapshot.production_bible as ProductionBibleData | null) ?? undefined,
                    }
                  : {}),
              };

              const prevActiveCanvasId = get().activeCanvasId;
              if (prevActiveCanvasId && prevActiveCanvasId !== detail.id) {
                abortAllWavesForCanvas(prevActiveCanvasId);
                useAudioPlaybackStore.getState().stop();
                nodeVersionSwitchSeq.clear();
              }

              const wasInCanvas = useNavigationStore.getState().currentView === 'canvas';
              // Commit activeCanvasId & canvas graph state BEFORE hydrating runtime so Canvas B
              // never pollutes Canvas A's canvasSettingsSeq or reads Canvas A's activeThreadId
              bumpCanvasSettingsSeq(detail.id, mergedSettings);
              runWithoutTemporalHistory(() => {
                set((state) => {
                  state.openingCanvasId = null;
                  state.activeSpaceType = detail.space_type;
                  state.activeFolderId = detail.folder_id;
                  state.activeFolderName = detail.folder_id
                    ? (resolvedProjectName || snapshot?.folder_name || state.activeFolderName || '未命名项目')
                    : null;
                  state.activeFolderCanEdit = initialFolderCanEdit;
                  state.activeFolderAccessRole = initialFolderAccessRole;
                  state.activeFolderPendingRequestId = initialFolderPendingRequestId;
                  if (detail.folder_id && Array.isArray(snapshot?.folder_memories)) {
                    setBoundedFolderMemories(
                      state.folderMemoriesById,
                      detail.folder_id,
                      snapshot.folder_memories,
                      detail.folder_id,
                    );
                  }
                  state.activeFolderMemories = detail.folder_id
                    ? (state.folderMemoriesById[detail.folder_id] ?? [])
                    : [];
                  state.folderCharacterCards = detail.folder_id
                    ? (Array.isArray(snapshot?.folder_character_cards)
                        ? snapshot.folder_character_cards
                        : [])
                    : [];
                  state.canvasCharacterCards = Array.isArray(snapshot?.canvas_character_cards)
                    ? snapshot.canvas_character_cards
                    : [];
                  state.canvases = initialScopedList;
                  state.activeCanvasId = detail.id;
                  state.canEditActiveCanvas = resolvedCanEdit;
                  state.activeCanvasAccessRole = resolvedAccessRole;
                  state.activeCanvasOwnerId = resolvedOwnerId;
                  state.activeCanvasOwnerName = resolvedOwnerName;
                  state.activeCanvasPendingRequestId = resolvedPendingRequestId;
                  state.threads = allThreads;
                  state.activeThreadId = (matchedThread ?? receptionThread)?.id ?? '';
                  if (!wasInCanvas || matchedThread) {
                    state.receptionOpen = true;
                  }
                  state.canvasSettings = mergedSettings;
                  state.nodes = matchedNodeExists
                    ? mappedNodes.map((n) => ({ ...n, selected: n.id === targetNodeId }))
                    : mappedNodes;
                  state.edges = mapApiEdges(detail.edges);
                  state.currentView = 'canvas';
                });
              });
              useNavigationStore.getState().commitCanvasOpened(detail.id);

              if (snapshot) {
                useRuntimeStore.getState().hydrateFromSnapshot(snapshot, initialStatuses);
              } else {
                useRuntimeStore.getState().resetRuntime();
              }
              const initialActiveTid = get().activeThreadId;
              if (initialActiveTid) {
                useRuntimeStore.getState().syncComposerActiveThread(initialActiveTid);
              }

              // Hydrate sibling canvases & any missing auxiliary metadata asynchronously without blocking entry
              if (detail.folder_id) {
                const targetFolderId = detail.folder_id;
                const openedDetailTitle = detail.title;
                const effectiveTeamId =
                  detail.space_type === 'team'
                    ? (detail.team_id ?? useTeamStore.getState().activeTeamId)
                    : null;
                void fetchCanvases({
                  spaceType: detail.space_type,
                  teamId: effectiveTeamId,
                  folderId: targetFolderId,
                })
                  .then((list) => {
                    if (
                      sessionGen !== getSessionGeneration() ||
                      get().activeCanvasId !== detail.id ||
                      get().activeFolderId !== targetFolderId
                    ) {
                      return;
                    }
                    runWithoutTemporalHistory(() => {
                      set((state) => {
                        if (
                          sessionGen !== getSessionGeneration() ||
                          state.activeCanvasId !== detail.id ||
                          state.activeFolderId !== targetFolderId
                        ) {
                          return;
                        }
                        const curEntry = state.canvases.find((c) => c.id === detail.id);
                        const concurrentTitle =
                          curEntry && curEntry.title !== openedDetailTitle ? curEntry.title : null;
                        state.canvases = concurrentTitle
                          ? list.map((c) =>
                              c.id === detail.id ? { ...c, title: concurrentTitle } : c,
                            )
                          : list;
                      });
                    });
                  })
                  .catch(() => {});

                if (!Array.isArray(snapshot?.folder_memories)) {
                  void get().loadFolderMemories(targetFolderId).catch(() => {});
                }
                if (snapshot?.folder_character_cards === undefined) {
                  void get().loadFolderCharacterCards(targetFolderId).catch(() => {});
                }
              }
              if (snapshot?.canvas_character_cards === undefined) {
                void get().loadCanvasCharacterCards(detail.id).catch(() => {});
              }
              useCanvasStore.temporal.getState().clear();
              if (matchedNodeExists) {
                useRuntimeStore.getState().pulseHighlightNode(targetNodeId);
                useRuntimeStore
                  .getState()
                  .requestViewportFocus({ nodeIds: [targetNodeId], highlight: true, ts: Date.now() });
              }
              const nextHashBase = `#canvas/${detail.id}`;
              const nextHashFull = rawQuery ? `${nextHashBase}?${rawQuery}` : nextHashBase;
              if (window.location.hash !== nextHashFull) {
                window.history.pushState(null, '', nextHashFull);
              }
            },

            applyCanvasDeepLinkParams: (rawQuery) => {
              if (!rawQuery) return;
              const urlParams = new URLSearchParams(rawQuery);
              const targetNodeId = urlParams.get('node')?.trim() || '';
              const targetThreadId = urlParams.get('thread')?.trim() || '';
              if (!targetNodeId && !targetThreadId) return;

              let matchedNodeExists = false;
              let switchedThreadId = '';
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (targetThreadId && state.threads.some((t) => t.id === targetThreadId)) {
                    state.activeThreadId = targetThreadId;
                    state.receptionOpen = true;
                    switchedThreadId = targetThreadId;
                  }
                  if (targetNodeId && state.nodes.some((n) => n.id === targetNodeId)) {
                    matchedNodeExists = true;
                    state.nodes = state.nodes.map((n) => ({
                      ...n,
                      selected: n.id === targetNodeId,
                    }));
                  }
                });
              });
              if (switchedThreadId) {
                useRuntimeStore.getState().syncComposerActiveThread(switchedThreadId);
              }
              if (matchedNodeExists) {
                useRuntimeStore.getState().pulseHighlightNode(targetNodeId);
                useRuntimeStore
                  .getState()
                  .requestViewportFocus({ nodeIds: [targetNodeId], highlight: true, ts: Date.now() });
              }
            },

            resetCanvasSession: (opts) => {
              useNavigationStore.getState().resetCanvasSession(opts);
            },

            createAndOpenCanvas: async (opts) => {
              const sessionGen = getSessionGeneration();
              const navSeq = bumpNavigationSeq();
              const navSnap = useNavigationStore.getState();
              const spaceType = opts?.spaceType ?? navSnap.workspaceSpace ?? 'personal';
              const folderId = opts && 'folderId' in opts ? (opts.folderId ?? null) : null;
              const activeTeamId = spaceType === 'team' ? useTeamStore.getState().activeTeamId : null;
              const [created] = await Promise.all([
                createCanvasApi({
                  title: opts?.title ?? '未命名画布',
                  space_type: spaceType,
                  team_id: activeTeamId,
                  folder_id: folderId,
                  seed_starter_node: opts?.seedStarterNode ?? false,
                }),
                preloadCanvasStudioChunks().catch(() => null),
              ]);

              if (
                navSeq !== getNavigationSeq() ||
                sessionGen !== getSessionGeneration() ||
                !useAuthStore.getState().token
              ) {
                return created;
              }

              const existingSiblings =
                created.folder_id === null
                  ? []
                  : get().canvases.filter((c) => c.folder_id === created.folder_id);
              const scopedList =
                created.folder_id === null ? [created] : [created, ...existingSiblings];

              const prevActiveCanvasId = get().activeCanvasId;
              if (prevActiveCanvasId && prevActiveCanvasId !== created.id) {
                abortAllWavesForCanvas(prevActiveCanvasId);
                useAudioPlaybackStore.getState().stop();
                nodeVersionSwitchSeq.clear();
              }
              const normalizedCreatedSettings = normalizeCanvasSettings(created.settings);
              bumpCanvasSettingsSeq(created.id, normalizedCreatedSettings);
              const latestWorkspaceFolderName = useNavigationStore.getState().workspaceFolder?.name;
              runWithoutTemporalHistory(() => {
                set((state) => {
                  const prevFolderId = state.activeFolderId;
                  const prevFolderRole = state.activeFolderAccessRole;
                  state.openingCanvasId = null;
                  state.activeSpaceType = created.space_type;
                  state.activeFolderId = created.folder_id;
                  state.activeFolderName = created.folder_id
                    ? (opts?.folderName ?? latestWorkspaceFolderName ?? '未命名项目')
                    : null;
                  state.activeFolderMemories = created.folder_id
                    ? (state.folderMemoriesById[created.folder_id] ?? [])
                    : [];
                  if (!created.folder_id || prevFolderId !== created.folder_id) {
                    state.folderCharacterCards = [];
                  }
                  state.canvasCharacterCards = [];
                  state.canvases = scopedList;
                  state.activeCanvasId = created.id;
                  state.canEditActiveCanvas = created.can_edit ?? true;
                  state.activeCanvasAccessRole = created.access_role ?? 'owner';
                  state.activeCanvasOwnerId = created.owner_id ?? null;
                  state.activeCanvasOwnerName = created.owner_name ?? '';
                  state.activeCanvasPendingRequestId = null;
                  state.activeFolderCanEdit = true;
                  state.activeFolderAccessRole = created.folder_id
                    ? created.space_type === 'personal'
                      ? 'owner'
                      : prevFolderId === created.folder_id && prevFolderRole !== 'viewer'
                        ? prevFolderRole
                        : 'editor'
                    : 'owner';
                  state.activeFolderPendingRequestId = null;
                  state.threads = created.threads ?? [];
                  state.activeThreadId = created.threads[0]?.id ?? '';
                  state.receptionOpen = true;
                  state.canvasSettings = normalizedCreatedSettings;
                  state.nodes = mapApiNodes(created.nodes);
                  state.edges = mapApiEdges(created.edges);
                  state.currentView = 'canvas';
                });
              });
              useNavigationStore.getState().commitCanvasOpened(created.id);
              usePreferencesStore.getState().resetAgentComposerDefaults();
              useRuntimeStore.getState().resetRuntime();
              if (created.threads?.[0]?.id) {
                useRuntimeStore.getState().syncComposerActiveThread(created.threads[0].id);
              }
              if (created.folder_id) {
                const targetFolderId = created.folder_id;
                const createdTitle = created.title;
                void fetchCanvases({
                  spaceType: created.space_type,
                  teamId: created.team_id ?? activeTeamId,
                  folderId: targetFolderId,
                })
                  .then((list) => {
                    if (
                      sessionGen !== getSessionGeneration() ||
                      get().activeCanvasId !== created.id ||
                      get().activeFolderId !== targetFolderId
                    ) {
                      return;
                    }
                    runWithoutTemporalHistory(() => {
                      set((state) => {
                        if (
                          sessionGen !== getSessionGeneration() ||
                          state.activeCanvasId !== created.id ||
                          state.activeFolderId !== targetFolderId
                        ) {
                          return;
                        }
                        const curEntry = state.canvases.find((c) => c.id === created.id);
                        const concurrentTitle =
                          curEntry && curEntry.title !== createdTitle ? curEntry.title : null;
                        state.canvases = concurrentTitle
                          ? list.map((c) =>
                              c.id === created.id ? { ...c, title: concurrentTitle } : c,
                            )
                          : list;
                      });
                    });
                  })
                  .catch(() => {});
                void get().loadFolderMemories(targetFolderId).catch(() => {});
                void get().loadFolderCharacterCards(targetFolderId).catch(() => {});
              }
              useCanvasStore.temporal.getState().clear();
              window.history.pushState(null, '', `#canvas/${created.id}`);
              return created;
            },

            selectCanvas: async (canvasId) => {
              if (canvasId === get().activeCanvasId) return;
              const fid = get().activeFolderId;
              const fname = get().activeFolderName;
              await get().openCanvasInWorkspace(
                canvasId,
                fid ? { id: fid, name: fname ?? '未命名项目' } : null,
              );
            },

            switchToProject: async (project) => {
              if (project.id === get().activeFolderId) return;
              const sessionGen = getSessionGeneration();
              const navSeq = bumpNavigationSeq();
              const spaceType = get().activeSpaceType;
              const list = await fetchCanvases({
                spaceType,
                teamId: spaceType === 'team' ? useTeamStore.getState().activeTeamId : null,
                folderId: project.id,
                limit: 1,
              });
              if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
              if (list.length > 0) {
                await get().openCanvasInWorkspace(list[0].id, { id: project.id, name: project.name });
                return;
              }

              let canEditFolder = project.can_edit;
              if (canEditFolder === undefined) {
                const detail = await fetchFolderDetailApi(project.id).catch(() => null);
                if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
                canEditFolder = detail ? detail.can_edit !== false : false;
              }
              if (canEditFolder === false) {
                const msg = `项目「${project.name}」当前为空且为只读模式，已打开项目视图`;
                useRuntimeStore.getState().showToast(msg, 'info');
                get().enterWorkspace({
                  space: spaceType,
                  folder: { id: project.id, name: project.name },
                });
                return;
              }

              await get().createAndOpenCanvas({
                title: '未命名画布',
                spaceType,
                folderId: project.id,
                folderName: project.name,
                seedStarterNode: false,
              });
            },

            createProjectAndOpenCanvas: async (opts) => {
              const sessionGen = getSessionGeneration();
              const navSeq = bumpNavigationSeq();
              const spaceType = opts?.spaceType ?? get().activeSpaceType ?? 'personal';
              const projName = opts?.name?.trim() || '未命名项目';
              const activeTeamId = spaceType === 'team' ? useTeamStore.getState().activeTeamId : null;
              const createdProject = await createFolderApi(projName, spaceType, activeTeamId);
              if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
              await get().createAndOpenCanvas({
                title: '未命名画布',
                spaceType,
                folderId: createdProject.id,
                folderName: createdProject.name,
                seedStarterNode: false,
              });
            },

            createSiblingCanvasInCurrentScope: async () => {
              const { activeSpaceType, activeFolderId, activeFolderName, activeCanvasId, canvases } =
                get();
              if (
                activeFolderId === null
                  ? get().activeCanvasAccessRole !== 'owner'
                  : !get().activeFolderCanEdit
              ) {
                return;
              }

              // If currently viewing a standalone canvas, creating another canvas here automatically
              // promotes them into a Project ('项目') containing both the existing canvas and the new canvas!
              if (activeFolderId === null) {
                const sessionGen = getSessionGeneration();
                const navSeq = bumpNavigationSeq();
                const curCanvas = canvases.find((c) => c.id === activeCanvasId) ?? canvases[0];
                const baseTitle = curCanvas?.title?.trim() ?? '';
                const projectName =
                  baseTitle && baseTitle !== '未命名画布' ? baseTitle : '未命名项目';

                const activeTeamId =
                  activeSpaceType === 'team' ? useTeamStore.getState().activeTeamId : null;
                const newProject = await createFolderApi(projectName, activeSpaceType, activeTeamId);
                if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
                if (activeCanvasId) {
                  await batchCanvasesApi({
                    canvas_ids: [activeCanvasId],
                    action: 'move_to_folder',
                    target_folder_id: newProject.id,
                  });
                  if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
                }

                await get().createAndOpenCanvas({
                  title: '未命名画布 2',
                  spaceType: activeSpaceType,
                  folderId: newProject.id,
                  folderName: newProject.name,
                  seedStarterNode: false,
                });
                return;
              }

              const nextIndex = canvases.length + 1;
              await get().createAndOpenCanvas({
                title: `未命名画布 ${nextIndex}`,
                spaceType: activeSpaceType,
                folderId: activeFolderId,
                folderName: activeFolderName,
                seedStarterNode: false,
              });
            },

            renameCurrentHeaderEntity: async (newName) => {
              const clean = newName.trim();
              if (!clean) return;
              const {
                activeFolderId,
                activeFolderName,
                activeCanvasId,
                activeSpaceType,
                canEditActiveCanvas,
                activeFolderAccessRole,
              } = get();
              if (activeFolderId) {
                if (activeFolderAccessRole !== 'owner') return;
                const prevFolderName = activeFolderName;
                const prevWorkspaceFolder = useNavigationStore.getState().workspaceFolder;
                get().syncRenamedFolder(activeFolderId, clean);
                try {
                  await renameFolderApi(activeFolderId, clean);
                } catch (err) {
                  if (prevFolderName) {
                    get().syncRenamedFolder(activeFolderId, prevFolderName);
                  } else {
                    runWithoutTemporalHistory(() => {
                      set((state) => {
                        if (state.activeFolderId === activeFolderId) {
                          state.activeFolderName = prevFolderName;
                        }
                      });
                    });
                    if (
                      prevWorkspaceFolder &&
                      useNavigationStore.getState().workspaceFolder?.id === activeFolderId
                    ) {
                      useNavigationStore.getState().syncRenamedWorkspaceFolder(
                        activeFolderId,
                        prevWorkspaceFolder.name,
                      );
                    }
                  }
                  useRuntimeStore
                    .getState()
                    .showToast(err instanceof Error ? err.message : '重命名项目失败', 'warning');
                }
              } else if (activeCanvasId) {
                if (!canEditActiveCanvas) return;
                const prevTitle = get().canvases.find((c) => c.id === activeCanvasId)?.title;
                set((state) => {
                  const target = state.canvases.find((c) => c.id === activeCanvasId);
                  if (target) target.title = clean;
                });
                try {
                  await updateCanvasApi(activeCanvasId, { title: clean });
                  if (get().activeCanvasId === activeCanvasId) {
                    await get().loadScopedCanvases(activeSpaceType, null).catch(() => {});
                  }
                } catch (err) {
                  if (prevTitle !== undefined && get().activeCanvasId === activeCanvasId) {
                    set((state) => {
                      if (state.activeCanvasId !== activeCanvasId) return;
                      const target = state.canvases.find((c) => c.id === activeCanvasId);
                      if (target) target.title = prevTitle;
                    });
                  }
                  useRuntimeStore
                    .getState()
                    .showToast(err instanceof Error ? err.message : '重命名画布失败', 'warning');
                }
              }
            },

            syncRenamedFolder: (folderId, newName) => {
              const clean = newName.trim();
              if (!folderId || !clean) return;
              useNavigationStore.getState().syncRenamedWorkspaceFolder(folderId, clean);
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeFolderId === folderId) {
                    state.activeFolderName = clean;
                  }
                });
              });
            },

            cleanupDeletedFolder: (folderId) => {
              if (!folderId) return;
              useNavigationStore.getState().cleanupDeletedWorkspaceFolder(folderId);
              folderMemSeq[folderId] = (folderMemSeq[folderId] ?? 0) + 1;
              folderLoadSeq[folderId] = (folderLoadSeq[folderId] ?? 0) + 1;
              delete folderMemInFlight[folderId];
              delete folderMemBaseline[folderId];
              delete folderMemBaselineSeq[folderId];
              folderCharCardSeq[folderId] = (folderCharCardSeq[folderId] ?? 0) + 1;
              delete folderCharCardInFlight[folderId];
              delete folderCharCardBaseline[folderId];
              delete folderCharCardBaselineSeq[folderId];
              runWithoutTemporalHistory(() => {
                set((state) => {
                  delete state.folderMemoriesById[folderId];
                  if (state.activeFolderId === folderId) {
                    state.activeFolderId = null;
                    state.activeFolderName = null;
                    state.activeFolderCanEdit = true;
                    state.activeFolderAccessRole = 'owner';
                    state.activeFolderPendingRequestId = null;
                  }
                  state.activeFolderMemories = state.activeFolderId
                    ? (state.folderMemoriesById[state.activeFolderId] ?? [])
                    : [];
                });
              });
            },

            ...createCanvasContentActions(context),

            ...createCanvasConnectionActions(context),

            ...createCanvasGeometryActions(context),

            ...createCanvasNodeActions(context),

            ...createCanvasServerActions(context),

            ...createCanvasRemovalActions(context),

            ...createCanvasGroupActions(context),

            ...createCanvasTemplateActions(context),

            ...createCanvasClipboardActions(context),

            setGraph: (nodes, edges) => {
              if (!get().canEditActiveCanvas) return;
              set((state) => {
                state.nodes = nodes;
                state.edges = edges;
              });
              const canvasId = get().activeCanvasId;
              if (canvasId) {
                const rtMap = useRuntimeStore.getState().nodeRuntime;
                const geometryUpdates: Array<{
                  id: string;
                  position_x?: number;
                  position_y?: number;
                  width?: number;
                  height?: number;
                }> = [];
                for (const n of nodes) {
                  if (
                    n.type === 'mediaNode' &&
                    (n.data.locked || Boolean(rtMap[n.id]?.lockedByAgent))
                  ) {
                    continue;
                  }
                  geometryUpdates.push({
                    id: n.id,
                    position_x: n.position.x,
                    position_y: n.position.y,
                    ...(n.type === 'groupNode' &&
                    typeof n.style?.width === 'number' &&
                    typeof n.style?.height === 'number'
                      ? { width: n.style.width, height: n.style.height }
                      : {}),
                  });
                }
                if (geometryUpdates.length > 0) {
                  get().batchPersistNodeGeometry(geometryUpdates);
                }
              }
            },
          };
        }),
        {
          limit: 50,
          partialize: (state) => ({
            nodes: state.nodes,
            edges: state.edges,
          }),
          // Early-exit on unchanged graph or drag frames BEFORE equality so Zundo never clones `nodes` at 60-120Hz
          diff: (past, curr) => {
            if (
              (past.nodes === curr.nodes && past.edges === curr.edges) ||
              Boolean(past.nodes?.some((n) => Boolean(n.dragging)))
            ) {
              return null;
            }
            if (!past.nodes || !past.edges || !curr.nodes || !curr.edges) return null;
            return rememberGraphEdit({ nodes: past.nodes, edges: past.edges }, { nodes: curr.nodes, edges: curr.edges });
          },
          // Record pre-drag S0 on Drag Frame 1; skip intermediate + drop frames where `past` has `dragging: true`
          equality: (past, curr) =>
            (past.nodes === curr.nodes && past.edges === curr.edges) ||
            past.nodes.some((n) => Boolean(n.dragging)),
        },
      ),
    ),
  ),
);

function resetCanvasStateOnly(): void {
  abortAllWavesForCanvas('');
  useAudioPlaybackStore.getState().stop();
  resetEditBaselines();
  nodePatchQueue.clear();
  clearDeleteHistory();
  nodeVersionSwitchSeq.clear();
  inFlightNodeVersionLoads.clear();
  deletingThreadIds.clear();
  folderMemQueue.clear();
  canvasSettingsQueue.clear();
  folderCharCardQueue.clear();
  canvasCharCardQueue.clear();
  clearRecord(folderMemSeq);
  clearRecord(folderMemInFlight);
  clearRecord(folderMemBaseline);
  clearRecord(folderMemBaselineSeq);
  clearRecord(folderLoadSeq);
  folderCacheLruOrder.length = 0;
  clearRecord(canvasSettingsSeq);
  clearRecord(canvasSettingsInFlight);
  clearRecord(canvasSettingsBaseline);
  clearRecord(canvasSettingsBaselineSeq);
  canvasCacheLruOrder.length = 0;
  folderMemStateLruOrder.length = 0;
  clearRecord(folderCharCardSeq);
  clearRecord(folderCharCardInFlight);
  clearRecord(folderCharCardBaseline);
  clearRecord(folderCharCardBaselineSeq);
  clearRecord(canvasCharCardSeq);
  clearRecord(canvasCharCardInFlight);
  clearRecord(canvasCharCardBaseline);
  clearRecord(canvasCharCardBaselineSeq);
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      state.activeSpaceType = 'personal';
      state.activeFolderId = null;
      state.activeFolderName = null;
      state.folderMemoriesById = {};
      state.activeFolderMemories = [];
      state.folderCharacterCards = [];
      state.canvasCharacterCards = [];
      state.canvases = [];
      state.activeCanvasId = '';
      state.canEditActiveCanvas = true;
      state.activeCanvasAccessRole = 'owner';
      state.activeCanvasOwnerId = null;
      state.activeCanvasOwnerName = '';
      state.activeCanvasPendingRequestId = null;
      state.activeFolderCanEdit = true;
      state.activeFolderAccessRole = 'owner';
      state.activeFolderPendingRequestId = null;
      state.activeThreadId = '';
      state.threads = [];
      state.canvasSettings = { memories: [], comments: [] };
      state.receptionOpen = false;
      state.nodes = [];
      state.edges = [];
      state.clipboardNodes = [];
      state.clipboardEdges = [];
      state.clipboardPasteCount = 0;
      state.clipboardInternalPriority = false;
    });
  });
  useCanvasStore.temporal.getState().clear();
}

function syncActiveFolderFromWorkspace(folderDetail: FolderItem): void {
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      state.activeFolderId = folderDetail.id;
      state.activeFolderName = folderDetail.name;
      state.activeFolderCanEdit = folderDetail.can_edit !== false;
      state.activeFolderAccessRole =
        folderDetail.access_role ?? (folderDetail.can_edit === false ? 'viewer' : 'owner');
      state.activeFolderPendingRequestId = folderDetail.pending_request_id ?? null;
    });
  });
}

function syncCanvasSharedPublic(canvasId: string, sharedPublic = true): void {
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      const target = state.canvases.find((c) => c.id === canvasId);
      if (target) {
        target.settings = { ...target.settings, shared_public: sharedPublic };
      }
      if (state.activeCanvasId === canvasId) {
        state.canvasSettings = { ...state.canvasSettings, shared_public: sharedPublic };
      }
    });
  });
}

function syncRenamedFolderCanvasOnly(folderId: string, newName: string): void {
  const clean = newName.trim();
  if (!folderId || !clean) return;
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      if (state.activeFolderId === folderId) {
        state.activeFolderName = clean;
      }
    });
  });
}

function cleanupDeletedFolderCanvasOnly(folderId: string): void {
  if (!folderId) return;
  folderMemSeq[folderId] = (folderMemSeq[folderId] ?? 0) + 1;
  folderLoadSeq[folderId] = (folderLoadSeq[folderId] ?? 0) + 1;
  delete folderMemInFlight[folderId];
  delete folderMemBaseline[folderId];
  delete folderMemBaselineSeq[folderId];
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      delete state.folderMemoriesById[folderId];
      if (state.activeFolderId === folderId) {
        state.activeFolderId = null;
        state.activeFolderName = null;
        state.activeFolderCanEdit = true;
        state.activeFolderAccessRole = 'owner';
        state.activeFolderPendingRequestId = null;
      }
      state.activeFolderMemories = state.activeFolderId
        ? (state.folderMemoriesById[state.activeFolderId] ?? [])
        : [];
    });
  });
}

function syncActiveFolderMemoriesView(): void {
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      state.activeFolderMemories = state.activeFolderId
        ? (state.folderMemoriesById[state.activeFolderId] ?? [])
        : [];
    });
  });
}

// Mirror canonical navigation fields from `useNavigationStore` into `useCanvasStore`
// so existing canvas components reading them via `useCanvasStore` stay 100% reactive.
runDevSingletonOnce('useCanvasStore:subscriptions', () => {
  useNavigationStore.subscribe((nav, prev) => {
    if (prev.currentView === 'canvas' && nav.currentView !== 'canvas') {
      useAudioPlaybackStore.getState().stop();
      abortAllWavesForCanvas(useCanvasStore.getState().activeCanvasId);
    }
    if (
      nav.currentView === prev.currentView &&
      nav.sharedCanvasId === prev.sharedCanvasId &&
      nav.workspaceSpace === prev.workspaceSpace &&
      nav.workspaceFolder === prev.workspaceFolder &&
      nav.openingCanvasId === prev.openingCanvasId
    ) {
      return;
    }
    runWithoutTemporalHistory(() => {
      useCanvasStore.setState((state) => {
        state.currentView = nav.currentView;
        state.sharedCanvasId = nav.sharedCanvasId;
        state.workspaceSpace = nav.workspaceSpace;
        state.workspaceFolder = nav.workspaceFolder;
        state.openingCanvasId = nav.openingCanvasId;
      });
    });
  });

  // Mirror `activeCanvasId` back to `useNavigationStore` (including SharedCanvasView's direct setState)
  // and stop background audio whenever the active audio node is removed, hidden, or its URL changes.
  useCanvasStore.subscribe((state, prev) => {
    if (state.activeCanvasId !== prev.activeCanvasId) {
      const nav = useNavigationStore.getState();
      if (nav.activeCanvasId !== state.activeCanvasId) {
        nav.setActiveCanvasId(state.activeCanvasId);
      }
    }
    if (state.nodes !== prev.nodes) {
      const audio = useAudioPlaybackStore.getState();
      if (audio.activeNodeId) {
        const activeNode = state.nodes.find((n) => n.id === audio.activeNodeId);
        const nextUrl =
          activeNode &&
          activeNode.type === 'mediaNode' &&
          activeNode.data.modality === 'audio' &&
          !activeNode.hidden
            ? activeNode.data.output?.url || ''
            : '';
        if (!activeNode || !nextUrl || nextUrl !== audio.activeUrl) {
          audio.stopIfNode(audio.activeNodeId);
        }
      }
    }
  });
});

// Register synchronous canvas-store accessor so entry-chunk stores/modals can read/update
// loaded canvas state without statically importing `useCanvasStore`.
registerCanvasStoreAccessor(() => {
  const s = useCanvasStore.getState();
  return {
    activeCanvasId: s.activeCanvasId,
    activeSpaceType: s.activeSpaceType,
    activeFolderId: s.activeFolderId,
    activeThreadId: s.activeThreadId,
    threads: s.threads,
    nodes: s.nodes,
    canvases: s.canvases,
    receptionOpen: s.receptionOpen,
    canvasSettings: s.canvasSettings,
    setActiveCanvasPermissions: s.setActiveCanvasPermissions,
    setServerProductionBible: s.setServerProductionBible,
    applyCanvasDeepLinkParams: s.applyCanvasDeepLinkParams,
    resetCanvasStateOnly,
    syncActiveFolderFromWorkspace,
    syncCanvasSharedPublic,
    syncRenamedFolderCanvasOnly,
    cleanupDeletedFolderCanvasOnly,
    loadFolderMemories: s.loadFolderMemories,
    syncActiveFolderMemoriesView,
    openCanvasInWorkspace: s.openCanvasInWorkspace,
    createAndOpenCanvas: s.createAndOpenCanvas,
  };
});
