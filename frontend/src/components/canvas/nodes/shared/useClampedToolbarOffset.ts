import { type RefObject, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useStoreApi } from '@xyflow/react';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const EDGE_MARGIN_PX = 16;

/**
 * Measures a floating `<NodeToolbar>` container against the visible central canvas stage
 * (bounded by left edge + 16px and right stage edge minus right Agent drawer width - 16px)
 * and returns a horizontal pixel `translateX` clamp offset so right- or left-edge nodes'
 * floating generation consoles never clip behind the Agent panel or viewport edge.
 */
export function useClampedToolbarOffset(
  enabled: boolean,
  toolbarRef: RefObject<HTMLDivElement | null>,
): number {
  const rfStore = useStoreApi();
  const [offsetX, setOffsetX] = useState(0);
  const currentOffsetRef = useRef(0);
  const rafRef = useRef<number | null>(null);

  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const receptionWidth = useRuntimeStore((s) => s.receptionWidth);
  const sidebarCollapsed = useRuntimeStore((s) => s.sidebarCollapsed);
  const sidebarWidth = useRuntimeStore((s) => s.sidebarWidth);

  const measureAndClamp = useCallback(() => {
    const el = toolbarRef.current;
    if (!enabled || !el || typeof window === 'undefined') {
      if (currentOffsetRef.current !== 0) {
        currentOffsetRef.current = 0;
        setOffsetX(0);
      }
      return;
    }

    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return;

    // Remove our own previously applied translateX to recover the unclamped screen bounds
    const naturalLeft = rect.left - currentOffsetRef.current;
    const naturalRight = rect.right - currentOffsetRef.current;
    const toolbarWidth = naturalRight - naturalLeft;

    const stageEl = el.closest('.react-flow') as HTMLElement | null;
    const stageRect = stageEl?.getBoundingClientRect();

    let minLeft = EDGE_MARGIN_PX;
    let maxRight = window.innerWidth - EDGE_MARGIN_PX;

    if (stageRect && stageRect.width > 0) {
      minLeft = Math.max(0, stageRect.left) + EDGE_MARGIN_PX;
      maxRight = Math.min(window.innerWidth, stageRect.right) - EDGE_MARGIN_PX;
    } else {
      const cvs = useCanvasStore.getState();
      const rt = useRuntimeStore.getState();
      const leftInset = rt.sidebarCollapsed ? 0 : rt.sidebarWidth;
      const rightInset = cvs.receptionOpen ? rt.receptionWidth : 0;
      minLeft = leftInset + EDGE_MARGIN_PX;
      maxRight = window.innerWidth - rightInset - EDGE_MARGIN_PX;
    }

    // Also respect `--lumen-stage-w` if stageRect happens to extend past computed stage width
    if (stageEl) {
      const stageContainer = stageEl.parentElement;
      const rawStageW = stageContainer
        ? parseFloat(getComputedStyle(stageContainer).getPropertyValue('--lumen-stage-w'))
        : Number.NaN;
      if (Number.isFinite(rawStageW) && rawStageW > 0 && stageRect) {
        maxRight = Math.min(maxRight, stageRect.left + rawStageW - EDGE_MARGIN_PX);
      }
    }

    const availableWidth = maxRight - minLeft;
    let nextOffset = 0;
    if (availableWidth <= 0) {
      nextOffset = 0;
    } else if (toolbarWidth >= availableWidth) {
      const targetCenter = (minLeft + maxRight) / 2;
      const naturalCenter = (naturalLeft + naturalRight) / 2;
      nextOffset = targetCenter - naturalCenter;
    } else if (naturalRight > maxRight) {
      nextOffset = maxRight - naturalRight;
      if (naturalLeft + nextOffset < minLeft) {
        nextOffset = minLeft - naturalLeft;
      }
    } else if (naturalLeft < minLeft) {
      nextOffset = minLeft - naturalLeft;
      if (naturalRight + nextOffset > maxRight) {
        nextOffset = maxRight - naturalRight;
      }
    }

    const rounded = Math.round(nextOffset);
    if (Math.abs(rounded - currentOffsetRef.current) >= 1) {
      currentOffsetRef.current = rounded;
      setOffsetX(rounded);
    }
  }, [enabled, toolbarRef]);

  const scheduleMeasure = useCallback(() => {
    if (typeof window === 'undefined') return;
    if (rafRef.current !== null) return;
    rafRef.current = window.requestAnimationFrame(() => {
      rafRef.current = null;
      measureAndClamp();
    });
  }, [measureAndClamp]);

  useLayoutEffect(() => {
    if (!enabled) {
      if (currentOffsetRef.current !== 0) {
        currentOffsetRef.current = 0;
        setOffsetX(0);
      }
      return;
    }
    measureAndClamp();
    scheduleMeasure();
  }, [enabled, receptionOpen, receptionWidth, sidebarCollapsed, sidebarWidth, measureAndClamp, scheduleMeasure]);

  useEffect(() => {
    if (!enabled || typeof window === 'undefined') return;

    const el = toolbarRef.current;
    const stageEl = (el?.closest('.react-flow') as HTMLElement | null) ?? null;

    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(() => {
        scheduleMeasure();
      });
      if (el) ro.observe(el);
      if (stageEl) ro.observe(stageEl);
    }

    const initialState = rfStore.getState();
    let lastTx = initialState.transform[0];
    let lastTy = initialState.transform[1];
    let lastZoom = initialState.transform[2];
    let lastNodesRef = initialState.nodes;
    const readSelectedPosKey = (nodes: typeof initialState.nodes): string => {
      let key = '';
      for (let i = 0; i < nodes.length; i += 1) {
        const n = nodes[i];
        if (n.selected) {
          key += `${n.id}:${n.position.x},${n.position.y};`;
        }
      }
      return key;
    };
    let lastSelectedPosKey = readSelectedPosKey(initialState.nodes);

    const unsubRf = rfStore.subscribe((state) => {
      const [tx, ty, zoom] = state.transform;
      let changed = tx !== lastTx || ty !== lastTy || zoom !== lastZoom;
      if (changed) {
        lastTx = tx;
        lastTy = ty;
        lastZoom = zoom;
      }
      if (state.nodes !== lastNodesRef) {
        lastNodesRef = state.nodes;
        const nextPosKey = readSelectedPosKey(state.nodes);
        if (nextPosKey !== lastSelectedPosKey) {
          lastSelectedPosKey = nextPosKey;
          changed = true;
        }
      }
      if (changed) {
        scheduleMeasure();
      }
    });

    window.addEventListener('resize', scheduleMeasure);
    return () => {
      ro?.disconnect();
      unsubRf();
      window.removeEventListener('resize', scheduleMeasure);
      if (rafRef.current !== null) {
        window.cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
    };
  }, [enabled, toolbarRef, rfStore, scheduleMeasure]);

  return enabled ? offsetX : 0;
}
