import type { LumenEdge } from '@/types/canvas';

// The server owns creation time. Callers can safely edit the returned slot metadata.
export function stripEdgeMetaForApi(raw?: unknown): Record<string, unknown> {
  const next = raw && typeof raw === 'object' ? { ...(raw as Record<string, unknown>) } : {};
  delete next.created_at;
  return next;
}

export function isDerivedEdge(edge: LumenEdge | null | undefined): boolean {
  const data = edge?.data;
  if (!data || typeof data !== 'object') return false;
  if (typeof data.relation === 'string' && data.relation.trim().toLowerCase() === 'derived') {
    return true;
  }
  const nestedMeta = (data.edge_meta ?? data.edgeMeta) as Record<string, unknown> | undefined;
  if (nestedMeta && typeof nestedMeta === 'object') {
    const rel = nestedMeta.relation;
    if (typeof rel === 'string' && rel.trim().toLowerCase() === 'derived') {
      return true;
    }
  }
  return false;
}
