import { createElement, useSyncExternalStore } from 'react';
import {
  FileText,
  Image as ImageIcon,
  type LucideIcon,
  Music,
  TimerOff,
  Video,
} from 'lucide-react';
import type {
  AgentChangesetSummary,
  GenerationOutcomes,
  NodeModality,
  ReceptionMessage,
} from '@/types/canvas';

export { formatTokens } from '@/lib/formatters';

export function AgentSignalBars({ bars }: { bars: 0 | 1 | 2 | 3 }) {
  if (bars === 0) {
    return createElement(TimerOff, {
      className: 'h-3.5 w-3.5 shrink-0',
      strokeWidth: 1.75,
      'aria-hidden': 'true',
    });
  }
  return createElement(
    'svg',
    {
      width: '12',
      height: '12',
      viewBox: '0 0 14 14',
      fill: 'none',
      className: 'shrink-0',
      'aria-hidden': 'true',
    },
    createElement('rect', {
      x: '2',
      y: '8.5',
      width: '2.2',
      height: '3.5',
      rx: '0.8',
      fill: 'currentColor',
      opacity: bars >= 1 ? 1 : 0.26,
    }),
    createElement('rect', {
      x: '5.9',
      y: '5.5',
      width: '2.2',
      height: '6.5',
      rx: '0.8',
      fill: 'currentColor',
      opacity: bars >= 2 ? 1 : 0.26,
    }),
    createElement('rect', {
      x: '9.8',
      y: '2.5',
      width: '2.2',
      height: '9.5',
      rx: '0.8',
      fill: 'currentColor',
      opacity: bars >= 3 ? 1 : 0.26,
    }),
  );
}

export const MODALITY_ICONS: Record<NodeModality, LucideIcon> = {
  text: FileText,
  image: ImageIcon,
  video: Video,
  audio: Music,
};

export function getModalityIcon(modality?: string): LucideIcon {
  return MODALITY_ICONS[modality as NodeModality] ?? FileText;
}

export const QUICK_REACTIONS = ['👍', '❤️', '🔥', '✨'];

export function parseIsoTimestamp(iso?: string | null): Date | null {
  if (!iso) return null;
  const trimmed = iso.trim();
  if (!trimmed) return null;
  const normalized =
    /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(trimmed)
      ? `${trimmed.replace(' ', 'T')}Z`
      : trimmed;
  const d = new Date(normalized);
  return Number.isNaN(d.getTime()) ? null : d;
}

const HM_TIME_FORMATTER = new Intl.DateTimeFormat('zh-CN', {
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
});

export function formatHm(iso: string): string {
  try {
    const d = parseIsoTimestamp(iso);
    if (!d) return '';
    return HM_TIME_FORMATTER.format(d);
  } catch {
    return '';
  }
}

export function formatFullDateTime(iso: string): string {
  const d = parseIsoTimestamp(iso);
  if (!d) return '';
  const y = d.getFullYear();
  const mo = String(d.getMonth() + 1).padStart(2, '0');
  const da = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mi = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  return `${y}-${mo}-${da} ${hh}:${mi}:${ss}`;
}

export function formatRelativeMessageTime(iso: string, nowMs: number = Date.now()): string {
  const d = parseIsoTimestamp(iso);
  if (!d) return '';
  const diffSec = Math.floor((nowMs - d.getTime()) / 1000);
  if (diffSec < 60) return '刚刚';
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin} 分钟前`;
  const diffHour = Math.floor(diffMin / 60);
  if (diffHour < 24) return `${diffHour} 小时前`;

  const now = new Date(nowMs);
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfMsgDay = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const calendarDays = Math.round((startOfToday - startOfMsgDay) / 86_400_000);
  const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;

  if (calendarDays === 1) return `昨天 ${hm}`;
  if (calendarDays > 1 && calendarDays < 7) return `${calendarDays} 天前`;
  if (d.getFullYear() === now.getFullYear()) {
    return `${d.getMonth() + 1}月${d.getDate()}日 ${hm}`;
  }
  return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()} ${hm}`;
}

// Single shared 30-second clock so all message timestamps stay fresh with zero extra timers
const _clockListeners = new Set<() => void>();
let _clockNowMs = Date.now();
let _clockIntervalId: number | null = null;

function _subscribeRelativeClock(listener: () => void): () => void {
  _clockListeners.add(listener);
  if (_clockIntervalId === null && typeof window !== 'undefined') {
    _clockNowMs = Date.now();
    _clockIntervalId = window.setInterval(() => {
      _clockNowMs = Date.now();
      for (const fn of _clockListeners) fn();
    }, 30_000);
  }
  return () => {
    _clockListeners.delete(listener);
    if (_clockListeners.size === 0 && _clockIntervalId !== null && typeof window !== 'undefined') {
      window.clearInterval(_clockIntervalId);
      _clockIntervalId = null;
    }
  };
}

function _getRelativeClockNow(): number {
  return _clockNowMs;
}

export function RelativeMessageTime({
  iso,
  className = 'text-[11.5px] text-fg-faint tabular-nums select-none',
}: {
  iso?: string | null;
  className?: string;
}) {
  const nowMs = useSyncExternalStore(
    _subscribeRelativeClock,
    _getRelativeClockNow,
    _getRelativeClockNow,
  );
  if (!iso) return null;
  const label = formatRelativeMessageTime(iso, nowMs);
  if (!label) return null;
  return createElement(
    'time',
    {
      dateTime: iso,
      title: formatFullDateTime(iso),
      className,
    },
    label,
  );
}

export function formatCostCny(cny: number): string {
  if (!Number.isFinite(cny) || cny <= 0) return '0.00';
  if (cny < 0.00005) return '<0.0001';
  return cny.toFixed(4).replace(/(\.\d{2}\d*?)0+$/, '$1');
}

export function recordedSpend(messages: ReceptionMessage[], current: ReceptionMessage) {
  // A steering reply, stop receipt and reconciled cost may describe the same run.
  const latest = new Map<string, number>();
  for (const msg of messages) {
    if (msg.role !== 'user' && msg.runId && typeof msg.costCny === 'number' && Number.isFinite(msg.costCny)) {
      latest.set(msg.runId, msg.costCny);
    }
    if (msg.id === current.id) {
      if (!msg.runId || msg.runId !== current.runId || latest.size < 2) return null;
      return { count: latest.size, total: [...latest.values()].reduce((a, b) => a + b, 0) };
    }
  }
  return null;
}

export function generationOutcomeParts(counts?: GenerationOutcomes): string[] {
  if (!counts) return [];
  const parts = [];
  if (counts.failed) parts.push(`生成失败 ${counts.failed}`);
  if (counts.completed) parts.push(`生成成功 ${counts.completed}`);
  if (counts.skipped) parts.push(`跳过 ${counts.skipped}`);
  if (counts.cancelled) parts.push(`取消 ${counts.cancelled}`);
  if (counts.pending) parts.push(`未结束 ${counts.pending}`);
  return parts;
}

export function revertLabel(summary?: import('@/types/canvas').RevertSummary) {
  if (!summary) return '已执行撤销，详情待核';
  if (!summary.skipped) return `已撤销 ${summary.restored} 项`;
  return `${summary.restored ? '部分撤销' : '未撤销'} · 已恢复 ${summary.restored} · 保留 ${summary.skipped}`;
}

function reviewNotes(summary?: AgentChangesetSummary) {
  const notes: string[] = [];
  if (summary?.outside_group) notes.push(`组外就近放置 ${summary.outside_group}，可手动整理`);
  if (summary?.discussion_updates) notes.push(summary.discussion_updates === 1
    ? '已回复，讨论有更新，待复核' : `${summary.discussion_updates} 条已回复的讨论有更新，待复核`);
  return notes;
}

export function activityParts(summary?: AgentChangesetSummary, involved?: number) {
  const parts = involved ? [`涉及 ${involved}`] : [];
  if (summary?.content !== undefined && (summary.content || involved)) parts.push(`更新 ${summary.content}`);
  if (summary?.created) parts.push(`新增 ${summary.created}`);
  if (summary?.moved) parts.push(`移动 ${summary.moved}`);
  if (summary?.connected) parts.push(`连线 ${summary.connected}`);
  if (summary?.deleted) parts.push(`删除 ${summary.deleted}`);
  if (summary?.layout) parts.push(`排版 ${summary.layout}`);
  if (summary?.grouped) parts.push(`分组 ${summary.grouped}`);
  return [...parts, ...reviewNotes(summary)];
}

export function buildChangesetSummaryParts(summary?: AgentChangesetSummary, hasOutcomes = false): string[] {
  if (!summary) return [];
  const parts: string[] = [];
  if (summary.created > 0) parts.push(`新建 ${summary.created}`);
  if (summary.moved) parts.push(`移动 ${summary.moved}`);
  if (summary.content) parts.push('内容更新 ' + summary.content);
  else if (summary.updated > 0) parts.push(`修改 ${summary.updated}`);
  if (summary.deleted > 0) parts.push(`删除 ${summary.deleted}`);
  if (summary.connected > 0) parts.push(`连线 ${summary.connected}`);
  if (summary.grouped > 0) parts.push(`打组 ${summary.grouped}`);
  if (summary.layout > 0) parts.push(`排版 ${summary.layout}`);
  if (!hasOutcomes && summary.generated > 0) parts.push(`生成请求 ${summary.generated}`);
  return [...parts, ...reviewNotes(summary)];
}

export function stripAnnotationBreakdown(msg: ReceptionMessage): {
  cleanText: string;
  inferredMarks: number;
} {
  if (msg.displayText) {
    return { cleanText: msg.displayText, inferredMarks: msg.annotationCount ?? 0 };
  }
  const newIdx = msg.content.indexOf('\n\n画布批注说明：\n');
  const legacyIdx = msg.content.indexOf('\n\n画布圈画标注：\n');
  const idx =
    newIdx >= 0 ? (legacyIdx >= 0 ? Math.min(newIdx, legacyIdx) : newIdx) : legacyIdx;
  if (idx >= 0) {
    const head = msg.content.slice(0, idx).trim();
    const tail = msg.content.slice(idx);
    const matches = tail.match(/^\d+\.\s+\[/gm);
    return {
      cleanText: head || '按画布标记处理',
      inferredMarks: msg.annotationCount ?? (matches ? matches.length : 1),
    };
  }
  const autoMatch = msg.content.match(/^请根据我在画布上的\s*(\d+)\s*处(?:圈画)?标注/);
  if (autoMatch) {
    return {
      cleanText: '按画布标记处理',
      inferredMarks: msg.annotationCount ?? Number(autoMatch[1] || 1),
    };
  }
  return { cleanText: msg.content, inferredMarks: msg.annotationCount ?? 0 };
}

// A recorded tool step describes the request. Only the live approval card is actionable.
export function historicalStepSummary(summary: string) {
  return summary.replace(/等待确认\s*(\d+)\s*项生成/g, '曾请求确认 $1 项生成');
}
