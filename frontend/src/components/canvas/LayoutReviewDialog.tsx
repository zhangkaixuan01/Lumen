import { useEffect, useState } from 'react';
import { useReactFlow } from '@xyflow/react';
import { Button, Dialog } from '@/components/ui';
import { layoutSource } from '@/lib/canvasLayout';
import type { LayoutReview } from '@/store/canvasLayoutActions';
import { getCanvasEpoch } from '@/store/canvasSession';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

function close() {
  useRuntimeStore.setState({ layoutReview: undefined });
}

function Diagram({ review }: { review: LayoutReview }) {
  const boxes = [...review.fixed, ...review.items.flatMap((i) => [i.before, i.after])];
  const x = Math.min(...boxes.map((b) => b.x)),
    y = Math.min(...boxes.map((b) => b.y));
  const w = Math.max(...boxes.map((b) => b.x + b.width)) - x;
  const h = Math.max(...boxes.map((b) => b.y + b.height)) - y;
  return (
    <div className="grid grid-cols-2 gap-3" aria-hidden="true">
      {(['before', 'after'] as const).map((key) => (
        <div className="rounded-xl bg-control p-3 text-center text-xs text-fg-muted" key={key}>
          <svg className="mb-2 h-28 w-full" viewBox={[x - 6, y - 6, w + 12, h + 12].join(' ')}>
            {review.fixed.map((b, i) => (
              <rect
                key={i}
                {...b}
                rx="8"
                fill="currentColor"
                fillOpacity={0.12}
                stroke="currentColor"
                vectorEffect="non-scaling-stroke"
                strokeDasharray="1 2"
              />
            ))}
            {review.items.map((item) => (
              <rect
                key={item.id}
                {...item[key]}
                rx="8"
                stroke="currentColor"
                vectorEffect="non-scaling-stroke"
                className={key === 'after' ? 'text-accent' : 'text-fg-muted'}
                fill="currentColor"
                fillOpacity={item.group ? 0 : 0.25}
                strokeDasharray={item.group ? '4 3' : undefined}
              />
            ))}
          </svg>
          {key === 'after' ? '整理后' : '整理前'}
        </div>
      ))}
    </div>
  );
}

export function LayoutReviewDialog({ review }: { review: LayoutReview }) {
  const { fitView } = useReactFlow();
  const [limit, setLimit] = useState(25);
  const usable = useCanvasStore((s) => s.activeCanvasId === review.canvasId && s.canEditActiveCanvas);
  const nodes = useCanvasStore((s) => s.nodes);
  const activity = useRuntimeStore((s) => s.nodeRuntime);
  const locked = useRuntimeStore((s) => s.canvasInteractiveLocked);
  const valid =
    usable && !locked && review.epoch === getCanvasEpoch() && review.source === layoutSource(nodes, activity);
  useEffect(() => {
    if (!valid && useRuntimeStore.getState().layoutReview === review) {
      close();
      if (usable) useRuntimeStore.getState().showToast('布局对象已变化，请重新整理', 'info');
    }
  }, [review, valid, usable]);

  if (!valid) return null;
  function confirm() {
    if (!useCanvasStore.getState().confirmLayout(review) || review.groupId) return;
    useRuntimeStore.getState().pauseFollowing();
    requestAnimationFrame(() => {
      if (review.epoch === getCanvasEpoch()) void fitView({ padding: 0.26, maxZoom: 0.82, duration: 0 });
    });
  }
  const frames = review.items.filter((i) => i.group).length;
  return (
    <Dialog
      open
      dataConfirmDialog
      title="整理预览"
      onClose={close}
      subtitle={review.reasons.join(' · ')}
      footer={
        <>
          <Button variant="ghost" onClick={close}>
            取消
          </Button>
          <Button variant="primary" onClick={confirm}>
            确认整理
          </Button>
        </>
      }
    >
      <p className="mb-3 break-words text-sm">
        {review.title} · 移动 {review.items.length - frames} 张卡 · 调整 {frames} 个组框
        {review.fixed.length > 0 && <> · {review.fixed.length} 张保持原位</>}
      </p>
      <Diagram review={review} />
      <p className="my-2 text-xs text-fg-muted">
        {review.fixed.length > 0 ? '灰色点线框表示固定卡。' : ''}以下为变动清单，确认后可一次撤销。
      </p>
      <ul className="max-h-36 overflow-y-auto text-xs">
        {review.items.slice(0, limit).map(({ id, title, group, before, after }) => (
          <li key={id} className="flex justify-between gap-2 border-b border-line py-2">
            <span className="min-w-0 truncate" title={title}>
              {title || '未命名'}
            </span>
            <span className="text-right tabular-nums">
              {Math.round(before.x)}, {Math.round(before.y)} → {Math.round(after.x)}, {Math.round(after.y)}
              {group && (
                <span className="block text-fg-muted">
                  {before.width}×{before.height} → {after.width}×{after.height}
                </span>
              )}
            </span>
          </li>
        ))}
      </ul>
      {limit < review.items.length && (
        <Button size="sm" onClick={() => setLimit(limit + 50)}>
          显示更多
        </Button>
      )}
    </Dialog>
  );
}
