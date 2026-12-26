import {
  batchDeleteCanvasNodesApi,
  createCanvasNodeApi,
  deleteCanvasNodeApi,
  updateCanvasNodeApi,
} from '@/lib/api';
import { abortGroupWave } from '@/lib/groupWaveManager';
import { nodeSize } from '@/lib/flowGeometry';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { resolveUniqueDefaultTitle, makeId } from './canvasMapping';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';

type Actions = Pick<CanvasStoreState,
  | 'groupSelectedNodes'
  | 'ungroupNode'
  | 'deleteGroupWithMembers'
  | 'arrangeGroupNodes'
  | 'detachNodeFromGroup'
  | 'persistGroupBounds'
>;

export function createCanvasGroupActions(context: CanvasActionContext): Actions {
  const { set, get, enqueueNodeMutation, enqueueBatchNodeMutation } = context;
  return {
    groupSelectedNodes: (nodeIds, opts) => {
      if (!get().canEditActiveCanvas) return;
      const curNodes = get().nodes;
      const alreadyGrouped = new Set<string>();
      for (const nd of curNodes) {
        if (nd.type === 'groupNode' && nd.data.memberNodeIds) {
          for (const mid of nd.data.memberNodeIds) {
            alreadyGrouped.add(mid);
          }
        }
      }

      // Nodes that already belong to any group never participate in grouping with other nodes
      const targets = curNodes.filter(
        (n) =>
          nodeIds.includes(n.id) &&
          !n.hidden &&
          !alreadyGrouped.has(n.id) &&
          n.type === 'mediaNode',
      );
      const minCount = opts?.allowSingle ? 1 : 2;
      if (targets.length < minCount) return;

      const memberIds = targets.map((n) => n.id);
      const minX = Math.min(...targets.map((n) => n.position.x)) - 20;
      const minY = Math.min(...targets.map((n) => n.position.y)) - 38;
      const maxX =
        Math.max(...targets.map((n) => n.position.x + nodeSize(n).width)) + 20;
      const maxY =
        Math.max(...targets.map((n) => n.position.y + nodeSize(n).height)) + 20;
      const width = Math.max(360, maxX - minX);
      const height = Math.max(290, maxY - minY);
      const groupId = makeId('nod_grp');
      const rawGroupTitle = opts?.title?.trim() || '新建组';
      const groupTitle = resolveUniqueDefaultTitle(curNodes, rawGroupTitle);
      const groupColor = opts?.color || 'slate';
      const canvasId = get().activeCanvasId;

      set((state) => {
        for (const nd of state.nodes) {
          if (nd.selected) {
            nd.selected = false;
          }
        }
        state.nodes.unshift({
          id: groupId,
          type: 'groupNode',
          position: { x: minX, y: minY },
          selected: true,
          style: { width, height, zIndex: -1 },
          data: {
            title: groupTitle,
            color: groupColor,
            memberNodeIds: memberIds,
          },
        });
      });

      if (canvasId) {
        void enqueueNodeMutation(groupId, () =>
          createCanvasNodeApi(canvasId, {
            id: groupId,
            node_type: 'text',
            title: groupTitle,
            position_x: minX,
            position_y: minY,
            width,
            height,
            config: {
              is_group: true,
              group_color: groupColor,
              member_node_ids: memberIds,
            },
          }),
        );
      }
    },

    ungroupNode: (groupId) => {
      if (!get().canEditActiveCanvas) return;
      const canvasId = get().activeCanvasId;
      const grp = get().nodes.find((n) => n.id === groupId);
      if (!grp || grp.type !== 'groupNode') return;
      const memberSet = new Set(grp.data.memberNodeIds ?? []);

      set((state) => {
        state.nodes = state.nodes.filter((n) => n.id !== groupId);
        for (const nd of state.nodes) {
          if (memberSet.has(nd.id)) {
            nd.selected = false;
          }
        }
      });

      abortGroupWave(canvasId, groupId);

      if (canvasId) {
        void enqueueNodeMutation(groupId, () => deleteCanvasNodeApi(canvasId, groupId, true));
      }
    },

    deleteGroupWithMembers: (groupId) => {
      if (!get().canEditActiveCanvas) return;
      const canvasId = get().activeCanvasId;
      const curNodes = get().nodes;
      const grp = curNodes.find((n) => n.id === groupId);
      if (!grp || grp.type !== 'groupNode') return;

      let memberIds = grp.data.memberNodeIds ?? [];
      if (memberIds.length === 0) {
        const gw = Number(grp.style?.width ?? 560);
        const gh = Number(grp.style?.height ?? 340);
        memberIds = curNodes
          .filter(
            (n) =>
              n.id !== groupId &&
              n.type !== 'groupNode' &&
              !n.hidden &&
              n.position.x >= grp.position.x - 20 &&
              n.position.x <= grp.position.x + gw &&
              n.position.y >= grp.position.y - 20 &&
              n.position.y <= grp.position.y + gh,
          )
          .map((n) => n.id);
      }

      const rtMap = useRuntimeStore.getState().nodeRuntime;
      const unlockedMemberIds: string[] = [];
      let blockedByLock = false;
      for (const mid of memberIds) {
        const memberNode = curNodes.find((x) => x.id === mid);
        if (
          (memberNode && 'locked' in memberNode.data && memberNode.data.locked) ||
          Boolean(rtMap[mid]?.lockedByAgent)
        ) {
          blockedByLock = true;
          continue;
        }
        unlockedMemberIds.push(mid);
      }

      const delSet = new Set<string>([groupId, ...unlockedMemberIds]);

      set((state) => {
        state.nodes = state.nodes.filter((n) => !delSet.has(n.id));
        for (const nd of state.nodes) {
          if (nd.type === 'groupNode' && nd.data.memberNodeIds?.length) {
            nd.data.memberNodeIds = nd.data.memberNodeIds.filter((id) => !delSet.has(id));
          }
        }
        state.edges = state.edges.filter((e) => !delSet.has(e.source) && !delSet.has(e.target));
      });
      const delIds = Array.from(delSet);
      abortGroupWave(canvasId, groupId);
      useRuntimeStore.getState().pruneDeletedNodes(delIds);
      const audioStore = useAudioPlaybackStore.getState();
      for (const nid of delIds) {
        audioStore.stopIfNode(nid);
      }
      if (blockedByLock) {
        useRuntimeStore
          .getState()
          .showToast('节点已锁定或正在由 Agent 操作，暂不可删除', 'warning');
      }

      if (canvasId) {
        if (delIds.length === 1) {
          const singleId = delIds[0];
          void enqueueNodeMutation(singleId, () => deleteCanvasNodeApi(canvasId, singleId, true));
        } else if (delIds.length > 1) {
          void enqueueBatchNodeMutation(delIds, () =>
            batchDeleteCanvasNodesApi(canvasId, delIds, true),
          );
        }
      }
    },

    arrangeGroupNodes: (groupId) => {
      if (!get().canEditActiveCanvas) return;
      const curNodes = get().nodes;
      const grp = curNodes.find((n) => n.id === groupId);
      if (!grp || grp.type !== 'groupNode') return;
      const rtMap = useRuntimeStore.getState().nodeRuntime;
      const memberSet = new Set(grp.data.memberNodeIds ?? []);
      const members = curNodes
        .filter((n) => memberSet.has(n.id) && !n.hidden && n.type !== 'groupNode')
        .sort((a, b) =>
          Math.abs(a.position.y - b.position.y) > 80
            ? a.position.y - b.position.y
            : a.position.x - b.position.x,
        );
      if (members.length === 0) return;

      const movableMembers = members.filter(
        (m) => !(m.type === 'mediaNode' && (m.data.locked || Boolean(rtMap[m.id]?.lockedByAgent))),
      );
      if (movableMembers.length === 0) return;

      const cols = Math.max(1, Math.ceil(Math.sqrt(movableMembers.length)));
      const GAP_X = 36;
      const GAP_Y = 36;
      const PAD_X = 22;
      const PAD_TOP = 36;
      const PAD_BOTTOM = 20;

      const colWidths = new Array<number>(cols).fill(0);
      const rows = Math.ceil(movableMembers.length / cols);
      const rowHeights = new Array<number>(rows).fill(0);

      movableMembers.forEach((m, idx) => {
        const c = idx % cols;
        const r = Math.floor(idx / cols);
        const { width: mw, height: mh } = nodeSize(m);
        if (mw > colWidths[c]) colWidths[c] = mw;
        if (mh > rowHeights[r]) rowHeights[r] = mh;
      });

      const nextPosById = new Map<string, { x: number; y: number }>();
      movableMembers.forEach((m, idx) => {
        const c = idx % cols;
        const r = Math.floor(idx / cols);
        let offsetX = grp.position.x + PAD_X;
        for (let i = 0; i < c; i += 1) offsetX += colWidths[i] + GAP_X;
        let offsetY = grp.position.y + PAD_TOP;
        for (let j = 0; j < r; j += 1) offsetY += rowHeights[j] + GAP_Y;
        nextPosById.set(m.id, { x: Math.round(offsetX), y: Math.round(offsetY) });
      });

      let newGrpX = grp.position.x;
      let newGrpY = grp.position.y;
      let maxRight =
        grp.position.x +
        PAD_X * 2 +
        colWidths.reduce((s, w) => s + w, 0) +
        Math.max(0, cols - 1) * GAP_X;
      let maxBottom =
        grp.position.y +
        PAD_TOP +
        PAD_BOTTOM +
        rowHeights.reduce((s, h) => s + h, 0) +
        Math.max(0, rows - 1) * GAP_Y;

      for (const m of members) {
        const finalPos = nextPosById.get(m.id) ?? m.position;
        const { width: mw, height: mh } = nodeSize(m);
        newGrpX = Math.min(newGrpX, finalPos.x - PAD_X);
        newGrpY = Math.min(newGrpY, finalPos.y - PAD_TOP);
        maxRight = Math.max(maxRight, finalPos.x + mw + PAD_X);
        maxBottom = Math.max(maxBottom, finalPos.y + mh + PAD_BOTTOM);
      }

      const totalW = Math.max(360, Math.round(maxRight - newGrpX));
      const totalH = Math.max(290, Math.round(maxBottom - newGrpY));

      set((state) => {
        for (const nd of state.nodes) {
          if (nd.id === groupId && nd.type === 'groupNode') {
            nd.position = { x: Math.round(newGrpX), y: Math.round(newGrpY) };
            nd.style = { ...nd.style, width: totalW, height: totalH };
          } else {
            const p = nextPosById.get(nd.id);
            if (p) nd.position = p;
          }
        }
      });

      const canvasId = get().activeCanvasId;
      if (canvasId) {
        const roundedGrpX = Math.round(newGrpX);
        const roundedGrpY = Math.round(newGrpY);
        const geometryBatch: Array<{
          id: string;
          position_x?: number;
          position_y?: number;
          width?: number;
          height?: number;
        }> = [
          {
            id: groupId,
            position_x: roundedGrpX,
            position_y: roundedGrpY,
            width: totalW,
            height: totalH,
          },
        ];
        for (const [mid, pos] of nextPosById.entries()) {
          geometryBatch.push({
            id: mid,
            position_x: pos.x,
            position_y: pos.y,
          });
        }
        get().batchPersistNodeGeometry(geometryBatch);
      }
    },

    detachNodeFromGroup: (nodeId) => {
      if (!get().canEditActiveCanvas) return;
      const canvasId = get().activeCanvasId;
      const updatedGroups: { id: string; previous: string[]; members: string[] }[] = [];

      set((state) => {
        for (const nd of state.nodes) {
          if (nd.type === 'groupNode' && nd.data.memberNodeIds?.includes(nodeId)) {
            const previous = [...nd.data.memberNodeIds];
            nd.data.memberNodeIds = previous.filter((id) => id !== nodeId);
            updatedGroups.push({
              id: nd.id,
              previous,
              members: [...nd.data.memberNodeIds],
            });
          }
        }
      });

      if (canvasId) {
        for (const g of updatedGroups) {
          void enqueueNodeMutation(g.id, () =>
            updateCanvasNodeApi(canvasId, g.id, {
              config: { member_node_ids: g.members },
              expected: { config: { member_node_ids: g.previous } },
            }),
          );
        }
      }
    },

    persistGroupBounds: (groupId, x, y, width, height) => {
      if (!get().canEditActiveCanvas) return;
      set((state) => {
        const grp = state.nodes.find((n) => n.id === groupId);
        if (grp && grp.type === 'groupNode') {
          grp.position = { x, y };
          grp.style = { ...grp.style, width, height };
        }
      });
      const canvasId = get().activeCanvasId;
      if (canvasId) {
        void enqueueNodeMutation(groupId, () =>
          updateCanvasNodeApi(canvasId, groupId, {
            position_x: x,
            position_y: y,
            width,
            height,
          }),
        );
      }
    },
  };
}
