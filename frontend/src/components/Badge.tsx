import type { ReactNode } from 'react';

export type BadgeTone =
  | 'neutral'
  | 'success'
  | 'warning'
  | 'danger'
  | 'info'
  | 'muted';

interface BadgeProps {
  children: ReactNode;
  tone?: BadgeTone;
  /** Small colour dot, used by presence badges. */
  dotColor?: string;
  title?: string;
}

export function Badge({
  children,
  tone = 'neutral',
  dotColor,
  title,
}: BadgeProps): JSX.Element {
  return (
    <span className={'badge badge-' + tone} title={title}>
      {dotColor ? (
        <span
          className="badge-dot"
          style={{ backgroundColor: dotColor }}
          aria-hidden="true"
        />
      ) : null}
      {children}
    </span>
  );
}

export default Badge;
