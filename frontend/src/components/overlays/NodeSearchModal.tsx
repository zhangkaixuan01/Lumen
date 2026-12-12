import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  CornerDownLeft,
  FileText,
  Folder,
  Image as ImageIcon,
  Music,
  Search,
  Video,
  X,
} from 'lucide-react';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { Badge, Chip, EmptyState, IconButton, Kbd } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { LAYERS } from '@/lib/layers';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];

const MODALITY_LABELS: Record<string, string> = {
  image: '图片',
  video: '视频',
  text: '文本',
  audio: '音频',
  group: '分组',
};

const MODALITY_DOT_VAR: Record<string, string> = {
  text: 'var(--lm-mod-text)',
  image: 'var(--lm-mod-image)',
  video: 'var(--lm-mod-video)',
  audio: 'var(--lm-mod-audio)',
};

export function NodeSearchModal({ onFocusNode }: { onFocusNode: (nodeId: string) => void }) {
  const open = useRuntimeStore((s) => s.searchModalOpen);
  const setOpen = useRuntimeStore((s) => s.setSearchModalOpen);
  const pulseHighlightNode = useRuntimeStore((s) => s.pulseHighlightNode);
  const nodes = useCanvasStore((s) => (open ? s.nodes : EMPTY_NODES));

  const [q, setQ] = useState('');
  const [typeFilter, setTypeFilter] = useState<string>('all');
  const [cursor, setCursor] = useState(0);
  const backdropPointerDownRef = useRef(false);

  const prefsPresence = usePresence(open, 200);

  useEffect(() => {
    if (!open) {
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

  if (!prefsPresence.mounted || typeof document === 'undefined') return null;

  const kw = q.trim().toLowerCase();
  const matches = nodes.filter((n: LumenNode) => {
    if (n.hidden) return false;
    if (typeFilter === 'group' && n.type !== 'groupNode') return false;
    if (
      ['image', 'video', 'text', 'audio'].includes(typeFilter) &&
      (n.type !== 'mediaNode' || n.data.modality !== typeFilter)
    ) {
      return false;
    }

    if (!kw) return true;
    const title = String(n.data.title || '').toLowerCase();
    const prompt = n.type === 'mediaNode' ? String(n.data.prompt || '').toLowerCase() : '';
    const body = n.type === 'mediaNode' ? String(n.data.output?.text || '').toLowerCase() : '';
    return title.includes(kw) || prompt.includes(kw) || body.includes(kw);
  });

  const safeCursor = matches.length > 0 ? Math.min(cursor, matches.length - 1) : 0;

  const jumpToNode = (id: string) => {
    onFocusNode(id);
    pulseHighlightNode(id);
    setOpen(false);
  };

  const renderNodeLeadingIcon = (nd: LumenNode) => {
    if (nd.type === 'mediaNode') {
      const isVideoNode = nd.data.modality === 'video';
      const thumb = isVideoNode
        ? nd.data.output?.url || nd.data.output?.thumbnail_url
        : nd.data.output?.thumbnail_url || nd.data.output?.url;
      const poster = nd.data.output?.thumbnail_url || undefined;
      const modColor = MODALITY_DOT_VAR[nd.data.modality] || 'var(--lm-fg-muted)';
      if ((nd.data.modality === 'image' || nd.data.modality === 'video') && thumb) {
        return (
          <div className="relative h-9 w-9 shrink-0">
            <MediaThumbPreview
              url={thumb}
              poster={poster}
              modality={nd.data.modality}
              alt={nd.data.title}
              className="h-9 w-9 rounded-[8px] border border-line object-cover"
            />
            <span
              style={{ backgroundColor: modColor }}
              className="absolute -right-0.5 -bottom-0.5 h-2 w-2 rounded-full ring-2 ring-shell"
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
        <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[8px] border border-line bg-control">
          <Icon style={{ color: modColor }} className="h-4 w-4" />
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
      role="dialog"
      aria-modal="true"
      aria-label="搜索画布节点"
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
        prefsPresence.active
          ? 'bg-scrim opacity-100 backdrop-blur-[6px]'
          : 'pointer-events-none opacity-0'
      }`}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[min(540px,calc(100dvh-32px))] sm:max-h-[min(540px,calc(100dvh-48px))] w-full max-w-[540px] flex-col overflow-hidden rounded-[22px] border border-line-strong/80 bg-shell/96 text-[13px] text-fg shadow-lm-lg backdrop-blur-2xl transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          prefsPresence.active
            ? 'scale-100 opacity-100'
            : 'scale-[0.98] opacity-0'
        }`}
      >
        {/* Top Search Input Row */}
        <div className="flex h-14 shrink-0 items-center gap-3 border-b border-line px-6">
          <Search className="h-4 w-4 shrink-0 text-fg-faint" />
          <input
            type="text"
            autoFocus
            value={q}
            onChange={(e) => {
              setQ(e.target.value);
              setCursor(0);
            }}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing || e.keyCode === 229) return;
              if (e.key === 'ArrowDown' && matches.length > 0) {
                e.preventDefault();
                setCursor((c) => (c + 1) % matches.length);
              } else if (e.key === 'ArrowUp' && matches.length > 0) {
                e.preventDefault();
                setCursor((c) => (c - 1 + matches.length) % matches.length);
              } else if (e.key === 'Enter' && matches[safeCursor]) {
                e.preventDefault();
                jumpToNode(matches[safeCursor].id);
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
            placeholder="搜索节点标题、提示词或文本内容..."
            className="flex-1 bg-transparent text-[14px] leading-6 text-fg placeholder:text-fg-faint outline-none"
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
              清空
            </button>
          )}
          <Kbd className="hidden sm:inline-flex">Esc</Kbd>
          <IconButton
            size="sm"
            onClick={() => setOpen(false)}
            aria-label="关闭搜索"
            className="-mr-1.5"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </div>

        {/* Type Filter Chips */}
        <div className="flex shrink-0 items-center justify-between gap-2 px-6 pt-4 pb-3">
          <div className="flex flex-wrap items-center gap-1.5">
            {[
              { k: 'all', l: '全部', dot: '' },
              { k: 'image', l: '图片', dot: 'var(--lm-mod-image)' },
              { k: 'video', l: '视频', dot: 'var(--lm-mod-video)' },
              { k: 'text', l: '文本', dot: 'var(--lm-mod-text)' },
              { k: 'audio', l: '音频', dot: 'var(--lm-mod-audio)' },
              { k: 'group', l: '分组', dot: '' },
            ].map((f) => (
              <Chip
                key={f.k}
                active={typeFilter === f.k}
                onClick={() => {
                  setTypeFilter(f.k);
                  setCursor(0);
                }}
              >
                {f.dot && (
                  <span
                    style={{ backgroundColor: f.dot }}
                    className="h-1.5 w-1.5 shrink-0 rounded-full"
                  />
                )}
                <span>{f.l}</span>
              </Chip>
            ))}
          </div>
          {matches.length > 0 && (
            <span className="shrink-0 text-[11px] text-fg-faint tabular-nums">
              {matches.length} 项
            </span>
          )}
        </div>

        {/* Results List */}
        <div className="min-h-0 flex-1 max-h-[320px] space-y-1 overflow-y-auto px-4 pb-4">
          {matches.length === 0 ? (
            <EmptyState
              icon={<Search className="h-4 w-4" />}
              title="未找到匹配的节点"
              description={kw ? '试试更换关键词或切换上方筛选类型' : '当前画布暂无可定位的节点'}
              className="py-9"
            />
          ) : (
            matches.map((m, idx) => {
              const active = idx === safeCursor;
              const modKey = m.type === 'mediaNode' ? m.data.modality : 'group';
              const modDot = m.type === 'mediaNode' ? MODALITY_DOT_VAR[m.data.modality] : '';
              const snippet =
                m.type === 'mediaNode'
                  ? m.data.prompt || m.data.output?.text || ''
                  : `${(m.data.memberNodeIds ?? []).length} 个组内节点`;
              return (
                <button
                  key={m.id}
                  ref={(el) => {
                    if (active) el?.scrollIntoView({ block: 'nearest' });
                  }}
                  type="button"
                  onMouseEnter={() => setCursor(idx)}
                  onClick={() => jumpToNode(m.id)}
                  className={`flex w-full items-center gap-3 rounded-[10px] px-3 py-2.5 text-left transition-colors cursor-pointer ${
                    active ? 'bg-active text-fg' : 'hover:bg-hover'
                  }`}
                >
                  {renderNodeLeadingIcon(m)}
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      {modDot && (
                        <span
                          style={{ backgroundColor: modDot }}
                          className="h-1.5 w-1.5 shrink-0 rounded-full"
                        />
                      )}
                      <span className="truncate text-[13px] font-medium text-fg">
                        {m.data.title || '未命名节点'}
                      </span>
                    </div>
                    {snippet && (
                      <div className="mt-0.5 truncate text-[12px] text-fg-muted">{snippet}</div>
                    )}
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <Badge tone="neutral">{MODALITY_LABELS[modKey] ?? modKey}</Badge>
                    {active && <CornerDownLeft className="h-3.5 w-3.5 text-accent" />}
                  </div>
                </button>
              );
            })
          )}
        </div>

        {/* Keyboard Hint Footer */}
        <div className="flex shrink-0 items-center justify-between border-t border-line bg-panel/60 px-6 py-3 text-[11px] text-fg-faint">
          <span className="inline-flex items-center gap-1.5">
            <Kbd>↑↓</Kbd>
            <span>选择节点</span>
          </span>
          <span className="inline-flex items-center gap-1.5">
            <Kbd>Enter</Kbd>
            <span>定位并高亮</span>
          </span>
        </div>
      </div>
    </div>,
    document.body,
  );
}
