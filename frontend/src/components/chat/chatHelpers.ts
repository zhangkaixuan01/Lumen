import { createElement } from 'react';
import { FileText, Image as ImageIcon, Music, TimerOff, Video } from 'lucide-react';
import type {
  AgentChangesetSummary,
  NodeModality,
  ReceptionMessage,
} from '@/types/canvas';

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

export const MODALITY_ICONS: Record<NodeModality, typeof ImageIcon> = {
  text: FileText,
  image: ImageIcon,
  video: Video,
  audio: Music,
};

export const MODALITY_DOT_COLORS: Record<NodeModality, string> = {
  text: 'var(--lm-mod-text)',
  image: 'var(--lm-mod-image)',
  video: 'var(--lm-mod-video)',
  audio: 'var(--lm-mod-audio)',
};

export const QUICK_REACTIONS = ['👍', '❤️', '🔥', '✨'];

export function formatHm(iso: string): string {
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  } catch {
    return '';
  }
}

export function formatTokens(n: number): string {
  if (!Number.isFinite(n) || n <= 0) return '0';
  if (n >= 10000) return `${Math.round(n / 1000)}K`;
  if (n >= 1000) return `${(n / 1000).toFixed(1)}K`;
  return String(Math.round(n));
}

export function formatCostCny(cny: number): string {
  if (!Number.isFinite(cny) || cny <= 0) return '0.00';
  if (cny < 0.01) return cny.toFixed(4);
  return cny.toFixed(2);
}

export function buildChangesetSummaryParts(summary?: AgentChangesetSummary): string[] {
  if (!summary) return [];
  const parts: string[] = [];
  if (summary.created > 0) parts.push(`新建 ${summary.created}`);
  if (summary.updated > 0) parts.push(`修改 ${summary.updated}`);
  if (summary.deleted > 0) parts.push(`删除 ${summary.deleted}`);
  if (summary.connected > 0) parts.push(`连线 ${summary.connected}`);
  if (summary.grouped > 0) parts.push(`打组 ${summary.grouped}`);
  if (summary.layout > 0) parts.push(`排版 ${summary.layout}`);
  if (summary.generated > 0) parts.push(`生成 ${summary.generated}`);
  return parts;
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
