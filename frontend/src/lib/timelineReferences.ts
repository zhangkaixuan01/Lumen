import type { LumenNode } from '@/types/canvas';

export function extractRawTimelineSpec(node: LumenNode | undefined) {
  if (node?.type !== 'mediaNode') return null;
  const spec = node.data.timelineSpec && typeof node.data.timelineSpec === 'object'
    ? node.data.timelineSpec : node.data.params?.timeline_spec;
  return spec && typeof spec === 'object' ? spec as Record<string, unknown> : null;
}

export type MediaTrack = 'video' | 'voice' | 'sfx' | 'bgm';
export type ProjectUse = {
  kind: MediaTrack;
  index: number;
  clipId: string | null;
  version: number | null;
  title: string;
  nodeId: string;
};
export type ProjectFocus = ProjectUse & { projectId: string; revision: number | null };

export function sourceVersion(raw: unknown) {
  return typeof raw === 'number' && Number.isSafeInteger(raw) && raw > 0 ? raw : null;
}

export function trackLabel(kind: MediaTrack, index: number) {
  if (kind === 'bgm') return 'A3 配乐';
  return ({ video: 'V1 镜头', voice: 'A1 配音', sfx: 'A2 音效' })[kind] + ' ' + (index + 1);
}

// Read saved identities before editor defaults can invent clip IDs for legacy records.
// Built-in effects are catalog references even if an old node_id is still present.
export function projectReferences(raw: Record<string, unknown>) {
  const uses: ProjectUse[] = [];
  const unresolved = new Set<string>();
  const seen = new Set<string>();
  const ambiguous = new Set<string>();
  let incomplete = !Array.isArray(raw.video_clips);
  function read(kind: MediaTrack, value: unknown, index: number) {
    const item = value as Record<string, unknown> | null;
    if (!item || typeof item !== 'object') { incomplete = true; return; }
    const clipId = kind === 'bgm' ? 'bgm' : typeof item.clip_id === 'string' && item.clip_id.trim() ? item.clip_id : null;
    if (clipId) {
      if (seen.has(clipId)) ambiguous.add(clipId);
      seen.add(clipId);
    }
    if (kind === 'sfx' || kind === 'bgm') {
      if (item.source_type === 'builtin_sfx') return;
      if (item.source_type !== 'canvas_node' && !(kind === 'bgm' && item.source_type == null)) {
        incomplete = true;
        if (typeof item.node_id === 'string') unresolved.add(item.node_id);
        return;
      }
    }
    if (typeof item.node_id !== 'string' || !item.node_id) { incomplete = true; return; }
    uses.push({
      kind, index, nodeId: item.node_id, version: sourceVersion(item.source_version),
      clipId,
      title: typeof item.title === 'string' ? item.title : '',
    });
  }
  for (const kind of ['video', 'voice', 'sfx'] as const) {
    const items = raw[kind + '_clips'];
    if (Array.isArray(items)) items.forEach((item, i) => read(kind, item, i));
    else if (items != null) incomplete = true;
  }
  if (raw.bgm != null) read('bgm', raw.bgm, 0);
  for (const use of uses) {
    if (!use.clipId || ambiguous.has(use.clipId)) {
      use.clipId = null;
      incomplete = true;
    }
  }
  return { uses, incomplete, unresolved };
}
