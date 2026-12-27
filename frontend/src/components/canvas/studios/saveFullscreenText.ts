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
export async function saveFullscreenText(id: string, markdown: string, baseline: TextBaseline): Promise<TextBaseline> {
  const target = captureMediaTarget(id);
  const canvasId = useCanvasStore.getState().activeCanvasId;
  if (!canvasId || !target.editable()) throw new Error('当前画布已切换');
  let receipt: TextBaseline | undefined;
  const write = enqueueNodeMutation(id, async () => {
    if (!target.editable()) throw new Error('节点已切换，请核对后重试');
    const updated = await updateCanvasNodeApi(canvasId, id, {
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
    // The server can repair an obsolete active_version_id on a legacy node.
    // Subsequent autosaves must use the repaired identity, not the open-time ID.
    const saved = updated.output;
    receipt = {
      text: typeof saved.text === 'string' ? saved.text : markdown,
      version: typeof saved.active_version === 'number' ? saved.active_version : baseline.version,
      versionId: typeof saved.active_version_id === 'string' ? saved.active_version_id : null,
    };
    const output = live.data.output;
    if ((output?.text ?? '') !== baseline.text || output?.active_version !== baseline.version ||
        (output?.active_version_id ?? null) !== (baseline.versionId ?? null)) return;
    const next = {
      ...output, text: receipt.text, active_version: receipt.version, active_version_id: receipt.versionId,
      ...(Array.isArray(saved.versions) ? {
        versions: saved.versions,
        versions_trimmed: false,
        versions_count: saved.versions.length,
      } : {}),
    };
    // Same temporal history as a normal edit without a second server write.
    useCanvasStore.setState((s) => ({
      nodes: s.nodes.map((n) => n.id === id && n.type === 'mediaNode'
        ? { ...n, data: { ...n.data, output: next } } : n),
    }));
    const runtime = useRuntimeStore.getState();
    if (markdown.trim() && !runtime.nodeRuntime[id]?.lockedByAgent) {
      runtime.setNodeRuntime(id, { status: 'done', progress: 100, message: '' });
    }
  }, { rethrow: true, canvasId });
  await waitForNodeWrites([id], write);
  if (!target.current() || !receipt) throw new Error('当前画布已切换');
  return receipt;
}
