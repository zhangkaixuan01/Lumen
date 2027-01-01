import { resultForEntry } from '@/lib/workspaceHistory';
import { useResultPosition } from './useResultPosition';
import { labelFor } from '@/lib/collaborationLabels';
import { navigateSegments } from '@/components/ui/Controls';
import { useCopy } from '@/lib/localeText';
import { WorkspaceResume, rememberLocation } from './WorkspaceResume';
import { agentErrorText } from '@/lib/agentFeedback';
import { useWorkspaceDelete } from './WorkspaceDeleteProgress';
import { useFolderMove } from './useFolderMove';
import { canTransferCanvas } from '@/lib/canvasTransfer';
import { useCallback, useEffect, useRef, useState } from 'react';
import { BATCH_LIMIT, useWorkspacePages } from './useWorkspacePages';
import type { CanvasSort } from '@/api/workspace';
import { createPortal } from 'react-dom';
import {
  ArrowUpRight,
  BarChart3,
  Brain,
  Check,
  CheckSquare,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Folder,
  FolderInput,
  FolderOpen,
  FolderPlus,
  Globe,
  Image as ImageIcon,
  KeyRound,
  LayoutGrid,
  Link2,
  List,
  Loader2,
  Lock,
  MoreHorizontal,
  MoreVertical,
  PanelLeft,
  Pencil,
  Plus,
  Search,
  Trash2,
  User,
  Users,
  X,
} from 'lucide-react';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { useRequestEditModalStore } from '@/components/common/RequestEditPermissionModal';
import { TeamMembersModal } from '@/components/common/TeamMembersModal';
import { TopNavBar } from '@/components/common/TopNavBar';
import {
  Avatar,
  Badge,
  Button,
  Checkbox,
  Dialog,
  EmptyState,
  IconButton,
  Input,
  Skeleton,
  Switch,
} from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import {
  batchCanvasesApi,
  PartialCanvasMoveError,
  createFolderApi,
  deleteCanvasApi,
  deleteFolderApi,
  disableCanvasShareApi,
  enableCanvasShareApi,
  fetchFolderDetailApi,
  fetchFolders,
  renameFolderApi,
  updateCanvasApi,
  uploadAssetFile,
} from '@/lib/api';
import { formatRelativeTime, getCanvasCoverGradient } from '@/lib/formatTime';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { preloadCanvasStudioChunks, scheduleIdleStudioPreload } from '@/lib/preloadStudio';
import { getCanvasStoreState } from '@/store/canvasStoreRegistry';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { CanvasMemoryItem, CanvasSummary, FolderItem } from '@/types/canvas';

type FilterKind = 'all' | 'folders' | 'canvases';

function toCssCoverUrl(url: string): string {
  return `url("${url.trim().replace(/[\r\n\0]/g, '').replace(/\\/g, '\\\\').replace(/"/g, '\\"')}")`;
}

function isAbortError(err: unknown): boolean {
  if (!err) return false;
  if (err instanceof Error && err.name === 'AbortError') return true;
  return Boolean((err as { aborted?: boolean }).aborted);
}
type ViewMode = 'grid' | 'list';


interface RenameModalState {
  kind: 'folder' | 'canvas';
  id: string;
  initialName: string;
}

type OpenMenuTarget =
  | { kind: 'folder'; folder: FolderItem }
  | { kind: 'canvas'; canvas: CanvasSummary };

interface OpenMenuState {
  key: string;
  left?: number;
  right?: number;
  top?: number;
  bottom?: number;
  openUpward?: boolean;
  alignLeft?: boolean;
  target: OpenMenuTarget;
}

interface DragOverTarget {
  kind: 'folder' | 'canvas' | 'rail_folder' | 'rail_root';
  id: string;
}

// Use the same visible order for the grid and list. These labels never become stored titles.
function itemNames(titles: string[], kind: string, copy: ReturnType<typeof useCopy>) {
  const counts = new Map<string, number>();
  for (const title of titles) counts.set(title, (counts.get(title) ?? 0) + 1);
  const seen = new Map<string, number>();
  return titles.map(title => {
    const index = (seen.get(title) ?? 0) + 1;
    seen.set(title, index);
    const suffix = counts.get(title)! > 1 ? copy(`（同名 ${index}）`, `（同名 ${index}）`, ` (#${index})`) : '';
    return `${kind} · ${title}${suffix}`;
  });
}

function ItemTitle({ title, name, selecting }: { title: string; name: string; selecting: boolean }) {
  const copy = useCopy();
  const style = 'truncate text-body font-semibold text-fg';
  if (selecting) return <span className={style}>{title}</span>;
  // Enter and Space dispatch the same click as the rest of the row.
  return <button type="button" className={`${style} cursor-pointer text-left`}
    aria-label={copy(`打开${name}`, `開啟${name}`, `Open ${name}`)}>{title}</button>;
}

export function WorkspacePage() {
  return <WorkspaceResume><WorkspaceContents /></WorkspaceResume>;
}

function WorkspaceContents() {
  const workspaceSpace = useNavigationStore((s) => s.workspaceSpace);
  const workspaceFolder = useNavigationStore((s) => s.workspaceFolder);
  const setWorkspaceSpace = useNavigationStore((s) => s.setWorkspaceSpace);
  const setWorkspaceFolder = useNavigationStore((s) => s.setWorkspaceFolder);
  const enterAudit = useNavigationStore((s) => s.enterAudit);
  const openCanvasInWorkspace = useNavigationStore((s) => s.openCanvasInWorkspace);
  const openingCanvasId = useNavigationStore((s) => s.openingCanvasId);
  const createAndOpenCanvas = useNavigationStore((s) => s.createAndOpenCanvas);

  const [folderMemoriesById, setFolderMemoriesById] = useState<
    Record<string, CanvasMemoryItem[]>
  >({});

  const syncRenamedFolder = useCallback((folderId: string, newName: string) => {
    useNavigationStore.getState().syncRenamedWorkspaceFolder(folderId, newName);
    getCanvasStoreState()?.syncRenamedFolderCanvasOnly(folderId, newName);
  }, []);

  const cleanupDeletedFolder = useCallback((folderId: string) => {
    useNavigationStore.getState().cleanupDeletedWorkspaceFolder(folderId);
    getCanvasStoreState()?.cleanupDeletedFolderCanvasOnly(folderId);
    setFolderMemoriesById((prev) => {
      if (!(folderId in prev)) return prev;
      const next = { ...prev };
      delete next[folderId];
      return next;
    });
  }, []);

  const token = useAuthStore((s) => s.token);
  const currentUser = useAuthStore((s) => s.user);
  const isAuthenticated = Boolean(token && currentUser);
  const activeTeamId = useTeamStore((s) => s.activeTeamId);
  const teams = useTeamStore((s) => s.teams);
  const loadTeams = useTeamStore((s) => s.loadTeams);
  const setActiveTeamId = useTeamStore((s) => s.setActiveTeamId);

  const composerBanner = useRuntimeStore((s) => s.composerBanner);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const openRequestEditModal = useRequestEditModalStore((s) => s.openRequestEditModal);

  const { locale, t } = useI18n();
  const copy = useCopy();

  useEffect(() => {
    if (!isAuthenticated) return;
    return scheduleIdleStudioPreload();
  }, [isAuthenticated]);

  const activeTeam =
    teams.find((tm) => tm.id === activeTeamId) ??
    teams.find((tm) => tm.is_default) ??
    teams[0] ??
    null;
  const effectiveTeamId = activeTeam?.id || activeTeamId || null;
  const activeTeamName = activeTeam?.name ?? t.workspace.team;
  const moveTeamName = activeTeamName +
    (activeTeam?.member_count != null ? (locale === 'en' ? ' · ' + activeTeam.member_count + ' members' : ' · ' + activeTeam.member_count + ' 人') : '');
  const isActiveTeamOwner = Boolean(
    activeTeam &&
      (activeTeam.role === 'owner' ||
        (currentUser?.id && activeTeam.owner_id === currentUser.id)),
  );
  const activeTeamMemberCount = Math.max(1, activeTeam?.member_count ?? 1);

  const [folders, setFolders] = useState<FolderItem[]>([]);
  const [activeFolderDetail, setActiveFolderDetail] = useState<FolderItem | null>(null);
  const [teamModalMode, setTeamModalMode] = useState<'manage' | 'join' | null>(null);
  const [foldersLoading, setFoldersLoading] = useState(true);
  const [folderError, setFolderError] = useState(false);
  const [mobileRailOpen, setMobileRailOpen] = useState(false);

  const folderId = workspaceFolder?.id;
  const teamId = workspaceSpace === 'team' ? effectiveTeamId : null;
  const [initial] = useState(() => {
    const entry = resultForEntry(currentUser?.id);
    return entry?.team === teamId && entry.folder === folderId ? entry : undefined;
  });
  const [searchQuery, setSearchQuery] = useState(initial?.search ?? '');
  const [searchFocused, setSearchFocused] = useState(false);
  const [filterKind, setFilterKind] = useState<FilterKind>(initial?.kind ?? 'all');
  const [filterMenuOpen, setFilterMenuOpen] = useState(false);
  const [sortBy, setSortBy] = useState<CanvasSort>(initial?.sort ?? 'updated_desc');
  useEffect(() => {
    if (currentUser?.id && (workspaceSpace === 'personal' || teamId)) {
      rememberLocation(currentUser.id, teamId, folderId);
    }
  }, [currentUser?.id, workspaceSpace, teamId, folderId]);
  const pages = useWorkspacePages({
    spaceType: workspaceSpace,
    folderId,
    teamId,
    userId: currentUser?.id,
    search: searchQuery.trim(),
    sort: sortBy,
    enabled: filterKind !== 'folders',
  });
  const { canvases, setCanvases, reload: reloadCanvases } = pages;
  // Background permission checks still lock project edits, but must not
  // unmount a populated list and reset the user's scroll position.
  const loading = pages.loading || (foldersLoading && !canvases.length && !folders.length);
  const selectingAll = pages.busy === 'all';
  // Project filters apply only at the root. Carrying a project name or "folders
  // only" into the project itself would hide every canvas and the filter control.
  const openProject = (folder: { id: string; name: string }) => {
    setFilterKind('all');
    setSearchQuery('');
    setWorkspaceFolder(folder);
  };

  const [sortMenuOpen, setSortMenuOpen] = useState(false);
  const [viewMode, setViewMode] = useState<ViewMode>(initial?.view ?? 'grid');
  const gallery = useResultPosition(initial, {
    user: currentUser?.id ?? '', team: teamId, folder: folderId,
    search: searchQuery, kind: filterKind, sort: sortBy, view: viewMode, loaded: canvases.length,
  }, pages, foldersLoading);

  // Drag-and-drop state
  const [draggedCanvasId, setDraggedCanvasId] = useState<string | null>(null);
  const [dragOverTarget, setDragOverTarget] = useState<DragOverTarget | null>(null);

  // Shared context menu portal state
  const [openMenu, setOpenMenu] = useState<OpenMenuState | null>(null);

  // Multi-select mode (supports both owned canvases & owned project folders)
  const [selectionMode, setSelectionMode] = useState(false);
  useEffect(() => {
    if (!selectionMode) pages.cancelBatch();
  }, [selectionMode, pages.cancelBatch]);
  const [selectedCanvasIds, setSelectedCanvasIds] = useState<Set<string>>(new Set());
  const [selectedFolderIds, setSelectedFolderIds] = useState<Set<string>>(new Set());

  // Modals & Cover upload
  const [renameModal, setRenameModal] = useState<RenameModalState | null>(null);
  const [renameValue, setRenameValue] = useState('');
  const [renamingSubmitting, setRenamingSubmitting] = useState(false);
  const [inlineRenamingFolderId, setInlineRenamingFolderId] = useState<string | null>(null);
  const [inlineRenameValue, setInlineRenameValue] = useState('');
  const [shareDialogCanvasId, setShareDialogCanvasId] = useState<string | null>(null);
  const [togglingSharePublic, setTogglingSharePublic] = useState(false);
  const [copiedCanvasId, setCopiedCanvasId] = useState('');
  const shareUrlCopied = copiedCanvasId === shareDialogCanvasId;
  useEffect(() => {
    if (!copiedCanvasId) return;
    const timeout = window.setTimeout(() => setCopiedCanvasId(''), 1800);
    return () => window.clearTimeout(timeout);
  }, [copiedCanvasId]);
  const [coverTargetCanvasId, setCoverTargetCanvasId] = useState<string | null>(null);
  const [deleteConfirm, setDeleteConfirm] = useState<
    | { kind: 'folder'; id: string; name: string; count: number }
    | { kind: 'canvas'; id: string; name: string }
    | {
        kind: 'batch_items';
        canvasIds: string[];
        folderIds: string[];
        count: number;
      }
    | { kind: 'move_space'; canvasIds: string[]; titles: Record<string, string>; team: string | null; space: string }
    | null
  >(null);

  const coverInputRef = useRef<HTMLInputElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const folderRequest = useRef<AbortController | null>(null);
  const folderScope = JSON.stringify([currentUser?.id, workspaceSpace, teamId, folderId]);
  const previousScope = useRef(folderScope);
  useEffect(() => {
    if (previousScope.current === folderScope) return;
    previousScope.current = folderScope;
    setFilterKind('all');
    setSearchQuery('');
    setSortBy('updated_desc');
  }, [folderScope]);
  const currentScope = useRef('');
  const creatingFolderRef = useRef(false);
  const creatingProjectRef = useRef(false);
  const inlineRenameSubmittingRef = useRef(false);
  const inlineRenameCancelledRef = useRef(false);

  const showToast = useCallback(
    (msg: string, kind: 'info' | 'success' | 'warning' = 'info') => {
      useRuntimeStore.getState().showToast(msg, kind);
    },
    [],
  );

  useEffect(() => {
    if (!isAuthenticated) return;
    if (useTeamStore.getState().teams.length === 0) {
      void loadTeams().catch(() => {});
    }
  }, [isAuthenticated, loadTeams]);

  const loadFolders = useCallback(async () => {
    if (currentScope.current !== folderScope) return;
    folderRequest.current?.abort();
    const controller = new AbortController();
    folderRequest.current = controller;
    const { signal } = controller;
    setFoldersLoading(true);
    setFolderError(false);
    if (folderId) useNavigationStore.getState().setWorkspaceFolderCanEdit(false);
    try {
      const read = folderId ? fetchFolderDetailApi(folderId, signal) : null;
      const [detail, list, syncedMemories] = await Promise.all([
        read,
        fetchFolders(workspaceSpace, teamId, signal),
        folderId && read ? getCanvasStoreState()?.loadFolderMemories(folderId, read) : null,
      ]);
      if (signal.aborted) return;
      if (detail && detail.space_type !== workspaceSpace) {
        if (detail.team_id) useTeamStore.getState().setActiveTeamId(detail.team_id);
        useNavigationStore.getState().enterWorkspace({
          space: detail.space_type,
          folder: { id: detail.id, name: detail.name },
        });
        return;
      }
      if (detail?.space_type === 'team' && detail.team_id && detail.team_id !== teamId) {
        useTeamStore.getState().setActiveTeamId(detail.team_id);
        return;
      }
      setFolders(list);
      setActiveFolderDetail(detail);
      if (detail) {
        useNavigationStore.getState().syncRenamedWorkspaceFolder(detail.id, detail.name);
        const memories = syncedMemories ?? detail.settings?.memories;
        if (Array.isArray(memories)) {
          setFolderMemoriesById((prev) => ({ ...prev, [detail.id]: memories }));
        }
        useNavigationStore.getState().setWorkspaceFolderCanEdit(detail.can_edit !== false);
        getCanvasStoreState()?.syncActiveFolderFromWorkspace(detail);
      }
      return true;
    } catch (err) {
      if (signal.aborted) return;
      // Only a confirmed permission loss / deletion should navigate away from a project.
      const status = (err as { status?: number }).status;
      if (folderId && (status === 403 || status === 404)) {
        useRuntimeStore.getState().showToast('原项目已移除或无法访问，已返回空间首页', 'warning');
        setWorkspaceFolder(null);
        if (workspaceSpace === 'team')
          void useTeamStore
            .getState()
            .loadTeams()
            .catch(() => {});
      } else {
        setFolderError(true);
      }
    } finally {
      if (!signal.aborted) setFoldersLoading(false);
    }
  }, [folderScope, workspaceSpace, teamId, folderId, setWorkspaceFolder]);

  const loadWorkspaceData = useCallback(async () => {
    await Promise.all([loadFolders(), reloadCanvases()]);
  }, [loadFolders, reloadCanvases]);

  useEffect(() => {
    if (!isAuthenticated || openMenu || shareDialogCanvasId || inlineRenamingFolderId) return;
    let active = true;
    let refreshId = 0;
    const refresh = async () => {
      if (document.hidden || currentScope.current !== folderScope) return;
      const id = ++refreshId;
      const current = () => active && id === refreshId && currentScope.current === folderScope;
      if (selectionMode) setDeleteConfirm(null);
      try {
        if (teamId) {
          await loadTeams();
          if (!current() ||
              useNavigationStore.getState().workspaceSpace !== 'team' ||
              useTeamStore.getState().activeTeamId !== teamId) return;
        }
        // A previous read may predate a permission change while the tab was away.
        await Promise.all([loadFolders(), selectionMode ? pages.revalidate() : pages.refresh()]);
      } catch { if (current()) setFolderError(true); }
    };
    window.addEventListener('online', refresh);
    window.addEventListener('focus', refresh);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      active = false;
      document.removeEventListener('visibilitychange', refresh);
      window.removeEventListener('online', refresh);
      window.removeEventListener('focus', refresh);
    };
  }, [isAuthenticated, teamId, loadTeams, selectionMode, openMenu, shareDialogCanvasId,
    inlineRenamingFolderId, folderScope, loadFolders, pages.refresh, pages.revalidate]);

  useEffect(() => {
    currentScope.current = folderScope;
    setFolders([]);
    setActiveFolderDetail(null);
    void loadFolders();
    return () => {
      currentScope.current = '';
      folderRequest.current?.abort();
    };
  }, [folderScope, loadFolders]);

  useEffect(() => {
    setSelectionMode(false);
    setSelectedCanvasIds(new Set());
    setSelectedFolderIds(new Set());
    setOpenMenu(null);
    setShareDialogCanvasId(null);
    setDeleteConfirm(null);
  }, [folderScope, sortBy, filterKind, searchQuery]);

  useEffect(() => {
    const onPermUpdated = (event: Event) => {
      setDeleteConfirm(null);
      void Promise.all([loadFolders(), pages.revalidate()]);
      if (!(event as CustomEvent).detail?.fromNotificationStream) void loadTeams().catch(() => {});
    };
    window.addEventListener('lumen:permissions-updated', onPermUpdated);
    return () => {
      window.removeEventListener('lumen:permissions-updated', onPermUpdated);
    };
  }, [loadTeams, loadFolders, pages.revalidate]);

  useEffect(() => {
    const onFolderMemsUpdated = (e: Event) => {
      const detail = (
        e as CustomEvent<{ folderId?: string; memories?: CanvasMemoryItem[] }>
      ).detail;
      if (!detail?.folderId || !Array.isArray(detail.memories)) return;
      const { folderId, memories } = detail;
      setFolderMemoriesById((prev) => ({ ...prev, [folderId]: memories }));
    };
    window.addEventListener('lumen:folder-memories-updated', onFolderMemsUpdated);
    return () => {
      window.removeEventListener('lumen:folder-memories-updated', onFolderMemsUpdated);
    };
  }, []);

  // Escape layer for batch selection mode
  useEscapeLayer(
    selectionMode,
    () => {
      setSelectionMode(false);
      setSelectedCanvasIds(new Set());
      setSelectedFolderIds(new Set());
      return true;
    },
    LAYERS.CANVAS_FLOATING,
  );

  // Escape layer for mobile rail drawer
  useEscapeLayer(
    mobileRailOpen,
    () => {
      setMobileRailOpen(false);
      return true;
    },
    LAYERS.DOCK_DRAWER,
  );

  // Escape layer & outside-click listener for menus and dropdowns
  const hasAnyPopover = Boolean(openMenu || filterMenuOpen || sortMenuOpen);
  useEscapeLayer(
    hasAnyPopover,
    () => {
      setOpenMenu(null);
      setFilterMenuOpen(false);
      setSortMenuOpen(false);
      return true;
    },
    LAYERS.CONTEXT_PORTAL,
  );

  // Escape in focused search input clears search query before exiting selection mode
  useEscapeLayer(
    Boolean(searchQuery) && searchFocused,
    () => {
      setSearchQuery('');
      return true;
    },
    LAYERS.CONTEXT_PORTAL + 1,
  );

  useEffect(() => {
    if (!hasAnyPopover) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as HTMLElement | null;
      if (!target?.closest('[data-popover-root]')) {
        setOpenMenu(null);
        setFilterMenuOpen(false);
        setSortMenuOpen(false);
      }
    };
    const onResize = () => {
      setOpenMenu(null);
    };
    window.addEventListener('pointerdown', onDown, true);
    window.addEventListener('resize', onResize);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
      window.removeEventListener('resize', onResize);
    };
  }, [hasAnyPopover]);

  /* --- Ownership & Permission Helpers --- */

  const isItemOwned = useCallback(
    (item: { access_role?: string; owner_id?: string | null }) => {
      if (item.access_role) return item.access_role === 'owner';
      if (item.owner_id) return item.owner_id === currentUser?.id;
      return workspaceSpace === 'personal';
    },
    [currentUser?.id, workspaceSpace],
  );

  const folderUnavailable = foldersLoading || folderError;
  const folderAccessPending =
    !!workspaceFolder && (folderUnavailable || activeFolderDetail?.id !== workspaceFolder.id);
  const activeFolderReadOnly =
    !!workspaceFolder && !folderAccessPending && activeFolderDetail?.can_edit === false;
  const activeFolderCanEdit = !folderAccessPending && !activeFolderReadOnly;
  const activeFolderPendingReqId = workspaceFolder
    ? (activeFolderDetail?.pending_request_id ?? null)
    : null;
  const activeFolderOwnerName = workspaceFolder
    ? (activeFolderDetail?.owner_name ?? '')
    : '';

  /* --- Handlers --- */

  const handleCreateProject = async () => {
    if (creatingProjectRef.current || !activeFolderCanEdit) return;
    creatingProjectRef.current = true;
    try {
      if (workspaceSpace === 'team' && effectiveTeamId && activeTeamId !== effectiveTeamId) {
        setActiveTeamId(effectiveTeamId);
      }
      await createAndOpenCanvas({
        title: t.workspace.untitledCanvas,
        spaceType: workspaceSpace,
        folderId: workspaceFolder?.id ?? null,
        folderName: workspaceFolder?.name ?? null,
      });
    } catch (err) {
      showToast(err instanceof Error ? err.message : t.workspace.toastCreateFailed, 'warning');
    } finally {
      creatingProjectRef.current = false;
    }
  };

  const commitInlineFolderRename = async (folderId: string, originalName: string) => {
    if (inlineRenameCancelledRef.current) {
      inlineRenameCancelledRef.current = false;
      setInlineRenamingFolderId(null);
      return;
    }
    if (inlineRenameSubmittingRef.current) return;
    const cleanName = inlineRenameValue.trim();
    if (!cleanName || cleanName === originalName) {
      setInlineRenamingFolderId(null);
      return;
    }
    inlineRenameSubmittingRef.current = true;
    setInlineRenamingFolderId(null);
    setFolders((prev) =>
      prev.map((f) => (f.id === folderId ? { ...f, name: cleanName } : f)),
    );
    setActiveFolderDetail((prev) =>
      prev && prev.id === folderId ? { ...prev, name: cleanName } : prev,
    );
    syncRenamedFolder(folderId, cleanName);
    try {
      await renameFolderApi(folderId, cleanName);
      showToast(t.workspace.toastRenameSuccess, 'success');
    } catch (err) {
      if (isAbortError(err)) return;
      setFolders((prev) =>
        prev.map((f) => (f.id === folderId ? { ...f, name: originalName } : f)),
      );
      setActiveFolderDetail((prev) =>
        prev && prev.id === folderId ? { ...prev, name: originalName } : prev,
      );
      syncRenamedFolder(folderId, originalName);
      showToast(err instanceof Error ? err.message : t.workspace.toastRenameFailed, 'warning');
    } finally {
      inlineRenameSubmittingRef.current = false;
    }
  };

  const handleCreateFolder = async () => {
    if (creatingFolderRef.current) return;
    creatingFolderRef.current = true;
    try {
      const baseName = t.workspace.untitledFolder;
      const existingNames = new Set(folders.map((f) => f.name));
      let nextName = baseName;
      if (existingNames.has(baseName)) {
        let idx = 2;
        while (existingNames.has(`${baseName} ${idx}`)) {
          idx += 1;
        }
        nextName = `${baseName} ${idx}`;
      }
      const teamParam = workspaceSpace === 'team' ? effectiveTeamId : null;
      const created = await createFolderApi(nextName, workspaceSpace, teamParam);
      setFolders((prev) => (prev.some((f) => f.id === created.id) ? prev : [created, ...prev]));
      if (filterKind === 'canvases') {
        setFilterKind('all');
      }
      if (searchQuery) {
        setSearchQuery('');
      }
      inlineRenameCancelledRef.current = false;
      setInlineRenamingFolderId(created.id);
      setInlineRenameValue(created.name);
      if (workspaceFolder) {
        setActiveFolderDetail(created);
        openProject({ id: created.id, name: created.name });
      } else {
        void fetchFolders(workspaceSpace, teamParam)
          .then((list) => {
            setFolders(list.some((f) => f.id === created.id) ? list : [created, ...list]);
          })
          .catch(() => {});
      }
      showToast(t.workspace.toastFolderCreated, 'success');
    } catch (err) {
      if (isAbortError(err)) return;
      showToast(
        err instanceof Error ? err.message : t.workspace.toastFolderCreateFailed,
        'warning',
      );
    } finally {
      creatingFolderRef.current = false;
    }
  };

  const handleOpenRenameModal = (kind: 'folder' | 'canvas', id: string, currentName: string) => {
    setOpenMenu(null);
    setRenameModal({ kind, id, initialName: currentName });
    setRenameValue(currentName);
  };

  const handleConfirmRename = async () => {
    const cleanName = renameValue.trim();
    if (!renameModal || !cleanName || renamingSubmitting) return;
    setRenamingSubmitting(true);
    try {
      if (renameModal.kind === 'folder') {
        await renameFolderApi(renameModal.id, cleanName);
        syncRenamedFolder(renameModal.id, cleanName);
        setFolders((prev) =>
          prev.map((f) => (f.id === renameModal.id ? { ...f, name: cleanName } : f)),
        );
        setActiveFolderDetail((prev) =>
          prev && prev.id === renameModal.id ? { ...prev, name: cleanName } : prev,
        );
      } else {
        await updateCanvasApi(renameModal.id, { title: cleanName });
      }
      setRenameModal(null);
      await loadWorkspaceData();
      showToast(t.workspace.toastRenameSuccess, 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : t.workspace.toastRenameFailed, 'warning');
    } finally {
      setRenamingSubmitting(false);
    }
  };

  const handleDeleteFolder = async (folderId: string) => {
    setOpenMenu(null);
    const wasViewingDeleted = workspaceFolder?.id === folderId;
    try {
      await deleteFolderApi(folderId);
      setFolders((prev) => prev.filter((f) => f.id !== folderId));
      if (wasViewingDeleted) {
        setActiveFolderDetail(null);
      }
      cleanupDeletedFolder(folderId);
      if (!wasViewingDeleted) {
        await loadWorkspaceData();
      }
      showToast(t.workspace.toastFolderDeleted, 'info');
    } catch (err) {
      showToast(
        err instanceof Error ? err.message : t.workspace.toastFolderDeleteFailed,
        'warning',
      );
    }
  };

  const handleDeleteCanvas = async (canvasId: string) => {
    setOpenMenu(null);
    try {
      await deleteCanvasApi(canvasId);
      await loadWorkspaceData();
      showToast(t.workspace.toastCanvasDeleted, 'info');
    } catch (err) {
      showToast(
        err instanceof Error ? err.message : t.workspace.toastCanvasDeleteFailed,
        'warning',
      );
    }
  };

  const handleTriggerCoverUpload = (canvasId: string) => {
    setOpenMenu(null);
    setCoverTargetCanvasId(canvasId);
    coverInputRef.current?.click();
  };

  const handleCoverFileSelected = async (file: File | undefined) => {
    if (!file || !coverTargetCanvasId) return;
    try {
      const uploaded = await uploadAssetFile(file, {
        spaceType: workspaceSpace,
        teamId: workspaceSpace === 'team' ? effectiveTeamId : null,
      });
      await updateCanvasApi(coverTargetCanvasId, { cover_url: uploaded.url });
      setCoverTargetCanvasId(null);
      await loadWorkspaceData();
      showToast(t.workspace.toastCoverUpdated, 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : t.workspace.toastCoverFailed, 'warning');
    }
  };

  const handleEnterSelectWithCanvas = (canvasId: string) => {
    setOpenMenu(null);
    setSelectionMode(true);
    setSelectedFolderIds(new Set());
    setSelectedCanvasIds(new Set([canvasId]));
  };

  const handleEnterSelectWithFolder = (folderId: string) => {
    setOpenMenu(null);
    setSelectionMode(true);
    setSelectedCanvasIds(new Set());
    setSelectedFolderIds(new Set([folderId]));
  };

  const toggleCanvasSelection = (canvasId: string) => {
    if (selectingAll) return;
    if (!selectedCanvasIds.has(canvasId) && selectedCanvasIds.size >= BATCH_LIMIT) {
      showToast(batchLimitMessage, 'warning');
      return;
    }
    setSelectedCanvasIds((prev) => {
      const next = new Set(prev);
      if (next.has(canvasId)) {
        next.delete(canvasId);
      } else {
        next.add(canvasId);
      }
      return next;
    });
  };

  const toggleFolderSelection = (folderId: string) => {
    if (selectingAll) return;
    setSelectedFolderIds((prev) => {
      const next = new Set(prev);
      if (next.has(folderId)) {
        next.delete(folderId);
      } else {
        next.add(folderId);
      }
      return next;
    });
  };

  const {
    moveModal, allSpaceFolders, newFolderInlineName, setNewFolderInlineName,
    movingSubmitting, creatingInlineFolder, open: openMove, close: closeMove,
    handleConfirmMoveToFolder, handleCreateFolderInsideMoveModal,
  } = useFolderMove({
    scope: folderScope, space: workspaceSpace, teamId, reload: loadWorkspaceData,
    onCreated: (created) => setFolders((prev) => [created, ...prev]),
    onMoved: () => {
      setSelectionMode(false);
      setSelectedCanvasIds(new Set());
    },
  });
  const handleOpenMoveToFolderModal = (canvasIds: string[]) => {
    setOpenMenu(null);
    return openMove(canvasIds);
  };

  const handleShareCanvas = (canvas: CanvasSummary) => {
    setOpenMenu(null);
    const canvasOwned = isItemOwned(canvas);
    if (!canvasOwned && !canvas.settings?.shared_public) {
      showToast(t.workspace.toastShareOwnerOnly, 'warning');
      return;
    }
    setCopiedCanvasId('');
    setShareDialogCanvasId(canvas.id);
  };

  const handleToggleWorkspaceCanvasShare = async (
    canvas: CanvasSummary,
    nextPublic: boolean,
  ) => {
    if (togglingSharePublic || !isItemOwned(canvas)) return;
    setTogglingSharePublic(true);
    setCopiedCanvasId('');
    try {
      if (nextPublic) {
        await enableCanvasShareApi(canvas.id);
      } else {
        await disableCanvasShareApi(canvas.id);
      }
      setCanvases((prev) =>
        prev.map((c) =>
          c.id === canvas.id
            ? { ...c, settings: { ...c.settings, shared_public: nextPublic } }
            : c,
        ),
      );
      const cs = getCanvasStoreState();
      if (cs) {
        (cs.syncCanvasSharedPublic as (id: string, shared?: boolean) => void)(
          canvas.id,
          nextPublic,
        );
      }
      showToast(
        nextPublic ? labelFor("已开启公开只读分享链接") : labelFor("已关闭公开只读分享链接"),
        nextPublic ? 'success' : 'info',
      );
    } catch (err) {
      if (isAbortError(err)) return;
      showToast(
        err instanceof Error ? err.message : t.workspace.toastShareEnableFailed,
        'warning',
      );
    } finally {
      setTogglingSharePublic(false);
    }
  };

  const handleCopyWorkspaceShareLink = async (canvas: CanvasSummary) => {
    if (!canvas.settings?.shared_public) {
      showToast(labelFor("请先开启公开分享"), 'warning');
      return;
    }
    const shareUrl = `${window.location.origin}${window.location.pathname}#share/${canvas.id}`;
    try {
      await navigator.clipboard.writeText(shareUrl);
      setCopiedCanvasId(canvas.id);
      showToast(t.workspace.toastLinkCopied, 'success');
    } catch {
      showToast(`${t.workspace.shareLink}: ${shareUrl}`, 'info');
    }
  };

  const handleOpenFolderRequestModal = (folder: {
    id: string;
    name: string;
    owner_name?: string;
  }) => {
    setOpenMenu(null);
    openRequestEditModal({
      resourceType: 'folder',
      resourceId: folder.id,
      resourceTitle: folder.name,
      ownerName: folder.owner_name,
      onSuccess: ({ requestId, alreadyCanEdit }) => {
        setFolders((prev) =>
          prev.map((f) =>
            f.id === folder.id
              ? {
                  ...f,
                  can_edit: alreadyCanEdit ? true : f.can_edit,
                  pending_request_id: alreadyCanEdit ? null : requestId,
                }
              : f,
          ),
        );
        if (workspaceFolder?.id === folder.id) {
          setActiveFolderDetail((prev) =>
            prev
              ? {
                  ...prev,
                  can_edit: alreadyCanEdit ? true : prev.can_edit,
                  pending_request_id: alreadyCanEdit ? null : requestId,
                }
              : prev,
          );
        }
        if (alreadyCanEdit) {
          void loadWorkspaceData();
        }
      },
    });
  };

  const handleOpenCanvasRequestModal = (canvas: CanvasSummary) => {
    setOpenMenu(null);
    openRequestEditModal({
      resourceType: 'canvas',
      resourceId: canvas.id,
      resourceTitle: canvas.title,
      folderId: canvas.folder_id ?? workspaceFolder?.id ?? null,
      folderName: workspaceFolder?.name ?? null,
      ownerName: canvas.owner_name || activeFolderOwnerName,
      onSuccess: ({ requestId, scope, alreadyCanEdit }) => {
        if (scope === 'folder' && (canvas.folder_id || workspaceFolder?.id)) {
          const fid = canvas.folder_id ?? workspaceFolder?.id;
          setFolders((prev) =>
            prev.map((f) =>
              f.id === fid
                ? {
                    ...f,
                    can_edit: alreadyCanEdit ? true : f.can_edit,
                    pending_request_id: alreadyCanEdit ? null : requestId,
                  }
                : f,
            ),
          );
          if (workspaceFolder?.id === fid) {
            setActiveFolderDetail((prev) =>
              prev
                ? {
                    ...prev,
                    can_edit: alreadyCanEdit ? true : prev.can_edit,
                    pending_request_id: alreadyCanEdit ? null : requestId,
                  }
                : prev,
            );
          }
        } else {
          setCanvases((prev) =>
            prev.map((c) =>
              c.id === canvas.id
                ? {
                    ...c,
                    can_edit: alreadyCanEdit ? true : c.can_edit,
                    pending_request_id: alreadyCanEdit ? null : requestId,
                  }
                : c,
            ),
          );
        }
        if (alreadyCanEdit) {
          void loadWorkspaceData();
        }
      },
    });
  };

  /* --- Drag-and-Drop Handlers (Canvas -> Folder, Root Canvas -> Canvas Merge, Canvas -> Root) --- */

  const handleDropCanvasOnFolder = async (targetFolderId: string) => {
    setDragOverTarget(null);
    if (!draggedCanvasId || workspaceFolder?.id === targetFolderId) return;
    const targetFolder = folders.find((f) => f.id === targetFolderId);
    if (targetFolder && targetFolder.can_edit === false) {
      setDraggedCanvasId(null);
      showToast(t.workspace.toastTargetProjectReadOnly, 'warning');
      return;
    }
    const cid = draggedCanvasId;
    setDraggedCanvasId(null);
    try {
      await batchCanvasesApi({
        canvas_ids: [cid],
        action: 'move_to_folder',
        target_folder_id: targetFolderId,
      });
      await loadWorkspaceData();
      showToast(t.workspace.toastMovedToFolder, 'success');
    } catch (err) {
      if (err instanceof PartialCanvasMoveError) await loadWorkspaceData();
      showToast(err instanceof Error ? err.message : t.workspace.toastMoveFailed, 'warning');
    }
  };

  const handleDropCanvasOnRoot = async () => {
    setDragOverTarget(null);
    if (!draggedCanvasId || !workspaceFolder) return;
    const cid = draggedCanvasId;
    setDraggedCanvasId(null);
    try {
      await batchCanvasesApi({
        canvas_ids: [cid],
        action: 'move_to_folder',
        target_folder_id: null,
      });
      await loadWorkspaceData();
      showToast(t.workspace.toastMovedToRoot, 'success');
    } catch (err) {
      if (err instanceof PartialCanvasMoveError) await loadWorkspaceData();
      showToast(err instanceof Error ? err.message : t.workspace.toastMoveFailed, 'warning');
    }
  };

  const handleDropCanvasOnCanvas = async (targetCanvasId: string) => {
    setDragOverTarget(null);
    if (!draggedCanvasId || draggedCanvasId === targetCanvasId || workspaceFolder) return;
    const targetCanvas = canvases.find((c) => c.id === targetCanvasId);
    if (!targetCanvas || !isItemOwned(targetCanvas)) {
      setDraggedCanvasId(null);
      return;
    }
    const srcId = draggedCanvasId;
    setDraggedCanvasId(null);
    try {
      const baseName = t.workspace.untitledFolder;
      const existingNames = new Set(folders.map((f) => f.name));
      let nextName = baseName;
      if (existingNames.has(baseName)) {
        let idx = 2;
        while (existingNames.has(`${baseName} ${idx}`)) {
          idx += 1;
        }
        nextName = `${baseName} ${idx}`;
      }
      const folder = await createFolderApi(
        nextName,
        workspaceSpace,
        workspaceSpace === 'team' ? effectiveTeamId : null,
      );
      if (currentScope.current !== folderScope) return;
      await batchCanvasesApi({
        canvas_ids: [srcId, targetCanvasId],
        action: 'move_to_folder',
        target_folder_id: folder.id,
      });
      await loadWorkspaceData();
      showToast(t.workspace.toastMergedIntoProject, 'success');
    } catch (err) {
      if (err instanceof PartialCanvasMoveError) await loadWorkspaceData();
      showToast(err instanceof Error ? err.message : t.workspace.toastMoveFailed, 'warning');
    }
  };

  const canTransferIds = (ids: string[]) => {
    const transferable = new Set(canvases.filter((c) => isItemOwned(c) &&
      canTransferCanvas(workspaceSpace, c.owner_id, currentUser?.id)).map((c) => c.id));
    return ids.every((id) => transferable.has(id));
  };

  const requestSpaceMove = (canvasIds: string[]) => {
    const wanted = new Set(canvasIds);
    const titles = Object.fromEntries(canvases.filter((c) => wanted.has(c.id)).map((c) => [c.id, c.title]));
    setDeleteConfirm({ kind: 'move_space', canvasIds, titles, team: effectiveTeamId, space: workspaceSpace });
  };
  const move = deleteConfirm?.kind === 'move_space' ? deleteConfirm : null;
  const moveValid = Boolean(move && move.team && move.team === activeTeam?.id && move.space === workspaceSpace &&
    move.canvasIds.length && canTransferIds(move.canvasIds) &&
    canvases.every((c) => !(c.id in move.titles) || move.titles[c.id] === c.title) &&
    move.canvasIds.every((id) => move.titles[id]?.trim()));
  const moveNames = move?.canvasIds.map((id) => move.titles[id]).join('、') ?? '';
  const moveDescription = !move || !moveValid
    ? (locale === 'en' ? 'Selection changed. Refresh and select again.' : '画布或团队信息已变化，请刷新后重新选择。')
    : move.canvasIds.length > 1
      ? (workspaceSpace === 'personal'
        ? t.workspace.moveBatchToTeamDesc(move.canvasIds.length, moveTeamName)
        : t.workspace.moveBatchToPersonalDesc(move.canvasIds.length)) + '\n' + moveNames
      : workspaceSpace === 'personal' ? t.workspace.moveSingleToTeamDesc(moveNames, moveTeamName)
      : t.workspace.moveSingleToPersonalDesc(moveNames);

  const handleMoveToOtherSpace = async (canvasIds: string[]) => {
    setOpenMenu(null);
    if (!move || !moveValid || !canTransferIds(canvasIds)) return;
    const targetSpace = workspaceSpace === 'personal' ? 'team' : 'personal';
    if (targetSpace === 'team' && !effectiveTeamId) return;
    try {
      await batchCanvasesApi({
        canvas_ids: canvasIds,
        action: 'move_to_space',
        expected_titles: move.titles,
        source_team_id: workspaceSpace === 'team' ? move.team : null,
        target_space_type: targetSpace,
        target_team_id: targetSpace === 'team' ? effectiveTeamId : null,
      });
      setSelectionMode(false);
      setSelectedCanvasIds(new Set());
      await loadWorkspaceData();
      showToast(
        targetSpace === 'team'
          ? t.workspace.toastMovedToTeam
          : t.workspace.toastMovedToPersonal,
        'success',
      );
    } catch (err) {
      if (err instanceof PartialCanvasMoveError) await loadWorkspaceData();
      showToast(err instanceof Error ? err.message : t.workspace.toastMoveFailed, 'warning');
    }
  };

  const { handleBatchDelete, progressDialog } = useWorkspaceDelete({
    scope: folderScope, folders, foldersReady: !folderUnavailable, canvases, cleanupDeletedFolder, canManage: isItemOwned,
    reload: async () => {
      const [verified, rows] = await Promise.all([loadFolders(), pages.revalidate()]);
      return verified ? rows : undefined;
    },
    resetSelection: () => {
      setSelectionMode(false);
      setSelectedCanvasIds(new Set());
      setSelectedFolderIds(new Set());
    },
  });

  const handleToggleItemMenu = (
    key: string,
    btnEl: HTMLElement,
    target: OpenMenuTarget,
    anchorSide: 'right' | 'rail' = 'right',
  ) => {
    setFilterMenuOpen(false);
    setSortMenuOpen(false);
    if (openMenu?.key === key) {
      setOpenMenu(null);
      return;
    }
    const rect = btnEl.getBoundingClientRect();
    const vh = window.innerHeight;
    const vw = window.innerWidth;
    const estHeight = target.kind === 'folder' ? 160 : 320;
    const spaceBelow = vh - rect.bottom - 12;
    const spaceAbove = rect.top - 12;
    const openUpward = spaceBelow < estHeight && spaceAbove > spaceBelow;
    const clampedTop = Math.max(
      12,
      Math.min(Math.round(rect.bottom + 4), Math.max(12, vh - estHeight - 12)),
    );
    const clampedBottom = Math.max(12, Math.round(vh - rect.top + 4));
    if (anchorSide === 'rail') {
      const clampedLeft = Math.min(
        Math.max(12, vw - 192),
        Math.max(12, Math.round(rect.left)),
      );
      setOpenMenu({
        key,
        left: clampedLeft,
        top: openUpward ? undefined : clampedTop,
        bottom: openUpward ? clampedBottom : undefined,
        openUpward,
        alignLeft: true,
        target,
      });
      return;
    }
    const clampedRight = Math.min(
      Math.max(12, vw - 204),
      Math.max(12, Math.round(vw - rect.right)),
    );
    setOpenMenu({
      key,
      right: clampedRight,
      top: openUpward ? undefined : clampedTop,
      bottom: openUpward ? clampedBottom : undefined,
      openUpward,
      target,
    });
  };

  const handleOpenItemContextMenuAtPoint = (
    key: string,
    clientX: number,
    clientY: number,
    target: OpenMenuTarget,
  ) => {
    setFilterMenuOpen(false);
    setSortMenuOpen(false);
    const vh = window.innerHeight;
    const vw = window.innerWidth;
    const estHeight = target.kind === 'folder' ? 160 : 320;
    const spaceBelow = vh - clientY - 12;
    const spaceAbove = clientY - 12;
    const openUpward = spaceBelow < estHeight && spaceAbove > spaceBelow;
    const clampedLeft = Math.min(Math.max(12, vw - 192), Math.max(12, Math.round(clientX)));
    const clampedTop = Math.max(
      12,
      Math.min(Math.round(clientY + 2), Math.max(12, vh - estHeight - 12)),
    );
    const clampedBottom = Math.max(12, Math.round(vh - clientY + 2));
    setOpenMenu({
      key,
      left: clampedLeft,
      top: openUpward ? undefined : clampedTop,
      bottom: openUpward ? clampedBottom : undefined,
      openUpward,
      alignLeft: true,
      target,
    });
  };

  /* --- Filtered & Sorted Lists --- */

  const q = searchQuery.trim().toLowerCase();
  const visibleFolders =
    workspaceFolder || filterKind === 'canvases'
      ? []
      : folders.filter((f) => !q || f.name.toLowerCase().includes(q));
  const visibleCanvases = filterKind === 'folders' || pages.loading ? [] : canvases;

  const folderNames = itemNames(visibleFolders.map(f => f.name), copy('项目', '專案', 'Project'), copy);
  const canvasNames = itemNames(visibleCanvases.map(c => c.title), copy('画布', '畫布', 'Canvas'), copy);
  const menuName = (name: string) => copy(`${name} 操作菜单`, `${name} 操作選單`, `Actions for ${name}`);

  const ownedVisibleFolders = visibleFolders.filter((f) => isItemOwned(f));
  const ownedVisibleCanvases = visibleCanvases.filter((c) => isItemOwned(c));
  const scopedSelectedFolderIds = ownedVisibleFolders
    .filter((f) => selectedFolderIds.has(f.id))
    .map((f) => f.id);
  const scopedSelectedIds = ownedVisibleCanvases
    .filter((c) => selectedCanvasIds.has(c.id))
    .map((c) => c.id);
  const batchUnavailable = pages.failed || !!pages.busy || pages.loading;
  const staleBatch = deleteConfirm?.kind === 'batch_items' && (
    folderUnavailable || batchUnavailable ||
    deleteConfirm.canvasIds.some(id => !scopedSelectedIds.includes(id)) ||
    deleteConfirm.folderIds.some(id => !scopedSelectedFolderIds.includes(id))
  );
  const totalSelectedCount = scopedSelectedFolderIds.length + scopedSelectedIds.length;
  const totalOwnedSelectableCount = ownedVisibleFolders.length + ownedVisibleCanvases.length;
  const canMoveToOtherSpace = workspaceSpace === 'team' || Boolean(effectiveTeamId);
  const allOwnedSelected =
    !pages.more && totalOwnedSelectableCount > 0 &&
    ownedVisibleFolders.every((f) => selectedFolderIds.has(f.id)) &&
    ownedVisibleCanvases.every((c) => selectedCanvasIds.has(c.id));

  // Prune hidden/unowned selections when filter, search, folder, or canvas list changes
  useEffect(() => {
    if (!selectionMode) return;
    const allowedCanvasSet = new Set(
      (filterKind === 'folders'
        ? []
        : canvases.filter(isItemOwned)
      ).map((c) => c.id),
    );
    setSelectedCanvasIds((prev) => {
      let changed = false;
      for (const id of prev) {
        if (!allowedCanvasSet.has(id)) {
          changed = true;
          break;
        }
      }
      if (!changed) return prev;
      const next = new Set<string>();
      for (const id of prev) {
        if (allowedCanvasSet.has(id)) next.add(id);
      }
      return next;
    });

    const allowedFolderSet = new Set(
      (workspaceFolder || filterKind === 'canvases'
        ? []
        : folders.filter((f) => (!q || f.name.toLowerCase().includes(q)) && isItemOwned(f))
      ).map((f) => f.id),
    );
    setSelectedFolderIds((prev) => {
      let changed = false;
      for (const id of prev) {
        if (!allowedFolderSet.has(id)) {
          changed = true;
          break;
        }
      }
      if (!changed) return prev;
      const next = new Set<string>();
      for (const id of prev) {
        if (allowedFolderSet.has(id)) next.add(id);
      }
      return next;
    });
  }, [selectionMode, workspaceFolder, filterKind, q, canvases, folders, isItemOwned]);

  const batchLimitMessage = copy('每次最多操作 200 个画布，请缩小搜索范围或分批选择',
    '每次最多操作 200 個畫布，請縮小搜尋範圍或分批選取', 'Select at most 200 canvases per batch. Narrow your search or select fewer items.');
  const handleToggleSelectAll = async () => {
    if (allOwnedSelected) {
      setSelectedFolderIds((prev) => {
        const next = new Set(prev);
        for (const f of ownedVisibleFolders) next.delete(f.id);
        return next;
      });
      setSelectedCanvasIds((prev) => {
        const next = new Set(prev);
        for (const c of ownedVisibleCanvases) next.delete(c.id);
        return next;
      });
    } else {
      const rest = pages.more ? await pages.fetchPages('all', isItemOwned) : [];
      if (!rest) return;
      const ids = new Set([...ownedVisibleCanvases, ...rest.filter(isItemOwned)].map(c => c.id));
      if (ids.size > BATCH_LIMIT) {
        showToast(batchLimitMessage, 'warning');
        return;
      }
      setSelectedFolderIds(new Set(ownedVisibleFolders.map(f => f.id)));
      setSelectedCanvasIds(ids);
    }
  };

  const hasActiveSearchOrFilter = Boolean(q) || (!workspaceFolder && filterKind !== 'all');

  const filterLabelMap: Record<FilterKind, string> = {
    all: t.workspace.filterAll,
    folders: t.workspace.filterFolders,
    canvases: t.workspace.filterCanvases,
  };

  const sortLabelMap: Record<CanvasSort, string> = {
    updated_desc: t.workspace.sortRecentUpdated,
    created_desc: t.workspace.sortNewestCreated,
    created_asc: t.workspace.sortOldestCreated,
  };

  const moveSpaceLabel =
    workspaceSpace === 'personal' ? t.workspace.moveToTeam : t.workspace.moveToPersonal;

  const joinTeamLabel = t.workspace.joinTeam;
  const manageMembersLabel = t.workspace.manageMembers;
  const mergeDropHint = t.workspace.mergeDropHint;

  /* --- Shared Left Workspace Rail Content --- */

  const renderWorkspaceRailContent = () => (
    <>
      {/* Section 1: Spaces & Teams */}
      <div className="shrink-0 p-2.5">
        <div className="mb-1 px-2 text-[11px] font-medium text-fg-faint">
          {t.workspace.spacesHeader}
        </div>

        {/* Personal Space */}
        <button
          type="button"
          onClick={() => {
            setWorkspaceSpace('personal');
            setWorkspaceFolder(null);
            setMobileRailOpen(false);
          }}
          className={`flex h-8 w-full items-center gap-2 rounded-[8px] px-2.5 text-left text-[13px] font-medium transition-colors cursor-pointer ${
            workspaceSpace === 'personal'
              ? 'bg-control text-fg'
              : 'text-fg-muted hover:bg-hover hover:text-fg'
          }`}
        >
          <User
            className={`h-4 w-4 shrink-0 ${
              workspaceSpace === 'personal' ? 'text-accent' : 'text-fg-faint'
            }`}
          />
          <span className="truncate">{t.workspace.personal}</span>
        </button>

        {/* Team Spaces */}
        <div className="mt-3">
          <div className="mb-1 flex items-center justify-between px-2">
            <span className="text-[11px] font-medium text-fg-faint">{t.workspace.team}</span>
          </div>

          <div className="max-h-36 space-y-0.5 overflow-y-auto">
            {teams.map((tm) => {
              const selected = workspaceSpace === 'team' && activeTeam?.id === tm.id;
              return (
                <button
                  key={tm.id}
                  type="button"
                  onClick={() => {
                    setActiveTeamId(tm.id);
                    setWorkspaceSpace('team');
                    setWorkspaceFolder(null);
                    setMobileRailOpen(false);
                  }}
                  className={`flex h-8 w-full items-center justify-between gap-2 rounded-[8px] px-2 text-left text-[13px] font-medium transition-colors cursor-pointer ${
                    selected
                      ? 'bg-control text-fg'
                      : 'text-fg-muted hover:bg-hover hover:text-fg'
                  }`}
                >
                  <span className="flex min-w-0 items-center gap-2">
                    <Avatar name={tm.name} seed={tm.id} size={18} />
                    <span className="truncate">{tm.name}</span>
                  </span>
                  {selected && <Check className="h-3.5 w-3.5 shrink-0 text-accent" />}
                </button>
              );
            })}
          </div>

          {/* Quick Team Actions: + Join Team & Manage Members */}
          <div className="mt-1.5 grid grid-cols-2 gap-1">
            <button
              type="button"
              onClick={() => {
                setMobileRailOpen(false);
                setTeamModalMode('join');
              }}
              className="inline-flex h-7 items-center justify-center gap-1 rounded-[8px] border border-line bg-panel px-2 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-hover hover:text-fg cursor-pointer"
            >
              <KeyRound className="h-3 w-3 shrink-0" />
              <span className="truncate">+ {joinTeamLabel}</span>
            </button>
            <button
              type="button"
              disabled={!activeTeam}
              onClick={() => {
                setMobileRailOpen(false);
                setTeamModalMode('manage');
              }}
              className="inline-flex h-7 items-center justify-center gap-1 rounded-[8px] border border-line bg-panel px-2 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-hover hover:text-fg disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
            >
              <Users className="h-3 w-3 shrink-0" />
              <span className="truncate">{manageMembersLabel}</span>
            </button>
          </div>
        </div>
      </div>

      <div className="mx-2.5 h-px shrink-0 bg-line" />

      {/* Section 2: Projects Quick-Jump List */}
      <div className="flex min-h-0 flex-1 flex-col pt-2.5">
        <div className="mb-1 flex shrink-0 items-center justify-between pr-1.5 pl-4.5">
          <span className="text-[11px] font-medium text-fg-faint">
            {t.workspace.projectsHeader}
          </span>
          <IconButton
            size="xs"
            title={t.workspace.newFolder}
            aria-label={t.workspace.newFolder}
            onClick={() => void handleCreateFolder()}
          >
            <FolderPlus className="h-3.5 w-3.5" />
          </IconButton>
        </div>

        <div className="min-h-0 flex-1 space-y-0.5 overflow-y-auto px-2.5 pb-3">
          {/* Root All Items Row */}
          <button
            type="button"
            onClick={() => {
              setWorkspaceFolder(null);
              setMobileRailOpen(false);
            }}
            onDragOver={(e) => {
              if (!draggedCanvasId || !workspaceFolder) return;
              e.preventDefault();
              e.dataTransfer.dropEffect = 'move';
              if (dragOverTarget?.kind !== 'rail_root') {
                setDragOverTarget({ kind: 'rail_root', id: 'root' });
              }
            }}
            onDragLeave={(e) => {
              if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                setDragOverTarget((prev) => (prev?.kind === 'rail_root' ? null : prev));
              }
            }}
            onDrop={(e) => {
              if (!draggedCanvasId || !workspaceFolder) return;
              e.preventDefault();
              void handleDropCanvasOnRoot();
            }}
            className={`flex h-8 w-full items-center justify-between gap-2 rounded-[8px] border px-2.5 text-left text-[13px] font-medium transition-colors cursor-pointer ${
              dragOverTarget?.kind === 'rail_root'
                ? 'border-accent bg-accent-soft/30 text-accent'
                : !workspaceFolder
                  ? 'border-transparent bg-control text-fg'
                  : 'border-transparent text-fg-muted hover:bg-hover hover:text-fg'
            }`}
          >
            <span className="flex min-w-0 items-center gap-2">
              <LayoutGrid
                className={`h-3.5 w-3.5 shrink-0 ${
                  !workspaceFolder ? 'text-accent' : 'text-fg-faint'
                }`}
              />
              <span className="truncate">{t.workspace.filterAll}</span>
            </span>
          </button>

          {/* Space Project Folders */}
          {folders.map((fld) => {
            const isCurrent = workspaceFolder?.id === fld.id;
            const fldReadOnly = fld.can_edit === false;
            const fldOwned = isItemOwned(fld);
            const railMenuKey = `rail_folder:${fld.id}`;
            const isRailMenuOpen = openMenu?.key === railMenuKey;
            const isRailDrop =
              dragOverTarget?.kind === 'rail_folder' && dragOverTarget.id === fld.id;

            return (
              <div
                key={fld.id}
                role="button"
                tabIndex={0}
                onClick={() => {
                  setActiveFolderDetail(fld);
                  openProject({ id: fld.id, name: fld.name });
                  setMobileRailOpen(false);
                }}
                onDoubleClick={(e) => {
                  if (!fldReadOnly && fldOwned) {
                    e.stopPropagation();
                    handleOpenRenameModal('folder', fld.id, fld.name);
                  }
                }}
                onContextMenu={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  handleOpenItemContextMenuAtPoint(railMenuKey, e.clientX, e.clientY, {
                    kind: 'folder',
                    folder: fld,
                  });
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    setActiveFolderDetail(fld);
                    openProject({ id: fld.id, name: fld.name });
                    setMobileRailOpen(false);
                  }
                }}
                onDragOver={(e) => {
                  if (!draggedCanvasId || fldReadOnly || isCurrent) return;
                  e.preventDefault();
                  e.dataTransfer.dropEffect = 'move';
                  if (!isRailDrop) {
                    setDragOverTarget({ kind: 'rail_folder', id: fld.id });
                  }
                }}
                onDragLeave={(e) => {
                  if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                    setDragOverTarget((prev) =>
                      prev?.kind === 'rail_folder' && prev.id === fld.id ? null : prev,
                    );
                  }
                }}
                onDrop={(e) => {
                  if (fldReadOnly || isCurrent) return;
                  e.preventDefault();
                  void handleDropCanvasOnFolder(fld.id);
                }}
                className={`group flex h-8 w-full items-center justify-between gap-1.5 rounded-[8px] border pr-1.5 pl-2.5 text-left text-[13px] transition-colors select-none cursor-pointer ${
                  isRailDrop
                    ? 'border-accent bg-accent-soft/30 font-medium text-accent'
                    : isCurrent || isRailMenuOpen
                      ? 'border-transparent bg-control font-medium text-fg'
                      : 'border-transparent text-fg-muted hover:bg-hover hover:text-fg'
                }`}
              >
                <span className="flex min-w-0 items-center gap-2">
                  {isCurrent ? (
                    <FolderOpen className="h-3.5 w-3.5 shrink-0 text-accent" />
                  ) : (
                    <Folder className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                  )}
                  <span className="truncate">{fld.name}</span>
                </span>
                <span className="relative flex h-6 min-w-[24px] shrink-0 items-center justify-end">
                  <span
                    className={`flex items-center gap-1 pr-1 transition-opacity ${
                      isRailMenuOpen
                        ? 'pointer-events-none opacity-0'
                        : 'opacity-100 group-hover:pointer-events-none group-hover:opacity-0 group-focus-within:opacity-0'
                    }`}
                  >
                    {fldReadOnly && <Lock className="h-3 w-3 text-fg-faint" />}
                    <span className="text-[11px] text-fg-faint tabular-nums">
                      {fld.canvas_count}
                    </span>
                  </span>
                  <div
                    data-popover-root
                    onClick={(e) => e.stopPropagation()}
                    onDoubleClick={(e) => e.stopPropagation()}
                    className={`absolute inset-y-0 right-0 flex items-center transition-opacity ${
                      isRailMenuOpen
                        ? 'opacity-100'
                        : 'pointer-events-none opacity-0 group-hover:pointer-events-auto group-hover:opacity-100 group-focus-within:pointer-events-auto group-focus-within:opacity-100'
                    }`}
                  >
                    <button
                      type="button"
                      title={fld.name}
                      aria-label={`${fld.name} 操作菜单`}
                      onClick={(e) =>
                        handleToggleItemMenu(
                          railMenuKey,
                          e.currentTarget,
                          { kind: 'folder', folder: fld },
                          'rail',
                        )
                      }
                      className={`inline-flex h-6 w-6 items-center justify-center rounded-[6px] transition-colors cursor-pointer ${
                        isRailMenuOpen
                          ? 'bg-hover text-fg'
                          : 'text-fg-muted hover:bg-panel/80 hover:text-fg'
                      }`}
                    >
                      <MoreHorizontal className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </span>
              </div>
            );
          })}
        </div>
      </div>

      <div className="mx-2.5 h-px shrink-0 bg-line" />

      {/* Section 3: Usage & Audit Entrypoint */}
      <div className="shrink-0 p-2.5">
        <button
          type="button"
          onClick={() => {
            setMobileRailOpen(false);
            enterAudit();
          }}
          className="flex h-8 w-full items-center justify-between gap-2 rounded-[8px] px-2.5 text-left text-[13px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
        >
          <span className="flex min-w-0 items-center gap-2">
            <BarChart3 className="h-4 w-4 shrink-0 text-fg-faint" />
            <span className="truncate">用量与审计</span>
          </span>
          <ArrowUpRight className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
        </button>
      </div>
    </>
  );

  /* --- Shared Item Context Menu Renderer (Used by both Grid View & List View) --- */

  const renderOpenMenuPortal = () => {
    if (!openMenu || typeof document === 'undefined') return null;

    const menuItemCls =
      'flex w-full items-center gap-2.5 rounded-[8px] px-2.5 py-1.5 text-left text-[13px] text-fg transition-colors hover:bg-hover cursor-pointer';
    const dangerItemCls =
      'flex w-full items-center gap-2.5 rounded-[8px] px-2.5 py-1.5 text-left text-[13px] text-danger transition-colors hover:bg-danger/12 cursor-pointer';

    if (openMenu.target.kind === 'folder') {
      const folder = openMenu.target.folder;
      const folderReadOnly = folder.can_edit === false;
      const folderOwned = isItemOwned(folder);

      return createPortal(
        <div
          data-popover-root
          style={{
            zIndex: LAYERS.CONTEXT_PORTAL,
            left: openMenu.left,
            right: openMenu.right,
            top: openMenu.top,
            bottom: openMenu.bottom,
          }}
          className={`${
            openMenu.openUpward
              ? 'lumen-anim-popover-up-right'
              : openMenu.alignLeft
                ? 'lumen-anim-popover-tl'
                : 'lumen-anim-popover-tr'
          } fixed max-h-[calc(100dvh-24px)] w-44 overflow-y-auto rounded-[10px] border border-line-strong bg-elevated p-1 text-[13px] text-fg shadow-lm-lg select-none`}
        >
          <button
            type="button"
            onClick={() => {
              setOpenMenu(null);
              setActiveFolderDetail(folder);
              openProject({ id: folder.id, name: folder.name });
            }}
            className={menuItemCls}
          >
            <ArrowUpRight className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
            <span>{t.workspace.open}</span>
          </button>

          {folderReadOnly ? (
            folder.pending_request_id ? (
              <div className="flex items-center gap-2.5 rounded-[8px] px-2.5 py-1.5 text-[12px] font-medium text-warn">
                <Clock className="h-3.5 w-3.5 shrink-0" />
                <span>{t.workspace.pendingApproval}</span>
              </div>
            ) : (
              <button
                type="button"
                onClick={() => handleOpenFolderRequestModal(folder)}
                className={menuItemCls}
              >
                <Lock className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                <span>{t.workspace.requestEditAccess}</span>
              </button>
            )
          ) : (
            folderOwned && (
              <>
                <button
                  type="button"
                  onClick={() => handleOpenRenameModal('folder', folder.id, folder.name)}
                  className={menuItemCls}
                >
                  <Pencil className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                  <span>{t.workspace.rename}</span>
                </button>
                <button
                  type="button"
                  onClick={() => handleEnterSelectWithFolder(folder.id)}
                  className={menuItemCls}
                >
                  <CheckSquare className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                  <span>{t.workspace.select}</span>
                </button>
                <div className="my-1 h-px bg-line" />
                <button
                  type="button"
                  onClick={() => {
                    setOpenMenu(null);
                    setDeleteConfirm({
                      kind: 'folder',
                      id: folder.id,
                      name: folder.name,
                      count: folder.canvas_count,
                    });
                  }}
                  className={dangerItemCls}
                >
                  <Trash2 className="h-3.5 w-3.5 shrink-0" />
                  <span>{t.workspace.delete}</span>
                </button>
              </>
            )
          )}
        </div>,
        document.body,
      );
    }

    const canvas = openMenu.target.canvas;
    const canvasReadOnly = canvas.can_edit === false;
    const canvasOwned = isItemOwned(canvas);
    const canShareLink = canvasOwned || Boolean(canvas.settings?.shared_public);

    return createPortal(
      <div
        data-popover-root
        style={{
          zIndex: LAYERS.CONTEXT_PORTAL,
          left: openMenu.left,
          right: openMenu.right,
          top: openMenu.top,
          bottom: openMenu.bottom,
        }}
        className={`${
          openMenu.openUpward
            ? 'lumen-anim-popover-up-right'
            : openMenu.alignLeft
              ? 'lumen-anim-popover-tl'
              : 'lumen-anim-popover-tr'
        } fixed max-h-[calc(100dvh-24px)] w-48 overflow-y-auto rounded-[10px] border border-line-strong bg-elevated p-1 text-[13px] text-fg shadow-lm-lg select-none`}
      >
        <button
          type="button"
          onClick={() => {
            setOpenMenu(null);
            void openCanvasInWorkspace(canvas.id, workspaceFolder).catch((err) => {
              showToast(err instanceof Error ? err.message : t.workspace.toastLoadFailed, 'warning');
            });
          }}
          className={menuItemCls}
        >
          <ArrowUpRight className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
          <span>{t.workspace.open}</span>
        </button>

        {canvasReadOnly ? (
          <>
            {canShareLink && (
              <>
                <button
                  type="button"
                  onClick={() => void handleShareCanvas(canvas)}
                  className={menuItemCls}
                >
                  <Link2 className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                  <span>{t.workspace.shareLink}</span>
                </button>
                <div className="my-1 h-px bg-line" />
              </>
            )}
            {canvas.pending_request_id ? (
              <div className="flex items-center gap-2.5 rounded-[8px] px-2.5 py-1.5 text-[12px] font-medium text-warn">
                <Clock className="h-3.5 w-3.5 shrink-0" />
                <span>{t.workspace.pendingApproval}</span>
              </div>
            ) : (
              <button
                type="button"
                onClick={() => handleOpenCanvasRequestModal(canvas)}
                className={menuItemCls}
              >
                <Lock className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                <span>{t.workspace.requestEditAccess}</span>
              </button>
            )}
          </>
        ) : (
          <>
            <button
              type="button"
              onClick={() => handleOpenRenameModal('canvas', canvas.id, canvas.title)}
              className={menuItemCls}
            >
              <Pencil className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
              <span>{t.workspace.rename}</span>
            </button>
            <button
              type="button"
              onClick={() => handleTriggerCoverUpload(canvas.id)}
              className={menuItemCls}
            >
              <ImageIcon className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
              <span>{t.workspace.changeCover}</span>
            </button>
            {canvasOwned && (
              <button
                type="button"
                onClick={() => handleEnterSelectWithCanvas(canvas.id)}
                className={menuItemCls}
              >
                <CheckSquare className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                <span>{t.workspace.select}</span>
              </button>
            )}

            {(canvasOwned || canShareLink) && <div className="my-1 h-px bg-line" />}

            {canvasOwned && (
              <button
                type="button"
                onClick={() => void handleOpenMoveToFolderModal([canvas.id])}
                className={menuItemCls}
              >
                <FolderInput className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                <span>{t.workspace.moveTo}</span>
              </button>
            )}
            {canShareLink && (
              <button
                type="button"
                onClick={() => void handleShareCanvas(canvas)}
                className={menuItemCls}
              >
                <Link2 className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                <span>{t.workspace.shareLink}</span>
              </button>
            )}
            {canvasOwned && (
              <>
                {canMoveToOtherSpace && canTransferCanvas(workspaceSpace, canvas.owner_id, currentUser?.id) && (
                  <button
                    type="button"
                    onClick={() => {
                      setOpenMenu(null);
                      requestSpaceMove([canvas.id]);
                    }}
                    className={menuItemCls}
                  >
                    <Users className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                    <span>{moveSpaceLabel}</span>
                  </button>
                )}
                <div className="my-1 h-px bg-line" />
                <button
                  type="button"
                  onClick={() => {
                    setOpenMenu(null);
                    setDeleteConfirm({
                      kind: 'canvas',
                      id: canvas.id,
                      name: canvas.title,
                    });
                  }}
                  className={dangerItemCls}
                >
                  <Trash2 className="h-3.5 w-3.5 shrink-0" />
                  <span>{t.workspace.delete}</span>
                </button>
              </>
            )}
          </>
        )}
      </div>,
      document.body,
    );
  };

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-canvas text-fg">
      <TopNavBar activeTab="workspace" />

      {/* Hidden Cover File Input */}
      <input
        ref={coverInputRef}
        type="file"
        accept="image/*"
        className="hidden"
        onChange={(e) => {
          void handleCoverFileSelected(e.target.files?.[0]);
          e.target.value = '';
        }}
      />

      {/* Spatial Shell: Left 224px Workspace Rail + Right Flex-1 Gallery Viewport */}
      <div className="relative flex min-h-0 flex-1 overflow-hidden">
        {/* Desktop Docked Left Workspace Rail */}
        <aside
          aria-label={t.workspace.spacesHeader}
          className="hidden w-[224px] shrink-0 flex-col border-r border-line bg-shell select-none md:flex"
        >
          {renderWorkspaceRailContent()}
        </aside>

        {/* Mobile Slide-Over Workspace Rail (< md:) */}
        {mobileRailOpen && (
          <div
            style={{ zIndex: LAYERS.DOCK_DRAWER }}
            className="fixed inset-0 flex md:hidden"
          >
            <div
              onClick={() => setMobileRailOpen(false)}
              className="fixed inset-0 bg-scrim backdrop-blur-[2px]"
            />
            <aside className="relative z-10 flex h-full w-[240px] flex-col border-r border-line-strong bg-shell shadow-lm-lg select-none">
              <div className="flex h-12 shrink-0 items-center justify-between border-b border-line px-3.5">
                <span className="text-[13px] font-semibold text-fg">
                  {t.workspace.spacesHeader}
                </span>
                <IconButton
                  size="xs"
                  aria-label={t.workspace.close}
                  onClick={() => setMobileRailOpen(false)}
                >
                  <X className="h-4 w-4" />
                </IconButton>
              </div>
              {renderWorkspaceRailContent()}
            </aside>
          </div>
        )}

        {/* Right Gallery Viewport */}
        <main
          ref={gallery}
          onScroll={() => {
            if (openMenu) setOpenMenu(null);
          }}
          className="relative min-w-0 flex-1 overflow-y-auto bg-canvas px-5 pt-6 pb-20 md:px-8"
        >
          <div className="relative z-10 mx-auto max-w-[1440px]">
            {/* Error Banner */}
            {composerBanner?.kind === 'error' && (
              <div className="mb-4 flex items-center justify-between gap-3 rounded-[10px] border border-danger/25 bg-danger/12 px-3.5 py-2 text-[12px] font-medium text-danger">
                <span className="truncate">{agentErrorText(composerBanner.text, composerBanner.errorCode)}</span>
                <IconButton
                  size="xs"
                  tone="danger"
                  aria-label={t.workspace.close}
                  onClick={() => setComposerBanner(null)}
                >
                  <X className="h-3.5 w-3.5" />
                </IconButton>
              </div>
            )}

            {/* Header & Toolbar */}
            <div className="mb-5 flex flex-wrap items-center justify-between gap-x-3 gap-y-2.5 xl:flex-nowrap">
              {/* Left: Mobile Rail Toggle + Breadcrumb + Read-Only Badge + Project Memory */}
              <div className="flex w-full min-w-0 items-center gap-2 overflow-hidden xl:flex-1">
                <IconButton
                  size="md"
                  className="shrink-0 border border-line bg-control md:hidden"
                  aria-label={t.workspace.spacesHeader}
                  onClick={() => setMobileRailOpen(true)}
                >
                  <PanelLeft className="h-4 w-4" />
                </IconButton>

                {workspaceFolder ? (
                  <>
                    <button
                      type="button"
                      onClick={() => setWorkspaceFolder(null)}
                      className="max-w-[120px] shrink-0 truncate text-[14px] font-medium text-fg-muted transition-colors hover:text-fg xl:max-w-[160px] cursor-pointer"
                    >
                      {workspaceSpace === 'personal' ? t.workspace.personal : activeTeamName}
                    </button>
                    <ChevronRight className="h-4 w-4 shrink-0 text-fg-faint" />
                    {inlineRenamingFolderId === workspaceFolder.id ? (
                      <input
                        type="text"
                        autoFocus
                        value={inlineRenameValue}
                        onFocus={(e) => e.currentTarget.select()}
                        onClick={(e) => e.stopPropagation()}
                        onPointerDown={(e) => e.stopPropagation()}
                        onChange={(e) => setInlineRenameValue(e.target.value)}
                        onKeyDown={(e) => {
                          e.stopPropagation();
                          if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                          if (e.key === 'Enter') {
                            e.preventDefault();
                            e.currentTarget.blur();
                          } else if (e.key === 'Escape') {
                            e.preventDefault();
                            inlineRenameCancelledRef.current = true;
                            setInlineRenamingFolderId(null);
                          }
                        }}
                        onBlur={() => {
                          void commitInlineFolderRename(
                            workspaceFolder.id,
                            workspaceFolder.name,
                          );
                        }}
                        className="h-7 w-44 max-w-[240px] rounded-[7px] border border-accent bg-panel px-2 text-[15px] font-semibold text-fg outline-none ring-2 ring-accent-ring"
                      />
                    ) : (
                      <h1 className="max-w-[180px] truncate text-[16px] font-semibold text-fg xl:max-w-[260px]">
                        {workspaceFolder.name}
                      </h1>
                    )}
                    <span className="shrink-0 text-caption text-fg-muted tabular-nums">
                      ({pages.total ?? canvases.length})
                    </span>

                    {activeFolderReadOnly && (
                      <Badge tone="warn" className="shrink-0">
                        <Lock className="h-3 w-3 shrink-0" />
                        <span>
                          {t.workspace.readOnly}
                          {activeFolderOwnerName
                            ? ` · @${activeFolderOwnerName.replace(/^@/, '')}`
                            : ''}
                        </span>
                      </Badge>
                    )}

                    {(() => {
                      const activeMemCount = (
                        folderMemoriesById[workspaceFolder.id] ?? []
                      ).filter((m) => m.enabled !== false).length;
                      return (
                        <Button
                          variant="secondary"
                          size="sm"
                          disabled={folderAccessPending}
                          onClick={() => openSettingsModal(true, 'memory', 'project')}
                          title={t.workspace.projectMemoryTip}
                          icon={<Brain className="h-3.5 w-3.5 shrink-0 text-accent" />}
                          className={`shrink-0 whitespace-nowrap ${
                            activeMemCount > 0
                              ? 'border-accent/30 bg-accent-soft text-accent hover:bg-accent-soft'
                              : ''
                          }`}
                        >
                          <span>{t.workspace.projectMemory}</span>
                          {activeMemCount > 0 && (
                            <span className="font-mono text-[11px] tabular-nums">
                              {activeMemCount}
                            </span>
                          )}
                        </Button>
                      );
                    })()}
                  </>
                ) : (
                  <>
                    <h1 className="truncate text-[16px] font-semibold text-fg">
                      {workspaceSpace === 'personal' ? t.workspace.personal : activeTeamName}
                    </h1>
                    {workspaceSpace === 'team' && activeTeam && (
                      <Badge tone={isActiveTeamOwner ? 'accent' : 'neutral'} className="shrink-0">
                        {isActiveTeamOwner
                          ? t.workspace.roleOwner
                          : t.workspace.roleMemberCount(activeTeamMemberCount)}
                      </Badge>
                    )}
                  </>
                )}
              </div>

              {/* Right Controls: Search + Filter + Sort + Grid/List + New Project + New Canvas */}
              <div className="flex w-full min-w-0 flex-wrap items-center gap-1.5 xl:w-auto xl:gap-2">
                {/* Search Input */}
                <div className="relative flex w-full items-center sm:w-44 xl:w-52">
                  <Search className="pointer-events-none absolute left-3 h-3.5 w-3.5 text-fg-faint" />
                  <Input
                    ref={searchInputRef}
                    type="text"
                    value={searchQuery}
                    maxLength={200}
                    onFocus={() => setSearchFocused(true)}
                    onBlur={() => setSearchFocused(false)}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Escape' && searchQuery) {
                        e.stopPropagation();
                        setSearchQuery('');
                      }
                    }}
                    placeholder={t.workspace.searchPlaceholder}
                    className="!rounded-full !bg-panel pr-7 pl-8.5 shadow-2xs"
                  />
                  {searchQuery && (
                    <button
                      type="button"
                      aria-label={t.workspace.clearSearch}
                      title={t.workspace.clearSearch}
                      onClick={() => {
                        setSearchQuery('');
                        searchInputRef.current?.focus();
                      }}
                      className="absolute right-1.5 flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-faint transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  )}
                </div>

                {/* Filter Dropdown (Root only) */}
                {!workspaceFolder && (
                  <div data-popover-root className="relative shrink-0">
                    <Button
                      variant="secondary"
                      size="md"
                      className="whitespace-nowrap"
                      onClick={() => {
                        setSortMenuOpen(false);
                        setOpenMenu(null);
                        setFilterMenuOpen((v) => !v);
                      }}
                    >
                      <span>{filterLabelMap[filterKind]}</span>
                      <ChevronDown
                        className={`h-3.5 w-3.5 text-fg-faint transition-transform duration-150 ${
                          filterMenuOpen ? 'rotate-180 text-fg' : ''
                        }`}
                      />
                    </Button>

                    {filterMenuOpen && (
                      <div
                        style={{ zIndex: LAYERS.INLINE_POPOVER }}
                        className="lumen-anim-popover-tr absolute top-full right-0 mt-1.5 min-w-[144px] rounded-[10px] border border-line-strong bg-elevated p-1 shadow-lm-md"
                      >
                        {(['all', 'folders', 'canvases'] as FilterKind[]).map((k) => {
                          const selected = filterKind === k;
                          return (
                            <button
                              key={k}
                              type="button"
                              onClick={() => {
                                setFilterKind(k);
                                setFilterMenuOpen(false);
                              }}
                              className={`flex w-full items-center justify-between gap-3 rounded-[8px] px-2.5 py-1.5 text-[12px] transition-colors cursor-pointer ${
                                selected
                                  ? 'bg-control font-medium text-fg'
                                  : 'text-fg-muted hover:bg-hover hover:text-fg'
                              }`}
                            >
                              <span>{filterLabelMap[k]}</span>
                              {selected && <Check className="h-3.5 w-3.5 shrink-0 text-accent" />}
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </div>
                )}

                {/* Sort Dropdown */}
                <div data-popover-root className="relative shrink-0">
                  <Button
                    variant="secondary"
                    size="md"
                    className="whitespace-nowrap"
                    onClick={() => {
                      setFilterMenuOpen(false);
                      setOpenMenu(null);
                      setSortMenuOpen((v) => !v);
                    }}
                  >
                    <span>{sortLabelMap[sortBy]}</span>
                    <ChevronDown
                      className={`h-3.5 w-3.5 text-fg-faint transition-transform duration-150 ${
                        sortMenuOpen ? 'rotate-180 text-fg' : ''
                      }`}
                    />
                  </Button>

                  {sortMenuOpen && (
                    <div
                      style={{ zIndex: LAYERS.INLINE_POPOVER }}
                      className="lumen-anim-popover-tr absolute top-full right-0 mt-1.5 min-w-[152px] rounded-[10px] border border-line-strong bg-elevated p-1 shadow-lm-md"
                    >
                      {(['updated_desc', 'created_desc', 'created_asc'] as const).map((sk) => {
                        const selected = sortBy === sk;
                        return (
                          <button
                            key={sk}
                            type="button"
                            onClick={() => {
                              setSortBy(sk);
                              setSortMenuOpen(false);
                            }}
                            className={`flex w-full items-center justify-between gap-3 rounded-[8px] px-2.5 py-1.5 text-[12px] transition-colors cursor-pointer ${
                              selected
                                ? 'bg-control font-medium text-fg'
                                : 'text-fg-muted hover:bg-hover hover:text-fg'
                            }`}
                          >
                            <span>{sortLabelMap[sk]}</span>
                            {selected && <Check className="h-3.5 w-3.5 shrink-0 text-accent" />}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>

                {/* Grid / List View Switcher */}
                <div
                  role="radiogroup"
                  aria-label={copy('显示方式', '顯示方式', 'View mode')}
                  onKeyDown={navigateSegments}
                  className="lm-segments shrink-0"
                >
                  <button
                    type="button"
                    role="radio"
                    tabIndex={viewMode === 'grid' ? 0 : -1}
                    aria-checked={viewMode === 'grid'}
                    aria-label={t.workspace.gridView}
                    title={t.workspace.gridView}
                    onClick={() => setViewMode('grid')}
                    className={`flex h-7 w-7 items-center justify-center rounded-[6px] transition-colors cursor-pointer ${
                      viewMode === 'grid'
                        ? 'bg-panel text-fg shadow-lm-sm'
                        : 'text-fg-muted hover:text-fg'
                    }`}
                  >
                    <LayoutGrid className="h-3.5 w-3.5" />
                  </button>
                  <button
                    type="button"
                    role="radio"
                    tabIndex={viewMode === 'list' ? 0 : -1}
                    aria-checked={viewMode === 'list'}
                    aria-label={t.workspace.listView}
                    title={t.workspace.listView}
                    onClick={() => setViewMode('list')}
                    className={`flex h-7 w-7 items-center justify-center rounded-[6px] transition-colors cursor-pointer ${
                      viewMode === 'list'
                        ? 'bg-panel text-fg shadow-lm-sm'
                        : 'text-fg-muted hover:text-fg'
                    }`}
                  >
                    <List className="h-3.5 w-3.5" />
                  </button>
                </div>

                {/* Batch Select Toggle Button (placed directly left of New Project) */}
                <Button
                  variant="secondary"
                  size="md"
                  disabled={
                    !selectionMode &&
                    (loading || folderError || (totalOwnedSelectableCount === 0 && !pages.more))
                  }
                  icon={<CheckSquare className="h-3.5 w-3.5" />}
                  onClick={() => {
                    setOpenMenu(null);
                    setFilterMenuOpen(false);
                    setSortMenuOpen(false);
                    if (selectionMode) {
                      setSelectionMode(false);
                      setSelectedCanvasIds(new Set());
                      setSelectedFolderIds(new Set());
                    } else {
                      setSelectionMode(true);
                    }
                  }}
                  className={`shrink-0 whitespace-nowrap ${
                    selectionMode
                      ? '!border-accent/45 !bg-accent-soft !text-accent'
                      : ''
                  }`}
                >
                  {selectionMode ? t.workspace.exitSelect : t.workspace.select}
                </Button>

                {/* Secondary New Project Button (Root only) */}
                {!workspaceFolder && (
                  <Button
                    variant="secondary"
                    size="md"
                    icon={<FolderPlus className="h-3.5 w-3.5" />}
                    onClick={() => void handleCreateFolder()}
                    className="shrink-0 whitespace-nowrap"
                  >
                    {t.workspace.newFolder}
                  </Button>
                )}

                {/* Primary + New Canvas Button (or Read-Only Folder Request Action) */}
                {workspaceFolder && activeFolderReadOnly ? (
                  activeFolderPendingReqId ? (
                    <Badge tone="warn" className="h-8 shrink-0 whitespace-nowrap px-3 text-[12px]">
                      <Clock className="h-3.5 w-3.5 shrink-0" />
                      <span>{t.workspace.pendingApproval}</span>
                    </Badge>
                  ) : (
                    <Button
                      variant="primary"
                      size="md"
                      icon={<Lock className="h-3.5 w-3.5" />}
                      className="shrink-0 whitespace-nowrap"
                      onClick={() =>
                        handleOpenFolderRequestModal({
                          id: workspaceFolder.id,
                          name: workspaceFolder.name,
                          owner_name: activeFolderOwnerName,
                        })
                      }
                    >
                      {t.workspace.requestProjectEditAccess}
                    </Button>
                  )
                ) : (
                  <Button
                    variant="primary"
                    size="md"
                    data-card-btn="true"
                    icon={<Plus className="h-4 w-4" />}
                    className="shrink-0 whitespace-nowrap"
                    disabled={!activeFolderCanEdit}
                    onClick={() => void handleCreateProject()}
                  >
                    {locale === 'zh-CN' ? '新建画布' : t.workspace.newProject}
                  </Button>
                )}
              </div>
            </div>

            {/* Top Slide-In Batch Selection Bar */}
            {selectionMode && !folderUnavailable && (
              <div className="lumen-anim-popover mb-4 flex flex-wrap items-center justify-between gap-3 rounded-[14px] border border-accent/30 bg-elevated px-3.5 py-2 shadow-lm-sm">
                <div className="flex items-center gap-2.5">
                  <Badge tone="accent" className="px-2.5 py-1 text-[12px]">
                    {t.workspace.selectedCount(totalSelectedCount)}
                  </Badge>
                  {(totalOwnedSelectableCount > 0 || pages.more) && (
                    <Button
                      variant="ghost"
                      size="sm"
                      icon={<CheckSquare className="h-3.5 w-3.5" />}
                      loading={selectingAll}
                      disabled={loading || !!pages.busy}
                      onClick={() => void handleToggleSelectAll()}
                    >
                      {allOwnedSelected ? t.workspace.deselectAll : t.workspace.selectAll}
                    </Button>
                  )}
                </div>

                <div className="flex flex-wrap items-center gap-1.5">
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={batchUnavailable || scopedSelectedIds.length === 0 || scopedSelectedFolderIds.length > 0}
                    icon={<FolderInput className="h-3.5 w-3.5" />}
                    onClick={() => void handleOpenMoveToFolderModal(scopedSelectedIds)}
                  >
                    {t.workspace.moveToFolderTip}
                  </Button>
                  {canMoveToOtherSpace && (
                    <Button
                      variant="secondary"
                      size="sm"
                      disabled={
                        batchUnavailable || scopedSelectedIds.length === 0 ||
                        scopedSelectedFolderIds.length > 0 ||
                        !canTransferIds(scopedSelectedIds)
                      }
                      icon={<Users className="h-3.5 w-3.5" />}
                      onClick={() =>
                        requestSpaceMove(scopedSelectedIds)
                      }
                    >
                      {moveSpaceLabel}
                    </Button>
                  )}
                  <Button
                    variant="danger"
                    size="sm"
                    disabled={batchUnavailable || totalSelectedCount === 0}
                    icon={<Trash2 className="h-3.5 w-3.5" />}
                    onClick={() =>
                      setDeleteConfirm({
                        kind: 'batch_items',
                        canvasIds: scopedSelectedIds,
                        folderIds: scopedSelectedFolderIds,
                        count: totalSelectedCount,
                      })
                    }
                  >
                    {t.workspace.deleteSelectedTip}
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    icon={<X className="h-3.5 w-3.5" />}
                    onClick={() => {
                      setSelectionMode(false);
                      setSelectedCanvasIds(new Set());
                      setSelectedFolderIds(new Set());
                    }}
                  >
                    {t.workspace.exitSelect}
                  </Button>
                </div>
              </div>
            )}

            {/* Content Area: Skeleton / EmptyState / Grid View / List View */}
            {loading ? (
              viewMode === 'grid' ? (
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5">
                  {Array.from({ length: 8 }).map((_, idx) => (
                    <div
                      key={idx}
                      className="rounded-[12px] border border-line bg-panel p-3"
                    >
                      <Skeleton className="aspect-[16/10] w-full rounded-[8px]" />
                      <Skeleton className="mt-3 h-3.5 w-2/3" />
                      <Skeleton className="mt-2 h-3 w-1/3" />
                    </div>
                  ))}
                </div>
              ) : (
                <div className="divide-y divide-line rounded-[12px] border border-line bg-panel">
                  {Array.from({ length: 6 }).map((_, idx) => (
                    <div key={idx} className="flex items-center justify-between px-4 py-3">
                      <div className="flex items-center gap-3">
                        <Skeleton className="h-8 w-12 rounded-[6px]" />
                        <Skeleton className="h-3.5 w-40" />
                      </div>
                      <Skeleton className="h-3 w-24" />
                    </div>
                  ))}
                </div>
              )
            ) : folderError || (pages.failed && !pages.more) ? (
              <div role="alert" className="flex items-center justify-center gap-3 py-12 text-sm text-fg-muted">
                {t.workspace.toastLoadFailed}
                <Button variant="secondary" size="sm" onClick={() => void loadWorkspaceData()}>
                  {locale === 'zh-CN' ? '重试' : 'Retry'}
                </Button>
              </div>
            ) : visibleFolders.length === 0 && visibleCanvases.length === 0 ? (
              <div className="rounded-[12px] border border-line bg-panel py-8">
                {hasActiveSearchOrFilter ? (
                  <EmptyState
                    icon={<Search className="h-5 w-5" />}
                    title={t.workspace.noMatchTitle}
                    action={
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => {
                          setSearchQuery('');
                          setFilterKind('all');
                        }}
                      >
                        {t.workspace.clearFilters}
                      </Button>
                    }
                  />
                ) : (
                  <EmptyState
                    icon={<Folder className="h-5 w-5" />}
                    title={
                      workspaceFolder
                        ? locale === 'en'
                          ? 'No canvases in this project yet'
                          : locale === 'zh-TW'
                            ? '此專案中還沒有畫布'
                            : '该项目下还没有画布'
                        : t.workspace.emptyTitle
                    }
                    action={
                      !workspaceFolder || activeFolderCanEdit ? (
                        <div className="flex flex-wrap items-center justify-center gap-2">
                          {!workspaceFolder && (
                            <Button
                              variant="secondary"
                              size="md"
                              icon={<FolderPlus className="h-3.5 w-3.5" />}
                              onClick={() => void handleCreateFolder()}
                            >
                              {t.workspace.newFolder}
                            </Button>
                          )}
                          <Button
                            variant="primary"
                            size="md"
                            icon={<Plus className="h-4 w-4" />}
                            onClick={() => void handleCreateProject()}
                          >
                            {locale === 'zh-CN' ? '新建画布' : t.workspace.newProject}
                          </Button>
                        </div>
                      ) : undefined
                    }
                  />
                )}
              </div>
            ) : viewMode === 'grid' ? (
              /* --- GRID VIEW --- */
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 2xl:grid-cols-5">
                {/* 2x2 Mosaic Project Folder Cards */}
                {visibleFolders.map((folder, index) => {
                  const itemName = folderNames[index];
                  const menuKey = `grid_folder:${folder.id}`;
                  const isMenuOpen = openMenu?.key === menuKey;
                  const isFolderSelected = selectedFolderIds.has(folder.id);
                  const folderOwned = isItemOwned(folder);
                  const folderReadOnly = folder.can_edit === false;
                  const cleanFolderOwner = (folder.owner_name || '').replace(/^@/, '');
                  const isDragOver =
                    dragOverTarget?.kind === 'folder' && dragOverTarget.id === folder.id;

                  return (
                    <div
                      key={folder.id}
                      data-result={'folder:' + folder.id}
                      onDragOver={(e) => {
                        if (!draggedCanvasId || folderReadOnly) return;
                        e.preventDefault();
                        e.dataTransfer.dropEffect = 'move';
                        if (!isDragOver) {
                          setDragOverTarget({ kind: 'folder', id: folder.id });
                        }
                      }}
                      onDragLeave={(e) => {
                        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                          setDragOverTarget((prev) =>
                            prev?.kind === 'folder' && prev.id === folder.id ? null : prev,
                          );
                        }
                      }}
                      onDrop={(e) => {
                        if (folderReadOnly) return;
                        e.preventDefault();
                        void handleDropCanvasOnFolder(folder.id);
                      }}
                      onClick={() => {
                        if (inlineRenamingFolderId === folder.id) return;
                        if (selectionMode) {
                          if (folderOwned) toggleFolderSelection(folder.id);
                        } else {
                          setActiveFolderDetail(folder);
                          openProject({ id: folder.id, name: folder.name });
                        }
                      }}
                      className={`group relative flex flex-col rounded-[18px] border p-3 shadow-lm-sm transition-[border-color,box-shadow] duration-150 select-none ${
                        isDragOver
                          ? 'border-accent bg-accent-soft/30'
                          : isFolderSelected
                            ? 'border-accent bg-accent-soft/15 ring-2 ring-accent-ring'
                            : 'border-line bg-panel hover:border-line-strong hover:shadow-lm-md'
                      } ${
                        selectionMode && !folderOwned
                          ? 'cursor-not-allowed opacity-50'
                          : 'cursor-pointer'
                      }`}
                    >
                      {/* 2x2 Cover Mosaic Grid */}
                      <div className="relative grid aspect-[16/10] w-full grid-cols-2 grid-rows-2 gap-1 overflow-hidden rounded-[11px] bg-control/75 p-1">
                        {selectionMode && folderOwned && (
                          <div
                            onClick={(e) => e.stopPropagation()}
                            className="absolute top-2 left-2 z-10 rounded-[6px] bg-panel/85 p-0.5 backdrop-blur-xs"
                          >
                            <Checkbox
                              aria-label={itemName}
                              checked={isFolderSelected}
                              onChange={() => toggleFolderSelection(folder.id)}
                            />
                          </div>
                        )}
                        {[0, 1, 2, 3].map((idx) => {
                          const cover = folder.preview_covers?.[idx] ?? null;
                          const hasCanvasSlot = idx < folder.canvas_count;
                          return (
                            <div
                              key={idx}
                              style={
                                cover
                                  ? {
                                      backgroundImage: toCssCoverUrl(cover),
                                      backgroundSize: 'cover',
                                      backgroundPosition: 'center',
                                    }
                                  : hasCanvasSlot
                                    ? {
                                        background: getCanvasCoverGradient(
                                          `${folder.id}:${idx}`,
                                        ),
                                      }
                                    : undefined
                              }
                              className={`h-full w-full rounded-[5px] ${
                                !cover && !hasCanvasSlot
                                  ? 'border border-line/60 bg-panel/70'
                                  : ''
                              }`}
                            />
                          );
                        })}

                        {isDragOver && (
                          <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center bg-canvas/70 backdrop-blur-[2px]">
                            <Badge tone="accent" className="px-2.5 py-1 text-[12px] shadow-lm-sm">
                              {t.workspace.dropIntoProject}
                            </Badge>
                          </div>
                        )}
                      </div>

                      {/* Project Footer */}
                      <div className="mt-2.5">
                        <div className="flex items-center justify-between gap-1.5">
                          <div className="flex min-w-0 flex-1 items-center gap-1.5">
                            <Folder className="h-3.5 w-3.5 shrink-0 text-accent" />
                            {inlineRenamingFolderId === folder.id ? (
                              <input
                                type="text"
                                autoFocus
                                value={inlineRenameValue}
                                onFocus={(e) => e.currentTarget.select()}
                                onClick={(e) => e.stopPropagation()}
                                onDoubleClick={(e) => e.stopPropagation()}
                                onPointerDown={(e) => e.stopPropagation()}
                                onChange={(e) => setInlineRenameValue(e.target.value)}
                                onKeyDown={(e) => {
                                  e.stopPropagation();
                                  if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                                  if (e.key === 'Enter') {
                                    e.preventDefault();
                                    e.currentTarget.blur();
                                  } else if (e.key === 'Escape') {
                                    e.preventDefault();
                                    inlineRenameCancelledRef.current = true;
                                    setInlineRenamingFolderId(null);
                                  }
                                }}
                                onBlur={() => {
                                  void commitInlineFolderRename(folder.id, folder.name);
                                }}
                                className="h-6 min-w-0 flex-1 rounded-[6px] border border-accent bg-panel px-1.5 text-[13px] font-medium text-fg outline-none ring-2 ring-accent-ring"
                              />
                            ) : (
                              <ItemTitle title={folder.name} name={itemName} selecting={selectionMode} />
                            )}
                            {folderReadOnly && (
                              <Badge tone="neutral" className="shrink-0">
                                <Lock className="h-2.5 w-2.5" />
                                <span>
                                  {t.workspace.readOnly}
                                  {cleanFolderOwner ? ` · @${cleanFolderOwner}` : ''}
                                </span>
                              </Badge>
                            )}
                          </div>

                          {!selectionMode && (
                            <div
                              data-popover-root
                              onClick={(e) => e.stopPropagation()}
                              className="shrink-0"
                            >
                              <IconButton
                                size="xs"
                                active={isMenuOpen}
                                aria-label={menuName(itemName)}
                                aria-expanded={isMenuOpen}
                                onClick={(e) =>
                                  handleToggleItemMenu(menuKey, e.currentTarget, {
                                    kind: 'folder',
                                    folder,
                                  })
                                }
                                className={
                                  isMenuOpen
                                    ? 'opacity-100'
                                    : 'opacity-0 group-hover:opacity-100 focus-visible:opacity-100 pointer-coarse:opacity-100'
                                }
                              >
                                <MoreVertical className="h-3.5 w-3.5" />
                              </IconButton>
                            </div>
                          )}
                        </div>

                        <div className="mt-0.5 flex items-center justify-between gap-2 text-caption text-fg-muted tabular-nums">
                          <span className="truncate">
                            {t.workspace.editedPrefix}{' '}
                            {formatRelativeTime(folder.updated_at, locale)}
                          </span>
                          <span className="shrink-0">
                            {t.workspace.itemsCount(folder.canvas_count)}
                          </span>
                        </div>
                      </div>
                    </div>
                  );
                })}

                {/* Canvas Cards */}
                {visibleCanvases.map((canvas, index) => {
                  const itemName = canvasNames[index];
                  const menuKey = `grid_canvas:${canvas.id}`;
                  const isMenuOpen = openMenu?.key === menuKey;
                  const isSelected = selectedCanvasIds.has(canvas.id);
                  const canvasReadOnly = canvas.can_edit === false;
                  const canvasOwned = isItemOwned(canvas);
                  const cleanCanvasOwner = (
                    canvas.owner_name || activeFolderOwnerName || ''
                  ).replace(/^@/, '');
                  const canMergeTarget =
                    Boolean(draggedCanvasId) &&
                    draggedCanvasId !== canvas.id &&
                    !workspaceFolder &&
                    canvasOwned;
                  const isDragOverCanvas =
                    dragOverTarget?.kind === 'canvas' && dragOverTarget.id === canvas.id;

                  return (
                    <div
                      key={canvas.id}
                      data-result={'canvas:' + canvas.id}
                      draggable={!selectionMode && canvasOwned}
                      onDragStart={(e) => {
                        if (!canvasOwned) return;
                        e.dataTransfer.effectAllowed = 'move';
                        e.dataTransfer.setData('text/plain', canvas.id);
                        setDraggedCanvasId(canvas.id);
                      }}
                      onDragEnd={() => {
                        setDraggedCanvasId(null);
                        setDragOverTarget(null);
                      }}
                      onDragOver={(e) => {
                        if (!canMergeTarget) return;
                        e.preventDefault();
                        e.dataTransfer.dropEffect = 'move';
                        if (!isDragOverCanvas) {
                          setDragOverTarget({ kind: 'canvas', id: canvas.id });
                        }
                      }}
                      onDragLeave={(e) => {
                        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                          setDragOverTarget((prev) =>
                            prev?.kind === 'canvas' && prev.id === canvas.id ? null : prev,
                          );
                        }
                      }}
                      onDrop={(e) => {
                        if (!canMergeTarget) return;
                        e.preventDefault();
                        void handleDropCanvasOnCanvas(canvas.id);
                      }}
                      onPointerEnter={() => {
                        void preloadCanvasStudioChunks().catch(() => {});
                      }}
                      onClick={() => {
                        if (selectionMode) {
                          if (canvasOwned) toggleCanvasSelection(canvas.id);
                        } else if (!openingCanvasId) {
                          void openCanvasInWorkspace(canvas.id, workspaceFolder).catch((err) => {
                            showToast(
                              err instanceof Error ? err.message : t.workspace.toastLoadFailed,
                              'warning',
                            );
                          });
                        }
                      }}
                      className={`group relative flex flex-col rounded-[18px] border p-3 shadow-lm-sm transition-[border-color,box-shadow] duration-150 select-none ${
                        isDragOverCanvas
                          ? 'border-accent bg-accent-soft/30'
                          : isSelected
                            ? 'border-accent bg-accent-soft/15 ring-2 ring-accent-ring'
                            : 'border-line bg-panel hover:border-line-strong hover:shadow-lm-md'
                      } ${
                        selectionMode && !canvasOwned
                          ? 'cursor-not-allowed opacity-50'
                          : 'cursor-pointer'
                      }`}
                    >
                      {/* 16:10 Cover Thumbnail */}
                      <div
                        style={
                          canvas.cover_url
                            ? {
                                backgroundImage: toCssCoverUrl(canvas.cover_url),
                                backgroundSize: 'cover',
                                backgroundPosition: 'center',
                              }
                            : { background: getCanvasCoverGradient(canvas.id) }
                        }
                        className="relative aspect-[16/10] w-full overflow-hidden rounded-[11px] bg-control/75"
                      >
                        {openingCanvasId === canvas.id && (
                          <div className="absolute inset-0 z-20 flex items-center justify-center bg-panel/45 backdrop-blur-[2px]">
                            <Loader2 className="h-5 w-5 animate-spin text-fg" />
                          </div>
                        )}
                        {canvasReadOnly && !selectionMode && (
                          <span className="pointer-events-none absolute top-2 left-2 z-10 inline-flex max-w-[calc(100%-16px)] items-center gap-1 truncate rounded-[6px] border border-white/12 bg-black/60 px-1.5 py-0.5 text-[11px] font-medium text-white backdrop-blur-xs">
                            <Lock className="h-2.5 w-2.5 shrink-0" />
                            <span className="truncate">
                              {t.workspace.readOnly}
                              {cleanCanvasOwner ? ` · @${cleanCanvasOwner}` : ''}
                            </span>
                          </span>
                        )}

                        {selectionMode && canvasOwned && (
                          <div
                            onClick={(e) => e.stopPropagation()}
                            className="absolute top-2 left-2 z-10 rounded-[6px] bg-panel/85 p-0.5 backdrop-blur-xs"
                          >
                            <Checkbox
                              aria-label={itemName}
                              checked={isSelected}
                              onChange={() => toggleCanvasSelection(canvas.id)}
                            />
                          </div>
                        )}

                        {isDragOverCanvas && (
                          <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center bg-canvas/70 backdrop-blur-[2px]">
                            <Badge tone="accent" className="px-2.5 py-1 text-[12px] shadow-lm-sm">
                              {mergeDropHint}
                            </Badge>
                          </div>
                        )}
                      </div>

                      {/* Canvas Footer */}
                      <div className="mt-2.5">
                        <div className="flex items-center justify-between gap-1.5">
                          <ItemTitle title={canvas.title} name={itemName} selecting={selectionMode} />

                          {!selectionMode && (
                            <div
                              data-popover-root
                              onClick={(e) => e.stopPropagation()}
                              className="shrink-0"
                            >
                              <IconButton
                                size="xs"
                                active={isMenuOpen}
                                aria-label={menuName(itemName)}
                                aria-expanded={isMenuOpen}
                                onClick={(e) =>
                                  handleToggleItemMenu(menuKey, e.currentTarget, {
                                    kind: 'canvas',
                                    canvas,
                                  })
                                }
                                className={
                                  isMenuOpen
                                    ? 'opacity-100'
                                    : 'opacity-0 group-hover:opacity-100 focus-visible:opacity-100 pointer-coarse:opacity-100'
                                }
                              >
                                <MoreVertical className="h-3.5 w-3.5" />
                              </IconButton>
                            </div>
                          )}
                        </div>

                        <div className="mt-0.5 truncate text-caption text-fg-muted tabular-nums">
                          {t.workspace.editedPrefix}{' '}
                          {formatRelativeTime(canvas.updated_at, locale)}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            ) : (
              /* --- LIST VIEW (100% Action & Drag-Drop Parity with Grid View) --- */
              <div className="divide-y divide-line rounded-[12px] border border-line bg-panel">
                {visibleFolders.map((folder, index) => {
                  const itemName = folderNames[index];
                  const menuKey = `list_folder:${folder.id}`;
                  const isMenuOpen = openMenu?.key === menuKey;
                  const isFolderSelected = selectedFolderIds.has(folder.id);
                  const folderOwned = isItemOwned(folder);
                  const folderReadOnly = folder.can_edit === false;
                  const cleanFolderOwner = (folder.owner_name || '').replace(/^@/, '');
                  const isDragOver =
                    dragOverTarget?.kind === 'folder' && dragOverTarget.id === folder.id;

                  return (
                    <div
                      key={folder.id}
                      data-result={'folder:' + folder.id}
                      onDragOver={(e) => {
                        if (!draggedCanvasId || folderReadOnly) return;
                        e.preventDefault();
                        e.dataTransfer.dropEffect = 'move';
                        if (!isDragOver) {
                          setDragOverTarget({ kind: 'folder', id: folder.id });
                        }
                      }}
                      onDragLeave={(e) => {
                        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                          setDragOverTarget((prev) =>
                            prev?.kind === 'folder' && prev.id === folder.id ? null : prev,
                          );
                        }
                      }}
                      onDrop={(e) => {
                        if (folderReadOnly) return;
                        e.preventDefault();
                        void handleDropCanvasOnFolder(folder.id);
                      }}
                      onClick={() => {
                        if (inlineRenamingFolderId === folder.id) return;
                        if (selectionMode) {
                          if (folderOwned) toggleFolderSelection(folder.id);
                        } else {
                          setActiveFolderDetail(folder);
                          openProject({ id: folder.id, name: folder.name });
                        }
                      }}
                      className={`group flex items-center justify-between gap-4 px-4 py-2.5 transition-colors first:rounded-t-[12px] last:rounded-b-[12px] select-none ${
                        isDragOver
                          ? 'bg-accent-soft/30 ring-1 ring-inset ring-accent'
                          : isFolderSelected
                            ? 'bg-accent-soft/15'
                            : 'hover:bg-hover'
                      } ${
                        selectionMode && !folderOwned
                          ? 'cursor-not-allowed opacity-50'
                          : 'cursor-pointer'
                      }`}
                    >
                      <div className="flex min-w-0 items-center gap-3">
                        {selectionMode && folderOwned && (
                          <div onClick={(e) => e.stopPropagation()} className="shrink-0">
                            <Checkbox
                              aria-label={itemName}
                              checked={isFolderSelected}
                              onChange={() => toggleFolderSelection(folder.id)}
                            />
                          </div>
                        )}
                        {/* Mini 2x2 Mosaic Thumbnail */}
                        <div className="grid h-8 w-12 shrink-0 grid-cols-2 grid-rows-2 gap-0.5 overflow-hidden rounded-[6px] border border-line bg-control p-0.5">
                          {[0, 1, 2, 3].map((idx) => {
                            const cover = folder.preview_covers?.[idx] ?? null;
                            const hasCanvasSlot = idx < folder.canvas_count;
                            return (
                              <div
                                key={idx}
                                style={
                                  cover
                                    ? {
                                        backgroundImage: toCssCoverUrl(cover),
                                        backgroundSize: 'cover',
                                        backgroundPosition: 'center',
                                      }
                                    : hasCanvasSlot
                                      ? {
                                          background: getCanvasCoverGradient(
                                            `${folder.id}:${idx}`,
                                          ),
                                        }
                                      : undefined
                                }
                                className={`rounded-[2px] ${
                                  !cover && !hasCanvasSlot ? 'bg-panel/70' : ''
                                }`}
                              />
                            );
                          })}
                        </div>

                        <Folder className="h-4 w-4 shrink-0 text-accent" />
                        {inlineRenamingFolderId === folder.id ? (
                          <input
                            type="text"
                            autoFocus
                            value={inlineRenameValue}
                            onFocus={(e) => e.currentTarget.select()}
                            onClick={(e) => e.stopPropagation()}
                            onDoubleClick={(e) => e.stopPropagation()}
                            onPointerDown={(e) => e.stopPropagation()}
                            onChange={(e) => setInlineRenameValue(e.target.value)}
                            onKeyDown={(e) => {
                              e.stopPropagation();
                              if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                              if (e.key === 'Enter') {
                                e.preventDefault();
                                e.currentTarget.blur();
                              } else if (e.key === 'Escape') {
                                e.preventDefault();
                                inlineRenameCancelledRef.current = true;
                                setInlineRenamingFolderId(null);
                              }
                            }}
                            onBlur={() => {
                              void commitInlineFolderRename(folder.id, folder.name);
                            }}
                            className="h-7 w-48 max-w-full rounded-[6px] border border-accent bg-panel px-2 text-[13px] font-medium text-fg outline-none ring-2 ring-accent-ring"
                          />
                        ) : (
                          <ItemTitle title={folder.name} name={itemName} selecting={selectionMode} />
                        )}

                        {folderReadOnly && (
                          <Badge tone="neutral" className="shrink-0">
                            <Lock className="h-2.5 w-2.5" />
                            <span>
                              {t.workspace.readOnly}
                              {cleanFolderOwner ? ` · @${cleanFolderOwner}` : ''}
                            </span>
                          </Badge>
                        )}

                        {isDragOver && (
                          <Badge tone="accent" className="shrink-0">
                            {t.workspace.dropIntoProject}
                          </Badge>
                        )}
                      </div>

                      <div className="flex shrink-0 items-center gap-3 text-caption text-fg-muted tabular-nums">
                        {folderReadOnly &&
                          (folder.pending_request_id ? (
                            <Badge tone="warn">{t.workspace.pendingApproval}</Badge>
                          ) : (
                            <Button
                              variant="secondary"
                              size="sm"
                              onClick={(e) => {
                                e.stopPropagation();
                                handleOpenFolderRequestModal(folder);
                              }}
                            >
                              {t.workspace.requestEditAccess}
                            </Button>
                          ))}
                        <span>{t.workspace.itemsCount(folder.canvas_count)}</span>
                        <span className="hidden sm:inline">
                          {t.workspace.editedPrefix}{' '}
                          {formatRelativeTime(folder.updated_at, locale)}
                        </span>

                        {!selectionMode && (
                          <div
                            data-popover-root
                            onClick={(e) => e.stopPropagation()}
                            className="shrink-0"
                          >
                            <IconButton
                              size="xs"
                              active={isMenuOpen}
                              aria-label={menuName(itemName)}
                              aria-expanded={isMenuOpen}
                              onClick={(e) =>
                                handleToggleItemMenu(menuKey, e.currentTarget, {
                                  kind: 'folder',
                                  folder,
                                })
                              }
                              className={
                                isMenuOpen
                                  ? 'opacity-100'
                                  : 'opacity-0 group-hover:opacity-100 focus-visible:opacity-100 pointer-coarse:opacity-100'
                              }
                            >
                              <MoreVertical className="h-3.5 w-3.5" />
                            </IconButton>
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })}

                {visibleCanvases.map((canvas, index) => {
                  const itemName = canvasNames[index];
                  const menuKey = `list_canvas:${canvas.id}`;
                  const isMenuOpen = openMenu?.key === menuKey;
                  const isSelected = selectedCanvasIds.has(canvas.id);
                  const canvasReadOnly = canvas.can_edit === false;
                  const canvasOwned = isItemOwned(canvas);
                  const cleanCanvasOwner = (
                    canvas.owner_name || activeFolderOwnerName || ''
                  ).replace(/^@/, '');
                  const canMergeTarget =
                    Boolean(draggedCanvasId) &&
                    draggedCanvasId !== canvas.id &&
                    !workspaceFolder &&
                    canvasOwned;
                  const isDragOverCanvas =
                    dragOverTarget?.kind === 'canvas' && dragOverTarget.id === canvas.id;

                  return (
                    <div
                      key={canvas.id}
                      data-result={'canvas:' + canvas.id}
                      draggable={!selectionMode && canvasOwned}
                      onDragStart={(e) => {
                        if (!canvasOwned) return;
                        e.dataTransfer.effectAllowed = 'move';
                        e.dataTransfer.setData('text/plain', canvas.id);
                        setDraggedCanvasId(canvas.id);
                      }}
                      onDragEnd={() => {
                        setDraggedCanvasId(null);
                        setDragOverTarget(null);
                      }}
                      onDragOver={(e) => {
                        if (!canMergeTarget) return;
                        e.preventDefault();
                        e.dataTransfer.dropEffect = 'move';
                        if (!isDragOverCanvas) {
                          setDragOverTarget({ kind: 'canvas', id: canvas.id });
                        }
                      }}
                      onDragLeave={(e) => {
                        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                          setDragOverTarget((prev) =>
                            prev?.kind === 'canvas' && prev.id === canvas.id ? null : prev,
                          );
                        }
                      }}
                      onDrop={(e) => {
                        if (!canMergeTarget) return;
                        e.preventDefault();
                        void handleDropCanvasOnCanvas(canvas.id);
                      }}
                      onPointerEnter={() => {
                        void preloadCanvasStudioChunks().catch(() => {});
                      }}
                      onClick={() => {
                        if (selectionMode) {
                          if (canvasOwned) toggleCanvasSelection(canvas.id);
                        } else if (!openingCanvasId) {
                          void openCanvasInWorkspace(canvas.id, workspaceFolder).catch((err) => {
                            showToast(
                              err instanceof Error ? err.message : t.workspace.toastLoadFailed,
                              'warning',
                            );
                          });
                        }
                      }}
                      className={`group flex items-center justify-between gap-4 px-4 py-2.5 transition-colors first:rounded-t-[12px] last:rounded-b-[12px] select-none ${
                        isDragOverCanvas
                          ? 'bg-accent-soft/30 ring-1 ring-inset ring-accent'
                          : isSelected
                            ? 'bg-accent-soft/15'
                            : 'hover:bg-hover'
                      } ${
                        selectionMode && !canvasOwned
                          ? 'cursor-not-allowed opacity-50'
                          : 'cursor-pointer'
                      }`}
                    >
                      <div className="flex min-w-0 items-center gap-3">
                        {selectionMode && canvasOwned && (
                          <div onClick={(e) => e.stopPropagation()} className="shrink-0">
                            <Checkbox
                              aria-label={itemName}
                              checked={isSelected}
                              onChange={() => toggleCanvasSelection(canvas.id)}
                            />
                          </div>
                        )}

                        <div
                          style={
                            canvas.cover_url
                              ? {
                                  backgroundImage: toCssCoverUrl(canvas.cover_url),
                                  backgroundSize: 'cover',
                                  backgroundPosition: 'center',
                                }
                              : { background: getCanvasCoverGradient(canvas.id) }
                          }
                          className="h-8 w-12 shrink-0 rounded-[6px] border border-line"
                        />

                        <ItemTitle title={canvas.title} name={itemName} selecting={selectionMode} />

                        {canvasReadOnly && (
                          <Badge tone="neutral" className="shrink-0">
                            <Lock className="h-2.5 w-2.5" />
                            <span>
                              {t.workspace.readOnly}
                              {cleanCanvasOwner ? ` · @${cleanCanvasOwner}` : ''}
                            </span>
                          </Badge>
                        )}

                        {isDragOverCanvas && (
                          <Badge tone="accent" className="shrink-0">
                            {mergeDropHint}
                          </Badge>
                        )}
                      </div>

                      <div className="flex shrink-0 items-center gap-3 text-caption text-fg-muted tabular-nums">
                        <span>
                          {t.workspace.editedPrefix}{' '}
                          {formatRelativeTime(canvas.updated_at, locale)}
                        </span>

                        {!selectionMode && (
                          <div
                            data-popover-root
                            onClick={(e) => e.stopPropagation()}
                            className="shrink-0"
                          >
                            <IconButton
                              size="xs"
                              active={isMenuOpen}
                              aria-label={menuName(itemName)}
                              aria-expanded={isMenuOpen}
                              onClick={(e) =>
                                handleToggleItemMenu(menuKey, e.currentTarget, {
                                  kind: 'canvas',
                                  canvas,
                                })
                              }
                              className={
                                isMenuOpen
                                  ? 'opacity-100'
                                  : 'opacity-0 group-hover:opacity-100 focus-visible:opacity-100 pointer-coarse:opacity-100'
                              }
                            >
                              <MoreVertical className="h-3.5 w-3.5" />
                            </IconButton>
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
            {!loading && !folderError && pages.more && (
              <div className="mt-5 flex items-center justify-center gap-3 text-sm text-fg-muted">
                {pages.failed && <span role="alert">{t.workspace.toastLoadFailed}</span>}
                <Button variant="secondary" size="sm" loading={!!pages.busy}
                  onClick={() => void pages.fetchPages('next')}>
                  {pages.failed
                    ? (locale === 'zh-CN' ? '重试' : 'Retry')
                    : (locale === 'zh-CN' ? '加载更多' : 'Load more')}
                </Button>
              </div>
            )}
          </div>
        </main>
      </div>

      {/* Shared Item Context Menu Portal */}
      {renderOpenMenuPortal()}

      {/* Rename Project / Canvas Dialog */}
      <Dialog
        open={Boolean(renameModal)}
        onClose={() => {
          if (!renamingSubmitting) setRenameModal(null);
        }}
        title={
          renameModal?.kind === 'folder'
            ? t.workspace.renameFolderTitle
            : t.workspace.renameCanvasTitle
        }
        maxWidthClass="max-w-[420px]"
        zIndex={LAYERS.MODAL}
        disableClose={renamingSubmitting}
        footer={
          <>
            <Button
              variant="ghost"
              disabled={renamingSubmitting}
              onClick={() => setRenameModal(null)}
            >
              {t.workspace.cancel}
            </Button>
            <Button
              variant="primary"
              loading={renamingSubmitting}
              disabled={!renameValue.trim() || renamingSubmitting}
              onClick={() => void handleConfirmRename()}
            >
              {t.workspace.save}
            </Button>
          </>
        }
      >
        <Input
          type="text"
          autoFocus
          disabled={renamingSubmitting}
          value={renameValue}
          onChange={(e) => setRenameValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
              e.preventDefault();
              void handleConfirmRename();
            }
          }}
        />
      </Dialog>

      {/* Move Canvases to Project Dialog */}
      <Dialog
        open={Boolean(moveModal)}
        onClose={() => {
          if (!movingSubmitting && !creatingInlineFolder) closeMove();
        }}
        title={t.workspace.moveModalTitle(moveModal?.canvasIds.length ?? 0)}
        maxWidthClass="max-w-[460px]"
        zIndex={LAYERS.MODAL}
        disableClose={movingSubmitting || creatingInlineFolder}
        bodyClassName="px-6 py-5 space-y-3.5"
      >
        {(() => {
          const movingSet = new Set(moveModal?.canvasIds ?? []);
          const movingCanvases = canvases.filter((c) => movingSet.has(c.id));
          const showRootTarget =
            Boolean(workspaceFolder) ||
            movingCanvases.some((c) => Boolean(c.folder_id));
          const candidateFolders = allSpaceFolders.filter((fld) => {
            if (fld.can_edit === false) return false;
            if (workspaceFolder?.id === fld.id) return false;
            if (
              movingCanvases.length > 0 &&
              movingCanvases.every((c) => c.folder_id === fld.id)
            ) {
              return false;
            }
            return true;
          });

          return (
            <div className="max-h-60 space-y-1 overflow-y-auto">
              {showRootTarget && (
                <button
                  type="button"
                  disabled={movingSubmitting || creatingInlineFolder}
                  onClick={() => void handleConfirmMoveToFolder(null)}
                  className="flex w-full items-center justify-between rounded-[8px] border border-transparent px-3 py-2 text-left text-[13px] font-medium text-fg transition-colors hover:bg-hover disabled:pointer-events-none disabled:opacity-50 cursor-pointer"
                >
                  <span className="truncate">
                    {workspaceSpace === 'personal'
                      ? t.workspace.personalRoot
                      : t.workspace.teamRoot}
                  </span>
                  <ArrowUpRight className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                </button>
              )}

              {candidateFolders.map((fld) => (
                <button
                  key={fld.id}
                  type="button"
                  disabled={movingSubmitting || creatingInlineFolder}
                  onClick={() => void handleConfirmMoveToFolder(fld.id)}
                  className="flex w-full items-center justify-between gap-3 rounded-[8px] border border-transparent px-3 py-2 text-left text-[13px] text-fg transition-colors hover:bg-hover disabled:pointer-events-none disabled:opacity-50 cursor-pointer"
                >
                  <span className="flex min-w-0 items-center gap-2">
                    <Folder className="h-3.5 w-3.5 shrink-0 text-accent" />
                    <span className="truncate font-medium">{fld.name}</span>
                  </span>
                  <span className="shrink-0 text-caption text-fg-muted tabular-nums">
                    {t.workspace.itemsCount(fld.canvas_count)}
                  </span>
                </button>
              ))}

              {!showRootTarget && candidateFolders.length === 0 && (
                <div className="px-3 py-4 text-center text-[12px] text-fg-faint">
                  {t.workspace.noOtherProjectsHint}
                </div>
              )}
            </div>
          );
        })()}

        {/* Inline Quick-Create Project */}
        <div className="flex items-center gap-2 border-t border-line pt-3.5">
          <Input
            type="text"
            disabled={creatingInlineFolder || movingSubmitting}
            value={newFolderInlineName}
            onChange={(e) => setNewFolderInlineName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void handleCreateFolderInsideMoveModal();
              }
            }}
            placeholder={t.workspace.newFolderInlinePlaceholder}
            className="flex-1"
          />
          <Button
            variant="secondary"
            size="md"
            loading={creatingInlineFolder}
            disabled={!newFolderInlineName.trim() || creatingInlineFolder || movingSubmitting}
            onClick={() => void handleCreateFolderInsideMoveModal()}
          >
            {t.workspace.createShort}
          </Button>
        </div>
      </Dialog>

      {progressDialog}
      {/* Delete / Space Transfer Confirmation Dialog */}
      <ConfirmDialogModal
        open={Boolean(deleteConfirm)}
        danger={deleteConfirm?.kind !== 'move_space'}
        confirmDisabled={staleBatch || Boolean(move && !moveValid)}
        confirmLabel={
          deleteConfirm?.kind === 'move_space'
            ? t.workspace.confirmMoveSpace
            : t.workspace.confirmDelete
        }
        cancelLabel={t.workspace.cancel}
        title={
          deleteConfirm?.kind === 'move_space'
            ? workspaceSpace === 'personal'
              ? deleteConfirm.canvasIds.length > 1
                ? t.workspace.moveBatchToTeamTitle
                : t.workspace.moveSingleToTeamTitle
              : deleteConfirm.canvasIds.length > 1
                ? t.workspace.moveBatchToPersonalTitle
                : t.workspace.moveSingleToPersonalTitle
            : deleteConfirm?.kind === 'folder'
              ? t.workspace.deleteFolderTitle
              : deleteConfirm?.kind === 'batch_items'
                ? deleteConfirm.folderIds.length > 0
                  ? locale === 'en'
                    ? 'Delete selected items?'
                    : locale === 'zh-TW'
                      ? '確認批次刪除所選項目？'
                      : '确认批量删除所选内容？'
                  : t.workspace.deleteBatchCanvasesTitle
                : t.workspace.deleteCanvasTitle
        }
        description={
          deleteConfirm?.kind === 'move_space'
            ? moveDescription
            : deleteConfirm?.kind === 'folder'
              ? deleteConfirm.count > 0
                ? t.workspace.deleteFolderWithItemsDesc(deleteConfirm.name, deleteConfirm.count)
                : t.workspace.deleteFolderEmptyDesc(deleteConfirm.name)
              : deleteConfirm?.kind === 'batch_items'
                ? deleteConfirm.folderIds.length > 0
                  ? locale === 'en'
                    ? `Permanently delete ${deleteConfirm.count} selected item(s) (including projects and their canvases). This cannot be undone.`
                    : locale === 'zh-TW'
                      ? `將永久刪除已選的 ${deleteConfirm.count} 項內容（含所選專案及其內部畫布），此操作不可撤銷。`
                      : `将永久删除已选的 ${deleteConfirm.count} 项内容（含所选项目及其内部画布），此操作不可撤销。`
                  : t.workspace.deleteBatchCanvasesDesc(deleteConfirm.count)
                : t.workspace.deleteCanvasDesc(deleteConfirm?.name ?? '')
        }
        onCancel={() => setDeleteConfirm(null)}
        onConfirm={() => {
          const target = deleteConfirm;
          setDeleteConfirm(null);
          if (!target || staleBatch) return;
          if (target.kind === 'move_space') {
            void handleMoveToOtherSpace(target.canvasIds);
          } else if (target.kind === 'folder') {
            void handleDeleteFolder(target.id);
          } else if (target.kind === 'canvas') {
            void handleDeleteCanvas(target.id);
          } else {
            void handleBatchDelete(target.canvasIds, target.folderIds);
          }
        }}
      />

      {/* Public Read-Only Share Dialog (Explicit Opt-In Switch) */}
      {(() => {
        const targetShareCanvas = shareDialogCanvasId
          ? (canvases.find((c) => c.id === shareDialogCanvasId) ?? null)
          : null;
        const targetOwned = targetShareCanvas ? isItemOwned(targetShareCanvas) : false;
        const targetPublicShared = Boolean(targetShareCanvas?.settings?.shared_public);
        const shareLinkUrl = targetShareCanvas
          ? `${window.location.origin}${window.location.pathname}#share/${targetShareCanvas.id}`
          : '';

        return (
          <Dialog
            open={Boolean(targetShareCanvas)}
            onClose={() => {
              if (!togglingSharePublic) {
                setShareDialogCanvasId(null);
                setCopiedCanvasId('');
              }
            }}
            disableClose={togglingSharePublic}
            title={copy('分享只读与克隆链接','分享唯讀與複製連結','Public viewing and cloning')}
            maxWidthClass="max-w-[460px]"
            zIndex={LAYERS.MODAL}
          >
            {targetShareCanvas && (
              <div className="space-y-4">
                <div className="flex items-center justify-between gap-2 rounded-[10px] border border-line bg-panel px-3 py-2.5">
                  <span className="min-w-0 flex-1 truncate text-[13.5px] font-semibold text-fg">
                    {targetShareCanvas.title || t.workspace.untitledCanvas}
                  </span>
                  {targetPublicShared ? (
                    <Badge tone="ok">{labelFor("公开只读已开启")}</Badge>
                  ) : (
                    <Badge tone="neutral">{copy('未对外公开','尚未對外公開','Public access off')}</Badge>
                  )}
                </div>

                {targetPublicShared && <a className="block text-xs text-accent" href={shareLinkUrl}
                  target="_blank" rel="noreferrer">
                  {targetOwned ? labelFor("预览公开画布") : labelFor("预览公开画布 · 持链接者可查看，登录后可克隆")}
                </a>}
                {targetOwned && (
                  <div className="flex items-center justify-between gap-3 rounded-[12px] border border-line bg-panel p-3.5">
                    <div className="flex min-w-0 items-start gap-3">
                      <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-[8px] border border-line bg-control text-fg-muted">
                        <Globe className="h-4 w-4" />
                      </span>
                      <div className="min-w-0">
                        <div className="text-[13px] font-semibold text-fg">{labelFor("开启公开只读分享")}</div>
                        <p className="mt-0.5 text-[12px] leading-relaxed text-fg-muted">
                          {targetPublicShared
                            ? labelFor("持链接者可查看，登录后可克隆。关闭后停止新访问，已有副本保留。")
                            : labelFor("开启后，持链接者可查看，登录后可克隆。")}
                        </p>
                      </div>
                    </div>
                    <Switch
                      checked={targetPublicShared}
                      disabled={togglingSharePublic}
                      onChange={(next) =>
                        void handleToggleWorkspaceCanvasShare(targetShareCanvas, next)
                      }
                      ariaLabel={labelFor("开启公开只读分享")}
                    />
                  </div>
                )}

                <div className="space-y-1.5">
                  <div className="flex items-center gap-2 rounded-[10px] border border-line bg-control py-1.5 pr-1.5 pl-3">
                    <Link2 className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                    <span className="flex-1 truncate font-mono text-[12px] text-fg-muted">
                      {targetPublicShared ? shareLinkUrl : copy('公开分享已关闭', '公開分享已關閉', 'Public sharing is off')}
                    </span>
                    <Button
                      variant="primary"
                      size="sm"
                      disabled={!targetPublicShared || togglingSharePublic}
                      icon={
                        shareUrlCopied ? (
                          <Check className="h-3.5 w-3.5" />
                        ) : (
                          <Copy className="h-3.5 w-3.5" />
                        )
                      }
                      onClick={() => void handleCopyWorkspaceShareLink(targetShareCanvas)}
                    >
                      {shareUrlCopied ? labelFor("已复制链接") : labelFor("复制分享链接")}
                    </Button>
                  </div>
                </div>
              </div>
            )}
          </Dialog>
        );
      })()}

      {/* Team Members & Invite Code Dialog */}
      <TeamMembersModal
        open={teamModalMode !== null}
        initialMode={teamModalMode ?? 'manage'}
        team={activeTeam}
        onClose={() => setTeamModalMode(null)}
        onChanged={() => {
          void loadTeams();
          void loadWorkspaceData();
        }}
      />
    </div>
  );
}
