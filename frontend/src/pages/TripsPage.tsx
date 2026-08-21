import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listTrips } from '../api/trips';
import { listVehicles } from '../api/vehicles';
import TripTable from '../features/trips/TripTable';
import Pagination from '../components/Pagination';
import { useOrgScope } from '../hooks/useOrgScope';
import { usePagination } from '../hooks/usePagination';
import { errorMessage } from '../utils/errors';
import { humanizeEnum } from '../services/format';
import type { TripStatus } from '../types/api';

const STATUSES: TripStatus[] = ['NOT_STARTED', 'RUNNING', 'COMPLETED', 'CANCELLED'];

export function TripsPage(): JSX.Element {
  const { organizationId } = useOrgScope();
  const pagination = usePagination();
  const [status, setStatus] = useState<TripStatus | ''>('');
  const [vehicleId, setVehicleId] = useState('');

  // Populates the vehicle filter. Capped: this is a filter dropdown, not a
  // fleet listing, and the vehicles page exists for browsing.
  const vehiclesQuery = useQuery({
    queryKey: ['vehicles', { organizationId, forFilter: true }],
    queryFn: ({ signal }) =>
      listVehicles({ organization_id: organizationId, limit: 100 }, signal),
  });

  const query = useQuery({
    queryKey: [
      'trips',
      {
        organizationId,
        status: status === '' ? null : status,
        vehicleId: vehicleId === '' ? null : vehicleId,
        limit: pagination.limit,
        offset: pagination.offset,
      },
    ],
    queryFn: ({ signal }) =>
      listTrips(
        {
          organization_id: organizationId,
          status: status === '' ? undefined : status,
          vehicle_id: vehicleId === '' ? undefined : vehicleId,
          limit: pagination.limit,
          offset: pagination.offset,
        },
        signal,
      ),
  });

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <h1>Trips</h1>
          <p className="page-subtitle">
            Every recorded journey, with distance and deviation totals.
          </p>
        </div>
      </div>

      <div className="toolbar">
        <div className="form-field">
          <label htmlFor="trip-status">Status</label>
          <select
            id="trip-status"
            value={status}
            onChange={(event) => {
              setStatus(event.target.value as TripStatus | '');
              pagination.reset();
            }}
          >
            <option value="">All statuses</option>
            {STATUSES.map((option) => (
              <option key={option} value={option}>
                {humanizeEnum(option)}
              </option>
            ))}
          </select>
        </div>

        <div className="form-field">
          <label htmlFor="trip-vehicle">Vehicle</label>
          <select
            id="trip-vehicle"
            value={vehicleId}
            disabled={vehiclesQuery.isPending}
            onChange={(event) => {
              setVehicleId(event.target.value);
              pagination.reset();
            }}
          >
            <option value="">All vehicles</option>
            {vehiclesQuery.data?.items.map((vehicle) => (
              <option key={vehicle.id} value={vehicle.id}>
                {vehicle.name} ({vehicle.device_code})
              </option>
            ))}
          </select>
        </div>
      </div>

      <TripTable
        trips={query.data?.items ?? []}
        isLoading={query.isPending}
        isError={query.isError}
        errorText={query.isError ? errorMessage(query.error) : undefined}
        onRetry={() => void query.refetch()}
      />

      {query.data ? (
        <Pagination
          idPrefix="trips"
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

export default TripsPage;
