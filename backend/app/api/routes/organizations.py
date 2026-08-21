"""Organization and user administration (Super Admin surface).

Users are nested under their organization (``/organizations/{id}/users``) rather
than living at ``/users``.  That is not cosmetic: it puts the tenant in the URL,
so the authorization check is on a path parameter the caller cannot omit, and
there is no flat endpoint that could accidentally list every user on the
platform.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.dependencies import (
    OrganizationServiceDep,
    PaginationDep,
    PrincipalDep,
    ScopeDep,
    SuperAdminDep,
    UserServiceDep,
)
from app.api.mappers import (
    to_created_user,
    to_organization,
    to_organization_summary,
    to_user,
)
from app.api.middleware.rate_limit import RateLimitBuckets, user_rate_limit
from app.schemas.common import ErrorResponse, PaginatedResponse
from app.schemas.organization import (
    OrganizationCreateRequest,
    OrganizationResponse,
    OrganizationSummaryResponse,
    OrganizationUpdateRequest,
)
from app.schemas.user import UserCreatedResponse, UserCreateRequest, UserResponse, UserUpdateRequest

router = APIRouter(prefix="/organizations", tags=["organizations"])

OrgIdPath = Annotated[uuid.UUID, Path(description="Organization id.")]


# --------------------------------------------------------------------------- #
# Organizations
# --------------------------------------------------------------------------- #
@router.get(
    "",
    response_model=PaginatedResponse[OrganizationSummaryResponse],
    summary="List all organizations (super admin)",
    responses={403: {"model": ErrorResponse}},
)
async def list_organizations(
    principal: SuperAdminDep,
    service: OrganizationServiceDep,
    pagination: PaginationDep,
    include_inactive: Annotated[bool, Query()] = False,
) -> PaginatedResponse[OrganizationSummaryResponse]:
    page, counts = await service.list_with_counts(
        principal=principal,
        limit=pagination.limit,
        offset=pagination.offset,
        include_inactive=include_inactive,
    )
    return PaginatedResponse.build(
        [
            to_organization_summary(organization, counts.get(organization.id, {}))
            for organization in page.items
        ],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "",
    response_model=OrganizationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an organization (super admin)",
    responses={409: {"model": ErrorResponse, "description": "Slug already taken."}},
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def create_organization(
    payload: OrganizationCreateRequest,
    principal: SuperAdminDep,
    service: OrganizationServiceDep,
) -> OrganizationResponse:
    organization = await service.create(
        principal=principal,
        name=payload.name,
        slug=payload.slug,
        contact_email=payload.contact_email,
    )
    return to_organization(organization)


@router.get(
    "/{organization_id}",
    response_model=OrganizationResponse,
    summary="Read one organization",
    responses={404: {"model": ErrorResponse}},
)
async def get_organization(
    organization_id: OrgIdPath,
    principal: PrincipalDep,
    service: OrganizationServiceDep,
) -> OrganizationResponse:
    """Readable by a super admin (any) or by a member (their own only).

    A member requesting another tenant's id gets 404 — not 403 — so the endpoint
    cannot be used to discover which organization ids exist.
    """
    organization = await service.get(
        principal=principal, organization_id=organization_id
    )
    return to_organization(organization)


@router.patch(
    "/{organization_id}",
    response_model=OrganizationResponse,
    summary="Update an organization (super admin)",
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def update_organization(
    organization_id: OrgIdPath,
    payload: OrganizationUpdateRequest,
    principal: SuperAdminDep,
    service: OrganizationServiceDep,
) -> OrganizationResponse:
    organization = await service.update(
        principal=principal,
        organization_id=organization_id,
        name=payload.name,
        contact_email=payload.contact_email,
        is_active=payload.is_active,
    )
    return to_organization(organization)


# --------------------------------------------------------------------------- #
# Users within an organization
# --------------------------------------------------------------------------- #
@router.get(
    "/{organization_id}/users",
    response_model=PaginatedResponse[UserResponse],
    summary="List an organization's users",
    responses={404: {"model": ErrorResponse}},
)
async def list_users(
    organization_id: OrgIdPath,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: UserServiceDep,
    pagination: PaginationDep,
    include_inactive: Annotated[bool, Query()] = False,
) -> PaginatedResponse[UserResponse]:
    page = await service.list_for_organization(
        principal=principal,
        scope=scope,
        organization_id=organization_id,
        limit=pagination.limit,
        offset=pagination.offset,
        include_inactive=include_inactive,
    )
    return PaginatedResponse.build(
        [to_user(user) for user in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/{organization_id}/users",
    response_model=UserCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Invite a user into an organization (super admin)",
    responses={409: {"model": ErrorResponse, "description": "Email already in use."}},
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def create_user(
    organization_id: OrgIdPath,
    payload: UserCreateRequest,
    principal: SuperAdminDep,
    service: UserServiceDep,
) -> UserCreatedResponse:
    """Invite-only onboarding.

    The target organization comes from the **path**, which the authorization
    dependency has already validated.  ``UserCreateRequest`` deliberately has no
    ``organization_id`` field, so there is no "path says A, body says B"
    ambiguity to resolve — and ``extra="forbid"`` means an attempt to send one
    is a 422 rather than a silently ignored field.

    When the caller does not supply a password the server generates one and
    returns it exactly once, in this response.
    """
    user, generated = await service.create_user(
        principal=principal,
        organization_id=organization_id,
        email=payload.email,
        full_name=payload.full_name,
        role=payload.role,
        password=payload.password,
        receives_alerts=payload.receives_alerts,
    )
    return to_created_user(user, generated)


@router.patch(
    "/{organization_id}/users/{user_id}",
    response_model=UserResponse,
    summary="Update a user",
    responses={404: {"model": ErrorResponse}},
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def update_user(
    organization_id: OrgIdPath,
    user_id: Annotated[uuid.UUID, Path()],
    payload: UserUpdateRequest,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: UserServiceDep,
) -> UserResponse:
    """Update a user within an organization.

    ``narrow_to`` first: for an org-scoped caller it rejects a foreign
    ``organization_id`` in the path; for a super admin it restricts the
    subsequent lookup to that tenant.  Without it, a super admin could pass
    organization A in the path and a user id from organization B and the update
    would still apply — an inconsistency that would be invisible in the
    response.
    """
    narrowed = scope.narrow_to(organization_id)
    user = await service.update_user(
        principal=principal,
        scope=narrowed,
        user_id=user_id,
        full_name=payload.full_name,
        role=payload.role,
        is_active=payload.is_active,
        receives_alerts=payload.receives_alerts,
    )
    return to_user(user)
