import { useMemo } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { getFleetSnapshot } from '../api/vehicles';
import { listTrips } from '../api/trips';
import { listAlerts } from '../api/alerts';
import StatCards from '../features/dashboard/StatCards';
import ActiveTripsPanel from '../features/dashboard/ActiveTripsPanel';
import LiveMap from '../features/telemetry/LiveMap';
import AlertList from '../features/alerts/AlertList';
import EmptyState from '../components/EmptyState';
import ErrorBoundary from '../components/ErrorBoundary';
import { useLiveTelemetry } from '../hooks/useLiveTelemetry';
import { useOrgScope } from '../hooks/useOrgScope';
import { errorMessage } from '../utils/errors';
import { formatTime } from '../services/format';

export function DashboardPage(): JSX.Element {
  const { organizationId } = useOrgScope();
  const { positions, events, status, attempt, reconnect } = useLiveTelemetry();

  /**
   * One snapshot per org scope, then the WebSocket carries every change. The
   * snapshot is not on a refetch interval: re-polling it would duplicate what
   * the stream already delivers.
   */
  const snapshotQuery = useQuery({
    queryKey: ['fleet-snapshot', organizationId],
    queryFn: ({ signal }) => getFleetSnapshot(organizationId, signal),
  });

  const activeTripsQuery = useQuery({
    queryKey: ['trips', { status: 'RUNNING', organizationId, count: true }],
    queryFn: ({ signal }) =>
      listTrips({ status: 'RUNNING', organization_id: organizationId, limit: 1 }, signal),
  });

  const alertsQuery = useQuery({
    queryKey: ['alerts', { organizationId, limit: 8 }],
    queryFn: ({ signal }) =>
      listAlerts({ organization_id: organizationId, limit: 8 }, signal),
  });

  const snapshot = snapshotQuery.data;
  const vehicles = snapshot?.vehicles ?? [];
  const offlineThreshold = snapshot?.offline_threshold_seconds ?? 60;

  /**
   * Online count prefers live stream data over the snapshot's presence field,
   * which is only accurate as of `generated_at`.
   */
  const onlineCount = useMemo(() => {
    return vehicles.filter((vehicle) => {
      const live = positions.get(vehicle.id);
      if (live) {
        const ageSeconds = (Date.now() - new Date(live.recordedAt).getTime()) / 1000;
        return ageSeconds <= offlineThreshold;
      }
      return vehicle.presence === 'ONLINE';
    }).length;
  }, [vehicles, positions, offlineThreshold]);

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <h1>Fleet dashboard</h1>
          <p className="page-subtitle">
            {snapshot
              ? 'Snapshot at ' +
                formatTime(snapshot.generated_at) +
                ' — positions update live as telemetry arrives'
              : 'Loading fleet state…'}
          </p>
        </div>
      </div>

      <StatCards
        vehicleCount={vehicles.length}
        onlineCount={onlineCount}
        activeTripCount={activeTripsQuery.data?.total ?? 0}
        openAlertCount={alertsQuery.data?.total ?? 0}
        isLoading={snapshotQuery.isPending}
      />

      {snapshotQuery.isError ? (
        <EmptyState
          variant="error"
          title="Could not load the fleet snapshot"
          description={errorMessage(snapshotQuery.error)}
          onRetry={() => void snapshotQuery.refetch()}
        />
      ) : (
        <ErrorBoundary
          fallback={
            <EmptyState
              variant="error"
              title="The map failed to render"
              description="Fleet data is still available in the tables."
            />
          }
        >
          <LiveMap
            vehicles={vehicles}
            positions={positions}
            offlineThresholdSeconds={offlineThreshold}
            status={status}
            attempt={attempt}
            onReconnect={reconnect}
          />
        </ErrorBoundary>
      )}

      <div className="dashboard-columns">
        <ActiveTripsPanel organizationId={organizationId} />

        <section className="panel" aria-label="Recent alerts">
          <div className="panel-header">
            <h2>Recent alerts</h2>
            <Link to="/alerts" className="link">
              All alerts
            </Link>
          </div>
          <div className="panel-body">
            <AlertList
              alerts={alertsQuery.data?.items ?? []}
              isLoading={alertsQuery.isPending}
              isError={alertsQuery.isError}
              errorText={
                alertsQuery.isError ? errorMessage(alertsQuery.error) : undefined
              }
              onRetry={() => void alertsQuery.refetch()}
              compact
            />
          </div>
        </section>
      </div>

      <section className="panel" aria-label="Live event log">
        <div className="panel-header">
          <h2>Live events</h2>
          <span className="panel-meta">{events.length} recent</span>
        </div>
        <div className="panel-body">
          {events.length === 0 ? (
            <EmptyState
              title="No events yet"
              description="Alerts and trip transitions appear here as they happen."
            />
          ) : (
            <ul className="event-log">
              {events.slice(0, 25).map((event) => (
                <li key={event.id} className={'event event-' + event.kind}>
                  <span className="event-time">{formatTime(event.at)}</span>
                  <span className="event-label">{event.label}</span>
                  <span className="event-detail">{event.detail}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </section>
    </div>
  );
}

export default DashboardPage;
