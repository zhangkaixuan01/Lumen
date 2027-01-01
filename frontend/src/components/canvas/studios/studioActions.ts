import { studioSourceKey } from './studioSource';
import { createCanvasEdgeApi } from '@/api/canvasElements';
import { waitForNodeWrites } from '@/store/canvasMutationQueue';
import { useLayoutEffect, useRef } from 'react';
import { enqueueBatchNodeMutation, runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { MediaNodeData } from '@/types/canvas';
import { captureMediaTarget } from '../nodes/shared/mediaTarget';

type Panel = 'imageStudioNodeId' | 'videoStudioNodeId' | 'audioStudioNodeId' | 'fullscreenNodeId';

// A close followed by reopening the very same node is a new editing session.
export function useStudioOperation(panel: Panel) {
  const active = useRef<AbortController | null>(null);
  const sourceChanged = useRef<() => boolean>(() => false);
  useLayoutEffect(() => {
    const unsubscribe = useRuntimeStore.subscribe((next, previous) => {
      if (next[panel] !== previous[panel]) {
        active.current?.abort();
        active.current = null;
      }
    });
    const unsubscribeCanvas = useCanvasStore.subscribe((next, previous) => {
      if (next.activeCanvasId !== previous.activeCanvasId || (previous.canEditActiveCanvas && !next.canEditActiveCanvas) ||
          (next.nodes !== previous.nodes && active.current && !active.current.signal.aborted && sourceChanged.current())) {
        active.current?.abort();
      }
    });
    return () => {
      active.current?.abort();
      active.current = null;
      unsubscribe();
      unsubscribeCanvas();
    };
  }, [panel]);
  return (nodeId: string) => {
    active.current?.abort();
    active.current = new AbortController();
    const { signal } = active.current;
    const target = captureMediaTarget(nodeId);
    // A revoked permission cancels writes, but the same mounted editor still
    // owns the spinner. Never clear a later operation or a reopened panel.
    const ownsPanel = () => active.current?.signal === signal && useRuntimeStore.getState()[panel] === nodeId;
    const source = studioSourceKey(target.current()?.data.output);
    const matchesSource = () => {
      const node = target.current();
      return Boolean(node) && studioSourceKey(node?.data.output) === source;
    };
    sourceChanged.current = () => !matchesSource();
    const current = () => !signal.aborted && ownsPanel() && matchesSource();
    return {
      signal,
      ownsPanel,
      current,
      writable: () => current() && Boolean(target.editable()),
    };
  };
}

export type StudioOperation = ReturnType<ReturnType<typeof useStudioOperation>>;

// The editor hands off to a new node before closing. From here on only that
// node and its originating canvas/session own the generation and its errors.
export async function submitStudioNode(
  sourceId: string,
  nodeId: string,
  patch: Partial<MediaNodeData> & { prompt: string },
  fallback: string,
  model = patch.model,
) {
  const target = captureMediaTarget(nodeId, sourceId);
  try {
    await target.submit(patch, patch.prompt, model, patch.params);
  } catch (err) {
    if (!target.canReportError()) return;
    const message = err instanceof Error ? err.message : fallback;
    const runtime = useRuntimeStore.getState();
    runtime.setNodeRuntime(nodeId, { status: 'failed', progress: 0, message });
    runtime.setComposerBanner({ kind: 'error', text: message });
  }
}

// The local result can be deleted or picked up by another run before the
// create/edge requests return. Never recreate its runtime in those cases.
export function markStudioResultDone(id: string) {
  const runtime = useRuntimeStore.getState();
  const info = runtime.nodeRuntime[id];
  if (info?.lockedByAgent || (info && info.status !== 'idle' && info.status !== 'done')) return false;
  if (!useCanvasStore.getState().nodes.some((node) => node.id === id)) return false;
  if (info?.status !== 'done') runtime.setNodeRuntime(id, { status: 'done', progress: 100, message: '' });
  return true;
}

export function connectDerivedProvenanceEdge(sourceNodeId: string, targetNodeId: string, signal?: AbortSignal) {
  const { activeCanvasId, canEditActiveCanvas } = useCanvasStore.getState();
  if (!canEditActiveCanvas || !sourceNodeId || !targetNodeId || sourceNodeId === targetNodeId) {
    return;
  }
  const edgeId = `edg_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
  const createdAtIso = new Date().toISOString();
  useCanvasStore.setState((s) => {
    if (s.edges.some((e) => e.source === sourceNodeId && e.target === targetNodeId)) {
      return s;
    }
    return {
      edges: [
        ...s.edges,
        {
          id: edgeId,
          type: 'scissorEdge',
          source: sourceNodeId,
          target: targetNodeId,
          animated: false,
          data: { relation: 'derived', created_at: createdAtIso },
        },
      ],
    };
  });
  if (activeCanvasId) {
    const originCanvasId = activeCanvasId;
    const target = captureMediaTarget(targetNodeId);
    void enqueueBatchNodeMutation(
      [sourceNodeId, targetNodeId],
      async () => {
        const createdEdge = await createCanvasEdgeApi(originCanvasId, {
          id: edgeId,
          source_node_id: sourceNodeId,
          target_node_id: targetNodeId,
          source_handle: null,
          target_handle: null,
          edge_meta: { relation: 'derived' },
        });
        if (createdEdge && (createdEdge.id !== edgeId || createdEdge.created_at)) {
          if (!target.current()) return;
          runWithoutTemporalHistory(() => {
            useCanvasStore.setState((s) => {
              if (s.activeCanvasId !== originCanvasId) return s;
              return {
                edges: s.edges.map((e) =>
                  e.id === edgeId
                    ? {
                        ...e,
                        id: createdEdge.id || edgeId,
                        data: {
                          ...(e.data ?? {}),
                          ...(createdEdge.created_at
                            ? { created_at: createdEdge.created_at }
                            : {}),
                        },
                      }
                    : e,
                ),
              };
            });
          });
        }
      },
      { canvasId: originCanvasId },
    );
  }
  return waitForNodeWrites([targetNodeId], undefined, undefined, signal);
}
