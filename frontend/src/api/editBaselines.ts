import type { ApiNodeRecord } from '@/types/canvas';
import { tryNormalizeNodeModel } from '@/config/models/normalization';

// Drag and resize handlers run after React Flow has mutated the local coordinates.
// Track just the confirmed values, never a second copy of node output or history.
const axes = ['position_x', 'position_y', 'width', 'height'] as const;
type Axis = (typeof axes)[number];
type Snapshot = Partial<Record<Axis, number | null>> & {
  model?: unknown;
  node_type?: ApiNodeRecord['node_type'];
  missingGroupMembers?: boolean;
};
type Patch = Partial<Record<Axis, number | null>> & {
  expected?: Record<string, unknown>;
  config?: Record<string, unknown>;
};
const confirmed = new Map<string, Snapshot>();
const key = (canvasId: string, nodeId: string) => [canvasId, nodeId].join('/');

export function resetEditBaselines() {
  confirmed.clear();
}

export function observeNode(canvasId: string, node: Partial<ApiNodeRecord>, written?: Patch) {
  if (!canvasId || !node.id) return;
  const id = key(canvasId, node.id);
  const next = { ...confirmed.get(id) };
  for (const field of axes) {
    if (field in node && (!written || field in written)) next[field] = node[field] ?? null;
  }
  if (node.config && (!written || (written.config && 'model' in written.config))) {
    next.model = node.config.model ?? null;
    next.node_type = node.node_type;
  }
  if (node.config?.is_group && (!written || written.config?.member_node_ids !== undefined)) {
    next.missingGroupMembers = !('member_node_ids' in node.config);
  }
  confirmed.set(id, next);
}

export function guardNode<T extends Patch>(canvasId: string, nodeId: string, payload: T): T {
  const prev = confirmed.get(key(canvasId, nodeId));
  if (!prev) return payload;
  const expected = { ...payload.expected };
  for (const field of axes) {
    if (field in payload && field in prev && !(field in expected)) expected[field] = prev[field];
  }
  const config = expected.config as Record<string, unknown> | undefined;
  if (prev.missingGroupMembers && config && 'member_node_ids' in config) {
    // The geometry inferred during legacy load was never stored. The first
    // membership change must compare against the actual database default.
    expected.config = { ...config, member_node_ids: [] };
  }
  if (
    config &&
    'model' in config &&
    prev.node_type &&
    (tryNormalizeNodeModel(prev.node_type, prev.model) ?? null) === config.model
  ) {
    expected.config = { ...(expected.config as Record<string, unknown>), model: prev.model };
  }
  return Object.keys(expected).length ? { ...payload, expected } : payload;
}
