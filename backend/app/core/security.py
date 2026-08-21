"""Password hashing and JWT issuance/verification.

Two abstractions live here, both behind Protocols so that business code depends
on the capability rather than on bcrypt or PyJWT (Dependency Inversion):

* ``PasswordHasher``  -> ``BcryptPasswordHasher``
* ``TokenService``    -> ``JwtTokenService``

The JWT claim set is the whole authorization story, so it is worth stating:

    sub  : user id            (subject)
    role : SUPER_ADMIN | ORG_ADMIN | ORG_USER
    org  : organization id, or *null* for SUPER_ADMIN
    jti  : token id (handle for future revocation lists)
    iat/exp/iss

``org`` in the token is the **only** source of tenant scope for a normal user.
A request body or query string that carries an ``organization_id`` can never
widen that scope — see ``api/dependencies.py::resolve_tenant_scope``.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import bcrypt
import jwt

from app.core.config import Settings, get_settings
from app.core.exceptions import AuthenticationError, TokenExpiredError
from app.domain.users.roles import Role


# --------------------------------------------------------------------------- #
# Password hashing
# --------------------------------------------------------------------------- #
class PasswordHasher(Protocol):
    def hash(self, plain_password: str) -> str: ...
    def verify(self, plain_password: str, password_hash: str) -> bool: ...


class BcryptPasswordHasher:
    """bcrypt with a per-password salt.

    Why bcrypt over Argon2id: both are acceptable here, bcrypt has a smaller
    dependency surface and is what the vast majority of Python deployments
    already operate.  Cost factor 12 is ~250ms on commodity hardware — slow
    enough to make offline cracking expensive, fast enough that the login
    endpoint (rate-limited to 5/min/IP) is not a DoS amplifier.

    bcrypt truncates at 72 bytes; passwords are length-capped in the schema so
    that truncation can never silently make two different passwords equivalent.
    """

    MAX_PASSWORD_BYTES = 72

    def __init__(self, rounds: int = 12) -> None:
        self._rounds = rounds

    def hash(self, plain_password: str) -> str:
        encoded = plain_password.encode("utf-8")
        if len(encoded) > self.MAX_PASSWORD_BYTES:
            raise ValueError(
                f"password exceeds {self.MAX_PASSWORD_BYTES} bytes; "
                "reject it in the schema layer instead of truncating"
            )
        return bcrypt.hashpw(encoded, bcrypt.gensalt(rounds=self._rounds)).decode()

    def verify(self, plain_password: str, password_hash: str) -> bool:
        try:
            return bcrypt.checkpw(
                plain_password.encode("utf-8")[: self.MAX_PASSWORD_BYTES],
                password_hash.encode("utf-8"),
            )
        except (ValueError, TypeError):
            # Malformed stored hash — treat as a failed login, never a 500.
            return False


_DUMMY_HASH = BcryptPasswordHasher(rounds=12).hash(secrets.token_urlsafe(16))


def dummy_password_hash() -> str:
    """A real hash to verify against when the user does not exist.

    Prevents a timing oracle that would let an attacker enumerate valid emails
    by measuring how quickly login fails.
    """
    return _DUMMY_HASH


# --------------------------------------------------------------------------- #
# Tokens
# --------------------------------------------------------------------------- #
class TokenClaims:
    """Validated, typed view over a decoded JWT payload."""

    __slots__ = ("user_id", "role", "organization_id", "jti", "issued_at", "expires_at")

    def __init__(
        self,
        user_id: uuid.UUID,
        role: Role,
        organization_id: uuid.UUID | None,
        jti: str,
        issued_at: datetime,
        expires_at: datetime,
    ) -> None:
        self.user_id = user_id
        self.role = role
        self.organization_id = organization_id
        self.jti = jti
        self.issued_at = issued_at
        self.expires_at = expires_at


class TokenService(Protocol):
    def create_access_token(
        self, user_id: uuid.UUID, role: Role, organization_id: uuid.UUID | None
    ) -> tuple[str, int]: ...
    def decode(self, token: str) -> TokenClaims: ...


class JwtTokenService:
    ISSUER = "fleet-telemetry"

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    def create_access_token(
        self,
        user_id: uuid.UUID,
        role: Role,
        organization_id: uuid.UUID | None,
    ) -> tuple[str, int]:
        """Return ``(token, expires_in_seconds)``.

        Invariant enforced here rather than trusted from callers: a SUPER_ADMIN
        token must not carry an organization, and an org-scoped role must.
        """
        if role is Role.SUPER_ADMIN and organization_id is not None:
            raise ValueError("SUPER_ADMIN tokens must not carry an organization_id")
        if role is not Role.SUPER_ADMIN and organization_id is None:
            raise ValueError(f"role {role.value} requires an organization_id")

        now = datetime.now(timezone.utc)
        ttl = timedelta(minutes=self._settings.JWT_ACCESS_TOKEN_TTL_MINUTES)
        expires_at = now + ttl
        payload: dict[str, Any] = {
            "sub": str(user_id),
            "role": role.value,
            "org": str(organization_id) if organization_id else None,
            "jti": uuid.uuid4().hex,
            "iat": int(now.timestamp()),
            "exp": int(expires_at.timestamp()),
            "iss": self.ISSUER,
        }
        token = jwt.encode(
            payload,
            self._settings.JWT_SECRET,
            algorithm=self._settings.JWT_ALGORITHM,
        )
        return token, int(ttl.total_seconds())

    def decode(self, token: str) -> TokenClaims:
        try:
            payload = jwt.decode(
                token,
                self._settings.JWT_SECRET,
                # Pinning the algorithm list is what stops the classic
                # "alg: none" / HS-vs-RS confusion attack.
                algorithms=[self._settings.JWT_ALGORITHM],
                issuer=self.ISSUER,
                options={"require": ["exp", "iat", "sub", "iss"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise TokenExpiredError() from exc
        except jwt.InvalidTokenError as exc:
            raise AuthenticationError("Invalid access token.") from exc

        try:
            role = Role(payload["role"])
            user_id = uuid.UUID(payload["sub"])
            raw_org = payload.get("org")
            organization_id = uuid.UUID(raw_org) if raw_org else None
        except (KeyError, ValueError) as exc:
            raise AuthenticationError("Malformed access token claims.") from exc

        # A token whose role/org combination is impossible is a forgery attempt
        # or a bug in a previous version; either way it must not authenticate.
        if role is Role.SUPER_ADMIN and organization_id is not None:
            raise AuthenticationError("Malformed access token claims.")
        if role is not Role.SUPER_ADMIN and organization_id is None:
            raise AuthenticationError("Malformed access token claims.")

        return TokenClaims(
            user_id=user_id,
            role=role,
            organization_id=organization_id,
            jti=payload.get("jti", ""),
            issued_at=datetime.fromtimestamp(payload["iat"], tz=timezone.utc),
            expires_at=datetime.fromtimestamp(payload["exp"], tz=timezone.utc),
        )


def generate_temporary_password(length: int = 16) -> str:
    """Used when a Super Admin creates a user without supplying a password."""
    alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length)) + "!aA1"
