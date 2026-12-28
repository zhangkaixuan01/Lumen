import type { ReactNode } from 'react';
import { Tag } from 'lucide-react';
import { PIN_SWATCHES } from '@/components/canvas/nodes/shared/nodeConstants';
import type { PinColor } from '@/types/canvas';

export function TopBarIconBtn({
  label,
  description,
  active = false,
  hideTooltip = false,
  onClick,
  children,
}: {
  label: string;
  description?: string;
  active?: boolean;
  hideTooltip?: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <div className="group/tip relative flex items-center justify-center">
      <button
        type="button"
        aria-label={label}
        aria-description={description}
        onClick={(e) => {
          e.stopPropagation();
          onClick();
        }}
        className={`flex h-7 w-7 items-center justify-center rounded-[7px] transition-colors cursor-pointer ${
          active
            ? 'bg-accent-soft text-accent'
            : 'text-fg-muted hover:bg-control hover:text-fg'
        }`}
      >
        {children}
      </button>
      {!hideTooltip && (
        <div className="pointer-events-none absolute bottom-full left-1/2 z-50 mb-2 -translate-x-1/2 whitespace-nowrap rounded-[6px] border border-line-strong bg-elevated px-2 py-1 text-[11px] font-medium text-fg opacity-0 shadow-lm-md transition-opacity duration-150 group-hover/tip:opacity-100 group-focus-within/tip:opacity-100">
          {label}{description && ` · ${description}`}
        </div>
      )}
    </div>
  );
}

export function MiniRatioFrame({
  iconW,
  iconH,
  active = false,
}: {
  iconW: number;
  iconH: number;
  active?: boolean;
}) {
  return (
    <span className="flex h-4 w-4 shrink-0 items-center justify-center">
      <span
        style={{ width: iconW, height: iconH }}
        className={`rounded-[3px] border-[1.5px] transition-colors ${
          active ? 'border-accent' : 'border-fg-faint'
        }`}
      />
    </span>
  );
}

export function NodePinColorMenu({
  pinColors,
  pinMenuOpen,
  onToggleMenu,
  onToggleColor,
  onClearColors,
}: {
  pinColors: Exclude<PinColor, null>[];
  pinMenuOpen: boolean;
  onToggleMenu: () => void;
  onToggleColor: (color: Exclude<PinColor, null>) => void;
  onClearColors: () => void;
}) {
  return (
    <div data-lumen-popover="pin" className="relative flex items-center">
      <TopBarIconBtn
        label="标记颜色"
        active={pinMenuOpen}
        hideTooltip={pinMenuOpen}
        onClick={onToggleMenu}
      >
        <div className="relative flex items-center justify-center">
          <Tag className="h-3.5 w-3.5" strokeWidth={1.75} />
          {pinColors.length > 0 && (
            <span
              className={`absolute -top-0.5 -right-0.5 h-1.5 w-1.5 rounded-full ring-1 ring-elevated ${
                PIN_SWATCHES.find((s) => s.color === pinColors[0])?.cls ?? 'bg-emerald-500'
              }`}
            />
          )}
        </div>
      </TopBarIconBtn>

      {pinMenuOpen && (
        <div className="absolute bottom-full left-1/2 z-50 mb-2 -translate-x-1/2">
          <div className="lumen-anim-popover-up flex items-center gap-1.5 rounded-[8px] border border-line-strong bg-elevated px-2.5 py-1.5 shadow-lm-md">
            {PIN_SWATCHES.map((sw) => (
              <button
                key={sw.color}
                type="button"
                title={sw.label}
                onClick={(e) => {
                  e.stopPropagation();
                  onToggleColor(sw.color);
                }}
                className={`h-4 w-4 rounded-full transition-transform hover:scale-110 ${sw.cls} ${
                  pinColors.includes(sw.color)
                    ? 'ring-2 ring-fg ring-offset-1 ring-offset-elevated'
                    : 'opacity-75 hover:opacity-100'
                } cursor-pointer`}
              />
            ))}
            {pinColors.length > 0 && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  onClearColors();
                }}
                className="ml-0.5 rounded-[6px] px-1.5 py-0.5 text-[11px] text-fg-muted hover:bg-control hover:text-fg cursor-pointer"
              >
                清除
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
