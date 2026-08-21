"""The dependency graph: FastAPI as the DI container.

Composition happens here and nowhere else.  Routes declare *what* they need
(``TripServiceDep``, ``ScopeDep``); this module decides *how* it is built.  The
payoff is that a service's constructor lists its real collaborators — so it can
be built with fakes in a unit test — while no route contains wiring.

Reading order, roughly the request's own order:
  1. infrastructure  (settings, session, redis, singletons)
  2. identity        (bearer token -> Principal -> User)
  3. authorization   (TenantScope, permission gates)
  4. request shaping (pagination, idempotency key)
  5. services        (composed from the above)
"""

#
# NOTE: no ``from __future__ import annotations`` in this module, deliberately.
# FastAPI resolves a dependency's annotations against its ``__globals__``.  A
# *class*-based dependency (``Pagination`` below) has no ``__globals__``, so
# postponed (string) annotations on its ``__init__`` cannot be resolved and fail
# at schema-generation time with an opaque Pydantic error.  Concrete annotations
# make that failure impossible rather than merely unlikely.
#
import uuid
from typing import Annotated, AsyncIterator, Callable

from fastapi import Depends, Header, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.asyncio.client import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_session_factory
from app.core.exceptions import AuthenticationError, AuthorizationError
from app.core.logging import bind_log_context, get_logger
from app.core.security import (
    BcryptPasswordHasher,
    JwtTokenService,
    PasswordHasher,
    TokenService,
)
from app.domain.organizations.tenant import TenantScope
from app.domain.users.principal import Principal
from app.domain.users.roles import Permission
from app.models.user import User
from app.repositories.alert_repository import AlertRepository
from app.repositories.base import clamp_pagination
from app.repositories.deviation_repository import DeviationRepository
from app.repositories.organization_repository import OrganizationRepository
from app.repositories.route_repository import RouteRepository
from app.repositories.telemetry_repository import TelemetryRepository
from app.repositories.trip_repository import TripRepository
from app.repositories.user_repository import UserRepository
from app.repositories.vehicle_repository import VehicleRepository
from app.services.alert_service import AlertService
from app.services.auth_service import AuthService
from app.services.deviation_service import DeviationService, RouteGeometryCache
from app.services.email.service import EmailQueue
from app.services.export_service import ExportService
from app.services.idempotency import IdempotencyStore
from app.services.live_bus import LiveEventBus
from app.services.organization_service import OrganizationService
from app.services.rate_limiter import RateLimiter
from app.services.route_service import RouteService
from app.services.telemetry_service import TelemetryService
from app.services.trip_service import TripService
from app.services.user_service import UserService
from app.services.vehicle_service import VehicleService

logger = get_logger(__name__)

# ``auto_error=False`` so a missing header produces *our* 401 envelope via
# AuthenticationError rather than FastAPI's bare {"detail": ...}.
_bearer_scheme = HTTPBearer(auto_error=False)


# --------------------------------------------------------------------------- #
# 1. Infrastructure
# --------------------------------------------------------------------------- #
def get_settings_dep() -> Settings:
    return get_settings()


SettingsDep = Annotated[Settings, Depends(get_settings_dep)]


async def get_db() -> AsyncIterator[AsyncSession]:
    """One request, one transaction.

    Commit on success, roll back on any exception.  Because the commit happens
    in the dependency's teardown — after the route returned but before the
    response is sent — a route cannot accidentally return a 200 for work that
    failed to commit: the commit failure becomes a 503 through the exception
    handlers.

    Response models are built from ORM objects *before* this commit, which is
    why the session factory sets ``expire_on_commit=False``; otherwise
    serialisation would try to refresh expired attributes after the transaction
    ended.
    """
    session = get_session_factory()()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


DbDep = Annotated[AsyncSession, Depends(get_db)]


def get_redis_client(request: Request) -> Redis:
    return request.app.state.redis


RedisDep = Annotated[Redis, Depends(get_redis_client)]


def get_rate_limiter(request: Request) -> RateLimiter:
    """Process-wide singleton.

    Held on ``app.state`` rather than constructed per request so the compiled
    Lua script's SHA is cached and each check is one ``EVALSHA`` instead of a
    re-upload of the script body.
    """
    return request.app.state.rate_limiter


def get_live_bus(request: Request) -> LiveEventBus:
    return request.app.state.live_bus


def get_email_queue(request: Request) -> EmailQueue:
    return request.app.state.email_queue


def get_geometry_cache(request: Request) -> RouteGeometryCache:
    """Shared route-geometry cache.

    Must be process-wide: a per-request cache would never register a hit, which
    defeats the entire purpose (see ``RouteGeometryCache``).
    """
    return request.app.state.geometry_cache


def get_idempotency_store(request: Request) -> IdempotencyStore:
    return request.app.state.idempotency_store


def get_password_hasher() -> PasswordHasher:
    return BcryptPasswordHasher()


def get_token_service(settings: SettingsDep) -> TokenService:
    return JwtTokenService(settings)


# --------------------------------------------------------------------------- #
# 2. Identity
# --------------------------------------------------------------------------- #
def get_auth_service(
    session: DbDep,
    hasher: Annotated[PasswordHasher, Depends(get_password_hasher)],
    tokens: Annotated[TokenService, Depends(get_token_service)],
) -> AuthService:
    return AuthService(UserRepository(session), hasher, tokens)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]


async def get_authenticated(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)
    ],
    auth_service: AuthServiceDep,
) -> tuple[Principal, User]:
    """Verify the bearer token and load the live account.

    The user row is re-read on every request, so deactivating a user or a tenant
    takes effect immediately instead of at token expiry.  See
    ``AuthService.resolve_principal`` for the trade-off.
    """
    if credentials is None or not credentials.credentials:
        raise AuthenticationError("Missing bearer token.")

    principal, user = await auth_service.resolve_principal(credentials.credentials)

    # Bind identity into the logging context so every subsequent log line for
    # this request carries it — including tracebacks from inside services.
    bind_log_context(
        user_id=str(principal.user_id),
        organization_id=(
            str(principal.organization_id) if principal.organization_id else None
        ),
        role=principal.role.value,
    )
    return principal, user


async def get_principal(
    authenticated: Annotated[tuple[Principal, User], Depends(get_authenticated)],
) -> Principal:
    return authenticated[0]


async def get_current_user(
    authenticated: Annotated[tuple[Principal, User], Depends(get_authenticated)],
) -> User:
    return authenticated[1]


PrincipalDep = Annotated[Principal, Depends(get_principal)]
CurrentUserDep = Annotated[User, Depends(get_current_user)]


# --------------------------------------------------------------------------- #
# 3. Authorization
# --------------------------------------------------------------------------- #
async def get_scope(principal: PrincipalDep) -> TenantScope:
    """The caller's tenant scope, derived *only* from the verified token.

    This is the single point at which "which organization's data may this
    request see" is decided.  Note what is not an input: any query parameter,
    path segment or body field.  Widening happens nowhere; narrowing (the
    super-admin organization selector) goes through ``get_scoped_organization``
    below, which routes through ``TenantScope.narrow_to`` and therefore cannot
    widen either.
    """
    return TenantScope.from_principal(principal)


ScopeDep = Annotated[TenantScope, Depends(get_scope)]


async def get_scoped_organization(
    principal: PrincipalDep,
    scope: ScopeDep,
    organization_id: Annotated[
        uuid.UUID | None,
        Query(
            description=(
                "Super admins only: view a single organization. Ignored for "
                "organization-scoped users, who always see their own tenant."
            )
        ),
    ] = None,
) -> TenantScope:
    """Apply the optional ``?organization_id=`` filter.

    The asymmetry is the whole security property:

    * super admin + organization_id -> scope narrowed to that organization
    * super admin, no parameter     -> all organizations
    * org user   + *their own* id   -> unchanged (harmless no-op)
    * org user   + *another* id     -> 404 (``narrow_to`` raises)

    So a normal user supplying ``organization_id`` can never gain access, which
    is the "never trust a frontend-supplied organization id" requirement
    implemented as one function rather than a check repeated in every route.
    """
    if organization_id is None:
        return scope
    return scope.narrow_to(organization_id)


ScopedOrgDep = Annotated[TenantScope, Depends(get_scoped_organization)]


def require_permission(permission: Permission) -> Callable[..., Principal]:
    """Route-level capability gate.

    Routes declare the capability they need rather than comparing role strings,
    so adding a role means editing the permission table in
    ``domain/users/roles.py`` — not auditing every endpoint.
    """

    async def dependency(principal: PrincipalDep) -> Principal:
        principal.require(permission)
        return principal

    return dependency


async def require_super_admin(principal: PrincipalDep) -> Principal:
    if not principal.is_super_admin:
        raise AuthorizationError("This operation requires platform administrator access.")
    return principal


SuperAdminDep = Annotated[Principal, Depends(require_super_admin)]


async def resolve_write_organization(
    principal: PrincipalDep,
    scope: ScopeDep,
    body_organization_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Decide which organization a *write* lands in.

    An org-scoped caller writes into its own tenant, full stop — a body-supplied
    id is not consulted.  A super admin has no implicit tenant, so it must state
    one explicitly; the alternative (defaulting to "the first organization" or
    silently accepting a null) is how cross-tenant writes happen.
    """
    if principal.is_super_admin:
        if body_organization_id is None:
            raise AuthorizationError(
                "Super admins must specify organization_id for this operation."
            )
        return body_organization_id
    # Never the body value: the token is the authority.
    return scope.require_single_organization()


# --------------------------------------------------------------------------- #
# 4. Request shaping
# --------------------------------------------------------------------------- #
class Pagination:
    """Clamped limit/offset.

    The clamp lives in the repository layer's ``clamp_pagination`` so that a
    non-HTTP caller gets the same ceiling.  Without a cap, ``?limit=1000000``
    turns any list endpoint into a full-table export and an API-process OOM.
    """

    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=200, description="Page size (max 200).")] = 50,
        offset: Annotated[int, Query(ge=0, description="Rows to skip.")] = 0,
    ) -> None:
        self.limit, self.offset = clamp_pagination(limit, offset)


PaginationDep = Annotated[Pagination, Depends(Pagination)]


async def get_idempotency_key(
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description=(
                "Optional. Retrying a request with the same key returns the "
                "original response instead of performing the work twice."
            ),
            max_length=128,
        ),
    ] = None,
) -> str | None:
    """Validate the client-supplied idempotency key.

    Length- and charset-constrained because it becomes part of a Redis key: an
    unbounded value is a memory-amplification vector and a newline in it could
    corrupt neighbouring keys' namespacing.
    """
    if idempotency_key is None:
        return None
    key = idempotency_key.strip()
    if not key:
        return None
    if not all(c.isalnum() or c in "-_:." for c in key):
        raise AuthorizationError(
            "Idempotency-Key must contain only alphanumerics, '-', '_', ':' or '.'."
        )
    return key


IdempotencyKeyDep = Annotated[str | None, Depends(get_idempotency_key)]


# --------------------------------------------------------------------------- #
# 5. Services
# --------------------------------------------------------------------------- #
def get_organization_service(session: DbDep) -> OrganizationService:
    return OrganizationService(OrganizationRepository(session))


def get_user_service(
    session: DbDep,
    hasher: Annotated[PasswordHasher, Depends(get_password_hasher)],
) -> UserService:
    return UserService(
        UserRepository(session), OrganizationRepository(session), hasher
    )


def get_vehicle_service(session: DbDep, settings: SettingsDep) -> VehicleService:
    return VehicleService(
        VehicleRepository(session), TripRepository(session), settings
    )


def get_trip_service(session: DbDep) -> TripService:
    return TripService(
        TripRepository(session),
        VehicleRepository(session),
        RouteRepository(session),
        DeviationRepository(session),
    )


def get_route_service(session: DbDep, settings: SettingsDep) -> RouteService:
    return RouteService(RouteRepository(session), settings)


def get_export_service(session: DbDep) -> ExportService:
    return ExportService(TripRepository(session), TelemetryRepository(session))


def get_alert_service(
    session: DbDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> AlertService:
    return AlertService(
        AlertRepository(session), UserRepository(session), redis, settings
    )


def get_deviation_service(
    session: DbDep,
    settings: SettingsDep,
    geometry_cache: Annotated[RouteGeometryCache, Depends(get_geometry_cache)],
) -> DeviationService:
    return DeviationService(
        DeviationRepository(session),
        RouteRepository(session),
        settings,
        geometry_cache,
    )


def get_telemetry_service(
    session: DbDep,
    settings: SettingsDep,
    deviation_service: Annotated[DeviationService, Depends(get_deviation_service)],
    alert_service: Annotated[AlertService, Depends(get_alert_service)],
) -> TelemetryService:
    """Composed for completeness.

    In production, telemetry is ingested by the MQTT worker, not over HTTP.  The
    same service is exposed through the dependency graph so the integration
    tests can drive the exact production ingestion path without an MQTT broker
    — testing a parallel implementation would prove nothing about the real one.
    """
    return TelemetryService(
        VehicleRepository(session),
        TripRepository(session),
        TelemetryRepository(session),
        deviation_service,
        alert_service,
        settings,
    )


OrganizationServiceDep = Annotated[OrganizationService, Depends(get_organization_service)]
UserServiceDep = Annotated[UserService, Depends(get_user_service)]
VehicleServiceDep = Annotated[VehicleService, Depends(get_vehicle_service)]
TripServiceDep = Annotated[TripService, Depends(get_trip_service)]
RouteServiceDep = Annotated[RouteService, Depends(get_route_service)]
ExportServiceDep = Annotated[ExportService, Depends(get_export_service)]
AlertServiceDep = Annotated[AlertService, Depends(get_alert_service)]
TelemetryServiceDep = Annotated[TelemetryService, Depends(get_telemetry_service)]
LiveBusDep = Annotated[LiveEventBus, Depends(get_live_bus)]
EmailQueueDep = Annotated[EmailQueue, Depends(get_email_queue)]
IdempotencyStoreDep = Annotated[IdempotencyStore, Depends(get_idempotency_store)]


# Repository-level deps for the few routes that legitimately read directly
# (list endpoints with no business rule beyond tenant scoping — wrapping those
# in a service that only forwards the call would be indirection for its own
# sake).
def get_alert_repository(session: DbDep) -> AlertRepository:
    return AlertRepository(session)


def get_telemetry_repository(session: DbDep) -> TelemetryRepository:
    return TelemetryRepository(session)


def get_trip_repository(session: DbDep) -> TripRepository:
    return TripRepository(session)


def get_route_repository(session: DbDep) -> RouteRepository:
    return RouteRepository(session)


def get_deviation_repository(session: DbDep) -> DeviationRepository:
    return DeviationRepository(session)


def get_organization_repository(session: DbDep) -> OrganizationRepository:
    return OrganizationRepository(session)


AlertRepoDep = Annotated[AlertRepository, Depends(get_alert_repository)]
TelemetryRepoDep = Annotated[TelemetryRepository, Depends(get_telemetry_repository)]
TripRepoDep = Annotated[TripRepository, Depends(get_trip_repository)]
RouteRepoDep = Annotated[RouteRepository, Depends(get_route_repository)]
DeviationRepoDep = Annotated[DeviationRepository, Depends(get_deviation_repository)]
OrganizationRepoDep = Annotated[OrganizationRepository, Depends(get_organization_repository)]
