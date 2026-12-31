import {
  createCanvasNodeApi,
  updateCanvasNodeApi,
} from '@/lib/api';
import { nodeSize } from '@/lib/flowGeometry';
import { resolveUniqueDefaultTitle, makeId } from './canvasMapping';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';

type Actions = Pick<CanvasStoreState,
  | 'groupSelectedNodes'
  | 'ungroupNode'
  | 'deleteGroupWithMembers'
  | 'detachNodeFromGroup'
  | 'persistGroupBounds'
>;

export function createCanvasGroupActions(context: CanvasActionContext): Actions {
  const { set, get, enqueueNodeMutation } = context;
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
        for (const edge of state.edges) {
          if (edge.selected) edge.selected = false;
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
      if (get().nodes.some((n) => n.id === groupId && n.type === 'groupNode')) {
        void get().removeNodes([groupId], 'ungroup');
      }
    },

    deleteGroupWithMembers: (groupId) => {
      if (get().nodes.some((n) => n.id === groupId && n.type === 'groupNode')) {
        void get().removeNodes([groupId], 'confirmed');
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
