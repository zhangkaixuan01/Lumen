import { nodeSize } from './flowGeometry';
import type { LumenNode } from '@/types/canvas';

/**
 * Find the nearest free horizontal slot in the same row as the prompt dock.
 * Preserve the clamped dock when the stage is too narrow or the whole row is full.
 * Coordinates are local to the visible flow surface. No DOM reads per node.
 */
export function clearDockLeft(
  left: number,
  top: number,
  width: number,
  height: number,
  minLeft: number,
  maxRight: number,
  nodes: readonly LumenNode[],
  [tx, ty, zoom]: readonly number[],
): number {
  if (width >= maxRight - minLeft) return left;
  const occupied: [number, number][] = [];
  for (const node of nodes) {
    if (node.hidden || node.selected || node.type === 'groupNode') continue;
    const x = tx + node.position.x * zoom;
    const y = ty + node.position.y * zoom;
    if (y - 30 * zoom >= top + height || x >= maxRight) continue;
    const size = nodeSize(node);
    if (y + (size.height + 22) * zoom <= top || x + size.width * zoom <= minLeft) continue;
    occupied.push([x - 8, x + size.width * zoom + 8]);
  }
  if (!occupied.some(([a, b]) => left < b && left + width > a)) return left;
  occupied.sort(([a], [b]) => a - b);
  let start = minLeft;
  let best = left;
  let distance = Infinity;
  function consider(end: number) {
    if (end - start < width) return;
    const candidate = Math.max(start, Math.min(left, end - width));
    if (Math.abs(candidate - left) < distance) {
      best = candidate;
      distance = Math.abs(candidate - left);
    }
  }
  for (const [a, b] of occupied) {
    consider(a);
    start = Math.max(start, b);
    if (start > maxRight - width) break;
  }
  consider(maxRight);
  return best;
}

/** Only the note is clamped. Its badge and submitted point remain in flow coordinates. */
export function annotationNoteBox(
  anchor: { x: number; y: number },
  stage: { w: number; h: number },
) {
  const gutter = stage.w >= 368 ? 64 : 10;
  const width = Math.min(288, Math.max(0, stage.w - gutter - 10));
  return {
    left: Math.max(gutter, Math.min(anchor.x, stage.w - width - 10)),
    top: Math.max(98, Math.min(anchor.y, stage.h - 314)),
    width,
  };
}
