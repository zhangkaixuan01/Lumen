// Local User Timing only. Correlate these marks with usage records by ID,
// without retaining prompts, URLs or provider responses.
const stages = ['submit', 'first-feedback', 'approval-shown', 'approval-left', 'queued', 'worker-start',
  'task-returned', 'output', 'image-in-view', 'poster-in-view', 'audio-controls-in-view', 'perceive', 'reply', 'download'] as const;
type Stage = typeof stages[number];
type Delivery = { runId: string; nodeId: string; version: number };
const pending = new Map<string, Delivery>();
const limit = 32;
const firstFeedback = new Set<string>();

export function markGeneration(stage: Stage, runId?: string | null, nodeId?: string, version?: number, startTime?: number) {
  if (!runId || typeof globalThis.performance?.mark !== 'function') return;
  const key = 'lumen:' + stage;
  try {
    if (stage === 'first-feedback') {
      if (firstFeedback.has(runId)) return;
      firstFeedback.add(runId);
      if (firstFeedback.size > limit) firstFeedback.delete(firstFeedback.values().next().value!);
    }
    if (performance.getEntriesByName(key, 'mark').length >= limit) performance.clearMarks(key);
    performance.mark(key, { startTime, detail: { runId, nodeId, version } });
    if (stage === 'output' && nodeId && version) {
      pending.delete(nodeId);
      pending.set(nodeId, { runId, nodeId, version });
      if (pending.size > limit) pending.delete(pending.keys().next().value!);
    }
  } catch {
    // Partial User Timing implementations must never stop an event.
  }
}

// A preview may already be mounted offscreen. Only count it after a paint
// opportunity, while visible and still associated with the delivered version.
export function markPreviewInView(
  nodeId: string,
  version: number | undefined,
  element: HTMLElement | null,
  stage: 'image-in-view' | 'poster-in-view' | 'audio-controls-in-view',
) {
  const delivery = pending.get(nodeId);
  if (!element || !delivery || delivery.version !== version || typeof requestAnimationFrame !== 'function') return;
  requestAnimationFrame(() => {
    if (pending.get(nodeId) !== delivery || !element.isConnected || document.hidden) return;
    if (stage !== 'audio-controls-in-view') {
      const image = element as HTMLImageElement;
      if (!image.complete || !image.naturalWidth) return;
    }
    const rect = element.getBoundingClientRect();
    if (rect.bottom <= 0 || rect.right <= 0 || rect.left >= innerWidth || rect.top >= innerHeight) return;
    pending.delete(nodeId);
    markGeneration(stage, delivery.runId, nodeId, version);
  });
}

export function markImageInView(nodeId: string, version: number | undefined, image: HTMLImageElement) {
  markPreviewInView(nodeId, version, image, 'image-in-view');
}

export function clearGenerationTimings() {
  pending.clear();
  firstFeedback.clear();
  try {
    for (const stage of stages) globalThis.performance?.clearMarks?.('lumen:' + stage);
  } catch {
    // A missing API must not interfere with closing the stream.
  }
}
