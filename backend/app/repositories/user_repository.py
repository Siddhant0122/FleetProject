from __future__ import annotations

import uuid
from typing import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from app.domain.organizations.tenant import TenantScope
from app.domain.users.roles import Role
from app.models.user import User
from app.repositories.base import Page, SqlAlchemyRepository


class UserRepository(SqlAlchemyRepository):
    async def get_by_email(self, email: str) -> User | None:
        """Login lookup.

        ``func.lower(User.email)`` matches the expression of the
        ``uq_users_email_lower`` index exactly, so this is an index probe.
        Writing ``User.email.ilike(...)`` instead would produce a sequential
        scan on every login attempt — a subtle but real availability bug.
        """
        stmt = (
            select(User)
            .where(func.lower(User.email) == email.strip().lower())
            # organization is eager-loaded because the login path reads
            # ``user.organization`` twice: once to reject a deactivated tenant,
            # and once for organization_name in the response. Lazy loading it
            # raises MissingGreenlet under the async session (the async ORM
            # refuses implicit IO), and the SQLAlchemyError handler turns that
            # into an opaque 503 — so login failed with no usable diagnostic.
            .options(joinedload(User.organization))
        )
        return (await self._session.execute(stmt)).unique().scalar_one_or_none()

    async def get_by_id(self, user_id: uuid.UUID) -> User | None:
        """Unscoped by design: used only to rehydrate the *caller's own*
        identity from a verified JWT subject.  Tenant scope is then derived from
        the row that comes back, not asserted against it.
        """
        # joinedload for the same reason as get_by_email: resolve_principal
        # checks whether the tenant is still active on every authenticated
        # request, and the WebSocket handshake does the same.
        stmt = (
            select(User)
            .where(User.id == user_id)
            .options(joinedload(User.organization))
        )
        return (await self._session.execute(stmt)).unique().scalar_one_or_none()

    async def get_in_scope(
        self, user_id: uuid.UUID, scope: TenantScope
    ) -> User | None:
        """Read another user, restricted to the caller's tenant."""
        stmt = select(User).where(User.id == user_id)
        stmt = scope.apply(stmt, User.organization_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_for_organization(
        self,
        organization_id: uuid.UUID,
        *,
        limit: int,
        offset: int,
        include_inactive: bool = False,
    ) -> Page[User]:
        stmt = select(User).where(User.organization_id == organization_id)
        if not include_inactive:
            stmt = stmt.where(User.is_active.is_(True))
        stmt = stmt.order_by(User.email.asc())
        rows, total = await self._paginate(stmt, limit, offset)
        return Page(items=rows, total=total, limit=limit, offset=offset)

    async def list_alert_recipients(
        self, organization_id: uuid.UUID
    ) -> Sequence[User]:
        """Active users of a tenant who opted in to alert email.

        Called by the alert service while composing a deviation notification.
        Note it filters on the *organization of the vehicle*, so an alert can
        only ever be addressed to that tenant's own staff.
        """
        stmt = (
            select(User)
            .where(
                User.organization_id == organization_id,
                User.is_active.is_(True),
                User.receives_alerts.is_(True),
            )
            .order_by(User.email.asc())
        )
        return (await self._session.execute(stmt)).scalars().all()

    async def count_super_admins(self) -> int:
        stmt = select(func.count()).select_from(User).where(
            User.role == Role.SUPER_ADMIN.value, User.is_active.is_(True)
        )
        return int((await self._session.execute(stmt)).scalar_one())

    def add(self, user: User) -> User:
        self._session.add(user)
        return user

    async def flush(self) -> None:
        await self._session.flush()
