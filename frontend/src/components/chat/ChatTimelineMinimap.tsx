import { scrollBehavior } from '@/lib/motion';
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ChevronDown, ChevronUp } from 'lucide-react';
import {
  formatHm,
  parseIsoTimestamp,
  stripAnnotationBreakdown,
} from '@/components/chat/chatHelpers';
import { LAYERS } from '@/lib/layers';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { ReceptionMessage } from '@/types/canvas';

export interface TimelineTurnEntry {
  messageId: string;
  turnNumber: number;
  question: string;
  assistantPreview: string;
  createdAt: string;
  hm: string;
  dayKey: string;
  dayLabel: string;
}

export type TimelineRailItem =
  | {
      kind: 'day';
      key: string;
      dayKey: string;
      dayLabel: string;
      timeRange: string;
      turns: TimelineTurnEntry[];
    }
  | {
      kind: 'turn';
      key: string;
      turn: TimelineTurnEntry;
    };

const WEEKDAY_ZH = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'] as const;

function getLocalDayKey(d: Date): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function formatDayLabel(d: Date, currentYear: number): string {
  const month = d.getMonth() + 1;
  const day = d.getDate();
  const wk = WEEKDAY_ZH[d.getDay()] ?? '';
  if (d.getFullYear() !== currentYear) {
    return `${d.getFullYear()}年${month}月${day}日 ${wk}`;
  }
  return `${month}月${day}日 ${wk}`;
}

const assistantPreviewCache = new WeakMap<ReceptionMessage, string>();

function summarizeAssistantPreview(raw: string): string {
  if (!raw) return '';
  const head = raw.length > 600 ? raw.slice(0, 600) : raw;
  const cleaned = head
    .replace(/```[\s\S]*?```/g, ' [代码] ')
    .replace(/!\[([^\]]*)\]\([^)]+\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/[*_~`>|]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
  return cleaned.length > 140 ? `${cleaned.slice(0, 140)}…` : cleaned;
}

function getCachedAssistantPreview(msg: ReceptionMessage): string {
  const cached = assistantPreviewCache.get(msg);
  if (cached !== undefined) return cached;
  const computed = summarizeAssistantPreview(msg.content);
  assistantPreviewCache.set(msg, computed);
  return computed;
}

function buildQuestionTitle(msg: ReceptionMessage): string {
  const { cleanText, inferredMarks } = stripAnnotationBreakdown(msg);
  const compact = cleanText.replace(/\s+/g, ' ').trim();
  if (compact) return compact;
  const attCount = msg.attachments?.length ?? 0;
  const refCount = msg.selectedNodeIds?.length ?? 0;
  if (inferredMarks > 0) return `画布批注（${inferredMarks} 处）`;
  if (attCount > 0) return `发送了 ${attCount} 份参考素材`;
  if (refCount > 0) return `引用了 ${refCount} 个画布节点`;
  return '用户消息';
}

function buildTimelineRailData(
  messages: ReceptionMessage[],
  queuedSteerIds?: ReadonlySet<string>,
): {
  items: TimelineRailItem[];
  totalTurns: number;
} {
  const now = new Date();
  const todayKey = getLocalDayKey(now);
  const currentYear = now.getFullYear();

  const turns: TimelineTurnEntry[] = [];
  let turnNumber = 0;

  for (let i = 0; i < messages.length; i += 1) {
    const m = messages[i];
    if (m.role !== 'user') continue;
    if (queuedSteerIds && queuedSteerIds.has(m.id)) continue;
    turnNumber += 1;

    // Collect the first non-empty assistant reply before the next consumed user message
    let assistantPreview = '';
    for (let j = i + 1; j < messages.length; j += 1) {
      const next = messages[j];
      if (next.role === 'user') {
        if (queuedSteerIds && queuedSteerIds.has(next.id)) continue;
        break;
      }
      if (next.role === 'assistant' && next.content?.trim()) {
        assistantPreview = getCachedAssistantPreview(next);
        break;
      }
    }

    const parsed = parseIsoTimestamp(m.createdAt);
    const isValidDate = Boolean(parsed);
    const dayKey = isValidDate ? getLocalDayKey(parsed!) : todayKey;
    const dayLabel = isValidDate ? formatDayLabel(parsed!, currentYear) : '今天';
    const hm = isValidDate ? formatHm(parsed!.toISOString()) : '';

    turns.push({
      messageId: m.id,
      turnNumber,
      question: buildQuestionTitle(m),
      assistantPreview,
      createdAt: m.createdAt,
      hm,
      dayKey,
      dayLabel,
    });
  }

  if (turns.length === 0) {
    return { items: [], totalTurns: 0 };
  }

  const items: TimelineRailItem[] = [];
  let activePastDay: {
    dayKey: string;
    dayLabel: string;
    turns: TimelineTurnEntry[];
  } | null = null;

  const flushPastDay = () => {
    if (!activePastDay || activePastDay.turns.length === 0) return;
    const firstHm = activePastDay.turns[0]?.hm || '';
    const lastHm = activePastDay.turns[activePastDay.turns.length - 1]?.hm || '';
    const timeRange =
      firstHm && lastHm && firstHm !== lastHm ? `${firstHm} – ${lastHm}` : firstHm || lastHm;
    items.push({
      kind: 'day',
      key: `day_${activePastDay.dayKey}_${activePastDay.turns[0].messageId}`,
      dayKey: activePastDay.dayKey,
      dayLabel: activePastDay.dayLabel,
      timeRange,
      turns: activePastDay.turns,
    });
    activePastDay = null;
  };

  for (const t of turns) {
    if (t.dayKey === todayKey) {
      flushPastDay();
      items.push({
        kind: 'turn',
        key: `turn_${t.messageId}`,
        turn: t,
      });
    } else if (activePastDay && activePastDay.dayKey === t.dayKey) {
      activePastDay.turns.push(t);
    } else {
      flushPastDay();
      activePastDay = {
        dayKey: t.dayKey,
        dayLabel: t.dayLabel,
        turns: [t],
      };
    }
  }
  flushPastDay();

  return { items, totalTurns: turns.length };
}

interface HoveredAnchor {
  item: TimelineRailItem;
  anchorTop: number;
  anchorCenterY: number;
  railLeft: number;
  railRight: number;
}

interface ChatTimelineMinimapProps {
  messages: ReceptionMessage[];
  activeTurnMsgId: string | null;
  visible?: boolean;
  queuedSteerIds?: ReadonlySet<string> | string[];
  onJumpToMessage: (messageId: string) => void;
}

export const ChatTimelineMinimap = memo(function ChatTimelineMinimap({
  messages,
  activeTurnMsgId,
  visible = true,
  queuedSteerIds,
  onJumpToMessage,
}: ChatTimelineMinimapProps) {
  const storeQueuedSteers = useRuntimeStore((s) => s.queuedSteers);
  const effectiveQueuedIdSet = useMemo<ReadonlySet<string> | undefined>(() => {
    if (queuedSteerIds) {
      if (queuedSteerIds instanceof Set) {
        return queuedSteerIds.size > 0 ? queuedSteerIds : undefined;
      }
      return Array.isArray(queuedSteerIds) && queuedSteerIds.length > 0
        ? new Set(queuedSteerIds)
        : undefined;
    }
    if (storeQueuedSteers.length === 0) return undefined;
    return new Set(storeQueuedSteers.map((qs) => qs.id));
  }, [queuedSteerIds, storeQueuedSteers]);

  const { items, totalTurns } = useMemo(
    () => buildTimelineRailData(messages, effectiveQueuedIdSet),
    [messages, effectiveQueuedIdSet],
  );
  const railScrollRef = useRef<HTMLDivElement | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const [hovered, setHovered] = useState<HoveredAnchor | null>(null);
  const [canScrollUp, setCanScrollUp] = useState(false);
  const [canScrollDown, setCanScrollDown] = useState(false);

  const syncRailOverflow = useCallback(() => {
    const el = railScrollRef.current;
    if (!el) {
      setCanScrollUp(false);
      setCanScrollDown(false);
      return;
    }
    setCanScrollUp(el.scrollTop > 4);
    setCanScrollDown(el.scrollHeight - el.scrollTop - el.clientHeight > 4);
  }, []);

  const hasItems = totalTurns > 0 && items.length > 0;

  useEffect(() => {
    if (!hasItems) return;
    syncRailOverflow();
    const el = railScrollRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => syncRailOverflow());
    ro.observe(el);
    return () => ro.disconnect();
  }, [hasItems, syncRailOverflow]);

  useEffect(() => {
    if (!hasItems) return;
    syncRailOverflow();
  }, [hasItems, items.length, syncRailOverflow]);

  useEffect(() => {
    if (!visible) {
      setHovered(null);
      return;
    }
    setHovered((prev) => {
      if (!prev) return null;
      const refreshed = items.find((it) => it.key === prev.item.key);
      if (!refreshed) return null;
      if (refreshed === prev.item) return prev;
      return { ...prev, item: refreshed };
    });
  }, [items, visible]);

  useEffect(() => {
    return () => {
      if (closeTimerRef.current !== null) {
        window.clearTimeout(closeTimerRef.current);
      }
    };
  }, []);

  // Keep the active marker gently scrolled into view inside the rail
  useEffect(() => {
    if (!activeTurnMsgId || !railScrollRef.current) return;
    const activeBtn = railScrollRef.current.querySelector<HTMLElement>(
      '[data-timeline-active="true"]',
    );
    if (!activeBtn) return;
    const container = railScrollRef.current;
    const btnTop = activeBtn.offsetTop;
    const btnBottom = btnTop + activeBtn.offsetHeight;
    if (btnTop < container.scrollTop + 12) {
      container.scrollTo({ top: Math.max(0, btnTop - 16), behavior: scrollBehavior() });
    } else if (btnBottom > container.scrollTop + container.clientHeight - 12) {
      container.scrollTo({
        top: btnBottom - container.clientHeight + 16,
        behavior: scrollBehavior(),
      });
    }
  }, [activeTurnMsgId, items.length]);

  const cancelClose = useCallback(() => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const scheduleClose = useCallback(() => {
    cancelClose();
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null;
      setHovered(null);
    }, 150);
  }, [cancelClose]);

  const handleMarkerEnter = useCallback(
    (item: TimelineRailItem, el: HTMLElement) => {
      cancelClose();
      const rect = el.getBoundingClientRect();
      setHovered({
        item,
        anchorTop: rect.top,
        anchorCenterY: rect.top + rect.height / 2,
        railLeft: rect.left,
        railRight: rect.right,
      });
    },
    [cancelClose],
  );

  const handleJump = useCallback(
    (messageId: string) => {
      cancelClose();
      setHovered(null);
      onJumpToMessage(messageId);
    },
    [cancelClose, onJumpToMessage],
  );

  if (totalTurns === 0 || items.length === 0) {
    return null;
  }

  const lastItem = items[items.length - 1];
  const lastTurnId =
    lastItem.kind === 'turn'
      ? lastItem.turn.messageId
      : (lastItem.turns[lastItem.turns.length - 1]?.messageId ?? null);

  const effectiveActiveMsgId = activeTurnMsgId || lastTurnId;

  // Compute safe fixed viewport placement for the hover preview card without overlapping the rail
  let popoverStyle: React.CSSProperties | undefined;
  if (visible && hovered && typeof window !== 'undefined') {
    const rightSpace = window.innerWidth - hovered.railRight - 16;
    const cardW =
      rightSpace >= 230
        ? Math.min(296, rightSpace)
        : Math.min(296, Math.max(220, window.innerWidth - 40));
    const estH =
      hovered.item.kind === 'day'
        ? Math.min(316, 72 + hovered.item.turns.length * 30)
        : hovered.item.turn.assistantPreview
          ? 122
          : 82;
    const preferredLeft =
      rightSpace >= 230 ? hovered.railRight + 8 : hovered.railLeft - cardW - 8;
    const left = Math.max(12, Math.min(preferredLeft, window.innerWidth - cardW - 12));
    // Align near the hovered marker, clamped cleanly inside viewport bounds
    const desiredTop =
      hovered.item.kind === 'day'
        ? hovered.anchorTop - 24
        : hovered.anchorCenterY - estH / 2;
    const top = Math.max(12, Math.min(desiredTop, window.innerHeight - estH - 12));
    popoverStyle = {
      position: 'fixed',
      left,
      top,
      width: cardW,
      zIndex: LAYERS.INLINE_POPOVER + 2,
    };
  }

  const railMaskImage =
    canScrollUp && canScrollDown
      ? 'linear-gradient(to bottom, transparent 0%, black 18px, black calc(100% - 18px), transparent 100%)'
      : canScrollUp
        ? 'linear-gradient(to bottom, transparent 0%, black 18px, black 100%)'
        : canScrollDown
          ? 'linear-gradient(to bottom, black 0%, black calc(100% - 18px), transparent 100%)'
          : undefined;

  return (
    <>
      <nav
        aria-label="对话时间轴导览"
        className="relative flex w-[22px] shrink-0 flex-col items-center justify-center py-3 pl-1 select-none"
      >
        {/* Top overflow chevron */}
        <button
          type="button"
          tabIndex={canScrollUp ? 0 : -1}
          aria-label="向上滚动导览"
          onClick={() =>
            railScrollRef.current?.scrollBy({ top: -120, behavior: scrollBehavior() })
          }
          className={`flex h-4 w-4 shrink-0 items-center justify-center rounded text-fg-faint transition-opacity hover:text-fg ${
            canScrollUp ? 'opacity-80 cursor-pointer' : 'pointer-events-none opacity-0'
          }`}
        >
          <ChevronUp className="h-3 w-3" strokeWidth={2} />
        </button>

        {/* Scrollable Markers Rail — vertically centered when fitting, smoothly scrollable when overflowing */}
        <div
          ref={railScrollRef}
          onScroll={syncRailOverflow}
          style={
            railMaskImage
              ? { maskImage: railMaskImage, WebkitMaskImage: railMaskImage }
              : undefined
          }
          className="lumen-scrollbar-none relative flex min-h-0 flex-1 w-full flex-col overflow-y-auto py-1"
        >
          <div className="my-auto flex w-full flex-col items-center">
            {items.map((item) => {
              if (item.kind === 'day') {
                const isDayActive = Boolean(
                  effectiveActiveMsgId &&
                    item.turns.some((t) => t.messageId === effectiveActiveMsgId),
                );
                const isDayHovered = hovered?.item.key === item.key;
                return (
                  <button
                    key={item.key}
                    type="button"
                    data-timeline-active={isDayActive ? 'true' : undefined}
                    aria-label={`${item.dayLabel}（${item.turns.length} 轮对话）`}
                    onMouseEnter={(e) => handleMarkerEnter(item, e.currentTarget)}
                    onMouseLeave={scheduleClose}
                    onFocus={(e) => handleMarkerEnter(item, e.currentTarget)}
                    onBlur={scheduleClose}
                    onClick={() => {
                      const target =
                        item.turns.find((t) => t.messageId === effectiveActiveMsgId) ??
                        item.turns[0];
                      if (target) handleJump(target.messageId);
                    }}
                    className="group/tl flex h-[23px] w-full shrink-0 items-center justify-center cursor-pointer focus:outline-none"
                  >
                    <span
                      className={`rounded-full transition-all duration-150 ${
                        isDayActive
                          ? 'h-[17px] w-[4.5px] bg-fg/85'
                          : isDayHovered
                            ? 'h-[17px] w-[4.5px] bg-fg/65'
                            : 'h-[16px] w-[4px] bg-fg/18 group-hover/tl:bg-fg/55'
                      }`}
                    />
                  </button>
                );
              }

              const isTurnActive = effectiveActiveMsgId === item.turn.messageId;
              const isLatestTurn = item.turn.messageId === lastTurnId;
              const isTurnHovered = hovered?.item.key === item.key;
              return (
                <button
                  key={item.key}
                  type="button"
                  data-timeline-active={isTurnActive ? 'true' : undefined}
                  aria-label={`第 ${item.turn.turnNumber} 轮：${item.turn.question}`}
                  onMouseEnter={(e) => handleMarkerEnter(item, e.currentTarget)}
                  onMouseLeave={scheduleClose}
                  onFocus={(e) => handleMarkerEnter(item, e.currentTarget)}
                  onBlur={scheduleClose}
                  onClick={() => handleJump(item.turn.messageId)}
                  className="group/tl flex h-[15px] w-full shrink-0 items-center justify-center cursor-pointer focus:outline-none"
                >
                  <span
                    className={`rounded-full transition-all duration-150 ${
                      isTurnActive
                        ? 'h-[7.5px] w-[7.5px] bg-fg/85'
                        : isTurnHovered
                          ? 'h-[7.5px] w-[7.5px] bg-fg/65'
                          : isLatestTurn
                            ? 'h-[7px] w-[7px] bg-fg/55 group-hover/tl:bg-fg/85'
                            : 'h-[7px] w-[7px] bg-fg/18 group-hover/tl:scale-110 group-hover/tl:bg-fg/55'
                    }`}
                  />
                </button>
              );
            })}
          </div>
        </div>

        {/* Bottom overflow chevron */}
        <button
          type="button"
          tabIndex={canScrollDown ? 0 : -1}
          aria-label="向下滚动导览"
          onClick={() =>
            railScrollRef.current?.scrollBy({ top: 120, behavior: scrollBehavior() })
          }
          className={`flex h-4 w-4 shrink-0 items-center justify-center rounded text-fg-faint transition-opacity hover:text-fg ${
            canScrollDown ? 'opacity-80 cursor-pointer' : 'pointer-events-none opacity-0'
          }`}
        >
          <ChevronDown className="h-3 w-3" strokeWidth={2} />
        </button>
      </nav>

      {/* Hover Preview Popover (portaled so it is never clipped by panel overflow) */}
      {visible &&
        hovered &&
        popoverStyle &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            style={popoverStyle}
            onMouseEnter={cancelClose}
            onMouseLeave={scheduleClose}
            onFocusCapture={cancelClose}
            onBlur={scheduleClose}
            className="lumen-anim-popover-tl rounded-[14px] border border-line-strong bg-elevated/98 shadow-lm-lg backdrop-blur-xl"
          >
            {hovered.item.kind === 'turn' ? (
              <button
                type="button"
                onClick={() => handleJump(hovered.item.kind === 'turn' ? hovered.item.turn.messageId : '')}
                className="block w-full rounded-[14px] px-3.5 py-3 text-left transition-colors hover:bg-hover/60 cursor-pointer"
              >
                <div className="line-clamp-2 text-[13.5px] leading-snug font-semibold text-fg">
                  {hovered.item.turn.question}
                </div>
                {hovered.item.turn.assistantPreview && (
                  <p className="mt-1.5 line-clamp-2 text-[12px] leading-relaxed text-fg-muted">
                    {hovered.item.turn.assistantPreview}
                  </p>
                )}
                <div className="mt-2.5 flex items-center justify-between text-[11px] text-fg-faint tabular-nums">
                  <span>
                    {hovered.item.turn.turnNumber} / {totalTurns}
                  </span>
                  {hovered.item.turn.hm && <span>{hovered.item.turn.hm}</span>}
                </div>
              </button>
            ) : (
              <div className="px-3.5 py-3">
                <div className="text-[13.5px] leading-snug font-semibold text-fg">
                  {hovered.item.dayLabel}
                </div>
                <div className="mt-0.5 text-[11.5px] text-fg-faint tabular-nums">
                  {hovered.item.timeRange ? `${hovered.item.timeRange} · ` : ''}
                  {hovered.item.turns.length} 轮对话
                </div>
                <div className="mt-2 max-h-[228px] space-y-0.5 overflow-y-auto pr-0.5">
                  {hovered.item.turns.map((turn) => {
                    const isRowActive = effectiveActiveMsgId === turn.messageId;
                    return (
                      <button
                        key={turn.messageId}
                        type="button"
                        onClick={() => handleJump(turn.messageId)}
                        className={`flex w-full items-baseline gap-2 rounded-[7px] px-1.5 py-1 text-left transition-colors cursor-pointer ${
                          isRowActive
                            ? 'bg-accent-soft text-fg font-medium'
                            : 'text-fg hover:bg-hover'
                        }`}
                      >
                        <span className="w-[36px] shrink-0 font-mono text-[11px] text-fg-faint tabular-nums">
                          {turn.hm || `#${turn.turnNumber}`}
                        </span>
                        <span className="min-w-0 flex-1 truncate text-[12.5px]">
                          {turn.question}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </div>
            )}
          </div>,
          document.body,
        )}
    </>
  );
});
