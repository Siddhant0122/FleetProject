"""Authentication.

Transaction boundary: one — the ``last_login_at`` update.  It is committed by
the request's unit of work.  A failure to record the login timestamp rolls the
whole request back, which is correct: we would rather return 500 than issue a
token whose audit trail we failed to write.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.core.exceptions import AuthenticationError
from app.core.logging import get_logger
from app.core.security import (
    PasswordHasher,
    TokenService,
    dummy_password_hash,
)
from app.domain.users.principal import Principal
from app.domain.users.roles import Role
from app.models.user import User
from app.repositories.user_repository import UserRepository

logger = get_logger(__name__)


class AuthService:
    def __init__(
        self,
        users: UserRepository,
        hasher: PasswordHasher,
        tokens: TokenService,
    ) -> None:
        # Injected, not constructed: the unit tests pass a fast fake hasher so
        # the suite is not paying 250 ms of bcrypt per login assertion, and a
        # deterministic token service so assertions are stable.
        self._users = users
        self._hasher = hasher
        self._tokens = tokens

    async def authenticate(self, email: str, password: str) -> tuple[User, str, int]:
        """Verify credentials and issue an access token.

        Uniform failure, on purpose
        ---------------------------
        Unknown email, wrong password, deactivated user and deactivated
        organization all produce the same ``AuthenticationError`` with the same
        message. Distinguishing them would turn the login endpoint into an
        account/tenant enumeration oracle ("this address exists but is
        disabled").

        Uniform *timing*, too: when the user does not exist we still run a
        bcrypt verify against a throwaway hash. Without it, a non-existent
        account returns in ~1 ms and a real one in ~250 ms, which is a reliable
        remote oracle for whether an address is registered.
        """
        normalised = email.strip().lower()
        user = await self._users.get_by_email(normalised)

        password_hash = user.password_hash if user else dummy_password_hash()
        password_ok = self._hasher.verify(password, password_hash)

        if user is None or not password_ok:
            logger.info(
                "login failed",
                extra={"login_email": normalised, "reason": "invalid_credentials"},
            )
            raise AuthenticationError()

        if not user.is_active:
            logger.info(
                "login failed",
                extra={"login_email": normalised, "reason": "user_inactive"},
            )
            raise AuthenticationError()

        # A deactivated tenant must not be able to log in even though its user
        # rows are untouched — that is the whole point of a soft tenant disable.
        # Checked here rather than in a route so every future auth path inherits
        # it.
        if user.organization_id is not None:
            organization = user.organization
            if organization is None or not organization.is_active:
                logger.info(
                    "login failed",
                    extra={
                        "login_email": normalised,
                        "reason": "organization_inactive",
                        "organization_id": str(user.organization_id),
                    },
                )
                raise AuthenticationError()

        token, expires_in = self._tokens.create_access_token(
            user_id=user.id,
            role=Role(user.role),
            organization_id=user.organization_id,
        )
        user.last_login_at = datetime.now(timezone.utc)

        logger.info(
            "login succeeded",
            extra={
                "user_id": str(user.id),
                "organization_id": str(user.organization_id) if user.organization_id else None,
                "role": user.role,
            },
        )
        return user, token, expires_in

    async def resolve_principal(self, token: str) -> tuple[Principal, User]:
        """Turn a bearer token into a verified principal.

        The token is cryptographically valid at this point, but that is not
        enough — a token issued an hour ago says nothing about the *current*
        state of the account. So the user row is loaded on every request and
        re-checked. This is what makes deactivating a user or a tenant take
        effect immediately rather than at token expiry.

        The cost is one indexed primary-key lookup per request, which is the
        right price for "revocation actually works". A cache in front of it
        (with a short TTL) is the scaling answer if that lookup ever matters;
        it is not the sort of thing to add before it does.
        """
        claims = self._tokens.decode(token)
        user = await self._users.get_by_id(claims.user_id)

        if user is None or not user.is_active:
            raise AuthenticationError("Account is no longer active.")

        # The role/org in the token must still match the database.  If an admin
        # moved a user between organizations, the old token's tenant claim is
        # stale and must not be honoured — otherwise it is a live cross-tenant
        # access grant until the token expires.
        if user.role != claims.role.value or user.organization_id != claims.organization_id:
            logger.warning(
                "token claims no longer match the account; rejecting",
                extra={"user_id": str(user.id)},
            )
            raise AuthenticationError("Session is no longer valid. Please sign in again.")

        if user.organization_id is not None:
            organization = user.organization
            if organization is None or not organization.is_active:
                raise AuthenticationError("Organization is not active.")

        principal = Principal(
            user_id=user.id,
            role=Role(user.role),
            organization_id=user.organization_id,
            email=user.email,
        )
        return principal, user

    async def change_password(
        self, user: User, current_password: str, new_password: str
    ) -> None:
        """Rotate one's own password.

        Verifying the current password matters even though the caller is already
        authenticated: it means a stolen *token* (XSS, a borrowed laptop) cannot
        be escalated into permanent account takeover by changing the password.
        """
        if not self._hasher.verify(current_password, user.password_hash):
            raise AuthenticationError("Current password is incorrect.")
        if self._hasher.verify(new_password, user.password_hash):
            raise AuthenticationError("New password must differ from the current one.")
        user.password_hash = self._hasher.hash(new_password)
        logger.info("password changed", extra={"user_id": str(user.id)})
