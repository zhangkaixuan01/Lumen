import { useLayoutEffect, type RefObject } from 'react';

const selector = 'button, a[href], input, textarea, select, details > summary, [tabindex], [contenteditable="true"], video[controls], audio[controls]';

export function nextTabIndex(index: number, count: number, reverse: boolean) {
  if (!count) return -1;
  if (index < 0) return reverse ? count - 1 : 0;
  return (index + (reverse ? -1 : 1) + count) % count;
}

export function useDialogFocus(ref: RefObject<HTMLElement | null>, open: boolean) {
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
      if (e.key !== 'Tab' || e.defaultPrevented || !ownsFocus()) return;
      const items = controls();
      const current = items.indexOf(document.activeElement as HTMLElement);
      e.preventDefault();
      (items[nextTabIndex(current, items.length, e.shiftKey)] ?? root).focus();
    };
    const onFocus = (e: FocusEvent) => {
      if (e.target instanceof Node && !root.contains(e.target) && ownsFocus()) focus(controls()[0]);
    };
    if (ownsFocus() && !root.contains(previous)) focus(controls()[0]);
    document.addEventListener('keydown', onTab, true);
    document.addEventListener('focusin', onFocus, true);
    return () => {
      document.removeEventListener('keydown', onTab, true);
      document.removeEventListener('focusin', onFocus, true);
      if (!root.contains(document.activeElement) && document.activeElement !== document.body) return;
      if (previous?.isConnected && !previous.closest('[inert]') && !previous.matches(':disabled')) focus(previous);
      if (document.activeElement === document.body || root.contains(document.activeElement)) {
        document.querySelector<HTMLElement>('[data-canvas-stage]')?.focus({ preventScroll: true });
      }
    };
  }, [open, ref]);
}
