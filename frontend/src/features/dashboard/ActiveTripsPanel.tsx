import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { listTrips } from '../../api/trips';
import Spinner from '../../components/Spinner';
import EmptyState from '../../components/EmptyState';
import { errorMessage } from '../../utils/errors';
import { DASH, formatDistance, formatDuration, formatRelative } from '../../services/format';

interface ActiveTripsPanelProps {
  organizationId: string | null;
  limit?: number;
}

export function ActiveTripsPanel({
  organizationId,
  limit = 8,
}: ActiveTripsPanelProps): JSX.Element {
  const query = useQuery({
    // organizationId is part of the key so switching org scope refetches
    // instead of briefly showing another tenant's trips.
    queryKey: ['trips', { status: 'RUNNING', organizationId, limit }],
    queryFn: ({ signal }) =>
      listTrips({ status: 'RUNNING', organization_id: organizationId, limit }, signal),
  });

  return (
    <section className="panel" aria-label="Active trips">
      <div className="panel-header">
        <h2>Active trips</h2>
        <Link to="/trips" className="link">
          All trips
        </Link>
      </div>

      <div className="panel-body">
        {query.isPending ? (
          <Spinner block label="Loading active trips" />
        ) : query.isError ? (
          <EmptyState
            variant="error"
            title="Could not load active trips"
            description={errorMessage(query.error)}
            onRetry={() => void query.refetch()}
          />
        ) : query.data.items.length === 0 ? (
          <EmptyState
            title="No trips running"
            description="Start a trip from the vehicles page to see it here."
          />
        ) : (
          <ul className="active-trip-list">
            {query.data.items.map((trip) => (
              <li key={trip.id} className="active-trip">
                <div className="active-trip-main">
                  <Link to={'/trips/' + trip.id} className="link link-strong">
                    {trip.vehicle ? trip.vehicle.name : 'Trip ' + trip.id.slice(0, 8)}
                  </Link>
                  <span className="active-trip-meta">
                    started {formatRelative(trip.started_at)}
                  </span>
                </div>
                <dl className="active-trip-stats">
                  <div>
                    <dt>Distance</dt>
                    <dd>{formatDistance(trip.distance_meters)}</dd>
                  </div>
                  <div>
                    <dt>Duration</dt>
                    <dd>{formatDuration(trip.duration_seconds)}</dd>
                  </div>
                  <div>
                    <dt>Route</dt>
                    <dd>{trip.planned_route ? trip.planned_route.name : DASH}</dd>
                  </div>
                  <div>
                    <dt>Deviations</dt>
                    <dd className={trip.deviation_count > 0 ? 'text-danger' : undefined}>
                      {trip.deviation_count}
                    </dd>
                  </div>
                </dl>
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}

export default ActiveTripsPanel;
