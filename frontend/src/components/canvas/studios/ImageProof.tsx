import { useEffect, useState } from 'react';
import { hasUnloadedVersions } from '@/store/canvasNodeFactory';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { LumenNode, MediaFacts } from '@/types/canvas';

type Revision = NonNullable<MediaFacts['image_revision']>;

function findBase(nodes: LumenNode[], revision?: Revision) {
  if (!revision) return;
  const source = nodes.find((n) => n.id === revision.id);
  if (!source || source.type !== 'mediaNode' || source.data.modality !== 'image') return;
  const output = source.data.output;
  if (!output) return;
  const matches = output.versions?.filter((v) => v.version === revision.version &&
    (!revision.version_id || v.id === revision.version_id)) ?? [];
  if (matches.length === 1 && matches[0].url) return matches[0].url;
  if (matches.length || output.versions?.length || hasUnloadedVersions(output)) return;
  if (revision.version_id && revision.version_id !== output.active_version_id) return;
  if ((output.active_version ?? 1) === revision.version) return output.url;
}

const corners = ['左上', '右上', '左下', '右下'];

/** Local proof only. Neither the text nor the selected media is ever written back. */
export function ImageProof({ nodes, revision, title, src, surface }: {
  nodes: LumenNode[];
  revision?: Revision;
  title: string;
  src: string;
  surface: string;
}) {
  const [mode, setMode] = useState<'single' | 'layout' | 'compare'>('single');
  const [textId, setTextId] = useState('');
  const [corner, setCorner] = useState(0);
  const [size, setSize] = useState(7);
  const [light, setLight] = useState(true);
  const base = findBase(nodes, revision);
  const parent = nodes.find((n) => n.id === revision?.id);
  const loadId = !base && parent?.type === 'mediaNode' && parent.data.modality === 'image' &&
    hasUnloadedVersions(parent.data.output) ? parent.id : undefined;
  useEffect(() => {
    if (loadId) void useCanvasStore.getState().loadNodeVersions(loadId).catch(() => {});
  }, [loadId]);
  const texts = nodes.flatMap((n) => {
    if (n.type !== 'mediaNode' || n.data.modality !== 'text') return [];
    const raw = n.data.output?.text || n.data.prompt;
    const text = typeof raw === 'string' ? raw.trim() : '';
    if (!text || text.length > 180) return [];
    return [{ id: n.id, title: n.data.title, text }];
  });
  const chosen = textId ? texts.find((t) => t.id === textId) : texts[0];
  const layout = mode === 'layout' && chosen;
  const comparing = mode === 'compare' && base && revision;
  const difference = revision?.difference;
  const control = 'cursor-pointer rounded-md border border-line bg-panel px-2 py-1 hover:bg-control';
  return (
    <div className="flex max-h-full max-w-full flex-col items-center gap-2">
      <div className="flex min-h-0 max-w-full items-center justify-center gap-2">
        {comparing && (
          <figure className="min-w-0">
            <img src={base} alt="编辑底图" className="max-h-[49vh] max-w-full rounded-xl object-contain" />
            <figcaption className="mt-1 text-center text-xs text-fg-muted">底图 v{revision.version}</figcaption>
          </figure>
        )}
        <figure className="min-w-0">
          <div className={`relative overflow-hidden rounded-xl border border-line shadow-lm-lg ${surface}`}>
            <img src={src} alt={title} className={`block max-w-full object-contain ${layout || comparing ? 'max-h-[49vh]' : 'max-h-[62vh]'}`} />
            {layout && (
              <div className="pointer-events-none absolute inset-0 overflow-hidden" style={{ containerType: 'inline-size' }}>
                <div aria-label="试排文字" className="absolute inset-x-[7%] whitespace-pre-wrap break-words font-semibold leading-tight"
                  style={{ [corner >= 2 ? 'bottom' : 'top']: '7%', textAlign: corner % 2 ? 'right' : 'left',
                    fontSize: size + 'cqw', color: light ? '#fff' : '#111' }}>
                  {chosen.text}
                </div>
              </div>
            )}
          </div>
          {comparing && <figcaption className="mt-1 text-center text-xs text-fg-muted">修改结果</figcaption>}
        </figure>
      </div>
      {(texts.length > 0 || revision) && (
        <div className="flex flex-wrap items-center justify-center gap-2 text-xs text-fg" onKeyDown={(e) => {
          if (e.key !== 'Escape') e.stopPropagation();
        }}>
          {revision && (base ? (
            <button className={control} aria-pressed={Boolean(comparing)}
              onClick={() => setMode(comparing ? 'single' : 'compare')}>
              {comparing ? '收起底图' : '对照底图'}
            </button>
          ) : <span className="text-fg-muted">底图 v{revision.version} 暂不可用</span>)}
          {texts.length > 0 && (
            <button className={control} aria-pressed={Boolean(layout)}
              onClick={() => {
                if (!layout) setTextId(chosen?.id ?? texts[0].id);
                setMode(layout ? 'single' : 'layout');
              }}>{layout ? '隐藏试排' : '标题试排'}</button>
          )}
          {layout && <>
            <select aria-label="标题来源" className={control + ' max-w-40'} value={chosen.id} onChange={(e) => setTextId(e.target.value)}>
              {texts.map((t) => <option key={t.id} value={t.id}>{t.title} · {t.text.slice(0, 18)}</option>)}
            </select>
            <select aria-label="标题位置" className={control} value={corner} onChange={(e) => setCorner(Number(e.target.value))}>
              {corners.map((c, i) => <option key={c} value={i}>{c}</option>)}
            </select>
            <label className="flex items-center gap-1">字号
              <input aria-label="标题字号" type="range" min="2" max="15" value={size}
                className="w-20 accent-accent" onChange={(e) => setSize(Number(e.target.value))} />
            </label>
            <button className={control} onClick={() => setLight(!light)}>{light ? '换黑字' : '换白字'}</button>
            <span className="text-fg-muted">仅预览，下载保留原图</span>
          </>}
        </div>
      )}
      {comparing && <p className="text-center text-xs text-fg-muted">
        {revision.protected_outside ? '已保护选区外画面。' : '近似修改，请核对主体和背景。'}
        {difference?.comparable && typeof difference.changed_fraction === 'number'
          ? `缩略图约 ${(100 * difference.changed_fraction).toFixed(1)}% 的像素变化明显，光照和错位也会影响结果。`
          : difference?.comparable === false ? '画幅不同，不比较像素比例。' : ''}
      </p>}
    </div>
  );
}
