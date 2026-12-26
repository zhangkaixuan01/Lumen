import {
  batchDeleteCanvasNodesApi,
  deleteCanvasEdgeApi,
  deleteCanvasNodeApi,
  updateCanvasNodeApi,
} from '@/lib/api';
import { abortGroupWave } from '@/lib/groupWaveManager';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge } from '@/types/canvas';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';

type Actions = Pick<CanvasStoreState,
  | 'removeEdge'
  | 'removeNodes'
  | 'removeNodesAndEdges'
>;

export function createCanvasRemovalActions(context: CanvasActionContext): Actions {
  const { set, get, enqueueNodeMutation, enqueueBatchNodeMutation } = context;
  return {
    removeEdge: (edgeId) => {
      if (!get().canEditActiveCanvas) return;
      const existingEdge = get().edges.find((e) => e.id === edgeId);
      if (!existingEdge) return;
      const existingDst = get().nodes.find((n) => n.id === existingEdge.target);
      const dstRt = useRuntimeStore.getState().nodeRuntime[existingEdge.target];
      const dstStatus = dstRt?.status;
      if (
        existingDst &&
        existingDst.type === 'mediaNode' &&
        (existingDst.data.locked ||
          Boolean(dstRt?.lockedByAgent) ||
          dstStatus === 'generating' ||
          dstStatus === 'queued' ||
          dstStatus === 'planning')
      ) {
        useRuntimeStore
          .getState()
          .showToast('目标节点已锁定或正在生成中，无法断开输入连线', 'warning');
        return;
      }
      let mutatedTargetNodeId: string | null = null;
      set((state) => {
        const targetEdge = state.edges.find((e) => e.id === edgeId);
        const oldSlot = targetEdge?.data?.slot;
        if (targetEdge && (oldSlot === 'first_frame' || oldSlot === 'last_frame')) {
          const srcNd = state.nodes.find((n) => n.id === targetEdge.source);
          const dstNd = state.nodes.find((n) => n.id === targetEdge.target);
          if (
            dstNd &&
            dstNd.type === 'mediaNode' &&
            dstNd.data.modality === 'video' &&
            !dstNd.data.locked
          ) {
            const pKey = oldSlot === 'first_frame' ? 'first_frame_url' : 'last_frame_url';
            const curVal = dstNd.data.params?.[pKey];
            const srcOut = srcNd && srcNd.type === 'mediaNode' ? srcNd.data.output : undefined;
            const candUrls = new Set(
              [srcOut?.url, srcOut?.last_frame_url, srcOut?.thumbnail_url].filter(Boolean),
            );
            if (typeof curVal === 'string' && (!candUrls.size || candUrls.has(curVal))) {
              const nextP = { ...(dstNd.data.params ?? {}) };
              delete nextP[pKey];
              dstNd.data.params = nextP;
              mutatedTargetNodeId = dstNd.id;
            }
          }
        }
        state.edges = state.edges.filter((e) => e.id !== edgeId);
      });
      const canvasId = get().activeCanvasId;
      if (canvasId) {
        void enqueueNodeMutation(existingEdge.target, () =>
          deleteCanvasEdgeApi(canvasId, edgeId),
        );
        if (mutatedTargetNodeId) {
          const targetId = mutatedTargetNodeId;
          const committed = get().nodes.find((n) => n.id === targetId);
          if (committed && committed.type === 'mediaNode') {
            const d = committed.data;
            void enqueueNodeMutation(targetId, () =>
              updateCanvasNodeApi(canvasId, targetId, {
                config: { params: d.params ?? {} },
              }),
            );
          }
        }
      }
    },

    removeNodes: (nodeIds) => {
      if (!get().canEditActiveCanvas) return;
      const canvasId = get().activeCanvasId;
      const deletableIds: string[] = [];
      const deletedGroupIds: string[] = [];
      const mutatedTargetNodeIds = new Set<string>();
      let blockedByLock = false;
      const rtMap = useRuntimeStore.getState().nodeRuntime;
      set((state) => {
        for (const nid of nodeIds) {
          const nd = state.nodes.find((n) => n.id === nid);
          if (!nd) continue;
          if (
            ('locked' in nd.data && nd.data.locked) ||
            Boolean(rtMap[nid]?.lockedByAgent)
          ) {
            blockedByLock = true;
            continue;
          }
          deletableIds.push(nid);
          if (nd.type === 'groupNode') {
            deletedGroupIds.push(nid);
          }
          if (nd.type === 'groupNode' && nd.data.memberNodeIds?.length) {
            for (const mid of nd.data.memberNodeIds) {
              const memberNode = state.nodes.find((x) => x.id === mid);
              if (
                (memberNode && 'locked' in memberNode.data && memberNode.data.locked) ||
                Boolean(rtMap[mid]?.lockedByAgent)
              ) {
                blockedByLock = true;
                continue;
              }
              deletableIds.push(mid);
            }
          }
        }
        if (deletableIds.length === 0) return;
        const delSet = new Set(deletableIds);
        // Clean stale first_frame_url / last_frame_url on surviving downstream video nodes
        for (const edge of state.edges) {
          if (!delSet.has(edge.source) || delSet.has(edge.target)) continue;
          const oldSlot = edge.data?.slot;
          if (oldSlot !== 'first_frame' && oldSlot !== 'last_frame') continue;
          const srcNd = state.nodes.find((n) => n.id === edge.source);
          const dstNd = state.nodes.find((n) => n.id === edge.target);
          const dstRt = dstNd ? rtMap[dstNd.id] : undefined;
          const dstStatus = dstRt?.status;
          const dstBusyOrLocked =
            Boolean(dstRt?.lockedByAgent) ||
            dstStatus === 'generating' ||
            dstStatus === 'queued' ||
            dstStatus === 'planning';
          if (
            dstNd &&
            dstNd.type === 'mediaNode' &&
            dstNd.data.modality === 'video' &&
            !dstNd.data.locked &&
            !dstBusyOrLocked
          ) {
            const pKey = oldSlot === 'first_frame' ? 'first_frame_url' : 'last_frame_url';
            const curVal = dstNd.data.params?.[pKey];
            const srcOut = srcNd && srcNd.type === 'mediaNode' ? srcNd.data.output : undefined;
            const candUrls = new Set(
              [srcOut?.url, srcOut?.last_frame_url, srcOut?.thumbnail_url].filter(Boolean),
            );
            if (typeof curVal === 'string' && (!candUrls.size || candUrls.has(curVal))) {
              const nextP = { ...(dstNd.data.params ?? {}) };
              delete nextP[pKey];
              dstNd.data.params = nextP;
              mutatedTargetNodeIds.add(dstNd.id);
            }
          }
        }
        state.nodes = state.nodes.filter((n) => !delSet.has(n.id));
        for (const nd of state.nodes) {
          if (nd.type === 'groupNode' && nd.data.memberNodeIds?.length) {
            nd.data.memberNodeIds = nd.data.memberNodeIds.filter((id) => !delSet.has(id));
          }
        }
        state.edges = state.edges.filter((e) => !delSet.has(e.source) && !delSet.has(e.target));
      });
      for (const gid of deletedGroupIds) {
        abortGroupWave(canvasId, gid);
      }
      if (deletableIds.length > 0) {
        useRuntimeStore.getState().pruneDeletedNodes(deletableIds);
        const audioStore = useAudioPlaybackStore.getState();
        for (const nid of deletableIds) {
          audioStore.stopIfNode(nid);
        }
      }
      if (blockedByLock && nodeIds.length > 0) {
        useRuntimeStore
          .getState()
          .showToast(
            deletableIds.length > 0
              ? '部分节点已锁定或正在由 Agent 操作，已跳过删除'
              : '节点已锁定或正在由 Agent 操作，暂不可删除',
            'warning',
          );
      }
      if (canvasId) {
        const uniqueDelIds = Array.from(new Set(deletableIds));
        if (uniqueDelIds.length === 1) {
          const singleId = uniqueDelIds[0];
          void enqueueNodeMutation(singleId, () => deleteCanvasNodeApi(canvasId, singleId, true));
        } else if (uniqueDelIds.length > 1) {
          void enqueueBatchNodeMutation(uniqueDelIds, () =>
            batchDeleteCanvasNodesApi(canvasId, uniqueDelIds, true),
          );
        }
        for (const targetId of mutatedTargetNodeIds) {
          const committed = get().nodes.find((n) => n.id === targetId);
          if (committed && committed.type === 'mediaNode') {
            const d = committed.data;
            void enqueueNodeMutation(targetId, () =>
              updateCanvasNodeApi(canvasId, targetId, {
                config: { params: d.params ?? {} },
              }),
            );
          }
        }
      }
    },

    removeNodesAndEdges: (nodeIds, edgeIds) => {
      if (!get().canEditActiveCanvas) return;
      const canvasId = get().activeCanvasId;
      const curNodes = get().nodes;
      const curEdges = get().edges;
      const rtMap = useRuntimeStore.getState().nodeRuntime;

      const deletableIds: string[] = [];
      const deletedGroupIds: string[] = [];
      let blockedNodeByLock = false;
      for (const nid of nodeIds) {
        const nd = curNodes.find((n) => n.id === nid);
        if (!nd) continue;
        if (('locked' in nd.data && nd.data.locked) || Boolean(rtMap[nid]?.lockedByAgent)) {
          blockedNodeByLock = true;
          continue;
        }
        deletableIds.push(nid);
        if (nd.type === 'groupNode') {
          deletedGroupIds.push(nid);
        }
        if (nd.type === 'groupNode' && nd.data.memberNodeIds?.length) {
          for (const mid of nd.data.memberNodeIds) {
            const memberNode = curNodes.find((x) => x.id === mid);
            if (
              (memberNode && 'locked' in memberNode.data && memberNode.data.locked) ||
              Boolean(rtMap[mid]?.lockedByAgent)
            ) {
              blockedNodeByLock = true;
              continue;
            }
            deletableIds.push(mid);
          }
        }
      }

      const uniqueDeletableNodeIds = Array.from(new Set(deletableIds));
      const delNodeSet = new Set(uniqueDeletableNodeIds);

      const deletableEdges: LumenEdge[] = [];
      let blockedEdgeByLock = false;
      const seenEdgeIds = new Set<string>();
      for (const eid of edgeIds) {
        if (!eid || seenEdgeIds.has(eid)) continue;
        seenEdgeIds.add(eid);
        const existingEdge = curEdges.find((e) => e.id === eid);
        if (!existingEdge) continue;
        // Edges connected to a deleted node are cascade-deleted with the node
        if (delNodeSet.has(existingEdge.source) || delNodeSet.has(existingEdge.target)) {
          continue;
        }
        const existingDst = curNodes.find((n) => n.id === existingEdge.target);
        const dstRt = rtMap[existingEdge.target];
        const dstStatus = dstRt?.status;
        if (
          existingDst &&
          existingDst.type === 'mediaNode' &&
          (existingDst.data.locked ||
            Boolean(dstRt?.lockedByAgent) ||
            dstStatus === 'generating' ||
            dstStatus === 'queued' ||
            dstStatus === 'planning')
        ) {
          blockedEdgeByLock = true;
          continue;
        }
        deletableEdges.push(existingEdge);
      }

      if (uniqueDeletableNodeIds.length === 0 && deletableEdges.length === 0) {
        if (blockedNodeByLock && nodeIds.length > 0) {
          useRuntimeStore
            .getState()
            .showToast('节点已锁定或正在由 Agent 操作，暂不可删除', 'warning');
        } else if (blockedEdgeByLock && edgeIds.length > 0) {
          useRuntimeStore
            .getState()
            .showToast('目标节点已锁定或正在生成中，无法断开输入连线', 'warning');
        }
        return;
      }

      const delEdgeSet = new Set(deletableEdges.map((e) => e.id));
      const mutatedTargetNodeIds = new Set<string>();

      set((state) => {
        const edgesRemovingFrames: LumenEdge[] = [...deletableEdges];
        if (delNodeSet.size > 0) {
          for (const edge of state.edges) {
            if (
              delNodeSet.has(edge.source) &&
              !delNodeSet.has(edge.target) &&
              !delEdgeSet.has(edge.id)
            ) {
              edgesRemovingFrames.push(edge);
            }
          }
        }
        for (const targetEdge of edgesRemovingFrames) {
          const oldSlot = targetEdge.data?.slot;
          if (oldSlot === 'first_frame' || oldSlot === 'last_frame') {
            const srcNd = state.nodes.find((n) => n.id === targetEdge.source);
            const dstNd = state.nodes.find((n) => n.id === targetEdge.target);
            const dstRt = dstNd ? rtMap[dstNd.id] : undefined;
            const dstStatus = dstRt?.status;
            const dstBusyOrLocked =
              Boolean(dstRt?.lockedByAgent) ||
              dstStatus === 'generating' ||
              dstStatus === 'queued' ||
              dstStatus === 'planning';
            if (
              dstNd &&
              dstNd.type === 'mediaNode' &&
              dstNd.data.modality === 'video' &&
              !dstNd.data.locked &&
              !dstBusyOrLocked
            ) {
              const pKey = oldSlot === 'first_frame' ? 'first_frame_url' : 'last_frame_url';
              const curVal = dstNd.data.params?.[pKey];
              const srcOut = srcNd && srcNd.type === 'mediaNode' ? srcNd.data.output : undefined;
              const candUrls = new Set(
                [srcOut?.url, srcOut?.last_frame_url, srcOut?.thumbnail_url].filter(Boolean),
              );
              if (typeof curVal === 'string' && (!candUrls.size || candUrls.has(curVal))) {
                const nextP = { ...(dstNd.data.params ?? {}) };
                delete nextP[pKey];
                dstNd.data.params = nextP;
                mutatedTargetNodeIds.add(dstNd.id);
              }
            }
          }
        }
        if (delNodeSet.size > 0) {
          state.nodes = state.nodes.filter((n) => !delNodeSet.has(n.id));
          for (const nd of state.nodes) {
            if (nd.type === 'groupNode' && nd.data.memberNodeIds?.length) {
              nd.data.memberNodeIds = nd.data.memberNodeIds.filter((id) => !delNodeSet.has(id));
            }
          }
        }
        state.edges = state.edges.filter(
          (e) =>
            !delEdgeSet.has(e.id) && !delNodeSet.has(e.source) && !delNodeSet.has(e.target),
        );
      });

      for (const gid of deletedGroupIds) {
        abortGroupWave(canvasId, gid);
      }
      if (uniqueDeletableNodeIds.length > 0) {
        useRuntimeStore.getState().pruneDeletedNodes(uniqueDeletableNodeIds);
        const audioStore = useAudioPlaybackStore.getState();
        for (const nid of uniqueDeletableNodeIds) {
          audioStore.stopIfNode(nid);
        }
      }
      if (blockedNodeByLock) {
        useRuntimeStore
          .getState()
          .showToast('部分节点已锁定或正在由 Agent 操作，已跳过删除', 'warning');
      } else if (blockedEdgeByLock) {
        useRuntimeStore
          .getState()
          .showToast('部分目标节点已锁定或正在生成中，无法断开输入连线', 'warning');
      }
      if (canvasId) {
        if (uniqueDeletableNodeIds.length === 1) {
          const singleId = uniqueDeletableNodeIds[0];
          void enqueueNodeMutation(singleId, () => deleteCanvasNodeApi(canvasId, singleId, true));
        } else if (uniqueDeletableNodeIds.length > 1) {
          void enqueueBatchNodeMutation(uniqueDeletableNodeIds, () =>
            batchDeleteCanvasNodesApi(canvasId, uniqueDeletableNodeIds, true),
          );
        }
        for (const ed of deletableEdges) {
          // The delete transaction must snapshot incident edges before removing them.
          if (uniqueDeletableNodeIds.includes(ed.source) || uniqueDeletableNodeIds.includes(ed.target)) continue;
          void enqueueNodeMutation(ed.target, () => deleteCanvasEdgeApi(canvasId, ed.id));
        }
        for (const targetId of mutatedTargetNodeIds) {
          const committed = get().nodes.find((n) => n.id === targetId);
          if (committed && committed.type === 'mediaNode') {
            const d = committed.data;
            void enqueueNodeMutation(targetId, () =>
              updateCanvasNodeApi(canvasId, targetId, {
                config: { params: d.params ?? {} },
              }),
            );
          }
        }
      }
    },
  };
}
