import { useMutation, useQueryClient } from '@tanstack/react-query';
import { startVehicleTrip, stopVehicleTrip } from '../../api/trips';
import { useToast } from '../../components/Toast';
import { useAuth } from '../../hooks/useAuth';
import { errorMessage } from '../../utils/errors';
import type { Vehicle } from '../../types/api';

interface TripControlsProps {
  vehicle: Vehicle;
  /** Compact styling for use inside a table row. */
  compact?: boolean;
}

/**
 * Start/Stop for a vehicle's current trip. Rendered only with `operate_trips`
 * -- a UX filter, since the server enforces the same rule.
 */
export function TripControls({ vehicle, compact = false }: TripControlsProps): JSX.Element | null {
  const { hasPermission } = useAuth();
  const queryClient = useQueryClient();
  const toast = useToast();

  const invalidate = (): void => {
    void queryClient.invalidateQueries({ queryKey: ['vehicles'] });
    void queryClient.invalidateQueries({ queryKey: ['trips'] });
    void queryClient.invalidateQueries({ queryKey: ['fleet-snapshot'] });
  };

  const startMutation = useMutation({
    mutationFn: () => startVehicleTrip(vehicle.id, {}),
    onSuccess: (trip) => {
      invalidate();
      // The endpoint is idempotent: a replay means a trip was already running,
      // which is worth saying out loud so the user does not think it no-oped.
      toast.success(
        trip.idempotent_replay
          ? 'This vehicle already had a running trip.'
          : 'Trip started.',
      );
    },
    onError: (cause) => toast.error(errorMessage(cause)),
  });

  const stopMutation = useMutation({
    mutationFn: () => stopVehicleTrip(vehicle.id, {}),
    onSuccess: (trip) => {
      invalidate();
      toast.success(
        trip.idempotent_replay ? 'This trip was already stopped.' : 'Trip stopped.',
      );
    },
    onError: (cause) => toast.error(errorMessage(cause)),
  });

  if (!hasPermission('operate_trips')) return null;

  const isRunning = vehicle.active_trip_id !== null;
  const isBusy = startMutation.isPending || stopMutation.isPending;
  const sizeClass = compact ? ' btn-sm' : '';

  return (
    <div className="trip-controls">
      {isRunning ? (
        <button
          type="button"
          className={'btn btn-danger' + sizeClass}
          onClick={() => stopMutation.mutate()}
          disabled={isBusy}
        >
          {stopMutation.isPending ? 'Stopping…' : 'Stop trip'}
        </button>
      ) : (
        <button
          type="button"
          className={'btn btn-primary' + sizeClass}
          onClick={() => startMutation.mutate()}
          disabled={isBusy || !vehicle.is_active}
          title={vehicle.is_active ? undefined : 'Inactive vehicles cannot start trips'}
        >
          {startMutation.isPending ? 'Starting…' : 'Start trip'}
        </button>
      )}
    </div>
  );
}

export default TripControls;
