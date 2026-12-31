import { canEditMediaNode, versionOutput } from '@/lib/mediaNodeRules';
import { indirectUses, versionImpact } from '@/lib/versionImpact';
import { extractRawTimelineSpec, sourceVersion } from '@/lib/timelineReferences';
import { studioSourceKey } from '@/lib/mediaIdentity';
import { getCanvasEpoch, nodeVersionSwitchSeq } from './canvasSession';
import { useRuntimeStore } from './useRuntimeStore';
import { useCanvasStore } from './useCanvasStore';

type Entry = 'header' | 'fullscreen' | 'annotation';

export interface VersionReview {
  nodeId: string;
  version: number;
  entry: Entry;
  canvasId: string | null;
  epoch: number;
  preview?: number;
  title: string;
  source: string;
  choice: string;
  revision: unknown;
  hasFile: boolean;
  impact: ReturnType<typeof versionImpact>;
  paths?: ReturnType<typeof indirectUses>;
  refreshed?: boolean;
}

function inspect(nodeId: string, version: number, entry: Entry): VersionReview | undefined {
  const cs = useCanvasStore.getState();
  const rt = useRuntimeStore.getState();
  const node = cs.nodes.find(n => n.id === nodeId);
  if (node?.type !== 'mediaNode' || node.hidden ||
      !canEditMediaNode(cs.canEditActiveCanvas, node.data.locked, rt.nodeRuntime[nodeId]?.lockedByAgent)) return;
  const out = node.data.output;
  const choices = out?.versions?.filter(v => v.version === version);
  if (!sourceVersion(version) || choices?.length !== 1 || out?.active_version === version) return;
  const picked = choices[0];
  return {
    nodeId, version, entry, canvasId: cs.activeCanvasId, epoch: getCanvasEpoch(),
    preview: rt.fullscreenPreviewVersion, title: node.data.title,
    // Selecting a version can replace in-place text and restore a saved prompt.
    source: JSON.stringify([studioSourceKey(out), node.data.modality, out?.text, picked.prompt ? node.data.prompt : null]),
    choice: JSON.stringify([studioSourceKey(versionOutput(picked, out)), picked.text, picked.prompt, !!picked.url]),
    revision: extractRawTimelineSpec(node)?.revision,
    hasFile: node.data.modality === 'text' || (typeof picked.url === 'string' && !!picked.url.trim()),
    impact: versionImpact(cs.nodes, cs.edges, nodeId),
  };
}

export function requestVersionChange(nodeId: string, version: number, entry: Entry) {
  const review = inspect(nodeId, version, entry);
  if (!review) {
    useRuntimeStore.getState().showToast('节点或版本已不可用，请重新核对。', 'warning');
    return;
  }
  const { wires, projects, unknown, derived } = review.impact;
  if (entry !== 'fullscreen' && review.hasFile && !wires && !projects.length && !unknown.length && !derived.length) {
    void applyVersionChange(review);
    return;
  }
  useRuntimeStore.setState({ versionReview: review });
}

function withPaths(review: VersionReview) {
  const { nodes, edges } = useCanvasStore.getState();
  return { ...review, paths: indirectUses(nodes, edges, review.nodeId, review.impact) };
}

export function expandVersionReview(review: VersionReview) {
  if (recheckVersionReview(review)) useRuntimeStore.setState({ versionReview: withPaths(review) });
}

function relationshipKey(review: VersionReview) {
  // Labels can change independently of the referenced node, slot or clip.
  return JSON.stringify([review.impact, review.paths], (key, value) => key === 'title' ? undefined : value);
}

// Snapshot only on demand. Canvas dragging and typing never rebuild this index.
export function recheckVersionReview(review: VersionReview) {
  const rt = useRuntimeStore.getState();
  if (rt.versionReview !== review) return false;
  const fresh = inspect(review.nodeId, review.version, review.entry);
  if (!fresh || review.epoch !== fresh.epoch || review.canvasId !== fresh.canvasId ||
      review.source !== fresh.source || review.choice !== fresh.choice || review.revision !== fresh.revision ||
      (review.entry === 'fullscreen' && (rt.fullscreenNodeId !== review.nodeId || review.preview !== fresh.preview))) {
    useRuntimeStore.setState({ versionReview: undefined });
    rt.showToast('节点、版本或编辑权限已变化，请重新核对。', 'warning');
    return false;
  }
  const checked = review.paths ? withPaths(fresh) : fresh;
  if (relationshipKey(review) !== relationshipKey(checked)) {
    useRuntimeStore.setState({ versionReview: { ...checked, refreshed: true } });
    return false;
  }
  return true;
}

export async function applyVersionChange(review: VersionReview) {
  const pending = useCanvasStore.getState().switchNodeActiveVersion(review.nodeId, review.version);
  const sequence = nodeVersionSwitchSeq.get(review.nodeId);
  const ok = await pending;
  if (getCanvasEpoch() !== review.epoch || useCanvasStore.getState().activeCanvasId !== review.canvasId ||
      nodeVersionSwitchSeq.get(review.nodeId) !== sequence) return;
  const rt = useRuntimeStore.getState();
  if (!ok) {
    rt.showToast('未能确认版本切换，请重新核对。', 'warning');
    return;
  }
  if (review.entry === 'fullscreen' && rt.fullscreenNodeId === review.nodeId && rt.fullscreenPreviewVersion === review.preview) {
    rt.openFullscreenNode(review.nodeId, false);
  }
  rt.showToast('已将 v' + review.version + ' 设为主版本', 'success');
}
