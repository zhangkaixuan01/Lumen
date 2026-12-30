import { activeTarget } from '@/lib/timelineTarget';
import { composerKey, restoreComposer } from './composerDrafts';
import { dropDraft } from './tabDrafts';
import { OFFICIAL_FORMAT_STYLE_IDS, registerKnownStyleMeta } from './styleReferences';
import { type SelectedStyleRef } from '@/types/canvas';
import { type RuntimeStoreState, type RuntimeActionContext } from './runtimeState';
import { clearCursorFadeTimer } from './runtimeSession';

type Actions = Pick<RuntimeStoreState,
  | 'syncComposerActiveThread'
  | 'clearComposerDraftForThread'
  | 'setComposerDraft'
  | 'addComposerRefNodes'
  | 'setComposerRefNodes'
  | 'removeComposerRefNode'
  | 'clearComposerRefNodes'
  | 'addComposerMentionLinkedNode'
  | 'setComposerMentionLinkedNodes'
  | 'removeComposerMentionLinkedNode'
  | 'clearComposerMentionLinkedNodes'
  | 'attachComposerStyleRef'
  | 'setComposerStyleRefs'
  | 'removeComposerStyleRef'
  | 'clearComposerStyleRefs'
  | 'excludeSelectedNodeId'
  | 'includeSelectedNodeId'
  | 'clearExcludedSelectedIds'
  | 'pruneExcludedSelectedIds'
  | 'startRefPickSession'
  | 'toggleRefPickSource'
  | 'cancelRefPickSession'
  | 'setWireDragSession'
  | 'triggerComposerExpand'
  | 'triggerAddMenu'
  | 'triggerCanvasUpload'
>;

export function createRuntimeComposerActions(context: RuntimeActionContext): Actions {
  const { set, get } = context;
  return {
    syncComposerActiveThread: (nextThreadId) => {
      const cleanNext = (nextThreadId || '').trim();
      if (!cleanNext) return;
      const curActive = get().activeComposerThreadId;
      if (curActive === cleanNext) return;
      const inMemory = get().composerDraftByThread[cleanNext];
      const saved = restoreComposer(cleanNext, inMemory);
      if (saved && (!inMemory || saved.missing)) {
        get().showToast(saved.missing ? '已恢复此标签页的草稿，部分引用已失效，请重新核对' :
          '已恢复此标签页的草稿，附件需重新选择', saved.missing ? 'warning' : 'info');
      }
      if (!curActive) {
        const existing = get();
        set({ activeComposerThreadId: cleanNext,
          ...(saved && !existing.composerDraft && !existing.composerRefNodeIds.length &&
            !existing.composerMentionLinkedNodeIds.length && !existing.composerStyleRefs.length ? {
            timelineTarget: saved.timelineTarget,
            composerDraft: saved.draft, composerRefNodeIds: saved.refNodeIds,
            composerMentionLinkedNodeIds: saved.mentionLinkedNodeIds, composerStyleRefs: saved.styleRefs, literalCharacterIds: saved.literalCharacterIds,
          } : {}) });
        return;
      }
      clearCursorFadeTimer();
      set((state) => {
        const prevTid = state.activeComposerThreadId;
        if (!prevTid) {
          return { activeComposerThreadId: cleanNext };
        }
        if (prevTid === cleanNext) {
          return state;
        }
        const nextMap = { ...state.composerDraftByThread };
        const hasPrevContent =
          state.composerDraft.length > 0 ||
          state.composerRefNodeIds.length > 0 ||
          state.composerMentionLinkedNodeIds.length > 0 ||
          state.composerStyleRefs.length > 0;
        if (hasPrevContent) {
          nextMap[prevTid] = {
            timelineTarget: state.timelineTarget,
            draft: state.composerDraft,
            refNodeIds: state.composerRefNodeIds,
            mentionLinkedNodeIds: state.composerMentionLinkedNodeIds,
            styleRefs: state.composerStyleRefs, literalCharacterIds: state.literalCharacterIds,
          };
        } else {
          delete nextMap[prevTid];
        }
        const restored = saved;
        return {
          activeComposerThreadId: cleanNext,
          composerDraftByThread: nextMap,
          timelineTarget: restored?.timelineTarget,
          composerDraft: restored?.draft ?? '',
          composerRefNodeIds: restored?.refNodeIds ?? [],
          composerMentionLinkedNodeIds: restored?.mentionLinkedNodeIds ?? [],
          composerStyleRefs: restored?.styleRefs ?? [], literalCharacterIds: restored?.literalCharacterIds ?? [],
          agentCursor: null,
        };
      });
    },

    clearComposerDraftForThread: (threadId) => {
      const cleanTid = (threadId || '').trim();
      if (!cleanTid) return;
      dropDraft(composerKey(cleanTid));
      set((state) => {
        const nextMap = { ...state.composerDraftByThread };
        delete nextMap[cleanTid];
        if (state.activeComposerThreadId === cleanTid) {
          return {
            composerDraftByThread: nextMap,
            timelineTarget: undefined,
            composerDraft: '',
            composerRefNodeIds: [],
            composerMentionLinkedNodeIds: [],
            composerStyleRefs: [], literalCharacterIds: [],
          };
        }
        return { composerDraftByThread: nextMap };
      });
    },

    setComposerDraft: (composerDraft) => set(composerDraft ? { composerDraft } : { composerDraft, literalCharacterIds: [] }),
    addComposerRefNodes: (nodeIds) =>
      set((s) => {
        const addedSet = new Set(nodeIds);
        return {
          composerRefNodeIds: Array.from(new Set([...s.composerRefNodeIds, ...nodeIds])),
          excludedSelectedIds: s.excludedSelectedIds.filter((id) => !addedSet.has(id)),
          composerExpandTick: s.composerExpandTick + 1,
        };
      }),
    setComposerRefNodes: (nodeIds) =>
      set((s) => {
        const nextRefs = Array.from(new Set(nodeIds));
        const refSet = new Set(nextRefs);
        return {
          timelineTarget: activeTarget(s.timelineTarget, nextRefs),
          composerRefNodeIds: nextRefs,
          composerMentionLinkedNodeIds: s.composerMentionLinkedNodeIds.filter((id) =>
            refSet.has(id),
          ),
          excludedSelectedIds: s.excludedSelectedIds.filter((id) => !refSet.has(id)),
        };
      }),
    removeComposerRefNode: (nodeId) =>
      set((s) => ({
        timelineTarget: s.timelineTarget?.nodeId === nodeId ? undefined : s.timelineTarget,
        composerRefNodeIds: s.composerRefNodeIds.filter((id) => id !== nodeId),
        composerMentionLinkedNodeIds: s.composerMentionLinkedNodeIds.filter((id) => id !== nodeId),
      })),
    clearComposerRefNodes: () =>
      set({ timelineTarget: undefined, composerRefNodeIds: [], composerMentionLinkedNodeIds: [] }),
    addComposerMentionLinkedNode: (nodeId) =>
      set((s) =>
        s.composerMentionLinkedNodeIds.includes(nodeId)
          ? s
          : { composerMentionLinkedNodeIds: [...s.composerMentionLinkedNodeIds, nodeId] },
      ),
    setComposerMentionLinkedNodes: (nodeIds) =>
      set({ composerMentionLinkedNodeIds: Array.from(new Set(nodeIds)) }),
    removeComposerMentionLinkedNode: (nodeId) =>
      set((s) => ({
        composerMentionLinkedNodeIds: s.composerMentionLinkedNodeIds.filter((id) => id !== nodeId),
      })),
    clearComposerMentionLinkedNodes: () => set({ composerMentionLinkedNodeIds: [] }),

    attachComposerStyleRef: (ref) => {
      const cleanId = (ref?.style_id || '').trim();
      const cleanTitle = (ref?.title || '').trim();
      if (!cleanId || !cleanTitle) return 'limit';
      const normalized: SelectedStyleRef = {
        style_id: cleanId,
        title: cleanTitle,
        kind: ref.kind === 'format' || OFFICIAL_FORMAT_STYLE_IDS.has(cleanId) ? 'format' : 'style',
        space_type: ref.space_type,
        default_ratio: ref.default_ratio ?? null,
      };
      registerKnownStyleMeta([normalized]);
      const cur = get().composerStyleRefs;
      const dupIdx = cur.findIndex((item) => item.style_id === cleanId);
      if (dupIdx >= 0) {
        set({
          composerStyleRefs: cur.map((item, idx) => (idx === dupIdx ? normalized : item)),
        });
        return 'duplicate';
      }
      if (cur.length >= 3) {
        return 'limit';
      }
      set({
        composerStyleRefs: [...cur, normalized],
      });
      return 'attached';
    },

    setComposerStyleRefs: (refs) => {
      const deduped: SelectedStyleRef[] = [];
      const seen = new Set<string>();
      for (const r of refs) {
        const sid = (r?.style_id || '').trim();
        const title = (r?.title || '').trim();
        if (!sid || !title || seen.has(sid)) continue;
        seen.add(sid);
        const normalized: SelectedStyleRef = {
          style_id: sid,
          title,
          kind: r.kind === 'format' || OFFICIAL_FORMAT_STYLE_IDS.has(sid) ? 'format' : 'style',
          space_type: r.space_type,
          default_ratio: r.default_ratio ?? null,
        };
        registerKnownStyleMeta([normalized]);
        if (deduped.length < 3) {
          deduped.push(normalized);
        }
      }
      set({ composerStyleRefs: deduped });
    },

    removeComposerStyleRef: (styleId) =>
      set((s) => ({
        composerStyleRefs: s.composerStyleRefs.filter((r) => r.style_id !== styleId),
      })),

    clearComposerStyleRefs: () => set({ composerStyleRefs: [] }),

    excludeSelectedNodeId: (nodeId) =>
      set((s) =>
        s.excludedSelectedIds.includes(nodeId)
          ? s
          : { excludedSelectedIds: [...s.excludedSelectedIds, nodeId] },
      ),
    includeSelectedNodeId: (nodeId) =>
      set((s) =>
        s.excludedSelectedIds.includes(nodeId)
          ? { excludedSelectedIds: s.excludedSelectedIds.filter((id) => id !== nodeId) }
          : s,
      ),
    clearExcludedSelectedIds: () =>
      set((s) => (s.excludedSelectedIds.length > 0 ? { excludedSelectedIds: [] } : s)),
    pruneExcludedSelectedIds: (selectedIds) =>
      set((s) => {
        if (s.excludedSelectedIds.length === 0) return s;
        const selSet = new Set(selectedIds);
        const next = s.excludedSelectedIds.filter((id) => selSet.has(id));
        return next.length !== s.excludedSelectedIds.length ? { excludedSelectedIds: next } : s;
      }),

    startRefPickSession: ({
      targetNodeId,
      targetTitle,
      allowedModalities,
      initialSelectedIds,
      frameSlot,
      frameRatio,
      maxSelect,
      slotLabel,
      onConfirmIds,
    }) =>
      set({
        canvasToolMode: 'select',
        spacePanning: false,
        refPickSession: {
          targetNodeId,
          targetTitle,
          allowedModalities,
          selectedSourceIds: Array.from(new Set(initialSelectedIds)),
          frameSlot,
          frameRatio,
          maxSelect,
          slotLabel,
          onConfirmIds,
        },
      }),

    toggleRefPickSource: (sourceNodeId) =>
      set((s) => {
        if (!s.refPickSession) return s;
        const exists = s.refPickSession.selectedSourceIds.includes(sourceNodeId);
        if (s.refPickSession.maxSelect === 1) {
          return {
            refPickSession: {
              ...s.refPickSession,
              selectedSourceIds: exists ? [] : [sourceNodeId],
            },
          };
        }
        return {
          refPickSession: {
            ...s.refPickSession,
            selectedSourceIds: exists
              ? s.refPickSession.selectedSourceIds.filter((x) => x !== sourceNodeId)
              : [...s.refPickSession.selectedSourceIds, sourceNodeId],
          },
        };
      }),

    cancelRefPickSession: () => set({ refPickSession: null }),
    setWireDragSession: (session) => set({ wireDragSession: session }),

    triggerComposerExpand: () => set((s) => ({ composerExpandTick: s.composerExpandTick + 1 })),
    triggerAddMenu: () => set((s) => ({ addMenuTick: s.addMenuTick + 1 })),
    triggerCanvasUpload: () => set((s) => ({ uploadTriggerTick: s.uploadTriggerTick + 1 })),
  };
}
