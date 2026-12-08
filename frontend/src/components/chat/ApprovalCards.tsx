import { useEffect, useMemo, useState } from 'react';
import {
  ArrowUpRight,
  Check,
  Clock,
  Crosshair,
  HelpCircle,
  Loader2,
  Lock,
  Sparkles,
  Trash2,
  X,
  Zap,
} from 'lucide-react';
import {
  formatCostCny,
  MODALITY_DOT_COLORS,
  MODALITY_ICONS,
} from '@/components/chat/chatHelpers';
import {
  ECONOMY_NODE_MODEL_BY_MODALITY,
  estimateGenerationCostCny,
  getNextCycledNodeModel,
  getShortNodeModelLabel,
  isFlashNodeModel,
  QUALITY_NODE_MODEL_BY_MODALITY,
  resolveCanonicalNodeModel,
} from '@/config/models';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { AgentConfirmItem, NodeModality, TaskBoardItem } from '@/types/canvas';

export interface SelectiveApproveOptions {
  approvedTaskIds?: string[];
  skippedTaskIds?: string[];
  taskModels?: Record<string, string>;
}

function applyTaskModelSwitch(
  task: TaskBoardItem,
  modality: 'image' | 'video',
  nextModel: string,
  mergedParams: Record<string, unknown>,
) {
  const nextEst = estimateGenerationCostCny(modality, nextModel, mergedParams);
  useRuntimeStore.getState().updateTaskBoardItem(task.id, {
    modelSpec: nextModel,
    estimatedCny: nextEst,
  });
  if (task.targetNodeId) {
    useCanvasStore.getState().updateNodeData(task.targetNodeId, { model: nextModel });
  }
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
  const canvasNodes = useCanvasStore((s) => s.nodes);

  const nodeInfoById = useMemo(() => {
    const map = new Map<
      string,
      {
        modality: NodeModality;
        locked: boolean;
        model?: string;
        params?: Record<string, unknown>;
      }
    >();
    for (const n of canvasNodes) {
      if (n.type === 'mediaNode' && !n.hidden) {
        map.set(n.id, {
          modality: n.data.modality,
          locked: Boolean(n.data.locked),
          model: n.data.model,
          params: n.data.params,
        });
      }
    }
    return map;
  }, [canvasNodes]);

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
  const [localTaskModels, setLocalTaskModels] = useState<Record<string, string>>({});

  useEffect(() => {
    setUncheckedIds(new Set());
    setLocalTaskModels({});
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
        data-approval-banner="true"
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
              className="inline-flex h-7 shrink-0 items-center gap-1 rounded-full border border-line-strong/80 bg-panel px-3 text-[12px] font-medium text-fg shadow-lm-sm transition hover:bg-control/75 disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
            >
              {rejectingRunId === runId && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>跳过生成</span>
            </button>
            <button
              type="button"
              disabled={isBusy}
              onClick={() => onApprove(runId)}
              className="lm-press inline-flex h-7 shrink-0 items-center gap-1 rounded-full bg-cta px-3 text-[12px] font-medium text-cta-fg shadow-lm-cta transition hover:bg-cta-hover disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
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

  const taskPricingById = useMemo(() => {
    const map = new Map<
      string,
      {
        modality: NodeModality;
        modelSpec: string;
        mergedParams: Record<string, unknown>;
        estimatedCny: number;
      }
    >();
    for (const task of pendingTasks) {
      const nodeInfo = task.targetNodeId ? nodeInfoById.get(task.targetNodeId) : undefined;
      const rawMod = task.modality ?? nodeInfo?.modality;
      const modality: NodeModality =
        rawMod === 'text' || rawMod === 'image' || rawMod === 'video' || rawMod === 'audio'
          ? rawMod
          : 'image';
      const rawModel = localTaskModels[task.id] ?? nodeInfo?.model ?? task.modelSpec;
      const modelSpec = resolveCanonicalNodeModel(modality, rawModel);
      const mergedParams = { ...(task.params ?? {}), ...(nodeInfo?.params ?? {}) };
      const modelChanged =
        Boolean(localTaskModels[task.id]) ||
        Boolean(
          nodeInfo?.model &&
            task.modelSpec &&
            resolveCanonicalNodeModel(modality, nodeInfo.model) !==
              resolveCanonicalNodeModel(modality, task.modelSpec),
        );
      const estimatedCny =
        (modality === 'image' || modality === 'video') &&
        (modelChanged || typeof task.estimatedCny !== 'number')
          ? estimateGenerationCostCny(modality, modelSpec, mergedParams)
          : typeof task.estimatedCny === 'number'
            ? task.estimatedCny
            : estimateGenerationCostCny(modality, modelSpec, mergedParams);
      map.set(task.id, { modality, modelSpec, mergedParams, estimatedCny });
    }
    return map;
  }, [localTaskModels, nodeInfoById, pendingTasks]);

  const selectedCount = approvedTasks.length;
  const selectedTotalCny = approvedTasks.reduce(
    (sum, t) => sum + (taskPricingById.get(t.id)?.estimatedCny ?? t.estimatedCny ?? 0),
    0,
  );
  const hasAnyPrice = pendingTasks.some(
    (t) => (taskPricingById.get(t.id)?.estimatedCny ?? t.estimatedCny ?? 0) > 0,
  );

  const switchableApprovedTasks = approvedTasks.filter((t) => {
    const mod = taskPricingById.get(t.id)?.modality;
    return mod === 'image' || mod === 'video';
  });
  const anyApprovedNotFlash = switchableApprovedTasks.some((t) => {
    const info = taskPricingById.get(t.id);
    return info ? !isFlashNodeModel(info.modality, info.modelSpec) : false;
  });
  const batchTierDeltaCny = switchableApprovedTasks.reduce((acc, t) => {
    const info = taskPricingById.get(t.id);
    if (!info || (info.modality !== 'image' && info.modality !== 'video')) return acc;
    const targetModel = anyApprovedNotFlash
      ? ECONOMY_NODE_MODEL_BY_MODALITY[info.modality]
      : QUALITY_NODE_MODEL_BY_MODALITY[info.modality];
    const targetEst = estimateGenerationCostCny(info.modality, targetModel, info.mergedParams);
    return acc + (targetEst - info.estimatedCny);
  }, 0);

  const handleBatchSwitchTier = (toTier: 'economy' | 'quality') => {
    if (readOnly || isBusy) return;
    const nextOverrides: Record<string, string> = {};
    for (const t of unlockedSelectableTasks) {
      const info = taskPricingById.get(t.id);
      if (!info || (info.modality !== 'image' && info.modality !== 'video')) continue;
      const targetModel =
        toTier === 'economy'
          ? ECONOMY_NODE_MODEL_BY_MODALITY[info.modality]
          : QUALITY_NODE_MODEL_BY_MODALITY[info.modality];
      nextOverrides[t.id] = targetModel;
      applyTaskModelSwitch(t, info.modality, targetModel, info.mergedParams);
    }
    if (Object.keys(nextOverrides).length > 0) {
      setLocalTaskModels((prev) => ({ ...prev, ...nextOverrides }));
    }
  };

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
      data-approval-banner="true"
      className={`rounded-[10px] border border-warn/35 bg-warn/8 p-3 text-[12px] ${className}`}
    >
      <div className="mb-2 flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          <Clock className="h-3.5 w-3.5 shrink-0 text-warn" strokeWidth={1.75} />
          <span className="truncate font-semibold text-fg">
            智能模式待确认（共 {pendingTasks.length} 项生成）
          </span>
        </div>
        {!readOnly && (
          <div className="flex shrink-0 items-center gap-2">
            {switchableApprovedTasks.length > 0 && (
              <button
                type="button"
                disabled={isBusy}
                onClick={() =>
                  handleBatchSwitchTier(anyApprovedNotFlash ? 'economy' : 'quality')
                }
                title={
                  anyApprovedNotFlash
                    ? '将所有待跑图片/视频切换为 Flash 低成本模型'
                    : '将所有待跑图片/视频切换为旗舰最高画质模型'
                }
                className={`inline-flex items-center gap-1 rounded-[6px] border px-2 py-0.5 text-[11px] font-medium transition-colors disabled:opacity-50 cursor-pointer ${
                  anyApprovedNotFlash
                    ? 'border-ok/35 bg-ok/12 text-ok hover:bg-ok/18'
                    : 'border-line-strong bg-panel text-fg-muted hover:text-fg'
                }`}
              >
                {anyApprovedNotFlash ? (
                  <Zap className="h-3 w-3 shrink-0" strokeWidth={2} />
                ) : (
                  <Sparkles className="h-3 w-3 shrink-0 text-accent" strokeWidth={1.75} />
                )}
                <span>
                  {anyApprovedNotFlash
                    ? `全切 Flash${batchTierDeltaCny < -0.005 ? ` (省 ¥${formatCostCny(Math.abs(batchTierDeltaCny))})` : ''}`
                    : `全切旗舰${batchTierDeltaCny > 0.005 ? ` (+¥${formatCostCny(batchTierDeltaCny)})` : ''}`}
                </span>
              </button>
            )}
            {unlockedSelectableTasks.length > 1 && (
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
        )}
      </div>

      <div className="max-h-52 space-y-1.5 overflow-y-auto pr-0.5">
        {pendingTasks.map((task) => {
          const isLocked = lockedTaskIds.has(task.id);
          const isCascaded = cascadedSkipIds.has(task.id);
          const isSkipped = directSkipIds.has(task.id) || isCascaded;
          const isChecked = !isSkipped;
          const pricingInfo = taskPricingById.get(task.id);
          const resolvedModality: NodeModality = pricingInfo?.modality ?? 'image';
          const effectiveModelSpec = pricingInfo?.modelSpec ?? '';
          const effectiveEstCny = pricingInfo?.estimatedCny ?? task.estimatedCny ?? 0;
          const canSwitchRowModel =
            !readOnly &&
            !isBusy &&
            !isLocked &&
            (resolvedModality === 'image' || resolvedModality === 'video');
          const rowIsFlash = isFlashNodeModel(resolvedModality, effectiveModelSpec);
          const shortModelLabel =
            resolvedModality === 'image' ||
            resolvedModality === 'video' ||
            resolvedModality === 'audio'
              ? getShortNodeModelLabel(resolvedModality, effectiveModelSpec)
              : '';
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
                {shortModelLabel &&
                  (canSwitchRowModel ? (
                    <button
                      type="button"
                      title="点击切换该节点生成模型（Flash / 旗舰）"
                      onClick={(e) => {
                        e.stopPropagation();
                        if (resolvedModality !== 'image' && resolvedModality !== 'video') return;
                        const nextM = getNextCycledNodeModel(
                          resolvedModality,
                          effectiveModelSpec,
                        );
                        setLocalTaskModels((prev) => ({ ...prev, [task.id]: nextM }));
                        applyTaskModelSwitch(
                          task,
                          resolvedModality,
                          nextM,
                          pricingInfo?.mergedParams ?? {},
                        );
                      }}
                      className={`inline-flex items-center gap-0.5 rounded-[5px] border px-1.5 py-0.5 text-[10px] font-medium transition-colors cursor-pointer ${
                        rowIsFlash
                          ? 'border-ok/35 bg-ok/10 text-ok hover:bg-ok/18'
                          : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                      }`}
                    >
                      {rowIsFlash && <Zap className="h-2.5 w-2.5 shrink-0" strokeWidth={2} />}
                      <span>{shortModelLabel}</span>
                    </button>
                  ) : (
                    <span className="rounded-[5px] border border-line/70 bg-control/70 px-1.5 py-0.5 text-[10px] font-medium text-fg-faint">
                      {shortModelLabel}
                    </span>
                  ))}
                {effectiveEstCny > 0 && (
                  <span
                    className={`rounded-[5px] border px-1.5 py-0.5 font-mono text-[11px] tabular-nums ${
                      isChecked
                        ? 'border-line bg-control text-fg-muted'
                        : 'border-line/60 bg-control/50 text-fg-faint line-through'
                    }`}
                  >
                    约 ¥{formatCostCny(effectiveEstCny)}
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
                const taskModelsPayload: Record<string, string> = {};
                for (const t of approvedTasks) {
                  const pInfo = taskPricingById.get(t.id);
                  if (
                    pInfo &&
                    (pInfo.modality === 'image' || pInfo.modality === 'video') &&
                    pInfo.modelSpec
                  ) {
                    taskModelsPayload[t.id] = pInfo.modelSpec;
                  }
                }
                onApprove(runId, {
                  approvedTaskIds: approvedTasks.map((t) => t.id),
                  skippedTaskIds: skippedTasks.map((t) => t.id),
                  ...(Object.keys(taskModelsPayload).length > 0
                    ? { taskModels: taskModelsPayload }
                    : {}),
                });
              }}
              className={`lm-press inline-flex h-7 shrink-0 items-center gap-1 rounded-full px-3 text-[12px] font-medium transition disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed ${
                selectedCount === 0
                  ? 'border border-line-strong bg-panel text-fg shadow-lm-sm hover:bg-control/75'
                  : 'bg-cta text-cta-fg shadow-lm-cta hover:bg-cta-hover'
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
  const canvasNodes = useCanvasStore((s) => s.nodes);
  const [floatingTaskModels, setFloatingTaskModels] = useState<Record<string, string>>({});

  useEffect(() => {
    setFloatingTaskModels({});
  }, [approvalRunId]);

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

  const floatingPricing = useMemo(() => {
    const nodeMap = new Map<
      string,
      { modality: NodeModality; locked: boolean; model?: string; params?: Record<string, unknown> }
    >();
    for (const n of canvasNodes) {
      if (n.type === 'mediaNode' && !n.hidden) {
        nodeMap.set(n.id, {
          modality: n.data.modality,
          locked: Boolean(n.data.locked),
          model: n.data.model,
          params: n.data.params,
        });
      }
    }
    const items = runAwaitingTasks.map((t) => {
      const nInfo = t.targetNodeId ? nodeMap.get(t.targetNodeId) : undefined;
      const rawMod = t.modality ?? nInfo?.modality;
      const modality: NodeModality =
        rawMod === 'text' || rawMod === 'image' || rawMod === 'video' || rawMod === 'audio'
          ? rawMod
          : 'image';
      const rawModel = floatingTaskModels[t.id] ?? nInfo?.model ?? t.modelSpec;
      const modelSpec = resolveCanonicalNodeModel(modality, rawModel);
      const mergedParams = { ...(t.params ?? {}), ...(nInfo?.params ?? {}) };
      const modelChanged =
        Boolean(floatingTaskModels[t.id]) ||
        Boolean(
          nInfo?.model &&
            t.modelSpec &&
            resolveCanonicalNodeModel(modality, nInfo.model) !==
              resolveCanonicalNodeModel(modality, t.modelSpec),
        );
      const estimatedCny =
        (modality === 'image' || modality === 'video') &&
        (modelChanged || typeof t.estimatedCny !== 'number')
          ? estimateGenerationCostCny(modality, modelSpec, mergedParams)
          : typeof t.estimatedCny === 'number'
            ? t.estimatedCny
            : estimateGenerationCostCny(modality, modelSpec, mergedParams);
      return {
        task: t,
        modality,
        locked: Boolean(nInfo?.locked),
        modelSpec,
        mergedParams,
        estimatedCny,
      };
    });
    return items;
  }, [canvasNodes, floatingTaskModels, runAwaitingTasks]);

  const { lockedTaskIds, cascadedSkipIds, approvedFloatingItems, skippedFloatingItems } = useMemo(() => {
    const locked = new Set<string>();
    for (const it of floatingPricing) {
      if (it.locked) locked.add(it.task.id);
    }
    const cascaded = new Set<string>();
    let changed = true;
    while (changed) {
      changed = false;
      for (const it of floatingPricing) {
        if (locked.has(it.task.id) || cascaded.has(it.task.id)) continue;
        const deps = it.task.dependsOn ?? [];
        if (deps.some((depId) => locked.has(depId) || cascaded.has(depId))) {
          cascaded.add(it.task.id);
          changed = true;
        }
      }
    }
    const approved = floatingPricing.filter(
      (it) => !locked.has(it.task.id) && !cascaded.has(it.task.id),
    );
    const skipped = floatingPricing.filter(
      (it) => locked.has(it.task.id) || cascaded.has(it.task.id),
    );
    return {
      lockedTaskIds: locked,
      cascadedSkipIds: cascaded,
      approvedFloatingItems: approved,
      skippedFloatingItems: skipped,
    };
  }, [floatingPricing]);

  const totalEstCny = useMemo(
    () => approvedFloatingItems.reduce((sum, it) => sum + it.estimatedCny, 0),
    [approvedFloatingItems],
  );
  const hasPrice = approvedFloatingItems.some((it) => it.estimatedCny > 0);
  const itemCount =
    floatingPricing.length > 0
      ? approvedFloatingItems.length
      : Math.max(1, approvalTitles.length);
  const allExcludedByLock = floatingPricing.length > 0 && approvedFloatingItems.length === 0;
  const switchableFloating = approvedFloatingItems.filter(
    (it) => it.modality === 'image' || it.modality === 'video',
  );
  const floatingAnyNotFlash = switchableFloating.some(
    (it) => !isFlashNodeModel(it.modality, it.modelSpec),
  );
  const floatingDeltaCny = switchableFloating.reduce((acc, it) => {
    if (it.modality !== 'image' && it.modality !== 'video') return acc;
    const targetM = floatingAnyNotFlash
      ? ECONOMY_NODE_MODEL_BY_MODALITY[it.modality]
      : QUALITY_NODE_MODEL_BY_MODALITY[it.modality];
    return acc + (estimateGenerationCostCny(it.modality, targetM, it.mergedParams) - it.estimatedCny);
  }, 0);

  const handleFloatingBatchSwitch = (toTier: 'economy' | 'quality') => {
    const isBusyNow = approvingRunId === approvalRunId || rejectingRunId === approvalRunId;
    if (readOnly || isBusyNow) return;
    const nextOverrides: Record<string, string> = {};
    for (const it of switchableFloating) {
      if (it.modality !== 'image' && it.modality !== 'video') continue;
      const targetM =
        toTier === 'economy'
          ? ECONOMY_NODE_MODEL_BY_MODALITY[it.modality]
          : QUALITY_NODE_MODEL_BY_MODALITY[it.modality];
      nextOverrides[it.task.id] = targetM;
      applyTaskModelSwitch(it.task, it.modality, targetM, it.mergedParams);
    }
    if (Object.keys(nextOverrides).length > 0) {
      setFloatingTaskModels((prev) => ({ ...prev, ...nextOverrides }));
    }
  };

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
            {skippedFloatingItems.length > 0 ? ` · ${skippedFloatingItems.length} 项锁定跳过` : ''}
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

      {floatingPricing.length > 0 ? (
        <div className="mt-2 flex flex-wrap gap-1.5">
          {floatingPricing.slice(0, 5).map((it) => {
            const isLockedOrCascaded =
              lockedTaskIds.has(it.task.id) || cascadedSkipIds.has(it.task.id);
            const shortLbl =
              it.modality === 'image' || it.modality === 'video'
                ? getShortNodeModelLabel(it.modality, it.modelSpec)
                : '';
            const isFl = isFlashNodeModel(it.modality, it.modelSpec);
            return (
              <span
                key={it.task.id}
                className={`inline-flex items-center gap-1 rounded-[6px] border px-2 py-0.5 text-[12px] font-medium tabular-nums ${
                  isLockedOrCascaded
                    ? 'border-line bg-control/70 text-fg-faint line-through'
                    : 'border-warn/25 bg-warn/10 text-fg'
                }`}
              >
                {lockedTaskIds.has(it.task.id) && (
                  <Lock className="h-2.5 w-2.5 shrink-0 no-underline" strokeWidth={1.75} />
                )}
                <span>{it.task.title}</span>
                {shortLbl && !isLockedOrCascaded && (
                  <span
                    className={`rounded-[4px] px-1 py-0.2 text-[10px] ${
                      isFl ? 'bg-ok/15 text-ok' : 'bg-control text-fg-muted'
                    }`}
                  >
                    {shortLbl}
                  </span>
                )}
                {it.estimatedCny > 0 && !isLockedOrCascaded && (
                  <span className="font-mono text-[11px] text-fg-muted">
                    · ¥{formatCostCny(it.estimatedCny)}
                  </span>
                )}
              </span>
            );
          })}
          {floatingPricing.length > 5 && (
            <span className="px-1 py-0.5 text-[11px] text-fg-faint tabular-nums">
              +{floatingPricing.length - 5}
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
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={onOpenDrawer}
            className="inline-flex items-center gap-1 rounded-[6px] px-2 py-1 text-[12px] font-medium text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
          >
            <span>{readOnly ? '查看详情' : '分节点勾选/改模'}</span>
            <ArrowUpRight className="h-3.5 w-3.5" strokeWidth={1.75} />
          </button>
          {!readOnly && switchableFloating.length > 0 && (
            <button
              type="button"
              disabled={rejectingRunId === approvalRunId || approvingRunId === approvalRunId}
              onClick={() =>
                handleFloatingBatchSwitch(floatingAnyNotFlash ? 'economy' : 'quality')
              }
              className={`inline-flex items-center gap-1 rounded-[6px] border px-2 py-0.5 text-[11px] font-medium transition-colors disabled:opacity-50 cursor-pointer tabular-nums ${
                floatingAnyNotFlash
                  ? 'border-ok/35 bg-ok/12 text-ok hover:bg-ok/18'
                  : 'border-line bg-control text-fg-muted hover:text-fg'
              }`}
            >
              {floatingAnyNotFlash ? (
                <Zap className="h-3 w-3 shrink-0" strokeWidth={2} />
              ) : (
                <Sparkles className="h-3 w-3 shrink-0 text-accent" strokeWidth={1.75} />
              )}
              <span>
                {floatingAnyNotFlash
                  ? `全切 Flash${floatingDeltaCny < -0.005 ? ` (省 ¥${formatCostCny(Math.abs(floatingDeltaCny))})` : ''}`
                  : `全切旗舰${floatingDeltaCny > 0.005 ? ` (+¥${formatCostCny(floatingDeltaCny)})` : ''}`}
              </span>
            </button>
          )}
        </div>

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
              onClick={() => {
                if (allExcludedByLock) {
                  onReject(approvalRunId);
                  return;
                }
                const taskModelsPayload: Record<string, string> = {};
                for (const it of switchableFloating) {
                  if (it.modelSpec) {
                    taskModelsPayload[it.task.id] = it.modelSpec;
                  }
                }
                const approveOpts: SelectiveApproveOptions | undefined =
                  floatingPricing.length > 0
                    ? {
                        approvedTaskIds: approvedFloatingItems.map((it) => it.task.id),
                        skippedTaskIds: skippedFloatingItems.map((it) => it.task.id),
                        ...(Object.keys(taskModelsPayload).length > 0
                          ? { taskModels: taskModelsPayload }
                          : {}),
                      }
                    : Object.keys(taskModelsPayload).length > 0
                      ? { taskModels: taskModelsPayload }
                      : undefined;
                onApprove(approvalRunId, approveOpts);
              }}
              className="lm-press inline-flex h-8 items-center gap-1 rounded-full bg-cta px-4 text-[12px] font-medium text-cta-fg shadow-lm-cta transition hover:bg-cta-hover disabled:opacity-50 cursor-pointer tabular-nums"
            >
              {(approvingRunId === approvalRunId ||
                (allExcludedByLock && rejectingRunId === approvalRunId)) && (
                <Loader2 className="h-3 w-3 animate-spin" />
              )}
              <span>
                {allExcludedByLock
                  ? rejectingRunId === approvalRunId
                    ? '跳过中...'
                    : '全部跳过'
                  : approvingRunId === approvalRunId
                    ? '启动中...'
                    : hasPrice
                      ? skippedFloatingItems.length > 0
                        ? `批准可用 (${itemCount} · 约 ¥${formatCostCny(totalEstCny)})`
                        : `全部生成 (约 ¥${formatCostCny(totalEstCny)})`
                      : skippedFloatingItems.length > 0
                        ? `批准可用 (${itemCount})`
                        : '全部生成'}
              </span>
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
