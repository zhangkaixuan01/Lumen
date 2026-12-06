import { useEffect, useMemo, useState } from 'react';
import {
  ArrowUpRight,
  Check,
  Clock,
  Crosshair,
  HelpCircle,
  Loader2,
  Lock,
  Trash2,
  X,
} from 'lucide-react';
import {
  formatCostCny,
  MODALITY_DOT_COLORS,
  MODALITY_ICONS,
} from '@/components/chat/chatHelpers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { AgentConfirmItem, NodeModality, TaskBoardItem } from '@/types/canvas';

export interface SelectiveApproveOptions {
  approvedTaskIds: string[];
  skippedTaskIds: string[];
}

export function InlineWaitingApprovalBanner({
  runId,
  approvingRunId,
  rejectingRunId,
  onApprove,
  onReject,
  onFocusNode,
  tasks,
  readOnly = false,
  className = '',
}: {
  runId: string;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onApprove: (runId: string, opts?: SelectiveApproveOptions) => void;
  onReject: (runId: string) => void;
  onFocusNode?: (nodeId: string) => void;
  tasks?: TaskBoardItem[];
  readOnly?: boolean;
  className?: string;
}) {
  const storeTasks = useRuntimeStore((s) => s.taskBoard);
  const nodeLockAndModalitySig = useCanvasStore((s) => {
    let sig = '';
    for (const n of s.nodes) {
      if (n.type === 'mediaNode' && !n.hidden) {
        sig += `${n.id}:${n.data.modality}:${n.data.locked ? 1 : 0}|`;
      }
    }
    return sig;
  });

  const nodeInfoById = useMemo(() => {
    const map = new Map<string, { modality: NodeModality; locked: boolean }>();
    if (!nodeLockAndModalitySig) return map;
    for (const seg of nodeLockAndModalitySig.split('|')) {
      if (!seg) continue;
      const [id, mod, lockedFlag] = seg.split(':');
      if (!id) continue;
      const modality: NodeModality =
        mod === 'text' || mod === 'image' || mod === 'video' || mod === 'audio'
          ? mod
          : 'image';
      map.set(id, { modality, locked: lockedFlag === '1' });
    }
    return map;
  }, [nodeLockAndModalitySig]);

  const sourceTasks = tasks && tasks.length > 0 ? tasks : storeTasks;

  const pendingTasks = useMemo(() => {
    const runTasks = sourceTasks.filter((t) => !t.runId || t.runId === runId);
    const explicitAwaiting = runTasks.filter(
      (t) =>
        t.awaitingApproval &&
        t.status !== 'completed' &&
        t.status !== 'cancelled' &&
        t.status !== 'failed',
    );
    if (explicitAwaiting.length > 0) return explicitAwaiting;
    return runTasks.filter((t) => t.status === 'pending');
  }, [runId, sourceTasks]);

  const [uncheckedIds, setUncheckedIds] = useState<Set<string>>(() => new Set());

  useEffect(() => {
    setUncheckedIds(new Set());
  }, [runId]);

  const { lockedTaskIds, directSkipIds, cascadedSkipIds, approvedTasks, skippedTasks } =
    useMemo(() => {
      const locked = new Set<string>();
      const direct = new Set<string>();
      for (const t of pendingTasks) {
        const isLocked = Boolean(
          t.targetNodeId && nodeInfoById.get(t.targetNodeId)?.locked,
        );
        if (isLocked) {
          locked.add(t.id);
          direct.add(t.id);
        } else if (uncheckedIds.has(t.id)) {
          direct.add(t.id);
        }
      }

      const cascaded = new Set<string>();
      let changed = true;
      while (changed) {
        changed = false;
        for (const t of pendingTasks) {
          if (direct.has(t.id) || cascaded.has(t.id)) continue;
          const deps = t.dependsOn ?? [];
          if (deps.some((depId) => direct.has(depId) || cascaded.has(depId))) {
            cascaded.add(t.id);
            changed = true;
          }
        }
      }

      const approved = pendingTasks.filter(
        (t) => !direct.has(t.id) && !cascaded.has(t.id),
      );
      const skipped = pendingTasks.filter(
        (t) => direct.has(t.id) || cascaded.has(t.id),
      );
      return {
        lockedTaskIds: locked,
        directSkipIds: direct,
        cascadedSkipIds: cascaded,
        approvedTasks: approved,
        skippedTasks: skipped,
      };
    }, [nodeInfoById, pendingTasks, uncheckedIds]);

  const isBusy = approvingRunId === runId || rejectingRunId === runId;

  if (pendingTasks.length === 0) {
    return (
      <div
        className={`flex flex-wrap items-center justify-between gap-2 rounded-[8px] border border-warn/30 bg-warn/10 px-3 py-2 text-[12px] ${className}`}
      >
        <span className="font-medium text-fg">智能模式暂停：确认继续生成后续节点？</span>
        {readOnly ? (
          <span className="shrink-0 text-[12px] font-medium text-warn">
            等待编辑者确认…
          </span>
        ) : (
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              disabled={isBusy}
              onClick={() => onReject(runId)}
              className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
            >
              {rejectingRunId === runId && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>跳过生成</span>
            </button>
            <button
              type="button"
              disabled={isBusy}
              onClick={() => onApprove(runId)}
              className="lm-press inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] bg-accent px-2.5 text-[12px] font-medium text-accent-fg transition hover:bg-accent-hover disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
            >
              {approvingRunId === runId && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>{approvingRunId === runId ? '确认中...' : '全部生成'}</span>
            </button>
          </div>
        )}
      </div>
    );
  }

  const unlockedSelectableTasks = pendingTasks.filter((t) => !lockedTaskIds.has(t.id));
  const allSelectableChecked =
    unlockedSelectableTasks.length > 0 &&
    unlockedSelectableTasks.every((t) => !uncheckedIds.has(t.id));

  const selectedCount = approvedTasks.length;
  const selectedTotalCny = approvedTasks.reduce(
    (sum, t) => sum + (typeof t.estimatedCny === 'number' ? t.estimatedCny : 0),
    0,
  );
  const hasAnyPrice = pendingTasks.some(
    (t) => typeof t.estimatedCny === 'number' && t.estimatedCny > 0,
  );

  const toggleTask = (taskId: string) => {
    if (readOnly || isBusy || lockedTaskIds.has(taskId) || cascadedSkipIds.has(taskId)) {
      return;
    }
    setUncheckedIds((prev) => {
      const next = new Set(prev);
      if (next.has(taskId)) {
        next.delete(taskId);
      } else {
        next.add(taskId);
      }
      return next;
    });
  };

  return (
    <div
      className={`rounded-[10px] border border-warn/35 bg-warn/8 p-3 text-[12px] ${className}`}
    >
      <div className="mb-2 flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          <Clock className="h-3.5 w-3.5 shrink-0 text-warn" strokeWidth={1.75} />
          <span className="truncate font-semibold text-fg">
            智能模式待确认（共 {pendingTasks.length} 项生成）
          </span>
        </div>
        {!readOnly && unlockedSelectableTasks.length > 1 && (
          <button
            type="button"
            disabled={isBusy}
            onClick={() => {
              if (allSelectableChecked) {
                setUncheckedIds(new Set(unlockedSelectableTasks.map((t) => t.id)));
              } else {
                setUncheckedIds(new Set());
              }
            }}
            className="shrink-0 text-[11px] font-medium text-fg-muted hover:text-fg disabled:opacity-50 cursor-pointer"
          >
            {allSelectableChecked ? '全不选' : '全选'}
          </button>
        )}
      </div>

      <div className="max-h-52 space-y-1.5 overflow-y-auto pr-0.5">
        {pendingTasks.map((task) => {
          const isLocked = lockedTaskIds.has(task.id);
          const isCascaded = cascadedSkipIds.has(task.id);
          const isSkipped = directSkipIds.has(task.id) || isCascaded;
          const isChecked = !isSkipped;
          const resolvedModality: NodeModality =
            task.modality ??
            (task.targetNodeId ? nodeInfoById.get(task.targetNodeId)?.modality : undefined) ??
            'image';
          const ModIcon = MODALITY_ICONS[resolvedModality];
          const dotColor = MODALITY_DOT_COLORS[resolvedModality];
          const checkboxDisabled = readOnly || isBusy || isLocked || isCascaded;

          return (
            <div
              key={task.id}
              onClick={() => {
                if (!checkboxDisabled) toggleTask(task.id);
              }}
              className={`flex items-center justify-between gap-2 rounded-[8px] border px-2.5 py-1.5 transition-colors ${
                isChecked
                  ? 'border-line bg-panel text-fg hover:border-line-strong'
                  : 'border-line/70 bg-control/60 text-fg-muted'
              } ${checkboxDisabled ? 'cursor-default' : 'cursor-pointer'}`}
            >
              <div className="flex min-w-0 flex-1 items-center gap-2">
                <button
                  type="button"
                  role="checkbox"
                  aria-checked={isChecked}
                  disabled={checkboxDisabled}
                  onClick={(e) => {
                    e.stopPropagation();
                    toggleTask(task.id);
                  }}
                  className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-[4px] border transition-colors ${
                    isChecked
                      ? 'border-accent bg-accent text-accent-fg'
                      : 'border-line-strong bg-control text-transparent'
                  } ${checkboxDisabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'}`}
                >
                  <Check className="h-3 w-3" strokeWidth={2.5} />
                </button>

                <span className="relative flex h-5 w-5 shrink-0 items-center justify-center rounded-[5px] bg-control">
                  <ModIcon className="h-3 w-3 text-fg-muted" strokeWidth={1.75} />
                  <span
                    className="pointer-events-none absolute -right-0.5 -bottom-0.5 h-1.5 w-1.5 rounded-full ring-1 ring-black/20"
                    style={{ backgroundColor: dotColor }}
                  />
                </span>

                <span
                  title={task.title}
                  className={`truncate text-[12px] ${
                    isChecked ? 'font-medium text-fg' : 'line-through opacity-75'
                  }`}
                >
                  {task.title}
                </span>
              </div>

              <div className="flex shrink-0 items-center gap-1.5">
                {isLocked && (
                  <span className="inline-flex items-center gap-0.5 rounded-[5px] border border-line bg-control px-1.5 py-0.5 text-[10px] font-medium text-fg-faint">
                    <Lock className="h-2.5 w-2.5" strokeWidth={1.75} />
                    <span>已锁定</span>
                  </span>
                )}
                {!isLocked && isCascaded && (
                  <span className="rounded-[5px] border border-warn/30 bg-warn/12 px-1.5 py-0.5 text-[10px] font-medium text-warn">
                    随上游一并跳过
                  </span>
                )}
                {typeof task.estimatedCny === 'number' && task.estimatedCny > 0 && (
                  <span
                    className={`rounded-[5px] border px-1.5 py-0.5 font-mono text-[11px] tabular-nums ${
                      isChecked
                        ? 'border-line bg-control text-fg-muted'
                        : 'border-line/60 bg-control/50 text-fg-faint line-through'
                    }`}
                  >
                    约 ¥{formatCostCny(task.estimatedCny)}
                  </span>
                )}
                {task.targetNodeId && onFocusNode && (
                  <button
                    type="button"
                    title="定位到该画布节点"
                    onClick={(e) => {
                      e.stopPropagation();
                      onFocusNode(task.targetNodeId!);
                    }}
                    className="flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-faint transition-colors hover:bg-control hover:text-fg cursor-pointer"
                  >
                    <Crosshair className="h-3 w-3" strokeWidth={1.75} />
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>

      <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 pt-0.5">
        <span className="text-[11px] text-fg-muted tabular-nums">
          {selectedCount === 0
            ? '当前未勾选任何节点'
            : skippedTasks.length > 0
              ? `已选 ${selectedCount} 项 · 跳过 ${skippedTasks.length} 项`
              : `已全选 ${selectedCount} 项`}
        </span>

        {readOnly ? (
          <span className="shrink-0 text-[12px] font-medium text-warn">
            等待编辑者确认…
          </span>
        ) : (
          <div className="flex items-center gap-1.5">
            {selectedCount > 0 && (
              <button
                type="button"
                disabled={isBusy}
                onClick={() => onReject(runId)}
                className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
              >
                {rejectingRunId === runId && <Loader2 className="h-3 w-3 animate-spin" />}
                <span>全部跳过</span>
              </button>
            )}
            <button
              type="button"
              disabled={isBusy}
              onClick={() => {
                if (selectedCount === 0) {
                  onReject(runId);
                  return;
                }
                onApprove(runId, {
                  approvedTaskIds: approvedTasks.map((t) => t.id),
                  skippedTaskIds: skippedTasks.map((t) => t.id),
                });
              }}
              className={`lm-press inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] px-2.5 text-[12px] font-medium transition disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed ${
                selectedCount === 0
                  ? 'border border-line-strong bg-control text-fg hover:bg-hover'
                  : 'bg-accent text-accent-fg hover:bg-accent-hover'
              }`}
            >
              {isBusy && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>
                {selectedCount === 0
                  ? rejectingRunId === runId
                    ? '跳过中...'
                    : '全部跳过'
                  : approvingRunId === runId
                    ? '确认中...'
                    : hasAnyPrice
                      ? `批准所选 (${selectedCount} · 约 ¥${formatCostCny(selectedTotalCny)})`
                      : `批准所选 (${selectedCount})`}
              </span>
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

export function DrawerDeleteConfirmationCards({
  confirmations,
  confirmingRequestId,
  onFocusNode,
  onConfirmRequest,
  readOnly = false,
}: {
  confirmations: AgentConfirmItem[];
  confirmingRequestId: string | null;
  onFocusNode: (nodeId: string) => void;
  onConfirmRequest: (runId: string, requestId: string, approve: boolean) => void;
  readOnly?: boolean;
}) {
  if (confirmations.length === 0) return null;

  return (
    <div className="space-y-2.5">
      {confirmations.map((conf) => {
        const isBusy = confirmingRequestId === conf.requestId;
        if (conf.status !== 'pending') {
          return (
            <div
              key={conf.requestId}
              className="flex items-center justify-between rounded-[8px] border border-line bg-panel px-3 py-2 text-[12px] text-fg-muted"
            >
              <span className="truncate">{conf.message}</span>
              <span
                className={`ml-2 shrink-0 rounded-[6px] border px-1.5 py-0.5 text-[11px] leading-none font-medium ${
                  conf.status === 'approved'
                    ? 'border-ok/25 bg-ok/12 text-ok'
                    : 'border-line bg-control text-fg-faint'
                }`}
              >
                {conf.status === 'approved' ? '已确认删除' : '已取消'}
              </span>
            </div>
          );
        }
        return (
          <div
            key={conf.requestId}
            className="lumen-anim-msg rounded-[12px] border border-warn/35 bg-panel p-3.5 shadow-lm-sm"
          >
            <div className="flex items-start gap-2.5">
              <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] bg-warn/14 text-warn">
                <Trash2 className="h-3.5 w-3.5" strokeWidth={1.75} />
              </span>
              <div className="min-w-0 flex-1">
                <div className="text-[13px] font-semibold text-fg">
                  确认删除有内容的节点
                </div>
                <p className="mt-0.5 text-[12px] leading-relaxed text-fg-muted">
                  {conf.message}
                </p>
                {conf.titles.length > 0 && (
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {conf.titles.map((title, tIdx) => {
                      const nid = conf.nodeIds[tIdx];
                      return (
                        <button
                          key={`${conf.requestId}_t_${tIdx}`}
                          type="button"
                          onClick={() => {
                            if (nid) onFocusNode(nid);
                          }}
                          className="rounded-[6px] border border-line bg-control px-2 py-0.5 text-[12px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer"
                        >
                          {title}
                        </button>
                      );
                    })}
                  </div>
                )}
                <div className="mt-3 flex items-center justify-end gap-2">
                  {readOnly ? (
                    <span className="text-[12px] font-medium text-warn">
                      等待编辑者确认…
                    </span>
                  ) : (
                    <>
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => onConfirmRequest(conf.runId, conf.requestId, false)}
                        className="h-7 rounded-[8px] border border-line bg-control px-3 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer"
                      >
                        取消
                      </button>
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => onConfirmRequest(conf.runId, conf.requestId, true)}
                        className="lm-press inline-flex h-7 items-center gap-1 rounded-[8px] bg-danger px-3 text-[12px] font-medium text-white transition hover:opacity-92 disabled:opacity-50 cursor-pointer"
                      >
                        {isBusy && <Loader2 className="h-3 w-3 animate-spin" />}
                        <span>确认删除</span>
                      </button>
                    </>
                  )}
                </div>
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}

export function FloatingDeleteConfirmationCards({
  confirmations,
  confirmingRequestId,
  onFocusNode,
  onConfirmDelete,
  readOnly = false,
}: {
  confirmations: AgentConfirmItem[];
  confirmingRequestId: string | null;
  onFocusNode: (nodeId: string) => void;
  onConfirmDelete: (runId: string, requestId: string, approve: boolean) => void;
  readOnly?: boolean;
}) {
  return (
    <>
      {confirmations.map((conf) => {
        const isBusy = confirmingRequestId === conf.requestId;
        const nodeCount = conf.nodeIds.length || conf.titles.length || 1;
        return (
          <div
            key={conf.requestId}
            onClick={(e) => e.stopPropagation()}
            className="lumen-anim-pill-float pointer-events-auto w-full rounded-[12px] border border-warn/35 bg-elevated p-3.5 shadow-lm-md"
          >
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="flex min-w-0 items-start gap-2.5">
                <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] bg-warn/14 text-warn">
                  <Trash2 className="h-3.5 w-3.5" strokeWidth={1.75} />
                </span>
                <div className="min-w-0">
                  <div className="text-[13px] font-semibold text-fg tabular-nums">
                    确认删除 {nodeCount} 个有内容的节点？
                  </div>
                  <p className="mt-0.5 text-[12px] leading-relaxed text-fg-muted">
                    {conf.message}
                  </p>
                  {conf.titles.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {conf.titles.map((t, idx) => {
                        const nid = conf.nodeIds[idx];
                        return (
                          <button
                            key={`${conf.requestId}_${idx}`}
                            type="button"
                            onClick={() => {
                              if (nid) onFocusNode(nid);
                            }}
                            className="rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] font-medium text-fg hover:border-line-strong hover:bg-hover cursor-pointer"
                          >
                            {t}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              </div>

              <div className="ml-auto flex shrink-0 items-center gap-1.5">
                {readOnly ? (
                  <span className="rounded-[8px] bg-warn/12 px-2.5 py-1.5 text-[12px] font-medium text-warn">
                    等待编辑者确认…
                  </span>
                ) : (
                  <>
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => onConfirmDelete(conf.runId, conf.requestId, false)}
                      className="h-8 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer"
                    >
                      取消
                    </button>
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => onConfirmDelete(conf.runId, conf.requestId, true)}
                      className="lm-press inline-flex h-8 items-center gap-1 rounded-[8px] bg-danger px-3 text-[12px] font-medium text-white transition hover:opacity-92 disabled:opacity-50 cursor-pointer"
                    >
                      {isBusy && <Loader2 className="h-3 w-3 animate-spin" />}
                      <span>确认删除</span>
                    </button>
                  </>
                )}
              </div>
            </div>
          </div>
        );
      })}
    </>
  );
}

export function FloatingWaitingApprovalCard({
  approvalRunId,
  approvalTitles,
  minimized,
  setMinimized,
  approvingRunId,
  rejectingRunId,
  onOpenDrawer,
  onApprove,
  onReject,
  readOnly = false,
}: {
  approvalRunId: string;
  approvalTitles: string[];
  minimized: boolean;
  setMinimized: (minimized: boolean) => void;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onOpenDrawer: () => void;
  onApprove: (runId: string, opts?: SelectiveApproveOptions) => void;
  onReject: (runId: string) => void;
  readOnly?: boolean;
}) {
  const storeTasks = useRuntimeStore((s) => s.taskBoard);
  const runAwaitingTasks = useMemo(() => {
    const runTasks = storeTasks.filter((t) => !t.runId || t.runId === approvalRunId);
    const awaiting = runTasks.filter(
      (t) =>
        t.awaitingApproval &&
        t.status !== 'completed' &&
        t.status !== 'cancelled' &&
        t.status !== 'failed',
    );
    return awaiting.length > 0
      ? awaiting
      : runTasks.filter((t) => t.status === 'pending');
  }, [approvalRunId, storeTasks]);

  const totalEstCny = useMemo(
    () =>
      runAwaitingTasks.reduce(
        (sum, t) => sum + (typeof t.estimatedCny === 'number' ? t.estimatedCny : 0),
        0,
      ),
    [runAwaitingTasks],
  );
  const hasPrice = runAwaitingTasks.some(
    (t) => typeof t.estimatedCny === 'number' && t.estimatedCny > 0,
  );
  const itemCount = Math.max(1, runAwaitingTasks.length || approvalTitles.length);

  if (minimized) {
    return (
      <button
        type="button"
        onClick={() => setMinimized(false)}
        className="lumen-anim-pill-float pointer-events-auto inline-flex h-8 items-center gap-2 rounded-[8px] border border-warn/35 bg-elevated px-3 text-[12px] font-medium text-warn shadow-lm-md transition-colors hover:bg-control cursor-pointer tabular-nums"
      >
        <Clock className="h-3.5 w-3.5 animate-pulse text-warn" strokeWidth={1.75} />
        <span>
          {readOnly
            ? `待编辑者确认生成（${itemCount} 项）· 点击展开查看`
            : `待确认生成（${itemCount} 项${hasPrice ? ` · 约 ¥${formatCostCny(totalEstCny)}` : ''}）· 点击展开处理`}
        </span>
      </button>
    );
  }

  return (
    <div
      onClick={(e) => e.stopPropagation()}
      className="lumen-anim-pill-float pointer-events-auto w-full rounded-[12px] border border-warn/35 bg-elevated p-3.5 shadow-lm-md"
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <HelpCircle className="h-4 w-4 shrink-0 text-warn" strokeWidth={1.75} />
          <span className="truncate text-[13px] font-semibold text-fg tabular-nums">
            智能模式待确认（{itemCount} 项生成节点已就绪
            {hasPrice ? ` · 约 ¥${formatCostCny(totalEstCny)}` : ''}）
          </span>
        </div>
        <button
          type="button"
          title="收起为提示条"
          onClick={() => setMinimized(true)}
          className="flex h-6 w-6 items-center justify-center rounded-[6px] text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.75} />
        </button>
      </div>

      {runAwaitingTasks.length > 0 ? (
        <div className="mt-2 flex flex-wrap gap-1.5">
          {runAwaitingTasks.slice(0, 5).map((t) => (
            <span
              key={t.id}
              className="inline-flex items-center gap-1 rounded-[6px] border border-warn/25 bg-warn/10 px-2 py-0.5 text-[12px] font-medium text-fg tabular-nums"
            >
              <span>{t.title}</span>
              {typeof t.estimatedCny === 'number' && t.estimatedCny > 0 && (
                <span className="font-mono text-[11px] text-fg-muted">
                  · ¥{formatCostCny(t.estimatedCny)}
                </span>
              )}
            </span>
          ))}
          {runAwaitingTasks.length > 5 && (
            <span className="px-1 py-0.5 text-[11px] text-fg-faint tabular-nums">
              +{runAwaitingTasks.length - 5}
            </span>
          )}
        </div>
      ) : approvalTitles.length > 0 ? (
        <div className="mt-2 flex flex-wrap gap-1.5">
          {approvalTitles.slice(0, 5).map((t, idx) => (
            <span
              key={`${approvalRunId}_t_${idx}`}
              className="rounded-[6px] border border-warn/25 bg-warn/10 px-2 py-0.5 text-[12px] font-medium text-fg"
            >
              {t}
            </span>
          ))}
          {approvalTitles.length > 5 && (
            <span className="px-1 py-0.5 text-[11px] text-fg-faint tabular-nums">
              +{approvalTitles.length - 5}
            </span>
          )}
        </div>
      ) : null}

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={onOpenDrawer}
          className="inline-flex items-center gap-1 rounded-[6px] px-2 py-1 text-[12px] font-medium text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
        >
          <span>{readOnly ? '查看详情' : '分节点勾选'}</span>
          <ArrowUpRight className="h-3.5 w-3.5" strokeWidth={1.75} />
        </button>

        {readOnly ? (
          <span className="rounded-[8px] bg-warn/12 px-3 py-1.5 text-[12px] font-medium text-warn">
            等待编辑者确认…
          </span>
        ) : (
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={rejectingRunId === approvalRunId || approvingRunId === approvalRunId}
              onClick={() => onReject(approvalRunId)}
              className="inline-flex h-8 items-center gap-1 rounded-[8px] border border-line bg-control px-3 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer"
            >
              {rejectingRunId === approvalRunId && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>跳过生成</span>
            </button>
            <button
              type="button"
              disabled={approvingRunId === approvalRunId || rejectingRunId === approvalRunId}
              onClick={() => onApprove(approvalRunId)}
              className="lm-press inline-flex h-8 items-center gap-1 rounded-[8px] bg-accent px-3.5 text-[12px] font-medium text-accent-fg transition hover:bg-accent-hover disabled:opacity-50 cursor-pointer tabular-nums"
            >
              {approvingRunId === approvalRunId && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>
                {approvingRunId === approvalRunId
                  ? '启动中...'
                  : hasPrice
                    ? `全部生成 (约 ¥${formatCostCny(totalEstCny)})`
                    : '全部生成'}
              </span>
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
