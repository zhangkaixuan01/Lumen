import { placeGraphCopies } from '@/lib/viewportGeometry';
import { stripEdgeMetaForApi } from '@/lib/edgeMetadata';
import { createCanvasEdgeApi, createCanvasNodeApi, deleteCanvasEdgeApi } from '@/lib/api';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, LumenEdgeData, LumenMediaNode, LumenNode, MediaNodeData } from '@/types/canvas';
import { makeId, remapTimelineSpecNodeIds } from './canvasMapping';
import { getCanvasSessionGeneration, nodePatchQueue } from './canvasSession';
import { buildNewMediaNode, copiedNodeOutput, hasUnloadedVersions } from './canvasNodeFactory';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';

type Actions = Pick<CanvasStoreState,
  | 'copyNodes'
  | 'copySelectedNodes'
  | 'pasteClipboardNodes'
>;

export function createCanvasClipboardActions(context: CanvasActionContext): Actions {
  const { set, get, runWithoutTemporalHistory, enqueueNodeMutation } = context;
  return {
    copyNodes: (nodeIds, opts) => {
      const idSet = new Set(nodeIds);
      const curState = get();
      const targets = curState.nodes.filter(
        (n): n is LumenMediaNode => idSet.has(n.id) && n.type === 'mediaNode' && !n.hidden,
      );
      if (targets.length === 0) return 0;

      const targetIdSet = new Set(targets.map((n) => n.id));
      const clonedNodes: LumenMediaNode[] = targets.map((n) =>
        JSON.parse(JSON.stringify(n)) as LumenMediaNode,
      );
      const clonedEdges = curState.edges
        .filter((e) => targetIdSet.has(e.source) && targetIdSet.has(e.target))
        .map((e) => ({
          source: e.source,
          target: e.target,
          sourceHandle: e.sourceHandle ?? null,
          targetHandle: e.targetHandle ?? null,
          ...(e.data ? { data: JSON.parse(JSON.stringify(e.data)) as LumenEdgeData } : {}),
        }));

      const shouldClearOs = opts?.clearOsClipboard !== false;
      set((state) => {
        state.clipboardNodes = clonedNodes;
        state.clipboardEdges = clonedEdges;
        state.clipboardPasteCount = 0;
        state.clipboardInternalPriority = shouldClearOs;
      });

      // A single notice also covers native copy events and mixed selections.
      if (clonedNodes.some((node) => hasUnloadedVersions(node.data.output))) {
        useRuntimeStore.getState().showToast(
          '仅复制已加载的版本。要保留完整历史，请在原节点展开版本列表，加载后重新复制。',
          'warning',
        );
      } else if (shouldClearOs) {
        useRuntimeStore.getState().showToast(`已复制 ${clonedNodes.length} 个节点`, 'info');
      }

      // Clear any stale OS screenshot/file from system clipboard on toolbar copies so Ctrl+V
      // pastes these nodes; skip during Ctrl+C where the synchronous `copy` event owns clipboardData.
      if (shouldClearOs) {
        try {
          if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
            void navigator.clipboard
              .writeText('')
              .then(() => {
                set((state) => {
                  state.clipboardInternalPriority = false;
                });
              })
              .catch(() => {
                // Keep `clipboardInternalPriority = true` on non-HTTPS / permission-denied origins
              });
          }
        } catch {
          // Keep `clipboardInternalPriority = true` on non-HTTPS / permission-denied origins
        }
      }

      return clonedNodes.length;
    },

    copySelectedNodes: (opts) => {
      const selectedIds = get()
        .nodes.filter((n) => Boolean(n.selected) && n.type === 'mediaNode' && !n.hidden)
        .map((n) => n.id);
      return get().copyNodes(selectedIds, opts);
    },

    pasteClipboardNodes: (position) => {
      if (!get().canEditActiveCanvas) return [];
      const { clipboardNodes: copied, clipboardEdges, clipboardPasteCount } = get();
      if (copied.length === 0) return [];

      if (copied.some((node) => hasUnloadedVersions(node.data.output))) {
        useRuntimeStore.getState().showToast(
          '副本仅包含复制时已加载的版本。要保留完整历史，请在原节点加载版本列表后重新复制。',
          'warning',
        );
      }

      const minX = Math.min(...copied.map((n) => n.position.x));
      const minY = Math.min(...copied.map((n) => n.position.y));
      const cascadeStep = (clipboardPasteCount + 1) * 48;

      const idMap = new Map<string, string>();
      const newIds: string[] = [];
      const titlePool: LumenNode[] = [...get().nodes];
      const pendingNodes: {
        node: LumenMediaNode;
        apiPayload: Parameters<typeof createCanvasNodeApi>[1];
        hasDoneOutput: boolean;
      }[] = [];

      for (const n of copied) {
        const clonedData = JSON.parse(JSON.stringify(n.data)) as MediaNodeData;
        clonedData.output = copiedNodeOutput(clonedData.output);
        delete clonedData.created_at;
        const pos = position
          ? { x: position.x + (n.position.x - minX), y: position.y + (n.position.y - minY) }
          : { x: n.position.x + cascadeStep, y: n.position.y + cascadeStep };
        const built = buildNewMediaNode(
          titlePool,
          clonedData.modality,
          pos,
          {
            ...clonedData,
            timelineSpec: n.data.timelineSpec,
            locked: false,
          },
          true,
        );
        const newId = built.node.id;
        titlePool.push(built.node);
        pendingNodes.push({
          ...built,
          hasDoneOutput: Boolean(clonedData.output?.url || clonedData.output?.text),
        });
        idMap.set(n.id, newId);
        newIds.push(newId);
      }

      for (const item of pendingNodes) {
        const out = item.node.data.output;
        if (out) {
          for (const file of [out, ...(out.versions || [])]) {
            for (const prefix of ['origin', 'ancestor'] as const) {
              const field = `${prefix}_node_id` as const;
              const source = file[field];
              if (!source) continue;
              const local = idMap.get(source);
              if (local) file[field] = local;
              else if (!get().nodes.some(n => n.id === source)) {
                delete file[field];
                delete file[`${prefix}_version`];
                file[`${prefix}_unavailable`] = true;
              }
            }
          }
          item.apiPayload.output = { ...out };
        }
        if (item.node.data.timelineSpec) {
          const remapped = remapTimelineSpecNodeIds(item.node.data.timelineSpec, idMap);
          item.node.data.timelineSpec = remapped;
          if (remapped && item.apiPayload.config) {
            item.apiPayload.config.timeline_spec = remapped;
          }
        }
      }

      const pendingEdges: {
        edge: LumenEdge;
        source: string;
        target: string;
        sourceHandle: string | null;
        targetHandle: string | null;
        apiEdgeMeta: Record<string, unknown>;
        hasEdgeMeta: boolean;
      }[] = [];

      for (const edge of clipboardEdges) {
        const newSource = idMap.get(edge.source);
        const newTarget = idMap.get(edge.target);
        if (newSource && newTarget && newSource !== newTarget) {
          const normSourceHandle = edge.sourceHandle ?? null;
          const normTargetHandle = edge.targetHandle ?? null;
          const createdAtIso = new Date().toISOString();
          const rawClonedMeta = edge.data
            ? (JSON.parse(JSON.stringify(edge.data)) as Record<string, unknown>)
            : {};
          const apiEdgeMeta = stripEdgeMetaForApi(rawClonedMeta);
          const hasEdgeMeta = Object.keys(apiEdgeMeta).length > 0;
          const edgeId = makeId('edg');
          pendingEdges.push({
            edge: {
              id: edgeId,
              type: 'scissorEdge',
              source: newSource,
              target: newTarget,
              sourceHandle: normSourceHandle ?? undefined,
              targetHandle: normTargetHandle ?? undefined,
              animated: false,
              data: { ...apiEdgeMeta, created_at: createdAtIso } as LumenEdgeData,
            },
            source: newSource,
            target: newTarget,
            sourceHandle: normSourceHandle,
            targetHandle: normTargetHandle,
            apiEdgeMeta,
            hasEdgeMeta,
          });
        }
      }

      placeGraphCopies(pendingNodes, get().nodes);
      // Batch all pasted nodes and edges into a SINGLE undo snapshot entry
      set((state) => {
        if (!position) {
          state.clipboardPasteCount += 1;
        }
        for (const nd of state.nodes) {
          if (nd.selected) nd.selected = false;
        }
        for (const edge of state.edges) {
          if (edge.selected) edge.selected = false;
        }
        for (const item of pendingNodes) {
          state.nodes.push(item.node);
        }
        for (const item of pendingEdges) {
          state.edges.push(item.edge);
        }
      });

      for (const item of pendingNodes) {
        if (item.hasDoneOutput) {
          useRuntimeStore
            .getState()
            .setNodeRuntime(item.node.id, { status: 'done', progress: 100 });
        }
      }

      const canvasId = get().activeCanvasId;
      if (canvasId) {
        for (const item of pendingNodes) {
          void enqueueNodeMutation(item.node.id, () =>
            createCanvasNodeApi(canvasId, item.apiPayload),
          );
        }
        const generation = getCanvasSessionGeneration();
        for (const item of pendingEdges) {
          const edgeId = item.edge.id;
          const prevSrcMutation = nodePatchQueue.get(item.source);
          void enqueueNodeMutation(item.target, async () => {
            if (prevSrcMutation) {
              await prevSrcMutation.catch(() => {});
              if (generation !== getCanvasSessionGeneration()) return;
            }
            const createdEdge = await createCanvasEdgeApi(canvasId, {
              id: edgeId,
              source_node_id: item.source,
              target_node_id: item.target,
              source_handle: item.sourceHandle,
              target_handle: item.targetHandle,
              ...(item.hasEdgeMeta ? { edge_meta: item.apiEdgeMeta } : {}),
            });
            if (createdEdge && (createdEdge.id !== edgeId || createdEdge.created_at)) {
              if (generation !== getCanvasSessionGeneration() || get().activeCanvasId !== canvasId) return;
              let edgeFound = false;
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeCanvasId !== canvasId) return;
                  const idx = state.edges.findIndex((e) => e.id === edgeId);
                  if (idx >= 0) {
                    edgeFound = true;
                    if (createdEdge.id && createdEdge.id !== edgeId) {
                      state.edges[idx].id = createdEdge.id;
                    }
                    if (createdEdge.created_at) {
                      state.edges[idx].data = {
                        ...(state.edges[idx].data ?? {}),
                        created_at: createdEdge.created_at,
                      };
                    }
                  }
                });
              });
              if (
                !edgeFound &&
                get().activeCanvasId === canvasId &&
                createdEdge.id &&
                createdEdge.id !== edgeId
              ) {
                deleteCanvasEdgeApi(canvasId, createdEdge.id).catch(() => {});
              }
            }
          });
        }
      }

      return newIds;
    },
  };
}
