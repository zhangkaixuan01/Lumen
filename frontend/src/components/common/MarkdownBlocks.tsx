import {
  Children,
  type ReactNode,
  isValidElement,
  useCallback,
  useEffect,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import { downloadTextFile, isSrtDocument } from '@/lib/textDownload';
import { Check, Copy, Download, Maximize2, Table2, X } from 'lucide-react';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';

export function copyPlainText(text: string): Promise<boolean> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    return navigator.clipboard
      .writeText(text)
      .then(() => true)
      .catch(() => fallbackCopyText(text));
  }
  return Promise.resolve(fallbackCopyText(text));
}

function fallbackCopyText(text: string): boolean {
  if (typeof document === 'undefined') return false;
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    ta.style.top = '-9999px';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export function sanitizeSafeHref(href?: string): string | null {
  if (!href) return null;
  const trimmed = href.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith('#')) return trimmed;
  try {
    const parsed = new URL(trimmed, 'https://lumen.local');
    const proto = parsed.protocol.toLowerCase();
    if (proto === 'http:' || proto === 'https:' || proto === 'mailto:') {
      return trimmed;
    }
    return null;
  } catch {
    return null;
  }
}

/**
 * Light streaming-aware preprocessor so partially streamed fenced code blocks
 * and partially streamed GFM table delimiter rows do not flicker as raw syntax.
 */
export function preprocessStreamingMarkdown(raw: string, streaming: boolean): string {
  const normalized = (raw || '').replace(/\r\n/g, '\n');
  if (!streaming || !normalized) return normalized;

  let out = normalized;
  const lines = out.split('\n');

  // 1. Auto-close an unclosed fenced code block while streaming
  let inFence = false;
  for (const ln of lines) {
    if (/^\s*```/.test(ln)) {
      inFence = !inFence;
    }
  }
  if (inFence) {
    return `${out}\n\`\`\``;
  }

  // 2. If the last non-empty line is a partially streamed GFM table separator
  // right after a pipe header row (e.g. `| A | B | C |\n|---`), pad the
  // remaining delimiter cells so remark-gfm renders a stable table immediately.
  let lastIdx = lines.length - 1;
  while (lastIdx >= 0 && !lines[lastIdx].trim()) {
    lastIdx -= 1;
  }
  if (lastIdx >= 1 && (lastIdx < 2 || !lines[lastIdx - 2].includes('|'))) {
    const sepCandidate = lines[lastIdx].trim();
    const headerCandidate = lines[lastIdx - 1].trim();
    const headerCols = headerCandidate
      .replace(/^\|/, '')
      .replace(/\|$/, '')
      .split('|');
    const looksLikeHeader = headerCandidate.includes('|') && headerCols.length >= 2;
    const looksLikePartialSep =
      sepCandidate.includes('|') &&
      /^\|?[\s:|-]+$/.test(sepCandidate) &&
      (sepCandidate.includes('-') || sepCandidate.includes(':'));
    if (looksLikeHeader && looksLikePartialSep) {
      const colCount = headerCols.length;
      const sepCells = sepCandidate
        .replace(/^\|/, '')
        .replace(/\|$/, '')
        .split('|')
        .map((s) => s.trim())
        .filter((s) => s.length > 0);
      const hasInvalidCell = sepCells.some((cell) => !/^:?-{1,}:?$/.test(cell));
      if (colCount >= 2 && (sepCells.length < colCount || hasInvalidCell)) {
        lines[lastIdx] = `| ${Array(colCount).fill('---').join(' | ')} |`;
        out = lines.join('\n');
      }
    }
  }

  return out;
}

function extractReactText(node: ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (!node || typeof node === 'boolean') return '';
  if (Array.isArray(node)) return node.map(extractReactText).join('');
  if (isValidElement<{ children?: ReactNode }>(node)) {
    return extractReactText(node.props.children);
  }
  return '';
}

function extractTableMatrix(tableEl: HTMLTableElement | null): {
  headers: string[];
  rows: string[][];
} {
  if (!tableEl) return { headers: [], rows: [] };
  const cleanCell = (el: Element): string =>
    ((el as HTMLElement).innerText || el.textContent || '')
      .replace(/\r?\n+/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();

  const headers: string[] = [];
  const headRows = tableEl.querySelectorAll('thead tr');
  if (headRows.length > 0) {
    for (const cell of Array.from(headRows[0].querySelectorAll('th, td'))) {
      headers.push(cleanCell(cell));
    }
  }

  const rows: string[][] = [];
  const bodyRows = tableEl.querySelectorAll('tbody tr');
  for (const tr of Array.from(bodyRows)) {
    const cells = Array.from(tr.querySelectorAll('td, th')).map(cleanCell);
    if (cells.length > 0) rows.push(cells);
  }
  return { headers, rows };
}

function tableToTsv(tableEl: HTMLTableElement | null): string {
  const { headers, rows } = extractTableMatrix(tableEl);
  const allRows = headers.length > 0 ? [headers, ...rows] : rows;
  return allRows.map((r) => r.map((c) => c.replace(/\t/g, ' ')).join('\t')).join('\n');
}

function tableToMarkdown(tableEl: HTMLTableElement | null): string {
  const { headers, rows } = extractTableMatrix(tableEl);
  const esc = (c: string) => c.replace(/\|/g, '\\|');
  if (headers.length === 0 && rows.length === 0) return '';
  const colCount = Math.max(headers.length, ...rows.map((r) => r.length), 1);
  const padRow = (r: string[]) => {
    const copy = r.slice(0, colCount);
    while (copy.length < colCount) copy.push('');
    return `| ${copy.map(esc).join(' | ')} |`;
  };
  const headerRow = headers.length > 0 ? headers : Array(colCount).fill('');
  const sepRow = `| ${Array(colCount).fill('---').join(' | ')} |`;
  return [padRow(headerRow), sepRow, ...rows.map(padRow)].join('\n');
}

export function SafeMarkdownLink({
  href,
  children,
  inCanvasNode = false,
}: {
  href?: string;
  children?: ReactNode;
  inCanvasNode?: boolean;
}) {
  const safe = sanitizeSafeHref(href);
  if (!safe) {
    return <span className="text-fg-muted">{children}</span>;
  }
  const isAnchor = safe.startsWith('#');
  return (
    <a
      href={safe}
      target={isAnchor ? undefined : '_blank'}
      rel={isAnchor ? undefined : 'noopener noreferrer'}
      onClick={(e) => {
        if (inCanvasNode) e.stopPropagation();
      }}
      onPointerDown={(e) => {
        if (inCanvasNode) e.stopPropagation();
      }}
      className={`${
        inCanvasNode ? 'nodrag ' : ''
      }font-medium text-accent underline decoration-accent/40 underline-offset-2 transition-colors hover:text-accent-hover hover:decoration-accent`}
    >
      {children}
    </a>
  );
}

export function SafeMarkdownImage({
  src,
  alt,
  inCanvasNode = false,
}: {
  src?: string;
  alt?: string;
  inCanvasNode?: boolean;
}) {
  const safeSrc = sanitizeSafeHref(src);
  const label = (alt || '').trim() || '图片链接';
  if (safeSrc && !safeSrc.startsWith('#') && !/^mailto:/i.test(safeSrc)) {
    return (
      <a
        href={safeSrc}
        target="_blank"
        rel="noopener noreferrer"
        title={safeSrc}
        onClick={(e) => {
          if (inCanvasNode) e.stopPropagation();
        }}
        onPointerDown={(e) => {
          if (inCanvasNode) e.stopPropagation();
        }}
        className={`${
          inCanvasNode ? 'nodrag ' : ''
        }mx-0.5 inline-flex max-w-full items-center gap-1 rounded-[5px] border border-line bg-control px-1.5 py-0.5 align-middle text-[11.5px] font-medium text-accent transition-colors hover:border-line-strong hover:bg-hover`}
      >
        <span className="truncate">[图片: {label}]</span>
      </a>
    );
  }
  return (
    <span className="mx-0.5 inline-flex max-w-full items-center rounded-[5px] border border-line bg-control px-1.5 py-0.5 align-middle text-[11.5px] text-fg-muted">
      <span className="truncate">[图片: {label}]</span>
    </span>
  );
}

export function MarkdownCodeBlock({
  children,
  streaming = false,
  compact = false,
  inCanvasNode = false,
}: {
  children?: ReactNode;
  compact?: boolean;
  inCanvasNode?: boolean;
  streaming?: boolean;
}) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
  }, []);

  let lang = '';
  let rawCode = '';
  const firstChild = Children.toArray(children)[0];
  if (isValidElement<{ className?: string; children?: ReactNode }>(firstChild)) {
    const cls = firstChild.props.className || '';
    const langMatch = /language-([A-Za-z0-9_+#.-]+)/.exec(cls);
    if (langMatch) lang = langMatch[1];
    rawCode = extractReactText(firstChild.props.children).replace(/\n$/, '');
  } else {
    rawCode = extractReactText(children).replace(/\n$/, '');
  }

  const handleCopy = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation();
      void copyPlainText(rawCode).then((ok) => {
        if (!ok) return;
        setCopied(true);
        if (timerRef.current !== null) window.clearTimeout(timerRef.current);
        timerRef.current = window.setTimeout(() => setCopied(false), 1600);
      });
    },
    [rawCode],
  );

  return (
    <div
      onPointerDown={inCanvasNode ? (e) => e.stopPropagation() : undefined}
      onWheel={inCanvasNode ? (e) => e.stopPropagation() : undefined}
      className={`${
        inCanvasNode ? 'nodrag nowheel ' : ''
      }group/code my-2 overflow-hidden rounded-[9px] border border-line bg-control/85`}
    >
      <div className="flex h-7 items-center justify-between border-b border-line/80 bg-control px-2.5 text-[11px] text-fg-faint select-none">
        <span className="font-mono font-medium lowercase tracking-tight text-fg-muted">
          {lang || 'code'}
        </span>
        {!streaming && lang.toLowerCase() === 'srt' && isSrtDocument(rawCode) && (
          <button
            type="button"
            onClick={() => downloadTextFile('字幕.srt', rawCode + '\n')}
            className="ml-auto inline-flex h-5 items-center gap-1 rounded-[5px] px-1.5 font-medium text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
          >
            <Download className="h-3 w-3" strokeWidth={1.75} />
            下载 SRT
          </button>
        )}
        <button
          type="button"
          onClick={handleCopy}
          title="复制代码"
          className="inline-flex h-5 items-center gap-1 rounded-[5px] px-1.5 text-[11px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
        >
          {copied ? (
            <>
              <Check className="h-3 w-3 text-ok" strokeWidth={2} />
              <span className="text-ok">已复制</span>
            </>
          ) : (
            <>
              <Copy className="h-3 w-3" strokeWidth={1.75} />
              <span>复制</span>
            </>
          )}
        </button>
      </div>
      <pre
        className={`overflow-x-auto font-mono leading-[1.6] text-fg ${
          compact ? 'p-2.5 text-[11.5px]' : 'p-3 text-[12px]'
        }`}
      >
        <code className="bg-transparent p-0 font-mono text-inherit">{rawCode}</code>
      </pre>
    </div>
  );
}

export function MarkdownTableBlock({
  children,
  compact = false,
  inCanvasNode = false,
}: {
  children?: ReactNode;
  compact?: boolean;
  inCanvasNode?: boolean;
}) {
  const tableRef = useRef<HTMLTableElement | null>(null);
  const [copiedMode, setCopiedMode] = useState<'tsv' | 'md' | null>(null);
  const [expanded, setExpanded] = useState(false);
  const timerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
  }, []);

  const closeExpanded = useCallback(() => {
    setExpanded(false);
  }, []);

  useEscapeLayer(expanded, closeExpanded, LAYERS.MODAL);

  const handleCopy = useCallback((mode: 'tsv' | 'md', e: React.MouseEvent) => {
    e.stopPropagation();
    const content =
      mode === 'tsv' ? tableToTsv(tableRef.current) : tableToMarkdown(tableRef.current);
    if (!content) return;
    void copyPlainText(content).then((ok) => {
      if (!ok) return;
      setCopiedMode(mode);
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
      timerRef.current = window.setTimeout(() => setCopiedMode(null), 1600);
    });
  }, []);

  const tableClassName = compact
    ? 'w-full border-collapse text-left text-[12px] leading-[1.52] [&_thead]:bg-control/65 [&_th]:border-b [&_th]:border-line [&_th]:px-2.5 [&_th]:py-1.5 [&_th]:font-semibold [&_th]:whitespace-nowrap [&_th]:text-fg [&_td]:min-w-[68px] [&_td]:border-b [&_td]:border-line/65 [&_td]:px-2.5 [&_td]:py-1.5 [&_td]:align-top [&_td]:text-fg-muted [&_tbody_tr:last-child_td]:border-b-0 [&_tbody_tr:nth-child(even)]:bg-control/25 [&_tbody_tr:hover]:bg-hover/65'
    : 'w-full border-collapse text-left text-[12.5px] leading-[1.56] [&_thead]:bg-control/65 [&_th]:border-b [&_th]:border-line [&_th]:px-3 [&_th]:py-2 [&_th]:text-[12px] [&_th]:font-semibold [&_th]:whitespace-nowrap [&_th]:text-fg [&_td]:min-w-[74px] [&_td]:border-b [&_td]:border-line/65 [&_td]:px-3 [&_td]:py-2 [&_td]:align-top [&_td]:text-fg-muted [&_tbody_tr:last-child_td]:border-b-0 [&_tbody_tr:nth-child(even)]:bg-control/25 [&_tbody_tr:hover]:bg-hover/65';

  const expandedTableClassName =
    'w-full border-collapse text-left text-[13px] leading-[1.62] [&_thead]:sticky [&_thead]:top-0 [&_thead]:z-10 [&_thead]:bg-control [&_th]:border-b [&_th]:border-line-strong [&_th]:px-4 [&_th]:py-2.5 [&_th]:font-semibold [&_th]:whitespace-nowrap [&_th]:text-fg [&_td]:min-w-[96px] [&_td]:border-b [&_td]:border-line/70 [&_td]:px-4 [&_td]:py-2.5 [&_td]:align-top [&_td]:text-fg-muted [&_tbody_tr:last-child_td]:border-b-0 [&_tbody_tr:nth-child(even)]:bg-control/25 [&_tbody_tr:hover]:bg-hover/65';

  return (
    <>
      <div
        onPointerDown={inCanvasNode ? (e) => e.stopPropagation() : undefined}
        onWheel={inCanvasNode ? (e) => e.stopPropagation() : undefined}
        className={`${
          inCanvasNode ? 'nodrag nowheel ' : ''
        }group/tbl my-2 overflow-hidden rounded-[10px] border border-line bg-panel shadow-lm-sm`}
      >
        <div className="flex h-7 items-center justify-between gap-2 border-b border-line bg-control/55 px-2.5 text-[11px] text-fg-faint select-none">
          <span className="inline-flex items-center gap-1.5 font-medium text-fg-muted">
            <Table2 className="h-3 w-3 text-accent/80" strokeWidth={1.75} />
            <span>表格</span>
          </span>
          <div className="flex items-center gap-0.5">
            <button
              type="button"
              onClick={(e) => handleCopy('tsv', e)}
              title="复制表格（可直接粘贴到飞书文档 / Excel）"
              className="inline-flex h-5 items-center gap-1 rounded-[5px] px-1.5 text-[11px] font-medium text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
            >
              {copiedMode === 'tsv' ? (
                <>
                  <Check className="h-3 w-3 text-ok" strokeWidth={2} />
                  <span className="text-ok">已复制</span>
                </>
              ) : (
                <>
                  <Copy className="h-3 w-3" strokeWidth={1.75} />
                  <span>复制表格</span>
                </>
              )}
            </button>
            {!compact && (
              <button
                type="button"
                onClick={(e) => handleCopy('md', e)}
                title="复制 Markdown 源码"
                className="inline-flex h-5 items-center gap-1 rounded-[5px] px-1.5 text-[11px] font-medium text-fg-faint transition-colors hover:bg-hover hover:text-fg cursor-pointer"
              >
                {copiedMode === 'md' ? (
                  <span className="text-ok">已复制 MD</span>
                ) : (
                  <span>MD</span>
                )}
              </button>
            )}
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                setExpanded(true);
              }}
              title="宽屏放大查看"
              className="inline-flex h-5 w-5 items-center justify-center rounded-[5px] text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
            >
              <Maximize2 className="h-3 w-3" strokeWidth={1.75} />
            </button>
          </div>
        </div>
        <div className="max-w-full overflow-x-auto">
          <table ref={tableRef} className={tableClassName}>
            {children}
          </table>
        </div>
      </div>

      {expanded &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            role="dialog"
            aria-modal="true"
            aria-label="表格详情"
            style={{ zIndex: LAYERS.MODAL }}
            onClick={(e) => {
              e.stopPropagation();
              setExpanded(false);
            }}
            onDoubleClick={(e) => e.stopPropagation()}
            onPointerDown={(e) => e.stopPropagation()}
            onWheel={(e) => e.stopPropagation()}
            className="fixed inset-0 flex items-center justify-center bg-scrim p-4 backdrop-blur-[3px] sm:p-8"
          >
            <div
              onClick={(e) => e.stopPropagation()}
              className="flex max-h-[84vh] w-full max-w-[1040px] flex-col overflow-hidden rounded-[14px] border border-line-strong bg-panel shadow-lm-lg"
            >
              <div className="flex h-11 shrink-0 items-center justify-between border-b border-line bg-control/60 px-4">
                <div className="flex items-center gap-2 text-[13px] font-semibold text-fg">
                  <Table2 className="h-4 w-4 text-accent" strokeWidth={1.75} />
                  <span>表格详情</span>
                </div>
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={(e) => handleCopy('tsv', e)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-[7px] border border-line bg-panel px-2.5 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
                  >
                    {copiedMode === 'tsv' ? (
                      <>
                        <Check className="h-3.5 w-3.5 text-ok" strokeWidth={2} />
                        <span className="text-ok">已复制表格</span>
                      </>
                    ) : (
                      <>
                        <Copy className="h-3.5 w-3.5" strokeWidth={1.75} />
                        <span>复制表格</span>
                      </>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={(e) => handleCopy('md', e)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-[7px] border border-line bg-panel px-2.5 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
                  >
                    {copiedMode === 'md' ? (
                      <span className="text-ok">已复制 Markdown</span>
                    ) : (
                      <span>复制 Markdown</span>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      setExpanded(false);
                    }}
                    title="关闭 (Esc)"
                    className="inline-flex h-7 w-7 items-center justify-center rounded-[7px] text-fg-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    <X className="h-4 w-4" strokeWidth={1.75} />
                  </button>
                </div>
              </div>
              <div className="min-h-0 flex-1 overflow-auto p-4">
                <div className="overflow-x-auto rounded-[10px] border border-line bg-panel">
                  <table className={expandedTableClassName}>{children}</table>
                </div>
              </div>
            </div>
          </div>,
          document.body,
        )}
    </>
  );
}
