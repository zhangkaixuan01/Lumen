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
import { Button, IconButton } from '@/components/ui';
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
import type { FolderItem, LumenMediaNode, NodeModality } from '@/types/canvas';

type DraftCleanupReason = 'failed' | 'empty' | 'orphan';

interface DraftCandidateItem {
  id: string;
  title: string;
  modality: NodeModality;
  reason: DraftCleanupReason;
  reasonLabel: string;
}

const MainChatDrawer = lazy(() =>
  import('@/components/chat/MainChatDrawer').then(m => ({ default: m.MainChatDrawer })),
);

function extractTimelineReferencedNodeIds(spec: Record<string, unknown>): string[] {
  const refs: string[] = [];
  const collectList = (arr: unknown) => {
    if (!Array.isArray(arr)) return;
    for (const item of arr) {
      if (item && typeof item === 'object') {
        const nid = (item as Record<string, unknown>).node_id;
        if (typeof nid === 'string' && nid.trim()) refs.push(nid.trim());
      }
    }
  };
  collectList(spec.video_clips);
  collectList(spec.voice_clips);
  collectList(spec.sfx_clips);
  if (spec.bgm && typeof spec.bgm === 'object') {
    const nid = (spec.bgm as Record<string, unknown>).node_id;
    if (typeof nid === 'string' && nid.trim()) refs.push(nid.trim());
  }
  if (spec.subtitle && typeof spec.subtitle === 'object') {
    const sid = (spec.subtitle as Record<string, unknown>).source_node_id;
    if (typeof sid === 'string' && sid.trim()) refs.push(sid.trim());
  }
  return refs;
}

function normalizeDraftBaseTitle(rawTitle?: string): string {
  let clean = (rawTitle || '').trim();
  if (!clean || clean === '未命名节点') return '';
  for (let i = 0; i < 4; i += 1) {
    const next = clean
      .replace(/(?:[_\s·-]+)?(?:_副本|\(副本\)|（副本）)$/i, '')
      .replace(/(?:[_\s·-]+)?(?:\(\d+\)|（\d+）)$/i, '')
      .replace(/(?:_v\d+|\s*·\s*v\d+|\s+v\d+|v\d+)$/i, '')
      .trim();
    if (next === clean) break;
    clean = next;
  }
  return clean.toLowerCase();
}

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

function DraftCleanupToolbarButton() {
  const activeCanvasId = useCanvasStore((s) => s.activeCanvasId);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const graphMetaVersion = useCanvasStore((s) => s.graphMetaVersion);
  const removeNodes = useCanvasStore((s) => s.removeNodes);

  const nodeRuntime = useRuntimeStore((s) => s.nodeRuntime);
  const awaitingApprovalNodeIds = useRuntimeStore((s) => s.awaitingApprovalNodeIds);
  const requestViewportFocus = useRuntimeStore((s) => s.requestViewportFocus);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const showToast = useRuntimeStore((s) => s.showToast);

  const [open, setOpen] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  const { totalMediaCount, candidates } = useMemo(() => {
    void graphMetaVersion;
    const { nodes, edges } = useCanvasStore.getState();
    const mediaNodes = nodes.filter(
      (n): n is LumenMediaNode => n.type === 'mediaNode' && !n.hidden,
    );
    if (mediaNodes.length === 0) {
      return { totalMediaCount: 0, candidates: [] as DraftCandidateItem[] };
    }

    const incomingMap = new Map<string, string[]>();
    const outgoingCount = new Map<string, number>();
    for (const e of edges) {
      outgoingCount.set(e.source, (outgoingCount.get(e.source) ?? 0) + 1);
      const list = incomingMap.get(e.target) ?? [];
      list.push(e.source);
      incomingMap.set(e.target, list);
    }

    const timelineNodeIds = new Set<string>();
    const protectedIds = new Set<string>();

    const markAncestors = (seedId: string) => {
      const stack = [seedId];
      while (stack.length > 0) {
        const cur = stack.pop()!;
        if (protectedIds.has(cur)) continue;
        protectedIds.add(cur);
        const parents = incomingMap.get(cur);
        if (parents) {
          for (const p of parents) {
            if (!protectedIds.has(p)) stack.push(p);
          }
        }
      }
    };

    for (const n of mediaNodes) {
      const outSpec = (n.data.output as Record<string, unknown> | undefined)?.timeline_spec;
      const spec =
        (n.data.timelineSpec && typeof n.data.timelineSpec === 'object'
          ? n.data.timelineSpec
          : null) ??
        (n.data.params?.timeline_spec && typeof n.data.params.timeline_spec === 'object'
          ? (n.data.params.timeline_spec as Record<string, unknown>)
          : null) ??
        (outSpec && typeof outSpec === 'object' ? (outSpec as Record<string, unknown>) : null);
      if (spec && Array.isArray(spec.video_clips)) {
        timelineNodeIds.add(n.id);
        markAncestors(n.id);
        for (const refId of extractTimelineReferencedNodeIds(spec)) {
          markAncestors(refId);
        }
      } else if (Boolean(outSpec)) {
        timelineNodeIds.add(n.id);
        markAncestors(n.id);
      }
    }

    const hasDeliverableGraph = timelineNodeIds.size > 0;
    const baseTitleById = new Map<string, string>();
    if (hasDeliverableGraph) {
      for (const mn of mediaNodes) {
        baseTitleById.set(mn.id, normalizeDraftBaseTitle(mn.data.title));
      }
    }
    const found: DraftCandidateItem[] = [];

    for (const n of mediaNodes) {
      if (n.data.locked) continue;
      const rt = nodeRuntime[n.id];
      const isBusy =
        rt?.status === 'generating' ||
        rt?.status === 'queued' ||
        rt?.status === 'planning' ||
        rt?.status === 'needs_review' ||
        Boolean(awaitingApprovalNodeIds[n.id]) ||
        Boolean(rt?.lockedByAgent) ||
        Boolean(rt?.gracefulLanding);
      if (isBusy) continue;
      if (timelineNodeIds.has(n.id)) continue;

      const out = n.data.output;
      const rawOut = out as Record<string, unknown> | undefined;
      const hasMediaOutput = Boolean(
        out?.url ||
          out?.thumbnail_url ||
          (typeof out?.text === 'string' && out.text.trim().length > 0),
      );
      const isUploaded = Boolean(
        n.data.params?.is_uploaded ||
          n.data.params?.source === 'upload' ||
          rawOut?.source === 'upload' ||
          rawOut?.is_uploaded,
      );
      const hasPins = Boolean(
        (n.data.pinColors && n.data.pinColors.length > 0) || n.data.pinColor,
      );

      if (rt?.status === 'failed' || (Boolean(out?.error) && !hasMediaOutput)) {
        found.push({
          id: n.id,
          title: n.data.title || '未命名节点',
          modality: n.data.modality,
          reason: 'failed',
          reasonLabel: '失败',
        });
        continue;
      }

      if (!hasMediaOutput) {
        found.push({
          id: n.id,
          title: n.data.title || '未命名节点',
          modality: n.data.modality,
          reason: 'empty',
          reasonLabel: '空壳',
        });
        continue;
      }

      const incomingSources = incomingMap.get(n.id) ?? [];
      const inDeg = incomingSources.length;
      const outDeg = outgoingCount.get(n.id) ?? 0;

      let isSupersededSibling = false;
      if (hasDeliverableGraph && outDeg === 0 && !protectedIds.has(n.id) && !hasPins && !isUploaded) {
        const incomingSet = inDeg > 0 ? new Set(incomingSources) : null;
        const myBaseTitle = baseTitleById.get(n.id) || '';
        isSupersededSibling = mediaNodes.some((other) => {
          if (other.id === n.id || other.data.modality !== n.data.modality) return false;
          const otherActive =
            protectedIds.has(other.id) || (outgoingCount.get(other.id) ?? 0) > 0;
          if (!otherActive) return false;
          const sharesIncomingSource =
            incomingSet !== null &&
            (incomingMap.get(other.id) ?? []).some((srcId) => incomingSet.has(srcId));
          const sharesNormalizedTitle =
            Boolean(myBaseTitle) && (baseTitleById.get(other.id) || '') === myBaseTitle;
          return sharesIncomingSource || sharesNormalizedTitle;
        });
      }

      const isOrphanScratch =
        !protectedIds.has(n.id) &&
        !hasPins &&
        !isUploaded &&
        outDeg === 0 &&
        (hasDeliverableGraph
          ? (inDeg === 0 && mediaNodes.length > 1) || isSupersededSibling
          : inDeg === 0 && mediaNodes.length > 1);

      if (isOrphanScratch) {
        found.push({
          id: n.id,
          title: n.data.title || '未命名节点',
          modality: n.data.modality,
          reason: 'orphan',
          reasonLabel: isSupersededSibling ? '可清理旧版' : '未引用',
        });
      }
    }

    const order: Record<DraftCleanupReason, number> = { failed: 0, empty: 1, orphan: 2 };
    found.sort((a, b) => order[a.reason] - order[b.reason]);

    return { totalMediaCount: mediaNodes.length, candidates: found };
  }, [awaitingApprovalNodeIds, graphMetaVersion, nodeRuntime]);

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
    if (!open) return;
    const onDown = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (popoverRef.current && target && !popoverRef.current.contains(target)) {
        setOpen(false);
        setRuntimeHoveredDraftNodeIds([]);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, [open]);

  useEffect(() => {
    setOpen(false);
    setRuntimeHoveredDraftNodeIds([]);
  }, [activeCanvasId]);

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
    const primary = candidates
      .filter((c) => c.reason === 'failed' || c.reason === 'empty')
      .map((c) => c.id);
    setSelectedIds(primary.length > 0 ? primary : candidates.map((c) => c.id));
    setOpen(true);
  };

  if (!canEditActiveCanvas || !activeCanvasId || totalMediaCount === 0) {
    return null;
  }

  const candidateIdSet = new Set(candidates.map((c) => c.id));
  const validSelectedIds = selectedIds.filter((id) => candidateIdSet.has(id));
  const allSelected = candidates.length > 0 && validSelectedIds.length === candidates.length;

  const handleToggleItem = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );
  };

  const handleConfirmDelete = () => {
    if (validSelectedIds.length === 0) return;
    const count = validSelectedIds.length;
    setRuntimeHoveredDraftNodeIds([]);
    removeNodes(validSelectedIds);
    setOpen(false);
    setSelectedIds([]);
    showToast(`已清理 ${count} 个废弃草稿（可按 Ctrl+Z 撤销）`, 'success');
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
        title="展开查看并勾选可清理的失败、空壳或旧版草稿节点（不会直接删除，支持 Ctrl+Z 撤销）"
        className={`inline-flex h-8 items-center gap-1.5 rounded-full border px-3 text-[12px] font-medium shadow-lm-md backdrop-blur-xl transition-colors cursor-pointer ${
          open
            ? 'border-accent/45 bg-elevated text-fg'
            : candidates.length > 0
              ? 'border-line-strong/80 bg-elevated/90 text-fg-muted hover:border-line-strong hover:bg-elevated hover:text-fg'
              : 'border-line-strong/60 bg-elevated/80 text-fg-faint hover:bg-elevated hover:text-fg-muted'
        }`}
      >
        <Trash2 className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
        <span>可清理草稿</span>
        {candidates.length > 0 && (
          <span className="inline-flex h-4 min-w-[16px] items-center justify-center rounded-full bg-warn/18 px-1 text-[10px] font-semibold tabular-nums text-amber-800 dark:text-warn">
            {candidates.length}
          </span>
        )}
        <ChevronUp
          className={`h-3 w-3 shrink-0 opacity-70 transition-transform duration-150 ${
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
              {candidates.length > 0 && (
                <button
                  type="button"
                  onClick={() =>
                    setSelectedIds(allSelected ? [] : candidates.map((c) => c.id))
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

          {candidates.length === 0 ? (
            <div className="rounded-[8px] border border-line bg-panel/70 px-3 py-5 text-center text-[12px] text-fg-faint">
              画布很整洁，暂未发现失败、空壳或旧版草稿节点
            </div>
          ) : (
            <>
              <div
                onMouseLeave={() => setRuntimeHoveredDraftNodeIds([])}
                className="max-h-56 space-y-1 overflow-y-auto pr-0.5"
              >
                {candidates.map((item) => {
                  const checked = validSelectedIds.includes(item.id);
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
                        checked={checked}
                        onChange={() => handleToggleItem(item.id)}
                        className="h-3.5 w-3.5 shrink-0 accent-[var(--lm-accent)] cursor-pointer"
                      />
                      <ModIcon
                        className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                        strokeWidth={1.75}
                      />
                      <button
                        type="button"
                        onClick={() => handleToggleItem(item.id)}
                        title={item.title}
                        className="min-w-0 flex-1 truncate text-left font-medium text-fg cursor-pointer"
                      >
                        {item.title}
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
                <span className="text-[11px] text-fg-faint">支持 Ctrl+Z 撤销</span>
                <Button
                  variant="danger"
                  size="sm"
                  disabled={validSelectedIds.length === 0}
                  icon={<Trash2 className="h-3 w-3" />}
                  onClick={handleConfirmDelete}
                  className="!h-7 !px-2.5 !text-[11px]"
                >
                  删除所选 ({validSelectedIds.length})
                </Button>
              </div>
            </>
          )}
        </div>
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
          className="h-6 w-44 rounded-[6px] border border-accent bg-panel px-2 text-[12px] font-medium text-fg outline-none"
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
          className="inline-flex h-6 max-w-[220px] sm:max-w-[260px] items-center gap-1 rounded-full px-2 text-left text-[12px] font-semibold text-fg transition-colors hover:bg-hover cursor-pointer"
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
        <DraftCleanupToolbarButton />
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
            <Suspense fallback={<div aria-busy="true" className="h-full w-full bg-shell" />}>
              <MainChatDrawer willCollapse={willCollapse === 'reception'} />
            </Suspense>
          </ErrorBoundary>
        </div>
      </div>
    </div>
  );
}
