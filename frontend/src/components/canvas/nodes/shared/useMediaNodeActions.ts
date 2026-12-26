import { useEffect, useRef, useState } from 'react';
import { saveNodeToAssetsApi } from '@/lib/api';
import { canEditMediaNode } from '@/lib/mediaNodeRules';
import { useCanvasStore } from '@/store/useCanvasStore';
import { getSessionGeneration } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useNodeApprovalState } from './NodeStatusBadges';

export function useMediaNodeActions(id: string, hasContent: boolean, locked?: boolean) {
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const approval = useNodeApprovalState(id, hasContent);
  const canMutateNode = canEditMediaNode(canEditActiveCanvas, locked, approval.lockedByAgent);
  const isHighlighted = useRuntimeStore((s) => s.highlightedNodeId === id);
  const isFlashing = useRuntimeStore((s) => Boolean(s.flashingNodeIds[id]));
  const [ctxMenuPos, setCtxMenuPos] = useState<{ x: number; y: number } | null>(null);
  const [savedFlag, setSavedFlag] = useState(false);
  const resetTimer = useRef<number | undefined>(undefined);
  const request = useRef(0);

  useEffect(() => {
    setSavedFlag(false);
    return () => {
      request.current++;
      window.clearTimeout(resetTimer.current);
    };
  }, [id]);

  const handleSaveAsset = async () => {
    setCtxMenuPos(null);
    const seq = ++request.current;
    const generation = getSessionGeneration();
    const canvasId = useCanvasStore.getState().activeCanvasId;
    const isCurrent = () =>
      seq === request.current && generation === getSessionGeneration() &&
      canvasId === useCanvasStore.getState().activeCanvasId;
    try {
      await saveNodeToAssetsApi(id);
      if (generation !== getSessionGeneration()) return;
      const runtime = useRuntimeStore.getState();
      runtime.bumpLibraryRefresh('assets');
      if (!isCurrent()) return;
      setSavedFlag(true);
      window.clearTimeout(resetTimer.current);
      resetTimer.current = window.setTimeout(() => setSavedFlag(false), 1800);
      runtime.showToast('已保存到素材库', 'success');
      runtime.setComposerBanner({ kind: 'delivered', agentText: '已保存到素材库 (按 L 可随时复用)' });
    } catch (err) {
      if (!isCurrent()) return;
      const msg = err instanceof Error ? err.message : '保存失败';
      const runtime = useRuntimeStore.getState();
      runtime.showToast(msg, 'warning');
      runtime.setComposerBanner({ kind: 'error', text: msg });
    }
  };

  return {
    ...approval, canEditActiveCanvas, canMutateNode, isHighlighted, isFlashing,
    ctxMenuPos, setCtxMenuPos, savedFlag, handleSaveAsset,
  };
}
