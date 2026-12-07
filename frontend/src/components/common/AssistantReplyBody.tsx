import { Fragment, type ReactNode, useMemo } from 'react';
import { Layers } from 'lucide-react';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { EntityLinkItem, LumenNode, NodeModality } from '@/types/canvas';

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

function parseMarkdownInline(text: string, keyPrefix: string): ReactNode[] {
  const tokenRe =
    /(\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|(?<![A-Za-z0-9])__[^_\n]+__(?![A-Za-z0-9]|\.[A-Za-z0-9])|\*[^*\n]+\*|`[^`\n]+`)/g;
  const out: ReactNode[] = [];
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let k = 0;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      out.push(text.slice(lastIdx, match.index));
    }
    const token = match[0];
    k += 1;
    const key = `${keyPrefix}_md_${k}`;
    if (token.startsWith('***') && token.endsWith('***')) {
      out.push(
        <strong key={key} className="font-semibold text-fg">
          <em className="italic">{token.slice(3, -3)}</em>
        </strong>,
      );
    } else if (
      (token.startsWith('**') && token.endsWith('**')) ||
      (token.startsWith('__') && token.endsWith('__'))
    ) {
      out.push(
        <strong key={key} className="font-semibold text-fg">
          {token.slice(2, -2)}
        </strong>,
      );
    } else if (token.startsWith('*') && token.endsWith('*')) {
      out.push(
        <em key={key} className="italic">
          {token.slice(1, -1)}
        </em>,
      );
    } else if (token.startsWith('`') && token.endsWith('`')) {
      out.push(
        <code
          key={key}
          className="rounded-[5px] border border-line bg-control px-1.5 py-0.5 font-mono text-[12px] text-fg"
        >
          {token.slice(1, -1)}
        </code>,
      );
    }
    lastIdx = match.index + token.length;
  }

  if (lastIdx < text.length) {
    out.push(text.slice(lastIdx));
  }
  return out;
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

/**
 * Rich Markdown + Clickable `@NodeTitle` / `[NodeTitle]` pill renderer shared by
 * Right Agent Panel (`MainChatDrawer`) and `BottomTaskComposer` Floating Agent Reply Card.
 */
export function AssistantReplyBody({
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

  const nodePattern = useMemo(() => {
    const titleSet = new Set<string>();
    for (const k of nodesByTitle.keys()) {
      if (k) titleSet.add(k);
    }
    for (const k of linksByTitle.keys()) {
      if (k) titleSet.add(k);
    }
    if (titleSet.size === 0) return null;
    const titles = Array.from(titleSet)
      .filter(Boolean)
      .sort((a, b) => b.length - a.length);
    if (titles.length === 0) return null;
    const escaped = titles.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    return new RegExp(`(?:@(${escaped.join('|')})|\\[(${escaped.join('|')})\\](?!\\())`, 'g');
  }, [linksByTitle, nodesByTitle]);

  const renderedBlocks = useMemo(() => {
    const occurrenceCountByTitle = new Map<string, number>();

    const renderInlineWithPills = (line: string, keyPrefix: string): ReactNode[] => {
      if (!nodePattern) {
        return parseMarkdownInline(line, keyPrefix);
      }
      nodePattern.lastIndex = 0;
      const nodes: ReactNode[] = [];
      let lastIndex = 0;
      let m: RegExpExecArray | null;
      let segIdx = 0;

      while ((m = nodePattern.exec(line)) !== null) {
        if (m.index > lastIndex) {
          segIdx += 1;
          nodes.push(
            <Fragment key={`${keyPrefix}_t_${segIdx}`}>
              {parseMarkdownInline(line.slice(lastIndex, m.index), `${keyPrefix}_s_${segIdx}`)}
            </Fragment>,
          );
        }
        const isBracketMatch = Boolean(m[2]);
        const matchedTitle = m[2] || m[1] || '';
        const linksForTitle = linksByTitle.get(matchedTitle);
        let resolvedNode: LumenNode | undefined;
        let handledByEntityLink = false;

        if (isBracketMatch) {
          const occIdx = occurrenceCountByTitle.get(matchedTitle) ?? 0;
          occurrenceCountByTitle.set(matchedTitle, occIdx + 1);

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
          nodes.push(
            renderNodePill(resolvedNode, `${keyPrefix}_nd_${resolvedNode.id}_${segIdx}`, onFocusNode),
          );
        } else {
          nodes.push(
            <Fragment key={`${keyPrefix}_raw_${segIdx}`}>
              {parseMarkdownInline(m[0], `${keyPrefix}_r_${segIdx}`)}
            </Fragment>,
          );
        }
        lastIndex = nodePattern.lastIndex;
      }

      if (lastIndex < line.length) {
        segIdx += 1;
        nodes.push(
          <Fragment key={`${keyPrefix}_tail_${segIdx}`}>
            {parseMarkdownInline(line.slice(lastIndex), `${keyPrefix}_tl_${segIdx}`)}
          </Fragment>,
        );
      }
      return nodes;
    };

    const sanitized = cleanLeakedAliases(text || '').replace(/\r\n/g, '\n');
    const lines = sanitized.split('\n');
    const blocks: ReactNode[] = [];
    let i = 0;
    let bKey = 0;

    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();

      if (!trimmed) {
        i += 1;
        continue;
      }

      bKey += 1;

      // Fenced code block ```
      if (trimmed.startsWith('```')) {
        const codeLines: string[] = [];
        i += 1;
        while (i < lines.length && !lines[i].trim().startsWith('```')) {
          codeLines.push(lines[i]);
          i += 1;
        }
        if (i < lines.length) i += 1;
        blocks.push(
          <pre
            key={`blk_${bKey}`}
            className="overflow-x-auto rounded-[8px] border border-line bg-control p-2.5 font-mono text-[12px] leading-relaxed text-fg"
          >
            <code>{codeLines.join('\n')}</code>
          </pre>,
        );
        continue;
      }

      // Horizontal rule
      if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
        blocks.push(<hr key={`blk_${bKey}`} className="my-2 border-line" />);
        i += 1;
        continue;
      }

      // Headings
      const hMatch = /^(#{1,3})\s+(.*)$/.exec(trimmed);
      if (hMatch) {
        const level = hMatch[1].length;
        const inner = renderInlineWithPills(hMatch[2], `h_${bKey}`);
        const cls =
          level === 1
            ? compact
              ? 'text-[14px] font-semibold text-fg'
              : 'text-[16px] font-semibold text-fg'
            : level === 2
              ? compact
                ? 'text-[13px] font-semibold text-fg'
                : 'text-[14px] font-semibold text-fg'
              : 'text-[13px] font-semibold text-fg';
        blocks.push(
          <div key={`blk_${bKey}`} className={`${cls} leading-snug`}>
            {inner}
          </div>,
        );
        i += 1;
        continue;
      }

      // Unordered list
      if (/^[-*+]\s+/.test(trimmed)) {
        const items: string[] = [];
        while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
          items.push(lines[i].trim().replace(/^[-*+]\s+/, ''));
          i += 1;
        }
        blocks.push(
          <ul key={`blk_${bKey}`} className="list-disc space-y-1 pl-4">
            {items.map((it, idx) => (
              <li key={idx} className="leading-relaxed">
                {renderInlineWithPills(it, `ul_${bKey}_${idx}`)}
              </li>
            ))}
          </ul>,
        );
        continue;
      }

      // Ordered list
      if (/^\d+\.\s+/.test(trimmed)) {
        const items: string[] = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          items.push(lines[i].trim().replace(/^\d+\.\s+/, ''));
          i += 1;
        }
        blocks.push(
          <ol key={`blk_${bKey}`} className="list-decimal space-y-1 pl-4">
            {items.map((it, idx) => (
              <li key={idx} className="leading-relaxed">
                {renderInlineWithPills(it, `ol_${bKey}_${idx}`)}
              </li>
            ))}
          </ol>,
        );
        continue;
      }

      // Blockquote
      if (/^>\s?/.test(trimmed)) {
        const quoteLines: string[] = [];
        while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
          quoteLines.push(lines[i].trim().replace(/^>\s?/, ''));
          i += 1;
        }
        blocks.push(
          <blockquote
            key={`blk_${bKey}`}
            className="border-l-2 border-line-strong pl-3 text-fg-muted"
          >
            {quoteLines.map((ql, qIdx) => (
              <p key={qIdx} className="leading-relaxed">
                {renderInlineWithPills(ql, `qt_${bKey}_${qIdx}`)}
              </p>
            ))}
          </blockquote>,
        );
        continue;
      }

      // Normal paragraph (preserve soft line breaks inside contiguous paragraph lines)
      const paraLines: string[] = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !lines[i].trim().startsWith('```') &&
        !/^(-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim()) &&
        !/^(#{1,3})\s+/.test(lines[i].trim()) &&
        !/^[-*+]\s+/.test(lines[i].trim()) &&
        !/^\d+\.\s+/.test(lines[i].trim()) &&
        !/^>\s?/.test(lines[i].trim())
      ) {
        paraLines.push(lines[i]);
        i += 1;
      }
      blocks.push(
        <p key={`blk_${bKey}`} className="whitespace-pre-wrap break-words">
          {paraLines.map((pl, pIdx) => (
            <Fragment key={pIdx}>
              {pIdx > 0 && '\n'}
              {renderInlineWithPills(pl, `p_${bKey}_${pIdx}`)}
            </Fragment>
          ))}
        </p>,
      );
    }

    return blocks;
  }, [
    compact,
    linksByTitle,
    liveNodesById,
    nodePattern,
    nodesByTitle,
    onFocusNode,
    text,
  ]);

  return (
    <div
      className={`space-y-2 break-words text-fg ${
        compact ? 'text-[13px] leading-[1.64]' : 'text-[13px] leading-[1.68]'
      }`}
    >
      {renderedBlocks}
      {streamingCursor && (
        <span className="ml-0.5 inline-block h-[14px] w-[2px] animate-pulse rounded-[1px] bg-accent align-middle" />
      )}
    </div>
  );
}
