import { useEffect, useRef } from 'react';
import { getOrCreateDevSingleton } from '@/store/devSingleton';

interface EscapeEntry {
  id: number;
  priority: number;
  handler: () => boolean | void;
}

interface EscapeLayerBag {
  nextLayerId: number;
  stack: EscapeEntry[];
  listenerAttached: boolean;
  listener: (e: KeyboardEvent) => void;
}

const escapeBag = getOrCreateDevSingleton<EscapeLayerBag>('useEscapeLayer:bag', () => {
  const bag: EscapeLayerBag = {
    nextLayerId: 1,
    stack: [],
    listenerAttached: false,
    listener: (e: KeyboardEvent) => {
      if (
        e.key !== 'Escape' ||
        e.defaultPrevented ||
        e.isComposing ||
        e.keyCode === 229 ||
        bag.stack.length === 0
      ) {
        return;
      }
      // Sort descending by priority, then LIFO (higher registration id first)
      const ordered = [...bag.stack].sort((a, b) => b.priority - a.priority || b.id - a.id);
      for (const entry of ordered) {
        const handled = entry.handler();
        if (handled !== false) {
          e.preventDefault();
          e.stopImmediatePropagation();
          break;
        }
      }
    },
  };
  return bag;
});

function syncGlobalListener() {
  if (typeof window === 'undefined') return;
  if (escapeBag.stack.length > 0 && !escapeBag.listenerAttached) {
    window.addEventListener('keydown', escapeBag.listener, true);
    escapeBag.listenerAttached = true;
  } else if (escapeBag.stack.length === 0 && escapeBag.listenerAttached) {
    window.removeEventListener('keydown', escapeBag.listener, true);
    escapeBag.listenerAttached = false;
  }
}

/**
 * Registers an Escape-key layer on a deterministic LIFO + priority stack.
 * Pressing Escape closes ONLY the topmost active layer (return `false` from `onEscape` to pass through).
 */
export function useEscapeLayer(
  active: boolean,
  onEscape: () => boolean | void,
  priority = 0,
): void {
  const cbRef = useRef(onEscape);
  cbRef.current = onEscape;

  useEffect(() => {
    if (!active) return;
    const id = escapeBag.nextLayerId++;
    escapeBag.stack.push({
      id,
      priority,
      handler: () => cbRef.current(),
    });
    syncGlobalListener();
    return () => {
      const idx = escapeBag.stack.findIndex((item) => item.id === id);
      if (idx !== -1) escapeBag.stack.splice(idx, 1);
      syncGlobalListener();
    };
  }, [active, priority]);
}
