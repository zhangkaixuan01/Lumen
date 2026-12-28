import type { MediaQualityTier } from '@/config/agentPreferences';
import { resolveSmartDefaultNodeModel } from '@/config/models/selection';
import type { CanvasStoreState } from '@/store/canvasState';
import type { RuntimeStoreState } from '@/store/runtimeState';
import type { LumenMediaNode, MediaNodeData } from '@/types/canvas';

type Canvas = Pick<CanvasStoreState, 'nodes' | 'edges' | 'canvasSettings'>;
type Runtime = Pick<
  RuntimeStoreState,
  'nodeRuntime' | 'awaitingApprovalNodeIds' | 'providerStatus' | 'localEditingNodeId' |
  'editingCollabLabelByNodeId' | 'composerRefNodeIds' | 'composerMentionLinkedNodeIds' | 'composerDraftByThread' | 'activeComposerThreadId'
>;
const reasons = ['empty', 'failed', 'skipped', 'planned', 'orphan'] as const;
type DraftReason = (typeof reasons)[number];

export interface DraftCandidate {
  id: string;
  title: string;
  modality: MediaNodeData['modality'];
  reason: DraftReason;
  reasonLabel: string;
  group?: string;
  data: MediaNodeData;
}

function extractTimelineReferencedNodeIds(spec: Record<string, unknown>): string[] {
  const refs: string[] = [];
  const collectList = (arr: unknown) => {
    if (!Array.isArray(arr)) return;
    for (const item of arr) {
      if (item && typeof item === 'object') {
        const nid = (item as Record<string, unknown>).node_id;
        if (typeof nid === 'string' && nid.trim()) refs.push(nid.trim());
      }
    }
  };
  collectList(spec.video_clips);
  collectList(spec.voice_clips);
  collectList(spec.sfx_clips);
  if (spec.bgm && typeof spec.bgm === 'object') {
    const nid = (spec.bgm as Record<string, unknown>).node_id;
    if (typeof nid === 'string' && nid.trim()) refs.push(nid.trim());
  }
  if (spec.subtitle && typeof spec.subtitle === 'object') {
    const sid = (spec.subtitle as Record<string, unknown>).source_node_id;
    if (typeof sid === 'string' && sid.trim()) refs.push(sid.trim());
  }
  return refs;
}

function normalizeDraftBaseTitle(rawTitle?: string): string {
  let clean = (rawTitle || '').trim();
  if (!clean || clean === '未命名节点') return '';
  for (let i = 0; i < 4; i += 1) {
    const next = clean
      .replace(/(?:[_\s·-]+)?(?:_副本|\(副本\)|（副本）)$/i, '')
      .replace(/(?:[_\s·-]+)?(?:\(\d+\)|（\d+）)$/i, '')
      .replace(/(?:_v\d+|\s*·\s*v\d+|\s+v\d+|v\d+)$/i, '')
      .trim();
    if (next === clean) break;
    clean = next;
  }
  return clean.toLowerCase();
}

const defaultDraftTitles = {
  image: /^(?:图片|Image)(?: [1-9]\d*)?$/,
  video: /^(?:视频|Video)(?: [1-9]\d*)?$/,
  audio: /^(?:音频|Audio)(?: [1-9]\d*)?$/,
  text: /^(?:文本|Text)(?: [1-9]\d*)?$/,
};

// The factory adds a numbered title and may select a provider automatically.
// Anything we cannot identify as a default must be explicitly selected.
function hasDraftContent(data: MediaNodeData, defaultModel: string) {
  return Boolean(
    data.prompt?.trim() ||
      (data.title?.trim() && !defaultDraftTitles[data.modality].test(data.title.trim())) ||
      (data.model && data.model !== defaultModel) ||
      data.agentName ||
      (data.cardColor && data.cardColor !== 'default') ||
      Object.keys(data.params ?? {}).length ||
      Object.keys(data.output ?? {}).length,
  );
}

export function collectDraftCandidates(
  { nodes, edges, canvasSettings }: Canvas,
  runtime: Runtime,
  tier: MediaQualityTier,
) {
  const { nodeRuntime, awaitingApprovalNodeIds, providerStatus } = runtime;
  const referenced = new Set([...runtime.composerRefNodeIds, ...runtime.composerMentionLinkedNodeIds]);
  for (const [id, draft] of Object.entries(runtime.composerDraftByThread)) {
    if (id === runtime.activeComposerThreadId) continue;
    for (const id of draft.refNodeIds) referenced.add(id);
    for (const id of draft.mentionLinkedNodeIds) referenced.add(id);
  }
  const media = nodes.filter((n): n is LumenMediaNode => n.type === 'mediaNode');
  const visible = media.filter((n) => !n.hidden);
  const incoming = new Map<string, string[]>();
  const outgoing = new Set<string>();
  for (const e of edges) {
    outgoing.add(e.source);
    const parents = incoming.get(e.target) ?? [];
    parents.push(e.source);
    incoming.set(e.target, parents);
  }

  // Follow every timeline, including hidden, draft and audio-only projects.
  // The referenced nodes may not be connected by a visible canvas edge.
  const protectedIds = new Set<string>();
  const stack: string[] = [];
  const grouped = new Map<string, string>();
  const groups = new Map<string, string>();
  for (const n of nodes) {
    if (n.type === 'groupNode') {
      groups.set(n.id, n.data.title);
      for (const id of n.data.memberNodeIds ?? []) {
        grouped.set(id, n.data.title);
        if (referenced.has(n.id)) referenced.add(id);
      }
      continue;
    }
    const output = n.data.output as Record<string, unknown> | undefined;
    for (const spec of [n.data.timelineSpec, n.data.params?.timeline_spec, output?.timeline_spec]) {
      if (!spec || typeof spec !== 'object') continue;
      stack.push(n.id, ...extractTimelineReferencedNodeIds(spec as Record<string, unknown>));
    }
  }
  while (stack.length) {
    const id = stack.pop()!;
    if (protectedIds.has(id)) continue;
    protectedIds.add(id);
    for (const parent of incoming.get(id) ?? []) stack.push(parent);
  }
  const hasTimeline = protectedIds.size > 0;
  const commented = new Set((canvasSettings.comments ?? []).map((c) => c.node_id));
  const usedTitles = new Set<string>();
  const usedSources = new Set<string>();
  if (hasTimeline) {
    for (const n of media) {
      if (!protectedIds.has(n.id) && !outgoing.has(n.id)) continue;
      const title = normalizeDraftBaseTitle(n.data.title);
      if (title) usedTitles.add(n.data.modality + ':' + title);
      for (const src of incoming.get(n.id) ?? []) usedSources.add(n.data.modality + ':' + src);
    }
  }
  const candidates: DraftCandidate[] = [];
  for (const n of visible) {
    const { id, data } = n;
    const rt = nodeRuntime[id];
    const out = data.output;
    if (
      protectedIds.has(id) || commented.has(id) || referenced.has(id) || (n.parentId && referenced.has(n.parentId)) ||
      runtime.localEditingNodeId === id || runtime.editingCollabLabelByNodeId[id] ||
      data.locked || data.pinColors?.length || data.pinColor ||
      data.params?.is_uploaded || data.params?.source === 'upload' || out?.is_uploaded || out?.source === 'upload' ||
      rt?.status === 'generating' || rt?.status === 'queued' || rt?.status === 'planning' ||
      rt?.status === 'needs_review' || awaitingApprovalNodeIds[id] || rt?.lockedByAgent || rt?.gracefulLanding
    ) continue;

    const { modality } = data;
    const title = data.title || '未命名节点';
    const add = (reason: DraftReason, reasonLabel: string) =>
      candidates.push({ id, data, title, modality, reason, reasonLabel,
        group: (n.parentId && groups.get(n.parentId)) || grouped.get(id),
      });
    const parents = incoming.get(id) ?? [];
    const hasOutput = Boolean(
      out?.url || out?.thumbnail_url || out?.asset_id ||
      (typeof out?.text === 'string' && out.text.trim()) ||
      (typeof out?.transcript === 'string' && out.transcript.trim()) ||
      out?.versions?.length || out?.versions_count || out?.active_version_id || out?.active_version ||
      rt?.status === 'done',
    );

    if (hasOutput) {
      if (outgoing.has(id) || visible.length <= 1) continue;
      const sibling = hasTimeline && (
        usedTitles.has(modality + ':' + normalizeDraftBaseTitle(data.title)) ||
        parents.some((src) => usedSources.has(modality + ':' + src))
      );
      if (sibling || !parents.length) add('orphan', sibling ? '未引用旧版' : '未引用');
    } else if (rt?.status === 'failed' || out?.error) {
      add('failed', '失败可重试');
    } else if (rt?.lastSkipReason || data.last_skip_reason || data.params?.last_skip_reason || rt?.message?.includes('跳过')) {
      add('skipped', '已跳过');
    } else if (
      parents.length || outgoing.has(id) || grouped.has(id) || n.parentId ||
      hasDraftContent(data, resolveSmartDefaultNodeModel(modality, providerStatus, tier))
    ) {
      add('planned', '待生成');
    } else {
      add('empty', '空白');
    }
  }
  candidates.sort((a, b) => reasons.indexOf(a.reason) - reasons.indexOf(b.reason));
  return { totalMediaCount: visible.length, candidates };
}

export function selectedDrafts(candidates: DraftCandidate[], selection: DraftCandidate[]) {
  const byId = new Map(selection.map((c) => [c.id, c]));
  return candidates.filter((c) => {
    const prev = byId.get(c.id);
    return prev?.reason === c.reason && prev.data === c.data;
  });
}

export function previewDraftRemoval({ nodes, edges }: Canvas, items: DraftCandidate[]) {
  const ids = new Set(items.map((c) => c.id));
  const titles = new Map(nodes.map((n) => [n.id, n.data.title]));
  // Removing a member also changes the group's persisted member list, even
  // when the media node itself and all its incoming edges are unchanged.
  const groups = nodes.flatMap((n) => n.type === 'groupNode' && n.data.memberNodeIds?.some((id) => ids.has(id))
    ? [{ id: n.id, data: n.data }]
    : []);
  const removedEdges = edges.filter((e) => ids.has(e.source) || ids.has(e.target));
  const links = removedEdges.map((e) => (titles.get(e.source) || e.source) + ' → ' + (titles.get(e.target) || e.target));
  return {
    items,
    groups,
    edges: removedEdges,
    links,
  };
}
