import { runtimeBag } from './runtimeSession';

const PANEL_WIDTHS_KEY = 'lumen_panel_widths_v1';

export const SIDEBAR_MIN_WIDTH = 200;
export const SIDEBAR_MAX_WIDTH = 360;
export const SIDEBAR_COLLAPSE_AT = 176;

export const RECEPTION_MIN_WIDTH = 310;
export const RECEPTION_MAX_WIDTH = 620;
export const RECEPTION_COLLAPSE_AT = 284;

export function getDefaultSidebarWidth(): number {
  if (typeof window === 'undefined') return 220;
  return Math.round(Math.min(248, Math.max(208, window.innerWidth * 0.13)));
}

export function getDefaultReceptionWidth(): number {
  if (typeof window === 'undefined') return 380;
  return Math.round(Math.min(420, Math.max(340, window.innerWidth * 0.214)));
}

export function clampPanelWidthsToViewport(
  sidebarWidth: number,
  receptionWidth: number,
  viewportWidth?: number,
): { sidebarWidth: number; receptionWidth: number } {
  let sw = Math.min(SIDEBAR_MAX_WIDTH, Math.max(SIDEBAR_MIN_WIDTH, Math.round(sidebarWidth)));
  let rw = Math.min(RECEPTION_MAX_WIDTH, Math.max(RECEPTION_MIN_WIDTH, Math.round(receptionWidth)));
  const vw =
    viewportWidth ?? (typeof window !== 'undefined' ? window.innerWidth : 1440);
  const maxCombined = Math.max(SIDEBAR_MIN_WIDTH + RECEPTION_MIN_WIDTH, vw - 440);
  if (sw + rw > maxCombined) {
    const excess = sw + rw - maxCombined;
    const reduceRw = Math.min(excess, rw - RECEPTION_MIN_WIDTH);
    rw -= reduceRw;
    const rem = excess - reduceRw;
    if (rem > 0) {
      sw = Math.max(SIDEBAR_MIN_WIDTH, sw - rem);
    }
  }
  return { sidebarWidth: sw, receptionWidth: rw };
}

function readInitialPanelWidths(): { sidebarWidth: number; receptionWidth: number } {
  const fallback = clampPanelWidthsToViewport(
    getDefaultSidebarWidth(),
    getDefaultReceptionWidth(),
  );
  if (typeof window === 'undefined') return fallback;
  try {
    const raw = window.localStorage.getItem(PANEL_WIDTHS_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw) as { sidebarWidth?: number; receptionWidth?: number };
    return clampPanelWidthsToViewport(
      typeof parsed.sidebarWidth === 'number' ? parsed.sidebarWidth : fallback.sidebarWidth,
      typeof parsed.receptionWidth === 'number' ? parsed.receptionWidth : fallback.receptionWidth,
    );
  } catch {
    return fallback;
  }
}

function writePanelWidthsNow(sidebarWidth: number, receptionWidth: number): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(
      PANEL_WIDTHS_KEY,
      JSON.stringify({ sidebarWidth, receptionWidth }),
    );
  } catch {
    // ignore storage quota errors
  }
}

export function persistPanelWidths(sidebarWidth: number, receptionWidth: number): void {
  if (typeof window === 'undefined') return;
  runtimeBag.pendingPanelWidths = { sidebarWidth, receptionWidth };
  if (runtimeBag.panelWidthPersistTimer !== null) {
    window.clearTimeout(runtimeBag.panelWidthPersistTimer);
  }
  runtimeBag.panelWidthPersistTimer = window.setTimeout(() => {
    runtimeBag.panelWidthPersistTimer = null;
    if (runtimeBag.pendingPanelWidths) {
      const { sidebarWidth: sw, receptionWidth: rw } = runtimeBag.pendingPanelWidths;
      runtimeBag.pendingPanelWidths = null;
      writePanelWidthsNow(sw, rw);
    }
  }, 200);
}

export function flushPersistPanelWidths(): void {
  if (runtimeBag.panelWidthPersistTimer !== null && typeof window !== 'undefined') {
    window.clearTimeout(runtimeBag.panelWidthPersistTimer);
    runtimeBag.panelWidthPersistTimer = null;
  }
  if (runtimeBag.pendingPanelWidths) {
    const { sidebarWidth, receptionWidth } = runtimeBag.pendingPanelWidths;
    runtimeBag.pendingPanelWidths = null;
    writePanelWidthsNow(sidebarWidth, receptionWidth);
  }
}

export const initialPanelWidths = readInitialPanelWidths();
