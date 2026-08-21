"""Invite-only user provisioning.

There is no public registration endpoint anywhere in this application.  Accounts
exist only because a Super Admin created them, which is the brief's onboarding
model and also the reason no email-verification flow is needed: the inviting
admin already knows who they are inviting.
"""

from __future__ import annotations

import uuid

from sqlalchemy.exc import IntegrityError

from app.core.exceptions import (
    AuthorizationError,
    ResourceConflictError,
    TenantAccessError,
)
from app.core.logging import get_logger
from app.core.security import PasswordHasher, generate_temporary_password
from app.domain.organizations.tenant import TenantScope
from app.domain.users.principal import Principal
from app.domain.users.roles import Permission, Role
from app.models.user import User
from app.repositories.organization_repository import OrganizationRepository
from app.repositories.user_repository import UserRepository

logger = get_logger(__name__)


class UserService:
    def __init__(
        self,
        users: UserRepository,
        organizations: OrganizationRepository,
        hasher: PasswordHasher,
    ) -> None:
        self._users = users
        self._organizations = organizations
        self._hasher = hasher

    async def create_user(
        self,
        *,
        principal: Principal,
        organization_id: uuid.UUID,
        email: str,
        full_name: str,
        role: Role,
        password: str | None,
        receives_alerts: bool,
    ) -> tuple[User, str | None]:
        """Create a user in an organization.

        Returns ``(user, generated_password_or_None)``.  A generated password is
        returned exactly once, in the creation response, and is never stored in
        plaintext or retrievable afterwards — the alternative (a default
        password, or emailing it) is materially worse.
        """
        principal.require(Permission.MANAGE_USERS)

        # Defence in depth.  The role validator already rejects SUPER_ADMIN, but
        # this service is also callable from the seed script and a future CLI, so
        # the invariant is enforced where it belongs rather than only at the edge.
        if role is Role.SUPER_ADMIN:
            raise AuthorizationError(
                "Super admin accounts cannot be created through this path."
            )

        organization = await self._organizations.get_by_id(organization_id)
        if organization is None:
            raise TenantAccessError("Organization not found.")

        generated: str | None = None
        if password is None:
            generated = generate_temporary_password()
            password = generated

        user = User(
            organization_id=organization_id,
            email=email.strip().lower(),
            password_hash=self._hasher.hash(password),
            full_name=full_name.strip(),
            role=role.value,
            receives_alerts=receives_alerts,
        )
        self._users.add(user)
        try:
            await self._users.flush()
        except IntegrityError as exc:
            detail = str(getattr(exc, "orig", exc))
            if "uq_users_email_lower" in detail:
                # Deliberately does not say *which* organization holds the
                # address: email uniqueness is global, so revealing the tenant
                # would leak the existence of another customer's account to
                # whoever is inviting.
                raise ResourceConflictError(
                    "An account with this email address already exists."
                ) from exc
            raise

        logger.info(
            "user created",
            extra={
                "user_id": str(user.id),
                "organization_id": str(organization_id),
                "role": role.value,
                "password_generated": generated is not None,
                "created_by": str(principal.user_id),
            },
        )
        return user, generated

    async def update_user(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        user_id: uuid.UUID,
        full_name: str | None,
        role: Role | None,
        is_active: bool | None,
        receives_alerts: bool | None,
    ) -> User:
        principal.require(Permission.MANAGE_USERS)

        user = await self._users.get_in_scope(user_id, scope)
        if user is None:
            raise TenantAccessError("User not found.")

        # A super admin's own record must not be editable through the
        # tenant-scoped user endpoints: the users table CHECK would reject an
        # org-scoped super admin anyway, but failing with a clear authorization
        # error beats a database constraint violation surfacing as a 500.
        if user.role == Role.SUPER_ADMIN.value:
            raise AuthorizationError("Super admin accounts cannot be modified here.")

        if role is Role.SUPER_ADMIN:
            raise AuthorizationError("Cannot promote a user to super admin.")

        if full_name is not None:
            user.full_name = full_name.strip()
        if role is not None:
            user.role = role.value
        if receives_alerts is not None:
            user.receives_alerts = receives_alerts
        if is_active is not None:
            # Self-lockout guard: an admin deactivating their own account would
            # be immediately unable to undo it.
            if not is_active and principal.user_id == user.id:
                raise AuthorizationError("You cannot deactivate your own account.")
            user.is_active = is_active

        logger.info(
            "user updated",
            extra={"user_id": str(user.id), "updated_by": str(principal.user_id)},
        )
        return user

    async def list_for_organization(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        organization_id: uuid.UUID,
        limit: int,
        offset: int,
        include_inactive: bool,
    ):
        """List a tenant's users.

        ``scope.narrow_to`` is the single check that both permits a super admin
        to inspect any organization and prevents an org user from naming someone
        else's — the same code path for both, so there is no branch to get wrong.
        """
        principal.require(Permission.READ_FLEET)
        scope.narrow_to(organization_id)
        return await self._users.list_for_organization(
            organization_id,
            limit=limit,
            offset=offset,
            include_inactive=include_inactive,
        )
