import { activeTarget } from '@/lib/timelineTarget';
import { getCanvasStoreState } from './canvasStoreRegistry';
import { draftKey, dropDraft, readDraft, saveDraft } from './tabDrafts';
import type { ComposerThreadDraftEntry, RuntimeStoreState } from './runtimeState';

export function composerKey(threadId: string) {
  const canvas = getCanvasStoreState();
  if (!canvas?.canEditActiveCanvas || !canvas.threads.some((t) => t.id === threadId)) return '';
  return draftKey('composer', canvas.activeCanvasId, threadId);
}

export function restoreComposer(threadId: string, inMemory?: ComposerThreadDraftEntry) {
  const saved = inMemory ?? readDraft<ComposerThreadDraftEntry>(composerKey(threadId));
  if (!saved || typeof saved.draft !== 'string' || !Array.isArray(saved.refNodeIds) ||
      !Array.isArray(saved.mentionLinkedNodeIds) || !Array.isArray(saved.styleRefs)) return;
  const nodes = new Set(getCanvasStoreState()?.nodes.map((n) => n.id));
  const refs = saved.refNodeIds.filter((id) => nodes.has(id));
  const linked = saved.mentionLinkedNodeIds.filter((id) => nodes.has(id));
  const missing = refs.length !== saved.refNodeIds.length || linked.length !== saved.mentionLinkedNodeIds.length;
  return {
    timelineTarget: activeTarget(saved.timelineTarget, refs),
    draft: saved.draft,
    literalCharacterIds: Array.isArray(saved.literalCharacterIds) ? saved.literalCharacterIds.filter(x => typeof x === 'string') : [],
    refNodeIds: refs,
    mentionLinkedNodeIds: linked,
    styleRefs: saved.styleRefs.filter((s) => typeof s?.style_id === 'string' && typeof s.title === 'string'),
    missing,
  };
}

// React may already have unmounted the composer when a tab is refreshed.
export function persistComposer(state: RuntimeStoreState, prev: RuntimeStoreState) {
  const tid = state.activeComposerThreadId;
  if (!tid || (tid === prev.activeComposerThreadId &&
    state.timelineTarget === prev.timelineTarget && state.composerDraft === prev.composerDraft && state.composerRefNodeIds === prev.composerRefNodeIds &&
    state.composerMentionLinkedNodeIds === prev.composerMentionLinkedNodeIds &&
    state.literalCharacterIds === prev.literalCharacterIds && state.composerStyleRefs === prev.composerStyleRefs)) return;
  const key = composerKey(tid);
  if (!key) return;
  const entry: ComposerThreadDraftEntry = {
    timelineTarget: state.timelineTarget, literalCharacterIds: state.literalCharacterIds,
    draft: state.composerDraft, refNodeIds: state.composerRefNodeIds,
    mentionLinkedNodeIds: state.composerMentionLinkedNodeIds, styleRefs: state.composerStyleRefs,
  };
  if (entry.draft || entry.refNodeIds.length || entry.mentionLinkedNodeIds.length || entry.styleRefs.length) {
    saveDraft(key, entry);
  } else dropDraft(key);
}
