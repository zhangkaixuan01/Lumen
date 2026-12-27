// Local User Timing only. Correlate these marks with usage records by ID,
// without retaining prompts, URLs or provider responses.
const stages = ['output', 'image-in-view', 'perceive', 'reply'] as const;
type Stage = typeof stages[number];
type Delivery = { runId: string; nodeId: string; version: number };
const pending = new Map<string, Delivery>();
const limit = 32;

export function markGeneration(stage: Stage, runId?: string, nodeId?: string, version?: number) {
  if (!runId || typeof globalThis.performance?.mark !== 'function') return;
  const key = 'lumen:' + stage;
  try {
    if (performance.getEntriesByName(key, 'mark').length >= limit) performance.clearMarks(key);
    performance.mark(key, { detail: { runId, nodeId, version } });
    if (stage === 'output' && nodeId && version) {
      pending.delete(nodeId);
      pending.set(nodeId, { runId, nodeId, version });
      if (pending.size > limit) pending.delete(pending.keys().next().value!);
    }
  } catch {
    // Partial User Timing implementations must never stop an event.
  }
}

// A lazy-loaded image can be ready offscreen. Only mark the frame if the
// delivered version is still mounted in the viewport, once per delivery.
export function markImageInView(nodeId: string, version: number | undefined, image: HTMLImageElement) {
  const delivery = pending.get(nodeId);
  if (!delivery || delivery.version !== version || typeof requestAnimationFrame !== 'function') return;
  requestAnimationFrame(() => {
    if (pending.get(nodeId) !== delivery || !image.isConnected || !image.complete ||
        image.naturalWidth === 0 || document.hidden) return;
    const rect = image.getBoundingClientRect();
    if (rect.bottom <= 0 || rect.right <= 0 || rect.left >= innerWidth || rect.top >= innerHeight) return;
    pending.delete(nodeId);
    markGeneration('image-in-view', delivery.runId, nodeId, version);
  });
}

export function clearGenerationTimings() {
  pending.clear();
  try {
    for (const stage of stages) globalThis.performance?.clearMarks?.('lumen:' + stage);
  } catch {
    // A missing API must not interfere with closing the stream.
  }
}
