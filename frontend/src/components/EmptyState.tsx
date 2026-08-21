import type { ReactNode } from 'react';

interface EmptyStateProps {
  title: string;
  description?: string;
  /** Optional call to action, e.g. an "Add vehicle" button. */
  action?: ReactNode;
  /** Set for failures, which get error styling and an assertive live region. */
  variant?: 'empty' | 'error';
  onRetry?: () => void;
}

/**
 * Single component for the "no rows" and "request failed" states so that every
 * data view has something to render other than blank space.
 */
export function EmptyState({
  title,
  description,
  action,
  variant = 'empty',
  onRetry,
}: EmptyStateProps): JSX.Element {
  const isError = variant === 'error';
  return (
    <div
      className={isError ? 'empty-state empty-state-error' : 'empty-state'}
      role={isError ? 'alert' : undefined}
    >
      <p className="empty-state-title">{title}</p>
      {description ? <p className="empty-state-description">{description}</p> : null}
      <div className="empty-state-actions">
        {onRetry ? (
          <button type="button" className="btn btn-secondary" onClick={onRetry}>
            Try again
          </button>
        ) : null}
        {action}
      </div>
    </div>
  );
}

export default EmptyState;
