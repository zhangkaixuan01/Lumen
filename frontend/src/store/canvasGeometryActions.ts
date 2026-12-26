import {
  batchUpdateCanvasNodesApi,
  type BatchNodeUpdateItem,
  fetchNodeVersionsApi,
  updateCanvasNodeApi,
} from '@/lib/api';
import { getSessionGeneration } from '@/store/useNavigationStore';
import type { MediaNodeData, NodeVersionItem } from '@/types/canvas';
import { inFlightNodeVersionLoads } from './canvasSession';
import { type CanvasStoreState, type CanvasActionContext } from './canvasState';

type Actions = Pick<CanvasStoreState,
  | 'persistNodePosition'
  | 'persistNodeSize'
  | 'batchPersistNodeGeometry'
  | 'loadNodeVersions'
>;

export function createCanvasGeometryActions(context: CanvasActionContext): Actions {
  const {
    set,
    get,
    runWithoutTemporalHistory,
    enqueueNodeMutation,
    enqueueBatchNodeMutation,
    flushPendingNodeMutations,
  } = context;
  return {
    persistNodePosition: (nodeId, x, y) => {
      if (!get().canEditActiveCanvas) return;
      const canvasId = get().activeCanvasId;
      if (canvasId) {
        void enqueueNodeMutation(nodeId, () =>
          updateCanvasNodeApi(canvasId, nodeId, { position_x: x, position_y: y }),
        );
      }
    },

    persistNodeSize: (nodeId, width, height, opts) => {
      if (!get().canEditActiveCanvas) return;
      const existing = get().nodes.find((n) => n.id === nodeId);
      if (
        existing &&
        existing.type === 'mediaNode' &&
        existing.data.cardWidth === width &&
        existing.data.cardHeight === height
      ) {
        return;
      }
      const applySize = () => {
        set((state) => {
          const target = state.nodes.find((n) => n.id === nodeId);
          if (target && target.type === 'mediaNode') {
            target.data = { ...target.data, cardWidth: width, cardHeight: height };
          }
        });
      };
      if (opts?.recordHistory === false) {
        runWithoutTemporalHistory(applySize);
      } else {
        applySize();
      }
      const canvasId = get().activeCanvasId;
      if (canvasId) {
        void enqueueNodeMutation(nodeId, () =>
          updateCanvasNodeApi(canvasId, nodeId, { width, height }),
        );
      }
    },

    batchPersistNodeGeometry: (updates) => {
      if (!get().canEditActiveCanvas) return;
      const canvasId = get().activeCanvasId;
      if (!canvasId || !updates || updates.length === 0) return;

      const mergedById = new Map<string, BatchNodeUpdateItem>();
      for (const item of updates) {
        if (!item?.id) continue;
        const prev = mergedById.get(item.id);
        mergedById.set(item.id, {
          ...(prev ?? { id: item.id }),
          ...(item.position_x !== undefined ? { position_x: item.position_x } : {}),
          ...(item.position_y !== undefined ? { position_y: item.position_y } : {}),
          ...(item.width !== undefined ? { width: item.width } : {}),
          ...(item.height !== undefined ? { height: item.height } : {}),
        });
      }
      const batchItems = Array.from(mergedById.values());
      if (batchItems.length === 0) return;

      if (batchItems.length === 1) {
        const single = batchItems[0];
        const { id: nodeId, ...payload } = single;
        void enqueueNodeMutation(nodeId, () => updateCanvasNodeApi(canvasId, nodeId, payload));
        return;
      }

      const nodeIds = batchItems.map((b) => b.id);
      void enqueueBatchNodeMutation(nodeIds, () =>
        batchUpdateCanvasNodesApi(canvasId, batchItems),
      );
    },

    loadNodeVersions: async (nodeId) => {
      const canvasId = get().activeCanvasId;
      if (!canvasId || !nodeId) return [];
      const existingNode = get().nodes.find((n) => n.id === nodeId);
      if (!existingNode || existingNode.type !== 'mediaNode') return [];

      const cacheKey = `${canvasId}:${nodeId}`;
      const inflight = inFlightNodeVersionLoads.get(cacheKey);
      if (inflight) return inflight;

      const gen = getSessionGeneration();
      const req: Promise<NodeVersionItem[]> = (async () => {
        await flushPendingNodeMutations([nodeId]);
        if (gen !== getSessionGeneration() || get().activeCanvasId !== canvasId) {
          return [];
        }
        const res = await fetchNodeVersionsApi(canvasId, nodeId);
        const serverVersions = Array.isArray(res.versions) ? res.versions : [];
        let resultVersions = serverVersions;
        if (gen === getSessionGeneration() && get().activeCanvasId === canvasId) {
          runWithoutTemporalHistory(() => {
            set((state) => {
              if (state.activeCanvasId !== canvasId) return;
              const target = state.nodes.find((n) => n.id === nodeId);
              if (!target || target.type !== 'mediaNode') return;
              const prevOut = (target.data.output ?? {}) as Record<string, unknown>;
              const localVersions = Array.isArray(prevOut.versions)
                ? (prevOut.versions as NodeVersionItem[])
                : [];
              const seenServerVers = new Set<number>();
              let maxServerVer = 0;
              for (const sv of serverVersions) {
                const vNum = typeof sv.version === 'number' ? sv.version : 0;
                if (vNum > 0) seenServerVers.add(vNum);
                if (vNum > maxServerVer) maxServerVer = vNum;
              }
              const extraLocal = localVersions.filter(
                (v) => (v.version ?? 0) > maxServerVer && !seenServerVers.has(v.version),
              );
              const mergedVersions =
                extraLocal.length > 0 ? [...serverVersions, ...extraLocal] : serverVersions;
              const mergedMaxVer = mergedVersions.reduce(
                (acc, v) => Math.max(acc, v.version ?? 0),
                0,
              );
              resultVersions = mergedVersions;
              target.data.output = {
                ...prevOut,
                versions: mergedVersions,
                versions_trimmed: false,
                versions_count: mergedVersions.length,
                versions_max_version: mergedMaxVer,
                ...(typeof res.active_version === 'number' && prevOut.active_version === undefined
                  ? { active_version: res.active_version }
                  : {}),
              } as MediaNodeData['output'];
            });
          });
        }
        return resultVersions;
      })().finally(() => {
        if (inFlightNodeVersionLoads.get(cacheKey) === req) {
          inFlightNodeVersionLoads.delete(cacheKey);
        }
      });

      inFlightNodeVersionLoads.set(cacheKey, req);
      return req;
    },
  };
}
