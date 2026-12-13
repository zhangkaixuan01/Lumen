import { updateUserPreferencesApi } from '@/api/auth';
import type { AuthUser } from '@/lib/api';
import { getOrCreateDevSingleton } from '@/store/devSingleton';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { CanvasMemoryItem } from '@/types/canvas';

export type MemoryListUpdater =
  | CanvasMemoryItem[]
  | ((prev: CanvasMemoryItem[]) => CanvasMemoryItem[]);

export interface UserMemoryAuthAccessor {
  token: string | null;
  user: AuthUser | null;
  setSession: (token: string, user: AuthUser) => void;
}

interface UserMemorySyncBag {
  sessionGen: number;
  seqByUser: Map<string, number>;
  inFlightByUser: Map<string, number>;
  baselineByUser: Map<string, CanvasMemoryItem[]>;
  baselineSeqByUser: Map<string, number>;
  queueByUser: Map<string, Promise<void>>;
  authGetter: (() => UserMemoryAuthAccessor | null) | null;
}

const bag = getOrCreateDevSingleton<UserMemorySyncBag>('userMemorySync:bag', () => ({
  sessionGen: 0,
  seqByUser: new Map<string, number>(),
  inFlightByUser: new Map<string, number>(),
  baselineByUser: new Map<string, CanvasMemoryItem[]>(),
  baselineSeqByUser: new Map<string, number>(),
  queueByUser: new Map<string, Promise<void>>(),
  authGetter: null,
}));

export function registerUserMemoryAuthAccessor(
  getter: () => UserMemoryAuthAccessor | null,
): void {
  bag.authGetter = getter;
}

function getAuthState(): UserMemoryAuthAccessor | null {
  return bag.authGetter ? bag.authGetter() : null;
}

export function resetUserMemorySync(): void {
  bag.sessionGen += 1;
  bag.seqByUser.clear();
  bag.inFlightByUser.clear();
  bag.baselineByUser.clear();
  bag.baselineSeqByUser.clear();
  bag.queueByUser.clear();
}

export function bumpUserMemSeq(latestMems?: CanvasMemoryItem[]): void {
  const uid = getAuthState()?.user?.id;
  if (!uid) return;
  const seq = (bag.seqByUser.get(uid) ?? 0) + 1;
  bag.seqByUser.set(uid, seq);
  if (latestMems) {
    bag.baselineByUser.set(uid, latestMems);
    bag.baselineSeqByUser.set(uid, seq);
  }
}

export async function applyUserMemoriesUpdate(
  nextOrUpdater: MemoryListUpdater,
  errorFallbackMsg = '保存个人记忆失败',
): Promise<void> {
  const auth = getAuthState();
  const curUser = auth?.user;
  const curToken = auth?.token;
  if (!auth || !curUser || !curToken) return;

  const startGen = bag.sessionGen;
  const userId = curUser.id;
  const prevMems = curUser.preferences?.memories ?? [];
  const next =
    typeof nextOrUpdater === 'function' ? nextOrUpdater(prevMems) : nextOrUpdater;

  const seq = (bag.seqByUser.get(userId) ?? 0) + 1;
  bag.seqByUser.set(userId, seq);
  const currentInFlight = bag.inFlightByUser.get(userId) ?? 0;
  if (currentInFlight === 0) {
    bag.baselineByUser.set(userId, prevMems);
    bag.baselineSeqByUser.set(userId, 0);
  }
  bag.inFlightByUser.set(userId, currentInFlight + 1);

  // Optimistic update stays synchronous for snappy UI
  auth.setSession(curToken, {
    ...curUser,
    preferences: {
      ...curUser.preferences,
      memories: next,
    },
  });

  const prevTail = bag.queueByUser.get(userId) ?? Promise.resolve();
  const runTask = async (): Promise<void> => {
    try {
      if (bag.sessionGen !== startGen) return;
      const liveAuth = getAuthState();
      if (!liveAuth || liveAuth.token !== curToken || liveAuth.user?.id !== userId) return;

      const updated = await updateUserPreferencesApi({ memories: next });
      if (bag.sessionGen !== startGen) return;
      const postAuth = getAuthState();
      if (!postAuth || postAuth.token !== curToken || postAuth.user?.id !== userId) return;

      const serverMems = updated.preferences?.memories ?? next;
      if (seq > (bag.baselineSeqByUser.get(userId) ?? 0)) {
        bag.baselineByUser.set(userId, serverMems);
        bag.baselineSeqByUser.set(userId, seq);
      }
      if ((bag.seqByUser.get(userId) ?? 0) !== seq) return;
      postAuth.setSession(curToken, updated);
    } catch (err) {
      if (bag.sessionGen !== startGen) return;
      const postAuth = getAuthState();
      if (!postAuth || postAuth.token !== curToken || postAuth.user?.id !== userId) return;
      if ((bag.seqByUser.get(userId) ?? 0) === seq) {
        const latestUser = postAuth.user;
        if (latestUser) {
          const fallbackBaseline = bag.baselineByUser.get(userId) ?? prevMems;
          postAuth.setSession(curToken, {
            ...latestUser,
            preferences: {
              ...latestUser.preferences,
              memories: fallbackBaseline,
            },
          });
        }
      }
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : errorFallbackMsg, 'warning');
    } finally {
      if (bag.sessionGen !== startGen) return;
      const remaining = Math.max(0, (bag.inFlightByUser.get(userId) ?? 1) - 1);
      if (remaining === 0) {
        bag.inFlightByUser.delete(userId);
      } else {
        bag.inFlightByUser.set(userId, remaining);
      }
    }
  };

  const nextTail = prevTail.catch(() => undefined).then(runTask);
  bag.queueByUser.set(userId, nextTail);
  nextTail.finally(() => {
    if (bag.sessionGen === startGen && bag.queueByUser.get(userId) === nextTail) {
      bag.queueByUser.delete(userId);
    }
  });

  await nextTail;
}
