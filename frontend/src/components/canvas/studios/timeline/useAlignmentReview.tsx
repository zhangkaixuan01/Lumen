import { useEffect, useRef, useState } from 'react';
import { fetchTimelineSnapshotApi } from '@/api/timeline';
import { Button, Dialog } from '@/components/ui';
import { LAYERS } from '@/lib/layers';
import { extractRawTimelineSpec } from '@/lib/timelineReferences';
import { getCanvasEpoch } from '@/store/canvasSession';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { timelineSourceKey } from './canvasMedia';
import { planAlignment } from './timelineAlignment';
import type { TimelineStudioContextValue } from './TimelineStudioContext';

type Options = Pick<TimelineStudioContextValue, 'state' | 'playback' | 'resolveMedia' | 'canEdit' | 'canvasId' | 'notify'>;
type Review = {
  epoch: number;
  session: number;
  revision: number;
  project: string | null;
  editable: boolean;
  original: Options['state']['spec'];
  key?: string;
  plan: ReturnType<typeof planAlignment>;
};

function canApply(review: Review, { canvasId, state, canEdit, resolveMedia }: Options) {
  const cs = useCanvasStore.getState();
  if (!useRuntimeStore.getState().storyboardOpen || !state.loaded || cs.activeCanvasId !== canvasId ||
      getCanvasEpoch() !== review.epoch || review.session !== state.getSessionEpoch() ||
      state.getLatestSpec() !== review.original || review.project !== state.getNodeId() ||
      review.revision !== state.getBaseRevision() || state.remoteUpdate || state.saveState === 'conflict' ||
      state.saveState === 'saving' || review.editable !== canEdit || (canEdit && !cs.canEditActiveCanvas)) return false;
  const nodes = new Map(cs.nodes.map(n => [n.id, n]));
  if (review.project) {
    const project = nodes.get(review.project);
    if (!project || project.hidden || Number(extractRawTimelineSpec(project)?.revision) > review.revision) return false;
  }
  // The store can receive a canvas patch before React renders the updated catalog.
  for (const [id, key] of review.plan.updatedSources) {
    const node = nodes.get(id);
    if (node?.type !== 'mediaNode' || node.hidden || timelineSourceKey(node.data.modality, node.data.output) !== key) return false;
  }
  return review.plan.sourceKey === planAlignment(review.original, resolveMedia, review.key).sourceKey;
}

export function useAlignmentReview(open: boolean, options: Options) {
  const { state, notify, canEdit, canvasId, playback, resolveMedia } = options;
  const [review, setReview] = useState<Review | null>(null);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState('');
  const latest = useRef(options);
  latest.current = options;
  const attempt = useRef(0);
  function cancel() {
    attempt.current++;
    setReview(null);
    setError('');
    setChecking(false);
  }
  useEffect(() => {
    if (!open) cancel();
    return () => { attempt.current++; };
  }, [open]);

  function apply(item: Review) {
    if (!canApply(item, latest.current)) {
      if (item.plan.needsReview) setError('工程、素材或权限已变化，请取消后重新核对。');
      else notify('工程、素材或权限已变化，请重新核对。', 'warning');
      return;
    }
    // A late reducer action must not replace an edit queued in the same tick.
    state.commit(current => current === item.original ? item.plan.next : current);
    cancel();
    notify('已对齐 ' + item.plan.count + ' 处素材，可撤销', 'success');
  }

  function requestAlignment(key?: string) {
    if (checking) return;
    if (state.saveState === 'saving' || state.remoteUpdate || state.saveState === 'conflict') {
      notify('请先等待保存完成或处理工程版本冲突。', 'warning');
      return;
    }
    const plan = planAlignment(state.spec, resolveMedia, key);
    if (!plan.count) {
      notify(plan.blocked[0] || '没有可对齐的更新素材，请核对来源。', 'warning');
      return;
    }
    const item: Review = {
      epoch: getCanvasEpoch(), session: state.getSessionEpoch(), revision: state.getBaseRevision(),
      project: state.getNodeId(), editable: canEdit, original: state.spec, key, plan,
    };
    if (!plan.needsReview) {
      void confirm(item);
      return;
    }
    playback.pause();
    setError('');
    setReview(item);
  }

  async function confirm(item: Review) {
    const token = ++attempt.current;
    function reject(message: string) {
      if (item.plan.needsReview) setError(message);
      else notify(message, 'warning');
    }
    if (canvasId && item.project && canEdit) {
      setChecking(true);
      try {
        const sources = item.plan.updatedSources;
        const snap = await fetchTimelineSnapshotApi(canvasId, item.project, null, sources.keys());
        if (token !== attempt.current) return;
        if ((snap.timeline_spec.revision ?? 0) !== item.revision) {
          reject('云端工程修订已变化，未对齐。请同步后重新核对。');
          return;
        }
        for (const [id, key] of sources) {
          const live = snap.alignment_sources?.[id];
          if (!live || timelineSourceKey(live.node_type, live.output) !== key) {
            reject('云端素材已变化或无法核对，未对齐。请同步后重新核对。');
            return;
          }
        }
      } catch {
        if (token === attempt.current) reject('无法核对云端工程与素材，未对齐。请检查权限或稍后重试。');
        return;
      } finally {
        if (token === attempt.current) setChecking(false);
      }
    }
    if (token === attempt.current) apply(item);
  }

  const plan = review?.plan;
  const dialog = open && review && plan ? (
    <Dialog open dataConfirmDialog title="核对素材对齐" zIndex={LAYERS.CONFIRM_DIALOG}
      subtitle={(review.project ? '工程 r' + review.revision : '本地草稿') + ' · 将更新 ' + plan.count + ' 处素材。确认后可一次撤销。'}
      onClose={cancel} footer={<>
        <Button variant="ghost" onClick={cancel}>取消</Button>
        <Button variant="primary" onClick={() => void confirm(review)} disabled={!!error || checking} loading={checking}>
          确认对齐
        </Button>
      </>}>
      <div className="space-y-2.5 break-words text-[13px] leading-relaxed">
        {plan.duration && <p className="font-semibold text-warn">{plan.duration}</p>}
        {plan.changes.map((item, i) => <div key={i} className="rounded-xl border border-line bg-panel px-3 py-2">
          <div className="font-medium">{item.label}</div>
          {item.details.map(detail => <p className={detail.startsWith('v') ? 'text-fg-muted' : 'text-warn'} key={detail}>{detail}</p>)}
        </div>)}
        {[...plan.blocked, ...plan.retained, ...plan.overrun].map((message, i) => (
          <p className="text-fg-muted" key={i}>{message}</p>
        ))}
        {error && <p role="alert" className="text-danger">{error}</p>}
      </div>
    </Dialog>
  ) : null;
  return { requestAlignment, dialog };
}
