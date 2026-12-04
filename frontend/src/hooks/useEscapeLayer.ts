import { useEffect, useRef } from 'react';

interface EscapeEntry {
  id: number;
  priority: number;
  handler: () => boolean | void;
}

let nextLayerId = 1;
const stack: EscapeEntry[] = [];
let listenerAttached = false;

function dispatchTopmostEscape(e: KeyboardEvent) {
  if (
    e.key !== 'Escape' ||
    e.defaultPrevented ||
    e.isComposing ||
    e.keyCode === 229 ||
    stack.length === 0
  ) {
    return;
  }
  // Sort descending by priority, then LIFO (higher registration id first)
  const ordered = [...stack].sort((a, b) => b.priority - a.priority || b.id - a.id);
  for (const entry of ordered) {
    const handled = entry.handler();
    if (handled !== false) {
      e.preventDefault();
      e.stopImmediatePropagation();
      break;
    }
  }
}

function syncGlobalListener() {
  if (typeof window === 'undefined') return;
  if (stack.length > 0 && !listenerAttached) {
    window.addEventListener('keydown', dispatchTopmostEscape, true);
    listenerAttached = true;
  } else if (stack.length === 0 && listenerAttached) {
    window.removeEventListener('keydown', dispatchTopmostEscape, true);
    listenerAttached = false;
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
    const id = nextLayerId++;
    stack.push({
      id,
      priority,
      handler: () => cbRef.current(),
    });
    syncGlobalListener();
    return () => {
      const idx = stack.findIndex((item) => item.id === id);
      if (idx !== -1) stack.splice(idx, 1);
      syncGlobalListener();
    };
  }, [active, priority]);
}
