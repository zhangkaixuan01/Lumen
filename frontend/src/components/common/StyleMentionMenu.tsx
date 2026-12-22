import {
  forwardRef,
  type KeyboardEvent as ReactKeyboardEvent,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useState,
} from 'react';
import { Check, Clapperboard, Loader2, Palette, Sparkles } from 'lucide-react';
import { fetchStyleCardsApi } from '@/api/styles';
import { Badge, Kbd } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { registerKnownStyleMeta, useRuntimeStore } from '@/store/useRuntimeStore';
import type { StyleCardItem } from '@/types/canvas';

export interface HashStyleMatch {
  query: string;
  startIndex: number;
  endIndex: number;
}

/**
 * Detect an active `#query` trigger ending at the caret position.
 * Only triggers at start of input or after whitespace / common punctuation,
 * avoiding hex colors like `color:#fff` after `:` or URL anchors like `https://...#foo`.
 */
export function detectHashStyleAtCursor(
  text: string,
  caret?: number | null,
): HashStyleMatch | null {
  if (caret === null || caret === undefined || caret < 0) return null;
  const clampedCaret = Math.min(caret, text.length);
  const before = text.slice(0, clampedCaret);
  const m = before.match(/#([^\s#@\n]{0,36})$/);
  if (!m || m.index === undefined) return null;
  const start = m.index;
  if (!(start === 0 || /[\s,，。；;！!？?（(\[【]/.test(text[start - 1]))) {
    return null;
  }
  return {
    query: m[1] ?? '',
    startIndex: start,
    endIndex: clampedCaret,
  };
}

/**
 * Cleanly remove `#query` from the draft text when a style/format card is selected as a pill.
 */
export function spliceHashStyleQuery(
  text: string,
  match: HashStyleMatch,
): { nextText: string; nextCaret: number } {
  let before = text.slice(0, match.startIndex);
  let after = text.slice(match.endIndex);

  if (before.endsWith(' ') && (after.length === 0 || /^[\s,，。；;！!？?）)\]】]/.test(after))) {
    if (after.startsWith(' ')) {
      after = after.slice(1);
    } else if (after.length === 0) {
      before = before.slice(0, -1);
    }
  } else if (before.length === 0 && after.startsWith(' ')) {
    after = after.slice(1);
  }

  return {
    nextText: `${before}${after}`,
    nextCaret: before.length,
  };
}

/* ---------- Module-level cache for 0ms instant open ---------- */

let cachedStyleCards: StyleCardItem[] | null = null;
let cachedAtRefreshTick = -1;
let cachedUserScopeKey: string | null = null;
let inflightFetchPromise: Promise<StyleCardItem[]> | null = null;
let inflightScopeKey: string | null = null;
const cacheSubscribers = new Set<(items: StyleCardItem[]) => void>();

function readCurrentAuthScopeKey(): string {
  try {
    const raw =
      typeof window !== 'undefined' ? window.localStorage.getItem('lumen_auth_user') : null;
    if (!raw) return '__anon__';
    const parsed = JSON.parse(raw) as { id?: unknown };
    return typeof parsed?.id === 'string' && parsed.id.trim() ? parsed.id.trim() : '__anon__';
  } catch {
    return '__anon__';
  }
}

function ensureStyleCacheMatchesCurrentUser(): void {
  const curScope = readCurrentAuthScopeKey();
  if (cachedUserScopeKey !== null && cachedUserScopeKey !== curScope) {
    cachedStyleCards = null;
    cachedAtRefreshTick = -1;
    cachedUserScopeKey = null;
    inflightFetchPromise = null;
    inflightScopeKey = null;
  }
}

function notifyCacheSubscribers(items: StyleCardItem[]): void {
  for (const fn of cacheSubscribers) {
    fn(items);
  }
}

export function invalidateStyleMentionCache(): void {
  cachedStyleCards = null;
  cachedAtRefreshTick = -1;
  cachedUserScopeKey = null;
  inflightFetchPromise = null;
  inflightScopeKey = null;
}

export function loadCachedStyleCards(forceRefresh = false): Promise<StyleCardItem[]> {
  ensureStyleCacheMatchesCurrentUser();
  const curScope = readCurrentAuthScopeKey();
  const currentTick = useRuntimeStore.getState().libraryRefreshTicks.styles;
  if (
    !forceRefresh &&
    cachedStyleCards !== null &&
    cachedUserScopeKey === curScope &&
    cachedAtRefreshTick === currentTick
  ) {
    return Promise.resolve(cachedStyleCards);
  }
  if (inflightFetchPromise && inflightScopeKey === curScope) {
    return inflightFetchPromise;
  }
  const tickAtStart = currentTick;
  const req = fetchStyleCardsApi({ scope: 'all' })
    .then((res) => {
      const items = Array.isArray(res.items) ? res.items : [];
      if (readCurrentAuthScopeKey() === curScope) {
        cachedStyleCards = items;
        cachedAtRefreshTick = tickAtStart;
        cachedUserScopeKey = curScope;
        registerKnownStyleMeta(items);
        notifyCacheSubscribers(items);
      }
      return items;
    })
    .finally(() => {
      if (inflightFetchPromise === req) {
        inflightFetchPromise = null;
        inflightScopeKey = null;
      }
    });
  inflightFetchPromise = req;
  inflightScopeKey = curScope;
  return req;
}

export function warmStyleMentionCache(): void {
  ensureStyleCacheMatchesCurrentUser();
  if (cachedStyleCards !== null) return;
  void loadCachedStyleCards().catch(() => {});
}

function getCardKindBadge(card: StyleCardItem): {
  label: '体裁媒介' | '导演美学' | '自定义';
  tone: 'info' | 'accent' | 'warn';
} {
  if (card.space_type !== 'official') {
    return { label: '自定义', tone: 'warn' };
  }
  if (card.kind === 'format') {
    return { label: '体裁媒介', tone: 'info' };
  }
  return { label: '导演美学', tone: 'accent' };
}

function scoreStyleCardMatch(card: StyleCardItem, normQuery: string): number {
  if (!normQuery) {
    // Official styles & formats ordered cleanly with custom cards prioritized when recently created
    return card.space_type !== 'official' ? 15 : card.kind === 'style' ? 12 : 10;
  }
  const title = (card.title || '').toLowerCase();
  const subtitle = (
    card.summary_l0 ||
    ((card as unknown as { subtitle?: string }).subtitle ?? '')
  ).toLowerCase();
  const categoryLabel = (card.category_label || '').toLowerCase();
  const category = (card.category || '').toLowerCase();
  const aliases = Array.isArray(card.aliases) ? card.aliases.map((a) => a.toLowerCase()) : [];
  const tags = Array.isArray(card.tags) ? card.tags.map((t) => t.toLowerCase()) : [];
  const ratio = (card.default_ratio || '').toLowerCase();
  const kindLabel = card.space_type !== 'official' ? '自定义' : card.kind === 'format' ? '体裁媒介' : '导演美学';

  if (title === normQuery) return 120;
  if (aliases.some((a) => a === normQuery)) return 110;
  if (title.startsWith(normQuery)) return 95;
  if (aliases.some((a) => a.startsWith(normQuery))) return 88;
  if (title.includes(normQuery)) return 78;
  if (aliases.some((a) => a.includes(normQuery))) return 72;
  if (tags.some((t) => t === normQuery || t.startsWith(normQuery))) return 65;
  if (tags.some((t) => t.includes(normQuery))) return 58;
  if (categoryLabel.includes(normQuery) || category.includes(normQuery) || kindLabel.includes(normQuery)) {
    return 50;
  }
  if (ratio && ratio.includes(normQuery)) return 45;
  if (subtitle.includes(normQuery)) return 38;
  return 0;
}

export interface StyleMentionMenuHandle {
  handleKeyDown: (e: ReactKeyboardEvent<HTMLElement>) => boolean;
}

export interface StyleMentionMenuProps {
  open: boolean;
  query: string;
  selectedStyleIds?: string[];
  onSelect: (card: StyleCardItem) => void;
  onDismiss: () => void;
  className?: string;
}

function StyleThumb({ card }: { card: StyleCardItem }) {
  const [failed, setFailed] = useState(false);
  const src = card.preview_image_urls?.[0]?.trim() || '';
  const isFormat = card.kind === 'format';

  if (src && !failed) {
    return (
      <img
        src={src}
        alt={card.title}
        onError={() => setFailed(true)}
        className="h-full w-full object-cover"
      />
    );
  }
  if (card.space_type !== 'official') {
    return <Sparkles className="h-3.5 w-3.5 text-warn" />;
  }
  return isFormat ? (
    <Clapperboard className="h-3.5 w-3.5 text-info" />
  ) : (
    <Palette className="h-3.5 w-3.5 text-accent" />
  );
}

export const StyleMentionMenu = forwardRef<StyleMentionMenuHandle, StyleMentionMenuProps>(
  function StyleMentionMenu(
    { open, query, selectedStyleIds = [], onSelect, onDismiss, className = '' },
    ref,
  ) {
    const stylesRefreshTick = useRuntimeStore((s) => s.libraryRefreshTicks.styles);
    ensureStyleCacheMatchesCurrentUser();
    const [cards, setCards] = useState<StyleCardItem[]>(() => cachedStyleCards ?? []);
    const [loading, setLoading] = useState<boolean>(() => cachedStyleCards === null);
    const [activeIndex, setActiveIndex] = useState(0);

    useEffect(() => {
      const listener = (nextItems: StyleCardItem[]) => {
        setCards(nextItems);
        setLoading(false);
      };
      cacheSubscribers.add(listener);
      return () => {
        cacheSubscribers.delete(listener);
      };
    }, []);

    useEffect(() => {
      if (!open) return;
      const needsRefresh = cachedStyleCards === null || cachedAtRefreshTick !== stylesRefreshTick;
      if (cachedStyleCards !== null) {
        setCards(cachedStyleCards);
        setLoading(false);
      } else {
        setLoading(true);
      }
      if (needsRefresh) {
        let cancelled = false;
        void loadCachedStyleCards(cachedAtRefreshTick !== stylesRefreshTick)
          .then((items) => {
            if (!cancelled) {
              setCards(items);
              setLoading(false);
            }
          })
          .catch(() => {
            if (!cancelled) {
              setLoading(false);
            }
          });
        return () => {
          cancelled = true;
        };
      }
    }, [open, stylesRefreshTick]);

    const normQuery = query.trim().toLowerCase();

    const filteredCards = useMemo(() => {
      const scored: { card: StyleCardItem; score: number }[] = [];
      for (const card of cards) {
        const score = scoreStyleCardMatch(card, normQuery);
        if (score > 0) {
          scored.push({ card, score });
        }
      }
      scored.sort((a, b) => b.score - a.score);
      return scored.slice(0, 24).map((s) => s.card);
    }, [cards, normQuery]);

    useEffect(() => {
      setActiveIndex(0);
    }, [normQuery, open]);

    const clampedIndex =
      filteredCards.length > 0 ? Math.min(Math.max(0, activeIndex), filteredCards.length - 1) : 0;

    useEscapeLayer(
      open,
      () => {
        onDismiss();
        return true;
      },
      LAYERS.INLINE_POPOVER + 5,
    );

    const handleKeyDown = useCallback(
      (e: ReactKeyboardEvent<HTMLElement>): boolean => {
        if (!open) return false;
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          onDismiss();
          return true;
        }
        if (filteredCards.length === 0) {
          if (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Tab') {
            e.preventDefault();
            return true;
          }
          if (e.key === 'Enter') {
            e.preventDefault();
            if (!loading) {
              onDismiss();
            }
            return true;
          }
          return false;
        }
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          setActiveIndex((i) => (i + 1) % filteredCards.length);
          return true;
        }
        if (e.key === 'ArrowUp') {
          e.preventDefault();
          setActiveIndex((i) => (i - 1 + filteredCards.length) % filteredCards.length);
          return true;
        }
        if (e.key === 'Enter' || e.key === 'Tab') {
          const picked = filteredCards[clampedIndex] ?? filteredCards[0];
          if (picked) {
            e.preventDefault();
            onSelect(picked);
            return true;
          }
        }
        return false;
      },
      [open, filteredCards, clampedIndex, loading, onSelect, onDismiss],
    );

    useImperativeHandle(ref, () => ({ handleKeyDown }), [handleKeyDown]);

    if (!open) return null;

    const selectedSet = new Set(selectedStyleIds);

    return (
      <div
        role="listbox"
        aria-label="挂载风格与体裁卡片 (#)"
        style={{ zIndex: LAYERS.INLINE_POPOVER }}
        onMouseDown={(e) => {
          // Prevent textarea blur before pointer click completes
          e.preventDefault();
          e.stopPropagation();
        }}
        onClick={(e) => e.stopPropagation()}
        className={`lumen-anim-popover-up-left max-h-72 w-84 min-w-[320px] max-w-[calc(100vw-24px)] overflow-y-auto rounded-[10px] border border-line-strong bg-elevated/98 p-1.5 text-fg shadow-lm-lg backdrop-blur-xl ${className}`}
      >
        <div className="flex items-center justify-between px-2 py-1 text-[11px] text-fg-faint select-none">
          <span className="inline-flex items-center gap-1.5">
            <span>挂载风格 / 体裁规范 (#)</span>
            {loading && cards.length > 0 && <Loader2 className="h-3 w-3 animate-spin" />}
          </span>
          <Kbd>↑↓ · Enter</Kbd>
        </div>

        {loading && cards.length === 0 ? (
          <div className="flex items-center justify-center gap-2 px-3 py-5 text-[12px] text-fg-faint">
            <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" />
            <span>正在加载风格库…</span>
          </div>
        ) : filteredCards.length === 0 ? (
          <div className="px-3 py-4 text-center text-[12px] text-fg-faint">
            未找到匹配「{query}」的风格或体裁卡
          </div>
        ) : (
          <div className="space-y-0.5">
            {filteredCards.map((card, idx) => {
              const isActive = idx === clampedIndex;
              const isMounted = selectedSet.has(card.style_id);
              const kindBadge = getCardKindBadge(card);
              const subtitle =
                card.summary_l0?.trim() ||
                card.category_label?.trim() ||
                (Array.isArray(card.tags) && card.tags.length > 0 ? card.tags.slice(0, 3).join(' · ') : '');

              return (
                <button
                  key={card.style_id}
                  ref={(el) => {
                    if (isActive) el?.scrollIntoView({ block: 'nearest' });
                  }}
                  type="button"
                  role="option"
                  aria-selected={isActive}
                  onMouseEnter={() => setActiveIndex(idx)}
                  onClick={() => onSelect(card)}
                  className={`flex w-full items-center gap-2.5 rounded-[8px] px-2 py-1.5 text-left text-[12px] transition-colors cursor-pointer ${
                    isActive ? 'bg-active text-fg' : 'text-fg-muted hover:bg-hover hover:text-fg'
                  }`}
                >
                  <div className="flex h-8 w-8 shrink-0 items-center justify-center overflow-hidden rounded-[6px] border border-line bg-control">
                    <StyleThumb card={card} />
                  </div>

                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="truncate font-medium text-fg">{card.title}</span>
                      {card.default_ratio && (
                        <span className="shrink-0 rounded-[4px] border border-line bg-control px-1 py-0.2 font-mono text-[10px] leading-tight text-fg-muted">
                          {card.default_ratio}
                        </span>
                      )}
                      {isMounted && (
                        <span className="inline-flex shrink-0 items-center gap-0.5 text-[10px] font-medium text-accent">
                          <Check className="h-3 w-3" />
                          已挂载
                        </span>
                      )}
                    </div>
                    {subtitle && (
                      <div className="mt-0.5 truncate text-[11px] text-fg-faint">{subtitle}</div>
                    )}
                  </div>

                  <Badge tone={kindBadge.tone} className="shrink-0">
                    {kindBadge.label}
                  </Badge>
                </button>
              );
            })}
          </div>
        )}
      </div>
    );
  },
);
