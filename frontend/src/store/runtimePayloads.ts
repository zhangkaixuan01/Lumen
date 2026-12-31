import { deliveryMetadata } from '@/lib/delivery';
import { normalizePairedStyleIdsAndTitles } from './styleReferences';
import type { RuntimeSnapshotResponse } from '@/lib/api';
import {
  type AgentChangesetSummary,
  type AgentCostBasis,
  type GenerationOutcomes,
  type AgentClientAction,
  type AgentConfirmDisplayItem,
  type AgentConfirmItem,
  type AgentConfirmKind,
  type AgentCostBreakdown,
  type AgentCostState,
  type AgentStepItem,
  type CompactionMeta,
  type CreativeSpecOption,
  type CreativeSpecQuestion,
  DEFAULT_CONTEXT_WINDOW,
  DEFAULT_LIMIT_TOKENS,
  DEFAULT_PRECOMPACT_TOKENS,
  type EntityLinkItem,
  type MessageAttachmentItem,
  type ReceptionMessage,
  type ThreadContextUsage,
} from '@/types/canvas';

/* ==========================================================================
   Null-safe payload parsers (shared by hydrateFromSnapshot & useCanvasStream)
   ========================================================================== */

export function parseGenerationOutcomes(raw: unknown): GenerationOutcomes | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const counts: GenerationOutcomes = {};
  for (const key of ['completed', 'failed', 'cancelled', 'skipped', 'pending'] as const) {
    const value = (raw as Record<string, unknown>)[key];
    if (typeof value === 'number' && Number.isSafeInteger(value) && value > 0) counts[key] = value;
  }
  return Object.keys(counts).length ? counts : undefined;
}

export function parseCostBasis(raw: unknown): AgentCostBasis | undefined {
  return raw === 'exact_usage' || raw === 'pending' || raw === 'estimated' || raw === 'unpriced'
    ? raw : undefined;
}

export function parseRevertSummary(raw: unknown): import('@/types/canvas').RevertSummary | undefined {
  if (!raw || typeof raw !== 'object') return;
  const item = raw as Record<string, unknown>;
  if (typeof item.restored !== 'number' || typeof item.skipped !== 'number' || !Array.isArray(item.retained)) return;
  return {
    restored: item.restored, skipped: item.skipped,
    retained: item.retained.filter(v => v && typeof v.title === 'string' && typeof v.reason === 'string'),
  };
}

function parseNodeVersions(raw: unknown) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return;
  const entries = Object.entries(raw).filter(([id, n]) => id && Number.isSafeInteger(n) && n > 0);
  return entries.length ? Object.fromEntries(entries) : undefined;
}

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
  const computedTotal = created + updated + deleted + connected + grouped + layout + generated + (Number(r.moved) || 0);
  const total = typeof r.total === 'number' ? r.total : computedTotal;
  return {
    ...(Array.isArray(r.changed_node_ids) ? {
      changed_node_ids: [...new Set(r.changed_node_ids.filter((id): id is string => typeof id === 'string' && !!id))],
    } : {}),
    ...(r.changed_node_versions ? { changed_node_versions: parseNodeVersions(r.changed_node_versions) } : {}),
    ...(typeof r.discussion_updates === 'number' && r.discussion_updates > 0 ? { discussion_updates: r.discussion_updates } : {}),
    ...(typeof r.outside_group === 'number' && r.outside_group > 0 ? { outside_group: r.outside_group } : {}),
    ...(typeof r.moved === 'number' ? { moved: r.moved } : {}),
    ...(typeof r.content === 'number' ? { content: r.content } : {}),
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
    rawStatus === 'running' || rawStatus === 'done' || rawStatus === 'error' ? rawStatus : 'done';
  const rawTool = typeof r.tool === 'string' && r.tool.trim() ? r.tool.trim() : undefined;
  return {
    ...(typeof r.step === 'number' && Number.isSafeInteger(r.step)
      ? { step: r.step } : { step: fallbackStep, unnumbered: true }),
    ...(typeof r.attempt === 'number' ? { attempt: r.attempt } : {}),
    ...(typeof r.event_id === 'string' ? { eventId: r.event_id } : {}),
    ...(typeof r.timestamp === 'string' && Number.isFinite(Date.parse(r.timestamp))
      ? { at: Date.parse(r.timestamp) } : {}),
    ...(rawTool ? { tool: rawTool } : {}),
    summary: String(r.summary ?? r.tool ?? '执行操作'),
    nodeIds: rawNodeIds.map(String),
    ...(r.node_titles && typeof r.node_titles === 'object' ? {
      nodeTitles: Object.fromEntries(Object.entries(r.node_titles).filter(([, title]) => typeof title === 'string')),
    } : {}),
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
    typeof rawDeleteScope === 'string' && rawDeleteScope.trim() ? rawDeleteScope.trim() : undefined;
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
    ...(r.node_titles && typeof r.node_titles === 'object' ? {
      nodeTitles: Object.fromEntries(Object.entries(r.node_titles).filter(([, title]) => typeof title === 'string')),
    } : {}),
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

// Settlement and the final message travel separately. Merge the same confirmed
// writes into both receipt surfaces, regardless of which event arrives first.
export function withSettledTargets(summary?: AgentChangesetSummary, cost?: AgentCostState) {
  if (!summary || !cost?.reconciled || (!cost.settledNodeIds?.length && !cost.settledNodeVersions)) return summary;
  const ids = new Set([...(summary.changed_node_ids ?? []), ...(cost.settledNodeIds ?? [])]);
  const versions = { ...summary.changed_node_versions };
  for (const [id, version] of Object.entries(cost.settledNodeVersions ?? {})) {
    if (ids.has(id)) versions[id] = version;
  }
  return {
    ...summary, changed_node_ids: [...ids],
    ...(Object.keys(versions).length ? { changed_node_versions: versions } : {}),
  };
}

export function withReconciledCost(message: ReceptionMessage, cost?: AgentCostState): ReceptionMessage {
  if (!cost?.reconciled || (cost.replyId && cost.replyId !== message.id)) return message;
  return {
    ...message,
    costCny: cost.spentCny,
    costBreakdown: cost.breakdown,
    costBasis: cost.costBasis,
    generationOutcomes: cost.generationOutcomes ?? message.generationOutcomes,
    changesetSummary: withSettledTargets(message.changesetSummary, cost),
    ...(message.role === 'system_stopped' && cost.settledNodeIds?.length && {
      selectedNodeIds: [...new Set([...(message.selectedNodeIds ?? []), ...cost.settledNodeIds])],
    }),
    budgetCny: cost.budgetCny,
    hasUnpriced: cost.hasUnpriced,
  };
}

export function stopCostFields(data: Record<string, unknown>): Partial<ReceptionMessage> {
  if (typeof data.cost_cny !== 'number' || !Number.isFinite(data.cost_cny)) return {};
  return {
    costCny: data.cost_cny, costBasis: parseCostBasis(data.cost_basis),
    costBreakdown: parseCostBreakdown(data.cost_breakdown), hasUnpriced: Boolean(data.has_unpriced),
    generationOutcomes: parseGenerationOutcomes(data.generation_outcomes),
  };
}

export function parseCostState(raw: unknown): AgentCostState | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const spent = Number(r.spent_cny ?? r.spentCny ?? 0) || 0;
  const reserved = Number(r.reserved_cny ?? r.reservedCny);
  const budgetRaw = r.budget_cny ?? r.budgetCny;
  const budget = typeof budgetRaw === 'number' ? budgetRaw : null;
  return {
    spentCny: spent,
    ...(Number.isFinite(reserved) && reserved > 0 ? { reservedCny: reserved } : {}),
    costBasis: parseCostBasis(r.cost_basis ?? r.costBasis),
    ...(r.reconciled === true ? {
      reconciled: true,
      settledNodeIds: Array.isArray(r.settled_node_ids)
        ? r.settled_node_ids.filter((id): id is string => typeof id === 'string' && !!id) : undefined,
      settledNodeVersions: parseNodeVersions(r.settled_node_versions),
      replyId: typeof r.reply_id === 'string' ? r.reply_id : undefined,
      generationOutcomes: parseGenerationOutcomes(r.generation_outcomes),
    } : {}),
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
      question: typeof q.question === 'string' && q.question.trim() ? q.question.trim() : undefined,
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
            ? '作品交付'
            : action === 'compare_candidates'
              ? '方案比稿选片'
              : '查看节点预览';
  return {
    action,
    nodeIds: rawNodeIds ? rawNodeIds.map(String) : undefined,
    ...(action === 'present_deliverables' || action === 'download_zip' || action === 'compare_candidates'
      ? deliveryMetadata(r, (rawNodeIds ?? []).map(String)) : {}),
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
  if (act.action === 'download_zip') return JSON.stringify([act.action, act.nodeIds ?? []]);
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
  const replaces = (entry: AgentClientAction) => {
    if (entry.action !== incoming.action) return false;
    if (clientActionDedupeKey(entry) === incomingKey) return true;
    const sameSeries = incoming.action === 'compare_candidates' ||
      (incoming.action === 'present_deliverables' && entry.label.trim() === incoming.label.trim());
    return sameSeries && isNodeIdSubset(entry.nodeIds, incoming.nodeIds);
  };
  const first = existing.findIndex(replaces);
  if (first < 0) return [...existing, incoming];
  return [...existing.slice(0, first), incoming, ...existing.slice(first + 1).filter(entry => !replaces(entry))];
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
  const systemTokens = typeof r.system_tokens === 'number' ? r.system_tokens : prev?.system_tokens;
  const toolsTokens = typeof r.tools_tokens === 'number' ? r.tools_tokens : prev?.tools_tokens;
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
  const meta = (
    m.metadata_json && typeof m.metadata_json === 'object' ? m.metadata_json : {}
  ) as Record<string, unknown>;
  const rawSelIds = Array.isArray(meta.selected_node_ids)
    ? (meta.selected_node_ids as string[]).map(String).filter(Boolean)
    : undefined;
  const rawFocusedIds = Array.isArray(meta.focused_node_ids)
    ? (meta.focused_node_ids as string[]).map(String).filter(Boolean)
    : undefined;
  const parsedAttachments = parseMessageAttachments(
    Array.isArray(m.attachments) && m.attachments.length > 0 ? m.attachments : meta.attachments,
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
    ? meta.annotations.filter((a): a is Record<string, unknown> =>
        Boolean(a && typeof a === 'object'),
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
  const isNonFatalStopCode = errorCode === 'step_limit_reached' || errorCode === 'loop_breaker';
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
    ...(m.sender_role === 'user' && typeof meta.retry_of_run_id === 'string' ? { retryOf: meta.retry_of_run_id } : {}),
    isOptimistic: false,
    ...(isStreaming ? { streaming: true } : meta.streaming ? { streaming: false } : {}),
    isError: isErr || undefined,
    selectedNodeIds: mergedSelIds,
    ...(rawFocusedIds && rawFocusedIds.length > 0 ? { focusedNodeIds: rawFocusedIds } : {}),
    attachments: parsedAttachments,
    pointAnchor,
    rawAnnotations:
      rawAnnotationItems && rawAnnotationItems.length > 0 ? rawAnnotationItems : undefined,
    ...(meta.turn_binding && typeof meta.turn_binding === 'object'
      ? { turnBinding: meta.turn_binding as import('@/types/canvas').TurnBinding } : {}),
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
    revertSummary: parseRevertSummary(meta.revert_summary),
    generationOutcomes: parseGenerationOutcomes(meta.generation_outcomes),
    costBasis: parseCostBasis(meta.cost_basis),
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
