import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ChevronDown,
  ChevronUp,
  Clapperboard,
  Crosshair,
  Download,
  Eye,
  Image as ImageIcon,
  Loader2,
  Music,
  Play,
  Sparkles,
} from 'lucide-react';
import { downloadBatchZipApi, downloadMediaFile } from '@/api';
import { getModalityIcon } from '@/components/chat/chatHelpers';
import { useAudioPlaybackStore } from '@/store/useAudioPlaybackStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type {
  AgentClientAction,
  LumenMediaNode,
  LumenNode,
  NodeModality,
} from '@/types/canvas';

const MODALITY_LABELS: Record<NodeModality, string> = {
  image: '图片',
  video: '视频',
  audio: '音频',
  text: '文本',
};

const MODALITY_DEFAULT_EXT: Record<NodeModality, string> = {
  video: '.mp4',
  image: '.png',
  audio: '.wav',
  text: '.txt',
};

function inferDeliverableExtension(nd: LumenMediaNode): string {
  const mime = (nd.data.output?.mime_type || '').trim().toLowerCase();
  if (mime.includes('mp4')) return '.mp4';
  if (mime.includes('webm')) return '.webm';
  if (mime.includes('quicktime')) return '.mov';
  if (mime.includes('png')) return '.png';
  if (mime.includes('jpeg') || mime.includes('jpg')) return '.jpg';
  if (mime.includes('webp')) return '.webp';
  if (mime.includes('wav')) return '.wav';
  if (mime.includes('mpeg') || mime.includes('mp3')) return '.mp3';
  if (mime.includes('ogg')) return '.ogg';

  const url = (nd.data.output?.url || '').trim();
  if (url) {
    const cleanPath = url.split(/[?#]/)[0] || '';
    const m = cleanPath.match(/(\.[a-z0-9]{2,5})$/i);
    if (m?.[1]) return m[1].toLowerCase();
  }
  return MODALITY_DEFAULT_EXT[nd.data.modality] ?? '.bin';
}

function buildDeliverableFilename(nd: LumenMediaNode): string {
  const ext = inferDeliverableExtension(nd);
  const safeBase = (nd.data.title || 'lumen_deliverable')
    .replace(/[\\/:*?"<>|]+/g, '_')
    .trim()
    .slice(0, 64) || 'lumen_deliverable';
  return safeBase.toLowerCase().endsWith(ext) ? safeBase : `${safeBase}${ext}`;
}

const VIDEO_EXT_RE = /\.(mp4|mov|webm|m4v)(\?|$)/i;
const PORTRAIT_RATIOS = new Set(['9:16', '3:4', '2:3', '4:5']);

function isPortraitRatioToken(raw: unknown): boolean | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.toLowerCase() === 'auto' || trimmed.toLowerCase() === 'adaptive') {
    return null;
  }
  if (PORTRAIT_RATIOS.has(trimmed)) return true;
  const m = trimmed.match(/^(\d+(?:\.\d+)?)\s*[:/x×*]\s*(\d+(?:\.\d+)?)$/i);
  if (!m) return null;
  const w = Number(m[1]);
  const h = Number(m[2]);
  if (w > 0 && h > 0) return h > w;
  return null;
}

function getNodeTimelineSpecObject(nd: LumenMediaNode): Record<string, unknown> | null {
  const checkNode = (candidate: LumenMediaNode): Record<string, unknown> | null => {
    const outRec = candidate.data.output as Record<string, unknown> | undefined;
    const raw =
      candidate.data.timelineSpec ||
      candidate.data.params?.timeline_spec ||
      outRec?.timeline_spec;
    return raw && typeof raw === 'object' && !Array.isArray(raw)
      ? (raw as Record<string, unknown>)
      : null;
  };
  const direct = checkNode(nd);
  if (direct) return direct;
  const live = useCanvasStore
    .getState()
    .nodes.find((n): n is LumenMediaNode => n.id === nd.id && n.type === 'mediaNode');
  return live ? checkNode(live) : null;
}

function hasDeliverableTimelineSpec(nd: LumenMediaNode): boolean {
  if (nd.data.modality !== 'video') return false;
  return Boolean(getNodeTimelineSpecObject(nd));
}

function inferStaticPortraitDeliverable(nd: LumenMediaNode): boolean {
  if (nd.data.modality !== 'image' && nd.data.modality !== 'video') return false;
  const outW = nd.data.output?.width;
  const outH = nd.data.output?.height;
  if (typeof outW === 'number' && typeof outH === 'number' && outW > 0 && outH > 0) {
    return outH > outW;
  }
  const tlSpec = getNodeTimelineSpecObject(nd);
  const ratioCandidates = [
    nd.data.output?.ratio,
    nd.data.params?.ratio,
    nd.data.params?.aspect_ratio,
    tlSpec?.canvas_ratio,
  ];
  for (const cand of ratioCandidates) {
    const parsed = isPortraitRatioToken(cand);
    if (parsed !== null) return parsed;
  }
  if (typeof nd.data.params?.size === 'string') {
    const sizeParsed = isPortraitRatioToken(nd.data.params.size);
    if (sizeParsed !== null) return sizeParsed;
  }
  return false;
}

function DeliverableVisualPreview({
  node,
  previewUrl,
  videoPoster,
  isSingle,
  onClick,
}: {
  node: LumenMediaNode;
  previewUrl: string;
  videoPoster?: string;
  isSingle: boolean;
  onClick: () => void;
}) {
  const modality = node.data.modality;
  const ModIcon = getModalityIcon(modality);
  const [posterFailed, setPosterFailed] = useState(false);
  const [imgFailed, setImgFailed] = useState(false);
  const [intrinsicPortrait, setIntrinsicPortrait] = useState<boolean | null>(null);

  useEffect(() => {
    setPosterFailed(false);
    setImgFailed(false);
    setIntrinsicPortrait(null);
  }, [previewUrl, videoPoster]);

  const staticPortrait = inferStaticPortraitDeliverable(node);
  const isPortrait = intrinsicPortrait ?? staticPortrait;
  const isVideo = modality === 'video' || (Boolean(previewUrl) && VIDEO_EXT_RE.test(previewUrl));
  const hasDistinctPoster = Boolean(
    videoPoster &&
      videoPoster !== previewUrl &&
      !VIDEO_EXT_RE.test(videoPoster) &&
      !posterFailed,
  );
  const ambientBackdropUrl =
    isPortrait && !imgFailed
      ? isVideo
        ? hasDistinctPoster
          ? videoPoster
          : undefined
        : previewUrl
      : undefined;

  const containerHeightCls = isPortrait
    ? isSingle
      ? 'h-64 max-h-72'
      : 'h-52 max-h-64'
    : isSingle
      ? 'h-44'
      : 'h-28';

  const mediaFitCls = isPortrait
    ? 'relative z-[1] mx-auto h-full w-auto max-w-full object-contain shadow-lm-md transition-transform duration-200 group-hover/deliv:scale-[1.015]'
    : 'h-full w-full object-cover transition-transform duration-200 group-hover/deliv:scale-[1.025]';

  return (
    <div
      onClick={onClick}
      className={`relative overflow-hidden cursor-pointer ${
        isPortrait
          ? 'flex items-center justify-center bg-neutral-950 [color-scheme:dark]'
          : 'bg-canvas'
      } ${containerHeightCls}`}
    >
      {isPortrait && (
        <>
          {ambientBackdropUrl ? (
            <img
              src={ambientBackdropUrl}
              alt=""
              aria-hidden="true"
              draggable={false}
              className="pointer-events-none absolute inset-0 h-full w-full scale-110 object-cover opacity-35 blur-xl saturate-125"
            />
          ) : (
            <div className="pointer-events-none absolute inset-0 bg-[radial-gradient(circle_at_center,rgba(255,255,255,0.09)_0%,rgba(10,12,18,0.96)_76%)]" />
          )}
          <div className="pointer-events-none absolute inset-0 bg-black/35" />
        </>
      )}

      {isVideo ? (
        hasDistinctPoster && videoPoster ? (
          <img
            src={videoPoster}
            alt={node.data.title}
            draggable={false}
            onLoad={(e) => {
              const { naturalWidth, naturalHeight } = e.currentTarget;
              if (naturalWidth > 0 && naturalHeight > 0) {
                setIntrinsicPortrait(naturalHeight > naturalWidth);
              }
            }}
            onError={() => setPosterFailed(true)}
            className={mediaFitCls}
          />
        ) : (
          <video
            src={previewUrl}
            muted
            playsInline
            preload="metadata"
            onLoadedMetadata={(e) => {
              const el = e.currentTarget;
              if (el.videoWidth > 0 && el.videoHeight > 0) {
                setIntrinsicPortrait(el.videoHeight > el.videoWidth);
              }
              if (el.currentTime === 0) {
                try {
                  el.currentTime = 0.001;
                } catch {
                  // ignore
                }
              }
            }}
            className={mediaFitCls}
          />
        )
      ) : !previewUrl || imgFailed ? (
        <div
          role="img"
          aria-label={node.data.title || '图像缩略图'}
          className="relative z-[1] flex h-full w-full items-center justify-center bg-control/60 text-fg-faint"
        >
          <ImageIcon className="h-4 w-4 shrink-0 text-fg-faint" />
        </div>
      ) : (
        <img
          src={previewUrl}
          alt={node.data.title}
          draggable={false}
          onLoad={(e) => {
            const { naturalWidth, naturalHeight } = e.currentTarget;
            if (naturalWidth > 0 && naturalHeight > 0) {
              setIntrinsicPortrait(naturalHeight > naturalWidth);
            }
          }}
          onError={() => setImgFailed(true)}
          className={mediaFitCls}
        />
      )}

      {modality === 'video' && (
        <span className="pointer-events-none absolute right-2 bottom-2 z-[2] flex h-6 w-6 items-center justify-center rounded-full bg-black/65 text-white backdrop-blur-xs">
          <Play className="h-3 w-3 fill-current" />
        </span>
      )}

      {/* Modality Badge */}
      <span className="pointer-events-none absolute top-2 left-2 z-[2] inline-flex items-center gap-1.5 rounded-[6px] border border-white/12 bg-black/65 px-2 py-0.5 text-[11px] font-medium text-white backdrop-blur-xs">
        <ModIcon className="h-3 w-3 shrink-0 opacity-85" strokeWidth={1.75} />
        <span>{MODALITY_LABELS[modality] ?? '节点'}</span>
      </span>
    </div>
  );
}

export interface DeliverablesShowcaseCardProps {
  action: AgentClientAction;
  nodesById: Map<string, LumenNode>;
  onFocusNode: (nodeId: string) => void;
  onPreviewNode: (nodeId: string) => void;
}

export const DeliverablesShowcaseCard = memo(function DeliverablesShowcaseCard({
  action,
  nodesById,
  onFocusNode,
  onPreviewNode,
}: DeliverablesShowcaseCardProps) {
  const [downloading, setDownloading] = useState(false);
  const [downloadingNodeId, setDownloadingNodeId] = useState<string | null>(null);
  const [expandedAll, setExpandedAll] = useState(false);

  const deliverableNodes = useMemo(() => {
    const list: LumenMediaNode[] = [];
    const seen = new Set<string>();
    const collectNode = (nid: string) => {
      if (!nid || seen.has(nid)) return;
      seen.add(nid);
      const nd = nodesById.get(nid);
      if (!nd) return;
      if (nd.type === 'mediaNode') {
        list.push(nd);
      } else if (nd.type === 'groupNode') {
        for (const memberId of nd.data.memberNodeIds ?? []) {
          collectNode(memberId);
        }
      }
    };
    for (const nid of action.nodeIds ?? []) {
      collectNode(nid);
    }
    return list;
  }, [action.nodeIds, nodesById]);

  const targetNodeIds = useMemo(() => {
    const ids = new Set<string>();
    for (const nd of deliverableNodes) ids.add(nd.id);
    return ids;
  }, [deliverableNodes]);

  const lastSigCacheRef = useRef<{
    ver: number;
    ids: Set<string>;
    sig: string;
  }>({ ver: -1, ids: targetNodeIds, sig: '' });

  const liveTextSig = useCanvasStore(
    useCallback(
      (s) => {
        if (targetNodeIds.size === 0) return '';
        const cache = lastSigCacheRef.current;
        if (cache.ver === s.graphMetaVersion && cache.ids === targetNodeIds) {
          return cache.sig;
        }
        let sig = '';
        for (const n of s.nodes) {
          if (n.type === 'mediaNode' && targetNodeIds.has(n.id)) {
            sig += `${n.id}:${n.data.output?.text ?? ''}\0${n.data.prompt ?? ''}|`;
          }
        }
        lastSigCacheRef.current = { ver: s.graphMetaVersion, ids: targetNodeIds, sig };
        return sig;
      },
      [targetNodeIds],
    ),
  );

  const liveTextById = useMemo(() => {
    void liveTextSig;
    const map = new Map<string, { text: string; prompt: string }>();
    if (targetNodeIds.size === 0) return map;
    for (const n of useCanvasStore.getState().nodes) {
      if (n.type === 'mediaNode' && targetNodeIds.has(n.id)) {
        map.set(n.id, {
          text: String(n.data.output?.text ?? ''),
          prompt: String(n.data.prompt ?? ''),
        });
      }
    }
    return map;
  }, [liveTextSig, targetNodeIds]);

  if (deliverableNodes.length === 0) return null;

  const downloadableNodes = deliverableNodes.filter((nd) => Boolean(nd.data.output?.url));
  const downloadableNodeIds = downloadableNodes.map((nd) => nd.id);
  const isSingleDownloadable = downloadableNodes.length === 1;

  const playableDeliverableIds = deliverableNodes
    .filter(
      (nd) =>
        (nd.data.modality === 'image' || nd.data.modality === 'video') &&
        Boolean(nd.data.output?.url || nd.data.output?.thumbnail_url),
    )
    .map((nd) => nd.id);

  const primaryTimelineNode =
    deliverableNodes.find((nd) => hasDeliverableTimelineSpec(nd)) ?? null;

  const visibleNodes = expandedAll ? deliverableNodes : deliverableNodes.slice(0, 8);

  const handleDownloadSingle = async (nd: LumenMediaNode) => {
    const url = nd.data.output?.url || '';
    if (!url || downloadingNodeId === nd.id) return;
    setDownloadingNodeId(nd.id);
    const showToast = useRuntimeStore.getState().showToast;
    try {
      await downloadMediaFile(url, buildDeliverableFilename(nd), {
        assetId: nd.data.output?.asset_id,
      });
      showToast(`已开始下载「${nd.data.title}」`, 'success');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '下载成片失败', 'warning');
    } finally {
      setDownloadingNodeId((cur) => (cur === nd.id ? null : cur));
    }
  };

  const handleDownloadAll = async () => {
    if (downloading || downloadableNodes.length === 0) return;
    setDownloading(true);
    const showToast = useRuntimeStore.getState().showToast;
    try {
      if (downloadableNodes.length === 1) {
        const only = downloadableNodes[0];
        await downloadMediaFile(only.data.output!.url!, buildDeliverableFilename(only), {
          assetId: only.data.output?.asset_id,
        });
        showToast(`已开始下载「${only.data.title}」`, 'success');
      } else {
        await downloadBatchZipApi({ node_ids: downloadableNodeIds });
        showToast('已开始打包下载成片素材', 'success');
      }
    } catch (err) {
      showToast(
        err instanceof Error ? err.message : isSingleDownloadable ? '下载成片失败' : '打包下载失败',
        'warning',
      );
    } finally {
      setDownloading(false);
    }
  };

  return (
    <div className="rounded-[12px] border border-line bg-panel p-3 shadow-lm-sm">
      {/* Header */}
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-[6px] bg-ok/12 text-ok">
            <Sparkles className="h-3.5 w-3.5" strokeWidth={1.75} />
          </span>
          <span className="truncate text-[13px] font-semibold text-fg">
            {action.label && action.label !== '查看节点预览' ? action.label : '本轮成片交付'}
          </span>
          <span className="shrink-0 rounded-[6px] border border-line bg-control px-1.5 py-0.5 font-mono text-[11px] leading-none font-medium text-fg-muted tabular-nums">
            {deliverableNodes.length} 项
          </span>
        </div>

        {(Boolean(primaryTimelineNode) ||
          playableDeliverableIds.length >= 2 ||
          downloadableNodeIds.length > 0) && (
          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            {primaryTimelineNode && (
              <button
                type="button"
                title={`在时间轴剪辑台中打开「${primaryTimelineNode.data.title}」进行精修`}
                onClick={() =>
                  useRuntimeStore.getState().openStoryboardPlayer({
                    timelineNodeId: primaryTimelineNode.id,
                  })
                }
                className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-[8px] border border-accent/35 bg-accent-soft px-2.5 text-[12px] font-medium text-accent transition-colors hover:border-accent/55 hover:bg-accent/18 cursor-pointer"
              >
                <Clapperboard className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                <span>打开剪辑台</span>
              </button>
            )}
            {playableDeliverableIds.length >= 2 && (
              <button
                type="button"
                onClick={() =>
                  useRuntimeStore.getState().openStoryboardPlayer(playableDeliverableIds)
                }
                className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover cursor-pointer"
              >
                <Clapperboard className="h-3.5 w-3.5 opacity-85" strokeWidth={1.75} />
                <span>连播预览</span>
              </button>
            )}
            {downloadableNodes.length > 0 && (
              <button
                type="button"
                disabled={downloading}
                onClick={() => void handleDownloadAll()}
                className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-[8px] border border-line bg-control px-2.5 text-[12px] font-medium text-fg transition-colors hover:border-line-strong hover:bg-hover disabled:opacity-50 cursor-pointer"
              >
                {downloading ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Download className="h-3.5 w-3.5 opacity-85" strokeWidth={1.75} />
                )}
                <span>{isSingleDownloadable ? '下载成片' : '一键打包下载'}</span>
              </button>
            )}
          </div>
        )}
      </div>

      {/* Container-Responsive Showcase Grid */}
      <div
        className={`grid gap-2.5 ${
          deliverableNodes.length === 1
            ? 'grid-cols-1'
            : 'grid-cols-1 @[360px]/copilot:grid-cols-2'
        }`}
      >
        {visibleNodes.map((nd) => {
          const modality = nd.data.modality;
          const ModIcon = getModalityIcon(modality);
          const mediaUrl = nd.data.output?.url || '';
          const rawThumb = nd.data.output?.thumbnail_url || '';
          const previewUrl =
            modality === 'video' ? mediaUrl || rawThumb : rawThumb || mediaUrl;
          const videoPoster =
            modality === 'video' && rawThumb && rawThumb !== mediaUrl ? rawThumb : undefined;
          const liveInfo = liveTextById.get(nd.id);
          const textExcerpt = (
            liveInfo ? liveInfo.text || liveInfo.prompt : nd.data.output?.text || nd.data.prompt || ''
          ).trim();
          const isSingleDeliverable = deliverableNodes.length === 1;
          const isItemTimelineNode = hasDeliverableTimelineSpec(nd);

          return (
            <div
              key={nd.id}
              className="group/deliv flex flex-col overflow-hidden rounded-[8px] border border-line bg-elevated transition-colors hover:border-line-strong"
            >
              {/* Visual Preview Area */}
              {(modality === 'image' || modality === 'video') && previewUrl ? (
                <DeliverableVisualPreview
                  node={nd}
                  previewUrl={previewUrl}
                  videoPoster={videoPoster}
                  isSingle={isSingleDeliverable}
                  onClick={() => onPreviewNode(nd.id)}
                />
              ) : (
                <div
                  onClick={() => onPreviewNode(nd.id)}
                  className={`relative overflow-hidden bg-canvas cursor-pointer ${
                    isSingleDeliverable ? 'h-44' : 'h-28'
                  }`}
                >
                  {modality === 'audio' ? (
                    <div
                      onClick={(e) => e.stopPropagation()}
                      className="flex h-full w-full flex-col items-center justify-center gap-2 px-3"
                    >
                      <Music className="h-5 w-5 text-mod-audio" strokeWidth={1.75} />
                      {mediaUrl ? (
                        <audio
                          controls
                          preload="metadata"
                          src={mediaUrl}
                          onPlay={() => useAudioPlaybackStore.getState().stop()}
                          className="h-7 w-full max-w-[220px]"
                        />
                      ) : (
                        <span className="text-[11px] text-fg-faint">音频节点</span>
                      )}
                    </div>
                  ) : (
                    <div className="flex h-full w-full items-start overflow-hidden p-3 pt-8">
                      <p className="line-clamp-4 text-[12px] leading-relaxed text-fg-muted">
                        {textExcerpt || '文本成片内容'}
                      </p>
                    </div>
                  )}

                  {/* Modality Badge */}
                  <span className="pointer-events-none absolute top-2 left-2 inline-flex items-center gap-1.5 rounded-[6px] border border-white/12 bg-black/65 px-2 py-0.5 text-[11px] font-medium text-white backdrop-blur-xs">
                    <ModIcon className="h-3 w-3 shrink-0 opacity-85" strokeWidth={1.75} />
                    <span>{MODALITY_LABELS[modality] ?? '节点'}</span>
                  </span>
                </div>
              )}

              {/* Footer Title + Actions */}
              <div className="flex items-center justify-between gap-1.5 px-2.5 py-2">
                <span
                  title={nd.data.title}
                  className="min-w-0 flex-1 truncate text-[12px] font-medium text-fg"
                >
                  {nd.data.title}
                </span>

                <div className="flex shrink-0 items-center gap-1">
                  {!isSingleDeliverable && isItemTimelineNode && (
                    <button
                      type="button"
                      title={`时间轴精修：${nd.data.title}`}
                      aria-label={`打开剪辑台 ${nd.data.title}`}
                      onClick={() =>
                        useRuntimeStore.getState().openStoryboardPlayer({
                          timelineNodeId: nd.id,
                        })
                      }
                      className="inline-flex h-6 w-6 items-center justify-center rounded-full border border-accent/35 bg-accent-soft text-accent shadow-2xs transition-colors hover:border-accent/55 hover:bg-accent/18 cursor-pointer"
                    >
                      <Clapperboard className="h-3 w-3" strokeWidth={1.75} />
                    </button>
                  )}
                  {mediaUrl && (
                    <button
                      type="button"
                      title={`下载：${nd.data.title}`}
                      aria-label={`下载 ${nd.data.title}`}
                      disabled={downloadingNodeId === nd.id}
                      onClick={() => void handleDownloadSingle(nd)}
                      className="inline-flex h-6 w-6 items-center justify-center rounded-full border border-line bg-panel text-fg-muted shadow-2xs transition-colors hover:border-line-strong hover:text-fg disabled:opacity-50 cursor-pointer"
                    >
                      {downloadingNodeId === nd.id ? (
                        <Loader2 className="h-3 w-3 animate-spin" />
                      ) : (
                        <Download className="h-3 w-3" strokeWidth={1.75} />
                      )}
                    </button>
                  )}
                  <button
                    type="button"
                    title="在画布中定位该节点"
                    onClick={() => onFocusNode(nd.id)}
                    className="inline-flex items-center gap-1 rounded-full border border-line bg-panel px-2.5 py-1 text-[11px] font-medium text-fg-muted shadow-2xs transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
                  >
                    <Crosshair className="h-3 w-3" strokeWidth={1.75} />
                    <span>定位</span>
                  </button>
                  <button
                    type="button"
                    title="全屏预览该成片"
                    onClick={() => onPreviewNode(nd.id)}
                    className="lm-press inline-flex items-center gap-1 rounded-full bg-cta px-2.5 py-1 text-[11px] font-medium text-cta-fg shadow-lm-cta transition-colors hover:bg-cta-hover cursor-pointer"
                  >
                    <Eye className="h-3 w-3" strokeWidth={1.75} />
                    <span>预览</span>
                  </button>
                </div>
              </div>
            </div>
          );
        })}
      </div>

      {deliverableNodes.length > 8 && (
        <button
          type="button"
          onClick={() => setExpandedAll((v) => !v)}
          className="mt-2.5 flex h-7 w-full items-center justify-center gap-1 rounded-[8px] border border-line bg-control text-[12px] font-medium text-fg-muted transition-colors hover:border-line-strong hover:bg-hover hover:text-fg cursor-pointer"
        >
          {expandedAll ? (
            <>
              <ChevronUp className="h-3.5 w-3.5" strokeWidth={1.75} />
              <span>收起</span>
            </>
          ) : (
            <>
              <ChevronDown className="h-3.5 w-3.5" strokeWidth={1.75} />
              <span>展开全部 ({deliverableNodes.length})</span>
            </>
          )}
        </button>
      )}
    </div>
  );
});
