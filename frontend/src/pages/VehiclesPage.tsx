import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listVehicles } from '../api/vehicles';
import VehicleTable from '../features/vehicles/VehicleTable';
import VehicleForm from '../features/vehicles/VehicleForm';
import Modal from '../components/Modal';
import Pagination from '../components/Pagination';
import { useAuth } from '../hooks/useAuth';
import { useOrgScope } from '../hooks/useOrgScope';
import { usePagination } from '../hooks/usePagination';
import { errorMessage } from '../utils/errors';
import type { Vehicle } from '../types/api';

export function VehiclesPage(): JSX.Element {
  const { hasPermission } = useAuth();
  const { organizationId } = useOrgScope();
  const pagination = usePagination();

  const [searchInput, setSearchInput] = useState('');
  const [search, setSearch] = useState('');
  const [includeInactive, setIncludeInactive] = useState(false);
  const [editing, setEditing] = useState<Vehicle | null>(null);
  const [isCreating, setIsCreating] = useState(false);

  const canManage = hasPermission('manage_vehicles');

  // Debounced so typing does not fire a request per keystroke.
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setSearch(searchInput.trim());
      pagination.reset();
    }, 300);
    return () => window.clearTimeout(timer);
    // pagination.reset is stable; including it would re-arm the timer each render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchInput]);

  const query = useQuery({
    queryKey: [
      'vehicles',
      {
        organizationId,
        search,
        includeInactive,
        limit: pagination.limit,
        offset: pagination.offset,
      },
    ],
    queryFn: ({ signal }) =>
      listVehicles(
        {
          organization_id: organizationId,
          search: search.length > 0 ? search : undefined,
          include_inactive: includeInactive,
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
          <h1>Vehicles</h1>
          <p className="page-subtitle">
            Fleet inventory with live presence and trip controls.
          </p>
        </div>
        {canManage ? (
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => setIsCreating(true)}
          >
            Add vehicle
          </button>
        ) : null}
      </div>

      <div className="toolbar">
        <div className="form-field form-field-search">
          <label htmlFor="vehicle-search">Search</label>
          <input
            id="vehicle-search"
            type="search"
            placeholder="Name, device code or plate"
            value={searchInput}
            onChange={(event) => setSearchInput(event.target.value)}
          />
        </div>

        <div className="form-field form-field-inline">
          <input
            id="vehicle-include-inactive"
            type="checkbox"
            checked={includeInactive}
            onChange={(event) => {
              setIncludeInactive(event.target.checked);
              pagination.reset();
            }}
          />
          <label htmlFor="vehicle-include-inactive">Include inactive</label>
        </div>
      </div>

      <VehicleTable
        vehicles={query.data?.items ?? []}
        isLoading={query.isPending}
        isError={query.isError}
        errorText={query.isError ? errorMessage(query.error) : undefined}
        onRetry={() => void query.refetch()}
        onEdit={canManage ? (vehicle) => setEditing(vehicle) : undefined}
      />

      {query.data ? (
        <Pagination
          idPrefix="vehicles"
          limit={query.data.limit}
          offset={query.data.offset}
          total={query.data.total}
          hasMore={query.data.has_more}
          onNext={pagination.next}
          onPrevious={pagination.previous}
          onLimitChange={pagination.setLimit}
        />
      ) : null}

      <Modal
        open={isCreating}
        title="Add vehicle"
        onClose={() => setIsCreating(false)}
      >
        <VehicleForm onDone={() => setIsCreating(false)} />
      </Modal>

      <Modal
        open={editing !== null}
        title={editing ? 'Edit ' + editing.name : 'Edit vehicle'}
        onClose={() => setEditing(null)}
      >
        {editing ? (
          <VehicleForm vehicle={editing} onDone={() => setEditing(null)} />
        ) : null}
      </Modal>
    </div>
  );
}

export default VehiclesPage;
