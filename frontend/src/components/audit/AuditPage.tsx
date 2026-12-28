import { useCopy } from '@/lib/localeText';
import { labelFor } from '@/lib/auditLabels';
import { aggregateChargeText, chargeText } from './auditFormat';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  AlertCircle,
  ArrowLeft,
  ArrowUpRight,
  BarChart3,
  Calendar,
  ChevronLeft,
  ChevronRight,
  Coins,
  Copy,
  Cpu,
  Download,
  Film,
  FilterX,
  FolderOpen,
  Globe,
  RefreshCw,
  Search,
  Sparkles,
  User,
  Users,
  X,
} from 'lucide-react';
import { TopNavBar } from '@/components/common/TopNavBar';
import {
  Avatar,
  Badge,
  Button,
  EmptyState,
  Input,
  SegmentedControl,
  type SegmentedOption,
  Skeleton,
} from '@/components/ui';
import {
  type AuditDailyTrendPoint,
  type AuditFiltersResponse,
  type AuditLogItem,
  type AuditLogsPageResponse,
  type AuditQueryParams,
  type AuditRankingItem,
  type AuditScope,
  type AuditSummaryResponse,
  exportAuditCsvApi,
  fetchAuditFiltersApi,
  fetchAuditLogsApi,
  fetchAuditSummaryApi,
} from '@/lib/api';
import { useAuthStore } from '@/store/useAuthStore';
import { useNavigationStore } from '@/store/useNavigationStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { AuditDetailDrawer } from './AuditDetailDrawer';
import {
  buildUsageSummaryPills,
  formatAuditTimeFull,
  formatAuditTimeShort,
  formatCompactNumber,
  formatCostCny,
  formatDurationSec,
  formatInt,
  formatLatency,
  getCategoryMeta,
  getCostBasisMeta,
  getLogActorName,
  getLogCanvasTitle,
  getLogFolderName,
  getRankingCalls,
  getRankingCost,
  getRankingFilterId,
  getRankingLabel,
  getStatusMeta,
  getTrendBucketValue,
  normalizeRatePercent,
  normalizeStringOption,
  TREND_BUCKETS,
} from './auditFormat';

type TimePreset = 'today' | '7d' | '30d' | 'all' | 'custom';
type TrendMetric = 'cost' | 'calls';
type RankingTab = 'model' | 'canvas' | 'user';

const PAGE_SIZE = 20;

const TIME_PRESET_OPTIONS: readonly SegmentedOption<TimePreset>[] = [
  { value: 'today', get label() { return labelFor("今日"); } },
  { value: '7d', get label() { return labelFor("近 7 天"); } },
  { value: '30d', get label() { return labelFor("近 30 天"); } },
  { value: 'all', get label() { return labelFor("全部"); } },
  { value: 'custom', get label() { return labelFor("自定义"); } },
];

const CATEGORY_FILTER_OPTIONS = [
  { value: 'agent_chat', get label() { return labelFor("Agent 对话"); } },
  { value: 'text_gen', get label() { return labelFor("文本生成"); } },
  { value: 'vlm', get label() { return labelFor("视觉理解"); } },
  { value: 'polish', get label() { return labelFor("提示词润色"); } },
  { value: 'image', get label() { return labelFor("生图"); } },
  { value: 'video', get label() { return labelFor("生视频"); } },
  { value: 'audio', get label() { return labelFor("音频生成"); } },
  { value: 'asr', get label() { return labelFor("语音识别"); } },
  { value: 'web_search', get label() { return labelFor("联网搜索"); } },
  { value: 'mcp_tool', get label() { return labelFor("外部连接器"); } },
];

const STATUS_FILTER_OPTIONS = [
  { value: 'success', get label() { return labelFor("成功"); } },
  { value: 'failed', get label() { return labelFor("失败"); } },
  { value: 'running', get label() { return labelFor("进行中"); } },
  { value: 'cancelled', get label() { return labelFor("已取消"); } },
];

const SELECT_CLS =
  'h-8 rounded-[10px] border border-line bg-control/65 px-2.5 pr-7 text-[12px] text-fg outline-none transition-[border-color,background-color,box-shadow] duration-150 hover:border-line-strong focus:border-accent/65 focus:bg-panel focus:ring-2 focus:ring-accent-ring cursor-pointer';

const CN_OFFSET_MS = 8 * 60 * 60 * 1000;

/**
 * Format a YYYY-MM-DD date string in Asia/Shanghai (UTC+8) to align 1-to-1 with
 * backend `_CN_TZ` daily trend buckets and inclusive date parsing.
 */
function toShanghaiDateString(nowMs = Date.now(), offsetDays = 0): string {
  const shifted = new Date(nowMs + CN_OFFSET_MS + offsetDays * 86_400_000);
  const yyyy = shifted.getUTCFullYear();
  const mm = String(shifted.getUTCMonth() + 1).padStart(2, '0');
  const dd = String(shifted.getUTCDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

function resolveTimeRange(
  preset: TimePreset,
  customStart: string,
  customEnd: string,
  nowMs: number,
): { start_at?: string; end_at?: string } {
  if (preset === 'all') return {};
  if (preset === 'today') {
    const today = toShanghaiDateString(nowMs, 0);
    return { start_at: today, end_at: today };
  }
  if (preset === '7d') {
    return {
      start_at: toShanghaiDateString(nowMs, -6),
      end_at: toShanghaiDateString(nowMs, 0),
    };
  }
  if (preset === '30d') {
    return {
      start_at: toShanghaiDateString(nowMs, -29),
      end_at: toShanghaiDateString(nowMs, 0),
    };
  }
  const out: { start_at?: string; end_at?: string } = {};
  if (customStart) out.start_at = customStart;
  if (customEnd) out.end_at = customEnd;
  return out;
}

function formatAxisTick(val: number, metric: TrendMetric): string {
  if (metric === 'calls') {
    if (val <= 0) return '0';
    return val >= 1000 ? formatCompactNumber(val) : `${Math.round(val)}`;
  }
  if (val <= 0) return '¥0';
  if (val >= 100) return `¥${Math.round(val)}`;
  if (val >= 1) return `¥${val.toFixed(1)}`;
  if (val >= 0.01) return `¥${val.toFixed(2)}`;
  return `¥${val.toFixed(4)}`;
}

/* ==========================================================================
   Compact Pure-Flex Stacked Daily Trend Chart (No external chart libs)
   ========================================================================== */
function DailyTrendPanel({
  points,
  loading,
  error,
  metric,
  onMetricChange,
}: {
  points: AuditDailyTrendPoint[];
  loading: boolean;
  error?: string;
  metric: TrendMetric;
  onMetricChange: (next: TrendMetric) => void;
}) {
  const [hoveredIdx, setHoveredIdx] = useState<number | null>(null);

  useEffect(() => {
    setHoveredIdx(null);
  }, [points]);

  const maxVal = useMemo(() => {
    let m = 0;
    for (const pt of points) {
      const v = metric === 'cost' ? Number(pt.total_cost_cny || 0) : Number(pt.total_calls || 0);
      if (v > m) m = v;
    }
    return m;
  }, [points, metric]);

  const yTicks = useMemo(() => {
    if (metric === 'calls' && maxVal > 0 && maxVal < 2) {
      return [
        { ratio: 1, label: formatAxisTick(maxVal, metric) },
        { ratio: 0.5, label: '' },
        { ratio: 0, label: '0' },
      ];
    }
    return [1, 0.5, 0].map((ratio) => ({
      ratio,
      label: formatAxisTick(maxVal * ratio, metric),
    }));
  }, [maxVal, metric]);

  const xLabelStep = useMemo(() => {
    if (points.length <= 8) return 1;
    return Math.ceil(points.length / 7);
  }, [points.length]);

  const hoveredPoint = hoveredIdx !== null ? points[hoveredIdx] ?? null : null;
  const hoveredPct =
    hoveredIdx !== null ? ((hoveredIdx + 0.5) / Math.max(1, points.length)) * 100 : 50;
  const tooltipAlign: 'left' | 'center' | 'right' =
    hoveredPct < 28 ? 'left' : hoveredPct > 72 ? 'right' : 'center';

  return (
    <section className="flex flex-col rounded-[16px] border border-line bg-panel p-4 shadow-lm-sm sm:p-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-[14px] font-semibold text-fg">{labelFor("每日消耗与调用趋势")}</h2>

        <SegmentedControl<TrendMetric>
          size="sm"
          value={metric}
          onChange={onMetricChange}
          options={[
            { value: 'cost', label: labelFor("费用 ¥") },
            { value: 'calls', label: labelFor("次数") },
          ]}
        />
      </div>

      {/* Category Legend */}
      <div className="mt-3 flex flex-wrap items-center gap-x-3.5 gap-y-1 text-[11px] text-fg-muted">
        {TREND_BUCKETS.map((b) => (
          <span key={b.key} className="inline-flex items-center gap-1.5">
            <span
              className="h-2 w-2 rounded-[3px]"
              style={{ backgroundColor: b.colorVar }}
            />
            <span>{b.label}</span>
          </span>
        ))}
      </div>

      {/* Chart Plot Area */}
      <div className="relative mt-4 flex-1">
        {loading && points.length === 0 ? (
          <div className="flex h-[188px] items-end gap-2 pt-6">
            {['h-16', 'h-24', 'h-14', 'h-32', 'h-20', 'h-28', 'h-36', 'h-24', 'h-18', 'h-28'].map(
              (hCls, idx) => (
                <Skeleton key={idx} className={`flex-1 ${hCls} rounded-t-[5px]`} />
              ),
            )}
          </div>
        ) : error && points.length === 0 ? (
          <div className="flex h-[188px] flex-col items-center justify-center rounded-[12px] border border-danger/30 bg-danger/5 px-4 text-center text-[12px] text-danger">
            <AlertCircle className="mb-1.5 h-5 w-5 opacity-80" />
            <span>{labelFor("趋势统计加载失败")}</span>
          </div>
        ) : points.length === 0 ? (
          <div className="flex h-[188px] flex-col items-center justify-center rounded-[12px] border border-dashed border-line bg-control/30 text-[12px] text-fg-faint">
            <BarChart3 className="mb-1.5 h-5 w-5 opacity-55" />
            <span>{labelFor("当前时间范围内暂无调用记录")}</span>
          </div>
        ) : (
          <div
            className="relative flex h-[196px] flex-col"
            onMouseLeave={() => setHoveredIdx(null)}
          >
            {/* Hover Floating Tooltip */}
            {hoveredPoint && hoveredIdx !== null && (
              <div
                style={tooltipAlign === 'center' ? { left: `${hoveredPct}%` } : undefined}
                className={`pointer-events-none absolute -top-1 z-20 w-48 rounded-[12px] border border-line-strong bg-elevated/96 p-2.5 text-[11.5px] shadow-lm-md backdrop-blur-xl ${
                  tooltipAlign === 'left'
                    ? 'left-0'
                    : tooltipAlign === 'right'
                      ? 'right-0'
                      : '-translate-x-1/2'
                }`}
              >
                <div className="flex items-center justify-between gap-2 border-b border-line pb-1.5">
                  <span className="font-mono font-semibold text-fg">{hoveredPoint.date}</span>
                  <span className="font-mono text-fg-muted tabular-nums">
                    {formatInt(hoveredPoint.total_calls)} {labelFor("次")}
                  </span>
                </div>
                <div className="mt-1.5 flex items-center justify-between text-[12px]">
                  <span className="text-fg-faint">{labelFor("当日费用")}</span>
                  <span className="font-mono font-semibold text-fg tabular-nums">
                    {aggregateChargeText(hoveredPoint.total_cost_cny, !!hoveredPoint.unsettled_calls)}
                  </span>
                </div>
                {hoveredPoint.by_category && (
                  <div className="mt-1.5 space-y-0.5 border-t border-line/70 pt-1.5">
                    {TREND_BUCKETS.map((b) => {
                      const val = getTrendBucketValue(hoveredPoint.by_category?.[b.key], metric);
                      if (val <= 0) return null;
                      return (
                        <div key={b.key} className="flex items-center justify-between gap-2 text-[11px]">
                          <span className="inline-flex items-center gap-1.5 text-fg-muted">
                            <span
                              className="h-1.5 w-1.5 rounded-full"
                              style={{ backgroundColor: b.colorVar }}
                            />
                            {b.label}
                          </span>
                          <span className="font-mono text-fg tabular-nums">
                            {metric === 'cost' ? formatCostCny(val) : `${formatInt(val)} ${labelFor("次")}`}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}

            {/* Plot Grid + Bars */}
            <div className="relative flex min-h-0 flex-1 pl-14">
              {/* Y-Axis Labels & Horizontal Guidelines */}
              <div className="pointer-events-none absolute inset-y-0 right-0 left-0 flex flex-col justify-between">
                {yTicks.map((tick) => (
                  <div key={tick.ratio} className="flex items-center gap-2">
                    <span className="w-12 shrink-0 text-right font-mono text-[10px] text-fg-faint tabular-nums">
                      {tick.label}
                    </span>
                    <div
                      className={`h-px flex-1 ${
                        tick.ratio === 0 ? 'bg-line-strong/80' : 'border-t border-dashed border-line'
                      }`}
                    />
                  </div>
                ))}
              </div>

              {/* Stacked Bar Columns */}
              <div className="relative z-10 flex h-full w-full items-end gap-[3px] pt-2 pb-[1px] sm:gap-1.5">
                {points.map((pt, idx) => {
                  const totalVal =
                    metric === 'cost'
                      ? Number(pt.total_cost_cny || 0)
                      : Number(pt.total_calls || 0);
                  const heightPct = maxVal > 0 ? Math.max(0, (totalVal / maxVal) * 100) : 0;
                  const isHovered = hoveredIdx === idx;

                  const segments = TREND_BUCKETS.map((b) => ({
                    key: b.key,
                    colorVar: b.colorVar,
                    val: getTrendBucketValue(pt.by_category?.[b.key], metric),
                  })).filter((s) => s.val > 0);
                  const segSum = segments.reduce((acc, s) => acc + s.val, 0);

                  return (
                    <div
                      key={pt.date}
                      onMouseEnter={() => setHoveredIdx(idx)}
                      className="group relative flex h-full min-w-0 flex-1 flex-col items-center justify-end"
                    >
                      <div
                        className={`pointer-events-none absolute inset-y-0 inset-x-0 rounded-[6px] transition-colors ${
                          isHovered ? 'bg-hover' : ''
                        }`}
                      />
                      <div
                        style={{
                          height: totalVal > 0 ? `${Math.max(3, heightPct)}%` : '2px',
                        }}
                        className={`relative z-10 flex w-full max-w-[26px] flex-col-reverse overflow-hidden rounded-t-[5px] transition-all duration-200 ${
                          totalVal <= 0
                            ? 'bg-line'
                            : isHovered
                              ? 'brightness-105'
                              : 'opacity-92'
                        }`}
                      >
                        {totalVal > 0 && segSum > 0 ? (
                          segments.map((seg) => (
                            <div
                              key={seg.key}
                              style={{
                                height: `${(seg.val / segSum) * 100}%`,
                                backgroundColor: seg.colorVar,
                              }}
                              className="w-full"
                            />
                          ))
                        ) : totalVal > 0 ? (
                          <div
                            className="h-full w-full"
                            style={{
                              backgroundColor:
                                metric === 'cost' ? 'var(--lm-mod-text)' : 'var(--lm-accent)',
                            }}
                          />
                        ) : null}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>

            {/* X-Axis Date Ticks */}
            <div className="mt-1.5 flex items-center pl-14">
              {points.map((pt, idx) => {
                const showTick =
                  idx === 0 || idx === points.length - 1 || idx % xLabelStep === 0;
                return (
                  <div
                    key={pt.date}
                    className="min-w-0 flex-1 text-center font-mono text-[10px] text-fg-faint tabular-nums"
                  >
                    {showTick ? pt.date.slice(5) : ''}
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </section>
  );
}

/* ==========================================================================
   Top 5 Consumption Rankings Panel
   ========================================================================== */
function TopRankingsPanel({
  scope,
  rankings,
  loading,
  error,
  activeModelFilter,
  activeCanvasFilter,
  activeUserFilter,
  onPickModel,
  onPickCanvas,
  onPickUser,
}: {
  scope: AuditScope;
  rankings?: AuditSummaryResponse['rankings'];
  loading: boolean;
  error?: string;
  activeModelFilter: string;
  activeCanvasFilter: string;
  activeUserFilter: string;
  onPickModel: (modelId: string) => void;
  onPickCanvas: (canvasId: string) => void;
  onPickUser: (userId: string) => void;
}) {
  const [tab, setTab] = useState<RankingTab>('model');
  const showUserTab = scope === 'team' || scope === 'global';

  useEffect(() => {
    if (!showUserTab && tab === 'user') {
      setTab('model');
    }
  }, [showUserTab, tab]);

  const tabOptions = (() => {
    const opts: SegmentedOption<RankingTab>[] = [
      { value: 'model', label: labelFor("按模型") },
      { value: 'canvas', label: labelFor("按画布") },
    ];
    if (showUserTab) {
      opts.push({ value: 'user', label: labelFor("按用户") });
    }
    return opts;
  })();

  const items: AuditRankingItem[] = useMemo(() => {
    const raw =
      tab === 'model'
        ? rankings?.by_model
        : tab === 'canvas'
          ? rankings?.by_canvas
          : rankings?.by_user;
    return (raw ?? []).slice(0, 5);
  }, [rankings, tab]);

  const maxCost = useMemo(() => {
    return items.reduce((acc, it) => Math.max(acc, getRankingCost(it)), 0);
  }, [items]);

  return (
    <section className="flex flex-col rounded-[16px] border border-line bg-panel p-4 shadow-lm-sm sm:p-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-[14px] font-semibold text-fg">{labelFor("消耗排行 Top 5")}</h2>

        <SegmentedControl<RankingTab>
          size="sm"
          value={tab}
          onChange={setTab}
          options={tabOptions}
        />
      </div>

      <div className="mt-4 flex-1">
        {loading && items.length === 0 ? (
          <div className="space-y-3">
            {Array.from({ length: 5 }).map((_, idx) => (
              <div key={idx} className="space-y-1.5">
                <Skeleton className="h-4 w-full" />
                <Skeleton className="h-2 w-3/4 rounded-full" />
              </div>
            ))}
          </div>
        ) : error && items.length === 0 ? (
          <div className="flex h-[204px] flex-col items-center justify-center rounded-[12px] border border-danger/30 bg-danger/5 px-4 text-center text-[12px] text-danger">
            <AlertCircle className="mb-1.5 h-5 w-5 opacity-80" />
            <span>{labelFor("排行数据加载失败")}</span>
          </div>
        ) : items.length === 0 ? (
          <div className="flex h-[204px] flex-col items-center justify-center rounded-[12px] border border-dashed border-line bg-control/30 text-[12px] text-fg-faint">
            <Sparkles className="mb-1.5 h-5 w-5 opacity-55" />
            <span>{labelFor("暂无排行数据")}</span>
          </div>
        ) : (
          <div className="space-y-2.5">
            {items.map((item, idx) => {
              const label = getRankingLabel(item, tab);
              const cost = getRankingCost(item);
              const calls = getRankingCalls(item);
              const filterId = getRankingFilterId(item, tab);
              const pct = maxCost > 0 ? Math.max(4, (cost / maxCost) * 100) : 0;

              const isSelected =
                Boolean(filterId) &&
                ((tab === 'model' && activeModelFilter === filterId) ||
                  (tab === 'canvas' && activeCanvasFilter === filterId) ||
                  (tab === 'user' && activeUserFilter === filterId));

              return (
                <button
                  key={`${tab}-${filterId ?? label}-${idx}`}
                  type="button"
                  disabled={!filterId}
                  onClick={() => {
                    if (!filterId) return;
                    if (tab === 'model') onPickModel(isSelected ? '' : filterId);
                    else if (tab === 'canvas') onPickCanvas(isSelected ? '' : filterId);
                    else onPickUser(isSelected ? '' : filterId);
                  }}
                  className={`block w-full rounded-[10px] border px-2.5 py-2 text-left transition-colors ${
                    isSelected
                      ? 'border-accent/40 bg-accent-soft/55'
                      : 'border-transparent hover:border-line hover:bg-hover/70'
                  } ${filterId ? 'cursor-pointer' : 'cursor-default'}`}
                >
                  <div className="flex items-center justify-between gap-2 text-[12px]">
                    <div className="flex min-w-0 items-center gap-2">
                      <span
                        className={`inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-[5px] font-mono text-[10px] font-semibold tabular-nums ${
                          idx === 0
                            ? 'bg-accent-soft text-accent'
                            : 'bg-control text-fg-faint'
                        }`}
                      >
                        {idx + 1}
                      </span>
                      <span
                        title={label}
                        className={`truncate font-medium text-fg ${
                          tab === 'model' ? 'font-mono text-[11.5px]' : ''
                        }`}
                      >
                        {label}
                      </span>
                    </div>

                    <div className="flex shrink-0 items-baseline gap-2 tabular-nums">
                      <span className="font-mono text-[12px] font-semibold text-fg">
                        {aggregateChargeText(cost, !!item.unsettled_calls)}
                      </span>
                      <span className="text-[11px] text-fg-faint">{formatInt(calls)} {labelFor("次")}</span>
                    </div>
                  </div>

                  <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-control">
                    <div
                      style={{
                        width: `${pct}%`,
                        backgroundColor:
                          idx === 0
                            ? 'var(--lm-accent)'
                            : idx === 1
                              ? 'var(--lm-mod-text)'
                              : 'color-mix(in srgb, var(--lm-accent) 55%, var(--lm-fg-faint))',
                      }}
                      className="h-full rounded-full transition-all duration-300"
                    />
                  </div>
                </button>
              );
            })}
          </div>
        )}
      </div>
    </section>
  );
}

/* ==========================================================================
   Main Audit & Usage Center Page (#/audit)
   ========================================================================== */
export function AuditPage() {
  const copy = useCopy();
  const user = useAuthStore((s) => s.user);
  const enterWorkspace = useNavigationStore((s) => s.enterWorkspace);
  const openCanvasInWorkspace = useNavigationStore((s) => s.openCanvasInWorkspace);
  const showToast = useRuntimeStore((s) => s.showToast);

  const isAdmin = Boolean(user?.is_admin);

  // Scope & team state
  const [scope, setScope] = useState<AuditScope>('personal');
  const [selectedTeamId, setSelectedTeamId] = useState<string>('');

  // Time range state (Asia/Shanghai UTC+8 YYYY-MM-DD)
  const [timePreset, setTimePreset] = useState<TimePreset>('7d');
  const [customStart, setCustomStart] = useState<string>(() => toShanghaiDateString(Date.now(), -6));
  const [customEnd, setCustomEnd] = useState<string>(() => toShanghaiDateString(Date.now(), 0));

  // Visual panel toggle
  const [trendMetric, setTrendMetric] = useState<TrendMetric>('cost');

  // Table filter state
  const [searchInput, setSearchInput] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [categoryFilter, setCategoryFilter] = useState('');
  const [modelFilter, setModelFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [costFilter, setCostFilter] = useState('');
  const detailFiltersRef = useRef<HTMLDivElement>(null);
  const [keySourceFilter, setKeySourceFilter] = useState('');
  const [folderFilter, setFolderFilter] = useState('');
  const [runFilter, setRunFilter] = useState('');
  const [canvasFilter, setCanvasFilter] = useState('');
  const [targetUserFilter, setTargetUserFilter] = useState('');
  const [clientIpInput, setClientIpInput] = useState('');
  const [debouncedClientIp, setDebouncedClientIp] = useState('');
  const [page, setPage] = useState(1);

  // Data state (split summary vs logs so paging never refetches summary)
  const [filtersData, setFiltersData] = useState<AuditFiltersResponse | null>(null);
  const [summaryData, setSummaryData] = useState<AuditSummaryResponse | null>(null);
  const [logsData, setLogsData] = useState<AuditLogsPageResponse | null>(null);
  const [summaryLoading, setSummaryLoading] = useState(true);
  const [logsLoading, setLogsLoading] = useState(true);
  const [summaryError, setSummaryError] = useState('');
  const [logsError, setLogsError] = useState('');
  const [exporting, setExporting] = useState(false);
  const [refreshTick, setRefreshTick] = useState(0);

  // Selected detail drawer state
  const [selectedAuditId, setSelectedAuditId] = useState<string | null>(null);

  const summaryReqSeqRef = useRef(0);
  const logsReqSeqRef = useRef(0);
  const filterReqSeqRef = useRef(0);

  const isCustomRangeInvalid =
    timePreset === 'custom' && Boolean(customStart && customEnd && customStart > customEnd);

  const clearScopeBoundData = useCallback(() => {
    setSummaryData(null);
    setLogsData(null);
    setSummaryError('');
    setLogsError('');
    setFiltersData((prev) =>
      prev
        ? {
            ...prev,
            folders: [],
            canvases: [],
            users: [],
          }
        : null,
    );
  }, []);

  // Debounce free-text search & client IP inputs (reset page=1 directly on value change)
  useEffect(() => {
    const trimmed = searchInput.trim();
    if (trimmed === debouncedQuery) return;
    const timer = window.setTimeout(() => {
      setDebouncedQuery(trimmed);
      setPage(1);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [searchInput, debouncedQuery]);

  useEffect(() => {
    const trimmed = clientIpInput.trim();
    if (trimmed === debouncedClientIp) return;
    const timer = window.setTimeout(() => {
      setDebouncedClientIp(trimmed);
      setPage(1);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [clientIpInput, debouncedClientIp]);

  // Refresh facets & audit data whenever team membership or role permissions change
  useEffect(() => {
    const onPermissionsUpdated = () => {
      setRefreshTick((n) => n + 1);
    };
    window.addEventListener('lumen:permissions-updated', onPermissionsUpdated);
    return () => {
      window.removeEventListener('lumen:permissions-updated', onPermissionsUpdated);
    };
  }, []);

  const ownedTeams = useMemo(() => filtersData?.owned_teams ?? [], [filtersData?.owned_teams]);

  // Keep scope valid if user permissions or owned teams change
  useEffect(() => {
    if (scope === 'global' && !isAdmin) {
      clearScopeBoundData();
      setScope('personal');
      setPage(1);
    }
  }, [scope, isAdmin, clearScopeBoundData]);

  useEffect(() => {
    if (scope === 'team') {
      if (ownedTeams.length > 0 && !ownedTeams.some((tm) => tm.id === selectedTeamId)) {
        clearScopeBoundData();
        setSelectedTeamId(ownedTeams[0].id);
        setPage(1);
      } else if (filtersData && ownedTeams.length === 0) {
        clearScopeBoundData();
        setSelectedTeamId('');
        setScope('personal');
        setPage(1);
      }
    }
  }, [scope, ownedTeams, selectedTeamId, filtersData, clearScopeBoundData]);

  // Load filter options whenever scope/team/refresh changes (with 403 deleted-team recovery)
  useEffect(() => {
    const seq = ++filterReqSeqRef.current;
    const controller = new AbortController();
    const effTeamId = scope === 'team' ? selectedTeamId || null : null;
    fetchAuditFiltersApi(scope, effTeamId, { signal: controller.signal })
      .then((res) => {
        if (controller.signal.aborted || seq !== filterReqSeqRef.current) return;
        setFiltersData(res);
        if (scope === 'team' && !selectedTeamId && res.owned_teams.length > 0) {
          setSelectedTeamId(res.owned_teams[0].id);
        }
      })
      .catch(async (err) => {
        if (controller.signal.aborted || seq !== filterReqSeqRef.current) return;
        const status = (err as { status?: number } | null)?.status;
        if (scope === 'team' && status === 403) {
          try {
            const fallback = await fetchAuditFiltersApi('personal', null, {
              signal: controller.signal,
            });
            if (controller.signal.aborted || seq !== filterReqSeqRef.current) return;
            clearScopeBoundData();
            setSelectedAuditId(null);
            setFolderFilter('');
            setCanvasFilter('');
            setTargetUserFilter('');
            setPage(1);
            if (fallback.owned_teams.length > 0) {
              setFiltersData({ ...fallback, folders: [], canvases: [], users: [] });
              setSelectedTeamId(fallback.owned_teams[0].id);
              showToast(labelFor("原团队已不可访问，已切换至其他可用团队"), 'warning');
            } else {
              setFiltersData(fallback);
              setSelectedTeamId('');
              setScope('personal');
              showToast(labelFor("当前团队已无访问权限，已返回个人审计视图"), 'warning');
            }
          } catch {
            if (controller.signal.aborted || seq !== filterReqSeqRef.current) return;
            clearScopeBoundData();
            setSelectedTeamId('');
            setScope('personal');
            setPage(1);
          }
        }
      });
    return () => {
      controller.abort();
    };
  }, [scope, selectedTeamId, refreshTick, clearScopeBoundData, showToast]);

  const activeQueryParams = useMemo<AuditQueryParams>(() => {
    // Depend on refreshTick so midnight rollovers recompute "today" / "7d" / "30d"
    void refreshTick;
    const range = resolveTimeRange(timePreset, customStart, customEnd, Date.now());
    return {
      scope,
      ...(scope === 'team' && selectedTeamId ? { team_id: selectedTeamId } : {}),
      ...range,
      ...(categoryFilter ? { category: categoryFilter } : {}),
      ...(modelFilter ? { model_id: modelFilter } : {}),
      ...(statusFilter ? { status: statusFilter } : {}),
      ...(costFilter ? { cost_basis: costFilter } : {}),
      ...(keySourceFilter ? { key_source: keySourceFilter } : {}),
      ...(folderFilter ? { folder_id: folderFilter } : {}),
      ...(runFilter ? { run_id: runFilter } : {}),
      ...(canvasFilter ? { canvas_id: canvasFilter } : {}),
      ...(scope !== 'personal' && targetUserFilter ? { target_user_id: targetUserFilter } : {}),
      ...(scope === 'global' && debouncedClientIp ? { client_ip: debouncedClientIp } : {}),
      ...(debouncedQuery ? { q: debouncedQuery } : {}),
    };
  }, [
    refreshTick,
    scope,
    selectedTeamId,
    timePreset,
    customStart,
    customEnd,
    categoryFilter,
    modelFilter,
    statusFilter,
    keySourceFilter,
    costFilter,
    folderFilter,
    runFilter,
    canvasFilter,
    targetUserFilter,
    debouncedClientIp,
    debouncedQuery,
  ]);

  // Fetch /audit/summary ONLY when filters/scope/time/refresh change (never on page change)
  useEffect(() => {
    if (isCustomRangeInvalid) {
      setSummaryLoading(false);
      return;
    }
    if (scope === 'team' && !selectedTeamId) {
      return;
    }
    const seq = ++summaryReqSeqRef.current;
    const controller = new AbortController();
    setSummaryData(null);
    setSummaryLoading(true);
    setSummaryError('');

    fetchAuditSummaryApi(activeQueryParams, { signal: controller.signal })
      .then((summaryRes) => {
        if (controller.signal.aborted || seq !== summaryReqSeqRef.current) return;
        setSummaryData(summaryRes);
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== summaryReqSeqRef.current) return;
        setSummaryError(err instanceof Error ? err.message : labelFor("加载用量统计概览失败"));
      })
      .finally(() => {
        if (!controller.signal.aborted && seq === summaryReqSeqRef.current) {
          setSummaryLoading(false);
        }
      });

    return () => {
      controller.abort();
    };
  }, [activeQueryParams, refreshTick, scope, selectedTeamId, isCustomRangeInvalid]);

  // Fetch /audit/logs when filters, page, or refresh change (clamping out-of-bounds page)
  useEffect(() => {
    if (isCustomRangeInvalid) {
      setLogsLoading(false);
      return;
    }
    if (scope === 'team' && !selectedTeamId) {
      return;
    }
    const seq = ++logsReqSeqRef.current;
    const controller = new AbortController();
    setLogsData(null);
    setLogsLoading(true);
    setLogsError('');

    fetchAuditLogsApi(
      { ...activeQueryParams, page, page_size: PAGE_SIZE },
      { signal: controller.signal },
    )
      .then((logsRes) => {
        if (controller.signal.aborted || seq !== logsReqSeqRef.current) return;
        const nextTotalPages = Math.max(1, Math.ceil((logsRes.total ?? 0) / PAGE_SIZE));
        if (page > nextTotalPages) {
          setPage(nextTotalPages);
          return;
        }
        setLogsData(logsRes);
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== logsReqSeqRef.current) return;
        setLogsError(err instanceof Error ? err.message : labelFor("加载调用明细列表失败"));
      })
      .finally(() => {
        if (!controller.signal.aborted && seq === logsReqSeqRef.current) {
          setLogsLoading(false);
        }
      });

    return () => {
      controller.abort();
    };
  }, [activeQueryParams, page, refreshTick, scope, selectedTeamId, isCustomRangeInvalid]);

  const loading = summaryLoading || logsLoading;
  const loadError = summaryError || logsError;

  const handleScopeChange = useCallback(
    (nextScope: AuditScope) => {
      if (nextScope === scope) return;
      clearScopeBoundData();
      setScope(nextScope);
      setSelectedAuditId(null);
      setFolderFilter('');
      setCanvasFilter('');
      setTargetUserFilter('');
      setClientIpInput('');
      setDebouncedClientIp('');
      setPage(1);
      if (nextScope === 'team' && !selectedTeamId && ownedTeams.length > 0) {
        setSelectedTeamId(ownedTeams[0].id);
      }
    },
    [scope, selectedTeamId, ownedTeams, clearScopeBoundData],
  );

  const handleTeamChange = useCallback(
    (nextTeamId: string) => {
      if (nextTeamId === selectedTeamId) return;
      clearScopeBoundData();
      setSelectedTeamId(nextTeamId);
      setSelectedAuditId(null);
      setFolderFilter('');
      setCanvasFilter('');
      setTargetUserFilter('');
      setPage(1);
    },
    [selectedTeamId, clearScopeBoundData],
  );

  const handleTimePresetChange = useCallback((next: TimePreset) => {
    setTimePreset(next);
    setPage(1);
  }, []);

  const handleCategoryFilterChange = useCallback((next: string) => {
    setCategoryFilter(next);
    setPage(1);
  }, []);

  const handleModelFilterChange = useCallback((next: string) => {
    setModelFilter(next);
    setPage(1);
  }, []);

  const handleCostFilterChange = useCallback((next: string, jump = false) => {
    setCostFilter(next);
    setPage(1);
    if (jump) detailFiltersRef.current?.scrollIntoView?.({ block: 'start' });
  }, []);

  const handleStatusFilterChange = useCallback((next: string) => {
    setStatusFilter(next);
    setPage(1);
  }, []);

  const handleKeySourceFilterChange = useCallback((next: string) => {
    setKeySourceFilter(next);
    setPage(1);
  }, []);

  const handleFolderFilterChange = useCallback((next: string) => {
    setFolderFilter(next);
    setCanvasFilter('');
    setPage(1);
  }, []);

  const handleCanvasFilterChange = useCallback((next: string) => {
    setCanvasFilter(next);
    setPage(1);
  }, []);

  const handleUserFilterChange = useCallback((next: string) => {
    setTargetUserFilter(next);
    setPage(1);
  }, []);

  useEffect(() => { setRunFilter(''); }, [scope, selectedTeamId]);

  const handleResetFilters = useCallback(() => {
    setRunFilter('');
    setSearchInput('');
    setDebouncedQuery('');
    setCategoryFilter('');
    setModelFilter('');
    setStatusFilter('');
    setCostFilter('');
    setKeySourceFilter('');
    setFolderFilter('');
    setCanvasFilter('');
    setTargetUserFilter('');
    setClientIpInput('');
    setDebouncedClientIp('');
    setPage(1);
  }, []);

  const hasActiveFilters = Boolean(
    runFilter ||
    searchInput.trim() ||
      categoryFilter ||
      modelFilter ||
      statusFilter ||
      keySourceFilter ||
      costFilter ||
      folderFilter ||
      canvasFilter ||
      (scope !== 'personal' && targetUserFilter) ||
      (scope === 'global' && clientIpInput.trim()),
  );

  const handleExportCsv = async () => {
    if (exporting) return;
    if (isCustomRangeInvalid) {
      showToast(labelFor("开始日期不能晚于结束日期，请先调整时间范围"), 'warning');
      return;
    }
    setExporting(true);
    try {
      const { filename, truncated } = await exportAuditCsvApi(activeQueryParams);
      if (truncated) {
        showToast(
          `${labelFor("已导出")} ${filename} · ${copy('仅含最新 10,000 条，请缩小时间范围分批导出',
            '僅含最新 10,000 筆，請縮小時間範圍分批匯出',
            'Only the latest 10,000 entries were included. Export shorter date ranges.')}`,
          'warning',
        );
      } else {
        showToast(`${labelFor("已导出")} ${filename}`, 'success');
      }
    } catch (err) {
      showToast(err instanceof Error ? err.message : labelFor("导出 CSV 失败"), 'warning');
    } finally {
      setExporting(false);
    }
  };

  const handleCopyVendorId = async (vendorId: string) => {
    try {
      await navigator.clipboard.writeText(vendorId);
      showToast(labelFor("已复制第三方单号"), 'success');
    } catch {
      showToast(labelFor("复制失败，请手动复制"), 'warning');
    }
  };

  const handleOpenCanvas = useCallback(
    async (canvasId: string) => {
      try {
        await openCanvasInWorkspace(canvasId, { redirectOnDenied: false });
      } catch (err) {
        showToast(err instanceof Error ? err.message : labelFor("无法打开该画布"), 'warning');
      }
    },
    [openCanvasInWorkspace, showToast],
  );

  const scopeOptions = useMemo<SegmentedOption<AuditScope>[]>(() => {
    const opts: SegmentedOption<AuditScope>[] = [
      { value: 'personal', label: labelFor("个人"), icon: <User className="h-3.5 w-3.5" /> },
    ];
    if (ownedTeams.length > 0) {
      opts.push({
        value: 'team',
        label: labelFor("团队"),
        icon: <Users className="h-3.5 w-3.5" />,
        title: labelFor("仅统计归属该团队空间的画布调用"),
      });
    }
    if (isAdmin) {
      opts.push({ value: 'global', label: labelFor("全站"), icon: <Globe className="h-3.5 w-3.5" /> });
    }
    return opts;
  }, [ownedTeams.length, isAdmin, copy]);

  const modelOptions = useMemo(() => {
    const seen = new Set<string>();
    const out: Array<{ value: string; label: string }> = [];
    for (const raw of filtersData?.models ?? []) {
      const opt = normalizeStringOption(raw);
      if (opt && !seen.has(opt.value)) {
        seen.add(opt.value);
        out.push(opt);
      }
    }
    if (modelFilter && !seen.has(modelFilter)) {
      out.unshift({ value: modelFilter, label: modelFilter });
    }
    return out;
  }, [filtersData?.models, modelFilter]);

  const categoryOptions = useMemo(() => {
    const base = new Map(CATEGORY_FILTER_OPTIONS.map((o) => [o.value, o.label]));
    for (const raw of filtersData?.categories ?? []) {
      const opt = normalizeStringOption(raw);
      if (opt && !base.has(opt.value)) {
        base.set(opt.value, getCategoryMeta(opt.value).label);
      }
    }
    return Array.from(base.entries()).map(([value, label]) => ({ value, label }));
  }, [filtersData?.categories, copy]);

  const folderOptions = filtersData?.folders ?? [];
  const canvasOptions = useMemo(() => {
    const list = filtersData?.canvases ?? [];
    if (!folderFilter) return list;
    return list.filter((c) => c.folder_id === folderFilter);
  }, [filtersData?.canvases, folderFilter]);
  const userOptions = filtersData?.users ?? [];

  const kpi = summaryData?.kpi;
  const totalLlmTokens = (kpi?.total_input_tokens ?? 0) + (kpi?.total_output_tokens ?? 0);
  const outcomeCalls = (kpi?.success_calls ?? 0) + (kpi?.failed_calls ?? 0);
  const successRatePct = kpi
    ? normalizeRatePercent(kpi.success_rate, kpi.success_calls, outcomeCalls)
    : 0;
  const cacheHitRatePct = kpi
    ? normalizeRatePercent(kpi.cache_hit_rate, kpi.total_cache_read_tokens, kpi.total_input_tokens)
    : 0;

  const items: AuditLogItem[] = logsData?.items ?? [];
  const totalItems = logsData?.total ?? 0;
  const hasUnsettled = !!(kpi?.running_calls || kpi?.unknown_cost_calls);
  const totalPages = Math.max(1, Math.ceil(totalItems / PAGE_SIZE));
  const showUserColumn = scope === 'team' || scope === 'global';
  const showClientIpColumn = scope === 'global';
  const tableColCount = 8 + (showUserColumn ? 1 : 0) + (showClientIpColumn ? 1 : 0);
  const isFullLoadError = Boolean(loadError && !logsData && !summaryData && !loading);

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-canvas text-fg">
      <TopNavBar activeTab="audit" />

      <main className="relative min-h-0 flex-1 overflow-y-auto bg-canvas">
        {runFilter && <div className="mx-auto flex max-w-screen-xl items-center gap-3 px-5 pt-4 text-xs text-fg-muted">
          <span className="truncate">{labelFor("同一次创作 ·")} {runFilter} {labelFor("· 当前时间范围")}</span>
          <button className="shrink-0 text-accent" onClick={() => { setRunFilter(''); setPage(1); }}>{labelFor("退出本次创作")}</button>
        </div>}
        {/* Whisper-soft top prismatic wash */}
        <div
          aria-hidden="true"
          style={{
            background:
              'radial-gradient(640px 230px at 24% 0%, rgba(110, 175, 254, 0.11), transparent 75%), radial-gradient(560px 210px at 76% 0%, rgba(148, 150, 253, 0.1), transparent 75%)',
          }}
          className="pointer-events-none absolute inset-x-0 top-0 h-60"
        />

        <div className="relative z-10 mx-auto max-w-[1440px] space-y-5 px-4 pt-6 pb-16 sm:px-6 md:px-8">
          {/* 1. Control Header */}
          <div className="flex flex-wrap items-center justify-between gap-3.5">
            <div className="flex flex-wrap items-center gap-3">
              <Button
                variant="ghost"
                size="sm"
                icon={<ArrowLeft className="h-3.5 w-3.5" />}
                onClick={() => enterWorkspace()}
                className="text-fg-muted hover:text-fg"
              >
                {labelFor("返回工作空间")}
              </Button>

              <div className="flex items-center gap-2.5">
                <span className="inline-flex h-8 w-8 items-center justify-center rounded-[10px] border border-line bg-panel text-accent shadow-lm-sm">
                  <BarChart3 className="h-4 w-4" />
                </span>
                <h1 className="text-[18px] leading-tight font-semibold tracking-[-0.015em] text-fg">
                  {labelFor("用量与审计")}
                </h1>
              </div>

              {scopeOptions.length > 1 && (
                <SegmentedControl<AuditScope>
                  value={scope}
                  onChange={handleScopeChange}
                  options={scopeOptions}
                />
              )}

              {scope === 'team' && ownedTeams.length > 1 && (
                <select
                  aria-label={labelFor("选择团队")}
                  title={labelFor("仅统计归属该团队空间的画布调用")}
                  value={selectedTeamId}
                  onChange={(e) => handleTeamChange(e.target.value)}
                  className={SELECT_CLS}
                >
                  {ownedTeams.map((tm) => (
                    <option key={tm.id} value={tm.id}>
                      {tm.name}
                    </option>
                  ))}
                </select>
              )}

              {scope === 'team' && ownedTeams.length === 1 && (
                <span title={labelFor("仅统计归属该团队空间的画布调用")} className="inline-flex">
                  <Badge tone="accent" className="h-7 px-2.5 text-[12px]">
                    {ownedTeams[0].name}
                  </Badge>
                </span>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <SegmentedControl<TimePreset>
                size="sm"
                value={timePreset}
                onChange={handleTimePresetChange}
                options={TIME_PRESET_OPTIONS}
              />

              {timePreset === 'custom' && (
                <div
                  className={`flex items-center gap-1.5 rounded-full border bg-panel px-2.5 py-0.5 text-[12px] shadow-2xs ${
                    isCustomRangeInvalid ? 'border-danger/60' : 'border-line'
                  }`}
                >
                  <Calendar className="h-3.5 w-3.5 shrink-0 text-fg-faint" />
                  <input
                    type="date"
                    aria-label={labelFor("开始日期")}
                    value={customStart}
                    max={customEnd || undefined}
                    onChange={(e) => {
                      setCustomStart(e.target.value);
                      setPage(1);
                    }}
                    className="h-6 bg-transparent font-mono text-[11.5px] text-fg outline-none"
                  />
                  <span className="text-fg-faint">~</span>
                  <input
                    type="date"
                    aria-label={labelFor("结束日期")}
                    value={customEnd}
                    min={customStart || undefined}
                    onChange={(e) => {
                      setCustomEnd(e.target.value);
                      setPage(1);
                    }}
                    className="h-6 bg-transparent font-mono text-[11.5px] text-fg outline-none"
                  />
                </div>
              )}

              <Button
                variant="secondary"
                size="sm"
                disabled={loading || isCustomRangeInvalid}
                icon={<RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />}
                onClick={() => setRefreshTick((n) => n + 1)}
              >
                {labelFor("刷新")}
              </Button>

              <Button
                variant="secondary"
                size="sm"
                loading={exporting}
                disabled={isCustomRangeInvalid}
                icon={<Download className="h-3.5 w-3.5" />}
                onClick={() => void handleExportCsv()}
              >
                {labelFor("导出 CSV")}
              </Button>
            </div>
          </div>

          {/* Custom Date Range Validation Banner */}
          {isCustomRangeInvalid && (
            <div
              role="alert"
              className="flex flex-wrap items-center justify-between gap-3 rounded-[14px] border border-warn/35 bg-warn/10 px-4 py-3 text-[13px] text-warn"
            >
              <div className="flex min-w-0 items-center gap-2">
                <AlertCircle className="h-4 w-4 shrink-0" />
                <span>{labelFor("开始日期 (")}{customStart}{labelFor(") 不能晚于结束日期 (")}{customEnd}{labelFor(")，请调整时间范围")}</span>
              </div>
              <Button
                variant="secondary"
                size="sm"
                onClick={() => {
                  const s = customStart;
                  setCustomStart(customEnd);
                  setCustomEnd(s);
                  setPage(1);
                }}
              >
                {labelFor("互换起止日期")}
              </Button>
            </div>
          )}

          {/* Global Error Banner (shown when partial/stale data still exists) */}
          {loadError && !isFullLoadError && (
            <div
              role="alert"
              className="flex flex-wrap items-center justify-between gap-3 rounded-[14px] border border-danger/30 bg-danger/10 px-4 py-3 text-[13px] text-danger"
            >
              <div className="flex min-w-0 items-center gap-2">
                <AlertCircle className="h-4 w-4 shrink-0" />
                <span className="truncate">{loadError}</span>
              </div>
              <Button
                variant="secondary"
                size="sm"
                icon={<RefreshCw className="h-3.5 w-3.5" />}
                onClick={() => setRefreshTick((n) => n + 1)}
              >
                {labelFor("重试")}
              </Button>
            </div>
          )}

          {isFullLoadError ? (
            <section
              role="alert"
              className="flex flex-col items-center justify-center rounded-[16px] border border-danger/30 bg-panel px-6 py-14 text-center shadow-lm-sm"
            >
              <span className="inline-flex h-10 w-10 items-center justify-center rounded-[12px] border border-danger/30 bg-danger/10 text-danger">
                <AlertCircle className="h-5 w-5" />
              </span>
              <h2 className="mt-3.5 text-[15px] font-semibold text-fg">{labelFor("加载用量与审计数据失败")}</h2>
              <p className="mt-1.5 max-w-md text-[12.5px] leading-relaxed text-fg-muted">
                {loadError}
              </p>
              <Button
                variant="primary"
                size="sm"
                icon={<RefreshCw className="h-3.5 w-3.5" />}
                onClick={() => setRefreshTick((n) => n + 1)}
                className="mt-5"
              >
                {labelFor("重新加载")}
              </Button>
            </section>
          ) : (
            <>
              {/* 2. 4 KPI Summary Cards */}
              <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 xl:grid-cols-4">
                {/* Card 1: Total Cost */}
                <div className="rounded-[16px] border border-line bg-panel p-4 shadow-lm-sm transition-colors hover:border-line-strong/80">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] font-medium text-fg-muted">{labelFor("累计花费")}</span>
                    <span className="inline-flex h-7 w-7 items-center justify-center rounded-[8px] bg-control text-fg-muted">
                      <Coins className="h-3.5 w-3.5" />
                    </span>
                  </div>
                  {summaryLoading && !kpi ? (
                    <div className="mt-3 space-y-2">
                      <Skeleton className="h-7 w-28" />
                      <Skeleton className="h-3.5 w-44" />
                    </div>
                  ) : !kpi && summaryError ? (
                    <div className="mt-3 text-[12px] text-danger">{labelFor("统计加载失败")}</div>
                  ) : (
                    <>
                      <div className="mt-2 font-mono text-[24px] leading-tight font-semibold tracking-[-0.02em] text-fg tabular-nums">
                        {aggregateChargeText(kpi?.total_cost_cny, hasUnsettled)}
                      </div>
                      <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11.5px] text-fg-faint tabular-nums">
                        <span>{labelFor("平台")} {aggregateChargeText(kpi?.platform_cost_cny, Boolean(kpi?.platform_unsettled ?? hasUnsettled))}</span>
                        <span>·</span>
                        <span>{labelFor("自备 Key")} {aggregateChargeText(kpi?.byok_cost_cny, Boolean(kpi?.byok_unsettled ?? hasUnsettled))}</span>
                      </div>
                      <div className="mt-1 flex flex-wrap gap-x-2 text-[11px] text-fg-muted tabular-nums">
                        {[
                          ['estimated', `${copy("含估算","含估算","Estimated")} ${formatCostCny(kpi?.estimated_cost_cny)}`],
                          ['pending', `${labelFor("待结算")} ${formatInt(kpi?.running_calls)}`],
                          ['unknown', `${labelFor("费用未知")} ${formatInt(kpi?.unknown_cost_calls)}`],
                        ].map(([basis, label]) => (
                          <button
                            type="button"
                            key={basis}
                            aria-pressed={costFilter === basis}
                            onClick={() => handleCostFilterChange(costFilter === basis ? '' : basis, true)}
                            className="cursor-pointer hover:underline aria-pressed:text-accent"
                          >
                            {label}
                          </button>
                        ))}
                        {kpi?.last_settled_at && <span>{labelFor("最近结算")} {formatAuditTimeFull(kpi.last_settled_at)}</span>}
                      </div>
                    </>
                  )}
                </div>

                {/* Card 2: Total Calls & Success Rate */}
                <div className="rounded-[16px] border border-line bg-panel p-4 shadow-lm-sm transition-colors hover:border-line-strong/80">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] font-medium text-fg-muted">{labelFor("调用次数 & 成功率")}</span>
                    <span className="inline-flex h-7 w-7 items-center justify-center rounded-[8px] bg-control text-fg-muted">
                      <Activity className="h-3.5 w-3.5" />
                    </span>
                  </div>
                  {summaryLoading && !kpi ? (
                    <div className="mt-3 space-y-2">
                      <Skeleton className="h-7 w-24" />
                      <Skeleton className="h-3.5 w-40" />
                    </div>
                  ) : !kpi && summaryError ? (
                    <div className="mt-3 text-[12px] text-danger">{labelFor("统计加载失败")}</div>
                  ) : (
                    <>
                      <div className="mt-2 flex items-baseline gap-1.5 tabular-nums">
                        <span className="font-mono text-[24px] leading-tight font-semibold tracking-[-0.02em] text-fg">
                          {formatInt(kpi?.total_calls)}
                        </span>
                        <span className="text-[12px] text-fg-faint">{labelFor("次")}</span>
                      </div>
                      <div className="mt-2 flex flex-wrap items-center gap-2 text-[11.5px] tabular-nums">
                        <span
                          className={
                            outcomeCalls === 0
                              ? 'text-fg-faint'
                              : successRatePct >= 95
                                ? 'font-medium text-ok'
                                : successRatePct >= 80
                                  ? 'font-medium text-warn'
                                  : 'font-medium text-danger'
                          }
                        >
                          {outcomeCalls === 0 ? labelFor("成功率 —") : `${copy("成功率","成功率","Success rate")} ${successRatePct.toFixed(1)}%`}
                        </span>
                        <span className="text-[11px] text-fg-muted">
                          {kpi?.success_calls ?? 0} / {outcomeCalls} {labelFor("· 仅计成功与失败，排除取消")} {kpi?.cancelled_calls ?? 0}{copy("、进行中","、進行中"," and running")} {kpi?.running_calls ?? 0}
                        </span>
                        {(kpi?.failed_calls ?? 0) > 0 && (
                          <button
                            type="button"
                            title={
                              statusFilter === 'failed'
                                ? labelFor("点击取消仅看失败筛选")
                                : labelFor("点击仅筛选失败调用")
                            }
                            onClick={() =>
                              handleStatusFilterChange(statusFilter === 'failed' ? '' : 'failed')
                            }
                            className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium transition-all cursor-pointer ${
                              statusFilter === 'failed'
                                ? 'border-danger bg-danger text-white shadow-2xs'
                                : 'border-danger/30 bg-danger/12 text-danger hover:bg-danger/20'
                            }`}
                          >
                            <span>{labelFor("失败")} {formatInt(kpi?.failed_calls)}</span>
                          </button>
                        )}
                        {(kpi?.cancelled_calls ?? 0) > 0 && (
                          <button
                            type="button"
                            title={
                              statusFilter === 'cancelled'
                                ? labelFor("点击取消仅看已取消筛选")
                                : labelFor("点击仅筛选已取消调用")
                            }
                            onClick={() =>
                              handleStatusFilterChange(
                                statusFilter === 'cancelled' ? '' : 'cancelled',
                              )
                            }
                            className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium transition-all cursor-pointer ${
                              statusFilter === 'cancelled'
                                ? 'border-line-strong bg-fg text-canvas shadow-2xs'
                                : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                            }`}
                          >
                            <span>{labelFor("已取消")} {formatInt(kpi?.cancelled_calls)}</span>
                          </button>
                        )}
                        {(kpi?.running_calls ?? 0) > 0 && (
                          <Badge tone="info">{labelFor("进行中")} {formatInt(kpi?.running_calls)}</Badge>
                        )}
                      </div>
                    </>
                  )}
                </div>

                {/* Card 3: LLM Token Usage */}
                <div className="rounded-[16px] border border-line bg-panel p-4 shadow-lm-sm transition-colors hover:border-line-strong/80">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] font-medium text-fg-muted">{labelFor("LLM Token 用量")}</span>
                    <span className="inline-flex h-7 w-7 items-center justify-center rounded-[8px] bg-control text-fg-muted">
                      <Cpu className="h-3.5 w-3.5" />
                    </span>
                  </div>
                  {summaryLoading && !kpi ? (
                    <div className="mt-3 space-y-2">
                      <Skeleton className="h-7 w-28" />
                      <Skeleton className="h-3.5 w-44" />
                    </div>
                  ) : !kpi && summaryError ? (
                    <div className="mt-3 text-[12px] text-danger">{labelFor("统计加载失败")}</div>
                  ) : (
                    <>
                      <div
                        title={`${labelFor("输入")} ${formatInt(kpi?.total_input_tokens)} · ${labelFor("缓存命中")} ${formatInt(kpi?.total_cache_read_tokens)} · ${labelFor("输出")} ${formatInt(kpi?.total_output_tokens)}`}
                        className="mt-2 font-mono text-[24px] leading-tight font-semibold tracking-[-0.02em] text-fg tabular-nums"
                      >
                        {formatCompactNumber(totalLlmTokens)}
                      </div>
                      <div className="mt-2 flex flex-wrap items-center gap-2 text-[11.5px] tabular-nums">
                        <Badge tone={cacheHitRatePct >= 40 ? 'ok' : 'accent'}>
                          {labelFor("缓存命中率")} {cacheHitRatePct.toFixed(1)}%
                        </Badge>
                        <span className="text-fg-faint">
                          {labelFor("均耗时")}{' '}
                          {kpi?.avg_latency_ms && kpi.avg_latency_ms > 0
                            ? formatLatency(kpi.avg_latency_ms)
                            : '—'}
                        </span>
                      </div>
                    </>
                  )}
                </div>

                {/* Card 4: Multimodal Output */}
                <div className="rounded-[16px] border border-line bg-panel p-4 shadow-lm-sm transition-colors hover:border-line-strong/80">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] font-medium text-fg-muted">{labelFor("多模态产出")}</span>
                    <span className="inline-flex h-7 w-7 items-center justify-center rounded-[8px] bg-control text-fg-muted">
                      <Film className="h-3.5 w-3.5" />
                    </span>
                  </div>
                  {summaryLoading && !kpi ? (
                    <div className="mt-3 space-y-2">
                      <Skeleton className="h-7 w-44" />
                      <Skeleton className="h-3.5 w-36" />
                    </div>
                  ) : !kpi && summaryError ? (
                    <div className="mt-3 text-[12px] text-danger">{labelFor("统计加载失败")}</div>
                  ) : (
                    <>
                      <div className="mt-2.5 flex flex-wrap items-baseline gap-x-2.5 gap-y-1 text-[13.5px] font-semibold text-fg tabular-nums">
                        <span>
                          {labelFor("图")} <span className="font-mono text-[17px]">{formatInt(kpi?.image_count)}</span>{' '}
                          <span className="text-[12px] font-normal text-fg-muted">{labelFor("张")}</span>
                        </span>
                        <span className="text-line-strong">·</span>
                        <span>
                          {labelFor("视频")}{' '}
                          <span className="font-mono text-[17px]">{formatInt(kpi?.video_count)}</span>{' '}
                          <span className="text-[12px] font-normal text-fg-muted">
                            {labelFor("条")}
                            {(kpi?.video_duration_sec ?? 0) > 0
                              ? ` (${formatDurationSec(kpi?.video_duration_sec)})`
                              : ''}
                          </span>
                        </span>
                        <span className="text-line-strong">·</span>
                        <span>
                          {labelFor("音频")}{' '}
                          <span className="font-mono text-[17px]">{formatInt(kpi?.audio_count)}</span>{' '}
                          <span className="text-[12px] font-normal text-fg-muted">{labelFor("条")}</span>
                        </span>
                      </div>
                      <div className="mt-2 min-h-[17px] text-[11.5px] text-fg-faint tabular-nums">
                        {(kpi?.total_billing_tokens ?? 0) > 0
                          ? `${labelFor("媒体计费 Token")} ${formatCompactNumber(kpi?.total_billing_tokens)}`
                          : (kpi?.audio_duration_sec ?? 0) > 0
                            ? `${labelFor("音频累计时长")} ${formatDurationSec(kpi?.audio_duration_sec)}`
                            : '\u00A0'}
                      </div>
                    </>
                  )}
                </div>
              </div>

              {/* 3. Two Compact Visual Panels */}
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
                <div className="lg:col-span-7">
                  <DailyTrendPanel
                    points={summaryData?.daily_trend ?? []}
                    loading={summaryLoading}
                    error={summaryError}
                    metric={trendMetric}
                    onMetricChange={setTrendMetric}
                  />
                </div>
                <div className="lg:col-span-5">
                  <TopRankingsPanel
                    scope={scope}
                    rankings={summaryData?.rankings}
                    loading={summaryLoading}
                    error={summaryError}
                    activeModelFilter={modelFilter}
                    activeCanvasFilter={canvasFilter}
                    activeUserFilter={targetUserFilter}
                    onPickModel={handleModelFilterChange}
                    onPickCanvas={handleCanvasFilterChange}
                    onPickUser={handleUserFilterChange}
                  />
                </div>
              </div>

              {/* 4. Multi-Filter Bar + Paginated Invocation Table */}
              <section className="overflow-hidden rounded-[16px] border border-line bg-panel shadow-lm-sm">
                {/* Multi-Filter Bar */}
                <div ref={detailFiltersRef} className="flex flex-wrap items-center gap-2 border-b border-line p-3.5">
                  {/* Search Box */}
                  <div className="relative flex min-w-[220px] flex-1 items-center sm:max-w-[300px]">
                    <Search className="pointer-events-none absolute left-3 h-3.5 w-3.5 text-fg-faint" />
                    <Input
                      type="text"
                      value={searchInput}
                      onChange={(e) => setSearchInput(e.target.value)}
                      placeholder={copy('搜索提示词 / 画布 / 第三方 TaskID·RequestID...', '搜尋提示詞、畫布或供應商編號','Search prompts, canvases or provider IDs')}
                      className="pr-7 pl-8.5 text-[12px]"
                    />
                    {searchInput && (
                      <button
                        type="button"
                        aria-label={labelFor("清空搜索")}
                        onClick={() => {
                          setSearchInput('');
                          setDebouncedQuery('');
                          setPage(1);
                        }}
                        className="absolute right-1.5 inline-flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    )}
                  </div>

                  {/* Category Select */}
                  <select
                    aria-label={labelFor("按类型筛选")}
                    value={categoryFilter}
                    onChange={(e) => handleCategoryFilterChange(e.target.value)}
                    className={SELECT_CLS}
                  >
                    <option value="">{labelFor("全部类型")}</option>
                    {categoryOptions.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>

                  {/* Model Select */}
                  <select
                    aria-label={labelFor("按模型筛选")}
                    value={modelFilter}
                    onChange={(e) => handleModelFilterChange(e.target.value)}
                    className={`${SELECT_CLS} max-w-[180px]`}
                  >
                    <option value="">{labelFor("全部模型")}</option>
                    {modelOptions.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>

                  {/* Status Select */}
                  <select
                    aria-label={labelFor("按状态筛选")}
                    value={statusFilter}
                    onChange={(e) => handleStatusFilterChange(e.target.value)}
                    className={SELECT_CLS}
                  >
                    <option value="">{labelFor("全部状态")}</option>
                    {STATUS_FILTER_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>

                  <select
                    aria-label={labelFor("按计费依据筛选")}
                    value={costFilter}
                    onChange={(e) => handleCostFilterChange(e.target.value)}
                    className={SELECT_CLS}
                  >
                    <option value="">{labelFor("全部计费依据")}</option>
                    <option value="exact_usage">{labelFor("真实用量")}</option>
                    <option value="estimated">{labelFor("参数估算")}</option>
                    <option value="pending">{labelFor("待结算")}</option>
                    <option value="unknown">{labelFor("费用未知")}</option>
                    <option value="zero">{labelFor("未计费")}</option>
                  </select>

                  {/* Key Source Select */}
                  <select
                    aria-label={labelFor("按密钥来源筛选")}
                    value={keySourceFilter}
                    onChange={(e) => handleKeySourceFilterChange(e.target.value)}
                    className={SELECT_CLS}
                  >
                    <option value="">{labelFor("全部 Key")}</option>
                    <option value="platform">{labelFor("平台 Key")}</option>
                    <option value="byok">{labelFor("自备 Key")}</option>
                  </select>

                  {/* Folder Select (if available) */}
                  {folderOptions.length > 0 && (
                    <select
                      aria-label={labelFor("按项目筛选")}
                      value={folderFilter}
                      onChange={(e) => handleFolderFilterChange(e.target.value)}
                      className={`${SELECT_CLS} max-w-[156px]`}
                    >
                      <option value="">{labelFor("全部项目")}</option>
                      {folderOptions.map((fld) => (
                        <option key={fld.id} value={fld.id}>
                          {fld.name}
                        </option>
                      ))}
                    </select>
                  )}

                  {/* Canvas Select */}
                  {canvasOptions.length > 0 && (
                    <select
                      aria-label={labelFor("按画布筛选")}
                      value={canvasFilter}
                      onChange={(e) => handleCanvasFilterChange(e.target.value)}
                      className={`${SELECT_CLS} max-w-[176px]`}
                    >
                      <option value="">{labelFor("全部画布")}</option>
                      {canvasOptions.map((cvs) => (
                        <option key={cvs.id} value={cvs.id}>
                          {cvs.folder_name
                            ? `${cvs.folder_name} / ${cvs.title || cvs.name || cvs.id}`
                            : cvs.title || cvs.name || cvs.id}
                        </option>
                      ))}
                    </select>
                  )}

                  {/* User Select (team / global scope) */}
                  {showUserColumn && userOptions.length > 0 && (
                    <select
                      aria-label={labelFor("按用户筛选")}
                      value={targetUserFilter}
                      onChange={(e) => handleUserFilterChange(e.target.value)}
                      className={`${SELECT_CLS} max-w-[150px]`}
                    >
                      <option value="">{labelFor("全部成员")}</option>
                      {userOptions.map((u) => (
                        <option key={u.id} value={u.id}>
                          {u.nickname || u.username || u.label || u.id}
                        </option>
                      ))}
                    </select>
                  )}

                  {/* Client IP Filter (global scope only) */}
                  {scope === 'global' && (
                    <div className="relative flex w-36 items-center">
                      <Input
                        type="text"
                        value={clientIpInput}
                        onChange={(e) => setClientIpInput(e.target.value)}
                        placeholder={labelFor("客户端 IP")}
                        className="pr-6 font-mono text-[11.5px]"
                      />
                      {clientIpInput && (
                        <button
                          type="button"
                          aria-label={labelFor("清空 IP")}
                          onClick={() => {
                            setClientIpInput('');
                            setDebouncedClientIp('');
                            setPage(1);
                          }}
                          className="absolute right-1.5 inline-flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                        >
                          <X className="h-3 w-3" />
                        </button>
                      )}
                    </div>
                  )}

                  {/* Reset Filters */}
                  {hasActiveFilters && (
                    <Button
                      variant="ghost"
                      size="sm"
                      icon={<FilterX className="h-3.5 w-3.5" />}
                      onClick={handleResetFilters}
                    >
                      {labelFor("重置筛选")}
                    </Button>
                  )}
                </div>

                {/* Responsive Table */}
                <div className="overflow-x-auto">
                  <table className="w-full min-w-[980px] border-collapse text-left">
                    <thead>
                      <tr className="border-b border-line bg-control/45 text-[11px] font-medium text-fg-faint">
                        <th className="py-2.5 pr-3 pl-4 whitespace-nowrap">{labelFor("时间")}</th>
                        {showUserColumn && <th className="px-3 py-2.5 whitespace-nowrap">{labelFor("用户")}</th>}
                        {showClientIpColumn && (
                          <th className="px-3 py-2.5 whitespace-nowrap">{labelFor("客户端 IP")}</th>
                        )}
                        <th className="px-3 py-2.5 whitespace-nowrap">{labelFor("类型 & 模型")}</th>
                        <th className="px-3 py-2.5 whitespace-nowrap">{labelFor("项目 / 画布")}</th>
                        <th className="px-3 py-2.5 whitespace-nowrap">{labelFor("输入摘要")}</th>
                        <th className="px-3 py-2.5 whitespace-nowrap">{labelFor("核心参数 / 用量")}</th>
                        <th className="px-3 py-2.5 whitespace-nowrap">{labelFor("第三方 ID")}</th>
                        <th className="px-3 py-2.5 whitespace-nowrap">{labelFor("耗时 & 状态")}</th>
                        <th className="py-2.5 pr-4 pl-3 text-right whitespace-nowrap">{labelFor("花费")}</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-line/80 text-[12px]">
                      {logsLoading && items.length === 0 ? (
                        Array.from({ length: 8 }).map((_, idx) => (
                          <tr key={idx}>
                            <td colSpan={tableColCount} className="px-4 py-3">
                              <Skeleton className="h-6 w-full" />
                            </td>
                          </tr>
                        ))
                      ) : logsError && !logsData ? (
                        <tr>
                          <td colSpan={tableColCount} className="px-6 py-12 text-center">
                            <div className="mx-auto flex max-w-md flex-col items-center">
                              <span className="inline-flex h-9 w-9 items-center justify-center rounded-[10px] border border-danger/30 bg-danger/10 text-danger">
                                <AlertCircle className="h-4 w-4" />
                              </span>
                              <div className="mt-3 text-[13.5px] font-semibold text-fg">
                                {labelFor("加载调用明细列表失败")}
                              </div>
                              <p className="mt-1 text-[12px] text-fg-muted">{logsError}</p>
                              <Button
                                variant="secondary"
                                size="sm"
                                icon={<RefreshCw className="h-3.5 w-3.5" />}
                                onClick={() => setRefreshTick((n) => n + 1)}
                                className="mt-4"
                              >
                                {labelFor("重试")}
                              </Button>
                            </div>
                          </td>
                        </tr>
                      ) : items.length === 0 ? (
                        <tr>
                          <td colSpan={tableColCount}>
                            <EmptyState
                              icon={<BarChart3 className="h-4 w-4" />}
                              title={hasActiveFilters ? labelFor("没有匹配的调用记录") : labelFor("暂无模型调用审计记录")}
                              description={
                                hasActiveFilters
                                  ? labelFor("尝试放宽时间范围或清除部分筛选条件")
                                  : scope === 'team'
                                    ? labelFor("仅统计归属该团队空间的画布调用（个人空间记录不计入）；请在「工作空间 → 团队空间」内的画布发起调用后查看")
                                    : labelFor("开始在画布中对话或生成图文音视频后，所有调用与费用明细将自动归档在此")
                              }
                              action={
                                hasActiveFilters ? (
                                  <Button
                                    variant="secondary"
                                    size="sm"
                                    icon={<FilterX className="h-3.5 w-3.5" />}
                                    onClick={handleResetFilters}
                                  >
                                    {labelFor("重置筛选")}
                                  </Button>
                                ) : undefined
                              }
                            />
                          </td>
                        </tr>
                      ) : (
                        items.map((row) => {
                          const catMeta = getCategoryMeta(row.category);
                          const statusMeta = getStatusMeta(row.status);
                          const basisMeta = getCostBasisMeta(row.cost_basis, row.status, row.error_code);
                          const usagePills = buildUsageSummaryPills(row);
                          const vendorId = row.vendor_task_id || row.vendor_request_id || '';
                          const actorLabel = getLogActorName(row);
                          const folderName = getLogFolderName(row);
                          const canvasTitle = getLogCanvasTitle(row);
                          const isRowSelected = selectedAuditId === row.id;

                          return (
                            <tr
                              key={row.id}
                              tabIndex={0}
                              onClick={() => setSelectedAuditId(row.id)}
                              onKeyDown={(e) => {
                                if (e.target !== e.currentTarget) return;
                                if (e.key === 'Enter' || e.key === ' ') {
                                  e.preventDefault();
                                  setSelectedAuditId(row.id);
                                }
                              }}
                              className={`group transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent-ring ${
                                isRowSelected ? 'bg-accent-soft/45' : 'hover:bg-hover/70'
                              }`}
                            >
                              {/* 1. Time */}
                              <td
                                title={formatAuditTimeFull(row.started_at)}
                                className="py-3 pr-3 pl-4 font-mono text-[11.5px] whitespace-nowrap text-fg-muted tabular-nums"
                              >
                                {formatAuditTimeShort(row.started_at)}
                              </td>

                              {/* 2. User (team / global) */}
                              {showUserColumn && (
                                <td className="px-3 py-3 whitespace-nowrap">
                                  <div className="flex max-w-[130px] items-center gap-1.5">
                                    <Avatar
                                      name={actorLabel}
                                      seed={row.user_id || actorLabel}
                                      size={18}
                                    />
                                    <span className="truncate text-[12px] text-fg">
                                      {actorLabel}
                                    </span>
                                  </div>
                                </td>
                              )}

                              {/* 2b. Client IP (global only) */}
                              {showClientIpColumn && (
                                <td className="px-3 py-3 font-mono text-[11px] whitespace-nowrap text-fg-muted tabular-nums">
                                  {row.client_ip || '—'}
                                </td>
                              )}

                          {/* 3. Category & Model */}
                          <td className="px-3 py-3 whitespace-nowrap">
                            <div className="flex items-center gap-1.5">
                              <span
                                className="inline-flex shrink-0 items-center gap-1 rounded-full border px-1.5 py-0.5 text-[10.5px] leading-none font-medium text-fg"
                                style={{
                                  backgroundColor: `color-mix(in srgb, ${catMeta.colorVar} 13%, transparent)`,
                                  borderColor: `color-mix(in srgb, ${catMeta.colorVar} 28%, transparent)`,
                                }}
                              >
                                <span
                                  className="h-1.5 w-1.5 rounded-full"
                                  style={{ backgroundColor: catMeta.colorVar }}
                                />
                                {catMeta.shortLabel}
                              </span>
                              <span
                                title={row.model_id}
                                className="max-w-[170px] truncate font-mono text-[11.5px] font-medium text-fg"
                              >
                                {row.model_id}
                              </span>
                            </div>
                          </td>

                          {/* 4. Project / Canvas */}
                          <td className="px-3 py-3">
                            <div className="max-w-[168px]">
                              {folderName && (
                                <div className="flex items-center gap-1 truncate text-[10.5px] text-fg-faint">
                                  <FolderOpen className="h-2.5 w-2.5 shrink-0" />
                                  <span className="truncate">{folderName}</span>
                                </div>
                              )}
                              {row.canvas_id ? (
                                <button
                                  type="button"
                                  title={`${labelFor("打开画布")} · ${canvasTitle || row.canvas_id}`}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    if (row.canvas_id) void handleOpenCanvas(row.canvas_id);
                                  }}
                                  className="inline-flex max-w-full items-center gap-0.5 text-left text-[12px] font-medium text-fg transition-colors hover:text-accent hover:underline cursor-pointer"
                                >
                                  <span className="truncate">
                                    {canvasTitle || labelFor("未命名画布")}
                                  </span>
                                  <ArrowUpRight className="h-3 w-3 shrink-0 opacity-55" />
                                </button>
                              ) : (
                                <span className="text-[12px] text-fg-faint">
                                  {canvasTitle || '—'}
                                </span>
                              )}
                            </div>
                          </td>

                          {/* 5. Input Summary */}
                          <td className="px-3 py-3">
                            <div
                              title={row.input_summary || undefined}
                              className="max-w-[200px] truncate text-[12px] text-fg-muted"
                            >
                              {row.input_summary?.trim() || '—'}
                            </div>
                          </td>

                          {/* 6. Core Params / Usage */}
                          <td className="px-3 py-3 whitespace-nowrap">
                            {usagePills.length > 0 ? (
                              <div className="flex flex-wrap items-center gap-1">
                                {usagePills.map((pill, idx) => (
                                  <span
                                    key={idx}
                                    className="inline-flex items-center rounded-[6px] border border-line bg-control/70 px-1.5 py-0.5 font-mono text-[10.5px] text-fg-muted tabular-nums"
                                  >
                                    {pill}
                                  </span>
                                ))}
                              </div>
                            ) : (
                              <span className="text-fg-faint">—</span>
                            )}
                          </td>

                          {/* 7. Third-Party Vendor ID */}
                          <td className="px-3 py-3 whitespace-nowrap">
                            {vendorId ? (
                              <div className="inline-flex max-w-[136px] items-center gap-1 rounded-[6px] border border-line/70 bg-control/45 px-1.5 py-0.5">
                                <span
                                  title={vendorId}
                                  className="truncate font-mono text-[11px] text-fg-muted"
                                >
                                  {vendorId}
                                </span>
                                <button
                                  type="button"
                                  title={labelFor("复制第三方 ID")}
                                  aria-label={labelFor("复制第三方 ID")}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    void handleCopyVendorId(vendorId);
                                  }}
                                  className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-[4px] text-fg-faint hover:bg-hover hover:text-fg cursor-pointer"
                                >
                                  <Copy className="h-2.5 w-2.5" />
                                </button>
                              </div>
                            ) : (
                              <span className="text-fg-faint">—</span>
                            )}
                          </td>

                          {/* 8. Latency & Status */}
                          <td className="px-3 py-3 whitespace-nowrap">
                            <div className="flex items-center gap-1.5 tabular-nums">
                              <Badge tone={statusMeta.tone}>{statusMeta.label}</Badge>
                              <span className="font-mono text-[11.5px] text-fg-muted">
                                {formatLatency(row.latency_ms)}
                              </span>
                            </div>
                          </td>

                          {/* 9. Cost */}
                          <td className="py-3 pr-4 pl-3 text-right whitespace-nowrap">
                            <div className="inline-flex items-center justify-end gap-1.5 tabular-nums">
                              <span className="font-mono text-[12px] font-semibold text-fg">
                                {chargeText(row.cost_cny, row.status, row.cost_basis)}
                              </span>
                              {(row.cost_basis !== 'zero' || row.status === 'running') && (
                                <span
                                  title={basisMeta.full}
                                  className={`inline-flex h-4 min-w-[16px] items-center justify-center rounded-[4px] border px-1 text-[9.5px] leading-none font-medium ${
                                    basisMeta.tone === 'ok'
                                      ? 'border-ok/30 bg-ok/12 text-ok'
                                      : basisMeta.tone === 'warn'
                                        ? 'border-warn/30 bg-warn/12 text-warn'
                                        : 'border-line bg-control text-fg-muted'
                                  }`}
                                >
                                  {basisMeta.short}
                                </span>
                              )}
                              {row.key_source === 'byok' && (
                                <span
                                  title={labelFor("使用用户自备 API Key")}
                                  className="inline-flex h-4 items-center rounded-[4px] border border-accent/30 bg-accent-soft px-1 font-mono text-[9.5px] leading-none font-medium text-accent"
                                >
                                  {labelFor("自备密钥")}
                                </span>
                              )}
                            </div>
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>

              {/* Pagination Footer */}
              <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line bg-control/25 px-4 py-3 text-[12px] text-fg-muted">
                <div className="tabular-nums">
                  {labelFor("共")} <strong className="font-semibold text-fg">{formatInt(totalItems)}</strong>
                  {copy(' 条 · 第 ', ' 條 · 第 ', ' · Page ')}<strong className="font-semibold text-fg">{page}</strong> / {totalPages}
                  {copy(' 页',' 頁','')}
                </div>

                <div className="flex items-center gap-1.5">
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={page <= 1 || logsLoading}
                    icon={<ChevronLeft className="h-3.5 w-3.5" />}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                  >
                    {labelFor("上一页")}
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={page >= totalPages || logsLoading}
                    onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                  >
                    <span>{labelFor("下一页")}</span>
                    <ChevronRight className="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
            </section>
            </>
          )}
        </div>
      </main>

      {/* Right Slide-Over Detail Drawer */}
      <AuditDetailDrawer
        auditId={selectedAuditId}
        scope={scope}
        teamId={scope === 'team' ? selectedTeamId : null}
        onClose={() => setSelectedAuditId(null)}
        onInspectRun={runId => {
          handleResetFilters();
          setRunFilter(runId);
          setSelectedAuditId(null);
        }}
        onSelectAuditId={(nextId) => setSelectedAuditId(nextId)}
        onOpenCanvas={handleOpenCanvas}
      />
    </div>
  );
}
