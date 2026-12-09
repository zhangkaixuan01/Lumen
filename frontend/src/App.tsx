import { lazy, Suspense, useEffect, useState } from 'react';
import { fetchProviderSettingsApi } from '@/api';
import { RequestEditPermissionModal } from '@/components/common/RequestEditPermissionModal';
import { HomeLanding } from '@/components/home/HomeLanding';
import { GlobalToast } from '@/components/ui/GlobalToast';
import { useHashRouter } from '@/hooks/useHashRouter';
import { useI18n } from '@/lib/i18n';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useNotificationStore } from '@/store/useNotificationStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const AuthPage = lazy(() =>
  import('@/components/auth/AuthPage').then((m) => ({ default: m.AuthPage })),
);
const CanvasWorkspaceShell = lazy(() =>
  import('@/components/layout/CanvasWorkspaceShell').then((m) => ({
    default: m.CanvasWorkspaceShell,
  })),
);
const SharedCanvasView = lazy(() =>
  import('@/components/canvas/SharedCanvasView').then((m) => ({ default: m.SharedCanvasView })),
);
const SettingsModal = lazy(() =>
  import('@/components/settings/SettingsModal').then((m) => ({ default: m.SettingsModal })),
);
const WorkspacePage = lazy(() =>
  import('@/components/workspace/WorkspacePage').then((m) => ({ default: m.WorkspacePage })),
);

function DeferredSettingsModal() {
  const settingsModalOpen = useRuntimeStore((s) => s.settingsModalOpen);
  const [everOpened, setEverOpened] = useState(settingsModalOpen);

  useEffect(() => {
    if (settingsModalOpen) setEverOpened(true);
  }, [settingsModalOpen]);

  if (!everOpened && !settingsModalOpen) return null;
  return (
    <Suspense fallback={null}>
      <SettingsModal />
    </Suspense>
  );
}

export function App() {
  const currentView = useCanvasStore((s) => s.currentView);
  const { t } = useI18n();

  useEffect(() => {
    document.title = `Lumen — ${t.home.headline}`;
  }, [t.home.headline]);

  const token = useAuthStore((s) => s.token);
  const user = useAuthStore((s) => s.user);
  const hydrateSession = useAuthStore((s) => s.hydrateSession);

  const isAuthenticated = Boolean(token && user);

  useEffect(() => {
    void hydrateSession();
  }, [hydrateSession]);

  // Real-time Notification SSE Stream (active whenever user is logged in, cleaned up on logout)
  useEffect(() => {
    if (!isAuthenticated || !user?.id) {
      return;
    }
    return useNotificationStore.getState().startNotificationStream(user.id);
  }, [isAuthenticated, user?.id]);

  // Hydrate BYOK provider status & saved default thinking effort once authenticated
  useEffect(() => {
    if (!isAuthenticated) {
      useRuntimeStore.getState().setProviderStatus({
        loaded: false,
        deepseekEnabled: true,
        arkEnabled: false,
        speechEnabled: false,
        dashscopeEnabled: false,
      });
      return;
    }
    const savedEffort = user?.preferences?.agent_thinking_effort;
    if (
      savedEffort === 'auto' ||
      savedEffort === 'none' ||
      savedEffort === 'low' ||
      savedEffort === 'high' ||
      savedEffort === 'max'
    ) {
      usePreferencesStore.getState().setAgentThinkingEffort(savedEffort);
    } else {
      usePreferencesStore.getState().setAgentThinkingEffort('auto');
    }
    let cancelled = false;
    fetchProviderSettingsApi()
      .then((res) => {
        if (cancelled) return;
        useRuntimeStore.getState().setProviderStatus({
          loaded: true,
          deepseekEnabled: Boolean(res.deepseek_enabled),
          arkEnabled: Boolean(res.ark_enabled),
          speechEnabled: Boolean(res.speech_enabled),
          dashscopeEnabled: Boolean(res.dashscope_enabled),
        });
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [isAuthenticated, user?.id, user?.preferences?.agent_thinking_effort]);

  useHashRouter(isAuthenticated);

  if (currentView === 'shared') {
    return (
      <>
        <Suspense fallback={null}>
          <SharedCanvasView />
        </Suspense>
        <GlobalToast />
      </>
    );
  }

  if (currentView === 'home') {
    return (
      <>
        <HomeLanding />
        {isAuthenticated && (
          <>
            <DeferredSettingsModal />
            <RequestEditPermissionModal />
          </>
        )}
        <GlobalToast />
      </>
    );
  }

  if (currentView === 'auth' || !isAuthenticated) {
    return (
      <>
        <Suspense fallback={null}>
          <AuthPage />
        </Suspense>
        <GlobalToast />
      </>
    );
  }

  if (currentView === 'workspace') {
    return (
      <>
        <Suspense fallback={null}>
          <WorkspacePage />
        </Suspense>
        <DeferredSettingsModal />
        <RequestEditPermissionModal />
        <GlobalToast />
      </>
    );
  }

  return (
    <>
      <Suspense fallback={null}>
        <CanvasWorkspaceShell />
      </Suspense>
      <DeferredSettingsModal />
      <RequestEditPermissionModal />
      <GlobalToast />
    </>
  );
}
