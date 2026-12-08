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
    'lm-press bg-cta text-cta-fg hover:bg-cta-hover border-transparent shadow-lm-cta font-medium',
  secondary:
    'lm-press bg-panel text-fg border-line-strong/85 shadow-lm-sm hover:border-fg/20 hover:bg-control/75 font-medium',
  ghost:
    'bg-transparent text-fg-muted border-transparent hover:bg-hover hover:text-fg font-medium',
  danger:
    'lm-press bg-danger hover:opacity-92 text-white border-transparent shadow-lm-sm font-medium',
};

const SIZE_CLS: Record<ButtonSize, string> = {
  sm: 'h-7 px-3 text-[12px] gap-1.5 rounded-full',
  md: 'h-8 px-4 text-[13px] gap-1.5 rounded-full',
  lg: 'h-10 px-5 text-[14px] gap-2 rounded-full',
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
      className={`relative inline-flex shrink-0 items-center justify-center border whitespace-nowrap select-none cursor-pointer disabled:pointer-events-none disabled:opacity-45 ${VARIANT_CLS[variant]} ${SIZE_CLS[size]} ${className}`}
      {...rest}
    >
      {loading && (
        <span className="absolute inset-0 flex items-center justify-center">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
        </span>
      )}
      <span className={`inline-flex items-center gap-1.5 ${loading ? 'opacity-0' : ''}`}>
        {icon}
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
