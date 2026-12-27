import type { ComposerBanner, RuntimeActionContext, RuntimeStoreState, SubmittedPrompt } from './runtimeState';
import { registerKnownStyleMeta } from './styleReferences';

// In-memory only. A prompt may include attachment, annotation and custom style references.
const MAX_RECENT_SUBMISSIONS = 32;

export function createSubmissionActions({ set }: RuntimeActionContext):
  Pick<RuntimeStoreState, 'rememberPrompt' | 'bindPromptRun'> {
  return {
    rememberPrompt: (snapshot) => {
      if (snapshot.styleRefs?.length) registerKnownStyleMeta(snapshot.styleRefs);
      set((state) => ({
        submittedPrompts: [...state.submittedPrompts.slice(1 - MAX_RECENT_SUBMISSIONS), snapshot],
      }));
    },
    bindPromptRun: (launchId, response) => {
      // Queued steers share the parent's run ID. They must never replace its original prompt.
      if (!response.run_id || response.status === 'queued') return;
      set((state) => ({
        submittedPrompts: state.submittedPrompts.map((entry) =>
          entry.launchId === launchId && entry.canvasId === response.canvas_id
            ? { ...entry, runId: response.run_id, threadId: response.thread_id || entry.threadId }
            : entry,
        ),
      }));
    },
  };
}

export function promptForFailure(
  submissions: SubmittedPrompt[],
  banner: ComposerBanner | null,
  canvasId: string | null,
): SubmittedPrompt | undefined {
  if (banner?.kind !== 'error' || !banner.retry || !canvasId) return;
  const key = banner.retry;
  // Compare in launch order. HTTP responses can arrive in the opposite order.
  for (let i = submissions.length - 1; i >= 0; i -= 1) {
    const entry = submissions[i];
    if (entry.canvasId !== canvasId) continue;
    if ('launchId' in key) {
      if (entry.launchId === key.launchId) return entry;
    } else if (key.runId && entry.runId === key.runId && entry.threadId === key.threadId) {
      return entry;
    }
  }
}
