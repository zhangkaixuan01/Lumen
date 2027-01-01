import { useCallback, useEffect, useRef, useState } from 'react';
import { fetchSharedCanvasApi, ShareRequestError } from '@/api/shares';
import { getSessionGeneration, useNavigationStore } from '@/store/useNavigationStore';
import type { CanvasSummary } from '@/types/canvas';

function accessDenied(error: unknown) {
  return error instanceof ShareRequestError && [401, 403, 404, 410].includes(error.status);
}

// A successful response authorizes only this route and this uninterrupted period of access.
export function useSharedAccess(id: string | null, clearPreview: () => void) {
  const [detail, setDetail] = useState<CanvasSummary | null>(null);
  const [failure, setFailure] = useState<'denied' | 'unknown' | null>(null);
  const [checking, setChecking] = useState(true);
  const request = useRef<AbortController | null>(null);
  const epoch = useRef(0);

  const invalidate = useCallback((denied: boolean) => {
    request.current?.abort();
    request.current = null;
    epoch.current++;
    clearPreview();
    setDetail(null);
    setChecking(false);
    setFailure(denied ? 'denied' : 'unknown');
  }, [clearPreview]);

  const verify = useCallback(async () => {
    if (!id) return;
    const generation = getSessionGeneration();
    const here = () => {
      const nav = useNavigationStore.getState();
      return generation === getSessionGeneration() && nav.currentView === 'shared' && nav.sharedCanvasId === id;
    };
    if (!here()) return;
    if (!navigator.onLine) {
      invalidate(false);
      return;
    }
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    const current = () => request.current === controller && here();
    setChecking(true);
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    try {
      const canvas = await fetchSharedCanvasApi(id, controller.signal);
      if (!current()) return;
      if (canvas.id !== id || !Array.isArray(canvas.nodes) || !Array.isArray(canvas.edges)) {
        invalidate(false);
        return;
      }
      setFailure(null);
      setDetail(canvas);
      const permitted = epoch.current;
      return () => epoch.current === permitted && here();
    } catch (error) {
      if (current()) invalidate(accessDenied(error));
    } finally {
      window.clearTimeout(timeout);
      if (current()) {
        request.current = null;
        setChecking(false);
      }
    }
  }, [id, invalidate]);

  useEffect(() => {
    const resume = () => {
      if (document.visibilityState !== 'hidden') void verify();
    };
    const offline = () => invalidate(false);
    void verify();
    document.addEventListener('visibilitychange', resume);
    window.addEventListener('pageshow', resume);
    window.addEventListener('focus', resume);
    window.addEventListener('online', resume);
    window.addEventListener('offline', offline);
    return () => {
      epoch.current++;
      request.current?.abort();
      request.current = null;
      document.removeEventListener('visibilitychange', resume);
      window.removeEventListener('pageshow', resume);
      window.removeEventListener('focus', resume);
      window.removeEventListener('online', resume);
      window.removeEventListener('offline', offline);
    };
  }, [verify, invalidate]);

  return { detail, failure, checking, verify, handleCloneError(error: unknown) {
    if (!accessDenied(error)) return false;
    invalidate(true);
    return true;
  } };
}
