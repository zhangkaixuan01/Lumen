import { useCopy } from '@/lib/localeText';
import { currentVersion, duplicateLabel } from '@/lib/nodeIdentity';
import { useCanvasStore } from '@/store/useCanvasStore';

export function TimelineSource({ clip }: { clip: { node_id?: string | null; source_version?: number | null } }) {
  const nodes = useCanvasStore(s => s.nodes);
  const copy = useCopy();
  if (!clip.node_id) return null;
  const node = nodes.find(n => n.id === clip.node_id);
  if (!node) return null; // Offline status already has its own recovery action.
  const recorded = clip.source_version;
  const current = currentVersion(node);
  const name = node.data.title + duplicateLabel(nodes, node.id, copy);
  const text = [name, recorded ? '记录 v' + recorded : null,
    current && current !== recorded ? '当前 v' + current : null].filter(Boolean).join(' · ');
  return <div className="truncate text-caption text-fg-muted" title={text}>{text}</div>;
}
