import { create } from 'zustand';
import type { RuntimeActiveRunSnapshot, RuntimeSnapshotResponse } from '@/lib/api';
import type { TimelineRenderJob } from '@/api/timeline';
import { registerAgentProviderStatusGetter } from '@/config/agentPreferences';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import {
  clearTerminatedRunIds,
  isRunTerminated,
  markRunTerminated,
  type StreamingThreadState,
  type ThreadStreamState,
  unmarkRunTerminated,
  useChatStreamStore,
} from '@/store/useChatStreamStore';
import {
  type AgentChangesetSummary,
  type AgentClientAction,
  type AgentConfirmDisplayItem,
  type AgentConfirmItem,
  type AgentConfirmKind,
  type AgentCostBreakdown,
  type AgentCostState,
  type AgentCursorState,
  type AgentStepItem,
  type CanvasMemoryItem,
  type CollaboratorPresence,
  type CompactionMeta,
  type CreativeSpecOption,
  type CreativeSpecQuestion,
  DEFAULT_CONTEXT_WINDOW,
  DEFAULT_LIMIT_TOKENS,
  DEFAULT_PRECOMPACT_TOKENS,
  type EntityLinkItem,
  type FloatingAgentReplyState,
  type MemoryScope,
  type MessageAttachmentItem,
  type NodeModality,
  type NodeStatus,
  type ProductionBibleData,
  type ReceptionMessage,
  type SelectedStyleRef,
  type TaskBoardItem,
  type ThreadContextUsage,
  type ViewportSuggestion,
} from '@/types/canvas';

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

export {
  isRunTerminated,
  markRunTerminated,
  type StreamingThreadState,
  type ThreadStreamState,
  unmarkRunTerminated,
};

export interface QueuedSteerItem {
  id: string;
  content: string;
  threadId?: string | null;
  runId?: string | null;
  styleRefs?: SelectedStyleRef[];
  styleCardIds?: string[];
  styleTitles?: string[];
}

type CachedStyleMeta = Pick<SelectedStyleRef, 'title' | 'kind' | 'space_type' | 'default_ratio'>;

const SEEDED_OFFICIAL_FORMAT_CARDS: readonly (CachedStyleMeta & { style_id: string })[] = [
  {
    style_id: 'narrative_cinema_short_film',
    title: '叙事电影正片与剧情微电影分镜体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '21:9',
  },
  {
    style_id: 'episodic_vertical_micro_drama',
    title: '竖屏连载微短剧单集叙事体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '9:16',
  },
  {
    style_id: 'anime_episode_sakuga_staging',
    title: '2D/3D番剧动画正片张弛演出体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'ai_motion_comic_series_format',
    title: 'AI动态漫剧与有声漫剧连载体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '9:16',
  },
  {
    style_id: 'animated_storybook_ip_vignette',
    title: '有声动态绘本与儿童故事IP日常短片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'worldbuilding_concept_pitch_film',
    title: '科幻与奇幻世界观概念先导片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '21:9',
  },
  {
    style_id: 'brand_manifesto_corporate_film',
    title: '企业与品牌宣言形象宣传片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'city_cultural_tourism_promo',
    title: '城市文旅与非遗人文风物宣传片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'product_launch_usp_tvc',
    title: '产品发布与核心卖点TVC商业广告体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'vertical_feed_performance_ad',
    title: '9:16竖屏信息流种草与买量转化广告体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '9:16',
  },
  {
    style_id: 'dooh_anamorphic_3d_billboard',
    title: '户外裸眼3D与商业巨幕LED破屏视觉体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'cinema_game_teaser_trailer',
    title: '电影与游戏先导悬念高燃预告片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '21:9',
  },
  {
    style_id: 'music_video_lyric_visualizer',
    title: 'MV音乐录影带与动态循环专辑视觉体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'documentary_interview_broll',
    title: '纪实人物专访与品牌人物故事片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'game_character_pv_showcase',
    title: '游戏角色PV与高辨识度动态立绘展示片体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'theatrical_movie_key_art_poster',
    title: '院线电影与剧集短剧主视觉概念角色海报体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '2:3',
  },
  {
    style_id: 'event_exhibition_master_kv',
    title: '发布会、漫展与艺术展主视觉Master KV体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'ecommerce_hero_pdp_banner',
    title: '电商高点击主图与详情页首屏KV海报体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '3:4',
  },
  {
    style_id: 'social_3_4_carousel_lookbook',
    title: '小红书与社媒3:4多图图文套图及Lookbook画册体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '3:4',
  },
  {
    style_id: 'book_album_cover_editorial',
    title: '小说漫画单行本封面与数字音乐专辑封面体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '2:3',
  },
  {
    style_id: 'packaging_industrial_cmf_mockup',
    title: '消费品包装视觉与工业设计CMF立体样机展示体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '4:5',
  },
  {
    style_id: 'scrolling_webtoon_picture_book',
    title: '竖屏条漫S型分格与横版绘本跨页版式体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '9:16',
  },
  {
    style_id: 'product_exploded_3d_keynote',
    title: '科技发布会爆炸拆解图与核心架构透视体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '16:9',
  },
  {
    style_id: 'immersive_stage_projection_loop',
    title: '舞台巨幕背景LED与展厅沉浸式环幕视觉体裁',
    kind: 'format',
    space_type: 'official',
    default_ratio: '21:9',
  },
];

const OFFICIAL_FORMAT_STYLE_IDS = new Set<string>(
  SEEDED_OFFICIAL_FORMAT_CARDS.map((c) => c.style_id),
);

const knownStyleMetaCache = new Map<string, CachedStyleMeta>(
  SEEDED_OFFICIAL_FORMAT_CARDS.map((c) => [
    c.style_id,
    {
      title: c.title,
      kind: c.kind,
      space_type: c.space_type,
      default_ratio: c.default_ratio ?? null,
    },
  ]),
);

function isGenericFallbackStyleTitle(title: string, sid: string): boolean {
  return !title || title === '已选自定义风格卡' || title === sid;
}

export function registerKnownStyleMeta(
  cards:
    | Iterable<
        Pick<SelectedStyleRef, 'style_id'> &
          Partial<Pick<SelectedStyleRef, 'title' | 'kind' | 'space_type' | 'default_ratio'>>
      >
    | null
    | undefined,
): void {
  if (!cards) return;
  for (const card of cards) {
    const sid = typeof card?.style_id === 'string' ? card.style_id.trim() : '';
    if (!sid) continue;
    const prev = knownStyleMetaCache.get(sid);
    const incomingTitle = typeof card.title === 'string' ? card.title.trim() : '';
    const title =
      !isGenericFallbackStyleTitle(incomingTitle, sid)
        ? incomingTitle
        : prev?.title ||
          incomingTitle ||
          (sid.startsWith('stl_') ? '已选自定义风格卡' : sid);
    const kind: SelectedStyleRef['kind'] =
      OFFICIAL_FORMAT_STYLE_IDS.has(sid) || card.kind === 'format'
        ? 'format'
        : card.kind === 'style'
          ? 'style'
          : (prev?.kind ?? 'style');
    const space_type: SelectedStyleRef['space_type'] =
      card.space_type === 'official' ||
      card.space_type === 'personal' ||
      card.space_type === 'team'
        ? card.space_type
        : (prev?.space_type ?? (sid.startsWith('stl_') ? 'personal' : 'official'));
    const default_ratio =
      card.default_ratio !== undefined
        ? (card.default_ratio ?? null)
        : (prev?.default_ratio ?? null);
    knownStyleMetaCache.set(sid, { title, kind, space_type, default_ratio });
  }
}

export function normalizePairedStyleIdsAndTitles(
  rawIds: unknown,
  rawTitles: unknown,
  maxItems = 3,
): { styleCardIds: string[]; styleTitles: string[] } {
  const titlesArr = Array.isArray(rawTitles) ? rawTitles : [];
  if (!Array.isArray(rawIds) || rawIds.length === 0) {
    const onlyTitles = titlesArr
      .map((t) => (typeof t === 'string' ? t.trim() : String(t ?? '').trim()))
      .filter(Boolean)
      .slice(0, maxItems);
    return { styleCardIds: [], styleTitles: onlyTitles };
  }
  const styleCardIds: string[] = [];
  const styleTitles: string[] = [];
  const seen = new Set<string>();
  for (let i = 0; i < rawIds.length && styleCardIds.length < maxItems; i += 1) {
    const sid = typeof rawIds[i] === 'string' ? rawIds[i].trim() : String(rawIds[i] ?? '').trim();
    if (!sid || seen.has(sid)) continue;
    seen.add(sid);
    const rawTitle =
      i < titlesArr.length
        ? typeof titlesArr[i] === 'string'
          ? titlesArr[i].trim()
          : String(titlesArr[i] ?? '').trim()
        : '';
    const cached = knownStyleMetaCache.get(sid);
    const resolvedTitle =
      (!isGenericFallbackStyleTitle(rawTitle, sid) ? rawTitle : cached?.title) ||
      rawTitle ||
      (sid.startsWith('stl_') ? '已选自定义风格卡' : sid);
    styleCardIds.push(sid);
    styleTitles.push(resolvedTitle);
  }
  return { styleCardIds, styleTitles };
}

export function buildFallbackStyleRefs(
  styleCardIds?: string[] | null,
  styleTitles?: string[] | null,
): SelectedStyleRef[] {
  const ids = Array.isArray(styleCardIds) ? styleCardIds : [];
  const titles = Array.isArray(styleTitles) ? styleTitles : [];
  const out: SelectedStyleRef[] = [];
  const seen = new Set<string>();
  for (let i = 0; i < ids.length && out.length < 3; i += 1) {
    const sid = typeof ids[i] === 'string' ? ids[i].trim() : String(ids[i] ?? '').trim();
    if (!sid || seen.has(sid)) continue;
    seen.add(sid);
    const rawTitle =
      i < titles.length && typeof titles[i] === 'string' ? titles[i].trim() : '';
    const cached = knownStyleMetaCache.get(sid);
    const title =
      (!isGenericFallbackStyleTitle(rawTitle, sid) ? rawTitle : cached?.title) ||
      rawTitle ||
      (sid.startsWith('stl_') ? '已选自定义风格卡' : sid);
    const kind: SelectedStyleRef['kind'] =
      cached?.kind ?? (OFFICIAL_FORMAT_STYLE_IDS.has(sid) ? 'format' : 'style');
    const space_type: SelectedStyleRef['space_type'] =
      cached?.space_type ?? (sid.startsWith('stl_') ? 'personal' : 'official');
    const default_ratio = cached?.default_ratio ?? null;
    if (!isGenericFallbackStyleTitle(rawTitle, sid) && !cached) {
      knownStyleMetaCache.set(sid, { title, kind, space_type, default_ratio });
    }
    out.push({
      style_id: sid,
      title,
      kind,
      space_type,
      default_ratio,
    });
  }
  return out;
}

function isLiveRunStatus(status: string | null | undefined): boolean {
  return Boolean(
    status &&
      status !== 'completed' &&
      status !== 'failed' &&
      status !== 'cancelled' &&
      status !== 'stopped',
  );
}

export function isOptimisticUserMessage(msg: ReceptionMessage): boolean {
  if (msg.role !== 'user') return false;
  if (msg.isOptimistic === true) return true;
  if (msg.isOptimistic === false) return false;
  return /^msg_(?:u|user|ann|sb|cmt)_\d+(?:_[a-z0-9]+)?$|^msg_\d{13,}$/i.test(msg.id);
}

function isWorkingRunStatus(status: string | null | undefined): boolean {
  return status === 'running' || status === 'planning';
}

function isAgentActivelyWorking(
  activeRunStatus: string | null | undefined,
  activeRunsByThread: Record<string, { runId: string; status: string }>,
  streamingByThread: Record<string, StreamingThreadState>,
): boolean {
  if (isWorkingRunStatus(activeRunStatus)) return true;
  for (const info of Object.values(activeRunsByThread)) {
    if (isWorkingRunStatus(info.status)) return true;
  }
  for (const stream of Object.values(streamingByThread)) {
    if (!stream.waitingGeneration && stream.runId === 'pending') return true;
  }
  return false;
}

function hasPendingInteractiveAction(actions?: AgentClientAction[]): boolean {
  return Boolean(
    actions?.some((a) => a.action === 'ask_specs' || a.action === 'compare_candidates'),
  );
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
  nodeIds: string[];
  highlight?: boolean;
  ts: number;
}

export type ComposerBanner =
  | { kind: 'delivered'; agentText: string; expiresAt?: number }
  | { kind: 'waiting_approval'; runId: string; titles: string[] }
  | { kind: 'waiting_generation'; titles: string[] }
  | { kind: 'completed'; count: number; nodeId?: string }
  | { kind: 'error'; text: string; errorCode?: string };

export type ComposerBannerState = ComposerBanner;

export interface MemorySavedBannerState {
  memory: CanvasMemoryItem;
  scope: MemoryScope;
  replacedMemory?: CanvasMemoryItem | null;
  folderId?: string | null;
  canvasId?: string | null;
}

export interface LastSubmittedPromptInfo {
  text: string;
  selectedNodeIds?: string[];
  focusedNodeIds?: string[];
  pointAnchor?: { x: number; y: number } | null;
  characterIds?: string[];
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

/* ==========================================================================
   Null-safe payload parsers (shared by hydrateFromSnapshot & useCanvasStream)
   ========================================================================== */

export function parseChangesetSummary(raw: unknown): AgentChangesetSummary | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const r = raw as Record<string, unknown>;
  const created = Number(r.created ?? 0) || 0;
  const updated = Number(r.updated ?? 0) || 0;
  const deleted = Number(r.deleted ?? 0) || 0;
  const connected = Number(r.connected ?? 0) || 0;
  const grouped = Number(r.grouped ?? 0) || 0;
  const layout = Number(r.layout ?? 0) || 0;
  const generated = Number(r.generated ?? 0) || 0;
  const computedTotal = created + updated + deleted + connected + grouped + layout + generated;
  const total = typeof r.total === 'number' ? r.total : computedTotal;
  return {
    created,
    updated,
    deleted,
    connected,
    grouped,
    layout,
    generated,
    total,
  };
}

export function parseAgentStep(raw: unknown, fallbackStep = 1): AgentStepItem | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const rawNodeIds = Array.isArray(r.node_ids)
    ? r.node_ids
    : Array.isArray(r.nodeIds)
      ? r.nodeIds
      : [];
  const rawStatus = r.status;
  const status: AgentStepItem['status'] =
    rawStatus === 'running' || rawStatus === 'done' || rawStatus === 'error'
      ? rawStatus
      : 'done';
  const rawTool = typeof r.tool === 'string' && r.tool.trim() ? r.tool.trim() : undefined;
  return {
    step: typeof r.step === 'number' ? r.step : fallbackStep,
    ...(rawTool ? { tool: rawTool } : {}),
    summary: String(r.summary ?? r.tool ?? '执行操作'),
    nodeIds: rawNodeIds.map(String),
    status,
  };
}

function normalizeConfirmKind(raw: unknown): AgentConfirmKind {
  if (
    raw === 'delete_assets' ||
    raw === 'delete_character_cards' ||
    raw === 'delete_templates' ||
    raw === 'delete_nodes' ||
    raw === 'mcp_tool_call'
  ) {
    return raw;
  }
  return 'delete_nodes';
}

function normalizeConfirmScope(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined;
  const trimmed = raw.trim();
  if (!trimmed) return undefined;
  const lower = trimmed.toLowerCase();
  if (lower === 'folder' || lower === 'project') return 'project';
  if (lower === 'canvas') return 'canvas';
  return trimmed;
}

function parseConfirmDisplayItems(raw: unknown): AgentConfirmDisplayItem[] | undefined {
  if (!Array.isArray(raw) || raw.length === 0) return undefined;
  const items: AgentConfirmDisplayItem[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== 'object') continue;
    const it = entry as Record<string, unknown>;
    const id = typeof it.id === 'string' ? it.id : it.id != null ? String(it.id) : '';
    const rawTitle = it.title ?? it.name ?? '';
    const title = typeof rawTitle === 'string' ? rawTitle.trim() : String(rawTitle ?? '').trim();
    if (!id && !title) continue;
    const subtitle =
      typeof it.subtitle === 'string' && it.subtitle.trim() ? it.subtitle.trim() : undefined;
    const rawMediaType = it.mediaType ?? it.media_type;
    const mediaType =
      typeof rawMediaType === 'string' && rawMediaType.trim() ? rawMediaType.trim() : undefined;
    const rawThumb = it.thumbnailUrl ?? it.thumbnail_url;
    const thumbnailUrl =
      typeof rawThumb === 'string' && rawThumb.trim()
        ? rawThumb.trim()
        : rawThumb === null
          ? null
          : undefined;
    const folder =
      typeof it.folder === 'string' && it.folder.trim()
        ? it.folder.trim()
        : it.folder === null
          ? null
          : undefined;
    const rawSpaceType = it.spaceType ?? it.space_type;
    const spaceType =
      typeof rawSpaceType === 'string' && rawSpaceType.trim() ? rawSpaceType.trim() : undefined;
    const scope = normalizeConfirmScope(it.scope);
    items.push({
      id,
      title: title || id,
      ...(subtitle !== undefined ? { subtitle } : {}),
      ...(mediaType !== undefined ? { mediaType } : {}),
      ...(thumbnailUrl !== undefined ? { thumbnailUrl } : {}),
      ...(folder !== undefined ? { folder } : {}),
      ...(spaceType !== undefined ? { spaceType } : {}),
      ...(scope !== undefined ? { scope } : {}),
    });
  }
  return items.length > 0 ? items : undefined;
}

export function parseConfirmItem(
  raw: unknown,
  defaultRunId = '',
  defaultThreadId: string | null = null,
): AgentConfirmItem | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const requestId = String(r.request_id ?? r.requestId ?? '');
  if (!requestId) return null;
  const kind = normalizeConfirmKind(r.kind ?? r.action);
  const rawReqUser = r.requester_user_id ?? r.requesterUserId;
  const requesterUserId =
    typeof rawReqUser === 'string' && rawReqUser.trim() ? rawReqUser.trim() : null;
  const rawNodeIds = Array.isArray(r.node_ids)
    ? r.node_ids
    : Array.isArray(r.nodeIds)
      ? r.nodeIds
      : [];
  const rawAssetIds = Array.isArray(r.asset_ids)
    ? r.asset_ids
    : Array.isArray(r.assetIds)
      ? r.assetIds
      : undefined;
  const rawCardIds = Array.isArray(r.card_ids)
    ? r.card_ids
    : Array.isArray(r.cardIds)
      ? r.cardIds
      : undefined;
  const rawTemplateIds = Array.isArray(r.template_ids)
    ? r.template_ids
    : Array.isArray(r.templateIds)
      ? r.templateIds
      : undefined;
  const items = parseConfirmDisplayItems(r.items);
  const rawTitles = Array.isArray(r.titles) ? r.titles : [];
  const titles =
    rawTitles.length > 0
      ? rawTitles.map(String)
      : (items ?? []).map((it) => it.title).filter(Boolean);
  const st = r.status;
  const status: AgentConfirmItem['status'] =
    st === 'approved' ||
    st === 'rejected' ||
    st === 'cancelled' ||
    st === 'executing' ||
    st === 'pending'
      ? st
      : 'pending';
  const rawTid = r.thread_id ?? r.threadId ?? defaultThreadId;
  const threadId = typeof rawTid === 'string' && rawTid ? rawTid : null;
  const scope = normalizeConfirmScope(r.scope);
  const rawDeleteScope = r.delete_scope ?? r.deleteScope;
  const deleteScope =
    typeof rawDeleteScope === 'string' && rawDeleteScope.trim()
      ? rawDeleteScope.trim()
      : undefined;
  const rawConnId = r.connector_id ?? r.connectorId;
  const connectorId =
    typeof rawConnId === 'string' && rawConnId.trim() ? rawConnId.trim() : undefined;
  const rawConnSlug = r.connector_slug ?? r.connectorSlug;
  const connectorSlug =
    typeof rawConnSlug === 'string' && rawConnSlug.trim() ? rawConnSlug.trim() : undefined;
  const rawConnName = r.connector_name ?? r.connectorName;
  const connectorName =
    typeof rawConnName === 'string' && rawConnName.trim() ? rawConnName.trim() : undefined;
  const rawToolName = r.tool_name ?? r.toolName;
  const toolName =
    typeof rawToolName === 'string' && rawToolName.trim() ? rawToolName.trim() : undefined;
  const rawArgsPrev = r.arguments_preview ?? r.argumentsPreview;
  const argumentsPreview =
    typeof rawArgsPrev === 'string' && rawArgsPrev.trim()
      ? rawArgsPrev.trim()
      : r.arguments && typeof r.arguments === 'object'
        ? JSON.stringify(r.arguments, null, 2).slice(0, 1200)
        : undefined;
  const rawLastErr = r.last_error ?? r.lastError;
  const lastError =
    typeof rawLastErr === 'string' && rawLastErr.trim() ? rawLastErr.trim() : undefined;
  const rawResPrev = r.result_preview ?? r.resultPreview;
  const resultPreview =
    typeof rawResPrev === 'string' && rawResPrev.trim() ? rawResPrev.trim() : undefined;
  const rawMediaUrls = Array.isArray(r.media_urls)
    ? r.media_urls
    : Array.isArray(r.mediaUrls)
      ? r.mediaUrls
      : undefined;
  const mediaUrls = rawMediaUrls
    ? rawMediaUrls.map((u) => String(u ?? '').trim()).filter(Boolean)
    : undefined;

  const targetNoun =
    kind === 'mcp_tool_call'
      ? '外部连接器调用'
      : kind === 'delete_assets'
        ? deleteScope === 'history'
          ? '生成历史'
          : '素材'
        : kind === 'delete_character_cards'
          ? '角色卡'
          : kind === 'delete_templates'
            ? '工作流模板'
            : '节点';
  const fallbackMsg =
    kind === 'mcp_tool_call'
      ? `确认执行外部连接器调用${titles[0] ? `「${titles[0]}」` : ''}？`
      : titles.length > 0
        ? `确认删除以下${targetNoun}：${titles.slice(0, 6).join('、')}${titles.length > 6 ? ` 等 ${titles.length} 项` : ''}？`
        : `确认删除所选${targetNoun}？`;

  return {
    runId: String(r.run_id ?? r.runId ?? defaultRunId),
    threadId,
    requestId,
    kind,
    ...(requesterUserId !== null ? { requesterUserId } : {}),
    nodeIds: rawNodeIds.map(String),
    ...(rawAssetIds ? { assetIds: rawAssetIds.map(String) } : {}),
    ...(rawCardIds ? { cardIds: rawCardIds.map(String) } : {}),
    ...(rawTemplateIds ? { templateIds: rawTemplateIds.map(String) } : {}),
    ...(scope ? { scope } : {}),
    ...(deleteScope ? { deleteScope } : {}),
    ...(connectorId ? { connectorId } : {}),
    ...(connectorSlug ? { connectorSlug } : {}),
    ...(connectorName ? { connectorName } : {}),
    ...(toolName ? { toolName } : {}),
    ...(argumentsPreview ? { argumentsPreview } : {}),
    ...(lastError ? { lastError } : {}),
    ...(resultPreview ? { resultPreview } : {}),
    ...(mediaUrls && mediaUrls.length > 0 ? { mediaUrls } : {}),
    titles,
    ...(items ? { items } : {}),
    message: typeof r.message === 'string' && r.message.trim() ? r.message : fallbackMsg,
    status,
  };
}

export function parseCostBreakdown(raw: unknown): AgentCostBreakdown {
  if (!raw || typeof raw !== 'object') {
    return { llm: 0, generation: 0, tools: 0 };
  }
  const r = raw as Record<string, unknown>;
  return {
    llm: Number(r.llm ?? 0) || 0,
    generation: Number(r.generation ?? 0) || 0,
    tools: Number(r.tools ?? 0) || 0,
  };
}

export function parseCostState(raw: unknown): AgentCostState | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const spent = Number(r.spent_cny ?? r.spentCny ?? 0) || 0;
  const budgetRaw = r.budget_cny ?? r.budgetCny;
  const budget = typeof budgetRaw === 'number' ? budgetRaw : null;
  return {
    spentCny: spent,
    budgetCny: budget,
    breakdown: parseCostBreakdown(r.breakdown),
    hasUnpriced: Boolean(r.has_unpriced ?? r.hasUnpriced),
  };
}

function parseCreativeSpecQuestions(raw: unknown): CreativeSpecQuestion[] | undefined {
  if (!Array.isArray(raw) || raw.length === 0) return undefined;
  const parsed: CreativeSpecQuestion[] = [];
  raw.forEach((item, idx) => {
    if (!item || typeof item !== 'object') return;
    const q = item as Record<string, unknown>;
    const rawOpts = Array.isArray(q.options) ? q.options : [];
    const options: CreativeSpecOption[] = [];
    for (const opt of rawOpts) {
      if (typeof opt === 'string' && opt.trim()) {
        options.push({ label: opt.trim() });
      } else if (opt && typeof opt === 'object') {
        const o = opt as Record<string, unknown>;
        const label = typeof o.label === 'string' ? o.label.trim() : '';
        if (label) {
          options.push({
            label,
            description:
              typeof o.description === 'string' && o.description.trim()
                ? o.description.trim()
                : undefined,
          });
        }
      }
    }
    if (options.length === 0) return;
    const multiSelect =
      typeof q.multiSelect === 'boolean'
        ? q.multiSelect
        : typeof q.multi_select === 'boolean'
          ? q.multi_select
          : undefined;
    parsed.push({
      id: String(q.id ?? `spec_q_${idx + 1}`),
      header: String(q.header ?? q.title ?? `规格 ${idx + 1}`),
      question:
        typeof q.question === 'string' && q.question.trim() ? q.question.trim() : undefined,
      multi_select: typeof q.multi_select === 'boolean' ? q.multi_select : multiSelect,
      multiSelect,
      options,
    });
  });
  return parsed.length > 0 ? parsed : undefined;
}

export function parseClientAction(raw: unknown): AgentClientAction | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const action = r.action;
  if (
    action !== 'download_zip' &&
    action !== 'open_preview' &&
    action !== 'open_settings' &&
    action !== 'ask_specs' &&
    action !== 'present_deliverables' &&
    action !== 'compare_candidates'
  ) {
    return null;
  }
  const rawNodeIds = Array.isArray(r.node_ids)
    ? r.node_ids
    : Array.isArray(r.nodeIds)
      ? r.nodeIds
      : undefined;
  const questions = parseCreativeSpecQuestions(r.questions);
  if (action === 'ask_specs' && (!questions || questions.length === 0)) {
    return null;
  }
  const rawOptions = Array.isArray(r.options)
    ? r.options.map((item) => (typeof item === 'string' ? item.trim() : String(item ?? '').trim()))
    : undefined;
  const options = rawOptions && rawOptions.some(Boolean) ? rawOptions : undefined;
  const fallbackLabel =
    action === 'download_zip'
      ? '打包下载素材'
      : action === 'open_settings'
        ? '打开个人设置'
        : action === 'ask_specs'
          ? '确认创作规格'
          : action === 'present_deliverables'
            ? '本轮成片交付'
            : action === 'compare_candidates'
              ? '方案比稿选片'
              : '查看节点预览';
  return {
    action,
    nodeIds: rawNodeIds ? rawNodeIds.map(String) : undefined,
    label: typeof r.label === 'string' && r.label.trim() ? r.label.trim() : fallbackLabel,
    ...(questions ? { questions } : {}),
    ...(options ? { options } : {}),
  };
}

export function isSingletonClientAction(action: AgentClientAction['action']): boolean {
  return action === 'ask_specs';
}

export function clientActionDedupeKey(
  act: Pick<AgentClientAction, 'action' | 'label' | 'nodeIds'>,
): string {
  if (isSingletonClientAction(act.action)) {
    return act.action;
  }
  const cleanLabel = (act.label || '').trim();
  if (act.action === 'compare_candidates' || act.action === 'present_deliverables') {
    return `${act.action}::${cleanLabel}::${(act.nodeIds || []).join(',')}`;
  }
  return `${act.action}::${cleanLabel}`;
}

function isNodeIdSubset(sub: string[] | undefined, sup: string[] | undefined): boolean {
  const a = (sub ?? []).filter(Boolean);
  const b = (sup ?? []).filter(Boolean);
  if (a.length === 0 || b.length === 0 || a.length > b.length) return false;
  const supSet = new Set(b);
  return a.every((id) => supSet.has(id));
}

export function upsertClientActionList(
  existing: AgentClientAction[],
  incoming: AgentClientAction,
): AgentClientAction[] {
  const incomingKey = clientActionDedupeKey(incoming);
  let dupIdx = existing.findIndex((c) => clientActionDedupeKey(c) === incomingKey);
  if (
    dupIdx < 0 &&
    (incoming.action === 'compare_candidates' || incoming.action === 'present_deliverables')
  ) {
    const incomingLabel = (incoming.label || '').trim();
    dupIdx = existing.findIndex(
      (c) =>
        c.action === incoming.action &&
        (c.label || '').trim() === incomingLabel &&
        isNodeIdSubset(c.nodeIds, incoming.nodeIds),
    );
  }
  if (dupIdx >= 0) {
    return existing.map((c, i) => (i === dupIdx ? incoming : c));
  }
  return [...existing, incoming];
}

export function dedupeClientActions(actions: AgentClientAction[]): AgentClientAction[] {
  let result: AgentClientAction[] = [];
  for (const act of actions) {
    result = upsertClientActionList(result, act);
  }
  return result;
}

export function parseEntityLinks(raw: unknown): EntityLinkItem[] | undefined {
  if (!Array.isArray(raw) || raw.length === 0) return undefined;
  const items: EntityLinkItem[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== 'object') continue;
    const r = entry as Record<string, unknown>;
    const title = typeof r.title === 'string' ? r.title.trim() : '';
    const node_id =
      typeof r.node_id === 'string' && r.node_id
        ? r.node_id
        : typeof r.nodeId === 'string' && r.nodeId
          ? r.nodeId
          : '';
    if (!title || !node_id) continue;
    const occ = typeof r.occ === 'number' ? r.occ : undefined;
    items.push({
      title,
      node_id,
      ...(occ !== undefined ? { occ } : {}),
    } as EntityLinkItem);
  }
  return items.length > 0 ? items : undefined;
}

function parseMessageAttachments(raw: unknown): MessageAttachmentItem[] | undefined {
  if (!Array.isArray(raw) || raw.length === 0) return undefined;
  const items: MessageAttachmentItem[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== 'object') continue;
    const r = entry as Record<string, unknown>;
    const id = typeof r.id === 'string' && r.id ? r.id : undefined;
    const name = typeof r.name === 'string' && r.name.trim() ? r.name.trim() : undefined;
    const url = typeof r.url === 'string' && r.url ? r.url : undefined;
    const thumbnail_url =
      typeof r.thumbnail_url === 'string' && r.thumbnail_url ? r.thumbnail_url : undefined;
    const mime_type = typeof r.mime_type === 'string' && r.mime_type ? r.mime_type : undefined;
    const rawMediaType = typeof r.media_type === 'string' ? r.media_type.trim().toLowerCase() : '';
    const media_type: MessageAttachmentItem['media_type'] =
      rawMediaType === 'image' ||
      rawMediaType === 'video' ||
      rawMediaType === 'audio' ||
      rawMediaType === 'text'
        ? rawMediaType
        : undefined;
    const node_id = typeof r.node_id === 'string' && r.node_id ? r.node_id : undefined;
    if (id || name || url || thumbnail_url || node_id) {
      items.push({ id, name, url, thumbnail_url, mime_type, media_type, node_id });
    }
  }
  return items.length > 0 ? items : undefined;
}

export function parseThreadContextUsage(
  raw: unknown,
  prev?: ThreadContextUsage,
  fallbackMeta?: Record<string, unknown>,
): ThreadContextUsage {
  const r = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const tokens =
    typeof r.tokens === 'number'
      ? r.tokens
      : typeof r.context_tokens === 'number'
        ? r.context_tokens
        : (prev?.tokens ?? 0);
  const limitTokens =
    Number(r.limit_tokens ?? prev?.limit_tokens ?? DEFAULT_LIMIT_TOKENS) || DEFAULT_LIMIT_TOKENS;
  const precompactTokens =
    Number(r.precompact_tokens ?? prev?.precompact_tokens ?? DEFAULT_PRECOMPACT_TOKENS) ||
    DEFAULT_PRECOMPACT_TOKENS;
  const contextWindow =
    Number(r.context_window ?? prev?.context_window ?? DEFAULT_CONTEXT_WINDOW) ||
    DEFAULT_CONTEXT_WINDOW;
  const cacheHitRate =
    typeof r.cache_hit_rate === 'number'
      ? r.cache_hit_rate
      : r.cache_hit_rate === null
        ? null
        : typeof fallbackMeta?.cache_hit_rate === 'number'
          ? fallbackMeta.cache_hit_rate
          : (prev?.cache_hit_rate ?? null);
  const compactedCount =
    typeof r.compacted_count === 'number'
      ? r.compacted_count
      : typeof fallbackMeta?.compacted_count === 'number'
        ? fallbackMeta.compacted_count
        : (prev?.compacted_count ?? 0);
  const systemTokens =
    typeof r.system_tokens === 'number' ? r.system_tokens : prev?.system_tokens;
  const toolsTokens =
    typeof r.tools_tokens === 'number' ? r.tools_tokens : prev?.tools_tokens;
  const messageTokens =
    typeof r.message_tokens === 'number' ? r.message_tokens : prev?.message_tokens;
  const summaryPreview =
    typeof r.summary_preview === 'string' && r.summary_preview.trim()
      ? r.summary_preview.trim()
      : prev?.summary_preview;

  return {
    tokens,
    limit_tokens: limitTokens,
    precompact_tokens: precompactTokens,
    cache_hit_rate: cacheHitRate,
    compacted_count: compactedCount,
    context_window: contextWindow,
    ...(systemTokens !== undefined ? { system_tokens: systemTokens } : {}),
    ...(toolsTokens !== undefined ? { tools_tokens: toolsTokens } : {}),
    ...(messageTokens !== undefined ? { message_tokens: messageTokens } : {}),
    ...(summaryPreview ? { summary_preview: summaryPreview } : {}),
  };
}

export type RawServerThreadMessage = RuntimeSnapshotResponse['messages_by_thread'][string][number];

export function parseServerThreadMessage(
  m: RawServerThreadMessage,
  opts?: {
    hasLiveRunForThread?: boolean;
    revertedRunIds?: Set<string>;
  },
): ReceptionMessage {
  const meta = (m.metadata_json && typeof m.metadata_json === 'object'
    ? m.metadata_json
    : {}) as Record<string, unknown>;
  const rawSelIds = Array.isArray(meta.selected_node_ids)
    ? (meta.selected_node_ids as string[]).map(String).filter(Boolean)
    : undefined;
  const rawFocusedIds = Array.isArray(meta.focused_node_ids)
    ? (meta.focused_node_ids as string[]).map(String).filter(Boolean)
    : undefined;
  const parsedAttachments = parseMessageAttachments(
    Array.isArray(m.attachments) && m.attachments.length > 0
      ? m.attachments
      : meta.attachments,
  );
  const attachmentNodeIds = (parsedAttachments ?? [])
    .map((a) => a.node_id)
    .filter((x): x is string => Boolean(x));
  const mergedSelIds =
    rawSelIds && rawSelIds.length > 0
      ? attachmentNodeIds.length > 0
        ? Array.from(new Set([...rawSelIds, ...attachmentNodeIds]))
        : rawSelIds
      : attachmentNodeIds.length > 0
        ? Array.from(new Set(attachmentNodeIds))
        : undefined;
  const rawAnnotationItems = Array.isArray(meta.annotations)
    ? meta.annotations.filter(
        (a): a is Record<string, unknown> => Boolean(a && typeof a === 'object'),
      )
    : undefined;
  const rawAnns = rawAnnotationItems ? rawAnnotationItems.length : 0;
  const rawPointAnchor =
    meta.point_anchor && typeof meta.point_anchor === 'object'
      ? (meta.point_anchor as Record<string, unknown>)
      : null;
  const pointAnchor =
    rawPointAnchor &&
    typeof rawPointAnchor.x === 'number' &&
    Number.isFinite(rawPointAnchor.x) &&
    typeof rawPointAnchor.y === 'number' &&
    Number.isFinite(rawPointAnchor.y)
      ? { x: rawPointAnchor.x, y: rawPointAnchor.y }
      : undefined;
  const characterIds = Array.isArray(meta.character_ids)
    ? meta.character_ids.map(String).filter(Boolean)
    : undefined;
  const { styleCardIds: pairedStyleIds, styleTitles: pairedStyleTitles } =
    normalizePairedStyleIdsAndTitles(meta.style_card_ids, meta.style_titles, 3);
  const styleCardIds = pairedStyleIds.length > 0 ? pairedStyleIds : undefined;
  const styleTitles = pairedStyleTitles.length > 0 ? pairedStyleTitles : undefined;
  const commentIds = Array.isArray(meta.comment_ids)
    ? meta.comment_ids.map(String).filter(Boolean)
    : undefined;
  const entityLinks = parseEntityLinks(meta.entity_links);
  const errorCode =
    typeof meta.error_code === 'string' && meta.error_code ? meta.error_code : undefined;
  const isNonFatalStopCode =
    errorCode === 'step_limit_reached' || errorCode === 'loop_breaker';
  const isErr =
    typeof meta.is_error === 'boolean'
      ? meta.is_error
      : Boolean(meta.error || (errorCode && !isNonFatalStopCode));
  let thinkingSeconds: number | null | undefined;
  if (
    m.sender_role !== 'user' &&
    m.sender_role !== 'system_stopped' &&
    m.sender_role !== 'system_compacted' &&
    !isErr
  ) {
    if ('thinking_seconds' in meta) {
      thinkingSeconds =
        meta.thinking_seconds === null
          ? null
          : typeof meta.thinking_seconds === 'number'
            ? meta.thinking_seconds
            : 1;
    } else {
      thinkingSeconds = 1;
    }
  }
  const compactionMeta: CompactionMeta | undefined =
    m.sender_role === 'system_compacted'
      ? {
          beforeTokens:
            typeof meta.before_tokens === 'number'
              ? meta.before_tokens
              : typeof meta.beforeTokens === 'number'
                ? meta.beforeTokens
                : undefined,
          afterTokens:
            typeof meta.after_tokens === 'number'
              ? meta.after_tokens
              : typeof meta.afterTokens === 'number'
                ? meta.afterTokens
                : undefined,
          compactedCount:
            typeof meta.compacted_count === 'number'
              ? meta.compacted_count
              : typeof meta.compactedCount === 'number'
                ? meta.compactedCount
                : undefined,
          summary:
            typeof meta.summary === 'string' && meta.summary.trim()
              ? meta.summary.trim()
              : typeof meta.summary_preview === 'string' && meta.summary_preview.trim()
                ? meta.summary_preview.trim()
                : undefined,
        }
      : undefined;
  const reasoning =
    typeof meta.reasoning === 'string' && meta.reasoning ? meta.reasoning : undefined;
  const rawSources = Array.isArray(meta.search_sources)
    ? (meta.search_sources as ReceptionMessage['searchSources'])
    : undefined;
  const rawSteps = Array.isArray(meta.steps)
    ? meta.steps
        .map((s, idx) => parseAgentStep(s, idx + 1))
        .filter((x): x is AgentStepItem => Boolean(x))
    : undefined;
  const changesetSummary = parseChangesetSummary(meta.changeset_summary);
  const rawSuggestions = Array.isArray(meta.suggestions)
    ? meta.suggestions.filter((x): x is string => typeof x === 'string' && x.trim().length > 0)
    : undefined;
  const rawActions = Array.isArray(meta.client_actions)
    ? dedupeClientActions(
        meta.client_actions
          .map((a) => parseClientAction(a))
          .filter((x): x is AgentClientAction => Boolean(x)),
      )
    : undefined;
  const costBreakdown =
    meta.cost_breakdown && typeof meta.cost_breakdown === 'object'
      ? parseCostBreakdown(meta.cost_breakdown)
      : undefined;
  const msgRunId = typeof meta.run_id === 'string' && meta.run_id ? meta.run_id : undefined;
  const isReverted =
    Boolean(meta.reverted) || Boolean(msgRunId && opts?.revertedRunIds?.has(msgRunId));
  const isStreaming = Boolean(opts?.hasLiveRunForThread) && Boolean(meta.streaming);

  return {
    id: m.id,
    role:
      m.sender_role === 'user'
        ? 'user'
        : m.sender_role === 'system_stopped'
          ? 'system_stopped'
          : m.sender_role === 'system_compacted'
            ? 'system_compacted'
            : 'assistant',
    content: m.content,
    isOptimistic: false,
    ...(isStreaming ? { streaming: true } : meta.streaming ? { streaming: false } : {}),
    isError: isErr || undefined,
    selectedNodeIds: mergedSelIds,
    ...(rawFocusedIds && rawFocusedIds.length > 0 ? { focusedNodeIds: rawFocusedIds } : {}),
    attachments: parsedAttachments,
    pointAnchor,
    rawAnnotations:
      rawAnnotationItems && rawAnnotationItems.length > 0 ? rawAnnotationItems : undefined,
    characterIds: characterIds && characterIds.length > 0 ? characterIds : undefined,
    styleCardIds: styleCardIds && styleCardIds.length > 0 ? styleCardIds : undefined,
    styleTitles: styleTitles && styleTitles.length > 0 ? styleTitles : undefined,
    commentIds: commentIds && commentIds.length > 0 ? commentIds : undefined,
    entityLinks,
    annotationCount: rawAnns > 0 ? rawAnns : undefined,
    thinkingSeconds,
    reasoning,
    searchSources: rawSources && rawSources.length > 0 ? rawSources : undefined,
    runId: msgRunId,
    steps: rawSteps && rawSteps.length > 0 ? rawSteps : undefined,
    changesetSummary,
    reverted: isReverted || undefined,
    costCny: typeof meta.cost_cny === 'number' ? meta.cost_cny : undefined,
    costBreakdown,
    budgetCny:
      typeof meta.budget_cny === 'number'
        ? meta.budget_cny
        : meta.budget_cny === null
          ? null
          : undefined,
    hasUnpriced: Boolean(meta.has_unpriced) || undefined,
    suggestions: rawSuggestions && rawSuggestions.length > 0 ? rawSuggestions : undefined,
    clientActions: rawActions && rawActions.length > 0 ? rawActions : undefined,
    ...(compactionMeta ? { compactionMeta } : {}),
    errorCode,
    createdAt: m.created_at,
  };
}

interface RuntimeStoreState {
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
  lastSubmittedPrompt: LastSubmittedPromptInfo | null;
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
  assetDrawerOpen: boolean;
  libraryTab: LibraryTab;
  settingsModalOpen: boolean;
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
  /** Timeline Studio render / bundle jobs keyed by job_id (SSE `timeline.render_progress` + polling) */
  timelineRenderJobs: Record<string, TimelineRenderJob>;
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
  spotlightInvite: CollaboratorPresence | null;

  // Shared draft & explicit node refs across Bottom Command Bar and Right Agent Panel (isolated per thread)
  activeComposerThreadId: string;
  composerDraftByThread: Record<string, ComposerThreadDraftEntry>;
  composerDraft: string;
  composerRefNodeIds: string[];
  composerMentionLinkedNodeIds: string[];
  composerStyleRefs: SelectedStyleRef[];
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
  setLastSubmittedPrompt: (prompt: LastSubmittedPromptInfo | null) => void;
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
  markRunMessagesReverted: (runId: string) => void;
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
  openFullscreenNode: (nodeId: string | null, startEdit?: boolean) => void;
  setAssetDrawerOpen: (open: boolean | ((prev: boolean) => boolean)) => void;
  openLibraryDrawer: (open: boolean, tab?: LibraryTab) => void;
  openSettingsModal: (
    open: boolean,
    section?: SettingsSection,
    memoryScope?: MemoryScope | null,
  ) => void;
  setShareModalOpen: (open: boolean) => void;
  setShortcutsModalOpen: (open: boolean | ((prev: boolean) => boolean)) => void;
  setSearchModalOpen: (open: boolean | ((prev: boolean) => boolean)) => void;

  openImageStudio: (nodeId: string | null, tool?: ImageStudioTool) => void;
  openVideoStudio: (nodeId: string | null, tool?: VideoStudioTool) => void;
  openAudioStudio: (nodeId: string | null, tool?: AudioStudioTool) => void;
  openCommentsModal: (open: boolean, targetNodeId?: string | null) => void;
  openStoryboardPlayer: (
    arg?: string[] | { nodeIds?: string[] | null; timelineNodeId?: string | null } | null,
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

const PANEL_WIDTHS_KEY = 'lumen_panel_widths_v1';

export const SIDEBAR_MIN_WIDTH = 200;
export const SIDEBAR_MAX_WIDTH = 360;
export const SIDEBAR_COLLAPSE_AT = 176;

export const RECEPTION_MIN_WIDTH = 310;
export const RECEPTION_MAX_WIDTH = 620;
export const RECEPTION_COLLAPSE_AT = 284;

export function getDefaultSidebarWidth(): number {
  if (typeof window === 'undefined') return 220;
  return Math.round(Math.min(248, Math.max(208, window.innerWidth * 0.13)));
}

export function getDefaultReceptionWidth(): number {
  if (typeof window === 'undefined') return 380;
  return Math.round(Math.min(420, Math.max(340, window.innerWidth * 0.214)));
}

export function clampPanelWidthsToViewport(
  sidebarWidth: number,
  receptionWidth: number,
  viewportWidth?: number,
): { sidebarWidth: number; receptionWidth: number } {
  let sw = Math.min(SIDEBAR_MAX_WIDTH, Math.max(SIDEBAR_MIN_WIDTH, Math.round(sidebarWidth)));
  let rw = Math.min(RECEPTION_MAX_WIDTH, Math.max(RECEPTION_MIN_WIDTH, Math.round(receptionWidth)));
  const vw =
    viewportWidth ?? (typeof window !== 'undefined' ? window.innerWidth : 1440);
  const maxCombined = Math.max(SIDEBAR_MIN_WIDTH + RECEPTION_MIN_WIDTH, vw - 440);
  if (sw + rw > maxCombined) {
    const excess = sw + rw - maxCombined;
    const reduceRw = Math.min(excess, rw - RECEPTION_MIN_WIDTH);
    rw -= reduceRw;
    const rem = excess - reduceRw;
    if (rem > 0) {
      sw = Math.max(SIDEBAR_MIN_WIDTH, sw - rem);
    }
  }
  return { sidebarWidth: sw, receptionWidth: rw };
}

function readInitialPanelWidths(): { sidebarWidth: number; receptionWidth: number } {
  const fallback = clampPanelWidthsToViewport(
    getDefaultSidebarWidth(),
    getDefaultReceptionWidth(),
  );
  if (typeof window === 'undefined') return fallback;
  try {
    const raw = window.localStorage.getItem(PANEL_WIDTHS_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw) as { sidebarWidth?: number; receptionWidth?: number };
    return clampPanelWidthsToViewport(
      typeof parsed.sidebarWidth === 'number' ? parsed.sidebarWidth : fallback.sidebarWidth,
      typeof parsed.receptionWidth === 'number' ? parsed.receptionWidth : fallback.receptionWidth,
    );
  } catch {
    return fallback;
  }
}

interface PendingLaunchCancelEntry {
  wildcard: boolean;
  launchIds: Set<string>;
}

interface RuntimeStoreSingletonBag {
  panelWidthPersistTimer: number | null;
  pendingPanelWidths: { sidebarWidth: number; receptionWidth: number } | null;
  lastCanvasInteractionAt: number;
  latestStreamId: string | null;
  cursorFadeTimer: number | null;
  toastClearTimer: number | null;
  composerBannerTimer: number | null;
  memoryBannerTimer: number | null;
  highlightClearTimer: number | null;
  collabExpiryTimer: number | null;
  lastCollaboratorCurrentUserId: string | null;
  flashTimers: Set<number>;
  pendingLaunchCancellations: Map<string, PendingLaunchCancelEntry>;
}

const runtimeBag = getOrCreateDevSingleton<RuntimeStoreSingletonBag>(
  'useRuntimeStore:runtimeBag',
  () => ({
    panelWidthPersistTimer: null,
    pendingPanelWidths: null,
    lastCanvasInteractionAt: 0,
    latestStreamId: null,
    cursorFadeTimer: null,
    toastClearTimer: null,
    composerBannerTimer: null,
    memoryBannerTimer: null,
    highlightClearTimer: null,
    collabExpiryTimer: null,
    lastCollaboratorCurrentUserId: null,
    flashTimers: new Set<number>(),
    pendingLaunchCancellations: new Map<string, PendingLaunchCancelEntry>(),
  }),
);

function writePanelWidthsNow(sidebarWidth: number, receptionWidth: number): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(
      PANEL_WIDTHS_KEY,
      JSON.stringify({ sidebarWidth, receptionWidth }),
    );
  } catch {
    // ignore storage quota errors
  }
}

function persistPanelWidths(sidebarWidth: number, receptionWidth: number): void {
  if (typeof window === 'undefined') return;
  runtimeBag.pendingPanelWidths = { sidebarWidth, receptionWidth };
  if (runtimeBag.panelWidthPersistTimer !== null) {
    window.clearTimeout(runtimeBag.panelWidthPersistTimer);
  }
  runtimeBag.panelWidthPersistTimer = window.setTimeout(() => {
    runtimeBag.panelWidthPersistTimer = null;
    if (runtimeBag.pendingPanelWidths) {
      const { sidebarWidth: sw, receptionWidth: rw } = runtimeBag.pendingPanelWidths;
      runtimeBag.pendingPanelWidths = null;
      writePanelWidthsNow(sw, rw);
    }
  }, 200);
}

export function flushPersistPanelWidths(): void {
  if (runtimeBag.panelWidthPersistTimer !== null && typeof window !== 'undefined') {
    window.clearTimeout(runtimeBag.panelWidthPersistTimer);
    runtimeBag.panelWidthPersistTimer = null;
  }
  if (runtimeBag.pendingPanelWidths) {
    const { sidebarWidth, receptionWidth } = runtimeBag.pendingPanelWidths;
    runtimeBag.pendingPanelWidths = null;
    writePanelWidthsNow(sidebarWidth, receptionWidth);
  }
}

const initialPanelWidths = readInitialPanelWidths();

export function markCanvasInteraction(): void {
  runtimeBag.lastCanvasInteractionAt = Date.now();
}

export function getLastCanvasInteractionAt(): number {
  return runtimeBag.lastCanvasInteractionAt;
}

export function getLatestStreamId(): string | null {
  return runtimeBag.latestStreamId;
}

export function setLatestStreamId(streamId: string | null): void {
  if (streamId === null) {
    runtimeBag.latestStreamId = null;
    return;
  }
  const trimmed = streamId.trim();
  if (!trimmed) {
    runtimeBag.latestStreamId = null;
    return;
  }
  if (trimmed === '$') {
    return;
  }
  if (!runtimeBag.latestStreamId || compareStreamIds(trimmed, runtimeBag.latestStreamId) > 0) {
    runtimeBag.latestStreamId = trimmed;
  }
}

function clearAllFlashTimers(): void {
  if (typeof window === 'undefined') {
    runtimeBag.flashTimers.clear();
    return;
  }
  for (const tid of runtimeBag.flashTimers) {
    window.clearTimeout(tid);
  }
  runtimeBag.flashTimers.clear();
}

function clearCollabExpiryTimer(): void {
  if (runtimeBag.collabExpiryTimer !== null && typeof window !== 'undefined') {
    window.clearTimeout(runtimeBag.collabExpiryTimer);
    runtimeBag.collabExpiryTimer = null;
  }
}

function computeAwaitingApprovalNodeIds(
  taskBoard: TaskBoardItem[],
  prev?: Record<string, true>,
): Record<string, true> {
  const next: Record<string, true> = {};
  for (const t of taskBoard) {
    if (
      t.targetNodeId &&
      Boolean(t.awaitingApproval) &&
      t.status !== 'completed' &&
      t.status !== 'cancelled' &&
      t.status !== 'failed'
    ) {
      next[t.targetNodeId] = true;
    }
  }
  if (prev) {
    const prevKeys = Object.keys(prev);
    const nextKeys = Object.keys(next);
    if (prevKeys.length === nextKeys.length && nextKeys.every((k) => prev[k] === true)) {
      return prev;
    }
  }
  return next;
}

function areCollaboratorsEqual(
  a: CollaboratorPresence[],
  b: CollaboratorPresence[],
): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    const ca = a[i];
    const cb = b[i];
    if (
      ca.user_id !== cb.user_id ||
      ca.username !== cb.username ||
      ca.nickname !== cb.nickname ||
      ca.avatar_url !== cb.avatar_url ||
      ca.x !== cb.x ||
      ca.y !== cb.y ||
      ca.zoom !== cb.zoom ||
      ca.ts !== cb.ts ||
      ca.editing_node_id !== cb.editing_node_id ||
      ca.editing_node_title !== cb.editing_node_title
    ) {
      return false;
    }
  }
  return true;
}

function computeEditingCollabLabels(
  collaborators: CollaboratorPresence[],
  currentUserId: string | null,
  prev?: Record<string, string>,
): { labels: Record<string, string>; earliestExpiryMs: number | null } {
  const nowMs = Date.now();
  const nowSec = nowMs / 1000;
  const byNode = new Map<string, { firstLabel: string; count: number }>();
  let earliestExpiryMs: number | null = null;

  for (const c of collaborators) {
    const nodeId = c.editing_node_id;
    if (!nodeId) continue;
    if (currentUserId && c.user_id === currentUserId) continue;
    const tsSec = c.ts || 0;
    if (nowSec - tsSec > 35) continue;
    const expiryMs = (tsSec + 35) * 1000;
    if (earliestExpiryMs === null || expiryMs < earliestExpiryMs) {
      earliestExpiryMs = expiryMs;
    }
    const existing = byNode.get(nodeId);
    if (existing) {
      existing.count += 1;
    } else {
      byNode.set(nodeId, {
        firstLabel: c.nickname || c.username || '协作者',
        count: 1,
      });
    }
  }

  const next: Record<string, string> = {};
  for (const [nodeId, info] of byNode.entries()) {
    next[nodeId] = info.count > 1 ? `${info.firstLabel} 等 ${info.count} 人` : info.firstLabel;
  }

  if (prev) {
    const prevKeys = Object.keys(prev);
    const nextKeys = Object.keys(next);
    if (prevKeys.length === nextKeys.length && nextKeys.every((k) => prev[k] === next[k])) {
      return { labels: prev, earliestExpiryMs };
    }
  }

  return { labels: next, earliestExpiryMs };
}

function scheduleCollabExpiry(
  set: (
    partial:
      | RuntimeStoreState
      | Partial<RuntimeStoreState>
      | ((state: RuntimeStoreState) => RuntimeStoreState | Partial<RuntimeStoreState>),
  ) => void,
  earliestExpiryMs: number | null,
): void {
  clearCollabExpiryTimer();
  if (earliestExpiryMs === null || typeof window === 'undefined') return;
  const delayMs = Math.max(50, Math.ceil(earliestExpiryMs - Date.now()) + 50);
  runtimeBag.collabExpiryTimer = window.setTimeout(() => {
    runtimeBag.collabExpiryTimer = null;
    let nextExpiryMs: number | null = null;
    set((state) => {
      const { labels, earliestExpiryMs: followingExpiry } = computeEditingCollabLabels(
        state.collaborators,
        runtimeBag.lastCollaboratorCurrentUserId,
        state.editingCollabLabelByNodeId,
      );
      nextExpiryMs = followingExpiry;
      if (labels === state.editingCollabLabelByNodeId) return state;
      return { editingCollabLabelByNodeId: labels };
    });
    if (nextExpiryMs !== null) {
      scheduleCollabExpiry(set, nextExpiryMs);
    }
  }, delayMs);
}

function isLiveNodeStatus(status: NodeStatus | undefined): boolean {
  return status === 'generating' || status === 'queued' || status === 'planning';
}

function isNodeRuntimeEqual(a: NodeRuntimeInfo | undefined, b: NodeRuntimeInfo): boolean {
  if (!a) return false;
  return (
    a.status === b.status &&
    a.progress === b.progress &&
    a.message === b.message &&
    a.stage === b.stage &&
    a.startedAt === b.startedAt &&
    Boolean(a.lockedByAgent) === Boolean(b.lockedByAgent) &&
    Boolean(a.gracefulLanding) === Boolean(b.gracefulLanding)
  );
}

function mergeNodeRuntimeInfo(
  prev: NodeRuntimeInfo,
  patch: Partial<NodeRuntimeInfo>,
): NodeRuntimeInfo {
  const nextInfo: NodeRuntimeInfo = { ...prev, ...patch };
  const prevIsLive = isLiveNodeStatus(prev.status);
  const nextIsLive = isLiveNodeStatus(nextInfo.status);
  const prevCanLand = prev.status === 'generating' || prev.status === 'queued';
  const nextCanLand = nextInfo.status === 'generating' || nextInfo.status === 'queued';

  if (!nextCanLand || (!prevCanLand && nextCanLand && patch.gracefulLanding === undefined)) {
    nextInfo.gracefulLanding = undefined;
  }

  if (!nextIsLive) {
    nextInfo.stage = undefined;
    nextInfo.startedAt = undefined;
  } else if (!prevIsLive) {
    if (patch.startedAt === undefined) {
      nextInfo.startedAt = undefined;
    }
    if (patch.stage === undefined) {
      nextInfo.stage = undefined;
    }
  }

  return nextInfo;
}

function deepValueEqual(a: unknown, b: unknown, depth = 0): boolean {
  if (Object.is(a, b)) return true;
  if (depth > 8) return false;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') {
    return false;
  }
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!deepValueEqual(a[i], b[i], depth + 1)) return false;
    }
    return true;
  }
  const recA = a as Record<string, unknown>;
  const recB = b as Record<string, unknown>;
  const keysA = Object.keys(recA);
  const keysB = Object.keys(recB);
  if (keysA.length !== keysB.length) return false;
  for (const k of keysA) {
    if (!(k in recB)) return false;
    if (!deepValueEqual(recA[k], recB[k], depth + 1)) return false;
  }
  return true;
}

function isReceptionMessageStructurallySame(
  prev: ReceptionMessage,
  next: ReceptionMessage,
): boolean {
  if (
    prev.id !== next.id ||
    prev.role !== next.role ||
    prev.content !== next.content ||
    prev.displayText !== next.displayText ||
    prev.reverted !== next.reverted ||
    prev.isError !== next.isError ||
    prev.errorCode !== next.errorCode ||
    prev.streaming !== next.streaming ||
    prev.isOptimistic !== next.isOptimistic ||
    prev.thinkingSeconds !== next.thinkingSeconds ||
    prev.reasoning !== next.reasoning ||
    prev.runId !== next.runId ||
    prev.costCny !== next.costCny ||
    prev.budgetCny !== next.budgetCny ||
    prev.hasUnpriced !== next.hasUnpriced ||
    prev.annotationCount !== next.annotationCount ||
    prev.createdAt !== next.createdAt
  ) {
    return false;
  }
  if (!deepValueEqual(prev.steps ?? [], next.steps ?? [])) return false;
  if (!deepValueEqual(prev.changesetSummary ?? null, next.changesetSummary ?? null)) {
    return false;
  }
  if (!deepValueEqual(prev.suggestions ?? [], next.suggestions ?? [])) return false;
  if (!deepValueEqual(prev.clientActions ?? [], next.clientActions ?? [])) return false;
  if (!deepValueEqual(prev.entityLinks ?? [], next.entityLinks ?? [])) return false;
  if (!deepValueEqual(prev.selectedNodeIds ?? [], next.selectedNodeIds ?? [])) return false;
  if (!deepValueEqual(prev.focusedNodeIds ?? [], next.focusedNodeIds ?? [])) return false;
  if (!deepValueEqual(prev.characterIds ?? [], next.characterIds ?? [])) return false;
  if (!deepValueEqual(prev.styleRefs ?? [], next.styleRefs ?? [])) return false;
  if (!deepValueEqual(prev.styleCardIds ?? [], next.styleCardIds ?? [])) return false;
  if (!deepValueEqual(prev.styleTitles ?? [], next.styleTitles ?? [])) return false;
  if (!deepValueEqual(prev.commentIds ?? [], next.commentIds ?? [])) return false;
  if (!deepValueEqual(prev.pointAnchor ?? null, next.pointAnchor ?? null)) return false;
  if (!deepValueEqual(prev.rawAnnotations ?? [], next.rawAnnotations ?? [])) return false;
  if (!deepValueEqual(prev.attachments ?? [], next.attachments ?? [])) return false;
  if (!deepValueEqual(prev.searchSources ?? [], next.searchSources ?? [])) return false;
  if (!deepValueEqual(prev.costBreakdown ?? null, next.costBreakdown ?? null)) return false;
  return true;
}

function parseStreamIdParts(id: string): [number, number] | null {
  const trimmed = id.trim();
  if (!trimmed || trimmed === '$') return null;
  const dashIdx = trimmed.indexOf('-');
  if (dashIdx < 0) {
    const ms = Number(trimmed);
    return Number.isFinite(ms) ? [ms, 0] : null;
  }
  const ms = Number(trimmed.slice(0, dashIdx));
  const seq = Number(trimmed.slice(dashIdx + 1));
  if (!Number.isFinite(ms) || !Number.isFinite(seq)) return null;
  return [ms, seq];
}

export function compareStreamIds(
  a: string | null | undefined,
  b: string | null | undefined,
): number {
  if (!a && !b) return 0;
  if (!a) return -1;
  if (!b) return 1;
  const pa = parseStreamIdParts(a);
  const pb = parseStreamIdParts(b);
  if (pa && pb) {
    if (pa[0] !== pb[0]) return pa[0] - pb[0];
    return pa[1] - pb[1];
  }
  if (pa) return 1;
  if (pb) return -1;
  return a.localeCompare(b);
}

export function markPendingLaunchCancelled(threadId: string, launchId?: string): void {
  if (!threadId) return;
  const entry = runtimeBag.pendingLaunchCancellations.get(threadId) ?? {
    wildcard: false,
    launchIds: new Set<string>(),
  };
  if (launchId) {
    entry.launchIds.add(launchId);
    if (entry.launchIds.size > 50) {
      const oldest = entry.launchIds.values().next().value;
      if (oldest) entry.launchIds.delete(oldest);
    }
  } else {
    entry.wildcard = true;
  }
  runtimeBag.pendingLaunchCancellations.set(threadId, entry);
}

export function isPendingLaunchCancelled(threadId: string, launchId?: string): boolean {
  if (!threadId) return false;
  const entry = runtimeBag.pendingLaunchCancellations.get(threadId);
  if (!entry) return false;
  if (entry.wildcard) return true;
  if (launchId) {
    return entry.launchIds.has(launchId);
  }
  return entry.launchIds.size > 0;
}

export function clearPendingLaunchCancelled(threadId: string): void {
  if (!threadId) return;
  runtimeBag.pendingLaunchCancellations.delete(threadId);
}

export function resolveThreadIdForRun(
  runId: string | null | undefined,
  fallbackThreadId?: string | null,
): string | undefined {
  const rt = useRuntimeStore.getState();
  if (runId) {
    for (const [tid, info] of Object.entries(rt.activeRunsByThread)) {
      if (info.runId === runId) return tid;
    }
    const streams = useChatStreamStore.getState().streamingByThread;
    for (const [tid, stream] of Object.entries(streams)) {
      if (stream.runId === runId) return tid;
    }
    const matchedTask = rt.taskBoard.find((t) => t.runId === runId && t.threadId);
    if (matchedTask?.threadId) return matchedTask.threadId;
  }
  if (fallbackThreadId) return fallbackThreadId;
  const cs = getCanvasStoreState();
  if (!cs) return undefined;
  if (cs.activeThreadId) return cs.activeThreadId;
  const reception = cs.threads.find((t) => t.role === 'reception_desk') ?? cs.threads[0];
  return reception?.id || undefined;
}

export function placeAgentCursorForSend(opts: {
  pointAnchor?: { x: number; y: number } | null;
  nodeIds?: string[];
  fallbackPos?: { x: number; y: number } | null;
  label?: string;
}): void {
  let x: number | null = null;
  let y: number | null = null;
  if (
    opts.pointAnchor &&
    Number.isFinite(opts.pointAnchor.x) &&
    Number.isFinite(opts.pointAnchor.y)
  ) {
    x = opts.pointAnchor.x;
    y = opts.pointAnchor.y;
  } else if (opts.nodeIds && opts.nodeIds.length > 0) {
    const curNodes = getCanvasStoreState()?.nodes ?? [];
    for (const nid of opts.nodeIds) {
      const nd = curNodes.find((n) => n.id === nid && !n.hidden);
      if (nd) {
        x = nd.position.x + Math.max(120, (nd.measured?.width ?? 260) - 24);
        y = nd.position.y - 34;
        break;
      }
    }
  }
  if ((x === null || y === null) && opts.fallbackPos) {
    x = opts.fallbackPos.x;
    y = opts.fallbackPos.y;
  }
  if (x === null || y === null) return;
  useRuntimeStore.getState().setAgentCursor({
    x,
    y,
    label: opts.label || '正在审视与构思…',
    color: '#5E63F0',
    updatedAt: Date.now(),
  });
}

function clearCursorFadeTimer(): void {
  if (runtimeBag.cursorFadeTimer !== null && typeof window !== 'undefined') {
    window.clearTimeout(runtimeBag.cursorFadeTimer);
    runtimeBag.cursorFadeTimer = null;
  }
}

function scheduleCursorFadeOut(
  set: (
    partial:
      | RuntimeStoreState
      | Partial<RuntimeStoreState>
      | ((state: RuntimeStoreState) => RuntimeStoreState | Partial<RuntimeStoreState>),
  ) => void,
  stampedAt: number,
  delayMs = 3200,
): void {
  clearCursorFadeTimer();
  if (typeof window === 'undefined') return;
  runtimeBag.cursorFadeTimer = window.setTimeout(() => {
    runtimeBag.cursorFadeTimer = null;
    set((state) => {
      if (
        isAgentActivelyWorking(
          state.activeRunStatus,
          state.activeRunsByThread,
          useChatStreamStore.getState().streamingByThread,
        )
      ) {
        return state;
      }
      return state.agentCursor && state.agentCursor.updatedAt === stampedAt
        ? { agentCursor: null }
        : state;
    });
  }, delayMs);
}

const MCP_WAITING_WRITE_PREFIX = '等待确认外部写入';

function extractMcpWaitingWriteSuffix(summary: string): string {
  const rest = summary.slice(MCP_WAITING_WRITE_PREFIX.length);
  if (rest.startsWith('：') || rest.startsWith(':')) {
    return rest.slice(1).trim();
  }
  return rest.trim();
}

function resolveMcpWaitingSteps(
  steps: AgentStepItem[],
  targetConf: AgentConfirmItem,
  isApproved: boolean,
): AgentStepItem[] | null {
  if (!Array.isArray(steps) || steps.length === 0) return null;
  const rawLabel = `${targetConf.connectorName || targetConf.connectorSlug || 'MCP'} · ${targetConf.toolName || ''}`;
  const cleanLabel = targetConf.toolName
    ? rawLabel.trim()
    : targetConf.titles?.[0]?.trim() || rawLabel.trim();

  const candidateIndices: number[] = [];
  for (let i = 0; i < steps.length; i += 1) {
    const st = steps[i];
    if (
      st &&
      (!st.tool || st.tool === 'mcp_call') &&
      typeof st.summary === 'string' &&
      st.summary.startsWith(MCP_WAITING_WRITE_PREFIX)
    ) {
      candidateIndices.push(i);
    }
  }
  if (candidateIndices.length === 0) return null;

  let matchIdx = candidateIndices.find(
    (idx) =>
      extractMcpWaitingWriteSuffix(steps[idx].summary) === rawLabel.trim() ||
      extractMcpWaitingWriteSuffix(steps[idx].summary) === cleanLabel,
  );
  if (matchIdx === undefined && targetConf.toolName) {
    const toolSuffix = `· ${targetConf.toolName.trim()}`;
    matchIdx = candidateIndices.find((idx) => {
      const sfx = extractMcpWaitingWriteSuffix(steps[idx].summary);
      return sfx === targetConf.toolName?.trim() || sfx.endsWith(toolSuffix);
    });
  }
  if (matchIdx === undefined) {
    matchIdx = candidateIndices[0];
  }

  const targetStep = steps[matchIdx];
  const preservedSuffix = extractMcpWaitingWriteSuffix(targetStep.summary) || cleanLabel;
  const nextSummary = isApproved
    ? `已确认调用外部连接器：${preservedSuffix}`
    : `已取消外部连接器：${preservedSuffix}`;
  if (targetStep.summary === nextSummary && targetStep.status === 'done') {
    return null;
  }

  return steps.map((st, idx) =>
    idx === matchIdx
      ? {
          ...st,
          summary: nextSummary,
          ...(st.status === 'running' ? { status: 'done' as const } : {}),
        }
      : st,
  );
}

function mergeDefinedTaskBoardItem(
  existing: TaskBoardItem,
  incoming: Partial<TaskBoardItem>,
): TaskBoardItem {
  const merged: TaskBoardItem = { ...existing };
  for (const [k, v] of Object.entries(incoming) as [keyof TaskBoardItem, unknown][]) {
    if (v === undefined) continue;
    if (k === 'title' && v === '' && existing.title) continue;
    (merged as unknown as Record<string, unknown>)[k] = v;
  }
  return merged;
}

function assignTaskBoardBatchIds(items: TaskBoardItem[]): TaskBoardItem[] {
  if (items.length === 0) return items;
  interface RunBatchCursor {
    batchId: number;
    nodeIdsInBatch: Set<string>;
    hasCompletedInBatch: boolean;
    hasActiveInBatch: boolean;
  }
  const cursors = new Map<string, RunBatchCursor>();
  return items.map((tk) => {
    if (!tk.runId || tk.supersededUnapproved) return tk;
    const key = tk.runId;
    let cur = cursors.get(key);
    if (!cur) {
      cur = {
        batchId: tk.batchId ?? 1,
        nodeIdsInBatch: new Set<string>(),
        hasCompletedInBatch: false,
        hasActiveInBatch: false,
      };
      cursors.set(key, cur);
    }
    const isActive =
      tk.status === 'pending' ||
      tk.status === 'ready' ||
      tk.status === 'running' ||
      Boolean(tk.awaitingApproval);
    const isCompleted = tk.status === 'completed';

    let assignedBatch = tk.batchId;
    if (assignedBatch === undefined) {
      const repeatsNode = Boolean(tk.targetNodeId && cur.nodeIdsInBatch.has(tk.targetNodeId));
      const startsNewWaveAfterCompletion =
        cur.hasCompletedInBatch && !cur.hasActiveInBatch && isActive;
      if (repeatsNode || startsNewWaveAfterCompletion) {
        cur.batchId += 1;
        cur.nodeIdsInBatch = new Set<string>();
        cur.hasCompletedInBatch = false;
        cur.hasActiveInBatch = false;
      }
      assignedBatch = cur.batchId;
    } else if (assignedBatch > cur.batchId) {
      cur.batchId = assignedBatch;
      cur.nodeIdsInBatch = new Set<string>();
      cur.hasCompletedInBatch = false;
      cur.hasActiveInBatch = false;
    }

    if (tk.targetNodeId && tk.status !== 'cancelled') {
      cur.nodeIdsInBatch.add(tk.targetNodeId);
    }
    if (isCompleted) cur.hasCompletedInBatch = true;
    if (isActive) cur.hasActiveInBatch = true;

    return tk.batchId === assignedBatch ? tk : { ...tk, batchId: assignedBatch };
  });
}

export const useRuntimeStore = getOrCreateDevSingleton('useRuntimeStore', () =>
  create<RuntimeStoreState>()((set, get) => ({
  nodeRuntime: {},
  messagesByThread: {},
  messagesHasMoreByThread: {},
  messagesOldestIdByThread: {},
  loadingOlderMessagesByThread: {},
  taskBoard: [],
  awaitingApprovalNodeIds: {},
  activeRunId: null,
  activeRunStatus: null,
  activeRunsByThread: {},
  composerBanner: null,
  memorySavedBanner: null,
  floatingAgentCard: null,
  waitingApprovalMinimized: false,
  lastSubmittedPrompt: null,
  providerStatus: {
    loaded: false,
    deepseekEnabled: true,
    arkEnabled: false,
    speechEnabled: false,
    dashscopeEnabled: false,
    dashscopeAudioEnabled: false,
    dashscopeKeyEnabled: false,
    dashscopeWorkspaceEnabled: false,
    minimaxEnabled: false,
    klingEnabled: false,
  },
  pendingByokAction: null,

  pendingConfirmations: [],
  confirmingRequestIds: {},
  libraryRefreshTicks: { assets: 0, templates: 0, styles: 0 },
  runCostByRunId: {},
  queuedSteers: [],
  threadContextUsage: {},
  flashingNodeIds: {},
  agentCursor: null,
  activeRunAnnotations: null,
  hoveredAnnotations: null,
  hoveredDraftNodeIds: [],
  viewportSuggestion: null,
  viewportFocusRequest: null,
  toastMessage: null,

  spacePanning: false,
  canvasInteractiveLocked: false,
  pointAnchor: null,
  canvasToolMode: 'select',

  sidebarCollapsed: false,
  sidebarWidth: initialPanelWidths.sidebarWidth,
  receptionWidth: initialPanelWidths.receptionWidth,
  minimapVisible: false,
  fullscreenNodeId: null,
  fullscreenStartEdit: false,
  assetDrawerOpen: false,
  libraryTab: 'assets',
  settingsModalOpen: false,
  settingsSection: 'profile',
  settingsMemoryScope: null,
  shareModalOpen: false,
  shortcutsModalOpen: false,
  searchModalOpen: false,

  imageStudioNodeId: null,
  imageStudioTool: 'crop',
  videoStudioNodeId: null,
  videoStudioTool: 'trim',
  audioStudioNodeId: null,
  audioStudioTool: 'trim',
  commentsModalOpen: false,
  commentsTargetNodeId: null,
  storyboardOpen: false,
  storyboardInitialNodeIds: [],
  storyboardTimelineNodeId: null,
  timelineRenderJobs: {},
  characterModalOpen: false,
  characterModalDraftFromNodeId: null,
  saveTemplateModalNodeIds: null,
  saveTemplateDefaultName: '',
  localEditingNodeId: null,
  pendingComposerInsertText: null,
  highlightedNodeId: null,

  collaborators: [],
  editingCollabLabelByNodeId: {},
  followingUserId: null,
  spotlightInvite: null,
  activeComposerThreadId: '',
  composerDraftByThread: {},
  composerDraft: '',
  composerRefNodeIds: [],
  composerMentionLinkedNodeIds: [],
  composerStyleRefs: [],
  excludedSelectedIds: [],
  refPickSession: null,
  wireDragSession: null,

  composerExpandTick: 0,
  addMenuTick: 0,
  uploadTriggerTick: 0,

  setNodeRuntime: (nodeId, patch) =>
    set((state) => {
      const existing = state.nodeRuntime[nodeId];
      const prev: NodeRuntimeInfo = existing ?? {
        status: 'idle',
        progress: 0,
      };
      const nextInfo = mergeNodeRuntimeInfo(prev, patch);
      if (isNodeRuntimeEqual(existing, nextInfo)) {
        return state;
      }
      return {
        nodeRuntime: {
          ...state.nodeRuntime,
          [nodeId]: nextInfo,
        },
      };
    }),

  setNodeRuntimesBatch: (patches) =>
    set((state) => {
      const entries = Object.entries(patches);
      if (entries.length === 0) return state;
      let nextMap: Record<string, NodeRuntimeInfo> | null = null;
      for (const [nodeId, patch] of entries) {
        if (!nodeId || !patch) continue;
        const existing = (nextMap ?? state.nodeRuntime)[nodeId];
        const prev: NodeRuntimeInfo = existing ?? {
          status: 'idle',
          progress: 0,
        };
        const nextInfo = mergeNodeRuntimeInfo(prev, patch);
        if (isNodeRuntimeEqual(existing, nextInfo)) continue;
        if (!nextMap) {
          nextMap = { ...state.nodeRuntime };
        }
        nextMap[nodeId] = nextInfo;
      }
      return nextMap ? { nodeRuntime: nextMap } : state;
    }),

  appendThreadMessage: (threadId, msg) =>
    set((state) => {
      if (msg.styleRefs && msg.styleRefs.length > 0) {
        registerKnownStyleMeta(msg.styleRefs);
      }
      const existing = state.messagesByThread[threadId] ?? [];
      const existingIdx = existing.findIndex((m) => m.id === msg.id);
      if (existingIdx >= 0) {
        const existingMsg = existing[existingIdx];
        const genericStopCopy = '你已停止本次回复';
        if (
          msg.role === 'system_stopped' &&
          existingMsg.role === 'system_stopped' &&
          msg.content &&
          msg.content !== existingMsg.content &&
          !(existingMsg.content !== genericStopCopy && msg.content === genericStopCopy)
        ) {
          const nextList = existing.map((m, i) =>
            i === existingIdx ? { ...m, content: msg.content } : m,
          );
          return {
            messagesByThread: {
              ...state.messagesByThread,
              [threadId]: nextList,
            },
          };
        }
        return state;
      }
      return {
        messagesByThread: {
          ...state.messagesByThread,
          [threadId]: [...existing, msg],
        },
      };
    }),

  prependOlderThreadMessages: (threadId, olderMsgs, hasMore, oldestId) =>
    set((state) => {
      if (!threadId) return state;
      const existing = state.messagesByThread[threadId] ?? [];
      const existingIds = new Set(existing.map((m) => m.id));
      const uniqueOlder = olderMsgs.filter((m) => m && m.id && !existingIds.has(m.id));
      const nextList = uniqueOlder.length > 0 ? [...uniqueOlder, ...existing] : existing;
      return {
        ...(nextList !== existing
          ? {
              messagesByThread: {
                ...state.messagesByThread,
                [threadId]: nextList,
              },
            }
          : {}),
        messagesHasMoreByThread: {
          ...state.messagesHasMoreByThread,
          [threadId]: hasMore,
        },
        messagesOldestIdByThread: {
          ...state.messagesOldestIdByThread,
          [threadId]: oldestId ?? (nextList[0]?.id ?? null),
        },
        loadingOlderMessagesByThread: {
          ...state.loadingOlderMessagesByThread,
          [threadId]: false,
        },
      };
    }),

  setLoadingOlderMessages: (threadId, loading) =>
    set((state) => {
      if (!threadId || Boolean(state.loadingOlderMessagesByThread[threadId]) === loading) {
        return state;
      }
      return {
        loadingOlderMessagesByThread: {
          ...state.loadingOlderMessagesByThread,
          [threadId]: loading,
        },
      };
    }),

  patchThreadMessage: (threadId, messageId, patch) =>
    set((state) => {
      if (patch.styleRefs && patch.styleRefs.length > 0) {
        registerKnownStyleMeta(patch.styleRefs);
      }
      const existing = state.messagesByThread[threadId];
      if (!existing || existing.length === 0) return state;
      const idx = existing.findIndex((m) => m.id === messageId);
      if (idx < 0) return state;
      const nextList = existing.map((m, i) => (i === idx ? { ...m, ...patch } : m));
      return {
        messagesByThread: {
          ...state.messagesByThread,
          [threadId]: nextList,
        },
      };
    }),

  upsertApprovalReplacedMessage: (threadId, opts) =>
    set((state) => {
      if (!threadId || !opts.id || !opts.content) return state;
      const existing = state.messagesByThread[threadId] ?? [];
      const altId = opts.beforeMessageId ? `msg_rep_${opts.beforeMessageId}`.slice(0, 64) : '';
      const nextIsOptimistic = Boolean(opts.isOptimistic);
      const existingIdx = existing.findIndex(
        (m, i) =>
          m.id === opts.id ||
          (altId && m.id === altId) ||
          (m.role === 'system_stopped' &&
            (m.isOptimistic || m.id.startsWith('msg_rep_msg_')) &&
            opts.runId &&
            m.runId === opts.runId &&
            i + 1 < existing.length &&
            isOptimisticUserMessage(existing[i + 1])),
      );
      if (existingIdx >= 0) {
        const cur = existing[existingIdx];
        const sameFields =
          cur.id === opts.id &&
          cur.content === opts.content &&
          Boolean(cur.isOptimistic) === nextIsOptimistic &&
          (!opts.runId || cur.runId === opts.runId);
        const updatedMsg: ReceptionMessage = sameFields
          ? cur
          : {
              ...cur,
              id: opts.id,
              content: opts.content,
              isOptimistic: nextIsOptimistic,
              ...(opts.runId ? { runId: opts.runId } : {}),
            };
        const beforeIdx = opts.beforeMessageId
          ? existing.findIndex((m) => m.id === opts.beforeMessageId)
          : -1;
        let moveToIdx = -1;
        if (beforeIdx >= 0 && existingIdx > beforeIdx) {
          moveToIdx = beforeIdx;
        } else if (
          beforeIdx < 0 &&
          existingIdx > 0 &&
          isOptimisticUserMessage(existing[existingIdx - 1])
        ) {
          let targetIdx = existingIdx;
          while (targetIdx > 0 && isOptimisticUserMessage(existing[targetIdx - 1])) {
            targetIdx -= 1;
          }
          moveToIdx = targetIdx;
        }
        if (moveToIdx >= 0 && moveToIdx < existingIdx) {
          const withoutCur = [
            ...existing.slice(0, existingIdx),
            ...existing.slice(existingIdx + 1),
          ];
          const nextList = [
            ...withoutCur.slice(0, moveToIdx),
            updatedMsg,
            ...withoutCur.slice(moveToIdx),
          ];
          return {
            messagesByThread: {
              ...state.messagesByThread,
              [threadId]: nextList,
            },
          };
        }
        if (updatedMsg === cur) return state;
        const nextList = existing.map((m, i) => (i === existingIdx ? updatedMsg : m));
        return {
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: nextList,
          },
        };
      }
      const dividerMsg: ReceptionMessage = {
        id: opts.id,
        role: 'system_stopped',
        content: opts.content,
        isOptimistic: nextIsOptimistic,
        ...(opts.runId ? { runId: opts.runId } : {}),
        createdAt: opts.createdAt || new Date(Date.now() - 2).toISOString(),
      };
      const beforeIdx = opts.beforeMessageId
        ? existing.findIndex((m) => m.id === opts.beforeMessageId)
        : -1;
      let insertIdx = beforeIdx;
      if (insertIdx < 0) {
        insertIdx = existing.length;
        while (insertIdx > 0) {
          const prev = existing[insertIdx - 1];
          if (isOptimisticUserMessage(prev)) {
            insertIdx -= 1;
            if (
              insertIdx > 0 &&
              existing[insertIdx - 1].role === 'system_stopped' &&
              existing[insertIdx - 1].id.startsWith('msg_rep_')
            ) {
              insertIdx -= 1;
            }
          } else {
            break;
          }
        }
      }
      const nextList =
        insertIdx >= 0 && insertIdx < existing.length
          ? [...existing.slice(0, insertIdx), dividerMsg, ...existing.slice(insertIdx)]
          : [...existing, dividerMsg];
      return {
        messagesByThread: {
          ...state.messagesByThread,
          [threadId]: nextList,
        },
      };
    }),

  reconcileUserMessageId: (threadId, tempId, serverId) =>
    set((state) => {
      if (!threadId || !tempId || !serverId || tempId === serverId) return state;
      const existing = state.messagesByThread[threadId];
      if (!existing || existing.length === 0) return state;
      const tempRepId = `msg_rep_${tempId}`.slice(0, 64);
      const serverRepId = `msg_rep_${serverId}`.slice(0, 64);
      const hasServerRep = existing.some((m) => m.id === serverRepId);
      const ensureRepBeforeUser = (list: ReceptionMessage[]): ReceptionMessage[] => {
        const repIdx = list.findIndex((m) => m.id === serverRepId);
        const userIdx = list.findIndex((m) => m.id === serverId);
        if (repIdx >= 0 && userIdx >= 0 && repIdx > userIdx) {
          const repMsg = list[repIdx];
          const withoutRep = [...list.slice(0, repIdx), ...list.slice(repIdx + 1)];
          return [...withoutRep.slice(0, userIdx), repMsg, ...withoutRep.slice(userIdx)];
        }
        return list;
      };
      if (existing.some((m) => m.id === serverId)) {
        const tempMsg = existing.find((m) => m.id === tempId);
        // Server ID already reconciled (e.g. via SSE), drop duplicate temp message if still around
        const filtered = ensureRepBeforeUser(
          existing
            .filter((m) => m.id !== tempId && !(hasServerRep && m.id === tempRepId))
            .map((m) =>
              m.id === serverId && tempMsg
                ? {
                    ...m,
                    selectedNodeIds: m.selectedNodeIds ?? tempMsg.selectedNodeIds,
                    focusedNodeIds: m.focusedNodeIds ?? tempMsg.focusedNodeIds,
                  }
                : m.id === tempRepId
                  ? { ...m, id: serverRepId, isOptimistic: false }
                  : m.id === serverRepId && m.isOptimistic
                    ? { ...m, isOptimistic: false }
                    : m,
            ),
        );
        if (
          filtered.length === existing.length &&
          filtered.every((m, idx) => m === existing[idx])
        ) {
          return state;
        }
        return {
          messagesByThread: {
            ...state.messagesByThread,
            [threadId]: filtered,
          },
        };
      }
      const idx = existing.findIndex((m) => m.id === tempId);
      if (idx < 0) return state;
      const nextList = ensureRepBeforeUser(
        existing
          .filter((m) => !(hasServerRep && m.id === tempRepId))
          .map((m) => {
            if (m.id === tempId) return { ...m, id: serverId, isOptimistic: false };
            if (m.id === tempRepId) return { ...m, id: serverRepId, isOptimistic: false };
            if (m.id === serverRepId && m.isOptimistic) return { ...m, isOptimistic: false };
            return m;
          }),
      );
      return {
        messagesByThread: {
          ...state.messagesByThread,
          [threadId]: nextList,
        },
      };
    }),

  removeThreadMessage: (threadId, messageId) =>
    set((state) => {
      if (!threadId || !messageId) return state;
      const existing = state.messagesByThread[threadId];
      if (!existing || existing.length === 0) return state;
      const filtered = existing.filter((m) => m.id !== messageId);
      if (filtered.length === existing.length) return state;
      return {
        messagesByThread: {
          ...state.messagesByThread,
          [threadId]: filtered,
        },
      };
    }),

  removeThreadMessages: (threadId) => {
    clearPendingLaunchCancelled(threadId);
    const removedStream = useChatStreamStore.getState().streamingByThread[threadId];
    if (removedStream) {
      useChatStreamStore.getState().clearThreadStreaming(threadId);
    }
    set((state) => {
      const next = { ...state.messagesByThread };
      delete next[threadId];
      const nextHasMore = { ...state.messagesHasMoreByThread };
      delete nextHasMore[threadId];
      const nextOldest = { ...state.messagesOldestIdByThread };
      delete nextOldest[threadId];
      const nextLoadingOlder = { ...state.loadingOlderMessagesByThread };
      delete nextLoadingOlder[threadId];
      const nextUsage = { ...state.threadContextUsage };
      delete nextUsage[threadId];
      const removedActive = state.activeRunsByThread[threadId];
      const nextActiveByThread = { ...state.activeRunsByThread };
      delete nextActiveByThread[threadId];
      const nextSteers = state.queuedSteers.filter((s) => s.threadId !== threadId);
      const nextConfs = state.pendingConfirmations.filter((c) => c.threadId !== threadId);

      const removedRunIds = new Set<string>();
      if (removedActive?.runId && removedActive.runId !== 'pending') {
        removedRunIds.add(removedActive.runId);
        markRunTerminated(removedActive.runId);
      }
      if (removedStream?.runId && removedStream.runId !== 'pending') {
        removedRunIds.add(removedStream.runId);
        markRunTerminated(removedStream.runId);
      }

      const nextTaskBoard = state.taskBoard.filter(
        (t) =>
          t.threadId !== threadId &&
          (!t.runId || !removedRunIds.has(t.runId)),
      );
      const nextAwaitingApproval = computeAwaitingApprovalNodeIds(
        nextTaskBoard,
        state.awaitingApprovalNodeIds,
      );

      let nextRunCost = state.runCostByRunId;
      if (removedRunIds.size > 0) {
        let costChanged = false;
        const clonedCost = { ...state.runCostByRunId };
        for (const rid of removedRunIds) {
          if (rid in clonedCost) {
            delete clonedCost[rid];
            costChanged = true;
          }
        }
        if (costChanged) nextRunCost = clonedCost;
      }

      let nextActiveRunId = state.activeRunId;
      let nextActiveRunStatus = state.activeRunStatus;
      const removedPrimaryActive = Boolean(
        (removedActive && removedActive.runId === state.activeRunId) ||
          (removedStream && removedStream.runId === state.activeRunId),
      );
      if (removedPrimaryActive) {
        const remaining = Object.values(nextActiveByThread);
        if (remaining.length > 0) {
          const fallback = remaining[remaining.length - 1];
          nextActiveRunId = fallback.runId;
          nextActiveRunStatus = fallback.status;
        } else {
          nextActiveRunId = null;
          nextActiveRunStatus = null;
        }
      }

      const shouldClearFloating = Boolean(
        state.floatingAgentCard &&
          (state.floatingAgentCard.threadId === threadId ||
            (state.floatingAgentCard.runId &&
              removedRunIds.has(state.floatingAgentCard.runId))),
      );

      const shouldClearAnnotations = Boolean(
        state.activeRunAnnotations &&
          (state.activeRunAnnotations.threadId === threadId ||
            (state.activeRunAnnotations.runId &&
              removedRunIds.has(state.activeRunAnnotations.runId))),
      );

      const shouldClearBanner = Boolean(
        state.composerBanner &&
          ((state.composerBanner.kind === 'waiting_approval' &&
            removedRunIds.has(state.composerBanner.runId)) ||
            (removedPrimaryActive &&
              (state.composerBanner.kind === 'waiting_generation' ||
                state.composerBanner.kind === 'waiting_approval'))),
      );

      const nextDraftByThread =
        threadId in state.composerDraftByThread
          ? (() => {
              const copy = { ...state.composerDraftByThread };
              delete copy[threadId];
              return copy;
            })()
          : state.composerDraftByThread;

      return {
        messagesByThread: next,
        messagesHasMoreByThread: nextHasMore,
        messagesOldestIdByThread: nextOldest,
        loadingOlderMessagesByThread: nextLoadingOlder,
        threadContextUsage: nextUsage,
        activeRunsByThread: nextActiveByThread,
        queuedSteers: nextSteers,
        pendingConfirmations: nextConfs,
        taskBoard: nextTaskBoard,
        awaitingApprovalNodeIds: nextAwaitingApproval,
        runCostByRunId: nextRunCost,
        activeRunId: nextActiveRunId,
        activeRunStatus: nextActiveRunStatus,
        ...(nextDraftByThread !== state.composerDraftByThread
          ? { composerDraftByThread: nextDraftByThread }
          : {}),
        ...(shouldClearFloating ? { floatingAgentCard: null } : {}),
        ...(shouldClearAnnotations ? { activeRunAnnotations: null } : {}),
        ...(shouldClearBanner ? { composerBanner: null, waitingApprovalMinimized: false } : {}),
      };
    });
    const after = get();
    if (
      after.agentCursor &&
      !isAgentActivelyWorking(
        after.activeRunStatus,
        after.activeRunsByThread,
        useChatStreamStore.getState().streamingByThread,
      )
    ) {
      scheduleCursorFadeOut(set, after.agentCursor.updatedAt, 3200);
    }
  },

  upsertTaskBoardItems: (items) =>
    set((state) => {
      if (!items || items.length === 0) return state;
      const incomingById = new Map<string, TaskBoardItem>();
      for (const it of items) {
        if (it?.id) incomingById.set(it.id, it);
      }
      const next: TaskBoardItem[] = state.taskBoard.map((existing) => {
        const updated = incomingById.get(existing.id);
        if (updated) {
          incomingById.delete(existing.id);
          return mergeDefinedTaskBoardItem(existing, updated);
        }
        return existing;
      });
      // For brand-new tasks arriving for a run that already has completed tasks,
      // stamp the next batchId across the whole incoming wave so multi-batch approvals stay grouped cleanly.
      const nextBatchByRunId = new Map<string, number>();
      for (const newItem of incomingById.values()) {
        const rid = newItem.runId;
        if (!rid || newItem.batchId !== undefined || newItem.supersededUnapproved) continue;
        if (nextBatchByRunId.has(rid)) continue;
        const existingRunTasks = next.filter((t) => t.runId === rid && !t.supersededUnapproved);
        if (existingRunTasks.length > 0) {
          const maxBatch = existingRunTasks.reduce((m, t) => Math.max(m, t.batchId ?? 1), 1);
          const hasFinishedEarlier = existingRunTasks.some((t) => t.status === 'completed');
          const overlapsNode = existingRunTasks.some(
            (t) =>
              t.targetNodeId &&
              t.status !== 'cancelled' &&
              Array.from(incomingById.values()).some(
                (ni) => ni.runId === rid && ni.targetNodeId === t.targetNodeId,
              ),
          );
          if (hasFinishedEarlier || overlapsNode) {
            nextBatchByRunId.set(rid, maxBatch + 1);
          }
        }
      }
      for (const newItem of incomingById.values()) {
        const stampedBatch =
          newItem.batchId ?? (newItem.runId ? nextBatchByRunId.get(newItem.runId) : undefined);
        next.push(stampedBatch !== undefined ? { ...newItem, batchId: stampedBatch } : newItem);
      }
      const normalized = assignTaskBoardBatchIds(next);
      const awaitingApprovalNodeIds = computeAwaitingApprovalNodeIds(
        normalized,
        state.awaitingApprovalNodeIds,
      );
      return { taskBoard: normalized, awaitingApprovalNodeIds };
    }),

  updateTaskBoardItem: (taskId, patch) =>
    set((state) => {
      const next = state.taskBoard.map((item) =>
        item.id === taskId ? mergeDefinedTaskBoardItem(item, patch) : item,
      );
      const awaitingApprovalNodeIds = computeAwaitingApprovalNodeIds(
        next,
        state.awaitingApprovalNodeIds,
      );
      return { taskBoard: next, awaitingApprovalNodeIds };
    }),

  setActiveRun: (runId, status, threadId, approvalPlanNote, opts) => {
    set((state) => {
      const nextByThread = { ...state.activeRunsByThread };
      if (isLiveRunStatus(status)) {
        // Resolve missing runId from current thread/active run instead of falling into termination
        const liveRunId =
          runId ||
          (threadId ? state.activeRunsByThread[threadId]?.runId : null) ||
          (threadId ? useChatStreamStore.getState().streamingByThread[threadId]?.runId : null) ||
          (!threadId ? state.activeRunId : null) ||
          null;
        if (!liveRunId || isRunTerminated(liveRunId)) {
          return state;
        }
        const buildEntry = (prevNote?: string) => {
          const effNote =
            status === 'waiting_approval'
              ? approvalPlanNote !== undefined
                ? approvalPlanNote
                : prevNote
              : undefined;
          return {
            runId: liveRunId,
            status: status!,
            ...(effNote ? { approvalPlanNote: effNote } : {}),
          };
        };
        if (threadId) {
          const prevThreadEntry = nextByThread[threadId];
          nextByThread[threadId] = buildEntry(
            prevThreadEntry?.runId === liveRunId ? prevThreadEntry?.approvalPlanNote : undefined,
          );
        } else {
          for (const [tid, info] of Object.entries(nextByThread)) {
            if (info.runId === liveRunId) {
              nextByThread[tid] = buildEntry(info.approvalPlanNote);
            }
          }
        }
        const keepCurrentGlobal = Boolean(
          opts?.preserveGlobalIfOtherLive &&
            state.activeRunId &&
            state.activeRunId !== liveRunId &&
            isLiveRunStatus(state.activeRunStatus),
        );
        return {
          activeRunsByThread: nextByThread,
          activeRunId: keepCurrentGlobal ? state.activeRunId : liveRunId,
          activeRunStatus: keepCurrentGlobal ? state.activeRunStatus : status,
        };
      }

      const threadActiveRunId = threadId ? nextByThread[threadId]?.runId : null;
      const targetRunId =
        runId ||
        threadActiveRunId ||
        (!threadId ? state.activeRunId : null) ||
        null;

      if (targetRunId) {
        markRunTerminated(targetRunId);
      }

      if (
        threadId &&
        (!runId || !threadActiveRunId || threadActiveRunId === runId || threadActiveRunId === 'pending')
      ) {
        if (threadActiveRunId) {
          markRunTerminated(threadActiveRunId);
        }
        delete nextByThread[threadId];
      }

      if (targetRunId) {
        for (const [tid, info] of Object.entries(nextByThread)) {
          if (info.runId === targetRunId) {
            delete nextByThread[tid];
          }
        }
      }
      const remaining = Object.values(nextByThread);
      if (remaining.length > 0) {
        const stillActive =
          state.activeRunId &&
          state.activeRunId !== targetRunId &&
          remaining.find((r) => r.runId === state.activeRunId);
        const fallback = stillActive || remaining[remaining.length - 1];
        return {
          activeRunsByThread: nextByThread,
          activeRunId: fallback.runId,
          activeRunStatus: fallback.status,
        };
      }
      return {
        activeRunsByThread: nextByThread,
        activeRunId: null,
        activeRunStatus: status,
      };
    });
    const after = get();
    if (
      isAgentActivelyWorking(
        after.activeRunStatus,
        after.activeRunsByThread,
        useChatStreamStore.getState().streamingByThread,
      )
    ) {
      clearCursorFadeTimer();
    } else if (after.agentCursor) {
      clearCursorFadeTimer();
      set({ agentCursor: null });
    }
  },

  setComposerBanner: (banner) => {
    if (runtimeBag.composerBannerTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(runtimeBag.composerBannerTimer);
      runtimeBag.composerBannerTimer = null;
    }
    if (banner?.kind === 'delivered') {
      const expiresAt = banner.expiresAt ?? Date.now() + 2500;
      const nextBanner: ComposerBanner = { ...banner, expiresAt };
      set({ composerBanner: nextBanner });
      if (typeof window !== 'undefined') {
        const remaining = Math.max(0, expiresAt - Date.now());
        runtimeBag.composerBannerTimer = window.setTimeout(() => {
          runtimeBag.composerBannerTimer = null;
          set((state) =>
            state.composerBanner?.kind === 'delivered' &&
            state.composerBanner.expiresAt === expiresAt
              ? { composerBanner: null }
              : state,
          );
        }, remaining);
      }
      return;
    }
    set({ composerBanner: banner });
  },
  setMemorySavedBanner: (banner) => {
    if (runtimeBag.memoryBannerTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(runtimeBag.memoryBannerTimer);
      runtimeBag.memoryBannerTimer = null;
    }
    set({ memorySavedBanner: banner });
    if (banner && typeof window !== 'undefined') {
      const savedId = banner.memory.id;
      runtimeBag.memoryBannerTimer = window.setTimeout(() => {
        runtimeBag.memoryBannerTimer = null;
        set((state) =>
          state.memorySavedBanner?.memory.id === savedId
            ? { memorySavedBanner: null }
            : state,
        );
      }, 5500);
    }
  },
  setFloatingAgentCard: (card) =>
    set((state) => ({
      floatingAgentCard: typeof card === 'function' ? card(state.floatingAgentCard) : card,
    })),
  dismissFloatingAgentCard: () => set({ floatingAgentCard: null }),
  setWaitingApprovalMinimized: (waitingApprovalMinimized) => set({ waitingApprovalMinimized }),
  setLastSubmittedPrompt: (lastSubmittedPrompt) => {
    if (lastSubmittedPrompt?.styleRefs && lastSubmittedPrompt.styleRefs.length > 0) {
      registerKnownStyleMeta(lastSubmittedPrompt.styleRefs);
    }
    set({ lastSubmittedPrompt });
  },
  setProviderStatus: (patch) =>
    set((state) => ({
      providerStatus: { ...state.providerStatus, ...patch },
    })),
  setPendingByokAction: (pendingByokAction) => set({ pendingByokAction }),
  consumePendingByokAction: () => {
    const fn = get().pendingByokAction;
    if (fn) {
      set({ pendingByokAction: null });
    }
    return fn;
  },
  markPendingLaunchCancelled: (threadId, launchId) =>
    markPendingLaunchCancelled(threadId, launchId),
  isPendingLaunchCancelled: (threadId, launchId) =>
    isPendingLaunchCancelled(threadId, launchId),
  clearPendingLaunchCancelled: (threadId) => clearPendingLaunchCancelled(threadId),

  setLatestStreamId: (latestStreamId) => {
    setLatestStreamId(latestStreamId);
  },

  startThreadStreaming: (threadId, runId, opts) => {
    if (isRunTerminated(runId)) return;
    const chatStream = useChatStreamStore.getState();
    const prev = chatStream.streamingByThread[threadId];
    if (
      prev &&
      !opts?.resetForNewTurn &&
      (prev.runId === runId || (prev.runId === 'pending' && runId !== 'pending'))
    ) {
      if (prev.runId === 'pending' && runId && runId !== 'pending') {
        chatStream.setThreadStreaming(threadId, { ...prev, runId });
      }
    } else {
      chatStream.setThreadStreaming(threadId, {
        runId,
        thinking: '',
        text: '',
        steps: prev && prev.runId === runId ? prev.steps : [],
        startedAt: Date.now(),
        waitingGeneration: null,
      });
    }
    set((state) => {
      const nextConfs = state.pendingConfirmations.filter(
        (c) => c.status === 'pending' || c.status === 'executing' || c.threadId !== threadId,
      );
      return nextConfs.length !== state.pendingConfirmations.length
        ? { pendingConfirmations: nextConfs }
        : state;
    });
  },

  appendStreamingThinking: (threadId, runId, delta) => {
    useChatStreamStore.getState().appendStreamingThinking(threadId, runId, delta);
  },

  appendStreamingText: (threadId, runId, delta, newSegment = false) => {
    useChatStreamStore.getState().appendStreamingText(threadId, runId, delta, newSegment);
  },

  resetStreamingStep: (threadId, runId, textLen, thinkingLen) => {
    useChatStreamStore.getState().resetStreamingStep(threadId, runId, textLen, thinkingLen);
  },

  upsertStreamingStep: (threadId, runId, stepItem) => {
    useChatStreamStore.getState().upsertStreamingStep(threadId, runId, stepItem);
  },

  setStreamingWaitingGeneration: (threadId, runId, info) => {
    useChatStreamStore.getState().setStreamingWaitingGeneration(threadId, runId, info);
    const after = get();
    if (
      after.agentCursor &&
      !isAgentActivelyWorking(
        after.activeRunStatus,
        after.activeRunsByThread,
        useChatStreamStore.getState().streamingByThread,
      )
    ) {
      scheduleCursorFadeOut(set, after.agentCursor.updatedAt, 3200);
    }
  },

  attachSuggestionsToThread: (threadId, options, expectedRunId) => {
    const clean = options.map((o) => o.trim()).filter(Boolean).slice(0, 4);
    if (clean.length === 0) return;
    const chatStream = useChatStreamStore.getState();
    const curStream = chatStream.streamingByThread[threadId];
    if (curStream) {
      if (
        expectedRunId &&
        curStream.runId &&
        curStream.runId !== 'pending' &&
        curStream.runId !== expectedRunId
      ) {
        return;
      }
      if (expectedRunId && curStream.runId === 'pending' && isRunTerminated(expectedRunId)) {
        return;
      }
      chatStream.setThreadStreaming(threadId, {
        ...curStream,
        suggestions: clean,
      });
      return;
    }
    set((state) => {
      const list = state.messagesByThread[threadId];
      if (!list || list.length === 0) return state;
      const lastIdx = list.length - 1;
      const lastMsg = list[lastIdx];
      if (lastMsg.role !== 'assistant') return state;
      if (
        expectedRunId &&
        lastMsg.runId &&
        lastMsg.runId !== 'pending' &&
        lastMsg.runId !== expectedRunId
      ) {
        return state;
      }
      const nextList = [...list];
      nextList[lastIdx] = { ...lastMsg, suggestions: clean };
      const cardMatchesRun = Boolean(
        state.floatingAgentCard &&
          state.floatingAgentCard.threadId === threadId &&
          (!expectedRunId ||
            !state.floatingAgentCard.runId ||
            state.floatingAgentCard.runId === expectedRunId),
      );
      return {
        ...(cardMatchesRun && state.floatingAgentCard
          ? { floatingAgentCard: { ...state.floatingAgentCard, suggestions: clean } }
          : {}),
        messagesByThread: {
          ...state.messagesByThread,
          [threadId]: nextList,
        },
      };
    });
  },

  attachClientActionToThread: (threadId, action, expectedRunId) => {
    const isPureCanvas = !(getCanvasStoreState()?.receptionOpen ?? true);
    const isInteractiveCard = hasPendingInteractiveAction([action]);
    const chatStream = useChatStreamStore.getState();
    const curStream = chatStream.streamingByThread[threadId];
    if (curStream) {
      if (
        expectedRunId &&
        curStream.runId &&
        curStream.runId !== 'pending' &&
        curStream.runId !== expectedRunId
      ) {
        return;
      }
      if (expectedRunId && curStream.runId === 'pending' && isRunTerminated(expectedRunId)) {
        return;
      }
      const existing = curStream.clientActions ?? [];
      const nextStreamActions = upsertClientActionList(existing, action);
      chatStream.setThreadStreaming(threadId, {
        ...curStream,
        clientActions: nextStreamActions,
      });
      set((state) => {
        const cardMatchesRun = Boolean(
          state.floatingAgentCard &&
            state.floatingAgentCard.threadId === threadId &&
            (!expectedRunId ||
              !state.floatingAgentCard.runId ||
              state.floatingAgentCard.runId === expectedRunId),
        );
        const resolvedRunId =
          (curStream.runId && curStream.runId !== 'pending' ? curStream.runId : undefined) ??
          expectedRunId ??
          (cardMatchesRun ? state.floatingAgentCard?.runId : undefined);
        const nextFloating =
          isPureCanvas && isInteractiveCard
            ? {
                ...(cardMatchesRun && state.floatingAgentCard
                  ? state.floatingAgentCard
                  : {
                      runId: resolvedRunId,
                      threadId,
                      content: curStream.text || '',
                    }),
                runId: resolvedRunId,
                threadId,
                content:
                  curStream.text ||
                  (cardMatchesRun ? state.floatingAgentCard?.content : undefined) ||
                  '',
                suggestions:
                  curStream.suggestions ??
                  (cardMatchesRun ? state.floatingAgentCard?.suggestions : undefined),
                clientActions: upsertClientActionList(
                  cardMatchesRun && state.floatingAgentCard
                    ? (state.floatingAgentCard.clientActions ?? [])
                    : nextStreamActions,
                  action,
                ),
              }
            : cardMatchesRun && state.floatingAgentCard
              ? {
                  ...state.floatingAgentCard,
                  clientActions: upsertClientActionList(
                    state.floatingAgentCard.clientActions ?? [],
                    action,
                  ),
                }
              : undefined;
        return nextFloating !== undefined ? { floatingAgentCard: nextFloating } : state;
      });
      return;
    }
    set((state) => {
      const list = state.messagesByThread[threadId];
      if (!list || list.length === 0) return state;
      const lastIdx = list.length - 1;
      const lastMsg = list[lastIdx];
      if (lastMsg.role !== 'assistant') return state;
      if (
        expectedRunId &&
        lastMsg.runId &&
        lastMsg.runId !== 'pending' &&
        lastMsg.runId !== expectedRunId
      ) {
        return state;
      }
      const nextList = [...list];
      const existing = lastMsg.clientActions ?? [];
      const nextMsgActions = upsertClientActionList(existing, action);
      const updatedMsg = {
        ...lastMsg,
        clientActions: nextMsgActions,
      };
      nextList[lastIdx] = updatedMsg;

      const cardMatchesRun = Boolean(
        state.floatingAgentCard &&
          state.floatingAgentCard.threadId === threadId &&
          (!expectedRunId ||
            !state.floatingAgentCard.runId ||
            state.floatingAgentCard.runId === expectedRunId),
      );
      let nextFloating: FloatingAgentReplyState | undefined;
      if (cardMatchesRun && state.floatingAgentCard) {
        nextFloating = {
          ...state.floatingAgentCard,
          clientActions: upsertClientActionList(
            state.floatingAgentCard.clientActions ?? [],
            action,
          ),
        };
      } else if (isPureCanvas && isInteractiveCard && !updatedMsg.isError) {
        nextFloating = {
          runId: updatedMsg.runId ?? expectedRunId,
          threadId,
          content: updatedMsg.content || '',
          suggestions: updatedMsg.suggestions,
          clientActions: nextMsgActions,
          canRevert: Boolean(
            updatedMsg.runId &&
              updatedMsg.changesetSummary &&
              updatedMsg.changesetSummary.total > 0,
          ),
          reverted: updatedMsg.reverted,
        };
      }

      return {
        ...(nextFloating ? { floatingAgentCard: nextFloating } : {}),
        messagesByThread: {
          ...state.messagesByThread,
          [threadId]: nextList,
        },
      };
    });
  },

  clearThreadSuggestions: (threadId) =>
    set((state) => {
      const list = state.messagesByThread[threadId];
      if (!list || list.length === 0) return state;
      let changed = false;
      const nextList = list.map((m) => {
        if (m.suggestions && m.suggestions.length > 0) {
          changed = true;
          return { ...m, suggestions: undefined };
        }
        return m;
      });
      if (!changed) return state;
      return {
        messagesByThread: {
          ...state.messagesByThread,
          [threadId]: nextList,
        },
      };
    }),

  finalizeThreadStreamMessage: (threadId, msg) => {
    const chatStream = useChatStreamStore.getState();
    const rawStream = chatStream.streamingByThread[threadId];
    const explicitRunId =
      msg.runId && msg.runId !== 'pending' ? msg.runId : undefined;
    const streamMatchesRun = Boolean(
      rawStream &&
        (!explicitRunId ||
          !rawStream.runId ||
          rawStream.runId === explicitRunId ||
          (rawStream.runId === 'pending' && !isRunTerminated(explicitRunId))),
    );
    const stream = streamMatchesRun ? rawStream : undefined;
    if (stream) {
      chatStream.clearThreadStreaming(threadId, explicitRunId);
    }
    set((state) => {
      const streamRunId =
        stream?.runId && stream.runId !== 'pending' ? stream.runId : undefined;
      const runId = explicitRunId || streamRunId || undefined;
      const costFromRun = runId ? state.runCostByRunId[runId] : undefined;

      const resolvedSteps: AgentStepItem[] | undefined =
        msg.steps && msg.steps.length > 0
          ? msg.steps
          : stream && stream.steps.length > 0
            ? stream.steps.map((s) =>
                s.status === 'running' ? { ...s, status: 'done' as const } : s,
              )
            : undefined;

      const elapsedSec =
        msg.thinkingSeconds !== undefined
          ? msg.thinkingSeconds
          : stream
            ? Math.max(1, Math.round((Date.now() - stream.startedAt) / 1000))
            : undefined;

      const fromLiveStream = Boolean(stream || msg.fromLiveStream);

      const mergedMsg: ReceptionMessage = {
        ...msg,
        ...(fromLiveStream ? { fromLiveStream: true } : {}),
        runId,
        thinkingSeconds: elapsedSec,
        reasoning: msg.reasoning || (stream?.thinking ? stream.thinking : undefined),
        steps: resolvedSteps,
        suggestions:
          msg.suggestions && msg.suggestions.length > 0
            ? msg.suggestions
            : stream?.suggestions && stream.suggestions.length > 0
              ? stream.suggestions
              : undefined,
        clientActions:
          msg.clientActions && msg.clientActions.length > 0
            ? msg.clientActions
            : stream?.clientActions && stream.clientActions.length > 0
              ? stream.clientActions
              : undefined,
        costCny: msg.costCny ?? costFromRun?.spentCny,
        costBreakdown: msg.costBreakdown ?? costFromRun?.breakdown,
        budgetCny: msg.budgetCny !== undefined ? msg.budgetCny : costFromRun?.budgetCny,
        hasUnpriced: msg.hasUnpriced ?? costFromRun?.hasUnpriced,
      };

      const existing = state.messagesByThread[threadId] ?? [];
      const dupIdx = existing.findIndex((m) => m.id === mergedMsg.id);
      if (dupIdx >= 0 && !mergedMsg.entityLinks && existing[dupIdx]?.entityLinks) {
        mergedMsg.entityLinks = existing[dupIdx].entityLinks;
      }
      const nextList =
        dupIdx >= 0
          ? existing.map((m, i) => (i === dupIdx ? mergedMsg : m))
          : [...existing, mergedMsg];

      return {
        messagesByThread: {
          ...state.messagesByThread,
          [threadId]: nextList,
        },
      };
    });
  },

  clearThreadStreaming: (threadId, expectedRunId) => {
    useChatStreamStore.getState().clearThreadStreaming(threadId, expectedRunId);
    const after = get();
    if (
      after.agentCursor &&
      !isAgentActivelyWorking(
        after.activeRunStatus,
        after.activeRunsByThread,
        useChatStreamStore.getState().streamingByThread,
      )
    ) {
      scheduleCursorFadeOut(set, after.agentCursor.updatedAt, 3200);
    }
  },

  markRunMessagesReverted: (runId) =>
    set((state) => {
      if (!runId) return state;
      let anyChanged = false;
      const nextByThread: Record<string, ReceptionMessage[]> = {};
      for (const [tid, list] of Object.entries(state.messagesByThread)) {
        let listChanged = false;
        const nextList = list.map((m) => {
          if (m.runId === runId && !m.reverted) {
            listChanged = true;
            anyChanged = true;
            return { ...m, reverted: true };
          }
          return m;
        });
        nextByThread[tid] = listChanged ? nextList : list;
      }
      let confirmsChanged = false;
      const nextConfirms = state.pendingConfirmations.map((c) => {
        if (c.runId === runId && (c.status === 'pending' || c.status === 'executing')) {
          confirmsChanged = true;
          return { ...c, status: 'cancelled' as const };
        }
        return c;
      });
      const cardMatch =
        state.floatingAgentCard?.runId === runId && !state.floatingAgentCard.reverted;
      if (!anyChanged && !cardMatch && !confirmsChanged) return state;
      return {
        ...(anyChanged ? { messagesByThread: nextByThread } : {}),
        ...(confirmsChanged ? { pendingConfirmations: nextConfirms } : {}),
        ...(cardMatch && state.floatingAgentCard
          ? { floatingAgentCard: { ...state.floatingAgentCard, reverted: true } }
          : {}),
      };
    }),

  patchRunChangesetSummary: (runId, summary) =>
    set((state) => {
      if (!runId || !summary) return state;
      let anyChanged = false;
      let matchedThreadId = '';
      const nextByThread: Record<string, ReceptionMessage[]> = {};
      for (const [tid, list] of Object.entries(state.messagesByThread)) {
        let targetIdx = -1;
        for (let i = list.length - 1; i >= 0; i -= 1) {
          const m = list[i];
          if (m.role === 'assistant' && m.runId === runId) {
            targetIdx = i;
            break;
          }
        }
        if (targetIdx >= 0) {
          anyChanged = true;
          if (!matchedThreadId) matchedThreadId = tid;
          nextByThread[tid] = list.map((m, idx) =>
            idx === targetIdx
              ? {
                  ...m,
                  changesetSummary: summary,
                  ...(summary.total > 0 ? { reverted: false } : {}),
                }
              : m,
          );
        } else {
          nextByThread[tid] = list;
        }
      }
      const canvasSnap = getCanvasStoreState();
      const isPureCanvasMode = !(canvasSnap?.receptionOpen ?? true);
      let nextFloatingCard: FloatingAgentReplyState | undefined;
      if (state.floatingAgentCard && state.floatingAgentCard.runId === runId) {
        if (
          summary.total > 0 ||
          state.floatingAgentCard.changesetSummary !== summary
        ) {
          nextFloatingCard = {
            ...state.floatingAgentCard,
            changesetSummary: summary,
            ...(summary.total > 0 ? { canRevert: true, reverted: false } : {}),
          };
        }
      } else if (summary.total > 0 && isPureCanvasMode && canvasSnap) {
        const confirmTid = state.pendingConfirmations.find(
          (c) => c.runId === runId && c.threadId,
        )?.threadId;
        const fallbackThread =
          canvasSnap.threads.find((th) => th.role === 'reception_desk') ?? canvasSnap.threads[0];
        const resolvedTid =
          matchedThreadId || confirmTid || canvasSnap.activeThreadId || fallbackThread?.id || '';
        nextFloatingCard = {
          runId,
          threadId: resolvedTid,
          content: '',
          canRevert: true,
          reverted: false,
          changesetSummary: summary,
        };
      }
      if (!anyChanged && !nextFloatingCard) return state;
      return {
        ...(anyChanged ? { messagesByThread: nextByThread } : {}),
        ...(nextFloatingCard ? { floatingAgentCard: nextFloatingCard } : {}),
      };
    }),

  bumpLibraryRefresh: (kind) =>
    set((state) => ({
      libraryRefreshTicks: {
        assets:
          kind === 'assets' || kind === 'all'
            ? state.libraryRefreshTicks.assets + 1
            : state.libraryRefreshTicks.assets,
        templates:
          kind === 'templates' || kind === 'all'
            ? state.libraryRefreshTicks.templates + 1
            : state.libraryRefreshTicks.templates,
        styles:
          kind === 'styles' || kind === 'all'
            ? state.libraryRefreshTicks.styles + 1
            : state.libraryRefreshTicks.styles,
      },
    })),

  upsertPendingConfirmation: (item) =>
    set((state) => {
      const idx = state.pendingConfirmations.findIndex((c) => c.requestId === item.requestId);
      if (idx >= 0) {
        const next = [...state.pendingConfirmations];
        next[idx] = { ...next[idx], ...item };
        return { pendingConfirmations: next };
      }
      return { pendingConfirmations: [...state.pendingConfirmations, item] };
    }),

  setConfirmingRequest: (requestId, busy) =>
    set((state) => {
      if (!requestId) return state;
      if (busy) {
        if (state.confirmingRequestIds[requestId]) return state;
        return {
          confirmingRequestIds: { ...state.confirmingRequestIds, [requestId]: true },
        };
      }
      if (!state.confirmingRequestIds[requestId]) return state;
      const next = { ...state.confirmingRequestIds };
      delete next[requestId];
      return { confirmingRequestIds: next };
    }),

  setPendingConfirmationError: (requestId, errorMsg) =>
    set((state) => {
      if (!requestId) return state;
      let changed = false;
      const cleanErr =
        typeof errorMsg === 'string' && errorMsg.trim() ? errorMsg.trim() : undefined;
      const next = state.pendingConfirmations.map((c) => {
        if (c.requestId !== requestId) return c;
        if (c.status !== 'pending' && c.status !== 'executing') return c;
        if (c.status === 'pending' && c.lastError === cleanErr) return c;
        changed = true;
        return {
          ...c,
          status: 'pending' as const,
          lastError: cleanErr,
        };
      });
      const hadConfirming = Boolean(state.confirmingRequestIds[requestId]);
      if (!changed && !hadConfirming) return state;
      const nextConfirming = hadConfirming
        ? (() => {
            const copy = { ...state.confirmingRequestIds };
            delete copy[requestId];
            return copy;
          })()
        : state.confirmingRequestIds;
      return {
        ...(changed ? { pendingConfirmations: next } : {}),
        ...(hadConfirming ? { confirmingRequestIds: nextConfirming } : {}),
      };
    }),

  resolvePendingConfirmation: (requestId, approved, opts) => {
    const preTarget = get().pendingConfirmations.find((c) => c.requestId === requestId);
    const wasUnresolved =
      preTarget?.status === 'pending' || preTarget?.status === 'executing';
    const isApproved = approved && !opts?.cancelled;

    if (wasUnresolved && preTarget?.kind === 'mcp_tool_call' && preTarget.runId) {
      const chatStream = useChatStreamStore.getState();
      for (const [tid, stream] of Object.entries(chatStream.streamingByThread)) {
        if (stream.runId === preTarget.runId && stream.steps.length > 0) {
          const nextStreamSteps = resolveMcpWaitingSteps(
            stream.steps,
            preTarget,
            isApproved,
          );
          if (nextStreamSteps) {
            chatStream.setThreadStreaming(tid, {
              ...stream,
              steps: nextStreamSteps,
            });
            break;
          }
        }
      }
    }

    set((state) => {
      const targetConf = state.pendingConfirmations.find((c) => c.requestId === requestId);
      const shouldSyncMcpStep =
        (targetConf?.status === 'pending' || targetConf?.status === 'executing') &&
        targetConf.kind === 'mcp_tool_call' &&
        Boolean(targetConf.runId);

      let nextMessagesByThread: Record<string, ReceptionMessage[]> | undefined;
      if (shouldSyncMcpStep && targetConf) {
        let anyThreadChanged = false;
        let stepUpdated = false;
        const draftByThread: Record<string, ReceptionMessage[]> = {};
        for (const [tid, list] of Object.entries(state.messagesByThread)) {
          if (stepUpdated) {
            draftByThread[tid] = list;
            continue;
          }
          let threadChanged = false;
          const nextList = list.map((msg) => {
            if (
              !stepUpdated &&
              msg.role === 'assistant' &&
              msg.runId === targetConf.runId &&
              Array.isArray(msg.steps) &&
              msg.steps.length > 0
            ) {
              const updatedSteps = resolveMcpWaitingSteps(
                msg.steps,
                targetConf,
                isApproved,
              );
              if (updatedSteps) {
                stepUpdated = true;
                threadChanged = true;
                anyThreadChanged = true;
                return { ...msg, steps: updatedSteps };
              }
            }
            return msg;
          });
          draftByThread[tid] = threadChanged ? nextList : list;
        }
        if (anyThreadChanged) {
          nextMessagesByThread = draftByThread;
        }
      }

      const cleanResultPreview =
        typeof opts?.resultPreview === 'string' && opts.resultPreview.trim()
          ? opts.resultPreview.trim()
          : undefined;
      const cleanMediaUrls =
        Array.isArray(opts?.mediaUrls) && opts.mediaUrls.length > 0
          ? opts.mediaUrls.map((u) => String(u ?? '').trim()).filter(Boolean)
          : undefined;
      const nextConfirming = state.confirmingRequestIds[requestId]
        ? (() => {
            const copy = { ...state.confirmingRequestIds };
            delete copy[requestId];
            return copy;
          })()
        : state.confirmingRequestIds;
      return {
        confirmingRequestIds: nextConfirming,
        ...(nextMessagesByThread ? { messagesByThread: nextMessagesByThread } : {}),
        pendingConfirmations: state.pendingConfirmations.map((c) =>
          c.requestId === requestId
            ? {
                ...c,
                status: opts?.cancelled ? 'cancelled' : approved ? 'approved' : 'rejected',
                lastError: undefined,
                ...(cleanResultPreview !== undefined ? { resultPreview: cleanResultPreview } : {}),
                ...(cleanMediaUrls !== undefined ? { mediaUrls: cleanMediaUrls } : {}),
              }
            : c,
        ),
      };
    });
  },

  removePendingConfirmation: (requestId) =>
    set((state) => {
      const nextConfirming = state.confirmingRequestIds[requestId]
        ? (() => {
            const copy = { ...state.confirmingRequestIds };
            delete copy[requestId];
            return copy;
          })()
        : state.confirmingRequestIds;
      return {
        confirmingRequestIds: nextConfirming,
        pendingConfirmations: state.pendingConfirmations.filter((c) => c.requestId !== requestId),
      };
    }),

  setRunCost: (runId, cost) =>
    set((state) => ({
      runCostByRunId: {
        ...state.runCostByRunId,
        [runId]: cost,
      },
    })),

  addQueuedSteer: (steer) =>
    set((state) => {
      if (steer.styleRefs && steer.styleRefs.length > 0) {
        registerKnownStyleMeta(steer.styleRefs);
      }
      // Reconcile optimistic client user bubble ID (`msg_...`) to server steer message_id in FIFO order
      let nextMessagesByThread = state.messagesByThread;
      let matchedStyleRefs: SelectedStyleRef[] | undefined = steer.styleRefs;
      let matchedStyleIds: string[] | undefined = steer.styleCardIds;
      let matchedStyleTitles: string[] | undefined = steer.styleTitles;

      if (steer.threadId && steer.id && !steer.id.startsWith('steer_')) {
        const list = state.messagesByThread[steer.threadId];
        if (list && list.length > 0) {
          const existingExact = list.find((m) => m.id === steer.id);
          if (existingExact) {
            matchedStyleRefs = matchedStyleRefs ?? existingExact.styleRefs;
            matchedStyleIds = matchedStyleIds ?? existingExact.styleCardIds;
            matchedStyleTitles = matchedStyleTitles ?? existingExact.styleTitles;
          } else {
            const cleanContent = steer.content.trim();
            const hasExplicitSteerStyleIds =
              steer.styleCardIds !== undefined && steer.styleCardIds.length > 0;
            const targetStyleSig = (steer.styleCardIds ?? []).join(',');
            let matchIdx = -1;
            for (let i = 0; i < list.length; i += 1) {
              const candidate = list[i];
              if (
                isOptimisticUserMessage(candidate) &&
                candidate.content.trim() === cleanContent &&
                (candidate.styleCardIds ?? []).join(',') === targetStyleSig
              ) {
                matchIdx = i;
                break;
              }
            }
            if (matchIdx < 0 && !hasExplicitSteerStyleIds) {
              for (let i = 0; i < list.length; i += 1) {
                const candidate = list[i];
                if (
                  isOptimisticUserMessage(candidate) &&
                  candidate.content.trim() === cleanContent
                ) {
                  matchIdx = i;
                  break;
                }
              }
            }
            if (matchIdx >= 0) {
              const matchedCand = list[matchIdx];
              matchedStyleRefs = matchedStyleRefs ?? matchedCand.styleRefs;
              matchedStyleIds = matchedStyleIds ?? matchedCand.styleCardIds;
              matchedStyleTitles = matchedStyleTitles ?? matchedCand.styleTitles;
              nextMessagesByThread = {
                ...state.messagesByThread,
                [steer.threadId]: list.map((m, idx) =>
                  idx === matchIdx ? { ...m, id: steer.id, isOptimistic: false } : m,
                ),
              };
            }
          }
        }
      }

      if (matchedStyleRefs && matchedStyleRefs.length > 0) {
        registerKnownStyleMeta(matchedStyleRefs);
      }
      const resolvedStyleRefs =
        matchedStyleRefs && matchedStyleRefs.length > 0
          ? matchedStyleRefs
          : buildFallbackStyleRefs(matchedStyleIds, matchedStyleTitles);
      const enrichedSteer: QueuedSteerItem = {
        ...steer,
        ...(resolvedStyleRefs.length > 0 ? { styleRefs: resolvedStyleRefs } : {}),
        ...(matchedStyleIds && matchedStyleIds.length > 0
          ? { styleCardIds: matchedStyleIds }
          : {}),
        ...(matchedStyleTitles && matchedStyleTitles.length > 0
          ? { styleTitles: matchedStyleTitles }
          : {}),
      };
      const nextSteers = state.queuedSteers.some((s) => s.id === steer.id)
        ? state.queuedSteers
        : [...state.queuedSteers, enrichedSteer];

      if (nextSteers === state.queuedSteers && nextMessagesByThread === state.messagesByThread) {
        return state;
      }
      return {
        queuedSteers: nextSteers,
        ...(nextMessagesByThread !== state.messagesByThread
          ? { messagesByThread: nextMessagesByThread }
          : {}),
      };
    }),

  removeQueuedSteer: (messageId, opts) =>
    set((state) => {
      if (!messageId) return state;
      const matchedSteer = state.queuedSteers.find((s) => s.id === messageId);
      const nextSteers = state.queuedSteers.filter((s) => s.id !== messageId);
      if (opts?.keepMessageBubble) {
        return nextSteers.length === state.queuedSteers.length
          ? state
          : { queuedSteers: nextSteers };
      }
      const targetTid = opts?.threadId ?? matchedSteer?.threadId ?? null;
      const rawFallbackStyleIds = opts?.styleCardIds ?? matchedSteer?.styleCardIds;
      const cleanFallbackStyleIds = Array.isArray(rawFallbackStyleIds)
        ? rawFallbackStyleIds.map((s) => String(s ?? '').trim()).filter(Boolean)
        : [];
      const hasExplicitStyleIds = cleanFallbackStyleIds.length > 0;
      const targetStyleSig = cleanFallbackStyleIds.join(',');
      const hasFallbackHint =
        opts?.content !== undefined ||
        matchedSteer?.content !== undefined ||
        hasExplicitStyleIds;
      const fallbackContent = (opts?.content ?? matchedSteer?.content ?? '').trim();

      let messagesChanged = false;
      const nextMessagesByThread: Record<string, ReceptionMessage[]> = {
        ...state.messagesByThread,
      };

      const removeFromList = (tid: string) => {
        const list = nextMessagesByThread[tid];
        if (!list || list.length === 0) return;
        const exactIdx = list.findIndex((m) => m.id === messageId);
        if (exactIdx >= 0) {
          nextMessagesByThread[tid] = list.filter((_, i) => i !== exactIdx);
          messagesChanged = true;
          return;
        }
        if (hasFallbackHint) {
          for (let i = 0; i < list.length; i += 1) {
            const candidate = list[i];
            if (
              isOptimisticUserMessage(candidate) &&
              candidate.content.trim() === fallbackContent &&
              (candidate.styleCardIds ?? []).join(',') === targetStyleSig
            ) {
              nextMessagesByThread[tid] = list.filter((_, idx) => idx !== i);
              messagesChanged = true;
              return;
            }
          }
          if (!hasExplicitStyleIds) {
            for (let i = 0; i < list.length; i += 1) {
              const candidate = list[i];
              if (
                isOptimisticUserMessage(candidate) &&
                candidate.content.trim() === fallbackContent
              ) {
                nextMessagesByThread[tid] = list.filter((_, idx) => idx !== i);
                messagesChanged = true;
                return;
              }
            }
          }
        }
      };

      if (targetTid && targetTid in nextMessagesByThread) {
        removeFromList(targetTid);
      } else {
        for (const tid of Object.keys(nextMessagesByThread)) {
          removeFromList(tid);
          if (messagesChanged) break;
        }
      }

      if (nextSteers.length === state.queuedSteers.length && !messagesChanged) {
        return state;
      }
      return {
        queuedSteers: nextSteers,
        ...(messagesChanged ? { messagesByThread: nextMessagesByThread } : {}),
      };
    }),

  consumeQueuedSteers: ({ runId, threadId, messageIds }) =>
    set((state) => {
      if (state.queuedSteers.length === 0) return state;
      if (Array.isArray(messageIds) && messageIds.length > 0) {
        const consumedSet = new Set(messageIds.map(String).filter(Boolean));
        if (consumedSet.size === 0) return state;
        const next = state.queuedSteers.filter((s) => !consumedSet.has(s.id));
        return next.length !== state.queuedSteers.length ? { queuedSteers: next } : state;
      }
      if (runId) {
        const next = state.queuedSteers.filter((s) => s.runId !== runId);
        return next.length !== state.queuedSteers.length ? { queuedSteers: next } : state;
      }
      if (threadId) {
        const next = state.queuedSteers.filter(
          (s) => Boolean(s.threadId) && s.threadId !== threadId,
        );
        return next.length !== state.queuedSteers.length ? { queuedSteers: next } : state;
      }
      return state;
    }),

  clearQueuedSteers: (threadId) =>
    set((state) => {
      if (state.queuedSteers.length === 0) return state;
      if (!threadId) return { queuedSteers: [] };
      const next = state.queuedSteers.filter(
        (s) => Boolean(s.threadId) && s.threadId !== threadId,
      );
      return next.length !== state.queuedSteers.length ? { queuedSteers: next } : state;
    }),

  setThreadContextUsage: (threadId, usage) =>
    set((state) => ({
      threadContextUsage: {
        ...state.threadContextUsage,
        [threadId]: usage,
      },
    })),

  pruneDeletedNodes: (nodeIds) =>
    set((state) => {
      if (!nodeIds || nodeIds.length === 0) return state;
      const delSet = new Set(nodeIds);
      const nextRefs = state.composerRefNodeIds.filter((id) => !delSet.has(id));
      const nextMentionLinked = state.composerMentionLinkedNodeIds.filter((id) => !delSet.has(id));
      const nextExcluded = state.excludedSelectedIds.filter((id) => !delSet.has(id));
      const nextHoveredDrafts = state.hoveredDraftNodeIds.some((id) => delSet.has(id))
        ? state.hoveredDraftNodeIds.filter((id) => !delSet.has(id))
        : state.hoveredDraftNodeIds;
      const nextFullscreen =
        state.fullscreenNodeId && delSet.has(state.fullscreenNodeId)
          ? null
          : state.fullscreenNodeId;
      const nextImageStudio =
        state.imageStudioNodeId && delSet.has(state.imageStudioNodeId)
          ? null
          : state.imageStudioNodeId;
      const nextVideoStudio =
        state.videoStudioNodeId && delSet.has(state.videoStudioNodeId)
          ? null
          : state.videoStudioNodeId;
      const nextAudioStudio =
        state.audioStudioNodeId && delSet.has(state.audioStudioNodeId)
          ? null
          : state.audioStudioNodeId;
      const nextCommentsTarget =
        state.commentsTargetNodeId && delSet.has(state.commentsTargetNodeId)
          ? null
          : state.commentsTargetNodeId;
      const nextHighlighted =
        state.highlightedNodeId && delSet.has(state.highlightedNodeId)
          ? null
          : state.highlightedNodeId;
      const nextNodeRuntime = { ...state.nodeRuntime };
      let runtimeChanged = false;
      for (const nid of delSet) {
        if (nid in nextNodeRuntime) {
          delete nextNodeRuntime[nid];
          runtimeChanged = true;
        }
      }
      const nextRefPick = state.refPickSession
        ? delSet.has(state.refPickSession.targetNodeId)
          ? null
          : state.refPickSession.selectedSourceIds.some((id) => delSet.has(id))
            ? {
                ...state.refPickSession,
                selectedSourceIds: state.refPickSession.selectedSourceIds.filter(
                  (id) => !delSet.has(id),
                ),
              }
            : state.refPickSession
        : null;
      const nextLocalEditing =
        state.localEditingNodeId && delSet.has(state.localEditingNodeId)
          ? null
          : state.localEditingNodeId;
      let nextWireDrag = state.wireDragSession;
      if (nextWireDrag) {
        if (delSet.has(nextWireDrag.anchorNodeId)) {
          nextWireDrag = null;
        } else {
          let eligChanged = false;
          const nextElig = { ...nextWireDrag.eligibilityByNodeId };
          for (const nid of delSet) {
            if (nid in nextElig) {
              delete nextElig[nid];
              eligChanged = true;
            }
          }
          if (eligChanged) {
            nextWireDrag = { ...nextWireDrag, eligibilityByNodeId: nextElig };
          }
        }
      }
      let nextSaveTemplateIds = state.saveTemplateModalNodeIds;
      let nextSaveTemplateName = state.saveTemplateDefaultName;
      if (nextSaveTemplateIds && nextSaveTemplateIds.some((id) => delSet.has(id))) {
        const filtered = nextSaveTemplateIds.filter((id) => !delSet.has(id));
        nextSaveTemplateIds = filtered.length > 0 ? filtered : null;
        if (!nextSaveTemplateIds) {
          nextSaveTemplateName = '';
        }
      }
      const nextCharacterDraftFrom =
        state.characterModalDraftFromNodeId && delSet.has(state.characterModalDraftFromNodeId)
          ? null
          : state.characterModalDraftFromNodeId;
      const nextStoryboardInitialIds = state.storyboardInitialNodeIds.some((id) => delSet.has(id))
        ? state.storyboardInitialNodeIds.filter((id) => !delSet.has(id))
        : state.storyboardInitialNodeIds;
      let flashingChanged = false;
      const nextFlashing = { ...state.flashingNodeIds };
      for (const nid of delSet) {
        if (nid in nextFlashing) {
          delete nextFlashing[nid];
          flashingChanged = true;
        }
      }

      let draftMapChanged = false;
      const nextDraftByThread: Record<string, ComposerThreadDraftEntry> = {};
      for (const [tid, entry] of Object.entries(state.composerDraftByThread)) {
        const filteredRefs = entry.refNodeIds.filter((id) => !delSet.has(id));
        const filteredMentions = entry.mentionLinkedNodeIds.filter((id) => !delSet.has(id));
        if (
          filteredRefs.length !== entry.refNodeIds.length ||
          filteredMentions.length !== entry.mentionLinkedNodeIds.length
        ) {
          draftMapChanged = true;
          nextDraftByThread[tid] = {
            ...entry,
            refNodeIds: filteredRefs,
            mentionLinkedNodeIds: filteredMentions,
          };
        } else {
          nextDraftByThread[tid] = entry;
        }
      }

      return {
        composerRefNodeIds: nextRefs,
        composerMentionLinkedNodeIds: nextMentionLinked,
        ...(draftMapChanged ? { composerDraftByThread: nextDraftByThread } : {}),
        excludedSelectedIds: nextExcluded,
        hoveredDraftNodeIds: nextHoveredDrafts,
        fullscreenNodeId: nextFullscreen,
        ...(nextFullscreen === null ? { fullscreenStartEdit: false } : {}),
        imageStudioNodeId: nextImageStudio,
        videoStudioNodeId: nextVideoStudio,
        audioStudioNodeId: nextAudioStudio,
        commentsTargetNodeId: nextCommentsTarget,
        highlightedNodeId: nextHighlighted,
        ...(runtimeChanged ? { nodeRuntime: nextNodeRuntime } : {}),
        refPickSession: nextRefPick,
        localEditingNodeId: nextLocalEditing,
        wireDragSession: nextWireDrag,
        saveTemplateModalNodeIds: nextSaveTemplateIds,
        saveTemplateDefaultName: nextSaveTemplateName,
        characterModalDraftFromNodeId: nextCharacterDraftFrom,
        storyboardInitialNodeIds: nextStoryboardInitialIds,
        ...(state.storyboardTimelineNodeId && delSet.has(state.storyboardTimelineNodeId)
          ? { storyboardTimelineNodeId: null }
          : {}),
        ...(flashingChanged ? { flashingNodeIds: nextFlashing } : {}),
      };
    }),

  pulseFlashingNodes: (nodeIds) => {
    const unique = Array.from(new Set(nodeIds.filter(Boolean)));
    if (unique.length === 0) return;
    const now = Date.now();
    set((state) => {
      const next = { ...state.flashingNodeIds };
      for (const nid of unique) {
        next[nid] = now;
      }
      return { flashingNodeIds: next };
    });
    if (typeof window !== 'undefined') {
      const timerId = window.setTimeout(() => {
        runtimeBag.flashTimers.delete(timerId);
        set((state) => {
          let changed = false;
          const next = { ...state.flashingNodeIds };
          for (const nid of unique) {
            if (next[nid] !== undefined && next[nid] <= now) {
              delete next[nid];
              changed = true;
            }
          }
          return changed ? { flashingNodeIds: next } : state;
        });
      }, 1550);
      runtimeBag.flashTimers.add(timerId);
    }
  },

  setAgentCursor: (cursor) => {
    clearCursorFadeTimer();
    set({ agentCursor: cursor });
    if (cursor && typeof window !== 'undefined') {
      const state = get();
      const isWorking = isAgentActivelyWorking(
        state.activeRunStatus,
        state.activeRunsByThread,
        useChatStreamStore.getState().streamingByThread,
      );
      if (!isWorking) {
        scheduleCursorFadeOut(set, cursor.updatedAt, 3200);
      }
    }
  },

  setActiveRunAnnotations: (activeRunAnnotations) => set({ activeRunAnnotations }),

  clearActiveRunAnnotations: (runId, threadId) =>
    set((state) => {
      const ann = state.activeRunAnnotations;
      if (!ann) return state;
      if (runId) {
        if (ann.runId === runId) {
          return { activeRunAnnotations: null };
        }
        if (ann.runId === 'pending' || ann.runId === null) {
          if (!threadId || ann.threadId === threadId) {
            return { activeRunAnnotations: null };
          }
        }
        return state;
      }
      if (!threadId || !ann.threadId || ann.threadId === threadId) {
        return { activeRunAnnotations: null };
      }
      return state;
    }),

  setHoveredAnnotations: (hoveredAnnotations) => set({ hoveredAnnotations }),

  setHoveredDraftNodeIds: (ids) =>
    set((state) => {
      const prev = state.hoveredDraftNodeIds;
      if (prev === ids) return state;
      if (prev.length === 0 && ids.length === 0) return state;
      if (prev.length === ids.length && prev.every((id, i) => id === ids[i])) {
        return state;
      }
      return { hoveredDraftNodeIds: ids };
    }),

  setViewportSuggestion: (viewportSuggestion) => set({ viewportSuggestion }),
  requestViewportFocus: (viewportFocusRequest) => set({ viewportFocusRequest }),

  markCanvasInteraction: () => {
    markCanvasInteraction();
  },

  showToast: (text, kind = 'info') => {
    if (runtimeBag.toastClearTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(runtimeBag.toastClearTimer);
      runtimeBag.toastClearTimer = null;
    }
    const id = `toast_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    set({ toastMessage: { id, text, kind } });
    if (typeof window !== 'undefined') {
      runtimeBag.toastClearTimer = window.setTimeout(() => {
        runtimeBag.toastClearTimer = null;
        set((state) => (state.toastMessage?.id === id ? { toastMessage: null } : state));
      }, 4200);
    }
  },

  clearToast: () => {
    if (runtimeBag.toastClearTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(runtimeBag.toastClearTimer);
      runtimeBag.toastClearTimer = null;
    }
    set({ toastMessage: null });
  },

  setSpacePanning: (panning) => set({ spacePanning: panning }),
  setCanvasInteractiveLocked: (locked) =>
    set((s) => ({
      canvasInteractiveLocked:
        typeof locked === 'function' ? locked(s.canvasInteractiveLocked) : locked,
    })),
  setPointAnchor: (anchor) => set({ pointAnchor: anchor }),
  setCanvasToolMode: (mode) =>
    set({ canvasToolMode: mode === 'circle' ? 'annotate' : mode }),

  setSidebarCollapsed: (collapsed) =>
    set((s) => ({
      sidebarCollapsed: typeof collapsed === 'function' ? collapsed(s.sidebarCollapsed) : collapsed,
    })),

  setSidebarWidth: (width) => {
    const clamped = Math.round(
      Math.min(SIDEBAR_MAX_WIDTH, Math.max(SIDEBAR_MIN_WIDTH, width)),
    );
    set({ sidebarWidth: clamped });
    persistPanelWidths(clamped, get().receptionWidth);
  },

  setReceptionWidth: (width) => {
    const clamped = Math.round(
      Math.min(RECEPTION_MAX_WIDTH, Math.max(RECEPTION_MIN_WIDTH, width)),
    );
    set({ receptionWidth: clamped });
    persistPanelWidths(get().sidebarWidth, clamped);
  },

  setMinimapVisible: (visible) =>
    set((s) => ({
      minimapVisible: typeof visible === 'function' ? visible(s.minimapVisible) : visible,
    })),

  openFullscreenNode: (nodeId, startEdit = false) =>
    set({ fullscreenNodeId: nodeId, fullscreenStartEdit: startEdit }),

  setAssetDrawerOpen: (open) =>
    set((s) => ({
      assetDrawerOpen: typeof open === 'function' ? open(s.assetDrawerOpen) : open,
    })),

  openLibraryDrawer: (open, tab = 'assets') =>
    set({ assetDrawerOpen: open, libraryTab: tab }),

  openSettingsModal: (open, section, memoryScope) =>
    set((s) => ({
      settingsModalOpen: open,
      settingsSection: section ?? s.settingsSection,
      settingsMemoryScope:
        !open ? null : memoryScope !== undefined ? memoryScope : null,
    })),

  setShareModalOpen: (open) => set({ shareModalOpen: open }),

  setShortcutsModalOpen: (open) =>
    set((s) => ({
      shortcutsModalOpen: typeof open === 'function' ? open(s.shortcutsModalOpen) : open,
    })),

  setSearchModalOpen: (open) =>
    set((s) => ({
      searchModalOpen: typeof open === 'function' ? open(s.searchModalOpen) : open,
    })),

  openImageStudio: (nodeId, tool = 'crop') =>
    set({ imageStudioNodeId: nodeId, imageStudioTool: tool }),

  openVideoStudio: (nodeId, tool = 'trim') =>
    set({ videoStudioNodeId: nodeId, videoStudioTool: tool }),

  openAudioStudio: (nodeId, tool = 'trim') =>
    set({ audioStudioNodeId: nodeId, audioStudioTool: tool }),

  openCommentsModal: (open, targetNodeId) =>
    set({
      commentsModalOpen: open,
      commentsTargetNodeId: open ? (targetNodeId ?? null) : null,
    }),

  openStoryboardPlayer: (arg) => {
    if (Array.isArray(arg) || arg == null) {
      set({
        storyboardOpen: true,
        storyboardInitialNodeIds: Array.isArray(arg) ? [...arg] : [],
        storyboardTimelineNodeId: null,
      });
      return;
    }
    set({
      storyboardOpen: true,
      storyboardInitialNodeIds: Array.isArray(arg.nodeIds) ? [...arg.nodeIds] : [],
      storyboardTimelineNodeId:
        typeof arg.timelineNodeId === 'string' && arg.timelineNodeId ? arg.timelineNodeId : null,
    });
  },

  closeStoryboardPlayer: () =>
    set({
      storyboardOpen: false,
      storyboardInitialNodeIds: [],
      storyboardTimelineNodeId: null,
    }),

  setStoryboardTimelineNodeId: (nodeId) => set({ storyboardTimelineNodeId: nodeId || null }),

  upsertTimelineRenderJob: (job) => {
    if (!job || typeof job.job_id !== 'string' || !job.job_id) return;
    const prev = get().timelineRenderJobs[job.job_id];
    const merged: TimelineRenderJob = {
      ...(prev ?? {}),
      ...job,
      client_timeline_node_id: job.client_timeline_node_id ?? prev?.client_timeline_node_id ?? null,
    };
    // Never regress a terminal job back to running (late/out-of-order SSE frames)
    const prevTerminal =
      prev && (prev.status === 'done' || prev.status === 'failed' || prev.status === 'cancelled');
    if (prevTerminal && merged.status !== prev.status && !(merged.status === 'done' || merged.status === 'failed' || merged.status === 'cancelled')) {
      return;
    }
    if (prev && !prevTerminal && merged.status === prev.status && merged.progress < prev.progress) {
      merged.progress = prev.progress;
    }
    set((s) => ({ timelineRenderJobs: { ...s.timelineRenderJobs, [job.job_id]: merged } }));
    // Toast only for jobs this client is tracking (started here) when they settle
    if (prev && !prevTerminal && merged.quality !== 'proxy') {
      if (merged.status === 'done') {
        get().showToast(
          merged.kind === 'bundle'
            ? '工程包已打包完成，可在剪辑台下载'
            : merged.result?.node_id
              ? '成片渲染完成，已写入画布节点'
              : '成片渲染完成，可下载 MP4',
          'success',
        );
      } else if (merged.status === 'failed') {
        get().showToast(merged.error || (merged.kind === 'bundle' ? '工程包导出失败' : '成片渲染失败'), 'warning');
      }
    }
  },

  openCharacterModal: (open, fromNodeId) =>
    set({
      characterModalOpen: open,
      characterModalDraftFromNodeId: open ? (fromNodeId ?? null) : null,
    }),

  openSaveTemplateModal: (nodeIds, defaultName = '') =>
    set({
      saveTemplateModalNodeIds: nodeIds && nodeIds.length > 0 ? [...nodeIds] : null,
      saveTemplateDefaultName: nodeIds && nodeIds.length > 0 ? defaultName : '',
    }),

  setLocalEditingNodeId: (id) => set({ localEditingNodeId: id }),

  insertTextIntoComposer: (snippet) =>
    set((s) => ({
      pendingComposerInsertText: {
        text: snippet,
        tick: (s.pendingComposerInsertText?.tick ?? 0) + 1,
      },
    })),

  consumePendingComposerInsert: () => {
    const cur = get().pendingComposerInsertText;
    if (!cur) return null;
    set({ pendingComposerInsertText: null });
    return cur.text;
  },

  pulseHighlightNode: (nodeId) => {
    if (runtimeBag.highlightClearTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(runtimeBag.highlightClearTimer);
      runtimeBag.highlightClearTimer = null;
    }
    set({ highlightedNodeId: nodeId });
    if (typeof window !== 'undefined') {
      runtimeBag.highlightClearTimer = window.setTimeout(() => {
        runtimeBag.highlightClearTimer = null;
        set((s) => (s.highlightedNodeId === nodeId ? { highlightedNodeId: null } : s));
      }, 2000);
    }
  },

  setCollaborators: (items, currentUserId) => {
    if (currentUserId !== undefined) {
      runtimeBag.lastCollaboratorCurrentUserId = currentUserId;
    }
    const effUserId =
      currentUserId !== undefined ? currentUserId : runtimeBag.lastCollaboratorCurrentUserId;
    let nextExpiryMs: number | null = null;
    set((state) => {
      const { labels, earliestExpiryMs } = computeEditingCollabLabels(
        items,
        effUserId,
        state.editingCollabLabelByNodeId,
      );
      nextExpiryMs = earliestExpiryMs;
      if (
        areCollaboratorsEqual(state.collaborators, items) &&
        labels === state.editingCollabLabelByNodeId
      ) {
        return state;
      }
      return {
        collaborators: items,
        editingCollabLabelByNodeId: labels,
      };
    });
    scheduleCollabExpiry(set, nextExpiryMs);
  },

  upsertCollaborator: (item, currentUserId) => {
    if (currentUserId !== undefined) {
      runtimeBag.lastCollaboratorCurrentUserId = currentUserId;
    }
    const effUserId =
      currentUserId !== undefined ? currentUserId : runtimeBag.lastCollaboratorCurrentUserId;
    let nextExpiryMs: number | null = null;
    set((state) => {
      const existing = state.collaborators.find((c) => c.user_id === item.user_id);
      const nextCollabs = existing
        ? state.collaborators.map((c) => (c.user_id === item.user_id ? item : c))
        : [...state.collaborators, item];
      const { labels, earliestExpiryMs } = computeEditingCollabLabels(
        nextCollabs,
        effUserId,
        state.editingCollabLabelByNodeId,
      );
      nextExpiryMs = earliestExpiryMs;
      if (
        existing &&
        areCollaboratorsEqual([existing], [item]) &&
        labels === state.editingCollabLabelByNodeId
      ) {
        return state;
      }
      return {
        collaborators: nextCollabs,
        editingCollabLabelByNodeId: labels,
      };
    });
    scheduleCollabExpiry(set, nextExpiryMs);
  },
  setFollowingUserId: (followingUserId) => set({ followingUserId }),
  setSpotlightInvite: (spotlightInvite) => set({ spotlightInvite }),

  syncComposerActiveThread: (nextThreadId) => {
    const cleanNext = (nextThreadId || '').trim();
    if (!cleanNext) return;
    const curActive = get().activeComposerThreadId;
    if (curActive === cleanNext) return;
    if (!curActive) {
      set({ activeComposerThreadId: cleanNext });
      return;
    }
    clearCursorFadeTimer();
    set((state) => {
      const prevTid = state.activeComposerThreadId;
      if (!prevTid) {
        return { activeComposerThreadId: cleanNext };
      }
      if (prevTid === cleanNext) {
        return state;
      }
      const nextMap = { ...state.composerDraftByThread };
      const hasPrevContent =
        state.composerDraft.length > 0 ||
        state.composerRefNodeIds.length > 0 ||
        state.composerMentionLinkedNodeIds.length > 0 ||
        state.composerStyleRefs.length > 0;
      if (hasPrevContent) {
        nextMap[prevTid] = {
          draft: state.composerDraft,
          refNodeIds: state.composerRefNodeIds,
          mentionLinkedNodeIds: state.composerMentionLinkedNodeIds,
          styleRefs: state.composerStyleRefs,
        };
      } else {
        delete nextMap[prevTid];
      }
      const restored = nextMap[cleanNext];
      return {
        activeComposerThreadId: cleanNext,
        composerDraftByThread: nextMap,
        composerDraft: restored?.draft ?? '',
        composerRefNodeIds: restored?.refNodeIds ?? [],
        composerMentionLinkedNodeIds: restored?.mentionLinkedNodeIds ?? [],
        composerStyleRefs: restored?.styleRefs ?? [],
        agentCursor: null,
      };
    });
  },

  clearComposerDraftForThread: (threadId) => {
    const cleanTid = (threadId || '').trim();
    if (!cleanTid) return;
    set((state) => {
      const nextMap = { ...state.composerDraftByThread };
      delete nextMap[cleanTid];
      if (state.activeComposerThreadId === cleanTid) {
        return {
          composerDraftByThread: nextMap,
          composerDraft: '',
          composerRefNodeIds: [],
          composerMentionLinkedNodeIds: [],
          composerStyleRefs: [],
        };
      }
      return { composerDraftByThread: nextMap };
    });
  },

  setComposerDraft: (composerDraft) => set({ composerDraft }),
  addComposerRefNodes: (nodeIds) =>
    set((s) => {
      const addedSet = new Set(nodeIds);
      return {
        composerRefNodeIds: Array.from(new Set([...s.composerRefNodeIds, ...nodeIds])),
        excludedSelectedIds: s.excludedSelectedIds.filter((id) => !addedSet.has(id)),
        composerExpandTick: s.composerExpandTick + 1,
      };
    }),
  setComposerRefNodes: (nodeIds) =>
    set((s) => {
      const nextRefs = Array.from(new Set(nodeIds));
      const refSet = new Set(nextRefs);
      return {
        composerRefNodeIds: nextRefs,
        composerMentionLinkedNodeIds: s.composerMentionLinkedNodeIds.filter((id) =>
          refSet.has(id),
        ),
        excludedSelectedIds: s.excludedSelectedIds.filter((id) => !refSet.has(id)),
      };
    }),
  removeComposerRefNode: (nodeId) =>
    set((s) => ({
      composerRefNodeIds: s.composerRefNodeIds.filter((id) => id !== nodeId),
      composerMentionLinkedNodeIds: s.composerMentionLinkedNodeIds.filter((id) => id !== nodeId),
    })),
  clearComposerRefNodes: () =>
    set({ composerRefNodeIds: [], composerMentionLinkedNodeIds: [] }),
  addComposerMentionLinkedNode: (nodeId) =>
    set((s) =>
      s.composerMentionLinkedNodeIds.includes(nodeId)
        ? s
        : { composerMentionLinkedNodeIds: [...s.composerMentionLinkedNodeIds, nodeId] },
    ),
  setComposerMentionLinkedNodes: (nodeIds) =>
    set({ composerMentionLinkedNodeIds: Array.from(new Set(nodeIds)) }),
  removeComposerMentionLinkedNode: (nodeId) =>
    set((s) => ({
      composerMentionLinkedNodeIds: s.composerMentionLinkedNodeIds.filter((id) => id !== nodeId),
    })),
  clearComposerMentionLinkedNodes: () => set({ composerMentionLinkedNodeIds: [] }),

  attachComposerStyleRef: (ref) => {
    const cleanId = (ref?.style_id || '').trim();
    const cleanTitle = (ref?.title || '').trim();
    if (!cleanId || !cleanTitle) return 'limit';
    const normalized: SelectedStyleRef = {
      style_id: cleanId,
      title: cleanTitle,
      kind: ref.kind === 'format' || OFFICIAL_FORMAT_STYLE_IDS.has(cleanId) ? 'format' : 'style',
      space_type: ref.space_type,
      default_ratio: ref.default_ratio ?? null,
    };
    registerKnownStyleMeta([normalized]);
    const cur = get().composerStyleRefs;
    const dupIdx = cur.findIndex((item) => item.style_id === cleanId);
    if (dupIdx >= 0) {
      set({
        composerStyleRefs: cur.map((item, idx) => (idx === dupIdx ? normalized : item)),
      });
      return 'duplicate';
    }
    if (cur.length >= 3) {
      return 'limit';
    }
    set({
      composerStyleRefs: [...cur, normalized],
    });
    return 'attached';
  },

  setComposerStyleRefs: (refs) => {
    const deduped: SelectedStyleRef[] = [];
    const seen = new Set<string>();
    for (const r of refs) {
      const sid = (r?.style_id || '').trim();
      const title = (r?.title || '').trim();
      if (!sid || !title || seen.has(sid)) continue;
      seen.add(sid);
      const normalized: SelectedStyleRef = {
        style_id: sid,
        title,
        kind: r.kind === 'format' || OFFICIAL_FORMAT_STYLE_IDS.has(sid) ? 'format' : 'style',
        space_type: r.space_type,
        default_ratio: r.default_ratio ?? null,
      };
      registerKnownStyleMeta([normalized]);
      if (deduped.length < 3) {
        deduped.push(normalized);
      }
    }
    set({ composerStyleRefs: deduped });
  },

  removeComposerStyleRef: (styleId) =>
    set((s) => ({
      composerStyleRefs: s.composerStyleRefs.filter((r) => r.style_id !== styleId),
    })),

  clearComposerStyleRefs: () => set({ composerStyleRefs: [] }),

  excludeSelectedNodeId: (nodeId) =>
    set((s) =>
      s.excludedSelectedIds.includes(nodeId)
        ? s
        : { excludedSelectedIds: [...s.excludedSelectedIds, nodeId] },
    ),
  includeSelectedNodeId: (nodeId) =>
    set((s) =>
      s.excludedSelectedIds.includes(nodeId)
        ? { excludedSelectedIds: s.excludedSelectedIds.filter((id) => id !== nodeId) }
        : s,
    ),
  clearExcludedSelectedIds: () =>
    set((s) => (s.excludedSelectedIds.length > 0 ? { excludedSelectedIds: [] } : s)),
  pruneExcludedSelectedIds: (selectedIds) =>
    set((s) => {
      if (s.excludedSelectedIds.length === 0) return s;
      const selSet = new Set(selectedIds);
      const next = s.excludedSelectedIds.filter((id) => selSet.has(id));
      return next.length !== s.excludedSelectedIds.length ? { excludedSelectedIds: next } : s;
    }),

  startRefPickSession: ({
    targetNodeId,
    targetTitle,
    allowedModalities,
    initialSelectedIds,
    frameSlot,
    maxSelect,
    slotLabel,
    onConfirmIds,
  }) =>
    set({
      canvasToolMode: 'select',
      spacePanning: false,
      refPickSession: {
        targetNodeId,
        targetTitle,
        allowedModalities,
        selectedSourceIds: Array.from(new Set(initialSelectedIds)),
        frameSlot,
        maxSelect,
        slotLabel,
        onConfirmIds,
      },
    }),

  toggleRefPickSource: (sourceNodeId) =>
    set((s) => {
      if (!s.refPickSession) return s;
      const exists = s.refPickSession.selectedSourceIds.includes(sourceNodeId);
      if (s.refPickSession.maxSelect === 1) {
        return {
          refPickSession: {
            ...s.refPickSession,
            selectedSourceIds: exists ? [] : [sourceNodeId],
          },
        };
      }
      return {
        refPickSession: {
          ...s.refPickSession,
          selectedSourceIds: exists
            ? s.refPickSession.selectedSourceIds.filter((x) => x !== sourceNodeId)
            : [...s.refPickSession.selectedSourceIds, sourceNodeId],
        },
      };
    }),

  cancelRefPickSession: () => set({ refPickSession: null }),
  setWireDragSession: (session) => set({ wireDragSession: session }),

  triggerComposerExpand: () => set((s) => ({ composerExpandTick: s.composerExpandTick + 1 })),
  triggerAddMenu: () => set((s) => ({ addMenuTick: s.addMenuTick + 1 })),
  triggerCanvasUpload: () => set((s) => ({ uploadTriggerTick: s.uploadTriggerTick + 1 })),

  hydrateFromSnapshot: (snapshot, initialNodeStatuses, opts) => {
    const preserveTransientUi = Boolean(opts?.preserveTransientUi);
    if (!preserveTransientUi) {
      clearTerminatedRunIds();
      runtimeBag.pendingLaunchCancellations.clear();
      clearCollabExpiryTimer();
      clearAllFlashTimers();
    }
    const prevStreamingByThread = useChatStreamStore.getState().streamingByThread;
    let nextStreamingToCommit: Record<string, StreamingThreadState> = {};

    set((prevState) => {
      const revertedRunIds = new Set<string>();
      if (snapshot.latest_run?.reverted && snapshot.latest_run.id) {
        revertedRunIds.add(snapshot.latest_run.id);
      }
      const runIdToThreadId = new Map<string, string>();
      if (snapshot.latest_run?.id && snapshot.latest_run.thread_id) {
        runIdToThreadId.set(snapshot.latest_run.id, snapshot.latest_run.thread_id);
      }

      // First pass: collect reverted run IDs and runId -> threadId mapping across threads
      const latestMetaByThread = new Map<string, Record<string, unknown>>();
      const latestCompactionByThread = new Map<
        string,
        { count: number; summary?: string }
      >();
      for (const [tid, list] of Object.entries(snapshot.messages_by_thread || {})) {
        let seenCompactions = 0;
        let lastSummary: string | undefined;
        for (const m of list ?? []) {
          const meta = (m.metadata_json && typeof m.metadata_json === 'object'
            ? m.metadata_json
            : {}) as Record<string, unknown>;
          if (typeof meta.run_id === 'string' && meta.run_id) {
            runIdToThreadId.set(meta.run_id, m.thread_id || tid);
            if (meta.reverted) {
              revertedRunIds.add(meta.run_id);
            }
          }
          if (m.sender_role === 'system_compacted') {
            seenCompactions += 1;
            const sum =
              typeof meta.summary === 'string' && meta.summary.trim()
                ? meta.summary.trim()
                : typeof meta.summary_preview === 'string' && meta.summary_preview.trim()
                  ? meta.summary_preview.trim()
                  : undefined;
            if (sum) lastSummary = sum;
            const metaCount =
              typeof meta.compacted_count === 'number' ? meta.compacted_count : seenCompactions;
            latestCompactionByThread.set(tid, {
              count: Math.max(seenCompactions, metaCount),
              summary: lastSummary,
            });
          } else if (m.sender_role !== 'user' && m.sender_role !== 'system_stopped') {
            latestMetaByThread.set(tid, meta);
          }
        }
      }

      const fallbackThread =
        (snapshot.threads ?? []).find((th) => th.role === 'reception_desk') ??
        (snapshot.threads ?? [])[0];
      const fallbackThreadId = fallbackThread?.id ?? '';

      const prevTaskById = new Map<string, TaskBoardItem>();
      if (preserveTransientUi) {
        for (const pt of prevState.taskBoard) {
          prevTaskById.set(pt.id, pt);
        }
      }

      const gracefulLandingNodeIds = new Set<string>();
      const rawTaskBoard: TaskBoardItem[] = (snapshot.tasks || []).map((t) => {
        if (t.run_id && t.thread_id && !runIdToThreadId.has(t.run_id)) {
          runIdToThreadId.set(t.run_id, t.thread_id);
        }
        const isLiveStatus = t.status === 'running' || t.status === 'ready';
        const isTaskGracefulLanding = isLiveStatus && Boolean(t.graceful_landing);
        if (isTaskGracefulLanding && t.target_node_id) {
          gracefulLandingNodeIds.add(t.target_node_id);
        }
        const rawModality = t.modality;
        const modality: NodeModality | undefined =
          rawModality === 'text' ||
          rawModality === 'image' ||
          rawModality === 'video' ||
          rawModality === 'audio'
            ? rawModality
            : undefined;
        const rawExtra = t as Record<string, unknown>;
        const prevTask = prevTaskById.get(t.id);
        const snapStage =
          typeof rawExtra.stage === 'string' && rawExtra.stage.trim()
            ? rawExtra.stage.trim()
            : typeof rawExtra.status_message === 'string' && rawExtra.status_message.trim()
              ? rawExtra.status_message.trim()
              : undefined;
        const snapStatusMsg =
          typeof rawExtra.status_message === 'string' && rawExtra.status_message.trim()
            ? rawExtra.status_message.trim()
            : snapStage;
        const snapStartedAt =
          typeof rawExtra.started_at === 'string' && rawExtra.started_at.trim()
            ? rawExtra.started_at.trim()
            : undefined;
        const resolvedStage = isLiveStatus ? (snapStage ?? prevTask?.stage) : undefined;
        const resolvedStatusMsg = isLiveStatus
          ? (snapStatusMsg ?? prevTask?.statusMessage)
          : undefined;
        const resolvedStartedAt = isLiveStatus
          ? (snapStartedAt ?? prevTask?.startedAt ?? (t.status === 'running' ? new Date().toISOString() : undefined))
          : (snapStartedAt ?? prevTask?.startedAt);
        return {
          id: t.id,
          runId: t.run_id,
          title: t.title,
          agentColor: t.agent_color,
          threadId: t.thread_id,
          targetNodeId: t.target_node_id,
          status: t.status as TaskBoardItem['status'],
          progress: t.progress,
          awaitingApproval: t.status === 'pending' && Boolean(t.awaiting_approval),
          ...(t.superseded_unapproved ? { supersededUnapproved: true } : {}),
          gracefulLanding: isTaskGracefulLanding,
          estimatedCny: typeof t.estimated_cny === 'number' ? t.estimated_cny : undefined,
          modality,
          modelSpec: typeof t.model_spec === 'string' && t.model_spec ? t.model_spec : undefined,
          params:
            typeof t.params === 'object' && t.params !== null
              ? (t.params as Record<string, unknown>)
              : undefined,
          dependsOn: Array.isArray(t.depends_on) ? t.depends_on.map(String) : undefined,
          ...(resolvedStage ? { stage: resolvedStage } : {}),
          ...(resolvedStatusMsg ? { statusMessage: resolvedStatusMsg } : {}),
          ...(resolvedStartedAt ? { startedAt: resolvedStartedAt } : {}),
          ...(prevTask?.batchId !== undefined ? { batchId: prevTask.batchId } : {}),
        };
      });
      const taskBoard = assignTaskBoardBatchIds(rawTaskBoard);

      const activeRunsMap = new Map<string, RuntimeActiveRunSnapshot>();
      if (Array.isArray(snapshot.active_runs)) {
        for (const ar of snapshot.active_runs) {
          if (ar && ar.id) activeRunsMap.set(ar.id, ar);
        }
      }
      if (snapshot.active_run?.id && !activeRunsMap.has(snapshot.active_run.id)) {
        activeRunsMap.set(snapshot.active_run.id, snapshot.active_run);
      }
      const activeRunsList = Array.from(activeRunsMap.values());

      const nextActiveRuns: Record<
        string,
        { runId: string; status: string; approvalPlanNote?: string }
      > = {};
      const runCostByRunId: Record<string, AgentCostState> = {};
      const queuedSteers: QueuedSteerItem[] = [];
      const seenSteerIds = new Set<string>();
      const streamingByThread: Record<string, StreamingThreadState> = {};

      for (const ar of activeRunsList) {
        const targetTid = ar.thread_id || runIdToThreadId.get(ar.id) || fallbackThreadId;
        if (targetTid) {
          runIdToThreadId.set(ar.id, targetTid);
        }
        if (ar.id && ar.cost) {
          const parsedCost = parseCostState(ar.cost);
          if (parsedCost) {
            runCostByRunId[ar.id] = parsedCost;
          }
        }
        if (Array.isArray(ar.queued_steers)) {
          ar.queued_steers.forEach((s, idx) => {
            if (!s || typeof s.content !== 'string') return;
            const { styleCardIds: sIds, styleTitles: sTitles } =
              normalizePairedStyleIdsAndTitles(s.style_card_ids, s.style_titles, 3);
            if (!s.content.trim() && sIds.length === 0) return;
            const sid = String(s.id ?? s.message_id ?? `steer_${ar.id}_${idx}`);
            if (seenSteerIds.has(sid)) return;
            seenSteerIds.add(sid);
            const prevSteer = prevState.queuedSteers.find((ps) => ps.id === sid);
            if (prevSteer?.styleRefs && prevSteer.styleRefs.length > 0) {
              registerKnownStyleMeta(prevSteer.styleRefs);
            }
            const prevRefsMatch =
              Boolean(prevSteer?.styleRefs && prevSteer.styleRefs.length === sIds.length) &&
              sIds.length > 0 &&
              prevSteer!.styleRefs!.every((r, rIdx) => r.style_id === sIds[rIdx]);
            const resolvedRefs = prevRefsMatch
              ? prevSteer!.styleRefs!
              : buildFallbackStyleRefs(sIds, sTitles);
            queuedSteers.push({
              id: sid,
              content: s.content,
              threadId: s.thread_id ?? (targetTid || null),
              runId: ar.id,
              ...(resolvedRefs.length > 0 ? { styleRefs: resolvedRefs } : {}),
              ...(sIds.length > 0 ? { styleCardIds: sIds } : {}),
              ...(sTitles.length > 0 ? { styleTitles: sTitles } : {}),
            });
          });
        }

        if (isLiveRunStatus(ar.status) && targetTid) {
          if (preserveTransientUi && isRunTerminated(ar.id)) {
            continue;
          }
          if (!preserveTransientUi) {
            unmarkRunTerminated(ar.id);
          }
          const snapApprovalNote =
            ar.status === 'waiting_approval' &&
            typeof ar.approval_plan_note === 'string' &&
            ar.approval_plan_note.trim()
              ? ar.approval_plan_note.trim()
              : undefined;
          nextActiveRuns[targetTid] = {
            runId: ar.id,
            status: ar.status,
            ...(snapApprovalNote ? { approvalPlanNote: snapApprovalNote } : {}),
          };
          const steps = Array.isArray(ar.steps)
            ? ar.steps
                .map((s, idx) => parseAgentStep(s, idx + 1))
                .filter((x): x is AgentStepItem => Boolean(x))
            : [];
          const rawWaitTitles = ar.pending_titles ?? ar.waiting_titles ?? [];
          const waitTitles = Array.isArray(rawWaitTitles) ? rawWaitTitles.map(String) : [];
          const waitTaskIds = Array.isArray(ar.pending_task_ids)
            ? ar.pending_task_ids.map(String)
            : [];
          const liveClientActions = Array.isArray(ar.client_actions)
            ? dedupeClientActions(
                ar.client_actions
                  .map((a) => parseClientAction(a))
                  .filter((x): x is AgentClientAction => Boolean(x)),
              )
            : undefined;
          const liveSuggestions = Array.isArray(ar.suggestions)
            ? ar.suggestions
                .map((x) => (typeof x === 'string' ? x.trim() : ''))
                .filter(Boolean)
                .slice(0, 4)
            : undefined;
          const prevStream = preserveTransientUi ? prevStreamingByThread[targetTid] : undefined;
          const sameRun = Boolean(prevStream && prevStream.runId === ar.id);
          const snapThinking = typeof ar.partial_thinking === 'string' ? ar.partial_thinking : '';
          const snapText = typeof ar.partial_text === 'string' ? ar.partial_text : '';
          const mergedThinking =
            sameRun && prevStream && prevStream.thinking.length > snapThinking.length
              ? prevStream.thinking
              : snapThinking;
          const mergedText =
            sameRun && prevStream && prevStream.text.length > snapText.length
              ? prevStream.text
              : snapText;
          const mergedSteps =
            sameRun && prevStream && prevStream.steps.length > steps.length
              ? prevStream.steps
              : steps;
          const nextWaitGen =
            ar.status === 'waiting_generation'
              ? {
                  pendingTaskIds: waitTaskIds,
                  titles: waitTitles,
                }
              : null;
          const nextClientActions =
            liveClientActions && liveClientActions.length > 0
              ? liveClientActions
              : sameRun && prevStream?.clientActions && prevStream.clientActions.length > 0
                ? prevStream.clientActions
                : undefined;
          const nextSuggestions =
            liveSuggestions && liveSuggestions.length > 0
              ? liveSuggestions
              : sameRun && prevStream?.suggestions && prevStream.suggestions.length > 0
                ? prevStream.suggestions
                : undefined;

          const canReusePrevStream =
            sameRun &&
            prevStream &&
            prevStream.thinking === mergedThinking &&
            prevStream.text === mergedText &&
            prevStream.steps.length === mergedSteps.length &&
            (prevStream.clientActions?.length ?? 0) === (nextClientActions?.length ?? 0) &&
            (prevStream.suggestions?.length ?? 0) === (nextSuggestions?.length ?? 0) &&
            Boolean(prevStream.waitingGeneration) === Boolean(nextWaitGen) &&
            (prevStream.waitingGeneration?.pendingTaskIds.length ?? 0) ===
              (nextWaitGen?.pendingTaskIds.length ?? 0);

          streamingByThread[targetTid] = canReusePrevStream
            ? prevStream
            : {
                runId: ar.id,
                thinking: mergedThinking,
                text: mergedText,
                steps: mergedSteps,
                startedAt: sameRun && prevStream ? prevStream.startedAt : Date.now(),
                ...(nextClientActions ? { clientActions: nextClientActions } : {}),
                ...(nextSuggestions ? { suggestions: nextSuggestions } : {}),
                waitingGeneration: nextWaitGen,
              };
        }
      }

      if (preserveTransientUi) {
        const nowMs = Date.now();
        const validThreadIds = new Set((snapshot.threads ?? []).map((th) => th.id));
        for (const [tid, prevStream] of Object.entries(prevStreamingByThread)) {
          if (
            !streamingByThread[tid] &&
            !nextActiveRuns[tid] &&
            prevStream.runId === 'pending' &&
            nowMs - prevStream.startedAt < 30_000 &&
            (validThreadIds.size === 0 || validThreadIds.has(tid))
          ) {
            streamingByThread[tid] = prevStream;
          }
        }
      }

      nextStreamingToCommit = streamingByThread;
      const activeRunsByThread = nextActiveRuns;

      const rawHasMoreMap = snapshot.messages_has_more_by_thread ?? undefined;
      const rawOldestIdMap = snapshot.messages_oldest_id_by_thread ?? undefined;
      const messagesHasMoreByThread: Record<string, boolean> = {};
      const messagesOldestIdByThread: Record<string, string | null> = {};

      const messagesByThreadDraft: Record<string, ReceptionMessage[]> = {};
      for (const [tid, list] of Object.entries(snapshot.messages_by_thread || {})) {
        const hasLiveRunForThread = Boolean(nextActiveRuns[tid]);
        const prevListForThread = prevState.messagesByThread[tid];
        const prevById = new Map<string, ReceptionMessage>();
        if (prevListForThread) {
          for (const pm of prevListForThread) {
            prevById.set(pm.id, pm);
          }
        }
        messagesByThreadDraft[tid] = (list ?? []).map((m) => {
          const nextMsg = parseServerThreadMessage(m, {
            hasLiveRunForThread,
            revertedRunIds,
          });
          const prevMsg = prevById.get(nextMsg.id);
          if (prevMsg?.styleRefs && prevMsg.styleRefs.length > 0) {
            registerKnownStyleMeta(prevMsg.styleRefs);
          }
          const resolvedMsgStyleRefs =
            nextMsg.styleRefs ??
            prevMsg?.styleRefs ??
            (nextMsg.styleCardIds
              ? buildFallbackStyleRefs(nextMsg.styleCardIds, nextMsg.styleTitles)
              : undefined);
          const mergedMsg: ReceptionMessage = prevMsg
            ? {
                ...nextMsg,
                selectedNodeIds: nextMsg.selectedNodeIds ?? prevMsg.selectedNodeIds,
                focusedNodeIds: nextMsg.focusedNodeIds ?? prevMsg.focusedNodeIds,
                ...(resolvedMsgStyleRefs && resolvedMsgStyleRefs.length > 0
                  ? { styleRefs: resolvedMsgStyleRefs }
                  : {}),
                ...(prevMsg.fromLiveStream ? { fromLiveStream: true } : {}),
              }
            : resolvedMsgStyleRefs && resolvedMsgStyleRefs.length > 0
              ? {
                  ...nextMsg,
                  styleRefs: resolvedMsgStyleRefs,
                }
              : nextMsg;
          if (prevMsg && isReceptionMessageStructurallySame(prevMsg, mergedMsg)) {
            return prevMsg;
          }
          return mergedMsg;
        });
      }

      if (preserveTransientUi) {
        const validThreadIds = new Set((snapshot.threads ?? []).map((th) => th.id));
        for (const [tid, prevList] of Object.entries(prevState.messagesByThread)) {
          if (!prevList || prevList.length === 0) continue;
          if (validThreadIds.size > 0 && !validThreadIds.has(tid) && !(tid in messagesByThreadDraft)) {
            continue;
          }

          // Preserve already-loaded older paginated prefix when snapshot returns only the latest window
          let serverList = messagesByThreadDraft[tid] ?? [];
          if (rawHasMoreMap?.[tid] && serverList.length > 0) {
            const firstServerId = serverList[0].id;
            const splitIdx = prevList.findIndex((m) => m.id === firstServerId);
            if (splitIdx > 0) {
              const serverIdSet = new Set(serverList.map((m) => m.id));
              const olderPrefix = prevList
                .slice(0, splitIdx)
                .filter((m) => !serverIdSet.has(m.id));
              if (olderPrefix.length > 0) {
                serverList = [...olderPrefix, ...serverList];
                messagesByThreadDraft[tid] = serverList;
              }
            }
          }

          const trailingOptimistic: Array<{
            userMsg: ReceptionMessage;
            repDivider?: ReceptionMessage;
          }> = [];
          for (let i = prevList.length - 1; i >= 0; i -= 1) {
            const msg = prevList[i];
            if (isOptimisticUserMessage(msg)) {
              const expectedRepId = `msg_rep_${msg.id}`.slice(0, 64);
              const maybeRep = i > 0 ? prevList[i - 1] : undefined;
              if (
                maybeRep &&
                maybeRep.role === 'system_stopped' &&
                maybeRep.id === expectedRepId
              ) {
                trailingOptimistic.unshift({ userMsg: msg, repDivider: maybeRep });
                i -= 1;
              } else {
                trailingOptimistic.unshift({ userMsg: msg });
              }
            } else {
              break;
            }
          }
          if (trailingOptimistic.length === 0) continue;

          const pairedOptimisticRepIds = new Set(
            trailingOptimistic
              .map((entry) => entry.repDivider?.id)
              .filter((id): id is string => Boolean(id)),
          );
          const prevServerIds = new Set(
            prevList
              .filter((m) => !isOptimisticUserMessage(m) && !pairedOptimisticRepIds.has(m.id))
              .map((m) => m.id),
          );
          const serverIds = new Set(serverList.map((m) => m.id));
          const newlyArrivedUserCounts = new Map<string, number>();
          const newlyArrivedReplacedRunIds = new Set<string>();
          for (const sm of serverList) {
            if (sm.role === 'user' && !prevServerIds.has(sm.id)) {
              const key = sm.content.trim();
              newlyArrivedUserCounts.set(key, (newlyArrivedUserCounts.get(key) ?? 0) + 1);
            } else if (
              sm.role === 'system_stopped' &&
              sm.id.startsWith('msg_rep_') &&
              sm.runId &&
              !prevServerIds.has(sm.id)
            ) {
              newlyArrivedReplacedRunIds.add(sm.runId);
            }
          }

          const toPreserve: ReceptionMessage[] = [];
          for (const { userMsg: optMsg, repDivider } of trailingOptimistic) {
            if (serverIds.has(optMsg.id)) continue;
            const key = optMsg.content.trim();
            const matchCount = newlyArrivedUserCounts.get(key) ?? 0;
            if (matchCount > 0) {
              newlyArrivedUserCounts.set(key, matchCount - 1);
              continue;
            }
            if (
              repDivider &&
              !serverIds.has(repDivider.id) &&
              !(repDivider.runId && newlyArrivedReplacedRunIds.has(repDivider.runId))
            ) {
              toPreserve.push(repDivider);
            }
            toPreserve.push(optMsg);
          }

          if (toPreserve.length > 0) {
            messagesByThreadDraft[tid] = [...serverList, ...toPreserve];
          }
        }
      }

      // Reuse unchanged thread message arrays and outer messagesByThread reference (FE-P1-3)
      const prevThreadKeys = Object.keys(prevState.messagesByThread);
      const nextThreadKeys = Object.keys(messagesByThreadDraft);
      let anyThreadListChanged = prevThreadKeys.length !== nextThreadKeys.length;
      for (const tid of nextThreadKeys) {
        const nextList = messagesByThreadDraft[tid];
        const prevList = prevState.messagesByThread[tid];
        if (
          prevList &&
          prevList.length === nextList.length &&
          nextList.every((m, idx) => m === prevList[idx])
        ) {
          messagesByThreadDraft[tid] = prevList;
        } else {
          anyThreadListChanged = true;
        }

        const preservedOlderPrefix = Boolean(
          preserveTransientUi &&
            rawHasMoreMap?.[tid] &&
            prevList &&
            prevList.length > 0 &&
            nextList.length > 0 &&
            nextList[0].id === prevList[0].id &&
            tid in prevState.messagesHasMoreByThread,
        );
        messagesHasMoreByThread[tid] = preservedOlderPrefix
          ? Boolean(prevState.messagesHasMoreByThread[tid])
          : Boolean(rawHasMoreMap?.[tid]);
        messagesOldestIdByThread[tid] = preservedOlderPrefix
          ? (prevState.messagesOldestIdByThread[tid] ?? nextList[0]?.id ?? null)
          : (rawOldestIdMap?.[tid] ?? nextList[0]?.id ?? null);
      }
      const messagesByThread = anyThreadListChanged
        ? messagesByThreadDraft
        : prevState.messagesByThread;

      const awaitingApprovalNodeIds = computeAwaitingApprovalNodeIds(
        taskBoard,
        prevState.awaitingApprovalNodeIds,
      );

      const liveTaskByNodeId = new Map<string, TaskBoardItem>();
      for (const tk of taskBoard) {
        if (tk.targetNodeId && (tk.status === 'running' || tk.status === 'ready')) {
          const existing = liveTaskByNodeId.get(tk.targetNodeId);
          if (!existing || (existing.status !== 'running' && tk.status === 'running')) {
            liveTaskByNodeId.set(tk.targetNodeId, tk);
          }
        }
      }

      let nodeRuntime: Record<string, NodeRuntimeInfo>;
      if (initialNodeStatuses) {
        const draftNodeRuntime: Record<string, NodeRuntimeInfo> = {};
        const prevKeys = Object.keys(prevState.nodeRuntime);
        const nextEntries = Object.entries(initialNodeStatuses);
        let anyRuntimeChanged = prevKeys.length !== nextEntries.length;
        for (const [nid, st] of nextEntries) {
          const prevNode = prevState.nodeRuntime[nid];
          const liveTask = liveTaskByNodeId.get(nid);
          const isActiveStatus = st === 'generating' || st === 'planning' || st === 'queued';
          const sameActiveStatus = Boolean(
            preserveTransientUi && prevNode && isActiveStatus && prevNode.status === st,
          );
          const preserveFailedMessage = Boolean(
            preserveTransientUi &&
              prevNode &&
              st === 'failed' &&
              prevNode.status === 'failed' &&
              prevNode.message,
          );
          const isGracefulLandingNode =
            (st === 'generating' || st === 'queued') &&
            (gracefulLandingNodeIds.has(nid) ||
              Boolean(
                preserveTransientUi &&
                  (prevNode?.status === 'generating' || prevNode?.status === 'queued') &&
                  prevNode.gracefulLanding,
              ));
          const resolvedStage = isActiveStatus
            ? ((sameActiveStatus ? prevNode?.stage : undefined) ?? liveTask?.stage)
            : undefined;
          const resolvedStartedAt = isActiveStatus
            ? ((sameActiveStatus ? prevNode?.startedAt : undefined) ?? liveTask?.startedAt)
            : undefined;
          const resolvedMessage =
            sameActiveStatus && prevNode?.message
              ? prevNode.message
              : isActiveStatus && (liveTask?.statusMessage ?? liveTask?.stage)
                ? (liveTask?.statusMessage ?? liveTask?.stage)
                : preserveFailedMessage && prevNode?.message
                  ? prevNode.message
                  : undefined;
          const candidate: NodeRuntimeInfo = {
            status: st,
            progress:
              st === 'done'
                ? 100
                : st === 'idle' || st === 'failed'
                  ? 0
                  : sameActiveStatus && prevNode
                    ? Math.max(prevNode.progress, 15)
                    : liveTask && typeof liveTask.progress === 'number' && liveTask.progress > 0
                      ? liveTask.progress
                      : 15,
            lockedByAgent: isActiveStatus,
            ...(isGracefulLandingNode ? { gracefulLanding: true } : {}),
            ...(resolvedStage ? { stage: resolvedStage } : {}),
            ...(resolvedStartedAt ? { startedAt: resolvedStartedAt } : {}),
            ...(resolvedMessage ? { message: resolvedMessage } : {}),
          };
          if (prevNode && isNodeRuntimeEqual(prevNode, candidate)) {
            draftNodeRuntime[nid] = prevNode;
          } else {
            draftNodeRuntime[nid] = candidate;
            anyRuntimeChanged = true;
          }
        }
        nodeRuntime = anyRuntimeChanged ? draftNodeRuntime : prevState.nodeRuntime;
      } else if (preserveTransientUi) {
        let nextMap: Record<string, NodeRuntimeInfo> | null = null;
        for (const nid of gracefulLandingNodeIds) {
          const prevNode = prevState.nodeRuntime[nid];
          if (
            prevNode &&
            (prevNode.status === 'generating' || prevNode.status === 'queued') &&
            !prevNode.gracefulLanding
          ) {
            if (!nextMap) nextMap = { ...prevState.nodeRuntime };
            nextMap[nid] = { ...prevNode, gracefulLanding: true };
          }
        }
        nodeRuntime = nextMap ?? prevState.nodeRuntime;
      } else {
        nodeRuntime = {};
      }

      const liveActiveRunsList = preserveTransientUi
        ? activeRunsList.filter((r) => !isRunTerminated(r.id))
        : activeRunsList;
      const primaryActiveRun =
        (snapshot.active_run &&
        isLiveRunStatus(snapshot.active_run.status) &&
        !(preserveTransientUi && isRunTerminated(snapshot.active_run.id))
          ? snapshot.active_run
          : null) ??
        liveActiveRunsList.find((r) => isLiveRunStatus(r.status)) ??
        null;
      const effectiveRunId = primaryActiveRun?.id ?? null;
      const effectiveRunStatus = primaryActiveRun?.status ?? snapshot.latest_run?.status ?? null;

      let composerBanner: ComposerBanner | null = null;
      const approvalRun = liveActiveRunsList.find((r) => r.status === 'waiting_approval');
      const waitGenRun = liveActiveRunsList.find((r) => r.status === 'waiting_generation');
      if (approvalRun) {
        const waitingTasks = taskBoard.filter(
          (t) =>
            (t.awaitingApproval || t.status === 'pending') &&
            (!approvalRun.id || !t.runId || t.runId === approvalRun.id),
        );
        const rawTitles = approvalRun.pending_titles ?? approvalRun.waiting_titles;
        const titles =
          Array.isArray(rawTitles) && rawTitles.length > 0
            ? rawTitles.map(String)
            : waitingTasks.map((w) => w.title);
        composerBanner = {
          kind: 'waiting_approval',
          runId: approvalRun.id,
          titles,
        };
      } else if (waitGenRun) {
        const rawTitles = waitGenRun.pending_titles ?? waitGenRun.waiting_titles;
        const pendingTitles =
          Array.isArray(rawTitles) && rawTitles.length > 0
            ? rawTitles.map(String)
            : taskBoard
                .filter(
                  (t) => t.status === 'running' || t.status === 'pending' || t.status === 'ready',
                )
                .map((t) => t.title);
        composerBanner = {
          kind: 'waiting_generation',
          titles: pendingTitles,
        };
      }
      if (
        preserveTransientUi &&
        composerBanner === null &&
        prevState.composerBanner &&
        prevState.composerBanner.kind !== 'waiting_approval' &&
        prevState.composerBanner.kind !== 'waiting_generation'
      ) {
        if (
          prevState.composerBanner.kind !== 'delivered' ||
          (typeof prevState.composerBanner.expiresAt === 'number' &&
            prevState.composerBanner.expiresAt > Date.now())
        ) {
          composerBanner = prevState.composerBanner;
        }
      }

      const confirmById = new Map<string, AgentConfirmItem>();
      if (Array.isArray(snapshot.pending_confirmations)) {
        for (const rawConf of snapshot.pending_confirmations) {
          const rid = rawConf?.run_id ? String(rawConf.run_id) : '';
          const fallbackTid =
            rawConf?.thread_id ?? (rid ? runIdToThreadId.get(rid) : null) ?? (fallbackThreadId || null);
          const parsed = parseConfirmItem(rawConf, rid, fallbackTid);
          if (parsed) {
            confirmById.set(parsed.requestId, parsed);
          }
        }
      }
      for (const ar of activeRunsList) {
        if (!Array.isArray(ar.pending_confirmations)) continue;
        const arTid = ar.thread_id || runIdToThreadId.get(ar.id) || fallbackThreadId || null;
        for (const rawConf of ar.pending_confirmations) {
          const parsed = parseConfirmItem(rawConf, ar.id, arTid);
          if (parsed && !confirmById.has(parsed.requestId)) {
            confirmById.set(parsed.requestId, parsed);
          }
        }
      }
      const pendingConfirmations = Array.from(confirmById.values());

      const threadContextUsage: Record<string, ThreadContextUsage> = {};
      if (snapshot.thread_context_usage && typeof snapshot.thread_context_usage === 'object') {
        for (const [tid, usage] of Object.entries(snapshot.thread_context_usage)) {
          if (usage && typeof usage === 'object') {
            const lastMeta = latestMetaByThread.get(tid);
            const compactionFallback = latestCompactionByThread.get(tid);
            const parsedUsage = parseThreadContextUsage(usage, undefined, lastMeta);
            if (compactionFallback) {
              if (!parsedUsage.compacted_count && compactionFallback.count > 0) {
                parsedUsage.compacted_count = compactionFallback.count;
              }
              if (!parsedUsage.summary_preview && compactionFallback.summary) {
                parsedUsage.summary_preview = compactionFallback.summary;
              }
            }
            threadContextUsage[tid] = parsedUsage;
          }
        }
      }

      if (!preserveTransientUi) {
        if (runtimeBag.composerBannerTimer !== null && typeof window !== 'undefined') {
          window.clearTimeout(runtimeBag.composerBannerTimer);
          runtimeBag.composerBannerTimer = null;
        }
        if (runtimeBag.memoryBannerTimer !== null && typeof window !== 'undefined') {
          window.clearTimeout(runtimeBag.memoryBannerTimer);
          runtimeBag.memoryBannerTimer = null;
        }
        if (runtimeBag.highlightClearTimer !== null && typeof window !== 'undefined') {
          window.clearTimeout(runtimeBag.highlightClearTimer);
          runtimeBag.highlightClearTimer = null;
        }
        clearCursorFadeTimer();
      }

      if (effectiveRunId && !preserveTransientUi) {
        unmarkRunTerminated(effectiveRunId);
      }

      // In pure-canvas mode (!receptionOpen), automatically restore an unanswered ask_specs
      // or compare_candidates card from the active thread's live stream or latest assistant message.
      let restoredFloatingCard: FloatingAgentReplyState | null = null;
      const canvasSnap = getCanvasStoreState();
      if (canvasSnap && !canvasSnap.receptionOpen) {
        const snapshotThreadIds = new Set((snapshot.threads ?? []).map((th) => th.id));
        const activeTid =
          canvasSnap.activeThreadId && snapshotThreadIds.has(canvasSnap.activeThreadId)
            ? canvasSnap.activeThreadId
            : fallbackThreadId;
        if (activeTid) {
          const hasSteerOnThread = queuedSteers.some((qs) =>
            qs.threadId ? qs.threadId === activeTid : activeTid === fallbackThreadId,
          );
          const liveStreamForThread = streamingByThread[activeTid];
          if (
            liveStreamForThread &&
            !hasSteerOnThread &&
            hasPendingInteractiveAction(liveStreamForThread.clientActions)
          ) {
            restoredFloatingCard = {
              runId: liveStreamForThread.runId || undefined,
              threadId: activeTid,
              content: liveStreamForThread.text || '',
              suggestions: liveStreamForThread.suggestions,
              clientActions: liveStreamForThread.clientActions,
              canRevert: false,
            };
          } else {
            const threadMsgs = messagesByThread[activeTid] ?? [];
            let latestMeaningful: ReceptionMessage | null = null;
            for (let i = threadMsgs.length - 1; i >= 0; i -= 1) {
              const m = threadMsgs[i];
              if (m.role === 'system_compacted' || m.role === 'system_stopped') continue;
              latestMeaningful = m;
              break;
            }
            if (
              latestMeaningful &&
              latestMeaningful.role === 'assistant' &&
              !latestMeaningful.isError &&
              !hasSteerOnThread &&
              hasPendingInteractiveAction(latestMeaningful.clientActions)
            ) {
              restoredFloatingCard = {
                runId: latestMeaningful.runId,
                threadId: activeTid,
                content: latestMeaningful.content || '',
                suggestions: latestMeaningful.suggestions,
                clientActions: latestMeaningful.clientActions,
                canRevert: Boolean(
                  latestMeaningful.runId &&
                    latestMeaningful.changesetSummary &&
                    latestMeaningful.changesetSummary.total > 0,
                ),
                reverted: latestMeaningful.reverted,
                changesetSummary: latestMeaningful.changesetSummary,
              };
            }
          }
        }
      }

      const resolvedFloatingCard =
        restoredFloatingCard ??
        (preserveTransientUi &&
        prevState.floatingAgentCard &&
        prevState.floatingAgentCard.threadId in messagesByThread &&
        !hasPendingInteractiveAction(prevState.floatingAgentCard.clientActions)
          ? prevState.floatingAgentCard
          : null);

      const snapshotStreamId =
        typeof snapshot.latest_stream_id === 'string' && snapshot.latest_stream_id
          ? snapshot.latest_stream_id
          : null;
      runtimeBag.latestStreamId = preserveTransientUi
        ? compareStreamIds(runtimeBag.latestStreamId, snapshotStreamId) >= 0
          ? runtimeBag.latestStreamId
          : snapshotStreamId
        : snapshotStreamId;

      return {
        messagesByThread,
        messagesHasMoreByThread,
        messagesOldestIdByThread,
        ...(!preserveTransientUi ? { loadingOlderMessagesByThread: {} } : {}),
        taskBoard,
        awaitingApprovalNodeIds,
        nodeRuntime,
        activeRunId: effectiveRunId,
        activeRunStatus: effectiveRunStatus,
        activeRunsByThread,
        composerBanner,
        memorySavedBanner: preserveTransientUi ? prevState.memorySavedBanner : null,
        floatingAgentCard: resolvedFloatingCard,
        waitingApprovalMinimized: preserveTransientUi ? prevState.waitingApprovalMinimized : false,
        pendingConfirmations,
        runCostByRunId,
        queuedSteers,
        threadContextUsage,
        flashingNodeIds: preserveTransientUi ? prevState.flashingNodeIds : {},
        agentCursor: preserveTransientUi ? prevState.agentCursor : null,
        activeRunAnnotations: preserveTransientUi ? prevState.activeRunAnnotations : null,
        hoveredAnnotations: preserveTransientUi ? prevState.hoveredAnnotations : null,
        hoveredDraftNodeIds: preserveTransientUi ? prevState.hoveredDraftNodeIds : [],
        viewportSuggestion: preserveTransientUi ? prevState.viewportSuggestion : null,
        viewportFocusRequest: preserveTransientUi ? prevState.viewportFocusRequest : null,
        ...(!preserveTransientUi
          ? {
              confirmingRequestIds: {},
              lastSubmittedPrompt: null,
              pendingByokAction: null,
              spacePanning: false,
              canvasInteractiveLocked: false,
              pointAnchor: null,
              canvasToolMode: 'select' as const,
              fullscreenNodeId: null,
              fullscreenStartEdit: false,
              assetDrawerOpen: false,
              settingsModalOpen: false,
              settingsMemoryScope: null,
              shareModalOpen: false,
              shortcutsModalOpen: false,
              searchModalOpen: false,
              imageStudioNodeId: null,
              videoStudioNodeId: null,
              audioStudioNodeId: null,
              commentsModalOpen: false,
              commentsTargetNodeId: null,
              storyboardOpen: false,
              storyboardInitialNodeIds: [],
              storyboardTimelineNodeId: null,
              timelineRenderJobs: {},
              characterModalOpen: false,
              characterModalDraftFromNodeId: null,
              saveTemplateModalNodeIds: null,
              saveTemplateDefaultName: '',
              localEditingNodeId: null,
              pendingComposerInsertText: null,
              highlightedNodeId: null,
              collaborators: [],
              editingCollabLabelByNodeId: {},
              followingUserId: null,
              spotlightInvite: null,
              activeComposerThreadId: '',
              composerDraftByThread: {},
              composerDraft: '',
              composerRefNodeIds: [],
              composerMentionLinkedNodeIds: [],
              composerStyleRefs: [],
              excludedSelectedIds: [],
              refPickSession: null,
              wireDragSession: null,
            }
          : {}),
      };
    });
    useChatStreamStore.getState().replaceAllStreaming(nextStreamingToCommit);
    if (snapshot.production_bible !== undefined) {
      getCanvasStoreState()?.setServerProductionBible(
        snapshot.production_bible as ProductionBibleData | null,
      );
    }
  },

  resetRuntime: () => {
    clearTerminatedRunIds();
    runtimeBag.pendingLaunchCancellations.clear();
    clearCursorFadeTimer();
    clearCollabExpiryTimer();
    clearAllFlashTimers();
    runtimeBag.lastCollaboratorCurrentUserId = null;
    runtimeBag.latestStreamId = null;
    if (runtimeBag.composerBannerTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(runtimeBag.composerBannerTimer);
      runtimeBag.composerBannerTimer = null;
    }
    if (runtimeBag.memoryBannerTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(runtimeBag.memoryBannerTimer);
      runtimeBag.memoryBannerTimer = null;
    }
    if (runtimeBag.highlightClearTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(runtimeBag.highlightClearTimer);
      runtimeBag.highlightClearTimer = null;
    }
    if (runtimeBag.toastClearTimer !== null && typeof window !== 'undefined') {
      window.clearTimeout(runtimeBag.toastClearTimer);
      runtimeBag.toastClearTimer = null;
    }
    useChatStreamStore.getState().clearAllStreaming();
    set({
      nodeRuntime: {},
      messagesByThread: {},
      messagesHasMoreByThread: {},
      messagesOldestIdByThread: {},
      loadingOlderMessagesByThread: {},
      taskBoard: [],
      awaitingApprovalNodeIds: {},
      activeRunId: null,
      activeRunStatus: null,
      activeRunsByThread: {},
      composerBanner: null,
      memorySavedBanner: null,
      floatingAgentCard: null,
      waitingApprovalMinimized: false,
      lastSubmittedPrompt: null,
      pendingByokAction: null,
      pendingConfirmations: [],
  confirmingRequestIds: {},
      runCostByRunId: {},
      queuedSteers: [],
      threadContextUsage: {},
      flashingNodeIds: {},
      agentCursor: null,
      activeRunAnnotations: null,
      hoveredAnnotations: null,
      hoveredDraftNodeIds: [],
      viewportSuggestion: null,
      viewportFocusRequest: null,
      toastMessage: null,
      pointAnchor: null,
      spacePanning: false,
      canvasInteractiveLocked: false,
      canvasToolMode: 'select',
      fullscreenNodeId: null,
      fullscreenStartEdit: false,
      assetDrawerOpen: false,
      settingsModalOpen: false,
      settingsMemoryScope: null,
      shareModalOpen: false,
      shortcutsModalOpen: false,
      searchModalOpen: false,
      imageStudioNodeId: null,
      videoStudioNodeId: null,
      audioStudioNodeId: null,
      collaborators: [],
      editingCollabLabelByNodeId: {},
      followingUserId: null,
      spotlightInvite: null,
      activeComposerThreadId: '',
      composerDraftByThread: {},
      composerDraft: '',
      composerRefNodeIds: [],
      composerMentionLinkedNodeIds: [],
      composerStyleRefs: [],
      excludedSelectedIds: [],
      refPickSession: null,
      wireDragSession: null,
      storyboardOpen: false,
      storyboardInitialNodeIds: [],
      storyboardTimelineNodeId: null,
      timelineRenderJobs: {},
      commentsModalOpen: false,
      commentsTargetNodeId: null,
      characterModalOpen: false,
      characterModalDraftFromNodeId: null,
      saveTemplateModalNodeIds: null,
      saveTemplateDefaultName: '',
      localEditingNodeId: null,
      pendingComposerInsertText: null,
      highlightedNodeId: null,
    });
  },

  resetRuntimeSession: () => {
    clearTerminatedRunIds();
    runtimeBag.pendingLaunchCancellations.clear();
    get().resetRuntime();
    set({
      providerStatus: {
        loaded: false,
        deepseekEnabled: true,
        arkEnabled: false,
        speechEnabled: false,
        dashscopeEnabled: false,
        dashscopeAudioEnabled: false,
        dashscopeKeyEnabled: false,
        dashscopeWorkspaceEnabled: false,
        minimaxEnabled: false,
        klingEnabled: false,
      },
      pendingByokAction: null,
      canvasToolMode: 'select',
      fullscreenNodeId: null,
      fullscreenStartEdit: false,
      assetDrawerOpen: false,
      settingsModalOpen: false,
      shareModalOpen: false,
      shortcutsModalOpen: false,
      searchModalOpen: false,
      imageStudioNodeId: null,
      videoStudioNodeId: null,
      audioStudioNodeId: null,
      commentsModalOpen: false,
      commentsTargetNodeId: null,
      storyboardOpen: false,
      storyboardInitialNodeIds: [],
      storyboardTimelineNodeId: null,
      timelineRenderJobs: {},
      characterModalOpen: false,
      characterModalDraftFromNodeId: null,
      saveTemplateModalNodeIds: null,
      saveTemplateDefaultName: '',
      localEditingNodeId: null,
      pendingComposerInsertText: null,
      highlightedNodeId: null,
    });
  },
})),
);

registerAgentProviderStatusGetter(() => useRuntimeStore.getState().providerStatus);
