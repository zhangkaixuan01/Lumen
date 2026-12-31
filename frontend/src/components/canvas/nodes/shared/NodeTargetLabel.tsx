import { useCopy } from '@/lib/localeText';
import { nodeLabel } from '@/lib/nodeIdentity';
import { useCanvasStore } from '@/store/useCanvasStore';

export function NodeTargetLabel({ id, labelId }: { id: string; labelId?: string }) {
  const copy = useCopy();
  const title = useCanvasStore(s => {
    const node = s.nodes.find(n => n.id === id);
    return node && nodeLabel(s.nodes, node, copy);
  });
  if (!title) return null;
  return (
    <div id={labelId} className={labelId ? 'mb-1 flex items-baseline justify-center gap-1.5 text-caption' :
      'mx-1.5 mb-1 truncate border-b border-line py-1.5 text-caption font-medium text-fg-muted'} title={title}>
      {labelId && <span className="shrink-0 font-medium text-accent">{copy('直接编辑', '直接編輯', 'Edit directly')}</span>}
      <span className="truncate text-fg-muted">{title}</span>
    </div>
  );
}
