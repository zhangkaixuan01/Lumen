import {
  Children,
  Fragment,
  type ReactNode,
  cloneElement,
  createContext,
  isValidElement,
  memo,
  useContext,
  useMemo,
} from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Layers } from 'lucide-react';
import {
  MarkdownCodeBlock,
  MarkdownTableBlock,
  SafeMarkdownImage,
  SafeMarkdownLink,
  preprocessStreamingMarkdown,
} from '@/components/common/MarkdownBlocks';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { EntityLinkItem, LumenNode, NodeModality } from '@/types/canvas';

const REMARK_PLUGINS = [remarkGfm];

const MODALITY_DOT_COLORS: Record<NodeModality, string> = {
  text: 'var(--lm-mod-text)',
  image: 'var(--lm-mod-image)',
  video: 'var(--lm-mod-video)',
  audio: 'var(--lm-mod-audio)',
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
  const dotColor = MODALITY_DOT_COLORS[nd.data.modality];
  return (
    <button
      key={key}
      type="button"
      title={`定位到节点：${nd.data.title}`}
      onClick={() => onFocusNode(nd.id)}
      className="mx-0.5 inline-flex h-[22px] items-center gap-1.5 rounded-[6px] border border-line bg-control px-2 align-middle text-[12px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer"
    >
      <span
        className="h-1.5 w-1.5 shrink-0 rounded-full"
        style={{ backgroundColor: dotColor }}
      />
      {showImg && (
        <img src={thumb} alt="" className="h-3.5 w-3.5 shrink-0 rounded-[3px] object-cover" />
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
  compact: boolean;
  nodePatternSource: string | null;
  bracketOffsetsByTitle: Map<string, number[]>;
  linksByTitle: Map<string, EntityLinkItem[]>;
  liveNodesById: Map<string, LumenNode>;
  nodesByTitle: Map<string, LumenNode>;
  onFocusNode: (nodeId: string) => void;
}

const EMPTY_OFFSETS_MAP = new Map<string, number[]>();
const EMPTY_LINKS_MAP = new Map<string, EntityLinkItem[]>();
const EMPTY_NODES_MAP = new Map<string, LumenNode>();
const NOOP_FOCUS = () => {};

const AssistantReplyMdContext = createContext<AssistantReplyMdContextValue>({
  compact: false,
  nodePatternSource: null,
  bracketOffsetsByTitle: EMPTY_OFFSETS_MAP,
  linksByTitle: EMPTY_LINKS_MAP,
  liveNodesById: EMPTY_NODES_MAP,
  nodesByTitle: EMPTY_NODES_MAP,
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
    nodePatternSource,
    bracketOffsetsByTitle,
    linksByTitle,
    liveNodesById,
    nodesByTitle,
    onFocusNode,
  } = ctx;
  if (!nodePatternSource || !rawStr || (!rawStr.includes('@') && !rawStr.includes('['))) {
    return rawStr;
  }
  const re = new RegExp(nodePatternSource, 'g');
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
    const matchedTitle = m[2] || m[1] || '';
    const linksForTitle = linksByTitle.get(matchedTitle);
    let resolvedNode: LumenNode | undefined;
    let handledByEntityLink = false;

    if (isBracketMatch) {
      const localIdx = localOccByTitle.get(matchedTitle) ?? 0;
      localOccByTitle.set(matchedTitle, localIdx + 1);
      const occIdx =
        countOffsetsBefore(bracketOffsetsByTitle.get(matchedTitle), startOffset) + localIdx;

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
      resolvedNode = nodesByTitle.get(matchedTitle);
    }

    segIdx += 1;
    if (resolvedNode) {
      parts.push(
        renderNodePill(resolvedNode, `${keyPrefix}_nd_${resolvedNode.id}_${segIdx}`, onFocusNode),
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
  if (!ctx.nodePatternSource) return children;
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
  const { compact } = useContext(AssistantReplyMdContext);
  return <MarkdownCodeBlock compact={compact}>{children}</MarkdownCodeBlock>;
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

/**
 * Rich GFM Markdown + Clickable `@NodeTitle` / `[NodeTitle]` pill renderer shared by
 * Right Agent Panel (`MainChatDrawer`) and `BottomTaskComposer` Floating Agent Reply Card.
 * Supports GFM tables (with scroll, TSV/MD copy & fullscreen viewer), fenced code blocks
 * with copy bar, H1-H6, nested lists, task lists, safe links, strikethrough, and blockquotes.
 */
export const AssistantReplyBody = memo(function AssistantReplyBody({
  text,
  nodesByTitle,
  onFocusNode,
  entityLinks,
  streamingCursor = false,
  compact = false,
}: {
  text: string;
  nodesByTitle: Map<string, LumenNode>;
  onFocusNode: (nodeId: string) => void;
  entityLinks?: EntityLinkItem[];
  streamingCursor?: boolean;
  compact?: boolean;
}) {
  // Lightweight signature for linked node IDs (ignores x/y so dragging causes 0 re-renders)
  const linkedNodeSig = useCanvasStore((s) => {
    if (!entityLinks || entityLinks.length === 0) return '';
    const targetIds = new Set(entityLinks.map((l) => l.node_id).filter(Boolean));
    if (targetIds.size === 0) return '';
    let sig = '';
    for (const n of s.nodes) {
      if (!targetIds.has(n.id) || n.hidden) continue;
      if (n.type === 'groupNode') {
        sig += `G:${n.id}:${n.data.title}:${n.data.color ?? 'slate'}|`;
      } else if (n.type === 'mediaNode') {
        const thumb = n.data.output?.thumbnail_url || n.data.output?.url || '';
        sig += `M:${n.id}:${n.data.modality}:${n.data.title}:${thumb}|`;
      }
    }
    return sig;
  });

  const liveNodesById = useMemo(() => {
    void linkedNodeSig;
    const byId = new Map<string, LumenNode>();
    if (!entityLinks || entityLinks.length === 0) return byId;
    const targetIds = new Set(entityLinks.map((l) => l.node_id).filter(Boolean));
    for (const n of useCanvasStore.getState().nodes) {
      if (!n.hidden && targetIds.has(n.id) && (n.type === 'mediaNode' || n.type === 'groupNode')) {
        byId.set(n.id, n);
      }
    }
    return byId;
  }, [entityLinks, linkedNodeSig]);

  const linksByTitle = useMemo(() => {
    const map = new Map<string, EntityLinkItem[]>();
    if (!entityLinks || entityLinks.length === 0) {
      return map;
    }
    for (const link of entityLinks) {
      const t = (link.title || '').trim();
      if (!t || !link.node_id) continue;
      const list = map.get(t) ?? [];
      list.push(link);
      map.set(t, list);
    }
    return map;
  }, [entityLinks]);

  const processedMarkdown = useMemo(() => {
    const cleaned = cleanLeakedAliases(text || '');
    return preprocessStreamingMarkdown(cleaned, streamingCursor);
  }, [text, streamingCursor]);

  const { nodePatternSource, bracketOffsetsByTitle } = useMemo(() => {
    const titleSet = new Set<string>();
    for (const k of nodesByTitle.keys()) {
      if (k) titleSet.add(k);
    }
    for (const k of linksByTitle.keys()) {
      if (k) titleSet.add(k);
    }
    if (titleSet.size === 0) {
      return { nodePatternSource: null as string | null, bracketOffsetsByTitle: EMPTY_OFFSETS_MAP };
    }
    const titles = Array.from(titleSet)
      .filter(Boolean)
      .sort((a, b) => b.length - a.length);
    if (titles.length === 0) {
      return { nodePatternSource: null as string | null, bracketOffsetsByTitle: EMPTY_OFFSETS_MAP };
    }
    const escaped = titles.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|');
    const source = `(?:@(${escaped})|\\[(${escaped})\\](?!\\())`;
    const offsets = new Map<string, number[]>();
    if (processedMarkdown && processedMarkdown.includes('[')) {
      const scanRe = new RegExp(source, 'g');
      let m = scanRe.exec(processedMarkdown);
      while (m !== null) {
        if (m[2]) {
          const title = m[2];
          const list = offsets.get(title);
          if (list) list.push(m.index);
          else offsets.set(title, [m.index]);
        }
        m = scanRe.exec(processedMarkdown);
      }
    }
    return { nodePatternSource: source, bracketOffsetsByTitle: offsets };
  }, [linksByTitle, nodesByTitle, processedMarkdown]);

  const mdContextValue = useMemo<AssistantReplyMdContextValue>(
    () => ({
      compact,
      nodePatternSource,
      bracketOffsetsByTitle,
      linksByTitle,
      liveNodesById,
      nodesByTitle,
      onFocusNode,
    }),
    [
      compact,
      nodePatternSource,
      bracketOffsetsByTitle,
      linksByTitle,
      liveNodesById,
      nodesByTitle,
      onFocusNode,
    ],
  );

  return (
    <div
      className={`space-y-2 break-words text-fg ${
        compact ? 'text-[13px] leading-[1.64]' : 'text-[13px] leading-[1.68]'
      }`}
    >
      <AssistantReplyMdContext.Provider value={mdContextValue}>
        <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={ASSISTANT_MD_COMPONENTS}>
          {processedMarkdown}
        </ReactMarkdown>
      </AssistantReplyMdContext.Provider>
      {streamingCursor && (
        <span className="ml-0.5 inline-block h-[14px] w-[2px] animate-pulse rounded-[1px] bg-accent align-middle" />
      )}
    </div>
  );
});
