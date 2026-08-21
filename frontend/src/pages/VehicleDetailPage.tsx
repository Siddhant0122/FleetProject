import { Link, useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { getVehicle } from '../api/vehicles';
import { listVehicleTrips } from '../api/trips';
import TripTable from '../features/trips/TripTable';
import TripControls from '../features/trips/TripControls';
import PresenceBadge from '../features/vehicles/PresenceBadge';
import Pagination from '../components/Pagination';
import Spinner from '../components/Spinner';
import EmptyState from '../components/EmptyState';
import { usePagination } from '../hooks/usePagination';
import { errorMessage } from '../utils/errors';
import {
  DASH,
  formatCoordinate,
  formatDateTime,
  formatRelative,
} from '../services/format';

export function VehicleDetailPage(): JSX.Element {
  const { vehicleId } = useParams<{ vehicleId: string }>();
  const pagination = usePagination(10);

  const vehicleQuery = useQuery({
    queryKey: ['vehicles', vehicleId],
    queryFn: ({ signal }) => getVehicle(vehicleId!, signal),
    enabled: vehicleId !== undefined,
  });

  const tripsQuery = useQuery({
    queryKey: [
      'trips',
      { vehicleId, limit: pagination.limit, offset: pagination.offset },
    ],
    queryFn: ({ signal }) =>
      listVehicleTrips(
        vehicleId!,
        { limit: pagination.limit, offset: pagination.offset },
        signal,
      ),
    enabled: vehicleId !== undefined,
  });

  if (!vehicleId) {
    return <EmptyState variant="error" title="No vehicle specified" />;
  }

  if (vehicleQuery.isPending) return <Spinner block label="Loading vehicle" />;

  if (vehicleQuery.isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load this vehicle"
        description={errorMessage(vehicleQuery.error)}
        onRetry={() => void vehicleQuery.refetch()}
      />
    );
  }

  const vehicle = vehicleQuery.data;

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <nav className="breadcrumb" aria-label="Breadcrumb">
            <Link to="/vehicles" className="link">
              Vehicles
            </Link>
            <span aria-hidden="true"> / </span>
            <span>{vehicle.name}</span>
          </nav>
          <h1>{vehicle.name}</h1>
          <p className="page-subtitle">
            <code>{vehicle.device_code}</code>
          </p>
        </div>
        <TripControls vehicle={vehicle} />
      </div>

      <section className="panel" aria-label="Vehicle details">
        <div className="panel-body">
          <dl className="detail-grid">
            <div>
              <dt>Presence</dt>
              <dd>
                <PresenceBadge
                  presence={vehicle.presence}
                  lastSeenAt={vehicle.last_seen_at}
                />
              </dd>
            </div>
            <div>
              <dt>Last seen</dt>
              <dd>{formatRelative(vehicle.last_seen_at)}</dd>
            </div>
            <div>
              <dt>Last position</dt>
              <dd>
                {vehicle.last_position
                  ? formatCoordinate(
                      vehicle.last_position.latitude,
                      vehicle.last_position.longitude,
                    )
                  : DASH}
              </dd>
            </div>
            <div>
              <dt>Current trip</dt>
              <dd>
                {vehicle.active_trip_id ? (
                  <Link to={'/trips/' + vehicle.active_trip_id} className="link">
                    View running trip
                  </Link>
                ) : (
                  'None'
                )}
              </dd>
            </div>
            <div>
              <dt>Make / model</dt>
              <dd>{[vehicle.make, vehicle.model].filter(Boolean).join(' ') || DASH}</dd>
            </div>
            <div>
              <dt>License plate</dt>
              <dd>{vehicle.license_plate ?? DASH}</dd>
            </div>
            <div>
              <dt>Status</dt>
              <dd>{vehicle.is_active ? 'Active' : 'Inactive'}</dd>
            </div>
            <div>
              <dt>Registered</dt>
              <dd>{formatDateTime(vehicle.created_at)}</dd>
            </div>
            <div>
              <dt>Telemetry topic</dt>
              <dd>
                {vehicle.telemetry_topic ? (
                  <code className="cell-mono">{vehicle.telemetry_topic}</code>
                ) : (
                  DASH
                )}
              </dd>
            </div>
          </dl>
        </div>
      </section>

      <section className="panel" aria-label="Trip history">
        <div className="panel-header">
          <h2>Trip history</h2>
        </div>
        <div className="panel-body">
          <TripTable
            trips={tripsQuery.data?.items ?? []}
            isLoading={tripsQuery.isPending}
            isError={tripsQuery.isError}
            errorText={tripsQuery.isError ? errorMessage(tripsQuery.error) : undefined}
            onRetry={() => void tripsQuery.refetch()}
            showVehicle={false}
            emptyTitle="No trips for this vehicle"
          />

          {tripsQuery.data ? (
            <Pagination
              idPrefix="vehicle-trips"
              limit={tripsQuery.data.limit}
              offset={tripsQuery.data.offset}
              total={tripsQuery.data.total}
              hasMore={tripsQuery.data.has_more}
              onNext={pagination.next}
              onPrevious={pagination.previous}
              onLimitChange={pagination.setLimit}
            />
          ) : null}
        </div>
      </section>
    </div>
  );
}

export default VehicleDetailPage;
