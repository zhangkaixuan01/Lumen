import type { MouseEvent } from 'react';

// Move before React removes the chip, while the neighbouring controls still exist.
export function keepRemovalFocus(event: MouseEvent<HTMLElement>, onEmpty: () => void) {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest('button[data-remove]');
  if (!button) return;
  const items = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button[data-remove]:enabled'));
  const index = items.findIndex(el => el === button);
  if (index === -1) return;
  const next = items[index + 1] ?? items[index - 1];
  if (next) next.focus();
  else onEmpty();
}
