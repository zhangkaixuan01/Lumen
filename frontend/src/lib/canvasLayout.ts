import { nodeSize } from './flowGeometry';
import type { NodeRuntimeInfo } from '@/store/runtimeState';
import type { LumenNode, LumenGroupNode } from '@/types/canvas';

type Activity = Record<string, NodeRuntimeInfo>;
type Box = { x: number; y: number; width: number; height: number };
type Item = { id: string; title: string; group: boolean; before: Box; after: Box };
export type LayoutPlan = {
  groupId?: string;
  title: string;
  items: Item[];
  fixed: Box[];
  reasons: string[];
  dependencies: string[];
  source: string;
};

function box(node: LumenNode): Box {
  const size = nodeSize(node);
  if (node.type !== 'groupNode') return { ...node.position, ...size };
  return {
    ...node.position,
    width: Number(node.style?.width) || size.width,
    height: Number(node.style?.height) || size.height,
  };
}

export function immovable(node: LumenNode, activity: Activity) {
  const rt = activity[node.id];
  return Boolean(
    node.hidden ||
      node.dragging ||
      node.data.locked ||
      rt?.lockedByAgent ||
      rt?.status === 'generating' ||
      rt?.status === 'planning' ||
      rt?.status === 'queued',
  );
}

export function stationaryNodes(nodes: LumenNode[], activity: Activity) {
  const ids = new Set<string>();
  const grouped = new Set<string>();
  for (const node of nodes) {
    const locked = immovable(node, activity);
    if (locked) ids.add(node.id);
    if (node.type !== 'groupNode') continue;
    for (const id of new Set(node.data.memberNodeIds)) {
      // Never move a shared legacy member on behalf of just one of its groups.
      if (locked || grouped.has(id)) ids.add(id);
      grouped.add(id);
    }
  }
  return ids;
}

export function layoutSource(nodes: LumenNode[], activity: Activity) {
  // A review is invalidated by geometry, membership or editability, never by a progress tick.
  return JSON.stringify(
    nodes.map((n) => [
      n.id,
      n.type,
      box(n),
      n.type === 'groupNode' && n.data.memberNodeIds,
      !!n.hidden,
      !!n.data.locked,
      immovable(n, activity),
    ]),
  );
}

function same(a: Box, b: Box) {
  return a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height;
}

function overlaps(a: Box, b: Box, pad = 0) {
  return (
    a.x < b.x + b.width + pad &&
    a.x + a.width + pad > b.x &&
    a.y < b.y + b.height + pad &&
    a.y + a.height + pad > b.y
  );
}

// Walk one clear lane in each direction, then keep the smaller displacement.
// Occupied space includes busy/locked members, other groups and cards placed earlier.
export function freeSlot(slot: Box, taken: Box[]) {
  if (!taken.some((b) => overlaps(slot, b, 16))) return slot;
  const right = { ...slot },
    below = { ...slot };
  for (const b of taken
    .filter((b) => b.y < slot.y + slot.height + 16 && b.y + b.height + 16 > slot.y)
    .sort((a, b) => a.x - b.x)) {
    if (overlaps(right, b, 16)) right.x = Math.ceil(b.x + b.width + 36);
  }
  for (const b of taken
    .filter((b) => b.x < slot.x + slot.width + 16 && b.x + b.width + 16 > slot.x)
    .sort((a, b) => a.y - b.y)) {
    if (overlaps(below, b, 16)) below.y = Math.ceil(b.y + b.height + 36);
  }
  return right.x - slot.x < below.y - slot.y ? right : below;
}

function arrangeGroup(
  origin: Pick<Box, 'x' | 'y'>,
  members: LumenNode[],
  blockers: Box[],
  reasons: Set<string>,
) {
  // Form rows first. Pairwise comparisons with a tolerance aren't transitive.
  const byHeight = [...members].sort((a, b) => a.position.y - b.position.y);
  const ordered: LumenNode[] = [];
  for (let first = 0; first < byHeight.length; ) {
    let end = first + 1;
    while (end < byHeight.length && byHeight[end].position.y - byHeight[first].position.y <= 80) end++;
    ordered.push(...byHeight.slice(first, end).sort((a, b) => a.position.x - b.position.x));
    first = end;
  }

  const cols = Math.ceil(Math.sqrt(ordered.length));
  const widths = Array<number>(cols).fill(0);
  ordered.forEach((node, i) => {
    widths[i % cols] = Math.max(widths[i % cols], nodeSize(node).width);
  });
  let x = Math.round(origin.x + 22);
  let y = Math.round(origin.y + 36);
  let nextRow = y;
  const targets = new Map<string, Box>();
  ordered.forEach((n, i) => {
    const col = i % cols;
    if (!col) {
      x = Math.round(origin.x + 22);
      y = nextRow;
    }
    const slot = { x, y, ...nodeSize(n) };
    const placed = freeSlot(slot, blockers);
    if (placed !== slot) reasons.add('已避开占用的位置');
    blockers.push(placed);
    targets.set(n.id, placed);
    // Keep reading order after a detour, or the next tidy swaps earlier and later cards.
    x = Math.ceil(placed.x + widths[col] + 36);
    y = placed.y;
    nextRow = Math.max(nextRow, Math.ceil(y + Math.max(81, placed.height + 36)));
  });
  return targets;
}

function groupBounds(group: LumenGroupNode, members: Box[]) {
  const x = Math.min(group.position.x, ...members.map((m) => m.x - 22));
  const y = Math.min(group.position.y, ...members.map((m) => m.y - 36));
  return {
    x,
    y,
    width: Math.max(360, Math.ceil(Math.max(...members.map((m) => m.x + m.width + 22)) - x)),
    height: Math.max(290, Math.ceil(Math.max(...members.map((m) => m.y + m.height + 20)) - y)),
  };
}

// ELK places individual cards. Apply a final rigid translation to each movable
// group so the frames don't swallow neighbouring groups or standalone cards.
function separateFrames(
  nodes: LumenNode[],
  next: Map<string, Box>,
  fixed: Set<string>,
  reasons: Set<string>,
) {
  if (!nodes.some((n) => n.type === 'groupNode')) return;
  const groups = new Set<string>();
  const units: { ids: string[]; stationary: boolean }[] = [];
  for (const n of nodes) {
    if (n.type !== 'groupNode') continue;
    const ids = [...new Set(n.data.memberNodeIds)].filter((id) => next.has(id));
    for (const id of ids) groups.add(id);
    units.push({
      ids: [n.id, ...ids],
      stationary: !ids.length || fixed.has(n.id) || ids.some((id) => fixed.has(id)),
    });
  }
  for (const n of nodes) {
    if (n.type === 'mediaNode' && !groups.has(n.id)) units.push({ ids: [n.id], stationary: fixed.has(n.id) });
  }
  const taken: Box[] = [];
  for (const unit of units) {
    if (!unit.stationary) continue;
    const boundary = next.get(unit.ids[0])!;
    if (taken.some((b) => overlaps(boundary, b))) reasons.add('固定对象之间仍有重叠');
    taken.push(boundary);
  }
  for (const unit of units) {
    if (unit.stationary) continue;
    const boundary = next.get(unit.ids[0])!;
    const placed = freeSlot(boundary, taken);
    taken.push(placed);
    if (placed === boundary) continue;
    reasons.add('已避开其他分组或卡片');
    const dx = placed.x - boundary.x,
      dy = placed.y - boundary.y;
    for (const id of unit.ids) {
      const b = next.get(id)!;
      next.set(id, { ...b, x: b.x + dx, y: b.y + dy });
    }
  }
}

export function planLayout(
  nodes: LumenNode[],
  activity: Activity,
  target: string | LumenNode[],
): LayoutPlan | undefined {
  const group = typeof target === 'string' ? nodes.find((n) => n.id === target) : undefined;
  if (typeof target === 'string' && (group?.type !== 'groupNode' || immovable(group, activity))) return;
  const ids = new Set(group?.type === 'groupNode' ? group.data.memberNodeIds : []);
  const scope = nodes.filter((n) => (group ? ids.has(n.id) || n.id === group.id : !n.hidden));
  const members = scope.filter((n) => n.type === 'mediaNode');
  const stationary = stationaryNodes(nodes, activity);
  const movable = new Set(members.filter((n) => !stationary.has(n.id)).map((n) => n.id));
  if (!movable.size) return;
  const reasons = new Set<string>();
  let next: Map<string, Box>;
  if (group?.type === 'groupNode') {
    const blockers = nodes.filter((n) => n.id !== group.id && !movable.has(n.id)).map(box);
    // Reserve the stationary members' padding before positioning the first row.
    const fixed = members.filter((n) => !movable.has(n.id)).map(box);
    next = arrangeGroup(
      fixed.length ? groupBounds(group, fixed) : group.position,
      members.filter((n) => movable.has(n.id)),
      blockers,
      reasons,
    );
    const frame = groupBounds(
      group,
      members.map((n) => next.get(n.id) ?? box(n)),
    );
    next.set(group.id, frame);
    const old = box(group);
    if (
      frame.width > old.width + 80 ||
      frame.height > old.height + 80 ||
      frame.x < old.x - 80 ||
      frame.y < old.y - 80
    )
      reasons.add('将扩大分组范围');
    if (nodes.some((n) => n !== group && !ids.has(n.id) && overlaps(frame, box(n)) && !overlaps(old, box(n))))
      reasons.add('组框将与其他对象相交');
  } else if (Array.isArray(target)) {
    next = new Map(target.map((n) => [n.id, box(n)]));
    for (const node of nodes) if (stationary.has(node.id)) next.set(node.id, box(node));
    separateFrames(nodes, next, stationary, reasons);
  } else return;
  const items: Item[] = [];
  for (const node of scope) {
    if (stationary.has(node.id)) continue;
    const before = box(node),
      after = next.get(node.id);
    if (!after || same(before, after)) continue;
    if (Math.hypot(before.x - after.x, before.y - after.y) > 1200)
      reasons.add('移动距离超过 1200 个画布单位');
    items.push({ id: node.id, title: node.data.title, group: node.type === 'groupNode', before, after });
  }
  if (!items.length) return;
  if (items.length > 24) reasons.add('涉及较多对象');
  if (!group) {
    const changed = new Set(items.map((i) => i.id));
    const groups = scope.filter(
      (n) =>
        n.type === 'groupNode' && (changed.has(n.id) || n.data.memberNodeIds?.some((id) => changed.has(id))),
    );
    if (groups.length > 1) reasons.add('涉及多个分组');
    if (members.length > movable.size) reasons.add('已避开固定对象');
  }
  return {
    groupId: group?.id,
    title: group?.data.title || '全画布',
    items,
    reasons: [...reasons],
    fixed: members.filter((n) => !n.hidden && stationary.has(n.id)).map(box),
    dependencies: scope.map((n) => n.id),
    source: layoutSource(nodes, activity),
  };
}
