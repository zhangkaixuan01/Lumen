import { canEditMediaNode, findUploadTarget } from '@/lib/mediaNodeRules';
import { useCanvasStore } from '@/store/useCanvasStore';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { MediaNodeData } from '@/types/canvas';

// Capture identity, never the editable data. The node may change while uploading
// or waiting for a previous operation in the per-node queue.
export function captureMediaTarget(nodeId: string) {
  const origin = {
    nodeId,
    canvasId: useCanvasStore.getState().activeCanvasId,
    generation: getSessionGeneration(),
  };
  function current() {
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
  async function save(patch: Partial<MediaNodeData>) {
    if (!editable()) return false;
    await useCanvasStore.getState().updateNodeData(nodeId, patch, true, { rethrow: true });
    return Boolean(editable());
  }
  function canReportError() {
    // Another task may now own the runtime status of the same node.
    return Boolean(current() && !useRuntimeStore.getState().nodeRuntime[nodeId]?.lockedByAgent);
  }
  return { current, editable, save, canReportError };
}
