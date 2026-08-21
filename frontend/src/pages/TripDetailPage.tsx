import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { useMutation, useQuery } from '@tanstack/react-query';
import { exportTripCsv, getTrip, listTripDeviations } from '../api/trips';
import TripMap from '../features/telemetry/TripMap';
import TelemetryCharts from '../features/telemetry/TelemetryCharts';
import TripStatusBadge from '../features/trips/TripStatusBadge';
import Spinner from '../components/Spinner';
import EmptyState from '../components/EmptyState';
import ErrorBoundary from '../components/ErrorBoundary';
import Badge from '../components/Badge';
import { useToast } from '../components/Toast';
import { useAuth } from '../hooks/useAuth';
import { errorMessage } from '../utils/errors';
import { DEFAULT_DEVIATION_THRESHOLD_METERS } from '../utils/constants';
import {
  DASH,
  formatCoordinate,
  formatDateTime,
  formatDistance,
  formatDuration,
  formatNumber,
} from '../services/format';

export function TripDetailPage(): JSX.Element {
  const { tripId } = useParams<{ tripId: string }>();
  const { hasPermission } = useAuth();
  const toast = useToast();
  const [tab, setTab] = useState<'map' | 'charts' | 'deviations'>('map');

  const tripQuery = useQuery({
    queryKey: ['trips', tripId, 'detail'],
    queryFn: ({ signal }) => getTrip(tripId!, signal),
    enabled: tripId !== undefined,
  });

  const deviationsQuery = useQuery({
    queryKey: ['trips', tripId, 'deviations'],
    queryFn: ({ signal }) => listTripDeviations(tripId!, { limit: 50 }, signal),
    enabled: tripId !== undefined,
  });

  const exportMutation = useMutation({
    mutationFn: () => exportTripCsv(tripId!),
    onSuccess: () => toast.success('Export downloaded.'),
    onError: (cause) => toast.error(errorMessage(cause)),
  });

  if (!tripId) return <EmptyState variant="error" title="No trip specified" />;

  if (tripQuery.isPending) return <Spinner block label="Loading trip" />;

  if (tripQuery.isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load this trip"
        description={errorMessage(tripQuery.error)}
        onRetry={() => void tripQuery.refetch()}
      />
    );
  }

  const trip = tripQuery.data;

  /**
   * The trip DTO never states the deviation threshold that was applied, only
   * the resulting distances. Deviation records do carry it, so we read it from
   * the first one and fall back to a constant when a trip has no deviations
   * (in which case nothing gets coloured red anyway).
   */
  const threshold =
    deviationsQuery.data?.items[0]?.threshold_meters ??
    DEFAULT_DEVIATION_THRESHOLD_METERS;

  const canExport = hasPermission('export_data');

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <nav className="breadcrumb" aria-label="Breadcrumb">
            <Link to="/trips" className="link">
              Trips
            </Link>
            <span aria-hidden="true"> / </span>
            <span>{trip.id.slice(0, 8)}</span>
          </nav>
          <h1>
            {trip.vehicle ? trip.vehicle.name : 'Trip'} <TripStatusBadge status={trip.status} />
          </h1>
          <p className="page-subtitle">
            {trip.vehicle ? <code>{trip.vehicle.device_code}</code> : null}
          </p>
        </div>

        {canExport ? (
          <button
            type="button"
            className="btn btn-secondary"
            onClick={() => exportMutation.mutate()}
            disabled={exportMutation.isPending}
          >
            {exportMutation.isPending ? 'Preparing…' : 'Export CSV'}
          </button>
        ) : null}
      </div>

      <section className="panel" aria-label="Trip summary">
        <div className="panel-body">
          <dl className="detail-grid">
            <div>
              <dt>Started</dt>
              <dd>{formatDateTime(trip.started_at)}</dd>
            </div>
            <div>
              <dt>Ended</dt>
              <dd>{formatDateTime(trip.ended_at)}</dd>
            </div>
            <div>
              <dt>Duration</dt>
              <dd>{formatDuration(trip.duration_seconds)}</dd>
            </div>
            <div>
              <dt>Distance</dt>
              <dd>{formatDistance(trip.distance_meters)}</dd>
            </div>
            <div>
              <dt>Readings</dt>
              <dd>{formatNumber(trip.telemetry_count)}</dd>
            </div>
            <div>
              <dt>Deviations</dt>
              <dd className={trip.deviation_count > 0 ? 'text-danger' : undefined}>
                {trip.deviation_count}
                {trip.max_deviation_meters !== null
                  ? ' (max ' + formatDistance(trip.max_deviation_meters) + ')'
                  : ''}
              </dd>
            </div>
            <div>
              <dt>Planned route</dt>
              <dd>
                {trip.planned_route ? (
                  <>
                    {trip.planned_route.name}
                    <div className="cell-sub">
                      {formatNumber(trip.planned_route.point_count)} points,{' '}
                      {formatDistance(trip.planned_route.total_length_meters)}
                    </div>
                  </>
                ) : (
                  'None assigned'
                )}
              </dd>
            </div>
            <div>
              <dt>Notes</dt>
              <dd>{trip.notes ?? DASH}</dd>
            </div>
          </dl>
        </div>
      </section>

      <div className="tabs" role="tablist" aria-label="Trip views">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'map'}
          className={tab === 'map' ? 'tab tab-active' : 'tab'}
          onClick={() => setTab('map')}
        >
          Map
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'charts'}
          className={tab === 'charts' ? 'tab tab-active' : 'tab'}
          onClick={() => setTab('charts')}
        >
          Sensors
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'deviations'}
          className={tab === 'deviations' ? 'tab tab-active' : 'tab'}
          onClick={() => setTab('deviations')}
        >
          Deviations
          {trip.deviation_count > 0 ? (
            <span className="tab-count">{trip.deviation_count}</span>
          ) : null}
        </button>
      </div>

      <section className="panel" aria-label="Trip detail view">
        <div className="panel-body">
          {/* Boundary per-tab so a bad geometry payload cannot kill the page. */}
          <ErrorBoundary>
            {tab === 'map' ? (
              <TripMap
                tripId={trip.id}
                plannedRouteId={trip.planned_route_id}
                deviationThresholdMeters={threshold}
              />
            ) : null}

            {tab === 'charts' ? <TelemetryCharts tripId={trip.id} /> : null}

            {tab === 'deviations' ? (
              deviationsQuery.isPending ? (
                <Spinner block label="Loading deviations" />
              ) : deviationsQuery.isError ? (
                <EmptyState
                  variant="error"
                  title="Could not load deviations"
                  description={errorMessage(deviationsQuery.error)}
                  onRetry={() => void deviationsQuery.refetch()}
                />
              ) : deviationsQuery.data.items.length === 0 ? (
                <EmptyState
                  title="No route deviations"
                  description="This trip stayed within the configured corridor."
                />
              ) : (
                <div className="table-scroll">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th scope="col">Detected</th>
                        <th scope="col">State</th>
                        <th scope="col">At detection</th>
                        <th scope="col">Peak</th>
                        <th scope="col">Threshold</th>
                        <th scope="col">Duration</th>
                        <th scope="col">Location</th>
                      </tr>
                    </thead>
                    <tbody>
                      {deviationsQuery.data.items.map((deviation) => (
                        <tr key={deviation.id}>
                          <td>{formatDateTime(deviation.detected_at)}</td>
                          <td>
                            <Badge tone={deviation.is_open ? 'danger' : 'success'}>
                              {deviation.is_open ? 'Open' : 'Resolved'}
                            </Badge>
                          </td>
                          <td>{formatDistance(deviation.detected_distance_meters)}</td>
                          <td className="text-danger">
                            {formatDistance(deviation.max_distance_meters)}
                          </td>
                          <td>{formatDistance(deviation.threshold_meters)}</td>
                          <td>{formatDuration(deviation.duration_seconds)}</td>
                          <td>
                            <code className="cell-mono">
                              {formatCoordinate(
                                deviation.detected_latitude,
                                deviation.detected_longitude,
                              )}
                            </code>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )
            ) : null}
          </ErrorBoundary>
        </div>
      </section>
    </div>
  );
}

export default TripDetailPage;
