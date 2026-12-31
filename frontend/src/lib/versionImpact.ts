import type { LumenEdge, LumenMediaNode, LumenNode } from '@/types/canvas';
import { isDerivedEdge } from './edgeMetadata';
import { extractRawTimelineSpec, projectReferences, sourceVersion, type ProjectUse } from './timelineReferences';

type Target = { id: string; title: string };
type Project = Target & { revision: number | null; uses: ProjectUse[] };
type Input = Target & { slots: string[] };

// Mirror normalize_edge_slot. A handle (e.g. reference_2) identifies a port,
// not an edge_meta.slot that would be sent to the generation service.
const slots = new Map<string, string>();
for (const [label, names] of [
  ['首帧', 'first_frame start_frame'], ['尾帧', 'last_frame end_frame'],
  ['参考', 'reference ref reference_image'], ['音频驱动', 'audio_drive audio ref_audio reference_audio'],
  ['视频参考', 'video_ref video ref_video reference_video'],
]) {
  for (const name of names.split(' ')) slots.set(name, label);
}

function inputSlot(edge: LumenEdge) {
  const slot = String(edge.data?.slot ?? '').trim().toLowerCase();
  const port = edge.targetHandle;
  const name = !slot || slot === 'none' ? '默认输入' : slots.get(slot);
  if (!name) return null;
  return port && port !== 'target' && port !== slot ? name + ' · ' + port : name;
}

// Older generation settings can name a node without a live wire. Model and
// task rules decide whether to use it. Never infer a binding from a shared
// URL, thumbnail, title or mention in a prompt.
function hasLegacyReference(node: LumenMediaNode, sourceId: string) {
  const p = node.data.params;
  if (!p) return false;
  const matches = (token: unknown) => token === sourceId || token === 'node://' + sourceId;
  return [p.first_frame, p.last_frame, p.first_frame_url, p.last_frame_url, p.reference_video_url].some(matches) ||
    [p.reference_images, p.reference_videos, p.reference_audios].some(list => Array.isArray(list) && list.some(matches));
}

function target(node: LumenMediaNode): Target {
  return { id: node.id, title: node.data.title || '未命名节点' };
}

function mediaIndex(nodes: LumenNode[]) {
  const media = new Map<string, LumenMediaNode>();
  for (const node of nodes) if (node.type === 'mediaNode' && !node.hidden) media.set(node.id, node);
  return media;
}

export function versionImpact(nodes: LumenNode[], edges: LumenEdge[], sourceId: string) {
  const media = mediaIndex(nodes);
  const inputs = new Map<string, Input>();
  const derived = new Map<string, Target & { version: number | null }>();
  const projects = new Map<string, Project>();
  const unknown: (Target & { detail: string })[] = [];
  let wires = 0;
  const rememberOrigin = (node: LumenMediaNode) => {
    const output = node.data.output;
    derived.set(node.id, { ...target(node), version: output?.origin_node_id === sourceId
      ? sourceVersion(output.origin_version) : null });
  };
  for (const node of media.values()) {
    if (node.id === sourceId) continue;
    const output = node.data.output;
    if (output?.origin_node_id === sourceId) rememberOrigin(node);
    const raw = extractRawTimelineSpec(node);
    if (!raw) {
      if (hasLegacyReference(node, sourceId)) unknown.push({ ...target(node), detail: '参数中引用了此节点，实际用途待核' });
      continue;
    }
    const refs = projectReferences(raw);
    const uses = refs.uses.filter(ref => ref.nodeId === sourceId);
    if ((uses.length && refs.incomplete) || refs.unresolved.has(sourceId)) {
      unknown.push({ ...target(node), detail: '工程引用记录不完整' });
    }
    if (uses.length) projects.set(node.id, {
      ...target(node), revision: sourceVersion(raw.revision), uses,
    });
  }
  for (const edge of edges) {
    if (edge.source !== sourceId) continue;
    wires++;
    const node = media.get(edge.target);
    if (!node || edge.target === sourceId) {
      unknown.push({ id: edge.target, title: '连线 ' + wires, detail: node ? '循环指向自身' : '目标未加载或已移除' });
      continue;
    }
    if (isDerivedEdge(edge)) { rememberOrigin(node); continue; }
    const label = target(node);
    if (extractRawTimelineSpec(node)) {
      // A draft creates ordinary edges once. Later edits can add or remove
      // clips without changing them. The current spec governs the edit.
      if (!projects.has(node.id)) unknown.push({ ...label, detail: '仅有工程连线，未找到对应片段' });
      continue;
    }
    const slot = inputSlot(edge);
    if (!slot) { unknown.push({ ...label, detail: '未识别槽位 ' + String(edge.data?.slot) }); continue; }
    const input = inputs.get(node.id) ?? { ...label, slots: [] };
    input.slots.push(slot);
    inputs.set(node.id, input);
  }
  return {
    wires, inputs: [...inputs.values()], projects: [...projects.values()],
    derived: [...derived.values()], unknown,
  };
}

export type VersionImpact = ReturnType<typeof versionImpact>;

// Only build the wider graph on explicit expansion. Each reachable object
// appears once, with one shortest conditional path. Never walk provenance.
export function indirectUses(nodes: LumenNode[], edges: LumenEdge[], sourceId: string, impact: VersionImpact) {
  const media = mediaIndex(nodes);
  const next = new Map<string, Set<string>>();
  const link = (source: string, id: string) => {
    const group = next.get(source) ?? new Set<string>();
    group.add(id);
    next.set(source, group);
  };
  for (const edge of edges) {
    const node = media.get(edge.target);
    if (node && !extractRawTimelineSpec(node) && !isDerivedEdge(edge) && inputSlot(edge)) link(edge.source, node.id);
  }
  for (const node of media.values()) {
    const raw = extractRawTimelineSpec(node);
    if (raw) for (const ref of projectReferences(raw).uses) link(ref.nodeId, node.id);
  }
  const queue = [...impact.inputs, ...impact.projects].map(item => item.id);
  const seen = new Set([sourceId, ...queue]);
  const results: { parent: Target; child: Target }[] = [];
  for (let i = 0; i < queue.length; i++) {
    const node = media.get(queue[i]);
    if (!node) continue;
    for (const id of next.get(node.id) ?? []) {
      if (seen.has(id)) continue;
      const child = media.get(id);
      if (!child) continue;
      seen.add(id);
      queue.push(id);
      results.push({ parent: target(node), child: target(child) });
    }
  }
  return results;
}
