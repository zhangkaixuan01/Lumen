import {
  type CSSProperties,
  forwardRef,
  type HTMLAttributes,
  type KeyboardEvent,
  type InputHTMLAttributes,
  type ReactNode,
  type TextareaHTMLAttributes,
  useState,
} from 'react';
import { Check } from 'lucide-react';
import { getAvatarInitials, getAvatarStyle } from '@/lib/avatar';

/* ---------- Input ---------- */
export interface InputProps extends InputHTMLAttributes<HTMLInputElement> {
  invalid?: boolean;
}

export const Input = forwardRef<HTMLInputElement, InputProps>(function Input(
  { invalid = false, className = '', ...rest },
  ref,
) {
  return (
    <input
      ref={ref}
      className={`lm-input h-[36px] w-full rounded-[10px] border bg-control px-3 text-body text-fg outline-none transition-[border-color,background-color,box-shadow] duration-150 placeholder:text-fg-faint disabled:opacity-50 ${
        invalid
          ? 'border-danger focus:border-danger focus:ring-3 focus:ring-danger/20'
          : 'border-line focus:border-accent/65 focus:bg-panel focus:ring-3 focus:ring-accent-ring'
      } ${className}`}
      {...rest}
    />
  );
});

/* ---------- Textarea ---------- */
export interface TextareaProps extends TextareaHTMLAttributes<HTMLTextAreaElement> {
  invalid?: boolean;
}

export const Textarea = forwardRef<HTMLTextAreaElement, TextareaProps>(function Textarea(
  { invalid = false, className = '', ...rest },
  ref,
) {
  return (
    <textarea
      ref={ref}
      className={`lm-input w-full rounded-[12px] border bg-control px-3.5 py-2.5 text-body leading-relaxed text-fg outline-none transition-[border-color,background-color,box-shadow] duration-150 placeholder:text-fg-faint disabled:opacity-50 ${
        invalid
          ? 'border-danger focus:border-danger focus:ring-3 focus:ring-danger/20'
          : 'border-line focus:border-accent/65 focus:bg-panel focus:ring-3 focus:ring-accent-ring'
      } ${className}`}
      {...rest}
    />
  );
});

/* ---------- Switch ---------- */
export interface SwitchProps {
  checked: boolean;
  onChange: (next: boolean) => void;
  disabled?: boolean;
  size?: 'sm' | 'md';
  ariaLabel?: string;
}

export function Switch({
  checked,
  onChange,
  disabled = false,
  size = 'md',
  ariaLabel,
}: SwitchProps) {
  const trackCls = size === 'sm' ? 'h-[18px] w-[32px]' : 'h-[20px] w-[36px]';
  const thumbCls =
    size === 'sm'
      ? `h-[14px] w-[14px] ${checked ? 'translate-x-[15px]' : 'translate-x-[1px]'}`
      : `h-[16px] w-[16px] ${checked ? 'translate-x-[17px]' : 'translate-x-[1px]'}`;

  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={ariaLabel}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={`relative inline-flex shrink-0 items-center rounded-full border transition-colors duration-150 cursor-pointer disabled:pointer-events-none disabled:opacity-45 ${trackCls} ${
        checked ? 'border-transparent bg-accent' : 'border-line-strong bg-control'
      }`}
    >
      <span
        className={`inline-block rounded-full shadow-2xs transition-transform duration-150 ${thumbCls} ${
          checked ? 'bg-accent-fg' : 'bg-fg-muted'
        }`}
      />
    </button>
  );
}

/* ---------- Checkbox ---------- */
export interface CheckboxProps {
  'aria-label'?: string;
  checked: boolean;
  onChange: (next: boolean) => void;
  disabled?: boolean;
  label?: ReactNode;
}

export function Checkbox({ checked, onChange, disabled = false, label, 'aria-label': ariaLabel }: CheckboxProps) {
  return (
    <button
      type="button"
      role="checkbox"
      aria-label={ariaLabel}
      aria-checked={checked}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className="inline-flex items-center gap-2 text-left text-[13px] text-fg select-none cursor-pointer disabled:pointer-events-none disabled:opacity-45"
    >
      <span
        className={`flex h-4 w-4 shrink-0 items-center justify-center rounded-[5px] border transition-colors ${
          checked
            ? 'border-accent bg-accent text-accent-fg'
            : 'border-line-strong bg-control hover:border-fg-muted'
        }`}
      >
        {checked && <Check className="h-3 w-3 stroke-[2.5]" />}
      </span>
      {label && <span>{label}</span>}
    </button>
  );
}

/* ---------- Slider ---------- */
export interface SliderProps {
  value: number;
  min: number;
  max: number;
  step?: number;
  onChange: (next: number) => void;
  disabled?: boolean;
  className?: string;
  ariaLabel?: string;
}

export function Slider({
  value,
  min,
  max,
  step = 1,
  onChange,
  disabled = false,
  className = '',
  ariaLabel,
}: SliderProps) {
  const pct = max > min ? Math.min(100, Math.max(0, ((value - min) / (max - min)) * 100)) : 0;
  const thumbStop = `calc(7px + (100% - 14px) * ${pct / 100})`;
  return (
    <input
      type="range"
      min={min}
      max={max}
      step={step}
      value={value}
      disabled={disabled}
      aria-label={ariaLabel}
      onChange={(e) => onChange(Number(e.target.value))}
      style={{
        background: `linear-gradient(to right, var(--lm-accent) 0%, var(--lm-accent) ${thumbStop}, var(--lm-bg-control) ${thumbStop}, var(--lm-bg-control) 100%)`,
      }}
      className={`lm-slider h-1.5 w-full appearance-none rounded-full accent-[var(--lm-accent)] cursor-pointer disabled:cursor-not-allowed disabled:opacity-45 ${className}`}
    />
  );
}

/* ---------- SegmentedControl ---------- */
export interface SegmentedOption<T extends string> {
  value: T;
  label: ReactNode;
  icon?: ReactNode;
  disabled?: boolean;
  title?: string;
}

// Manual activation for pages (switching may save a draft), automatic for radio choices.
export function navigateSegments(event: KeyboardEvent<HTMLDivElement>) {
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey ||
      event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
  const group = event.currentTarget;
  const radio = group.getAttribute('role') === 'radiogroup';
  const buttons = Array.from(group.querySelectorAll<HTMLButtonElement>(':scope > button:enabled'));
  const index = buttons.findIndex(button => button === event.target);
  if (index < 0) return;
  const { key } = event;
  let next = index;
  if (key === 'Home') next = 0;
  else if (key === 'End') next = buttons.length - 1;
  else if (key === 'ArrowRight' || (radio && key === 'ArrowDown')) next++;
  else if (key === 'ArrowLeft' || (radio && key === 'ArrowUp')) next--;
  else return;
  event.preventDefault();
  event.stopPropagation();
  const target = buttons[(next + buttons.length) % buttons.length];
  target.focus({ preventScroll: true });
  target.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
  if (radio && target.getAttribute('aria-checked') !== 'true') target.click();
}

export interface SegmentedControlProps<T extends string> {
  ariaLabel: string;
  panelId?: string;
  kind?: 'tabs' | 'radio';
  options: readonly SegmentedOption<T>[];
  value: T;
  onChange: (next: T) => void;
  size?: 'sm' | 'md';
  fullWidth?: boolean;
  className?: string;
}

export function SegmentedControl<T extends string>({
  options,
  ariaLabel,
  panelId,
  kind = 'tabs',
  value,
  onChange,
  size = 'md',
  fullWidth = false,
  className = '',
}: SegmentedControlProps<T>) {
  const radio = kind === 'radio';
  // While previewing a tab, keep the group's only Tab stop on the focused button.
  // Once focus leaves, re-entry goes to the selected tab without activating the preview.
  const [focusedTab, setFocusedTab] = useState<T | null>(null);
  const tabStop = options.find(opt => opt.value === (focusedTab ?? value) && !opt.disabled)
    ?? options.find(opt => opt.value === value && !opt.disabled)
    ?? options.find(opt => !opt.disabled);
  const itemH = size === 'sm' ? 'px-3 text-caption' : 'min-h-[32px] px-3.5 text-label';
  return (
    <div
      role={radio ? 'radiogroup' : 'tablist'}
      aria-label={ariaLabel}
      onBlur={radio ? undefined : e => {
        if (!e.currentTarget.contains(e.relatedTarget)) setFocusedTab(null);
      }}
      onKeyDown={navigateSegments}
      className={`${
        fullWidth ? 'flex w-full' : 'inline-flex'
      } lm-segments ${className}`}
    >
      {options.map((opt) => {
        const active = opt.value === value;
        const isDisabled = Boolean(opt.disabled);
        return (
          <button
            key={opt.value}
            type="button"
            role={radio ? 'radio' : 'tab'}
            id={panelId ? panelId + '-' + opt.value : undefined}
            aria-controls={panelId}
            aria-selected={radio ? undefined : active}
            aria-checked={radio ? active : undefined}
            tabIndex={opt === tabStop ? 0 : -1}
            onFocus={radio ? undefined : () => setFocusedTab(opt.value)}
            disabled={isDisabled}
            title={opt.title}
            onClick={() => {
              if (!isDisabled) onChange(opt.value);
            }}
            className={`inline-flex shrink-0 items-center justify-center gap-1.5 font-medium whitespace-nowrap ${itemH} ${
              fullWidth ? 'flex-1' : ''
            } ${
              isDisabled
                ? 'cursor-not-allowed opacity-45 text-fg-faint'
                : active
                  ? 'cursor-pointer text-fg'
                  : 'cursor-pointer text-fg-muted hover:text-fg'
            }`}
          >
            {opt.icon}
            <span>{opt.label}</span>
          </button>
        );
      })}
    </div>
  );
}

/* ---------- Kbd, Badge, Chip, Avatar, Skeleton, EmptyState ---------- */
export function Kbd({ children, className = '' }: { children: ReactNode; className?: string }) {
  return (
    <kbd
      className={`inline-flex items-center justify-center rounded-[5px] border border-line bg-control px-1.5 py-0.5 font-mono text-[11px] leading-none font-medium text-fg-faint tabular-nums ${className}`}
    >
      {children}
    </kbd>
  );
}

export function Badge({
  tone = 'neutral',
  children,
  className = '',
}: {
  tone?: 'neutral' | 'accent' | 'ok' | 'warn' | 'danger' | 'info';
  children: ReactNode;
  className?: string;
}) {
  const toneCls: Record<string, string> = {
    neutral: 'bg-control text-fg-muted border-line',
    accent: 'bg-accent-soft text-accent border-accent/25',
    ok: 'bg-ok/12 text-ok border-ok/25',
    warn: 'bg-warn/12 text-warn border-warn/25',
    danger: 'bg-danger/12 text-danger border-danger/25',
    info: 'bg-info/12 text-info border-info/25',
  };
  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] leading-none font-medium whitespace-nowrap tabular-nums ${toneCls[tone]} ${className}`}
    >
      {children}
    </span>
  );
}

export function Chip({
  active = false,
  className = '',
  children,
  ...rest
}: HTMLAttributes<HTMLButtonElement> & { active?: boolean; disabled?: boolean }) {
  return (
    <button
      type="button"
      className={`inline-flex h-[27px] items-center gap-1.5 rounded-full border px-3 text-[12px] font-medium whitespace-nowrap transition-all duration-150 cursor-pointer disabled:pointer-events-none disabled:opacity-45 ${
        active
          ? 'border-accent/35 bg-accent-soft text-accent'
          : 'border-line bg-panel/85 text-fg-muted shadow-2xs hover:border-line-strong hover:bg-panel hover:text-fg'
      } ${className}`}
      {...rest}
    >
      {children}
    </button>
  );
}

export function Avatar({
  src,
  name,
  seed,
  size = 28,
  maxChars = 1,
  className = '',
  style,
}: {
  src?: string | null;
  name?: string | null;
  seed?: string | null;
  size?: number;
  maxChars?: number;
  className?: string;
  style?: CSSProperties;
}) {
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  const cleanSrc = src?.trim() || '';
  const showImage = Boolean(cleanSrc) && failedSrc !== cleanSrc;

  if (showImage) {
    return (
      <span
        style={{
          width: size,
          height: size,
          ...style,
        }}
        className={`inline-flex shrink-0 items-center justify-center overflow-hidden rounded-full bg-control select-none ${className}`}
      >
        <img
          src={cleanSrc}
          alt={name || 'Avatar'}
          onError={() => setFailedSrc(cleanSrc)}
          draggable={false}
          className="h-full w-full object-cover"
        />
      </span>
    );
  }

  return (
    <span
      style={{
        ...getAvatarStyle(seed || name),
        width: size,
        height: size,
        fontSize: Math.max(10, Math.round(size * 0.42)),
        ...style,
      }}
      className={`inline-flex shrink-0 items-center justify-center rounded-full font-semibold text-white select-none ${className}`}
    >
      {getAvatarInitials(name, maxChars)}
    </span>
  );
}

export function Skeleton({ className = '' }: { className?: string }) {
  return <div className={`animate-pulse rounded-[8px] bg-control ${className}`} />;
}

export function EmptyState({
  icon,
  title,
  description,
  action,
  className = '',
}: {
  icon?: ReactNode;
  title: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
  className?: string;
}) {
  return (
    <div className={`flex flex-col items-center justify-center px-6 py-12 text-center ${className}`}>
      {icon && (
        <div className="mb-3 flex h-10 w-10 items-center justify-center rounded-[14px] border border-line bg-panel text-fg-muted shadow-lm-sm">
          {icon}
        </div>
      )}
      <div className="text-[14px] font-medium text-fg">{title}</div>
      {description && <div className="mt-1 max-w-sm text-[12px] text-fg-faint">{description}</div>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}
