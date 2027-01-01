import { useCopy } from '@/lib/localeText';
import { nodeLabel } from '@/lib/nodeIdentity';
import { type DragEvent, useEffect, useMemo, useRef, useState } from 'react';
import {
  AudioLines,
  Captions,
  Clapperboard,
  Film,
  Image as ImageIcon,
  Pause,
  Play,
  Plus,
  Search,
  Sparkles,
  Wand2,
  X,
} from 'lucide-react';
import { type SfxCatalogItem } from '@/api/timeline';
import { Badge, Button, HelpTip, IconButton, Input } from '@/components/ui';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { LumenMediaNode } from '@/types/canvas';
import {
  estimateNodeDurationSec,
  getTextNodeBody,
  isPlayableCanvasImageNode,
  isSubtitleLikeTextNode,
  resolveAudioRole,
  resolveNodePosterUrl,
  resolveShotAspectRatio,
  sortNodesByPosition,
} from './canvasMedia';
import { buildDropAction, type StudioDragPayload } from './dropActions';
import { formatSec } from './timelineMath';
import { TIMELINE_DND_MIME, useTimelineStudio } from './TimelineStudioContext';
import { useSfxCatalog } from './useTimelineAssets';

type BinTab = 'video' | 'image' | 'audio' | 'text' | 'sfx';

const TABS: { id: BinTab; label: string; title: string; Icon: typeof Film }[] = [
  { id: 'video', label: '视频', title: '画布视频', Icon: Film },
  { id: 'image', label: '图片', title: '画布图片', Icon: ImageIcon },
  { id: 'audio', label: '音频', title: '画布音频', Icon: AudioLines },
  { id: 'text', label: '字幕', title: '字幕文本', Icon: Captions },
  { id: 'sfx', label: '音效', title: '内置音效', Icon: Sparkles },
];

const ROLE_LABEL: Record<'voice' | 'music' | 'sfx' | 'unknown', string> = {
  unknown: '用途未选',
  voice: '配音',
  music: '配乐',
  sfx: '音效',
};

const SFX_CATEGORY_LABEL: Record<string, string> = {
  transition: '转场',
  impact: '重击',
  riser: '拉升',
  ui: 'UI',
  accent: '点缀',
  ambience: '氛围',
};

function setDragPayload(e: DragEvent, payload: StudioDragPayload) {
  e.dataTransfer.setData(TIMELINE_DND_MIME, JSON.stringify(payload));
  e.dataTransfer.effectAllowed = 'copy';
}

export interface MediaBinSidebarProps {
  onRequestAiSfx: (description: string, durationSec: number) => void;
}

export function MediaBinSidebar({ onRequestAiSfx }: MediaBinSidebarProps) {
  const studio = useTimelineStudio();
  const { state, playback, videoNodes, audioNodes, textNodes, resolveMedia, canEdit } = studio;
  const copy = useCopy();
  const canvasNodes = useCanvasStore((s) => s.nodes);
  const imageNodes = useMemo(
    () => sortNodesByPosition(canvasNodes.filter(isPlayableCanvasImageNode)),
    [canvasNodes],
  );
  const [tab, setTab] = useState<BinTab>(() =>
    videoNodes.length === 0 && imageNodes.length > 0 ? 'image' : 'video',
  );
  const [query, setQuery] = useState('');
  const [sfxCategory, setSfxCategory] = useState<string>('all');
  const [previewKey, setPreviewKey] = useState<string | null>(null);
  const [videoPreview, setVideoPreview] = useState<{ url: string; title: string } | null>(null);
  const [imagePreview, setImagePreview] = useState<{ url: string; title: string } | null>(null);
  const [aiOpen, setAiOpen] = useState(false);
  const [aiDesc, setAiDesc] = useState('');
  const [aiDur, setAiDur] = useState(2);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const { catalog, error: sfxError, reload: reloadSfx } = useSfxCatalog(tab === 'sfx');

  const usedCounts = useMemo(() => {
    const m = new Map<string, number>();
    const bump = (id: string | null | undefined) => {
      if (id) m.set(id, (m.get(id) ?? 0) + 1);
    };
    state.spec.video_clips.forEach((c) => bump(c.node_id));
    state.spec.voice_clips.forEach((c) => bump(c.node_id));
    state.spec.sfx_clips.forEach((c) => bump(c.node_id ?? c.sfx_id));
    bump(state.spec.bgm?.node_id ?? state.spec.bgm?.sfx_id);
    bump(state.spec.subtitle?.source_node_id);
    return m;
  }, [state.spec]);

  const q = query.trim().toLowerCase();
  const filterByTitle = (title: string) => !q || title.toLowerCase().includes(q);

  const sortedTexts = useMemo(
    () =>
      [...textNodes].sort(
        (a, b) => (isSubtitleLikeTextNode(a) ? 0 : 1) - (isSubtitleLikeTextNode(b) ? 0 : 1),
      ),
    [textNodes],
  );

  const sfxItems = useMemo(() => {
    const items = catalog?.items ?? [];
    return items.filter(
      (it) =>
        (sfxCategory === 'all' || it.category === sfxCategory) &&
        (!q ||
          it.title.toLowerCase().includes(q) ||
          it.tags.some((t) => t.toLowerCase().includes(q)) ||
          it.sfx_id.includes(q)),
    );
  }, [catalog, sfxCategory, q]);

  // Stop previews when leaving the tab / unmounting
  useEffect(() => {
    return () => {
      const el = audioRef.current;
      if (el) {
        el.pause();
        el.removeAttribute('src');
      }
    };
  }, []);

  const togglePreviewAudio = (key: string, url: string) => {
    if (!url) return;
    let el = audioRef.current;
    if (!el) {
      el = new Audio();
      el.onended = () => setPreviewKey(null);
      audioRef.current = el;
    }
    if (previewKey === key && !el.paused) {
      el.pause();
      setPreviewKey(null);
      return;
    }
    playback.pause();
    useAudioPlaybackStore.getState().stop();
    el.src = url;
    el.currentTime = 0;
    void el.play().catch(() => setPreviewKey(null));
    setPreviewKey(key);
  };

  const addAtPlayhead = (payload: StudioDragPayload, forceTrack?: 'A1' | 'A2' | 'A3') => {
    const at = playback.getTime();
    studio.runAction(
      buildDropAction(payload, at, { resolveMedia, textNodes }, forceTrack ? { track: forceTrack } : undefined),
    );
  };

  const renderVideoRow = (n: LumenMediaNode) => {
    const poster = resolveNodePosterUrl(n);
    const dur = resolveMedia(n.id)?.durationSec ?? estimateNodeDurationSec(n);
    const used = usedCounts.get(n.id) ?? 0;
    const payload: StudioDragPayload = { kind: 'canvas_video', nodeId: n.id };
    return (
      <div
        key={n.id}
        draggable
        onDragStart={(e) => setDragPayload(e, payload)}
        className="group/bin flex items-center gap-2 rounded-[10px] border border-transparent px-1.5 py-1.5 transition-colors hover:border-line hover:bg-control/60 cursor-grab active:cursor-grabbing"
        title="拖到 V1 轨道，或点击 + 插入到播放头位置"
      >
        <button
          type="button"
          onClick={() => setVideoPreview({ url: n.data.output?.url || '', title: nodeLabel(canvasNodes, n, copy) })}
          title="预览视频"
          className="relative h-9 w-14 shrink-0 overflow-hidden rounded-[6px] bg-[#0b0c0f] cursor-pointer"
        >
          {poster ? (
            <img src={poster} alt="" draggable={false} className="h-full w-full object-cover" />
          ) : (
            <Clapperboard className="m-auto h-3.5 w-3.5 text-white/50" />
          )}
          <span className="absolute inset-0 flex items-center justify-center bg-black/35 opacity-0 transition-opacity group-hover/bin:opacity-100">
            <Play className="h-3.5 w-3.5 fill-white text-white" />
          </span>
        </button>
        <div className="min-w-0 flex-1">
          <div className="truncate text-[12px] font-medium text-fg">{nodeLabel(canvasNodes, n, copy)}</div>
          <div className="flex items-center gap-1.5 text-[11px] text-fg-faint tabular-nums">
            {dur ? formatSec(dur) : '—'}
            {used > 0 && <span className="text-accent">· 已用 {used}</span>}
          </div>
        </div>
        <IconButton size="xs" onClick={() => addAtPlayhead(payload)} title="插入到播放头所在镜头之后" aria-label="添加到时间轴">
          <Plus className="h-3.5 w-3.5" />
        </IconButton>
      </div>
    );
  };

  const renderImageRow = (n: LumenMediaNode) => {
    const thumb = resolveNodePosterUrl(n) || n.data.output?.url || '';
    const ratioLabel = resolveMedia(n.id)?.ratio || resolveShotAspectRatio(n);
    const used = usedCounts.get(n.id) ?? 0;
    const payload: StudioDragPayload = { kind: 'canvas_image', nodeId: n.id };
    return (
      <div
        key={n.id}
        draggable
        onDragStart={(e) => setDragPayload(e, payload)}
        className="group/bin flex items-center gap-2 rounded-[10px] border border-transparent px-1.5 py-1.5 transition-colors hover:border-line hover:bg-control/60 cursor-grab active:cursor-grabbing"
        title="拖到 V1 轨道，或点击 + 作为动态图片片段插入（支持 Ken Burns 运镜）"
      >
        <button
          type="button"
          onClick={() => setImagePreview({ url: n.data.output?.url || thumb, title: nodeLabel(canvasNodes, n, copy) })}
          title="预览图片"
          className="relative h-9 w-14 shrink-0 overflow-hidden rounded-[6px] bg-[#0b0c0f] cursor-pointer"
        >
          {thumb ? (
            <img src={thumb} alt="" draggable={false} className="h-full w-full object-cover" />
          ) : (
            <ImageIcon className="m-auto h-3.5 w-3.5 text-white/50" />
          )}
        </button>
        <div className="min-w-0 flex-1">
          <div className="truncate text-[12px] font-medium text-fg">{nodeLabel(canvasNodes, n, copy)}</div>
          <div className="flex items-center gap-1.5 text-[11px] text-fg-faint tabular-nums">
            <span>{ratioLabel}</span>
            <span>· 3s</span>
            {used > 0 && <span className="text-accent">· 已用 {used}</span>}
          </div>
        </div>
        <IconButton size="xs" onClick={() => addAtPlayhead(payload)} title="插入到播放头所在镜头之后" aria-label="添加到时间轴">
          <Plus className="h-3.5 w-3.5" />
        </IconButton>
      </div>
    );
  };

  const renderAudioRow = (n: LumenMediaNode) => {
    const role = resolveAudioRole(n);
    const dur = resolveMedia(n.id)?.durationSec ?? estimateNodeDurationSec(n);
    const used = usedCounts.get(n.id) ?? 0;
    const key = `node:${n.id}`;
    const playing = previewKey === key;
    const payload: StudioDragPayload = { kind: 'canvas_audio', nodeId: n.id, role };
    return (
      <div
        key={n.id}
        draggable
        onDragStart={(e) => setDragPayload(e, payload)}
        className="flex items-center gap-2 rounded-[10px] border border-transparent px-1.5 py-1.5 transition-colors hover:border-line hover:bg-control/60 cursor-grab active:cursor-grabbing"
        title="拖入指定轨道或选择用途，A1 配音、A2 音效、A3 配乐"
      >
        <IconButton
          size="xs"
          active={playing}
          onClick={() => togglePreviewAudio(key, n.data.output?.url || '')}
          title={playing ? '停止试听' : '试听'}
          aria-label={playing ? '停止试听' : '试听'}
        >
          {playing ? <Pause className="h-3 w-3 fill-current" /> : <Play className="h-3 w-3 fill-current" />}
        </IconButton>
        <div className="min-w-0 flex-1">
          <div className="truncate text-[12px] font-medium text-fg">{nodeLabel(canvasNodes, n, copy)}</div>
          <div className="flex items-center gap-1.5 text-[11px] text-fg-faint tabular-nums">
            <span className={role === 'music' ? 'text-info' : role === 'sfx' ? 'text-warn' : 'text-ok'}>
              {ROLE_LABEL[role]}
            </span>
            · {dur ? formatSec(dur) : '—'}
            {used > 0 && <span className="text-accent">· 已用</span>}
          </div>
        </div>
        <select value="" className="max-w-20 rounded bg-control p-1 text-[11px] text-fg"
          aria-label={`选择 ${nodeLabel(canvasNodes, n, copy)} 的音轨`}
          onChange={(e) => { if (e.target.value) addAtPlayhead(payload, e.target.value as 'A1' | 'A2' | 'A3'); }}>
          <option value="">{role === 'unknown' ? '选择音轨' : '换轨加入'}</option>
          <option value="A1">A1 配音</option><option value="A2">A2 音效</option><option value="A3">A3 配乐</option>
        </select>
        {role !== 'unknown' && <IconButton size="xs" onClick={() => addAtPlayhead(payload)} title={`作为${ROLE_LABEL[role]}添加到播放头`} aria-label="添加到时间轴">
          <Plus className="h-3.5 w-3.5" />
        </IconButton>}
      </div>
    );
  };

  const renderTextRow = (n: LumenMediaNode) => {
    const body = getTextNodeBody(n);
    const isSrt = body.includes('-->');
    const subLike = isSubtitleLikeTextNode(n);
    const isSource = state.spec.subtitle?.source_node_id === n.id;
    const payload: StudioDragPayload = { kind: 'text_node', nodeId: n.id };
    return (
      <div
        key={n.id}
        draggable
        onDragStart={(e) => setDragPayload(e, payload)}
        className="flex items-start gap-2 rounded-[10px] border border-transparent px-1.5 py-1.5 transition-colors hover:border-line hover:bg-control/60 cursor-grab"
        title="拖到 T1 字幕轨或点击 + 导入为字幕条（替换当前字幕，可撤销）"
      >
        <Captions className="mt-0.5 h-3.5 w-3.5 shrink-0 text-fg-muted" />
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1">
            <span className="truncate text-[12px] font-medium text-fg">{nodeLabel(canvasNodes, n, copy)}</span>
            {subLike && <Badge tone="accent">字幕</Badge>}
            {isSource && <Badge tone="ok">当前</Badge>}
          </div>
          <div className="line-clamp-2 text-[11px] leading-snug text-fg-faint">
            {isSrt ? `SRT · ${body.slice(0, 60)}` : body.slice(0, 60)}
          </div>
        </div>
        <IconButton
          size="xs"
          onClick={() => addAtPlayhead(payload)}
          title={
            isSrt
              ? '按 SRT 时间码导入为字幕条（替换当前字幕，可撤销）'
              : '按逐行台词导入为字幕条，每行对应一个镜头（替换当前字幕，可撤销）'
          }
          aria-label="导入为字幕"
        >
          <Plus className="h-3.5 w-3.5" />
        </IconButton>
      </div>
    );
  };

  const renderSfxRow = (it: SfxCatalogItem) => {
    const key = `sfx:${it.sfx_id}`;
    const playing = previewKey === key;
    const used = usedCounts.get(`sfx://${it.sfx_id}`) ?? 0;
    const payload: StudioDragPayload = { kind: 'builtin_sfx', item: it };
    return (
      <div
        key={it.sfx_id}
        draggable
        onDragStart={(e) => setDragPayload(e, payload)}
        className="flex items-center gap-2 rounded-[10px] border border-transparent px-1.5 py-1 transition-colors hover:border-line hover:bg-control/60 cursor-grab active:cursor-grabbing"
        title={`${it.title} · ${it.tags.join(' / ')}\n拖到 A2 音效轨（或 A3 作为铺底），点击 + 添加到播放头`}
      >
        <IconButton
          size="xs"
          active={playing}
          onClick={() => togglePreviewAudio(key, it.audio_url)}
          title={playing ? '停止试听' : '试听'}
          aria-label={playing ? '停止试听' : '试听'}
        >
          {playing ? <Pause className="h-3 w-3 fill-current" /> : <Play className="h-3 w-3 fill-current" />}
        </IconButton>
        <div className="min-w-0 flex-1">
          <div className="truncate text-[12px] font-medium text-fg">{it.title}</div>
          <div className="text-[11px] text-fg-faint tabular-nums">
            {SFX_CATEGORY_LABEL[it.category] ?? catalog?.category_labels?.[it.category] ?? it.category} · {formatSec(it.duration_sec)}
            {used > 0 && <span className="text-accent"> · 已用 {used}</span>}
          </div>
        </div>
        <IconButton size="xs" onClick={() => addAtPlayhead(payload)} title="添加到播放头位置" aria-label="添加音效">
          <Plus className="h-3.5 w-3.5" />
        </IconButton>
      </div>
    );
  };

  let body: React.ReactNode;
  if (tab === 'video') {
    const list = videoNodes.filter((n) => filterByTitle(n.data.title || ''));
    body = list.length ? list.map(renderVideoRow) : <EmptyHint text="暂无可用视频" />;
  } else if (tab === 'image') {
    const list = imageNodes.filter((n) => filterByTitle(n.data.title || ''));
    body = list.length ? (
      list.map(renderImageRow)
    ) : (
      <EmptyHint text="暂无可用图片" />
    );
  } else if (tab === 'audio') {
    const list = audioNodes.filter((n) => filterByTitle(n.data.title || ''));
    body = list.length ? list.map(renderAudioRow) : <EmptyHint text="暂无音频节点" />;
  } else if (tab === 'text') {
    const list = sortedTexts.filter((n) => filterByTitle(n.data.title || ''));
    body = list.length ? list.map(renderTextRow) : <EmptyHint text="暂无文本节点" />;
  } else {
    body = sfxError ? (
      <div className="space-y-2 px-2 py-6 text-center text-[12px] text-fg-faint">
        <div>{sfxError}</div>
        <Button size="sm" onClick={reloadSfx}>
          重试
        </Button>
      </div>
    ) : !catalog ? (
      <EmptyHint text="正在加载内置音效库…" />
    ) : sfxItems.length ? (
      sfxItems.map(renderSfxRow)
    ) : (
      <EmptyHint text="没有匹配的音效" />
    );
  }

  return (
    <aside className="flex min-h-0 w-full flex-col overflow-hidden rounded-[12px] border border-line bg-panel">
      <div className="grid shrink-0 grid-cols-5 gap-0.5 border-b border-line p-1">
        {TABS.map(({ id, label, title, Icon }) => (
          <button
            key={id}
            type="button"
            onClick={() => setTab(id)}
            title={title}
            aria-pressed={tab === id}
            className={`flex flex-col items-center gap-0.5 rounded-[8px] py-1.5 text-[11px] font-medium transition-colors cursor-pointer ${
              tab === id ? 'bg-accent-soft text-accent' : 'text-fg-muted hover:bg-hover hover:text-fg'
            }`}
          >
            <Icon className="h-3.5 w-3.5" />
            <span className="whitespace-nowrap">{label}</span>
          </button>
        ))}
      </div>

      <div className="shrink-0 space-y-1.5 p-2 pb-1">
        <div className="relative">
          <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-fg-faint" />
          <Input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索素材"
            className="h-7 pl-8 text-[12px]"
            aria-label="搜索素材"
          />
        </div>
        {tab === 'sfx' && catalog && catalog.categories.length > 0 && (
          <div className="flex flex-wrap gap-1">
            {['all', ...catalog.categories].map((c) => (
              <button
                key={c}
                type="button"
                onClick={() => setSfxCategory(c)}
                className={`rounded-full border px-2 py-0.5 text-[11px] transition-colors cursor-pointer ${
                  sfxCategory === c
                    ? 'border-accent/35 bg-accent-soft text-accent'
                    : 'border-line text-fg-muted hover:text-fg'
                }`}
              >
                {c === 'all' ? '全部' : (catalog.category_labels?.[c] ?? SFX_CATEGORY_LABEL[c] ?? c)}
              </button>
            ))}
          </div>
        )}
      </div>

      {videoPreview && tab === 'video' && (
        <div className="relative mx-2 mb-1 shrink-0 overflow-hidden rounded-[8px] border border-line bg-[#0b0c0f]">
          <video
            src={videoPreview.url}
            controls
            autoPlay
            playsInline
            onPlay={() => playback.pause()}
            className="aspect-video w-full object-contain"
          />
          <button
            type="button"
            onClick={() => setVideoPreview(null)}
            title="关闭预览"
            aria-label="关闭预览"
            className="absolute top-1 right-1 flex h-5 w-5 items-center justify-center rounded-full bg-black/70 text-white hover:bg-black cursor-pointer"
          >
            <X className="h-3 w-3" />
          </button>
        </div>
      )}

      {imagePreview && tab === 'image' && (
        <div className="relative mx-2 mb-1 shrink-0 overflow-hidden rounded-[8px] border border-line bg-[#0b0c0f]">
          <img
            src={imagePreview.url}
            alt={imagePreview.title || '图片预览'}
            className="aspect-video w-full object-contain"
          />
          <button
            type="button"
            onClick={() => setImagePreview(null)}
            title="关闭预览"
            aria-label="关闭预览"
            className="absolute top-1 right-1 flex h-5 w-5 items-center justify-center rounded-full bg-black/70 text-white hover:bg-black cursor-pointer"
          >
            <X className="h-3 w-3" />
          </button>
        </div>
      )}

      <div className="min-h-0 flex-1 space-y-0.5 overflow-y-auto px-1.5 pb-2">{body}</div>

      {tab === 'sfx' && (
        <div className="shrink-0 border-t border-line p-2">
          {aiOpen ? (
            <div className="space-y-1.5">
              <div className="flex items-center gap-1 text-[11px] font-medium text-fg-muted">
                <Wand2 className="h-3 w-3 text-accent" />
                <span>AI 生成音效</span>
                <HelpTip
                  label="预填到 Agent 输入框由 Seed Audio 1.5 生成（付费）；生成后从「画布音频」拖到 A2 轨"
                  ariaLabel="AI 生成音效流程说明"
                />
              </div>
              <textarea
                value={aiDesc}
                onChange={(e) => setAiDesc(e.target.value)}
                rows={2}
                maxLength={200}
                placeholder="描述想要的真实拟音，如：雨夜窗外的闷雷与雨声"
                className="w-full resize-none rounded-[8px] border border-line bg-control/65 px-2 py-1.5 text-[12px] text-fg outline-none focus:border-accent/65"
              />
              <div className="flex items-center gap-1.5 text-[11px] text-fg-muted">
                <span>时长</span>
                <input
                  type="number"
                  min={1}
                  max={30}
                  step={0.5}
                  value={aiDur}
                  onChange={(e) => setAiDur(Math.max(1, Math.min(30, Number(e.target.value) || 2)))}
                  className="h-6 w-14 rounded-[6px] border border-line bg-control px-1.5 text-[12px] text-fg outline-none"
                  aria-label="音效时长（秒）"
                />
                <span>秒</span>
                <div className="flex-1" />
                <Button size="sm" variant="ghost" onClick={() => setAiOpen(false)}>
                  取消
                </Button>
                <Button
                  size="sm"
                  variant="primary"
                  disabled={!canEdit || !aiDesc.trim()}
                  onClick={() => onRequestAiSfx(aiDesc.trim(), aiDur)}
                >
                  交给 Agent
                </Button>
              </div>
            </div>
          ) : (
            <Button
              size="sm"
              className="w-full"
              disabled={!canEdit}
              onClick={() => setAiOpen(true)}
              icon={<Wand2 className="h-3.5 w-3.5" />}
              title={canEdit ? '雨声、脚步、快门等真实拟音交给 AI 生成' : '只读画布无法发起生成'}
            >
              AI 生成音效
            </Button>
          )}
        </div>
      )}
    </aside>
  );
}

function EmptyHint({ text }: { text: string }) {
  return <div className="px-3 py-8 text-center text-[12px] leading-relaxed text-fg-faint">{text}</div>;
}
