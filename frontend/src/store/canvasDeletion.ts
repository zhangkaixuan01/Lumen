import { isDerivedEdge } from '@/lib/edgeMetadata';
import type { DeletionBaseline, LumenEdge, LumenNode } from '@/types/canvas';

type Graph = { nodes: LumenNode[]; edges: LumenEdge[] };
export type RemovalIntent = 'delete' | 'cleanup' | 'ungroup' | 'confirmed';
// Capture the graph the editor actually saw. Never refresh this baseline from
// a later write receipt: another collaborator may have changed untouched fields.
export function deletionBaseline(
  graph: Graph, ids: string[], purpose: DeletionBaseline['purpose'],
): DeletionBaseline {
  const targets = new Set(ids);
  const nodes: DeletionBaseline['nodes'] = Object.create(null);
  const groups: DeletionBaseline['groups'] = Object.create(null);
  const edges: DeletionBaseline['edges'] = Object.create(null);
  for (const node of graph.nodes) {
    if (node.type === 'groupNode') {
      const members = node.data.memberNodeIds ?? [];
      if (targets.has(node.id) || members.some(id => targets.has(id))) groups[node.id] = members;
      if (targets.has(node.id)) nodes[node.id] = { title: node.data.title };
      continue;
    }
    if (!targets.has(node.id)) continue;
    const d = node.data;
    const out = d.output;
    nodes[node.id] = {
      title: d.title,
      execution_mode: d.executionMode,
      config: {
        prompt: d.prompt ?? '',
        pin_colors: d.pinColors ?? (d.pinColor ? [d.pinColor] : []),
        ...(purpose !== 'delete' ? {
          params: d.params ?? {},
          model: d.model ?? null,
          card_color: d.cardColor ?? 'default',
          agent_name: d.agentName ?? null,
          agent_color: d.agentColor ?? null,
          agent_role: d.agentRole ?? null,
        } : {}),
      },
      timeline_revision: d.timelineSpec?.revision ?? 0,
      // Bootstrap may carry just the active entry of a larger version history.
      output: {
        url: out?.url || '',
        asset_id: out?.asset_id || '',
        text: out?.text || '',
        transcript: out?.transcript || '',
        thumbnail_url: out?.url || out?.asset_id ? '' : out?.thumbnail_url || '',
        active_version: out?.active_version ?? null,
        active_version_id: out?.active_version_id || null,
        versions_count: Math.max(out?.versions_count ?? 0, out?.versions?.length ?? 0),
      },
    };
  }
  for (const edge of graph.edges) {
    if (targets.has(edge.source) || targets.has(edge.target)) {
      edges[edge.id] = [edge.source, edge.target, edge.data?.slot || null];
    }
  }
  return { purpose, nodes, groups, edges };
}

export function deletionQueueIds(expected: DeletionBaseline) {
  const ids = new Set([...Object.keys(expected.nodes), ...Object.keys(expected.groups)]);
  for (const [source, target] of Object.values(expected.edges)) {
    ids.add(source);
    ids.add(target);
  }
  return [...ids];
}

// Server deletion and restore atomically manage frame bindings. Avoid a second
// stale params PATCH when the history delta only reflects that same cascade.
export function cascadeFrameChanges(before: Graph, after: Graph, created: string[], removed: string[]) {
  const changed = new Map<string, Set<string>>();
  for (const [graph, ids] of [[before, removed], [after, created]] as const) {
    if (!ids.length) continue;
    const sources = new Set(ids);
    for (const edge of graph.edges) {
      const slot = edge.data?.slot;
      if (isDerivedEdge(edge) || !sources.has(edge.source) || (slot !== 'first_frame' && slot !== 'last_frame')) continue;
      const keys = changed.get(edge.target) ?? new Set<string>();
      keys.add(slot + '_url');
      changed.set(edge.target, keys);
    }
  }
  return changed;
}

// For a mixed deletion, the server transaction has already detached/restored
// the slots belonging to deleted nodes when the standalone edge patch runs.
export function afterFrameCascade(
  before: Record<string, unknown> | undefined,
  after: Record<string, unknown> | undefined,
  keys?: Set<string>,
) {
  const expected = { ...before };
  for (const key of keys ?? []) {
    if (after && key in after) expected[key] = after[key];
    else delete expected[key];
  }
  return expected;
}
