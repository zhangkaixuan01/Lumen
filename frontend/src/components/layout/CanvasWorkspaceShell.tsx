import { shortcut } from '@/lib/canvasShortcuts';
import { useCopy } from '@/lib/localeText';
import { lazy, Suspense, useEffect, useMemo, useRef, useState } from 'react';
import '@/styles/canvas-flow.css';
import {
  Check,
  ChevronDown,
  ChevronUp,
  Eye,
  PanelLeftOpen,
  Plus,
  Search,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';
import { fetchFolders } from '@/api';
import { InfiniteCanvas } from '@/components/canvas/InfiniteCanvas';
import { getModalityIcon } from '@/components/canvas/nodes/shared/nodeConstants';
import { ErrorBoundary } from '@/components/common/ErrorBoundary';
import { LumenLogo } from '@/components/common/LumenLogo';
import { LeftSidebar } from '@/components/sidebar/LeftSidebar';
import { Button, Dialog, IconButton } from '@/components/ui';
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
import {
  type DraftCandidate, collectDraftCandidates, previewDraftRemoval, selectedDrafts,
} from './draftCleanup';

const MainChatDrawer = lazy(() =>
  import('@/components/chat/MainChatDrawer').then(m => ({ default: m.MainChatDrawer })),
);

function setRuntimeHoveredDraftNodeIds(ids: string[]): void {
  const rt = useRuntimeStore.getState() as unknown as {
    hoveredDraftNodeIds?: string[];
    setHoveredDraftNodeIds?: (next: string[]) => void;
  };
  if (typeof rt.setHoveredDraftNodeIds === 'function') {
    rt.setHoveredDraftNodeIds(ids);
  } else {
    const prev = rt.hoveredDraftNodeIds;
    if (Array.isArray(prev) && prev.length === 0 && ids.length === 0) return;
    useRuntimeStore.setState(
      { hoveredDraftNodeIds: ids } as unknown as Partial<ReturnType<typeof useRuntimeStore.getState>>,
    );
  }
}

export function DraftCleanupToolbarButton() {
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const graphMetaVersion = useCanvasStore((s) => s.graphMetaVersion);
  const comments = useCanvasStore((s) => s.canvasSettings.comments);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const localEditingNodeId = useRuntimeStore((s) => s.localEditingNodeId);
  const editingCollabLabelByNodeId = useRuntimeStore((s) => s.editingCollabLabelByNodeId);
  const composerRefNodeIds = useRuntimeStore((s) => s.composerRefNodeIds);
  const activeComposerThreadId = useRuntimeStore(s => s.activeComposerThreadId);
  const composerDraftByThread = useRuntimeStore(s => s.composerDraftByThread);
  const composerMentionLinkedNodeIds = useRuntimeStore((s) => s.composerMentionLinkedNodeIds);
  const tier = usePreferencesStore((s) => s.mediaQualityTier);

  const nodeRuntime = useRuntimeStore((s) => s.nodeRuntime);
  const awaitingApprovalNodeIds = useRuntimeStore((s) => s.awaitingApprovalNodeIds);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const showToast = useRuntimeStore((s) => s.showToast);

  const [open, setOpen] = useState(false);
  const [selection, setSelection] = useState<DraftCandidate[]>([]);
  const [works, setWorks] = useState(false);
  const [review, setReview] = useState<ReturnType<typeof previewDraftRemoval> | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  const { totalMediaCount, candidates } = useMemo(() => {
    void graphMetaVersion;
    return collectDraftCandidates(
      useCanvasStore.getState(),
      {
        nodeRuntime, awaitingApprovalNodeIds, providerStatus, localEditingNodeId,
        editingCollabLabelByNodeId, composerRefNodeIds, composerMentionLinkedNodeIds, composerDraftByThread, activeComposerThreadId,
      },
      tier,
    );
  }, [
    awaitingApprovalNodeIds, graphMetaVersion, nodeRuntime, providerStatus, tier, comments,
    localEditingNodeId, editingCollabLabelByNodeId, composerRefNodeIds, composerMentionLinkedNodeIds, composerDraftByThread, activeComposerThreadId,
  ]);

  useEscapeLayer(
    open,
    () => {
      setOpen(false);
      setRuntimeHoveredDraftNodeIds([]);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!open || review) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (popoverRef.current && target && !popoverRef.current.contains(target)) {
        setOpen(false);
        setRuntimeHoveredDraftNodeIds([]);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, [open, review]);

  useEffect(() => {
    setReview(null);
    setSelection([]);
    setOpen(false);
    setRuntimeHoveredDraftNodeIds([]);
  }, [activeCanvasId, canEditActiveCanvas]);

  useEffect(() => {
    return () => {
      setRuntimeHoveredDraftNodeIds([]);
    };
  }, []);

  const handleToggleOpen = () => {
    if (open) {
      setOpen(false);
      setRuntimeHoveredDraftNodeIds([]);
      return;
    }
    setRuntimeHoveredDraftNodeIds([]);
    setWorks(candidates.every((c) => c.reason === 'orphan'));
    setSelection(candidates.filter((c) => c.reason === 'empty'));
    setOpen(true);
  };

  if (!canEditActiveCanvas || !activeCanvasId || totalMediaCount === 0) {
    return null;
  }

  const hasWorks = candidates.some(item => item.reason === 'orphan');
  const showingWorks = works && hasWorks;
  const visible = candidates.filter((item) => (item.reason === 'orphan') === showingWorks);
  const selected = selectedDrafts(visible, selection);
  const selectedIds = new Set(selected.map((item) => item.id));
  const allSelected = visible.length > 0 && selected.length === visible.length;

  const handleToggleItem = (item: DraftCandidate) => {
    setSelection(selectedIds.has(item.id)
      ? selected.filter((c) => c.id !== item.id)
      : [...selected, item]);
  };

  const handleConfirmDelete = () => {
    if (!review?.items.length) return;
    setReview(null);
    const canvas = useCanvasStore.getState();
    if (canvas.activeCanvasId !== activeCanvasId || !canvas.canEditActiveCanvas) return;
    // A collaborator, approval or generator may have changed this selection
    // while the dialog was open. Never apply the old choice to the new data.
    const latest = collectDraftCandidates(
      canvas, useRuntimeStore.getState(), usePreferencesStore.getState().mediaQualityTier,
    );
    const current = selectedDrafts(latest.candidates, review.items);
    const fresh = previewDraftRemoval(canvas, current);
    if (
      current.length !== review.items.length ||
      fresh.groups.length !== review.groups.length ||
      fresh.groups.some((group, i) => group.id !== review.groups[i].id || group.data !== review.groups[i].data) ||
      fresh.links.length !== review.links.length ||
      fresh.links.some((link, i) => link !== review.links[i] || fresh.edges[i] !== review.edges[i])
    ) {
      setSelection([]);
      showToast('节点、分组或连线已变化，请重新选择要删除的草稿', 'warning');
      return;
    }
    setRuntimeHoveredDraftNodeIds([]);
    const deletion = canvas.removeNodes(current.map((c) => c.id), 'cleanup');
    setOpen(false);
    setSelection([]);
    void deletion.then((deleted) => {
      if (deleted && useCanvasStore.getState().activeCanvasId === activeCanvasId) {
        showToast(`已清理 ${current.length} 个${showingWorks ? '未引用作品' : '草稿'}（可按 ${shortcut('Ctrl+Z')} 撤销）`, 'success');
      }
    });
  };

  return (
    <div
      ref={popoverRef}
      style={{ zIndex: open ? LAYERS.INLINE_POPOVER : LAYERS.CANVAS_CHROME }}
      className="pointer-events-auto absolute bottom-3 left-3 select-none"
    >
      <button
        type="button"
        onClick={handleToggleOpen}
        onMouseEnter={() => {
          if (!open && candidates.length > 0) {
            setRuntimeHoveredDraftNodeIds(candidates.map((c) => c.id));
          }
        }}
        onMouseLeave={() => {
          if (!open) {
            setRuntimeHoveredDraftNodeIds([]);
          }
        }}
        title="查看草稿与未引用节点，仅预选无内容、无连线的空白节点"
        className={`inline-flex h-8 items-center gap-1.5 rounded-full border px-3 @max-[464px]/stage:px-2 text-[12px] font-medium shadow-lm-md backdrop-blur-xl transition-colors cursor-pointer ${
          open
            ? 'border-accent/45 bg-elevated text-fg'
            : candidates.length > 0
              ? 'border-line-strong/80 bg-elevated/90 text-fg-muted hover:border-line-strong hover:bg-elevated hover:text-fg'
              : 'border-line-strong/60 bg-elevated/80 text-fg-faint hover:bg-elevated hover:text-fg-muted'
        }`}
      >
        <Trash2 className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
        <span className="@max-[464px]/stage:sr-only">可清理草稿</span>
        {candidates.length > 0 && (
          <span className="@max-[396px]/stage:hidden inline-flex h-4 min-w-[16px] items-center justify-center rounded-full bg-warn/18 px-1 text-[10px] font-semibold tabular-nums text-amber-800 dark:text-warn">
            {candidates.length}
          </span>
        )}
        <ChevronUp
          className={`@max-[396px]/stage:hidden h-3 w-3 shrink-0 opacity-70 transition-transform duration-150 ${
            open ? 'rotate-180' : ''
          }`}
          strokeWidth={1.75}
        />
      </button>

      {open && (
        <div
          style={{ zIndex: LAYERS.INLINE_POPOVER }}
          className="lumen-anim-popover-up-left absolute bottom-10 left-0 flex w-[310px] max-w-[calc(var(--lumen-stage-w,100vw)-24px)] flex-col rounded-[12px] border border-line-strong bg-elevated p-2.5 text-[12px] text-fg shadow-lm-lg"
        >
          <div className="flex items-center justify-between gap-2 pb-2">
            <div className="flex items-center gap-1.5 font-semibold text-fg">
              <Sparkles className="h-3.5 w-3.5 text-accent" strokeWidth={1.75} />
              <span>可清理草稿</span>
              <span className="text-[11px] font-normal text-fg-faint tabular-nums">
                ({candidates.length})
              </span>
            </div>
            <div className="flex items-center gap-1">
              {visible.length > 0 && (
                <button
                  type="button"
                  onClick={() =>
                    setSelection(allSelected ? [] : visible)
                  }
                  className="rounded-[6px] px-1.5 py-0.5 text-[11px] text-fg-muted transition-colors hover:bg-control hover:text-fg cursor-pointer"
                >
                  {allSelected ? '取消全选' : '全选'}
                </button>
              )}
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  setRuntimeHoveredDraftNodeIds([]);
                }}
                aria-label="关闭清理草稿面板"
                className="flex h-6 w-6 items-center justify-center rounded-[6px] text-fg-faint transition-colors hover:bg-control hover:text-fg cursor-pointer"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>

          {hasWorks && (
            <div className="mb-2 flex gap-1 rounded-lg bg-control p-1">
              {[false, true].map((showWorks) => (
                <button type="button" key={String(showWorks)} aria-pressed={showingWorks === showWorks}
                  className="flex-1 rounded-md px-1 py-1 aria-pressed:bg-elevated aria-pressed:shadow-sm"
                  onClick={() => { setWorks(showWorks); setSelection([]); setRuntimeHoveredDraftNodeIds([]); }}>
                  {showWorks ? '未引用作品' : '待处理草稿'} ({candidates.filter((c) => (c.reason === 'orphan') === showWorks).length})
                </button>
              ))}
            </div>
          )}
          {visible.length === 0 ? (
            <div className="rounded-[8px] border border-line bg-panel/70 px-3 py-5 text-center text-[12px] text-fg-faint">
              {hasWorks ? '暂无待处理草稿，未引用作品可单独查看' : '暂未发现可清理的草稿或未引用节点'}
            </div>
          ) : (
            <>
              <div
                onMouseLeave={() => setRuntimeHoveredDraftNodeIds([])}
                className="max-h-56 space-y-1 overflow-y-auto pr-0.5"
              >
                {visible.map((item) => {
                  const checked = selectedIds.has(item.id);
                  const ModIcon = getModalityIcon(item.modality);
                  const badgeCls =
                    item.reason === 'failed'
                      ? 'border-danger/25 bg-danger/12 text-danger'
                      : item.reason === 'empty'
                        ? 'border-warn/30 bg-warn/12 text-amber-800 dark:text-warn'
                        : 'border-line bg-control text-fg-muted';
                  return (
                    <div
                      key={item.id}
                      onMouseEnter={() => {
                        setRuntimeHoveredDraftNodeIds([item.id]);
                        pulseHighlightNode(item.id);
                      }}
                      onMouseLeave={() => setRuntimeHoveredDraftNodeIds([])}
                      className={`flex items-center gap-2 rounded-[8px] border px-2 py-1.5 transition-colors ${
                        checked
                          ? 'border-accent/35 bg-accent-soft/35'
                          : 'border-transparent hover:bg-hover'
                      }`}
                    >
                      <input
                        type="checkbox"
                        aria-label={`选择${showingWorks ? '未引用作品' : '草稿'} ${item.title}`}
                        checked={checked}
                        onChange={() => handleToggleItem(item)}
                        className="h-3.5 w-3.5 shrink-0 accent-[var(--lm-accent)] cursor-pointer"
                      />
                      <ModIcon
                        className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                        strokeWidth={1.75}
                      />
                      <button
                        type="button"
                        onClick={() => handleToggleItem(item)}
                        title={item.title}
                        className="min-w-0 flex-1 truncate text-left font-medium text-fg cursor-pointer"
                      >
                        {item.title}
                        {(showingWorks || item.group) && (
                          <small className="block truncate text-fg-faint">{[
                            item.group, item.data.output?.text || item.data.prompt,
                            item.data.created_at && new Date(item.data.created_at).toLocaleDateString(),
                          ].filter(Boolean).join(' · ')}</small>
                        )}
                      </button>
                      <span
                        className={`shrink-0 rounded-[5px] border px-1.5 py-0.5 text-[10px] font-medium ${badgeCls}`}
                      >
                        {item.reasonLabel}
                      </span>
                      <button
                        type="button"
                        title="在画布上定位查看此节点"
                        onClick={() =>
                          requestViewportFocus({
                            nodeIds: [item.id],
                            highlight: true,
                            ts: Date.now(),
                          })
                        }
                        className="flex h-5 w-5 shrink-0 items-center justify-center rounded-[5px] text-fg-faint transition-colors hover:bg-panel hover:text-fg cursor-pointer"
                      >
                        <Eye className="h-3 w-3" strokeWidth={1.75} />
                      </button>
                    </div>
                  );
                })}
              </div>

              <div className="mt-2.5 flex items-center justify-between gap-2 border-t border-line pt-2">
                <span className="text-[11px] text-fg-faint">{shortcut('支持 Ctrl+Z 撤销')}</span>
                <Button
                  variant="danger"
                  size="sm"
                  disabled={selected.length === 0}
                  icon={<Trash2 className="h-3 w-3" />}
                  onClick={() => setReview(previewDraftRemoval(useCanvasStore.getState(), selected))}
                  className="!h-7 !px-2.5 !text-[11px]"
                >
                  删除所选 ({selected.length})
                </Button>
              </div>
            </>
          )}
        </div>
      )}
      {review && (
        <Dialog
          open
          title={`确认删除 ${review.items.length} 个节点？`}
          subtitle={shortcut('节点内容与历史版本会一起移除，可按 Ctrl+Z 撤销。')}
          onClose={() => setReview(null)}
          dataConfirmDialog
          zIndex={LAYERS.CONFIRM_DIALOG}
          footer={
            <>
              <Button variant="ghost" onClick={() => setReview(null)}>取消</Button>
              <Button variant="danger" onClick={handleConfirmDelete}>确认删除</Button>
            </>
          }
        >
          <ul className="space-y-1 break-words text-[13px]">
            {review.items.map((c) => (
              <li key={c.id}>{c.title} <span className="text-fg-muted">· {c.reasonLabel}</span></li>
            ))}
          </ul>
          {Boolean(review.groups.length) && (
            <p className="mt-3 break-words text-[12px] text-fg-muted">
              将从分组中移除所选成员 · {review.groups.map((group) => group.data.title || '未命名分组').join('、')}
            </p>
          )}
          {Boolean(review.links.length) && (
            <div className="mt-3 border-t border-line pt-3 text-[12px]">
              <p className="font-medium text-danger">将断开 {review.links.length} 条连线</p>
              <ul className="break-words text-fg-muted">
                {review.links.map((link, i) => <li key={review.edges[i].id}>{link}</li>)}
              </ul>
            </div>
          )}
        </Dialog>
      )}
    </div>
  );
}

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
      className="absolute top-2.5 left-3 flex h-8.5 w-[204px] @max-[520px]/stage:w-[136px] @max-[340px]/stage:w-[92px] @max-[340px]/stage:px-1 @max-[340px]/stage:gap-0.5 items-center gap-1 rounded-full border border-line-strong/70 bg-elevated/88 px-2.5 text-[13px] text-fg shadow-lm-md backdrop-blur-xl select-none"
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

      <span className="text-[12px] text-fg-faint @max-[340px]/stage:hidden">/</span>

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
          className="h-6 min-w-0 flex-1 rounded-[6px] border border-accent bg-panel px-2 text-[12px] font-medium text-fg outline-none"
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
          className="inline-flex h-6 min-w-0 flex-1 items-center gap-1 rounded-full px-2 @max-[520px]/stage:px-0.5 @max-[340px]/stage:justify-center @max-[340px]/stage:px-0 text-left text-[12px] font-semibold text-fg transition-colors hover:bg-hover cursor-pointer"
        >
          <span className="truncate @max-[340px]/stage:hidden">
            {isProjectMode ? headerEntityTitle : <>
              <span className="hidden @[520px]/stage:inline">切换</span>项目
            </>}
          </span>
          <ChevronDown className="h-3 w-3 shrink-0 text-fg-faint" />
        </button>
      )}

      <span className="mx-0.5 h-3.5 w-px bg-line" />

      <IconButton
        size="xs"
        onClick={() => setSidebarCollapsed(false)}
        title={shortcut('展开侧边栏 (Ctrl+\\)')}
        aria-label="展开侧边栏"
      >
        <PanelLeftOpen className="h-3.5 w-3.5" />
      </IconButton>

      {projMenuOpen && (
        <div
          style={{ zIndex: LAYERS.INLINE_POPOVER }}
          className="lumen-anim-popover-tl absolute top-9 left-0 w-60 max-w-[calc(var(--lumen-stage-w,100vw)-24px)] rounded-[12px] border border-line-strong bg-elevated p-2 text-[13px] text-fg shadow-lm-lg"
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
  // A deep link can mount before its first bootstrap. At that point the
  // default edit grant and empty thread cannot own edits or restore drafts.
  const ready = useCanvasStore((s) => Boolean(s.activeCanvasId));
  const opening = useCanvasStore((s) => Boolean(s.openingCanvasId));
  const copy = useCopy();
  if (ready) return <CanvasEditor />;

  return (
    <main className="flex h-dvh flex-col items-center justify-center gap-4 bg-canvas text-sm text-fg">
      <p role="status" aria-busy={opening}>
        {opening
          ? copy('正在加载画布…', '正在載入畫布…', 'Loading canvas…')
          : copy('画布未能加载', '畫布未能載入', 'Could not load the canvas')}
      </p>
      <div className="flex gap-2">
        {!opening && (
          <Button variant="primary" onClick={() => window.location.reload()}>
            {copy('重新加载', '重新載入', 'Reload')}
          </Button>
        )}
        <Button onClick={() => useCanvasStore.getState().enterWorkspace()}>
          {copy('返回工作空间', '返回工作空間', 'Back to workspace')}
        </Button>
      </div>
    </main>
  );
}

function CanvasEditor() {
  const copy = useCopy();
  const [visibleHeight, setVisibleHeight] = useState(() => window.visualViewport?.height ?? window.innerHeight);
  useEffect(() => {
    const viewport = window.visualViewport;
    const resize = () => setVisibleHeight(viewport?.height ?? window.innerHeight);
    viewport?.addEventListener('resize', resize);
    window.addEventListener('resize', resize);
    return () => {
      viewport?.removeEventListener('resize', resize);
      window.removeEventListener('resize', resize);
    };
  }, []);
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
      el.toggleAttribute('data-short-stage', h < 458);
      el.toggleAttribute('data-keyboard-stage', h < 180);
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
      if (vw >= 720 && clamped.receptionWidth !== rt.receptionWidth) {
        rt.setReceptionWidth(clamped.receptionWidth);
      }
      if (!rt.sidebarCollapsed && (vw < 720 || (vw < 1180 && cvs.receptionOpen))) {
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
      // When re-opening the left sidebar on a small window, keep a usable stage.
      if (!rt.sidebarCollapsed && window.innerWidth < 720) {
        setReceptionOpen(false);
        return;
      }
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
  }, [receptionOpen, sidebarCollapsed, setReceptionOpen]);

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

  const stacked = viewportWidth < 720;
  // Preserve the visible tools at typical phone heights and prioritize the
  // composer while the software keyboard consumes most of the viewport.
  const stageHeight = Math.round(visibleHeight < 540
    ? visibleHeight * 0.28
    : Math.min(visibleHeight * 0.54, Math.max(380, visibleHeight * 0.46)));
  const targetOpenReceptionWidth = stacked ? viewportWidth : receptionWidth;
  const renderedReceptionWidth = receptionOpen ? targetOpenReceptionWidth : 0;

  return (
    <div className="relative flex h-dvh w-screen overflow-hidden bg-shell text-fg"
      style={stacked ? { height: visibleHeight } : undefined}>
      {/* 2. LeftSidebar (crisp 1px right border, width 0 when collapsed) */}
      {/* Fit the initial graph using the full stage before the sidebar effect runs. */}
      <LeftSidebar
        forceCollapsed={stacked && receptionOpen}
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
        data-composer-panel
        ref={stageMainRef}
        className="@container/stage relative flex min-w-0 flex-1 overflow-hidden bg-canvas"
        style={stacked && receptionOpen ? { height: stageHeight } : undefined}
      >
        <ErrorBoundary variant="panel" resetKeys={[activeCanvasId]}>
          <InfiniteCanvas />
        </ErrorBoundary>
        <CollapsedTopNavBar />
        <DraftCleanupToolbarButton />
      </div>

      {/* 5. Right 1px/4px resize splitter (shown when receptionOpen) */}
      {receptionOpen && !stacked && (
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
          ...(stacked ? {
            position: 'absolute', bottom: 0, left: 0,
            height: receptionOpen ? visibleHeight - stageHeight : 0,
            flexDirection: 'column', transition: 'none',
          } as const : {}),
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
        {stacked && receptionOpen && (
          <button type="button" className="shrink-0 border-y border-line bg-panel py-1.5 text-xs text-fg-muted"
            onClick={() => {
              setReceptionOpen(false);
              requestAnimationFrame(() => document.querySelector<HTMLElement>('[data-agent-panel-toggle]')?.focus());
            }}>
            {copy('收起 Agent · 返回画布', '收起 Agent · 返回畫布', 'Collapse Agent · Back to canvas')}
          </button>
        )}
        <div
          data-composer-panel
          style={{ width: targetOpenReceptionWidth, minWidth: targetOpenReceptionWidth }}
          className="flex min-h-0 flex-1"
        >
          <ErrorBoundary variant="panel" resetKeys={[activeCanvasId]}>
            <Suspense fallback={<div aria-busy="true" className="h-full w-full bg-shell" />}>
              <MainChatDrawer willCollapse={willCollapse === 'reception'} />
            </Suspense>
          </ErrorBoundary>
        </div>
      </div>
    </div>
  );
}
