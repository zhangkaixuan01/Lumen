import { shortcut } from '@/lib/canvasShortcuts';
import { useCopy } from '@/lib/localeText';
import { permissionResultToast } from '@/lib/permissionResultToast';
import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import {
  Check,
  Clapperboard,
  Clock,
  Eye,
  FileText,
  FolderOpen,
  LayoutTemplate,
  Loader2,
  Lock,
  MessageSquare,
  PanelRight,
  Plus,
  Radio,
  Search,
  Share2,
  ShieldCheck,
  UserMinus,
  UserPlus,
  UserRound,
  Users,
  X,
} from 'lucide-react';
import { CanvasOverflowActions } from './CanvasOverflowActions';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { NotificationBellPopover } from '@/components/common/NotificationBellPopover';
import { useRequestEditModalStore } from '@/components/common/RequestEditPermissionModal';
import { UserAccountPopover } from '@/components/common/UserAccountPopover';
import { Avatar, Badge, Button, IconButton } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import {
  fetchCollaboratorPermissionsApi,
  fetchTeamMembersApi,
  grantEditPermissionApi,
  resolveEditRequestApi,
  revokeEditPermissionApi,
  updateCanvasApi,
} from '@/lib/api';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { isPlayableCanvasVideoNode, selectedTimelineInputs } from '@/lib/mediaTools';
import { useAuthStore } from '@/store/useAuthStore';
import { mergeActiveCharacterCards, useCanvasStore } from '@/store/useCanvasStore';
import { useChatStreamStore } from '@/store/useChatStreamStore';
import { useNotificationStore } from '@/store/useNotificationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type {
  CollaboratorGrantItem,
  LumenMediaNode,
  PendingEditRequestItem,
  PinColor,
  TeamMemberItem,
} from '@/types/canvas';

const PIN_META: Record<Exclude<PinColor, null>, { label: string; dot: string }> = {
  emerald: { label: '绿色已确认', dot: 'bg-emerald-500' },
  amber: { label: '黄色待确认', dot: 'bg-amber-500' },
  blue: { label: '蓝色参考', dot: 'bg-blue-500' },
  purple: { label: '紫色精选', dot: 'bg-purple-500' },
  rose: { label: '红色需修改', dot: 'bg-rose-500' },
};

export interface CanvasTopBarProps {
  onFocusNode: (nodeId: string) => void;
  onSpotlightMe: () => void;
}

export const CanvasTopBar = memo(function CanvasTopBar({
  onFocusNode,
  onSpotlightMe,
}: CanvasTopBarProps) {
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const activeSpaceType = useCanvasStore((s) => s.activeSpaceType);
  const activeFolderId = useCanvasStore((s) => s.activeFolderId);
  const activeFolderName = useCanvasStore((s) => s.activeFolderName);
  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const setReceptionOpen = useCanvasStore((s) => s.setReceptionOpen);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const activeCanvasAccessRole = useCanvasStore((s) => s.activeCanvasAccessRole);
  const activeCanvasOwnerName = useCanvasStore((s) => s.activeCanvasOwnerName);
  const activeCanvasPendingRequestId = useCanvasStore((s) => s.activeCanvasPendingRequestId);
  const activeCanvasTitle = useCanvasStore(
    (s) => s.canvases.find((c) => c.id === s.activeCanvasId)?.title || '当前画布',
  );

  const folderCharacterCards = useCanvasStore((s) => s.folderCharacterCards);
  const canvasCharacterCards = useCanvasStore((s) => s.canvasCharacterCards);
  const characterCardCount = useMemo(
    () => mergeActiveCharacterCards(folderCharacterCards, canvasCharacterCards).length,
    [folderCharacterCards, canvasCharacterCards],
  );

  // Subscribe to graphMetaVersion (O(1), unchanged on 60-120Hz pure node drag!)
  const graphMetaVersion = useCanvasStore((s) => s.graphMetaVersion);

  const { playableVideoCount, hasTimelineNode, hasImage, pinGroups } = useMemo(() => {
    void graphMetaVersion;
    let videoCount = 0;
    let hasImage = false;
    let timelineFound = false;
    const map = new Map<Exclude<PinColor, null>, LumenMediaNode[]>();
    for (const n of useCanvasStore.getState().nodes) {
      if (n.type !== 'mediaNode' || n.hidden) continue;
      if (n.data.modality === 'image' && n.data.output?.url) hasImage = true;
      if (isPlayableCanvasVideoNode(n)) {
        videoCount += 1;
      }
      if (
        n.data.modality === 'video' &&
        ((n.data.timelineSpec && typeof n.data.timelineSpec === 'object') ||
          (n.data.params?.timeline_spec && typeof n.data.params.timeline_spec === 'object'))
      ) {
        timelineFound = true;
      }
      const colors =
        n.data.pinColors && n.data.pinColors.length > 0
          ? n.data.pinColors
          : n.data.pinColor
            ? [n.data.pinColor]
            : [];
      for (const c of colors) {
        if (!Object.prototype.hasOwnProperty.call(PIN_META, c)) continue;
        const list = map.get(c) ?? [];
        list.push(n);
        map.set(c, list);
      }
    }
    return { hasImage, playableVideoCount: videoCount, hasTimelineNode: timelineFound, pinGroups: map };
  }, [graphMetaVersion]);

  const hasBlockingOverlay = useRuntimeStore((s) =>
    Boolean(
      s.searchModalOpen ||
        s.shortcutsModalOpen ||
        s.shareModalOpen ||
        s.settingsModalOpen ||
        s.characterModalOpen ||
        s.storyboardOpen ||
        s.saveTemplateModalNodeIds ||
        s.commentsModalOpen ||
        s.fullscreenNodeId ||
        s.imageStudioNodeId ||
        s.videoStudioNodeId ||
        s.audioStudioNodeId,
    ),
  );

  const sidebarCollapsed = useRuntimeStore((s) => s.sidebarCollapsed);
  const setSearchModalOpen = useRuntimeStore((s) => s.setSearchModalOpen);
  const setShareModalOpen = useRuntimeStore((s) => s.setShareModalOpen);
  const openCharacterModal = useRuntimeStore((s) => s.openCharacterModal);
  const openCommentsModal = useRuntimeStore((s) => s.openCommentsModal);
  const openStoryboardPlayer = useRuntimeStore((s) => s.openStoryboardPlayer);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const showToast = useRuntimeStore((s) => s.showToast);

  // Primitive booleans indicating whether an Agent run is currently active
  const hasActiveRuntimeRun = useRuntimeStore((s) => {
    const st = s.activeRunStatus;
    if (
      st &&
      st !== 'completed' &&
      st !== 'failed' &&
      st !== 'cancelled' &&
      st !== 'stopped'
    ) {
      return true;
    }
    for (const r of Object.values(s.activeRunsByThread)) {
      if (
        r?.status &&
        r.status !== 'completed' &&
        r.status !== 'failed' &&
        r.status !== 'cancelled' &&
        r.status !== 'stopped'
      ) {
        return true;
      }
    }
    return (
      s.taskBoard.some((tk) => tk.status === 'running') ||
      s.pendingConfirmations.some((c) => c.status === 'pending' || c.status === 'executing')
    );
  });
  const hasStreamingThread = useChatStreamStore((s) => {
    for (const key in s.streamingByThread) {
      if (Object.prototype.hasOwnProperty.call(s.streamingByThread, key)) return true;
    }
    return false;
  });
  const hasActiveAgentRun = hasActiveRuntimeRun || hasStreamingThread;

  const unresolvedCommentCount = useCanvasStore((s) => {
    const list = s.canvasSettings.comments;
    if (!list || list.length === 0) return 0;
    let cnt = 0;
    for (const c of list) {
      if (!c.resolved) cnt += 1;
    }
    return cnt;
  });

  const collaborators = useRuntimeStore((s) => s.collaborators);
  const followingUserId = useRuntimeStore((s) => s.followingUserId);
  const setFollowingUserId = useRuntimeStore((s) => s.setFollowingUserId);

  const currentUser = useAuthStore((s) => s.user);
  const isAuthenticated = useAuthStore((s) => Boolean(s.token && s.user));
  const activeTeamId = useTeamStore((s) => s.activeTeamId);
  const openRequestEditModal = useRequestEditModalStore((s) => s.openRequestEditModal);
  const { t } = useI18n();
  const copy = useCopy();

  const [openPinGroup, setOpenPinGroup] = useState<Exclude<PinColor, null> | null>(null);
  const [pinMenuPos, setPinMenuPos] = useState<{ top: number; left: number }>({
    top: 44,
    left: 16,
  });
  const [collabOpen, setCollabOpen] = useState(false);
  const [collabMenuPos, setCollabMenuPos] = useState<{ top: number; left: number }>({
    top: 44,
    left: 16,
  });
  const [permLoading, setPermLoading] = useState(false);
  const [permOwner, setPermOwner] = useState<{
    user_id: string;
    username: string;
    nickname: string;
    avatar_url?: string | null;
  } | null>(null);
  const [grants, setGrants] = useState<CollaboratorGrantItem[]>([]);
  const [pendingRequests, setPendingRequests] = useState<PendingEditRequestItem[]>([]);
  const [teamMembers, setTeamMembers] = useState<TeamMemberItem[]>([]);
  const [grantPickerOpen, setGrantPickerOpen] = useState(false);
  const [busyActionKey, setBusyActionKey] = useState<string | null>(null);
  const [renamingCanvasTitle, setRenamingCanvasTitle] = useState(false);
  const [canvasTitleDraft, setCanvasTitleDraft] = useState(activeCanvasTitle);
  const cancellingCanvasRenameRef = useRef(false);
  const canvasTitleDraftRef = useRef(activeCanvasTitle);
  canvasTitleDraftRef.current = canvasTitleDraft;

  const pinWrapRef = useRef<HTMLDivElement | null>(null);
  const pinBtnRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const pinPopoverRef = useRef<HTMLDivElement | null>(null);
  const collabWrapRef = useRef<HTMLDivElement | null>(null);
  const collabBtnRef = useRef<HTMLButtonElement | null>(null);
  const collabPopoverRef = useRef<HTMLDivElement | null>(null);

  const loadPermissionsData = useCallback(async () => {
    if (!activeCanvasId || !isAuthenticated) return;
    const reqCanvasId = activeCanvasId;
    setPermLoading(true);
    try {
      const permPromise = fetchCollaboratorPermissionsApi('canvas', reqCanvasId);
      const membersPromise =
        activeCanvasAccessRole === 'owner' && activeSpaceType === 'team' && activeTeamId
          ? fetchTeamMembersApi(activeTeamId).catch(() => [] as TeamMemberItem[])
          : Promise.resolve([] as TeamMemberItem[]);
      const [permRes, memberList] = await Promise.all([permPromise, membersPromise]);
      if (useCanvasStore.getState().activeCanvasId !== reqCanvasId) return;
      setPermOwner(permRes.owner ?? null);
      setGrants(permRes.grants ?? []);
      setPendingRequests(permRes.pending_requests ?? []);
      setTeamMembers(memberList);
    } catch {
      // keep existing state silently if endpoint unavailable
    } finally {
      if (useCanvasStore.getState().activeCanvasId === reqCanvasId) {
        setPermLoading(false);
      }
    }
  }, [activeCanvasAccessRole, activeCanvasId, activeSpaceType, activeTeamId, isAuthenticated]);

  useEffect(() => {
    setPermOwner(null);
    setGrants([]);
    setPendingRequests([]);
    setTeamMembers([]);
    setGrantPickerOpen(false);
    setOpenPinGroup(null);
    setCollabOpen(false);
    cancellingCanvasRenameRef.current = false;
    setRenamingCanvasTitle(false);
  }, [activeCanvasId]);

  useEffect(() => {
    if (!renamingCanvasTitle) {
      setCanvasTitleDraft(activeCanvasTitle);
    }
  }, [activeCanvasTitle, renamingCanvasTitle]);

  useEffect(() => {
    if (renamingCanvasTitle && !canEditActiveCanvas) {
      cancellingCanvasRenameRef.current = true;
      setCanvasTitleDraft(activeCanvasTitle);
      setRenamingCanvasTitle(false);
    }
  }, [activeCanvasTitle, canEditActiveCanvas, renamingCanvasTitle]);

  const handleCancelCanvasTitleRename = useCallback(() => {
    cancellingCanvasRenameRef.current = true;
    setCanvasTitleDraft(activeCanvasTitle);
    setRenamingCanvasTitle(false);
    return true;
  }, [activeCanvasTitle]);

  useEscapeLayer(renamingCanvasTitle, handleCancelCanvasTitleRename, LAYERS.CONTEXT_PORTAL);

  const handleCommitCanvasTitleRename = useCallback(async () => {
    const cid = activeCanvasId;
    const prevTitle = activeCanvasTitle;
    const clean = canvasTitleDraftRef.current.trim();
    setRenamingCanvasTitle(false);
    if (!cid || !canEditActiveCanvas || !clean || clean === prevTitle) {
      setCanvasTitleDraft(prevTitle);
      return;
    }
    setCanvasTitleDraft(clean);
    useCanvasStore.getState().applyServerCanvasRename({ canvasId: cid, title: clean });
    try {
      await updateCanvasApi(cid, { title: clean });
    } catch (err) {
      if (useCanvasStore.getState().activeCanvasId === cid) {
        useCanvasStore.getState().applyServerCanvasRename({ canvasId: cid, title: prevTitle });
        setCanvasTitleDraft(prevTitle);
      }
      showToast(err instanceof Error ? err.message : '重命名画布失败', 'warning');
    }
  }, [activeCanvasId, activeCanvasTitle, canEditActiveCanvas, showToast]);

  const breadcrumbProjectName =
    activeFolderName?.trim() || (activeSpaceType === 'team' ? '团队项目' : '个人空间');

  const shouldSyncOwnerTeamPerms =
    activeCanvasAccessRole === 'owner' && activeSpaceType === 'team';

  useEffect(() => {
    if (!collabOpen) {
      setGrantPickerOpen(false);
    }
    if (!activeCanvasId || !isAuthenticated) return;
    if (!collabOpen && !shouldSyncOwnerTeamPerms) return;

    void loadPermissionsData();
    const onPermUpdated = () => {
      void loadPermissionsData();
    };
    window.addEventListener('lumen:permissions-updated', onPermUpdated);
    return () => {
      window.removeEventListener('lumen:permissions-updated', onPermUpdated);
    };
  }, [
    activeCanvasId,
    collabOpen,
    isAuthenticated,
    loadPermissionsData,
    shouldSyncOwnerTeamPerms,
  ]);

  const updatePopoverPositions = useCallback(() => {
    if (typeof window === 'undefined') return;
    if (openPinGroup) {
      const btn = pinBtnRefs.current[openPinGroup];
      if (btn) {
        const rect = btn.getBoundingClientRect();
        const popW = Math.min(224, window.innerWidth - 24);
        const left = Math.max(12, Math.min(Math.round(rect.left), window.innerWidth - popW - 12));
        const top = Math.max(12, Math.min(Math.round(rect.bottom + 6), window.innerHeight - 240));
        setPinMenuPos({ top, left });
      }
    }
    if (collabOpen) {
      const btn = collabBtnRef.current;
      if (btn) {
        const rect = btn.getBoundingClientRect();
        const popW = Math.min(320, window.innerWidth - 24);
        const left = Math.max(
          12,
          Math.min(Math.round(rect.right - popW), window.innerWidth - popW - 12),
        );
        const top = Math.max(12, Math.min(Math.round(rect.bottom + 8), window.innerHeight - 120));
        setCollabMenuPos({ top, left });
      }
    }
  }, [collabOpen, openPinGroup]);

  useLayoutEffect(() => {
    if (!openPinGroup && !collabOpen) return;
    updatePopoverPositions();
    const t1 = window.setTimeout(updatePopoverPositions, 190);
    window.addEventListener('resize', updatePopoverPositions);
    return () => {
      window.clearTimeout(t1);
      window.removeEventListener('resize', updatePopoverPositions);
    };
  }, [openPinGroup, collabOpen, receptionOpen, sidebarCollapsed, updatePopoverPositions]);

  useEscapeLayer(
    Boolean(openPinGroup || collabOpen),
    () => {
      setOpenPinGroup(null);
      setCollabOpen(false);
      return true;
    },
    LAYERS.CONTEXT_PORTAL,
  );

  useEffect(() => {
    if (!openPinGroup && !collabOpen) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (
        openPinGroup &&
        target &&
        !pinWrapRef.current?.contains(target) &&
        !pinPopoverRef.current?.contains(target)
      ) {
        setOpenPinGroup(null);
      }
      if (
        collabOpen &&
        target &&
        !collabWrapRef.current?.contains(target) &&
        !collabPopoverRef.current?.contains(target)
      ) {
        setCollabOpen(false);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [openPinGroup, collabOpen]);

  useEffect(() => {
    if (hasBlockingOverlay) {
      setOpenPinGroup(null);
      setCollabOpen(false);
    }
  }, [hasBlockingOverlay]);

  useEffect(() => {
    if (openPinGroup && (pinGroups.get(openPinGroup)?.length ?? 0) === 0) {
      setOpenPinGroup(null);
    }
  }, [openPinGroup, pinGroups]);

  const cleanOwnerName = (
    activeCanvasOwnerName ||
    permOwner?.nickname ||
    permOwner?.username ||
    '创建者'
  ).replace(/^@/, '');

  const handleOpenRequestModal = () => {
    if (!activeCanvasId) return;
    openRequestEditModal({
      resourceType: 'canvas',
      resourceId: activeCanvasId,
      resourceTitle: activeCanvasTitle,
      folderId: activeFolderId,
      folderName: activeFolderName,
      ownerName: cleanOwnerName,
    });
  };

  const handleResolveRequest = async (
    req: PendingEditRequestItem,
    action: 'approve' | 'reject',
    grantScope?: 'canvas' | 'folder',
  ) => {
    const key = `req:${req.request_id}:${action}:${grantScope ?? ''}`;
    if (busyActionKey) return;
    setBusyActionKey(key);
    try {
      const scope = grantScope ?? (req.resource_type === 'folder' ? 'folder' : 'canvas');
      const result = await resolveEditRequestApi(req.request_id, {
        action,
        ...(action === 'approve' && { grant_scope: scope }),
        ...(grantScope === 'folder' && req.resource_type === 'canvas' && req.folder_id &&
          { expected_folder_id: req.folder_id }),
      });
      const toast = permissionResultToast(result, action, scope);
      showToast(toast.message, toast.tone);
      void useNotificationStore.getState().refreshNotifications();
      await loadPermissionsData();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '处理申请失败', 'warning');
      void useNotificationStore.getState().refreshNotifications();
      await loadPermissionsData();
    } finally {
      setBusyActionKey(null);
    }
  };

  const handleRevokeGrant = async (grant: CollaboratorGrantItem) => {
    const key = `revoke:${grant.grant_id}`;
    if (busyActionKey) return;
    setBusyActionKey(key);
    try {
      await revokeEditPermissionApi(grant.grant_id);
      showToast(`已将 @${grant.nickname || grant.username} 收回为只读`, 'info');
      void useNotificationStore.getState().refreshNotifications();
      await loadPermissionsData();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '收回权限失败', 'warning');
      void useNotificationStore.getState().refreshNotifications();
      await loadPermissionsData();
    } finally {
      setBusyActionKey(null);
    }
  };

  const handleGrantMember = async (member: TeamMemberItem) => {
    if (!activeCanvasId || busyActionKey) return;
    const key = `grant:${member.user_id}`;
    setBusyActionKey(key);
    try {
      await grantEditPermissionApi({
        resource_type: 'canvas',
        resource_id: activeCanvasId,
        user_id: member.user_id,
      });
      showToast(`已授权 @${member.nickname || member.username} 编辑当前画布`, 'success');
      setGrantPickerOpen(false);
      await loadPermissionsData();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '授权失败', 'warning');
    } finally {
      setBusyActionKey(null);
    }
  };

  const handleToggleAgentPanel = () => {
    setReceptionOpen(!receptionOpen);
  };

  const grantableMembers = useMemo(() => {
    const grantedIds = new Set(grants.map((g) => g.user_id));
    if (permOwner?.user_id) grantedIds.add(permOwner.user_id);
    if (currentUser?.id) grantedIds.add(currentUser.id);
    return teamMembers.filter((m) => m.role !== 'owner' && !grantedIds.has(m.user_id));
  }, [currentUser?.id, grants, permOwner?.user_id, teamMembers]);

  const showCollabButton =
    activeSpaceType === 'team' ||
    collaborators.length > 1 ||
    !canEditActiveCanvas ||
    activeCanvasAccessRole === 'owner';

  const stackAvatars = useMemo(() => {
    if (collaborators.length > 0) {
      return collaborators.slice(0, 3).map((c) => ({
        id: c.user_id,
        name: c.nickname || c.username || 'U',
        avatarUrl:
          c.user_id === currentUser?.id
            ? (currentUser?.avatar_url ?? c.avatar_url)
            : c.avatar_url,
      }));
    }
    if (currentUser) {
      return [
        {
          id: currentUser.id,
          name: currentUser.nickname || currentUser.username || 'U',
          avatarUrl: currentUser.avatar_url,
        },
      ];
    }
    return [];
  }, [collaborators, currentUser]);

  const secondaryBtnCls =
    'inline-flex h-7 items-center gap-1.5 rounded-full px-2 @[1160px]/stage:px-2.5 text-[12px] font-medium text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer';

  const activePinList = openPinGroup ? (pinGroups.get(openPinGroup) ?? []) : [];

  return (
    <div
      style={{ zIndex: LAYERS.CANVAS_CHROME }}
      className={`pointer-events-none absolute inset-x-0 top-2.5 flex items-start justify-between gap-2 pr-3 transition-[padding] duration-[180ms] ease-[var(--ease-out-smooth)] ${
        sidebarCollapsed ? 'pl-[226px] @max-[520px]/stage:pl-[156px] @max-[340px]/stage:pl-[112px]' : 'pl-3'
      }`}
    >
      {/* Left Cluster: Project / Canvas Breadcrumb + Read-Only Status Badge + Pin Color Filter Chips */}
      <div className="pointer-events-auto flex min-w-0 flex-wrap items-center gap-2">
        <div className="flex h-8.5 min-w-0 max-w-full items-center gap-1.5 rounded-full border border-line-strong/70 bg-elevated/88 px-3 text-[12px] text-fg shadow-lm-md backdrop-blur-xl select-none">
          {!sidebarCollapsed && (
            <div className="hidden min-w-0 items-center gap-1.5 @[760px]/stage:flex">
              <FolderOpen className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
              <span
                title={breadcrumbProjectName}
                className="max-w-[132px] truncate font-medium text-fg-muted"
              >
                {breadcrumbProjectName}
              </span>
              <span className="shrink-0 text-fg-faint">/</span>
            </div>
          )}
          {renamingCanvasTitle && canEditActiveCanvas ? (
            <input
              type="text"
              autoFocus
              onFocus={(e) => e.currentTarget.select()}
              value={canvasTitleDraft}
              onChange={(e) => {
                const v = e.target.value;
                canvasTitleDraftRef.current = v;
                setCanvasTitleDraft(v);
              }}
              onBlur={() => {
                if (cancellingCanvasRenameRef.current) {
                  cancellingCanvasRenameRef.current = false;
                  return;
                }
                void handleCommitCanvasTitleRename();
              }}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                if (e.key === 'Enter') {
                  e.preventDefault();
                  e.stopPropagation();
                  void handleCommitCanvasTitleRename();
                } else if (e.key === 'Escape') {
                  e.preventDefault();
                  e.stopPropagation();
                  handleCancelCanvasTitleRename();
                }
              }}
              onClick={(e) => e.stopPropagation()}
              className="h-6 min-w-0 w-36 max-w-full rounded-[6px] border border-accent bg-panel px-1.5 text-[12px] font-semibold text-fg outline-none"
            />
          ) : (
            <button
              type="button"
              disabled={!canEditActiveCanvas}
              onClick={() => {
                if (!canEditActiveCanvas) return;
                cancellingCanvasRenameRef.current = false;
                canvasTitleDraftRef.current = activeCanvasTitle;
                setCanvasTitleDraft(activeCanvasTitle);
                setRenamingCanvasTitle(true);
              }}
              onDoubleClick={() => {
                if (!canEditActiveCanvas) return;
                cancellingCanvasRenameRef.current = false;
                canvasTitleDraftRef.current = activeCanvasTitle;
                setCanvasTitleDraft(activeCanvasTitle);
                setRenamingCanvasTitle(true);
              }}
              title={
                canEditActiveCanvas
                  ? `${activeCanvasTitle}（点击重命名画布）`
                  : activeCanvasTitle
              }
              className={`min-w-0 max-w-[172px] truncate rounded-[6px] px-1 py-0.5 font-semibold text-fg transition-colors ${
                canEditActiveCanvas
                  ? 'hover:bg-control cursor-pointer'
                  : 'cursor-default'
              }`}
            >
              {activeCanvasTitle}
            </button>
          )}
        </div>
        {!canEditActiveCanvas && (
          <div className="flex h-8.5 min-w-0 max-w-full items-center gap-2 rounded-full border border-warn/35 bg-elevated/95 px-3 text-[12px] text-fg shadow-lm-md backdrop-blur-xl @max-[900px]/stage:absolute @max-[900px]/stage:left-3 @max-[900px]/stage:top-10 @max-[900px]/stage:max-w-[calc(100%-24px)]">
            <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-fg-muted">
              {activeCanvasPendingRequestId
                ? <Clock className="h-3.5 w-3.5 shrink-0 text-warn" />
                : <Lock className="h-3.5 w-3.5 shrink-0 text-fg-faint" />}
              <span className="max-w-[200px] truncate" title={`@${cleanOwnerName}`}>
                {activeCanvasPendingRequestId
                  ? copy('编辑权限审批中','編輯權限審核中','Edit request pending')
                  : copy('只读浏览','唯讀瀏覽','Read only')}（@{cleanOwnerName}）
              </span>
            </span>
            <button type="button" className="shrink-0 text-accent" onClick={() => openCommentsModal(true, null)}>
              {copy('查看与批注','查看與註解','Review')}
            </button>
            {!activeCanvasPendingRequestId && (
              <Button variant="primary" size="sm" onClick={handleOpenRequestModal}
                className="!h-6 shrink-0 !px-2.5 !text-[11px]">
                {copy('申请编辑权限','申請編輯權限','Request edit access')}
              </Button>
            )}
          </div>
        )}

        {pinGroups.size > 0 && (
          <div
            ref={pinWrapRef}
            data-topbar-popover="true"
            className="relative flex min-h-8.5 max-w-full flex-wrap items-center gap-0.5 rounded-2xl border border-line-strong/70 bg-elevated/88 px-2 shadow-lm-md backdrop-blur-xl"
          >
            {Array.from(pinGroups.entries()).map(([color, list]) => {
              const isOpen = openPinGroup === color;
              return (
                <div key={color} className="relative">
                  <button
                    ref={(el) => {
                      pinBtnRefs.current[color] = el;
                    }}
                    type="button"
                    title={`${PIN_META[color]?.label ?? '标记'} (${list.length} 个节点)`}
                    onClick={() => {
                      setCollabOpen(false);
                      setOpenPinGroup((cur) => (cur === color ? null : color));
                    }}
                    className={`inline-flex h-6 items-center gap-1.5 rounded-full px-2 text-[11px] font-medium tabular-nums transition-colors cursor-pointer ${
                      isOpen
                        ? 'bg-control text-fg'
                        : 'text-fg-muted hover:bg-control hover:text-fg'
                    }`}
                  >
                    <span className={`h-2 w-2 rounded-full ${PIN_META[color]?.dot ?? 'bg-fg-faint'}`} />
                    <span>{list.length}</span>
                  </button>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Right Cluster: Unified Floating Capsule Chrome Bar */}
      <div className="pointer-events-auto relative flex shrink-0 items-center gap-1 rounded-full border border-line-strong/70 bg-elevated/88 px-2 py-1 shadow-lm-md backdrop-blur-xl select-none">
        <CanvasOverflowActions side="top">
        {showCollabButton && (
          <>
            <div ref={collabWrapRef} data-topbar-popover="true" className="relative flex items-center">
              <button
                ref={collabBtnRef}
                type="button"
                onClick={() => {
                  setOpenPinGroup(null);
                  setCollabOpen((v) => !v);
                }}
                title="在线协作者与编辑权限管理"
                aria-expanded={collabOpen}
                className={`inline-flex h-7 items-center gap-1.5 rounded-full px-2 text-[12px] font-medium transition-colors cursor-pointer ${
                  collabOpen
                    ? 'bg-control text-fg'
                    : 'text-fg-muted hover:bg-control hover:text-fg'
                }`}
              >
                {stackAvatars.length > 0 ? (
                  <span className="flex items-center">
                    {stackAvatars.map((av, idx) => (
                      <Avatar
                        key={av.id}
                        src={av.avatarUrl}
                        name={av.name}
                        seed={av.id || av.name}
                        size={22}
                        style={{ marginLeft: idx === 0 ? 0 : -6 }}
                        className="text-[11px] ring-2 ring-elevated"
                      />
                    ))}
                    {collaborators.length > 3 && (
                      <span className="-ml-1.5 inline-flex h-[22px] min-w-[22px] items-center justify-center rounded-full bg-control px-1 text-[10px] font-semibold text-fg-muted ring-2 ring-elevated tabular-nums">
                        +{collaborators.length - 3}
                      </span>
                    )}
                  </span>
                ) : (
                  <Users className="h-3.5 w-3.5 text-fg-faint" />
                )}

                {activeCanvasAccessRole === 'owner' && pendingRequests.length > 0 && (
                  <span className="inline-flex h-4 min-w-4 items-center justify-center rounded-[5px] bg-danger px-1 text-[10px] leading-none font-semibold text-white tabular-nums">
                    {pendingRequests.length}
                  </span>
                )}
              </button>
            </div>
            <span className="mx-0.5 h-4 w-px bg-line" />
          </>
        )}

        {/* Timeline Studio */}
        {(playableVideoCount > 0 || hasImage || hasTimelineNode) && (
          <button
            type="button"
            onClick={() => openStoryboardPlayer(selectedTimelineInputs(useCanvasStore.getState().nodes))}
            aria-label={copy('分镜剪辑台','分鏡剪輯台','Timeline') + (playableVideoCount ? ' · ' + playableVideoCount : '')}
            title="分镜剪辑台 · 多轨精剪、配音配乐音效与导出成片 MP4"
            className={secondaryBtnCls}
          >
            <Clapperboard className="h-4 w-4 shrink-0" />
            <span className="@[1160px]/stage:inline hidden">分镜剪辑台</span>
            {playableVideoCount > 0 && (
              <span className="inline-flex h-4 min-w-4 items-center justify-center rounded-[5px] bg-control px-1 text-[11px] leading-none font-medium text-fg tabular-nums">
                {playableVideoCount}
              </span>
            )}
          </button>
        )}

        {/* Templates */}
        <button
          type="button"
          data-library-trigger="true"
          onClick={() => {
            const rt = useRuntimeStore.getState();
            if (rt.assetDrawerOpen && rt.libraryTab === 'templates') {
              rt.setAssetDrawerOpen(false);
            } else {
              rt.openLibraryDrawer(true, 'templates');
            }
          }}
          title="工作流模板库（我的 / 团队共享模板）"
          className={secondaryBtnCls}
        >
          <LayoutTemplate className="h-4 w-4 shrink-0" />
          <span className="@[1160px]/stage:inline hidden">模板</span>
        </button>

        {/* Character Cards */}
        <button
          type="button"
          onClick={() => openCharacterModal(true)}
          aria-label={copy('角色卡','角色卡','Characters') + (characterCardCount ? ' · ' + characterCardCount : '')}
            title="项目 / 画布角色资产卡 (@角色名 一致性锚定)"
          className={secondaryBtnCls}
        >
          <UserRound className="h-4 w-4 shrink-0" />
          <span className="@[1160px]/stage:inline hidden">{copy('角色卡','角色卡','Characters')}</span>
          {characterCardCount > 0 && (
            <span className="inline-flex h-4 min-w-4 items-center justify-center rounded-[5px] bg-accent-soft px-1 text-[11px] leading-none font-semibold text-accent tabular-nums">
              {characterCardCount}
            </span>
          )}
        </button>

        {/* Comments */}
        {isAuthenticated && (
          <button
            type="button"
            onClick={() => openCommentsModal(true, null)}
            aria-label={copy('审片批注','審片註解','Review comments') + (unresolvedCommentCount ? ' · ' + unresolvedCommentCount + copy(' 条待处理',' 則待處理',' open') : '')}
            title="画布审片批注抽屉"
            className={secondaryBtnCls}
          >
            <MessageSquare className="h-4 w-4 shrink-0" />
            <span className="@[1160px]/stage:inline hidden">批注</span>
            {unresolvedCommentCount > 0 && (
              <span className="inline-flex h-4 min-w-4 items-center justify-center rounded-[5px] bg-warn/16 px-1 text-[11px] leading-none font-semibold text-warn tabular-nums">
                {unresolvedCommentCount}
              </span>
            )}
          </button>
        )}

        {/* Search */}
        <button
          type="button"
          onClick={() => setSearchModalOpen(true)}
          title={shortcut(copy('搜索节点 (Ctrl+K)','搜尋節點 (Ctrl+K)','Search nodes (Ctrl+K)'))}
          className={secondaryBtnCls}
        >
          <Search className="h-4 w-4 shrink-0" />
          <span className="@[1160px]/stage:inline hidden">搜索</span>
        </button>

        <span className="mx-0.5 h-4 w-px bg-line" />

        {/* Share */}
        <Button
          variant="ghost"
          size="sm"
          icon={<Share2 className="h-3.5 w-3.5" />}
          onClick={() => setShareModalOpen(true)}
          title={copy('分享与协作','分享與協作','Share and collaborate')}
          className="!px-2 text-fg"
        >
          <span className="@[1160px]/stage:inline hidden">{copy('分享','分享','Share')}</span>
        </Button>

        {/* Notification Bell & User Account Avatar */}
        {isAuthenticated && <NotificationBellPopover variant="canvas" />}
        {isAuthenticated && (
          <div className="pl-0.5">
            <UserAccountPopover variant="avatar" />
          </div>
        )}
        </CanvasOverflowActions>
        {/* Right Agent Panel Toggle */}
        <IconButton
          size="sm"
          active={receptionOpen}
          onClick={handleToggleAgentPanel}
          data-agent-panel-toggle
          title={t.canvas.agentPanelToggle}
          aria-label={t.canvas.agentPanelToggle}
          aria-pressed={receptionOpen}
          className="relative"
        >
          <PanelRight className="h-4 w-4" />
          {hasActiveAgentRun && (
            <span className="pointer-events-none absolute top-1 right-1 h-1.5 w-1.5 rounded-full bg-accent ring-1 ring-elevated" />
          )}
        </IconButton>
      </div>

      {/* Portaled Pin Group Dropdown */}
      {openPinGroup &&
        activePinList.length > 0 &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={pinPopoverRef}
            data-topbar-popover="true"
            style={{
              top: pinMenuPos.top,
              left: pinMenuPos.left,
              zIndex: LAYERS.CONTEXT_PORTAL,
            }}
            className="lumen-anim-popover-tl fixed w-56 max-w-[calc(100vw-24px)] rounded-[12px] border border-line-strong bg-elevated p-1.5 text-[12px] text-fg shadow-lm-lg select-none"
          >
            <div className="px-2.5 py-1.5 text-[11px] font-semibold text-fg-faint">
              {PIN_META[openPinGroup]?.label ?? '标记'} ({activePinList.length})
            </div>
            <div className="max-h-48 space-y-0.5 overflow-y-auto">
              {activePinList.map((nd) => (
                <button
                  key={nd.id}
                  type="button"
                  onClick={() => {
                    setOpenPinGroup(null);
                    onFocusNode(nd.id);
                    pulseHighlightNode(nd.id);
                  }}
                  className="flex h-8 w-full items-center gap-2 rounded-[8px] px-2 text-left text-[12px] text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                >
                  {nd.data.output?.thumbnail_url || nd.data.output?.url ? (
                    <MediaThumbPreview
                      url={(nd.data.output.thumbnail_url || nd.data.output.url)!}
                      alt={nd.data.title}
                      className="h-5 w-5 rounded-[5px] object-cover"
                    />
                  ) : (
                    <FileText className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                  )}
                  <span className="truncate font-medium text-fg">{nd.data.title}</span>
                </button>
              ))}
            </div>
          </div>,
          document.body,
        )}

      {/* Portaled Collaborators & Permissions Popover */}
      {collabOpen &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={collabPopoverRef}
            data-topbar-popover="true"
            style={{
              top: collabMenuPos.top,
              left: collabMenuPos.left,
              zIndex: LAYERS.CONTEXT_PORTAL,
            }}
            className="lumen-anim-popover-tr fixed max-h-[76vh] w-80 max-w-[calc(100vw-24px)] overflow-y-auto rounded-[12px] border border-line-strong bg-elevated p-3 text-[12px] text-fg shadow-lm-lg select-none"
          >
            {/* Online Collaborators Section */}
            <div className="mb-2 flex items-center justify-between">
              <span className="text-[13px] font-semibold text-fg tabular-nums">
                当前在线成员 ({Math.max(1, collaborators.length)})
              </span>
              <Button
                variant="secondary"
                size="sm"
                icon={<Radio className="h-3 w-3" />}
                onClick={() => {
                  onSpotlightMe();
                  setCollabOpen(false);
                }}
                className="!h-6 !px-2 !text-[11px]"
              >
                聚焦我
              </Button>
            </div>

            <div className="space-y-1">
              {collaborators.length === 0 && currentUser ? (
                <div className="flex items-center justify-between rounded-[8px] px-2 py-1.5">
                  <div className="flex min-w-0 items-center gap-2">
                    <Avatar
                      src={currentUser.avatar_url}
                      name={currentUser.nickname || currentUser.username || 'U'}
                      seed={currentUser.id}
                      size={22}
                    />
                    <span className="truncate font-medium text-fg">
                      {currentUser.nickname || currentUser.username} (你)
                    </span>
                  </div>
                </div>
              ) : (
                collaborators.map((c) => {
                  const isMe = c.user_id === currentUser?.id;
                  const isFollowing = followingUserId === c.user_id;
                  return (
                    <div
                      key={c.user_id}
                      className="flex items-center justify-between rounded-[8px] px-2 py-1.5 transition-colors hover:bg-hover"
                    >
                      <div className="flex min-w-0 items-center gap-2">
                        <Avatar
                          src={isMe ? (currentUser?.avatar_url ?? c.avatar_url) : c.avatar_url}
                          name={c.nickname || c.username || 'U'}
                          seed={c.user_id}
                          size={22}
                        />
                        <span className="truncate font-medium text-fg">
                          {c.nickname || c.username}
                          {isMe ? ' (你)' : ''}
                        </span>
                      </div>
                      {!isMe && (
                        <button
                          type="button"
                          onClick={() => setFollowingUserId(isFollowing ? null : c.user_id)}
                          className={`inline-flex h-6 items-center gap-1 rounded-[6px] px-2 text-[11px] font-medium transition-colors cursor-pointer ${
                            isFollowing
                              ? 'bg-danger/14 text-danger'
                              : 'bg-control text-fg-muted hover:text-fg'
                          }`}
                        >
                          <Eye className="h-3 w-3" />
                          <span>{isFollowing ? '停止' : '跟随'}</span>
                        </button>
                      )}
                    </div>
                  );
                })
              )}
            </div>

            {/* Permissions & Editors Section */}
            <div className="my-2.5 h-px bg-line" />

            <div className="mb-2 flex items-center justify-between">
              <span className="inline-flex items-center gap-1.5 text-[13px] font-semibold text-fg">
                <ShieldCheck className="h-3.5 w-3.5 text-fg-muted" />
                <span>画布编辑权限</span>
              </span>
              {permLoading && <Loader2 className="h-3.5 w-3.5 animate-spin text-fg-faint" />}
            </div>

            {/* Owner Row */}
            <div className="mb-2 flex items-center justify-between rounded-[8px] border border-line bg-panel px-2.5 py-1.5">
              <div className="flex min-w-0 items-center gap-2">
                <Avatar
                  src={
                    permOwner?.user_id && permOwner.user_id === currentUser?.id
                      ? (currentUser?.avatar_url ?? permOwner?.avatar_url)
                      : permOwner?.avatar_url
                  }
                  name={permOwner?.nickname || permOwner?.username || cleanOwnerName || 'O'}
                  seed={permOwner?.user_id || cleanOwnerName}
                  size={22}
                />
                <span className="truncate font-medium text-fg">
                  {permOwner?.nickname || permOwner?.username || cleanOwnerName}
                </span>
              </div>
              <Badge tone="accent">创建者</Badge>
            </div>

            {/* Pending Edit Requests (Owner Only) */}
            {activeCanvasAccessRole === 'owner' && pendingRequests.length > 0 && (
              <div className="mb-2.5 space-y-1.5 rounded-[10px] border border-warn/30 bg-warn/8 p-2">
                <div className="flex items-center gap-1 text-[11px] font-semibold text-warn tabular-nums">
                  <Clock className="h-3 w-3" />
                  <span>待审批编辑申请 ({pendingRequests.length})</span>
                </div>
                {pendingRequests.map((req) => (
                  <div
                    key={req.request_id}
                    className="rounded-[8px] border border-line bg-panel p-2"
                  >
                    <div className="flex items-center justify-between gap-1.5">
                      <span className="truncate font-semibold text-fg">
                        @{req.nickname || req.username}
                      </span>
                      <span className="shrink-0 text-[11px] text-fg-faint">
                        {req.resource_type === 'folder' ? '申请整个项目' : '申请当前画布'}
                      </span>
                    </div>
                    {req.message && (
                      <p className="mt-1 line-clamp-2 rounded-[6px] bg-control px-2 py-1 text-[11px] text-fg-muted">
                        “{req.message}”
                      </p>
                    )}
                    <div className="mt-2 flex flex-wrap items-center gap-1.5">
                      <Button
                        variant="primary"
                        size="sm"
                        disabled={Boolean(busyActionKey)}
                        icon={<Check className="h-3 w-3" />}
                        onClick={() =>
                          void handleResolveRequest(
                            req,
                            'approve',
                            req.resource_type === 'folder' ? 'folder' : 'canvas',
                          )
                        }
                        className="!h-6 !px-2 !text-[11px]"
                      >
                        同意
                      </Button>
                      {req.resource_type === 'canvas' && activeFolderId &&
                        req.can_grant_folder && req.folder_id === activeFolderId && (
                        <Button
                          variant="secondary"
                          size="sm"
                          disabled={Boolean(busyActionKey)}
                          title={`授权编辑所属项目「${activeFolderName || '当前项目'}」下所有画布`}
                          icon={<FolderOpen className="h-3 w-3" />}
                          onClick={() => void handleResolveRequest(req, 'approve', 'folder')}
                          className="!h-6 !px-2 !text-[11px]"
                        >
                          同意项目
                        </Button>
                      )}
                      <button
                        type="button"
                        disabled={Boolean(busyActionKey)}
                        onClick={() => void handleResolveRequest(req, 'reject')}
                        className="inline-flex h-6 items-center gap-1 rounded-[6px] px-2 text-[11px] text-fg-muted transition-colors hover:bg-danger/12 hover:text-danger disabled:opacity-50 cursor-pointer"
                      >
                        <X className="h-3 w-3" />
                        <span>拒绝</span>
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}

            {/* Granted Editors List */}
            <div className="space-y-1">
              {grants.length === 0 ? (
                <div className="px-2 py-1.5 text-[11px] text-fg-faint">
                  除创建者外，其他成员当前为只读浏览
                </div>
              ) : (
                grants.map((g) => (
                  <div
                    key={g.grant_id}
                    className="flex items-center justify-between gap-2 rounded-[8px] px-2 py-1.5 transition-colors hover:bg-hover"
                  >
                    <div className="flex min-w-0 items-center gap-2">
                      <Avatar
                        src={
                          g.user_id === currentUser?.id
                            ? (currentUser?.avatar_url ?? g.avatar_url)
                            : g.avatar_url
                        }
                        name={g.nickname || g.username || 'E'}
                        seed={g.user_id}
                        size={22}
                      />
                      <div className="min-w-0">
                        <div className="truncate font-medium text-fg">
                          {g.nickname || g.username}
                        </div>
                      </div>
                    </div>

                    {g.inherited_from_folder || g.scope === 'folder' ? (
                      <Badge tone="neutral">继承自项目授权</Badge>
                    ) : activeCanvasAccessRole === 'owner' ? (
                      <button
                        type="button"
                        disabled={Boolean(busyActionKey)}
                        onClick={() => void handleRevokeGrant(g)}
                        className="inline-flex h-6 shrink-0 items-center gap-1 rounded-[6px] border border-line bg-control px-2 text-[11px] font-medium text-fg-muted transition-colors hover:border-danger/35 hover:bg-danger/12 hover:text-danger disabled:opacity-50 cursor-pointer"
                      >
                        <UserMinus className="h-3 w-3" />
                        <span>收回为只读</span>
                      </button>
                    ) : (
                      <Badge tone="ok">可编辑</Badge>
                    )}
                  </div>
                ))
              )}
            </div>

            {/* Quick Grant Team Member Picker (Owner in Team Space) */}
            {activeCanvasAccessRole === 'owner' &&
              activeSpaceType === 'team' &&
              activeTeamId && (
                <div className="mt-2.5 border-t border-line pt-2">
                  <button
                    type="button"
                    onClick={() => setGrantPickerOpen((v) => !v)}
                    className="flex h-8 w-full items-center justify-between rounded-[8px] px-2 text-[12px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    <span className="inline-flex items-center gap-1.5">
                      <UserPlus className="h-3.5 w-3.5 text-fg-faint" />
                      <span>授权团队成员编辑</span>
                    </span>
                    <Plus
                      className={`h-3.5 w-3.5 text-fg-faint transition-transform duration-150 ${
                        grantPickerOpen ? 'rotate-45' : ''
                      }`}
                    />
                  </button>

                  {grantPickerOpen && (
                    <div className="mt-1.5 max-h-36 space-y-1 overflow-y-auto rounded-[8px] border border-line bg-panel p-1.5">
                      {grantableMembers.length === 0 ? (
                        <div className="px-2 py-2 text-center text-[11px] text-fg-faint">
                          暂无其他未授权的团队成员
                        </div>
                      ) : (
                        grantableMembers.map((m) => (
                          <div
                            key={m.user_id}
                            className="flex items-center justify-between gap-2 rounded-[6px] px-2 py-1.5 transition-colors hover:bg-hover"
                          >
                            <div className="min-w-0">
                              <div className="truncate font-medium text-fg">
                                {m.nickname || m.username}
                              </div>
                              <div className="truncate text-[11px] text-fg-faint">
                                @{m.username}
                              </div>
                            </div>
                            <Button
                              variant="primary"
                              size="sm"
                              disabled={Boolean(busyActionKey)}
                              onClick={() => void handleGrantMember(m)}
                              className="!h-6 !rounded-[6px] !px-2 !text-[11px]"
                            >
                              授权编辑
                            </Button>
                          </div>
                        ))
                      )}
                    </div>
                  )}
                </div>
              )}

            {/* Viewer Request CTA inside Popover */}
            {!canEditActiveCanvas && (
              <div className="mt-2.5 border-t border-line pt-2.5">
                {activeCanvasPendingRequestId ? (
                  <div className="flex items-center justify-center gap-1.5 rounded-[8px] bg-warn/12 px-3 py-2 text-[12px] font-medium text-warn">
                    <Clock className="h-3.5 w-3.5" />
                    <span>已提交申请，等待作者审批中…</span>
                  </div>
                ) : (
                  <Button
                    variant="primary"
                    size="md"
                    icon={<Lock className="h-3.5 w-3.5" />}
                    onClick={() => {
                      setCollabOpen(false);
                      handleOpenRequestModal();
                    }}
                    className="w-full"
                  >
                    申请编辑权限
                  </Button>
                )}
              </div>
            )}
          </div>,
          document.body,
        )}
    </div>
  );
});
