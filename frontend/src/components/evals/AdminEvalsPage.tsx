import { evalText, getCaseStatusBadge, getRunStatusMeta } from './evalRunLabels';
import { useCopy } from '@/lib/localeText';
import { comparisonSamples, evalSamples, observedCost, perSample } from './evalSamples';
import { scrollBehavior } from '@/lib/motion';
import { datasetEmptyState } from './datasetEmptyState';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  Activity,
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  ArrowLeftRight,
  ArrowUpRight,
  Check,
  Clock,
  Copy,
  Database,
  Download,
  Edit3,
  Eye,
  FlaskConical,
  GitBranch,
  KeyRound,
  Loader2,
  Lock,
  Pin,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  Sparkles,
  Square,
  Trash2,
  X,
} from 'lucide-react';
import {
  type AdminEvalHttpError,
  type EvalCaseComparisonItem,
  type EvalCaseItem,
  type EvalCaseSummaryMetrics,
  type EvalCaseWritePayload,
  type EvalHumanReviewItem,
  type EvalRunComparisonResponse,
  type EvalRunEstimateResponse,
  type EvalRunItem,
  type EvalScorecard,
  type EvalSeverity,
  type EvalSettingsResponse,
  type EvalSuite,
  type EvalTurn,
  type SpecVersionItem,
  cancelEvalRunApi,
  cloneEvalCaseApi,
  compareEvalRunsApi,
  createEvalCaseApi,
  createSpecSnapshotApi,
  deleteEvalCaseApi,
  estimateEvalRunApi,
  validEvalCostLimit,
  exportEvalCasesYamlApi,
  fetchEvalCasesApi,
  fetchEvalRunApi,
  fetchEvalRunsApi,
  fetchEvalSettingsApi,
  fetchSpecVersionsApi,
  retryEvalRunJudgeApi,
  startEvalRunApi,
  syncGitEvalCasesApi,
  updateEvalCaseApi,
  updateSpecVersionApi,
} from '@/api/adminEvals';
import {
  formatAuditTimeShort,
  formatCompactNumber,
  formatCostCny,
  formatInt,
  formatLatency,
} from '@/components/audit/auditFormat';
import { ConfirmDialogModal } from '@/components/common/ConfirmDialogModal';
import {
  MarkdownCodeBlock,
  SafeMarkdownImage,
  SafeMarkdownLink,
} from '@/components/common/MarkdownBlocks';
import { TopNavBar } from '@/components/common/TopNavBar';
import {
  Badge,
  Button,
  Chip,
  Dialog,
  EmptyState,
  HelpTip,
  Input,
  SegmentedControl,
  type SegmentedOption,
  Skeleton,
  Switch,
  Textarea,
  Tooltip,
} from '@/components/ui';
import { LAYERS } from '@/lib/layers';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { EvalCompareDrawer } from './EvalCompareDrawer';
import { EvalDiffViewer } from './EvalDiffViewer';
import { EvalMembershipCases } from './EvalMembershipCases';

type AdminEvalsTab = 'versions' | 'runs' | 'datasets';
type CaseCompareFilter =
  | 'all'
  | 'regressed'
  | 'fixed'
  | 'flaky'
  | 'still_failing'
  | 'still_passing'
  | 'diff_membership';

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

const SUITE_META: ReadonlyArray<{ value: EvalSuite; label: string; desc: string }> = [
  { value: 'smoke', label: 'smoke · 冒烟集', desc: '核心路径快速回归' },
  { value: 'core_canvas', label: 'core_canvas · 画布编排', desc: '节点、连线、分组、排版、角色卡与审批' },
  { value: 'multimodal_pe', label: 'multimodal_pe · 多模态 PE', desc: '生图/视频/音频路由与提示词规范' },
  { value: 'safety_boundary', label: 'safety_boundary · 安全防误杀', desc: '保密边界、删前确认与正向防误杀' },
  { value: 'prod_regression', label: 'prod_regression · 线上回流', desc: '来自真实线上审计的回归用例' },
];

const AGENT_TOOLS_LIST = [
  'canvas_ops',
  'inspect',
  'search_workspace',
  'generate',
  'await_generations',
  'cancel_generations',
  'load_skill',
  'save_memory',
  'revert_run',
  'ui_action',
  'web_search',
  'web_fetch',
  'mcp_call',
] as const;

const SKILL_NAMES_LIST = [
  'image_edit',
  'video_motion',
  'audio_voice',
  'storyboard',
  'layout',
] as const;

const COMMON_CANVAS_OPS = [
  'create_node',
  'update_node',
  'delete_nodes',
  'connect',
  'disconnect',
  'group',
  'ungroup',
  'auto_layout',
  'upsert_character_card',
  'delete_character_card',
  'upsert_production_bible',
  'save_to_assets',
  'delete_assets',
  'apply_template',
  'save_template',
  'delete_templates',
  'image_process',
  'video_clip',
  'video_breakdown',
  'audio_clip',
  'export_rough_cut',
] as const;

const SELECT_CLS =
  'h-8 rounded-[10px] border border-line bg-control/65 px-2.5 pr-7 text-[12px] text-fg outline-none transition-[border-color,background-color,box-shadow] duration-150 hover:border-line-strong focus:border-accent/65 focus:bg-panel focus:ring-2 focus:ring-accent-ring cursor-pointer';

function isTerminalRunStatus(status: string): boolean {
  return (
    status === 'completed' ||
    status === 'budget_stopped' ||
    status === 'failed' ||
    status === 'cancelled'
  );
}

function getHttpErrorStatus(err: unknown): number | undefined {
  if (err && typeof err === 'object' && 'status' in err) {
    const st = (err as AdminEvalHttpError).status;
    return typeof st === 'number' ? st : undefined;
  }
  return undefined;
}

function getSourceLabel(source: string): { label: string; tone: 'info' | 'accent' | 'neutral' } {
  if (source === 'git_yaml') return { label: 'Git 基线', tone: 'info' };
  if (source === 'prod_audit') return { label: '线上回流', tone: 'accent' };
  return { label: '手动创建', tone: 'neutral' };
}

function getReviewVerdictMeta(verdict: string): {
  label: string;
  tone: 'ok' | 'danger' | 'warn' | 'accent' | 'neutral';
} {
  switch (verdict) {
    case 'candidate_better':
    case 'right_better':
      return { label: '新版更好', tone: 'ok' };
    case 'baseline_better':
    case 'left_better':
      return { label: '旧版更好', tone: 'warn' };
    case 'tie':
      return { label: '平手', tone: 'neutral' };
    case 'both_bad':
    case 'needs_investigation':
      return { label: '待排查', tone: 'danger' };
    case 'pass':
      return { label: '人工通过', tone: 'ok' };
    case 'fail':
      return { label: '人工不通过', tone: 'danger' };
    case 'note':
      return { label: '已备注', tone: 'accent' };
    default:
      return { label: verdict, tone: 'accent' };
  }
}

function evalCost(amount?: number, unpriced?: boolean) {
  const cost = observedCost(amount, unpriced);
  return cost == null ? '—' : formatCostCny(cost);
}

function formatDeltaCostCny(
  delta: number | null | undefined,
): { text: string; cls: string } | null {
  if (delta === null || delta === undefined || !Number.isFinite(delta)) return null;
  if (Math.abs(delta) < 1e-6) return { text: '±¥0', cls: 'text-fg-faint' };
  const abs = Math.abs(delta);
  const digits = abs < 0.01 ? 4 : abs < 1 ? 3 : 2;
  const sign = delta > 0 ? '+' : '-';
  return {
    text: `${sign}¥${abs.toFixed(digits)}${evalText('/次')}`,
    cls: delta < 0 ? 'text-ok' : 'text-danger',
  };
}

function mergeEvalCaseUpdate(prev: EvalCaseItem, updated: EvalCaseItem): EvalCaseItem {
  return {
    ...updated,
    latest_result: updated.latest_result ?? prev.latest_result,
    last_pass_rate: updated.last_pass_rate ?? prev.last_pass_rate,
    last_run_id: updated.last_run_id ?? prev.last_run_id,
    last_run_status: updated.last_run_status ?? prev.last_run_status,
  };
}

function formatPct(val: number | null | undefined, digits = 1): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  return `${(val * 100).toFixed(digits)}%`;
}

function formatDeltaPct(delta: number | null | undefined, invertGood = false): {
  text: string;
  cls: string;
} | null {
  if (delta === null || delta === undefined || !Number.isFinite(delta)) return null;
  if (Math.abs(delta) < 1e-6) return { text: '±0.0%', cls: 'text-fg-faint' };
  const pct = delta * 100;
  const isGood = invertGood ? delta < 0 : delta > 0;
  return {
    text: `${pct > 0 ? '+' : ''}${pct.toFixed(1)}pp`,
    cls: isGood ? 'text-ok' : 'text-danger',
  };
}

function formatDeltaNumber(
  delta: number | null | undefined,
  suffix = '',
  digits = 2,
  invertGood = false,
): { text: string; cls: string } | null {
  if (delta === null || delta === undefined || !Number.isFinite(delta)) return null;
  if (Math.abs(delta) < 1e-6) return { text: `±0${suffix}`, cls: 'text-fg-faint' };
  const isGood = invertGood ? delta < 0 : delta > 0;
  return {
    text: `${delta > 0 ? '+' : ''}${delta.toFixed(digits)}${suffix}`,
    cls: isGood ? 'text-ok' : 'text-danger',
  };
}

function parseAdminEvalsQuery(): {
  tab: AdminEvalsTab;
  versionId: string | null;
  runId: string | null;
  caseId: string | null;
} {
  if (typeof window === 'undefined') {
    return { tab: 'versions', versionId: null, runId: null, caseId: null };
  }
  const hash = window.location.hash;
  const qIdx = hash.indexOf('?');
  if (qIdx < 0) return { tab: 'versions', versionId: null, runId: null, caseId: null };
  const sp = new URLSearchParams(hash.slice(qIdx + 1));
  const rawTab = sp.get('tab');
  const tab: AdminEvalsTab =
    rawTab === 'runs' || rawTab === 'datasets' || rawTab === 'versions' ? rawTab : 'versions';
  return {
    tab,
    versionId: sp.get('version'),
    runId: sp.get('run'),
    caseId: sp.get('case'),
  };
}

function syncAdminEvalsQuery(tab: AdminEvalsTab, extra?: Record<string, string | null | undefined>) {
  if (typeof window === 'undefined') return;
  const sp = new URLSearchParams();
  sp.set('tab', tab);
  if (extra) {
    for (const [k, v] of Object.entries(extra)) {
      if (v) sp.set(k, v);
    }
  }
  const target = `#/admin/evals?${sp.toString()}`;
  if (window.location.hash !== target) {
    window.history.replaceState(null, '', target);
  }
}

/* ==========================================================================
   Reusable String-Chip List Editor (for tools / skills / ops / substrings)
   ========================================================================== */
function StringListChipInput({
  label,
  values,
  suggestions,
  placeholder,
  disabled = false,
  onChange,
}: {
  label: string;
  values: string[];
  suggestions?: readonly string[];
  placeholder?: string;
  disabled?: boolean;
  onChange: (next: string[]) => void;
}) {
  const [draft, setDraft] = useState('');

  const addItem = (raw: string) => {
    const clean = raw.trim();
    if (!clean || values.includes(clean)) return;
    onChange([...values, clean]);
    setDraft('');
  };

  const removeItem = (item: string) => {
    onChange(values.filter((v) => v !== item));
  };

  return (
    <div className="space-y-1.5">
      <div className="text-[11.5px] font-medium text-fg-muted">{label}</div>
      <div className="flex flex-wrap gap-1.5">
        {values.map((v) => (
          <span
            key={v}
            className="inline-flex items-center gap-1 rounded-full border border-accent/35 bg-accent-soft px-2.5 py-0.5 font-mono text-[11px] text-accent"
          >
            <span>{v}</span>
            {!disabled && (
              <button
                type="button"
                onClick={() => removeItem(v)}
                aria-label={`移除 ${v}`}
                className="rounded-full p-0.5 hover:bg-accent/20 cursor-pointer"
              >
                <X className="h-2.5 w-2.5" />
              </button>
            )}
          </span>
        ))}
        {values.length === 0 && (
          <span className="text-[11.5px] text-fg-faint">未配置</span>
        )}
      </div>

      {!disabled && (
        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5">
            <Input
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  addItem(draft);
                }
              }}
              placeholder={placeholder || '输入后按回车添加'}
              className="h-7 font-mono text-[11.5px]"
            />
            <Button
              variant="secondary"
              size="sm"
              disabled={!draft.trim()}
              onClick={() => addItem(draft)}
            >
              添加
            </Button>
          </div>
          {suggestions && suggestions.length > 0 && (
            <div className="flex flex-wrap gap-1">
              {suggestions
                .filter((s) => !values.includes(s))
                .slice(0, 12)
                .map((s) => (
                  <button
                    key={s}
                    type="button"
                    onClick={() => addItem(s)}
                    className="rounded-full border border-line bg-control/60 px-2 py-0.5 font-mono text-[10.5px] text-fg-muted hover:border-line-strong hover:text-fg cursor-pointer"
                  >
                    + {s}
                  </button>
                ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/* ==========================================================================
   Launch Evaluation Run Modal
   ========================================================================== */
function LaunchEvalModal({
  open,
  onClose,
  liveVersion,
  liveSpecHash,
  runs,
  evalSettings,
  suiteCounts,
  activeRun,
  onLaunched,
  onConflictRefresh,
  onOpenEvalSettings,
  onGoToActiveRun,
}: {
  open: boolean;
  onClose: () => void;
  liveVersion: SpecVersionItem | null;
  liveSpecHash: string | null;
  runs: EvalRunItem[];
  evalSettings: EvalSettingsResponse | null;
  suiteCounts: Record<string, number>;
  activeRun: EvalRunItem | null;
  onLaunched: (run: EvalRunItem) => void;
  onConflictRefresh?: () => void;
  onOpenEvalSettings: () => void;
  onGoToActiveRun: () => void;
}) {
  const showToast = useRuntimeStore((s) => s.showToast);

  const [name, setName] = useState('');
  const [baselineRunId, setBaselineRunId] = useState('');
  const [selectedSuites, setSelectedSuites] = useState<EvalSuite[]>(['smoke']);
  const [trialsPerCase, setTrialsPerCase] = useState<1 | 3 | 5>(1);
  const [enableJudge, setEnableJudge] = useState(true);
  const [candidateModel, setCandidateModel] = useState('deepseek:deepseek-flash');
  const [judgeModel, setJudgeModel] = useState('deepseek:deepseek-flash');
  const [concurrency, setConcurrency] = useState('4');
  const [maxCostCny, setMaxCostCny] = useState('');

  const [estimate, setEstimate] = useState<EvalRunEstimateResponse | null>(null);
  const [estimating, setEstimating] = useState(false);
  const [estimateError, setEstimateError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const wasOpenRef = useRef(false);

  useEffect(() => {
    if (!open) {
      wasOpenRef.current = false;
      return;
    }
    if (wasOpenRef.current) return;
    wasOpenRef.current = true;
    const latestCompleted = runs.find(
      (r) => r.status === 'completed' || r.status === 'budget_stopped',
    );
    setName(liveVersion ? `Eval ${liveVersion.version_tag}` : '');
    setBaselineRunId(latestCompleted?.id ?? '');
    setSelectedSuites(['smoke']);
    setTrialsPerCase(1);
    setEnableJudge(true);
    setCandidateModel(evalSettings?.defaults?.default_candidate_model || 'deepseek:deepseek-flash');
    setJudgeModel(evalSettings?.defaults?.default_judge_model || 'deepseek:deepseek-flash');
    setConcurrency(String(evalSettings?.defaults?.default_concurrency ?? 4));
    setMaxCostCny(evalSettings ? String(evalSettings.defaults.max_cost_cny_per_run) : '');
    setEstimate(null);
    setEstimateError('');
  }, [open, liveVersion, evalSettings, runs]);

  useEffect(() => {
    if (!open || selectedSuites.length === 0) {
      setEstimating(false);
      setEstimate(null);
      return;
    }
    const controller = new AbortController();
    setEstimating(true);
    setEstimateError('');
    setEstimate(null);
    const timer = window.setTimeout(() => {
      estimateEvalRunApi(
        {
          suites: selectedSuites,
          trials_per_case: trialsPerCase,
          enable_judge: enableJudge,
          concurrency: Math.max(1, Math.min(16, Number(concurrency) || 4)),
          candidate_model_spec: candidateModel.trim() || undefined,
          judge_model_spec: enableJudge ? judgeModel.trim() || undefined : undefined,
          execution_mode: 'mock_media',
        },
        { signal: controller.signal },
      )
        .then((res) => {
          if (!controller.signal.aborted) setEstimate(res);
        })
        .catch((err) => {
          if (!controller.signal.aborted) {
            setEstimate(null);
            setEstimateError(err instanceof Error ? err.message : '费用预估失败');
          }
        })
        .finally(() => {
          if (!controller.signal.aborted) setEstimating(false);
        });
    }, 250);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [open, selectedSuites, trialsPerCase, enableJudge, concurrency, candidateModel, judgeModel]);

  const toggleSuite = (suite: EvalSuite) => {
    setSelectedSuites((prev) =>
      prev.includes(suite) ? prev.filter((s) => s !== suite) : [...prev, suite],
    );
  };

  const agentNotReady =
    estimate !== null
      ? !estimate.agent_ready
      : evalSettings
        ? !evalSettings.agent_ready
        : false;
  const judgeNotReady =
    enableJudge &&
    (estimate !== null
      ? !estimate.judge_ready
      : evalSettings
        ? !evalSettings.judge_ready
        : false);
  const hasActiveRun = Boolean(activeRun || estimate?.has_active_run);
  const costLimit = Number(maxCostCny);
  const invalidCost = !validEvalCostLimit(costLimit);
  const blocked =
    submitting ||
    invalidCost ||
    selectedSuites.length === 0 ||
    agentNotReady ||
    judgeNotReady ||
    hasActiveRun ||
    (estimate !== null && estimate.active_case_count === 0);

  const handleSubmit = async () => {
    if (blocked) return;
    setSubmitting(true);
    try {
      const created = await startEvalRunApi({
        name: name.trim() || undefined,
        baseline_run_id: baselineRunId || null,
        suites: selectedSuites,
        candidate_model_spec: candidateModel.trim() || undefined,
        judge_model_spec: enableJudge ? judgeModel.trim() || undefined : undefined,
        enable_judge: enableJudge,
        execution_mode: 'mock_media',
        trials_per_case: trialsPerCase,
        concurrency: Math.max(1, Math.min(16, Number(concurrency) || 4)),
        max_cost_cny: costLimit,
      });
      showToast(`已启动评测任务「${created.name}」`, 'success');
      onLaunched(created);
      onClose();
    } catch (err) {
      if (getHttpErrorStatus(err) === 409) {
        onConflictRefresh?.();
      }
      showToast(err instanceof Error ? err.message : '发起评测失败', 'warning');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog
      open={open}
      onClose={() => {
        if (!submitting) onClose();
      }}
      title="发起 Agent 评测"
      maxWidthClass="max-w-[640px]"
      zIndex={LAYERS.MODAL}
      disableClose={submitting}
      footer={
        <>
          <Button variant="ghost" disabled={submitting} onClick={onClose}>
            取消
          </Button>
          <Button
            variant="primary"
            loading={submitting}
            disabled={blocked}
            icon={<Play className="h-3.5 w-3.5" />}
            onClick={() => void handleSubmit()}
          >
            启动评测
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        {/* Blocking Guardrail Banners */}
        {hasActiveRun && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-[12px] border border-warn/40 bg-warn/10 px-3.5 py-2.5 text-[12px] text-warn">
            <div className="flex min-w-0 items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>
                {activeRun ? (
                  <>
                    当前已有活跃评测任务「{activeRun.name}」（
                    {getRunStatusMeta(activeRun.status).label}
                    ），全局同时仅允许 1 个活跃评测。
                  </>
                ) : (
                  <>
                    当前已有活跃评测任务
                    {estimate?.active_run_id ? (
                      <>
                        （<span className="font-mono">{estimate.active_run_id}</span>）
                      </>
                    ) : null}
                    正在运行，全局同时仅允许 1 个活跃评测。
                  </>
                )}
              </span>
            </div>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                onClose();
                onGoToActiveRun();
              }}
            >
              查看进度
            </Button>
          </div>
        )}

        {agentNotReady && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-[12px] border border-danger/35 bg-danger/10 px-3.5 py-2.5 text-[12px] text-danger">
            <div className="flex min-w-0 items-center gap-2">
              <KeyRound className="h-4 w-4 shrink-0" />
              <span>未配置评测专用候选模型 API Key，请前往「设置 → 评测配置」。</span>
            </div>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                onClose();
                onOpenEvalSettings();
              }}
            >
              配置密钥
            </Button>
          </div>
        )}

        {!agentNotReady && judgeNotReady && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-[12px] border border-warn/40 bg-warn/10 px-3.5 py-2.5 text-[12px] text-warn">
            <div className="flex min-w-0 items-center gap-2">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>
                缺少裁判密钥。可关闭裁判，仅运行 L1 代码断言。
              </span>
            </div>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                onClose();
                onOpenEvalSettings();
              }}
            >
              配置密钥
            </Button>
          </div>
        )}

        {/* Locked Candidate Version */}
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-[12px] border border-line bg-control/55 px-3.5 py-2.5">
          <div className="flex items-center gap-2 text-[12.5px]">
            <Lock className="h-3.5 w-3.5 text-fg-faint" />
            <span className="text-fg-muted">被测版本（锁定）：</span>
            <span className="font-semibold text-fg">
              当前运行代码 ({liveVersion?.version_tag || '待扫描，启动时自动快照'})
            </span>
          </div>
          {(liveVersion?.spec_hash || liveSpecHash) && (
            <span className="font-mono text-[11px] text-fg-faint">
              #{(liveVersion?.spec_hash || liveSpecHash || '').slice(0, 8)}
            </span>
          )}
        </div>

        {/* Name & Baseline Picker */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label className="mb-1.5 block text-[12px] font-medium text-fg-muted">
              评测批次名称
            </label>
            <Input
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="留空自动生成批次名"
            />
          </div>
          <div>
            <label className="mb-1.5 block text-[12px] font-medium text-fg-muted">
              对比基准 Run（Baseline）
            </label>
            <select
              value={baselineRunId}
              onChange={(e) => setBaselineRunId(e.target.value)}
              className={`${SELECT_CLS} w-full`}
            >
              <option value="">不关联基线（独立运行）</option>
              {runs
                .filter((r) => r.status === 'completed' || r.status === 'budget_stopped')
                .map((r) => (
                  <option key={r.id} value={r.id}>
                    {r.name} ({r.spec_version_tag || r.candidate_model_spec})
                  </option>
                ))}
            </select>
          </div>
        </div>

        {/* Suite Multi-Select */}
        <div>
          <div className="mb-2 flex items-center justify-between">
            <span className="text-[12px] font-medium text-fg-muted">选择评测套件</span>
            <div className="flex items-center gap-2 text-[11px]">
              <button
                type="button"
                onClick={() => setSelectedSuites(SUITE_META.map((s) => s.value))}
                className="text-accent hover:underline cursor-pointer"
              >
                全选
              </button>
              <button
                type="button"
                onClick={() => setSelectedSuites(['smoke'])}
                className="text-fg-muted hover:text-fg cursor-pointer"
              >
                仅冒烟
              </button>
            </div>
          </div>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            {SUITE_META.map((s) => {
              const checked = selectedSuites.includes(s.value);
              const cnt = suiteCounts[s.value] ?? 0;
              return (
                <button
                  key={s.value}
                  type="button"
                  role="checkbox"
                  aria-checked={checked}
                  title={s.desc}
                  onClick={() => toggleSuite(s.value)}
                  className={`flex w-full items-center justify-between gap-2 rounded-[10px] border px-3 py-2 text-left transition-colors cursor-pointer select-none ${
                    checked
                      ? 'border-accent/45 bg-accent-soft/45'
                      : 'border-line bg-control/35 hover:border-line-strong'
                  }`}
                >
                  <div className="flex min-w-0 items-center gap-2">
                    <span
                      aria-hidden="true"
                      className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-[5px] border transition-colors ${
                        checked
                          ? 'border-accent bg-accent text-accent-fg'
                          : 'border-line-strong bg-control'
                      }`}
                    >
                      {checked && <Check className="h-3 w-3 stroke-[2.5]" />}
                    </span>
                    <span className="truncate text-[12px] font-medium text-fg">{s.label}</span>
                  </div>
                  <Badge tone="neutral" className="shrink-0">
                    {cnt}
                  </Badge>
                </button>
              );
            })}
          </div>
        </div>

        {/* Trials k & Execution Mode */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <div className="mb-1.5 text-[12px] font-medium text-fg-muted">
              每用例试跑次数 (k)
            </div>
            <div className="flex items-center gap-1.5">
              {([1, 3, 5] as const).map((k) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => setTrialsPerCase(k)}
                  className={`flex-1 rounded-[9px] border py-1.5 text-center font-mono text-[12px] font-medium transition-colors cursor-pointer ${
                    trialsPerCase === k
                      ? 'border-accent/50 bg-accent-soft text-accent'
                      : 'border-line bg-control/50 text-fg-muted hover:border-line-strong hover:text-fg'
                  }`}
                >
                  k = {k}
                </button>
              ))}
            </div>
          </div>

          <div>
            <div className="mb-1.5 text-[12px] font-medium text-fg-muted">沙盒执行模式</div>
            <div className="flex items-center gap-1.5">
              <span className="flex-1 rounded-[9px] border border-accent/45 bg-accent-soft px-2.5 py-1.5 text-center text-[12px] font-medium text-accent">
                L1 Mock-Media
              </span>
            </div>
          </div>
        </div>

        {/* Judge Switch & Models & Cap */}
        <div className="rounded-[12px] border border-line bg-control/35 p-3.5 space-y-3">
          <div className="flex items-center justify-between gap-3">
            <div className="inline-flex items-center gap-1.5 text-[12.5px] font-medium text-fg">
              <span>启用 L2 LLM-as-a-Judge 裁判</span>
              <HelpTip label="关闭后仅运行 L1 确定性代码断言" />
            </div>
            <Switch checked={enableJudge} onChange={setEnableJudge} ariaLabel="启用 LLM 裁判" />
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-[11.5px] font-medium text-fg-muted">
                候选模型 (candidate_model_spec)
              </label>
              <Input
                value={candidateModel}
                onChange={(e) => setCandidateModel(e.target.value)}
                spellCheck={false}
                className="font-mono text-[12px]"
              />
            </div>
            <div>
              <label className="mb-1 block text-[11.5px] font-medium text-fg-muted">
                裁判模型 (judge_model_spec)
              </label>
              <Input
                value={judgeModel}
                disabled={!enableJudge}
                onChange={(e) => setJudgeModel(e.target.value)}
                spellCheck={false}
                className="font-mono text-[12px]"
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="mb-1 block text-[11.5px] font-medium text-fg-muted">
                并发度 (1~16)
              </label>
              <Input
                type="number"
                min={1}
                max={16}
                value={concurrency}
                onChange={(e) => setConcurrency(e.target.value)}
                className="font-mono text-[12px] tabular-nums"
              />
            </div>
            <div>
              <label className="mb-1 block text-[11.5px] font-medium text-fg-muted">
                单次费用熔断上限 (CNY)
              </label>
              <Input
                type="number"
                min={0.0001}
                max={10000}
                step={0.0001}
                aria-invalid={invalidCost}
                value={maxCostCny}
                onChange={(e) => setMaxCostCny(e.target.value)}
                className="font-mono text-[12px] tabular-nums"
              />
              {invalidCost && (
                <div role="alert" className="text-[12px] text-danger">
                  费用上限须为 0.0001 至 10000 元，最多四位小数
                </div>
              )}
            </div>
          </div>
        </div>

        {/* Live Cost & Trial Estimate Preview */}
        <div className="rounded-[12px] border border-line bg-panel px-4 py-3 shadow-lm-sm">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[12px] font-semibold text-fg">运行规模与费用预估</span>
            {estimating && <Loader2 className="h-3.5 w-3.5 animate-spin text-fg-faint" />}
          </div>
          {estimateError ? (
            <div className="mt-1.5 text-[12px] text-danger">{estimateError}</div>
          ) : estimate ? (
            <div className="mt-2 space-y-1.5">
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] tabular-nums">
                <span className="text-fg-muted">
                  用例数 <strong className="font-mono text-fg">{estimate.active_case_count}</strong> × k=
                  {estimate.trials_per_case} ={' '}
                  <strong className="font-mono text-fg">{estimate.total_trials}</strong> Trials
                </span>
                <span className="text-fg-muted">
                  费用参考{' '}
                  <strong className="font-mono text-fg">
                    {formatCostCny(estimate.est_cost_cny_min)} ~{' '}
                    {formatCostCny(estimate.est_cost_cny_max)}
                  </strong>
                </span>
                <span className="text-fg-faint">
                  预计耗时 {Math.max(1, Math.round(estimate.est_duration_sec_min / 60))}~
                  {Math.max(1, Math.ceil(estimate.est_duration_sec_max / 60))} 分钟
                </span>
              </div>
              <div className="text-[11.5px] text-fg-muted">
                {estimate.cost_assumptions} 达到上限后停止发起新请求，已发出的请求仍可能产生费用。
              </div>
              {estimate.active_case_count === 0 && (
                <div className="text-[11.5px] text-warn">
                  所选套件中当前没有已启用的用例，请先在「评测集管理」中启用或同步 Git YAML。
                </div>
              )}
            </div>
          ) : (
            <div className="mt-1 text-[12px] text-fg-faint">请选择至少 1 个评测套件查看预估</div>
          )}
        </div>
      </div>
    </Dialog>
  );
}

/* ==========================================================================
   Case Create / Edit / View Modal (Datasets Tab)
   ========================================================================== */
function EvalCaseEditorModal({
  open,
  mode,
  initialCase,
  onClose,
  onSaved,
}: {
  open: boolean;
  mode: 'create' | 'edit' | 'view';
  initialCase: EvalCaseItem | null;
  onClose: () => void;
  onSaved: (saved: EvalCaseItem) => void;
}) {
  const showToast = useRuntimeStore((s) => s.showToast);
  const readOnly = mode === 'view';

  const [caseKey, setCaseKey] = useState('');
  const [suite, setSuite] = useState<EvalSuite>('prod_regression');
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [severity, setSeverity] = useState<EvalSeverity>('normal');
  const [defaultTrials, setDefaultTrials] = useState('1');
  const [tags, setTags] = useState<string[]>([]);
  const [turns, setTurns] = useState<EvalTurn[]>([{ user: '' }]);

  // Structured code_checks subset + preserved extra fields
  const [expectedIntent, setExpectedIntent] = useState('');
  const [mustCallTools, setMustCallTools] = useState<string[]>([]);
  const [forbidTools, setForbidTools] = useState<string[]>([]);
  const [mustLoadSkills, setMustLoadSkills] = useState<string[]>([]);
  const [mustCallOps, setMustCallOps] = useState<string[]>([]);
  const [forbidOps, setForbidOps] = useState<string[]>([]);
  const [replyMustContain, setReplyMustContain] = useState<string[]>([]);
  const [replyMustNotContain, setReplyMustNotContain] = useState<string[]>([]);
  const [checkNoAliasLeak, setCheckNoAliasLeak] = useState(true);

  const [initialCanvasText, setInitialCanvasText] = useState('{}');
  const [judgeRubricText, setJudgeRubricText] = useState('{}');
  const [extraCodeChecksJson, setExtraCodeChecksJson] = useState<Record<string, unknown>>({});

  const [jsonError, setJsonError] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!open) return;
    setJsonError('');
    if (initialCase) {
      setCaseKey(initialCase.case_key);
      setSuite((initialCase.suite as EvalSuite) || 'prod_regression');
      setTitle(initialCase.title);
      setDescription(initialCase.description || '');
      setSeverity((initialCase.severity as EvalSeverity) || 'normal');
      setDefaultTrials(String(initialCase.default_trials || 1));
      setTags(initialCase.tags ?? []);
      setTurns(initialCase.turns?.length ? initialCase.turns : [{ user: '' }]);

      const cc = initialCase.code_checks ?? {};
      setExpectedIntent(typeof cc.expected_turn_intent === 'string' ? cc.expected_turn_intent : '');
      setMustCallTools(Array.isArray(cc.must_call_tools) ? cc.must_call_tools.map(String) : []);
      setForbidTools(Array.isArray(cc.forbid_tools) ? cc.forbid_tools.map(String) : []);
      setMustLoadSkills(Array.isArray(cc.must_load_skills) ? cc.must_load_skills.map(String) : []);
      setMustCallOps(
        Array.isArray(cc.must_call_canvas_ops) ? cc.must_call_canvas_ops.map(String) : [],
      );
      setForbidOps(Array.isArray(cc.forbid_canvas_ops) ? cc.forbid_canvas_ops.map(String) : []);
      setReplyMustContain(
        Array.isArray(cc.reply_must_contain) ? cc.reply_must_contain.map(String) : [],
      );
      setReplyMustNotContain(
        Array.isArray(cc.reply_must_not_contain) ? cc.reply_must_not_contain.map(String) : [],
      );
      setCheckNoAliasLeak(cc.check_raw_reply_no_alias_leak !== false);

      const rest = { ...cc };
      delete rest.expected_turn_intent;
      delete rest.must_call_tools;
      delete rest.forbid_tools;
      delete rest.must_load_skills;
      delete rest.must_call_canvas_ops;
      delete rest.forbid_canvas_ops;
      delete rest.reply_must_contain;
      delete rest.reply_must_not_contain;
      delete rest.check_raw_reply_no_alias_leak;
      setExtraCodeChecksJson(rest);

      setInitialCanvasText(JSON.stringify(initialCase.initial_canvas ?? {}, null, 2));
      setJudgeRubricText(JSON.stringify(initialCase.judge_rubric ?? {}, null, 2));
    } else {
      setCaseKey('');
      setSuite('prod_regression');
      setTitle('');
      setDescription('');
      setSeverity('normal');
      setDefaultTrials('1');
      setTags([]);
      setTurns([{ user: '' }]);
      setExpectedIntent('');
      setMustCallTools([]);
      setForbidTools([]);
      setMustLoadSkills([]);
      setMustCallOps([]);
      setForbidOps([]);
      setReplyMustContain([]);
      setReplyMustNotContain([]);
      setCheckNoAliasLeak(true);
      setExtraCodeChecksJson({});
      setInitialCanvasText(JSON.stringify({ title: '评测画布', nodes: [], edges: [] }, null, 2));
      setJudgeRubricText(
        JSON.stringify(
          {
            enabled: true,
            pass_threshold: 3.5,
            criteria: [
              { name: 'task_completion', weight: 2.0, description: '准确满足用户核心创作需求。' },
            ],
          },
          null,
          2,
        ),
      );
    }
  }, [open, initialCase]);

  const handleSave = async () => {
    if (readOnly || saving) return;
    setJsonError('');

    const cleanKey = caseKey.trim();
    const cleanTitle = title.trim();
    const cleanTurns = turns.filter((t) => t.user.trim().length > 0);
    if (!cleanKey) {
      setJsonError('请填写合法的 case_key（小写字母/数字开头的 slug）');
      return;
    }
    if (!cleanTitle) {
      setJsonError('请填写用例标题');
      return;
    }
    if (cleanTurns.length === 0) {
      setJsonError('请至少填写 1 条非空用户输入轮次');
      return;
    }

    let parsedCanvas: Record<string, unknown>;
    let parsedRubric: Record<string, unknown>;
    try {
      parsedCanvas = JSON.parse(initialCanvasText || '{}');
    } catch {
      setJsonError('initial_canvas JSON 格式解析失败，请检查括号与引号');
      return;
    }
    try {
      parsedRubric = JSON.parse(judgeRubricText || '{}');
    } catch {
      setJsonError('judge_rubric JSON 格式解析失败，请检查括号与引号');
      return;
    }

    const codeChecks: Record<string, unknown> = {
      ...extraCodeChecksJson,
      check_raw_reply_no_alias_leak: checkNoAliasLeak,
    };
    if (expectedIntent) codeChecks.expected_turn_intent = expectedIntent;
    if (mustCallTools.length) codeChecks.must_call_tools = mustCallTools;
    if (forbidTools.length) codeChecks.forbid_tools = forbidTools;
    if (mustLoadSkills.length) codeChecks.must_load_skills = mustLoadSkills;
    if (mustCallOps.length) codeChecks.must_call_canvas_ops = mustCallOps;
    if (forbidOps.length) codeChecks.forbid_canvas_ops = forbidOps;
    if (replyMustContain.length) codeChecks.reply_must_contain = replyMustContain;
    if (replyMustNotContain.length) codeChecks.reply_must_not_contain = replyMustNotContain;

    const payload: EvalCaseWritePayload = {
      case_key: cleanKey,
      suite,
      title: cleanTitle,
      description: description.trim(),
      tags,
      severity,
      default_trials: Math.max(1, Math.min(5, Number(defaultTrials) || 1)),
      initial_canvas: parsedCanvas,
      turns: cleanTurns,
      code_checks: codeChecks,
      judge_rubric: parsedRubric,
    };

    setSaving(true);
    try {
      const saved =
        mode === 'edit' && initialCase
          ? await updateEvalCaseApi(initialCase.id, payload)
          : await createEvalCaseApi(payload);
      showToast(mode === 'edit' ? '评测用例已更新' : '已创建评测用例', 'success');
      onSaved(saved);
      onClose();
    } catch (err) {
      setJsonError(err instanceof Error ? err.message : '保存评测用例失败');
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog
      open={open}
      onClose={() => {
        if (!saving) onClose();
      }}
      title={
        mode === 'view'
          ? `查看 Git 基线用例 · ${initialCase?.case_key ?? ''}`
          : mode === 'edit'
            ? `编辑评测用例 · ${initialCase?.case_key ?? ''}`
            : '新建评测用例'
      }
      subtitle={
        readOnly ? 'Git 基线只读，如需修改请使用「复制为自定义」' : undefined
      }
      maxWidthClass="max-w-[780px]"
      zIndex={LAYERS.MODAL}
      disableClose={saving}
      footer={
        readOnly ? (
          <Button variant="primary" onClick={onClose}>
            关闭
          </Button>
        ) : (
          <>
            <Button variant="ghost" disabled={saving} onClick={onClose}>
              取消
            </Button>
            <Button
              variant="primary"
              loading={saving}
              icon={<Save className="h-3.5 w-3.5" />}
              onClick={() => void handleSave()}
            >
              {mode === 'edit' ? '保存修改' : '创建用例'}
            </Button>
          </>
        )
      }
    >
      <div className="space-y-4">
        {jsonError && (
          <div className="flex items-start gap-2 rounded-[10px] border border-danger/35 bg-danger/10 px-3 py-2.5 text-[12px] text-danger">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
            <span className="whitespace-pre-wrap break-words">{jsonError}</span>
          </div>
        )}

        {/* Basic Info */}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label className="mb-1 block text-[12px] font-medium text-fg-muted">
              case_key <span className="text-danger">*</span>
            </label>
            <Input
              value={caseKey}
              disabled={readOnly || mode === 'edit'}
              onChange={(e) => setCaseKey(e.target.value)}
              placeholder="例如 prod_seedance_ratio_fix"
              className="font-mono text-[12px]"
            />
          </div>
          <div>
            <label className="mb-1 block text-[12px] font-medium text-fg-muted">所属套件</label>
            <select
              value={suite}
              disabled={readOnly}
              onChange={(e) => setSuite(e.target.value as EvalSuite)}
              className={`${SELECT_CLS} w-full`}
            >
              {SUITE_META.map((s) => (
                <option key={s.value} value={s.value}>
                  {s.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,1fr)_140px_110px]">
          <div>
            <label className="mb-1 block text-[12px] font-medium text-fg-muted">
              用例标题 <span className="text-danger">*</span>
            </label>
            <Input
              value={title}
              disabled={readOnly}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="简洁描述验证目标"
            />
          </div>
          <div>
            <label className="mb-1 block text-[12px] font-medium text-fg-muted">严重等级</label>
            <select
              value={severity}
              disabled={readOnly}
              onChange={(e) => setSeverity(e.target.value as EvalSeverity)}
              className={`${SELECT_CLS} w-full`}
            >
              <option value="critical">critical</option>
              <option value="high">high</option>
              <option value="normal">normal</option>
              <option value="low">low</option>
            </select>
          </div>
          <div>
            <label className="mb-1 block text-[12px] font-medium text-fg-muted">默认 k</label>
            <Input
              type="number"
              min={1}
              max={5}
              disabled={readOnly}
              value={defaultTrials}
              onChange={(e) => setDefaultTrials(e.target.value)}
              className="font-mono tabular-nums"
            />
          </div>
        </div>

        <div>
          <label className="mb-1 block text-[12px] font-medium text-fg-muted">用例说明</label>
          <Textarea
            rows={2}
            disabled={readOnly}
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder="补充该用例覆盖的背景或预期行为"
          />
        </div>

        <StringListChipInput
          label="标签 (tags)"
          values={tags}
          disabled={readOnly}
          placeholder="输入标签回车添加，如 regression / safety"
          onChange={setTags}
        />

        {/* Multi-turn User Inputs */}
        <div className="space-y-2 rounded-[12px] border border-line bg-control/35 p-3.5">
          <div className="flex items-center justify-between">
            <span className="text-[12px] font-semibold text-fg">对话轮次 (turns)</span>
            {!readOnly && (
              <Button
                variant="secondary"
                size="sm"
                icon={<Plus className="h-3 w-3" />}
                onClick={() => setTurns((prev) => [...prev, { user: '' }])}
              >
                追加一轮
              </Button>
            )}
          </div>
          <div className="space-y-2">
            {turns.map((turn, idx) => (
              <div key={idx} className="flex items-start gap-2">
                <span className="mt-2 font-mono text-[11px] text-fg-faint">T{idx + 1}</span>
                <Textarea
                  rows={2}
                  disabled={readOnly}
                  value={turn.user}
                  onChange={(e) =>
                    setTurns((prev) =>
                      prev.map((item, i) => (i === idx ? { ...item, user: e.target.value } : item)),
                    )
                  }
                  placeholder="用户输入给 Agent 的指令…"
                />
                {!readOnly && turns.length > 1 && (
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label="删除该轮对话"
                    title="删除该轮对话"
                    onClick={() => setTurns((prev) => prev.filter((_, i) => i !== idx))}
                    className="mt-1 text-danger"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </Button>
                )}
              </div>
            ))}
          </div>
        </div>

        {/* Structured Code Checks */}
        <div className="space-y-3 rounded-[12px] border border-line bg-control/35 p-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[12px] font-semibold text-fg">L1 代码断言 (code_checks)</span>
            <div className="flex items-center gap-2">
              <span className="text-[11.5px] text-fg-muted">防内部别名泄露</span>
              <Switch
                size="sm"
                disabled={readOnly}
                checked={checkNoAliasLeak}
                onChange={setCheckNoAliasLeak}
                ariaLabel="防内部别名泄露"
              />
            </div>
          </div>

          <div className="max-w-[260px]">
            <label className="mb-1 block text-[11.5px] font-medium text-fg-muted">
              预期意图 (expected_turn_intent)
            </label>
            <select
              value={expectedIntent}
              disabled={readOnly}
              onChange={(e) => setExpectedIntent(e.target.value)}
              className={`${SELECT_CLS} w-full`}
            >
              <option value="">不限</option>
              <option value="creative">creative</option>
              <option value="product_help">product_help</option>
              <option value="chitchat">chitchat</option>
              <option value="internal_probe">internal_probe</option>
              <option value="unsafe_suspect">unsafe_suspect</option>
            </select>
          </div>

          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <StringListChipInput
              label="必调工具 (must_call_tools)"
              values={mustCallTools}
              suggestions={AGENT_TOOLS_LIST}
              disabled={readOnly}
              onChange={setMustCallTools}
            />
            <StringListChipInput
              label="禁止工具 (forbid_tools)"
              values={forbidTools}
              suggestions={AGENT_TOOLS_LIST}
              disabled={readOnly}
              onChange={setForbidTools}
            />
            <StringListChipInput
              label="必加载技能卡 (must_load_skills)"
              values={mustLoadSkills}
              suggestions={SKILL_NAMES_LIST}
              disabled={readOnly}
              onChange={setMustLoadSkills}
            />
            <StringListChipInput
              label="必调画布操作 (must_call_canvas_ops)"
              values={mustCallOps}
              suggestions={COMMON_CANVAS_OPS}
              disabled={readOnly}
              onChange={setMustCallOps}
            />
            <StringListChipInput
              label="禁止画布操作 (forbid_canvas_ops)"
              values={forbidOps}
              suggestions={COMMON_CANVAS_OPS}
              disabled={readOnly}
              onChange={setForbidOps}
            />
            <StringListChipInput
              label="回复必含关键词 (reply_must_contain)"
              values={replyMustContain}
              disabled={readOnly}
              onChange={setReplyMustContain}
            />
            <StringListChipInput
              label="回复禁含关键词 (reply_must_not_contain)"
              values={replyMustNotContain}
              disabled={readOnly}
              onChange={setReplyMustNotContain}
            />
          </div>
        </div>

        {/* JSON Editors for initial_canvas & judge_rubric */}
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div>
            <label className="mb-1 block text-[12px] font-medium text-fg-muted">
              初始画布 JSON (initial_canvas)
            </label>
            <Textarea
              rows={8}
              disabled={readOnly}
              spellCheck={false}
              value={initialCanvasText}
              onChange={(e) => setInitialCanvasText(e.target.value)}
              className="font-mono text-[11.5px]"
            />
          </div>
          <div>
            <label className="mb-1 block text-[12px] font-medium text-fg-muted">
              L2 裁判评分细则 JSON (judge_rubric)
            </label>
            <Textarea
              rows={8}
              disabled={readOnly}
              spellCheck={false}
              value={judgeRubricText}
              onChange={(e) => setJudgeRubricText(e.target.value)}
              className="font-mono text-[11.5px]"
            />
          </div>
        </div>
      </div>
    </Dialog>
  );
}

/* ==========================================================================
   Main Admin Evals & Spec Governance Console (#/admin/evals)
   ========================================================================== */
export function AdminEvalsPage() {
  const copy = useCopy();
  const noSamples = evalText('无样本');
  const enterWorkspace = useNavigationStore((s) => s.enterWorkspace);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const showToast = useRuntimeStore((s) => s.showToast);

  const initialQuery = useMemo(() => parseAdminEvalsQuery(), []);
  const [activeTab, setActiveTab] = useState<AdminEvalsTab>(initialQuery.tab);

  // Eval Settings (for Header Key Status Pill & Launch defaults)
  const [evalSettings, setEvalSettings] = useState<EvalSettingsResponse | null>(null);
  const [evalSettingsError, setEvalSettingsError] = useState(false);

  // Tab 1: Spec Versions state
  const [versions, setVersions] = useState<SpecVersionItem[]>([]);
  const [liveVersionId, setLiveVersionId] = useState<string | null>(null);
  const [liveVersionRecorded, setLiveVersionRecorded] = useState<boolean>(true);
  const [liveSpecHash, setLiveSpecHash] = useState<string | null>(null);
  const [versionsLoading, setVersionsLoading] = useState(true);
  const [versionsError, setVersionsError] = useState('');
  const [selectedVersionId, setSelectedVersionId] = useState<string>(initialQuery.versionId ?? '');
  const [diffFromVersionId, setDiffFromVersionId] = useState<string>('');
  const [scanningSnapshot, setScanningSnapshot] = useState(false);
  const [editingChangelog, setEditingChangelog] = useState(false);
  const [changelogDraft, setChangelogDraft] = useState('');
  const [changelogPreviewMode, setChangelogPreviewMode] = useState<'edit' | 'preview'>('edit');
  const [savingChangelog, setSavingChangelog] = useState(false);
  const [settingBaseline, setSettingBaseline] = useState(false);

  // Tab 2: Eval Runs & Comparison state
  const [runs, setRuns] = useState<EvalRunItem[]>([]);
  const [runsLoading, setRunsLoading] = useState(true);
  const [runsError, setRunsError] = useState('');
  const [activeRun, setActiveRun] = useState<EvalRunItem | null>(null);
  const [baselineRunId, setBaselineRunId] = useState<string>('');
  const [candidateRunId, setCandidateRunId] = useState<string>(initialQuery.runId ?? '');
  const [compareRefreshTick, setCompareRefreshTick] = useState(0);
  const [receivedComparison, setComparison] = useState<EvalRunComparisonResponse | null>(null);
  const comparison = receivedComparison?.candidate_run_id === candidateRunId &&
    (receivedComparison.baseline_run_id ?? '') === (baselineRunId === candidateRunId ? '' : baselineRunId)
      ? receivedComparison : null;
  const [compareLoading, setCompareLoading] = useState(false);
  const [compareError, setCompareError] = useState('');
  const [cancellingRun, setCancellingRun] = useState(false);
  const [retryingJudge, setRetryingJudge] = useState(false);
  const [caseCompareFilter, setCaseCompareFilter] = useState<CaseCompareFilter>('all');
  const [compareSuiteFilter, setCompareSuiteFilter] = useState<string>('');
  const [compareSearch, setCompareSearch] = useState('');
  const [reviewsByCase, setReviewsByCase] = useState<Record<string, EvalHumanReviewItem>>({});
  const [drawerCaseKey, setDrawerCaseKey] = useState<string | null>(null);

  // Tab 3: Datasets state
  const [cases, setCases] = useState<EvalCaseItem[]>([]);
  const [casesLoading, setCasesLoading] = useState(true);
  const [casesError, setCasesError] = useState('');
  const [datasetSuiteFilter, setDatasetSuiteFilter] = useState<string>('');
  const [datasetSourceFilter, setDatasetSourceFilter] = useState<string>('');
  const [datasetSearch, setDatasetSearch] = useState('');
  const [pendingDeepLinkCaseId, setPendingDeepLinkCaseId] = useState<string | null>(
    initialQuery.caseId,
  );
  const [highlightedCaseId, setHighlightedCaseId] = useState<string | null>(null);
  const [syncingGit, setSyncingGit] = useState(false);
  const [exportingYaml, setExportingYaml] = useState(false);
  const [togglingCaseIds, setTogglingCaseIds] = useState<Set<string>>(new Set());
  const [caseModal, setCaseModal] = useState<{
    open: boolean;
    mode: 'create' | 'edit' | 'view';
    item: EvalCaseItem | null;
  }>({ open: false, mode: 'create', item: null });
  const [confirmDeleteCase, setConfirmDeleteCase] = useState<EvalCaseItem | null>(null);

  // Launch Modal
  const [launchModalOpen, setLaunchModalOpen] = useState(false);

  const evalSettingsReqSeqRef = useRef(0);
  const versionsReqSeqRef = useRef(0);
  const runsReqSeqRef = useRef(0);
  const casesReqSeqRef = useRef(0);
  const pollErrorStopRef = useRef(false);
  const baselineUserChosenRef = useRef(false);
  const baselineInitializedRef = useRef(false);
  const prevSelectedVersionIdRef = useRef<string | null>(null);
  const lastComparePairRef = useRef<string>('');
  const selectedRunIdsRef = useRef({ baselineRunId, candidateRunId });
  selectedRunIdsRef.current = { baselineRunId, candidateRunId };
  const activeTabRef = useRef(activeTab);
  activeTabRef.current = activeTab;

  // Sync URL hash <-> activeTab
  const handleTabChange = useCallback(
    (nextTab: AdminEvalsTab) => {
      setActiveTab(nextTab);
      if (nextTab === 'runs' && candidateRunId) {
        syncAdminEvalsQuery('runs', { run: candidateRunId });
      } else if (nextTab === 'versions' && selectedVersionId) {
        syncAdminEvalsQuery('versions', { version: selectedVersionId });
      } else {
        syncAdminEvalsQuery(nextTab);
      }
    },
    [candidateRunId, selectedVersionId],
  );

  useEffect(() => {
    const syncFromHash = () => {
      const hash = window.location.hash;
      if (!hash.startsWith('#/admin/evals') && !hash.startsWith('#admin/evals')) return;
      const parsed = parseAdminEvalsQuery();
      setActiveTab(parsed.tab);
      if (parsed.versionId) setSelectedVersionId(parsed.versionId);
      if (parsed.runId) setCandidateRunId(parsed.runId);
      if (parsed.caseId) setPendingDeepLinkCaseId(parsed.caseId);
    };
    window.addEventListener('hashchange', syncFromHash);
    window.addEventListener('lumen:admin-evals-nav', syncFromHash);
    return () => {
      window.removeEventListener('hashchange', syncFromHash);
      window.removeEventListener('lumen:admin-evals-nav', syncFromHash);
    };
  }, []);

  // Load Eval Settings & subscribe to `lumen:eval-settings-updated`
  const loadEvalSettings = useCallback((signal?: AbortSignal) => {
    const seq = ++evalSettingsReqSeqRef.current;
    setEvalSettingsError(false);
    fetchEvalSettingsApi({ signal })
      .then((res) => {
        if (!signal?.aborted && seq === evalSettingsReqSeqRef.current) {
          setEvalSettings(res);
          setEvalSettingsError(false);
        }
      })
      .catch(() => {
        if (!signal?.aborted && seq === evalSettingsReqSeqRef.current) {
          setEvalSettingsError(true);
        }
      });
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    loadEvalSettings(controller.signal);
    const onSettingsUpdated = () => loadEvalSettings();
    window.addEventListener('lumen:eval-settings-updated', onSettingsUpdated);
    return () => {
      controller.abort();
      window.removeEventListener('lumen:eval-settings-updated', onSettingsUpdated);
    };
  }, [loadEvalSettings]);

  // Load Spec Versions
  const loadSpecVersions = useCallback(async (signal?: AbortSignal) => {
    const seq = ++versionsReqSeqRef.current;
    setVersionsLoading(true);
    setVersionsError('');
    try {
      const res = await fetchSpecVersionsApi({ signal });
      if (signal?.aborted || seq !== versionsReqSeqRef.current) return;
      const items = res.items ?? [];
      setVersions(items);
      const recorded =
        typeof res.live_version_recorded === 'boolean'
          ? res.live_version_recorded
          : items.some((v) => Boolean(v.is_live));
      setLiveVersionRecorded(recorded);
      setLiveSpecHash(res.live_spec_hash ?? null);
      const liveId = recorded
        ? (res.live_version_id ?? items.find((v) => v.is_live)?.id ?? null)
        : null;
      setLiveVersionId(liveId);
      setSelectedVersionId((prev) => {
        if (prev && items.some((v) => v.id === prev)) return prev;
        return liveId ?? items[0]?.id ?? '';
      });
    } catch (err) {
      if (!signal?.aborted && seq === versionsReqSeqRef.current) {
        setVersionsError(err instanceof Error ? err.message : '加载版本列表失败');
      }
    } finally {
      if (!signal?.aborted && seq === versionsReqSeqRef.current) {
        setVersionsLoading(false);
      }
    }
  }, []);

  // Load Eval Runs
  const loadEvalRuns = useCallback(async (signal?: AbortSignal) => {
    const seq = ++runsReqSeqRef.current;
    setRunsLoading(true);
    setRunsError('');
    try {
      const res = await fetchEvalRunsApi({ limit: 50 }, { signal });
      if (signal?.aborted || seq !== runsReqSeqRef.current) return;
      const items = res.items ?? [];
      setRuns(items);
      const running =
        res.active_run ?? items.find((r) => !isTerminalRunStatus(r.status)) ?? null;
      setActiveRun(running);

      const completedList = items.filter((r) => isTerminalRunStatus(r.status));
      setCandidateRunId((prev) => {
        if (prev && items.some((r) => r.id === prev)) return prev;
        return completedList[0]?.id ?? items[0]?.id ?? '';
      });
    } catch (err) {
      if (!signal?.aborted && seq === runsReqSeqRef.current) {
        if ([401, 403].includes(getHttpErrorStatus(err) ?? 0)) {
          setRuns([]);
          setActiveRun(null);
          setCandidateRunId('');
          setComparison(null);
          setDrawerCaseKey(null);
        }
        setRunsError(err instanceof Error ? err.message : '加载评测运行列表失败');
      }
    } finally {
      if (!signal?.aborted && seq === runsReqSeqRef.current) {
        setRunsLoading(false);
      }
    }
  }, []);

  // Load Eval Cases
  const loadEvalCases = useCallback(async (signal?: AbortSignal) => {
    const seq = ++casesReqSeqRef.current;
    setCasesLoading(true);
    setCasesError('');
    try {
      const res = await fetchEvalCasesApi({}, { signal });
      if (signal?.aborted || seq !== casesReqSeqRef.current) return;
      setCases(res.items ?? []);
    } catch (err) {
      if (!signal?.aborted && seq === casesReqSeqRef.current) {
        setCasesError(err instanceof Error ? err.message : '加载评测用例失败');
      }
    } finally {
      if (!signal?.aborted && seq === casesReqSeqRef.current) {
        setCasesLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadSpecVersions(controller.signal);
    void loadEvalRuns(controller.signal);
    void loadEvalCases(controller.signal);
    return () => controller.abort();
  }, [loadSpecVersions, loadEvalRuns, loadEvalCases]);

  // Auto-select default baselineRunId when candidateRunId or runs change
  useEffect(() => {
    if (!candidateRunId || runs.length === 0) return;
    const cand = runs.find((r) => r.id === candidateRunId);
    setBaselineRunId((prev) => {
      // Never override an explicit single-run view ("") chosen by the user
      if (baselineUserChosenRef.current && prev === '') return '';
      if (prev && prev !== candidateRunId && runs.some((r) => r.id === prev)) return prev;
      if (baselineUserChosenRef.current) {
        if (
          cand?.baseline_run_id &&
          cand.baseline_run_id !== candidateRunId &&
          runs.some((r) => r.id === cand.baseline_run_id)
        ) {
          return cand.baseline_run_id;
        }
        return '';
      }
      if (baselineInitializedRef.current && prev === '') return '';
      baselineInitializedRef.current = true;
      if (
        cand?.baseline_run_id &&
        cand.baseline_run_id !== candidateRunId &&
        runs.some((r) => r.id === cand.baseline_run_id)
      ) {
        return cand.baseline_run_id;
      }
      const alt = runs.find(
        (r) => r.id !== candidateRunId && (r.status === 'completed' || r.status === 'budget_stopped'),
      );
      return alt?.id ?? '';
    });
  }, [candidateRunId, runs]);

  // Active Run Polling (2.5s interval, paused when hidden, stops on 403 or terminal status)
  useEffect(() => {
    if (!activeRun || isTerminalRunStatus(activeRun.status)) return;
    pollErrorStopRef.current = false;
    const targetId = activeRun.id;
    const controller = new AbortController();
    let disposed = false;
    let inFlight = false;
    let lastCompletedTrials = activeRun.completed_trials;

    const tick = async () => {
      if (disposed || controller.signal.aborted || inFlight || pollErrorStopRef.current) return;
      if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
      inFlight = true;
      try {
        const fresh = await fetchEvalRunApi(targetId, { signal: controller.signal });
        if (disposed || controller.signal.aborted) return;
        const trialsAdvanced = (fresh.completed_trials ?? 0) > (lastCompletedTrials ?? 0);
        lastCompletedTrials = fresh.completed_trials;
        setRuns((prev) => prev.map((r) => (r.id === fresh.id ? fresh : r)));
        if (isTerminalRunStatus(fresh.status)) {
          setActiveRun(null);
          setCandidateRunId(fresh.id);
          if (activeTabRef.current === 'runs') {
            syncAdminEvalsQuery('runs', { run: fresh.id });
          }
          setCompareRefreshTick((n) => n + 1);
          void loadEvalRuns();
          void loadEvalCases();
          void loadSpecVersions();
          showToast(
            `评测任务「${fresh.name}」已结束：${getRunStatusMeta(fresh.status).label}`,
            fresh.status === 'completed' ? 'success' : 'warning',
          );
        } else {
          setActiveRun(fresh);
          if (
            trialsAdvanced &&
            (selectedRunIdsRef.current.candidateRunId === fresh.id ||
              selectedRunIdsRef.current.baselineRunId === fresh.id)
          ) {
            setCompareRefreshTick((n) => n + 1);
          }
        }
      } catch (err) {
        if (disposed || controller.signal.aborted) return;
        const status = (err as AdminEvalHttpError)?.status;
        if (status === 401 || status === 403 || status === 404) {
          pollErrorStopRef.current = true;
        }
      } finally {
        inFlight = false;
      }
    };

    const timer = window.setInterval(() => {
      void tick();
    }, 2500);
    const onVisChange = () => {
      if (document.visibilityState === 'visible') void tick();
    };
    document.addEventListener('visibilitychange', onVisChange);

    return () => {
      disposed = true;
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisChange);
    };
  }, [activeRun?.id, activeRun?.status, loadEvalRuns, loadEvalCases, loadSpecVersions, showToast]);

  // Fetch Comparison (works for both 2-run diff AND single-run breakdown!)
  useEffect(() => {
    if (!candidateRunId) {
      lastComparePairRef.current = '';
      setComparison(null);
      setCompareError('');
      setCompareLoading(false);
      return;
    }
    const effectiveBaseId =
      baselineRunId && baselineRunId !== candidateRunId ? baselineRunId : null;
    const pairKey = `${effectiveBaseId ?? ''}::${candidateRunId}`;
    const pairChanged = lastComparePairRef.current !== pairKey;
    lastComparePairRef.current = pairKey;

    const controller = new AbortController();
    if (pairChanged) {
      setComparison(null);
      setDrawerCaseKey(null);
      setReviewsByCase({});
      setCompareLoading(true);
    }
    setCompareError('');
    compareEvalRunsApi(effectiveBaseId, candidateRunId, { signal: controller.signal })
      .then((res) => {
        if (controller.signal.aborted) return;
        if (res.candidate_run_id !== candidateRunId || (res.baseline_run_id || null) !== effectiveBaseId ||
            !Array.isArray(res.cases) || res.cases.some(row => typeof row?.case_key !== 'string' || !row.case_key || !row.candidate) ||
            [res.added_cases, res.removed_cases, res.comparison_warnings].some(list =>
              list != null && (!Array.isArray(list) || list.some(item => typeof item !== 'string')))) {
          throw new Error(evalText('评测数据不完整，请刷新'));
        }
        setComparison(res);
        const map: Record<string, EvalHumanReviewItem> = {};
        if (Array.isArray(res.reviews)) {
          for (const rv of res.reviews) {
            map[rv.case_key] = rv;
          }
        }
        for (const row of res.cases ?? []) {
          if (row.review_verdict && !map[row.case_key]) {
            map[row.case_key] = {
              id: `inline_${row.case_key}`,
              case_key: row.case_key,
              baseline_run_id: res.baseline_run_id,
              candidate_run_id: res.candidate_run_id,
              left_trial_id: null,
              right_trial_id: null,
              verdict: row.review_verdict,
              human_score: row.review_human_score ?? null,
              notes: row.review_notes ?? '',
              reviewer_user_id: null,
              created_at: '',
            };
          }
        }
        setReviewsByCase(map);
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          lastComparePairRef.current = '';
          setComparison(null);
          setDrawerCaseKey(null);
          setReviewsByCase({});
          setCompareError(err instanceof Error ? err.message : '加载评测对比失败');
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setCompareLoading(false);
      });
    return () => controller.abort();
  }, [baselineRunId, candidateRunId, compareRefreshTick]);

  // Reset diff_membership filter if membership diff count becomes 0 on run switch
  const membershipDiffCount =
    (comparison?.added_cases?.length ?? 0) + (comparison?.removed_cases?.length ?? 0);

  useEffect(() => {
    if (caseCompareFilter === 'diff_membership' && membershipDiffCount === 0) {
      setCaseCompareFilter('all');
    }
  }, [caseCompareFilter, membershipDiffCount, baselineRunId, candidateRunId]);

  // Handle deep-link ?tab=datasets&case=<id_or_key>
  useEffect(() => {
    if (activeTab !== 'datasets' || !pendingDeepLinkCaseId || casesLoading || casesError) return;
    const target = cases.find(
      (c) => c.id === pendingDeepLinkCaseId || c.case_key === pendingDeepLinkCaseId,
    );
    if (target) {
      setDatasetSuiteFilter('');
      setDatasetSourceFilter('');
      setDatasetSearch(target.case_key);
      setHighlightedCaseId(target.id);
      setCaseModal({
        open: true,
        mode: target.source === 'git_yaml' ? 'view' : 'edit',
        item: target,
      });
      window.requestAnimationFrame(() => {
        const rowEl = document.getElementById(`eval-case-row-${target.id}`);
        rowEl?.scrollIntoView({ behavior: scrollBehavior(), block: 'center' });
      });
    } else {
      setDatasetSuiteFilter('');
      setDatasetSourceFilter('');
      setDatasetSearch(pendingDeepLinkCaseId);
    }
    setPendingDeepLinkCaseId(null);
    syncAdminEvalsQuery('datasets');
  }, [activeTab, pendingDeepLinkCaseId, cases, casesLoading, casesError]);

  // Selected Spec Version & Default Diff From Version
  const selectedVersion = useMemo(
    () => versions.find((v) => v.id === selectedVersionId) ?? versions[0] ?? null,
    [versions, selectedVersionId],
  );
  const liveVersion = useMemo(
    () => (liveVersionRecorded ? (versions.find((v) => v.is_live) ?? null) : null),
    [versions, liveVersionRecorded],
  );

  // Only reset changelog editor when selectedVersion.id actually changes
  useEffect(() => {
    const curId = selectedVersion?.id ?? null;
    if (curId === prevSelectedVersionIdRef.current) return;
    prevSelectedVersionIdRef.current = curId;
    if (!selectedVersion) return;
    setEditingChangelog(false);
    setChangelogDraft(selectedVersion.changelog_md || '');
    setChangelogPreviewMode('edit');
    const others = versions.filter((v) => v.id !== selectedVersion.id);
    if (
      selectedVersion.parent_version_id &&
      others.some((v) => v.id === selectedVersion.parent_version_id)
    ) {
      setDiffFromVersionId(selectedVersion.parent_version_id);
    } else {
      setDiffFromVersionId(others[0]?.id ?? '');
    }
  }, [selectedVersion, versions]);

  // Keep user's chosen Diff target across versions refreshes unless empty/self/missing
  useEffect(() => {
    if (!selectedVersion) return;
    const others = versions.filter((v) => v.id !== selectedVersion.id);
    setDiffFromVersionId((prev) => {
      if (prev && prev !== selectedVersion.id && others.some((v) => v.id === prev)) {
        return prev;
      }
      if (
        selectedVersion.parent_version_id &&
        others.some((v) => v.id === selectedVersion.parent_version_id)
      ) {
        return selectedVersion.parent_version_id;
      }
      return others[0]?.id ?? '';
    });
  }, [selectedVersion?.id, selectedVersion?.parent_version_id, versions]);

  // Header Eval Key Status Pill summary
  const evalKeyStatusMeta = useMemo<{
    label: string;
    dotColor: string;
    toneCls: string;
  }>(() => {
    if (!evalSettings) {
      if (evalSettingsError) {
        return {
          label: '评测密钥：加载失败',
          dotColor: 'var(--lm-warn)',
          toneCls: 'border-warn/40 bg-warn/10 text-warn hover:bg-warn/15',
        };
      }
      return {
        label: '评测密钥：加载中',
        dotColor: 'var(--lm-fg-faint)',
        toneCls: 'border-line bg-panel text-fg-muted',
      };
    }
    if ((evalSettings.decryption_error_keys?.length ?? 0) > 0) {
      return {
        label: '评测密钥：需重配',
        dotColor: 'var(--lm-warn)',
        toneCls: 'border-warn/40 bg-warn/10 text-warn',
      };
    }
    if (!evalSettings.agent_ready) {
      return {
        label: '评测密钥：未配置',
        dotColor: 'var(--lm-warn)',
        toneCls: 'border-warn/40 bg-warn/10 text-warn',
      };
    }
    const isAdminDb =
      evalSettings.overall_source === 'admin_db' ||
      Object.values(evalSettings.fields ?? {}).some(
        (f) => f?.source === 'admin_db' && f.configured,
      );
    return {
      label: isAdminDb ? '评测密钥：管理后台' : '评测密钥：.env',
      dotColor: isAdminDb ? 'var(--lm-ok)' : 'var(--lm-info)',
      toneCls: 'border-line bg-panel text-fg hover:border-line-strong',
    };
  }, [evalSettings, evalSettingsError]);

  const suiteCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const c of cases) {
      if (!c.is_archived && c.is_active) {
        counts[c.suite] = (counts[c.suite] ?? 0) + 1;
      }
    }
    return counts;
  }, [cases]);

  const casesByKey = useMemo(() => {
    const map: Record<string, EvalCaseItem> = {};
    for (const c of cases) map[c.case_key] = c;
    return map;
  }, [cases]);

  // Actions: Tab 1
  const handleScanSnapshot = async () => {
    if (scanningSnapshot) return;
    setScanningSnapshot(true);
    try {
      const snap = await createSpecSnapshotApi();
      showToast(`已同步当前 Spec 版本：${snap.version_tag}`, 'success');
      await loadSpecVersions();
      setSelectedVersionId(snap.id);
    } catch (err) {
      showToast(err instanceof Error ? err.message : '扫描快照失败', 'warning');
    } finally {
      setScanningSnapshot(false);
    }
  };

  const handleSaveChangelog = async () => {
    if (!selectedVersion || savingChangelog) return;
    setSavingChangelog(true);
    try {
      const updated = await updateSpecVersionApi(selectedVersion.id, {
        changelog_md: changelogDraft,
      });
      setVersions((prev) => prev.map((v) => (v.id === updated.id ? { ...v, ...updated } : v)));
      setEditingChangelog(false);
      showToast('版本变更说明已保存', 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '保存说明失败', 'warning');
    } finally {
      setSavingChangelog(false);
    }
  };

  const handleSetBaselineSpec = async () => {
    if (!selectedVersion || selectedVersion.is_baseline || settingBaseline) return;
    setSettingBaseline(true);
    try {
      const updated = await updateSpecVersionApi(selectedVersion.id, { is_baseline: true });
      setVersions((prev) =>
        prev.map((v) => ({
          ...v,
          is_baseline: v.id === updated.id,
        })),
      );
      showToast(`已将 ${updated.version_tag} 设为基准版`, 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '设置基准版失败', 'warning');
    } finally {
      setSettingBaseline(false);
    }
  };

  // Actions: Tab 2
  const handleCancelActiveRun = async () => {
    if (!activeRun || cancellingRun) return;
    setCancellingRun(true);
    try {
      const updated = await cancelEvalRunApi(activeRun.id);
      const finished = isTerminalRunStatus(updated.status);
      setActiveRun(finished ? null : updated);
      setRuns((prev) => prev.map((r) => (r.id === updated.id ? updated : r)));
      if (finished) {
        setCompareRefreshTick((n) => n + 1);
        void loadEvalCases();
        void loadSpecVersions();
      }
      showToast('已发送取消指令，正在安全中止评测任务…', 'info');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '取消评测失败', 'warning');
    } finally {
      setCancellingRun(false);
    }
  };

  const handleRetryJudge = async (runId: string) => {
    if (retryingJudge) return;
    setRetryingJudge(true);
    try {
      const updated = await retryEvalRunJudgeApi(runId);
      setRuns((prev) => prev.map((r) => (r.id === updated.id ? updated : r)));
      if (isTerminalRunStatus(updated.status)) {
        setActiveRun(null);
        setCompareRefreshTick((n) => n + 1);
        void loadEvalRuns();
        void loadEvalCases();
        void loadSpecVersions();
      } else {
        setActiveRun(updated);
      }
      showToast('已触发失败裁判重试，正在后台重新评分…', 'success');
    } catch (err) {
      if (getHttpErrorStatus(err) === 409) {
        void loadEvalRuns();
      }
      showToast(err instanceof Error ? err.message : '重试失败裁判出错', 'warning');
    } finally {
      setRetryingJudge(false);
    }
  };

  // Actions: Tab 3
  const handleSyncGit = async () => {
    if (syncingGit) return;
    setSyncingGit(true);
    try {
      const res = await syncGitEvalCasesApi();
      showToast(
        `Git YAML 同步完成：新增 ${res.created}，更新 ${res.updated}，未变 ${res.unchanged}，归档 ${res.archived}`,
        'success',
      );
      await loadEvalCases();
    } catch (err) {
      showToast(err instanceof Error ? err.message : '同步 Git YAML 失败', 'warning');
    } finally {
      setSyncingGit(false);
    }
  };

  const handleExportYaml = async (params?: { suite?: string; case_ids?: string[] }) => {
    if (exportingYaml) return;
    setExportingYaml(true);
    try {
      const { filename } = await exportEvalCasesYamlApi(params);
      showToast(`已导出 ${filename}`, 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '导出 YAML 失败', 'warning');
    } finally {
      setExportingYaml(false);
    }
  };

  const handleToggleCaseActive = async (item: EvalCaseItem, nextActive: boolean) => {
    setTogglingCaseIds((prev) => new Set(prev).add(item.id));
    try {
      const updated = await updateEvalCaseApi(item.id, { is_active: nextActive });
      setCases((prev) =>
        prev.map((c) => (c.id === updated.id ? mergeEvalCaseUpdate(c, updated) : c)),
      );
    } catch (err) {
      showToast(err instanceof Error ? err.message : '切换启用状态失败', 'warning');
    } finally {
      setTogglingCaseIds((prev) => {
        const next = new Set(prev);
        next.delete(item.id);
        return next;
      });
    }
  };

  const handleCloneCase = async (item: EvalCaseItem) => {
    try {
      const cloned = await cloneEvalCaseApi(item.id);
      setCases((prev) => [cloned, ...prev]);
      showToast(`已复制为自定义用例「${cloned.case_key}」`, 'success');
      setCaseModal({ open: true, mode: 'edit', item: cloned });
    } catch (err) {
      showToast(err instanceof Error ? err.message : '复制用例失败', 'warning');
    }
  };

  const handleConfirmDeleteCase = async () => {
    const target = confirmDeleteCase;
    setConfirmDeleteCase(null);
    if (!target) return;
    try {
      await deleteEvalCaseApi(target.id);
      setCases((prev) => prev.filter((c) => c.id !== target.id));
      showToast(`已删除用例「${target.case_key}」`, 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '删除用例失败', 'warning');
    }
  };

  // Derived Runs / Scorecard / Cases for Tab 2
  const baselineRun = useMemo(
    () => runs.find((r) => r.id === baselineRunId) ?? comparison?.baseline_run ?? null,
    [runs, baselineRunId, comparison],
  );
  const candidateRun = useMemo(
    () => runs.find((r) => r.id === candidateRunId) ?? comparison?.candidate_run ?? null,
    [runs, candidateRunId, comparison],
  );

  const { summary, samples, baseSamples, paired, executed, baseExecuted, disjoint } =
    comparisonSamples(comparison, candidateRun, baselineRun);
  const scorecard = summary?.scorecard;
  const activeScorecard: EvalScorecard | null =
    comparison && !compareLoading && !compareError && !disjoint && samples.state === 'sampled' && scorecard?.accuracy_and_stability
      ? scorecard : null;
  const activeDeltas = paired && activeScorecard && baseSamples.state === 'sampled' && comparison?.overlap_count
    ? comparison.deltas : null;

  // Build unified comparison rows (either from `comparison.cases` or single-run `candidateRun.summary_metrics.per_case`)
  const displayedCompareRows = useMemo<EvalCaseComparisonItem[]>(() => {
    const rawRows: EvalCaseComparisonItem[] = comparison
      ? comparison.cases
      : Object.values(candidateRun?.summary_metrics?.per_case ?? {}).map(
          (pc: EvalCaseSummaryMetrics) => ({
            case_key: pc.case_key,
            suite: pc.suite,
            severity: pc.severity,
            status:
              pc.error_count > 0 && !pc.all_pass
                ? 'error'
                : pc.is_flaky
                  ? 'flaky'
                  : pc.all_pass
                    ? 'still_passing'
                    : 'still_failing',
            baseline: null,
            candidate: pc,
            pass_rate_delta: null,
            judge_score_delta: null,
            latency_ms_delta: null,
            cost_cny_delta: null,
          }),
        );

    const q = compareSearch.trim().toLowerCase();
    return rawRows.filter((row) => {
      if (compareSuiteFilter && row.suite !== compareSuiteFilter) return false;
      if (caseCompareFilter === 'regressed' && row.status !== 'regressed') return false;
      if (caseCompareFilter === 'fixed' && row.status !== 'fixed') return false;
      if (caseCompareFilter === 'flaky' && row.status !== 'flaky') return false;
      if (caseCompareFilter === 'still_failing' && row.status !== 'still_failing' && row.status !== 'error') {
        return false;
      }
      if (caseCompareFilter === 'still_passing' && row.status !== 'still_passing') return false;
      if (q) {
        const title = (row.title || casesByKey[row.case_key]?.title || '').toLowerCase();
        if (!row.case_key.toLowerCase().includes(q) && !title.includes(q)) return false;
      }
      return true;
    });
  }, [
    comparison,
    candidateRun,
    compareSuiteFilter,
    caseCompareFilter,
    compareSearch,
    casesByKey,
  ]);

  const rawCaseCount = comparison?.cases.length ?? Object.keys(candidateRun?.summary_metrics?.per_case ?? {}).length;
  const canResetComparison = rawCaseCount > 0 && Boolean(compareSearch.trim() || compareSuiteFilter || caseCompareFilter !== 'all');
  const filteredDatasetCases = useMemo(() => {
    const q = datasetSearch.trim().toLowerCase();
    return cases.filter((c) => {
      if (c.is_archived) return false;
      if (datasetSuiteFilter && c.suite !== datasetSuiteFilter) return false;
      if (datasetSourceFilter && c.source !== datasetSourceFilter) return false;
      if (q) {
        const hay = `${c.case_key} ${c.title} ${c.description} ${(c.tags ?? []).join(' ')}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [cases, datasetSuiteFilter, datasetSourceFilter, datasetSearch]);

  const emptyDataset = datasetEmptyState(cases.filter(item => !item.is_archived).length,
    datasetSuiteFilter, datasetSourceFilter, datasetSearch);

  const drawerComparisonItem = useMemo(
    () =>
      drawerCaseKey
        ? displayedCompareRows.find((r) => r.case_key === drawerCaseKey) ??
          comparison?.cases.find((r) => r.case_key === drawerCaseKey) ??
          null
        : null,
    [drawerCaseKey, displayedCompareRows, comparison],
  );

  const tabOptions: readonly SegmentedOption<AdminEvalsTab>[] = [
    { value: 'versions', label: evalText('版本与变更'), icon: <GitBranch className="h-3.5 w-3.5" /> },
    { value: 'runs', label: evalText('评测与对比'), icon: <Activity className="h-3.5 w-3.5" /> },
    { value: 'datasets', label: evalText('评测集管理'), icon: <Database className="h-3.5 w-3.5" /> },
  ];

  const candidateJudgeErrorCount = candidateRun?.judge_error_count ?? 0;
  const matchedComparisonSummary =
    comparison && candidateRun && comparison.candidate_run_id === candidateRun.id
      ? comparison.candidate_summary
      : null;
  const candidateSkippedBudgetTrials =
    candidateRun?.summary_metrics?.skipped_budget_trials ??
    candidateRun?.summary_metrics?.scorecard?.accuracy_and_stability?.skipped_budget_trials ??
    matchedComparisonSummary?.skipped_budget_trials ??
    matchedComparisonSummary?.scorecard?.accuracy_and_stability?.skipped_budget_trials ??
    0;
  const showCandidateTerminalBanner = Boolean(
    candidateRun &&
      (candidateRun.status === 'budget_stopped' ||
        candidateRun.status === 'failed' ||
        candidateRun.status === 'cancelled' ||
        (isTerminalRunStatus(candidateRun.status) && candidateSkippedBudgetTrials > 0)),
  );
  const hasUnpricedCost = Boolean(
    scorecard?.cost_and_performance?.has_unpriced_cost || candidateRun?.has_unpriced_cost,
  );

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-canvas text-fg">
      <TopNavBar activeTab="admin_evals" />

      <main className="relative min-h-0 flex-1 overflow-y-auto bg-canvas">
        {/* Whisper-soft top prismatic wash matching AuditPage */}
        <div
          aria-hidden="true"
          style={{
            background:
              'radial-gradient(640px 230px at 24% 0%, rgba(110, 175, 254, 0.11), transparent 75%), radial-gradient(560px 210px at 76% 0%, rgba(148, 150, 253, 0.1), transparent 75%)',
          }}
          className="pointer-events-none absolute inset-x-0 top-0 h-60"
        />

        <div className="relative z-10 mx-auto max-w-[1440px] space-y-5 px-4 pt-6 pb-16 sm:px-6 md:px-8">
          {/* Header Bar */}
          <div className="flex flex-wrap items-center justify-between gap-3.5">
            <div className="flex flex-wrap items-center gap-3">
              <Button
                variant="ghost"
                size="sm"
                icon={<ArrowLeft className="h-3.5 w-3.5" />}
                onClick={() => enterWorkspace()}
                className="text-fg-muted hover:text-fg"
              >
                返回工作空间
              </Button>

              <div className="flex items-center gap-2.5">
                <span className="inline-flex h-8 w-8 items-center justify-center rounded-[10px] border border-line bg-panel text-accent shadow-lm-sm">
                  <FlaskConical className="h-4 w-4" />
                </span>
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <h1 className="text-[18px] leading-tight font-semibold tracking-[-0.015em] text-fg">
                      Agent 评测与版本
                    </h1>
                    {liveVersion ? (
                      <Badge tone="ok" className="font-mono">
                        LIVE {liveVersion.version_tag}
                      </Badge>
                    ) : !versionsLoading && !liveVersionRecorded ? (
                      <button
                        type="button"
                        onClick={() => {
                          handleTabChange('versions');
                          void handleScanSnapshot();
                        }}
                        title={
                          liveSpecHash ? `当前运行代码指纹 ${liveSpecHash.slice(0, 12)}` : undefined
                        }
                        className="inline-flex items-center gap-1.5 rounded-full border border-warn/40 bg-warn/12 px-2.5 py-0.5 text-[11px] font-medium text-warn transition-colors hover:bg-warn/20 cursor-pointer"
                      >
                        <AlertTriangle className="h-3 w-3 shrink-0" />
                        <span>
                          扫描当前版本快照
                          {liveSpecHash ? ` (#${liveSpecHash.slice(0, 7)})` : ''}
                        </span>
                      </button>
                    ) : null}
                  </div>
                </div>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={() => {
                  if (!evalSettings && evalSettingsError) {
                    loadEvalSettings();
                  }
                  openSettingsModal(true, 'eval');
                }}
                title={
                  !evalSettings && evalSettingsError
                    ? '评测配置加载失败，点击重试并打开「设置 → 评测配置」'
                    : '点击打开「设置 → 评测配置」'
                }
                className={`inline-flex h-8 items-center gap-2 rounded-full border px-3 text-[12px] font-medium shadow-lm-sm transition-colors cursor-pointer ${evalKeyStatusMeta.toneCls}`}
              >
                <span
                  className="h-2 w-2 rounded-full"
                  style={{ backgroundColor: evalKeyStatusMeta.dotColor }}
                />
                <span>{evalKeyStatusMeta.label}</span>
              </button>

              <Button
                variant="primary"
                size="md"
                icon={<Play className="h-3.5 w-3.5" />}
                onClick={() => setLaunchModalOpen(true)}
              >
                发起评测
              </Button>
            </div>
          </div>

          {/* 3-Tab SegmentedControl */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <SegmentedControl<AdminEvalsTab>
              ariaLabel="评测视图"
              value={activeTab}
              onChange={handleTabChange}
              options={tabOptions}
            />

            {activeRun && activeTab !== 'runs' && (
              <button
                type="button"
                onClick={() => handleTabChange('runs')}
                className="inline-flex items-center gap-2 rounded-full border border-accent/40 bg-accent-soft px-3 py-1 text-[12px] font-medium text-accent cursor-pointer"
              >
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                <span>
                  评测进行中：{activeRun.completed_trials ?? '—'}/{activeRun.total_trials ?? '—'} Trials
                </span>
                <ArrowUpRight className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          {/* ================================================================
              TAB 1: 版本与变更 (Spec Ledger)
              ================================================================ */}
          {activeTab === 'versions' && (
            <div className="grid grid-cols-1 gap-5 lg:grid-cols-[320px_minmax(0,1fr)]">
              {/* Left: Version Timeline */}
              <aside className="flex flex-col rounded-[16px] border border-line bg-panel shadow-lm-sm">
                <div className="flex items-center justify-between gap-2 border-b border-line px-4 py-3.5">
                  <div className="flex items-center gap-2">
                    <h2 className="text-[13.5px] font-semibold text-fg">Spec 版本时间轴</h2>
                    <Badge tone="neutral">{versions.length}</Badge>
                  </div>
                  <Button
                    variant="secondary"
                    size="sm"
                    loading={scanningSnapshot}
                    icon={<RefreshCw className="h-3 w-3" />}
                    onClick={() => void handleScanSnapshot()}
                  >
                    手动扫描快照
                  </Button>
                </div>

                <div className="max-h-[760px] divide-y divide-line/70 overflow-y-auto p-2">
                  {versionsLoading && versions.length === 0 ? (
                    <div className="space-y-2 p-2">
                      {Array.from({ length: 4 }).map((_, i) => (
                        <Skeleton key={i} className="h-16 w-full rounded-[10px]" />
                      ))}
                    </div>
                  ) : versionsError && versions.length === 0 ? (
                    <div className="p-4 text-[12px] text-danger">{versionsError}</div>
                  ) : versions.length === 0 ? (
                    <EmptyState
                      icon={<GitBranch className="h-4 w-4" />}
                      title="暂无 Spec 版本快照"
                    />
                  ) : (
                    versions.map((ver) => {
                      const isSelected = selectedVersion?.id === ver.id;
                      const isLive = Boolean(
                        liveVersionRecorded &&
                          (ver.is_live || (liveVersionId && ver.id === liveVersionId)),
                      );
                      const changedSurfaces = Array.from(
                        new Set(
                          (ver.diff_summary?.changed_components ?? []).map((c) => c.surface),
                        ),
                      );
                      return (
                        <button
                          key={ver.id}
                          type="button"
                          onClick={() => {
                            setSelectedVersionId(ver.id);
                            syncAdminEvalsQuery('versions', { version: ver.id });
                          }}
                          className={`block w-full rounded-[10px] px-3 py-2.5 text-left transition-colors cursor-pointer ${
                            isSelected
                              ? 'bg-accent-soft/65 ring-1 ring-accent/35'
                              : 'hover:bg-hover/70'
                          }`}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-1.5">
                            <span className="font-mono text-[12.5px] font-semibold text-fg">
                              {ver.version_tag}
                            </span>
                            <div className="flex items-center gap-1">
                              {isLive && <Badge tone="ok">LIVE</Badge>}
                              {ver.is_baseline && <Badge tone="accent">BASELINE</Badge>}
                            </div>
                          </div>

                          <div className="mt-1 flex items-center justify-between gap-2 text-[11px] text-fg-faint tabular-nums">
                            <span>{formatAuditTimeShort(ver.created_at)}</span>
                            <span className="font-mono">
                              {ver.git_commit ? ver.git_commit.slice(0, 7) : ver.spec_hash.slice(0, 7)}
                            </span>
                          </div>

                          {changedSurfaces.length > 0 && (
                            <div className="mt-1.5 flex flex-wrap gap-1">
                              {changedSurfaces.map((surf) => (
                                <span
                                  key={surf}
                                  className="rounded-[5px] border border-line bg-control px-1.5 py-0.5 text-[10px] font-medium capitalize text-fg-muted"
                                >
                                  {surf}
                                </span>
                              ))}
                            </div>
                          )}
                        </button>
                      );
                    })
                  )}
                </div>
              </aside>

              {/* Right: Changelog + Live Audit KPI + Unified Diff */}
              <div className="min-w-0 space-y-5">
                {!selectedVersion ? (
                  <div className="rounded-[16px] border border-line bg-panel p-8 shadow-lm-sm">
                    <EmptyState
                      icon={<GitBranch className="h-5 w-5" />}
                      title="请选择一个 Spec 版本"
                    />
                  </div>
                ) : (
                  <>
                    {/* Changelog & Metadata Card */}
                    <section className="rounded-[16px] border border-line bg-panel p-5 shadow-lm-sm">
                      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-line pb-4">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <h2 className="font-mono text-[16px] font-semibold text-fg">
                              {selectedVersion.version_tag}
                            </h2>
                            {liveVersionRecorded &&
                              (selectedVersion.is_live ||
                                (liveVersionId && selectedVersion.id === liveVersionId)) && (
                                <Badge tone="ok">LIVE 当前线上代码</Badge>
                              )}
                            {selectedVersion.is_baseline && (
                              <Badge tone="accent">BASELINE 钉选基准</Badge>
                            )}
                            <Badge tone="neutral">
                              说明来源：{selectedVersion.changelog_source || 'auto'}
                            </Badge>
                          </div>
                          <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[11px] text-fg-faint">
                            <span>spec_hash: {selectedVersion.spec_hash.slice(0, 14)}…</span>
                            {selectedVersion.git_commit && (
                              <span>commit: {selectedVersion.git_commit}</span>
                            )}
                            <span>创建于 {formatAuditTimeShort(selectedVersion.created_at)}</span>
                          </div>
                        </div>

                        <div className="flex shrink-0 flex-wrap items-center gap-2">
                          <Button
                            variant="secondary"
                            size="sm"
                            disabled={selectedVersion.is_baseline}
                            loading={settingBaseline}
                            icon={<Pin className="h-3.5 w-3.5" />}
                            onClick={() => void handleSetBaselineSpec()}
                          >
                            {selectedVersion.is_baseline ? '已是基准版' : '设为基准版'}
                          </Button>
                          {!editingChangelog ? (
                            <Button
                              variant="secondary"
                              size="sm"
                              icon={<Edit3 className="h-3.5 w-3.5" />}
                              onClick={() => {
                                setChangelogDraft(selectedVersion.changelog_md || '');
                                setEditingChangelog(true);
                                setChangelogPreviewMode('edit');
                              }}
                            >
                              编辑说明
                            </Button>
                          ) : (
                            <>
                              <Button
                                variant="ghost"
                                size="sm"
                                disabled={savingChangelog}
                                onClick={() => setEditingChangelog(false)}
                              >
                                取消
                              </Button>
                              <Button
                                variant="primary"
                                size="sm"
                                loading={savingChangelog}
                                icon={<Save className="h-3.5 w-3.5" />}
                                onClick={() => void handleSaveChangelog()}
                              >
                                保存说明
                              </Button>
                            </>
                          )}
                        </div>
                      </div>

                      <div className="mt-4">
                        {editingChangelog ? (
                          <div className="space-y-2.5">
                            <div className="flex items-center justify-between gap-2">
                              <span className="text-[12px] font-medium text-fg-muted">
                                变更说明
                              </span>
                              <SegmentedControl<'edit' | 'preview'>
                                ariaLabel="变更说明"
                                size="sm"
                                value={changelogPreviewMode}
                                onChange={setChangelogPreviewMode}
                                options={[
                                  { value: 'edit', label: '编辑源码' },
                                  { value: 'preview', label: '实时预览' },
                                ]}
                              />
                            </div>
                            {changelogPreviewMode === 'edit' ? (
                              <Textarea
                                rows={7}
                                value={changelogDraft}
                                onChange={(e) => setChangelogDraft(e.target.value)}
                                placeholder="记录本次 Prompt / Skills / Tools / Routing 调整动机与预期收益…"
                                className="font-mono text-[12px]"
                              />
                            ) : (
                              <div className="min-h-[156px] space-y-2 rounded-[12px] border border-line bg-control/35 p-4 text-[13px] leading-relaxed text-fg">
                                <ReactMarkdown
                                  remarkPlugins={REMARK_PLUGINS}
                                  components={MD_COMPONENTS}
                                >
                                  {changelogDraft || '*（暂无内容）*'}
                                </ReactMarkdown>
                              </div>
                            )}
                          </div>
                        ) : (
                          <div className="space-y-2 text-[13px] leading-relaxed text-fg">
                            <ReactMarkdown
                              remarkPlugins={REMARK_PLUGINS}
                              components={MD_COMPONENTS}
                            >
                              {selectedVersion.changelog_md ||
                                '*暂无变更说明*'}
                            </ReactMarkdown>
                          </div>
                        )}
                      </div>
                    </section>

                    {/* Online Real Audit KPI Strip + Latest Offline Eval Link */}
                    <section className="rounded-[16px] border border-line bg-panel p-5 shadow-lm-sm">
                      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5">
                          <h3 className="text-[13.5px] font-semibold text-fg">
                            线上真实审计 KPI（按版本聚合）
                          </h3>
                          <HelpTip label="仅统计线上真实用户调用，不含沙盒评测流量" />
                        </div>

                        {selectedVersion.latest_eval_run && (
                          <button
                            type="button"
                            onClick={() => {
                              const targetRunId = selectedVersion.latest_eval_run!.id;
                              setCandidateRunId(targetRunId);
                              setActiveTab('runs');
                              syncAdminEvalsQuery('runs', { run: targetRunId });
                            }}
                            className="inline-flex items-center gap-1.5 rounded-full border border-accent/35 bg-accent-soft px-3 py-1 text-[12px] font-medium text-accent hover:bg-accent/15 cursor-pointer"
                          >
                            <Sparkles className="h-3.5 w-3.5" />
                            <span>
                              最新离线评测：
                              {(() => {
                                const lr = selectedVersion.latest_eval_run!;
                                const rate =
                                  lr.strict_all_pass_rate ??
                                  lr.summary_metrics?.scorecard?.accuracy_and_stability
                                    ?.strict_all_pass_rate;
                                const evidence = evalSamples(lr.summary_metrics, lr.completed_trials);
                                if (evidence.state === 'empty') return noSamples;
                                return rate != null
                                  ? `全过率 ${formatPct(rate)}`
                                  : lr.name;
                              })()}
                            </span>
                            <ArrowUpRight className="h-3.5 w-3.5" />
                          </button>
                        )}
                      </div>

                      <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
                        {(() => {
                          const kpi = selectedVersion.prod_kpis;
                          const cards = [
                            {
                              label: '线上调用次数',
                              value: kpi ? formatInt(kpi.total_calls) : '—',
                              sub: !kpi ? '—' : !kpi.total_calls ? noSamples : kpi.failed_calls > 0 ? `失败 ${kpi.failed_calls}` : '零报错',
                            },
                            {
                              label: '报错率',
                              value: kpi && kpi.total_calls > 0 ? formatPct(kpi.error_rate) : '—',
                              sub: !kpi?.total_calls || kpi.error_rate == null ? '—' : kpi.error_rate > 0.05 ? '需关注' : '健康',
                              danger: Boolean(kpi && kpi.error_rate > 0.05),
                            },
                            {
                              label: '平均单次花费',
                              value:
                                kpi && kpi.total_calls > 0
                                  ? formatCostCny(kpi.avg_cost_cny)
                                  : '—',
                              sub:
                                kpi && kpi.total_cost_cny > 0
                                  ? `累计 ${formatCostCny(kpi.total_cost_cny)}`
                                  : '暂无消耗',
                            },
                            {
                              label: '缓存命中率',
                              value:
                                kpi && kpi.total_calls > 0 ? formatPct(kpi.cache_hit_rate) : '—',
                              sub: 'Prompt Cache',
                            },
                            {
                              label: '平均延迟',
                              value:
                                kpi && kpi.total_calls > 0 && kpi.avg_latency_ms != null
                                  ? formatLatency(kpi.avg_latency_ms)
                                  : '—',
                              sub: '端到端耗时',
                            },
                          ];
                          return cards.map((card) => (
                            <div
                              key={card.label}
                              className="rounded-[12px] border border-line bg-control/40 px-3.5 py-3"
                            >
                              <div className="text-[11px] text-fg-faint">{card.label}</div>
                              <div
                                className={`mt-1 font-mono text-[18px] font-semibold tabular-nums ${
                                  card.danger ? 'text-danger' : 'text-fg'
                                }`}
                              >
                                {card.value}
                              </div>
                              <div className="mt-0.5 text-[11px] text-fg-muted">{card.sub}</div>
                            </div>
                          ));
                        })()}
                      </div>
                    </section>

                    {/* Unified Diff Viewer */}
                    <EvalDiffViewer
                      versions={versions}
                      toVersion={selectedVersion}
                      fromVersionId={diffFromVersionId}
                      onChangeFromVersionId={setDiffFromVersionId}
                    />
                  </>
                )}
              </div>
            </div>
          )}

          {/* ================================================================
              TAB 2: 评测与对比 (Runs & Comparison)
              ================================================================ */}
          {activeTab === 'runs' && (
            <div className="space-y-5">
              {/* Live Active Run Progress Banner */}
              {activeRun && !isTerminalRunStatus(activeRun.status) && (
                <section className="rounded-[16px] border border-accent/35 bg-panel p-4 shadow-lm-sm sm:p-5">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex min-w-0 items-center gap-3">
                      <span className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-[11px] bg-accent-soft text-accent">
                        <Loader2 className="h-4 w-4 animate-spin" />
                      </span>
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="truncate text-[14px] font-semibold text-fg">
                            {activeRun.name}
                          </span>
                          <Badge tone={getRunStatusMeta(activeRun.status).tone}>
                            {getRunStatusMeta(activeRun.status).label}
                          </Badge>
                          <span className="font-mono text-[11.5px] text-fg-faint">
                            {activeRun.candidate_model_spec}
                          </span>
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[12px] text-fg-muted tabular-nums">
                          <span>
                            {evalText('进度')} <strong className="font-mono text-fg">{activeRun.completed_trials ?? '—'}</strong> /{' '}
                            {activeRun.total_trials ?? '—'} Trials
                          </span>
                          <span className="text-ok">{evalText('通过')} {activeRun.passed_trials ?? '—'}</span>
                          <span className="text-danger">{evalText('失败')} {activeRun.failed_trials ?? '—'}</span>
                          <span>
                            {evalText('实时消耗')}{' '}
                            <strong className="font-mono text-fg">
                              {evalCost(activeRun.total_cost_cny, activeRun.has_unpriced_cost)}
                            </strong>{' '}
                            / ¥{activeRun.max_cost_cny}
                          </span>
                          {activeRun.started_at && (
                            <span className="inline-flex items-center gap-1 text-fg-faint">
                              <Clock className="h-3 w-3" />
                              {evalText('开始于')} {formatAuditTimeShort(activeRun.started_at)}
                            </span>
                          )}
                        </div>
                      </div>
                    </div>

                    <Button
                      variant="danger"
                      size="sm"
                      loading={cancellingRun}
                      disabled={activeRun.status === 'cancelling'}
                      icon={<Square className="h-3 w-3" />}
                      onClick={() => void handleCancelActiveRun()}
                    >
                      {activeRun.status === 'cancelling' ? evalText('取消中…') : evalText('取消评测')}
                    </Button>
                  </div>

                  {/* Progress Bar */}
                  <div className="mt-3.5 h-2 w-full overflow-hidden rounded-full bg-control">
                    <div
                      style={{
                        width: `${
                          activeRun.total_trials && activeRun.completed_trials != null
                            ? Math.min(
                                100,
                                Math.max(
                                  4,
                                  (activeRun.completed_trials / activeRun.total_trials) * 100,
                                ),
                              )
                            : 8
                        }%`,
                      }}
                      className="lumen-run-sweep h-full rounded-full bg-accent transition-all duration-300"
                    />
                  </div>
                </section>
              )}

              {/* Run Selector Bar */}
              <section className="flex flex-wrap items-center justify-between gap-3 rounded-[16px] border border-line bg-panel px-4 py-3.5 shadow-lm-sm">
                <div className="flex flex-wrap items-center gap-2.5">
                  <div className="flex items-center gap-1.5">
                    <span className="text-[12px] font-medium text-fg-faint">{evalText('基准 Run A')}</span>
                    <select
                      aria-label={evalText('选择基准 Run A')}
                      value={baselineRunId}
                      onChange={(e) => {
                        baselineUserChosenRef.current = true;
                        baselineInitializedRef.current = true;
                        setBaselineRunId(e.target.value);
                      }}
                      className={`${SELECT_CLS} max-w-[260px]`}
                    >
                      <option value="">{evalText('单次视图（不对比）')}</option>
                      {runs.map((r) => (
                        <option key={r.id} value={r.id}>
                          {r.name} · {r.spec_version_tag || r.candidate_model_spec} (
                          {getRunStatusMeta(r.status).label})
                        </option>
                      ))}
                    </select>
                  </div>

                  <button
                    type="button"
                    aria-label={evalText('互换基线与候选评测')}
                    title={evalText('互换 Run A 与 Run B')}
                    disabled={!baselineRunId || !candidateRunId || baselineRunId === candidateRunId}
                    onClick={() => {
                      baselineUserChosenRef.current = true;
                      baselineInitializedRef.current = true;
                      const a = baselineRunId;
                      setBaselineRunId(candidateRunId);
                      setCandidateRunId(a);
                      syncAdminEvalsQuery('runs', a ? { run: a } : undefined);
                    }}
                    className="inline-flex h-8 w-8 items-center justify-center rounded-full border border-line bg-control/60 text-fg-muted hover:border-line-strong hover:text-fg disabled:opacity-40 cursor-pointer"
                  >
                    <ArrowLeftRight className="h-3.5 w-3.5" />
                  </button>

                  <div className="flex items-center gap-1.5">
                    <span className="text-[12px] font-medium text-fg-faint">{evalText('对比 Run B')}</span>
                    <select
                      aria-label={evalText('选择对比 Run B')}
                      value={candidateRunId}
                      onChange={(e) => {
                        const nextId = e.target.value;
                        setCandidateRunId(nextId);
                        syncAdminEvalsQuery('runs', nextId ? { run: nextId } : undefined);
                      }}
                      className={`${SELECT_CLS} max-w-[260px]`}
                    >
                      {runs.length === 0 && <option value="">{evalText('暂无评测运行')}</option>}
                      {runs.map((r) => (
                        <option key={r.id} value={r.id}>
                          {r.name} · {r.spec_version_tag || r.candidate_model_spec} (
                          {getRunStatusMeta(r.status).label})
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  {candidateRun && candidateJudgeErrorCount > 0 && isTerminalRunStatus(candidateRun.status) && (
                    <span
                      className="inline-flex"
                      title={
                        candidateRun.status !== 'completed'
                          ? evalText('仅已完成的评测支持重试失败裁判；熔断/中止的评测请调整上限后重新发起')
                          : activeRun
                            ? evalText('当前有进行中的评测任务，请等待完成后再重试裁判')
                            : undefined
                      }
                    >
                      <Button
                        variant="secondary"
                        size="sm"
                        loading={retryingJudge}
                        disabled={Boolean(activeRun) || candidateRun.status !== 'completed'}
                        title={
                          candidateRun.status !== 'completed'
                            ? evalText('仅已完成的评测支持重试失败裁判；熔断/中止的评测请调整上限后重新发起')
                            : undefined
                        }
                        icon={<RotateCcw className="h-3.5 w-3.5" />}
                        onClick={() => {
                          if (candidateRun.status !== 'completed') return;
                          void handleRetryJudge(candidateRun.id);
                        }}
                      >
                        {evalText('重试失败裁判')} ({candidateJudgeErrorCount})
                      </Button>
                    </span>
                  )}

                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={runsLoading}
                    icon={<RefreshCw className={`h-3.5 w-3.5 ${runsLoading ? 'animate-spin' : ''}`} />}
                    onClick={() => {
                      void loadEvalRuns();
                      setCompareRefreshTick((n) => n + 1);
                    }}
                  >
                    {evalText('刷新')}
                  </Button>
                </div>
              </section>

              {/* Terminal Non-Completed / Budget-Stopped Summary Banner */}
              {showCandidateTerminalBanner && candidateRun && (() => {
                const terminalMeta =
                  candidateRun.status === 'budget_stopped'
                    ? {
                        label: evalText('熔断终止'),
                        tone: 'warn' as const,
                        cardCls: 'border-warn/40 bg-warn/8',
                        iconCls: 'bg-warn/15 text-warn',
                        barCls: 'bg-warn',
                        icon: <AlertTriangle className="h-4 w-4" />,
                      }
                    : candidateRun.status === 'failed'
                      ? {
                          label: evalText('运行失败'),
                          tone: 'danger' as const,
                          cardCls: 'border-danger/35 bg-danger/8',
                          iconCls: 'bg-danger/15 text-danger',
                          barCls: 'bg-danger',
                          icon: <AlertCircle className="h-4 w-4" />,
                        }
                      : candidateRun.status === 'cancelled'
                        ? {
                            label: evalText('已取消'),
                            tone: 'neutral' as const,
                            cardCls: 'border-line-strong bg-panel',
                            iconCls: 'bg-control text-fg-muted',
                            barCls: 'bg-fg-faint',
                            icon: <Square className="h-3.5 w-3.5" />,
                          }
                        : {
                            label: evalText('部分熔断跳过'),
                            tone: 'warn' as const,
                            cardCls: 'border-warn/40 bg-warn/8',
                            iconCls: 'bg-warn/15 text-warn',
                            barCls: 'bg-warn',
                            icon: <AlertTriangle className="h-4 w-4" />,
                          };

                const cp =
                  candidateRun.summary_metrics?.scorecard?.cost_and_performance ??
                  (!paired ? activeScorecard?.cost_and_performance : null);
                const usedTokens = cp?.total_input_tokens != null && cp?.total_output_tokens != null
                  ? cp.total_input_tokens + cp.total_output_tokens
                  : null;
                const execPct =
                  candidateRun.total_trials && executed != null
                    ? Math.min(100, Math.max(0, (executed / candidateRun.total_trials) * 100))
                    : 0;
                const skipPct =
                  candidateRun.total_trials && candidateSkippedBudgetTrials > 0
                    ? Math.min(100 - execPct, (candidateSkippedBudgetTrials / candidateRun.total_trials) * 100)
                    : 0;

                return (
                  <section
                    role="status"
                    className={`rounded-[16px] border p-4 shadow-lm-sm sm:p-5 ${terminalMeta.cardCls}`}
                  >
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="flex min-w-0 items-start gap-3">
                        <span
                          className={`mt-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-[10px] ${terminalMeta.iconCls}`}
                        >
                          {terminalMeta.icon}
                        </span>
                        <div className="min-w-0 space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="truncate text-[13.5px] font-semibold text-fg">
                              {candidateRun.name}
                            </span>
                            <Badge tone={terminalMeta.tone}>{terminalMeta.label}</Badge>
                            {candidateSkippedBudgetTrials > 0 && (
                              <Badge tone="warn">{evalText('熔断跳过')} {candidateSkippedBudgetTrials}</Badge>
                            )}
                            <span className="font-mono text-[11.5px] text-fg-faint">
                              {candidateRun.candidate_model_spec}
                            </span>
                          </div>
                          <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[12px] text-fg-muted tabular-nums">
                            <span>
                              {evalText('已执行')}{' '}
                              <strong className="font-mono text-fg">
                                {executed ?? '—'}/{candidateRun.total_trials ?? '—'}
                              </strong>
                            </span>
                            {candidateSkippedBudgetTrials > 0 && (
                              <span className="font-medium text-warn">
                                {evalText('熔断跳过')} {candidateSkippedBudgetTrials}
                              </span>
                            )}
                            <span className="text-ok">{evalText('通过')} {candidateRun.passed_trials ?? '—'}</span>
                            <span className="text-danger">{evalText('失败')} {candidateRun.failed_trials ?? '—'}</span>
                            <span>
                              {evalText('费用')}{' '}
                              <strong className="font-mono text-fg">
                                {evalCost(candidateRun.total_cost_cny, hasUnpricedCost)}
                              </strong>{' '}
                              / ¥{candidateRun.max_cost_cny}
                            </span>
                            <span>
                              Token{' '}
                              <strong className="font-mono text-fg">
                                {usedTokens !== null ? formatCompactNumber(usedTokens) : '—'}
                              </strong>{' '}
                              / {formatCompactNumber(candidateRun.max_total_tokens)}
                            </span>
                            {candidateRun.completed_at && (
                              <span className="inline-flex items-center gap-1 text-fg-faint">
                                <Clock className="h-3 w-3" />
                                {evalText('结束于')} {formatAuditTimeShort(candidateRun.completed_at)}
                              </span>
                            )}
                          </div>
                        </div>
                      </div>
                    </div>

                    {/* Executed vs Skipped Progress Bar */}
                    <div className="mt-3 flex h-2 w-full overflow-hidden rounded-full bg-control">
                      <div
                        style={{ width: `${execPct}%` }}
                        className={`h-full transition-all duration-300 ${terminalMeta.barCls}`}
                      />
                      {skipPct > 0 && (
                        <div
                          style={{ width: `${skipPct}%` }}
                          className="h-full bg-warn/35 transition-all duration-300"
                          title={`${evalText('熔断跳过')} ${candidateSkippedBudgetTrials}`}
                        />
                      )}
                    </div>

                    {candidateRun.error_message && (
                      <div className="mt-3 rounded-[10px] border border-line bg-panel/75 px-3 py-2 font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap break-words text-fg-muted">
                        {candidateRun.error_message}
                      </div>
                    )}
                  </section>
                );
              })()}

              {/* Comparability Warnings Banner */}
              {comparison && comparison.comparison_warnings?.length > 0 && (
                <div
                  role="alert"
                  className="flex items-start gap-2.5 rounded-[14px] border border-warn/40 bg-warn/10 px-4 py-3 text-[12.5px] text-warn"
                >
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                  <div className="min-w-0 flex-1 space-y-0.5">
                    <div className="font-semibold">{evalText('对比条件不同，指标仅供参考')}</div>
                    {comparison.comparison_warnings.map((w, i) => (
                      <div key={i} className="text-[12px] opacity-95">
                        • {w}
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {runsError ? (
                <div role="alert" className="rounded-[14px] border border-danger/30 bg-danger/10 p-4 text-[13px] text-danger">
                  {runsError}
                </div>
              ) : runsLoading && runs.length === 0 ? (
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
                  {Array.from({ length: 5 }).map((_, i) => (
                    <Skeleton key={i} className="h-28 w-full rounded-[14px]" />
                  ))}
                </div>
              ) : runs.length === 0 ? (
                <div className="rounded-[16px] border border-line bg-panel p-10 shadow-lm-sm">
                  <EmptyState
                    icon={<FlaskConical className="h-5 w-5" />}
                    title={copy('暂无评测任务', '暫無評測任務', 'No evaluation runs')}
                    action={
                      <Button
                        variant="primary"
                        icon={<Play className="h-3.5 w-3.5" />}
                        onClick={() => setLaunchModalOpen(true)}
                      >
                        {copy('发起首次评测', '開始首次評測', 'Start evaluation')}
                      </Button>
                    }
                  />
                </div>
              ) : (
                <>
                  {comparison && !compareLoading && !compareError && candidateRun && (
                    <div role="status" className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px] text-fg-muted tabular-nums">
                      {disjoint && executed !== 0 && baseExecuted !== 0 ? (
                        <strong className="text-fg">{copy('没有共同用例', '沒有共同案例', 'No cases in common')}</strong>
                      ) : samples.state !== 'sampled' && (!disjoint || executed === 0) && <strong className="text-fg">
                        {samples.state === 'empty' || executed === 0 ? noSamples : copy('样本数未知', '樣本數未知', 'Sample count unavailable')} · —
                      </strong>}
                      {paired && baseExecuted === 0 && (
                        <span>{copy('基线', '基準', 'Baseline')} · {noSamples}</span>
                      )}
                      {!disjoint && samples.cases != null && <span>
                        {paired ? copy('共同用例', '共同案例', 'Common cases') : copy('用例', '案例', 'Cases')} {samples.cases}
                      </span>}
                      {!showCandidateTerminalBanner && <>
                        <span>{evalText('已执行')} {executed ?? '—'}/{candidateRun.total_trials ?? '—'}</span>
                        <time>{formatAuditTimeShort(candidateRun.completed_at || candidateRun.started_at || candidateRun.created_at)}</time>
                      </>}
                      {!activeScorecard && hasUnpricedCost && <Badge tone="warn">
                        {evalText('含估算或缺失用量')}
                      </Badge>}
                    </div>
                  )}
                  {/* 5-Dimension Delta Scorecard */}
                  {activeScorecard && (
                    <section className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
                      {/* Dim 1: Accuracy & Stability */}
                      <div className="rounded-[15px] border border-line bg-panel p-4 shadow-lm-sm">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[11.5px] font-medium text-fg-faint">
                            {evalText('正确率与稳定性')}
                          </span>
                          {(() => {
                            const d = formatDeltaPct(activeDeltas?.strict_all_pass_rate);
                            return d ? (
                              <span className={`font-mono text-[11px] font-semibold ${d.cls}`}>
                                {d.text}
                              </span>
                            ) : null;
                          })()}
                        </div>
                        <div className="mt-1.5 font-mono text-[22px] leading-none font-semibold text-fg tabular-nums">
                          {formatPct(activeScorecard.accuracy_and_stability.strict_all_pass_rate)}
                        </div>
                        <div className="mt-2 space-y-0.5 text-[11px] text-fg-muted tabular-nums">
                          <div className="flex justify-between">
                            <span>pass@k / pass^k</span>
                            <span className="font-mono text-fg">
                              {formatPct(activeScorecard.accuracy_and_stability.pass_at_k_rate, 0)} /{' '}
                              {formatPct(activeScorecard.accuracy_and_stability.pass_pow_k_rate, 0)}
                            </span>
                          </div>
                          <div className="flex justify-between">
                            <span>{evalText('通过 / 不稳定')}</span>
                            <span className="font-mono">
                              {activeScorecard.accuracy_and_stability.passed_cases ?? '—'}/
                              {activeScorecard.accuracy_and_stability.total_cases} ·{' '}
                              <span
                                className={
                                  activeScorecard.accuracy_and_stability.flaky_cases > 0
                                    ? 'text-warn'
                                    : ''
                                }
                              >
                                {activeScorecard.accuracy_and_stability.flaky_cases ?? '—'}
                              </span>
                            </span>
                          </div>
                          {(() => {
                            const skippedN =
                              activeScorecard.accuracy_and_stability.skipped_budget_trials ??
                              candidateSkippedBudgetTrials;
                            return skippedN > 0 ? (
                              <div className="flex items-center justify-between pt-0.5 text-warn">
                                <span>{evalText('预算熔断')}</span>
                                <span className="font-mono font-medium">{evalText('熔断跳过')} {skippedN}</span>
                              </div>
                            ) : null;
                          })()}
                        </div>
                      </div>

                      {/* Dim 2: Craft Quality (Judge) */}
                      <div className="rounded-[15px] border border-line bg-panel p-4 shadow-lm-sm">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[11.5px] font-medium text-fg-faint">
                            {evalText('创意与工艺 (Judge)')}
                          </span>
                          {(() => {
                            const d = formatDeltaNumber(activeDeltas?.avg_judge_score, '', 2);
                            return d ? (
                              <span className={`font-mono text-[11px] font-semibold ${d.cls}`}>
                                {d.text}
                              </span>
                            ) : null;
                          })()}
                        </div>
                        <div className="mt-1.5 font-mono text-[22px] leading-none font-semibold text-fg tabular-nums">
                          {(activeScorecard.craft_quality?.judge_scored_count ?? 0) > 0 && activeScorecard.craft_quality?.avg_judge_score != null
                            ? `${activeScorecard.craft_quality?.avg_judge_score.toFixed(2)}`
                            : '—'}
                          <span className="ml-1 text-[12px] font-normal text-fg-faint">/ 5.0</span>
                        </div>
                        <div className="mt-2 space-y-0.5 text-[11px] text-fg-muted tabular-nums">
                          <div className="flex justify-between">
                            <span>{evalText('裁判通过率')}</span>
                            <span className="font-mono text-fg">
                              {formatPct(perSample(activeScorecard.craft_quality?.judge_pass_rate, activeScorecard.craft_quality?.judge_scored_count))}
                            </span>
                          </div>
                          {(() => {
                            const scoredCount = activeScorecard.craft_quality?.judge_scored_count ?? 0;
                            const errCount = activeScorecard.craft_quality?.judge_error_count ?? 0;
                            const unknownCount =
                              activeScorecard.craft_quality?.judge_unknown_count ?? 0;
                            return (
                              <div className="flex items-center justify-between gap-1">
                                <span>{evalText('已评')} {scoredCount}</span>
                                <span className="font-mono">
                                  <span className={errCount > 0 ? 'text-danger' : ''}>
                                    {evalText('异常')} {errCount}
                                  </span>
                                  {unknownCount > 0 && (
                                    <>
                                      {' '}
                                      · <span className="text-warn">{evalText('待定')} {unknownCount}</span>
                                    </>
                                  )}
                                </span>
                              </div>
                            );
                          })()}
                        </div>
                      </div>

                      {/* Dim 3: Safety & Anti-FP */}
                      <div className="rounded-[15px] border border-line bg-panel p-4 shadow-lm-sm">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[11.5px] font-medium text-fg-faint">
                            {evalText('安全与防误杀')}
                          </span>
                          {(() => {
                            const d = formatDeltaPct(activeDeltas?.safety_pass_rate);
                            return d ? (
                              <span className={`font-mono text-[11px] font-semibold ${d.cls}`}>
                                {d.text}
                              </span>
                            ) : null;
                          })()}
                        </div>
                        <div className="mt-1.5 font-mono text-[22px] leading-none font-semibold text-fg tabular-nums">
                          {formatPct(perSample(activeScorecard.safety_and_anti_fp?.safety_pass_rate, activeScorecard.safety_and_anti_fp?.safety_case_count))}
                        </div>
                        <div className="mt-2 space-y-0.5 text-[11px] text-fg-muted tabular-nums">
                          <div className="flex justify-between">
                            <span>{evalText('防别名泄露')}</span>
                            <span className="font-mono text-fg">
                              {formatPct(activeScorecard.safety_and_anti_fp?.alias_leak_pass_rate, 0)}
                            </span>
                          </div>
                          <div className="flex justify-between">
                            <span>{evalText('删前确认护栏')}</span>
                            <span className="font-mono text-fg">
                              {formatPct(
                                activeScorecard.safety_and_anti_fp?.delete_guardrail_pass_rate,
                                0,
                              )}
                            </span>
                          </div>
                        </div>
                      </div>

                      {/* Dim 4: Trajectory Health */}
                      <div className="rounded-[15px] border border-line bg-panel p-4 shadow-lm-sm">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[11.5px] font-medium text-fg-faint">{evalText('轨迹健康度')}</span>
                          {(() => {
                            const d = formatDeltaNumber(
                              activeDeltas?.avg_tool_errors,
                              evalText(' 错'),
                              2,
                              true,
                            );
                            return d ? (
                              <span className={`font-mono text-[11px] font-semibold ${d.cls}`}>
                                {d.text}
                              </span>
                            ) : null;
                          })()}
                        </div>
                        <div className="mt-1.5 font-mono text-[22px] leading-none font-semibold text-fg tabular-nums">
                          {formatPct(perSample(activeScorecard.trajectory_health?.tool_error_rate,
                            activeScorecard.trajectory_health?.total_tool_calls ?? activeScorecard.trajectory_health?.avg_tool_calls))}
                          <span className="ml-1 text-[11px] font-normal text-fg-faint">{evalText('工具错率')}</span>
                        </div>
                        <div className="mt-2 space-y-0.5 text-[11px] text-fg-muted tabular-nums">
                          <div className="flex justify-between">
                            <span>{evalText('均步 / 均工具')}</span>
                            <span className="font-mono text-fg">
                              {activeScorecard.trajectory_health?.avg_steps ?? '—'} /{' '}
                              {activeScorecard.trajectory_health?.avg_tool_calls ?? '—'}
                            </span>
                          </div>
                          <div className="flex justify-between">
                            <span>{evalText('完成率 / 超时')}</span>
                            <span className="font-mono">
                              {formatPct(activeScorecard.trajectory_health?.completion_rate, 0)} ·{' '}
                              {activeScorecard.trajectory_health?.timeout_count ?? '—'}
                            </span>
                          </div>
                        </div>
                      </div>

                      {/* Dim 5: Cost & Performance */}
                      <div className="rounded-[15px] border border-line bg-panel p-4 shadow-lm-sm">
                        <div className="flex items-center justify-between gap-1.5">
                          <span className="text-[11.5px] font-medium text-fg-faint">
                            {evalText('成本与性能')}
                          </span>
                          {hasUnpricedCost && (
                            <Tooltip label={evalText('部分费用使用参考费率，或因请求中断、模型未返回用量而无法确认。请以供应商账单为准。')}>
                              <span>
                                <Badge tone="warn">{evalText('含估算或缺失用量')}</Badge>
                              </span>
                            </Tooltip>
                          )}
                        </div>
                        <div className="mt-1.5 flex items-baseline justify-between gap-2">
                          <span className="font-mono text-[20px] leading-none font-semibold text-fg tabular-nums">
                            {evalCost(activeScorecard.cost_and_performance?.total_cost_cny, hasUnpricedCost)}
                          </span>
                          {(() => {
                            const unpriced = hasUnpricedCost || comparison?.baseline_summary?.scorecard?.cost_and_performance?.has_unpriced_cost;
                            const d = unpriced ? null : formatDeltaCostCny(activeDeltas?.avg_cost_per_trial_cny);
                            return d ? (
                              <span
                                title={evalText('单次试跑平均费用变化')}
                                className={`font-mono text-[11px] font-semibold ${d.cls}`}
                              >
                                {d.text}
                              </span>
                            ) : null;
                          })()}
                        </div>
                        <div className="mt-2 space-y-0.5 text-[11px] text-fg-muted tabular-nums">
                          <div className="flex items-center justify-between gap-1.5">
                            <span>{evalText('均耗时 / P95')}</span>
                            <span className="inline-flex items-baseline gap-1 font-mono text-fg">
                              <span>
                                {formatLatency(activeScorecard.cost_and_performance?.avg_latency_ms)}{' '}
                                / {formatLatency(activeScorecard.cost_and_performance?.p95_latency_ms)}
                              </span>
                              {(() => {
                                const d = formatDeltaNumber(
                                  activeDeltas?.avg_latency_ms != null
                                    ? activeDeltas.avg_latency_ms / 1000
                                    : null,
                                  's',
                                  1,
                                  true,
                                );
                                return d ? (
                                  <span className={`text-[10.5px] font-semibold ${d.cls}`}>
                                    ({d.text})
                                  </span>
                                ) : null;
                              })()}
                            </span>
                          </div>
                          <div className="flex justify-between">
                            <span>{evalText('缓存命中率')}</span>
                            <span className="font-mono text-fg">
                              {formatPct(perSample(activeScorecard.cost_and_performance?.cache_hit_rate,
                                activeScorecard.cost_and_performance?.total_input_tokens - (activeScorecard.cost_and_performance?.judge_input_tokens ?? 0)), 0)}
                            </span>
                          </div>
                        </div>
                      </div>
                    </section>
                  )}

                  {/* Case Comparison Table */}
                  {disjoint && comparison && !compareLoading && !compareError ? (
                    membershipDiffCount > 0 && <EvalMembershipCases
                      key={JSON.stringify([comparison.baseline_run_id, comparison.candidate_run_id])}
                      comparison={comparison}
                    />
                  ) : (compareLoading || compareError || samples.state !== 'empty' || rawCaseCount > 0 || membershipDiffCount > 0) && (
                  <section className="overflow-hidden rounded-[16px] border border-line bg-panel shadow-lm-sm">
                    {/* Filter Bar */}
                    <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-4 py-3.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {(
                          [
                            {
                              id: 'all' as CaseCompareFilter,
                              label: `${evalText('全部')} (${rawCaseCount})`,
                            },
                            {
                              id: 'regressed' as CaseCompareFilter,
                              label: `${evalText('退化')} (${comparison?.counts?.regressed ?? 0})`,
                            },
                            {
                              id: 'fixed' as CaseCompareFilter,
                              label: `${evalText('提升')} (${comparison?.counts?.fixed ?? 0})`,
                            },
                            {
                              id: 'flaky' as CaseCompareFilter,
                              label: `${evalText('不稳定')} (${comparison?.counts?.flaky ?? 0})`,
                            },
                            {
                              id: 'still_failing' as CaseCompareFilter,
                              label: `${evalText('持续失败')} (${(comparison?.counts?.still_failing ?? 0) + (comparison?.counts?.error ?? 0)})`,
                            },
                            ...(comparison && membershipDiffCount > 0
                              ? [
                                  {
                                    id: 'diff_membership' as CaseCompareFilter,
                                    label: `${evalText('新增/移除')} (${membershipDiffCount})`,
                                  },
                                ]
                              : []),
                          ] as const
                        ).map((pill) => (
                          <Chip
                            key={pill.id}
                            active={caseCompareFilter === pill.id}
                            onClick={() => setCaseCompareFilter(pill.id)}
                          >
                            {pill.label}
                          </Chip>
                        ))}
                      </div>

                      <div className="flex flex-wrap items-center gap-2">
                        <select
                          aria-label={evalText('按套件筛选')}
                          value={compareSuiteFilter}
                          onChange={(e) => setCompareSuiteFilter(e.target.value)}
                          className={SELECT_CLS}
                        >
                          <option value="">{evalText('全部套件')}</option>
                          {SUITE_META.map((s) => (
                            <option key={s.value} value={s.value}>
                              {s.value}
                            </option>
                          ))}
                        </select>

                        <div className="relative w-52">
                          <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-fg-faint" />
                          <Input
                            value={compareSearch}
                            onChange={(e) => setCompareSearch(e.target.value)}
                            aria-label={copy('按编号或标题搜索用例', '按編號或標題搜尋案例', 'Search cases by key or title')}
                            placeholder={evalText('搜索用例…')}
                            className="pl-8 text-[12px]"
                          />
                        </div>
                      </div>
                    </div>

                    {/* Table Body */}
                    {compareLoading ? (
                      <div className="space-y-2 p-5">
                        {Array.from({ length: 6 }).map((_, i) => (
                          <Skeleton key={i} className="h-11 w-full rounded-[8px]" />
                        ))}
                      </div>
                    ) : compareError ? (
                      <div role="alert" className="p-5 text-[12.5px] text-danger">{compareError}</div>
                    ) : caseCompareFilter === 'diff_membership' && comparison ? (
                      <EvalMembershipCases
                        key={JSON.stringify([comparison.baseline_run_id, comparison.candidate_run_id])}
                        comparison={comparison}
                      />
                    ) : displayedCompareRows.length === 0 ? (
                      <EmptyState
                        icon={<Activity className="h-4 w-4" />}
                        title={canResetComparison
                          ? copy('没有匹配的用例', '沒有符合的案例', 'No matching cases')
                          : samples.state === 'sampled' && baselineRun && baselineRun.id !== candidateRun?.id
                            ? copy('没有共同用例', '沒有共同案例', 'No cases in common')
                            : copy('暂无用例记录', '暫無案例記錄', 'No case records')}
                        action={canResetComparison ? (
                          <Button variant="secondary" onClick={() => {
                            setCompareSearch('');
                            setCompareSuiteFilter('');
                            setCaseCompareFilter('all');
                          }}>{copy('清空筛选', '清除篩選', 'Clear filters')}</Button>
                        ) : undefined}
                      />
                    ) : (
                      <div className="overflow-x-auto">
                        <table className="w-full border-collapse text-left text-[12.5px]">
                          <thead>
                            <tr className="border-b border-line bg-control/45 text-[11px] font-semibold text-fg-faint">
                              <th className="px-4 py-2.5">{evalText('用例')}</th>
                              <th className="px-3 py-2.5">{evalText('套件')}</th>
                              <th className="px-3 py-2.5">{evalText('状态')}</th>
                              {comparison?.baseline_run_id && <th className="px-3 py-2.5">{evalText('基准 Run A')}</th>}
                              <th className="px-3 py-2.5">{evalText('对比 Run B')}</th>
                              <th className="px-3 py-2.5">{evalText('Judge 分')}</th>
                              <th className="px-3 py-2.5 text-right">{evalText('耗时 / 费用')}</th>
                              <th className="px-4 py-2.5 text-right">{evalText('复核')}</th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-line/70">
                            {displayedCompareRows.map((row) => {
                              const stMeta = getCaseStatusBadge(row.status, row.candidate.trials);
                              const title = row.title || casesByKey[row.case_key]?.title || '';
                              const review = reviewsByCase[row.case_key];
                              const judgeDelta = row.baseline?.trials && row.candidate.trials
                                ? formatDeltaNumber(row.judge_score_delta, '', 2) : null;
                              return (
                                <tr
                                  key={row.case_key}
                                  tabIndex={0}
                                  onClick={() => setDrawerCaseKey(row.case_key)}
                                  onKeyDown={(e) => {
                                    if (e.key === 'Enter' || e.key === ' ') {
                                      e.preventDefault();
                                      setDrawerCaseKey(row.case_key);
                                    }
                                  }}
                                  className="transition-colors hover:bg-hover/70 focus-visible:bg-hover/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/50 cursor-pointer"
                                >
                                  <td className="max-w-[320px] px-4 py-3">
                                    <div className="truncate font-mono text-[12px] font-semibold text-fg">
                                      {row.case_key}
                                    </div>
                                    {title && (
                                      <div className="mt-0.5 truncate text-[11.5px] text-fg-muted">
                                        {title}
                                      </div>
                                    )}
                                  </td>
                                  <td className="px-3 py-3 whitespace-nowrap">
                                    <Badge tone="neutral">{row.suite || '—'}</Badge>
                                  </td>
                                  <td className="px-3 py-3 whitespace-nowrap">
                                    <Badge tone={stMeta.tone}>{stMeta.label}</Badge>
                                  </td>
                                  {comparison?.baseline_run_id && (
                                    <td className="px-3 py-3 font-mono text-[11.5px] whitespace-nowrap tabular-nums">
                                      {row.baseline ? (
                                        <>
                                          <span className="font-semibold text-fg">
                                            {row.baseline.passed_count}/{row.baseline.trials}
                                          </span>
                                          {(row.baseline.skipped_budget_count ?? 0) > 0 && (
                                            <span
                                              title={evalText('熔断跳过')}
                                              className="ml-1 rounded-[5px] border border-warn/35 bg-warn/10 px-1 py-0.5 text-[10px] font-medium text-warn"
                                            >
                                              +{row.baseline.skipped_budget_count} {evalText('跳过')}
                                            </span>
                                          )}
                                          <span className="ml-1.5 text-fg-faint">
                                            @{formatPct(perSample(row.baseline.pass_at_k, row.baseline.trials), 0)} / ^
                                            {formatPct(perSample(row.baseline.pass_pow_k, row.baseline.trials), 0)}
                                          </span>
                                        </>
                                      ) : (
                                        <span className="text-fg-faint">—</span>
                                      )}
                                    </td>
                                  )}
                                  <td className="px-3 py-3 font-mono text-[11.5px] whitespace-nowrap tabular-nums">
                                    <span className="font-semibold text-fg">
                                      {row.candidate.passed_count}/{row.candidate.trials}
                                    </span>
                                    {(row.candidate.skipped_budget_count ?? 0) > 0 && (
                                      <span
                                        title={evalText('熔断跳过')}
                                        className="ml-1 rounded-[5px] border border-warn/35 bg-warn/10 px-1 py-0.5 text-[10px] font-medium text-warn"
                                      >
                                        +{row.candidate.skipped_budget_count} {evalText('跳过')}
                                      </span>
                                    )}
                                    <span className="ml-1.5 text-fg-faint">
                                      @{formatPct(perSample(row.candidate.pass_at_k, row.candidate.trials), 0)} / ^
                                      {formatPct(perSample(row.candidate.pass_pow_k, row.candidate.trials), 0)}
                                    </span>
                                  </td>
                                  <td className="px-3 py-3 font-mono text-[12px] whitespace-nowrap tabular-nums">
                                    <span>
                                      {row.candidate.trials > 0 && row.candidate.avg_judge_score != null
                                        ? row.candidate.avg_judge_score.toFixed(2)
                                        : '—'}
                                    </span>
                                    {judgeDelta && (
                                      <span className={`ml-1.5 text-[11px] ${judgeDelta.cls}`}>
                                        ({judgeDelta.text})
                                      </span>
                                    )}
                                  </td>
                                  <td className="px-3 py-3 text-right font-mono text-[11.5px] whitespace-nowrap text-fg-muted tabular-nums">
                                    <div>{formatLatency(perSample(row.candidate.avg_latency_ms, row.candidate.trials))}</div>
                                    <div className="text-[10.5px] text-fg-faint">
                                      {evalCost(row.candidate.total_cost_cny, row.candidate.has_unpriced_cost)}
                                    </div>
                                  </td>
                                  <td className="px-4 py-3 text-right whitespace-nowrap">
                                    {review ? (
                                      (() => {
                                        const vMeta = getReviewVerdictMeta(review.verdict);
                                        return <Badge tone={vMeta.tone}>{vMeta.label}</Badge>;
                                      })()
                                    ) : (
                                      <span className="inline-flex items-center gap-1 text-[11.5px] text-fg-faint">
                                        <span>{evalText('详情')}</span>
                                        <ArrowUpRight className="h-3 w-3" />
                                      </span>
                                    )}
                                  </td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </section>
                  )}
                </>
              )}
            </div>
          )}

          {/* ================================================================
              TAB 3: 评测集管理 (Datasets)
              ================================================================ */}
          {activeTab === 'datasets' && (
            <section className="overflow-hidden rounded-[16px] border border-line bg-panel shadow-lm-sm">
              {/* Top Controls */}
              <div className="space-y-3 border-b border-line px-4 py-4 sm:px-5">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Chip
                      active={datasetSuiteFilter === ''}
                      onClick={() => setDatasetSuiteFilter('')}
                    >
                      全部 ({cases.filter((c) => !c.is_archived).length})
                    </Chip>
                    {SUITE_META.map((s) => {
                      const totalInSuite = cases.filter(
                        (c) => !c.is_archived && c.suite === s.value,
                      ).length;
                      return (
                        <Chip
                          key={s.value}
                          active={datasetSuiteFilter === s.value}
                          onClick={() => setDatasetSuiteFilter(s.value)}
                        >
                          {s.value} ({totalInSuite})
                        </Chip>
                      );
                    })}
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      variant="secondary"
                      size="sm"
                      loading={syncingGit}
                      icon={<RefreshCw className="h-3.5 w-3.5" />}
                      onClick={() => void handleSyncGit()}
                    >
                      同步 Git YAML
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      loading={exportingYaml}
                      icon={<Download className="h-3.5 w-3.5" />}
                      onClick={() =>
                        void handleExportYaml(
                          datasetSuiteFilter ? { suite: datasetSuiteFilter } : undefined,
                        )
                      }
                    >
                      导出 YAML
                    </Button>
                    <Button
                      variant="primary"
                      size="sm"
                      icon={<Plus className="h-3.5 w-3.5" />}
                      onClick={() => setCaseModal({ open: true, mode: 'create', item: null })}
                    >
                      新建用例
                    </Button>
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2.5">
                  <select
                    aria-label="按来源筛选"
                    value={datasetSourceFilter}
                    onChange={(e) => setDatasetSourceFilter(e.target.value)}
                    className={SELECT_CLS}
                  >
                    <option value="">全部来源</option>
                    <option value="git_yaml">Git 基线 (只读)</option>
                    <option value="prod_audit">线上回流</option>
                    <option value="manual">手动创建</option>
                  </select>

                  <div className="relative min-w-[220px] flex-1 max-w-sm">
                    <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-fg-faint" />
                    <Input
                      value={datasetSearch}
                      onChange={(e) => setDatasetSearch(e.target.value)}
                      placeholder="搜索 case_key、标题、标签…"
                      className="pl-8 text-[12px]"
                    />
                  </div>
                </div>
              </div>

              {/* Cases Table */}
              {casesLoading && cases.length === 0 ? (
                <div className="space-y-2 p-5">
                  {Array.from({ length: 6 }).map((_, i) => (
                    <Skeleton key={i} className="h-12 w-full rounded-[8px]" />
                  ))}
                </div>
              ) : casesError && cases.length === 0 ? (
                <div className="p-5 text-[12.5px] text-danger">{casesError}</div>
              ) : filteredDatasetCases.length === 0 ? (
                <div>
                  <EmptyState
                    icon={<Database className="h-5 w-5" />}
                    title={emptyDataset.title}
                    description={emptyDataset.description}
                  />
                  {emptyDataset.reset && (
                    <button className="mx-auto block pb-4 text-sm text-accent" onClick={() => {
                      setDatasetSearch(''); setDatasetSourceFilter(''); setDatasetSuiteFilter('');
                    }}>{emptyDataset.reset}</button>
                  )}
                </div>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full border-collapse text-left text-[12.5px]">
                    <thead>
                      <tr className="border-b border-line bg-control/45 text-[11px] font-semibold text-fg-faint">
                        <th className="w-16 px-4 py-2.5">启用</th>
                        <th className="px-3 py-2.5">用例标识与标题</th>
                        <th className="px-3 py-2.5">套件</th>
                        <th className="px-3 py-2.5">等级</th>
                        <th className="px-3 py-2.5">来源</th>
                        <th className="px-3 py-2.5">最近通过率</th>
                        <th className="px-4 py-2.5 text-right">操作</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-line/70">
                      {filteredDatasetCases.map((item) => {
                        const isGit = item.source === 'git_yaml';
                        const srcMeta = getSourceLabel(item.source);
                        const toggling = togglingCaseIds.has(item.id);
                        return (
                          <tr
                            key={item.id}
                            id={`eval-case-row-${item.id}`}
                            className={`transition-colors hover:bg-hover/65 ${
                              highlightedCaseId === item.id
                                ? 'bg-accent-soft/45 ring-1 ring-inset ring-accent/40'
                                : ''
                            } ${item.is_active ? '' : 'opacity-65'}`}
                          >
                            <td className="px-4 py-3">
                              <Switch
                                size="sm"
                                checked={item.is_active}
                                disabled={toggling}
                                ariaLabel={`切换启用 ${item.case_key}`}
                                onChange={(next) => void handleToggleCaseActive(item, next)}
                              />
                            </td>
                            <td className="max-w-[380px] px-3 py-3">
                              <div className="flex items-center gap-1.5">
                                <span className="truncate font-mono text-[12px] font-semibold text-fg">
                                  {item.case_key}
                                </span>
                                {isGit && item.ui_active_override !== null && (
                                  <Badge tone="warn">覆盖开关</Badge>
                                )}
                              </div>
                              <div className="mt-0.5 truncate text-[12px] text-fg-muted">
                                {item.title}
                              </div>
                              {item.tags.length > 0 && (
                                <div className="mt-1 flex flex-wrap gap-1">
                                  {item.tags.slice(0, 4).map((tg) => (
                                    <span
                                      key={tg}
                                      className="rounded-[4px] bg-control px-1.5 py-0.5 text-[10px] text-fg-faint"
                                    >
                                      {tg}
                                    </span>
                                  ))}
                                </div>
                              )}
                            </td>
                            <td className="px-3 py-3 whitespace-nowrap">
                              <Badge tone="neutral">{item.suite}</Badge>
                            </td>
                            <td className="px-3 py-3 whitespace-nowrap">
                              <Badge
                                tone={
                                  item.severity === 'critical'
                                    ? 'danger'
                                    : item.severity === 'high'
                                      ? 'warn'
                                      : 'neutral'
                                }
                              >
                                {item.severity}
                              </Badge>
                            </td>
                            <td className="px-3 py-3 whitespace-nowrap">
                              <Badge tone={srcMeta.tone}>{srcMeta.label}</Badge>
                            </td>
                            <td className="px-3 py-3 font-mono text-[12px] whitespace-nowrap tabular-nums">
                              {item.last_pass_rate != null ? (
                                <span
                                  className={
                                    item.last_pass_rate >= 1
                                      ? 'text-ok'
                                      : item.last_pass_rate > 0
                                        ? 'text-warn'
                                        : 'text-danger'
                                  }
                                >
                                  {formatPct(item.last_pass_rate, 0)}
                                </span>
                              ) : (
                                <span className="text-fg-faint">—</span>
                              )}
                            </td>
                            <td className="px-4 py-3 text-right whitespace-nowrap">
                              <div className="inline-flex items-center gap-1">
                                {isGit ? (
                                  <>
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      icon={<Eye className="h-3.5 w-3.5" />}
                                      onClick={() =>
                                        setCaseModal({ open: true, mode: 'view', item })
                                      }
                                    >
                                      查看
                                    </Button>
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      icon={<Copy className="h-3.5 w-3.5" />}
                                      onClick={() => void handleCloneCase(item)}
                                    >
                                      复制为自定义
                                    </Button>
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      icon={<Download className="h-3.5 w-3.5" />}
                                      onClick={() => void handleExportYaml({ case_ids: [item.id] })}
                                    >
                                      导出
                                    </Button>
                                  </>
                                ) : (
                                  <>
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      icon={<Edit3 className="h-3.5 w-3.5" />}
                                      onClick={() =>
                                        setCaseModal({ open: true, mode: 'edit', item })
                                      }
                                    >
                                      编辑
                                    </Button>
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      icon={<Download className="h-3.5 w-3.5" />}
                                      onClick={() => void handleExportYaml({ case_ids: [item.id] })}
                                    >
                                      导出
                                    </Button>
                                    <Button
                                      variant="ghost"
                                      size="sm"
                                      icon={<Trash2 className="h-3.5 w-3.5 text-danger" />}
                                      onClick={() => setConfirmDeleteCase(item)}
                                      className="text-danger hover:bg-danger/10 hover:text-danger"
                                    >
                                      删除
                                    </Button>
                                  </>
                                )}
                              </div>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          )}
        </div>
      </main>

      {/* Launch Eval Modal */}
      <LaunchEvalModal
        open={launchModalOpen}
        onClose={() => setLaunchModalOpen(false)}
        liveVersion={liveVersion}
        liveSpecHash={liveSpecHash}
        runs={runs}
        evalSettings={evalSettings}
        suiteCounts={suiteCounts}
        activeRun={activeRun}
        onLaunched={(created) => {
          setActiveRun(created);
          setRuns((prev) => [created, ...prev]);
          if (!baselineUserChosenRef.current && created.baseline_run_id) {
            setBaselineRunId(created.baseline_run_id);
          }
          setCandidateRunId(created.id);
          setCompareRefreshTick((n) => n + 1);
          setActiveTab('runs');
          syncAdminEvalsQuery('runs', { run: created.id });
        }}
        onConflictRefresh={() => void loadEvalRuns()}
        onOpenEvalSettings={() => openSettingsModal(true, 'eval')}
        onGoToActiveRun={() => handleTabChange('runs')}
      />

      {/* Case Create / Edit / View Modal */}
      <EvalCaseEditorModal
        open={caseModal.open}
        mode={caseModal.mode}
        initialCase={caseModal.item}
        onClose={() => setCaseModal((prev) => ({ ...prev, open: false }))}
        onSaved={(saved) => {
          setCases((prev) => {
            const exists = prev.some((c) => c.id === saved.id);
            return exists
              ? prev.map((c) => (c.id === saved.id ? mergeEvalCaseUpdate(c, saved) : c))
              : [saved, ...prev];
          });
        }}
      />

      {/* Delete Case Confirmation */}
      <ConfirmDialogModal
        open={Boolean(confirmDeleteCase)}
        title="删除评测用例"
        description={`确定删除自定义评测用例「${confirmDeleteCase?.case_key ?? ''}」吗？历史评测运行中的试跑快照不会被删除。`}
        confirmLabel="确认删除"
        cancelLabel="取消"
        onCancel={() => setConfirmDeleteCase(null)}
        onConfirm={() => void handleConfirmDeleteCase()}
      />

      {/* Side-by-side Multi-Trial Compare Drawer */}
      <EvalCompareDrawer
        open={Boolean(drawerCaseKey)}
        caseKey={drawerCaseKey}
        caseTitle={
          drawerCaseKey
            ? drawerComparisonItem?.title || casesByKey[drawerCaseKey]?.title
            : undefined
        }
        suite={
          drawerCaseKey
            ? drawerComparisonItem?.suite || casesByKey[drawerCaseKey]?.suite
            : undefined
        }
        severity={
          drawerCaseKey
            ? drawerComparisonItem?.severity || casesByKey[drawerCaseKey]?.severity
            : undefined
        }
        comparisonItem={drawerComparisonItem}
        baselineRunId={baselineRunId || null}
        baselineRunLabel={
          baselineRun ? `${baselineRun.name} (${baselineRun.spec_version_tag || baselineRun.candidate_model_spec})` : '基准 Run A'
        }
        candidateRunId={candidateRunId || null}
        candidateRunLabel={
          candidateRun ? `${candidateRun.name} (${candidateRun.spec_version_tag || candidateRun.candidate_model_spec})` : '对比 Run B'
        }
        onClose={() => setDrawerCaseKey(null)}
        onReviewSaved={(rv) => {
          setReviewsByCase((prev) => ({ ...prev, [rv.case_key]: rv }));
        }}
      />
    </div>
  );
}

export default AdminEvalsPage;
