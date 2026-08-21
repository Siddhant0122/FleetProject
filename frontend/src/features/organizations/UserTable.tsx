import Badge from '../../components/Badge';
import Spinner from '../../components/Spinner';
import EmptyState from '../../components/EmptyState';
import { formatDateTime, formatRelative, humanizeEnum } from '../../services/format';
import type { User } from '../../types/api';

interface UserTableProps {
  users: User[];
  isLoading: boolean;
  isError: boolean;
  errorText?: string;
  onRetry?: () => void;
  onEdit?: (user: User) => void;
}

export function UserTable({
  users,
  isLoading,
  isError,
  errorText,
  onRetry,
  onEdit,
}: UserTableProps): JSX.Element {
  if (isLoading) return <Spinner block label="Loading users" />;

  if (isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load users"
        description={errorText}
        onRetry={onRetry}
      />
    );
  }

  if (users.length === 0) {
    return (
      <EmptyState
        title="No users"
        description="Invite a user to give someone access to this organization."
      />
    );
  }

  return (
    <div className="table-scroll">
      <table className="data-table">
        <thead>
          <tr>
            <th scope="col">Name</th>
            <th scope="col">Email</th>
            <th scope="col">Role</th>
            <th scope="col">Status</th>
            <th scope="col">Alerts</th>
            <th scope="col">Last login</th>
            <th scope="col">Created</th>
            {onEdit ? <th scope="col" /> : null}
          </tr>
        </thead>
        <tbody>
          {users.map((user) => (
            <tr key={user.id} className={user.is_active ? undefined : 'row-muted'}>
              <td className="cell-strong">{user.full_name}</td>
              <td>{user.email}</td>
              <td>
                <Badge tone={user.role === 'SUPER_ADMIN' ? 'info' : 'neutral'}>
                  {humanizeEnum(user.role)}
                </Badge>
              </td>
              <td>
                <Badge tone={user.is_active ? 'success' : 'muted'}>
                  {user.is_active ? 'Active' : 'Disabled'}
                </Badge>
              </td>
              <td>
                <Badge tone={user.receives_alerts ? 'success' : 'muted'}>
                  {user.receives_alerts ? 'Subscribed' : 'Off'}
                </Badge>
              </td>
              <td>{formatRelative(user.last_login_at)}</td>
              <td>{formatDateTime(user.created_at)}</td>
              {onEdit ? (
                <td>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    onClick={() => onEdit(user)}
                  >
                    Edit
                  </button>
                </td>
              ) : null}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default UserTable;
