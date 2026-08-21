import { Link } from 'react-router-dom';
import Badge from '../../components/Badge';
import Spinner from '../../components/Spinner';
import EmptyState from '../../components/EmptyState';
import { DASH, formatDateTime, formatNumber } from '../../services/format';
import type { OrganizationSummary } from '../../types/api';

interface OrganizationTableProps {
  organizations: OrganizationSummary[];
  isLoading: boolean;
  isError: boolean;
  errorText?: string;
  onRetry?: () => void;
  onEdit?: (organization: OrganizationSummary) => void;
}

export function OrganizationTable({
  organizations,
  isLoading,
  isError,
  errorText,
  onRetry,
  onEdit,
}: OrganizationTableProps): JSX.Element {
  if (isLoading) return <Spinner block label="Loading organizations" />;

  if (isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load organizations"
        description={errorText}
        onRetry={onRetry}
      />
    );
  }

  if (organizations.length === 0) {
    return (
      <EmptyState
        title="No organizations"
        description="Create an organization to start onboarding a tenant."
      />
    );
  }

  return (
    <div className="table-scroll">
      <table className="data-table">
        <thead>
          <tr>
            <th scope="col">Name</th>
            <th scope="col">Slug</th>
            <th scope="col">Status</th>
            <th scope="col">Users</th>
            <th scope="col">Vehicles</th>
            <th scope="col">Active trips</th>
            <th scope="col">Contact</th>
            <th scope="col">Created</th>
            <th scope="col" />
          </tr>
        </thead>
        <tbody>
          {organizations.map((org) => (
            <tr key={org.id} className={org.is_active ? undefined : 'row-muted'}>
              <td>
                <Link to={'/organizations/' + org.id} className="link link-strong">
                  {org.name}
                </Link>
              </td>
              <td>
                <code>{org.slug}</code>
              </td>
              <td>
                <Badge tone={org.is_active ? 'success' : 'muted'}>
                  {org.is_active ? 'Active' : 'Inactive'}
                </Badge>
              </td>
              <td>{formatNumber(org.user_count)}</td>
              <td>{formatNumber(org.vehicle_count)}</td>
              <td>{formatNumber(org.active_trip_count)}</td>
              <td>{org.contact_email ?? DASH}</td>
              <td>{formatDateTime(org.created_at)}</td>
              <td>
                <div className="row-actions">
                  <Link
                    to={'/organizations/' + org.id}
                    className="btn btn-secondary btn-sm"
                  >
                    Open
                  </Link>
                  {onEdit ? (
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={() => onEdit(org)}
                    >
                      Edit
                    </button>
                  ) : null}
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default OrganizationTable;
