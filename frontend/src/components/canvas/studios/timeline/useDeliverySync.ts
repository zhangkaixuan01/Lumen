import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchCanvasDetail } from '@/api/workspace';
import { getCanvasEpoch, getCanvasSessionGeneration } from '@/store/canvasSession';
import { needsTimelineEdit } from '@/store/timelineJobs';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { TimelineRenderJob } from '@/api/timeline';

// Persistence is acknowledged by the job. Retry only the local read, never the render or adoption.
export function useDeliverySync(job?: TimelineRenderJob) {
  const [failure, setFailure] = useState('');
  const sequence = useRef(0);
  const id = job?.status === 'done' && job.result?.url && needsTimelineEdit(job) ? job.result.node_id : null;
  const canvas = job?.canvas_id;
  const jobId = job?.job_id;
  // A concurrent event can deliver the same video before or after the read fails.
  // For a history-only save the active version must stay untouched.
  const delivered = useCanvasStore(state => {
    if (!id || failure !== jobId || state.activeCanvasId !== canvas || !job?.result?.url) return false;
    const node = state.nodes.find(n => n.id === id);
    if (node?.type !== 'mediaNode') return false;
    const { url, spec_overwritten } = job.result;
    const output = node.data.output;
    return output?.url === url ||
      (spec_overwritten === false && !!output?.versions?.some(v => v.url === url));
  });
  useEffect(() => {
    // A later, intentional version switch must not revive a stale warning.
    if (delivered) setFailure('');
  }, [delivered]);
  const sync = useCallback(async () => {
    const attempt = ++sequence.current;
    setFailure('');
    if (!id || !canvas || !jobId || useCanvasStore.getState().activeCanvasId !== canvas) return;
    const before = useCanvasStore.getState().nodes.find(n => n.id === id);
    const epoch = getCanvasEpoch();
    const generation = getCanvasSessionGeneration();
    const current = () => sequence.current === attempt && generation === getCanvasSessionGeneration() &&
      epoch === getCanvasEpoch() && useCanvasStore.getState().activeCanvasId === canvas;
    try {
      const detail = await fetchCanvasDetail(canvas);
      if (!current()) return;
      const live = useCanvasStore.getState();
      const node = live.nodes.find(n => n.id === id);
      // Never replace a local edit, deletion or fresher SSE update with this snapshot.
      if (live.hasPendingNodeMutation(id)) {
        setFailure(jobId);
        return;
      }
      if (node !== before) {
        // A title or position change alone has not delivered the new video.
        if (node?.type === 'mediaNode' && before?.type === 'mediaNode' &&
            node.data.output === before.data.output) setFailure(jobId);
        return;
      }
      const incoming = (detail.nodes ?? []).filter(n => n.id === id);
      if (canvas !== detail.id || !incoming.length) {
        setFailure(jobId);
        return;
      }
      const existing = new Set(live.edges.map(edge => edge.id));
      const present = new Set(live.nodes.map(n => n.id));
      present.add(id);
      live.upsertServerNodesAndEdges(
        incoming as unknown as Record<string, unknown>[],
        (detail.edges ?? []).filter(edge => !existing.has(edge.id) &&
          present.has(edge.source_node_id) && present.has(edge.target_node_id) &&
          (edge.target_node_id === id || edge.source_node_id === id)
        ) as unknown as Record<string, unknown>[],
      );
    } catch {
      if (current()) setFailure(jobId);
    }
  }, [id, canvas, jobId]);
  useEffect(() => {
    void sync();
    return () => { sequence.current++; };
  }, [sync]);
  return id && failure === jobId && !delivered ? sync : undefined;
}
