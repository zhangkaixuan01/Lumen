import type { Edge, Node } from '@xyflow/react';

export type NodeModality = 'text' | 'image' | 'video' | 'audio';
export type SpaceType = 'personal' | 'team';
export type AccessRole = 'owner' | 'editor' | 'viewer';
export type GenerationAutonomy = 'manual' | 'smart' | 'auto';
export type PinColor = 'emerald' | 'amber' | 'blue' | 'purple' | 'rose' | null;
export type TextCardColor = 'default' | 'amber' | 'emerald' | 'sky' | 'violet' | 'rose';

export type NodeStatus =
  | 'idle'
  | 'queued'
  | 'planning'
  | 'generating'
  | 'needs_review'
  | 'done'
  | 'failed';

export type ExecutionMode = 'manual' | 'agent';

export interface MediaFacts {
  object_key?: string;
  frame_sample?: { frame_index: number; pts: number; time_base: string; presentation_sec: number };
  frame_request?: { which: string; timestamp_sec?: number | null; exact: boolean };
  pause_edit?: { original_sec: number; new_sec: number; delta_sec: number; at_sec: number; threshold_db: number; minimum_sec: number };
  image_revision?: {
    id: string;
    version: number;
    version_id?: string | null;
    protected_outside?: boolean;
    difference?: { comparable: boolean; changed_fraction?: number };
  };
  purpose?: string;
  has_audio?: boolean;
  has_audio_signal?: boolean;
  duration_sec?: number;
  audio_mismatch?: boolean;
  fps?: number;
  operation?: string;
  subtitle_position?: 'top' | 'bottom';
  origin_node_id?: string;
  origin_version?: number;
  origin_unavailable?: boolean;
  ancestor_node_id?: string;
  ancestor_version?: number;
  ancestor_unavailable?: boolean;
}

export interface NodeVersionItem extends MediaFacts {
  has_timeline_spec?: boolean;
  rendered_revision?: number;
  asset_id?: string;
  generation_provider?: string;
  fps?: number;
  id?: string;
  version: number;
  prompt: string;
  created_at: string;
  text?: string;
  transcript?: string;
  url?: string;
  thumbnail_url?: string;
  last_frame_url?: string | null;
  duration?: number;
  mime_type?: string;
  model_id?: string;
  seed?: number | null;
  vendor_task_id?: string | null;
  is_draft?: boolean;
  resolution?: string;
  track_type?: string;
  track_description?: string;
  dubbed_video_url?: string;
  source?: string;
  is_uploaded?: boolean;
  width?: number;
  height?: number;
  ratio?: string;
}

export interface MediaNodeData extends Record<string, unknown> {
  modality: NodeModality;
  title: string;
  executionMode: ExecutionMode;
  prompt: string;
  model?: string;
  params?: Record<string, unknown>;
  pinColor?: PinColor;
  pinColors?: Exclude<PinColor, null>[];
  cardColor?: TextCardColor;
  cardWidth?: number;
  cardHeight?: number;
  locked?: boolean;
  agentName?: string;
  agentColor?: string;
  agentRole?: string;
  last_skip_reason?: string;
  created_at?: string;
  /**
   * Raw `config.timeline_spec` (TimelineSpec v1) of a Timeline Studio video node.
   * Only present on 成片工程 / timeline draft nodes; versions' snapshots stay server-side.
   */
  timelineSpec?: Record<string, unknown> | null;
  output?: MediaFacts & {
    asset_id?: string;
    prompt?: string;
    text?: string;
    transcript?: string;
    subtitle_srt?: string;
    reasoning?: string;
    url?: string;
    thumbnail_url?: string;
    first_frame_url?: string | null;
    last_frame_url?: string | null;
    duration?: number;
    mime_type?: string;
    model_id?: string;
    seed?: number | null;
    vendor_task_id?: string | null;
    ratio?: string;
    width?: number;
    height?: number;
    source?: string;
    is_uploaded?: boolean;
    is_draft?: boolean;
    resolution?: string;
    track_type?: string;
    track_description?: string;
    dubbed_video_url?: string;
    active_version?: number;
    active_version_id?: string | null;
    versions?: NodeVersionItem[];
    versions_count?: number;
    versions_max_version?: number;
    versions_trimmed?: boolean;
    error?: string | null;
  };
}

export interface GroupNodeData extends Record<string, unknown> {
  locked?: boolean;
  title: string;
  color?: string;
  memberNodeIds?: string[];
}

export type EdgeSlotType =
  | 'first_frame'
  | 'last_frame'
  | 'reference'
  | 'audio_drive'
  | 'video_ref';

export interface LumenEdgeData extends Record<string, unknown> {
  slot?: EdgeSlotType | string;
  relation?: string;
  created_at?: string;
}

export type LumenMediaNode = Node<MediaNodeData, 'mediaNode'>;
export type LumenGroupNode = Node<GroupNodeData, 'groupNode'>;
export type LumenNode = LumenMediaNode | LumenGroupNode;
export type LumenEdge = Edge<LumenEdgeData>;

export interface ThreadItem {
  id: string;
  role: 'reception_desk' | 'general';
  title: string;
}

export interface TeamItem {
  id: string;
  name: string;
  owner_id: string;
  is_default: boolean;
  role?: 'owner' | 'member';
  member_count?: number;
  invite_code?: string | null;
  created_at: string;
  updated_at: string;
}

export interface TeamMemberItem {
  user_id: string;
  username: string;
  nickname: string;
  email?: string | null;
  avatar_url?: string | null;
  role: 'owner' | 'member';
  joined_at?: string;
}

export interface FolderItem {
  id: string;
  name: string;
  space_type: SpaceType;
  team_id?: string | null;
  owner_id?: string | null;
  owner_name?: string;
  can_edit?: boolean;
  access_role?: AccessRole;
  pending_request_id?: string | null;
  canvas_count: number;
  preview_covers: (string | null)[];
  settings?: { memories?: CanvasMemoryItem[]; [k: string]: unknown };
  created_at: string;
  updated_at: string;
}

export interface AssetItem extends MediaFacts {
  width?: number;
  height?: number;
  duration?: number;
  resolution?: string;
  model_id?: string;
  source?: string;
  track_type?: string;
  entry_kind?: 'upload' | 'snapshot' | 'derived' | 'generated' | 'copy';
  source_node_id?: string;
  id: string;
  canvas_id?: string | null;
  media_type: string;
  url: string;
  thumbnail_url?: string | null;
  mime_type?: string;
  file_size?: number;
  title: string;
  prompt?: string;
  text?: string;
  folder?: string | null;
  space_type?: SpaceType;
  saved?: boolean;
  can_delete?: boolean;
  created_at?: string;
}

export interface WorkflowTemplateNodeSpec {
  key: string;
  node_type: NodeModality;
  title: string;
  dx: number;
  dy: number;
  prompt?: string;
  model?: string;
  text?: string;
  url?: string;
  card_color?: TextCardColor;
  params?: Record<string, unknown>;
}

export interface WorkflowTemplateItem {
  id: string;
  user_id?: string | null;
  team_id?: string | null;
  space_type: 'public' | 'personal' | 'team';
  name: string;
  description: string;
  tags?: string[];
  cover_url?: string | null;
  graph_data: {
    nodes: WorkflowTemplateNodeSpec[];
    edges: {
      source: string;
      target: string;
      source_handle?: string | null;
      target_handle?: string | null;
      edge_meta?: Record<string, unknown>;
    }[];
    group_color?: string;
    group_title?: string;
    character_cards?: CharacterCardItem[];
  };
  created_at: string;
}

export interface CollaboratorPresence {
  user_id: string;
  username: string;
  nickname: string;
  avatar_url?: string | null;
  x: number;
  y: number;
  zoom: number;
  ts: number;
  editing_node_id?: string | null;
  editing_node_title?: string | null;
}

export interface CharacterCardItem {
  id: string;
  name: string;
  aliases?: string[];
  role_tag?: string;
  description: string;
  reference_image_urls: string[];
  source_node_ids?: string[];
  avatar_url?: string | null;
  voice_id?: string | null;
  voice_clone_id?: string | null;
  voice_model_spec?: string | null;
  voice_reference_audio_url?: string | null;
  ark_asset_id?: string | null;
  negative_prompt?: string;
  created_at?: string;
  updated_at?: string;
}

export type MemoryScope = 'user' | 'project' | 'canvas';
export type MemoryCategory = 'style' | 'character' | 'workflow' | 'constraint' | 'general';

export interface CanvasMemoryItem {
  id: string;
  text: string;
  category?: MemoryCategory;
  enabled?: boolean;
  created_at: string;
  updated_at?: string;
}

export interface CommentReplyItem {
  id: string;
  author: string;
  author_id?: string;
  author_avatar_url?: string | null;
  text: string;
  created_at: string;
}

export interface CanvasCommentItem {
  id: string;
  x: number;
  y: number;
  text: string;
  author: string;
  author_id?: string;
  author_avatar_url?: string | null;
  created_at: string;
  node_id?: string | null;
  kind?: 'comment' | 'annotate';
  resolved?: boolean;
  replies?: CommentReplyItem[];
}

export interface ProductionBibleData {
  default_ratio?: string;
  visual_style?: string;
  negative_constraints?: string;
  audio_pacing?: string;
  color_palette?: string;
  lighting?: string;
  camera_language?: string;
  safe_zones?: string;
  preset_style_id?: string;
  preset_format_id?: string;
  preset_managed_keys?: string[];
  updated_at?: string;
  [key: string]: unknown;
}

export type StyleCardKind = 'style' | 'format';
export type StyleCardSpaceType = 'official' | 'personal' | 'team';
export type StyleCardCategory =
  | 'media_format'
  | 'cinema_auteur'
  | 'film_genre'
  | 'animation_acg'
  | 'short_drama_social'
  | 'commercial_tvc'
  | 'fine_art_editorial';

export interface StyleCardRecommendedModels {
  image: string[];
  video: string[];
  audio: string[];
}

export interface StyleCardItem {
  style_id: string;
  space_type: StyleCardSpaceType;
  owner_user_id?: string | null;
  team_id?: string | null;
  forked_from_style_id?: string | null;
  kind: StyleCardKind;
  category: StyleCardCategory;
  category_label: string;
  title: string;
  aliases: string[];
  tags: string[];
  summary_l0: string;
  default_ratio?: string | null;
  bible_medium_anchor: string;
  optical_and_color: string;
  camera_and_staging: string;
  pacing_and_sound: string;
  safe_zones_and_specs: string;
  shot_prompt_formula: string;
  positive_guardrails: string;
  recommended_models: StyleCardRecommendedModels;
  available_recommended_models?: StyleCardRecommendedModels;
  inspect_checklist: string[];
  preview_image_urls: string[];
  can_edit: boolean;
  can_delete: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface StyleCardCreatePayload {
  space_type?: 'personal' | 'team';
  team_id?: string | null;
  kind?: StyleCardKind;
  category?: StyleCardCategory | string;
  title: string;
  aliases?: string[];
  tags?: string[];
  summary_l0?: string;
  default_ratio?: string | null;
  bible_medium_anchor: string;
  optical_and_color?: string;
  camera_and_staging?: string;
  pacing_and_sound?: string;
  safe_zones_and_specs?: string;
  shot_prompt_formula?: string;
  positive_guardrails?: string;
  recommended_models?: StyleCardRecommendedModels | null;
  inspect_checklist?: string[];
  forked_from_style_id?: string | null;
  inherit_fork_previews?: boolean;
  preview_asset_ids?: string[];
  preview_canvas_id?: string | null;
  preview_node_ids?: string[];
}

export interface StyleCardUpdatePayload {
  space_type?: 'personal' | 'team';
  team_id?: string | null;
  kind?: StyleCardKind;
  category?: StyleCardCategory | string;
  title?: string;
  aliases?: string[];
  tags?: string[];
  summary_l0?: string;
  default_ratio?: string | null;
  bible_medium_anchor?: string;
  optical_and_color?: string;
  camera_and_staging?: string;
  pacing_and_sound?: string;
  safe_zones_and_specs?: string;
  shot_prompt_formula?: string;
  positive_guardrails?: string;
  recommended_models?: StyleCardRecommendedModels | null;
  inspect_checklist?: string[];
  preview_asset_ids?: string[];
  preview_canvas_id?: string | null;
  preview_node_ids?: string[];
}

export interface StyleCardExtractPayload {
  asset_ids?: string[];
  canvas_id?: string | null;
  node_ids?: string[];
  hint_text?: string;
  preferred_kind?: StyleCardKind | null;
  auto_save?: boolean;
  space_type?: 'personal' | 'team';
  team_id?: string | null;
}

export interface StyleCardDraft {
  kind: StyleCardKind;
  category: StyleCardCategory;
  title: string;
  aliases: string[];
  tags: string[];
  summary_l0: string;
  default_ratio?: string | null;
  bible_medium_anchor: string;
  optical_and_color: string;
  camera_and_staging: string;
  pacing_and_sound: string;
  safe_zones_and_specs: string;
  shot_prompt_formula: string;
  positive_guardrails: string;
  recommended_models?: StyleCardRecommendedModels;
  inspect_checklist?: string[];
}

export interface StyleCardExtractResponse {
  draft: StyleCardDraft;
  source_image_count: number;
  saved?: StyleCardItem | null;
}

export interface SelectedStyleRef {
  style_id: string;
  title: string;
  kind: StyleCardKind;
  space_type: StyleCardSpaceType;
  default_ratio?: string | null;
}

export interface CanvasSettingsData {
  memories?: CanvasMemoryItem[];
  comments?: CanvasCommentItem[];
  production_bible?: ProductionBibleData | null;
  shared_public?: boolean;
  agent_appearance?: 'character' | 'dot';
  agent_sound?: boolean;
  generation_mode?: GenerationAutonomy;
  snap_to_grid?: boolean;
  allow_node_lock?: boolean;
}

export interface UserPreferencesData {
  custom_instructions?: string;
  generation_mode?: GenerationAutonomy;
  media_tier?: 'auto' | 'economy' | 'quality';
  learn_from_generations?: boolean;
  ai_watermark?: boolean;
  bio?: string;
  agent_thinking_effort?: string;
  agent_budget_cny?: number | null;
  memories?: CanvasMemoryItem[];
}

export type DeletionBaseline = {
  purpose: 'delete' | 'cleanup' | 'history';
  nodes: Record<string, Record<string, unknown>>;
  groups: Record<string, string[]>;
  edges: Record<string, [string, string, string | null]>;
};

export interface ApiNodeRecord {
  id: string;
  canvas_id: string;
  node_type: NodeModality;
  title: string;
  status: NodeStatus;
  execution_mode: ExecutionMode;
  position_x: number;
  position_y: number;
  width?: number | null;
  height?: number | null;
  config: Record<string, unknown>;
  output: Record<string, unknown>;
  summary: string;
  version: number;
  created_at?: string;
  updated_at?: string;
}

export interface ApiEdgeRecord {
  id: string;
  canvas_id: string;
  source_node_id: string;
  target_node_id: string;
  source_handle?: string | null;
  target_handle?: string | null;
  edge_meta?: Record<string, unknown>;
  created_at?: string;
}

export interface CanvasSummary {
  id: string;
  title: string;
  description?: string;
  space_type: SpaceType;
  team_id?: string | null;
  folder_id: string | null;
  owner_id?: string | null;
  owner_name?: string;
  can_edit?: boolean;
  access_role?: AccessRole;
  pending_request_id?: string | null;
  cover_url?: string | null;
  viewport?: Record<string, unknown>;
  settings?: CanvasSettingsData;
  created_at?: string;
  updated_at?: string;
  nodes?: ApiNodeRecord[];
  edges?: ApiEdgeRecord[];
  threads: ThreadItem[];
}

export type NotificationKind =
  | 'edit_request'
  | 'edit_request_approved'
  | 'edit_request_rejected'
  | 'edit_permission_revoked'
  | 'team_invited';

export interface NotificationItem {
  id: string;
  kind: NotificationKind;
  title: string;
  body: string;
  payload: Record<string, unknown>;
  is_read: boolean;
  actor_user_id?: string | null;
  actor_avatar_url?: string | null;
  created_at: string;
}

export interface CollaboratorGrantItem {
  grant_id: string;
  user_id: string;
  username: string;
  nickname: string;
  avatar_url?: string | null;
  scope: 'canvas' | 'folder';
  inherited_from_folder: boolean;
  granted_at: string;
}

export interface PendingEditRequestItem {
  can_grant_folder?: boolean;
  folder_id?: string | null;
  request_id: string;
  user_id: string;
  username: string;
  nickname: string;
  avatar_url?: string | null;
  message: string;
  resource_type: 'canvas' | 'folder';
  created_at: string;
}

export interface SearchSourceItem {
  title: string;
  url: string;
  site?: string;
  snippet?: string;
}

export interface CandidateChoice {
  node_id: string;
  slot: string;
  version: number | null;
  version_id: string | null;
  evaluation_version: number | null;
  draft: number | null;
  preview_checksum: number;
  confirm_only: boolean;
  source_run_id?: string;
  content?: string;
}

export interface TurnBinding {
  candidate?: CandidateChoice;
  ambiguous_pair?: boolean;
  image_order: string[];
  image_versions: Record<string, string>;
  literal_character_ids: string[];
}

export interface AgentStepItem {
  attempt?: number;
  eventId?: string;
  unnumbered?: boolean;
  at?: number;
  step: number;
  tool?: string;
  summary: string;
  nodeIds: string[];
  nodeTitles?: Record<string, string>;
  status: 'running' | 'done' | 'error';
}

export type AgentConfirmKind =
  | 'delete_nodes'
  | 'delete_assets'
  | 'delete_character_cards'
  | 'delete_templates'
  | 'mcp_tool_call';

export interface AgentConfirmDisplayItem {
  id: string;
  title: string;
  subtitle?: string;
  mediaType?: string;
  thumbnailUrl?: string | null;
  folder?: string | null;
  spaceType?: string;
  scope?: string;
}

export interface AgentConfirmItem {
  runId: string;
  threadId?: string | null;
  requestId: string;
  kind: AgentConfirmKind;
  requesterUserId?: string | null;
  nodeIds: string[];
  assetIds?: string[];
  cardIds?: string[];
  templateIds?: string[];
  scope?: string;
  deleteScope?: string;
  titles: string[];
  items?: AgentConfirmDisplayItem[];
  connectorId?: string;
  connectorSlug?: string;
  connectorName?: string;
  toolName?: string;
  argumentsPreview?: string;
  lastError?: string;
  resultPreview?: string;
  mediaUrls?: string[];
  message: string;
  status: 'pending' | 'executing' | 'approved' | 'rejected' | 'cancelled';
}

export interface AgentCostBreakdown {
  llm: number;
  generation: number;
  tools: number;
}

export type AgentCostBasis = 'exact_usage' | 'pending' | 'estimated' | 'unpriced';
export type GenerationOutcomes = Partial<Record<'completed' | 'failed' | 'cancelled' | 'skipped' | 'pending', number>>;

export interface AgentCostState {
  costBasis?: AgentCostBasis;
  reconciled?: boolean;
  replyId?: string;
  settledNodeIds?: string[];
  settledNodeVersions?: Record<string, number>;
  generationOutcomes?: GenerationOutcomes;
  spentCny: number;
  reservedCny?: number;
  budgetCny: number | null;
  breakdown: AgentCostBreakdown;
  hasUnpriced?: boolean;
}

export interface RevertSummary {
  restored: number;
  skipped: number;
  retained: { node_id: string; title: string; reason: string }[];
}

export interface AgentChangesetSummary {
  changed_node_ids?: string[];
  changed_node_versions?: Record<string, number>;
  discussion_updates?: number;
  outside_group?: number;
  moved?: number;
  content?: number;
  created: number;
  updated: number;
  deleted: number;
  connected: number;
  grouped: number;
  layout: number;
  generated: number;
  total: number;
}

export interface CreativeSpecOption {
  label: string;
  description?: string;
}

export interface CreativeSpecQuestion {
  id: string;
  header: string;
  question?: string;
  multi_select?: boolean;
  multiSelect?: boolean;
  options: CreativeSpecOption[];
}

export interface DeliveryReceipt {
  preview_checksum?: number;
  version: number;
  version_id: string | null;
  content: string;
  origin: 'existing' | 'generated' | 'edited';
  evidence: string;
  draft: number | null;
  rendered: number | null;
}

export interface AgentClientAction {
  runId?: string;
  receipts?: Record<string, DeliveryReceipt>;
  unavailable?: string[];
  action:
    | 'download_zip'
    | 'open_preview'
    | 'open_settings'
    | 'ask_specs'
    | 'present_deliverables'
    | 'compare_candidates';
  nodeIds?: string[];
  label: string;
  questions?: CreativeSpecQuestion[];
  options?: string[];
}

export const DEFAULT_PRECOMPACT_TOKENS = 120_000;
export const DEFAULT_LIMIT_TOKENS = 160_000;
export const DEFAULT_CONTEXT_WINDOW = 1_048_576;

export interface ThreadContextUsage {
  tokens: number;
  limit_tokens: number;
  precompact_tokens: number;
  cache_hit_rate?: number | null;
  compacted_count: number;
  context_window?: number;
  system_tokens?: number;
  tools_tokens?: number;
  message_tokens?: number;
  summary_preview?: string;
}

export interface ViewportSuggestion {
  runId?: string;
  threadId?: string;
  nodeIds: string[];
  label?: string;
  highlight?: boolean;
  createdAt: number;
}

export interface AgentCursorState {
  nodeId?: string;
  x: number;
  y: number;
  label: string;
  color: string;
  updatedAt: number;
}

export interface CompactionMeta {
  beforeTokens?: number;
  afterTokens?: number;
  compactedCount?: number;
  summary?: string;
}

export interface MessageAttachmentItem {
  id?: string;
  name?: string;
  url?: string;
  thumbnail_url?: string;
  mime_type?: string;
  media_type?: 'image' | 'video' | 'audio' | 'text';
  node_id?: string;
}

export interface EntityLinkItem {
  title: string;
  node_id: string;
  occ?: number;
}

export interface ReceptionMessage {
  retryOf?: string;
  launchId?: string;
  retryHistory?: string[];
  supersededError?: boolean;
  id: string;
  role: 'user' | 'assistant' | 'system_stopped' | 'system_compacted';
  content: string;
  displayText?: string;
  isOptimistic?: boolean;
  streaming?: boolean;
  fromLiveStream?: boolean;
  isError?: boolean;
  /** Resume via the original import receipt, never as an ordinary chat retry. */
  retryFromHome?: boolean;
  selectedNodeIds?: string[];
  focusedNodeIds?: string[];
  characterIds?: string[];
  turnBinding?: TurnBinding;
  styleRefs?: SelectedStyleRef[];
  styleCardIds?: string[];
  styleTitles?: string[];
  commentIds?: string[];
  pointAnchor?: { x: number; y: number } | null;
  rawAnnotations?: Record<string, unknown>[];
  entityLinks?: EntityLinkItem[];
  attachments?: MessageAttachmentItem[];
  annotationCount?: number;
  thinkingSeconds?: number | null;
  reasoning?: string;
  searchSources?: SearchSourceItem[];
  runId?: string;
  steps?: AgentStepItem[];
  changesetSummary?: AgentChangesetSummary;
  generationOutcomes?: GenerationOutcomes;
  reverted?: boolean;
  revertSummary?: RevertSummary;
  costCny?: number;
  costBasis?: AgentCostBasis;
  costBreakdown?: AgentCostBreakdown;
  budgetCny?: number | null;
  hasUnpriced?: boolean;
  suggestions?: string[];
  clientActions?: AgentClientAction[];
  compactionMeta?: CompactionMeta;
  errorCode?: string;
  createdAt: string;
}

export interface TaskBoardItem {
  restoredApproval?: boolean;
  id: string;
  runId?: string;
  title: string;
  agentColor?: string;
  threadId?: string;
  targetNodeId?: string;
  status: 'pending' | 'ready' | 'running' | 'completed' | 'failed' | 'cancelled';
  progress: number;
  awaitingApproval?: boolean;
  supersededUnapproved?: boolean;
  gracefulLanding?: boolean;
  estimatedCny?: number;
  modality?: NodeModality | string;
  modelSpec?: string;
  params?: Record<string, unknown>;
  dependsOn?: string[];
}

export interface FloatingAgentReplyState {
  replyId?: string;
  involved?: number;
  runId?: string;
  threadId: string;
  content: string;
  suggestions?: string[];
  clientActions?: AgentClientAction[];
  completedCount?: number;
  lastNodeId?: string;
  canRevert?: boolean;
  reverted?: boolean;
  revertSummary?: RevertSummary;
  changesetSummary?: AgentChangesetSummary;
  generationOutcomes?: GenerationOutcomes;
}

export type EventType =
  | 'canvas.patch'
  | 'canvas.remove'
  | 'canvas.renamed'
  | 'node.status'
  | 'node.output'
  | 'reception.thinking.delta'
  | 'reception.message.delta'
  | 'reception.message.reset_step'
  | 'reception.message.done'
  | 'thread.compacted'
  | 'agent.step'
  | 'agent.viewport'
  | 'agent.client_action'
  | 'agent.confirm.request'
  | 'agent.confirm.resolved'
  | 'task.plan.created'
  | 'task.item.updated'
  | 'run.started'
  | 'run.waiting_approval'
  | 'run.waiting_generation'
  | 'run.cost'
  | 'run.steer.queued'
  | 'run.steer.consumed'
  | 'run.steer.removed'
  | 'run.completed'
  | 'run.failed'
  | 'run.stopped'
  | 'run.reverted'
  | 'memory.saved'
  | 'collab.presence'
  | 'collab.spotlight'
  | 'canvas.permission.updated'
  | 'canvas.access.revoked'
  | 'canvas.character_cards.updated'
  | 'canvas.comments.updated'
  | 'canvas.settings.updated'
  | 'library.assets.updated'
  | 'library.templates.updated'
  | 'notification.created'
  | 'timeline.render_progress';

export type CanvasEventType = EventType;

export interface CanvasEventPayload {
  type: EventType;
  canvas_id: string;
  run_id?: string | null;
  thread_id?: string | null;
  node_id?: string | null;
  data: Record<string, unknown>;
  timestamp?: string;
}
