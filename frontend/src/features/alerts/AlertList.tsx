import { Link } from 'react-router-dom';
import Badge, { type BadgeTone } from '../../components/Badge';
import Spinner from '../../components/Spinner';
import EmptyState from '../../components/EmptyState';
import { formatDateTime, humanizeEnum } from '../../services/format';
import type { Alert, AlertSeverity, DeliveryStatus } from '../../types/api';

const SEVERITY_TONES: Record<AlertSeverity, BadgeTone> = {
  INFO: 'info',
  WARNING: 'warning',
  CRITICAL: 'danger',
};

const DELIVERY_TONES: Record<DeliveryStatus, BadgeTone> = {
  PENDING: 'warning',
  NOT_APPLICABLE: 'muted',
  SENT: 'success',
  FAILED: 'danger',
  SUPPRESSED: 'muted',
};

interface AlertListProps {
  alerts: Alert[];
  isLoading: boolean;
  isError: boolean;
  errorText?: string;
  onRetry?: () => void;
  /** Hides delivery chips on the compact dashboard feed. */
  compact?: boolean;
}

export function AlertList({
  alerts,
  isLoading,
  isError,
  errorText,
  onRetry,
  compact = false,
}: AlertListProps): JSX.Element {
  if (isLoading) return <Spinner block label="Loading alerts" />;

  if (isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load alerts"
        description={errorText}
        onRetry={onRetry}
      />
    );
  }

  if (alerts.length === 0) {
    return (
      <EmptyState
        title="No alerts"
        description="Route deviations and offline vehicles will show up here."
      />
    );
  }

  return (
    <ul className={compact ? 'alert-list alert-list-compact' : 'alert-list'}>
      {alerts.map((alert) => (
        <li key={alert.id} className="alert-item">
          <div className="alert-item-head">
            <Badge tone={SEVERITY_TONES[alert.severity]}>{alert.severity}</Badge>
            <Badge tone="neutral">{humanizeEnum(alert.alert_type)}</Badge>
            {compact ? null : (
              <Badge
                tone={DELIVERY_TONES[alert.delivery_status]}
                title={
                  'Delivery attempts: ' +
                  alert.delivery_attempts +
                  (alert.delivered_at
                    ? ' · delivered ' + formatDateTime(alert.delivered_at)
                    : '')
                }
              >
                {humanizeEnum(alert.delivery_status)}
              </Badge>
            )}
            <span className="alert-item-time">{formatDateTime(alert.created_at)}</span>
          </div>

          <p className="alert-item-title">{alert.title}</p>
          {compact ? null : <p className="alert-item-message">{alert.message}</p>}

          <div className="alert-item-links">
            {alert.vehicle_id ? (
              <Link to={'/vehicles/' + alert.vehicle_id} className="link">
                Vehicle
              </Link>
            ) : null}
            {alert.trip_id ? (
              <Link to={'/trips/' + alert.trip_id} className="link">
                Trip
              </Link>
            ) : null}
          </div>
        </li>
      ))}
    </ul>
  );
}

export default AlertList;
