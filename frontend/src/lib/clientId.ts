const CLIENT_ID_STORAGE_KEY = 'lumen_client_id';

let fallbackClientId: string | null = null;

function generateTabClientId(): string {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return `tab_${crypto.randomUUID().replace(/-/g, '').slice(0, 16)}`;
    }
  } catch {
    // ignore crypto errors
  }
  return `tab_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

/**
 * Tab-scoped client_id persisted in sessionStorage so it survives refresh
 * in the same tab while staying isolated across different browser tabs.
 */
export function getClientId(): string {
  if (typeof window === 'undefined') {
    if (!fallbackClientId) fallbackClientId = generateTabClientId();
    return fallbackClientId;
  }
  try {
    const existing = window.sessionStorage.getItem(CLIENT_ID_STORAGE_KEY);
    if (existing && existing.trim()) {
      return existing;
    }
    const created = generateTabClientId();
    window.sessionStorage.setItem(CLIENT_ID_STORAGE_KEY, created);
    return created;
  } catch {
    if (!fallbackClientId) fallbackClientId = generateTabClientId();
    return fallbackClientId;
  }
}
