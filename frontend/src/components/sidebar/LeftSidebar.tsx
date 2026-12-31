import { shortcut } from '@/lib/canvasShortcuts';
import { canTransferCanvas } from '@/lib/canvasTransfer';
import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  Check,
  ChevronDown,
  Layers,
  LayoutGrid,
  Lock,
  MoreVertical,
  PanelLeftClose,
  Pencil,
  Plus,
  Search,
  Trash2,
  Users,
} from 'lucide-react';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import { LumenLogo } from '@/components/common/LumenLogo';
import { useRequestEditModalStore } from '@/components/common/RequestEditPermissionModal';
import { IconButton, Kbd } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { batchCanvasesApi, deleteCanvasApi, fetchFolders, updateCanvasApi } from '@/lib/api';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { CanvasSummary, FolderItem } from '@/types/canvas';

function InlineRenameInput({
  value,
  onChange,
  onCommit,
  onCancel,
  placeholder,
  className,
}: {
  value: string;
  onChange: (next: string) => void;
  onCommit: (finalValue: string) => void;
  onCancel: () => void;
  placeholder?: string;
  className: string;
}) {
  const inputRef = useRef<HTMLInputElement | null>(null);
  const openedAtRef = useRef<number>(performance.now());
  const doneRef = useRef(false);

  useEscapeLayer(
    true,
    () => {
      if (doneRef.current) return false;
      doneRef.current = true;
      onCancel();
      return true;
    },
    LAYERS.INLINE_POPOVER + 2,
  );

  useEffect(() => {
    openedAtRef.current = performance.now();
    const raf = window.requestAnimationFrame(() => {
      const el = inputRef.current;
      if (el) {
        el.focus({ preventScroll: true });
        el.select();
      }
    });
    return () => window.cancelAnimationFrame(raf);
  }, []);

  return (
    <input
      ref={inputRef}
      type="text"
      value={value}
      placeholder={placeholder}
      onChange={(e) => onChange(e.target.value)}
      onClick={(e) => e.stopPropagation()}
      onDoubleClick={(e) => e.stopPropagation()}
      onPointerDown={(e) => e.stopPropagation()}
      onBlur={(e) => {
        if (doneRef.current) return;
        if (performance.now() - openedAtRef.current < 180) {
          window.requestAnimationFrame(() => {
            const el = inputRef.current;
            if (el && !doneRef.current) {
              el.focus({ preventScroll: true });
              el.select();
            }
          });
          return;
        }
        doneRef.current = true;
        onCommit(e.currentTarget.value);
      }}
      onKeyDown={(e) => {
        e.stopPropagation();
        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
        if (e.key === 'Enter') {
          e.preventDefault();
          if (doneRef.current) return;
          doneRef.current = true;
          onCommit(e.currentTarget.value);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          if (doneRef.current) return;
          doneRef.current = true;
          onCancel();
        }
      }}
      className={className}
    />
  );
}

interface CanvasMenuState {
  canvas: CanvasSummary;
  canEdit: boolean;
  isOwner: boolean;
  pendingReqId: string | null;
  top: number;
  left: number;
}

export function LeftSidebar({
  forceCollapsed = false,
  willCollapse = false,
  isResizing = false,
}: {
  forceCollapsed?: boolean;
  willCollapse?: boolean;
  isResizing?: boolean;
}) {
  const canvases = useCanvasStore((s) => s.canvases);
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const activeSpaceType = useCanvasStore((s) => s.activeSpaceType);
  const activeFolderId = useCanvasStore((s) => s.activeFolderId);
  const activeFolderName = useCanvasStore((s) => s.activeFolderName);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const activeFolderCanEdit = useCanvasStore((s) => s.activeFolderCanEdit);
  const activeFolderAccessRole = useCanvasStore((s) => s.activeFolderAccessRole);
  const activeCanvasAccessRole = useCanvasStore((s) => s.activeCanvasAccessRole);
  const activeCanvasOwnerName = useCanvasStore((s) => s.activeCanvasOwnerName);
  const activeCanvasPendingRequestId = useCanvasStore((s) => s.activeCanvasPendingRequestId);

  const selectCanvas = useCanvasStore((s) => s.selectCanvas);
  const switchToProject = useCanvasStore((s) => s.switchToProject);
  const createProjectAndOpenCanvas = useCanvasStore((s) => s.createProjectAndOpenCanvas);
  const createSiblingCanvasInCurrentScope = useCanvasStore(
    (s) => s.createSiblingCanvasInCurrentScope,
  );
  const renameCurrentHeaderEntity = useCanvasStore((s) => s.renameCurrentHeaderEntity);
  const loadScopedCanvases = useCanvasStore((s) => s.loadScopedCanvases);
  const enterWorkspace = useCanvasStore((s) => s.enterWorkspace);

  const openRequestEditModal = useRequestEditModalStore((s) => s.openRequestEditModal);

  const sidebarCollapsed = useRuntimeStore((s) => forceCollapsed || s.sidebarCollapsed);
  const sidebarWidth = useRuntimeStore((s) => s.sidebarWidth);
  const setSidebarCollapsed = useRuntimeStore((s) => s.setSidebarCollapsed);
  const setSearchModalOpen = useRuntimeStore((s) => s.setSearchModalOpen);
  const setAssetDrawerOpen = useRuntimeStore((s) => s.setAssetDrawerOpen);
  const openLibraryDrawer = useRuntimeStore((s) => s.openLibraryDrawer);
  const assetDrawerOpen = useRuntimeStore((s) => s.assetDrawerOpen);
  const libraryTab = useRuntimeStore((s) => s.libraryTab);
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

  const user = useAuthStore((s) => s.user);
  const activeTeamId = useTeamStore((s) => s.activeTeamId);

  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);
  const { locale, t } = useI18n();
  const isDark = resolvedTheme === 'dark';

  const [topSwitcherOpen, setTopSwitcherOpen] = useState(false);
  const [topSwitcherPos, setTopSwitcherPos] = useState<{ top: number; left: number }>({
    top: 48,
    left: 12,
  });
  const [topSwitcherSearch, setTopSwitcherSearch] = useState('');
  const [projectsList, setProjectsList] = useState<FolderItem[]>([]);
  const [headerRenaming, setHeaderRenaming] = useState(false);
  const [headerRenameText, setHeaderRenameText] = useState('');

  const leftSlotRef = useRef<HTMLDivElement | null>(null);
  const switcherBtnRef = useRef<HTMLButtonElement | null>(null);
  const switcherPanelRef = useRef<HTMLDivElement | null>(null);
  const headerClickTimerRef = useRef<number | null>(null);

  const [menuCanvas, setMenuCanvas] = useState<CanvasMenuState | null>(null);
  const [renamingCanvasId, setRenamingCanvasId] = useState<string | null>(null);
  const [renameText, setRenameText] = useState('');
  const [pendingConfirm, setPendingConfirm] = useState<{
    kind: 'delete_canvas' | 'move_canvas_space';
    id: string;
    title: string;
    space?: string;
    teamId?: string;
  } | null>(null);
  const teams = useTeamStore((s) => s.teams);
  const moveTeam = teams.find((t) => t.id === activeTeamId) ?? teams.find((t) => t.is_default) ?? teams[0];
  const moveReady = Boolean(pendingConfirm?.title.trim() && moveTeam && moveTeam.id === pendingConfirm.teamId &&
    pendingConfirm.space === activeSpaceType &&
    canvases.some((c) => c.id === pendingConfirm.id && c.title === pendingConfirm.title &&
      canTransferCanvas(activeSpaceType, c.owner_id, user?.id)));

  const activeCanvas = canvases.find((c) => c.id === activeCanvasId);
  const isProjectMode = Boolean(activeFolderId);
  const canRenameHeader = isProjectMode
    ? activeFolderAccessRole === 'owner'
    : canEditActiveCanvas;
  const headerEntityTitle = isProjectMode
    ? activeFolderName || t.workspace.untitledFolder
    : activeCanvas?.title || t.workspace.untitledCanvas;

  useEffect(() => {
    return () => {
      if (headerClickTimerRef.current !== null) {
        window.clearTimeout(headerClickTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (sidebarCollapsed) {
      setTopSwitcherOpen(false);
      setMenuCanvas(null);
      setHeaderRenaming(false);
      const activeEl = document.activeElement;
      if (
        activeEl instanceof HTMLElement &&
        leftSlotRef.current &&
        leftSlotRef.current.contains(activeEl)
      ) {
        activeEl.blur();
      }
    }
  }, [sidebarCollapsed]);

  useEffect(() => {
    if (!canEditActiveCanvas) {
      setRenamingCanvasId(null);
      setMenuCanvas(null);
    }
    if (!canRenameHeader) {
      setHeaderRenaming(false);
    }
  }, [canEditActiveCanvas, canRenameHeader]);

  useEffect(() => {
    if (!topSwitcherOpen) return;
    let cancelled = false;
    fetchFolders(activeSpaceType, activeTeamId)
      .then((list) => {
        if (!cancelled) setProjectsList(list);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [topSwitcherOpen, activeSpaceType, activeTeamId, activeFolderName]);

  useEffect(() => {
    if (hasBlockingOverlay) {
      setTopSwitcherOpen(false);
      setMenuCanvas(null);
    }
  }, [hasBlockingOverlay]);

  useEscapeLayer(
    topSwitcherOpen,
    () => {
      setTopSwitcherOpen(false);
      return true;
    },
    LAYERS.CONTEXT_PORTAL,
  );

  useEscapeLayer(
    Boolean(menuCanvas),
    () => {
      setMenuCanvas(null);
      return true;
    },
    LAYERS.CONTEXT_PORTAL,
  );

  useEffect(() => {
    if (!topSwitcherOpen && !menuCanvas) return;

    const onPointerDown = (e: PointerEvent) => {
      const target = e.target as HTMLElement | null;
      if (topSwitcherOpen) {
        const insideTrigger = Boolean(target && switcherBtnRef.current?.contains(target));
        const insidePanel = Boolean(target && switcherPanelRef.current?.contains(target));
        if (!insideTrigger && !insidePanel) {
          setTopSwitcherOpen(false);
        }
      }
      if (menuCanvas && !target?.closest('[data-sidebar-canvas-menu="true"]')) {
        setMenuCanvas(null);
      }
    };

    const onScrollOrResize = (e: Event) => {
      if (menuCanvas) {
        setMenuCanvas(null);
      }
      if (topSwitcherOpen && switcherBtnRef.current) {
        // Ignore scroll inside the switcher list itself
        if (
          e.type === 'scroll' &&
          e.target instanceof Node &&
          switcherPanelRef.current?.contains(e.target)
        ) {
          return;
        }
        const rect = switcherBtnRef.current.getBoundingClientRect();
        setTopSwitcherPos({
          top: Math.round(rect.bottom + 6),
          left: Math.max(8, Math.round(rect.left)),
        });
      }
    };

    window.addEventListener('pointerdown', onPointerDown, true);
    window.addEventListener('scroll', onScrollOrResize, true);
    window.addEventListener('resize', onScrollOrResize);
    return () => {
      window.removeEventListener('pointerdown', onPointerDown, true);
      window.removeEventListener('scroll', onScrollOrResize, true);
      window.removeEventListener('resize', onScrollOrResize);
    };
  }, [topSwitcherOpen, menuCanvas]);

  const commitHeaderRename = async (finalValue: string) => {
    const clean = finalValue.trim();
    setHeaderRenaming(false);
    if (!clean || clean === headerEntityTitle) return;
    try {
      await renameCurrentHeaderEntity(clean);
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '重命名失败', 'warning');
    }
  };

  const handleRenameSubmit = async (cid: string, finalValue: string) => {
    const clean = finalValue.trim();
    setRenamingCanvasId(null);
    if (!clean) return;
    try {
      await updateCanvasApi(cid, { title: clean });
      await loadScopedCanvases(activeSpaceType, activeFolderId);
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '重命名画布失败', 'warning');
    }
  };

  const handleMoveCanvasToTeam = async (cid: string) => {
    setMenuCanvas(null);
    const current = canvases.find((c) => c.id === cid);
    if (!current || !canTransferCanvas(activeSpaceType, current.owner_id, user?.id)) return;
    const nextSpace = activeSpaceType === 'personal' ? 'team' : 'personal';
    if (!moveReady || !moveTeam || pendingConfirm?.id !== cid) return;
    const targetTeamId = nextSpace === 'team' ? moveTeam.id : null;
    try {
      await batchCanvasesApi({
        canvas_ids: [cid],
        action: 'move_to_space',
        target_space_type: nextSpace,
        target_team_id: targetTeamId,
        source_team_id: activeSpaceType === 'team' ? moveTeam.id : null,
        expected_titles: { [cid]: pendingConfirm.title },
      });
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '移动画布失败', 'warning');
      return;
    }
    try {
      if (activeFolderId === null) {
        if (useCanvasStore.getState().activeCanvasId === cid) {
          await useCanvasStore.getState().openCanvasInWorkspace(cid);
        } else {
          await loadScopedCanvases(activeSpaceType, activeFolderId);
        }
      } else {
        const list = await loadScopedCanvases(activeSpaceType, activeFolderId);
        if (useCanvasStore.getState().activeCanvasId === cid) {
          if (list.length > 0) {
            await selectCanvas(list[0].id);
          } else {
            enterWorkspace();
          }
        }
      }
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '刷新画布列表失败', 'warning');
    }
  };

  const handleDeleteCanvas = async (cid: string) => {
    setMenuCanvas(null);
    try {
      await deleteCanvasApi(cid);
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '删除画布失败', 'warning');
      return;
    }
    try {
      const list = await loadScopedCanvases(activeSpaceType, activeFolderId);
      if (useCanvasStore.getState().activeCanvasId === cid) {
        if (list.length > 0) {
          await selectCanvas(list[0].id);
        } else {
          enterWorkspace();
        }
      }
    } catch (err) {
      useRuntimeStore
        .getState()
        .showToast(err instanceof Error ? err.message : '刷新画布列表失败', 'warning');
    }
  };

  const handleOpenProjectSwitcher = () => {
    if (!topSwitcherOpen && switcherBtnRef.current) {
      const rect = switcherBtnRef.current.getBoundingClientRect();
      setTopSwitcherPos({
        top: Math.round(rect.bottom + 6),
        left: Math.max(8, Math.round(rect.left)),
      });
    }
    setTopSwitcherOpen((v) => !v);
  };

  const filteredProjects = projectsList.filter((p) =>
    !topSwitcherSearch.trim()
      ? true
      : p.name.toLowerCase().includes(topSwitcherSearch.trim().toLowerCase()),
  );

  const canCreateCanvasInScope = activeFolderId
    ? activeFolderCanEdit
    : activeCanvasAccessRole === 'owner';

  const isAssetsDrawerActive = assetDrawerOpen && libraryTab === 'assets';
  const backToWorkspaceLabel =
    locale === 'en' ? 'Back to Workspace' : locale === 'zh-TW' ? '返回工作空間' : '返回工作空间';

  return (
    <div
      ref={leftSlotRef}
      inert={sidebarCollapsed || undefined}
      aria-hidden={sidebarCollapsed}
      style={{
        width: sidebarCollapsed ? 0 : sidebarWidth,
        zIndex: LAYERS.DOCK_DRAWER,
        contain: sidebarCollapsed ? 'layout paint' : undefined,
      }}
      className={`h-full shrink-0 overflow-hidden bg-sidebar text-fg ${
        sidebarCollapsed ? 'pointer-events-none border-r-0' : 'border-r border-line'
      } ${
        isResizing
          ? 'transition-none'
          : 'transition-[width] duration-[180ms] ease-[var(--ease-out-smooth)]'
      }`}
    >
      <aside
        id="canvas-sidebar"
        style={{ width: sidebarWidth }}
        className={`flex h-full shrink-0 flex-col bg-sidebar text-label text-fg select-none transition-opacity duration-150 ${
          willCollapse ? 'opacity-45' : 'opacity-100'
        }`}
      >
        {/* Header: Logo + Project/Canvas Switcher + Collapse Button */}
        <div className="flex min-h-[56px] shrink-0 items-center justify-between gap-1.5 border-b border-line px-3">
          <div className="flex min-w-0 flex-1 items-center gap-1.5">
            <button
              type="button"
              onClick={() => {
                setTopSwitcherOpen(false);
                enterWorkspace({
                  space: activeSpaceType,
                  folder: activeFolderId
                    ? { id: activeFolderId, name: activeFolderName || '' }
                    : null,
                });
              }}
              title={t.nav.workspace}
              aria-label={t.nav.workspace}
              className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] transition-colors hover:bg-hover cursor-pointer"
            >
              <LumenLogo size={18} tone={isDark ? 'light' : 'dark'} animateOnBoot />
            </button>

            <div className="min-w-0 flex-1">
              {headerRenaming ? (
                <InlineRenameInput
                  value={headerRenameText}
                  onChange={setHeaderRenameText}
                  onCommit={(val) => void commitHeaderRename(val)}
                  onCancel={() => setHeaderRenaming(false)}
                  placeholder={isProjectMode ? '项目名称' : '画布名称'}
                  className="h-7 w-full rounded-[6px] border border-accent bg-panel px-2 text-[13px] font-semibold text-fg outline-none"
                />
              ) : (
                <button
                  ref={switcherBtnRef}
                  type="button"
                  onClick={() => {
                    if (headerClickTimerRef.current !== null) {
                      window.clearTimeout(headerClickTimerRef.current);
                    }
                    headerClickTimerRef.current = window.setTimeout(() => {
                      headerClickTimerRef.current = null;
                      handleOpenProjectSwitcher();
                    }, 180);
                  }}
                  onDoubleClick={(e) => {
                    e.stopPropagation();
                    if (!canRenameHeader) return;
                    if (headerClickTimerRef.current !== null) {
                      window.clearTimeout(headerClickTimerRef.current);
                      headerClickTimerRef.current = null;
                    }
                    setTopSwitcherOpen(false);
                    setHeaderRenameText(headerEntityTitle);
                    setHeaderRenaming(true);
                  }}
                  title={
                    isProjectMode
                      ? activeFolderAccessRole === 'owner'
                        ? '单击切换项目 · 双击重命名项目'
                        : activeFolderCanEdit
                          ? '单击切换项目（仅项目创建者可重命名）'
                          : '单击切换项目（只读）'
                      : canEditActiveCanvas
                        ? '单击切换或新建项目 · 双击重命名画布'
                        : '单击切换或新建项目（当前画布只读）'
                  }
                  className="flex h-7 max-w-full items-center gap-1 rounded-[8px] px-1.5 text-left text-[13px] font-semibold text-fg transition-colors hover:bg-hover cursor-pointer"
                >
                  <span className="truncate">{headerEntityTitle}</span>
                  <ChevronDown className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                </button>
              )}
            </div>
          </div>

          <IconButton
            size="sm"
            onClick={() => setSidebarCollapsed(true)}
            title={shortcut('收起侧边栏 (Ctrl+\\)')}
            aria-label="收起侧边栏"
          >
            <PanelLeftClose className="h-4 w-4" />
          </IconButton>
        </div>

        {/* Quick Search Row */}
        <div className="px-2 pt-2.5">
          <button
            type="button"
            onClick={() => setSearchModalOpen(true)}
            className="flex h-8 w-full items-center gap-2 rounded-[8px] px-2.5 text-left text-[13px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
          >
            <Search className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
            <span className="flex-1 truncate">{t.canvas.search}</span>
            <Kbd>{shortcut('Ctrl K')}</Kbd>
          </button>
        </div>

        {/* Scoped Canvas List */}
        <div className="mt-3.5 flex min-h-0 flex-1 flex-col">
          <div className="mb-1 flex h-6 items-center justify-between px-3">
            <span className="truncate text-caption font-medium text-fg-muted">
              {t.canvas.canvasesSection}
            </span>
            {canCreateCanvasInScope && (
              <IconButton
                size="xs"
                onClick={() =>
                  void createSiblingCanvasInCurrentScope().catch((err) => {
                    useRuntimeStore
                      .getState()
                      .showToast(err instanceof Error ? err.message : '新建画布失败', 'warning');
                  })
                }
                title="新建画布"
                aria-label="新建画布"
              >
                <Plus className="h-3.5 w-3.5" />
              </IconButton>
            )}
          </div>

          <div className="flex-1 space-y-0.5 overflow-y-auto px-2 py-0.5">
            {canvases.map((canvas) => {
              const isActive = canvas.id === activeCanvasId;
              const canvasCanEdit = isActive ? canEditActiveCanvas : canvas.can_edit !== false;
              const canvasIsOwner = isActive
                ? activeCanvasAccessRole === 'owner'
                : canvas.access_role
                  ? canvas.access_role === 'owner'
                  : !canvas.owner_id || canvas.owner_id === user?.id;
              const canvasPendingReqId = isActive
                ? activeCanvasPendingRequestId
                : (canvas.pending_request_id ?? null);
              const isMenuOpen = menuCanvas?.canvas.id === canvas.id;

              return (
                <div
                  key={canvas.id}
                  className={`group/cvs flex h-[38px] items-center gap-2 rounded-[10px] pr-1 pl-2.5 transition-colors ${
                    isActive
                      ? 'bg-chosen font-semibold text-accent'
                      : 'text-fg-muted hover:bg-control/75 hover:text-fg'
                  }`}
                >
                  <span
                    className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                      isActive ? 'bg-accent' : 'bg-fg-faint/60'
                    }`}
                  />

                  {renamingCanvasId === canvas.id ? (
                    <InlineRenameInput
                      value={renameText}
                      onChange={setRenameText}
                      onCommit={(val) => void handleRenameSubmit(canvas.id, val)}
                      onCancel={() => setRenamingCanvasId(null)}
                      className="h-6 min-w-0 flex-1 rounded-[6px] border border-accent bg-panel px-2 text-[13px] font-normal text-fg outline-none"
                    />
                  ) : (
                    <button
                      type="button"
                      onClick={() =>
                        void selectCanvas(canvas.id).catch((err) => {
                          useRuntimeStore
                            .getState()
                            .showToast(
                              err instanceof Error ? err.message : '打开画布失败',
                              'warning',
                            );
                        })
                      }
                      onDoubleClick={(e) => {
                        e.stopPropagation();
                        if (!canvasCanEdit) return;
                        setRenameText(canvas.title);
                        setRenamingCanvasId(canvas.id);
                      }}
                      className="flex h-full min-w-0 flex-1 items-center gap-1.5 text-left text-[13px] cursor-pointer"
                    >
                      <span className="truncate">{canvas.title}</span>
                      {!canvasCanEdit && (
                        <Lock className="h-3 w-3 shrink-0 text-fg-faint" />
                      )}
                    </button>
                  )}

                  {renamingCanvasId !== canvas.id && (
                    <button
                      type="button"
                      data-sidebar-canvas-menu="true"
                      title="画布操作"
                      aria-label="画布操作"
                      onClick={(e) => {
                        e.stopPropagation();
                        if (isMenuOpen) {
                          setMenuCanvas(null);
                          return;
                        }
                        const rect = e.currentTarget.getBoundingClientRect();
                        setMenuCanvas({
                          canvas,
                          canEdit: canvasCanEdit,
                          isOwner: canvasIsOwner,
                          pendingReqId: canvasPendingReqId,
                          top: Math.min(window.innerHeight - 160, Math.round(rect.bottom + 4)),
                          left: Math.min(
                            window.innerWidth - 196,
                            Math.max(8, Math.round(rect.right - 180)),
                          ),
                        });
                      }}
                      className={`flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] text-fg-faint hover:bg-panel hover:text-fg cursor-pointer ${
                        isActive || isMenuOpen
                          ? 'opacity-100'
                          : 'pointer-events-none opacity-0 group-hover/cvs:pointer-events-auto group-hover/cvs:opacity-100 group-focus-within/cvs:pointer-events-auto group-focus-within/cvs:opacity-100'
                      }`}
                    >
                      <MoreVertical className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        </div>

        {/* Bottom Footer: Asset Library (L) & Back to Workspace */}
        <div className="space-y-0.5 border-t border-line p-2">
          <button
            type="button"
            data-library-trigger="true"
            onClick={() => {
              if (libraryTab !== 'assets') {
                openLibraryDrawer(true, 'assets');
              } else {
                setAssetDrawerOpen((v) => !v);
              }
            }}
            className={`flex h-8 w-full items-center gap-2 rounded-[8px] px-2.5 text-left text-[13px] transition-colors cursor-pointer ${
              isAssetsDrawerActive
                ? 'bg-chosen font-semibold text-accent'
                : 'text-fg-muted hover:bg-control hover:text-fg'
            }`}
          >
            <Layers className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
            <span className="flex-1 truncate">{t.canvas.assets}</span>
            <Kbd>L</Kbd>
          </button>

          <button
            type="button"
            title={t.nav.workspace}
            onClick={() =>
              enterWorkspace({
                space: activeSpaceType,
                folder: activeFolderId
                  ? { id: activeFolderId, name: activeFolderName || '' }
                  : null,
              })
            }
            className="flex h-8 w-full items-center gap-2 rounded-[8px] px-2.5 text-left text-[13px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
          >
            <LayoutGrid className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
            <span className="truncate">{backToWorkspaceLabel}</span>
          </button>
        </div>
      </aside>

      {/* Project Switcher Portal Popover */}
      {topSwitcherOpen &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={switcherPanelRef}
            style={{
              top: topSwitcherPos.top,
              left: topSwitcherPos.left,
              zIndex: LAYERS.CONTEXT_PORTAL,
            }}
            className="lumen-anim-popover-tl fixed w-60 rounded-[12px] border border-line-strong bg-elevated p-2 text-[13px] text-fg shadow-lm-lg select-none"
          >
            <div className="mb-1.5 flex h-8 items-center gap-1.5 rounded-[8px] border border-line bg-control px-2.5 text-[12px]">
              <Search className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
              <input
                type="text"
                autoFocus
                value={topSwitcherSearch}
                onChange={(e) => setTopSwitcherSearch(e.target.value)}
                placeholder="搜索项目…"
                className="flex-1 bg-transparent text-[12px] text-fg outline-none placeholder:text-fg-faint"
              />
            </div>

            <div className="max-h-48 space-y-0.5 overflow-y-auto">
              {filteredProjects.length === 0 ? (
                <div className="px-2.5 py-3 text-center text-[12px] text-fg-faint">
                  {topSwitcherSearch.trim() ? '未找到匹配的项目' : '暂无项目'}
                </div>
              ) : (
                filteredProjects.map((proj) => {
                  const selected = proj.id === activeFolderId;
                  return (
                    <button
                      key={proj.id}
                      type="button"
                      onClick={() => {
                        setTopSwitcherOpen(false);
                        setTopSwitcherSearch('');
                        void switchToProject({
                          id: proj.id,
                          name: proj.name,
                          can_edit: proj.can_edit,
                        }).catch((err) => {
                          useRuntimeStore
                            .getState()
                            .showToast(
                              err instanceof Error ? err.message : '切换项目失败',
                              'warning',
                            );
                        });
                      }}
                      className={`flex h-8 w-full items-center justify-between gap-2 rounded-[8px] px-2.5 text-left text-[12px] transition-colors cursor-pointer ${
                        selected
                          ? 'bg-control font-semibold text-fg'
                          : 'text-fg-muted hover:bg-hover hover:text-fg'
                      }`}
                    >
                      <span className="truncate">{proj.name}</span>
                      {selected && <Check className="h-3.5 w-3.5 shrink-0 text-accent" />}
                    </button>
                  );
                })
              )}
            </div>

            <div className="my-1.5 h-px bg-line" />
            <button
              type="button"
              onClick={() => {
                setTopSwitcherOpen(false);
                setTopSwitcherSearch('');
                void createProjectAndOpenCanvas().catch((err) => {
                  useRuntimeStore
                    .getState()
                    .showToast(err instanceof Error ? err.message : '新建项目失败', 'warning');
                });
              }}
              className="flex h-8 w-full items-center gap-1.5 rounded-[8px] px-2.5 text-[12px] font-medium text-accent transition-colors hover:bg-accent-soft cursor-pointer"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新建项目</span>
            </button>
          </div>,
          document.body,
        )}

      {/* Canvas Item Context Menu Portal */}
      {menuCanvas &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            data-sidebar-canvas-menu="true"
            style={{
              top: menuCanvas.top,
              left: menuCanvas.left,
              zIndex: LAYERS.CONTEXT_PORTAL,
            }}
            className="lumen-anim-popover-tr fixed w-[180px] rounded-[12px] border border-line-strong bg-elevated p-1.5 text-[13px] text-fg shadow-lm-lg select-none"
          >
            {!menuCanvas.canEdit ? (
              menuCanvas.pendingReqId ? (
                <div className="flex h-8 items-center gap-2 rounded-[8px] px-2.5 text-[12px] font-medium text-warn">
                  <Lock className="h-3.5 w-3.5 shrink-0" />
                  <span>审批中…</span>
                </div>
              ) : (
                <button
                  type="button"
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => {
                    const target = menuCanvas.canvas;
                    setMenuCanvas(null);
                    openRequestEditModal({
                      resourceType: 'canvas',
                      resourceId: target.id,
                      resourceTitle: target.title,
                      folderId: target.folder_id ?? activeFolderId,
                      folderName: activeFolderName,
                      ownerName: target.owner_name || activeCanvasOwnerName,
                    });
                  }}
                  className="flex h-8 w-full items-center gap-2 rounded-[8px] px-2.5 text-left text-[13px] text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <Lock className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                  <span>申请编辑权限</span>
                </button>
              )
            ) : (
              <>
                <button
                  type="button"
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => {
                    const target = menuCanvas.canvas;
                    setMenuCanvas(null);
                    setRenameText(target.title);
                    setRenamingCanvasId(target.id);
                  }}
                  className="flex h-8 w-full items-center gap-2 rounded-[8px] px-2.5 text-left text-[13px] text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <Pencil className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                  <span>重命名</span>
                </button>

                {menuCanvas.isOwner && (
                  <>
                    {canTransferCanvas(activeSpaceType, menuCanvas.canvas.owner_id, user?.id) && (
                    <button
                      type="button"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => {
                        const target = menuCanvas.canvas;
                        setMenuCanvas(null);
                        if (!moveTeam) {
                          void useTeamStore.getState().loadTeams().then((results) => {
                            useRuntimeStore.getState().showToast(results.length ? '已加载团队，请重新选择转移' : '当前暂无可用团队空间', 'info');
                          }).catch(() => useRuntimeStore.getState().showToast('加载团队空间失败', 'warning'));
                          return;
                        }
                        setPendingConfirm({
                          kind: 'move_canvas_space',
                          space: activeSpaceType,
                          teamId: moveTeam.id,
                          id: target.id,
                          title: target.title,
                        });
                      }}
                      className="flex h-8 w-full items-center gap-2 rounded-[8px] px-2.5 text-left text-[13px] text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                    >
                      <Users className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                      <span>{activeSpaceType === 'personal' ? '移至团队空间' : '移回个人空间'}</span>
                    </button>
                    )}

                    <div className="my-1 h-px bg-line" />

                    <button
                      type="button"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => {
                        const target = menuCanvas.canvas;
                        setMenuCanvas(null);
                        setPendingConfirm({
                          kind: 'delete_canvas',
                          id: target.id,
                          title: target.title,
                        });
                      }}
                      className="flex h-8 w-full items-center gap-2 rounded-[8px] px-2.5 text-left text-[13px] text-danger transition-colors hover:bg-danger/12 cursor-pointer"
                    >
                      <Trash2 className="h-3.5 w-3.5 shrink-0" />
                      <span>删除</span>
                    </button>
                  </>
                )}
              </>
            )}
          </div>,
          document.body,
        )}

      <ConfirmDialogModal
        open={Boolean(pendingConfirm)}
        confirmDisabled={pendingConfirm?.kind === 'move_canvas_space' && !moveReady}
        danger={pendingConfirm?.kind !== 'move_canvas_space'}
        confirmLabel={pendingConfirm?.kind === 'move_canvas_space' ? '确认转移' : '确认删除'}
        title={
          pendingConfirm?.kind === 'move_canvas_space'
            ? activeSpaceType === 'personal'
              ? '转移至团队空间'
              : '转移至个人空间'
            : '删除画布'
        }
        description={
          pendingConfirm?.kind === 'move_canvas_space' && !moveReady
            ? '画布或团队信息已变化，请刷新后重新选择。'
            : pendingConfirm?.kind === 'move_canvas_space'
            ? activeSpaceType === 'personal'
              ? `确定要将画布「${pendingConfirm.title}」转移至团队空间「${moveTeam?.name}」吗？转移后画布将移出当前个人项目，团队成员可查看，未获编辑权限的成员需申请并获批准后才能编辑。`
              : `确定要将画布「${pendingConfirm.title}」转移至个人空间吗？转移后其他团队成员将无法继续访问该画布。`
            : `确定要删除画布「${pendingConfirm?.title ?? ''}」吗？画布内的所有节点、连线与对话都将被永久删除，无法恢复。`
        }
        onCancel={() => setPendingConfirm(null)}
        onConfirm={() => {
          const target = pendingConfirm;
          setPendingConfirm(null);
          if (!target) return;
          if (target.kind === 'move_canvas_space') {
            void handleMoveCanvasToTeam(target.id);
          } else {
            void handleDeleteCanvas(target.id);
          }
        }}
      />
    </div>
  );
}
