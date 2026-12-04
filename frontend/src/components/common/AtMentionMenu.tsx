import { FileText, Image as ImageIcon, Layers, Music, UserRound, Video } from 'lucide-react';
import { Badge, Kbd } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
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

const MODALITY_DOT_VAR: Record<NodeModality, string> = {
  text: 'var(--lm-mod-text)',
  image: 'var(--lm-mod-image)',
  video: 'var(--lm-mod-video)',
  audio: 'var(--lm-mod-audio)',
};

/**
 * Detect `@query` immediately preceding the textarea caret position.
 */
export function detectAtMentionAtCursor(
  text: string,
  selectionStart: number | null | undefined,
): AtMentionMatch | null {
  const caret = typeof selectionStart === 'number' ? selectionStart : text.length;
  const before = text.slice(0, caret);
  const match = before.match(/@([^\s@]*)$/);
  if (!match || match.index === undefined) return null;
  return {
    query: match[1] ?? '',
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
  const q = query.trim().toLowerCase();
  const includeGroups = opts?.includeGroups ?? true;
  const eligible = nodes.filter((n) => {
    if (n.hidden) return false;
    if (opts?.excludeNodeId && n.id === opts.excludeNodeId) return false;
    if (n.type === 'mediaNode') return true;
    if (includeGroups && n.type === 'groupNode') return true;
    return false;
  });
  if (!q) return eligible;

  return eligible
    .map((n) => {
      const title = String(n.data.title || '').toLowerCase();
      const typeLabel =
        n.type === 'groupNode'
          ? '分组 group'
          : `${MODALITY_BADGE_LABELS[n.data.modality]} ${n.data.modality}`;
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
    const cleanName = card.name.trim().toLowerCase();
    const hint = `角色 角色卡 character ${(card.role_tag || '').toLowerCase()} ${(card.description || '').toLowerCase()}`;
    const base = fuzzyMatchScore(cleanName, hint, q);
    if (base > 0) {
      scored.push({
        candidate: { kind: 'character', id: `char:${card.id || card.name}`, card },
        score: base + 5,
      });
    }
  }

  for (const n of eligibleNodes) {
    const title = String(n.data.title || '').toLowerCase();
    const typeLabel =
      n.type === 'groupNode'
        ? '分组 group'
        : `${MODALITY_BADGE_LABELS[n.data.modality]} ${n.data.modality}`;
    const score = fuzzyMatchScore(title, typeLabel.toLowerCase(), q);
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

export function AtMentionMenu({
  candidates,
  activeIndex,
  onSelect,
  onHoverIndex,
  onDismiss,
  className = '',
}: {
  candidates: AtMentionCandidate[];
  activeIndex: number;
  onSelect: (candidate: AtMentionCandidate) => void;
  onHoverIndex?: (index: number) => void;
  onDismiss?: () => void;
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

  return (
    <div
      style={{ zIndex: LAYERS.INLINE_POPOVER }}
      onMouseDown={(e) => {
        // Prevent textarea blur before selection click fires
        e.preventDefault();
        e.stopPropagation();
      }}
      onClick={(e) => e.stopPropagation()}
      className={`lumen-anim-popover-up-left max-h-60 w-72 overflow-y-auto rounded-[10px] border border-line-strong bg-elevated p-1.5 text-fg shadow-lm-lg ${className}`}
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
                      className="h-full w-full object-cover"
                    />
                  ) : (
                    <UserRound className="h-3.5 w-3.5" />
                  )}
                </div>

                <span className="min-w-0 flex-1 truncate font-medium text-fg">
                  <span className="mr-1 text-accent">@</span>
                  {card.name}
                </span>

                <Badge tone="accent">{card.role_tag || '角色卡'}</Badge>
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
          const MIcon = !isGroup ? MODALITY_ICONS[nd.data.modality] : Layers;
          const badgeLabel = isGroup ? '分组' : MODALITY_BADGE_LABELS[nd.data.modality];
          const modDot = !isGroup ? MODALITY_DOT_VAR[nd.data.modality] : '';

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
                  <MIcon
                    style={modDot ? { color: modDot } : undefined}
                    className="h-3.5 w-3.5 text-fg-muted"
                  />
                )}
              </div>

              <span className="flex min-w-0 flex-1 items-center gap-1.5">
                {modDot && (
                  <span
                    style={{ backgroundColor: modDot }}
                    className="h-1.5 w-1.5 shrink-0 rounded-full"
                  />
                )}
                <span className="truncate font-medium text-fg">
                  {nd.data.title || badgeLabel}
                </span>
              </span>

              <Badge tone="neutral">{badgeLabel}</Badge>
            </button>
          );
        })}
      </div>
    </div>
  );
}
