import { creationModality } from '@/lib/canvasShortcuts';
import { afterFrameCascade, cascadeFrameChanges, deletionBaseline, deletionQueueIds } from '@/store/canvasDeletion';
import { placeEmptyNode } from '@/lib/viewportGeometry';
import { stripEdgeMetaForApi } from '@/lib/edgeMetadata';
import {
  prepareHistoryStep,
  layoutDependencies,
  rememberLayout,
  confirmVersionSelection,
  changedConfig,
  groupFrameEdits,
  historyOutputBaseline,
  isJsonValueEqual,
} from '@/store/canvasHistory';
import { layoutBaselines } from '@/api/editBaselines';
import { restoreCanvasNodes } from '@/api/canvasElements';
import { useEffect } from 'react';
import { buildUploadedNodeOutput } from '@/api/library';
import {
  batchDeleteCanvasNodesApi,
  batchUpdateCanvasNodesApi,
  createCanvasEdgeApi,
  deleteCanvasEdgeApi,
  updateCanvasEdgeApi,
  updateCanvasNodeApi,
  uploadAssetFile,
} from '@/lib/api';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { abortGroupWave } from '@/lib/groupWaveManager';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import {
  enqueueBatchNodeMutation,
  getCanvasSessionGeneration,
  useCanvasStore,
} from '@/store/useCanvasStore';
import { useRequestEditModalStore } from '@/store/useRequestEditModalStore';
import { type NodeRuntimeInfo, useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenNode, MediaNodeData, NodeModality } from '@/types/canvas';

const temporalGraphSyncChains = getOrCreateDevSingleton(
  'useCanvasHotkeys:temporalGraphSyncChains',
  () => new Map<string, Promise<boolean>>(),
);

function isCanvasModalOpen(runtime: ReturnType<typeof useRuntimeStore.getState>): boolean {
  return (
    runtime.settingsModalOpen ||
    Boolean(useRequestEditModalStore.getState().target) ||
    Boolean(document.querySelector('[aria-modal="true"]')) ||
    runtime.shortcutsModalOpen ||
    runtime.shareModalOpen ||
    runtime.searchModalOpen ||
    runtime.commentsModalOpen ||
    runtime.storyboardOpen ||
    runtime.characterModalOpen ||
    Boolean(runtime.saveTemplateModalNodeIds) ||
    Boolean(runtime.imageStudioNodeId) ||
    Boolean(runtime.videoStudioNodeId) ||
    Boolean(runtime.audioStudioNodeId)
  );
}

type PersistedNodeSnapshot =
  | {
      kind: 'group';
      x: number;
      y: number;
      w: number;
      h: number;
      title: string;
      groupConfigJson: string;
    }
  | {
      kind: 'media';
      x: number;
      y: number;
      w: number | undefined;
      h: number | undefined;
      title: string;
      executionMode: 'manual' | 'agent';
      configJson: string;
      outputJson: string;
      data: MediaNodeData;
    };

function snapshotPersistedNode(n: LumenNode): PersistedNodeSnapshot {
  if (n.type === 'groupNode') {
    return {
      kind: 'group',
      x: n.position.x,
      y: n.position.y,
      w: Number(n.style?.width ?? 0),
      h: Number(n.style?.height ?? 0),
      title: n.data.title || '新建组',
      groupConfigJson: JSON.stringify({
        is_group: true,
        group_color: n.data.color ?? 'slate',
        member_node_ids: n.data.memberNodeIds ?? [],
      }),
    };
  }
  const d = n.data;
  return {
    kind: 'media',
    x: n.position.x,
    y: n.position.y,
    w: d.cardWidth,
    h: d.cardHeight,
    title: d.title,
    executionMode: d.executionMode ?? 'manual',
    configJson: JSON.stringify({
      prompt: d.prompt ?? '',
      model: d.model ?? null,
      params: d.params ?? {},
      pin_color: d.pinColor ?? null,
      pin_colors: d.pinColors ?? [],
      card_color: d.cardColor ?? 'default',
      locked: Boolean(d.locked),
      agent_name: d.agentName,
      agent_color: d.agentColor,
      agent_role: d.agentRole,
      ...(d.timelineSpec && typeof d.timelineSpec === 'object'
        ? { timeline_spec: d.timelineSpec }
        : {}),
    }),
    outputJson: JSON.stringify(d.output ?? null),
    data: d,
  };
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (target.isContentEditable || target.closest('[contenteditable="true"]')) return true;
  return false;
}

export function useCanvasHotkeys(opts: {
  getViewportCenter: () => { x: number; y: number };
  onFocusNode?: (id: string) => void;
}) {
  const { getViewportCenter, onFocusNode } = opts;

  useEffect(() => {
    const handleCaptureKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key !== '?') return;
      const runtime = useRuntimeStore.getState();
      if (
        runtime.shortcutsModalOpen &&
        !runtime.settingsModalOpen &&
        !useRequestEditModalStore.getState().target &&
        !isEditableElement(e.target)
      ) {
        e.preventDefault();
        e.stopPropagation();
        runtime.setShortcutsModalOpen(false);
      }
    };

    let temporaryPan = false;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229) return;
      const runtime = useRuntimeStore.getState();
      const canvas = useCanvasStore.getState();
      const mod = e.metaKey || e.ctrlKey;

      if (document.querySelector('dialog[open]')) return;
      if (runtime.fullscreenNodeId && e.key !== 'Escape' &&
          (mod || e.altKey || e.key.toLowerCase() !== 'e')) return;
      // Allow '?' to toggle ShortcutsModal closed even when [aria-modal="true"] is mounted
      if (
        !mod &&
        !e.altKey &&
        e.key === '?' &&
        runtime.shortcutsModalOpen &&
        !runtime.settingsModalOpen &&
        !useRequestEditModalStore.getState().target &&
        !isEditableElement(e.target)
      ) {
        e.preventDefault();
        runtime.setShortcutsModalOpen(false);
        return;
      }

      // Modals and studio editors own the keyboard while open (prevent accidental canvas actions)
      if (isCanvasModalOpen(runtime)) {
        return;
      }

      // Esc closes modals / tool modes or exits Space-panning
      if (e.key === 'Escape') {
        if (
          e.defaultPrevented ||
          document.querySelector('[data-lumen-memory-popover="true"]') ||
          document.querySelector('[data-notification-bell-open="true"]')
        ) {
          return;
        }
        if (runtime.refPickSession) {
          return;
        }
        if (runtime.spacePanning) {
          runtime.setSpacePanning(false);
        }
        if (runtime.fullscreenNodeId) {
          runtime.openFullscreenNode(null);
          return;
        }
        if (runtime.canvasToolMode === 'annotate') {
          return;
        }
        if (runtime.canvasToolMode !== 'select') {
          runtime.setCanvasToolMode('select');
          return;
        }
      }

      // Ref-pick mode owns all canvas shortcuts (including modifier shortcuts) until exited
      if (runtime.refPickSession) return;

      // Modifier shortcuts work globally on canvas
      if (mod && e.key === '\\') {
        e.preventDefault();
        runtime.setSidebarCollapsed((v) => !v);
        return;
      }
      if (mod && e.key.toLowerCase() === 'j') {
        e.preventDefault();
        canvas.setReceptionOpen(!canvas.receptionOpen);
        return;
      }
      if (mod && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        runtime.setSearchModalOpen(true);
        return;
      }
      if (mod && e.key.toLowerCase() === 'f' && !isEditableElement(e.target)) {
        e.preventDefault();
        runtime.setSearchModalOpen(true);
        return;
      }

      // Guard all single-key & edit shortcuts when typing inside inputs/modals
      if (isEditableElement(e.target)) return;

      const runTemporalHistoryStep = (mode: 'undo' | 'redo') => {
        const beforeCanvas = useCanvasStore.getState();
        if (beforeCanvas.nodes.some((n) => n.dragging)) return;
        const prevGroupIds = new Set<string>(
          beforeCanvas.nodes.filter((n) => n.type === 'groupNode').map((n) => n.id),
        );
        const prevNodes = new Map(beforeCanvas.nodes.map(n => [n.id, n]));
        const prevEdges = new Map(beforeCanvas.edges.map(ed => [ed.id, ed]));

        const temporalState = useCanvasStore.temporal.getState();
        const history = mode === 'redo' ? temporalState.futureStates : temporalState.pastStates;
        const entry = history.at(-1);
        if (!entry) return;
        if (!prepareHistoryStep(entry, beforeCanvas)) {
          temporalState.clear();
          runtime.showToast('节点已有新内容，已保留当前画布并清空冲突的撤销记录', 'warning');
          return;
        }
        const layoutIds = layoutDependencies(entry);
        temporalState[mode]();
        if (layoutIds) {
          const inverse = useCanvasStore.temporal.getState();
          rememberLayout((mode === 'redo' ? inverse.pastStates : inverse.futureStates).at(-1), layoutIds);
        }

        const afterState = useCanvasStore.getState();
        const cid = afterState.activeCanvasId;
        if (!cid) return;

        const afterNodeIds = new Set(afterState.nodes.map((n) => n.id));
        const removedNodeIds: string[] = [];
        for (const [oldNid] of prevNodes) {
          if (!afterNodeIds.has(oldNid)) {
            removedNodeIds.push(oldNid);
          }
        }
        const createdNodesSnapshot = afterState.nodes.filter((n) => !prevNodes.has(n.id));

        const removal = removedNodeIds.length ? deletionBaseline(beforeCanvas, removedNodeIds, 'history') : null;
        const cascades = cascadeFrameChanges(
          beforeCanvas, afterState, createdNodesSnapshot.map(n => n.id), removedNodeIds,
        );
        const switchedOutputs = new Map<string, NonNullable<MediaNodeData['output']>>();
        const modifiedNodePatches: {
          id: string;
          payload: Parameters<typeof updateCanvasNodeApi>[2];
        }[] = [];

        for (const n of afterState.nodes) {
          const old = prevNodes.get(n.id);
          if (!old || old === n) continue;
          const prev = snapshotPersistedNode(old);
          const next = snapshotPersistedNode(n);

          if (prev.kind === 'group' && next.kind === 'group' && n.type === 'groupNode') {
            const posChanged = prev.x !== next.x || prev.y !== next.y;
            const sizeChanged = prev.w !== next.w || prev.h !== next.h;
            const titleChanged = prev.title !== next.title;
            const groupDelta = changedConfig(prev.groupConfigJson, next.groupConfigJson);
            // Node deletion and server restore already update membership atomically.
            if (removedNodeIds.length || createdNodesSnapshot.length) {
              delete groupDelta.config.member_node_ids;
              delete groupDelta.expected.member_node_ids;
            }
            const cfgChanged = Object.keys(groupDelta.config).length > 0;
            if (posChanged || sizeChanged || titleChanged || cfgChanged) {
              modifiedNodePatches.push({
                id: n.id,
                payload: {
                  ...(posChanged ? { position_x: next.x, position_y: next.y } : {}),
                  ...(sizeChanged && next.w > 0 && next.h > 0
                    ? { width: next.w, height: next.h }
                    : {}),
                  ...(titleChanged ? { title: next.title } : {}),
                  ...(cfgChanged ? { config: groupDelta.config } : {}),
                  expected: {
                    ...(titleChanged ? { title: prev.title } : {}),
                    ...(cfgChanged ? { config: groupDelta.expected } : {}),
                  },
                },
              });
            }
          } else if (prev.kind === 'media' && next.kind === 'media' && n.type === 'mediaNode') {
            const posChanged = prev.x !== next.x || prev.y !== next.y;
            const sizeChanged = prev.w !== next.w || prev.h !== next.h;
            const titleChanged = prev.title !== next.title;
            const modeChanged = prev.executionMode !== next.executionMode;
            const delta = changedConfig(prev.configJson, next.configJson);
            const cascade = cascades.get(n.id);
            if (cascade && 'params' in delta.config) {
              const expected = afterFrameCascade(prev.data.params, next.data.params, cascade);
              if (isJsonValueEqual(expected, next.data.params ?? {})) {
                delete delta.config.params;
                delete delta.expected.params;
              } else {
                delta.expected.params = expected;
              }
            }
            const cfgChanged = Object.keys(delta.config).length > 0;
            const outputChanged = prev.outputJson !== next.outputJson;
            if (
              posChanged ||
              sizeChanged ||
              titleChanged ||
              modeChanged ||
              cfgChanged ||
              outputChanged
            ) {
              const d = n.data;
              const priorData = prev.data;
              const selected = d.output?.active_version;
              const switching =
                selected != null &&
                selected !== priorData.output?.active_version &&
                (priorData.output?.versions?.some((v) => v.version === selected) ||
                  (priorData.output?.versions_trimmed && selected <= (priorData.output.versions_max_version ?? 0)));
              if (switching && outputChanged && d.output) switchedOutputs.set(n.id, d.output);
              const hasOutput = Boolean(
                d.output && (d.output.url || d.output.thumbnail_url || d.output.text),
              );
              modifiedNodePatches.push({
                id: n.id,
                payload: {
                  ...(posChanged ? { position_x: next.x, position_y: next.y } : {}),
                  ...(sizeChanged
                    ? { width: next.w ?? null, height: next.h ?? null }
                    : {}),
                  ...(titleChanged ? { title: next.title } : {}),
                  ...(modeChanged ? { execution_mode: next.executionMode } : {}),
                  ...(cfgChanged ? { config: delta.config } : {}),
                  expected: {
                    ...(titleChanged ? { title: prev.title } : {}),
                    ...(modeChanged ? { execution_mode: prev.executionMode } : {}),
                    ...(outputChanged ? historyOutputBaseline(priorData, d) : {}),
                    ...(cfgChanged ? { config: delta.expected } : {}),
                  },
                  ...(outputChanged
                    ? {
                        status: hasOutput ? 'done' : 'idle',
                        output: switching
                          ? {
                              active_version: selected,
                              active_version_id: d.output?.active_version_id ?? null,
                            }
                          : ((d.output as Record<string, unknown> | undefined) ?? {}),
                      }
                    : {}),
                },
              });
            }
          }
        }

        // Serialize ALL node/edge undo/redo mutations strictly through nodePatchQueue in causal order
        const afterEdgeIds = new Set(afterState.edges.map((ed) => ed.id));
        const removedEdges: { id: string; source: string; target: string }[] = [];
        for (const [oldId, oldEd] of prevEdges) {
          if (!afterEdgeIds.has(oldId)) {
            removedEdges.push({ id: oldId, source: oldEd.source, target: oldEd.target });
          }
        }
        const edgesSnapshot = afterState.edges
          .filter((ed) => prevEdges.get(ed.id) !== ed && afterNodeIds.has(ed.source) && afterNodeIds.has(ed.target))
          .map((ed) => {
            const curMeta = stripEdgeMetaForApi(ed.data);
            return {
              id: ed.id,
              source: ed.source,
              target: ed.target,
              sourceHandle: ed.sourceHandle ?? null,
              targetHandle: ed.targetHandle ?? null,
              slot: ed.data?.slot ?? null,
              curMeta,
              curMetaJson: JSON.stringify(curMeta),
              prevEd: prevEdges.get(ed.id),
            };
          });

        const changedEdges = edgesSnapshot.filter(
          (item) =>
            !item.prevEd ||
            item.prevEd.source !== item.source ||
            item.prevEd.target !== item.target ||
            (item.prevEd.sourceHandle ?? null) !== item.sourceHandle ||
            (item.prevEd.targetHandle ?? null) !== item.targetHandle ||
            JSON.stringify(stripEdgeMetaForApi(item.prevEd.data)) !== item.curMetaJson,
        );

        if (
          removedEdges.length === 0 &&
          removedNodeIds.length === 0 &&
          createdNodesSnapshot.length === 0 &&
          modifiedNodePatches.length === 0 &&
          changedEdges.length === 0
        ) {
          return;
        }

        if (removedNodeIds.length > 0) {
          useRuntimeStore.getState().pruneDeletedNodes(removedNodeIds);
          const audioStore = useAudioPlaybackStore.getState();
          for (const oldNid of removedNodeIds) {
            audioStore.stopIfNode(oldNid);
            if (prevGroupIds.has(oldNid)) {
              abortGroupWave(cid, oldNid);
            }
          }
        }
        if (createdNodesSnapshot.length > 0) {
          const restoredPatches: Record<string, Partial<NodeRuntimeInfo>> = {};
          for (const restoredNd of createdNodesSnapshot) {
            if (restoredNd.type !== 'mediaNode') continue;
            const out = restoredNd.data.output;
            const hasOutput = Boolean(out && (out.url || out.thumbnail_url || out.text));
            restoredPatches[restoredNd.id] = hasOutput
              ? { status: 'done', progress: 100, lockedByAgent: false }
              : { status: 'idle', progress: 0, lockedByAgent: false };
          }
          if (Object.keys(restoredPatches).length > 0) {
            useRuntimeStore.getState().setNodeRuntimesBatch(restoredPatches);
          }
        }

        const affectedNodeIds: string[] = [
          ...(layoutIds ?? []),
          ...(removal ? deletionQueueIds(removal) : []),
          ...createdNodesSnapshot.map((n) => n.id),
          ...modifiedNodePatches.map((m) => m.id),
        ];
        for (const re of removedEdges) {
          affectedNodeIds.push(re.source, re.target);
        }
        for (const ce of changedEdges) {
          affectedNodeIds.push(ce.source, ce.target);
        }

        const gen = getCanvasSessionGeneration();
        const prevChain = temporalGraphSyncChains.get(cid) ?? Promise.resolve(true);
        let hadSyncError = false;
        let firstErrorMsg = '';
        // Split session-level staleness (stops backend persistence on logout/account switch)
        // from active-canvas check (keeps persistence finishing for Canvas A even after switching to Canvas B,
        // while only showing toast/reconcile if Canvas A is still active).
        const isSessionStale = () => gen !== getCanvasSessionGeneration();
        const isActiveCanvas = () =>
          !isSessionStale() && useCanvasStore.getState().activeCanvasId === cid;
        const runSyncStep = async (fn: () => Promise<unknown>): Promise<boolean> => {
          if (isSessionStale()) return false;
          try {
            await fn();
          } catch (err) {
            if (isSessionStale()) return false;
            hadSyncError = true;
            if (!firstErrorMsg && err instanceof Error && err.message) {
              firstErrorMsg = err.message;
            }
          }
          return !hadSyncError && !isSessionStale();
        };

        let restored: Record<string, unknown>[] = [];
        const syncPromise = enqueueBatchNodeMutation(
          affectedNodeIds,
          async () => {
            // A queued redo assumes the previous undo reached the server. If it failed,
            // do not persist any derived steps against a graph that never existed.
            if (!(await prevChain.catch(() => false))) {
              hadSyncError = true;
              return;
            }
            if (isSessionStale()) return;
            // 1. Delete removed edges first
            for (const oldEdge of removedEdges) {
              if (
                removedNodeIds.includes(oldEdge.source) ||
                removedNodeIds.includes(oldEdge.target)
              )
                continue;
              if (!(await runSyncStep(() => deleteCanvasEdgeApi(cid, oldEdge.id)))) return;
            }
            if (removal && !(await runSyncStep(() =>
              batchDeleteCanvasNodesApi(cid, removedNodeIds, false, removal)))) return;
            // Restore the server snapshot, including hidden versions and incident edges, in one transaction.
            const restoredEdges = new Set<string>();
            if (createdNodesSnapshot.length) {
              await runSyncStep(async () => {
                const result = await restoreCanvasNodes(
                  cid,
                  createdNodesSnapshot.map((n) => n.id),
                );
                for (const id of result.edge_ids ?? []) restoredEdges.add(id);
                restored = result.restored ?? [];
              });
              if (hadSyncError || isSessionStale()) return;
            }
            const edits = groupFrameEdits(
              changedEdges.filter(item => !restoredEdges.has(item.id)), modifiedNodePatches,
            );
            // Record the server projection for the opposite history step. A
            // switch retains later uploads even when the optimistic snapshot
            // predates them, so a refresh may legitimately show more versions.
            if (edits.nodes.length && !(await runSyncStep(async () => {
              const [one] = edits.nodes;
              const updated = edits.nodes.length === 1 && !layoutIds
                ? [await updateCanvasNodeApi(cid, one.id, one.payload)]
                : (await batchUpdateCanvasNodesApi(
                    cid, edits.nodes.map((m) => ({ id: m.id, ...m.payload })),
                    layoutIds ? layoutBaselines(cid, layoutIds, prevNodes) : undefined,
                  )).updated;
              for (const item of updated) {
                const optimistic = switchedOutputs.get(item.id);
                if (!optimistic || !item.output || item.output.active_version !== optimistic.active_version) continue;
                const timeline = item.config?.timeline_spec as Record<string, unknown> | undefined;
                confirmVersionSelection(optimistic, item.output, Number(timeline?.revision ?? 0));
              }
            }))) return;
            // 5. Create / update restored or modified edges
            for (const item of edits.edges) {
              if (!item.prevEd) {
                if (
                  !(await runSyncStep(() =>
                    createCanvasEdgeApi(cid, {
                      id: item.id,
                      ...edits.linked.get(item.id),
                      source_node_id: item.source,
                      target_node_id: item.target,
                      source_handle: item.sourceHandle,
                      target_handle: item.targetHandle,
                      ...(Object.keys(item.curMeta).length > 0 ? { edge_meta: item.curMeta } : {}),
                    }),
                  ))
                ) {
                  return;
                }
              } else {
                const prev = item.prevEd;
                if (
                  !(await runSyncStep(() =>
                    updateCanvasEdgeApi(cid, item.id, {
                      ...edits.linked.get(item.id),
                      source_node_id: item.source,
                      target_node_id: item.target,
                      source_handle: item.sourceHandle,
                      target_handle: item.targetHandle,
                      edge_meta: { ...item.curMeta, slot: item.slot },
                      expected: {
                        source_node_id: prev.source,
                        target_node_id: prev.target,
                        source_handle: prev.sourceHandle ?? null,
                        target_handle: prev.targetHandle ?? null,
                        edge_meta: { slot: prev.data?.slot ?? null },
                      },
                    }),
                  ))
                )
                  return;
              }
            }
          },
          { canvasId: cid, rethrow: true },
        ).catch((error: unknown) => {
          // The mutation this step depends on failed before its receipt arrived.
          hadSyncError = true;
          if (error instanceof Error) firstErrorMsg = error.message;
        }).then(() => {
          if (!isActiveCanvas()) return !hadSyncError;
          const live = useCanvasStore.getState();
          if (restored.length && !hadSyncError) {
            // Wait for the queue to release the node before applying the authoritative snapshot.
            // A newer optimistic edit or a rapid redo must still win.
            const original = new Map(createdNodesSnapshot.map((node) => [node.id, node.data]));
            const unchanged = new Set(
              live.nodes
                .filter(
                  (node) =>
                    original.get(node.id) === node.data && !live.hasPendingNodeMutation(node.id),
                )
                .map((node) => node.id),
            );
            live.upsertServerNodesAndEdges(
              restored.filter((node) => unchanged.has(String(node.id))),
              [],
            );
          }
          if (hadSyncError || modifiedNodePatches.some(({ payload }) => payload.output)) {
            if (hadSyncError) {
              useCanvasStore.temporal.getState().clear();
              useRuntimeStore
                .getState()
                .showToast(
                  firstErrorMsg
                    ? `撤销/重做同步失败：${firstErrorMsg}，正在重新同步画布`
                    : '撤销/重做同步失败，正在重新同步画布',
                  'warning',
                );
            }
            if (typeof window !== 'undefined') {
              window.dispatchEvent(
                new CustomEvent('lumen:canvas-reconcile', { detail: { canvasId: cid } }),
              );
            }
          }
          return !hadSyncError;
        });
        temporalGraphSyncChains.set(cid, syncPromise);
        void syncPromise.finally(() => {
          if (temporalGraphSyncChains.get(cid) === syncPromise) {
            temporalGraphSyncChains.delete(cid);
          }
        });
      };

      // Undo / Redo via zundo temporal store
      if (mod && e.key.toLowerCase() === 'z') {
        if (!canvas.canEditActiveCanvas) return;
        e.preventDefault();
        runTemporalHistoryStep(e.shiftKey ? 'redo' : 'undo');
        return;
      }

      // Undo / Redo via zundo temporal store (Ctrl+Y fallback)
      if (mod && e.key.toLowerCase() === 'y') {
        if (!canvas.canEditActiveCanvas) return;
        e.preventDefault();
        runTemporalHistoryStep('redo');
        return;
      }

      // Duplicate selected canvas nodes (Ctrl+D)
      if (mod && e.key.toLowerCase() === 'd') {
        if (!canvas.canEditActiveCanvas) return;
        const selMedia = canvas.nodes.filter(
          (n) => n.selected && !n.hidden && n.type === 'mediaNode',
        );
        if (selMedia.length === 1) {
          e.preventDefault();
          canvas.duplicateNode(selMedia[0].id);
        }
        return;
      }

      // Group selected canvas nodes (Ctrl+G)
      if (mod && e.key.toLowerCase() === 'g') {
        if (!canvas.canEditActiveCanvas) return;
        const selMediaIds = canvas.nodes
          .filter((n) => n.selected && !n.hidden && n.type === 'mediaNode')
          .map((n) => n.id);
        if (selMediaIds.length >= 2) {
          e.preventDefault();
          canvas.groupSelectedNodes(selMediaIds);
        }
        return;
      }

      if (mod || e.altKey) return;

      // Hold Space for temporary hand-panning mode
      if (e.code === 'Space') {
        if (e.target instanceof Element &&
            e.target.closest('button, a[href], summary, [role="button"], [role="checkbox"], [role="slider"], audio, video')) return;
        if (!runtime.fullscreenNodeId) {
          e.preventDefault();
          if (!e.repeat && !runtime.spacePanning) {
            temporaryPan = true;
            runtime.setSpacePanning(true);
          }
        }
        return;
      }

      // Single-letter canvas shortcuts (when no fullscreen viewer is open)
      if (runtime.fullscreenNodeId) {
        if (e.key.toLowerCase() === 'e' && canvas.canEditActiveCanvas) {
          e.preventDefault();
          runtime.openFullscreenNode(runtime.fullscreenNodeId, true);
        }
        return;
      }

      // View-only shortcuts allowed in read-only mode
      if (e.key === 'p' || e.key === 'P') {
        e.preventDefault();
        runtime.openSettingsModal(true, 'preferences');
        return;
      }
      if (e.key === 'l' || e.key === 'L') {
        e.preventDefault();
        if (runtime.assetDrawerOpen && runtime.libraryTab === 'assets') {
          runtime.setAssetDrawerOpen(false);
        } else {
          runtime.openLibraryDrawer(true, 'assets');
        }
        return;
      }
      if (e.key === 'm' || e.key === 'M') {
        e.preventDefault();
        runtime.setMinimapVisible((v) => !v);
        return;
      }
      if (e.key === '?') {
        e.preventDefault();
        runtime.setShortcutsModalOpen((v) => !v);
        return;
      }

      // Guard all mutating single-key shortcuts when read-only
      if (!canvas.canEditActiveCanvas) {
        return;
      }

      const modality = creationModality(e.key);
      if (modality) {
        e.preventDefault();
        if (!e.repeat) {
          const id = canvas.addNode(modality, placeEmptyNode(getViewportCenter(), canvas.nodes, modality));
          if (id) onFocusNode?.(id);
        }
        return;
      }
      switch (e.key) {
        case '/':
          e.preventDefault();
          if (canvas.receptionOpen) {
            document.querySelector<HTMLTextAreaElement>('[data-reception-input]')?.focus();
          } else {
            runtime.triggerComposerExpand();
          }
          break;
        case 'a':
        case 'A':
          e.preventDefault();
          runtime.setCanvasToolMode(runtime.canvasToolMode === 'annotate' ? 'select' : 'annotate');
          break;
        case 'c':
        case 'C':
          e.preventDefault();
          runtime.setCanvasToolMode(runtime.canvasToolMode === 'comment' ? 'select' : 'comment');
          break;
        case 'n':
        case 'N':
          e.preventDefault();
          runtime.triggerAddMenu();
          break;
        case 'u':
        case 'U':
          e.preventDefault();
          runtime.triggerCanvasUpload();
          break;
        case 'Delete':
        case 'Backspace': {
          if (runtime.canvasInteractiveLocked) return;
          const allNodes = canvas.nodes;
          const selNodes = allNodes.filter((n) => n.selected && !n.hidden);
          const selEdgeIds = canvas.edges.filter((ed) => ed.selected).map((ed) => ed.id);
          if (selNodes.length > 0 || selEdgeIds.length > 0) {
            e.preventDefault();
            let idsToDelete: string[] = [];
            if (selNodes.length > 0) {
              const visNodeIdSet = new Set(
                allNodes.filter((n) => !n.hidden && n.type !== 'groupNode').map((n) => n.id),
              );
              const selContentSet = new Set(
                selNodes.filter((n) => n.type !== 'groupNode').map((n) => n.id),
              );
              let hasPartialGroup = false;
              const wholeGroupIds: string[] = [];
              if (selContentSet.size > 0) {
                for (const nd of allNodes) {
                  if (nd.type === 'groupNode') {
                    const visMembers = (nd.data.memberNodeIds ?? []).filter((mid) =>
                      visNodeIdSet.has(mid),
                    );
                    if (visMembers.length === 0) continue;
                    const inSel = visMembers.filter((mid) => selContentSet.has(mid)).length;
                    if (inSel > 0 && inSel < visMembers.length) {
                      hasPartialGroup = true;
                      break;
                    }
                    if (inSel === visMembers.length) {
                      wholeGroupIds.push(nd.id);
                    }
                  }
                }
              }
              if (hasPartialGroup) {
                // Marquee selection also marks every incident edge, even for a partial group.
                runtime.showToast('请选中完整分组，或先将节点移出分组', 'warning');
                return;
              }
              idsToDelete = Array.from(new Set([...selNodes.map((n) => n.id), ...wholeGroupIds]));
            }
            if (idsToDelete.length > 0 || selEdgeIds.length > 0) {
              canvas.removeNodesAndEdges(idsToDelete, selEdgeIds);
            }
          }
          break;
        }
        default:
          break;
      }
    };

    const releaseTemporaryPan = () => {
      if (!temporaryPan) return;
      temporaryPan = false;
      useRuntimeStore.getState().setSpacePanning(false);
    };
    const handleKeyUp = (e: KeyboardEvent) => {
      if (e.code === 'Space') releaseTemporaryPan();
    };

    const handleCopy = (e: ClipboardEvent) => {
      if (isEditableElement(e.target) || isEditableElement(document.activeElement)) return;
      const runtime = useRuntimeStore.getState();
      if (runtime.refPickSession || isCanvasModalOpen(runtime)) return;
      const selText = window.getSelection()?.toString() ?? '';
      if (selText) return;
      const canvas = useCanvasStore.getState();
      // Both keyboard and native menu copies dispatch this event. Snapshot only once.
      if (e.defaultPrevented || !canvas.copySelectedNodes({ clearOsClipboard: false })) return;
      if (e.clipboardData) {
        e.clipboardData.setData('text/plain', '');
        e.clipboardData.setData('application/x-lumen-nodes', '1');
        e.preventDefault();
      }
    };

    const handlePaste = async (e: ClipboardEvent) => {
      if (isEditableElement(e.target) || isEditableElement(document.activeElement)) return;
      const runtime = useRuntimeStore.getState();
      if (runtime.refPickSession || isCanvasModalOpen(runtime)) {
        return;
      }
      if (!useCanvasStore.getState().canEditActiveCanvas) return;

      const clipboardData = e.clipboardData;
      const isLumenNodesClipboard = clipboardData?.getData('application/x-lumen-nodes') === '1';

      const directFiles = Array.from(clipboardData?.files ?? []);
      const files: File[] =
        directFiles.length > 0
          ? directFiles
          : Array.from(clipboardData?.items ?? [])
              .filter((item) => item.kind === 'file')
              .map((item) => item.getAsFile())
              .filter((f): f is File => Boolean(f));

      if (!isLumenNodesClipboard && files.length > 0) {
        e.preventDefault();
        const originGen = getCanvasSessionGeneration();
        const originCanvasId = useCanvasStore.getState().activeCanvasId;
        const uploadSpace = resolveActiveCanvasUploadSpace();
        const center = getViewportCenter();
        for (let idx = 0; idx < files.length; idx += 1) {
          const file = files[idx];
          const check = validateMediaUploadFile(file);
          if (!check.ok) {
            useRuntimeStore
              .getState()
              .showToast(check.error || `不支持的文件「${file.name}」`, 'warning');
            continue;
          }
          try {
            const uploaded = await uploadAssetFile(file, { ...uploadSpace, nodeModality: check.modality });
            const latestCanvas = useCanvasStore.getState();
            if (
              originGen !== getCanvasSessionGeneration() ||
              latestCanvas.activeCanvasId !== originCanvasId ||
              !latestCanvas.canEditActiveCanvas
            ) {
              return;
            }
            const srvType = (uploaded.media_type || '').toLowerCase();
            const mType: NodeModality =
              srvType === 'video' ||
              srvType === 'audio' ||
              srvType === 'image' ||
              srvType === 'text'
                ? srvType
                : check.modality;
            const resolvedMime =
              file.type ||
              (mType === 'video'
                ? 'video/mp4'
                : mType === 'audio'
                  ? 'audio/mpeg'
                  : mType === 'text'
                    ? 'text/plain'
                    : 'image/png');
            const nid = latestCanvas.addNode(
              mType,
              center,
              {
                title: (file.name || '粘贴素材').slice(0, 32),
                executionMode: 'manual',
                params: { is_uploaded: true, source: 'upload' },
                output: buildUploadedNodeOutput(uploaded, {
                  file,
                  mimeType: resolvedMime,
                  prompt: `粘贴上传: ${file.name}`,
                }),
              },
            );
            if (nid) {
              useRuntimeStore.getState().setNodeRuntime(nid, { status: 'done', progress: 100 });
            }
          } catch (err) {
            if (
              originGen !== getCanvasSessionGeneration() ||
              useCanvasStore.getState().activeCanvasId !== originCanvasId
            ) {
              return;
            }
            useRuntimeStore
              .getState()
              .showToast(
                err instanceof Error ? err.message : `上传「${file.name}」失败`,
                'warning',
              );
          }
        }
        return;
      }

      const plainText = clipboardData?.getData('text/plain')?.trim() ?? '';
      const canvasSnapForPaste = useCanvasStore.getState();
      if (
        !isLumenNodesClipboard &&
        !canvasSnapForPaste.clipboardInternalPriority &&
        plainText.length > 0
      ) {
        return;
      }

      if (canvasSnapForPaste.clipboardNodes.length > 0) {
        e.preventDefault();
        canvasSnapForPaste.pasteClipboardNodes();
      }
    };

    window.addEventListener('keydown', handleCaptureKeyDown, true);
    window.addEventListener('keydown', handleKeyDown);
    window.addEventListener('keyup', handleKeyUp);
    window.addEventListener('blur', releaseTemporaryPan);
    window.addEventListener('copy', handleCopy);
    window.addEventListener('paste', handlePaste);
    return () => {
      window.removeEventListener('keydown', handleCaptureKeyDown, true);
      window.removeEventListener('keydown', handleKeyDown);
      window.removeEventListener('keyup', handleKeyUp);
      window.removeEventListener('blur', releaseTemporaryPan);
      window.removeEventListener('copy', handleCopy);
      window.removeEventListener('paste', handlePaste);
      releaseTemporaryPan();
    };
  }, [getViewportCenter, onFocusNode]);
}
