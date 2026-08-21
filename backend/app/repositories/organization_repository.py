from __future__ import annotations

import uuid
from typing import Sequence

from sqlalchemy import select

from app.models.organization import Organization
from app.repositories.base import Page, SqlAlchemyRepository


class OrganizationRepository(SqlAlchemyRepository):
    """Organizations are the tenant boundary itself, so they are the one entity
    with no ``TenantScope`` parameter: only a super admin ever lists them, and
    an org-scoped user reads its *own* organization through
    ``get_by_id_for_member`` which takes the caller's org id directly.
    """

    async def get_by_id(self, organization_id: uuid.UUID) -> Organization | None:
        return await self._session.get(Organization, organization_id)

    async def get_by_slug(self, slug: str) -> Organization | None:
        stmt = select(Organization).where(Organization.slug == slug.lower())
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_by_id_for_member(
        self, organization_id: uuid.UUID, member_organization_id: uuid.UUID
    ) -> Organization | None:
        """Read one's own organization.  Mismatched ids return ``None``, which
        the service turns into 404 — never a 403 that would confirm existence.
        """
        if organization_id != member_organization_id:
            return None
        return await self.get_by_id(organization_id)

    async def list_all(
        self, *, limit: int, offset: int, include_inactive: bool = False
    ) -> Page[Organization]:
        stmt = select(Organization)
        if not include_inactive:
            stmt = stmt.where(Organization.is_active.is_(True))
        stmt = stmt.order_by(Organization.name.asc())
        rows, total = await self._paginate(stmt, limit, offset)
        return Page(items=rows, total=total, limit=limit, offset=offset)

    async def list_by_ids(
        self, organization_ids: Sequence[uuid.UUID]
    ) -> Sequence[Organization]:
        if not organization_ids:
            return []
        stmt = select(Organization).where(Organization.id.in_(organization_ids))
        return (await self._session.execute(stmt)).scalars().all()

    def add(self, organization: Organization) -> Organization:
        self._session.add(organization)
        return organization

    async def flush(self) -> None:
        """Push pending INSERTs so server defaults (ids) are populated.

        Explicit rather than autoflush: a service needs to know exactly when a
        unique-constraint violation can surface, because that is the point at
        which it must catch ``IntegrityError``.
        """
        await self._session.flush()
