import { useLayoutEffect, useRef, type RefObject } from 'react';

const selector = 'button, a[href], input, textarea, select, details > summary, [tabindex], [contenteditable="true"], video[controls], audio[controls]';

export function nextTabIndex(index: number, count: number, reverse: boolean) {
  if (!count) return -1;
  if (index < 0) return reverse ? count - 1 : 0;
  return (index + (reverse ? -1 : 1) + count) % count;
}

export function useDialogFocus(ref: RefObject<HTMLElement | null>, open: boolean, restoreSelector?: string) {
  useLayoutEffect(() => {
    const root = ref.current;
    if (!open || !root) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const controls = () => Array.from(root.querySelectorAll<HTMLElement>(selector)).filter(el =>
      (el.tabIndex >= 0 || el.matches('[contenteditable="true"]:not([tabindex])')) &&
      !el.matches(':disabled') && !el.closest('[inert],[aria-hidden="true"]') &&
      el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden');
    const ownsFocus = () => {
      const layer = Number(root.style.zIndex || 0);
      return !Array.from(document.querySelectorAll<HTMLElement>('[aria-modal="true"],dialog[open]'))
        .some(el => el !== root && !el.contains(root) && el.getClientRects().length &&
          !el.inert && (el.matches('dialog[open]') || Number(el.style.zIndex) > layer ||
            (Number(el.style.zIndex) === layer && !!(root.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING))));
    };
    const focus = (el?: HTMLElement) => (el ?? root).focus({ preventScroll: true });
    const onTab = (e: KeyboardEvent) => {
      if (e.key !== 'Tab' || e.defaultPrevented || e.isComposing || e.keyCode === 229 || !ownsFocus()) return;
      const items = controls();
      const active = document.activeElement as HTMLElement;
      // A manually focused inactive tab occupies its group's single Tab stop.
      const current = items.findIndex(item => item === active ||
        (active.matches('[role="tab"]') && item.matches('[role="tab"]') &&
          item.parentElement === active.parentElement));
      e.preventDefault();
      (items[nextTabIndex(current, items.length, e.shiftKey)] ?? root).focus();
    };
    const onFocus = (e: FocusEvent) => {
      if (e.target instanceof Node && !root.contains(e.target) && ownsFocus()) focus(controls()[0]);
    };
    if (ownsFocus() && !root.contains(previous)) {
      const items = controls();
      const tab = items.find(el => el.matches('[role="tab"][aria-selected="true"][aria-controls]'));
      // Capture the opener before moving focus. The HTML autoFocus attribute runs too early.
      focus(items.find(el => el.hasAttribute('data-dialog-initial')) ?? tab ?? items[0]);
      tab?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    }
    document.addEventListener('keydown', onTab, true);
    document.addEventListener('focusin', onFocus, true);
    return () => {
      document.removeEventListener('keydown', onTab, true);
      document.removeEventListener('focusin', onFocus, true);
      if (!root.contains(document.activeElement) && document.activeElement !== document.body) return;
      if (previous?.isConnected && !previous.closest('[inert]') && !previous.matches(':disabled')) focus(previous);
      if (document.activeElement === document.body || root.contains(document.activeElement)) {
        const restore = restoreSelector && Array.from(document.querySelectorAll<HTMLElement>(restoreSelector))
          .find(el => el.getClientRects().length && !el.closest('[inert]'));
        (restore || document.querySelector<HTMLElement>('[data-canvas-stage]'))?.focus({ preventScroll: true });
      }
    };
  }, [open, ref, restoreSelector]);
}

// A fading dialog can stay mounted for the transition. Release canvas shortcuts
// and remove its controls from the tab order as soon as it closes.
export function modalDialogProps(open: boolean) {
  return { role: 'dialog', 'aria-modal': open, inert: !open || undefined } as const;
}

export function useModalFocus(open: boolean, restoreSelector?: string) {
  const ref = useRef<HTMLDivElement>(null);
  useDialogFocus(ref, open, restoreSelector);
  return { ref, tabIndex: -1, ...modalDialogProps(open) };
}
