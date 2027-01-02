import type { RemovalIntent } from './canvasDeletion';
import type { Connection, EdgeChange, NodeChange } from '@xyflow/react';
import { type StateCreator } from 'zustand';
import { type EdgeSlotKind } from '@/lib/connectionValidator';
import { type AppView } from '@/store/useNavigationStore';
import type {
  AccessRole,
  CanvasCommentItem,
  CanvasMemoryItem,
  CanvasSettingsData,
  CanvasSummary,
  CharacterCardItem,
  FolderItem,
  GroupNodeData,
  LumenEdge,
  LumenEdgeData,
  LumenMediaNode,
  LumenNode,
  MediaNodeData,
  NodeModality,
  NodeVersionItem,
  ProductionBibleData,
  SpaceType,
  ThreadItem,
  WorkflowTemplateItem,
} from '@/types/canvas';
import type { TemporalState } from 'zundo';

export type MemoryListUpdater =
  | CanvasMemoryItem[]
  | ((prev: CanvasMemoryItem[]) => CanvasMemoryItem[]);

export interface CanvasStoreState {
  currentView: AppView;
  sharedCanvasId: string;

  workspaceSpace: SpaceType;
  workspaceFolder: { id: string; name: string } | null;

  activeSpaceType: SpaceType;
  activeFolderId: string | null;
  activeFolderName: string | null;
  folderMemoriesById: Record<string, CanvasMemoryItem[]>;
  activeFolderMemories: CanvasMemoryItem[];
  folderCharacterCards: CharacterCardItem[];
  canvasCharacterCards: CharacterCardItem[];
  canvases: CanvasSummary[];
  activeCanvasId: string;
  openingCanvasId: string | null;
  canEditActiveCanvas: boolean;
  activeCanvasAccessRole: AccessRole;
  activeCanvasOwnerId: string | null;
  activeCanvasOwnerName: string;
  activeCanvasPendingRequestId: string | null;
  activeFolderCanEdit: boolean;
  activeFolderAccessRole: AccessRole;
  activeFolderPendingRequestId: string | null;
  activeThreadId: string;
  threads: ThreadItem[];
  canvasSettings: CanvasSettingsData;
  receptionOpen: boolean;

  setActiveCanvasPermissions: (patch: {
    canEdit?: boolean;
    accessRole?: AccessRole;
    ownerId?: string | null;
    ownerName?: string;
    pendingRequestId?: string | null;
    folderCanEdit?: boolean;
    folderAccessRole?: AccessRole;
    folderPendingRequestId?: string | null;
  }) => void;

  nodes: LumenNode[];
  edges: LumenEdge[];
  graphMetaVersion: number;
  incomingEdgesByTarget: Record<string, LumenEdge[]>;
  unresolvedCommentCountByNodeId: Record<string, number>;
  clipboardNodes: LumenMediaNode[];
  clipboardEdges: {
    source: string;
    target: string;
    sourceHandle?: string | null;
    targetHandle?: string | null;
    data?: LumenEdgeData;
  }[];
  clipboardPasteCount: number;

  enterAuth: (mode?: 'login' | 'register') => void;
  enterWorkspace: (opts?: { space?: SpaceType; folder?: { id: string; name: string } | null }) => void;
  enterAudit: () => void;
  enterAdminEvals: (query?: string) => void;
  enterSharedCanvas: (canvasId: string) => void;
  goHome: () => void;
  setWorkspaceSpace: (space: SpaceType) => void;
  setWorkspaceFolder: (folder: { id: string; name: string } | null) => void;
  setReceptionOpen: (open: boolean, opts?: { persist?: boolean }) => void;
  setActiveThreadId: (threadId: string) => void;
  createNewThreadInActiveCanvas: () => Promise<ThreadItem | null>;
  updateThreadTitle: (threadId: string, title: string) => void;
  applyServerCanvasRename: (payload: {
    canvasId: string;
    title?: string | null;
    threadId?: string | null;
    threadTitle?: string | null;
  }) => void;
  renameThreadInActiveCanvas: (threadId: string, newTitle: string) => Promise<void>;
  deleteThreadInActiveCanvas: (threadId: string) => Promise<void>;

  loadScopedCanvases: (spaceType: SpaceType, folderId: string | null) => Promise<CanvasSummary[]>;
  openCanvasInWorkspace: (
    canvasId: string,
    folderContextOrOpts?:
      | { id: string; name: string }
      | { redirectOnDenied?: boolean; folderContext?: { id: string; name: string } | null }
      | null,
    opts?: { redirectOnDenied?: boolean },
  ) => Promise<void>;
  applyCanvasDeepLinkParams: (rawQuery: string) => void;
  resetCanvasSession: (opts?: { preserveView?: boolean }) => void;
  createAndOpenCanvas: (opts?: {
    title?: string;
    spaceType?: SpaceType;
    folderId?: string | null;
    folderName?: string | null;
    seedStarterNode?: boolean;
  }) => Promise<CanvasSummary>;
  selectCanvas: (canvasId: string) => Promise<void>;
  switchToProject: (project: { id: string; name: string; can_edit?: boolean }) => Promise<void>;
  createProjectAndOpenCanvas: (opts?: { name?: string; spaceType?: SpaceType }) => Promise<void>;
  createSiblingCanvasInCurrentScope: () => Promise<void>;
  renameCurrentHeaderEntity: (newName: string) => Promise<void>;
  syncRenamedFolder: (folderId: string, newName: string) => void;
  cleanupDeletedFolder: (folderId: string) => void;
  updateCanvasSettings: (
    patchOrUpdater:
      | Partial<CanvasSettingsData>
      | ((prev: CanvasSettingsData) => Partial<CanvasSettingsData>),
    specs?: {
      expected: ProductionBibleData | null;
      keys?: string[];
      onApplied?: (before: ProductionBibleData, effective: ProductionBibleData) => void;
    },
  ) => Promise<boolean>;
  updateCanvasMemories: (
    nextOrUpdater: MemoryListUpdater,
    targetCanvasId?: string,
  ) => Promise<void>;
  loadFolderMemories: (folderId: string, read?: Promise<FolderItem>) => Promise<CanvasMemoryItem[]>;
  updateActiveFolderMemories: (
    folderId: string,
    nextOrUpdater: MemoryListUpdater,
  ) => Promise<void>;
  loadFolderCharacterCards: (folderId: string) => Promise<CharacterCardItem[]>;
  saveFolderCharacterCards: (
    folderId: string,
    items: CharacterCardItem[],
  ) => Promise<CharacterCardItem[]>;
  loadCanvasCharacterCards: (canvasId?: string) => Promise<CharacterCardItem[]>;
  saveCanvasCharacterCards: (
    items: CharacterCardItem[],
    canvasId?: string,
  ) => Promise<CharacterCardItem[]>;
  setServerCharacterCards: (
    items: CharacterCardItem[],
    scope?: 'canvas' | 'folder',
    opts?: { fromReconcile?: boolean },
  ) => void;
  setServerComments: (items: CanvasCommentItem[]) => void;
  syncUnresolvedCommentCounts: () => void;
  setServerProductionBible: (bible: ProductionBibleData | null | undefined) => void;

  onNodesChange: (changes: NodeChange<LumenNode>[]) => void;
  onEdgesChange: (changes: EdgeChange<LumenEdge>[]) => void;
  onConnect: (connection: Connection, edgeMeta?: Record<string, unknown>) => boolean;
  reconnectEdge: (oldEdge: LumenEdge, newConnection: Connection) => boolean;
  updateEdgeSlot: (edgeId: string, nextSlot: EdgeSlotKind) => boolean;
  persistNodePosition: (nodeId: string, x: number, y: number) => void;
  persistNodeSize: (
    nodeId: string,
    width: number,
    height: number,
    opts?: { recordHistory?: boolean },
  ) => void;
  batchPersistNodeGeometry: (
    updates: Array<{
      id: string;
      position_x?: number;
      position_y?: number;
      width?: number;
      height?: number;
    }>,
  ) => void;
  loadNodeVersions: (nodeId: string) => Promise<NodeVersionItem[]>;

  insertAssets: (items: import('@/types/canvas').AssetItem[], center: { x: number; y: number }) => string[];
  addNode: (
    modality: NodeModality,
    position?: { x: number; y: number },
    initialPatch?: Partial<MediaNodeData>,
    importNodeId?: string,
  ) => string;
  branchDownstreamNode: (
    sourceNodeId: string,
    modality: NodeModality,
    edgeMeta?: Record<string, unknown>,
    extraPatch?: Partial<MediaNodeData>,
  ) => string;
  branchUpstreamNode: (targetNodeId: string, modality: NodeModality) => string;
  fanInDownstreamNode: (sourceNodeIds: string[], modality: NodeModality) => string;
  updateGroupData: (nodeId: string, patch: Partial<GroupNodeData>) => void;
  duplicateNode: (nodeId: string) => string | null;
  splitVersionToNewNode: (nodeId: string, versionItem: NodeVersionItem) => string | null;
  switchNodeActiveVersion: (nodeId: string, versionNumber: number) => Promise<boolean>;
  hasPendingNodeMutation: (nodeId: string) => boolean;
  updateNodeData: (
    nodeId: string,
    patch: Partial<MediaNodeData>,
    persist?: boolean,
    options?: Pick<EnqueueMutationOptions, 'rethrow'>,
  ) => Promise<void>;
  upsertServerNodesAndEdges: (
    rawNodes: Record<string, unknown>[],
    rawEdges: Record<string, unknown>[],
  ) => void;
  applyServerRemovals: (nodeIds: string[], edgeIds: string[]) => void;
  removeEdge: (edgeId: string) => void;
  removeNodes: (nodeIds: string[], intent?: RemovalIntent) => Promise<boolean>;
  removeNodesAndEdges: (nodeIds: string[], edgeIds: string[], intent?: RemovalIntent) => Promise<boolean>;
  groupSelectedNodes: (
    nodeIds: string[],
    opts?: { title?: string; color?: string; allowSingle?: boolean },
  ) => void;
  ungroupNode: (groupId: string) => void;
  deleteGroupWithMembers: (groupId: string) => void;
  arrangeGroupNodes: (groupId: string) => void;
  detachNodeFromGroup: (nodeId: string) => void;
  persistGroupBounds: (
    groupId: string,
    x: number,
    y: number,
    width: number,
    height: number,
  ) => void;
  applyWorkflowTemplate: (
    template: WorkflowTemplateItem,
    centerPos: { x: number; y: number },
  ) => void;
  clipboardInternalPriority: boolean;
  copySelectedNodes: (opts?: { clearOsClipboard?: boolean }) => number;
  copyNodes: (nodeIds: string[], opts?: { clearOsClipboard?: boolean }) => number;
  pasteClipboardNodes: (position?: { x: number; y: number }) => string[];
  reviewCanvasLayout: (nodes: LumenNode[]) => boolean;
  confirmLayout: (review: import('./canvasLayoutActions').LayoutReview) => boolean;
}

export interface EnqueueMutationOptions {
  rethrow?: boolean;
  canvasId?: string;
}

type CanvasCreator = StateCreator<CanvasStoreState, [['zustand/immer', never]]>;
type QueueMutation<Id> = (id: Id, task: () => Promise<unknown>, opts?: EnqueueMutationOptions) => Promise<void>;

export interface CanvasActionContext {
  set: Parameters<CanvasCreator>[0];
  get: Parameters<CanvasCreator>[1];
  getHistory: () => TemporalState<Pick<CanvasStoreState, 'nodes' | 'edges'>>;
  runWithoutTemporalHistory: (fn: () => void) => void;
  enqueueNodeMutation: QueueMutation<string>;
  enqueueBatchNodeMutation: QueueMutation<string[]>;
  hasPendingNodeMutation: (nodeId: string) => boolean;
  flushPendingNodeMutations: (nodeIds?: string[]) => Promise<void>;
  connectBranch: (connect: () => void) => void;
}
