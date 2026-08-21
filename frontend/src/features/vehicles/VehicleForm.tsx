import { useState, type FormEvent } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { createVehicle, updateVehicle } from '../../api/vehicles';
import { useToast } from '../../components/Toast';
import { useOrgScope } from '../../hooks/useOrgScope';
import { errorMessage } from '../../utils/errors';
import type { Vehicle } from '../../types/api';

interface VehicleFormProps {
  /** Present for edit, absent for create. */
  vehicle?: Vehicle;
  onDone: () => void;
}

export function VehicleForm({ vehicle, onDone }: VehicleFormProps): JSX.Element {
  const isEdit = vehicle !== undefined;
  const queryClient = useQueryClient();
  const toast = useToast();
  const { organizationId, canSelectOrg } = useOrgScope();

  const [deviceCode, setDeviceCode] = useState(vehicle?.device_code ?? '');
  const [name, setName] = useState(vehicle?.name ?? '');
  const [make, setMake] = useState(vehicle?.make ?? '');
  const [model, setModel] = useState(vehicle?.model ?? '');
  const [licensePlate, setLicensePlate] = useState(vehicle?.license_plate ?? '');
  const [isActive, setIsActive] = useState(vehicle?.is_active ?? true);
  const [error, setError] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: async () => {
      if (isEdit) {
        return updateVehicle(vehicle.id, {
          name,
          // Empty strings mean "cleared"; the contract's optional fields are
          // nullable, so send undefined rather than "" to leave them alone.
          make: make.length > 0 ? make : undefined,
          model: model.length > 0 ? model : undefined,
          license_plate: licensePlate.length > 0 ? licensePlate : undefined,
          is_active: isActive,
        });
      }
      return createVehicle({
        device_code: deviceCode,
        name,
        make: make.length > 0 ? make : undefined,
        model: model.length > 0 ? model : undefined,
        license_plate: licensePlate.length > 0 ? licensePlate : undefined,
        // Only super admins may target another tenant; for everyone else the
        // server derives the org from the token.
        organization_id: canSelectOrg && organizationId ? organizationId : undefined,
      });
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['vehicles'] });
      void queryClient.invalidateQueries({ queryKey: ['fleet-snapshot'] });
      toast.success(isEdit ? 'Vehicle updated.' : 'Vehicle created.');
      onDone();
    },
    onError: (cause) => setError(errorMessage(cause)),
  });

  const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    setError(null);
    mutation.mutate();
  };

  const missingRequired =
    name.trim().length === 0 || (!isEdit && deviceCode.trim().length === 0);

  return (
    <form className="stacked-form" onSubmit={handleSubmit} noValidate>
      {error ? (
        <div className="form-error" role="alert">
          {error}
        </div>
      ) : null}

      {!isEdit ? (
        <div className="form-field">
          <label htmlFor="vehicle-device-code">Device code</label>
          <input
            id="vehicle-device-code"
            type="text"
            required
            value={deviceCode}
            onChange={(event) => setDeviceCode(event.target.value)}
          />
          <p className="form-hint">
            Must match the identifier the device publishes telemetry under.
            Cannot be changed later.
          </p>
        </div>
      ) : null}

      <div className="form-field">
        <label htmlFor="vehicle-name">Name</label>
        <input
          id="vehicle-name"
          type="text"
          required
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </div>

      <div className="form-row">
        <div className="form-field">
          <label htmlFor="vehicle-make">Make</label>
          <input
            id="vehicle-make"
            type="text"
            value={make}
            onChange={(event) => setMake(event.target.value)}
          />
        </div>
        <div className="form-field">
          <label htmlFor="vehicle-model">Model</label>
          <input
            id="vehicle-model"
            type="text"
            value={model}
            onChange={(event) => setModel(event.target.value)}
          />
        </div>
      </div>

      <div className="form-field">
        <label htmlFor="vehicle-plate">License plate</label>
        <input
          id="vehicle-plate"
          type="text"
          value={licensePlate}
          onChange={(event) => setLicensePlate(event.target.value)}
        />
      </div>

      {isEdit ? (
        <div className="form-field form-field-inline">
          <input
            id="vehicle-active"
            type="checkbox"
            checked={isActive}
            onChange={(event) => setIsActive(event.target.checked)}
          />
          <label htmlFor="vehicle-active">Active</label>
        </div>
      ) : null}

      <div className="form-actions">
        <button type="button" className="btn btn-secondary" onClick={onDone}>
          Cancel
        </button>
        <button
          type="submit"
          className="btn btn-primary"
          disabled={mutation.isPending || missingRequired}
        >
          {mutation.isPending ? 'Saving…' : isEdit ? 'Save changes' : 'Create vehicle'}
        </button>
      </div>
    </form>
  );
}

export default VehicleForm;
