import { observeNode } from '@/api/editBaselines';
import { tryNormalizeNodeModel } from '@/config/models/normalization';
import type {
  ApiEdgeRecord,
  ApiNodeRecord,
  CharacterCardItem,
  LumenEdge,
  LumenEdgeData,
  LumenNode,
  MediaNodeData,
  NodeModality,
  PinColor,
  TextCardColor,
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

export const MODALITY_LABELS: Record<NodeModality, string> = {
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

export function resolveUniqueDefaultTitle(existingNodes: LumenNode[], rawTitle: string): string {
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

export function makeId(prefix: string): string {
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
}

export function parseAspectRatioValue(rawRatio?: unknown): number | null {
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

export function resolveNodeAspectRatioHint(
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

export function resolveAspectAwareTargetDimensions(
  modality: NodeModality,
  aspectHint: number | null,
): { width: number; height: number } {
  if (modality === 'text') {
    return { width: 248, height: 278 };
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

export function edgeExpected(edge: LumenEdge) {
  return {
    source_node_id: edge.source,
    target_node_id: edge.target,
    source_handle: edge.sourceHandle ?? null,
    target_handle: edge.targetHandle ?? null,
    edge_meta: { slot: edge.data?.slot ?? null },
  };
}

export function remapTimelineSpecNodeIds(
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

const VALID_NODE_MODALITIES = new Set<NodeModality>(['text', 'image', 'video', 'audio']);

export function normalizeNodeModality(raw: unknown, fallback: NodeModality = 'text'): NodeModality {
  return typeof raw === 'string' && VALID_NODE_MODALITIES.has(raw as NodeModality)
    ? (raw as NodeModality)
    : fallback;
}

function mapApiNodeToLumen(r: ApiNodeRecord): LumenNode {
  observeNode(r.canvas_id, r);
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
        locked: Boolean(cfg.locked),
        color: (cfg.group_color as string | undefined) ?? 'slate',
        memberNodeIds: Array.isArray(cfg.member_node_ids)
          ? cfg.member_node_ids.map(String)
          : 'member_node_ids' in cfg ? [] : undefined,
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
  // Only legacy records without a member field can claim ungrouped nodes.
  // An empty array means the user explicitly detached the last member.
  const claimed = new Set(mapped.flatMap(n => n.type === 'groupNode' ? n.data.memberNodeIds ?? [] : []));
  for (const nd of mapped) {
    if (nd.type === 'groupNode' && nd.data.memberNodeIds === undefined) {
      const gw = Number(nd.style?.width ?? 560);
      const gh = Number(nd.style?.height ?? 340);
      nd.data.memberNodeIds = mapped
        .filter(
          (m) =>
            m.id !== nd.id &&
            m.type !== 'groupNode' &&
            !claimed.has(m.id) &&
            !m.hidden &&
            m.position.x >= nd.position.x - 20 &&
            m.position.x <= nd.position.x + gw &&
            m.position.y >= nd.position.y - 20 &&
            m.position.y <= nd.position.y + gh,
        )
        .map((m) => m.id);
      for (const id of nd.data.memberNodeIds) claimed.add(id);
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
