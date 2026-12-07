import { Plus, X } from 'lucide-react';
import {
  MODALITY_DOT_COLORS,
  MODALITY_ICONS,
  type UpstreamNodeRefItem,
} from '@/components/canvas/nodes/shared/nodeConstants';
import { MediaThumbPreview } from '@/components/common/MediaThumbPreview';
import { useCanvasStore } from '@/store/useCanvasStore';

const EDGE_SLOT_BADGE_LABELS: Record<string, string> = {
  first_frame: '首帧',
  last_frame: '尾帧',
  reference: '参考',
  audio_drive: '音驱',
  video_ref: '视频参考',
};

export function NodeUpstreamRefStrip({
  upstreamRefs,
  onAddRefClick,
  addButtonTitle,
  countLabel,
  allowVideoThumb = false,
  emptyTextFallback = '已连接的画布参考节点',
}: {
  upstreamRefs: UpstreamNodeRefItem[];
  onAddRefClick: () => void;
  addButtonTitle: string;
  countLabel?: string | null;
  allowVideoThumb?: boolean;
  emptyTextFallback?: string;
}) {
  const removeEdge = useCanvasStore((s) => s.removeEdge);

  return (
    <div className="mb-2 flex flex-wrap items-center gap-1.5">
      {upstreamRefs.map((refItem) => {
        const RIcon = MODALITY_ICONS[refItem.modality];
        const isVisual =
          (refItem.modality === 'image' || (allowVideoThumb && refItem.modality === 'video')) &&
          Boolean(refItem.thumb);
        const slotLabel = refItem.slot ? EDGE_SLOT_BADGE_LABELS[refItem.slot] : undefined;
        return (
          <div key={refItem.edgeId} className="group/refthumb relative">
            {isVisual ? (
              slotLabel ? (
                <div className="inline-flex h-7 items-center gap-1 overflow-hidden rounded-[6px] border border-line bg-control pr-1.5">
                  <div className="h-full w-7 shrink-0 overflow-hidden bg-panel">
                    <MediaThumbPreview
                      url={refItem.thumb}
                      alt={refItem.title}
                      className="h-full w-full object-cover select-none"
                    />
                  </div>
                  <span className="shrink-0 text-[10px] leading-none font-medium text-accent select-none">
                    {slotLabel}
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
              <div className="inline-flex h-7 max-w-[164px] items-center gap-1.5 rounded-[6px] border border-line bg-control px-2 text-[12px] text-fg">
                <span
                  style={{ backgroundColor: MODALITY_DOT_COLORS[refItem.modality] }}
                  className="h-1.5 w-1.5 shrink-0 rounded-full"
                />
                <span className="truncate">{refItem.title}</span>
                {slotLabel && (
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
                removeEdge(refItem.edgeId);
              }}
              className="absolute -top-1.5 -right-1.5 z-20 flex h-4 w-4 items-center justify-center rounded-full border border-line-strong bg-elevated text-fg-muted opacity-0 shadow-lm-sm transition-opacity duration-150 group-hover/refthumb:opacity-100 hover:border-danger hover:bg-danger hover:text-white cursor-pointer"
            >
              <X className="h-2.5 w-2.5" strokeWidth={2} />
            </button>

            <div className="pointer-events-none absolute bottom-full left-0 z-50 mb-2 translate-y-1 opacity-0 transition-[opacity,translate] duration-150 group-hover/refthumb:translate-y-0 group-hover/refthumb:opacity-100">
              {isVisual ? (
                <div className="relative w-[184px] overflow-hidden rounded-[10px] border border-line-strong bg-elevated shadow-lm-md">
                  <MediaThumbPreview
                    url={refItem.thumb}
                    alt={refItem.title}
                    className="max-h-[132px] w-full object-cover"
                  />
                  <div className="flex items-center justify-between gap-1.5 border-t border-line bg-elevated px-2.5 py-1.5">
                    <span className="min-w-0 truncate text-[12px] font-medium text-fg">
                      @{refItem.title}
                    </span>
                    {slotLabel && (
                      <span className="shrink-0 rounded-[4px] border border-accent/25 bg-accent-soft px-1 py-0.5 text-[10px] leading-none font-medium text-accent">
                        {slotLabel}
                      </span>
                    )}
                  </div>
                </div>
              ) : (
                <div className="w-[188px] rounded-[10px] border border-line-strong bg-elevated p-2.5 shadow-lm-md">
                  <div className="mb-1 flex items-center justify-between gap-1.5 text-[12px] font-semibold text-fg">
                    <div className="flex min-w-0 items-center gap-1.5">
                      <RIcon className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
                      <span className="truncate">@{refItem.title}</span>
                    </div>
                    {slotLabel && (
                      <span className="shrink-0 rounded-[4px] border border-accent/25 bg-accent-soft px-1 py-0.5 text-[10px] leading-none font-medium text-accent">
                        {slotLabel}
                      </span>
                    )}
                  </div>
                  <p className="line-clamp-3 text-[11px] leading-relaxed text-fg-muted">
                    {refItem.textPreview?.trim() || emptyTextFallback}
                  </p>
                </div>
              )}
            </div>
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
  );
}
