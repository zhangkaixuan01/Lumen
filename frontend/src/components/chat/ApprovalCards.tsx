import { ArrowUpRight, Clock, HelpCircle, Loader2, Trash2, X } from 'lucide-react';
import type { AgentConfirmItem } from '@/types/canvas';

export function InlineWaitingApprovalBanner({
  runId,
  approvingRunId,
  rejectingRunId,
  onApprove,
  onReject,
  readOnly = false,
  className = '',
}: {
  runId: string;
  approvingRunId: string | null;
  rejectingRunId: string | null;
  onApprove: (runId: string) => void;
  onReject: (runId: string) => void;
  readOnly?: boolean;
  className?: string;
}) {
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
            disabled={rejectingRunId === runId || approvingRunId === runId}
            onClick={() => onReject(runId)}
            className="inline-flex h-7 shrink-0 items-center gap-1 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg transition hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer disabled:cursor-not-allowed"
          >
            {rejectingRunId === runId && <Loader2 className="h-3 w-3 animate-spin" />}
            <span>跳过生成</span>
          </button>
          <button
            type="button"
            disabled={approvingRunId === runId || rejectingRunId === runId}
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
  onApprove: (runId: string) => void;
  onReject: (runId: string) => void;
  readOnly?: boolean;
}) {
  const itemCount = Math.max(1, approvalTitles.length);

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
            : `待确认生成（${itemCount} 项）· 点击展开处理`}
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
            智能模式待确认（{itemCount} 项生成节点已就绪）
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

      {approvalTitles.length > 0 && (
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
      )}

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={onOpenDrawer}
          className="inline-flex items-center gap-1 rounded-[6px] px-2 py-1 text-[12px] font-medium text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
        >
          <span>查看详情</span>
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
              className="lm-press inline-flex h-8 items-center gap-1 rounded-[8px] bg-accent px-3.5 text-[12px] font-medium text-accent-fg transition hover:bg-accent-hover disabled:opacity-50 cursor-pointer"
            >
              {approvingRunId === approvalRunId && <Loader2 className="h-3 w-3 animate-spin" />}
              <span>{approvingRunId === approvalRunId ? '启动中...' : '全部生成'}</span>
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
