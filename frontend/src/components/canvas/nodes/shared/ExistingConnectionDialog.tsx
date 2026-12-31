import { useEffect, useRef, useState } from 'react';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { getCanvasEpoch } from '@/store/canvasSession';
import { validateCanvasConnection } from '@/lib/connectionValidator';
import { nodeLabel } from '@/lib/nodeIdentity';
import { useCopy } from '@/lib/localeText';
import type { EdgeSlotType, LumenMediaNode } from '@/types/canvas';
import { Dialog } from '@/components/ui';

export function ExistingConnectionDialog({ anchor, side, close }: {
  anchor: string; side: 'left' | 'right'; close: () => void;
}) {
  const copy = useCopy();
  const field = useRef<HTMLInputElement>(null);
  useEffect(() => { field.current?.focus({ preventScroll: true }); }, []);
  const [epoch] = useState(getCanvasEpoch);
  const [query, setQuery] = useState('');
  const [limit, setLimit] = useState(24);
  const nodes = useCanvasStore(s => s.nodes);
  const edges = useCanvasStore(s => s.edges);
  const runtime = useRuntimeStore(s => s.nodeRuntime);
  const isUpstream = side === 'left';
  const owner = nodes.find(n => n.id === anchor);
  if (owner?.type !== 'mediaNode' || epoch !== getCanvasEpoch()) return null;

  const names = {
    image: copy('图像', '圖像', 'Image'), video: copy('视频', '影片', 'Video'),
    text: copy('文本', '文字', 'Text'), audio: copy('音频', '音訊', 'Audio'),
  };
  const slots = {
    first_frame: copy('首帧', '首幀', 'First frame'), last_frame: copy('尾帧', '尾幀', 'Last frame'),
    reference: copy('参考', '參考', 'Reference'), video_ref: copy('视频参考', '影片參考', 'Video reference'),
    audio_drive: copy('音频驱动', '音訊驅動', 'Audio drive'),
  };
  const keyword = query.trim().toLowerCase();
  const matches = nodes.filter((n): n is LumenMediaNode => n.type === 'mediaNode' && n.id !== anchor &&
    !n.hidden && (!keyword || (names[n.data.modality] + nodeLabel(nodes, n, copy)).toLowerCase().includes(keyword)));
  const searchLabel = copy('搜索已有节点', '搜尋現有節點', 'Search existing nodes');
  return (
    <Dialog open onClose={close} maxWidthClass="max-w-[440px]"
      title={isUpstream ? copy('选择上游节点', '選擇上游節點', 'Select an input')
        : copy('连接到已有节点', '連接至現有節點', 'Connect to existing node')}
      subtitle={nodeLabel(nodes, owner, copy)}>
      <input type="search" ref={field} aria-label={searchLabel} placeholder={searchLabel}
        className="mb-3 w-full rounded-[10px] border border-line bg-control px-3 py-2 text-body text-fg"
        value={query} onChange={e => { setQuery(e.target.value); setLimit(24); }} />
      <div className="divide-y divide-line">
        {!matches.length && <p className="py-3 text-label text-fg-muted">{copy('没有匹配的节点','沒有相符的節點','No matching nodes')}</p>}
        {matches.slice(0, limit).map(n => {
          const [source, target] = isUpstream ? [n, owner] : [owner, n];
          const pair = { sourceId: source.id, targetId: target.id, nodes, edges, nodeRuntimeById: runtime };
          const check = validateCanvasConnection(pair);
          const title = nodeLabel(nodes, n, copy);
          // Preserve the validator's implicit mode when the auto-assigned slot is
          // chosen. An explicit slot can require a different conversion.
          const options = new Map<EdgeSlotType | undefined, { requested?: EdgeSlotType; notice?: string }>();
          const locked = runtime[target.id]?.lockedByAgent;
          if (!locked && check.ok) options.set(check.resolvedSlot, { notice: check.adaptationNotice });
          if (!locked && source.data.modality === 'image' && target.data.modality === 'video') {
            for (const requestedSlot of ['first_frame', 'last_frame', 'reference'] as const) {
              const candidate = validateCanvasConnection({ ...pair, requestedSlot });
              if (candidate.ok && candidate.resolvedSlot === requestedSlot && !options.has(requestedSlot)) {
                options.set(requestedSlot, { requested: requestedSlot, notice: candidate.adaptationNotice });
              }
            }
          }
          return (
            <div key={n.id} className="flex flex-wrap items-center gap-2 py-2.5">
              <div className="min-w-0 flex-1 basis-36 text-label font-medium text-fg [overflow-wrap:anywhere]">
                <span className="mr-2 text-caption text-fg-muted">{names[n.data.modality]}</span>{title}
              </div>
              {[...options].map(([slot, { requested }]) => {
                const frame = slot === 'first_frame' || slot === 'last_frame';
                const replacing = frame && target.data.params?.[slot + '_url'];
                const action = (replacing ? copy('替换', '替換', 'Replace ') : '') +
                  (slot ? slots[slot] : copy('连接', '連接', 'Connect'));
                return <button key={slot ?? 'default'} type="button" aria-label={action + ' · ' + title}
                  className="lm-action min-h-8 rounded-[8px] bg-control px-3 text-label font-medium text-accent hover:bg-chosen"
                  onClick={() => {
                    const canvas = useCanvasStore.getState();
                    if (epoch !== getCanvasEpoch() || !canvas.canEditActiveCanvas ||
                        useRuntimeStore.getState().nodeRuntime[target.id]?.lockedByAgent) return;
                    if (canvas.onConnect({ source: source.id, target: target.id, sourceHandle: null, targetHandle: null },
                      requested ? { slot: requested } : undefined)) close();
                  }}>{action}</button>;
              })}
              {!options.size && <p className="w-full text-caption text-fg-muted">{locked
                ? copy('Agent 正在编辑目标', 'Agent 正在編輯目標', 'Agent is editing the target')
                : check.reason}</p>}
              {[...options].map(([slot, { notice }]) => notice &&
                <p key={'notice-' + slot} className="w-full text-caption text-warn">
                  {slot && options.size > 1 && slots[slot] + ' · '}{notice}
                </p>)}
            </div>
          );
        })}
      </div>
      {matches.length > limit && <button type="button" className="lm-action text-label text-accent"
        onClick={() => setLimit(limit + 24)}>{copy('显示更多', '顯示更多', 'Show more')}</button>}
    </Dialog>
  );
}
