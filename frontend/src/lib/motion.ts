// Check each interaction so system preference changes apply without a reload.
export const REDUCED_MOTION = '(prefers-reduced-motion: reduce)';

export function prefersReducedMotion() {
  return typeof window !== 'undefined' && Boolean(window.matchMedia?.(REDUCED_MOTION)?.matches);
}

export function motionDuration(ms: number) {
  return prefersReducedMotion() ? 0 : ms;
}

export function scrollBehavior(): ScrollBehavior {
  return prefersReducedMotion() ? 'instant' : 'smooth';
}
