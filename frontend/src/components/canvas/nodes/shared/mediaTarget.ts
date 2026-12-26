import { executeNodeDirect, readDirectJobs, UnconfirmedSubmission } from '@/api/canvasElements';
import { isJsonValueEqual } from '@/store/canvasHistory';
import { waitForNodeWrites } from '@/store/canvasMutationQueue';
import { canEditMediaNode, findUploadTarget, videoDraftSource } from '@/lib/mediaNodeRules';
import { useCanvasStore } from '@/store/useCanvasStore';
import { getCanvasEpoch } from '@/store/canvasSession';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { MediaNodeData } from '@/types/canvas';

// Capture identity, never the editable data. The node may change while uploading
// or waiting for a previous operation in the per-node queue.
export function captureMediaTarget(nodeId: string, requiredSourceId?: string) {
  let ownsSubmission = () => true;
  const epoch = getCanvasEpoch();
  const origin = {
    nodeId,
    canvasId: useCanvasStore.getState().activeCanvasId,
    generation: getSessionGeneration(),
  };
  function current() {
    if (epoch !== getCanvasEpoch()) return;
    return findUploadTarget(origin, useCanvasStore.getState(), getSessionGeneration());
  }
  function editable() {
    const node = current();
    if (!node) return;
    const { canEditActiveCanvas } = useCanvasStore.getState();
    const runtime = useRuntimeStore.getState().nodeRuntime[nodeId];
    if (!canEditMediaNode(canEditActiveCanvas, node.data.locked, runtime?.lockedByAgent)) {
      throw new Error('节点已锁定或画布权限已变更，请刷新后重试');
    }
    return node;
  }
  async function save(patch: Partial<MediaNodeData>, inputIds: string[] = []) {
    if (!editable()) return false;
    const write = useCanvasStore.getState().updateNodeData(nodeId, patch, true, { rethrow: true });
    await waitForNodeWrites([nodeId, ...inputIds], write);
    return Boolean(editable());
  }
  async function submit(
    patch: Partial<MediaNodeData>,
    prompt: string,
    model?: string,
    params?: Record<string, unknown>,
    onSaved?: () => void,
  ) {
    const references = () => {
      const { nodes, edges } = useCanvasStore.getState();
      const links = edges.filter((edge) => edge.target === nodeId);
      if (requiredSourceId && !links.some((edge) => edge.source === requiredSourceId)) {
        throw new Error('未能连接来源节点，请核对引用后重试');
      }
      if (!links.length) return [];
      const sources = new Map(nodes.map((node) => [node.id, node]));
      return links.map(({ source, data }) => {
        const node = sources.get(source);
        if (node?.type !== 'mediaNode') throw new Error('引用节点已不存在，请核对后重试');
        const output = node.data.output;
        return {
          source, slot: data?.slot, relation: data?.relation,
          url: output?.url, text: output?.text,
          version: output?.active_version, versionId: output?.active_version_id,
        };
      });
    };
    const draft = params?.draft_task_id ? videoDraftSource(editable()?.data.output) : undefined;
    if (draft && (!draft.draft || draft.task !== params?.draft_task_id)) {
      throw new Error('样片版本已变更，请核对后重试');
    }
    const inputs = references();
    // Ownership starts before the edit can yield. A collaborator may start a
    // different run while our save is queued, even if the save later fails.
    const owner = useRuntimeStore.getState().nodeRuntime[nodeId];
    ownsSubmission = () => owner === useRuntimeStore.getState().nodeRuntime[nodeId];
    // The store applies our own edit synchronously. Compare with that snapshot,
    // not the display data from before the edit or the provider-only options.
    const pending = save(patch, inputs.map((edge) => edge.source));
    const expected = current()?.data;
    if (!(await pending) || !ownsSubmission()) return false;
    const latest = editable()?.data;
    if (!latest || !expected) return false;
    if (expected.prompt !== latest.prompt || expected.model !== latest.model ||
        !isJsonValueEqual(expected.params, latest.params) ||
        (draft && !isJsonValueEqual(draft, videoDraftSource(latest.output))) ||
        !isJsonValueEqual(inputs, references())) {
      throw new Error('生成参数或引用已变更，请核对后重试');
    }
    onSaved?.();
    try {
      await executeNodeDirect(nodeId, prompt, model, params);
    } catch (error) {
      if (!(error instanceof UnconfirmedSubmission) || !current() || !ownsSubmission()) throw error;
      // Resolve an ambiguous acknowledgement with a read, never a second POST.
      const rows = await readDirectJobs(origin.canvasId, [error.requestId], AbortSignal.timeout?.(7000))
        .catch(() => undefined);
      if (!current()) return false;
      const receipt = rows?.[error.requestId];
      if (receipt?.node_id !== nodeId) throw error;
      if (receipt.status === 'failed') throw new Error('生成未成功，请核对任务状态');
      if (receipt.status === 'cancelled' || receipt.status === 'superseded') return false;
      if (!['queued', 'running', 'done'].includes(receipt.status)) throw error;
    }
    return Boolean(current());
  }
  function canReportError() {
    // Another task may now own the runtime status of the same node.
    return Boolean(current() && ownsSubmission() && !useRuntimeStore.getState().nodeRuntime[nodeId]?.lockedByAgent);
  }
  return { current, editable, save, submit, canReportError };
}
