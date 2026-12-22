import { Loader2, type LucideIcon } from 'lucide-react';
import type { ButtonHTMLAttributes, Ref } from 'react';
import { slug } from './testid';

export interface ButtonProps {
  /**
   * `danger` is an outline: destructive actions must not compete with the
   * brand's primary fill. `danger-solid` is only for the confirming button
   * inside a destructive dialog, where it is that dialog's main action.
   */
  variant?: 'primary' | 'secondary' | 'ghost' | 'danger' | 'danger-solid';
  size?: 'sm' | 'md' | 'lg';
  label: string;
  icon?: LucideIcon;
  iconPosition?: 'left' | 'right';
  loading?: boolean;
  disabled?: boolean;
  type?: 'button' | 'submit';
  testId?: string;
  /** A native tooltip, for the buttons whose label is shorter than the promise. */
  title?: string;
  /** The key that does the same, drawn on the button. */
  hint?: string;
  onClick?: () => void;
  /** Radix triggers (`asChild`) hand down a ref and their own handlers. */
  ref?: Ref<HTMLButtonElement>;
}

/**
 * The primary action control. Always a real <button>: a div with onClick
 * is a lint failure in this tree, because it costs keyboard users the
 * control entirely.
 */
export function Button({
  variant = 'secondary',
  size = 'md',
  label,
  icon: Icon,
  iconPosition = 'left',
  loading = false,
  disabled = false,
  type = 'button',
  testId,
  title,
  hint,
  onClick,
  ref,
  ...rest
}: ButtonProps & Omit<ButtonHTMLAttributes<HTMLButtonElement>, keyof ButtonProps>) {
  const iconSize = size === 'lg' ? 18 : 16;
  const glyph = loading ? (
    <Loader2 className="fs-btn__spinner" size={iconSize} aria-hidden="true" />
  ) : Icon ? (
    <Icon size={iconSize} aria-hidden="true" />
  ) : null;

  return (
    <button
      {...rest}
      ref={ref}
      type={type}
      className="fs-btn"
      data-variant={variant}
      data-size={size}
      data-testid={testId ?? `btn-${slug(label)}`}
      disabled={disabled || loading}
      aria-busy={loading || undefined}
      title={title}
      aria-keyshortcuts={hint}
      onClick={onClick}
    >
      {iconPosition === 'left' && glyph}
      <span>{label}</span>
      {iconPosition === 'right' && glyph}
      {hint && <kbd className="fs-btn__key" aria-hidden="true">{hint}</kbd>}
    </button>
  );
}
