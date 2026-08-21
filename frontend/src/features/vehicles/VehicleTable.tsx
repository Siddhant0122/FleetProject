import { Link } from 'react-router-dom';
import PresenceBadge from './PresenceBadge';
import TripControls from '../trips/TripControls';
import EmptyState from '../../components/EmptyState';
import Spinner from '../../components/Spinner';
import { formatCoordinate, formatRelative, DASH } from '../../services/format';
import { useAuth } from '../../hooks/useAuth';
import type { Vehicle } from '../../types/api';

interface VehicleTableProps {
  vehicles: Vehicle[];
  isLoading: boolean;
  isError: boolean;
  errorText?: string;
  onRetry?: () => void;
  onEdit?: (vehicle: Vehicle) => void;
}

export function VehicleTable({
  vehicles,
  isLoading,
  isError,
  errorText,
  onRetry,
  onEdit,
}: VehicleTableProps): JSX.Element {
  const { hasPermission } = useAuth();
  const canManage = hasPermission('manage_vehicles');
  const canOperate = hasPermission('operate_trips');

  if (isLoading) return <Spinner block label="Loading vehicles" />;

  if (isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load vehicles"
        description={errorText}
        onRetry={onRetry}
      />
    );
  }

  if (vehicles.length === 0) {
    return (
      <EmptyState
        title="No vehicles found"
        description="Register a vehicle, or clear the search filter to see the full fleet."
      />
    );
  }

  return (
    <div className="table-scroll">
      <table className="data-table">
        <thead>
          <tr>
            <th scope="col">Name</th>
            <th scope="col">Device code</th>
            <th scope="col">Presence</th>
            <th scope="col">Last seen</th>
            <th scope="col">Last position</th>
            <th scope="col">Trip</th>
            {canManage || canOperate ? <th scope="col">Actions</th> : null}
          </tr>
        </thead>
        <tbody>
          {vehicles.map((vehicle) => (
            <tr key={vehicle.id} className={vehicle.is_active ? undefined : 'row-muted'}>
              <td>
                <Link to={'/vehicles/' + vehicle.id} className="link">
                  {vehicle.name}
                </Link>
                {vehicle.is_active ? null : (
                  <span className="row-tag"> inactive</span>
                )}
                <div className="cell-sub">
                  {[vehicle.make, vehicle.model].filter(Boolean).join(' ') || DASH}
                </div>
              </td>
              <td>
                <code>{vehicle.device_code}</code>
              </td>
              <td>
                <PresenceBadge
                  presence={vehicle.presence}
                  lastSeenAt={vehicle.last_seen_at}
                />
              </td>
              <td>{formatRelative(vehicle.last_seen_at)}</td>
              <td>
                {vehicle.last_position ? (
                  <code className="cell-mono">
                    {formatCoordinate(
                      vehicle.last_position.latitude,
                      vehicle.last_position.longitude,
                    )}
                  </code>
                ) : (
                  DASH
                )}
              </td>
              <td>
                {vehicle.active_trip_id ? (
                  <Link to={'/trips/' + vehicle.active_trip_id} className="link">
                    Active trip
                  </Link>
                ) : (
                  DASH
                )}
              </td>
              {canManage || canOperate ? (
                <td>
                  <div className="row-actions">
                    <TripControls vehicle={vehicle} compact />
                    {canManage && onEdit ? (
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => onEdit(vehicle)}
                      >
                        Edit
                      </button>
                    ) : null}
                  </div>
                </td>
              ) : null}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default VehicleTable;
