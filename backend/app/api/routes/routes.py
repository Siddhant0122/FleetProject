"""Planned-route upload and management.

The upload endpoint is the only place this API accepts a file, which makes it the
highest-risk surface here.  The defences, in the order they run:

1. **Rate limit** (10 per 5 minutes per user) — bounds how fast anyone can feed
   the parser at all.
2. **Content-length pre-check** — reject an oversized upload from the declared
   length before reading a byte.  A client can lie about it, hence step 3.
3. **Capped streaming read** — read at most ``max + 1`` bytes and reject if the
   cap is exceeded.  This is the check that actually protects memory: verifying
   the size of something already loaded is too late.
4. **Extension check** — a hint only, because filenames are trivially forged.
5. **Safe XML parse** — ``defusedxml`` refuses DTDs and entities, blocking XXE
   (arbitrary file read / SSRF) and billion-laughs.
6. **Semantic validation** — coordinate ranges, minimum two distinct points,
   point-count cap.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Path, Query, Request, UploadFile, status

from app.api.dependencies import (
    PaginationDep,
    PrincipalDep,
    RouteRepoDep,
    RouteServiceDep,
    ScopeDep,
    ScopedOrgDep,
    SettingsDep,
)
from app.api.mappers import to_route, to_route_detail
from app.api.middleware.rate_limit import RateLimitBuckets, user_rate_limit
from app.core.exceptions import AuthorizationError, InvalidRouteError
from app.core.logging import get_logger
from app.schemas.common import ErrorResponse, PaginatedResponse
from app.schemas.route import RouteDetailResponse, RouteResponse, RouteUploadResponse

logger = get_logger(__name__)

router = APIRouter(prefix="/routes", tags=["routes"])

RouteIdPath = Annotated[uuid.UUID, Path(description="Planned route id.")]

#: Cap on coordinates returned by the detail endpoint.
MAX_DETAIL_POINTS = 20_000
DEFAULT_DETAIL_POINTS = 5000

#: Read chunk size for the capped upload read.
_CHUNK = 64 * 1024


async def _read_capped(upload: UploadFile, max_bytes: int) -> bytes:
    """Read at most ``max_bytes``; raise if the file is larger.

    Reads one byte past the limit so "exactly at the limit" is accepted and
    "one byte over" is rejected, without having to trust ``content-length``.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise InvalidRouteError(
                f"File exceeds the maximum size of {max_bytes // 1024} KiB."
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.get(
    "",
    response_model=PaginatedResponse[RouteResponse],
    summary="List planned routes in scope",
)
async def list_routes(
    scope: ScopedOrgDep,
    repository: RouteRepoDep,
    pagination: PaginationDep,
) -> PaginatedResponse[RouteResponse]:
    """Metadata only — geometry is excluded from list responses.

    A page of 50 routes at 20 000 points each would be tens of megabytes of
    coordinates the picker never draws.  Geometry comes from the detail endpoint,
    per route, when a map actually needs it.
    """
    page = await repository.list_in_scope(
        scope, limit=pagination.limit, offset=pagination.offset
    )
    return PaginatedResponse.build(
        [to_route(route) for route in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "",
    response_model=RouteUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a KML route",
    responses={
        409: {"model": ErrorResponse, "description": "A route with this name exists."},
        422: {"model": ErrorResponse, "description": "The file could not be parsed."},
        429: {"model": ErrorResponse},
    },
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.UPLOAD))],
)
async def upload_route(
    request: Request,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: RouteServiceDep,
    settings: SettingsDep,
    file: Annotated[UploadFile, File(description="A KML file (max 2 MiB).")],
    name: Annotated[str, Form(min_length=2, max_length=255)],
    description: Annotated[str | None, Form(max_length=1024)] = None,
    organization_id: Annotated[
        uuid.UUID | None,
        Form(description="Super admins only: target organization."),
    ] = None,
) -> RouteUploadResponse:
    """Parse and store a planned route.

    Note the ordering: the file is read (capped), validated and parsed *before*
    any database work.  CPU-bound parsing has no business holding a transaction
    open, and a malformed file must be rejected without having started one.
    """
    max_bytes = settings.ROUTE_UPLOAD_MAX_BYTES

    # Cheap pre-check on the declared length.  Not authoritative — a client can
    # understate it — but it rejects the honest oversized upload immediately
    # instead of after transferring megabytes.
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes * 2:
        raise InvalidRouteError(
            f"Request body exceeds the maximum size of {max_bytes // 1024} KiB."
        )

    content = await _read_capped(file, max_bytes)
    service.validate_upload(filename=file.filename, content=content)
    parsed = service.parse(content)

    # Target organization: same asymmetry as vehicle creation.  An org-scoped
    # caller's own tenant wins; a super admin must name one.
    if principal.is_super_admin:
        if organization_id is None:
            raise AuthorizationError(
                "Super admins must specify organization_id when uploading a route."
            )
        target_organization_id = organization_id
    else:
        target_organization_id = scope.require_single_organization()
        if organization_id is not None and organization_id != target_organization_id:
            scope.require_allows(organization_id)  # raises 404-shaped error

    route = await service.create_from_upload(
        principal=principal,
        scope=scope,
        organization_id=target_organization_id,
        name=name,
        description=description,
        filename=file.filename,
        parsed=parsed,
    )
    return RouteUploadResponse(route=to_route(route), warnings=parsed.warnings)


@router.get(
    "/{route_id}",
    response_model=RouteDetailResponse,
    summary="Read one route including its geometry",
    responses={404: {"model": ErrorResponse}},
)
async def get_route(
    route_id: RouteIdPath,
    scope: ScopeDep,
    service: RouteServiceDep,
    max_points: Annotated[
        int, Query(ge=2, le=MAX_DETAIL_POINTS, description="Cap on returned coordinates.")
    ] = DEFAULT_DETAIL_POINTS,
) -> RouteDetailResponse:
    route, coordinates, truncated = await service.get_detail(
        route_id=route_id, scope=scope, max_points=max_points
    )
    return to_route_detail(route, coordinates, truncated)


@router.delete(
    "/{route_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    # Explicit None: with `from __future__ import annotations` a `-> None`
    # return annotation is evaluated to `NoneType`, which FastAPI reads as a
    # real response model and then rejects against a 204 (no body allowed).
    response_model=None,
    summary="Delete a planned route",
    responses={404: {"model": ErrorResponse}},
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def delete_route(
    route_id: RouteIdPath,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: RouteServiceDep,
) -> None:
    """Delete a route.

    Trips that referenced it keep their history: the foreign key is ``ON DELETE
    SET NULL``, so recorded deviations survive and only the plan pointer is
    cleared.  Cascading here would silently delete journey history — exactly the
    kind of default that loses customer data.
    """
    await service.delete(principal=principal, scope=scope, route_id=route_id)
