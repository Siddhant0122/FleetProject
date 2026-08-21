import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listAlerts } from '../api/alerts';
import AlertList from '../features/alerts/AlertList';
import Pagination from '../components/Pagination';
import { useOrgScope } from '../hooks/useOrgScope';
import { usePagination } from '../hooks/usePagination';
import { errorMessage } from '../utils/errors';
import { humanizeEnum } from '../services/format';
import type { AlertSeverity, AlertType } from '../types/api';

const ALERT_TYPES: AlertType[] = [
  'ROUTE_DEVIATION',
  'ROUTE_RETURN',
  'VEHICLE_OFFLINE',
];

const SEVERITIES: AlertSeverity[] = ['INFO', 'WARNING', 'CRITICAL'];

export function AlertsPage(): JSX.Element {
  const { organizationId } = useOrgScope();
  const pagination = usePagination();
  const [alertType, setAlertType] = useState<AlertType | ''>('');
  const [severity, setSeverity] = useState<AlertSeverity | ''>('');

  const query = useQuery({
    queryKey: [
      'alerts',
      {
        organizationId,
        alertType: alertType === '' ? null : alertType,
        limit: pagination.limit,
        offset: pagination.offset,
      },
    ],
    queryFn: ({ signal }) =>
      listAlerts(
        {
          organization_id: organizationId,
          alert_type: alertType === '' ? undefined : alertType,
          limit: pagination.limit,
          offset: pagination.offset,
        },
        signal,
      ),
  });

  /**
   * Severity is filtered client-side because the contract's /alerts endpoint
   * exposes no severity parameter. That means it only narrows the current page,
   * so the counts below say so explicitly rather than implying a full-set
   * filter. A server-side `severity` param would remove this caveat.
   */
  const visible = useMemo(() => {
    const items = query.data?.items ?? [];
    if (severity === '') return items;
    return items.filter((alert) => alert.severity === severity);
  }, [query.data, severity]);

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <h1>Alerts</h1>
          <p className="page-subtitle">
            Route deviations, returns and offline vehicles, with email delivery
            status.
          </p>
        </div>
      </div>

      <div className="toolbar">
        <div className="form-field">
          <label htmlFor="alert-type">Type</label>
          <select
            id="alert-type"
            value={alertType}
            onChange={(event) => {
              setAlertType(event.target.value as AlertType | '');
              pagination.reset();
            }}
          >
            <option value="">All types</option>
            {ALERT_TYPES.map((option) => (
              <option key={option} value={option}>
                {humanizeEnum(option)}
              </option>
            ))}
          </select>
        </div>

        <div className="form-field">
          <label htmlFor="alert-severity">Severity</label>
          <select
            id="alert-severity"
            value={severity}
            onChange={(event) => setSeverity(event.target.value as AlertSeverity | '')}
          >
            <option value="">All severities</option>
            {SEVERITIES.map((option) => (
              <option key={option} value={option}>
                {humanizeEnum(option)}
              </option>
            ))}
          </select>
          {severity !== '' ? (
            <p className="form-hint">Filters the current page only.</p>
          ) : null}
        </div>
      </div>

      <AlertList
        alerts={visible}
        isLoading={query.isPending}
        isError={query.isError}
        errorText={query.isError ? errorMessage(query.error) : undefined}
        onRetry={() => void query.refetch()}
      />

      {query.data ? (
        <Pagination
          idPrefix="alerts"
          limit={query.data.limit}
          offset={query.data.offset}
          total={query.data.total}
          hasMore={query.data.has_more}
          onNext={pagination.next}
          onPrevious={pagination.previous}
          onLimitChange={pagination.setLimit}
        />
      ) : null}
    </div>
  );
}

export default AlertsPage;
