"""Tenant scope — the isolation primitive.

These are the most important unit tests in the suite: ``TenantScope`` is the one
object that decides which organization's rows a query may return, so a bug here
is a cross-tenant data leak rather than a malfunction.
"""

from __future__ import annotations

import uuid

import pytest

from app.core.exceptions import AuthorizationError, TenantAccessError
from app.domain.organizations.tenant import TenantScope
from app.domain.users.principal import Principal
from app.domain.users.roles import Permission, Role


class TestConstructionFromPrincipal:
    def test_org_user_gets_their_own_organization(
        self, org_a_user: Principal, org_a_id: uuid.UUID
    ) -> None:
        scope = TenantScope.from_principal(org_a_user)
        assert scope.organization_id == org_a_id
        assert scope.is_unrestricted is False

    def test_super_admin_gets_unrestricted(self, super_admin: Principal) -> None:
        scope = TenantScope.from_principal(super_admin)
        assert scope.is_unrestricted is True
        assert scope.organization_id is None

    def test_org_admin_is_still_tenant_scoped(self, org_a_admin: Principal) -> None:
        """ORG_ADMIN administers *its own* fleet, not the platform.  If this ever
        returned an unrestricted scope, every tenant admin would see every
        tenant.
        """
        scope = TenantScope.from_principal(org_a_admin)
        assert scope.is_unrestricted is False
        assert scope.organization_id == org_a_admin.organization_id


class TestNarrowing:
    """``narrow_to`` is how the super-admin organization selector works, and the
    only place a client-supplied organization id is consulted at all.
    """

    def test_super_admin_can_narrow_to_any_organization(
        self, super_admin: Principal, org_b_id: uuid.UUID
    ) -> None:
        scope = TenantScope.from_principal(super_admin).narrow_to(org_b_id)
        assert scope.organization_id == org_b_id
        assert scope.is_unrestricted is False

    def test_org_user_narrowing_to_own_org_is_a_noop(
        self, org_a_user: Principal, org_a_id: uuid.UUID
    ) -> None:
        scope = TenantScope.from_principal(org_a_user)
        assert scope.narrow_to(org_a_id) == scope

    def test_org_user_cannot_narrow_to_another_organization(
        self, org_a_user: Principal, org_b_id: uuid.UUID
    ) -> None:
        """The core requirement: a client-supplied organization_id can never
        override the one in the authenticated context.
        """
        scope = TenantScope.from_principal(org_a_user)
        with pytest.raises(TenantAccessError):
            scope.narrow_to(org_b_id)

    def test_the_rejection_is_404_shaped_not_403(
        self, org_a_user: Principal, org_b_id: uuid.UUID
    ) -> None:
        """403 would confirm the organization exists, letting one tenant
        enumerate others' ids.  404 is indistinguishable from "no such thing".
        """
        scope = TenantScope.from_principal(org_a_user)
        with pytest.raises(TenantAccessError) as exc_info:
            scope.narrow_to(org_b_id)
        assert exc_info.value.status_code == 404
        assert exc_info.value.error_code == "resource_not_found"

    def test_narrowing_never_widens(
        self, org_a_user: Principal, org_a_id: uuid.UUID
    ) -> None:
        """Repeated narrowing cannot escape the original tenant, no matter the
        order of calls.
        """
        scope = TenantScope.from_principal(org_a_user).narrow_to(org_a_id)
        assert scope.organization_id == org_a_id
        assert scope.is_unrestricted is False


class TestOwnershipAssertions:
    def test_allows_own_organization(self, org_a_id: uuid.UUID) -> None:
        assert TenantScope.for_organization(org_a_id).allows(org_a_id) is True

    def test_denies_other_organization(
        self, org_a_id: uuid.UUID, org_b_id: uuid.UUID
    ) -> None:
        assert TenantScope.for_organization(org_a_id).allows(org_b_id) is False

    def test_unrestricted_allows_everything(self, org_b_id: uuid.UUID) -> None:
        assert TenantScope.all_organizations().allows(org_b_id) is True

    def test_require_allows_raises_for_foreign_rows(
        self, org_a_id: uuid.UUID, org_b_id: uuid.UUID
    ) -> None:
        """``require_allows`` is the defence-in-depth check used after a locking
        read by primary key, where the tenant predicate could not be in the
        WHERE clause (a non-matching predicate would leave the row unlocked).
        """
        scope = TenantScope.for_organization(org_a_id)
        scope.require_allows(org_a_id)  # must not raise
        with pytest.raises(TenantAccessError):
            scope.require_allows(org_b_id)


class TestSingleOrganizationRequirement:
    def test_org_scope_yields_its_organization(self, org_a_id: uuid.UUID) -> None:
        scope = TenantScope.for_organization(org_a_id)
        assert scope.require_single_organization() == org_a_id

    def test_unrestricted_scope_cannot_target_a_write(self) -> None:
        """A super admin creating a vehicle must say which fleet it joins.
        Defaulting (to "the first organization", or to null) is how cross-tenant
        writes happen.
        """
        with pytest.raises(AuthorizationError, match="single target organization"):
            TenantScope.all_organizations().require_single_organization()


class TestImmutability:
    def test_scope_is_frozen(self, org_a_id: uuid.UUID) -> None:
        """A mutable scope could be widened in place by any code holding a
        reference, after the authorization decision was made.
        """
        scope = TenantScope.for_organization(org_a_id)
        with pytest.raises((AttributeError, TypeError)):
            scope.organization_id = None  # type: ignore[misc]

    def test_narrow_returns_a_new_instance(
        self, super_admin: Principal, org_a_id: uuid.UUID
    ) -> None:
        original = TenantScope.from_principal(super_admin)
        narrowed = original.narrow_to(org_a_id)
        assert original.is_unrestricted is True  # unchanged
        assert narrowed.organization_id == org_a_id


class TestPrincipalPermissions:
    def test_org_user_cannot_manage_organizations(self, org_a_user: Principal) -> None:
        assert org_a_user.can(Permission.MANAGE_ORGANIZATIONS) is False
        with pytest.raises(AuthorizationError):
            org_a_user.require(Permission.MANAGE_ORGANIZATIONS)

    def test_org_user_cannot_manage_vehicles(self, org_a_user: Principal) -> None:
        """Adding a vehicle is a fleet-administration action; a plain user
        operates trips but does not change the fleet roster.
        """
        assert org_a_user.can(Permission.MANAGE_VEHICLES) is False

    def test_org_user_can_operate_trips_and_read(self, org_a_user: Principal) -> None:
        assert org_a_user.can(Permission.OPERATE_TRIPS) is True
        assert org_a_user.can(Permission.READ_FLEET) is True
        assert org_a_user.can(Permission.EXPORT_DATA) is True

    def test_org_admin_can_manage_its_fleet_but_not_the_platform(
        self, org_a_admin: Principal
    ) -> None:
        assert org_a_admin.can(Permission.MANAGE_VEHICLES) is True
        assert org_a_admin.can(Permission.MANAGE_ROUTES) is True
        assert org_a_admin.can(Permission.MANAGE_ORGANIZATIONS) is False
        assert org_a_admin.can(Permission.MANAGE_USERS) is False

    def test_super_admin_has_every_permission(self, super_admin: Principal) -> None:
        for permission in Permission:
            assert super_admin.can(permission) is True, permission

    def test_system_principal_is_super_admin_with_no_user(self) -> None:
        """Workers act as the system principal.  It must be unconstructible from
        client input — it is only reachable from server-side code.
        """
        system = Principal.system()
        assert system.is_system is True
        assert system.user_id is None
        assert system.role is Role.SUPER_ADMIN
        assert TenantScope.from_principal(system).is_unrestricted is True
