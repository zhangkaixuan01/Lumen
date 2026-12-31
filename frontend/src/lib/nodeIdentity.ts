import type { LumenNode } from '@/types/canvas';
import type { useCopy } from './localeText';
import { activeMediaVersion } from './mediaNodeRules';

type Catalog = readonly LumenNode[] | ReadonlyMap<string, LumenNode>;
type Copy = ReturnType<typeof useCopy>;

// Server snapshots can return the same nodes in a different order. Only sort
// duplicate titles, without changing canvas stacking or the text sent to the Agent.
function createdAt(n: LumenNode) {
  const value = n.type === 'mediaNode' && n.data.created_at ? Date.parse(n.data.created_at) : NaN;
  return Number.isFinite(value) ? value : Infinity;
}

const indexes = new WeakMap<Catalog, Map<string, number>>();
function duplicates(nodes: Catalog) {
  const cached = indexes.get(nodes);
  if (cached) return cached;
  const first = new Map<string, LumenNode>();
  const groups = new Map<string, LumenNode[]>();
  const index = new Map<string, number>();
  for (const n of nodes.values()) {
    if (n.hidden) continue;
    const title = n.data.title?.replace(/^@+/, '').trim() ?? '';
    const other = first.get(title);
    if (!other) first.set(title, n);
    else {
      const group = groups.get(title);
      if (group) group.push(n);
      else groups.set(title, [other, n]);
    }
  }
  for (const group of groups.values()) {
    group.sort((a, b) => createdAt(a) - createdAt(b) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
    group.forEach((n, i) => index.set(n.id, i + 1));
  }
  indexes.set(nodes, index);
  return index;
}

export function duplicateLabel(nodes: Catalog, id: string, copy: Copy) {
  const number = duplicates(nodes).get(id);
  return number ? copy(`（同名 ${number}）`, `（同名 ${number}）`, ` (#${number})`) : '';
}

export function currentVersion(n: LumenNode) {
  return n.type === 'mediaNode'
    ? activeMediaVersion(n.data.output)?.version ?? n.data.output?.active_version
    : undefined;
}

export function nodeLabel(nodes: Catalog, node: LumenNode, copy: Copy) {
  const version = currentVersion(node);
  return (node.data.title || copy('未命名节点', '未命名節點', 'Untitled node')) +
    duplicateLabel(nodes, node.id, copy) + (version ? ' · v' + version : '');
}
