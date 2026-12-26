import { updateCanvasEdgeApi } from '@/api/canvasElements';
import { isDerivedEdge } from '@/lib/edgeMetadata';
import { canEditMediaNode } from '@/lib/mediaNodeRules';
import { edgeExpected } from '@/store/canvasMapping';
import { enqueueNodeMutation, runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, LumenMediaNode } from '@/types/canvas';
import { frameEdge, type FrameRefItem, type FrameSlot, type SlotChange } from './videoNodeRules';

function editableVideo(id: string) {
  const state = useCanvasStore.getState();
  const node = state.nodes.find(n => n.id === id);
  const runtime = useRuntimeStore.getState().nodeRuntime[id];
  if (!state.activeCanvasId || node?.type !== 'mediaNode' || node.data.modality !== 'video' ||
      !canEditMediaNode(state.canEditActiveCanvas, node.data.locked, runtime?.lockedByAgent)) return;
  return node;
}

function withSlots(edges: LumenEdge[], changes: SlotChange[]) {
  const slots = new Map(changes.map(({ edge, slot }) => [edge.id, slot]));
  return edges.map(edge => {
    const slot = slots.get(edge.id);
    if (slot === undefined) return edge;
    const data = { ...edge.data };
    if (slot === null) delete data.slot;
    else data.slot = slot;
    return { ...edge, data };
  });
}

// Write both slots and URLs in one conditional edit. A conflict follows the
// normal queue reconciliation path, without a second unconditional node write.
export function saveFrameSwap(
  origin: LumenMediaNode['data'], id: string, params: Record<string, unknown>, changes: SlotChange[],
) {
  const state = useCanvasStore.getState();
  const node = editableVideo(id);
  if (!node || node.data.params !== origin.params || node.data.model !== origin.model) return false;
  if (!changes.length) {
    void state.updateNodeData(id, { params });
    return true;
  }
  const [primary, sibling] = changes;
  if (changes.length > 2 || !primary.slot || (sibling && !sibling.slot) ||
      changes.some(({ edge }) => edge.target !== id || !state.edges.includes(edge))) return false;
  useCanvasStore.setState({
    edges: withSlots(state.edges, changes),
    nodes: state.nodes.map(n => n === node ? { ...node, data: { ...node.data, params } } : n),
  });
  void enqueueNodeMutation(id, () => updateCanvasEdgeApi(state.activeCanvasId, primary.edge.id, {
    expected: edgeExpected(primary.edge),
    edge_meta: { slot: primary.slot },
    ...(sibling?.slot ? { slot_changes: [{
      id: sibling.edge.id, slot: sibling.slot, expected_slot: sibling.edge.data?.slot ?? null,
      expected: edgeExpected(sibling.edge),
    }] } : {}),
    node_changes: [{ id, config: { params }, expected: { params: origin.params ?? {} } }],
  }));
  return true;
}

function applySlots(id: string, changes: SlotChange[]) {
  const { activeCanvasId, edges } = useCanvasStore.getState();
  if (!changes.length || !editableVideo(id)) return;
  runWithoutTemporalHistory(() => useCanvasStore.setState({ edges: withSlots(edges, changes) }));
  for (const { edge, slot } of changes) {
    void enqueueNodeMutation(id, () => updateCanvasEdgeApi(activeCanvasId, edge.id, {
      expected: edgeExpected(edge), edge_meta: { slot },
    }));
  }
}

export function syncIncomingEdgeSlotInStore(
  id: string, ref: Pick<FrameRefItem, 'edgeId' | 'sourceNodeId'>, slot: FrameSlot,
) {
  const edge = frameEdge(useCanvasStore.getState().edges, id, ref);
  if (edge && edge.data?.slot !== slot) applySlots(id, [{ edge, slot }]);
}

export function resetFrameSlots(id: string, slot: 'reference' | null) {
  const { nodes, edges } = useCanvasStore.getState();
  const images = slot ? new Set(nodes.filter(n =>
    n.type === 'mediaNode' && n.data.modality === 'image').map(n => n.id)) : null;
  applySlots(id, edges.filter(e => e.target === id && !isDerivedEdge(e) &&
    (!images || images.has(e.source)) &&
    (e.data?.slot === 'first_frame' || e.data?.slot === 'last_frame'),
  ).map(edge => ({ edge, slot })));
}
