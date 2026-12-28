import { FileText, Image as ImageIcon, Layers, Music, UserRound, Video } from 'lucide-react';
import { Badge, Kbd } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { mergeActiveCharacterCards, useCanvasStore } from '@/store/useCanvasStore';
import type { CharacterCardItem, LumenNode, NodeModality } from '@/types/canvas';

export interface AtMentionMatch {
  query: string;
  startIndex: number;
  endIndex: number;
}

export type AtMentionCandidate =
  | { kind: 'character'; id: string; card: CharacterCardItem }
  | { kind: 'node'; id: string; node: LumenNode };

const MODALITY_ICONS: Record<NodeModality, typeof ImageIcon> = {
  text: FileText,
  image: ImageIcon,
  video: Video,
  audio: Music,
};

const MODALITY_BADGE_LABELS: Record<NodeModality, string> = {
  text: '文本',
  image: '图片',
  video: '视频',
  audio: '音频',
};

export interface DetectAtMentionOptions {
  nodes?: LumenNode[];
  characterCards?: CharacterCardItem[];
  candidates?: AtMentionCandidate[];
}

function spaceAwareMatchScore(rawTitle: string, normRaw: string): number {
  const candNorm = rawTitle.trim().replace(/\s+/g, ' ').toLowerCase();
  if (!candNorm || !/\s/.test(candNorm)) return 0;
  if (candNorm === normRaw) return 100;
  if (candNorm.startsWith(normRaw)) return 85;
  if (candNorm.includes(normRaw)) return 65;
  return 0;
}

function getCardAliasTokens(card: CharacterCardItem | undefined): string[] {
  if (!card?.aliases || !Array.isArray(card.aliases)) return [];
  return card.aliases
    .map((a) => (typeof a === 'string' ? a.trim().replace(/^@+/, '') : ''))
    .filter(Boolean);
}

function cardMatchesSpaceQuery(card: CharacterCardItem | undefined, normRaw: string): boolean {
  if (!card) return false;
  if (spaceAwareMatchScore(card.name || '', normRaw) > 0) return true;
  return getCardAliasTokens(card).some((alias) => spaceAwareMatchScore(alias, normRaw) > 0);
}

function hasSpaceCandidatePrefixOrMatch(
  rawQuery: string,
  opts?: AtMentionCandidate[] | DetectAtMentionOptions,
): boolean {
  const normRaw = rawQuery.replace(/\s+/g, ' ').toLowerCase();
  if (!normRaw.trim()) return false;

  if (Array.isArray(opts)) {
    return opts.some((c) =>
      c.kind === 'character'
        ? cardMatchesSpaceQuery(c.card, normRaw)
        : spaceAwareMatchScore(c.node.data.title || '', normRaw) > 0,
    );
  }

  if (opts?.candidates) {
    return opts.candidates.some((c) =>
      c.kind === 'character'
        ? cardMatchesSpaceQuery(c.card, normRaw)
        : spaceAwareMatchScore(c.node.data.title || '', normRaw) > 0,
    );
  }

  const storeState = useCanvasStore.getState();
  const cards =
    opts?.characterCards ??
    mergeActiveCharacterCards(storeState.folderCharacterCards, storeState.canvasCharacterCards);
  for (const card of cards) {
    if (cardMatchesSpaceQuery(card, normRaw)) {
      return true;
    }
  }

  const nodes = opts?.nodes ?? storeState.nodes;
  for (const n of nodes) {
    if (n.hidden || (n.type !== 'mediaNode' && n.type !== 'groupNode')) continue;
    if (spaceAwareMatchScore(String(n.data.title || ''), normRaw) > 0) {
      return true;
    }
  }

  return false;
}

// Match mentions consistently when searching, binding and unlinking. An
// address such as a+b@studio.cn must never become a reference.
export const mentionStart = '(?<![A-Za-z0-9_.+%-])@';
const trailingMention = new RegExp(`${mentionStart}([^\\n@]{0,48})$`);

/**
 * Detect `@query` immediately preceding the textarea caret position.
 * Supports space-containing node/character titles (e.g. `@方案 A · 胶片暖调`) while
 * cleanly closing when typing normal prose after `@分镜1 请修改...`.
 */
export function detectAtMentionAtCursor(
  text: string,
  selectionStart: number | null | undefined,
  candidatesOrOpts?: AtMentionCandidate[] | DetectAtMentionOptions,
): AtMentionMatch | null {
  const caret = typeof selectionStart === 'number' ? selectionStart : text.length;
  const before = text.slice(0, caret);
  const match = before.match(trailingMention);
  if (!match || match.index === undefined) return null;
  const rawQuery = match[1] ?? '';
  if (/^\s/.test(rawQuery) || /\s{2,}/.test(rawQuery)) return null;
  if (/\s/.test(rawQuery) && !hasSpaceCandidatePrefixOrMatch(rawQuery, candidatesOrOpts)) {
    return null;
  }
  return {
    query: rawQuery,
    startIndex: match.index,
    endIndex: caret,
  };
}

function fuzzyMatchScore(title: string, typeHint: string, q: string): number {
  if (!q) return 50;
  if (title === q) return 100;
  if (title.startsWith(q)) return 80;
  if (title.includes(q)) return 60;
  if (typeHint.includes(q)) return 40;
  let qi = 0;
  for (let i = 0; i < title.length && qi < q.length; i += 1) {
    if (title[i] === q[qi]) qi += 1;
  }
  return qi === q.length ? 25 : 0;
}

/**
 * Fuzzy filter canvas media nodes & group nodes by `@query`.
 */
export function filterMentionCandidates(
  nodes: LumenNode[],
  query: string,
  opts?: { excludeNodeId?: string; includeGroups?: boolean },
): LumenNode[] {
  const hasSpace = /\s/.test(query);
  const normSpaceQuery = query.replace(/\s+/g, ' ').toLowerCase();
  const q = query.trim().toLowerCase();
  const includeGroups = opts?.includeGroups ?? true;
  const eligible = nodes.filter((n) => {
    if (n.hidden) return false;
    if (opts?.excludeNodeId && n.id === opts.excludeNodeId) return false;
    if (n.type === 'mediaNode') return true;
    if (includeGroups && n.type === 'groupNode') return true;
    return false;
  });
  if (!q) return hasSpace ? [] : eligible;

  return eligible
    .map((n) => {
      const rawTitle = String(n.data.title || '');
      if (hasSpace) {
        return { node: n, score: spaceAwareMatchScore(rawTitle, normSpaceQuery) };
      }
      const title = rawTitle.toLowerCase();
      const typeLabel =
        n.type === 'groupNode'
          ? '分组 group'
          : `${MODALITY_BADGE_LABELS[n.data.modality] ?? '节点'} ${n.data.modality ?? ''}`;
      return { node: n, score: fuzzyMatchScore(title, typeLabel.toLowerCase(), q) };
    })
    .filter((item) => item.score > 0)
    .sort((a, b) => b.score - a.score)
    .map((item) => item.node);
}

/**
 * Build unified `@` mention candidates combining active Character Asset Cards + Canvas Nodes.
 */
export function buildAtMentionCandidates(
  nodes: LumenNode[],
  query: string,
  opts?: {
    excludeNodeId?: string;
    includeGroups?: boolean;
    characterCards?: CharacterCardItem[];
  },
): AtMentionCandidate[] {
  const hasSpace = /\s/.test(query);
  const normSpaceQuery = query.replace(/\s+/g, ' ').toLowerCase();
  const q = query.trim().toLowerCase();
  const cards = (opts?.characterCards ?? []).filter((c) => Boolean(c?.name?.trim()));
  const includeGroups = opts?.includeGroups ?? true;

  const eligibleNodes = nodes.filter((n) => {
    if (n.hidden) return false;
    if (opts?.excludeNodeId && n.id === opts.excludeNodeId) return false;
    if (n.type === 'mediaNode') return true;
    if (includeGroups && n.type === 'groupNode') return true;
    return false;
  });

  if (!q) {
    if (hasSpace) return [];
    return [
      ...cards.map(
        (card): AtMentionCandidate => ({
          kind: 'character',
          id: `char:${card.id || card.name}`,
          card,
        }),
      ),
      ...eligibleNodes.map(
        (node): AtMentionCandidate => ({
          kind: 'node',
          id: node.id,
          node,
        }),
      ),
    ];
  }

  const scored: { candidate: AtMentionCandidate; score: number }[] = [];

  for (const card of cards) {
    const rawName = card.name.trim();
    const aliases = getCardAliasTokens(card);
    const aliasText = aliases.join(' ').toLowerCase();
    let base = 0;
    if (hasSpace) {
      base = spaceAwareMatchScore(rawName, normSpaceQuery);
      for (const alias of aliases) {
        const aScore = spaceAwareMatchScore(alias, normSpaceQuery);
        if (aScore > 0) {
          base = Math.max(base, aScore - 1);
        }
      }
    } else {
      const typeHint = `角色 角色卡 character ${aliasText} ${(card.role_tag || '').toLowerCase()} ${(card.description || '').toLowerCase()}`;
      base = fuzzyMatchScore(rawName.toLowerCase(), typeHint, q);
      for (const alias of aliases) {
        const aScore = fuzzyMatchScore(alias.toLowerCase(), '', q);
        if (aScore > 0) {
          base = Math.max(base, Math.max(1, aScore - 2));
        }
      }
    }
    if (base > 0) {
      scored.push({
        candidate: { kind: 'character', id: `char:${card.id || card.name}`, card },
        score: base + 5,
      });
    }
  }

  for (const n of eligibleNodes) {
    const rawTitle = String(n.data.title || '');
    const typeLabel =
      n.type === 'groupNode'
        ? '分组 group'
        : `${MODALITY_BADGE_LABELS[n.data.modality] ?? '节点'} ${n.data.modality ?? ''}`;
    const score = hasSpace
      ? spaceAwareMatchScore(rawTitle, normSpaceQuery)
      : fuzzyMatchScore(rawTitle.toLowerCase(), typeLabel.toLowerCase(), q);
    if (score > 0) {
      scored.push({
        candidate: { kind: 'node', id: n.id, node: n },
        score,
      });
    }
  }

  return scored.sort((a, b) => b.score - a.score).map((s) => s.candidate);
}

/**
 * Splice `@节点或角色名 ` into the input string at the matched `@query` span.
 */
export function spliceAtMention(
  text: string,
  match: AtMentionMatch,
  mentionTitle: string,
): { nextText: string; nextCaret: number } {
  const clean = mentionTitle.replace(/^@+/, '').trim();
  const inserted = `@${clean} `;
  const nextText = `${text.slice(0, match.startIndex)}${inserted}${text.slice(match.endIndex)}`;
  return {
    nextText,
    nextCaret: match.startIndex + inserted.length,
  };
}

function escapeMentionRegExp(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function buildMentionRightGuard(cleanName: string): string {
  if (/[A-Za-z0-9_]$/.test(cleanName)) return '(?![A-Za-z0-9_])';
  return '';
}

export function countMentionOccurrences(text: string, rawTitle: string): number {
  const clean = rawTitle.replace(/^@+/, '').trim();
  if (!clean || !text) return 0;
  const re = new RegExp(`${mentionStart}${escapeMentionRegExp(clean)}${buildMentionRightGuard(clean)}`, 'g');
  return text.match(re)?.length ?? 0;
}

export function stripSingleMentionTokenFromText(text: string, rawTitle: string): string {
  const clean = rawTitle.replace(/^@+/, '').trim();
  if (!clean || !text) return text;
  const re = new RegExp(
    `${mentionStart}${escapeMentionRegExp(clean)}${buildMentionRightGuard(clean)}(?:[ \\t])?`,
  );
  return text.replace(re, '');
}

function renderHighlightedMatch(text: string, normQuery: string) {
  if (!normQuery || !text) return text;
  const idx = text.toLowerCase().indexOf(normQuery);
  if (idx < 0) return text;
  const end = idx + normQuery.length;
  return (
    <>
      {text.slice(0, idx)}
      <mark className="rounded-[2px] bg-accent/18 px-0.5 text-accent">{text.slice(idx, end)}</mark>
      {text.slice(end)}
    </>
  );
}

function aliasMatchRank(alias: string, normQuery: string): number {
  if (!normQuery) return 0;
  const lower = alias.toLowerCase();
  if (lower === normQuery) return 4;
  if (lower.startsWith(normQuery)) return 3;
  if (lower.includes(normQuery)) return 2;
  let qi = 0;
  for (let i = 0; i < lower.length && qi < normQuery.length; i += 1) {
    if (lower[i] === normQuery[qi]) qi += 1;
  }
  return qi === normQuery.length ? 1 : 0;
}

export function AtMentionMenu({
  candidates,
  activeIndex,
  onSelect,
  onHoverIndex,
  onDismiss,
  query = '',
  className = '',
}: {
  candidates: AtMentionCandidate[];
  activeIndex: number;
  onSelect: (candidate: AtMentionCandidate) => void;
  onHoverIndex?: (index: number) => void;
  onDismiss?: () => void;
  query?: string;
  className?: string;
}) {
  useEscapeLayer(
    candidates.length > 0 && Boolean(onDismiss),
    () => {
      onDismiss?.();
      return true;
    },
    LAYERS.INLINE_POPOVER + 5,
  );

  if (candidates.length === 0) return null;
  const clampedIndex = Math.min(Math.max(0, activeIndex), candidates.length - 1);
  const hasCharacters = candidates.some((c) => c.kind === 'character');
  const normQuery = query.trim().replace(/\s+/g, ' ').toLowerCase();

  const nodeTitleCounts = new Map<string, number>();
  for (const c of candidates) {
    if (c.kind === 'node') {
      const nd = c.node;
      const badgeLabel =
        nd.type === 'groupNode' ? '分组' : (MODALITY_BADGE_LABELS[nd.data.modality] ?? '节点');
      const normTitle = (nd.data.title || badgeLabel || '未命名节点').trim();
      nodeTitleCounts.set(normTitle, (nodeTitleCounts.get(normTitle) ?? 0) + 1);
    }
  }

  return (
    <div
      style={{ zIndex: LAYERS.INLINE_POPOVER }}
      onMouseDown={(e) => {
        // Prevent textarea blur before selection click fires
        e.preventDefault();
        e.stopPropagation();
      }}
      onClick={(e) => e.stopPropagation()}
      className={`lumen-anim-popover-up-left max-h-60 w-80 overflow-y-auto rounded-[10px] border border-line-strong bg-elevated/98 p-1.5 text-fg shadow-lm-lg backdrop-blur-xl ${className}`}
    >
      <div className="flex items-center justify-between px-2 py-1 text-[11px] text-fg-faint select-none">
        <span>{hasCharacters ? '引用角色卡或画布节点 (@)' : '引用画布节点 (@)'}</span>
        <Kbd>↑↓ · Enter</Kbd>
      </div>
      <div className="space-y-0.5">
        {candidates.map((item, idx) => {
          const isActive = idx === clampedIndex;

          if (item.kind === 'character') {
            const { card } = item;
            const avatarSrc = card.avatar_url || card.reference_image_urls?.[0] || '';
            const cardAliases = getCardAliasTokens(card);
            const orderedAliases = normQuery
              ? [...cardAliases].sort(
                  (a, b) => aliasMatchRank(b, normQuery) - aliasMatchRank(a, normQuery),
                )
              : cardAliases;
            const displayedAliases = orderedAliases.slice(0, 2);
            return (
              <button
                key={item.id}
                ref={(el) => {
                  if (isActive) el?.scrollIntoView({ block: 'nearest' });
                }}
                type="button"
                onMouseEnter={() => onHoverIndex?.(idx)}
                onClick={() => onSelect(item)}
                className={`flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-[12px] transition-colors cursor-pointer ${
                  isActive
                    ? 'bg-active text-fg'
                    : 'text-fg-muted hover:bg-hover hover:text-fg'
                }`}
              >
                <div className="flex h-7 w-7 shrink-0 items-center justify-center overflow-hidden rounded-[6px] border border-accent/30 bg-accent-soft text-accent">
                  {avatarSrc ? (
                    <img
                      src={avatarSrc}
                      alt={card.name}
                      onError={(ev) => {
                        ev.currentTarget.style.display = 'none';
                        const fallback = ev.currentTarget.nextElementSibling as HTMLElement | null;
                        if (fallback) fallback.style.display = 'inline-flex';
                      }}
                      className="h-full w-full object-cover"
                    />
                  ) : null}
                  <span
                    style={{ display: avatarSrc ? 'none' : 'inline-flex' }}
                    className="items-center justify-center"
                  >
                    <UserRound className="h-3.5 w-3.5" />
                  </span>
                </div>

                <span className="flex min-w-0 flex-1 items-baseline gap-1.5 overflow-hidden">
                  <span className="max-w-[65%] shrink-0 truncate font-medium text-fg">
                    <span className="mr-1 text-accent">@</span>
                    {renderHighlightedMatch(card.name, normQuery)}
                  </span>
                  {displayedAliases.length > 0 && (
                    <span className="min-w-0 flex-1 truncate text-[11px] font-normal text-fg-faint">
                      (
                      {displayedAliases.map((alias, aIdx) => (
                        <span key={`${item.id}_al_${aIdx}`}>
                          {aIdx > 0 ? ' / ' : ''}
                          {renderHighlightedMatch(alias, normQuery)}
                        </span>
                      ))}
                      )
                    </span>
                  )}
                </span>

                <Badge tone="accent" className="shrink-0">
                  {card.role_tag || '角色卡'}
                </Badge>
              </button>
            );
          }

          const nd = item.node;
          const isGroup = nd.type === 'groupNode';
          const thumb = !isGroup
            ? nd.data.output?.thumbnail_url || nd.data.output?.url || ''
            : '';
          const hasVisual =
            !isGroup &&
            (nd.data.modality === 'image' || nd.data.modality === 'video') &&
            Boolean(thumb);
          const MIcon = !isGroup ? (MODALITY_ICONS[nd.data.modality] ?? FileText) : Layers;
          const badgeLabel = isGroup ? '分组' : (MODALITY_BADGE_LABELS[nd.data.modality] ?? '节点');
          const displayTitle = (nd.data.title || badgeLabel || '未命名节点').trim();
          const isDuplicateTitle = (nodeTitleCounts.get(displayTitle) ?? 0) > 1;
          let disambigHint = '';
          if (isDuplicateTitle) {
            const posLabel = `${Math.round(nd.position.x)},${Math.round(nd.position.y)}`;
            if (isGroup) {
              disambigHint = `${(nd.data.memberNodeIds ?? []).length}项 · ${posLabel}`;
            } else {
              const ver =
                nd.data.output?.active_version ?? nd.data.output?.versions?.length ?? 0;
              const stateTag = nd.selected ? '已选' : ver > 0 ? `v${ver}` : '草稿';
              disambigHint = `${stateTag} · ${posLabel}`;
            }
          }

          return (
            <button
              key={item.id}
              ref={(el) => {
                if (isActive) el?.scrollIntoView({ block: 'nearest' });
              }}
              type="button"
              onMouseEnter={() => onHoverIndex?.(idx)}
              onClick={() => onSelect(item)}
              className={`flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-[12px] transition-colors cursor-pointer ${
                isActive
                  ? 'bg-active text-fg'
                  : 'text-fg-muted hover:bg-hover hover:text-fg'
              }`}
            >
              <div className="flex h-7 w-7 shrink-0 items-center justify-center overflow-hidden rounded-[6px] border border-line bg-control">
                {hasVisual ? (
                  nd.type === 'mediaNode' &&
                  nd.data.modality === 'video' &&
                  !thumb.match(/\.(png|jpe?g|webp|gif|svg)(\?|$)/i) ? (
                    <video
                      src={thumb}
                      muted
                      playsInline
                      preload="metadata"
                      className="h-full w-full object-cover"
                    />
                  ) : (
                    <img
                      src={thumb}
                      alt={nd.data.title}
                      className="h-full w-full object-cover"
                    />
                  )
                ) : (
                  <MIcon className="h-3.5 w-3.5 text-fg-muted" strokeWidth={1.75} />
                )}
              </div>

              <span className="flex min-w-0 flex-1 items-center gap-1.5">
                <span className="truncate font-medium text-fg">
                  {renderHighlightedMatch(displayTitle, normQuery)}
                </span>
              </span>

              {disambigHint && (
                <span className="shrink-0 rounded-[4px] border border-line bg-control px-1 py-0.5 font-mono text-[10px] text-fg-faint tabular-nums">
                  {disambigHint}
                </span>
              )}

              <Badge tone="neutral">{badgeLabel}</Badge>
            </button>
          );
        })}
      </div>
    </div>
  );
}
