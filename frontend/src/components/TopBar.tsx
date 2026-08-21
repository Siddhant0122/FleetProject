import { useNavigate } from 'react-router-dom';
import { useAuth } from '../hooks/useAuth';
import OrgSelector from '../features/organizations/OrgSelector';
import Badge from './Badge';
import { humanizeEnum } from '../services/format';

export function TopBar(): JSX.Element {
  const { user, logout } = useAuth();
  const navigate = useNavigate();

  const handleLogout = (): void => {
    logout();
    navigate('/login', { replace: true });
  };

  return (
    <header className="topbar">
      <div className="topbar-left">
        <OrgSelector />
      </div>

      <div className="topbar-right">
        {user ? (
          <>
            <div className="topbar-user">
              <span className="topbar-user-name">{user.full_name}</span>
              <span className="topbar-user-meta">
                {user.organization_name ?? 'All organizations'}
              </span>
            </div>
            <Badge tone={user.role === 'SUPER_ADMIN' ? 'info' : 'neutral'}>
              {humanizeEnum(user.role)}
            </Badge>
          </>
        ) : null}

        <button type="button" className="btn btn-secondary" onClick={handleLogout}>
          Sign out
        </button>
      </div>
    </header>
  );
}

export default TopBar;
