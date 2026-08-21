"""ORM model registry.

Importing this package is what populates ``Base.metadata``.  Alembic's
``env.py`` and the test bootstrap both import it for exactly that reason: if a
model module is never imported, its table is invisible to autogenerate and would
be silently dropped from a migration.  Keeping the list here — rather than
relying on incidental imports — makes that failure impossible.
"""

from app.models.alert import Alert
from app.models.organization import Organization
from app.models.planned_route import PlannedRoute
from app.models.route_deviation import RouteDeviation
from app.models.telemetry import TelemetryReadingRow
from app.models.trip import Trip
from app.models.user import User
from app.models.vehicle import Vehicle

__all__ = [
    "Alert",
    "Organization",
    "PlannedRoute",
    "RouteDeviation",
    "TelemetryReadingRow",
    "Trip",
    "User",
    "Vehicle",
]
