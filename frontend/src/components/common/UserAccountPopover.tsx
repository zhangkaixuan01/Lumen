import { labelFor } from '@/lib/profileLabels';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  BarChart3,
  Check,
  ChevronDown,
  FlaskConical,
  KeyRound,
  LogOut,
  Monitor,
  Moon,
  Plus,
  Settings,
  SlidersHorizontal,
  Sun,
  Trash2,
  Users,
} from 'lucide-react';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { LogoutConfirmModal } from '@/components/common/LogoutConfirmModal';
import { TeamMembersModal } from '@/components/common/TeamMembersModal';
import { Avatar, Button, Dialog, IconButton, Input, SegmentedControl } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LOCALE_OPTIONS, useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { type LocaleCode, type ThemeMode, usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { TeamItem } from '@/types/canvas';

export interface UserAccountPopoverProps {
  /** 'bar' shows [Team name + Avatar]; 'avatar' shows compact avatar circle only (for CanvasTopBar) */
  variant?: 'bar' | 'avatar';
}

export function UserAccountPopover({ variant = 'bar' }: UserAccountPopoverProps) {
  const goHome = useNavigationStore((s) => s.goHome);
  const enterWorkspace = useNavigationStore((s) => s.enterWorkspace);
  const enterAudit = useNavigationStore((s) => s.enterAudit);
  const enterAdminEvals = useNavigationStore((s) => s.enterAdminEvals);

  const token = useAuthStore((s) => s.token);
  const user = useAuthStore((s) => s.user);
  const logout = useAuthStore((s) => s.logout);

  const teams = useTeamStore((s) => s.teams);
  const activeTeamId = useTeamStore((s) => s.activeTeamId);
  const loadTeams = useTeamStore((s) => s.loadTeams);
  const setActiveTeamId = useTeamStore((s) => s.setActiveTeamId);
  const createTeam = useTeamStore((s) => s.createTeam);
  const renameTeam = useTeamStore((s) => s.renameTeam);
  const deleteTeam = useTeamStore((s) => s.deleteTeam);

  const themeMode = usePreferencesStore((s) => s.themeMode);
  const setThemeMode = usePreferencesStore((s) => s.setThemeMode);
  const { locale, setLocale, t } = useI18n();

  const isAuthenticated = Boolean(token && user);

  const [open, setOpen] = useState(false);
  const hasBlockingOverlay = useRuntimeStore((s) =>
    Boolean(
      s.searchModalOpen ||
        s.shortcutsModalOpen ||
        s.shareModalOpen ||
        s.settingsModalOpen ||
        s.characterModalOpen ||
        s.storyboardOpen ||
        s.fullscreenNodeId ||
        s.imageStudioNodeId ||
        s.videoStudioNodeId ||
        s.audioStudioNodeId ||
        s.saveTemplateModalNodeIds,
    ),
  );
  const [popoverPos, setPopoverPos] = useState<{ top: number; right: number }>({ top: 48, right: 16 });
  const [logoutConfirmOpen, setLogoutConfirmOpen] = useState(false);

  const [createTeamOpen, setCreateTeamOpen] = useState(false);
  const [newTeamName, setNewTeamName] = useState('');
  const [submittingTeam, setSubmittingTeam] = useState(false);

  const [editingTeam, setEditingTeam] = useState<TeamItem | null>(null);
  const [editTeamName, setEditTeamName] = useState('');
  const [confirmDeleteTeam, setConfirmDeleteTeam] = useState<TeamItem | null>(null);
  const [teamModalState, setTeamModalState] = useState<{
    mode: 'manage' | 'join';
    team?: TeamItem | null;
  } | null>(null);

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!isAuthenticated || !user?.id) return;
    void loadTeams().catch(() => {});
  }, [isAuthenticated, user?.id, loadTeams]);

  const syncPosition = () => {
    const el = triggerRef.current;
    if (!el || typeof window === 'undefined') return;
    const rect = el.getBoundingClientRect();
    setPopoverPos({
      top: Math.round(rect.bottom + 8),
      right: Math.max(12, Math.round(window.innerWidth - rect.right)),
    });
  };

  useEscapeLayer(
    open,
    () => {
      setOpen(false);
      return true;
    },
    LAYERS.ACCOUNT_POPOVER,
  );

  useLayoutEffect(() => {
    if (!open) return;
    syncPosition();
  }, [open]);

  useEffect(() => {
    if (open && hasBlockingOverlay) {
      setOpen(false);
    }
  }, [open, hasBlockingOverlay]);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (!tgt) return;
      if (triggerRef.current?.contains(tgt) || panelRef.current?.contains(tgt)) return;
      setOpen(false);
    };
    const onResize = () => syncPosition();
    window.addEventListener('pointerdown', onDown, true);
    window.addEventListener('resize', onResize);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
      window.removeEventListener('resize', onResize);
    };
  }, [open]);

  if (!isAuthenticated || !user) return null;

  const displayName = user.nickname || user.username || 'U';
  const subTitleText = user.email || (user.username ? `@${user.username}` : '');

  const activeTeam =
    teams.find((tm) => tm.id === activeTeamId) ??
    teams.find((tm) => tm.is_default) ??
    teams[0] ??
    null;
  const fallbackTeamName =
    locale === 'en'
      ? `${displayName}'s Team`
      : locale === 'zh-TW'
        ? `${displayName}的團隊`
        : `${displayName}的团队`;
  const activeTeamName = activeTeam?.name || fallbackTeamName;

  const createTeamFailedMsg =
    locale === 'en'
      ? 'Failed to create team'
      : locale === 'zh-TW'
        ? '建立團隊失敗'
        : '创建团队失败';
  const renameTeamFailedMsg =
    locale === 'en'
      ? 'Failed to rename team'
      : locale === 'zh-TW'
        ? '重新命名團隊失敗'
        : '修改团队名称失败';
  const deleteTeamFailedMsg =
    locale === 'en'
      ? 'Failed to delete team'
      : locale === 'zh-TW'
        ? '解散團隊失敗'
        : '删除团队失败';
  const deleteTeamConfirmLabel =
    locale === 'en' ? t.userMenu.deleteTeam : locale === 'zh-TW' ? '確認解散' : '确认解散';
  const deleteTeamDesc =
    locale === 'en'
      ? `Dissolve team "${confirmDeleteTeam?.name ?? ''}"? All projects and canvases in this team space will be permanently deleted and cannot be recovered.`
      : locale === 'zh-TW'
        ? `確定要解散團隊「${confirmDeleteTeam?.name ?? ''}」嗎？該團隊空間內的全部專案與畫布將被永久刪除且無法復原。`
        : `确定要解散团队「${confirmDeleteTeam?.name ?? ''}」吗？该团队空间内的全部项目与画布将被永久删除且无法恢复。`;

  const handleSelectTeam = (team: TeamItem) => {
    setActiveTeamId(team.id);
    setOpen(false);
    enterWorkspace({ space: 'team', folder: null });
  };

  const handleCreateTeamSubmit = async () => {
    const clean = newTeamName.trim();
    if (!clean || submittingTeam) return;
    setSubmittingTeam(true);
    try {
      await createTeam(clean);
      setCreateTeamOpen(false);
      setNewTeamName('');
      enterWorkspace({ space: 'team', folder: null });
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : createTeamFailedMsg, 'warning');
    } finally {
      setSubmittingTeam(false);
    }
  };

  const handleRenameTeamSubmit = async () => {
    if (!editingTeam || !editTeamName.trim() || submittingTeam) return;
    setSubmittingTeam(true);
    try {
      await renameTeam(editingTeam.id, editTeamName.trim());
      setEditingTeam(null);
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : renameTeamFailedMsg, 'warning');
    } finally {
      setSubmittingTeam(false);
    }
  };

  return (
    <>
      {variant === 'avatar' ? (
        <button
          ref={triggerRef}
          data-account-trigger=""
          type="button"
          data-topbar-popover="true"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-label={displayName}
          title={`${displayName} · ${t.userMenu.settings}`}
          className="inline-flex h-7 w-7 items-center justify-center rounded-full ring-1 ring-line transition hover:ring-line-strong cursor-pointer"
        >
          <Avatar src={user.avatar_url} name={displayName} seed={user.id} size={24} />
        </button>
      ) : (
        <button
          ref={triggerRef}
          data-account-trigger=""
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-label={displayName}
          className="inline-flex h-8 items-center gap-2 rounded-full border border-line bg-panel/80 px-1.5 text-[12px] font-medium text-fg shadow-2xs backdrop-blur-md transition-colors hover:border-line-strong hover:bg-panel sm:pr-1.5 sm:pl-3 cursor-pointer"
        >
          <span className="hidden max-w-[116px] truncate text-fg-muted sm:inline">
            {locale === 'en' ? 'Team · ' : locale === 'zh-TW' ? '團隊 · ' : '团队 · '}{activeTeamName}
          </span>
          <ChevronDown className="hidden h-3.5 w-3.5 text-fg-faint sm:block" />
          <Avatar src={user.avatar_url} name={displayName} seed={user.id} size={22} />
        </button>
      )}

      {open &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={panelRef}
            data-topbar-popover="true"
            style={{ top: popoverPos.top, right: popoverPos.right, zIndex: LAYERS.ACCOUNT_POPOVER }}
            className="lumen-anim-popover-tr fixed max-h-[calc(100dvh-72px)] w-[300px] max-w-[calc(100vw-24px)] overflow-y-auto rounded-[18px] border border-line-strong/80 bg-elevated/96 p-2.5 text-[13px] text-fg shadow-lm-lg backdrop-blur-2xl select-none"
          >
            {/* Account Summary */}
            <div className="flex items-center gap-2.5 rounded-[8px] px-2.5 py-2">
              <Avatar src={user.avatar_url} name={displayName} seed={user.id} size={34} />
              <div className="min-w-0 flex-1">
                <div className="truncate font-semibold text-fg">{displayName}</div>
                {subTitleText && (
                  <div className="truncate text-[12px] text-fg-faint">{subTitleText}</div>
                )}
              </div>
              <IconButton
                size="sm"
                title={t.userMenu.settings}
                aria-label={t.userMenu.settings}
                onClick={() => {
                  setOpen(false);
                  useRuntimeStore.getState().openSettingsModal(true, 'profile');
                }}
              >
                <SlidersHorizontal className="h-4 w-4" />
              </IconButton>
            </div>

            <div className="my-1.5 h-px bg-line" />

            {/* Teams Flat Section (Zero cascading side flyouts) */}
            <div className="px-2 pt-1 pb-1.5">
              <div className="mb-1.5 flex items-center justify-between">
                <span className="text-[11px] font-medium text-fg-faint">
                  {t.userMenu.teamsSection}
                </span>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={() => {
                      setOpen(false);
                      setTeamModalState({ mode: 'join', team: activeTeam });
                    }}
                    title={t.userMenu.joinByCode}
                    className="inline-flex h-6 items-center gap-1 rounded-[6px] px-1.5 text-[11px] font-medium text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    <KeyRound className="h-3 w-3" />
                    <span>{locale === 'en' ? 'Join' : labelFor("加入")}</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setOpen(false);
                      setNewTeamName('');
                      setCreateTeamOpen(true);
                    }}
                    className="inline-flex h-6 items-center gap-1 rounded-[6px] px-1.5 text-[11px] font-medium text-accent hover:bg-accent-soft cursor-pointer"
                  >
                    <Plus className="h-3 w-3" />
                    <span>{t.userMenu.createTeam}</span>
                  </button>
                </div>
              </div>

              <div className="max-h-36 space-y-0.5 overflow-y-auto">
                {teams.map((tm) => {
                  const selected = activeTeam?.id === tm.id;
                  const canManage = tm.role === 'owner' || tm.owner_id === user.id;
                  return (
                    <div
                      key={tm.id}
                      className={`group flex h-8 items-center justify-between gap-1 rounded-[8px] px-1.5 transition-colors ${
                        selected ? 'bg-control text-fg' : 'text-fg-muted hover:bg-hover hover:text-fg'
                      }`}
                    >
                      <button
                        type="button"
                        onClick={() => handleSelectTeam(tm)}
                        className="flex h-full min-w-0 flex-1 items-center gap-2 rounded-[6px] px-0.5 text-left cursor-pointer"
                      >
                        <Avatar name={tm.name} seed={tm.id} size={18} />
                        <span className="truncate text-[12px] font-medium">{tm.name}</span>
                      </button>
                      <div className="flex shrink-0 items-center gap-0.5">
                        <button
                          type="button"
                          aria-label={t.userMenu.memberManage}
                          title={t.userMenu.memberManage}
                          onClick={(e) => {
                            e.stopPropagation();
                            setOpen(false);
                            setTeamModalState({ mode: 'manage', team: tm });
                          }}
                          className={`flex h-6 w-6 items-center justify-center rounded-[6px] text-fg-faint hover:bg-panel hover:text-fg cursor-pointer ${
                            selected
                              ? 'opacity-100'
                              : 'opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100'
                          }`}
                        >
                          <Users className="h-3.5 w-3.5" />
                        </button>
                        {canManage && (
                          <button
                            type="button"
                            aria-label={t.userMenu.manageTeamTitle}
                            title={t.userMenu.manageTeamTitle}
                            onClick={(e) => {
                              e.stopPropagation();
                              setOpen(false);
                              setEditingTeam(tm);
                              setEditTeamName(tm.name);
                            }}
                            className={`flex h-6 w-6 items-center justify-center rounded-[6px] text-fg-faint hover:bg-panel hover:text-fg cursor-pointer ${
                              selected
                                ? 'opacity-100'
                                : 'opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100'
                            }`}
                          >
                            <Settings className="h-3.5 w-3.5" />
                          </button>
                        )}
                        {selected && <Check className="h-3.5 w-3.5 text-accent" />}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>

            <div className="my-1 h-px bg-line" />

            {/* Inline Theme & Language Segmented Rows */}
            <div className="space-y-2 px-2 py-1.5">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[12px] text-fg-muted">{t.userMenu.appearance}</span>
                <SegmentedControl<ThemeMode>
                  kind="radio" ariaLabel={t.userMenu.appearance}
                  size="sm"
                  value={themeMode}
                  onChange={setThemeMode}
                  options={[
                    {
                      value: 'system',
                      label: t.userMenu.themeSystem,
                      icon: <Monitor className="h-3 w-3" />,
                    },
                    {
                      value: 'light',
                      label: t.userMenu.themeLight,
                      icon: <Sun className="h-3 w-3" />,
                    },
                    {
                      value: 'dark',
                      label: t.userMenu.themeDark,
                      icon: <Moon className="h-3 w-3" />,
                    },
                  ]}
                />
              </div>

              <div className="flex items-center justify-between gap-2">
                <span className="text-[12px] text-fg-muted">{t.userMenu.language}</span>
                <SegmentedControl<LocaleCode>
                  kind="radio" ariaLabel={t.userMenu.language}
                  size="sm"
                  value={locale}
                  onChange={setLocale}
                  options={LOCALE_OPTIONS.map((opt) => ({
                    value: opt.code,
                    label: opt.shortLabel,
                  }))}
                />
              </div>
            </div>

            <div className="my-1 h-px bg-line" />

            {/* Actions */}
            <div className="space-y-0.5">
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  enterAudit();
                }}
                className="flex h-8 w-full items-center gap-2.5 rounded-[8px] px-2.5 text-left text-[13px] text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                <BarChart3 className="h-4 w-4 shrink-0" />
                <span>{labelFor("用量与审计")}</span>
              </button>

              {user.is_admin && (
                <button
                  type="button"
                  onClick={() => {
                    setOpen(false);
                    enterAdminEvals();
                  }}
                  className="flex h-8 w-full items-center gap-2.5 rounded-[8px] px-2.5 text-left text-[13px] text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <FlaskConical className="h-4 w-4 shrink-0" />
                  <span>{labelFor("Agent 评测与版本")}</span>
                </button>
              )}

              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  useRuntimeStore.getState().openSettingsModal(true, 'profile');
                }}
                className="flex h-8 w-full items-center gap-2.5 rounded-[8px] px-2.5 text-left text-[13px] text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                <SlidersHorizontal className="h-4 w-4 shrink-0" />
                <span>{t.userMenu.settings}</span>
              </button>

              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  setLogoutConfirmOpen(true);
                }}
                className="flex h-8 w-full items-center gap-2.5 rounded-[8px] px-2.5 text-left text-[13px] text-fg-muted hover:bg-danger/12 hover:text-danger cursor-pointer"
              >
                <LogOut className="h-4 w-4 shrink-0" />
                <span>{t.userMenu.logout}</span>
              </button>
            </div>
          </div>,
          document.body,
        )}

      {/* Create Team Dialog */}
      <Dialog
        open={createTeamOpen}
        onClose={() => {
          if (!submittingTeam) setCreateTeamOpen(false);
        }}
        title={t.userMenu.createTeamTitle}
        maxWidthClass="max-w-[400px]"
        zIndex={LAYERS.TEAM_MODAL}
        disableClose={submittingTeam}
        footer={
          <>
            <Button
              variant="ghost"
              disabled={submittingTeam}
              onClick={() => setCreateTeamOpen(false)}
            >
              {t.workspace.cancel}
            </Button>
            <Button
              variant="primary"
              loading={submittingTeam}
              disabled={!newTeamName.trim()}
              onClick={() => void handleCreateTeamSubmit()}
            >
              {t.userMenu.createConfirm}
            </Button>
          </>
        }
      >
        <Input
          autoFocus
          value={newTeamName}
          onChange={(e) => setNewTeamName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
              void handleCreateTeamSubmit();
            }
          }}
          placeholder={t.userMenu.teamNamePlaceholder}
        />
      </Dialog>

      {/* Edit / Delete Team Dialog */}
      <Dialog
        open={Boolean(editingTeam)}
        onClose={() => {
          if (!submittingTeam) setEditingTeam(null);
        }}
        title={t.userMenu.manageTeamTitle}
        maxWidthClass="max-w-[420px]"
        zIndex={LAYERS.TEAM_MODAL}
        disableClose={submittingTeam}
        footer={
          <div className="flex w-full items-center justify-between gap-2">
            {editingTeam && !editingTeam.is_default ? (
              <Button
                variant="ghost"
                size="sm"
                disabled={submittingTeam}
                icon={<Trash2 className="h-3.5 w-3.5 text-danger" />}
                onClick={() => {
                  const target = editingTeam;
                  setEditingTeam(null);
                  setConfirmDeleteTeam(target);
                }}
                className="text-danger hover:bg-danger/12 hover:text-danger"
              >
                {t.userMenu.deleteTeam}
              </Button>
            ) : (
              <span />
            )}
            <div className="flex items-center gap-2">
              <Button
                variant="ghost"
                disabled={submittingTeam}
                onClick={() => setEditingTeam(null)}
              >
                {t.workspace.cancel}
              </Button>
              <Button
                variant="primary"
                loading={submittingTeam}
                disabled={!editTeamName.trim()}
                onClick={() => void handleRenameTeamSubmit()}
              >
                {t.workspace.save}
              </Button>
            </div>
          </div>
        }
      >
        <Input
          autoFocus
          value={editTeamName}
          onChange={(e) => setEditTeamName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
              void handleRenameTeamSubmit();
            }
          }}
          placeholder={t.userMenu.teamNamePlaceholder}
        />
      </Dialog>

      <ConfirmDialogModal
        open={Boolean(confirmDeleteTeam)}
        title={t.userMenu.deleteTeam}
        description={deleteTeamDesc}
        confirmLabel={deleteTeamConfirmLabel}
        cancelLabel={t.workspace.cancel}
        onCancel={() => setConfirmDeleteTeam(null)}
        onConfirm={() => {
          const target = confirmDeleteTeam;
          setConfirmDeleteTeam(null);
          if (!target) return;
          void (async () => {
            try {
              const prevActiveTeamId = useTeamStore.getState().activeTeamId;
              await deleteTeam(target.id);
              const nav = useNavigationStore.getState();
              if (nav.workspaceSpace === 'team' && prevActiveTeamId === target.id) {
                nav.setWorkspaceFolder(null);
              }
              const cs = getCanvasStoreState();
              const activeCanvas = cs?.canvases.find((c) => c.id === cs.activeCanvasId);
              if (
                nav.currentView === 'canvas' &&
                cs?.activeSpaceType === 'team' &&
                (!activeCanvas?.team_id || activeCanvas.team_id === target.id)
              ) {
                nav.enterWorkspace({ space: 'team', folder: null });
              }
              if (typeof window !== 'undefined') {
                window.dispatchEvent(new CustomEvent('lumen:permissions-updated'));
              }
            } catch (err) {
              useRuntimeStore
                .getState()
                .showToast(err instanceof Error ? err.message : deleteTeamFailedMsg, 'warning');
            }
          })();
        }}
      />

      <LogoutConfirmModal
        open={logoutConfirmOpen}
        onCancel={() => setLogoutConfirmOpen(false)}
        onConfirm={() => {
          setLogoutConfirmOpen(false);
          logout();
          goHome();
        }}
      />

      <TeamMembersModal
        open={Boolean(teamModalState)}
        initialMode={teamModalState?.mode ?? 'manage'}
        team={teamModalState?.team}
        onClose={() => setTeamModalState(null)}
        onChanged={() => {
          void loadTeams().catch(() => {});
          if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('lumen:permissions-updated'));
          }
        }}
      />
    </>
  );
}
