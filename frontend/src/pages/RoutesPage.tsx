import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listRoutes } from '../api/routes';
import RouteList from '../features/routes/RouteList';
import RouteUploadForm from '../features/routes/RouteUploadForm';
import Modal from '../components/Modal';
import Pagination from '../components/Pagination';
import { useAuth } from '../hooks/useAuth';
import { useOrgScope } from '../hooks/useOrgScope';
import { usePagination } from '../hooks/usePagination';
import { errorMessage } from '../utils/errors';

export function RoutesPage(): JSX.Element {
  const { hasPermission } = useAuth();
  const { organizationId } = useOrgScope();
  const pagination = usePagination();
  const [isUploading, setIsUploading] = useState(false);

  const canManage = hasPermission('manage_routes');

  const query = useQuery({
    queryKey: [
      'routes',
      { organizationId, limit: pagination.limit, offset: pagination.offset },
    ],
    queryFn: ({ signal }) =>
      listRoutes(
        {
          organization_id: organizationId,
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
          <h1>Planned routes</h1>
          <p className="page-subtitle">
            KML routes used to detect deviation during a trip.
          </p>
        </div>
        {canManage ? (
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => setIsUploading(true)}
          >
            Upload KML
          </button>
        ) : null}
      </div>

      <RouteList
        routes={query.data?.items ?? []}
        isLoading={query.isPending}
        isError={query.isError}
        errorText={query.isError ? errorMessage(query.error) : undefined}
        onRetry={() => void query.refetch()}
      />

      {query.data ? (
        <Pagination
          idPrefix="routes"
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
        open={isUploading}
        title="Upload planned route"
        onClose={() => setIsUploading(false)}
      >
        <RouteUploadForm onDone={() => setIsUploading(false)} />
      </Modal>
    </div>
  );
}

export default RoutesPage;
