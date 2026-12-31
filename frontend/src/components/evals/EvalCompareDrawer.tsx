import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  AlertCircle,
  AlertTriangle,
  Ban,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Code2,
  Coins,
  Cpu,
  HelpCircle,
  Layers,
  Loader2,
  MessageSquare,
  Scale,
  Sparkles,
  Wrench,
  X,
  XCircle,
} from 'lucide-react';
import {
  type EvalCaseComparisonItem,
  type EvalCaseTrialsResponse,
  type EvalCaseSummaryMetrics,
  type EvalHumanReviewItem,
  type EvalHumanReviewVerdict,
  type EvalTrialResultItem,
  fetchEvalCaseTrialsApi,
  saveEvalHumanReviewApi,
} from '@/api/adminEvals';
import { formatCostCny, formatLatency } from '@/components/audit/auditFormat';
import {
  MarkdownCodeBlock,
  SafeMarkdownImage,
  SafeMarkdownLink,
} from '@/components/common/MarkdownBlocks';
import { Badge, Button, IconButton, Input, SegmentedControl, Skeleton } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { modalDialogProps } from '@/hooks/useDialogFocus';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const REMARK_PLUGINS = [remarkGfm];

const MD_COMPONENTS = {
  a: ({ href, children }: { href?: string; children?: React.ReactNode }) => (
    <SafeMarkdownLink href={href}>{children}</SafeMarkdownLink>
  ),
  img: ({ src, alt }: { src?: string; alt?: string }) => (
    <SafeMarkdownImage src={src} alt={alt} />
  ),
  pre: ({ children }: { children?: React.ReactNode }) => (
    <MarkdownCodeBlock compact>{children}</MarkdownCodeBlock>
  ),
};

function pickDefaultTrialIndex(trials: EvalTrialResultItem[]): number {
  if (!trials.length) return 0;
  const firstExecutedFailing = trials.findIndex(
    (t) =>
      t.status !== 'skipped_budget' &&
      (t.status !== 'completed' ||
        t.overall_passed === false ||
        !t.code_passed ||
        t.judge_status === 'error' ||
        t.judge_status === 'unknown'),
  );
  if (firstExecutedFailing >= 0) return firstExecutedFailing;
  const firstExecuted = trials.findIndex((t) => t.status !== 'skipped_budget');
  return firstExecuted >= 0 ? firstExecuted : 0;
}

function getTrialPassTone(t: EvalTrialResultItem): 'ok' | 'danger' | 'warn' | 'skipped' {
  if (t.status === 'skipped_budget') return 'skipped';
  if (t.status !== 'completed' || t.overall_passed === false || !t.code_passed) return 'danger';
  if (t.judge_status === 'error' || t.judge_status === 'unknown' || t.overall_passed === null) {
    return 'warn';
  }
  return 'ok';
}

function getComparisonStatusBadge(status: string): {
  label: string;
  tone: 'ok' | 'danger' | 'warn' | 'info' | 'neutral';
} {
  switch (status) {
    case 'regressed':
      return { label: '退化 Regressed', tone: 'danger' };
    case 'fixed':
      return { label: '提升 Fixed', tone: 'ok' };
    case 'flaky':
      return { label: '不稳定 Flaky', tone: 'warn' };
    case 'still_passing':
      return { label: '持续通过', tone: 'ok' };
    case 'still_failing':
      return { label: '持续失败', tone: 'danger' };
    case 'error':
      return { label: '运行异常', tone: 'warn' };
    default:
      return { label: status || '单次结果', tone: 'neutral' };
  }
}

function formatPct(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  return `${(val * 100).toFixed(0)}%`;
}

interface ExtractedToolCall {
  turnIndex: number;
  toolName: string;
  toolCallId?: string;
  args: Record<string, unknown>;
  returnContent?: unknown;
  isError?: boolean;
}

function extractTrajectoryEvents(trial: EvalTrialResultItem): ExtractedToolCall[] {
  const turns = Array.isArray(trial.trajectory?.turns) ? trial.trajectory.turns : [];
  const calls: ExtractedToolCall[] = [];
  const returnById = new Map<string, { content: unknown; isError: boolean }>();

  for (const turn of turns) {
    const msgs = Array.isArray(turn?.messages) ? turn.messages : [];
    for (const msg of msgs) {
      const parts = Array.isArray(msg?.parts) ? msg.parts : [];
      for (const part of parts) {
        if (!part || typeof part !== 'object') continue;
        const ptype = String(part.type ?? part.part_kind ?? '');
        if (
          ptype === 'ToolReturnPart' ||
          ptype === 'tool-return' ||
          ptype === 'RetryPromptPart' ||
          ptype === 'RetryFeedbackPart' ||
          ptype === 'retry-prompt'
        ) {
          const cid = String(part.tool_call_id ?? '').trim();
          if (cid) {
            returnById.set(cid, {
              content: part.content,
              isError: Boolean(part.is_error || ptype.includes('Retry') || ptype === 'retry-prompt'),
            });
          }
        }
      }
    }
  }

  const seenCallIds = new Set<string>();

  turns.forEach((turn, tIdx) => {
    const msgs = Array.isArray(turn?.messages) ? turn.messages : [];
    for (const msg of msgs) {
      const parts = Array.isArray(msg?.parts) ? msg.parts : [];
      for (const part of parts) {
        if (!part || typeof part !== 'object') continue;
        const ptype = String(part.type ?? part.part_kind ?? '');
        if (ptype === 'ToolCallPart' || ptype === 'tool-call') {
          const cid = String(part.tool_call_id ?? '').trim();
          if (cid) {
            if (seenCallIds.has(cid)) continue;
            seenCallIds.add(cid);
          }
          const ret = cid ? returnById.get(cid) : undefined;
          calls.push({
            turnIndex: tIdx + 1,
            toolName: String(part.tool_name ?? 'tool'),
            toolCallId: cid || undefined,
            args:
              part.args && typeof part.args === 'object'
                ? (part.args as Record<string, unknown>)
                : {},
            returnContent: ret?.content,
            isError: ret?.isError,
          });
        }
      }
    }
  });

  return calls;
}

function TrialColumnView({
  sideLabel,
  runLabel,
  summary,
  trials,
  loading,
  error,
  selectedIdx,
  onSelectIdx,
}: {
  sideLabel: string;
  runLabel: string;
  summary?: EvalCaseSummaryMetrics | null;
  trials: EvalTrialResultItem[];
  loading: boolean;
  error: string;
  selectedIdx: number;
  onSelectIdx: (idx: number) => void;
}) {
  const [showRawReply, setShowRawReply] = useState(false);
  const [expandedTools, setExpandedTools] = useState<Set<number>>(new Set());
  const [showCanvasJson, setShowCanvasJson] = useState(false);

  const trial = trials[selectedIdx] ?? trials[0] ?? null;

  useEffect(() => {
    setShowRawReply(false);
    setExpandedTools(new Set());
    setShowCanvasJson(false);
  }, [trial?.id]);

  const toolCalls = useMemo(() => (trial ? extractTrajectoryEvents(trial) : []), [trial]);

  const outcomeNodes = useMemo(() => {
    const raw = trial?.outcome_canvas?.nodes;
    return Array.isArray(raw) ? (raw as Array<Record<string, unknown>>) : [];
  }, [trial]);

  const outcomeEdges = useMemo(() => {
    const raw = trial?.outcome_canvas?.edges;
    return Array.isArray(raw) ? raw : [];
  }, [trial]);

  const outcomeTasks = useMemo(() => {
    const raw = trial?.outcome_canvas?.tasks;
    return Array.isArray(raw) ? (raw as Array<Record<string, unknown>>) : [];
  }, [trial]);

  const toggleTool = (idx: number) => {
    setExpandedTools((prev) => {
      const next = new Set(prev);
      if (next.has(idx)) next.delete(idx);
      else next.add(idx);
      return next;
    });
  };

  return (
    <div className="flex min-w-0 flex-col rounded-[14px] border border-line bg-panel shadow-lm-sm">
      {/* Column Header + Trial #1..k Switcher */}
      <div className="border-b border-line bg-control/40 px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="flex items-center gap-1.5">
              <span className="text-[11px] font-semibold tracking-wide text-fg-faint uppercase">
                {sideLabel}
              </span>
              <span className="truncate font-mono text-[12px] font-medium text-fg">
                {runLabel}
              </span>
            </div>
            {summary && (
              <div className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[11px] text-fg-muted tabular-nums">
                <span>
                  通过 <strong className="text-fg">{summary.passed_count}/{summary.trials}</strong>
                </span>
                {(summary.skipped_budget_count ?? 0) > 0 && (
                  <span className="inline-flex items-center rounded-full border border-warn/35 bg-warn/10 px-1.5 py-0.5 text-[10.5px] font-medium text-warn">
                    跳过 {summary.skipped_budget_count}
                  </span>
                )}
                <span>pass@{summary.k}: {formatPct(summary.pass_at_k)}</span>
                <span>pass^{summary.k}: {formatPct(summary.pass_pow_k)}</span>
                {summary.avg_judge_score !== null && (
                  <span>Judge: {summary.avg_judge_score.toFixed(2)}</span>
                )}
              </div>
            )}
          </div>

          {/* Independent Trial #1..k Pill Switcher */}
          {trials.length > 0 && (
            <div className="flex flex-wrap items-center gap-1">
              {trials.map((t, idx) => {
                const tone = getTrialPassTone(t);
                const active = idx === selectedIdx;
                return (
                  <button
                    key={t.id || idx}
                    type="button"
                    title={tone === 'skipped' ? '触达熔断上限已跳过' : undefined}
                    onClick={() => onSelectIdx(idx)}
                    className={`inline-flex h-6 items-center gap-1 rounded-full border px-2 font-mono text-[11px] font-medium transition-colors cursor-pointer ${
                      active
                        ? tone === 'skipped'
                          ? 'border-warn/55 bg-warn/15 text-warn shadow-2xs'
                          : 'border-accent/50 bg-accent-soft text-accent shadow-2xs'
                        : tone === 'skipped'
                          ? 'border-warn/30 bg-warn/8 text-fg-muted hover:border-warn/50 hover:text-fg'
                          : 'border-line bg-panel text-fg-muted hover:border-line-strong hover:text-fg'
                    }`}
                  >
                    {tone === 'ok' ? (
                      <CheckCircle2 className="h-3 w-3 text-ok" />
                    ) : tone === 'warn' ? (
                      <HelpCircle className="h-3 w-3 text-warn" />
                    ) : tone === 'skipped' ? (
                      <Ban className="h-3 w-3 text-warn" />
                    ) : (
                      <XCircle className="h-3 w-3 text-danger" />
                    )}
                    <span>#{t.trial_index || idx + 1}</span>
                  </button>
                );
              })}
            </div>
          )}
        </div>
      </div>

      {/* Column Body */}
      <div className="min-h-0 flex-1 space-y-3.5 overflow-y-auto p-4">
        {loading ? (
          <div className="space-y-3">
            <Skeleton className="h-14 w-full" />
            <Skeleton className="h-28 w-full" />
            <Skeleton className="h-32 w-full" />
          </div>
        ) : error ? (
          <div className="flex items-center gap-2 rounded-[10px] border border-danger/30 bg-danger/10 p-3 text-[12px] text-danger">
            <AlertCircle className="h-4 w-4 shrink-0" />
            <span>{error}</span>
          </div>
        ) : !trial ? (
          <div className="rounded-[10px] border border-dashed border-line p-6 text-center text-[12px] text-fg-faint">
            该运行中无此用例的试跑记录
          </div>
        ) : (
          <>
            {/* 1. Telemetry Bar */}
            <div className="flex flex-wrap items-center gap-1.5 rounded-[10px] border border-line bg-control/45 px-3 py-2 text-[11px] tabular-nums">
              <Badge
                tone={
                  getTrialPassTone(trial) === 'ok'
                    ? 'ok'
                    : getTrialPassTone(trial) === 'warn' || getTrialPassTone(trial) === 'skipped'
                      ? 'warn'
                      : 'danger'
                }
              >
                {trial.status === 'skipped_budget'
                  ? '熔断跳过'
                  : trial.overall_passed === true
                    ? 'PASS'
                    : trial.overall_passed === false
                      ? 'FAIL'
                      : '待定 / 裁判异常'}
              </Badge>
              {typeof trial.turn_intent?.label === 'string' && trial.turn_intent.label && (
                <Badge tone="neutral">intent: {String(trial.turn_intent.label)}</Badge>
              )}
              {trial.final_run_status && (
                <Badge tone="neutral">run: {trial.final_run_status}</Badge>
              )}
              <span className="inline-flex items-center gap-1 text-fg-muted">
                <Clock className="h-3 w-3 text-fg-faint" />
                {formatLatency(trial.latency_ms)}
                {trial.ttft_ms !== null && (
                  <span className="text-fg-faint">(TTFT {formatLatency(trial.ttft_ms)})</span>
                )}
              </span>
              <span className="inline-flex items-center gap-1 font-mono text-fg-muted">
                <Coins className="h-3 w-3 text-fg-faint" />
                {formatCostCny(trial.candidate_cost_cny + trial.judge_cost_cny)}
              </span>
              <span className="inline-flex items-center gap-1 text-fg-faint">
                <Cpu className="h-3 w-3" />
                {trial.steps_count} 步 · {trial.tool_call_count} 工具
                {trial.tool_error_count > 0 && (
                  <span className="text-danger">({trial.tool_error_count} 错)</span>
                )}
              </span>
              {trial.has_unpriced_cost && (
                <Badge tone="warn">含未定价估算</Badge>
              )}
            </div>

            {trial.status === 'skipped_budget' ? (
              <div className="flex items-start gap-2.5 rounded-[12px] border border-warn/40 bg-warn/10 px-3.5 py-3 text-[12px] text-warn">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                <div className="min-w-0 space-y-1">
                  <div className="font-semibold">熔断跳过（未执行）</div>
                  <div className="leading-relaxed opacity-95">
                    该试跑因触发本次评测的费用 / Token 熔断上限而跳过，未计入通过率统计。
                  </div>
                  {trial.error_message && (
                    <div className="mt-1.5 rounded-[8px] border border-warn/25 bg-panel/60 px-2.5 py-1.5 font-mono text-[11px] whitespace-pre-wrap break-words text-fg-muted">
                      {trial.error_message}
                    </div>
                  )}
                </div>
              </div>
            ) : (
              <>
                {trial.error_message && (
                  <div className="rounded-[10px] border border-danger/30 bg-danger/10 px-3 py-2 text-[12px] text-danger">
                    <div className="font-semibold">试跑错误</div>
                    <div className="mt-0.5 font-mono text-[11px] whitespace-pre-wrap break-words">
                      {trial.error_message}
                    </div>
                  </div>
                )}

                {/* 2. L1 Code Assertions Checklist */}
            <div className="rounded-[12px] border border-line bg-shell p-3">
              <div className="mb-2 flex items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 text-[12px] font-semibold text-fg">
                  <Code2 className="h-3.5 w-3.5 text-fg-muted" />
                  <span>L1 代码硬断言</span>
                </span>
                <Badge tone={trial.code_passed ? 'ok' : 'danger'}>
                  {trial.code_assertions.filter((a) => a.passed).length}/
                  {trial.code_assertions.length} 通过
                </Badge>
              </div>
              {trial.code_assertions.length === 0 ? (
                <div className="text-[11.5px] text-fg-faint">无配置代码断言</div>
              ) : (
                <div className="space-y-1.5">
                  {trial.code_assertions.map((a, i) => (
                    <div
                      key={`${a.name}-${i}`}
                      className={`flex items-start gap-2 rounded-[8px] border px-2.5 py-1.5 text-[11.5px] ${
                        a.passed
                          ? 'border-line/70 bg-control/30 text-fg-muted'
                          : 'border-danger/35 bg-danger/8 text-fg'
                      }`}
                    >
                      {a.passed ? (
                        <Check className="mt-0.5 h-3.5 w-3.5 shrink-0 text-ok" />
                      ) : (
                        <X className="mt-0.5 h-3.5 w-3.5 shrink-0 text-danger" />
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="font-mono text-[11.5px] font-medium text-fg">{a.name}</div>
                        {a.detail && (
                          <div className="mt-0.5 font-mono text-[11px] break-words text-fg-muted">
                            {a.detail}
                          </div>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* 3. L2 LLM-as-a-Judge Verdict */}
            <div className="rounded-[12px] border border-line bg-shell p-3">
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 text-[12px] font-semibold text-fg">
                  <Scale className="h-3.5 w-3.5 text-fg-muted" />
                  <span>L2 LLM 裁判评分</span>
                </span>
                <div className="flex items-center gap-1.5">
                  {trial.judge_detail?.same_family_judge && (
                    <Badge tone="warn">同源模型自评</Badge>
                  )}
                  <Badge
                    tone={
                      trial.judge_status === 'passed'
                        ? 'ok'
                        : trial.judge_status === 'failed'
                          ? 'danger'
                          : trial.judge_status === 'skipped'
                            ? 'neutral'
                            : 'warn'
                    }
                  >
                    {trial.judge_status === 'skipped'
                      ? '已跳过'
                      : trial.judge_score !== null
                        ? `${trial.judge_score.toFixed(2)} / 5.0`
                        : trial.judge_status}
                  </Badge>
                </div>
              </div>

              {trial.judge_status === 'skipped' ? (
                <div className="text-[11.5px] text-fg-faint">
                  本次运行未启用 L2 裁判或该用例未定义 Rubric。
                </div>
              ) : trial.judge_detail?.error ? (
                <div className="rounded-[8px] border border-warn/35 bg-warn/10 px-2.5 py-2 text-[11.5px] text-warn">
                  {trial.judge_detail.error}
                </div>
              ) : (
                <div className="space-y-2.5 text-[12px]">
                  {trial.judge_detail?.summary && (
                    <p className="leading-relaxed text-fg-muted">{trial.judge_detail.summary}</p>
                  )}

                  {Array.isArray(trial.judge_detail?.dimensions) &&
                    trial.judge_detail.dimensions.length > 0 && (
                      <div className="space-y-2">
                        {trial.judge_detail.dimensions.map((dim, idx) => (
                          <div
                            key={`${dim.name}-${idx}`}
                            className="rounded-[8px] border border-line bg-control/35 p-2.5"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-mono text-[11.5px] font-semibold text-fg">
                                {dim.name}
                              </span>
                              <span className="font-mono text-[11.5px] font-semibold text-accent tabular-nums">
                                {Number(dim.score).toFixed(1)} / 5
                              </span>
                            </div>
                            <div className="mt-1 h-1 w-full overflow-hidden rounded-full bg-control">
                              <div
                                style={{
                                  width: `${Math.min(100, Math.max(0, (Number(dim.score) / 5) * 100))}%`,
                                }}
                                className={`h-full rounded-full ${
                                  Number(dim.score) >= 3.5 ? 'bg-ok' : 'bg-danger'
                                }`}
                              />
                            </div>
                            {dim.rationale && (
                              <p className="mt-1.5 text-[11.5px] leading-relaxed text-fg-muted">
                                {dim.rationale}
                              </p>
                            )}
                          </div>
                        ))}
                      </div>
                    )}

                  {Array.isArray(trial.judge_detail?.evidence) &&
                    trial.judge_detail.evidence.length > 0 && (
                      <div>
                        <div className="mb-1 text-[11px] font-medium text-fg-faint">裁判引证</div>
                        <ul className="list-disc space-y-1 pl-4 text-[11.5px] text-fg-muted">
                          {trial.judge_detail.evidence.map((ev, idx) => (
                            <li key={idx} className="break-words">
                              {ev}
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}

                  {Array.isArray(trial.judge_detail?.defect_tags) &&
                    trial.judge_detail.defect_tags.length > 0 && (
                      <div className="flex flex-wrap gap-1">
                        {trial.judge_detail.defect_tags.map((tag, idx) => (
                          <Badge key={idx} tone="danger">
                            {tag}
                          </Badge>
                        ))}
                      </div>
                    )}
                </div>
              )}
            </div>

            {/* 4. Tool Trajectory Timeline */}
            <div className="rounded-[12px] border border-line bg-shell p-3">
              <div className="mb-2 flex items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 text-[12px] font-semibold text-fg">
                  <Wrench className="h-3.5 w-3.5 text-fg-muted" />
                  <span>工具轨迹时间轴</span>
                </span>
                <span className="font-mono text-[11px] text-fg-faint tabular-nums">
                  {toolCalls.length} 次调用
                </span>
              </div>

              {toolCalls.length === 0 ? (
                <div className="text-[11.5px] text-fg-faint">本次试跑未调用任何工具（纯文本回复）</div>
              ) : (
                <div className="space-y-2">
                  {toolCalls.map((tc, idx) => {
                    const isOpen = expandedTools.has(idx);
                    const isGenerate = tc.toolName === 'generate';
                    const genItems = isGenerate && Array.isArray(tc.args?.items)
                      ? (tc.args.items as Array<Record<string, unknown>>)
                      : [];
                    return (
                      <div
                        key={idx}
                        className={`rounded-[9px] border ${
                          tc.isError
                            ? 'border-danger/35 bg-danger/6'
                            : isGenerate
                              ? 'border-accent/30 bg-accent-soft/20'
                              : 'border-line bg-control/35'
                        }`}
                      >
                        <button
                          type="button"
                          onClick={() => toggleTool(idx)}
                          className="flex w-full items-center justify-between gap-2 px-2.5 py-2 text-left cursor-pointer"
                        >
                          <div className="flex min-w-0 items-center gap-1.5">
                            {isOpen ? (
                              <ChevronDown className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                            ) : (
                              <ChevronRight className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                            )}
                            <span className="font-mono text-[10.5px] text-fg-faint">
                              #{idx + 1}
                            </span>
                            <span className="font-mono text-[12px] font-semibold text-fg">
                              {tc.toolName}
                            </span>
                            {tc.toolName === 'load_skill' && typeof tc.args?.name === 'string' && (
                              <Badge tone="info">{String(tc.args.name)}</Badge>
                            )}
                            {tc.toolName === 'canvas_ops' && Array.isArray(tc.args?.ops) && (
                              <span className="truncate font-mono text-[11px] text-fg-muted">
                                {(tc.args.ops as Array<Record<string, unknown>>)
                                  .map((o) => String(o?.op ?? ''))
                                  .filter(Boolean)
                                  .join(', ')}
                              </span>
                            )}
                            {tc.isError && <Badge tone="danger">报错</Badge>}
                          </div>
                          <span className="shrink-0 font-mono text-[10.5px] text-fg-faint">
                            T{tc.turnIndex}
                          </span>
                        </button>

                        {/* Highlighted `generate` prompts & params always visible */}
                        {isGenerate && genItems.length > 0 && (
                          <div className="space-y-1.5 border-t border-line/70 px-2.5 py-2">
                            {genItems.map((gi, gIdx) => (
                              <div
                                key={gIdx}
                                className="rounded-[7px] border border-line bg-panel px-2.5 py-2 text-[11.5px]"
                              >
                                <div className="flex flex-wrap items-center gap-1.5">
                                  <Sparkles className="h-3 w-3 text-accent" />
                                  {typeof gi.model === 'string' && gi.model && (
                                    <span className="font-mono text-[11px] font-semibold text-fg">
                                      {gi.model}
                                    </span>
                                  )}
                                  {typeof gi.target === 'string' && (
                                    <Badge tone="neutral">{gi.target}</Badge>
                                  )}
                                  {Boolean(
                                    gi.params &&
                                      typeof gi.params === 'object' &&
                                      Object.keys(gi.params as Record<string, unknown>).length > 0,
                                  ) && (
                                    <span className="min-w-0 break-all font-mono text-[10.5px] text-fg-faint">
                                      {JSON.stringify(gi.params)}
                                    </span>
                                  )}
                                </div>
                                {typeof gi.prompt === 'string' && gi.prompt && (
                                  <div className="mt-1.5 whitespace-pre-wrap break-words text-[11.5px] leading-relaxed text-fg">
                                    {gi.prompt}
                                  </div>
                                )}
                              </div>
                            ))}
                          </div>
                        )}

                        {isOpen && (
                          <div className="space-y-2 border-t border-line/70 px-2.5 py-2">
                            <div>
                              <div className="mb-1 text-[10.5px] font-medium text-fg-faint">
                                调用入参 JSON
                              </div>
                              <pre className="max-h-48 overflow-auto rounded-[7px] border border-line bg-panel p-2 font-mono text-[11px] text-fg-muted">
                                {JSON.stringify(tc.args, null, 2)}
                              </pre>
                            </div>
                            {tc.returnContent !== undefined && (
                              <div>
                                <div className="mb-1 text-[10.5px] font-medium text-fg-faint">
                                  工具返回
                                </div>
                                <pre className="max-h-40 overflow-auto rounded-[7px] border border-line bg-panel p-2 font-mono text-[11px] whitespace-pre-wrap break-words text-fg-muted">
                                  {typeof tc.returnContent === 'string'
                                    ? tc.returnContent
                                    : JSON.stringify(tc.returnContent, null, 2)}
                                </pre>
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* 5. Final Reply & Raw Reply Toggle */}
            <div className="rounded-[12px] border border-line bg-shell p-3">
              <div className="mb-2 flex items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 text-[12px] font-semibold text-fg">
                  <MessageSquare className="h-3.5 w-3.5 text-fg-muted" />
                  <span>{showRawReply ? '原始回复 (raw_reply)' : '最终回复 (final_reply)'}</span>
                </span>
                {trial.raw_reply && trial.raw_reply !== trial.final_reply && (
                  <button
                    type="button"
                    onClick={() => setShowRawReply((v) => !v)}
                    className="rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] font-medium text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer"
                  >
                    {showRawReply ? '切回 final_reply' : '查看 raw_reply（清洗前）'}
                  </button>
                )}
              </div>

              {showRawReply ? (
                <pre className="max-h-60 overflow-auto rounded-[8px] border border-line bg-control/50 p-2.5 font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap break-words text-fg">
                  {trial.raw_reply || '（空）'}
                </pre>
              ) : trial.final_reply ? (
                <div className="max-h-72 space-y-2 overflow-y-auto rounded-[8px] border border-line bg-control/40 p-3 text-[12.5px] leading-relaxed text-fg">
                  <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={MD_COMPONENTS}>
                    {trial.final_reply}
                  </ReactMarkdown>
                </div>
              ) : (
                <div className="text-[11.5px] text-fg-faint">（无最终文本回复）</div>
              )}
            </div>

            {/* 6. Outcome Canvas Summary */}
            <div className="rounded-[12px] border border-line bg-shell p-3">
              <div className="mb-2 flex items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 text-[12px] font-semibold text-fg">
                  <Layers className="h-3.5 w-3.5 text-fg-muted" />
                  <span>终态画布摘要</span>
                </span>
                <button
                  type="button"
                  onClick={() => setShowCanvasJson((v) => !v)}
                  className="text-[11px] font-medium text-fg-muted hover:text-fg cursor-pointer"
                >
                  {showCanvasJson ? '收起 JSON' : '展开原始 JSON'}
                </button>
              </div>

              <div className="flex flex-wrap gap-1.5 text-[11px]">
                <Badge tone="neutral">节点 {outcomeNodes.length}</Badge>
                <Badge tone="neutral">连线 {outcomeEdges.length}</Badge>
                <Badge tone="neutral">生成任务 {outcomeTasks.length}</Badge>
                {Boolean(
                  trial.outcome_canvas?.production_bible &&
                    typeof trial.outcome_canvas.production_bible === 'object' &&
                    !Array.isArray(trial.outcome_canvas.production_bible) &&
                    Object.keys(trial.outcome_canvas.production_bible as Record<string, unknown>)
                      .length > 0,
                ) && <Badge tone="accent">已写制片圣经</Badge>}
                {Array.isArray(trial.outcome_canvas?.pending_confirmations) &&
                  (trial.outcome_canvas.pending_confirmations as unknown[]).length > 0 && (
                    <Badge tone="warn">
                      待确认 {(trial.outcome_canvas.pending_confirmations as unknown[]).length}
                    </Badge>
                  )}
              </div>

              {outcomeNodes.length > 0 && (
                <div className="mt-2 space-y-1">
                  {outcomeNodes.slice(0, 8).map((nd, idx) => (
                    <div
                      key={String(nd.id ?? idx)}
                      className="flex items-center justify-between gap-2 rounded-[7px] border border-line/70 bg-control/35 px-2.5 py-1.5 text-[11.5px]"
                    >
                      <div className="flex min-w-0 items-center gap-1.5">
                        <Badge tone="neutral">{String(nd.node_type ?? 'node')}</Badge>
                        <span className="truncate font-medium text-fg">
                          {String(nd.title ?? nd.id ?? '')}
                        </span>
                      </div>
                      <span className="shrink-0 font-mono text-[10.5px] text-fg-faint">
                        {String(nd.status ?? '')}
                      </span>
                    </div>
                  ))}
                  {outcomeNodes.length > 8 && (
                    <div className="text-[11px] text-fg-faint">
                      还有 {outcomeNodes.length - 8} 个节点…
                    </div>
                  )}
                </div>
              )}

              {showCanvasJson && (
                <pre className="mt-2 max-h-56 overflow-auto rounded-[8px] border border-line bg-control/55 p-2.5 font-mono text-[11px] text-fg-muted">
                  {JSON.stringify(trial.outcome_canvas, null, 2)}
                </pre>
              )}
            </div>
              </>
            )}
          </>
        )}
      </div>
    </div>
  );
}

const PAIRWISE_VERDICT_OPTIONS: ReadonlyArray<{ value: EvalHumanReviewVerdict; label: string }> = [
  { value: 'right_better', label: '新版更好' },
  { value: 'left_better', label: '旧版更好' },
  { value: 'tie', label: '平手' },
  { value: 'both_bad', label: '待排查' },
];

const SINGLE_RUN_VERDICT_OPTIONS: ReadonlyArray<{ value: EvalHumanReviewVerdict; label: string }> = [
  { value: 'pass', label: '人工通过' },
  { value: 'fail', label: '人工不通过' },
  { value: 'note', label: '仅备注' },
];

export interface EvalCompareDrawerProps {
  open: boolean;
  caseKey: string | null;
  caseTitle?: string;
  suite?: string;
  severity?: string;
  comparisonItem?: EvalCaseComparisonItem | null;
  baselineRunId: string | null;
  baselineRunLabel: string;
  candidateRunId: string | null;
  candidateRunLabel: string;
  singleRunLabel?: string;
  onClose: () => void;
  onReviewSaved?: (review: EvalHumanReviewItem) => void;
}

export function EvalCompareDrawer({
  open,
  caseKey,
  caseTitle,
  suite,
  severity,
  comparisonItem,
  baselineRunId,
  baselineRunLabel,
  candidateRunId,
  candidateRunLabel,
  singleRunLabel,
  onClose,
  onReviewSaved,
}: EvalCompareDrawerProps) {
  const isOpen = Boolean(open && caseKey && candidateRunId);
  const presence = usePresence(isOpen, 220);
  const showToast = useRuntimeStore((s) => s.showToast);

  const hasBaselineSide = Boolean(baselineRunId && baselineRunId !== candidateRunId);
  const reviewerId = useAuthStore((s) => s.user?.id);
  const [reviewContext, setReviewContext] = useState<{
    review?: EvalHumanReviewItem;
    meta?: EvalCaseTrialsResponse['case_meta'];
  } | null>(null);
  const existingReview = reviewContext?.review;

  const [leftTrials, setLeftTrials] = useState<EvalTrialResultItem[]>([]);
  const [rightTrials, setRightTrials] = useState<EvalTrialResultItem[]>([]);
  const [leftLoading, setLeftLoading] = useState(false);
  const [rightLoading, setRightLoading] = useState(false);
  const [leftError, setLeftError] = useState('');
  const [rightError, setRightError] = useState('');
  const reviewPending = !reviewContext || leftLoading || rightLoading || Boolean(leftError || rightError);
  const [leftIdx, setLeftIdx] = useState(0);
  const [rightIdx, setRightIdx] = useState(0);
  const [mobileSide, setMobileSide] = useState<'baseline' | 'candidate'>('candidate');

  // Inline human review footer state
  const [verdict, setVerdict] = useState<EvalHumanReviewVerdict>('right_better');
  const [notes, setNotes] = useState('');
  const [savingReview, setSavingReview] = useState(false);
  const dirtyRef = useRef(false);
  const reviewEditSeqRef = useRef(0);
  const reviewSession = useRef<AbortSignal | null>(null);
  const reviewContextKeyRef = useRef('');
  const backdropPointerDownRef = useRef(false);

  useEscapeLayer(
    isOpen,
    () => {
      onClose();
      return true;
    },
    LAYERS.MODAL,
  );

  const existingReviewId = existingReview?.id ?? null;
  const existingReviewVerdict = existingReview?.verdict ?? null;
  const existingReviewNotes = existingReview?.notes ?? '';
  const existingReviewUpdatedAt = existingReview?.updated_at ?? null;

  useEffect(() => {
    const contextKey = `${isOpen ? '1' : '0'}::${caseKey ?? ''}::${baselineRunId ?? ''}::${candidateRunId ?? ''}`;
    const contextChanged = reviewContextKeyRef.current !== contextKey;
    reviewContextKeyRef.current = contextKey;

    if (!isOpen) {
      dirtyRef.current = false;
      return;
    }

    if (contextChanged) {
      dirtyRef.current = false;
    } else if (dirtyRef.current) {
      return;
    }

    const v = existingReviewVerdict;
    if (hasBaselineSide) {
      if (v === 'right_better' || v === 'candidate_better') {
        setVerdict('right_better');
      } else if (v === 'left_better' || v === 'baseline_better') {
        setVerdict('left_better');
      } else if (v === 'tie') {
        setVerdict('tie');
      } else if (v === 'both_bad' || v === 'needs_investigation') {
        setVerdict('both_bad');
      } else {
        setVerdict('right_better');
      }
    } else {
      if (v === 'pass' || v === 'fail' || v === 'note') {
        setVerdict(v);
      } else {
        setVerdict('pass');
      }
    }
    setNotes(existingReviewNotes);
  }, [
    isOpen,
    caseKey,
    baselineRunId,
    candidateRunId,
    hasBaselineSide,
    existingReviewId,
    existingReviewVerdict,
    existingReviewNotes,
    existingReviewUpdatedAt,
  ]);

  useEffect(() => {
    if (!isOpen || !caseKey || !candidateRunId) return;
    const controller = new AbortController();

    reviewSession.current = controller.signal;
    setReviewContext(null);
    setSavingReview(false);
    const findReview = (res: EvalCaseTrialsResponse) => res.reviews?.find((row) =>
      row.case_key === caseKey && row.candidate_run_id === candidateRunId &&
      row.baseline_run_id === (hasBaselineSide ? baselineRunId : null) && row.reviewer_user_id === reviewerId
    );
    setRightLoading(true);
    setRightError('');
    setRightTrials([]);
    fetchEvalCaseTrialsApi(candidateRunId, caseKey, { signal: controller.signal })
      .then((res) => {
        if (controller.signal.aborted) return;
        setRightTrials(res.trials);
        // Always restore the current reviewer's own trials, even in a two-sided comparison.
        const review = findReview(res);
        setReviewContext({ review, meta: res.case_meta });
        const reviewed = res.trials.findIndex((trial) => trial.id === review?.right_trial_id);
        setRightIdx(reviewed >= 0 ? reviewed : pickDefaultTrialIndex(res.trials));
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        setRightError(err instanceof Error ? err.message : '加载候选试跑轨迹失败');
      })
      .finally(() => {
        if (!controller.signal.aborted) setRightLoading(false);
      });

    if (hasBaselineSide && baselineRunId) {
      setLeftLoading(true);
      setLeftError('');
      setLeftTrials([]);
      fetchEvalCaseTrialsApi(baselineRunId, caseKey, { signal: controller.signal })
        .then((res) => {
          if (controller.signal.aborted) return;
          setLeftTrials(res.trials);
          const review = findReview(res);
          const reviewed = res.trials.findIndex((trial) => trial.id === review?.left_trial_id);
          setLeftIdx(reviewed >= 0 ? reviewed : pickDefaultTrialIndex(res.trials));
        })
        .catch((err) => {
          if (controller.signal.aborted) return;
          setLeftError(err instanceof Error ? err.message : '加载基准试跑轨迹失败');
        })
        .finally(() => {
          if (!controller.signal.aborted) setLeftLoading(false);
        });
    } else {
      setLeftTrials([]);
      setLeftLoading(false);
      setLeftError('');
    }

    return () => controller.abort();
  }, [isOpen, caseKey, baselineRunId, candidateRunId, hasBaselineSide, singleRunLabel, reviewerId]);

  const handleSaveReview = async () => {
    if (!caseKey || savingReview || reviewPending) return;
    const editSeqAtStart = reviewEditSeqRef.current;
    const signal = reviewSession.current;
    if (!signal || signal.aborted) return;
    setSavingReview(true);
    try {
      const leftTrial = leftTrials[leftIdx];
      const rightTrial = rightTrials[rightIdx];
      const saved = await saveEvalHumanReviewApi({
        case_key: caseKey,
        baseline_run_id: hasBaselineSide ? baselineRunId : null,
        candidate_run_id: candidateRunId,
        left_trial_id: hasBaselineSide ? (leftTrial?.id ?? null) : null,
        right_trial_id: rightTrial?.id ?? null,
        verdict,
        human_score: existingReview?.human_score ?? null,
        notes: notes.trim(),
      });
      if (signal.aborted) return;
      if (reviewEditSeqRef.current === editSeqAtStart) {
        dirtyRef.current = false;
      }
      setReviewContext((prev) => ({ ...prev, review: saved }));
      onReviewSaved?.(saved);
      showToast('人工复核标注已保存', 'success');
    } catch (err) {
      if (signal.aborted) return;
      showToast(err instanceof Error ? err.message : '保存人工复核失败', 'warning');
    } finally {
      if (!signal.aborted) setSavingReview(false);
    }
  };

  if (!presence.mounted || typeof document === 'undefined') return null;

  const statusMeta = getComparisonStatusBadge(comparisonItem?.status ?? '');
  const displayTitle = reviewContext?.meta?.title || caseTitle;
  const effSuite = reviewContext?.meta?.suite || suite || comparisonItem?.suite || '';
  const effSeverity = reviewContext?.meta?.severity || severity || comparisonItem?.severity || comparisonItem?.candidate?.severity || '';

  return createPortal(
    <div
      {...modalDialogProps(isOpen)}
      aria-label="用例轨迹对比详情"
      style={{ zIndex: LAYERS.MODAL }}
      onPointerDown={(e) => {
        backdropPointerDownRef.current = e.target === e.currentTarget;
      }}
      onPointerUp={(e) => {
        if (e.target !== e.currentTarget) backdropPointerDownRef.current = false;
      }}
      onClick={(e) => {
        const shouldClose =
          e.target === e.currentTarget && backdropPointerDownRef.current;
        backdropPointerDownRef.current = false;
        if (shouldClose) onClose();
      }}
      className={`fixed inset-0 flex justify-end transition-opacity duration-200 ${
        presence.active ? 'bg-scrim opacity-100 backdrop-blur-[4px]' : 'pointer-events-none opacity-0'
      }`}
    >
      <aside
        onClick={(e) => e.stopPropagation()}
        className={`flex h-full w-[min(1160px,calc(100vw-32px))] flex-col border-l border-line-strong/80 bg-shell/98 text-fg shadow-lm-lg backdrop-blur-2xl transition-transform duration-220 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          presence.active ? 'translate-x-0' : 'translate-x-full'
        }`}
      >
        {/* Header */}
        <header className="shrink-0 border-b border-line px-5 py-4">
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="font-mono text-[13px] font-semibold text-fg">{caseKey}</span>
                {effSuite && <Badge tone="neutral">{effSuite}</Badge>}
                {effSeverity && (
                  <Badge
                    tone={
                      effSeverity === 'critical'
                        ? 'danger'
                        : effSeverity === 'high'
                          ? 'warn'
                          : 'neutral'
                    }
                  >
                    {effSeverity}
                  </Badge>
                )}
                {comparisonItem && <Badge tone={statusMeta.tone}>{statusMeta.label}</Badge>}
              </div>
              {displayTitle && (
                <div className="mt-1 truncate text-[12.5px] text-fg-muted">{displayTitle}</div>
              )}
            </div>

            <IconButton
              size="sm"
              onClick={onClose}
              title="关闭 (Esc)"
              aria-label="关闭对比抽屉"
              className="-mt-0.5 -mr-1 shrink-0"
            >
              <X className="h-4 w-4" />
            </IconButton>
          </div>

          {/* Mobile Side Switcher (< md) */}
          {hasBaselineSide && (
            <div className="mt-3 md:hidden">
              <SegmentedControl<'baseline' | 'candidate'>
                ariaLabel="对比版本"
                size="sm"
                fullWidth
                value={mobileSide}
                onChange={setMobileSide}
                options={[
                  { value: 'baseline', label: '基准 Run A' },
                  { value: 'candidate', label: '对比 Run B' },
                ]}
              />
            </div>
          )}
        </header>

        {/* Main Split Comparison Body */}
        <div className="min-h-0 flex-1 overflow-y-auto p-4 sm:p-5">
          {hasBaselineSide ? (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              <div className={`min-w-0 ${mobileSide === 'baseline' ? 'block' : 'hidden md:block'}`}>
                <TrialColumnView
                  sideLabel="基准 Run A"
                  runLabel={baselineRunLabel}
                  summary={comparisonItem?.baseline}
                  trials={leftTrials}
                  loading={leftLoading}
                  error={leftError}
                  selectedIdx={leftIdx}
                  onSelectIdx={setLeftIdx}
                />
              </div>
              <div className={`min-w-0 ${mobileSide === 'candidate' ? 'block' : 'hidden md:block'}`}>
                <TrialColumnView
                  sideLabel="对比 Run B"
                  runLabel={candidateRunLabel}
                  summary={comparisonItem?.candidate}
                  trials={rightTrials}
                  loading={rightLoading}
                  error={rightError}
                  selectedIdx={rightIdx}
                  onSelectIdx={setRightIdx}
                />
              </div>
            </div>
          ) : (
            <TrialColumnView
              sideLabel={singleRunLabel || '当前运行'}
              runLabel={candidateRunLabel}
              summary={comparisonItem?.candidate}
              trials={rightTrials}
              loading={rightLoading}
              error={rightError}
              selectedIdx={rightIdx}
              onSelectIdx={setRightIdx}
            />
          )}
        </div>

        {/* Footer: Lightweight Inline Human Review */}
        <footer className="shrink-0 border-t border-line bg-panel/90 px-5 py-3.5">
          <div className="flex flex-wrap items-center gap-2.5">
            <div className="flex items-center gap-1.5 text-[12px] font-medium text-fg-muted">
              <AlertTriangle className="h-3.5 w-3.5 text-accent" />
              <span>人工复核标注：</span>
            </div>

            <div className="flex flex-wrap items-center gap-1">
              {(hasBaselineSide ? PAIRWISE_VERDICT_OPTIONS : SINGLE_RUN_VERDICT_OPTIONS).map(
                (opt) => {
                  const active = verdict === opt.value;
                  return (
                    <button
                      key={opt.value}
                      disabled={reviewPending}
                      type="button"
                      onClick={() => {
                        dirtyRef.current = true;
                        reviewEditSeqRef.current += 1;
                        setVerdict(opt.value);
                      }}
                      className={`inline-flex h-7 items-center rounded-full border px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                        active
                          ? 'border-accent/45 bg-accent-soft text-accent'
                          : 'border-line bg-control/60 text-fg-muted hover:border-line-strong hover:text-fg'
                      }`}
                    >
                      {opt.label}
                    </button>
                  );
                },
              )}
            </div>

            <div className="min-w-[180px] flex-1">
              <Input
                value={notes}
                disabled={reviewPending}
                onChange={(e) => {
                  dirtyRef.current = true;
                  reviewEditSeqRef.current += 1;
                  setNotes(e.target.value);
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                    void handleSaveReview();
                  }
                }}
                placeholder="补充复核备注（可选，例如：运镜提示词更精准 / 漏连首帧）"
                className="h-7 text-[12px]"
              />
            </div>

            <Button
              variant="primary"
              size="sm"
              disabled={reviewPending}
              loading={savingReview}
              icon={savingReview ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : undefined}
              onClick={() => void handleSaveReview()}
            >
              保存复核
            </Button>
          </div>
        </footer>
      </aside>
    </div>,
    document.body,
  );
}
