import { useEffect, useMemo, useRef, useState } from 'react';
import { useReactFlow } from '@xyflow/react';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { RefPickSession } from '@/store/runtimeState';
import type { LumenNode, LumenMediaNode } from '@/types/canvas';
import { pixelSize, versionLabel } from '@/lib/mediaFacts';
import type { FrameRefItem } from './nodes/videoNodeRules';

export function frameCandidates(nodes: LumenNode[], query: string) {
  const key = query.trim().toLowerCase();
  return nodes.filter((n): n is LumenMediaNode => !n.hidden && n.type === 'mediaNode' &&
    n.data.modality === 'image' && !!(n.data.output?.url || n.data.output?.thumbnail_url) &&
    (!key || versionLabel(n).toLowerCase().includes(key)));
}

export function frameShape(width?: number, height?: number) {
  if (!width || !height || width <= 0 || height <= 0) return '待确认';
  const gcd = (a: number, b: number): number => b ? gcd(b, a % b) : a;
  const divisor = gcd(width, height);
  return `${width / divisor}:${height / divisor}`;
}

function useShape(frame: FrameRefItem | null) {
  return useCanvasStore(s => {
    if (!frame?.sourceNodeId) return '待确认';
    const node = s.nodes.find(n => n.id === frame.sourceNodeId);
    const out = node?.type === 'mediaNode' ? node.data.output : null;
    return frameShape(out?.width, out?.height);
  });
}

export function FrameFormat({ ratio, first, last }: {
  ratio: string; first: FrameRefItem | null; last: FrameRefItem | null;
}) {
  const start = useShape(first);
  const end = useShape(last);
  return <span className="text-[11px] text-fg-muted">
    手选 {ratio} · {first && `首帧 ${start} · `}{last && `尾帧 ${end} · `}
    {first || last ? '模型自动对齐，输出比例待定，可能裁切。移除帧后恢复手选' : '绑定后模型自动对齐，可能裁切'}
  </span>;
}

export function FrameCandidates({ session }: { session: RefPickSession }) {
  const [query, setQuery] = useState('');
  const [limit, setLimit] = useState(24);
  const nodes = useCanvasStore(s => s.nodes);
  const candidates = useMemo(() => frameCandidates(nodes, query), [nodes, query]);
  const selected = session.selectedSourceIds[0];
  const { fitView, getViewport, setViewport } = useReactFlow();
  const original = useRef(getViewport());
  const canvas = useRef(useCanvasStore.getState().activeCanvasId);
  useEffect(() => () => {
    if (canvas.current === useCanvasStore.getState().activeCanvasId) void setViewport(original.current, { duration: 0 });
  }, [setViewport]);
  return <div className="pointer-events-auto mb-2 w-[min(620px,92vw)] rounded-xl border border-line bg-panel/95 p-2.5 text-xs text-fg shadow-lm-lg"
    onPointerDown={e => e.stopPropagation()} onClick={e => e.stopPropagation()}>
    <div className="mb-2 flex flex-wrap items-center gap-2">
      <input value={query} onChange={e => { setQuery(e.target.value); setLimit(24); }}
        aria-label="搜索首尾帧图片" placeholder={`搜索图片 · ${candidates.length} 张`}
        className="w-36 rounded-md border border-line bg-control px-2 py-1" />
      {session.frameRatio && <span className="text-fg-muted">原比例 {session.frameRatio} · 模型自动对齐，可能裁切</span>}
      <button type="button" className="ml-auto text-accent" onClick={() => void setViewport(original.current)}>回到目标</button>
    </div>
    <div className="flex gap-2 overflow-x-auto">
      {!candidates.length && <span>暂无匹配的图片，可更换关键词或取消后先添加图片。</span>}
      {candidates.slice(0, limit).map(node => {
        const out = node.data.output!;
        const title = versionLabel(node);
        return <div key={node.id} className="w-28 shrink-0">
          <button type="button" aria-pressed={selected === node.id} title={title} aria-label={title}
            onClick={() => useRuntimeStore.getState().toggleRefPickSource(node.id)}
            className="w-full rounded-lg border border-line p-1 hover:bg-hover aria-pressed:border-accent aria-pressed:bg-accent-soft">
            <img loading="lazy" className="h-14 w-full rounded object-contain" src={out.thumbnail_url || out.url} alt="" />
            <div className="truncate">{title}</div>
            <div className="text-[10px] text-fg-muted">{pixelSize(out.width, out.height)} · {frameShape(out.width, out.height)}</div>
          </button>
          <div className="mt-1 flex justify-around text-[11px] text-accent">
            <button type="button" onClick={() => void fitView({ nodes: [{ id: node.id }], maxZoom: 1, duration: 0 })}>定位</button>
            <button type="button" onClick={() => {
              const rt = useRuntimeStore.getState();
              rt.cancelRefPickSession();
              rt.openImageStudio(node.id, 'crop');
            }}>先裁副本</button>
          </div>
        </div>;
      })}
      {limit < candidates.length && <button className="shrink-0" onClick={() => setLimit(limit + 24)}>更多图片</button>}
    </div>
  </div>;
}
