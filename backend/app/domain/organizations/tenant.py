"""Tenant scope — the one place multi-tenant isolation is decided.

The problem with per-route tenant checks
----------------------------------------
The obvious implementation is ``WHERE organization_id = current_user.org`` in
every query.  It works right up until the day someone adds an endpoint and
forgets, and there is no test that fails, because the endpoint returns *more*
data rather than less.  Tenant isolation implemented by convention degrades
monotonically as the codebase grows.

So isolation here is a **value object that must be supplied to read the data**.
``TenantScope`` answers exactly one question — "which organizations may this
principal touch?" — and every repository query goes through
``scope.apply(stmt)``.  The consequences:

* A repository method cannot be called without deciding scope; there is no
  ``get(id)`` overload that skips it (see ``repositories/base.py``).
* Widening scope requires constructing ``TenantScope.all_organizations()``,
  which is only reachable from a super-admin principal — a single, greppable,
  test-covered line rather than a missing WHERE clause somewhere.
* A normal user's scope comes from the JWT ``org`` claim only.  A request that
  supplies ``organization_id`` in a body or query string is *narrowing* input at
  best; it can never widen (``narrow_to`` raises for a non-super-admin asking
  for a different org).

Why a value object rather than PostgreSQL Row-Level Security
------------------------------------------------------------
RLS with ``SET LOCAL app.current_org`` is a stronger guarantee — it holds even
for a hand-written query — and is the right answer at large scale.  It was not
chosen here because it requires a per-request ``SET LOCAL`` that interacts badly
with connection pooling in transaction mode (PgBouncer), and because the policy
would then live in migrations, split away from the code that reasons about it.
The upgrade path is additive: RLS policies can be layered *under* this without
changing a line of service code, which is the recommended step if this platform
ever hosts tenants who require database-enforced separation.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar

from app.core.exceptions import AuthorizationError, TenantAccessError

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.sql import Select

    from app.domain.users.principal import Principal

_S = TypeVar("_S", bound="Select")


@dataclass(frozen=True, slots=True)
class TenantScope:
    """Which organizations a query may return rows from.

    ``organization_id is None`` means *all organizations* and is only
    constructible from a super-admin principal.
    """

    organization_id: uuid.UUID | None

    # ------------------------------------------------------------------ #
    # Construction
    # ------------------------------------------------------------------ #
    @classmethod
    def for_organization(cls, organization_id: uuid.UUID) -> "TenantScope":
        return cls(organization_id=organization_id)

    @classmethod
    def all_organizations(cls) -> "TenantScope":
        """Unrestricted scope.  Every call site is a deliberate super-admin path."""
        return cls(organization_id=None)

    @classmethod
    def from_principal(cls, principal: "Principal") -> "TenantScope":
        if principal.role.is_super_admin:
            return cls.all_organizations()
        # Guaranteed non-None by the JWT invariant and the users table CHECK.
        assert principal.organization_id is not None
        return cls.for_organization(principal.organization_id)

    # ------------------------------------------------------------------ #
    # Narrowing (the super-admin organization selector)
    # ------------------------------------------------------------------ #
    def narrow_to(self, organization_id: uuid.UUID) -> "TenantScope":
        """Restrict an unrestricted scope to one organization.

        This is how the super-admin dashboard's organization selector works.
        For an org-scoped principal, asking for a *different* organization is
        rejected — which is the rule "never let a client-supplied
        organization_id override the authenticated one", implemented once.
        """
        if self.is_unrestricted:
            return TenantScope.for_organization(organization_id)
        if self.organization_id != organization_id:
            raise TenantAccessError()
        return self

    # ------------------------------------------------------------------ #
    # Predicates
    # ------------------------------------------------------------------ #
    @property
    def is_unrestricted(self) -> bool:
        return self.organization_id is None

    def allows(self, organization_id: uuid.UUID) -> bool:
        return self.is_unrestricted or self.organization_id == organization_id

    def require_allows(self, organization_id: uuid.UUID) -> None:
        """Assert ownership of an already-loaded row.

        Used for defence in depth after a query that was scoped by other means
        (for example a row reached through ``SELECT ... FOR UPDATE`` by primary
        key, where the lock has to be taken before ownership can be filtered).
        Raises the 404-shaped error so ownership cannot be probed.
        """
        if not self.allows(organization_id):
            raise TenantAccessError()

    def require_single_organization(self) -> uuid.UUID:
        """For writes that must land in exactly one organization.

        A super admin creating a vehicle must say *which* fleet it joins; there
        is no sensible "all organizations" target for a write.
        """
        if self.organization_id is None:
            raise AuthorizationError(
                "This operation requires a single target organization. "
                "Super admins must specify organization_id explicitly."
            )
        return self.organization_id

    # ------------------------------------------------------------------ #
    # Query application
    # ------------------------------------------------------------------ #
    def apply(self, stmt: _S, column) -> _S:  # noqa: ANN001 - SQLAlchemy column
        """Append the tenant predicate to a statement.

        ``column`` is the ``organization_id`` column of the table being queried.
        Passing it explicitly (rather than inferring it) keeps this class free of
        any dependency on the ORM model layer.
        """
        if self.is_unrestricted:
            return stmt
        return stmt.where(column == self.organization_id)

    def __repr__(self) -> str:  # pragma: no cover
        return (
            "TenantScope(ALL)"
            if self.is_unrestricted
            else f"TenantScope({self.organization_id})"
        )
