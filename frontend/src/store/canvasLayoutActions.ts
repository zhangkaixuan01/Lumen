import { batchUpdateCanvasNodesApi } from '@/lib/api';
import { rememberLayout } from './canvasHistory';
import { layoutBaselines } from '@/api/editBaselines';
import { layoutSource, planLayout, type LayoutPlan } from '@/lib/canvasLayout';
import type { LumenNode } from '@/types/canvas';
import { getCanvasEpoch } from './canvasSession';
import type { CanvasActionContext, CanvasStoreState } from './canvasState';
import { useRuntimeStore } from './useRuntimeStore';

export interface LayoutReview extends LayoutPlan {
  canvasId: string;
  epoch: number;
  expected: Record<string, Record<string, unknown>>;
}

type Actions = Pick<CanvasStoreState, 'reviewCanvasLayout' | 'arrangeGroupNodes' | 'confirmLayout'>;

export function createCanvasLayoutActions({
  get,
  set,
  enqueueBatchNodeMutation,
  getHistory,
}: CanvasActionContext): Actions {
  function apply(review: LayoutReview) {
    const state = get();
    const runtime = useRuntimeStore.getState();
    if (
      !state.canEditActiveCanvas ||
      review.canvasId !== state.activeCanvasId ||
      review.epoch !== getCanvasEpoch() ||
      runtime.canvasInteractiveLocked ||
      review.source !== layoutSource(state.nodes, runtime.nodeRuntime)
    ) {
      runtime.showToast('布局对象或编辑权限已变化，请重新整理', 'info');
      return false;
    }

    const changes = new Map(review.items.map((item) => [item.id, item]));
    set((draft) => {
      for (const node of draft.nodes) {
        const item = changes.get(node.id);
        if (!item) continue;
        const { x, y, width, height } = item.after;
        node.position = { x, y };
        if (node.type === 'groupNode') node.style = { ...node.style, width, height };
      }
    });
    const entry = getHistory().pastStates.at(-1);
    if (entry?.nodes === state.nodes) rememberLayout(entry, review.dependencies);
    const updates = review.items.map(({ id, group, before, after }) => ({
      id,
      ...(before.x !== after.x ? { position_x: after.x } : {}),
      ...(before.y !== after.y ? { position_y: after.y } : {}),
      ...(group && before.width !== after.width ? { width: after.width } : {}),
      ...(group && before.height !== after.height ? { height: after.height } : {}),
    }));
    void enqueueBatchNodeMutation(review.dependencies, () =>
      batchUpdateCanvasNodesApi(review.canvasId, updates, review.expected),
    );
    return true;
  }

  function start(target: string | LumenNode[]) {
    const state = get();
    const canvasId = state.activeCanvasId;
    const runtime = useRuntimeStore.getState();
    if (!canvasId || !state.canEditActiveCanvas || runtime.canvasInteractiveLocked || runtime.layoutReview)
      return false;
    const plan = planLayout(state.nodes, runtime.nodeRuntime, target);
    if (!plan) {
      runtime.showToast('没有可移动的对象或布局已整齐', 'info');
      return false;
    }
    if (plan.dependencies.length > 5000) {
      runtime.showToast('一次最多整理 5000 个对象，请分组整理', 'warning');
      return false;
    }
    const nodes = new Map(state.nodes.map((n) => [n.id, n]));
    const expected = layoutBaselines(canvasId, plan.dependencies, nodes);
    const review = { ...plan, canvasId, epoch: getCanvasEpoch(), expected };
    if (!plan.reasons.length) return apply(review);
    useRuntimeStore.setState({ layoutReview: review });
    return false;
  }

  return {
    arrangeGroupNodes: start,
    reviewCanvasLayout: start,
    confirmLayout: (review) => {
      if (useRuntimeStore.getState().layoutReview !== review) return false;
      useRuntimeStore.setState({ layoutReview: undefined });
      return apply(review);
    },
  };
}
