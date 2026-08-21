import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { getOrganization } from '../api/organizations';
import { listOrganizationUsers } from '../api/users';
import UserTable from '../features/organizations/UserTable';
import UserForm, {
  GeneratedPasswordModal,
} from '../features/organizations/UserForm';
import OrganizationForm from '../features/organizations/OrganizationForm';
import Modal from '../components/Modal';
import Pagination from '../components/Pagination';
import Badge from '../components/Badge';
import Spinner from '../components/Spinner';
import EmptyState from '../components/EmptyState';
import { usePagination } from '../hooks/usePagination';
import { errorMessage } from '../utils/errors';
import { DASH, formatDateTime } from '../services/format';
import type { User, UserCreated } from '../types/api';

export function OrganizationDetailPage(): JSX.Element {
  const { organizationId } = useParams<{ organizationId: string }>();
  const pagination = usePagination(25);

  const [includeInactive, setIncludeInactive] = useState(false);
  const [isInviting, setIsInviting] = useState(false);
  const [isEditingOrg, setIsEditingOrg] = useState(false);
  const [editingUser, setEditingUser] = useState<User | null>(null);
  /** Set once, cleared when acknowledged -- the password is never re-fetchable. */
  const [revealed, setRevealed] = useState<UserCreated | null>(null);

  const orgQuery = useQuery({
    queryKey: ['organizations', organizationId, 'detail'],
    queryFn: ({ signal }) => getOrganization(organizationId!, signal),
    enabled: organizationId !== undefined,
  });

  const usersQuery = useQuery({
    queryKey: [
      'organizations',
      organizationId,
      'users',
      { includeInactive, limit: pagination.limit, offset: pagination.offset },
    ],
    queryFn: ({ signal }) =>
      listOrganizationUsers(
        organizationId!,
        {
          include_inactive: includeInactive,
          limit: pagination.limit,
          offset: pagination.offset,
        },
        signal,
      ),
    enabled: organizationId !== undefined,
  });

  if (!organizationId) {
    return <EmptyState variant="error" title="No organization specified" />;
  }

  if (orgQuery.isPending) return <Spinner block label="Loading organization" />;

  if (orgQuery.isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load this organization"
        description={errorMessage(orgQuery.error)}
        onRetry={() => void orgQuery.refetch()}
      />
    );
  }

  const organization = orgQuery.data;

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <nav className="breadcrumb" aria-label="Breadcrumb">
            <Link to="/organizations" className="link">
              Organizations
            </Link>
            <span aria-hidden="true"> / </span>
            <span>{organization.name}</span>
          </nav>
          <h1>
            {organization.name}{' '}
            <Badge tone={organization.is_active ? 'success' : 'muted'}>
              {organization.is_active ? 'Active' : 'Inactive'}
            </Badge>
          </h1>
          <p className="page-subtitle">
            <code>{organization.slug}</code>
          </p>
        </div>

        <div className="page-header-actions">
          <button
            type="button"
            className="btn btn-secondary"
            onClick={() => setIsEditingOrg(true)}
          >
            Edit organization
          </button>
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => setIsInviting(true)}
          >
            Invite user
          </button>
        </div>
      </div>

      <section className="panel" aria-label="Organization details">
        <div className="panel-body">
          <dl className="detail-grid">
            <div>
              <dt>Contact email</dt>
              <dd>{organization.contact_email ?? DASH}</dd>
            </div>
            <div>
              <dt>Created</dt>
              <dd>{formatDateTime(organization.created_at)}</dd>
            </div>
            <div>
              <dt>Last updated</dt>
              <dd>{formatDateTime(organization.updated_at)}</dd>
            </div>
          </dl>
        </div>
      </section>

      <section className="panel" aria-label="Users">
        <div className="panel-header">
          <h2>Users</h2>
          <div className="form-field form-field-inline">
            <input
              id="org-users-include-inactive"
              type="checkbox"
              checked={includeInactive}
              onChange={(event) => {
                setIncludeInactive(event.target.checked);
                pagination.reset();
              }}
            />
            <label htmlFor="org-users-include-inactive">Include disabled</label>
          </div>
        </div>

        <div className="panel-body">
          <UserTable
            users={usersQuery.data?.items ?? []}
            isLoading={usersQuery.isPending}
            isError={usersQuery.isError}
            errorText={usersQuery.isError ? errorMessage(usersQuery.error) : undefined}
            onRetry={() => void usersQuery.refetch()}
            onEdit={(user) => setEditingUser(user)}
          />

          {usersQuery.data ? (
            <Pagination
              idPrefix="org-users"
              limit={usersQuery.data.limit}
              offset={usersQuery.data.offset}
              total={usersQuery.data.total}
              hasMore={usersQuery.data.has_more}
              onNext={pagination.next}
              onPrevious={pagination.previous}
              onLimitChange={pagination.setLimit}
            />
          ) : null}
        </div>
      </section>

      <Modal
        open={isEditingOrg}
        title="Edit organization"
        onClose={() => setIsEditingOrg(false)}
      >
        <OrganizationForm
          organization={organization}
          onDone={() => setIsEditingOrg(false)}
        />
      </Modal>

      <Modal open={isInviting} title="Invite user" onClose={() => setIsInviting(false)}>
        <UserForm
          organizationId={organizationId}
          onDone={() => setIsInviting(false)}
          // Closing the invite dialog before opening the reveal keeps the two
          // from stacking as nested dialogs.
          onCreated={(created) => {
            setIsInviting(false);
            setRevealed(created);
          }}
        />
      </Modal>

      {revealed ? (
        <GeneratedPasswordModal
          created={revealed}
          onClose={() => setRevealed(null)}
        />
      ) : null}

      <Modal
        open={editingUser !== null}
        title={editingUser ? 'Edit ' + editingUser.full_name : 'Edit user'}
        onClose={() => setEditingUser(null)}
      >
        {editingUser ? (
          <UserForm
            organizationId={organizationId}
            user={editingUser}
            onDone={() => setEditingUser(null)}
          />
        ) : null}
      </Modal>
    </div>
  );
}

export default OrganizationDetailPage;
