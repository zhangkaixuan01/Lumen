import { useModalFocus } from '@/hooks/useDialogFocus';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { labelFor } from '@/lib/profileLabels';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { Suspense, lazy, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { AlertCircle, Check, X } from 'lucide-react';
import { LogoutConfirmModal } from '@/components/common/LogoutConfirmModal';
import { Button, IconButton, SegmentedControl, type SegmentedOption } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { type SettingsSection, useRuntimeStore } from '@/store/useRuntimeStore';
import type { MemoryScope } from '@/types/canvas';
import { MemorySection } from './MemorySection';
import { SettingsSectionLoading } from './SettingsFields';
import { ProfileSection } from './ProfileSection';
import { PreferencesSection } from './PreferencesSection';
import { ProvidersSection } from './ProvidersSection';

const APP_VERSION = 'v0.1.0';

const EvalSettingsSection = lazy(() => import('./EvalSettingsSection'));
const McpConnectorsSection = lazy(() => import('./McpConnectorsSection'));

export function SettingsModal() {
  const open = useRuntimeStore((s) => s.settingsModalOpen);
  const section = useRuntimeStore((s) => s.settingsSection);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const isAdmin = Boolean(useAuthStore((s) => s.user?.is_admin));
  const logout = useAuthStore((s) => s.logout);
  const goHome = useCanvasStore((s) => s.goHome);

  const locale = usePreferencesStore(s => s.locale);
  const sectionTabs = useMemo<SegmentedOption<SettingsSection>[]>(() => {
    const tabs: SegmentedOption<SettingsSection>[] = [
      { value: 'profile', label: labelFor('个人资料') },
      { value: 'preferences', label: labelFor('偏好') },
      { value: 'memory', label: labelFor('记忆') },
      { value: 'providers', label: labelFor('模型服务') },
      { value: 'connectors', label: labelFor('连接器') },
    ];
    if (isAdmin) tabs.push({ value: 'eval', label: labelFor('评测配置') });
    return tabs;
  }, [isAdmin, locale]);

  useEffect(() => {
    if (open && !isAdmin && section === 'eval') {
      openSettingsModal(true, 'profile');
    }
  }, [open, isAdmin, section, openSettingsModal]);

  const presence = usePresence(open, 200);
  const setup = useRuntimeStore(s => !!s.pendingByokAction);
  const modal = useModalFocus(open, setup ? '[data-home-prompt], [data-canvas-stage]' : '[data-account-trigger], [data-canvas-more]');
  const panelId = useId();
  const visibleSection = !isAdmin && section === 'eval' ? 'profile' : section;
  const keepPendingByokOnCloseRef = useRef(false);
  const saveRef = useRef<(() => Promise<void>) | null>(null);
  const dirtyRef = useRef(false);
  const [openSessionTick, setOpenSessionTick] = useState(0);
  const [saveFn, setSaveFn] = useState<(() => Promise<void>) | null>(null);
  const [sectionDirty, setSectionDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [connectorBusy, setConnectorBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState('');
  const [discardOpen, setDiscardOpen] = useState(false);
  const [logoutConfirmOpen, setLogoutConfirmOpen] = useState(false);
  const savedTimerRef = useRef<number | null>(null);

  useEffect(() => {
    dirtyRef.current = sectionDirty;
  }, [sectionDirty]);

  const registerSave = useCallback((fn: (() => Promise<void>) | null) => {
    saveRef.current = fn;
    setSaveFn(() => fn);
  }, []);

  const handleSectionDirtyChange = useCallback((dirty: boolean) => {
    if (dirty && !dirtyRef.current) setSaved(false);
    if (!dirty) setSaveError('');
    dirtyRef.current = dirty;
    setSectionDirty(dirty);
  }, []);

  const handleNavigateSection = useCallback(
    async (targetSection: SettingsSection, memoryScope?: MemoryScope | null) => {
      if (targetSection === section && memoryScope === undefined) return;
      if (saving || connectorBusy || (dirtyRef.current && !saveRef.current)) return;
      if (
        (section === 'profile' ||
          section === 'preferences' ||
          section === 'providers' ||
          section === 'eval') &&
        dirtyRef.current &&
        saveRef.current
      ) {
        setSaving(true);
        setSaveError('');
        try {
          await saveRef.current();
          dirtyRef.current = false;
          setSectionDirty(false);
        } catch (err) {
          const fallbackMsg =
            section === 'profile'
              ? labelFor("保存个人资料失败")
              : section === 'providers'
                ? labelFor("保存模型服务配置失败")
                : section === 'eval'
                  ? labelFor("保存评测配置失败")
                  : labelFor("保存偏好设置失败");
          const msg = err instanceof Error ? err.message : fallbackMsg;
          setSaveError(msg);
          useRuntimeStore.getState().showToast(msg, 'warning');
          return;
        } finally {
          setSaving(false);
        }
      }
      if (!useRuntimeStore.getState().settingsModalOpen) return;
      openSettingsModal(true, targetSection, memoryScope);
    },
    [saving, connectorBusy, section, openSettingsModal],
  );

  const closeModal = useCallback(
    (opts?: { keepPendingByok?: boolean }) => {
      if (opts?.keepPendingByok) {
        keepPendingByokOnCloseRef.current = true;
      } else {
        keepPendingByokOnCloseRef.current = false;
        useRuntimeStore.getState().setPendingByokAction(null);
      }
      openSettingsModal(false);
    },
    [openSettingsModal],
  );

  const handleClose = useCallback(() => {
    if (saving || connectorBusy) return;
    if (dirtyRef.current) setDiscardOpen(true);
    else closeModal();
  }, [closeModal, saving, connectorBusy]);

  useEscapeLayer(
    open && !logoutConfirmOpen && !discardOpen,
    () => {
      handleClose();
      return true;
    },
    LAYERS.SETTINGS,
  );

  const wasOpenRef = useRef(open);
  useEffect(() => {
    if (!wasOpenRef.current && open) {
      setOpenSessionTick((t) => t + 1);
      dirtyRef.current = false;
      setSectionDirty(false);
      setConnectorBusy(false);
    } else if (wasOpenRef.current && !open) {
      setConnectorBusy(false);
      if (!keepPendingByokOnCloseRef.current) {
        useRuntimeStore.getState().setPendingByokAction(null);
      }
      keepPendingByokOnCloseRef.current = false;
    }
    wasOpenRef.current = open;
  }, [open]);

  useEffect(() => {
    return () => {
      if (savedTimerRef.current !== null) {
        window.clearTimeout(savedTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (savedTimerRef.current !== null) {
      window.clearTimeout(savedTimerRef.current);
      savedTimerRef.current = null;
    }
    setDiscardOpen(false);
    setSaved(false);
    setSaveError('');
  }, [section, open]);

  const hasFooter = section !== 'memory' && section !== 'connectors';

  const handleSave = useCallback(async () => {
    if (!saveRef.current || saving || !dirtyRef.current) return;
    setSaving(true);
    setSaveError('');
    try {
      await saveRef.current();
      dirtyRef.current = false;
      setSectionDirty(false);
      if (savedTimerRef.current !== null) {
        window.clearTimeout(savedTimerRef.current);
      }
      setSaved(true);
      savedTimerRef.current = window.setTimeout(() => {
        savedTimerRef.current = null;
        setSaved(false);
      }, 1600);
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : labelFor("保存失败"));
    } finally {
      setSaving(false);
    }
  }, [saving]);

  const handleSubmitEnter = useCallback(() => {
    void handleSave();
  }, [handleSave]);

  if (!presence.mounted || typeof document === 'undefined') return null;

  return createPortal(
    <>
      <div
        {...modal}
        aria-label={labelFor("设置")}
        style={{ zIndex: LAYERS.SETTINGS }}
        onClick={(e) => e.stopPropagation()}
        className={`fixed inset-0 flex items-center justify-center p-4 sm:p-6 transition-opacity duration-180 ${
          presence.active ? 'bg-scrim opacity-100' : 'pointer-events-none opacity-0'
        }`}
      >
        <div
          onClick={(e) => e.stopPropagation()}
          onKeyDown={(e) => {
            if (e.key === 'Escape') return;
            e.stopPropagation();
          }}
          className={`flex h-[min(680px,calc(100dvh-32px))] w-[min(920px,calc(100vw-32px))] sm:h-[min(680px,calc(100dvh-48px))] sm:w-[min(920px,calc(100vw-48px))] flex-col overflow-hidden rounded-[24px] border border-line bg-panel text-fg shadow-lm-lg transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
            presence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
          }`}
        >
          {/* Top Bar */}
          <header className="lm-settings-head flex min-h-[60px] shrink-0 items-center justify-between gap-3 border-b border-line px-5 py-3.5 sm:gap-4 sm:px-7">
            <div className="flex min-w-0 flex-1 items-center gap-3 sm:gap-4">
              <span className="shrink-0 text-heading leading-tight font-semibold text-fg">{labelFor("设置")}</span>
              <SegmentedControl
                ariaLabel={labelFor("设置")}
                panelId={panelId}
                className="min-w-0 shrink overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
                value={visibleSection}
                onChange={(next) => void handleNavigateSection(next)}
                options={sectionTabs}
              />
              <span className="hidden shrink-0 font-mono text-[11px] text-fg-faint tabular-nums sm:inline">
                {APP_VERSION}
              </span>
            </div>

            <IconButton
              size="md"
              disabled={saving || connectorBusy}
              onClick={handleClose}
              title={labelFor("关闭 (Esc)")}
              aria-label={labelFor("关闭设置")}
              className="lm-dismiss -mr-1.5"
            >
              <X className="h-4 w-4" />
            </IconButton>
          </header>

          {/* Scrollable Body */}
          <div
            id={panelId}
            role="tabpanel"
            aria-labelledby={panelId + '-' + visibleSection}
            className="lm-settings-body min-h-0 flex-1 overflow-y-auto bg-canvas p-4 sm:px-7 sm:py-6">
            <div key={`${section}-${openSessionTick}`} inert={saving} aria-busy={saving}>
              {section === 'profile' && (
                <ProfileSection
                  registerSave={registerSave}
                  onDirtyChange={handleSectionDirtyChange}
                  onSubmitEnter={handleSubmitEnter}
                  onRequestLogout={() => setLogoutConfirmOpen(true)}
                />
              )}
              {section === 'preferences' && (
                <PreferencesSection
                  open={open}
                  registerSave={registerSave}
                  onDirtyChange={handleSectionDirtyChange}
                  onSubmitEnter={handleSubmitEnter}
                  onNavigateSection={handleNavigateSection}
                />
              )}
              {section === 'memory' && <MemorySection />}
              {section === 'providers' && (
                <ProvidersSection
                  registerSave={registerSave}
                  onDirtyChange={handleSectionDirtyChange}
                  onSubmitEnter={handleSubmitEnter}
                  closeModal={closeModal}
                />
              )}
              {section === 'connectors' && (
                <Suspense fallback={<SettingsSectionLoading />}>
                  <McpConnectorsSection onBusyChange={setConnectorBusy} />
                </Suspense>
              )}
              {section === 'eval' && isAdmin && (
                <Suspense fallback={<SettingsSectionLoading />}>
                  <EvalSettingsSection
                    registerSave={registerSave}
                    onDirtyChange={handleSectionDirtyChange}
                    onSubmitEnter={handleSubmitEnter}
                    closeModal={closeModal}
                  />
                </Suspense>
              )}
            </div>
          </div>

          {/* Sticky Footer */}
          {hasFooter && (
            <footer className="flex min-h-[60px] shrink-0 flex-wrap items-center justify-between gap-2 border-t border-line px-5 py-3.5 sm:px-7">
              <div className="min-w-0 flex-1">
                {saveError ? (
                  <span role="alert" className="inline-flex max-w-full items-center gap-1.5 text-[12px] text-danger">
                    <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                    <span className="max-h-[18dvh] overflow-y-auto break-words">{saveError}</span>
                  </span>
                ) : saved && !sectionDirty ? (
                  <span role="status" className="inline-flex items-center gap-1.5 text-[12px] text-ok">
                    <Check className="h-3.5 w-3.5 shrink-0" />
                    <span>{labelFor("已保存")}</span>
                  </span>
                ) : sectionDirty ? (
                  <span role="status" className="inline-flex items-center gap-2 text-[12px] text-fg-muted">
                    <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" />
                    <span>{labelFor("未保存 · 切换分区时自动保存")}</span>
                  </span>
                ) : null}
              </div>

              <div className="ml-auto flex shrink-0 flex-wrap items-center gap-2">
                <Button variant="ghost" disabled={saving} onClick={handleClose}>
                  {labelFor("取消")}
                </Button>
                <Button
                  variant="primary"
                  loading={saving}
                  disabled={!saveFn || saving || !sectionDirty}
                  onClick={() => void handleSave()}
                >
                  {labelFor("保存")}
                </Button>
              </div>
            </footer>
          )}
        </div>
      </div>

      <ConfirmDialogModal
        open={discardOpen}
        title={labelFor("放弃未保存的修改？")}
        description={labelFor("关闭设置会放弃当前分区中未保存的修改。")}
        confirmLabel={labelFor("放弃修改")}
        cancelLabel={labelFor("继续编辑")}
        onCancel={() => setDiscardOpen(false)}
        onConfirm={() => {
          setDiscardOpen(false);
          closeModal();
        }}
      />
      <LogoutConfirmModal
        open={logoutConfirmOpen}
        onCancel={() => setLogoutConfirmOpen(false)}
        onConfirm={() => {
          setLogoutConfirmOpen(false);
          openSettingsModal(false);
          logout();
          goHome();
        }}
      />
    </>,
    document.body,
  );
}
