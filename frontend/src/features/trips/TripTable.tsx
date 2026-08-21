import { Link } from 'react-router-dom';
import TripStatusBadge from './TripStatusBadge';
import EmptyState from '../../components/EmptyState';
import Spinner from '../../components/Spinner';
import {
  DASH,
  formatDateTime,
  formatDistance,
  formatDuration,
  formatNumber,
} from '../../services/format';
import type { Trip } from '../../types/api';

interface TripTableProps {
  trips: Trip[];
  isLoading: boolean;
  isError: boolean;
  errorText?: string;
  onRetry?: () => void;
  /** Hidden on a vehicle's own detail page, where the column is redundant. */
  showVehicle?: boolean;
  emptyTitle?: string;
}

export function TripTable({
  trips,
  isLoading,
  isError,
  errorText,
  onRetry,
  showVehicle = true,
  emptyTitle = 'No trips found',
}: TripTableProps): JSX.Element {
  if (isLoading) return <Spinner block label="Loading trips" />;

  if (isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load trips"
        description={errorText}
        onRetry={onRetry}
      />
    );
  }

  if (trips.length === 0) {
    return (
      <EmptyState
        title={emptyTitle}
        description="Trips appear here once a vehicle starts reporting."
      />
    );
  }

  return (
    <div className="table-scroll">
      <table className="data-table">
        <thead>
          <tr>
            <th scope="col">Status</th>
            {showVehicle ? <th scope="col">Vehicle</th> : null}
            <th scope="col">Started</th>
            <th scope="col">Duration</th>
            <th scope="col">Distance</th>
            <th scope="col">Readings</th>
            <th scope="col">Deviations</th>
            <th scope="col">Route</th>
            <th scope="col" />
          </tr>
        </thead>
        <tbody>
          {trips.map((trip) => (
            <tr key={trip.id}>
              <td>
                <TripStatusBadge status={trip.status} />
              </td>
              {showVehicle ? (
                <td>
                  {trip.vehicle ? (
                    <Link to={'/vehicles/' + trip.vehicle.id} className="link">
                      {trip.vehicle.name}
                    </Link>
                  ) : (
                    DASH
                  )}
                  {trip.vehicle ? (
                    <div className="cell-sub">
                      <code>{trip.vehicle.device_code}</code>
                    </div>
                  ) : null}
                </td>
              ) : null}
              <td>{formatDateTime(trip.started_at)}</td>
              <td>{formatDuration(trip.duration_seconds)}</td>
              <td>{formatDistance(trip.distance_meters)}</td>
              <td>{formatNumber(trip.telemetry_count)}</td>
              <td>
                {trip.deviation_count > 0 ? (
                  <span className="text-danger">
                    {trip.deviation_count}
                    {trip.max_deviation_meters !== null
                      ? ' (max ' + formatDistance(trip.max_deviation_meters) + ')'
                      : ''}
                  </span>
                ) : (
                  '0'
                )}
              </td>
              <td>{trip.planned_route ? trip.planned_route.name : DASH}</td>
              <td>
                <Link to={'/trips/' + trip.id} className="btn btn-secondary btn-sm">
                  View
                </Link>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default TripTable;
