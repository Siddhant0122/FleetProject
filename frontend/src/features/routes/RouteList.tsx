import { useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { deleteRoute } from '../../api/routes';
import Spinner from '../../components/Spinner';
import EmptyState from '../../components/EmptyState';
import Modal from '../../components/Modal';
import { useToast } from '../../components/Toast';
import { useAuth } from '../../hooks/useAuth';
import { errorMessage } from '../../utils/errors';
import {
  DASH,
  formatDateTime,
  formatDistance,
  formatNumber,
} from '../../services/format';
import type { Route } from '../../types/api';

interface RouteListProps {
  routes: Route[];
  isLoading: boolean;
  isError: boolean;
  errorText?: string;
  onRetry?: () => void;
}

export function RouteList({
  routes,
  isLoading,
  isError,
  errorText,
  onRetry,
}: RouteListProps): JSX.Element {
  const { hasPermission } = useAuth();
  const queryClient = useQueryClient();
  const toast = useToast();
  const [pendingDelete, setPendingDelete] = useState<Route | null>(null);
  const canManage = hasPermission('manage_routes');

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteRoute(id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['routes'] });
      toast.success('Route deleted.');
      setPendingDelete(null);
    },
    onError: (cause) => {
      // A route attached to trips is likely to be rejected; show the reason
      // rather than silently closing the dialog.
      toast.error(errorMessage(cause));
      setPendingDelete(null);
    },
  });

  if (isLoading) return <Spinner block label="Loading routes" />;

  if (isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load routes"
        description={errorText}
        onRetry={onRetry}
      />
    );
  }

  if (routes.length === 0) {
    return (
      <EmptyState
        title="No routes uploaded"
        description="Upload a KML file to define a planned route for deviation monitoring."
      />
    );
  }

  return (
    <>
      <div className="table-scroll">
        <table className="data-table">
          <thead>
            <tr>
              <th scope="col">Name</th>
              <th scope="col">Points</th>
              <th scope="col">Length</th>
              <th scope="col">Source</th>
              <th scope="col">Uploaded</th>
              {canManage ? <th scope="col" /> : null}
            </tr>
          </thead>
          <tbody>
            {routes.map((route) => (
              <tr key={route.id}>
                <td>
                  <span className="cell-strong">{route.name}</span>
                  {route.description ? (
                    <div className="cell-sub">{route.description}</div>
                  ) : null}
                </td>
                <td>{formatNumber(route.point_count)}</td>
                <td>{formatDistance(route.total_length_meters)}</td>
                <td>
                  {route.source_filename ? (
                    <code>{route.source_filename}</code>
                  ) : (
                    DASH
                  )}
                  <div className="cell-sub">{route.source_format}</div>
                </td>
                <td>{formatDateTime(route.created_at)}</td>
                {canManage ? (
                  <td>
                    <button
                      type="button"
                      className="btn btn-danger btn-sm"
                      onClick={() => setPendingDelete(route)}
                    >
                      Delete
                    </button>
                  </td>
                ) : null}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <Modal
        open={pendingDelete !== null}
        title="Delete route"
        onClose={() => setPendingDelete(null)}
        footer={
          <>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => setPendingDelete(null)}
            >
              Cancel
            </button>
            <button
              type="button"
              className="btn btn-danger"
              disabled={deleteMutation.isPending}
              onClick={() => {
                if (pendingDelete) deleteMutation.mutate(pendingDelete.id);
              }}
            >
              {deleteMutation.isPending ? 'Deleting…' : 'Delete route'}
            </button>
          </>
        }
      >
        <p>
          Delete <strong>{pendingDelete?.name}</strong>? Trips already monitored
          against this route keep their recorded deviations.
        </p>
      </Modal>
    </>
  );
}

export default RouteList;
