import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, LumenMediaNode, LumenNode } from '@/types/canvas';

const DEFAULT_WIDTH = 260;
const DEFAULT_HEIGHT = 240;

type ElkConstructor = typeof import('elkjs/lib/elk.bundled.js').default;
let elkInstance: InstanceType<ElkConstructor> | null = null;

async function getElk() {
  if (!elkInstance) {
    const mod = await import('elkjs/lib/elk.bundled.js');
    const ELK = mod.default;
    elkInstance = new ELK();
  }
  return elkInstance;
}

function getMediaNodeDims(node: LumenNode): { w: number; h: number } {
  const w =
    node.measured?.width ??
    (node.type === 'mediaNode' ? node.data.cardWidth : undefined) ??
    DEFAULT_WIDTH;
  const h =
    node.measured?.height ??
    (node.type === 'mediaNode' ? node.data.cardHeight : undefined) ??
    DEFAULT_HEIGHT;
  return { w, h };
}

export async function layoutGraphWithElk(
  nodes: LumenNode[],
  edges: LumenEdge[],
  direction: 'RIGHT' | 'DOWN' = 'RIGHT',
): Promise<LumenNode[]> {
  if (nodes.length === 0) return nodes;

  const rtMap = useRuntimeStore.getState().nodeRuntime;
  const mediaNodes = nodes.filter(
    (n): n is LumenMediaNode => n.type === 'mediaNode' && !n.hidden,
  );
  if (mediaNodes.length === 0) return nodes;

  const lockedIds = new Set<string>();
  for (const n of mediaNodes) {
    if (n.data.locked || Boolean(rtMap[n.id]?.lockedByAgent)) {
      lockedIds.add(n.id);
    }
  }

  const mediaIdSet = new Set(mediaNodes.map((n) => n.id));
  const posMap = new Map<string, { x: number; y: number }>();

  // Preserve exact stationary positions for locked / agent-locked nodes
  for (const n of mediaNodes) {
    if (lockedIds.has(n.id)) {
      posMap.set(n.id, { x: n.position.x, y: n.position.y });
    }
  }

  if (lockedIds.size < mediaNodes.length) {
    const elk = await getElk();
    const validEdges = edges.filter(
      (e) => mediaIdSet.has(e.source) && mediaIdSet.has(e.target) && e.source !== e.target,
    );
    const graph = {
      id: 'root',
      layoutOptions: {
        'elk.algorithm': 'layered',
        'elk.direction': direction,
        'elk.spacing.nodeNode': '64',
        'elk.layered.spacing.nodeNodeBetweenLayers': '96',
      },
      children: mediaNodes.map((n) => {
        const { w, h } = getMediaNodeDims(n);
        return {
          id: n.id,
          width: w,
          height: h,
        };
      }),
      edges: validEdges.map((e) => ({
        id: e.id,
        sources: [e.source],
        targets: [e.target],
      })),
    };

    const laidOut = await elk.layout(graph);
    const anchorX = Math.min(...mediaNodes.map((n) => n.position.x));
    const anchorY = Math.min(...mediaNodes.map((n) => n.position.y));
    const elkChildren = laidOut.children ?? [];
    const elkMinX =
      elkChildren.length > 0 ? Math.min(...elkChildren.map((c) => c.x ?? 0)) : 0;
    const elkMinY =
      elkChildren.length > 0 ? Math.min(...elkChildren.map((c) => c.y ?? 0)) : 0;
    const offsetX = Number.isFinite(anchorX) ? anchorX - elkMinX : 0;
    const offsetY = Number.isFinite(anchorY) ? anchorY - elkMinY : 0;

    const stationaryBoxes = mediaNodes
      .filter((n) => lockedIds.has(n.id))
      .map((n) => {
        const { w, h } = getMediaNodeDims(n);
        return { x: n.position.x, y: n.position.y, w, h };
      });

    for (const child of elkChildren) {
      if (lockedIds.has(child.id)) continue;
      let nx = Math.round((child.x ?? 0) + offsetX);
      let ny = Math.round((child.y ?? 0) + offsetY);
      const cw = child.width ?? DEFAULT_WIDTH;
      const ch = child.height ?? DEFAULT_HEIGHT;

      // Nudge unlocked node clear of any stationary locked node bounding box
      for (let guard = 0; guard < stationaryBoxes.length + 2; guard += 1) {
        const hit = stationaryBoxes.find(
          (b) =>
            nx < b.x + b.w + 32 &&
            nx + cw + 32 > b.x &&
            ny < b.y + b.h + 32 &&
            ny + ch + 32 > b.y,
        );
        if (!hit) break;
        if (direction === 'DOWN') {
          nx = Math.round(hit.x + hit.w + 48);
        } else {
          ny = Math.round(hit.y + hit.h + 48);
        }
      }

      posMap.set(child.id, { x: nx, y: ny });
    }
  }

  const nextNodes = nodes.map((node) => {
    if (node.type === 'groupNode') return node;
    const pos = posMap.get(node.id);
    return pos ? { ...node, position: pos } : node;
  });

  const nextById = new Map(nextNodes.map((n) => [n.id, n]));

  // Recompute groupNode bounding boxes around their memberNodeIds
  return nextNodes.map((node) => {
    if (node.type !== 'groupNode') return node;
    const members = (node.data.memberNodeIds ?? [])
      .map((mid) => nextById.get(mid))
      .filter(
        (m): m is LumenMediaNode =>
          Boolean(m && m.type === 'mediaNode' && !m.hidden),
      );
    if (members.length === 0) return node;

    const PAD_X = 20;
    const PAD_TOP = 18;
    const PAD_BOTTOM = 20;
    const minX = Math.min(...members.map((m) => m.position.x)) - PAD_X;
    const minY = Math.min(...members.map((m) => m.position.y)) - PAD_TOP;
    const maxX =
      Math.max(
        ...members.map((m) => m.position.x + getMediaNodeDims(m).w),
      ) + PAD_X;
    const maxY =
      Math.max(
        ...members.map((m) => m.position.y + getMediaNodeDims(m).h),
      ) + PAD_BOTTOM;
    const width = Math.max(360, Math.round(maxX - minX));
    const height = Math.max(290, Math.round(maxY - minY));

    return {
      ...node,
      position: { x: Math.round(minX), y: Math.round(minY) },
      style: {
        ...node.style,
        width,
        height,
      },
    };
  });
}
