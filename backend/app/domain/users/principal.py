"""The authenticated caller, as business logic sees it.

``Principal`` is a small immutable value object rather than the ``User`` ORM
row.  Three reasons:

1. Services and domain code must not depend on SQLAlchemy to know who is
   calling.  A ``Principal`` can be constructed in a unit test in one line.
2. It carries exactly the authorization inputs (id, role, organization) and
   nothing else — a service cannot accidentally read ``user.password_hash`` or
   lazily trigger a relationship load in the middle of a transaction.
3. Non-HTTP callers need an identity too.  The MQTT processor and the seed
   script act as ``Principal.system()``, so audit fields and authorization
   checks work uniformly instead of every worker special-casing "no user".
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from app.core.exceptions import AuthorizationError
from app.domain.users.roles import Permission, Role, role_can


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: uuid.UUID | None
    role: Role
    organization_id: uuid.UUID | None
    email: str = ""
    is_system: bool = False

    # ------------------------------------------------------------------ #
    @classmethod
    def system(cls) -> "Principal":
        """Identity for internal pipelines (MQTT ingestion, workers, seeding).

        Full authority, no user id.  Requests made under this principal are
        never client-initiated, so there is no privilege escalation path into
        it — it is only constructible from server-side code.
        """
        return cls(
            user_id=None,
            role=Role.SUPER_ADMIN,
            organization_id=None,
            email="system@internal",
            is_system=True,
        )

    # ------------------------------------------------------------------ #
    def can(self, permission: Permission) -> bool:
        return role_can(self.role, permission)

    def require(self, permission: Permission) -> None:
        if not self.can(permission):
            raise AuthorizationError(
                f"Role {self.role.value} lacks permission '{permission.value}'."
            )

    @property
    def is_super_admin(self) -> bool:
        return self.role.is_super_admin

    def __repr__(self) -> str:  # pragma: no cover
        return f"Principal({self.email or self.user_id} role={self.role.value})"
