import { lazy, Suspense, useEffect, useState } from 'react';
import { fetchProviderSettingsApi, mapProviderSettingsToRuntimeStatus } from '@/api';
import { ForceChangePasswordModal } from '@/components/auth/ForceChangePasswordModal';
import { ErrorBoundary } from '@/components/common/ErrorBoundary';
import { RequestEditPermissionModal } from '@/components/common/RequestEditPermissionModal';
import { HomeLanding } from '@/components/home/HomeLanding';
import { GlobalToast } from '@/components/ui/GlobalToast';
import { useHashRouter } from '@/hooks/useHashRouter';
import { useI18n } from '@/lib/i18n';
import { registerStudioPreloader } from '@/lib/preloadStudio';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useNotificationStore } from '@/store/useNotificationStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const loadCanvasWorkspaceShell = () => import('@/components/layout/CanvasWorkspaceShell');
registerStudioPreloader(loadCanvasWorkspaceShell);

const AuthPage = lazy(() =>
  import('@/components/auth/AuthPage').then((m) => ({ default: m.AuthPage })),
);
const CanvasWorkspaceShell = lazy(() =>
  loadCanvasWorkspaceShell().then((m) => ({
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
const AuditPage = lazy(() =>
  import('@/components/audit/AuditPage').then((m) => ({ default: m.AuditPage })),
);
const AdminEvalsPage = lazy(() => import('@/components/evals/AdminEvalsPage'));

function WorkspacePageSkeleton() {
  return (
    <div
      aria-busy="true"
      aria-label="加载工作空间"
      className="flex h-screen w-screen flex-col overflow-hidden bg-canvas text-fg"
    >
      {/* Top Nav Skeleton */}
      <div className="flex h-13 shrink-0 items-center justify-between border-b border-line bg-shell px-4">
        <div className="flex items-center gap-3">
          <div className="h-6 w-24 animate-pulse rounded-[7px] bg-control" />
          <div className="hidden h-7 w-36 animate-pulse rounded-[8px] bg-control sm:block" />
        </div>
        <div className="flex items-center gap-2.5">
          <div className="h-7 w-7 animate-pulse rounded-full bg-control" />
          <div className="h-7 w-7 animate-pulse rounded-full bg-control" />
        </div>
      </div>

      {/* Left Rail + Right Gallery Skeleton */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <aside className="hidden w-[224px] shrink-0 flex-col gap-3 border-r border-line bg-shell p-3 md:flex">
          <div className="h-8 w-full animate-pulse rounded-[8px] bg-control" />
          <div className="h-8 w-full animate-pulse rounded-[8px] bg-control/75" />
          <div className="my-1 h-px bg-line" />
          <div className="space-y-1.5">
            {Array.from({ length: 5 }).map((_, idx) => (
              <div
                key={idx}
                className="h-7 w-full animate-pulse rounded-[8px] bg-control/60"
              />
            ))}
          </div>
        </aside>

        <main className="min-w-0 flex-1 overflow-hidden bg-canvas px-5 pt-6 md:px-8">
          <div className="mx-auto max-w-[1440px]">
            <div className="mb-5 flex items-center justify-between gap-3">
              <div className="h-6 w-32 animate-pulse rounded-[7px] bg-control" />
              <div className="flex items-center gap-2">
                <div className="h-8 w-44 animate-pulse rounded-full bg-panel border border-line" />
                <div className="hidden h-8 w-24 animate-pulse rounded-[8px] bg-control sm:block" />
                <div className="h-8 w-24 animate-pulse rounded-[8px] bg-control" />
              </div>
            </div>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5">
              {Array.from({ length: 8 }).map((_, idx) => (
                <div
                  key={idx}
                  className="rounded-[16px] border border-line bg-panel p-3"
                >
                  <div className="aspect-[16/10] w-full animate-pulse rounded-[11px] bg-control" />
                  <div className="mt-3 h-3.5 w-2/3 animate-pulse rounded-[5px] bg-control" />
                  <div className="mt-2 h-3 w-1/3 animate-pulse rounded-[5px] bg-control/70" />
                </div>
              ))}
            </div>
          </div>
        </main>
      </div>
    </div>
  );
}

function DeferredSettingsModal() {
  const settingsModalOpen = useRuntimeStore((s) => s.settingsModalOpen);
  const [everOpened, setEverOpened] = useState(settingsModalOpen);

  useEffect(() => {
    if (settingsModalOpen) setEverOpened(true);
  }, [settingsModalOpen]);

  if (!everOpened && !settingsModalOpen) return null;
  return (
    <ErrorBoundary
      variant="modal"
      resetKeys={[settingsModalOpen]}
      onReset={() => {
        setEverOpened(false);
        useRuntimeStore.getState().openSettingsModal(false);
      }}
    >
      <Suspense fallback={null}>
        <SettingsModal />
      </Suspense>
    </ErrorBoundary>
  );
}

export function App() {
  const currentView = useNavigationStore((s) => s.currentView);
  const { t } = useI18n();

  useEffect(() => {
    document.title = `Lumen — ${t.home.headline}`;
  }, [t.home.headline]);

  const token = useAuthStore((s) => s.token);
  const user = useAuthStore((s) => s.user);
  const completingPostAuth = useAuthStore((s) => s.completingPostAuth);
  const hydrateSession = useAuthStore((s) => s.hydrateSession);

  const isAuthenticated = Boolean(token && user);
  const mustChangePassword = Boolean(isAuthenticated && user?.must_change_password);

  useEffect(() => {
    void hydrateSession();
  }, [hydrateSession]);

  // Listen for global 403 PASSWORD_CHANGE_REQUIRED / WS 4403 and 401 / WS 4401 security triggers
  useEffect(() => {
    const onPasswordChangeRequired = () => {
      useAuthStore.getState().markPasswordChangeRequired();
    };
    const onAuthUnauthorized = () => {
      void useAuthStore.getState().hydrateSession();
    };
    window.addEventListener('lumen:password-change-required', onPasswordChangeRequired);
    window.addEventListener('lumen:auth-unauthorized', onAuthUnauthorized);
    return () => {
      window.removeEventListener('lumen:password-change-required', onPasswordChangeRequired);
      window.removeEventListener('lumen:auth-unauthorized', onAuthUnauthorized);
    };
  }, []);

  // Real-time Notification SSE Stream (active whenever user is logged in, cleaned up on logout)
  useEffect(() => {
    if (!isAuthenticated || !user?.id || mustChangePassword) {
      return;
    }
    return useNotificationStore.getState().startNotificationStream(user.id);
  }, [isAuthenticated, user?.id, mustChangePassword]);

  // Hydrate BYOK provider status & saved default thinking effort once authenticated
  useEffect(() => {
    if (!isAuthenticated || mustChangePassword) {
      useRuntimeStore.getState().setProviderStatus({
        loaded: false,
        deepseekEnabled: true,
        arkEnabled: false,
        speechEnabled: false,
        dashscopeEnabled: false,
        dashscopeAudioEnabled: false,
        dashscopeKeyEnabled: false,
        dashscopeWorkspaceEnabled: false,
        volcengineIclEnabled: false,
        volcengineIclTrainEnabled: false,
        volcengineIclSpeakerId: undefined,
        minimaxEnabled: false,
        klingEnabled: false,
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
        const nextStatus = mapProviderSettingsToRuntimeStatus(res);
        useRuntimeStore.getState().setProviderStatus(nextStatus);
        if (!useRuntimeStore.getState().pendingByokAction) {
          usePreferencesStore.getState().syncAgentModelForProviderStatus(nextStatus);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [isAuthenticated, mustChangePassword, user?.id, user?.preferences?.agent_thinking_effort]);

  useHashRouter(isAuthenticated, mustChangePassword);

  if (isAuthenticated && (mustChangePassword || completingPostAuth)) {
    return (
      <>
        <ForceChangePasswordModal />
        <GlobalToast />
      </>
    );
  }

  if (currentView === 'shared') {
    return (
      <>
        <ErrorBoundary variant="page" resetKeys={[currentView, isAuthenticated]}>
          <Suspense fallback={null}>
            <SharedCanvasView />
          </Suspense>
        </ErrorBoundary>
        <GlobalToast />
      </>
    );
  }

  if (currentView === 'home') {
    return (
      <>
        <ErrorBoundary variant="page" resetKeys={[currentView, isAuthenticated]}>
          <HomeLanding />
        </ErrorBoundary>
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
        <ErrorBoundary variant="page" resetKeys={[currentView, isAuthenticated]}>
          <Suspense fallback={null}>
            <AuthPage />
          </Suspense>
        </ErrorBoundary>
        <GlobalToast />
      </>
    );
  }

  if (currentView === 'workspace') {
    return (
      <>
        <ErrorBoundary variant="page" resetKeys={[currentView, isAuthenticated]}>
          <Suspense fallback={<WorkspacePageSkeleton />}>
            <WorkspacePage />
          </Suspense>
        </ErrorBoundary>
        <DeferredSettingsModal />
        <RequestEditPermissionModal />
        <GlobalToast />
      </>
    );
  }

  if (currentView === 'audit') {
    return (
      <>
        <ErrorBoundary variant="page" resetKeys={[currentView, isAuthenticated]}>
          <Suspense fallback={null}>
            <AuditPage />
          </Suspense>
        </ErrorBoundary>
        <DeferredSettingsModal />
        <RequestEditPermissionModal />
        <GlobalToast />
      </>
    );
  }

  if (currentView === 'admin_evals') {
    if (!user?.is_admin) return <GlobalToast />;
    return (
      <>
        <ErrorBoundary variant="page" resetKeys={[currentView, isAuthenticated]}>
          <Suspense fallback={null}>
            <AdminEvalsPage />
          </Suspense>
        </ErrorBoundary>
        <DeferredSettingsModal />
        <RequestEditPermissionModal />
        <GlobalToast />
      </>
    );
  }

  return (
    <>
      <ErrorBoundary variant="page" resetKeys={[currentView, isAuthenticated]}>
        <Suspense fallback={null}>
          <CanvasWorkspaceShell />
        </Suspense>
      </ErrorBoundary>
      <DeferredSettingsModal />
      <RequestEditPermissionModal />
      <GlobalToast />
    </>
  );
}
