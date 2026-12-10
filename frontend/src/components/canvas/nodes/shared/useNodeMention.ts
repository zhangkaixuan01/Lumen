import {
  type ChangeEvent,
  type KeyboardEvent,
  type MouseEvent,
  type RefObject,
  useMemo,
  useState,
} from 'react';
import {
  type AtMentionCandidate,
  type AtMentionMatch,
  buildAtMentionCandidates,
  detectAtMentionAtCursor,
  spliceAtMention,
} from '@/components/common/AtMentionMenu';
import { mergeActiveCharacterCards, useCanvasStore } from '@/store/useCanvasStore';
import type { NodeModality } from '@/types/canvas';

export interface UseNodeMentionOptions {
  nodeId: string;
  localPrompt: string;
  setLocalPrompt: (next: string) => void;
  promptInputRef: RefObject<HTMLTextAreaElement | null>;
  allowedModalities?: NodeModality[];
}

export function useNodeMention({
  nodeId,
  localPrompt,
  setLocalPrompt,
  promptInputRef,
  allowedModalities,
}: UseNodeMentionOptions) {
  const [atMatch, setAtMatch] = useState<AtMentionMatch | null>(null);
  const [atActiveIdx, setAtActiveIdx] = useState(0);

  const folderCharacterCards = useCanvasStore((s) => s.folderCharacterCards);
  const canvasCharacterCards = useCanvasStore((s) => s.canvasCharacterCards);

  const mergedCharacters = useMemo(
    () => mergeActiveCharacterCards(folderCharacterCards, canvasCharacterCards),
    [folderCharacterCards, canvasCharacterCards],
  );

  const getEligibleNodes = () =>
    useCanvasStore
      .getState()
      .nodes.filter(
        (n) =>
          n.id !== nodeId &&
          n.type === 'mediaNode' &&
          !n.hidden &&
          (!allowedModalities || allowedModalities.includes(n.data.modality)),
      );

  const mentionCandidates: AtMentionCandidate[] = atMatch
    ? buildAtMentionCandidates(getEligibleNodes(), atMatch.query, {
        excludeNodeId: nodeId,
        includeGroups: false,
        characterCards: mergedCharacters,
      })
    : [];

  const syncMentionAtCaret = (el: HTMLTextAreaElement) => {
    const m = detectAtMentionAtCursor(el.value, el.selectionStart, {
      nodes: getEligibleNodes(),
      characterCards: mergedCharacters,
    });
    setAtMatch((prev) => {
      if (!m) return null;
      if (prev && prev.startIndex === m.startIndex && prev.query === m.query) {
        return prev.endIndex === m.endIndex ? prev : m;
      }
      setAtActiveIdx(0);
      return m;
    });
  };

  const handlePromptChange = (e: ChangeEvent<HTMLTextAreaElement>) => {
    const val = e.target.value;
    setLocalPrompt(val);
    const m = detectAtMentionAtCursor(val, e.target.selectionStart, {
      nodes: getEligibleNodes(),
      characterCards: mergedCharacters,
    });
    setAtMatch(m);
    if (m) setAtActiveIdx(0);
  };

  const handlePromptClick = (e: MouseEvent<HTMLTextAreaElement>) => {
    syncMentionAtCaret(e.currentTarget);
  };

  const handlePromptKeyUp = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (
      e.key === 'Escape' ||
      e.key === 'Enter' ||
      e.key === 'Shift' ||
      e.key === 'Control' ||
      e.key === 'Alt' ||
      e.key === 'Meta' ||
      e.key === 'CapsLock' ||
      (atMatch &&
        mentionCandidates.length > 0 &&
        (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Tab'))
    ) {
      return;
    }
    syncMentionAtCaret(e.currentTarget);
  };

  const insertMentionCandidate = (picked: AtMentionCandidate) => {
    if (picked.kind === 'character') {
      if (atMatch) {
        const { nextText, nextCaret } = spliceAtMention(
          localPrompt,
          atMatch,
          picked.card.name,
        );
        setLocalPrompt(nextText);
        void useCanvasStore.getState().updateNodeData(nodeId, { prompt: nextText });
        setAtMatch(null);
        requestAnimationFrame(() => {
          if (promptInputRef.current) {
            promptInputRef.current.focus();
            promptInputRef.current.setSelectionRange(nextCaret, nextCaret);
          }
        });
      } else {
        setAtMatch(null);
        promptInputRef.current?.focus();
      }
      return;
    }

    const pickedNode = picked.node;
    if (pickedNode.type === 'mediaNode') {
      useCanvasStore.getState().onConnect({
        source: pickedNode.id,
        target: nodeId,
        sourceHandle: null,
        targetHandle: null,
      });
    }
    const nodeTitle =
      pickedNode.data.title ||
      (pickedNode.type === 'mediaNode' ? pickedNode.data.modality : '分组');
    if (atMatch) {
      const { nextText, nextCaret } = spliceAtMention(localPrompt, atMatch, nodeTitle);
      setLocalPrompt(nextText);
      void useCanvasStore.getState().updateNodeData(nodeId, { prompt: nextText });
      setAtMatch(null);
      requestAnimationFrame(() => {
        if (promptInputRef.current) {
          promptInputRef.current.focus();
          promptInputRef.current.setSelectionRange(nextCaret, nextCaret);
        }
      });
    } else {
      setAtMatch(null);
      promptInputRef.current?.focus();
    }
  };

  const handleMentionKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>): boolean => {
    if (!atMatch) return false;
    if (e.key === 'Escape') {
      if (mentionCandidates.length === 0) {
        setAtMatch(null);
        return false;
      }
      e.preventDefault();
      setAtMatch(null);
      return true;
    }
    if (mentionCandidates.length === 0) return false;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setAtActiveIdx((prev) => (prev + 1) % mentionCandidates.length);
      return true;
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault();
      setAtActiveIdx(
        (prev) => (prev - 1 + mentionCandidates.length) % mentionCandidates.length,
      );
      return true;
    }
    if ((e.key === 'Enter' || e.key === 'Tab') && !e.nativeEvent.isComposing) {
      e.preventDefault();
      const picked =
        mentionCandidates[Math.min(atActiveIdx, mentionCandidates.length - 1)];
      if (picked) insertMentionCandidate(picked);
      return true;
    }
    return false;
  };

  return {
    atMatch,
    setAtMatch,
    atActiveIdx,
    setAtActiveIdx,
    mentionCandidates,
    handlePromptChange,
    handlePromptClick,
    handlePromptKeyUp,
    handleMentionKeyDown,
    insertMentionCandidate,
  };
}
