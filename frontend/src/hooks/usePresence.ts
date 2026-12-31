import { prefersReducedMotion } from '@/lib/motion';
import { useEffect, useRef, useState } from 'react';

/**
 * Lightweight two-phase mount/unmount presence hook for silky CSS enter & exit transitions.
 * - Mounts on the exact frame `isOpen` turns `true` in its initial (`active = false`) state.
 * - Flips `active = true` after double-rAF so GPU transitions always interpolate cleanly.
 * - Flips `active = false` on the exact frame `isOpen` turns `false` and unmounts after `durationMs`.
 * - Reverses smoothly mid-flight if toggled rapidly.
 * - Guards initial `isOpen === false` via `mountedRef` so mounting 150 closed nodes schedules 0 timers.
 */
export function usePresence(
  isOpen: boolean,
  durationMs = 240,
): { mounted: boolean; active: boolean } {
  const [keepMounted, setKeepMounted] = useState(isOpen);
  const [entered, setEntered] = useState(isOpen);
  const mountedRef = useRef(isOpen);

  useEffect(() => {
    if (prefersReducedMotion()) {
      mountedRef.current = isOpen;
      setKeepMounted(isOpen);
      setEntered(isOpen);
      return;
    }
    let raf1 = 0;
    let raf2 = 0;
    let timer: number | undefined;

    if (isOpen) {
      mountedRef.current = true;
      setKeepMounted(true);
      raf1 = window.requestAnimationFrame(() => {
        raf2 = window.requestAnimationFrame(() => {
          setEntered(true);
        });
      });
    } else {
      setEntered(false);
      if (mountedRef.current) {
        timer = window.setTimeout(() => {
          mountedRef.current = false;
          setKeepMounted(false);
        }, durationMs);
      }
    }

    return () => {
      if (raf1) window.cancelAnimationFrame(raf1);
      if (raf2) window.cancelAnimationFrame(raf2);
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [isOpen, durationMs]);

  return {
    mounted: isOpen || keepMounted,
    active: isOpen && entered,
  };
}
