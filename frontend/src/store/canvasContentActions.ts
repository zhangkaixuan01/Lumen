import {
  fetchCanvasCharacterCards,
  fetchCanvasDetail,
  fetchFolderCharacterCards,
  fetchFolderDetailApi,
  updateCanvasApi,
  updateCanvasCharacterCards,
  updateFolderCharacterCards,
  updateFolderSettingsApi,
} from '@/lib/api';
import { getSessionGeneration, useNavigationStore } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { CanvasSettingsData, CharacterCardItem } from '@/types/canvas';
import {
  dispatchFolderMemoriesUpdated,
  folderMemSeq,
  folderMemInFlight,
  folderMemBaseline,
  folderMemBaselineSeq,
  folderLoadSeq,
  folderMemQueue,
  canvasSettingsSeq,
  canvasSettingsInFlight,
  canvasSettingsBaseline,
  canvasSettingsBaselineSeq,
  canvasSettingsQueue,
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
  touchFolderCacheLru,
  touchCanvasCacheLru,
  setBoundedFolderMemories,
  normalizeCanvasSettings,
  bumpCanvasSettingsSeq,
} from './canvasSession';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';
import { computeUnresolvedCommentCounts } from './canvasDerived';

type Actions = Pick<CanvasStoreState,
  | 'updateCanvasSettings'
  | 'updateCanvasMemories'
  | 'loadFolderMemories'
  | 'updateActiveFolderMemories'
  | 'loadFolderCharacterCards'
  | 'saveFolderCharacterCards'
  | 'loadCanvasCharacterCards'
  | 'saveCanvasCharacterCards'
  | 'setServerCharacterCards'
  | 'setServerComments'
  | 'syncUnresolvedCommentCounts'
  | 'setServerProductionBible'
>;

export function createCanvasContentActions(context: CanvasActionContext): Actions {
  const { set, get, runWithoutTemporalHistory } = context;
  return {
    updateCanvasSettings: async (patchOrUpdater, specs) => {
      if (!get().canEditActiveCanvas) return false;
      const gen = getSessionGeneration();
      const canvasId = get().activeCanvasId;
      if (!canvasId) return false;
      const prevSettings = normalizeCanvasSettings(get().canvasSettings);
      const patch =
        typeof patchOrUpdater === 'function' ? patchOrUpdater(prevSettings) : patchOrUpdater;
      const merged: CanvasSettingsData = normalizeCanvasSettings({ ...prevSettings, ...patch });

      runWithoutTemporalHistory(() => {
        set((state) => {
          state.canvasSettings = merged;
        });
      });

      touchCanvasCacheLru(canvasId);
      const seq = (canvasSettingsSeq[canvasId] ?? 0) + 1;
      canvasSettingsSeq[canvasId] = seq;
      if ((canvasSettingsInFlight[canvasId] ?? 0) === 0) {
        canvasSettingsBaseline[canvasId] = prevSettings;
        canvasSettingsBaselineSeq[canvasId] = 0;
      }
      canvasSettingsInFlight[canvasId] = (canvasSettingsInFlight[canvasId] ?? 0) + 1;

      let succeeded = false;
      const prevTail = canvasSettingsQueue.get(canvasId) ?? Promise.resolve();
      const runTask = async (): Promise<void> => {
        try {
          if (gen !== getSessionGeneration()) return;
          const updated = await updateCanvasApi(canvasId, {
            settings: patch,
            ...(specs ? { specs_guard: { expected: specs.expected, keys: specs.keys } } : {}),
          });
          if (gen !== getSessionGeneration()) return;
          succeeded = true;
          if (updated?.settings) {
            const hasCommentsPatch = Object.prototype.hasOwnProperty.call(patch, 'comments');
            const hasBiblePatch = Object.prototype.hasOwnProperty.call(patch, 'production_bible');
            const normalizedUpdated = normalizeCanvasSettings(updated.settings);
            if (updated.previous_production_bible && normalizedUpdated.production_bible &&
                get().activeCanvasId === canvasId) {
              specs?.onApplied?.(updated.previous_production_bible, normalizedUpdated.production_bible);
            }
            if (seq > (canvasSettingsBaselineSeq[canvasId] ?? 0)) {
              const curBaseline = canvasSettingsBaseline[canvasId];
              canvasSettingsBaseline[canvasId] = curBaseline
                ? {
                    ...normalizedUpdated,
                    ...(hasCommentsPatch ? {} : { comments: curBaseline.comments }),
                    ...(hasBiblePatch ? {} : { production_bible: curBaseline.production_bible }),
                  }
                : normalizedUpdated;
              canvasSettingsBaselineSeq[canvasId] = seq;
            }
            if (canvasSettingsSeq[canvasId] !== seq) return;
            runWithoutTemporalHistory(() => {
              set((state) => {
                if (state.activeCanvasId === canvasId) {
                  state.canvasSettings = {
                    ...normalizedUpdated,
                    ...(hasCommentsPatch ? {} : { comments: state.canvasSettings.comments }),
                    ...(hasBiblePatch
                      ? {}
                      : { production_bible: state.canvasSettings.production_bible }),
                  };
                }
              });
            });
          }
        } catch (err) {
          if (gen !== getSessionGeneration()) return;
          if (canvasSettingsSeq[canvasId] === seq) {
            const fallback = normalizeCanvasSettings(
              canvasSettingsBaseline[canvasId] ?? prevSettings,
            );
            runWithoutTemporalHistory(() => {
              set((state) => {
                if (state.activeCanvasId === canvasId) {
                  state.canvasSettings = fallback;
                }
              });
            });
          }
          useRuntimeStore
            .getState()
            .showToast(err instanceof Error ? err.message : '保存画布设置失败', 'warning');
        } finally {
          if (gen === getSessionGeneration()) {
            canvasSettingsInFlight[canvasId] = Math.max(
              0,
              (canvasSettingsInFlight[canvasId] ?? 1) - 1,
            );
          }
        }
      };

      const nextTail = prevTail.catch(() => undefined).then(runTask);
      canvasSettingsQueue.set(canvasId, nextTail);
      nextTail.finally(() => {
        if (canvasSettingsQueue.get(canvasId) === nextTail) {
          canvasSettingsQueue.delete(canvasId);
        }
      });
      await nextTail;
      return succeeded;
    },

    updateCanvasMemories: async (nextOrUpdater, targetCanvasId) => {
      const gen = getSessionGeneration();
      const activeId = get().activeCanvasId;
      const canvasId = targetCanvasId ?? activeId;
      if (!canvasId) return;

      if (canvasId !== activeId) {
        touchCanvasCacheLru(canvasId);
        const seq = (canvasSettingsSeq[canvasId] ?? 0) + 1;
        canvasSettingsSeq[canvasId] = seq;
        canvasSettingsInFlight[canvasId] = (canvasSettingsInFlight[canvasId] ?? 0) + 1;
        const prevTail = canvasSettingsQueue.get(canvasId) ?? Promise.resolve();
        const runTask = async (): Promise<void> => {
          try {
            if (gen !== getSessionGeneration()) return;
            const detail = await fetchCanvasDetail(canvasId);
            if (gen !== getSessionGeneration()) return;
            if (detail.can_edit === false) return;
            const prevMems = detail.settings?.memories ?? [];
            const nextMems =
              typeof nextOrUpdater === 'function' ? nextOrUpdater(prevMems) : nextOrUpdater;
            const updated = await updateCanvasApi(canvasId, {
              settings: { memories: nextMems },
            });
            if (gen !== getSessionGeneration()) return;
            if (updated?.settings && seq > (canvasSettingsBaselineSeq[canvasId] ?? 0)) {
              canvasSettingsBaseline[canvasId] = normalizeCanvasSettings(updated.settings);
              canvasSettingsBaselineSeq[canvasId] = seq;
            }
          } catch (err) {
            if (gen !== getSessionGeneration()) return;
            useRuntimeStore
              .getState()
              .showToast(err instanceof Error ? err.message : '保存画布记忆失败', 'warning');
          } finally {
            if (gen === getSessionGeneration()) {
              canvasSettingsInFlight[canvasId] = Math.max(
                0,
                (canvasSettingsInFlight[canvasId] ?? 1) - 1,
              );
            }
          }
        };
        const nextTail = prevTail.catch(() => undefined).then(runTask);
        canvasSettingsQueue.set(canvasId, nextTail);
        nextTail.finally(() => {
          if (canvasSettingsQueue.get(canvasId) === nextTail) {
            canvasSettingsQueue.delete(canvasId);
          }
        });
        await nextTail;
        return;
      }

      if (!get().canEditActiveCanvas) return;
      await get().updateCanvasSettings((prev) => ({
        memories:
          typeof nextOrUpdater === 'function'
            ? nextOrUpdater(prev.memories ?? [])
            : nextOrUpdater,
      }));
    },

    loadFolderMemories: async (folderId, read) => {
      if (!folderId) return [];
      const gen = getSessionGeneration();
      const mutSeqAtStart = folderMemSeq[folderId] ?? 0;
      touchFolderCacheLru(folderId);
      const loadSeq = (folderLoadSeq[folderId] ?? 0) + 1;
      folderLoadSeq[folderId] = loadSeq;
      const detail = await (read ?? fetchFolderDetailApi(folderId));
      if (gen !== getSessionGeneration()) return [];
      const mems = Array.isArray(detail.settings?.memories) ? detail.settings.memories : [];
      if (folderLoadSeq[folderId] !== loadSeq) {
        return get().folderMemoriesById[folderId] ?? mems;
      }
      const canOverwriteMems = (folderMemSeq[folderId] ?? 0) === mutSeqAtStart;
      const fCanEdit = detail.can_edit ?? true;
      const navState = useNavigationStore.getState();
      const matchesWorkspaceFolder = navState.workspaceFolder?.id === folderId;
      runWithoutTemporalHistory(() => {
        set((state) => {
          if (canOverwriteMems) {
            setBoundedFolderMemories(
              state.folderMemoriesById,
              folderId,
              mems,
              state.activeFolderId,
            );
            state.activeFolderMemories = state.activeFolderId
              ? (state.folderMemoriesById[state.activeFolderId] ?? [])
              : [];
          }
          if (state.activeFolderId === folderId) {
            if (!state.activeFolderName && detail.name) {
              state.activeFolderName = detail.name;
            }
            state.activeFolderCanEdit = fCanEdit;
            state.activeFolderAccessRole =
              detail.access_role ?? (fCanEdit ? 'owner' : 'viewer');
            state.activeFolderPendingRequestId =
              detail.can_edit === false ? (detail.pending_request_id ?? null) : null;
          }
        });
      });
      if (matchesWorkspaceFolder) {
        navState.setWorkspaceFolderCanEdit(fCanEdit);
        if (detail.name) {
          navState.syncRenamedWorkspaceFolder(folderId, detail.name);
        }
      }
      const finalMems = get().folderMemoriesById[folderId] ?? mems;
      dispatchFolderMemoriesUpdated(folderId, finalMems);
      return finalMems;
    },

    updateActiveFolderMemories: async (folderId, nextOrUpdater) => {
      if (!folderId) return;
      const navSnap = useNavigationStore.getState();
      if (
        (folderId === get().activeFolderId && !get().activeFolderCanEdit) ||
        (folderId === navSnap.workspaceFolder?.id && !navSnap.workspaceFolderCanEdit)
      ) {
        return;
      }
      const gen = getSessionGeneration();
      const prevMems = get().folderMemoriesById[folderId] ?? [];
      const nextMems =
        typeof nextOrUpdater === 'function' ? nextOrUpdater(prevMems) : nextOrUpdater;

      touchFolderCacheLru(folderId);
      const seq = (folderMemSeq[folderId] ?? 0) + 1;
      folderMemSeq[folderId] = seq;
      if ((folderMemInFlight[folderId] ?? 0) === 0) {
        folderMemBaseline[folderId] = prevMems;
        folderMemBaselineSeq[folderId] = 0;
      }
      folderMemInFlight[folderId] = (folderMemInFlight[folderId] ?? 0) + 1;

      runWithoutTemporalHistory(() => {
        set((state) => {
          setBoundedFolderMemories(
            state.folderMemoriesById,
            folderId,
            nextMems,
            state.activeFolderId,
          );
          state.activeFolderMemories = state.activeFolderId
            ? (state.folderMemoriesById[state.activeFolderId] ?? [])
            : [];
        });
      });
      dispatchFolderMemoriesUpdated(folderId, nextMems);

      const prevTail = folderMemQueue.get(folderId) ?? Promise.resolve();
      const runTask = async (): Promise<void> => {
        try {
          if (gen !== getSessionGeneration()) return;
          const updated = await updateFolderSettingsApi(folderId, { memories: nextMems });
          if (gen !== getSessionGeneration()) return;
          const serverMems = Array.isArray(updated.settings?.memories)
            ? updated.settings.memories
            : nextMems;
          if (seq > (folderMemBaselineSeq[folderId] ?? 0)) {
            folderMemBaseline[folderId] = serverMems;
            folderMemBaselineSeq[folderId] = seq;
          }
          if (folderMemSeq[folderId] !== seq) return;
          runWithoutTemporalHistory(() => {
            set((state) => {
              setBoundedFolderMemories(
                state.folderMemoriesById,
                folderId,
                serverMems,
                state.activeFolderId,
              );
              state.activeFolderMemories = state.activeFolderId
                ? (state.folderMemoriesById[state.activeFolderId] ?? [])
                : [];
            });
          });
          dispatchFolderMemoriesUpdated(folderId, serverMems);
        } catch (err) {
          if (gen !== getSessionGeneration()) return;
          if (folderMemSeq[folderId] === seq) {
            const fallback = folderMemBaseline[folderId] ?? prevMems;
            runWithoutTemporalHistory(() => {
              set((state) => {
                setBoundedFolderMemories(
                  state.folderMemoriesById,
                  folderId,
                  fallback,
                  state.activeFolderId,
                );
                state.activeFolderMemories = state.activeFolderId
                  ? (state.folderMemoriesById[state.activeFolderId] ?? [])
                  : [];
              });
            });
            dispatchFolderMemoriesUpdated(folderId, fallback);
          }
          useRuntimeStore
            .getState()
            .showToast(err instanceof Error ? err.message : '保存项目记忆失败', 'warning');
        } finally {
          if (gen === getSessionGeneration()) {
            folderMemInFlight[folderId] = Math.max(
              0,
              (folderMemInFlight[folderId] ?? 1) - 1,
            );
          }
        }
      };

      const nextTail = prevTail.catch(() => undefined).then(runTask);
      folderMemQueue.set(folderId, nextTail);
      nextTail.finally(() => {
        if (folderMemQueue.get(folderId) === nextTail) {
          folderMemQueue.delete(folderId);
        }
      });
      await nextTail;
    },

    loadFolderCharacterCards: async (folderId) => {
      if (!folderId) return [];
      const gen = getSessionGeneration();
      const hadInFlightAtStart = (folderCharCardInFlight[folderId] ?? 0) > 0;
      const mutSeqAtStart = folderCharCardSeq[folderId] ?? 0;
      const res = await fetchFolderCharacterCards(folderId);
      if (gen !== getSessionGeneration()) {
        return get().folderCharacterCards;
      }
      const items = Array.isArray(res.items) ? res.items : [];
      const canOverwriteCards =
        !hadInFlightAtStart &&
        (folderCharCardInFlight[folderId] ?? 0) === 0 &&
        (folderCharCardSeq[folderId] ?? 0) === mutSeqAtStart;
      if (canOverwriteCards) {
        touchFolderCacheLru(folderId);
        folderCharCardBaseline[folderId] = items;
        folderCharCardBaselineSeq[folderId] = mutSeqAtStart;
      }
      runWithoutTemporalHistory(() => {
        set((state) => {
          if (state.activeFolderId === folderId) {
            if (canOverwriteCards) {
              state.folderCharacterCards = items;
            }
            if (typeof res.can_edit === 'boolean') {
              state.activeFolderCanEdit = res.can_edit;
            }
            if (res.folder_name && !state.activeFolderName) {
              state.activeFolderName = res.folder_name;
            }
          }
        });
      });
      return canOverwriteCards ? items : get().folderCharacterCards;
    },

    saveFolderCharacterCards: async (folderId, items) => {
      if (!folderId) return [];
      const gen = getSessionGeneration();
      touchFolderCacheLru(folderId);
      const seq = (folderCharCardSeq[folderId] ?? 0) + 1;
      folderCharCardSeq[folderId] = seq;
      const prev = get().folderCharacterCards;
      if ((folderCharCardInFlight[folderId] ?? 0) === 0) {
        folderCharCardBaseline[folderId] = prev;
        folderCharCardBaselineSeq[folderId] = 0;
      }
      folderCharCardInFlight[folderId] = (folderCharCardInFlight[folderId] ?? 0) + 1;

      runWithoutTemporalHistory(() => {
        set((state) => {
          if (state.activeFolderId === folderId) {
            state.folderCharacterCards = items;
          }
        });
      });

      const prevTail = folderCharCardQueue.get(folderId) ?? Promise.resolve();
      let resultItems: CharacterCardItem[] = items;
      let capturedErr: unknown = null;
      let failed = false;

      const runTask = async (): Promise<void> => {
        try {
          if (gen !== getSessionGeneration()) return;
          const res = await updateFolderCharacterCards(folderId, items);
          const nextItems = Array.isArray(res.items) ? res.items : items;
          resultItems = nextItems;
          if (gen !== getSessionGeneration()) return;
          if (seq > (folderCharCardBaselineSeq[folderId] ?? 0)) {
            folderCharCardBaseline[folderId] = nextItems;
            folderCharCardBaselineSeq[folderId] = seq;
          }
          if (folderCharCardSeq[folderId] !== seq) return;
          runWithoutTemporalHistory(() => {
            set((state) => {
              if (state.activeFolderId === folderId) {
                state.folderCharacterCards = nextItems;
              }
            });
          });
        } catch (err) {
          failed = true;
          capturedErr = err;
          if (gen === getSessionGeneration() && folderCharCardSeq[folderId] === seq) {
            const fallback = folderCharCardBaseline[folderId] ?? prev;
            runWithoutTemporalHistory(() => {
              set((state) => {
                if (state.activeFolderId === folderId) {
                  state.folderCharacterCards = fallback;
                }
              });
            });
          }
        } finally {
          if (gen === getSessionGeneration()) {
            folderCharCardInFlight[folderId] = Math.max(
              0,
              (folderCharCardInFlight[folderId] ?? 1) - 1,
            );
          }
        }
      };

      const nextTail = prevTail.catch(() => undefined).then(runTask);
      folderCharCardQueue.set(folderId, nextTail);
      nextTail.finally(() => {
        if (folderCharCardQueue.get(folderId) === nextTail) {
          folderCharCardQueue.delete(folderId);
        }
      });
      await nextTail;
      if (failed) {
        throw capturedErr;
      }
      return resultItems;
    },

    loadCanvasCharacterCards: async (canvasId) => {
      const targetId = canvasId || get().activeCanvasId;
      if (!targetId) return [];
      const gen = getSessionGeneration();
      const hadInFlightAtStart = (canvasCharCardInFlight[targetId] ?? 0) > 0;
      const mutSeqAtStart = canvasCharCardSeq[targetId] ?? 0;
      const res = await fetchCanvasCharacterCards(targetId);
      if (
        gen !== getSessionGeneration() ||
        hadInFlightAtStart ||
        (canvasCharCardInFlight[targetId] ?? 0) > 0 ||
        (canvasCharCardSeq[targetId] ?? 0) !== mutSeqAtStart
      ) {
        return get().canvasCharacterCards;
      }
      const items = Array.isArray(res.items) ? res.items : [];
      touchCanvasCacheLru(targetId);
      canvasCharCardBaseline[targetId] = items;
      canvasCharCardBaselineSeq[targetId] = mutSeqAtStart;
      runWithoutTemporalHistory(() => {
        set((state) => {
          if (state.activeCanvasId === targetId) {
            state.canvasCharacterCards = items;
          }
        });
      });
      return items;
    },

    saveCanvasCharacterCards: async (items, canvasId) => {
      const targetId = canvasId || get().activeCanvasId;
      if (!targetId) return [];
      const gen = getSessionGeneration();
      touchCanvasCacheLru(targetId);
      const seq = (canvasCharCardSeq[targetId] ?? 0) + 1;
      canvasCharCardSeq[targetId] = seq;
      const prev = get().canvasCharacterCards;
      if ((canvasCharCardInFlight[targetId] ?? 0) === 0) {
        canvasCharCardBaseline[targetId] = prev;
        canvasCharCardBaselineSeq[targetId] = 0;
      }
      canvasCharCardInFlight[targetId] = (canvasCharCardInFlight[targetId] ?? 0) + 1;

      runWithoutTemporalHistory(() => {
        set((state) => {
          if (state.activeCanvasId === targetId) {
            state.canvasCharacterCards = items;
          }
        });
      });

      const prevTail = canvasCharCardQueue.get(targetId) ?? Promise.resolve();
      let resultItems: CharacterCardItem[] = items;
      let capturedErr: unknown = null;
      let failed = false;

      const runTask = async (): Promise<void> => {
        try {
          if (gen !== getSessionGeneration()) return;
          const res = await updateCanvasCharacterCards(targetId, items);
          const nextItems = Array.isArray(res.items) ? res.items : items;
          resultItems = nextItems;
          if (gen !== getSessionGeneration()) return;
          if (seq > (canvasCharCardBaselineSeq[targetId] ?? 0)) {
            canvasCharCardBaseline[targetId] = nextItems;
            canvasCharCardBaselineSeq[targetId] = seq;
          }
          if (canvasCharCardSeq[targetId] !== seq) return;
          runWithoutTemporalHistory(() => {
            set((state) => {
              if (state.activeCanvasId === targetId) {
                state.canvasCharacterCards = nextItems;
              }
            });
          });
        } catch (err) {
          failed = true;
          capturedErr = err;
          if (gen === getSessionGeneration() && canvasCharCardSeq[targetId] === seq) {
            const fallback = canvasCharCardBaseline[targetId] ?? prev;
            runWithoutTemporalHistory(() => {
              set((state) => {
                if (state.activeCanvasId === targetId) {
                  state.canvasCharacterCards = fallback;
                }
              });
            });
          }
        } finally {
          if (gen === getSessionGeneration()) {
            canvasCharCardInFlight[targetId] = Math.max(
              0,
              (canvasCharCardInFlight[targetId] ?? 1) - 1,
            );
          }
        }
      };

      const nextTail = prevTail.catch(() => undefined).then(runTask);
      canvasCharCardQueue.set(targetId, nextTail);
      nextTail.finally(() => {
        if (canvasCharCardQueue.get(targetId) === nextTail) {
          canvasCharCardQueue.delete(targetId);
        }
      });
      await nextTail;
      if (failed) {
        throw capturedErr;
      }
      return resultItems;
    },

    setServerCharacterCards: (items, scope = 'canvas', opts) => {
      if (scope === 'folder') {
        const fid = get().activeFolderId;
        if (fid) {
          if ((folderCharCardInFlight[fid] ?? 0) > 0) {
            if (opts?.fromReconcile) return;
            folderCharCardBaseline[fid] = items;
            return;
          }
          touchFolderCacheLru(fid);
          const seq = (folderCharCardSeq[fid] ?? 0) + 1;
          folderCharCardSeq[fid] = seq;
          folderCharCardBaseline[fid] = items;
          folderCharCardBaselineSeq[fid] = seq;
        }
      } else {
        const cid = get().activeCanvasId;
        if (cid) {
          if ((canvasCharCardInFlight[cid] ?? 0) > 0) {
            if (opts?.fromReconcile) return;
            canvasCharCardBaseline[cid] = items;
            return;
          }
          touchCanvasCacheLru(cid);
          const seq = (canvasCharCardSeq[cid] ?? 0) + 1;
          canvasCharCardSeq[cid] = seq;
          canvasCharCardBaseline[cid] = items;
          canvasCharCardBaselineSeq[cid] = seq;
        }
      }
      runWithoutTemporalHistory(() => {
        set((state) => {
          if (scope === 'folder') {
            state.folderCharacterCards = items;
          } else {
            state.canvasCharacterCards = items;
          }
        });
      });
    },

    setServerComments: (items) => {
      const cid = get().activeCanvasId;
      if (cid) {
        if ((canvasSettingsInFlight[cid] ?? 0) > 0) {
          if (canvasSettingsBaseline[cid]) {
            canvasSettingsBaseline[cid] = {
              ...canvasSettingsBaseline[cid],
              comments: items,
            };
          }
        } else {
          const nextSettings: CanvasSettingsData = {
            ...get().canvasSettings,
            comments: items,
          };
          bumpCanvasSettingsSeq(cid, nextSettings);
        }
      }
      runWithoutTemporalHistory(() => {
        set((state) => {
          state.canvasSettings = {
            ...state.canvasSettings,
            comments: items,
          };
        });
      });
    },

    syncUnresolvedCommentCounts: () => {
      runWithoutTemporalHistory(() => {
        set((state) => {
          const next = computeUnresolvedCommentCounts(
            state.canvasSettings.comments,
            state.unresolvedCommentCountByNodeId,
          );
          if (next !== state.unresolvedCommentCountByNodeId) {
            state.unresolvedCommentCountByNodeId = next;
          }
        });
      });
    },

    setServerProductionBible: (bible) => {
      const cid = get().activeCanvasId;
      const resolved = bible ?? undefined;
      if (cid) {
        if ((canvasSettingsInFlight[cid] ?? 0) > 0) {
          if (canvasSettingsBaseline[cid]) {
            canvasSettingsBaseline[cid] = {
              ...canvasSettingsBaseline[cid],
              production_bible: resolved,
            };
          }
        } else {
          const nextSettings: CanvasSettingsData = {
            ...get().canvasSettings,
            production_bible: resolved,
          };
          bumpCanvasSettingsSeq(cid, nextSettings);
        }
      }
      runWithoutTemporalHistory(() => {
        set((state) => {
          state.canvasSettings = {
            ...state.canvasSettings,
            production_bible: resolved,
          };
        });
      });
    },
  };
}
