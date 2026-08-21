"""Organization (tenant) administration.

Only a Super Admin reaches these operations; the permission is asserted here
rather than trusted from the route, so the service is safe to call from a CLI or
a future admin worker without re-implementing the check.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import ResourceConflictError, ResourceNotFoundError
from app.core.logging import get_logger
from app.domain.trips.state_machine import TripStatus
from app.domain.users.principal import Principal
from app.domain.users.roles import Permission
from app.models.organization import Organization
from app.models.trip import Trip
from app.models.user import User
from app.models.vehicle import Vehicle
from app.repositories.base import Page
from app.repositories.organization_repository import OrganizationRepository

logger = get_logger(__name__)


class OrganizationService:
    def __init__(self, organizations: OrganizationRepository) -> None:
        self._organizations = organizations

    async def create(
        self,
        *,
        principal: Principal,
        name: str,
        slug: str,
        contact_email: str | None,
    ) -> Organization:
        principal.require(Permission.MANAGE_ORGANIZATIONS)

        organization = Organization(
            name=name.strip(), slug=slug.strip().lower(), contact_email=contact_email
        )
        self._organizations.add(organization)
        try:
            await self._organizations.flush()
        except IntegrityError as exc:
            # Rely on the unique constraint rather than a pre-check SELECT: two
            # concurrent creates with the same slug would both pass a pre-check
            # and one would then fail confusingly at commit.  Catching the
            # constraint is both correct and one query cheaper.
            if "organizations_slug_key" in str(getattr(exc, "orig", exc)) or "slug" in str(
                getattr(exc, "orig", exc)
            ):
                raise ResourceConflictError(
                    f"An organization with slug '{slug}' already exists."
                ) from exc
            raise

        logger.info(
            "organization created",
            extra={"organization_id": str(organization.id), "slug": organization.slug},
        )
        return organization

    async def update(
        self,
        *,
        principal: Principal,
        organization_id: uuid.UUID,
        name: str | None,
        contact_email: str | None,
        is_active: bool | None,
    ) -> Organization:
        principal.require(Permission.MANAGE_ORGANIZATIONS)

        organization = await self._organizations.get_by_id(organization_id)
        if organization is None:
            raise ResourceNotFoundError("Organization not found.")

        if name is not None:
            organization.name = name.strip()
        if contact_email is not None:
            organization.contact_email = contact_email
        if is_active is not None:
            organization.is_active = is_active
            # Worth logging loudly: deactivating a tenant locks out every one of
            # its users on their next request, which is the sort of change an
            # operator will want to find in an audit trail afterwards.
            logger.warning(
                "organization active state changed",
                extra={
                    "organization_id": str(organization_id),
                    "is_active": is_active,
                },
            )
        return organization

    async def get(
        self, *, principal: Principal, organization_id: uuid.UUID
    ) -> Organization:
        """Read one organization.

        A super admin may read any; an org user may read only its own.  The
        comparison is against the principal's own organization id, so there is
        no path by which an org user reads another tenant's record.
        """
        if not principal.is_super_admin:
            if principal.organization_id != organization_id:
                raise ResourceNotFoundError("Organization not found.")
        organization = await self._organizations.get_by_id(organization_id)
        if organization is None:
            raise ResourceNotFoundError("Organization not found.")
        return organization

    async def list_with_counts(
        self, *, principal: Principal, limit: int, offset: int, include_inactive: bool
    ) -> tuple[Page[Organization], dict[uuid.UUID, dict[str, int]]]:
        """Organizations plus per-tenant counts for the admin overview.

        The counts are three grouped aggregate queries for the whole page, not
        three queries per row.  At a few hundred tenants the N+1 version is the
        difference between one fast page and a timeout, and it is the kind of
        regression that only shows up in production.
        """
        principal.require(Permission.VIEW_ALL_ORGANIZATIONS)
        page = await self._organizations.list_all(
            limit=limit, offset=offset, include_inactive=include_inactive
        )
        ids = [organization.id for organization in page.items]
        return page, await self._counts_for(ids)

    async def _counts_for(
        self, organization_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, int]]:
        counts: dict[uuid.UUID, dict[str, int]] = {
            organization_id: {"user_count": 0, "vehicle_count": 0, "active_trip_count": 0}
            for organization_id in organization_ids
        }
        if not organization_ids:
            return counts

        session = self._organizations.session

        user_rows = await session.execute(
            select(User.organization_id, func.count())
            .where(User.organization_id.in_(organization_ids), User.is_active.is_(True))
            .group_by(User.organization_id)
        )
        for organization_id, count in user_rows:
            counts[organization_id]["user_count"] = int(count)

        vehicle_rows = await session.execute(
            select(Vehicle.organization_id, func.count())
            .where(
                Vehicle.organization_id.in_(organization_ids),
                Vehicle.is_active.is_(True),
            )
            .group_by(Vehicle.organization_id)
        )
        for organization_id, count in vehicle_rows:
            counts[organization_id]["vehicle_count"] = int(count)

        trip_rows = await session.execute(
            select(Trip.organization_id, func.count())
            .where(
                Trip.organization_id.in_(organization_ids),
                Trip.status == TripStatus.RUNNING.value,
            )
            .group_by(Trip.organization_id)
        )
        for organization_id, count in trip_rows:
            counts[organization_id]["active_trip_count"] = int(count)

        return counts
