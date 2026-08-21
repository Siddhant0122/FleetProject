import { Navigate, Route, Routes } from 'react-router-dom';
import Layout from './components/Layout';
import ProtectedRoute from './components/ProtectedRoute';
import LoginPage from './pages/LoginPage';
import DashboardPage from './pages/DashboardPage';
import VehiclesPage from './pages/VehiclesPage';
import VehicleDetailPage from './pages/VehicleDetailPage';
import TripsPage from './pages/TripsPage';
import TripDetailPage from './pages/TripDetailPage';
import RoutesPage from './pages/RoutesPage';
import AlertsPage from './pages/AlertsPage';
import OrganizationsPage from './pages/OrganizationsPage';
import OrganizationDetailPage from './pages/OrganizationDetailPage';
import NotFoundPage from './pages/NotFoundPage';

/**
 * Route table. Everything except /login sits behind ProtectedRoute, which is a
 * UX guard only -- the backend authorizes every request independently.
 */
export function App(): JSX.Element {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />

      <Route
        element={
          <ProtectedRoute>
            <Layout />
          </ProtectedRoute>
        }
      >
        <Route index element={<DashboardPage />} />

        <Route path="vehicles" element={<VehiclesPage />} />
        <Route path="vehicles/:vehicleId" element={<VehicleDetailPage />} />

        <Route path="trips" element={<TripsPage />} />
        <Route path="trips/:tripId" element={<TripDetailPage />} />

        <Route path="routes" element={<RoutesPage />} />
        <Route path="alerts" element={<AlertsPage />} />

        <Route
          path="organizations"
          element={
            <ProtectedRoute requireSuperAdmin>
              <OrganizationsPage />
            </ProtectedRoute>
          }
        />
        <Route
          path="organizations/:organizationId"
          element={
            <ProtectedRoute requireSuperAdmin>
              <OrganizationDetailPage />
            </ProtectedRoute>
          }
        />

        <Route path="404" element={<NotFoundPage />} />
        <Route path="*" element={<Navigate to="/404" replace />} />
      </Route>
    </Routes>
  );
}

export default App;
