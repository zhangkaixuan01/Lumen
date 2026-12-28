import { usePreferencesStore } from '@/store/usePreferencesStore';
import { labelFor } from '@/lib/auditLabels';
import type {
  AuditLogDetail,
  AuditLogItem,
  AuditNamedOption,
  AuditRankingItem,
  AuditTrendBucketEntry,
} from '@/lib/api';
import { parseUtcMs } from '@/lib/formatTime';

export interface CategoryMeta {
  label: string;
  shortLabel: string;
  colorVar: string;
  bucket: 'llm' | 'image' | 'video' | 'audio' | 'other';
}

export const CATEGORY_META: Record<string, CategoryMeta> = {
  agent_chat: {
    get label() { return labelFor("Agent 对话"); },
    shortLabel: 'Agent',
    colorVar: 'var(--lm-mod-text)',
    bucket: 'llm',
  },
  text_gen: {
    get label() { return labelFor("文本生成"); },
    get shortLabel() { return labelFor("文本"); },
    colorVar: 'var(--lm-mod-text)',
    bucket: 'llm',
  },
  vlm: {
    get label() { return labelFor("视觉理解"); },
    shortLabel: 'VLM',
    colorVar: 'var(--lm-info)',
    bucket: 'llm',
  },
  polish: {
    get label() { return labelFor("提示词润色"); },
    get shortLabel() { return labelFor("润色"); },
    colorVar: 'var(--lm-mod-text)',
    bucket: 'llm',
  },
  image: {
    get label() { return labelFor("生图"); },
    get shortLabel() { return labelFor("生图"); },
    colorVar: 'var(--lm-mod-image)',
    bucket: 'image',
  },
  video: {
    get label() { return labelFor("生视频"); },
    get shortLabel() { return labelFor("视频"); },
    colorVar: 'var(--lm-mod-video)',
    bucket: 'video',
  },
  audio: {
    get label() { return labelFor("音频生成"); },
    get shortLabel() { return labelFor("音频"); },
    colorVar: 'var(--lm-mod-audio)',
    bucket: 'audio',
  },
  asr: {
    get label() { return labelFor("语音识别"); },
    shortLabel: 'ASR',
    colorVar: 'var(--lm-mod-audio)',
    bucket: 'audio',
  },
  web_search: {
    get label() { return labelFor("联网搜索"); },
    get shortLabel() { return labelFor("搜索"); },
    colorVar: 'var(--lm-warn)',
    bucket: 'other',
  },
  mcp_tool: {
    get label() { return labelFor("外部连接器"); },
    shortLabel: 'MCP',
    colorVar: 'var(--lm-info)',
    bucket: 'other',
  },
};

export const TREND_BUCKETS = [
  { key: 'llm', label: 'LLM', colorVar: 'var(--lm-mod-text)' },
  { key: 'image', get label() { return labelFor("生图"); }, colorVar: 'var(--lm-mod-image)' },
  { key: 'video', get label() { return labelFor("生视频"); }, colorVar: 'var(--lm-mod-video)' },
  { key: 'audio', get label() { return labelFor("音频"); }, colorVar: 'var(--lm-mod-audio)' },
  { key: 'other', get label() { return labelFor("其他"); }, colorVar: 'var(--lm-fg-faint)' },
] as const;

export function getCategoryMeta(category: string): CategoryMeta {
  const key = (category || '').trim().toLowerCase();
  if (CATEGORY_META[key]) return CATEGORY_META[key];
  return {
    label: category || labelFor("其他"),
    shortLabel: category || labelFor("其他"),
    colorVar: 'var(--lm-fg-faint)',
    bucket: 'other',
  };
}

export function getStatusMeta(status: string): {
  label: string;
  tone: 'ok' | 'danger' | 'info' | 'neutral';
} {
  const s = (status || '').trim().toLowerCase();
  if (s === 'success') return { label: labelFor("成功"), tone: 'ok' };
  if (s === 'failed') return { label: labelFor("失败"), tone: 'danger' };
  if (s === 'running') return { label: labelFor("进行中"), tone: 'info' };
  if (s === 'cancelled') return { label: labelFor("已取消"), tone: 'neutral' };
  return { label: status || labelFor("未知"), tone: 'neutral' };
}

export function getCostBasisMeta(
  basis: string,
  status?: string,
  errorCode?: string | null,
  note?: unknown,
): {
  short: string;
  full: string;
  tone: 'ok' | 'warn' | 'neutral';
} {
  const b = (basis || '').trim().toLowerCase();
  if (status === 'running' || b === 'pending') {
    return { short: labelFor("待结算"), full: labelFor("调用进行中，费用待结算"), tone: 'neutral' };
  }
  if (b === 'exact_usage') {
    return { short: labelFor("按用量"), full: labelFor("按厂商真实用量精确结算"), tone: 'ok' };
  }
  if (b === 'estimated') {
    return { short: labelFor("估算"), full: labelFor("参数估算"), tone: 'warn' };
  }
  if (b === 'unknown') {
    if (errorCode === 'worker_crash_orphan') {
      return { short: labelFor("未知"), full: labelFor("执行进程中断，费用未知，请核对供应商账单"), tone: 'warn' };
    }
    return {
      short: labelFor("未知"),
      full: note === 'no_exact_pricing_table' ? labelFor("暂无可用费率，费用未知") : labelFor("费用未知，请核对供应商账单"),
      tone: 'neutral',
    };
  }
  return { short: labelFor("零"), full: labelFor("未计费"), tone: 'neutral' };
}

export function getProviderLabel(provider: string): string {
  const p = (provider || '').trim().toLowerCase();
  if (p === 'deepseek') return 'DeepSeek';
  if (p === 'volcengine' || p === 'ark' || p === 'doubao') return labelFor("火山引擎");
  if (p === 'dashscope' || p === 'bailian') return labelFor("阿里云百炼");
  if (p === 'minimax' || p === 'hailuo') return 'MiniMax';
  if (p === 'kling' || p === 'klingai') return labelFor("可灵 Kling");
  if (p === 'openai') return 'OpenAI';
  if (p === 'mcp') return labelFor("外部 MCP");
  return provider || '—';
}

export function formatCostCny(value: number | null | undefined, detailed = false): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num) || num <= 0) return '¥0.0000';
  if (num < 0.000001) return '<¥0.000001';
  if (num < 0.0001) {
    return detailed ? `¥${num.toFixed(6)}` : `¥${num.toFixed(6)}`;
  }
  if (num >= 1000) {
    return `¥${num.toLocaleString(usePreferencesStore.getState().locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  return `¥${num.toFixed(4)}`;
}

export function formatCompactNumber(value: number | null | undefined): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num) || num <= 0) return '0';
  if (num >= 1_000_000_000) return `${(num / 1_000_000_000).toFixed(2)}B`;
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`;
  return Math.round(num).toLocaleString(usePreferencesStore.getState().locale);
}

export function formatInt(value: number | null | undefined): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return '0';
  return Math.round(num).toLocaleString(usePreferencesStore.getState().locale);
}

export function normalizeRatePercent(
  rawRate: number | null | undefined,
  numerator: number,
  denominator: number,
): number {
  const num = Number(rawRate);
  if (denominator <= 0) {
    if (!Number.isFinite(num) || num <= 0) return 0;
    return num > 1 ? Math.min(100, num) : Math.min(100, num * 100);
  }
  const expectedRatio = Math.max(0, Math.min(1, numerator / denominator));
  const expectedPct = expectedRatio * 100;
  if (!Number.isFinite(num)) return expectedPct;
  if (num > 1) return Math.min(100, num);
  if (Math.abs(num - expectedRatio) <= Math.abs(num - expectedPct)) {
    return Math.min(100, num * 100);
  }
  return Math.min(100, Math.max(0, num));
}

export function formatLatency(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(Number(ms))) return '—';
  const v = Math.max(0, Number(ms));
  if (Math.round(v) < 1000) return `${Math.round(v)}ms`;
  if (v < 59_950) return `${(v / 1000).toFixed(1)}s`;
  const totalSecs = Math.round(v / 1000);
  const mins = Math.floor(totalSecs / 60);
  const secs = totalSecs % 60;
  return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
}

export function formatDurationSec(sec: number | null | undefined): string {
  if (sec === null || sec === undefined || !Number.isFinite(Number(sec)) || Number(sec) <= 0) {
    return '0s';
  }
  const v = Number(sec);
  if (v < 59.95) {
    return Number.isInteger(v) ? `${v}s` : `${v.toFixed(1)}s`;
  }
  const totalSecs = Math.round(v);
  const mins = Math.floor(totalSecs / 60);
  const rem = totalSecs % 60;
  return rem > 0 ? `${mins}m ${rem}s` : `${mins}m`;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

export function formatAuditTimeShort(iso?: string | null): string {
  const ms = parseUtcMs(iso);
  if (!ms) return '—';
  const locale = usePreferencesStore.getState().locale;
  if (locale !== 'zh-CN') return new Intl.DateTimeFormat(locale, {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  }).format(ms);
  const d = new Date(ms);
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

export function formatAuditTimeFull(iso?: string | null): string {
  const ms = parseUtcMs(iso);
  if (!ms) return '—';
  const locale = usePreferencesStore.getState().locale;
  if (locale !== 'zh-CN') return new Intl.DateTimeFormat(locale, {
    year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  }).format(ms);
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

export function normalizeStringOption(
  item: string | AuditNamedOption,
): { value: string; label: string } | null {
  if (typeof item === 'string') {
    const clean = item.trim();
    return clean ? { value: clean, label: clean } : null;
  }
  const val = String(item.value ?? item.id ?? item.name ?? item.label ?? '').trim();
  if (!val) return null;
  const lbl = String(item.label ?? item.name ?? item.title ?? item.value ?? item.id ?? val).trim();
  return { value: val, label: lbl };
}

export function getRankingCost(item: AuditRankingItem): number {
  const v = item.total_cost_cny ?? item.cost_cny ?? 0;
  return Number.isFinite(Number(v)) ? Number(v) : 0;
}

export function getRankingCalls(item: AuditRankingItem): number {
  const v = item.total_calls ?? item.calls ?? 0;
  return Number.isFinite(Number(v)) ? Number(v) : 0;
}

export function getRankingLabel(
  item: AuditRankingItem,
  kind: 'model' | 'canvas' | 'user',
): string {
  if (kind === 'model') {
    return item.model_id || item.label || item.name || item.key || labelFor("未知模型");
  }
  if (kind === 'canvas') {
    return item.canvas_title || item.label || item.name || item.canvas_id || labelFor("未关联画布");
  }
  return item.nickname || item.username || item.label || item.name || item.user_id || labelFor("未知用户");
}

export function getTrendBucketValue(
  entry: AuditTrendBucketEntry | undefined,
  metric: 'cost' | 'calls',
): number {
  if (entry === undefined || entry === null) return 0;
  if (typeof entry === 'number') {
    return Number.isFinite(entry) ? Math.max(0, entry) : 0;
  }
  const raw = metric === 'cost' ? entry.cost_cny : entry.calls;
  const num = Number(raw ?? 0);
  return Number.isFinite(num) ? Math.max(0, num) : 0;
}

export function getLogFolderName(item: AuditLogItem): string | null {
  return (item.folder_name || item.folder_name_snapshot || '').trim() || null;
}

export function getLogCanvasTitle(item: AuditLogItem): string | null {
  return (item.canvas_title || item.canvas_title_snapshot || '').trim() || null;
}

export function getLogNodeTitle(item: AuditLogItem): string | null {
  return (item.node_title || item.node_title_snapshot || '').trim() || null;
}

export function getLogActorName(item: AuditLogItem): string {
  return (item.nickname || item.username || item.username_snapshot || item.user_id || '').trim() || '—';
}

export function getRankingFilterId(
  item: AuditRankingItem,
  kind: 'model' | 'canvas' | 'user',
): string | null {
  if (kind === 'model') {
    if (item.model_id) return item.model_id;
    if (item.label) return item.label;
    if (item.key) {
      const idx = item.key.indexOf(':');
      return idx >= 0 ? item.key.slice(idx + 1) : item.key;
    }
    return item.id || null;
  }
  if (kind === 'canvas') return item.canvas_id || item.key || item.id || null;
  return item.user_id || item.key || item.id || null;
}

export function buildUsageSummaryPills(item: AuditLogItem): string[] {
  const pills: string[] = [];
  const cat = (item.category || '').toLowerCase();
  const params = item.params && typeof item.params === 'object' ? item.params : {};

  if (cat === 'video') {
    const res = params.resolution ?? params.SR;
    const dur = item.duration_sec ?? params.duration;
    const resStr = typeof res === 'string' && res.trim() ? res.trim() : '';
    const durNum = dur !== null && dur !== undefined && String(dur).trim() !== '' ? Number(dur) : NaN;
    const durStr = Number.isFinite(durNum) && durNum > 0 ? formatDurationSec(durNum) : '';
    if (resStr && durStr) {
      pills.push(`${resStr} · ${durStr}`);
    } else if (resStr) {
      pills.push(resStr);
    } else if (durStr) {
      pills.push(durStr);
    }
    if (params.is_draft || params.draft) {
      pills.push(labelFor("样片"));
    }
    const klingMode = String(params.kling_mode || params.mode || '')
      .trim()
      .toLowerCase();
    if (klingMode === 'pro') {
      pills.push(labelFor("高品质 pro"));
    } else if (klingMode === 'std') {
      pills.push(labelFor("标准 std"));
    }
    if (item.billing_tokens > 0) {
      pills.push(`${formatCompactNumber(item.billing_tokens)} vid-tok`);
    }
    return pills;
  }

  if (cat === 'image') {
    const size = params.size ?? params.resolution;
    const sizeStr = typeof size === 'string' && size.trim() ? size.trim().toUpperCase() : '';
    const cnt = item.media_count > 0 ? `${item.media_count} ${labelFor('张')}` : '';
    if (sizeStr && cnt) {
      pills.push(`${sizeStr} · ${cnt}`);
    } else if (sizeStr) {
      pills.push(sizeStr);
    } else if (cnt) {
      pills.push(cnt);
    }
    if (params.layer_decomposition) {
      pills.push(labelFor("分层"));
    }
    return pills;
  }

  if (cat === 'audio' || cat === 'asr') {
    if (item.duration_sec && item.duration_sec > 0) {
      pills.push(formatDurationSec(item.duration_sec));
    }
    const taskType = String(params.audio_task_type || params.purpose || '').trim().toLowerCase();
    if (taskType) {
      const map: Record<string, string> = {
        voice: labelFor("人声"),
        tts: labelFor("配音"),
        speech: labelFor("配音"),
        music: labelFor("音乐"),
        song: labelFor("歌曲"),
        bgm: labelFor("配乐"),
        sfx: labelFor("音效"),
        dubbing: labelFor("翻配"),
        dub: labelFor("翻配"),
        translate_dub: labelFor("翻配"),
        separate: labelFor("分轨"),
        split: labelFor("分轨"),
        stems: labelFor("分轨"),
      };
      pills.push(map[taskType] || taskType);
    }
    if (params.is_instrumental) {
      pills.push(labelFor("纯音乐"));
    }
    if (item.media_count > 1) {
      pills.push(`${item.media_count} ${labelFor('轨')}`);
    }
    return pills;
  }

  if (cat === 'web_search') {
    const count = Math.max(0, Number(item.media_count ?? 0));
    pills.push(`${count} ${labelFor('次检索')}`);
    return pills;
  }

  if (cat === 'mcp_tool') {
    const rawTransport = String(params.transport || '')
      .trim()
      .toLowerCase();
    if (rawTransport === 'sse') {
      pills.push('SSE');
    } else if (rawTransport === 'streamable_http') {
      pills.push('Streamable HTTP');
    } else if (rawTransport === 'auto') {
      pills.push('Auto');
    }
    const mediaCount = Math.max(0, Number(item.media_count ?? 0));
    if (mediaCount > 0) {
      pills.push(`${labelFor('转存')} ${mediaCount} ${labelFor('项媒体')}`);
    }
    return pills;
  }

  // LLM / agent_chat / text_gen / vlm / polish
  if (item.input_tokens > 0 || item.output_tokens > 0) {
    const parts: string[] = [];
    if (item.input_tokens > 0) {
      parts.push(`in ${formatCompactNumber(item.input_tokens)}`);
    }
    if (item.cache_read_tokens > 0) {
      parts.push(`${labelFor('命中')} ${formatCompactNumber(item.cache_read_tokens)}`);
    }
    if (item.output_tokens > 0) {
      parts.push(`out ${formatCompactNumber(item.output_tokens)}`);
    }
    if (parts.length > 0) pills.push(parts.join(' · '));
  }
  if (item.reasoning_tokens && item.reasoning_tokens > 0) {
    pills.push(`${labelFor('思考')} ${formatCompactNumber(item.reasoning_tokens)}`);
  }
  return pills;
}

export interface ExtractedMediaRef {
  kind: 'image' | 'video' | 'audio' | 'link';
  url: string;
  label: string;
}

const URL_RE = /^(https?:\/\/|\/static\/|\/api\/)/i;
const IMAGE_EXT_RE = /\.(png|jpe?g|webp|gif|bmp|avif)(\?.*)?$/i;
const VIDEO_EXT_RE = /\.(mp4|webm|mov|m4v)(\?.*)?$/i;
const AUDIO_EXT_RE = /\.(mp3|wav|ogg|m4a|flac|aac|opus)(\?.*)?$/i;

function inferMediaKind(url: string, keyHint: string): 'image' | 'video' | 'audio' | 'link' {
  const hint = keyHint.toLowerCase();
  if (IMAGE_EXT_RE.test(url)) return 'image';
  if (VIDEO_EXT_RE.test(url)) return 'video';
  if (AUDIO_EXT_RE.test(url)) return 'audio';
  if (hint.includes('image') || hint.includes('frame') || hint.includes('cover') || hint.includes('thumb')) {
    return 'image';
  }
  if (hint.includes('video')) return 'video';
  if (hint.includes('audio') || hint.includes('voice') || hint.includes('music')) return 'audio';
  return 'link';
}

export function extractMediaRefs(
  payload: Record<string, unknown> | null | undefined,
  maxItems = 12,
): ExtractedMediaRef[] {
  if (!payload || typeof payload !== 'object') return [];
  const results: ExtractedMediaRef[] = [];
  const seen = new Set<string>();

  const walk = (val: unknown, keyHint: string, depth: number) => {
    if (results.length >= maxItems || depth > 4 || val === null || val === undefined) return;
    if (typeof val === 'string') {
      const clean = val.trim();
      if (URL_RE.test(clean) && !seen.has(clean)) {
        seen.add(clean);
        results.push({
          kind: inferMediaKind(clean, keyHint),
          url: clean,
          label: keyHint || 'media',
        });
      }
      return;
    }
    if (Array.isArray(val)) {
      for (const item of val) {
        if (results.length >= maxItems) break;
        walk(item, keyHint, depth + 1);
      }
      return;
    }
    if (typeof val === 'object') {
      const rec = val as Record<string, unknown>;
      const hasPrimaryUrl = ['url', 'image_url', 'video_url', 'audio_url', 'asset_url'].some(
        (pk) => typeof rec[pk] === 'string' && URL_RE.test(String(rec[pk]).trim()),
      );
      for (const [k, v] of Object.entries(rec)) {
        if (results.length >= maxItems) break;
        const lowK = k.toLowerCase();
        if (
          hasPrimaryUrl &&
          (lowK === 'thumbnail_url' || lowK === 'thumb_url' || lowK === 'thumbnail')
        ) {
          continue;
        }
        walk(v, k, depth + 1);
      }
    }
  };

  walk(payload, '', 0);
  return results;
}

export function extractFullPromptText(detail: AuditLogDetail): string {
  const payload = detail.input_payload;
  if (payload && typeof payload === 'object') {
    const directKeys = [
      'prompt',
      'user_prompt',
      'goal',
      'draft_prompt',
      'first_message',
      'text',
      'query',
      'input',
      'content',
      'instruction',
    ];
    for (const k of directKeys) {
      const v = payload[k];
      if (typeof v === 'string' && v.trim()) {
        return v.trim();
      }
    }
    if (Array.isArray(payload.messages) && payload.messages.length > 0) {
      const parts: string[] = [];
      for (const msg of payload.messages) {
        if (msg && typeof msg === 'object') {
          const rec = msg as Record<string, unknown>;
          const role = typeof rec.role === 'string' ? rec.role : '';
          const content =
            typeof rec.content === 'string'
              ? rec.content
              : Array.isArray(rec.content)
                ? rec.content
                    .map((c) =>
                      typeof c === 'string'
                        ? c
                        : c && typeof c === 'object' && typeof (c as Record<string, unknown>).text === 'string'
                          ? String((c as Record<string, unknown>).text)
                          : '',
                    )
                    .filter(Boolean)
                    .join('\n')
                : '';
          if (content.trim()) {
            parts.push(role ? `[${role}] ${content.trim()}` : content.trim());
          }
        }
      }
      if (parts.length > 0) return parts.join('\n\n');
    }
  }
  return (detail.input_summary || '').trim();
}

export interface PricingBreakdownRow {
  label: string;
  value: string;
}

export function buildPricingBreakdownRows(detail: AuditLogDetail): PricingBreakdownRow[] {
  const rows: PricingBreakdownRow[] = [];
  const pd = detail.pricing_detail && typeof detail.pricing_detail === 'object' ? detail.pricing_detail : {};
  const meter = String(pd.meter || '').trim();
  if (typeof pd.version === 'string') rows.push({ label: labelFor("计价版本"), value: pd.version });

  if (meter === 'deepseek_tokens') {
    const tier = String(pd.model_tier || detail.model_id);
    const win = pd.window === 'peak' ? labelFor("高峰时段 (标准价)") : labelFor("低峰时段 (5折)");
    rows.push({ label: labelFor("计费模型 & 时段"), value: `${tier} · ${win}` });
    const uncached = Number(pd.uncached_input_tokens ?? Math.max(0, detail.input_tokens - detail.cache_read_tokens));
    const cached = Number(pd.cache_read_tokens ?? detail.cache_read_tokens);
    const out = Number(pd.output_tokens ?? detail.output_tokens);
    rows.push({
      label: labelFor("未命中输入 Token"),
      value: `${formatInt(uncached)} tok × ¥${pd.cache_miss_rate_per_1m ?? '—'}/M`,
    });
    rows.push({
      label: labelFor("缓存命中输入 Token"),
      value: `${formatInt(cached)} tok × ¥${pd.cache_hit_rate_per_1m ?? '—'}/M`,
    });
    rows.push({
      label: labelFor("输出 Token"),
      value: `${formatInt(out)} tok × ¥${pd.output_rate_per_1m ?? '—'}/M`,
    });
  } else if (meter.endsWith('_tokens') && meter !== 'seedance_completion_tokens') {
    const modelLabel = pd.served_model || pd.model_tier;
    if (modelLabel) {
      rows.push({ label: labelFor("计费模型档位"), value: String(modelLabel) });
    }
    const audioIn = Number(pd.audio_input_tokens ?? 0);
    const totalUncached = Number(
      pd.uncached_input_tokens ?? Math.max(0, detail.input_tokens - detail.cache_read_tokens),
    );
    const textUncached = Number(
      pd.text_input_tokens ??
        pd.non_audio_input_tokens ??
        (audioIn > 0 ? Math.max(0, totalUncached - audioIn) : totalUncached),
    );
    const cached = Number(pd.cache_read_tokens ?? detail.cache_read_tokens);
    const out = Number(pd.output_tokens ?? detail.output_tokens);
    const textRate = pd.input_rate_per_1m ?? pd.text_input_rate_per_1m ?? pd.cache_miss_rate_per_1m;
    rows.push({
      label: audioIn > 0 ? labelFor("文本/视觉未命中输入 Token") : labelFor("未命中输入 Token"),
      value: `${formatInt(textUncached)} tok${textRate !== undefined ? ` × ¥${textRate}/M` : ''}`,
    });
    if (audioIn > 0) {
      rows.push({
        label: labelFor("音频输入 Token"),
        value: `${formatInt(audioIn)} tok${pd.audio_input_rate_per_1m !== undefined ? ` × ¥${pd.audio_input_rate_per_1m}/M` : ''}`,
      });
    }
    if (cached > 0) {
      rows.push({
        label: labelFor("缓存命中 Token"),
        value: `${formatInt(cached)} tok${pd.cache_hit_rate_per_1m !== undefined ? ` × ¥${pd.cache_hit_rate_per_1m}/M` : ''}`,
      });
    }
    rows.push({
      label: labelFor("输出 Token"),
      value: `${formatInt(out)} tok${pd.output_rate_per_1m !== undefined ? ` × ¥${pd.output_rate_per_1m}/M` : ''}`,
    });
  } else if (
    meter === 'generated_images' ||
    meter === 'media_count' ||
    meter === 'dashscope_images' ||
    meter === 'bailian_images'
  ) {
    rows.push({
      label: labelFor("结算方式"),
      value:
        meter === 'generated_images' || meter === 'dashscope_images' || meter === 'bailian_images'
          ? labelFor("按厂商实际生成张数")
          : labelFor("按输出张数估算"),
    });
    const resDesc = pd.size
      ? String(pd.size)
      : pd.resolution_4k
        ? '4K'
        : labelFor('标准 (≤2K)');
    rows.push({
      label: labelFor("档位 & 分辨率"),
      value: `${pd.model_tier || detail.model_id || 'standard'} · ${resDesc}`,
    });
    rows.push({
      label: labelFor("张数 × 单价"),
      value: `${pd.images ?? detail.media_count ?? 1} ${labelFor('张')} × ¥${pd.unit_cny_per_image ?? '—'}/${labelFor('单张')}`,
    });
  } else if (meter === 'seedance_completion_tokens') {
    rows.push({
      label: labelFor("计费档位"),
      value: `Seedance ${pd.model_tier || ''} · ${pd.has_video_input ? labelFor("含视频参考") : labelFor("无视频参考")}`,
    });
    rows.push({
      label: labelFor("视频计费 Token"),
      value: `${formatInt(Number(pd.completion_tokens ?? detail.billing_tokens))} tok × ¥${pd.rate_cny_per_1m_tokens ?? '—'}/M`,
    });
    if (Number(pd.web_search_calls ?? 0) > 0) {
      rows.push({ label: labelFor('附带联网搜索'), value: `${pd.web_search_calls} ${labelFor('次')}` });
    }
  } else if (
    meter === 'happywan_seconds' ||
    meter === 'happywan_caller_duration' ||
    meter === 'wan_video_seconds' ||
    meter === 'wan30_seconds' ||
    meter === 'wan22_s2v_seconds' ||
    meter === 'wan22_s2v_caller_duration' ||
    meter === 'dashscope_video_seconds' ||
    meter === 'bailian_video_seconds'
  ) {
    const midLow = String(pd.served_model || pd.model_tier || detail.model_id || '').toLowerCase();
    const familyLabel =
      midLow.includes('wan2.2-s2v') || meter.includes('s2v')
        ? labelFor('万相 Wan 2.2 S2V 数字人')
        : midLow.includes('wan3.0') || meter.includes('wan30') || meter === 'wan_video_seconds'
          ? `${labelFor('万相 Wan 3.0')}${pd.tier === 'prime' || midLow.includes('prime') ? ' Prime' : ''}`
          : `HappyWan ${pd.tier === 'prime' ? 'Prime' : 'Standard'}`;
    rows.push({
      label: labelFor("计费档位"),
      value: `${familyLabel}${pd.resolution ? ` · ${String(pd.resolution).toUpperCase()}` : ''}`,
    });
    if (pd.served_model) {
      rows.push({
        label: labelFor("实际服务模型"),
        value: `${pd.served_model}${pd.downgraded_from_prime ? labelFor("（Prime 自动降级标准版计费）") : ''}`,
      });
    }
    rows.push({
      label: labelFor("时长 × 单价"),
      value: `${pd.duration_sec ?? detail.duration_sec ?? 0}s × ¥${pd.rate_cny_per_sec ?? '—'}/${labelFor('秒')}${Number(pd.video_count ?? 1) > 1 ? ` × ${pd.video_count} ${labelFor('条')}` : ''}`,
    });
  } else if (
    meter === 'minimax_video_seconds' ||
    meter === 'minimax_video_clip' ||
    meter === 'minimax_video' ||
    meter === 'hailuo_video_clip' ||
    meter === 'hailuo_video_seconds'
  ) {
    const resLabel = pd.resolution ? ` · ${String(pd.resolution).toUpperCase()}` : '';
    rows.push({
      label: labelFor("计费模型 & 分辨率"),
      value: `${pd.model_tier || detail.model_id || 'MiniMax Hailuo'}${resLabel}`,
    });
    if (pd.unit_cny_per_clip !== undefined || pd.clip_cost_cny !== undefined) {
      const clipUnit = pd.unit_cny_per_clip ?? pd.clip_cost_cny;
      const vCnt = Number(pd.video_count ?? (detail.media_count || 1));
      rows.push({
        label: labelFor("片段规格 × 单价"),
        value: `${pd.duration_sec ?? detail.duration_sec ?? 6}s · ¥${clipUnit}/${labelFor('单条')}${vCnt > 1 ? ` × ${vCnt} ${labelFor('条')}` : ''}`,
      });
    } else {
      rows.push({
        label: labelFor("时长 × 单价"),
        value: `${pd.duration_sec ?? detail.duration_sec ?? 0}s × ¥${pd.rate_cny_per_sec ?? '—'}/${labelFor('秒')}`,
      });
    }
    if (pd.generate_audio !== undefined) {
      rows.push({ label: labelFor("原生音轨"), value: pd.generate_audio ? labelFor("开启") : labelFor("关闭") });
    }
  } else if (
    meter === 'kling_video_seconds' ||
    meter === 'kling_video' ||
    meter === 'kling_seconds'
  ) {
    const rawMode = String(pd.kling_mode ?? pd.mode ?? '').trim().toLowerCase();
    const modeLabel =
      rawMode === 'pro'
        ? labelFor("高品质 Pro (1080p)")
        : rawMode === 'std'
          ? labelFor("标准 Std (720p)")
          : pd.resolution
            ? String(pd.resolution).toUpperCase()
            : '';
    const hasSound =
      pd.sound !== undefined
        ? String(pd.sound).toLowerCase() === 'on' || pd.sound === true
        : pd.generate_audio !== undefined
          ? Boolean(pd.generate_audio)
          : undefined;
    const soundLabel =
      hasSound === undefined ? '' : hasSound ? labelFor("原生音效开启") : labelFor("静音");
    rows.push({
      label: labelFor("计费规格"),
      value: [pd.model_tier || detail.model_id || 'Kling', modeLabel, soundLabel]
        .filter(Boolean)
        .join(' · '),
    });
    rows.push({
      label: labelFor("时长 × 单价"),
      value: `${pd.duration_sec ?? detail.duration_sec ?? 0}s × ¥${pd.rate_cny_per_sec ?? '—'}/${labelFor('秒')}`,
    });
  } else if (
    meter === 'minimax_speech_characters' ||
    meter === 'minimax_tts_characters' ||
    meter === 'tts_characters' ||
    meter === 'voice_clone_characters'
  ) {
    rows.push({
      label: labelFor("计费模型"),
      value: String(pd.model_tier || detail.model_id || 'TTS'),
    });
    const chars = Number(pd.characters ?? pd.character_count ?? detail.billing_tokens ?? 0);
    if (pd.rate_cny_per_1k_chars !== undefined) {
      rows.push({
        label: labelFor("计费字数 × 单价"),
        value: `${formatInt(chars)} ${labelFor('字')} × ¥${pd.rate_cny_per_1k_chars}/${labelFor('千字')}`,
      });
    } else {
      rows.push({
        label: labelFor("计费字数 × 单价"),
        value: `${formatInt(chars)} ${labelFor('字')} × ¥${pd.rate_cny_per_10k_chars ?? '—'}/${labelFor('万字')}`,
      });
    }
  } else if (
    meter === 'minimax_music_songs' ||
    meter === 'minimax_music' ||
    meter === 'music_per_song' ||
    meter === 'per_song'
  ) {
    rows.push({
      label: labelFor("计费模型"),
      value: String(pd.model_tier || detail.model_id || 'MiniMax Music 3.0'),
    });
    const songs = Number(pd.songs ?? pd.count ?? Math.max(1, detail.media_count || 1));
    rows.push({
      label: labelFor("曲目数 × 单价"),
      value: `${formatInt(songs)} ${labelFor('首')} × ¥${pd.unit_cny_per_song ?? pd.unit_cny ?? '—'}/${labelFor('单首')}`,
    });
    if (pd.is_instrumental !== undefined) {
      rows.push({ label: labelFor("曲目类型"), value: pd.is_instrumental ? labelFor("纯音乐配乐") : labelFor("含人声歌曲") });
    }
  } else if (
    meter === 'audio_duration_ms' ||
    meter === 'audio_duration_sec' ||
    meter === 'audio_caller_duration' ||
    meter === 'voice_clone_duration'
  ) {
    rows.push({
      label: labelFor("音频时长 × 单价"),
      value: `${formatDurationSec(Number(pd.duration_sec ?? detail.duration_sec))} × ¥${pd.rate_cny_per_min ?? '—'}/${labelFor('分钟')}`,
    });
    if (pd.task_type) {
      rows.push({ label: labelFor("音频模式"), value: String(pd.task_type) });
    }
  } else if (meter === 'asr_seconds') {
    rows.push({
      label: labelFor("识别时长 × 单价"),
      value: `${formatDurationSec(Number(pd.duration_sec ?? detail.duration_sec))} × ¥${pd.rate_cny_per_sec ?? '—'}/${labelFor('秒')}`,
    });
  } else if (meter === 'per_request') {
    rows.push({
      label: labelFor("请求次数 × 单价"),
      value: `${pd.count ?? detail.media_count ?? 0} ${labelFor('次')} × ¥${pd.unit_cny ?? '—'}/${labelFor('单次')}`,
    });
  } else if (
    meter === 'text_estimate' ||
    meter === 'happywan_estimate' ||
    meter === 'seedance_estimate' ||
    meter === 'audio_estimate' ||
    meter.endsWith('_estimate')
  ) {
    const estimateLabelMap: Record<string, string> = {
      text_estimate: labelFor('文本模型参数估算（厂商未返回精确 Token 用量）'),
      happywan_estimate: labelFor('阿里百炼视频参数估算（厂商未返回精确时长）'),
      wan_video_estimate: labelFor('万相 Wan 3.0 视频参数估算（厂商未返回精确时长）'),
      wan22_s2v_estimate: labelFor('万相 Wan 2.2 S2V 数字人参数估算（厂商未返回精确时长）'),
      seedance_estimate: labelFor('Seedance 视频参数估算（厂商未返回精确计费 Token）'),
      minimax_video_estimate: labelFor('MiniMax 海螺视频参数估算（厂商未返回精确用量）'),
      kling_video_estimate: labelFor('可灵 Kling 视频参数估算（厂商未返回精确时长）'),
      minimax_speech_estimate: labelFor('MiniMax Speech 配音参数估算（按文本字数估算）'),
      minimax_music_estimate: labelFor('MiniMax Music 3.0 歌曲参数估算（按曲目数估算）'),
      voice_clone_estimate: labelFor('声音复刻配音参数估算（厂商未返回精确字数/时长）'),
      dashscope_image_estimate: labelFor('阿里百炼生图参数估算（按请求张数估算）'),
      audio_estimate: labelFor('音频生成参数估算（厂商未返回精确时长）'),
    };
    rows.push({
      label: labelFor("结算方式"),
      value: estimateLabelMap[meter] || labelFor("按请求参数估算（厂商未返回精确用量）"),
    });
    if (detail.duration_sec && detail.duration_sec > 0) {
      rows.push({ label: labelFor("参考时长"), value: formatDurationSec(detail.duration_sec) });
    }
    if (detail.media_count > 0) {
      rows.push({ label: labelFor("产出数量"), value: `${formatInt(detail.media_count)}` });
    }
  } else if (meter === 'external_mcp_byok') {
    rows.push({
      label: labelFor("计费说明"),
      value: labelFor("个人外部连接器 (BYOK，平台不计费)"),
    });
  } else if (meter === 'unknown') {
    rows.push({
      label: labelFor("结算方式"),
      value: getCostBasisMeta('unknown', detail.status, detail.error_code, pd.note).full,
    });
  } else if (pd.reason) {
    const reasonLabel = getStatusMeta(String(pd.reason)).label;
    rows.push({ label: labelFor("说明"), value: `${reasonLabel} · ${getCostBasisMeta(detail.cost_basis, detail.status, detail.error_code, pd.note).full}` });
  } else if (Object.keys(pd).length > 0) {
    const keyLabelMap: Record<string, string> = {
      meter: labelFor("计费维度"),
      model_tier: labelFor("模型档位"),
      duration_sec: labelFor("计费时长"),
      count: labelFor("计费数量"),
    };
    for (const [k, v] of Object.entries(pd)) {
      if (k === 'version') continue;
      if (v === null || v === undefined || v === '') continue;
      rows.push({
        label: keyLabelMap[k] || k,
        value: typeof v === 'object' ? JSON.stringify(v) : String(v),
      });
    }
  }

  if (detail.reasoning_tokens && detail.reasoning_tokens > 0) {
    rows.push({ label: labelFor("思考链 Reasoning Token"), value: `${formatInt(detail.reasoning_tokens)} tok` });
  }
  if (detail.input_tokens > 0 && detail.cache_read_tokens > 0) {
    const pct = ((detail.cache_read_tokens / detail.input_tokens) * 100).toFixed(1);
    rows.push({ label: labelFor('本次缓存命中率'), value: `${pct}%` });
  }

  return rows;
}

export function chargeText(cost: number, status: string, basis: string, precise = false) {
  return (status === 'running' && !cost) || basis === 'pending' || basis === 'unknown'
    ? '—' : formatCostCny(cost, precise);
}

export function aggregateChargeText(amount: number | undefined, unsettled: boolean) {
  return unsettled && !amount ? '—' : formatCostCny(amount);
}
