import { type MouseEvent, type ReactNode, useEffect, useRef, useState } from 'react';
import { ExternalLink, type LucideIcon, Lock, MessageSquare } from 'lucide-react';
import {
  NodeHeaderAgentBadge,
  NodeHeaderWaitingBadge,
} from '@/components/canvas/nodes/shared/NodeStatusBadges';
import { MODALITY_DOT_COLORS, PIN_SWATCHES } from '@/components/canvas/nodes/shared/nodeConstants';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { NodeModality, NodeStatus, NodeVersionItem, PinColor } from '@/types/canvas';

function inferModalityFromDefaultTitle(defaultTitle: string, explicit?: NodeModality): NodeModality {
  if (explicit) return explicit;
  const lower = defaultTitle.toLowerCase();
  if (lower.includes('text') || lower.includes('文')) return 'text';
  if (lower.includes('video') || lower.includes('视')) return 'video';
  if (lower.includes('audio') || lower.includes('音')) return 'audio';
  return 'image';
}

export function NodeLowDetailHeader({
  Icon: _Icon,
  modality,
  title,
  defaultTitle,
}: {
  Icon: LucideIcon;
  modality?: NodeModality;
  title?: string;
  defaultTitle: string;
}) {
  const resolvedModality = inferModalityFromDefaultTitle(defaultTitle, modality);
  return (
    <div
      style={{
        bottom: '100%',
        transformOrigin: 'bottom left',
        transform: 'scale(var(--lumen-inv-zoom, 1)) translateY(-6px)',
      }}
      className="pointer-events-none absolute left-0.5 flex items-center gap-1.5 whitespace-nowrap text-[12px] text-fg-muted/85 dark:text-fg-faint"
    >
      <span
        style={{ backgroundColor: MODALITY_DOT_COLORS[resolvedModality] }}
        className="h-1.5 w-1.5 shrink-0 rounded-full"
      />
      <span className="max-w-[160px] truncate font-medium select-none">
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
  progress: number;
  status: NodeStatus;
  versions: NodeVersionItem[];
  versionsCount?: number;
  versionsTrimmed?: boolean;
  activeVersion: number;
  versionMenuOpen: boolean;
  setVersionMenuOpen: (updater: boolean | ((prev: boolean) => boolean)) => void;
  versionMenuWidthClass?: string;
  extraBadge?: ReactNode;
  renderVersionContent?: (v: NodeVersionItem) => ReactNode;
  onContextMenu?: (e: MouseEvent<HTMLDivElement>) => void;
}

export function NodeHeaderBar({
  nodeId,
  title,
  defaultTitle,
  Icon: _Icon,
  modality,
  isSingleSelected,
  pinColors,
  locked,
  lockedByAgent,
  agentName,
  agentColor,
  isWaitingApproval,
  isBusy,
  progress,
  status,
  versions,
  versionsCount,
  versionsTrimmed,
  activeVersion,
  versionMenuOpen,
  setVersionMenuOpen,
  versionMenuWidthClass = 'w-44',
  extraBadge,
  renderVersionContent,
  onContextMenu,
}: NodeHeaderBarProps) {
  const resolvedModality = inferModalityFromDefaultTitle(defaultTitle, modality);
  const updateNodeData = useCanvasStore((s) => s.updateNodeData);
  const switchNodeActiveVersion = useCanvasStore((s) => s.switchNodeActiveVersion);
  const splitVersionToNewNode = useCanvasStore((s) => s.splitVersionToNewNode);
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const unresolvedCommentCount = useCanvasStore((s) =>
    s.currentView === 'canvas' ? (s.unresolvedCommentCountByNodeId[nodeId] ?? 0) : 0,
  );
  const editingCollabLabel = useRuntimeStore((s) => s.editingCollabLabelByNodeId[nodeId] ?? '');

  const [titleEditing, setTitleEditing] = useState(false);
  const [localTitle, setLocalTitle] = useState(title || defaultTitle);
  const cancellingRef = useRef(false);
  const titleEditingRef = useRef(false);
  const localTitleRef = useRef(title || defaultTitle);
  const latestServerTitleRef = useRef(title || defaultTitle);
  const defaultTitleRef = useRef(defaultTitle);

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
        if (clean !== latestServerTitleRef.current) {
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

  const handleCommitTitle = () => {
    titleEditingRef.current = false;
    setTitleEditing(false);
    const clean = localTitleRef.current.trim() || defaultTitle;
    localTitleRef.current = clean;
    setLocalTitle(clean);
    if (clean !== (title || defaultTitle)) {
      updateNodeData(nodeId, { title: clean });
    }
  };

  return (
    <div
      onPointerDown={(e) => e.stopPropagation()}
      onContextMenu={onContextMenu}
      style={{
        bottom: '100%',
        transformOrigin: 'bottom left',
        transform: 'scale(var(--lumen-inv-zoom, 1)) translateY(-6px)',
      }}
      className={`nodrag nopan absolute left-0.5 ${versionMenuOpen ? 'z-50' : 'z-10'} flex items-center gap-1.5 whitespace-nowrap text-[12px] transition-colors duration-150 ${
        isSingleSelected ? 'text-fg' : 'text-fg-muted/85 dark:text-fg-faint'
      }`}
    >
      <div className="flex min-w-0 items-center gap-1.5">
        <span
          style={{ backgroundColor: MODALITY_DOT_COLORS[resolvedModality] }}
          className="h-1.5 w-1.5 shrink-0 rounded-full"
        />
        {pinColors.map((pc) => (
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
            className="nodrag w-32 rounded-[6px] border border-accent bg-panel px-1.5 py-0.5 text-[12px] font-medium text-fg outline-none"
          />
        ) : (
          <span
            onDoubleClick={(e) => {
              e.stopPropagation();
              if (!canEditActiveCanvas || locked || lockedByAgent) return;
              cancellingRef.current = false;
              const initial = title || defaultTitle;
              localTitleRef.current = initial;
              titleEditingRef.current = true;
              setLocalTitle(initial);
              setTitleEditing(true);
            }}
            title={!canEditActiveCanvas || locked || lockedByAgent ? undefined : '双击重命名节点'}
            className="max-w-[180px] truncate font-medium select-none"
          >
            {title || defaultTitle}
          </span>
        )}
        {effectiveVersionCount > 1 && (
          <div data-lumen-popover="version" className="relative">
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                setVersionMenuOpen((v) => !v);
              }}
              title={`切换历史版本 (共 ${effectiveVersionCount} 版)`}
              className="nodrag inline-flex items-center rounded-[6px] px-1 py-0.5 text-[12px] font-medium tabular-nums text-fg-faint transition-colors hover:bg-control hover:text-fg cursor-pointer"
            >
              · v{activeVersion}
            </button>
            {versionMenuOpen && (
              <div
                onPointerDown={(e) => e.stopPropagation()}
                className={`lumen-anim-popover nodrag nowheel absolute top-full left-0 z-50 mt-1 max-h-56 overflow-y-auto ${versionMenuWidthClass} rounded-[10px] border border-line-strong bg-elevated p-1 shadow-lm-md`}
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
                        onClick={() => {
                          switchNodeActiveVersion(nodeId, v.version);
                          setVersionMenuOpen(false);
                        }}
                        className="flex min-w-0 flex-1 items-center gap-1.5 truncate text-left cursor-pointer"
                      >
                        {renderVersionContent ? (
                          renderVersionContent(v)
                        ) : (
                          <span className="truncate">v{v.version}</span>
                        )}
                      </button>
                      {canEditActiveCanvas && (
                        <button
                          type="button"
                          title={`将 v${v.version} 拆为新节点`}
                          onClick={() => {
                            splitVersionToNewNode(nodeId, v);
                            setVersionMenuOpen(false);
                          }}
                          className="rounded-[5px] p-0.5 text-fg-faint hover:bg-panel hover:text-fg cursor-pointer"
                        >
                          <ExternalLink className="h-3 w-3" strokeWidth={1.75} />
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        )}
        {(locked || lockedByAgent) && (
          <span title={lockedByAgent ? 'Agent 正在操作此节点' : '节点已锁定'}>
            <Lock className="h-3 w-3 shrink-0 text-warn" strokeWidth={1.75} />
          </span>
        )}
        {agentName && <NodeHeaderAgentBadge agentName={agentName} agentColor={agentColor} />}
      </div>

      <div className="flex shrink-0 items-center gap-1.5">
        {editingCollabLabel && (
          <span className="inline-flex items-center gap-1 rounded-[6px] border border-info/25 bg-info/12 px-1.5 py-0.5 text-[11px] font-medium text-info">
            <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-info animate-pulse" />
            <span>{editingCollabLabel} 编辑中</span>
          </span>
        )}
        {unresolvedCommentCount > 0 && (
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
        {extraBadge}
        {isWaitingApproval && <NodeHeaderWaitingBadge />}
        {isBusy && (
          <span className="inline-flex items-center gap-1 text-[12px] font-medium tabular-nums text-accent">
            · 生成中 {Math.max(8, progress)}%
          </span>
        )}
        {status === 'failed' && !isBusy && (
          <span className="rounded-[6px] border border-danger/25 bg-danger/12 px-1.5 py-0.5 text-[11px] font-medium text-danger">
            失败
          </span>
        )}
      </div>
    </div>
  );
}
