import type { ProjectFocus } from '@/lib/timelineReferences';
import type { VersionReview } from './versionReview';
import type { TimelineTarget } from '@/lib/timelineTarget';
import type { RuntimeSnapshotResponse } from '@/lib/api';
import type { TimelineRenderJob } from '@/api/timeline';
import {
  type AgentChangesetSummary,
  type AgentClientAction,
  type AgentConfirmItem,
  type AgentCostState,
  type AgentCursorState,
  type AgentStepItem,
  type CanvasMemoryItem,
  type CollaboratorPresence,
  type FloatingAgentReplyState,
  type GenerationOutcomes,
  type MemoryScope,
  type MessageAttachmentItem,
  type NodeModality,
  type NodeStatus,
  type ReceptionMessage,
  type SelectedStyleRef,
  type TaskBoardItem,
  type ThreadContextUsage,
  type ViewportSuggestion,
} from '@/types/canvas';
import type { StoreApi } from 'zustand';

declare module '@/types/canvas' {
  interface TaskBoardItem {
    stage?: string;
    statusMessage?: string;
    startedAt?: string;
    batchId?: number;
  }
}

export interface RefPickSession {
  targetNodeId: string;
  targetTitle: string;
  allowedModalities: NodeModality[];
  selectedSourceIds: string[];
  frameSlot?: 'first' | 'last';
  frameRatio?: string;
  maxSelect?: number;
  slotLabel?: string;
  onConfirmIds?: (selectedIds: string[]) => void;
}

export interface WireDragNodeEligibility {
  ok: boolean;
  reason?: string;
  resolvedSlot?: 'first_frame' | 'last_frame' | 'reference' | 'audio_drive' | 'video_ref';
  adaptationNotice?: string;
}

export interface WireDragSession {
  anchorNodeId: string;
  handleType: 'source' | 'target';
  excludeEdgeId?: string;
  eligibilityByNodeId: Record<string, WireDragNodeEligibility>;
}

export interface NodeRuntimeInfo {
  status: NodeStatus;
  progress: number;
  message?: string;
  stage?: string;
  startedAt?: string;
  lockedByAgent?: boolean;
  gracefulLanding?: boolean;
  lastSkipReason?: string;
}

export interface QueuedSteerItem {
  id: string;
  content: string;
  threadId?: string | null;
  runId?: string | null;
  styleRefs?: SelectedStyleRef[];
  styleCardIds?: string[];
  styleTitles?: string[];
}

export interface ActiveRunAnnotationsState {
  runId: string | null;
  threadId?: string | null;
  items: Record<string, unknown>[];
}

export interface ToastMessage {
  id: string;
  text: string;
  kind?: 'info' | 'success' | 'warning';
}

export interface ViewportFocusRequest {
  agent?: 'auto' | 'requested';
  runId?: string;
  threadId?: string;
  nodeIds: string[];
  highlight?: boolean;
  ts: number;
}

export type ComposerBanner =
  | { kind: 'delivered'; agentText: string; expiresAt?: number }
  | { kind: 'waiting_approval'; runId: string; titles: string[] }
  | { kind: 'waiting_generation'; titles: string[] }
  | {
      kind: 'completed';
      count: number;
      runId?: string;
      threadId?: string;
      nodeId?: string;
      failureTarget?: boolean;
      generationOutcomes?: GenerationOutcomes;
    }
  | {
      kind: 'error';
      text: string;
      errorCode?: string;
      retry?: { launchId: string } | { runId: string; threadId: string };
    };

export type ComposerBannerState = ComposerBanner;

export interface MemorySavedBannerState {
  memory: CanvasMemoryItem;
  scope: MemoryScope;
  replacedMemory?: CanvasMemoryItem | null;
  folderId?: string | null;
  canvasId?: string | null;
}

export interface SubmittedPrompt {
  retryOf?: string;
  canvasId: string;
  threadId: string;
  launchId: string;
  runId?: string;
  text: string;
  selectedNodeIds?: string[];
  focusedNodeIds?: string[];
  pointAnchor?: { x: number; y: number } | null;
  characterIds?: string[];
  turnBinding?: import('@/types/canvas').TurnBinding;
  styleRefs?: SelectedStyleRef[];
  styleCardIds?: string[];
  styleTitles?: string[];
  commentIds?: string[];
  rawAnnotations?: Record<string, unknown>[];
  attachments?: MessageAttachmentItem[];
}

export interface ProviderRuntimeStatus {
  loaded: boolean;
  deepseekEnabled: boolean;
  arkEnabled: boolean;
  speechEnabled: boolean;
  dashscopeEnabled: boolean;
  dashscopeAudioEnabled?: boolean;
  dashscopeKeyEnabled: boolean;
  dashscopeWorkspaceEnabled: boolean;
  volcengineIclEnabled?: boolean;
  volcengineIclTrainEnabled?: boolean;
  volcengineIclSpeakerId?: string;
  minimaxEnabled: boolean;
  klingEnabled: boolean;
}

export type LibraryTab = 'assets' | 'templates' | 'styles' | 'history';
export type ImageStudioTool =
  | 'crop'
  | 'split'
  | 'cutout'
  | 'relight'
  | 'inpaint'
  | 'erase'
  | 'annotate'
  | 'angle'
  | 'resize'
  | 'outpaint';

export interface ComposerThreadDraftEntry {
  literalCharacterIds?: string[];
  timelineTarget?: TimelineTarget;
  draft: string;
  refNodeIds: string[];
  mentionLinkedNodeIds: string[];
  styleRefs: SelectedStyleRef[];
}
export type VideoStudioTool = 'trim' | 'breakdown' | 'retake' | 'replace' | 'erase';
export type AudioStudioTool = 'trim' | 'subtitles';
export type SettingsSection =
  | 'profile'
  | 'preferences'
  | 'memory'
  | 'providers'
  | 'connectors'
  | 'eval';

export interface RuntimeStoreState {
  nodeRuntime: Record<string, NodeRuntimeInfo>;
  messagesByThread: Record<string, ReceptionMessage[]>;
  messagesHasMoreByThread: Record<string, boolean>;
  messagesOldestIdByThread: Record<string, string | null>;
  loadingOlderMessagesByThread: Record<string, boolean>;
  taskBoard: TaskBoardItem[];
  awaitingApprovalNodeIds: Record<string, true>;
  activeRunId: string | null;
  activeRunStatus: string | null;
  activeRunsByThread: Record<
    string,
    { runId: string; status: string; approvalPlanNote?: string }
  >;
  composerBanner: ComposerBanner | null;
  memorySavedBanner: MemorySavedBannerState | null;
  floatingAgentCard: FloatingAgentReplyState | null;
  waitingApprovalMinimized: boolean;
  submittedPrompts: SubmittedPrompt[];
  approvalSelections: Record<string, { canvasId: string | null; skipped: Map<string, number> }>;
  providerStatus: ProviderRuntimeStatus;
  pendingByokAction: (() => void | Promise<void>) | null;

  // AI-Native Agent runtime state
  pendingConfirmations: AgentConfirmItem[];
  confirmingRequestIds: Record<string, boolean>;
  libraryRefreshTicks: { assets: number; templates: number; styles: number };
  runCostByRunId: Record<string, AgentCostState>;
  queuedSteers: QueuedSteerItem[];
  threadContextUsage: Record<string, ThreadContextUsage>;
  flashingNodeIds: Record<string, number>;
  agentCursor: AgentCursorState | null;
  activeRunAnnotations: ActiveRunAnnotationsState | null;
  hoveredAnnotations: Record<string, unknown>[] | null;
  hoveredDraftNodeIds: string[];
  viewportSuggestion: ViewportSuggestion | null;
  viewportFocusRequest: ViewportFocusRequest | null;
  toastMessage: ToastMessage | null;

  // Canvas interaction & Point-and-Mark state
  spacePanning: boolean;
  canvasInteractiveLocked: boolean;
  pointAnchor: { x: number; y: number } | null;
  canvasToolMode: 'select' | 'annotate' | 'comment';

  // Canvas UI overlays & Classic Studio Modals
  sidebarCollapsed: boolean;
  sidebarWidth: number;
  receptionWidth: number;
  minimapVisible: boolean;
  fullscreenNodeId: string | null;
  fullscreenStartEdit: boolean;
  fullscreenPreviewVersion?: number;
  assetDrawerOpen: boolean;
  libraryTab: LibraryTab;
  settingsModalOpen: boolean;
  settingsModel: string | null;
  settingsSection: SettingsSection;
  settingsMemoryScope: MemoryScope | null;
  shareModalOpen: boolean;
  shortcutsModalOpen: boolean;
  searchModalOpen: boolean;

  imageStudioNodeId: string | null;
  imageStudioTool: ImageStudioTool;
  videoStudioNodeId: string | null;
  videoStudioTool: VideoStudioTool;
  audioStudioNodeId: string | null;
  audioStudioTool: AudioStudioTool;
  commentsModalOpen: boolean;
  commentsTargetNodeId: string | null;
  storyboardOpen: boolean;
  storyboardInitialNodeIds: string[];
  /** Timeline Studio: video node carrying `config.timeline_spec` to edit (null = build from canvas nodes) */
  storyboardTimelineNodeId: string | null;
  storyboardFocus?: ProjectFocus;
  versionReview?: VersionReview;
  layoutReview?: import('./canvasLayoutActions').LayoutReview;
  /** Timeline Studio render / bundle jobs keyed by job_id (SSE `timeline.render_progress` + polling) */
  timelineRenderJobs: Record<string, TimelineRenderJob>;
  timelineSubscriptions: Record<string, import('./timelineJobs').TimelineSubscription>;
  characterModalOpen: boolean;
  characterModalDraftFromNodeId: string | null;
  saveTemplateModalNodeIds: string[] | null;
  saveTemplateDefaultName: string;
  localEditingNodeId: string | null;
  pendingComposerInsertText: { text: string; tick: number } | null;
  highlightedNodeId: string | null;

  // Real-time collaborator presence & viewport following
  collaborators: CollaboratorPresence[];
  editingCollabLabelByNodeId: Record<string, string>;
  followingUserId: string | null;
  followPaused: boolean;
  spotlightInvite: CollaboratorPresence | null;

  // Shared draft & explicit node refs across Bottom Command Bar and Right Agent Panel (isolated per thread)
  activeComposerThreadId: string;
  composerDraftByThread: Record<string, ComposerThreadDraftEntry>;
  timelineTarget?: TimelineTarget;
  composerDraft: string;
  composerRefNodeIds: string[];
  composerMentionLinkedNodeIds: string[];
  composerStyleRefs: SelectedStyleRef[];
  literalCharacterIds: string[];
  excludedSelectedIds: string[];

  // Interactive canvas reference-picking mode (multi-select eligible upstream nodes on canvas)
  refPickSession: RefPickSession | null;
  // Live manual edge drag / reconnect compatibility session (precomputed O(1) traffic-light map)
  wireDragSession: WireDragSession | null;

  composerExpandTick: number;
  addMenuTick: number;
  uploadTriggerTick: number;

  setNodeRuntime: (nodeId: string, patch: Partial<NodeRuntimeInfo>) => void;
  setNodeRuntimesBatch: (patches: Record<string, Partial<NodeRuntimeInfo>>) => void;
  appendThreadMessage: (threadId: string, msg: ReceptionMessage) => void;
  prependOlderThreadMessages: (
    threadId: string,
    olderMsgs: ReceptionMessage[],
    hasMore: boolean,
    oldestId: string | null,
  ) => void;
  setLoadingOlderMessages: (threadId: string, loading: boolean) => void;
  patchThreadMessage: (
    threadId: string,
    messageId: string,
    patch: Partial<ReceptionMessage>,
  ) => void;
  upsertApprovalReplacedMessage: (
    threadId: string,
    opts: {
      id: string;
      content: string;
      runId?: string;
      beforeMessageId?: string;
      createdAt?: string;
      isOptimistic?: boolean;
    },
  ) => void;
  reconcileUserMessageId: (threadId: string, tempId: string, serverId: string) => void;
  removeThreadMessage: (threadId: string, messageId: string) => void;
  removeThreadMessages: (threadId: string) => void;
  upsertTaskBoardItems: (items: TaskBoardItem[]) => void;
  updateTaskBoardItem: (taskId: string, patch: Partial<TaskBoardItem>) => void;
  setActiveRun: (
    runId: string | null,
    status: string | null,
    threadId?: string | null,
    approvalPlanNote?: string,
    opts?: { preserveGlobalIfOtherLive?: boolean },
  ) => void;
  setComposerBanner: (banner: ComposerBanner | null) => void;
  setMemorySavedBanner: (banner: MemorySavedBannerState | null) => void;
  setFloatingAgentCard: (
    card:
      | FloatingAgentReplyState
      | null
      | ((prev: FloatingAgentReplyState | null) => FloatingAgentReplyState | null),
  ) => void;
  dismissFloatingAgentCard: () => void;
  setWaitingApprovalMinimized: (minimized: boolean) => void;
  rememberPrompt: (snapshot: SubmittedPrompt) => void;
  bindPromptRun: (
    launchId: string,
    response: { run_id: string; canvas_id: string; thread_id: string; status: string },
  ) => void;
  setProviderStatus: (patch: Partial<ProviderRuntimeStatus>) => void;
  setPendingByokAction: (fn: (() => void | Promise<void>) | null) => void;
  consumePendingByokAction: () => (() => void | Promise<void>) | null;
  markPendingLaunchCancelled: (threadId: string, launchId?: string) => void;
  isPendingLaunchCancelled: (threadId: string, launchId?: string) => boolean;
  clearPendingLaunchCancelled: (threadId: string) => void;

  // AI-Native Agent actions
  setLatestStreamId: (streamId: string | null) => void;
  startThreadStreaming: (
    threadId: string,
    runId: string,
    opts?: { resetForNewTurn?: boolean },
  ) => void;
  appendStreamingThinking: (threadId: string, runId: string, delta: string) => void;
  appendStreamingText: (
    threadId: string,
    runId: string,
    delta: string,
    newSegment?: boolean,
  ) => void;
  resetStreamingStep: (
    threadId: string,
    runId: string,
    textLen?: number,
    thinkingLen?: number,
  ) => void;
  upsertStreamingStep: (threadId: string, runId: string, step: AgentStepItem) => void;
  setStreamingWaitingGeneration: (
    threadId: string,
    runId: string,
    info: { pendingTaskIds: string[]; titles: string[] } | null,
  ) => void;
  attachSuggestionsToThread: (
    threadId: string,
    options: string[],
    expectedRunId?: string,
  ) => void;
  attachClientActionToThread: (
    threadId: string,
    action: AgentClientAction,
    expectedRunId?: string,
  ) => void;
  clearThreadSuggestions: (threadId: string) => void;
  finalizeThreadStreamMessage: (threadId: string, msg: ReceptionMessage) => void;
  clearThreadStreaming: (threadId?: string, expectedRunId?: string) => void;
  markRunMessagesReverted: (runId: string, summary?: import('@/types/canvas').RevertSummary) => void;
  patchRunChangesetSummary: (runId: string, summary: AgentChangesetSummary) => void;
  bumpLibraryRefresh: (kind: 'assets' | 'templates' | 'styles' | 'all') => void;
  upsertPendingConfirmation: (item: AgentConfirmItem) => void;
  setConfirmingRequest: (requestId: string, busy: boolean) => void;
  setPendingConfirmationError: (requestId: string, errorMsg: string | null | undefined) => void;
  resolvePendingConfirmation: (
    requestId: string,
    approved: boolean,
    opts?: { cancelled?: boolean; resultPreview?: string; mediaUrls?: string[] },
  ) => void;
  removePendingConfirmation: (requestId: string) => void;
  setRunCost: (runId: string, cost: AgentCostState) => void;
  addQueuedSteer: (steer: QueuedSteerItem) => void;
  removeQueuedSteer: (
    messageId: string,
    opts?: {
      threadId?: string | null;
      content?: string;
      styleCardIds?: string[];
      keepMessageBubble?: boolean;
    },
  ) => void;
  consumeQueuedSteers: (opts: {
    runId?: string | null;
    threadId?: string | null;
    messageIds?: string[];
  }) => void;
  clearQueuedSteers: (threadId?: string | null) => void;
  setThreadContextUsage: (threadId: string, usage: ThreadContextUsage) => void;
  pruneDeletedNodes: (nodeIds: string[]) => void;
  pulseFlashingNodes: (nodeIds: string[]) => void;
  setAgentCursor: (cursor: AgentCursorState | null) => void;
  setActiveRunAnnotations: (payload: ActiveRunAnnotationsState | null) => void;
  clearActiveRunAnnotations: (runId?: string | null, threadId?: string | null) => void;
  setHoveredAnnotations: (items: Record<string, unknown>[] | null) => void;
  setHoveredDraftNodeIds: (ids: string[]) => void;
  setViewportSuggestion: (suggestion: ViewportSuggestion | null) => void;
  requestViewportFocus: (req: ViewportFocusRequest | null) => void;
  markCanvasInteraction: () => void;
  showToast: (text: string, kind?: 'info' | 'success' | 'warning') => void;
  clearToast: () => void;

  setSpacePanning: (panning: boolean) => void;
  setCanvasInteractiveLocked: (locked: boolean | ((prev: boolean) => boolean)) => void;
  setPointAnchor: (anchor: { x: number; y: number } | null) => void;
  setCanvasToolMode: (mode: 'select' | 'annotate' | 'comment' | 'circle') => void;

  setSidebarCollapsed: (collapsed: boolean | ((prev: boolean) => boolean)) => void;
  setSidebarWidth: (width: number) => void;
  setReceptionWidth: (width: number) => void;
  setMinimapVisible: (visible: boolean | ((prev: boolean) => boolean)) => void;
  openFullscreenNode: (nodeId: string | null, startEdit?: boolean, previewVersion?: number) => void;
  setAssetDrawerOpen: (open: boolean | ((prev: boolean) => boolean)) => void;
  openLibraryDrawer: (open: boolean, tab?: LibraryTab) => void;
  openSettingsModal: (
    open: boolean,
    section?: SettingsSection,
    memoryScope?: MemoryScope | null,
    model?: string,
  ) => void;
  setShareModalOpen: (open: boolean) => void;
  setShortcutsModalOpen: (open: boolean | ((prev: boolean) => boolean)) => void;
  setSearchModalOpen: (open: boolean | ((prev: boolean) => boolean)) => void;

  openImageStudio: (nodeId: string | null, tool?: ImageStudioTool) => void;
  openVideoStudio: (nodeId: string | null, tool?: VideoStudioTool) => void;
  openAudioStudio: (nodeId: string | null, tool?: AudioStudioTool) => void;
  openCommentsModal: (open: boolean, targetNodeId?: string | null) => void;
  openStoryboardPlayer: (
    arg?: string[] | { nodeIds?: string[] | null; timelineNodeId?: string | null; focus?: ProjectFocus } | null,
  ) => void;
  closeStoryboardPlayer: () => void;
  setStoryboardTimelineNodeId: (nodeId: string | null) => void;
  upsertTimelineRenderJob: (job: TimelineRenderJob) => void;
  openCharacterModal: (open: boolean, fromNodeId?: string | null) => void;
  openSaveTemplateModal: (nodeIds: string[] | null, defaultName?: string) => void;
  setLocalEditingNodeId: (id: string | null) => void;
  insertTextIntoComposer: (snippet: string) => void;
  consumePendingComposerInsert: () => string | null;
  pulseHighlightNode: (nodeId: string) => void;

  setCollaborators: (items: CollaboratorPresence[], currentUserId?: string | null) => void;
  upsertCollaborator: (item: CollaboratorPresence, currentUserId?: string | null) => void;
  pauseFollowing: () => void;
  setFollowingUserId: (userId: string | null) => void;
  setSpotlightInvite: (invite: CollaboratorPresence | null) => void;

  syncComposerActiveThread: (nextThreadId: string) => void;
  clearComposerDraftForThread: (threadId: string) => void;
  setComposerDraft: (draft: string) => void;
  addComposerRefNodes: (nodeIds: string[]) => void;
  setComposerRefNodes: (nodeIds: string[]) => void;
  removeComposerRefNode: (nodeId: string) => void;
  clearComposerRefNodes: () => void;
  addComposerMentionLinkedNode: (nodeId: string) => void;
  setComposerMentionLinkedNodes: (nodeIds: string[]) => void;
  removeComposerMentionLinkedNode: (nodeId: string) => void;
  clearComposerMentionLinkedNodes: () => void;
  attachComposerStyleRef: (ref: SelectedStyleRef) => 'attached' | 'duplicate' | 'limit';
  setComposerStyleRefs: (refs: SelectedStyleRef[]) => void;
  removeComposerStyleRef: (styleId: string) => void;
  clearComposerStyleRefs: () => void;
  excludeSelectedNodeId: (nodeId: string) => void;
  includeSelectedNodeId: (nodeId: string) => void;
  clearExcludedSelectedIds: () => void;
  pruneExcludedSelectedIds: (selectedIds: string[]) => void;

  startRefPickSession: (session: {
    targetNodeId: string;
    targetTitle: string;
    allowedModalities: NodeModality[];
    initialSelectedIds: string[];
    frameSlot?: 'first' | 'last';
    frameRatio?: string;
    maxSelect?: number;
    slotLabel?: string;
    onConfirmIds?: (selectedIds: string[]) => void;
  }) => void;
  toggleRefPickSource: (sourceNodeId: string) => void;
  cancelRefPickSession: () => void;
  setWireDragSession: (session: WireDragSession | null) => void;

  triggerComposerExpand: () => void;
  triggerAddMenu: () => void;
  triggerCanvasUpload: () => void;

  hydrateFromSnapshot: (
    snapshot: RuntimeSnapshotResponse,
    initialNodeStatuses?: Record<string, NodeStatus>,
    opts?: { preserveTransientUi?: boolean },
  ) => void;
  resetRuntime: () => void;
  resetRuntimeSession: () => void;
}

export interface RuntimeActionContext {
  set: StoreApi<RuntimeStoreState>['setState'];
  get: StoreApi<RuntimeStoreState>['getState'];
}
