import { resolveEffectiveGenerationMode } from '@/lib/generationModeSync';
import { getNavigationSeq, getSessionGeneration } from '@/store/useNavigationStore';
import { useAuthStore } from '@/store/useAuthStore';
import { waitForNodeWrites } from '@/store/canvasMutationQueue';
import { nodePatchQueue } from '@/store/canvasSession';
import { useCanvasStore } from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import type { CanvasCommentItem } from '@/types/canvas';

export interface DispatchCommentsToAgentOptions {
  comments: CanvasCommentItem[];
  /** Optional custom prompt override; defaults to clean human-readable summary without internal IDs. */
  promptOverride?: string;
  /** Whether to include currently selected canvas nodes when dispatching an unlinked blank-canvas comment. */
  includeSelectedNodesWhenUnlinked?: boolean;
  /** Optional target scope label for batch wording (e.g. '节点' vs '画布'). */
  scopeLabel?: '节点' | '画布';
  reviewed?: string;
  bypassByok?: boolean;
  /** Invoked when run submission begins (after BYOK & guard checks pass). */
  onStart?: () => void;
  /** Invoked in finally once submission settles. */
  onFinish?: () => void;
}

// A failed write must stop the dependent Agent call. Whole-canvas reviews
// also depend on pending edits not tied to an explicit selection.
export function waitForReviewWrites(ids: string[] = []) {
  return waitForNodeWrites(ids.length ? ids : Array.from(nodePatchQueue.keys()));
}

export function reviewContext(targets: string[]) {
  const canvas = useCanvasStore.getState();
  const prefs = usePreferencesStore.getState();
  const user = useAuthStore.getState().user;
  const mode = resolveEffectiveGenerationMode(
    canvas.canvasSettings.generation_mode,
    user?.preferences?.generation_mode,
    prefs.generationMode,
  );
  const thread = canvas.threads.find(t => t.id === canvas.activeThreadId)
    ?? canvas.threads.find(t => t.role === 'reception_desk') ?? canvas.threads[0];
  const visible = new Map(canvas.nodes.filter(n => !n.hidden).map(n => [n.id, n]));
  const names = targets.map(id => visible.get(id)?.data.title || id);
  const versions = targets.map(id => {
    const node = visible.get(id);
    if (node?.type !== 'mediaNode') return null;
    const { output, prompt } = node.data;
    return [output?.asset_id, output?.active_version_id, output?.active_version,
      output?.text, prompt];
  });
  const identity = [
    getSessionGeneration(), getNavigationSeq(), user?.id, canvas.activeCanvasId,
    canvas.activeThreadId, thread?.id, mode, prefs.agentModel, prefs.agentThinkingEffort,
    prefs.agentWebSearch, prefs.mediaQualityTier, targets, names, versions,
  ];
  return { identity, names, mode, available: targets.every(id => visible.has(id)) };
}

export function reviewPlan(options: DispatchCommentsToAgentOptions) {
  const canvas = useCanvasStore.getState();
  const live = new Map((canvas.canvasSettings.comments || []).map((c) => [c.id, c]));
  const ids = [...new Set(options.comments.flatMap((c) => (c.node_id ? [c.node_id] : [])))];
  const targets =
    ids.length || !options.includeSelectedNodesWhenUnlinked
      ? ids
      : canvas.nodes.filter((n) => n.selected && !n.hidden && n.type === 'mediaNode').map((n) => n.id);
  const { identity, names, mode, available } = reviewContext(targets);
  const current = options.comments.map((c) => live.get(c.id));
  const valid =
    canvas.canEditActiveCanvas &&
    !!canvas.activeCanvasId &&
    !!current.length &&
    current.every(
      (c, i) =>
        c &&
        !c.resolved &&
        c.text === options.comments[i].text &&
        c.node_id === options.comments[i].node_id,
    ) &&
    available;
  const snapshot = JSON.stringify([
    ...identity,
    current.map((c) => c && [c.id, c.node_id, c.text, c.x, c.y, c.replies?.map((r) => r.text)]),
  ]);
  return { mode, valid, snapshot, names, targets };
}
