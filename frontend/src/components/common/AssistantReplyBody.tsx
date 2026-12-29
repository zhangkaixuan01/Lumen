import {
  Children,
  Fragment,
  type ReactNode,
  cloneElement,
  createContext,
  isValidElement,
  memo,
  useContext,
  useInsertionEffect,
  useMemo,
  useState,
} from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { FileText, Image as ImageIcon, Layers, Music, UserRound, Video } from 'lucide-react';
import {
  MarkdownCodeBlock,
  MarkdownTableBlock,
  SafeMarkdownImage,
  SafeMarkdownLink,
  preprocessStreamingMarkdown,
} from '@/components/common/MarkdownBlocks';
import { mergeActiveCharacterCards, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { CharacterCardItem, EntityLinkItem, LumenNode, NodeModality } from '@/types/canvas';

const REMARK_PLUGINS: React.ComponentProps<typeof ReactMarkdown>['remarkPlugins'] = [
  [remarkGfm, { singleTilde: false }],
];

const STREAMING_CURSOR_STYLE_ID = 'lumen-inline-streaming-cursor-css';
const STREAMING_CURSOR_CSS = `
@keyframes lumen-stream-caret-blink {
  0%, 49% { opacity: 1; }
  50%, 100% { opacity: 0.22; }
}
[data-lumen-stream-cursor="true"]:empty::after,
[data-lumen-stream-cursor="true"] > :is(p, h1, h2, h3, h4, h5, h6):last-child::after,
[data-lumen-stream-cursor="true"] > blockquote:last-child > :is(p, h1, h2, h3, h4, h5, h6):last-child::after,
[data-lumen-stream-cursor="true"] > :is(ul, ol):last-child > li:last-child:not(:has(> :is(p, ul, ol, blockquote, div)))::after,
[data-lumen-stream-cursor="true"] > :is(ul, ol):last-child > li:last-child > p:last-child::after,
[data-lumen-stream-cursor="true"] > :is(ul, ol):last-child > li:last-child > :is(ul, ol):last-child > li:last-child:not(:has(> :is(p, ul, ol, blockquote, div)))::after,
[data-lumen-stream-cursor="true"] > :is(ul, ol):last-child > li:last-child > :is(ul, ol):last-child > li:last-child > p:last-child::after,
[data-lumen-stream-cursor="true"] > div:last-child pre:last-of-type > code::after,
[data-lumen-stream-cursor="true"] > div:last-child table tbody > tr:last-child > :is(td, th):last-child::after {
  content: "";
  display: inline-block;
  width: 2px;
  height: 14px;
  margin-left: 2px;
  vertical-align: middle;
  border-radius: 1px;
  background-color: var(--lm-accent, currentColor);
  animation: lumen-stream-caret-blink 1s ease-in-out infinite;
}
`;

let streamingCursorStyleInjected = false;
function ensureStreamingCursorStyle(): void {
  if (streamingCursorStyleInjected || typeof document === 'undefined') return;
  if (document.getElementById(STREAMING_CURSOR_STYLE_ID)) {
    streamingCursorStyleInjected = true;
    return;
  }
  const styleEl = document.createElement('style');
  styleEl.id = STREAMING_CURSOR_STYLE_ID;
  styleEl.textContent = STREAMING_CURSOR_CSS;
  document.head.appendChild(styleEl);
  streamingCursorStyleInjected = true;
}

const MODALITY_PILL_ICONS: Record<NodeModality, typeof ImageIcon> = {
  text: FileText,
  image: ImageIcon,
  video: Video,
  audio: Music,
};

const GROUP_DOT_COLORS: Record<string, string> = {
  slate: 'var(--lm-fg-faint)',
  blue: 'var(--lm-mod-text)',
  emerald: 'var(--lm-mod-audio)',
  amber: 'var(--lm-warn)',
  rose: 'var(--lm-mod-image)',
  violet: 'var(--lm-mod-video)',
};

/**
 * Fallback sanitizer ensuring raw internal short aliases (e.g. [n1a2b3], (g3f1a2), `n8k4p2`)
 * and raw node/edge IDs (e.g. nod_xxx, edg_xxx) never leak into the rendered assistant reply.
 */
export function cleanLeakedAliases(raw: string): string {
  return raw
    .replace(
      /\s*[(\uff08]\s*(?:[ng](?=[a-z0-9]*\d)[a-z0-9]{3,8}|(?:nod|edg)_[A-Za-z0-9_-]{4,64})\s*[)\uff09]/g,
      '',
    )
    .replace(
      /`(?:[ng](?=[a-z0-9]*\d)[a-z0-9]{3,8}|(?:nod|edg)_[A-Za-z0-9_-]{4,64})`/g,
      '',
    )
    .replace(
      /\[(?:[ng](?=[a-z0-9]*\d)[a-z0-9]{3,8}|(?:nod|edg)_[A-Za-z0-9_-]{4,64})\]/g,
      '',
    )
    .replace(/@[ng](?=[a-z0-9]*\d)[a-z0-9]{4,8}\b/g, '')
    .replace(/\b(?:nod|edg)_[A-Za-z0-9_-]{4,64}\b/g, '');
}

/**
 * Normalize full-width/half-width brackets, colons, spaces, and middle dots so
 * `[参考帧·墙角坐姿（全身）]` cleanly matches `参考帧 · 墙角坐姿 (全身)`.
 */
function normalizePillMatchKey(raw: string): string {
  return raw
    .trim()
    .replace(/\u3000/g, ' ')
    .replace(/（/g, '(')
    .replace(/）/g, ')')
    .replace(/【/g, '[')
    .replace(/】/g, ']')
    .replace(/：/g, ':')
    .replace(/[•‧・●]/g, '·')
    .replace(/\s*·\s*/g, '·')
    .replace(/\s*\(\s*/g, '(')
    .replace(/\s*\)/g, ')')
    .replace(/\s*:\s*/g, ':')
    .replace(/\s+/g, ' ')
    .toLowerCase();
}

function titleToFlexibleRegexPattern(title: string): string {
  const canonical = title
    .trim()
    .replace(/\u3000/g, ' ')
    .replace(/（/g, '(')
    .replace(/）/g, ')')
    .replace(/：/g, ':')
    .replace(/[•‧・●]/g, '·')
    .replace(/\s*·\s*/g, '·')
    .replace(/\s*\(\s*/g, '(')
    .replace(/\s*\)/g, ')')
    .replace(/\s*:\s*/g, ':')
    .replace(/\s+/g, ' ');
  let out = '';
  for (let i = 0; i < canonical.length; i += 1) {
    const ch = canonical[i];
    if (ch === '(') {
      out += '\\s*[(\\uff08]\\s*';
    } else if (ch === ')') {
      out += '\\s*[)\\uff09]';
    } else if (ch === '·') {
      out += '\\s*[·•‧・●]\\s*';
    } else if (ch === ':') {
      out += '\\s*[:：]\\s*';
    } else if (ch === ' ') {
      out += '\\s+';
    } else {
      out += ch.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    }
  }
  return out;
}

function resolveCharacterCardAvatar(
  card: CharacterCardItem,
  liveNodesById: Map<string, LumenNode>,
): string {
  const direct = card.avatar_url?.trim() || card.reference_image_urls?.[0]?.trim() || '';
  if (direct) return direct;
  const sourceIds = card.source_node_ids;
  if (!Array.isArray(sourceIds) || sourceIds.length === 0) return '';
  for (const sid of sourceIds) {
    if (!sid) continue;
    const nd =
      liveNodesById.get(sid) ??
      useCanvasStore.getState().nodes.find((n) => !n.hidden && n.id === sid);
    if (nd && nd.type === 'mediaNode') {
      const thumb = (nd.data.output?.thumbnail_url || nd.data.output?.url || '').trim();
      if (thumb) return thumb;
    }
  }
  return '';
}

function CharacterCardPill({
  card,
  liveNodesById,
}: {
  card: CharacterCardItem;
  liveNodesById: Map<string, LumenNode>;
}) {
  const avatar = resolveCharacterCardAvatar(card, liveNodesById);
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  const showAvatar = Boolean(avatar) && failedSrc !== avatar;

  return (
    <button
      type="button"
      title={`角色卡：${card.name}（点击打开角色卡管理）`}
      onClick={() => useRuntimeStore.getState().openCharacterModal(true)}
      className="mx-0.5 inline-flex h-[22px] items-center gap-1.5 rounded-[6px] border border-accent/30 bg-accent-soft/75 px-2 align-middle text-[12px] font-medium text-fg transition-colors hover:border-accent/55 hover:bg-accent-soft cursor-pointer"
    >
      {showAvatar ? (
        <img
          src={avatar}
          alt=""
          onError={() => setFailedSrc(avatar)}
          className="h-3.5 w-3.5 shrink-0 rounded-full object-cover"
        />
      ) : (
        <UserRound className="h-3 w-3 shrink-0 text-accent" strokeWidth={1.85} />
      )}
      <span className="max-w-[140px] truncate">{card.name}</span>
    </button>
  );
}

function renderCharacterCardPill(
  card: CharacterCardItem,
  key: string,
  liveNodesById: Map<string, LumenNode>,
): ReactNode {
  return <CharacterCardPill key={key} card={card} liveNodesById={liveNodesById} />;
}

function renderNodePill(
  nd: LumenNode,
  key: string,
  onFocusNode: (nodeId: string) => void,
): ReactNode {
  if (nd.type === 'groupNode') {
    const dotColor = GROUP_DOT_COLORS[nd.data.color ?? 'slate'] ?? GROUP_DOT_COLORS.slate;
    return (
      <button
        key={key}
        type="button"
        title={`定位到分组：${nd.data.title}`}
        onClick={() => onFocusNode(nd.id)}
        className="mx-0.5 inline-flex h-[22px] items-center gap-1.5 rounded-[6px] border border-line bg-control px-2 align-middle text-[12px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer"
      >
        <Layers className="h-3 w-3 shrink-0 text-fg-muted" strokeWidth={1.75} />
        <span
          className="h-1.5 w-1.5 shrink-0 rounded-full"
          style={{ backgroundColor: dotColor }}
        />
        <span className="max-w-[140px] truncate">{nd.data.title}</span>
      </button>
    );
  }
  const thumb = nd.data.output?.thumbnail_url || nd.data.output?.url || '';
  const showImg = nd.data.modality === 'image' && Boolean(thumb);
  const ModIcon = MODALITY_PILL_ICONS[nd.data.modality] ?? FileText;
  return (
    <button
      key={key}
      type="button"
      title={`定位到节点：${nd.data.title}`}
      onClick={() => onFocusNode(nd.id)}
      className="mx-0.5 inline-flex h-[22px] items-center gap-1.5 rounded-[6px] border border-line bg-control px-2 align-middle text-[12px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer"
    >
      {showImg ? (
        <img src={thumb} alt="" className="h-3.5 w-3.5 shrink-0 rounded-[3px] object-cover" />
      ) : (
        <ModIcon className="h-3 w-3 shrink-0 text-fg-muted" strokeWidth={1.75} />
      )}
      <span className="max-w-[140px] truncate">{nd.data.title}</span>
    </button>
  );
}

const SKIP_PILL_RECURSION_TAGS = new Set([
  'code',
  'pre',
  'button',
  'a',
  'img',
  'ul',
  'ol',
  'p',
  'blockquote',
  'table',
  'thead',
  'tbody',
  'tr',
  'td',
  'th',
  'input',
]);

interface AssistantReplyMdContextValue {
  streaming: boolean;
  compact: boolean;
  compiledNodeRegex: RegExp | null;
  bracketOffsetsByTitle: Map<string, number[]>;
  linksByTitle: Map<string, EntityLinkItem[]>;
  normalizedLinksByTitle: Map<string, EntityLinkItem[]>;
  liveNodesById: Map<string, LumenNode>;
  nodesByTitle: Map<string, LumenNode>;
  normalizedNodesByTitle: Map<string, LumenNode>;
  characterCardsByNormName: Map<string, CharacterCardItem>;
  onFocusNode: (nodeId: string) => void;
}

const EMPTY_OFFSETS_MAP = new Map<string, number[]>();
const EMPTY_LINKS_MAP = new Map<string, EntityLinkItem[]>();
const EMPTY_NODES_MAP = new Map<string, LumenNode>();
const EMPTY_CHAR_MAP = new Map<string, CharacterCardItem>();
const EMPTY_CHAR_LIST: CharacterCardItem[] = [];
const NOOP_FOCUS = () => {};

const AssistantReplyMdContext = createContext<AssistantReplyMdContextValue>({
  streaming: false,
  compact: false,
  compiledNodeRegex: null,
  bracketOffsetsByTitle: EMPTY_OFFSETS_MAP,
  linksByTitle: EMPTY_LINKS_MAP,
  normalizedLinksByTitle: EMPTY_LINKS_MAP,
  liveNodesById: EMPTY_NODES_MAP,
  nodesByTitle: EMPTY_NODES_MAP,
  normalizedNodesByTitle: EMPTY_NODES_MAP,
  characterCardsByNormName: EMPTY_CHAR_MAP,
  onFocusNode: NOOP_FOCUS,
});

function countOffsetsBefore(
  offsets: readonly number[] | undefined,
  startOffset: number | undefined,
): number {
  if (!offsets || offsets.length === 0 || typeof startOffset !== 'number') return 0;
  let lo = 0;
  let hi = offsets.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (offsets[mid] < startOffset) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  return lo;
}

function renderStringWithPillsPure(
  rawStr: string,
  keyPrefix: string,
  ctx: AssistantReplyMdContextValue,
  startOffset: number | undefined,
  localOccByTitle: Map<string, number>,
): ReactNode {
  const {
    compiledNodeRegex,
    bracketOffsetsByTitle,
    linksByTitle,
    normalizedLinksByTitle,
    liveNodesById,
    nodesByTitle,
    normalizedNodesByTitle,
    characterCardsByNormName,
    onFocusNode,
  } = ctx;
  if (!compiledNodeRegex || !rawStr || (!rawStr.includes('@') && !rawStr.includes('['))) {
    return rawStr;
  }
  const re = compiledNodeRegex;
  re.lastIndex = 0;
  let m = re.exec(rawStr);
  if (!m) return rawStr;

  const parts: ReactNode[] = [];
  let lastIndex = 0;
  let segIdx = 0;

  while (m !== null) {
    if (m.index > lastIndex) {
      parts.push(rawStr.slice(lastIndex, m.index));
    }
    const isBracketMatch = Boolean(m[2]);
    const matchedTitle = (m[2] || m[1] || '').trim();
    const normTitle = normalizePillMatchKey(matchedTitle);
    const linksForTitle = linksByTitle.get(matchedTitle) ?? normalizedLinksByTitle.get(normTitle);
    let resolvedNode: LumenNode | undefined;
    let handledByEntityLink = false;

    if (isBracketMatch) {
      const occKey = normTitle || matchedTitle;
      const localIdx = localOccByTitle.get(occKey) ?? 0;
      localOccByTitle.set(occKey, localIdx + 1);
      const occIdx =
        countOffsetsBefore(bracketOffsetsByTitle.get(occKey), startOffset) + localIdx;

      if (linksForTitle && linksForTitle.length > 0) {
        let matchedLink = linksForTitle.find((l) => l.occ === occIdx);
        if (
          !matchedLink &&
          linksForTitle.every((l) => l.node_id === linksForTitle[0].node_id)
        ) {
          matchedLink = linksForTitle[0];
        }
        if (matchedLink?.node_id) {
          handledByEntityLink = true;
          resolvedNode = liveNodesById.get(matchedLink.node_id);
        }
      }
    } else if (
      linksForTitle &&
      linksForTitle.length > 0 &&
      linksForTitle.every((l) => l.node_id === linksForTitle[0].node_id)
    ) {
      handledByEntityLink = true;
      resolvedNode = liveNodesById.get(linksForTitle[0].node_id);
    }

    if (!handledByEntityLink) {
      resolvedNode = nodesByTitle.get(matchedTitle) ?? normalizedNodesByTitle.get(normTitle);
    }

    const resolvedCharacterCard = !resolvedNode
      ? characterCardsByNormName.get(normTitle)
      : undefined;

    segIdx += 1;
    if (resolvedNode) {
      parts.push(
        renderNodePill(resolvedNode, `${keyPrefix}_nd_${resolvedNode.id}_${segIdx}`, onFocusNode),
      );
    } else if (resolvedCharacterCard) {
      parts.push(
        renderCharacterCardPill(
          resolvedCharacterCard,
          `${keyPrefix}_cc_${resolvedCharacterCard.id || normTitle}_${segIdx}`,
          liveNodesById,
        ),
      );
    } else {
      parts.push(m[0]);
    }
    lastIndex = re.lastIndex;
    m = re.exec(rawStr);
  }

  if (lastIndex < rawStr.length) {
    parts.push(rawStr.slice(lastIndex));
  }
  return <Fragment key={keyPrefix}>{parts}</Fragment>;
}

const SKIP_PILL_RECURSION_COMPONENTS = new Set<unknown>([
  MarkdownCodeBlock,
  MarkdownTableBlock,
  SafeMarkdownLink,
  SafeMarkdownImage,
]);

function injectPillsPure(
  children: ReactNode,
  keyPrefix: string,
  ctx: AssistantReplyMdContextValue,
  startOffset: number | undefined,
  localOccByTitle: Map<string, number>,
): ReactNode {
  if (!ctx.compiledNodeRegex) return children;
  return Children.map(children, (child, idx) => {
    if (typeof child === 'string') {
      return renderStringWithPillsPure(
        child,
        `${keyPrefix}_${idx}`,
        ctx,
        startOffset,
        localOccByTitle,
      );
    }
    if (!isValidElement<{ children?: ReactNode }>(child)) {
      return child;
    }
    if (
      (typeof child.type === 'string' && SKIP_PILL_RECURSION_TAGS.has(child.type)) ||
      SKIP_PILL_RECURSION_COMPONENTS.has(child.type)
    ) {
      return child;
    }
    if (child.props.children === undefined) {
      return child;
    }
    return cloneElement(
      child,
      undefined,
      injectPillsPure(
        child.props.children,
        `${keyPrefix}_${idx}`,
        ctx,
        startOffset,
        localOccByTitle,
      ),
    );
  });
}

function useInjectedPills(
  children: ReactNode,
  tag: string,
  startOffset: number | undefined,
): ReactNode {
  const ctx = useContext(AssistantReplyMdContext);
  const localOccByTitle = new Map<string, number>();
  return injectPillsPure(children, `${tag}_${startOffset ?? 'x'}`, ctx, startOffset, localOccByTitle);
}

const AssistantP: NonNullable<Components['p']> = ({ children, node }) => {
  const content = useInjectedPills(children, 'p', node?.position?.start?.offset);
  return <p className="whitespace-pre-wrap break-words leading-relaxed">{content}</p>;
};

const AssistantH1: NonNullable<Components['h1']> = ({ children, node }) => {
  const { compact } = useContext(AssistantReplyMdContext);
  const content = useInjectedPills(children, 'h1', node?.position?.start?.offset);
  return (
    <h1
      className={`${
        compact ? 'text-[14px]' : 'text-[16px]'
      } pt-1 font-semibold leading-snug tracking-tight text-fg`}
    >
      {content}
    </h1>
  );
};

const AssistantH2: NonNullable<Components['h2']> = ({ children, node }) => {
  const { compact } = useContext(AssistantReplyMdContext);
  const content = useInjectedPills(children, 'h2', node?.position?.start?.offset);
  return (
    <h2
      className={`${
        compact ? 'text-[13px]' : 'text-[14.5px]'
      } pt-1 font-semibold leading-snug text-fg`}
    >
      {content}
    </h2>
  );
};

const AssistantH3: NonNullable<Components['h3']> = ({ children, node }) => {
  const content = useInjectedPills(children, 'h3', node?.position?.start?.offset);
  return <h3 className="pt-0.5 text-[13.5px] font-semibold leading-snug text-fg">{content}</h3>;
};

const AssistantH4: NonNullable<Components['h4']> = ({ children, node }) => {
  const content = useInjectedPills(children, 'h4', node?.position?.start?.offset);
  return <h4 className="pt-0.5 text-[13px] font-semibold leading-snug text-fg">{content}</h4>;
};

const AssistantH5: NonNullable<Components['h5']> = ({ children, node }) => {
  const content = useInjectedPills(children, 'h5', node?.position?.start?.offset);
  return <h5 className="text-[12.5px] font-semibold leading-snug text-fg-muted">{content}</h5>;
};

const AssistantH6: NonNullable<Components['h6']> = ({ children, node }) => {
  const content = useInjectedPills(children, 'h6', node?.position?.start?.offset);
  return <h6 className="text-[12px] font-semibold leading-snug text-fg-muted">{content}</h6>;
};

const AssistantUl: NonNullable<Components['ul']> = ({ children, className }) => (
  <ul
    className={`${
      className?.includes('contains-task-list') ? 'list-none pl-1' : 'list-disc pl-4.5'
    } space-y-1 [&_ul]:mt-1 [&_ol]:mt-1`}
  >
    {children}
  </ul>
);

const AssistantOl: NonNullable<Components['ol']> = ({ children }) => (
  <ol className="list-decimal space-y-1 pl-4.5 [&_ul]:mt-1 [&_ol]:mt-1">{children}</ol>
);

const AssistantLi: NonNullable<Components['li']> = ({ children, className, node }) => {
  const content = useInjectedPills(children, 'li', node?.position?.start?.offset);
  return (
    <li
      className={`leading-relaxed ${
        className?.includes('task-list-item') ? 'list-none relative pl-5' : ''
      }`}
    >
      {content}
    </li>
  );
};

const AssistantInput: NonNullable<Components['input']> = ({ type, checked }) => {
  if (type !== 'checkbox') return null;
  return (
    <input
      type="checkbox"
      checked={Boolean(checked)}
      readOnly
      disabled
      className="-ml-5 mr-1.5 inline-block h-3.5 w-3.5 rounded-[4px] align-middle accent-accent"
    />
  );
};

const AssistantBlockquote: NonNullable<Components['blockquote']> = ({ children }) => (
  <blockquote className="my-1.5 space-y-1 rounded-r-[6px] border-l-2 border-accent/45 bg-control/35 py-1.5 pr-2.5 pl-3 text-fg-muted">
    {children}
  </blockquote>
);

const AssistantHr: NonNullable<Components['hr']> = () => <hr className="my-2.5 border-line" />;

const AssistantStrong: NonNullable<Components['strong']> = ({ children }) => (
  <strong className="font-semibold text-fg">{children}</strong>
);

const AssistantEm: NonNullable<Components['em']> = ({ children }) => (
  <em className="italic">{children}</em>
);

const AssistantDel: NonNullable<Components['del']> = ({ children }) => (
  <del className="text-fg-faint line-through">{children}</del>
);

const AssistantLink: NonNullable<Components['a']> = ({ href, children }) => (
  <SafeMarkdownLink href={href}>{children}</SafeMarkdownLink>
);

const AssistantImg: NonNullable<Components['img']> = ({ src, alt }) => (
  <SafeMarkdownImage src={src} alt={alt} />
);

const AssistantPre: NonNullable<Components['pre']> = ({ children }) => {
  const { compact, streaming } = useContext(AssistantReplyMdContext);
  return <MarkdownCodeBlock compact={compact} streaming={streaming}>{children}</MarkdownCodeBlock>;
};

const AssistantCode: NonNullable<Components['code']> = ({ className, children }) => (
  <code
    className={
      className
        ? `${className} rounded-[5px] border border-line bg-control px-1.5 py-0.5 font-mono text-[12px] text-fg`
        : 'rounded-[5px] border border-line bg-control px-1.5 py-0.5 font-mono text-[12px] text-fg'
    }
  >
    {children}
  </code>
);

const AssistantTable: NonNullable<Components['table']> = ({ children }) => {
  const { compact } = useContext(AssistantReplyMdContext);
  return <MarkdownTableBlock compact={compact}>{children}</MarkdownTableBlock>;
};

const AssistantTh: NonNullable<Components['th']> = ({ children, style, node }) => {
  const content = useInjectedPills(children, 'th', node?.position?.start?.offset);
  return <th style={style}>{content}</th>;
};

const AssistantTd: NonNullable<Components['td']> = ({ children, style, node }) => {
  const content = useInjectedPills(children, 'td', node?.position?.start?.offset);
  return <td style={style}>{content}</td>;
};

SKIP_PILL_RECURSION_COMPONENTS.add(AssistantCode);
SKIP_PILL_RECURSION_COMPONENTS.add(AssistantPre);
SKIP_PILL_RECURSION_COMPONENTS.add(AssistantLink);
SKIP_PILL_RECURSION_COMPONENTS.add(AssistantImg);
SKIP_PILL_RECURSION_COMPONENTS.add(AssistantP);
SKIP_PILL_RECURSION_COMPONENTS.add(AssistantUl);
SKIP_PILL_RECURSION_COMPONENTS.add(AssistantOl);
SKIP_PILL_RECURSION_COMPONENTS.add(AssistantBlockquote);
SKIP_PILL_RECURSION_COMPONENTS.add(AssistantTable);
SKIP_PILL_RECURSION_COMPONENTS.add(AssistantInput);

const ASSISTANT_MD_COMPONENTS: Components = {
  p: AssistantP,
  h1: AssistantH1,
  h2: AssistantH2,
  h3: AssistantH3,
  h4: AssistantH4,
  h5: AssistantH5,
  h6: AssistantH6,
  ul: AssistantUl,
  ol: AssistantOl,
  li: AssistantLi,
  input: AssistantInput,
  blockquote: AssistantBlockquote,
  hr: AssistantHr,
  strong: AssistantStrong,
  em: AssistantEm,
  del: AssistantDel,
  a: AssistantLink,
  img: AssistantImg,
  pre: AssistantPre,
  code: AssistantCode,
  table: AssistantTable,
  th: AssistantTh,
  td: AssistantTd,
};

const FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const FENCE_CLOSE_RE = /^ {0,3}(`{3,}|~{3,})\s*$/;
const INDENTED_OR_LIST_CONTINUATION_RE = /^(?:\s{2,}|\t|\d+[.)]|[-*+]\s)/;
const REF_LINK_DEF_RE = /^ {0,3}\[[^\]]+\]:/;

/**
 * Splits streaming Markdown into finalized top-level blocks and a live tail block (`FE-A-P0-1`).
 * Only splits at top-level blank lines (`\n\n`) outside fenced code blocks (` ``` ` / `~~~`),
 * GFM pipe tables, blockquotes, reference link definitions, and indented/list continuations.
 */
export function splitStreamingMarkdownBlocks(md: string): {
  stableBlocks: string[];
  tailBlock: string;
} {
  if (!md) return { stableBlocks: [], tailBlock: '' };
  const normalized = md.includes('\r') ? md.replace(/\r\n/g, '\n') : md;
  if (!normalized.includes('\n\n')) {
    return { stableBlocks: [], tailBlock: normalized };
  }

  const lines = normalized.split('\n');
  const len = lines.length;
  const stableBlocks: string[] = [];

  let blockStart = 0;
  let fenceChar: '`' | '~' | null = null;
  let fenceLen = 0;
  let prevNonEmptyLine = '';

  let i = 0;
  while (i < len) {
    const line = lines[i];

    if (fenceChar !== null) {
      const closeMatch = FENCE_CLOSE_RE.exec(line);
      if (closeMatch && closeMatch[1][0] === fenceChar && closeMatch[1].length >= fenceLen) {
        fenceChar = null;
        fenceLen = 0;
      }
      if (line.trim().length > 0) prevNonEmptyLine = line;
      i += 1;
      continue;
    }

    const openMatch = FENCE_OPEN_RE.exec(line);
    if (openMatch) {
      const marker = openMatch[1];
      const info = openMatch[2] ?? '';
      if (marker[0] !== '`' || !info.includes('`')) {
        fenceChar = marker[0] as '`' | '~';
        fenceLen = marker.length;
        prevNonEmptyLine = line;
        i += 1;
        continue;
      }
    }

    if (line.trim().length === 0) {
      const blankStart = i;
      while (i < len && lines[i].trim().length === 0) {
        i += 1;
      }
      // Keep trailing blank lines attached to the tail block until the next block begins
      if (i >= len) {
        break;
      }
      const nextLine = lines[i];
      const hasPrevContent = blankStart > blockStart;
      const isIndentedOrList = INDENTED_OR_LIST_CONTINUATION_RE.test(nextLine);
      const isPipeTableContinuation =
        /^\s*\|/.test(nextLine) ||
        (prevNonEmptyLine.includes('|') && nextLine.includes('|'));
      const isBlockquoteContinuation =
        /^\s*>/.test(prevNonEmptyLine) && /^\s*>/.test(nextLine);
      const isRefLinkDef = REF_LINK_DEF_RE.test(nextLine);

      if (
        hasPrevContent &&
        !isIndentedOrList &&
        !isPipeTableContinuation &&
        !isBlockquoteContinuation &&
        !isRefLinkDef
      ) {
        const blockText = lines.slice(blockStart, blankStart).join('\n');
        if (blockText.trim().length > 0) {
          stableBlocks.push(blockText);
        }
        blockStart = i;
      }
      continue;
    }

    prevNonEmptyLine = line;
    i += 1;
  }

  const tailBlock = lines.slice(blockStart).join('\n');
  return { stableBlocks, tailBlock };
}

const StableMarkdownBlock = memo(function StableMarkdownBlock({
  content,
}: {
  content: string;
}) {
  return (
    <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={ASSISTANT_MD_COMPONENTS}>
      {content}
    </ReactMarkdown>
  );
});

/**
 * Rich GFM Markdown + Clickable `@NodeTitle` / `[NodeTitle]` pill renderer shared by
 * Right Agent Panel (`MainChatDrawer`) and `BottomTaskComposer` Floating Agent Reply Card.
 * Supports GFM tables (with scroll, TSV/MD copy & fullscreen viewer), fenced code blocks
 * with copy bar, H1-H6, nested lists, task lists, safe links, strikethrough, and blockquotes.
 */
export const AssistantReplyBody = memo(function AssistantReplyBody({
  text,
  nodesByTitle,
  nodesById,
  characterCards,
  onFocusNode,
  entityLinks,
  streamingCursor = false,
  compact = false,
}: {
  text: string;
  nodesByTitle: Map<string, LumenNode>;
  nodesById?: Map<string, LumenNode>;
  characterCards?: CharacterCardItem[];
  onFocusNode: (nodeId: string) => void;
  entityLinks?: EntityLinkItem[];
  streamingCursor?: boolean;
  compact?: boolean;
}) {
  const hasExternalNodesById = nodesById !== undefined;
  const hasExternalChars = characterCards !== undefined;
  const fallbackGraphMetaVersion = useCanvasStore((s) =>
    hasExternalNodesById || !entityLinks || entityLinks.length === 0 ? 0 : s.graphMetaVersion,
  );
  const storeFolderChars = useCanvasStore((s) =>
    hasExternalChars ? EMPTY_CHAR_LIST : s.folderCharacterCards,
  );
  const storeCanvasChars = useCanvasStore((s) =>
    hasExternalChars ? EMPTY_CHAR_LIST : s.canvasCharacterCards,
  );

  const activeCharacterCards = useMemo(() => {
    if (characterCards !== undefined) return characterCards;
    if (storeFolderChars.length === 0 && storeCanvasChars.length === 0) return EMPTY_CHAR_LIST;
    return mergeActiveCharacterCards(storeFolderChars, storeCanvasChars);
  }, [characterCards, storeCanvasChars, storeFolderChars]);

  const characterCardsByNormName = useMemo(() => {
    if (activeCharacterCards.length === 0) return EMPTY_CHAR_MAP;
    const map = new Map<string, CharacterCardItem>();
    for (const card of activeCharacterCards) {
      const cleanName = card.name?.trim();
      if (cleanName) {
        const nk = normalizePillMatchKey(cleanName);
        if (nk && !map.has(nk)) map.set(nk, card);
      }
      if (Array.isArray(card.aliases)) {
        for (const al of card.aliases) {
          const cleanAl = typeof al === 'string' ? al.trim() : '';
          if (cleanAl) {
            const ak = normalizePillMatchKey(cleanAl);
            if (ak && !map.has(ak)) map.set(ak, card);
          }
        }
      }
    }
    return map.size > 0 ? map : EMPTY_CHAR_MAP;
  }, [activeCharacterCards]);

  const normalizedNodesByTitle = useMemo(() => {
    if (nodesByTitle.size === 0) return EMPTY_NODES_MAP;
    const map = new Map<string, LumenNode>();
    for (const [title, nd] of nodesByTitle.entries()) {
      const nk = normalizePillMatchKey(title);
      if (nk && !map.has(nk)) map.set(nk, nd);
    }
    return map.size > 0 ? map : EMPTY_NODES_MAP;
  }, [nodesByTitle]);

  const liveNodesById = useMemo(() => {
    if (nodesById !== undefined) return nodesById;
    void fallbackGraphMetaVersion;
    const targetIds = new Set<string>();
    if (entityLinks && entityLinks.length > 0) {
      for (const l of entityLinks) {
        if (l.node_id) targetIds.add(l.node_id);
      }
    }
    for (const card of activeCharacterCards) {
      if (Array.isArray(card.source_node_ids)) {
        for (const sid of card.source_node_ids) {
          if (sid) targetIds.add(sid);
        }
      }
    }
    if (targetIds.size === 0) return EMPTY_NODES_MAP;
    const byId = new Map<string, LumenNode>();
    for (const n of useCanvasStore.getState().nodes) {
      if (!n.hidden && targetIds.has(n.id) && (n.type === 'mediaNode' || n.type === 'groupNode')) {
        byId.set(n.id, n);
      }
    }
    return byId;
  }, [activeCharacterCards, entityLinks, fallbackGraphMetaVersion, nodesById]);

  const { linksByTitle, normalizedLinksByTitle } = useMemo(() => {
    if (!entityLinks || entityLinks.length === 0) {
      return { linksByTitle: EMPTY_LINKS_MAP, normalizedLinksByTitle: EMPTY_LINKS_MAP };
    }
    const map = new Map<string, EntityLinkItem[]>();
    const normMap = new Map<string, EntityLinkItem[]>();
    for (const link of entityLinks) {
      const t = (link.title || '').trim();
      if (!t || !link.node_id) continue;
      const list = map.get(t);
      if (list) list.push(link);
      else map.set(t, [link]);
      const nk = normalizePillMatchKey(t);
      if (nk) {
        const nList = normMap.get(nk);
        if (nList) nList.push(link);
        else normMap.set(nk, [link]);
      }
    }
    return {
      linksByTitle: map.size > 0 ? map : EMPTY_LINKS_MAP,
      normalizedLinksByTitle: normMap.size > 0 ? normMap : EMPTY_LINKS_MAP,
    };
  }, [entityLinks]);

  const cleanedText = useMemo(() => cleanLeakedAliases(text || ''), [text]);

  const { stableBlocks, tailBlock, processedMarkdown } = useMemo(() => {
    if (streamingCursor && linksByTitle.size === 0) {
      const { stableBlocks: blocks, tailBlock: rawTail } =
        splitStreamingMarkdownBlocks(cleanedText);
      const processedTail = preprocessStreamingMarkdown(rawTail, true);
      return {
        stableBlocks: blocks,
        tailBlock: processedTail,
        processedMarkdown: '',
      };
    }
    return {
      stableBlocks: null as string[] | null,
      tailBlock: '',
      processedMarkdown: preprocessStreamingMarkdown(cleanedText, streamingCursor),
    };
  }, [cleanedText, linksByTitle.size, streamingCursor]);

  const { nodePatternSource, compiledNodeRegex } = useMemo(() => {
    const titleByNorm = new Map<string, string>();
    const addCandidate = (rawTitle: string) => {
      const trimmed = rawTitle.trim();
      if (!trimmed) return;
      const nk = normalizePillMatchKey(trimmed);
      if (nk && !titleByNorm.has(nk)) {
        titleByNorm.set(nk, trimmed);
      }
    };
    for (const k of nodesByTitle.keys()) {
      if (k) addCandidate(k);
    }
    for (const k of linksByTitle.keys()) {
      if (k) addCandidate(k);
    }
    for (const card of activeCharacterCards) {
      if (card.name) addCandidate(card.name);
      if (Array.isArray(card.aliases)) {
        for (const al of card.aliases) {
          if (typeof al === 'string' && al.trim()) addCandidate(al);
        }
      }
    }
    if (titleByNorm.size === 0) {
      return {
        nodePatternSource: null as string | null,
        compiledNodeRegex: null as RegExp | null,
      };
    }
    const titles = Array.from(titleByNorm.values())
      .filter(Boolean)
      .sort((a, b) => b.length - a.length);
    if (titles.length === 0) {
      return {
        nodePatternSource: null as string | null,
        compiledNodeRegex: null as RegExp | null,
      };
    }
    const escaped = titles.map((t) => titleToFlexibleRegexPattern(t)).join('|');
    const source = `(?:@(${escaped})|\\[\\s*(${escaped})\\s*\\](?!\\())`;
    return {
      nodePatternSource: source,
      compiledNodeRegex: new RegExp(source, 'g'),
    };
  }, [activeCharacterCards, linksByTitle, nodesByTitle]);

  const bracketOffsetsByTitle = useMemo(() => {
    if (
      linksByTitle.size === 0 ||
      !nodePatternSource ||
      !processedMarkdown ||
      !processedMarkdown.includes('[')
    ) {
      return EMPTY_OFFSETS_MAP;
    }
    const offsets = new Map<string, number[]>();
    const scanRe = new RegExp(nodePatternSource, 'g');
    let m = scanRe.exec(processedMarkdown);
    while (m !== null) {
      if (m[2]) {
        const occKey = normalizePillMatchKey(m[2]) || m[2];
        const list = offsets.get(occKey);
        if (list) list.push(m.index);
        else offsets.set(occKey, [m.index]);
      }
      m = scanRe.exec(processedMarkdown);
    }
    return offsets.size > 0 ? offsets : EMPTY_OFFSETS_MAP;
  }, [linksByTitle.size, nodePatternSource, processedMarkdown]);

  const mdContextValue = useMemo<AssistantReplyMdContextValue>(
    () => ({
      compact,
      streaming: streamingCursor,
      compiledNodeRegex,
      bracketOffsetsByTitle,
      linksByTitle,
      normalizedLinksByTitle,
      liveNodesById,
      nodesByTitle,
      normalizedNodesByTitle,
      characterCardsByNormName,
      onFocusNode,
    }),
    [
      compact,
      streamingCursor,
      compiledNodeRegex,
      bracketOffsetsByTitle,
      linksByTitle,
      normalizedLinksByTitle,
      liveNodesById,
      nodesByTitle,
      normalizedNodesByTitle,
      characterCardsByNormName,
      onFocusNode,
    ],
  );

  useInsertionEffect(() => {
    if (streamingCursor) {
      ensureStreamingCursorStyle();
    }
  }, [streamingCursor]);

  return (
    <div
      data-lumen-stream-cursor={streamingCursor ? 'true' : undefined}
      className={`space-y-2 break-words text-fg ${
        compact ? 'text-[13px] leading-[1.64]' : 'text-[13px] leading-[1.68]'
      }`}
    >
      <AssistantReplyMdContext.Provider value={mdContextValue}>
        {stableBlocks !== null ? (
          <>
            {stableBlocks.map((block, idx) => (
              <StableMarkdownBlock key={idx} content={block} />
            ))}
            {tailBlock && (
              <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={ASSISTANT_MD_COMPONENTS}>
                {tailBlock}
              </ReactMarkdown>
            )}
          </>
        ) : (
          <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={ASSISTANT_MD_COMPONENTS}>
            {processedMarkdown}
          </ReactMarkdown>
        )}
      </AssistantReplyMdContext.Provider>
    </div>
  );
});
