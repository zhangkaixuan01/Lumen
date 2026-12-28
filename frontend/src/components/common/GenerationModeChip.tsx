import { useCopy } from '@/lib/localeText';
import { useEffect, useRef } from 'react';
import { Check, ChevronDown, FastForward, Hand, ShieldCheck } from 'lucide-react';
import {
  DEFAULT_GENERATION_MODE,
  GENERATION_MODE_OPTIONS,
} from '@/config/agentPreferences';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import {
  resolveEffectiveGenerationMode,
  switchGenerationMode,
} from '@/lib/generationModeSync';
import { LAYERS } from '@/lib/layers';
import { useAuthStore } from '@/store/useAuthStore';
import { useCanvasStore } from '@/store/useCanvasStore';
import { usePreferencesStore } from '@/store/usePreferencesStore';
import type { GenerationAutonomy } from '@/types/canvas';

interface GenerationModeChipProps {
  open: boolean;
  onToggle: () => void;
  onClose: () => void;
  compact?: boolean;
  variant?: 'drawer' | 'floating';
  disabled?: boolean;
}

export function GenerationModeChip({
  open,
  onToggle,
  onClose,
  compact = false,
  variant = 'drawer',
  disabled = false,
}: GenerationModeChipProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const canvasGenMode = useCanvasStore((s) => s.canvasSettings.generation_mode);
  const updateCanvasSettings = useCanvasStore((s) => s.updateCanvasSettings);
  const user = useAuthStore((s) => s.user);
  const prefGenMode = usePreferencesStore((s) => s.generationMode);

  const copy = useCopy();
  const currentMode: GenerationAutonomy = resolveEffectiveGenerationMode(
    canvasGenMode,
    user?.preferences?.generation_mode,
    prefGenMode,
  );
  const activeOpt =
    GENERATION_MODE_OPTIONS.find((o) => o.id === currentMode) ?? GENERATION_MODE_OPTIONS[0];

  useEscapeLayer(open, onClose, LAYERS.INLINE_POPOVER);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: PointerEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        onClose();
      }
    };
    window.addEventListener('pointerdown', onPointerDown, true);
    return () => window.removeEventListener('pointerdown', onPointerDown, true);
  }, [open, onClose]);

  const handleSelect = async (mode: GenerationAutonomy) => {
    onClose();
    if (mode === currentMode) return;
    await switchGenerationMode(mode, {
      syncCanvasFn: updateCanvasSettings,
      prevMode: currentMode,
      getFallbackMode: () =>
        resolveEffectiveGenerationMode(
          useCanvasStore.getState().canvasSettings.generation_mode,
          useAuthStore.getState().user?.preferences?.generation_mode,
          DEFAULT_GENERATION_MODE,
        ),
    });
  };

  const renderIcon = (mode: GenerationAutonomy, sizeClass: string) => {
    if (mode === 'manual') {
      return <Hand className={`${sizeClass} shrink-0 text-fg-muted`} strokeWidth={1.75} />;
    }
    if (mode === 'auto') {
      return <FastForward className={`${sizeClass} shrink-0 text-warn`} strokeWidth={1.75} />;
    }
    return <ShieldCheck className={`${sizeClass} shrink-0 text-accent`} strokeWidth={1.75} />;
  };

  const heightCls = variant === 'floating' ? 'h-7' : 'h-[26px]';
  const colorCls =
    currentMode === 'auto'
      ? 'border-warn/35 bg-warn/10 text-warn hover:bg-warn/16'
      : 'border-line bg-control/75 text-fg-muted hover:border-line-strong hover:bg-panel hover:text-fg';

  return (
    <div ref={containerRef} className="relative shrink-0">
      {open && (
        <div
          role="listbox"
          style={{ zIndex: LAYERS.INLINE_POPOVER }}
          className={`lumen-anim-popover-up-left absolute bottom-full mb-2 w-48 max-w-[calc(100vw-24px)] rounded-[12px] border border-line-strong bg-elevated p-1 text-[12px] text-fg shadow-lm-lg ${
            variant === 'drawer' ? 'left-1/2 -translate-x-1/2' : 'left-0'
          }`}
        >
          {GENERATION_MODE_OPTIONS.map((opt) => {
            const isSelected = opt.id === currentMode;
            return (
              <button
                key={opt.id}
                type="button"
                role="option"
                aria-selected={isSelected}
                title={copy(opt.desc,opt.descTw,opt.descEn)}
                onClick={() => void handleSelect(opt.id)}
                className={`flex w-full items-center justify-between gap-2 rounded-[8px] px-2.5 py-1.5 text-left transition-colors cursor-pointer ${
                  isSelected
                    ? 'bg-control font-semibold text-fg'
                    : 'font-medium text-fg-muted hover:bg-hover hover:text-fg'
                }`}
              >
                <span className="inline-flex min-w-0 items-center gap-1.5 truncate">
                  {renderIcon(opt.id, 'h-3.5 w-3.5')}
                  <span className="truncate">{copy(opt.label,opt.labelTw,opt.labelEn)}</span>
                </span>
                {isSelected && (
                  <Check className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={2} />
                )}
              </button>
            );
          })}
        </div>
      )}

      <button
        type="button"
        disabled={disabled}
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={onToggle}
        title={`${copy('画布生成方式','畫布生成方式','Canvas generation')} · ${copy(activeOpt.label,activeOpt.labelTw,activeOpt.labelEn)} · ${copy(activeOpt.desc,activeOpt.descTw,activeOpt.descEn)}`}
        className={`inline-flex ${heightCls} shrink-0 items-center whitespace-nowrap rounded-full border text-[12px] font-medium transition-colors cursor-pointer disabled:opacity-50 ${
          compact
            ? 'w-[26px] justify-center px-0'
            : variant === 'drawer'
              ? 'gap-1 px-2'
              : 'gap-1 px-2.5'
        } ${colorCls}`}
      >
        {renderIcon(currentMode, variant === 'floating' ? 'h-3 w-3' : 'h-3.5 w-3.5')}
        {!compact && <span>{copy(activeOpt.shortLabel,activeOpt.shortLabelTw,activeOpt.shortLabelEn)}</span>}
        {!compact && variant === 'floating' && (
          <ChevronDown className="h-3 w-3 opacity-70" />
        )}
      </button>
    </div>
  );
}
