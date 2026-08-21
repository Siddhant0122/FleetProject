"""JWT issuance/verification and password hashing.

These are the tests that would catch an authentication bypass, so they include
the classic attacks (algorithm confusion, tampered payload, forged claim
combinations) rather than only the happy path.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app.core.config import Settings
from app.core.exceptions import AuthenticationError, TokenExpiredError
from app.core.security import (
    BcryptPasswordHasher,
    JwtTokenService,
    dummy_password_hash,
    generate_temporary_password,
)
from app.domain.users.roles import Role

USER_ID = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
ORG_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")


@pytest.fixture
def tokens(test_settings: Settings) -> JwtTokenService:
    return JwtTokenService(test_settings)


class TestTokenIssuance:
    def test_round_trip_preserves_claims(self, tokens: JwtTokenService) -> None:
        token, expires_in = tokens.create_access_token(USER_ID, Role.ORG_USER, ORG_ID)
        claims = tokens.decode(token)
        assert claims.user_id == USER_ID
        assert claims.role is Role.ORG_USER
        assert claims.organization_id == ORG_ID
        assert expires_in == 3600

    def test_super_admin_token_carries_a_null_organization(
        self, tokens: JwtTokenService
    ) -> None:
        """The brief specifies ``organization_id = null`` for super admins, and
        ``TenantScope`` relies on it to mean "all organizations".
        """
        token, _ = tokens.create_access_token(USER_ID, Role.SUPER_ADMIN, None)
        claims = tokens.decode(token)
        assert claims.organization_id is None
        assert claims.role is Role.SUPER_ADMIN

    def test_each_token_has_a_unique_jti(self, tokens: JwtTokenService) -> None:
        """A per-token id is the handle a future revocation list would need."""
        first, _ = tokens.create_access_token(USER_ID, Role.ORG_USER, ORG_ID)
        second, _ = tokens.create_access_token(USER_ID, Role.ORG_USER, ORG_ID)
        assert tokens.decode(first).jti != tokens.decode(second).jti

    def test_refuses_to_mint_a_super_admin_with_an_organization(
        self, tokens: JwtTokenService
    ) -> None:
        """Enforced at issuance, not just trusted from the caller: an org-scoped
        super admin would silently *narrow* platform access, which is the sort of
        bug that hides for a long time.
        """
        with pytest.raises(ValueError, match="must not carry an organization"):
            tokens.create_access_token(USER_ID, Role.SUPER_ADMIN, ORG_ID)

    def test_refuses_to_mint_an_org_role_without_an_organization(
        self, tokens: JwtTokenService
    ) -> None:
        """The dangerous direction: an ORG_USER token with a null org would make
        ``TenantScope`` treat it as unrestricted — a full tenant-isolation
        bypass.
        """
        with pytest.raises(ValueError, match="requires an organization_id"):
            tokens.create_access_token(USER_ID, Role.ORG_USER, None)


class TestTokenVerification:
    def test_rejects_garbage(self, tokens: JwtTokenService) -> None:
        with pytest.raises(AuthenticationError):
            tokens.decode("not-a-token")

    def test_rejects_a_token_signed_with_another_secret(
        self, test_settings: Settings, tokens: JwtTokenService
    ) -> None:
        forged = jwt.encode(
            {
                "sub": str(USER_ID),
                "role": Role.SUPER_ADMIN.value,
                "org": None,
                "iat": int(time.time()),
                "exp": int(time.time()) + 3600,
                "iss": JwtTokenService.ISSUER,
            },
            "a-different-secret-entirely",
            algorithm="HS256",
        )
        with pytest.raises(AuthenticationError):
            tokens.decode(forged)

    def test_rejects_the_alg_none_attack(
        self, test_settings: Settings, tokens: JwtTokenService
    ) -> None:
        """The classic JWT bypass: an unsigned token claiming super admin.

        Pinning ``algorithms=[...]`` at decode time is what blocks it.
        """
        unsigned = jwt.encode(
            {
                "sub": str(USER_ID),
                "role": Role.SUPER_ADMIN.value,
                "org": None,
                "iat": int(time.time()),
                "exp": int(time.time()) + 3600,
                "iss": JwtTokenService.ISSUER,
            },
            key="",
            algorithm="none",
        )
        with pytest.raises(AuthenticationError):
            tokens.decode(unsigned)

    def test_rejects_an_expired_token_with_a_specific_error(
        self, test_settings: Settings
    ) -> None:
        """A distinct error type so the client knows to re-login rather than
        treating it as bad credentials.
        """
        expired = jwt.encode(
            {
                "sub": str(USER_ID),
                "role": Role.ORG_USER.value,
                "org": str(ORG_ID),
                "iat": int((datetime.now(timezone.utc) - timedelta(hours=3)).timestamp()),
                "exp": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
                "iss": JwtTokenService.ISSUER,
            },
            test_settings.JWT_SECRET,
            algorithm="HS256",
        )
        service = JwtTokenService(test_settings)
        with pytest.raises(TokenExpiredError):
            service.decode(expired)

    def test_rejects_a_foreign_issuer(self, test_settings: Settings) -> None:
        """Stops a token minted by another service that happens to share the
        secret (a staging/production key-reuse mistake) from authenticating here.
        """
        other = jwt.encode(
            {
                "sub": str(USER_ID),
                "role": Role.ORG_USER.value,
                "org": str(ORG_ID),
                "iat": int(time.time()),
                "exp": int(time.time()) + 3600,
                "iss": "some-other-service",
            },
            test_settings.JWT_SECRET,
            algorithm="HS256",
        )
        with pytest.raises(AuthenticationError):
            JwtTokenService(test_settings).decode(other)

    def test_rejects_a_forged_super_admin_with_an_organization(
        self, test_settings: Settings
    ) -> None:
        """An impossible role/org combination is rejected at decode, even with a
        valid signature.  Defends against a token minted by an older, buggier
        version of this code.
        """
        malformed = jwt.encode(
            {
                "sub": str(USER_ID),
                "role": Role.SUPER_ADMIN.value,
                "org": str(ORG_ID),
                "iat": int(time.time()),
                "exp": int(time.time()) + 3600,
                "iss": JwtTokenService.ISSUER,
            },
            test_settings.JWT_SECRET,
            algorithm="HS256",
        )
        with pytest.raises(AuthenticationError):
            JwtTokenService(test_settings).decode(malformed)

    def test_rejects_an_org_role_with_a_null_organization(
        self, test_settings: Settings
    ) -> None:
        """The escalation case: if this were accepted, ``TenantScope`` would read
        the null org as "all organizations" and hand an ORG_USER the whole
        platform.
        """
        malformed = jwt.encode(
            {
                "sub": str(USER_ID),
                "role": Role.ORG_USER.value,
                "org": None,
                "iat": int(time.time()),
                "exp": int(time.time()) + 3600,
                "iss": JwtTokenService.ISSUER,
            },
            test_settings.JWT_SECRET,
            algorithm="HS256",
        )
        with pytest.raises(AuthenticationError):
            JwtTokenService(test_settings).decode(malformed)

    def test_rejects_an_unknown_role(self, test_settings: Settings) -> None:
        malformed = jwt.encode(
            {
                "sub": str(USER_ID),
                "role": "GOD_MODE",
                "org": None,
                "iat": int(time.time()),
                "exp": int(time.time()) + 3600,
                "iss": JwtTokenService.ISSUER,
            },
            test_settings.JWT_SECRET,
            algorithm="HS256",
        )
        with pytest.raises(AuthenticationError):
            JwtTokenService(test_settings).decode(malformed)

    def test_rejects_a_missing_expiry(self, test_settings: Settings) -> None:
        """``options={"require": [...]}`` — a token with no ``exp`` would never
        expire, so a single leaked token would be permanent access.
        """
        no_exp = jwt.encode(
            {
                "sub": str(USER_ID),
                "role": Role.ORG_USER.value,
                "org": str(ORG_ID),
                "iat": int(time.time()),
                "iss": JwtTokenService.ISSUER,
            },
            test_settings.JWT_SECRET,
            algorithm="HS256",
        )
        with pytest.raises(AuthenticationError):
            JwtTokenService(test_settings).decode(no_exp)

    def test_rejects_a_tampered_payload(self, tokens: JwtTokenService) -> None:
        token, _ = tokens.create_access_token(USER_ID, Role.ORG_USER, ORG_ID)
        header, payload, signature = token.split(".")
        # Flip a character in the payload; the signature no longer matches.
        tampered = f"{header}.{payload[:-2]}XX.{signature}"
        with pytest.raises(AuthenticationError):
            tokens.decode(tampered)


class TestPasswordHashing:
    """The real bcrypt hasher.  Slow by design, so this is a small class."""

    def test_hash_and_verify(self) -> None:
        hasher = BcryptPasswordHasher(rounds=4)  # low cost: this is a unit test
        digest = hasher.hash("correct horse battery staple")
        assert hasher.verify("correct horse battery staple", digest) is True
        assert hasher.verify("wrong password", digest) is False

    def test_same_password_hashes_differently(self) -> None:
        """Per-password salt.  Identical digests would let an attacker spot
        shared passwords straight from a dump.
        """
        hasher = BcryptPasswordHasher(rounds=4)
        assert hasher.hash("same") != hasher.hash("same")

    def test_verify_returns_false_for_a_corrupt_stored_hash(self) -> None:
        """A malformed hash in the database must be a failed login, not a 500 —
        otherwise one bad row makes the login endpoint throw.
        """
        hasher = BcryptPasswordHasher(rounds=4)
        assert hasher.verify("anything", "not-a-bcrypt-hash") is False
        assert hasher.verify("anything", "") is False

    def test_rejects_a_password_over_the_bcrypt_limit(self) -> None:
        """bcrypt silently truncates at 72 bytes, which would make two different
        long passwords equivalent.  Rejecting is the honest behaviour.
        """
        hasher = BcryptPasswordHasher(rounds=4)
        with pytest.raises(ValueError, match="72"):
            hasher.hash("x" * 100)

    def test_dummy_hash_is_a_real_verifiable_hash(self) -> None:
        """Used to equalise login timing when the account does not exist.  If it
        were a placeholder string, ``verify`` would return early and the timing
        oracle would remain.
        """
        digest = dummy_password_hash()
        assert digest.startswith("$2b$")
        assert BcryptPasswordHasher().verify("anything at all", digest) is False


class TestGeneratedPasswords:
    def test_generated_passwords_are_unique(self) -> None:
        assert len({generate_temporary_password() for _ in range(50)}) == 50

    def test_generated_password_satisfies_the_creation_policy(self) -> None:
        """Otherwise the server could generate a password its own validator
        would reject on the user's first change attempt.
        """
        password = generate_temporary_password()
        assert len(password) >= 12
        classes = sum(
            (
                any(c.islower() for c in password),
                any(c.isupper() for c in password),
                any(c.isdigit() for c in password),
                any(not c.isalnum() for c in password),
            )
        )
        assert classes >= 3
        assert len(password.encode()) <= 72
