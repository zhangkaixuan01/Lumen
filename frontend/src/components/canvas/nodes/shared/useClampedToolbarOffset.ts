import { type RefObject, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useStore, useStoreApi } from '@xyflow/react';
import { clearDockLeft } from '@/lib/dockPlacement';
import type { LumenNode } from '@/types/canvas';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const EDGE_MARGIN_PX = 16;
const MINIMAP_GUARD_W = 236;
const MINIMAP_GUARD_H = 192;

export interface ClampedToolbarLayout {
  offsetX: number;
  offsetY: number;
  nearTopViewport: boolean;
  nearBottomViewport: boolean;
  isCompactZoom: boolean;
}

/**
 * Full viewport-aware layout hook for floating node generation toolbars:
 * - Clamps horizontal `offsetX` against left sidebar, right Agent drawer (`receptionOpen ? receptionWidth : 0`),
 *   and bottom-right minimap (`minimapVisible`) when near bottom-right.
 * - Clamps vertical `offsetY` upward when the floating toolbar would otherwise clip below the bottom viewport edge.
 * - Reports `nearTopViewport` / `nearBottomViewport` so parameter dropdown popovers always stay on-screen
 *   (opening upward when near bottom viewport, and flipping downward only if jammed against top viewport).
 * - Reports `isCompactZoom` (`zoom < 0.45`) so floating prompt toolbars scale down compactly at macro zoom.
 */
export function useToolbarViewportLayout(
  enabled: boolean,
  toolbarRef: RefObject<HTMLDivElement | null>,
): ClampedToolbarLayout {
  const rfStore = useStoreApi<LumenNode>();
  const isCompactZoom = useStore((s) => (enabled ? s.transform[2] < 0.45 : false));
  const [offsetX, setOffsetX] = useState(0);
  const [offsetY, setOffsetY] = useState(0);
  const [nearTopViewport, setNearTopViewport] = useState(false);
  const [nearBottomViewport, setNearBottomViewport] = useState(false);

  // A viewport jump may schedule another measurement before React applies the
  // last requested offset. Only subtract the translation already in the DOM.
  const applied = useRef({ x: 0, y: 0 });
  useLayoutEffect(() => {
    applied.current = enabled ? { x: offsetX, y: offsetY } : { x: 0, y: 0 };
  }, [enabled, offsetX, offsetY]);

  const currentOffsetXRef = useRef(0);
  const currentOffsetYRef = useRef(0);
  const nearTopRef = useRef(false);
  const nearBottomRef = useRef(false);
  const rafRef = useRef<number | null>(null);

  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const receptionWidth = useRuntimeStore((s) => s.receptionWidth);
  const sidebarCollapsed = useRuntimeStore((s) => s.sidebarCollapsed);
  const sidebarWidth = useRuntimeStore((s) => s.sidebarWidth);
  const minimapVisible = useRuntimeStore((s) => s.minimapVisible);

  const measureAndClamp = useCallback(() => {
    const el = toolbarRef.current;
    if (!enabled || !el || typeof window === 'undefined') {
      if (currentOffsetXRef.current !== 0) {
        currentOffsetXRef.current = 0;
        setOffsetX(0);
      }
      if (currentOffsetYRef.current !== 0) {
        currentOffsetYRef.current = 0;
        setOffsetY(0);
      }
      if (nearTopRef.current) {
        nearTopRef.current = false;
        setNearTopViewport(false);
      }
      if (nearBottomRef.current) {
        nearBottomRef.current = false;
        setNearBottomViewport(false);
      }
      return;
    }

    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return;

    // Recover unclamped screen bounds by subtracting our own previously applied translate offsets
    const naturalLeft = rect.left - applied.current.x;
    const naturalRight = rect.right - applied.current.x;
    const naturalTop = rect.top - applied.current.y;
    const naturalBottom = rect.bottom - applied.current.y;
    const toolbarWidth = naturalRight - naturalLeft;
    const toolbarHeight = naturalBottom - naturalTop;

    const stageEl = el.closest('.react-flow') as HTMLElement | null;
    const stageRect = stageEl?.getBoundingClientRect();

    const cvs = useCanvasStore.getState();
    const rt = useRuntimeStore.getState();
    const rightInset = cvs.receptionOpen ? rt.receptionWidth : 0;

    let minLeft = EDGE_MARGIN_PX;
    let maxRight = window.innerWidth - rightInset - EDGE_MARGIN_PX;
    let minTop = 56;
    let maxBottom = window.innerHeight - EDGE_MARGIN_PX;

    if (stageRect && stageRect.width > 0) {
      // Leave room for the creation rail when its column is wide enough.
      const railInset = cvs.canEditActiveCanvas && stageRect.width >= toolbarWidth + 80 ? 64 : EDGE_MARGIN_PX;
      minLeft = Math.max(0, stageRect.left) + railInset;
      maxRight = Math.min(window.innerWidth, stageRect.right) - EDGE_MARGIN_PX;
      minTop = Math.max(0, stageRect.top) + 52;
      maxBottom = Math.min(window.innerHeight, stageRect.bottom) - 56;
    } else {
      const leftInset = rt.sidebarCollapsed ? 0 : rt.sidebarWidth;
      minLeft = leftInset + EDGE_MARGIN_PX;
    }

    // Also respect `--lumen-stage-w` if stageRect extends past computed stage width
    if (stageEl) {
      const stageContainer = stageEl.parentElement;
      const rawStageW = stageContainer
        ? parseFloat(getComputedStyle(stageContainer).getPropertyValue('--lumen-stage-w'))
        : Number.NaN;
      if (Number.isFinite(rawStageW) && rawStageW > 0 && stageRect) {
        maxRight = Math.min(maxRight, stageRect.left + rawStageW - EDGE_MARGIN_PX);
      }
    }

    // Vertical clamping so bottom floating toolbar stays inside visible viewport
    let nextOffsetY = 0;
    if (naturalBottom > maxBottom) {
      nextOffsetY = maxBottom - naturalBottom;
      if (naturalTop + nextOffsetY < minTop) {
        nextOffsetY = minTop - naturalTop;
      }
    } else if (naturalTop < minTop && toolbarHeight < maxBottom - minTop) {
      nextOffsetY = minTop - naturalTop;
    }
    const clampedTop = naturalTop + nextOffsetY;
    const clampedBottom = naturalBottom + nextOffsetY;

    // Account for bottom-right minimap zone when minimap is visible and toolbar sits in lower band
    let effectiveMaxRight = maxRight;
    if (
      rt.minimapVisible &&
      clampedBottom > maxBottom + EDGE_MARGIN_PX - MINIMAP_GUARD_H &&
      maxRight - MINIMAP_GUARD_W > minLeft + 200
    ) {
      effectiveMaxRight = maxRight - MINIMAP_GUARD_W;
    }

    if (stageRect && el.hasAttribute('data-node-actions')) {
      const rail = el.closest('[data-canvas-stage]')?.querySelector('[data-creation-rail]')?.getBoundingClientRect();
      if (rail && rail.top < clampedBottom + 4 && rail.bottom > clampedTop - 4) {
        minLeft = Math.max(minLeft, rail.right + 6);
      }
      el.style.maxWidth = Math.max(48, effectiveMaxRight - minLeft) + 'px';
    }
    const availableWidth = effectiveMaxRight - minLeft;
    let nextOffsetX = 0;
    if (availableWidth <= 0) {
      nextOffsetX = 0;
    } else if (toolbarWidth >= availableWidth) {
      const targetCenter = (minLeft + effectiveMaxRight) / 2;
      const naturalCenter = (naturalLeft + naturalRight) / 2;
      nextOffsetX = targetCenter - naturalCenter;
    } else if (naturalRight > effectiveMaxRight) {
      nextOffsetX = effectiveMaxRight - naturalRight;
      if (naturalLeft + nextOffsetX < minLeft) {
        nextOffsetX = minLeft - naturalLeft;
      }
    } else if (naturalLeft < minLeft) {
      nextOffsetX = minLeft - naturalLeft;
      if (naturalRight + nextOffsetX > effectiveMaxRight) {
        nextOffsetX = effectiveMaxRight - naturalRight;
      }
    }

    if (stageRect && toolbarHeight > 60) {
      const rf = rfStore.getState();
      // Never move the active text field on account of a background insert.
      if (el.contains(document.activeElement)) {
        if (rect.left >= minLeft && rect.right <= effectiveMaxRight) {
          nextOffsetX = applied.current.x;
        }
      } else {
        const localLeft = naturalLeft - stageRect.left;
        nextOffsetX = clearDockLeft(
          localLeft + nextOffsetX, clampedTop - stageRect.top, toolbarWidth, toolbarHeight,
          minLeft - stageRect.left, effectiveMaxRight - stageRect.left, rf.nodes, rf.transform,
        ) - localLeft;
      }
    }

    const roundedX = Math.round(nextOffsetX);
    if (Math.abs(roundedX - currentOffsetXRef.current) >= 1) {
      currentOffsetXRef.current = roundedX;
      setOffsetX(roundedX);
    }

    const roundedY = Math.round(nextOffsetY);
    if (Math.abs(roundedY - currentOffsetYRef.current) >= 1) {
      currentOffsetYRef.current = roundedY;
      setOffsetY(roundedY);
    }

    const nextNearBottom = maxBottom - clampedBottom < 230;
    const nextNearTop = !nextNearBottom && clampedTop - minTop < 220 && maxBottom - clampedBottom >= 230;

    if (nextNearTop !== nearTopRef.current) {
      nearTopRef.current = nextNearTop;
      setNearTopViewport(nextNearTop);
    }
    if (nextNearBottom !== nearBottomRef.current) {
      nearBottomRef.current = nextNearBottom;
      setNearBottomViewport(nextNearBottom);
    }
  }, [enabled, toolbarRef, rfStore]);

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
      if (currentOffsetXRef.current !== 0) {
        currentOffsetXRef.current = 0;
        setOffsetX(0);
      }
      if (currentOffsetYRef.current !== 0) {
        currentOffsetYRef.current = 0;
        setOffsetY(0);
      }
      return;
    }
    measureAndClamp();
    scheduleMeasure();
  }, [
    enabled,
    receptionOpen,
    receptionWidth,
    sidebarCollapsed,
    sidebarWidth,
    minimapVisible,
    isCompactZoom,
    measureAndClamp,
    scheduleMeasure,
  ]);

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
        changed = true;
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

  if (!enabled) {
    return {
      offsetX: 0,
      offsetY: 0,
      nearTopViewport: false,
      nearBottomViewport: false,
      isCompactZoom: false,
    };
  }

  return {
    offsetX,
    offsetY,
    nearTopViewport,
    nearBottomViewport,
    isCompactZoom,
  };
}

/**
 * Backward-compatible horizontal pixel `translateX` clamp offset hook.
 */
export function useClampedToolbarOffset(
  enabled: boolean,
  toolbarRef: RefObject<HTMLDivElement | null>,
): number {
  return useToolbarViewportLayout(enabled, toolbarRef).offsetX;
}
