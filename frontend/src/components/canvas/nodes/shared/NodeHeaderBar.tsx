import { searchStatus } from '@/lib/nodeStatus';
import { requestVersionChange } from '@/store/versionReview';
import { type MouseEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useStore, useStoreApi } from '@xyflow/react';
import { type LucideIcon, Lock, MessageSquare } from 'lucide-react';
import {
  NodeHeaderAgentBadge,
  NodeHeaderWaitingBadge,
} from '@/components/canvas/nodes/shared/NodeStatusBadges';
import { PIN_SWATCHES } from '@/components/canvas/nodes/shared/nodeConstants';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { NodeModality, NodeStatus, NodeVersionItem, PinColor } from '@/types/canvas';

export function NodeLowDetailHeader({
  Icon,
  title,
  defaultTitle, status, waiting, playing,
}: {
  Icon: LucideIcon;
  modality?: NodeModality;
  title?: string;
  defaultTitle: string;
  status: NodeStatus;
  waiting: boolean;
  playing?: boolean;
}) {
  const state = searchStatus(status, waiting);
  const badge = state && { review: '待确认', failed: '失败', busy: '执行中' }[state];
  return (
    <div
      style={{
        bottom: '100%',
        transformOrigin: 'bottom left',
        transform: 'scale(var(--lumen-inv-zoom, 1)) translateY(-6px)',
        maxWidth: 'calc(100% / var(--lumen-inv-zoom, 1))',
      }}
      className="pointer-events-none absolute left-0.5 flex items-center gap-1.5 overflow-hidden whitespace-nowrap text-[12px] text-fg-muted/85 dark:text-fg-faint"
    >
      {playing && <span className="shrink-0 rounded bg-accent px-1 text-[11px] font-medium text-white">播放中</span>}
      {badge && <span className="shrink-0 rounded bg-panel px-1 text-[11px] font-medium text-fg">{badge}</span>}
      {!playing && !badge && <Icon className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />}
      <span className="min-w-0 max-w-[160px] truncate font-medium select-none">
        {title || defaultTitle}
      </span>
    </div>
  );
}

export interface NodeHeaderBarProps {
  nodeId: string;
  title?: string;
  defaultTitle: string;
  Icon: LucideIcon;
  modality?: NodeModality;
  isSingleSelected: boolean;
  pinColors: Exclude<PinColor, null>[];
  locked?: boolean;
  lockedByAgent: boolean;
  agentName?: string;
  agentColor?: string;
  isWaitingApproval: boolean;
  isBusy: boolean;
  gracefulLanding?: boolean;
  progress: number;
  status: NodeStatus;
  versions: NodeVersionItem[];
  versionsCount?: number;
  versionsTrimmed?: boolean;
  activeVersion: number;
  versionMenuOpen: boolean;
  setVersionMenuOpen: (updater: boolean | ((prev: boolean) => boolean)) => void;
  extraBadge?: ReactNode;
  renderVersionContent?: (v: NodeVersionItem) => ReactNode;
  onContextMenu?: (e: MouseEvent<HTMLDivElement>) => void;
}

export function NodeHeaderBar({
  nodeId,
  title,
  defaultTitle,
  Icon,
  isSingleSelected,
  pinColors,
  locked,
  lockedByAgent,
  agentName,
  agentColor,
  isWaitingApproval,
  isBusy,
  gracefulLanding,
  progress,
  status,
  versions,
  versionsCount,
  versionsTrimmed,
  activeVersion,
  versionMenuOpen,
  setVersionMenuOpen,
  extraBadge,
  renderVersionContent,
  onContextMenu,
}: NodeHeaderBarProps) {
  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const splitVersionToNewNode = useCanvasStore((s) => s.splitVersionToNewNode);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const unresolvedCommentCount = useCanvasStore((s) =>
    s.currentView === 'canvas' ? (s.unresolvedCommentCountByNodeId[nodeId] ?? 0) : 0,
  );
  const editingCollabLabel = useRuntimeStore((s) => s.editingCollabLabelByNodeId[nodeId] ?? '');
  const rfStore = useStoreApi();
  const isCompactZoom = useStore((s) => s.transform[2] < 0.45);

  const [titleEditing, setTitleEditing] = useState(false);
  const [localTitle, setLocalTitle] = useState(title || defaultTitle);
  const [versionMenuPos, setVersionMenuPos] = useState<{ top: number; left: number } | null>(null);
  const cancellingRef = useRef(false);
  const titleEditingRef = useRef(false);
  const localTitleRef = useRef(title || defaultTitle);
  const originalTitleRef = useRef(title || defaultTitle);
  const latestServerTitleRef = useRef(title || defaultTitle);
  const defaultTitleRef = useRef(defaultTitle);
  const versionTriggerRef = useRef<HTMLButtonElement | null>(null);
  const versionMenuRef = useRef<HTMLDivElement | null>(null);

  titleEditingRef.current = titleEditing;
  localTitleRef.current = localTitle;
  latestServerTitleRef.current = title || defaultTitle;
  defaultTitleRef.current = defaultTitle;

  const effectiveVersionCount = Math.max(versions.length, versionsCount ?? 0);

  useEffect(() => {
    if (!versionMenuOpen) return;
    if (versionsTrimmed || (versionsCount !== undefined && versionsCount > versions.length)) {
      void useCanvasStore.getState().loadNodeVersions(nodeId).catch(() => {});
    }
  }, [versionMenuOpen, versionsTrimmed, versionsCount, versions.length, nodeId]);

  useEffect(() => {
    if (!titleEditing) {
      setLocalTitle(title || defaultTitle);
    }
  }, [title, defaultTitle, titleEditing]);

  useEffect(() => {
    if (titleEditing && (locked || lockedByAgent)) {
      cancellingRef.current = true;
      titleEditingRef.current = false;
      setLocalTitle(title || defaultTitle);
      setTitleEditing(false);
    }
  }, [locked, lockedByAgent, title, defaultTitle, titleEditing]);

  useEffect(() => {
    return () => {
      if (titleEditingRef.current && !cancellingRef.current) {
        const clean = localTitleRef.current.trim() || defaultTitleRef.current;
        if (originalTitleRef.current === latestServerTitleRef.current && clean !== latestServerTitleRef.current) {
          useCanvasStore.getState().updateNodeData(nodeId, { title: clean });
        }
      }
    };
  }, [nodeId]);

  const handleCancelTitle = () => {
    cancellingRef.current = true;
    titleEditingRef.current = false;
    setLocalTitle(title || defaultTitle);
    setTitleEditing(false);
  };

  useEscapeLayer(titleEditing, handleCancelTitle, LAYERS.CONTEXT_PORTAL);
  useEscapeLayer(versionMenuOpen, () => setVersionMenuOpen(false), LAYERS.CONTEXT_PORTAL);

  useLayoutEffect(() => {
    if (!versionMenuOpen) {
      setVersionMenuPos(null);
      return;
    }
    const updatePosition = () => {
      const btn = versionTriggerRef.current;
      if (!btn) return;
      const rect = btn.getBoundingClientRect();
      const menuRect = versionMenuRef.current?.getBoundingClientRect();
      const estW = menuRect?.width || 264;
      const estH = Math.min(menuRect?.height || 232, 240);
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const left = Math.max(8, Math.min(rect.left, vw - estW - 8));
      const fitsBelow = rect.bottom + 6 + estH <= vh - 8;
      const top = fitsBelow
        ? rect.bottom + 6
        : Math.max(8, rect.top - estH - 6);
      const nextTop = Math.round(top);
      const nextLeft = Math.round(left);
      setVersionMenuPos((prev) =>
        prev && prev.top === nextTop && prev.left === nextLeft
          ? prev
          : { top: nextTop, left: nextLeft },
      );
    };
    updatePosition();
    const rafId = window.requestAnimationFrame(updatePosition);
    let transformRafId: number | null = null;
    const initTransform = rfStore.getState().transform;
    let lastTx = initTransform[0];
    let lastTy = initTransform[1];
    let lastZoom = initTransform[2];
    const scheduleUpdatePosition = () => {
      if (transformRafId !== null) return;
      transformRafId = window.requestAnimationFrame(() => {
        transformRafId = null;
        updatePosition();
      });
    };
    const unsubRf = rfStore.subscribe((state) => {
      const [tx, ty, zoom] = state.transform;
      if (tx !== lastTx || ty !== lastTy || zoom !== lastZoom) {
        lastTx = tx;
        lastTy = ty;
        lastZoom = zoom;
        scheduleUpdatePosition();
      }
    });
    const onPointerDown = (e: globalThis.PointerEvent) => {
      const target = e.target as Node | null;
      if (!target) return;
      if (versionTriggerRef.current?.contains(target)) return;
      if (versionMenuRef.current?.contains(target)) return;
      setVersionMenuOpen(false);
    };
    window.addEventListener('pointerdown', onPointerDown, true);
    window.addEventListener('resize', updatePosition);
    window.addEventListener('scroll', updatePosition, true);
    return () => {
      window.cancelAnimationFrame(rafId);
      if (transformRafId !== null) {
        window.cancelAnimationFrame(transformRafId);
      }
      unsubRf();
      window.removeEventListener('pointerdown', onPointerDown, true);
      window.removeEventListener('resize', updatePosition);
      window.removeEventListener('scroll', updatePosition, true);
    };
  }, [versionMenuOpen, setVersionMenuOpen, versions.length, rfStore]);

  const handleCommitTitle = () => {
    titleEditingRef.current = false;
    setTitleEditing(false);
    const clean = localTitleRef.current.trim() || defaultTitle;
    if (originalTitleRef.current !== latestServerTitleRef.current && clean !== latestServerTitleRef.current) {
      setLocalTitle(latestServerTitleRef.current);
      useRuntimeStore.getState().showToast('标题已被其他编辑修改，已保留最新标题', 'warning');
      return;
    }
    localTitleRef.current = clean;
    setLocalTitle(clean);
    if (clean !== (title || defaultTitle)) {
      updateNodeData(nodeId, { title: clean });
    }
  };

  const showRightBadges = Boolean(
    (!isCompactZoom && (editingCollabLabel || unresolvedCommentCount > 0 || extraBadge)) ||
      isWaitingApproval ||
      isBusy ||
      (status === 'failed' && !isBusy),
  );

  return (
    <div
      onPointerDown={(e) => e.stopPropagation()}
      onContextMenu={onContextMenu}
      style={{
        bottom: '100%',
        transformOrigin: 'bottom left',
        transform: 'scale(var(--lumen-inv-zoom, 1)) translateY(-6px)',
        maxWidth: 'calc(100% / var(--lumen-inv-zoom, 1))',
      }}
      className={`nodrag nopan absolute left-0.5 ${versionMenuOpen ? 'z-50' : 'z-10'} flex items-center gap-1.5 whitespace-nowrap text-[12px] transition-colors duration-150 ${
        isSingleSelected ? 'text-fg' : 'text-fg-muted/85 dark:text-fg-faint'
      }`}
    >
      <div className="flex min-w-0 flex-1 items-center gap-1.5 overflow-hidden">
        <Icon
          className={
            isSingleSelected
              ? 'h-3.5 w-3.5 shrink-0 opacity-85 transition-opacity duration-150'
              : 'h-3.5 w-3.5 shrink-0 transition-opacity duration-150'
          }
          strokeWidth={1.75}
        />
        {!isCompactZoom &&
          pinColors.map((pc) => (
            <span
              key={pc}
              className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                PIN_SWATCHES.find((s) => s.color === pc)?.cls ?? 'bg-emerald-500'
              }`}
            />
          ))}
        {titleEditing ? (
          <input
            autoFocus
            onFocus={(e) => e.currentTarget.select()}
            value={localTitle}
            onChange={(e) => {
              const v = e.target.value;
              localTitleRef.current = v;
              setLocalTitle(v);
            }}
            onBlur={() => {
              if (cancellingRef.current) {
                cancellingRef.current = false;
                return;
              }
              handleCommitTitle();
            }}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing || e.keyCode === 229) return;
              if (e.key === 'Enter') {
                e.preventDefault();
                e.stopPropagation();
                handleCommitTitle();
              } else if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                handleCancelTitle();
              }
            }}
            onClick={(e) => e.stopPropagation()}
            className="nodrag min-w-[72px] w-32 max-w-full rounded-[6px] border border-accent bg-panel px-1.5 py-0.5 text-[12px] font-medium text-fg outline-none"
          />
        ) : (
          <span
            onDoubleClick={(e) => {
              e.stopPropagation();
              if (!canEditActiveCanvas || locked || lockedByAgent) return;
              cancellingRef.current = false;
              const initial = title || defaultTitle;
              originalTitleRef.current = initial;
              localTitleRef.current = initial;
              titleEditingRef.current = true;
              setLocalTitle(initial);
              setTitleEditing(true);
            }}
            title={!canEditActiveCanvas || locked || lockedByAgent ? title || defaultTitle : `${title || defaultTitle}（双击重命名）`}
            className="min-w-[68px] max-w-[180px] flex-1 truncate font-medium select-none"
          >
            {title || defaultTitle}
          </span>
        )}
        {effectiveVersionCount > 1 && (
          <div data-lumen-popover="version" className="relative shrink-0">
            <button
              ref={versionTriggerRef}
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                setVersionMenuOpen((v) => !v);
              }}
              title={`查看与切换历史版本 (共 ${effectiveVersionCount} 版)`}
              className="nodrag inline-flex items-center rounded-[6px] px-1 py-0.5 text-[12px] font-medium tabular-nums text-fg-faint transition-colors hover:bg-control hover:text-fg cursor-pointer"
            >
              · v{activeVersion}
            </button>
            {versionMenuOpen &&
              versionMenuPos &&
              typeof document !== 'undefined' &&
              createPortal(
                <div
                  ref={versionMenuRef}
                  data-lumen-popover="version"
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => e.stopPropagation()}
                  style={{
                    position: 'fixed',
                    top: versionMenuPos.top,
                    left: versionMenuPos.left,
                    zIndex: LAYERS.CONTEXT_PORTAL,
                  }}
                  className="lumen-anim-popover nodrag nowheel max-h-56 w-[264px] max-w-[calc(100vw-16px)] overflow-y-auto rounded-[10px] border border-line-strong bg-elevated p-1 shadow-lm-md"
                >
                  {versions.map((v) => {
                    const isCurr = v.version === activeVersion;
                    return (
                      <div
                        key={v.version}
                        className={`flex items-center justify-between gap-1.5 rounded-[7px] px-2 py-1 text-[11px] tabular-nums ${
                          isCurr
                            ? 'bg-control font-medium text-fg'
                            : 'text-fg-muted hover:bg-hover hover:text-fg'
                        }`}
                      >
                        <button
                          type="button"
                          aria-label={`只看 v${v.version}`}
                          title={`只看 v${v.version}，不更改主版`}
                          onClick={() => {
                            useRuntimeStore.getState().openFullscreenNode(nodeId, false, v.version);
                            setVersionMenuOpen(false);
                          }}
                          className="flex min-w-0 flex-1 items-center gap-1.5 truncate text-left cursor-pointer"
                        >
                          <span className="shrink-0 text-fg-muted">只看</span>
                          {renderVersionContent ? (
                            renderVersionContent(v)
                          ) : (
                            <span className="truncate">v{v.version}</span>
                          )}
                        </button>
                        {isCurr ? (
                          <span className="px-1 text-fg-muted">主版</span>
                        ) : canEditActiveCanvas && !locked && !lockedByAgent && (
                          <button
                            type="button"
                            aria-label={`将 v${v.version} 设为主版`}
                            onClick={() => {
                              setVersionMenuOpen(false);
                              requestVersionChange(nodeId, v.version, 'header');
                            }}
                            className="cursor-pointer rounded-[5px] px-1.5 py-1 hover:bg-panel hover:text-fg"
                          >设为主版</button>
                        )}
                        {canEditActiveCanvas && (
                          <button
                            type="button"
                            aria-label={`另存 v${v.version} 为新节点`}
                            title={`另存 v${v.version} 为新节点`}
                            onClick={() => {
                              splitVersionToNewNode(nodeId, v);
                              setVersionMenuOpen(false);
                            }}
                            className="rounded-[5px] px-1.5 py-1 text-fg-muted hover:bg-panel hover:text-fg cursor-pointer"
                          >
                            另存
                          </button>
                        )}
                      </div>
                    );
                  })}
                </div>,
                document.body,
              )}
          </div>
        )}
        {(locked || lockedByAgent) && (
          <span className="shrink-0" title={lockedByAgent ? 'Agent 正在操作此节点' : '节点已锁定'}>
            <Lock className="h-3 w-3 shrink-0 text-warn" strokeWidth={1.75} />
          </span>
        )}
        {!isCompactZoom && agentName && (
          <span className="min-w-0 shrink overflow-hidden">
            <NodeHeaderAgentBadge agentName={agentName} agentColor={agentColor} />
          </span>
        )}
      </div>

      {showRightBadges && (
        <div className="flex min-w-0 shrink items-center gap-1.5 overflow-hidden">
          {!isCompactZoom && editingCollabLabel && (
            <span className="inline-flex items-center gap-1 rounded-[6px] border border-info/25 bg-info/12 px-1.5 py-0.5 text-[11px] font-medium text-info">
              <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-info animate-pulse" />
              <span>{editingCollabLabel} 编辑中</span>
            </span>
          )}
          {!isCompactZoom && unresolvedCommentCount > 0 && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                useRuntimeStore.getState().openCommentsModal(true, nodeId);
              }}
              title={`查看该节点的 ${unresolvedCommentCount} 条待处理审片批注`}
              className="nodrag inline-flex items-center gap-1 rounded-[6px] border border-warn/30 bg-warn/12 px-1.5 py-0.5 text-[11px] font-medium tabular-nums text-amber-800 transition-colors hover:bg-warn/20 dark:text-warn cursor-pointer"
            >
              <MessageSquare className="h-2.5 w-2.5 shrink-0" strokeWidth={1.75} />
              <span>{unresolvedCommentCount}</span>
            </button>
          )}
          {!isCompactZoom && extraBadge}
          {isWaitingApproval && <NodeHeaderWaitingBadge />}
          {isBusy &&
            ((status === 'generating' || status === 'queued') && gracefulLanding ? (
              <span className="inline-flex items-center gap-1 text-[12px] font-medium tabular-nums text-warn">
                · 收尾落盘中 {progress > 0 && `${progress}%`}
              </span>
            ) : (
              <span className="inline-flex items-center gap-1 text-[12px] font-medium tabular-nums text-accent">
                · {status === 'queued' ? '排队中' : '生成中'} {progress > 0 && `${progress}%`}
              </span>
            ))}
          {status === 'failed' && !isBusy && (
            <span className="rounded-[6px] border border-danger/25 bg-danger/12 px-1.5 py-0.5 text-[11px] font-medium text-danger">
              失败
            </span>
          )}
        </div>
      )}
    </div>
  );
}
