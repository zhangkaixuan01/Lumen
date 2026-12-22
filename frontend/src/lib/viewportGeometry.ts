import type { WheelEvent as ReactWheelEvent } from 'react';
import type { LumenNode } from '@/types/canvas';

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

function inferMediaCardHeight(node: LumenNode, width: number): number {
  const measuredH = node.measured?.height;
  if (typeof measuredH === 'number' && Number.isFinite(measuredH) && measuredH > 0) {
    return measuredH;
  }
  if (node.type !== 'mediaNode') {
    const styleH = typeof node.style?.height === 'number' ? node.style.height : Number.NaN;
    return Number.isFinite(styleH) && styleH > 0 ? styleH : DEFAULT_NODE_CARD_HEIGHT;
  }
  const explicitCardH = node.data.cardHeight;
  if (typeof explicitCardH === 'number' && Number.isFinite(explicitCardH) && explicitCardH > 0) {
    return explicitCardH;
  }
  if (node.data.modality === 'audio') return 196;
  if (node.data.modality === 'text') return 278;

  const ratioStr = String(node.data.output?.ratio ?? node.data.params?.ratio ?? '').trim();
  const ratioMatch = ratioStr.match(/^(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)$/);
  if (ratioMatch) {
    const rw = Number(ratioMatch[1]);
    const rh = Number(ratioMatch[2]);
    if (Number.isFinite(rw) && Number.isFinite(rh) && rw > 0 && rh > 0) {
      return Math.max(168, Math.min(520, Math.round(width * (rh / rw))));
    }
  }

  const outW = Number(node.data.output?.width ?? 0);
  const outH = Number(node.data.output?.height ?? 0);
  if (Number.isFinite(outW) && Number.isFinite(outH) && outW > 0 && outH > 0) {
    return Math.max(168, Math.min(520, Math.round(width * (outH / outW))));
  }

  return DEFAULT_NODE_CARD_HEIGHT;
}

function getNodeAabb(node: LumenNode): { left: number; right: number; top: number; bottom: number } {
  const rawW =
    node.measured?.width ??
    (node.type === 'mediaNode' ? node.data.cardWidth : undefined) ??
    DEFAULT_NODE_WIDTH;
  const w = typeof rawW === 'number' && Number.isFinite(rawW) && rawW > 0 ? rawW : DEFAULT_NODE_WIDTH;
  const cardH = inferMediaCardHeight(node, w);
  const x = Number.isFinite(node.position.x) ? node.position.x : 0;
  const y = Number.isFinite(node.position.y) ? node.position.y : 0;
  return {
    left: x,
    right: x + w,
    top: y - HEADER_ABOVE_CLEARANCE,
    bottom: y + cardH + FOOTER_BELOW_CLEARANCE,
  };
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
    .filter((n) => !n.hidden && n.type !== 'groupNode')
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

  return {
    x: Math.round(startX + stepX),
    y: Math.round(startY + stepY),
  };
}
