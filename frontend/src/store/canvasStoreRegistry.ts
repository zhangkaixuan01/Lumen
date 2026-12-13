import type {
  AccessRole,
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
  loadFolderMemories: (folderId: string) => Promise<unknown>;
  syncActiveFolderMemoriesView: () => void;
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
}

export function getCanvasStoreState(): CanvasStoreAccessor | null {
  return canvasStoreGetter ? canvasStoreGetter() : null;
}
