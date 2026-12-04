import type { LumenNode } from '@/types/canvas';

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
    const styleTransform = viewportEl.style.transform || '';
    const translateMatch = styleTransform.match(
      /translate(?:3d)?\(\s*([-\d.]+)px\s*,\s*([-\d.]+)px/,
    );
    const scaleMatch = styleTransform.match(/scale\(\s*([-\d.]+)\s*\)/);
    const tx = translateMatch ? Number(translateMatch[1]) : 0;
    const ty = translateMatch ? Number(translateMatch[2]) : 0;
    const zoom = scaleMatch ? Math.max(0.15, Number(scaleMatch[1]) || 1) : 1;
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
 * Find a clean non-overlapping canvas position near basePos so pasted/uploaded nodes never stack.
 */
export function findNonOverlappingPosition(
  basePos: { x: number; y: number },
  existingNodes: LumenNode[],
  indexOffset = 0,
): { x: number; y: number } {
  let candidate = {
    x: Math.round(basePos.x + (indexOffset % 4) * 280),
    y: Math.round(basePos.y + Math.floor(indexOffset / 4) * 260),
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
