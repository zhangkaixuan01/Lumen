// The server owns creation time. Callers can safely edit the returned slot metadata.
export function stripEdgeMetaForApi(raw?: unknown): Record<string, unknown> {
  const next = raw && typeof raw === 'object' ? { ...(raw as Record<string, unknown>) } : {};
  delete next.created_at;
  return next;
}
