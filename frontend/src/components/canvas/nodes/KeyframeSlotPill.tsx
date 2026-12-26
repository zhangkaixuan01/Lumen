import { Film, Plus, Sparkles, X, Zap } from 'lucide-react';
import { type VideoModelMeta } from '@/config/models';
import { LAYERS } from '@/lib/layers';
import { type FrameRefItem } from './videoNodeRules';

export function VideoModelIcon({ accent }: { accent: VideoModelMeta['accent'] }) {
  if (accent === 'flash' || accent === 'prime') {
    return <Zap className="h-3.5 w-3.5 shrink-0 text-warn" strokeWidth={1.75} />;
  }
  if (accent === 'classic' || accent === 'happywan') {
    return <Sparkles className="h-3.5 w-3.5 shrink-0 text-mod-video" strokeWidth={1.75} />;
  }
  return <Film className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.75} />;
}

export function KeyframeSlotPill({
  slotLabel,
  frame,
  onPick,
  onClear,
}: {
  slotLabel: '首帧' | '尾帧';
  frame: FrameRefItem | null;
  onPick: () => void;
  onClear: () => void;
}) {
  if (!frame) {
    return (
      <button
        type="button"
        onClick={onPick}
        title={`从画布选择图片作为${slotLabel}`}
        className="inline-flex h-7 items-center gap-1.5 rounded-[6px] border border-dashed border-line-strong bg-panel/75 px-2.5 text-[12px] font-medium text-fg-muted transition-colors hover:border-accent/50 hover:bg-panel hover:text-fg cursor-pointer"
      >
        <Plus className="h-3.5 w-3.5 shrink-0 text-fg-faint" strokeWidth={1.75} />
        <span>{slotLabel}</span>
      </button>
    );
  }

  return (
    <div className="group/kslot relative inline-flex h-7 items-center gap-1.5 rounded-[6px] border border-line bg-panel pr-1 pl-1 text-[12px]">
      <button
        type="button"
        onClick={onPick}
        title={`点击更换${slotLabel}（当前：@${frame.title}）`}
        className="inline-flex min-w-0 items-center gap-1.5 text-left cursor-pointer"
      >
        <span className="h-5 w-5 shrink-0 overflow-hidden rounded-[4px] border border-line bg-control">
          <img
            src={frame.url}
            alt={slotLabel}
            draggable={false}
            className="h-full w-full object-cover select-none"
          />
        </span>
        <span className="font-medium text-fg">{slotLabel}</span>
        {frame.title && frame.title !== slotLabel && (
          <span className="max-w-[72px] truncate text-[11px] text-fg-muted">
            {frame.title}
          </span>
        )}
      </button>

      <button
        type="button"
        title={`移除${slotLabel}`}
        onClick={(e) => {
          e.stopPropagation();
          onClear();
        }}
        className="flex h-5 w-5 shrink-0 items-center justify-center rounded-[4px] text-fg-faint transition-colors hover:bg-danger/15 hover:text-danger cursor-pointer"
      >
        <X className="h-3 w-3" strokeWidth={1.75} />
      </button>

      <div
        style={{ zIndex: LAYERS.INLINE_POPOVER }}
        className="pointer-events-none absolute bottom-full left-0 mb-2 translate-y-1 opacity-0 transition-[opacity,translate] duration-150 group-hover/kslot:translate-y-0 group-hover/kslot:opacity-100"
      >
        <div className="relative w-[184px] overflow-hidden rounded-[10px] border border-line-strong bg-elevated shadow-lm-md">
          <img
            src={frame.url}
            alt={frame.title}
            className="max-h-[132px] w-full object-cover"
          />
          <div className="border-t border-line bg-elevated px-2.5 py-1.5">
            <span className="block truncate text-[12px] font-medium text-fg">
              {slotLabel} · @{frame.title}
            </span>
          </div>
        </div>
      </div>
    </div>
  );
}
