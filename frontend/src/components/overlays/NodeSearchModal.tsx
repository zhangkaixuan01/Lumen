import { duplicateLabel, currentVersion } from '@/lib/nodeIdentity';
import { labelFor } from '@/lib/collaborationLabels';
import { useVirtualizer } from '@tanstack/react-virtual';
import { lastNodeOperation } from '@/api/editBaselines';
import { modalDialogProps, useDialogFocus } from '@/hooks/useDialogFocus';
import { findNodeText, searchResults, turnChanges, type SearchFilter } from '@/lib/nodeSearch';
import { useCopy } from '@/lib/localeText';
import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { CornerDownLeft, FileText, Folder, Image as ImageIcon, Music, Search, Video, X } from 'lucide-react';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { Badge, Chip, EmptyState, IconButton, Kbd } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';
import { runWithoutTemporalHistory, useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];

const MODALITY_LABELS: Record<string, string> = {
  get image() {
    return labelFor('图片');
  },
  get video() {
    return labelFor('视频');
  },
  get text() {
    return labelFor('文本');
  },
  get audio() {
    return labelFor('音频');
  },
  get group() {
    return labelFor('分组');
  },
};

export function NodeSearchModal({ onFocusNode }: { onFocusNode: (nodeId: string) => void }) {
  const open = useRuntimeStore((s) => s.searchModalOpen);
  const setOpen = useRuntimeStore((s) => s.setSearchModalOpen);
  const nodes = useCanvasStore((s) => (open ? s.nodes : EMPTY_NODES));

  const copy = useCopy();
  const comments = useCanvasStore((s) => (open ? s.canvasSettings.comments : undefined));
  const dialog = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const [filter, setFilter] = useState<SearchFilter>('all');
  const [recent, setRecent] = useState(false);
  const canvasId = useCanvasStore((s) => (open ? s.activeCanvasId : null));
  const thread = useCanvasStore((s) => (open ? s.activeThreadId : ''));
  const statuses = useRuntimeStore((s) => (open ? s.nodeRuntime : undefined));
  const awaiting = useRuntimeStore((s) => (open ? s.awaitingApprovalNodeIds : undefined));
  const messages = useRuntimeStore((s) =>
    open && filter === 'turn' ? s.messagesByThread[thread] : undefined,
  );
  const active = useRuntimeStore((s) =>
    open && filter === 'turn' ? s.activeRunsByThread[thread]?.runId : undefined,
  );
  const tasks = useRuntimeStore((s) => (open && filter === 'turn' ? s.taskBoard : undefined));
  const [titlesOnly, setTitlesOnly] = useState(false);
  const [q, setQ] = useState('');
  const [typeFilter, setTypeFilter] = useState<string>('all');
  const [cursor, setCursor] = useState(0);
  const backdropPointerDownRef = useRef(false);

  const prefsPresence = usePresence(open, 200);
  useDialogFocus(dialog, open && prefsPresence.mounted);

  useEffect(() => {
    if (!open) {
      setTitlesOnly(false);
      setFilter('all');
      setTypeFilter('all');
      setRecent(false);
      backdropPointerDownRef.current = false;
      setQ('');
      setCursor(0);
    }
  }, [open]);

  // Escape Clear Fix: when search query `q` is non-empty, first Escape clears `q` without closing!
  useEscapeLayer(
    open,
    () => {
      if (q) {
        setQ('');
        setCursor(0);
        return true;
      }
      setOpen(false);
      return true;
    },
    LAYERS.MODAL,
  );

  const hits = useMemo(
    () => findNodeText(nodes, comments ?? [], q, titlesOnly),
    [nodes, comments, q, titlesOnly],
  );

  const kw = q.trim().toLowerCase();
  const turn = useMemo(() => turnChanges(messages, active, tasks), [messages, active, tasks]);
  const matches = useMemo(
    () =>
      searchResults(
        nodes,
        typeFilter,
        filter,
        kw ? hits : undefined,
        statuses ?? {},
        awaiting ?? {},
        turn,
        recent && canvasId ? (id) => lastNodeOperation(canvasId, id) : undefined,
      ),
    [nodes, typeFilter, filter, kw, hits, statuses, awaiting, turn, recent, canvasId],
  );
  const safeCursor = Math.max(0, Math.min(cursor, matches.length - 1));
  const virtual = matches.length > 40;
  const rows = useVirtualizer({
    count: virtual ? matches.length : 0,
    getScrollElement: () => list.current,
    estimateSize: () => 60,
    overscan: 4,
    enabled: virtual,
  });
  useEffect(() => {
    if (!open) return;
    if (list.current) list.current.scrollTop = 0;
    setCursor(0);
  }, [open, q, typeFilter, filter, titlesOnly, recent]);

  if (!prefsPresence.mounted || typeof document === 'undefined') return null;
  const states = {
    all: copy('不限状态', '不限狀態', 'Any status'),
    review: copy('待确认', '待確認', 'Review'),
    failed: copy('失败', '失敗', 'Failed'),
    busy: copy('执行中', '執行中', 'Running'),
    turn: copy('本轮变更', '本輪變更', 'This turn'),
  };
  const labels = {
    title: copy('标题', '標題', 'Title'),
    prompt: copy('提示词', '提示詞', 'Prompt'),
    text: copy('正文', '內文', 'Text'),
    transcript: copy('听写', '聽寫', 'Transcript'),
    subtitle: copy('字幕', '字幕', 'Subtitle'),
    comment: copy('批注', '註解', 'Comment'),
  };

  const moveCursor = (index: number) => {
    setCursor(index);
    if (virtual) rows.scrollToIndex(index, { align: 'auto' });
    else list.current?.querySelectorAll('button')[index]?.scrollIntoView?.({ block: 'nearest' });
  };

  const jumpToNode = (id: string) => {
    if (!useCanvasStore.getState().nodes.some((n) => n.id === id && !n.hidden)) return;
    if (!useRuntimeStore.getState().canvasInteractiveLocked) {
      runWithoutTemporalHistory(() => {
        useCanvasStore.setState((s) => ({
          nodes: s.nodes.map((node) =>
            Boolean(node.selected) === (node.id === id) ? node : { ...node, selected: node.id === id },
          ),
          // Delete acts on the combined selection. Do not leave an unrelated
          // edge selected after jumping to another node.
          edges: s.edges.some((edge) => edge.selected)
            ? s.edges.map((edge) => (edge.selected ? { ...edge, selected: false } : edge))
            : s.edges,
          graphMetaVersion: s.graphMetaVersion + 1,
        }));
      });
    }
    onFocusNode(id);
    setOpen(false);
  };

  const renderNodeLeadingIcon = (nd: LumenNode) => {
    if (nd.type === 'mediaNode') {
      const isVideoNode = nd.data.modality === 'video';
      const thumb = isVideoNode
        ? nd.data.output?.url || nd.data.output?.thumbnail_url
        : nd.data.output?.thumbnail_url || nd.data.output?.url;
      const poster = nd.data.output?.thumbnail_url || undefined;
      if ((nd.data.modality === 'image' || nd.data.modality === 'video') && thumb) {
        return (
          <div aria-hidden="true" className="relative h-9 w-9 shrink-0">
            <MediaThumbPreview
              url={thumb}
              poster={poster}
              modality={nd.data.modality}
              alt={nd.data.title}
              className="h-9 w-9 rounded-[8px] border border-line object-cover"
            />
          </div>
        );
      }
      const Icon =
        nd.data.modality === 'image'
          ? ImageIcon
          : nd.data.modality === 'video'
            ? Video
            : nd.data.modality === 'audio'
              ? Music
              : FileText;
      return (
        <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[8px] border border-line bg-control text-fg-muted">
          <Icon className="h-4 w-4" strokeWidth={1.75} />
        </span>
      );
    }
    return (
      <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[8px] border border-line bg-control text-fg-muted">
        <Folder className="h-4 w-4" />
      </span>
    );
  };

  return createPortal(
    <div
      ref={dialog}
      tabIndex={-1}
      {...modalDialogProps(open)}
      aria-label={labelFor('搜索画布节点')}
      style={{ zIndex: LAYERS.MODAL }}
      onPointerDown={(e) => {
        backdropPointerDownRef.current = e.target === e.currentTarget;
      }}
      onPointerUp={(e) => {
        if (e.target !== e.currentTarget) backdropPointerDownRef.current = false;
      }}
      onClick={(e) => {
        const shouldClose = e.target === e.currentTarget && backdropPointerDownRef.current;
        backdropPointerDownRef.current = false;
        if (shouldClose) setOpen(false);
      }}
      onKeyDown={(e) => {
        if (e.key !== 'Escape') e.stopPropagation();
      }}
      className={`fixed inset-0 flex items-center justify-center p-4 sm:p-6 transition-opacity duration-180 ${
        prefsPresence.active ? 'bg-scrim opacity-100 backdrop-blur-[6px]' : 'pointer-events-none opacity-0'
      }`}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[min(540px,calc(100dvh-32px))] sm:max-h-[min(540px,calc(100dvh-48px))] w-full max-w-[540px] flex-col overflow-hidden rounded-[22px] border border-line-strong/80 bg-shell/96 text-[13px] text-fg shadow-lm-lg backdrop-blur-2xl transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          prefsPresence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
        }`}
      >
        {/* Top Search Input Row */}
        <div className="flex h-14 shrink-0 items-center gap-3 border-b border-line px-6">
          <Search className="h-4 w-4 shrink-0 text-fg-faint" />
          <input
            type="text"
            aria-label={labelFor('搜索画布节点')}
            value={q}
            onChange={(e) => {
              setQ(e.target.value);
              setCursor(0);
            }}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing || e.keyCode === 229) return;
              if (e.key === 'ArrowDown' && matches.length > 0) {
                e.preventDefault();
                moveCursor((safeCursor + 1) % matches.length);
              } else if (e.key === 'ArrowUp' && matches.length > 0) {
                e.preventDefault();
                moveCursor((safeCursor - 1 + matches.length) % matches.length);
              } else if (e.key === 'Enter' && matches[safeCursor]) {
                e.preventDefault();
                jumpToNode(matches[safeCursor].node.id);
              } else if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                if (q) {
                  setQ('');
                  setCursor(0);
                } else {
                  setOpen(false);
                }
              }
            }}
            placeholder={labelFor('搜索节点标题、提示词或文本内容...')}
            className="min-w-0 flex-1 bg-transparent text-[14px] leading-6 text-fg placeholder:text-fg-faint outline-none"
          />
          {q && (
            <button
              type="button"
              onClick={() => {
                setQ('');
                setCursor(0);
              }}
              className="rounded-[6px] border border-line bg-control px-2 py-0.5 text-[11px] font-medium text-fg-muted hover:text-fg cursor-pointer"
            >
              {labelFor('清空')}
            </button>
          )}
          <Kbd className="hidden sm:inline-flex">Esc</Kbd>
          <IconButton
            size="sm"
            onClick={() => setOpen(false)}
            aria-label={labelFor('关闭搜索')}
            className="-mr-1.5"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </div>

        {/* Type Filter Chips */}
        <div className="flex shrink-0 items-center justify-between gap-2 px-4 pt-3 pb-2">
          <div className="flex flex-wrap items-center gap-1.5">
            {[
              { k: 'all', l: labelFor('全部'), Icon: null },
              { k: 'image', l: labelFor('图片'), Icon: ImageIcon },
              { k: 'video', l: labelFor('视频'), Icon: Video },
              { k: 'text', l: labelFor('文本'), Icon: FileText },
              { k: 'audio', l: labelFor('音频'), Icon: Music },
              { k: 'group', l: labelFor('分组'), Icon: Folder },
            ].map((f) => {
              const FilterIcon = f.Icon;
              return (
                <Chip
                  key={f.k}
                  active={typeFilter === f.k}
                  aria-pressed={typeFilter === f.k}
                  onClick={() => {
                    setTypeFilter(f.k);
                    setCursor(0);
                  }}
                >
                  {FilterIcon && <FilterIcon className="h-3 w-3 shrink-0 opacity-75" strokeWidth={1.75} />}
                  <span>{f.l}</span>
                </Chip>
              );
            })}
          </div>
          {matches.length > 0 && (
            <span className="shrink-0 text-[11px] text-fg-faint tabular-nums">
              {matches.length} {labelFor('项')}
            </span>
          )}
        </div>

        <div className="mx-4 mb-2 flex shrink-0 flex-wrap gap-1.5">
          {(Object.keys(states) as SearchFilter[]).map((key) => (
            <Chip
              key={key}
              className="!px-2.5"
              active={filter === key}
              aria-pressed={filter === key}
              onClick={() => setFilter(key)}
            >
              {states[key]}
            </Chip>
          ))}
        </div>
        <div className="mx-5 mb-2 flex flex-wrap items-center gap-3 text-[12px] text-fg-muted">
          <label className="flex items-center gap-1.5">
            <input type="checkbox" checked={recent} onChange={(e) => setRecent(e.target.checked)} />
            {copy('最近操作优先', '最近操作優先', 'Latest activity first')}
          </label>
          <label className="flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={titlesOnly}
              onChange={(e) => {
                setTitlesOnly(e.target.checked);
                setCursor(0);
              }}
            />
            {copy('只搜标题', '只搜標題', 'Titles only')}
          </label>
        </div>
        <p className="mx-5 mb-2 text-[11px] text-fg-muted">
          {recent
            ? copy(
                '按服务端更新时间排序，包含移动。缺少时间的排在最后。',
                '按伺服器更新時間排序，包含移動。缺少時間的排在最後。',
                'Includes moves. Unknown dates come last.',
              )
            : filter === 'turn'
              ? copy(
                  '当前对话本轮有记录的变更，已撤销的轮次除外。',
                  '目前對話本輪有記錄的變更，已復原的輪次除外。',
                  'Recorded changes in the latest turn of this chat, excluding undone turns.',
                )
              : copy(
                  '当前可见节点，含已有字幕、听写和关联批注',
                  '目前可見節點，含已有字幕、聽寫和註解',
                  'Visible nodes, captions, transcripts and comments',
                )}
        </p>
        <div ref={list} className="min-h-0 flex-1 max-h-[320px] overflow-y-auto px-4 pb-4">
          {matches.length === 0 ? (
            <EmptyState
              icon={<Search className="h-4 w-4" />}
              title={kw || filter !== 'all' || typeFilter !== 'all'
                ? labelFor('未找到匹配的节点')
                : labelFor('当前画布暂无可定位的节点')}
              className="py-9"
            />
          ) : (
            <div className="relative" style={virtual ? { height: rows.getTotalSize() } : undefined}>
              {(virtual ? rows.getVirtualItems() : matches.map((_, index) => ({ index, start: 0 }))).map(
                ({ index: idx, start }) => {
                  const match = matches[idx];
                  if (!match) return null;
                  const { node: m, state, updatedAt } = match;
                  const active = idx === safeCursor;
                  const modKey = m.type === 'mediaNode' ? m.data.modality : 'group';
                  const hit = hits.get(m.id);
                  const snippet = hit?.source === 'title' ? '' : hit
                    ? labels[hit.source] +
                      (hit.seconds === undefined ? '' : ' · ' + hit.seconds.toFixed(2) + 's') +
                      ' · ' +
                      hit.snippet
                    : m.type === 'mediaNode'
                      ? m.data.prompt || m.data.output?.text || ''
                      : `${(m.data.memberNodeIds ?? []).length} 个组内节点`;
                  return (
                    <button
                      key={m.id}
                      aria-current={active ? 'true' : undefined}
                      data-index={idx}
                      style={virtual ? { position: 'absolute', top: start, left: 0, height: 56 } : undefined}
                      type="button"
                      onMouseMove={() => {
                        if (!active) setCursor(idx);
                      }}
                      onClick={() => jumpToNode(m.id)}
                      className={`flex w-full items-center gap-3 rounded-[10px] px-3 py-2.5 text-left transition-colors cursor-pointer ${
                        active ? 'bg-active text-fg' : 'hover:bg-hover'
                      }`}
                    >
                      {renderNodeLeadingIcon(m)}
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-1.5">
                          <span className="truncate text-[13px] font-medium text-fg">
                            {m.data.title || labelFor('未命名节点')}
                          </span>
                          {duplicateLabel(nodes, m.id, copy) && (
                            <span className="shrink-0 text-caption text-fg-muted">{duplicateLabel(nodes, m.id, copy)}</span>
                          )}
                          {currentVersion(m) ? <span className="shrink-0 text-caption text-fg-muted">v{currentVersion(m)}</span> : null}
                          {state && (
                            <span className="shrink-0 text-[11px] text-fg-muted">{states[state]}</span>
                          )}
                        </div>
                        {updatedAt !== undefined && (
                          <span className="mr-2 text-[11px] text-fg-muted">
                            {new Date(updatedAt).toLocaleString()}
                          </span>
                        )}
                        {updatedAt === undefined && snippet && (
                          <div className="mt-0.5 truncate text-[12px] text-fg-muted">{snippet}</div>
                        )}
                      </div>
                      <div className="flex shrink-0 items-center gap-2">
                        <Badge tone="neutral">{MODALITY_LABELS[modKey] ?? modKey}</Badge>
                        {active && <CornerDownLeft className="h-3.5 w-3.5 text-accent" />}
                      </div>
                    </button>
                  );
                },
              )}
            </div>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}
