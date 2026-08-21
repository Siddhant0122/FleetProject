import { Outlet } from 'react-router-dom';
import Sidebar from './Sidebar';
import TopBar from './TopBar';
import ErrorBoundary from './ErrorBoundary';

/**
 * App chrome for every authenticated route. The boundary sits inside the shell
 * so a crashing page keeps the nav usable and the user can click elsewhere.
 */
export function Layout(): JSX.Element {
  return (
    <div className="layout">
      <Sidebar />
      <div className="layout-main">
        <TopBar />
        <main className="layout-content" id="main-content">
          <ErrorBoundary>
            <Outlet />
          </ErrorBoundary>
        </main>
      </div>
    </div>
  );
}

export default Layout;
