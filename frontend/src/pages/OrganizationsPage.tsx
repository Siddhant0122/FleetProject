import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listOrganizations } from '../api/organizations';
import OrganizationTable from '../features/organizations/OrganizationTable';
import OrganizationForm from '../features/organizations/OrganizationForm';
import Modal from '../components/Modal';
import Pagination from '../components/Pagination';
import { usePagination } from '../hooks/usePagination';
import { errorMessage } from '../utils/errors';
import type { OrganizationSummary } from '../types/api';

export function OrganizationsPage(): JSX.Element {
  const pagination = usePagination();
  const [includeInactive, setIncludeInactive] = useState(false);
  const [isCreating, setIsCreating] = useState(false);
  const [editing, setEditing] = useState<OrganizationSummary | null>(null);

  const query = useQuery({
    queryKey: [
      'organizations',
      { includeInactive, limit: pagination.limit, offset: pagination.offset },
    ],
    queryFn: ({ signal }) =>
      listOrganizations(
        {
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
          <h1>Organizations</h1>
          <p className="page-subtitle">Tenants on the platform.</p>
        </div>
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => setIsCreating(true)}
        >
          New organization
        </button>
      </div>

      <div className="toolbar">
        <div className="form-field form-field-inline">
          <input
            id="org-include-inactive"
            type="checkbox"
            checked={includeInactive}
            onChange={(event) => {
              setIncludeInactive(event.target.checked);
              pagination.reset();
            }}
          />
          <label htmlFor="org-include-inactive">Include inactive</label>
        </div>
      </div>

      <OrganizationTable
        organizations={query.data?.items ?? []}
        isLoading={query.isPending}
        isError={query.isError}
        errorText={query.isError ? errorMessage(query.error) : undefined}
        onRetry={() => void query.refetch()}
        onEdit={(organization) => setEditing(organization)}
      />

      {query.data ? (
        <Pagination
          idPrefix="organizations"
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
        title="New organization"
        onClose={() => setIsCreating(false)}
      >
        <OrganizationForm onDone={() => setIsCreating(false)} />
      </Modal>

      <Modal
        open={editing !== null}
        title={editing ? 'Edit ' + editing.name : 'Edit organization'}
        onClose={() => setEditing(null)}
      >
        {editing ? (
          <OrganizationForm organization={editing} onDone={() => setEditing(null)} />
        ) : null}
      </Modal>
    </div>
  );
}

export default OrganizationsPage;
