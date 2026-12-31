import type { ApiNodeRecord, LumenNode } from '@/types/canvas';
import { tryNormalizeNodeModel } from '@/config/models/normalization';

// Drag and resize handlers run after React Flow has mutated the local coordinates.
// Track just the confirmed values, never a second copy of node output or history.
const axes = ['position_x', 'position_y', 'width', 'height'] as const;
type Axis = (typeof axes)[number];
type Snapshot = Partial<Record<Axis, number | null>> & {
  model?: unknown;
  node_type?: ApiNodeRecord['node_type'];
  missingGroupMembers?: boolean;
  updatedAt?: number;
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
  if (node.updated_at) {
    const timestamp = Date.parse(
      /(Z|[+-]\d\d:\d\d)$/i.test(node.updated_at) ? node.updated_at : node.updated_at + 'Z',
    );
    if (Number.isFinite(timestamp)) next.updatedAt = timestamp;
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

export function lastNodeOperation(canvasId: string, nodeId: string) {
  return confirmed.get(key(canvasId, nodeId))?.updatedAt;
}

// Freeze read dependencies before showing a preview. DOM measurements are not persisted dimensions.
export function layoutBaseline(canvasId: string, node: LumenNode): Record<string, unknown> {
  const prev = confirmed.get(key(canvasId, node.id));
  return {
    position_x: node.position.x,
    position_y: node.position.y,
    ...(prev && 'width' in prev ? { width: prev.width } : {}),
    ...(prev && 'height' in prev ? { height: prev.height } : {}),
    config: {
      locked: Boolean(node.data.locked),
      ...(node.type === 'groupNode'
        ? {
            is_group: true,
            member_node_ids: prev?.missingGroupMembers ? [] : (node.data.memberNodeIds ?? []),
          }
        : {}),
    },
  };
}

export function layoutBaselines(canvasId: string, ids: string[], nodes: ReadonlyMap<string, LumenNode>) {
  return Object.fromEntries(ids.map((id) => [id, layoutBaseline(canvasId, nodes.get(id)!)]));
}
