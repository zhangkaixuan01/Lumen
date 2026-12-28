import type { WheelEvent as ReactWheelEvent } from 'react';
import { fitNaturalMediaDims, MAX_MEDIA_CARD_SIZE, mediaNodeSize, nodeSize } from './flowGeometry';
import type { LumenNode, MediaNodeData, NodeModality } from '@/types/canvas';

/**
 * Normalize Shift+Wheel across Windows/Linux and macOS so horizontal panning works consistently:
 * - On Windows/Linux, browsers often turn Shift+vertical wheel into `deltaX !== 0, deltaY === 0`,
 *   whereas @xyflow/system expects `deltaY` when `shiftKey` is held on non-Mac.
 * - On macOS, @xyflow/system uses `deltaX` directly; if an external mouse emitted `deltaY !== 0, deltaX === 0`, swap it.
 */
export function normalizeCanvasShiftWheel(e: ReactWheelEvent<HTMLElement>): void {
  if (!e.shiftKey || e.ctrlKey || e.metaKey) return;
  const isMac = typeof navigator !== 'undefined' && /Mac|iPod|iPhone|iPad/.test(navigator.platform);
  try {
    if (!isMac && e.deltaY === 0 && e.deltaX !== 0) {
      Object.defineProperty(e.nativeEvent, 'deltaY', { value: e.deltaX, configurable: true });
    } else if (isMac && e.deltaX === 0 && e.deltaY !== 0) {
      Object.defineProperty(e.nativeEvent, 'deltaX', { value: e.deltaY, configurable: true });
      Object.defineProperty(e.nativeEvent, 'deltaY', { value: 0, configurable: true });
    }
  } catch {
    // ignore read-only synthetic events
  }
}

const CSS_NUM = '([-+]?(?:\\d+\\.?\\d*|\\.\\d+)(?:[eE][-+]?\\d+)?)';
const TRANSLATE_RE = new RegExp(
  `translate(?:3d)?\\(\\s*${CSS_NUM}px\\s*,\\s*${CSS_NUM}px`,
);
const SCALE_RE = new RegExp(`scale\\(\\s*${CSS_NUM}\\s*\\)`);

function parseViewportTransform(styleTransform: string): {
  tx: number;
  ty: number;
  zoom: number;
} | null {
  const translateMatch = styleTransform.match(TRANSLATE_RE);
  const scaleMatch = styleTransform.match(SCALE_RE);
  const tx = translateMatch ? Number(translateMatch[1]) : 0;
  const ty = translateMatch ? Number(translateMatch[2]) : 0;
  const parsedZoom = scaleMatch ? Number(scaleMatch[1]) : 1;
  if (!Number.isFinite(tx) || !Number.isFinite(ty)) return null;
  const zoom =
    Number.isFinite(parsedZoom) && parsedZoom > 0 ? Math.max(0.15, parsedZoom) : 1;
  return { tx, ty, zoom };
}

/**
 * Resolve current React Flow viewport center in flow coordinates even outside ReactFlowProvider.
 */
export function resolveViewportFlowCenter(
  fallback: { x: number; y: number } = { x: 320, y: 200 },
): { x: number; y: number } {
  if (typeof document === 'undefined') return fallback;
  try {
    const container = document.querySelector('.react-flow') as HTMLElement | null;
    const viewportEl = document.querySelector('.react-flow__viewport') as HTMLElement | null;
    if (!container || !viewportEl) return fallback;
    const parsed = parseViewportTransform(viewportEl.style.transform || '');
    if (!parsed) return fallback;
    const { tx, ty, zoom } = parsed;
    const cx = (container.clientWidth / 2 - tx) / zoom - 130;
    const cy = (container.clientHeight / 2 - ty) / zoom - 110;
    if (Number.isFinite(cx) && Number.isFinite(cy)) {
      return { x: Math.round(cx), y: Math.round(cy) };
    }
  } catch {
    // ignore DOM lookup errors
  }
  return fallback;
}

/**
 * Resolve current visible React Flow viewport bounds `{ x, y, w, h, zoom }` in flow coordinates.
 */
export function resolveViewportFlowRect(): {
  x: number;
  y: number;
  w: number;
  h: number;
  zoom: number;
} | null {
  if (typeof document === 'undefined') return null;
  try {
    const container = document.querySelector('.react-flow') as HTMLElement | null;
    const viewportEl = document.querySelector('.react-flow__viewport') as HTMLElement | null;
    if (!container || !viewportEl || container.clientWidth <= 0 || container.clientHeight <= 0) {
      return null;
    }
    const parsed = parseViewportTransform(viewportEl.style.transform || '');
    if (!parsed) return null;
    const { tx, ty, zoom } = parsed;
    const x = Math.round(-tx / zoom);
    const y = Math.round(-ty / zoom);
    const w = Math.round(container.clientWidth / zoom);
    const h = Math.round(container.clientHeight / zoom);
    if (
      Number.isFinite(x) &&
      Number.isFinite(y) &&
      Number.isFinite(w) &&
      Number.isFinite(h) &&
      w > 0 &&
      h > 0
    ) {
      return { x, y, w, h, zoom: Number(zoom.toFixed(3)) };
    }
  } catch {
    // ignore DOM lookup errors
  }
  return null;
}

export interface TargetNodeDims {
  w: number;
  h: number;
}

const DEFAULT_NODE_WIDTH = 280;
const DEFAULT_NODE_CARD_HEIGHT = 240;
const HEADER_ABOVE_CLEARANCE = 30;
const FOOTER_BELOW_CLEARANCE = 22;
const AABB_GAP_X = 22;
const AABB_GAP_Y = 20;

// Uploaded images and videos can expand after their poster or media metadata loads.
// Reserve space before insertion, without moving cards the user already arranged.
function uploadCardSize(modality: NodeModality, data: Partial<MediaNodeData>) {
  if (modality === 'audio') return { w: 336, h: 196 };
  if (modality === 'text') return { w: data.cardWidth ?? 248, h: data.cardHeight ?? 278 };
  if (data.cardWidth && data.cardHeight) return { w: data.cardWidth, h: data.cardHeight };
  const { width, height } = data.output ?? {};
  return width && height && width > 0 && height > 0 && Number.isFinite(width) && Number.isFinite(height)
    ? fitNaturalMediaDims(width, height)
    : undefined;
}

const UNKNOWN_MEDIA_SIZE = { w: MAX_MEDIA_CARD_SIZE, h: MAX_MEDIA_CARD_SIZE };

export function placeUploadedNode(
  base: { x: number; y: number },
  nodes: LumenNode[],
  modality: NodeModality,
  patch: Partial<MediaNodeData>,
) {
  const size = uploadCardSize(modality, patch);
  const persistSize = size && (modality === 'image' || modality === 'video');
  return {
    position: findNonOverlappingPosition(base, nodes, size ?? UNKNOWN_MEDIA_SIZE),
    patch: persistSize ? { ...patch, cardWidth: size.w, cardHeight: size.h } : patch,
  };
}

function getNodeAabb(node: LumenNode): { left: number; right: number; top: number; bottom: number } {
  let { width: w, height: cardH } = nodeSize(node);
  if (node.type === 'mediaNode' && (node.data.params?.is_uploaded || (node.data.output?.url && !node.measured?.width))) {
    const size = uploadCardSize(node.data.modality, node.data) ?? UNKNOWN_MEDIA_SIZE;
    w = Math.max(w, size.w);
    cardH = Math.max(cardH, size.h);
  }
  const x = Number.isFinite(node.position.x) ? node.position.x : 0;
  const y = Number.isFinite(node.position.y) ? node.position.y : 0;
  return {
    left: x,
    right: x + w,
    top: y - HEADER_ABOVE_CLEARANCE,
    bottom: y + cardH + FOOTER_BELOW_CLEARANCE,
  };
}

export function placeEmptyNode(base: { x: number; y: number }, nodes: LumenNode[], modality: NodeModality) {
  const { width, height } = mediaNodeSize({ modality });
  return findNonOverlappingPosition(base, nodes, { w: width, h: height });
}

/**
 * Find a clean non-overlapping canvas position near basePos using real AABB bounding-box
 * collision checks (accounting for aspect-inferred card height + 52px header/footer clearance).
 * Backward-compatible with 2-arg calls and legacy numeric `indexOffset` 3rd-arg calls.
 */
export function findNonOverlappingPosition(
  basePos: { x: number; y: number },
  existingNodes: LumenNode[],
  targetDimsOrIndexOffset?: TargetNodeDims | number,
  indexOffsetArg = 0,
): { x: number; y: number } {
  const safeX = Number.isFinite(basePos.x) ? basePos.x : 0;
  const safeY = Number.isFinite(basePos.y) ? basePos.y : 0;

  const hasExplicitDims =
    typeof targetDimsOrIndexOffset === 'object' && targetDimsOrIndexOffset !== null;
  const rawIndexOffset =
    typeof targetDimsOrIndexOffset === 'number' ? targetDimsOrIndexOffset : indexOffsetArg;
  const safeIdx = Number.isFinite(rawIndexOffset) ? Math.max(0, Math.floor(rawIndexOffset)) : 0;

  const targetW =
    hasExplicitDims &&
    typeof targetDimsOrIndexOffset.w === 'number' &&
    Number.isFinite(targetDimsOrIndexOffset.w) &&
    targetDimsOrIndexOffset.w > 0
      ? targetDimsOrIndexOffset.w
      : DEFAULT_NODE_WIDTH;
  const targetCardH =
    hasExplicitDims &&
    typeof targetDimsOrIndexOffset.h === 'number' &&
    Number.isFinite(targetDimsOrIndexOffset.h) &&
    targetDimsOrIndexOffset.h > 0
      ? targetDimsOrIndexOffset.h
      : DEFAULT_NODE_CARD_HEIGHT;

  const stepX = Math.max(296, Math.round(targetW + 36));
  const stepY = Math.max(276, Math.round(targetCardH + HEADER_ABOVE_CLEARANCE + FOOTER_BELOW_CLEARANCE + 24));

  const startX = Math.round(safeX + (safeIdx % 4) * stepX);
  const startY = Math.round(safeY + Math.floor(safeIdx / 4) * stepY);

  const boxes = existingNodes
    .filter((n) => !n.hidden)
    .map(getNodeAabb);

  const overlapsAny = (cx: number, cy: number): boolean => {
    const cLeft = cx - AABB_GAP_X;
    const cRight = cx + targetW + AABB_GAP_X;
    const cTop = cy - HEADER_ABOVE_CLEARANCE - AABB_GAP_Y;
    const cBottom = cy + targetCardH + FOOTER_BELOW_CLEARANCE + AABB_GAP_Y;
    return boxes.some(
      (b) => cLeft < b.right && cRight > b.left && cTop < b.bottom && cBottom > b.top,
    );
  };

  if (!overlapsAny(startX, startY)) {
    return { x: startX, y: startY };
  }

  // Search structured grid & ring offsets around (startX, startY) so derived cards align cleanly
  const candidates: Array<{ x: number; y: number }> = [];
  for (let ring = 1; ring <= 6; ring += 1) {
    // Prefer right/below slots first (natural left-to-right / top-to-bottom flow)
    for (let row = 0; row <= ring; row += 1) {
      const col = ring - row;
      candidates.push({ x: Math.round(startX + col * stepX), y: Math.round(startY + row * stepY) });
      if (row > 0) {
        candidates.push({ x: Math.round(startX + col * stepX), y: Math.round(startY - row * stepY) });
      }
    }
    for (let col = 1; col <= ring; col += 1) {
      candidates.push({ x: Math.round(startX - col * stepX), y: Math.round(startY + (ring - col) * stepY) });
    }
  }

  for (const cand of candidates) {
    if (!overlapsAny(cand.x, cand.y)) {
      return cand;
    }
  }

  // The bounded ring search may be full on a dense canvas. Place below this column
  // instead of reusing a position already known to overlap.
  let bottom = startY;
  for (const box of boxes) {
    if (startX - AABB_GAP_X < box.right && startX + targetW + AABB_GAP_X > box.left) {
      bottom = Math.max(bottom, box.bottom + HEADER_ABOVE_CLEARANCE + AABB_GAP_Y);
    }
  }
  return { x: startX, y: Math.ceil(bottom) };
}

// Find space for the entire batch before adding any node. Unknown media reserve
// the maximum display size so late browser metadata never moves an edited node.
export function layoutMediaBatch(
  center: { x: number; y: number }, existing: LumenNode[],
  items: { modality: NodeModality; patch: Partial<MediaNodeData> }[],
) {
  if (!items.length) return [];
  const columns = Math.min(3, Math.ceil(Math.sqrt(items.length)));
  const sizes = items.map(({ modality, patch }) => uploadCardSize(modality, patch));
  const widths: number[] = [], heights: number[] = [];
  sizes.forEach((size, i) => {
    const col = i % columns, row = Math.floor(i / columns);
    const { w, h } = size ?? UNKNOWN_MEDIA_SIZE;
    widths[col] = Math.max(widths[col] ?? 0, w);
    heights[row] = Math.max(heights[row] ?? 0, h);
  });
  const offset = (slots: number[], gap: number) => {
    let total = 0;
    const starts = slots.map((size) => { const x = total; total += Math.ceil(size) + gap; return x; });
    return { starts, extent: total - gap };
  };
  const x = offset(widths, 56), y = offset(heights, 96);
  const pos = findNonOverlappingPosition(
    { x: center.x - x.extent / 2, y: center.y - y.extent / 2 }, existing, { w: x.extent, h: y.extent },
  );
  return items.map(({ modality, patch }, i) => {
    const size = sizes[i];
    return {
      modality, position: { x: pos.x + x.starts[i % columns], y: pos.y + y.starts[Math.floor(i / columns)] },
      patch: size && (modality === 'image' || modality === 'video')
        ? { ...patch, cardWidth: size.w, cardHeight: size.h } : patch,
    };
  });
}

// Pasted groups and templates keep their internal geometry and share a single translation.
export function placeGraphCopies(
  copies: { node: LumenNode; apiPayload: { position_x?: number; position_y?: number } }[], existing: LumenNode[],
) {
  if (!copies.length || !existing.length) return;
  const boxes = copies.map(({ node }) => getNodeAabb(node));
  const x = Math.min(...boxes.map((b) => b.left)), y = Math.min(...boxes.map((b) => b.top)) + HEADER_ABOVE_CLEARANCE;
  const pos = findNonOverlappingPosition({ x, y }, existing, {
    w: Math.max(...boxes.map((b) => b.right)) - x,
    h: Math.max(...boxes.map((b) => b.bottom)) - y - FOOTER_BELOW_CLEARANCE,
  });
  for (const { node, apiPayload } of copies) {
    node.position = { x: node.position.x + pos.x - x, y: node.position.y + pos.y - y };
    apiPayload.position_x = node.position.x;
    apiPayload.position_y = node.position.y;
  }
}
