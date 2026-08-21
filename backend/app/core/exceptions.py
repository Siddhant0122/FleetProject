"""Domain exception hierarchy.

Design rule: **business code never imports `fastapi.HTTPException`.**

Services and domain logic raise semantic errors (`DuplicateActiveTripError`,
`TenantAccessError`, ...).  A single translation layer in
``app/api/error_handlers.py`` maps them to HTTP.  That keeps three things true:

1. Services stay reusable outside HTTP — the MQTT worker, the email worker and
   the CLI seeder call the same services and get meaningful exceptions.
2. Status codes and the error envelope are defined in exactly one place, so the
   API cannot drift into returning three different error shapes.
3. Internal details never leak: every exception carries a *safe* client message
   plus optional structured `details`; tracebacks stay in the logs.
"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """Base class for every expected (non-bug) failure in the application."""

    status_code: int = 500
    error_code: str = "internal_error"
    default_message: str = "An unexpected error occurred."

    def __init__(
        self,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = message or self.default_message
        self.details = details or {}
        super().__init__(self.message)

    def to_payload(self, request_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": {
                "code": self.error_code,
                "message": self.message,
            }
        }
        if self.details:
            payload["error"]["details"] = self.details
        if request_id:
            payload["error"]["request_id"] = request_id
        return payload


# --------------------------------------------------------------------------- #
# 401 / 403 — identity and access
# --------------------------------------------------------------------------- #
class AuthenticationError(AppError):
    status_code = 401
    error_code = "authentication_failed"
    default_message = "Invalid credentials."


class TokenExpiredError(AuthenticationError):
    error_code = "token_expired"
    default_message = "Access token has expired."


class AuthorizationError(AppError):
    status_code = 403
    error_code = "authorization_failed"
    default_message = "You do not have permission to perform this action."


class TenantAccessError(AppError):
    """A caller referenced a resource outside its organization.

    Deliberately **404**, not 403: answering 403 confirms that the resource id
    exists, which lets a tenant enumerate another tenant's primary keys.  We
    treat "not yours" and "not there" as indistinguishable.
    """

    status_code = 404
    error_code = "resource_not_found"
    default_message = "Resource not found."


# --------------------------------------------------------------------------- #
# 404 / 409 / 422 — resources and state
# --------------------------------------------------------------------------- #
class ResourceNotFoundError(AppError):
    status_code = 404
    error_code = "resource_not_found"
    default_message = "Resource not found."


class ResourceConflictError(AppError):
    status_code = 409
    error_code = "resource_conflict"
    default_message = "Resource already exists."


class InvalidTripStateError(AppError):
    status_code = 409
    error_code = "invalid_trip_state"
    default_message = "The trip is not in a state that allows this operation."


class DuplicateActiveTripError(AppError):
    status_code = 409
    error_code = "duplicate_active_trip"
    default_message = "This vehicle already has a running trip."


class InvalidRouteError(AppError):
    status_code = 422
    error_code = "invalid_route"
    default_message = "The uploaded route file could not be processed."


class ValidationError(AppError):
    status_code = 422
    error_code = "validation_error"
    default_message = "Request validation failed."


class IdempotencyConflictError(AppError):
    status_code = 409
    error_code = "idempotency_conflict"
    default_message = (
        "This Idempotency-Key was already used with a different request body."
    )


# --------------------------------------------------------------------------- #
# 429 / 503 — infrastructure
# --------------------------------------------------------------------------- #
class RateLimitExceededError(AppError):
    status_code = 429
    error_code = "rate_limit_exceeded"
    default_message = "Too many requests. Please retry later."

    def __init__(
        self,
        message: str | None = None,
        *,
        retry_after_seconds: int = 60,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.retry_after_seconds = retry_after_seconds


class ServiceUnavailableError(AppError):
    status_code = 503
    error_code = "service_unavailable"
    default_message = "A required dependency is unavailable."


# --------------------------------------------------------------------------- #
# Pipeline errors (never surfaced over HTTP; they drive worker retry/drop)
# --------------------------------------------------------------------------- #
class TelemetryProcessingError(AppError):
    """Base for telemetry pipeline failures."""

    status_code = 422
    error_code = "telemetry_processing_error"
    default_message = "Telemetry message could not be processed."


class TelemetryValidationError(TelemetryProcessingError):
    """Malformed payload — permanent failure, drop the message (no retry)."""

    error_code = "telemetry_validation_error"


class TelemetryRejectedError(TelemetryProcessingError):
    """Well-formed but not persistable (no running trip, unknown vehicle).

    Expected during normal operation: the simulator may emit before the trip is
    started.  Logged at DEBUG and counted, never retried.
    """

    error_code = "telemetry_rejected"


class EmailDeliveryError(AppError):
    """Transient email failure — the worker retries with backoff."""

    status_code = 502
    error_code = "email_delivery_failed"
    default_message = "Email delivery failed."
