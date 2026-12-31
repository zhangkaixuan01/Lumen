import { useDialogFocus } from '@/hooks/useDialogFocus';
import { shortcut } from '@/lib/canvasShortcuts';
import type { TextBaseline } from '../studios/saveFullscreenText';
import {
  type ReactNode,
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  ArrowLeft,
  Bold,
  Check,
  Copy,
  FileText,
  Italic,
  List,
  ListOrdered,
  Minus,
  Pilcrow,
} from 'lucide-react';
import {
  MarkdownCodeBlock,
  MarkdownTableBlock,
  SafeMarkdownImage,
  SafeMarkdownLink,
} from '@/components/common/MarkdownBlocks';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

const REMARK_PLUGINS = [remarkGfm];

// ============================================================================
// 1. Markdown <-> Safe HTML & React Renderer (H1/H2/H3, Bold, Italic, Lists, HR)
// ============================================================================

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function renderInlineHtml(escaped: string): string {
  // Bold + italic ***text***
  let out = escaped.replace(/\*\*\*([^*]+)\*\*\*/g, '<strong><em>$1</em></strong>');
  // Bold **text** or __text__
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/__([^_]+)__/g, '<strong>$1</strong>');
  // Strikethrough ~~text~~
  out = out.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  // Italic *text* or _text_
  out = out.replace(/\*([^*\n]+)\*/g, '<em>$1</em>');
  out = out.replace(/(^|[^a-zA-Z0-9])_([^_\n]+)_(?=[^a-zA-Z0-9]|$)/g, '$1<em>$2</em>');
  // Inline code `code`
  out = out.replace(/`([^`\n]+)`/g, '<code>$1</code>');
  return out;
}

function splitMarkdownTableRow(row: string): string[] {
  let trimmed = row.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|') && !trimmed.endsWith('\\|')) trimmed = trimmed.slice(0, -1);
  const cells: string[] = [];
  let cur = '';
  for (let idx = 0; idx < trimmed.length; idx++) {
    const ch = trimmed[idx];
    if (ch === '\\' && idx + 1 < trimmed.length && trimmed[idx + 1] === '|') {
      cur += '|';
      idx++;
    } else if (ch === '|') {
      cells.push(cur.trim());
      cur = '';
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

function isMarkdownTableDelimiter(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.includes('-')) return false;
  const cells = splitMarkdownTableRow(trimmed);
  return cells.length >= 1 && cells.every((c) => /^:?-{1,}:?$/.test(c));
}

function markdownToEditorHtml(md: string): string {
  const normalized = (md || '').replace(/\r\n/g, '\n');
  if (!normalized.trim()) {
    return '<p><br></p>';
  }

  const lines = normalized.split('\n');
  const htmlParts: string[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i++;
      continue;
    }

    // Fenced code block ```
    const fenceMatch = /^```([A-Za-z0-9_+#.-]*)\s*$/.exec(trimmed);
    if (fenceMatch) {
      const lang = fenceMatch[1] || '';
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !/^```\s*$/.test(lines[i].trim())) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      const langAttr = lang ? ` data-lang="${escapeHtml(lang)}"` : '';
      htmlParts.push(`<pre${langAttr}><code>${escapeHtml(codeLines.join('\n'))}</code></pre>`);
      continue;
    }

    // GFM Table (header row + delimiter row + optional body rows)
    if (
      trimmed.includes('|') &&
      i + 1 < lines.length &&
      isMarkdownTableDelimiter(lines[i + 1])
    ) {
      const headerCells = splitMarkdownTableRow(trimmed);
      const delimCells = splitMarkdownTableRow(lines[i + 1]);
      if (
        delimCells.length === headerCells.length &&
        (headerCells.length >= 2 || lines[i + 1].includes('|'))
      ) {
        const colCount = Math.max(headerCells.length, 1);
        i += 2;
        const bodyRows: string[][] = [];
        while (i < lines.length) {
          const bTrim = lines[i].trim();
          if (!bTrim || !bTrim.includes('|')) break;
          if (/^(#{1,6}\s+|```|(-{3,}|\*{3,}|_{3,})$)/.test(bTrim)) break;
          bodyRows.push(splitMarkdownTableRow(bTrim));
          i++;
        }
        const pad = (cells: string[]) => {
          const res = cells.slice(0, colCount);
          while (res.length < colCount) res.push('');
          return res;
        };
        const thead = `<thead><tr>${pad(headerCells)
          .map((c) => `<th>${renderInlineHtml(escapeHtml(c))}</th>`)
          .join('')}</tr></thead>`;
        const tbody =
          bodyRows.length > 0
            ? `<tbody>${bodyRows
                .map(
                  (r) =>
                    `<tr>${pad(r)
                      .map((c) => `<td>${renderInlineHtml(escapeHtml(c))}</td>`)
                      .join('')}</tr>`,
                )
                .join('')}</tbody>`
            : '';
        htmlParts.push(`<table>${thead}${tbody}</table>`);
        continue;
      }
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      htmlParts.push('<hr>');
      i++;
      continue;
    }

    // Headings
    const hMatch = /^(#{1,6})\s+(.*)$/.exec(trimmed);
    if (hMatch) {
      const lvl = hMatch[1].length;
      htmlParts.push(`<h${lvl}>${renderInlineHtml(escapeHtml(hMatch[2]))}</h${lvl}>`);
      i++;
      continue;
    }

    // Blockquote
    if (/^>\s?/.test(trimmed)) {
      const qLines: string[] = [];
      while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i++;
      }
      htmlParts.push(
        `<blockquote>${qLines
          .map((ql) => `<p>${renderInlineHtml(escapeHtml(ql))}</p>`)
          .join('')}</blockquote>`,
      );
      continue;
    }

    // Unordered list
    if (/^[-*+]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
        const body = lines[i].trim().replace(/^[-*+]\s+/, '');
        items.push(`<li>${renderInlineHtml(escapeHtml(body))}</li>`);
        i++;
      }
      htmlParts.push(`<ul>${items.join('')}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        const body = lines[i].trim().replace(/^\d+\.\s+/, '');
        items.push(`<li>${renderInlineHtml(escapeHtml(body))}</li>`);
        i++;
      }
      htmlParts.push(`<ol>${items.join('')}</ol>`);
      continue;
    }

    // Normal paragraph line
    htmlParts.push(`<p>${renderInlineHtml(escapeHtml(line))}</p>`);
    i++;
  }

  return htmlParts.length > 0 ? htmlParts.join('') : '<p><br></p>';
}

function serializeInlineNodes(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) {
    return (node.textContent || '').replace(/\u00a0/g, ' ');
  }
  if (node.nodeType !== Node.ELEMENT_NODE) return '';

  const el = node as HTMLElement;
  const tag = el.tagName.toLowerCase();
  if (tag === 'br') return '\n';

  let inner = '';
  for (const child of Array.from(el.childNodes)) {
    inner += serializeInlineNodes(child);
  }

  const fontWeight = el.style?.fontWeight;
  const fontStyle = el.style?.fontStyle;
  const isBold =
    tag === 'strong' ||
    tag === 'b' ||
    fontWeight === 'bold' ||
    fontWeight === '700' ||
    fontWeight === '600';
  const isItalic = tag === 'em' || tag === 'i' || fontStyle === 'italic';

  if (tag === 'code') {
    return inner.trim() ? `\`${inner}\`` : '';
  }

  if ((tag === 'del' || tag === 's') && inner.trim()) {
    const lead = inner.match(/^\s*/)?.[0] ?? '';
    const trail = inner.match(/\s*$/)?.[0] ?? '';
    return `${lead}~~${inner.trim()}~~${trail}`;
  }

  let wrapped = inner;
  if (isBold && isItalic && wrapped.trim()) {
    const lead = wrapped.match(/^\s*/)?.[0] ?? '';
    const trail = wrapped.match(/\s*$/)?.[0] ?? '';
    wrapped = `${lead}***${wrapped.trim()}***${trail}`;
  } else if (isBold && wrapped.trim()) {
    const lead = wrapped.match(/^\s*/)?.[0] ?? '';
    const trail = wrapped.match(/\s*$/)?.[0] ?? '';
    wrapped = `${lead}**${wrapped.trim()}**${trail}`;
  } else if (isItalic && wrapped.trim()) {
    const lead = wrapped.match(/^\s*/)?.[0] ?? '';
    const trail = wrapped.match(/\s*$/)?.[0] ?? '';
    wrapped = `${lead}*${wrapped.trim()}*${trail}`;
  }
  return wrapped;
}

function extractPreCodeText(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) {
    return (node.textContent || '').replace(/\u00a0/g, ' ');
  }
  if (node.nodeType !== Node.ELEMENT_NODE) return '';
  const el = node as HTMLElement;
  const tag = el.tagName.toLowerCase();
  if (tag === 'br') return '\n';
  const isBlock = tag === 'div' || tag === 'p' || tag === 'li';
  const childNodes = Array.from(el.childNodes);
  if (
    isBlock &&
    childNodes.length === 1 &&
    childNodes[0].nodeType === Node.ELEMENT_NODE &&
    (childNodes[0] as HTMLElement).tagName.toLowerCase() === 'br'
  ) {
    return '';
  }
  let out = '';
  for (let idx = 0; idx < childNodes.length; idx += 1) {
    const child = childNodes[idx];
    const isChildBlock =
      child.nodeType === Node.ELEMENT_NODE &&
      ['div', 'p', 'li'].includes((child as HTMLElement).tagName.toLowerCase());
    const chunk = extractPreCodeText(child);
    if (isChildBlock) {
      if (out && !out.endsWith('\n')) out += '\n';
      out += chunk;
      if (idx < childNodes.length - 1 && (chunk === '' || !out.endsWith('\n'))) {
        out += '\n';
      }
    } else {
      out += chunk;
    }
  }
  return out;
}

export function editorDomToMarkdown(root: HTMLElement): string {
  const blocks: string[] = [];

  const pushBlock = (el: Node) => {
    if (el.nodeType === Node.TEXT_NODE) {
      const txt = (el.textContent || '').replace(/\u00a0/g, ' ').trim();
      if (txt) blocks.push(txt);
      return;
    }
    if (el.nodeType !== Node.ELEMENT_NODE) return;

    const h = el as HTMLElement;
    const tag = h.tagName.toLowerCase();

    if (tag === 'hr') {
      blocks.push('---');
      return;
    }

    const hTagMatch = /^h([1-6])$/.exec(tag);
    if (hTagMatch) {
      const prefix = `${'#'.repeat(Number(hTagMatch[1]))} `;
      const content = Array.from(h.childNodes).map(serializeInlineNodes).join('').trim();
      if (content) blocks.push(`${prefix}${content}`);
      return;
    }

    if (tag === 'ul') {
      const lines: string[] = [];
      for (const li of Array.from(h.children)) {
        if (li.tagName.toLowerCase() === 'li') {
          const content = Array.from(li.childNodes).map(serializeInlineNodes).join('').trim();
          if (content) lines.push(`- ${content}`);
        }
      }
      if (lines.length > 0) blocks.push(lines.join('\n'));
      return;
    }

    if (tag === 'ol') {
      const lines: string[] = [];
      let idx = 1;
      for (const li of Array.from(h.children)) {
        if (li.tagName.toLowerCase() === 'li') {
          const content = Array.from(li.childNodes).map(serializeInlineNodes).join('').trim();
          if (content) {
            lines.push(`${idx}. ${content}`);
            idx++;
          }
        }
      }
      if (lines.length > 0) blocks.push(lines.join('\n'));
      return;
    }

    if (tag === 'pre') {
      const lang = (h.getAttribute('data-lang') || '').trim();
      const codeText = extractPreCodeText(h).replace(/\n+$/, '');
      blocks.push(`\`\`\`${lang}\n${codeText}\n\`\`\``);
      return;
    }

    if (tag === 'table') {
      const escCell = (raw: string) =>
        raw
          .replace(/\r?\n+/g, ' ')
          .replace(/\s+/g, ' ')
          .trim()
          .replace(/\|/g, '\\|');
      const headerRowEl = h.querySelector('thead tr');
      const bodyRowEls = Array.from(h.querySelectorAll('tbody tr'));
      const allRowEls =
        headerRowEl || bodyRowEls.length > 0
          ? [...(headerRowEl ? [headerRowEl] : []), ...bodyRowEls]
          : Array.from(h.querySelectorAll('tr'));
      if (allRowEls.length === 0) return;
      const matrix = allRowEls.map((tr) =>
        Array.from(tr.children)
          .filter((c) => ['th', 'td'].includes(c.tagName.toLowerCase()))
          .map((cell) => escCell(Array.from(cell.childNodes).map(serializeInlineNodes).join(''))),
      );
      const colCount = Math.max(...matrix.map((r) => r.length), 1);
      const pad = (r: string[]) => {
        const copy = r.slice(0, colCount);
        while (copy.length < colCount) copy.push('');
        return `| ${copy.join(' | ')} |`;
      };
      const [head, ...rest] = matrix;
      const sep = `| ${Array(colCount).fill('---').join(' | ')} |`;
      blocks.push([pad(head), sep, ...rest.map(pad)].join('\n'));
      return;
    }

    if (tag === 'blockquote') {
      const qLines = Array.from(h.childNodes)
        .map((c) => {
          if (c.nodeType === Node.ELEMENT_NODE && c.nodeName.toLowerCase() === 'p') {
            return Array.from(c.childNodes).map(serializeInlineNodes).join('').trim();
          }
          return serializeInlineNodes(c).trim();
        })
        .filter(Boolean);
      if (qLines.length > 0) {
        blocks.push(qLines.map((l) => `> ${l}`).join('\n'));
      }
      return;
    }

    if (tag === 'p' || tag === 'div') {
      // Check if container wraps nested block elements
      const hasNestedBlocks = Array.from(h.children).some((c) =>
        ['p', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol', 'hr', 'table', 'pre', 'blockquote'].includes(
          c.tagName.toLowerCase(),
        ),
      );
      if (hasNestedBlocks) {
        for (const child of Array.from(h.childNodes)) {
          pushBlock(child);
        }
        return;
      }
      const content = Array.from(h.childNodes)
        .map(serializeInlineNodes)
        .join('')
        .replace(/\n+$/, '');
      if (content.trim()) {
        blocks.push(content);
      }
      return;
    }

    const fallback = serializeInlineNodes(h).trim();
    if (fallback) blocks.push(fallback);
  };

  for (const child of Array.from(root.childNodes)) {
    pushBlock(child);
  }

  return blocks.join('\n\n').trim();
}

// ============================================================================
// 2. React RichMarkdownView (Safe, GFM Renderer for Canvas Text Cards)
// ============================================================================

const CANVAS_MD_COMPONENTS: Components = {
  p: ({ children }) => <p className="whitespace-pre-wrap break-words leading-relaxed">{children}</p>,
  h1: ({ children }) => (
    <h1 className="text-[16px] font-semibold leading-snug tracking-tight text-fg">{children}</h1>
  ),
  h2: ({ children }) => (
    <h2 className="text-[14px] font-semibold leading-snug text-fg">{children}</h2>
  ),
  h3: ({ children }) => (
    <h3 className="text-[13px] font-semibold leading-snug text-fg">{children}</h3>
  ),
  h4: ({ children }) => (
    <h4 className="text-[13px] font-semibold leading-snug text-fg">{children}</h4>
  ),
  h5: ({ children }) => (
    <h5 className="text-[12px] font-semibold leading-snug text-fg">{children}</h5>
  ),
  h6: ({ children }) => (
    <h6 className="text-[12px] font-semibold leading-snug text-fg-muted">{children}</h6>
  ),
  ul: ({ children, className }) => (
    <ul
      className={`${
        className?.includes('contains-task-list') ? 'list-none pl-1' : 'list-disc pl-4.5'
      } space-y-1 [&_ul]:mt-1 [&_ol]:mt-1`}
    >
      {children}
    </ul>
  ),
  ol: ({ children }) => (
    <ol className="list-decimal space-y-1 pl-4.5 [&_ul]:mt-1 [&_ol]:mt-1">{children}</ol>
  ),
  li: ({ children, className }) => (
    <li
      className={`leading-relaxed ${
        className?.includes('task-list-item') ? 'list-none relative pl-5' : ''
      }`}
    >
      {children}
    </li>
  ),
  input: ({ type, checked }) => {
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
  },
  blockquote: ({ children }) => (
    <blockquote className="my-1.5 space-y-1 rounded-r-[6px] border-l-2 border-accent/45 bg-control/35 py-1 pr-2 pl-2.5 text-fg-muted">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="my-2.5 border-line-strong" />,
  strong: ({ children }) => <strong className="font-semibold text-fg">{children}</strong>,
  em: ({ children }) => <em className="italic">{children}</em>,
  del: ({ children }) => <del className="text-fg-faint line-through">{children}</del>,
  a: ({ href, children }) => (
    <SafeMarkdownLink href={href} inCanvasNode>
      {children}
    </SafeMarkdownLink>
  ),
  img: ({ src, alt }) => <SafeMarkdownImage src={src} alt={alt} inCanvasNode />,
  pre: ({ children }) => (
    <MarkdownCodeBlock compact inCanvasNode>
      {children}
    </MarkdownCodeBlock>
  ),
  code: ({ className, children }) => (
    <code
      className={
        className
          ? `${className} rounded-[5px] bg-black/[0.06] px-1 py-0.5 font-mono text-[12px] dark:bg-white/[0.08]`
          : 'rounded-[5px] bg-black/[0.06] px-1 py-0.5 font-mono text-[12px] dark:bg-white/[0.08]'
      }
    >
      {children}
    </code>
  ),
  table: ({ children }) => (
    <MarkdownTableBlock compact inCanvasNode>
      {children}
    </MarkdownTableBlock>
  ),
};

export const RichMarkdownView = memo(function RichMarkdownView({
  text,
  className = '',
}: {
  text: string;
  className?: string;
}) {
  const normalized = (text || '').replace(/\r\n/g, '\n');
  return (
    <div className={`space-y-1.5 text-[13px] text-fg-muted ${className}`}>
      <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={CANVAS_MD_COMPONENTS}>
        {normalized}
      </ReactMarkdown>
    </div>
  );
});

// ============================================================================
// 3. Shared WYSIWYG Helper (Inline & Fullscreen Rich Editors)
// ============================================================================

type ActiveBlockType = 'p' | 'h1' | 'h2' | 'h3';

interface FormatState {
  block: ActiveBlockType;
  bold: boolean;
  italic: boolean;
  ul: boolean;
  ol: boolean;
}

function detectFormatState(root: HTMLElement | null): FormatState {
  const fallback: FormatState = { block: 'p', bold: false, italic: false, ul: false, ol: false };
  if (!root || typeof window === 'undefined') return fallback;

  const sel = window.getSelection();
  if (!sel || sel.rangeCount === 0) return fallback;
  let cur: Node | null = sel.anchorNode;
  if (!cur || !root.contains(cur)) return fallback;

  let block: ActiveBlockType = 'p';
  let ul = false;
  let ol = false;

  while (cur && cur !== root) {
    if (cur.nodeType === Node.ELEMENT_NODE) {
      const tag = (cur as HTMLElement).tagName.toLowerCase();
      if (tag === 'h1') block = 'h1';
      else if (tag === 'h2') block = 'h2';
      else if (tag === 'h3') block = 'h3';
      else if (tag === 'ul') ul = true;
      else if (tag === 'ol') ol = true;
    }
    cur = cur.parentNode;
  }

  let bold = false;
  let italic = false;
  try {
    bold = document.queryCommandState('bold');
    italic = document.queryCommandState('italic');
  } catch {
    // ignore browser quirks
  }

  return { block, bold, italic, ul, ol };
}

function tryMarkdownShortcutOnSpace(root: HTMLElement): boolean {
  const sel = window.getSelection();
  if (!sel || !sel.isCollapsed || sel.rangeCount === 0) return false;
  const range = sel.getRangeAt(0);
  const node = range.startContainer;
  if (node.nodeType !== Node.TEXT_NODE || !root.contains(node)) return false;

  const before = (node.textContent || '').slice(0, range.startOffset);
  let blockEl: HTMLElement | null = node.parentElement;
  while (
    blockEl &&
    blockEl !== root &&
    !['p', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'].includes(blockEl.tagName.toLowerCase())
  ) {
    blockEl = blockEl.parentElement;
  }
  if (!blockEl || blockEl === root) return false;

  if (before === '#' || before === '##' || before === '###') {
    const tag = before === '#' ? 'h1' : before === '##' ? 'h2' : 'h3';
    node.textContent = (node.textContent || '').slice(range.startOffset);
    document.execCommand('formatBlock', false, `<${tag}>`);
    return true;
  }
  if (before === '-' || before === '*') {
    node.textContent = (node.textContent || '').slice(range.startOffset);
    document.execCommand('insertUnorderedList');
    return true;
  }
  if (before === '1.') {
    node.textContent = (node.textContent || '').slice(range.startOffset);
    document.execCommand('insertOrderedList');
    return true;
  }
  return false;
}

// ============================================================================
// 4. Fullscreen Script Studio Rich Text Editor
// ============================================================================

function HeaderFormatBtn({
  label,
  active = false,
  onAction,
  className = '',
  children,
}: {
  label: string;
  active?: boolean;
  onAction: () => void;
  className?: string;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      title={label}
      onMouseDown={(e) => {
        // Prevent losing caret/selection inside contentEditable
        e.preventDefault();
        onAction();
      }}
      className={`inline-flex h-7 min-w-7 items-center justify-center gap-1 rounded-[6px] px-2 text-[12px] transition-colors cursor-pointer ${
        active
          ? 'bg-accent-soft font-semibold text-accent'
          : 'text-fg-muted hover:bg-control hover:text-fg'
      } ${className}`}
    >
      {children}
    </button>
  );
}

function countVisibleChars(raw: string): number {
  return (raw || '').replace(/\s+/g, '').length;
}

export function FullscreenTextEditor({
  initialMarkdown,
  version,
  versionId,
  versionActions,
  readOnly = false,
  title,
  onSave,
  onClose,
}: {
  initialMarkdown: string;
  readOnly?: boolean;
  title?: string;
  version?: number;
  versionId?: string | null;
  versionActions?: ReactNode;
  onSave: (markdown: string, baseline: TextBaseline) => Promise<TextBaseline | void>;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  useDialogFocus(dialogRef, true);
  const editorRef = useRef<HTMLDivElement | null>(null);
  const saveTimerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const closingRef = useRef(false);
  const initializedRef = useRef(false);
  const composingRef = useRef(false);
  const dirtyRef = useRef(false);
  const baselineRef = useRef<TextBaseline>({ text: initialMarkdown, version, versionId });
  const saving = useRef<Promise<boolean> | null>(null);
  const mounted = useRef(false);
  const saveRef = useRef(onSave);
  saveRef.current = onSave;
  const readOnlyRef = useRef(readOnly);
  readOnlyRef.current = readOnly;
  const [saveError, setSaveError] = useState('');
  const [isSaving, setIsSaving] = useState(false);
  const [phase, setPhase] = useState<'entering' | 'open' | 'closing'>('entering');
  const [isEmpty, setIsEmpty] = useState(!initialMarkdown.trim());
  const [charCount, setCharCount] = useState(() => countVisibleChars(initialMarkdown));
  const [copied, setCopied] = useState(false);
  const [fmt, setFmt] = useState<FormatState>({
    block: 'p',
    bold: false,
    italic: false,
    ul: false,
    ol: false,
  });

  const storeTitle = useCanvasStore((s) => {
    const fid = useRuntimeStore.getState().fullscreenNodeId;
    if (!fid) return '';
    const found = s.nodes.find((n) => n.id === fid);
    return found?.data?.title || '';
  });
  const resolvedTitle = title || storeTitle || '文稿编辑';

  const syncFormatState = useCallback(() => {
    setFmt(detectFormatState(editorRef.current));
  }, []);

  const syncEditorMetrics = useCallback(() => {
    const el = editorRef.current;
    if (!el) return;
    const rawTxt = el.textContent || '';
    setIsEmpty(!rawTxt.trim() && !el.querySelector('hr'));
    setCharCount(countVisibleChars(rawTxt));
  }, []);

  const flushSave = useCallback((): Promise<boolean> => {
    if (saveTimerRef.current !== null) {
      window.clearTimeout(saveTimerRef.current);
      saveTimerRef.current = null;
    }
    if (saving.current) return saving.current;
    if (!dirtyRef.current) return Promise.resolve(true);
    if (composingRef.current) return Promise.resolve(false);
    const drain = async () => {
      if (mounted.current) {
        setSaveError('');
        setIsSaving(true);
      }
      try {
        while (dirtyRef.current && editorRef.current) {
          if (readOnlyRef.current) throw new Error('编辑权限已变更，请复制保留草稿');
          if (composingRef.current) return false;
          const text = editorDomToMarkdown(editorRef.current);
          const baseline = baselineRef.current;
          dirtyRef.current = false;
          if (text === baseline.text) continue;
          const receipt = await saveRef.current(text, baseline);
          baselineRef.current = receipt ?? { ...baseline, text };
        }
        return !dirtyRef.current;
      } catch (err) {
        dirtyRef.current = true;
        if (mounted.current) setSaveError(err instanceof Error ? err.message : '文稿保存失败');
        return false;
      }
    };
    saving.current = drain().finally(() => {
      saving.current = null;
      if (mounted.current) setIsSaving(false);
    });
    return saving.current;
  }, []);

  const scheduleSave = useCallback(() => {
    if (saveTimerRef.current !== null) window.clearTimeout(saveTimerRef.current);
    saveTimerRef.current = window.setTimeout(() => { void flushSave(); }, 380);
  }, [flushSave]);

  const requestClose = useCallback(async () => {
    if (closingRef.current || composingRef.current) return;
    closingRef.current = true;
    const ok = await flushSave();
    if (!ok || dirtyRef.current || !mounted.current) {
      closingRef.current = false;
      return;
    }
    setPhase('closing');
    closeTimerRef.current = window.setTimeout(() => {
      if (mounted.current) onClose();
    }, 160);
  }, [flushSave, onClose]);

  useEscapeLayer(
    true,
    () => {
      if (composingRef.current) return false;
      requestClose();
    },
    LAYERS.SCRIPT_STUDIO,
  );

  useEffect(() => {
    let raf2 = 0;
    const raf1 = window.requestAnimationFrame(() => {
      raf2 = window.requestAnimationFrame(() => {
        if (!closingRef.current) setPhase('open');
      });
    });
    return () => {
      window.cancelAnimationFrame(raf1);
      if (raf2) window.cancelAnimationFrame(raf2);
    };
  }, []);

  useEffect(() => {
    const el = editorRef.current;
    if (!el) return;
    if (initializedRef.current) {
      const baseline = baselineRef.current;
      if (dirtyRef.current || saving.current || document.activeElement === el ||
          (initialMarkdown === baseline.text && version === baseline.version && versionId === baseline.versionId)) {
        return;
      }
    }
    initializedRef.current = true;
    dirtyRef.current = false;
    el.innerHTML = markdownToEditorHtml(initialMarkdown);
    baselineRef.current = { text: initialMarkdown, version, versionId };
    syncEditorMetrics();
    if (readOnly) return;
    el.focus();
    const sel = window.getSelection();
    if (sel) {
      const range = document.createRange();
      range.selectNodeContents(el);
      range.collapse(false);
      sel.removeAllRanges();
      sel.addRange(range);
    }
    syncFormatState();
  }, [initialMarkdown, version, versionId, readOnly, syncEditorMetrics, syncFormatState]);

  useEffect(() => {
    const onSelChange = () => {
      if (!readOnly) syncFormatState();
    };
    document.addEventListener('selectionchange', onSelChange);
    return () => {
      document.removeEventListener('selectionchange', onSelChange);
    };
  }, [readOnly, syncFormatState]);

  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (saveTimerRef.current !== null && dirtyRef.current) {
        window.clearTimeout(saveTimerRef.current);
        saveTimerRef.current = null;
        composingRef.current = false;
        void flushSave();
      } else if (saveTimerRef.current !== null) {
        window.clearTimeout(saveTimerRef.current);
        saveTimerRef.current = null;
      }
      if (closeTimerRef.current !== null) {
        window.clearTimeout(closeTimerRef.current);
        closeTimerRef.current = null;
      }
    };
  }, []);

  const runExec = (command: string, value?: string) => {
    if (readOnly) return;
    const el = editorRef.current;
    if (!el) return;
    el.focus();
    dirtyRef.current = true;
    try {
      document.execCommand(command, false, value);
    } catch {
      // ignore unsupported browser command
    }
    syncEditorMetrics();
    syncFormatState();
    scheduleSave();
  };

  const applyBlock = (tag: ActiveBlockType) => {
    if (readOnly) return;
    const el = editorRef.current;
    if (!el) return;
    el.focus();
    const nextTag: ActiveBlockType = tag !== 'p' && fmt.block === tag ? 'p' : tag;
    dirtyRef.current = true;
    if (fmt.ul) document.execCommand('insertUnorderedList');
    if (fmt.ol) document.execCommand('insertOrderedList');
    document.execCommand('formatBlock', false, `<${nextTag}>`);
    syncEditorMetrics();
    syncFormatState();
    scheduleSave();
  };

  const insertDivider = () => {
    if (readOnly) return;
    const el = editorRef.current;
    if (!el) return;
    el.focus();
    dirtyRef.current = true;
    document.execCommand('insertHTML', false, '<hr><p><br></p>');
    setIsEmpty(false);
    syncEditorMetrics();
    syncFormatState();
    scheduleSave();
  };

  const handleCopyAll = async () => {
    const md =
      editorRef.current ? editorDomToMarkdown(editorRef.current) : baselineRef.current.text;
    if (!md.trim()) return;
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error('Clipboard unavailable');
      }
      await navigator.clipboard.writeText(md);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      useRuntimeStore.getState().showToast('复制失败，请检查浏览器剪贴板权限', 'warning');
    }
  };

  const isOpen = phase === 'open';
  if (typeof document === 'undefined') return null;

  return createPortal(
    <div
      ref={dialogRef}
      tabIndex={-1}
      role="dialog"
      aria-modal="true"
      aria-label={resolvedTitle}
      style={{ zIndex: LAYERS.SCRIPT_STUDIO }}
      className={`fixed inset-0 flex flex-col bg-canvas text-fg transition-opacity ${
        isOpen ? 'opacity-100 duration-180' : 'opacity-0 duration-150'
      }`}
    >
      {/* Top Sticky Formatting Header Bar */}
      <header className="sticky top-0 z-20 flex min-h-[52px] shrink-0 flex-wrap items-center justify-between gap-3 border-b border-line bg-shell/95 px-4 py-2 backdrop-blur-md sm:px-6">
        <div className="flex min-w-0 items-center gap-3">
          <button
            type="button"
            onClick={requestClose}
            title="返回画布 (Esc)"
            className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-[8px] border border-line bg-control px-3 text-[13px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer"
          >
            <ArrowLeft className="h-3.5 w-3.5" strokeWidth={1.75} />
            <span>返回画布</span>
          </button>

          <span className="h-4 w-px shrink-0 bg-line" />

          <div className="flex min-w-0 items-center gap-2">
            <FileText className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
            <span className="max-w-[200px] truncate text-[13px] font-semibold text-fg">
              {resolvedTitle}
            </span>
            <span className="shrink-0 text-[12px] tabular-nums text-fg-faint">
              · {charCount} 字{readOnly ? ' · 只读' : ''}{isSaving ? ' · 保存中' : ''}
            </span>
          </div>
        </div>

        {versionActions}
        {saveError && (
          <div role="alert" className="flex min-w-0 items-center gap-2 text-xs text-red-500">
            <span className="truncate" title={saveError}>{saveError}</span>
            {!readOnly && <button className="shrink-0 underline" onClick={() => void flushSave()}>重试保存</button>}
            <button className="shrink-0 underline" onClick={() => {
              if (window.confirm('放弃未保存的文稿并退出？')) {
                dirtyRef.current = false;
                onClose();
              }
            }}>放弃草稿</button>
          </div>
        )}
        {!readOnly && (
          <div className="flex flex-wrap items-center gap-0.5 rounded-[8px] border border-line bg-panel p-0.5 shadow-lm-sm">
            <HeaderFormatBtn
              label="一级标题 (# + 空格)"
              active={fmt.block === 'h1'}
              onAction={() => applyBlock('h1')}
            >
              <span className="font-semibold tracking-tight">H1</span>
            </HeaderFormatBtn>
            <HeaderFormatBtn
              label="二级标题 (## + 空格)"
              active={fmt.block === 'h2'}
              onAction={() => applyBlock('h2')}
            >
              <span className="font-semibold tracking-tight">H2</span>
            </HeaderFormatBtn>
            <HeaderFormatBtn
              label="三级标题 (### + 空格)"
              active={fmt.block === 'h3'}
              onAction={() => applyBlock('h3')}
            >
              <span className="font-semibold tracking-tight">H3</span>
            </HeaderFormatBtn>
            <HeaderFormatBtn
              label="正文段落"
              active={fmt.block === 'p' && !fmt.ul && !fmt.ol}
              onAction={() => applyBlock('p')}
            >
              <Pilcrow className="h-3.5 w-3.5" strokeWidth={1.75} />
              <span>正文</span>
            </HeaderFormatBtn>

            <span className="mx-0.5 h-4 w-px bg-line" />

            <HeaderFormatBtn
              label={shortcut('加粗 (Ctrl+B)')}
              active={fmt.bold}
              onAction={() => runExec('bold')}
            >
              <Bold className="h-3.5 w-3.5" strokeWidth={1.75} />
            </HeaderFormatBtn>
            <HeaderFormatBtn
              label={shortcut('斜体 (Ctrl+I)')}
              active={fmt.italic}
              onAction={() => runExec('italic')}
            >
              <Italic className="h-3.5 w-3.5" strokeWidth={1.75} />
            </HeaderFormatBtn>

            <span className="mx-0.5 h-4 w-px bg-line" />

            <HeaderFormatBtn
              label="无序列表 (- + 空格)"
              active={fmt.ul}
              onAction={() => runExec('insertUnorderedList')}
            >
              <List className="h-3.5 w-3.5" strokeWidth={1.75} />
            </HeaderFormatBtn>
            <HeaderFormatBtn
              label="有序列表 (1. + 空格)"
              active={fmt.ol}
              onAction={() => runExec('insertOrderedList')}
            >
              <ListOrdered className="h-3.5 w-3.5" strokeWidth={1.75} />
            </HeaderFormatBtn>
            <HeaderFormatBtn label="插入分割线 (---)" onAction={insertDivider}>
              <Minus className="h-3.5 w-3.5" strokeWidth={1.75} />
            </HeaderFormatBtn>
          </div>
        )}

        <div className="flex shrink-0 items-center">
          <button
            type="button"
            onMouseDown={(e) => e.preventDefault()}
            onClick={handleCopyAll}
            className="inline-flex h-8 items-center gap-1.5 rounded-[8px] border border-line bg-control px-3 text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
          >
            {copied ? (
              <>
                <Check className="h-3.5 w-3.5 text-ok" strokeWidth={1.75} />
                <span className="text-ok">已复制</span>
              </>
            ) : (
              <>
                <Copy className="h-3.5 w-3.5" strokeWidth={1.75} />
                <span>复制全文</span>
              </>
            )}
          </button>
        </div>
      </header>

      {/* Centered Document Sheet */}
      <div className="flex-1 overflow-y-auto px-4 py-8 sm:px-8 sm:py-10">
        <div
          onClick={() => {
            if (!readOnly) editorRef.current?.focus();
          }}
          className={`relative mx-auto min-h-[calc(100vh-140px)] w-full max-w-[780px] rounded-[12px] border border-line bg-panel p-8 shadow-lm-sm transition-[opacity,translate] sm:p-12 ${
            isOpen
              ? 'translate-y-0 opacity-100 duration-220'
              : 'translate-y-2 opacity-0 duration-150'
          }`}
        >
          {isEmpty && (
            <span className="pointer-events-none absolute top-8 left-8 text-[14px] text-fg-faint select-none sm:top-12 sm:left-12">
              {readOnly ? '暂无文本内容' : '输入正文内容，支持 # 标题、- 列表与 --- 分割线...'}
            </span>
          )}
          <div
            ref={editorRef}
            tabIndex={readOnly ? 0 : undefined}
            contentEditable={!readOnly && phase !== 'closing'}
            suppressContentEditableWarning
            onCompositionStart={() => {
              composingRef.current = true;
            }}
            onCompositionEnd={() => {
              composingRef.current = false;
              if (readOnly) return;
              dirtyRef.current = true;
              syncEditorMetrics();
              syncFormatState();
              scheduleSave();
            }}
            onInput={() => {
              if (readOnly) return;
              const el = editorRef.current;
              if (!el) return;
              dirtyRef.current = true;
              if (!composingRef.current && (el.innerHTML === '' || el.innerHTML === '<br>')) {
                el.innerHTML = '<p><br></p>';
              }
              syncEditorMetrics();
              syncFormatState();
              if (!composingRef.current) {
                scheduleSave();
              }
            }}
            onKeyUp={syncFormatState}
            onMouseUp={syncFormatState}
            onBlur={flushSave}
            onKeyDown={(e) => {
              if (readOnly || e.nativeEvent.isComposing || e.keyCode === 229 || composingRef.current) {
                return;
              }
              if (e.key === ' ' && editorRef.current) {
                if (tryMarkdownShortcutOnSpace(editorRef.current)) {
                  e.preventDefault();
                  dirtyRef.current = true;
                  syncEditorMetrics();
                  syncFormatState();
                  scheduleSave();
                }
              } else if (e.key === 'Enter' && editorRef.current) {
                const sel = window.getSelection();
                const node = sel?.anchorNode;
                if (
                  node?.nodeType === Node.TEXT_NODE &&
                  /^---$/.test((node.textContent || '').trim())
                ) {
                  e.preventDefault();
                  node.textContent = '';
                  insertDivider();
                }
              }
            }}
            className="lumen-rich-editor min-h-[60vh] w-full outline-none"
          />
        </div>
      </div>
    </div>,
    document.body,
  );
}
