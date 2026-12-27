import { permissionResultToast } from '@/lib/permissionResultToast';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  Bell,
  Check,
  CheckCheck,
  CheckCircle2,
  FolderCheck,
  ShieldOff,
  Users,
  XCircle,
} from 'lucide-react';
import { Avatar, Badge, Button, EmptyState, IconButton, Skeleton } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { formatRelativeTime } from '@/lib/formatTime';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useNotificationStore } from '@/store/useNotificationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { NotificationItem } from '@/types/canvas';

interface NotificationBellPopoverProps {
  variant?: 'topnav' | 'canvas';
}

let activePollerSubscribers = 0;
let pollerIntervalId: number | null = null;

function handleVisibilityOrFocus() {
  if (typeof document !== 'undefined' && document.visibilityState !== 'visible') {
    return;
  }
  const auth = useAuthStore.getState();
  if (!auth.token || !auth.user?.id) return;
  void useNotificationStore.getState().refreshUnreadCount();
}

function attachBackgroundSync(): () => void {
  activePollerSubscribers += 1;
  if (activePollerSubscribers === 1 && typeof window !== 'undefined') {
    pollerIntervalId = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        const auth = useAuthStore.getState();
        if (auth.token && auth.user?.id) {
          void useNotificationStore.getState().refreshUnreadCount();
        }
      }
    }, 15_000);
    window.addEventListener('focus', handleVisibilityOrFocus);
    document.addEventListener('visibilitychange', handleVisibilityOrFocus);
  }

  return () => {
    activePollerSubscribers = Math.max(0, activePollerSubscribers - 1);
    if (activePollerSubscribers === 0 && typeof window !== 'undefined') {
      if (pollerIntervalId !== null) {
        window.clearInterval(pollerIntervalId);
        pollerIntervalId = null;
      }
      window.removeEventListener('focus', handleVisibilityOrFocus);
      document.removeEventListener('visibilitychange', handleVisibilityOrFocus);
    }
  };
}

function resolveActorName(item: NotificationItem): string {
  const p = item.payload ?? {};
  const rawName =
    (typeof p.actor_nickname === 'string' && p.actor_nickname.trim()) ||
    (typeof p.actor_name === 'string' && p.actor_name.trim()) ||
    (typeof p.requester_name === 'string' && p.requester_name.trim()) ||
    (typeof p.nickname === 'string' && p.nickname.trim()) ||
    (typeof p.actor_username === 'string' && p.actor_username.trim()) ||
    (typeof p.username === 'string' && p.username.trim()) ||
    '';
  if (rawName) return rawName.replace(/^@/, '');
  const matchAt = item.title.match(/@([^\s申请邀已]+)/);
  if (matchAt?.[1]) return matchAt[1];
  return item.title.trim() || 'N';
}

export function NotificationBellPopover({
  variant = 'topnav',
}: NotificationBellPopoverProps) {
  const token = useAuthStore((s) => s.token);
  const user = useAuthStore((s) => s.user);
  const isAuthenticated = Boolean(token && user?.id);

  const items = useNotificationStore((s) => s.items);
  const nextCursor = useNotificationStore((s) => s.nextCursor);
  const unreadOnly = useNotificationStore((s) => s.unreadOnly);
  const setUnreadOnly = useNotificationStore((s) => s.setUnreadOnly);
  const listError = useNotificationStore((s) => s.listError);
  const loadMore = useNotificationStore((s) => s.loadMore);
  const unreadCount = useNotificationStore((s) => s.unreadCount);
  const loading = useNotificationStore((s) => s.loading);
  const resolvingIds = useNotificationStore((s) => s.resolvingIds);
  const refreshNotifications = useNotificationStore((s) => s.refreshNotifications);
  const markRead = useNotificationStore((s) => s.markRead);
  const markAllRead = useNotificationStore((s) => s.markAllRead);
  const resolveRequestInline = useNotificationStore((s) => s.resolveRequestInline);
  const setBellOpen = useNotificationStore((s) => s.setBellOpen);

  const { locale } = useI18n();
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
  const [pos, setPos] = useState<{ top: number; left: number }>({ top: 56, left: 0 });
  const [localError, setLocalError] = useState<string | null>(null);

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setBellOpen(open);
    return () => {
      if (open) setBellOpen(false);
    };
  }, [open, setBellOpen]);

  useEffect(() => {
    if (!isAuthenticated || !user?.id) {
      return;
    }
    return attachBackgroundSync();
  }, [isAuthenticated, user?.id]);

  const updatePopoverPosition = useCallback(() => {
    const btn = triggerRef.current;
    if (!btn || typeof window === 'undefined') return;
    const rect = btn.getBoundingClientRect();
    const popWidth = Math.min(384, window.innerWidth - 24);
    const left = Math.max(12, Math.min(rect.right - popWidth, window.innerWidth - popWidth - 12));
    const top = Math.max(12, Math.min(rect.bottom + 8, window.innerHeight - 100));
    setPos({ top, left });
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    updatePopoverPosition();
  }, [open, updatePopoverPosition]);

  useEffect(() => {
    if (open && hasBlockingOverlay) {
      setOpen(false);
    }
  }, [open, hasBlockingOverlay]);

  useEscapeLayer(
    open,
    () => {
      setOpen(false);
      return true;
    },
    LAYERS.NOTIFICATION_POPOVER,
  );

  useEffect(() => {
    if (!open) {
      setLocalError(null);
      return;
    }
    void refreshNotifications();

    const onPointerDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (!tgt) return;
      if (triggerRef.current?.contains(tgt) || popoverRef.current?.contains(tgt)) return;
      setOpen(false);
    };
    const onResize = () => updatePopoverPosition();

    window.addEventListener('pointerdown', onPointerDown, true);
    window.addEventListener('resize', onResize);
    return () => {
      window.removeEventListener('pointerdown', onPointerDown, true);
      window.removeEventListener('resize', onResize);
    };
  }, [open, refreshNotifications, updatePopoverPosition]);

  if (!isAuthenticated) return null;

  const handleNavigateNotification = async (item: NotificationItem) => {
    if (!item.is_read) {
      void markRead(item.id);
    }
    const p = item.payload ?? {};
    const teamId = typeof p.team_id === 'string' && p.team_id ? p.team_id : '';
    const canvasId =
      (typeof p.canvas_id === 'string' && p.canvas_id) ||
      (p.resource_type === 'canvas' && typeof p.resource_id === 'string' ? p.resource_id : '');
    const folderId =
      (typeof p.folder_id === 'string' && p.folder_id) ||
      (p.resource_type === 'folder' && typeof p.resource_id === 'string' ? p.resource_id : '');
    const folderName =
      (typeof p.folder_name === 'string' && p.folder_name) ||
      (typeof p.resource_name === 'string' && p.resource_name) ||
      '团队项目';

    if (canvasId) {
      setOpen(false);
      if (teamId) {
        useTeamStore.getState().setActiveTeamId(teamId);
        void useTeamStore.getState().loadTeams().catch(() => {});
      }
      await useNavigationStore
        .getState()
        .openCanvasInWorkspace(
          canvasId,
          folderId ? { id: folderId, name: folderName } : undefined,
        )
        .catch(() => {});
      return;
    }

    if (folderId) {
      setOpen(false);
      if (teamId) {
        useTeamStore.getState().setActiveTeamId(teamId);
        void useTeamStore.getState().loadTeams().catch(() => {});
      }
      useNavigationStore.getState().enterWorkspace({
        space: p.space_type === 'personal' && !teamId ? 'personal' : 'team',
        folder: { id: folderId, name: folderName },
      });
      return;
    }

    if (item.kind === 'team_invited' || teamId) {
      setOpen(false);
      if (teamId) {
        useTeamStore.getState().setActiveTeamId(teamId);
      }
      useNavigationStore.getState().enterWorkspace({ space: 'team', folder: null });
      void useTeamStore.getState().loadTeams().catch(() => {});
    }
  };

  const handleResolve = async (
    item: NotificationItem,
    action: 'approve' | 'reject',
    grantScope?: 'canvas' | 'folder',
  ) => {
    const reqId = String(item.payload?.request_id ?? '');
    if (!reqId) return;
    setLocalError(null);
    try {
      const result = await resolveRequestInline(
        item.id, reqId, action, grantScope,
        grantScope === 'folder' && item.payload?.resource_type === 'canvas'
          ? String(item.payload?.folder_id || '') : undefined,
      );
      if (!result) return;
      const toast = permissionResultToast(result, action, grantScope);
      useRuntimeStore.getState().showToast(toast.message, toast.tone);
    } catch (err) {
      const msg = err instanceof Error ? err.message : '处理权限申请失败';
      setLocalError(msg);
      useRuntimeStore.getState().showToast(msg, 'warning');
      void refreshNotifications();
    }
  };

  const badgeLabel = unreadCount > 9 ? '9+' : String(unreadCount);

  return (
    <>
      <IconButton
        ref={triggerRef}
        size={variant === 'canvas' ? 'sm' : 'md'}
        active={open}
        aria-label="消息通知"
        aria-expanded={open}
        title="消息通知"
        onClick={() => setOpen((v) => !v)}
        className="relative"
      >
        <Bell className="h-4 w-4" />
        {unreadCount > 0 && (
          <span className="pointer-events-none absolute -top-0.5 -right-0.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-accent px-1 text-[10px] leading-none font-semibold text-accent-fg tabular-nums">
            {badgeLabel}
          </span>
        )}
      </IconButton>

      {open &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={popoverRef}
            data-notification-bell-open="true"
            role="dialog"
            aria-label="消息通知"
            style={{ top: pos.top, left: pos.left, zIndex: LAYERS.NOTIFICATION_POPOVER }}
            className="lumen-anim-popover-tr fixed flex max-h-[min(520px,calc(100dvh-76px))] w-[384px] max-w-[calc(100vw-24px)] flex-col overflow-hidden rounded-[12px] border border-line-strong bg-elevated text-[13px] text-fg shadow-lm-lg"
          >
            {/* Header */}
            <div className="flex items-center justify-between border-b border-line px-5 py-3">
              <div className="flex items-center gap-2">
                <span className="text-[14px] font-semibold text-fg">通知</span>
                <Button
                  size="sm"
                  variant={unreadOnly ? 'secondary' : 'ghost'}
                  aria-pressed={unreadOnly}
                  onClick={() => void setUnreadOnly(!unreadOnly)}
                >
                  仅未读
                </Button>
                {unreadCount > 0 && <Badge tone="accent">{unreadCount} 未读</Badge>}
              </div>

              <Button
                variant="ghost"
                size="sm"
                disabled={unreadCount === 0 && items.every((i) => i.is_read)}
                icon={<CheckCheck className="h-3.5 w-3.5" />}
                onClick={() => void markAllRead()}
              >
                全部已读
              </Button>
            </div>

            {localError && (
              <div className="border-b border-danger/25 bg-danger/10 px-4 py-2 text-[12px] text-danger">
                {localError}
              </div>
            )}

            {/* List Body */}
            <div className="flex-1 divide-y divide-line overflow-y-auto">
              {loading && items.length === 0 ? (
                <div className="space-y-3 p-4">
                  <Skeleton className="h-14 w-full" />
                  <Skeleton className="h-14 w-full" />
                  <Skeleton className="h-14 w-full" />
                </div>
              ) : items.length === 0 ? (
                <EmptyState
                  icon={<Bell className="h-4 w-4" />}
                  title={listError ? "通知加载失败" : unreadOnly ? "暂无未读通知" : "暂无通知"}
                  description="团队邀请、权限申请与审批结果会实时推送到这里"
                />
              ) : (
                items.map((item) => {
                  const p = item.payload ?? {};
                  const isEditRequest = item.kind === 'edit_request';
                  const reqId = String(p.request_id ?? '');
                  const rawStatus = typeof p.request_status === 'string' ? p.request_status : '';
                  const isPendingRequest =
                    isEditRequest && Boolean(reqId) && (!rawStatus || rawStatus === 'pending');
                  const isBusy =
                    Boolean(resolvingIds[item.id]) || Boolean(reqId && resolvingIds[reqId]);
                  const noteText = String(p.message ?? item.body ?? '').trim();
                  const hasFolderUpgrade =
                    p.resource_type === 'canvas' && Boolean(p.folder_id) && p.can_grant_folder === true;
                  const folderName = String(p.folder_name || '所属项目');
                  const actorName = resolveActorName(item);

                  if (isEditRequest) {
                    return (
                      <div
                        key={item.id}
                        onClick={() => {
                          if (!item.is_read) void markRead(item.id);
                        }}
                        className={`px-4 py-3 transition-colors ${
                          !item.is_read ? 'bg-accent-soft/45' : 'hover:bg-hover'
                        }`}
                      >
                        <div className="flex items-start gap-2.5">
                          <div className="relative mt-0.5 shrink-0">
                            <Avatar
                              src={item.actor_avatar_url}
                              name={actorName}
                              seed={actorName || item.id}
                              size={30}
                            />
                            {!item.is_read && (
                              <span className="absolute -top-0.5 -right-0.5 h-2 w-2 rounded-full bg-accent ring-2 ring-elevated" />
                            )}
                          </div>

                          <div className="min-w-0 flex-1">
                            <div className="flex items-start justify-between gap-2">
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  void handleNavigateNotification(item);
                                }}
                                className="text-left text-[13px] leading-snug font-medium text-fg hover:underline cursor-pointer"
                              >
                                {item.title}
                              </button>
                              <span className="shrink-0 text-[11px] text-fg-faint tabular-nums">
                                {formatRelativeTime(item.created_at, locale)}
                              </span>
                            </div>

                            {noteText && (
                              <div className="mt-1.5 rounded-[8px] border border-line bg-control px-2.5 py-1.5 text-[12px] leading-relaxed text-fg-muted">
                                “{noteText}”
                              </div>
                            )}

                            {isPendingRequest && p.can_resolve === false ? (
                              <p className="mt-2 text-[12px] text-fg-muted">画布或管理权限已变更，无法继续审批。</p>
                            ) : isPendingRequest ? (
                              <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
                                {p.folder_changed === true && (
                                  <p className="w-full text-[12px] text-fg-muted">
                                    画布所属项目已变化，请从画布协作者面板确认新项目。
                                  </p>
                                )}
                                <Button
                                  variant="primary"
                                  size="sm"
                                  loading={isBusy}
                                  icon={<Check className="h-3.5 w-3.5" />}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    void handleResolve(
                                      item,
                                      'approve',
                                      p.resource_type === 'folder' ? 'folder' : 'canvas',
                                    );
                                  }}
                                >
                                  同意编辑
                                </Button>

                                {hasFolderUpgrade && (
                                  <Button
                                    variant="secondary"
                                    size="sm"
                                    disabled={isBusy}
                                    title={`授权编辑所属项目「${folderName}」下所有画布`}
                                    icon={<FolderCheck className="h-3.5 w-3.5 text-accent" />}
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      void handleResolve(item, 'approve', 'folder');
                                    }}
                                  >
                                    同意整项目
                                  </Button>
                                )}

                                <Button
                                  variant="ghost"
                                  size="sm"
                                  disabled={isBusy}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    void handleResolve(item, 'reject');
                                  }}
                                >
                                  拒绝
                                </Button>
                              </div>
                            ) : (
                              <div className="mt-2 flex items-center gap-1.5">
                                {rawStatus === 'rejected' ? (
                                  <Badge tone="neutral">
                                    <XCircle className="h-3 w-3" />
                                    <span>已拒绝</span>
                                  </Badge>
                                ) : (p.resolved_scope ?? p.grant_scope) === 'folder' ? (
                                  <Badge tone="ok">
                                    <CheckCircle2 className="h-3 w-3" />
                                    <span>已授权整项目</span>
                                  </Badge>
                                ) : (
                                  <Badge tone="ok">
                                    <CheckCircle2 className="h-3 w-3" />
                                    <span>已同意编辑</span>
                                  </Badge>
                                )}
                              </div>
                            )}
                          </div>
                        </div>
                      </div>
                    );
                  }

                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => void handleNavigateNotification(item)}
                      className={`flex w-full items-start gap-2.5 px-4 py-3 text-left transition-colors cursor-pointer ${
                        !item.is_read
                          ? 'bg-accent-soft/40 hover:bg-accent-soft/65'
                          : 'hover:bg-hover'
                      }`}
                    >
                      <div
                        className={`relative mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] ${
                          item.kind === 'edit_request_approved'
                            ? 'bg-ok/15 text-ok'
                            : item.kind === 'team_invited'
                              ? 'bg-info/15 text-info'
                              : item.kind === 'edit_permission_revoked' ||
                                  item.kind === 'edit_request_rejected'
                                ? 'bg-danger/15 text-danger'
                                : 'bg-control text-fg-muted'
                        }`}
                      >
                        {item.kind === 'edit_request_approved' ? (
                          <CheckCircle2 className="h-4 w-4" />
                        ) : item.kind === 'team_invited' ? (
                          <Users className="h-4 w-4" />
                        ) : item.kind === 'edit_permission_revoked' ? (
                          <ShieldOff className="h-4 w-4" />
                        ) : item.kind === 'edit_request_rejected' ? (
                          <XCircle className="h-4 w-4" />
                        ) : (
                          <Bell className="h-4 w-4" />
                        )}
                        {!item.is_read && (
                          <span className="absolute -top-0.5 -right-0.5 h-2 w-2 rounded-full bg-accent ring-2 ring-elevated" />
                        )}
                      </div>

                      <div className="min-w-0 flex-1">
                        <div className="flex items-start justify-between gap-2">
                          <span className="text-[13px] leading-snug font-medium text-fg">
                            {item.title}
                          </span>
                          <span className="shrink-0 text-[11px] text-fg-faint tabular-nums">
                            {formatRelativeTime(item.created_at, locale)}
                          </span>
                        </div>
                        {item.body && (
                          <p className="mt-1 line-clamp-2 text-[12px] leading-relaxed text-fg-muted">
                            {item.body}
                          </p>
                        )}
                      </div>
                    </button>
                  );
                })
              )}
              {(nextCursor || listError) && (
                <div className="flex justify-center py-2">
                  <Button
                    variant="ghost"
                    size="sm"
                    loading={loading}
                    onClick={() => void (listError === 'refresh' ? refreshNotifications() : loadMore())}
                  >
                    {listError ? '加载失败，点击重试' : '加载更多通知'}
                  </Button>
                </div>
              )}
            </div>
          </div>,
          document.body,
        )}
    </>
  );
}
