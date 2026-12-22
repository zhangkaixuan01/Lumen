import { getOrCreateDevSingleton } from '@/store/devSingleton';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, LumenMediaNode, LumenNode } from '@/types/canvas';

const DEFAULT_WIDTH = 260;
const DEFAULT_HEIGHT = 240;
const HEADER_CLEARANCE_PX = 48;

type ElkConstructor = typeof import('elkjs/lib/elk.bundled.js').default;
const elkBag = getOrCreateDevSingleton<{ instance: InstanceType<ElkConstructor> | null }>(
  'elkLayout:bag',
  () => ({ instance: null }),
);

async function getElk() {
  if (!elkBag.instance) {
    const mod = await import('elkjs/lib/elk.bundled.js');
    const ELK = mod.default;
    elkBag.instance = new ELK();
  }
  return elkBag.instance;
}

function safeFinite(val: unknown, fallback: number): number {
  return typeof val === 'number' && Number.isFinite(val) ? val : fallback;
}

function inferUnmeasuredMediaCardHeight(node: LumenNode, width: number): number {
  if (node.type !== 'mediaNode') return DEFAULT_HEIGHT;
  if (node.data.modality === 'audio') return 196;
  if (node.data.modality === 'text') return 278;

  const ratioStr = String(node.data.output?.ratio || node.data.params?.ratio || '').trim();
  if (ratioStr === '9:16') return 460;
  if (ratioStr === '16:9') return 230;
  if (ratioStr === '21:9') return 185;
  if (ratioStr === '1:1') return 260;
  if (ratioStr === '4:3') return 235;
  if (ratioStr === '3:4') return 360;
  if (ratioStr === '2:3') return 395;
  if (ratioStr === '3:2') return 220;

  const ratioMatch = ratioStr.match(/^(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)$/);
  if (ratioMatch) {
    const rw = Number(ratioMatch[1]);
    const rh = Number(ratioMatch[2]);
    if (Number.isFinite(rw) && Number.isFinite(rh) && rw > 0 && rh > 0) {
      return Math.max(180, Math.min(500, Math.round(width * (rh / rw))));
    }
  }

  const outW = Number(node.data.output?.width ?? 0);
  const outH = Number(node.data.output?.height ?? 0);
  if (Number.isFinite(outW) && Number.isFinite(outH) && outW > 0 && outH > 0) {
    return Math.max(180, Math.min(500, Math.round(width * (outH / outW))));
  }

  return DEFAULT_HEIGHT;
}

function getMediaNodeCardDims(node: LumenNode): { w: number; cardH: number } {
  const rawW =
    node.measured?.width ??
    (node.type === 'mediaNode' ? node.data.cardWidth : undefined) ??
    DEFAULT_WIDTH;
  const w = typeof rawW === 'number' && Number.isFinite(rawW) && rawW > 0 ? rawW : DEFAULT_WIDTH;
  const rawH =
    node.measured?.height ??
    (node.type === 'mediaNode' ? node.data.cardHeight : undefined);
  const cardH =
    typeof rawH === 'number' && Number.isFinite(rawH) && rawH > 0
      ? rawH
      : inferUnmeasuredMediaCardHeight(node, w);
  return { w, cardH };
}

function getMediaNodeDims(node: LumenNode): { w: number; h: number } {
  const { w, cardH } = getMediaNodeCardDims(node);
  return { w, h: cardH + HEADER_CLEARANCE_PX };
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
        'elk.spacing.nodeNode': '84',
        'elk.layered.spacing.nodeNodeBetweenLayers': '116',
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
    const finiteXs = mediaNodes
      .map((n) => n.position.x)
      .filter((v) => typeof v === 'number' && Number.isFinite(v));
    const finiteYs = mediaNodes
      .map((n) => n.position.y)
      .filter((v) => typeof v === 'number' && Number.isFinite(v));
    const anchorX = finiteXs.length > 0 ? Math.min(...finiteXs) : 0;
    const anchorY = finiteYs.length > 0 ? Math.min(...finiteYs) : 0;
    const elkChildren = laidOut.children ?? [];
    const elkXs = elkChildren.map((c) => safeFinite(c.x, 0));
    const elkYs = elkChildren.map((c) => safeFinite(c.y, 0));
    const elkMinX = elkXs.length > 0 ? Math.min(...elkXs) : 0;
    const elkMinY = elkYs.length > 0 ? Math.min(...elkYs) : 0;
    const offsetX = Number.isFinite(anchorX - elkMinX) ? anchorX - elkMinX : 0;
    const offsetY = Number.isFinite(anchorY - elkMinY) ? anchorY - elkMinY : 0;

    const stationaryBoxes = mediaNodes
      .filter((n) => lockedIds.has(n.id))
      .map((n) => {
        const { w, h } = getMediaNodeDims(n);
        return { x: safeFinite(n.position.x, 0), y: safeFinite(n.position.y, 0), w, h };
      });

    for (const child of elkChildren) {
      if (lockedIds.has(child.id)) continue;
      let nx = Math.round(safeFinite(child.x, 0) + offsetX);
      let ny = Math.round(safeFinite(child.y, 0) + offsetY);
      const cw = safeFinite(child.width, DEFAULT_WIDTH);
      const ch = safeFinite(child.height, DEFAULT_HEIGHT);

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

      posMap.set(child.id, {
        x: Number.isFinite(nx) ? nx : 0,
        y: Number.isFinite(ny) ? ny : 0,
      });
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
    const PAD_TOP = 34;
    const PAD_BOTTOM = 20;
    const minX = Math.min(...members.map((m) => safeFinite(m.position.x, 0))) - PAD_X;
    const minY = Math.min(...members.map((m) => safeFinite(m.position.y, 0))) - PAD_TOP;
    const maxX =
      Math.max(
        ...members.map((m) => safeFinite(m.position.x, 0) + getMediaNodeCardDims(m).w),
      ) + PAD_X;
    const maxY =
      Math.max(
        ...members.map((m) => safeFinite(m.position.y, 0) + getMediaNodeCardDims(m).cardH),
      ) + PAD_BOTTOM;
    const width = Math.max(360, Math.round(safeFinite(maxX - minX, 360)));
    const height = Math.max(290, Math.round(safeFinite(maxY - minY, 290)));

    return {
      ...node,
      position: {
        x: Math.round(safeFinite(minX, 0)),
        y: Math.round(safeFinite(minY, 0)),
      },
      style: {
        ...node.style,
        width,
        height,
      },
    };
  });
}
