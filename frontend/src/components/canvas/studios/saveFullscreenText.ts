import { updateCanvasNodeApi } from '@/api/canvasElements';
import { waitForNodeWrites } from '@/store/canvasMutationQueue';
import { enqueueNodeMutation, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { captureMediaTarget } from '../nodes/shared/mediaTarget';

export interface TextBaseline {
  text: string;
  version?: number;
  versionId?: string | null;
}

// Persist only the text, never replay an old version list. Keep unconfirmed
// drafts in the editor so a rejected save cannot leak into the canvas.
export async function saveFullscreenText(id: string, markdown: string, baseline: TextBaseline) {
  const target = captureMediaTarget(id);
  const canvasId = useCanvasStore.getState().activeCanvasId;
  if (!canvasId || !target.editable()) throw new Error('当前画布已切换');
  const write = enqueueNodeMutation(id, async () => {
    if (!target.editable()) throw new Error('节点已切换，请核对后重试');
    await updateCanvasNodeApi(canvasId, id, {
      expected: {
        output_text: baseline.text,
        active_version: baseline.version ?? null,
        active_version_id: baseline.versionId ?? null,
        config: { locked: false },
      },
      output: { text: markdown },
    });
    const live = target.current();
    if (!live) return;
    const output = live.data.output;
    if ((output?.text ?? '') !== baseline.text || output?.active_version !== baseline.version ||
        (output?.active_version_id ?? null) !== (baseline.versionId ?? null)) return;
    // Same temporal history as a normal edit without a second server write.
    useCanvasStore.setState((s) => ({
      nodes: s.nodes.map((n) => n.id === id && n.type === 'mediaNode'
        ? { ...n, data: { ...n.data, output: { ...output, text: markdown } } } : n),
    }));
    const runtime = useRuntimeStore.getState();
    if (markdown.trim() && !runtime.nodeRuntime[id]?.lockedByAgent) {
      runtime.setNodeRuntime(id, { status: 'done', progress: 100, message: '' });
    }
  }, { rethrow: true, canvasId });
  await waitForNodeWrites([id], write);
  if (!target.current()) throw new Error('当前画布已切换');
}
