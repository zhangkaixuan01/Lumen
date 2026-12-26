import type { AuthUser } from '@/lib/api';
import { getOrCreateDevSingleton } from './devSingleton';

// Read the current session on demand. Feature stores must not capture a user
// or token at initialization, or import the store that resets them.
export interface AuthAccessor {
  token: string | null;
  user: AuthUser | null;
  setSession: (token: string, user: AuthUser) => void;
}

const access = getOrCreateDevSingleton<{ read: () => AuthAccessor | null }>(
  'authAccess',
  () => ({ read: () => null }),
);

export function registerAuthAccessor(read: () => AuthAccessor | null) {
  access.read = read;
}

export function getAuthState() {
  return access.read();
}
