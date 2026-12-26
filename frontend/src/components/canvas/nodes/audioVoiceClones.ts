import { useCallback, useEffect, useRef, useState } from 'react';
import { listVoiceClonesApi, type VoiceCloneRecord } from '@/api/voiceClones';
import { useAuthStore } from '@/store/useAuthStore';
import { getSessionGeneration } from '@/store/useNavigationStore';

interface VoiceList {
  session: string;
  at: number;
  items: VoiceCloneRecord[];
}

let cache: VoiceList | undefined;
let pending: { session: string; result: Promise<VoiceList | undefined> } | undefined;

function currentSession() {
  const { token, user } = useAuthStore.getState();
  return token && user?.id ? getSessionGeneration() + ':' + user.id : '';
}

function loadVoices(session: string, force: boolean): Promise<VoiceList | undefined> {
  if (!session || currentSession() !== session) return Promise.resolve(undefined);
  if (!force) {
    if (pending?.session === session) return pending.result;
    if (cache?.session === session && Date.now() - cache.at < 10_000) return Promise.resolve(cache);
  }
  const result: Promise<VoiceList | undefined> = listVoiceClonesApi()
    .then((items) => {
      if (currentSession() !== session) return;
      if (pending?.result !== result) {
        // A manual refresh superseded this request. Never replace its newer result.
        return pending?.session === session ? pending.result : cache?.session === session ? cache : undefined;
      }
      cache = { session, at: Date.now(), items: items.filter((v) => v.status !== 'deleted') };
      return cache;
    })
    .finally(() => {
      if (pending?.result === result) pending = undefined;
    });
  pending = { session, result };
  return result;
}

export function useVoiceCloneList(active: boolean, menuOpen: boolean, lookupId: string) {
  const session = useAuthStore((s) =>
    s.token && s.user?.id ? getSessionGeneration() + ':' + s.user.id : '',
  );
  const [list, setList] = useState<VoiceList>();
  const [loading, setLoading] = useState(false);
  const lastRequest = useRef(0);
  const loaded = useRef<VoiceList | undefined>(undefined);
  const checkedMissing = useRef(new Set<string>());

  useEffect(() => {
    checkedMissing.current.clear();
    loaded.current = undefined;
    setList(undefined);
    setLoading(false);
    return () => { lastRequest.current++; };
  }, [session]);

  const refreshVoiceClones = useCallback(async (force = true) => {
    const seq = ++lastRequest.current;
    setLoading(true);
    try {
      const next = await loadVoices(session, force);
      if (!next || seq !== lastRequest.current || session !== currentSession()) return;
      loaded.current = next;
      setList(next);
      return next.items;
    } catch {
      // Keep the last usable list on transient failures.
      return undefined;
    } finally {
      if (seq === lastRequest.current) setLoading(false);
    }
  }, [session]);

  useEffect(() => {
    if (!session || !active) return;
    const previous = loaded.current;
    const missing = lookupId && !previous?.items.some((v) => v.id === lookupId);
    if (!menuOpen && previous && (!missing || checkedMissing.current.has(lookupId))) return;
    const missingFromCache = lookupId && cache?.session === session &&
      !cache.items.some((voice) => voice.id === lookupId);
    if (missing) checkedMissing.current.add(lookupId);
    // Depend on user intent and the referenced ID, never on the list this effect writes.
    const checkReference = (previous && missing) || missingFromCache;
    void refreshVoiceClones(menuOpen || (!!checkReference && pending?.session !== session));
  }, [session, active, menuOpen, lookupId, refreshVoiceClones]);

  return {
    voiceClones: list?.session === session ? list.items : [],
    voiceClonesLoading: loading,
    refreshVoiceClones,
  };
}
