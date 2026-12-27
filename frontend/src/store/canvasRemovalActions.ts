import { isDerivedEdge } from '@/lib/edgeMetadata';
import { batchDeleteCanvasNodesApi, deleteCanvasEdgeApi, updateCanvasNodeApi } from '@/lib/api';
import { abortGroupWave } from '@/lib/groupWaveManager';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, LumenNode } from '@/types/canvas';
import { afterFrameCascade, cascadeFrameChanges, deletionBaseline, deletionQueueIds } from './canvasDeletion';
import { getCanvasSessionGeneration } from './canvasSession';
import type { CanvasStoreState, CanvasActionContext } from './canvasState';

type Actions = Pick<CanvasStoreState, 'removeEdge' | 'removeNodes' | 'removeNodesAndEdges'>;

function clearMatchingFrame(edge: LumenEdge, source?: LumenNode, target?: LumenNode) {
  const slot = edge.data?.slot;
  if (isDerivedEdge(edge) || (slot !== 'first_frame' && slot !== 'last_frame') ||
      source?.type !== 'mediaNode' || target?.type !== 'mediaNode' ||
      target.data.modality !== 'video') return false;
  const key = slot + '_url';
  const url = target.data.params?.[key];
  const out = source.data.output;
  // Missing source data is not proof that a standalone URL belonged to this edge.
  if (!url || typeof url !== 'string' ||
      ![out?.url, out?.last_frame_url, out?.thumbnail_url].includes(url)) return false;
  const params = { ...target.data.params };
  delete params[key];
  target.data.params = params;
  return true;
}

export function createCanvasRemovalActions(context: CanvasActionContext): Actions {
  const { set, get, enqueueBatchNodeMutation, getHistory } = context;
  return {
    removeEdge: (id) => { void get().removeNodesAndEdges([], [id]); },
    removeNodes: (ids, intent) => get().removeNodesAndEdges(ids, [], intent),

    removeNodesAndEdges: async (nodeIds, edgeIds, intent = 'delete') => {
      const graph = get();
      if (!graph.canEditActiveCanvas) return false;
      const generation = getCanvasSessionGeneration();
      const isCurrent = () => generation === getCanvasSessionGeneration();
      const canvasId = graph.activeCanvasId;
      const byId = new Map(graph.nodes.map(n => [n.id, n]));
      const runtime = useRuntimeStore.getState();
      const nodeLocked = (id: string) => {
        const n = byId.get(id);
        return Boolean(n?.data.locked || runtime.nodeRuntime[id]?.lockedByAgent);
      };
      const targetUnavailable = (id: string) => {
        const status = runtime.nodeRuntime[id]?.status;
        return nodeLocked(id) || status === 'generating' || status === 'queued' || status === 'planning';
      };
      const requested = new Set(nodeIds);
      const groups = new Set<string>();
      const ungrouped = new Set<string>();
      for (const id of nodeIds) {
        const group = byId.get(id);
        if (group?.type !== 'groupNode' || nodeLocked(id)) continue;
        groups.add(id);
        for (const mid of group.data.memberNodeIds ?? []) {
          if (byId.get(mid)?.type !== 'mediaNode') continue;
          if (intent === 'ungroup') ungrouped.add(mid);
          else requested.add(mid);
        }
      }
      const blocked = new Set([...requested].filter(nodeLocked));
      const deleting = new Set([...requested].filter(id => byId.has(id) && !blocked.has(id)));
      const selectedEdges = new Set(edgeIds);
      const standalone: LumenEdge[] = [];
      let blockedEdge = false;
      for (const edge of graph.edges) {
        if (!selectedEdges.has(edge.id) || deleting.has(edge.source) || deleting.has(edge.target)) continue;
        if (blocked.has(edge.source) || targetUnavailable(edge.target)) {
          blockedEdge = true;
          continue;
        }
        standalone.push(edge);
      }

      const hasChanges = deleting.size || standalone.length;
      if (blocked.size || blockedEdge) {
        runtime.showToast(blocked.size
          ? '节点已锁定或正在由 Agent 操作，已跳过删除'
          : '目标节点已锁定或正在生成中，无法断开输入连线', 'warning');
      }
      if (!hasChanges || (intent === 'cleanup' && deleting.size !== requested.size)) return false;
      // Group and draft dialogs have already reviewed the operation. Ungroup never
      // removes content. Ordinary menu, multi-select and keyboard deletes use one gate.
      if (intent === 'delete' && deleting.size && graph.canvasSettings.allow_node_lock &&
          !window.confirm(`确定删除选中的 ${deleting.size} 个节点及关联连线吗？`)) return false;

      const ids = [...deleting];
      const expected = deletionBaseline(graph, ids, intent === 'cleanup' ? 'cleanup' : 'delete');
      const edgeSet = new Set(standalone.map(edge => edge.id));
      const standaloneFrameTargets = new Set<string>();
      set((state) => {
        const nodes = new Map(state.nodes.map(n => [n.id, n]));
        state.edges = state.edges.filter((edge) => {
          const explicit = edgeSet.has(edge.id);
          if (!explicit && !deleting.has(edge.source) && !deleting.has(edge.target)) return true;
          if (!deleting.has(edge.target) && !targetUnavailable(edge.target)) {
            const cleared = clearMatchingFrame(edge, nodes.get(edge.source), nodes.get(edge.target));
            if (cleared && explicit) standaloneFrameTargets.add(edge.target);
          }
          return false;
        });
        if (deleting.size) {
          state.nodes = state.nodes.filter(n => !deleting.has(n.id));
          for (const n of state.nodes) {
            if (ungrouped.has(n.id)) n.selected = false;
            const members = n.type === 'groupNode' && n.data.memberNodeIds;
            if (members && members.some(id => deleting.has(id))) {
              n.data.memberNodeIds = members.filter(id => !deleting.has(id));
            }
          }
        }
      });
      for (const id of groups) abortGroupWave(canvasId, id);
      if (ids.length) {
        runtime.pruneDeletedNodes(ids);
        const audio = useAudioPlaybackStore.getState();
        for (const id of ids) audio.stopIfNode(id);
      }
      if (!canvasId) return true;
      const queueIds = deletionQueueIds(expected);
      for (const edge of standalone) queueIds.push(edge.source, edge.target);
      const committed = get();
      try {
        // Include touched neighbours so pending connections and group edits settle
        // first. A failed prerequisite must not fall through into a destructive write.
        await enqueueBatchNodeMutation(queueIds, async () => {
          if (ids.length) await batchDeleteCanvasNodesApi(canvasId, ids, false, expected);
          // Each API call resolves its own authorization. Once the session
          // changes, the remaining writes must not inherit the next identity.
          for (const edge of standalone) {
            if (!isCurrent()) return;
            await deleteCanvasEdgeApi(canvasId, edge.id);
          }
          // Cascade frame edits are part of the server deletion snapshot. Only
          // independently removed edges still need an explicit parameter patch.
          if (!standaloneFrameTargets.size) return;
          const cascades = cascadeFrameChanges(graph, committed, [], ids);
          for (const targetId of standaloneFrameTargets) {
            if (!isCurrent()) return;
            const target = committed.nodes.find(n => n.id === targetId);
            const prior = byId.get(targetId);
            if (target?.type === 'mediaNode' && prior?.type === 'mediaNode') {
              await updateCanvasNodeApi(canvasId, targetId, {
                config: { params: target.data.params ?? {} },
                expected: { config: {
                  params: afterFrameCascade(prior.data.params, target.data.params, cascades.get(targetId)),
                } },
              });
            }
          }
        }, { rethrow: true });
        return isCurrent();
      } catch {
        // The mutation queue requests an authoritative reload. Do not let an
        // optimistic undo resurrect objects whose deletion never committed.
        if (isCurrent() && get().activeCanvasId === canvasId) getHistory().clear();
        return false;
      }
    },
  };
}
