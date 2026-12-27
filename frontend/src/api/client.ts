import { safeStorageGet } from '@/lib/safeStorage';
import { getAuthState } from '@/store/authAccess';

export { getClientId } from '@/lib/clientId';

export const API_BASE = '/api/v1';
export const TOKEN_STORAGE_KEY = 'lumen_access_token';

export function wsBaseUrl(): string {
  if (typeof window === 'undefined') {
    return `ws://localhost:8000${API_BASE}`;
  }
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${window.location.host}${API_BASE}`;
}

export function storedSessionToken(): string | null {
  const value = safeStorageGet(TOKEN_STORAGE_KEY);
  return value?.trim() ? value : null;
}

// Storage belongs to the whole origin. A tab must never borrow another tab's
// identity while its own forms, queues and streams still belong to the old one.
export function currentSessionToken(): string | null | undefined {
  const session = getAuthState();
  const token = storedSessionToken();
  return session && session.token !== token ? undefined : token;
}

export function authHeaders(extra?: Record<string, string>): Record<string, string> {
  const token = currentSessionToken();
  if (token === undefined) throw new Error('登录状态已变更，请刷新后重试');
  return {
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...extra,
  };
}

export async function parseErrorMessage(res: Response, fallback: string): Promise<string> {
  if (
    res.status === 403 &&
    res.headers.get('X-Lumen-Error-Code') === 'PASSWORD_CHANGE_REQUIRED' &&
    typeof window !== 'undefined'
  ) {
    window.dispatchEvent(new CustomEvent('lumen:password-change-required'));
  } else if (
    res.status === 401 &&
    typeof window !== 'undefined' &&
    safeStorageGet(TOKEN_STORAGE_KEY)
  ) {
    const reqUrl = res.url || '';
    if (
      !reqUrl.includes('/auth/login') &&
      !reqUrl.includes('/auth/register') &&
      !reqUrl.includes('/auth/me')
    ) {
      window.dispatchEvent(new CustomEvent('lumen:auth-unauthorized'));
    }
  }
  try {
    const body = await res.json();
    if (typeof body?.detail === 'string') return body.detail;
    if (Array.isArray(body?.detail) && body.detail[0]?.msg) return body.detail[0].msg;
  } catch {
    // ignore JSON parse errors
  }
  return fallback;
}
