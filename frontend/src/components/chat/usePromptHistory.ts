import { type KeyboardEvent, useCallback, useEffect, useRef } from 'react';
import type { ReceptionMessage } from '@/types/canvas';

interface UsePromptHistoryOptions {
  /** Returns messages for the current conversation thread (read on demand to avoid extra renders). */
  getMessages: () => ReceptionMessage[];
  /** Scope identifier (e.g. `${canvasId}:${threadId}`); resets browse state whenever it changes. */
  scopeKey: string;
  /** Current textarea string value. */
  value: string;
  /** Called when Up/Down recalls a prompt or restores the user's draft. */
  onApplyValue: (nextValue: string) => void;
  /** Returns the active textarea element for caret placement. */
  getTextarea: () => HTMLTextAreaElement | null;
}

function collectUserPromptHistory(messages: ReceptionMessage[]): string[] {
  const out: string[] = [];
  for (const m of messages) {
    if (m.role !== 'user') continue;
    const raw = m.content ?? '';
    if (!raw.trim()) continue;
    // Skip consecutive identical prompts so ArrowUp always moves to a distinct question.
    if (out.length > 0 && out[out.length - 1] === raw) continue;
    out.push(raw);
  }
  return out;
}

function resolveCurrentHistoryIndex(
  history: string[],
  offsetFromEnd: number,
  recalledText: string | null,
): number {
  const rawIdx = history.length - 1 - offsetFromEnd;
  const clampedIdx = Math.max(0, Math.min(history.length - 1, rawIdx));
  if (recalledText === null || history[clampedIdx] === recalledText) {
    return clampedIdx;
  }
  const maxDist = Math.max(clampedIdx, history.length - 1 - clampedIdx);
  for (let d = 1; d <= maxDist; d += 1) {
    if (clampedIdx - d >= 0 && history[clampedIdx - d] === recalledText) {
      return clampedIdx - d;
    }
    if (clampedIdx + d < history.length && history[clampedIdx + d] === recalledText) {
      return clampedIdx + d;
    }
  }
  return clampedIdx;
}

/**
 * Terminal-style Up/Down prompt history navigation for Agent chat composers.
 *
 * - Empty input or caret at position 0 + ArrowUp: recalls previous user questions (newest -> oldest),
 *   saving any unsent draft so ArrowDown past the newest question restores it.
 * - While browsing an unmodified recalled question, pressing ArrowUp/ArrowDown again at either caret
 *   boundary (start or end) immediately steps through history even on wrapped/multiline prompts.
 * - Clicking into the middle of a recalled prompt or editing any character exits history mode cleanly
 *   so native multiline cursor navigation is never hijacked.
 */
export function usePromptHistory({
  getMessages,
  scopeKey,
  value,
  onApplyValue,
  getTextarea,
}: UsePromptHistoryOptions) {
  const offsetFromEndRef = useRef<number>(-1);
  const savedDraftRef = useRef<string>('');
  const recalledTextRef = useRef<string | null>(null);

  const resetHistory = useCallback(() => {
    offsetFromEndRef.current = -1;
    savedDraftRef.current = '';
    recalledTextRef.current = null;
  }, []);

  useEffect(() => {
    resetHistory();
  }, [scopeKey, resetHistory]);

  const placeCaretAtEnd = useCallback(
    (expectedLength: number) => {
      requestAnimationFrame(() => {
        const el = getTextarea();
        if (!el) return;
        const pos = Math.min(expectedLength, el.value.length);
        el.setSelectionRange(pos, pos);
        el.scrollTop = el.scrollHeight;
      });
    },
    [getTextarea],
  );

  const handleHistoryKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>): boolean => {
      if (
        e.defaultPrevented ||
        e.nativeEvent.isComposing ||
        e.keyCode === 229 ||
        e.shiftKey ||
        e.ctrlKey ||
        e.altKey ||
        e.metaKey
      ) {
        return false;
      }
      if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') {
        return false;
      }

      // Self-heal if external edits (e.g. voice dictation, mention insertion) changed the recalled text.
      if (
        offsetFromEndRef.current !== -1 &&
        recalledTextRef.current !== null &&
        value !== recalledTextRef.current
      ) {
        offsetFromEndRef.current = -1;
        recalledTextRef.current = null;
      }

      const el = e.currentTarget;
      const selStart = el.selectionStart ?? 0;
      const selEnd = el.selectionEnd ?? 0;

      const isUnmodifiedRecall =
        offsetFromEndRef.current !== -1 &&
        recalledTextRef.current !== null &&
        value === recalledTextRef.current;

      const history = collectUserPromptHistory(getMessages());
      if (history.length === 0) {
        if (offsetFromEndRef.current !== -1) {
          if (
            selStart === selEnd &&
            e.key === 'ArrowDown' &&
            (selStart === value.length || (isUnmodifiedRecall && selStart === 0))
          ) {
            const restored = savedDraftRef.current;
            resetHistory();
            e.preventDefault();
            e.stopPropagation();
            onApplyValue(restored);
            placeCaretAtEnd(restored.length);
            return true;
          }
          resetHistory();
        }
        return false;
      }

      if (selStart !== selEnd) return false;

      if (e.key === 'ArrowUp') {
        const canStepPrev =
          value.length === 0 ||
          selStart === 0 ||
          (isUnmodifiedRecall && selStart === value.length);
        if (!canStepPrev) return false;

        let nextIdx: number;
        if (offsetFromEndRef.current === -1) {
          savedDraftRef.current = value;
          nextIdx = history.length - 1;
        } else {
          const currentIdx = resolveCurrentHistoryIndex(
            history,
            offsetFromEndRef.current,
            recalledTextRef.current,
          );
          if (currentIdx <= 0) {
            offsetFromEndRef.current = history.length - 1;
            e.preventDefault();
            e.stopPropagation();
            return true;
          }
          nextIdx = currentIdx - 1;
        }

        const nextText = history[nextIdx];
        offsetFromEndRef.current = history.length - 1 - nextIdx;
        recalledTextRef.current = nextText;
        e.preventDefault();
        e.stopPropagation();
        onApplyValue(nextText);
        placeCaretAtEnd(nextText.length);
        return true;
      }

      // ArrowDown: only active while browsing history
      if (offsetFromEndRef.current === -1) return false;
      const canStepNext =
        selStart === value.length || (isUnmodifiedRecall && selStart === 0);
      if (!canStepNext) return false;

      const currentIdx = resolveCurrentHistoryIndex(
        history,
        offsetFromEndRef.current,
        recalledTextRef.current,
      );
      if (currentIdx < history.length - 1) {
        const nextIdx = currentIdx + 1;
        const nextText = history[nextIdx];
        offsetFromEndRef.current = history.length - 1 - nextIdx;
        recalledTextRef.current = nextText;
        e.preventDefault();
        e.stopPropagation();
        onApplyValue(nextText);
        placeCaretAtEnd(nextText.length);
        return true;
      }

      // Stepping past the newest history entry restores the saved draft.
      const restored = savedDraftRef.current;
      resetHistory();
      e.preventDefault();
      e.stopPropagation();
      onApplyValue(restored);
      placeCaretAtEnd(restored.length);
      return true;
    },
    [getMessages, onApplyValue, placeCaretAtEnd, resetHistory, value],
  );

  return {
    handleHistoryKeyDown,
    resetHistory,
  };
}
