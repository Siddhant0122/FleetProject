"""Roles and the capability model.

Kept in ``domain`` (not ``models``) because roles are a business concept that
the API layer, the token service and the ORM all reference.  Putting the enum in
the ORM module would force the security layer to import SQLAlchemy.

Three roles, deliberately:

* ``SUPER_ADMIN`` — platform operator.  No organization.  Only role that can
  create organizations and users.
* ``ORG_ADMIN``  — manages one organization's fleet (vehicles, routes, trips).
* ``ORG_USER``   — reads its organization's data and operates trips.

The spec only requires "User" and "Super Admin".  ORG_ADMIN exists because
"who may add a vehicle to my fleet?" is a real question in a multi-tenant
product, and answering it with "only the platform operator" would make the
Super Admin a bottleneck.  The permission surface stays small: it is a single
enum plus the ``can`` table below, not a policy engine.
"""

from __future__ import annotations

from enum import Enum


class Role(str, Enum):
    SUPER_ADMIN = "SUPER_ADMIN"
    ORG_ADMIN = "ORG_ADMIN"
    ORG_USER = "ORG_USER"

    @property
    def is_super_admin(self) -> bool:
        return self is Role.SUPER_ADMIN

    @property
    def is_org_scoped(self) -> bool:
        return self is not Role.SUPER_ADMIN


class Permission(str, Enum):
    # Platform administration
    MANAGE_ORGANIZATIONS = "manage_organizations"
    MANAGE_USERS = "manage_users"
    VIEW_ALL_ORGANIZATIONS = "view_all_organizations"
    # Fleet administration (within an organization)
    MANAGE_VEHICLES = "manage_vehicles"
    MANAGE_ROUTES = "manage_routes"
    # Operations
    OPERATE_TRIPS = "operate_trips"
    READ_FLEET = "read_fleet"
    EXPORT_DATA = "export_data"


_ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.SUPER_ADMIN: frozenset(Permission),  # every permission, all tenants
    Role.ORG_ADMIN: frozenset(
        {
            Permission.MANAGE_VEHICLES,
            Permission.MANAGE_ROUTES,
            Permission.OPERATE_TRIPS,
            Permission.READ_FLEET,
            Permission.EXPORT_DATA,
        }
    ),
    Role.ORG_USER: frozenset(
        {
            Permission.OPERATE_TRIPS,
            Permission.READ_FLEET,
            Permission.EXPORT_DATA,
        }
    ),
}


def permissions_for(role: Role) -> frozenset[Permission]:
    return _ROLE_PERMISSIONS[role]


def role_can(role: Role, permission: Permission) -> bool:
    """Single predicate used by the ``require_permission`` dependency.

    Routes never compare roles inline (``if user.role == "ORG_ADMIN"``); they
    declare the capability they need.  Adding a role later means editing this
    table, not auditing every endpoint.
    """
    return permission in _ROLE_PERMISSIONS[role]
