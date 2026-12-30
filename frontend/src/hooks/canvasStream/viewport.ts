import type { RuntimeStoreState } from '@/store/runtimeState';

export function canAutoFocus(
  state: Pick<RuntimeStoreState, 'canvasToolMode' | 'localEditingNodeId' | 'fullscreenNodeId' | 'followingUserId' | 'refPickSession'>,
  idleMs: number, interacting: boolean,
) {
  return idleMs >= 3000 && !interacting && !state.localEditingNodeId &&
    state.canvasToolMode === 'select' && !state.followingUserId && !state.refPickSession &&
    !state.fullscreenNodeId && document.visibilityState === 'visible' && document.hasFocus() &&
    !document.activeElement?.closest('input,textarea,select,[contenteditable="true"],[role="textbox"]') &&
    !document.querySelector('[aria-modal="true"],dialog[open],.react-flow__selection,.react-flow__node.dragging');
}

export function observeGestures(signal: AbortSignal, onStart?: () => void) {
  const pressed = new Set<number>();
  let composing = false;
  const opts = { capture: true, signal };
  window.addEventListener('pointerdown', e => {
    pressed.add(e.pointerId);
    onStart?.();
  }, opts);
  for (const type of ['pointerup', 'pointercancel'] as const) {
    window.addEventListener(type, e => pressed.delete(e.pointerId), opts);
  }
  window.addEventListener('compositionstart', () => { composing = true; onStart?.(); }, opts);
  window.addEventListener('compositionend', () => { composing = false; }, opts);
  window.addEventListener('blur', () => { pressed.clear(); composing = false; }, opts);
  return () => composing || pressed.size > 0;
}
