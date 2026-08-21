import { NavLink } from 'react-router-dom';
import { useAuth } from '../hooks/useAuth';
import type { Permission } from '../types/api';

interface NavItem {
  to: string;
  label: string;
  /** Hidden unless the user holds this permission (UX only -- see ProtectedRoute). */
  permission?: Permission;
  superAdminOnly?: boolean;
}

const NAV_ITEMS: NavItem[] = [
  { to: '/', label: 'Dashboard' },
  { to: '/vehicles', label: 'Vehicles' },
  { to: '/trips', label: 'Trips' },
  { to: '/routes', label: 'Routes' },
  { to: '/alerts', label: 'Alerts' },
  { to: '/organizations', label: 'Organizations', superAdminOnly: true },
];

export function Sidebar(): JSX.Element {
  const { hasPermission, isSuperAdmin } = useAuth();

  const visible = NAV_ITEMS.filter((item) => {
    if (item.superAdminOnly && !isSuperAdmin) return false;
    if (item.permission && !hasPermission(item.permission)) return false;
    return true;
  });

  return (
    <nav className="sidebar" aria-label="Main navigation">
      <div className="sidebar-brand">
        <span className="sidebar-brand-mark" aria-hidden="true" />
        <span className="sidebar-brand-text">Fleet Telemetry</span>
      </div>

      <ul className="sidebar-nav">
        {visible.map((item) => (
          <li key={item.to}>
            <NavLink
              to={item.to}
              // `end` on the index route stops it matching every child path.
              end={item.to === '/'}
              className={({ isActive }) =>
                isActive ? 'sidebar-link sidebar-link-active' : 'sidebar-link'
              }
            >
              {item.label}
            </NavLink>
          </li>
        ))}
      </ul>
    </nav>
  );
}

export default Sidebar;
