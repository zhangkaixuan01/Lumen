import type { CanvasEventPayload, CanvasSummary, LumenEdge, LumenNode } from '@/types/canvas';

export function recordsWithId(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? value.filter(record =>
    record && typeof record === 'object' && typeof record.id === 'string' && record.id) : [];
}

interface Graph {
  nodes: LumenNode[];
  edges: LumenEdge[];
  hasPendingNodeMutation(id: string): boolean;
}

// A write may already have settled by the time bootstrap resolves. Remember both
// the outstanding writes and the immutable records at the start of the request.
export function captureSnapshotGuard(before: Graph, writes: ReadonlySet<string>) {
  // Optimistically deleted nodes are already absent from before.nodes.
  const blockedNodes = new Set<string>();
  const blockedEdges = new Set<string>();
  const events = new Set<string>();

  function observe({ type, data, node_id }: CanvasEventPayload) {
    events.add(type);
    if (node_id) blockedNodes.add(node_id);
    if (type === 'canvas.patch') {
      for (const n of recordsWithId(data.nodes)) blockedNodes.add(String(n.id));
      for (const e of recordsWithId(data.edges)) blockedEdges.add(String(e.id));
    } else if (type === 'canvas.remove') {
      for (const n of recordsWithId(data.nodes)) blockedNodes.add(String(n.id));
      if (Array.isArray(data.node_ids)) for (const id of data.node_ids) blockedNodes.add(String(id));
      if (Array.isArray(data.edge_ids)) for (const id of data.edge_ids) blockedEdges.add(String(id));
    }
  }

  function select(detail: CanvasSummary, current: Graph, streamAdvanced: boolean) {
    const oldNodes = new Map(before.nodes.map(n => [n.id, n]));
    const oldEdges = new Map(before.edges.map(e => [e.id, e]));
    for (const n of current.nodes) {
      const prev = oldNodes.get(n.id);
      if (!prev || prev.data !== n.data || prev.position !== n.position ||
          prev.parentId !== n.parentId || prev.width !== n.width || prev.height !== n.height) {
        blockedNodes.add(n.id);
      }
      oldNodes.delete(n.id);
    }
    for (const id of oldNodes.keys()) blockedNodes.add(id);
    for (const e of current.edges) {
      const prev = oldEdges.get(e.id);
      if (!prev || prev.data !== e.data || prev.source !== e.source || prev.target !== e.target) {
        blockedEdges.add(e.id);
        // Removing an endpoint would also remove this new or reassigned edge.
        blockedNodes.add(e.source);
        blockedNodes.add(e.target);
      }
      oldEdges.delete(e.id);
    }
    for (const id of oldEdges.keys()) blockedEdges.add(id);

    const concurrent = streamAdvanced || [...events].some(type =>
      /^(node|agent|reception|run|task|thread)\./.test(type) ||
      type === 'canvas.patch' || type === 'canvas.remove');
    const skippedWrites = new Set<string>();
    const safe = (id: string) => {
      if (writes.has(id) || current.hasPendingNodeMutation(id)) {
        skippedWrites.add(id);
        return false;
      }
      return !blockedNodes.has(id);
    };
    const safeEdge = (id: string, source: string, target: string) =>
      !blockedEdges.has(id) && safe(source) && safe(target);
    const nodes = detail.nodes ?? [];
    const edges = detail.edges ?? [];
    const serverNodes = new Set(nodes.map(n => n.id));
    const serverEdges = new Set(edges.map(e => e.id));
    return {
      concurrent, skippedWrites,
      nodes: nodes.filter(n => safe(n.id)),
      edges: edges.filter(e => safeEdge(e.id, e.source_node_id, e.target_node_id)),
      removeNodes: concurrent ? [] : current.nodes
        .filter(n => !serverNodes.has(n.id) && safe(n.id)).map(n => n.id),
      removeEdges: concurrent ? [] : current.edges
        .filter(e => !serverEdges.has(e.id) && safeEdge(e.id, e.source, e.target)).map(e => e.id),
    };
  }

  return { observe, select, saw: (type: string) => events.has(type) };
}
