import { type ButtonHTMLAttributes, forwardRef, type ReactNode } from 'react';
import { Loader2 } from 'lucide-react';

export type ButtonVariant = 'primary' | 'secondary' | 'ghost' | 'danger';
export type ButtonSize = 'sm' | 'md' | 'lg';

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  loading?: boolean;
  icon?: ReactNode;
}

const VARIANT_CLS: Record<ButtonVariant, string> = {
  primary:
    'lm-press bg-cta text-cta-fg hover:bg-cta-hover border-transparent shadow-lm-cta font-semibold',
  secondary:
    'lm-press bg-panel text-fg border-line-strong/85 shadow-lm-sm hover:border-fg/20 hover:bg-control/75 font-medium',
  ghost:
    'bg-transparent text-fg-muted border-transparent hover:bg-hover hover:text-fg font-medium',
  danger:
    'lm-press bg-danger-fill hover:bg-danger-fill-hover text-white border-transparent shadow-lm-sm font-medium',
};

const SIZE_CLS: Record<ButtonSize, string> = {
  sm: 'min-h-[30px] px-3 text-caption gap-1.5 rounded-[9px]',
  md: 'min-h-[36px] px-4 text-label gap-1.5 rounded-[11px]',
  lg: 'min-h-[40px] px-5 text-body gap-2 rounded-[12px]',
};

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  {
    variant = 'secondary',
    size = 'md',
    loading = false,
    icon,
    disabled,
    className = '',
    children,
    type = 'button',
    ...rest
  },
  ref,
) {
  const isDisabled = Boolean(disabled || loading);
  return (
    <button
      ref={ref}
      type={type}
      disabled={isDisabled}
      className={`lm-action relative inline-flex shrink-0 items-center justify-center border select-none cursor-pointer disabled:pointer-events-none ${loading ? 'disabled:opacity-85' : 'disabled:opacity-45'} ${VARIANT_CLS[variant]} ${SIZE_CLS[size]} ${className}`}
      {...rest}
    >
      <span className="inline-flex items-center gap-1.5">
        {loading ? <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" /> : icon}
        {children}
      </span>
    </button>
  );
});

export interface IconButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  active?: boolean;
  size?: 'xs' | 'sm' | 'md';
  tone?: 'default' | 'danger';
}

const ICON_SIZE_CLS: Record<'xs' | 'sm' | 'md', string> = {
  xs: 'h-6 w-6 rounded-full',
  sm: 'h-7 w-7 rounded-full',
  md: 'h-8 w-8 rounded-full',
};

export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { active = false, size = 'sm', tone = 'default', className = '', type = 'button', children, ...rest },
  ref,
) {
  const stateCls =
    tone === 'danger'
      ? 'text-fg-muted hover:bg-danger/12 hover:text-danger'
      : active
        ? 'bg-accent-soft text-accent'
        : 'text-fg-muted hover:bg-hover hover:text-fg';

  return (
    <button
      ref={ref}
      type={type}
      className={`inline-flex shrink-0 items-center justify-center select-none cursor-pointer disabled:pointer-events-none disabled:opacity-40 ${ICON_SIZE_CLS[size]} ${stateCls} ${className}`}
      {...rest}
    >
      {children}
    </button>
  );
});
