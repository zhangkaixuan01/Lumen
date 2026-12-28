import type {
  AccessRole,
  CanvasMemoryItem,
  CanvasSettingsData,
  CanvasSummary,
  FolderItem,
  LumenNode,
  ProductionBibleData,
  SpaceType,
  ThreadItem,
} from '@/types/canvas';

export interface ActiveCanvasPermissionsPatch {
  canEdit?: boolean;
  accessRole?: AccessRole;
  ownerId?: string | null;
  ownerName?: string;
  pendingRequestId?: string | null;
  folderCanEdit?: boolean;
  folderAccessRole?: AccessRole;
  folderPendingRequestId?: string | null;
}

export interface CanvasStoreAccessor {
  canEditActiveCanvas?: boolean;
  activeCanvasId: string;
  activeSpaceType: SpaceType;
  activeFolderId: string | null;
  activeThreadId: string;
  threads: ThreadItem[];
  nodes: LumenNode[];
  canvases: CanvasSummary[];
  receptionOpen: boolean;
  canvasSettings: CanvasSettingsData;
  setActiveCanvasPermissions: (patch: ActiveCanvasPermissionsPatch) => void;
  setServerProductionBible: (bible: ProductionBibleData | null) => void;
  applyCanvasDeepLinkParams: (rawQuery: string) => void;
  resetCanvasStateOnly: () => void;
  syncActiveFolderFromWorkspace: (folder: FolderItem) => void;
  syncCanvasSharedPublic: (canvasId: string) => void;
  syncRenamedFolderCanvasOnly: (folderId: string, newName: string) => void;
  cleanupDeletedFolderCanvasOnly: (folderId: string) => void;
  loadFolderMemories: (folderId: string, read?: Promise<FolderItem>) => Promise<CanvasMemoryItem[]>;
  syncActiveFolderMemoriesView: () => void;
  openCanvasInWorkspace: (
    canvasId: string,
    folderContextOrOpts?:
      | { id: string; name: string }
      | { redirectOnDenied?: boolean; folderContext?: { id: string; name: string } | null }
      | null,
    opts?: { redirectOnDenied?: boolean },
  ) => Promise<void>;
  createAndOpenCanvas: (opts?: {
    title?: string;
    spaceType?: SpaceType;
    folderId?: string | null;
    folderName?: string | null;
    seedStarterNode?: boolean;
  }) => Promise<CanvasSummary>;
}

const REGISTRY_KEY = '__LUMEN_CANVAS_STORE_GETTER__';

function getRegistryHost(): Record<string, unknown> | null {
  return typeof globalThis !== 'undefined'
    ? (globalThis as unknown as Record<string, unknown>)
    : null;
}

let canvasStoreGetter: (() => CanvasStoreAccessor) | null = null;

/**
 * Registered once when the lazy `useCanvasStore` chunk evaluates.
 * Allows entry-chunk stores/modals (`useRuntimeStore`, `useNavigationStore`,
 * `RequestEditPermissionModal`, `UserAccountPopover`, `TeamMembersModal`,
 * `WorkspacePage`) to synchronously inspect/update loaded canvas state without
 * statically importing `useCanvasStore` (+ `zundo`, `immer`, `models`, `connectionValidator`).
 */
export function registerCanvasStoreAccessor(fn: () => CanvasStoreAccessor): void {
  canvasStoreGetter = fn;
  if (import.meta.env.DEV) {
    const host = getRegistryHost();
    if (host) host[REGISTRY_KEY] = fn;
  }
}

export function getCanvasStoreState(): CanvasStoreAccessor | null {
  if (canvasStoreGetter) return canvasStoreGetter();
  if (import.meta.env.DEV) {
    const host = getRegistryHost();
    const fallback = host?.[REGISTRY_KEY] as (() => CanvasStoreAccessor) | undefined;
    if (typeof fallback === 'function') return fallback();
  }
  return null;
}
