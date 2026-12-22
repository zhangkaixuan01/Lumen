import type { Connection, EdgeChange, NodeChange } from '@xyflow/react';
import { temporal } from 'zundo';
import {
  create,
  type StateCreator,
  type StoreApi,
  type StoreMutatorIdentifier,
} from 'zustand';
import { immer } from 'zustand/middleware/immer';
import {
  getAudioModelCapabilities,
  isSeedAudio15Model,
  NODE_MODEL_LISTS,
  resolveDefaultModelForTier,
  resolveSmartDefaultNodeModel,
  tryNormalizeNodeModel,
} from '@/config/models';
import {
  batchCanvasesApi,
  batchDeleteCanvasNodesApi,
  batchUpdateCanvasNodesApi,
  type BatchNodeUpdateItem,
  createCanvasApi,
  createCanvasEdgeApi,
  createCanvasNodeApi,
  createCanvasThreadApi,
  createFolderApi,
  deleteCanvasEdgeApi,
  deleteCanvasNodeApi,
  deleteCanvasThreadApi,
  fetchCanvasBootstrap,
  fetchCanvasCharacterCards,
  fetchCanvasDetail,
  fetchCanvases,
  fetchFolderCharacterCards,
  fetchFolderDetailApi,
  fetchNodeVersionsApi,
  renameFolderApi,
  type RuntimeSnapshotResponse,
  updateCanvasApi,
  updateCanvasCharacterCards,
  updateCanvasEdgeApi,
  updateCanvasNodeApi,
  updateCanvasThreadApi,
  updateFolderCharacterCards,
  updateFolderSettingsApi,
} from '@/lib/api';
import {
  type ConnectionValidationResult,
  type EdgeSlotKind,
  SEED_AUDIO_1_5_MODEL_ID,
  validateCanvasConnection,
} from '@/lib/connectionValidator';
import { abortAllWavesForCanvas, abortGroupWave } from '@/lib/groupWaveManager';
import { preloadCanvasStudioChunks } from '@/lib/preloadStudio';
import {
  sanitizeTemplateCharacterCard,
  sanitizeTemplateNodeParams,
} from '@/lib/templateSerializer';
import { findNonOverlappingPosition } from '@/lib/viewportGeometry';
import { addEdge, applyEdgeChanges, applyNodeChanges } from '@/lib/xyflowChanges';
import { registerCanvasStoreAccessor } from '@/store/canvasStoreRegistry';
import { getOrCreateDevSingleton, runDevSingletonOnce } from '@/store/devSingleton';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useAuthStore } from '@/store/useAuthStore';
import {
  type AppView,
  bumpNavigationSeq,
  getNavigationSeq,
  getSessionGeneration,
  useNavigationStore,
} from '@/store/useNavigationStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type {
  AccessRole,
  ApiEdgeRecord,
  ApiNodeRecord,
  CanvasCommentItem,
  CanvasMemoryItem,
  CanvasSettingsData,
  CanvasSummary,
  CharacterCardItem,
  FolderItem,
  GroupNodeData,
  LumenEdge,
  LumenEdgeData,
  LumenGroupNode,
  LumenMediaNode,
  LumenNode,
  MediaNodeData,
  NodeModality,
  NodeStatus,
  NodeVersionItem,
  PinColor,
  ProductionBibleData,
  SpaceType,
  TextCardColor,
  ThreadItem,
  WorkflowTemplateItem,
} from '@/types/canvas';

export function mergeActiveCharacterCards(
  folderCards: CharacterCardItem[] | undefined | null,
  canvasCards: CharacterCardItem[] | undefined | null,
): CharacterCardItem[] {
  const result: CharacterCardItem[] = [];
  const seenKeys = new Set<string>();
  // Canvas-level cards take precedence over project-shared cards with the same ID or name
  for (const c of canvasCards ?? []) {
    if (!c || !c.name?.trim()) continue;
    const key = c.name.trim().toLowerCase();
    if (seenKeys.has(key) || (c.id && seenKeys.has(`id:${c.id}`))) continue;
    seenKeys.add(key);
    if (c.id) seenKeys.add(`id:${c.id}`);
    result.push(c);
  }
  for (const c of folderCards ?? []) {
    if (!c || !c.name?.trim()) continue;
    const key = c.name.trim().toLowerCase();
    if (seenKeys.has(key) || (c.id && seenKeys.has(`id:${c.id}`))) continue;
    seenKeys.add(key);
    if (c.id) seenKeys.add(`id:${c.id}`);
    result.push(c);
  }
  return result;
}

const MODALITY_LABELS: Record<NodeModality, string> = {
  text: '文本',
  image: '图片',
  video: '视频',
  audio: '音频',
};

const AUTO_NUMBER_DEFAULT_TITLES = new Set([
  '图片',
  '视频',
  '文本',
  '音频',
  '新建组',
  'Image',
  'Video',
  'Text',
  'Audio',
]);

function resolveUniqueDefaultTitle(existingNodes: LumenNode[], rawTitle: string): string {
  const trimmed = rawTitle.trim();
  if (!AUTO_NUMBER_DEFAULT_TITLES.has(trimmed)) return trimmed;
  const existingTitles = new Set(
    existingNodes.map((n) => String(n.data?.title ?? '').trim()).filter(Boolean),
  );
  if (!existingTitles.has(trimmed)) return trimmed;
  let idx = 1;
  while (existingTitles.has(`${trimmed} ${idx}`)) {
    idx += 1;
  }
  return `${trimmed} ${idx}`;
}

function makeId(prefix: string): string {
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
}

function dispatchFolderMemoriesUpdated(folderId: string, memories: CanvasMemoryItem[]): void {
  if (typeof window === 'undefined' || !folderId) return;
  window.dispatchEvent(
    new CustomEvent('lumen:folder-memories-updated', {
      detail: { folderId, memories },
    }),
  );
}

function defaultModalityCardWidth(modality: NodeModality): number {
  if (modality === 'video' || modality === 'audio') return 336;
  if (modality === 'image') return 256;
  return 248;
}

function parseAspectRatioValue(rawRatio?: unknown): number | null {
  if (typeof rawRatio !== 'string') return null;
  const trimmed = rawRatio.trim();
  if (!trimmed) return null;
  const m = trimmed.match(/^(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)$/);
  if (!m) return null;
  const w = Number(m[1]);
  const h = Number(m[2]);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return null;
  return Math.min(4, Math.max(0.25, w / h));
}

function resolveNodeAspectRatioHint(
  node: LumenNode | undefined,
  fallbackRatio?: string | null,
): number | null {
  if (node && node.type === 'mediaNode') {
    const out = node.data.output;
    if (
      typeof out?.width === 'number' &&
      typeof out?.height === 'number' &&
      out.width > 0 &&
      out.height > 0
    ) {
      return Math.min(4, Math.max(0.25, out.width / out.height));
    }
    const fromOutRatio = parseAspectRatioValue(out?.ratio);
    if (fromOutRatio) return fromOutRatio;
    const fromParamRatio = parseAspectRatioValue(node.data.params?.ratio);
    if (fromParamRatio) return fromParamRatio;
  }
  return parseAspectRatioValue(fallbackRatio);
}

function resolveAspectAwareTargetDimensions(
  modality: NodeModality,
  aspectHint: number | null,
): { width: number; height: number } {
  if (modality === 'text') {
    return { width: 248, height: 240 };
  }
  if (modality === 'audio') {
    return { width: 336, height: 232 };
  }
  const defaultAspect = modality === 'video' ? 16 / 9 : 1;
  const aspect = aspectHint && Number.isFinite(aspectHint) && aspectHint > 0 ? aspectHint : defaultAspect;
  const width =
    modality === 'video'
      ? aspect < 0.8
        ? 256
        : 336
      : aspect >= 1.5
        ? 280
        : aspect <= 0.78
          ? 236
          : 256;
  const mediaHeight = Math.round(width / aspect);
  const chromeHeight = 88;
  const height = Math.min(540, Math.max(210, mediaHeight + chromeHeight));
  return { width, height };
}

type FindNonOverlappingWithSize = (
  basePos: { x: number; y: number },
  existingNodes: LumenNode[],
  indexOffset?: number,
  targetSize?: { width?: number; height?: number },
) => { x: number; y: number };

function findAspectAwareBranchPosition(
  basePos: { x: number; y: number },
  existingNodes: LumenNode[],
  targetSize: { width: number; height: number },
): { x: number; y: number } {
  const initial = (findNonOverlappingPosition as FindNonOverlappingWithSize)(
    basePos,
    existingNodes,
    0,
    targetSize,
  );
  if (findNonOverlappingPosition.length >= 4) {
    return initial;
  }
  const contentNodes = existingNodes.filter((n) => !n.hidden && n.type !== 'groupNode');
  const pad = 24;
  let candidate = initial;
  for (let attempt = 0; attempt < 18; attempt += 1) {
    const overlaps = contentNodes.some((n) => {
      const nw =
        n.measured?.width ??
        (n.type === 'mediaNode'
          ? (n.data.cardWidth ?? defaultModalityCardWidth(n.data.modality))
          : 280);
      const nh =
        n.measured?.height ??
        (n.type === 'mediaNode' ? (n.data.cardHeight ?? 250) : 250);
      return (
        candidate.x < n.position.x + nw + pad &&
        candidate.x + targetSize.width + pad > n.position.x &&
        candidate.y < n.position.y + nh + pad &&
        candidate.y + targetSize.height + pad > n.position.y
      );
    });
    if (!overlaps) return candidate;
    candidate = {
      x: candidate.x,
      y: Math.round(candidate.y + Math.max(80, Math.round(targetSize.height * 0.45))),
    };
  }
  return candidate;
}

function stripEdgeMetaForApi(
  raw?: LumenEdgeData | Record<string, unknown> | null,
): Record<string, unknown> {
  const next: Record<string, unknown> =
    raw && typeof raw === 'object' ? { ...(raw as Record<string, unknown>) } : {};
  delete next.created_at;
  return next;
}

function remapTimelineSpecNodeIds(
  rawSpec: Record<string, unknown> | null | undefined,
  idMap?: ReadonlyMap<string, string>,
): Record<string, unknown> | undefined {
  if (!rawSpec || typeof rawSpec !== 'object' || Array.isArray(rawSpec)) return undefined;
  const cloned = JSON.parse(JSON.stringify(rawSpec)) as Record<string, unknown>;
  cloned.revision = 1;
  if (!idMap || idMap.size === 0) return cloned;
  const mapId = (val: unknown): unknown =>
    typeof val === 'string' && idMap.has(val) ? idMap.get(val)! : val;
  if (Array.isArray(cloned.video_clips)) {
    cloned.video_clips = cloned.video_clips.map((c) =>
      c && typeof c === 'object'
        ? { ...(c as Record<string, unknown>), node_id: mapId((c as Record<string, unknown>).node_id) }
        : c,
    );
  }
  if (Array.isArray(cloned.voice_clips)) {
    cloned.voice_clips = cloned.voice_clips.map((c) =>
      c && typeof c === 'object'
        ? { ...(c as Record<string, unknown>), node_id: mapId((c as Record<string, unknown>).node_id) }
        : c,
    );
  }
  if (Array.isArray(cloned.sfx_clips)) {
    cloned.sfx_clips = cloned.sfx_clips.map((c) =>
      c && typeof c === 'object'
        ? { ...(c as Record<string, unknown>), node_id: mapId((c as Record<string, unknown>).node_id) }
        : c,
    );
  }
  if (cloned.bgm && typeof cloned.bgm === 'object') {
    const bgm = cloned.bgm as Record<string, unknown>;
    cloned.bgm = { ...bgm, node_id: mapId(bgm.node_id) };
  }
  if (cloned.subtitle && typeof cloned.subtitle === 'object') {
    const sub = cloned.subtitle as Record<string, unknown>;
    cloned.subtitle = { ...sub, source_node_id: mapId(sub.source_node_id) };
  }
  return cloned;
}

function buildNewMediaNode(
  existingNodes: LumenNode[],
  modality: NodeModality,
  pos: { x: number; y: number },
  initialPatch?: Partial<MediaNodeData>,
  selected?: boolean,
): {
  node: LumenMediaNode;
  apiPayload: Parameters<typeof createCanvasNodeApi>[1];
} {
  const nodeId = makeId('nod');
  const rawTitle = initialPatch?.title || MODALITY_LABELS[modality];
  const title = resolveUniqueDefaultTitle(existingNodes, rawTitle);
  const pinColors =
    initialPatch?.pinColors ?? (initialPatch?.pinColor ? [initialPatch.pinColor] : []);
  const rawOutput = initialPatch?.output as Record<string, unknown> | undefined;
  const isUploadedAsset = Boolean(
    initialPatch?.params?.is_uploaded ||
      initialPatch?.params?.source === 'upload' ||
      rawOutput?.source === 'upload' ||
      rawOutput?.is_uploaded,
  );
  const pStatus = useRuntimeStore.getState().providerStatus;
  const mediaTier = usePreferencesStore.getState().mediaQualityTier;
  const explicitNormalizedModel = initialPatch?.model
    ? tryNormalizeNodeModel(modality, initialPatch.model)
    : undefined;
  const defaultTierModel: string | undefined = isUploadedAsset
    ? explicitNormalizedModel
    : explicitNormalizedModel ??
      (pStatus?.loaded
        ? resolveSmartDefaultNodeModel(modality, pStatus, mediaTier)
        : resolveDefaultModelForTier(modality, mediaTier));
  const resolvedParams: Record<string, unknown> = {
    ...(initialPatch?.params ?? {}),
    ...(isUploadedAsset ? { is_uploaded: true, source: 'upload' } : {}),
  };
  if (!isUploadedAsset && modality === 'audio' && !explicitNormalizedModel && defaultTierModel) {
    const audCaps = getAudioModelCapabilities(defaultTierModel);
    if (!audCaps.supportsMusic) {
      resolvedParams.purpose = 'voice';
    } else if (
      isSeedAudio15Model(defaultTierModel) &&
      !resolvedParams.purpose &&
      !resolvedParams.audio_task_type
    ) {
      resolvedParams.purpose = 'voice';
    }
  }
  const clonedTimelineSpec =
    modality === 'video' ? remapTimelineSpecNodeIds(initialPatch?.timelineSpec) : undefined;
  const normalizedOutput =
    isUploadedAsset && initialPatch?.output
      ? ({
          ...initialPatch.output,
          source: 'upload',
          is_uploaded: true,
        } as MediaNodeData['output'])
      : initialPatch?.output;
  const nodeData: MediaNodeData = {
    modality,
    title,
    executionMode: initialPatch?.executionMode ?? 'agent',
    prompt: initialPatch?.prompt ?? '',
    model: defaultTierModel,
    params: resolvedParams,
    pinColor: pinColors[0] ?? initialPatch?.pinColor ?? null,
    pinColors,
    cardColor: initialPatch?.cardColor ?? 'default',
    cardWidth: initialPatch?.cardWidth,
    cardHeight: initialPatch?.cardHeight,
    locked: initialPatch?.locked ?? false,
    created_at: initialPatch?.created_at ?? new Date().toISOString(),
    ...(clonedTimelineSpec ? { timelineSpec: clonedTimelineSpec } : {}),
    output: normalizedOutput,
  };
  const node: LumenMediaNode = {
    id: nodeId,
    type: 'mediaNode',
    position: pos,
    ...(selected !== undefined ? { selected } : {}),
    draggable: Boolean(nodeData.locked) ? false : undefined,
    data: nodeData,
  };
  const apiPayload: Parameters<typeof createCanvasNodeApi>[1] = {
    id: nodeId,
    node_type: modality,
    title,
    status: normalizedOutput?.url || normalizedOutput?.text ? 'done' : 'idle',
    execution_mode: nodeData.executionMode,
    position_x: pos.x,
    position_y: pos.y,
    ...(nodeData.cardWidth ? { width: nodeData.cardWidth } : {}),
    ...(nodeData.cardHeight ? { height: nodeData.cardHeight } : {}),
    config: {
      prompt: nodeData.prompt,
      ...(nodeData.model ? { model: nodeData.model } : {}),
      params: nodeData.params,
      pin_color: nodeData.pinColor,
      pin_colors: nodeData.pinColors,
      card_color: nodeData.cardColor,
      locked: nodeData.locked,
      ...(nodeData.timelineSpec ? { timeline_spec: nodeData.timelineSpec } : {}),
    },
    output: (nodeData.output as Record<string, unknown> | undefined) ?? {},
  };
  return { node, apiPayload };
}

const VALID_NODE_MODALITIES = new Set<NodeModality>(['text', 'image', 'video', 'audio']);

function normalizeNodeModality(raw: unknown, fallback: NodeModality = 'text'): NodeModality {
  return typeof raw === 'string' && VALID_NODE_MODALITIES.has(raw as NodeModality)
    ? (raw as NodeModality)
    : fallback;
}

function mapApiNodeToLumen(r: ApiNodeRecord): LumenNode {
  const cfg = r.config ?? {};
  if (cfg.is_group) {
    return {
      id: r.id,
      type: 'groupNode',
      position: { x: r.position_x, y: r.position_y },
      style: {
        width: r.width ?? 560,
        height: r.height ?? 340,
        zIndex: -1,
      },
      data: {
        title: r.title || '新建组',
        color: (cfg.group_color as string | undefined) ?? 'slate',
        memberNodeIds: (cfg.member_node_ids as string[] | undefined) ?? [],
      },
    };
  }
  const modality = normalizeNodeModality(r.node_type, 'text');
  const rawPins = (cfg.pin_colors as Exclude<PinColor, null>[] | undefined) ?? [];
  const legacyPin = (cfg.pin_color as PinColor | undefined) ?? null;
  const mergedPins =
    rawPins.length > 0 ? rawPins : legacyPin ? [legacyPin] : [];
  const isLocked = Boolean(cfg.locked);

  return {
    id: r.id,
    type: 'mediaNode',
    position: { x: r.position_x, y: r.position_y },
    draggable: isLocked ? false : undefined,
    data: {
      modality,
      title: r.title || MODALITY_LABELS[modality],
      executionMode: r.execution_mode,
      prompt: String(cfg.prompt ?? ''),
      model: tryNormalizeNodeModel(modality, cfg.model),
      params: (cfg.params as Record<string, unknown> | undefined) ?? {},
      pinColor: mergedPins[0] ?? null,
      pinColors: mergedPins,
      cardColor: (cfg.card_color as TextCardColor | undefined) ?? 'default',
      cardWidth: r.width ?? undefined,
      cardHeight: r.height ?? undefined,
      locked: isLocked,
      agentName: cfg.agent_name as string | undefined,
      agentColor: cfg.agent_color as string | undefined,
      agentRole: cfg.agent_role as string | undefined,
      ...(typeof cfg.last_skip_reason === 'string' &&
      cfg.last_skip_reason.trim() &&
      !(r.output && typeof (r.output as { url?: unknown }).url === 'string' && (r.output as { url: string }).url.trim())
        ? { last_skip_reason: cfg.last_skip_reason.trim() }
        : {}),
      ...(typeof r.created_at === 'string' && r.created_at ? { created_at: r.created_at } : {}),
      ...(cfg.timeline_spec && typeof cfg.timeline_spec === 'object'
        ? { timelineSpec: cfg.timeline_spec as Record<string, unknown> }
        : {}),
      output: r.output as MediaNodeData['output'],
    },
  };
}

export function mapApiNodes(records?: ApiNodeRecord[]): LumenNode[] {
  if (!records || records.length === 0) return [];
  const mapped = records.map(mapApiNodeToLumen);
  // Backfill memberNodeIds once on load for any legacy groupNode saved before member_node_ids existed
  for (const nd of mapped) {
    if (nd.type === 'groupNode' && (!nd.data.memberNodeIds || nd.data.memberNodeIds.length === 0)) {
      const gw = Number(nd.style?.width ?? 560);
      const gh = Number(nd.style?.height ?? 340);
      nd.data.memberNodeIds = mapped
        .filter(
          (m) =>
            m.id !== nd.id &&
            m.type !== 'groupNode' &&
            !m.hidden &&
            m.position.x >= nd.position.x - 20 &&
            m.position.x <= nd.position.x + gw &&
            m.position.y >= nd.position.y - 20 &&
            m.position.y <= nd.position.y + gh,
        )
        .map((m) => m.id);
    }
  }
  return mapped;
}

export function mapApiEdges(records?: ApiEdgeRecord[]): LumenEdge[] {
  if (!records || records.length === 0) return [];
  return records.map((e) => ({
    id: e.id,
    type: 'scissorEdge',
    source: e.source_node_id,
    target: e.target_node_id,
    sourceHandle: e.source_handle ?? undefined,
    targetHandle: e.target_handle ?? undefined,
    animated: false,
    data: {
      ...(e.edge_meta && typeof e.edge_meta === 'object' ? e.edge_meta : {}),
      ...(typeof e.created_at === 'string' && e.created_at ? { created_at: e.created_at } : {}),
    } as LumenEdgeData,
  }));
}

export type MemoryListUpdater =
  | CanvasMemoryItem[]
  | ((prev: CanvasMemoryItem[]) => CanvasMemoryItem[]);

interface CanvasStoreState {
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
  ) => Promise<boolean>;
  updateCanvasMemories: (
    nextOrUpdater: MemoryListUpdater,
    targetCanvasId?: string,
  ) => Promise<void>;
  loadFolderMemories: (folderId: string) => Promise<CanvasMemoryItem[]>;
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

  addNode: (
    modality: NodeModality,
    position?: { x: number; y: number },
    initialPatch?: Partial<MediaNodeData>,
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
  switchNodeActiveVersion: (nodeId: string, versionNumber: number) => void;
  hasPendingNodeMutation: (nodeId: string) => boolean;
  updateNodeData: (
    nodeId: string,
    patch: Partial<MediaNodeData>,
    persist?: boolean,
  ) => Promise<void>;
  upsertServerNodesAndEdges: (
    rawNodes: Record<string, unknown>[],
    rawEdges: Record<string, unknown>[],
  ) => void;
  applyServerRemovals: (nodeIds: string[], edgeIds: string[]) => void;
  removeEdge: (edgeId: string) => void;
  removeNodes: (nodeIds: string[]) => void;
  removeNodesAndEdges: (nodeIds: string[], edgeIds: string[]) => void;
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
  setGraph: (nodes: LumenNode[], edges: LumenEdge[]) => void;
}

const canvasModuleBag = getOrCreateDevSingleton('useCanvasStore:moduleBag', () => ({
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

const nodeVersionSwitchSeq = (canvasModuleBag.nodeVersionSwitchSeq ??= new Map<string, number>());

const {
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

export const getCanvasSessionGeneration = getSessionGeneration;

export const bumpCanvasNavigationSeq = bumpNavigationSeq;

function clearRecord(obj: Record<string, unknown>): void {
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

function touchFolderCacheLru(folderId: string): void {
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

function touchCanvasCacheLru(canvasId: string): void {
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

function setBoundedFolderMemories(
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

function normalizeCanvasSettings(raw?: Partial<CanvasSettingsData> | null): CanvasSettingsData {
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

export function reconcileServerFolderMemories(
  folderId: string,
  mems: CanvasMemoryItem[],
): void {
  if (!folderId || (folderMemInFlight[folderId] ?? 0) > 0) return;
  bumpFolderMemSeq(folderId, mems);
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      setBoundedFolderMemories(
        state.folderMemoriesById,
        folderId,
        mems,
        state.activeFolderId,
      );
      if (state.activeFolderId === folderId) {
        state.activeFolderMemories = mems;
      }
    });
  });
}

export function reconcileServerCanvasMemories(
  canvasId: string,
  mems: CanvasMemoryItem[],
): void {
  if (!canvasId || (canvasSettingsInFlight[canvasId] ?? 0) > 0) return;
  const cur = useCanvasStore.getState();
  if (cur.activeCanvasId !== canvasId) return;
  const nextSettings = normalizeCanvasSettings({
    ...cur.canvasSettings,
    memories: mems,
  });
  bumpCanvasSettingsSeq(canvasId, nextSettings);
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      if (state.activeCanvasId !== canvasId) return;
      state.canvasSettings = {
        ...state.canvasSettings,
        memories: mems,
      };
    });
  });
}

export function reconcileServerCharacterCards(
  scope: 'canvas' | 'folder',
  scopeId: string,
  cards: CharacterCardItem[],
): void {
  if (!scopeId) return;
  if (scope === 'folder') {
    if ((folderCharCardInFlight[scopeId] ?? 0) > 0) return;
    const cur = useCanvasStore.getState();
    if (cur.activeFolderId !== scopeId) return;
    touchFolderCacheLru(scopeId);
    const seq = (folderCharCardSeq[scopeId] ?? 0) + 1;
    folderCharCardSeq[scopeId] = seq;
    folderCharCardBaseline[scopeId] = cards;
    folderCharCardBaselineSeq[scopeId] = seq;
    runWithoutTemporalHistory(() => {
      useCanvasStore.setState((state) => {
        if (state.activeFolderId === scopeId) {
          state.folderCharacterCards = cards;
        }
      });
    });
    return;
  }
  if ((canvasCharCardInFlight[scopeId] ?? 0) > 0) return;
  const cur = useCanvasStore.getState();
  if (cur.activeCanvasId !== scopeId) return;
  touchCanvasCacheLru(scopeId);
  const seq = (canvasCharCardSeq[scopeId] ?? 0) + 1;
  canvasCharCardSeq[scopeId] = seq;
  canvasCharCardBaseline[scopeId] = cards;
  canvasCharCardBaselineSeq[scopeId] = seq;
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      if (state.activeCanvasId === scopeId) {
        state.canvasCharacterCards = cards;
      }
    });
  });
}

export function computeIncomingEdgesByTarget(edges: LumenEdge[]): Record<string, LumenEdge[]> {
  const byTarget: Record<string, LumenEdge[]> = {};
  for (let i = 0; i < edges.length; i += 1) {
    const edge = edges[i];
    if (!edge?.target) continue;
    const list = byTarget[edge.target];
    if (list) {
      list.push(edge);
    } else {
      byTarget[edge.target] = [edge];
    }
  }
  return byTarget;
}

export function computeUnresolvedCommentCounts(
  comments?: CanvasCommentItem[] | null,
  prev?: Record<string, number>,
): Record<string, number> {
  const next: Record<string, number> = {};
  if (Array.isArray(comments)) {
    for (let i = 0; i < comments.length; i += 1) {
      const c = comments[i];
      if (c && c.node_id && !c.resolved) {
        next[c.node_id] = (next[c.node_id] ?? 0) + 1;
      }
    }
  }
  if (prev) {
    const prevKeys = Object.keys(prev);
    const nextKeys = Object.keys(next);
    if (prevKeys.length === nextKeys.length && nextKeys.every((k) => prev[k] === next[k])) {
      return prev;
    }
  }
  return next;
}

function isJsonValueEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') {
    return false;
  }
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!isJsonValueEqual(a[i], b[i])) return false;
    }
    return true;
  }
  if (Array.isArray(b)) return false;
  const objA = a as Record<string, unknown>;
  const objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA);
  const keysB = Object.keys(objB);
  if (keysA.length !== keysB.length) return false;
  for (let i = 0; i < keysA.length; i += 1) {
    const key = keysA[i];
    if (!Object.prototype.hasOwnProperty.call(objB, key)) return false;
    if (!isJsonValueEqual(objA[key], objB[key])) return false;
  }
  return true;
}

function areStringArraysEqual(
  a: string[] | undefined,
  b: string[] | undefined,
): boolean {
  if (a === b) return true;
  if (!a || !b || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function enrichCanvasDerivedFields(
  prevState: CanvasStoreState,
  partial: CanvasStoreState | Partial<CanvasStoreState>,
): CanvasStoreState | Partial<CanvasStoreState> {
  if (!partial || typeof partial !== 'object' || partial === prevState) {
    return partial;
  }
  const p = partial as Partial<CanvasStoreState>;
  const hasNodes = 'nodes' in p && p.nodes !== undefined;
  const hasEdges = 'edges' in p && p.edges !== undefined;
  const hasSettings = 'canvasSettings' in p && p.canvasSettings !== undefined;
  const nodesChanged = hasNodes && p.nodes !== prevState.nodes;
  const edgesChanged = hasEdges && p.edges !== prevState.edges;
  const commentsChanged =
    hasSettings && p.canvasSettings?.comments !== prevState.canvasSettings?.comments;

  if (!nodesChanged && !edgesChanged && !commentsChanged) {
    return partial;
  }

  const extra: Partial<CanvasStoreState> = {};
  let hasExtra = false;

  if (edgesChanged && p.edges) {
    extra.incomingEdgesByTarget = computeIncomingEdgesByTarget(p.edges);
    hasExtra = true;
  }
  if (commentsChanged) {
    const nextCounts = computeUnresolvedCommentCounts(
      p.canvasSettings?.comments,
      prevState.unresolvedCommentCountByNodeId,
    );
    if (nextCounts !== prevState.unresolvedCommentCountByNodeId) {
      extra.unresolvedCommentCountByNodeId = nextCounts;
      hasExtra = true;
    }
  }
  if (!canvasModuleBag.suppressGraphMetaBump && (nodesChanged || edgesChanged)) {
    extra.graphMetaVersion = prevState.graphMetaVersion + 1;
    hasExtra = true;
  }

  return hasExtra ? { ...partial, ...extra } : partial;
}

const withCanvasDerivedState = <
  Mps extends [StoreMutatorIdentifier, unknown][] = [],
  Mcs extends [StoreMutatorIdentifier, unknown][] = [],
>(
  config: StateCreator<CanvasStoreState, Mps, Mcs>,
): StateCreator<CanvasStoreState, Mps, Mcs> => {
  return (set, get, api) => {
    const origSet = set as StoreApi<CanvasStoreState>['setState'];
    const wrappedSetImpl: StoreApi<CanvasStoreState>['setState'] = (partial, replace) => {
      if (typeof partial === 'function') {
        origSet(
          (prevState) => {
            const rawNext = partial(prevState);
            return enrichCanvasDerivedFields(prevState, rawNext);
          },
          replace as never,
        );
      } else {
        const prevState = get();
        origSet(enrichCanvasDerivedFields(prevState, partial) as never, replace as never);
      }
    };
    const wrappedSet = wrappedSetImpl as unknown as typeof set;
    api.setState = wrappedSetImpl as unknown as typeof api.setState;
    return config(wrappedSet, get, api);
  };
};

export interface EnqueueMutationOptions {
  rethrow?: boolean;
  canvasId?: string;
}

function handleNodeMutationFailure(
  err: unknown,
  gen: number,
  originCanvasId: string,
): void {
  if (gen !== getSessionGeneration()) return;
  if (!originCanvasId || useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
  const status =
    err && typeof err === 'object' && 'status' in err
      ? (err as { status?: unknown }).status
      : undefined;
  if (status === 401) return;

  const now = Date.now();
  if (now - canvasModuleBag.lastMutationErrorToastAt >= 3000) {
    canvasModuleBag.lastMutationErrorToastAt = now;
    const msg =
      status === 403
        ? '当前无权修改该画布，正在同步最新状态'
        : status === 404 || status === 409
          ? '画布内容已变更或已被删除，正在同步最新状态'
          : err instanceof Error && err.message
            ? `画布保存失败：${err.message}`
            : '画布保存失败，正在同步最新状态';
    useRuntimeStore.getState().showToast(msg, 'warning');
  }
  if (typeof window !== 'undefined' && now - canvasModuleBag.lastMutationReconcileAt >= 1500) {
    canvasModuleBag.lastMutationReconcileAt = now;
    window.dispatchEvent(
      new CustomEvent('lumen:canvas-reconcile', {
        detail: { canvasId: originCanvasId },
      }),
    );
  }
}

export function enqueueNodeMutation(
  nodeId: string,
  task: () => Promise<unknown>,
  opts?: EnqueueMutationOptions,
): Promise<void> {
  const gen = getSessionGeneration();
  const originCanvasId = opts?.canvasId ?? useCanvasStore.getState().activeCanvasId;
  const prev = nodePatchQueue.get(nodeId) ?? Promise.resolve();
  let capturedErr: unknown = null;
  let failed = false;
  const next = prev
    .catch(() => {})
    .then(async () => {
      if (gen !== getSessionGeneration()) return;
      await task();
    })
    .catch((err) => {
      failed = true;
      capturedErr = err;
      handleNodeMutationFailure(err, gen, originCanvasId);
    });
  const tracked = next.finally(() => {
    if (nodePatchQueue.get(nodeId) === tracked) {
      nodePatchQueue.delete(nodeId);
    }
  });
  nodePatchQueue.set(nodeId, tracked);
  if (opts?.rethrow) {
    return tracked.then(() => {
      if (failed) throw capturedErr;
    });
  }
  return tracked;
}

export function enqueueBatchNodeMutation(
  nodeIds: string[],
  task: () => Promise<unknown>,
  opts?: EnqueueMutationOptions,
): Promise<void> {
  const gen = getSessionGeneration();
  const originCanvasId = opts?.canvasId ?? useCanvasStore.getState().activeCanvasId;
  const uniqueIds = Array.from(new Set(nodeIds.filter(Boolean)));
  const prevPromises = uniqueIds
    .map((id) => nodePatchQueue.get(id))
    .filter((p): p is Promise<void> => Boolean(p));
  let capturedErr: unknown = null;
  let failed = false;
  const next = Promise.allSettled(prevPromises)
    .then(async () => {
      if (gen !== getSessionGeneration()) return;
      await task();
    })
    .catch((err) => {
      failed = true;
      capturedErr = err;
      handleNodeMutationFailure(err, gen, originCanvasId);
    });
  const tracked = next.finally(() => {
    for (const id of uniqueIds) {
      if (nodePatchQueue.get(id) === tracked) {
        nodePatchQueue.delete(id);
      }
    }
  });
  for (const id of uniqueIds) {
    nodePatchQueue.set(id, tracked);
  }
  if (opts?.rethrow) {
    return tracked.then(() => {
      if (failed) throw capturedErr;
    });
  }
  return tracked;
}

export function hasPendingNodeMutation(nodeId: string): boolean {
  return nodePatchQueue.has(nodeId);
}

export async function flushPendingNodeMutations(nodeIds?: string[]): Promise<void> {
  if (nodeIds) {
    await Promise.allSettled(
      nodeIds.map((id) => nodePatchQueue.get(id)).filter((p): p is Promise<void> => Boolean(p)),
    );
    return;
  }
  await Promise.allSettled(Array.from(nodePatchQueue.values()));
}

export function runWithoutTemporalHistory(fn: () => void): void {
  const temporalState = useCanvasStore.temporal.getState();
  const wasTracking = temporalState.isTracking;
  if (wasTracking) temporalState.pause();
  try {
    fn();
  } finally {
    if (wasTracking) temporalState.resume();
  }
}

function stopStaleAudioForNode(nodeId: string, nextUrl?: string | null): void {
  const st = useAudioPlaybackStore.getState();
  if (st.activeNodeId === nodeId && st.activeUrl !== (nextUrl || '')) {
    st.stopIfNode(nodeId);
  }
}

const initialNavSnapshot = useNavigationStore.getState();

export const useCanvasStore = getOrCreateDevSingleton('useCanvasStore', () =>
  create<CanvasStoreState>()(
    withCanvasDerivedState(
      temporal(
        immer((set, get) => ({
      currentView: initialNavSnapshot.currentView,
      sharedCanvasId: initialNavSnapshot.sharedCanvasId,

      workspaceSpace: initialNavSnapshot.workspaceSpace,
      workspaceFolder: initialNavSnapshot.workspaceFolder,

      activeSpaceType: 'personal',
      activeFolderId: null,
      activeFolderName: null,
      folderMemoriesById: {},
      activeFolderMemories: [],
      folderCharacterCards: [],
      canvasCharacterCards: [],
      canvases: [],
      activeCanvasId: '',
      openingCanvasId: initialNavSnapshot.openingCanvasId,
      canEditActiveCanvas: true,
      activeCanvasAccessRole: 'owner',
      activeCanvasOwnerId: null,
      activeCanvasOwnerName: '',
      activeCanvasPendingRequestId: null,
      activeFolderCanEdit: true,
      activeFolderAccessRole: 'owner',
      activeFolderPendingRequestId: null,
      activeThreadId: '',
      threads: [],
      canvasSettings: { memories: [], comments: [] },
      receptionOpen: true,

      nodes: [],
      edges: [],
      graphMetaVersion: 0,
      incomingEdgesByTarget: {},
      unresolvedCommentCountByNodeId: {},
      clipboardNodes: [],
      clipboardEdges: [],
      clipboardPasteCount: 0,
      clipboardInternalPriority: false,

      setActiveCanvasPermissions: (patch) => {
        runWithoutTemporalHistory(() => {
          set((state) => {
            if (patch.canEdit !== undefined) {
              state.canEditActiveCanvas = patch.canEdit;
            }
            if (patch.accessRole !== undefined) {
              state.activeCanvasAccessRole = patch.accessRole;
            }
            if (patch.ownerId !== undefined) {
              state.activeCanvasOwnerId = patch.ownerId;
            }
            if (patch.ownerName !== undefined) {
              state.activeCanvasOwnerName = patch.ownerName;
            }
            if (patch.pendingRequestId !== undefined) {
              state.activeCanvasPendingRequestId = patch.pendingRequestId;
            }
            if (patch.folderCanEdit !== undefined) {
              state.activeFolderCanEdit = patch.folderCanEdit;
            }
            if (patch.folderAccessRole !== undefined) {
              state.activeFolderAccessRole = patch.folderAccessRole;
            }
            if (patch.folderPendingRequestId !== undefined) {
              state.activeFolderPendingRequestId = patch.folderPendingRequestId;
            }
            if (state.activeCanvasId) {
              const target = state.canvases.find((c) => c.id === state.activeCanvasId);
              if (target) {
                if (patch.canEdit !== undefined) target.can_edit = patch.canEdit;
                if (patch.accessRole !== undefined) target.access_role = patch.accessRole;
                if (patch.pendingRequestId !== undefined) {
                  target.pending_request_id = patch.pendingRequestId;
                }
              }
            }
          });
        });
      },

      enterAuth: (mode = 'login') => {
        useNavigationStore.getState().enterAuth(mode);
      },

      enterWorkspace: (opts) => {
        useNavigationStore.getState().enterWorkspace(opts);
      },

      enterAudit: () => {
        useNavigationStore.getState().enterAudit();
      },

      enterAdminEvals: (query) => {
        useNavigationStore.getState().enterAdminEvals(query);
      },

      enterSharedCanvas: (canvasId) => {
        useNavigationStore.getState().enterSharedCanvas(canvasId);
      },

      goHome: () => {
        useNavigationStore.getState().goHome();
      },

      setWorkspaceSpace: (space) => {
        useNavigationStore.getState().setWorkspaceSpace(space);
      },

      setWorkspaceFolder: (folder) => {
        useNavigationStore.getState().setWorkspaceFolder(folder);
      },

      setReceptionOpen: (open) => {
        set((state) => {
          state.receptionOpen = open;
        });
      },

      setActiveThreadId: (threadId) => {
        set((state) => {
          state.activeThreadId = threadId;
          state.receptionOpen = true;
        });
        useRuntimeStore.getState().syncComposerActiveThread(threadId);
      },

      createNewThreadInActiveCanvas: async () => {
        if (!get().canEditActiveCanvas) return null;
        const cid = get().activeCanvasId;
        if (!cid) return null;
        try {
          const created = await createCanvasThreadApi(cid);
          if (get().activeCanvasId !== cid) return null;
          set((state) => {
            if (state.activeCanvasId !== cid) return;
            if (!state.threads.some((t) => t.id === created.id)) {
              state.threads.push(created);
            }
            state.activeThreadId = created.id;
            state.receptionOpen = true;
          });
          useRuntimeStore.getState().syncComposerActiveThread(created.id);
          usePreferencesStore.getState().resetAgentComposerDefaults();
          useRuntimeStore.getState().triggerComposerExpand();
          return created;
        } catch {
          return null;
        }
      },

      updateThreadTitle: (threadId, title) =>
        set((state) => {
          const target = state.threads.find((t) => t.id === threadId);
          if (target && title.trim()) {
            target.title = title.trim();
          }
        }),

      applyServerCanvasRename: ({ canvasId, title, threadId, threadTitle }) => {
        const cleanTitle = typeof title === 'string' ? title.trim() : '';
        const cleanTid = typeof threadId === 'string' ? threadId.trim() : '';
        const cleanThreadTitle = typeof threadTitle === 'string' ? threadTitle.trim() : '';
        if (!cleanTitle && !(cleanTid && cleanThreadTitle)) return;

        runWithoutTemporalHistory(() => {
          set((state) => {
            if (canvasId) {
              const targetCanvas = state.canvases.find((c) => c.id === canvasId);
              if (targetCanvas) {
                if (cleanTitle) {
                  targetCanvas.title = cleanTitle;
                }
                if (cleanTid && cleanThreadTitle && Array.isArray(targetCanvas.threads)) {
                  const nestedTh = targetCanvas.threads.find((t) => t.id === cleanTid);
                  if (nestedTh) nestedTh.title = cleanThreadTitle;
                }
              }
            }
            if (cleanTid && cleanThreadTitle && (!canvasId || state.activeCanvasId === canvasId)) {
              const activeTh = state.threads.find((t) => t.id === cleanTid);
              if (activeTh) activeTh.title = cleanThreadTitle;
            }
          });
        });
      },

      renameThreadInActiveCanvas: async (threadId, newTitle) => {
        if (!get().canEditActiveCanvas) return;
        const cid = get().activeCanvasId;
        const clean = newTitle.trim();
        if (!cid || !clean) return;
        const prevTitle = get().threads.find((t) => t.id === threadId)?.title;
        if (prevTitle === clean) return;
        set((state) => {
          const target = state.threads.find((t) => t.id === threadId);
          if (target) target.title = clean;
        });
        try {
          await updateCanvasThreadApi(cid, threadId, clean);
        } catch {
          if (prevTitle !== undefined && get().activeCanvasId === cid) {
            set((state) => {
              if (state.activeCanvasId !== cid) return;
              const target = state.threads.find((t) => t.id === threadId);
              if (target) target.title = prevTitle;
            });
          }
        }
      },

      deleteThreadInActiveCanvas: async (threadId) => {
        if (!get().canEditActiveCanvas) return;
        const gen = getSessionGeneration();
        const cid = get().activeCanvasId;
        if (!cid || !threadId) return;
        const target = get().threads.find((t) => t.id === threadId);
        if (!target || target.role === 'reception_desk') return;
        const inflightKey = `${cid}:${threadId}`;
        if (deletingThreadIds.has(inflightKey)) return;
        deletingThreadIds.add(inflightKey);

        try {
          await deleteCanvasThreadApi(cid, threadId);
          if (gen !== getSessionGeneration() || get().activeCanvasId !== cid) return;
          let nextActiveThreadId = get().activeThreadId;
          runWithoutTemporalHistory(() => {
            set((state) => {
              if (state.activeCanvasId !== cid) return;
              state.threads = state.threads.filter((t) => t.id !== threadId);
              if (state.activeThreadId === threadId) {
                const fallback =
                  state.threads.find((t) => t.role === 'reception_desk') ?? state.threads[0];
                state.activeThreadId = fallback?.id ?? '';
              }
              nextActiveThreadId = state.activeThreadId;
            });
          });
          if (nextActiveThreadId) {
            useRuntimeStore.getState().syncComposerActiveThread(nextActiveThreadId);
          }
          useRuntimeStore.getState().removeThreadMessages(threadId);
        } catch (err) {
          if (gen !== getSessionGeneration() || get().activeCanvasId !== cid) return;
          useRuntimeStore
            .getState()
            .showToast(err instanceof Error ? err.message : '删除会话失败', 'warning');
        } finally {
          if (gen === getSessionGeneration()) {
            deletingThreadIds.delete(inflightKey);
          }
        }
      },

      loadScopedCanvases: async (spaceType, folderId) => {
        const gen = getSessionGeneration();
        if (folderId === null) {
          // Standalone single canvas: only this canvas belongs here (not other root canvases)
          const curId = get().activeCanvasId;
          if (!curId) {
            set((state) => {
              state.canvases = [];
            });
            return [];
          }
          try {
            const detail = await fetchCanvasDetail(curId);
            if (gen !== getSessionGeneration() || get().activeCanvasId !== curId) return [];
            const singleList = detail.folder_id === null ? [detail] : [];
            set((state) => {
              if (state.activeCanvasId !== curId) return;
              state.canvases = singleList;
            });
            return singleList;
          } catch {
            if (gen !== getSessionGeneration() || get().activeCanvasId !== curId) return [];
            set((state) => {
              if (state.activeCanvasId !== curId) return;
              state.canvases = [];
            });
            return [];
          }
        }

        const originCanvasId = get().activeCanvasId;
        const list = await fetchCanvases({
          spaceType,
          teamId: spaceType === 'team' ? useTeamStore.getState().activeTeamId : null,
          folderId,
        });
        if (
          gen !== getSessionGeneration() ||
          get().activeFolderId !== folderId ||
          get().activeSpaceType !== spaceType ||
          (originCanvasId && get().activeCanvasId !== originCanvasId)
        ) {
          return list;
        }
        set((state) => {
          state.canvases = list;
        });
        return list;
      },

      openCanvasInWorkspace: async (canvasId, folderContextOrOpts, opts) => {
        const isFolderObj =
          folderContextOrOpts != null &&
          'id' in folderContextOrOpts &&
          'name' in folderContextOrOpts;
        const folderContext = isFolderObj
          ? folderContextOrOpts
          : (folderContextOrOpts?.folderContext ?? null);
        const redirectOnDenied =
          opts?.redirectOnDenied ??
          (!isFolderObj && folderContextOrOpts?.redirectOnDenied !== undefined
            ? folderContextOrOpts.redirectOnDenied
            : true);

        const qIdx = canvasId.indexOf('?');
        const cleanId = qIdx >= 0 ? canvasId.slice(0, qIdx) : canvasId;
        if (!cleanId) return;
        const sessionGen = getSessionGeneration();
        const navSeq = bumpNavigationSeq();
        const hashPrefix = `#canvas/${cleanId}?`;
        const rawQuery =
          qIdx >= 0
            ? canvasId.slice(qIdx + 1)
            : window.location.hash.startsWith(hashPrefix)
              ? window.location.hash.slice(hashPrefix.length)
              : '';
        const urlParams = new URLSearchParams(rawQuery);
        const targetNodeId = urlParams.get('node')?.trim() || '';
        const targetThreadId = urlParams.get('thread')?.trim() || '';

        useNavigationStore.getState().setOpeningCanvasId(cleanId);

        let detail: CanvasSummary;
        let snapshot: RuntimeSnapshotResponse | null;
        try {
          const [boot] = await Promise.all([
            fetchCanvasBootstrap(cleanId, { messagesLimit: 50, includeVersions: false }),
            preloadCanvasStudioChunks().catch(() => null),
          ]);
          if (
            navSeq !== getNavigationSeq() ||
            sessionGen !== getSessionGeneration() ||
            useNavigationStore.getState().openingCanvasId !== cleanId
          ) {
            return;
          }
          detail = boot.canvas;
          snapshot = boot.runtime;
        } catch (err) {
          const wasStillOpening =
            navSeq === getNavigationSeq() &&
            sessionGen === getSessionGeneration() &&
            useNavigationStore.getState().openingCanvasId === cleanId;
          if (wasStillOpening) {
            useNavigationStore.getState().setOpeningCanvasId(null);
          }
          if (!wasStillOpening) return;
          const status = (err as { status?: number } | null)?.status;
          if (status === 404 || status === 403) {
            const errMsg =
              err instanceof Error && err.message
                ? err.message
                : status === 403
                  ? redirectOnDenied
                    ? '无权访问该画布，已返回工作空间'
                    : '无权访问该画布'
                  : redirectOnDenied
                    ? '该画布不存在或已被删除，已返回工作空间'
                    : '该画布不存在或已被删除';
            useRuntimeStore.getState().setComposerBanner({ kind: 'error', text: errMsg });
            useRuntimeStore.getState().showToast(errMsg, 'warning');
            if (redirectOnDenied) {
              get().enterWorkspace();
            }
            return;
          }
          throw err;
        }

        if (detail.space_type === 'team' && detail.team_id) {
          useTeamStore.getState().setActiveTeamId(detail.team_id);
        }

        const prevState = get();
        let initialScopedList: CanvasSummary[];
        let resolvedProjectName: string | null = null;

        if (detail.folder_id === null) {
          // Standalone single canvas ("如果只有一个画布的话那就是单纯的画布")
          initialScopedList = [detail];
          resolvedProjectName = null;
        } else {
          const existingSiblings = prevState.canvases.filter(
            (c) => c.folder_id === detail.folder_id,
          );
          initialScopedList =
            existingSiblings.length > 0
              ? existingSiblings.some((c) => c.id === detail.id)
                ? existingSiblings.map((c) => (c.id === detail.id ? detail : c))
                : [detail, ...existingSiblings]
              : [detail];

          if (folderContext?.id === detail.folder_id && folderContext.name) {
            resolvedProjectName = folderContext.name;
          } else if (snapshot?.folder_name) {
            resolvedProjectName = snapshot.folder_name;
          } else if (
            prevState.workspaceFolder?.id === detail.folder_id &&
            prevState.workspaceFolder.name
          ) {
            resolvedProjectName = prevState.workspaceFolder.name;
          } else if (prevState.activeFolderId === detail.folder_id && prevState.activeFolderName) {
            resolvedProjectName = prevState.activeFolderName;
          } else {
            resolvedProjectName = '未命名项目';
          }
        }

        const initialStatuses: Record<string, NodeStatus> = {};
        for (const n of detail.nodes ?? []) {
          initialStatuses[n.id] = n.status;
        }

        const allThreads = snapshot?.threads ?? detail.threads ?? [];
        const matchedThread = targetThreadId
          ? allThreads.find((t) => t.id === targetThreadId)
          : undefined;
        const receptionThread =
          allThreads.find((t) => t.role === 'reception_desk') ?? allThreads[0];
        const mappedNodes = mapApiNodes(detail.nodes);
        const matchedNodeExists = Boolean(
          targetNodeId && mappedNodes.some((n) => n.id === targetNodeId),
        );

        const resolvedCanEdit = detail.can_edit ?? snapshot?.can_edit ?? true;
        const resolvedAccessRole: AccessRole =
          detail.access_role ?? snapshot?.access_role ?? (resolvedCanEdit ? 'owner' : 'viewer');
        const resolvedOwnerId = detail.owner_id ?? snapshot?.owner_id ?? null;
        const resolvedOwnerName = detail.owner_name ?? snapshot?.owner_name ?? '';
        const resolvedPendingRequestId = resolvedCanEdit
          ? null
          : (detail.pending_request_id ?? snapshot?.pending_request_id ?? null);
        const initialFolderCanEdit =
          snapshot?.folder_can_edit ?? (detail.folder_id ? false : true);
        const initialFolderAccessRole: AccessRole = detail.folder_id
          ? (snapshot?.folder_access_role ?? (initialFolderCanEdit ? 'editor' : 'viewer'))
          : 'owner';
        const initialFolderPendingRequestId = detail.folder_id
          ? (initialFolderCanEdit ? null : (snapshot?.folder_pending_request_id ?? null))
          : null;

        const baseSettings = normalizeCanvasSettings(detail.settings);
        const mergedSettings: CanvasSettingsData = {
          ...baseSettings,
          ...(Array.isArray(snapshot?.comments) ? { comments: snapshot.comments } : {}),
          ...(snapshot?.production_bible !== undefined
            ? {
                production_bible:
                  (snapshot.production_bible as ProductionBibleData | null) ?? undefined,
              }
            : {}),
        };

        const prevActiveCanvasId = get().activeCanvasId;
        if (prevActiveCanvasId && prevActiveCanvasId !== detail.id) {
          abortAllWavesForCanvas(prevActiveCanvasId);
          useAudioPlaybackStore.getState().stop();
          nodeVersionSwitchSeq.clear();
        }

        const wasInCanvas = useNavigationStore.getState().currentView === 'canvas';
        // Commit activeCanvasId & canvas graph state BEFORE hydrating runtime so Canvas B
        // never pollutes Canvas A's canvasSettingsSeq or reads Canvas A's activeThreadId
        bumpCanvasSettingsSeq(detail.id, mergedSettings);
        runWithoutTemporalHistory(() => {
          set((state) => {
            state.openingCanvasId = null;
            state.activeSpaceType = detail.space_type;
            state.activeFolderId = detail.folder_id;
            state.activeFolderName = detail.folder_id
              ? (resolvedProjectName || snapshot?.folder_name || state.activeFolderName || '未命名项目')
              : null;
            state.activeFolderCanEdit = initialFolderCanEdit;
            state.activeFolderAccessRole = initialFolderAccessRole;
            state.activeFolderPendingRequestId = initialFolderPendingRequestId;
            if (detail.folder_id && Array.isArray(snapshot?.folder_memories)) {
              setBoundedFolderMemories(
                state.folderMemoriesById,
                detail.folder_id,
                snapshot.folder_memories,
                detail.folder_id,
              );
            }
            state.activeFolderMemories = detail.folder_id
              ? (state.folderMemoriesById[detail.folder_id] ?? [])
              : [];
            state.folderCharacterCards = detail.folder_id
              ? (Array.isArray(snapshot?.folder_character_cards)
                  ? snapshot.folder_character_cards
                  : [])
              : [];
            state.canvasCharacterCards = Array.isArray(snapshot?.canvas_character_cards)
              ? snapshot.canvas_character_cards
              : [];
            state.canvases = initialScopedList;
            state.activeCanvasId = detail.id;
            state.canEditActiveCanvas = resolvedCanEdit;
            state.activeCanvasAccessRole = resolvedAccessRole;
            state.activeCanvasOwnerId = resolvedOwnerId;
            state.activeCanvasOwnerName = resolvedOwnerName;
            state.activeCanvasPendingRequestId = resolvedPendingRequestId;
            state.threads = allThreads;
            state.activeThreadId = (matchedThread ?? receptionThread)?.id ?? '';
            if (!wasInCanvas || matchedThread) {
              state.receptionOpen = true;
            }
            state.canvasSettings = mergedSettings;
            state.nodes = matchedNodeExists
              ? mappedNodes.map((n) => ({ ...n, selected: n.id === targetNodeId }))
              : mappedNodes;
            state.edges = mapApiEdges(detail.edges);
            state.currentView = 'canvas';
          });
        });
        useNavigationStore.getState().commitCanvasOpened(detail.id);

        if (snapshot) {
          useRuntimeStore.getState().hydrateFromSnapshot(snapshot, initialStatuses);
        } else {
          useRuntimeStore.getState().resetRuntime();
        }
        const initialActiveTid = get().activeThreadId;
        if (initialActiveTid) {
          useRuntimeStore.getState().syncComposerActiveThread(initialActiveTid);
        }

        // Hydrate sibling canvases & any missing auxiliary metadata asynchronously without blocking entry
        if (detail.folder_id) {
          const targetFolderId = detail.folder_id;
          const openedDetailTitle = detail.title;
          const effectiveTeamId =
            detail.space_type === 'team'
              ? (detail.team_id ?? useTeamStore.getState().activeTeamId)
              : null;
          void fetchCanvases({
            spaceType: detail.space_type,
            teamId: effectiveTeamId,
            folderId: targetFolderId,
          })
            .then((list) => {
              if (
                sessionGen !== getSessionGeneration() ||
                get().activeCanvasId !== detail.id ||
                get().activeFolderId !== targetFolderId
              ) {
                return;
              }
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (
                    sessionGen !== getSessionGeneration() ||
                    state.activeCanvasId !== detail.id ||
                    state.activeFolderId !== targetFolderId
                  ) {
                    return;
                  }
                  const curEntry = state.canvases.find((c) => c.id === detail.id);
                  const concurrentTitle =
                    curEntry && curEntry.title !== openedDetailTitle ? curEntry.title : null;
                  state.canvases = concurrentTitle
                    ? list.map((c) =>
                        c.id === detail.id ? { ...c, title: concurrentTitle } : c,
                      )
                    : list;
                });
              });
            })
            .catch(() => {});

          if (!Array.isArray(snapshot?.folder_memories)) {
            void get().loadFolderMemories(targetFolderId).catch(() => {});
          }
          if (snapshot?.folder_character_cards === undefined) {
            void get().loadFolderCharacterCards(targetFolderId).catch(() => {});
          }
        }
        if (snapshot?.canvas_character_cards === undefined) {
          void get().loadCanvasCharacterCards(detail.id).catch(() => {});
        }
        useCanvasStore.temporal.getState().clear();
        if (matchedNodeExists) {
          useRuntimeStore.getState().pulseHighlightNode(targetNodeId);
          useRuntimeStore
            .getState()
            .requestViewportFocus({ nodeIds: [targetNodeId], highlight: true, ts: Date.now() });
        }
        const nextHashBase = `#canvas/${detail.id}`;
        const nextHashFull = rawQuery ? `${nextHashBase}?${rawQuery}` : nextHashBase;
        if (window.location.hash !== nextHashFull) {
          window.history.pushState(null, '', nextHashFull);
        }
      },

      applyCanvasDeepLinkParams: (rawQuery) => {
        if (!rawQuery) return;
        const urlParams = new URLSearchParams(rawQuery);
        const targetNodeId = urlParams.get('node')?.trim() || '';
        const targetThreadId = urlParams.get('thread')?.trim() || '';
        if (!targetNodeId && !targetThreadId) return;

        let matchedNodeExists = false;
        let switchedThreadId = '';
        runWithoutTemporalHistory(() => {
          set((state) => {
            if (targetThreadId && state.threads.some((t) => t.id === targetThreadId)) {
              state.activeThreadId = targetThreadId;
              state.receptionOpen = true;
              switchedThreadId = targetThreadId;
            }
            if (targetNodeId && state.nodes.some((n) => n.id === targetNodeId)) {
              matchedNodeExists = true;
              state.nodes = state.nodes.map((n) => ({
                ...n,
                selected: n.id === targetNodeId,
              }));
            }
          });
        });
        if (switchedThreadId) {
          useRuntimeStore.getState().syncComposerActiveThread(switchedThreadId);
        }
        if (matchedNodeExists) {
          useRuntimeStore.getState().pulseHighlightNode(targetNodeId);
          useRuntimeStore
            .getState()
            .requestViewportFocus({ nodeIds: [targetNodeId], highlight: true, ts: Date.now() });
        }
      },

      resetCanvasSession: (opts) => {
        useNavigationStore.getState().resetCanvasSession(opts);
      },

      createAndOpenCanvas: async (opts) => {
        const sessionGen = getSessionGeneration();
        const navSeq = bumpNavigationSeq();
        const navSnap = useNavigationStore.getState();
        const spaceType = opts?.spaceType ?? navSnap.workspaceSpace ?? 'personal';
        const folderId = opts && 'folderId' in opts ? (opts.folderId ?? null) : null;
        const activeTeamId = spaceType === 'team' ? useTeamStore.getState().activeTeamId : null;
        const [created] = await Promise.all([
          createCanvasApi({
            title: opts?.title ?? '未命名画布',
            space_type: spaceType,
            team_id: activeTeamId,
            folder_id: folderId,
            seed_starter_node: opts?.seedStarterNode ?? false,
          }),
          preloadCanvasStudioChunks().catch(() => null),
        ]);

        if (
          navSeq !== getNavigationSeq() ||
          sessionGen !== getSessionGeneration() ||
          !useAuthStore.getState().token
        ) {
          return created;
        }

        const existingSiblings =
          created.folder_id === null
            ? []
            : get().canvases.filter((c) => c.folder_id === created.folder_id);
        const scopedList =
          created.folder_id === null ? [created] : [created, ...existingSiblings];

        const prevActiveCanvasId = get().activeCanvasId;
        if (prevActiveCanvasId && prevActiveCanvasId !== created.id) {
          abortAllWavesForCanvas(prevActiveCanvasId);
          useAudioPlaybackStore.getState().stop();
          nodeVersionSwitchSeq.clear();
        }
        const normalizedCreatedSettings = normalizeCanvasSettings(created.settings);
        bumpCanvasSettingsSeq(created.id, normalizedCreatedSettings);
        const latestWorkspaceFolderName = useNavigationStore.getState().workspaceFolder?.name;
        runWithoutTemporalHistory(() => {
          set((state) => {
            const prevFolderId = state.activeFolderId;
            const prevFolderRole = state.activeFolderAccessRole;
            state.openingCanvasId = null;
            state.activeSpaceType = created.space_type;
            state.activeFolderId = created.folder_id;
            state.activeFolderName = created.folder_id
              ? (opts?.folderName ?? latestWorkspaceFolderName ?? '未命名项目')
              : null;
            state.activeFolderMemories = created.folder_id
              ? (state.folderMemoriesById[created.folder_id] ?? [])
              : [];
            if (!created.folder_id || prevFolderId !== created.folder_id) {
              state.folderCharacterCards = [];
            }
            state.canvasCharacterCards = [];
            state.canvases = scopedList;
            state.activeCanvasId = created.id;
            state.canEditActiveCanvas = created.can_edit ?? true;
            state.activeCanvasAccessRole = created.access_role ?? 'owner';
            state.activeCanvasOwnerId = created.owner_id ?? null;
            state.activeCanvasOwnerName = created.owner_name ?? '';
            state.activeCanvasPendingRequestId = null;
            state.activeFolderCanEdit = true;
            state.activeFolderAccessRole = created.folder_id
              ? created.space_type === 'personal'
                ? 'owner'
                : prevFolderId === created.folder_id && prevFolderRole !== 'viewer'
                  ? prevFolderRole
                  : 'editor'
              : 'owner';
            state.activeFolderPendingRequestId = null;
            state.threads = created.threads ?? [];
            state.activeThreadId = created.threads[0]?.id ?? '';
            state.receptionOpen = true;
            state.canvasSettings = normalizedCreatedSettings;
            state.nodes = mapApiNodes(created.nodes);
            state.edges = mapApiEdges(created.edges);
            state.currentView = 'canvas';
          });
        });
        useNavigationStore.getState().commitCanvasOpened(created.id);
        usePreferencesStore.getState().resetAgentComposerDefaults();
        useRuntimeStore.getState().resetRuntime();
        if (created.threads?.[0]?.id) {
          useRuntimeStore.getState().syncComposerActiveThread(created.threads[0].id);
        }
        if (created.folder_id) {
          const targetFolderId = created.folder_id;
          const createdTitle = created.title;
          void fetchCanvases({
            spaceType: created.space_type,
            teamId: created.team_id ?? activeTeamId,
            folderId: targetFolderId,
          })
            .then((list) => {
              if (
                sessionGen !== getSessionGeneration() ||
                get().activeCanvasId !== created.id ||
                get().activeFolderId !== targetFolderId
              ) {
                return;
              }
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (
                    sessionGen !== getSessionGeneration() ||
                    state.activeCanvasId !== created.id ||
                    state.activeFolderId !== targetFolderId
                  ) {
                    return;
                  }
                  const curEntry = state.canvases.find((c) => c.id === created.id);
                  const concurrentTitle =
                    curEntry && curEntry.title !== createdTitle ? curEntry.title : null;
                  state.canvases = concurrentTitle
                    ? list.map((c) =>
                        c.id === created.id ? { ...c, title: concurrentTitle } : c,
                      )
                    : list;
                });
              });
            })
            .catch(() => {});
          void get().loadFolderMemories(targetFolderId).catch(() => {});
          void get().loadFolderCharacterCards(targetFolderId).catch(() => {});
        }
        useCanvasStore.temporal.getState().clear();
        window.history.pushState(null, '', `#canvas/${created.id}`);
        return created;
      },

      selectCanvas: async (canvasId) => {
        if (canvasId === get().activeCanvasId) return;
        const fid = get().activeFolderId;
        const fname = get().activeFolderName;
        await get().openCanvasInWorkspace(
          canvasId,
          fid ? { id: fid, name: fname ?? '未命名项目' } : null,
        );
      },

      switchToProject: async (project) => {
        if (project.id === get().activeFolderId) return;
        const sessionGen = getSessionGeneration();
        const navSeq = bumpNavigationSeq();
        const spaceType = get().activeSpaceType;
        const list = await fetchCanvases({
          spaceType,
          teamId: spaceType === 'team' ? useTeamStore.getState().activeTeamId : null,
          folderId: project.id,
        });
        if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
        if (list.length > 0) {
          await get().openCanvasInWorkspace(list[0].id, { id: project.id, name: project.name });
          return;
        }

        let canEditFolder = project.can_edit;
        if (canEditFolder === undefined) {
          const detail = await fetchFolderDetailApi(project.id).catch(() => null);
          if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
          canEditFolder = detail ? detail.can_edit !== false : false;
        }
        if (canEditFolder === false) {
          const msg = `项目「${project.name}」当前为空且为只读模式，已打开项目视图`;
          useRuntimeStore.getState().showToast(msg, 'info');
          get().enterWorkspace({
            space: spaceType,
            folder: { id: project.id, name: project.name },
          });
          return;
        }

        await get().createAndOpenCanvas({
          title: '未命名画布',
          spaceType,
          folderId: project.id,
          folderName: project.name,
          seedStarterNode: false,
        });
      },

      createProjectAndOpenCanvas: async (opts) => {
        const sessionGen = getSessionGeneration();
        const navSeq = bumpNavigationSeq();
        const spaceType = opts?.spaceType ?? get().activeSpaceType ?? 'personal';
        const projName = opts?.name?.trim() || '未命名项目';
        const activeTeamId = spaceType === 'team' ? useTeamStore.getState().activeTeamId : null;
        const createdProject = await createFolderApi(projName, spaceType, activeTeamId);
        if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
        await get().createAndOpenCanvas({
          title: '未命名画布',
          spaceType,
          folderId: createdProject.id,
          folderName: createdProject.name,
          seedStarterNode: false,
        });
      },

      createSiblingCanvasInCurrentScope: async () => {
        const { activeSpaceType, activeFolderId, activeFolderName, activeCanvasId, canvases } =
          get();
        if (
          activeFolderId === null
            ? get().activeCanvasAccessRole !== 'owner'
            : !get().activeFolderCanEdit
        ) {
          return;
        }

        // If currently viewing a standalone canvas, creating another canvas here automatically
        // promotes them into a Project ('项目') containing both the existing canvas and the new canvas!
        if (activeFolderId === null) {
          const sessionGen = getSessionGeneration();
          const navSeq = bumpNavigationSeq();
          const curCanvas = canvases.find((c) => c.id === activeCanvasId) ?? canvases[0];
          const baseTitle = curCanvas?.title?.trim() ?? '';
          const projectName =
            baseTitle && baseTitle !== '未命名画布' ? baseTitle : '未命名项目';

          const activeTeamId =
            activeSpaceType === 'team' ? useTeamStore.getState().activeTeamId : null;
          const newProject = await createFolderApi(projectName, activeSpaceType, activeTeamId);
          if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
          if (activeCanvasId) {
            await batchCanvasesApi({
              canvas_ids: [activeCanvasId],
              action: 'move_to_folder',
              target_folder_id: newProject.id,
            });
            if (navSeq !== getNavigationSeq() || sessionGen !== getSessionGeneration()) return;
          }

          await get().createAndOpenCanvas({
            title: '未命名画布 2',
            spaceType: activeSpaceType,
            folderId: newProject.id,
            folderName: newProject.name,
            seedStarterNode: false,
          });
          return;
        }

        const nextIndex = canvases.length + 1;
        await get().createAndOpenCanvas({
          title: `未命名画布 ${nextIndex}`,
          spaceType: activeSpaceType,
          folderId: activeFolderId,
          folderName: activeFolderName,
          seedStarterNode: false,
        });
      },

      renameCurrentHeaderEntity: async (newName) => {
        const clean = newName.trim();
        if (!clean) return;
        const {
          activeFolderId,
          activeFolderName,
          activeCanvasId,
          activeSpaceType,
          canEditActiveCanvas,
          activeFolderAccessRole,
        } = get();
        if (activeFolderId) {
          if (activeFolderAccessRole !== 'owner') return;
          const prevFolderName = activeFolderName;
          const prevWorkspaceFolder = useNavigationStore.getState().workspaceFolder;
          get().syncRenamedFolder(activeFolderId, clean);
          try {
            await renameFolderApi(activeFolderId, clean);
          } catch (err) {
            if (prevFolderName) {
              get().syncRenamedFolder(activeFolderId, prevFolderName);
            } else {
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeFolderId === activeFolderId) {
                    state.activeFolderName = prevFolderName;
                  }
                });
              });
              if (
                prevWorkspaceFolder &&
                useNavigationStore.getState().workspaceFolder?.id === activeFolderId
              ) {
                useNavigationStore.getState().syncRenamedWorkspaceFolder(
                  activeFolderId,
                  prevWorkspaceFolder.name,
                );
              }
            }
            useRuntimeStore
              .getState()
              .showToast(err instanceof Error ? err.message : '重命名项目失败', 'warning');
          }
        } else if (activeCanvasId) {
          if (!canEditActiveCanvas) return;
          const prevTitle = get().canvases.find((c) => c.id === activeCanvasId)?.title;
          set((state) => {
            const target = state.canvases.find((c) => c.id === activeCanvasId);
            if (target) target.title = clean;
          });
          try {
            await updateCanvasApi(activeCanvasId, { title: clean });
            if (get().activeCanvasId === activeCanvasId) {
              await get().loadScopedCanvases(activeSpaceType, null).catch(() => {});
            }
          } catch (err) {
            if (prevTitle !== undefined && get().activeCanvasId === activeCanvasId) {
              set((state) => {
                if (state.activeCanvasId !== activeCanvasId) return;
                const target = state.canvases.find((c) => c.id === activeCanvasId);
                if (target) target.title = prevTitle;
              });
            }
            useRuntimeStore
              .getState()
              .showToast(err instanceof Error ? err.message : '重命名画布失败', 'warning');
          }
        }
      },

      syncRenamedFolder: (folderId, newName) => {
        const clean = newName.trim();
        if (!folderId || !clean) return;
        useNavigationStore.getState().syncRenamedWorkspaceFolder(folderId, clean);
        runWithoutTemporalHistory(() => {
          set((state) => {
            if (state.activeFolderId === folderId) {
              state.activeFolderName = clean;
            }
          });
        });
      },

      cleanupDeletedFolder: (folderId) => {
        if (!folderId) return;
        useNavigationStore.getState().cleanupDeletedWorkspaceFolder(folderId);
        folderMemSeq[folderId] = (folderMemSeq[folderId] ?? 0) + 1;
        folderLoadSeq[folderId] = (folderLoadSeq[folderId] ?? 0) + 1;
        delete folderMemInFlight[folderId];
        delete folderMemBaseline[folderId];
        delete folderMemBaselineSeq[folderId];
        folderCharCardSeq[folderId] = (folderCharCardSeq[folderId] ?? 0) + 1;
        delete folderCharCardInFlight[folderId];
        delete folderCharCardBaseline[folderId];
        delete folderCharCardBaselineSeq[folderId];
        runWithoutTemporalHistory(() => {
          set((state) => {
            delete state.folderMemoriesById[folderId];
            if (state.activeFolderId === folderId) {
              state.activeFolderId = null;
              state.activeFolderName = null;
              state.activeFolderCanEdit = true;
              state.activeFolderAccessRole = 'owner';
              state.activeFolderPendingRequestId = null;
            }
            state.activeFolderMemories = state.activeFolderId
              ? (state.folderMemoriesById[state.activeFolderId] ?? [])
              : [];
          });
        });
      },

      updateCanvasSettings: async (patchOrUpdater) => {
        if (!get().canEditActiveCanvas) return false;
        const gen = getSessionGeneration();
        const canvasId = get().activeCanvasId;
        if (!canvasId) return false;
        const prevSettings = normalizeCanvasSettings(get().canvasSettings);
        const patch =
          typeof patchOrUpdater === 'function' ? patchOrUpdater(prevSettings) : patchOrUpdater;
        const merged: CanvasSettingsData = normalizeCanvasSettings({ ...prevSettings, ...patch });

        runWithoutTemporalHistory(() => {
          set((state) => {
            state.canvasSettings = merged;
          });
        });

        touchCanvasCacheLru(canvasId);
        const seq = (canvasSettingsSeq[canvasId] ?? 0) + 1;
        canvasSettingsSeq[canvasId] = seq;
        if ((canvasSettingsInFlight[canvasId] ?? 0) === 0) {
          canvasSettingsBaseline[canvasId] = prevSettings;
          canvasSettingsBaselineSeq[canvasId] = 0;
        }
        canvasSettingsInFlight[canvasId] = (canvasSettingsInFlight[canvasId] ?? 0) + 1;

        let succeeded = false;
        const prevTail = canvasSettingsQueue.get(canvasId) ?? Promise.resolve();
        const runTask = async (): Promise<void> => {
          try {
            if (gen !== getSessionGeneration()) return;
            const updated = await updateCanvasApi(canvasId, { settings: patch });
            if (gen !== getSessionGeneration()) return;
            succeeded = true;
            if (updated?.settings) {
              const hasCommentsPatch = Object.prototype.hasOwnProperty.call(patch, 'comments');
              const hasBiblePatch = Object.prototype.hasOwnProperty.call(patch, 'production_bible');
              const normalizedUpdated = normalizeCanvasSettings(updated.settings);
              if (seq > (canvasSettingsBaselineSeq[canvasId] ?? 0)) {
                const curBaseline = canvasSettingsBaseline[canvasId];
                canvasSettingsBaseline[canvasId] = curBaseline
                  ? {
                      ...normalizedUpdated,
                      ...(hasCommentsPatch ? {} : { comments: curBaseline.comments }),
                      ...(hasBiblePatch ? {} : { production_bible: curBaseline.production_bible }),
                    }
                  : normalizedUpdated;
                canvasSettingsBaselineSeq[canvasId] = seq;
              }
              if (canvasSettingsSeq[canvasId] !== seq) return;
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeCanvasId === canvasId) {
                    state.canvasSettings = {
                      ...normalizedUpdated,
                      ...(hasCommentsPatch ? {} : { comments: state.canvasSettings.comments }),
                      ...(hasBiblePatch
                        ? {}
                        : { production_bible: state.canvasSettings.production_bible }),
                    };
                  }
                });
              });
            }
          } catch (err) {
            if (gen !== getSessionGeneration()) return;
            if (canvasSettingsSeq[canvasId] === seq) {
              const fallback = normalizeCanvasSettings(
                canvasSettingsBaseline[canvasId] ?? prevSettings,
              );
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeCanvasId === canvasId) {
                    state.canvasSettings = fallback;
                  }
                });
              });
            }
            useRuntimeStore
              .getState()
              .showToast(err instanceof Error ? err.message : '保存画布设置失败', 'warning');
          } finally {
            if (gen === getSessionGeneration()) {
              canvasSettingsInFlight[canvasId] = Math.max(
                0,
                (canvasSettingsInFlight[canvasId] ?? 1) - 1,
              );
            }
          }
        };

        const nextTail = prevTail.catch(() => undefined).then(runTask);
        canvasSettingsQueue.set(canvasId, nextTail);
        nextTail.finally(() => {
          if (canvasSettingsQueue.get(canvasId) === nextTail) {
            canvasSettingsQueue.delete(canvasId);
          }
        });
        await nextTail;
        return succeeded;
      },

      updateCanvasMemories: async (nextOrUpdater, targetCanvasId) => {
        const gen = getSessionGeneration();
        const activeId = get().activeCanvasId;
        const canvasId = targetCanvasId ?? activeId;
        if (!canvasId) return;

        if (canvasId !== activeId) {
          touchCanvasCacheLru(canvasId);
          const seq = (canvasSettingsSeq[canvasId] ?? 0) + 1;
          canvasSettingsSeq[canvasId] = seq;
          canvasSettingsInFlight[canvasId] = (canvasSettingsInFlight[canvasId] ?? 0) + 1;
          const prevTail = canvasSettingsQueue.get(canvasId) ?? Promise.resolve();
          const runTask = async (): Promise<void> => {
            try {
              if (gen !== getSessionGeneration()) return;
              const detail = await fetchCanvasDetail(canvasId);
              if (gen !== getSessionGeneration()) return;
              if (detail.can_edit === false) return;
              const prevMems = detail.settings?.memories ?? [];
              const nextMems =
                typeof nextOrUpdater === 'function' ? nextOrUpdater(prevMems) : nextOrUpdater;
              const updated = await updateCanvasApi(canvasId, {
                settings: { memories: nextMems },
              });
              if (gen !== getSessionGeneration()) return;
              if (updated?.settings && seq > (canvasSettingsBaselineSeq[canvasId] ?? 0)) {
                canvasSettingsBaseline[canvasId] = normalizeCanvasSettings(updated.settings);
                canvasSettingsBaselineSeq[canvasId] = seq;
              }
            } catch (err) {
              if (gen !== getSessionGeneration()) return;
              useRuntimeStore
                .getState()
                .showToast(err instanceof Error ? err.message : '保存画布记忆失败', 'warning');
            } finally {
              if (gen === getSessionGeneration()) {
                canvasSettingsInFlight[canvasId] = Math.max(
                  0,
                  (canvasSettingsInFlight[canvasId] ?? 1) - 1,
                );
              }
            }
          };
          const nextTail = prevTail.catch(() => undefined).then(runTask);
          canvasSettingsQueue.set(canvasId, nextTail);
          nextTail.finally(() => {
            if (canvasSettingsQueue.get(canvasId) === nextTail) {
              canvasSettingsQueue.delete(canvasId);
            }
          });
          await nextTail;
          return;
        }

        if (!get().canEditActiveCanvas) return;
        await get().updateCanvasSettings((prev) => ({
          memories:
            typeof nextOrUpdater === 'function'
              ? nextOrUpdater(prev.memories ?? [])
              : nextOrUpdater,
        }));
      },

      loadFolderMemories: async (folderId) => {
        if (!folderId) return [];
        const gen = getSessionGeneration();
        const mutSeqAtStart = folderMemSeq[folderId] ?? 0;
        touchFolderCacheLru(folderId);
        const loadSeq = (folderLoadSeq[folderId] ?? 0) + 1;
        folderLoadSeq[folderId] = loadSeq;
        const detail = await fetchFolderDetailApi(folderId);
        if (gen !== getSessionGeneration()) return [];
        const mems = Array.isArray(detail.settings?.memories) ? detail.settings.memories : [];
        if (folderLoadSeq[folderId] !== loadSeq) {
          return get().folderMemoriesById[folderId] ?? mems;
        }
        const canOverwriteMems = (folderMemSeq[folderId] ?? 0) === mutSeqAtStart;
        const fCanEdit = detail.can_edit ?? true;
        const navState = useNavigationStore.getState();
        const matchesWorkspaceFolder = navState.workspaceFolder?.id === folderId;
        runWithoutTemporalHistory(() => {
          set((state) => {
            if (canOverwriteMems) {
              setBoundedFolderMemories(
                state.folderMemoriesById,
                folderId,
                mems,
                state.activeFolderId,
              );
              state.activeFolderMemories = state.activeFolderId
                ? (state.folderMemoriesById[state.activeFolderId] ?? [])
                : [];
            }
            if (state.activeFolderId === folderId) {
              if (!state.activeFolderName && detail.name) {
                state.activeFolderName = detail.name;
              }
              state.activeFolderCanEdit = fCanEdit;
              state.activeFolderAccessRole =
                detail.access_role ?? (fCanEdit ? 'owner' : 'viewer');
              state.activeFolderPendingRequestId =
                detail.can_edit === false ? (detail.pending_request_id ?? null) : null;
            }
          });
        });
        if (matchesWorkspaceFolder) {
          navState.setWorkspaceFolderCanEdit(fCanEdit);
          if (detail.name) {
            navState.syncRenamedWorkspaceFolder(folderId, detail.name);
          }
        }
        const finalMems = get().folderMemoriesById[folderId] ?? mems;
        dispatchFolderMemoriesUpdated(folderId, finalMems);
        return finalMems;
      },

      updateActiveFolderMemories: async (folderId, nextOrUpdater) => {
        if (!folderId) return;
        const navSnap = useNavigationStore.getState();
        if (
          (folderId === get().activeFolderId && !get().activeFolderCanEdit) ||
          (folderId === navSnap.workspaceFolder?.id && !navSnap.workspaceFolderCanEdit)
        ) {
          return;
        }
        const gen = getSessionGeneration();
        const prevMems = get().folderMemoriesById[folderId] ?? [];
        const nextMems =
          typeof nextOrUpdater === 'function' ? nextOrUpdater(prevMems) : nextOrUpdater;

        touchFolderCacheLru(folderId);
        const seq = (folderMemSeq[folderId] ?? 0) + 1;
        folderMemSeq[folderId] = seq;
        if ((folderMemInFlight[folderId] ?? 0) === 0) {
          folderMemBaseline[folderId] = prevMems;
          folderMemBaselineSeq[folderId] = 0;
        }
        folderMemInFlight[folderId] = (folderMemInFlight[folderId] ?? 0) + 1;

        runWithoutTemporalHistory(() => {
          set((state) => {
            setBoundedFolderMemories(
              state.folderMemoriesById,
              folderId,
              nextMems,
              state.activeFolderId,
            );
            state.activeFolderMemories = state.activeFolderId
              ? (state.folderMemoriesById[state.activeFolderId] ?? [])
              : [];
          });
        });
        dispatchFolderMemoriesUpdated(folderId, nextMems);

        const prevTail = folderMemQueue.get(folderId) ?? Promise.resolve();
        const runTask = async (): Promise<void> => {
          try {
            if (gen !== getSessionGeneration()) return;
            const updated = await updateFolderSettingsApi(folderId, { memories: nextMems });
            if (gen !== getSessionGeneration()) return;
            const serverMems = Array.isArray(updated.settings?.memories)
              ? updated.settings.memories
              : nextMems;
            if (seq > (folderMemBaselineSeq[folderId] ?? 0)) {
              folderMemBaseline[folderId] = serverMems;
              folderMemBaselineSeq[folderId] = seq;
            }
            if (folderMemSeq[folderId] !== seq) return;
            runWithoutTemporalHistory(() => {
              set((state) => {
                setBoundedFolderMemories(
                  state.folderMemoriesById,
                  folderId,
                  serverMems,
                  state.activeFolderId,
                );
                state.activeFolderMemories = state.activeFolderId
                  ? (state.folderMemoriesById[state.activeFolderId] ?? [])
                  : [];
              });
            });
            dispatchFolderMemoriesUpdated(folderId, serverMems);
          } catch (err) {
            if (gen !== getSessionGeneration()) return;
            if (folderMemSeq[folderId] === seq) {
              const fallback = folderMemBaseline[folderId] ?? prevMems;
              runWithoutTemporalHistory(() => {
                set((state) => {
                  setBoundedFolderMemories(
                    state.folderMemoriesById,
                    folderId,
                    fallback,
                    state.activeFolderId,
                  );
                  state.activeFolderMemories = state.activeFolderId
                    ? (state.folderMemoriesById[state.activeFolderId] ?? [])
                    : [];
                });
              });
              dispatchFolderMemoriesUpdated(folderId, fallback);
            }
            useRuntimeStore
              .getState()
              .showToast(err instanceof Error ? err.message : '保存项目记忆失败', 'warning');
          } finally {
            if (gen === getSessionGeneration()) {
              folderMemInFlight[folderId] = Math.max(
                0,
                (folderMemInFlight[folderId] ?? 1) - 1,
              );
            }
          }
        };

        const nextTail = prevTail.catch(() => undefined).then(runTask);
        folderMemQueue.set(folderId, nextTail);
        nextTail.finally(() => {
          if (folderMemQueue.get(folderId) === nextTail) {
            folderMemQueue.delete(folderId);
          }
        });
        await nextTail;
      },

      loadFolderCharacterCards: async (folderId) => {
        if (!folderId) return [];
        const gen = getSessionGeneration();
        const hadInFlightAtStart = (folderCharCardInFlight[folderId] ?? 0) > 0;
        const mutSeqAtStart = folderCharCardSeq[folderId] ?? 0;
        const res = await fetchFolderCharacterCards(folderId);
        if (gen !== getSessionGeneration()) {
          return get().folderCharacterCards;
        }
        const items = Array.isArray(res.items) ? res.items : [];
        const canOverwriteCards =
          !hadInFlightAtStart &&
          (folderCharCardInFlight[folderId] ?? 0) === 0 &&
          (folderCharCardSeq[folderId] ?? 0) === mutSeqAtStart;
        if (canOverwriteCards) {
          touchFolderCacheLru(folderId);
          folderCharCardBaseline[folderId] = items;
          folderCharCardBaselineSeq[folderId] = mutSeqAtStart;
        }
        runWithoutTemporalHistory(() => {
          set((state) => {
            if (state.activeFolderId === folderId) {
              if (canOverwriteCards) {
                state.folderCharacterCards = items;
              }
              if (typeof res.can_edit === 'boolean') {
                state.activeFolderCanEdit = res.can_edit;
              }
              if (res.folder_name && !state.activeFolderName) {
                state.activeFolderName = res.folder_name;
              }
            }
          });
        });
        return canOverwriteCards ? items : get().folderCharacterCards;
      },

      saveFolderCharacterCards: async (folderId, items) => {
        if (!folderId) return [];
        const gen = getSessionGeneration();
        touchFolderCacheLru(folderId);
        const seq = (folderCharCardSeq[folderId] ?? 0) + 1;
        folderCharCardSeq[folderId] = seq;
        const prev = get().folderCharacterCards;
        if ((folderCharCardInFlight[folderId] ?? 0) === 0) {
          folderCharCardBaseline[folderId] = prev;
          folderCharCardBaselineSeq[folderId] = 0;
        }
        folderCharCardInFlight[folderId] = (folderCharCardInFlight[folderId] ?? 0) + 1;

        runWithoutTemporalHistory(() => {
          set((state) => {
            if (state.activeFolderId === folderId) {
              state.folderCharacterCards = items;
            }
          });
        });

        const prevTail = folderCharCardQueue.get(folderId) ?? Promise.resolve();
        let resultItems: CharacterCardItem[] = items;
        let capturedErr: unknown = null;
        let failed = false;

        const runTask = async (): Promise<void> => {
          try {
            if (gen !== getSessionGeneration()) return;
            const res = await updateFolderCharacterCards(folderId, items);
            const nextItems = Array.isArray(res.items) ? res.items : items;
            resultItems = nextItems;
            if (gen !== getSessionGeneration()) return;
            if (seq > (folderCharCardBaselineSeq[folderId] ?? 0)) {
              folderCharCardBaseline[folderId] = nextItems;
              folderCharCardBaselineSeq[folderId] = seq;
            }
            if (folderCharCardSeq[folderId] !== seq) return;
            runWithoutTemporalHistory(() => {
              set((state) => {
                if (state.activeFolderId === folderId) {
                  state.folderCharacterCards = nextItems;
                }
              });
            });
          } catch (err) {
            failed = true;
            capturedErr = err;
            if (gen === getSessionGeneration() && folderCharCardSeq[folderId] === seq) {
              const fallback = folderCharCardBaseline[folderId] ?? prev;
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeFolderId === folderId) {
                    state.folderCharacterCards = fallback;
                  }
                });
              });
            }
          } finally {
            if (gen === getSessionGeneration()) {
              folderCharCardInFlight[folderId] = Math.max(
                0,
                (folderCharCardInFlight[folderId] ?? 1) - 1,
              );
            }
          }
        };

        const nextTail = prevTail.catch(() => undefined).then(runTask);
        folderCharCardQueue.set(folderId, nextTail);
        nextTail.finally(() => {
          if (folderCharCardQueue.get(folderId) === nextTail) {
            folderCharCardQueue.delete(folderId);
          }
        });
        await nextTail;
        if (failed) {
          throw capturedErr;
        }
        return resultItems;
      },

      loadCanvasCharacterCards: async (canvasId) => {
        const targetId = canvasId || get().activeCanvasId;
        if (!targetId) return [];
        const gen = getSessionGeneration();
        const hadInFlightAtStart = (canvasCharCardInFlight[targetId] ?? 0) > 0;
        const mutSeqAtStart = canvasCharCardSeq[targetId] ?? 0;
        const res = await fetchCanvasCharacterCards(targetId);
        if (
          gen !== getSessionGeneration() ||
          hadInFlightAtStart ||
          (canvasCharCardInFlight[targetId] ?? 0) > 0 ||
          (canvasCharCardSeq[targetId] ?? 0) !== mutSeqAtStart
        ) {
          return get().canvasCharacterCards;
        }
        const items = Array.isArray(res.items) ? res.items : [];
        touchCanvasCacheLru(targetId);
        canvasCharCardBaseline[targetId] = items;
        canvasCharCardBaselineSeq[targetId] = mutSeqAtStart;
        runWithoutTemporalHistory(() => {
          set((state) => {
            if (state.activeCanvasId === targetId) {
              state.canvasCharacterCards = items;
            }
          });
        });
        return items;
      },

      saveCanvasCharacterCards: async (items, canvasId) => {
        const targetId = canvasId || get().activeCanvasId;
        if (!targetId) return [];
        const gen = getSessionGeneration();
        touchCanvasCacheLru(targetId);
        const seq = (canvasCharCardSeq[targetId] ?? 0) + 1;
        canvasCharCardSeq[targetId] = seq;
        const prev = get().canvasCharacterCards;
        if ((canvasCharCardInFlight[targetId] ?? 0) === 0) {
          canvasCharCardBaseline[targetId] = prev;
          canvasCharCardBaselineSeq[targetId] = 0;
        }
        canvasCharCardInFlight[targetId] = (canvasCharCardInFlight[targetId] ?? 0) + 1;

        runWithoutTemporalHistory(() => {
          set((state) => {
            if (state.activeCanvasId === targetId) {
              state.canvasCharacterCards = items;
            }
          });
        });

        const prevTail = canvasCharCardQueue.get(targetId) ?? Promise.resolve();
        let resultItems: CharacterCardItem[] = items;
        let capturedErr: unknown = null;
        let failed = false;

        const runTask = async (): Promise<void> => {
          try {
            if (gen !== getSessionGeneration()) return;
            const res = await updateCanvasCharacterCards(targetId, items);
            const nextItems = Array.isArray(res.items) ? res.items : items;
            resultItems = nextItems;
            if (gen !== getSessionGeneration()) return;
            if (seq > (canvasCharCardBaselineSeq[targetId] ?? 0)) {
              canvasCharCardBaseline[targetId] = nextItems;
              canvasCharCardBaselineSeq[targetId] = seq;
            }
            if (canvasCharCardSeq[targetId] !== seq) return;
            runWithoutTemporalHistory(() => {
              set((state) => {
                if (state.activeCanvasId === targetId) {
                  state.canvasCharacterCards = nextItems;
                }
              });
            });
          } catch (err) {
            failed = true;
            capturedErr = err;
            if (gen === getSessionGeneration() && canvasCharCardSeq[targetId] === seq) {
              const fallback = canvasCharCardBaseline[targetId] ?? prev;
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeCanvasId === targetId) {
                    state.canvasCharacterCards = fallback;
                  }
                });
              });
            }
          } finally {
            if (gen === getSessionGeneration()) {
              canvasCharCardInFlight[targetId] = Math.max(
                0,
                (canvasCharCardInFlight[targetId] ?? 1) - 1,
              );
            }
          }
        };

        const nextTail = prevTail.catch(() => undefined).then(runTask);
        canvasCharCardQueue.set(targetId, nextTail);
        nextTail.finally(() => {
          if (canvasCharCardQueue.get(targetId) === nextTail) {
            canvasCharCardQueue.delete(targetId);
          }
        });
        await nextTail;
        if (failed) {
          throw capturedErr;
        }
        return resultItems;
      },

      setServerCharacterCards: (items, scope = 'canvas', opts) => {
        if (scope === 'folder') {
          const fid = get().activeFolderId;
          if (fid) {
            if ((folderCharCardInFlight[fid] ?? 0) > 0) {
              if (opts?.fromReconcile) return;
              folderCharCardBaseline[fid] = items;
              return;
            }
            touchFolderCacheLru(fid);
            const seq = (folderCharCardSeq[fid] ?? 0) + 1;
            folderCharCardSeq[fid] = seq;
            folderCharCardBaseline[fid] = items;
            folderCharCardBaselineSeq[fid] = seq;
          }
        } else {
          const cid = get().activeCanvasId;
          if (cid) {
            if ((canvasCharCardInFlight[cid] ?? 0) > 0) {
              if (opts?.fromReconcile) return;
              canvasCharCardBaseline[cid] = items;
              return;
            }
            touchCanvasCacheLru(cid);
            const seq = (canvasCharCardSeq[cid] ?? 0) + 1;
            canvasCharCardSeq[cid] = seq;
            canvasCharCardBaseline[cid] = items;
            canvasCharCardBaselineSeq[cid] = seq;
          }
        }
        runWithoutTemporalHistory(() => {
          set((state) => {
            if (scope === 'folder') {
              state.folderCharacterCards = items;
            } else {
              state.canvasCharacterCards = items;
            }
          });
        });
      },

      setServerComments: (items) => {
        const cid = get().activeCanvasId;
        if (cid) {
          if ((canvasSettingsInFlight[cid] ?? 0) > 0) {
            if (canvasSettingsBaseline[cid]) {
              canvasSettingsBaseline[cid] = {
                ...canvasSettingsBaseline[cid],
                comments: items,
              };
            }
          } else {
            const nextSettings: CanvasSettingsData = {
              ...get().canvasSettings,
              comments: items,
            };
            bumpCanvasSettingsSeq(cid, nextSettings);
          }
        }
        runWithoutTemporalHistory(() => {
          set((state) => {
            state.canvasSettings = {
              ...state.canvasSettings,
              comments: items,
            };
          });
        });
      },

      syncUnresolvedCommentCounts: () => {
        runWithoutTemporalHistory(() => {
          set((state) => {
            const next = computeUnresolvedCommentCounts(
              state.canvasSettings.comments,
              state.unresolvedCommentCountByNodeId,
            );
            if (next !== state.unresolvedCommentCountByNodeId) {
              state.unresolvedCommentCountByNodeId = next;
            }
          });
        });
      },

      setServerProductionBible: (bible) => {
        const cid = get().activeCanvasId;
        const resolved = bible ?? undefined;
        if (cid) {
          if ((canvasSettingsInFlight[cid] ?? 0) > 0) {
            if (canvasSettingsBaseline[cid]) {
              canvasSettingsBaseline[cid] = {
                ...canvasSettingsBaseline[cid],
                production_bible: resolved,
              };
            }
          } else {
            const nextSettings: CanvasSettingsData = {
              ...get().canvasSettings,
              production_bible: resolved,
            };
            bumpCanvasSettingsSeq(cid, nextSettings);
          }
        }
        runWithoutTemporalHistory(() => {
          set((state) => {
            state.canvasSettings = {
              ...state.canvasSettings,
              production_bible: resolved,
            };
          });
        });
      },

      // Fast-path: pass plain partial object to bypass Immer Proxy traversal on 60-120Hz drag frames
      onNodesChange: (changes) => {
        if (changes.length === 0) return;
        const curNodes = get().nodes;
        const canEdit = get().canEditActiveCanvas;
        const hasGuardedChange =
          !canEdit ||
          changes.some((ch) => ch.type === 'remove' || ch.type === 'position');
        const rtMap = hasGuardedChange ? useRuntimeStore.getState().nodeRuntime : {};
        const curNodeById = hasGuardedChange
          ? new Map<string, LumenNode>(curNodes.map((n) => [n.id, n]))
          : null;
        const safeChanges = hasGuardedChange
          ? changes.filter((ch) => {
              if (!canEdit && (ch.type === 'remove' || ch.type === 'position')) {
                return false;
              }
              if (ch.type === 'remove') {
                const target = curNodeById?.get(ch.id);
                if (
                  (target && 'locked' in target.data && target.data.locked) ||
                  Boolean(rtMap[ch.id]?.lockedByAgent)
                ) {
                  return false;
                }
              } else if (ch.type === 'position') {
                const target = curNodeById?.get(ch.id);
                if (
                  target &&
                  target.type === 'mediaNode' &&
                  (target.data.locked || Boolean(rtMap[ch.id]?.lockedByAgent))
                ) {
                  return false;
                }
                if (
                  target &&
                  target.type === 'groupNode' &&
                  (target.data.memberNodeIds ?? []).some((mid) => {
                    const mn = curNodeById?.get(mid);
                    return Boolean(
                      mn &&
                        mn.type === 'mediaNode' &&
                        (mn.data.locked || Boolean(rtMap[mid]?.lockedByAgent)),
                    );
                  })
                ) {
                  return false;
                }
              }
              return true;
            })
          : changes;

        if (safeChanges.length === 0) return;

        let nextNodes = applyNodeChanges(safeChanges, curNodes);

        // During marquee or multi-select, keep a non-empty groupNode selected ONLY when all its visible members are selected
        const hasSelectChange = safeChanges.some((ch) => ch.type === 'select');
        if (hasSelectChange) {
          const selectedContentIds = new Set<string>();
          const visibleContentIds = new Set<string>();
          for (const nd of nextNodes) {
            if (!nd.hidden && nd.type !== 'groupNode') {
              visibleContentIds.add(nd.id);
              if (nd.selected) selectedContentIds.add(nd.id);
            }
          }
          if (selectedContentIds.size > 0) {
            let needsGroupDeselect = false;
            for (const nd of nextNodes) {
              if (nd.type === 'groupNode' && nd.selected) {
                const visMembers = (nd.data.memberNodeIds ?? []).filter((mid) =>
                  visibleContentIds.has(mid),
                );
                if (
                  visMembers.length > 0 &&
                  !visMembers.every((mid) => selectedContentIds.has(mid))
                ) {
                  needsGroupDeselect = true;
                  break;
                }
              }
            }
            if (needsGroupDeselect) {
              nextNodes = nextNodes.map((nd) => {
                if (nd.type === 'groupNode' && nd.selected) {
                  const visMembers = (nd.data.memberNodeIds ?? []).filter((mid) =>
                    visibleContentIds.has(mid),
                  );
                  if (
                    visMembers.length > 0 &&
                    !visMembers.every((mid) => selectedContentIds.has(mid))
                  ) {
                    return { ...nd, selected: false };
                  }
                }
                return nd;
              });
            }
          }
        }

        const hasPositionChange = safeChanges.some((ch) => ch.type === 'position');
        const hasDimensionsChange = safeChanges.some((ch) => ch.type === 'dimensions');

        if (hasPositionChange || hasDimensionsChange) {
          const movedIdsInChanges = new Set<string>();
          const resizingIds = new Set<string>();
          for (const ch of safeChanges) {
            if (ch.type === 'position' && ch.position) {
              movedIdsInChanges.add(ch.id);
            } else if (ch.type === 'dimensions') {
              resizingIds.add(ch.id);
            }
          }

          const deltaByMember = new Map<string, { dx: number; dy: number }>();
          // 1. When a groupNode is dragged (not resized), translate all its member nodes together
          if (hasPositionChange && movedIdsInChanges.size > 0) {
            const lookupCur =
              curNodeById ?? new Map<string, LumenNode>(curNodes.map((n) => [n.id, n]));
            for (const ch of safeChanges) {
              if (ch.type === 'position' && ch.position && !resizingIds.has(ch.id)) {
                const prevGrp = lookupCur.get(ch.id);
                if (prevGrp && prevGrp.type === 'groupNode') {
                  const dx = ch.position.x - prevGrp.position.x;
                  const dy = ch.position.y - prevGrp.position.y;
                  if (dx !== 0 || dy !== 0) {
                    for (const mid of prevGrp.data.memberNodeIds ?? []) {
                      if (!movedIdsInChanges.has(mid)) {
                        const mn = lookupCur.get(mid);
                        if (
                          mn &&
                          mn.type === 'mediaNode' &&
                          (mn.data.locked || Boolean(rtMap[mid]?.lockedByAgent))
                        ) {
                          continue;
                        }
                        deltaByMember.set(mid, { dx, dy });
                      }
                    }
                  }
                }
              }
            }
            if (deltaByMember.size > 0) {
              nextNodes = nextNodes.map((n) => {
                const delta = deltaByMember.get(n.id);
                return delta
                  ? { ...n, position: { x: n.position.x + delta.dx, y: n.position.y + delta.dy } }
                  : n;
              });
            }
          }

          // 2. O(K) boundary clamp: build nodeById once and ONLY clamp affected groups
          if (movedIdsInChanges.size > 0 || resizingIds.size > 0 || deltaByMember.size > 0) {
            const affectedIds = new Set<string>(movedIdsInChanges);
            for (const id of resizingIds) affectedIds.add(id);
            for (const id of deltaByMember.keys()) affectedIds.add(id);

            const nextNodeById = new Map<string, LumenNode>();
            const affectedGroups: LumenGroupNode[] = [];
            for (let i = 0; i < nextNodes.length; i += 1) {
              const nd = nextNodes[i];
              nextNodeById.set(nd.id, nd);
              if (nd.type === 'groupNode') {
                const memberIds = nd.data.memberNodeIds;
                if (!memberIds || memberIds.length === 0) continue;
                if (
                  affectedIds.has(nd.id) ||
                  memberIds.some((mid) => affectedIds.has(mid))
                ) {
                  affectedGroups.push(nd);
                }
              }
            }

            if (affectedGroups.length > 0) {
              const PAD_X = 16;
              const PAD_TOP = 36;
              const PAD_BOTTOM = 16;
              const clampedPositions = new Map<string, { x: number; y: number }>();
              const grownGroups = new Map<string, { width: number; height: number }>();

              for (const grp of affectedGroups) {
                const memberIds = grp.data.memberNodeIds;
                if (!memberIds || memberIds.length === 0) continue;
                let gw = Number(grp.measured?.width ?? grp.style?.width ?? 560);
                let gh = Number(grp.measured?.height ?? grp.style?.height ?? 340);

                for (const mid of memberIds) {
                  const mn = nextNodeById.get(mid);
                  if (!mn || mn.hidden) continue;
                  const nw = mn.measured?.width ?? 260;
                  const nh = mn.measured?.height ?? 240;

                  if (nw + PAD_X * 2 > gw || nh + PAD_TOP + PAD_BOTTOM > gh) {
                    gw = Math.max(gw, nw + PAD_X * 2);
                    gh = Math.max(gh, nh + PAD_TOP + PAD_BOTTOM);
                    grownGroups.set(grp.id, { width: gw, height: gh });
                  }

                  const minX = grp.position.x + PAD_X;
                  const maxX = Math.max(minX, grp.position.x + gw - nw - PAD_X);
                  const minY = grp.position.y + PAD_TOP;
                  const maxY = Math.max(minY, grp.position.y + gh - nh - PAD_BOTTOM);

                  const cx = Math.min(maxX, Math.max(minX, mn.position.x));
                  const cy = Math.min(maxY, Math.max(minY, mn.position.y));
                  if (cx !== mn.position.x || cy !== mn.position.y) {
                    if (
                      mn.type === 'mediaNode' &&
                      (mn.data.locked || Boolean(rtMap[mn.id]?.lockedByAgent))
                    ) {
                      continue;
                    }
                    clampedPositions.set(mn.id, { x: cx, y: cy });
                  }
                }
              }

              if (clampedPositions.size > 0 || grownGroups.size > 0) {
                nextNodes = nextNodes.map((n) => {
                  const clamped = clampedPositions.get(n.id);
                  if (clamped) return { ...n, position: clamped };
                  const grown = grownGroups.get(n.id);
                  if (grown) {
                    return {
                      ...n,
                      style: { ...n.style, width: grown.width, height: grown.height },
                    };
                  }
                  return n;
                });
              }
            }
          }
        }

        const isNonHistoryChange = safeChanges.every(
          (ch) => ch.type === 'dimensions' || ch.type === 'select',
        );
        const isPureGeometryChange = safeChanges.every(
          (ch) => ch.type === 'position' || ch.type === 'dimensions',
        );
        const commitNodes = () => {
          if (isPureGeometryChange) {
            canvasModuleBag.suppressGraphMetaBump = true;
            try {
              set({ nodes: nextNodes });
            } finally {
              canvasModuleBag.suppressGraphMetaBump = false;
            }
          } else {
            set({ nodes: nextNodes });
          }
        };
        if (isNonHistoryChange) {
          runWithoutTemporalHistory(commitNodes);
        } else {
          commitNodes();
        }
      },

      onEdgesChange: (changes) => {
        if (changes.length === 0) return;
        const canEdit = get().canEditActiveCanvas;
        const safeChanges = canEdit ? changes : changes.filter((ch) => ch.type !== 'remove');
        if (safeChanges.length === 0) return;
        const isNonHistoryChange = safeChanges.every((ch) => ch.type === 'select');
        if (isNonHistoryChange) {
          runWithoutTemporalHistory(() => {
            set({ edges: applyEdgeChanges(safeChanges, get().edges) });
          });
        } else {
          set({ edges: applyEdgeChanges(safeChanges, get().edges) });
        }
      },

      onConnect: (connection, edgeMeta) => {
        if (!get().canEditActiveCanvas) return false;
        if (!connection.source || !connection.target) {
          return false;
        }
        const srcId = connection.source;
        const tgtId = connection.target;
        const requestedSlot =
          typeof edgeMeta?.slot === 'string' && edgeMeta.slot
            ? (edgeMeta.slot as EdgeSlotKind)
            : undefined;
        const check: ConnectionValidationResult = validateCanvasConnection({
          sourceId: srcId,
          targetId: tgtId,
          nodes: get().nodes,
          edges: get().edges,
          requestedSlot,
          nodeRuntimeById: useRuntimeStore.getState().nodeRuntime,
        });
        if (!check.ok) {
          useRuntimeStore
            .getState()
            .showToast(check.reason || '当前两节点不支持直接连接', 'warning');
          return false;
        }

        const persistNodeCfgSnapshot = (canvasId: string, nodeId: string) => {
          const committed = get().nodes.find((n) => n.id === nodeId);
          if (!canvasId || !committed || committed.type !== 'mediaNode') return;
          const d = committed.data;
          void enqueueNodeMutation(nodeId, () =>
            updateCanvasNodeApi(canvasId, nodeId, {
              config: {
                prompt: d.prompt,
                model: d.model ?? null,
                params: d.params ?? {},
                pin_color: d.pinColor ?? null,
                pin_colors: d.pinColors ?? [],
                card_color: d.cardColor ?? 'default',
                locked: Boolean(d.locked),
                agent_name: d.agentName,
                agent_color: d.agentColor,
                agent_role: d.agentRole,
              },
            }),
          );
        };

        const edgeId = makeId('edg');
        const createdAtIso = new Date().toISOString();
        const nextMeta = stripEdgeMetaForApi(edgeMeta);
        if (check.resolvedSlot) {
          nextMeta.slot = check.resolvedSlot;
        } else {
          delete nextMeta.slot;
        }

        const reSlotSet = new Set(check.reSlotEdgeIdsToReference ?? []);
        const reSlotVidSet = new Set(check.reSlotEdgeIdsToVideoRef ?? []);
        const reSlottedEdgesPayload: { id: string; meta: Record<string, unknown> }[] = [];
        let targetNodeMutated = false;

        set((state) => {
          if (reSlotSet.size > 0 || reSlotVidSet.size > 0) {
            for (const ed of state.edges) {
              if (reSlotSet.has(ed.id) || reSlotVidSet.has(ed.id)) {
                const nextSl: EdgeSlotKind = reSlotVidSet.has(ed.id) ? 'video_ref' : 'reference';
                const updatedData: LumenEdgeData = { ...(ed.data ?? {}), slot: nextSl };
                ed.data = updatedData;
                reSlottedEdgesPayload.push({
                  id: ed.id,
                  meta: stripEdgeMetaForApi(updatedData),
                });
              }
            }
          }
          if (
            check.targetModelPatch ||
            (check.targetParamsPatch && Object.keys(check.targetParamsPatch).length > 0)
          ) {
            const targetNd = state.nodes.find((n) => n.id === tgtId);
            if (targetNd && targetNd.type === 'mediaNode') {
              if (check.targetModelPatch) {
                targetNd.data.model = check.targetModelPatch;
                targetNodeMutated = true;
              }
              if (check.targetParamsPatch) {
                const nextParams: Record<string, unknown> = {
                  ...(targetNd.data.params ?? {}),
                };
                for (const [pk, pv] of Object.entries(check.targetParamsPatch)) {
                  if (pv === null || pv === undefined) {
                    if (pk in nextParams) {
                      delete nextParams[pk];
                      targetNodeMutated = true;
                    }
                  } else if (nextParams[pk] !== pv) {
                    nextParams[pk] = pv;
                    targetNodeMutated = true;
                  }
                }
                targetNd.data.params = nextParams;
              }
            }
          }
          state.edges = addEdge(
            {
              ...connection,
              source: srcId,
              target: tgtId,
              id: edgeId,
              type: 'scissorEdge',
              animated: false,
              data: { ...nextMeta, created_at: createdAtIso } as LumenEdgeData,
            },
            state.edges,
          );
        });

        if (check.adaptationNotice) {
          useRuntimeStore.getState().showToast(check.adaptationNotice, 'info');
        }

        const canvasId = get().activeCanvasId;
        if (canvasId) {
          if (targetNodeMutated) {
            persistNodeCfgSnapshot(canvasId, tgtId);
          }
          const prevSrcMutation = srcId !== tgtId ? nodePatchQueue.get(srcId) : undefined;
          void enqueueNodeMutation(tgtId, async () => {
            if (prevSrcMutation) {
              await prevSrcMutation.catch(() => {});
            }
            if (reSlottedEdgesPayload.length > 0) {
              await Promise.allSettled(
                reSlottedEdgesPayload.map((item) =>
                  updateCanvasEdgeApi(canvasId, item.id, { edge_meta: item.meta }),
                ),
              );
            }
            const createdEdge = await createCanvasEdgeApi(canvasId, {
              id: edgeId,
              source_node_id: srcId,
              target_node_id: tgtId,
              source_handle: connection.sourceHandle ?? null,
              target_handle: connection.targetHandle ?? null,
              ...(Object.keys(nextMeta).length > 0 ? { edge_meta: nextMeta } : {}),
            });
            if (createdEdge && (createdEdge.id !== edgeId || createdEdge.created_at)) {
              if (get().activeCanvasId !== canvasId) return;
              let edgeFound = false;
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeCanvasId !== canvasId) return;
                  const idx = state.edges.findIndex((e) => e.id === edgeId);
                  if (idx >= 0) {
                    edgeFound = true;
                    if (createdEdge.id && createdEdge.id !== edgeId) {
                      state.edges[idx].id = createdEdge.id;
                    }
                    if (createdEdge.created_at) {
                      state.edges[idx].data = {
                        ...(state.edges[idx].data ?? {}),
                        created_at: createdEdge.created_at,
                      };
                    }
                  }
                });
              });
              if (
                !edgeFound &&
                get().activeCanvasId === canvasId &&
                createdEdge.id &&
                createdEdge.id !== edgeId
              ) {
                deleteCanvasEdgeApi(canvasId, createdEdge.id).catch(() => {});
              }
            }
          });
        }
        return true;
      },

      reconnectEdge: (oldEdge, newConnection) => {
        if (!get().canEditActiveCanvas) return false;
        const newSrcId = newConnection.source;
        const newTgtId = newConnection.target;
        if (!newSrcId || !newTgtId) return false;
        const endpointSame = newSrcId === oldEdge.source && newTgtId === oldEdge.target;
        const handleSame =
          (newConnection.sourceHandle ?? null) === (oldEdge.sourceHandle ?? null) &&
          (newConnection.targetHandle ?? null) === (oldEdge.targetHandle ?? null);
        if (endpointSame && handleSame) {
          return true;
        }

        const persistNodeCfgSnapshot = (canvasId: string, nodeId: string) => {
          const committed = get().nodes.find((n) => n.id === nodeId);
          if (!canvasId || !committed || committed.type !== 'mediaNode') return;
          const d = committed.data;
          void enqueueNodeMutation(nodeId, () =>
            updateCanvasNodeApi(canvasId, nodeId, {
              config: {
                prompt: d.prompt,
                model: d.model ?? null,
                params: d.params ?? {},
                pin_color: d.pinColor ?? null,
                pin_colors: d.pinColors ?? [],
                card_color: d.cardColor ?? 'default',
                locked: Boolean(d.locked),
                agent_name: d.agentName,
                agent_color: d.agentColor,
                agent_role: d.agentRole,
              },
            }),
          );
        };

        if (endpointSame) {
          set((state) => {
            const idx = state.edges.findIndex((e) => e.id === oldEdge.id);
            if (idx >= 0) {
              state.edges[idx] = {
                ...state.edges[idx],
                sourceHandle: newConnection.sourceHandle ?? undefined,
                targetHandle: newConnection.targetHandle ?? undefined,
              };
            }
          });
          const canvasId = get().activeCanvasId;
          if (canvasId) {
            void enqueueNodeMutation(oldEdge.target, () =>
              updateCanvasEdgeApi(canvasId, oldEdge.id, {
                source_handle: newConnection.sourceHandle ?? null,
                target_handle: newConnection.targetHandle ?? null,
              }),
            );
          }
          return true;
        }

        const check = validateCanvasConnection({
          sourceId: newSrcId,
          targetId: newTgtId,
          nodes: get().nodes,
          edges: get().edges,
          excludeEdgeId: oldEdge.id,
          nodeRuntimeById: useRuntimeStore.getState().nodeRuntime,
        });
        if (!check.ok) {
          useRuntimeStore
            .getState()
            .showToast(check.reason || '无法将连线重连到该节点', 'warning');
          return false;
        }

        const newEdgeId = makeId('edg');
        const createdAtIso = new Date().toISOString();
        const prevSlot = oldEdge.data?.slot;
        const nextMeta = stripEdgeMetaForApi(oldEdge.data);
        if (check.resolvedSlot) {
          nextMeta.slot = check.resolvedSlot;
        } else {
          delete nextMeta.slot;
        }
        const reSlotSet = new Set(check.reSlotEdgeIdsToReference ?? []);
        const reSlotVidSet = new Set(check.reSlotEdgeIdsToVideoRef ?? []);
        const reSlottedEdgesPayload: { id: string; meta: Record<string, unknown> }[] = [];
        let oldTargetMutated = false;
        let newTargetMutated = false;

        set((state) => {
          if (
            (oldEdge.target !== newTgtId ||
              oldEdge.source !== newSrcId ||
              prevSlot !== check.resolvedSlot) &&
            (prevSlot === 'first_frame' || prevSlot === 'last_frame')
          ) {
            const oldSrcNd = state.nodes.find((n) => n.id === oldEdge.source);
            const oldTgtNd = state.nodes.find((n) => n.id === oldEdge.target);
            if (
              oldTgtNd &&
              oldTgtNd.type === 'mediaNode' &&
              oldTgtNd.data.modality === 'video' &&
              !oldTgtNd.data.locked
            ) {
              const pKey = prevSlot === 'first_frame' ? 'first_frame_url' : 'last_frame_url';
              const curUrl = oldTgtNd.data.params?.[pKey];
              const srcOut =
                oldSrcNd && oldSrcNd.type === 'mediaNode' ? oldSrcNd.data.output : undefined;
              const candUrls = new Set(
                [srcOut?.url, srcOut?.last_frame_url, srcOut?.thumbnail_url].filter(Boolean),
              );
              if (typeof curUrl === 'string' && (!candUrls.size || candUrls.has(curUrl))) {
                const cleaned = { ...(oldTgtNd.data.params ?? {}) };
                delete cleaned[pKey];
                oldTgtNd.data.params = cleaned;
                if (oldEdge.target === newTgtId) {
                  newTargetMutated = true;
                } else {
                  oldTargetMutated = true;
                }
              }
            }
          }

          if (reSlotSet.size > 0 || reSlotVidSet.size > 0) {
            for (const ed of state.edges) {
              if (reSlotSet.has(ed.id) || reSlotVidSet.has(ed.id)) {
                const nextSl: EdgeSlotKind = reSlotVidSet.has(ed.id) ? 'video_ref' : 'reference';
                const updatedData: LumenEdgeData = { ...(ed.data ?? {}), slot: nextSl };
                ed.data = updatedData;
                reSlottedEdgesPayload.push({
                  id: ed.id,
                  meta: stripEdgeMetaForApi(updatedData),
                });
              }
            }
          }

          if (
            check.targetModelPatch ||
            (check.targetParamsPatch && Object.keys(check.targetParamsPatch).length > 0)
          ) {
            const targetNd = state.nodes.find((n) => n.id === newTgtId);
            if (targetNd && targetNd.type === 'mediaNode') {
              if (check.targetModelPatch) {
                targetNd.data.model = check.targetModelPatch;
                newTargetMutated = true;
              }
              if (check.targetParamsPatch) {
                const nextParams: Record<string, unknown> = {
                  ...(targetNd.data.params ?? {}),
                };
                for (const [pk, pv] of Object.entries(check.targetParamsPatch)) {
                  if (pv === null || pv === undefined) {
                    if (pk in nextParams) {
                      delete nextParams[pk];
                      newTargetMutated = true;
                    }
                  } else if (nextParams[pk] !== pv) {
                    nextParams[pk] = pv;
                    newTargetMutated = true;
                  }
                }
                targetNd.data.params = nextParams;
              }
            }
          }

          const idx = state.edges.findIndex((e) => e.id === oldEdge.id);
          if (idx >= 0) {
            state.edges[idx] = {
              id: newEdgeId,
              type: 'scissorEdge',
              animated: false,
              source: newSrcId,
              target: newTgtId,
              sourceHandle: newConnection.sourceHandle ?? undefined,
              targetHandle: newConnection.targetHandle ?? undefined,
              data: { ...nextMeta, created_at: createdAtIso } as LumenEdgeData,
            };
          }
        });

        if (check.adaptationNotice) {
          useRuntimeStore.getState().showToast(check.adaptationNotice, 'info');
        }

        const canvasId = get().activeCanvasId;
        if (canvasId) {
          const deleteOldEdgePromise = enqueueNodeMutation(oldEdge.target, () =>
            deleteCanvasEdgeApi(canvasId, oldEdge.id),
          );
          if (oldTargetMutated) {
            persistNodeCfgSnapshot(canvasId, oldEdge.target);
          }
          if (newTargetMutated) {
            persistNodeCfgSnapshot(canvasId, newTgtId);
          }
          const prevSrcMutation =
            newSrcId !== newTgtId ? nodePatchQueue.get(newSrcId) : undefined;
          void enqueueNodeMutation(newTgtId, async () => {
            if (oldEdge.target !== newTgtId) {
              await deleteOldEdgePromise.catch(() => {});
            }
            if (prevSrcMutation) {
              await prevSrcMutation.catch(() => {});
            }
            if (reSlottedEdgesPayload.length > 0) {
              await Promise.allSettled(
                reSlottedEdgesPayload.map((item) =>
                  updateCanvasEdgeApi(canvasId, item.id, { edge_meta: item.meta }),
                ),
              );
            }
            const createdEdge = await createCanvasEdgeApi(canvasId, {
              id: newEdgeId,
              source_node_id: newSrcId,
              target_node_id: newTgtId,
              source_handle: newConnection.sourceHandle ?? null,
              target_handle: newConnection.targetHandle ?? null,
              ...(Object.keys(nextMeta).length > 0 ? { edge_meta: nextMeta } : {}),
            });
            if (createdEdge && (createdEdge.id !== newEdgeId || createdEdge.created_at)) {
              if (get().activeCanvasId !== canvasId) return;
              let edgeFound = false;
              runWithoutTemporalHistory(() => {
                set((state) => {
                  if (state.activeCanvasId !== canvasId) return;
                  const idx = state.edges.findIndex((e) => e.id === newEdgeId);
                  if (idx >= 0) {
                    edgeFound = true;
                    if (createdEdge.id && createdEdge.id !== newEdgeId) {
                      state.edges[idx].id = createdEdge.id;
                    }
                    if (createdEdge.created_at) {
                      state.edges[idx].data = {
                        ...(state.edges[idx].data ?? {}),
                        created_at: createdEdge.created_at,
                      };
                    }
                  }
                });
              });
              if (
                !edgeFound &&
                get().activeCanvasId === canvasId &&
                createdEdge.id &&
                createdEdge.id !== newEdgeId
              ) {
                deleteCanvasEdgeApi(canvasId, createdEdge.id).catch(() => {});
              }
            }
          });
        }
        return true;
      },

      updateEdgeSlot: (edgeId, nextSlot) => {
        if (!get().canEditActiveCanvas) return false;
        const curEdges = get().edges;
        const edge = curEdges.find((e) => e.id === edgeId);
        if (!edge) return false;
        const prevSlot = edge.data?.slot;
        if (prevSlot === nextSlot) return true;

        const persistNodeCfgSnapshot = (canvasId: string, nodeId: string) => {
          const committed = get().nodes.find((n) => n.id === nodeId);
          if (!canvasId || !committed || committed.type !== 'mediaNode') return;
          const d = committed.data;
          void enqueueNodeMutation(nodeId, () =>
            updateCanvasNodeApi(canvasId, nodeId, {
              config: {
                prompt: d.prompt,
                model: d.model ?? null,
                params: d.params ?? {},
                pin_color: d.pinColor ?? null,
                pin_colors: d.pinColors ?? [],
                card_color: d.cardColor ?? 'default',
                locked: Boolean(d.locked),
                agent_name: d.agentName,
                agent_color: d.agentColor,
                agent_role: d.agentRole,
              },
            }),
          );
        };

        // One-click swap when switching `first_frame <-> last_frame` and a sibling edge holds `nextSlot`
        if (
          (nextSlot === 'first_frame' || nextSlot === 'last_frame') &&
          (prevSlot === 'first_frame' || prevSlot === 'last_frame')
        ) {
          const otherEdge = curEdges.find(
            (e) => e.id !== edgeId && e.target === edge.target && e.data?.slot === nextSlot,
          );
          if (otherEdge) {
            const tgtNode = get().nodes.find((n) => n.id === edge.target);
            const rtStatus = useRuntimeStore.getState().nodeRuntime[edge.target]?.status;
            if (
              tgtNode &&
              tgtNode.type === 'mediaNode' &&
              (tgtNode.data.locked || rtStatus === 'generating')
            ) {
              useRuntimeStore
                .getState()
                .showToast('目标视频节点已锁定或正在生成中，无法互换首尾帧', 'warning');
              return false;
            }
            let e1Meta: Record<string, unknown> = {};
            let e2Meta: Record<string, unknown> = {};
            set((state) => {
              const e1 = state.edges.find((e) => e.id === edgeId);
              const e2 = state.edges.find((e) => e.id === otherEdge.id);
              if (e1 && e2) {
                e1.data = { ...(e1.data ?? {}), slot: nextSlot };
                e2.data = { ...(e2.data ?? {}), slot: prevSlot };
                e1Meta = stripEdgeMetaForApi(e1.data);
                e2Meta = stripEdgeMetaForApi(e2.data);
              }
              const tNd = state.nodes.find((n) => n.id === edge.target);
              if (tNd && tNd.type === 'mediaNode' && tNd.data.modality === 'video') {
                const nextP: Record<string, unknown> = {
                  ...(tNd.data.params ?? {}),
                  video_mode: 'first_last',
                };
                delete nextP.omni_reference_task_type;
                for (const [srcNodeId, sl] of [
                  [edge.source, nextSlot],
                  [otherEdge.source, prevSlot],
                ] as const) {
                  const sNd = state.nodes.find((n) => n.id === srcNodeId);
                  const sUrl =
                    sNd && sNd.type === 'mediaNode'
                      ? sNd.data.output?.url || sNd.data.output?.thumbnail_url || ''
                      : '';
                  const pKey = sl === 'first_frame' ? 'first_frame_url' : 'last_frame_url';
                  if (sUrl) nextP[pKey] = sUrl;
                  else delete nextP[pKey];
                }
                tNd.data.params = nextP;
              }
            });
            const canvasId = get().activeCanvasId;
            if (canvasId) {
              void enqueueNodeMutation(edge.target, () =>
                updateCanvasEdgeApi(canvasId, edgeId, { edge_meta: e1Meta }),
              );
              void enqueueNodeMutation(otherEdge.target, () =>
                updateCanvasEdgeApi(canvasId, otherEdge.id, { edge_meta: e2Meta }),
              );
              persistNodeCfgSnapshot(canvasId, edge.target);
            }
            useRuntimeStore.getState().showToast('已互换首帧与尾帧', 'info');
            return true;
          }
        }

        const check = validateCanvasConnection({
          sourceId: edge.source,
          targetId: edge.target,
          nodes: get().nodes,
          edges: curEdges,
          requestedSlot: nextSlot,
          excludeEdgeId: edgeId,
          nodeRuntimeById: useRuntimeStore.getState().nodeRuntime,
        });
        if (!check.ok) {
          useRuntimeStore
            .getState()
            .showToast(check.reason || '无法切换该连线槽位', 'warning');
          return false;
        }

        const resolvedSlot = check.resolvedSlot ?? nextSlot;
        const reSlotSet = new Set(check.reSlotEdgeIdsToReference ?? []);
        const reSlotVidSet = new Set(check.reSlotEdgeIdsToVideoRef ?? []);
        const reSlottedEdgesPayload: { id: string; meta: Record<string, unknown> }[] = [];
        let persistedMeta: Record<string, unknown> = {};
        let targetNodeMutated = false;

        set((state) => {
          if (reSlotSet.size > 0 || reSlotVidSet.size > 0) {
            for (const ed of state.edges) {
              if (reSlotSet.has(ed.id) || reSlotVidSet.has(ed.id)) {
                const nextSl: EdgeSlotKind = reSlotVidSet.has(ed.id) ? 'video_ref' : 'reference';
                const updatedData: LumenEdgeData = { ...(ed.data ?? {}), slot: nextSl };
                ed.data = updatedData;
                reSlottedEdgesPayload.push({
                  id: ed.id,
                  meta: stripEdgeMetaForApi(updatedData),
                });
              }
            }
          }
          const targetEdge = state.edges.find((e) => e.id === edgeId);
          if (targetEdge) {
            const merged = { ...(targetEdge.data ?? {}), slot: resolvedSlot };
            targetEdge.data = merged;
            persistedMeta = stripEdgeMetaForApi(merged);
          }
          if (
            check.targetModelPatch ||
            (check.targetParamsPatch && Object.keys(check.targetParamsPatch).length > 0)
          ) {
            const tNd = state.nodes.find((n) => n.id === edge.target);
            if (tNd && tNd.type === 'mediaNode') {
              if (check.targetModelPatch) {
                tNd.data.model = check.targetModelPatch;
                targetNodeMutated = true;
              }
              if (check.targetParamsPatch) {
                const nextParams: Record<string, unknown> = {
                  ...(tNd.data.params ?? {}),
                };
                for (const [pk, pv] of Object.entries(check.targetParamsPatch)) {
                  if (pv === null || pv === undefined) {
                    if (pk in nextParams) {
                      delete nextParams[pk];
                      targetNodeMutated = true;
                    }
                  } else if (nextParams[pk] !== pv) {
                    nextParams[pk] = pv;
                    targetNodeMutated = true;
                  }
                }
                tNd.data.params = nextParams;
              }
            }
          }
        });

        if (check.adaptationNotice) {
          useRuntimeStore.getState().showToast(check.adaptationNotice, 'info');
        }

        const canvasId = get().activeCanvasId;
        if (canvasId) {
          void enqueueNodeMutation(edge.target, () =>
            updateCanvasEdgeApi(canvasId, edgeId, { edge_meta: persistedMeta }),
          );
          for (const item of reSlottedEdgesPayload) {
            void enqueueNodeMutation(edge.target, () =>
              updateCanvasEdgeApi(canvasId, item.id, { edge_meta: item.meta }),
            );
          }
          if (targetNodeMutated) {
            persistNodeCfgSnapshot(canvasId, edge.target);
          }
        }
        return true;
      },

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

      addNode: (modality, position, initialPatch) => {
        if (!get().canEditActiveCanvas) return '';
        const existingNodes = get().nodes;
        const pos = position ?? {
          x: 240 + (existingNodes.length % 4) * 290,
          y: 160 + Math.floor(existingNodes.length / 4) * 270,
        };
        const { node, apiPayload } = buildNewMediaNode(existingNodes, modality, pos, initialPatch);
        const nodeId = node.id;

        set((state) => {
          state.nodes.push(node);
        });

        const canvasId = get().activeCanvasId;
        if (canvasId) {
          void enqueueNodeMutation(nodeId, () => createCanvasNodeApi(canvasId, apiPayload));
        }
        return nodeId;
      },

      branchDownstreamNode: (sourceNodeId, modality, edgeMeta, extraPatch) => {
        if (!get().canEditActiveCanvas) return '';
        const curNodes = get().nodes;
        const src = curNodes.find((n) => n.id === sourceNodeId);
        const bibleDefaultRatio = get().canvasSettings.production_bible?.default_ratio ?? null;
        const explicitPatchRatio = parseAspectRatioValue(extraPatch?.params?.ratio);
        const aspectHint =
          explicitPatchRatio ?? resolveNodeAspectRatioHint(src, bibleDefaultRatio);
        const targetDims = resolveAspectAwareTargetDimensions(modality, aspectHint);
        const srcW = src
          ? (src.measured?.width ??
              (src.type === 'mediaNode'
                ? (src.data.cardWidth ?? defaultModalityCardWidth(src.data.modality))
                : undefined) ??
              280)
          : 280;
        const rawPos = src
          ? { x: src.position.x + srcW + 64, y: src.position.y }
          : { x: 420, y: 200 };
        const pos = findAspectAwareBranchPosition(rawPos, curNodes, targetDims);
        let initialPatch: Partial<MediaNodeData> | undefined;
        if (
          modality === 'video' &&
          src &&
          src.type === 'mediaNode' &&
          src.data.modality === 'image'
        ) {
          const imgUrl = src.data.output?.url || src.data.output?.thumbnail_url;
          initialPatch = {
            params: {
              video_mode: 'first_last',
              ...(imgUrl ? { first_frame_url: imgUrl } : {}),
            },
          };
        } else if (modality === 'audio' && src && src.type === 'mediaNode') {
          const pStatus = useRuntimeStore.getState().providerStatus;
          const mediaTier = usePreferencesStore.getState().mediaQualityTier;
          const hasDashKey = Boolean(
            pStatus?.dashscopeKeyEnabled ??
              pStatus?.dashscopeAudioEnabled ??
              pStatus?.dashscopeEnabled,
          );
          if (pStatus?.loaded) {
            if (src.data.modality === 'video' && !pStatus.arkEnabled) {
              useRuntimeStore
                .getState()
                .showToast('参考视频配音与视频翻配需先在设置中配置火山方舟 API Key', 'info');
              return '';
            }
            if (src.data.modality === 'image' && !pStatus.arkEnabled && !pStatus.speechEnabled) {
              useRuntimeStore
                .getState()
                .showToast('看图配乐需先在设置中配置火山方舟或豆包语音服务 API Key', 'info');
              return '';
            }
            if (src.data.modality === 'audio') {
              const reqTask = String(
                extraPatch?.params?.audio_task_type ?? extraPatch?.params?.purpose ?? '',
              )
                .trim()
                .toLowerCase();
              if (reqTask === 'separate' && !pStatus.arkEnabled) {
                useRuntimeStore
                  .getState()
                  .showToast('音频分轨需先在设置中配置火山方舟 API Key', 'info');
                return '';
              }
              if (
                reqTask !== 'separate' &&
                !pStatus.arkEnabled &&
                !pStatus.speechEnabled &&
                !hasDashKey &&
                !pStatus.volcengineIclEnabled
              ) {
                useRuntimeStore
                  .getState()
                  .showToast(
                    '参考音频音色克隆需先在设置中配置火山方舟、豆包语音或阿里云百炼 API Key',
                    'info',
                  );
                return '';
              }
            }
          }
          if (src.data.modality === 'video') {
            const targetAudioModel =
              !pStatus?.loaded || pStatus.arkEnabled
                ? SEED_AUDIO_1_5_MODEL_ID
                : resolveSmartDefaultNodeModel('audio', pStatus, mediaTier);
            const extraPurpose = String(
              extraPatch?.params?.purpose ?? extraPatch?.params?.audio_task_type ?? '',
            )
              .trim()
              .toLowerCase();
            initialPatch = {
              model: targetAudioModel,
              params: {
                purpose: 'voice',
                audio_task_type: 'generate',
                ...(isSeedAudio15Model(targetAudioModel)
                  ? { include_video: extraPurpose === 'dubbing' }
                  : {}),
              },
            };
          } else if (src.data.modality === 'audio') {
            const cloneCapableModel =
              pStatus?.loaded && !pStatus.speechEnabled && !pStatus.arkEnabled && hasDashKey
                ? mediaTier === 'quality'
                  ? 'dashscope:cosyvoice-v3-plus'
                  : 'dashscope:cosyvoice-v3-flash'
                : pStatus?.loaded &&
                    !pStatus.speechEnabled &&
                    !pStatus.arkEnabled &&
                    !hasDashKey &&
                    pStatus.volcengineIclEnabled
                  ? 'volcengine:seed-icl-2.0'
                  : undefined;
            initialPatch = {
              ...(cloneCapableModel ? { model: cloneCapableModel } : {}),
              params: { purpose: 'voice' },
            };
          } else if (src.data.modality === 'image') {
            initialPatch = { params: { purpose: 'music' } };
          }
        }
        if (extraPatch) {
          initialPatch = {
            ...initialPatch,
            ...extraPatch,
            params: {
              ...(initialPatch?.params ?? {}),
              ...(extraPatch.params ?? {}),
            },
          };
        }
        const newNodeId = get().addNode(modality, pos, initialPatch);
        runWithoutTemporalHistory(() => {
          get().onConnect(
            {
              source: sourceNodeId,
              target: newNodeId,
              sourceHandle: null,
              targetHandle: null,
            },
            edgeMeta,
          );
        });
        return newNodeId;
      },

      branchUpstreamNode: (targetNodeId, modality) => {
        if (!get().canEditActiveCanvas) return '';
        const curNodes = get().nodes;
        const tgt = curNodes.find((n) => n.id === targetNodeId);
        const bibleDefaultRatio = get().canvasSettings.production_bible?.default_ratio ?? null;
        const aspectHint = resolveNodeAspectRatioHint(tgt, bibleDefaultRatio);
        const targetDims = resolveAspectAwareTargetDimensions(modality, aspectHint);
        const newW = targetDims.width;
        const rawPos = tgt
          ? { x: tgt.position.x - newW - 64, y: tgt.position.y }
          : { x: 120, y: 200 };
        const pos = findAspectAwareBranchPosition(rawPos, curNodes, targetDims);
        const newNodeId = get().addNode(modality, pos);
        runWithoutTemporalHistory(() => {
          get().onConnect({
            source: newNodeId,
            target: targetNodeId,
            sourceHandle: null,
            targetHandle: null,
          });
        });
        return newNodeId;
      },

      fanInDownstreamNode: (sourceNodeIds, modality) => {
        if (!get().canEditActiveCanvas) return '';
        const sources = get().nodes.filter((n) => sourceNodeIds.includes(n.id));
        const maxX = sources.length > 0 ? Math.max(...sources.map((s) => s.position.x)) : 260;
        const avgY =
          sources.length > 0
            ? sources.reduce((acc, s) => acc + s.position.y, 0) / sources.length
            : 200;
        const newNodeId = get().addNode(modality, { x: maxX + 330, y: avgY });
        runWithoutTemporalHistory(() => {
          for (const sid of sourceNodeIds) {
            get().onConnect({
              source: sid,
              target: newNodeId,
              sourceHandle: null,
              targetHandle: null,
            });
          }
        });
        return newNodeId;
      },

      updateGroupData: (nodeId, patch) => {
        if (!get().canEditActiveCanvas) return;
        let snapshot: { title: string; color: string; memberNodeIds: string[] } | null = null;
        set((state) => {
          const target = state.nodes.find((n) => n.id === nodeId);
          if (target && target.type === 'groupNode') {
            target.data = { ...target.data, ...patch };
            snapshot = {
              title: target.data.title || '新建组',
              color: target.data.color ?? 'slate',
              memberNodeIds: [...(target.data.memberNodeIds ?? [])],
            };
          }
        });
        const canvasId = get().activeCanvasId;
        if (canvasId && snapshot) {
          const snap: { title: string; color: string; memberNodeIds: string[] } = snapshot;
          void enqueueNodeMutation(nodeId, () =>
            updateCanvasNodeApi(canvasId, nodeId, {
              title: snap.title,
              config: {
                is_group: true,
                group_color: snap.color,
                member_node_ids: snap.memberNodeIds,
              },
            }),
          );
        }
      },

      duplicateNode: (nodeId) => {
        if (!get().canEditActiveCanvas) return null;
        const target = get().nodes.find((n) => n.id === nodeId);
        if (!target || target.type !== 'mediaNode') return null;
        return get().addNode(
          target.data.modality,
          { x: target.position.x + 48, y: target.position.y + 48 },
          {
            ...target.data,
            timelineSpec: target.data.timelineSpec,
            title: `${target.data.title} (副本)`,
            locked: false,
          },
        );
      },

      splitVersionToNewNode: (nodeId, versionItem) => {
        if (!get().canEditActiveCanvas) return null;
        const target = get().nodes.find((n) => n.id === nodeId);
        if (!target || target.type !== 'mediaNode') return null;
        const verRec = versionItem as unknown as Record<string, unknown>;
        const normVersionModel = tryNormalizeNodeModel(target.data.modality, versionItem.model_id);
        const validModels = NODE_MODEL_LISTS[target.data.modality];
        const resolvedModel =
          normVersionModel &&
          (validModels.some((m) => m.id === normVersionModel) ||
            /^volcengine:ep-/i.test(normVersionModel))
            ? normVersionModel
            : target.data.model;
        const newId = get().addNode(
          target.data.modality,
          { x: target.position.x + 300, y: target.position.y + 40 },
          {
            modality: target.data.modality,
            title: `${target.data.title} · v${versionItem.version}`,
            executionMode: 'manual',
            prompt: versionItem.prompt,
            model: resolvedModel,
            output: {
              text: versionItem.text,
              url: versionItem.url,
              thumbnail_url: versionItem.thumbnail_url,
              mime_type: versionItem.mime_type,
              model_id: versionItem.model_id,
              ...(typeof versionItem.is_draft === 'boolean'
                ? { is_draft: versionItem.is_draft }
                : {}),
              resolution: versionItem.resolution,
              ...(verRec.seed !== undefined ? { seed: verRec.seed as number } : {}),
              ...(typeof verRec.vendor_task_id === 'string' && verRec.vendor_task_id
                ? { vendor_task_id: verRec.vendor_task_id }
                : {}),
              ...(typeof verRec.last_frame_url === 'string'
                ? { last_frame_url: verRec.last_frame_url }
                : {}),
              ...(typeof verRec.duration === 'number' ? { duration: verRec.duration } : {}),
              ...(typeof verRec.transcript === 'string' ? { transcript: verRec.transcript } : {}),
              ...(typeof verRec.track_type === 'string' && verRec.track_type
                ? { track_type: verRec.track_type }
                : {}),
              ...(typeof verRec.track_description === 'string' && verRec.track_description
                ? { track_description: verRec.track_description }
                : {}),
              ...(typeof verRec.dubbed_video_url === 'string' && verRec.dubbed_video_url
                ? { dubbed_video_url: verRec.dubbed_video_url }
                : {}),
              active_version: 1,
              versions: [{ ...versionItem, version: 1 }],
            } as MediaNodeData['output'],
          },
        );
        if (newId) {
          useRuntimeStore.getState().setNodeRuntime(newId, { status: 'done', progress: 100 });
        }
        return newId;
      },

      switchNodeActiveVersion: (nodeId, versionNumber) => {
        const canvasId = get().activeCanvasId;
        let didUpdate = false;
        set((state) => {
          const target = state.nodes.find((n) => n.id === nodeId);
          if (!target || target.type !== 'mediaNode') return;
          const versions = target.data.output?.versions ?? [];
          const picked = versions.find((v) => v.version === versionNumber);
          if (!picked) return;
          const pickedRec = picked as unknown as Record<string, unknown>;
          const nextPrompt = picked.prompt || target.data.prompt;
          target.data.prompt = nextPrompt;
          const prevOutRec = (target.data.output ?? {}) as Record<string, unknown>;
          const optStr = (val: unknown): string | null =>
            typeof val === 'string' && val ? val : null;
          const nextOutput: Record<string, unknown> = {
            ...prevOutRec,
            prompt: nextPrompt,
            text: picked.text ?? null,
            url: picked.url ?? null,
            thumbnail_url: optStr(picked.thumbnail_url),
            mime_type: picked.mime_type ?? null,
            model_id: picked.model_id ?? null,
            is_draft: Boolean(picked.is_draft),
            vendor_task_id: optStr(pickedRec.vendor_task_id),
            track_type: optStr(pickedRec.track_type),
            track_description: optStr(pickedRec.track_description),
            dubbed_video_url: optStr(pickedRec.dubbed_video_url),
            resolution: optStr(pickedRec.resolution),
            ratio: optStr(pickedRec.ratio),
            output_format: optStr(pickedRec.output_format),
            seed:
              pickedRec.seed !== undefined && pickedRec.seed !== null
                ? (pickedRec.seed as number)
                : null,
            last_frame_url: optStr(pickedRec.last_frame_url),
            duration: typeof pickedRec.duration === 'number' ? pickedRec.duration : null,
            transcript: typeof pickedRec.transcript === 'string' ? pickedRec.transcript : null,
            subtitle_srt: typeof pickedRec.subtitle_srt === 'string' ? pickedRec.subtitle_srt : null,
            subtitle_source_srt:
              typeof pickedRec.subtitle_source_srt === 'string'
                ? pickedRec.subtitle_source_srt
                : null,
            subtitle_text:
              typeof pickedRec.subtitle_text === 'string' ? pickedRec.subtitle_text : null,
            ...('object_key' in prevOutRec || 'object_key' in pickedRec
              ? { object_key: (pickedRec.object_key as string | null | undefined) ?? null }
              : {}),
            active_version: versionNumber,
            active_version_id: optStr(pickedRec.id) ?? null,
            versions,
          };
          target.data.output = nextOutput as MediaNodeData['output'];
          didUpdate = true;
        });
        if (!didUpdate) return;
        const switchSeq = (nodeVersionSwitchSeq.get(nodeId) ?? 0) + 1;
        nodeVersionSwitchSeq.set(nodeId, switchSeq);
        const committed = get().nodes.find((n) => n.id === nodeId);
        if (committed?.type === 'mediaNode') {
          stopStaleAudioForNode(nodeId, committed.data.output?.url);
        }
        if (
          get().canEditActiveCanvas &&
          canvasId &&
          committed &&
          committed.type === 'mediaNode' &&
          committed.data.output
        ) {
          const d = committed.data;
          const payload = {
            title: d.title,
            execution_mode: d.executionMode,
            config: {
              prompt: d.prompt,
              model: d.model,
              params: d.params ?? {},
              pin_color: d.pinColor ?? null,
              pin_colors: d.pinColors ?? [],
              card_color: d.cardColor ?? 'default',
              locked: Boolean(d.locked),
              agent_name: d.agentName,
              agent_color: d.agentColor,
              agent_role: d.agentRole,
            },
            output: d.output as Record<string, unknown>,
          };
          void enqueueNodeMutation(nodeId, async () => {
            if (nodeVersionSwitchSeq.get(nodeId) !== switchSeq) return;
            const updated = await updateCanvasNodeApi(canvasId, nodeId, payload);
            if (!updated || nodeVersionSwitchSeq.get(nodeId) !== switchSeq) return;
            runWithoutTemporalHistory(() => {
              if (
                get().activeCanvasId === canvasId &&
                nodeVersionSwitchSeq.get(nodeId) === switchSeq
              ) {
                get().upsertServerNodesAndEdges(
                  [updated as unknown as Record<string, unknown>],
                  [],
                );
              }
            });
          });
        }
      },

      hasPendingNodeMutation: (nodeId) => nodePatchQueue.has(nodeId),

      updateNodeData: (nodeId, patch, persist = true) => {
        if (persist && !get().canEditActiveCanvas) {
          return Promise.resolve();
        }
        let didUpdate = false;
        const applyUpdate = () => {
          set((state) => {
            const target = state.nodes.find((n) => n.id === nodeId);
            if (target && target.type === 'mediaNode') {
              const nextPatch = { ...patch };
              if ('pinColors' in nextPatch && Array.isArray(nextPatch.pinColors)) {
                nextPatch.pinColor = nextPatch.pinColors[0] ?? null;
              } else if ('pinColor' in nextPatch && !('pinColors' in nextPatch)) {
                nextPatch.pinColors = nextPatch.pinColor ? [nextPatch.pinColor] : [];
              }
              target.data = { ...target.data, ...nextPatch };
              if ('locked' in nextPatch) {
                target.draggable = Boolean(target.data.locked) ? false : undefined;
              }
              didUpdate = true;
            }
          });
        };
        if (!persist) {
          const temporal = useCanvasStore.temporal.getState();
          const wasTracking = temporal.isTracking;
          if (wasTracking) temporal.pause();
          try {
            applyUpdate();
          } finally {
            if (wasTracking) temporal.resume();
          }
        } else {
          applyUpdate();
        }
        const canvasId = get().activeCanvasId;
        const committed = didUpdate ? get().nodes.find((n) => n.id === nodeId) : undefined;
        if (didUpdate && 'output' in patch && committed?.type === 'mediaNode') {
          nodeVersionSwitchSeq.set(nodeId, (nodeVersionSwitchSeq.get(nodeId) ?? 0) + 1);
          stopStaleAudioForNode(nodeId, committed.data.output?.url);
        }
        if (persist && canvasId && committed && committed.type === 'mediaNode') {
          const d = committed.data;
          const payload = {
            title: d.title,
            execution_mode: d.executionMode,
            config: {
              prompt: d.prompt,
              model: d.model,
              params: d.params ?? {},
              pin_color: d.pinColor ?? null,
              pin_colors: d.pinColors ?? [],
              card_color: d.cardColor ?? 'default',
              locked: Boolean(d.locked),
              agent_name: d.agentName,
              agent_color: d.agentColor,
              agent_role: d.agentRole,
            },
            ...(patch.output ? { output: d.output as Record<string, unknown> } : {}),
          };
          return enqueueNodeMutation(nodeId, () =>
            updateCanvasNodeApi(canvasId, nodeId, payload),
          );
        }
        return persist ? (nodePatchQueue.get(nodeId) ?? Promise.resolve()) : Promise.resolve();
      },

      upsertServerNodesAndEdges: (rawNodes, rawEdges) => {
        const temporal = useCanvasStore.temporal.getState();
        const wasTracking = temporal.isTracking;
        let structuralChange = false;
        if (wasTracking) temporal.pause();
        try {
          set((state) => {
            const byId = new Map<string, number>();
            state.nodes.forEach((n, idx) => byId.set(n.id, idx));

            for (const rn of rawNodes) {
              if (!rn || rn.id == null) continue;
              const id = String(rn.id);
              const cfg =
                rn.config && typeof rn.config === 'object'
                  ? (rn.config as Record<string, unknown>)
                  : {};

              const isGroup = Boolean(cfg.is_group);
              const existingIdx = byId.get(id);
              const hasPosX = typeof rn.position_x === 'number';
              const hasPosY = typeof rn.position_y === 'number';
              const hasWidth = typeof rn.width === 'number';
              const hasHeight = typeof rn.height === 'number';
              const hasTitle = typeof rn.title === 'string';

              if (isGroup) {
                const hasColor = typeof cfg.group_color === 'string';
                const hasMembers = Array.isArray(cfg.member_node_ids);
                const nextMembers = hasMembers
                  ? (cfg.member_node_ids as unknown[]).map(String)
                  : undefined;

                if (existingIdx !== undefined) {
                  const prev = state.nodes[existingIdx];
                  if (prev.type === 'groupNode') {
                    const hasPendingGroupPatch = nodePatchQueue.has(id);
                    if (!prev.dragging && !hasPendingGroupPatch) {
                      const nextX = hasPosX ? Number(rn.position_x) : prev.position.x;
                      const nextY = hasPosY ? Number(rn.position_y) : prev.position.y;
                      if (nextX !== prev.position.x || nextY !== prev.position.y) {
                        prev.position = { x: nextX, y: nextY };
                      }
                    }
                    if (!hasPendingGroupPatch) {
                      const nextWidth = hasWidth ? Number(rn.width) : prev.style?.width;
                      const nextHeight = hasHeight ? Number(rn.height) : prev.style?.height;
                      if (
                        nextWidth !== prev.style?.width ||
                        nextHeight !== prev.style?.height ||
                        prev.style?.zIndex !== -1
                      ) {
                        prev.style = {
                          ...prev.style,
                          ...(hasWidth ? { width: Number(rn.width) } : {}),
                          ...(hasHeight ? { height: Number(rn.height) } : {}),
                          zIndex: -1,
                        };
                      }
                      const nextTitle = hasTitle ? String(rn.title) || '新建组' : prev.data.title;
                      const nextColor = hasColor ? String(cfg.group_color) : prev.data.color;
                      const nextGroupMembers =
                        nextMembers !== undefined ? nextMembers : prev.data.memberNodeIds;
                      if (
                        nextTitle !== prev.data.title ||
                        nextColor !== prev.data.color ||
                        !areStringArraysEqual(prev.data.memberNodeIds, nextGroupMembers)
                      ) {
                        prev.data = {
                          ...prev.data,
                          title: nextTitle,
                          color: nextColor,
                          memberNodeIds: nextGroupMembers,
                        };
                      }
                    }
                  } else {
                    structuralChange = true;
                    state.nodes[existingIdx] = {
                      id,
                      type: 'groupNode',
                      position: {
                        x: hasPosX ? Number(rn.position_x) : prev.position.x,
                        y: hasPosY ? Number(rn.position_y) : prev.position.y,
                      },
                      style: {
                        width: hasWidth ? Number(rn.width) : 560,
                        height: hasHeight ? Number(rn.height) : 340,
                        zIndex: -1,
                      },
                      data: {
                        title: hasTitle && String(rn.title) ? String(rn.title) : '新建组',
                        color: hasColor ? String(cfg.group_color) : 'slate',
                        memberNodeIds: nextMembers ?? [],
                      },
                    };
                  }
                } else {
                  structuralChange = true;
                  const newGroup: LumenGroupNode = {
                    id,
                    type: 'groupNode',
                    position: {
                      x: hasPosX ? Number(rn.position_x) : 200,
                      y: hasPosY ? Number(rn.position_y) : 160,
                    },
                    style: {
                      width: hasWidth ? Number(rn.width) : 560,
                      height: hasHeight ? Number(rn.height) : 340,
                      zIndex: -1,
                    },
                    data: {
                      title: hasTitle && String(rn.title) ? String(rn.title) : '新建组',
                      color: hasColor ? String(cfg.group_color) : 'slate',
                      memberNodeIds: nextMembers ?? [],
                    },
                  };
                  // Put new group nodes at front so they render behind media nodes
                  state.nodes.unshift(newGroup);
                  for (const [key, idx] of byId.entries()) {
                    byId.set(key, idx + 1);
                  }
                  byId.set(id, 0);
                }
                continue;
              }

              // Media node upsert (preserve existing fields on partial patches)
              const hasPins = 'pin_colors' in cfg || 'pin_color' in cfg;
              let resolvedPins: Exclude<PinColor, null>[] | undefined;
              if (hasPins) {
                const rawPins = Array.isArray(cfg.pin_colors)
                  ? (cfg.pin_colors as Exclude<PinColor, null>[])
                  : [];
                const legacyPin = (cfg.pin_color as PinColor | undefined) ?? null;
                resolvedPins = rawPins.length > 0 ? rawPins : legacyPin ? [legacyPin] : [];
              }

              const hasOutput =
                'output' in rn && rn.output !== undefined && rn.output !== null && typeof rn.output === 'object';
              const hasStyleObj =
                'style' in rn && rn.style !== undefined && rn.style !== null && typeof rn.style === 'object';

              if (existingIdx !== undefined) {
                const prev = state.nodes[existingIdx];
                if (prev.type === 'mediaNode') {
                  const hasPendingPatch = nodePatchQueue.has(id);
                  const isActivelyTyping =
                    useRuntimeStore.getState().localEditingNodeId === id;
                  if (!prev.dragging && !hasPendingPatch) {
                    const nextX = hasPosX ? Number(rn.position_x) : prev.position.x;
                    const nextY = hasPosY ? Number(rn.position_y) : prev.position.y;
                    if (nextX !== prev.position.x || nextY !== prev.position.y) {
                      prev.position = { x: nextX, y: nextY };
                    }
                  }
                  if (hasStyleObj && !hasPendingPatch) {
                    const nextStyle = {
                      ...prev.style,
                      ...(rn.style as Record<string, unknown>),
                    };
                    if (!isJsonValueEqual(prev.style, nextStyle)) {
                      prev.style = nextStyle;
                    }
                  }
                  const effModality: NodeModality =
                    typeof rn.node_type === 'string'
                      ? normalizeNodeModality(rn.node_type, prev.data.modality)
                      : prev.data.modality;
                  const nextTitle =
                    !hasPendingPatch && hasTitle && String(rn.title).length > 0
                      ? String(rn.title)
                      : prev.data.title;
                  const nextExecMode =
                    !hasPendingPatch && typeof rn.execution_mode === 'string'
                      ? (rn.execution_mode as 'manual' | 'agent')
                      : prev.data.executionMode;
                  const nextPrompt =
                    'prompt' in cfg && !hasPendingPatch && !isActivelyTyping
                      ? String(cfg.prompt ?? '')
                      : prev.data.prompt;
                  const nextModel =
                    'model' in cfg && !hasPendingPatch
                      ? tryNormalizeNodeModel(effModality, cfg.model)
                      : prev.data.model;
                  const incomingParams =
                    !hasPendingPatch &&
                    'params' in cfg &&
                    cfg.params &&
                    typeof cfg.params === 'object'
                      ? (cfg.params as Record<string, unknown>)
                      : undefined;
                  const paramsChanged =
                    incomingParams !== undefined &&
                    !isJsonValueEqual(prev.data.params, incomingParams);
                  const nextLocked =
                    !hasPendingPatch && 'locked' in cfg
                      ? Boolean(cfg.locked)
                      : prev.data.locked;
                  const pinsChanged =
                    !hasPendingPatch &&
                    resolvedPins !== undefined &&
                    (!areStringArraysEqual(prev.data.pinColors, resolvedPins) ||
                      (resolvedPins[0] ?? null) !== (prev.data.pinColor ?? null));
                  const nextCardColor =
                    !hasPendingPatch &&
                    'card_color' in cfg &&
                    typeof cfg.card_color === 'string'
                      ? (cfg.card_color as TextCardColor)
                      : prev.data.cardColor;
                  const nextCardWidth =
                    !hasPendingPatch && hasWidth ? Number(rn.width) : prev.data.cardWidth;
                  const nextCardHeight =
                    !hasPendingPatch && hasHeight ? Number(rn.height) : prev.data.cardHeight;
                  const nextAgentName =
                    'agent_name' in cfg
                      ? (cfg.agent_name as string | undefined)
                      : prev.data.agentName;
                  const nextAgentColor =
                    'agent_color' in cfg
                      ? (cfg.agent_color as string | undefined)
                      : prev.data.agentColor;
                  const nextAgentRole =
                    'agent_role' in cfg
                      ? (cfg.agent_role as string | undefined)
                      : prev.data.agentRole;
                  const nextCreatedAt =
                    typeof rn.created_at === 'string' && rn.created_at
                      ? rn.created_at
                      : prev.data.created_at;
                  let incomingOutput = hasOutput
                    ? (rn.output as MediaNodeData['output'])
                    : undefined;
                  // Preserve already-loaded full version history across trimmed bootstrap reconciles
                  // when server reports identical version count, max version, and active output.
                  if (
                    incomingOutput &&
                    incomingOutput.versions_trimmed &&
                    prev.data.output &&
                    !prev.data.output.versions_trimmed &&
                    Array.isArray(prev.data.output.versions) &&
                    typeof incomingOutput.versions_count === 'number' &&
                    typeof incomingOutput.versions_max_version === 'number' &&
                    prev.data.output.versions.length === incomingOutput.versions_count &&
                    (prev.data.output.active_version_id ?? null) ===
                      (incomingOutput.active_version_id ?? null) &&
                    prev.data.output.active_version === incomingOutput.active_version &&
                    prev.data.output.url === incomingOutput.url &&
                    prev.data.output.text === incomingOutput.text
                  ) {
                    let prevMaxVer: number | null = null;
                    for (const v of prev.data.output.versions) {
                      if (typeof v?.version === 'number' && Number.isFinite(v.version)) {
                        prevMaxVer =
                          prevMaxVer === null ? v.version : Math.max(prevMaxVer, v.version);
                      }
                    }
                    const resolvedPrevMaxVer = prevMaxVer ?? prev.data.output.versions.length;
                    if (resolvedPrevMaxVer === incomingOutput.versions_max_version) {
                      incomingOutput = {
                        ...incomingOutput,
                        versions: prev.data.output.versions,
                        versions_trimmed: false,
                      };
                    }
                  }
                  const outputChanged =
                    incomingOutput !== undefined &&
                    !isJsonValueEqual(prev.data.output, incomingOutput);
                  // Timeline Studio: mirror server-owned `config.timeline_spec` (only when present in patch)
                  const nextTimelineSpec =
                    'timeline_spec' in cfg
                      ? cfg.timeline_spec && typeof cfg.timeline_spec === 'object'
                        ? (cfg.timeline_spec as Record<string, unknown>)
                        : null
                      : prev.data.timelineSpec;
                  const timelineSpecChanged =
                    'timeline_spec' in cfg &&
                    !isJsonValueEqual(prev.data.timelineSpec ?? null, nextTimelineSpec ?? null);
                  const effectiveHasUrl = Boolean(
                    (incomingOutput !== undefined ? incomingOutput?.url : prev.data.output?.url)?.trim(),
                  );
                  const nextLastSkipReason = effectiveHasUrl
                    ? undefined
                    : 'last_skip_reason' in cfg
                      ? typeof cfg.last_skip_reason === 'string' && cfg.last_skip_reason.trim()
                        ? cfg.last_skip_reason.trim()
                        : undefined
                      : prev.data.last_skip_reason;
                  const lastSkipReasonChanged = nextLastSkipReason !== prev.data.last_skip_reason;

                  const dataChanged =
                    effModality !== prev.data.modality ||
                    nextTitle !== prev.data.title ||
                    nextExecMode !== prev.data.executionMode ||
                    nextPrompt !== prev.data.prompt ||
                    nextModel !== prev.data.model ||
                    paramsChanged ||
                    nextLocked !== prev.data.locked ||
                    pinsChanged ||
                    nextCardColor !== prev.data.cardColor ||
                    nextCardWidth !== prev.data.cardWidth ||
                    nextCardHeight !== prev.data.cardHeight ||
                    nextAgentName !== prev.data.agentName ||
                    nextAgentColor !== prev.data.agentColor ||
                    nextAgentRole !== prev.data.agentRole ||
                    nextCreatedAt !== prev.data.created_at ||
                    outputChanged ||
                    timelineSpecChanged ||
                    lastSkipReasonChanged;

                  if (dataChanged) {
                    prev.data = {
                      ...prev.data,
                      modality: effModality,
                      title: nextTitle,
                      executionMode: nextExecMode,
                      prompt: nextPrompt,
                      model: nextModel,
                      ...(paramsChanged ? { params: incomingParams } : {}),
                      locked: nextLocked,
                      ...(pinsChanged
                        ? { pinColors: resolvedPins, pinColor: resolvedPins![0] ?? null }
                        : {}),
                      cardColor: nextCardColor,
                      cardWidth: nextCardWidth,
                      cardHeight: nextCardHeight,
                      agentName: nextAgentName,
                      agentColor: nextAgentColor,
                      agentRole: nextAgentRole,
                      last_skip_reason: nextLastSkipReason,
                      ...(nextCreatedAt !== undefined ? { created_at: nextCreatedAt } : {}),
                      ...(outputChanged ? { output: incomingOutput } : {}),
                      ...(timelineSpecChanged ? { timelineSpec: nextTimelineSpec } : {}),
                    };
                  }
                  const nextDraggable = Boolean(nextLocked) ? false : undefined;
                  if (prev.draggable !== nextDraggable) {
                    prev.draggable = nextDraggable;
                  }
                } else {
                  structuralChange = true;
                  const modality = normalizeNodeModality(rn.node_type, 'text');
                  const isLocked = Boolean(cfg.locked);
                  state.nodes[existingIdx] = {
                    id,
                    type: 'mediaNode',
                    position: {
                      x: hasPosX ? Number(rn.position_x) : prev.position.x,
                      y: hasPosY ? Number(rn.position_y) : prev.position.y,
                    },
                    draggable: isLocked ? false : undefined,
                    ...(hasStyleObj ? { style: rn.style as Record<string, unknown> } : {}),
                    data: {
                      modality,
                      title: hasTitle && String(rn.title) ? String(rn.title) : MODALITY_LABELS[modality],
                      executionMode: (rn.execution_mode as 'manual' | 'agent') ?? 'agent',
                      prompt: String(cfg.prompt ?? ''),
                      model: tryNormalizeNodeModel(modality, cfg.model),
                      params: (cfg.params as Record<string, unknown> | undefined) ?? {},
                      pinColor: resolvedPins?.[0] ?? null,
                      pinColors: resolvedPins ?? [],
                      cardColor: (cfg.card_color as TextCardColor | undefined) ?? 'default',
                      cardWidth: hasWidth ? Number(rn.width) : undefined,
                      cardHeight: hasHeight ? Number(rn.height) : undefined,
                      locked: isLocked,
                      agentName: cfg.agent_name as string | undefined,
                      agentColor: cfg.agent_color as string | undefined,
                      agentRole: cfg.agent_role as string | undefined,
                      ...(typeof cfg.last_skip_reason === 'string' && cfg.last_skip_reason.trim()
                        ? { last_skip_reason: cfg.last_skip_reason.trim() }
                        : {}),
                      ...(typeof rn.created_at === 'string' && rn.created_at
                        ? { created_at: rn.created_at }
                        : {}),
                      ...(cfg.timeline_spec && typeof cfg.timeline_spec === 'object'
                        ? { timelineSpec: cfg.timeline_spec as Record<string, unknown> }
                        : {}),
                      output: hasOutput ? (rn.output as MediaNodeData['output']) : undefined,
                    },
                  };
                }
              } else {
                structuralChange = true;
                const modality = normalizeNodeModality(rn.node_type, 'text');
                const isLocked = Boolean(cfg.locked);
                const mapped: LumenMediaNode = {
                  id,
                  type: 'mediaNode',
                  position: {
                    x: hasPosX ? Number(rn.position_x) : 240,
                    y: hasPosY ? Number(rn.position_y) : 180,
                  },
                  draggable: isLocked ? false : undefined,
                  ...(hasStyleObj ? { style: rn.style as Record<string, unknown> } : {}),
                  data: {
                    modality,
                    title: hasTitle && String(rn.title) ? String(rn.title) : MODALITY_LABELS[modality],
                    executionMode: (rn.execution_mode as 'manual' | 'agent') ?? 'agent',
                    prompt: String(cfg.prompt ?? ''),
                    model: tryNormalizeNodeModel(modality, cfg.model),
                    params: (cfg.params as Record<string, unknown> | undefined) ?? {},
                    pinColor: resolvedPins?.[0] ?? null,
                    pinColors: resolvedPins ?? [],
                    cardColor: (cfg.card_color as TextCardColor | undefined) ?? 'default',
                    cardWidth: hasWidth ? Number(rn.width) : undefined,
                    cardHeight: hasHeight ? Number(rn.height) : undefined,
                    locked: isLocked,
                    agentName: cfg.agent_name as string | undefined,
                    agentColor: cfg.agent_color as string | undefined,
                    agentRole: cfg.agent_role as string | undefined,
                    ...(typeof cfg.last_skip_reason === 'string' && cfg.last_skip_reason.trim()
                      ? { last_skip_reason: cfg.last_skip_reason.trim() }
                      : {}),
                    ...(typeof rn.created_at === 'string' && rn.created_at
                      ? { created_at: rn.created_at }
                      : {}),
                    ...(cfg.timeline_spec && typeof cfg.timeline_spec === 'object'
                      ? { timelineSpec: cfg.timeline_spec as Record<string, unknown> }
                      : {}),
                    output: hasOutput ? (rn.output as MediaNodeData['output']) : undefined,
                  },
                };
                state.nodes.push(mapped);
                byId.set(id, state.nodes.length - 1);
              }
            }

            const edgeById = new Map(state.edges.map((e, i) => [e.id, i]));
            for (const re of rawEdges) {
              if (!re || re.id == null) continue;
              const eid = String(re.id);
              const existingEdgeIdx = edgeById.get(eid);
              const hasIncomingMeta = 'edge_meta' in re && re.edge_meta !== undefined;
              const incomingMeta = hasIncomingMeta
                ? re.edge_meta && typeof re.edge_meta === 'object'
                  ? { ...(re.edge_meta as Record<string, unknown>) }
                  : {}
                : undefined;
              const incomingCreatedAt =
                typeof re.created_at === 'string' && re.created_at ? re.created_at : undefined;
              if (existingEdgeIdx === undefined) {
                structuralChange = true;
                state.edges.push({
                  id: eid,
                  type: 'scissorEdge',
                  source: String(re.source_node_id),
                  target: String(re.target_node_id),
                  sourceHandle: (re.source_handle as string | null | undefined) ?? undefined,
                  targetHandle: (re.target_handle as string | null | undefined) ?? undefined,
                  animated: false,
                  data: {
                    ...(incomingMeta ?? {}),
                    ...(incomingCreatedAt ? { created_at: incomingCreatedAt } : {}),
                  } as LumenEdgeData,
                });
                edgeById.set(eid, state.edges.length - 1);
              } else {
                const prevEdge = state.edges[existingEdgeIdx];
                if ('source_handle' in re) {
                  const nextSrcHandle =
                    (re.source_handle as string | null | undefined) ?? undefined;
                  if (prevEdge.sourceHandle !== nextSrcHandle) {
                    prevEdge.sourceHandle = nextSrcHandle;
                  }
                }
                if ('target_handle' in re) {
                  const nextTgtHandle =
                    (re.target_handle as string | null | undefined) ?? undefined;
                  if (prevEdge.targetHandle !== nextTgtHandle) {
                    prevEdge.targetHandle = nextTgtHandle;
                  }
                }
                const resolvedCreatedAt = incomingCreatedAt ?? prevEdge.data?.created_at;
                if (re.edge_meta !== undefined) {
                  const nextEdgeData = {
                    ...(incomingMeta ?? {}),
                    ...(resolvedCreatedAt ? { created_at: resolvedCreatedAt } : {}),
                  } as LumenEdgeData;
                  if (!isJsonValueEqual(prevEdge.data, nextEdgeData)) {
                    prevEdge.data = nextEdgeData;
                  }
                } else if (incomingCreatedAt && prevEdge.data?.created_at !== incomingCreatedAt) {
                  prevEdge.data = {
                    ...(prevEdge.data ?? {}),
                    created_at: incomingCreatedAt,
                  } as LumenEdgeData;
                }
              }
            }
          });
          if (structuralChange) {
            temporal.clear();
          }
        } finally {
          if (wasTracking) temporal.resume();
        }
        const activeAudioId = useAudioPlaybackStore.getState().activeNodeId;
        if (
          activeAudioId &&
          rawNodes.some((rn) => rn && rn.id != null && String(rn.id) === activeAudioId)
        ) {
          const committed = get().nodes.find((n) => n.id === activeAudioId);
          stopStaleAudioForNode(
            activeAudioId,
            committed?.type === 'mediaNode' ? committed.data.output?.url : '',
          );
        }
      },

      applyServerRemovals: (nodeIds, edgeIds) => {
        if ((!nodeIds || nodeIds.length === 0) && (!edgeIds || edgeIds.length === 0)) return;
        const canvasId = get().activeCanvasId;
        const temporal = useCanvasStore.temporal.getState();
        const wasTracking = temporal.isTracking;
        let removedAny = false;
        const removedGroupIds: string[] = [];
        if (wasTracking) temporal.pause();
        try {
          set((state) => {
            const nodeIdSet = new Set(nodeIds);
            const edgeIdSet = new Set(edgeIds);
            if (nodeIdSet.size > 0) {
              for (const nd of state.nodes) {
                if (nd.type === 'groupNode' && nodeIdSet.has(nd.id)) {
                  removedGroupIds.push(nd.id);
                }
              }
              const prevLen = state.nodes.length;
              state.nodes = state.nodes.filter((n) => !nodeIdSet.has(n.id));
              if (state.nodes.length !== prevLen) removedAny = true;
              for (const nd of state.nodes) {
                if (nd.type === 'groupNode' && nd.data.memberNodeIds?.length) {
                  nd.data.memberNodeIds = nd.data.memberNodeIds.filter(
                    (mid) => !nodeIdSet.has(mid),
                  );
                }
              }
            }
            if (nodeIdSet.size > 0 || edgeIdSet.size > 0) {
              const prevEdgeLen = state.edges.length;
              state.edges = state.edges.filter(
                (e) =>
                  !edgeIdSet.has(e.id) &&
                  !nodeIdSet.has(e.source) &&
                  !nodeIdSet.has(e.target),
              );
              if (state.edges.length !== prevEdgeLen) removedAny = true;
            }
          });
          if (removedAny) {
            temporal.clear();
          }
        } finally {
          if (wasTracking) temporal.resume();
        }
        for (const gid of removedGroupIds) {
          abortGroupWave(canvasId, gid);
        }
        if (nodeIds && nodeIds.length > 0) {
          useRuntimeStore.getState().pruneDeletedNodes(nodeIds);
          const audioStore = useAudioPlaybackStore.getState();
          for (const nid of nodeIds) {
            audioStore.stopIfNode(nid);
          }
        }
      },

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
                  config: {
                    prompt: d.prompt,
                    model: d.model,
                    params: d.params ?? {},
                    pin_color: d.pinColor ?? null,
                    pin_colors: d.pinColors ?? [],
                    card_color: d.cardColor ?? 'default',
                    locked: Boolean(d.locked),
                    agent_name: d.agentName,
                    agent_color: d.agentColor,
                    agent_role: d.agentRole,
                  },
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
                  config: {
                    prompt: d.prompt,
                    model: d.model,
                    params: d.params ?? {},
                    pin_color: d.pinColor ?? null,
                    pin_colors: d.pinColors ?? [],
                    card_color: d.cardColor ?? 'default',
                    locked: Boolean(d.locked),
                    agent_name: d.agentName,
                    agent_color: d.agentColor,
                    agent_role: d.agentRole,
                  },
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
            void enqueueNodeMutation(ed.target, () => deleteCanvasEdgeApi(canvasId, ed.id));
          }
          for (const targetId of mutatedTargetNodeIds) {
            const committed = get().nodes.find((n) => n.id === targetId);
            if (committed && committed.type === 'mediaNode') {
              const d = committed.data;
              void enqueueNodeMutation(targetId, () =>
                updateCanvasNodeApi(canvasId, targetId, {
                  config: {
                    prompt: d.prompt,
                    model: d.model,
                    params: d.params ?? {},
                    pin_color: d.pinColor ?? null,
                    pin_colors: d.pinColors ?? [],
                    card_color: d.cardColor ?? 'default',
                    locked: Boolean(d.locked),
                    agent_name: d.agentName,
                    agent_color: d.agentColor,
                    agent_role: d.agentRole,
                  },
                }),
              );
            }
          }
        }
      },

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
          Math.max(...targets.map((n) => n.position.x + (n.measured?.width ?? 272))) + 20;
        const maxY =
          Math.max(...targets.map((n) => n.position.y + (n.measured?.height ?? 255))) + 20;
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
          const mw = m.measured?.width ?? 272;
          const mh = m.measured?.height ?? 255;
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
          const mw = m.measured?.width ?? 272;
          const mh = m.measured?.height ?? 255;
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
        const updatedGroups: { id: string; title: string; color?: string; members: string[] }[] = [];

        set((state) => {
          for (const nd of state.nodes) {
            if (nd.type === 'groupNode' && nd.data.memberNodeIds?.includes(nodeId)) {
              nd.data.memberNodeIds = nd.data.memberNodeIds.filter((id) => id !== nodeId);
              updatedGroups.push({
                id: nd.id,
                title: nd.data.title,
                color: nd.data.color,
                members: [...nd.data.memberNodeIds],
              });
            }
          }
        });

        if (canvasId) {
          for (const g of updatedGroups) {
            void enqueueNodeMutation(g.id, () =>
              updateCanvasNodeApi(canvasId, g.id, {
                config: {
                  is_group: true,
                  group_color: g.color ?? 'slate',
                  member_node_ids: g.members,
                },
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

      applyWorkflowTemplate: (template, centerPos) => {
        if (!get().canEditActiveCanvas) return;
        const graphDataRec = (template.graph_data ?? {}) as Record<string, unknown>;
        const specs = template.graph_data?.nodes ?? [];
        const extraGroups = Array.isArray(graphDataRec.groups)
          ? (graphDataRec.groups as Record<string, unknown>[])
          : [];
        const edgeSpecs = template.graph_data?.edges ?? [];
        if (specs.length === 0 && extraGroups.length === 0) return;

        // Normalize negative (minDx, minDy) across all template groups & nodes
        let minDx = 0;
        let minDy = 0;
        for (const item of [...(specs as unknown as Record<string, unknown>[]), ...extraGroups]) {
          const rawDx = Number(item.dx ?? item.position_x ?? 0);
          const rawDy = Number(item.dy ?? item.position_y ?? 0);
          if (Number.isFinite(rawDx) && rawDx < minDx) minDx = rawDx;
          if (Number.isFinite(rawDy) && rawDy < minDy) minDy = rawDy;
        }

        const EPHEMERAL_PARAM_KEYS = [
          'first_frame_url',
          'last_frame_url',
          'mask_url',
          'mask_bbox_pct',
        ] as const;

        const keyToId: Record<string, string> = {};
        const createdIds: string[] = [];
        const embeddedGroupSpecs: {
          rawKey: string;
          title: string;
          color: string;
          dx: number;
          dy: number;
          width: number;
          height: number;
          rawMemberIds: string[];
        }[] = [];

        for (const grpItem of extraGroups) {
          const gCfg =
            grpItem.config && typeof grpItem.config === 'object'
              ? (grpItem.config as Record<string, unknown>)
              : {};
          const rawMembers = Array.isArray(grpItem.member_node_ids)
            ? grpItem.member_node_ids.map(String)
            : Array.isArray(gCfg.member_node_ids)
              ? gCfg.member_node_ids.map(String)
              : [];
          embeddedGroupSpecs.push({
            rawKey: String(grpItem.key ?? grpItem.id ?? ''),
            title: String(grpItem.title || '新建组'),
            color: String(grpItem.group_color ?? gCfg.group_color ?? 'slate'),
            dx: (Number(grpItem.dx ?? grpItem.position_x ?? 0) || 0) - minDx,
            dy: (Number(grpItem.dy ?? grpItem.position_y ?? 0) || 0) - minDy,
            width: Math.max(360, Number(grpItem.width ?? 560) || 560),
            height: Math.max(290, Number(grpItem.height ?? 340) || 340),
            rawMemberIds: rawMembers,
          });
        }

        const effectiveTemplateSpace: 'personal' | 'team' =
          template.space_type === 'team' || get().activeSpaceType === 'team' ? 'team' : 'personal';
        const titlePool: LumenNode[] = [...get().nodes];
        const pendingMediaNodes: {
          node: LumenMediaNode;
          apiPayload: Parameters<typeof createCanvasNodeApi>[1];
          hasSeedOutput: boolean;
        }[] = [];

        for (const sp of specs) {
          const spRec = sp as unknown as Record<string, unknown>;
          const spCfg =
            spRec.config && typeof spRec.config === 'object'
              ? (spRec.config as Record<string, unknown>)
              : {};
          const isEmbeddedGroup = Boolean(spRec.is_group || spCfg.is_group);
          const normDx = (Number(sp.dx ?? spRec.position_x ?? 0) || 0) - minDx;
          const normDy = (Number(sp.dy ?? spRec.position_y ?? 0) || 0) - minDy;
          const specKey = String(sp.key ?? spRec.id ?? '');

          if (isEmbeddedGroup) {
            const rawMembers = Array.isArray(spRec.member_node_ids)
              ? spRec.member_node_ids.map(String)
              : Array.isArray(spCfg.member_node_ids)
                ? spCfg.member_node_ids.map(String)
                : [];
            embeddedGroupSpecs.push({
              rawKey: specKey,
              title: sp.title || '新建组',
              color: String(spRec.group_color ?? spCfg.group_color ?? 'slate'),
              dx: normDx,
              dy: normDy,
              width: Math.max(360, Number(spRec.width ?? 560) || 560),
              height: Math.max(290, Number(spRec.height ?? 340) || 340),
              rawMemberIds: rawMembers,
            });
            continue;
          }

          const pos = { x: centerPos.x + normDx, y: centerPos.y + normDy };
          const rawMergedParams: Record<string, unknown> = {
            ...(spCfg.params && typeof spCfg.params === 'object'
              ? (spCfg.params as Record<string, unknown>)
              : {}),
            ...(sp.params ?? {}),
          };
          for (const ek of EPHEMERAL_PARAM_KEYS) {
            delete rawMergedParams[ek];
          }
          const clonedParams = sanitizeTemplateNodeParams(rawMergedParams, {
            keepMediaUrls: true,
            stripEphemeralFrames: true,
            spaceType: effectiveTemplateSpace,
          });

          // Strip media output URLs on non-text template nodes; preserve text output on text nodes
          const rawOut =
            spRec.output && typeof spRec.output === 'object'
              ? (spRec.output as Record<string, unknown>)
              : undefined;
          const seedText =
            sp.node_type === 'text'
              ? typeof sp.text === 'string' && sp.text.trim()
                ? sp.text
                : typeof rawOut?.text === 'string' && rawOut.text.trim()
                  ? rawOut.text
                  : undefined
              : undefined;
          const hasSeedOutput = Boolean(seedText);
          const resolvedPrompt =
            sp.prompt !== undefined
              ? sp.prompt
              : typeof spCfg.prompt === 'string'
                ? spCfg.prompt
                : '';
          const resolvedModel =
            sp.model ?? (typeof spCfg.model === 'string' ? spCfg.model : undefined);
          const resolvedCardColor =
            sp.card_color ??
            (typeof spCfg.card_color === 'string'
              ? (spCfg.card_color as TextCardColor)
              : 'default');

          const built = buildNewMediaNode(titlePool, sp.node_type, pos, {
            title: sp.title,
            executionMode: 'manual',
            prompt: resolvedPrompt,
            ...(resolvedModel ? { model: resolvedModel } : {}),
            cardColor: resolvedCardColor,
            params: clonedParams,
            ...(hasSeedOutput
              ? {
                  output: {
                    prompt: resolvedPrompt || sp.title,
                    text: seedText,
                    active_version: 1,
                    versions: [
                      {
                        version: 1,
                        prompt: resolvedPrompt || sp.title,
                        created_at: new Date().toISOString(),
                        text: seedText,
                      },
                    ],
                  } as MediaNodeData['output'],
                }
              : {}),
          });
          const nid = built.node.id;
          titlePool.push(built.node);
          pendingMediaNodes.push({ ...built, hasSeedOutput });
          if (specKey && nid) {
            keyToId[specKey] = nid;
          }
          if (typeof spRec.id === 'string' && spRec.id && nid) {
            keyToId[spRec.id] = nid;
          }
          if (nid) {
            createdIds.push(nid);
          }
        }

        const pendingEdges: {
          edge: LumenEdge;
          source: string;
          target: string;
          sourceHandle: string | null;
          targetHandle: string | null;
          edgeMeta: Record<string, unknown>;
        }[] = [];

        for (const es of edgeSpecs) {
          const sId = keyToId[es.source];
          const tId = keyToId[es.target];
          if (sId && tId && sId !== tId) {
            const newEdgeId = makeId('edg');
            const createdAtIso = new Date().toISOString();
            const edgeMeta = stripEdgeMetaForApi(es.edge_meta);
            pendingEdges.push({
              edge: {
                id: newEdgeId,
                type: 'scissorEdge',
                source: sId,
                target: tId,
                sourceHandle: es.source_handle ?? undefined,
                targetHandle: es.target_handle ?? undefined,
                animated: false,
                data: { ...edgeMeta, created_at: createdAtIso } as LumenEdgeData,
              },
              source: sId,
              target: tId,
              sourceHandle: es.source_handle ?? null,
              targetHandle: es.target_handle ?? null,
              edgeMeta,
            });
          }
        }

        const pendingGroups: {
          node: LumenGroupNode;
          apiPayload: Parameters<typeof createCanvasNodeApi>[1];
        }[] = [];
        let deselectExistingForAutoWrap = false;

        if (embeddedGroupSpecs.length > 0) {
          for (const gs of embeddedGroupSpecs) {
            const groupId = makeId('nod_grp');
            const groupTitle = resolveUniqueDefaultTitle(titlePool, gs.title);
            const mappedMembers = gs.rawMemberIds
              .map((m) => keyToId[m])
              .filter((x): x is string => Boolean(x));
            const gx = centerPos.x + gs.dx;
            const gy = centerPos.y + gs.dy;
            const grpNode: LumenGroupNode = {
              id: groupId,
              type: 'groupNode',
              position: { x: gx, y: gy },
              style: { width: gs.width, height: gs.height, zIndex: -1 },
              data: {
                title: groupTitle,
                color: gs.color,
                memberNodeIds: mappedMembers,
              },
            };
            titlePool.push(grpNode);
            pendingGroups.push({
              node: grpNode,
              apiPayload: {
                id: groupId,
                node_type: 'text',
                title: groupTitle,
                position_x: gx,
                position_y: gy,
                width: gs.width,
                height: gs.height,
                config: {
                  is_group: true,
                  group_color: gs.color,
                  member_node_ids: mappedMembers,
                },
              },
            });
            if (gs.rawKey) {
              keyToId[gs.rawKey] = groupId;
            }
          }
        } else if (createdIds.length > 0 && graphDataRec.wrap_group !== false) {
          // 模板中的节点和连线作为一个节点组加入当前画布（连带保留模板分组标题与背景色）
          const targets = pendingMediaNodes.map((item) => item.node);
          const minX = Math.min(...targets.map((n) => n.position.x)) - 20;
          const minY = Math.min(...targets.map((n) => n.position.y)) - 38;
          const maxX = Math.max(...targets.map((n) => n.position.x + 272)) + 20;
          const maxY = Math.max(...targets.map((n) => n.position.y + 255)) + 20;
          const width = Math.max(360, maxX - minX);
          const height = Math.max(290, maxY - minY);
          const groupId = makeId('nod_grp');
          const rawGroupTitle =
            (template.graph_data?.group_title || template.name || '新建组').trim() || '新建组';
          const groupTitle = resolveUniqueDefaultTitle(titlePool, rawGroupTitle);
          const groupColor = template.graph_data?.group_color || 'slate';
          const grpNode: LumenGroupNode = {
            id: groupId,
            type: 'groupNode',
            position: { x: minX, y: minY },
            selected: true,
            style: { width, height, zIndex: -1 },
            data: {
              title: groupTitle,
              color: groupColor,
              memberNodeIds: createdIds,
            },
          };
          deselectExistingForAutoWrap = true;
          pendingGroups.push({
            node: grpNode,
            apiPayload: {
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
                member_node_ids: createdIds,
              },
            },
          });
        }

        // Batch all template nodes, edges, and groups into a SINGLE undo snapshot entry
        set((state) => {
          if (deselectExistingForAutoWrap) {
            for (const nd of state.nodes) {
              if (nd.selected) nd.selected = false;
            }
          }
          for (const item of pendingMediaNodes) {
            state.nodes.push(item.node);
          }
          for (const item of pendingEdges) {
            state.edges.push(item.edge);
          }
          for (const item of pendingGroups) {
            state.nodes.unshift(item.node);
          }
        });

        for (const item of pendingMediaNodes) {
          if (item.hasSeedOutput) {
            useRuntimeStore
              .getState()
              .setNodeRuntime(item.node.id, { status: 'done', progress: 100 });
          }
        }

        const canvasId = get().activeCanvasId;
        if (canvasId) {
          for (const item of pendingMediaNodes) {
            void enqueueNodeMutation(item.node.id, () =>
              createCanvasNodeApi(canvasId, item.apiPayload),
            );
          }
          for (const item of pendingEdges) {
            const newEdgeId = item.edge.id;
            const prevSrcMutation = nodePatchQueue.get(item.source);
            void enqueueNodeMutation(item.target, async () => {
              if (prevSrcMutation) {
                await prevSrcMutation.catch(() => {});
              }
              const createdEdge = await createCanvasEdgeApi(canvasId, {
                id: newEdgeId,
                source_node_id: item.source,
                target_node_id: item.target,
                source_handle: item.sourceHandle,
                target_handle: item.targetHandle,
                ...(Object.keys(item.edgeMeta).length > 0 ? { edge_meta: item.edgeMeta } : {}),
              });
              if (createdEdge && (createdEdge.id !== newEdgeId || createdEdge.created_at)) {
                if (get().activeCanvasId !== canvasId) return;
                let edgeFound = false;
                runWithoutTemporalHistory(() => {
                  set((state) => {
                    if (state.activeCanvasId !== canvasId) return;
                    const idx = state.edges.findIndex((e) => e.id === newEdgeId);
                    if (idx >= 0) {
                      edgeFound = true;
                      if (createdEdge.id && createdEdge.id !== newEdgeId) {
                        state.edges[idx].id = createdEdge.id;
                      }
                      if (createdEdge.created_at) {
                        state.edges[idx].data = {
                          ...(state.edges[idx].data ?? {}),
                          created_at: createdEdge.created_at,
                        };
                      }
                    }
                  });
                });
                if (
                  !edgeFound &&
                  get().activeCanvasId === canvasId &&
                  createdEdge.id &&
                  createdEdge.id !== newEdgeId
                ) {
                  deleteCanvasEdgeApi(canvasId, createdEdge.id).catch(() => {});
                }
              }
            });
          }
          for (const item of pendingGroups) {
            void enqueueNodeMutation(item.node.id, () =>
              createCanvasNodeApi(canvasId, item.apiPayload),
            );
          }
        }

        const tplCards = template.graph_data?.character_cards;
        if (Array.isArray(tplCards) && tplCards.length > 0) {
          const curCanvasCards = get().canvasCharacterCards;
          const curFolderCards = get().folderCharacterCards;
          const existingNames = new Set(
            [...curFolderCards, ...curCanvasCards]
              .map((c) => (c?.name || '').trim().toLowerCase())
              .filter(Boolean),
          );
          const missingCards: CharacterCardItem[] = [];
          for (const rawCard of tplCards) {
            const nm = (rawCard?.name || '').trim();
            if (!nm) continue;
            const lower = nm.toLowerCase();
            if (existingNames.has(lower)) continue;
            existingNames.add(lower);
            const sanitizedCard = sanitizeTemplateCharacterCard(rawCard, {
              spaceType: effectiveTemplateSpace,
            });
            missingCards.push({
              ...sanitizedCard,
              id: sanitizedCard.id || makeId('chr'),
              name: nm,
              description: sanitizedCard.description ?? '',
              reference_image_urls: Array.isArray(sanitizedCard.reference_image_urls)
                ? [...sanitizedCard.reference_image_urls]
                : [],
              source_node_ids: Array.isArray(rawCard.source_node_ids)
                ? rawCard.source_node_ids
                    .map((sid) => keyToId[sid])
                    .filter((x): x is string => Boolean(x))
                : [],
            });
          }
          if (missingCards.length > 0) {
            const mergedCards = [...curCanvasCards, ...missingCards];
            if (canvasId) {
              void get()
                .saveCanvasCharacterCards(mergedCards, canvasId)
                .catch(() => {});
            } else {
              runWithoutTemporalHistory(() => {
                set((state) => {
                  state.canvasCharacterCards = mergedCards;
                });
              });
            }
          }
        }
      },

      copyNodes: (nodeIds, opts) => {
        const idSet = new Set(nodeIds);
        const curState = get();
        const targets = curState.nodes.filter(
          (n): n is LumenMediaNode => idSet.has(n.id) && n.type === 'mediaNode' && !n.hidden,
        );
        if (targets.length === 0) return 0;

        const targetIdSet = new Set(targets.map((n) => n.id));
        const clonedNodes: LumenMediaNode[] = targets.map((n) =>
          JSON.parse(JSON.stringify(n)) as LumenMediaNode,
        );
        const clonedEdges = curState.edges
          .filter((e) => targetIdSet.has(e.source) && targetIdSet.has(e.target))
          .map((e) => ({
            source: e.source,
            target: e.target,
            sourceHandle: e.sourceHandle ?? null,
            targetHandle: e.targetHandle ?? null,
            ...(e.data ? { data: JSON.parse(JSON.stringify(e.data)) as LumenEdgeData } : {}),
          }));

        const shouldClearOs = opts?.clearOsClipboard !== false;
        set((state) => {
          state.clipboardNodes = clonedNodes;
          state.clipboardEdges = clonedEdges;
          state.clipboardPasteCount = 0;
          state.clipboardInternalPriority = shouldClearOs;
        });

        // Clear any stale OS screenshot/file from system clipboard on toolbar copies so Ctrl+V
        // pastes these nodes; skip during Ctrl+C where the synchronous `copy` event owns clipboardData.
        if (shouldClearOs) {
          try {
            if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
              void navigator.clipboard
                .writeText('')
                .then(() => {
                  set((state) => {
                    state.clipboardInternalPriority = false;
                  });
                })
                .catch(() => {
                  // Keep `clipboardInternalPriority = true` on non-HTTPS / permission-denied origins
                });
            }
          } catch {
            // Keep `clipboardInternalPriority = true` on non-HTTPS / permission-denied origins
          }
        }

        return clonedNodes.length;
      },

      copySelectedNodes: (opts) => {
        const selectedIds = get()
          .nodes.filter((n) => Boolean(n.selected) && n.type === 'mediaNode' && !n.hidden)
          .map((n) => n.id);
        return get().copyNodes(selectedIds, opts);
      },

      pasteClipboardNodes: (position) => {
        if (!get().canEditActiveCanvas) return [];
        const { clipboardNodes: copied, clipboardEdges, clipboardPasteCount } = get();
        if (copied.length === 0) return [];

        const minX = Math.min(...copied.map((n) => n.position.x));
        const minY = Math.min(...copied.map((n) => n.position.y));
        const cascadeStep = (clipboardPasteCount + 1) * 48;

        const idMap = new Map<string, string>();
        const newIds: string[] = [];
        const titlePool: LumenNode[] = [...get().nodes];
        const pendingNodes: {
          node: LumenMediaNode;
          apiPayload: Parameters<typeof createCanvasNodeApi>[1];
          hasDoneOutput: boolean;
        }[] = [];

        for (const n of copied) {
          const clonedData = JSON.parse(JSON.stringify(n.data)) as MediaNodeData;
          delete clonedData.created_at;
          const pos = position
            ? { x: position.x + (n.position.x - minX), y: position.y + (n.position.y - minY) }
            : { x: n.position.x + cascadeStep, y: n.position.y + cascadeStep };
          const built = buildNewMediaNode(
            titlePool,
            clonedData.modality,
            pos,
            {
              ...clonedData,
              timelineSpec: n.data.timelineSpec,
              locked: false,
            },
            true,
          );
          const newId = built.node.id;
          titlePool.push(built.node);
          pendingNodes.push({
            ...built,
            hasDoneOutput: Boolean(clonedData.output?.url || clonedData.output?.text),
          });
          idMap.set(n.id, newId);
          newIds.push(newId);
        }

        for (const item of pendingNodes) {
          if (item.node.data.timelineSpec) {
            const remapped = remapTimelineSpecNodeIds(item.node.data.timelineSpec, idMap);
            item.node.data.timelineSpec = remapped;
            if (remapped && item.apiPayload.config) {
              item.apiPayload.config.timeline_spec = remapped;
            }
          }
        }

        const pendingEdges: {
          edge: LumenEdge;
          source: string;
          target: string;
          sourceHandle: string | null;
          targetHandle: string | null;
          apiEdgeMeta: Record<string, unknown>;
          hasEdgeMeta: boolean;
        }[] = [];

        for (const edge of clipboardEdges) {
          const newSource = idMap.get(edge.source);
          const newTarget = idMap.get(edge.target);
          if (newSource && newTarget && newSource !== newTarget) {
            const normSourceHandle = edge.sourceHandle ?? null;
            const normTargetHandle = edge.targetHandle ?? null;
            const createdAtIso = new Date().toISOString();
            const rawClonedMeta = edge.data
              ? (JSON.parse(JSON.stringify(edge.data)) as Record<string, unknown>)
              : {};
            const apiEdgeMeta = stripEdgeMetaForApi(rawClonedMeta);
            const hasEdgeMeta = Object.keys(apiEdgeMeta).length > 0;
            const edgeId = makeId('edg');
            pendingEdges.push({
              edge: {
                id: edgeId,
                type: 'scissorEdge',
                source: newSource,
                target: newTarget,
                sourceHandle: normSourceHandle ?? undefined,
                targetHandle: normTargetHandle ?? undefined,
                animated: false,
                data: { ...apiEdgeMeta, created_at: createdAtIso } as LumenEdgeData,
              },
              source: newSource,
              target: newTarget,
              sourceHandle: normSourceHandle,
              targetHandle: normTargetHandle,
              apiEdgeMeta,
              hasEdgeMeta,
            });
          }
        }

        // Batch all pasted nodes and edges into a SINGLE undo snapshot entry
        set((state) => {
          if (!position) {
            state.clipboardPasteCount += 1;
          }
          for (const nd of state.nodes) {
            if (nd.selected) nd.selected = false;
          }
          for (const item of pendingNodes) {
            state.nodes.push(item.node);
          }
          for (const item of pendingEdges) {
            state.edges.push(item.edge);
          }
        });

        for (const item of pendingNodes) {
          if (item.hasDoneOutput) {
            useRuntimeStore
              .getState()
              .setNodeRuntime(item.node.id, { status: 'done', progress: 100 });
          }
        }

        const canvasId = get().activeCanvasId;
        if (canvasId) {
          for (const item of pendingNodes) {
            void enqueueNodeMutation(item.node.id, () =>
              createCanvasNodeApi(canvasId, item.apiPayload),
            );
          }
          for (const item of pendingEdges) {
            const edgeId = item.edge.id;
            const prevSrcMutation = nodePatchQueue.get(item.source);
            void enqueueNodeMutation(item.target, async () => {
              if (prevSrcMutation) {
                await prevSrcMutation.catch(() => {});
              }
              const createdEdge = await createCanvasEdgeApi(canvasId, {
                id: edgeId,
                source_node_id: item.source,
                target_node_id: item.target,
                source_handle: item.sourceHandle,
                target_handle: item.targetHandle,
                ...(item.hasEdgeMeta ? { edge_meta: item.apiEdgeMeta } : {}),
              });
              if (createdEdge && (createdEdge.id !== edgeId || createdEdge.created_at)) {
                if (get().activeCanvasId !== canvasId) return;
                let edgeFound = false;
                runWithoutTemporalHistory(() => {
                  set((state) => {
                    if (state.activeCanvasId !== canvasId) return;
                    const idx = state.edges.findIndex((e) => e.id === edgeId);
                    if (idx >= 0) {
                      edgeFound = true;
                      if (createdEdge.id && createdEdge.id !== edgeId) {
                        state.edges[idx].id = createdEdge.id;
                      }
                      if (createdEdge.created_at) {
                        state.edges[idx].data = {
                          ...(state.edges[idx].data ?? {}),
                          created_at: createdEdge.created_at,
                        };
                      }
                    }
                  });
                });
                if (
                  !edgeFound &&
                  get().activeCanvasId === canvasId &&
                  createdEdge.id &&
                  createdEdge.id !== edgeId
                ) {
                  deleteCanvasEdgeApi(canvasId, createdEdge.id).catch(() => {});
                }
              }
            });
          }
        }

        return newIds;
      },

      setGraph: (nodes, edges) => {
        if (!get().canEditActiveCanvas) return;
        set((state) => {
          state.nodes = nodes;
          state.edges = edges;
        });
        const canvasId = get().activeCanvasId;
        if (canvasId) {
          const rtMap = useRuntimeStore.getState().nodeRuntime;
          const geometryUpdates: Array<{
            id: string;
            position_x?: number;
            position_y?: number;
            width?: number;
            height?: number;
          }> = [];
          for (const n of nodes) {
            if (
              n.type === 'mediaNode' &&
              (n.data.locked || Boolean(rtMap[n.id]?.lockedByAgent))
            ) {
              continue;
            }
            geometryUpdates.push({
              id: n.id,
              position_x: n.position.x,
              position_y: n.position.y,
              ...(n.type === 'groupNode' &&
              typeof n.style?.width === 'number' &&
              typeof n.style?.height === 'number'
                ? { width: n.style.width, height: n.style.height }
                : {}),
            });
          }
          if (geometryUpdates.length > 0) {
            get().batchPersistNodeGeometry(geometryUpdates);
          }
        }
      },
    })),
    {
      limit: 50,
      partialize: (state) => ({
        nodes: state.nodes,
        edges: state.edges,
      }),
      // Early-exit on unchanged graph or drag frames BEFORE equality so Zundo never clones `nodes` at 60-120Hz
      diff: (past, curr) => {
        if (
          (past.nodes === curr.nodes && past.edges === curr.edges) ||
          Boolean(past.nodes?.some((n) => Boolean(n.dragging)))
        ) {
          return null;
        }
        return {
          ...(past.nodes ? { nodes: past.nodes } : {}),
          ...(past.edges ? { edges: past.edges } : {}),
        };
      },
      // Record pre-drag S0 on Drag Frame 1; skip intermediate + drop frames where `past` has `dragging: true`
      equality: (past, curr) =>
        (past.nodes === curr.nodes && past.edges === curr.edges) ||
        past.nodes.some((n) => Boolean(n.dragging)),
    },
  )),
),
);

function resetCanvasStateOnly(): void {
  abortAllWavesForCanvas('');
  useAudioPlaybackStore.getState().stop();
  nodePatchQueue.clear();
  nodeVersionSwitchSeq.clear();
  inFlightNodeVersionLoads.clear();
  deletingThreadIds.clear();
  folderMemQueue.clear();
  canvasSettingsQueue.clear();
  folderCharCardQueue.clear();
  canvasCharCardQueue.clear();
  clearRecord(folderMemSeq);
  clearRecord(folderMemInFlight);
  clearRecord(folderMemBaseline);
  clearRecord(folderMemBaselineSeq);
  clearRecord(folderLoadSeq);
  folderCacheLruOrder.length = 0;
  clearRecord(canvasSettingsSeq);
  clearRecord(canvasSettingsInFlight);
  clearRecord(canvasSettingsBaseline);
  clearRecord(canvasSettingsBaselineSeq);
  canvasCacheLruOrder.length = 0;
  folderMemStateLruOrder.length = 0;
  clearRecord(folderCharCardSeq);
  clearRecord(folderCharCardInFlight);
  clearRecord(folderCharCardBaseline);
  clearRecord(folderCharCardBaselineSeq);
  clearRecord(canvasCharCardSeq);
  clearRecord(canvasCharCardInFlight);
  clearRecord(canvasCharCardBaseline);
  clearRecord(canvasCharCardBaselineSeq);
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      state.activeSpaceType = 'personal';
      state.activeFolderId = null;
      state.activeFolderName = null;
      state.folderMemoriesById = {};
      state.activeFolderMemories = [];
      state.folderCharacterCards = [];
      state.canvasCharacterCards = [];
      state.canvases = [];
      state.activeCanvasId = '';
      state.canEditActiveCanvas = true;
      state.activeCanvasAccessRole = 'owner';
      state.activeCanvasOwnerId = null;
      state.activeCanvasOwnerName = '';
      state.activeCanvasPendingRequestId = null;
      state.activeFolderCanEdit = true;
      state.activeFolderAccessRole = 'owner';
      state.activeFolderPendingRequestId = null;
      state.activeThreadId = '';
      state.threads = [];
      state.canvasSettings = { memories: [], comments: [] };
      state.receptionOpen = false;
      state.nodes = [];
      state.edges = [];
      state.clipboardNodes = [];
      state.clipboardEdges = [];
      state.clipboardPasteCount = 0;
      state.clipboardInternalPriority = false;
    });
  });
  useCanvasStore.temporal.getState().clear();
}

function syncActiveFolderFromWorkspace(folderDetail: FolderItem): void {
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      state.activeFolderId = folderDetail.id;
      state.activeFolderName = folderDetail.name;
      state.activeFolderCanEdit = folderDetail.can_edit !== false;
      state.activeFolderAccessRole =
        folderDetail.access_role ?? (folderDetail.can_edit === false ? 'viewer' : 'owner');
      state.activeFolderPendingRequestId = folderDetail.pending_request_id ?? null;
    });
  });
}

function syncCanvasSharedPublic(canvasId: string, sharedPublic = true): void {
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      const target = state.canvases.find((c) => c.id === canvasId);
      if (target) {
        target.settings = { ...target.settings, shared_public: sharedPublic };
      }
      if (state.activeCanvasId === canvasId) {
        state.canvasSettings = { ...state.canvasSettings, shared_public: sharedPublic };
      }
    });
  });
}

function syncRenamedFolderCanvasOnly(folderId: string, newName: string): void {
  const clean = newName.trim();
  if (!folderId || !clean) return;
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      if (state.activeFolderId === folderId) {
        state.activeFolderName = clean;
      }
    });
  });
}

function cleanupDeletedFolderCanvasOnly(folderId: string): void {
  if (!folderId) return;
  folderMemSeq[folderId] = (folderMemSeq[folderId] ?? 0) + 1;
  folderLoadSeq[folderId] = (folderLoadSeq[folderId] ?? 0) + 1;
  delete folderMemInFlight[folderId];
  delete folderMemBaseline[folderId];
  delete folderMemBaselineSeq[folderId];
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      delete state.folderMemoriesById[folderId];
      if (state.activeFolderId === folderId) {
        state.activeFolderId = null;
        state.activeFolderName = null;
        state.activeFolderCanEdit = true;
        state.activeFolderAccessRole = 'owner';
        state.activeFolderPendingRequestId = null;
      }
      state.activeFolderMemories = state.activeFolderId
        ? (state.folderMemoriesById[state.activeFolderId] ?? [])
        : [];
    });
  });
}

function syncActiveFolderMemoriesView(): void {
  runWithoutTemporalHistory(() => {
    useCanvasStore.setState((state) => {
      state.activeFolderMemories = state.activeFolderId
        ? (state.folderMemoriesById[state.activeFolderId] ?? [])
        : [];
    });
  });
}

// Mirror canonical navigation fields from `useNavigationStore` into `useCanvasStore`
// so existing canvas components reading them via `useCanvasStore` stay 100% reactive.
runDevSingletonOnce('useCanvasStore:subscriptions', () => {
  useNavigationStore.subscribe((nav, prev) => {
    if (prev.currentView === 'canvas' && nav.currentView !== 'canvas') {
      useAudioPlaybackStore.getState().stop();
      abortAllWavesForCanvas(useCanvasStore.getState().activeCanvasId);
    }
    if (
      nav.currentView === prev.currentView &&
      nav.sharedCanvasId === prev.sharedCanvasId &&
      nav.workspaceSpace === prev.workspaceSpace &&
      nav.workspaceFolder === prev.workspaceFolder &&
      nav.openingCanvasId === prev.openingCanvasId
    ) {
      return;
    }
    runWithoutTemporalHistory(() => {
      useCanvasStore.setState((state) => {
        state.currentView = nav.currentView;
        state.sharedCanvasId = nav.sharedCanvasId;
        state.workspaceSpace = nav.workspaceSpace;
        state.workspaceFolder = nav.workspaceFolder;
        state.openingCanvasId = nav.openingCanvasId;
      });
    });
  });

  // Mirror `activeCanvasId` back to `useNavigationStore` (including SharedCanvasView's direct setState)
  // and stop background audio whenever the active audio node is removed, hidden, or its URL changes.
  useCanvasStore.subscribe((state, prev) => {
    if (state.activeCanvasId !== prev.activeCanvasId) {
      const nav = useNavigationStore.getState();
      if (nav.activeCanvasId !== state.activeCanvasId) {
        nav.setActiveCanvasId(state.activeCanvasId);
      }
    }
    if (state.nodes !== prev.nodes) {
      const audio = useAudioPlaybackStore.getState();
      if (audio.activeNodeId) {
        const activeNode = state.nodes.find((n) => n.id === audio.activeNodeId);
        const nextUrl =
          activeNode &&
          activeNode.type === 'mediaNode' &&
          activeNode.data.modality === 'audio' &&
          !activeNode.hidden
            ? activeNode.data.output?.url || ''
            : '';
        if (!activeNode || !nextUrl || nextUrl !== audio.activeUrl) {
          audio.stopIfNode(audio.activeNodeId);
        }
      }
    }
  });
});

// Register synchronous canvas-store accessor so entry-chunk stores/modals can read/update
// loaded canvas state without statically importing `useCanvasStore`.
registerCanvasStoreAccessor(() => {
  const s = useCanvasStore.getState();
  return {
    activeCanvasId: s.activeCanvasId,
    activeSpaceType: s.activeSpaceType,
    activeFolderId: s.activeFolderId,
    activeThreadId: s.activeThreadId,
    threads: s.threads,
    nodes: s.nodes,
    canvases: s.canvases,
    receptionOpen: s.receptionOpen,
    canvasSettings: s.canvasSettings,
    setActiveCanvasPermissions: s.setActiveCanvasPermissions,
    setServerProductionBible: s.setServerProductionBible,
    applyCanvasDeepLinkParams: s.applyCanvasDeepLinkParams,
    resetCanvasStateOnly,
    syncActiveFolderFromWorkspace,
    syncCanvasSharedPublic,
    syncRenamedFolderCanvasOnly,
    cleanupDeletedFolderCanvasOnly,
    loadFolderMemories: s.loadFolderMemories,
    syncActiveFolderMemoriesView,
    openCanvasInWorkspace: s.openCanvasInWorkspace,
    createAndOpenCanvas: s.createAndOpenCanvas,
  };
});
