import { useEffect, useRef, useState } from 'react';
import '@/styles/canvas-flow.css';
import { Check, ChevronDown, PanelLeftOpen, Plus, Search } from 'lucide-react';
import { fetchFolders } from '@/api';
import { InfiniteCanvas } from '@/components/canvas/InfiniteCanvas';
import { MainChatDrawer } from '@/components/chat/MainChatDrawer';
import { ErrorBoundary } from '@/components/common/ErrorBoundary';
import { LumenLogo } from '@/components/common/LumenLogo';
import { LeftSidebar } from '@/components/sidebar/LeftSidebar';
import { IconButton } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { abortAllWavesForCanvas } from '@/lib/groupWaveManager';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import {
  clampPanelWidthsToViewport,
  flushPersistPanelWidths,
  getDefaultReceptionWidth,
  getDefaultSidebarWidth,
  RECEPTION_COLLAPSE_AT,
  RECEPTION_MAX_WIDTH,
  RECEPTION_MIN_WIDTH,
  SIDEBAR_COLLAPSE_AT,
  SIDEBAR_MAX_WIDTH,
  SIDEBAR_MIN_WIDTH,
  useRuntimeStore,
} from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { FolderItem } from '@/types/canvas';

/**
 * Top-left Collapsed Navigation Bar — rendered strictly when `sidebarCollapsed === true`
 * (completely decoupled from `receptionOpen`, with zero hover-morph or floating peek drawer).
 */
function CollapsedTopNavBar() {
  const activeSpaceType = useCanvasStore((s) => s.activeSpaceType);
  const activeFolderId = useCanvasStore((s) => s.activeFolderId);
  const activeFolderName = useCanvasStore((s) => s.activeFolderName);
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canvases = useCanvasStore((s) => s.canvases);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const activeFolderCanEdit = useCanvasStore((s) => s.activeFolderCanEdit);
  const activeFolderAccessRole = useCanvasStore((s) => s.activeFolderAccessRole);
  const enterWorkspace = useCanvasStore((s) => s.enterWorkspace);
  const switchToProject = useCanvasStore((s) => s.switchToProject);
  const createProjectAndOpenCanvas = useCanvasStore((s) => s.createProjectAndOpenCanvas);
  const renameCurrentHeaderEntity = useCanvasStore((s) => s.renameCurrentHeaderEntity);

  const sidebarCollapsed = useRuntimeStore((s) => s.sidebarCollapsed);
  const setSidebarCollapsed = useRuntimeStore((s) => s.setSidebarCollapsed);
  const activeTeamId = useTeamStore((s) => s.activeTeamId);

  const resolvedTheme = usePreferencesStore((s) => s.resolvedTheme);
  const { t } = useI18n();
  const isDark = resolvedTheme === 'dark';

  const [projMenuOpen, setProjMenuOpen] = useState(false);
  const [projSearch, setProjSearch] = useState('');
  const [projectsList, setProjectsList] = useState<FolderItem[]>([]);
  const [renaming, setRenaming] = useState(false);
  const [renameText, setRenameText] = useState('');
  const renameDoneRef = useRef(false);
  const titleClickTimerRef = useRef<number | null>(null);
  const barRef = useRef<HTMLDivElement | null>(null);

  const activeCanvas = canvases.find((c) => c.id === activeCanvasId);
  const isProjectMode = Boolean(activeFolderId);
  const canRenameHeader = isProjectMode
    ? activeFolderAccessRole === 'owner'
    : canEditActiveCanvas;
  const headerEntityTitle = isProjectMode
    ? activeFolderName || t.workspace.untitledFolder
    : activeCanvas?.title || t.workspace.untitledCanvas;

  useEffect(() => {
    if (!sidebarCollapsed) {
      setProjMenuOpen(false);
      renameDoneRef.current = true;
      setRenaming(false);
    }
  }, [sidebarCollapsed]);

  useEffect(() => {
    if (!canRenameHeader) {
      renameDoneRef.current = true;
      setRenaming(false);
    }
  }, [canRenameHeader]);

  useEffect(() => {
    return () => {
      if (titleClickTimerRef.current !== null) {
        window.clearTimeout(titleClickTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (!projMenuOpen) return;
    let cancelled = false;
    fetchFolders(activeSpaceType, activeTeamId)
      .then((list) => {
        if (!cancelled) setProjectsList(list);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [projMenuOpen, activeSpaceType, activeTeamId, activeFolderName]);

  useEscapeLayer(
    renaming,
    () => {
      renameDoneRef.current = true;
      setRenaming(false);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEscapeLayer(
    projMenuOpen,
    () => {
      setProjMenuOpen(false);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!projMenuOpen) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (barRef.current && target && !barRef.current.contains(target)) {
        setProjMenuOpen(false);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => {
      window.removeEventListener('pointerdown', onDown, true);
    };
  }, [projMenuOpen]);

  if (!sidebarCollapsed) return null;

  const commitRename = async () => {
    if (renameDoneRef.current) return;
    renameDoneRef.current = true;
    const clean = renameText.trim();
    setRenaming(false);
    if (!clean || clean === headerEntityTitle) return;
    await renameCurrentHeaderEntity(clean);
  };

  const filteredProjects = projectsList.filter((p) =>
    !projSearch.trim() ? true : p.name.toLowerCase().includes(projSearch.trim().toLowerCase()),
  );

  return (
    <div
      ref={barRef}
      style={{ zIndex: projMenuOpen ? LAYERS.INLINE_POPOVER : LAYERS.DOCK_DRAWER }}
      className="fixed top-2.5 left-3 flex h-8.5 items-center gap-1 rounded-full border border-line-strong/70 bg-elevated/88 px-2.5 text-[13px] text-fg shadow-lm-md backdrop-blur-xl select-none"
    >
      <button
        type="button"
        onClick={() => {
          setProjMenuOpen(false);
          enterWorkspace({
            space: activeSpaceType,
            folder: activeFolderId ? { id: activeFolderId, name: activeFolderName || '' } : null,
          });
        }}
        title={t.nav.workspace}
        aria-label={t.nav.workspace}
        className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full transition-colors hover:bg-hover cursor-pointer"
      >
        <LumenLogo size={16} tone={isDark ? 'light' : 'dark'} animateOnBoot />
      </button>

      <span className="text-[12px] text-fg-faint">/</span>

      {renaming ? (
        <input
          type="text"
          autoFocus
          value={renameText}
          onChange={(e) => setRenameText(e.target.value)}
          onBlur={() => {
            if (renameDoneRef.current) return;
            void commitRename();
          }}
          onKeyDown={(e) => {
            e.stopPropagation();
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (e.key === 'Enter') {
              e.preventDefault();
              void commitRename();
            } else if (e.key === 'Escape') {
              e.preventDefault();
              renameDoneRef.current = true;
              setRenaming(false);
            }
          }}
          className="h-6 w-24 rounded-[6px] border border-accent bg-panel px-2 text-[12px] font-medium text-fg outline-none"
        />
      ) : (
        <button
          type="button"
          onClick={() => {
            if (titleClickTimerRef.current !== null) {
              window.clearTimeout(titleClickTimerRef.current);
            }
            titleClickTimerRef.current = window.setTimeout(() => {
              titleClickTimerRef.current = null;
              setProjMenuOpen((v) => !v);
            }, 180);
          }}
          onDoubleClick={(e) => {
            e.stopPropagation();
            if (!canRenameHeader) return;
            if (titleClickTimerRef.current !== null) {
              window.clearTimeout(titleClickTimerRef.current);
              titleClickTimerRef.current = null;
            }
            renameDoneRef.current = false;
            setProjMenuOpen(false);
            setRenameText(headerEntityTitle);
            setRenaming(true);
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
          className="inline-flex h-6 max-w-[108px] items-center gap-1 rounded-full px-2 text-left text-[12px] font-semibold text-fg transition-colors hover:bg-hover cursor-pointer"
        >
          <span className="truncate">{headerEntityTitle}</span>
          <ChevronDown className="h-3 w-3 shrink-0 text-fg-faint" />
        </button>
      )}

      <span className="mx-0.5 h-3.5 w-px bg-line" />

      <IconButton
        size="xs"
        onClick={() => setSidebarCollapsed(false)}
        title="展开侧边栏 (Ctrl+\)"
        aria-label="展开侧边栏"
      >
        <PanelLeftOpen className="h-3.5 w-3.5" />
      </IconButton>

      {projMenuOpen && (
        <div
          style={{ zIndex: LAYERS.INLINE_POPOVER }}
          className="lumen-anim-popover-tl absolute top-9 left-0 w-60 rounded-[12px] border border-line-strong bg-elevated p-2 text-[13px] text-fg shadow-lm-lg"
        >
          <div className="mb-1.5 flex h-8 items-center gap-1.5 rounded-[8px] border border-line bg-control px-2.5 text-[12px]">
            <Search className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
            <input
              type="text"
              autoFocus
              value={projSearch}
              onChange={(e) => setProjSearch(e.target.value)}
              placeholder="搜索项目…"
              className="flex-1 bg-transparent text-[12px] text-fg outline-none placeholder:text-fg-faint"
            />
          </div>

          <div className="max-h-48 space-y-0.5 overflow-y-auto">
            {filteredProjects.length === 0 ? (
              <div className="px-2.5 py-3 text-center text-[12px] text-fg-faint">
                {projSearch.trim() ? '未找到匹配的项目' : '暂无项目'}
              </div>
            ) : (
              filteredProjects.map((proj) => {
                const selected = proj.id === activeFolderId;
                return (
                  <button
                    key={proj.id}
                    type="button"
                    onClick={() => {
                      setProjMenuOpen(false);
                      setProjSearch('');
                      void switchToProject({
                        id: proj.id,
                        name: proj.name,
                        can_edit: proj.can_edit,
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
              setProjMenuOpen(false);
              setProjSearch('');
              void createProjectAndOpenCanvas();
            }}
            className="flex h-8 w-full items-center gap-1.5 rounded-[8px] px-2.5 text-[12px] font-medium text-accent transition-colors hover:bg-accent-soft cursor-pointer"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>新建项目</span>
          </button>
        </div>
      )}
    </div>
  );
}

export function CanvasWorkspaceShell() {
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const receptionOpen = useCanvasStore((s) => s.receptionOpen);
  const setReceptionOpen = useCanvasStore((s) => s.setReceptionOpen);

  const sidebarCollapsed = useRuntimeStore((s) => s.sidebarCollapsed);
  const receptionWidth = useRuntimeStore((s) => s.receptionWidth);
  const setSidebarCollapsed = useRuntimeStore((s) => s.setSidebarCollapsed);
  const setSidebarWidth = useRuntimeStore((s) => s.setSidebarWidth);
  const setReceptionWidth = useRuntimeStore((s) => s.setReceptionWidth);

  const [dragging, setDragging] = useState<'sidebar' | 'reception' | null>(null);
  const [willCollapse, setWillCollapse] = useState<'sidebar' | 'reception' | null>(null);
  const [viewportWidth, setViewportWidth] = useState<number>(() =>
    typeof window !== 'undefined' ? window.innerWidth : 1440,
  );
  const willCollapseRef = useRef<'sidebar' | 'reception' | null>(null);
  const startWidthsRef = useRef<{ sidebar: number; reception: number }>({
    sidebar: 220,
    reception: 380,
  });
  const stageMainRef = useRef<HTMLDivElement | null>(null);
  const rightSlotRef = useRef<HTMLDivElement | null>(null);

  // Stop canvas audio playback & abort any running group waves when unmounting the workspace shell
  useEffect(() => {
    return () => {
      useAudioPlaybackStore.getState().stop();
      abortAllWavesForCanvas(useCanvasStore.getState().activeCanvasId);
    };
  }, []);

  // Blur any focused control inside Right Agent Panel on collapse so single-key canvas hotkeys never trap
  useEffect(() => {
    if (!receptionOpen) {
      const activeEl = document.activeElement;
      if (
        activeEl instanceof HTMLElement &&
        rightSlotRef.current &&
        rightSlotRef.current.contains(activeEl)
      ) {
        activeEl.blur();
      }
    }
  }, [receptionOpen]);

  // Measure central stage net width/height for responsive floating consoles (--lumen-stage-w / --lumen-stage-h)
  useEffect(() => {
    const el = stageMainRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const applySize = (w: number, h: number) => {
      const rw = `${Math.round(w)}px`;
      const rh = `${Math.round(h)}px`;
      el.style.setProperty('--lumen-stage-w', rw);
      el.style.setProperty('--lumen-stage-h', rh);
    };
    const rect = el.getBoundingClientRect();
    applySize(rect.width, rect.height);

    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      applySize(entry.contentRect.width, entry.contentRect.height);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  // Viewport Resize Self-Healing: clamp combined panel widths & auto-collapse LeftSidebar on narrow (< 1180px) dual-panel viewports
  useEffect(() => {
    const healViewportWidths = () => {
      const rt = useRuntimeStore.getState();
      const cvs = useCanvasStore.getState();
      const vw = window.innerWidth;
      setViewportWidth(vw);
      const clamped = clampPanelWidthsToViewport(rt.sidebarWidth, rt.receptionWidth, vw);
      if (clamped.sidebarWidth !== rt.sidebarWidth) {
        rt.setSidebarWidth(clamped.sidebarWidth);
      }
      if (clamped.receptionWidth !== rt.receptionWidth) {
        rt.setReceptionWidth(clamped.receptionWidth);
      }
      if (vw < 1180 && !rt.sidebarCollapsed && cvs.receptionOpen) {
        rt.setSidebarCollapsed(true);
      }
    };
    healViewportWidths();
    window.addEventListener('resize', healViewportWidths);
    return () => window.removeEventListener('resize', healViewportWidths);
  }, []);

  useEffect(() => {
    if (receptionOpen && typeof window !== 'undefined' && window.innerWidth < 1180) {
      const rt = useRuntimeStore.getState();
      if (!rt.sidebarCollapsed) {
        rt.setSidebarCollapsed(true);
      }
    }
  }, [receptionOpen]);

  useEffect(() => {
    if (!sidebarCollapsed && receptionOpen && typeof window !== 'undefined') {
      const rt = useRuntimeStore.getState();
      const clamped = clampPanelWidthsToViewport(
        rt.sidebarWidth,
        rt.receptionWidth,
        window.innerWidth,
      );
      if (clamped.sidebarWidth !== rt.sidebarWidth) {
        rt.setSidebarWidth(clamped.sidebarWidth);
      }
      if (clamped.receptionWidth !== rt.receptionWidth) {
        rt.setReceptionWidth(clamped.receptionWidth);
      }
    }
  }, [receptionOpen, sidebarCollapsed]);

  // Drag resize handlers for LeftSidebar (left edge) & Right Agent Panel (inverted right edge)
  useEffect(() => {
    if (!dragging) return;

    const prevCursor = document.body.style.cursor;
    const prevUserSelect = document.body.style.userSelect;
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';

    const onPointerMove = (e: PointerEvent) => {
      const rt = useRuntimeStore.getState();
      const cvs = useCanvasStore.getState();
      const vw = window.innerWidth;

      if (dragging === 'sidebar') {
        const rawW = e.clientX;
        if (rawW < SIDEBAR_COLLAPSE_AT) {
          willCollapseRef.current = 'sidebar';
          setWillCollapse('sidebar');
        } else {
          willCollapseRef.current = null;
          setWillCollapse(null);
          const maxAllowed = Math.max(
            SIDEBAR_MIN_WIDTH,
            Math.min(SIDEBAR_MAX_WIDTH, vw - (cvs.receptionOpen ? rt.receptionWidth : 0) - 440),
          );
          rt.setSidebarWidth(Math.min(maxAllowed, Math.max(SIDEBAR_MIN_WIDTH, rawW)));
        }
      } else if (dragging === 'reception') {
        const rawW = vw - e.clientX;
        if (rawW < RECEPTION_COLLAPSE_AT) {
          willCollapseRef.current = 'reception';
          setWillCollapse('reception');
        } else {
          willCollapseRef.current = null;
          setWillCollapse(null);
          const minCanvasReserve = vw < 690 ? 120 : 440;
          const maxAllowed = Math.max(
            RECEPTION_MIN_WIDTH,
            Math.min(
              RECEPTION_MAX_WIDTH,
              vw - (rt.sidebarCollapsed ? 0 : rt.sidebarWidth) - minCanvasReserve,
            ),
          );
          rt.setReceptionWidth(Math.min(maxAllowed, Math.max(RECEPTION_MIN_WIDTH, rawW)));
        }
      }
    };

    const finishDrag = () => {
      const collapseTarget = willCollapseRef.current;
      willCollapseRef.current = null;
      setWillCollapse(null);
      setDragging(null);

      if (collapseTarget === 'sidebar') {
        useRuntimeStore.getState().setSidebarWidth(startWidthsRef.current.sidebar);
        useRuntimeStore.getState().setSidebarCollapsed(true);
      } else if (collapseTarget === 'reception') {
        useRuntimeStore.getState().setReceptionWidth(startWidthsRef.current.reception);
        useCanvasStore.getState().setReceptionOpen(false);
      }
      flushPersistPanelWidths();
    };

    window.addEventListener('pointermove', onPointerMove);
    window.addEventListener('pointerup', finishDrag);
    window.addEventListener('pointercancel', finishDrag);
    window.addEventListener('blur', finishDrag);

    return () => {
      document.body.style.cursor = prevCursor;
      document.body.style.userSelect = prevUserSelect;
      window.removeEventListener('pointermove', onPointerMove);
      window.removeEventListener('pointerup', finishDrag);
      window.removeEventListener('pointercancel', finishDrag);
      window.removeEventListener('blur', finishDrag);
    };
  }, [dragging, setReceptionOpen, setSidebarCollapsed]);

  const targetOpenReceptionWidth =
    viewportWidth < 690
      ? Math.min(receptionWidth, Math.min(viewportWidth, Math.max(240, viewportWidth - 120)))
      : receptionWidth;
  const renderedReceptionWidth = receptionOpen ? targetOpenReceptionWidth : 0;

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-shell text-fg">
      {/* 1. Top-left Collapsed Navigation Bar (shown strictly when sidebarCollapsed === true) */}
      <CollapsedTopNavBar />

      {/* 2. LeftSidebar (crisp 1px right border, width 0 when collapsed) */}
      <LeftSidebar
        willCollapse={willCollapse === 'sidebar'}
        isResizing={dragging === 'sidebar'}
      />

      {/* 3. Left 1px/4px resize splitter */}
      {!sidebarCollapsed && (
        <div
          role="separator"
          aria-orientation="vertical"
          title="拖动调节侧边栏宽度 · 向左继续拖动收起 · 双击恢复默认宽度"
          onPointerDown={(e) => {
            e.preventDefault();
            const rt = useRuntimeStore.getState();
            startWidthsRef.current = {
              sidebar: rt.sidebarWidth,
              reception: rt.receptionWidth,
            };
            setDragging('sidebar');
          }}
          onDoubleClick={() => setSidebarWidth(getDefaultSidebarWidth())}
          style={{ zIndex: LAYERS.DOCK_DRAWER + 1 }}
          className="group/split relative w-0 shrink-0 select-none"
        >
          <div className="absolute inset-y-0 left-[-2px] flex w-2.5 cursor-col-resize items-center justify-start">
            <div
              className={`h-full w-[2px] transition-colors duration-150 ${
                dragging === 'sidebar'
                  ? 'bg-accent'
                  : 'bg-transparent group-hover/split:bg-accent/75'
              }`}
            />
          </div>
        </div>
      )}

      {/* 4. Central Infinite Canvas Stage */}
      <div
        ref={stageMainRef}
        className="@container/stage relative flex min-w-0 flex-1 overflow-hidden bg-canvas"
      >
        <ErrorBoundary variant="panel" resetKeys={[activeCanvasId]}>
          <InfiniteCanvas />
        </ErrorBoundary>
      </div>

      {/* 5. Right 1px/4px resize splitter (shown when receptionOpen) */}
      {receptionOpen && (
        <div
          role="separator"
          aria-orientation="vertical"
          title="拖动调节 Agent 面板宽度 · 向右继续拖动收起 · 双击恢复默认宽度"
          onPointerDown={(e) => {
            e.preventDefault();
            const rt = useRuntimeStore.getState();
            startWidthsRef.current = {
              sidebar: rt.sidebarWidth,
              reception: rt.receptionWidth,
            };
            setDragging('reception');
          }}
          onDoubleClick={() => setReceptionWidth(getDefaultReceptionWidth())}
          style={{ zIndex: LAYERS.DOCK_DRAWER + 1 }}
          className="group/split relative w-0 shrink-0 select-none"
        >
          <div className="absolute inset-y-0 -left-2 flex w-2.5 cursor-col-resize items-center justify-end">
            <div
              className={`h-full w-[2px] transition-colors duration-150 ${
                dragging === 'reception'
                  ? 'bg-accent'
                  : 'bg-transparent group-hover/split:bg-accent/75'
              }`}
            />
          </div>
        </div>
      )}

      {/* 6. Right Agent Panel Slot */}
      <div
        ref={rightSlotRef}
        inert={!receptionOpen || undefined}
        aria-hidden={!receptionOpen}
        style={{
          width: renderedReceptionWidth,
          zIndex: LAYERS.DOCK_DRAWER,
          contain: receptionOpen ? undefined : 'layout paint',
        }}
        className={`flex h-full shrink-0 overflow-hidden bg-shell ${
          receptionOpen ? 'border-l border-line' : 'pointer-events-none border-l-0'
        } ${
          dragging === 'reception'
            ? 'transition-none'
            : 'transition-[width] duration-[180ms] ease-[var(--ease-out-smooth)]'
        }`}
      >
        <div
          style={{ width: targetOpenReceptionWidth, minWidth: targetOpenReceptionWidth }}
          className="flex h-full shrink-0"
        >
          <ErrorBoundary variant="panel" resetKeys={[activeCanvasId]}>
            <MainChatDrawer willCollapse={willCollapse === 'reception'} />
          </ErrorBoundary>
        </div>
      </div>
    </div>
  );
}
