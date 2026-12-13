import { create, type StoreApi, type UseBoundStore } from 'zustand';
import { getOrCreateDevSingleton } from '@/store/devSingleton';

/**
 * Canvas-level manager for GroupNode topological wave execution (`FE-C-P0-4`).
 * Lifts BOTH `runningGroupIds` (reactive UI state) and `waveControllers` (AbortControllers)
 * out of individual `<GroupNode>` instances so viewport virtualization (`onlyRenderVisibleElements`)
 * unmounting/remounting an offscreen GroupNode never aborts an active wave or allows duplicate launches.
 */

const waveControllers = getOrCreateDevSingleton(
  'groupWaveManager:waveControllers',
  () => new Map<string, AbortController>(),
);

export function makeGroupWaveKey(canvasId: string, groupId: string): string {
  return `${canvasId || ''}:${groupId}`;
}

interface GroupWaveStoreState {
  runningGroupIds: Record<string, true>;
  startGroupWave: (canvasId: string, groupId: string) => AbortController;
  finishGroupWave: (
    canvasId: string,
    groupId: string,
    controller?: AbortController,
  ) => void;
  abortGroupWave: (canvasId: string, groupId: string) => void;
  abortAllWavesForCanvas: (canvasId: string) => void;
  isGroupWaveRunning: (canvasId: string, groupId: string) => boolean;
}

export const useGroupWaveStore: UseBoundStore<StoreApi<GroupWaveStoreState>> =
  getOrCreateDevSingleton('useGroupWaveStore', () =>
    create<GroupWaveStoreState>()((set, get) => ({
      runningGroupIds: {},

      startGroupWave: (canvasId, groupId) => {
        const key = makeGroupWaveKey(canvasId, groupId);
        const prev = waveControllers.get(key);
        if (prev) {
          prev.abort();
        }
        const controller = new AbortController();
        waveControllers.set(key, controller);
        set((state) => {
          if (state.runningGroupIds[key]) return state;
          return {
            runningGroupIds: {
              ...state.runningGroupIds,
              [key]: true,
            },
          };
        });
        return controller;
      },

      finishGroupWave: (canvasId, groupId, controller) => {
        const key = makeGroupWaveKey(canvasId, groupId);
        const current = waveControllers.get(key);
        if (controller && current && current !== controller) {
          return;
        }
        waveControllers.delete(key);
        set((state) => {
          if (!state.runningGroupIds[key]) return state;
          const next = { ...state.runningGroupIds };
          delete next[key];
          return { runningGroupIds: next };
        });
      },

      abortGroupWave: (canvasId, groupId) => {
        const key = makeGroupWaveKey(canvasId, groupId);
        const current = waveControllers.get(key);
        if (current) {
          current.abort();
          waveControllers.delete(key);
        }
        set((state) => {
          if (!state.runningGroupIds[key]) return state;
          const next = { ...state.runningGroupIds };
          delete next[key];
          return { runningGroupIds: next };
        });
      },

      abortAllWavesForCanvas: (canvasId) => {
        const prefix = `${canvasId || ''}:`;
        const removedKeys: string[] = [];
        for (const [key, ctrl] of Array.from(waveControllers.entries())) {
          if (!canvasId || key.startsWith(prefix)) {
            ctrl.abort();
            waveControllers.delete(key);
            removedKeys.push(key);
          }
        }
        set((state) => {
          let changed = false;
          const next = { ...state.runningGroupIds };
          for (const key of Object.keys(next)) {
            if (!canvasId || key.startsWith(prefix)) {
              delete next[key];
              changed = true;
            }
          }
          for (const key of removedKeys) {
            if (key in next) {
              delete next[key];
              changed = true;
            }
          }
          return changed ? { runningGroupIds: next } : state;
        });
      },

      isGroupWaveRunning: (canvasId, groupId) => {
        const key = makeGroupWaveKey(canvasId, groupId);
        return Boolean(get().runningGroupIds[key]);
      },
    })),
  );

export function startGroupWave(canvasId: string, groupId: string): AbortController {
  return useGroupWaveStore.getState().startGroupWave(canvasId, groupId);
}

export function finishGroupWave(
  canvasId: string,
  groupId: string,
  controller?: AbortController,
): void {
  useGroupWaveStore.getState().finishGroupWave(canvasId, groupId, controller);
}

export function abortGroupWave(canvasId: string, groupId: string): void {
  useGroupWaveStore.getState().abortGroupWave(canvasId, groupId);
}

export function abortAllWavesForCanvas(canvasId: string): void {
  useGroupWaveStore.getState().abortAllWavesForCanvas(canvasId);
}

export function isGroupWaveRunning(canvasId: string, groupId: string): boolean {
  return useGroupWaveStore.getState().isGroupWaveRunning(canvasId, groupId);
}
