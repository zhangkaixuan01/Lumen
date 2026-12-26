import { fetchCanvasDetail } from '@/api/workspace';
import { useCanvasStore } from '@/store/useCanvasStore';

// Clip responses contain IDs. Do not replay a stale full snapshot on top of
// concurrent changes. SSE may already have delivered some or all of the nodes.
export async function syncClipResults(op: { current: () => unknown; signal?: AbortSignal }, ids: string[]) {
  if (!op.current()) return false;
  const canvasId = useCanvasStore.getState().activeCanvasId;
  if (!canvasId || !ids.length) return true;
  const detail = await fetchCanvasDetail(canvasId, op.signal).catch(() => undefined);
  // The clip was already created. Leave delivery to SSE on a read failure.
  if (!detail) return Boolean(op.current());
  if (!op.current() || detail.id !== canvasId) return false;
  const state = useCanvasStore.getState();
  const created = new Set(ids);
  const existing = new Set(state.nodes.map((node) => node.id));
  const existingEdges = new Set(state.edges.map((edge) => edge.id));
  const nodes = (detail.nodes ?? []).filter((n) => created.has(n.id) && !existing.has(n.id));
  for (const node of nodes) existing.add(node.id);
  const edges = (detail.edges ?? []).filter((e) =>
    !existingEdges.has(e.id) && created.has(e.target_node_id) &&
    existing.has(e.source_node_id) && existing.has(e.target_node_id),
  );
  state.upsertServerNodesAndEdges(
    nodes as unknown as Record<string, unknown>[],
    edges as unknown as Record<string, unknown>[],
  );
  return Boolean(op.current());
}
