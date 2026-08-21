import type { WsStatus } from '../types';

interface ConnectionIndicatorProps {
  status: WsStatus;
  attempt?: number;
  onReconnect?: () => void;
}

const STATUS_LABELS: Record<WsStatus, string> = {
  connecting: 'Connecting',
  open: 'Live',
  reconnecting: 'Reconnecting',
  closed: 'Offline',
};

const STATUS_TONES: Record<WsStatus, string> = {
  connecting: 'warning',
  open: 'success',
  reconnecting: 'warning',
  closed: 'danger',
};

/**
 * Surfaces WS health. Without this a stalled socket is indistinguishable from
 * a fleet that simply is not moving, which is the difference between "nothing
 * is happening" and "you are looking at stale data".
 */
export function ConnectionIndicator({
  status,
  attempt = 0,
  onReconnect,
}: ConnectionIndicatorProps): JSX.Element {
  const showRetry = onReconnect !== undefined && status === 'closed';

  return (
    <div className="connection-indicator">
      <span
        className={'connection-dot connection-' + STATUS_TONES[status]}
        aria-hidden="true"
      />
      <span className="connection-label" role="status" aria-live="polite">
        {STATUS_LABELS[status]}
        {status === 'reconnecting' && attempt > 0 ? ' (attempt ' + attempt + ')' : ''}
      </span>
      {showRetry ? (
        <button type="button" className="btn btn-link" onClick={onReconnect}>
          Reconnect
        </button>
      ) : null}
    </div>
  );
}

export default ConnectionIndicator;
