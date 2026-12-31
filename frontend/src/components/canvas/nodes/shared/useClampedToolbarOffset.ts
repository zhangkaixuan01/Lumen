import { type RefObject, useCallback, useLayoutEffect, useRef, useState } from 'react';
import { useStoreApi } from '@xyflow/react';
import { clearDockLeft } from '@/lib/dockPlacement';
import type { LumenNode } from '@/types/canvas';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useToolbarMeasurement } from './useToolbarMeasurement';

const EDGE_MARGIN_PX = 16;
const MINIMAP_GUARD_W = 236;
const MINIMAP_GUARD_H = 192;

/** Only the upper node actions are constrained to the visible stage. */
export function useClampedToolbarOffset(toolbarRef: RefObject<HTMLDivElement | null>) {
  const rfStore = useStoreApi<LumenNode>();
  const [offset, setOffset] = useState({ x: 0, y: 0 });

  // A viewport jump may schedule another measurement before React applies the
  // last requested offset. Only subtract the translation already in the DOM.
  const applied = useRef(offset);
  useLayoutEffect(() => {
    applied.current = offset;
  }, [offset]);

  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const receptionWidth = useRuntimeStore((s) => s.receptionWidth);
  const sidebarCollapsed = useRuntimeStore((s) => s.sidebarCollapsed);
  const sidebarWidth = useRuntimeStore((s) => s.sidebarWidth);
  const minimapVisible = useRuntimeStore((s) => s.minimapVisible);

  const measureAndClamp = useCallback((el: HTMLDivElement) => {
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

    const rightInset = receptionOpen ? receptionWidth : 0;

    let minLeft = EDGE_MARGIN_PX;
    let maxRight = window.innerWidth - rightInset - EDGE_MARGIN_PX;
    let minTop = 56;
    let maxBottom = window.innerHeight - EDGE_MARGIN_PX;

    if (stageRect && stageRect.width > 0) {
      // Leave room for the creation rail when its column is wide enough.
      const railInset = canEditActiveCanvas && stageRect.width >= toolbarWidth + 80 ? 64 : EDGE_MARGIN_PX;
      minLeft = Math.max(0, stageRect.left) + railInset;
      maxRight = Math.min(window.innerWidth, stageRect.right) - EDGE_MARGIN_PX;
      minTop = Math.max(0, stageRect.top) + 52;
      maxBottom = Math.min(window.innerHeight, stageRect.bottom) - 56;
    } else {
      const leftInset = sidebarCollapsed ? 0 : sidebarWidth;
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

    // Keep the upper action strip reachable, including when it wraps.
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
      minimapVisible &&
      clampedBottom > maxBottom + EDGE_MARGIN_PX - MINIMAP_GUARD_H &&
      maxRight - MINIMAP_GUARD_W > minLeft + 200
    ) {
      effectiveMaxRight = maxRight - MINIMAP_GUARD_W;
    }

    if (stageRect) {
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
      // Keep a focused action in place during background inserts.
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

    const x = Math.round(nextOffsetX);
    const y = Math.round(nextOffsetY);
    setOffset(prev => prev.x === x && prev.y === y ? prev : { x, y });
  }, [rfStore, receptionOpen, canEditActiveCanvas, receptionWidth, sidebarCollapsed, sidebarWidth, minimapVisible]);

  useToolbarMeasurement(true, toolbarRef, measureAndClamp);
  return offset;
}
