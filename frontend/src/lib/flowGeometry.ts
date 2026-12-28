import { Position } from '@xyflow/react';
import { getImageRatioSpec } from '@/config/models/image';
import { getVideoRatioSpec } from '@/config/models/video';
import type { LumenNode, MediaNodeData } from '@/types/canvas';

export const VIRTUALIZE_ABOVE = 55;

export const MAX_MEDIA_CARD_SIZE = 420;

export function needsMediaInsets({ w, h }: { w: number; h: number }) {
  return (w === MAX_MEDIA_CARD_SIZE && h === 120) || (h === MAX_MEDIA_CARD_SIZE && w === 160);
}

export function fitNaturalMediaDims(
  nw: number,
  nh: number,
  fallback = { w: 256, h: 256 },
): { w: number; h: number } {
  if (!(nw > 0 && nh > 0) || !Number.isFinite(nw / nh)) return fallback;
  const aspect = nw / nh;
  const targetArea = 76000;
  let w = Math.sqrt(targetArea * aspect);
  let h = w / aspect;
  const MAX_W = MAX_MEDIA_CARD_SIZE;
  const MAX_H = MAX_MEDIA_CARD_SIZE;
  const MIN_W = 160;
  const MIN_H = 120;
  if (w > MAX_W) {
    w = MAX_W;
    h = w / aspect;
  }
  if (h > MAX_H) {
    h = MAX_H;
    w = h * aspect;
  }
  if (w < MIN_W) {
    w = MIN_W;
    h = w / aspect;
  }
  if (h < MIN_H) {
    h = MIN_H;
    w = h * aspect;
  }
  // The minimum short edge may have pushed a panorama beyond the reserved box.
  return { w: Math.min(MAX_W, Math.round(w)), h: Math.min(MAX_H, Math.round(h)) };
}

function initialNodeSize(node: LumenNode) {
  if (node.type === 'groupNode') {
    return { width: Number(node.style?.width ?? 560), height: Number(node.style?.height ?? 340) };
  }
  return mediaNodeSize(node.data);
}

export function mediaNodeSize(
  { modality, cardWidth, cardHeight, output, params }: Pick<MediaNodeData, 'modality' | 'cardWidth' | 'cardHeight' | 'output' | 'params'>,
) {
  if (modality === 'audio') return { width: 336, height: 196 };
  if (modality === 'text') return { width: cardWidth ?? 248, height: cardHeight ?? 278 };
  const ratio = params?.ratio ?? output?.ratio;
  const spec = modality === 'video' ? getVideoRatioSpec(ratio) : getImageRatioSpec(ratio);
  return cardWidth && cardHeight && output?.url
    ? { width: cardWidth, height: cardHeight }
    : { width: spec.cardW, height: spec.cardH };
}

function validDimension(value: number | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0;
}

// Unmounted nodes have no DOM measurements. Keep layout, grouping and the viewport in sync.
export function nodeSize(node: LumenNode) {
  const { width, height } = node.measured ?? {};
  if (validDimension(width) && validDimension(height)) return { width, height };
  const estimate = initialNodeSize(node);
  return {
    width: validDimension(width) ? width : validDimension(estimate.width) ? estimate.width : 260,
    height: validDimension(height) ? height : validDimension(estimate.height) ? estimate.height : 240,
  };
}

// React Flow mounts even offscreen nodes until it has both dimensions and handles.
// Keep the estimates in the view only. ResizeObserver owns subsequent measurements.
// Cache by immutable store node so dragging one card never replaces its neighbours.
const projected = new WeakMap<LumenNode, LumenNode>();
function withGeometry(node: LumenNode): LumenNode {
  if (validDimension(node.measured?.width) && validDimension(node.measured?.height)) return node;
  const cached = projected.get(node);
  if (cached) return cached;
  const { width, height } = nodeSize(node);
  const y = (height - 1) / 2;
  const view: LumenNode = {
    ...node,
    measured: { width, height },
    handles:
      node.handles ??
      (node.type === 'groupNode'
        ? []
        : [
            { type: 'target', position: Position.Left, x: -0.5, y, width: 1, height: 1 },
            { type: 'source', position: Position.Right, x: width - 0.5, y, width: 1, height: 1 },
          ]),
  };
  projected.set(node, view);
  return view;
}

export function flowNodes(nodes: LumenNode[]) {
  return nodes.length > VIRTUALIZE_ABOVE ? nodes.map(withGeometry) : nodes;
}

// Resolve the latest positions once for a multi-selection, including group members.
// Do not persist items deleted remotely while dragging.
export function draggedPositions(nodes: LumenNode[], moved: LumenNode[]) {
  if (moved.length === 1) {
    const current = nodes.find((node) => node.id === moved[0].id);
    if (!current) return [];
    if (current.type !== 'groupNode') {
      return [{ id: current.id, position_x: current.position.x, position_y: current.position.y }];
    }
  }
  const byId = new Map<string, LumenNode>();
  for (const node of nodes) byId.set(node.id, node);
  const ids = new Set<string>();
  for (const { id } of moved) {
    const node = byId.get(id);
    if (!node) continue;
    ids.add(id);
    if (node.type === 'groupNode') {
      for (const member of node.data.memberNodeIds ?? []) {
        if (byId.has(member)) ids.add(member);
      }
    }
  }
  return [...ids].map((id) => {
    const { x, y } = byId.get(id)!.position;
    return { id, position_x: x, position_y: y };
  });
}
