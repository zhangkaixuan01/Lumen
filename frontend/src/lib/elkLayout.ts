import ELK, { type ElkNode } from 'elkjs/lib/elk-api.js';
import LayoutWorker from 'elkjs/lib/elk-worker.min.js?worker';
import { nodeSize } from './flowGeometry';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenEdge, LumenMediaNode, LumenNode } from '@/types/canvas';

const DEFAULT_WIDTH = 260;
const DEFAULT_HEIGHT = 240;
const HEADER_CLEARANCE_PX = 48;

// Run the large layout algorithm off the UI thread and release its heap after each job.
async function runLayout<T extends ElkNode>(graph: T, signal?: AbortSignal) {
  signal?.throwIfAborted();
  const worker = new LayoutWorker();
  let timeout: ReturnType<typeof setTimeout> | undefined;
  let cancel: (() => void) | undefined;
  try {
    const elk = new ELK({ workerFactory: () => worker });
    const failure = new Promise<never>((_, reject) => {
      cancel = () => reject(new DOMException('Layout canceled', 'AbortError'));
      signal?.addEventListener('abort', cancel, { once: true });
      worker.addEventListener('error', () => reject(new Error('Layout worker failed')));
      worker.addEventListener('messageerror', () => reject(new Error('Invalid layout response')));
      timeout = setTimeout(() => reject(new Error('Layout timed out')), 60_000);
    });
    return await Promise.race([elk.layout(graph), failure]);
  } finally {
    clearTimeout(timeout);
    if (cancel) signal?.removeEventListener('abort', cancel);
    worker.terminate();
  }
}

function safeFinite(val: unknown, fallback: number): number {
  return typeof val === 'number' && Number.isFinite(val) ? val : fallback;
}

function getMediaNodeDims(node: LumenNode): { w: number; h: number } {
  const { width: w, height: cardH } = nodeSize(node);
  return { w, h: cardH + HEADER_CLEARANCE_PX };
}

export async function layoutGraphWithElk(
  nodes: LumenNode[],
  edges: LumenEdge[],
  direction: 'RIGHT' | 'DOWN' = 'RIGHT',
  signal?: AbortSignal,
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

    const laidOut = await runLayout(graph, signal);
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
        ...members.map((m) => safeFinite(m.position.x, 0) + nodeSize(m).width),
      ) + PAD_X;
    const maxY =
      Math.max(
        ...members.map((m) => safeFinite(m.position.y, 0) + nodeSize(m).height),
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
