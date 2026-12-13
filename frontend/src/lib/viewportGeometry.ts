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

/**
 * Find a clean non-overlapping canvas position near basePos so pasted/uploaded nodes never stack.
 */
export function findNonOverlappingPosition(
  basePos: { x: number; y: number },
  existingNodes: LumenNode[],
  indexOffset = 0,
): { x: number; y: number } {
  const safeX = Number.isFinite(basePos.x) ? basePos.x : 0;
  const safeY = Number.isFinite(basePos.y) ? basePos.y : 0;
  const safeIdx = Number.isFinite(indexOffset) ? Math.max(0, Math.floor(indexOffset)) : 0;
  let candidate = {
    x: Math.round(safeX + (safeIdx % 4) * 280),
    y: Math.round(safeY + Math.floor(safeIdx / 4) * 260),
  };
  const contentNodes = existingNodes.filter((n) => !n.hidden && n.type !== 'groupNode');
  for (let attempt = 0; attempt < 18; attempt += 1) {
    const collides = contentNodes.some(
      (n) =>
        Math.abs(n.position.x - candidate.x) < 76 &&
        Math.abs(n.position.y - candidate.y) < 76,
    );
    if (!collides) return candidate;
    candidate = {
      x: candidate.x + 44,
      y: candidate.y + 36,
    };
  }
  return candidate;
}
