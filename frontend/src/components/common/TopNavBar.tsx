import { useCopy } from '@/lib/localeText';
import { LumenLogo } from '@/components/common/LumenLogo';
import { NotificationBellPopover } from '@/components/common/NotificationBellPopover';
import { UserAccountPopover } from '@/components/common/UserAccountPopover';
import { Button } from '@/components/ui';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';

interface TopNavBarProps {
  activeTab: 'home' | 'workspace' | 'audit' | 'admin_evals';
}

export function TopNavBar({ activeTab }: TopNavBarProps) {
  const goHome = useNavigationStore((s) => s.goHome);
  const enterWorkspace = useNavigationStore((s) => s.enterWorkspace);
  const enterAudit = useNavigationStore((s) => s.enterAudit);
  const enterAdminEvals = useNavigationStore((s) => s.enterAdminEvals);
  const enterAuth = useNavigationStore((s) => s.enterAuth);

  const token = useAuthStore((s) => s.token);
  const user = useAuthStore((s) => s.user);
  const setAuthMode = useAuthStore((s) => s.setAuthMode);
  const setPendingIntent = useAuthStore((s) => s.setPendingIntent);

  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);
  const copy = useCopy();
  const { t } = useI18n();

  const isAuthenticated = Boolean(token && user);
  const isDark = resolvedTheme === 'dark';

  const handleClickWorkspace = () => {
    if (!isAuthenticated) {
      setPendingIntent({ type: 'enter_workspace' });
      setAuthMode('login');
      enterAuth('login');
      return;
    }
    enterWorkspace();
  };

  const handleClickLogin = () => {
    setPendingIntent(null);
    setAuthMode('login');
    enterAuth('login');
  };

  return (
    <header
      style={{ zIndex: LAYERS.CANVAS_FLOATING }}
      className={`lm-top-nav relative flex min-h-[58px] flex-wrap w-full shrink-0 items-center justify-between px-3.5 sm:px-5 md:px-8 select-none ${
        activeTab === 'home'
          ? 'border-b border-transparent bg-transparent'
          : 'border-b border-line bg-panel'
      }`}
    >
      {/* Left: Brand Lockup + Inline Primary Navigation */}
      <div className="flex min-w-0 items-center gap-3 sm:gap-6">
        <button
          type="button"
          onClick={goHome}
          aria-label="Lumen"
          className="inline-flex shrink-0 items-center text-left transition-opacity hover:opacity-85 cursor-pointer"
        >
          <LumenLogo size={23} tone={isDark ? 'light' : 'dark'} showWordmark animateOnBoot className="hidden sm:block" />
          <LumenLogo size={24} className="sm:hidden" />
        </button>

        <nav
          aria-label={t.nav.mainAria}
          className="lm-segments min-w-0 overflow-x-auto [scrollbar-width:none]"
        >
          <button
            type="button"
            aria-current={activeTab === 'home' ? 'page' : undefined}
            onClick={goHome}
            className={`inline-flex min-h-[32px] shrink-0 items-center px-3 sm:px-4 text-label font-medium whitespace-nowrap transition-all duration-150 cursor-pointer ${
              activeTab === 'home'
                ? 'bg-panel text-fg shadow-lm-sm'
                : 'text-fg-muted hover:text-fg'
            }`}
          >
            {t.nav.home}
          </button>

          <button
            type="button"
            aria-current={activeTab === 'workspace' ? 'page' : undefined}
            onClick={handleClickWorkspace}
            className={`inline-flex min-h-[32px] shrink-0 items-center px-3 sm:px-4 text-label font-medium whitespace-nowrap transition-all duration-150 cursor-pointer ${
              activeTab === 'workspace'
                ? 'bg-panel text-fg shadow-lm-sm'
                : 'text-fg-muted hover:text-fg'
            }`}
          >
            {t.nav.workspace}
          </button>

          {activeTab === 'audit' && (
            <button
              type="button"
              aria-current="page"
              onClick={enterAudit}
              className="inline-flex min-h-[32px] shrink-0 items-center bg-panel px-3 sm:px-4 text-label font-medium whitespace-nowrap text-fg shadow-lm-sm transition-all duration-150 cursor-pointer"
            >
              {copy("用量与审计","用量與稽核","Usage and audit")}
            </button>
          )}

          {activeTab === 'admin_evals' && (
            <button
              type="button"
              aria-current="page"
              onClick={() => enterAdminEvals()}
              className="inline-flex min-h-[32px] shrink-0 items-center bg-panel px-3 sm:px-4 text-label font-medium whitespace-nowrap text-fg shadow-lm-sm transition-all duration-150 cursor-pointer"
            >
              {copy("Agent 评测","Agent 評測","Agent evaluations")}
            </button>
          )}
        </nav>
      </div>

      {/* Right: Guest Login CTA OR Notification Bell + Unified Account Popover */}
      <div className="flex shrink-0 items-center gap-2">
        {!isAuthenticated ? (
          <Button variant="primary" size="sm" onClick={handleClickLogin}>
            {t.nav.login}
          </Button>
        ) : (
          <>
            <NotificationBellPopover variant="topnav" />
            <UserAccountPopover variant="bar" />
          </>
        )}
      </div>
    </header>
  );
}
