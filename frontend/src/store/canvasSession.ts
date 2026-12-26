import { getOrCreateDevSingleton } from '@/store/devSingleton';
import { bumpNavigationSeq, getSessionGeneration } from '@/store/useNavigationStore';
import type {
  CanvasMemoryItem,
  CanvasSettingsData,
  CharacterCardItem,
  NodeVersionItem,
} from '@/types/canvas';

export function dispatchFolderMemoriesUpdated(folderId: string, memories: CanvasMemoryItem[]): void {
  if (typeof window === 'undefined' || !folderId) return;
  window.dispatchEvent(
    new CustomEvent('lumen:folder-memories-updated', {
      detail: { folderId, memories },
    }),
  );
}

export const canvasModuleBag = getOrCreateDevSingleton('useCanvasStore:moduleBag', () => ({
  canvasEpoch: 0,
  nodePatchQueue: new Map<string, Promise<void>>(),
  nodeVersionSwitchSeq: new Map<string, number>(),
  folderMemSeq: {} as Record<string, number>,
  folderMemInFlight: {} as Record<string, number>,
  folderMemBaseline: {} as Record<string, CanvasMemoryItem[]>,
  folderMemBaselineSeq: {} as Record<string, number>,
  folderLoadSeq: {} as Record<string, number>,
  folderCacheLruOrder: [] as string[],
  folderMemQueue: new Map<string, Promise<void>>(),
  canvasSettingsSeq: {} as Record<string, number>,
  canvasSettingsInFlight: {} as Record<string, number>,
  canvasSettingsBaseline: {} as Record<string, CanvasSettingsData>,
  canvasSettingsBaselineSeq: {} as Record<string, number>,
  canvasCacheLruOrder: [] as string[],
  canvasSettingsQueue: new Map<string, Promise<void>>(),
  folderMemStateLruOrder: [] as string[],
  inFlightNodeVersionLoads: new Map<string, Promise<NodeVersionItem[]>>(),
  deletingThreadIds: new Set<string>(),
  folderCharCardSeq: {} as Record<string, number>,
  folderCharCardInFlight: {} as Record<string, number>,
  folderCharCardBaseline: {} as Record<string, CharacterCardItem[]>,
  folderCharCardBaselineSeq: {} as Record<string, number>,
  folderCharCardQueue: new Map<string, Promise<void>>(),
  canvasCharCardSeq: {} as Record<string, number>,
  canvasCharCardInFlight: {} as Record<string, number>,
  canvasCharCardBaseline: {} as Record<string, CharacterCardItem[]>,
  canvasCharCardBaselineSeq: {} as Record<string, number>,
  canvasCharCardQueue: new Map<string, Promise<void>>(),
  suppressGraphMetaBump: false,
  lastMutationErrorToastAt: 0,
  lastMutationReconcileAt: 0,
}));

export const nodeVersionSwitchSeq = (canvasModuleBag.nodeVersionSwitchSeq ??= new Map<string, number>());

export const {
  nodePatchQueue,
  folderMemSeq,
  folderMemInFlight,
  folderMemBaseline,
  folderMemBaselineSeq,
  folderLoadSeq,
  folderCacheLruOrder,
  folderMemQueue,
  canvasSettingsSeq,
  canvasSettingsInFlight,
  canvasSettingsBaseline,
  canvasSettingsBaselineSeq,
  canvasCacheLruOrder,
  canvasSettingsQueue,
  folderMemStateLruOrder,
  inFlightNodeVersionLoads,
  deletingThreadIds,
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
} = canvasModuleBag;

// A navigation attempt can fail without ever changing the active canvas.
export const getCanvasEpoch = () => canvasModuleBag.canvasEpoch ?? 0;

export const getCanvasSessionGeneration = getSessionGeneration;

export const bumpCanvasNavigationSeq = bumpNavigationSeq;

export function clearRecord(obj: Record<string, unknown>): void {
  for (const k of Object.keys(obj)) {
    delete obj[k];
  }
}

const MAX_SESSION_CACHE_ENTRIES = 20;

function touchLruOrder(
  order: string[],
  key: string,
  maxEntries: number,
  isProtected?: (k: string) => boolean,
): string[] {
  const existingIdx = order.indexOf(key);
  if (existingIdx >= 0) {
    order.splice(existingIdx, 1);
  }
  order.push(key);
  const evicted: string[] = [];
  let scanIdx = 0;
  while (order.length > maxEntries && scanIdx < order.length - 1) {
    const candidate = order[scanIdx];
    if (isProtected?.(candidate)) {
      scanIdx += 1;
      continue;
    }
    order.splice(scanIdx, 1);
    evicted.push(candidate);
  }
  return evicted;
}

export function touchFolderCacheLru(folderId: string): void {
  if (!folderId) return;
  const evicted = touchLruOrder(
    folderCacheLruOrder,
    folderId,
    MAX_SESSION_CACHE_ENTRIES,
    (id) => (folderMemInFlight[id] ?? 0) > 0 || (folderCharCardInFlight[id] ?? 0) > 0,
  );
  for (const oldId of evicted) {
    delete folderMemSeq[oldId];
    delete folderMemInFlight[oldId];
    delete folderMemBaseline[oldId];
    delete folderMemBaselineSeq[oldId];
    delete folderLoadSeq[oldId];
    delete folderCharCardSeq[oldId];
    delete folderCharCardInFlight[oldId];
    delete folderCharCardBaseline[oldId];
    delete folderCharCardBaselineSeq[oldId];
  }
}

export function touchCanvasCacheLru(canvasId: string): void {
  if (!canvasId) return;
  const evicted = touchLruOrder(
    canvasCacheLruOrder,
    canvasId,
    MAX_SESSION_CACHE_ENTRIES,
    (id) => (canvasSettingsInFlight[id] ?? 0) > 0 || (canvasCharCardInFlight[id] ?? 0) > 0,
  );
  for (const oldId of evicted) {
    delete canvasSettingsSeq[oldId];
    delete canvasSettingsInFlight[oldId];
    delete canvasSettingsBaseline[oldId];
    delete canvasSettingsBaselineSeq[oldId];
    delete canvasCharCardSeq[oldId];
    delete canvasCharCardInFlight[oldId];
    delete canvasCharCardBaseline[oldId];
    delete canvasCharCardBaselineSeq[oldId];
  }
}

export function setBoundedFolderMemories(
  map: Record<string, CanvasMemoryItem[]>,
  folderId: string,
  mems: CanvasMemoryItem[],
  activeFolderId: string | null,
): void {
  map[folderId] = mems;
  const evicted = touchLruOrder(
    folderMemStateLruOrder,
    folderId,
    MAX_SESSION_CACHE_ENTRIES,
    (id) => id === activeFolderId,
  );
  for (const oldId of evicted) {
    delete map[oldId];
  }
}

export function bumpFolderMemSeq(folderId: string, latestMems?: CanvasMemoryItem[]): void {
  if (!folderId) return;
  touchFolderCacheLru(folderId);
  const seq = (folderMemSeq[folderId] ?? 0) + 1;
  folderMemSeq[folderId] = seq;
  if (latestMems) {
    folderMemBaseline[folderId] = latestMems;
    folderMemBaselineSeq[folderId] = seq;
  }
}

export function normalizeCanvasSettings(raw?: Partial<CanvasSettingsData> | null): CanvasSettingsData {
  return {
    ...(raw ?? {}),
    memories: Array.isArray(raw?.memories) ? raw.memories : [],
    comments: Array.isArray(raw?.comments) ? raw.comments : [],
    production_bible: raw?.production_bible ?? undefined,
  };
}

export function bumpCanvasSettingsSeq(
  canvasId: string,
  latestSettings?: CanvasSettingsData,
): void {
  if (!canvasId) return;
  touchCanvasCacheLru(canvasId);
  const seq = (canvasSettingsSeq[canvasId] ?? 0) + 1;
  canvasSettingsSeq[canvasId] = seq;
  if (latestSettings) {
    canvasSettingsBaseline[canvasId] = normalizeCanvasSettings(latestSettings);
    canvasSettingsBaselineSeq[canvasId] = seq;
  }
}
