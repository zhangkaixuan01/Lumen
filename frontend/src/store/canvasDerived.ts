import { type StateCreator, type StoreApi, type StoreMutatorIdentifier } from 'zustand';
import type { CanvasCommentItem, LumenEdge } from '@/types/canvas';
import { canvasModuleBag } from './canvasSession';
import { type CanvasStoreState } from './canvasState';

export function computeIncomingEdgesByTarget(edges: LumenEdge[]): Record<string, LumenEdge[]> {
  const byTarget: Record<string, LumenEdge[]> = {};
  for (let i = 0; i < edges.length; i += 1) {
    const edge = edges[i];
    if (!edge?.target) continue;
    const list = byTarget[edge.target];
    if (list) {
      list.push(edge);
    } else {
      byTarget[edge.target] = [edge];
    }
  }
  return byTarget;
}

export function computeUnresolvedCommentCounts(
  comments?: CanvasCommentItem[] | null,
  prev?: Record<string, number>,
): Record<string, number> {
  const next: Record<string, number> = {};
  if (Array.isArray(comments)) {
    for (let i = 0; i < comments.length; i += 1) {
      const c = comments[i];
      if (c && c.node_id && !c.resolved) {
        next[c.node_id] = (next[c.node_id] ?? 0) + 1;
      }
    }
  }
  if (prev) {
    const prevKeys = Object.keys(prev);
    const nextKeys = Object.keys(next);
    if (prevKeys.length === nextKeys.length && nextKeys.every((k) => prev[k] === next[k])) {
      return prev;
    }
  }
  return next;
}

export function areStringArraysEqual(
  a: string[] | undefined,
  b: string[] | undefined,
): boolean {
  if (a === b) return true;
  if (!a || !b || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function enrichCanvasDerivedFields(
  prevState: CanvasStoreState,
  partial: CanvasStoreState | Partial<CanvasStoreState>,
): CanvasStoreState | Partial<CanvasStoreState> {
  if (!partial || typeof partial !== 'object' || partial === prevState) {
    return partial;
  }
  const p = partial as Partial<CanvasStoreState>;
  const hasNodes = 'nodes' in p && p.nodes !== undefined;
  const hasEdges = 'edges' in p && p.edges !== undefined;
  const hasSettings = 'canvasSettings' in p && p.canvasSettings !== undefined;
  const nodesChanged = hasNodes && p.nodes !== prevState.nodes;
  const edgesChanged = hasEdges && p.edges !== prevState.edges;
  const commentsChanged =
    hasSettings && p.canvasSettings?.comments !== prevState.canvasSettings?.comments;

  if (!nodesChanged && !edgesChanged && !commentsChanged) {
    return partial;
  }

  const extra: Partial<CanvasStoreState> = {};
  let hasExtra = false;

  if (edgesChanged && p.edges) {
    extra.incomingEdgesByTarget = computeIncomingEdgesByTarget(p.edges);
    hasExtra = true;
  }
  if (commentsChanged) {
    const nextCounts = computeUnresolvedCommentCounts(
      p.canvasSettings?.comments,
      prevState.unresolvedCommentCountByNodeId,
    );
    if (nextCounts !== prevState.unresolvedCommentCountByNodeId) {
      extra.unresolvedCommentCountByNodeId = nextCounts;
      hasExtra = true;
    }
  }
  if (!canvasModuleBag.suppressGraphMetaBump && (nodesChanged || edgesChanged)) {
    extra.graphMetaVersion = prevState.graphMetaVersion + 1;
    hasExtra = true;
  }

  return hasExtra ? { ...partial, ...extra } : partial;
}

export const withCanvasDerivedState = <
  Mps extends [StoreMutatorIdentifier, unknown][] = [],
  Mcs extends [StoreMutatorIdentifier, unknown][] = [],
>(
  config: StateCreator<CanvasStoreState, Mps, Mcs>,
): StateCreator<CanvasStoreState, Mps, Mcs> => {
  return (set, get, api) => {
    const origSet = set as StoreApi<CanvasStoreState>['setState'];
    const wrappedSetImpl: StoreApi<CanvasStoreState>['setState'] = (partial, replace) => {
      if (typeof partial === 'function') {
        origSet(
          (prevState) => {
            const rawNext = partial(prevState);
            return enrichCanvasDerivedFields(prevState, rawNext);
          },
          replace as never,
        );
      } else {
        const prevState = get();
        origSet(enrichCanvasDerivedFields(prevState, partial) as never, replace as never);
      }
    };
    const wrappedSet = wrappedSetImpl as unknown as typeof set;
    api.setState = wrappedSetImpl as unknown as typeof api.setState;
    return config(wrappedSet, get, api);
  };
};
