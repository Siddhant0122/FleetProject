"""Authentication endpoints.

There is no registration endpoint, by design: onboarding is invite-only
(``POST /organizations/{id}/users``, super admin only).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, status

from app.api.dependencies import (
    AuthServiceDep,
    CurrentUserDep,
    PrincipalDep,
    SettingsDep,
    get_rate_limiter,
)
from app.api.mappers import to_current_user
from app.api.middleware.rate_limit import RateLimitBuckets, ip_rate_limit
from app.api.middleware.request_context import client_ip
from app.schemas.auth import (
    CurrentUserResponse,
    LoginRequest,
    PasswordChangeRequest,
    TokenResponse,
)
from app.schemas.common import ErrorResponse, MessageResponse
from app.services.rate_limiter import RateLimiter

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/login",
    response_model=TokenResponse,
    status_code=status.HTTP_200_OK,
    summary="Exchange credentials for an access token",
    responses={
        401: {"model": ErrorResponse, "description": "Invalid credentials."},
        429: {"model": ErrorResponse, "description": "Too many attempts."},
    },
    # Per-IP, because the caller has no identity yet.  Applied as a dependency
    # so it runs before the handler body and therefore before bcrypt — the point
    # of the limit is to avoid paying 250 ms of hashing per guess.
    dependencies=[Depends(ip_rate_limit(RateLimitBuckets.LOGIN))],
)
async def login(
    payload: LoginRequest,
    request: Request,
    auth_service: AuthServiceDep,
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
) -> TokenResponse:
    user, token, expires_in = await auth_service.authenticate(
        payload.email, payload.password
    )

    # Successful login clears the attempt counter.  The limit exists to throttle
    # guessing; a correct password proves the caller is not guessing, and
    # leaving the counter would lock out someone who mistyped four times first.
    await limiter.reset(RateLimitBuckets.LOGIN, client_ip(request))

    organization_name = user.organization.name if user.organization else None
    return TokenResponse(
        access_token=token,
        expires_in=expires_in,
        user=to_current_user(user, organization_name),
    )


@router.get(
    "/me",
    response_model=CurrentUserResponse,
    summary="The authenticated user, their role and their permissions",
)
async def me(user: CurrentUserDep) -> CurrentUserResponse:
    """Called by the frontend on boot to validate a stored token.

    Returning the permission list here is what stops the client from keeping its
    own copy of the role table — a copy that would drift from the server's and
    show controls the backend rejects.
    """
    organization_name = user.organization.name if user.organization else None
    return to_current_user(user, organization_name)


@router.post(
    "/password",
    response_model=MessageResponse,
    summary="Change your own password",
    responses={401: {"model": ErrorResponse, "description": "Current password wrong."}},
)
async def change_password(
    payload: PasswordChangeRequest,
    user: CurrentUserDep,
    auth_service: AuthServiceDep,
) -> MessageResponse:
    """Rotate one's own password.

    Note the scope: a user can only ever change *their own* password.  There is
    no admin password-reset endpoint, because that would be the single most
    valuable target in the API — an admin who can set another user's password
    can impersonate them silently.  Recovering a lost password is an operator
    task (re-invite, or a deliberate CLI action), which keeps the capability out
    of the HTTP surface entirely.
    """
    await auth_service.change_password(
        user, payload.current_password, payload.new_password
    )
    return MessageResponse(message="Password updated.")


@router.get(
    "/session",
    summary="Session metadata (token lifetime, tenant scope, client thresholds)",
)
async def session_info(
    principal: PrincipalDep, settings: SettingsDep
) -> dict:
    """Small helper the frontend uses to schedule a re-login prompt.

    Exposes only what the caller already knows about itself.
    """
    return {
        "role": principal.role.value,
        "organization_id": (
            str(principal.organization_id) if principal.organization_id else None
        ),
        "scope": "all" if principal.is_super_admin else "organization",
        "token_ttl_minutes": settings.JWT_ACCESS_TOKEN_TTL_MINUTES,
        "offline_threshold_seconds": settings.VEHICLE_OFFLINE_THRESHOLD_SECONDS,
        "deviation_threshold_meters": settings.DEVIATION_THRESHOLD_METERS,
    }
