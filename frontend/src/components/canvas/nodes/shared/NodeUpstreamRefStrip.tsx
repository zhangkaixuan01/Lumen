import { useMemo, useState } from 'react';
import { Plus, X } from 'lucide-react';
import {
  getModalityIcon,
  type UpstreamNodeRefItem,
} from '@/components/canvas/nodes/shared/nodeConstants';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { useCanvasStore } from '@/store/useCanvasStore';
import type { NodeModality } from '@/types/canvas';

const EMPTY_INDEX_BADGE_MODALITIES: readonly NodeModality[] = [];
const ALL_INDEX_BADGE_MODALITIES: readonly NodeModality[] = ['image', 'video', 'audio'];

const EDGE_SLOT_BADGE_LABELS: Record<string, string> = {
  first_frame: '首帧',
  last_frame: '尾帧',
  reference: '参考',
  audio_drive: '音驱',
  video_ref: '视频参考',
};

interface DecoratedUpstreamRefItem {
  item: UpstreamNodeRefItem;
  slotLabel?: string;
  indexBadge?: string;
  isPendingMedia?: boolean;
  isVisual: boolean;
}

export function NodeUpstreamRefStrip({
  upstreamRefs,
  onAddRefClick,
  addButtonTitle,
  countLabel,
  allowVideoThumb = false,
  emptyTextFallback = '已连接的画布参考节点',
  indexBadgeModalities = EMPTY_INDEX_BADGE_MODALITIES,
  showIndices = false,
  imageIndexPrefix = '@图片',
  explicitImageUrls,
  maxImages,
}: {
  upstreamRefs: UpstreamNodeRefItem[];
  onAddRefClick: () => void;
  addButtonTitle: string;
  countLabel?: string | null;
  allowVideoThumb?: boolean;
  emptyTextFallback?: string;
  indexBadgeModalities?: readonly NodeModality[];
  showIndices?: boolean;
  imageIndexPrefix?: string;
  explicitImageUrls?: readonly string[];
  maxImages?: number;
}) {
  const removeEdge = useCanvasStore((s) => s.removeEdge);
  const [hoveredEdgeId, setHoveredEdgeId] = useState<string | null>(null);

  const decoratedItems = useMemo<DecoratedUpstreamRefItem[]>(() => {
    const effectiveModalities =
      indexBadgeModalities.length > 0
        ? indexBadgeModalities
        : showIndices
          ? ALL_INDEX_BADGE_MODALITIES
          : EMPTY_INDEX_BADGE_MODALITIES;
    const allowedBadgeSet = new Set<NodeModality>(effectiveModalities);
    const explicitImageIndexByUrl = new Map<string, number>();
    if (explicitImageUrls && explicitImageUrls.length > 0) {
      for (const raw of explicitImageUrls) {
        const norm = typeof raw === 'string' ? raw.trim() : '';
        if (norm && !explicitImageIndexByUrl.has(norm)) {
          explicitImageIndexByUrl.set(norm, explicitImageIndexByUrl.size + 1);
        }
      }
    }
    const seenImageUrls = new Set<string>(explicitImageIndexByUrl.keys());
    const badgedExplicitUrls = new Set<string>();
    let imgIdx = explicitImageIndexByUrl.size;
    let vidIdx = 0;
    let audIdx = 0;
    return upstreamRefs.map((refItem) => {
      const slotLabel = refItem.slot ? EDGE_SLOT_BADGE_LABELS[refItem.slot] : undefined;
      const isKeyframeSlot = refItem.slot === 'first_frame' || refItem.slot === 'last_frame';
      const hasMediaUrl = Boolean(refItem.url && refItem.url.trim());
      let indexBadge: string | undefined;
      let isPendingMedia = false;
      if (!isKeyframeSlot && allowedBadgeSet.has(refItem.modality)) {
        if (hasMediaUrl) {
          if (refItem.modality === 'image') {
            const normUrl = refItem.url!.trim();
            const explicitPos = explicitImageIndexByUrl.get(normUrl);
            if (explicitPos !== undefined) {
              if (
                !badgedExplicitUrls.has(normUrl) &&
                (maxImages === undefined || explicitPos <= maxImages)
              ) {
                badgedExplicitUrls.add(normUrl);
                indexBadge = `${imageIndexPrefix}${explicitPos}`;
              }
            } else if (!seenImageUrls.has(normUrl)) {
              seenImageUrls.add(normUrl);
              if (maxImages === undefined || imgIdx < maxImages) {
                imgIdx += 1;
                indexBadge = `${imageIndexPrefix}${imgIdx}`;
              }
            }
          } else if (refItem.modality === 'video') {
            vidIdx += 1;
            indexBadge = `@视频${vidIdx}`;
          } else if (refItem.modality === 'audio') {
            audIdx += 1;
            indexBadge = `@音频${audIdx}`;
          }
        } else {
          isPendingMedia = true;
        }
      }
      const isVisual =
        (refItem.modality === 'image' || (allowVideoThumb && refItem.modality === 'video')) &&
        Boolean(refItem.thumb);
      return {
        item: refItem,
        slotLabel,
        indexBadge,
        isPendingMedia,
        isVisual,
      };
    });
  }, [
    upstreamRefs,
    allowVideoThumb,
    indexBadgeModalities,
    showIndices,
    imageIndexPrefix,
    explicitImageUrls,
    maxImages,
  ]);

  const hoveredDecorated = hoveredEdgeId
    ? (decoratedItems.find((d) => d.item.edgeId === hoveredEdgeId) ?? null)
    : null;

  return (
    <div className="relative mb-2">
      <div className="flex max-h-[84px] flex-wrap items-center gap-1.5 overflow-y-auto overscroll-contain pt-1.5 pr-1.5 [scrollbar-width:thin]">
        {decoratedItems.map(({ item: refItem, slotLabel, indexBadge, isPendingMedia, isVisual }) => {
          const isKeyframeSlot = refItem.slot === 'first_frame' || refItem.slot === 'last_frame';
          const primaryVisualBadge = isKeyframeSlot ? slotLabel : (indexBadge ?? slotLabel);
          const chipTitle = [
            indexBadge ?? (isPendingMedia ? '待生成' : undefined),
            `@${refItem.title}`,
            slotLabel && slotLabel !== primaryVisualBadge ? `(${slotLabel})` : '',
          ]
            .filter(Boolean)
            .join(' ');

          return (
            <div
              key={refItem.edgeId}
              title={chipTitle}
              onMouseEnter={() => setHoveredEdgeId(refItem.edgeId)}
              onMouseLeave={() =>
                setHoveredEdgeId((prev) => (prev === refItem.edgeId ? null : prev))
              }
              className="group/refthumb relative"
            >
              {isVisual ? (
                primaryVisualBadge ? (
                  <div className="inline-flex h-7 items-center gap-1 overflow-hidden rounded-[6px] border border-line bg-control pr-1.5">
                    <div className="h-full w-7 shrink-0 overflow-hidden bg-panel">
                      <MediaThumbPreview
                        url={refItem.thumb}
                        alt={refItem.title}
                        className="h-full w-full object-cover select-none"
                      />
                    </div>
                    <span
                      className={`shrink-0 text-[10px] leading-none font-medium text-accent select-none ${
                        indexBadge && !isKeyframeSlot ? 'font-mono font-semibold' : ''
                      }`}
                    >
                      {primaryVisualBadge}
                    </span>
                  </div>
                ) : (
                  <div className="flex h-7 w-7 items-center justify-center overflow-hidden rounded-[6px] border border-line bg-control">
                    <MediaThumbPreview
                      url={refItem.thumb}
                      alt={refItem.title}
                      className="h-full w-full object-cover select-none"
                    />
                  </div>
                )
              ) : (
                <div className="inline-flex h-7 max-w-[184px] items-center gap-1.5 rounded-[6px] border border-line bg-control px-2 text-[12px] text-fg">
                  {(() => {
                    const RefIcon = getModalityIcon(refItem.modality);
                    return (
                      <RefIcon
                        className="h-3.5 w-3.5 shrink-0 text-fg-muted"
                        strokeWidth={1.75}
                      />
                    );
                  })()}
                  {indexBadge ? (
                    <span className="shrink-0 rounded-[4px] border border-accent/25 bg-accent-soft px-1 py-0.5 font-mono text-[10px] leading-none font-semibold text-accent select-none">
                      {indexBadge}
                    </span>
                  ) : isPendingMedia ? (
                    <span className="shrink-0 rounded-[4px] border border-line bg-panel px-1 py-0.5 text-[10px] leading-none font-medium text-fg-faint select-none">
                      待生成
                    </span>
                  ) : null}
                  <span className="truncate">{refItem.title}</span>
                  {slotLabel && (!indexBadge || isKeyframeSlot) && (
                    <span className="shrink-0 rounded-[4px] border border-accent/25 bg-accent-soft px-1 py-0.5 text-[10px] leading-none font-medium text-accent select-none">
                      {slotLabel}
                    </span>
                  )}
                </div>
              )}

              <button
                type="button"
                title="移除该参考连接"
                onClick={(e) => {
                  e.stopPropagation();
                  setHoveredEdgeId(null);
                  removeEdge(refItem.edgeId);
                }}
                className="absolute -top-1.5 -right-1.5 z-20 flex h-4 w-4 items-center justify-center rounded-full border border-line-strong bg-elevated text-fg-muted opacity-0 shadow-lm-sm transition-opacity duration-150 group-hover/refthumb:opacity-100 hover:border-danger hover:bg-danger-fill hover:text-white cursor-pointer"
              >
                <X className="h-2.5 w-2.5" strokeWidth={2} />
              </button>
            </div>
          );
        })}

        <button
          type="button"
          onClick={onAddRefClick}
          title={addButtonTitle}
          className="flex h-7 w-7 items-center justify-center rounded-[6px] border border-line bg-control text-fg-muted transition-colors hover:border-line-strong hover:text-fg cursor-pointer"
        >
          <Plus className="h-3.5 w-3.5" strokeWidth={1.75} />
        </button>

        {countLabel && (
          <span className="ml-1 text-[12px] tabular-nums text-fg-faint select-none">
            {countLabel}
          </span>
        )}
      </div>

      {hoveredDecorated && (
        <div className="pointer-events-none absolute bottom-full left-0 z-50 mb-1.5">
          {hoveredDecorated.isVisual ? (
            <div className="relative w-[196px] overflow-hidden rounded-[10px] border border-line-strong bg-elevated shadow-lm-md">
              <MediaThumbPreview
                url={hoveredDecorated.item.thumb}
                alt={hoveredDecorated.item.title}
                className="max-h-[132px] w-full object-cover"
              />
              <div className="flex items-center justify-between gap-1.5 border-t border-line bg-elevated px-2.5 py-1.5">
                <span className="min-w-0 truncate text-[12px] font-medium text-fg">
                  @{hoveredDecorated.item.title}
                </span>
                <div className="flex shrink-0 items-center gap-1">
                  {hoveredDecorated.indexBadge && (
                    <span className="rounded-[4px] border border-accent/25 bg-accent-soft px-1 py-0.5 font-mono text-[10px] leading-none font-semibold text-accent">
                      {hoveredDecorated.indexBadge}
                    </span>
                  )}
                  {hoveredDecorated.slotLabel && (
                    <span className="rounded-[4px] border border-line bg-control px-1 py-0.5 text-[10px] leading-none font-medium text-fg-muted">
                      {hoveredDecorated.slotLabel}
                    </span>
                  )}
                </div>
              </div>
            </div>
          ) : (
            (() => {
              const RIcon = getModalityIcon(hoveredDecorated.item.modality);
              return (
                <div className="w-[204px] rounded-[10px] border border-line-strong bg-elevated p-2.5 shadow-lm-md">
                  <div className="mb-1 flex items-center justify-between gap-1.5 text-[12px] font-semibold text-fg">
                    <div className="flex min-w-0 items-center gap-1.5">
                      <RIcon className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
                      <span className="truncate">@{hoveredDecorated.item.title}</span>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      {hoveredDecorated.indexBadge ? (
                        <span className="rounded-[4px] border border-accent/25 bg-accent-soft px-1 py-0.5 font-mono text-[10px] leading-none font-semibold text-accent">
                          {hoveredDecorated.indexBadge}
                        </span>
                      ) : hoveredDecorated.isPendingMedia ? (
                        <span className="rounded-[4px] border border-line bg-panel px-1 py-0.5 text-[10px] leading-none font-medium text-fg-faint">
                          待生成
                        </span>
                      ) : null}
                      {hoveredDecorated.slotLabel && (
                        <span className="rounded-[4px] border border-line bg-control px-1 py-0.5 text-[10px] leading-none font-medium text-fg-muted">
                          {hoveredDecorated.slotLabel}
                        </span>
                      )}
                    </div>
                  </div>
                  <p className="line-clamp-3 text-[11px] leading-relaxed text-fg-muted">
                    {hoveredDecorated.item.textPreview?.trim() || emptyTextFallback}
                  </p>
                </div>
              );
            })()
          )}
        </div>
      )}
    </div>
  );
}
