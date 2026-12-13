import { useEffect, useRef } from 'react';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

function isAdminEvalsHash(hash: string): boolean {
  return (
    hash === '#/admin/evals' ||
    hash.startsWith('#/admin/evals?') ||
    hash === '#admin/evals' ||
    hash.startsWith('#admin/evals?')
  );
}

/**
 * Synchronizes URL hash routes (`#share/<id>`, `#canvas/<id>`, `#workspace`, `#/audit`, `#/admin/evals`, `#login`, `#register`, `#`),
 * hydrates authenticated `#canvas/<id>` deep links, and enforces the protected-view & admin RBAC guards.
 */
export function useHashRouter(isAuthenticated: boolean, mustChangePassword = false) {
  const currentView = useNavigationStore((s) => s.currentView);
  const activeCanvasId = useNavigationStore((s) => s.activeCanvasId);
  const enterAuth = useNavigationStore((s) => s.enterAuth);
  const enterWorkspace = useNavigationStore((s) => s.enterWorkspace);
  const enterAudit = useNavigationStore((s) => s.enterAudit);
  const enterAdminEvals = useNavigationStore((s) => s.enterAdminEvals);
  const enterSharedCanvas = useNavigationStore((s) => s.enterSharedCanvas);
  const openCanvasInWorkspace = useNavigationStore((s) => s.openCanvasInWorkspace);
  const applyCanvasDeepLinkParams = useNavigationStore((s) => s.applyCanvasDeepLinkParams);
  const goHome = useNavigationStore((s) => s.goHome);

  const isAdmin = Boolean(useAuthStore((s) => s.user?.is_admin));
  const setAuthMode = useAuthStore((s) => s.setAuthMode);
  const setPendingIntent = useAuthStore((s) => s.setPendingIntent);
  const lastAppliedDeepLinkHashRef = useRef<string>('');

  // Hydrate direct deep link `#canvas/<id>?node=<nid>&thread=<tid>` once authenticated
  useEffect(() => {
    if (!isAuthenticated || mustChangePassword) return;
    const hash = window.location.hash;
    if (hash === '#canvas' || hash === '#canvas/') {
      lastAppliedDeepLinkHashRef.current = '';
      if (activeCanvasId) {
        window.history.replaceState(null, '', `#canvas/${activeCanvasId}`);
      } else {
        enterWorkspace();
      }
      return;
    }
    if (hash.startsWith('#canvas/')) {
      const rawTarget = hash.slice('#canvas/'.length);
      const qIdx = rawTarget.indexOf('?');
      const cleanId = qIdx >= 0 ? rawTarget.slice(0, qIdx) : rawTarget;
      const rawQuery = qIdx >= 0 ? rawTarget.slice(qIdx + 1) : '';
      if (!cleanId) {
        lastAppliedDeepLinkHashRef.current = '';
        if (activeCanvasId) {
          window.history.replaceState(null, '', `#canvas/${activeCanvasId}`);
        } else {
          enterWorkspace();
        }
        return;
      }
      if (cleanId !== activeCanvasId) {
        if (cleanId !== useNavigationStore.getState().openingCanvasId) {
          lastAppliedDeepLinkHashRef.current = rawQuery ? hash : '';
          void openCanvasInWorkspace(rawTarget).catch((err) => {
            useRuntimeStore
              .getState()
              .showToast(err instanceof Error ? err.message : '打开画布失败', 'warning');
          });
        }
      } else if (rawQuery && lastAppliedDeepLinkHashRef.current !== hash) {
        lastAppliedDeepLinkHashRef.current = hash;
        applyCanvasDeepLinkParams(rawQuery);
      } else if (!rawQuery) {
        lastAppliedDeepLinkHashRef.current = '';
      }
    } else {
      lastAppliedDeepLinkHashRef.current = '';
    }
  }, [
    isAuthenticated,
    mustChangePassword,
    activeCanvasId,
    enterWorkspace,
    openCanvasInWorkspace,
    applyCanvasDeepLinkParams,
  ]);

  // Listen to hash changes (including browser Back/Forward across hash routes)
  useEffect(() => {
    const syncFromHash = () => {
      const authState = useAuthStore.getState();
      if (mustChangePassword || Boolean(authState.token && authState.user?.must_change_password)) {
        // Preserve URL hash while mandatory password change gate is active
        return;
      }
      const hash = window.location.hash;
      if (hash.startsWith('#share/')) {
        lastAppliedDeepLinkHashRef.current = '';
        const sid = hash.slice('#share/'.length).split('?')[0];
        if (sid) enterSharedCanvas(sid);
      } else if (hash === '#canvas' || hash === '#canvas/') {
        lastAppliedDeepLinkHashRef.current = '';
        const auth = useAuthStore.getState();
        if (auth.token && auth.user) {
          const navState = useNavigationStore.getState();
          if (navState.activeCanvasId) {
            window.history.replaceState(null, '', `#canvas/${navState.activeCanvasId}`);
            if (navState.currentView !== 'canvas') {
              void openCanvasInWorkspace(navState.activeCanvasId).catch((err) => {
                useRuntimeStore
                  .getState()
                  .showToast(err instanceof Error ? err.message : '打开画布失败', 'warning');
              });
            }
          } else {
            enterWorkspace();
          }
        } else {
          setPendingIntent({ type: 'enter_canvas' });
          setAuthMode('login');
          enterAuth('login');
        }
      } else if (hash.startsWith('#canvas/')) {
        const rawTarget = hash.slice('#canvas/'.length);
        const qIdx = rawTarget.indexOf('?');
        const cleanId = qIdx >= 0 ? rawTarget.slice(0, qIdx) : rawTarget;
        const rawQuery = qIdx >= 0 ? rawTarget.slice(qIdx + 1) : '';
        if (!cleanId) {
          lastAppliedDeepLinkHashRef.current = '';
          enterWorkspace();
          return;
        }
        const auth = useAuthStore.getState();
        if (auth.token && auth.user) {
          const navState = useNavigationStore.getState();
          if (cleanId === navState.activeCanvasId && navState.currentView === 'canvas') {
            if (rawQuery && lastAppliedDeepLinkHashRef.current !== hash) {
              lastAppliedDeepLinkHashRef.current = hash;
              applyCanvasDeepLinkParams(rawQuery);
            } else if (!rawQuery) {
              lastAppliedDeepLinkHashRef.current = '';
            }
          } else if (cleanId !== navState.openingCanvasId) {
            lastAppliedDeepLinkHashRef.current = rawQuery ? hash : '';
            void openCanvasInWorkspace(rawTarget).catch((err) => {
              useRuntimeStore
                .getState()
                .showToast(err instanceof Error ? err.message : '打开画布失败', 'warning');
            });
          }
        } else {
          lastAppliedDeepLinkHashRef.current = '';
          setPendingIntent({
            type: 'enter_canvas',
            ...(rawTarget ? { canvasId: rawTarget } : {}),
          });
          setAuthMode('login');
          enterAuth('login');
        }
      } else if (hash === '#workspace') {
        lastAppliedDeepLinkHashRef.current = '';
        enterWorkspace();
      } else if (
        hash === '#/audit' ||
        hash.startsWith('#/audit?') ||
        hash === '#audit' ||
        hash.startsWith('#audit?')
      ) {
        lastAppliedDeepLinkHashRef.current = '';
        enterAudit();
      } else if (isAdminEvalsHash(hash)) {
        lastAppliedDeepLinkHashRef.current = '';
        const auth = useAuthStore.getState();
        if (!auth.token || !auth.user) {
          setPendingIntent({ type: 'enter_admin_evals', hash });
          setAuthMode('login');
          enterAuth('login');
        } else if (!auth.user.is_admin) {
          window.history.replaceState(null, '', '#workspace');
          enterWorkspace();
          useRuntimeStore.getState().showToast('仅超级管理员可访问 Agent 评测中心', 'warning');
        } else {
          enterAdminEvals();
        }
      } else if (hash === '#login') {
        lastAppliedDeepLinkHashRef.current = '';
        setAuthMode('login');
        enterAuth('login');
      } else if (hash === '#register') {
        lastAppliedDeepLinkHashRef.current = '';
        setAuthMode('register');
        enterAuth('register');
      } else {
        lastAppliedDeepLinkHashRef.current = '';
        goHome();
      }
    };

    window.addEventListener('hashchange', syncFromHash);
    return () => {
      window.removeEventListener('hashchange', syncFromHash);
    };
  }, [
    mustChangePassword,
    enterAuth,
    enterWorkspace,
    enterAudit,
    enterAdminEvals,
    enterSharedCanvas,
    openCanvasInWorkspace,
    applyCanvasDeepLinkParams,
    goHome,
    setAuthMode,
    setPendingIntent,
  ]);

  // Route guard for protected views ('shared' is intentionally public read-only)
  useEffect(() => {
    if (mustChangePassword) return;
    if (
      (currentView === 'canvas' ||
        currentView === 'workspace' ||
        currentView === 'audit' ||
        currentView === 'admin_evals') &&
      !isAuthenticated
    ) {
      if (currentView === 'workspace') {
        setPendingIntent({ type: 'enter_workspace' });
      } else if (currentView === 'audit') {
        setPendingIntent({ type: 'enter_audit' });
      } else if (currentView === 'admin_evals') {
        const hash = window.location.hash;
        setPendingIntent({
          type: 'enter_admin_evals',
          ...(isAdminEvalsHash(hash) ? { hash } : {}),
        });
      } else {
        const hash = window.location.hash;
        const rawTarget = hash.startsWith('#canvas/') ? hash.slice('#canvas/'.length) : '';
        const fallbackId = rawTarget || useNavigationStore.getState().activeCanvasId || undefined;
        setPendingIntent({
          type: 'enter_canvas',
          ...(fallbackId ? { canvasId: fallbackId } : {}),
        });
      }
      setAuthMode('login');
      enterAuth('login');
      return;
    }

    if (currentView === 'admin_evals' && isAuthenticated && !isAdmin) {
      window.history.replaceState(null, '', '#workspace');
      enterWorkspace();
      useRuntimeStore.getState().showToast('仅超级管理员可访问 Agent 评测中心', 'warning');
    }
  }, [
    currentView,
    isAuthenticated,
    isAdmin,
    mustChangePassword,
    enterAuth,
    enterWorkspace,
    setAuthMode,
    setPendingIntent,
  ]);
}
